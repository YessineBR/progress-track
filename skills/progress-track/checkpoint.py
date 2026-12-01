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
import shlex
import struct
import subprocess
import sys
import time
from pathlib import Path

ENGINE_VERSION = "1.1.0"
SCHEMA = 2
DEFAULT_POLICY = {
    "auto": True,
    "order": "easy_first",
    "stop_on": ["user_stop", "plan_complete", "unresolvable_mismatch", "verification_failure"],
    "evidence_required": True,
    "strict_evidence": False,
    "allow_exec": False,
    "max_attempts": 3,
    "lock_ttl": 120,
    "max_context_chars": 2000,
    "ev_output_bytes": 4096,
    "hash_chain": False,
    "manifest": "scoped",
    "big_file_mb": 32,
    "exec_timeout": 300,
    "quality_gates": [],
    "quality_gates_every": None,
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
GENESIS = hashlib.sha256(b"GENESIS").hexdigest()[:16]


# ---------------------------------------------------------------------------
# helpers


def _now_ts():
    return time.strftime("%Y%m%dT%H%M%S", time.localtime())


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
        return Path(path).is_file(), None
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


class CheckpointPlugin:
    """Runtime-state engine. All state lives in <workspace>/.agent/."""

    def __init__(self, workspace=None):
        self.workspace = self._resolve_workspace(workspace)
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
        lock_dir = self.agent / "lock"
        session = {"acquired": False, "warning": None, "stale_broken": False}
        try:
            lock_dir.mkdir(parents=False, exist_ok=False)
            session["acquired"] = True
            try:
                (lock_dir / "lock.json").write_text(json.dumps({
                    "pid": os.getpid(),
                    "ts": int(time.time()),
                    "command": command,
                }), encoding="utf-8")
            except Exception:
                pass
        except FileExistsError:
            try:
                data = json.loads((lock_dir / "lock.json").read_text(encoding="utf-8"))
                ts = data.get("ts") if isinstance(data, dict) else None
            except Exception:
                ts = None
            age = None
            if isinstance(ts, (int, float)):
                age = time.time() - ts
            else:
                try:
                    age = time.time() - lock_dir.stat().st_mtime
                except Exception:
                    age = None
            effective_ttl = ttl if ttl is not None else DEFAULT_POLICY["lock_ttl"]
            if age is None or age > effective_ttl:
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

    def _migrate_v1(self, raw):
        try:
            backup_name = "cp-v1-%s.json" % _now_ts()
            _atomic_write_json(self.backup_dir / backup_name, {
                "ts": int(time.time()), "cp": raw,
            })
        except Exception:
            pass
        plan = [dict(x) for x in (raw.get("p") or []) if isinstance(x, dict)]
        for i, item in enumerate(plan):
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
            "rev": 1,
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
            s = v.get("s")
            if not isinstance(s, (int, float)):
                continue
            out[k] = {
                "s": s,
                "m": v.get("m"),
                "h": v.get("h") if isinstance(v.get("h"), str) else None,
                "mode": v.get("mode") if isinstance(v.get("mode"), str) else "full",
            }
        return out, None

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
            for n in names:
                full = Path(root) / n
                if not full.is_file() and not full.is_symlink():
                    continue
                parts = [str(p) for p in root_rel.parts] if str(root_rel) != "." else []
                rel = Path(*parts, n).as_posix() if parts else Path(n).as_posix()
                if not self._is_ignored(rel):
                    files.append(rel)
        return sorted(files)

    def _workspace_files(self, state=None):
        pol = (state or {}).get("pol")
        scope = (pol or {}).get("manifest", "scoped") if isinstance(pol, dict) else "scoped"
        if scope != "scoped":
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
        if not paths:
            return self._walk_files()
        return sorted(p for p in paths if not self._is_ignored(p))

    def _hash_file(self, path, deep=False, policy=None):
        policy = policy or DEFAULT_POLICY
        big = (policy or {}).get("big_file_mb", DEFAULT_POLICY["big_file_mb"])
        size = os.path.getsize(path)
        if not deep and size > big * 1024 * 1024:
            return _hash_sampled(path), "sampled"
        return _hash_full(path), "full"

    def _build_manifest(self, state=None, store=None, deep=False, policy=None):
        store = store if store is not None else {}
        policy = policy or (state or {}).get("pol") or DEFAULT_POLICY
        entries = {}
        warnings = []
        for rel in self._workspace_files(state=state):
            full = self.workspace / rel
            try:
                st = full.stat()
            except Exception:
                entries[rel] = {"s": None, "m": None, "h": None, "mode": "full"}
                warnings.append("Unreadable: " + rel)
                continue
            prev = store.get(rel)
            if prev is not None and st.st_size == prev["s"] and int(st.st_mtime) == int(prev.get("m") or 0) and prev.get("h"):
                if prev.get("mode") == "legacy":
                    h = _hash_full(full)
                    entries[rel] = {"s": st.st_size, "m": st.st_mtime, "h": h, "mode": "full"}
                    continue
                if not deep and prev.get("mode") == "sampled":
                    entries[rel] = {"s": prev["s"], "m": prev.get("m"), "h": prev.get("h"), "mode": "sampled"}
                    continue
                if not deep and prev.get("mode") == "full":
                    entries[rel] = {"s": prev["s"], "m": prev.get("m"), "h": prev.get("h"), "mode": "full"}
                    continue
                h, mode = self._hash_file(full, deep=deep, policy=policy)
                entries[rel] = {"s": st.st_size, "m": st.st_mtime, "h": h, "mode": mode}
                continue
            try:
                h, mode = self._hash_file(full, deep=deep, policy=policy)
            except Exception:
                warnings.append("Unreadable: " + rel)
                entries[rel] = {"s": st.st_size, "m": st.st_mtime, "h": None, "mode": "full"}
                continue
            entries[rel] = {"s": st.st_size, "m": st.st_mtime, "h": h, "mode": mode}
            if prev is not None:
                warnings.append("Changed: " + rel)
        for rel in store:
            if rel in entries:
                continue
            if not (self.workspace / rel).is_file():
                entries[rel] = {"s": store[rel]["s"], "m": store[rel].get("m"), "h": store[rel].get("h"), "mode": store[rel].get("mode", "legacy")}
                warnings.append("Missing: " + rel)
        return entries, warnings

    def _write_cp(self, state):
        _atomic_write_json(self.cp_file, state)

    def _snapshot_history(self, state):
        try:
            self.history_dir.mkdir(parents=True, exist_ok=True)
            name = "%d.json" % int(time.time() * 1000)
            _atomic_write_json(self.history_dir / name, {"ts": int(time.time()), "cp": state})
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
        if not (pol or {}).get("hash_chain"):
            return None
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return GENESIS
        lines = [l for l in text.splitlines() if l.strip()]
        if not lines:
            return GENESIS
        return hashlib.sha256(lines[-1].encode("utf-8")).hexdigest()[:16]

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
        if chain_prev is not None and "chain" not in payload:
            payload = dict(payload)
            payload["chain"] = {"prev": chain_prev}
        ts = int(time.time())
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
        entries, mf_warnings = self._build_manifest(state=None, deep=False, policy=pol)

        state = {
            "v": SCHEMA, "rev": 1, "g": goal.strip(), "p": plan_list,
            "cs": first_not_done, "c": [], "sp": "", "s": "",
            "pol": pol,
            "mf": {"ok": not mf_warnings} if not mf_warnings else {"w": mf_warnings},
            "fresh": False, "err": None, "wip": None, "blockers": [],
            "tracked": [],
            "migrated": bool(migrate_from),
        }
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

    def _write_env_json(self):
        try:
            exe = sys.executable
            ver = ".".join(map(str, sys.version_info[:2]))
            _atomic_write_json(self.agent / "env.json", {
                "python": exe, "python_version": ver,
                "platform": sys.platform, "ts": int(time.time()),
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
            if not full.is_file():
                warnings.append("Missing: " + rel)
                continue
            try:
                st = full.stat()
            except Exception:
                warnings.append("Missing: " + rel)
                continue
            prev = store[rel]
            if st.st_size == prev["s"] and int(st.st_mtime) == int(prev.get("m") or 0):
                continue
            try:
                h, mode = self._hash_file(full, deep=True)
            except Exception:
                warnings.append("Changed: " + rel)
                continue
            if h != prev.get("h"):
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

    def _brief_out(self, state):
        plan = state.get("p") or []
        done = [x for x in plan if x.get("s") == "done"]
        unver = [x for x in plan if x.get("s") == "done_unverified"]
        pend = [x for x in plan if x.get("s") not in ("done", "done_unverified")]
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
        wip = state.get("wip")
        return {
            "v": state.get("v"),
            "rev": state.get("rev"),
            "g": state.get("g"),
            "cs": state.get("cs"),
            "next": {"id": next_item["id"], "d": next_item.get("d")} if next_item else None,
            "blocked": blocked,
            "counts": {"done": len(done), "done_unverified": len(unver), "pending": len(pend), "total": len(plan)},
            "wip": {"step": wip.get("step"), "intent": wip.get("intent"), "started": wip.get("started")} if isinstance(wip, dict) else None,
            "w": w if w else None,
            "workspace": str(self.workspace),
            "fresh": state.get("fresh", False),
        }

    # -- 4. verify ─────────────────────────────────────────────────────────

    def verify(self, paths=None, deep=False):
        store, _ = self._load_manifest()
        paths = list(paths or [])
        if not paths:
            paths = list(store.keys())
            if not paths:
                paths = self._workspace_files(state=None)
        results = []
        for rel in paths:
            full = self.workspace / rel
            entry = store.get(rel)
            if not full.is_file():
                results.append({
                    "path": rel, "exists": False, "size": None,
                    "mtime": None, "hash": None, "matches_manifest": False,
                })
                continue
            st = full.stat()
            reuse = entry is not None and st.st_size == entry["s"] and int(st.st_mtime) == int(entry.get("m") or 0) and entry.get("h") and entry.get("mode") != "legacy"
            if reuse:
                h = entry.get("h")
            else:
                try:
                    h, mode = self._hash_file(full, deep=deep)
                except Exception:
                    h = None
            matches = True
            if entry is not None:
                if st.st_size != entry["s"] or int(st.st_mtime) != int(entry.get("m") or 0):
                    matches = h is not None and h == entry.get("h")
                elif h != entry.get("h"):
                    matches = False
            results.append({
                "path": rel, "exists": True, "size": st.st_size,
                "mtime": st.st_mtime, "hash": h, "matches_manifest": matches,
            })
        ok = all(r["exists"] and r["matches_manifest"] for r in results)
        out = {"ok": ok, "paths": results, "workspace": str(self.workspace)}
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
        done = sum(1 for x in plan if x.get("s") in ("done", "done_unverified"))
        total = len(plan)
        next_cp = state.get("cs")
        lines.append("state: %d/%d done" % (done, total) + ("  next: %s" % next_cp if next_cp else "  (plan complete)"))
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
             clear_wip=False):
        with self._with_lock("save", ttl=(self._read_ttl() or 120)) as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session", "workspace": str(self.workspace)}
            cur, cur_kind = self._load_state()
            # CAS check inside the lock
            if base_rev is not None:
                current_rev = cur.get("rev")
                if current_rev is not None and current_rev != base_rev:
                    return {"ok": False, "err": "conflict", "current_rev": current_rev, "your_rev": base_rev}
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
            entries, manifest_warnings = self._build_manifest(state=cur, store=store, policy=pol)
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
            state = {
                "v": SCHEMA, "rev": new_rev,
                "g": goal if goal is not None else (cur.get("g") or None),
                "p": plan_list,
                "cs": cs,
                "c": new_c,
                "sp": scratchpad if scratchpad is not None else (cur.get("sp") or ""),
                "s": summary if summary is not None else (cur.get("s") or ""),
                "pol": pol,
                "mf": {"w": manifest_warnings} if manifest_warnings else {"ok": True},
                "err": None,
                "fresh": False,
                "wip": None if clear_wip else cur.get("wip"),
                "blockers": cur.get("blockers") or [],
                "tracked": cur.get("tracked") or [],
                "migrated": cur.get("migrated") or False,
            }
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
                return cur["pol"].get("lock_ttl", 120)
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

    def approve(self, step_id, by, note=None):
        if not isinstance(by, str) or not by.strip():
            return {"ok": False, "error": "by is required"}
        cur, kind = self._load_state()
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
        with self._with_lock("approve", ttl=cur["pol"].get("lock_ttl", 120) if isinstance(cur.get("pol"), dict) else 120) as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            ref = self._append_evidence(step_id, "approval",
                                        {"by": by.strip(), "note": note or "",
                                         "at": int(time.time())},
                                        src="user", policy=cur.get("pol"),
                                        chain_prev=self._chain_prev(cur.get("pol")))
            return {"ok": True, "step": step_id, "src": "user", "ev_ref": "ev:%d" % ref,
                    "by": by.strip()}

    # -- 6. begin / reconcile / finish ────────────────────────────────────

    def begin(self, intent=None, step_id=None):
        with self._with_lock("begin") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._begin_body(intent=intent, step_id=step_id)

    def _begin_body(self, intent=None, step_id=None):
        cur, kind = self._load_state()
        plan = cur.get("p") or []
        pol = cur.get("pol") or DEFAULT_POLICY
        if not step_id:
            step_id = self._next_step(plan)
        if step_id is None:
            return {"ok": False, "error": "no pending step to begin"}
        step = next((x for x in plan if x.get("id") == step_id), None)
        if step is None:
            return {"ok": False, "error": "unknown step: " + str(step_id)}
        if isinstance(cur.get("wip"), dict) and cur["wip"].get("step") == step_id:
            return {"ok": True, "step": step_id, "wip": cur["wip"], "deduplicated": True}
        wip = {"step": step_id, "intent": intent or "", "started": int(time.time())}
        state = dict(cur)
        state["wip"] = wip
        state["rev"] = (cur.get("rev") or 1) + 1
        _atomic_write_json(self.cp_file, state)
        return {"ok": True, "step": step_id, "wip": wip, "rev": state["rev"]}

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

    def finish(self, step_id=None, notes=None, allow_exec=False, confirm_migrated=False):
        cur, kind = self._load_state()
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
        )
        result["step"] = step_id
        return result

    # -- 7. next ──────────────────────────────────────────────────────────

    def next(self):
        cur, kind = self._load_state()
        plan = cur.get("p") or []
        done_ids = {x["id"] for x in plan if x.get("s") in ("done", "done_unverified")}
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

    def block(self, step_id, reason=""):
        with self._with_lock("block") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._block_body(step_id=step_id, reason=reason)

    def _block_body(self, step_id, reason=""):
        cur, kind = self._load_state()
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

    def unblock(self, step_id):
        with self._with_lock("unblock") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._unblock_body(step_id=step_id)

    def _unblock_body(self, step_id):
        cur, kind = self._load_state()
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

    def track(self, paths):
        with self._with_lock("track") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._track_body(paths=paths)

    def _track_body(self, paths):
        cur, kind = self._load_state()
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

    def untrack(self, paths):
        with self._with_lock("untrack") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session"}
            return self._untrack_body(paths=paths)

    def _untrack_body(self, paths):
        cur, kind = self._load_state()
        drop = {str(p).strip().replace("\\", "/") for p in (paths or [])}
        tracked = [t for t in (cur.get("tracked") or []) if t not in drop]
        state = dict(cur)
        state["tracked"] = tracked
        state["rev"] = (cur.get("rev") or 1) + 1
        self._write_cp(state)
        return {"ok": True, "tracked": tracked, "rev": state["rev"]}

    # -- 10. doctor / restore / diff / evidence ────────────────────────────

    def doctor(self, repair=False):
        state, kind = self._load_state()
        warnings = []
        errors = []
        # manifest/cp consistency
        if kind == "corrupt":
            errors.append("cp.json corrupt — preserved in .agent/backup/")
        store, mf_err = self._load_manifest()
        warnings.extend(self._manifest_warnings(store))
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
            try:
                data = json.loads((lock / "lock.json").read_text(encoding="utf-8"))
                ts = data.get("ts")
                age = (time.time() - ts) if isinstance(ts, (int, float)) else None
            except Exception:
                age = None
            if age is None or age > (state.get("pol") or DEFAULT_POLICY).get("lock_ttl", 120):
                warnings.append("stale lock present (will be broken on next op)")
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
            return {"ok": True, "repaired": True, "warnings": warnings,
                    "errors": errors, "notes": ["plan normalized; corrupt file preserved"] if kind == "corrupt" else []}
        return {"ok": not errors, "warnings": warnings, "errors": errors, "repaired": False}

    def restore(self, to=None):
        if not self.history_dir.exists():
            return {"ok": False, "error": "history dir missing"}
        snaps = sorted(self.history_dir.glob("*.json"), key=lambda p: p.name)
        if not snaps:
            return {"ok": False, "error": "no snapshots"}
        if to is not None and snaps:
            # pick latest snap at or before target timestamp
            target = float(to)
            cand = [s for s in snaps if _snapshot_ts(s) <= target]
            if cand:
                chosen = cand[-1]
            else:
                chosen = snaps[0]
        else:
            chosen = snaps[-1]
        obj, err = _load_json(chosen)
        if err is not None or not isinstance(obj, dict) or "cp" not in obj:
            return {"ok": False, "error": "corrupt snapshot: %s" % chosen.name}
        state = obj.get("cp")
        if not isinstance(state, dict):
            return {"ok": False, "error": "corrupt snapshot: %s" % chosen.name}
        # preserve current state
        state2 = dict(state)
        state2["rev"] = (state2.get("rev") or 1) + 1
        self._write_cp(state2)
        return {"ok": True, "restored_from": chosen.name, "rev": state2.get("rev"),
                "workspace": str(self.workspace)}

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
    )
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_verify(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.verify(paths=args.paths, deep=args.deep)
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
    result = plugin.approve(args.step, args.by, args.note)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_begin(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.begin(intent=args.intent, step_id=args.step)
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
                           confirm_migrated=args.confirm_migrated)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_next(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.next()
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_block(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.block(args.step, args.reason)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_unblock(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.unblock(args.step)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_track(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.track(args.paths)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_untrack(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.untrack(args.paths)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_doctor(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.doctor(repair=args.repair)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_restore(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.restore(to=args.to)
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
    p.add_argument("--workspace", default=".")

    # begin
    p = sub.add_parser("begin", help="start a step (record wip)")
    p.add_argument("--step", default=None, help="step id (default: next eligible)")
    p.add_argument("--intent", default=None)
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
    p.add_argument("--workspace", default=".")

    # next
    p = sub.add_parser("next", help="return next eligible step")
    p.add_argument("--workspace", default=".")

    # block / unblock
    p = sub.add_parser("block", help="mark a step blocked")
    p.add_argument("--step", required=True)
    p.add_argument("--reason", default="")
    p.add_argument("--workspace", default=".")

    p = sub.add_parser("unblock", help="unmark a step blocked")
    p.add_argument("--step", required=True)
    p.add_argument("--workspace", default=".")

    # track / untrack
    p = sub.add_parser("track", help="track explicit paths")
    p.add_argument("--paths", nargs="+", required=True)
    p.add_argument("--workspace", default=".")

    p = sub.add_parser("untrack", help="untrack explicit paths")
    p.add_argument("--paths", nargs="+", required=True)
    p.add_argument("--workspace", default=".")

    # doctor
    p = sub.add_parser("doctor", help="validate/repair state")
    p.add_argument("--repair", action="store_true", help="repair state")
    p.add_argument("--workspace", default=".")

    # restore
    p = sub.add_parser("restore", help="restore from a historical snapshot")
    p.add_argument("--to", default=None, help="target timestamp (seconds)")
    p.add_argument("--workspace", default=".")

    # diff
    p = sub.add_parser("diff", help="diff two states")
    p.add_argument("--from", dest="from_rev", type=int, default=None)
    p.add_argument("--to", type=int, default=None)
    p.add_argument("--workspace", default=".")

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
        "evidence": _cmd_evidence,
    }
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
