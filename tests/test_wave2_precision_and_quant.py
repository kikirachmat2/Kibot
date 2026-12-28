"""Wave 2 verification tests for KiBot precision, fill recording, cash refund, risk caps, and quant hygiene."""
import asyncio
import importlib
import math
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import config.settings as cfg_mod
import core.auto_quant_lab as aql
import core.backtester as bt
import core.walk_forward as wf
from ingestion.indodax_client import IndodaxClient
from main import KiBotV3Orchestrator


def test_settings_default_risk_caps_match_20pct_ceiling(monkeypatch):
    monkeypatch.delenv("SATELLITE_ALLOC_PCT", raising=False)
    monkeypatch.delenv("SATELLITE_MAX_EXPOSURE_PCT", raising=False)
    s = cfg_mod.Settings()
    assert s.SATELLITE_ALLOC_PCT == 0.15
    assert s.SATELLITE_MAX_EXPOSURE_PCT == 0.20


def test_auto_quant_lab_uses_env_db_path_and_slippage(monkeypatch, tmp_path):
    custom_db = tmp_path / "custom_kibot.db"
    monkeypatch.setenv("KIBOT_DB_PATH", str(custom_db))
    monkeypatch.setenv("QUANT_SLIPPAGE_RT", "0.0025")
    reloaded = importlib.reload(aql)
    assert reloaded.DB_PATH == custom_db
    assert math.isclose(reloaded.SLIPPAGE_RT, 0.0025)
    assert math.isclose(reloaded.TOTAL_COST_RT, reloaded.FEE_RT + 0.0025)
    monkeypatch.delenv("KIBOT_DB_PATH", raising=False)
    monkeypatch.delenv("QUANT_SLIPPAGE_RT", raising=False)
    importlib.reload(aql)


def test_backtester_checks_stop_loss_before_take_profit():
    # Need >= 60 candles for backtest_strategy (line 79)
    candles = []
    for i in range(62):
        px = 100.0 if i < 50 else 99.0
        candles.append({"open": px, "high": px + 0.5, "low": px - 0.5, "close": px, "volume": 1000.0})
    orig = bt._entry_signal
    try:
        bt._entry_signal = lambda sid, ind, spec: True
        # Bar 50 places bid at 99*0.997 = 98.703
        candles[51] = {"open": 99.0, "high": 99.5, "low": 98.0, "close": 99.0, "volume": 1000.0}
        # Bar 52 pushes peak high >= 98.703*1.020 (100.677) to arm trail stop
        candles[52] = {"open": 99.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 1000.0}
        # Bar 53 hits BOTH high >= TP (105+) AND low <= trail_stop (101.184) -> must exit at trail_stop, NOT TP
        candles[53] = {"open": 101.0, "high": 108.0, "low": 98.0, "close": 105.0, "volume": 1000.0}
        # Stop subsequent re-entries
        bt._entry_signal = lambda sid, ind, spec: (ind.get("price", 0) == 99.0 and len(candles) == 62)
        calls = {"n": 0}
        def one_shot(sid, ind, spec):
            calls["n"] += 1
            return calls["n"] == 1
        bt._entry_signal = one_shot
        spec = {
            "strategy_id": "DIP_MEAN_REVERSION",
            "entry_discount_pct": 0.003,
            "tp_pct": 0.045,
            "trail_trigger_pct": 0.020,
            "trail_floor_pct": 0.010,
            "be_days": 14,
            "buy_ttl_hours": 6,
        }
        res = bt.backtest_strategy(candles, spec)
        assert res["trades_count"] == 1
        # At trail_stop (max(98.703*1.01, 102*0.992)=101.184), gross ROI ~2.51%, net ~2.08% (< 4.0% TP)
        assert res["net_roi_pct"] < 3.0
    finally:
        bt._entry_signal = orig


def test_walk_forward_evaluates_only_single_is_champion(monkeypatch):
    calls = []

    def fake_bt(candles, spec):
        calls.append((len(candles), spec["tp_pct"], spec["entry_discount_pct"], spec["trail_trigger_pct"]))
        return {
            "net_roi_pct": 2.0,
            "max_drawdown_pct": 0.5,
            "trades_count": 2,
            "win_rate_pct": 50.0,
            "open_unrealized_pct": 0.0,
        }

    monkeypatch.setattr(wf, "backtest_strategy", fake_bt)
    candles = [{"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 10.0} for _ in range(200)]
    res = wf.walk_forward_optimize(candles)
    assert res["oos_passed"] is True
    # Grid = 3*3*2 = 18 IS evaluations + EXACTLY 1 OOS evaluation (NOT 3!)
    assert len(calls) == 19


def test_live_limit_surge_refunds_cash_and_ttl_records_actual_fill(tmp_path):
    async def _run():
        client = MagicMock()
        client.get_pair_rules = AsyncMock(return_value={
            "btcidr": {"quantity_increment": 0.0001, "price_precision": 1000.0}
        })
        client.cancel_order = AsyncMock(return_value={"status": "CANCELED"})
        client.get_order_status = AsyncMock(return_value={"status": "CANCELED"})
        client.place_buy_order = AsyncMock(return_value={
            "orderId": "FILL123",
            "price": 1_000_000_000.0,
            "executedQty": 0.0001,
            "fee": 211.1,
        })
        bot = KiBotV3Orchestrator(db_path=str(tmp_path / "live_w2.db"), paper_mode=False, indodax_client=client)
        bot.portfolio.deposit_cash(200_000.0, record_event=False)
        bot.portfolio.withdraw_cash(100_000.0, record_event=False)
        past = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()

        def _idr():
            pos = bot.portfolio.get_position("IDR")
            return pos.amount if pos else 0.0

        # Case 1: EXPIRED_PRICE_SURGED must refund reserved cash
        bot.portfolio.save_open_order("btc_idr", "BUY", "LIMIT", 900_000_000.0, 0.0001, 100_000.0, past, "ORD_SURGE", is_paper=False)
        bot.get_current_prices = lambda assets: {"BTC": 1_050_000_000.0}
        res_surge = await bot.check_and_expire_limit_orders()
        assert res_surge[0]["status"] == "EXPIRED_PRICE_SURGED"
        assert math.isclose(_idr(), 200_000.0, abs_tol=1.0)

        # Case 2: TTL fallback MARKET BUY snaps qty and records actual api_res fill
        bot.portfolio.withdraw_cash(100_000.0, record_event=False)
        bot.portfolio.save_open_order("btc_idr", "BUY", "LIMIT", 990_000_000.0, 0.0001, 100_000.0, past, "ORD_MKT", is_paper=False)
        bot.get_current_prices = lambda assets: {"BTC": 1_000_000_000.0}
        res_mkt = await bot.check_and_expire_limit_orders()
        assert res_mkt[0]["status"] == "EXPIRED_MARKET_FILLED"
        assert client.place_buy_order.call_args.kwargs["amount_asset"] == IndodaxClient.snap_qty(100_000.0 / 1_000_000_000.0, 0.0001)
        with bot.db.get_connection() as conn:
            tx = conn.execute("SELECT price, amount, fee FROM transactions ORDER BY id DESC LIMIT 1").fetchone()
            assert tuple(tx) == (1_000_000_000.0, 0.0001, 211.1)

        # Case 3: EXPIRED_FAILED in LIVE mode must refund reserved cash unconditionally
        bot.portfolio.withdraw_cash(100_000.0, record_event=False)
        cash_before = _idr()
        client.place_buy_order = AsyncMock(side_effect=RuntimeError("Indodax down"))
        bot.portfolio.save_open_order("btc_idr", "BUY", "LIMIT", 990_000_000.0, 0.0001, 100_000.0, past, "ORD_FAIL", is_paper=False)
        res_fail = await bot.check_and_expire_limit_orders()
        assert res_fail[0]["status"] == "EXPIRED_FAILED"
        assert math.isclose(_idr(), cash_before + 100_000.0, abs_tol=1.0)

    asyncio.run(_run())
