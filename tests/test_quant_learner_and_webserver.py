"""Unit tests for KiBot Quant Learner, Trading Skills, IDR_CASH Unblock, and Hardened Web Server."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

from aiohttp.test_utils import TestClient, TestServer

from core.market_knowledge import MarketKnowledgeBase
from core.quant_learner import KiBotQuantLearner, compute_crypto_regime_composite
from core.risk_shield import (
    compute_atr_stop_loss,
    compute_chandelier_trailing_stop,
    evaluate_loss_streak_and_weekly_limits,
    expected_shortfall,
    historical_var,
)
from core.satellite_swing import SatelliteSwingManager
from core.strategy_router import StrategyRouter
from main import KiBotV3Orchestrator
from storage.database import Database


def test_crypto_regime_composite_and_redistribution():
    bull = compute_crypto_regime_composite(
        btc_daily_closes=[100.0 + i for i in range(210)],
        universe_coins=[{"last_price_idr": 1000, "change_24h_pct": 3.0, "change_7d_pct": 8.0} for _ in range(5)],
        eth_btc_24h_pct=2.0,
        funding_rate_pct=0.01,
        fng_score=75,
        btc_atr_pct=1.2,
    )
    assert bull["zone"] == "RISK_ON" and bull["score"] >= 80.0

    bear = compute_crypto_regime_composite(
        btc_daily_closes=[300.0 - i for i in range(210)],
        universe_coins=[{"last_price_idr": 1000, "change_24h_pct": -5.0, "change_7d_pct": -12.0} for _ in range(5)],
        eth_btc_24h_pct=-3.0,
        funding_rate_pct=None,
        fng_score=10,
        btc_atr_pct=4.5,
    )
    assert bear["zone"] == "RISK_OFF" and bear["score"] < 40.0
    assert bear["effective_weights"]["funding_regime"] == 0.0
    assert abs(sum(bear["effective_weights"].values()) - 1.0) < 1e-3


def test_risk_management_and_exit_strategies_helpers():
    sl = compute_atr_stop_loss(100_000_000.0, atr_pct=1.5, multiplier=2.0)
    assert sl == 97_000_000.0
    ch = compute_chandelier_trailing_stop(100_000_000.0, 105_000_000.0, atr_pct=1.5, multiplier=2.0)
    assert ch is not None and ch > 101_032_200.0

    rets = [-4.0, -2.5, -1.0, 0.5, 1.2, 2.0, 3.0, 1.5, -0.5, 0.8]
    assert historical_var(rets, 0.95) >= 2.5
    assert expected_shortfall(rets, 0.95) >= 2.5

    g3 = evaluate_loss_streak_and_weekly_limits(3, -1.0)
    assert g3["allowed"] is True and g3["size_mult"] == 0.5
    g7 = evaluate_loss_streak_and_weekly_limits(7, -1.0)
    assert g7["allowed"] is False and g7["size_mult"] == 0.0
    gw = evaluate_loss_streak_and_weekly_limits(0, -10.5)
    assert gw["allowed"] is False


def test_satellite_allows_idr_cash_with_defensive_mult(tmp_path):
    db = Database(str(tmp_path / "sr.db"))
    db.set_state("auto_quant_champion", json.dumps({"ts": 9999999999.0, "champion": "C_TrendEMA_PAXG", "live_target": "IDR_CASH"}))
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
            ) VALUES ('ETH_IDR', 'eth_idr', 'ethidr', 'ETH', 1000, 1e-8, 50000000, 49950000, 50000000, 52000000, 49000000, 8000000000, 0.10, 6.1, 2.5, 5.0, 0.55, 2.5, 'TIER1_BLUECHIP', 0, 0)
            """
        )
        conn.commit()
    cand = router._score_coin_for_strategy(
        "RS_MOMENTUM_LEADER",
        dict(db.get_connection().execute("SELECT * FROM indodax_coin_knowledge WHERE pair='ETH_IDR'").fetchone()),
        fng_score=40,
        btc_24h_pct=-1.0,
        open_pairs=set(),
        open_rung1_prices={},
        gate_data={"allow_altcoins": True, "drawdown_shield_mode": "NORMAL_STABLE"},
    )
    assert cand is not None
    assert cand["core_defensive_mult"] == 0.75


def test_shadow_sl_and_time_stop_prevent_fake_100_wr(tmp_path):
    async def _run():
        db = Database(str(tmp_path / "sh.db"))
        kb = MarketKnowledgeBase(db)
        router = StrategyRouter(db, kb)
        mock_client = MagicMock()
        mock_client.get_summaries = AsyncMock(return_value={"tickers": {"btc_idr": {"last": "900000000", "buy": "899000000", "sell": "901000000"}}})
        mock_client.get_pair_rules = AsyncMock(return_value={"btcidr": {"price_precision": 1000.0}})
        mgr = SatelliteSwingManager(db, MagicMock(), mock_client, paper_mode=True, market_kb=kb, strategy_router=router)
        old_iso = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO strategy_sandbox (strategy_id, spec_json, status) VALUES ('ZURA_LOSER', '{}', 'SHADOW_TRIAL')"
            )
            conn.execute(
                """
                INSERT INTO satellite_positions (
                    pair, asset, status, is_paper, buy_order_id, entry_price, qty,
                    notional_idr, buy_fee_idr, total_cost_idr, tp_price, be_price,
                    strategy_name, is_shadow, filled_at
                ) VALUES ('BTC_IDR', 'BTC', 'TP_PENDING', 1, 'SH-1', 1000000000, 0.0001, 100000, 111, 100111, 1045000000, 1007000000, 'ZURA_LOSER', 1, ?)
                """,
                (old_iso,),
            )
            conn.commit()
        res = await mgr.reconcile_positions()
        assert res["closed_positions"] == 1
        with db.get_connection() as conn:
            pos = conn.execute("SELECT status, net_profit_idr FROM satellite_positions WHERE buy_order_id='SH-1'").fetchone()
            sb = conn.execute("SELECT shadow_trades, shadow_wins, shadow_net_profit_idr FROM strategy_sandbox WHERE strategy_id='ZURA_LOSER'").fetchone()
        assert pos["status"] == "CLOSED_SL"
        assert pos["net_profit_idr"] < 0
        assert sb["shadow_trades"] == 1 and sb["shadow_wins"] == 0

    asyncio.run(_run())


def test_quant_learner_auto_demotes_live_underperformer(tmp_path):
    db = Database(str(tmp_path / "ql.db"))
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO strategy_sandbox (strategy_id, spec_json, status, live_trades, live_wins, live_net_profit_idr) VALUES ('ZURA_BAD_LIVE', '{}', 'LIVE_ELIGIBLE', 3, 1, -4500.0)"
        )
        conn.commit()
    learner = KiBotQuantLearner(db)
    rep = learner.evaluate_and_learn(fng_score=50, persist_disk=False)
    assert "ZURA_BAD_LIVE" in rep["demoted_live_strategies"]
    with db.get_connection() as conn:
        st = conn.execute("SELECT status FROM strategy_sandbox WHERE strategy_id='ZURA_BAD_LIVE'").fetchone()[0]
    assert st == "LIVE_DEMOTED"


def test_hardened_health_webserver(tmp_path, monkeypatch):
    async def _run():
        orch = KiBotV3Orchestrator(db_path=str(tmp_path / "web.db"), paper_mode=True, health_port=8789)
        assert orch.health_host == "127.0.0.1"
        monkeypatch.setenv("HEALTH_AUTH_TOKEN", "secret-tok")
        app = orch._build_health_app()
        async with TestClient(TestServer(app)) as client:
            r_unauth = await client.get("/health")
            assert r_unauth.status == 401
            assert r_unauth.headers["X-Frame-Options"] == "DENY"
            assert r_unauth.headers["X-Content-Type-Options"] == "nosniff"

            r_ok = await client.get("/ready", headers={"X-Health-Token": "secret-tok"})
            assert r_ok.status == 200
            body = await r_ok.json()
            assert body["ready"] is True

    asyncio.run(_run())
