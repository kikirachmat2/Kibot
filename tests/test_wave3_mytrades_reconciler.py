"""Wave 3 tests for KiBot myTrades startup reconciler and bus quant_champion telemetry."""
import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

from ingestion.indodax_client import IndodaxClient
from main import KiBotV3Orchestrator


def test_get_my_trades_calls_v2_and_normalizes_wrappers():
    async def _run():
        cli = IndodaxClient(api_key="k", api_secret="s")
        cli._request_v2 = AsyncMock(return_value={"return": [{"tradeId": "1", "orderId": "O1"}]})
        rows = await cli.get_my_trades("BTC_IDR", limit=25)
        assert rows == [{"tradeId": "1", "orderId": "O1"}]
        cli._request_v2.assert_awaited_once_with(
            "GET",
            "/api/v2/myTrades",
            {"symbol": "btcidr", "limit": 25},
            error_prefix="Indodax get_my_trades error",
        )
        cli._request_v2 = AsyncMock(return_value=[{"tradeId": "2"}])
        assert await cli.get_my_trades("eth_idr", limit=5) == [{"tradeId": "2"}]
        cli._request_v2 = AsyncMock(return_value={"trades": [{"tradeId": "3"}]})
        assert await cli.get_my_trades("eth_idr", limit=5) == [{"tradeId": "3"}]

    asyncio.run(_run())


def test_startup_reconciler_backfills_once_and_closes_open_order(tmp_path):
    async def _run():
        now_ms = int(time.time() * 1000)
        cli = MagicMock()
        cli.api_key = "k"
        cli.api_secret = "s"
        cli.get_my_trades = AsyncMock(side_effect=[
            [{
                "tradeId": "T100",
                "orderId": "ORD_LIVE_1",
                "side": "BUY",
                "price": 1_000_000_000.0,
                "qty": 0.0001,
                "commission": 110.0,
                "commissionAsset": "IDR",
                "isMaker": True,
                "time": now_ms,
            }],
            [],
        ])
        bot = KiBotV3Orchestrator(db_path=str(tmp_path / "rec.db"), paper_mode=False, indodax_client=cli)
        bot.portfolio.save_open_order("btc_idr", "BUY", "LIMIT", 1_000_000_000.0, 0.0001, 100_000.0, "2099-01-01T00:00:00+00:00", "ORD_LIVE_1", is_paper=False)

        r1 = await bot.reconcile_startup_exchange_trades()
        assert r1["backfilled"] == 1 and r1["orders_closed"] == 1
        assert bot.portfolio.get_open_orders(status="OPEN") == []

        # Repeat run MUST be 100% idempotent
        cli.get_my_trades = AsyncMock(side_effect=[
            [{
                "tradeId": "T100",
                "orderId": "ORD_LIVE_1",
                "side": "BUY",
                "price": 1_000_000_000.0,
                "qty": 0.0001,
                "commission": 110.0,
                "commissionAsset": "IDR",
                "isMaker": True,
                "time": now_ms,
            }],
            [],
        ])
        r2 = await bot.reconcile_startup_exchange_trades()
        assert r2["backfilled"] == 0 and r2["orders_closed"] == 0
        with bot.db.get_connection() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
            assert cnt == 1

    asyncio.run(_run())


def test_bus_writer_includes_quant_champion_code():
    src = open("main.py", encoding="utf-8").read()
    assert 'payload["quant_champion"] = quant_champ' in src
    assert "auto_quant_champion.json" in src
