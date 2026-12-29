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
