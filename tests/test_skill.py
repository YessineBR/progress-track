"""Skill bundle tests. Run with: python -m unittest discover -s tests -v"""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "skills" / "progress-track"
SKILL_MD = SKILL_DIR / "SKILL.md"
CHECKPOINT_PY = SKILL_DIR / "checkpoint.py"

# stdlib modules the engine is allowed to import
STDLIB = {
    "argparse", "base64", "binascii", "calendar", "collections", "contextlib", "csv",
    "dataclasses", "datetime", "decimal", "difflib", "email", "fnmatch",
    "fractions", "functools", "getpass", "hashlib", "hmac", "html", "http",
    "importlib", "ipaddress", "io", "itertools", "json", "logging", "math",
    "mimetypes", "multiprocessing", "numbers", "operator", "os", "pathlib",
    "pickle", "platform", "pprint", "random", "re", "shlex", "shutil", "signal",
    "socket", "sqlite3", "statistics", "string", "struct", "subprocess", "sys",
    "tempfile", "textwrap", "threading", "time", "tokenize", "typing", "unittest", "urllib",
    "progress_track",
    "uuid", "xml", "xmlrpc", "zipfile", "zoneinfo",
}


def parse_frontmatter(text):
    m = re.match(r"^---\n(.*?)\n---\n(.*)", text, re.DOTALL)
    if not m:
        raise AssertionError("SKILL.md has no YAML frontmatter")
    name = re.search(r"^name:\s*(.+)$", m.group(1), re.M)
    desc = re.search(r"^description:\s*(.*)$", m.group(1), re.M)
    return {
        "name": name.group(1).strip() if name else None,
        "description": desc.group(1).strip() if desc else None,
        "body": m.group(2),
    }


class SkillBundleTests(unittest.TestCase):
    def test_frontmatter_valid(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        info = parse_frontmatter(text)
        self.assertEqual(info["name"], "progress-track")
        self.assertIsNotNone(info["description"])
        self.assertNotEqual(info["description"], "")

    def test_name_in_folder_and_frontmatter(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        info = parse_frontmatter(text)
        folder = SKILL_DIR.name
        self.assertEqual(folder, info["name"])
        self.assertRegex(info["name"], r"^[a-z0-9]+(-[a-z0-9]+)*$")
        self.assertLessEqual(len(info["name"]), 64)

    def test_description_present_and_bounded(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        info = parse_frontmatter(text)
        # crude folded-scalar decode
        m = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
        block = m.group(1)
        lines = block.splitlines()
        desc_lines = []
        in_desc = False
        for l in lines:
            if l.startswith("description:"):
                in_desc = True
                rest = l.split(":", 1)[1].strip()
                if rest and rest != ">" and rest != "|":
                    desc_lines.append(rest)
                continue
            if in_desc:
                if l.strip() == "" or l[0] == " ":
                    if l.strip():
                        desc_lines.append(l.strip())
                elif l.startswith("name:") or l.startswith("license:") or l.startswith("metadata:"):
                    in_desc = False
        desc = " ".join(desc_lines)
        self.assertGreater(len(desc), 20)
        self.assertLessEqual(len(desc), 1024)

    def test_folder_matches_frontmatter_name(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        info = parse_frontmatter(text)
        self.assertEqual(SKILL_DIR.name, info["name"])

    def test_checkpoint_py_present_and_stdlib_only(self):
        self.assertTrue(CHECKPOINT_PY.is_file())
        text = CHECKPOINT_PY.read_text(encoding="utf-8")
        imports = re.findall(r"^(?:import|from)\s+([a-zA-Z_][a-zA-Z0-9_]*)", text, re.M)
        for imp in imports:
            self.assertIn(imp, STDLIB, f"Non-stdlib import: {imp}")

    def test_no_triggers_key(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        m = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
        fm = m.group(1)
        self.assertNotIn("triggers:", fm)


if __name__ == "__main__":
    unittest.main()
