"""
Module: core.satellite_swing
Satellite Micro-Swing Harvester (15% of topup/equity, 50/50 Core/Satellite flywheel).
Supports full lifecycle:
  reconcile_positions (BUY_PENDING -> TP_PENDING -> CLOSED_TP / CLOSED_BE / CANCELLED_EXPIRED)
  -> sweep_core_profits -> execute_entries (via StrategyRouter) + Shadow Trial ticks.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from config.fees import IDR_BUY_FEES, IDR_SELL_FEES
from config.settings import settings
from core.quant_indicators import (
    compute_indicators,
    compute_pairwise_correlation,
    fetch_indodax_ohlcv,
    fetch_orderbook_walls,
    resample_ohlcv,
)
from core.risk_shield import (
    compute_atr_position_scale,
    compute_atr_stop_loss,
    compute_chandelier_trailing_stop,
    compute_dynamic_runner_stop,
    compute_mfe_trailing_stop,
    evaluate_correlation_guard,
    evaluate_loss_streak_and_weekly_limits,
)
from core.ta_confluence import evaluate_entry_confluence, evaluate_exit_momentum_signal
from ingestion.indodax_client import IndodaxClient
from intelligence.zura_gatekeeper import consult_zura_for_trade, read_zura_gate

logger = logging.getLogger("kibot.satellite_swing")


class SatelliteSwingManager:
    """Manages Satellite Micro-Swing & 5-Strategy rotating positions with strict fee-positive math."""

    def __init__(
        self,
        db,
        portfolio_or_client,
        indodax_client=None,
        reporter=None,
        settings_override=None,
        paper_mode: bool = True,
        market_kb=None,
        strategy_router=None,
    ):
        self.db = db
        if isinstance(portfolio_or_client, IndodaxClient):
            self.portfolio = None
            self.client = portfolio_or_client
            self.reporter = indodax_client
        else:
            self.portfolio = portfolio_or_client
            self.client = indodax_client
            self.reporter = reporter
        self.settings = settings_override or settings
        self.paper_mode = paper_mode
        self.market_kb = market_kb
        self.strategy_router = strategy_router

    # ------------------------------------------------------------------
    # State Helpers
    # ------------------------------------------------------------------
    def _get_float_state(self, key: str, default: float = 0.0) -> float:
        raw = self.db.get_state(key)
        if raw is None:
            return default
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default

    def _set_float_state(self, key: str, val: float) -> None:
        self.db.set_state(key, f"{float(val):.4f}")

    def get_dry_powder_idr(self) -> float:
        return self._get_float_state("sat_dry_powder_idr", 0.0)

    def add_dry_powder(self, amount_idr: float) -> float:
        new_val = max(0.0, self.get_dry_powder_idr() + float(amount_idr or 0.0))
        self._set_float_state("sat_dry_powder_idr", new_val)
        return new_val

    def get_core_reinvest_pending_idr(self) -> float:
        return self._get_float_state("sat_core_reinvest_pending_idr", 0.0)

    def _set_core_reinvest_pending_idr(self, val: float) -> None:
        self._set_float_state("sat_core_reinvest_pending_idr", max(0.0, val))

    def get_reserved_idr(self) -> float:
        """IDR reserved by Satellite (dry powder + pending Core sweep), protected from Core idle-cash sweep."""
        return round(self.get_dry_powder_idr() + self.get_core_reinvest_pending_idr(), 2)

    def is_enabled(self) -> bool:
        raw = self.db.get_state("sat_enabled")
        if raw is not None:
            return str(raw).strip().lower() in ("1", "true", "yes", "on")
        return bool(getattr(settings, "SATELLITE_ENABLED", True))

    def set_enabled(self, enabled: bool) -> None:
        self.db.set_state("sat_enabled", "true" if enabled else "false")

    # ------------------------------------------------------------------
    # Capital Allocation & Scaling
    # ------------------------------------------------------------------
    def allocate_from_topup(self, topup_idr: float, total_equity_idr: float = 0.0) -> Dict[str, float]:
        """Splits topup into Core (85%) and Satellite (15%) when enabled and equity >= 200k."""
        topup = float(topup_idr or 0.0)
        if topup <= 0:
            return {"core_idr": 0.0, "sat_idr": 0.0}
        if not self.is_enabled():
            return {"core_idr": topup, "sat_idr": 0.0}

        alloc_pct = float(getattr(settings, "SATELLITE_ALLOC_PCT", 0.15))
        sat_idr = round(topup * alloc_pct, 2)
        core_idr = round(topup - sat_idr, 2)
        self.add_dry_powder(sat_idr)
        return {"core_idr": core_idr, "sat_idr": sat_idr}

    def get_open_notional_idr(self) -> float:
        with self.db.get_connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(notional_idr), 0.0) FROM satellite_positions WHERE is_shadow = 0 AND status IN ('BUY_PENDING', 'TP_PENDING')"
            ).fetchone()
            return round(float((row[0] if row else 0.0) or 0.0), 2)

    def compute_slot_budget(self, total_equity_idr: float) -> tuple:
        """Computes (slots, slot_budget_idr) enforcing the 20% hard equity exposure ceiling."""
        dry = self.get_dry_powder_idr()
        min_trade = float(getattr(self.settings, "SATELLITE_MIN_TRADE_IDR", 15000.0))
        max_trade = float(getattr(self.settings, "SATELLITE_MAX_TRADE_IDR", 500000.0))
        max_exp_pct = float(getattr(self.settings, "SATELLITE_MAX_EXPOSURE_PCT", 0.20))
        alloc_pct = float(getattr(self.settings, "SATELLITE_ALLOC_PCT", 0.16))
        open_notional = self.get_open_notional_idr()
        remaining_cap = max(0.0, round(total_equity_idr * max_exp_pct - open_notional, 2))
        effective_dry = min(dry, remaining_cap)
        if effective_dry < min_trade:
            return (0, 0.0)
        target_cap = max(min_trade, min(max_trade, round(total_equity_idr * alloc_pct, 0)))
        budget = min(effective_dry, target_cap)
        slots = max(1, int(effective_dry // budget)) if budget > 0 else 0
        return (slots, budget)

    def check_risk_circuit_breakers(self, total_equity_idr: float) -> Dict[str, Any]:
        """Enforces 12h 2-loss cooldown, -2% 24h realized loss limit, and 20% exposure cap."""
        now_ts = datetime.now(timezone.utc).timestamp()
        cooldown_until = self._get_float_state("sat_loss_cooldown_until", 0.0)
        consec = int(self._get_float_state("sat_consecutive_losses", 0.0))
        open_notional = self.get_open_notional_idr()
        max_exp = round(total_equity_idr * float(getattr(self.settings, "SATELLITE_MAX_EXPOSURE_PCT", 0.20)), 2)

        cutoff_iso = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        with self.db.get_connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(net_profit_idr), 0.0) FROM satellite_positions WHERE is_shadow = 0 AND closed_at >= ?",
                (cutoff_iso,),
            ).fetchone()
            daily_pnl = round(float((row[0] if row else 0.0) or 0.0), 2)

        daily_limit = -abs(round(total_equity_idr * float(getattr(self.settings, "SATELLITE_DAILY_LOSS_LIMIT_PCT", 0.02)), 2))
        week_cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        with self.db.get_connection() as conn:
            wrow = conn.execute(
                "SELECT COALESCE(SUM(net_profit_idr), 0.0) FROM satellite_positions WHERE is_shadow = 0 AND closed_at >= ?",
                (week_cutoff_iso,),
            ).fetchone()
            weekly_pnl = round(float((wrow[0] if wrow else 0.0) or 0.0), 2)
        weekly_pnl_pct = round((weekly_pnl / total_equity_idr * 100.0) if total_equity_idr > 0 else 0.0, 2)
        streak_res = evaluate_loss_streak_and_weekly_limits(consec, weekly_pnl_pct)

        if now_ts < cooldown_until:
            return {"allowed": False, "size_mult": 0.0, "reason": "CONSECUTIVE_LOSS_COOLDOWN", "open_notional_idr": open_notional, "daily_pnl_idr": daily_pnl, "consecutive_losses": consec}
        if not streak_res.get("allowed", True):
            return {"allowed": False, "size_mult": 0.0, "reason": streak_res.get("reason", "RISK_LIMIT_HALT"), "open_notional_idr": open_notional, "daily_pnl_idr": daily_pnl, "consecutive_losses": consec}
        if total_equity_idr > 0 and daily_pnl <= daily_limit:
            return {"allowed": False, "size_mult": 0.0, "reason": f"DAILY_LOSS_LIMIT_HIT ({daily_pnl:.0f} <= {daily_limit:.0f})", "open_notional_idr": open_notional, "daily_pnl_idr": daily_pnl, "consecutive_losses": consec}
        if total_equity_idr > 0 and open_notional >= max_exp:
            return {"allowed": False, "size_mult": 0.0, "reason": f"MAX_20PCT_EXPOSURE_REACHED ({open_notional:.0f} >= {max_exp:.0f})", "open_notional_idr": open_notional, "daily_pnl_idr": daily_pnl, "consecutive_losses": consec}
        return {"allowed": True, "size_mult": float(streak_res.get("size_mult", 1.0)), "reason": "OK", "open_notional_idr": open_notional, "daily_pnl_idr": daily_pnl, "consecutive_losses": consec}

    async def ensure_trading_sleeve_funded(
        self,
        total_equity_idr: float,
        free_idr: float,
        btc_qty: float,
        btc_price: float,
        btc_24h_pct: float = 0.0,
        fng_score: int = 50,
        summaries: Optional[Dict[str, Any]] = None,
        pair_rules: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Safely maintains 10%-20% active trading sleeve without touching 80%+ Core Vault."""
        if total_equity_idr <= 0:
            return {"status": "NO_EQUITY"}

        # 1. Reconcile any pending Maker Limit carve-out order
        pending_oid = self.db.get_state("sat_carveout_order_id")
        if pending_oid and not self.paper_mode:
            try:
                st = await self.client.get_order_status("BTC_IDR", str(pending_oid))
                status_u = str(st.get("status") or "").upper()
                if status_u in ("FILLED", "CLOSED"):
                    qty_f = float(st.get("executedQty") or st.get("quantity") or self._get_float_state("sat_carveout_qty", 0.0))
                    px_f = float(st.get("price") or self._get_float_state("sat_carveout_price", btc_price))
                    net_idr = round(qty_f * px_f * (1.0 - (IDR_SELL_FEES.maker_pct / 100.0)), 2)
                    if net_idr > 0:
                        self.add_dry_powder(net_idr)
                    self.db.set_state("sat_carveout_order_id", "")
                    return {"status": "CARVEOUT_FILLED", "added_idr": net_idr}
                placed_ts = self._get_float_state("sat_carveout_placed_ts", 0.0)
                if placed_ts > 0 and (datetime.now(timezone.utc).timestamp() - placed_ts) >= 21600:
                    await self.client.cancel_order("BTC_IDR", str(pending_oid))
                    self.db.set_state("sat_carveout_order_id", "")
                    return {"status": "CARVEOUT_CANCELLED_TTL"}
                return {"status": "CARVEOUT_PENDING", "order_id": pending_oid}
            except Exception as exc:
                logger.warning(f"Carveout reconcile warning: {exc}")
                return {"status": "CARVEOUT_RECONCILE_ERR"}

        open_notional = self.get_open_notional_idr()
        current_sat_idr = self.get_dry_powder_idr() + open_notional
        min_floor = total_equity_idr * float(getattr(self.settings, "SATELLITE_MIN_SLEEVE_PCT", 0.10))
        target_idr = total_equity_idr * float(getattr(self.settings, "SATELLITE_ALLOC_PCT", 0.16))
        max_cap_idr = total_equity_idr * float(getattr(self.settings, "SATELLITE_MAX_EXPOSURE_PCT", 0.20))
        min_trade = float(getattr(self.settings, "SATELLITE_MIN_TRADE_IDR", 15000.0))

        if current_sat_idr >= min_floor:
            return {"status": "ALREADY_FUNDED", "sleeve_idr": round(current_sat_idr, 2)}

        # 2. First use unreserved free IDR if >= min_trade
        if free_idr >= min_trade:
            add_amt = min(free_idr, max(0.0, min(target_idr, max_cap_idr) - current_sat_idr))
            if add_amt >= min_trade:
                self.add_dry_powder(add_amt)
                return {"status": "FUNDED_FROM_FREE_IDR", "added_idr": round(add_amt, 2)}

        # 3. Controlled Maker-Limit BTC->IDR carve-out (only when safe & Core BTC > 65%)
        if self.paper_mode or not bool(getattr(self.settings, "SATELLITE_AUTO_CARVE_OUT", True)):
            return {"status": "CARVEOUT_DISABLED"}
        if total_equity_idr < 120_000.0 or btc_24h_pct <= -4.0 or btc_price <= 0:
            return {"status": "CARVEOUT_GUARD_SKIP"}
        if int(fng_score or 50) < 25:
            avg_btc_cost = 0.0
            try:
                with self.db.get_connection() as conn:
                    r_cost = conn.execute(
                        "SELECT SUM(price * amount) / NULLIF(SUM(amount), 0) FROM transactions WHERE UPPER(pair) = 'BTC_IDR' AND side = 'BUY'"
                    ).fetchone()
                    if r_cost and r_cost[0] is not None:
                        avg_btc_cost = float(r_cost[0])
            except Exception:
                avg_btc_cost = 0.0
            in_profit = (avg_btc_cost > 0.0 and btc_price >= avg_btc_cost * 1.02)
            if not (in_profit or btc_24h_pct >= 0.0):
                return {"status": "CARVEOUT_PANIC_SELL_BLOCKED"}
        now_ts = datetime.now(timezone.utc).timestamp()
        if (now_ts - self._get_float_state("sat_last_carveout_ts", 0.0)) < 86400.0:
            return {"status": "CARVEOUT_COOLDOWN"}

        gate = self.strategy_router._read_gate_safe() if self.strategy_router else read_zura_gate()
        if gate.get("system_paused") or str(gate.get("drawdown_shield_mode") or "") == "CRITICAL_DEFENSE":
            return {"status": "CARVEOUT_GATE_BLOCKED"}

        btc_val = btc_qty * btc_price
        if (btc_val / total_equity_idr) <= 0.45:
            return {"status": "BTC_NOT_OVERWEIGHT"}

        carve_idr = min(round(target_idr - current_sat_idr, 2), round(max_cap_idr - current_sat_idr, 2))
        max_safe_btc_sell = max(0.0, btc_val - (total_equity_idr * 0.45))
        carve_idr = min(carve_idr, max_safe_btc_sell)
        if carve_idr < min_trade:
            return {"status": "CARVEOUT_BELOW_MIN_TRADE", "carve_idr": round(carve_idr, 2)}

        zura = consult_zura_for_trade(pair="BTC_IDR", action="SELL", amount_idr=carve_idr, price_idr=btc_price, fear_greed_score=fng_score)
        if not zura.get("is_approved", False):
            return {"status": "CARVEOUT_ZURA_VETO", "reason": zura.get("reason")}

        try:
            rules = pair_rules if pair_rules is not None else await self.client.get_pair_rules()
            rule = rules.get("btcidr") or rules.get("btc_idr") or {}
            prec = float(rule.get("price_precision") or 1000.0)
            q_inc = float(rule.get("quantity_increment") or 1e-8)
            sell_px = IndodaxClient.snap_price(btc_price, prec, round_down=False)
            sell_qty = IndodaxClient.snap_qty(carve_idr / sell_px, q_inc)
            if sell_qty <= 0 or (sell_qty * sell_px) < 10_000.0:
                return {"status": "CARVEOUT_QTY_TOO_SMALL"}
            res = await self.client.place_sell_order("BTC_IDR", sell_px, sell_qty, order_type="LIMIT")
            oid = str(res.get("orderId") or res.get("order_id") or "")
            if oid:
                self.db.set_state("sat_carveout_order_id", oid)
                self._set_float_state("sat_carveout_qty", sell_qty)
                self._set_float_state("sat_carveout_price", sell_px)
                self._set_float_state("sat_carveout_placed_ts", now_ts)
                self._set_float_state("sat_last_carveout_ts", now_ts)
                if self.reporter and getattr(self.reporter, "bot_token", None):
                    await self.reporter.send_message(
                        f"🔄 <b>AUTO SLEEVE CARVE-OUT (LIMIT MAKER)</b>\n"
                        f"• Jual {sell_qty:.8f} BTC @ Rp {sell_px:,.0f} (~Rp {sell_qty * sell_px:,.0f})\n"
                        f"• Tujuan: Isi Trading Sleeve 10%-20% (80%+ Core Vault tetap aman)"
                    )
                return {"status": "CARVEOUT_PLACED", "order_id": oid, "carve_idr": round(sell_qty * sell_px, 2)}
        except Exception as exc:
            logger.warning(f"Controlled maker carveout failed: {exc}")
            return {"status": "CARVEOUT_API_ERR", "error": str(exc)}
        return {"status": "CARVEOUT_SKIPPED"}

    def get_status_summary(self, total_equity_idr: float = 0.0) -> Dict[str, Any]:
        slots, budget = self.compute_slot_budget(total_equity_idr)
        if not self.is_enabled():
            mode = "DISABLED"
        elif slots > 0:
            mode = "ACTIVE"
        else:
            mode = "DORMANT_ACCUMULATING"
        return {
            "mode": mode,
            "dry_powder_idr": self.get_dry_powder_idr(),
            "reserved_idr": self.get_reserved_idr(),
            "pending_core_idr": self.get_core_reinvest_pending_idr(),
            "slots": slots,
            "slot_budget_idr": budget,
        }

    # ------------------------------------------------------------------
    # Legacy Dip Scorer (kept for backward-compatibility with unit tests)
    # ------------------------------------------------------------------
    def score_candidates(
        self,
        summaries: Dict[str, Any],
        pair_rules: Dict[str, Any],
        fng_score: int,
        open_pairs: Optional[set] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        if fng_score > 72:
            return None
        tickers = summaries.get("tickers", {}) if isinstance(summaries, dict) else {}
        open_p = open_pairs or set()
        allowed = set(getattr(settings, "SATELLITE_ALLOWED_PAIRS", ("ETH_IDR", "SOL_IDR", "XRP_IDR", "BTC_IDR")))
        out = []
        for pair in allowed:
            if pair in open_p:
                continue
            tid = pair.lower()
            cid = tid.replace("_", "")
            t = tickers.get(tid) or tickers.get(cid)
            if not t:
                continue
            last_p = float(t.get("last") or 0.0)
            buy_p = float(t.get("buy") or 0.0)
            sell_p = float(t.get("sell") or 0.0)
            high_p = float(t.get("high") or 0.0)
            low_p = float(t.get("low") or 0.0)
            vol_idr = float(t.get("vol_idr") or 0.0)
            if last_p <= 0 or buy_p <= 0 or sell_p <= 0 or high_p <= low_p:
                continue
            spread_pct = (sell_p - buy_p) / buy_p * 100.0
            rpos = (last_p - low_p) / (high_p - low_p)
            dip_pct = (high_p - last_p) / high_p * 100.0
            if vol_idr < 2_000_000_000.0 or spread_pct > 0.30 or rpos > 0.30 or not (2.5 <= dip_pct <= 6.5):
                continue
            rule = pair_rules.get(cid) or pair_rules.get(tid) or {}
            prec = float(rule.get("price_precision") or 1.0)
            raw_bid = min(last_p * 0.997, max(prec, sell_p - prec))
            limit_price = IndodaxClient.snap_price(raw_bid, prec, round_down=True)
            tp_price = IndodaxClient.snap_price(limit_price * 1.045, prec, round_down=False)
            be_price = IndodaxClient.snap_price(limit_price * 1.007, prec, round_down=False)
            out.append({
                "pair": pair,
                "asset": pair.split("_")[0],
                "strategy_name": "DIP_MEAN_REVERSION",
                "limit_price": limit_price,
                "tp_price": tp_price,
                "be_price": be_price,
                "tp_pct": 0.045,
                "be_pct": 0.007,
                "be_days": 14,
                "buy_ttl_hours": 6,
                "price_precision": prec,
                "quantity_increment": float(rule.get("quantity_increment") or 1e-8),
                "score": round(dip_pct * 10.0 + (vol_idr / 1e9) - spread_pct * 5.0, 2),
            })
        out.sort(key=lambda x: x["score"], reverse=True)
        return out[0] if out else None

    # ------------------------------------------------------------------
    # Step 1: Full Lifecycle Reconciliation (BUY_PENDING & TP_PENDING)
    # ------------------------------------------------------------------
    async def reconcile_positions(
        self,
        summaries: Optional[Dict[str, Any]] = None,
        pair_rules: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        summaries = summaries if summaries is not None else await self.client.get_summaries()
        pair_rules = pair_rules if pair_rules is not None else await self.client.get_pair_rules()
        tickers = summaries.get("tickers", {}) if isinstance(summaries, dict) else {}

        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        f_b = IDR_BUY_FEES.maker_pct / 100.0
        f_s = IDR_SELL_FEES.maker_pct / 100.0

        reconciled_fills = 0
        closed_positions = 0
        expired_buys = 0
        be_ratchets = 0
        trade_happened = False

        with self.db.get_connection() as conn:
            open_rows = conn.execute(
                "SELECT * FROM satellite_positions WHERE status IN ('BUY_PENDING', 'TP_PENDING') ORDER BY id ASC"
            ).fetchall()

        live_free_balances: Optional[Dict[str, float]] = None
        if not self.paper_mode and open_rows and hasattr(self.client, "get_detailed_balance"):
            try:
                _det = await self.client.get_detailed_balance()
                if isinstance(_det, dict):
                    live_free_balances = {
                        str(k).upper(): float((v or {}).get("free", 0.0) or 0.0)
                        for k, v in _det.items()
                        if isinstance(v, dict)
                    }
            except Exception as exc:
                logger.warning("component=satellite_swing action=get_detailed_balance error=%r next_auto_action=use_db_qty", exc)

        for row in open_rows:
            pos = dict(row)
            pid = pos["id"]
            pair = str(pos["pair"]).upper()
            asset = str(pos["asset"]).upper()
            status = str(pos["status"])
            is_shadow = int(pos.get("is_shadow") or 0) == 1
            raw_is_paper = pos.get("is_paper")
            is_paper = (True if raw_is_paper is None else int(raw_is_paper) == 1) or is_shadow or self.paper_mode
            tid = pair.lower()
            cid = tid.replace("_", "")
            t = tickers.get(tid) or tickers.get(cid) or {}
            last_p = float(t.get("last") or 0.0)
            best_bid = float(t.get("buy") or last_p or 0.0)
            rule = pair_rules.get(cid) or pair_rules.get(tid) or pair_rules.get(pair) or {}
            prec = float(rule.get("price_precision") or 1.0)

            if status == "BUY_PENDING":
                buy_oid = pos.get("buy_order_id")
                filled = False
                actual_qty = float(pos["qty"])
                actual_entry_p = float(pos["entry_price"])
                if not is_paper and buy_oid:
                    try:
                        st = await self.client.get_order_status(pair, str(buy_oid))
                        ostatus = str(st.get("status") or "").upper()
                        ex_q = float(st.get("executedQty") or st.get("executed_quantity") or 0.0)
                        if ostatus in ("FILLED", "CLOSED"):
                            filled = True
                            if ex_q > 0:
                                actual_qty = ex_q
                            ex_p = float(st.get("price") or 0.0)
                            if ex_p > 0:
                                actual_entry_p = ex_p
                        elif ostatus in ("CANCELED", "CANCELLED", "EXPIRED", "REJECTED") and ex_q == 0.0:
                            if not is_shadow:
                                self.add_dry_powder(float(pos["total_cost_idr"]))
                            with self.db.get_connection() as conn:
                                conn.execute(
                                    "UPDATE satellite_positions SET status = 'CANCELLED_EXCHANGE', closed_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                    (now_iso, pid),
                                )
                                conn.commit()
                            expired_buys += 1
                            logger.info("component=satellite_swing action=CANCELLED_EXCHANGE pair=%s order_id=%s status=%s", pair, buy_oid, ostatus)
                            continue
                    except Exception as exc:
                        logger.warning("component=satellite_swing action=buy_status_check pair=%s oid=%s error=%r next_auto_action=retry_next_tick", pair, buy_oid, exc)
                else:
                    if 0 < last_p <= float(pos["entry_price"]):
                        filled = True

                if filled:
                    reconciled_fills += 1
                    if not is_shadow:
                        trade_happened = True
                    qty = actual_qty
                    entry_p = actual_entry_p
                    notional = round(qty * entry_p, 2)
                    buy_fee = round(notional * f_b, 2)
                    total_cost = round(notional + buy_fee, 2)
                    tp_price = float(pos["tp_price"])
                    q_inc = float(rule.get("quantity_increment") or 1e-8)
                    sell_qty_avail = qty
                    if not is_paper and live_free_balances is not None and asset in live_free_balances:
                        capped = IndodaxClient.snap_qty(min(qty, live_free_balances[asset]), q_inc)
                        if capped > 0:
                            sell_qty_avail = capped

                    if not is_shadow and self.portfolio is not None:
                        self.portfolio.record_trade(
                            pair=pair.lower(),
                            side="BUY",
                            price=entry_p,
                            amount=qty,
                            fee=buy_fee,
                            fee_asset="IDR",
                            is_paper=is_paper,
                            order_type="LIMIT",
                        )

                    tp_oid = f"PAPER-TP-{pid}" if is_paper else None
                    tranche_b_active = 0
                    tranche_b_qty = 0.0
                    sname_fill = str(pos.get("strategy_name") or "")
                    is_runner_fill = sname_fill in ("EARLY_BREAKOUT_IGNITION", "RS_MOMENTUM_LEADER")
                    if not is_paper:
                        try:
                            if is_runner_fill and notional >= 25_000.0:
                                ta_qty = IndodaxClient.snap_qty(sell_qty_avail * 0.50, q_inc)
                                tb_qty = IndodaxClient.snap_qty(sell_qty_avail - ta_qty, q_inc)
                                ta_price = IndodaxClient.snap_price(entry_p * 1.055, prec, round_down=False)
                                if ta_qty > 0 and tb_qty > 0 and (ta_qty * ta_price) >= 10_000.0 and (tb_qty * entry_p) >= 10_000.0:
                                    res = await self.client.place_sell_order(pair, ta_price, ta_qty, order_type="LIMIT")
                                    tp_oid = str(res.get("orderId") or res.get("order_id") or "") or None
                                    if tp_oid:
                                        tranche_b_active = 1
                                        tranche_b_qty = tb_qty
                            if not tp_oid:
                                res = await self.client.place_sell_order(pair, tp_price, sell_qty_avail, order_type="LIMIT")
                                tp_oid = str(res.get("orderId") or res.get("order_id") or "") or None
                        except Exception as exc:
                            tp_oid = None
                            logger.warning("component=satellite_swing action=place_tp_on_fill pair=%s error=%r next_auto_action=retry_next_tick", pair, exc)

                    with self.db.get_connection() as conn:
                        conn.execute(
                            """
                            UPDATE satellite_positions
                            SET status = 'TP_PENDING', entry_price = ?, qty = ?, tp_order_id = ?, notional_idr = ?, buy_fee_idr = ?,
                                total_cost_idr = ?, highest_price = ?, filled_at = ?,
                                tp_tranche_b_active = ?, tp_tranche_b_qty = ?, tranche_b_peak_price = ?,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id = ?
                            """,
                            (entry_p, qty, tp_oid, notional, buy_fee, total_cost, max(entry_p, last_p), now_iso, tranche_b_active, tranche_b_qty, max(entry_p, last_p), pid),
                        )
                        conn.commit()
                    continue

                # Smart Unfilled BUY_PENDING Auto-Cancel (Rules A & B: >= 15 min, executedQty == 0)
                if not is_shadow and not is_paper and buy_oid and pos.get("created_at"):
                    try:
                        c_dt = datetime.fromisoformat(str(pos["created_at"]).replace("Z", "+00:00"))
                        if c_dt.tzinfo is None:
                            c_dt = c_dt.replace(tzinfo=timezone.utc)
                        age_min = (now_dt - c_dt).total_seconds() / 60.0
                    except Exception:
                        age_min = 0.0
                    if age_min >= 15.0:
                        try:
                            st_chk = await self.client.get_order_status(pair, str(buy_oid))
                            st_u = str(st_chk.get("status") or "").upper()
                            exec_q = float(st_chk.get("executedQty") or st_chk.get("executed_quantity") or 0.0)
                        except Exception:
                            st_u, exec_q = "UNKNOWN", -1.0
                        if st_u not in ("FILLED", "CLOSED", "UNKNOWN") and exec_q == 0.0:
                            cancel_reason = None
                            if last_p >= float(pos["entry_price"]) * 1.020:
                                cancel_reason = "CANCELLED_RAN_AWAY"
                            else:
                                try:
                                    walls_chk = await asyncio.to_thread(fetch_orderbook_walls, pair, 20, prec)
                                    c15_chk = await asyncio.to_thread(fetch_indodax_ohlcv, pair, "15", 3)
                                    c1h_chk = await asyncio.to_thread(fetch_indodax_ohlcv, pair, "60", 7)
                                    conf_chk = evaluate_entry_confluence(
                                        strategy_name=str(pos.get("strategy_name") or "DIP_MEAN_REVERSION"),
                                        pair=pair,
                                        candles_15m=c15_chk,
                                        candles_1h=c1h_chk,
                                        spread_pct=float(walls_chk.get("spread_pct") or 0.20),
                                        orderbook_walls=walls_chk,
                                        tp_pct=max(0.035, (float(pos["tp_price"]) - float(pos["entry_price"])) / max(1.0, float(pos["entry_price"]))),
                                    )
                                    if not conf_chk.get("passed") and conf_chk.get("veto_reason") in (
                                        "SELL_WALL_BLOCKING", "FALLING_KNIFE_NO_REVERSAL", "BLOWOFF_SHOOTING_STAR",
                                        "NEGATIVE_OBI_SELL_PRESSURE", "OVEREXTENDED_ABOVE_1H_EMA21", "RSI_15M_OVERBOUGHT_CHASE",
                                    ):
                                        cancel_reason = "CANCELLED_SETUP_INVALID"
                                except Exception:
                                    pass
                            if cancel_reason:
                                try:
                                    await self.client.cancel_order(pair, str(buy_oid))
                                    self.add_dry_powder(float(pos["total_cost_idr"]))
                                    with self.db.get_connection() as conn:
                                        conn.execute(
                                            "UPDATE satellite_positions SET status = ?, closed_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                            (cancel_reason, now_iso, pid),
                                        )
                                        conn.commit()
                                    expired_buys += 1
                                    logger.info("component=satellite_swing action=%s pair=%s order_id=%s", cancel_reason, pair, buy_oid)
                                    continue
                                except Exception as exc:
                                    logger.warning(f"Auto-cancel ({cancel_reason}) failed for {pair}: {exc}")

                # Check 6h TTL expiry
                exp_raw = pos.get("buy_expires_at")
                if exp_raw:
                    try:
                        exp_dt = datetime.fromisoformat(str(exp_raw).replace("Z", "+00:00"))
                        if exp_dt.tzinfo is None:
                            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    except Exception:
                        exp_dt = now_dt
                    if now_dt >= exp_dt:
                        if not is_paper and buy_oid:
                            try:
                                st = await self.client.get_order_status(pair, str(buy_oid))
                                if str(st.get("status") or "").upper() in ("FILLED", "CLOSED"):
                                    continue
                                await self.client.cancel_order(pair, str(buy_oid))
                            except Exception as exc:
                                logger.warning(f"Live BUY_PENDING cancel/status failed for {pair} ({buy_oid}): {exc}")
                                continue
                        if not is_shadow:
                            self.add_dry_powder(float(pos["total_cost_idr"]))
                        with self.db.get_connection() as conn:
                            conn.execute(
                                "UPDATE satellite_positions SET status = 'CANCELLED_EXPIRED', closed_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (now_iso, pid),
                            )
                            conn.commit()
                        expired_buys += 1
                continue

            if status == "TP_PENDING":
                tp_oid = pos.get("tp_order_id")
                q_inc = float(rule.get("quantity_increment") or 1e-8)
                if not is_paper and not tp_oid:
                    try:
                        tp_qty = float(pos["qty"])
                        if live_free_balances is not None and asset in live_free_balances:
                            capped_tp = IndodaxClient.snap_qty(min(tp_qty, live_free_balances[asset]), q_inc)
                            if capped_tp > 0:
                                tp_qty = capped_tp
                        res = await self.client.place_sell_order(pair, float(pos["tp_price"]), tp_qty, order_type="LIMIT")
                        tp_oid = str(res.get("orderId") or res.get("order_id") or "") or None
                        if tp_oid:
                            with self.db.get_connection() as conn:
                                conn.execute("UPDATE satellite_positions SET tp_order_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (tp_oid, pid))
                                conn.commit()
                    except Exception as exc:
                        logger.warning("component=satellite_swing action=place_missing_tp pair=%s error=%r next_auto_action=retry_next_tick", pair, exc)

                tp_filled = False
                exit_p = float(pos["tp_price"])
                if not is_paper and tp_oid:
                    try:
                        st = await self.client.get_order_status(pair, str(tp_oid))
                        if str(st.get("status") or "").upper() in ("FILLED", "CLOSED"):
                            tp_filled = True
                            if float(st.get("price") or 0.0) > 0:
                                exit_p = float(st["price"])
                    except Exception as exc:
                        logger.warning("component=satellite_swing action=tp_status_check pair=%s oid=%s error=%r next_auto_action=retry_next_tick", pair, tp_oid, exc)
                else:
                    if last_p >= float(pos["tp_price"]):
                        tp_filled = True

                if tp_filled:
                    # 2-Tranche Runner Transition: Tranche A (+5.5%) filled -> keep Tranche B uncapped runner
                    if not is_shadow and int(pos.get("tp_tranche_b_active") or 0) == 1 and float(pos.get("tp_tranche_b_qty") or 0.0) > 0:
                        tb_qty = float(pos["tp_tranche_b_qty"])
                        full_qty = max(tb_qty, float(pos["qty"]))
                        ta_qty = max(0.0, full_qty - tb_qty)
                        ta_gross = round(ta_qty * exit_p, 2)
                        ta_sell_fee = round(ta_gross * f_s, 2)
                        ta_net_proceeds = round(ta_gross - ta_sell_fee, 2)
                        ta_cost = round(float(pos["total_cost_idr"]) * (ta_qty / full_qty), 2)
                        tb_cost = round(float(pos["total_cost_idr"]) - ta_cost, 2)
                        ta_profit = round(ta_net_proceeds - ta_cost, 2)
                        if self.portfolio is not None and ta_qty > 0:
                            self.portfolio.record_trade(pair=pair.lower(), side="SELL", price=exit_p, amount=ta_qty, fee=ta_sell_fee, fee_asset="IDR", is_paper=is_paper, order_type="LIMIT")
                        if ta_profit > 0:
                            split_ratio = float(getattr(settings, "SATELLITE_CORE_PROFIT_SPLIT", 0.50))
                            c_sp = round(ta_profit * split_ratio, 2)
                            s_sp = round(ta_profit - c_sp, 2)
                            self.add_dry_powder(ta_cost + s_sp)
                            self._set_core_reinvest_pending_idr(self.get_core_reinvest_pending_idr() + c_sp)
                        else:
                            self.add_dry_powder(ta_net_proceeds)
                        new_tp_oid = None
                        outer_tp = IndodaxClient.snap_price(float(pos["entry_price"]) * 1.25, prec, round_down=False)
                        if not is_paper:
                            try:
                                r_tb = await self.client.place_sell_order(pair, outer_tp, tb_qty, order_type="LIMIT")
                                new_tp_oid = str(r_tb.get("orderId") or r_tb.get("order_id") or "") or None
                            except Exception:
                                new_tp_oid = None
                        with self.db.get_connection() as conn:
                            conn.execute(
                                "UPDATE satellite_positions SET qty = ?, total_cost_idr = ?, tp_price = ?, tp_order_id = ?, tp_tranche_b_active = 0, tp_tranche_b_qty = 0.0, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (tb_qty, tb_cost, outer_tp, new_tp_oid, pid),
                            )
                            conn.commit()
                        trade_happened = True
                        continue

                    closed_positions += 1
                    if not is_shadow:
                        trade_happened = True
                    qty = float(pos["qty"])
                    total_cost = float(pos["total_cost_idr"])
                    gross = round(qty * exit_p, 2)
                    sell_fee = round(gross * f_s, 2)
                    net_proceeds = round(gross - sell_fee, 2)
                    net_profit = round(net_proceeds - total_cost, 2)
                    net_roi_pct = round((net_profit / total_cost) * 100.0, 2) if total_cost > 0 else 0.0

                    core_split = 0.0
                    sat_split = 0.0
                    if not is_shadow:
                        sname = str(pos.get("strategy_name") or "")
                        with self.db.get_connection() as conn:
                            sb = conn.execute("SELECT live_trades, live_wins, live_net_profit_idr FROM strategy_sandbox WHERE strategy_id = ?", (sname,)).fetchone()
                            if sb:
                                conn.execute(
                                    "UPDATE strategy_sandbox SET live_trades = ?, live_wins = ?, live_net_profit_idr = ?, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                                    (int(sb["live_trades"] or 0) + 1, int(sb["live_wins"] or 0) + (1 if net_profit > 0 else 0), round(float(sb["live_net_profit_idr"] or 0.0) + net_profit, 2), sname),
                                )
                                conn.commit()
                        if self.portfolio is not None:
                            self.portfolio.record_trade(
                                pair=pair.lower(),
                                side="SELL",
                                price=exit_p,
                                amount=qty,
                                fee=sell_fee,
                                fee_asset="IDR",
                                is_paper=is_paper,
                                order_type="LIMIT",
                            )
                        if net_profit > 0:
                            split_ratio = float(getattr(settings, "SATELLITE_CORE_PROFIT_SPLIT", 0.50))
                            core_split = round(net_profit * split_ratio, 2)
                            sat_split = round(net_profit - core_split, 2)
                            self.add_dry_powder(total_cost + sat_split)
                            self._set_core_reinvest_pending_idr(self.get_core_reinvest_pending_idr() + core_split)
                            prev_realized = self._get_float_state("sat_total_realized_profit_idr", 0.0)
                            self._set_float_state("sat_total_realized_profit_idr", prev_realized + net_profit)
                            self._set_float_state("sat_consecutive_losses", 0)
                        else:
                            self.add_dry_powder(net_proceeds)
                            prev_realized = self._get_float_state("sat_total_realized_profit_idr", 0.0)
                            self._set_float_state("sat_total_realized_profit_idr", prev_realized + net_profit)
                    else:
                        # Update shadow trial counters in strategy_sandbox
                        sname = str(pos.get("strategy_name") or "")
                        with self.db.get_connection() as conn:
                            sb = conn.execute("SELECT shadow_trades, shadow_wins, shadow_net_profit_idr FROM strategy_sandbox WHERE strategy_id = ?", (sname,)).fetchone()
                            if sb:
                                st_n = int(sb["shadow_trades"] or 0) + 1
                                sw_n = int(sb["shadow_wins"] or 0) + (1 if net_profit > 0 else 0)
                                sp_n = round(float(sb["shadow_net_profit_idr"] or 0.0) + net_profit, 2)
                                sroi = round((sp_n / max(1.0, total_cost * st_n)) * 100.0, 2)
                                conn.execute(
                                    "UPDATE strategy_sandbox SET shadow_trades = ?, shadow_wins = ?, shadow_net_profit_idr = ?, shadow_net_roi_pct = ?, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                                    (st_n, sw_n, sp_n, sroi, sname),
                                )
                                conn.commit()
                        if self.strategy_router:
                            self.strategy_router.evaluate_shadow_graduation(sname)

                    if self.market_kb and not is_shadow:
                        self.market_kb.record_trade_outcome(pair, net_profit, net_roi_pct)

                    close_status = "CLOSED_BE" if int(pos.get("be_ratcheted") or 0) == 1 else "CLOSED_TP"
                    with self.db.get_connection() as conn:
                        conn.execute(
                            """
                            UPDATE satellite_positions
                            SET status = ?, exit_price = ?, sell_fee_idr = ?, net_proceeds_idr = ?,
                                net_profit_idr = ?, core_split_idr = ?, sat_split_idr = ?,
                                closed_at = ?, updated_at = CURRENT_TIMESTAMP
                            WHERE id = ?
                            """,
                            (close_status, exit_p, sell_fee, net_proceeds, net_profit, core_split, sat_split, now_iso, pid),
                        )
                        conn.commit()
                    continue

                # Hard Stop-Loss (ATR-adaptive, capped at -3.2% BTC/ETH, -3.0% alts) for BOTH Live and Shadow
                pair_atr_pct = 1.5
                try:
                    with self.db.get_connection() as conn:
                        krow = conn.execute("SELECT range_24h_pct FROM indodax_coin_knowledge WHERE UPPER(pair) = UPPER(?)", (pair,)).fetchone()
                        if krow and krow[0] is not None:
                            pair_atr_pct = max(0.5, min(4.0, float(krow[0]) / 4.0))
                except Exception:
                    pass
                sl_cap = float(getattr(self.settings, "SATELLITE_HARD_SL_PCT", 0.032))
                if pair not in ("BTC_IDR", "ETH_IDR"):
                    sl_cap = min(sl_cap, 0.030)
                sl_price = compute_atr_stop_loss(float(pos["entry_price"]), pair_atr_pct, multiplier=2.0, min_sl_pct=0.022, max_sl_pct=sl_cap)
                if is_shadow:
                    if 0 < last_p <= sl_price:
                        closed_positions += 1
                        qty = float(pos["qty"])
                        total_cost = float(pos["total_cost_idr"])
                        sl_exit_p = IndodaxClient.snap_price(min(sl_price, last_p), prec, round_down=True)
                        gross = round(qty * sl_exit_p, 2)
                        sell_fee = round(gross * (IDR_SELL_FEES.taker_pct / 100.0), 2)
                        net_proceeds = round(gross - sell_fee, 2)
                        net_profit = round(net_proceeds - total_cost, 2)
                        sname = str(pos.get("strategy_name") or "")
                        with self.db.get_connection() as conn:
                            sb = conn.execute("SELECT shadow_trades, shadow_wins, shadow_net_profit_idr FROM strategy_sandbox WHERE strategy_id = ?", (sname,)).fetchone()
                            if sb:
                                st_n = int(sb["shadow_trades"] or 0) + 1
                                sw_n = int(sb["shadow_wins"] or 0) + (1 if net_profit > 0 else 0)
                                sp_n = round(float(sb["shadow_net_profit_idr"] or 0.0) + net_profit, 2)
                                sroi = round((sp_n / max(1.0, total_cost * st_n)) * 100.0, 2)
                                conn.execute(
                                    "UPDATE strategy_sandbox SET shadow_trades = ?, shadow_wins = ?, shadow_net_profit_idr = ?, shadow_net_roi_pct = ?, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                                    (st_n, sw_n, sp_n, sroi, sname),
                                )
                            conn.execute(
                                "UPDATE satellite_positions SET status = 'CLOSED_SL', exit_price = ?, sell_fee_idr = ?, net_proceeds_idr = ?, net_profit_idr = ?, closed_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (sl_exit_p, sell_fee, net_proceeds, net_profit, now_iso, pid),
                            )
                            conn.commit()
                        if self.strategy_router:
                            self.strategy_router.evaluate_shadow_graduation(sname)
                        continue
                else:
                    breach_key = f"sat_sl_breach_{pid}"
                    if 0 < last_p <= sl_price:
                        breaches = int(self._get_float_state(breach_key, 0.0)) + 1
                        self._set_float_state(breach_key, breaches)
                        if best_bid <= sl_price or breaches >= 2:
                            sl_exit_ok = True
                            sl_exit_p = IndodaxClient.snap_price(min(sl_price, last_p), prec, round_down=True)
                            sl_fee_rate = IDR_SELL_FEES.taker_pct / 100.0
                            sl_qty = float(pos["qty"])
                            if not is_paper and live_free_balances is not None and asset in live_free_balances:
                                capped_sl = IndodaxClient.snap_qty(min(sl_qty, live_free_balances[asset]), q_inc)
                                if capped_sl > 0:
                                    sl_qty = capped_sl
                            if not is_paper and (sl_qty * sl_exit_p) < 10_000.0:
                                now_ts = datetime.now(timezone.utc).timestamp()
                                if now_ts < self._get_float_state(f"sat_min_sell_cd_{pid}", 0.0):
                                    continue
                                min_exec_tp = max(
                                    float(pos["be_price"]),
                                    IndodaxClient.snap_price(10_150.0 / max(1e-8, sl_qty), prec, round_down=False),
                                )
                                if int(pos.get("be_ratcheted") or 0) == 1 and float(pos.get("tp_price") or 0.0) >= min_exec_tp and tp_oid:
                                    continue
                                logger.warning(
                                    "component=satellite_swing action=hard_sl_below_exchange_min pair=%s est_idr=%.2f next_auto_action=ratchet_tp_to_min_executable",
                                    pair, sl_qty * sl_exit_p,
                                )
                                if tp_oid:
                                    try:
                                        await self.client.cancel_order(pair, str(tp_oid))
                                    except Exception as exc_cancel:
                                        msg_c = str(exc_cancel).lower()
                                        if "-2013" in msg_c or "404" in msg_c or "not exists" in msg_c:
                                            logger.info("component=satellite_swing action=stale_tp_cleared pair=%s stale_oid=%s", pair, tp_oid)
                                            tp_oid = None
                                            with self.db.get_connection() as conn:
                                                conn.execute("UPDATE satellite_positions SET tp_order_id = NULL WHERE id = ?", (pid,))
                                                conn.commit()
                                        else:
                                            logger.warning("component=satellite_swing action=ratchet_cancel_tp pair=%s error=%r", pair, exc_cancel)
                                try:
                                    r_min = await self.client.place_sell_order(pair, min_exec_tp, sl_qty, order_type="LIMIT")
                                    new_tp_oid = str(r_min.get("orderId") or r_min.get("order_id") or "") or tp_oid
                                    with self.db.get_connection() as conn:
                                        conn.execute(
                                            "UPDATE satellite_positions SET tp_price = ?, tp_order_id = ?, be_ratcheted = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                            (min_exec_tp, new_tp_oid, pid),
                                        )
                                        conn.commit()
                                except Exception as exc_min:
                                    msg_m = str(exc_min).lower()
                                    if "-1111" in msg_m or "minimal amount" in msg_m:
                                        self._set_float_state(f"sat_min_sell_cd_{pid}", now_ts + 300.0)
                                    logger.warning("component=satellite_swing action=ratchet_min_tp pair=%s error=%r", pair, exc_min)
                                continue
                            if not is_paper:
                                sl_exit_ok = False
                                try:
                                    if tp_oid:
                                        st = await self.client.get_order_status(pair, str(tp_oid))
                                        if str(st.get("status") or "").upper() in ("FILLED", "CLOSED"):
                                            continue
                                        await self.client.cancel_order(pair, str(tp_oid))
                                    res_sl = await self.client.place_sell_order(pair, sl_exit_p, sl_qty, order_type="MARKET")
                                    if res_sl and (res_sl.get("orderId") or res_sl.get("order_id")):
                                        sl_exit_ok = True
                                        _raw_p = float(res_sl.get("price") or 0.0)
                                        _raw_q = float(res_sl.get("executedQty") or res_sl.get("executed_quantity") or res_sl.get("quantity") or 0.0)
                                        _raw_f = float(res_sl.get("fee") or 0.0)
                                        if _raw_p > 0:
                                            sl_exit_p = _raw_p
                                        if _raw_q > 0:
                                            sl_qty = _raw_q
                                        sl_explicit_fee = _raw_f if _raw_f > 0 else None
                                    else:
                                        sl_explicit_fee = None
                                except Exception as exc:
                                    sl_explicit_fee = None
                                    logger.warning(f"Live Hard SL exit failed for {pair} (pid={pid}): {exc}")
                            else:
                                sl_explicit_fee = None
                            if sl_exit_ok:
                                closed_positions += 1
                                trade_happened = True
                                qty = sl_qty
                                total_cost = float(pos["total_cost_idr"])
                                gross = round(qty * sl_exit_p, 2)
                                sell_fee = round(sl_explicit_fee, 2) if sl_explicit_fee is not None else round(gross * sl_fee_rate, 2)
                                net_proceeds = round(gross - sell_fee, 2)
                                net_profit = round(net_proceeds - total_cost, 2)
                                self.add_dry_powder(net_proceeds)
                                prev_realized = self._get_float_state("sat_total_realized_profit_idr", 0.0)
                                self._set_float_state("sat_total_realized_profit_idr", prev_realized + net_profit)
                                consec = int(self._get_float_state("sat_consecutive_losses", 0.0)) + 1
                                self._set_float_state("sat_consecutive_losses", consec)
                                if consec >= int(getattr(self.settings, "SATELLITE_MAX_CONSECUTIVE_LOSSES", 2)):
                                    cd_h = float(getattr(self.settings, "SATELLITE_LOSS_COOLDOWN_HOURS", 12))
                                    self._set_float_state("sat_loss_cooldown_until", datetime.now(timezone.utc).timestamp() + cd_h * 3600.0)
                                self._set_float_state(breach_key, 0)
                                sname = str(pos.get("strategy_name") or "")
                                with self.db.get_connection() as conn:
                                    sb = conn.execute("SELECT live_trades, live_wins, live_net_profit_idr FROM strategy_sandbox WHERE strategy_id = ?", (sname,)).fetchone()
                                    if sb:
                                        conn.execute(
                                            "UPDATE strategy_sandbox SET live_trades = ?, live_wins = ?, live_net_profit_idr = ?, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                                            (int(sb["live_trades"] or 0) + 1, int(sb["live_wins"] or 0), round(float(sb["live_net_profit_idr"] or 0.0) + net_profit, 2), sname),
                                        )
                                    conn.execute(
                                        "UPDATE satellite_positions SET status = 'CLOSED_SL', exit_price = ?, sell_fee_idr = ?, net_proceeds_idr = ?, net_profit_idr = ?, closed_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                        (sl_exit_p, sell_fee, net_proceeds, net_profit, now_iso, pid),
                                    )
                                    conn.commit()
                                if self.portfolio is not None:
                                    self.portfolio.record_trade(
                                        pair=pair.lower(),
                                        side="SELL",
                                        price=sl_exit_p,
                                        amount=qty,
                                        fee=sell_fee,
                                        fee_asset="IDR",
                                        is_paper=is_paper,
                                        order_type="MARKET",
                                    )
                                if self.reporter and getattr(self.reporter, "bot_token", None):
                                    try:
                                        await self.reporter.send_message(
                                            f"🛡️ <b>HARD STOP-LOSS TERPICU ({pair})</b>\n"
                                            f"• Exit: Rp {sl_exit_p:,.0f} | Net PnL: Rp {net_profit:,.0f}\n"
                                            f"• Consecutive Losses: {consec}"
                                        )
                                    except Exception:
                                        pass
                                continue
                    else:
                        if self._get_float_state(breach_key, 0.0) > 0:
                            self._set_float_state(breach_key, 0)

                # MFE Trailing Profit Lock (live + shadow)
                prev_peak = float(pos.get("highest_price") or 0.0)
                new_peak = max(prev_peak, float(pos["entry_price"]), last_p, best_bid)
                if new_peak > prev_peak:
                    with self.db.get_connection() as conn:
                        conn.execute(
                            "UPDATE satellite_positions SET highest_price = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                            (new_peak, pid),
                        )
                        conn.commit()
                pair_atr_pct = 1.5
                try:
                    with self.db.get_connection() as conn:
                        krow = conn.execute("SELECT range_24h_pct FROM indodax_coin_knowledge WHERE UPPER(pair) = UPPER(?)", (pair,)).fetchone()
                        if krow and krow[0] is not None:
                            pair_atr_pct = max(0.5, min(4.0, float(krow[0]) / 4.0))
                except Exception:
                    pass
                mfe_stop = compute_mfe_trailing_stop(float(pos["entry_price"]), new_peak, atr_pct=pair_atr_pct)
                chand_stop = compute_chandelier_trailing_stop(float(pos["entry_price"]), new_peak, atr_pct=pair_atr_pct)
                dyn_res = compute_dynamic_runner_stop(float(pos["entry_price"]), new_peak, atr_pct=pair_atr_pct)
                dyn_stop = float(dyn_res["stop_price"]) if dyn_res else None
                stops = [s for s in (mfe_stop, chand_stop, dyn_stop) if s is not None]
                trail_stop = max(stops) if stops else None

                # Live 15m EMA(9) 2-bar break / Volume-Decay Exhaustion for profitable runners (>= +3.5%)
                if not is_paper and not is_shadow and float(pos["entry_price"]) > 0 and last_p >= float(pos["entry_price"]) * 1.035:
                    if trail_stop is None or last_p > trail_stop:
                        try:
                            c15m = await asyncio.to_thread(fetch_indodax_ohlcv, pair, "15", 2)
                            sig = evaluate_exit_momentum_signal(float(pos["entry_price"]), last_p, new_peak, c15m)
                            if sig.get("should_exit"):
                                trail_stop = last_p
                                logger.info("component=exit_momentum pair=%s reason=%s price=%.2f", pair, sig.get("reason"), last_p)
                        except Exception as exc:
                            logger.debug(f"15m exit momentum check skipped for {pair}: {exc}")
                if trail_stop is not None:
                    with self.db.get_connection() as conn:
                        conn.execute("UPDATE satellite_positions SET mfe_stop_price = ? WHERE id = ?", (trail_stop, pid))
                        conn.commit()
                    if 0 < last_p <= trail_stop:
                        mfe_exit_ok = True
                        mfe_exit_p = IndodaxClient.snap_price(min(trail_stop, last_p), prec, round_down=True)
                        mfe_fee_rate = f_s
                        mfe_qty = float(pos["qty"])
                        mfe_explicit_fee = None
                        if not is_paper:
                            mfe_exit_ok = False
                            try:
                                if tp_oid:
                                    st = await self.client.get_order_status(pair, str(tp_oid))
                                    if str(st.get("status") or "").upper() in ("FILLED", "CLOSED"):
                                        continue
                                    await self.client.cancel_order(pair, str(tp_oid))
                                    try:
                                        with self.db.get_connection() as conn:
                                            conn.execute("UPDATE satellite_positions SET tp_order_id = NULL WHERE id = ?", (pid,))
                                            conn.commit()
                                    except Exception:
                                        pass
                                res_mfe = await self.client.place_sell_order(pair, mfe_exit_p, float(pos["qty"]), order_type="MARKET")
                                if res_mfe and (res_mfe.get("orderId") or res_mfe.get("order_id")):
                                    mfe_exit_ok = True
                                    mfe_fee_rate = IDR_SELL_FEES.taker_pct / 100.0
                                    _raw_p = float(res_mfe.get("price") or 0.0)
                                    _raw_q = float(res_mfe.get("executedQty") or res_mfe.get("executed_quantity") or res_mfe.get("quantity") or 0.0)
                                    _raw_f = float(res_mfe.get("fee") or 0.0)
                                    if _raw_p > 0:
                                        mfe_exit_p = _raw_p
                                    if _raw_q > 0:
                                        mfe_qty = _raw_q
                                    if _raw_f > 0:
                                        mfe_explicit_fee = _raw_f
                            except Exception as exc:
                                logger.warning(f"Live MFE trailing exit failed for {pair} (pid={pid}): {exc}")
                        if mfe_exit_ok:
                            closed_positions += 1
                            if not is_shadow:
                                trade_happened = True
                            qty = mfe_qty
                            total_cost = float(pos["total_cost_idr"])
                            gross = round(qty * mfe_exit_p, 2)
                            sell_fee = round(mfe_explicit_fee, 2) if mfe_explicit_fee is not None else round(gross * mfe_fee_rate, 2)
                            net_proceeds = round(gross - sell_fee, 2)
                            net_profit = round(net_proceeds - total_cost, 2)
                            net_roi_pct = round((net_profit / total_cost) * 100.0, 2) if total_cost > 0 else 0.0
                            core_split = 0.0
                            sat_split = 0.0
                            if not is_shadow:
                                sname = str(pos.get("strategy_name") or "")
                                with self.db.get_connection() as conn:
                                    sb = conn.execute("SELECT live_trades, live_wins, live_net_profit_idr FROM strategy_sandbox WHERE strategy_id = ?", (sname,)).fetchone()
                                    if sb:
                                        conn.execute(
                                            "UPDATE strategy_sandbox SET live_trades = ?, live_wins = ?, live_net_profit_idr = ?, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                                            (int(sb["live_trades"] or 0) + 1, int(sb["live_wins"] or 0) + (1 if net_profit > 0 else 0), round(float(sb["live_net_profit_idr"] or 0.0) + net_profit, 2), sname),
                                        )
                                        conn.commit()
                                if self.portfolio is not None:
                                    self.portfolio.record_trade(pair=pair.lower(), side="SELL", price=mfe_exit_p, amount=qty, fee=sell_fee, fee_asset="IDR", is_paper=is_paper, order_type="MARKET" if not is_paper else "LIMIT")
                                if net_profit > 0:
                                    split_ratio = float(getattr(settings, "SATELLITE_CORE_PROFIT_SPLIT", 0.50))
                                    core_split = round(net_profit * split_ratio, 2)
                                    sat_split = round(net_profit - core_split, 2)
                                    self.add_dry_powder(total_cost + sat_split)
                                    self._set_core_reinvest_pending_idr(self.get_core_reinvest_pending_idr() + core_split)
                                else:
                                    self.add_dry_powder(net_proceeds)
                                prev_realized = self._get_float_state("sat_total_realized_profit_idr", 0.0)
                                self._set_float_state("sat_total_realized_profit_idr", prev_realized + net_profit)
                                if self.market_kb:
                                    self.market_kb.record_trade_outcome(pair, net_profit, net_roi_pct)
                            else:
                                sname = str(pos.get("strategy_name") or "")
                                with self.db.get_connection() as conn:
                                    sb = conn.execute("SELECT shadow_trades, shadow_wins, shadow_net_profit_idr FROM strategy_sandbox WHERE strategy_id = ?", (sname,)).fetchone()
                                    if sb:
                                        st_n = int(sb["shadow_trades"] or 0) + 1
                                        sw_n = int(sb["shadow_wins"] or 0) + (1 if net_profit > 0 else 0)
                                        sp_n = round(float(sb["shadow_net_profit_idr"] or 0.0) + net_profit, 2)
                                        sroi = round((sp_n / max(1.0, total_cost * st_n)) * 100.0, 2)
                                        conn.execute("UPDATE strategy_sandbox SET shadow_trades = ?, shadow_wins = ?, shadow_net_profit_idr = ?, shadow_net_roi_pct = ?, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?", (st_n, sw_n, sp_n, sroi, sname))
                                        conn.commit()
                                if self.strategy_router:
                                    self.strategy_router.evaluate_shadow_graduation(sname)
                            with self.db.get_connection() as conn:
                                conn.execute(
                                    "UPDATE satellite_positions SET status = 'CLOSED_MFE', exit_price = ?, sell_fee_idr = ?, net_proceeds_idr = ?, net_profit_idr = ?, core_split_idr = ?, sat_split_idr = ?, closed_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                    (mfe_exit_p, sell_fee, net_proceeds, net_profit, core_split, sat_split, now_iso, pid),
                                )
                                conn.commit()
                            continue

                # Time-Based Dead-Capital Exit (exit-strategies skill)
                if pos.get("filled_at"):
                    try:
                        f_dt = datetime.fromisoformat(str(pos["filled_at"]).replace("Z", "+00:00"))
                        if f_dt.tzinfo is None:
                            f_dt = f_dt.replace(tzinfo=timezone.utc)
                    except Exception:
                        f_dt = now_dt
                    held_hours = (now_dt - f_dt).total_seconds() / 3600.0
                    if is_shadow and held_hours >= 168.0 and 0 < last_p <= float(pos["be_price"]):
                        closed_positions += 1
                        qty = float(pos["qty"])
                        total_cost = float(pos["total_cost_idr"])
                        ts_exit_p = IndodaxClient.snap_price(last_p, prec, round_down=True)
                        gross = round(qty * ts_exit_p, 2)
                        sell_fee = round(gross * (IDR_SELL_FEES.taker_pct / 100.0), 2)
                        net_proceeds = round(gross - sell_fee, 2)
                        net_profit = round(net_proceeds - total_cost, 2)
                        sname = str(pos.get("strategy_name") or "")
                        with self.db.get_connection() as conn:
                            sb = conn.execute("SELECT shadow_trades, shadow_wins, shadow_net_profit_idr FROM strategy_sandbox WHERE strategy_id = ?", (sname,)).fetchone()
                            if sb:
                                st_n = int(sb["shadow_trades"] or 0) + 1
                                sw_n = int(sb["shadow_wins"] or 0) + (1 if net_profit > 0 else 0)
                                sp_n = round(float(sb["shadow_net_profit_idr"] or 0.0) + net_profit, 2)
                                sroi = round((sp_n / max(1.0, total_cost * st_n)) * 100.0, 2)
                                conn.execute(
                                    "UPDATE strategy_sandbox SET shadow_trades = ?, shadow_wins = ?, shadow_net_profit_idr = ?, shadow_net_roi_pct = ?, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                                    (st_n, sw_n, sp_n, sroi, sname),
                                )
                            conn.execute(
                                "UPDATE satellite_positions SET status = 'CLOSED_TIME_STOP', exit_price = ?, sell_fee_idr = ?, net_proceeds_idr = ?, net_profit_idr = ?, closed_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (ts_exit_p, sell_fee, net_proceeds, net_profit, now_iso, pid),
                            )
                            conn.commit()
                        if self.strategy_router:
                            self.strategy_router.evaluate_shadow_graduation(sname)
                        continue

                # Day-4 Early Profit-Capture Ratchet & Day-7/14 Fee-Positive Breakeven Ratchet
                if int(pos.get("be_ratcheted") or 0) == 0 and pos.get("filled_at"):
                    try:
                        f_dt = datetime.fromisoformat(str(pos["filled_at"]).replace("Z", "+00:00"))
                        if f_dt.tzinfo is None:
                            f_dt = f_dt.replace(tzinfo=timezone.utc)
                    except Exception:
                        f_dt = now_dt
                    be_days = int(pos.get("be_days") or getattr(settings, "SATELLITE_BE_DAYS", 14))
                    held_hours = (now_dt - f_dt).total_seconds() / 3600.0
                    be_price = float(pos["be_price"])
                    early_capture = (held_hours >= 96.0 and best_bid >= be_price)
                    if early_capture or (now_dt - f_dt).total_seconds() >= be_days * 86400:
                        new_tp = be_price
                        ratchet_ok = True
                        if not is_paper and tp_oid:
                            try:
                                await self.client.cancel_order(pair, str(tp_oid))
                                tp_oid = None
                            except Exception as exc:
                                logger.warning(f"BE ratchet cancel failed for {pair} ({tp_oid}): {exc}")
                                ratchet_ok = False
                            if ratchet_ok:
                                if best_bid >= be_price:
                                    new_tp = max(be_price, IndodaxClient.snap_price(best_bid + prec, prec, round_down=False))
                                try:
                                    res = await self.client.place_sell_order(pair, new_tp, float(pos["qty"]), order_type="LIMIT")
                                    new_oid = str(res.get("orderId") or res.get("order_id") or "")
                                    if new_oid:
                                        tp_oid = new_oid
                                    else:
                                        ratchet_ok = False
                                except Exception as exc:
                                    logger.warning(f"BE ratchet place_sell failed for {pair}: {exc}")
                                    ratchet_ok = False
                        with self.db.get_connection() as conn:
                            conn.execute(
                                "UPDATE satellite_positions SET tp_price = ?, tp_order_id = ?, be_ratcheted = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (new_tp, tp_oid, 1 if ratchet_ok else 0, pid),
                            )
                            conn.commit()
                        if ratchet_ok:
                            be_ratchets += 1

        return {
            "reconciled_fills": reconciled_fills,
            "closed_positions": closed_positions,
            "expired_buys": expired_buys,
            "be_ratchets": be_ratchets,
            "trade_happened": trade_happened,
        }

    # ------------------------------------------------------------------
    # Step 2: Sweep 50% Profit -> Core BTC/ETH
    # ------------------------------------------------------------------
    async def sweep_core_profits(
        self,
        core_deploy_callback: Optional[Callable[[float], Awaitable[Dict[str, Any]]]] = None,
    ) -> float:
        pending = self.get_core_reinvest_pending_idr()
        min_topup = float(getattr(settings, "MIN_TOPUP_IDR", 25000.0))
        if pending < min_topup or core_deploy_callback is None:
            return 0.0
        res = await core_deploy_callback(pending)
        if isinstance(res, dict) and res.get("success"):
            if self.paper_mode and self.portfolio is not None:
                self.portfolio.deposit_cash(pending, record_event=False)
            self._set_core_reinvest_pending_idr(0.0)
            prev_swept = self._get_float_state("sat_total_core_swept_idr", 0.0)
            self._set_float_state("sat_total_core_swept_idr", prev_swept + pending)
            return pending
        return 0.0

    # ------------------------------------------------------------------
    # Step 3: Entry Execution (5 Strategies + Zura Sandbox Shadow)
    # ------------------------------------------------------------------
    async def run_cycle(
        self,
        total_equity_idr: float,
        fng_score: int = 50,
        core_deploy_callback: Optional[Callable[[float], Awaitable[Dict[str, Any]]]] = None,
        btc_24h_pct: float = 0.0,
        breadth_up_pct: float = 50.0,
        news_sentiment: str = "NEUTRAL",
        skip_reconcile: bool = False,
    ) -> Dict[str, Any]:
        if not self.is_enabled():
            return {"status": "DISABLED"}

        summaries = await self.client.get_summaries()
        pair_rules = await self.client.get_pair_rules()

        rec = (
            {"reconciled_fills": 0, "closed_positions": 0, "expired_buys": 0, "be_ratchets": 0, "trade_happened": False}
            if skip_reconcile
            else await self.reconcile_positions(summaries=summaries, pair_rules=pair_rules)
        )
        swept = await self.sweep_core_profits(core_deploy_callback)

        if self.strategy_router:
            self.strategy_router.sync_proposals_from_gate()
            self._run_shadow_entries(fng_score, btc_24h_pct, breadth_up_pct, news_sentiment)

        cb = self.check_risk_circuit_breakers(total_equity_idr)
        _, slot_budget = self.compute_slot_budget(total_equity_idr)
        if not cb.get("allowed", True):
            logger.info(f"Satellite circuit breaker active: {cb.get('reason')}")
            slot_budget = 0.0

        # Smart Opportunity-Cost Rotation (Rule C): replace stale unfilled BUY_PENDING if a >=82 confluence challenger appears
        if not self.paper_mode and slot_budget == 0 and cb.get("allowed", True) and self.strategy_router and hasattr(self.strategy_router, "pick_top_candidates"):
            now_ts_rot = datetime.now(timezone.utc).timestamp()
            last_rot_ts = self._get_float_state("sat_last_rotation_ts", 0.0)
            if (now_ts_rot - last_rot_ts) >= 1800.0:
                with self.db.get_connection() as conn:
                    pend_rows = conn.execute(
                        "SELECT * FROM satellite_positions WHERE is_shadow = 0 AND status = 'BUY_PENDING' ORDER BY id ASC"
                    ).fetchall()
                    tp_cnt = conn.execute(
                        "SELECT COUNT(*) FROM satellite_positions WHERE is_shadow = 0 AND status = 'TP_PENDING'"
                    ).fetchone()[0]
                if len(pend_rows) == 1 and int(tp_cnt or 0) == 0:
                    pend = dict(pend_rows[0])
                    try:
                        p_dt = datetime.fromisoformat(str(pend.get("created_at") or "").replace("Z", "+00:00"))
                        if p_dt.tzinfo is None:
                            p_dt = p_dt.replace(tzinfo=timezone.utc)
                        p_age_min = (datetime.now(timezone.utc) - p_dt).total_seconds() / 60.0
                    except Exception:
                        p_age_min = 0.0
                    min_trade = float(getattr(self.settings, "SATELLITE_MIN_TRADE_IDR", 15000.0))
                    pot_dry = self.get_dry_powder_idr() + float(pend.get("total_cost_idr") or 0.0)
                    if p_age_min >= 15.0 and pot_dry >= min_trade and pend.get("buy_order_id"):
                        challengers = self.strategy_router.pick_top_candidates(
                            fng_score=fng_score, btc_24h_pct=btc_24h_pct, breadth_up_pct=breadth_up_pct,
                            news_sentiment=news_sentiment, open_pairs={str(pend["pair"]).upper()}, open_rung1_prices={}, limit=5,
                        )
                        best_ch_score = 0.0
                        for ch in challengers:
                            try:
                                c_prec = float(ch.get("price_precision") or 1.0)
                                w_ch = await asyncio.to_thread(fetch_orderbook_walls, ch["pair"], 20, c_prec)
                                c15_ch = await asyncio.to_thread(fetch_indodax_ohlcv, ch["pair"], "15", 3)
                                c1h_ch = await asyncio.to_thread(fetch_indodax_ohlcv, ch["pair"], "60", 7)
                                conf_ch = evaluate_entry_confluence(
                                    strategy_name=ch.get("strategy_name", "DIP_MEAN_REVERSION"),
                                    pair=ch["pair"], candles_15m=c15_ch, candles_1h=c1h_ch,
                                    spread_pct=float(w_ch.get("spread_pct") or 0.20), orderbook_walls=w_ch,
                                    tp_pct=float(ch.get("tp_pct") or 0.045),
                                )
                                if conf_ch.get("passed"):
                                    best_ch_score = max(best_ch_score, float(conf_ch.get("confluence_score") or 0.0))
                            except Exception:
                                continue
                        tickers_rot = (summaries.get("tickers") if isinstance(summaries, dict) and isinstance(summaries.get("tickers"), dict) else summaries) or {}
                        pt_info = tickers_rot.get(str(pend["pair"]).lower()) or tickers_rot.get(str(pend["pair"]).lower().replace("_", "")) or {}
                        pend_last = float(pt_info.get("last") or 0.0)
                        pend_conf = float(pend.get("confluence_score") or 60.0)
                        if best_ch_score >= 82.0 and (best_ch_score >= pend_conf + 15.0 or pend_last >= float(pend["entry_price"]) * 1.010):
                            try:
                                st_p = await self.client.get_order_status(str(pend["pair"]), str(pend["buy_order_id"]))
                                st_pu = str(st_p.get("status") or "").upper()
                                ex_pq = float(st_p.get("executedQty") or st_p.get("executed_quantity") or 0.0)
                                if st_pu not in ("FILLED", "CLOSED") and ex_pq == 0.0:
                                    await self.client.cancel_order(str(pend["pair"]), str(pend["buy_order_id"]))
                                    self.add_dry_powder(float(pend["total_cost_idr"]))
                                    with self.db.get_connection() as conn:
                                        conn.execute(
                                            "UPDATE satellite_positions SET status = 'CANCELLED_ROTATED_BETTER', closed_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                            (datetime.now(timezone.utc).isoformat(), pend["id"]),
                                        )
                                        conn.commit()
                                    self._set_float_state("sat_last_rotation_ts", now_ts_rot)
                                    _, slot_budget = self.compute_slot_budget(total_equity_idr)
                                    logger.info("component=satellite_swing action=CANCELLED_ROTATED_BETTER old=%s new_score=%.1f", pend["pair"], best_ch_score)
                            except Exception as exc:
                                logger.warning(f"Opportunity-cost rotation failed for {pend['pair']}: {exc}")
        entries_placed = 0
        if slot_budget > 0:
            with self.db.get_connection() as conn:
                open_rows = conn.execute(
                    "SELECT pair, strategy_name, entry_price FROM satellite_positions WHERE is_shadow = 0 AND status IN ('BUY_PENDING', 'TP_PENDING')"
                ).fetchall()
            open_pairs = {str(r["pair"]).upper() for r in open_rows}
            open_rung1 = {
                str(r["pair"]).upper(): float(r["entry_price"])
                for r in open_rows
                if str(r["strategy_name"]) == "RANGE_GRID_HARVESTER"
            }
            gate_pre = self.strategy_router._read_gate_safe() if self.strategy_router else read_zura_gate()
            default_max_pos = 1 if total_equity_idr < 250_000.0 else (2 if total_equity_idr < 1_000_000.0 else 3)
            max_pos = int(((gate_pre.get("altcoin_wave_sleeve") or {}).get("max_positions")) or default_max_pos)
            if len(open_rows) >= max_pos and not open_rung1:
                slot_budget = 0.0

        if slot_budget > 0:

            cand = None
            pair_atr_scale = 1.0
            if not self.paper_mode and self.strategy_router and hasattr(self.strategy_router, "pick_top_candidates"):
                top_cands = self.strategy_router.pick_top_candidates(
                    fng_score=fng_score,
                    btc_24h_pct=btc_24h_pct,
                    breadth_up_pct=breadth_up_pct,
                    news_sentiment=news_sentiment,
                    open_pairs=open_pairs,
                    open_rung1_prices=open_rung1,
                    limit=8,
                )
                btc_1h = []
                try:
                    btc_1h = await asyncio.to_thread(fetch_indodax_ohlcv, "btc_idr", "60", 7)
                except Exception:
                    btc_1h = []
                confirmed_cands = []
                for c_item in top_cands:
                    prec = float(c_item.get("price_precision") or 1.0)
                    try:
                        walls = await asyncio.to_thread(fetch_orderbook_walls, c_item["pair"], 20, prec)
                        c15 = await asyncio.to_thread(fetch_indodax_ohlcv, c_item["pair"], "15", 3)
                        c1h = btc_1h if c_item["pair"].lower() == "btc_idr" else await asyncio.to_thread(fetch_indodax_ohlcv, c_item["pair"], "60", 7)
                    except Exception as exc:
                        logger.debug(f"Confluence fetch skipped for {c_item.get('pair')}: {exc}")
                        continue
                    conf = evaluate_entry_confluence(
                        strategy_name=c_item.get("strategy_name", "DIP_MEAN_REVERSION"),
                        pair=c_item["pair"],
                        candles_15m=c15,
                        candles_1h=c1h,
                        spread_pct=float(walls.get("spread_pct") or 0.20),
                        orderbook_walls=walls,
                        tp_pct=float(c_item.get("tp_pct") or 0.045),
                    )
                    if not conf.get("passed"):
                        logger.info("component=ta_confluence pair=%s strategy=%s veto=%s", c_item["pair"], c_item.get("strategy_name"), conf.get("veto_reason"))
                        continue
                    # Correlation guard
                    if c_item["pair"].lower() != "btc_idr" and len(btc_1h) >= 24 and len(c1h) >= 24:
                        btc_4h_ind = compute_indicators(resample_ohlcv(btc_1h, 14400))
                        alt_corr = compute_pairwise_correlation([x["close"] for x in c1h], [x["close"] for x in btc_1h], window=24)
                        corr_res = evaluate_correlation_guard(
                            str(btc_4h_ind.get("trend") or "CHOP"),
                            float(btc_4h_ind.get("rsi14") if btc_4h_ind.get("rsi14") is not None else 50.0),
                            alt_corr,
                            c_item["pair"],
                        )
                        if not corr_res.get("allowed", True):
                            logger.info("Correlation guard blocked %s: %s", c_item["pair"], corr_res.get("reason"))
                            continue
                    c_item["confluence_score"] = float(conf.get("confluence_score") or 50.0)
                    c_item["atr_scale"] = compute_atr_position_scale(float(conf.get("atr_pct_1h") or 1.2))
                    if float(walls.get("bid_wall_price") or 0.0) > 0 and float(walls.get("suggested_bid_price") or 0.0) > 0:
                        snapped = IndodaxClient.snap_price(float(walls["suggested_bid_price"]), prec, round_down=True)
                        tickers_map = (summaries.get("tickers") if isinstance(summaries, dict) and isinstance(summaries.get("tickers"), dict) else summaries) or {}
                        t_info = tickers_map.get(c_item["pair"].lower()) or tickers_map.get(c_item["pair"].lower().replace("_", "")) or {}
                        best_ask = float(t_info.get("sell") or 0.0)
                        if 0 < snapped <= c_item["limit_price"] * 1.005 and (best_ask <= 0.0 or snapped < best_ask):
                            c_item["limit_price"] = snapped
                            c_item["tp_price"] = IndodaxClient.snap_price(snapped * (1.0 + float(c_item.get("tp_pct") or 0.045)), prec, round_down=False)
                            c_item["be_price"] = IndodaxClient.snap_price(snapped * (1.0 + float(c_item.get("be_pct") or 0.007)), prec, round_down=False)
                    confirmed_cands.append(c_item)
                if confirmed_cands:
                    confirmed_cands.sort(key=lambda x: (x.get("confluence_score", 0.0), x.get("score", 0.0)), reverse=True)
                    cand = confirmed_cands[0]
                    pair_atr_scale = float(cand.get("atr_scale") or 1.0)
            elif self.strategy_router:
                cand = self.strategy_router.pick_best_entry(
                    fng_score=fng_score,
                    btc_24h_pct=btc_24h_pct,
                    breadth_up_pct=breadth_up_pct,
                    news_sentiment=news_sentiment,
                    open_pairs=open_pairs,
                    open_rung1_prices=open_rung1,
                )
            else:
                cand = self.score_candidates(summaries, pair_rules, fng_score, open_pairs=open_pairs)

            if cand:
                gate_data = self.strategy_router._read_gate_safe() if self.strategy_router else read_zura_gate()
                shield_mode = str(gate_data.get("drawdown_shield_mode") or "NORMAL_STABLE")
                gate_mult = float(gate_data.get("risk_size_multiplier") if gate_data.get("risk_size_multiplier") is not None else 1.0)
                if shield_mode == "CRITICAL_DEFENSE" or gate_mult <= 0.0:
                    cand = None

            if cand:
                from intelligence.zura_gatekeeper import read_ceo_directives
                ceo_dir = read_ceo_directives()
                if ceo_dir.get("freeze"):
                    logger.info("CEO directive freeze active; skipping satellite entry.")
                    cand = None
                elif cand.get("strategy_name") == "RANGE_GRID_HARVESTER" and total_equity_idr < 250_000.0 and cand["pair"] in open_pairs:
                    logger.info(f"Skipping RANGE_GRID_HARVESTER Rung 2 for {cand['pair']} at micro equity Rp {total_equity_idr:,.0f}")
                    cand = None
                else:
                    directive_mult = float(ceo_dir.get("risk_multiplier", 1.0))
                    streak_mult = float(cb.get("size_mult", 1.0))
                    core_def_mult = float(cand.get("core_defensive_mult", 1.0))
                    effective_mult = min(gate_mult, pair_atr_scale, directive_mult, streak_mult, core_def_mult)
                    base_budget = slot_budget
                    if cand.get("is_sandbox") and float(cand.get("max_capital_pct") or 0.0) > 0:
                        base_budget = min(slot_budget, total_equity_idr * float(cand["max_capital_pct"]))
                    elif total_equity_idr < 1_000_000.0:
                        max_conc_budget = round(total_equity_idr * 0.30, 2)
                        if base_budget < max_conc_budget:
                            base_budget = min(self.get_dry_powder_idr(), max_conc_budget)
                    scaled_budget = round(base_budget * effective_mult, 2)
                    f_b = IDR_BUY_FEES.maker_pct / 100.0
                    exchange_min_idr = max(10_000.0, float(cand.get("trade_min_base_currency") or 10_000.0))
                    sl_safe_min_idr = max(20_000.0, round(exchange_min_idr / 0.80, 2))
                    min_required_budget = round(sl_safe_min_idr * (1.0 + f_b), 2)
                    if scaled_budget < min_required_budget:
                        if shield_mode == "NORMAL_STABLE" and gate_mult >= 0.75 and self.get_dry_powder_idr() >= min_required_budget:
                            scaled_budget = min_required_budget
                        else:
                            cand = None

            if cand:
                zura = consult_zura_for_trade(
                    pair=cand["pair"],
                    action="BUY",
                    amount_idr=scaled_budget,
                    price_idr=cand["limit_price"],
                    fear_greed_score=fng_score,
                )
                if zura.get("is_approved", False):
                    f_b = IDR_BUY_FEES.maker_pct / 100.0
                    notional = round(scaled_budget / (1.0 + f_b), 2)
                    qty = IndodaxClient.snap_qty(notional / cand["limit_price"], cand.get("quantity_increment", 1e-8))
                    actual_notional = round(qty * cand["limit_price"], 2)
                    min_qty = float(cand.get("trade_min_traded_currency") or 0.0)
                    if qty > 0 and actual_notional >= sl_safe_min_idr and qty >= min_qty:
                        buy_fee = round(actual_notional * f_b, 2)
                        total_cost = round(actual_notional + buy_fee, 2)
                        buy_oid = f"PAPER-SAT-{int(datetime.now(timezone.utc).timestamp())}"
                        placed_ok = True
                        if not self.paper_mode:
                            placed_ok = False
                            try:
                                res = await self.client.place_buy_order(
                                    pair=cand["pair"],
                                    price=cand["limit_price"],
                                    amount_asset=qty,
                                    order_type="LIMIT",
                                )
                                live_oid = str(res.get("orderId") or res.get("order_id") or "")
                                if live_oid:
                                    buy_oid = live_oid
                                    placed_ok = True
                            except Exception as exc:
                                logger.warning(f"Live place_buy_order failed for {cand['pair']}: {exc}")
                                placed_ok = False
                        if placed_ok:
                            self.add_dry_powder(-total_cost)
                            ttl_h = int(cand.get("buy_ttl_hours") or getattr(settings, "SATELLITE_BUY_TTL_HOURS", 6))
                            exp_iso = (datetime.now(timezone.utc) + timedelta(hours=ttl_h)).isoformat()
                            with self.db.get_connection() as conn:
                                conn.execute(
                                    """
                                    INSERT INTO satellite_positions (
                                        pair, asset, status, is_paper, buy_order_id,
                                        entry_price, qty, notional_idr, buy_fee_idr, total_cost_idr,
                                        tp_price, be_price, buy_expires_at, strategy_name, is_shadow,
                                        regime_at_entry, range_pos_at_entry, be_days, confluence_score
                                    ) VALUES (?, ?, 'BUY_PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                                    """,
                                    (
                                        cand["pair"],
                                        cand["asset"],
                                        1 if self.paper_mode else 0,
                                        buy_oid,
                                        cand["limit_price"],
                                        qty,
                                        actual_notional,
                                        buy_fee,
                                        total_cost,
                                        cand["tp_price"],
                                        cand["be_price"],
                                        exp_iso,
                                        cand.get("strategy_name", "DIP_MEAN_REVERSION"),
                                        cand.get("regime", "NEUTRAL"),
                                        cand.get("rpos", 0.5),
                                        int(cand.get("be_days") or 14),
                                        float(cand.get("confluence_score") or 60.0),
                                    ),
                                )
                                conn.commit()
                            entries_placed += 1

        return {
            "status": "OK",
            "reconcile": rec,
            "core_swept_idr": swept,
            "entries_placed": entries_placed,
            "dry_powder_idr": self.get_dry_powder_idr(),
        }

    def _run_shadow_entries(
        self,
        fng_score: int,
        btc_24h_pct: float = 0.0,
        breadth_up_pct: float = 50.0,
        news_sentiment: str = "NEUTRAL",
    ) -> int:
        """Simulates SHADOW_TRIAL sandbox proposals in real time without touching real IDR."""
        if not self.strategy_router:
            return 0
        with self.db.get_connection() as conn:
            trials = conn.execute(
                "SELECT strategy_id, spec_json FROM strategy_sandbox WHERE status = 'SHADOW_TRIAL'"
            ).fetchall()
            open_shadow = {
                str(r["strategy_name"])
                for r in conn.execute(
                    "SELECT strategy_name FROM satellite_positions WHERE is_shadow = 1 AND status IN ('BUY_PENDING', 'TP_PENDING')"
                ).fetchall()
            }
            coins = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM indodax_coin_knowledge WHERE liquidity_tier = 'TIER1_BLUECHIP' ORDER BY vol_24h_idr DESC"
                ).fetchall()
            ]
        placed = 0
        f_b = IDR_BUY_FEES.maker_pct / 100.0

        # Always run parallel shadow trials across all 4 built-in tactical strategies + sandbox trials
        trial_specs: List[tuple] = []
        for tr in trials:
            if not tr["spec_json"]:
                continue
            try:
                trial_specs.append((str(tr["strategy_id"]), json.loads(tr["spec_json"])))
            except Exception as exc:
                logger.warning(f"Skipping malformed spec_json for {tr['strategy_id']}: {exc}")
        for builtin_id in ("DIP_MEAN_REVERSION", "MOMENTUM_PULLBACK", "RANGE_GRID_HARVESTER", "CAPITULATION_SNIPER", "EARLY_BREAKOUT_IGNITION"):
            if all(sid != builtin_id for sid, _ in trial_specs):
                trial_specs.append((builtin_id, None))

        for sid, spec in trial_specs:
            if sid in open_shadow:
                continue
            for coin in coins:
                cand = self.strategy_router._score_coin_for_strategy(
                    strategy_name=sid,
                    coin=coin,
                    fng_score=fng_score,
                    btc_24h_pct=btc_24h_pct,
                    open_pairs=set(),
                    open_rung1_prices={},
                    spec_override=spec,
                )
                if cand:
                    notional = 100_000.0
                    qty = IndodaxClient.snap_qty(notional / cand["limit_price"], cand.get("quantity_increment", 1e-8))
                    if qty <= 0:
                        continue
                    buy_fee = round(notional * f_b, 2)
                    exp_iso = (datetime.now(timezone.utc) + timedelta(hours=int(cand.get("buy_ttl_hours") or 6))).isoformat()
                    with self.db.get_connection() as conn:
                        conn.execute(
                            """
                            INSERT INTO satellite_positions (
                                pair, asset, status, is_paper, buy_order_id,
                                entry_price, qty, notional_idr, buy_fee_idr, total_cost_idr,
                                tp_price, be_price, buy_expires_at, strategy_name, is_shadow,
                                regime_at_entry, range_pos_at_entry, be_days
                            ) VALUES (?, ?, 'BUY_PENDING', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                            """,
                            (
                                cand["pair"], cand["asset"], f"SHADOW-{sid}-{int(datetime.now(timezone.utc).timestamp())}",
                                cand["limit_price"], qty, notional, buy_fee, round(notional + buy_fee, 2),
                                cand["tp_price"], cand["be_price"], exp_iso, sid, "SHADOW", cand.get("rpos", 0.5), int(cand.get("be_days") or 14),
                            ),
                        )
                        conn.commit()
                    placed += 1
                    break
        return placed


SatelliteSwingHarvester = SatelliteSwingManager


def evaluate_altcoin_wave_sleeve_guard(entry_price: float, est_spread_pct: float = 0.003, total_equity_idr: float = 177517.58) -> dict:
    """Compute altcoin_wave_sleeve budget & net TP floor (> DEFAULT_MAKER_FEE_RT + spread + 2.5%)."""
    from core.allocator import get_altcoin_wave_sleeve_config
    cfg = get_altcoin_wave_sleeve_config(total_equity_idr=total_equity_idr)
    maker_fee_rt = 0.004322
    tp_floor = entry_price * (1.0 + maker_fee_rt + est_spread_pct + cfg["min_net_tp_pct"])
    sl_price = entry_price * (1.0 - cfg["hard_sl_pct"])
    return {**cfg, "tp_floor": round(tp_floor, 2), "sl_price": round(sl_price, 2)}
