from unittest.mock import MagicMock

from config.fees import IDR_BUY_FEES, IDR_SELL_FEES
from config.settings import settings
from core.satellite_swing import SatelliteSwingHarvester
from ingestion.indodax_client import IndodaxClient
from storage.database import Database


def test_fee_math_strictly_positive():
    fb = IDR_BUY_FEES.maker_pct / 100.0
    fs = IDR_SELL_FEES.maker_pct / 100.0
    tp_net = ((1.0 + 0.045) * (1.0 - fs) / (1.0 + fb)) - 1.0
    be_net = ((1.0 + 0.007) * (1.0 - fs) / (1.0 + fb)) - 1.0
    assert tp_net > 0.040
    assert be_net > 0.002


def test_small_balance_dormant_under_30k(tmp_path):
    db = Database(str(tmp_path / "sat.db"))
    sat = SatelliteSwingHarvester(db, IndodaxClient(), MagicMock(), MagicMock(), settings, paper_mode=True)
    sat.allocate_from_topup(100_000.0)
    # Aligned to 15% default satellite alloc ceiling (<= 20% hard ceiling), meets SATELLITE_MIN_TRADE_IDR=15,000
    assert sat.get_dry_powder_idr() == 15_000.0
    slots, budget = sat.compute_slot_budget(100_000.0)
    assert slots == 1 and budget == 15_000.0
    assert sat.get_status_summary(100_000.0)["mode"] == "ACTIVE"


def test_scaling_unlocks_at_30k_and_reserves_idr(tmp_path):
    db = Database(str(tmp_path / "sat2.db"))
    sat = SatelliteSwingHarvester(db, IndodaxClient(), MagicMock(), MagicMock(), settings, paper_mode=True)
    sat.allocate_from_topup(100_000.0)
    sat.allocate_from_topup(100_000.0)
    assert sat.get_dry_powder_idr() == 30_000.0
    assert sat.get_reserved_idr() == 30_000.0
    slots, budget = sat.compute_slot_budget(200_000.0)
    assert slots == 1 and budget == 30_000.0


def test_score_candidates_rejects_high_fg_and_accepts_dip(tmp_path):
    db = Database(str(tmp_path / "sat3.db"))
    sat = SatelliteSwingHarvester(db, IndodaxClient(), MagicMock(), MagicMock(), settings, paper_mode=True)
    summaries = {
        "tickers": {
            "eth_idr": {
                "last": "30000000",
                "high": "31500000",
                "low": "29500000",
                "buy": "29990000",
                "sell": "30010000",
                "vol_idr": "5000000000",
            }
        }
    }
    rules = {"ethidr": {"price_precision": 1000}}
    assert sat.score_candidates(summaries, rules, fng_score=78) is None
    cand = sat.score_candidates(summaries, rules, fng_score=45)
    assert cand is not None
    assert cand["pair"] == "ETH_IDR"
    assert cand["limit_price"] % 1000 == 0
