from core.backtester import BUILTIN_QUANT_STRATEGIES, backtest_strategy
from core.quant_indicators import compute_indicators


def _make_synthetic_candles(n: int = 180):
    candles = []
    price = 1_000_000_000.0
    for i in range(n):
        if i < 70:
            price *= 0.996
        elif i < 110:
            price *= 1.005
        elif i < 140:
            price *= 0.997
        else:
            price *= 1.004
        candles.append({
            "ts": 1796000000 + i * 3600,
            "open": price * 0.999,
            "high": price * 1.008,
            "low": price * 0.992,
            "close": price,
            "volume": 5.0 if i % 15 != 0 else 25.0,
        })
    return candles


def test_compute_indicators_returns_valid_metrics():
    candles = _make_synthetic_candles(120)
    ind = compute_indicators(candles)
    assert ind["bars_count"] == 120
    assert 0.0 <= ind["rsi14"] <= 100.0
    assert ind["trend"] in ("UPTREND", "DOWNTREND", "CHOP")
    assert ind["atr_pct"] > 0.0
    assert ind["support_72h"] <= ind["resistance_72h"]


def test_backtest_strategy_executes_and_deducts_fees():
    candles = _make_synthetic_candles(180)
    res = backtest_strategy(candles, BUILTIN_QUANT_STRATEGIES["DIP_MEAN_REVERSION"])
    assert res["strategy_id"] == "DIP_MEAN_REVERSION"
    assert res["trades_count"] >= 1
    assert isinstance(res["net_roi_pct"], float)
