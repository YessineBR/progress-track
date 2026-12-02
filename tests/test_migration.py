"""Migration tests. Run with: python -m unittest discover -s tests -v"""
import io
import json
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

ENGINE_PY = SKILL_DIR / "checkpoint.py"


def write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def run_cli(*args, input_text=None, cwd=None):
    cmd = [sys.executable, str(ENGINE_PY), *args]
    return subprocess.run(
        cmd, capture_output=True, text=True, cwd=cwd, input=input_text, timeout=60,
    )


def parse_json_stdout(proc):
    try:
        obj = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise AssertionError(f"stdout is not parseable JSON:\n{proc.stdout}\n(stderr: {proc.stderr})")
    return obj


class MigrateTmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.plugin = CheckpointPlugin(self.ws)


class TestDetect(MigrateTmp):
    def test_detect_returns_candidates_with_format_and_preview(self):
        write_text(self.ws / "TODO.md", "# Plan\n- [x] a\n- [ ] b\n")
        write_text(self.ws / "notes.txt", "DONE: a\nTODO: b\n")
        write_text(self.ws / "plan.json", '{"goal": "g", "steps": [{"id": "s1", "desc": "d", "status": "done"}]}')
        result = self.plugin.migrate_detect()
        self.assertTrue(result["ok"], result)
        paths = {c["path"] for c in result["candidates"]}
        self.assertIn("TODO.md", paths)
        self.assertIn("notes.txt", paths)
        self.assertIn("plan.json", paths)
        for cand in result["candidates"]:
            self.assertIn("format", cand)
            self.assertIn("confidence", cand)
            self.assertIn("preview", cand)
            self.assertTrue(0 < cand["confidence"] <= 1)

    def test_detect_excludes_agent_and_dotgit(self):
        write_text(self.ws / ".agent" / "cp.json", "{}")
        write_text(self.ws / ".git" / "HEAD", "ref: refs/heads/main\n")
        write_text(self.ws / "plan.json", '{"goal": "g", "plan": [{"id": "s1", "d": "x"}]}')
        result = self.plugin.migrate_detect()
        paths = {c["path"] for c in result["candidates"]}
        self.assertFalse(any(p.startswith(".agent/") for p in paths))
        self.assertFalse(any(p.startswith(".git/") for p in paths))

    def test_detect_unknown_formats_returned_as_unknown(self):
        write_text(self.ws / "random.txt", "just some prose\nnot a plan\n")
        result = self.plugin.migrate_detect()
        by_path = {c["path"]: c for c in result["candidates"]}
        self.assertIn("random.txt", by_path)
        self.assertEqual(by_path["random.txt"]["format"], "unknown")


class TestMigrateFrom(MigrateTmp):
    def _migrate(self, text, name="source.md"):
        write_text(self.ws / name, text)
        return self.plugin.migrate_from(name, force=True)

    def test_checklist(self):
        result = self._migrate("# Plan\n\n## Goal\nRefactor auth\n\n- [x] First\n- [ ] Second\n", "TODO.md")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["goal"], "Refactor auth")
        self.assertEqual(result["migrated_steps"], 2)
        cp = json.loads((self.ws / ".agent" / "cp.json").read_text(encoding="utf-8"))
        self.assertEqual(cp["g"], "Refactor auth")
        self.assertEqual([p["d"] for p in cp["p"]], ["First", "Second"])
        # done without evidence → done_unverified
        self.assertEqual(cp["p"][0]["s"], "done_unverified")
        self.assertEqual(cp["p"][1]["s"], "pending")
        self.assertEqual(cp["p"][0]["origin"], "migrated")
        self.assertTrue(cp["migrated"])

    def test_table_done_with_evidence_stays_done(self):
        result = self._migrate(
            "| Step | Status | Evidence |\n|------|--------|----------|\n"
            "| Setup | done | files created |\n| Implement | in_progress | src/auth.py |\n", "progress.md")
        self.assertTrue(result["ok"], result)
        cp = json.loads((self.ws / ".agent" / "cp.json").read_text(encoding="utf-8"))
        self.assertEqual(cp["p"][0]["s"], "done")
        self.assertEqual(cp["p"][1]["s"], "in_progress")
        self.assertEqual(cp["c"][0]["e"], "files created")
        self.assertEqual(cp["c"][0]["src"], "agent")

    def test_table_deps_and_effort_preserved(self):
        result = self._migrate(
            "| Step | Status | Deps | Effort |\n|------|--------|------|--------|\n"
            "| First | pending |   |  |\n| Second | pending | s1 | 5 |\n", "progress.md")
        self.assertTrue(result["ok"], result)
        cp = json.loads((self.ws / ".agent" / "cp.json").read_text(encoding="utf-8"))
        self.assertEqual(cp["p"][1]["deps"], ["s1"])
        self.assertEqual(cp["p"][1]["effort"], 5)

    def test_json_plan_goal_and_ids(self):
        result = self._migrate(
            '{"goal": "Ship it", "steps": [{"id": "a", "desc": "Alpha", "status": "done", "evidence": "verified"},'
            ' {"id": "b", "desc": "Beta", "status": "pending", "deps": ["a"]}]}', "plan.json")
        self.assertTrue(result["ok"], result)
        cp = json.loads((self.ws / ".agent" / "cp.json").read_text(encoding="utf-8"))
        self.assertEqual(cp["g"], "Ship it")
        self.assertEqual([p["id"] for p in cp["p"]], ["a", "b"])
        self.assertEqual(cp["p"][0]["s"], "done")
        self.assertEqual(cp["p"][1]["s"], "pending")
        self.assertEqual(cp["p"][1]["deps"], ["a"])

    def test_plain_text_markers(self):
        result = self._migrate("DONE: Setup\nIN PROGRESS: Testing\nTODO: Deploy\n", "notes.txt")
        self.assertTrue(result["ok"], result)
        cp = json.loads((self.ws / ".agent" / "cp.json").read_text(encoding="utf-8"))
        self.assertEqual([p["s"] for p in cp["p"]], ["done_unverified", "in_progress", "pending"])

    def test_unknown_format_best_effort(self):
        result = self._migrate("first\nsecond\nthird\n", "scratch.txt")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["migrated_steps"], 3)
        self.assertTrue(any("Unknown format" in w for w in result["warnings"]))
        cp = json.loads((self.ws / ".agent" / "cp.json").read_text(encoding="utf-8"))
        self.assertEqual([p["d"] for p in cp["p"]], ["first", "second", "third"])

    def test_no_goal_falls_back_to_filename(self):
        write_text(self.ws / "my-plan.md", "just prose with two lines\nmore prose\n")
        result = self.plugin.migrate_from("my-plan.md", force=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["goal"], "my-plan")
        self.assertTrue(any("No goal found" in w for w in result["warnings"]))

    def test_no_steps_is_an_error(self):
        write_text(self.ws / "empty.json", '{"goal": "x"}')
        result = self.plugin.migrate_from("empty.json", force=True)
        self.assertFalse(result["ok"])
        self.assertIn("no steps", result["error"])


class TestDryRun(MigrateTmp):
    def test_dry_run_does_not_write(self):
        write_text(self.ws / "TODO.md", "- [x] a\n- [ ] b\n")
        result = self.plugin.migrate_from("TODO.md", dry_run=True)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["dry_run"])
        self.assertIn("plan", result)
        self.assertTrue((self.ws / "TODO.md").is_file())
        self.assertFalse((self.ws / ".agent" / "cp.json").exists())

    def test_dry_run_does_not_backup(self):
        write_text(self.ws / "TODO.md", "- [x] a\n")
        result = self.plugin.migrate_from("TODO.md", dry_run=True)
        self.assertTrue(result["ok"], result)
        self.assertFalse((self.ws / ".agent" / "backup").exists())


class TestBackupRestore(MigrateTmp):
    def test_backup_created_and_restore_works(self):
        write_text(self.ws / "TODO.md", "# Plan\n- [x] a\n- [ ] b\n")
        result = self.plugin.migrate_from("TODO.md", force=True)
        self.assertTrue(result["ok"], result)
        backups = list((self.ws / ".agent" / "backup").glob("TODO.md.*"))
        self.assertGreaterEqual(len(backups), 1)
        backup_name = backups[0].name
        # remove the original to simulate loss (the original is never deleted by migrate)
        (self.ws / "TODO.md").unlink()
        restore = self.plugin.migrate_restore(backup_name)
        self.assertTrue(restore["ok"], restore)
        self.assertTrue((self.ws / "TODO.md").is_file())

    def test_list_backups_returns_entries(self):
        write_text(self.ws / "TODO.md", "- [x] a\n")
        result = self.plugin.migrate_from("TODO.md", force=True)
        self.assertTrue(result["ok"], result)
        listed = self.plugin.migrate_list_backups()
        self.assertTrue(listed["ok"], listed)
        self.assertGreaterEqual(len(listed["backups"]), 1)
        self.assertIn("original", listed["backups"][0])
        self.assertIn("backup_path", listed["backups"][0])


class TestStdin(MigrateTmp):
    def test_stdin_custom_format(self):
        payload = json.dumps({"goal": "Custom", "steps": [
            {"id": "x1", "desc": "Alpha", "status": "done", "evidence": "shipped"},
            {"id": "x2", "desc": "Beta", "status": "pending"},
        ]})
        r = run_cli("migrate", "--stdin", "--workspace", str(self.ws), input_text=payload)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = parse_json_stdout(r)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["goal"], "Custom")
        self.assertEqual(out["migrated_steps"], 2)
        cp = json.loads((self.ws / ".agent" / "cp.json").read_text(encoding="utf-8"))
        self.assertEqual([p["id"] for p in cp["p"]], ["x1", "x2"])
        self.assertEqual(cp["p"][0]["s"], "done")
        self.assertEqual(cp["p"][1]["s"], "pending")

    def test_stdin_and_from_conflict(self):
        r = run_cli("migrate", "--stdin", "--from", "TODO.md", "--workspace", str(self.ws),
                    input_text='{"goal": "x", "steps": []}')
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        out = parse_json_stdout(r)
        self.assertFalse(out["ok"])


class TestExistingState(MigrateTmp):
    def test_already_initialized_refuses(self):
        self.plugin.init(goal="Setup", plan=[{"id": "c1", "d": "Step", "s": "pending"}])
        write_text(self.ws / "TODO.md", "- [x] done step\n")
        result = self.plugin.migrate_from("TODO.md")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result.get("already_initialized"))
        self.assertFalse(result.get("dry_run"))

    def test_force_overwrites_and_backs_up(self):
        self.plugin.init(goal="Setup", plan=[{"id": "c1", "d": "Step", "s": "pending"}])
        write_text(self.ws / "TODO.md", "- [x] done step\n")
        result = self.plugin.migrate_from("TODO.md", force=True)
        self.assertTrue(result["ok"], result)
        self.assertFalse(result.get("already_initialized"))
        self.assertEqual(result["migrated_steps"], 1)
        cp = json.loads((self.ws / ".agent" / "cp.json").read_text(encoding="utf-8"))
        self.assertEqual(cp["p"][0]["origin"], "migrated")
        backups = list((self.ws / ".agent" / "backup").glob("cp-overwrite-*.json"))
        self.assertGreaterEqual(len(backups), 1)


if __name__ == "__main__":
    unittest.main()
