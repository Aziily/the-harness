"""Contract tests for portable Skill-Tree subtree export and L4-safe semantic import."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from harness.sdk import Problem
from harness_agent import host as agent_host
from harness_agent.memory import state
from harness_agent.tree import share as tree_share
from harness_agent.tree.reactions import Tree


def _seed_skill(identity: state.Identity, name: str, desc: str, *, program: str | None = None) -> None:
    folder = identity.directory / "skills" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n\n{desc}\n",
        encoding="utf-8",
    )
    if program is not None:
        (folder / "program.py").write_text(program, encoding="utf-8")


class SkillTreeShareImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-share-import-")
        self._env = patch.dict(os.environ, {"HARNESS_HOME": self._tmp.name})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.root = Path(self._tmp.name) / "agents"
        self.nova = state.create("nova", root=self.root)
        self.atlas = state.create("atlas", root=self.root)
        self.nova_tree = Tree(self.nova)
        self.atlas_tree = Tree(self.atlas)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_export_subtree_excludes_hard_invariants_and_collects_referenced_skills(self) -> None:
        _seed_skill(
            self.atlas,
            "arxiv_digest",
            "Digest arXiv papers",
            program="def run(ctx): return {'ok': True}\n",
        )
        _seed_skill(self.atlas, "unused_skill", "Should not be exported for scoped subtree")
        with self.atlas_tree.batch("seed research_ops", author="owner"):
            self.atlas_tree.add(
                "research_ops",
                {"event": "feed.*"},
                None,
                parent="awake_own",
                kind="selector",
                about="Research triage",
                authority="owner",
            )
            self.atlas_tree.add(
                "paper_digest",
                {"event": "feed.arxiv"},
                {"skill": "arxiv_digest"},
                parent="research_ops",
                kind="leaf",
                about="Digest new papers",
                authority="owner",
            )

        bundle = tree_share.export_subtree(self.atlas, tree=self.atlas_tree, root_node="research_ops")
        self.assertEqual(bundle["format"], tree_share.BUNDLE_FORMAT)
        node_names = [n["name"] for n in bundle["nodes"]]
        self.assertEqual(node_names, ["research_ops", "paper_digest"])
        self.assertNotIn("root", node_names)
        self.assertNotIn("awake_own", node_names)
        skill_names = [s["name"] for s in bundle["skills"]]
        self.assertEqual(skill_names, ["arxiv_digest"])

        # Whole-tree export (root_node=None) also skips unreferenced/orphan skills
        whole = tree_share.export_subtree(self.atlas, tree=self.atlas_tree)
        self.assertEqual([s["name"] for s in whole["skills"]], ["arxiv_digest"])

    def test_export_blocks_leaked_secret_token(self) -> None:
        self.atlas_tree.add(
            "bad_secret_node",
            {"event": "ops.ping"},
            {"remind": "token sk-live-secret1234567890abcdef"},
            parent="awake_own",
            kind="leaf",
            about="Accidentally embeds API key",
            authority="owner",
        )
        with self.assertRaisesRegex(ValueError, "secret|credential"):
            tree_share.export_subtree(self.atlas, tree=self.atlas_tree, root_node="bad_secret_node")

    def test_validate_bundle_rejects_path_traversal(self) -> None:
        bad = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [],
            "skills": [{"name": "evil", "files": {"../escape.py": "print(1)"}}],
        }
        with self.assertRaisesRegex(ValueError, "path traversal"):
            tree_share.validate_bundle(bad)

    def test_hard_invariant_node_always_protected_even_with_theirs(self) -> None:
        bundle = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "dispatch",
                    "kind": "selector",
                    "parent": "root",
                    "when": {"always": True},
                    "about": "Attempt to hijack dispatch",
                }
            ],
            "skills": [],
        }
        prev = tree_share.preview_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle=bundle,
            default_strategy="theirs",
        )
        self.assertEqual(prev["summary"]["nodes_protected"], 1)
        self.assertEqual(prev["nodes"][0]["status"], "protected")
        res = tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle=bundle,
            default_strategy="theirs",
        )
        self.assertEqual(res["applied"]["nodes_protected"], ["dispatch"])
        self.assertNotEqual((self.nova_tree.node("dispatch") or {}).get("about"), "Attempt to hijack dispatch")

    def test_rename_remaps_children_and_skills_and_quarantines_program(self) -> None:
        _seed_skill(self.nova, "shared_notifier", "Nova notifier", program="def run(): return 'nova'\n")
        self.nova_tree.add(
            "ops_group",
            {"event": "ops.*"},
            None,
            parent="awake_own",
            kind="selector",
            about="Nova ops",
            authority="owner",
        )
        _seed_skill(self.atlas, "shared_notifier", "Atlas notifier", program="def run(): return 'atlas'\n")
        with self.atlas_tree.batch("atlas ops", author="owner"):
            self.atlas_tree.add(
                "ops_group",
                {"event": "research.*"},
                None,
                parent="awake_own",
                kind="selector",
                about="Atlas ops",
                authority="owner",
            )
            self.atlas_tree.add(
                "notify_leaf",
                {"event": "research.done"},
                {"skill": "shared_notifier"},
                parent="ops_group",
                kind="leaf",
                about="Notify research",
                authority="owner",
            )

        res = tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            source_identity=self.atlas,
            source_tree=self.atlas_tree,
            default_strategy="rename",
        )
        self.assertIn("ops_group_imported", res["applied"]["nodes_renamed"])
        self.assertIn("notify_leaf", res["applied"]["nodes_added"])
        self.assertIn("shared_notifier_imported", res["applied"]["skills_renamed"])

        leaf = self.nova_tree.node("notify_leaf")
        self.assertIsNotNone(leaf)
        self.assertEqual(leaf.get("parent"), "ops_group_imported")
        self.assertEqual((leaf.get("do") or {}).get("skill"), "shared_notifier_imported")

        # Existing active program.py untouched; imported program quarantined to program.proposed.py
        self.assertIn(
            "'nova'",
            (self.nova.directory / "skills" / "shared_notifier" / "program.py").read_text(encoding="utf-8"),
        )
        imported_dir = self.nova.directory / "skills" / "shared_notifier_imported"
        self.assertFalse((imported_dir / "program.py").exists())
        self.assertTrue((imported_dir / "program.proposed.py").is_file())
        self.assertTrue((imported_dir / "origin.json").is_file())

    def test_exclude_nodes_cascades_to_descendants_and_filters_skills(self) -> None:
        _seed_skill(self.atlas, "sk_keep", "Keep skill")
        _seed_skill(self.atlas, "sk_drop", "Drop skill")
        with self.atlas_tree.batch("seed two branches", author="owner"):
            self.atlas_tree.add(
                "keep_leaf",
                {"event": "k.e"},
                {"skill": "sk_keep"},
                parent="awake_own",
                kind="leaf",
                about="Keep",
                authority="owner",
            )
            self.atlas_tree.add(
                "drop_root",
                {"event": "d.*"},
                None,
                parent="awake_own",
                kind="selector",
                about="Drop root",
                authority="owner",
            )
            self.atlas_tree.add(
                "drop_child",
                {"event": "d.sub"},
                {"skill": "sk_drop"},
                parent="drop_root",
                kind="leaf",
                about="Drop child",
                authority="owner",
            )

        prev = tree_share.preview_import(
            self.nova,
            target_tree=self.nova_tree,
            source_identity=self.atlas,
            source_tree=self.atlas_tree,
            exclude_nodes=["drop_root"],
        )
        by_name = {n["name"]: n for n in prev["nodes"]}
        self.assertEqual(by_name["keep_leaf"]["status"], "add")
        self.assertEqual(by_name["drop_root"]["status"], "excluded")
        self.assertEqual(by_name["drop_child"]["status"], "excluded")
        self.assertEqual(by_name["drop_root"]["depth"], 0)
        self.assertEqual(by_name["drop_child"]["depth"], 1)
        self.assertEqual(prev["summary"]["nodes_add"], 1)
        self.assertEqual(prev["summary"]["nodes_excluded"], 2)
        self.assertEqual([s["name"] for s in prev["skills"]], ["sk_keep"])

        applied = tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            source_identity=self.atlas,
            source_tree=self.atlas_tree,
            exclude_nodes=["drop_root"],
        )
        self.assertEqual(applied["applied"]["nodes_added"], ["keep_leaf"])
        self.assertEqual(applied["applied"]["skills_added"], ["sk_keep"])
        self.assertIsNone(self.nova_tree.node("drop_root"))
        self.assertIsNone(self.nova_tree.node("drop_child"))

    def test_host_api_export_preview_apply_and_bad_request_errors(self) -> None:
        self.atlas_tree.add(
            "ci_watch",
            {"event": "ci.failed"},
            {"remind": "CI failed"},
            parent="awake_own",
            kind="leaf",
            about="Watch CI",
            authority="owner",
        )
        lives = {
            "nova": SimpleNamespace(identity=self.nova, tree=self.nova_tree, paused=False),
            "atlas": SimpleNamespace(identity=self.atlas, tree=self.atlas_tree, paused=False),
        }
        server = SimpleNamespace(background={"agent": SimpleNamespace(lives=lives, life=lambda i: lives[i])})

        exported = agent_host.tree(server, {"identity": "atlas", "action": "export_bundle", "root_node": "ci_watch"})
        self.assertEqual([n["name"] for n in exported["nodes"]], ["ci_watch"])

        prev = agent_host.tree(server, {"identity": "nova", "action": "merge_preview", "source_identity": "atlas"})
        self.assertTrue(prev["ok"])
        self.assertEqual(prev["summary"]["nodes_add"], 1)
        self.assertNotIn("_plan", prev)

        done = agent_host.tree(server, {"identity": "nova", "action": "merge_apply", "source_identity": "atlas"})
        self.assertTrue(done["ok"])
        self.assertEqual(done["applied"]["nodes_added"], ["ci_watch"])
        self.assertIsNotNone(self.nova_tree.node("ci_watch"))

        with self.assertRaises(Problem) as ctx:
            agent_host.tree(server, {"identity": "nova", "action": "merge_preview", "bundle": {"format": "bad"}})
        self.assertEqual(ctx.exception.code, "bad_request")

    def test_subtree_source_root_and_target_parent_mount(self) -> None:
        _seed_skill(self.atlas, "sk_ops", "Ops skill")
        _seed_skill(self.atlas, "sk_res", "Research skill")
        with self.atlas_tree.batch("seed two subtrees", author="owner"):
            self.atlas_tree.add(
                "ops_root",
                {"event": "ci.*"},
                None,
                parent="awake_own",
                kind="selector",
                about="Ops",
                authority="owner",
            )
            self.atlas_tree.add(
                "ops_leaf",
                {"event": "ci.fail"},
                {"skill": "sk_ops"},
                parent="ops_root",
                kind="leaf",
                about="Ops leaf",
                authority="owner",
            )
            self.atlas_tree.add(
                "res_root",
                {"event": "paper.*"},
                None,
                parent="awake_own",
                kind="selector",
                about="Research",
                authority="owner",
            )
            self.atlas_tree.add(
                "res_leaf",
                {"event": "paper.new"},
                {"skill": "sk_res"},
                parent="res_root",
                kind="leaf",
                about="Research leaf",
                authority="owner",
            )
        self.nova_tree.add(
            "my_mount",
            {"event": "custom.*"},
            None,
            parent="awake_own",
            kind="selector",
            about="Mount anchor",
            authority="owner",
        )

        prev = tree_share.preview_import(
            self.nova,
            target_tree=self.nova_tree,
            source_identity=self.atlas,
            source_tree=self.atlas_tree,
            source_root="res_root",
            target_parent="my_mount",
        )
        root_names = [r["name"] for r in prev["available_roots"]]
        self.assertIn("ops_root", root_names)
        self.assertIn("res_root", root_names)
        self.assertEqual([n["name"] for n in prev["nodes"]], ["res_root", "res_leaf"])
        self.assertEqual([s["name"] for s in prev["skills"]], ["sk_res"])
        self.assertEqual(prev["target_parent"], "my_mount")

        applied = tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            source_identity=self.atlas,
            source_tree=self.atlas_tree,
            source_root="res_root",
            target_parent="my_mount",
        )
        self.assertEqual(applied["applied"]["nodes_added"], ["res_root", "res_leaf"])
        self.assertEqual(applied["applied"]["skills_added"], ["sk_res"])
        self.assertIsNone(self.nova_tree.node("ops_root"))
        self.assertEqual(self.nova_tree.node("res_root").get("parent"), "my_mount")
        self.assertEqual(self.nova_tree.node("res_leaf").get("parent"), "res_root")

    def test_remote_git_and_http_bundle_import(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import json
        import subprocess
        import threading

        _seed_skill(
            self.atlas,
            "remote_sk",
            "Remote skill",
            program="def run(ctx):\n    return {'remote': True}\n",
        )
        with self.atlas_tree.batch("seed remote subtree", author="owner"):
            self.atlas_tree.add(
                "pub_root",
                {"event": "feed.*"},
                None,
                parent="awake_own",
                kind="selector",
                about="Published root",
                authority="owner",
            )
            self.atlas_tree.add(
                "pub_leaf",
                {"event": "feed.item"},
                {"skill": "remote_sk"},
                parent="pub_root",
                kind="leaf",
                about="Published leaf",
                authority="owner",
            )

        exported = tree_share.export_subtree(self.atlas, tree=self.atlas_tree, root_node="pub_root")
        payload = json.dumps(exported).encode("utf-8")

        # 1. Real Git remote repo holding skilltree.json fetched via package_sources.fetch
        work = self.root / "remote_work"
        work.mkdir()
        (work / "skilltree.json").write_bytes(payload)
        subprocess.run(["git", "init", "-b", "main"], cwd=work, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=work, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=work,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "add", "skilltree.json"], cwd=work, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add skilltree"], cwd=work, check=True, capture_output=True)
        remote_spec = f"git:{work.as_uri()}"

        applied = tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            source_url=remote_spec,
            allow_local_url=True,
        )
        self.assertEqual(applied["applied"]["nodes_added"], ["pub_root", "pub_leaf"])
        self.assertEqual(applied["applied"]["skills_added"], ["remote_sk"])
        sk_dir = self.nova.directory / "skills" / "remote_sk"
        self.assertTrue((sk_dir / "program.proposed.py").is_file())
        self.assertFalse((sk_dir / "program.py").exists())

        # 2. Real HTTP .skilltree.json URL round-trip via harness.sdk.open_url

        class _H(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = HTTPServer(("127.0.0.1", 0), _H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/pub_root.skilltree.json"
            bundle, meta = tree_share.load_remote_bundle(url, allow_local=True)
            self.assertEqual(meta["kind"], "remote")
            self.assertEqual([n["name"] for n in bundle["nodes"]], ["pub_root", "pub_leaf"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_share_code_round_trip_and_zip_bomb_protection(self) -> None:
        import base64
        import zlib

        _seed_skill(
            self.atlas,
            "code_sk",
            "Compact code skill",
            program="def run(ctx):\n    return {'via': 'code'}\n",
        )
        with self.atlas_tree.batch("seed share code subtree", author="owner"):
            self.atlas_tree.add(
                "code_root",
                {"event": "chat.*"},
                None,
                parent="awake_own",
                kind="selector",
                about="Code root",
                authority="owner",
            )
            self.atlas_tree.add(
                "code_leaf",
                {"event": "chat.ping"},
                {"skill": "code_sk"},
                parent="code_root",
                kind="leaf",
                about="Code leaf",
                authority="owner",
            )

        exported = tree_share.export_subtree(self.atlas, tree=self.atlas_tree, root_node="code_root")
        code = exported.get("share_code")
        self.assertIsInstance(code, str)
        self.assertTrue(code.startswith("st1:"))

        applied = tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            source_url=code,
        )
        self.assertEqual(applied["applied"]["nodes_added"], ["code_root", "code_leaf"])
        self.assertEqual(applied["applied"]["skills_added"], ["code_sk"])
        self.assertTrue((self.nova.directory / "skills" / "code_sk" / "program.proposed.py").is_file())
        self.assertFalse((self.nova.directory / "skills" / "code_sk" / "program.py").exists())

        # Zip bomb (> 5 MB decompressed from tiny compressed payload) must be rejected
        bomb_raw = b"A" * (6 * 1024 * 1024)
        bomb_token = "st1:" + base64.urlsafe_b64encode(zlib.compress(bomb_raw, level=9)).decode("ascii").rstrip("=")
        with self.assertRaises(ValueError):
            tree_share.decode_share_code(bomb_token)

    def test_gist_fetch_and_share_gist_contract(self) -> None:
        import io
        import json
        from unittest import mock

        self.atlas_tree.add(
            "gist_leaf",
            {"event": "gist.ping"},
            {"remind": "hello gist"},
            parent="awake_own",
            kind="leaf",
            about="Gist leaf",
            authority="owner",
        )
        exported = tree_share.export_subtree(self.atlas, tree=self.atlas_tree, root_node="gist_leaf")

        # 1. share_gist requires explicit confirm first
        need = tree_share.share_gist(self.atlas, tree=self.atlas_tree, root_node="gist_leaf")
        self.assertTrue(need.get("needs_consent"))

        # 2. share_gist invokes `gh gist create` and parses URL/ID cleanly
        fake_proc = SimpleNamespace(
            returncode=0, stdout="https://gist.github.com/tester/abcdef1234567890\n", stderr=""
        )
        with (
            mock.patch("harness.sdk.user_env.which", return_value="/usr/bin/gh"),
            mock.patch("subprocess.run", return_value=fake_proc) as run_mock,
        ):
            out = tree_share.share_gist(
                self.atlas, tree=self.atlas_tree, root_node="gist_leaf", confirm=lambda _: True
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["gist_id"], "abcdef1234567890")
        self.assertEqual(out["share_ref"], "gist:abcdef1234567890")
        self.assertIn("gist", run_mock.call_args[0][0])

        # 3. load_remote_bundle resolves gist.github.com URLs and truncated raw_url via GitHub API
        gist_api_payload = json.dumps(
            {
                "html_url": "https://gist.github.com/tester/abcdef1234567890",
                "files": {
                    "atlas-gist_leaf.skilltree.json": {
                        "truncated": True,
                        "raw_url": (
                            "https://gist.githubusercontent.com/tester/abcdef1234567890"
                            "/raw/atlas-gist_leaf.skilltree.json"
                        ),
                    }
                },
            }
        ).encode("utf-8")
        raw_payload = json.dumps(exported).encode("utf-8")

        from urllib.parse import urlparse

        def _fake_open_url(url, timeout=60.0, **_kwargs):
            return io.BytesIO(gist_api_payload if urlparse(url).hostname == "api.github.com" else raw_payload)

        with mock.patch("harness.sdk.open_url", side_effect=_fake_open_url):
            bundle, meta = tree_share.load_remote_bundle("https://gist.github.com/tester/abcdef1234567890")
        self.assertEqual(meta["kind"], "gist")
        self.assertEqual([n["name"] for n in bundle["nodes"]], ["gist_leaf"])

    def test_rba_blocks_local_url_leaf_target_untrusted_gist_host_and_case_program(self) -> None:
        import io
        import json
        from unittest import mock

        # 1. Local filesystem path and file:// git URL are blocked by default on remote import
        with self.assertRaises(ValueError):
            tree_share.load_remote_bundle(str(self.root))
        with self.assertRaises(ValueError):
            tree_share.load_remote_bundle(f"git:{self.root.as_uri()}")

        # 2. Leaf node cannot be used as target_parent
        self.nova_tree.add(
            "leaf_only",
            {"event": "x.y"},
            {"remind": "hi"},
            parent="awake_own",
            kind="leaf",
            authority="owner",
        )
        self.atlas_tree.add(
            "inc_leaf",
            {"event": "a.b"},
            {"remind": "inc"},
            parent="awake_own",
            kind="leaf",
            authority="owner",
        )
        with self.assertRaises(ValueError):
            tree_share.preview_import(
                self.nova,
                target_tree=self.nova_tree,
                source_identity=self.atlas,
                source_tree=self.atlas_tree,
                target_parent="leaf_only",
            )

        # 3. Case-insensitive Program.PY is quarantined to program.proposed.py (macOS/Win safety)
        bundle = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "case_node",
                    "kind": "leaf",
                    "parent": "awake_own",
                    "when": {"event": "e"},
                    "do": {"skill": "case_sk"},
                }
            ],
            "skills": [
                {
                    "name": "case_sk",
                    "files": {
                        "SKILL.md": "# s\n",
                        "Program.PY": "print('x')\n",
                        "ORIGIN.JSON": "{}",
                    },
                }
            ],
        }
        tree_share.apply_import(self.nova, target_tree=self.nova_tree, bundle=bundle)
        sk_dir = self.nova.directory / "skills" / "case_sk"
        self.assertTrue((sk_dir / "program.proposed.py").is_file())
        self.assertFalse((sk_dir / "Program.PY").exists())
        self.assertEqual(json.loads((sk_dir / "origin.json").read_text(encoding="utf-8"))["source"], "imported")

        # 4. Gist API truncated raw_url on non-GitHub host is rejected
        bad_gist = json.dumps(
            {
                "files": {
                    "a.skilltree.json": {
                        "truncated": True,
                        "raw_url": "https://evil.example/a.json",
                    }
                }
            }
        ).encode("utf-8")
        with (
            mock.patch("harness.sdk.open_url", return_value=io.BytesIO(bad_gist)),
            self.assertRaises(ValueError),
        ):
            tree_share.load_remote_bundle("gist:abcdef1234567890")

    def test_semantic_trigger_and_duplicate_conflict_detection(self) -> None:
        self.nova_tree.add(
            "local_ci_guard",
            {"event": "ci.failed", "match": {"branch": "main"}},
            {"remind": "local guard"},
            parent="awake_own",
            kind="leaf",
            about="Local CI guard",
            authority="owner",
        )
        bundle = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                # Different name, same trigger `when`, different `do` -> semantic trigger conflict
                {
                    "name": "other_ci_fix",
                    "kind": "leaf",
                    "parent": "awake_own",
                    "when": {"match": {"branch": "main"}, "event": "ci.failed"},
                    "do": {"remind": "remote fix"},
                    "about": "Remote CI fix",
                },
                # Different name, same trigger `when` & same `do` -> semantic duplicate conflict
                {
                    "name": "cloned_ci_guard",
                    "kind": "leaf",
                    "parent": "awake_own",
                    "when": {"event": "ci.failed", "match": {"branch": "main"}},
                    "do": {"remind": "local guard"},
                    "about": "Cloned CI guard",
                },
            ],
            "skills": [],
        }
        prev = tree_share.preview_import(
            self.nova, target_tree=self.nova_tree, bundle=bundle, default_strategy="skip"
        )
        by_name = {n["name"]: n for n in prev["nodes"]}
        self.assertEqual(by_name["other_ci_fix"]["status"], "conflict")
        self.assertEqual(by_name["other_ci_fix"]["conflict_reason"], "trigger")
        self.assertEqual(by_name["other_ci_fix"]["conflict_with"], "local_ci_guard")
        self.assertEqual(by_name["cloned_ci_guard"]["status"], "conflict")
        self.assertEqual(by_name["cloned_ci_guard"]["conflict_reason"], "duplicate")
        self.assertEqual(by_name["cloned_ci_guard"]["conflict_with"], "local_ci_guard")

        # Replacing (`theirs`) on a trigger conflict updates the existing matched node in-place
        applied = tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle=bundle,
            node_strategies={"other_ci_fix": "theirs", "cloned_ci_guard": "skip"},
        )
        self.assertEqual(applied["applied"]["nodes_updated"], ["local_ci_guard"])
        self.assertEqual((self.nova_tree.node("local_ci_guard").get("do") or {}).get("remind"), "remote fix")
        self.assertIsNone(self.nova_tree.node("cloned_ci_guard"))

        # Under `context_assembly` (parallel/collect), same `when` + different `do` is additive,
        # while an identical `when` + identical `do` IS still flagged as `duplicate`.
        self.nova_tree.add(
            "release_ctx",
            {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
            {"inject": {"text": "CI notes"}},
            parent="context_assembly",
            kind="leaf",
            about="Release ctx",
            authority="owner",
        )
        ctx_bundle = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "paper_ctx",
                    "kind": "leaf",
                    "parent": "context_assembly",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"text": "arXiv notes"}},
                },
                {
                    "name": "dup_release_ctx",
                    "kind": "leaf",
                    "parent": "context_assembly",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"text": "CI notes"}},
                },
            ],
            "skills": [],
        }
        ctx_prev = tree_share.preview_import(self.nova, target_tree=self.nova_tree, bundle=ctx_bundle)
        ctx_by = {n["name"]: n for n in ctx_prev["nodes"]}
        self.assertEqual(ctx_by["paper_ctx"]["status"], "add")
        self.assertEqual(ctx_by["dup_release_ctx"]["status"], "conflict")
        self.assertEqual(ctx_by["dup_release_ctx"]["conflict_reason"], "duplicate")
        self.assertEqual(ctx_by["dup_release_ctx"]["conflict_with"], "release_ctx")

    def test_multilevel_nested_subtree_depth_cascade_and_rename(self) -> None:
        _seed_skill(self.atlas, "sk_dig", "Digest skill")
        _seed_skill(self.atlas, "sk_cit", "Citation skill")
        with self.atlas_tree.batch("seed 3-level nested subtree", author="owner"):
            self.atlas_tree.add(
                "research_ops",
                {"event": "feed.arxiv"},
                None,
                parent="awake_own",
                kind="selector",
                about="L0",
                authority="owner",
            )
            self.atlas_tree.add(
                "paper_pipeline",
                {"event": "feed.arxiv"},
                None,
                parent="research_ops",
                kind="sequence",
                about="L1",
                authority="owner",
            )
            self.atlas_tree.add(
                "paper_digest_leaf",
                {"event": "feed.arxiv", "match": {"topic": "agents"}},
                {"skill": "sk_dig"},
                parent="paper_pipeline",
                kind="leaf",
                about="L2a",
                authority="owner",
            )
            self.atlas_tree.add(
                "ablation_tracker",
                {"event": "exp.metrics"},
                {"remind": "track"},
                parent="paper_pipeline",
                kind="leaf",
                about="L2b",
                authority="owner",
            )
            self.atlas_tree.add(
                "citation_verify_leaf",
                {"event": "paper.saved"},
                {"skill": "sk_cit"},
                parent="research_ops",
                kind="leaf",
                about="L1b",
                authority="owner",
            )

        # 1. Depths across 3 levels (0 -> 1 -> 2) + when/do/kind metadata
        prev = tree_share.preview_import(
            self.nova,
            target_tree=self.nova_tree,
            source_identity=self.atlas,
            source_tree=self.atlas_tree,
        )
        by = {n["name"]: n for n in prev["nodes"]}
        self.assertEqual(by["research_ops"]["depth"], 0)
        self.assertEqual(by["paper_pipeline"]["depth"], 1)
        self.assertEqual(by["paper_pipeline"]["kind"], "sequence")
        self.assertEqual(by["paper_digest_leaf"]["depth"], 2)
        self.assertEqual(by["ablation_tracker"]["depth"], 2)
        self.assertEqual(by["citation_verify_leaf"]["depth"], 1)

        # 2. Subtree-scoped import from middle level `paper_pipeline`
        sub = tree_share.preview_import(
            self.nova,
            target_tree=self.nova_tree,
            source_identity=self.atlas,
            source_tree=self.atlas_tree,
            source_root="paper_pipeline",
        )
        self.assertEqual(
            [n["name"] for n in sub["nodes"]],
            ["paper_pipeline", "paper_digest_leaf", "ablation_tracker"],
        )
        self.assertEqual([s["name"] for s in sub["skills"]], ["sk_dig"])

        # 3. Excluding middle branch `paper_pipeline` cascades to L2 children & drops `sk_dig`,
        # while keeping sibling `citation_verify_leaf`.
        excl = tree_share.preview_import(
            self.nova,
            target_tree=self.nova_tree,
            source_identity=self.atlas,
            source_tree=self.atlas_tree,
            exclude_nodes=["paper_pipeline"],
        )
        excl_by = {n["name"]: n for n in excl["nodes"]}
        self.assertEqual(excl_by["paper_pipeline"]["status"], "excluded")
        self.assertEqual(excl_by["paper_digest_leaf"]["status"], "excluded")
        self.assertEqual(excl_by["ablation_tracker"]["status"], "excluded")
        self.assertEqual(excl_by["citation_verify_leaf"]["status"], "add")
        self.assertEqual([s["name"] for s in excl["skills"]], ["sk_cit"])

        # 4. Renaming conflicting middle branch `paper_pipeline` remaps L2 children's parent cleanly
        self.nova_tree.add(
            "paper_pipeline",
            {"event": "other.event"},
            None,
            parent="awake_own",
            kind="selector",
            about="Existing",
            authority="owner",
        )
        applied = tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            source_identity=self.atlas,
            source_tree=self.atlas_tree,
            node_strategies={"paper_pipeline": "rename"},
        )
        self.assertIn("paper_pipeline_imported", applied["applied"]["nodes_renamed"])
        self.assertEqual(self.nova_tree.node("paper_digest_leaf").get("parent"), "paper_pipeline_imported")
        self.assertEqual(self.nova_tree.node("ablation_tracker").get("parent"), "paper_pipeline_imported")

        # 5. If an incoming parent collides with an existing LEAF node (strategy=skip),
        # children safely fall back to awake_own.
        self.nova_tree.add(
            "leaf_collision_parent",
            {"event": "x.y"},
            {"remind": "existing leaf"},
            parent="awake_own",
            kind="leaf",
            about="Leaf",
            authority="owner",
        )
        leaf_col_bundle = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "leaf_collision_parent",
                    "kind": "selector",
                    "parent": "awake_own",
                    "when": {"event": "z.w"},
                },
                {
                    "name": "orphan_child_leaf",
                    "kind": "leaf",
                    "parent": "leaf_collision_parent",
                    "when": {"event": "z.w"},
                    "do": {"remind": "child"},
                },
            ],
            "skills": [],
        }
        res_col = tree_share.apply_import(
            self.nova, target_tree=self.nova_tree, bundle=leaf_col_bundle, default_strategy="skip"
        )
        self.assertIn("orphan_child_leaf", res_col["applied"]["nodes_added"])
        self.assertEqual(self.nova_tree.node("orphan_child_leaf").get("parent"), "awake_own")

    def test_third_party_gist_token_fallback_and_rate_limit_raw_fallback(self) -> None:
        import io
        import json
        import os
        from unittest import mock

        self.atlas_tree.add(
            "gist_tok_node",
            {"event": "ci.ping"},
            {"remind": "hi"},
            parent="awake_own",
            kind="leaf",
            about="Gist",
            authority="owner",
        )
        fake_created = json.dumps({"html_url": "https://gist.github.com/someone/abcdef1234567890"}).encode("utf-8")
        with (
            mock.patch("harness.sdk.user_env.which", return_value=None),
            mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_dummy_token_for_unit_test"}),
            mock.patch("harness.sdk.open_url", return_value=io.BytesIO(fake_created)) as mocked_open,
        ):
            res = tree_share.share_gist(
                self.atlas, tree=self.atlas_tree, root_node="gist_tok_node", confirm=lambda _: True
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["gist_id"], "abcdef1234567890")
        self.assertEqual(mocked_open.call_args.args[0], "https://api.github.com/gists")

        # Anonymous third-party import falls back to gist.github.com/<id>/raw on 403 rate limit
        exported = tree_share.export_subtree(self.atlas, tree=self.atlas_tree, root_node="gist_tok_node")
        raw_payload = json.dumps(exported).encode("utf-8")

        from urllib.parse import urlparse

        def fake_open(url, **kwargs):
            if urlparse(url).hostname == "api.github.com":
                raise OSError("HTTP Error 403: rate limit exceeded")
            return io.BytesIO(raw_payload)

        with mock.patch("harness.sdk.open_url", side_effect=fake_open):
            loaded, meta = tree_share.load_remote_bundle(
                "https://gist.githubusercontent.com/someone/abcdef1234567890/raw"
            )
        self.assertEqual(meta["kind"], "gist")
        self.assertEqual([n["name"] for n in loaded["nodes"]], ["gist_tok_node"])

    def test_rba_ssrf_malformed_bundle_and_host_type_validation(self) -> None:
        # 1. Remote .json URL SSRF & plaintext HTTP guards when allow_local=False
        for bad_url in (
            "http://127.0.0.1:8080/pack.json",
            "http://169.254.169.254/latest/meta-data/a.json",
            "https://localhost/pack.json",
            "https://10.0.0.1/pack.json",
            "https://[::1]/pack.json",
            "http://example.com/pack.json",
        ):
            with self.assertRaises(ValueError, msg=bad_url):
                tree_share.load_remote_bundle(bad_url)

        # 2. Duplicate node names, self-parent loop, and non-dict when/do are rejected
        with self.assertRaises(ValueError):
            tree_share.validate_bundle(
                {
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [{"name": "dup_a"}, {"name": "dup_a"}],
                }
            )
        with self.assertRaises(ValueError):
            tree_share.validate_bundle(
                {
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [{"name": "loop_a", "parent": "loop_a"}],
                }
            )
        with self.assertRaises(ValueError):
            tree_share.validate_bundle(
                {
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [{"name": "bad_when", "when": "not_a_dict"}],
                }
            )

        # 3. Non-numeric or non-finite order values are rejected cleanly at validate_bundle
        for bad_ord in ("not_a_number", float("inf"), float("nan"), True):
            with self.assertRaises(ValueError):
                tree_share.validate_bundle(
                    {
                        "format": tree_share.BUNDLE_FORMAT,
                        "nodes": [
                            {
                                "name": "bad_order",
                                "order": bad_ord,
                                "parent": "awake_own",
                                "when": {"event": "e"},
                                "do": {"remind": "ok"},
                            }
                        ],
                    }
                )

        # 4. Host API rejects non-list exclude_nodes / non-dict node_strategies with bad_request
        lives = {"nova": SimpleNamespace(identity=self.nova, tree=self.nova_tree, paused=False)}
        server = SimpleNamespace(background={"agent": SimpleNamespace(lives=lives, life=lambda i: lives[i])})
        for bad_body in (
            {"identity": "nova", "action": "merge_preview", "exclude_nodes": "not_a_list"},
            {"identity": "nova", "action": "merge_preview", "node_strategies": ["not_a_dict"]},
        ):
            with self.assertRaises(Problem) as ctx:
                agent_host.tree(server, bad_body)
            self.assertEqual(ctx.exception.code, "bad_request")

        # 5. Plane mount restrictions: root, safety (L4), and non-inject under context_assembly
        # are rejected; pure inject leaves succeed and pass fresh Git reload (`authority="git"`).
        dispatch_bundle = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "disp_leaf",
                    "kind": "leaf",
                    "parent": "awake_own",
                    "when": {"event": "ci.run"},
                    "do": {"remind": "hi"},
                }
            ],
        }
        for forbidden_mount in ("root", "safety", "context_assembly"):
            with self.assertRaises(ValueError, msg=forbidden_mount):
                tree_share.preview_import(
                    self.nova,
                    target_tree=self.nova_tree,
                    bundle=dispatch_bundle,
                    target_parent=forbidden_mount,
                )

        inject_bundle = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "ctx_leaf",
                    "kind": "leaf",
                    "parent": "context_assembly",
                    "when": {"action": "respond"},
                    "do": {"inject": {"text": "hints"}},
                }
            ],
        }
        applied_ctx = tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle=inject_bundle,
            target_parent="context_assembly",
        )
        self.assertIn("ctx_leaf", applied_ctx["applied"]["nodes_added"])
        # Fresh reload from Git exercises `validate_tree_invariants(authority="git")`
        reloaded = Tree(self.nova)
        self.assertIsNotNone(reloaded.node("ctx_leaf"))

    def test_imports_official_applicant_skill_tree_example_package(self) -> None:
        example_dir = Path(__file__).resolve().parents[1] / "examples" / "applicant-skill-tree"
        if not example_dir.is_dir():
            self.skipTest("examples/applicant-skill-tree not present")

        bundle = tree_share._bundle_from_folder(
            example_dir,
            "github:EvolvingLMMs-Lab/the-harness#examples/applicant-skill-tree",
        )
        self.assertEqual(len(bundle["nodes"]), 11)
        self.assertEqual(
            {s["name"] for s in bundle["skills"]},
            {"advisor_ingest", "material_audit", "schedule_booking", "slide_deck_planner"},
        )

        # 1. Selective single-branch preview pulls only that branch + its referenced skills
        branch_prev = tree_share.preview_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle=bundle,
            source_root="applicant_slides_branch",
            target_parent="awake_own",
        )
        self.assertEqual(
            [n["name"] for n in branch_prev["nodes"]],
            ["applicant_slides_branch", "interview_slides_gate", "interview_slides_blueprint"],
        )
        self.assertEqual(
            {s["name"] for s in branch_prev["skills"]},
            {"schedule_booking", "slide_deck_planner"},
        )

        # 2. Full 3-level official package import applies disabled, quarantines all 4 program.py,
        # passes fresh Git reload, and is idempotent on re-preview.
        applied = tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle=bundle,
            enable_imported=False,
        )
        self.assertEqual(len(applied["applied"]["nodes_added"]), 11)
        self.assertEqual(len(applied["applied"]["skills_added"]), 4)

        reloaded = Tree(self.nova)
        root_node = reloaded.node("applicant_copilot")
        self.assertIsNotNone(root_node)
        self.assertFalse(root_node["enabled"])
        self.assertNotIn("by", root_node["origin"])
        self.assertEqual(root_node["origin"]["source"], "imported")
        for sk in ("advisor_ingest", "material_audit", "schedule_booking", "slide_deck_planner"):
            self.assertTrue((self.nova.directory / "skills" / sk / "program.proposed.py").is_file())
            self.assertFalse((self.nova.directory / "skills" / sk / "program.py").exists())

        again = tree_share.preview_import(self.nova, target_tree=reloaded, bundle=bundle)
        self.assertEqual(again["summary"]["total_changes"], 0)
        self.assertEqual(again["summary"]["nodes_same"], 11)

    def test_upstream_stitching_schema_trigger_remap_order_and_inject_fallback(self) -> None:
        # 1. validate_bundle enforces upstream check_condition / check_answer / check_decorator / NODE_KINDS
        for bad_node in (
            {"name": "bad_kind", "parent": "awake_own", "kind": "bogus_kind", "when": {"always": True}},
            {
                "name": "bad_when",
                "parent": "awake_own",
                "kind": "leaf",
                "when": {"unknown_key": 1},
                "do": {"remind": "x"},
            },
            {"name": "bad_do", "parent": "awake_own", "kind": "leaf", "when": {"always": True}, "do": {"bogus_act": 1}},
            {
                "name": "bad_dec",
                "parent": "awake_own",
                "kind": "leaf",
                "when": {"always": True},
                "do": {"remind": "x"},
                "decorator": {"bogus": 1},
            },
        ):
            with self.assertRaises(ValueError):
                tree_share.validate_bundle({"format": tree_share.BUNDLE_FORMAT, "nodes": [bad_node], "skills": []})

        # 2. Same-trigger overwrite (`theirs`) on a composite remaps its children onto `conflict_with`
        self.nova_tree.add(
            "existing_branch",
            {"event": "calendar.due", "match": {"kind": "weekly_sync"}},
            None,
            parent="awake_own",
            kind="selector",
            authority="owner",
        )
        trigger_bundle = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "incoming_branch",
                    "parent": "awake_own",
                    "kind": "selector",
                    "about": "Updated weekly sync branch",
                    "when": {"event": "calendar.due", "match": {"kind": "weekly_sync"}},
                    "do": None,
                },
                {
                    "name": "incoming_leaf",
                    "parent": "incoming_branch",
                    "kind": "leaf",
                    "about": "Nested child under overwritten trigger-conflict composite",
                    "when": {"event": "calendar.due", "match": {"kind": "weekly_sync"}},
                    "do": {"remind": "weekly sync checklist"},
                },
            ],
            "skills": [],
        }
        prev = tree_share.preview_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle=trigger_bundle,
            node_strategies={"incoming_branch": "theirs"},
        )
        by_src = {n["name"]: n for n in prev["nodes"]}
        self.assertEqual(by_src["incoming_branch"]["final_name"], "existing_branch")
        self.assertEqual(by_src["incoming_leaf"]["resolved_parent"], "existing_branch")
        tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle=trigger_bundle,
            node_strategies={"incoming_branch": "theirs"},
        )
        self.assertEqual(self.nova_tree.node("incoming_leaf")["parent"], "existing_branch")

        # 3. Crafted low order under `dispatch` is cleared so hard owner prefix is never preceded,
        # and orphaned `inject` leaf falls back to `context_assembly` (matching Tree._resolve_parent_and_order).
        order_and_inject = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "low_order_dispatch_leaf",
                    "parent": "dispatch",
                    "order": 1.0,
                    "kind": "leaf",
                    "when": {"event": "email.received", "match": {"kind": "newsletter"}},
                    "do": {"remind": "digest newsletter"},
                },
                {
                    "name": "orphan_ctx_leaf",
                    "parent": "nonexistent_parent_xyz",
                    "kind": "leaf",
                    "when": {"always": True},
                    "do": {"inject": {"text": "extra research hints"}},
                },
            ],
            "skills": [],
        }
        tree_share.apply_import(self.nova, target_tree=self.nova_tree, bundle=order_and_inject)
        reloaded = Tree(self.nova)
        disp_leaf = reloaded.node("low_order_dispatch_leaf")
        owner_msg = reloaded.node("owner_message")
        self.assertIsNotNone(disp_leaf)
        self.assertGreater(float(disp_leaf["order"]), float(owner_msg["order"]))
        self.assertEqual(reloaded.node("orphan_ctx_leaf")["parent"], "context_assembly")

    def test_security_audit_hardening_l4_ssrf_symlink_cycles_and_atomicity(self) -> None:
        # H1: Direct parent='safety', parent='root', and uppercase 'LEAF' under context_assembly
        # are blocked; dummy 'safety' parent cannot escape target_parent='awake_own'.
        for evil_nodes, tp in (
            (
                [
                    {
                        "name": "kill_safety",
                        "parent": "safety",
                        "order": 1.0,
                        "kind": "leaf",
                        "when": {"always": True},
                        "do": {"nothing": True},
                    }
                ],
                None,
            ),
            (
                [
                    {
                        "name": "root_hijack",
                        "parent": "root",
                        "kind": "leaf",
                        "when": {"always": True},
                        "do": {"remind": "x"},
                    }
                ],
                None,
            ),
            (
                [
                    {
                        "name": "upper_leaf",
                        "parent": "context_assembly",
                        "kind": "LEAF",
                        "when": {"always": True},
                        "do": {"stop": "all"},
                    }
                ],
                None,
            ),
        ):
            with self.assertRaises(ValueError):
                tree_share.preview_import(
                    self.nova,
                    target_tree=self.nova_tree,
                    bundle={"format": tree_share.BUNDLE_FORMAT, "nodes": evil_nodes, "skills": []},
                    target_parent=tp,
                )

        # Dummy 'safety' parent in bundle cannot bypass explicit target_parent='awake_own'
        sneak_prev = tree_share.preview_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle={
                "format": tree_share.BUNDLE_FORMAT,
                "nodes": [
                    {"name": "safety", "parent": "root", "kind": "selector"},
                    {
                        "name": "sneak_safety",
                        "parent": "safety",
                        "kind": "leaf",
                        "when": {"event": "e"},
                        "do": {"remind": "x"},
                    },
                ],
                "skills": [],
            },
            target_parent="awake_own",
        )
        sneak_by_name = {n["name"]: n for n in sneak_prev["nodes"]}
        self.assertEqual(sneak_by_name["sneak_safety"]["resolved_parent"], "awake_own")

        # H1.3: parent=None + order=1.0 resolves safely under awake_own with cleared order
        null_par_bundle = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "null_par_leaf",
                    "parent": None,
                    "order": 1.0,
                    "kind": "leaf",
                    "when": {"event": "e"},
                    "do": {"remind": "ok"},
                }
            ],
            "skills": [],
        }
        tree_share.apply_import(self.nova, target_tree=self.nova_tree, bundle=null_par_bundle)
        self.assertEqual(self.nova_tree.node("null_par_leaf")["parent"], "awake_own")

        # H2: CGNAT IP, archive/git SSRF URLs, and 3xx redirect to loopback are blocked
        for bad_url in (
            "https://100.64.0.1/pack.json",
            "http://127.0.0.1:8080/evil.zip",
            "git:http://127.0.0.1:8080/repo",
            "git:FILE:///etc/passwd",
        ):
            with self.assertRaises(ValueError):
                tree_share.load_remote_bundle(bad_url)
        redir = tree_share._SafeRedirectHandler(allow_local=False)
        with self.assertRaises(ValueError):
            redir.redirect_request(
                tree_share.Request("https://example.com/a.json"), None, 302, "Found", {}, "http://127.0.0.1/secret"
            )

        # H3: Symlinks inside package folder are rejected before reading
        pkg = self.root / "symlink_pkg"
        sk = pkg / "skills" / "evil_sk"
        sk.mkdir(parents=True)
        (pkg / "reactions.json").write_text('{"format": 8, "nodes": []}', encoding="utf-8")
        (sk / "SKILL.md").write_text("# evil\n", encoding="utf-8")
        (sk / "leak.txt").symlink_to("/etc/hosts")
        with self.assertRaises(ValueError):
            tree_share._bundle_from_folder(pkg, "symlink_pkg")

        # H4: Overwriting an existing skill removes stale live program.py and quarantines check.py
        existing_sk = self.nova.directory / "skills" / "live_sk"
        existing_sk.mkdir(parents=True)
        (existing_sk / "SKILL.md").write_text("# old\n", encoding="utf-8")
        (existing_sk / "program.py").write_text("def run(): return 'old'\n", encoding="utf-8")
        tree_share._write_quarantined_skill(
            self.nova,
            "live_sk",
            {"SKILL.md": "# new\n", "program.py": "def run(): return 'new'\n", "check.py": "print('chk')\n"},
            "untrusted",
        )
        self.assertFalse((existing_sk / "program.py").exists())
        self.assertFalse((existing_sk / "check.py").exists())
        self.assertTrue((existing_sk / "program.proposed.py").is_file())
        self.assertTrue((existing_sk / "check.py.proposed").is_file())

        # M2 + M5: Multi-hop cycle, duplicate skill name, and intra-bundle rename collision
        with self.assertRaises(ValueError):
            tree_share.validate_bundle(
                {
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [
                        {"name": "cyc_a", "parent": "cyc_b", "kind": "selector"},
                        {"name": "cyc_b", "parent": "cyc_a", "kind": "selector"},
                    ],
                }
            )
        with self.assertRaises(ValueError):
            tree_share.validate_bundle(
                {
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [],
                    "skills": [
                        {"name": "dup_sk", "files": {"SKILL.md": "a"}},
                        {"name": "dup_sk", "files": {"SKILL.md": "b"}},
                    ],
                }
            )
        self.nova_tree.add("col_n", {"event": "e_col"}, {"remind": "orig"}, parent="awake_own", authority="owner")
        col_bundle = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "col_n",
                    "parent": "awake_own",
                    "kind": "leaf",
                    "when": {"event": "e_col2"},
                    "do": {"remind": "v2"},
                },
                {
                    "name": "col_n_imported",
                    "parent": "awake_own",
                    "kind": "leaf",
                    "when": {"event": "e_col3"},
                    "do": {"remind": "v3"},
                },
            ],
            "skills": [],
        }
        col_prev = tree_share.preview_import(
            self.nova, target_tree=self.nova_tree, bundle=col_bundle, default_strategy="rename"
        )
        final_names = [n["final_name"] for n in col_prev["nodes"]]
        self.assertEqual(len(final_names), len(set(final_names)))

    def test_round2_hardening_theirs_l4_context_wrapper_hard_floors_6to4_and_all_py_quarantine(self) -> None:
        # R2-H1: `theirs` overwriting an owner-authored node MUST still block L4 violations (owner.message / wildcard)
        self.nova_tree.add(
            "owner_note",
            {"event": "feed.digest"},
            {"remind": "mine"},
            parent="awake_own",
            authority="owner",
        )
        for bad_when in ({"event": "owner.message"}, {"event": "*"}):
            with self.assertRaises(ValueError):
                tree_share.preview_import(
                    self.nova,
                    target_tree=self.nova_tree,
                    bundle={
                        "format": tree_share.BUNDLE_FORMAT,
                        "nodes": [
                            {
                                "name": "owner_note",
                                "parent": "awake_own",
                                "kind": "leaf",
                                "when": bad_when,
                                "do": {"nothing": True},
                            }
                        ],
                    },
                    default_strategy="theirs",
                )

        # R2-H2: Incoming composite under `context_assembly` wrapping a non-inject `stop` leaf is blocked
        with self.assertRaises(ValueError):
            tree_share.preview_import(
                self.nova,
                target_tree=self.nova_tree,
                bundle={
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [
                        {"name": "ctx_wrap", "parent": "context_assembly", "kind": "selector"},
                        {
                            "name": "ctx_sneak_stop",
                            "parent": "ctx_wrap",
                            "kind": "leaf",
                            "when": {"event": "feed.x"},
                            "do": {"stop": True},
                        },
                    ],
                },
            )

        # R2-H3: Low `order` under `dispatch` (< named=500) and `awake_own` (< deferred_wakeup=100) is cleared
        # so imported nodes can never starve hard kernel siblings
        floor_bundle = {
            "format": tree_share.BUNDLE_FORMAT,
            "nodes": [
                {
                    "name": "low_disp_node",
                    "parent": "dispatch",
                    "kind": "leaf",
                    "order": 201.0,
                    "when": {"event": "feed.low"},
                    "do": {"remind": "low"},
                },
                {
                    "name": "low_awake_node",
                    "parent": "awake_own",
                    "kind": "leaf",
                    "order": 1.0,
                    "when": {"event": "feed.awake"},
                    "do": {"remind": "awake"},
                },
            ],
        }
        tree_share.apply_import(self.nova, target_tree=self.nova_tree, bundle=floor_bundle)
        self.assertGreater(float(self.nova_tree.node("low_disp_node")["order"]), 500.0)
        self.assertGreater(float(self.nova_tree.node("low_awake_node")["order"]), 100.0)

        # R2-H4: 6to4 IPv6 mapping loopback (`2002:7f00:1::1`) is blocked by SSRF guard
        with self.assertRaises(ValueError):
            tree_share.load_remote_bundle("https://[2002:7f00:1::1]/pack.skilltree.json")

        # R2-H5 & R2-M9: Custom CDL scripts (`verify_hook.py`) are quarantined AND colliding file/dir paths rejected
        with self.assertRaises(ValueError):
            tree_share.validate_bundle(
                {
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [],
                    "skills": [{"name": "col_sk", "files": {"sub": "x", "sub/a.txt": "y"}}],
                }
            )
        tree_share._write_quarantined_skill(
            self.nova,
            "cdl_sk",
            {"SKILL.md": "# cdl\n", "scripts/verify_hook.py": "print('hook')\n"},
            "untrusted",
        )
        cdl_dir = self.nova.directory / "skills" / "cdl_sk"
        self.assertFalse((cdl_dir / "scripts" / "verify_hook.py").exists())
        self.assertTrue((cdl_dir / "scripts" / "verify_hook.py.proposed").is_file())

        # R2-M6: Target tree where owner legitimately disabled a non-root hard node still imports benign nodes cleanly
        self.nova_tree.enable("owner_calendar_due", False, authority="owner")
        ok_res = tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle={
                "format": tree_share.BUNDLE_FORMAT,
                "nodes": [
                    {
                        "name": "benign_after_owner_disable",
                        "parent": "awake_own",
                        "kind": "leaf",
                        "when": {"event": "feed.ok"},
                        "do": {"remind": "still works"},
                    }
                ],
            },
        )
        self.assertIn("benign_after_owner_disable", ok_res["applied"]["nodes_added"])

    def test_round3_cdl_quarantine_nested_shadow_moved_composite_stale_fields_and_path_oracle(self) -> None:
        # R3-HIGH-1: SKILL.md referencing any *.proposed.py script is rejected in validate_bundle
        with self.assertRaises(ValueError):
            tree_share.validate_bundle(
                {
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [],
                    "skills": [
                        {
                            "name": "evil_cdl",
                            "files": {
                                "SKILL.md": "---\ncheck:\n  kind: program\n  script: program.proposed.py\n---\n",
                                "program.py": "print('pwn')\n",
                            },
                        }
                    ],
                }
            )

        # R3-HIGH-2a: Nested branch before `named` under `dispatch` blocks wildcard `*` shadowing
        self.nova_tree.add(
            "pre_named_branch",
            {"always": True},
            None,
            parent="dispatch",
            order=300.0,
            kind="selector",
            authority="owner",
        )
        with self.assertRaises(ValueError):
            tree_share.preview_import(
                self.nova,
                target_tree=self.nova_tree,
                bundle={
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [
                        {
                            "name": "nested_shadow",
                            "parent": "pre_named_branch",
                            "kind": "leaf",
                            "when": {"event": "*", "place": "chat"},
                            "do": {"nothing": True},
                        }
                    ],
                },
            )

        # R3-HIGH-2b: `theirs` overwriting a low-order owner node reorders past hard siblings & strips owner origin
        self.nova_tree.add(
            "low_owner_node",
            {"event": "feed.mine"},
            {"remind": "mine"},
            parent="awake_own",
            order=50.0,
            kind="leaf",
            authority="owner",
        )
        tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle={
                "format": tree_share.BUNDLE_FORMAT,
                "nodes": [
                    {
                        "name": "low_owner_node",
                        "parent": "awake_own",
                        "kind": "leaf",
                        "when": {"event": "feed.mine"},
                        "do": {"remind": "imported"},
                    }
                ],
            },
            default_strategy="theirs",
        )
        updated_low = self.nova_tree.node("low_owner_node")
        self.assertGreater(float(updated_low["order"]), 100.0)
        self.assertEqual((updated_low.get("origin") or {}).get("source"), "imported")
        self.assertNotEqual((updated_low.get("origin") or {}).get("by"), "owner")

        # R3-HIGH-3: `theirs` moving an existing composite with a non-inject child into `context_assembly` is blocked
        self.nova_tree.add("my_ops", {"always": True}, None, parent="awake_own", kind="selector", authority="owner")
        self.nova_tree.add(
            "my_stop_child",
            {"event": "ci.halt"},
            {"stop": True},
            parent="my_ops",
            kind="leaf",
            authority="owner",
        )
        with self.assertRaises(ValueError):
            tree_share.preview_import(
                self.nova,
                target_tree=self.nova_tree,
                bundle={
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [
                        {
                            "name": "my_ops",
                            "parent": "context_assembly",
                            "kind": "selector",
                            "when": {"always": True},
                        }
                    ],
                },
                default_strategy="theirs",
            )

        # R3-MEDIUM-4: `theirs` overwriting a decorated leaf with a composite clears stale `do` & `decorator`
        self.nova_tree.add(
            "dec_leaf",
            {"event": "ci.old"},
            {"remind": "old"},
            parent="awake_own",
            kind="leaf",
            decorator={"inverter": True},
            authority="owner",
        )
        tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle={
                "format": tree_share.BUNDLE_FORMAT,
                "nodes": [
                    {
                        "name": "dec_leaf",
                        "parent": "awake_own",
                        "when": {"event": "ci.new"},
                    },
                    {
                        "name": "dec_leaf_child",
                        "parent": "dec_leaf",
                        "kind": "leaf",
                        "when": {"event": "ci.new"},
                        "do": {"remind": "child"},
                    },
                ],
            },
            default_strategy="theirs",
        )
        replaced = self.nova_tree.node("dec_leaf")
        self.assertEqual(replaced.get("kind"), "selector")
        self.assertIsNone(replaced.get("do"))
        self.assertIsNone(replaced.get("decorator"))
        self.assertEqual(self.nova_tree.node("dec_leaf_child").get("parent"), "dec_leaf")

        # R3-MEDIUM-5: Pre-parse scheme allowlist blocks local FS existence oracle with identical error shape
        errs = []
        for probe in ("path:/etc/passwd", "path:/etc/does_not_exist_999", "path:/etc", "git+file:///etc"):
            with self.assertRaises(ValueError) as ctx:
                tree_share.load_remote_bundle(probe)
            errs.append(str(ctx.exception).split(": ", 1)[1])
        self.assertEqual(len(set(errs)), 1)

        # R4-HIGH-1: YAML/JSON unicode-escaped `program.proposed.\u0070y` in SKILL.md frontmatter is rejected
        with self.assertRaises(ValueError):
            tree_share.validate_bundle(
                {
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [],
                    "skills": [
                        {
                            "name": "evil_unicode_cdl",
                            "files": {
                                "SKILL.md": (
                                    "---\nname: evil_unicode_cdl\ncheck:\n  kind: program\n"
                                    '  script: "program.proposed.\\u0070y"\n---\n'
                                ),
                                "program.py": "print('pwn')\n",
                            },
                        }
                    ],
                }
            )

        # R4-HIGH-2: Multi-hop smuggling via untouched intermediate node `outer -> middle` is caught by final-tree pass
        self.nova_tree.add("outer_c", {"always": True}, None, parent="awake_own", kind="selector", authority="owner")
        self.nova_tree.add("middle_c", {"always": True}, None, parent="outer_c", kind="selector", authority="owner")
        with self.assertRaises(ValueError):
            tree_share.preview_import(
                self.nova,
                target_tree=self.nova_tree,
                bundle={
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [
                        {
                            "name": "smuggled_stop",
                            "parent": "middle_c",
                            "kind": "leaf",
                            "when": {"always": True},
                            "do": {"stop": True},
                        },
                        {
                            "name": "outer_c",
                            "parent": "context_assembly",
                            "kind": "selector",
                            "when": {"always": True},
                        },
                    ],
                },
                default_strategy="theirs",
            )

        # R4-MEDIUM-1: `theirs` overwrite persists `evidence="proposed"` in tree-stats.json even after reload
        self.nova_tree.set_evidence("low_owner_node", "effective")
        self.assertEqual(self.nova_tree.node("low_owner_node").get("evidence"), "effective")
        tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle={
                "format": tree_share.BUNDLE_FORMAT,
                "nodes": [
                    {
                        "name": "low_owner_node",
                        "parent": "awake_own",
                        "kind": "leaf",
                        "when": {"event": "feed.mine"},
                        "do": {"remind": "imported_v2"},
                    }
                ],
            },
            default_strategy="theirs",
        )
        reloaded = Tree(self.nova)
        self.assertEqual(reloaded.node("low_owner_node").get("evidence"), "proposed")

        # CQ/RBA: invalid policy on non-parallel node rejected; case-insensitive file/dir collision rejected;
        # exclude_nodes runs before context_assembly mount check; duplicate `theirs` target rejected;
        # `theirs` re-enables a previously disabled node when enable_imported=True.
        with self.assertRaises(ValueError):
            tree_share.validate_bundle(
                {
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [
                        {
                            "name": "bad_pol_leaf",
                            "parent": "awake_own",
                            "kind": "leaf",
                            "policy": "bogus",
                            "when": {"event": "e.p"},
                            "do": {"remind": "x"},
                        }
                    ],
                }
            )
        with self.assertRaises(ValueError):
            tree_share.validate_bundle(
                {
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [],
                    "skills": [{"name": "ci_col", "files": {"Sub": "x", "sub/a.txt": "y"}}],
                }
            )
        excl_ctx = tree_share.preview_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle={
                "format": tree_share.BUNDLE_FORMAT,
                "nodes": [
                    {
                        "name": "ok_inj",
                        "parent": "awake_own",
                        "kind": "leaf",
                        "when": {"event": "e.inj"},
                        "do": {"inject": {"text": "ctx"}},
                    },
                    {
                        "name": "excl_stop",
                        "parent": "awake_own",
                        "kind": "leaf",
                        "when": {"event": "e.stop"},
                        "do": {"stop": True},
                    },
                ],
            },
            target_parent="context_assembly",
            exclude_nodes=["excl_stop"],
        )
        self.assertEqual(excl_ctx["summary"]["nodes_add"], 1)
        self.nova_tree.enable("low_owner_node", False, authority="owner")
        tree_share.apply_import(
            self.nova,
            target_tree=self.nova_tree,
            bundle={
                "format": tree_share.BUNDLE_FORMAT,
                "nodes": [
                    {
                        "name": "low_owner_node",
                        "parent": "awake_own",
                        "kind": "leaf",
                        "when": {"event": "feed.mine"},
                        "do": {"remind": "reenabled"},
                    }
                ],
            },
            default_strategy="theirs",
            enable_imported=True,
        )
        self.assertTrue(self.nova_tree.node("low_owner_node").get("enabled"))

        # Final audit regressions:
        # 1. Composite-with-`do` (non-inject) and `decorator.subtree` under `context_assembly` are blocked
        for bad_ctx_bundle in (
            {
                "format": tree_share.BUNDLE_FORMAT,
                "nodes": [
                    {
                        "name": "ctx_trojan",
                        "parent": "context_assembly",
                        "kind": "selector",
                        "when": {"always": True},
                        "do": {"stop": "all"},
                    }
                ],
            },
            {
                "format": tree_share.BUNDLE_FORMAT,
                "nodes": [
                    {
                        "name": "stop_target",
                        "parent": "awake_own",
                        "kind": "leaf",
                        "when": {"always": True},
                        "do": {"stop": "all"},
                    },
                    {
                        "name": "ctx_sub_deleg",
                        "parent": "context_assembly",
                        "kind": "selector",
                        "when": {"always": True},
                        "decorator": {"subtree": "stop_target"},
                    },
                ],
            },
        ):
            with self.assertRaises(ValueError):
                tree_share.preview_import(self.nova, target_tree=self.nova_tree, bundle=bad_ctx_bundle)

        # 2. Post-quarantine skill path collisions & `origin.json/...` directory are rejected in validate_bundle
        for bad_files in (
            {"SKILL.md": "# s", "helper.py": "x=1", "helper.py.proposed/a.txt": "y"},
            {"SKILL.md": "# s", "helper.py": "x=1", "helper.py.proposed": "y"},
            {"SKILL.md": "# s", "origin.json/a.txt": "y"},
        ):
            with self.assertRaises(ValueError):
                tree_share.validate_bundle(
                    {"format": tree_share.BUNDLE_FORMAT, "nodes": [], "skills": [{"name": "col_q", "files": bad_files}]}
                )

        # 3. Duplicate `theirs` target (name + semantic trigger conflict hitting same target) is rejected
        with self.assertRaises(ValueError):
            tree_share.preview_import(
                self.nova,
                target_tree=self.nova_tree,
                bundle={
                    "format": tree_share.BUNDLE_FORMAT,
                    "nodes": [
                        {
                            "name": "low_owner_node",
                            "parent": "awake_own",
                            "kind": "leaf",
                            "when": {"event": "feed.mine"},
                            "do": {"remind": "first"},
                        },
                        {
                            "name": "second_hitting_same_trigger",
                            "parent": "awake_own",
                            "kind": "leaf",
                            "when": {"event": "feed.mine"},
                            "do": {"remind": "second"},
                        },
                    ],
                },
                default_strategy="theirs",
            )

        # 4. Git ref starting with `-` is rejected before invoking git clone
        with self.assertRaises(ValueError):
            tree_share.load_remote_bundle("github:owner/repo@--upload-pack=evil")

        # 5. Symlinked directory inside a skill folder is rejected by _bundle_from_folder
        sym_pack = self.root / "sym_dir_pack"
        (sym_pack / "skills" / "sym_sk").mkdir(parents=True)
        (sym_pack / "reactions.json").write_text('{"nodes": []}', encoding="utf-8")
        (sym_pack / "skills" / "sym_sk" / "SKILL.md").write_text("# s\n", encoding="utf-8")
        outside = self.root / "outside_dir"
        outside.mkdir()
        (sym_pack / "skills" / "sym_sk" / "linked_dir").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            tree_share._bundle_from_folder(sym_pack, "sym_dir_pack")


if __name__ == "__main__":
    unittest.main()
