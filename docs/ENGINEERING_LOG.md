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
