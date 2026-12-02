"""Checkpoint engine: CheckpointPlugin class, state transitions, plan/step logic."""
import contextlib
import hashlib
import json
import os
import shutil
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import evidence, io, lock, manifest, metrics, migration_commands as migration, schema
from .constants import (
    DEFAULT_POLICY,
    MAX_HISTORY,
    OLD_RECORDS,
    SCHEMA,
    VALID_STATUSES,
    _INSTALL_HARNESSES,
    _RULE_MARK_END,
    _RULE_MARK_START,
)


# -- activation scaffolding (always-on rule install) ───────────────────────


def _install_target(harness, workspace, global_scope):
    """Absolute path of the harness's always-on file."""
    spec = _INSTALL_HARNESSES[harness]
    if global_scope:
        return Path.home() / Path(*spec["global_target"])
    return Path(workspace) / spec["project_file"]


def _load_activation_snippet(harness):
    """Read the bundled snippet file from the skill folder next to this file."""
    spec = _INSTALL_HARNESSES[harness]
    skill_dir = Path(__file__).resolve().parent.parent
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

    backup_path = None
    if exists:
        try:
            backup_path = target.parent / (target.name + ".bak")
            shutil.copy2(target, backup_path)
            result["backup"] = str(backup_path)
        except Exception as e:
            result["error"] = "backup failed: " + str(e)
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
        return io._resolve_workspace(value)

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
                            "owner": io._owner_id(),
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
        return lock.effective_ttl(pol)

    def _update_heartbeat(self):
        lock.update_heartbeat(self.agent / "lock")

    def _fresh_state(self, err=None):
        return schema.fresh_state(err=err)

    def _normalize_state(self, obj):
        return schema.normalize_state(obj)

    def _cas_error(self, base_rev, cur_rev):
        return lock.cas_error(base_rev, cur_rev, self.workspace)

    def _migrate_v1(self, raw):
        return schema.migrate_v1(raw, self.backup_dir,
                                 self._evidence_steps(), self._user_evidence_steps())

    def _load_state(self):
        if not self.cp_file.exists():
            return self._fresh_state(), "missing"
        obj, err = io._load_json(self.cp_file)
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
        obj, err = io._load_json(self.mf_file)
        if err is not None or not isinstance(obj, dict):
            return {}, err or "manifest missing"
        out = {}
        for k, v in obj.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            out[k] = self._normalize_manifest_entry(v)
        return out, None

    def _normalize_manifest_entry(self, v):
        return manifest.normalize_manifest_entry(v)

    def _ignore_rules(self):
        return manifest.ignore_rules(self.workspace)

    def _is_ignored(self, rel):
        return manifest.is_ignored_rel(self.workspace, rel)

    def _walk_files(self):
        return manifest.walk_files(self.workspace)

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
        return manifest.hash_file(path, deep=deep, policy=policy)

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
                    h = manifest._hash_full(full)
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
        io._atomic_write_json(self.cp_file, state)

    def _snapshot_history(self, state):
        try:
            self.history_dir.mkdir(parents=True, exist_ok=True)
            base = "%d" % int(time.time() * 1000)
            name = "%s.json" % base
            suffix = 0
            while (self.history_dir / name).exists():
                suffix += 1
                name = "%s_%06d.json" % (base, suffix)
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
                    entry = evidence.parse_line(line)
                    if entry is not None and isinstance(entry.get("seq"), int):
                        ev_seq = max(ev_seq, entry["seq"])
                ev_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            except Exception:
                ev_hash = None
            io._atomic_write_json(self.history_dir / name, {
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
        return evidence.next_seq(text)

    def _chain_prev(self, pol):
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            text = ""
        return evidence.chain_prev(text, pol)

    def _canonical_entry(self, seq, ts, step, etype, src, data):
        return evidence.canonical_entry(seq, ts, step, etype, src, data)

    def _chain_hash(self, prev_hash, seq, ts, step, etype, src, data):
        return evidence.chain_hash(prev_hash, seq, ts, step, etype, src, data)

    def _append_evidence(self, step_id, etype, data, src="agent", policy=None, chain_prev=None):
        seq = self._next_seq()
        payload = data if isinstance(data, dict) else {"data": data}
        payload, was_redacted = evidence.redact_payload(payload)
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
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return {}
        return evidence.evidence_refs(text, step_ids)

    def _evidence_steps(self):
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return set()
        return evidence.evidence_steps(text, "engine")

    def _user_evidence_steps(self):
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return set()
        return evidence.evidence_steps(text, "user")

    def _validate_policy(self, pol):
        return schema.validate_policy(pol)

    def _validate_plan(self, plan):
        return schema.validate_plan(plan)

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

        io._ensure_dirs(self.agent)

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
        git = io._git_available(self.workspace)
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
            "plan_origin": "user",
        }
        entries, mf_warnings = self._build_manifest(state=state, deep=False, policy=pol)
        state["mf"] = {"ok": not mf_warnings} if not mf_warnings else {"w": mf_warnings}
        self._write_cp(state)
        io._atomic_write_json(self.mf_file, entries)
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

    # -- 2a. plan ──────────────────────────────────────────────────────

    def plan(self, plan, goal=None, base_rev=None):
        """Set the current plan from a JSON plan. Preserves completed steps
        that still exist in the new plan. Requires existing state."""
        with self._with_lock("plan") as session:
            if session.get("warning") == "lock held by active session":
                return {"ok": False, "error": "lock held by active session",
                        "workspace": str(self.workspace)}
            if not self.cp_file.exists():
                return {"ok": False, "error": "no .agent/ — run init first",
                        "workspace": str(self.workspace)}
            cur, kind = self._load_state()
            err = self._validate_plan(plan)
            if err:
                return {"ok": False, "error": err, "workspace": str(self.workspace)}
            # normalize items (same defaults as init/save)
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
            # preserve completed entries that still exist in the new plan
            new_ids = {x.get("id") for x in plan_list if isinstance(x, dict) and isinstance(x.get("id"), str) and x["id"]}
            kept = []
            for entry in (cur.get("c") or []):
                if not (isinstance(entry, dict) and isinstance(entry.get("id"), str)):
                    continue
                if entry["id"] in new_ids:
                    kept.append(dict(entry))
            refs = self._evidence_refs({e["id"] for e in kept})
            for entry in kept:
                entry["l"] = refs.get(entry["id"])
            # drop wip if it references a step no longer in the plan
            wip = cur.get("wip")
            if isinstance(wip, dict) and wip.get("step") and wip.get("step") not in new_ids:
                wip = None
            # drop blockers that no longer exist
            blockers = [b for b in (cur.get("blockers") or [])
                        if isinstance(b, dict) and b.get("id") in new_ids]
            cs = self._next_step(plan_list)
            # plan_origin: "user" when the plan was explicitly provided to this
            # call (file/stdin via plan --input); "llm" for engine-created state.
            state = {
                "v": SCHEMA, "rev": (cur.get("rev") or 1) + 1,
                "g": goal if isinstance(goal, str) and goal.strip() else (cur.get("g") or None),
                "p": plan_list, "cs": cs, "c": kept,
                "sp": cur.get("sp") or "", "s": cur.get("s") or "",
                "pol": cur.get("pol") or dict(DEFAULT_POLICY),
                "mf": {"ok": True}, "err": None, "fresh": False,
                "wip": wip, "blockers": blockers,
                "tracked": list(dict.fromkeys(cur.get("tracked") or [])),
                "migrated": bool(cur.get("migrated")),
                "plan_origin": "user",
            }
            store, _ = self._load_manifest()
            entries, manifest_warnings = self._build_manifest(state=state, store=store, policy=state["pol"])
            warnings = manifest_warnings
            state["mf"] = {"w": manifest_warnings} if manifest_warnings else {"ok": True}
            self._write_cp(state)
            io._atomic_write_json(self.mf_file, entries)
            self._snapshot_history(state)
            return {
                "ok": True, "next": cs, "total_steps": len(plan_list),
                "plan_origin": "user", "n_completed": len(kept),
                "rev": state["rev"],
                "w": warnings if warnings else None,
                "workspace": str(self.workspace),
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
                text = io._read_text(p) or ""
                low = text.lower()
                if "checkpoint" in low or "progress" in low:
                    found.append(rel)
        return found

    # -- migrate ────────────────────────────────────────────────────────

    def _migrate_scan_candidates(self):
        return migration.scan_candidates(self)

    def migrate_detect(self):
        return migration.detect(self)

    def _load_backup_manifest(self):
        return migration.load_backup_manifest(self)

    def migrate_list_backups(self):
        return migration.list_backups(self)

    def _migrate_resolve_target(self, to):
        return migration.resolve_target(self, to)

    def migrate_from(self, source=None, to=None, dry_run=False, force=False, stdin_mode=False):
        return migration.from_(self, source=source, to=to, dry_run=dry_run, force=force, stdin_mode=stdin_mode)

    def migrate_restore(self, backup):
        return migration.restore(self, backup)

    def _write_env_json(self):
        try:
            exe = sys.executable
            ver = ".".join(map(str, sys.version_info[:2]))
            engine_path = str(Path(__file__).resolve().parent.parent / "checkpoint.py")
            io._atomic_write_json(self.agent / "env.json", {
                "python": exe, "python_version": ver,
                "platform": sys.platform,
                "engine": engine_path,
                "skills_layout": str(Path(__file__).resolve().parent.parent.name),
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
        return evidence.apply_cap(out, cap)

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
            dest = self.backup_dir / ("cp-corrupt.%s.json" % io._now_ts())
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
        head = io._git_head(self.workspace)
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
                "plan_origin": "user" if plan is not None else (cur.get("plan_origin") or None),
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
            io._atomic_write_json(self.mf_file, entries)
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
                    spec_chk = metrics._parse_check_spec(check_str)
                    actual, _reason = metrics._measure_value(spec_chk["metric"], spec_chk.get("spec"), full)
                    value = metrics._parse_metric_value(spec_chk["value"])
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
        io._atomic_write_json(self.cp_file, state)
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
            io._atomic_write_json(self.cp_file, state)
            return {"ok": True, "step": step_id, "wip": None, "rev": state["rev"], "note": "already done"}
        state = dict(cur)
        state["wip"] = {"step": step_id, "intent": intent or wip.get("intent") or "",
                        "started": wip.get("started"), "reconciled_at": int(time.time())}
        state["rev"] = (cur.get("rev") or 1) + 1
        io._atomic_write_json(self.cp_file, state)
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
        try:
            text = self.ev_file.read_text(encoding="utf-8")
        except Exception:
            return []
        return evidence.verify_chain(text)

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
                    # our own finally will rmtree this dir — leave the lock dir in place
                    (lock / "lock.json").write_text(json.dumps({
                        "owner": io._owner_id(), "pid": os.getpid(), "command": "doctor",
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
                io._atomic_write_json(self.mf_file, entries)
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
                elif (isinstance(to, (int, float)) or io._is_number(to)) and at is None:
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
                cand = [s for s in snaps if io._snapshot_ts(s) <= target]
                if not cand:
                    return {"ok": False,
                            "error": "no snapshot at or before target %s" % target,
                            "workspace": str(self.workspace)}
                chosen = cand[-1]
                if not confirm:
                    return {"ok": True, "requires_confirmation": True,
                            "candidate": chosen.name,
                            "candidate_ts": io._snapshot_ts(chosen),
                            "note": "fuzzy time selection requires --confirm",
                            "workspace": str(self.workspace)}
            if not self.history_dir.exists() or chosen is None:
                return {"ok": False, "error": "no snapshots"}
            obj, err = io._load_json(chosen)
            if err is not None or not isinstance(obj, dict) or "cp" not in obj:
                return {"ok": False, "error": "corrupt snapshot: %s" % chosen.name}
            state = obj.get("cp")
            if not isinstance(state, dict):
                return {"ok": False, "error": "corrupt snapshot: %s" % chosen.name}
            # back up current state first
            try:
                self._ensure_dirs(self.agent)
                io._atomic_write_json(self.backup_dir / ("cp-current-%s.json" % int(time.time())),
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
                io._atomic_write_json(self.mf_file, mf_obj)
                mf_src = "snapshot"
            else:
                try:
                    entries, mf_warnings = self._build_manifest(state=state2, policy=state2.get("pol"))
                    io._atomic_write_json(self.mf_file, entries)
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
            obj, err = io._load_json(s)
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
                obj, err = io._load_json(s)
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
        from_obj, _err = io._load_json(from_snap)
        from_state = from_obj.get("cp") if isinstance(from_obj, dict) else {}
        # target state (default = current)
        to_state = cur
        if to is not None and to <= (cur.get("rev") or 0):
            # optional historical target
            for s in snaps:
                obj, err = io._load_json(s)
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
            entry = evidence.parse_line(line)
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
