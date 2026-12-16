"""Regression tests for persisting visible assistant commentary emitted alongside native tool_calls.

Covers:
1. TaskRun emits a chronological `commentary` trace event before tool execution when a native
   tool_calls response includes visible assistant prose.
2. Internal tags (`<thought>`, `<thinking>`), whitespace-only text, `<done>` silent-done markers,
   and pure `end_turn_silent` batches (when `allow_silent_turn=True`) do not emit `commentary`.
3. End-to-end AgentSession + Chats persistence: streaming reasoning -> visible text -> native
   tool_calls -> final reply persists `[thought, commentary, action, outcome, reply]` in strict
   chronological order so clearing `live` on tool execution never wipes visible text from the UI.
4. Silent autonomous wakes continue to suppress `commentary` persistence.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import helpers  # noqa: F401
from harness.runtime.execution.noenv import NoEnvironment
from harness.runtime.task.run import TaskRun
from harness.sdk import TaskConfig
from harness_agent.memory.state import Identity
from harness_agent.places.chats import Chats
from harness_agent.runtime.session import Session


def _tc(call_id: str, name: str, args: dict) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(args, ensure_ascii=False),
        },
    }


class _ScriptedStreamingNativeChat:
    """Minimal scripted native-tool ChatModel supporting streaming callbacks."""

    model = "scripted-native-commentary"
    backend = "openai"
    streams_text = True

    def __init__(self, replies):
        self._replies = list(replies)
        self.uses_native_tools = True
        self.calls: list[dict] = []

    def complete(self, system, messages, **options):
        self.calls.append({"system": system, "messages": list(messages)})
        item = self._replies.pop(0) if self._replies else {"text": "done"}
        on_text = options.get("on_text")
        if callable(on_text):
            reasoning = item.get("reasoning", "")
            if reasoning:
                on_text("reasoning", reasoning)
            text = item.get("text", "")
            if text:
                on_text("text", text)
        return SimpleNamespace(
            text=item.get("text", ""),
            reasoning=item.get("reasoning", ""),
            reasoning_details=item.get("reasoning_details", []),
            tool_calls=item.get("tool_calls", []),
            usage={
                "input_tokens": 40,
                "output_tokens": 15,
                "cost_usd": 0.0,
                "finish_reason": "tool_calls" if item.get("tool_calls") else "stop",
            },
            response_id=None,
            seconds=0.01,
        )


def _host_tools():
    def ping(msg: str = "ok"):
        return {"pong": msg}

    ping._mcp_description = "Ping test host tool."
    ping._mcp_schema = {
        "type": "object",
        "properties": {"msg": {"type": "string"}},
    }

    def end_turn_silent(reason: str = ""):
        return {"ok": True, "silent": True, "note": reason}

    end_turn_silent._mcp_description = "End turn silently."
    end_turn_silent._mcp_schema = {
        "type": "object",
        "properties": {"reason": {"type": "string"}},
    }

    return {"life": {"ping": ping, "end_turn_silent": end_turn_silent}}


class TaskRunCommentaryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.run_number = 0
        self._env = mock.patch.dict(os.environ, {"HARNESS_HOME": str(self.root / "home")})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def _run_turn(self, replies, *, allow_silent_turn: bool = True) -> list[dict]:
        chat = _ScriptedStreamingNativeChat(replies)
        self.run_number += 1
        run_dir = self.root / f"run-{self.run_number}"
        records: list[dict] = []
        cfg = TaskConfig(
            path=run_dir / "chat.toml",
            task="chat",
            seeds=[0],
            embodiment="none",
            system_prompt="test",
            base_prompt="",
            main={"model": "scripted-native-commentary", "backend": "openai"},
            verifier={},
            runtime={
                "purpose": "optional",
                "reflex_method": "optional",
                "lazy_kernel": True,
                "verifier": False,
                "isolation": False,
                "skills": [],
                "tool_calling": "native",
            },
            environment={"endpoint": "http://127.0.0.1:1"},
            max_model_calls=10,
            max_wall_seconds=30,
        )
        run = TaskRun(
            cfg,
            0,
            run_dir,
            chat=chat,
            environment=NoEnvironment(),
            confirmation="never",
            instruction="check status",
        )
        run.host_tools = _host_tools()
        run.allow_silent_turn = allow_silent_turn
        run.trace.subscribe(records.append)
        try:
            run.run()
        finally:
            run.close()
        return records

    def test_emits_commentary_before_host_tool_and_strips_thought_tags(self):
        records = self._run_turn([
            {
                "text": "<thinking>internal scratchpad</thinking>\nChecking status now.",
                "tool_calls": [_tc("c1", "life__ping", {"msg": "hi"})],
            },
            {"text": "All good."},
        ])
        events = [r["event"] for r in records if r["event"] in ("commentary", "host_tool", "finish", "agent_message")]
        self.assertIn("commentary", events)
        self.assertLess(events.index("commentary"), events.index("host_tool"))
        commentary_rows = [r for r in records if r["event"] == "commentary"]
        self.assertEqual([r["text"] for r in commentary_rows], ["Checking status now."])

    def test_filters_whitespace_thought_only_and_silent_done_markers(self):
        records = self._run_turn([
            {
                "text": "   \n  ",
                "tool_calls": [_tc("c1", "life__ping", {"msg": "a"})],
            },
            {
                "text": "<thought>only private thought</thought>",
                "tool_calls": [_tc("c2", "life__ping", {"msg": "b"})],
            },
            {
                "text": "<done>nothing to say</done>",
                "tool_calls": [_tc("c3", "life__ping", {"msg": "c"})],
            },
            {"text": "Final answer."},
        ])
        commentary_rows = [r for r in records if r["event"] == "commentary"]
        self.assertEqual(commentary_rows, [])

    def test_commentary_matches_visible_stream_including_markdown_examples(self):
        from harness_agent.runtime.session import stream_reply_text

        example = "Example: `<thinking>demo</thinking>`"
        cases = [
            ("<python>print(123)</python>", ""),
            ("<thinking>unfinished", ""),
            ("Checking.<thought>private", "Checking."),
            ("<thought>outer<thinking>inner</thinking>hidden</thought>Ready.", "Ready."),
            (example, example),
        ]
        records = self._run_turn([
            *({"text": text, "tool_calls": [_tc(f"c{i}", "life__ping", {"msg": "hi"})]}
              for i, (text, _) in enumerate(cases)),
            {"text": "Done."},
        ])
        self.assertEqual([r["text"] for r in records if r["event"] == "commentary"],
                         [expected for _, expected in cases if expected])
        for text, expected in cases:
            self.assertEqual((stream_reply_text(text) or "").strip(), expected)

    def test_pure_end_turn_silent_suppresses_commentary_only_when_allowed(self):
        # When silent turns are allowed, text paired exclusively with end_turn_silent stays private.
        allowed_records = self._run_turn(
            [
                {
                    "text": "Nothing to report publicly.",
                    "tool_calls": [_tc("c1", "end_turn_silent", {"reason": "quiet"})],
                }
            ],
            allow_silent_turn=True,
        )
        self.assertEqual([r for r in allowed_records if r["event"] == "commentary"], [])

        # When silent turns are disallowed (direct 1:1 owner turn), visible text is preserved.
        disallowed_records = self._run_turn(
            [
                {
                    "text": "I will check that right away.",
                    "tool_calls": [_tc("c1", "end_turn_silent", {"reason": "quiet"})],
                },
                {"text": "Done checking."},
            ],
            allow_silent_turn=False,
        )
        commentary_rows = [r for r in disallowed_records if r["event"] == "commentary"]
        self.assertEqual([r["text"] for r in commentary_rows], ["I will check that right away."])


class AgentSessionToolCommentaryPersistenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        env_home = str(self.root / "home")
        self._env = mock.patch.dict(os.environ, {"HARNESS_HOME": env_home, "HARNESS_DATA": env_home})
        self._env.start()
        self.identity = Identity("default", create=True)
        self.chats = Chats(self.identity)

    def tearDown(self):
        try:
            self.chats.close()
        except Exception:
            pass
        self._env.stop()
        self._tmp.cleanup()

    def test_streaming_text_with_tool_call_persists_chronologically_and_survives_live_clear(self):
        chat_id = "commentary-e2e"
        self.chats.ensure(chat_id, kind="new", title="Commentary E2E")
        chat = _ScriptedStreamingNativeChat([
            {
                "reasoning": "Let me save this preference first.",
                "text": "我先记下这个偏好。",
                "tool_calls": [_tc("c1", "life__remember", {"key": "pref", "text": "concise", "scope": "global"})],
            },
            {
                "text": "已经记好了。",
            },
        ])
        sess = Session(self.identity, chat, session=chat_id, chats=self.chats)
        live_updates: list[tuple[object, object]] = []
        saw_streaming_text = False
        first_clear_had_commentary = None

        def _capture_live(text, reasoning):
            nonlocal saw_streaming_text, first_clear_had_commentary
            live_updates.append((text, reasoning))
            if text == "我先记下这个偏好。":
                saw_streaming_text = True
            elif saw_streaming_text and not text and first_clear_had_commentary is None:
                recs_now = self.chats.read(chat_id, after=0, limit=100)
                first_clear_had_commentary = any(
                    r.get("event") == "commentary" and r.get("text") == "我先记下这个偏好。"
                    for r in recs_now
                )

        sess.on_live = _capture_live
        try:
            reply = sess.turn("帮我记住这个偏好")
        finally:
            sess.close()

        self.assertEqual(reply, "已经记好了。")
        # Live streaming showed the text, and the very first live-clear after streaming
        # must already see the persisted commentary record (no blank-frame flicker).
        self.assertTrue(any(t == "我先记下这个偏好。" for t, _ in live_updates))
        self.assertTrue(first_clear_had_commentary)

        rows = self.chats.read(chat_id, after=0, limit=100)
        timeline = [
            (r["event"], r.get("kind"), r.get("verb"), r.get("text"))
            for r in rows
            if r["event"] in ("task_step", "commentary", "action", "outcome", "reply")
        ]
        # Must persist in strict order: thought -> commentary -> action(remember) -> outcome(remember) -> reply
        events_only = [item[0] for item in timeline]
        self.assertEqual(events_only, ["task_step", "commentary", "action", "outcome", "reply"])
        self.assertEqual(timeline[0][1], "thought")
        self.assertIn("Let me save this preference first.", timeline[0][3])
        self.assertEqual(timeline[1][3], "我先记下这个偏好。")
        self.assertEqual(timeline[2][2], "remember")
        self.assertEqual(timeline[3][2], "remember")
        self.assertEqual(timeline[4][3], "已经记好了。")

    def test_silent_wake_does_not_persist_commentary(self):
        chat_id = "commentary-silent-wake"
        self.chats.ensure(chat_id, kind="new", title="Silent Wake")
        chat = _ScriptedStreamingNativeChat([
            {
                "text": "Internal wake note before checking state.",
                "tool_calls": [_tc("c1", "life__state", {})],
            },
            {
                "text": "All quiet.",
            },
        ])
        sess = Session(self.identity, chat, session=chat_id, chats=self.chats)
        sess._silent_only = True
        try:
            sess.turn("background check")
        finally:
            sess.close()

        rows = self.chats.read(chat_id, after=0, limit=100)
        self.assertFalse(any(r["event"] == "commentary" for r in rows))


if __name__ == "__main__":
    unittest.main()
