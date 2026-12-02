"""Engine tests. Run with: python -m unittest discover -s tests -v"""
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "skills" / "progress-track"
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))
from progress_track import CheckpointPlugin
import progress_track.io as pt_io

ENGINE_PY = SKILL_DIR / "checkpoint.py"


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def ws_tmp():
    return tempfile.TemporaryDirectory()


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = ws_tmp()
        self.ws = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.plugin = CheckpointPlugin(self.ws)

    def tearDown(self):
        pass


# ------------------------------------------------------------------------

class TestInit(Tmp):
    def test_fresh_init_creates_structure(self):
        result = self.plugin.init(
            goal="Design logo",
            plan=[{"id": "c1", "d": "Research", "s": "pending",
                   "v": {"type": "artifact", "paths": ["research.md"], "checks": ["exists"]}}],
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.plugin.cp_file.exists())
        self.assertTrue(self.plugin.mf_file.exists())
        self.assertFalse(result.get("already_initialized"))
        self.assertGreaterEqual(result["files_tracked"], 0)
        self.assertEqual(result["next_action"], "c1")

    def test_idempotent_init_does_not_overwrite(self):
        r1 = self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.assertTrue(r1["ok"])
        first = read_json(self.plugin.cp_file)
        # second call: must not overwrite
        r2 = self.plugin.init(goal="DIFFERENT", plan=[{"id": "c1", "d": "D2", "s": "pending"}])
        self.assertTrue(r2["ok"])
        self.assertTrue(r2.get("already_initialized"))
        second = read_json(self.plugin.cp_file)
        self.assertEqual(first, second)

    def test_empty_init_writes_template_and_report(self):
        result = self.plugin.init()
        self.assertTrue(result["ok"], result)
        self.assertIn("old_records", result)
        self.assertIn("git", result)
        self.assertIn("next_action", result)
        self.assertTrue(self.plugin.cp_file.exists())

    def test_force_reinitializes(self):
        r1 = self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.assertTrue(r1["ok"])
        r2 = self.plugin.init(goal="G2", plan=[{"id": "c1", "d": "D2", "s": "pending"}], force=True)
        self.assertTrue(r2["ok"], r2)
        state = read_json(self.plugin.cp_file)
        self.assertEqual(state["g"], "G2")


class TestSaveLoad(Tmp):
    def test_roundtrip_preserves_fields(self):
        self.plugin.init(goal="Goal", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        save = self.plugin.save(
            plan=[
                {"id": "c1", "d": "D", "s": "done"},
                {"id": "c2", "d": "E", "s": "pending"},
            ],
            current_step="c2",
            completed=[{"id": "c1", "e": "done"}],
            scratchpad="notes here",
            summary="summary here",
            evidence=[{"step_id": "c1", "type": "test", "data": {"cmd": "pytest", "exit": 0}, "src": "engine"}],
        )
        self.assertTrue(save["ok"], save)
        loaded = self.plugin.load()
        self.assertEqual(loaded["g"], "Goal")
        self.assertEqual(loaded["sp"], "notes here")
        self.assertEqual(loaded["s"], "summary here")
        self.assertEqual(loaded["cs"], "c2")
        self.assertEqual([p["id"] for p in loaded["p"]], ["c1", "c2"])
        self.assertEqual(loaded["p"][0]["s"], "done")
        self.assertEqual(loaded["p"][1]["s"], "pending")
        self.assertEqual([c["id"] for c in loaded["c"]], ["c1"])
        self.assertEqual(loaded["c"][0]["e"], "done")
        self.assertIn("l", loaded["c"][0])

    def test_save_rejects_bad_plan(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        result = self.plugin.save(plan=[{"id": "c1", "d": "", "s": "pending"}])
        self.assertFalse(result["ok"])
        self.assertIn("error", result)


class TestCrashRecovery(Tmp):
    def test_tmp_file_does_not_corrupt_state(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        # simulate crash mid-write
        (self.plugin.agent / "cp.json.tmp").write_text("GARBAGE", encoding="utf-8")
        state = self.plugin.load()
        self.assertEqual(state["g"], "G")  # last valid state is intact
        self.assertFalse(state.get("err"))

    def test_corrupted_cp_json_preserved(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        (self.plugin.cp_file).write_text("not json at all", encoding="utf-8")
        state = self.plugin.load()
        self.assertEqual(state["g"], None)
        self.assertTrue(state.get("fresh"))
        self.assertEqual(state["err"], "corrupt cp.json; using fresh template")
        # corrupted file preserved in backup
        backups = list(self.plugin.backup_dir.glob("cp-corrupt.*"))
        self.assertEqual(len(backups), 1)


class TestManifest(Tmp):
    def test_unchanged_reuses_hash_changed_rehashes_deleted_flagged(self):
        # initial file set
        (self.ws / "a.txt").write_text("a", encoding="utf-8")
        (self.ws / "b.txt").write_text("b", encoding="utf-8")
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                         "v": {"type": "artifact", "paths": ["a.txt", "b.txt"], "checks": []}}])
        mf_before = read_json(self.plugin.mf_file)

        # save: unchanged -> hash reused (same hash value)
        save = self.plugin.save(
            goal="G",
            plan=[{"id": "c1", "d": "D", "s": "in_progress",
                   "v": {"type": "artifact", "paths": ["a.txt", "b.txt"], "checks": []}}],
            summary="progress",
        )
        self.assertTrue(save["ok"])
        mf_after = read_json(self.plugin.mf_file)
        self.assertEqual(mf_after["a.txt"]["hash"], mf_before["a.txt"]["hash"])
        self.assertEqual(mf_after["b.txt"]["hash"], mf_before["b.txt"]["hash"])

        # change b.txt -> re-hash with different hash
        (self.ws / "b.txt").write_text("changed!", encoding="utf-8")
        self.plugin.save(summary="progress2")
        mf_after2 = read_json(self.plugin.mf_file)
        self.assertNotEqual(mf_after2["b.txt"]["hash"], mf_before["b.txt"]["hash"])
        self.assertEqual(mf_after2["a.txt"]["hash"], mf_before["a.txt"]["hash"])

        # delete b.txt -> flagged Missing
        (self.ws / "b.txt").unlink()
        loaded = self.plugin.load()
        self.assertIn("Missing: b.txt", (loaded.get("mf") or {}).get("w", []))


class TestMigration(Tmp):
    def test_migrate_from_backs_up_and_preserves_original(self):
        docs = self.ws / "docs"
        docs.mkdir()
        old_record = docs / "progress.md"
        old_record.write_text("# Progress | c1 | done", encoding="utf-8")
        original = old_record.read_text(encoding="utf-8")
        result = self.plugin.init(
            goal="G",
            plan=[{"id": "c1", "d": "D", "s": "pending"}],
            migrate_from="docs/progress.md",
        )
        self.assertTrue(result["ok"], result)
        # original untouched
        self.assertEqual(old_record.read_text(encoding="utf-8"), original)
        # backup exists with identical contents
        backups = list(self.plugin.backup_dir.glob("progress.md.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), original)

    def test_detection_report_lists_old_records(self):
        docs = self.ws / "docs"
        docs.mkdir()
        (docs / "progress.md").write_text("# Progress - c1 done", encoding="utf-8")
        (self.ws / "PROGRESS.md").write_text("# Progress", encoding="utf-8")
        result = self.plugin.init()
        self.assertTrue(result["ok"], result)
        self.assertIn("docs/progress.md", result["old_records"])
        self.assertIn("PROGRESS.md", result["old_records"])
        self.assertEqual(result["next_action"], "migrate")


class TestEvidence(Tmp):
    def test_ev_log_appends_with_line_refs_and_refs_resolve(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.plugin.save(
            plan=[{"id": "c1", "d": "D", "s": "done"}],
            completed=[{"id": "c1", "e": "done"}],
            evidence=[{"step_id": "c1", "type": "test", "data": {"cmd": "pytest", "exit": 0}}],
        )
        text = self.plugin.ev_file.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertEqual(len(lines), 2)  # init entry + 1 evidence line
        self.assertRegex(lines[1], r"^\[\d+\]\[\d+\] c1 test agent \{")
        # line refs from state point at real lines
        state = self.plugin.load()
        ref = state["c"][0]["l"]
        self.assertTrue(ref.startswith("ev:"), ref)
        start_seq = int(ref.split(":", 1)[1].split("-", 1)[0])
        self.assertTrue(1 <= start_seq <= len(lines), ref)
        # refs still parse (old format also resolvable)
        self.assertIn("ev", ref)


class TestVerify(Tmp):
    def test_verify_reports_missing_changed_unchanged(self):
        (self.ws / "keep.txt").write_text("keep", encoding="utf-8")
        (self.ws / "gone.txt").write_text("gone", encoding="utf-8")
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending",
                                         "v": {"type": "artifact", "paths": ["keep.txt", "gone.txt"], "checks": []}}])
        # init captured baseline manifest for files existing at that time
        (self.ws / "new.txt").write_text("new", encoding="utf-8")  # new file, untracked
        (self.ws / "keep.txt").write_text("keep-v2", encoding="utf-8")  # changed
        (self.ws / "gone.txt").unlink()  # deleted

        result = self.plugin.verify(paths=["keep.txt", "gone.txt", "new.txt"])
        self.assertTrue(isinstance(result["paths"], list))
        by_path = {r["path"]: r for r in result["paths"]}
        self.assertEqual(by_path["keep.txt"]["size"], len("keep-v2"))
        self.assertFalse(by_path["keep.txt"]["matches_manifest"])
        self.assertFalse(by_path["gone.txt"]["exists"])
        self.assertEqual(by_path["new.txt"]["exists"], True)
        self.assertTrue(by_path["new.txt"]["matches_manifest"])
        self.assertFalse(result["ok"])  # gone is missing


class TestAntiHallucinationGate(Tmp):
    def test_done_without_evidence_downgraded(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        result = self.plugin.save(
            plan=[{"id": "c1", "d": "D", "s": "done"}],
            completed=[{"id": "c1", "e": "done"}],
        )
        self.assertTrue(result["ok"])
        self.assertTrue(any("done without evidence" in w for w in (result.get("w") or [])))
        loaded = self.plugin.load()
        self.assertEqual(loaded["p"][0]["s"], "done_unverified")

    def test_done_with_evidence_kept(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        result = self.plugin.save(
            plan=[{"id": "c1", "d": "D", "s": "done"}],
            completed=[{"id": "c1", "e": "done"}],
            evidence=[{"step_id": "c1", "type": "test", "data": {"cmd": "pytest", "exit": 0}, "src": "engine"}],
        )
        self.assertTrue(result["ok"])
        loaded = self.plugin.load()
        self.assertEqual(loaded["p"][0]["s"], "done")


class TestCompactionSurvival(Tmp):
    def test_new_instance_with_only_agent_dir_resumes_state(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        self.plugin.save(
            plan=[
                {"id": "c1", "d": "D", "s": "done"},
                {"id": "c2", "d": "E", "s": "pending"},
            ],
            completed=[{"id": "c1", "e": "done"}],
            evidence=[{"step_id": "c1", "type": "test", "data": {"cmd": "pytest", "exit": 0}}],
            scratchpad="scratch",
            summary="summary",
        )
        # fresh instance, ONLY .agent/ on disk — no other state
        fresh = CheckpointPlugin(self.ws)
        state = fresh.load()
        self.assertEqual(state["g"], "G")
        self.assertEqual([p["id"] for p in state["p"]], ["c1", "c2"])
        self.assertEqual(state["sp"], "scratch")
        self.assertEqual(state["s"], "summary")
        self.assertEqual([c["id"] for c in state["c"]], ["c1"])


class TestGitOptional(unittest.TestCase):
    def test_behaves_without_git(self):
        original = pt_io._git_available
        original_head = pt_io._git_head
        pt_io._git_available = lambda ws: False
        pt_io._git_head = lambda ws: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                p = CheckpointPlugin(ws)
                result = p.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
                self.assertTrue(result["ok"])
                self.assertFalse(result["git"])
                loaded = p.load()
                self.assertFalse(loaded.get("err"))
                result = p.verify()
                self.assertTrue(result["ok"] if loaded else False)
        finally:
            pt_io._git_available = original
            pt_io._git_head = original_head


class TestDomainAgnostic(Tmp):
    def test_design_video_writing_artifact_specs_verify(self):
        # design
        (self.ws / "logo.png").write_bytes(b"\x89PNG\xed\xfa\x54\x99" * 10)
        p = self.plugin
        r = p.init(goal="Logo", plan=[
            {"id": "d1", "d": "Logo", "s": "pending", "v": {"type": "artifact", "paths": ["logo.png"], "checks": ["exists"]}},
        ])
        self.assertTrue(r["ok"])
        v = p.verify(paths=["logo.png"])
        self.assertTrue(v["ok"])
        self.assertEqual(v["paths"][0]["size"], (self.ws / "logo.png").stat().st_size)
        # video/writing: artifact specs with sizes
        (self.ws / "intro.mp4").write_bytes(b"\x00" * 1000)
        (self.ws / "copy.md").write_text("one two three " * 150, encoding="utf-8")
        p2 = CheckpointPlugin(self.ws)
        r = p2.save(plan=[
            {"id": "v1", "d": "Video", "s": "done", "v": {"type": "artifact", "paths": ["intro.mp4"], "checks": ["exists"]}},
        ])
        self.assertTrue(r["ok"], r)
        v = p2.verify(paths=["intro.mp4"])
        self.assertTrue(v["paths"][0]["exists"])
        v = p2.verify(paths=["copy.md"])
        self.assertEqual(v["paths"][0]["size"], len("one two three " * 150))


class TestHistorySnapshotUniqueness(Tmp):
    """Same-millisecond saves must never overwrite a history snapshot."""

    def test_same_ms_snapshots_do_not_overwrite(self):
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        with mock.patch.object(time, "time", return_value=1790000000.0):
            self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "pending"}])
            self.plugin.save(plan=[{"id": "c1", "d": "D", "s": "pending"}])
        names = sorted(p.name for p in self.plugin.history_dir.glob("*.json"))
        self.assertEqual(len(names), len(set(names)), "history names collided")
        # init snapshot + two save snapshots must all be present
        self.assertGreaterEqual(len(names), 3)


class TestPlanCommand(Tmp):
    """The plan command: sets the current plan from a JSON plan file."""

    def test_plan_command_exists(self):
        r = subprocess.run(
            [sys.executable, str(ENGINE_PY), "plan", "--help"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--input", r.stdout)

    def test_plan_accepts_steps_key(self):
        self.plugin.init(goal="G", plan=[{"id": "a", "d": "A", "s": "pending"}])
        plan_file = self.ws / "plan.json"
        plan_file.write_text(json.dumps({
            "goal": "G2",
            "steps": [{"id": "b", "d": "B", "s": "pending"}],
        }), encoding="utf-8")
        from progress_track.cli import _extract_plan
        obj, err = (json.loads(plan_file.read_text(encoding="utf-8")), None)
        plan, err = _extract_plan(obj)
        self.assertIsNone(err)
        r = self.plugin.plan(plan, goal="G2")
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(r["total_steps"], 1)
        st = self.plugin._load_state()[0]
        self.assertEqual([x["id"] for x in st["p"]], ["b"])
        self.assertEqual(st["plan_origin"], "user")

    def test_plan_accepts_plan_key(self):
        self.plugin.init(goal="G", plan=[{"id": "a", "d": "A", "s": "pending"}])
        r = self.plugin.plan([{"id": "b", "d": "B", "s": "pending"}], goal="G2")
        self.assertTrue(r.get("ok"), r)
        st = self.plugin._load_state()[0]
        self.assertEqual([x["id"] for x in st["p"]], ["b"])
        self.assertEqual(st["plan_origin"], "user")

    def test_plan_preserves_completed_steps(self):
        self.plugin.init(goal="G", plan=[{"id": "a", "d": "A", "s": "pending"}])
        self.plugin.save(plan=[{"id": "a", "d": "A", "s": "done"}],
                         completed=[{"id": "a", "e": "done"}])
        done_ids = {c["id"] for c in (self.plugin._load_state()[0].get("c") or [])}
        self.assertIn("a", done_ids)
        r = self.plugin.plan([{"id": "a", "d": "A", "s": "pending"}, {"id": "b", "d": "B", "s": "pending"}])
        self.assertTrue(r.get("ok"), r)
        st = self.plugin._load_state()[0]
        self.assertIn("a", {c["id"] for c in (st.get("c") or [])})
        self.assertIn("b", {p["id"] for p in (st.get("p") or [])})

    def test_plan_rejects_without_state(self):
        fresh = CheckpointPlugin(self.ws)
        # no .agent/ created yet
        self.assertFalse(fresh.cp_file.exists())
        r = fresh.plan([{"id": "a", "d": "A", "s": "pending"}])
        self.assertFalse(r.get("ok"))
        self.assertIn("init first", r.get("error", ""))


class TestPlanKeyInInit(Tmp):
    """init --plan-file must accept both 'steps' and 'plan' keys."""

    def _run_init(self, key):
        plan_file = self.ws / "plan.json"
        plan_file.write_text(json.dumps({
            "goal": "G",
            key: [{"id": "a", "d": "A", "s": "pending"}],
        }), encoding="utf-8")
        r = subprocess.run(
            [sys.executable, str(ENGINE_PY), "init", "--plan-file", str(plan_file), "--workspace", str(self.ws)],
            capture_output=True, text=True, timeout=60,
        )
        return r

    def test_init_accepts_steps_key(self):
        r = self._run_init("steps")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["ok"], out)
        self.assertEqual([p["id"] for p in out["plan"]], ["a"])

    def test_init_accepts_plan_key(self):
        r = self._run_init("plan")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["ok"], out)
        self.assertEqual([p["id"] for p in out["plan"]], ["a"])


if __name__ == "__main__":
    unittest.main()
