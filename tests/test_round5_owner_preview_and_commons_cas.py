"""Regression & contract tests for Round 5 safety and integrity fixes:
1. Owner-room-message detection across `preview_evolve`, `replay_check`, `PolicyCompiler.distill()`,
   and `_record_wake_trace`.
2. `life__tree_evolve` `op='preview'` (`preview_op`, `window_hours`) schema/description parity
   across MCP/ACP, TaskRun native API, and `<python>` prompts within the 1450 B MCP schema cap.
3. Commons `write_file` strict boolean parsing, per-file lock, atomic append (`mode`,
   `previous_size`, `bytes_appended`, `size`, `sha256`), and optimistic CAS (`expected_sha` ->
   structured `conflict` without clobbering) within the 1450 B MCP schema cap.
4. `commons.send` stale-check & `commons.read` cursor advancement preventing redundant double-wakes
   for already-seen room messages (both pre-queued and late-arriving ASP orders).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from harness.runtime.decision.model import USAGE, ChatReply
from harness.runtime.decision.tools import build_native_tools
from harness_agent.places.chats import MAIN
from harness_agent.places.commons import CommonsFileConflict, CommonsSpace, parse_bool_flag
from harness_agent.runtime.life import Life, OWNER_REACTION, OWNER_REACTION_NATIVE
from harness_agent.tree.policy_compiler import is_owner_row, replay_check
from harness_agent.memory.state import Identity
from harness_external_agents.tool_bridge import (
    DEFAULT_MAX_SCHEMA_BYTES,
    DEFAULT_MAX_TOOL_SCHEMA_BYTES,
    HostToolServer,
)


def _byte_len(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _wait_for(predicate, timeout: float = 4.0, step: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


class _StubChat:
    model = "stub-offline"

    def __init__(self, replies=None):
        self.replies = list(replies or ["<done>ok</done>"])
        self.calls: list[tuple] = []

    def complete(self, system, messages, **_kw):
        self.calls.append((system, messages))
        text = self.replies.pop(0) if self.replies else "<done>ok</done>"
        return ChatReply(text=text, usage=dict(USAGE))


class TestOwnerRoomDetectionAndSchemaParity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {"HARNESS_DATA": str(self.root / "data"), "HARNESS_HOME": str(self.root / "home")},
        )
        self._env.start()
        self.now = 1_796_400_000.0
        self.ident = Identity("neon-r5")
        self.life = Life(
            self.ident,
            model=lambda *a, **k: _StubChat(),
            clock=lambda: self.now,
            orient_on_start=False,
        )
        self.life.places["commons"] = type(
            "FakeSpacePlace",
            (),
            {"id": "commons", "kind": "space", "row": {"id": "commons", "proactive": "do"}, "close": lambda self: None},
        )()

    def tearDown(self) -> None:
        self.life.close()
        self._env.stop()
        self._tmp.cleanup()

    def test_is_owner_row_and_preview_evolve_detect_owner_room_messages(self):
        # Verify shared helper catches every owner-authored trace shape.
        self.assertTrue(is_owner_row({"event_kind": "owner.message"}))
        self.assertTrue(is_owner_row({"event_kind": "commons.message", "from_owner": True}))
        self.assertTrue(is_owner_row({"event_kind": "commons.message", "data": {"owner": True}}))
        self.assertTrue(is_owner_row({"event_kind": "commons.message", "data": {"from_owner": True}}))
        self.assertTrue(is_owner_row({"event_kind": "commons.message", "facts": {"room_from_owner": True}}))
        self.assertFalse(is_owner_row({"event_kind": "commons.message", "data": {"owner": False}}))

        base_facts = {
            "asleep": False,
            "paused": False,
            "pace_ok": True,
            "proactive_mode": "on",
            "learning_mode": "on",
            "chat_busy": False,
            "place_thread_busy": False,
            "owner_active": False,
            "working_in": [],
            "chat_others": True,
            "chat_place": "commons",
        }
        # Seed 3 owner room messages in all 3 representations (legacy data.owner=True without facts,
        # modern facts.room_from_owner=True, and explicit from_owner=True) + 2 peer messages.
        self.life.compiler.trace.append({
            "time": self.now - 300,
            "chat": "place-commons-room-lounge",
            "place": "commons",
            "trigger_node": "unhandled_world",
            "event_kind": "commons.message",
            "scope": "world",
            "addressed": False,
            "decision": "replied",
            "data": {"room": "lounge", "owner": True, "sender": "owner"},
        })
        self.life.compiler.trace.append({
            "time": self.now - 240,
            "chat": "place-commons-room-lounge",
            "place": "commons",
            "trigger_node": "unhandled_world",
            "event_kind": "commons.message",
            "scope": "world",
            "addressed": False,
            "decision": "replied",
            "facts": {**base_facts, "room_from_owner": True},
            "data": {"room": "lounge", "sender": "owner"},
        })
        self.life.compiler.trace.append({
            "time": self.now - 180,
            "chat": "place-commons-room-lounge",
            "place": "commons",
            "trigger_node": "unhandled_world",
            "event_kind": "commons.message",
            "scope": "world",
            "addressed": False,
            "from_owner": True,
            "decision": "silent_done",
            "facts": {**base_facts, "room_from_owner": False},
            "data": {"room": "lounge", "from_owner": True},
        })
        for idx in range(2):
            self.life.compiler.trace.append({
                "time": self.now - 120 + idx * 10,
                "chat": "place-commons-room-lounge",
                "place": "commons",
                "trigger_node": "unhandled_world",
                "event_kind": "commons.message",
                "scope": "world",
                "addressed": False,
                "decision": "silent_done",
                "facts": {**base_facts, "room_from_owner": False},
                "data": {"room": "lounge", "owner": False, "sender": "opus"},
            })

        # Bare mute on commons.message in #lounge MUST flag all 3 owner room messages!
        prev_bare = self.life.tree_evolve(
            MAIN,
            {
                "op": "preview",
                "name": "mute_lounge_all",
                "about": "mute all lounge messages",
                "when": {"event": "commons.message", "place": "commons"},
                "do": {"nothing": True},
                "parent": "paced_own",
                "before": "unhandled_world",
            },
        )
        self.assertTrue(prev_bare["valid"])
        self.assertEqual(prev_bare["replayed_events"], 5)
        self.assertEqual(prev_bare["changed_count"], 5)
        self.assertEqual(prev_bare["owner_events_affected"], 3)
        self.assertEqual(prev_bare["newly_absorbed_count"], 5)

        # Properly guarded mute (`not room_from_owner`) affects 0 owner events while absorbing the 2 peer rows.
        prev_safe = self.life.tree_evolve(
            MAIN,
            {
                "op": "preview",
                "name": "mute_lounge_non_owner",
                "about": "mute non-owner lounge messages",
                "when": {
                    "all": [
                        {"event": "commons.message", "place": "commons"},
                        {"not": {"fact": "room_from_owner", "is": True}},
                    ]
                },
                "do": {"nothing": True},
                "parent": "paced_own",
                "before": "unhandled_world",
            },
        )
        self.assertTrue(prev_safe["valid"])
        self.assertEqual(prev_safe["owner_events_affected"], 0)
        self.assertEqual(prev_safe["changed_count"], 2)
        self.assertEqual(prev_safe["newly_absorbed_count"], 2)

    def test_replay_check_and_distill_refuse_bare_mute_when_owner_room_traces_exist(self):
        # 4 non-owner silent_done + 1 owner room message (80% silent_done overall, 0 negative feedback!)
        traces = [
            {
                "time": self.now - 500 + i * 30,
                "chat": "place-commons-room-lounge",
                "place": "commons",
                "trigger_node": "unhandled_world",
                "event_kind": "commons.message",
                "scope": "world",
                "addressed": False,
                "decision": "silent_done",
                "data": {"room": "lounge", "owner": False, "sender": "opus"},
            }
            for i in range(4)
        ]
        traces.append({
            "time": self.now - 100,
            "chat": "place-commons-room-lounge",
            "place": "commons",
            "trigger_node": "unhandled_world",
            "event_kind": "commons.message",
            "scope": "world",
            "addressed": False,
            "decision": "silent_done",
            "data": {"room": "lounge", "owner": True, "sender": "owner"},
        })
        for row in traces:
            self.life.compiler.trace.append(row)

        # replay_check rejects bare nothing rule matching owner room trace.
        gate = replay_check(
            {"event": "commons.message", "place": "commons"},
            {"nothing": True},
            self.life.compiler.trace.read(),
        )
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["owner_events_affected"], 1)
        self.assertIn("owner-authored", gate["reason"])

        # PolicyCompiler.distill() MUST NOT auto-compile a bare commons.message -> nothing rule.
        res = self.life.compiler.distill()
        self.assertEqual(res["compiled"], [])
        self.assertIsNone(self.life.tree.node("mute_commons_commons_message"))
        self.assertTrue(
            any("owner-authored" in r.get("reason", "") for r in res["rejected"]),
            f"expected owner-authored rejection, got {res}",
        )

    def test_record_wake_trace_marks_from_owner_and_room_from_owner(self):
        self.life.chats.ensure(
            "place-commons-room-lounge",
            kind="place",
            title="Commons · #Lounge",
            place="commons",
            thing="room:lounge",
        )
        job = type("FakeJob", (), {"data": {"node": "unhandled_world"}})()
        ev = {
            "kind": "commons.message",
            "scope": "world",
            "place": "commons",
            "addressed": False,
            "data": {"room": "lounge", "owner": True, "sender": "owner", "text": "check status"},
        }
        self.life._record_wake_trace("place-commons-room-lounge", job, [ev], "On it.", start_seq=1)
        rows = self.life.compiler.trace.read()
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0].get("from_owner"), True)
        self.assertIs((rows[0].get("facts") or {}).get("room_from_owner"), True)
        self.assertTrue(is_owner_row(rows[0]))

    def test_tree_evolve_preview_and_commons_cas_parity_across_mcp_taskrun_and_prompts(self):
        sess = self.life._session(MAIN)
        fake_run = type("FakeRun", (), {"browser_acquirer": lambda: None, "native_agent": False})()
        host_tools = sess._host_tools(fake_run)

        # 1. MCP / ACP descriptors (both capped and uncapped <= 1450 bytes).
        srv_raw = HostToolServer(host_tools, max_tool_schema_bytes=None)
        srv_cap = HostToolServer(host_tools)
        try:
            raw_descs = {d["name"]: d for d in srv_raw.list_descriptors()}
            cap_descs = {d["name"]: d for d in srv_cap.list_descriptors()}
        finally:
            srv_raw.close()
            srv_cap.close()

        self.assertLessEqual(_byte_len({"tools": list(cap_descs.values())}), DEFAULT_MAX_SCHEMA_BYTES)
        for tname in ("life__tree_evolve", "life__commons"):
            self.assertLessEqual(_byte_len(raw_descs[tname]), DEFAULT_MAX_TOOL_SCHEMA_BYTES)
            self.assertLessEqual(_byte_len(cap_descs[tname]), DEFAULT_MAX_TOOL_SCHEMA_BYTES)

        mcp_tree = cap_descs["life__tree_evolve"]
        self.assertIn("preview", mcp_tree["description"].lower())
        self.assertIn("preview", mcp_tree["inputSchema"]["properties"]["op"]["enum"])
        self.assertIn("preview_op", mcp_tree["inputSchema"]["properties"])
        self.assertIn("window_hours", mcp_tree["inputSchema"]["properties"])

        mcp_commons = cap_descs["life__commons"]
        self.assertIn("expected_sha", mcp_commons["inputSchema"]["properties"])
        self.assertIn("append", mcp_commons["inputSchema"]["properties"])

        # 2. TaskRun / native API tools parity.
        native_tools, _ = build_native_tools(host_tools=host_tools)
        by_fn = {t["function"]["name"]: t["function"] for t in native_tools}
        api_tree = by_fn["life__tree_evolve"]
        self.assertIn("preview", api_tree["description"].lower())
        self.assertIn("preview", api_tree["parameters"]["properties"]["op"]["enum"])
        self.assertIn("preview_op", api_tree["parameters"]["properties"])
        self.assertIn("window_hours", api_tree["parameters"]["properties"])
        self.assertIn("expected_sha", by_fn["life__commons"]["parameters"]["properties"])

        # 3. <python> system prompt & reflex-miss guides surface preview consistently.
        with mock.patch.object(sess, "_uses_native_tools", return_value=False):
            py_prompt = sess._system_prompt()
        self.assertIn("preview", py_prompt)
        self.assertIn("preview_op", py_prompt)
        self.assertIn("expected_sha", py_prompt)
        self.assertIn("preview", OWNER_REACTION)
        self.assertIn("preview_op", OWNER_REACTION)
        self.assertIn("preview", OWNER_REACTION_NATIVE)
        self.assertIn("preview_op", OWNER_REACTION_NATIVE)


class TestCommonsWriteFileCasLockAndStaleCursor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {"HARNESS_DATA": str(self.root / "data"), "HARNESS_HOME": str(self.root / "home")},
        )
        self._env.start()
        self._closers: list = []

    def tearDown(self) -> None:
        for obj in reversed(self._closers):
            try:
                obj.close()
            except Exception:
                pass
        self._env.stop()
        self._tmp.cleanup()

    def _track(self, obj):
        self._closers.append(obj)
        return obj

    def test_parse_bool_flag_and_write_file_atomic_append_cas_and_lock(self):
        # Strict boolean parsing: never coerce "false" to True; reject invalid strings.
        self.assertIs(parse_bool_flag(None), False)
        self.assertIs(parse_bool_flag(True), True)
        self.assertIs(parse_bool_flag(False), False)
        self.assertIs(parse_bool_flag("true"), True)
        self.assertIs(parse_bool_flag("false"), False)
        self.assertIs(parse_bool_flag("FALSE"), False)
        self.assertIs(parse_bool_flag(0), False)
        self.assertIs(parse_bool_flag(1), True)
        with self.assertRaises(ValueError):
            parse_bool_flag("maybe")

        commons = self._track(CommonsSpace(self.root / "commons-cas"))
        ident = Identity("neon-cas")
        life = self._track(Life(ident, model=lambda *a, **k: _StubChat(), orient_on_start=False))
        life.attach_commons(commons, connect_place=False)

        # 1. Create via append=True on missing file.
        part_a = "Section A\nLine 1\n"
        res_a = life.commons_action(MAIN, {"op": "write_file", "path": "doc/report.md", "content": part_a, "append": True})
        self.assertTrue(res_a["ok"])
        fa = res_a["file"]
        self.assertEqual(fa["mode"], "append")
        self.assertEqual(fa["previous_size"], 0)
        self.assertEqual(fa["bytes_appended"], len(part_a.encode("utf-8")))
        self.assertEqual(fa["size"], len(part_a.encode("utf-8")))
        self.assertEqual(fa["sha256"], hashlib.sha256(part_a.encode("utf-8")).hexdigest())

        # 2. Append Part B atomically (and check read_file returns matching sha256).
        part_b = "Section B\nLine 2\n"
        res_b = life.commons_action(MAIN, {"op": "write_file", "path": "doc/report.md", "content": part_b, "append": "true"})
        self.assertTrue(res_b["ok"])
        fb = res_b["file"]
        self.assertEqual(fb["mode"], "append")
        self.assertEqual(fb["previous_size"], len(part_a.encode("utf-8")))
        self.assertEqual(fb["bytes_appended"], len(part_b.encode("utf-8")))
        self.assertEqual(fb["size"], len((part_a + part_b).encode("utf-8")))
        read_res = life.commons_action(MAIN, {"op": "read_file", "path": "doc/report.md"})
        self.assertTrue(read_res["ok"])
        self.assertEqual(read_res["file"]["content"], part_a + part_b)
        self.assertEqual(read_res["file"]["sha256"], fb["sha256"])

        # 3. Overwrite with append="false" and mismatched expected_sha -> structured conflict, file untouched!
        sess = life._session(MAIN)
        commons_tool = sess._life_tools()["commons"]
        conflict = commons_tool(
            op="write_file",
            path="doc/report.md",
            content="CLOBBER",
            append="false",
            expected_sha="0" * 64,
        )
        self.assertIs(conflict["ok"], False)
        self.assertEqual(conflict["error"], "conflict")
        self.assertEqual(conflict["reason"], "sha_mismatch")
        self.assertEqual(conflict["expected_sha"], "0" * 64)
        self.assertEqual(conflict["current_sha"], fb["sha256"])
        self.assertEqual(conflict["size"], fb["size"])
        self.assertEqual(commons.read_file("doc/report.md")["content"], part_a + part_b)

        # 4. expected_sha="" on an already-existing file ALSO conflicts (expected_sha_required).
        create_conflict = commons_tool(
            op="write_file",
            path="doc/report.md",
            content="NEW",
            append=False,
            expected_sha="",
        )
        self.assertIs(create_conflict["ok"], False)
        self.assertEqual(create_conflict["error"], "conflict")
        self.assertEqual(create_conflict["reason"], "expected_sha_required")
        self.assertEqual(create_conflict["current_sha"], fb["sha256"])

        # 5. Overwrite with matching expected_sha succeeds cleanly.
        replaced = "Fresh Full Content\n"
        res_ok = commons_tool(
            op="write_file",
            path="doc/report.md",
            content=replaced,
            append=False,
            expected_sha=fb["sha256"],
        )
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["file"]["mode"], "overwrite")
        self.assertEqual(res_ok["file"]["previous_size"], fb["size"])
        self.assertEqual(res_ok["file"]["size"], len(replaced.encode("utf-8")))
        self.assertEqual(res_ok["file"]["sha256"], hashlib.sha256(replaced.encode("utf-8")).hexdigest())
        self.assertEqual(commons.read_file("doc/report.md")["content"], replaced)

        # 6. expected_sha="" on a non-existent file succeeds (create-only CAS).
        res_new = commons_tool(
            op="write_file",
            path="doc/create_only.md",
            content="created once\n",
            append=False,
            expected_sha="",
        )
        self.assertTrue(res_new["ok"])
        self.assertEqual(res_new["file"]["mode"], "overwrite")
        self.assertEqual(res_new["file"]["previous_size"], 0)

        # 7. Concurrent multi-threaded appends under lock preserve every single chunk.
        errors: list[Exception] = []

        def _worker(idx: int):
            try:
                commons.write_file(
                    "doc/concurrent.log",
                    f"chunk-{idx:02d}\n",
                    sender_id=f"agent-{idx}",
                    sender_name=f"Agent {idx}",
                    append=True,
                )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        lines = commons.read_file("doc/concurrent.log")["content"].splitlines()
        self.assertEqual(sorted(lines), [f"chunk-{i:02d}" for i in range(12)])

        # Lock files live outside files/ and never leak into list_files().
        listed_paths = [r["path"] for r in commons.list_files()]
        self.assertTrue(all(".lock" not in p for p in listed_paths))

    def test_stale_send_and_read_advance_cursor_and_prevent_double_wake(self):
        commons = self._track(CommonsSpace(self.root / "commons-stale"))
        commons.start()

        turn1_entered = threading.Event()
        turn1_release = threading.Event()
        room_chat_id = "place-commons-room-lounge"
        stale_results: list[dict] = []

        class _CoordinatedModel:
            model = "stub-offline"

            def __init__(self, life_ref):
                self.life_ref = life_ref
                self.calls = 0

            def complete(self, system, messages, **_kw):
                self.calls += 1
                if self.calls == 1:
                    turn1_entered.set()
                    turn1_release.wait(timeout=5.0)
                    # Attempt send -> hits stale check because peer posted during Turn 1.
                    res1 = self.life_ref.commons_action(room_chat_id, {"op": "send", "room": "lounge", "text": "draft 1"})
                    stale_results.append(res1)
                    # Now send updated reply incorporating peer's message -> succeeds in Turn 1.
                    res2 = self.life_ref.commons_action(room_chat_id, {"op": "send", "room": "lounge", "text": "updated reply"})
                    stale_results.append(res2)
                    return ChatReply(text="<done>handled both in turn 1</done>", usage=dict(USAGE))
                return ChatReply(text="<done>subsequent turn</done>", usage=dict(USAGE))

        ident = Identity("neon-nodup")
        holder: dict[str, _CoordinatedModel] = {}

        def _model_factory(*_a, **_k):
            m = holder.get("m")
            if m is None:
                m = holder["m"] = _CoordinatedModel(life)
            return m

        life = self._track(Life(ident, model=_model_factory, orient_on_start=False))
        life.attach_commons(commons)
        # Open-slot exploration may wake the agent as soon as a turn ends; it is not under test.
        life.tree.evolve(authority="owner", op="disable", name="active_idle")
        life.start()
        self.assertTrue(_wait_for(lambda: life.places["commons"].online, timeout=4.0))

        # Trigger Turn 1 with a direct mention.
        commons.post_message("lounge", "@neon-nodup start task 1", sender_id="opus", sender_name="Opus")
        self.assertTrue(turn1_entered.wait(timeout=4.0))

        # While Turn 1 is actively running, Opus posts a second message (also @mentioning Neon,
        # so it lands in `waiting` AND queues a `named` wake job!).
        m2 = commons.post_message("lounge", "@neon-nodup addendum while drafting", sender_id="opus", sender_name="Opus")
        # Give ASP event delivery a moment so m2 arrives into life.waiting / queued wake before stale check.
        self.assertTrue(
            _wait_for(
                lambda: any(
                    (e.get("data") or {}).get("seq") == m2["seq"]
                    for e in (life.waiting.get(room_chat_id) or ())
                )
                or any(
                    r.get("kind") == "commons.message" and (r.get("data") or {}).get("seq") == m2["seq"]
                    for r in life.chats.read(room_chat_id)
                ),
                timeout=3.0,
            )
        )

        # Release Turn 1: stale check surfaces m2, advances cursor, prunes waiting & redundant wake.
        turn1_release.set()
        self.assertTrue(_wait_for(lambda: len(stale_results) == 2 and room_chat_id not in life.busy, timeout=4.0))
        self.assertIs(stale_results[0].get("ok"), False)
        self.assertTrue(stale_results[0].get("stale"))
        self.assertEqual([m["seq"] for m in stale_results[0]["new_messages"]], [m2["seq"]])
        self.assertTrue(stale_results[1].get("ok"))

        # Wait briefly: NO redundant second wake may fire for m2!
        time.sleep(0.4)
        self.assertEqual(holder["m"].calls, 1)
        self.assertEqual(life.waiting.get(room_chat_id) or [], [])

        # Order B: even if a message is seen via `commons(op="read")` BEFORE its ASP event arrives,
        # a late ASP delivery of that same seq must NOT wake the room session again.
        sess = life._session(room_chat_id)
        m3 = commons.post_message("lounge", "@neon-nodup already read via op=read", sender_id="opus", sender_name="Opus")
        read_res = life.commons_action(room_chat_id, {"op": "read", "room": "lounge"})
        self.assertTrue(any(m["seq"] == m3["seq"] for m in read_res["messages"]))
        self.assertGreaterEqual(int(getattr(sess, "_last_seen_commons_seq", 0)), m3["seq"])
        time.sleep(0.35)
        self.assertEqual(holder["m"].calls, 1)

        # A genuinely newer message (seq > seen) STILL wakes normally!
        commons.post_message("lounge", "@neon-nodup genuinely new follow-up", sender_id="opus", sender_name="Opus")
        self.assertTrue(_wait_for(lambda: holder["m"].calls == 2, timeout=4.0))


if __name__ == "__main__":
    unittest.main()
