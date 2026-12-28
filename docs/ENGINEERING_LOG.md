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
