"""Module: core.allocator — Dynamic target buy allocation from env / Zura."""
import json
import math
import os
from pathlib import Path
from typing import Dict, Optional, Tuple

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _normalize_weights(btc: float, eth: float) -> Tuple[float, float]:
    if not (math.isfinite(btc) and math.isfinite(eth)):
        return 0.70, 0.30
    if btc > 1.0 or eth > 1.0:
        btc /= 100.0
        eth /= 100.0
    total = btc + eth
    if not math.isfinite(total) or btc < 0 or eth < 0 or total <= 0:
        return 0.70, 0.30
    return round(btc / total, 4), round(eth / total, 4)


def get_target_weights() -> Tuple[float, float]:
    gate_candidates = [
        os.getenv("KIBOT_GATE_PATH"),
        "/var/lib/lazarus-bus/zura-out/kibot_gate.json",
        "/home/ubuntu/zura-core/gates/kibot_gate.json",
        os.path.expanduser("~/Documents/Web Develop/Personal AI/gates/kibot_gate.json"),
    ]
    for gp in gate_candidates:
        if gp and Path(gp).exists():
            try:
                gate_data = json.loads(Path(gp).read_text(encoding="utf-8"))
                shield_mode = str(gate_data.get("drawdown_shield_mode") or "NORMAL_STABLE")
                allow_alt = gate_data.get("allow_altcoins")
                if allow_alt is False or shield_mode == "CRITICAL_DEFENSE":
                    return 1.0, 0.0
                intel = gate_data.get("indodax_intel") or {}
                alloc = intel.get("target_allocation") or {}
                if "BTC" in alloc and "ETH" in alloc:
                    btc_w, eth_w = _normalize_weights(float(alloc["BTC"]), float(alloc["ETH"]))
                    if shield_mode == "CAUTIOUS_SHIELD" and eth_w > 0.15:
                        return 0.85, 0.15
                    return btc_w, eth_w
            except Exception:
                pass
            break

    env_btc = os.getenv("TARGET_BTC_PCT")
    env_eth = os.getenv("TARGET_ETH_PCT")
    if env_btc is not None or env_eth is not None:
        try:
            if env_btc is not None and env_eth is not None:
                btc, eth = float(env_btc), float(env_eth)
            elif env_btc is not None:
                btc = float(env_btc)
                if btc > 1.0:
                    btc /= 100.0
                eth = 1.0 - btc
            else:
                eth = float(env_eth)
                if eth > 1.0:
                    eth /= 100.0
                btc = 1.0 - eth
            return _normalize_weights(btc, eth)
        except (TypeError, ValueError):
            pass

    return 0.70, 0.30


def get_regime_weights(regime: str, fng_score: int = None) -> Tuple[float, float]:
    """Returns (BTC, ETH) Core weights for a given market regime."""
    reg = str(regime or "NEUTRAL").upper()
    if reg == "BULLISH_MOMENTUM" or (fng_score is not None and fng_score >= 60 and reg not in ("BEARISH", "EXTREME_FEAR")):
        return 0.60, 0.40
    if reg in ("BEARISH", "EXTREME_FEAR") or (fng_score is not None and fng_score <= 30):
        return 0.85, 0.15
    return 0.70, 0.30


def allocate(topup_amount_idr: float, quant_target: Optional[str] = None) -> Dict[str, float]:
    if not isinstance(topup_amount_idr, (int, float)) or not math.isfinite(topup_amount_idr) or topup_amount_idr <= 0:
        return {"BTC": 0.0, "ETH": 0.0}
    qt = str(quant_target or "").upper().strip()
    if qt == "IDR_CASH":
        return {}
    if qt == "PAXG_IDR" and topup_amount_idr >= 25000.0:
        return {"PAXG": round(float(topup_amount_idr), 2)}
    btc_w, eth_w = get_target_weights()
    return {
        "BTC": round(btc_w * topup_amount_idr, 2),
        "ETH": round(eth_w * topup_amount_idr, 2),
    }


def get_altcoin_wave_sleeve_config(total_equity_idr: float = 0.0, gate_path: str = "/var/lib/lazarus-bus/zura-out/kibot_gate.json") -> dict:
    """Read altcoin_wave_sleeve from Lazarus Bus kibot_gate.json with hard <500k IDR guard."""
    import json
    from pathlib import Path
    p = Path(gate_path)
    sleeve = {}
    if p.exists():
        try:
            sleeve = json.loads(p.read_text(encoding="utf-8")).get("altcoin_wave_sleeve") or {}
        except Exception:
            sleeve = {}
    enabled = bool(sleeve.get("enabled", False))
    alloc_pct = min(0.25, max(0.15, float(sleeve.get("allocation_pct") or 0.20)))
    max_pos = 1 if total_equity_idr < 500000.0 else int(sleeve.get("max_positions") or 1)
    return {
        "enabled": enabled,
        "allocation_pct": alloc_pct,
        "budget_idr": round(total_equity_idr * alloc_pct, 2) if enabled else 0.0,
        "max_positions": max_pos,
        "min_net_tp_pct": max(0.025, float(sleeve.get("min_net_tp_pct") or 0.025)),
        "hard_sl_pct": float(sleeve.get("hard_sl_pct") or 0.03),
    }
