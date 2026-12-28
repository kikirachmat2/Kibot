import asyncio
from unittest.mock import AsyncMock, MagicMock

from core.market_knowledge import MarketKnowledgeBase
from storage.database import Database


def test_full_universe_scan_tiering_and_cooldown(tmp_path):
    async def _run():
        db = Database(str(tmp_path / "mk.db"))
        kb = MarketKnowledgeBase(db)

        client = MagicMock()
        client.get_pair_rules = AsyncMock(
            return_value={
                "btc_idr": {"ticker_id": "btc_idr", "compact_id": "btcidr", "pair_upper": "BTC_IDR", "base_currency": "idr", "traded_currency_unit": "BTC", "price_precision": 1000.0, "quantity_increment": 1e-8, "trade_min_base_currency": 10000.0, "is_maintenance": False, "is_market_suspended": False},
                "sol_idr": {"ticker_id": "sol_idr", "compact_id": "solidr", "pair_upper": "SOL_IDR", "base_currency": "idr", "traded_currency_unit": "SOL", "price_precision": 100.0, "quantity_increment": 1e-8, "trade_min_base_currency": 10000.0, "is_maintenance": False, "is_market_suspended": False},
                "usdt_idr": {"ticker_id": "usdt_idr", "compact_id": "usdtidr", "pair_upper": "USDT_IDR", "base_currency": "idr", "traded_currency_unit": "USDT", "price_precision": 1.0, "quantity_increment": 1e-8, "trade_min_base_currency": 10000.0, "is_maintenance": False, "is_market_suspended": False},
                "maint_idr": {"ticker_id": "maint_idr", "compact_id": "maintidr", "pair_upper": "MAINT_IDR", "base_currency": "idr", "traded_currency_unit": "MAINT", "price_precision": 1.0, "quantity_increment": 1.0, "trade_min_base_currency": 10000.0, "is_maintenance": True, "is_market_suspended": False},
                "pump_idr": {"ticker_id": "pump_idr", "compact_id": "pumpidr", "pair_upper": "PUMP_IDR", "base_currency": "idr", "traded_currency_unit": "PUMP", "price_precision": 1.0, "quantity_increment": 1.0, "trade_min_base_currency": 10000.0, "is_maintenance": False, "is_market_suspended": False},
            }
        )
        client.get_summaries = AsyncMock(
            return_value={
                "tickers": {
                    "btc_idr": {"last": "1400000000", "buy": "1399500000", "sell": "1400500000", "high": "1450000000", "low": "1380000000", "vol_idr": "50000000000"},
                    "sol_idr": {"last": "2500000", "buy": "2495000", "sell": "2505000", "high": "2600000", "low": "2480000", "vol_idr": "900000000"},
                    "usdt_idr": {"last": "16000", "buy": "15999", "sell": "16001", "high": "16050", "low": "15950", "vol_idr": "30000000000"},
                    "maint_idr": {"last": "1000", "buy": "999", "sell": "1001", "high": "1010", "low": "990", "vol_idr": "5000000000"},
                    "pump_idr": {"last": "150", "buy": "149", "sell": "150", "high": "180", "low": "100", "vol_idr": "5000000000"},
                },
                "prices_24h": {"btcidr": "1410000000", "solidr": "2550000"},
                "prices_7d": {"btcidr": "1350000000"},
            }
        )

        stats = await kb.refresh_full_universe(client, output_path=tmp_path / "indodax_coin_knowledge.json")
        assert stats["coins_scanned_count"] == 5
        assert stats["tier_counts"]["TIER1_BLUECHIP"] == 1  # BTC
        assert stats["tier_counts"]["TIER2_LIQUID_MIDCAP"] == 1  # SOL
        assert stats["tier_counts"]["TIER3_WATCHLIST"] == 1  # PUMP (>35% range)
        assert stats["tier_counts"]["BLOCKED_ILLIQUID"] == 2  # USDT + MAINT

        # Record 3 consecutive losses on SOL_IDR -> should cool down
        for _ in range(3):
            kb.record_trade_outcome("SOL_IDR", -500.0, -1.0)
        with db.get_connection() as conn:
            row = conn.execute("SELECT consecutive_losses FROM indodax_coin_knowledge WHERE pair = 'SOL_IDR'").fetchone()
            assert row["consecutive_losses"] == 3

    asyncio.run(_run())
