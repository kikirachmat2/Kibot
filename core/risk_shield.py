"""
Module: core.risk_shield
Stability-First Portfolio Risk Engine (VectorBT / LEAN-inspired, pure stdlib):
- Inverse-Volatility (ATR) position sizing
- BTC-Altcoin Correlation / Breakdown Guard
- 3-Tier Portfolio Drawdown Shield (NORMAL_STABLE / CAUTIOUS_SHIELD / CRITICAL_DEFENSE)
- ATR-scaled MFE Trailing Profit Lock
"""

from __future__ import annotations

from typing import Any, Dict, Optional

try:
    from config.fees import IDR_BUY_FEES, IDR_SELL_FEES, ROUNDTRIP_MAKER_MAKER_PCT
    DEFAULT_MAKER_FEE_RT = ROUNDTRIP_MAKER_MAKER_PCT / 100.0
    DEFAULT_MAKER_TAKER_FEE_RT = (IDR_BUY_FEES.maker_pct + IDR_SELL_FEES.taker_pct) / 100.0
except Exception:
    DEFAULT_MAKER_FEE_RT = 0.004322
    DEFAULT_MAKER_TAKER_FEE_RT = 0.005322


def compute_atr_position_scale(
    atr_pct: float,
    target_atr_pct: float = 1.2,
    min_scale: float = 0.35,
    max_scale: float = 1.0,
) -> float:
    safe_atr = max(0.30, float(atr_pct or 1.2))
    raw = float(target_atr_pct) / safe_atr
    return round(max(min_scale, min(max_scale, raw)), 3)


def evaluate_correlation_guard(
    btc_4h_trend: str,
    btc_rsi14: float,
    alt_btc_corr: float,
    pair: str,
) -> Dict[str, Any]:
    clean_pair = str(pair or "").lower()
    if clean_pair == "btc_idr":
        return {"allowed": True, "reason": "BTC_EXEMPT"}
    trend = str(btc_4h_trend or "CHOP").upper()
    rsi = 50.0 if btc_rsi14 is None else float(btc_rsi14)
    corr = float(alt_btc_corr or 0.0)
    if trend == "DOWNTREND" and rsi < 38.0:
        return {"allowed": False, "reason": f"BTC_4H_DOWNTREND_RSI_{rsi:.1f}"}
    if trend == "DOWNTREND" and corr >= 0.85:
        return {"allowed": False, "reason": f"HIGH_BTC_CORR_{corr:.2f}_DOWNTREND"}
    return {"allowed": True, "reason": "CORR_OK"}


def evaluate_drawdown_shield(
    current_equity: float,
    peak_equity: float,
    daily_pnl_pct: float = 0.0,
) -> Dict[str, Any]:
    eq = max(0.0, float(current_equity or 0.0))
    pk = max(eq, float(peak_equity or eq))
    dd_pct = round(((pk - eq) / pk * 100.0) if pk > 0 else 0.0, 2)
    dpnl = float(daily_pnl_pct or 0.0)

    if dd_pct >= 10.0 or dpnl <= -6.0:
        return {
            "mode": "CRITICAL_DEFENSE",
            "drawdown_pct": dd_pct,
            "size_mult": 0.0,
            "allow_new_entries": False,
            "escalate_heavy": True,
        }
    if dd_pct >= 6.0 or dpnl <= -3.5:
        return {
            "mode": "CAUTIOUS_SHIELD",
            "drawdown_pct": dd_pct,
            "size_mult": 0.5,
            "allow_new_entries": True,
            "escalate_heavy": True,
        }
    return {
        "mode": "NORMAL_STABLE",
        "drawdown_pct": dd_pct,
        "size_mult": 1.0,
        "allow_new_entries": True,
        "escalate_heavy": False,
    }


def compute_mfe_trailing_stop(
    entry_price: float,
    peak_price: float,
    atr_pct: float = 1.5,
    maker_fee_rt: float = DEFAULT_MAKER_FEE_RT,
) -> Optional[float]:
    entry = float(entry_price or 0.0)
    peak = float(peak_price or 0.0)
    if entry <= 0.0 or peak <= entry:
        return None
    peak_gain = (peak - entry) / entry
    if peak_gain < 0.022:
        return None
    floor_rt = max(float(maker_fee_rt), DEFAULT_MAKER_TAKER_FEE_RT)
    floor_price = entry * (1.0 + floor_rt + 0.005)
    trail_offset = max(0.008, min(0.018, (float(atr_pct or 1.5) / 100.0) * 1.1))
    trail_price = peak * (1.0 - trail_offset)
    return round(max(floor_price, trail_price), 2)


def compute_atr_stop_loss(
    entry_price: float,
    atr_pct: float = 1.5,
    multiplier: float = 2.0,
    min_sl_pct: float = 0.020,
    max_sl_pct: float = 0.032,
) -> float:
    """Volatility-adaptive stop-loss: entry * (1 - clamp(atr_pct/100 * multiplier, min_sl, max_sl))."""
    entry = float(entry_price or 0.0)
    if entry <= 0.0:
        return 0.0
    raw_sl = (max(0.30, float(atr_pct or 1.5)) / 100.0) * float(multiplier)
    sl_pct = max(float(min_sl_pct), min(float(max_sl_pct), raw_sl))
    return round(entry * (1.0 - sl_pct), 2)


def compute_chandelier_trailing_stop(
    entry_price: float,
    highest_price: float,
    atr_pct: float = 1.5,
    multiplier: float = 2.2,
    maker_fee_rt: float = DEFAULT_MAKER_FEE_RT,
) -> Optional[float]:
    """Chandelier Exit: highest_price * (1 - clamp(atr*mult, 1.0%, 2.5%)), floored above maker-taker RT + 0.5%."""
    entry = float(entry_price or 0.0)
    peak = float(highest_price or 0.0)
    if entry <= 0.0 or peak <= entry:
        return None
    if ((peak - entry) / entry) < 0.022:
        return None
    floor_rt = max(float(maker_fee_rt), DEFAULT_MAKER_TAKER_FEE_RT)
    floor_price = entry * (1.0 + floor_rt + 0.005)
    offset = max(0.010, min(0.025, (max(0.30, float(atr_pct or 1.5)) / 100.0) * float(multiplier)))
    trail_price = peak * (1.0 - offset)
    return round(max(floor_price, trail_price), 2)


def historical_var(returns: list[float], confidence: float = 0.95) -> float:
    """Historical Value-at-Risk (positive loss % magnitude) at given confidence; 0.0 if < 5 samples."""
    clean = sorted(float(r) for r in (returns or []) if r is not None)
    if len(clean) < 5:
        return 0.0
    idx = max(0, min(len(clean) - 1, int((1.0 - float(confidence)) * len(clean))))
    val = clean[idx]
    return round(abs(val), 4) if val < 0 else 0.0


def expected_shortfall(returns: list[float], confidence: float = 0.95) -> float:
    """Conditional VaR / Expected Shortfall (average loss beyond VaR threshold); 0.0 if < 5 samples."""
    clean = sorted(float(r) for r in (returns or []) if r is not None)
    if len(clean) < 5:
        return 0.0
    idx = max(1, int((1.0 - float(confidence)) * len(clean)))
    tail = [r for r in clean[:idx] if r < 0]
    if not tail:
        return 0.0
    return round(abs(sum(tail) / len(tail)), 4)


def evaluate_loss_streak_and_weekly_limits(
    consecutive_losses: int,
    weekly_pnl_pct: float,
) -> Dict[str, Any]:
    """Risk-management skill: graduated loss-streak scaling (3/5/7) + weekly loss limits (-5/-7/-10%)."""
    consec = max(0, int(consecutive_losses or 0))
    wpnl = float(weekly_pnl_pct or 0.0)
    halt = False
    size_mult = 1.0
    reasons: list[str] = []

    if consec >= 7:
        halt = True
        size_mult = 0.0
        reasons.append("LOSS_STREAK_7_HALT_24H")
    elif consec >= 5:
        size_mult = min(size_mult, 0.25)
        reasons.append("LOSS_STREAK_5_MIN_SIZE")
    elif consec >= 3:
        size_mult = min(size_mult, 0.50)
        reasons.append("LOSS_STREAK_3_HALF_SIZE")

    if wpnl <= -10.0:
        halt = True
        size_mult = 0.0
        reasons.append("WEEKLY_LOSS_10PCT_HALT_48H")
    elif wpnl <= -7.0:
        size_mult = min(size_mult, 0.25)
        reasons.append("WEEKLY_LOSS_7PCT_MIN_SIZE")
    elif wpnl <= -5.0:
        size_mult = min(size_mult, 0.50)
        reasons.append("WEEKLY_LOSS_5PCT_HALF_SIZE")

    return {
        "allowed": not halt,
        "size_mult": round(size_mult, 3),
        "reason": ";".join(reasons) if reasons else "OK",
        "consecutive_losses": consec,
        "weekly_pnl_pct": round(wpnl, 2),
    }


def compute_dynamic_runner_stop(
    entry_price: float,
    highest_price: float,
    atr_pct: float = 1.5,
    maker_fee_rt: float = DEFAULT_MAKER_FEE_RT,
) -> Optional[Dict[str, Any]]:
    """3-Stage Dynamic Runner Stop: Stage 1 risk-free (+1.8%), Stage 2 Chandelier (+4%), Stage 3 Runner (+10%+)."""
    entry = float(entry_price or 0.0)
    peak = float(highest_price or 0.0)
    if entry <= 0.0 or peak <= entry:
        return None
    peak_gain = (peak - entry) / entry
    if peak_gain < 0.018:
        return None

    atr_dec = max(0.30, float(atr_pct or 1.5)) / 100.0
    fee_safe_floor = entry * (1.0 + max(float(maker_fee_rt), DEFAULT_MAKER_TAKER_FEE_RT) + 0.004)

    if peak_gain < 0.040:
        stop = round(fee_safe_floor, 2)
        stage = "STAGE1_RISK_FREE_LOCK"
    elif peak_gain < 0.100:
        offset = max(0.012, min(0.022, atr_dec * 1.6))
        stop = round(max(entry * 1.022, peak * (1.0 - offset)), 2)
        stage = "STAGE2_CHANDELIER_LOCK"
    else:
        offset = max(0.015, min(0.035, atr_dec * 1.5))
        ratchet_floor = entry * (1.0 + peak_gain * 0.72)
        stop = round(max(ratchet_floor, peak * (1.0 - offset)), 2)
        stage = "STAGE3_RUNNER_TRAIL"

    return {
        "stop_price": stop,
        "stage": stage,
        "peak_gain_pct": round(peak_gain * 100.0, 2),
    }
