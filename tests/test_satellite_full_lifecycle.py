import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

from core.market_knowledge import MarketKnowledgeBase
from core.portfolio import PortfolioTracker
from core.satellite_swing import SatelliteSwingManager
from core.strategy_router import StrategyRouter
from storage.database import Database


def test_satellite_full_lifecycle_buy_tp_50_50_split_and_sweep(tmp_path):
    async def _run():
        db = Database(str(tmp_path / "sat_life.db"))
        portfolio = PortfolioTracker(db)
        portfolio.deposit_cash(1_000_000.0)
        kb = MarketKnowledgeBase(db)
        router = StrategyRouter(db, kb)

        client = MagicMock()
        client.get_summaries = AsyncMock(
            return_value={
                "tickers": {
                    "eth_idr": {"last": "49800000", "buy": "49750000", "sell": "49850000", "high": "52000000", "low": "49500000", "vol_idr": "8000000000"}
                }
            }
        )
        client.get_pair_rules = AsyncMock(return_value={"ethidr": {"price_precision": 1000.0, "quantity_increment": 1e-8}})

        sat = SatelliteSwingManager(db, portfolio, client, paper_mode=True, market_kb=kb, strategy_router=router)
        sat.add_dry_powder(1_000_000.0)

        # Insert BUY_PENDING directly
        exp = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
        with db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO satellite_positions (
                    pair, asset, status, is_paper, buy_order_id,
                    entry_price, qty, notional_idr, buy_fee_idr, total_cost_idr,
                    tp_price, be_price, buy_expires_at, strategy_name, is_shadow
                ) VALUES ('ETH_IDR', 'ETH', 'BUY_PENDING', 1, 'PAPER-1', 50000000.0, 0.04, 2000000.0, 2222.0, 2002222.0, 52250000.0, 50350000.0, ?, 'DIP_MEAN_REVERSION', 0)
                """,
                (exp,),
            )
            conn.commit()

        # 1. Reconcile BUY fill -> transitions to TP_PENDING
        rec1 = await sat.reconcile_positions()
        assert rec1["reconciled_fills"] == 1
        assert rec1["trade_happened"] is True

        # 2. Price hits TP -> transitions to CLOSED_TP + 50/50 split
        client.get_summaries = AsyncMock(
            return_value={"tickers": {"eth_idr": {"last": "52300000", "buy": "52250000", "sell": "52350000"}}}
        )
        rec2 = await sat.reconcile_positions()
        assert rec2["closed_positions"] == 1
        assert sat.get_core_reinvest_pending_idr() > 0
        assert sat.get_dry_powder_idr() > 1_000_000.0

        # 3. Sweep Core profits
        swept_calls = []
        async def _core_cb(amt):
            swept_calls.append(amt)
            return {"success": True}

        swept = await sat.sweep_core_profits(_core_cb)
        assert swept > 0
        assert len(swept_calls) == 1
        assert sat.get_core_reinvest_pending_idr() == 0.0

    asyncio.run(_run())
