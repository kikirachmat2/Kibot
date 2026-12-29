"""Wave 4 KiBot quant & zero-error financial safety tests."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import core.auto_quant_lab as aql
from core.allocator import allocate
from core.market_knowledge import MarketKnowledgeBase
from core.risk_shield import compute_mfe_trailing_stop
from core.strategy_router import StrategyRouter
from intelligence.zura_gatekeeper import read_ceo_directives
from main import KiBotV3Orchestrator
from storage.database import Database


def test_price_cache_fetches_missing_paxg(tmp_path):
    orch = KiBotV3Orchestrator(db_path=str(tmp_path / "k.db"), paper_mode=True)
    orch._price_cache = {"BTC": 1_500_000_000.0, "ETH": 50_000_000.0}
    orch._price_cache_ts = time.time()

    class _Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps({"ticker": {"last": "48000000"}}).encode()

    with patch("urllib.request.urlopen", return_value=_Resp()) as mock_url:
        prices = orch.get_current_prices(["BTC", "ETH", "PAXG"])
    assert prices["PAXG"] == 48_000_000.0
    assert mock_url.call_count == 1
    assert "paxgidr" in mock_url.call_args[0][0].full_url


def test_auto_quant_loader_and_allocator_modes(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "aq.db"))
    aq_file = tmp_path / "champ.json"
    aq_file.write_text(json.dumps({"ts": time.time(), "champion": "C_TrendEMA_PAXG", "live_target": "PAXG_IDR"}), encoding="utf-8")
    monkeypatch.setattr(aql, "OUT_JSON", aq_file)
    assert aql.load_auto_quant_champion(db)["live_target"] == "PAXG_IDR"

    aq_file.write_text(json.dumps({"ts": 1000, "champion": "C_TrendEMA_PAXG", "live_target": "IDR_CASH"}), encoding="utf-8")
    assert aql.load_auto_quant_champion(db, max_age_sec=3600) == {}

    assert allocate(50_000.0, quant_target="IDR_CASH") == {}
    assert allocate(50_000.0, quant_target="PAXG_IDR") == {"PAXG": 50_000.0}
    assert allocate(50_000.0, quant_target="BTC_IDR")["BTC"] > 0


def test_revived_multi_regime_routing_and_paxg_exempt(tmp_path):
    db = Database(str(tmp_path / "sr.db"))
    kb = MarketKnowledgeBase(db)
    router = StrategyRouter(db, kb)
    assert "CAPITULATION_SNIPER" in router.select_active_rotation(15, -6.0, breadth_up_pct=35.0)["satellite_rotation"]
    assert "DIP_MEAN_REVERSION" in router.select_active_rotation(35, -3.0, breadth_up_pct=25.0)["satellite_rotation"]
    assert "RANGE_GRID_HARVESTER" in router.select_active_rotation(50, 0.5, breadth_up_pct=45.0)["satellite_rotation"]

    coin_paxg = {
        "pair": "PAXG_IDR", "base_asset": "PAXG", "last_price_idr": 48_000_000.0,
        "best_bid_idr": 47_950_000.0, "best_ask_idr": 48_000_000.0,
        "vol_24h_idr": 900_000_000.0, "spread_pct": 0.15, "range_24h_pct": 3.0,
        "change_24h_pct": 2.5, "change_7d_pct": 4.0, "range_position": 0.7,
        "pullback_from_high_pct": 1.0, "liquidity_tier": "TIER1_BLUECHIP",
        "price_precision": 1000.0, "quantity_increment": 1e-6,
    }
    res = router._score_coin_for_strategy(
        "RS_MOMENTUM_LEADER", coin_paxg, fng_score=30, btc_24h_pct=-2.0,
        open_pairs=set(), open_rung1_prices={},
        gate_data={"allow_altcoins": False, "drawdown_shield_mode": "NORMAL_STABLE"},
    )
    assert res is not None and res["pair"] == "PAXG_IDR"


def test_ceo_directives_clamp_and_defensive_rotation_guards(tmp_path):
    dp = tmp_path / "dir.json"
    dp.write_text(json.dumps({
        "ts": time.time(),
        "departments": {"kael": {"risk_multiplier": 5.0, "regime_bias": "DEFENSIVE", "max_auto_quant_mode": "SHADOW", "ttl_hours": 12}},
    }), encoding="utf-8")
    d = read_ceo_directives(override_path=str(dp))
    assert d["risk_multiplier"] == 0.50 and d["max_auto_quant_mode"] == "SHADOW"

    dp.write_text(json.dumps({"ts": time.time(), "departments": {"kael": {"freeze": True}}}), encoding="utf-8")
    assert read_ceo_directives(override_path=str(dp))["risk_multiplier"] == 0.0

    # Test panic-sell lock & 7d cooldown on _evaluate_defensive_core_rotation
    s = SimpleNamespace(AUTO_QUANT_EXEC_MODE="ROTATE_DEFENSIVE", AUTO_QUANT_ROTATION_COOLDOWN_DAYS=7, AUTO_QUANT_MAX_ROTATION_PCT=0.50, AUTO_QUANT_MIN_ROTATION_IDR=30_000.0)
    orch = KiBotV3Orchestrator(db_path=str(tmp_path / "rot.db"), paper_mode=True, settings_override=s)
    orch.db.set_state("auto_quant_champion", json.dumps({"ts": time.time(), "champion": "C_TrendEMA_PAXG", "live_target": "PAXG_IDR"}))
    with patch("main.check_kibot_gate", return_value={"allowed": True}), \
         patch("intelligence.zura_gatekeeper.read_ceo_directives", return_value={"active": False, "max_auto_quant_mode": None}), \
         patch.object(orch, "fetch_fear_and_greed_score", return_value=20):
        out = asyncio.run(orch._evaluate_defensive_core_rotation())
    assert out["executed"] is False and "PANIC_SELL_BLOCKED" in out["reason"]

    orch.db.set_state("last_core_rotation_ts", str(time.time()))
    with patch("main.check_kibot_gate", return_value={"allowed": True}), \
         patch("intelligence.zura_gatekeeper.read_ceo_directives", return_value={"active": False, "max_auto_quant_mode": None}), \
         patch.object(orch, "fetch_fear_and_greed_score", return_value=50):
        out2 = asyncio.run(orch._evaluate_defensive_core_rotation())
    assert out2["executed"] is False and out2["reason"] == "COOLDOWN_ACTIVE"


def test_mfe_floor_covers_maker_taker_fees():
    stop = compute_mfe_trailing_stop(100_000_000.0, 102_500_000.0, atr_pct=1.2)
    assert stop is not None and stop >= 101_032_200.0
