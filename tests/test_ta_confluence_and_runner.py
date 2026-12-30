"""Unit tests for Synchronized 7-Gate TA Confluence, Strategy #6, 3-Stage Runner Stop & 2-Tranche Exit."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

from core.market_knowledge import MarketKnowledgeBase
from core.risk_shield import compute_dynamic_runner_stop
from core.satellite_swing import SatelliteSwingManager
from core.strategy_router import StrategyRouter
from core.ta_confluence import (
    analyze_candle_structure,
    evaluate_entry_confluence,
    evaluate_exit_momentum_signal,
)
from storage.database import Database


def _make_trend_candles(n: int = 40, start: float = 1000.0, step: float = 8.0, vol_last: float = 500.0):
    candles = []
    p = start
    for i in range(n):
        delta = (-step * 0.85) if (i % 3 == 1 and i < n - 3) else step
        o = p
        c = p + delta
        h = max(o, c) + abs(step) * 0.25
        l = min(o, c) - abs(step) * 0.2
        v = vol_last if i >= n - 2 else 100.0
        candles.append({"ts": 1798000000 + i * 900, "open": o, "high": h, "low": l, "close": c, "volume": v})
        p = c
    return candles


def test_candle_structure_and_entry_confluence():
    c15 = _make_trend_candles(40, start=1000.0, step=4.0, vol_last=500.0)
    c1h = _make_trend_candles(40, start=950.0, step=3.0, vol_last=400.0)
    res_ok = evaluate_entry_confluence(
        "EARLY_BREAKOUT_IGNITION",
        "RIVER_IDR",
        c15,
        c1h,
        spread_pct=0.20,
        orderbook_walls={"sell_wall_blocking": False, "obi": 0.20},
        tp_pct=0.18,
    )
    assert res_ok["passed"] is True
    assert res_ok["confluence_score"] >= 70.0
    assert res_ok["is_runner"] is True

    # Parabolic overextension (>18% above 1H EMA21) -> VETO
    c1h_parabolic = _make_trend_candles(40, start=1000.0, step=3.0, vol_last=500.0)
    c1h_parabolic[-1]["close"] = c1h_parabolic[-2]["close"] * 1.28
    c1h_parabolic[-1]["high"] = c1h_parabolic[-1]["close"] * 1.01
    res_ext = evaluate_entry_confluence("EARLY_BREAKOUT_IGNITION", "PUMP_IDR", c15, c1h_parabolic, spread_pct=0.20, tp_pct=0.18)
    assert res_ext["passed"] is False
    assert res_ext["veto_reason"] == "OVEREXTENDED_ABOVE_1H_EMA21"

    # Blow-off shooting star -> VETO
    c15_star = _make_trend_candles(40, start=1000.0, step=4.0, vol_last=500.0)
    prev_c = c15_star[-2]["close"]
    c15_star[-1] = {"ts": 1798099999, "open": prev_c, "close": prev_c + 1.0, "low": prev_c - 1.0, "high": prev_c + 50.0, "volume": 500.0}
    res_star = evaluate_entry_confluence("EARLY_BREAKOUT_IGNITION", "STAR_IDR", c15_star, c1h, spread_pct=0.20, tp_pct=0.18)
    assert res_star["passed"] is False
    assert res_star["veto_reason"] == "BLOWOFF_SHOOTING_STAR"

    # Falling knife dip -> VETO
    c15_knife = _make_trend_candles(40, start=1500.0, step=-10.0, vol_last=300.0)
    res_knife = evaluate_entry_confluence("DIP_MEAN_REVERSION", "DIP_IDR", c15_knife, c1h, spread_pct=0.20, tp_pct=0.065)
    assert res_knife["passed"] is False
    assert res_knife["veto_reason"] == "FALLING_KNIFE_NO_REVERSAL"

    # Sell wall blocking -> VETO
    res_wall = evaluate_entry_confluence(
        "EARLY_BREAKOUT_IGNITION", "WALL_IDR", c15, c1h, spread_pct=0.20,
        orderbook_walls={"sell_wall_blocking": True, "obi": -0.5}, tp_pct=0.18,
    )
    assert res_wall["passed"] is False
    assert res_wall["veto_reason"] == "SELL_WALL_BLOCKING"


def test_dynamic_runner_stop_and_exit_momentum():
    assert compute_dynamic_runner_stop(1000.0, 1010.0) is None
    s1 = compute_dynamic_runner_stop(1000.0, 1020.0)
    assert s1 is not None and s1["stage"] == "STAGE1_RISK_FREE_LOCK" and s1["stop_price"] >= 1009.3
    s2 = compute_dynamic_runner_stop(1000.0, 1060.0)
    assert s2 is not None and s2["stage"] == "STAGE2_CHANDELIER_LOCK" and s2["stop_price"] >= 1022.0
    s3 = compute_dynamic_runner_stop(1000.0, 1350.0)
    assert s3 is not None and s3["stage"] == "STAGE3_RUNNER_TRAIL" and s3["stop_price"] >= 1252.0

    # 15m EMA(9) 2-bar break exit (>= 35 bars for MACD(12,26,9))
    c15_break = _make_trend_candles(45, start=1000.0, step=6.0, vol_last=200.0)
    for k in (-4, -3, -2, -1):
        c15_break[k]["close"] = c15_break[k - 1]["close"] - 25.0
    sig = evaluate_exit_momentum_signal(900.0, c15_break[-1]["close"], 1150.0, c15_break)
    assert sig["should_exit"] is True
    assert sig["reason"] == "EMA9_2BAR_MOMENTUM_BREAK"


def test_pick_top_candidates_catches_breakout_and_skips_crashed_top(tmp_path):
    db = Database(str(tmp_path / "top.db"))
    kb = MarketKnowledgeBase(db)
    router = StrategyRouter(db, kb)
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO indodax_coin_knowledge (
                pair, ticker_id, compact_id, base_asset, price_precision, quantity_increment,
                last_price_idr, best_bid_idr, best_ask_idr, high_24h_idr, low_24h_idr,
                vol_24h_idr, spread_pct, range_24h_pct, change_24h_pct, change_7d_pct,
                range_position, pullback_from_high_pct, liquidity_tier, is_stablecoin, is_maintenance
            ) VALUES
            ('RIVER_IDR', 'river_idr', 'riveridr', 'RIVER', 1, 1e-4, 31440, 31400, 31460, 33000, 24900, 4670000000, 0.20, 32.5, 20.0, 50.0, 0.80, 4.7, 'TIER2_LIQUID_MIDCAP', 0, 0),
            ('WEALTH_IDR', 'wealth_idr', 'wealthidr', 'WEALTH', 1, 1e-4, 420000, 418000, 420000, 700000, 150000, 2910000000, 0.39, 366.0, 128.0, 126.0, 0.49, 40.0, 'TIER3_WATCHLIST', 0, 0)
            """
        )
        conn.commit()
    cands = router.pick_top_candidates(fng_score=40, btc_24h_pct=0.5, limit=5)
    pairs = [c["pair"] for c in cands]
    assert "RIVER_IDR" in pairs
    assert "WEALTH_IDR" not in pairs


def test_2tranche_runner_split_on_fill(tmp_path):
    async def _run():
        db = Database(str(tmp_path / "tr.db"))
        kb = MarketKnowledgeBase(db)
        router = StrategyRouter(db, kb)
        mock_client = MagicMock()
        mock_client.get_summaries = AsyncMock(return_value={"tickers": {"river_idr": {"last": "31400", "buy": "31350", "sell": "31450"}}})
        mock_client.get_pair_rules = AsyncMock(return_value={"riveridr": {"price_precision": 1.0, "quantity_increment": 1e-4}})
        mock_client.get_order_status = AsyncMock(return_value={"status": "FILLED"})
        mock_client.place_sell_order = AsyncMock(return_value={"orderId": "TP-A-1"})
        mgr = SatelliteSwingManager(db, MagicMock(), mock_client, paper_mode=False, market_kb=kb, strategy_router=router)
        with db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO satellite_positions (
                    pair, asset, status, is_paper, buy_order_id, entry_price, qty,
                    notional_idr, buy_fee_idr, total_cost_idr, tp_price, be_price,
                    strategy_name, is_shadow
                ) VALUES ('RIVER_IDR', 'RIVER', 'BUY_PENDING', 0, 'BUY-1', 31400.0, 1.0, 31400.0, 34.89, 31434.89, 37052.0, 31745.0, 'EARLY_BREAKOUT_IGNITION', 0)
                """
            )
            conn.commit()
        res = await mgr.reconcile_positions()
        assert res["reconciled_fills"] == 1
        with db.get_connection() as conn:
            row = conn.execute("SELECT status, tp_tranche_b_active, tp_tranche_b_qty, tp_order_id FROM satellite_positions WHERE buy_order_id='BUY-1'").fetchone()
        assert row["status"] == "TP_PENDING"
        assert row["tp_tranche_b_active"] == 1
        assert row["tp_tranche_b_qty"] == 0.5
        assert row["tp_order_id"] == "TP-A-1"

    asyncio.run(_run())


def test_sandbox_obi_veto_split_rr_and_unfilled_auto_cancel(tmp_path):
    c15 = _make_trend_candles(40, start=1000.0, step=4.0, vol_last=500.0)
    c1h = _make_trend_candles(40, start=950.0, step=3.0, vol_last=400.0)

    # 1. Sandbox momentum strategy must NOT bypass OBI gate
    res_sb = evaluate_entry_confluence(
        "ZURA_ETH_MOMENTUM_REBOUND", "SOL_IDR", c15, c1h,
        spread_pct=0.05, orderbook_walls={"sell_wall_blocking": False, "obi": -0.33}, tp_pct=0.048,
    )
    assert res_sb["passed"] is False
    assert res_sb["veto_reason"] == "NEGATIVE_OBI_SELL_PRESSURE"

    # 2. Split R:R allows DIP_MEAN_REVERSION (4.5%) & RANGE_GRID_HARVESTER (3.8%)
    c15_dip = _make_trend_candles(40, start=1500.0, step=-8.0, vol_last=300.0)
    c15_dip[-1]["close"] = c15_dip[-2]["close"] + 15.0
    c15_dip[-1]["open"] = c15_dip[-2]["close"] - 2.0
    res_dip = evaluate_entry_confluence("DIP_MEAN_REVERSION", "STRK_IDR", c15_dip, c1h, spread_pct=0.24, tp_pct=0.045)
    assert res_dip["passed"] is True

    # 3. EARLY_BREAKOUT_IGNITION demoted from live rotation
    db = Database(str(tmp_path / "rot.db"))
    kb = MarketKnowledgeBase(db)
    router = StrategyRouter(db, kb)
    rot = router.select_active_rotation(50, 0.5, 55.0)
    assert "EARLY_BREAKOUT_IGNITION" not in rot["satellite_rotation"]

    # 4. Unfilled BUY_PENDING auto-cancels on CANCELLED_RAN_AWAY (+2% away after 15m)
    async def _run_cancel():
        mock_client = MagicMock()
        mock_client.get_summaries = AsyncMock(return_value={"tickers": {"hype_idr": {"last": "1230000", "buy": "1229000", "sell": "1231000"}}})
        mock_client.get_pair_rules = AsyncMock(return_value={"hypeidr": {"price_precision": 1.0, "quantity_increment": 1e-4}})
        mock_client.get_order_status = AsyncMock(return_value={"status": "OPEN", "executedQty": "0"})
        mock_client.cancel_order = AsyncMock(return_value=True)
        mgr = SatelliteSwingManager(db, MagicMock(), mock_client, paper_mode=False, market_kb=kb, strategy_router=router)
        from datetime import datetime, timedelta, timezone
        old_ts = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
        with db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO satellite_positions (
                    pair, asset, status, is_paper, buy_order_id, entry_price, qty,
                    notional_idr, buy_fee_idr, total_cost_idr, tp_price, be_price,
                    strategy_name, is_shadow, created_at
                ) VALUES ('HYPE_IDR', 'HYPE', 'BUY_PENDING', 0, 'ORD-HYPE', 1200000.0, 0.02, 24000.0, 26.6, 24026.6, 1254000.0, 1208400.0, 'DIP_MEAN_REVERSION', 0, ?)
                """,
                (old_ts,),
            )
            conn.commit()
        res = await mgr.reconcile_positions()
        assert res["expired_buys"] == 1
        assert mgr.get_dry_powder_idr() == 24026.6
        st = db.get_connection().execute("SELECT status FROM satellite_positions WHERE buy_order_id='ORD-HYPE'").fetchone()[0]
        assert st == "CANCELLED_RAN_AWAY"

    asyncio.run(_run_cancel())
