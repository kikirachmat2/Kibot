"""KiBot Pre-Trade & Emergency Gatekeeper Client for Zura Integration.

STRICT FAIL-CLOSED: Any missing/corrupt/expired gate or unreachable Zura => VETO.
"""

import os
import sys
import json
import time
import sqlite3
import subprocess
from pathlib import Path
from typing import Dict, Any, Optional

def _resolve_candidates(env_var: str, static_list: list) -> list:
    val = os.getenv(env_var)
    return [val, *static_list] if val else list(static_list)


def _gate_max_age_sec() -> float:
    return float(os.getenv("KIBOT_GATE_MAX_AGE_SEC", "900.0"))


def _candidate_config_paths() -> list:
    return _resolve_candidates("ZURA_ADAPTIVE_CONFIG_PATH", [
        "/home/ubuntu/zura-core/data/zura_adaptive_config.json",
        os.path.expanduser("~/Documents/Web Develop/Personal AI/data/zura_adaptive_config.json"),
    ])


def _candidate_gate_paths() -> list:
    return _resolve_candidates("KIBOT_GATE_PATH", [
        "/var/lib/lazarus-bus/zura-out/kibot_gate.json",
        "/home/ubuntu/zura-core/gates/kibot_gate.json",
        os.path.expanduser("~/Documents/Web Develop/Personal AI/gates/kibot_gate.json"),
    ])


def _candidate_zura_db_paths() -> list:
    return _resolve_candidates("ZURA_DB_PATH", [
        "/home/ubuntu/zura-core/data/zura.db",
        os.path.expanduser("~/Documents/Web Develop/Personal AI/data/zura.db"),
    ])


def _candidate_advisory_scripts() -> list:
    return _resolve_candidates("ZURA_ADVISORY_SCRIPT", [
        "/home/ubuntu/zura-core/scripts/zura_advisory.py",
        os.path.expanduser("~/Documents/Web Develop/Personal AI/scripts/zura_advisory.py"),
    ])


# Backward-compatible module attributes
CANDIDATE_CONFIG_PATHS = _candidate_config_paths()
CANDIDATE_GATE_PATHS = _candidate_gate_paths()
CANDIDATE_ZURA_DB_PATHS = _candidate_zura_db_paths()
CANDIDATE_ADVISORY_SCRIPTS = _candidate_advisory_scripts()
DEFAULT_GATE_MAX_AGE_SEC = _gate_max_age_sec()


def _first_existing(paths) -> Optional[Path]:
    for p in paths:
        if p:
            path_obj = Path(p)
            try:
                if path_obj.exists() and os.access(path_obj, os.R_OK):
                    return path_obj
            except OSError:
                continue
    return None


def read_zura_gate() -> Dict[str, Any]:
    """Safely read kibot_gate.json from candidate paths; returns {} if missing/unreadable."""
    env_gp = os.getenv("KIBOT_GATE_PATH")
    gate_path = Path(env_gp) if (env_gp and Path(env_gp).exists()) else _first_existing(CANDIDATE_GATE_PATHS)
    if not gate_path:
        return {}
    try:
        data = json.loads(gate_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def is_system_paused() -> bool:
    """Fail-closed pause check: inspects Lazarus Bus gate, legacy gate, Zura DB, and adaptive config."""
    import logging
    logger = logging.getLogger("ZuraGatekeeper")
    try:
        return bool(_legacy_is_system_paused())
    except Exception as exc:
        logger.warning(
            "component=zura_gatekeeper action=is_system_paused error=%r next_auto_action=fail_closed_pause",
            exc,
        )
        return True

def _legacy_is_system_paused() -> bool:
    verified_clean = False

    gate_path = _first_existing(_candidate_gate_paths())
    if gate_path:
        try:
            gate_data = json.loads(gate_path.read_text(encoding="utf-8"))
            if (
                gate_data.get("system_paused") is True
                or gate_data.get("paused") is True
                or gate_data.get("macro_circuit_breaker") is True
            ):
                return True
            paused_until = float(gate_data.get("trading_paused_until", 0.0) or 0.0)
            if paused_until > time.time():
                return True
            verified_clean = True
        except Exception:
            return True

    db_path = _first_existing(_candidate_zura_db_paths())
    if db_path:
        try:
            from contextlib import closing
            with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)) as conn:
                cur = conn.cursor()
                cur.execute("SELECT value FROM system_state WHERE key = 'system_paused'")
                row = cur.fetchone()
                if row and row[0] is not None:
                    val = str(row[0]).strip().lower()
                    if val in ("1", "true", "yes", "paused"):
                        return True
                verified_clean = True
        except Exception:
            if not verified_clean:
                return True

    cfg_path = _first_existing(_candidate_config_paths())
    if cfg_path:
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if data.get("system_paused"):
                return True
            verified_clean = True
        except Exception:
            return True

    return not verified_clean


def check_kibot_gate(max_age_sec: Optional[float] = None) -> Dict[str, Any]:
    max_age_sec = _gate_max_age_sec() if max_age_sec is None else float(max_age_sec)
    gate_path = _first_existing(_candidate_gate_paths())
    if not gate_path:
        return {
            "allowed": False,
            "reason_code": "GATE_FILE_MISSING",
            "reason": "gates/kibot_gate.json tidak ditemukan. Trading diblokir (Fail-Closed).",
        }

    try:
        data = json.loads(gate_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Gate payload is not a JSON object")
    except Exception as e:
        return {
            "allowed": False,
            "reason_code": "GATE_FILE_CORRUPT",
            "reason": f"gates/kibot_gate.json tidak terbaca/corrupt: {e}",
        }

    now = time.time()
    updated_at = float(data.get("updated_at", 0.0) or 0.0)
    age = now - updated_at
    if updated_at <= 0.0 or age > max_age_sec:
        return {
            "allowed": False,
            "reason_code": "GATE_FILE_EXPIRED",
            "reason": f"Gate Zura kedaluwarsa (usia {age:.1f}s > batas {max_age_sec:.0f}s). Trading ditahan.",
            "gate": data,
        }

    if data.get("allowed") is False or data.get("paused") is True:
        return {
            "allowed": False,
            "reason_code": "GATE_EXPLICITLY_BLOCKED",
            "reason": str(data.get("reason") or "Gate secara eksplisit memblokir transaksi."),
            "gate": data,
        }

    brain_ok_at = float(data.get("brain_ok_at") or 0.0)
    if brain_ok_at <= 0.0 or (now - brain_ok_at) > 3600.0:
        return {
            "allowed": False,
            "reason_code": "BRAIN_HEALTH_STALE",
            "reason": "Zura brain_ok_at hilang atau kedaluwarsa (>3600s). Trading ditahan (Fail-Closed).",
            "gate": data,
        }

    if (bool(data["system_paused"]) if "system_paused" in data else is_system_paused()):
        return {
            "allowed": False,
            "reason_code": "SYSTEM_PAUSED",
            "reason": "Zura Kill-Switch Aktif (system_paused = true). Seluruh transaksi dibekukan.",
            "gate": data,
        }

    if data.get("macro_circuit_breaker", False):
        macro_reason = data.get("macro_reason") or "Macro Circuit Breaker aktif"
        return {
            "allowed": False,
            "reason_code": "MACRO_CIRCUIT_BREAKER",
            "reason": f"Macro Circuit Breaker Aktif: {macro_reason}",
            "gate": data,
        }

    paused_until = float(data.get("trading_paused_until", 0.0) or 0.0)
    if now < paused_until:
        remaining_min = round((paused_until - now) / 60.0, 1)
        return {
            "allowed": False,
            "reason_code": "TRADING_PAUSED",
            "reason": f"Trading dijeda oleh Zura selama {remaining_min} menit lagi.",
            "gate": data,
        }

    cro = data.get("kael_cro_overrides") or {}
    if str(cro.get("drawdown_shield_mode") or data.get("drawdown_shield_mode") or "").upper() == "CRITICAL_DEFENSE":
        return {
            "allowed": False,
            "reason_code": "CRITICAL_DEFENSE",
            "reason": "Kael CRO CRITICAL_DEFENSE aktif: buy baru diblokir.",
            "gate": data,
        }

    risk_mult = data.get("risk_size_multiplier")
    if risk_mult is not None and float(risk_mult) <= 0.0:
        return {
            "allowed": False,
            "reason_code": "RISK_MULTIPLIER_ZERO",
            "reason": "risk_size_multiplier <= 0.0 dari Kael CRO. Trading ditahan.",
            "gate": data,
        }

    return {"allowed": True, "reason_code": "ALLOWED", "reason": "Gate OK", "gate": data}


def read_ceo_directives(max_age_sec: float = 86400.0, override_path: Optional[str] = None) -> Dict[str, Any]:
    """Fail-open bounded consumer of Zura ceo_directives_live.json (kibot_gate.json remains hard fail-closed)."""
    defaults: Dict[str, Any] = {
        "active": False,
        "risk_multiplier": 1.0,
        "regime_bias": "NEUTRAL",
        "freeze": False,
        "max_auto_quant_mode": None,
    }
    candidates = [
        override_path,
        os.getenv("ZURA_CEO_DIRECTIVES_PATH"),
        "/var/lib/lazarus-bus/zura-out/ceo_directives_live.json",
        "/home/ubuntu/zura-core/data/ceo_directives_live.json",
    ]
    for path_str in candidates:
        if not path_str or not Path(path_str).is_file():
            continue
        try:
            doc = json.loads(Path(path_str).read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                return dict(defaults)
            ts = float(doc.get("ts") or 0.0)
            dirs = doc.get("directives") if isinstance(doc.get("directives"), dict) else {}
            depts = doc.get("departments") if isinstance(doc.get("departments"), dict) else {}
            merged: Dict[str, Any] = {}
            for layer in (dirs.get("all"), dirs.get("kael"), dirs.get("kibot"), depts.get("kael")):
                if not isinstance(layer, dict):
                    continue
                if isinstance(layer.get("config_patch"), dict):
                    merged.update(layer)
                    merged.update(layer["config_patch"])
                else:
                    merged.update(layer)
            if not merged:
                return dict(defaults)
            ttl_h = max(1.0, min(72.0, float(merged.get("ttl_hours") or 24.0)))
            eff_max_age = min(max_age_sec, ttl_h * 3600.0) if max_age_sec > 0 else ttl_h * 3600.0
            if ts > 0 and (time.time() - ts) > eff_max_age:
                return dict(defaults)

            freeze = bool(merged.get("freeze") is True or str(merged.get("directive_type") or "").upper() == "FREEZE")
            raw_bias = str(merged.get("regime_bias") or "NEUTRAL").upper()
            regime_bias = raw_bias if raw_bias in ("DEFENSIVE", "NEUTRAL", "OPPORTUNISTIC") else "NEUTRAL"
            if freeze:
                risk_mult = 0.0
            else:
                try:
                    raw_mult = float(merged.get("risk_multiplier", 1.0))
                except (TypeError, ValueError):
                    raw_mult = 1.0
                risk_mult = max(0.25, min(1.0, raw_mult))
                if regime_bias == "DEFENSIVE":
                    risk_mult = min(risk_mult, 0.50)
            raw_mode = str(merged.get("max_auto_quant_mode") or "").upper()
            max_mode = raw_mode if raw_mode in ("SHADOW", "INFLOW_ONLY", "ROTATE_DEFENSIVE") else None
            return {
                "active": True,
                "risk_multiplier": round(risk_mult, 4),
                "regime_bias": regime_bias,
                "freeze": freeze,
                "max_auto_quant_mode": max_mode,
            }
        except Exception:
            return dict(defaults)
    return dict(defaults)


def consult_zura_for_trade(
    pair: str,
    action: str,
    amount_idr: float,
    price_idr: float,
    fear_greed_score: Optional[int] = None,
) -> Dict[str, Any]:
    gate_res = check_kibot_gate()
    if not gate_res.get("allowed"):
        return {
            "is_approved": False,
            "action": "VETO",
            "reason_code": gate_res.get("reason_code", "GATE_BLOCKED"),
            "reason": gate_res.get("reason", "Ditolak oleh Zura Gate."),
        }

    script_path = _first_existing(_candidate_advisory_scripts())
    if not script_path:
        return {
            "is_approved": False,
            "action": "VETO",
            "reason_code": "ZURA_UNREACHABLE",
            "reason": "Zura advisory script tidak ditemukan/tidak dapat diakses (Fail-Closed).",
        }

    zura_root = script_path.parent.parent
    venv_python = next(
        (p for p in (zura_root / ".venv" / "bin" / "python3", zura_root / "venv" / "bin" / "python3") if p.exists()),
        None,
    )
    python_bin = str(venv_python) if venv_python else (sys.executable or "python3")

    payload = {
        "pair": pair,
        "action": action,
        "amount_idr": float(amount_idr),
        "price_idr": float(price_idr),
        "fear_greed_score": fear_greed_score,
    }

    try:
        res = subprocess.run(
            [python_bin, str(script_path), "--trade", json.dumps(payload)],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(zura_root),
        )
        if res.returncode == 0 and res.stdout.strip():
            raw_out = res.stdout.strip()
            try:
                verdict = json.loads(raw_out)
            except Exception:
                s_idx, e_idx = raw_out.find("{"), raw_out.rfind("}")
                if s_idx == -1 or e_idx <= s_idx:
                    raise
                verdict = json.loads(raw_out[s_idx : e_idx + 1])
            if not isinstance(verdict, dict) or "is_approved" not in verdict:
                return {
                    "is_approved": False,
                    "action": "VETO",
                    "reason_code": "ZURA_INVALID_RESPONSE",
                    "reason": "Respons Zura advisory tidak valid (Fail-Closed).",
                }
            verdict["is_approved"] = bool(verdict.get("is_approved"))
            return verdict
        return {
            "is_approved": False,
            "action": "VETO",
            "reason_code": "ZURA_EXEC_ERROR",
            "reason": f"Zura advisory execution error: {res.stderr.strip() or 'Non-zero exit'}",
        }
    except Exception as e:
        return {
            "is_approved": False,
            "action": "VETO",
            "reason_code": "ZURA_EXCEPTION",
            "reason": f"Gagal menghubungi Zura Pre-Trade Gatekeeper: {e}",
        }
