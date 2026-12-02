"""Migrate command: command functions (take the plugin)."""
import json
import shutil
import time
from pathlib import Path

from .constants import (
    SCHEMA,
    DEFAULT_POLICY,
    _MIGRATE_KNOWN_FILES,
    _MIGRATE_SCAN_EXCLUDE,
    _MIGRATE_MAX_CANDIDATES,
)
from . import io
from .io import _atomic_write_json, _read_stdin, _read_text
from .migration import (
    _parse,
    _classify_format,
    _preview,
    _strip_backup_ts,
    _unique_backup_name,
)

# ─── migrate command (takes the plugin) ───────────────────────────────────────────────


def scan_candidates(plugin):
    ws = plugin.workspace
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
            fmt, _conf = _classify_format(text)
            seen.add(rel)
            found.append(rel)
    return found


def detect(plugin):
    """Scan the workspace for candidate progress tracking files."""
    candidates = []
    for rel in scan_candidates(plugin):
        text = _read_text(plugin.workspace / rel)
        if text is None:
            continue
        fmt, conf = _classify_format(text)
        candidates.append({
            "path": rel, "format": fmt, "confidence": conf,
            "preview": _preview(text),
        })
    candidates.sort(key=lambda c: (-c["confidence"], c["path"]))
    return {
        "ok": True,
        "workspace": str(plugin.workspace),
        "count": len(candidates),
        "candidates": candidates[:_MIGRATE_MAX_CANDIDATES],
    }


def load_backup_manifest(plugin):
    try:
        obj = json.loads((plugin.backup_dir / "migrations.json").read_text(encoding="utf-8"))
    except Exception:
        return []
    return obj if isinstance(obj, list) else []


def list_backups(plugin):
    """List migration backups with original location and creation time."""
    backups = []
    manifest = load_backup_manifest(plugin)
    by_name = {e.get("backup"): e for e in manifest if isinstance(e, dict)}
    if plugin.backup_dir.is_dir():
        for p in sorted(plugin.backup_dir.iterdir()):
            if not p.is_file() or p.name == "migrations.json":
                continue
            entry = by_name.get(p.name)
            if entry:
                original = entry.get("original")
                migrated_at = entry.get("migrated_at")
            else:
                original = _strip_backup_ts(p.name)
                migrated_at = int(p.stat().st_mtime)
            backups.append({
                "original": original,
                "migrated_at": migrated_at,
                "backup_path": str(p),
            })
    return {"ok": True, "workspace": str(plugin.workspace),
            "count": len(backups), "backups": backups}


def resolve_target(plugin, to):
    if to is None:
        return plugin.cp_file
    t = Path(to)
    if not t.is_absolute():
        t = (plugin.workspace / to).resolve()
    return t


def from_(plugin, source=None, to=None, dry_run=False, force=False, stdin_mode=False):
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
                    "workspace": str(plugin.workspace)}
        src = Path(source)
        if not src.is_absolute():
            src = (plugin.workspace / source).resolve()
        if not src.is_file():
            return {"ok": False, "error": "source not found: " + str(source),
                    "workspace": str(plugin.workspace)}
        text = _read_text(src)
        if text is None:
            return {"ok": False, "error": "source is not a readable file: " + str(source),
                    "workspace": str(plugin.workspace)}
        try:
            rel_label = src.relative_to(plugin.workspace).as_posix()
        except Exception:
            rel_label = str(src)
        src_label = rel_label
        src_abs = src
        fallback_goal = Path(rel_label).stem
    goal, steps, completed, warnings = _parse(text, fallback_goal)
    if not steps:
        warnings.append("No steps found")
        return {"ok": False, "error": "no steps found in source",
                "warnings": warnings, "workspace": str(plugin.workspace)}
    if dry_run:
        return {
            "ok": True, "dry_run": True,
            "workspace": str(plugin.workspace),
            "goal": goal,
            "plan": {"goal": goal, "steps": steps},
            "warnings": warnings,
        }
    with plugin._with_lock("migrate") as session:
        if session.get("warning") == "lock held by active session":
            return {"ok": False, "error": "lock held by active session",
                    "workspace": str(plugin.workspace)}
        if plugin.cp_file.exists() and not force:
            return {
                "ok": True, "already_initialized": True,
                "state": plugin.load(),
                "warnings": warnings,
                "workspace": str(plugin.workspace),
                "note": "existing state; pass --force to overwrite",
            }
        if plugin.cp_file.exists() and force:
            try:
                cur, _kind = plugin._load_state()
                _atomic_write_json(plugin.backup_dir / ("cp-overwrite-%s.json" % int(time.time())), cur)
            except Exception:
                pass
        cp_target = resolve_target(plugin, to)
        mf_target = cp_target.parent / "mf.json"
        io._ensure_dirs(plugin.agent)
        try:
            existing = {f.name for f in plugin.backup_dir.iterdir()} if plugin.backup_dir.exists() else set()
            if stdin_mode:
                backup_name = _unique_backup_name(existing, "stdin.txt.%s" % int(time.time()))
                (plugin.backup_dir / backup_name).write_text(text, encoding="utf-8")
            else:
                backup_name = _unique_backup_name(existing, "%s.%s" % (src_abs.name, int(time.time())))
                shutil.copy2(src_abs, plugin.backup_dir / backup_name)
        except Exception as e:
            warnings.append("migration backup failed: %s" % e)
            backup_name = None
        migrated_at = int(time.time())
        try:
            manifest = load_backup_manifest(plugin)
            manifest.append({
                "backup": backup_name, "original": src_label,
                "migrated_at": migrated_at,
            })
            _atomic_write_json(plugin.backup_dir / "migrations.json", manifest)
        except Exception as e:
            warnings.append("migration manifest failed: %s" % e)
        pol = dict(DEFAULT_POLICY)
        state = {
            "v": SCHEMA, "rev": 1, "g": goal, "p": steps,
            "cs": plugin._next_step(steps), "c": completed,
            "sp": "", "s": "",
            "pol": pol,
            "mf": {"ok": True}, "err": None, "fresh": False,
            "wip": None, "blockers": [], "tracked": [],
            "migrated": True,
            "plan_origin": "user",
        }
        try:
            entries, mf_warnings = plugin._build_manifest(state=state, deep=False, policy=pol)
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
                    "workspace": str(plugin.workspace)}
        plugin._write_env_json()
        plugin._ensure_gitignore_agent()
        plugin._snapshot_history(state)
        try:
            plugin._append_evidence("migration", "migration", {
                "from": src_label, "steps": len(steps),
                "warnings": len(warnings),
            }, src="migration", policy=pol, chain_prev=plugin._chain_prev(pol))
        except Exception:
            pass
        return {
            "ok": True,
            "workspace": str(plugin.workspace),
            "goal": goal,
            "migrated_steps": len(steps),
            "next_action": state.get("cs"),
            "warnings": warnings if warnings else [],
            "backup": backup_name,
        }


def restore(plugin, backup):
    """Restore the original file content from a backup."""
    if not backup:
        return {"ok": False, "error": "--restore requires a backup name or path",
                "workspace": str(plugin.workspace)}
    resolved = None
    candidates = [Path(backup)]
    if not Path(backup).is_absolute():
        candidates.append(plugin.backup_dir / backup)
    for c in candidates:
        if c.is_file():
            resolved = c
            break
    if resolved is None:
        return {"ok": False, "error": "unknown backup: " + str(backup),
                "workspace": str(plugin.workspace)}
    with plugin._with_lock("migrate-restore") as session:
        if session.get("warning") == "lock held by active session":
            return {"ok": False, "error": "lock held by active session",
                    "workspace": str(plugin.workspace)}
        manifest = load_backup_manifest(plugin)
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
            target = (plugin.workspace / original).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(resolved, target)
        except Exception as e:
            return {"ok": False, "error": "restore failed: %s" % e,
                    "workspace": str(plugin.workspace)}
        return {"ok": True, "workspace": str(plugin.workspace),
                "restored_path": str(target), "backup": resolved.name}


__all__ = [
    "scan_candidates", "detect", "load_backup_manifest", "list_backups",
    "resolve_target", "from_", "restore",
]
