"""
Module: core.quant_indicators
Pure-Python stdlib technical & microstructure indicators (Freqtrade-inspired, zero pandas/numpy bloat).
Supports:
- Indodax TradingView OHLCV history_v2
- Indodax Orderbook Imbalance (OBI)
- Binance Futures Funding Rate
- EMA, Wilder RSI, MACD, Bollinger Bands, Wilder ATR, Volume Z-Score
"""

from __future__ import annotations

import json
import math
import time
import urllib.request
from typing import Any, Dict, List, Optional


def _http_get_json(url: str, timeout: int = 8) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_indodax_ohlcv(pair: str, tf: str = "60", days: int = 30) -> List[Dict[str, float]]:
    clean = pair.upper().replace("_", "")
    sym = clean if clean.endswith("IDR") else clean + "IDR"
    now_ts = int(time.time())
    from_ts = now_ts - int(days) * 86400
    url = f"https://indodax.com/tradingview/history_v2?symbol={sym}&tf={tf}&from={from_ts}&to={now_ts}"
    raw = _http_get_json(url, timeout=10)
    if not isinstance(raw, list):
        return []
    candles: List[Dict[str, float]] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        try:
            candles.append({
                "ts": int(row["Time"]),
                "open": float(row["Open"]),
                "high": float(row["High"]),
                "low": float(row["Low"]),
                "close": float(row["Close"]),
                "volume": float(row.get("Volume") or 0.0),
            })
        except Exception:
            continue
    candles.sort(key=lambda x: x["ts"])
    return candles


def fetch_orderbook_imbalance(pair: str, levels: int = 10) -> Dict[str, float]:
    clean_pair = pair.lower().replace("_", "")
    url = f"https://indodax.com/api/depth/{clean_pair}"
    data = _http_get_json(url, timeout=6)
    buys = (data.get("buy") or [])[:levels] if isinstance(data, dict) else []
    sells = (data.get("sell") or [])[:levels] if isinstance(data, dict) else []
    bid_vol = sum(float(p) * float(q) for p, q in buys)
    ask_vol = sum(float(p) * float(q) for p, q in sells)
    best_bid = float(buys[0][0]) if buys else 0.0
    best_ask = float(sells[0][0]) if sells else 0.0
    spread_pct = ((best_ask - best_bid) / best_bid * 100.0) if best_bid > 0 and best_ask > 0 else 0.0
    obi = (bid_vol - ask_vol) / max(1.0, bid_vol + ask_vol)
    return {
        "bid_vol_idr": round(bid_vol, 2),
        "ask_vol_idr": round(ask_vol, 2),
        "obi": round(obi, 4),
        "spread_pct": round(spread_pct, 4),
    }


def fetch_binance_funding(symbol: str = "BTCUSDT") -> Dict[str, Any]:
    url = f"https://fapi.binance.com/fapi/v1/premiumIndex?symbol={symbol.upper()}"
    data = _http_get_json(url, timeout=6)
    rate = float(data.get("lastFundingRate") or 0.0) if isinstance(data, dict) else 0.0
    mark = float(data.get("markPrice") or 0.0) if isinstance(data, dict) else 0.0
    rate_pct = round(rate * 100.0, 4)
    if rate_pct >= 0.03:
        crowding = "OVERLEVERAGED_LONG"
    elif rate_pct <= -0.01:
        crowding = "SHORT_SQUEEZE_SETUP"
    else:
        crowding = "NEUTRAL"
    return {"funding_rate_pct": rate_pct, "mark_price_usd": round(mark, 2), "crowding": crowding}


def ema_series(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(float(v) * k + out[-1] * (1.0 - k))
    return out


def rsi_wilder(closes: List[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains: List[float] = []
    losses: List[float] = []
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        gains.append(max(0.0, diff))
        losses.append(max(0.0, -diff))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(0.0, diff)) / period
        avg_loss = (avg_loss * (period - 1) + max(0.0, -diff)) / period
    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def macd(closes: List[float], fast: int = 12, slow: int = 26, signal: int = 9) -> Dict[str, Any]:
    if len(closes) < slow + signal:
        return {"macd": 0.0, "signal": 0.0, "hist": 0.0, "turning_up": False}
    ema_f = ema_series(closes, fast)
    ema_s = ema_series(closes, slow)
    macd_line = [f - s for f, s in zip(ema_f, ema_s)]
    sig_line = ema_series(macd_line, signal)
    hist_now = macd_line[-1] - sig_line[-1]
    hist_prev = macd_line[-2] - sig_line[-2]
    return {
        "macd": round(macd_line[-1], 4),
        "signal": round(sig_line[-1], 4),
        "hist": round(hist_now, 4),
        "turning_up": hist_now > hist_prev,
    }


def bollinger_bands(closes: List[float], period: int = 20, mult: float = 2.0) -> Dict[str, float]:
    if len(closes) < period:
        c = closes[-1] if closes else 0.0
        return {"upper": c, "mid": c, "lower": c, "pct_b": 0.5}
    window = closes[-period:]
    mid = sum(window) / period
    var = sum((x - mid) ** 2 for x in window) / period
    std = math.sqrt(var)
    upper = mid + mult * std
    lower = mid - mult * std
    width = upper - lower
    pct_b = (closes[-1] - lower) / width if width > 0 else 0.5
    return {"upper": round(upper, 2), "mid": round(mid, 2), "lower": round(lower, 2), "pct_b": round(pct_b, 4)}


def atr_wilder(candles: List[Dict[str, float]], period: int = 14) -> float:
    if len(candles) < period + 1:
        return 0.0
    trs: List[float] = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return round(atr, 4)


def volume_zscore(volumes: List[float], period: int = 20) -> float:
    if len(volumes) < period:
        return 0.0
    win = volumes[-period:]
    mean = sum(win) / period
    std = math.sqrt(sum((v - mean) ** 2 for v in win) / period)
    if std <= 0:
        return 0.0
    return round((volumes[-1] - mean) / std, 3)


def compute_indicators(candles: List[Dict[str, float]]) -> Dict[str, Any]:
    if not candles:
        return {"bars_count": 0}
    closes = [c["close"] for c in candles]
    vols = [c["volume"] for c in candles]
    close = closes[-1]
    e9 = ema_series(closes, 9)[-1]
    e21 = ema_series(closes, 21)[-1]
    e50 = ema_series(closes, 50)[-1]
    e200 = ema_series(closes, min(200, len(closes)))[-1]

    if e9 > e21 > e50:
        trend = "UPTREND"
    elif e9 < e21 < e50:
        trend = "DOWNTREND"
    else:
        trend = "CHOP"

    m = macd(closes)
    bb = bollinger_bands(closes)
    atr14 = atr_wilder(candles, 14)
    atr_pct = round((atr14 / close) * 100.0, 3) if close > 0 else 0.0
    recent72 = candles[-72:]
    return {
        "bars_count": len(candles),
        "close": round(close, 2),
        "ema9": round(e9, 2),
        "ema21": round(e21, 2),
        "ema50": round(e50, 2),
        "ema200": round(e200, 2),
        "trend": trend,
        "rsi14": rsi_wilder(closes, 14),
        "macd_hist": m["hist"],
        "macd_turning_up": m["turning_up"],
        "bb_upper": bb["upper"],
        "bb_mid": bb["mid"],
        "bb_lower": bb["lower"],
        "bb_pct_b": bb["pct_b"],
        "atr14": atr14,
        "atr_pct": atr_pct,
        "vol_zscore": volume_zscore(vols, 20),
        "support_72h": round(min(c["low"] for c in recent72), 2),
        "resistance_72h": round(max(c["high"] for c in recent72), 2),
    }


def resample_ohlcv(candles_1h: List[Dict[str, float]], bucket_sec: int = 14400) -> List[Dict[str, float]]:
    """Resamples 1H candles into 4H (14400s) or 1D (86400s) bars without extra HTTP calls."""
    if not candles_1h:
        return []
    buckets: Dict[int, List[Dict[str, float]]] = {}
    for c in candles_1h:
        b = (int(c["ts"]) // bucket_sec) * bucket_sec
        buckets.setdefault(b, []).append(c)
    out: List[Dict[str, float]] = []
    for b_ts in sorted(buckets.keys()):
        grp = buckets[b_ts]
        out.append({
            "ts": b_ts,
            "open": grp[0]["open"],
            "high": max(x["high"] for x in grp),
            "low": min(x["low"] for x in grp),
            "close": grp[-1]["close"],
            "volume": sum(x["volume"] for x in grp),
        })
    return out


def fetch_multi_timeframe_indicators(pair: str) -> Dict[str, Any]:
    """Fetches 1H (30d) + 1D (90d) Indodax candles and derives 4H via resampling."""
    c1h = fetch_indodax_ohlcv(pair, tf="60", days=30)
    c4h = resample_ohlcv(c1h, 14400)
    c1d = fetch_indodax_ohlcv(pair, tf="1D", days=90)
    i1h = compute_indicators(c1h)
    i4h = compute_indicators(c4h)
    i1d = compute_indicators(c1d)

    t4 = i4h.get("trend", "CHOP")
    t1d = i1d.get("trend", "CHOP")
    rsi1h = float(i1h.get("rsi14", 50.0))
    if t4 == "UPTREND" and t1d == "UPTREND":
        confluence = "BULLISH_ALIGNED"
    elif t4 == "DOWNTREND" and t1d == "DOWNTREND":
        confluence = "OVERSOLD_REVERSAL" if (rsi1h <= 32.0 and i1h.get("macd_turning_up")) else "BEARISH_ALIGNED"
    else:
        confluence = "MIXED_CHOP"

    natr_4h = float(i4h.get("atr_pct") or 1.5)
    vol_regime = "LOW_VOL" if natr_4h < 0.7 else ("HIGH_VOL_SHOCK" if natr_4h > 3.5 else "NORMAL_VOL")
    return {"1h": i1h, "4h": i4h, "1d": i1d, "mtf_confluence": confluence, "vol_regime": vol_regime}


def fetch_orderbook_walls(pair: str, levels: int = 20, tick: Optional[float] = None) -> Dict[str, Any]:
    """Detects strongest Indodax Bid Wall (0.15%-1.0% below best_bid) & Sell Wall blocking."""
    empty = {
        "bid_wall_price": 0.0,
        "bid_wall_idr": 0.0,
        "suggested_bid_price": 0.0,
        "sell_wall_blocking": False,
        "obi": 0.0,
        "spread_pct": 0.0,
    }
    clean_pair = pair.lower().replace("_", "")
    try:
        data = _http_get_json(f"https://indodax.com/api/depth/{clean_pair}", timeout=6)
    except Exception:
        return empty
    buys = (data.get("buy") or [])[:levels] if isinstance(data, dict) else []
    sells = (data.get("sell") or [])[:levels] if isinstance(data, dict) else []
    if not buys or not sells:
        return empty

    best_bid = float(buys[0][0])
    best_ask = float(sells[0][0])
    if best_bid <= 0 or best_ask <= 0:
        return empty
    if tick is None or float(tick) <= 0:
        safe_tick = 1000.0 if best_bid >= 1_000_000 else (1.0 if best_bid >= 100 else 0.01)
    else:
        safe_tick = max(1e-8, float(tick))
    spread_pct = ((best_ask - best_bid) / best_bid * 100.0) if best_bid > 0 else 0.0
    bid_vol = sum(float(p) * float(q) for p, q in buys[:10])
    ask_vol = sum(float(p) * float(q) for p, q in sells[:10])
    obi = (bid_vol - ask_vol) / max(1.0, bid_vol + ask_vol)

    band_hi, band_lo = best_bid * 0.9985, best_bid * 0.990
    best_wall_p, best_wall_idr = 0.0, 0.0
    for p_s, q_s in buys:
        p, q = float(p_s), float(q_s)
        if band_lo <= p <= band_hi and (p * q) > best_wall_idr:
            best_wall_p, best_wall_idr = p, p * q

    ask_minus_tick = (best_ask - safe_tick) if (best_ask - safe_tick) > 0 else best_bid
    suggested_bid = min(best_bid, ask_minus_tick, best_wall_p + safe_tick) if best_wall_p > 0 else round(best_bid * 0.997, 2)
    sell_wall_blocking = ask_vol > 2.5 * max(1.0, bid_vol)
    return {
        "bid_wall_price": best_wall_p,
        "bid_wall_idr": round(best_wall_idr, 2),
        "suggested_bid_price": round(max(0.0, suggested_bid), 2),
        "sell_wall_blocking": sell_wall_blocking,
        "obi": round(obi, 4),
        "spread_pct": round(spread_pct, 4),
    }


def fetch_macro_snapshot() -> Dict[str, Any]:
    """Fetches Binance Funding, Open Interest 24h delta, ETH/BTC 24h %, and Indodax USDT_IDR 24h %."""
    funding: Dict[str, Any] = {"funding_rate_pct": 0.0, "crowding": "NEUTRAL"}
    try:
        funding = fetch_binance_funding("BTCUSDT")
    except Exception:
        pass
    oi_chg_pct, oi_now = 0.0, 0.0
    try:
        oi_hist = _http_get_json("https://fapi.binance.com/futures/data/openInterestHist?symbol=BTCUSDT&period=1h&limit=24", timeout=6)
        if isinstance(oi_hist, list) and len(oi_hist) >= 2:
            oi_first = float(oi_hist[0].get("sumOpenInterest") or 0.0)
            oi_now = float(oi_hist[-1].get("sumOpenInterest") or 0.0)
            if oi_first > 0:
                oi_chg_pct = round((oi_now - oi_first) / oi_first * 100.0, 2)
    except Exception:
        pass

    eth_btc_24h_pct = 0.0
    try:
        eb = _http_get_json("https://api.binance.com/api/v3/ticker/24hr?symbol=ETHBTC", timeout=6)
        if isinstance(eb, dict):
            eth_btc_24h_pct = round(float(eb.get("priceChangePercent") or 0.0), 2)
    except Exception:
        pass

    usdt_idr_24h_pct, usdt_idr_last = 0.0, 0.0
    try:
        uc = fetch_indodax_ohlcv("usdt_idr", tf="240", days=3)
        if len(uc) >= 7:
            usdt_idr_last = uc[-1]["close"]
            prev = uc[-7]["close"]
            if prev > 0:
                usdt_idr_24h_pct = round((usdt_idr_last - prev) / prev * 100.0, 2)
    except Exception:
        pass

    return {
        "funding_rate_pct": funding.get("funding_rate_pct", 0.0),
        "crowding": funding.get("crowding", "NEUTRAL"),
        "oi_btc": round(oi_now, 2),
        "oi_24h_pct": oi_chg_pct,
        "eth_btc_24h_pct": eth_btc_24h_pct,
        "usdt_idr_last": usdt_idr_last,
        "usdt_idr_24h_pct": usdt_idr_24h_pct,
    }


def compute_pairwise_correlation(closes_a: List[float], closes_b: List[float], window: int = 24) -> float:
    n = min(len(closes_a), len(closes_b))
    if n < window + 1:
        return 0.0
    ra = [(closes_a[i] - closes_a[i - 1]) / closes_a[i - 1] for i in range(n - window, n) if closes_a[i - 1] > 0]
    rb = [(closes_b[i] - closes_b[i - 1]) / closes_b[i - 1] for i in range(n - window, n) if closes_b[i - 1] > 0]
    m = min(len(ra), len(rb))
    if m < 5:
        return 0.0
    ra, rb = ra[-m:], rb[-m:]
    ma, mb = sum(ra) / m, sum(rb) / m
    num = sum((a - ma) * (b - mb) for a, b in zip(ra, rb))
    den = math.sqrt(sum((a - ma) ** 2 for a in ra) * sum((b - mb) ** 2 for b in rb))
    return round(num / den, 3) if den > 0 else 0.0
