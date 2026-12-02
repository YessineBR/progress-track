"""File manifest, hashing, tracking, ignore rules, directory handling."""
import fnmatch
import hashlib
import os
from pathlib import Path

from .constants import DEFAULT_IGNORERS, DEFAULT_POLICY
from .io import _read_text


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


def ignore_rules(workspace):
    """List of (kind, pattern) rule pairs from DEFAULT_IGNORERS + .gitignore."""
    rules = []
    for pat in DEFAULT_IGNORERS:
        rules.append(("exclude", pat))
    text = _read_text(workspace / ".gitignore")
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


def is_ignored_rel(workspace, rel):
    return _is_ignored_rel(rel, ignore_rules(workspace))


def walk_files(workspace):
    """Walk the workspace, honoring ignore rules (.agent/.git excluded)."""
    workspace = Path(workspace)
    files = []
    for root, dirs, names in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in (".agent", ".git")]
        root_rel = Path(root).relative_to(workspace)
        if str(root_rel) != "." and is_ignored_rel(workspace, root_rel.as_posix()):
            continue
        parts = [str(p) for p in root_rel.parts] if str(root_rel) != "." else []
        for n in dirs:
            rel = Path(*parts, n).as_posix() if parts else Path(n).as_posix()
            if not is_ignored_rel(workspace, rel):
                files.append(rel)
        for n in names:
            full = Path(root) / n
            if not full.is_file() and not full.is_symlink():
                continue
            rel = Path(*parts, n).as_posix() if parts else Path(n).as_posix()
            if not is_ignored_rel(workspace, rel):
                files.append(rel)
    return sorted(files)


def normalize_manifest_entry(v):
    """Normalize a raw manifest entry to new format."""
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


def hash_file(path, deep=False, policy=None):
    policy = policy or DEFAULT_POLICY
    big = (policy or {}).get("big_file_mb", DEFAULT_POLICY["big_file_mb"])
    if Path(path).is_dir():
        return None, "full"
    size = os.path.getsize(path)
    if not deep and size > big * 1024 * 1024:
        return _hash_sampled(path), "sampled"
    return _hash_full(path), "full"


__all__ = [
    "_hash_full", "_hash_sampled", "_is_ignored_rel", "ignore_rules",
    "is_ignored_rel", "walk_files", "normalize_manifest_entry", "hash_file",
]
