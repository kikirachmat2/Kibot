from core.allocator import get_regime_weights
from core.market_knowledge import MarketKnowledgeBase
from core.strategy_router import StrategyRouter, compute_net_roi_pct
from storage.database import Database


def test_all_5_strategies_and_regime_weights(tmp_path):
    assert get_regime_weights("BULLISH_MOMENTUM") == (0.60, 0.40)
    assert get_regime_weights("NEUTRAL") == (0.70, 0.30)
    assert get_regime_weights("EXTREME_FEAR") == (0.85, 0.15)
    assert compute_net_roi_pct(0.045) > 4.0

    db = Database(str(tmp_path / "sr.db"))
    kb = MarketKnowledgeBase(db)
    router = StrategyRouter(db, kb)

    # Seed TIER1 & TIER2 coins
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO indodax_coin_knowledge (
                pair, ticker_id, compact_id, base_asset, price_precision, quantity_increment,
                last_price_idr, best_bid_idr, best_ask_idr, high_24h_idr, low_24h_idr,
                vol_24h_idr, spread_pct, range_24h_pct, change_24h_pct, change_7d_pct,
                range_position, pullback_from_high_pct, liquidity_tier, is_stablecoin, is_maintenance
            ) VALUES
            ('BTC_IDR', 'btc_idr', 'btcidr', 'BTC', 1000, 1e-8, 1000000000, 999000000, 1000000000, 1080000000, 990000000, 10000000000, 0.10, 9.0, -5.0, -4.0, 0.11, 7.4, 'TIER1_BLUECHIP', 0, 0),
            ('ETH_IDR', 'eth_idr', 'ethidr', 'ETH', 1000, 1e-8, 50000000, 49950000, 50000000, 52000000, 49000000, 8000000000, 0.10, 6.1, 2.5, 5.0, 0.55, 2.5, 'TIER1_BLUECHIP', 0, 0)
            """
        )
        conn.commit()

    # Extreme Fear -> RS_MOMENTUM_LEADER on ETH_IDR (+2.5% vs BTC -5.0% = +7.5% RS)
    c_fear = router.pick_best_entry(fng_score=18, btc_24h_pct=-5.0)
    assert c_fear is not None
    assert c_fear["strategy_name"] == "RS_MOMENTUM_LEADER"
    assert c_fear["pair"] == "ETH_IDR"
    assert c_fear["tp_price"] > c_fear["limit_price"] > 0
    assert "asset" in c_fear

    # Bullish Momentum -> MOMENTUM_PULLBACK on ETH_IDR
    c_bull = router.pick_best_entry(fng_score=62, btc_24h_pct=2.5, breadth_up_pct=65.0)
    assert c_bull is not None
    assert c_bull["strategy_name"] == "MOMENTUM_PULLBACK"
    assert c_bull["pair"] == "ETH_IDR"


def test_zura_sandbox_safety_gate_and_shadow_graduation(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "sb.db"))
    kb = MarketKnowledgeBase(db)
    router = StrategyRouter(db, kb)

    # Unsafe proposal (tp_pct < 3.5% and TIER3)
    bad = router.validate_and_register_proposal({
        "strategy_id": "ZURA_EXP_BAD",
        "tp_pct": 0.01,
        "be_pct": 0.007,
        "min_vol_idr": 100_000_000,
        "max_spread_pct": 0.50,
        "max_capital_pct": 0.20,
        "order_type": "MARKET",
        "entry_discount_pct": 0.005,
        "buy_ttl_hours": 6,
        "be_days": 14,
        "allowed_tiers": ["TIER3_WATCHLIST"],
    })
    assert bad["accepted"] is False
    assert bad["status"] == "REJECTED_SAFETY"

    # Safe proposal -> SHADOW_TRIAL -> 3 wins -> LIVE_ELIGIBLE
    good = router.validate_and_register_proposal({
        "strategy_id": "ZURA_EXP_GOOD",
        "tp_pct": 0.045,
        "be_pct": 0.007,
        "min_vol_idr": 2_000_000_000,
        "max_spread_pct": 0.25,
        "max_capital_pct": 0.05,
        "order_type": "LIMIT",
        "entry_discount_pct": 0.005,
        "buy_ttl_hours": 6,
        "be_days": 14,
        "allowed_tiers": ["TIER1_BLUECHIP"],
        "target_regime": "ANY",
    })
    assert good["accepted"] is True
    assert good["status"] == "SHADOW_TRIAL"

    with db.get_connection() as conn:
        conn.execute(
            "UPDATE strategy_sandbox SET shadow_trades = 3, shadow_wins = 3, shadow_net_profit_idr = 6000.0, shadow_net_roi_pct = 4.0 WHERE strategy_id = 'ZURA_EXP_GOOD'"
        )
        conn.commit()
    assert router.evaluate_shadow_graduation("ZURA_EXP_GOOD") == "AWAITING_ZURA_APPROVAL"
    import json
    gate_file = tmp_path / "kibot_gate.json"
    gate_file.write_text(json.dumps({"approved_live_strategies": ["ZURA_EXP_GOOD"]}), encoding="utf-8")
    monkeypatch.setenv("KIBOT_GATE_PATH", str(gate_file))
    assert router.evaluate_shadow_graduation("ZURA_EXP_GOOD") == "LIVE_ELIGIBLE"
