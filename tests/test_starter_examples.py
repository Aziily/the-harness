"""Offline checks for installable starter packages and skills."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import check as package_check  # noqa: E402

EXAMPLES = (
    ROOT / "examples/minimal-package",
    ROOT / "examples/minimal-channel",
)
FOLDER_TRIAGE = ROOT / "examples/folder-triage-skill"


class StarterExamplesTests(unittest.TestCase):
    def test_examples_pass_package_boundary_checker(self):
        everything = package_check.packages_in(ROOT / "packages")
        for folder in EXAMPLES:
            with self.subTest(example=folder.name):
                self.assertTrue((folder / "package.toml").is_file())
                self.assertTrue((folder / "README.md").is_file())
                problems = package_check.check(folder, everything)
                self.assertEqual(problems, [], f"{folder.name} failed tools/check.py: {problems}")

    def test_examples_offline_unit_tests_pass(self):
        for folder in (*EXAMPLES, FOLDER_TRIAGE):
            with self.subTest(example=folder.name):
                tests_dir = folder / "tests"
                self.assertTrue(tests_dir.is_dir())
                proc = subprocess.run(
                    [sys.executable, "-m", "unittest", "discover", "-s", str(tests_dir)],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, f"{folder.name} tests failed:\n{proc.stdout}\n{proc.stderr}")

    def test_folder_triage_dispatches_installed_skill(self):
        from harness_agent.identity import take
        from harness_agent.memory import sources
        from harness_agent.memory.learning import check_read_only_python_source
        from harness_agent.memory.state import Identity
        from harness_agent.places.chats import MAIN
        from harness_agent.runtime.life import Life

        self.assertEqual(check_read_only_python_source((FOLDER_TRIAGE / "program.py").read_text(encoding="utf-8")),
                         (True, "read-only"))
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(os.environ, {
            "HARNESS_DATA": str(Path(temporary) / "data"),
            "HARNESS_HOME": str(Path(temporary) / "home"),
            "HARNESS_UPDATE_CHECK": "0",
        }):
            offline = mock.Mock(side_effect=AssertionError("folder triage must not use a model or task"))
            life = Life(Identity("triage"), model=offline, tasks=offline, orient_on_start=False)
            try:
                self.assertEqual(sources.add(life, str(FOLDER_TRIAGE))["added"], ["folder_triage"])
                adopted = take.test_adopted(life.identity, names=["folder_triage"])
                self.assertEqual([result["ok"] for result in adopted], [True], adopted)
                added = life.tree.evolve(
                    authority="own", op="add", name="triage_inbox_changes",
                    about="Count changed paths by file type", anchor_leaf="unhandled_world",
                    when={"event": "folder.changed", "place": "inbox"}, do={"skill": "folder_triage"},
                )
                self.assertNotIn("error", added)
                taken = life._route(MAIN, {
                    "kind": "folder.changed", "scope": "world", "place": "inbox",
                    "seq": 1, "time": life.clock(), "data": {"files": ["notes.md", "data.csv", "README"]},
                })
                self.assertEqual(taken["node"], "triage_inbox_changes")
                outcome = next(row for row in life.chats.read(MAIN) if row.get("verb") == "skill folder_triage")
                self.assertEqual(outcome["end"], "done", outcome)
                self.assertEqual(json.loads(outcome["result"]),
                                 {"documents": 1, "data": 1, "images": 0, "other": 1})
                offline.assert_not_called()
            finally:
                life.close()


if __name__ == "__main__":
    unittest.main()
