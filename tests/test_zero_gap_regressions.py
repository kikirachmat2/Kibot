import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from core.allocator import get_target_weights
from core.market_knowledge import MarketKnowledgeBase
from core.portfolio import PortfolioTracker
from core.satellite_swing import SatelliteSwingManager
from core.strategy_router import StrategyRouter
from core.walk_forward import validate_custom_proposal_wfo
from intelligence.zura_gatekeeper import read_zura_gate
from storage.database import Database


def test_read_zura_gate_and_allocator_cro_overrides(tmp_path, monkeypatch):
    gate = tmp_path / "kibot_gate.json"
    gate.write_text(
        json.dumps(
            {
                "allow_altcoins": False,
                "drawdown_shield_mode": "NORMAL_STABLE",
                "indodax_intel": {"target_allocation": {"BTC": 0.60, "ETH": 0.40}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KIBOT_GATE_PATH", str(gate))
    assert read_zura_gate().get("allow_altcoins") is False
    assert get_target_weights() == (1.0, 0.0)

    gate.write_text(
        json.dumps(
            {
                "allow_altcoins": True,
                "drawdown_shield_mode": "CAUTIOUS_SHIELD",
                "indodax_intel": {"target_allocation": {"BTC": 0.60, "ETH": 0.40}},
            }
        ),
        encoding="utf-8",
    )
    assert get_target_weights() == (0.85, 0.15)

    empty_gate = tmp_path / "empty_gate.json"
    empty_gate.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("KIBOT_GATE_PATH", str(empty_gate))
    monkeypatch.delenv("TARGET_BTC_PCT", raising=False)
    monkeypatch.setenv("TARGET_ETH_PCT", "30")
    assert get_target_weights() == (0.70, 0.30)


def test_kpi_tracker_reads_real_free_idr_from_positions_amount(tmp_path):
    from core.kpi_tracker import KPITracker
    db = Database(str(tmp_path / "kpi_free.db"))
    portfolio = PortfolioTracker(db)
    portfolio.deposit_cash(12345.0)
    kpi = KPITracker(db, portfolio, MarketKnowledgeBase(db), StrategyRouter(db, MarketKnowledgeBase(db)))
    snap = kpi.compute_and_save()
    assert snap["free_idr"] == 12345.0


def test_strategy_router_allow_altcoins_blacklist_and_boost(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "router.db"))
    kb = MarketKnowledgeBase(db)
    router = StrategyRouter(db, kb)

    with db.get_connection() as conn:
        for pair, sym, vol in (
            ("btc_idr", "BTC", 200_000_000_000.0),
            ("sol_idr", "SOL", 50_000_000_000.0),
        ):
            conn.execute(
                """
                INSERT INTO indodax_coin_knowledge (
                    pair, ticker_id, compact_id, base_asset, last_price_idr, best_bid_idr, best_ask_idr,
                    vol_24h_idr, spread_pct, range_24h_pct, change_24h_pct, change_7d_pct,
                    range_position, pullback_from_high_pct, liquidity_tier, price_precision,
                    quantity_increment, trade_min_base_currency, is_maintenance, is_stablecoin, historical_win_rate
                ) VALUES (?, ?, ?, ?, 1000000.0, 999000.0, 1001000.0, ?, 0.2, 10.0, -4.0, -5.0, 0.2, 4.0, 'TIER1_BLUECHIP', 1000.0, 1e-8, 10000.0, 0, 0, 0.6)
                """,
                (pair, pair, pair.replace("_", ""), sym, vol),
            )
        conn.commit()

    gate = tmp_path / "kibot_gate.json"
    gate.write_text(
        json.dumps(
            {
                "allow_altcoins": False,
                "coin_blacklist": ["SOL"],
                "coin_watchlist_boost": ["BTC"],
                "drawdown_shield_mode": "NORMAL_STABLE",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KIBOT_GATE_PATH", str(gate))

    with db.get_connection() as conn:
        coins = [dict(r) for r in conn.execute("SELECT * FROM indodax_coin_knowledge").fetchall()]
    btc_coin = next(c for c in coins if c["base_asset"] == "BTC")
    sol_coin = next(c for c in coins if c["base_asset"] == "SOL")

    assert router._score_coin_for_strategy("DIP_MEAN_REVERSION", btc_coin, 25, -4.0, set(), {}) is not None
    assert router._score_coin_for_strategy("DIP_MEAN_REVERSION", sol_coin, 25, -4.0, set(), {}) is None


def test_walk_forward_rejects_zero_trade_strategy():
    flat_candles = [{"ts": i * 3600, "open": 1e9, "high": 1e9, "low": 1e9, "close": 1e9, "volume": 100.0} for i in range(200)]
    res = validate_custom_proposal_wfo(flat_candles, {"strategy_id": "DEAD", "tp_pct": 0.05})
    assert res["oos_passed"] is False
    assert res["status"] == "REJECTED_OVERFIT"


def test_satellite_is_paper_zero_and_mfe_trailing_and_critical_defense(tmp_path, monkeypatch):
    async def _run():
        db = Database(str(tmp_path / "sat.db"))
        portfolio = PortfolioTracker(db)
        kb = MarketKnowledgeBase(db)
        router = StrategyRouter(db, kb)

        mock_client = MagicMock()
        mock_client.get_order_status = AsyncMock(return_value={"status": "OPEN"})
        mock_client.get_summaries = AsyncMock(return_value={"tickers": {"btc_idr": {"last": "970000000", "buy": "969000000", "sell": "971000000"}}})
        mock_client.get_pair_rules = AsyncMock(return_value={"btcidr": {"price_precision": 1000.0}})
        mock_client.place_sell_order = AsyncMock(return_value={"orderId": "SELL-1"})
        mock_client.cancel_order = AsyncMock(return_value=True)

        mgr = SatelliteSwingManager(db, portfolio, mock_client, paper_mode=False, market_kb=kb, strategy_router=router)
        mgr.add_dry_powder(200_000.0)

        # 1. is_paper=0 MUST stay live (calls client.get_order_status, NOT paper ticker fill)
        with db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO satellite_positions (
                    pair, asset, status, is_paper, buy_order_id, entry_price, qty, notional_idr,
                    buy_fee_idr, total_cost_idr, tp_price, be_price, strategy_name, is_shadow
                ) VALUES ('BTC_IDR', 'BTC', 'BUY_PENDING', 0, 'LIVE-BUY-1', 980000000.0, 0.0001, 98000.0, 211.0, 98211.0, 1020000000.0, 987000000.0, 'DIP_MEAN_REVERSION', 0)
                """
            )
            conn.commit()
        await mgr.reconcile_positions(
            summaries={"tickers": {"btc_idr": {"last": "970000000", "buy": "969000000", "sell": "971000000"}}},
            pair_rules={"btcidr": {"price_precision": 1000.0}},
        )
        mock_client.get_order_status.assert_awaited_once_with("BTC_IDR", "LIVE-BUY-1")

        # 2. MFE trailing stop closes shadow TP_PENDING as CLOSED_MFE after +3% peak and pullback
        with db.get_connection() as conn:
            conn.execute("DELETE FROM satellite_positions")
            conn.execute(
                """
                INSERT INTO satellite_positions (
                    pair, asset, status, is_paper, buy_order_id, tp_order_id, entry_price, qty, notional_idr,
                    buy_fee_idr, total_cost_idr, tp_price, be_price, highest_price, strategy_name, is_shadow
                ) VALUES ('BTC_IDR', 'BTC', 'TP_PENDING', 1, 'SH-1', 'PAPER-TP-1', 100000000.0, 0.001, 100000.0, 216.0, 100216.0, 106000000.0, 101000000.0, 103500000.0, 'DIP_MEAN_REVERSION', 1)
                """
            )
            conn.commit()
        rec_mfe = await mgr.reconcile_positions(
            summaries={"tickers": {"btc_idr": {"last": "101500000", "buy": "101400000", "sell": "101600000"}}},
            pair_rules={"btcidr": {"price_precision": 1000.0}},
        )
        assert rec_mfe["closed_positions"] == 1
        with db.get_connection() as conn:
            st = conn.execute("SELECT status FROM satellite_positions WHERE buy_order_id = 'SH-1'").fetchone()[0]
        assert st == "CLOSED_MFE"

        # 3. CRITICAL_DEFENSE blocks run_cycle live entry cleanly (no AttributeError on self.strategy_router)
        gate = tmp_path / "kibot_gate.json"
        gate.write_text(json.dumps({"drawdown_shield_mode": "CRITICAL_DEFENSE", "risk_size_multiplier": 0.0}), encoding="utf-8")
        monkeypatch.setenv("KIBOT_GATE_PATH", str(gate))
        res = await mgr.run_cycle(total_equity_idr=100_000.0, fng_score=15)
        assert res["entries_placed"] == 0

    asyncio.run(_run())
