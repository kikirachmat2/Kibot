"""
Module: config.settings
Author: KiBot V3 Team
Date: 2026-10-01

References:
[1] SlowMist (2025). "Security Audit Guidelines: Deterministic Boundary Protection for Automated Agents."
[2] Binance Academy (2026). "API Security Best Practices: Principle of Least Privilege and Narrow Scoping."
"""

import os
from typing import Dict
from pydantic import BaseModel, Field

# Load .env file automatically if present
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


class Settings(BaseModel):
    # Operating Mode
    PAPER_MODE: bool = Field(default=True, description="Run in paper trading simulation mode")
    
    # Storage
    DB_PATH: str = Field(
        default_factory=lambda: os.getenv("KIBOT_DB_PATH") or os.getenv("DB_PATH") or "data/kibot_v3.db",
        description="Path to SQLite database",
    )
    
    # Core Strategy Allocation Targets (70% BTC / 30% ETH)
    TARGET_ALLOCATION: Dict[str, float] = Field(
        default={
            "BTC": 0.70,
            "ETH": 0.30,
        },
        description="Target portfolio allocation percentages (70% BTC / 30% ETH)"
    )
    
    # Polling & Cycle Intervals (in seconds)
    EVENT_POLLING_INTERVAL: int = Field(
        default=180,
        description="Polling interval in seconds for balance delta inspection"
    )
    
    # Guardrails (Loaded from environment variables if set)
    MAX_SINGLE_TRADE_IDR: float = Field(
        default_factory=lambda: float(os.getenv("MAX_SINGLE_TRADE_IDR", "1000000.0")),
        description="Maximum IDR amount per single trade execution"
    )
    MAX_MONTHLY_TOPUP_IDR: float = Field(
        default_factory=lambda: float(os.getenv("MAX_MONTHLY_TOPUP_IDR", "5000000.0")),
        description="Maximum cumulative IDR topup permitted per calendar month"
    )
    MIN_TOPUP_IDR: float = Field(
        default_factory=lambda: float(os.getenv("MIN_TOPUP_IDR", "25000.0")),
        description="Minimum IDR topup amount"
    )

    # Backup Satellite Micro-Swing Harvester (15% sleeve, Maker-Maker fee-positive)
    SATELLITE_ENABLED: bool = Field(
        default_factory=lambda: os.getenv("SATELLITE_ENABLED", "true").lower() == "true"
    )
    SATELLITE_ALLOC_PCT: float = Field(
        default_factory=lambda: min(0.50, max(0.10, float(os.getenv("SATELLITE_ALLOC_PCT", "0.15"))))
    )
    SATELLITE_MIN_TRADE_IDR: float = Field(
        default_factory=lambda: float(os.getenv("SATELLITE_MIN_TRADE_IDR", "15000.0"))
    )
    SATELLITE_MAX_TRADE_IDR: float = Field(
        default_factory=lambda: float(os.getenv("SATELLITE_MAX_TRADE_IDR", "500000.0"))
    )
    SATELLITE_MIN_SLEEVE_PCT: float = Field(default=0.10)
    SATELLITE_MAX_EXPOSURE_PCT: float = Field(
        default_factory=lambda: min(0.50, max(0.10, float(os.getenv("SATELLITE_MAX_EXPOSURE_PCT", "0.20"))))
    )
    SATELLITE_HARD_SL_PCT: float = Field(default=0.032)
    SATELLITE_DAILY_LOSS_LIMIT_PCT: float = Field(default=0.02)
    SATELLITE_MAX_CONSECUTIVE_LOSSES: int = Field(default=2)
    SATELLITE_LOSS_COOLDOWN_HOURS: int = Field(default=12)
    SATELLITE_AUTO_CARVE_OUT: bool = Field(
        default_factory=lambda: os.getenv("SATELLITE_AUTO_CARVE_OUT", "true").lower() == "true"
    )
    SATELLITE_TP_PCT: float = Field(default=0.045)
    SATELLITE_BE_PCT: float = Field(default=0.007)
    SATELLITE_DIP_MIN_PCT: float = Field(default=0.025)
    SATELLITE_DIP_MAX_PCT: float = Field(default=0.065)
    SATELLITE_MAX_RANGE_POS: float = Field(default=0.30)
    SATELLITE_BE_DAYS: int = Field(default=14)
    SATELLITE_BUY_TTL_HOURS: int = Field(default=6)
    SATELLITE_CORE_PROFIT_SPLIT: float = Field(default=0.50)
    SATELLITE_MIN_VOL_BILLIONS: float = Field(default=2.0)
    SATELLITE_MAX_SPREAD_PCT: float = Field(default=0.35)
    SATELLITE_ALLOWED_PAIRS: tuple = ("ETH_IDR", "SOL_IDR", "XRP_IDR", "BTC_IDR")

    # Profit-take reserve & full-Indodax scanner / sandbox settings
    PROFIT_TAKE_RESERVE_RELEASE_FNG: int = Field(default=45)
    PROFIT_TAKE_RESERVE_RELEASE_DROP_PCT: float = Field(default=-8.0)
    SCANNER_REFRESH_SEC: int = Field(default=60)
    SATELLITE_FAST_EXIT_SEC: int = Field(default=30)
    SATELLITE_LIVE_CYCLE_SEC: int = Field(default=60)
    SANDBOX_MAX_CAPITAL_PCT: float = Field(default=0.05)
    SANDBOX_MIN_GROSS_TP_PCT: float = Field(default=0.035)
    SANDBOX_MIN_VOL_IDR: float = Field(default=2_000_000_000.0)
    SANDBOX_MAX_SPREAD_PCT: float = Field(default=0.30)
    SANDBOX_SHADOW_MIN_TRADES: int = Field(default=3)
    AUTO_QUANT_EXEC_MODE: str = Field(
        default_factory=lambda: os.getenv("AUTO_QUANT_EXEC_MODE", "INFLOW_ONLY").upper()
    )
    AUTO_QUANT_ROTATION_COOLDOWN_DAYS: int = Field(default=7)
    AUTO_QUANT_MAX_ROTATION_PCT: float = Field(default=0.50)
    AUTO_QUANT_MIN_ROTATION_IDR: float = Field(default=30000.0)
    SATELLITE_STRATEGY_CONFIG: dict = Field(default_factory=lambda: {
        "RS_MOMENTUM_LEADER": {"tp_pct": 0.075, "be_pct": 0.012, "be_days": 10, "buy_ttl_hours": 6},
        "EARLY_BREAKOUT_IGNITION": {"tp_pct": 0.18, "be_pct": 0.011, "be_days": 5, "buy_ttl_hours": 2, "is_runner": True},
        "DIP_MEAN_REVERSION": {"tp_pct": 0.045, "be_pct": 0.007, "be_days": 14, "buy_ttl_hours": 6},
        "MOMENTUM_PULLBACK": {"tp_pct": 0.055, "be_pct": 0.007, "be_days": 14, "buy_ttl_hours": 6},
        "RANGE_GRID_HARVESTER": {"tp_pct": 0.038, "be_pct": 0.007, "be_days": 14, "buy_ttl_hours": 6},
        "CAPITULATION_SNIPER": {"tp_pct": 0.065, "be_pct": 0.007, "be_days": 14, "buy_ttl_hours": 6},
    })


settings = Settings()
