"""End-to-end offline tests for the `applicant-skill-tree` adoptable Ghost Bot Skill Tree."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import runpy
import sys
import tempfile
import unittest

PACKAGE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = PACKAGE_DIR.parent.parent
for path in (REPO_ROOT / "src", REPO_ROOT / "packages/agent", REPO_ROOT / "packages/core"):
    if path.is_dir() and str(path) not in sys.path:
        sys.path.insert(0, str(path))

from harness.sdk import load_package_manifest  # noqa: E402
from harness_agent.identity.take import adopt, test_adopted  # noqa: E402
from harness_agent.memory.state import Identity  # noqa: E402
from harness_agent.tree.reactions import Tree  # noqa: E402


class ApplicantSkillTreeTests(unittest.TestCase):
    def test_manifest_is_valid(self):
        loaded = load_package_manifest(PACKAGE_DIR)
        self.assertEqual(loaded.name, "applicant-skill-tree")

    def test_adopt_and_self_test_all_four_skills_and_tree_branches(self):
        with tempfile.TemporaryDirectory(prefix="applicant-tree-test-") as td:
            agents_root = Path(td)
            adopted = adopt(str(PACKAGE_DIR), id="applicant", root=agents_root, log=lambda *_: None)
            self.assertEqual(adopted["identity"], "applicant")
            self.assertEqual(adopted["skipped"], [], f"Unexpected skipped tree nodes: {adopted['skipped']}")
            self.assertEqual(
                sorted(adopted["skills"]),
                ["advisor_ingest", "material_audit", "schedule_booking", "slide_deck_planner"],
            )
            self.assertEqual(len(adopted["reactions"]), 11)

            identity = Identity("applicant", root=agents_root)
            results = test_adopted(identity)
            self.assertEqual(len(results), 4)
            for row in results:
                self.assertTrue(row["ok"], f"Skill {row['skill']} failed adopt --test: {row}")
                self.assertEqual(row["evidence"], "own_test")

            tree = Tree(identity)
            for node_name in (
                "applicant_copilot",
                "applicant_slides_branch",
                "interview_slides_gate",
                "interview_slides_blueprint",
                "applicant_schedule_branch",
                "interview_email_booking",
                "deadline_calendar_check",
                "applicant_advisor_branch",
                "advisor_roster_import",
                "applicant_materials_branch",
                "materials_completeness_audit",
            ):
                node = tree.node(node_name)
                self.assertIsNotNone(node, f"Missing node {node_name}")
                self.assertFalse(node.get("enabled", True), "Adopted nodes must start disabled")
                tree.enable(node_name, True)
                self.assertTrue(tree.node(node_name).get("enabled"))

    def test_all_four_skills_run_on_sample_workspace(self):
        skills_dir = PACKAGE_DIR / "identity" / "applicant-assistant" / "skills"
        sample = PACKAGE_DIR / "sample-workspace"
        now_ts = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc).timestamp()

        # 1. Material audit
        mat = runpy.run_path(str(skills_dir / "material_audit" / "program.py"))["main"](
            event={}, waiting=[], now=now_ts, sources=str(sample / "materials")
        )
        self.assertIn("escalate", mat)
        self.assertEqual(mat["audit"]["total_files"], 3)
        self.assertTrue(any("needs_pdf_export" in it["issues"] for it in mat["audit"]["flagged"]))

        # 2. Advisor ingest + CV positioning + reputation ranking + web research tasks
        adv = runpy.run_path(str(skills_dir / "advisor_ingest" / "program.py"))["main"](
            event={},
            waiting=[],
            now=now_ts,
            sources=str(sample / "advisors"),
        )
        self.assertIn("escalate", adv)
        self.assertEqual(len(adv["advisors"]), 3)
        self.assertEqual(adv["advisors"][0]["name"], "Prof. Alice Chen")
        self.assertEqual(adv["advisors"][0]["fit_score"], 1.0)
        self.assertEqual(adv["advisors"][0]["positioning"]["tier"], "target")
        self.assertEqual(adv["advisors"][0]["reputation_eval"]["rating_5"], 4.7)
        park = next(a for a in adv["advisors"] if a["name"] == "Prof. David Park")
        self.assertEqual(park["positioning"]["tier"], "reach")
        self.assertTrue(park["reputation_eval"]["red_flags"])
        zhang = next(a for a in adv["advisors"] if a["name"] == "Prof. Lin Zhang")
        self.assertEqual(zhang["positioning"]["tier"], "needs_intel")
        self.assertTrue(any(t["advisor"] == "Prof. Lin Zhang" for t in adv["web_research_tasks"]))

        # 3. Schedule booking
        sched = runpy.run_path(str(skills_dir / "schedule_booking" / "program.py"))["main"](
            event={},
            waiting=[],
            now=now_ts,
            sources=str(sample / "schedule"),
            local_tz="Asia/Shanghai",
        )
        self.assertIn("escalate", sched)
        self.assertIsNotNone(sched["schedule"]["recommended_slot"])
        self.assertEqual(sched["schedule"]["recommended_slot"]["label"], "MIT CSAIL Option B")

        # 4. Slide deck planner
        slides = runpy.run_path(str(skills_dir / "slide_deck_planner" / "program.py"))["main"](
            event={},
            waiting=[],
            now=now_ts,
            sources=str(sample / "slides"),
            duration_min=15,
            deck_type="phd_interview",
            language="zh",
        )
        self.assertIn("escalate", slides)
        self.assertEqual(slides["blueprint"]["warnings"], [])
        self.assertGreaterEqual(slides["blueprint"]["core_slide_count"], 6)


if __name__ == "__main__":
    unittest.main()
