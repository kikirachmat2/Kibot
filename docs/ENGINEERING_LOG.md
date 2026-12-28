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
