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
