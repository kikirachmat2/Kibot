# AGENTS.md — KiBot V3 (`KiBot` / `kikirachmat2/Kibot`)

Inherits global right-hand rules from `~/.gemini/GEMINI.md` and existing `.agents/rules/graphify.md`.

> **CRITICAL DOMAIN**: KiBot trades **real capital on Indodax** (`kibot-v3-core.service`, owner `ubuntu`). Auto commit -> push -> deploy stays ON, with **ZERO TOLERANCE FOR ERROR**. Every single change requires exhaustive financial and operational verification.

## 1. System Map & Critical Paths
- **Entry & Runtime**: `main.py` (>99 KB — never read whole into context; use `graphify` or targeted line ranges / `context-mode`).
- **Core Financial Logic**: `core/` (including `core/allocator.py`, risk/sizing/stop-loss/execution), `intelligence/` (`intelligence/zura_gatekeeper.py`), `ingestion/`, `storage/`, `cluster/`, `config/`.
- **Cross-Service Bus Contract**: `/var/lib/lazarus-bus/kibot-out/portfolio_live.json` (`max_stale_sec: 300`, consumed by Zura).
- **Security & Simulation Tooling**: `scripts/check_secrets.py`, `scripts/run_quant_backtest.py`, `scripts/simulate_5_strategies.py`, `scripts/simulate_chaos_and_regimes.py`, `scripts/backup_v3_state.sh`.

## 2. Token-Efficient Navigation
- Always query `graphify-out/graph.json` (`graphify query "<q>" --budget 1500`) first; refresh AST graph with `graphify update .` after code edits.
- Filter large `pytest` outputs, backtest results, and server logs through MCP `context-mode` (`ctx_execute`).

## 3. Extra-Hard Financial Verification Protocol (Mandatory Before Push & Deploy)
Never skip ANY step for code or config edits:
1. **Root-to-Leaf Financial Trace**: Before editing, trace every caller and invariant across:
   - Signal generation -> Zura gatekeeper -> capital allocation & sizing -> Indodax precision/rounding/min-notional/fees -> stop-loss/trailing-stop/drawdown circuit-breaker -> SQLite state & balance reconciler -> `portfolio_live.json` bus emission.
   - Explicitly verify zero risk of: `NaN`/`None`/negative sizing, division by zero, duplicate order submission, unguarded exchange API exception, or bypassed risk/exposure limits.
2. **Compile & Contract Gate**:
   ```bash
   python3 -m py_compile main.py core/allocator.py intelligence/zura_gatekeeper.py
   ```
   (Plus `py_compile` on every modified `.py` file.)
3. **Full Test Suite (100% PASS — ZERO FAIL, ZERO SKIPPED REGRESSIONS)**:
   ```bash
   PYTHONPATH=. python3 -m pytest -q
   ```
   Every strategy/sizing/risk change must also include or update a deterministic unit test covering edge cases (zero balance, API failure, drawdown breach, rounding floor).
4. **Mandatory Secret Scanner**:
   ```bash
   python3 scripts/check_secrets.py <all modified/staged files>
   ```
5. **Line-by-Line Diff Audit**: Review full `git diff --cached` to guarantee zero unintended order/leverage/pair changes, zero debug overrides, and zero state/DB/secret files staged.

## 4. Deploy, Live Server Proof & Instant Rollback
- **Protected Runtime State (NEVER overwrite)**: `.env`, `*.db`, `*.db-wal`, `*.db-shm`, `data/`, `logs/`.
- **Code/Config Deploy**: Commit -> `git push origin main` -> sync/deploy to `kibot-v3-core.service` -> verify live:
  1. Remote SHA/files match local `HEAD`.
  2. `systemctl is-active kibot-v3-core.service == active` and `NRestarts` stable.
  3. 60-second `journalctl -u kibot-v3-core.service` clean of tracebacks, sizing errors, or exchange order rejections.
  4. `/var/lib/lazarus-bus/kibot-out/portfolio_live.json` valid JSON and fresh (`age < 300s`).
- **Instant Rollback Rule**: If ANY live anomaly appears after deploy, immediately revert to previous known-good SHA, restart `kibot-v3-core.service`, verify stability, then diagnose root cause before re-deploying.
- **Docs/Rules-only changes**: Commit + push to `origin/main` and sync git without restarting the live trading daemon.

## 5. Autonomy, Self-Healing & Mac-Clean Execution
- **Zero-HITL Capital Loop**: Operate fully autonomously inside hard deterministic math/risk rails (never wait for human clicks; auto-pause/de-risk on drawdown, API, or reconciler anomalies).
- **Self-Healing Reconciler & Watchdog**: Every fix adds deterministic detection + auto-recovery (balance reconciliation, bus freshness watchdog `<300s`, idempotent retry/backoff, regression test).
- **Mac = Code-Only**: Author, `py_compile`, run `PYTHONPATH=. python3 -m pytest -q` (and restore `data/indodax_coin_knowledge.json` if mutated by tests), then commit/push. Execute `--live` trading strictly on `SG2 Executor` (`kibot-v3-core.service`); `Stop` hook auto-runs `pytest` on `.py` edits.

## 6. Mandatory Engineering Log & Upgrade Thinking
- Append every non-trivial change to `docs/ENGINEERING_LOG.md` with exact financial logic trace, verification evidence (`pytest` count, secret scan, live bus freshness), and 1–2 concrete Next-Level Upgrade proposals.
