"""End-to-end tests for the Behavior Tree `before_stop` lifecycle hook, `block_stop`
primitive, minimal zero-noise factory `unclosed_contract_guard`, hard circuit breaker,
portable `share.py` mounting, and lossless `migration.py` upgrade/rollback."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "app"),
    str(_ROOT / "packages" / "external-agents"),
    str(_ROOT / "packages" / "workspace"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.sdk import Trace
from harness_agent.memory import state as agent_state
from harness_agent.runtime.life import Life
from harness_agent.tree import migration, share
from harness_agent.tree.reactions import (
    DEFAULT_BEFORE_STOP_MAX_BLOCKS,
    Tree,
    check_answer,
    validate_tree_invariants,
)
from harness_agent.tree.tree_git import BUILTIN_NODE_LABELS, TreeGitRepo, remove_node_file


class _ScriptedChat:
    """Deterministic multi-pass LLM stub driving real native `TaskRun` turns."""

    model = "scripted-before-stop"
    backend = "openai"

    def __init__(self, responses: list[str]):
        self._responses = list(responses)
        self.calls: list[list[dict]] = []

    def complete(self, system, messages, **options):
        self.calls.append(list(messages))
        text = self._responses.pop(0) if self._responses else "done"
        return SimpleNamespace(
            text=text,
            reasoning="",
            reasoning_details=[],
            tool_calls=[],
            response_id=None,
            seconds=0.01,
            usage={"input_tokens": 10, "output_tokens": 10, "cost_usd": 0.0, "finish_reason": "stop"},
        )


class _StubTrace:
    def __init__(self):
        self._subs: list = []

    def subscribe(self, fn):
        self._subs.append(fn)

    def emit(self, event: str, **data):
        row = {"event": event, **data}
        for fn in list(self._subs):
            fn(row)


class _FakeAcpRun:
    """Minimal ACP-shaped external runner emitting `agent_message` + `on_turn_done('reply', text)`
    on a background driver thread, exercising exact ACP backend parity through `Session._execute_turn`."""

    native_agent = True

    def __init__(self, run_dir: Path, handler):
        self._handler = handler
        self.trace = _StubTrace()
        self.status = "IDLE"
        self.messages: list[dict] = []
        self.summary: dict = {}
        self.host_tools: dict = {}
        self.on_turn_done = None
        self.on_live = None
        self.turn_whose = "owner"
        self.authority = "owner"
        self.chat = None
        self._inbox: queue.Queue[str | None] = queue.Queue()
        self._closed = False
        self.received_prompts: list[str] = []

    def send_message(self, prompt: str, **kwargs):
        self.received_prompts.append(prompt)
        self._inbox.put(prompt)

    def close(self):
        self._closed = True
        self._inbox.put(None)

    def run(self):
        self.trace.emit("state", status="IDLE", reason="ready")
        while not self._closed:
            prompt = self._inbox.get()
            if prompt is None:
                break
            self.messages.append({"role": "user", "content": prompt})
            reply_text = self._handler(self, prompt)
            self.messages.append({"role": "assistant", "content": reply_text})
            self.trace.emit("agent_message", text=reply_text)
            if callable(self.on_turn_done):
                self.on_turn_done("reply", reply_text)
        self.status = "FINISHED"


class BeforeStopBehaviorTreeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name).resolve()
        self._old_data = os.environ.get("HARNESS_DATA")
        self._old_home = os.environ.get("HARNESS_HOME")
        os.environ["HARNESS_DATA"] = str(self.root / "data")
        os.environ["HARNESS_HOME"] = str(self.root / "home")
        self.ws = (self.root / "ws").resolve()
        self.ws.mkdir(parents=True, exist_ok=True)
        self._lives: list[Life] = []

    def tearDown(self):
        for lf in self._lives:
            try:
                lf.close()
            except Exception:
                pass
        if self._old_data is None:
            os.environ.pop("HARNESS_DATA", None)
        else:
            os.environ["HARNESS_DATA"] = self._old_data
        if self._old_home is None:
            os.environ.pop("HARNESS_HOME", None)
        else:
            os.environ["HARNESS_HOME"] = self._old_home
        self._tmp.cleanup()

    def _make_life(self, name: str, chat_stub) -> Life:
        ident = agent_state.create(name, settings={"agent.workspace_path": str(self.ws)})
        life = Life(ident, model=lambda *a, **k: chat_stub, orient_on_start=False)
        life.levels["main"] = "owner"
        self._lives.append(life)
        return life

    def _run_owner_turn(self, life: Life, text: str) -> str | None:
        life.levels["main"] = "owner"
        sess = life._session("main")
        sess.whose = "owner"
        sess.authority = "owner"
        return sess.turn(text, from_owner=True)

    def _install_checked_behavior(self, life: Life, skill_name: str, marker_file: Path) -> None:
        check_code = (
            "from pathlib import Path\n"
            f"p = Path({str(marker_file)!r})\n"
            "if p.is_file() and p.read_text(encoding='utf-8').strip() == 'DONE':\n"
            "    print('verified: DONE')\n"
            "else:\n"
            "    raise SystemExit('marker file missing or incomplete')\n"
        )
        res = life.learning.learn_skill(
            "main",
            {
                "name": skill_name,
                "description": "Deliver verified marker file.",
                "body": "# Marker Delivery\nWrite DONE to the marker file, then resume_hole.",
                "achieves": "marker_written",
                "check": {"kind": "program"},
                "check_code": check_code,
            },
        )
        self.assertTrue(res.get("ok") or res.get("learned") or res.get("name"), res)

    def test_01_factory_schema_labels_and_invariants(self):
        """Fresh tree contains `before_stop` + `unclosed_contract_guard`, clean bilingual labels,
        and `block_stop` validation rejects attachment outside `before_stop`."""
        ident = agent_state.create("schema-bot", settings={"agent.workspace_path": str(self.ws)})
        tree = Tree(ident)
        self.assertIsNotNone(tree.node("before_stop"))
        self.assertEqual(tree.node("before_stop")["parent"], "root")
        self.assertEqual(tree.node("before_stop")["kind"], "selector")
        self.assertEqual(tree.node("before_stop")["when"], {"action": "before_stop"})

        guard = tree.node("unclosed_contract_guard")
        self.assertIsNotNone(guard)
        self.assertEqual(guard["parent"], "before_stop")
        self.assertIn("block_stop", guard["do"])

        # Bilingual labels exist and are clean.
        for key in ("before_stop", "unclosed_contract_guard"):
            self.assertIn(key, BUILTIN_NODE_LABELS)
            self.assertTrue(BUILTIN_NODE_LABELS[key]["zh"])
            self.assertTrue(BUILTIN_NODE_LABELS[key]["en"])

        # check_answer accepts bool, str, and dict; rejects invalid shapes.
        self.assertEqual(check_answer({"block_stop": True}), {"block_stop": True})
        self.assertEqual(check_answer({"block_stop": "finish check"}), {"block_stop": {"reason": "finish check"}})
        self.assertEqual(
            check_answer({"block_stop": {"reason": "missing proof", "max_blocks": 3}}),
            {"block_stop": {"reason": "missing proof", "max_blocks": 3}},
        )
        with self.assertRaises(ValueError):
            check_answer({"block_stop": ""})
        with self.assertRaises(ValueError):
            check_answer({"block_stop": {"reason": "x", "max_blocks": 99}})

        # Mounting a block_stop leaf outside `before_stop` is rejected by Invariant Gate.
        with self.assertRaises(ValueError):
            tree.add(
                "bad_block_leaf",
                when={"fact": "chat_others", "is": False},
                do={"block_stop": "nope"},
                parent="dispatch",
                authority="owner",
            )

    def test_02_casual_chat_zero_noise_passthrough_even_with_unrelated_old_hole(self):
        """Ordinary chat with no skill invoked in this turn passes through in 1 model call with
        zero `before_stop` interruption — even if an old unrelated hole exists on disk."""
        chat = _ScriptedChat(["Hi! Everything looks good."])
        life = self._make_life("casual-bot", chat)
        # Plant an old unrelated hole created 1 hour ago.
        life._active_holes["hole-old"] = {
            "hole_id": "hole-old",
            "parent_skill": "old_skill",
            "parent_achieves": "old_goal",
            "chat": "main",
            "goal": "old_goal",
            "status": "open",
            "created_at": life.clock() - 3600.0,
            "attempts": 0,
            "max_attempts": 3,
        }
        ans = self._run_owner_turn(life, "Just brainstorming an idea, no tools needed.")
        self.assertEqual(ans, "Hi! Everything looks good.")
        self.assertEqual(len(chat.calls), 1, "casual chat must incur zero extra LLM calls")
        events = life.chats.read("main", limit=50)
        self.assertFalse(any(e.get("event") == "outcome" and e.get("verb") == "before_stop" for e in events))

    def test_03_unclosed_contract_blocks_draft_and_reentered_turn_resolves_native(self):
        """Native TaskRun: invoking a host-checked skill that leaves an open achieve_hole causes
        `unclosed_contract_guard` to hold back the premature draft reply, feed exact diagnostic
        into the same live turn, and emit only the final reply once the hole is closed."""
        marker = self.ws / "deliverable.txt"
        script = [
            # Step 1: invoke host-checked behavior (opens achieve_hole)
            "<python>\nres = life.run_skill(name='deliver_marker')\nprint(res.get('hole_id'))\n</python>",
            # Step 2: premature close attempt (draft MUST be held back!)
            "Honest caveat: I haven't written the marker file yet.",
            # Step 3: after before_stop feedback, write marker and resume_hole!
            (
                "<python>\n"
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('DONE', encoding='utf-8')\n"
                "holes = life.state().get('active_achieve_holes') or []\n"
                "hid = holes[0]['hole_id']\n"
                "print(life.run_skill(name='deliver_marker', op='resume_hole', args={'hole_id': hid}))\n"
                "</python>"
            ),
            # Step 4: clean final reply after contract is achieved
            "Marker file written and host-verified.",
        ]
        chat = _ScriptedChat(script)
        life = self._make_life("native-contract-bot", chat)
        self._install_checked_behavior(life, "deliver_marker", marker)

        ans = self._run_owner_turn(life, "Please deliver the verified marker.")
        self.assertEqual(ans, "Marker file written and host-verified.")
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "DONE")
        self.assertEqual(life._active_holes, {})

        events = life.chats.read("main", limit=100)
        replies = [e.get("text") for e in events if e.get("event") == "reply"]
        self.assertEqual(replies, ["Marker file written and host-verified."], "premature draft must NEVER leak to chat replies")
        bs_blocks = [e for e in events if e.get("event") == "outcome" and e.get("verb") == "before_stop" and e.get("end") == "refused"]
        self.assertEqual(len(bs_blocks), 1)
        self.assertEqual(bs_blocks[0].get("node"), "unclosed_contract_guard")
        self.assertIn("deliver_marker", str(bs_blocks[0].get("reason") or ""))

    def test_04_acp_backend_parity_blocks_and_recovers_in_same_session(self):
        """External ACP runner parity: same `before_stop` hook intercepts premature ACP draft,
        feeds diagnostic back via `send_message`, and emits only the resolved final reply."""
        marker = self.ws / "acp_deliverable.txt"
        pass_num = {"n": 0}
        holder: dict[str, _FakeAcpRun] = {}

        def acp_handler(run: _FakeAcpRun, prompt: str) -> str:
            pass_num["n"] += 1
            life_tools = run.host_tools["life"]
            if pass_num["n"] == 1:
                life_tools["run_skill"](name="deliver_acp_marker")
                return "Draft stop before writing file."
            # Pass 2: saw diagnostic, fix & close hole!
            self.assertIn("Before-stop check blocked turn close (1/2)", prompt)
            self.assertIn("deliver_acp_marker", prompt)
            marker.write_text("DONE", encoding="utf-8")
            st = life_tools["state"]()
            hid = st["active_achieve_holes"][0]["hole_id"]
            res = life_tools["run_skill"](name="deliver_acp_marker", op="resume_hole", args={"hole_id": hid})
            self.assertEqual(res.get("end"), "done", res)
            return "ACP deliverable written and verified."

        chat = _ScriptedChat([])
        life = self._make_life("acp-contract-bot", chat)
        self._install_checked_behavior(life, "deliver_acp_marker", marker)
        sess = life._session("main")

        def fake_factory(run_dir, **kwargs):
            run = _FakeAcpRun(run_dir, acp_handler)
            holder["run"] = run
            return run, (lambda: None), (lambda: None)

        sess.runner_factory = fake_factory
        ans = self._run_owner_turn(life, "Deliver the ACP marker.")
        self.assertEqual(ans, "ACP deliverable written and verified.")
        self.assertEqual(pass_num["n"], 2)
        replies = [e.get("text") for e in life.chats.read("main", limit=100) if e.get("event") == "reply"]
        self.assertEqual(replies, ["ACP deliverable written and verified."])

    def test_05_hard_circuit_breaker_prevents_infinite_loop(self):
        """If the model never closes the unclosed contract, `before_stop` blocks at most
        `DEFAULT_BEFORE_STOP_MAX_BLOCKS` (2) times and then allows graceful exit."""
        marker = self.ws / "never_written.txt"
        script = [
            "<python>\nlife.run_skill(name='stuck_skill')\n</python>",
            "Attempt 1: still not done.",
            "Attempt 2: still not done.",
            "Attempt 3: giving up cleanly.",
        ]
        chat = _ScriptedChat(script)
        life = self._make_life("breaker-bot", chat)
        self._install_checked_behavior(life, "stuck_skill", marker)

        ans = self._run_owner_turn(life, "Try stuck skill.")
        self.assertEqual(ans, "Attempt 3: giving up cleanly.")
        events = life.chats.read("main", limit=100)
        refused = [e for e in events if e.get("event") == "outcome" and e.get("verb") == "before_stop" and e.get("end") == "refused"]
        breaker = [e for e in events if e.get("event") == "outcome" and e.get("verb") == "before_stop" and e.get("end") == "done"]
        self.assertEqual(len(refused), DEFAULT_BEFORE_STOP_MAX_BLOCKS)
        self.assertEqual(len(breaker), 1)
        self.assertIn("circuit breaker", str(breaker[0].get("reason") or "").lower())
        replies = [e.get("text") for e in events if e.get("event") == "reply"]
        self.assertEqual(replies, ["Attempt 3: giving up cleanly."])

    def test_06_async_pending_receipt_and_scheduled_followup_exemptions(self):
        """Scheduling an explicit follow-up (`intend`) OR receiving a `pending` check receipt
        exempts the turn from `unclosed_contract_guard` without blocking."""
        # Case A: scheduled follow-up via life.intend(op='add')
        marker_a = self.ws / "followup_marker.txt"
        script_a = [
            (
                "<python>\n"
                "life.run_skill(name='async_skill')\n"
                "life.intend(what='Finish async_skill once CI completes', in_minutes=5)\n"
                "</python>"
            ),
            "Queued a 5-minute follow-up to finish verification.",
        ]
        chat_a = _ScriptedChat(script_a)
        life_a = self._make_life("followup-bot", chat_a)
        self._install_checked_behavior(life_a, "async_skill", marker_a)
        ans_a = self._run_owner_turn(life_a, "Start async skill and schedule follow-up.")
        self.assertEqual(ans_a, "Queued a 5-minute follow-up to finish verification.")
        self.assertEqual(len(chat_a.calls), 2, "must not block when follow-up intention was scheduled")

        # Case B: pending async receipt (`check_status == 'pending'`)
        chat_b = _ScriptedChat(["Waiting on CI receipt."])
        life_b = self._make_life("receipt-bot", chat_b)
        life_b._begin_turn_contract_tracking("main")
        life_b._active_holes["hole-p1"] = {
            "hole_id": "hole-p1",
            "parent_skill": "ci_skill",
            "parent_achieves": "ci_green",
            "chat": "main",
            "goal": "ci_green",
            "status": "pending_receipt",
            "pending_check_id": "chk-1",
            "created_at": life_b.clock(),
            "attempts": 1,
            "max_attempts": 3,
        }
        life_b._record_turn_skill_outcome(
            "main", "ci_skill", "run",
            {"end": "done", "status": "pending", "check_status": "pending", "check_id": "chk-1", "hole_id": "hole-p1"},
        )
        self.assertIsNone(life_b._check_before_stop("main", {"last_assistant_message": "Waiting on CI receipt."}))

    def test_07_custom_declarative_skill_and_share_bundle_under_before_stop(self):
        """Custom declarative `block_stop`, deterministic 0-LLM `skill` verifier, and portable
        `share.py` export/import all mount cleanly under `before_stop` and enforce on real turns."""
        # 1. Custom declarative + deterministic skill verifier on source identity
        script = [
            "Draft with forbidden phrase: honest_caveat_placeholder",
            "Complete verified answer without caveats.",
        ]
        chat = _ScriptedChat(script)
        life = self._make_life("custom-stop-src", chat)

        # Learn a deterministic 0-LLM verifier program skill
        prog = (
            "def main(event=None, **args):\n"
            "    msg = str(args.get('last_assistant_message') or '')\n"
            "    if 'honest_caveat_placeholder' in msg:\n"
            "        return {'block_stop': True, 'reason': 'Verifier rejected placeholder caveat in draft.'}\n"
            "    return {'block_stop': False}\n"
        )
        test_code = (
            "r1 = main(last_assistant_message='honest_caveat_placeholder')\n"
            "assert r1['block_stop'] is True\n"
            "r2 = main(last_assistant_message='all done')\n"
            "assert r2['block_stop'] is False\n"
        )
        learned = life.learning.learn_skill(
            "main",
            {
                "name": "draft_verifier",
                "description": "Deterministic verifier rejecting unfinished caveat drafts.",
                "code": prog,
                "test": test_code,
            },
        )
        self.assertTrue(learned.get("ok") or learned.get("learned") or learned.get("name"), learned)

        # Mount a custom composite under `before_stop` containing both a skill leaf and a block_stop leaf
        ev_sub = life.tree_evolve("main", {
            "op": "add",
            "name": "custom_stop_pack",
            "kind": "selector",
            "parent": "before_stop",
            "when": {"always": True},
            "about": "custom closing verification pack",
        })
        self.assertNotIn("error", ev_sub, ev_sub)
        ev_sk = life.tree_evolve("main", {
            "op": "add",
            "name": "verify_draft_skill_guard",
            "kind": "leaf",
            "parent": "custom_stop_pack",
            "when": {"always": True},
            "do": {"skill": "draft_verifier"},
            "about": "run deterministic draft verifier before stop",
        })
        self.assertNotIn("error", ev_sk, ev_sk)
        ev_dec = life.tree_evolve("main", {
            "op": "add",
            "name": "no_todo_stop_guard",
            "kind": "leaf",
            "parent": "custom_stop_pack",
            "when": {"fact": "last_assistant_message", "contains": "TODO_UNFINISHED"},
            "do": {"block_stop": {"reason": "Remove TODO_UNFINISHED before replying.", "max_blocks": 1}},
            "about": "block replies containing TODO_UNFINISHED",
        })
        self.assertNotIn("error", ev_dec, ev_dec)

        # Verify live turn interception via deterministic skill guard
        ans = self._run_owner_turn(life, "Write the final summary.")
        self.assertEqual(ans, "Complete verified answer without caveats.")
        self.assertEqual(len(chat.calls), 2)

        # 2. Export `custom_stop_pack` via `share.export_subtree` and import onto a fresh identity!
        bundle = share.export_subtree(life.identity, root_node="custom_stop_pack")
        dest_chat = _ScriptedChat(["Draft TODO_UNFINISHED", "Clean final answer."])
        dest_life = self._make_life("custom-stop-dest", dest_chat)

        # Mounting a block_stop bundle outside `before_stop` MUST be refused!
        with self.assertRaises(ValueError):
            share.apply_import(dest_life.identity, bundle=bundle, target_parent="dispatch")

        # Mounting under `before_stop` succeeds cleanly!
        imp = share.apply_import(dest_life.identity, bundle=bundle, target_parent="before_stop")
        self.assertTrue(imp.get("ok"), imp)
        dest_life.tree.reload_if_changed()
        self.assertIsNotNone(dest_life.tree.node("no_todo_stop_guard"))

        # Imported guard actively intercepts `TODO_UNFINISHED` on the recipient identity!
        ans2 = self._run_owner_turn(dest_life, "Summarize cleanly.")
        self.assertEqual(ans2, "Clean final answer.")
        self.assertEqual(len(dest_chat.calls), 2)

    def test_08_lossless_migration_doctor_upgrade_and_rollback(self):
        """Legacy identities without `before_stop`/`unclosed_contract_guard` report
        `upgrade_available`, upgrade losslessly while preserving 100% of custom nodes, and
        roll back byte-for-byte."""
        ident = agent_state.create("migrate-stop-bot", settings={"agent.workspace_path": str(self.ws)})
        tree = Tree(ident)
        # Add a custom node to verify 100% custom preservation across upgrade + rollback.
        tree.add(
            "my_custom_context_leaf",
            when={"fact": "chat_others", "is": False},
            do={"inject": {"text": "custom preference stays intact"}},
            parent="context_assembly",
            authority="owner",
        )
        # Simulate pre-before_stop legacy identity by removing both nodes and committing cleanly.
        tree_dir = ident.directory / "tree"
        remove_node_file(tree_dir, "unclosed_contract_guard")
        remove_node_file(tree_dir, "before_stop")
        TreeGitRepo(tree_dir).commit_all("simulate pre-before_stop legacy tree")
        tree._reload_from_disk()
        self.assertIsNone(tree.node("before_stop"))

        doc_before = migration.doctor(ident)
        self.assertEqual(doc_before["status"], "upgrade_available", doc_before)
        self.assertIn("before_stop", doc_before["missing_nodes"])
        self.assertIn("unclosed_contract_guard", doc_before["missing_nodes"])

        dry = migration.upgrade(ident, dry_run=True)
        self.assertTrue(dry["ok"], dry)
        dry_added = dry.get("added_nodes") or []
        self.assertIn("before_stop", dry_added, dry)
        self.assertIn("unclosed_contract_guard", dry_added, dry)

        applied = migration.upgrade(ident, dry_run=False)
        self.assertTrue(applied["ok"], applied)
        backup_id = applied["backup_id"]

        doc_after = migration.doctor(ident)
        self.assertEqual(doc_after["status"], "current", doc_after)
        self.assertTrue(doc_after["ok"], doc_after)

        upgraded_tree = Tree(ident)
        self.assertIsNotNone(upgraded_tree.node("before_stop"))
        self.assertIsNotNone(upgraded_tree.node("unclosed_contract_guard"))
        self.assertIsNotNone(upgraded_tree.node("my_custom_context_leaf"))

        # Rollback restores exact pre-upgrade state (including custom node, without before_stop).
        rb = migration.rollback(ident, backup_id)
        self.assertTrue(rb["ok"], rb)
        rolled_tree = Tree(ident)
        self.assertIsNone(rolled_tree.node("before_stop"))
        self.assertIsNotNone(rolled_tree.node("my_custom_context_leaf"))


if __name__ == "__main__":
    unittest.main()
