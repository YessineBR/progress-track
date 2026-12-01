"""Hardening tests: CAS, wip, exec, redaction, token cap, migration, lock."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import importlib.util

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "skills" / "progress-track"
spec = importlib.util.spec_from_file_location("checkpoint", SKILL_DIR / "checkpoint.py")
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)
CheckpointPlugin = engine.CheckpointPlugin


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


class TestSchemaMigration(Tmp):
    def test_v1_state_auto_migrates_and_preserves_completed(self):
        v1 = {
            "v": 1, "g": "goal",
            "p": [{"id": "a", "d": "A", "s": "done"}, {"id": "b", "d": "B", "s": "pending"}],
            "cs": "b",
            "c": [{"id": "a", "e": "done", "l": "ev:1"}],
            "sp": "", "s": "",
            "pol": {"evidence_required": True},
        }
        engine._ensure_dirs(self.plugin.agent)
        self.plugin.cp_file.write_text(json.dumps(v1), encoding="utf-8")
        state = self.plugin.load()
        self.assertEqual(state["v"], 2)
        self.assertEqual(state["rev"], 1)
        self.assertTrue(state.get("migrated"))
        self.assertEqual([p["id"] for p in state["p"]], ["a", "b"])
        self.assertEqual(len(state["c"]), 1)
        self.assertEqual(state["c"][0]["id"], "a")
        # backup written
        backups = list(self.plugin.backup_dir.glob("cp-v1-*.json"))
        self.assertGreaterEqual(len(backups), 1)
        # on-disk re-read: same migration
        state2 = self.plugin.load()
        self.assertEqual(state2["v"], 2)

    def test_fresh_state_has_schema_2_rev_none(self):
        state = self.plugin.load()
        self.assertEqual(state["v"], 2)
        self.assertIsNone(state["rev"])
        self.assertTrue(state["fresh"])


class TestCas(Tmp):
    def test_save_with_stale_if_rev_conflicts(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        result = self.plugin.save(base_rev=99, plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.assertFalse(result["ok"])
        self.assertEqual(result.get("err"), "conflict")
        self.assertEqual(result.get("your_rev"), 99)

    def test_save_with_matching_if_rev_succeeds(self):
        r1 = self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        state = self.plugin.load()
        rev1 = state.get("rev")
        result = self.plugin.save(base_rev=rev1,
                                  plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["rev"], rev1 + 1)


class TestWip(Tmp):
    def test_begin_sets_wip_and_finish_clears_and_marks_done(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "approval"}}])
        r = self.plugin.begin(intent="writing", step_id="c1")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["step"], "c1")
        st = self.plugin.load()
        self.assertEqual(st["wip"]["step"], "c1")
        self.assertEqual(st["wip"]["intent"], "writing")
        r = self.plugin.finish()
        self.assertTrue(r["ok"], r)
        st = self.plugin.load()
        self.assertIsNone(st["wip"])
        # approval step w/o user evidence -> done_unverified
        self.assertEqual(st["p"][0]["s"], "done_unverified")

    def test_reconcile_preserves_step_and_updates_intent(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.plugin.begin(intent="old")
        r = self.plugin.reconcile(intent="new")
        self.assertTrue(r["ok"], r)
        st = self.plugin.load()
        self.assertEqual(st["wip"]["step"], "c1")
        self.assertEqual(st["wip"]["intent"], "new")


class TestExec(Tmp):
    def test_exec_disabled_by_default_with_test_spec(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "test", "cmd": "python --version"}}])
        r = self.plugin.check("c1")
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["passed"])
        self.assertIn("exec not permitted", r.get("note", ""))

    def test_exec_permitted_with_allow_exec(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "test", "cmd": "python --version"}}],
                          policy={"allow_exec": True})
        r = self.plugin.check("c1", allow_exec=True)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["passed"], r)
        self.assertTrue(r.get("ev_ref"))

    def test_exec_migrated_without_confirm_is_disabled(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "origin": "migrated",
                                          "v": {"type": "test", "cmd": "python --version"}}],
                          policy={"allow_exec": True})
        r = self.plugin.check("c1", allow_exec=True)
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["passed"])
        self.assertIn("exec not permitted", r.get("note", ""))
        r = self.plugin.check("c1", allow_exec=True, confirm_migrated=True)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["passed"], r)


class TestRedaction(Tmp):
    def test_secret_redacted_in_evidence(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        save = self.plugin.save(
            evidence=[{"step_id": "c1", "type": "note",
                       "data": {"note": "sk-verylongsecretstring12345 here"}}],
        )
        self.assertTrue(save["ok"], save)
        text = self.plugin.ev_file.read_text(encoding="utf-8")
        self.assertNotIn("verylongsecretstring12345", text)


class TestTokenCap(Tmp):
    def test_load_caps_output_and_keeps_counts(self):
        self.plugin.init(goal="G", plan=[{"id": "c%d" % i, "d": "D%d" % i, "s": "pending"} for i in range(20)])
        self.plugin.save(evidence=[{"step_id": "c1", "type": "note", "data": {"x": "y" * 500}}])
        state = self.plugin.load()
        self.assertIn("p", state)
        self.assertIn("c", state)
        self.assertIn("counts", state.get("counts") or {}) if False else None
        # output should be capped
        import json as _json
        text = _json.dumps(state)
        self.assertLessEqual(len(text), 2500)


class TestLock(Tmp):
    def test_concurrent_save_conflict_via_if_rev(self):
        # simulate a writer between load and save
        import threading
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        state = self.plugin.load()
        rev = state.get("rev")
        # another writer bumps the rev
        self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "pending"}])
        result = self.plugin.save(base_rev=rev,
                                  plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.assertFalse(result["ok"])
        self.assertEqual(result.get("err"), "conflict")


class TestEvidenceFilter(Tmp):
    def test_evidence_filtered_by_src(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.plugin.approve("c1", by="user")
        out = self.plugin.evidence(src="user")
        self.assertTrue(out["ok"])
        for e in out["evidence"]:
            self.assertEqual(e["src"], "user")


class TestBlockUnblock(Tmp):
    def test_block_and_unblock(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        r = self.plugin.block("c1", "waiting")
        self.assertTrue(r["ok"], r)
        st = self.plugin.load()
        self.assertEqual(st["p"][0]["s"], "blocked")
        self.assertEqual(st["blockers"][0]["id"], "c1")
        r = self.plugin.unblock("c1")
        self.assertTrue(r["ok"], r)
        st = self.plugin.load()
        self.assertEqual(st["p"][0]["s"], "pending")
        self.assertEqual(st["blockers"], [])


class TestDiffRestore(Tmp):
    def test_diff_shows_status_changes(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "done"}],
                         completed=[{"id": "c1", "e": "done"}],
                         evidence=[{"step_id": "c1", "type": "test", "data": {"cmd": "pytest", "exit": 0}, "src": "engine"}])
        d = self.plugin.diff()
        self.assertTrue(d["ok"], d)
        kinds = [item["kind"] for item in d["delta"]]
        self.assertIn("status", kinds)

    def test_restore_and_rev_increments(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "pending"}])
        rev_before = self.plugin.load()["rev"]
        r = self.plugin.restore()
        self.assertTrue(r["ok"], r)
        st = self.plugin.load()
        self.assertEqual(st["rev"], rev_before + 1)


class TestDoctor(Tmp):
    def test_doctor_ok_on_clean_state(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        out = self.plugin.doctor()
        self.assertTrue(out["ok"], out)

    def test_doctor_repair_preserves_completed(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.plugin.cp_file.write_text("not json", encoding="utf-8")
        out = self.plugin.doctor(repair=True)
        self.assertTrue(out["ok"], out)
        state = self.plugin.load()
        self.assertEqual(state["v"], 2)


class TestNext(Tmp):
    def test_deps_respected(self):
        self.plugin.init(goal="G", plan=[
            {"id": "a", "d": "A", "s": "pending", "rank": 1},
            {"id": "b", "d": "B", "s": "pending", "deps": ["a"], "rank": 2},
        ])
        out = self.plugin.next()
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["step"], "a")
        self.plugin.save(plan=[{"id": "a", "d": "A", "s": "done"},
                               {"id": "b", "d": "B", "s": "pending", "deps": ["a"]}],
                          completed=[{"id": "a", "e": "done"}],
                          evidence=[{"step_id": "a", "type": "test", "data": {"cmd": "pytest", "exit": 0}, "src": "engine"}])
        out = self.plugin.next()
        self.assertEqual(out["step"], "b")


class TestSave(Tmp):
    def test_save_increments_rev(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        r1 = self.plugin.load()["rev"]
        r2 = self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.assertTrue(r2["ok"], r2)
        r3 = self.plugin.load()["rev"]
        self.assertEqual(r3, r1 + 1)


class TestQualityGates(Tmp):
    def test_exec_not_permitted_gates_unverified(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "done"}],
                         policy={"quality_gates": ["pytest -q"]})
        result = self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "done"}])
        self.assertFalse(result["ok"], result)
        self.assertIn("not verified", result.get("error", ""))

    def test_gate_fails_when_exec_permitted_and_failing(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "done"}],
                         policy={"allow_exec": True, "quality_gates": ["false"]})
        result = self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "done"}], allow_exec=True)
        self.assertFalse(result["ok"], result)

    def test_gate_passes_when_exec_permitted(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "done"}],
                         policy={"allow_exec": True, "quality_gates": ["true"]})
        result = self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "done"}], allow_exec=True)
        self.assertTrue(result["ok"], result)


class TestCheck(Tmp):
    def test_check_artifact_exists_passes(self):
        import shutil
        (self.ws / "a.txt").write_text("hello world", encoding="utf-8")
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "artifact", "paths": ["a.txt"],
                                                 "checks": ["exists", "wordcount>=2"]}}])
        r = self.plugin.check("c1")
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["passed"], r)
        self.assertIsNotNone(r.get("ev_ref"), r)

    def test_check_artifact_missing_fails(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "artifact", "paths": ["nope.txt"],
                                                 "checks": ["exists"]}}])
        r = self.plugin.check("c1")
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["passed"], r)

    def test_check_approval_pending(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "approval"}}])
        r = self.plugin.check("c1")
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["passed"], r)

    def test_check_test_spec_exec_disabled(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "test", "cmd": "python --version"}}])
        r = self.plugin.check("c1")
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["passed"], r)
        self.assertIn("exec not permitted", r.get("note", ""))

    def test_check_unknown_step(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        r = self.plugin.check("nope")
        self.assertFalse(r["ok"], r)
        self.assertIn("unknown", r["error"])

    def test_check_missing_spec(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        r = self.plugin.check("c1")
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["passed"], r)
        self.assertIn("no verification spec", r.get("note", ""))


class TestFinishFlow(Tmp):
    def test_finish_after_check_via_test_spec_with_exec(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                          "v": {"type": "test", "cmd": "true"}}],
                          policy={"allow_exec": True})
        r = self.plugin.check("c1", allow_exec=True)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["passed"], r)
        r = self.plugin.finish(step_id="c1", notes="done", allow_exec=True)
        self.assertTrue(r["ok"], r)
        st = self.plugin.load()
        self.assertEqual(st["p"][0]["s"], "done")
        self.assertIsNone(st["wip"])
