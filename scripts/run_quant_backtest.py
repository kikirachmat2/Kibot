#!/usr/bin/env python3
"""Run 30-day real Indodax OHLCV quant backtest suite and save leaderboard."""

import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.backtester import run_portfolio_backtest_suite

if __name__ == "__main__":
    rep = run_portfolio_backtest_suite(days=30)
    out = BASE_DIR / "data" / "quant_backtest_latest.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    print(json.dumps({"pairs_tested": rep["pairs_tested"], "leaderboard": rep["leaderboard"]}, indent=2))
