"""Manifest directory tracking tests. Run with: python -m unittest discover -s tests -v"""
import json
import shutil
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


def init_with_paths(ws, paths):
    plugin = CheckpointPlugin(ws)
    return plugin.init(goal="G", plan=[
        {"id": "c1", "d": "D", "s": "pending",
         "v": {"type": "artifact", "paths": paths, "checks": ["exists"]}},
    ])


class TestDirectoryTracking(Tmp):
    def test_directory_tracked_without_hash(self):
        (self.ws / "docs").mkdir()
        (self.ws / "file.txt").write_text("x", encoding="utf-8")
        r = init_with_paths(self.ws, ["docs", "file.txt"])
        self.assertTrue(r["ok"], r)
        mf = read_json(self.plugin.mf_file)
        self.assertIn("docs", mf)
        self.assertEqual(mf["docs"]["type"], "directory")
        self.assertTrue(mf["docs"]["exists"])
        self.assertIsNone(mf["docs"]["hash"])
        self.assertEqual(mf["file.txt"]["type"], "file")
        self.assertIsNotNone(mf["file.txt"]["hash"])


class TestDirectoryVerification(Tmp):
    def test_directory_verified_by_existence(self):
        (self.ws / "sub").mkdir()
        init_with_paths(self.ws, ["sub"])
        out = self.plugin.verify(paths=["sub"])
        self.assertTrue(out["ok"], out)
        rec = out["paths"][0]
        self.assertEqual(rec["path"], "sub")
        self.assertEqual(rec["type"], "directory")
        self.assertTrue(rec["exists"])
        self.assertIsNone(rec["hash"])
        self.assertTrue(rec["matches_manifest"])

    def test_missing_directory_flagged(self):
        (self.ws / "sub").mkdir()
        init_with_paths(self.ws, ["sub"])
        (self.ws / "sub").rmdir()
        out = self.plugin.verify(paths=["sub"])
        rec = out["paths"][0]
        self.assertEqual(rec["type"], "directory")
        self.assertFalse(rec["exists"])
        self.assertFalse(rec["matches_manifest"])
        self.assertFalse(out["ok"])


class TestDirectoryDeletionDetected(Tmp):
    def test_deleted_directory_reported(self):
        (self.ws / "sub").mkdir()
        init_with_paths(self.ws, ["sub"])
        (self.ws / "sub").rmdir()
        out = self.plugin.load()
        warnings = (out.get("mf") or {}).get("w") or []
        self.assertIn("Missing: sub", warnings, warnings)
        doc = self.plugin.doctor()
        self.assertIn("Missing: sub", doc.get("warnings") or [])


class TestDirectoryMtimeChange(Tmp):
    def test_directory_mtime_change_reported(self):
        (self.ws / "sub").mkdir()
        init_with_paths(self.ws, ["sub"])
        out = self.plugin.brief()
        self.assertFalse(out.get("w"), out.get("w"))
        (self.ws / "sub" / "inside.txt").write_text("x", encoding="utf-8")
        out = self.plugin.brief()
        self.assertTrue(any("Changed: sub" in w for w in (out.get("w") or [])), out.get("w"))


class TestMixedManifests(Tmp):
    def test_mixed_files_and_directories(self):
        (self.ws / "docs").mkdir()
        (self.ws / "file.txt").write_text("x", encoding="utf-8")
        init_with_paths(self.ws, ["docs", "file.txt"])
        out = self.plugin.verify()
        self.assertTrue(out["ok"], out)
        by_path = {r["path"]: r for r in out["paths"]}
        self.assertEqual(by_path["docs"]["type"], "directory")
        self.assertTrue(by_path["docs"]["exists"])
        self.assertTrue(by_path["docs"]["matches_manifest"])
        self.assertEqual(by_path["file.txt"]["type"], "file")
        self.assertTrue(by_path["file.txt"]["matches_manifest"])


class TestDirectoryInVerificationSpec(Tmp):
    def test_directory_path_in_spec_works(self):
        (self.ws / "docs").mkdir()
        r = init_with_paths(self.ws, ["docs"])
        self.assertTrue(r["ok"], r)
        out = self.plugin.check(step_id="c1")
        self.assertTrue(out.get("ok"), out)
        self.assertTrue(out.get("passed"), out)


class TestBackwardCompat(Tmp):
    def test_old_manifest_without_type_field_loads(self):
        (self.ws / "file.txt").write_text("x", encoding="utf-8")
        (self.ws / "sub").mkdir()
        self.plugin.init(goal="G", plan=[{"id": "c1", "d": "D", "s": "pending"}])
        f_st = (self.ws / "file.txt").stat()
        d_st = (self.ws / "sub").stat()
        (self.plugin.mf_file).write_text(json.dumps({
            "file.txt": {"s": 1, "m": f_st.st_mtime,
                         "h": "ignored", "mode": "full"},
            "sub": {"s": 0, "m": d_st.st_mtime,
                    "h": "dir:0:1", "mode": "full"},
        }), encoding="utf-8")
        out = self.plugin.load()
        warnings = (out.get("mf") or {}).get("w") or []
        self.assertEqual(warnings, [], warnings)
        store, err = self.plugin._load_manifest()
        self.assertEqual(err, None)
        self.assertEqual(store["file.txt"]["type"], "file")
        self.assertEqual(store["file.txt"]["size"], 1)
        self.assertEqual(store["sub"]["type"], "file")  # legacy entry defaults to file
        self.assertEqual(store["sub"]["size"], 0)
        out2 = self.plugin.verify(paths=["file.txt"])
        self.assertTrue(out2["ok"], out2)


class TestDoctorRepairDirectories(Tmp):
    def test_doctor_repair_upgrades_stale_directory_entry(self):
        (self.ws / "sub").mkdir()
        init_with_paths(self.ws, ["sub"])
        (self.ws / "sub").rmdir()
        out = self.plugin.doctor(repair=True)
        self.assertTrue(out.get("ok"), out)
        self.assertTrue(out.get("repaired"), out)
        mf = read_json(self.plugin.mf_file)
        self.assertIn("sub", mf)
        self.assertEqual(mf["sub"]["type"], "directory")
        self.assertFalse(mf["sub"]["exists"])
        self.assertIsNone(mf["sub"]["hash"])


class TestBriefNoDirectoryWarnings(Tmp):
    def test_brief_shows_no_directory_warnings(self):
        (self.ws / "sub").mkdir()
        init_with_paths(self.ws, ["sub"])
        out = self.plugin.brief()
        self.assertTrue(out.get("w") in (None, []), out.get("w"))
