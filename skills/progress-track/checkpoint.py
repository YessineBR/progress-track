#!/usr/bin/env python3
"""progress-track checkpoint engine — self-contained, pure stdlib.

One source of truth for long-term plan state. Works with or without git, with
or without user context, and survives crashes, restarts and context compaction.
Runtime state lives in <workspace>/.agent/ and NEVER in this skill folder.

Usage:
    python checkpoint.py init   [--goal G] [--plan-file F] [--policy-file F]
                                [--migrate-from PATH] [--force] [--workspace DIR]
    python checkpoint.py load   [--workspace DIR]
    python checkpoint.py save   --input F|-   [--workspace DIR]
    python checkpoint.py verify [--paths P [P ...]] [--workspace DIR]
    python checkpoint.py status [--workspace DIR]

Run via class use:  CheckpointPlugin(workspace).init/load/save/verify
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

VERSION = 1
DEFAULT_POLICY = {
    "auto": True,
    "order": "easy_first",
    "stop_on": ["user_stop", "plan_complete", "unresolvable_mismatch", "verification_failure"],
    "evidence_required": True,
}
VALID_STATUSES = ("done", "in_progress", "pending", "blocked")
VALID_SPEC_TYPES = ("test", "artifact", "approval")
MAX_HISTORY = 10
SKIP_DIRS = (".agent", ".git")
OLD_RECORDS = ("docs/progress.md", "PROGRESS.md", "TODO.md", "CHECKPOINTS.md")


# -----------------------------------------------------------------------
# helpers

def _now_ts():
    return time.strftime("%Y%m%dT%H%M%S", time.localtime())


def _hash16(path):
    """SHA-256 of file contents, truncated to 16 hex chars. Read in 8KB chunks."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(8192)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()[:16]


def _read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except Exception:
        return None


def _load_json(path):
    """(obj, err) — err is None on success. Never raises."""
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


def _atomic_write_json(path, obj):
    """Atomic JSON write: tmp file + fsync + os.replace. Crash-safe."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _ensure_dirs(agent_dir):
    for sub in ("", "history", "backup"):
        (agent_dir / sub).mkdir(parents=True, exist_ok=True)


def _git_available(ws):
    """True if git is on PATH and the workspace is inside a work tree."""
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
    """Best-effort HEAD hash; None on any failure. Never raises."""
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


# -----------------------------------------------------------------------
# engine


class CheckpointPlugin:
    """Runtime-state engine. All state lives in <workspace>/.agent/."""

    def __init__(self, workspace=None):
        self.workspace = Path(workspace or ".").resolve()
        self.agent = self.workspace / ".agent"
        self.cp_file = self.agent / "cp.json"
        self.mf_file = self.agent / "mf.json"
        self.ev_file = self.agent / "ev.log"
        self.history_dir = self.agent / "history"
        self.backup_dir = self.agent / "backup"

    # -- loaders ─────────────────────────────────────────────────────────

    def _load_state(self):
        """Read + validate cp.json. Returns (state, err_kind). Never raises."""
        if not self.cp_file.exists():
            return self._fresh_state(), "missing"
        obj, err = _load_json(self.cp_file)
        if err is not None:
            return self._fresh_state(err), "corrupt"
        if not isinstance(obj, dict) or obj.get("v") is None:
            return self._fresh_state("cp.json missing 'v'"), "corrupt"
        state = self._normalize_state(obj)
        return state, "ok"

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
            })
        return {
            "v": obj.get("v", VERSION),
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
        }

    def _fresh_state(self, err=None):
        return {
            "v": VERSION, "g": None, "p": [], "cs": None, "c": [],
            "sp": "", "s": "", "pol": dict(DEFAULT_POLICY),
            "mf": {"ok": True}, "err": err, "fresh": True,
        }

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
            out[k] = {"s": s, "m": v.get("m"), "h": v.get("h") if isinstance(v.get("h"), str) else None}
        return out, None

    def _manifest_warnings(self, store):
        """Fresh warnings vs the current filesystem. Never silently fixes."""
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
                continue  # reused; nothing to report
            try:
                h = _hash16(full)
            except Exception:
                warnings.append("Changed: " + rel)
                continue
            if h != prev.get("h"):
                warnings.append("Changed: " + rel)
        return warnings

    def _workspace_files(self):
        files = []
        for root, dirs, names in os.walk(self.workspace):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            root_rel = Path(root).relative_to(self.workspace)
            for n in names:
                full = Path(root) / n
                if not full.is_file():
                    continue
                parts = [str(p) for p in root_rel.parts if p not in SKIP_DIRS] if str(root_rel) != "." else []
                rel = Path(*parts, n).as_posix() if parts else Path(n).as_posix()
                files.append(rel)
        return sorted(files)

    def _build_manifest(self, store=None):
        """Walk workspace; return (entries, warnings). O(changed_files)."""
        store = store if store is not None else {}
        entries = {}
        warnings = []
        for rel in self._workspace_files():
            full = self.workspace / rel
            try:
                st = full.stat()
            except Exception:
                continue
            prev = store.get(rel)
            if prev is not None and st.st_size == prev["s"] and int(st.st_mtime) == int(prev.get("m") or 0):
                entries[rel] = {"s": prev["s"], "m": prev.get("m"), "h": prev.get("h")}
                continue
            try:
                h = _hash16(full)
            except Exception:
                warnings.append("Unreadable: " + rel)
                continue
            entries[rel] = {"s": st.st_size, "m": st.st_mtime, "h": h}
            if prev is not None:
                warnings.append("Changed: " + rel)
        for rel in store:
            if rel in entries:
                continue
            # tracked but now gone: keep the entry so the warning persists
            if not (self.workspace / rel).is_file():
                entries[rel] = {"s": store[rel]["s"], "m": store[rel].get("m"), "h": store[rel].get("h")}
                warnings.append("Missing: " + rel)
        return entries, warnings

    def _snapshot_history(self, cp):
        try:
            self.history_dir.mkdir(parents=True, exist_ok=True)
            name = f"{int(time.time() * 1000)}.json"
            _atomic_write_json(self.history_dir / name, {"ts": int(time.time()), "cp": cp})
            snaps = sorted(self.history_dir.glob("*.json"), key=lambda p: p.name)
            for old in snaps[:-MAX_HISTORY]:
                try:
                    old.unlink()
                except Exception:
                    pass
        except Exception:
            pass

    def _evidence_refs(self, step_ids=None):
        """Map step_id -> "ev.log:A-B" or "ev.log:N" (or None). O(log lines)."""
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return {}
        refs = {}
        for i, line in enumerate(text.splitlines(), start=1):
            if not line:
                continue
            parts = line.split("] ", 1)
            if len(parts) != 2:
                continue
            rest = parts[1].split(" ", 2)
            if len(rest) < 2:
                continue
            sid = rest[0]
            if step_ids is not None and sid not in step_ids:
                continue
            refs.setdefault(sid, []).append(i)
        out = {}
        for sid, nums in refs.items():
            first, last = nums[0], nums[-1]
            out[sid] = f"ev.log:{first}" if first == last else f"ev.log:{first}-{last}"
        return out

    def _append_evidence(self, step_id, etype, data):
        ts = int(time.time())
        line = f"[{ts}] {step_id} {etype} " + json.dumps(
            data if isinstance(data, dict) else {"data": data},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        try:
            self.ev_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.ev_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def _write_cp(self, state):
        _atomic_write_json(self.cp_file, state)

    def _next_step(self, plan):
        for item in plan or []:
            if isinstance(item, dict) and item.get("s") != "done":
                return item["id"]
        return None

    def _validate_policy(self, pol):
        merged = dict(DEFAULT_POLICY)
        if isinstance(pol, dict):
            for k, v in pol.items():
                merged[k] = v
        if not isinstance(merged.get("stop_on"), list):
            merged["stop_on"] = list(DEFAULT_POLICY["stop_on"])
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
                return f"duplicate plan id: {iid}"
            ids.add(iid)
            if not isinstance(item.get("d"), str) or not item["d"].strip():
                return f"plan item {iid} missing description"
            st = item.get("s", "pending")
            if st not in VALID_STATUSES:
                return f"plan item {iid} has invalid status: {st}"
            vspec = item.get("v")
            if vspec is not None and (not isinstance(vspec, dict) or vspec.get("type") not in VALID_SPEC_TYPES):
                return f"plan item {iid} has invalid verification spec"
        return None

    # -- 1. init ──────────────────────────────────────────────────────────

    def init(self, goal=None, plan=None, policy=None, migrate_from=None, force=False):
        warnings = []
        cur, kind = self._load_state()

        if self.cp_file.exists() and not force:
            if kind == "ok":
                return {
                    "ok": True,
                    "already_initialized": True,
                    "state": self.load(),
                }
            # corrupt cp.json: fall through to reinit
            warnings.append("corrupt cp.json; reinitializing")

        _ensure_dirs(self.agent)

        # migration scaffold — copy recorded record, keep the original intact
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

        # detection report
        old_records = self._find_old_records()
        git = _git_available(self.workspace)
        report = {
            "ok": True,
            "git": git,
            "old_records": old_records,
            "existing_cp": self.cp_file.exists(),
            "workspace": str(self.workspace),
            "next_action": None,
        }

        pol = self._validate_policy(policy) if policy is not None else None

        # no plan provided: goal optional, write empty template
        if plan is None:
            # fresh (or forced) no-plan init: write empty template
            empty = self._fresh_state()
            if isinstance(goal, str) and goal.strip():
                empty["g"] = goal.strip()
            empty["pol"] = pol or dict(DEFAULT_POLICY)
            self._write_cp(empty)
            report["next_action"] = "migrate" if old_records else "baseline"
            return {
                **report,
                "migration_warnings": warnings,
                "already_initialized": False,
            }

        # full init path
        plan_list = plan if isinstance(plan, list) else []
        err = self._validate_plan(plan_list)
        if err:
            return {"ok": False, "error": err, "workspace": str(self.workspace)}
        if not isinstance(goal, str) or not goal.strip():
            return {"ok": False, "error": "goal is required when plan is provided", "workspace": str(self.workspace)}

        pol = pol or dict(DEFAULT_POLICY)
        plan_list = [dict(x) for x in plan_list]
        first_not_done = self._next_step(plan_list)

        state = {
            "v": VERSION,
            "g": goal.strip(),
            "p": plan_list,
            "cs": first_not_done,
            "c": [],
            "sp": "",
            "s": "",
            "pol": pol,
            "mf": {"ok": True},
            "fresh": False,
            "err": None,
        }

        entries, mf_warnings = self._build_manifest()
        state["mf"] = {"ok": not mf_warnings} if not mf_warnings else {"w": mf_warnings}
        self._write_cp(state)
        _atomic_write_json(self.mf_file, entries)

        self._append_evidence("init", "bootstrap", {"goal": goal.strip(), "plan_count": len(plan_list)})
        self._snapshot_history(state)

        return {
            "ok": True,
            "already_initialized": False,
            "workspace": str(self.workspace),
            "goal": goal.strip(),
            "plan": plan_list,
            "policy": pol,
            "next_action": first_not_done,
            "git": git,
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

    # -- 2. load ──────────────────────────────────────────────────────────

    def load(self):
        state, kind = self._load_state()
        warnings = []

        if kind == "corrupt":
            self._preserve_corrupted()

        store, mf_err = self._load_manifest()
        warnings.extend(self._manifest_warnings(store))

        out = dict(state)
        # re-derive line refs for completed entries from the current log
        if out.get("c"):
            refs = self._evidence_refs({c["id"] for c in out["c"]})
            for entry in out["c"]:
                entry["l"] = refs.get(entry["id"])
        out["pol"] = dict(state.get("pol") or DEFAULT_POLICY)
        out["mf"] = {"w": warnings} if warnings else {"ok": True}
        if kind == "missing":
            out["err"] = None
            out["fresh"] = True
        elif kind == "corrupt":
            out["err"] = "corrupt cp.json; using fresh template"
            out["fresh"] = True
        if mf_err and not self.mf_file.exists():
            # manifest never existed yet — not an error, but note it
            pass
        return out

    def _preserve_corrupted(self):
        try:
            dest = self.backup_dir / ("cp-corrupt." + _now_ts() + ".json")
            shutil.copy2(self.cp_file, dest)
        except Exception:
            pass

    # -- 3. save ──────────────────────────────────────────────────────────

    def save(self, goal=None, plan=None, current_step=None, completed=None,
             scratchpad=None, summary=None, evidence=None, policy=None):
        cur, cur_kind = self._load_state()
        gate_warnings = []
        manifest_warnings = []

        # policy
        if policy is not None:
            pol = self._validate_policy(policy)
        elif isinstance(cur.get("pol"), dict):
            pol = dict(DEFAULT_POLICY)
            for k, v in cur["pol"].items():
                pol[k] = v
        else:
            pol = dict(DEFAULT_POLICY)

        # plan
        if plan is not None:
            if not isinstance(plan, list):
                return {"ok": False, "error": "plan must be a list", "workspace": str(self.workspace)}
            err = self._validate_plan(plan)
            if err:
                return {"ok": False, "error": err, "workspace": str(self.workspace)}
            plan_list = [dict(x) for x in plan]
        else:
            plan_list = [dict(x) for x in (cur.get("p") or [])]

        # gate: done without evidence -> downgrade
        evidence = list(evidence or [])
        completed_ids = {c["id"] for c in (cur.get("c") or [])}
        evidence_ids = set()
        for e in evidence:
            if isinstance(e, dict) and isinstance(e.get("step_id"), str):
                evidence_ids.add(e["step_id"])
        for item in plan_list:
            if item.get("s") == "done":
                if item["id"] in evidence_ids or item["id"] in completed_ids:
                    continue
                item["s"] = "in_progress"
                gate_warnings.append("%s: done without evidence — downgraded to in_progress" % item["id"])

        # completed: NEW completions only
        new_completed = []
        for entry in completed or []:
            if not isinstance(entry, dict):
                continue
            cid = entry.get("id")
            if not isinstance(cid, str) or not cid:
                continue
            if cid in completed_ids:
                continue
            e = entry.get("e") if isinstance(entry.get("e"), str) else ""
            new_completed.append({"id": cid, "e": e})
            completed_ids.add(cid)

        # evidence lines
        for entry in evidence:
            try:
                sid = entry.get("step_id") or "unknown"
                etype = entry.get("type") or "note"
                data = entry.get("data")
                self._append_evidence(sid if isinstance(sid, str) else "unknown",
                                     etype if isinstance(etype, str) else "note",
                                     data if isinstance(data, dict) else {"data": data})
            except Exception as e:
                gate_warnings.append("evidence append failed: %s" % e)

        # current_step: explicit wins, else derive first not-done
        cs = current_step if current_step is not None else None
        if cs is None:
            cs = self._next_step(plan_list)

        # manifest
        store, _ = self._load_manifest()
        entries, manifest_warnings = self._build_manifest(store)

        # completed: merge with prior, refresh l from ev.log scan
        new_c = [dict(e) for e in (cur.get("c") or [])]
        for entry in new_completed:
            if any(c["id"] == entry["id"] for c in new_c):
                continue
            new_c.append({"id": entry["id"], "e": entry.get("e") or "", "l": None})
        refs = self._evidence_refs({c["id"] for c in new_c})
        for entry in new_c:
            entry["l"] = refs.get(entry["id"])

        state = {
            "v": VERSION,
            "g": goal if goal is not None else (cur.get("g") or None),
            "p": plan_list,
            "cs": cs,
            "c": new_c,
            "sp": scratchpad if scratchpad is not None else (cur.get("sp") or ""),
            "s": summary if summary is not None else (cur.get("s") or ""),
            "pol": pol,
            "mf": {"w": manifest_warnings} if manifest_warnings else {"ok": True},
            "fresh": False,
            "err": None,
        }
        self._write_cp(state)
        _atomic_write_json(self.mf_file, entries)
        self._snapshot_history(state)
        warnings = gate_warnings + manifest_warnings
        return {
            "ok": True,
            "cs": cs,
            "n_completed": len(new_c),
            "n_files": len(entries),
            "w": warnings if warnings else None,
        }

    # -- 4. verify ──────────────────────────────────────────────────────────

    def verify(self, paths=None):
        store, _ = self._load_manifest()
        paths = list(paths or [])
        if not paths:
            paths = list(store.keys())
            if not paths:
                paths = self._workspace_files()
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
            reuse = entry is not None and st.st_size == entry["s"] and int(st.st_mtime) == int(entry.get("m") or 0)
            h = entry.get("h") if reuse else None
            if h is None:
                try:
                    h = _hash16(full)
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
        out = {"ok": ok, "paths": results}
        head = _git_head(self.workspace)
        if head:
            out["git"] = {"head": head}
        return out

    # -- 5. status (CLI only) ───────────────────────────────────────────────

    def status(self):
        state = self.load()
        lines = []
        g = state.get("g")
        lines.append(f"goal: {g}" if g else "goal: (none)")
        plan = state.get("p") or []
        done = sum(1 for x in plan if x.get("s") == "done")
        total = len(plan)
        next_cp = state.get("cs")
        lines.append(f"state: {done}/{total} done" + (f"  next: {next_cp}" if next_cp else "  (plan complete)"))
        for item in plan:
            line = f"{item['id']:<6} {item.get('s', '?'):<12} {item.get('d', '')}"
            if item.get("s") == "done":
                line += "  — evidence in ev.log"
            lines.append(line)
        if not plan:
            lines.append("(empty plan — run init)")
        mf = state.get("mf") or {}
        if isinstance(mf, dict) and mf.get("w"):
            for w in mf["w"]:
                lines.append(f"! {w}")
        if state.get("err"):
            lines.append(f"! {state['err']}")
        return "\n".join(lines)


# -----------------------------------------------------------------------
# CLI


def _print_json(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True))


def _resolve_input_path(value, workspace):
    if isinstance(value, str) and value != "-" and not Path(value).is_absolute():
        value = str((Path(workspace).resolve() / value))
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

    goal = args.goal
    plan = None
    policy = None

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
                         migrate_from=args.migrate_from, force=args.force)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_load(args):
    plugin = CheckpointPlugin(args.workspace)
    state = plugin.load()
    _print_json(state)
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
    )
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_verify(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.verify(paths=args.paths)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_status(args):
    plugin = CheckpointPlugin(args.workspace)
    print(plugin.status())
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="progress-track checkpoint engine (self-contained, stdlib only)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="initialize or migrate a checkpoint state")
    p.add_argument("--goal", default=None, help="project goal")
    p.add_argument("--plan-file", default=None, metavar="F", help="JSON plan file, or '-' for stdin")
    p.add_argument("--policy-file", default=None, metavar="F", help="JSON policy file, or '-' for stdin")
    p.add_argument("--migrate-from", default=None, metavar="PATH", help="old record path to back up and migrate from")
    p.add_argument("--force", action="store_true", help="reinitialize even if cp.json exists")
    p.add_argument("--workspace", default=".", help="project workspace (default: cwd)")

    q = sub.add_parser("load", help="load current checkpoint state")
    q.add_argument("--workspace", default=".", help="project workspace")

    s = sub.add_parser("save", help="save checkpoint state")
    s.add_argument("--input", required=True, metavar="F", help="JSON file or '-' for stdin")
    s.add_argument("--workspace", default=".", help="project workspace")

    v = sub.add_parser("verify", help="verify tracked files against the manifest")
    v.add_argument("--paths", nargs="*", default=None, help="paths to verify (optional)")
    v.add_argument("--workspace", default=".", help="project workspace")

    t = sub.add_parser("status", help="print one line per checkpoint")
    t.add_argument("--workspace", default=".", help="project workspace")

    args = parser.parse_args(argv)

    handlers = {
        "init": _cmd_init,
        "load": _cmd_load,
        "save": _cmd_save,
        "verify": _cmd_verify,
        "status": _cmd_status,
    }
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
