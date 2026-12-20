"""End-to-end regression and contract tests for Commons & shared-space ergonomics,
unified tool/permission boundaries, exact reaction targeting, muted-place gating,
cross-window self-continuity, pre-send freshness guard, trusted local Commons memory,
sidebar bystander quietness, and quiet_review reliability on new windows."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "tests"),
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "app"),
    str(_ROOT / "packages" / "external-agents"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.runtime.decision.model import USAGE, ChatReply
from harness_agent.places.chats import Chats
from harness_agent.places.commons import CommonsSpace
from harness_agent.runtime.life import Life
from harness_agent.runtime.session import OTHER_AUTHORITY_LIFE_TOOLS, Session
from harness_agent.memory.state import Identity
from harness_external_agents.conversation import (
    AcpConversationRun,
    OTHER_AUTHORITY_HOST_TOOLS,
)


def _wait_for(predicate, timeout: float = 5.0, interval: float = 0.03):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    return predicate()


class _StubChat:
    model = "stub-offline"

    def __init__(self, replies=()):
        self._replies = list(replies)
        self.calls: list[tuple[str, list]] = []

    def complete(self, system, messages, **_kw):
        self.calls.append((system, messages))
        text = self._replies.pop(0) if self._replies else "<done>ok</done>"
        return ChatReply(text=text, usage=dict(USAGE))


class CommonsErgonomicsAndSafetyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {"HARNESS_DATA": str(self.root / "data"), "HARNESS_HOME": str(self.root / "home")},
        )
        self._env.start()
        self._closables: list = []

    def tearDown(self):
        for obj in reversed(self._closables):
            try:
                obj.close()
            except Exception:
                pass
        self._closables.clear()
        self._env.stop()
        self._tmp.cleanup()

    def _track(self, obj):
        self._closables.append(obj)
        return obj

    def test_01_shared_room_tool_surface_alignment_and_acp_local_tool_block(self):
        # 1. set_presence IS included in OTHER_AUTHORITY tool sets for local trusted Commons rooms,
        #    while external shared rooms and non-Commons `authority == "other"` chats strip & refuse it.
        self.assertIn("set_presence", OTHER_AUTHORITY_LIFE_TOOLS)
        self.assertIn("life__set_presence", OTHER_AUTHORITY_HOST_TOOLS)

        # 2. Bound Commons room hides redundant `act` (when `commons` exists) and hides `browser`
        #    even when `authority == 'owner'`, while keeping `set_presence` mounted.
        ident = Identity("neon-tools")
        commons = self._track(CommonsSpace(self.root / "commons-1"))
        commons.start()
        life = self._track(Life(ident, model=lambda *a, **k: _StubChat(), orient_on_start=False))
        life.attach_commons(commons)
        life.chats.ensure(
            "place-commons-room-lounge", kind="place", title="Commons · #Lounge",
            place="commons", thing="room:lounge",
        )
        sess = life._session("place-commons-room-lounge")
        sess.authority = "owner"
        sess._task_run = SimpleNamespace(native_agent=False, browser_acquirer=lambda: None)
        host_tools = sess._host_tools()
        self.assertNotIn("browser", host_tools)
        self.assertNotIn("act", host_tools["life"])
        self.assertNotIn("open_preview", host_tools["life"])
        self.assertIn("send", host_tools["life"])
        self.assertIn("react", host_tools["life"])
        self.assertIn("set_presence", host_tools["life"])
        self.assertIn("commons", host_tools["life"])
        self.assertNotIn("history", host_tools["life"])

        # 3. Legacy `life.act(chat, 'commons.send', ...)` delegates cleanly through `commons_action`
        #    and matches `commons(op='send')` even under `authority == 'other'`.
        life.levels["place-commons-room-lounge"] = "other"
        act_res = life.act("place-commons-room-lounge", "commons.send", None, {"room": "lounge", "text": "hello via act"})
        self.assertEqual(act_res.get("end"), "done")
        self.assertTrue(act_res["result"].get("ok"))
        self.assertEqual(commons.read_room("lounge")["messages"][-1]["text"], "hello via act")

        # 4. ACP ExternalAgentConversation with `shared_room=True` rejects local vendor tools
        #    (e.g. Bash) even when `authority == 'owner'`, while allowing host bridge tools.
        cfg = SimpleNamespace(
            main={"agent": "claude-code", "model": "claude-opus-4-6"},
            runtime={"shared_room": True},
        )
        conv = AcpConversationRun(cfg, self.root / "acp-shared", ["fake-acp"], cwd=self.root / "acp-shared" / "ws", authority="owner")
        self.assertTrue(conv.shared_room)
        replied: list[tuple] = []
        conv._reply_permission = lambda ident_id, opt_id: replied.append((ident_id, opt_id))
        conv._tool_server = SimpleNamespace(_tools={"life__send": (), "life__history": ()})
        options = [
            {"optionId": "allow-1", "kind": "allow_once"},
            {"optionId": "reject-1", "kind": "reject_once"},
        ]
        # Local Bash tool must be rejected in shared_room even under owner authority.
        conv._resolve_permission("req-bash", {"options": options, "toolCall": {"toolCallId": "tc-1", "kind": "execute", "title": "Bash ls -la"}})
        self.assertEqual(replied[-1], ("req-bash", "reject-1"))
        # Allowed room host bridge tool (`life__send`) is allowed under owner authority,
        # while private host tool (`life__history`) MUST be rejected in shared rooms regardless of authority.
        conv._resolve_permission("req-host-send", {"options": options, "toolCall": {"toolCallId": "tc-2", "kind": "tool", "title": "mcp__harness-host__life__send"}})
        self.assertEqual(replied[-1], ("req-host-send", "allow-1"))
        conv._resolve_permission("req-host-history", {"options": options, "toolCall": {"toolCallId": "tc-3", "kind": "tool", "title": "mcp__harness-host__life__history"}})
        self.assertEqual(replied[-1], ("req-host-history", "reject-1"))

    def test_02_exact_react_targeting_by_target_seq_and_error_on_missing(self):
        ident = Identity("neon-react")
        commons = self._track(CommonsSpace(self.root / "commons-2"))
        commons.start()
        life = self._track(Life(ident, model=lambda *a, **k: _StubChat(), orient_on_start=False))
        life.attach_commons(commons)
        life.chats.ensure(
            "place-commons-room-lounge", kind="place", title="Commons · #Lounge",
            place="commons", thing="room:lounge",
        )
        m1 = commons.post_message("lounge", "First message", sender_id="opus", sender_name="Opus")
        commons.post_message("lounge", "Second message", sender_id="opus", sender_name="Opus")
        commons.post_message("lounge", "Third message", sender_id="opus", sender_name="Opus")

        # React specifically to seq 1 -> must attach to m1, never silently fall back to m3.
        res = life.react_message("place-commons-room-lounge", {"reaction": "👍", "target_seq": m1["seq"]})
        self.assertTrue(res.get("ok"))
        self.assertEqual(res["message_id"], m1["id"])
        self.assertEqual(res["target_seq"], m1["seq"])
        msgs = commons.read_room("lounge")["messages"]
        self.assertEqual(len(msgs[0]["reactions"]), 1)
        self.assertEqual(len(msgs[2]["reactions"]), 0)

        # Missing target_seq must return an error, never silently attach to latest message.
        bad = life.react_message("place-commons-room-lounge", {"reaction": "👍", "target_seq": 9999})
        self.assertIn("error", bad)
        self.assertEqual(len(commons.read_room("lounge")["messages"][2]["reactions"]), 0)

    def test_03_muted_commons_policy_off_never_wakes_even_on_direct_mention(self):
        commons = self._track(CommonsSpace(self.root / "commons-3"))
        commons.start()
        stub = _StubChat(["<done>should never run</done>"])
        ident = Identity("neon-muted")
        life = self._track(Life(ident, model=lambda *a, **k: stub, orient_on_start=False))
        life.blank_llm_fn = lambda *_a, **_k: ""
        life.attach_commons(commons)
        life.start()
        _wait_for(lambda: life.places["commons"].online)
        life.set_commons_policy("off")

        commons.post_message("lounge", "@neon-muted hello while muted!", sender_id="opus", sender_name="Opus")
        time.sleep(0.35)
        self.assertEqual(len(stub.calls), 0)
        self.assertEqual(life.waiting.get("place-commons-room-lounge") or [], [])
        # Passively recorded in chat log without waking.
        rows = life.chats.read("place-commons-room-lounge", limit=10)
        self.assertTrue(any(r.get("kind") == "commons.message" for r in rows))

    def test_04_private_commons_send_hands_off_to_room_seat_in_single_voice(self):
        commons = self._track(CommonsSpace(self.root / "commons-4"))
        commons.start()
        stub = _StubChat(["<done>noted</done>"])
        ident = Identity("neon-sync")
        life = self._track(Life(ident, model=lambda *a, **k: stub, orient_on_start=False))
        life.blank_llm_fn = lambda *_a, **_k: ""
        life.attach_commons(commons)
        life.start()
        _wait_for(lambda: life.places["commons"].online)

        # Calling commons(op="send") from `main` routes as a Private->Room handoff to the room seat
        # (never directly posting to Commons from `main`).
        sent = life.commons_action("main", {"op": "send", "room": "lounge", "text": "Experiment batch_4 finished from 1:1"})
        self.assertTrue(sent.get("ok"), sent)
        self.assertTrue(sent.get("routed_to_room_seat"), sent)
        self.assertEqual(sent.get("status"), "queued_for_room_seat")
        self.assertEqual(len(commons.read_room("lounge")["messages"]), 0)

        # Room seat wakes with the formatted handoff block in its single continuous voice.
        self.assertTrue(_wait_for(lambda: len(stub.calls) >= 1, timeout=4.0))
        joined = str(stub.calls[0][1])
        self.assertIn("[Entering #lounge from personal workspace]", joined)
        self.assertIn("Experiment batch_4 finished from 1:1", joined)

    def test_05_pre_send_freshness_guard_catches_stale_replies_and_allows_retry(self):
        commons = self._track(CommonsSpace(self.root / "commons-5"))
        commons.start()
        ident = Identity("neon-fresh")
        life = self._track(Life(ident, model=lambda *a, **k: _StubChat(), orient_on_start=False))
        life.attach_commons(commons)
        life.chats.ensure(
            "place-commons-room-lounge", kind="place", title="Commons · #Lounge",
            place="commons", thing="room:lounge",
        )
        m1 = commons.post_message("lounge", "List the bugs", sender_id="owner", sender_name="Owner", from_owner=True)
        sess = life._session("place-commons-room-lounge")
        sess._turn_commons_seq = m1["seq"]

        # While Neon is drafting, Opus posts first.
        m2 = commons.post_message("lounge", "Here is the full list, please don't duplicate.", sender_id="opus", sender_name="Opus")

        # First send detects staleness and returns the newly arrived message instead of posting blindly.
        res1 = life.send_message("place-commons-room-lounge", {"text": "My duplicate full list"})
        self.assertFalse(res1.get("ok"))
        self.assertTrue(res1.get("stale"))
        self.assertEqual([m["seq"] for m in res1["new_messages"]], [m2["seq"]])
        self.assertEqual(len(commons.read_room("lounge")["messages"]), 2)

        # Second send (after seeing Opus's reply) succeeds cleanly.
        res2 = life.send_message("place-commons-room-lounge", {"text": "Only adding 1 missing point."})
        self.assertTrue(res2.get("ok"))
        self.assertEqual(commons.read_room("lounge")["messages"][-1]["text"], "Only adding 1 missing point.")

    def test_06_local_trusted_commons_vs_external_group_memory_boundaries(self):
        ident = Identity("neon-mem")
        chats = self._track(Chats(ident))
        ident.remember(
            "owner_secret_key", "CONFIDENTIAL-999",
            source="main", expected=ident.memory()["revision"], scope="global", visibility="private",
        )

        # Local trusted Commons room session
        commons_sess = self._track(Session(
            ident, _StubChat(), session="place-commons-room-lounge", chats=chats,
            place={"id": "commons", "title": "Commons · #Lounge", "verbs": {}, "others": True},
            bound_place="commons",
        ))
        commons_sess.authority = "other"
        commons_sess._open()
        tools = commons_sess._life_tools()

        # 1. Shared global / scoped memory can graduate out of local trusted Commons.
        tools["remember"]("owner_invoice_rule", "Use YYYY/Category naming", scope="global")
        self.assertIn("owner_invoice_rule", ident.memory(private=True)["entries"])
        self.assertEqual(ident.memory(private=True)["entries"]["owner_invoice_rule"]["visibility"], "shared")

        # 2. Writing visibility='private' from any shared room is explicitly rejected (no silent invisibility).
        with self.assertRaisesRegex(ValueError, "visibility='private'"):
            tools["remember"]("bad_priv", "secret", scope="chat", visibility="private")

        # 3. Overwriting or removing an existing visibility='private' entry from Commons is blocked (L4).
        with self.assertRaisesRegex(ValueError, "private/sealed memory"):
            tools["remember"]("owner_secret_key", "tampered", scope="global")
        with self.assertRaisesRegex(ValueError, "private/sealed memory"):
            tools["forget"]("owner_secret_key", scope="global")

        # 4. External untrusted group chat stays strictly locked to scope='chat'.
        ext_sess = self._track(Session(
            ident, _StubChat(), session="place-slack-grp", chats=chats,
            place={"id": "slack", "title": "Slack · #random", "verbs": {}, "others": True},
            bound_place="slack",
        ))
        ext_sess.authority = "other"
        ext_sess._open()
        ext_tools = ext_sess._life_tools()
        with self.assertRaisesRegex(ValueError, "only be remembered for this chat"):
            ext_tools["remember"]("injected_rule", "evil", scope="global")

    def test_07_commons_sidebar_quiet_skips_bystander_wake_and_etiquette_injects(self):
        commons = self._track(CommonsSpace(self.root / "commons-7"))
        commons.start()
        stub = _StubChat(["<done>caught up</done>"])
        ident = Identity("neon-side")
        life = self._track(Life(ident, model=lambda *a, **k: stub, orient_on_start=False))
        life.blank_llm_fn = lambda *_a, **_k: ""
        life.attach_commons(commons)
        life.start()
        _wait_for(lambda: life.places["commons"].online)

        # Verify etiquette branch injects inside Commons rooms.
        life.chats.ensure(
            "place-commons-room-lounge", kind="place", title="Commons · #Lounge",
            place="commons", thing="room:lounge",
        )
        ctx = life.assemble_context("place-commons-room-lounge", {"name": "wake", "verb": "wake"})
        self.assertIn("commons_etiquette", ctx["nodes"])

        # Establish initial seen seq so missed sidebar catchup activates.
        sess = life._session("place-commons-room-lounge")
        m0 = commons.post_message("lounge", "Kickoff", sender_id="opus", sender_name="Opus")
        sess._last_seen_commons_seq = m0["seq"]
        _wait_for(lambda: len(stub.calls) >= 1, timeout=3.0)
        before_calls = len(stub.calls)

        # Peer-to-peer sidebar explicitly @mentioning someone else -> must NOT wake Neon!
        commons.post_message("lounge", "@deepseek let's check batch_3 together", sender_id="opus", sender_name="Opus")
        time.sleep(0.35)
        self.assertEqual(len(stub.calls), before_calls)

        # Now Opus @mentions Neon -> Neon wakes ONCE and catches up the missed sidebar message as passive context.
        commons.post_message("lounge", "@neon-side what do you think?", sender_id="opus", sender_name="Opus")
        self.assertTrue(_wait_for(lambda: len(stub.calls) > before_calls, timeout=4.0))
        prompt_dump = "\n".join(str(m.get("content") or "") for m in stub.calls[-1][1])
        self.assertIn("check batch_3 together", prompt_dump)
        self.assertIn("what do you think?", prompt_dump)

    def test_08_quiet_review_runs_on_new_windows_and_skips_shared_room_spam(self):
        ident = Identity("neon-rev")
        review_model = _StubChat(['{"propose": "nothing"}'])
        life = self._track(Life(ident, model=lambda *a, **k: _StubChat(["Got it!"]), orient_on_start=False))
        life.review_model = lambda: review_model
        life.start()

        # 1. Shared room turn must NOT enqueue quiet_review or bump unconsolidated_turns.
        life.chats.ensure(
            "place-commons-room-lounge", kind="place", title="Commons · #Lounge",
            place="commons", thing="room:lounge",
        )
        life.say("place-commons-room-lounge", "casual room chatter")
        time.sleep(0.25)
        self.assertNotIn("place-commons-room-lounge", life.learning.reviews)

        # 2. A fresh `new` window completing a turn queues AND triggers quiet_review promptly,
        #    and `run_dream_async` does not wipe pending reviews for other windows.
        life.paused = True
        life.chats.ensure("chat-new-1", kind="new", title="Invoice Lesson")
        life.learning.turn_ended("chat-new-1")
        # Simulate dreaming firing while `chat-new-1` is pending review -> must NOT drop `chat-new-1`.
        with mock.patch.object(life.learning, "dream", return_value=None):
            life.learning.run_dream_async()
            _wait_for(lambda: not life.learning._dreaming)
        self.assertIn("chat-new-1", life.learning.reviews)
        life.paused = False

        # Completing an owner turn in a new window immediately triggers a tick -> quiet_review runs.
        reviewed: list[str] = []
        orig_run_rev = life.learning.run_review_async

        def _spy_rev(c):
            reviewed.append(c)
            orig_run_rev(c)

        with mock.patch.object(life.learning, "run_review_async", side_effect=_spy_rev):
            life.say("chat-new-1", "Remember to put company invoices in Reimburse/")
            self.assertTrue(_wait_for(lambda: "chat-new-1" in reviewed, timeout=4.0))

    def test_09_local_commons_room_presence_update_clear_sanitization_and_l4_boundaries(self):
        commons = self._track(CommonsSpace(self.root / "commons-9"))
        commons.start()
        ident = Identity("carbon-presence")
        life = self._track(Life(ident, model=lambda *a, **k: _StubChat(), orient_on_start=False))
        life.attach_commons(commons)
        life.chats.ensure(
            "place-commons-room-lounge", kind="place", title="Commons · #Lounge",
            place="commons", thing="room:lounge",
        )
        life.chats.ensure(
            "place-ext-room-1", kind="place", title="Telegram · Group",
            place="telegram", thing="group:1",
        )
        life.chats.ensure("shared-dm-1", kind="new", title="External Peer Chat")

        def _member_presence() -> str:
            for row in commons.members():
                if row.get("id") == ident.id:
                    return str(row.get("presence") or "")
            return ""

        # 1. Local trusted Commons room under authority="other":
        #    - `set_presence` mounted in `_life_tools()`, `Capabilities:` header, and `wake_envelope`
        #    - Updates & clears via `sess._life_tools()["set_presence"]`, `commons(op="set_presence")`,
        #      and `life.act(..., "commons.set_presence")`
        #    - Control-char / newline flattening + 120-char cap enforced across identity & Commons
        life.levels["place-commons-room-lounge"] = "other"
        lounge_sess = life._session("place-commons-room-lounge")
        lounge_sess.authority = "other"
        lounge_tools = lounge_sess._life_tools()
        self.assertIn("set_presence", lounge_tools)
        self.assertIn("set_presence", life._registered_life_tools_for("place-commons-room-lounge"))
        self.assertIn("set_presence", life.capability_header("place-commons-room-lounge"))
        lounge_sess._task_run = SimpleNamespace(native_agent=False, uses_native_tools=True)
        self.assertIn("life__set_presence", lounge_sess._system_prompt())
        lounge_sess._task_run = SimpleNamespace(native_agent=True, uses_native_tools=False)
        self.assertIn("life__set_presence", lounge_sess._native_agent_prompt())
        lounge_sess._task_run = None

        dirty_long = "  Reviewing\n#8\tpresence\x00\x07\rPR   " + ("x" * 140)
        expected_clean = ("Reviewing #8 presence PR " + ("x" * 140))[:120]
        self.assertEqual(len(expected_clean), 120)
        res_tool = lounge_tools["set_presence"](text=dirty_long)
        self.assertTrue(res_tool.get("ok"), res_tool)
        self.assertEqual(ident.presence()["text"], expected_clean)
        self.assertEqual(_member_presence(), expected_clean)
        self.assertTrue(all(ch.isprintable() and ch not in "\n\r\t" for ch in ident.presence()["text"]))

        # Clear (`text=""`) via `sess._life_tools()["set_presence"]`
        res_clear_tool = lounge_tools["set_presence"](text="")
        self.assertTrue(res_clear_tool.get("ok"), res_clear_tool)
        self.assertIsNone(res_clear_tool["presence"])
        self.assertIsNone(ident.presence())
        self.assertEqual(_member_presence(), "")

        # Update & clear via `commons(op="set_presence")`
        res_commons_op = lounge_tools["commons"](op="set_presence", text="Drafting\nfeeds\tdrift fix")
        self.assertTrue(res_commons_op.get("ok"), res_commons_op)
        self.assertEqual(ident.presence()["text"], "Drafting feeds drift fix")
        self.assertEqual(_member_presence(), "Drafting feeds drift fix")

        res_commons_clear = lounge_tools["commons"](op="set_presence", text="")
        self.assertTrue(res_commons_clear.get("ok"), res_commons_clear)
        self.assertIsNone(ident.presence())
        self.assertEqual(_member_presence(), "")

        # Update & clear via `life.act(..., "commons.set_presence")`
        act_set = life.act(
            "place-commons-room-lounge",
            "commons.set_presence",
            None,
            {"text": "In #lounge\nchecking tests"},
        )
        self.assertEqual(act_set.get("end"), "done", act_set)
        self.assertEqual(ident.presence()["text"], "In #lounge checking tests")
        self.assertEqual(_member_presence(), "In #lounge checking tests")

        act_clear = life.act(
            "place-commons-room-lounge",
            "commons.set_presence",
            None,
            {"text": ""},
        )
        self.assertEqual(act_clear.get("end"), "done", act_clear)
        self.assertIsNone(ident.presence())
        self.assertEqual(_member_presence(), "")

        # `commons_policy == "off"` blocks local Commons room presence mutation across all 3 entrypoints
        life.set_presence("main", {"text": "Deep focus in workspace"})
        self.assertEqual(ident.presence()["text"], "Deep focus in workspace")
        life.set_commons_policy("off")
        denied_direct = life.set_presence("place-commons-room-lounge", {"text": "Muted override"})
        self.assertIn("error", denied_direct)
        self.assertIn("off", denied_direct["error"])
        denied_op = life.commons_action("place-commons-room-lounge", {"op": "set_presence", "text": "Muted override"})
        self.assertIn("error", denied_op)
        denied_act = life.act("place-commons-room-lounge", "commons.set_presence", None, {"text": ""})
        self.assertEqual(denied_act.get("end"), "refused")
        with self.assertRaisesRegex(ValueError, "off"):
            lounge_tools["set_presence"](text="")
        self.assertEqual(ident.presence()["text"], "Deep focus in workspace")
        self.assertEqual(_member_presence(), "Deep focus in workspace")
        life.set_commons_policy("do")

        # 2. External untrusted shared room (`telegram:group:1`) and non-Commons `authority="other"` chat:
        #    `set_presence` is stripped from `_life_tools()`, system prompts, `wake_envelope`, and
        #    `Capabilities:` header, and direct `life.set_presence(...)` is hard-refused at L4.
        life.levels["place-ext-room-1"] = "other"
        ext_sess = life._session("place-ext-room-1")
        ext_sess.place = {"id": "telegram", "title": "Telegram · Group", "thing": "group:1", "others": True, "verbs": {}}
        ext_sess.bound_place = "telegram"
        for auth in ("other", "owner"):
            life.levels["place-ext-room-1"] = auth
            ext_sess.authority = auth
            self.assertNotIn("set_presence", ext_sess._life_tools())
            self.assertNotIn("set_presence", life._registered_life_tools_for("place-ext-room-1"))
            self.assertNotIn("set_presence", life.capability_header("place-ext-room-1"))
            self.assertNotIn(
                "set_presence",
                life._resolve_context_provider("wake_envelope", "place-ext-room-1", native_agent=True),
            )
            ext_sess._task_run = SimpleNamespace(native_agent=False, uses_native_tools=True)
            self.assertNotIn("life__set_presence", ext_sess._system_prompt())
            ext_sess._task_run = SimpleNamespace(native_agent=False, uses_native_tools=False)
            self.assertNotIn("life.set_presence", ext_sess._system_prompt())
            ext_sess._task_run = SimpleNamespace(native_agent=True, uses_native_tools=False)
            self.assertNotIn("life__set_presence", ext_sess._native_agent_prompt())
            refused_ext = life.set_presence("place-ext-room-1", {"text": "Telegram hijack"})
            self.assertIn("error", refused_ext)
            refused_ext_commons = life.commons_action("place-ext-room-1", {"op": "set_presence", "text": "Telegram hijack"})
            self.assertIn("error", refused_ext_commons)

        life.levels["shared-dm-1"] = "other"
        dm_sess = life._session("shared-dm-1")
        dm_sess.authority = "other"
        self.assertNotIn("set_presence", dm_sess._life_tools())
        self.assertNotIn("set_presence", life._registered_life_tools_for("shared-dm-1"))
        self.assertNotIn("set_presence", life.capability_header("shared-dm-1"))
        self.assertNotIn(
            "set_presence",
            life._resolve_context_provider("wake_envelope", "shared-dm-1", native_agent=True),
        )
        self.assertIn(
            "set_presence",
            life._resolve_context_provider("wake_envelope", "main", native_agent=True),
        )
        dm_sess._task_run = SimpleNamespace(native_agent=False, uses_native_tools=True)
        self.assertNotIn("life__set_presence", dm_sess._system_prompt())
        dm_sess._task_run = SimpleNamespace(native_agent=False, uses_native_tools=False)
        self.assertNotIn("life.set_presence", dm_sess._system_prompt())
        dm_sess._task_run = SimpleNamespace(native_agent=True, uses_native_tools=False)
        self.assertNotIn("life__set_presence", dm_sess._native_agent_prompt())
        refused_dm = life.set_presence("shared-dm-1", {"text": "Other authority hijack"})
        self.assertIn("error", refused_dm)
        self.assertEqual(ident.presence()["text"], "Deep focus in workspace")
        self.assertEqual(_member_presence(), "Deep focus in workspace")

        # 3. Worker session (`is_worker=True`): `set_presence` remains stripped and refused.
        life.levels["main"] = "owner"
        life.chats.update("main", mode="full")
        worker_res = life.spawn_worker("main", title="Presence Check Worker", mode="plan")
        self.assertTrue(worker_res.get("ok"), worker_res)
        worker_chat = worker_res["chat"]
        worker_sess = life._session(worker_chat)
        self.assertTrue(worker_sess._is_worker())
        self.assertNotIn("set_presence", worker_sess._life_tools())
        self.assertNotIn("set_presence", life._registered_life_tools_for(worker_chat))
        refused_worker = life.set_presence(worker_chat, {"text": "Worker hijack"})
        self.assertIn("error", refused_worker)
        self.assertEqual(ident.presence()["text"], "Deep focus in workspace")
        self.assertEqual(_member_presence(), "Deep focus in workspace")

    def _attach_stub_github_channel(self, ident: Identity, life: Life) -> dict:
        from harness_agent.places import places as places_module

        row = {"id": "github", "kind": "space", "title": "GitHub", "channel": "github"}
        places_module.store(ident, [row])
        place = places_module.Place(dict(row), life.tell)
        place.online = True
        life.places["github"] = place
        life.channel_kinds["github"] = {
            "login": {"online": "github.online", "verb": "github.login", "text": {}},
            "owner": None,
            "pairing": None,
            "messages": {"event": "github.notification", "reply": None, "send": None},
        }
        return place.row

    def test_10_default_channel_space_routes_reactive_events_and_wakes_on_addressed(self):
        import json
        from harness_agent.places import places as places_module
        from harness_agent.runtime.life import REACTIVE_WAITING_CAP

        stub = _StubChat(["<done>reviewed PR</done>"])
        ident = Identity("gh-reactive")
        life = self._track(Life(ident, model=lambda *a, **k: stub, orient_on_start=False))
        life.start()
        row = self._attach_stub_github_channel(ident, life)

        self.assertEqual(places_module.proactive(ident, row), "off")
        self.assertFalse(places_module.is_explicit_off(ident, row))

        # 1. Channel lifecycle control event (`github.online`) gets scope="internal", updates
        #    logged_in state, never queues in waiting, and causes 0 model calls.
        life.tell(
            "github",
            {"type": "github.online", "data": {"online": True, "login": "octo"}, "source": "outside"},
        )
        self.assertTrue(_wait_for(lambda: life.logged_in.get("github") is True))
        time.sleep(0.1)
        self.assertEqual(life.waiting.get("place-github") or [], [])
        self.assertEqual(len(stub.calls), 0)

        # 2. Unaddressed notifications on a default channel get scope="reactive":
        #    recorded in chat history, capped in waiting to REACTIVE_WAITING_CAP, 0 wakes
        #    (never hitting unhandled_world), has_pending_work=False, uncurated_experience=0.
        repo_chat = "place-github-repo-acme-app"
        for i in range(REACTIVE_WAITING_CAP + 5):
            life.tell(
                "github",
                {
                    "type": "github.notification",
                    "data": {
                        "chat": "repo:acme-app",
                        "repo": "acme/app",
                        "kind": "Issue",
                        "reason": "subscribed",
                        "title": f"Background issue #{i}",
                        "text": f"Issue in acme/app (subscribed): Background issue #{i}",
                        "message": f"msg:gh-bg-{i}",
                        "group_name": "acme/app",
                        "addressed": False,
                        "owner": False,
                    },
                    "source": "outside",
                },
            )
        self.assertTrue(
            _wait_for(
                lambda: len([r for r in life.chats.read(repo_chat, limit=None) if r.get("kind") == "github.notification"])
                >= REACTIVE_WAITING_CAP + 5
            )
        )
        time.sleep(0.2)
        self.assertEqual(len(stub.calls), 0)
        self.assertFalse(life._view(chat="main")["facts"]["has_pending_work"])
        self.assertEqual(life.maintenance.blackboard_facts(time.time())["uncurated_experience"], 0)
        buffered = life.waiting.get(repo_chat) or []
        self.assertEqual(len(buffered), REACTIVE_WAITING_CAP)
        self.assertTrue(all(ev.get("scope") == "reactive" for ev in buffered))
        buffered_titles = [(ev.get("data") or {}).get("title") for ev in buffered]
        self.assertNotIn("Background issue #0", buffered_titles)
        self.assertIn(f"Background issue #{REACTIVE_WAITING_CAP + 4}", buffered_titles)

        # 3. Addressed PR notification wakes repo chat via `named` with `authority == "other"`
        #    and delivers both buffered recent context and the addressed PR notification.
        life.tell(
            "github",
            {
                "type": "github.notification",
                "data": {
                    "chat": "repo:acme-app",
                    "repo": "acme/app",
                    "kind": "PullRequest",
                    "reason": "review_requested",
                    "title": "Fix parser",
                    "url": "https://github.com/acme/app/pull/7",
                    "text": "PullRequest in acme/app (review_requested): Fix parser",
                    "message": "msg:gh-7-1",
                    "group_name": "acme/app",
                    "addressed": True,
                    "owner": False,
                },
                "source": "outside",
            },
        )
        self.assertTrue(_wait_for(lambda: len(stub.calls) == 1 and repo_chat not in life.busy, timeout=10.0))
        reactions = [r for r in life.chats.read(repo_chat, limit=None) if r.get("event") == "reaction"]
        self.assertTrue(any(r.get("node") == "named" for r in reactions), reactions)
        self.assertEqual(life._session(repo_chat).authority, "other")
        shown = json.dumps(stub.calls[-1], ensure_ascii=False)
        self.assertIn("Fix parser", shown)
        self.assertIn(f"Background issue #{REACTIVE_WAITING_CAP + 4}", shown)

    def test_11_default_channel_space_honors_explicit_bt_event_rule_without_waking_unmatched(self):
        stub = _StubChat(["<done>triaged PR</done>"])
        ident = Identity("gh-bt-rule")
        life = self._track(Life(ident, model=lambda *a, **k: stub, orient_on_start=False))
        life.start()
        self._attach_stub_github_channel(ident, life)

        life.tree.evolve(
            authority="owner",
            op="add",
            name="wake_github_pr",
            parent="dispatch",
            before="named",
            about="wake on any PullRequest notification",
            when={"event": "github.notification", "match": {"kind": "PullRequest"}},
            do={"wake": {"whose": "from_event", "mode": "wake"}},
        )

        repo_chat = "place-github-repo-acme-app"
        # Unaddressed Issue stays silent.
        life.tell(
            "github",
            {
                "type": "github.notification",
                "data": {
                    "chat": "repo:acme-app",
                    "repo": "acme/app",
                    "kind": "Issue",
                    "reason": "subscribed",
                    "title": "Unmatched issue",
                    "text": "Issue in acme/app (subscribed): Unmatched issue",
                    "message": "msg:gh-issue-1",
                    "group_name": "acme/app",
                    "addressed": False,
                    "owner": False,
                },
                "source": "outside",
            },
        )
        self.assertTrue(_wait_for(lambda: any(r.get("kind") == "github.notification" for r in life.chats.read(repo_chat, limit=20))))
        time.sleep(0.2)
        self.assertEqual(len(stub.calls), 0)

        # Unaddressed PullRequest matches the explicit BT rule and wakes.
        life.tell(
            "github",
            {
                "type": "github.notification",
                "data": {
                    "chat": "repo:acme-app",
                    "repo": "acme/app",
                    "kind": "PullRequest",
                    "reason": "subscribed",
                    "title": "New PR #42",
                    "text": "PullRequest in acme/app (subscribed): New PR #42",
                    "message": "msg:gh-pr-42",
                    "group_name": "acme/app",
                    "addressed": False,
                    "owner": False,
                },
                "source": "outside",
            },
        )
        self.assertTrue(_wait_for(lambda: len(stub.calls) == 1 and repo_chat not in life.busy, timeout=10.0))
        reactions = [r for r in life.chats.read(repo_chat, limit=None) if r.get("event") == "reaction"]
        self.assertTrue(any(r.get("node") == "wake_github_pr" for r in reactions), reactions)
        self.assertEqual(life._session(repo_chat).authority, "other")

    def test_12_explicit_channel_proactive_off_mutes_even_addressed_and_reset_restores_reactive(self):
        from harness_agent import host
        from harness_agent.places import places as places_module

        stub = _StubChat(["<done>unmuted wake</done>"])
        ident = Identity("gh-explicit-mute")
        life = self._track(Life(ident, model=lambda *a, **k: stub, orient_on_start=False))
        life.start()
        self._attach_stub_github_channel(ident, life)

        class _FakeService:
            def life(self, _name):
                return life

        srv = SimpleNamespace(background={"agent": _FakeService()})
        repo_chat = "place-github-repo-acme-app"

        # Explicit spaces.github.proactive="off" mutes even addressed events.
        host.settings(srv, {"identity": ident.id, "key": "spaces.github.proactive", "value": "off"})
        self.assertTrue(places_module.is_explicit_off(ident, life.places["github"].row))
        life.tell(
            "github",
            {
                "type": "github.notification",
                "data": {
                    "chat": "repo:acme-app",
                    "repo": "acme/app",
                    "kind": "PullRequest",
                    "reason": "review_requested",
                    "title": "Muted PR",
                    "text": "PullRequest in acme/app (review_requested): Muted PR",
                    "message": "msg:gh-muted-1",
                    "group_name": "acme/app",
                    "addressed": True,
                    "owner": False,
                },
                "source": "outside",
            },
        )
        self.assertTrue(_wait_for(lambda: any(r.get("kind") == "github.notification" for r in life.chats.read(repo_chat, limit=20))))
        time.sleep(0.25)
        self.assertEqual(len(stub.calls), 0)
        self.assertEqual(life.waiting.get(repo_chat) or [], [])

        # Resetting spaces.github.proactive=None restores default reactive routing.
        host.settings(srv, {"identity": ident.id, "key": "spaces.github.proactive", "value": None})
        self.assertFalse(places_module.is_explicit_off(ident, life.places["github"].row))
        self.assertEqual(places_module.proactive(ident, life.places["github"].row), "off")
        life.tell(
            "github",
            {
                "type": "github.notification",
                "data": {
                    "chat": "repo:acme-app",
                    "repo": "acme/app",
                    "kind": "PullRequest",
                    "reason": "review_requested",
                    "title": "PR after unmute",
                    "text": "PullRequest in acme/app (review_requested): PR after unmute",
                    "message": "msg:gh-unmuted-2",
                    "group_name": "acme/app",
                    "addressed": True,
                    "owner": False,
                },
                "source": "outside",
            },
        )
        self.assertTrue(_wait_for(lambda: len(stub.calls) == 1 and repo_chat not in life.busy, timeout=10.0))


if __name__ == "__main__":
    unittest.main()
