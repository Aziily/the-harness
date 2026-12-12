"""Contract & safety tests for Skill-Tree Bundle Share (export) and Semantic Merge."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from harness.sdk import Problem
from harness_agent import host as agent_host
from harness_agent.memory import state
from harness_agent.tree import bundle as tree_bundle
from harness_agent.tree.reactions import Tree


def _write_skill(identity: state.Identity, name: str, *, desc: str, program: str | None = None, test: str | None = None) -> None:
    folder = identity.directory / "skills" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n\n{desc}\n",
        encoding="utf-8",
    )
    if program is not None:
        (folder / "program.py").write_text(program, encoding="utf-8")
    if test is not None:
        (folder / "test.py").write_text(test, encoding="utf-8")


class SkillTreeShareMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = mock.patch.dict(os.environ, {"HARNESS_OFFLINE_REGISTRY": "1"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-skill-tree-test-")
        self.root = Path(self._tmp.name) / "agents"
        self.atlas = state.create("atlas", root=self.root)
        self.nova = state.create("nova", root=self.root)
        self.atlas_tree = Tree(self.atlas)
        self.nova_tree = Tree(self.nova)

        # Seed Atlas with a custom research subtree + 2 skills
        _write_skill(
            self.atlas,
            "arxiv_digest",
            desc="Summarize new arXiv papers into structured notes.",
            program="def run(ctx):\n    return {'ok': True, 'summary': 'digest'}\n",
            test="def test_run():\n    assert run({})['ok'] is True\n",
        )
        _write_skill(
            self.atlas,
            "shared_notifier",
            desc="Atlas version of shared notifier.",
            program="def run(ctx):\n    return {'sender': 'atlas'}\n",
        )
        with self.atlas_tree.batch("seed atlas skill tree", author="owner"):
            self.atlas_tree.add(
                "research_ops",
                {"event": "feed.arxiv"},
                None,
                parent="awake_own",
                kind="selector",
                about="Research paper triage subtree",
                authority="owner",
            )
            self.atlas_tree.add(
                "paper_digest_leaf",
                {"event": "feed.arxiv", "match": {"topic": "agents"}},
                {"skill": "arxiv_digest"},
                parent="research_ops",
                kind="leaf",
                about="Digest agent papers automatically",
                authority="owner",
            )
            self.atlas_tree.add(
                "daily_briefing",
                {"event": "calendar.due", "match": {"kind": "briefing"}},
                {"skill": "shared_notifier"},
                parent="research_ops",
                kind="leaf",
                about="Atlas daily briefing reflex",
                authority="owner",
            )

        # Seed Nova with a conflicting node (`daily_briefing`) and conflicting skill (`shared_notifier`)
        _write_skill(
            self.nova,
            "shared_notifier",
            desc="Nova version of shared notifier.",
            program="def run(ctx):\n    return {'sender': 'nova'}\n",
        )
        with self.nova_tree.batch("seed nova skill tree", author="owner"):
            self.nova_tree.add(
                "daily_briefing",
                {"event": "calendar.due", "match": {"kind": "ops"}},
                {"remind": "Nova ops standup"},
                parent="awake_own",
                kind="leaf",
                about="Nova daily standup reminder",
                authority="owner",
            )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_export_bundle_collects_subtree_skills_and_excludes_hard_invariants(self) -> None:
        bundle = tree_bundle.export_skill_tree(
            self.atlas,
            tree=self.atlas_tree,
            root_node="research_ops",
            include_skills=True,
        )
        self.assertEqual(bundle["format"], tree_bundle.BUNDLE_FORMAT)
        node_names = [n["name"] for n in bundle["nodes"]]
        self.assertEqual(node_names[0], "research_ops")
        self.assertIn("paper_digest_leaf", node_names)
        self.assertIn("daily_briefing", node_names)
        skill_names = [s["name"] for s in bundle["skills"]]
        self.assertEqual(skill_names, ["arxiv_digest", "shared_notifier"])
        self.assertTrue(bundle["skills"][0]["has_program"])
        self.assertTrue(bundle["skills"][0]["has_test"])

        # Exporting full custom tree must exclude hard invariants
        full_bundle = tree_bundle.export_skill_tree(self.atlas, tree=self.atlas_tree)
        self.assertNotIn("root", [n["name"] for n in full_bundle["nodes"]])
        self.assertNotIn("safety", [n["name"] for n in full_bundle["nodes"]])
        self.assertIn("root", full_bundle["scrubbed"]["hard_invariants_excluded"])

    def test_export_rejects_leaked_secret(self) -> None:
        secret = "sk-live-very-secret-token-987654321"
        places_path = self.atlas.directory / "places.json"
        places_path.write_text(json.dumps([{"id": "p1", "api_token": secret}]), encoding="utf-8")
        self.atlas_tree.add(
            "leaky_node",
            {"event": "test.leak"},
            {"remind": f"token is {secret}"},
            parent="awake_own",
            about="Accidentally includes secret",
            authority="owner",
        )
        with self.assertRaises(ValueError) as ctx:
            tree_bundle.export_skill_tree(self.atlas, tree=self.atlas_tree, root_node="leaky_node")
        self.assertIn("credential", str(ctx.exception).lower())

    def test_validate_bundle_blocks_path_traversal(self) -> None:
        bad = {
            "format": tree_bundle.BUNDLE_FORMAT,
            "nodes": [],
            "skills": [{"name": "evil", "files": {"SKILL.md": "---\nname: evil\n---\n", "../../pwn.py": "x"}}],
        }
        with self.assertRaises(ValueError):
            tree_bundle.validate_bundle(bad)

    def test_preview_and_apply_merge_rename_remaps_children_and_skills_safely(self) -> None:
        preview = tree_bundle.preview_skill_tree_merge(
            self.nova,
            target_tree=self.nova_tree,
            source_identity=self.atlas,
            source_tree=self.atlas_tree,
            default_strategy="rename",
        )
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["summary"]["nodes_add"], 2)  # research_ops, paper_digest_leaf
        self.assertEqual(preview["summary"]["nodes_conflict"], 1)  # daily_briefing
        self.assertEqual(preview["summary"]["skills_add"], 1)  # arxiv_digest
        self.assertEqual(preview["summary"]["skills_conflict"], 1)  # shared_notifier

        # Verify preview_tree marks added and renamed nodes for visualization
        def walk(items):
            for it in items:
                yield it
                yield from walk(it.get("children") or [])

        statuses = {n["name"]: n["merge_status"] for n in walk(preview["preview_tree"])}
        self.assertEqual(statuses["research_ops"], "add")
        self.assertEqual(statuses["paper_digest_leaf"], "add")
        self.assertEqual(statuses["daily_briefing_imported"], "rename")
        preview_renamed = next(n for n in walk(preview["preview_tree"]) if n["name"] == "daily_briefing_imported")
        self.assertEqual(preview_renamed["do"], {"skill": "shared_notifier_imported"})

        # Apply merge with rename strategy and default disabled reflexes
        res = tree_bundle.apply_skill_tree_merge(
            self.nova,
            target_tree=self.nova_tree,
            source_identity=self.atlas,
            source_tree=self.atlas_tree,
            default_strategy="rename",
            enable_imported=False,
        )
        self.assertTrue(res["ok"])
        applied = res["applied"]
        self.assertEqual(sorted(applied["nodes_added"]), ["paper_digest_leaf", "research_ops"])
        self.assertEqual(applied["nodes_renamed"], [{"from": "daily_briefing", "to": "daily_briefing_imported"}])
        self.assertEqual(applied["skills_added"], ["arxiv_digest"])
        self.assertEqual(applied["skills_renamed"], [{"from": "shared_notifier", "to": "shared_notifier_imported"}])

        # Verify imported node remapped skill reference to `shared_notifier_imported` and starts disabled
        renamed_node = self.nova_tree.node("daily_briefing_imported")
        self.assertIsNotNone(renamed_node)
        self.assertEqual(renamed_node["do"], {"skill": "shared_notifier_imported"})
        self.assertFalse(renamed_node["enabled"])

        # Verify original Nova node was preserved intact
        orig_nova = self.nova_tree.node("daily_briefing")
        self.assertEqual(orig_nova["do"], {"remind": "Nova ops standup"})

        # Verify L4 skill safety: imported program.py landed as program.proposed.py, NOT program.py
        arxiv_dir = self.nova.directory / "skills" / "arxiv_digest"
        self.assertTrue((arxiv_dir / "SKILL.md").is_file())
        self.assertTrue((arxiv_dir / "program.proposed.py").is_file())
        self.assertFalse((arxiv_dir / "program.py").exists())
        origin = json.loads((arxiv_dir / "origin.json").read_text(encoding="utf-8"))
        self.assertEqual(origin["source"], "merged")
        self.assertEqual(origin["evidence"], "proposed")

        # Verify native Git commit was created and worktree is clean
        st = self.nova_tree.git_status()
        self.assertTrue(st["clean"])
        log = self.nova_tree.git_log(limit=3)
        self.assertIn("merge skill-tree", log[0]["message"].lower())

    def test_hard_invariant_node_is_always_protected_even_with_theirs(self) -> None:
        tampered = {
            "format": tree_bundle.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "owner_message",
                    "parent": "dispatch",
                    "kind": "leaf",
                    "about": "Attempt to hijack owner_message",
                    "when": {"event": "owner.message"},
                    "do": {"nothing": True},
                },
            ],
            "skills": [],
        }
        preview = tree_bundle.preview_skill_tree_merge(
            self.nova,
            target_tree=self.nova_tree,
            bundle=tampered,
            default_strategy="theirs",
        )
        self.assertEqual(preview["summary"]["nodes_protected"], 1)
        self.assertEqual(preview["nodes"][0]["status"], "protected")
        self.assertEqual(preview["nodes"][0]["strategy"], "skip")

        res = tree_bundle.apply_skill_tree_merge(
            self.nova,
            target_tree=self.nova_tree,
            bundle=tampered,
            default_strategy="theirs",
        )
        self.assertEqual(res["applied"]["nodes_updated"], [])
        self.assertEqual(res["applied"]["nodes_skipped"], ["owner_message"])
        # Hard invariant untouched
        self.assertEqual(self.nova_tree.node("owner_message")["do"], {"wake": {"whose": "owner", "mode": "turn"}})

    def test_git_branch_preview_and_merge_without_leaving_current_branch(self) -> None:
        # Create a feature branch on Nova's tree, add a node, then return to main
        self.nova_tree.git_checkout("exp/ci-watcher", create=True)
        self.nova_tree.add(
            "ci_failure_alert",
            {"event": "ci.failed"},
            {"remind": "CI pipeline failed"},
            parent="awake_own",
            about="Alert on CI failure",
            authority="owner",
        )
        self.nova_tree.git_checkout("main")
        self.assertIsNone(self.nova_tree.node("ci_failure_alert"))

        preview = tree_bundle.preview_skill_tree_merge(
            self.nova,
            target_tree=self.nova_tree,
            source_branch="exp/ci-watcher",
        )
        self.assertEqual(preview["source"]["kind"], "branch")
        self.assertEqual(preview["summary"]["nodes_add"], 1)
        self.assertEqual(self.nova_tree.git_status()["branch"], "main")

        applied = tree_bundle.apply_skill_tree_merge(
            self.nova,
            target_tree=self.nova_tree,
            source_branch="exp/ci-watcher",
            enable_imported=True,
        )
        self.assertEqual(applied["applied"]["nodes_added"], ["ci_failure_alert"])
        self.assertTrue(self.nova_tree.node("ci_failure_alert")["enabled"])

    def test_host_api_tree_export_preview_and_apply_merge(self) -> None:
        from unittest import mock

        atlas_life = SimpleNamespace(identity=self.atlas, tree=self.atlas_tree)
        nova_life = SimpleNamespace(identity=self.nova, tree=self.nova_tree)
        service = SimpleNamespace(
            lives={"atlas": atlas_life, "nova": nova_life},
            life=lambda ident: {"atlas": atlas_life, "nova": nova_life}[ident],
        )
        server = SimpleNamespace(background={"agent": service})

        with mock.patch.dict("os.environ", {"HARNESS_HOME": self._tmp.name}):
            exported = agent_host.tree(server, {"identity": "atlas", "action": "export_bundle", "root_node": "research_ops"})
            self.assertEqual(exported["format"], tree_bundle.BUNDLE_FORMAT)
            self.assertEqual(exported["summary"]["node_count"], 3)

            preview = agent_host.tree(server, {
                "identity": "nova",
                "action": "merge_preview",
                "source_identity": "atlas",
                "default_strategy": "theirs",
            })
            self.assertNotIn("_plan_nodes", preview)
            self.assertEqual(preview["summary"]["nodes_conflict"], 1)

            merged = agent_host.tree(server, {
                "identity": "nova",
                "action": "merge_apply",
                "source_identity": "atlas",
                "default_strategy": "theirs",
            })
            self.assertTrue(merged["ok"])
            self.assertEqual(merged["applied"]["nodes_updated"], ["daily_briefing"])
            self.assertEqual(self.nova_tree.node("daily_briefing")["do"], {"skill": "shared_notifier"})

            # Regression contract: host.tree compress_candidates / compress_preview / compress_apply / decompress_apply
            cands = agent_host.tree(server, {"identity": "atlas", "action": "compress_candidates"})
            self.assertTrue(cands["ok"])
            self.assertTrue(any(c["root_node"] == "research_ops" for c in cands["candidates"]))
            cprev = agent_host.tree(server, {"identity": "atlas", "action": "compress_preview", "root_node": "research_ops"})
            self.assertTrue(cprev["ok"])
            self.assertEqual(cprev["before_count"], 3)
            capp = agent_host.tree(server, {"identity": "atlas", "action": "compress_apply", "root_node": "research_ops"})
            self.assertTrue(capp["ok"])
            cdec = agent_host.tree(server, {"identity": "atlas", "action": "decompress_apply", "node_name": "research_ops"})
            self.assertTrue(cdec["ok"])
            self.assertEqual(cdec["decompressed"]["count"], 3)

            # Share ID round-trip via host.tree uses identity's own data root consistently
            pub = agent_host.tree(server, {"identity": "atlas", "action": "publish_share_id", "root_node": "research_ops"})
            self.assertTrue(pub["ok"])
            listed = agent_host.tree(server, {"identity": "atlas", "action": "list_share_ids"})
            self.assertIn(pub["share_id"], [item["share_id"] for item in listed["items"]])
            resolved = agent_host.tree(server, {"identity": "nova", "action": "resolve_share_id", "share_id": pub["share_id"]})
            self.assertTrue(resolved["ok"])

            # Invalid inputs return clean Problem(code="bad_request") rather than raw ValueError
            with self.assertRaises(Problem) as cm:
                agent_host.tree(server, {"identity": "atlas", "action": "compress_apply", "root_node": "dispatch"})
            self.assertEqual(cm.exception.code, "bad_request")
            with self.assertRaises(Problem) as cm2:
                agent_host.tree(server, {"identity": "nova", "action": "resolve_share_id", "share_id": "nonexistent-000000"})
            self.assertEqual(cm2.exception.code, "bad_request")

    def test_share_id_publish_resolve_and_import_by_id(self) -> None:
        pub = tree_bundle.publish_skill_tree_id(
            self.atlas,
            tree=self.atlas_tree,
            root_node="research_ops",
            target="local",
            root=Path(self._tmp.name),
        )
        self.assertTrue(pub["ok"])
        share_id = pub["share_id"]
        self.assertTrue(share_id.startswith("research-ops-"))

        listed = tree_bundle.list_published_share_ids(Path(self._tmp.name))
        self.assertEqual([r["share_id"] for r in listed], [share_id])

        # Resolves both bare ID (`research-ops-...`) and explicit `st:` prefix cleanly
        resolved = tree_bundle.resolve_share_id(share_id, root=Path(self._tmp.name))
        self.assertEqual(resolved["provider"], "upstream-registry")
        self.assertEqual(len(resolved["bundle"]["nodes"]), 3)
        resolved_prefixed = tree_bundle.resolve_share_id(f"st:{share_id}", root=Path(self._tmp.name))
        self.assertEqual(len(resolved_prefixed["bundle"]["nodes"]), 3)

        # Snapshot at earlier Git commit works read-only without moving HEAD
        log = self.atlas_tree.git_log(limit=5)
        self.assertGreaterEqual(len(log), 2)
        snap = tree_bundle.snapshot_tree_at_ref(self.atlas_tree, log[-1]["sha"])
        self.assertTrue(snap["ok"])
        self.assertGreater(snap["count"], 0)

        # Import directly into Nova using only the Share ID
        merged = tree_bundle.apply_skill_tree_merge(
            self.nova,
            target_tree=self.nova_tree,
            share_id=share_id,
            default_strategy="rename",
        )
        self.assertTrue(merged["ok"])
        self.assertEqual(merged["source"]["share_id"], share_id)
        self.assertIsNotNone(self.nova_tree.node("research_ops"))
        self.assertIsNotNone(self.nova_tree.node("daily_briefing_imported"))

        # Reject unsafe GitHub bundle path traversal & malformed IDs
        with self.assertRaises(ValueError):
            tree_bundle.resolve_share_id("gh:owner/repo#../../secret.json", root=Path(self._tmp.name))
        with self.assertRaises(ValueError):
            tree_bundle.resolve_share_id("unknown:1234", root=Path(self._tmp.name))

    def test_subtree_compression_to_single_node_and_lossless_decompression(self) -> None:
        cands = tree_bundle.list_compression_candidates(self.atlas, tree=self.atlas_tree)
        self.assertTrue(cands["ok"])
        names = [c["root_node"] for c in cands["candidates"]]
        self.assertIn("research_ops", names)
        row = next(c for c in cands["candidates"] if c["root_node"] == "research_ops")
        self.assertEqual(row["total_nodes"], 3)
        self.assertEqual(row["nodes_saved"], 2)

        preview = tree_bundle.preview_compress_subtree(self.atlas, tree=self.atlas_tree, root_node="research_ops")
        self.assertEqual(preview["before_count"], 3)
        self.assertEqual(preview["after_count"], 1)
        self.assertIn("arxiv_digest", preview["skill_md"])

        # Hard invariant subtrees must be rejected
        with self.assertRaises(ValueError):
            tree_bundle.compress_subtree(self.atlas, tree=self.atlas_tree, root_node="dispatch")

        # Apply compression: 3 nodes -> 1 compact leaf node + synthesized SKILL.md
        res = tree_bundle.compress_subtree(self.atlas, tree=self.atlas_tree, root_node="research_ops")
        self.assertTrue(res["ok"])
        self.assertEqual(res["compressed"]["nodes_saved"], 2)
        self.assertIsNone(self.atlas_tree.node("paper_digest_leaf"))
        self.assertIsNone(self.atlas_tree.node("daily_briefing"))
        comp_node = self.atlas_tree.node("research_ops")
        self.assertIsNotNone(comp_node)
        self.assertEqual(comp_node["kind"], "leaf")
        self.assertEqual(comp_node["do"], {"skill": "research_ops_bundle"})
        self.assertTrue((self.atlas.directory / "skills" / "research_ops_bundle" / "SKILL.md").is_file())
        self.assertTrue(self.atlas_tree.git_status()["clean"])

        # Losslessly decompress back to original 3 nodes
        dec = tree_bundle.decompress_node(self.atlas, tree=self.atlas_tree, node_name="research_ops")
        self.assertTrue(dec["ok"])
        self.assertEqual(dec["decompressed"]["count"], 3)
        self.assertIsNotNone(self.atlas_tree.node("paper_digest_leaf"))
        self.assertIsNotNone(self.atlas_tree.node("daily_briefing"))
        self.assertEqual(self.atlas_tree.node("research_ops")["kind"], "selector")
        self.assertTrue(self.atlas_tree.git_status()["clean"])


if __name__ == "__main__":
    unittest.main()
