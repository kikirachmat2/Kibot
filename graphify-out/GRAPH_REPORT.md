# Graph Report - KiBotV3-server2  (2026-12-26)

## Corpus Check
- Corpus is ~47,703 words - fits in a single context window. You may not need a graph.

## Summary
- 548 nodes · 1500 edges · 19 communities (14 shown, 5 thin omitted)
- Extraction: 86% EXTRACTED · 14% INFERRED · 0% AMBIGUOUS · INFERRED: 205 edges (avg confidence: 0.86)
- Token cost: 0 input · 0 output

## Community Hubs (Navigation)
- Community 0
- Community 1
- Community 2
- Community 3
- Community 4
- Community 5
- Community 6
- Community 7
- Community 9
- Community 10
- Community 11
- Community 12
- Community 15
- Community 16
- Community 18

## God Nodes (most connected - your core abstractions)
1. `Database` - 58 edges
2. `IndodaxClient` - 49 edges
3. `KiBotV3Orchestrator` - 43 edges
4. `PortfolioTracker` - 42 edges
5. `SatelliteSwingManager` - 37 edges
6. `StrategyRouter` - 31 edges
7. `MarketKnowledgeBase` - 30 edges
8. `EventDetector` - 17 edges
9. `WatchdogManager` - 16 edges
10. `compute_indicators()` - 15 edges

## Surprising Connections (you probably didn't know these)
- `KiBotV3Orchestrator` --uses--> `EventDetector`  [INFERRED]
  main.py → core/event_detector.py
- `KiBotV3Orchestrator` --uses--> `KPITracker`  [INFERRED]
  main.py → core/kpi_tracker.py
- `KiBotV3Orchestrator` --uses--> `MarketKnowledgeBase`  [INFERRED]
  main.py → core/market_knowledge.py
- `PortfolioTracker` --uses--> `Database`  [INFERRED]
  core/portfolio.py → storage/database.py
- `KiBotV3Orchestrator` --uses--> `PortfolioTracker`  [INFERRED]
  main.py → core/portfolio.py

## Import Cycles
- None detected.

## Communities (19 total, 5 thin omitted)

### Community 0 - "Community 0"
Cohesion: 0.07
Nodes (23): allocate(), get_regime_weights(), get_target_weights(), _normalize_weights(), KPITracker, MarketKnowledgeBase, PortfolioTracker, compute_net_roi_pct() (+15 more)

### Community 1 - "Community 1"
Cohesion: 0.08
Nodes (33): get_altcoin_wave_sleeve_config(), backtest_strategy(), _entry_signal(), run_portfolio_backtest_suite(), atr_wilder(), bollinger_bands(), compute_indicators(), compute_pairwise_correlation() (+25 more)

### Community 2 - "Community 2"
Cohesion: 0.07
Nodes (16): FeeSchedule, _candidate_advisory_scripts(), _candidate_config_paths(), _candidate_gate_paths(), _candidate_zura_db_paths(), check_kibot_gate(), consult_zura_for_trade(), _first_existing() (+8 more)

### Community 3 - "Community 3"
Cohesion: 0.08
Nodes (20): IndodaxClient, test_get_balance_errors_and_missing_creds(), _run(), test_get_balance_mock(), _run(), test_get_ticker_mock(), _run(), test_place_buy_order() (+12 more)

### Community 4 - "Community 4"
Cohesion: 0.09
Nodes (19): Settings, AccountEvent, EventDetector, Database, test_event_detector_format_alert(), test_event_detector_manual_crypto_sale(), test_event_detector_no_event_on_bot_trade(), test_event_detector_topup() (+11 more)

### Community 5 - "Community 5"
Cohesion: 0.16
Nodes (3): SatelliteSwingManager, _run(), _run()

### Community 6 - "Community 6"
Cohesion: 0.10
Nodes (8): run_watchdog_loop(), WatchdogManager, _isolate_indodax_env(), isolate_zura_gate(), test_database_backup_and_purge(), test_watchdog_disk_usage(), test_watchdog_heartbeat(), test_watchdog_ping_sg1_and_alert()

### Community 7 - "Community 7"
Cohesion: 0.11
Nodes (11): KiBotV3Orchestrator, handle_health(), test_balance_snapshot_persistence_across_restarts(), test_execution_live_vs_paper_mode(), _run(), test_guardrails_task1(), _run(), test_health_status_endpoint_task4() (+3 more)

### Community 9 - "Community 9"
Cohesion: 0.14
Nodes (6): Position, test_portfolio_snapshot(), test_process_manual_asset_disposal(), test_record_buy_trade_cost_basis(), test_record_sell_trade(), test_calculate_floating_pnl()

### Community 10 - "Community 10"
Cohesion: 0.18
Nodes (10): BacktestMetrics, generate_unscheduled_topups(), load_data(), main(), run_simulation(), BacktestMetrics, generate_unscheduled_topups(), load_data() (+2 more)

### Community 11 - "Community 11"
Cohesion: 0.19
Nodes (5): SelfDiagnostics, test_self_diagnostics_clock_sync(), test_self_diagnostics_credentials(), test_self_diagnostics_disk_usage(), test_self_diagnostics_log_scan()

### Community 12 - "Community 12"
Cohesion: 0.21
Nodes (5): TelegramReporter, test_send_message_without_token(), test_telegram_reporter_daily_format(), test_telegram_reporter_monthly_format(), test_telegram_reporter_weekly_format()

### Community 15 - "Community 15"
Cohesion: 0.24
Nodes (3): get_pg_connection(), record_kibot_trade(), send_fleet_heartbeat()

### Community 16 - "Community 16"
Cohesion: 0.31
Nodes (3): _parse_idr_amount(), main(), scan_file()

## Knowledge Gaps
- **5 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `IndodaxClient` connect `Community 3` to `Community 0`, `Community 1`, `Community 2`, `Community 4`, `Community 5`, `Community 7`?**
  _High betweenness centrality (0.149) - this node is a cross-community bridge._
- **Are the 3 inferred relationships involving `Database` (e.g. with `EventDetector` and `PortfolioTracker`) actually correct?**
  _`Database` has 3 INFERRED edges - model-reasoned connections that need verification._
- **Should `Community 0` be split into smaller, more focused modules?**
  _Cohesion score 0.06886338393187708 - nodes in this community are weakly interconnected._
- **Why does `KiBotV3Orchestrator` connect `Community 7` to `Community 0`, `Community 2`, `Community 3`, `Community 4`, `Community 5`, `Community 8`, `Community 12`, `Community 13`, `Community 14`, `Community 17`?**
  _High betweenness centrality (0.137) - this node is a cross-community bridge._
- **Are the 5 inferred relationships involving `IndodaxClient` (e.g. with `SatelliteSwingManager` and `StrategyRouter`) actually correct?**
  _`IndodaxClient` has 5 INFERRED edges - model-reasoned connections that need verification._
- **Should `Community 1` be split into smaller, more focused modules?**
  _Cohesion score 0.07570621468926554 - nodes in this community are weakly interconnected._
- **Why does `Database` connect `Community 4` to `Community 0`, `Community 2`, `Community 5`, `Community 7`, `Community 9`, `Community 14`?**
  _High betweenness centrality (0.089) - this node is a cross-community bridge._