"""
Module: core.quant_learner
Pure-stdlib Closed-Loop Quantitative Learner + 6-Component Crypto Regime Analyzer.

Combines:
1. crypto-regime-analyzer 6-component composite score (0-100, proportional weight redistribution)
2. Bayesian shrinkage expectancy learner across live (2x weight) + realistic shadow (1x weight) outcomes
3. Auto-demotion of underperforming LIVE_ELIGIBLE sandbox strategies
4. Portfolio VaR(95%) / CVaR(95%) / Weekly PnL / Loss-Streak risk telemetry
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.risk_shield import (
    evaluate_loss_streak_and_weekly_limits,
    expected_shortfall,
    historical_var,
)

BASE_DIR = Path(__file__).resolve().parent.parent
LEARNING_JSON = BASE_DIR / "data" / "kibot_quant_learning.json"

_BASE_REGIME_WEIGHTS = {
    "btc_trend": 0.25,
    "alt_breadth": 0.20,
    "btc_dominance_rotation": 0.15,
    "funding_regime": 0.15,
    "drawdown_vol": 0.15,
    "momentum_thrust": 0.10,
}


def compute_crypto_regime_composite(
    btc_daily_closes: Optional[List[float]] = None,
    universe_coins: Optional[List[Dict[str, Any]]] = None,
    eth_btc_24h_pct: float = 0.0,
    funding_rate_pct: Optional[float] = None,
    fng_score: int = 50,
    btc_atr_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """6-component crypto regime composite (0-100) with proportional weight redistribution."""
    components: Dict[str, Dict[str, Any]] = {}

    # 1. BTC Trend Structure (25%)
    closes = [float(x) for x in (btc_daily_closes or []) if x and float(x) > 0]
    if len(closes) >= 50:
        last_c = closes[-1]
        sma50 = sum(closes[-50:]) / 50.0
        sma200 = sum(closes[-200:]) / min(200, len(closes))
        if last_c > sma50 > sma200:
            t_score, t_sig = 88.0, "BTC above 50/200DMA bull stack"
        elif last_c > sma50 and last_c > sma200:
            t_score, t_sig = 72.0, "BTC above 50 & 200DMA"
        elif last_c > sma50:
            t_score, t_sig = 55.0, "BTC reclaimed 50DMA"
        elif last_c > sma200:
            t_score, t_sig = 42.0, "BTC above 200DMA, below 50DMA"
        else:
            t_score, t_sig = 18.0, "BTC below 50 & 200DMA"
        components["btc_trend"] = {"score": t_score, "signal": t_sig, "data_available": True}
    else:
        components["btc_trend"] = {"score": 50.0, "signal": "BTC daily history unavailable", "data_available": False}

    # 2. Alt Breadth Participation (20%) & 6. Momentum Thrust (10%)
    coins = [c for c in (universe_coins or []) if isinstance(c, dict) and float(c.get("last_price_idr") or 0) > 0]
    if len(coins) >= 3:
        up_24h = sum(1 for c in coins if float(c.get("change_24h_pct") or 0.0) > 0.0)
        up_7d = sum(1 for c in coins if float(c.get("change_7d_pct") or 0.0) > 0.0)
        breadth_pct = (up_24h / len(coins)) * 100.0
        thrust_pct = (up_7d / len(coins)) * 100.0
        components["alt_breadth"] = {
            "score": round(max(0.0, min(100.0, breadth_pct)), 1),
            "signal": f"{up_24h}/{len(coins)} liquid pairs positive 24h ({breadth_pct:.0f}%)",
            "data_available": True,
        }
        components["momentum_thrust"] = {
            "score": round(max(0.0, min(100.0, thrust_pct)), 1),
            "signal": f"{up_7d}/{len(coins)} liquid pairs positive 7d ({thrust_pct:.0f}%)",
            "data_available": True,
        }
    else:
        components["alt_breadth"] = {"score": 50.0, "signal": "Universe breadth unavailable", "data_available": False}
        components["momentum_thrust"] = {"score": 50.0, "signal": "Momentum thrust unavailable", "data_available": False}

    # 3. BTC Dominance / Alt Rotation Proxy via ETH/BTC 24h (15%)
    eb = float(eth_btc_24h_pct or 0.0)
    dom_score = max(10.0, min(95.0, 50.0 + eb * 10.0))
    components["btc_dominance_rotation"] = {
        "score": round(dom_score, 1),
        "signal": f"ETH/BTC 24h {eb:+.2f}%",
        "data_available": True,
    }

    # 4. Perpetual Funding Regime (15%)
    if funding_rate_pct is not None:
        fr = float(funding_rate_pct)
        if fr >= 0.05:
            f_score, f_sig = 25.0, f"Overleveraged longs ({fr:+.4f}%)"
        elif fr <= -0.02:
            f_score, f_sig = 72.0, f"Short-squeeze setup ({fr:+.4f}%)"
        else:
            f_score, f_sig = 62.0, f"Healthy funding ({fr:+.4f}%)"
        components["funding_regime"] = {"score": f_score, "signal": f_sig, "data_available": True}
    else:
        components["funding_regime"] = {"score": 50.0, "signal": "Funding unavailable", "data_available": False}

    # 5. Drawdown & Volatility Position (15%)
    fg = max(0.0, min(100.0, float(fng_score if fng_score is not None else 50)))
    atr_pen = max(0.0, (float(btc_atr_pct or 1.5) - 2.0) * 10.0)
    dv_score = max(5.0, min(95.0, fg * 0.85 + 10.0 - atr_pen))
    components["drawdown_vol"] = {
        "score": round(dv_score, 1),
        "signal": f"F&G={int(fg)}, ATR={float(btc_atr_pct or 1.5):.2f}%",
        "data_available": True,
    }

    avail_weight = sum(_BASE_REGIME_WEIGHTS[k] for k, v in components.items() if v["data_available"])
    effective_weights: Dict[str, float] = {}
    composite = 0.0
    if avail_weight > 0:
        for k, v in components.items():
            w = (_BASE_REGIME_WEIGHTS[k] / avail_weight) if v["data_available"] else 0.0
            effective_weights[k] = round(w, 4)
            composite += v["score"] * w
    else:
        composite = 50.0

    composite = round(max(0.0, min(100.0, composite)), 1)
    if composite >= 80.0:
        zone = "RISK_ON"
        posture = "Broad risk-on conditions observed; review risk limits before decisions"
    elif composite >= 40.0:
        zone = "NEUTRAL"
        posture = "Mixed conditions observed; no strong regime conclusion"
    else:
        zone = "RISK_OFF"
        posture = "Defensive market conditions observed; review existing risk controls"

    return {
        "score": composite,
        "zone": zone,
        "posture": posture,
        "components": components,
        "effective_weights": effective_weights,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


class KiBotQuantLearner:
    """Closed-loop quantitative learner for KiBot V3."""

    def __init__(self, db):
        self.db = db

    @staticmethod
    def load_cached(db) -> Dict[str, Any]:
        if db is not None and hasattr(db, "get_state"):
            try:
                raw = db.get_state("kibot_quant_learning")
                if isinstance(raw, str) and raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        return parsed
                elif isinstance(raw, dict):
                    return raw
            except Exception:
                pass
        return {}

    def evaluate_and_learn(
        self,
        fng_score: int = 50,
        macro_snapshot: Optional[Dict[str, Any]] = None,
        btc_daily_closes: Optional[List[float]] = None,
        btc_atr_pct: Optional[float] = None,
        persist_disk: bool = True,
    ) -> Dict[str, Any]:
        macro = macro_snapshot or {}
        demoted_live: List[str] = []
        strategy_adjustments: Dict[str, float] = {}
        pair_adjustments: Dict[str, float] = {}
        closed_rois: List[float] = []
        weekly_pnl_idr = 0.0
        max_dd_pct = 0.0
        consec_losses = int(float(self.db.get_state("sat_consecutive_losses") or 0.0))

        with self.db.get_connection() as conn:
            pos_rows = conn.execute(
                """
                SELECT pair, strategy_name, is_shadow, status, net_profit_idr, total_cost_idr, closed_at
                FROM satellite_positions
                WHERE status IN ('CLOSED_TP', 'CLOSED_BE', 'CLOSED_MFE', 'CLOSED_SL', 'CLOSED_TIME_STOP')
                ORDER BY id DESC LIMIT 300
                """
            ).fetchall()

            coins = [
                dict(r)
                for r in conn.execute(
                    "SELECT pair, last_price_idr, change_24h_pct, change_7d_pct, liquidity_tier FROM indodax_coin_knowledge WHERE liquidity_tier IN ('TIER1_BLUECHIP', 'TIER2_LIQUID_MIDCAP')"
                ).fetchall()
            ]

            # Auto-demote underperforming LIVE_ELIGIBLE sandbox strategies
            live_sb = conn.execute(
                "SELECT strategy_id, live_trades, live_wins, live_net_profit_idr FROM strategy_sandbox WHERE status = 'LIVE_ELIGIBLE'"
            ).fetchall()
            for sr in live_sb:
                lt = int(sr["live_trades"] or 0)
                lw = int(sr["live_wins"] or 0)
                lpnl = float(sr["live_net_profit_idr"] or 0.0)
                if lt >= 3 and (lpnl < 0.0 or (lw / lt) < 0.40):
                    sid = str(sr["strategy_id"])
                    conn.execute(
                        "UPDATE strategy_sandbox SET status = 'LIVE_DEMOTED', rejection_reason = 'live_underperformance_auto_demote', updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                        (sid,),
                    )
                    demoted_live.append(sid)

            # Collect drawdown from portfolio_snapshots
            snaps = conn.execute("SELECT total_equity_idr FROM portfolio_snapshots ORDER BY id ASC LIMIT 200").fetchall()
            if snaps:
                peak = 0.0
                for s in snaps:
                    eq = float(s[0] or 0.0)
                    peak = max(peak, eq)
                    if peak > 0:
                        max_dd_pct = max(max_dd_pct, ((peak - eq) / peak) * 100.0)
            conn.commit()

        week_cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        strat_buckets: Dict[str, List[tuple]] = {}
        pair_buckets: Dict[str, List[tuple]] = {}

        for r in pos_rows:
            cost = float(r["total_cost_idr"] or 0.0)
            pnl = float(r["net_profit_idr"] or 0.0)
            roi = (pnl / cost * 100.0) if cost > 0 else 0.0
            is_sh = int(r["is_shadow"] or 0) == 1
            w = 1.0 if is_sh else 2.0
            sname = str(r["strategy_name"] or "DIP_MEAN_REVERSION")
            pair = str(r["pair"] or "").upper()
            strat_buckets.setdefault(sname, []).append((roi, w))
            if pair:
                pair_buckets.setdefault(pair, []).append((roi, w))
            if not is_sh:
                closed_rois.append(roi)
                if str(r["closed_at"] or "") >= week_cutoff:
                    weekly_pnl_idr += pnl

        # Bayesian shrinkage expectancy (prior_weight=3.0, prior_roi=0.0)
        for sname, items in strat_buckets.items():
            w_sum = sum(w for _, w in items)
            shrunk_roi = sum(roi * w for roi, w in items) / (w_sum + 3.0)
            strategy_adjustments[sname] = round(max(-20.0, min(20.0, shrunk_roi * 3.0)), 2)

        for pair, items in pair_buckets.items():
            w_sum = sum(w for _, w in items)
            shrunk_roi = sum(roi * w for roi, w in items) / (w_sum + 3.0)
            pair_adjustments[pair] = round(max(-15.0, min(15.0, shrunk_roi * 2.5)), 2)

        # Portfolio risk metrics
        var_95 = historical_var(closed_rois, 0.95)
        cvar_95 = expected_shortfall(closed_rois, 0.95)
        eq_est = 0.0
        try:
            kpi_raw = self.db.get_state("kibot_kpi_snapshot")
            if kpi_raw:
                eq_est = float(json.loads(kpi_raw).get("total_equity_idr") or 0.0)
        except Exception:
            eq_est = 0.0
        weekly_pnl_pct = round((weekly_pnl_idr / eq_est * 100.0) if eq_est > 0 else 0.0, 2)
        streak_guard = evaluate_loss_streak_and_weekly_limits(consec_losses, weekly_pnl_pct)

        crypto_regime = compute_crypto_regime_composite(
            btc_daily_closes=btc_daily_closes,
            universe_coins=coins,
            eth_btc_24h_pct=float(macro.get("eth_btc_24h_pct") or 0.0),
            funding_rate_pct=macro.get("funding_rate_pct"),
            fng_score=fng_score,
            btc_atr_pct=btc_atr_pct,
        )

        report = {
            "ts": time.time(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "crypto_regime": crypto_regime,
            "strategy_adjustments": strategy_adjustments,
            "pair_adjustments": pair_adjustments,
            "demoted_live_strategies": demoted_live,
            "risk_metrics": {
                "var_95_pct": var_95,
                "cvar_95_pct": cvar_95,
                "weekly_pnl_pct": weekly_pnl_pct,
                "max_drawdown_pct": round(max_dd_pct, 2),
                "consecutive_losses": consec_losses,
                "loss_streak_guard": streak_guard,
            },
        }
        self.db.set_state("kibot_quant_learning", json.dumps(report))

        if persist_disk:
            try:
                LEARNING_JSON.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_p = tempfile.mkstemp(dir=str(LEARNING_JSON.parent), prefix="kql_", suffix=".tmp")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(report, fh, indent=2)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp_p, 0o644)
                os.replace(tmp_p, LEARNING_JSON)
            except Exception:
                pass

        return report
