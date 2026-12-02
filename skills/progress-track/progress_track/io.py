"""Atomic writes (os.replace), workspace discovery, JSON read/write."""
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path


def _now_ts():
    return time.strftime("%Y%m%dT%H%M%S", time.localtime())


def _owner_id():
    try:
        import getpass
        try:
            user = getpass.getuser()
        except Exception:
            user = os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"
    except Exception:
        user = "unknown"
    try:
        import socket
        host = socket.gethostname()
    except Exception:
        host = "unknown"
    return "%s@%s" % (user, host)


def _load_json(path):
    path = Path(path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), None
    except FileNotFoundError:
        return None, "not found: %s" % path
    except json.JSONDecodeError as e:
        return None, "invalid JSON: %s" % e
    except Exception as e:
        return None, "read error: %s" % e


def _read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except Exception:
        return None


def _atomic_write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _ensure_dirs(agent_dir):
    for d in ("", "history", "backup"):
        (agent_dir / d).mkdir(parents=True, exist_ok=True)


def _git_available(ws):
    if shutil.which("git") is None:
        return False
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(ws), capture_output=True, text=True, timeout=5,
        )
        return r.returncode == 0 and (r.stdout or "").strip().lower() == "true"
    except Exception:
        return False


def _git_head(ws):
    try:
        r = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(ws), capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0:
            out = (r.stdout or "").strip()
            return out or None
    except Exception:
        pass
    return None


def _read_stdin():
    try:
        return sys.stdin.read()
    except Exception:
        return ""


def _snapshot_ts(path):
    """Return epoch seconds for a snapshot file, or 0.0 if it cannot be determined."""
    try:
        obj, err = _load_json(path)
        if err is None and isinstance(obj, dict):
            if isinstance(obj.get("ts"), (int, float)):
                return float(obj["ts"])
            cp = obj.get("cp")
            if isinstance(cp, dict) and isinstance(cp.get("ts"), (int, float)):
                return float(cp["ts"])
    except Exception:
        pass
    try:
        return float(str(Path(path).stem).split(".")[0]) / 1000.0
    except Exception:
        return 0.0


def _is_number(value):
    try:
        float(str(value).strip())
        return True
    except Exception:
        return False


def _resolve_workspace(value):
    if isinstance(value, (str, Path)):
        v = str(value).strip()
        if v and v != ".":
            return Path(value).resolve()
    cwd = Path.cwd().resolve()
    for parent in [cwd, *cwd.parents]:
        if (parent / ".agent").is_dir():
            return parent
    return cwd


__all__ = [
    "_now_ts", "_owner_id", "_load_json", "_read_text", "_atomic_write_json",
    "_ensure_dirs", "_git_available", "_git_head", "_read_stdin",
    "_snapshot_ts", "_is_number", "_resolve_workspace",
]
