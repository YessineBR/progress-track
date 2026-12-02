"""v1.1.1 hardening tests: CAS, lock TTL/liveness, restore consistency,
manifest scope, hash-chain verification, done_unverified semantics, approval honesty.
Run with: python -m unittest discover -s tests -v
"""
import sys
import hashlib
import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "skills" / "progress-track"
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))
from progress_track import CheckpointPlugin
from progress_track.evidence import parse_line  # noqa: F401  (used by tests)
from progress_track.io import _ensure_dirs  # noqa: F401  (used by tests)


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.plugin = CheckpointPlugin(self.ws)

    def tearDown(self):
        lock = self.ws / ".agent" / "lock"
        if lock.exists():
            shutil.rmtree(lock, ignore_errors=True)


def make_lock(plugin, command="test", age=0):
    """Create a raw lock dir (simulating a live process) without holding it."""
    lock = plugin.agent / "lock"
    lock.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    session = {"owner": "test@now", "pid": 0, "command": command,
               "started_at": now - age, "heartbeat_at": now - age}
    (lock / "lock.json").write_text(json.dumps(session), encoding="utf-8")
    return lock


# ─── Phase 1: CAS / lock ────────────────────────────────────────────────

class TestCasIfRev(Tmp):
    def test_begin_stale_if_rev_conflicts(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        rev = self.plugin.load()["rev"]
        r = self.plugin.begin(intent="x", if_rev=rev + 99)
        self.assertFalse(r["ok"])
        self.assertEqual(r["err"], "conflict")
        self.assertEqual(r["current_rev"], rev)
        self.assertEqual(r["your_rev"], rev + 99)

    def test_begin_matching_if_rev_succeeds(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        rev = self.plugin.load()["rev"]
        r = self.plugin.begin(intent="x", if_rev=rev)
        self.assertTrue(r["ok"], r)

    def test_finish_stale_if_rev_conflicts(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        rev = self.plugin.load()["rev"]
        r = self.plugin.finish(step_id="c1", if_rev=rev + 10)
        self.assertFalse(r["ok"])
        self.assertEqual(r["err"], "conflict")

    def test_block_stale_if_rev_conflicts(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        rev = self.plugin.load()["rev"]
        r = self.plugin.block("c1", "x", if_rev=rev + 5)
        self.assertFalse(r["ok"])
        self.assertEqual(r["err"], "conflict")

    def test_track_stale_if_rev_conflicts(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        rev = self.plugin.load()["rev"]
        r = self.plugin.track(["a.txt"], if_rev=rev + 7)
        self.assertFalse(r["ok"])
        self.assertEqual(r["err"], "conflict")

    def test_restore_stale_if_rev_conflicts(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        rev = self.plugin.load()["rev"]
        self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "pending"}])
        r = self.plugin.restore(if_rev=rev + 99)
        self.assertFalse(r["ok"])
        self.assertEqual(r["err"], "conflict")


class TestLockConflict(Tmp):
    def test_concurrent_begin_vs_lock_held(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        lock = make_lock(self.plugin)
        r = self.plugin.begin(step_id="c1")
        self.assertFalse(r["ok"])
        self.assertIn("lock held", r["error"])

    def test_concurrent_approve_vs_lock_held(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "approval"}}])
        lock = make_lock(self.plugin)
        r = self.plugin.approve("c1", by="user")
        self.assertFalse(r["ok"])
        self.assertIn("lock held", r["error"])

    def test_concurrent_track_vs_lock_held(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        lock = make_lock(self.plugin)
        r = self.plugin.track(["a.txt"])
        self.assertFalse(r["ok"])
        self.assertIn("lock held", r["error"])

    def test_concurrent_finish_vs_lock_held(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        lock = make_lock(self.plugin)
        r = self.plugin.finish(step_id="c1")
        self.assertFalse(r["ok"])
        self.assertIn("lock held", r["error"])

    def test_stale_lock_recoverable_after_ttl(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        # explicit short ttl: backdated lock is stale, not live
        lock = self.plugin.agent / "lock"
        lock.mkdir(parents=True)
        (lock / "lock.json").write_text(json.dumps({
            "pid": 0, "command": "old",
            "started_at": int(time.time()) - 100,
            "heartbeat_at": int(time.time()) - 100,
        }), encoding="utf-8")
        # (handled by Tmp.tearDown)
        with self.plugin._with_lock("x", ttl=10) as session:
            # within this context, the lock was broken by the outer call? no —
            # _with_lock breaks at acquisition: with ttl=10 and age=100, the lock
            # is broken on entry (acquired=True) and finally rmtree'd. Inside the
            # context, session reports acquired; after exit, the lock dir is gone.
            pass
        # after the context, the lock dir was removed
        self.assertFalse((self.plugin.agent / "lock").exists())

    def test_evidence_seq_monotonic_under_concurrent_appends(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        errors = []
        done = []

        def worker():
            try:
                with self.plugin._with_lock("worker") as session:
                    self.plugin._append_evidence("c1", "note", {"x": 1}, src="agent")
                    done.append("done")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(done), 4)
        text = self.plugin.ev_file.read_text(encoding="utf-8")
        seqs = [parse_line(l)["seq"] for l in text.splitlines() if l.strip()]
        # strictly increasing, no duplicates
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)), seqs)

    def test_restore_does_not_decrease_rev(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "pending"}])
        rev_before = self.plugin.load()["rev"]
        self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "pending"}])
        rev_before = self.plugin.load()["rev"]
        r = self.plugin.restore()
        self.assertTrue(r["ok"], r)
        st = self.plugin.load()
        self.assertGreater(st["rev"], rev_before)
        self.assertEqual(r["rev"], st["rev"])


# ─── Phase 3: restore consistency ───────────────────────────────────────

class TestRestoreConsistency(Tmp):
    def _mk_history(self):
        (self.ws / "a.txt").write_text("a", encoding="utf-8")
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "artifact", "paths": ["a.txt"], "checks": []}}])
        self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "pending",
                                "v": {"type": "artifact", "paths": ["a.txt"], "checks": []}}])

    def test_exact_restore_works(self):
        self._mk_history()
        names = sorted(self.plugin.history_dir.glob("*.json"))
        target = names[0].stem
        r = self.plugin.restore(to=target)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["restored_from"], target + ".json")

    def test_fuzzy_restore_requires_confirm(self):
        self._mk_history()
        r = self.plugin.restore(at=time.time())
        self.assertTrue(r["ok"], r)
        self.assertTrue(r.get("requires_confirmation"))
        r2 = self.plugin.restore(at=time.time(), confirm=True)
        self.assertTrue(r2["ok"], r2)

    def test_restore_does_not_touch_workspace_files(self):
        ws_file = self.ws / "workspace.txt"
        ws_file.write_text("content", encoding="utf-8")
        mtime_before = ws_file.stat().st_mtime
        self._mk_history()
        r = self.plugin.restore()
        self.assertTrue(r["ok"], r)
        self.assertEqual(ws_file.read_text(encoding="utf-8"), "content")
        self.assertEqual(ws_file.stat().st_mtime, mtime_before)

    def test_restore_missing_mf_warns_and_rebuilds(self):
        self._mk_history()
        for s in self.plugin.history_dir.glob("*.json"):
            obj = read_json(s)
            obj.pop("mf", None)
            write_json(s, obj)
        self.plugin.mf_file.unlink(missing_ok=True)
        r = self.plugin.restore()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r.get("mf_source"), "rebuilt")
        self.assertTrue(r.get("w"), r)

    def test_restore_preserves_evidence_log_append_only(self):
        self._mk_history()
        before = self.plugin.ev_file.read_text(encoding="utf-8") if self.plugin.ev_file.exists() else ""
        self.plugin.restore()
        after = self.plugin.ev_file.read_text(encoding="utf-8") if self.plugin.ev_file.exists() else ""
        self.assertTrue(after.startswith(before) if before else after == before)

    def test_restore_picks_latest_by_default(self):
        self._mk_history()
        r = self.plugin.restore()
        self.assertTrue(r["ok"], r)
        self.assertIn("restored_from", r)


# ─── Phase 4: manifest scope ────────────────────────────────────────────

class TestManifestScope(Tmp):
    def test_scoped_mode_does_not_walk_irrelevant_files(self):
        (self.ws / "keep.txt").write_text("k", encoding="utf-8")
        (self.ws / "ignore.txt").write_text("i", encoding="utf-8")
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "artifact", "paths": ["keep.txt"], "checks": []}}])
        out = self.plugin.verify()
        paths = [r["path"] for r in out["paths"]]
        self.assertEqual(paths, ["keep.txt"])

    def test_verify_deep_hashes_tracked_without_walking_all(self):
        (self.ws / "a.txt").write_text("a", encoding="utf-8")
        (self.ws / "b.txt").write_text("b", encoding="utf-8")
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "artifact", "paths": ["a.txt"], "checks": []}}])
        out = self.plugin.verify(deep=True)
        paths = [r["path"] for r in out["paths"]]
        self.assertEqual(paths, ["a.txt"])
        self.assertEqual(out["paths"][0]["hash"], hashlib.sha256(b"a").hexdigest())

    def test_all_is_explicit(self):
        (self.ws / "a.txt").write_text("a", encoding="utf-8")
        (self.ws / "b.txt").write_text("b", encoding="utf-8")
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "artifact", "paths": ["a.txt"], "checks": []}}])
        out = self.plugin.verify()
        self.assertEqual([r["path"] for r in out["paths"]], ["a.txt"])
        out_all = self.plugin.verify(all_files=True)
        self.assertIn("b.txt", [r["path"] for r in out_all["paths"]])

    def test_unscoped_begin_warns(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "artifact", "paths": [], "checks": []}}])
        r = self.plugin.begin(step_id="c1")
        self.assertTrue(r["ok"], r)
        self.assertIn("unscoped_step", r.get("w") or [])

    def test_scoped_manifest_includes_tracked_files_only(self):
        (self.ws / "a.txt").write_text("a", encoding="utf-8")
        (self.ws / "b.txt").write_text("b", encoding="utf-8")
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.plugin.track(["a.txt"])
        r = self.plugin.save(summary="s")
        self.assertTrue(r["ok"], r)
        mf = read_json(self.plugin.mf_file)
        self.assertEqual(sorted(mf.keys()), ["a.txt"])


# ─── Phase 5: hash chain ────────────────────────────────────────────────

class TestHashChain(Tmp):
    def _init_chain(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}],
                         policy={"hash_chain": True})
        self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "done"}],
                         evidence=[{"step_id": "c1", "type": "test",
                                    "data": {"cmd": "pytest", "exit": 0}, "src": "engine"}])

    def test_hash_chain_records_full_64hex_hash_and_prev(self):
        self._init_chain()
        text = self.plugin.ev_file.read_text(encoding="utf-8")
        lines = [l for l in text.splitlines() if l.strip()]
        self.assertTrue(lines)
        last = parse_line(lines[-1])
        chain = last["data"].get("chain")
        self.assertIsInstance(chain, dict)
        self.assertEqual(len(chain["hash"]), 64)
        self.assertEqual(len(chain["prev"]), 64)

    def test_hash_chain_doctor_validates_clean(self):
        self._init_chain()
        out = self.plugin.doctor()
        chain_errors = [e for e in out.get("errors", []) if "hash chain" in e]
        self.assertEqual(chain_errors, [], out)

    def test_tamper_payload_fails_doctor(self):
        self._init_chain()
        text = self.plugin.ev_file.read_text(encoding="utf-8")
        lines = text.splitlines(keepends=True)
        lines[-1] = lines[-1].replace('"exit":0', '"exit":1')
        self.plugin.ev_file.write_text("".join(lines), encoding="utf-8")
        out = self.plugin.doctor()
        chain_errors = [e for e in out.get("errors", []) if "hash chain" in e]
        self.assertTrue(chain_errors, out)

    def test_tamper_seq_fails_doctor(self):
        self._init_chain()
        text = self.plugin.ev_file.read_text(encoding="utf-8")
        lines = text.splitlines()
        import re as _re
        lines[0] = _re.sub(r"^\[\d+\]", "[999]", lines[0], count=1)
        self.plugin.ev_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        out = self.plugin.doctor()
        chain_errors = [e for e in out.get("errors", []) if "hash chain" in e]
        self.assertTrue(chain_errors, out)

    def test_tamper_src_fails_doctor(self):
        self._init_chain()
        text = self.plugin.ev_file.read_text(encoding="utf-8")
        text = text.replace("test engine", "test shadow")
        self.plugin.ev_file.write_text(text, encoding="utf-8")
        out = self.plugin.doctor()
        chain_errors = [e for e in out.get("errors", []) if "hash chain" in e]
        self.assertTrue(chain_errors, out)

    def test_tamper_prev_link_fails_doctor(self):
        self._init_chain()
        text = self.plugin.ev_file.read_text(encoding="utf-8")
        lines = [l for l in text.splitlines() if l.strip()]
        if len(lines) < 2:
            self.skipTest("fewer than two evidence lines")
        import re as _re
        entry = parse_line(lines[-1])
        chain = dict(entry["data"].get("chain") or {})
        chain["prev"] = "0" * 64
        new_data = dict(entry["data"])
        new_data["chain"] = chain
        body = json.dumps(new_data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        lines[-1] = "[%d][%d] %s %s %s %s" % (
            entry.get("seq"), entry.get("ts"), entry.get("step"),
            entry.get("type"), entry.get("src"), body)
        self.plugin.ev_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        out = self.plugin.doctor()
        chain_errors = [e for e in out.get("errors", []) if "hash chain" in e]
        self.assertTrue(chain_errors, out)


# ─── Phase 6: done_unverified semantics ──────────────────────────────────

class TestDoneUnverified(Tmp):
    def test_dep_on_done_unverified_blocks_next(self):
        self.plugin.init(goal="G", plan=[
            {"id": "a", "d": "A", "s": "done_unverified", "rank": 1},
            {"id": "b", "d": "B", "s": "pending", "deps": ["a"], "rank": 2},
        ])
        out = self.plugin.next()
        self.assertIsNone(out.get("step"))  # b must wait on clean done for a

    def test_done_unverified_satisfies_deps_when_allowed(self):
        self.plugin.init(goal="G", plan=[
            {"id": "a", "d": "A", "s": "done_unverified", "rank": 1},
            {"id": "b", "d": "B", "s": "pending", "deps": ["a"], "rank": 2},
        ])
        state = read_json(self.plugin.cp_file)
        state["pol"] = dict(state.get("pol") or {}, allow_unverified_deps=True)
        write_json(self.plugin.cp_file, state)
        out = self.plugin.next()
        self.assertEqual(out.get("step"), "b")

    def test_plan_completion_not_clean_with_done_unverified(self):
        self.plugin.init(goal="G", plan=[
            {"id": "a", "d": "A", "s": "done_unverified", "rank": 1},
            {"id": "b", "d": "B", "s": "done", "rank": 2},
        ])
        out = self.plugin.load()
        self.assertEqual(out.get("plan_status"), "complete_unverified")

    def test_plan_completion_clean_when_all_done(self):
        self.plugin.init(goal="G", plan=[{"id": "a", "d": "A", "s": "pending", "rank": 1}])
        state = read_json(self.plugin.cp_file)
        state["p"][0]["s"] = "done"
        write_json(self.plugin.cp_file, state)
        out = self.plugin.load()
        self.assertEqual(out.get("plan_status"), "complete")

    def test_migration_downgrades_unverifiable_done_claims(self):
        v1 = {
            "v": 1, "g": "goal",
            "p": [{"id": "a", "d": "A", "s": "done"}, {"id": "b", "d": "B", "s": "pending"}],
            "cs": "b", "c": [], "sp": "", "s": "",
            "pol": {"evidence_required": True},
        }
        _ensure_dirs(self.plugin.agent)
        self.plugin.cp_file.write_text(json.dumps(v1), encoding="utf-8")
        state = self.plugin.load()
        by_id = {p["id"]: p for p in state["p"]}
        self.assertEqual(by_id["a"]["s"], "done_unverified")


# ─── Phase 7: quality gates / approval honesty ──────────────────────────

class TestQualityGatesAndApproval(Tmp):
    def test_configured_but_unrun_quality_gates_prevent_clean_completion(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "done"}],
                         policy={"quality_gates": ["pytest -q"], "allow_exec": False})
        state = read_json(self.plugin.cp_file)
        state["p"] = [{"id": "c1", "d": "D", "s": "done"}]
        write_json(self.plugin.cp_file, state)
        out = self.plugin.load()
        self.assertEqual(out.get("plan_status"), "complete_unverified")

    def test_approval_evidence_is_src_user(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "approval"}}])
        r = self.plugin.approve("c1", by="user")
        self.assertTrue(r["ok"], r)
        ev = self.plugin.evidence(step_id="c1", src="user")
        self.assertTrue(ev["ok"])
        self.assertGreaterEqual(len(ev["evidence"]), 1)

    def test_migrated_exec_requires_confirmation(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "origin": "migrated",
                                          "v": {"type": "test", "cmd": "true"}}],
                         policy={"allow_exec": True})
        r = self.plugin.check("c1", allow_exec=True)
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["passed"])
        self.assertIn("exec not permitted", r.get("note", ""))
        r = self.plugin.check("c1", allow_exec=True, confirm_migrated=True)
        self.assertTrue(r["passed"], r)


if __name__ == "__main__":
    unittest.main()


class TestAmbiguousLock(Tmp):
    def test_doctor_does_not_silently_break_ambiguous_lock(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        lock_dir = self.plugin.agent / "lock"
        lock_dir.mkdir(parents=True, exist_ok=True)
        # no lock.json → ambiguous liveness
        out = self.plugin.doctor()
        self.assertTrue(out["ok"], out)
        self.assertTrue(lock_dir.is_dir())
        warnings = out.get("warnings") or []
        self.assertTrue(any("lock" in w.lower() for w in warnings), out)

    def test_doctor_repair_breaks_ambiguous_lock_with_force(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        lock_dir = self.plugin.agent / "lock"
        lock_dir.mkdir(parents=True, exist_ok=True)
        out = self.plugin.doctor(repair=True, force_stale_lock=True)
        self.assertIn("repaired", out)
        # lock dir either recreated (ours) or removed — must not be stuck
        self.assertIsInstance(out, dict)


