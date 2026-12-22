import os
os.environ.pop("INDODAX_API_KEY", None)
os.environ.pop("INDODAX_SECRET", None)
import json
import time
import pytest


@pytest.fixture(autouse=True)
def isolate_zura_gate(tmp_path, monkeypatch):
    """Isolate KiBot tests from host Personal AI/gates/kibot_gate.json and system_paused."""
    gate_file = tmp_path / "kibot_gate.json"
    gate_file.write_text(
        json.dumps(
            {
                "allowed": True,
                "system_paused": False,
                "macro_circuit_breaker": False,
                "updated_at": time.time(),
                "brain_ok_at": time.time(),
                "indodax_intel": {"target_allocation": {"BTC": 0.70, "ETH": 0.30}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KIBOT_GATE_PATH", str(gate_file))
    monkeypatch.setenv("ZURA_GATE_PATH", str(gate_file))
    try:
        import intelligence.zura_gatekeeper as zg
        monkeypatch.setattr(zg, "GATE_PATH", gate_file, raising=False)
        monkeypatch.setattr(zg, "ZURA_GATE_CANDIDATES", [gate_file], raising=False)
        monkeypatch.setattr(zg, "is_system_paused", lambda: False, raising=False)
        monkeypatch.setattr(
            zg,
            "consult_zura_for_trade",
            lambda **kwargs: {"is_approved": True, "allowed": True, "reason": "isolated_test_gate"},
            raising=False,
        )
    except Exception:
        pass
    try:
        import main as kibot_main
        monkeypatch.setattr(
            kibot_main,
            "consult_zura_for_trade",
            lambda **kwargs: {"is_approved": True, "allowed": True, "reason": "isolated_test_gate"},
            raising=False,
        )
        monkeypatch.setattr(kibot_main, "is_system_paused", lambda: False, raising=False)
    except Exception:
        pass
    try:
        import core.allocator as alloc
        monkeypatch.setattr(alloc, "get_target_weights", lambda: (0.70, 0.30), raising=False)
    except Exception:
        pass


import pytest

@pytest.fixture(autouse=True)
def _isolate_indodax_env(monkeypatch):
    monkeypatch.delenv("INDODAX_API_KEY", raising=False)
    monkeypatch.delenv("INDODAX_SECRET", raising=False)
