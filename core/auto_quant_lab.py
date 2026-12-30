"""Autonomous Self-Adapting 2-Year Indodax Quant Lab (pure stdlib, <10 MB RAM).

Runs weekly on VPS without Antigravity/Mac/Colab:
- Fetches ~730d Daily OHLCV from Indodax
- Evaluates C_TrendEMA_PAXG, A_DualMomentum_PAXG, and DEFENSIVE_PAXG_CASH
- Automatically promotes winning strategy or falls back to PAXG/IDR Cash if market shifts
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
_root_db = BASE_DIR / "kibot_v3.db"
_data_db = BASE_DIR / "data" / "kibot_v3.db"
_default_db = str(_root_db if _root_db.exists() else _data_db)
DB_PATH = Path(os.getenv("KIBOT_DB_PATH") or os.getenv("DB_PATH") or _default_db)
OUT_JSON = BASE_DIR / "data" / "auto_quant_champion.json"


def load_auto_quant_champion(db=None, max_age_sec: float = 172800.0) -> Dict[str, Any]:
    """Load fresh auto_quant_champion from DB system_state with atomic JSON file fallback."""
    doc: Dict[str, Any] = {}
    if db is not None and hasattr(db, "get_state"):
        try:
            raw = db.get_state("auto_quant_champion")
            parsed = json.loads(raw) if isinstance(raw, str) and raw else (raw if isinstance(raw, dict) else {})
            if isinstance(parsed, dict) and parsed.get("champion"):
                doc = parsed
        except Exception:
            doc = {}
    allow_disk_fallback = True
    if db is not None and getattr(db, "db_path", None):
        try:
            db_res = Path(str(db.db_path)).resolve()
            out_res = Path(OUT_JSON).resolve()
            default_out_res = (BASE_DIR / "data" / "auto_quant_champion.json").resolve()
            if (
                out_res == default_out_res
                and db_res != DB_PATH.resolve()
                and db_res.parent != BASE_DIR.resolve()
                and db_res.parent != (BASE_DIR / "data").resolve()
            ):
                allow_disk_fallback = False
        except Exception:
            pass
    if not doc and allow_disk_fallback and OUT_JSON.is_file():
        try:
            parsed = json.loads(OUT_JSON.read_text(encoding="utf-8"))
            if isinstance(parsed, dict) and parsed.get("champion"):
                doc = parsed
        except Exception:
            doc = {}
    if not doc:
        return {}
    ts = float(doc.get("ts") or 0.0)
    if ts > 0 and max_age_sec > 0 and (time.time() - ts) > max_age_sec:
        return {}
    return doc
FEE_RT = 0.004322  # Maker-Maker round-trip (config/fees.py)
SLIPPAGE_RT = float(os.getenv("QUANT_SLIPPAGE_RT", "0.002"))
TOTAL_COST_RT = FEE_RT + SLIPPAGE_RT
SYMS = ("BTCIDR", "ETHIDR", "SOLIDR", "XRPIDR", "BNBIDR", "PAXGIDR")
RISK_SYMS = ("BTCIDR", "ETHIDR", "SOLIDR", "XRPIDR", "BNBIDR")


def _ema(vals: List[float], span: int) -> List[float]:
    alpha = 2.0 / (span + 1.0)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(alpha * v + (1.0 - alpha) * out[-1])
    return out


def fetch_daily(sym: str, start: int, now: int) -> Optional[Dict[str, Any]]:
    for tf in ("1D", "D"):
        try:
            r = requests.get(
                f"https://indodax.com/tradingview/history_v2?symbol={sym}&tf={tf}&from={start}&to={now}",
                headers={"User-Agent": "KiBotV3-AutoQuant/1.0"},
                timeout=15,
            )
            if r.status_code == 200 and r.text.strip().startswith("["):
                rows = r.json()
                if isinstance(rows, list) and len(rows) >= 250:
                    closes = [float(x["Close"]) for x in rows]
                    return {
                        "close": closes,
                        "ema12": _ema(closes, 12),
                        "ema26": _ema(closes, 26),
                        "ema50": _ema(closes, 50),
                        "ema100": _ema(closes, 100),
                    }
        except Exception:
            pass
    return None


def _metrics(name: str, eq: List[float], trades: List[float], live_target: str) -> Dict[str, Any]:
    tot = (eq[-1] / eq[0] - 1.0) * 100.0
    idx_120 = max(0, len(eq) - 120)
    rec_120 = (eq[-1] / eq[idx_120] - 1.0) * 100.0
    peak = eq[0]
    mdd = 0.0
    for v in eq:
        if v > peak:
            peak = v
        dd = (v / peak - 1.0) * 100.0
        if dd < mdd:
            mdd = dd
    wins = sum(t for t in trades if t > 0)
    losses = abs(sum(t for t in trades if t < 0))
    pf = (wins / losses) if losses > 0 else (99.0 if wins > 0 else 0.0)
    wr = (sum(1 for t in trades if t > 0) / len(trades) * 100.0) if trades else 0.0
    return {
        "strategy": name,
        "total_roi_pct": round(tot, 2),
        "recent_120d_roi_pct": round(rec_120, 2),
        "profit_factor": round(pf, 2),
        "max_dd_pct": round(mdd, 2),
        "trades": len(trades),
        "win_rate_pct": round(wr, 1),
        "live_target": live_target,
    }


def _to_pair(sym: str) -> str:
    if sym in ("IDR_CASH", "CASH"):
        return "IDR_CASH"
    return sym.replace("IDR", "_IDR")


def run_tournament() -> Dict[str, Any]:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    lock_path = OUT_JSON.parent / ".auto_quant.lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_f:
        try:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            cached = load_auto_quant_champion(None, max_age_sec=3600.0)
            if cached:
                return cached
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            return _run_tournament_locked()
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


def _run_tournament_locked() -> Dict[str, Any]:
    t0 = time.time()
    now = int(time.time())
    start = now - 730 * 86400
    data = {s: d for s in SYMS if (d := fetch_daily(s, start, now)) is not None}
    if "BTCIDR" not in data or "ETHIDR" not in data:
        raise RuntimeError("Missing BTCIDR/ETHIDR daily history from Indodax")

    min_len = min(len(v["close"]) for v in data.values())
    for k in data:
        for field in data[k]:
            data[k][field] = data[k][field][-min_len:]

    # 1. C_TrendEMA_PAXG
    eq_c, tr_c, cur_c, ep_c = [1.0], [], "CASH", 0.0
    for i in range(1, min_len):
        eq_c.append(eq_c[-1] if cur_c == "CASH" else eq_c[-1] * (data[cur_c]["close"][i] / data[cur_c]["close"][i - 1]))
        b, e = data["BTCIDR"], data["ETHIDR"]
        btc_ok = b["ema12"][i] > b["ema26"][i] and b["close"][i] > b["ema100"][i]
        eth_ok = e["ema12"][i] > e["ema26"][i] and e["close"][i] > e["ema100"][i]
        paxg_ok = "PAXGIDR" in data and data["PAXGIDR"]["close"][i] > data["PAXGIDR"]["ema50"][i]
        raw_target = "BTCIDR" if btc_ok else ("ETHIDR" if eth_ok else ("PAXGIDR" if paxg_ok else "CASH"))
        if i >= 2:
            b_prev_ok = b["ema12"][i-1] > b["ema26"][i-1] and b["close"][i-1] > b["ema100"][i-1]
            e_prev_ok = e["ema12"][i-1] > e["ema26"][i-1] and e["close"][i-1] > e["ema100"][i-1]
            p_prev_ok = "PAXGIDR" in data and data["PAXGIDR"]["close"][i-1] > data["PAXGIDR"]["ema50"][i-1]
            prev_raw = "BTCIDR" if b_prev_ok else ("ETHIDR" if e_prev_ok else ("PAXGIDR" if p_prev_ok else "CASH"))
            target = raw_target if raw_target == prev_raw else cur_c
        else:
            target = raw_target
        if target != cur_c:
            if cur_c != "CASH":
                tr_c.append(data[cur_c]["close"][i] / ep_c - 1.0 - TOTAL_COST_RT)
                eq_c[-1] *= (1.0 - TOTAL_COST_RT)
            cur_c = target
            if cur_c != "CASH":
                ep_c = data[cur_c]["close"][i]
    m_c = _metrics("C_TrendEMA_PAXG", eq_c, tr_c, _to_pair(cur_c))

    # 2. A_DualMomentum_PAXG
    eq_a, tr_a, cur_a, ep_a = [1.0], [], "CASH", 0.0
    for i in range(1, min_len):
        eq_a.append(eq_a[-1] if cur_a == "CASH" else eq_a[-1] * (data[cur_a]["close"][i] / data[cur_a]["close"][i - 1]))
        if i % 14 == 0 and i >= 60:
            cands = []
            for s in RISK_SYMS:
                if s in data:
                    ret60 = data[s]["close"][i] / data[s]["close"][i - 60] - 1.0
                    if ret60 > 0 and data[s]["close"][i] > data[s]["ema50"][i]:
                        cands.append((ret60, s))
            cands.sort(reverse=True)
            paxg_ok = "PAXGIDR" in data and data["PAXGIDR"]["close"][i] > data["PAXGIDR"]["ema50"][i]
            target = cands[0][1] if cands else ("PAXGIDR" if paxg_ok else "CASH")
            if target != cur_a:
                if cur_a != "CASH":
                    tr_a.append(data[cur_a]["close"][i] / ep_a - 1.0 - TOTAL_COST_RT)
                    eq_a[-1] *= (1.0 - TOTAL_COST_RT)
                cur_a = target
                if cur_a != "CASH":
                    ep_a = data[cur_a]["close"][i]
    m_a = _metrics("A_DualMomentum_PAXG", eq_a, tr_a, _to_pair(cur_a))

    # 3. DEFENSIVE_PAXG_CASH
    eq_d, tr_d, cur_d, ep_d = [1.0], [], "CASH", 0.0
    for i in range(1, min_len):
        eq_d.append(eq_d[-1] if cur_d == "CASH" else eq_d[-1] * (data[cur_d]["close"][i] / data[cur_d]["close"][i - 1]))
        paxg_ok = "PAXGIDR" in data and data["PAXGIDR"]["close"][i] > data["PAXGIDR"]["ema50"][i]
        target = "PAXGIDR" if paxg_ok else "CASH"
        if target != cur_d:
            if cur_d != "CASH":
                tr_d.append(data[cur_d]["close"][i] / ep_d - 1.0 - TOTAL_COST_RT)
                eq_d[-1] *= (1.0 - TOTAL_COST_RT)
            cur_d = target
            if cur_d != "CASH":
                ep_d = data[cur_d]["close"][i]
    m_d = _metrics("DEFENSIVE_PAXG_CASH", eq_d, tr_d, _to_pair(cur_d))


    # 4. C5_BluechipTrend_PAXG (Top-5 Bluechip 2-day confirmed trend + PAXG/Cash shield)
    eq_c5, tr_c5, cur_c5, ep_c5 = [1.0], [], "CASH", 0.0
    for i in range(1, min_len):
        eq_c5.append(eq_c5[-1] if cur_c5 == "CASH" else eq_c5[-1] * (data[cur_c5]["close"][i] / data[cur_c5]["close"][i - 1]))
        def _pick_c5(idx: int) -> str:
            cands = []
            if idx >= 60:
                for s in RISK_SYMS:
                    if s in data and data[s]["ema12"][idx] > data[s]["ema26"][idx] and data[s]["close"][idx] > data[s]["ema100"][idx]:
                        cands.append((data[s]["close"][idx] / data[s]["close"][idx - 60] - 1.0, s))
            cands.sort(reverse=True)
            if cands:
                return cands[0][1]
            paxg_ok = "PAXGIDR" in data and data["PAXGIDR"]["close"][idx] > data["PAXGIDR"]["ema50"][idx]
            return "PAXGIDR" if paxg_ok else "CASH"
        raw_t = _pick_c5(i)
        target = raw_t if (i < 2 or raw_t == _pick_c5(i - 1)) else cur_c5
        if target != cur_c5:
            if cur_c5 != "CASH":
                tr_c5.append(data[cur_c5]["close"][i] / ep_c5 - 1.0 - TOTAL_COST_RT)
                eq_c5[-1] *= (1.0 - TOTAL_COST_RT)
            cur_c5 = target
            if cur_c5 != "CASH":
                ep_c5 = data[cur_c5]["close"][i]
    m_c5 = _metrics("C5_BluechipTrend_PAXG", eq_c5, tr_c5, _to_pair(cur_c5))

    candidates = [m_c, m_c5, m_a]
    eligible = [m for m in candidates if m["total_roi_pct"] > 0 and m["profit_factor"] >= 1.35 and m["recent_120d_roi_pct"] > -10.0]
    if eligible:
        eligible.sort(key=lambda m: m["total_roi_pct"] + m["recent_120d_roi_pct"] - abs(m["max_dd_pct"]), reverse=True)
        champ = eligible[0]
    else:
        champ = m_d

    payload = {
        "ts": now,
        "elapsed_sec": round(time.time() - t0, 2),
        "bars_aligned": min_len,
        "champion": champ["strategy"],
        "live_target": champ["live_target"],
        "cadence": "DAILY_0705_WIB_2D_CONFIRM",
        "core_panic_sell_blocked_fng_lt": 25,
        "models": [m_c, m_c5, m_a, m_d],
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_p = tempfile.mkstemp(dir=str(OUT_JSON.parent), prefix="aq_", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp_p, 0o644)
    os.replace(tmp_p, OUT_JSON)

    if DB_PATH.exists():
        with sqlite3.connect(str(DB_PATH), timeout=10) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS system_state (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES (?, ?)", ("auto_quant_champion", json.dumps(payload)))
            conn.commit()
    return payload


if __name__ == "__main__":
    print(json.dumps(run_tournament(), indent=2))
