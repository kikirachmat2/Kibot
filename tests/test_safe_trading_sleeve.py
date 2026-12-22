import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from config.settings import Settings
from core.satellite_swing import SatelliteSwingManager
from storage.database import Database


def _make_mgr(tmp_path, paper_mode=True):
    db = Database(str(tmp_path / "kibot_test.db"))
    cfg = Settings(
        PAPER_MODE=paper_mode,
        SATELLITE_ALLOC_PCT=0.16,
        SATELLITE_MIN_SLEEVE_PCT=0.10,
        SATELLITE_MAX_EXPOSURE_PCT=0.20,
        SATELLITE_MIN_TRADE_IDR=15000.0,
        SATELLITE_HARD_SL_PCT=0.032,
        SATELLITE_DAILY_LOSS_LIMIT_PCT=0.02,
        SATELLITE_MAX_CONSECUTIVE_LOSSES=2,
        SATELLITE_LOSS_COOLDOWN_HOURS=12,
    )
    client = MagicMock()
    client.get_order_status = AsyncMock(return_value={"status": "OPEN"})
    client.cancel_order = AsyncMock(return_value={"status": "CANCELLED"})
    client.place_sell_order = AsyncMock(return_value={"orderId": "SL-1"})
    client.get_pair_rules = AsyncMock(return_value={"btcidr": {"price_precision": 1000.0, "quantity_increment": 1e-8}})
    reporter = MagicMock()
    reporter.bot_token = None
    reporter.send_message = AsyncMock()
    mgr = SatelliteSwingManager(db=db, portfolio_or_client=None, indodax_client=client, reporter=reporter, settings_override=cfg, paper_mode=paper_mode)
    return mgr, db, client


def test_20pct_exposure_cap_and_15k_floor(tmp_path):
    mgr, db, _ = _make_mgr(tmp_path)
    mgr.add_dry_powder(30000.0)
    slots, budget = mgr.compute_slot_budget(180000.0)
    assert slots >= 1 and 15000.0 <= budget <= 36000.0

    # Simulate 36,000 IDR already open (20% of 180,000)
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO satellite_positions (pair, asset, status, is_paper, entry_price, qty, notional_idr, buy_fee_idr, total_cost_idr, tp_price, be_price, is_shadow) VALUES ('BTC_IDR', 'BTC', 'TP_PENDING', 1, 800000000, 0.000045, 36000.0, 40.0, 36040.0, 836000000, 805600000, 0)"
        )
        conn.commit()
    slots2, budget2 = mgr.compute_slot_budget(180000.0)
    assert (slots2, budget2) == (0, 0.0)


def test_hard_sl_and_2loss_cooldown(tmp_path):
    mgr, db, _ = _make_mgr(tmp_path, paper_mode=True)
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO satellite_positions (pair, asset, status, is_paper, entry_price, qty, notional_idr, buy_fee_idr, total_cost_idr, tp_price, be_price, is_shadow) VALUES ('BTC_IDR', 'BTC', 'TP_PENDING', 1, 100000000, 0.0002, 20000.0, 22.0, 20022.0, 104500000, 100700000, 0)"
        )
        conn.commit()

    summaries = {"tickers": {"btc_idr": {"last": "96500000", "buy": "96400000", "sell": "96600000"}}}
    pair_rules = {"btcidr": {"price_precision": 1000.0}}
    res = asyncio.run(mgr.reconcile_positions(summaries=summaries, pair_rules=pair_rules))
    assert res["closed_positions"] == 1
    with db.get_connection() as conn:
        st = conn.execute("SELECT status FROM satellite_positions WHERE id = 1").fetchone()[0]
    assert st == "CLOSED_SL"
    assert int(mgr._get_float_state("sat_consecutive_losses", 0)) == 1

    # 2nd consecutive loss triggers 12h cooldown
    mgr._set_float_state("sat_consecutive_losses", 1)
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO satellite_positions (pair, asset, status, is_paper, entry_price, qty, notional_idr, buy_fee_idr, total_cost_idr, tp_price, be_price, is_shadow) VALUES ('ETH_IDR', 'ETH', 'TP_PENDING', 1, 50000000, 0.0004, 20000.0, 22.0, 20022.0, 52250000, 50350000, 0)"
        )
        conn.commit()
    summaries2 = {"tickers": {"eth_idr": {"last": "48000000", "buy": "47900000", "sell": "48100000"}}}
    pair_rules2 = {"ethidr": {"price_precision": 1000.0}}
    asyncio.run(mgr.reconcile_positions(summaries=summaries2, pair_rules=pair_rules2))
    cb = mgr.check_risk_circuit_breakers(180000.0)
    assert cb["allowed"] is False and cb["reason"] == "CONSECUTIVE_LOSS_COOLDOWN"


def test_controlled_maker_carveout_respects_crash_guard(tmp_path):
    mgr, _, client = _make_mgr(tmp_path, paper_mode=False)
    # Crash guard: btc_24h_pct <= -4.0 blocks carve-out
    res = asyncio.run(mgr.ensure_trading_sleeve_funded(180000.0, 1000.0, 0.00018, 840000000.0, btc_24h_pct=-5.0))
    assert res["status"] == "CARVEOUT_GUARD_SKIP"
    assert client.place_sell_order.call_count == 0
