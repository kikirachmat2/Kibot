#!/usr/bin/env python3
"""
Level-3 Quant Chaos & Regime Stress-Test Simulator (Good, Bad, Crash, Overfit, Edge-Cases).
"""

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.backtester import BUILTIN_QUANT_STRATEGIES, backtest_strategy
from core.risk_shield import (
    compute_atr_position_scale,
    compute_mfe_trailing_stop,
    evaluate_correlation_guard,
    evaluate_drawdown_shield,
)
from core.walk_forward import validate_custom_proposal_wfo, walk_forward_optimize


def _gen_candles(mode: str, n: int = 240):
    candles = []
    p = 1_000_000_000.0
    for i in range(n):
        if mode == "bull_rally":
            p *= 0.994 if (40 <= i <= 55 or 110 <= i <= 122) else 1.004
        elif mode == "flash_crash":
            p *= 0.985 if 120 <= i <= 135 else 1.001
        elif mode == "sideways_chop":
            p *= 0.996 if (i % 24) < 12 else 1.0042
        elif mode == "overfit_trap":
            # Wins in first 70% (IS), crashes in last 30% (OOS)
            if i < int(n * 0.70):
                p *= 0.995 if (i % 20) < 8 else 1.006
            else:
                p *= 0.992
        candles.append({
            "ts": 1796000000 + i * 3600,
            "open": p * 0.999,
            "high": p * 1.009,
            "low": p * 0.991,
            "close": p,
            "volume": 10.0,
        })
    return candles


def main():
    # 1. Bull Rally + MFE Trailing Lock
    stop = compute_mfe_trailing_stop(100_000_000.0, 105_000_000.0, atr_pct=1.2)
    assert stop is not None and stop > 100_932_200.0, f"MFE trailing stop failed: {stop}"
    print("[PASS] 1. Bull Rally MFE Trailing Profit Lock:", stop)

    # 2. Flash Crash Drawdown Shield + Correlation Guard
    sh = evaluate_drawdown_shield(89_000.0, 100_000.0, daily_pnl_pct=-10.5)
    assert sh["mode"] == "CRITICAL_DEFENSE" and sh["size_mult"] == 0.0 and sh["escalate_heavy"] is True
    cg = evaluate_correlation_guard("DOWNTREND", 30.0, 0.90, "eth_idr")
    assert cg["allowed"] is False
    print("[PASS] 2. Flash Crash Shield & Correlation Guard:", sh["mode"], cg["reason"])

    # 3. Sideways Chop Grid
    chop_res = backtest_strategy(_gen_candles("sideways_chop", 240), BUILTIN_QUANT_STRATEGIES["RANGE_GRID_HARVESTER"])
    assert chop_res["net_roi_pct"] >= 0.0, f"Sideways chop failed: {chop_res}"
    print("[PASS] 3. Sideways Chop Grid Net ROI:", chop_res["net_roi_pct"], "%")

    # 4. Overfitted Strategy Trap -> Walk-Forward OOS Rejection
    overfit_candles = _gen_candles("overfit_trap", 240)
    wfo_res = validate_custom_proposal_wfo(overfit_candles, BUILTIN_QUANT_STRATEGIES["DIP_MEAN_REVERSION"])
    assert wfo_res["oos_passed"] is False and wfo_res["status"] == "REJECTED_OVERFIT", f"Overfit not caught: {wfo_res}"
    print("[PASS] 4. Overfit Trap Caught by WFO OOS:", wfo_res["status"], "OOS ROI:", wfo_res["oos_roi_pct"])

    # 5. Extreme ATR Volatility Sizing
    scale = compute_atr_position_scale(atr_pct=4.8)
    assert scale == 0.35, f"Expected min scale 0.35, got {scale}"
    print("[PASS] 5. Extreme ATR Volatility Scale:", scale)

    # 6. Bull Walk-Forward Optimization
    wfo_bull = walk_forward_optimize(_gen_candles("bull_rally", 240), "DIP_MEAN_REVERSION")
    assert "oos_roi_pct" in wfo_bull
    print("[PASS] 6. Walk-Forward Optimizer Completed:", wfo_bull["status"])

    # 7. Micro-capital Rp 195k fee & MFE Maker-Taker floor stress
    stop_mt = compute_mfe_trailing_stop(100_000_000.0, 102_500_000.0, atr_pct=1.2)
    assert stop_mt is not None and stop_mt >= 101_032_200.0, f"MFE Maker-Taker floor too low: {stop_mt}"
    print("[PASS] 7. Rp 195k Maker-Taker Fee Floor Lock:", stop_mt)

    # 8. auto_quant allocator modes (IDR_CASH hold / PAXG_IDR / BTC-ETH)
    from core.allocator import allocate
    assert allocate(50_000.0, quant_target="IDR_CASH") == {}
    assert allocate(50_000.0, quant_target="PAXG_IDR") == {"PAXG": 50_000.0}
    assert "BTC" in allocate(50_000.0, quant_target="BTC_IDR")
    print("[PASS] 8. AutoQuant Allocator Modes (IDR_CASH / PAXG_IDR / BTC_IDR)")

    # 9. Adversarial CEO directive clamp test
    import json as _j, os as _o, tempfile as _tf, time as _tm
    from intelligence.zura_gatekeeper import read_ceo_directives
    with _tf.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
        _j.dump({"ts": _tm.time(), "departments": {"kael": {"risk_multiplier": 9.9, "regime_bias": "DEFENSIVE", "ttl_hours": 12}}}, tf)
        tf_path = tf.name
    try:
        d = read_ceo_directives(override_path=tf_path)
        assert d["active"] is True and d["risk_multiplier"] == 0.50 and d["regime_bias"] == "DEFENSIVE", d
    finally:
        _o.unlink(tf_path)
    print("[PASS] 9. Adversarial CEO Directive Clamped to <= 0.50 Defensive")

    # 10. CLOSED_SL KPI visibility check
    import sqlite3 as _sq
    from core.kpi_tracker import KPITracker
    from core.market_knowledge import MarketKnowledgeBase
    from core.strategy_router import StrategyRouter
    from storage.database import Database
    with _tf.TemporaryDirectory() as td:
        tdb = Database(f"{td}/sl.db")
        with tdb.get_connection() as conn:
            conn.execute(
                "INSERT INTO satellite_positions (pair, asset, strategy_name, is_shadow, status, qty, entry_price, notional_idr, tp_price, be_price, total_cost_idr, buy_fee_idr, sell_fee_idr, net_profit_idr) "
                "VALUES ('BTC_IDR','BTC','RS_MOMENTUM_LEADER',0,'CLOSED_SL',0.0001,1000000000,100000,1050000000,1010000000,100000,111,400,-3500)"
            )
            conn.commit()
        sr = StrategyRouter(tdb, MarketKnowledgeBase(tdb))
        sc = sr.get_strategy_scores()["RS_MOMENTUM_LEADER"]
        assert sc["trades"] == 1 and sc["wins"] == 0 and sc["realized_net_profit_idr"] == -3500.0, sc
    print("[PASS] 10. CLOSED_SL Included in Router/KPI Scores:", sc["realized_net_profit_idr"])

    print("CHAOS_AND_REGIMES_SIMULATION_PASSED")


if __name__ == "__main__":
    main()
