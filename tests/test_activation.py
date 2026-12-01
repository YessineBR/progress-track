"""Activation scaffolding tests: install-rules.

Run with: python -m unittest discover -s tests -v (or: tests.test_activation)
"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import importlib.util

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "skills" / "progress-track"
spec = importlib.util.spec_from_file_location("checkpoint", SKILL_DIR / "checkpoint.py")
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)


def file_sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)

    def current(self, workspace=None):
        return Path(self.ws if workspace is None else workspace)


class TestInstallRules(Tmp):
    def _run(self, harness="opencode", global_scope=False):
        return engine._install_rules(workspace=self.ws, harness=harness, global_scope=global_scope)

    def test_clean_target_created(self):
        result = self._run("opencode")
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["action"], "created")
        target = self.ws / "AGENTS.md"
        self.assertTrue(target.is_file())
        text = target.read_text(encoding="utf-8")
        self.assertIn("progress-track:start", text)
        self.assertIn("progress-track:end", text)
        self.assertEqual(text.count("progress-track:start"), 1)

    def test_idempotent_second_run(self):
        r1 = self._run("opencode")
        self.assertTrue(r1.get("ok"), r1)
        r2 = self._run("opencode")
        self.assertTrue(r2.get("ok"), r2)
        self.assertEqual(r2["action"], "already_present")
        text = (self.ws / "AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("progress-track:start"), 1)

    def test_never_duplicates_across_runs(self):
        for _ in range(3):
            self._run("opencode")
        text = (self.ws / "AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("progress-track:start"), 1)
        self.assertEqual(text.count("progress-track:end"), 1)

    def test_backs_up_existing_file(self):
        target = self.ws / "AGENTS.md"
        target.write_text("# Existing\n\nKeep this.\n", encoding="utf-8")
        original = target.read_text(encoding="utf-8")
        result = self._run("opencode")
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["action"], "appended")
        # backup holds the pre-install content
        backup = self.ws / "AGENTS.md.bak"
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_text(encoding="utf-8"), original)
        # original content preserved, marker added once
        text = target.read_text(encoding="utf-8")
        self.assertIn("Keep this.", text)
        self.assertEqual(text.count("progress-track:start"), 1)

    def test_only_touches_target_file(self):
        # unrelated files + an unrelated sub-directory survive byte-identically
        (self.ws / "keep.md").write_text("important\n", encoding="utf-8")
        sub = self.ws / "docs"
        sub.mkdir()
        (sub / "notes.md").write_text("sub\n", encoding="utf-8")
        before = {p: file_sha(p) for p in self.ws.rglob("*") if p.is_file()}
        result = self._run("opencode")
        self.assertTrue(result.get("ok"), result)
        # only AGENTS.md (+ an optional .bak) — nothing else changes
        paths_now = [p for p in self.ws.rglob("*") if p.is_file()]
        new_files = {p for p in paths_now if p not in before}
        self.assertLessEqual(new_files, {self.ws / "AGENTS.md", self.ws / "AGENTS.md.bak"})
        after = {p: file_sha(p) for p in self.ws.rglob("*") if p.is_file()}
        for p, h in before.items():
            self.assertEqual(after[p], h, p)
        # no engine state dir is created by install-rules
        self.assertFalse((self.ws / ".agent").exists())

    def test_unknown_harness_reports_error(self):
        result = self._run("nonsense")
        self.assertFalse(result.get("ok"), result)
        self.assertIn("unknown harness", result.get("error", ""))

    def test_other_harnesses_land_in_their_targets(self):
        (self.ws / "CLAUDE.md").write_text("# Existing\n", encoding="utf-8")
        r = self._run("claude")
        self.assertTrue(r.get("ok"), r)
        self.assertTrue((self.ws / "CLAUDE.md").is_file())
        self.assertIn("Existing", (self.ws / "CLAUDE.md").read_text(encoding="utf-8"))

        r = self._run("cursor")
        self.assertTrue(r.get("ok"), r)
        self.assertTrue((self.ws / ".cursorrules").is_file())
        # opencode target is untouched by the cursor install
        self.assertFalse((self.ws / "AGENTS.md").exists())


class TestInstallRulesGlobal(Tmp):
    def test_global_scope_writes_home_not_workspace(self):
        fake_home = Path(self._tmp.name) / "home"
        fake_home.mkdir()
        with mock.patch.object(engine.Path, "home", return_value=fake_home):
            result = engine._install_rules(workspace=self.ws, harness="claude", global_scope=True)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["scope"], "global")
        self.assertTrue((fake_home / ".claude" / "CLAUDE.md").is_file())
        # project targets are untouched
        self.assertFalse((self.ws / "CLAUDE.md").exists())


if __name__ == "__main__":
    unittest.main()
