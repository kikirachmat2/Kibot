"""
Module: storage.models
Author: KiBot V3 Team
Date: 2026-10-01

References:
[1] Rishabh-27-Devloper/trade-ai (2025). "SQLite Schema Architecture for Algorithmic Portfolio Accounting."
[2] SQLite Consortium (2024). "Write-Ahead Logging (WAL) and Concurrency Guarantees in Financial State Stores."
"""

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,          -- 'manual_topup', 'manual_withdraw', 'system_event'
    asset TEXT NOT NULL,               -- 'IDR', 'BTC', etc.
    amount REAL NOT NULL,
    metadata_json TEXT,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT,
    pair TEXT NOT NULL,
    side TEXT NOT NULL,                -- 'BUY', 'SELL'
    order_type TEXT NOT NULL,          -- 'LIMIT'
    price REAL NOT NULL,
    amount REAL NOT NULL,
    fee REAL NOT NULL,
    fee_asset TEXT NOT NULL,
    is_paper INTEGER DEFAULT 1,        -- 1=Paper, 0=Live
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS positions (
    asset TEXT PRIMARY KEY,
    amount REAL NOT NULL DEFAULT 0.0,
    cost_basis_idr REAL NOT NULL DEFAULT 0.0,
    total_invested_idr REAL NOT NULL DEFAULT 0.0,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS portfolio_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    total_equity_idr REAL NOT NULL,
    cash_idr REAL NOT NULL,
    allocations_json TEXT NOT NULL,    -- JSON breakdown of asset percentages
    regime_phase TEXT,
    is_paper INTEGER DEFAULT 1,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS system_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS open_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT,
    pair TEXT NOT NULL,
    side TEXT NOT NULL,                -- 'BUY', 'SELL'
    order_type TEXT NOT NULL,          -- 'LIMIT', 'MARKET'
    price REAL NOT NULL,
    amount REAL NOT NULL,
    amount_idr REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN', -- 'OPEN', 'FILLED', 'EXPIRED_MARKET_FILLED', 'CANCELLED'
    is_paper INTEGER DEFAULT 1,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    expires_at DATETIME
);

CREATE TABLE IF NOT EXISTS satellite_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair TEXT NOT NULL,
    asset TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'BUY_PENDING',
    is_paper INTEGER NOT NULL DEFAULT 1,
    buy_order_id TEXT,
    tp_order_id TEXT,
    tp_tranche_b_active INTEGER NOT NULL DEFAULT 0,
    tp_tranche_b_qty REAL NOT NULL DEFAULT 0.0,
    tranche_b_peak_price REAL NOT NULL DEFAULT 0.0,
    entry_price REAL NOT NULL,
    qty REAL NOT NULL,
    notional_idr REAL NOT NULL,
    buy_fee_idr REAL NOT NULL DEFAULT 0.0,
    total_cost_idr REAL NOT NULL,
    tp_price REAL NOT NULL,
    be_price REAL NOT NULL,
    exit_price REAL,
    sell_fee_idr REAL DEFAULT 0.0,
    net_proceeds_idr REAL DEFAULT 0.0,
    net_profit_idr REAL DEFAULT 0.0,
    core_split_idr REAL DEFAULT 0.0,
    sat_split_idr REAL DEFAULT 0.0,
    buy_expires_at DATETIME,
    filled_at DATETIME,
    closed_at DATETIME,
    strategy_name TEXT NOT NULL DEFAULT 'DIP_MEAN_REVERSION',
    be_ratcheted INTEGER NOT NULL DEFAULT 0,
    is_shadow INTEGER NOT NULL DEFAULT 0,
    regime_at_entry TEXT,
    range_pos_at_entry REAL,
    be_days INTEGER NOT NULL DEFAULT 14,
    highest_price REAL NOT NULL DEFAULT 0.0,
    mfe_stop_price REAL NOT NULL DEFAULT 0.0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS indodax_coin_knowledge (
    pair TEXT PRIMARY KEY,
    ticker_id TEXT NOT NULL,
    compact_id TEXT NOT NULL,
    base_asset TEXT NOT NULL,
    price_precision REAL NOT NULL DEFAULT 1.0,
    quantity_increment REAL NOT NULL DEFAULT 1e-8,
    trade_min_base_currency REAL NOT NULL DEFAULT 10000.0,
    trade_min_traded_currency REAL NOT NULL DEFAULT 0.0,
    last_price_idr REAL NOT NULL DEFAULT 0.0,
    best_bid_idr REAL NOT NULL DEFAULT 0.0,
    best_ask_idr REAL NOT NULL DEFAULT 0.0,
    high_24h_idr REAL NOT NULL DEFAULT 0.0,
    low_24h_idr REAL NOT NULL DEFAULT 0.0,
    vol_24h_idr REAL NOT NULL DEFAULT 0.0,
    spread_pct REAL NOT NULL DEFAULT 999.0,
    range_24h_pct REAL NOT NULL DEFAULT 0.0,
    change_24h_pct REAL NOT NULL DEFAULT 0.0,
    change_7d_pct REAL NOT NULL DEFAULT 0.0,
    range_position REAL NOT NULL DEFAULT 0.5,
    pullback_from_high_pct REAL NOT NULL DEFAULT 0.0,
    liquidity_tier TEXT NOT NULL DEFAULT 'BLOCKED_ILLIQUID',
    is_stablecoin INTEGER NOT NULL DEFAULT 0,
    is_maintenance INTEGER NOT NULL DEFAULT 0,
    historical_wins INTEGER NOT NULL DEFAULT 0,
    historical_losses INTEGER NOT NULL DEFAULT 0,
    historical_win_rate REAL NOT NULL DEFAULT 0.5,
    avg_net_roi_pct REAL NOT NULL DEFAULT 0.0,
    consecutive_losses INTEGER NOT NULL DEFAULT 0,
    news_mentions INTEGER NOT NULL DEFAULT 0,
    news_sentiment_score REAL NOT NULL DEFAULT 0.0,
    eligibility_tags_json TEXT NOT NULL DEFAULT '[]',
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS strategy_sandbox (
    strategy_id TEXT PRIMARY KEY,
    spec_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'SHADOW_TRIAL',
    rejection_reason TEXT,
    shadow_trades INTEGER NOT NULL DEFAULT 0,
    shadow_wins INTEGER NOT NULL DEFAULT 0,
    shadow_net_profit_idr REAL NOT NULL DEFAULT 0.0,
    shadow_net_roi_pct REAL NOT NULL DEFAULT 0.0,
    live_trades INTEGER NOT NULL DEFAULT 0,
    live_wins INTEGER NOT NULL DEFAULT 0,
    live_net_profit_idr REAL NOT NULL DEFAULT 0.0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    promoted_at DATETIME,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS kpi_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kpi_grade TEXT NOT NULL,
    total_equity_idr REAL NOT NULL DEFAULT 0.0,
    realized_net_profit_idr REAL NOT NULL DEFAULT 0.0,
    win_rate_pct REAL NOT NULL DEFAULT 0.0,
    fee_to_gross_profit_ratio REAL NOT NULL DEFAULT 0.0,
    max_drawdown_pct REAL NOT NULL DEFAULT 0.0,
    active_strategy_name TEXT,
    coins_scanned_count INTEGER NOT NULL DEFAULT 0,
    breaches_json TEXT NOT NULL DEFAULT '[]',
    snapshot_json TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events(timestamp);
CREATE INDEX IF NOT EXISTS idx_transactions_timestamp ON transactions(timestamp);
CREATE INDEX IF NOT EXISTS idx_snapshots_timestamp ON portfolio_snapshots(timestamp);
CREATE INDEX IF NOT EXISTS idx_open_orders_status ON open_orders(status);
CREATE INDEX IF NOT EXISTS idx_sat_pos_status ON satellite_positions(status);
CREATE INDEX IF NOT EXISTS idx_sat_pos_pair ON satellite_positions(pair, status);
CREATE INDEX IF NOT EXISTS idx_coin_tier ON indodax_coin_knowledge(liquidity_tier, vol_24h_idr DESC);
"""
