"""
Module: core.ta_confluence
Synchronized Multi-Timeframe TA, Candle Price-Action & Indodax Fee-Hurdle Confluence Engine.

Pure stdlib (zero pandas/numpy bloat). Provides:
1. analyze_candle_structure: body/wick ratios, shooting-star blow-off, bullish absorption, higher-lows, vol ratios, EMA9 2-bar break
2. evaluate_entry_confluence: 15m + 1H EMA/RSI/MACD/ATR/VolZ + candle structure + OBI/sell-wall + exact Indodax PRO fee+spread R:R gate
3. evaluate_exit_momentum_signal: 15m EMA(9) 2-bar break & volume-decay exhaustion for live runners
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from config.fees import IDR_BUY_FEES, IDR_SELL_FEES
from core.quant_indicators import compute_indicators, ema_series

_MOMENTUM_STRATEGIES = frozenset({
    "EARLY_BREAKOUT_IGNITION",
    "RS_MOMENTUM_LEADER",
    "MOMENTUM_PULLBACK",
})
_MEAN_REV_STRATEGIES = frozenset({
    "DIP_MEAN_REVERSION",
    "CAPITULATION_SNIPER",
})


def _classify_strategy_family(strategy_name: str) -> str:
    sname = str(strategy_name or "DIP_MEAN_REVERSION").upper()
    if sname in _MOMENTUM_STRATEGIES or any(k in sname for k in ("MOMENTUM", "BREAKOUT", "LEADER", "SURGE", "TREND")):
        return "MOMENTUM"
    if sname == "RANGE_GRID_HARVESTER" or "GRID" in sname or "RANGE" in sname:
        return "RANGE"
    return "MEAN_REVERSION"


def analyze_candle_structure(candles: List[Dict[str, float]]) -> Dict[str, Any]:
    """Analyzes recent candle body/wick price action, volume ratios, and EMA(9) 2-bar breakdown."""
    if not candles or len(candles) < 3:
        return {
            "body_ratio": 0.0,
            "upper_wick_ratio": 0.0,
            "lower_wick_ratio": 0.0,
            "is_bullish": False,
            "is_blowoff_shooting_star": False,
            "is_bullish_absorption": False,
            "higher_lows": False,
            "vol_ratio_5_20": 1.0,
            "vol_decay_3_20": 1.0,
            "below_ema9_2bars": False,
        }

    c = candles[-1]
    prev = candles[-2]
    prev2 = candles[-3]

    rng = max(1e-12, float(c["high"]) - float(c["low"]))
    o, h, l, cl = float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"])
    body_ratio = abs(cl - o) / rng
    upper_wick_ratio = (h - max(o, cl)) / rng
    lower_wick_ratio = (min(o, cl) - l) / rng
    is_bullish = cl > o

    is_blowoff_shooting_star = (upper_wick_ratio > 0.55 and body_ratio < 0.35)
    is_bullish_absorption = (lower_wick_ratio >= 0.40 and cl >= o) or (cl > float(prev["close"]) and is_bullish)
    higher_lows = l >= min(float(prev["low"]), float(prev2["low"])) * 0.997

    vols = [float(x.get("volume") or 0.0) for x in candles]
    v20_slice = vols[-20:] if len(vols) >= 20 else vols
    v5_slice = vols[-5:] if len(vols) >= 5 else vols
    v3_slice = vols[-3:] if len(vols) >= 3 else vols
    v20 = sum(v20_slice) / max(1, len(v20_slice))
    v5 = sum(v5_slice) / max(1, len(v5_slice))
    v3 = sum(v3_slice) / max(1, len(v3_slice))
    vol_ratio_5_20 = (v5 / v20) if v20 > 0 else 1.0
    vol_decay_3_20 = (v3 / v20) if v20 > 0 else 1.0

    closes = [float(x["close"]) for x in candles]
    below_ema9_2bars = False
    if len(closes) >= 10:
        e9 = ema_series(closes, 9)
        below_ema9_2bars = (closes[-1] < e9[-1]) and (closes[-2] < e9[-2])

    return {
        "body_ratio": round(body_ratio, 3),
        "upper_wick_ratio": round(upper_wick_ratio, 3),
        "lower_wick_ratio": round(lower_wick_ratio, 3),
        "is_bullish": is_bullish,
        "is_blowoff_shooting_star": is_blowoff_shooting_star,
        "is_bullish_absorption": is_bullish_absorption,
        "higher_lows": higher_lows,
        "vol_ratio_5_20": round(vol_ratio_5_20, 3),
        "vol_decay_3_20": round(vol_decay_3_20, 3),
        "below_ema9_2bars": below_ema9_2bars,
    }


def evaluate_entry_confluence(
    strategy_name: str,
    pair: str,
    candles_15m: List[Dict[str, float]],
    candles_1h: List[Dict[str, float]],
    spread_pct: float = 0.20,
    orderbook_walls: Optional[Dict[str, Any]] = None,
    tp_pct: float = 0.045,
    sl_cap_pct: float = 0.030,
) -> Dict[str, Any]:
    """Synchronized 7-Gate Entry Confluence (15m + 1H TA + Candle + OBI + Indodax Fee/RR)."""
    sname = str(strategy_name or "DIP_MEAN_REVERSION").upper()
    if not candles_15m or len(candles_15m) < 25 or not candles_1h or len(candles_1h) < 25:
        return {
            "passed": False,
            "veto_reason": "INSUFFICIENT_OHLCV",
            "confluence_score": 0.0,
            "is_runner": sname in ("EARLY_BREAKOUT_IGNITION", "RS_MOMENTUM_LEADER"),
            "reasons": ["Insufficient 15m/1H OHLCV bars (<25)"],
        }

    ind_15m = compute_indicators(candles_15m)
    ind_1h = compute_indicators(candles_1h)
    struct_15m = analyze_candle_structure(candles_15m)
    struct_1h = analyze_candle_structure(candles_1h)

    close_1h = float(ind_1h.get("close") or 0.0)
    ema21_1h = float(ind_1h.get("ema21") or 0.0)
    dist_ema21_1h_pct = ((close_1h - ema21_1h) / ema21_1h * 100.0) if ema21_1h > 0 else 0.0

    # 1. Exact Indodax PRO Fee + Spread Net R:R Hurdle (split by strategy family)
    family = _classify_strategy_family(sname)
    urgent_rt = (IDR_BUY_FEES.maker_pct + IDR_SELL_FEES.taker_pct) / 100.0  # 0.005322
    spread_dec = max(0.0, float(spread_pct or 0.0)) / 100.0
    total_friction = urgent_rt + spread_dec
    atr_pct_1h = float(ind_1h.get("atr_pct") or 1.5)
    sl_pct = max(0.022, min(float(sl_cap_pct), (atr_pct_1h / 100.0) * 2.0))
    net_reward = float(tp_pct) - total_friction
    net_risk = sl_pct + total_friction
    net_rr = (net_reward / net_risk) if net_risk > 0 else 0.0

    min_tp_req = max(0.045, 4.5 * total_friction) if family == "MOMENTUM" else max(0.032, 4.0 * total_friction)
    min_rr_req = 1.35 if family == "MOMENTUM" else 1.00
    if float(tp_pct) < min_tp_req or net_rr < min_rr_req:
        return {
            "passed": False,
            "veto_reason": "FEE_RR_HURDLE_FAILED",
            "confluence_score": 0.0,
            "is_runner": sname in ("EARLY_BREAKOUT_IGNITION", "RS_MOMENTUM_LEADER"),
            "net_rr": round(net_rr, 2),
            "reasons": [f"tp={tp_pct:.3f}, friction={total_friction:.4f}, net_rr={net_rr:.2f} < {min_rr_req:.2f}"],
        }

    # 2. Orderbook OBI & Sell-Wall Gate (enforced across ALL strategies including sandbox)
    obi_val = 0.0
    if isinstance(orderbook_walls, dict) and orderbook_walls:
        if orderbook_walls.get("sell_wall_blocking"):
            return {
                "passed": False,
                "veto_reason": "SELL_WALL_BLOCKING",
                "confluence_score": 0.0,
                "is_runner": sname in ("EARLY_BREAKOUT_IGNITION", "RS_MOMENTUM_LEADER"),
                "reasons": ["Indodax orderbook sell wall blocking"],
            }
        obi_val = float(orderbook_walls.get("obi") or 0.0)
        obi_floor = -0.20 if family == "MOMENTUM" else -0.45
        if obi_val < obi_floor:
            return {
                "passed": False,
                "veto_reason": "NEGATIVE_OBI_SELL_PRESSURE",
                "confluence_score": 0.0,
                "is_runner": sname in ("EARLY_BREAKOUT_IGNITION", "RS_MOMENTUM_LEADER"),
                "reasons": [f"Negative OBI {obi_val:.2f} < {obi_floor:.2f}"],
            }

    rsi14_15m = float(ind_15m.get("rsi14") or 50.0)
    close_15m = float(ind_15m.get("close") or 0.0)
    ema9_15m = float(ind_15m.get("ema9") or 0.0)
    ema21_15m = float(ind_15m.get("ema21") or 0.0)
    macd_hist_15m = float(ind_15m.get("macd_hist") or 0.0)
    macd_up_15m = bool(ind_15m.get("macd_turning_up"))
    vol_z_15m = float(ind_15m.get("vol_zscore") or 0.0)
    vol_z_1h = float(ind_1h.get("vol_zscore") or 0.0)

    def _veto(code: str, msg: str) -> Dict[str, Any]:
        return {
            "passed": False,
            "veto_reason": code,
            "confluence_score": 0.0,
            "is_runner": sname in ("EARLY_BREAKOUT_IGNITION", "RS_MOMENTUM_LEADER"),
            "reasons": [msg],
        }

    # 3. Strategy-Family TA + Candle Confirmation (zero bypass for sandbox)
    if family == "MOMENTUM":
        if dist_ema21_1h_pct > 18.0:
            return _veto("OVEREXTENDED_ABOVE_1H_EMA21", f"1H dist_ema21={dist_ema21_1h_pct:.1f}% > 18%")
        if rsi14_15m > 78.0:
            return _veto("RSI_15M_OVERBOUGHT_CHASE", f"15m RSI={rsi14_15m:.1f} > 78")
        if struct_15m["is_blowoff_shooting_star"]:
            return _veto("BLOWOFF_SHOOTING_STAR", "15m blow-off shooting star wick detected")
        if close_15m <= ema21_15m * 0.998 or not (ema9_15m >= ema21_15m * 0.997 or macd_up_15m):
            return _veto("EMA_15M_NOT_BULLISH", "15m price/EMA9 not above EMA21")
        if not (46.0 <= rsi14_15m <= 78.0) or not (macd_up_15m or macd_hist_15m > 0.0):
            return _veto("MOMENTUM_15M_WEAK", f"15m RSI={rsi14_15m:.1f}, macd_up={macd_up_15m}, hist={macd_hist_15m:.4f}")
        if sname == "EARLY_BREAKOUT_IGNITION":
            if not (vol_z_15m >= 0.8 or struct_15m["vol_ratio_5_20"] >= 1.30 or vol_z_1h >= 0.8):
                return _veto("NO_VOLUME_SURGE", f"vol_z_15m={vol_z_15m:.2f}, vol_ratio={struct_15m['vol_ratio_5_20']:.2f}")
    elif family == "MEAN_REVERSION":
        if rsi14_15m > 45.0:
            return _veto("FALLING_KNIFE_NO_REVERSAL", f"15m RSI={rsi14_15m:.1f} > 45 for dip/capitulation")
        if not (macd_up_15m or struct_15m["is_bullish_absorption"] or struct_15m["higher_lows"]):
            return _veto("FALLING_KNIFE_NO_REVERSAL", "No bullish absorption, higher-low, or MACD turn on 15m")
    elif family == "RANGE":
        if str(ind_1h.get("trend") or "CHOP") == "DOWNTREND" and not macd_up_15m:
            return _veto("RANGE_BREAKDOWN_DOWNTREND", "1H downtrend without 15m MACD turn")

    # 4. Composite Confluence Score (0-100)
    score = 50.0
    reasons: List[str] = []
    if ema9_15m >= ema21_15m and close_15m >= ema21_15m:
        score += 15.0
        reasons.append("15m_EMA_aligned")
    if macd_up_15m or macd_hist_15m > 0:
        score += 10.0
        reasons.append("MACD_bullish")
    if vol_z_15m >= 0.8 or struct_15m["vol_ratio_5_20"] >= 1.30:
        score += 10.0
        reasons.append("Volume_surge")
    if struct_15m["is_bullish_absorption"] or (struct_15m["is_bullish"] and not struct_15m["is_blowoff_shooting_star"]):
        score += 10.0
        reasons.append("Clean_candle")
    if obi_val > 0.05:
        score += 5.0
        reasons.append("Positive_OBI")
    if dist_ema21_1h_pct > 12.0:
        score -= 8.0
    if float(spread_pct or 0.0) > 0.30:
        score -= 5.0

    score = round(max(0.0, min(100.0, score)), 1)
    return {
        "passed": True,
        "veto_reason": "",
        "confluence_score": score,
        "is_runner": sname in ("EARLY_BREAKOUT_IGNITION", "RS_MOMENTUM_LEADER"),
        "atr_pct_1h": round(atr_pct_1h, 3),
        "sl_pct": round(sl_pct, 4),
        "tp_pct": round(float(tp_pct), 4),
        "total_friction_pct": round(total_friction * 100.0, 3),
        "net_rr": round(net_rr, 2),
        "rsi14_15m": rsi14_15m,
        "vol_ratio_5_20": struct_15m["vol_ratio_5_20"],
        "ema9_15m": ema9_15m,
        "ema21_15m": ema21_15m,
        "struct_1h_bullish": struct_1h["is_bullish"],
        "reasons": reasons,
    }


def evaluate_exit_momentum_signal(
    entry_price: float,
    current_price: float,
    highest_price: float,
    candles_15m: List[Dict[str, float]],
) -> Dict[str, Any]:
    """Evaluates 15m EMA(9) 2-bar break and volume-decay exhaustion for live profitable runners."""
    entry = float(entry_price or 0.0)
    curr = float(current_price or 0.0)
    peak = float(highest_price or curr)
    if entry <= 0.0 or curr <= 0.0 or not candles_15m or len(candles_15m) < 12:
        return {"should_exit": False, "reason": "HOLD_RUNNER"}

    unrealized_pct = (curr - entry) / entry
    if unrealized_pct < 0.035:
        return {"should_exit": False, "reason": "BELOW_PROFIT_THRESHOLD"}

    ind_15m = compute_indicators(candles_15m)
    struct_15m = analyze_candle_structure(candles_15m)

    if struct_15m["below_ema9_2bars"] and float(ind_15m.get("macd_hist") or 0.0) < 0.0:
        return {"should_exit": True, "reason": "EMA9_2BAR_MOMENTUM_BREAK"}

    if unrealized_pct >= 0.050 and struct_15m["vol_decay_3_20"] < 0.30 and peak > 0.0:
        pullback_from_peak = (peak - curr) / peak
        if pullback_from_peak >= 0.015:
            return {"should_exit": True, "reason": "VOLUME_DECAY_EXHAUSTION"}

    return {"should_exit": False, "reason": "HOLD_RUNNER"}
