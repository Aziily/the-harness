"""Contract and regression tests for Skill Tree read/history API (Slice 1 of #627)."""
import os
from pathlib import Path
import subprocess
import tempfile
from unittest import TestCase, mock

import helpers  # noqa: F401


def _walk(nodes):
    for node in nodes or ():
        yield node
        yield from _walk(node.get("children"))


class SkillTreeApiTests(TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.env = mock.patch.dict(
            os.environ,
            {"HARNESS_HOME": self.folder.name, "HARNESS_DATA": self.folder.name},
        )
        self.env.start()
        from harness_agent.memory.state import Identity

        self.identity = Identity("default")

    def tearDown(self):
        self.env.stop()
        self.folder.cleanup()

    def test_tree_full_exposes_summary_custom_flag_commit_count_and_changed_nodes(self):
        from harness_agent.tree.reactions import Tree

        tree = Tree(self.identity)
        before = tree.full()
        self.assertIn("summary", before)
        summary0 = before["summary"]
        all_nodes0 = list(_walk(before["nodes"]))
        self.assertEqual(summary0["total"], len(all_nodes0))
        self.assertEqual(summary0["custom"], 0)
        self.assertGreater(summary0["hard"], 0)
        self.assertGreater(summary0["leaves"], 0)
        self.assertTrue(all(n.get("custom") is False for n in all_nodes0))
        commits0 = before["git"]["total_commits"]
        self.assertGreaterEqual(commits0, 1)

        tree.add(
            "demo_skill_branch",
            when={"event": "demo.ping"},
            do={"nothing": True},
            under="dispatch",
            about="Ignore demo ping",
            authority="owner",
        )
        after = tree.full()
        all_nodes1 = {n["name"]: n for n in _walk(after["nodes"])}
        self.assertTrue(all_nodes1["demo_skill_branch"]["custom"])
        self.assertFalse(all_nodes1["root"]["custom"])
        self.assertEqual(after["summary"]["custom"], 1)
        self.assertEqual(after["summary"]["total"], summary0["total"] + 1)
        self.assertEqual(after["git"]["total_commits"], commits0 + 1)

        latest = after["git"]["log"][0]
        self.assertIn("nodes", latest)
        self.assertIn("demo_skill_branch", latest["nodes"])

        diff_text = tree.git_commit_diff(latest["sha"])
        self.assertIn("demo_skill_branch", diff_text)
        # Initial root commit diff also works without parent error
        oldest = tree.git_log(limit=100)[-1]
        root_diff = tree.git_commit_diff(oldest["sha"])
        self.assertTrue(bool(root_diff.strip()))

        with self.assertRaises(ValueError):
            tree.git_commit_diff("--no-index")

    def test_merge_log_lists_nodes_changed_relative_to_first_parent(self):
        from harness_agent.tree.tree_git import TreeGitRepo

        repo_dir = Path(self.folder.name) / "merge-fixture"
        repo_dir.mkdir()

        def git(*args):
            return subprocess.run(
                ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", *args],
                cwd=repo_dir, check=True, capture_output=True, text=True,
            ).stdout.strip()

        git("init", "-b", "main")
        git("commit", "--allow-empty", "-m", "base")
        git("checkout", "-b", "side")
        (repo_dir / "nodes").mkdir()
        (repo_dir / "nodes" / "leaf.json").write_text("{}", encoding="utf-8")
        git("add", "nodes/leaf.json")
        git("commit", "-m", "add leaf")
        git("checkout", "main")
        (repo_dir / "nodes").mkdir(exist_ok=True)
        (repo_dir / "nodes" / "main_only.json").write_text("{}", encoding="utf-8")
        git("add", "nodes/main_only.json")
        git("commit", "-m", "add main-only node")
        git("merge", "--no-ff", "-m", "merge side", "side")

        repo = TreeGitRepo(repo_dir)
        rows = repo.log(include_nodes=True)
        latest = rows[0]
        self.assertEqual(latest["sha"], git("rev-parse", "HEAD"))
        self.assertEqual(latest["nodes"], ["leaf"])
        self.assertEqual(next(row["nodes"] for row in rows if row["message"] == "add leaf"), ["leaf"])
        diff = repo.commit_diff(latest["sha"])
        self.assertIn("nodes/leaf.json", diff)
        self.assertNotIn("nodes/main_only.json", diff)

    def test_host_tree_git_log_and_git_diff_actions(self):
        from harness.host.http import Problem
        from harness_agent import host as agent_host
        from harness_agent.tree.reactions import Tree

        tree = Tree(self.identity)
        tree.add(
            "host_git_leaf",
            when={"event": "demo.host"},
            do={"nothing": True},
            under="dispatch",
            about="Host diff test",
            authority="owner",
        )

        class FakeLife:
            def __init__(self, t):
                self.tree = t

        with mock.patch.object(agent_host, "_life", return_value=FakeLife(tree)):
            log_res = agent_host.tree(None, {"action": "git_log", "limit": 5})
            self.assertGreaterEqual(log_res["total_commits"], 2)
            self.assertGreaterEqual(len(log_res["log"]), 2)
            top = log_res["log"][0]
            self.assertIn("host_git_leaf", top["nodes"])

            first = agent_host.tree(None, {"action": "git_log", "limit": 1})
            second = agent_host.tree(None, {"action": "git_log", "limit": 1, "offset": 1})
            self.assertEqual(first["log"], log_res["log"][:1])
            self.assertEqual(second["log"], log_res["log"][1:2])
            self.assertEqual(second["history_head"], top["sha"])
            self.assertEqual(first["head"], top["sha"][:10])
            empty = agent_host.tree(None, {"action": "git_log", "limit": 1, "offset": first["total_commits"]})
            self.assertEqual(empty["log"], [])
            for offset in (-1, True, 1.5, "1", 2 ** 31):
                with self.subTest(offset=offset), self.assertRaises(Problem) as ctx:
                    agent_host.tree(None, {"action": "git_log", "offset": offset})
                self.assertEqual(ctx.exception.code, "bad_request")

            diff_res = agent_host.tree(None, {"action": "git_diff", "ref": top["sha"]})
            self.assertEqual(diff_res["ref"], top["sha"])
            self.assertIn("host_git_leaf", diff_res["diff"])

            with self.assertRaises(Problem) as ctx:
                agent_host.tree(None, {"action": "git_diff", "ref": "--option-inject"})
            self.assertEqual(ctx.exception.code, "bad_request")
