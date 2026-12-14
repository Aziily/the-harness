"""Contract tests for tools/dev_check.py and its CI SSOT alignment."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import dev_check  # noqa: E402


class DevCheckContractTests(unittest.TestCase):
    def test_clean_packages_exist_with_manifests(self):
        self.assertGreaterEqual(len(dev_check.CLEAN_PACKAGES), 10)
        for name in dev_check.CLEAN_PACKAGES:
            manifest = ROOT / "packages" / name / "package.toml"
            self.assertTrue(manifest.is_file(), f"Missing manifest for clean package {name!r}: {manifest}")

    def test_referenced_test_modules_exist(self):
        for group_name, modules in (
            ("CORE_TESTS", dev_check.CORE_TESTS),
            ("AGENT_CONTRACT_TESTS", dev_check.AGENT_CONTRACT_TESTS),
            ("WINDOWS_CORE_TESTS", dev_check.WINDOWS_CORE_TESTS),
        ):
            self.assertEqual(len(modules), len(set(modules)), f"Duplicate test module in {group_name}")
            for mod in modules:
                path = ROOT / "tests" / f"{mod}.py"
                self.assertTrue(path.is_file(), f"{group_name} references missing test file: {path}")

    def test_build_pythonpath_uses_explicit_separator_and_deduplicates(self):
        root = Path("/repo")
        win_path = dev_check.build_pythonpath(root, existing="C:\\custom;/repo/src", sep=";")
        parts = win_path.split(";")
        self.assertEqual(parts[0], str(root / "src"))
        self.assertIn(str(root / "packages/agent"), parts)
        self.assertIn("C:\\custom", parts)
        self.assertEqual(parts.count(str(root / "src")), 1)

    def test_list_json_exposes_all_groups(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = dev_check.main(["--list", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        for key in ("default_groups", "all_groups", "clean_packages", "core_tests", "agent_contract_tests", "windows_core_tests", "js_tests"):
            self.assertIn(key, payload)
        self.assertIn("test_dev_check", payload["core_tests"])
        self.assertGreater(len(payload["js_tests"]), 0)
        normalized_js_tests = [path.replace("\\", "/") for path in payload["js_tests"]]
        self.assertIn("plugins/orca-the-harness/tests/manifest.test.mjs", normalized_js_tests)

    def test_ci_workflow_consumes_dev_check_as_ssot(self):
        ci_text = (ROOT / ".github/workflows/checks.yml").read_text(encoding="utf-8")
        self.assertIn("python tools/dev_check.py --only lint", ci_text)
        self.assertIn("python tools/dev_check.py --only core", ci_text)
        self.assertIn("python tools/dev_check.py --only agent", ci_text)
        self.assertIn("python tools/dev_check.py --only packages", ci_text)
        self.assertIn("windows-core", ci_text)


if __name__ == "__main__":
    unittest.main()
