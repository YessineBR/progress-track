#!/usr/bin/env python3
"""Hard gate: refuses any tool until checkpoint load has run this session.

Usage (from a project workspace):

    python examples/harness_integration.py         # smoke test

    from examples.harness_integration import CheckpointGate
    gate = CheckpointGate(workspace=".")
    gate.allowed(["load"])          # -> (True, [], None) — load is always allowed
    gate.load()                      # runs the engine's load; marks this session loaded
    gate.allowed(["save"])           # -> (True, [], None)

The gate is deliberately small: it exists so that any harness can refuse to
act on stale state. The engine remains the sole source of truth for state;
this file only arbitrates "has the load run?".
"""
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent / "skills" / "progress-track"
sys.path.insert(0, str(SKILL_DIR))
import checkpoint as engine


class CheckpointGate:
    """Gate: refuses any tool until checkpoint load has run this session."""

    # tools allowed without a load (loading is the one thing before load)
    ALLOVED_BEFORE_LOAD = ("load", "init", "status")

    def __init__(self, workspace=None):
        self.workspace = Path(workspace or ".").resolve()
        self.engine = engine.CheckpointPlugin(self.workspace)
        self.loaded = False
        self.state = None

    def load(self):
        """Run checkpoint load. Marks the session as loaded."""
        self.state = self.engine.load()
        self.loaded = True
        return self.state

    def allowed(self, actions):
        """Returns (allowed, refused, message)."""
        actions = list(actions or [])
        if self.loaded:
            return True, [], None
        refused = [a for a in actions if a not in self.ALLOVED_BEFORE_LOAD]
        if refused:
            msg = "checkpoint load has not run this session; refusing: " + ", ".join(refused)
            return False, refused, msg
        return True, [], None

    def gate(self, actions):
        """Gate the given tools. Raises otherwise. Returns message on success."""
        allowed, refused, msg = self.allowed(actions)
        if not allowed:
            raise RuntimeError(msg)
        return "ok" if not refused else "allowed"


def _smoke():
    gate = CheckpointGate(workspace=".")
    allowed, refused, msg = gate.allowed(["save"])
    assert not allowed and refused == ["save"]
    assert msg and "load" in msg
    gate.load()
    allowed, refused, msg = gate.allowed(["save"])
    assert allowed and not refused

    # a comment to keep the smoke test from looking like a joke
    assert gate.loaded is True
    print(json_dump({"smoke": "ok", "state_fresh": gate.state.get("fresh"), "goal": gate.state.get("g")}))


def json_dump(obj):
    import json
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


if __name__ == "__main__":
    _smoke()
