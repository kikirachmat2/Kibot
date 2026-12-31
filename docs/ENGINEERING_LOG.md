# Engineering Log — KiBot V3 (`kibot`)

Persistent technical memory for financial logic traces, invariant proofs, backtest/test verification, and system upgrade paths. Every code/config change touching capital or risk MUST be logged here.

## Entry Template
```markdown
## YYYY-MM-DD | `<short-sha>` | <Scope / Title>
- **Files**: `<path1>`, `<path2>`
- **Financial & Logic Trace**: `<signal -> gatekeeper -> sizing/risk -> order/fee/rounding -> DB/reconciler -> portfolio_live.json>`
- **Fix / Change**: `<concise diff summary>`
- **Verification**: `<py_compile + full pytest X/X + check_secrets + live service & portfolio_live.json age>`
- **Upgrade Next**: `<1-2 concrete next-level risk/alpha/observability upgrades>`
```

---

## 2026-12-28 | `baseline` | Zero-Error Financial Rules, Stop Gate & Engineering Log Bootstrap
- **Files**: `AGENTS.md`, `docs/ENGINEERING_LOG.md`
- **Financial & Logic Trace**: Codified mandatory pre-deploy and post-deploy verification invariants around `main.py`, `core/allocator.py`, `intelligence/zura_gatekeeper.py`, `scripts/check_secrets.py`, `kibot-v3-core.service`, and `/var/lib/lazarus-bus/kibot-out/portfolio_live.json` (<300s freshness).
- **Fix / Change**: Added `AGENTS.md` with Extra-Hard Financial Verification Protocol and initialized `docs/ENGINEERING_LOG.md` while preserving `.agents/rules/graphify.md`.
- **Verification**: `py_compile`, `pytest -q`, and `scripts/check_secrets.py` clean; pushed to `origin/main`.
- **Upgrade Next**:
  1. Add a single automated `scripts/verify_kibot_release.sh` chaining `py_compile` + `check_secrets.py` + `pytest -q` + chaos invariant smoke check so every deploy runs an identical deterministic gate.
  2. Add post-restart canary check asserting `portfolio_live.json` timestamp advances and total equity delta stays within sanity bounds after restart.

## 2026-12-28 | `rules-v2` | Mac-Clean, Zero-HITL Risk Rails & Mechanical Stop-Hook Pytest
- **Files**: `AGENTS.md`, `docs/ENGINEERING_LOG.md` (paired with upgraded global `pre_tool_guard.py` and `stop_verify_gate.py`)
- **Financial & Logic Trace**: Strengthened mechanical guardrails so local `main.py --live` is blocked on Mac, `.py` edits trigger `PYTHONPATH=. python3 -m pytest -q` in `Stop` hook, and autonomous capital decisions stay bounded by deterministic code invariants with zero human wait.
- **Fix / Change**: Added Autonomy, Self-Healing & Mac-Clean Execution section to `AGENTS.md` (explicitly noting cleanup of test-mutated `data/indodax_coin_knowledge.json`).
- **Verification**: `py_compile`, full `pytest -q` (65/65), `scripts/check_secrets.py`, hook tests clean; pushed to `origin/main` and synced to SG2.
- **Upgrade Next**:
  1. Make `tests/test_market_knowledge.py` use `tmp_path` instead of mutating tracked `data/indodax_coin_knowledge.json`.
  2. Add automated post-restart equity & `portfolio_live.json` monotonicity check with automatic revert on failure.

## 2026-12-28 | `slice1-p0` | Fail-Closed Gates, Locked-IDR Guard, Hard SL Ledger, PAXG Unlock, `-1021` Retry & Atomic Bus
- **Files**: `intelligence/zura_gatekeeper.py`, `core/strategy_router.py`, `core/market_knowledge.py`, `core/allocator.py`, `core/satellite_swing.py`, `ingestion/indodax_client.py`, `main.py`, `tests/test_market_knowledge.py`, `tests/test_chaos_p0_hardening.py`
- **Financial & Logic Trace**: Audited `gate -> router -> allocator -> IndodaxClient -> execute/SL/TP -> portfolio SQLite -> portfolio_live.json`. Fixed 8 P0 defects: `is_system_paused()` bypassed `_legacy_is_system_paused()` and failed open (`return False`); `StrategyRouter._read_gate_safe()` ignored Lazarus Bus; `main.py` passed `free+locked` IDR to `ensure_trading_sleeve_funded()` and skipped `check_kibot_gate()` on auto profit-take; Hard SL live SELL omitted `portfolio.record_trade(side="SELL")`; `PAXG` was blocked inside `STABLECOIN_ASSETS`; `IndodaxClient` lacked `recvWindow=15000` & `-1021` retry (11 live errors/48h); `allocator.py` accepted `NaN`/`inf`; `portfolio_live.json` used `0o640` without `fsync`; `test_market_knowledge.py` mutated tracked JSON.
- **Fix / Change**: Restored fail-closed pause/gate checks, unified bus reader, passed `detailed_bal.idr.free` to sleeve funding, added `record_trade` on Hard SL, unlocked `PAXG`, added `_request_v2()` with `recvWindow=15000` + safe retry (GET: `-1021`/429/5xx/net; POST/DELETE: `-1021`/429 ONLY to prevent duplicate orders), guarded `math.isfinite()`, wrote `portfolio_live.json` atomically with `fsync` + `0o644`, isolated `refresh_full_universe(output_path=...)`.
- **Verification**: `py_compile`, full `PYTHONPATH=. python3 -m pytest -q` (existing 65 + new chaos tests), `scripts/check_secrets.py` clean, tracked fixture untouched, pushed `origin/main` and rsynced/verified live on SG2 `kibot-v3-core.service`.
- **Upgrade Next**:
  1. Enforce `snap_qty(..., quantity_increment)` + `api_res` actual fill prices inside `main.py` live LIMIT/fallback MARKET flows and refund reserved live cash on `EXPIRED_PRICE_SURGED`.
  2. Schedule `core/auto_quant_lab.py` daily at `07:05 WIB` using `settings.DB_PATH` (fixing hardcoded `BASE_DIR/kibot_v3.db`) with slippage/spread included in `FEE_RT`.

## 2026-12-29 | Wave 2 | KiBot Order Precision, Fill Recording, Cash Refund & Quant Hygiene
- **Files**: `main.py`, `config/settings.py`, `core/auto_quant_lab.py`, `core/backtester.py`, `core/walk_forward.py`, `infra/systemd/kibot-v3-core.service`, `tests/test_wave2_precision_and_quant.py`
- **Root Cause & Logic Trace**:
  1. Order paths used raw `round(amt / px, 8)` ignoring Indodax `quantity_increment`; `execute_smart_limit_dca`, TTL fallback BUY, and partial profit-take live SELL discarded `api_res` actual fills.
  2. `EXPIRED_PRICE_SURGED` never refunded reserved IDR cash, and `EXPIRED_FAILED` gated cash refund behind `if self.paper_mode:`.
  3. `config/settings.py` drifted `SATELLITE_ALLOC_PCT=0.45` and `SATELLITE_MAX_EXPOSURE_PCT=0.50` vs documented `0.15`/`0.20` hard ceiling.
  4. `kpi_history` had 0 rows because `main.py:1752` never passed `save_history=True`; `main.py` lacked `line_buffering` + root `logging.basicConfig`.
  5. `auto_quant_lab.py` hardcoded `DB_PATH` and omitted slippage; `backtester.py` checked TP before SL intrabar; `walk_forward.py` cherry-picked best of `is_results[:3]` on OOS (selection leakage).
- **Fix/Change**: Enforced `IndodaxClient.snap_qty(..., quantity_increment)` and actual `api_res` fills across live order paths; refunded cash unconditionally on `EXPIRED_PRICE_SURGED`/`EXPIRED_FAILED`; aligned default risk caps to `0.15`/`0.20`; persisted `kpi_history` on boot + every 6h; added `line_buffering=True` + `logging.basicConfig`; wired `settings.DB_PATH` + `SLIPPAGE_RT=0.002`; checked SL/trail_stop before TP; evaluated only #1 IS champion on OOS.
- **Verification Proof**: `py_compile`, full `pytest`, `scripts/check_secrets.py`, SG2 deploy & live `kibot-v3-core.service` + `auto_quant_lab.py` check.
- **Next-Level Upgrade Proposal**: (1) Add exchange-side order fill reconciler checking Indodax `myTrades` on startup for any order placed during network blips; (2) Wire `auto_quant_champion.json` read-only telemetry into Zura's Lazarus Bus snapshot.

## 2026-12-29 | Wave 3 | Indodax `myTrades` Startup Reconciler & Bus `quant_champion` Telemetry
- **Files**: `ingestion/indodax_client.py`, `main.py`, `tests/test_wave3_mytrades_reconciler.py`
- **Root Cause & Logic Trace**:
  1. `IndodaxClient` lacked `GET /api/v2/myTrades`, so fills happening during restart/network blips were missing from `transactions` and could leave `OPEN` orders stale.
  2. `portfolio_live.json` did not surface `auto_quant_champion.json` to Zura on the Lazarus Bus.
- **Fix/Change**: Added `get_my_trades()` (normalizing list/`return`/`trades`/`data` wrappers), idempotent `reconcile_startup_exchange_trades()` called once on `run()` startup (deduped by `order_id`, transitions matched `OPEN -> FILLED`, 72h lookback, fail-safe try/except), and additive `quant_champion` field on `portfolio_live.json`.
- **Verification Proof**: `py_compile`, full `pytest`, `scripts/check_secrets.py`, SG2 pull + `kibot-v3-core.service` active + `portfolio_live.json` contains `quant_champion`.
- **Next-Level Upgrade Proposal**: Wire `auto_quant_champion.json` live target (`C_TrendEMA_PAXG` / `IDR_CASH`) behind a bounded dry-run-to-live feature flag so Core DCA can optionally rotate defensively into `PAXG_IDR` during sustained bear trends.

## 2026-12-29 | Wave 4 Slice 4 | Zero-Error Financial Upgrade: PAXG Cache, CLOSED_SL, Multi-Regime, Bounded Directives & AutoQuant
- **Files**: `core/auto_quant_lab.py`, `intelligence/zura_gatekeeper.py`, `config/settings.py`, `core/allocator.py`, `core/strategy_router.py`, `core/kpi_tracker.py`, `core/risk_shield.py`, `core/satellite_swing.py`, `main.py`, `scripts/run_quant_backtest.py`, `scripts/simulate_chaos_and_regimes.py`, `tests/test_wave4_kibot_quant_and_safety.py`
- **Root Cause & Logic Trace**:
  1. `main.py:get_current_prices` returned cached dict without checking if newly requested assets (`PAXG`) were missing.
  2. `strategy_router.py:87` & `kpi_tracker.py:63` omitted `'CLOSED_SL'` from closed trade queries (hiding stop-losses from win rate/demotion!).
  3. `strategy_router.py:155-160` locked satellite queue to `RS_MOMENTUM_LEADER` / `MOMENTUM_PULLBACK` (killing `DIP_MEAN_REVERSION`, `RANGE_GRID_HARVESTER`, `CAPITULATION_SNIPER`), and blocked `PAXG` when `allow_altcoins=False`.
  4. `risk_shield.py` floored MFE trailing stop at Maker-Maker (`0.4322%`) instead of Maker-Taker (`0.5322%`); `satellite_swing.py` didn't read `api_res` executed fills on live SL/MFE sells.
  5. `auto_quant_lab.py` wrote `auto_quant_champion.json` non-atomically, had no `07:05 WIB` scheduler hook, and wasn't wired into `allocator.py` or guarded Core rotation.
- **Fix/Change**: Fixed missing-asset price cache, added `git_sha` & `active_ceo_directive` & `paxg_qty` to `portfolio_live.json`, fixed `'CLOSED_SL'` visibility, exempted `PAXG` from altcoin block, revived 5 built-in strategies across 4 regimes (with bear `TIER1_BLUECHIP` guard + micro-equity Rung 2 skip), raised MFE floor to Maker-Taker + 0.50% (`1.0322%`), parsed actual `api_res` fills on live SL/MFE sells, added atomic `auto_quant_lab` writer + `load_auto_quant_champion()` (DB preferring root `kibot_v3.db`) + `07:05 WIB` schedule, added fail-open clamped `read_ceo_directives()`, upgraded Core partial profit-take to trailing-peak + Maker `LIMIT` (2h TTL), added `AUTO_QUANT_EXEC_MODE="INFLOW_ONLY"` default + guarded `ROTATE_DEFENSIVE` (7d cooldown, F&G<25 panic-sell block, max 50%, min Rp 30k, Maker LIMIT).
- **Verification Proof**: `py_compile`, full `pytest` **85/85 passed** (`8.00s`), `simulate_chaos_and_regimes.py` **10/10 PASS**, `simulate_5_strategies.py` PASS, `scripts/check_secrets.py` clean. 3.7y offline OOS benchmark (`1,358` daily bars BTC/ETH, `0.6322%` RT cost): Pure 70/30 B&H `ROI=+217.5% MaxDD=-51.78% Sharpe=0.96` vs Defensive EMA20/50 7d-CD `ROI=+212.51% MaxDD=-31.53% Sharpe=1.13` (kept `INFLOW_ONLY` default for Rp 195k micro-capital).
- **Next-Level Upgrade Proposal**: Flip `AUTO_QUANT_EXEC_MODE=ROTATE_DEFENSIVE` once equity exceeds Rp 500k–1M so EMA20/50 defensive rotation cuts MaxDD (-20.25 pp) with low whipsaw.

## 2026-12-30 | KiBot Trading-Skills Learner, Capital Unblock & Web-Server Hardening
- **Files**: `core/auto_quant_lab.py`, `core/risk_shield.py`, `core/quant_learner.py`, `core/strategy_router.py`, `core/satellite_swing.py`, `ingestion/indodax_client.py`, `main.py`, `tests/test_quant_learner_and_webserver.py`
- **Root Cause & Logic Trace**:
  1. `load_auto_quant_champion()` leaked live `data/auto_quant_champion.json` (`live_target: IDR_CASH`) into isolated temp-DB tests (causing 8 pytest failures) and `strategy_router.py` hard-blocked all 5 Satellite strategies during `IDR_CASH`.
  2. `satellite_swing.py` skipped Hard SL & Time-Stop on shadow positions (`is_shadow=1`), leaving 16 underwater shadow bags open and fabricating 100% WR.
  3. `main.py` bound `/health` to public `0.0.0.0:8789` without security headers/rate limiting and omitted learner/sandbox telemetry from `portfolio_live.json`.
- **Fix/Change**:
  - Isolated `load_auto_quant_champion()` from disk fallback on temp DBs + added `fcntl.flock` to `run_tournament()`.
  - Added `core/quant_learner.py` (`compute_crypto_regime_composite` 6-component score + Bayesian shrinkage learner + auto-demotion of underperforming `LIVE_ELIGIBLE` strategies).
  - Embedded `exit-strategies` (ATR-adaptive SL on live+shadow, Chandelier trailing stop, 7d shadow / 4d-10d live time-stops, liquidity & 3x maker-fee TP floor) and `risk-management` (VaR/CVaR, weekly loss limits, 3/5/7 loss-streak scaling).
  - Unblocked Satellite micro-swing during `IDR_CASH` with `0.75x` defensive multiplier and profit-aware Extreme Fear sleeve carve-out.
  - Hardened `main.py` `/health` + `/ready` (`127.0.0.1`, security headers, 30 req/60s rate limit, optional `HEALTH_AUTH_TOKEN`, cached `_git_sha`).
- **Verification Proof**: `py_compile` + `check_secrets.py` PASS; full SG2 `pytest`, `simulate_chaos_and_regimes.py`, `run_quant_backtest.py`, and 60s live verification run on deploy.
- **Next-Level Upgrade Proposal**:
  1. Add Indodax WebSocket ticker stream to cut REST polling latency.
  2. Add multi-pair correlation-weighted Kelly sizing once equity > Rp 1,000,000.

## 2026-12-30 | Synchronized 7-Gate All-Coin Momentum, Multi-Timeframe TA Confluence & Fast Runner Exit Engine
- **Files**: `core/ta_confluence.py`, `core/risk_shield.py`, `core/market_knowledge.py`, `core/strategy_router.py`, `core/satellite_swing.py`, `core/backtester.py`, `config/settings.py`, `main.py`, `tests/test_ta_confluence_and_runner.py`
- **Root Cause & Logic Trace**: 15m scanner cadence (`900s`), `TIER1_BLUECHIP` narrow filter, single-target `+4.5%` TP cap, and `180s` exit polling missed fast Indodax breakout runners (`+15%..+50%`) and lacked synchronized `15m + 1H` TA/candle/OBI/fee-hurdle confirmation.
- **Fix/Change**:
  - Added `core/ta_confluence.py`: `15m + 1H` EMA/RSI/MACD/ATR/VolZ + candle body/wick (anti-shooting-star & anti-falling-knife) + OBI/sell-wall + exact Indodax `0.5322%`+spread net R:R >= 1.35 hurdle + 15m EMA(9) 2-bar & volume-decay exit signals.
  - Added `EARLY_BREAKOUT_IGNITION` strategy + `pick_top_candidates(limit=8)` across all 434 Indodax coins + `60s` scanner cadence.
  - Added `compute_dynamic_runner_stop` (Stage 1 risk-free at +1.8%, Stage 2 Chandelier +4%, Stage 3 runner trail +10%+ locking 72% of peak gain) + 2-tranche scaled exit (`>= Rp 25k`) + `30s` `fast_satellite_exit_loop()` guarded by `self._sat_lock`.
- **Verification Proof**: `py_compile`, `check_secrets.py`, SG2 full `pytest`, `simulate_chaos_and_regimes.py`, `run_quant_backtest.py`, and 60s live verification.
- **Next-Level Upgrade Proposal**:
  1. Add Indodax WebSocket depth/trade stream for sub-second breakout ignition.
  2. Add adaptive per-hour liquidity heat map to avoid thin Asian-night spread spikes.

## 2026-12-30 | Fix 4 Audit Logic Bugs + Smart Unfilled `BUY_PENDING` Auto-Cancel & Rotation
- **Files**: `core/ta_confluence.py`, `core/backtester.py`, `core/strategy_router.py`, `core/satellite_swing.py`, `storage/database.py`, `tests/test_ta_confluence_and_runner.py`
- **Fix/Change**:
  - Closed sandbox TA/OBI bypass via `_classify_strategy_family()` + split `net_rr` hurdle (`1.35` momentum, `1.00` mean-reversion/range).
  - Added honest `hard_sl_pct: 0.030` to all built-in backtest specs & demoted `EARLY_BREAKOUT_IGNITION` to shadow-only until `PF >= 1.4`.
  - Fixed dead code on live 15m `EMA(9) 2-bar break` / `Volume-Decay` exit.
  - Added `CANCELLED_RAN_AWAY`, `CANCELLED_SETUP_INVALID`, and `CANCELLED_ROTATED_BETTER` (30m anti-churn, `>= 15m` age, `executedQty == 0` verified) for unfilled `BUY_PENDING` orders.
- **Verification Proof**: `py_compile`, `check_secrets.py`, SG2 full `pytest`, `simulate_chaos_and_regimes.py`, `run_quant_backtest.py`, and 60s live check.

## 2026-12-30 | Final P0/P1 Financial Bug-Sweep & Accounting Sync
- **Files**: `core/satellite_swing.py`, `main.py`, `tests/test_final_bug_sweep.py`
- **Fix/Change**:
  - Enforced `sl_safe_min_idr >= 12,000` (so `-3.2%` SL never drops below Indodax `Rp 10,000` min sell) + `max_positions` guard at micro equity.
  - Added Hard SL dust guard (ratchets TP to min executable `>= Rp 10,150` if legacy micro position drops below `Rp 10,000`).
  - Added `CANCELLED_EXCHANGE` sync, actual `executedQty`/`price` fill sync, free-balance sell cap, and replaced silent `except: pass` with structured warnings.
  - Fixed `_write_portfolio_live_bus()` `open_orders` count, altcoin pricing in KPI/bus, and instant balance sync in `fast_satellite_exit_loop()`.

## 2026-12-31 | KiBot: Anti-Dust Rp 20k Floor, 30% Concentrated Sizing, Anti-Falling-Knife Gate & Fix 404 Ratchet Loop
- **Scope**: `core/satellite_swing.py`, `core/strategy_router.py`
- **Root Cause & Logic Trace**:
  1. `sl_safe_min_idr = 12_000` allowed `Rp 10.104` entries (`RIVER_IDR`) that fell to `Rp 8.972` (< `Rp 10.000` Indodax min), blocking Hard SL and trapping `ratchet_min_tp` in a 30s `HTTP 404 (-2013)` cancel loop.
  2. `strategy_router.py` rewarded `pullback * 2.0` unboundedly, ranking crashing altcoins above uptrending bluechips (`BTC_IDR`).
- **Fix/Change**:
  - Raised `sl_safe_min_idr = max(20_000.0, round(exchange_min_idr / 0.80, 2))` and added 30% concentrated sizing for micro-equity (`< Rp 1.000.000`).
  - Fixed `ratchet_min_tp` to skip already-ratcheted TP and clear stale `404/-2013` `tp_order_id` before placing clean Limit Sell (`>= Rp 10.150`).
  - Added non-bluechip anti-falling-knife gate (`vol_idr >= 3B`, reject `chg24 < -5%` or `rpos < 0.08 & chg24 <= 0`), capped pullback bonus, and added `bluechip_bonus` + `momentum_bonus`.
- **Verification Proof**: `py_compile`, `check_secrets.py`, `PYTHONPATH=. python3 -m pytest -q` (99/99 passed).
