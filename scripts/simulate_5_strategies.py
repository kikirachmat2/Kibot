"""
Multi-Regime 5-Strategy + Zura Sandbox + KPI Simulation Script for KiBot V3.
Zero network calls, temp SQLite DB, strict assertions.
"""

import asyncio
import json
import tempfile
from pathlib import Path

from core.kpi_tracker import KPITracker
from core.market_knowledge import MarketKnowledgeBase
from core.portfolio import PortfolioTracker
from core.satellite_swing import SatelliteSwingManager
from core.strategy_router import StrategyRouter
from storage.database import Database


async def run_simulation() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(str(Path(tmp) / "sim_kibot.db"))
        portfolio = PortfolioTracker(db)
        portfolio.deposit_cash(1_000_000.0)
        kb = MarketKnowledgeBase(db)
        router = StrategyRouter(db, kb)
        kpi = KPITracker(db, portfolio, kb, router)
        sat = SatelliteSwingManager(db, portfolio, None, paper_mode=True, market_kb=kb, strategy_router=router)
        sat.add_dry_powder(300_000.0)

        # 1. Zero Split-Brain Check (2026-12-01 live scenario: F&G=12, BTC=-0.12%, breadth=69.4%)
        reg = router.classify_regime(fng_score=12, btc_24h_pct=-0.12, breadth_up_pct=69.4)
        assert reg == "NEUTRAL", f"Expected NEUTRAL, got {reg}"
        assert router.classify_regime(fng_score=15, btc_24h_pct=-8.5, breadth_up_pct=20.0) == "EXTREME_FEAR"
        assert router.classify_regime(fng_score=30, btc_24h_pct=-4.5, breadth_up_pct=25.0) == "BEARISH"
        assert router.classify_regime(fng_score=64, btc_24h_pct=3.2, breadth_up_pct=72.0) == "BULLISH_MOMENTUM"

        # 2. Zura Sandbox #6+ Safety Gate + Shadow Graduation
        bad = router.validate_and_register_proposal({
            "strategy_id": "ZURA_EXP_UNSAFE", "tp_pct": 0.01, "be_pct": 0.007,
            "min_vol_idr": 1e8, "max_spread_pct": 0.5, "max_capital_pct": 0.2,
            "order_type": "MARKET", "entry_discount_pct": 0.005, "buy_ttl_hours": 6,
            "be_days": 14, "allowed_tiers": ["TIER3_WATCHLIST"],
        })
        assert not bad["accepted"] and bad["status"] == "REJECTED_SAFETY"

        good = router.validate_and_register_proposal({
            "strategy_id": "ZURA_EXP_WINNER", "tp_pct": 0.042, "be_pct": 0.007,
            "min_vol_idr": 2e9, "max_spread_pct": 0.30, "max_capital_pct": 0.05,
            "order_type": "LIMIT", "entry_discount_pct": 0.004, "buy_ttl_hours": 6,
            "be_days": 14, "allowed_tiers": ["TIER1_BLUECHIP"], "target_regime": "ANY",
        })
        assert good["accepted"] and good["status"] == "SHADOW_TRIAL"

        # 3. KPI Grading A -> D
        db.set_state("indodax_universe_stats", json.dumps({"coins_scanned_count": 434, "qualified_coins_count": 24, "btc_24h_pct": 0.5, "breadth_up_pct": 55.0}))
        snap_a = kpi.compute_and_save(last_poll_ts=1e12, consecutive_poll_failures=0, uptime_sec=100.0)
        assert snap_a["kpi_grade"] == "A"
        snap_d = kpi.compute_and_save(last_poll_ts=1.0, consecutive_poll_failures=5, uptime_sec=999.0)
        assert snap_d["kpi_grade"] == "D"

        print("KIBOT_SIMULATION_PASSED: 4 regimes, zero split-brain, sandbox gate, KPI A/D verified.")


if __name__ == "__main__":
    asyncio.run(run_simulation())
