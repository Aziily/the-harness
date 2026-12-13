"""Regression tests for Issue #749:
1. Bounded Python traceback persistence across TaskRun (summary + trace), Session, and Life chat error records.
2. Defensive handling of `content: None` and nullable fields in compaction, message pruning, and SSE streaming.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _rel in ("src", "packages/agent", "tests"):
    _path = str(_ROOT / _rel)
    if _path not in sys.path:
        sys.path.insert(0, _path)

from harness.core.trace import _text_of, context_summary
from harness.runtime.decision import loop as decisions
from harness.runtime.decision.messages import (
    clear_results,
    prune_images,
    prune_views,
    text_only,
    tokens as message_tokens,
)
from harness.runtime.decision.model import _read_responses_sse, _read_sse
from harness.runtime.execution.kernel import KernelDied
from harness.runtime.task.run import TaskRun
from harness_agent.memory import state as agent_state
from harness_agent.places.chats import Chats
from harness_agent.runtime.life import Life
from harness_agent.runtime.session import Session


class _RecordingTrace:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def emit(self, kind: str, **data):
        self.events.append((kind, data))


def _make_minimal_run(tmp_dir: Path) -> TaskRun:
    run = TaskRun.__new__(TaskRun)
    run.directory = tmp_dir
    run.trace = _RecordingTrace()
    run.summary = {"status": "running", "model_calls": 0, "agent_seconds": 0.0, "cost_usd": 0.0}
    run.agents_usage = {"model_calls": 0, "cost_usd": 0.0}
    run.config = SimpleNamespace(runtime={"mode": "program"}, max_wall_seconds=None, max_model_calls=0, max_cost_usd=None)
    run._condition = threading.Condition()
    run._turns = 0
    run._turn_told = False
    run._turn_began = None
    run._waited = 0.0
    run._calls_before = 0
    run._iterations = 0
    run._turn_msg_start = 0
    run._turn_replies = 0
    run._turn_compacted = False
    run._interrupt = False
    run._closing = False
    run._logged = 0
    run._replaces = 0
    run._recorded = 0
    run._recorded_last = None
    run._unanswered = set()
    run._told_events = []
    run._told_sources = set()
    run._told_urgent = False
    run._pre_turn_context = None
    run._last_turn_context = ""
    run._last_turn_context_body = ""
    run._last_turn_clock = ""
    run._reflex_told = {}
    run._learning_told = None
    run._instructions_told = set()
    run._guides_read = {}
    run._said = []
    run._images = False
    run.interactive = False
    run.kernel = None
    run.messages = []
    run._record = lambda: None
    run._save = lambda: None
    run._ambient = lambda loop: {"type": "input_text", "text": "fresh ambient", "ambient": True}
    return run


class TracebackPersistenceTests(unittest.TestCase):
    def test_taskrun_turn_persists_traceback_for_exception_and_clears_on_next_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = _make_minimal_run(Path(tmp))

            def _exploding_loop(skills, told):
                raise TypeError("'NoneType' object is not iterable")

            run._loop = _exploding_loop
            reason = run._turn(skills=(), told=())

            self.assertEqual(reason, "error")
            self.assertEqual(run.summary.get("error"), "TypeError: 'NoneType' object is not iterable")
            tb = run.summary.get("error_traceback") or ""
            self.assertIn("Traceback (most recent call last):", tb)
            self.assertIn("_exploding_loop", tb)
            self.assertIn("TypeError: 'NoneType' object is not iterable", tb)

            error_events = [data for kind, data in run.trace.events if kind == "error"]
            self.assertEqual(len(error_events), 1)
            self.assertEqual(error_events[0].get("message"), "TypeError: 'NoneType' object is not iterable")
            self.assertEqual(error_events[0].get("traceback"), tb)

            # A subsequent successful turn clears stale error and error_traceback.
            run._loop = lambda skills, told: "answer"
            reason2 = run._turn(skills=(), told=())
            self.assertEqual(reason2, "answer")
            self.assertNotIn("error", run.summary)
            self.assertNotIn("error_traceback", run.summary)

    def test_taskrun_turn_persists_traceback_for_kernel_died(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = _make_minimal_run(Path(tmp))

            def _kernel_crash(skills, told):
                raise KernelDied("kernel exited unexpectedly")

            run._loop = _kernel_crash
            reason = run._turn(skills=(), told=())

            self.assertEqual(reason, "error")
            tb = run.summary.get("error_traceback") or ""
            self.assertIn("_kernel_crash", tb)
            self.assertIn("KernelDied: kernel exited unexpectedly", tb)
            error_events = [data for kind, data in run.trace.events if kind == "error"]
            self.assertEqual(error_events[-1].get("traceback"), tb)

    def test_session_preserves_error_traceback_without_polluting_message(self):
        sess = Session.__new__(Session)
        sess._check_spending_before = lambda: None
        sess.stopping = None
        sess._turn_injected_nodes = set()
        sess._turn_event = threading.Event()
        sess._turn_outcome = None
        sess._last_error = None
        sess._last_spending = None
        sess._task_thread = None
        sess._driver_alive = True
        sess.whose = "owner"
        sess.authority = "owner"
        sess.chat = SimpleNamespace()
        sess.explain = None
        sess._host_tools = lambda run: {}
        sess._live = lambda *a, **kw: None
        sess._sync_state_messages = lambda: None
        sess._save = lambda: None

        expected_tb = (
            "Traceback (most recent call last):\n"
            '  File "run.py", line 2719, in _summary_request\n'
            "TypeError: 'NoneType' object is not iterable"
        )
        fake_run = SimpleNamespace(
            summary={
                "error": "TypeError: 'NoneType' object is not iterable",
                "error_traceback": expected_tb,
            },
            send_message=lambda text, **kw: (
                setattr(sess, "_turn_outcome", ("error", None)),
                sess._turn_event.set(),
            ),
        )
        sess._ensure_run = lambda: fake_run

        with self.assertRaises(RuntimeError) as ctx:
            sess._execute_turn("hello")

        self.assertEqual(str(ctx.exception), "TypeError: 'NoneType' object is not iterable")
        self.assertEqual(getattr(ctx.exception, "error_traceback", None), expected_tb)

    def test_life_work_persists_traceback_in_chat_error_record_keeping_reason_one_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_patch = mock.patch.dict(os.environ, {
                "HARNESS_HOME": str(root / "home"),
                "HARNESS_DATA": str(root / "data"),
            })
            env_patch.start()
            self.addCleanup(env_patch.stop)

            ident = agent_state.Identity("default")
            chats = Chats(ident)
            try:
                chat_id = "main"
                chats.ensure(chat_id, kind="main", title="Main")

                from queue import Queue
                from harness_agent.runtime.life import Job

                life = Life.__new__(Life)
                life.identity = ident
                life.chats = chats
                life.closing = threading.Event()
                life._ready = threading.Condition()
                life.busy = set()
                life._settling = set()
                life.current = {}
                life._waiting_for_chat = {}
                life._queued = {}
                life.waiting = {}
                life.paused = False
                life.inbox = Queue()
                life._error_wake_streak = 0
                life._fault_backoff_until = 0.0
                life._fault_backoff_chat = None
                life._last_activity_at = 0.0
                life.clock = lambda: 1000.0
                life._persist = lambda: None
                life._body = lambda chat: None
                life._is_context_overflow_halted = lambda chat: False
                life.may_wake = lambda whose="own": None
                life._normalize_wait_chats = lambda raw: []
                life._resolve_target_model_info = lambda chat: {"model": "local-llama", "provider": "openai_chat"}
                life._error_model_info = lambda *a, **kw: {"model": "local-llama", "provider": "openai_chat"}
                life._live = lambda *a, **kw: None
                life._forget = lambda job: None
                life._over = lambda *a, **kw: None
                life._settle_departures_for = lambda chat: None
                life._commons_room_of = lambda chat: None
                life._is_departed = lambda chat: False
                life._emit_turn_settled = lambda *a, **kw: None

                def _failing_session(chat):
                    raise self._make_error_with_tb()

                life._session = _failing_session

                jobs = [Job("wake", chat_id, id="job-1"), None]
                life._next = lambda c: jobs.pop(0)

                life._work(chat_id)

                rows = chats.read(chat_id)
                err_rows = [r for r in rows if r.get("event") == "error"]
                self.assertEqual(len(err_rows), 1)
                row = err_rows[0]
                self.assertEqual(row.get("error"), "TypeError: 'NoneType' object is not iterable")
                self.assertNotIn("Traceback", row.get("error") or "")
                self.assertIn("_summary_request", row.get("traceback") or "")
                self.assertIn("TypeError: 'NoneType' object is not iterable", row.get("traceback") or "")

                # Also verify direct exception without .error_traceback gets formatted from __traceback__.
                def _direct_boom(chat):
                    raise ValueError("direct failure inside session")

                life._session = _direct_boom
                jobs2 = [Job("owner", chat_id, id="job-2"), None]
                life._next = lambda c: jobs2.pop(0)
                life._work(chat_id)

                err_rows2 = [r for r in chats.read(chat_id) if r.get("event") == "error"]
                self.assertEqual(len(err_rows2), 2)
                row2 = err_rows2[-1]
                self.assertEqual(row2.get("error"), "direct failure inside session")
                self.assertIn("_direct_boom", row2.get("traceback") or "")
                self.assertIn("ValueError: direct failure inside session", row2.get("traceback") or "")
            finally:
                chats.close()

    def test_bounded_traceback_keeps_innermost_frames_when_truncated(self):
        from harness.runtime.task.run import _format_bounded_traceback

        def _deep(n: int):
            if n <= 0:
                raise RuntimeError("innermost boom marker")
            return _deep(n - 1)

        try:
            _deep(25)
        except RuntimeError:
            clipped = _format_bounded_traceback(limit=220)
        self.assertLessEqual(len(clipped), 220)
        self.assertTrue(clipped.startswith("... (traceback truncated) ...\n"))
        self.assertIn("RuntimeError: innermost boom marker", clipped)

    @staticmethod
    def _make_error_with_tb() -> RuntimeError:
        exc = RuntimeError("TypeError: 'NoneType' object is not iterable")
        exc.error_traceback = (
            "Traceback (most recent call last):\n"
            '  File "src/harness/runtime/task/run.py", line 2719, in _summary_request\n'
            "TypeError: 'NoneType' object is not iterable"
        )
        return exc


class NoneContentCompactionAndStreamingTests(unittest.TestCase):
    def test_message_pruning_and_utilities_handle_none_content(self):
        messages = [
            {"role": "user", "content": None},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "python", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": None},
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "screenshot"},
                    {"type": "input_image", "image_url": "data:image/png;base64,AAA"},
                ],
            },
            {"role": "user", "content": None},
        ]

        prune_images(messages, keep=0)
        self.assertEqual(messages[3]["content"][1]["type"], "input_text")
        self.assertIsNone(messages[0]["content"])
        self.assertIsNone(messages[4]["content"])

        messages[3]["content"][1] = {"type": "input_image", "image_url": "data:image/png;base64,BBB", "view": "cam"}
        prune_views(messages, keep=0, pins=())
        self.assertEqual(messages[3]["content"][1]["type"], "input_text")

        cleaned = text_only(messages)
        self.assertEqual(len(cleaned), len(messages))
        self.assertEqual(clear_results(messages, keep=0, cleared="[cleared]"), 0)
        self.assertGreaterEqual(message_tokens(messages[0]), 0)
        self.assertGreater(message_tokens(messages[1]), 0)

    def test_taskrun_compaction_and_request_extension_handle_none_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = _make_minimal_run(Path(tmp))

            # 1. _summary_request when last user message has content=None
            req = run._summary_request([
                {"role": "user", "content": None},
                {"role": "assistant", "content": None, "tool_calls": []},
                {"role": "user", "content": None},
            ])
            self.assertEqual(req[-1]["role"], "user")
            self.assertEqual(len(req[-1]["content"]), 1)
            self.assertEqual(req[-1]["content"][0]["text"], decisions.COMPACT)

            # 2. _put_summary when first and last messages have content=None
            run.messages = [
                {"role": "user", "content": None},
                {"role": "assistant", "content": None, "tool_calls": []},
                {"role": "user", "content": None},
            ]
            run._put_summary(SimpleNamespace(), "summary text", kept=2, tokens=100, how="waited")
            self.assertIsInstance(run.messages[0]["content"], list)
            self.assertTrue(any(p.get("summary") for p in run.messages[0]["content"]))
            self.assertEqual(run.messages[-1], {"role": "user", "content": None})

            # 3. _extend_request when trailing user message has content=None
            run.messages = [{"role": "user", "content": None}]
            run._extend_request([{"type": "input_text", "text": "appended"}])
            self.assertEqual(run.messages[-1]["content"], [{"type": "input_text", "text": "appended"}])

    def test_sse_stream_parsers_handle_null_indices_and_null_content(self):
        # Chat Completions SSE with null tool_call index + null choices + null JSON chunk
        chat_lines = [
            b"data: null\n",
            b"\n",
            b'data: {"id": "c1", "choices": null}\n',
            b"\n",
            b'data: {"id": "c1", "choices": [{"delta": {"tool_calls": [{"index": null, "id": "call_0", "function": {"name": "a", "arguments": "{}"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c1", "choices": [{"delta": {"tool_calls": [{"index": 1, "id": "call_1", "function": {"name": "b", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        assembled = _read_sse(chat_lines)
        calls = assembled["choices"][0]["message"]["tool_calls"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["id"], "call_0")
        self.assertEqual(calls[1]["id"], "call_1")

        # [0, null]: explicit index 0 followed by null index with distinct ID must NOT merge into slot 0
        zero_then_null = [
            b'data: {"id": "c2", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "a", "arguments": "{}"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c2", "choices": [{"delta": {"tool_calls": [{"index": null, "id": "call_b", "function": {"name": "b", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        assembled_0_null = _read_sse(zero_then_null)
        calls_0_null = assembled_0_null["choices"][0]["message"]["tool_calls"]
        self.assertEqual(len(calls_0_null), 2)
        self.assertEqual(calls_0_null[0]["id"], "call_a")
        self.assertEqual(calls_0_null[0]["function"], {"name": "a", "arguments": "{}"})
        self.assertEqual(calls_0_null[1]["id"], "call_b")
        self.assertEqual(calls_0_null[1]["function"], {"name": "b", "arguments": "{}"})

        # [null, null] with distinct IDs and id-less argument continuations attach to their own calls
        null_then_null = [
            b'data: {"id": "c3", "choices": [{"delta": {"tool_calls": [{"index": null, "id": "call_a", "function": {"name": "a", "arguments": "{\\"x\\":"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c3", "choices": [{"delta": {"tool_calls": [{"index": null, "function": {"arguments": "1}"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c3", "choices": [{"delta": {"tool_calls": [{"index": null, "id": "call_b", "function": {"name": "b", "arguments": "{\\"y\\":"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c3", "choices": [{"delta": {"tool_calls": [{"index": null, "function": {"arguments": "2}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        assembled_null_null = _read_sse(null_then_null)
        calls_null_null = assembled_null_null["choices"][0]["message"]["tool_calls"]
        self.assertEqual(len(calls_null_null), 2)
        self.assertEqual(calls_null_null[0]["id"], "call_a")
        self.assertEqual(calls_null_null[0]["function"], {"name": "a", "arguments": '{"x":1}'})
        self.assertEqual(calls_null_null[1]["id"], "call_b")
        self.assertEqual(calls_null_null[1]["function"], {"name": "b", "arguments": '{"y":2}'})

        # [null, 0] and repeated explicit [0, 0] with distinct IDs must also stay separate
        null_then_zero = [
            b'data: {"id": "c4", "choices": [{"delta": {"tool_calls": [{"index": null, "id": "call_a", "function": {"name": "a", "arguments": "{}"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c4", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_b", "function": {"name": "b", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        calls_null_0 = _read_sse(null_then_zero)["choices"][0]["message"]["tool_calls"]
        self.assertEqual([(c["id"], c["function"]["name"], c["function"]["arguments"]) for c in calls_null_0], [
            ("call_a", "a", "{}"),
            ("call_b", "b", "{}"),
        ])

        duplicate_explicit_idx = [
            b'data: {"id": "c5", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "a", "arguments": "{\\"k\\":"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c5", "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c5", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_b", "function": {"name": "b", "arguments": "{\\"k\\":"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c5", "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "2}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        calls_dup_idx = _read_sse(duplicate_explicit_idx)["choices"][0]["message"]["tool_calls"]
        self.assertEqual([(c["id"], c["function"]["name"], c["function"]["arguments"]) for c in calls_dup_idx], [
            ("call_a", "a", '{"k":1}'),
            ("call_b", "b", '{"k":2}'),
        ])

        # [null, null] with repeated same ID merges into the same slot (no duplicate call)
        null_same_id = [
            b'data: {"id": "c6", "choices": [{"delta": {"tool_calls": [{"index": null, "id": "call_a", "function": {"name": "a", "arguments": "{\\"k\\":"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c6", "choices": [{"delta": {"tool_calls": [{"index": null, "id": "call_a", "function": {"arguments": "1}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        calls_same_id = _read_sse(null_same_id)["choices"][0]["message"]["tool_calls"]
        self.assertEqual([(c["id"], c["function"]["name"], c["function"]["arguments"]) for c in calls_same_id], [
            ("call_a", "a", '{"k":1}'),
        ])

        # [null, null] without IDs: distinct complete calls stay separate while split-name stream merges
        null_no_id_two_calls = [
            b'data: {"id": "c7", "choices": [{"delta": {"tool_calls": [{"index": null, "function": {"name": "a", "arguments": "{}"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c7", "choices": [{"delta": {"tool_calls": [{"index": null, "function": {"name": "b", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        calls_no_id_two = _read_sse(null_no_id_two_calls)["choices"][0]["message"]["tool_calls"]
        self.assertEqual([(c["function"]["name"], c["function"]["arguments"]) for c in calls_no_id_two], [
            ("a", "{}"),
            ("b", "{}"),
        ])

        null_no_id_split_name = [
            b'data: {"id": "c8", "choices": [{"delta": {"tool_calls": [{"index": null, "function": {"name": "get_", "arguments": ""}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "c8", "choices": [{"delta": {"tool_calls": [{"index": null, "function": {"name": "time", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        calls_split_name = _read_sse(null_no_id_split_name)["choices"][0]["message"]["tool_calls"]
        self.assertEqual([(c["function"]["name"], c["function"]["arguments"]) for c in calls_split_name], [
            ("get_time", "{}"),
        ])

        # Responses SSE with null content/summary on output_item.added
        resp_lines = [
            b"event: response.output_item.added\n",
            b'data: {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message", "role": "assistant", "content": null}}\n',
            b"\n",
            b"event: response.output_text.delta\n",
            b'data: {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "hi"}\n',
            b"\n",
            b"event: response.completed\n",
            b'data: {"type": "response.completed", "response": {"id": "r1", "status": "completed"}}\n',
            b"\n",
        ]
        resp = _read_responses_sse(resp_lines)
        self.assertEqual(resp["output"][0]["content"][0]["text"], "hi")

    def test_put_summary_synthesizes_clean_user_anchor_when_first_message_is_assistant_tool_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = _make_minimal_run(Path(tmp))
            # State left behind after Session.compact(): messages[0] is assistant(tool_calls)
            # followed by its paired role="tool" result.
            run.messages = [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "tc1", "type": "function", "function": {"name": "read", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "tc1", "name": "read", "content": "file body"},
                {"role": "assistant", "content": "after tool"},
                {"role": "user", "content": "latest question"},
            ]
            run._put_summary(SimpleNamespace(), "summary text", kept=1, tokens=100, how="waited")

            self.assertEqual(run.messages[0].get("role"), "user")
            self.assertNotIn("tool_calls", run.messages[0])
            self.assertNotIn("tool_call_id", run.messages[0])
            self.assertTrue(any(p.get("summary") for p in run.messages[0]["content"]))
            # Orphaned leading role="tool" message must be skipped so valid alternation holds.
            self.assertEqual(
                [(m.get("role"), m.get("content")) for m in run.messages[1:]],
                [("assistant", "after tool"), ("user", "latest question")],
            )

            # Edge case: only assistant(tool_calls) + tool pair present -> collapses to clean user summary alone.
            run.messages = [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "tc2", "type": "function", "function": {"name": "read", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "tc2", "name": "read", "content": "only result"},
            ]
            run._put_summary(SimpleNamespace(), "summary only", kept=1, tokens=50, how="waited")
            self.assertEqual(len(run.messages), 1)
            self.assertEqual(run.messages[0].get("role"), "user")
            self.assertNotIn("tool_calls", run.messages[0])

            # When messages[0] is already role="user" and kept points at an orphaned role="tool",
            # keep messages[0]'s user content and still skip the orphaned leading tool message.
            run.messages = [
                {"role": "user", "content": "initial prompt"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "tc3", "type": "function", "function": {"name": "read", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "tc3", "name": "read", "content": "orphan"},
                {"role": "assistant", "content": "next reply"},
            ]
            run._put_summary(SimpleNamespace(), "summary with user", kept=2, tokens=80, how="waited")
            self.assertEqual(run.messages[0].get("role"), "user")
            self.assertEqual(run.messages[0]["content"][0], {"type": "input_text", "text": "initial prompt"})
            self.assertEqual(run.messages[1], {"role": "assistant", "content": "next reply"})

    def test_sse_null_then_zero_with_empty_initial_arguments_does_not_collide(self):
        # Call 1: index=null, id="call_a", arguments="" ; Call 2: index=0, id=null, name="b", arguments="{}"
        null_id_then_zero_noid = [
            b'data: {"id": "e1", "choices": [{"delta": {"tool_calls": [{"index": null, "id": "call_a", "function": {"name": "a", "arguments": ""}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "e1", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": null, "function": {"name": "b", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        calls_1 = _read_sse(null_id_then_zero_noid)["choices"][0]["message"]["tool_calls"]
        self.assertEqual(
            [(c["id"], c["function"]["name"], c["function"]["arguments"]) for c in calls_1],
            [("call_a", "a", ""), ("", "b", "{}")],
        )

        # Call 1: index=null, id=null, name="a", arguments="" ; Call 2: index=0, id="call_b", name="b", arguments="{}"
        null_noid_then_zero_id = [
            b'data: {"id": "e2", "choices": [{"delta": {"tool_calls": [{"index": null, "id": null, "function": {"name": "a", "arguments": ""}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "e2", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_b", "function": {"name": "b", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        calls_2 = _read_sse(null_noid_then_zero_id)["choices"][0]["message"]["tool_calls"]
        self.assertEqual(
            [(c["id"], c["function"]["name"], c["function"]["arguments"]) for c in calls_2],
            [("", "a", ""), ("call_b", "b", "{}")],
        )

        # Subsequent id-less continuation with index=0 attaches to Call 2 (slot 1), not Call 1 (slot 0).
        null_then_zero_with_cont = [
            b'data: {"id": "e3", "choices": [{"delta": {"tool_calls": [{"index": null, "id": "call_a", "function": {"name": "a", "arguments": ""}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "e3", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": null, "function": {"name": "b", "arguments": "{\\"x\\":"}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "e3", "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        calls_3 = _read_sse(null_then_zero_with_cont)["choices"][0]["message"]["tool_calls"]
        self.assertEqual(
            [(c["id"], c["function"]["name"], c["function"]["arguments"]) for c in calls_3],
            [("call_a", "a", ""), ("", "b", '{"x":1}')],
        )

        # Explicit index=0 split-name streaming (without prior null-index slot) still merges normally.
        explicit_split_name = [
            b'data: {"id": "e4", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "get_", "arguments": ""}}]}, "finish_reason": null}]}\n',
            b"\n",
            b'data: {"id": "e4", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": null, "function": {"name": "time", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        calls_4 = _read_sse(explicit_split_name)["choices"][0]["message"]["tool_calls"]
        self.assertEqual(
            [(c["id"], c["function"]["name"], c["function"]["arguments"]) for c in calls_4],
            [("call_a", "get_time", "{}")],
        )

    def test_trace_context_summary_and_text_of_handle_none_and_malformed_parts(self):
        self.assertEqual(_text_of(None), [])
        self.assertEqual(_text_of(123), [])
        self.assertEqual(_text_of({"type": "text", "text": "not-a-list"}), [])
        self.assertEqual(
            _text_of([
                "raw string part",
                None,
                42,
                {"type": "text", "text": None},
                {"type": "input_text", "text": "hello"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAA"},
            ]),
            ["raw string part", "hello"],
        )

        rows = context_summary([
            {"role": "user", "content": None, "tool_calls": None},
            {"role": "user", "content": 123, "tool_calls": "not-a-list"},
            {
                "role": "user",
                "content": [
                    "str part",
                    None,
                    {"type": "text", "text": None},
                    {"type": "input_text", "text": "image omitted"},
                    {"type": "input_image", "image_url": "data:image/png;base64,AAA"},
                ],
            },
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    None,
                    "bad-call",
                    {"function": None},
                    {"function": "bad-fn"},
                    {"function": {"name": "read", "arguments": "{}"}},
                ],
            },
        ], system="sys prompt")

        self.assertEqual(rows[0]["role"], "system")
        self.assertEqual(rows[1], {"role": "user", "text": "", "chars": 0, "images": 0, "omitted": 0})
        self.assertEqual(rows[2], {"role": "user", "text": "", "chars": 0, "images": 0, "omitted": 0})
        self.assertEqual(
            rows[3],
            {
                "role": "user",
                "text": "str part image omitted",
                "chars": len("str part") + len("image omitted"),
                "images": 1,
                "omitted": 1,
            },
        )
        self.assertEqual(rows[4]["role"], "assistant")
        self.assertEqual(rows[4]["text"], "read(...)")
        self.assertEqual(rows[4]["chars"], 0)
        self.assertEqual(rows[4]["images"], 0)
        self.assertEqual(rows[4]["omitted"], 0)


if __name__ == "__main__":
    unittest.main()
