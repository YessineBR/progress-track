#!/usr/bin/env python3
"""progress-track checkpoint engine — hardened, self-contained, pure stdlib.

One source of truth for long-term plan state. Works with or without git, with
or without user context, and survives crashes, restarts and context compaction.
Runtime state lives in <workspace>/.agent/ and NEVER in this skill folder.

Usage:
    python checkpoint.py init   [--goal G] [--plan-file F] [--policy-file F]
                                [--migrate-from PATH] [--force] [--workspace DIR] [--allow-exec]
    python checkpoint.py brief  [--workspace DIR]
    python checkpoint.py load   [--workspace DIR] [--full]
    python checkpoint.py save   --input F|-   [--workspace DIR] [--if-rev N] [--allow-exec] [--confirm-migrated]
    python checkpoint.py verify [--paths P [P ...]] [--workspace DIR] [--deep]
    python checkpoint.py status [--workspace DIR]
    python checkpoint.py check  --step ID [--workspace DIR] [--allow-exec] [--confirm-migrated]
    python checkpoint.py approve --step ID --by NAME [--note "..."] [--workspace DIR]
    python checkpoint.py begin  --step ID [--paths P ...] [--intent "..."] [--workspace DIR]
    python checkpoint.py reconcile [--workspace DIR]
    python checkpoint.py finish --step ID [--workspace DIR] [--allow-exec] [--confirm-migrated]
    python checkpoint.py next   [--workspace DIR]
    python checkpoint.py block  --step ID --reason "..." [--workspace DIR]
    python checkpoint.py unblock --step ID [--workspace DIR]
    python checkpoint.py track  --paths P ... [--workspace DIR]
    python checkpoint.py untrack --paths P ... [--workspace DIR]
    python checkpoint.py doctor [--repair] [--workspace DIR]
    python checkpoint.py restore --to history/<file> [--workspace DIR]
    python checkpoint.py diff   --from A --to B [--workspace DIR]
    python checkpoint.py evidence --seq N [--workspace DIR]
    python checkpoint.py --version

Run via class use:  CheckpointPlugin(workspace).init/load/save/verify/...
"""

import argparse
import contextlib
import datetime
import fnmatch
import hashlib
import json
import os
import re
import shutil
import threading
import shlex
import struct
import subprocess
import sys
import time
from pathlib import Path

ENGINE_VERSION = "1.2.1"
SCHEMA = 2
DEFAULT_POLICY = {
    "auto": True,
    "order": "easy_first",
    "stop_on": ["user_stop", "plan_complete", "unresolvable_mismatch", "verification_failure"],
    "evidence_required": True,
    "strict_evidence": False,
    "allow_exec": False,
    "max_attempts": 3,
    "lock_ttl": 900,
    "max_context_chars": 2000,
    "ev_output_bytes": 4096,
    "hash_chain": False,
    "manifest": "scoped",
    "big_file_mb": 32,
    "exec_timeout": 300,
    "quality_gates": [],
    "quality_gates_every": None,
    "allow_unverified_deps": False,
}
VALID_STATUSES = ("done", "in_progress", "pending", "blocked", "done_unverified")
VALID_SPEC_TYPES = ("test", "artifact", "approval")
MAX_HISTORY = 10
DEFAULT_IGNORERS = (
    ".git", ".agent", "node_modules", ".venv", "venv", "__pycache__",
    "dist", "build", ".next", "target", ".pytest_cache", "*.pyc",
)
OLD_RECORDS = ("docs/progress.md", "PROGRESS.md", "TODO.md", "CHECKPOINTS.md")
DEFAULT_REDACTION = (
    (r"sk-[A-Za-z0-9_-]{8,}", "sk-***"),
    (r"ghp_[A-Za-z0-9]{10,}", "ghp_***"),
    (r"AKIA[0-9A-Z]{16}", "AKIA***"),
    (r"(?i)bearer\s+[\w\.\-]+", "bearer ***"),
    (r"(?i)password\s*=\s*[^\s,\"']+", "password=***"),
    (r"(?i)api_key\s*=\s*[^\s,\"']+", "API_KEY=***"),
)
GENESIS = hashlib.sha256(b"GENESIS").hexdigest()


# ---------------------------------------------------------------------------
# helpers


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


def _hash_full(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(8192)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _hash_sampled(path, first_mb=1, last_mb=1):
    h = hashlib.sha256()
    size = os.path.getsize(path)
    h.update(str(size).encode("ascii"))
    h.update(b"|")
    with open(path, "rb") as f:
        h.update(f.read(first_mb * 1024 * 1024))
        h.update(b"|")
        if size > first_mb * 1024 * 1024:
            f.seek(-min(last_mb * 1024 * 1024, size), os.SEEK_END)
            h.update(f.read(last_mb * 1024 * 1024))
    return h.hexdigest()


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


def _redact_payload(payload):
    if not isinstance(payload, dict):
        payload = {"data": payload}
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    redacted = False
    for pat, repl in DEFAULT_REDACTION:
        new = re.sub(pat, repl, text)
        if new != text:
            redacted = True
            text = new
    if redacted:
        payload = json.loads(text)
        if isinstance(payload, dict):
            payload["redacted"] = True
        else:
            payload = {"data": payload, "redacted": True}
    return payload, redacted


def _parse_line(line):
    """Parse one ev.log line → dict or None. Robust to legacy and new formats."""
    if not line:
        return None
    line = line.rstrip("\n")
    # new format: [seq][ts] step type src {json}
    m = re.match(r"^\[(\d+)\]\[(\d+)\]\s+(\S+)\s+(\S+)\s+(\S+)\s*(\{.*\})$", line)
    if m:
        seq, ts, step, etype, src, body = m.groups()
        try:
            data = json.loads(body)
        except Exception:
            data = {"raw": body}
        return {"seq": int(seq), "ts": int(ts), "step": step, "type": etype, "src": src, "data": data}
    # legacy format: [ts] step type {json}
    m = re.match(r"^\[(\d+)\]\s+(\S+)\s+(\S+)\s+(\{.*\})$", line)
    if m:
        ts, step, etype, body = m.groups()
        try:
            data = json.loads(body)
        except Exception:
            data = {"raw": body}
        return {"seq": None, "ts": int(ts), "step": step, "type": etype, "src": "agent", "data": data}
    return None


def _parse_check_spec(check):
    s = (check or "").strip()
    if not s:
        raise ValueError("empty check")
    if s == "exists":
        return {"metric": "exists", "spec": None, "op": "==", "value": True}
    if s.startswith("contains:"):
        head, _, rest = s.partition(":")
        rest = rest.strip()
        m = re.match(r"^(.+?)(>=|<=|!=|==|>|<)(.+)$", rest)
        if m:
            return {"metric": "contains", "spec": m.group(1).strip(), "op": m.group(2), "value": m.group(3).strip()}
        return {"metric": "contains", "spec": rest, "op": ">=", "value": "1"}
    m = re.match(r"^([a-z_]+)\s*(>=|<=|!=|==|>|<|=)\s*(.+)$", s)
    if m:
        return {"metric": m.group(1), "spec": None, "op": m.group(2), "value": m.group(3).strip()}
    return {"metric": s, "spec": None, "op": "==", "value": "true"}


def _parse_metric_value(value):
    if value is None:
        return None
    v = value.strip() if isinstance(value, str) else value
    low = str(v).lower()
    if low in ("true", "false"):
        return low == "true"
    try:
        if any(c in v for c in ".eE") or "-" in str(v):
            return float(v)
        return int(v)
    except Exception:
        pass
    try:
        dt = datetime.datetime.fromisoformat(str(v))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    return v


def _measure_value(metric, spec, path):
    if metric == "exists":
        return Path(path).exists(), None
    if metric == "size":
        return os.path.getsize(path), None
    if metric == "wordcount":
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        return len(text.split()), None
    if metric == "charcount":
        return len(Path(path).read_text(encoding="utf-8", errors="replace")), None
    if metric == "linecount":
        return len(Path(path).read_text(encoding="utf-8", errors="replace").splitlines()), None
    if metric == "contains":
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        return len(re.findall(spec or "", text)), None
    if metric == "width":
        return _image_size(Path(path))[0], None
    if metric == "min_width":
        return _image_size(Path(path))[0], None
    if metric == "height":
        return _image_size(Path(path))[1], None
    if metric == "min_height":
        return _image_size(Path(path))[1], None
    if metric == "duration":
        return _duration(Path(path)), None
    if metric == "hash_equals":
        return _hash_full(path), None
    if metric == "newer_than":
        return os.stat(path).st_mtime, None
    raise ValueError("unsupported metric: %s" % metric)


def _duration(path):
    data = Path(path).read_bytes()
    if data[:4] == b"RIFF":
        return _wav_duration(data)
    if data[:4] == b"ftyp" or data[:4] == b"moov" or data[:4] == b"free":
        return _mp4_duration_from_data(data)
    raise ValueError("unsupported duration format at %s" % path)


def _wav_duration(data):
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a RIFF/WAVE file")
    rate = None
    data_size = None
    pos = 12
    size = len(data)
    while pos + 8 <= size:
        cid, s = struct.unpack_from("<4sI", data, pos)
        chunk_start = pos + 8
        chunk_end = chunk_start + s
        if chunk_end > size:
            break
        if cid == b"fmt " and s >= 8:
            rate = struct.unpack_from("<I", data, chunk_start + 4)[0]
        elif cid == b"data":
            data_size = s
        pos = chunk_end
    if rate is None:
        raise ValueError("WAV missing fmt chunk")
    if data_size is None:
        raise ValueError("WAV missing data chunk")
    if rate <= 0:
        raise ValueError("WAV has zero byte rate")
    return data_size / rate


def _mp4_duration_from_data(data):
    moov_body = None
    for size, tag, body in _iter_boxes(data, 0, len(data)):
        if tag == b"moov":
            moov_body = body
            break
    if moov_body is None:
        raise ValueError("MP4/MOV missing moov box")
    for _size, tag, body in _iter_boxes(moov_body, 0, len(moov_body)):
        if tag == b"mvhd":
            return _mvhd_duration(body)
    raise ValueError("MP4/MOV missing mvhd box")


def _iter_boxes(data, start, end=None):
    pos = start
    limit = end if end is not None else len(data)
    while pos + 8 <= limit:
        size, tag = struct.unpack_from(">I4s", data, pos)
        tag = tag.rstrip(b"\x00")
        if size == 1:
            if pos + 16 > limit:
                return
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            body_start = pos + 16
        elif size == 0:
            size = limit - pos
            body_start = pos + 8
        else:
            body_start = pos + 8
        body_end = pos + size
        if body_end > limit:
            break
        yield (size, tag, data[body_start:body_end])
        pos = body_end


def _mvhd_duration(body):
    if not body or len(body) < 8:
        raise ValueError("mvhd box empty")
    version = body[0]
    if version == 0:
        if len(body) < 20:
            raise ValueError("mvhd v0 too short")
        timescale = struct.unpack_from(">I", body, 12)[0]
        duration = struct.unpack_from(">I", body, 16)[0]
    elif version == 1:
        if len(body) < 28:
            raise ValueError("mvhd v1 too short")
        timescale = struct.unpack_from(">I", body, 24)[0]
        duration = struct.unpack_from(">I", body, 28)[0]
    else:
        raise ValueError("mvhd unsupported version %d" % version)
    if timescale <= 0:
        raise ValueError("mvhd zero timescale")
    return duration / timescale


def _image_size(path):
    data = Path(path).read_bytes()
    if len(data) < 12:
        raise ValueError("file too small")
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if len(data) < 24:
            raise ValueError("PNG truncated")
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:6] in (b"GIF87a", b"GIF89a"):
        if len(data) < 14:
            raise ValueError("GIF truncated")
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if data[:2] == b"BM":
        if len(data) < 26:
            raise ValueError("BMP truncated")
        width = struct.unpack_from("<i", data, 18)[0]
        height = struct.unpack_from("<i", data, 22)[0]
        return abs(width), abs(height)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return _webp_size(data)
    if data[:2] == b"\xff\xd8":
        return _jpeg_size(data)
    raise ValueError("unrecognized image format at %s" % path)


def _webp_size(data):
    if len(data) < 20:
        raise ValueError("WebP truncated")
    tag = data[12:16]
    if tag == b"VP8X":
        if len(data) < 30:
            raise ValueError("VP8X truncated")
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    if tag == b"VP8L":
        if len(data) < 21:
            raise ValueError("VP8L truncated")
        v = int.from_bytes(data[17:21], "little")
        return (v & 0x3FFF) + 1, ((v >> 14) & 0x3FFF) + 1
    if tag == b"VP8 ":
        if len(data) < 22:
            raise ValueError("VP8 truncated")
        if data[16:19] != b"\x9d\x01\x2a":
            raise ValueError("VP8 signature not 0x9d 0x01 0x2a")
        width = int.from_bytes(data[18:20], "little") & 0x3FFF
        height = int.from_bytes(data[20:22], "little") & 0x3FFF
        return width, height
    raise ValueError("unsupported WebP variant: %r" % tag)


def _jpeg_size(data):
    pos = 2
    n = len(data)
    while pos + 1 < n:
        if data[pos] != 0xFF:
            pos += 1
            continue
        m = data[pos + 1]
        if m in (0x01, 0xD8, 0xD9, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7):
            pos += 2
            continue
        if pos + 2 > n:
            raise ValueError("marker truncated")
        length = struct.unpack_from(">H", data, pos + 2)[0]
        if length < 2:
            raise ValueError("bad length")
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if pos + 9 > n:
                raise ValueError("SOF marker truncated")
            height = struct.unpack_from(">H", data, pos + 5)[0]
            width = struct.unpack_from(">H", data, pos + 7)[0]
            return width, height
        pos = pos + 2 + length
    raise ValueError("no SOF marker found")


# --------------------------------------------------------------------------
# engine
# --------------------------------------------------------------------------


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


def _is_ignored_rel(rel, rules):
    r = rel.rstrip("/")
    for kind, pat in rules:
        p = pat.strip().rstrip("/")
        if not p or p == "*":
            if kind == "exclude":
                return True
            continue
        if fnmatch.fnmatch(r, p):
            return kind == "exclude"
        parts = r.split("/")
        if fnmatch.fnmatch(parts[0], p):
            return kind == "exclude"
        if len(parts) > 1 and fnmatch.fnmatch("/".join(parts[:-1]), p):
            return kind == "exclude"
        if fnmatch.fnmatch(parts[-1], p):
            return kind == "exclude"
    return False


def _is_number(value):
    try:
        float(str(value).strip())
        return True
    except Exception:
        return False


# -- activation scaffolding (always-on rule install) ───────────────────────
#
# install-rules appends a marker block to the always-on file (AGENTS.md /
# CLAUDE.md / .cursorrules). It writes OUTSIDE <workspace>/.agent/ — the one
# intentional exception to the .agent/-only write rule. No engine state is
# touched; the snippet travels inside the skill folder next to checkpoint.py.

_RULE_MARK_START = "<!-- progress-track:start -->"
_RULE_MARK_END = "<!-- progress-track:end -->"

_INSTALL_HARNESSES = {
    "opencode": {
        "project_file": "AGENTS.md",
        "global_target": (".config", "opencode", "AGENTS.md"),
        "snippet": "AGENTS.md.snippet",
        "global_hint": "~/.config/opencode/AGENTS.md",
    },
    "claude": {
        "project_file": "CLAUDE.md",
        "global_target": (".claude", "CLAUDE.md"),
        "snippet": "CLAUDE.md.snippet",
        "global_hint": "~/.claude/CLAUDE.md",
    },
    "cursor": {
        "project_file": ".cursorrules",
        "global_target": (".cursor", "rules", "progress-track.mdc"),
        "snippet": "cursorrules.snippet",
        "global_hint": "~/.cursor/rules/progress-track.mdc",
    },
}


def _install_target(harness, workspace, global_scope):
    """Absolute path of the harness's always-on file."""
    spec = _INSTALL_HARNESSES[harness]
    if global_scope:
        return Path.home() / Path(*spec["global_target"])
    return Path(workspace) / spec["project_file"]


def _load_activation_snippet(harness):
    """Read the bundled snippet file from the skill folder next to this file."""
    spec = _INSTALL_HARNESSES[harness]
    skill_dir = Path(__file__).resolve().parent
    path = skill_dir / "adapters" / spec["snippet"]
    text = path.read_text(encoding="utf-8")
    if text.count(_RULE_MARK_START) != 1 or text.count(_RULE_MARK_END) != 1:
        raise RuntimeError("snippet markers malformed in " + str(path))
    return text


def _install_rules(workspace, harness="opencode", global_scope=False):
    """Append the marker block to the harness's always-on file. Idempotent.

    Writes only the target file (and one backup next to it); never touches
    the engine's state under <workspace>/.agent/.
    """
    result = {"ok": False, "harness": harness,
              "scope": "global" if global_scope else "project",
              "target": None, "action": None,
              "backup": None, "w": []}
    spec = _INSTALL_HARNESSES.get(harness)
    if spec is None:
        result["error"] = "unknown harness: " + str(harness)
        result["w"].append(result["error"])
        return result
    try:
        snippet = _load_activation_snippet(harness)
    except Exception as e:
        result["error"] = "snippet unavailable: " + str(e)
        return result

    target = _install_target(harness, workspace, global_scope)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        result["error"] = "cannot create target directory: " + str(e)
        return result

    exists = target.is_file()
    backup_path = None
    if exists:
        try:
            backup_path = target.parent / (target.name + ".bak")
            shutil.copy2(target, backup_path)
            result["backup"] = str(backup_path)
        except Exception as e:
            result["error"] = "backup failed: " + str(e)
            return result

    existing = ""
    if exists:
        try:
            existing = target.read_text(encoding="utf-8")
        except Exception as e:
            result["error"] = "cannot read target: " + str(e)
            return result

    n_start = existing.count(_RULE_MARK_START)
    n_end = existing.count(_RULE_MARK_END)
    if n_start >= 1 or n_end >= 1:
        # a marker already exists — leave untouched
        result["ok"] = True
        result["target"] = str(target)
        result["action"] = "already_present"
        if n_start != 1 or n_end != 1 or existing.find(_RULE_MARK_START) > existing.find(_RULE_MARK_END):
            result["w"].append("markers present but unbalanced — left untouched")
        return result

    new_text = existing
    if new_text.strip() and not new_text.endswith(chr(10)):
        new_text = new_text + chr(10)
    if new_text.strip():
        new_text = new_text + chr(10)  # blank line before the marker block
    new_text = new_text + snippet

    try:
        target.write_text(new_text, encoding="utf-8")
    except Exception as e:
        result["error"] = "cannot write target: " + str(e)
        return result

    result["ok"] = True
    result["target"] = str(target)
    result["action"] = "created" if not exists else "appended"
    return result


def _detect_cycles(plan):
    id_set = {item["id"] for item in plan}
    deps = {item["id"]: set(item.get("deps") or []) for item in plan}
    visited = set()
    cycles = []
    def dfs(node, path):
        if node in visited:
            return
        if node in path:
            cycles.append(path[path.index(node):])
            return
        for d in deps.get(node, set()):
            dfs(d, path + [node])
        visited.add(node)
    for iid in id_set:
        dfs(iid, [])
    if cycles:
        return "cycle in deps: " + " -> ".join(cycles[0])
    return None


# -- migration helpers ───────────────────────────────────────────────────
#
# Migration from ANY existing progress tracking record (markdown checklists,
# markdown tables, JSON plans, plain-text markers, or arbitrary files)
# into this engine's v2 state. Deterministic, pure stdlib; unknown formats
# fall back to a best-effort line parse with a warning. Duplicates are
# renamed; unverifiable DONE steps become done_unverified.

_MIGRATE_KNOWN_FILES = (
    "TODO.md", "TODO.txt", "PROGRESS.md", "PROGRESS.txt",
    "PLAN.md", "PLAN.txt", "CHECKPOINTS.md", "CHECKPOINTS.txt",
    "docs/progress.md", "docs/plan.md",
)
_MIGRATE_SCAN_EXCLUDE = {".agent", ".git", "node_modules", "__pycache__", ".venv", "venv"}
_MIGRATE_MAX_CANDIDATES = 25
_JSON_PLAN_KEYS = ("steps", "plan", "checkpoints", "items", "checklist")
_MIGRATE_STATUS_MAP = {
    "done": "done", "complete": "done", "completed": "done", "finished": "done",
    "in_progress": "in_progress", "wip": "in_progress", "active": "in_progress",
    "pending": "pending", "todo": "pending", "not_started": "pending",
    "queued": "pending", "deferred": "pending",
    "blocked": "blocked", "on_hold": "blocked",
    "done_unverified": "done_unverified",
}


def _migrate_preview(text, max_chars=200):
    s = " ".join((text or "").split())
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 1].rstrip() + "…"


def _migrate_table_cells(line):
    cells = [c.strip() for c in line.split("|")]
    if cells and cells[0] == "":
        cells = cells[1:]
    if cells and cells[-1] == "":
        cells = cells[:-1]
    return cells


def _migrate_find_col(headers, *names):
    low = [h.lower().strip().strip("*").strip() for h in headers]
    for i, h in enumerate(low):
        if h in names:
            return i
    for i, h in enumerate(low):
        if any(n in h for n in names):
            return i
    return None


def _migrate_classify_format(text):
    """Return (format, confidence) — best effort."""
    stripped = (text or "").strip()
    if not stripped:
        return ("unknown", 0.2)
    try:
        obj = json.loads(stripped)
    except Exception:
        obj = None
    if isinstance(obj, dict):
        if any(isinstance(obj.get(k), list) and obj.get(k) for k in _JSON_PLAN_KEYS):
            return ("json_plan", 0.95)
        if obj.get("goal") or obj.get("objective") or obj.get("title"):
            return ("json_plan", 0.5)
        return ("unknown", 0.4)
    if isinstance(obj, list) and obj:
        return ("json_plan", 0.7)
    lines = stripped.splitlines()
    if any(re.match(r"^\s*[-*+]\s*\[[ xX]\]", l) for l in lines):
        return ("markdown_checklist", 0.9)
    table_lines = [l for l in lines if l.strip().startswith("|")]
    if len(table_lines) >= 2:
        headers = _migrate_table_cells(table_lines[0])
        hits = sum(1 for h in headers if h.lower().strip("*").strip() in
                    ("step", "status", "evidence", "check", "description", "task", "item", "name", "goal"))
        if hits >= 2:
            return ("markdown_table", 0.9)
        if hits == 1:
            return ("markdown_table", 0.6)
    marker_lines = [l for l in lines if re.match(
        r"^\s*(?:done|complete|completed|finished|in\s*progress|pending|todo|blocked|on\s*hold)\s*[:\-—]", l, re.I)]
    if marker_lines:
        return ("plain_text", 0.9)
    nonempty = sum(1 for l in lines if l.strip())
    if nonempty >= 2:
        return ("unknown", 0.35)
    return ("unknown", 0.2)


def _migrate_parse_checklist(text):
    steps = []
    for line in (text or "").splitlines():
        m = re.match(r"^\s*[-*+]\s*\[([ xX])\]\s*(.+?)\s*$", line)
        if not m:
            continue
        desc = m.group(2).strip()
        if not desc:
            continue
        done = m.group(1).lower() == "x"
        steps.append({"d": desc, "status": "done" if done else "pending"})
    return steps


def _migrate_parse_table(text):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip().startswith("|")]
    if len(lines) < 2:
        return []
    headers = _migrate_table_cells(lines[0])
    rows = lines[1:]
    sep = _migrate_table_cells(lines[1]) if len(lines) >= 2 else []
    if len(lines) >= 2 and sep and all(re.match(r"^:?-+:?$", h or "---") for h in sep):
        rows = lines[2:]
    steps = []
    for row in rows:
        cells = _migrate_table_cells(row)
        if not cells:
            continue
        d_idx = _migrate_find_col(headers, "step", "description", "task", "item", "name", "title", "checkpoint")
        if d_idx is None or d_idx >= len(cells):
            continue
        desc = cells[d_idx].strip()
        if not desc:
            continue
        step = {"d": desc, "status": "pending"}
        status_idx = _migrate_find_col(headers, "status", "state", "phase")
        if status_idx is not None and status_idx < len(cells):
            st = cells[status_idx].strip()
            if st:
                step["status"] = st
        e_idx = _migrate_find_col(headers, "evidence", "notes", "note", "results", "details")
        if e_idx is not None and e_idx < len(cells):
            ev = cells[e_idx].strip()
            if ev:
                step["evidence"] = ev
        deps_idx = _migrate_find_col(headers, "deps", "dependencies", "depends", "depends on")
        if deps_idx is not None and deps_idx < len(cells):
            deps = cells[deps_idx].strip()
            if deps:
                step["deps"] = [d.strip() for d in re.split(r"[,;]", deps) if d.strip()]
        rank_idx = _migrate_find_col(headers, "rank", "order")
        if rank_idx is not None and rank_idx < len(cells):
            try:
                step["rank"] = int(cells[rank_idx].strip())
            except Exception:
                pass
        effort_idx = _migrate_find_col(headers, "effort", "size")
        if effort_idx is not None and effort_idx < len(cells):
            try:
                step["effort"] = int(cells[effort_idx].strip())
            except Exception:
                pass
        steps.append(step)
    return steps


def _migrate_parse_plain(text):
    steps = []
    for line in (text or "").splitlines():
        m = re.match(r"^\s*([A-Za-z][A-Za-z\s\-]+?)\s*[:\-—]\s*(.+?)\s*$", line)
        if not m:
            continue
        desc = m.group(2).strip()
        if not desc:
            continue
        marker = m.group(1).strip().lower().replace(" ", "_").replace("-", "_")
        status = _MIGRATE_STATUS_MAP.get(marker)
        if status is None:
            continue
        steps.append({"d": desc, "status": status})
    return steps


def _migrate_parse_best_effort(text):
    steps = []
    for line in (text or "").splitlines():
        s = line.strip().lstrip("-*+ ").strip()
        s = re.sub(r"^\d+[.)]\s*", "", s)
        if not s:
            continue
        steps.append({"d": s, "status": "pending"})
    return steps


def _migrate_normalize_status(raw):
    s = str(raw or "").strip().lower().replace(" ", "_").replace("-", "_")
    return _MIGRATE_STATUS_MAP.get(s)


def _migrate_raw_evidence(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    try:
        s = json.dumps(value, ensure_ascii=False, sort_keys=True)
        return s.strip() or None
    except Exception:
        return str(value)


def _migrate_raw_deps(value):
    if value is None:
        return None
    if isinstance(value, str):
        return [p.strip() for p in re.split(r"[,;]", value) if p.strip()]
    if isinstance(value, list):
        parts = [str(x).strip() for x in value if str(x).strip()]
        return parts or None
    return None


def _migrate_normalize_json_steps(raw_list):
    steps = []
    warnings = []
    for i, item in enumerate(raw_list):
        if not isinstance(item, dict):
            warnings.append("Step %d: skipped non-object entry" % (i + 1))
            continue
        steps.append({
            "id": item.get("id"),
            "d": item.get("d") or item.get("desc") or item.get("description") or item.get("title") or item.get("name"),
            "status": item.get("status") or item.get("s") or "pending",
            "evidence": item.get("evidence") or item.get("notes") or item.get("note") or item.get("details"),
            "rank": item.get("rank"),
            "effort": item.get("effort"),
            "deps": item.get("deps") or item.get("dependencies"),
            "v": item.get("v") or item.get("verification") or item.get("check"),
        })
    return steps, warnings


def _migrate_parse_json_plan(obj):
    """→ (goal, raw steps, warnings)."""
    if isinstance(obj, dict):
        goal = obj.get("goal") or obj.get("objective") or obj.get("title")
        steps_raw = None
        for key in _JSON_PLAN_KEYS:
            v = obj.get(key)
            if isinstance(v, list) and v:
                steps_raw = v
                break
        if steps_raw is None:
            return goal, [], ["No steps found in JSON plan (looked for: steps, plan, checkpoints, items, checklist)"]
        raw_steps, w = _migrate_normalize_json_steps(steps_raw)
        return goal, raw_steps, w
    if isinstance(obj, list):
        raw_steps, w = _migrate_normalize_json_steps(obj)
        return None, raw_steps, w
    return None, [], ["Unrecognized JSON plan (expected an object with steps/plan/checkpoints, or a top-level list)"]


def _migrate_extract_goal(text):
    m = re.search(r"^#{1,6}\s*(?:goals?|objectives?|objective|summary)\s*[:\-—]?\s*(.*)$", text, re.I | re.M)
    if m:
        goal = m.group(1).strip()
        if not goal:
            tail = text[m.end():]
            lines = [l.strip() for l in tail.splitlines() if l.strip()]
            if lines:
                goal = lines[0]
        if goal:
            return goal
    m = re.search(r"(?im)^\s*(?:goal|objective|objectives?)\s*[:\-—]\s*(.+?)\s*$", text)
    if m:
        return m.group(1).strip()
    return None


def _migrate_normalize_steps(raw_steps):
    """→ (steps, completed, warnings). Steps are normalized plan items."""
    warnings = []
    seen = set()
    steps = []
    v_default_steps = []
    deps_absent_count = 0
    for i, raw in enumerate(raw_steps or []):
        if not isinstance(raw, dict):
            warnings.append("Step %d: skipped non-object entry" % (i + 1))
            continue
        desc = str(raw.get("d") or "").strip()
        if not desc:
            warnings.append("Step %d: no description, skipped" % (i + 1))
            continue
        iid = raw.get("id")
        iid = str(iid).strip() if iid is not None else ""
        if not iid:
            iid = "s%d" % (i + 1)
        if iid in seen:
            iid = "%s-%d" % (iid, i + 1)
            warnings.append("Duplicate step id — renamed to '%s'" % iid)
        seen.add(iid)
        status = _migrate_normalize_status(raw.get("status"))
        if status is None:
            warnings.append("Step '%s' has unknown status '%s', set to pending" % (iid, raw.get("status")))
            status = "pending"
        evidence = _migrate_raw_evidence(raw.get("evidence"))
        if status == "done" and not evidence:
            status = "done_unverified"
        rank = raw.get("rank")
        try:
            rank = int(rank) if rank is not None else None
        except Exception:
            rank = None
        if rank is None:
            rank = i + 1
        effort = raw.get("effort")
        try:
            effort = int(effort) if effort is not None else None
        except Exception:
            effort = None
        if effort is None:
            effort = 3
        elif not (1 <= effort <= 5):
            warnings.append("Step '%s' has invalid effort, set to 3" % iid)
            effort = 3
        v = raw.get("v")
        if isinstance(v, dict) and v.get("type") in VALID_SPEC_TYPES:
            vspec = dict(v)
        elif isinstance(v, str) and v.strip():
            vspec = {"type": "test", "cmd": v.strip(), "expect": "exit 0"}
        else:
            vspec = {"type": "artifact", "checks": ["exists"]}
            v_default_steps.append(iid)
        deps = _migrate_raw_deps(raw.get("deps"))
        if not deps:
            deps_absent_count += 1
            deps = []
        steps.append({
            "id": iid, "d": desc, "s": status, "rank": rank, "effort": effort,
            "deps": list(deps), "attempts": 0,
            "origin": "migrated", "v": vspec,
            "_evidence": evidence,
        })
    if v_default_steps:
        warnings.append("No verification spec for: %s — added default (artifact: exists)" % ", ".join(v_default_steps))
    if deps_absent_count:
        warnings.append("Could not infer dependencies, set deps=[]")
    id_set = {s["id"] for s in steps}
    for s in steps:
        unknown = [d for d in s["deps"] if d not in id_set]
        if unknown:
            s["deps"] = [d for d in s["deps"] if d in id_set]
            warnings.append("Step '%s' has unknown dependencies %s, set to []" % (s["id"], ", ".join(unknown)))
        s["deps"] = [d for d in s["deps"] if d != s["id"]]
    completed = []
    for s in steps:
        if s["s"] in ("done", "done_unverified") and s.get("_evidence"):
            completed.append({"id": s["id"], "e": s["_evidence"], "l": None, "src": "agent"})
    for s in steps:
        s.pop("_evidence", None)
    return steps, completed, warnings


def _migrate_parse(text, fallback_goal):
    """Parse a source file/text into (goal, steps, completed, warnings)."""
    warnings = []
    try:
        obj = json.loads(text)
    except Exception:
        obj = None
    goal = None
    raw_steps = []
    if isinstance(obj, dict):
        steps_json = None
        for key in _JSON_PLAN_KEYS:
            v = obj.get(key)
            if isinstance(v, list) and v:
                steps_json = v
                break
        if steps_json is not None:
            goal = obj.get("goal") or obj.get("objective") or obj.get("title")
            raw_steps, w = _migrate_normalize_json_steps(steps_json)
            warnings.extend(w)
        else:
            # JSON with no plan keys — goal only, no steps
            goal = obj.get("goal") or obj.get("objective") or obj.get("title")
            warnings.append("No steps found in JSON plan (looked for: steps, plan, checkpoints, items, checklist)")
    elif isinstance(obj, list) and obj:
        raw_steps, w = _migrate_normalize_json_steps(obj)
        warnings.extend(w)
    else:
        cl = _migrate_parse_checklist(text)
        if cl:
            raw_steps = cl
        else:
            table = _migrate_parse_table(text)
            if table:
                raw_steps = table
            else:
                plain = _migrate_parse_plain(text)
                if plain:
                    raw_steps = plain
                else:
                    raw_steps = _migrate_parse_best_effort(text)
                    warnings.append("Unknown format, used best-effort parsing")
    if not (isinstance(goal, str) and goal.strip()):
        goal = _migrate_extract_goal(text)
    if not (isinstance(goal, str) and goal.strip()):
        goal = fallback_goal
        warnings.append("No goal found, using filename as goal")
    steps, completed, w2 = _migrate_normalize_steps(raw_steps)
    warnings.extend(w2)
    return goal, steps, completed, warnings




def _migrate_strip_backup_ts(name):
    """Strip a trailing timestamp suffix from a backup name."""
    m = re.match(r"^(?P<stem>.+)\.(?P<ts>\d{4,})$", name)
    return m.group("stem") if m else name

def _migrate_unique_backup_name(existing, base):
    """Pick a unique backup name given the set of existing names."""
    if not existing or base not in existing:
        return base
    for n in range(2, 5):
        candidate = "%s.%d" % (base, n)
        if candidate not in existing:
            return candidate
    return "%s.%s" % (base, int(time.time() * 1000))


class CheckpointPlugin:
    """Runtime-state engine. All state lives in <workspace>/.agent/."""

    def __init__(self, workspace=None):
        self.workspace = self._resolve_workspace(workspace)
        self._lock_depth = 0
        self._thread_lock = threading.RLock()
        self.agent = self.workspace / ".agent"
        self.cp_file = self.agent / "cp.json"
        self.mf_file = self.agent / "mf.json"
        self.ev_file = self.agent / "ev.log"
        self.history_dir = self.agent / "history"
        self.backup_dir = self.agent / "backup"

    # -- workspace discovery ──────────────────────────────────────────────

    @staticmethod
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

    # -- locking ────────────────────────────────────────────────────────

    @contextlib.contextmanager
    def _with_lock(self, command, ttl=None):
        with self._thread_lock:
            # nested _with_lock calls reuse the outer session (no lock reacquire)
            if self._lock_depth > 0:
                yield {"acquired": True, "warning": None, "stale_broken": False, "reused": True}
                return
            self._lock_depth = 1
            lock_dir = self.agent / "lock"
            session = {"acquired": False, "warning": None, "stale_broken": False}
            try:
                self.agent.mkdir(parents=True, exist_ok=True)
                try:
                    lock_dir.mkdir(parents=False, exist_ok=False)
                    session["acquired"] = True
                    try:
                        (lock_dir / "lock.json").write_text(json.dumps({
                            "owner": _owner_id(),
                            "pid": os.getpid(),
                            "command": command,
                            "started_at": int(time.time()),
                            "heartbeat_at": int(time.time()),
                        }), encoding="utf-8")
                    except Exception:
                        pass
                except FileExistsError:
                    data = None
                    try:
                        data = json.loads((lock_dir / "lock.json").read_text(encoding="utf-8"))
                    except Exception:
                        data = None
                    effective_ttl = ttl if ttl is not None else self._effective_ttl()
                    age = None
                    if isinstance(data, dict):
                        for key in ("heartbeat_at", "started_at", "ts"):
                            val = data.get(key)
                            if isinstance(val, (int, float)):
                                age = time.time() - val
                                break
                    if age is not None:
                        stale = age > effective_ttl
                    else:
                        try:
                            age = time.time() - lock_dir.stat().st_mtime
                            stale = age > effective_ttl
                        except Exception:
                            stale = False
                        if age is None:
                            session["ambiguous"] = True
                    if stale:
                        try:
                            shutil.rmtree(lock_dir)
                        except Exception:
                            pass
                        try:
                            lock_dir.mkdir(parents=False, exist_ok=False)
                            session["acquired"] = True
                            session["stale_broken"] = True
                            session["warning"] = "stale lock broken"
                        except Exception:
                            session["acquired"] = False
                            session["warning"] = "stale lock could not be broken"
                    if not session.get("acquired"):
                        session["warning"] = "lock held by active session"
                try:
                    yield session
                finally:
                    if session.get("acquired"):
                        try:
                            shutil.rmtree(lock_dir)
                        except Exception:
                            pass
                    self._lock_depth = 0
            finally:
                self._lock_depth = 0

    def _effective_ttl(self, pol=None):
        if not isinstance(pol, dict):
            try:
                cur, _ = self._load_state()
                pol = (cur or {}).get("pol") if isinstance(cur, dict) else None
            except Exception:
                pol = None
        if not isinstance(pol, dict):
            pol = {}
        et = pol.get("exec_timeout")
        et = et if isinstance(et, (int, float)) else DEFAULT_POLICY["exec_timeout"]
        explicit = pol.get("lock_ttl")
        base = explicit if isinstance(explicit, (int, float)) and explicit > 0 else 0
        return max(900, et + 120, base)

    def _update_heartbeat(self):
        lock_dir = self.agent / "lock"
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

    # -- loaders ────────────────────────────────────────────────────────

    def _fresh_state(self, err=None):
        return {
            "v": SCHEMA, "rev": None, "g": None, "p": [], "cs": None, "c": [],
            "sp": "", "s": "", "pol": dict(DEFAULT_POLICY),
            "mf": {"ok": True}, "err": err, "fresh": True,
            "wip": None, "blockers": [], "tracked": [], "migrated": False,
        }
    def _normalize_state(self, obj):
        pol = dict(DEFAULT_POLICY)
        src = obj.get("pol")
        if isinstance(src, dict):
            for k, v in src.items():
                pol[k] = v
        p = []
        for item in obj.get("p") or []:
            if not isinstance(item, dict):
                continue
            iid = item.get("id")
            if not isinstance(iid, str) or not iid.strip():
                continue
            st = item.get("s") if isinstance(item.get("s"), str) else "pending"
            if st not in VALID_STATUSES:
                st = "pending"
            norm = {
                "id": iid.strip(),
                "d": item.get("d") if isinstance(item.get("d"), str) else "",
                "s": st,
                "rank": item.get("rank") if isinstance(item.get("rank"), int) else None,
                "effort": item.get("effort") if isinstance(item.get("effort"), int) else None,
                "deps": [str(x) for x in (item.get("deps") or []) if isinstance(x, str)] if isinstance(item.get("deps"), list) else [],
                "attempts": item.get("attempts") if isinstance(item.get("attempts"), int) else 0,
                "origin": item.get("origin") if isinstance(item.get("origin"), str) else None,
            }
            vspec = item.get("v")
            if isinstance(vspec, dict) and vspec.get("type") in VALID_SPEC_TYPES:
                norm["v"] = vspec
            p.append(norm)
        c = []
        for entry in obj.get("c") or []:
            if not isinstance(entry, dict):
                continue
            iid = entry.get("id")
            if not isinstance(iid, str) or not iid:
                continue
            c.append({
                "id": iid,
                "e": entry.get("e") if isinstance(entry.get("e"), str) else "",
                "l": entry.get("l") if isinstance(entry.get("l"), str) else None,
                "src": entry.get("src") if isinstance(entry.get("src"), str) else "agent",
            })
        wip = obj.get("wip") if isinstance(obj.get("wip"), dict) else None
        blockers = []
        for b in obj.get("blockers") or []:
            if isinstance(b, dict) and isinstance(b.get("id"), str) and b.get("id"):
                blockers.append({
                    "id": b["id"],
                    "reason": b.get("reason") if isinstance(b.get("reason"), str) else "",
                    "since": b.get("since") if isinstance(b.get("since"), (int, float)) else None,
                })
        tracked = [str(t) for t in (obj.get("tracked") or []) if isinstance(t, str)] if isinstance(obj.get("tracked"), list) else []
        return {
            "v": obj.get("v", SCHEMA),
            "rev": obj.get("rev") if isinstance(obj.get("rev"), int) else None,
            "g": obj.get("g") if isinstance(obj.get("g"), str) else None,
            "p": p,
            "cs": obj.get("cs") if isinstance(obj.get("cs"), str) else None,
            "c": c,
            "sp": obj.get("sp") if isinstance(obj.get("sp"), str) else "",
            "s": obj.get("s") if isinstance(obj.get("s"), str) else "",
            "pol": pol,
            "mf": {"ok": True},
            "err": None,
            "fresh": False,
            "wip": wip,
            "blockers": blockers,
            "tracked": tracked,
            "migrated": bool(obj.get("migrated")),
        }

    def _cas_error(self, base_rev, cur_rev):
        if base_rev is None:
            return None
        if cur_rev is not None and cur_rev != base_rev:
            return {"ok": False, "err": "conflict",
                    "current_rev": cur_rev, "your_rev": base_rev,
                    "workspace": str(self.workspace)}
        return None

    def _migrate_v1(self, raw):
        try:
            backup_name = "cp-v1-%s.json" % _now_ts()
            _atomic_write_json(self.backup_dir / backup_name, {
                "ts": int(time.time()), "cp": raw,
            })
        except Exception:
            pass
        plan = [dict(x) for x in (raw.get("p") or []) if isinstance(x, dict)]
        engine_steps = self._evidence_steps()
        user_steps = self._user_evidence_steps()
        for i, item in enumerate(plan):
            if item.get("s") == "done" and item.get("id") not in engine_steps and item.get("id") not in user_steps:
                item["s"] = "done_unverified"
            if "rank" not in item or item["rank"] is None:
                item["rank"] = i + 1
            if "effort" not in item or item["effort"] is None:
                item["effort"] = 3
            if "deps" not in item or item["deps"] is None:
                item["deps"] = []
            if "attempts" not in item or item["attempts"] is None:
                item["attempts"] = 0
            if "origin" not in item:
                item["origin"] = None
        completed = []
        for entry in raw.get("c") or []:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                continue
            completed.append({
                "id": entry["id"],
                "e": entry.get("e") if isinstance(entry.get("e"), str) else "",
                "l": entry.get("l") if isinstance(entry.get("l"), str) else None,
                "src": entry.get("src") if isinstance(entry.get("src"), str) else "agent",
            })
        pol = dict(DEFAULT_POLICY)
        src_pol = raw.get("pol")
        if isinstance(src_pol, dict):
            for k, v in src_pol.items():
                pol[k] = v
        return {
            "v": SCHEMA,
            "rev": raw.get("rev") if isinstance(raw.get("rev"), int) and raw.get("rev") > 0 else 1,
            "g": raw.get("g") if isinstance(raw.get("g"), str) else None,
            "p": plan,
            "cs": raw.get("cs") if isinstance(raw.get("cs"), str) else None,
            "c": completed,
            "sp": raw.get("sp") if isinstance(raw.get("sp"), str) else "",
            "s": raw.get("s") if isinstance(raw.get("s"), str) else "",
            "pol": pol,
            "mf": {"ok": True},
            "err": None,
            "fresh": False,
            "wip": None,
            "blockers": [],
            "tracked": [],
            "migrated": True,
        }

    def _load_state(self):
        if not self.cp_file.exists():
            return self._fresh_state(), "missing"
        obj, err = _load_json(self.cp_file)
        if err is not None:
            return self._fresh_state(err), "corrupt"
        if not isinstance(obj, dict) or obj.get("v") is None:
            return self._fresh_state("cp.json missing 'v'"), "corrupt"
        if not isinstance(obj.get("v"), int):
            return self._fresh_state("cp.json has invalid 'v'"), "corrupt"
        if obj.get("v") == 1:
            migrated = self._migrate_v1(obj)
            self._write_cp(migrated)
            return migrated, "ok"
        state = self._normalize_state(obj)
        return state, "ok"

    def _load_manifest(self):
        obj, err = _load_json(self.mf_file)
        if err is not None or not isinstance(obj, dict):
            return {}, err or "manifest missing"
        out = {}
        for k, v in obj.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            out[k] = self._normalize_manifest_entry(v)
        return out, None

    def _normalize_manifest_entry(self, v):
        # new format (with type)
        t = v.get("type")
        if t in ("file", "directory"):
            return {
                "type": t,
                "exists": bool(v.get("exists", True)),
                "mtime_ns": v.get("mtime_ns") if isinstance(v.get("mtime_ns"), int) else None,
                "size": v.get("size") if isinstance(v.get("size"), int) else None,
                "hash": v.get("hash") if isinstance(v.get("hash"), str) else None,
                "mode": v.get("mode") if isinstance(v.get("mode"), str) else "full",
            }
        # legacy format: {s, m, h, mode} — no type field; default to file
        m = v.get("m")
        return {
            "type": "file",
            "exists": True,
            "mtime_ns": int(m * 1e9) if isinstance(m, (int, float)) else None,
            "size": v.get("s") if isinstance(v.get("s"), int) else None,
            "hash": v.get("h") if isinstance(v.get("h"), str) else None,
            "mode": v.get("mode") if isinstance(v.get("mode"), str) else "full",
        }

    # -- manifest helpers ──────────────────────────────────────────────

    def _ignore_rules(self):
        rules = []
        for pat in DEFAULT_IGNORERS:
            rules.append(("exclude", pat))
        gi = self.workspace / ".gitignore"
        text = _read_text(gi)
        if text:
            for line in text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("!"):
                    rules.append(("include", line[1:].lstrip()))
                else:
                    rules.append(("exclude", line))
        return rules

    def _is_ignored(self, rel):
        rules = self._ignore_rules()
        r = rel.rstrip("/")
        for kind, pat in rules:
            p = pat.strip().rstrip("/")
            if not p or p == "*":
                if kind == "exclude":
                    return True
                continue
            if fnmatch.fnmatch(r, p):
                return kind == "exclude"
            parts = r.split("/")
            if fnmatch.fnmatch(parts[0], p):
                return kind == "exclude"
            if len(parts) > 1 and fnmatch.fnmatch("/".join(parts[:-1]), p):
                return kind == "exclude"
            if fnmatch.fnmatch(parts[-1], p):
                return kind == "exclude"
        return False

    def _walk_files(self):
        files = []
        for root, dirs, names in os.walk(self.workspace):
            dirs[:] = [d for d in dirs if d not in (".agent", ".git")]
            root_rel = Path(root).relative_to(self.workspace)
            if str(root_rel) != "." and self._is_ignored(root_rel.as_posix()):
                continue
            parts = [str(p) for p in root_rel.parts] if str(root_rel) != "." else []
            for n in dirs:
                rel = Path(*parts, n).as_posix() if parts else Path(n).as_posix()
                if not self._is_ignored(rel):
                    files.append(rel)
            for n in names:
                full = Path(root) / n
                if not full.is_file() and not full.is_symlink():
                    continue
                rel = Path(*parts, n).as_posix() if parts else Path(n).as_posix()
                if not self._is_ignored(rel):
                    files.append(rel)
        return sorted(files)

    def _workspace_files(self, state=None):
        pol = (state or {}).get("pol")
        scope = (pol or {}).get("manifest", "scoped") if isinstance(pol, dict) else "scoped"
        if scope == "all":
            return self._walk_files()
        paths = set()
        for item in (state or {}).get("p") or []:
            v = item.get("v")
            if isinstance(v, dict) and isinstance(v.get("paths"), list):
                for p in v["paths"]:
                    if isinstance(p, str) and p:
                        paths.add(p)
        wip = (state or {}).get("wip")
        if isinstance(wip, dict):
            for p in wip.get("paths") or []:
                if isinstance(p, str) and p:
                    paths.add(p)
        for p in (state or {}).get("tracked") or []:
            if isinstance(p, str) and p:
                paths.add(p)
        return sorted(p for p in paths if not self._is_ignored(p))

    def _hash_file(self, path, deep=False, policy=None):
        policy = policy or DEFAULT_POLICY
        big = (policy or {}).get("big_file_mb", DEFAULT_POLICY["big_file_mb"])
        if Path(path).is_dir():
            return None, "full"
        size = os.path.getsize(path)
        if not deep and size > big * 1024 * 1024:
            return _hash_sampled(path), "sampled"
        return _hash_full(path), "full"

    def _build_manifest(self, state=None, store=None, deep=False, policy=None):
        store = store if store is not None else {}
        policy = policy or (state or {}).get("pol") or DEFAULT_POLICY
        entries = {}
        warnings = []
        files = self._workspace_files(state=state)
        scope = (policy or {}).get("manifest", "scoped") if isinstance(policy, dict) else "scoped"
        if scope == "scoped" and not files:
            warnings.append("no declared paths; nothing tracked")
        for rel in files:
            full = self.workspace / rel
            try:
                st = full.stat()
            except Exception:
                prev = store.get(rel)
                entries[rel] = {
                    "type": (prev or {}).get("type") or "file",
                    "exists": False,
                    "mtime_ns": None,
                    "size": None,
                    "hash": None,
                    "mode": "full",
                }
                warnings.append("Unreadable: " + rel)
                continue
            ns = int(st.st_mtime * 1e9)
            if full.is_dir():
                prev = store.get(rel)
                reuse = prev is not None and prev.get("exists") is not False and prev.get("mtime_ns") == ns
                entries[rel] = {
                    "type": "directory", "exists": True, "mtime_ns": ns,
                    "size": None, "hash": None, "mode": "full",
                }
                if prev is not None and not reuse:
                    warnings.append("Changed: " + rel)
                continue
            prev = store.get(rel)
            reuse = (prev is not None and prev.get("exists") is not False
                     and prev.get("size") == st.st_size and prev.get("mtime_ns") == ns
                     and prev.get("hash"))
            if reuse:
                if prev.get("mode") == "legacy":
                    h = _hash_full(full)
                    entries[rel] = {"type": "file", "exists": True, "mtime_ns": ns, "size": st.st_size, "hash": h, "mode": "full"}
                    continue
                if not deep and prev.get("mode") == "sampled":
                    entries[rel] = {"type": "file", "exists": True, "mtime_ns": ns, "size": st.st_size, "hash": prev.get("hash"), "mode": "sampled"}
                    continue
                entries[rel] = {"type": "file", "exists": True, "mtime_ns": ns, "size": st.st_size, "hash": prev.get("hash"), "mode": "full"}
                continue
            try:
                h, mode = self._hash_file(full, deep=deep, policy=policy)
            except Exception:
                warnings.append("Unreadable: " + rel)
                entries[rel] = {"type": "file", "exists": True, "mtime_ns": ns, "size": st.st_size, "hash": None, "mode": "full"}
                continue
            entries[rel] = {"type": "file", "exists": True, "mtime_ns": ns, "size": st.st_size, "hash": h, "mode": mode}
            if prev is not None:
                warnings.append("Changed: " + rel)
        for rel in store:
            if rel in entries:
                continue
            if not (self.workspace / rel).is_file() and not (self.workspace / rel).is_dir():
                prev = store[rel]
                entries[rel] = {
                    "type": prev.get("type") if isinstance(prev, dict) and prev.get("type") in ("file", "directory") else "file",
                    "exists": False,
                    "mtime_ns": None,
                    "size": None,
                    "hash": None,
                    "mode": "full",
                }
                warnings.append("Missing: " + rel)
        return entries, warnings

    def _write_cp(self, state):
        _atomic_write_json(self.cp_file, state)

    def _snapshot_history(self, state):
        try:
            self.history_dir.mkdir(parents=True, exist_ok=True)
            name = "%d.json" % int(time.time() * 1000)
            try:
                store = self._load_manifest()[0] or {}
            except Exception:
                store = {}
            ev_seq = 0
            ev_hash = None
            try:
                text = self.ev_file.read_text(encoding="utf-8")
                lines = [l for l in text.splitlines() if l.strip()]
                for line in lines:
                    entry = _parse_line(line)
                    if entry is not None and isinstance(entry.get("seq"), int):
                        ev_seq = max(ev_seq, entry["seq"])
                ev_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            except Exception:
                ev_hash = None
            _atomic_write_json(self.history_dir / name, {
                "ts": int(time.time()),
                "cp": state,
                "schema": SCHEMA,
                "rev": state.get("rev") if isinstance(state, dict) else None,
                "ev_seq": ev_seq,
                "ev_hash": ev_hash,
                "mf": store if store else None,
            })
            snaps = sorted(self.history_dir.glob("*.json"), key=lambda p: p.name)
            for old in snaps[:-MAX_HISTORY]:
                try:
                    old.unlink()
                except Exception:
                    pass
        except Exception:
            pass

    def _next_seq(self):
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return 1
        n = len([l for l in text.splitlines() if l.strip()])
        return n + 1

    def _chain_prev(self, pol):
        """Return the full stored hash of the last evidence entry (or GENESIS)."""
        if not (pol or {}).get("hash_chain"):
            return None
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return GENESIS
        lines = [l for l in text.splitlines() if l.strip()]
        if not lines:
            return GENESIS
        entry = _parse_line(lines[-1])
        if isinstance(entry, dict):
            data = entry.get("data")
            chain = data.get("chain") if isinstance(data, dict) else None
            if isinstance(chain, dict) and isinstance(chain.get("hash"), str) and len(chain["hash"]) == 64:
                return chain["hash"]
        return GENESIS

    def _canonical_entry(self, seq, ts, step, etype, src, data):
        payload = dict(data) if isinstance(data, dict) else {"data": data}
        payload.pop("chain", None)
        canonical = {"seq": seq, "ts": ts, "step": step, "type": etype, "src": src, "data": payload}
        return json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def _chain_hash(self, prev_hash, seq, ts, step, etype, src, data):
        canonical = self._canonical_entry(seq, ts, step, etype, src, data)
        return hashlib.sha256((prev_hash + canonical).encode("utf-8")).hexdigest()

    def _append_evidence(self, step_id, etype, data, src="agent", policy=None, chain_prev=None):
        seq = self._next_seq()
        payload = data if isinstance(data, dict) else {"data": data}
        payload, was_redacted = _redact_payload(payload)
        if was_redacted and "redacted" not in payload:
            payload["redacted"] = True
        max_bytes = (policy or DEFAULT_POLICY).get("ev_output_bytes", 4096) if policy else 4096
        if max_bytes and isinstance(payload, dict):
            approx = len(json.dumps(payload, ensure_ascii=False))
            if approx > max_bytes:
                payload = {"_note": "payload truncated to fit %d bytes" % max_bytes, "data": payload}
        ts = int(time.time())
        if chain_prev is not None and "chain" not in payload:
            raw_payload = payload
            hashed = self._chain_hash(chain_prev, seq, ts, str(step_id), str(etype), str(src), raw_payload)
            payload = dict(payload)
            payload["chain"] = {"prev": chain_prev, "hash": hashed}
        line = "[%d][%d] %s %s %s " % (seq, ts, str(step_id), str(etype), str(src)) + json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        try:
            self.ev_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.ev_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        return seq


    def _evidence_refs(self, step_ids=None):
        refs = {}
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return refs
        for line in text.splitlines():
            if not line.strip():
                continue
            entry = _parse_line(line)
            if entry is None:
                continue
            sid = entry.get("step")
            if not isinstance(sid, str):
                continue
            if step_ids is not None and sid not in step_ids:
                continue
            seq = entry.get("seq") or 0
            if seq <= 0:
                continue
            refs.setdefault(sid, []).append(seq)
        out = {}
        for sid, seqs in refs.items():
            first, last = seqs[0], seqs[-1]
            out[sid] = "ev:%d" % first if first == last else "ev:%d-%d" % (first, last)
        return out

    def _evidence_steps(self):
        out = set()
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return out
        for line in text.splitlines():
            if not line.strip():
                continue
            entry = _parse_line(line)
            if entry is None:
                continue
            if entry.get("src") == "engine":
                out.add(entry.get("step"))
        return out

    def _user_evidence_steps(self):
        out = set()
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return out
        for line in text.splitlines():
            if not line.strip():
                continue
            entry = _parse_line(line)
            if entry is None:
                continue
            if entry.get("src") == "user":
                out.add(entry.get("step"))
        return out

    def _validate_policy(self, pol):
        merged = dict(DEFAULT_POLICY)
        if isinstance(pol, dict):
            for k, v in pol.items():
                merged[k] = v
        if not isinstance(merged.get("stop_on"), list):
            merged["stop_on"] = list(DEFAULT_POLICY["stop_on"])
        if not isinstance(merged.get("quality_gates"), list):
            merged["quality_gates"] = []
        return merged

    def _validate_plan(self, plan):
        if not isinstance(plan, list) or not plan:
            return "plan must be a non-empty list"
        ids = set()
        for item in plan:
            if not isinstance(item, dict):
                return "plan items must be objects"
            iid = item.get("id")
            if not isinstance(iid, str) or not iid.strip():
                return "plan item missing id"
            iid = iid.strip()
            if iid in ids:
                return "duplicate plan id: %s" % iid
            ids.add(iid)
            if not isinstance(item.get("d"), str) or not item["d"].strip():
                return "plan item %s missing description" % iid
            st = item.get("s", "pending")
            if st not in VALID_STATUSES:
                return "plan item %s has invalid status: %s" % (iid, st)
            vspec = item.get("v")
            if vspec is not None and (not isinstance(vspec, dict) or vspec.get("type") not in VALID_SPEC_TYPES):
                return "plan item %s has invalid verification spec" % iid
            deps = item.get("deps")
            if deps is not None:
                if not isinstance(deps, list):
                    return "plan item %s has invalid deps" % iid
                for d in deps:
                    if not isinstance(d, str) or not d.strip():
                        return "plan item %s has invalid dep %r" % (iid, d)
            rank = item.get("rank")
            if rank is not None and not isinstance(rank, int):
                return "plan item %s has invalid rank" % iid
            effort = item.get("effort")
            if effort is not None and (not isinstance(effort, int) or not (1 <= effort <= 5)):
                return "plan item %s has invalid effort (1-5)" % iid
        all_ids = {item["id"] for item in plan}
        for item in plan:
            for d in item.get("deps") or []:
                if d not in all_ids:
                    return "plan item %s depends on unknown step: %s" % (item["id"], d)
        return _detect_cycles(plan)

    def _next_step(self, plan):
        for item in plan or []:
            if isinstance(item, dict) and item.get("s") != "done":
                return item["id"]
        return None

    def _exec_permitted(self, pol, allow_exec, step=None, confirm_migrated=False):
        if not (pol or {}).get("allow_exec"):
            return False
        if not allow_exec:
            return False
        if step is not None:
            origin = (step or {}).get("origin")
            if origin == "migrated" and not confirm_migrated:
                return False
        return True

    # -- 1. init ────────────────────────────────────────────────────────

    def init(self, goal=None, plan=None, policy=None, migrate_from=None, force=False, allow_exec=False):
        with self._with_lock("init") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._init_body(goal=goal, plan=plan, policy=policy,
                                   migrate_from=migrate_from, force=force, allow_exec=allow_exec)

    def _init_body(self, goal=None, plan=None, policy=None, migrate_from=None, force=False, allow_exec=False):
        warnings = []
        cur, kind = self._load_state()

        if self.cp_file.exists() and not force:
            if kind == "ok":
                return {"ok": True, "already_initialized": True, "state": self.load()}
            warnings.append("corrupt cp.json; reinitializing")

        _ensure_dirs(self.agent)

        if migrate_from:
            src = Path(migrate_from)
            if not src.is_absolute():
                src = (self.workspace / src).resolve()
            try:
                if src.is_file():
                    dest = self.backup_dir / (src.name + "." + str(int(time.time())))
                    shutil.copy2(src, dest)
                elif src.is_dir():
                    dest = self.backup_dir / (src.name + "." + str(int(time.time())))
                    shutil.copytree(src, dest)
                else:
                    warnings.append("migrate-from path not found: " + str(migrate_from))
            except Exception as e:
                warnings.append("migration backup failed: %s" % e)

        old_records = self._find_old_records()
        git = _git_available(self.workspace)
        report = {
            "ok": True, "git": git, "old_records": old_records,
            "existing_cp": self.cp_file.exists(),
            "workspace": str(self.workspace),
            "next_action": None,
        }

        pol = self._validate_policy(policy) if policy is not None else None

        if plan is None:
            empty = self._fresh_state()
            if isinstance(goal, str) and goal.strip():
                empty["g"] = goal.strip()
            empty["pol"] = pol or dict(DEFAULT_POLICY)
            empty["v"] = SCHEMA
            self._write_cp(empty)
            report["next_action"] = "migrate" if old_records else "baseline"
            report["workspace"] = str(self.workspace)
            self._write_env_json()
            self._ensure_gitignore_agent()
            return {**report, "migration_warnings": warnings, "already_initialized": False}

        plan_list = plan if isinstance(plan, list) else []
        err = self._validate_plan(plan_list)
        if err:
            return {"ok": False, "error": err, "workspace": str(self.workspace)}
        if not isinstance(goal, str) or not goal.strip():
            return {"ok": False, "error": "goal is required when plan is provided", "workspace": str(self.workspace)}

        pol = pol or dict(DEFAULT_POLICY)
        if allow_exec:
            pol["allow_exec"] = True

        if not any(isinstance(x, dict) and x.get("rank") is not None for x in plan_list):
            for i, item in enumerate(plan_list):
                if item.get("rank") is None:
                    item["rank"] = i + 1
        for item in plan_list:
            if item.get("effort") is None:
                item["effort"] = 3
            if item.get("deps") is None:
                item["deps"] = []
            if item.get("origin") is None:
                item["origin"] = "migrated" if migrate_from else None

        first_not_done = self._next_step(plan_list)
        state = {
            "v": SCHEMA, "rev": 1, "g": goal.strip(), "p": plan_list,
            "cs": first_not_done, "c": [], "sp": "", "s": "",
            "pol": pol,
            "mf": {"ok": True},
            "fresh": False, "err": None, "wip": None, "blockers": [],
            "tracked": [],
            "migrated": bool(migrate_from),
        }
        entries, mf_warnings = self._build_manifest(state=state, deep=False, policy=pol)
        state["mf"] = {"ok": not mf_warnings} if not mf_warnings else {"w": mf_warnings}
        self._write_cp(state)
        _atomic_write_json(self.mf_file, entries)
        self._append_evidence("init", "bootstrap",
                               {"goal": goal.strip(), "plan_count": len(plan_list)},
                               src="agent", policy=pol, chain_prev=self._chain_prev(pol))
        self._snapshot_history(state)
        self._write_env_json()
        self._ensure_gitignore_agent()

        return {
            "ok": True, "already_initialized": False, "workspace": str(self.workspace),
            "goal": goal.strip(), "plan": plan_list, "policy": pol,
            "next_action": first_not_done, "git": git,
            "files_tracked": len(entries),
            "w": (warnings + mf_warnings) if (warnings or mf_warnings) else None,
        }

    def _find_old_records(self):
        found = []
        ws = self.workspace
        for rel in OLD_RECORDS:
            p = ws / rel
            if p.is_file():
                found.append(rel)
        docs_dir = ws / "docs"
        if docs_dir.is_dir():
            for p in sorted(docs_dir.rglob("*.md")):
                rel = p.relative_to(ws).as_posix()
                if rel in found:
                    continue
                text = _read_text(p) or ""
                low = text.lower()
                if "checkpoint" in low or "progress" in low:
                    found.append(rel)
        return found

    # -- migrate ────────────────────────────────────────────────────────

    def _migrate_scan_candidates(self):
        ws = self.workspace
        found = []
        seen = set()
        for rel in _MIGRATE_KNOWN_FILES:
            p = ws / rel
            if p.is_file() and rel not in seen:
                seen.add(rel)
                found.append(rel)
        for pattern in ("*.md", "*.txt", "*.json"):
            for p in sorted(ws.rglob(pattern)):
                try:
                    rel = p.relative_to(ws).as_posix()
                except Exception:
                    continue
                if rel in seen:
                    continue
                parts = rel.split("/")
                if any(part in _MIGRATE_SCAN_EXCLUDE for part in parts):
                    continue
                text = _read_text(p)
                if text is None:
                    continue
                fmt, _conf = _migrate_classify_format(text)
                seen.add(rel)
                found.append(rel)
        return found

    def migrate_detect(self):
        """Scan the workspace for candidate progress tracking files."""
        candidates = []
        for rel in self._migrate_scan_candidates():
            text = _read_text(self.workspace / rel)
            if text is None:
                continue
            fmt, conf = _migrate_classify_format(text)
            candidates.append({
                "path": rel, "format": fmt, "confidence": conf,
                "preview": _migrate_preview(text),
            })
        candidates.sort(key=lambda c: (-c["confidence"], c["path"]))
        return {
            "ok": True,
            "workspace": str(self.workspace),
            "count": len(candidates),
            "candidates": candidates[:_MIGRATE_MAX_CANDIDATES],
        }

    def _load_backup_manifest(self):
        try:
            obj = json.loads((self.backup_dir / "migrations.json").read_text(encoding="utf-8"))
        except Exception:
            return []
        return obj if isinstance(obj, list) else []

    def migrate_list_backups(self):
        """List migration backups with original location and creation time."""
        backups = []
        manifest = self._load_backup_manifest()
        by_name = {e.get("backup"): e for e in manifest if isinstance(e, dict)}
        if self.backup_dir.is_dir():
            for p in sorted(self.backup_dir.iterdir()):
                if not p.is_file() or p.name == "migrations.json":
                    continue
                entry = by_name.get(p.name)
                if entry:
                    original = entry.get("original")
                    migrated_at = entry.get("migrated_at")
                else:
                    original = _migrate_strip_backup_ts(p.name)
                    migrated_at = int(p.stat().st_mtime)
                backups.append({
                    "original": original,
                    "migrated_at": migrated_at,
                    "backup_path": str(p),
                })
        return {"ok": True, "workspace": str(self.workspace),
                "count": len(backups), "backups": backups}

    def _migrate_resolve_target(self, to):
        if to is None:
            return self.cp_file
        t = Path(to)
        if not t.is_absolute():
            t = (self.workspace / to).resolve()
        return t

    def migrate_from(self, source=None, to=None, dry_run=False, force=False, stdin_mode=False):
        """Migrate a source record into this engine's v2 state."""
        src_label = None
        src_abs = None
        text = None
        if stdin_mode:
            text = _read_stdin()
            src_label = "<stdin>"
            fallback_goal = "stdin"
        else:
            if not source:
                return {"ok": False, "error": "--from is required (or --stdin)",
                        "workspace": str(self.workspace)}
            src = Path(source)
            if not src.is_absolute():
                src = (self.workspace / source).resolve()
            if not src.is_file():
                return {"ok": False, "error": "source not found: " + str(source),
                        "workspace": str(self.workspace)}
            text = _read_text(src)
            if text is None:
                return {"ok": False, "error": "source is not a readable file: " + str(source),
                        "workspace": str(self.workspace)}
            try:
                rel_label = src.relative_to(self.workspace).as_posix()
            except Exception:
                rel_label = str(src)
            src_label = rel_label
            src_abs = src
            fallback_goal = Path(rel_label).stem
        goal, steps, completed, warnings = _migrate_parse(text, fallback_goal)
        if not steps:
            warnings.append("No steps found")
            return {"ok": False, "error": "no steps found in source",
                    "warnings": warnings, "workspace": str(self.workspace)}
        if dry_run:
            return {
                "ok": True, "dry_run": True,
                "workspace": str(self.workspace),
                "goal": goal,
                "plan": {"goal": goal, "steps": steps},
                "warnings": warnings,
            }
        with self._with_lock("migrate") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session",
                        "workspace": str(self.workspace)}
            if self.cp_file.exists() and not force:
                return {
                    "ok": True, "already_initialized": True,
                    "state": self.load(),
                    "warnings": warnings,
                    "workspace": str(self.workspace),
                    "note": "existing state; pass --force to overwrite",
                }
            if self.cp_file.exists() and force:
                try:
                    cur, _kind = self._load_state()
                    _atomic_write_json(self.backup_dir / ("cp-overwrite-%s.json" % int(time.time())), cur)
                except Exception:
                    pass
            cp_target = self._migrate_resolve_target(to)
            mf_target = cp_target.parent / "mf.json"
            _ensure_dirs(self.agent)
            try:
                existing = {f.name for f in self.backup_dir.iterdir()} if self.backup_dir.exists() else set()
                if stdin_mode:
                    backup_name = _migrate_unique_backup_name(existing, "stdin.txt.%s" % int(time.time()))
                    (self.backup_dir / backup_name).write_text(text, encoding="utf-8")
                else:
                    backup_name = _migrate_unique_backup_name(existing, "%s.%s" % (src_abs.name, int(time.time())))
                    shutil.copy2(src_abs, self.backup_dir / backup_name)
            except Exception as e:
                warnings.append("migration backup failed: %s" % e)
                backup_name = None
            migrated_at = int(time.time())
            try:
                manifest = self._load_backup_manifest()
                manifest.append({
                    "backup": backup_name, "original": src_label,
                    "migrated_at": migrated_at,
                })
                _atomic_write_json(self.backup_dir / "migrations.json", manifest)
            except Exception as e:
                warnings.append("migration manifest failed: %s" % e)
            pol = dict(DEFAULT_POLICY)
            state = {
                "v": SCHEMA, "rev": 1, "g": goal, "p": steps,
                "cs": self._next_step(steps), "c": completed,
                "sp": "", "s": "",
                "pol": pol,
                "mf": {"ok": True}, "err": None, "fresh": False,
                "wip": None, "blockers": [], "tracked": [],
                "migrated": True,
            }
            try:
                entries, mf_warnings = self._build_manifest(state=state, deep=False, policy=pol)
            except Exception as e:
                warnings.append("manifest failed: %s" % e)
                entries = {}
                mf_warnings = ["manifest failed: %s" % e]
            warnings.extend(mf_warnings)
            state["mf"] = {"ok": not mf_warnings} if not mf_warnings else {"w": mf_warnings}
            try:
                cp_target.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write_json(mf_target, entries)
                _atomic_write_json(cp_target, state)
            except Exception as e:
                return {"ok": False, "error": "failed to write state: %s" % e,
                        "workspace": str(self.workspace)}
            self._write_env_json()
            self._ensure_gitignore_agent()
            self._snapshot_history(state)
            try:
                self._append_evidence("migration", "migration", {
                    "from": src_label, "steps": len(steps),
                    "warnings": len(warnings),
                }, src="migration", policy=pol, chain_prev=self._chain_prev(pol))
            except Exception:
                pass
            return {
                "ok": True,
                "workspace": str(self.workspace),
                "goal": goal,
                "migrated_steps": len(steps),
                "next_action": state.get("cs"),
                "warnings": warnings if warnings else [],
                "backup": backup_name,
            }

    def migrate_restore(self, backup):
        """Restore the original file content from a backup."""
        if not backup:
            return {"ok": False, "error": "--restore requires a backup name or path",
                    "workspace": str(self.workspace)}
        resolved = None
        candidates = [Path(backup)]
        if not Path(backup).is_absolute():
            candidates.append(self.backup_dir / backup)
        for c in candidates:
            if c.is_file():
                resolved = c
                break
        if resolved is None:
            return {"ok": False, "error": "unknown backup: " + str(backup),
                    "workspace": str(self.workspace)}
        with self._with_lock("migrate-restore") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session",
                        "workspace": str(self.workspace)}
            manifest = self._load_backup_manifest()
            entry = None
            for e in manifest:
                if isinstance(e, dict) and e.get("backup") == resolved.name:
                    entry = e
                    break
            original = entry.get("original") if entry else None
            if not original or original == "<stdin>":
                original = "stdin.md"
            target = Path(original)
            if not target.is_absolute():
                target = (self.workspace / original).resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(resolved, target)
            except Exception as e:
                return {"ok": False, "error": "restore failed: %s" % e,
                        "workspace": str(self.workspace)}
            return {"ok": True, "workspace": str(self.workspace),
                    "restored_path": str(target), "backup": resolved.name}

    def _write_env_json(self):
        try:
            exe = sys.executable
            ver = ".".join(map(str, sys.version_info[:2]))
            engine_path = str(Path(__file__).resolve())
            _atomic_write_json(self.agent / "env.json", {
                "python": exe, "python_version": ver,
                "platform": sys.platform,
                "engine": engine_path,
                "skills_layout": str(Path(__file__).resolve().parent.name),
                "ts": int(time.time()),
            })
        except Exception:
            pass

    def _ensure_gitignore_agent(self):
        try:
            p = self.agent / ".gitignore"
            if not p.exists():
                p.write_text("*\n", encoding="utf-8")
        except Exception:
            pass

    # -- 2. load ────────────────────────────────────────────────────────

    def _apply_cap(self, out, cap):
        warnings = []
        out = dict(out)
        while True:
            text = json.dumps(out, ensure_ascii=False, sort_keys=True)
            if len(text) <= cap:
                if warnings:
                    out["w"] = (out.get("w") or []) + warnings
                return out
            # drop completed summaries oldest-first
            c = out.get("c") or []
            if len(c) > 2:
                dropped = c[:-2]
                out["c"] = c[-2:]
                out["c_more"] = len(dropped) + (out.get("c_more") or 0)
                warnings.append("completed summaries dropped to respect %d-char cap" % cap)
                continue
            if out.get("sp") and len(str(out.get("sp"))) > 80:
                out["sp"] = str(out["sp"])[:80] + "…"
                warnings.append("note truncated to respect %d-char cap" % cap)
                continue
            if out.get("s") and len(str(out.get("s"))) > 80:
                out["s"] = str(out["s"])[:80] + "…"
                warnings.append("summary truncated to respect %d-char cap" % cap)
                continue
            # final: drop the plan descriptions if still over cap
            p = out.get("p") or []
            if len(p) > 4:
                out["p"] = p[:4]
                out["plan_more"] = len(p) - 4
                warnings.append("plan truncated to respect %d-char cap" % cap)
                continue
            out["w"] = (out.get("w") or []) + ["max context cap reached — output truncated"]
            return out

    def load(self, full=False):
        state, kind = self._load_state()
        warnings = []

        if kind == "corrupt":
            self._preserve_corrupted()

        store, mf_err = self._load_manifest()
        warnings.extend(self._manifest_warnings(store))

        out = dict(state)
        out["plan_status"] = self._plan_status(out)
        if out.get("c"):
            refs = self._evidence_refs({c["id"] for c in out["c"]})
            for entry in out["c"]:
                entry["l"] = refs.get(entry["id"])
        out["pol"] = dict(state.get("pol") or DEFAULT_POLICY)
        out["mf"] = {"w": warnings} if warnings else {"ok": True}
        out["workspace"] = str(self.workspace)
        cap = (out.get("pol") or DEFAULT_POLICY).get("max_context_chars", 2000) if not full else None
        if cap:
            out = self._apply_cap(out, cap)
        if kind == "missing":
            out["err"] = None
            out["fresh"] = True
        elif kind == "corrupt":
            out["err"] = "corrupt cp.json; using fresh template"
            out["fresh"] = True
        return out

    def _preserve_corrupted(self):
        try:
            if not self.cp_file.exists():
                return
            dest = self.backup_dir / ("cp-corrupt.%s.json" % _now_ts())
            shutil.copy2(self.cp_file, dest)
        except Exception:
            pass

    def _manifest_warnings(self, store):
        warnings = []
        for rel in sorted(store.keys()):
            full = self.workspace / rel
            if not full.is_file() and not full.is_dir():
                warnings.append("Missing: " + rel)
                continue
            try:
                st = full.stat()
            except Exception:
                warnings.append("Missing: " + rel)
                continue
            prev = store[rel]
            ns = int(st.st_mtime * 1e9)
            if full.is_dir():
                if prev is not None and prev.get("exists") is not False and prev.get("mtime_ns") == ns:
                    continue
                warnings.append("Changed: " + rel)
                continue
            if (prev is not None and prev.get("exists") is not False
                    and st.st_size == prev.get("size") and ns == prev.get("mtime_ns")):
                continue
            try:
                h, mode = self._hash_file(full, deep=True)
            except Exception:
                warnings.append("Changed: " + rel)
                continue
            if h != (prev.get("hash") if prev else None):
                warnings.append("Changed: " + rel)
        return warnings

    def brief(self):
        state, kind = self._load_state()
        try:
            warnings = []
            store, _ = self._load_manifest()
            warnings.extend(self._manifest_warnings(store))
            state = dict(state)
            state["mf"] = {"w": warnings} if warnings else {"ok": True}
        except Exception:
            pass
        return self._brief_out(state)

    def _plan_status(self, state):
        plan = state.get("p") or []
        if not plan:
            return "empty"
        pol = state.get("pol") or {}
        gates = pol.get("quality_gates") or []
        statuses = [x.get("s") for x in plan]
        if all(s == "done" for s in statuses):
            if gates and not pol.get("allow_exec"):
                return "complete_unverified"
            return "complete"
        unver = [s for s in statuses if s == "done_unverified"]
        if unver and all(s in ("done", "done_unverified") for s in statuses):
            return "complete_unverified"
        return "in_progress"

    def _brief_out(self, state):
        plan = state.get("p") or []
        done = [x for x in plan if x.get("s") == "done"]
        unver = [x for x in plan if x.get("s") == "done_unverified"]
        pend = [x for x in plan if x.get("s") == "pending"]
        misc = [x for x in plan if x.get("s") not in ("done", "done_unverified", "pending", "blocked", "in_progress")]
        pend = pend + misc
        blocked_l = [x for x in plan if x.get("s") == "blocked"]
        in_prog = [x for x in plan if x.get("s") == "in_progress"]
        next_item = None
        for item in plan:
            if item.get("s") != "done":
                next_item = item
                break
        blocked = [x["id"] for x in plan if x.get("s") == "blocked"]
        w = []
        mf = state.get("mf") or {}
        if isinstance(mf, dict) and mf.get("w"):
            w.extend(mf["w"])
        pol = state.get("pol") or {}
        gates = pol.get("quality_gates") or []
        if gates and not pol.get("allow_exec") and all(x.get("s") == "done" for x in plan):
            w.append("quality gates configured but not engine-run")
        wip = state.get("wip")
        return {
            "v": state.get("v"),
            "rev": state.get("rev"),
            "g": state.get("g"),
            "cs": state.get("cs"),
            "next": {"id": next_item["id"], "d": next_item.get("d")} if next_item else None,
            "blocked": blocked,
            "counts": {"done": len(done), "done_unverified": len(unver), "pending": len(pend),
                       "blocked": len(blocked_l), "in_progress": len(in_prog), "total": len(plan)},
            "plan_status": self._plan_status(state),
            "wip": {"step": wip.get("step"), "intent": wip.get("intent"), "started": wip.get("started")} if isinstance(wip, dict) else None,
            "w": w if w else None,
            "workspace": str(self.workspace),
            "fresh": state.get("fresh", False),
        }

    # -- 4. verify ─────────────────────────────────────────────────────────

    def verify(self, paths=None, deep=False, all_files=False):
        store, _ = self._load_manifest()
        paths = list(paths or [])
        warnings = []
        if not paths:
            if all_files:
                paths = self._walk_files()
            else:
                paths = list(store.keys())
                if not paths:
                    try:
                        cur, _ = self._load_state()
                        paths = self._workspace_files(state=cur)
                    except Exception:
                        paths = []
                    if not paths:
                        warnings.append("scoped manifest empty (no declared paths)")
        results = []
        for rel in paths:
            full = self.workspace / rel
            entry = store.get(rel)
            if not full.is_file() and not full.is_dir():
                results.append({
                    "path": rel, "type": (entry or {}).get("type", "file"), "exists": False, "size": None,
                    "mtime": None, "hash": None, "matches_manifest": False,
                })
                continue
            st = full.stat()
            ns = int(st.st_mtime * 1e9)
            if full.is_dir():
                matches = True
                if entry is not None:
                    if entry.get("exists") is False or entry.get("mtime_ns") is not None and ns != entry.get("mtime_ns"):
                        matches = False
                results.append({
                    "path": rel, "type": "directory", "exists": True, "size": None,
                    "mtime": st.st_mtime, "hash": None, "matches_manifest": matches,
                })
                continue
            reuse = entry is not None and entry.get("exists") is not False and entry.get("size") == st.st_size and ns == entry.get("mtime_ns") and entry.get("hash") and entry.get("mode") != "legacy"
            if reuse:
                h = entry.get("hash")
            else:
                try:
                    h, mode = self._hash_file(full, deep=deep)
                except Exception:
                    h = None
            matches = True
            if entry is not None:
                if st.st_size != entry.get("size") or ns != entry.get("mtime_ns"):
                    matches = h is not None and h == entry.get("hash")
                elif h != entry.get("hash"):
                    matches = False
            results.append({
                "path": rel, "type": "file", "exists": True, "size": st.st_size,
                "mtime": st.st_mtime, "hash": h, "matches_manifest": matches,
            })
        ok = all(r["exists"] and r["matches_manifest"] for r in results)
        out = {"ok": ok, "paths": results, "workspace": str(self.workspace)}
        if warnings:
            out["w"] = warnings
        head = _git_head(self.workspace)
        if head:
            out["git"] = {"head": head}
        return out

    # -- status ──────────────────────────────────────────────────────────

    def status(self):
        state = self.load()
        lines = []
        g = state.get("g")
        lines.append("goal: %s" % g if g else "goal: (none)")
        lines.append("rev: %s" % (state.get("rev") if state.get("rev") is not None else "?"))
        plan = state.get("p") or []
        done_clean = sum(1 for x in plan if x.get("s") == "done")
        done_unv = sum(1 for x in plan if x.get("s") == "done_unverified")
        blocked_n = sum(1 for x in plan if x.get("s") == "blocked")
        in_prog_n = sum(1 for x in plan if x.get("s") == "in_progress")
        total = len(plan)
        next_cp = state.get("cs")
        lines.append("state: %d/%d done, %d unverified, %d pending, %d blocked, %d in_progress" %
                     (done_clean, total, done_unv,
                      sum(1 for x in plan if x.get("s") == "pending"), blocked_n, in_prog_n) +
                    ("  next: %s" % next_cp if next_cp else "  (plan %s)" % self._plan_status(state)))
        wip = state.get("wip")
        if isinstance(wip, dict):
            lines.append("wip: %s — %s" % (wip.get("step"), wip.get("intent") or ""))
        blockers = [x["id"] for x in plan if x.get("s") == "blocked"]
        if blockers:
            lines.append("blocked: " + ", ".join(blockers))
        for item in plan:
            line = "%-6s %-14s %s" % (item["id"], item.get("s", "?"), item.get("d", ""))
            if item.get("s") == "done":
                line += "  — evidence in ev.log"
            lines.append(line)
        if not plan:
            lines.append("(empty plan — run init)")
        mf = state.get("mf") or {}
        if isinstance(mf, dict) and mf.get("w"):
            for w in mf["w"]:
                lines.append("! " + w)
        if state.get("err"):
            lines.append("! " + state["err"])
        return "\n".join(lines)

    # -- 3. save ─────────────────────────────────────────────────────────

    def save(self, goal=None, plan=None, current_step=None, completed=None,
             scratchpad=None, summary=None, evidence=None, policy=None,
             base_rev=None, allow_exec=False, confirm_migrated=False,
             clear_wip=False, touched_paths=None):
        with self._with_lock("save") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session", "workspace": str(self.workspace)}
            cur, cur_kind = self._load_state()
            # CAS check inside the lock
            err = self._cas_error(base_rev, cur.get("rev"))
            if err:
                return err
            # policy
            if policy is not None:
                pol = self._validate_policy(policy)
            elif isinstance(cur.get("pol"), dict):
                pol = dict(DEFAULT_POLICY)
                for k, v in cur["pol"].items():
                    pol[k] = v
            else:
                pol = dict(DEFAULT_POLICY)
            if allow_exec:
                pol["allow_exec"] = True
            # plan
            if plan is not None:
                if not isinstance(plan, list):
                    return {"ok": False, "error": "plan must be a list", "workspace": str(self.workspace)}
                err = self._validate_plan(plan)
                if err:
                    return {"ok": False, "error": err, "workspace": str(self.workspace)}
                plan_list = [dict(x) for x in plan]
                if not any(isinstance(x, dict) and x.get("rank") is not None for x in plan_list):
                    for i, item in enumerate(plan_list):
                        if item.get("rank") is None:
                            item["rank"] = i + 1
                for item in plan_list:
                    if item.get("effort") is None:
                        item["effort"] = 3
                    if item.get("deps") is None:
                        item["deps"] = []
            else:
                plan_list = [dict(x) for x in (cur.get("p") or [])]
            # evidence first, so the gate can see entries appended this call
            gate_warnings = []
            evidence = list(evidence or [])
            for entry in evidence:
                try:
                    if not isinstance(entry, dict):
                        continue
                    sid = entry.get("step_id")
                    sid = sid if isinstance(sid, str) and sid.strip() else "unknown"
                    etype = entry.get("type")
                    etype = etype if isinstance(etype, str) and etype.strip() else "note"
                    data = entry.get("data")
                    src = entry.get("src")
                    src = src if isinstance(src, str) and src.strip() else "agent"
                    self._append_evidence(sid, etype,
                                          data if isinstance(data, dict) else {"data": data},
                                          src=src, policy=pol, chain_prev=self._chain_prev(pol))
                except Exception as e:
                    gate_warnings.append("evidence append failed: %s" % e)
            # anti-hallucination gate
            engine_steps = self._evidence_steps()
            user_steps = self._user_evidence_steps()
            strict = bool(pol.get("strict_evidence", False))
            for item in plan_list:
                if item.get("s") != "done":
                    continue
                iid = item["id"]
                spec = item.get("v")
                spec_type = (spec or {}).get("type") if isinstance(spec, dict) else None
                if spec_type == "approval":
                    if iid in user_steps:
                        continue
                    item["s"] = "done_unverified"
                    gate_warnings.append("%s: approval requires src:user evidence — no attestation yet" % iid)
                    continue
                if iid in engine_steps:
                    continue
                item["s"] = "done_unverified"
                gate_warnings.append("%s: done without evidence — downgraded" % iid)
            if strict and gate_warnings:
                return {"ok": False, "error": "strict_evidence: " + "; ".join(gate_warnings),
                        "workspace": str(self.workspace)}
            # new completions only
            cur_completed_ids = {c["id"] for c in (cur.get("c") or [])}
            new_completed = []
            for entry in completed or []:
                if not isinstance(entry, dict):
                    continue
                cid = entry.get("id")
                if not isinstance(cid, str) or not cid:
                    continue
                if cid in cur_completed_ids:
                    continue
                e = entry.get("e") if isinstance(entry.get("e"), str) else ""
                new_completed.append({"id": cid, "e": e})
                cur_completed_ids.add(cid)
            # quality gates
            gate_errors = []
            gates = (pol or {}).get("quality_gates") or []
            if gates:
                n_done_new = sum(1 for item in plan_list
                                  if item.get("s") in ("done", "done_unverified") and item["id"] not in ({c["id"] for c in (cur.get("c") or [])}))
                every = (pol or {}).get("quality_gates_every")
                all_done = all(item.get("s") in ("done", "done_unverified") for item in plan_list)
                do_gates = all_done or (isinstance(every, int) and every > 0 and n_done_new >= every)
                if do_gates:
                    gate_errors.extend(self._run_quality_gates(gates, pol, allow_exec))
            if gate_errors:
                return {"ok": False, "error": "quality gates red: " + "; ".join(gate_errors),
                        "workspace": str(self.workspace)}
            # current step
            cs = current_step if current_step is not None else self._next_step(plan_list)
            # manifest
            store, _ = self._load_manifest()
            state_new = {
                "v": SCHEMA, "rev": (cur.get("rev") or 1) + 1,
                "g": goal if goal is not None else (cur.get("g") or None),
                "p": plan_list,
                "cs": cs, "c": [], "sp": scratchpad if scratchpad is not None else (cur.get("sp") or ""),
                "s": summary if summary is not None else (cur.get("s") or ""),
                "pol": pol,
                "mf": {"ok": True},
                "err": None, "fresh": False,
                "wip": None if clear_wip else cur.get("wip"),
                "blockers": cur.get("blockers") or [],
                "tracked": list(dict.fromkeys(cur.get("tracked") or [])),
                "migrated": cur.get("migrated") or False,
            }
            # touched paths -> scoped tracked set
            if touched_paths:
                for tp in touched_paths:
                    s_tp = str(tp).strip().replace("\\", "/")
                    if s_tp and s_tp not in state_new["tracked"]:
                        state_new["tracked"].append(s_tp)
            entries, manifest_warnings = self._build_manifest(state=state_new, store=store, policy=pol)
            warnings = gate_warnings + manifest_warnings
            # completed merge + refs
            new_c = [dict(e) for e in (cur.get("c") or [])]
            for entry in new_completed:
                if any(c["id"] == entry["id"] for c in new_c):
                    continue
                new_c.append({"id": entry["id"], "e": entry.get("e") or "", "l": None, "src": "agent"})
            refs = self._evidence_refs({c["id"] for c in new_c})
            for entry in new_c:
                entry["l"] = refs.get(entry["id"])
            new_rev = (cur.get("rev") or 1) + 1
            state = dict(state_new)
            state["rev"] = new_rev
            state["cs"] = cs
            state["c"] = new_c
            state["mf"] = {"w": manifest_warnings} if manifest_warnings else {"ok": True}
            self._write_cp(state)
            _atomic_write_json(self.mf_file, entries)
            self._snapshot_history(state)
            return {
                "ok": True, "cs": cs, "rev": new_rev,
                "n_completed": len(new_c), "n_files": len(entries),
                "w": warnings if warnings else None,
            }

    def _read_ttl(self):
        try:
            cur, kind = self._load_state()
            if isinstance(cur, dict) and isinstance(cur.get("pol"), dict):
                return cur["pol"].get("lock_ttl")
        except Exception:
            pass
        return None

    def _run_quality_gates(self, gates, pol, allow_exec=False):
        errors = []
        for gate in gates:
            if not isinstance(gate, str) or not gate.strip():
                continue
            if not (pol or {}).get("allow_exec"):
                errors.append("%s not verified (exec not permitted)" % gate)
                continue
            if not allow_exec:
                errors.append("%s not verified (exec not permitted)" % gate)
                continue
            try:
                code, tail = self._exec_cmd_str(gate, (pol or {}).get("exec_timeout", 300))
                if code != 0:
                    errors.append("%s failed (exit %s)" % (gate, code))
            except Exception as e:
                errors.append("%s failed (%s)" % (gate, e))
        return errors

    def _exec_cmd_str(self, cmd, timeout=300):
        args = shlex.split(cmd)
        try:
            r = subprocess.run(args, shell=False, cwd=str(self.workspace), capture_output=True, text=True, timeout=timeout)
            tail = (r.stdout or "")[-4000:]
            err = (r.stderr or "")[-1500:]
            return r.returncode, tail + ("\n--- stderr ---\n" + err if err else "")
        except subprocess.TimeoutExpired:
            return -1, "timeout after %ss" % timeout
        except Exception as e:
            return -1, str(e)

    # -- 4. check ─────────────────────────────────────────────────────────

    def check(self, step_id, allow_exec=False, confirm_migrated=False):
        with self._with_lock("check") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._check_body(step_id, allow_exec=allow_exec, confirm_migrated=confirm_migrated)

    def _check_body(self, step_id, allow_exec=False, confirm_migrated=False):
        state, kind = self._load_state()
        pol = state.get("pol") or DEFAULT_POLICY
        plan = state.get("p") or []
        step = None
        for item in plan:
            if item.get("id") == step_id:
                step = item
                break
        if step is None:
            return {"ok": False, "error": "unknown step: " + str(step_id)}
        spec = step.get("v")
        if not (isinstance(spec, dict) and spec.get("type")):
            return {"ok": True, "step": step_id, "passed": True, "checks": [],
                    "ev_ref": None, "note": "no verification spec; agent handles it"}
        if spec["type"] == "approval":
            return {"ok": True, "step": step_id, "passed": False,
                    "checks": [{"check": "approval", "actual": "pending", "ok": False}],
                    "ev_ref": None}
        if spec["type"] == "test":
            cmd = spec.get("cmd")
            if not cmd:
                return {"ok": False, "step": step_id, "passed": False, "checks": [], "ev_ref": None,
                        "error": "test spec missing cmd"}
            if not self._exec_permitted(pol, allow_exec, step, confirm_migrated):
                return {"ok": True, "step": step_id, "passed": False,
                        "checks": [{"check": cmd, "actual": "unverified", "ok": False}],
                        "ev_ref": None, "note": "exec not permitted"}
            self._update_heartbeat()
            code, tail = self._exec_cmd_str(cmd, (pol or {}).get("exec_timeout", 300))
            passed = code == 0
            seq = self._append_evidence(step_id, "test",
                                        {"cmd": cmd, "exit": code, "output": tail},
                                        src="engine", policy=pol, chain_prev=self._chain_prev(pol))
            return {"ok": True, "step": step_id, "passed": passed,
                    "checks": [{"check": cmd, "actual": code, "ok": passed}],
                    "ev_ref": "ev:%d" % seq}
        # artifact
        paths = spec.get("paths") or []
        checks = spec.get("checks") or []
        if not paths or not checks:
            return {"ok": False, "step": step_id, "passed": False, "checks": [], "ev_ref": None,
                    "error": "artifact spec missing paths or checks"}
        checks_out = []
        all_ok = True
        for rel in paths:
            full = self.workspace / str(rel)
            for check_str in checks:
                try:
                    spec_chk = _parse_check_spec(check_str)
                    actual, _reason = _measure_value(spec_chk["metric"], spec_chk.get("spec"), full)
                    value = _parse_metric_value(spec_chk["value"])
                    op = spec_chk["op"]
                    if spec_chk["metric"] == "hash_equals":
                        v = str(spec_chk["value"]).lower()
                        act = str(actual or "").lower()
                        ok = bool(v) and (act == v or act.startswith(v))
                    else:
                        if op == ">=":
                            ok = actual is not None and value is not None and actual >= value
                        elif op == "<=":
                            ok = actual is not None and value is not None and actual <= value
                        elif op == "==":
                            if isinstance(actual, bool) or isinstance(value, bool):
                                ok = actual == value
                            else:
                                ok = actual == value
                        elif op == "!=":
                            ok = actual != value
                        elif op == ">":
                            ok = actual is not None and value is not None and actual > value
                        elif op == "<":
                            ok = actual is not None and value is not None and actual < value
                        else:
                            raise ValueError("bad op: %s" % op)
                except Exception as e:
                    actual = None
                    ok = False
                checks_out.append({"check": check_str, "path": str(rel),
                                  "actual": actual, "ok": ok})
                if not ok:
                    all_ok = False
        payload = {"checks": checks_out, "passed": all_ok}
        seq = self._append_evidence(step_id, "artifact", payload,
                                    src="engine", policy=pol, chain_prev=self._chain_prev(pol))
        return {"ok": True, "step": step_id, "passed": bool(checks_out) and all_ok,
                "checks": checks_out, "ev_ref": "ev:%d" % seq}

    # -- 5. approve ────────────────────────────────────────────────────────

    def approve(self, step_id, by, note=None, if_rev=None):
        if not isinstance(by, str) or not by.strip():
            return {"ok": False, "error": "by is required"}
        with self._with_lock("approve") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            cur, kind = self._load_state()
            err = self._cas_error(if_rev, cur.get("rev"))
            if err:
                return err
            plan = cur.get("p") or []
            step = None
            for item in plan:
                if item.get("id") == step_id:
                    step = item
                    break
            if step is None:
                return {"ok": False, "error": "unknown step: " + str(step_id)}
            spec = step.get("v")
            if not (isinstance(spec, dict) and spec.get("type") == "approval"):
                return {"ok": False, "error": "step %s is not an approval spec" % step_id}
            ref = self._append_evidence(step_id, "approval",
                                        {"by": by.strip(), "note": note or "",
                                         "at": int(time.time())},
                                        src="user", policy=cur.get("pol"),
                                        chain_prev=self._chain_prev(cur.get("pol")))
            return {"ok": True, "step": step_id, "src": "user", "ev_ref": "ev:%d" % ref,
                    "by": by.strip()}

    # -- 6. begin / reconcile / finish ────────────────────────────────────

    def begin(self, intent=None, step_id=None, if_rev=None, paths=None):
        with self._with_lock("begin") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._begin_body(intent=intent, step_id=step_id, if_rev=if_rev, paths=paths)

    def _begin_body(self, intent=None, step_id=None, if_rev=None, paths=None):
        cur, kind = self._load_state()
        err = self._cas_error(if_rev, cur.get("rev"))
        if err:
            return err
        plan = cur.get("p") or []
        if not step_id:
            step_id = self._next_step(plan)
        if step_id is None:
            return {"ok": False, "error": "no pending step to begin"}
        step = next((x for x in plan if x.get("id") == step_id), None)
        if step is None:
            return {"ok": False, "error": "unknown step: " + str(step_id)}
        if isinstance(cur.get("wip"), dict) and cur["wip"].get("step") == step_id:
            return {"ok": True, "step": step_id, "wip": cur["wip"], "deduplicated": True}
        normalized = list(dict.fromkeys(
            str(p).strip().replace("\\", "/") for p in (paths or [])
            if isinstance(p, str) and p.strip()
        ))
        warnings = []
        spec = step.get("v")
        if isinstance(spec, dict) and spec.get("type") == "artifact" and not (spec.get("paths") or normalized):
            warnings.append("unscoped_step")
        wip = {"step": step_id, "intent": intent or "", "started": int(time.time())}
        if normalized:
            wip["paths"] = normalized
        state = dict(cur)
        state["wip"] = wip
        state["rev"] = (cur.get("rev") or 1) + 1
        _atomic_write_json(self.cp_file, state)
        result = {"ok": True, "step": step_id, "wip": wip, "rev": state["rev"]}
        if warnings:
            result["w"] = warnings
        return result

    def reconcile(self, step_id=None, intent=None):
        with self._with_lock("reconcile") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._reconcile_body(step_id=step_id, intent=intent)

    def _reconcile_body(self, step_id=None, intent=None):
        cur, kind = self._load_state()
        plan = cur.get("p") or []
        wip = cur.get("wip")
        if not (isinstance(wip, dict) and wip.get("step")):
            return {"ok": False, "error": "no wip in progress"}
        step_id = step_id or wip.get("step")
        step = next((x for x in plan if x.get("id") == step_id), None)
        if step is None:
            return {"ok": False, "error": "unknown step: " + str(step_id)}
        if step.get("s") == "done":
            state = dict(cur)
            state["wip"] = None
            state["rev"] = (cur.get("rev") or 1) + 1
            _atomic_write_json(self.cp_file, state)
            return {"ok": True, "step": step_id, "wip": None, "rev": state["rev"], "note": "already done"}
        state = dict(cur)
        state["wip"] = {"step": step_id, "intent": intent or wip.get("intent") or "",
                        "started": wip.get("started"), "reconciled_at": int(time.time())}
        state["rev"] = (cur.get("rev") or 1) + 1
        _atomic_write_json(self.cp_file, state)
        return {"ok": True, "step": step_id, "wip": state["wip"], "rev": state["rev"]}

    def finish(self, step_id=None, notes=None, allow_exec=False, confirm_migrated=False, if_rev=None, touched_paths=None):
        with self._with_lock("finish") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            cur, kind = self._load_state()
            err = self._cas_error(if_rev, cur.get("rev"))
            if err:
                return err
            pol = cur.get("pol") or DEFAULT_POLICY
            plan = cur.get("p") or []
            wip = cur.get("wip")
            if not isinstance(wip, dict) or not wip.get("step"):
                if not step_id:
                    return {"ok": False, "error": "no wip in progress"}
            else:
                step_id = step_id or wip.get("step")
            step = next((x for x in plan if x.get("id") == step_id), None)
            if step is None:
                return {"ok": False, "error": "unknown step: " + str(step_id)}
            # quality gates at plan completion
            gates = (pol or {}).get("quality_gates") or []
            gate_errors = []
            all_others_done = all(item.get("s") in ("done", "done_unverified") or item.get("id") == step_id for item in plan)
            do_gates = bool(gates) and all_others_done
            if do_gates:
                self._update_heartbeat()
                gate_errors.extend(self._run_quality_gates(gates, pol, allow_exec))
            if gate_errors:
                return {"ok": False, "error": "quality gates red: " + "; ".join(gate_errors),
                        "workspace": str(self.workspace)}
            # mark done via save-style gate: evidence check
            new_plan = []
            for item in plan:
                ni = dict(item)
                if ni.get("id") == step_id:
                    ni["s"] = "done"
                new_plan.append(ni)
            cur_ids = {c["id"] for c in (cur.get("c") or [])}
            completed_entry = None if step_id in cur_ids else [{"id": step_id, "e": notes or ""}]
            result = self.save(
                plan=new_plan,
                completed=completed_entry,
                summary=notes or cur.get("s") or "",
                allow_exec=allow_exec, confirm_migrated=confirm_migrated,
                clear_wip=True,
                touched_paths=touched_paths,
            )
            result["step"] = step_id
            return result

    # -- 7. next ──────────────────────────────────────────────────────────

    def next(self):
        cur, kind = self._load_state()
        plan = cur.get("p") or []
        pol = cur.get("pol") or {}
        done_ids = {x["id"] for x in plan if x.get("s") == "done"}
        if pol.get("allow_unverified_deps"):
            done_ids |= {x["id"] for x in plan if x.get("s") == "done_unverified"}
        blocked = {x["id"] for x in plan if x.get("s") == "blocked"}
        eligible = []
        for item in plan:
            if item.get("s") in ("done", "done_unverified", "blocked"):
                continue
            deps = item.get("deps") or []
            unmet = [d for d in deps if d not in done_ids]
            if unmet:
                continue
            eligible.append(item)
        if not eligible:
            return {"ok": True, "step": None, "reason": "no eligible step",
                    "blocked": sorted(blocked)}
        eligible.sort(key=lambda x: (x.get("rank") if isinstance(x.get("rank"), int) else 10**9,
                                        x.get("effort") if isinstance(x.get("effort"), int) else 10**9,
                                        x.get("id") or ""))
        best = eligible[0]
        return {"ok": True, "step": best.get("id"), "d": best.get("d"),
                "rank": best.get("rank"), "effort": best.get("effort"),
                "deps": list(best.get("deps") or []),
                "blocked": sorted(blocked)}

    # -- 8. block / unblock ───────────────────────────────────────────────

    def block(self, step_id, reason="", if_rev=None):
        with self._with_lock("block") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._block_body(step_id=step_id, reason=reason, if_rev=if_rev)

    def _block_body(self, step_id, reason="", if_rev=None):
        cur, kind = self._load_state()
        err = self._cas_error(if_rev, cur.get("rev"))
        if err:
            return err
        plan = cur.get("p") or []
        step = next((x for x in plan if x.get("id") == step_id), None)
        if step is None:
            return {"ok": False, "error": "unknown step: " + str(step_id)}
        step["s"] = "blocked"
        blockers = list(cur.get("blockers") or [])
        blockers = [b for b in blockers if b.get("id") != step_id]
        blockers.append({"id": step_id, "reason": reason or "", "since": int(time.time())})
        state = dict(cur)
        state["p"] = plan
        state["blockers"] = blockers
        state["rev"] = (cur.get("rev") or 1) + 1
        self._write_cp(state)
        return {"ok": True, "step": step_id, "reason": reason or "", "rev": state["rev"]}

    def unblock(self, step_id, if_rev=None):
        with self._with_lock("unblock") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._unblock_body(step_id=step_id, if_rev=if_rev)

    def _unblock_body(self, step_id, if_rev=None):
        cur, kind = self._load_state()
        err = self._cas_error(if_rev, cur.get("rev"))
        if err:
            return err
        plan = cur.get("p") or []
        step = next((x for x in plan if x.get("id") == step_id), None)
        if step is None:
            return {"ok": False, "error": "unknown step: " + str(step_id)}
        step["s"] = "pending"
        blockers = [b for b in (cur.get("blockers") or []) if b.get("id") != step_id]
        state = dict(cur)
        state["p"] = plan
        state["blockers"] = blockers
        state["rev"] = (cur.get("rev") or 1) + 1
        self._write_cp(state)
        return {"ok": True, "step": step_id, "rev": state["rev"]}

    # -- 9. track / untrack ───────────────────────────────────────────────

    def track(self, paths, if_rev=None):
        with self._with_lock("track") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._track_body(paths=paths, if_rev=if_rev)

    def _track_body(self, paths, if_rev=None):
        cur, kind = self._load_state()
        err = self._cas_error(if_rev, cur.get("rev"))
        if err:
            return err
        tracked = list(cur.get("tracked") or [])
        for p in paths or []:
            p = str(p).strip().replace("\\", "/")
            if not p:
                continue
            if p not in tracked:
                tracked.append(p)
        state = dict(cur)
        state["tracked"] = tracked
        state["rev"] = (cur.get("rev") or 1) + 1
        self._write_cp(state)
        return {"ok": True, "tracked": tracked, "rev": state["rev"]}

    def untrack(self, paths, if_rev=None):
        with self._with_lock("untrack") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._untrack_body(paths=paths, if_rev=if_rev)

    def _untrack_body(self, paths, if_rev=None):
        cur, kind = self._load_state()
        err = self._cas_error(if_rev, cur.get("rev"))
        if err:
            return err
        drop = {str(p).strip().replace("\\", "/") for p in (paths or [])}
        tracked = [t for t in (cur.get("tracked") or []) if t not in drop]
        state = dict(cur)
        state["tracked"] = tracked
        state["rev"] = (cur.get("rev") or 1) + 1
        self._write_cp(state)
        return {"ok": True, "tracked": tracked, "rev": state["rev"]}

    # -- hash chain verification ──────────────────────────────────────────

    def _verify_chain(self):
        errors = []
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return errors
        lines = [l for l in text.splitlines() if l.strip()]
        if not lines:
            return errors
        expected_prev = GENESIS
        for i, line in enumerate(lines, 1):
            entry = _parse_line(line)
            if not isinstance(entry, dict):
                continue
            data = entry.get("data")
            if not isinstance(data, dict):
                continue
            chain = data.get("chain")
            if not (isinstance(chain, dict) and isinstance(chain.get("prev"), str)
                    and isinstance(chain.get("hash"), str) and len(chain["hash"]) == 64):
                continue
            if chain["prev"] != expected_prev:
                errors.append("hash chain: line %d prev link mismatch" % i)
            try:
                payload = {k: v for k, v in data.items() if k != "chain"}
                builtin = self._chain_hash(chain["prev"], entry.get("seq"), entry.get("ts"),
                                           entry.get("step"), entry.get("type"),
                                           entry.get("src"), payload)
                if builtin != chain["hash"]:
                    errors.append("hash chain: line %d hash mismatch (tampered payload/seq/src?)" % i)
            except Exception as e:
                errors.append("hash chain: line %d: %s" % (i, e))
            expected_prev = chain["hash"]
        return errors

    # -- 10. doctor / restore / diff / evidence ────────────────────────────

    def doctor(self, repair=False, force_stale_lock=False, all_files=False):
        with self._with_lock("doctor") as session:
            return self._doctor_body(repair=repair, force_stale_lock=force_stale_lock,
                                     all_files=all_files, own_lock=bool(session.get("acquired")),
                                     reused=bool(session.get("reused")))

    def _doctor_body(self, repair=False, force_stale_lock=False, all_files=False, own_lock=False, reused=False):
        warnings = []
        errors = []
        # force-stale-lock: explicitly break an ambiguous lock
        lock = self.agent / "lock"
        if force_stale_lock and lock.is_dir():
            data = None
            try:
                data = json.loads((lock / "lock.json").read_text(encoding="utf-8"))
            except Exception:
                data = None
            missing_ts = not isinstance(data, dict) or not any(
                isinstance(data.get(k), (int, float)) for k in ("heartbeat_at", "started_at", "ts"))
            if missing_ts:
                try:
                    shutil.rmtree(lock)
                    lock.mkdir(parents=False, exist_ok=False)
                    session_lock = {"acquired": True, "warning": None, "stale_broken": True}
                    # our own finally will rmtree this dir — leave the lock dir in place
                    (lock / "lock.json").write_text(json.dumps({
                        "owner": _owner_id(), "pid": os.getpid(), "command": "doctor",
                        "started_at": int(time.time()), "heartbeat_at": int(time.time()),
                    }), encoding="utf-8")
                except Exception:
                    pass
        state, kind = self._load_state()
        errors.extend(self._verify_chain())
        # manifest/cp consistency
        if kind == "corrupt":
            errors.append("cp.json corrupt — preserved in .agent/backup/")
        store, mf_err = self._load_manifest()
        warnings.extend(self._manifest_warnings(store))
        if all_files:
            ws_files = self._walk_files()
            for rel in ws_files:
                if rel not in store:
                    warnings.append("not in manifest (untracked): " + rel)
        # plan validation
        p = state.get("p") or []
        err = self._validate_plan(p)
        if err:
            errors.append("plan: " + err)
        # wip sanity
        wip = state.get("wip")
        if isinstance(wip, dict) and wip.get("step"):
            ids = {x["id"] for x in p}
            if wip.get("step") not in ids:
                errors.append("wip references unknown step: " + str(wip.get("step")))
        # history sanity
        if not self.history_dir.exists():
            warnings.append("history dir missing")
        else:
            n = len(list(self.history_dir.glob("*.json")))
            if n == 0:
                warnings.append("history dir empty")
        # lock sanity (stale lock shouldn't block)
        lock = self.agent / "lock"
        if lock.is_dir():
            data = None
            try:
                data = json.loads((lock / "lock.json").read_text(encoding="utf-8"))
            except Exception:
                data = None
            age = None
            if isinstance(data, dict):
                for key in ("heartbeat_at", "started_at", "ts"):
                    val = data.get(key)
                    if isinstance(val, (int, float)):
                        age = time.time() - val
                        break
            if age is None:
                try:
                    age = time.time() - lock.stat().st_mtime
                except Exception:
                    age = None
            ttl = (state.get("pol") or DEFAULT_POLICY).get("lock_ttl", 900)
            if age is None:
                warnings.append("ambiguous lock present (unclear liveness)")
            elif age > ttl:
                warnings.append("stale lock present (will be broken on next op)")
            else:
                if own_lock and not reused:
                    warnings.append("active lock present (this op)")
                elif reused:
                    warnings.append("active lock present (outer op)")
                else:
                    warnings.append("active lock present")
        # repair
        if repair:
            if kind == "corrupt":
                self._preserve_corrupted()
                self._write_cp(self._fresh_state())
            if not p:
                warnings.append("no plan in cp.json; left empty")
            # normalize unknown status-ish entries to pending
            for item in p:
                if item.get("s") not in VALID_STATUSES:
                    item["s"] = "pending"
            state["p"] = p
            state["rev"] = (state.get("rev") or 1) + 1
            self._write_cp(state)
            self._snapshot_history(state)
            self._write_env_json()
            # rebuild the manifest to reflect current state
            try:
                store2, _ = self._load_manifest()
                entries, mf_warnings = self._build_manifest(state=state, store=store2, policy=(state or {}).get("pol"))
                _atomic_write_json(self.mf_file, entries)
                for w in mf_warnings:
                    if w not in warnings:
                        warnings.append(w)
            except Exception as e:
                warnings.append("manifest rebuild failed: %s" % e)
            return {"ok": True, "repaired": True, "warnings": warnings,
                    "errors": errors, "notes": ["plan normalized; corrupt file preserved"] if kind == "corrupt" else []}
        return {"ok": not errors, "warnings": warnings, "errors": errors, "repaired": False}

    def restore(self, to=None, at=None, confirm=False, if_rev=None):
        with self._with_lock("restore") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session", "workspace": str(self.workspace)}
            cur, kind = self._load_state()
            err = self._cas_error(if_rev, cur.get("rev"))
            if err:
                return err
            if not self.history_dir.exists():
                return {"ok": False, "error": "history dir missing"}
            snaps = sorted(self.history_dir.glob("*.json"), key=lambda p: p.name)
            if not snaps:
                return {"ok": False, "error": "no snapshots"}
            chosen = None
            fuzzy = False
            target = None
            if to is not None:
                # exact snapshot id/file match takes priority
                exact = None
                for s in snaps:
                    if s.name == str(to) or s.stem == str(to):
                        exact = s
                        break
                if exact is not None:
                    chosen = exact
                elif (isinstance(to, (int, float)) or _is_number(to)) and at is None:
                    fuzzy = True
                    target = float(to)
                elif at is not None:
                    fuzzy = True
                    target = float(at)
                else:
                    return {"ok": False, "error": "unknown snapshot: %s" % to,
                            "snapshots": [s.name for s in snaps],
                            "workspace": str(self.workspace)}
            elif at is not None:
                fuzzy = True
                target = float(at)
            else:
                chosen = snaps[-1]  # latest — exact, not ambiguous
            if fuzzy:
                cand = [s for s in snaps if _snapshot_ts(s) <= target]
                if not cand:
                    return {"ok": False,
                            "error": "no snapshot at or before target %s" % target,
                            "workspace": str(self.workspace)}
                chosen = cand[-1]
                if not confirm:
                    return {"ok": True, "requires_confirmation": True,
                            "candidate": chosen.name,
                            "candidate_ts": _snapshot_ts(chosen),
                            "note": "fuzzy time selection requires --confirm",
                            "workspace": str(self.workspace)}
            if not self.history_dir.exists() or chosen is None:
                return {"ok": False, "error": "no snapshots"}
            obj, err = _load_json(chosen)
            if err is not None or not isinstance(obj, dict) or "cp" not in obj:
                return {"ok": False, "error": "corrupt snapshot: %s" % chosen.name}
            state = obj.get("cp")
            if not isinstance(state, dict):
                return {"ok": False, "error": "corrupt snapshot: %s" % chosen.name}
            # back up current state first
            try:
                self._ensure_dirs(self.agent)
                _atomic_write_json(self.backup_dir / ("cp-current-%s.json" % int(time.time())),
                                   {"ts": int(time.time()), "cp": cur})
            except Exception:
                pass
            # restore RECORD ONLY — never workspace files
            state2 = dict(state)
            cur_rev = cur.get("rev")
            snap_rev = state.get("rev")
            state2["rev"] = max(cur_rev or 0, snap_rev or 0) + 1
            # ev.log is append-only and preserved; never touched here
            # restore cp and mf together if the snapshot has a paired mf
            notes = []
            mf_src = "rebuilt"
            mf_obj = obj.get("mf")
            if isinstance(mf_obj, dict) and mf_obj:
                _atomic_write_json(self.mf_file, mf_obj)
                mf_src = "snapshot"
            else:
                try:
                    entries, mf_warnings = self._build_manifest(state=state2, policy=state2.get("pol"))
                    _atomic_write_json(self.mf_file, entries)
                    mf_warnings = list(mf_warnings or [])
                except Exception:
                    mf_warnings = ["manifest rebuild failed"]
                mf_src = "rebuilt"
                notes.extend(mf_warnings)
            # validate evidence refs after restore
            completed_ids = [c.get("id") for c in (state2.get("c") or []) if isinstance(c, dict) and isinstance(c.get("id"), str)]
            refs = self._evidence_refs(set(completed_ids))
            for cid in sorted(set(completed_ids)):
                if not refs.get(cid):
                    notes.append("completed entry %s has no evidence refs" % cid)
            # doctor-style validation
            try:
                self._write_cp(state2)
                doc = self.doctor()
            except Exception as e:
                doc = {"ok": False, "warnings": ["validation failed: %s" % e], "errors": []}
            if isinstance(doc, dict) and doc.get("warnings"):
                notes.extend(doc.get("warnings") or [])
            # never auto-break the lock held by this very doctor call
            result = {"ok": True, "restored_from": chosen.name, "rev": state2.get("rev"),
                      "workspace": str(self.workspace),
                      "mf_source": mf_src,
                      "validation": doc if isinstance(doc, dict) else None,
                      "w": notes if notes else None}
            self._snapshot_history(state2)
            return result

    def history(self, limit=None):
        if not self.history_dir.exists():
            return {"ok": True, "snapshots": [], "count": 0}
        out = []
        for s in sorted(self.history_dir.glob("*.json"), key=lambda p: p.name):
            obj, err = _load_json(s)
            if err is not None or not isinstance(obj, dict):
                out.append({"name": s.name, "err": err or "corrupt"})
                continue
            cp = obj.get("cp")
            out.append({
                "name": s.name,
                "ts": obj.get("ts") if isinstance(obj.get("ts"), int) else (cp.get("ts") if isinstance(cp, dict) else None),
                "rev": cp.get("rev") if isinstance(cp, dict) else None,
                "schema": obj.get("schema") or (cp.get("v") if isinstance(cp, dict) else None),
                "ev_seq": obj.get("ev_seq"),
                "ev_hash": obj.get("ev_hash"),
                "has_mf": obj.get("mf") is not None,
                "plan_count": len(cp.get("p") or []) if isinstance(cp, dict) else None,
            })
        if limit is not None:
            out = out[-limit:]
        return {"ok": True, "snapshots": out, "count": len(out)}

    def diff(self, from_rev=None, to=None):
        if not self.history_dir.exists():
            return {"ok": False, "error": "history dir missing"}
        snaps = sorted(self.history_dir.glob("*.json"), key=lambda p: p.name)
        if not snaps:
            return {"ok": False, "error": "no snapshots"}
        # current as terminal
        cur = self.load()
        # locate a snapshot at or before from_rev
        from_snap = None
        if from_rev is not None:
            cand = []
            for s in snaps:
                obj, err = _load_json(s)
                if err is not None:
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("cp"), dict):
                    rev = obj["cp"].get("rev")
                    if isinstance(rev, int) and rev <= from_rev:
                        cand.append((s, rev))
            if cand:
                cand.sort(key=lambda t: t[1])
                from_snap = cand[-1][0]
        if from_snap is None:
            from_snap = snaps[0]
        # compare
        from_obj, _err = _load_json(from_snap)
        from_state = from_obj.get("cp") if isinstance(from_obj, dict) else {}
        # target state (default = current)
        to_state = cur
        if to is not None and to <= (cur.get("rev") or 0):
            # optional historical target
            for s in snaps:
                obj, err = _load_json(s)
                if err is not None:
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("cp"), dict):
                    rev = obj["cp"].get("rev")
                    if isinstance(rev, int) and rev == to:
                        to_state = obj.get("cp")
                        break
        if not isinstance(from_state, dict):
            from_state = {}
        delta = []
        # steps
        from_plan = {x["id"]: x for x in (from_state.get("p") or []) if isinstance(x, dict)}
        to_plan = {x["id"]: x for x in (to_state.get("p") or []) if isinstance(x, dict)}
        for sid, fp in from_plan.items():
            tp = to_plan.get(sid)
            if tp is None:
                delta.append({"step": sid, "kind": "removed", "from": fp.get("s"), "to": None})
                continue
            if tp.get("s") != fp.get("s"):
                delta.append({"step": sid, "kind": "status", "from": fp.get("s"), "to": tp.get("s")})
        for sid, tp in to_plan.items():
            if sid not in from_plan:
                delta.append({"step": sid, "kind": "added", "from": None, "to": tp.get("s")})
        # completed
        from_c = {x["id"] for x in (from_state.get("c") or []) if isinstance(x, dict)}
        to_c = {x["id"] for x in (to_state.get("c") or []) if isinstance(x, dict)}
        for cid in sorted(to_c - from_c):
            delta.append({"kind": "completed_added", "step": cid})
        for cid in sorted(from_c - to_c):
            delta.append({"kind": "completed_removed", "step": cid})
        return {"ok": True, "from_rev": from_state.get("rev"),
                "to_rev": to_state.get("rev"),
                "delta": delta}

    def evidence(self, seq=None, step_id=None, src=None, limit=None):
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            text = ""
        lines = [l for l in text.splitlines() if l.strip()]
        out = []
        for line in lines:
            entry = _parse_line(line)
            if entry is None:
                continue
            if seq is not None and entry.get("seq") != seq:
                continue
            if step_id is not None and entry.get("step") != step_id:
                continue
            if src is not None and entry.get("src") != src:
                continue
            out.append(entry)
        if limit is not None:
            out = out[-limit:]
        return {"ok": True, "evidence": out, "count": len(out)}


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------


def _print_json(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True))


def _resolve_input_path(value, workspace):
    if isinstance(value, str) and value != "-" and not Path(value).is_absolute():
        value = str(Path(workspace).resolve() / value)
    return value


def _json_from_input(value, workspace):
    if value == "-":
        text = _read_stdin()
        if not text or not text.strip():
            return None, "empty stdin"
        try:
            return json.loads(text), None
        except json.JSONDecodeError as e:
            return None, "invalid JSON from stdin: %s" % e
    return _load_json(_resolve_input_path(value, workspace))


def _cmd_init(args):
    plugin = CheckpointPlugin(args.workspace)
    obj = None
    plan = None
    goal = args.goal
    if args.plan_file:
        obj, err = _json_from_input(args.plan_file, args.workspace)
        if err:
            _print_json({"ok": False, "error": "plan file: " + err})
            return 1
        if isinstance(obj, list):
            plan = obj
        elif isinstance(obj, dict) and isinstance(obj.get("plan"), list):
            plan = obj["plan"]
            if goal is None and isinstance(obj.get("goal"), str):
                goal = obj["goal"]
        else:
            _print_json({"ok": False, "error": "plan file must be a JSON array or an object with a 'plan' array"})
            return 1
    policy = None
    if args.policy_file:
        obj, err = _json_from_input(args.policy_file, args.workspace)
        if err:
            _print_json({"ok": False, "error": "policy file: " + err})
            return 1
        if not isinstance(obj, dict):
            _print_json({"ok": False, "error": "policy file must be a JSON object"})
            return 1
        policy = obj
    result = plugin.init(goal=goal, plan=plan, policy=policy,
                         migrate_from=args.migrate_from, force=args.force,
                         allow_exec=args.allow_exec)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_brief(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.brief()
    _print_json(result)
    return 0 if result.get("ok", True) else 2


def _cmd_load(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.load(full=args.full)
    _print_json(result)
    return 0


def _cmd_save(args):
    plugin = CheckpointPlugin(args.workspace)
    obj, err = _json_from_input(args.input, args.workspace)
    if err:
        _print_json({"ok": False, "error": err})
        return 1
    if not isinstance(obj, dict):
        _print_json({"ok": False, "error": "save input must be a JSON object"})
        return 1
    result = plugin.save(
        goal=obj.get("goal"),
        plan=obj.get("plan"),
        current_step=obj.get("current_step"),
        completed=obj.get("completed"),
        scratchpad=obj.get("scratchpad"),
        summary=obj.get("summary"),
        evidence=obj.get("evidence"),
        policy=obj.get("policy"),
        base_rev=obj.get("base_rev", args.if_rev),
        allow_exec=args.allow_exec or bool(obj.get("allow_exec")),
        confirm_migrated=args.confirm_migrated or bool(obj.get("confirm_migrated")),
        touched_paths=obj.get("touched_paths"),
    )
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_verify(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.verify(paths=args.paths, deep=args.deep, all_files=args.all)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_status(args):
    plugin = CheckpointPlugin(args.workspace)
    print(plugin.status())
    return 0


def _cmd_check(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.check(args.step, allow_exec=args.allow_exec,
                          confirm_migrated=args.confirm_migrated)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_approve(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.approve(args.step, args.by, args.note, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_begin(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.begin(intent=args.intent, step_id=args.step, if_rev=args.if_rev, paths=args.paths)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_reconcile(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.reconcile(step_id=args.step, intent=args.intent)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_finish(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.finish(step_id=args.step, notes=args.notes,
                           allow_exec=args.allow_exec,
                           confirm_migrated=args.confirm_migrated,
                           if_rev=args.if_rev, touched_paths=args.touched_paths)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_next(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.next()
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_block(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.block(args.step, args.reason, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_unblock(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.unblock(args.step, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_track(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.track(args.paths, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_untrack(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.untrack(args.paths, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_doctor(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.doctor(repair=args.repair, force_stale_lock=args.force_stale_lock, all_files=args.all)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_restore(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.restore(to=args.to, at=args.at, confirm=args.confirm, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_history(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.history(limit=args.limit)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_diff(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.diff(from_rev=args.from_rev, to=args.to)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_evidence(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.evidence(seq=args.seq, step_id=args.step, src=args.src,
                             limit=args.limit)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_install_rules(args):
    result = _install_rules(workspace=args.workspace, harness=args.harness, global_scope=args.global_scope)
    _print_json(result)
    return 0 if result.get("ok") else 2



def _cmd_migrate(args):
    plugin = CheckpointPlugin(args.workspace)
    if args.stdin_mode and args.from_file:
        result = {"ok": False, "error": "--stdin and --from are mutually exclusive"}
    elif args.list_backups:
        result = plugin.migrate_list_backups()
    elif args.restore:
        result = plugin.migrate_restore(args.restore)
    elif args.detect:
        result = plugin.migrate_detect()
    elif args.stdin_mode:
        result = plugin.migrate_from(None, to=args.to, dry_run=args.dry_run,
                                      force=args.force, stdin_mode=True)
    elif args.from_file:
        result = plugin.migrate_from(args.from_file, to=args.to,
                                     dry_run=args.dry_run, force=args.force)
    else:
        result = plugin.migrate_detect()
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_version(args):
    print(ENGINE_VERSION)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="progress-track checkpoint engine (self-contained, stdlib only)",
    )
    parser.add_argument("--version", action="version",
                        version="%(prog)s " + ENGINE_VERSION)
    sub = parser.add_subparsers(dest="cmd", required=True)

    # init
    p = sub.add_parser("init", help="initialize or migrate a checkpoint state")
    p.add_argument("--goal", default=None)
    p.add_argument("--plan-file", default=None, metavar="F", help="JSON plan file, or '-' for stdin")
    p.add_argument("--policy-file", default=None, metavar="F", help="JSON policy file, or '-' for stdin")
    p.add_argument("--migrate-from", default=None, metavar="PATH")
    p.add_argument("--force", action="store_true")
    p.add_argument("--allow-exec", action="store_true")
    p.add_argument("--workspace", default=".", help="project workspace (default: cwd)")

    # brief
    p = sub.add_parser("brief", help="compact context output (~120 tokens)")
    p.add_argument("--workspace", default=".")

    # load
    p = sub.add_parser("load", help="load current checkpoint state")
    p.add_argument("--full", action="store_true", help="full output (not capped)")
    p.add_argument("--workspace", default=".")

    # save
    p = sub.add_parser("save", help="save checkpoint state")
    p.add_argument("--input", required=True, metavar="F", help="JSON file or '-' for stdin")
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to save if current rev != N")
    p.add_argument("--allow-exec", action="store_true")
    p.add_argument("--confirm-migrated", action="store_true")
    p.add_argument("--workspace", default=".")

    # verify
    p = sub.add_parser("verify", help="verify tracked files against the manifest")
    p.add_argument("--paths", nargs="*", default=None)
    p.add_argument("--deep", action="store_true", help="force full hash even if sampled")
    p.add_argument("--all", action="store_true", help="walk the whole workspace (explicit)")
    p.add_argument("--workspace", default=".")

    # status
    p = sub.add_parser("status", help="print one line per checkpoint")
    p.add_argument("--workspace", default=".")

    # check
    p = sub.add_parser("check", help="run verification checks for an artifact/test/approval step")
    p.add_argument("--step", required=True, help="step id")
    p.add_argument("--allow-exec", action="store_true")
    p.add_argument("--confirm-migrated", action="store_true")
    p.add_argument("--workspace", default=".")

    # approve
    p = sub.add_parser("approve", help="record user attestation for an approval step")
    p.add_argument("--step", required=True)
    p.add_argument("--by", required=True, help="user name (not the agent)")
    p.add_argument("--note", default=None)
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    # begin
    p = sub.add_parser("begin", help="start a step (record wip)")
    p.add_argument("--step", default=None, help="step id (default: next eligible)")
    p.add_argument("--intent", default=None)
    p.add_argument("--paths", nargs="*", default=None, help="paths to track for this step")
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    # reconcile
    p = sub.add_parser("reconcile", help="reconcile wip — re-assert intent and continue")
    p.add_argument("--step", default=None)
    p.add_argument("--intent", default=None)
    p.add_argument("--workspace", default=".")

    # finish
    p = sub.add_parser("finish", help="mark wip step done")
    p.add_argument("--step", default=None)
    p.add_argument("--notes", default=None)
    p.add_argument("--allow-exec", action="store_true")
    p.add_argument("--confirm-migrated", action="store_true")
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--touched-paths", nargs="*", default=None, help="paths to add to tracked scope")
    p.add_argument("--workspace", default=".")

    # next
    p = sub.add_parser("next", help="return next eligible step")
    p.add_argument("--workspace", default=".")

    # block / unblock
    p = sub.add_parser("block", help="mark a step blocked")
    p.add_argument("--step", required=True)
    p.add_argument("--reason", default="")
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    p = sub.add_parser("unblock", help="unmark a step blocked")
    p.add_argument("--step", required=True)
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    # track / untrack
    p = sub.add_parser("track", help="track explicit paths")
    p.add_argument("--paths", nargs="+", required=True)
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    p = sub.add_parser("untrack", help="untrack explicit paths")
    p.add_argument("--paths", nargs="+", required=True)
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    # doctor
    p = sub.add_parser("doctor", help="validate/repair state")
    p.add_argument("--repair", action="store_true", help="repair state")
    p.add_argument("--force-stale-lock", action="store_true", help="explicitly break ambiguous locks")
    p.add_argument("--all", action="store_true", help="audit the full workspace walk (not just tracked/scoped paths)")
    p.add_argument("--workspace", default=".")

    # restore
    p = sub.add_parser("restore", help="restore from a historical snapshot")
    p.add_argument("--to", default=None, help="exact snapshot id/file, or target timestamp (seconds)")
    p.add_argument("--at", default=None, help="target timestamp (seconds) for fuzzy time selection")
    p.add_argument("--confirm", action="store_true", help="confirm fuzzy time selection")
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    # history
    p = sub.add_parser("history", help="list historical snapshots")
    p.add_argument("action", choices=["list"], help="history action")
    p.add_argument("--limit", type=int, default=None, help="keep at most N snapshots")
    p.add_argument("--workspace", default=".")

    # diff
    p = sub.add_parser("diff", help="diff two states")
    p.add_argument("--from", dest="from_rev", type=int, default=None)
    p.add_argument("--to", type=int, default=None)
    p.add_argument("--workspace", default=".")

    # install-rules
    p = sub.add_parser("install-rules", help="append the activation marker block to the harness's always-on file")
    p.add_argument("--harness", default="opencode", choices=sorted(_INSTALL_HARNESSES),
                   help="always-on file to install the block into (default: opencode)")
    p.add_argument("--global", dest="global_scope", action="store_true",
                   help="write the global always-on file instead of the project one")
    p.add_argument("--workspace", default=".", help="project workspace (default: cwd)")

    # migrate
    p = sub.add_parser("migrate", help="migrate from any existing progress tracking record")
    p.add_argument("--detect", action="store_true", help="scan for candidate files and return them")
    p.add_argument("--from", dest="from_file", default=None, metavar="FILE", help="file to migrate")
    p.add_argument("--to", default=None, metavar="FILE", help="target cp.json path (default: .agent/cp.json)")
    p.add_argument("--list-backups", dest="list_backups", action="store_true", help="list migration backups")
    p.add_argument("--restore", default=None, metavar="BACKUP", help="restore an original file from a backup")
    p.add_argument("--stdin", dest="stdin_mode", action="store_true", help="read structured JSON from stdin")
    p.add_argument("--dry-run", action="store_true", help="show what would be migrated without writing")
    p.add_argument("--force", action="store_true", help="overwrite existing state when migrating")
    p.add_argument("--workspace", default=".", help="project workspace (default: cwd)")

    # evidence
    p = sub.add_parser("evidence", help="read evidence lines")
    p.add_argument("--seq", type=int, default=None)
    p.add_argument("--step", default=None)
    p.add_argument("--src", default=None, choices=["engine", "agent", "user"])
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--workspace", default=".")

    args = parser.parse_args(argv)

    handlers = {
        "init": _cmd_init, "brief": _cmd_brief, "load": _cmd_load,
        "save": _cmd_save, "verify": _cmd_verify, "status": _cmd_status,
        "check": _cmd_check, "approve": _cmd_approve,
        "begin": _cmd_begin, "reconcile": _cmd_reconcile, "finish": _cmd_finish,
        "next": _cmd_next, "block": _cmd_block, "unblock": _cmd_unblock,
        "track": _cmd_track, "untrack": _cmd_untrack,
        "doctor": _cmd_doctor, "restore": _cmd_restore, "diff": _cmd_diff,
        "history": _cmd_history, "evidence": _cmd_evidence,
        "install-rules": _cmd_install_rules, "migrate": _cmd_migrate,
    }
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
