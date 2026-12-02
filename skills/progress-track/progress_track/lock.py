"""Portable os.mkdir lock, heartbeat, stale detection, CAS helpers."""
import json
import time

from .constants import DEFAULT_POLICY


def effective_ttl(pol=None):
    """Pure: effective lock TTL from a policy dict (no IO)."""
    if not isinstance(pol, dict):
        pol = {}
    et = pol.get("exec_timeout")
    et = et if isinstance(et, (int, float)) else DEFAULT_POLICY["exec_timeout"]
    explicit = pol.get("lock_ttl")
    base = explicit if isinstance(explicit, (int, float)) and explicit > 0 else 0
    return max(900, et + 120, base)


def cas_error(base_rev, cur_rev, workspace=None):
    """CAS guard: return an error dict when the current rev diverges from base_rev."""
    if base_rev is None:
        return None
    if cur_rev is not None and cur_rev != base_rev:
        return {"ok": False, "err": "conflict",
                "current_rev": cur_rev, "your_rev": base_rev,
                "workspace": str(workspace) if workspace is not None else None}
    return None


def lock_age(lock_dir, data):
    """Return (age in seconds or None, ambiguous)."""
    if isinstance(data, dict):
        for key in ("heartbeat_at", "started_at", "ts"):
            val = data.get(key)
            if isinstance(val, (int, float)):
                return time.time() - val, False
    try:
        age = time.time() - lock_dir.stat().st_mtime
        return age, False
    except Exception:
        return None, True


def update_heartbeat(lock_dir):
    """Bump the heartbeat_at of the lock file, if present."""
    try:
        data = json.loads((lock_dir / "lock.json").read_text(encoding="utf-8"))
    except Exception:
        data = None
    if not isinstance(data, dict):
        return
    data["heartbeat_at"] = int(time.time())
    try:
        (lock_dir / "lock.json").write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


__all__ = ["effective_ttl", "cas_error", "lock_age", "update_heartbeat"]
