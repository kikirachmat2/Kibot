"""Adversarial chaos & P0 regression tests for KiBot V3 financial safety hardening."""
import asyncio
import json
import math
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.allocator import _normalize_weights, allocate
from core.market_knowledge import STABLECOIN_ASSETS, MarketKnowledgeBase
from core.satellite_swing import SatelliteSwingManager
from core.strategy_router import StrategyRouter
from ingestion.indodax_client import IndodaxClient
from intelligence import zura_gatekeeper as zg
from storage.database import Database


def test_is_system_paused_fails_closed_when_gate_missing_or_corrupt(tmp_path, monkeypatch):
    # Remove any monkeypatch from conftest by calling real logic via _legacy_is_system_paused
    missing = str(tmp_path / "does_not_exist.json")
    monkeypatch.setenv("KIBOT_GATE_PATH", missing)
    monkeypatch.setenv("ZURA_DB_PATH", str(tmp_path / "no.db"))
    monkeypatch.setenv("ZURA_ADAPTIVE_CONFIG_PATH", str(tmp_path / "no.json"))
    monkeypatch.setattr(zg, "_candidate_gate_paths", lambda: [missing])
    monkeypatch.setattr(zg, "_candidate_zura_db_paths", lambda: [str(tmp_path / "no.db")])
    monkeypatch.setattr(zg, "_candidate_config_paths", lambda: [str(tmp_path / "no.json")])
    assert zg._legacy_is_system_paused() is True

    corrupt = tmp_path / "corrupt_gate.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(zg, "_candidate_gate_paths", lambda: [str(corrupt)])
    assert zg._legacy_is_system_paused() is True


def test_is_system_paused_blocks_macro_breaker_and_paused_until(tmp_path, monkeypatch):
    gate = tmp_path / "kibot_gate.json"
    gate.write_text(json.dumps({"system_paused": False, "macro_circuit_breaker": True}), encoding="utf-8")
    monkeypatch.setattr(zg, "_candidate_gate_paths", lambda: [str(gate)])
    monkeypatch.setattr(zg, "_candidate_zura_db_paths", lambda: [str(tmp_path / "no.db")])
    monkeypatch.setattr(zg, "_candidate_config_paths", lambda: [str(tmp_path / "no.json")])
    assert zg._legacy_is_system_paused() is True

    gate.write_text(json.dumps({"system_paused": False, "trading_paused_until": time.time() + 600}), encoding="utf-8")
    assert zg._legacy_is_system_paused() is True

    gate.write_text(json.dumps({"system_paused": False, "macro_circuit_breaker": False, "trading_paused_until": 0}), encoding="utf-8")
    assert zg._legacy_is_system_paused() is False


def test_strategy_router_reads_bus_gate_via_zura_gatekeeper(tmp_path, monkeypatch):
    bus_gate = tmp_path / "bus_kibot_gate.json"
    bus_gate.write_text(json.dumps({"drawdown_shield_mode": "CRITICAL_DEFENSE", "allow_altcoins": False}), encoding="utf-8")
    monkeypatch.setenv("KIBOT_GATE_PATH", str(bus_gate))
    db = Database(str(tmp_path / "sr.db"))
    router = StrategyRouter(db, MagicMock())
    data = router._read_gate_safe()
    assert data.get("drawdown_shield_mode") == "CRITICAL_DEFENSE"
    assert data.get("allow_altcoins") is False


def test_paxg_not_blocked_as_stablecoin_and_output_path_isolated(tmp_path):
    assert "PAXG" not in STABLECOIN_ASSETS
    assert "USDT" in STABLECOIN_ASSETS

    async def _run():
        db = Database(str(tmp_path / "mk.db"))
        kb = MarketKnowledgeBase(db)
        client = MagicMock()
        client.get_pair_rules = AsyncMock(return_value={
            "paxg_idr": {
                "ticker_id": "paxg_idr", "compact_id": "paxgidr", "pair_upper": "PAXG_IDR",
                "base_currency": "idr", "traded_currency_unit": "PAXG",
                "price_precision": 1000.0, "quantity_increment": 1e-8,
                "trade_min_base_currency": 10000.0, "is_maintenance": False, "is_market_suspended": False,
            }
        })
        client.get_summaries = AsyncMock(return_value={
            "tickers": {
                "paxg_idr": {
                    "last": "48000000", "buy": "47980000", "sell": "48020000",
                    "high": "49000000", "low": "47500000", "vol_idr": "5000000000",
                }
            },
            "prices_24h": {"paxgidr": "47900000"},
            "prices_7d": {"paxgidr": "46000000"},
        })
        out_file = tmp_path / "isolated_mk.json"
        stats = await kb.refresh_full_universe(client, output_path=out_file)
        assert stats["tier_counts"]["TIER1_BLUECHIP"] == 1
        assert out_file.exists()

    asyncio.run(_run())


def test_allocator_rejects_nan_and_inf():
    assert _normalize_weights(float("nan"), 0.5) == (0.70, 0.30)
    assert _normalize_weights(float("inf"), 0.5) == (0.70, 0.30)
    assert allocate(float("nan")) == {"BTC": 0.0, "ETH": 0.0}
    assert allocate(float("inf")) == {"BTC": 0.0, "ETH": 0.0}
    assert allocate(-1000.0) == {"BTC": 0.0, "ETH": 0.0}
    out = allocate(100000.0)
    assert math.isfinite(out["BTC"]) and math.isfinite(out["ETH"])


def test_hard_sl_calls_portfolio_record_trade(tmp_path):
    async def _run():
        db = Database(str(tmp_path / "sl.db"))
        portfolio = MagicMock()
        client = MagicMock()
        client.get_order_status = AsyncMock(return_value={"status": "OPEN"})
        client.cancel_order = AsyncMock(return_value={"status": "CANCELED"})
        client.place_sell_order = AsyncMock(return_value={"orderId": "SL123"})
        client.get_summaries = AsyncMock(return_value={
            "tickers": {"btc_idr": {"last": "900000000", "buy": "899000000", "sell": "901000000"}}
        })
        client.get_pair_rules = AsyncMock(return_value={"BTC_IDR": {"price_precision": 1000.0, "quantity_increment": 1e-8}})
        settings = MagicMock()
        settings.SATELLITE_HARD_SL_PCT = 0.032
        settings.SATELLITE_MAX_CONSECUTIVE_LOSSES = 2
        settings.SATELLITE_LOSS_COOLDOWN_HOURS = 12

        eng = SatelliteSwingManager(db, portfolio, client, None, settings, paper_mode=False)
        with db.get_connection() as conn:
            conn.execute(
                """INSERT INTO satellite_positions (
                    pair, asset, status, is_paper, qty, entry_price, notional_idr, buy_fee_idr, total_cost_idr,
                    tp_price, be_price, tp_order_id, strategy_name, is_shadow
                ) VALUES ('BTC_IDR', 'BTC', 'TP_PENDING', 0, 0.0001, 1000000000.0, 100000.0, 200.0, 100200.0, 1050000000.0, 1005000000.0, 'TP1', 'MOMENTUM_PULLBACK', 0)"""
            )
            conn.commit()
        res = await eng.reconcile_positions()
        assert res["closed_positions"] == 1
        portfolio.record_trade.assert_called_once()
        kwargs = portfolio.record_trade.call_args.kwargs
        assert kwargs["side"] == "SELL" and kwargs["order_type"] == "MARKET" and kwargs["is_paper"] is False

    asyncio.run(_run())


def test_indodax_client_retries_1021_with_fresh_recv_window():
    class FakeResp:
        def __init__(self, status, text):
            self.status = status
            self._text = text

        async def text(self):
            return self._text

        async def json(self):
            return json.loads(self._text)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    calls = []

    class FakeSession:
        closed = False

        def _dispatch(self, method, url, **kwargs):
            calls.append((method, url))
            if len(calls) == 1:
                return FakeResp(400, '{"code":-1021,"msg":"Invalid timestamp."}')
            return FakeResp(200, '{"balances":[{"asset":"idr","free":"5000","locked":"1000"}]}')

        def get(self, url, **kwargs):
            return self._dispatch("GET", url, **kwargs)

    async def _run():
        client = IndodaxClient(api_key="k", api_secret="s", session=FakeSession())
        bal = await client.get_detailed_balance()
        assert len(calls) == 2
        assert "recvWindow=15000" in calls[0][1] and "recvWindow=15000" in calls[1][1]
        assert bal["idr"]["free"] == 5000.0 and bal["idr"]["locked"] == 1000.0

    asyncio.run(_run())
