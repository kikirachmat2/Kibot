"""
Module: core.kpi_tracker
Deterministic KiBot V3 KPI Engine: computes equity, realized net profit, win rate,
fee-to-gross-profit ratio, max drawdown, strategy scores, scanner coverage, poller uptime,
and A/B/C/D grading with explicit breach codes.
"""

import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


class KPITracker:
    """Computes and persists KiBot V3 KPI snapshots to system_state and kpi_history."""

    def __init__(self, db, portfolio, market_kb, strategy_router):
        self.db = db
        self.portfolio = portfolio
        self.market_kb = market_kb
        self.strategy_router = strategy_router

    def compute_and_save(
        self,
        prices: Optional[Dict[str, float]] = None,
        fng_score: int = 50,
        last_poll_ts: Optional[float] = None,
        consecutive_poll_failures: int = 0,
        uptime_sec: float = 999.0,
        is_paper: bool = True,
        save_history: bool = False,
        balances: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        now = time.time()
        prices = prices or {"BTC": 0.0, "ETH": 0.0, "USDT": 16000.0}
        total_equity = float(self.portfolio.get_nav(prices)) if self.portfolio else 0.0
        if total_equity <= 0 and balances:
            with self.db.get_connection() as _c:
                px = {r["base_asset"].lower(): float(r["last_price_idr"] or 0.0) for r in _c.execute("SELECT base_asset, last_price_idr FROM indodax_coin_knowledge")}
            total_equity = sum(float(a) * (1.0 if k == "idr" else px.get(k, 0.0)) for k, a in balances.items())
        cost_basis = float(self.portfolio.get_total_cost_basis()) if self.portfolio else 0.0
        unrealized_pnl_pct = round(((total_equity - cost_basis) / cost_basis * 100.0), 2) if cost_basis > 0 else 0.0

        uni = self.market_kb.get_universe_stats() if self.market_kb else {}
        coins_scanned = int(uni.get("coins_scanned_count") or 0)
        qualified_coins = int(uni.get("qualified_coins_count") or 0)
        btc_24h = float(uni.get("btc_24h_pct") or 0.0)
        breadth_up = float(uni.get("breadth_up_pct") or 50.0)

        rot = (
            self.strategy_router.select_active_rotation(fng_score, btc_24h, breadth_up)
            if self.strategy_router
            else {"regime": "NEUTRAL", "active_strategy": "DIP_MEAN_REVERSION", "core_target_weights": {"BTC": 0.7, "ETH": 0.3}, "strategy_scores": {}}
        )

        pt_reserve = float(self.db.get_state("profit_take_reserve_idr", "0") or 0.0)
        sat_dry = float(self.db.get_state("sat_dry_powder_idr", "0") or 0.0)

        with self.db.get_connection() as conn:
            closed = conn.execute(
                """
                SELECT net_profit_idr, buy_fee_idr, sell_fee_idr
                FROM satellite_positions
                WHERE is_shadow = 0 AND status IN ('CLOSED_TP', 'CLOSED_BE', 'CLOSED_MFE', 'CLOSED_SL')
                ORDER BY id DESC
                """
            ).fetchall()
            open_sat_cost = conn.execute(
                """
                SELECT COALESCE(SUM(total_cost_idr), 0.0)
                FROM satellite_positions
                WHERE is_shadow = 0 AND status IN ('BUY_PENDING', 'TP_PENDING')
                """
            ).fetchone()[0]

            closed_count = len(closed)
            consecutive_losses = 0
            for r in closed:
                if float(r["net_profit_idr"] or 0.0) < 0.0:
                    consecutive_losses += 1
                else:
                    break
            free_idr = 0.0
            try:
                free_idr_row = conn.execute("SELECT amount FROM positions WHERE asset = 'IDR'").fetchone()
                free_idr = float(free_idr_row[0] if free_idr_row else 0.0)
            except Exception:
                free_idr = 0.0
            if free_idr <= 0.0:
                try:
                    bal_raw = self.db.get_state("last_balance_snapshot", "{}")
                    bal = json.loads(bal_raw or "{}")
                    free_idr = float(bal.get("free_idr") or bal.get("idr") or bal.get("IDR") or 0.0)
                except Exception:
                    free_idr = 0.0
            wins = sum(1 for r in closed if float(r["net_profit_idr"] or 0.0) > 0)
            realized_net = round(sum(float(r["net_profit_idr"] or 0.0) for r in closed), 2)
            total_fees = round(sum(float(r["buy_fee_idr"] or 0.0) + float(r["sell_fee_idr"] or 0.0) for r in closed), 2)
            gross_profit = round(realized_net + total_fees, 2)

            if gross_profit > 0:
                fee_ratio = round(total_fees / gross_profit, 4)
            elif total_fees > 0 and closed_count > 0:
                fee_ratio = 1.0
            else:
                fee_ratio = 0.0

            win_rate = round((wins / closed_count) * 100.0, 2) if closed_count > 0 else 0.0

            # Max drawdown across consistent mode snapshots
            eq_rows = conn.execute(
                "SELECT total_equity_idr FROM portfolio_snapshots WHERE is_paper = ? ORDER BY id ASC",
                (1 if is_paper else 0,),
            ).fetchall()
            peak = 0.0
            prev_eq = 0.0
            max_dd = 0.0
            for er in eq_rows:
                eq = float(er["total_equity_idr"] or 0.0)
                if peak > 0 and prev_eq > 0 and abs(eq - prev_eq) / prev_eq > 0.20 and closed_count == 0:
                    peak = eq
                elif eq > peak:
                    peak = eq
                prev_eq = eq
                if peak > 0:
                    dd = (peak - eq) / peak * 100.0
                    if dd > max_dd:
                        max_dd = dd
            max_dd = round(max_dd, 2)

        sat_equity = round(sat_dry + float(open_sat_cost or 0.0), 2)
        core_equity = round(max(0.0, total_equity - sat_equity - pt_reserve), 2)

        poller_ok = (
            consecutive_poll_failures < 3
            and (
                (last_poll_ts is not None and (now - last_poll_ts) <= 600.0)
                or uptime_sec <= 240.0
            )
        )

        breaches: List[str] = []
        critical_breaches: List[str] = []

        if not poller_ok:
            breaches.append("POLLER_OFFLINE_OR_STALE")
            critical_breaches.append("POLLER_OFFLINE_OR_STALE")
        if coins_scanned == 0:
            breaches.append("SCANNER_NEVER_RAN")
        elif coins_scanned < 200:
            breaches.append("SCANNER_COVERAGE_LOW")
        if closed_count >= 3 and win_rate < 55.0:
            breaches.append("WIN_RATE_BELOW_55")
            if win_rate < 40.0:
                critical_breaches.append("WIN_RATE_BELOW_40")
        if closed_count >= 3 and fee_ratio > 0.35:
            breaches.append("FEE_RATIO_EXCESSIVE")
        if max_dd >= 10.0:
            breaches.append("DRAWDOWN_BREACH_10PCT")
            critical_breaches.append("DRAWDOWN_BREACH_10PCT")
        elif max_dd >= 6.0:
            breaches.append("DRAWDOWN_ELEVATED")
        if closed_count >= 3 and realized_net < 0:
            breaches.append("REALIZED_PROFIT_NEGATIVE")

        # Deterministic A/B/C/D grading
        if (
            "POLLER_OFFLINE_OR_STALE" in breaches
            or "DRAWDOWN_BREACH_10PCT" in breaches
            or len(critical_breaches) >= 2
            or (closed_count >= 5 and win_rate < 40.0)
        ):
            grade = "D"
        elif (
            len(breaches) >= 2
            or "WIN_RATE_BELOW_55" in breaches
            or "FEE_RATIO_EXCESSIVE" in breaches
            or "REALIZED_PROFIT_NEGATIVE" in breaches
        ):
            grade = "C"
        elif (
            len(breaches) == 1
            or (closed_count >= 1 and win_rate < 70.0)
            or unrealized_pnl_pct < -3.0
        ):
            grade = "B"
        else:
            grade = "A"

        payload = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "ts": now,
            "mode": "PAPER" if is_paper else "LIVE",
            "total_equity_idr": round(total_equity, 2),
            "core_equity_idr": core_equity,
            "satellite_equity_idr": sat_equity,
            "free_idr": round(free_idr, 2),
            "consecutive_losses": consecutive_losses,
            "profit_take_reserve_idr": round(pt_reserve, 2),
            "realized_net_profit_idr": realized_net,
            "unrealized_pnl_pct": round(unrealized_pnl_pct, 2),
            "closed_trades_count": closed_count,
            "win_rate_pct": win_rate,
            "fee_to_gross_profit_ratio": fee_ratio,
            "max_drawdown_pct": max_dd,
            "market_regime": rot.get("regime", "NEUTRAL"),
            "active_strategy_name": rot.get("active_strategy", "DIP_MEAN_REVERSION"),
            "core_target_weights": rot.get("core_target_weights", {"BTC": 0.70, "ETH": 0.30}),
            "strategy_scores": rot.get("strategy_scores", {}),
            "coins_scanned_count": coins_scanned,
            "qualified_coins_count": qualified_coins,
            "poller_uptime_ok": poller_ok,
            "last_poll_ts": last_poll_ts,
            "consecutive_poll_failures": consecutive_poll_failures,
            "kpi_grade": grade,
            "kpi_breaches": breaches,
        }
        self.db.set_state("kibot_kpi_snapshot", json.dumps(payload))

        if save_history:
            with self.db.get_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO kpi_history (
                        kpi_grade, total_equity_idr, realized_net_profit_idr, win_rate_pct,
                        fee_to_gross_profit_ratio, max_drawdown_pct, active_strategy_name,
                        coins_scanned_count, breaches_json, snapshot_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        grade,
                        payload["total_equity_idr"],
                        realized_net,
                        win_rate,
                        fee_ratio,
                        max_dd,
                        payload["active_strategy_name"],
                        coins_scanned,
                        json.dumps(breaches),
                        json.dumps(payload),
                    ),
                )
                conn.commit()
        return payload
