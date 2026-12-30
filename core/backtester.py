"""
Module: core.backtester
Event-driven OHLCV Backtester (Freqtrade-inspired) for KiBot V3 Indodax strategies.
Simulates Maker LIMIT fills, Take-Profit, Trailing Profit Lock, Breakeven Ratchet,
and exact 0.4322% Indodax Maker-Maker round-trip fees.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

from core.quant_indicators import compute_indicators, fetch_indodax_ohlcv

BUILTIN_QUANT_STRATEGIES: Dict[str, Dict[str, Any]] = {
    "DIP_MEAN_REVERSION": {
        "strategy_id": "DIP_MEAN_REVERSION",
        "entry_discount_pct": 0.003,
        "tp_pct": 0.042,
        "hard_sl_pct": 0.030,
        "trail_trigger_pct": 0.022,
        "trail_floor_pct": 0.010,
        "be_days": 7,
        "buy_ttl_hours": 6,
    },
    "CAPITULATION_SNIPER": {
        "strategy_id": "CAPITULATION_SNIPER",
        "entry_discount_pct": 0.005,
        "tp_pct": 0.058,
        "hard_sl_pct": 0.030,
        "trail_trigger_pct": 0.030,
        "trail_floor_pct": 0.012,
        "be_days": 10,
        "buy_ttl_hours": 6,
    },
    "MOMENTUM_PULLBACK": {
        "strategy_id": "MOMENTUM_PULLBACK",
        "entry_discount_pct": 0.002,
        "tp_pct": 0.045,
        "hard_sl_pct": 0.030,
        "trail_trigger_pct": 0.025,
        "trail_floor_pct": 0.010,
        "be_days": 7,
        "buy_ttl_hours": 6,
    },
    "RANGE_GRID_HARVESTER": {
        "strategy_id": "RANGE_GRID_HARVESTER",
        "entry_discount_pct": 0.002,
        "tp_pct": 0.036,
        "hard_sl_pct": 0.030,
        "trail_trigger_pct": 0.020,
        "trail_floor_pct": 0.009,
        "be_days": 7,
        "buy_ttl_hours": 6,
    },
    "EARLY_BREAKOUT_IGNITION": {
        "strategy_id": "EARLY_BREAKOUT_IGNITION",
        "entry_discount_pct": 0.0015,
        "tp_pct": 0.12,
        "hard_sl_pct": 0.028,
        "trail_trigger_pct": 0.020,
        "trail_floor_pct": 0.010,
        "be_days": 5,
        "buy_ttl_hours": 2,
    },
}


def _entry_signal(strategy_id: str, ind: Dict[str, Any], spec: Optional[Dict[str, Any]] = None) -> bool:
    rsi = float(ind.get("rsi14", 50.0))
    bb_b = float(ind.get("bb_pct_b", 0.5))
    vz = float(ind.get("vol_zscore", 0.0))
    trend = str(ind.get("trend", "CHOP"))
    rsi_cap = float((spec or {}).get("rsi_entry_max") or 0.0)
    if strategy_id == "DIP_MEAN_REVERSION":
        return rsi <= (rsi_cap or 36.0) and bb_b <= 0.20
    if strategy_id == "CAPITULATION_SNIPER":
        return rsi <= (rsi_cap or 26.0) and bb_b <= 0.08 and vz >= 1.0
    if strategy_id == "MOMENTUM_PULLBACK":
        return float(ind.get("ema21", 0.0)) > float(ind.get("ema50", 0.0)) and 38.0 <= rsi <= (rsi_cap or 52.0) and bool(ind.get("macd_turning_up"))
    if strategy_id == "RANGE_GRID_HARVESTER":
        return trend == "CHOP" and bb_b <= 0.15 and rsi <= (rsi_cap or 42.0)
    if strategy_id == "EARLY_BREAKOUT_IGNITION":
        return float(ind.get("close", 0.0)) > float(ind.get("ema9", 0.0)) > float(ind.get("ema21", 0.0)) > float(ind.get("ema50", 0.0)) and 52.0 <= rsi <= (rsi_cap or 70.0) and bool(ind.get("macd_turning_up")) and vz >= 1.5
    return rsi <= (rsi_cap or 38.0) and bb_b <= 0.25


def backtest_strategy(
    candles: List[Dict[str, float]],
    spec: Dict[str, Any],
    maker_fee_rt: float = 0.004322,
    notional_idr: float = 100_000.0,
) -> Dict[str, Any]:
    sid = str(spec.get("strategy_id") or spec.get("name") or "CUSTOM")
    if len(candles) < 60:
        return {"strategy_id": sid, "trades_count": 0, "wins": 0, "losses": 0, "win_rate_pct": 0.0, "net_roi_pct": 0.0, "profit_factor": 0.0, "max_drawdown_pct": 0.0, "sharpe_proxy": 0.0, "avg_hold_hours": 0.0, "open_unrealized_pct": 0.0, "passed_validation": False}

    disc = float(spec.get("entry_discount_pct") or 0.003)
    tp_pct = float(spec.get("tp_pct") or 0.042)
    trail_trig = float(spec.get("trail_trigger_pct") or 0.022)
    trail_floor = float(spec.get("trail_floor_pct") or 0.010)
    be_bars = int(spec.get("be_days") or 7) * 24
    ttl_bars = max(1, int(spec.get("buy_ttl_hours") or 6))

    pending_bid: Optional[Dict[str, Any]] = None
    open_pos: Optional[Dict[str, Any]] = None
    closed_rois: List[float] = []
    hold_bars: List[int] = []
    equity = notional_idr
    peak_eq = equity
    max_dd = 0.0

    for i in range(50, len(candles)):
        bar = candles[i]
        if open_pos is not None:
            open_pos["bars"] += 1
            entry_p = open_pos["entry"]
            prev_peak = open_pos["peak"]
            tp_p = entry_p * (1.0 + tp_pct)
            exit_p: Optional[float] = None

            trail_stop: Optional[float] = None
            hard_sl_pct = float(spec.get("hard_sl_pct") or 0.0)
            hard_sl_p = entry_p * (1.0 - hard_sl_pct) if hard_sl_pct > 0 else None
            if prev_peak >= entry_p * (1.0 + trail_trig):
                floor_p = entry_p * (1.0 + trail_floor)
                trail_stop = max(floor_p, prev_peak * 0.992)

            # Conservative intrabar fill order: SL / trailing stop checked BEFORE TP
            if hard_sl_p is not None and bar["low"] <= hard_sl_p:
                exit_p = hard_sl_p
            elif trail_stop is not None and bar["low"] <= trail_stop:
                exit_p = trail_stop
            elif bar["high"] >= tp_p:
                exit_p = tp_p
            elif open_pos["bars"] >= be_bars and bar["high"] >= entry_p * (1.0 + maker_fee_rt + 0.002):
                exit_p = entry_p * (1.0 + maker_fee_rt + 0.002)

            open_pos["peak"] = max(prev_peak, bar["high"])

            if exit_p is not None:
                gross_roi = (exit_p - entry_p) / entry_p
                net_roi = (gross_roi - maker_fee_rt) * 100.0
                closed_rois.append(net_roi)
                hold_bars.append(open_pos["bars"])
                equity *= (1.0 + net_roi / 100.0)
                peak_eq = max(peak_eq, equity)
                max_dd = max(max_dd, (peak_eq - equity) / peak_eq * 100.0)
                open_pos = None
            continue

        if pending_bid is not None:
            pending_bid["age"] += 1
            if bar["low"] <= pending_bid["price"]:
                open_pos = {"entry": pending_bid["price"], "peak": pending_bid["price"], "bars": 0}
                pending_bid = None
            elif pending_bid["age"] >= ttl_bars:
                pending_bid = None
            continue

        ind = compute_indicators(candles[max(0, i - 200) : i + 1])
        if _entry_signal(sid, ind, spec):
            bid_p = bar["close"] * (1.0 - disc)
            pending_bid = {"price": bid_p, "age": 0}

    open_unreal = 0.0
    if open_pos is not None:
        last_c = candles[-1]["close"]
        open_unreal = round(((last_c - open_pos["entry"]) / open_pos["entry"] - maker_fee_rt) * 100.0, 2)

    wins = sum(1 for r in closed_rois if r > 0)
    losses = sum(1 for r in closed_rois if r <= 0)
    n = len(closed_rois)
    gross_win = sum(r for r in closed_rois if r > 0)
    gross_loss = abs(sum(r for r in closed_rois if r <= 0))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (9.99 if gross_win > 0 else 0.0)
    net_roi_total = round(((equity / notional_idr) - 1.0) * 100.0, 2) if notional_idr > 0 else 0.0
    win_rate = round((wins / n) * 100.0, 1) if n > 0 else 0.0
    avg_r = (sum(closed_rois) / n) if n > 0 else 0.0
    std_r = math.sqrt(sum((r - avg_r) ** 2 for r in closed_rois) / n) if n > 1 else 1.0
    sharpe = round(avg_r / std_r, 2) if std_r > 0 and n > 0 else 0.0

    return {
        "strategy_id": sid,
        "trades_count": n,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate,
        "net_roi_pct": net_roi_total,
        "profit_factor": pf,
        "max_drawdown_pct": round(max_dd, 2),
        "sharpe_proxy": sharpe,
        "avg_hold_hours": round(sum(hold_bars) / len(hold_bars), 1) if hold_bars else 0.0,
        "open_unrealized_pct": open_unreal,
        "passed_validation": (net_roi_total > 0.0) and (n == 0 or pf >= 1.15),
    }


def run_portfolio_backtest_suite(
    pairs: Tuple[str, ...] = ("btc_idr", "eth_idr", "sol_idr", "xrp_idr"),
    days: int = 30,
    extra_specs: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    specs = list(BUILTIN_QUANT_STRATEGIES.values()) + list(extra_specs or [])
    per_pair: Dict[str, Any] = {}
    agg: Dict[str, List[Dict[str, Any]]] = {str(s.get("strategy_id") or s.get("name")): [] for s in specs}

    for pair in pairs:
        try:
            candles = fetch_indodax_ohlcv(pair, tf="60", days=days)
        except Exception:
            candles = []
        if len(candles) < 60:
            continue
        per_pair[pair] = []
        for s in specs:
            res = backtest_strategy(candles, s)
            per_pair[pair].append(res)
            agg[res["strategy_id"]].append(res)

    leaderboard: List[Dict[str, Any]] = []
    for sid, rows in agg.items():
        if not rows:
            continue
        total_trades = sum(r["trades_count"] for r in rows)
        avg_roi = round(sum(r["net_roi_pct"] for r in rows) / len(rows), 2)
        avg_wr = round(sum(r["win_rate_pct"] for r in rows) / len(rows), 1)
        avg_pf = round(sum(r["profit_factor"] for r in rows) / len(rows), 2)
        leaderboard.append({
            "strategy_id": sid,
            "pairs_tested": len(rows),
            "total_trades": total_trades,
            "avg_net_roi_pct": avg_roi,
            "avg_win_rate_pct": avg_wr,
            "avg_profit_factor": avg_pf,
        })
    leaderboard.sort(key=lambda x: (x["avg_net_roi_pct"], x["avg_profit_factor"]), reverse=True)
    return {"days": days, "pairs_tested": list(per_pair.keys()), "leaderboard": leaderboard, "per_pair": per_pair}
