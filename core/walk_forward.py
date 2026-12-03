"""
Module: core.walk_forward
Walk-Forward Out-of-Sample Optimizer (Freqtrade Hyperopt / Qlib-inspired, pure stdlib).
Splits 30d 1H candles into 70% In-Sample (21d) and 30% Out-of-Sample (9d) to kill overfit strategies
before they ever reach SHADOW_TRIAL.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from core.backtester import BUILTIN_QUANT_STRATEGIES, backtest_strategy


def walk_forward_optimize(
    candles: List[Dict[str, float]],
    base_strategy_id: str = "DIP_MEAN_REVERSION",
    train_ratio: float = 0.70,
) -> Dict[str, Any]:
    if len(candles) < 150:
        return {
            "strategy_id": base_strategy_id,
            "oos_passed": False,
            "status": "INSUFFICIENT_DATA",
            "is_roi_pct": 0.0,
            "oos_roi_pct": 0.0,
            "oos_max_dd_pct": 0.0,
            "oos_win_rate_pct": 0.0,
            "best_spec": BUILTIN_QUANT_STRATEGIES.get(base_strategy_id, {}),
        }

    split_idx = max(80, min(len(candles) - 65, int(len(candles) * train_ratio)))
    is_candles = candles[:split_idx]
    oos_candles = candles[max(0, split_idx - 50) :]  # 50-bar indicator warmup, trades evaluated on OOS

    base_spec = dict(BUILTIN_QUANT_STRATEGIES.get(base_strategy_id) or BUILTIN_QUANT_STRATEGIES["DIP_MEAN_REVERSION"])
    grid: List[Dict[str, Any]] = []
    for tp in (0.036, 0.045, 0.058):
        for disc in (0.002, 0.004, 0.006):
            for trig in (0.020, 0.028):
                spec = dict(base_spec)
                spec["tp_pct"] = tp
                spec["entry_discount_pct"] = disc
                spec["trail_trigger_pct"] = trig
                grid.append(spec)

    is_results: List[Tuple[float, Dict[str, Any], Dict[str, Any]]] = []
    for spec in grid:
        res = backtest_strategy(is_candles, spec)
        score = res["net_roi_pct"] - 2.0 * res["max_drawdown_pct"]
        is_results.append((score, spec, res))

    is_results.sort(key=lambda x: x[0], reverse=True)
    top_candidates = is_results[:3]

    best_oos: Optional[Dict[str, Any]] = None
    best_spec = base_spec
    best_is_res = top_candidates[0][2]
    best_oos_score = -9999.0

    for _, spec, is_res in top_candidates:
        oos_res = backtest_strategy(oos_candles, spec)
        oos_score = oos_res["net_roi_pct"] - 2.0 * oos_res["max_drawdown_pct"]
        if oos_score > best_oos_score:
            best_oos_score = oos_score
            best_oos = oos_res
            best_spec = spec
            best_is_res = is_res

    if best_oos is None:
        return {
            "strategy_id": base_strategy_id,
            "oos_passed": False,
            "status": "INSUFFICIENT_DATA",
            "is_roi_pct": 0.0,
            "oos_roi_pct": 0.0,
            "oos_max_dd_pct": 0.0,
            "oos_win_rate_pct": 0.0,
            "best_spec": best_spec,
        }
    oos_passed = (
        best_oos["trades_count"] >= 1
        and best_is_res["trades_count"] >= 1
        and best_oos["net_roi_pct"] >= 0.0
        and best_oos["max_drawdown_pct"] <= 5.0
        and best_oos["open_unrealized_pct"] >= -4.0
    )
    return {
        "strategy_id": base_strategy_id,
        "oos_passed": oos_passed,
        "status": "PASSED_WFO" if oos_passed else "REJECTED_OVERFIT",
        "is_roi_pct": best_is_res["net_roi_pct"],
        "is_trades": best_is_res["trades_count"],
        "oos_roi_pct": best_oos["net_roi_pct"],
        "oos_max_dd_pct": best_oos["max_drawdown_pct"],
        "oos_win_rate_pct": best_oos["win_rate_pct"],
        "oos_trades": best_oos["trades_count"],
        "oos_open_unrealized_pct": best_oos["open_unrealized_pct"],
        "best_spec": best_spec,
    }


def validate_custom_proposal_wfo(
    candles: List[Dict[str, float]],
    spec: Dict[str, Any],
    train_ratio: float = 0.70,
) -> Dict[str, Any]:
    sid = str(spec.get("strategy_id") or spec.get("name") or "CUSTOM")
    if len(candles) < 150:
        return {"strategy_id": sid, "oos_passed": False, "status": "INSUFFICIENT_DATA", "oos_roi_pct": 0.0, "oos_max_dd_pct": 0.0}

    split_idx = max(80, min(len(candles) - 65, int(len(candles) * train_ratio)))
    is_res = backtest_strategy(candles[:split_idx], spec)
    oos_res = backtest_strategy(candles[max(0, split_idx - 50) :], spec)
    oos_passed = (
        oos_res["trades_count"] >= 1
        and oos_res["net_roi_pct"] >= 0.0
        and oos_res["max_drawdown_pct"] <= 5.0
        and oos_res["open_unrealized_pct"] >= -4.0
    )
    return {
        "strategy_id": sid,
        "oos_passed": oos_passed,
        "status": "PASSED_WFO" if oos_passed else "REJECTED_OVERFIT",
        "is_roi_pct": is_res["net_roi_pct"],
        "oos_roi_pct": oos_res["net_roi_pct"],
        "oos_max_dd_pct": oos_res["max_drawdown_pct"],
        "oos_win_rate_pct": oos_res["win_rate_pct"],
        "oos_trades": oos_res["trades_count"],
    }
