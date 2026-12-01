"""CLI tests. Run with: python -m unittest discover -s tests -v"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE_PY = ROOT / "skills" / "progress-track" / "checkpoint.py"


def run_cli(*args, cwd=None, input_text=None):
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


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.ws.mkdir(parents=True, exist_ok=True)
        # init via subprocess
        plan = {
            "goal": "Test goal",
            "plan": [
                {"id": "c1", "d": "First", "s": "done", "v": {"type": "test", "cmd": "pytest", "expect": "exit 0"}},
                {"id": "c2", "d": "Second", "s": "pending", "v": {"type": "artifact", "paths": ["x.md"], "checks": ["exists"]}},
            ],
        }
        (self.ws / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        (self.ws / "x.md").write_text("x", encoding="utf-8")

    def test_init_load_save_verify_status_via_subprocess(self):
        self.assertEqual(subprocess.run([sys.executable, str(ENGINE_PY), "--help"], capture_output=True, text=True, timeout=30).returncode, 0)

        # init
        r = run_cli("init", "--plan-file", "plan.json", "--workspace", str(self.ws))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        init_out = parse_json_stdout(r)
        self.assertTrue(init_out["ok"])
        self.assertFalse(init_out.get("already_initialized", False))

        # load
        r = run_cli("load", "--workspace", str(self.ws))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        load_out = parse_json_stdout(r)
        self.assertEqual(load_out["g"], "Test goal")
        self.assertEqual([p["id"] for p in load_out["p"]], ["c1", "c2"])

        # save with evidence
        save_input = {
            "plan": [
                {"id": "c1", "d": "First", "s": "done", "v": {"type": "test", "cmd": "pytest", "expect": "exit 0"}},
                {"id": "c2", "d": "Second", "s": "pending", "v": {"type": "artifact", "paths": ["x.md"], "checks": ["exists"]}},
            ],
            "current_step": "c2",
            "completed": [{"id": "c1", "e": "first done"}],
            "summary": "progress",
            "evidence": [{"step_id": "c1", "type": "test", "data": {"cmd": "pytest", "exit": 0}}],
        }
        (self.ws / "save.json").write_text(json.dumps(save_input), encoding="utf-8")
        r = run_cli("save", "--input", "save.json", "--workspace", str(self.ws))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        save_out = parse_json_stdout(r)
        self.assertTrue(save_out["ok"])
        self.assertEqual(save_out["cs"], "c2")

        # verify
        r = run_cli("verify", "--workspace", str(self.ws))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        verify_out = parse_json_stdout(r)
        self.assertIn("paths", verify_out)

        # status (one line per checkpoint, plain text)
        r = run_cli("status", "--workspace", str(self.ws))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("c1", r.stdout)
        self.assertIn("c2", r.stdout)

    def test_save_rejects_bad_input(self):
        r = run_cli("save", "--input", "-", "--workspace", str(self.ws), input_text="not json")
        self.assertNotEqual(r.returncode, 0)

    def test_init_goal_only_writes_template_with_goal(self):
        r = run_cli("init", "--goal", "Goal only", "--workspace", str(self.ws))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = parse_json_stdout(r)
        self.assertTrue(out["ok"])
        self.assertIn("next_action", out)


if __name__ == "__main__":
    unittest.main()
