from core.kpi_tracker import KPITracker
from core.market_knowledge import MarketKnowledgeBase
from core.portfolio import PortfolioTracker
from core.strategy_router import StrategyRouter
from storage.database import Database


def test_kpi_tracker_grading_and_breaches(tmp_path):
    db = Database(str(tmp_path / "kpi.db"))
    portfolio = PortfolioTracker(db)
    portfolio.deposit_cash(1_000_000.0)
    kb = MarketKnowledgeBase(db)
    router = StrategyRouter(db, kb)
    kpi = KPITracker(db, portfolio, kb, router)

    # Healthy Grade A (with scanner coverage >= 200 simulated)
    db.set_state("indodax_universe_stats", '{"coins_scanned_count": 434, "qualified_coins_count": 18, "btc_24h_pct": 0.5, "breadth_up_pct": 55.0}')
    snap_a = kpi.compute_and_save(last_poll_ts=1e12, consecutive_poll_failures=0, uptime_sec=100.0, save_history=True)
    assert snap_a["kpi_grade"] == "A"
    assert snap_a["kpi_breaches"] == []

    # Poller offline -> Grade D + POLLER_OFFLINE_OR_STALE
    snap_d = kpi.compute_and_save(last_poll_ts=1.0, consecutive_poll_failures=5, uptime_sec=999.0)
    assert snap_d["kpi_grade"] == "D"
    assert "POLLER_OFFLINE_OR_STALE" in snap_d["kpi_breaches"]
