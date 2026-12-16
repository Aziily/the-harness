"""Regression and contract tests for automatic context compaction, model context-window
discovery, reactive HTTP 400 overflow recovery, failed-turn rollback, and autonomous wake
error backoff."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from harness import model_list, onboarding, providers
from harness.runtime.decision import loop as decisions
from harness.runtime.decision.messages import chunk_messages_by_tokens, clear_results
from harness.runtime.decision.model import (
    ChatModel,
    ChatReply,
    USAGE,
    is_context_overflow,
    parse_context_overflow_limit,
)
from harness.runtime.task.run import TaskRun


class ContextWindowDiscoveryTests(unittest.TestCase):
    def test_catalog_and_model_list_and_chat_model_propagate_context_window(self):
        payload = {
            "data": [
                {
                    "id": "deepseek/deepseek-v4.1-flash",
                    "name": "DeepSeek: DeepSeek V4.1 Flash",
                    "context_length": 1048576,
                    "architecture": {"input_modalities": ["text"]},
                },
                {
                    "id": "custom/with-top-provider",
                    "name": "Top Provider Window",
                    "top_provider": {"context_length": 262144},
                },
            ]
        }

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(payload).encode("utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch("harness.providers.open_url", return_value=FakeResp()):
                rows = providers.catalog(root, "openrouter", key="sk-or-test")
            by_id = {r["id"]: r for r in rows}
            self.assertEqual(by_id["deepseek/deepseek-v4.1-flash"]["context_window"], 1048576)
            self.assertEqual(by_id["custom/with-top-provider"]["context_window"], 262144)

            entry = model_list.entry({
                "provider": "openrouter",
                "model": "deepseek/deepseek-v4.1-flash",
                "context_window": 1048576,
            })
            self.assertEqual(entry["context_window"], 1048576)
            with self.assertRaises(ValueError):
                model_list.entry({"provider": "openrouter", "model": "x", "context_window": 0})
            with self.assertRaises(ValueError):
                model_list.entry({"provider": "openrouter", "model": "x", "context_window": True})

            role = providers.model_role(entry)
            self.assertEqual(role["context_window"], 1048576)

            def fake_transport(url, payload, headers, timeout):
                return {
                    "id": "resp-1",
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 10},
                }

            with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "sk-or-test"}):
                chat = ChatModel(role, transport=fake_transport)
            self.assertEqual(chat.context_window, 1048576)
            reply = chat.complete("sys", [{"role": "user", "content": "hi"}])
            self.assertEqual(reply.usage["context_window"], 1048576)

    def test_infer_context_window_parses_explicit_suffix_only(self):
        self.assertEqual(model_list.infer_context_window("claude-fable-5-2[1m]"), 1_000_000)
        self.assertEqual(model_list.infer_context_window("grok-4.7[context=256k,fast=true]"), 256_000)
        self.assertIsNone(model_list.infer_context_window("deepseek/deepseek-v4.1-flash"))


class OverflowDetectionAndOnboardingTests(unittest.TestCase):
    def test_parse_and_classify_context_overflow_errors(self):
        openrouter_err = (
            'Provider HTTP 400: {"error":{"message":"This endpoint\'s maximum context length is '
            '1048576 tokens. However, you requested about 1140409 tokens (1126750 of text input, '
            '5467 of tool input, 8192 in the output). Please reduce the length of the input"}}'
        )
        self.assertTrue(is_context_overflow(openrouter_err))
        self.assertEqual(parse_context_overflow_limit(openrouter_err), 1048576)

        anthropic_err = "Provider HTTP 400: prompt is too long: 215000 tokens > 200000 maximum"
        self.assertTrue(is_context_overflow(anthropic_err))
        self.assertEqual(parse_context_overflow_limit(anthropic_err), 200000)

        self.assertFalse(is_context_overflow("Provider HTTP 400: invalid tool_call_id"))

        prob = onboarding.refused(
            {"provider": "openrouter", "model": "deepseek/deepseek-v4.1-flash"},
            "OpenRouter",
            RuntimeError(openrouter_err),
        )
        self.assertEqual(prob.code, "context_too_long")
        self.assertIn("/compact", prob.fix)
        self.assertNotIn("key", prob.fix.lower())


class NativeToolPruningAndChunkingTests(unittest.TestCase):
    def test_clear_results_prunes_native_tool_messages_preserving_tool_call_id(self):
        big = "y" * 2000
        msgs = [
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "read", "content": big},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c2", "name": "read", "content": big},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c3", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c3", "name": "read", "content": big},
        ]
        replaced = clear_results(msgs, keep=2, cleared=decisions.CLEARED)
        self.assertEqual(replaced, 1)
        self.assertEqual(msgs[2]["content"], decisions.CLEARED)
        self.assertEqual(msgs[2]["tool_call_id"], "c1")
        self.assertEqual(msgs[4]["content"], big)
        self.assertEqual(msgs[6]["content"], big)

    def test_chunk_messages_by_tokens_clips_huge_single_message(self):
        huge = [{"role": "user", "content": "a" * 100_000}, {"role": "assistant", "content": "b" * 100_000}]
        chunks = chunk_messages_by_tokens(huge, max_tokens=5_000)
        self.assertGreaterEqual(len(chunks), 2)
        for ch in chunks:
            self.assertLessEqual(sum(len(m["content"]) for m in ch), 25_000)


class TaskRunCompactionAndRecoveryTests(unittest.TestCase):
    def test_default_compact_limit_share_fallback_and_zero_disable(self):
        run = TaskRun.__new__(TaskRun)
        run.config = SimpleNamespace(runtime={})
        run._context_window = 1_048_576
        self.assertEqual(run._compact_limit(), int(decisions.DEFAULT_COMPACT_AT_SHARE * 1_048_576))

        run._context_window = None
        self.assertEqual(run._compact_limit(), decisions.DEFAULT_COMPACT_AT_TOKENS)

        run.config = SimpleNamespace(runtime={"compact_at_tokens": 0})
        run._context_window = 1_048_576
        self.assertEqual(run._compact_limit(), 0)

    def test_overflow_http_400_recovers_transparently_and_learns_window(self):
        from test_units import Episode, Recording, program

        big = "print('z' * 4000)"

        class OverflowOnce(Recording):
            def __init__(self):
                super().__init__([program(big), program(big), "<finish>recovered</finish>"])
                self.overflowed = False

            def complete(self, system, messages):
                last_txt = str(messages[-1].get("content"))
                if "Please write a summary of the transcript." in last_txt:
                    return ChatReply(text="<summary>Compacted after overflow.</summary>", usage=dict(USAGE))
                # Trigger HTTP 400 on the 3rd main call before recovery.
                if not self.overflowed and len(self.requests) >= 2:
                    self.overflowed = True
                    self.requests.append(messages)
                    raise RuntimeError(
                        'Provider HTTP 400: {"error":{"message":"This endpoint\'s maximum context length '
                        'is 65536 tokens. However, you requested about 72000 tokens."}}'
                    )
                return super().complete(system, messages)

        chat = OverflowOnce()
        with Episode([], runtime={"compact_at_tokens": 10 ** 9}) as episode:
            episode.run.chat = episode.chat = chat
            summary = episode.end()
            compactions = episode.records("compaction")
            learned_window = episode.run._context_window
        self.assertEqual(summary["status"], "finished")
        self.assertEqual(learned_window, 65536)
        actions = [row["action"] for row in compactions]
        self.assertIn("overflow_detected", actions)
        self.assertIn("done", actions)
        done = next(row for row in compactions if row["action"] == "done")
        self.assertEqual(done["how"], "overflow_recovery")

    def test_restored_oversized_session_seeds_tokens_and_compacts_before_first_call(self):
        from harness.config.agent import TaskConfig
        from harness.runtime.execution.noenv import NoEnvironment

        class SummarizeThenFinish:
            model = "test-model"

            def __init__(self):
                self.calls = []

            def complete(self, system, messages, **kw):
                self.calls.append(messages)
                last = json.dumps(messages[-1], ensure_ascii=False)
                if "Please write a summary of the transcript." in last:
                    return ChatReply(text="<summary>Restored history compacted.</summary>", usage=dict(USAGE))
                return ChatReply(text="<finish>ok</finish>", usage=dict(USAGE))

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "events.jsonl").write_text("", encoding="utf-8")
            kept_messages = [{"role": "user", "content": "start"}]
            for i in range(12):
                kept_messages.append({"role": "assistant", "content": f"step {i} " + ("a" * 2000)})
                kept_messages.append({"role": "user", "content": [{"type": "input_text", "text": f"obs {i} " + ("b" * 2000)}]})
            restore = {
                "schema_version": 1,
                "messages": kept_messages,
                "said": ["start"],
                "facts": {},
                "units": [],
                "turns": 6,
                "replied": None,
                "summary": {},
                "guides": {},
            }
            config = TaskConfig(
                path=run_dir / "chat.toml", task="free", seeds=[0], embodiment="none",
                system_prompt="sys", base_prompt="sys", main={"model": "test-model"}, verifier={},
                runtime={"purpose": "optional", "reflex_method": "optional", "lazy_kernel": True,
                         "verifier": False, "isolation": False, "skills": [], "compact_at_tokens": 5000},
                environment={"endpoint": "http://127.0.0.1:1"}, max_model_calls=10, max_wall_seconds=60,
            )
            chat = SummarizeThenFinish()
            run = TaskRun(
                config, 0, run_dir, chat=chat, environment=NoEnvironment(),
                interactive=True, instruction="", restore=restore,
            )
            import threading

            ready_ev = threading.Event()
            done_ev = threading.Event()
            done_reason = []

            def on_trace(row):
                if row.get("event") == "state" and row.get("status") == "IDLE" and row.get("reason") in ("ready", "resumed"):
                    ready_ev.set()

            run.trace.subscribe(on_trace)
            run.on_turn_done = lambda reason, res: (done_reason.append(reason), done_ev.set())
            t = threading.Thread(target=run.run, daemon=True)
            t.start()
            self.assertTrue(ready_ev.wait(5))
            # _continue() must have seeded _context_tokens above compact_at_tokens before any call!
            self.assertGreater(run._context_tokens, 5000)
            run.tell("user", "continue please")
            self.assertTrue(done_ev.wait(10))
            run.close()
            t.join(5)
            self.assertEqual(done_reason[-1], "answer")
            # The very first call made after restore must be the compaction summary, not the huge raw history!
            self.assertIn("Please write a summary of the transcript.", json.dumps(chat.calls[0]))

    def test_failed_first_call_rolls_back_unsent_turn_message_preventing_snowball(self):
        from harness.config.agent import TaskConfig
        from harness.runtime.execution.noenv import NoEnvironment

        class AlwaysFail500:
            model = "test-model"

            def complete(self, system, messages, **kw):
                raise RuntimeError("Provider HTTP 500: internal server error")

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "events.jsonl").write_text("", encoding="utf-8")
            config = TaskConfig(
                path=run_dir / "chat.toml", task="free", seeds=[0], embodiment="none",
                system_prompt="sys", base_prompt="sys", main={"model": "test-model"}, verifier={},
                runtime={"purpose": "optional", "reflex_method": "optional", "lazy_kernel": True,
                         "verifier": False, "isolation": False, "skills": []},
                environment={"endpoint": "http://127.0.0.1:1"}, max_model_calls=10, max_wall_seconds=60,
            )
            restore = {
                "schema_version": 1,
                "messages": [
                    {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
                    {"role": "assistant", "content": "hi there"},
                ],
                "said": ["hello"],
                "facts": {},
                "units": [],
                "turns": 1,
                "replied": None,
                "summary": {},
                "guides": {},
            }
            run = TaskRun(
                config, 0, run_dir, chat=AlwaysFail500(), environment=NoEnvironment(),
                interactive=True, instruction="", restore=restore,
            )
            # Simulate three consecutive failed wakes; messages must not grow on each failure.
            import threading

            done_ev = threading.Event()
            ready_ev = threading.Event()

            def on_trace(row):
                if row.get("event") == "state" and row.get("status") == "IDLE" and row.get("reason") in ("ready", "resumed"):
                    ready_ev.set()

            run.trace.subscribe(on_trace)
            run.on_turn_done = lambda reason, res: done_ev.set()
            t = threading.Thread(target=run.run, daemon=True)
            t.start()
            self.assertTrue(ready_ev.wait(5))
            baseline_len = len(run.messages)
            baseline_chars = len(json.dumps(run.messages, ensure_ascii=False))
            run.turn_context = lambda: "Current time: now\n\nStable context\n\nNew information"
            for idx in range(3):
                done_ev.clear()
                run.send_message(f"autonomous wake #{idx} " + ("x" * 1000), sender="internal")
                self.assertTrue(done_ev.wait(5))
                self.assertEqual(run._last_turn_context_body, "")
            after_len = len(run.messages)
            after_chars = len(json.dumps(run.messages, ensure_ascii=False))
            run.close()
            t.join(5)
            self.assertEqual(after_len, baseline_len)
            self.assertEqual(after_chars, baseline_chars)

    def test_precomputed_compaction_succeeds_with_unlimited_wall_time(self):
        from test_units import Episode, Recording, program, texts

        big = "print('x' * 3000)"

        class UnlimitedSummarizing(Recording):
            def __init__(self):
                super().__init__([program(big), program(big), program(big), program(big), "<finish>done</finish>"])
                self.summaries = ["<summary>Compacted with no wall limit.</summary>"]

            def complete(self, system, messages):
                if "Please write a summary of the transcript." in texts(messages[-1]):
                    return ChatReply(text=self.summaries.pop(0), usage=dict(USAGE))
                return super().complete(system, messages)

        chat = UnlimitedSummarizing()
        with Episode([], runtime={"compact_arm_tokens": 1, "compact_at_tokens": 2400}) as episode:
            # Interactive / resident conversations run with unlimited wall time (seconds_left() -> None).
            episode.run.config.max_wall_seconds = None
            episode.run.chat = episode.chat = chat
            summary = episode.end()
            compactions = episode.records("compaction")
            errors = episode.records("error")
        self.assertEqual(errors, [])
        self.assertEqual(summary["status"], "finished")
        self.assertEqual(
            [(row["action"], row.get("how")) for row in compactions],
            [("asked_ahead", None), ("done", "ahead")],
        )

    def test_cancel_unblocks_in_flight_precomputed_compaction_without_deadline(self):
        import threading
        from harness.config.agent import TaskConfig
        from harness.runtime.execution.noenv import NoEnvironment

        summary_started = threading.Event()
        summary_release = threading.Event()

        class BlockingSummaryChat:
            model = "test-model"

            def __init__(self):
                self.main_calls = 0
                self.summary_calls = 0

            def complete(self, system, messages, **kw):
                last = json.dumps(messages[-1], ensure_ascii=False)
                if "Please write a summary of the transcript." in last:
                    self.summary_calls += 1
                    summary_started.set()
                    summary_release.wait(10)
                    return ChatReply(text="<summary>late</summary>", usage=dict(USAGE))
                self.main_calls += 1
                return ChatReply(text="reply " + ("x" * 200), usage=dict(USAGE))

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "events.jsonl").write_text("", encoding="utf-8")
            kept_messages = [{"role": "user", "content": "start"}]
            for i in range(6):
                kept_messages.append({"role": "assistant", "content": f"step {i} " + ("a" * 800)})
                kept_messages.append({"role": "user", "content": [{"type": "input_text", "text": f"obs {i} " + ("b" * 800)}]})
            restore = {
                "schema_version": 1,
                "messages": kept_messages,
                "said": ["start"],
                "facts": {},
                "units": [],
                "turns": 3,
                "replied": None,
                "summary": {},
                "guides": {},
            }
            config = TaskConfig(
                path=run_dir / "chat.toml", task="free", seeds=[0], embodiment="none",
                system_prompt="sys", base_prompt="sys", main={"model": "test-model"}, verifier={},
                runtime={"purpose": "optional", "reflex_method": "optional", "lazy_kernel": True,
                         "verifier": False, "isolation": False, "skills": [],
                         "compact_arm_tokens": 100, "compact_at_tokens": 2000},
                environment={"endpoint": "http://127.0.0.1:1"}, max_model_calls=10, max_wall_seconds=0,
            )
            chat = BlockingSummaryChat()
            run = TaskRun(
                config, 0, run_dir, chat=chat, environment=NoEnvironment(),
                interactive=True, instruction="", restore=restore,
            )
            ready_ev = threading.Event()
            done_ev = threading.Event()
            reasons = []

            def on_trace(row):
                if row.get("event") == "state" and row.get("status") == "IDLE" and row.get("reason") in ("ready", "resumed"):
                    ready_ev.set()

            run.trace.subscribe(on_trace)
            run.on_turn_done = lambda reason, res: (reasons.append(reason), done_ev.set())
            t = threading.Thread(target=run.run, daemon=True)
            t.start()
            try:
                self.assertTrue(ready_ev.wait(5))
                # Pre-arm a background compaction with deadline=None, then push context past the limit.
                run._context_tokens = 500
                run._precompute_if_due(2000)
                self.assertTrue(summary_started.wait(5))
                self.assertIsNone(run._precomputed["thought"].deadline)
                run._context_tokens = 2500
                run.tell("user", "go")
                # Give _compact_if_due a moment to enter ahead["thought"].back(None), then cancel.
                import time
                time.sleep(0.15)
                run.cancel()
                self.assertTrue(done_ev.wait(3), "cancel() must unblock waiting on unlimited precomputed compaction")
                self.assertEqual(reasons[-1], "interrupted")
                self.assertEqual(chat.summary_calls, 1)
                self.assertEqual(chat.main_calls, 0)
            finally:
                summary_release.set()
                run.close()
                t.join(5)


class SessionCompactAndWakeBackoffTests(unittest.TestCase):
    def test_session_compact_preserves_tool_pairs_and_chunks_oversized_history(self):
        from harness_agent.runtime.session import Session
        from harness_agent.memory.state import Identity

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "agents"
            identity = Identity("one", root=root)
            calls = []

            class ChunkingChat:
                model = "test-model"
                context_window = 20_000

                def complete(self, system, messages, **options):
                    calls.append(messages)
                    return ChatReply(text=f"Chunk summary #{len(calls)}.", usage=dict(USAGE))

            session = Session(identity, ChunkingChat())
            try:
                # Build oversized history ending in an assistant(tool_calls) + tool pair
                msgs = [{"role": "user", "content": "goal"}]
                for i in range(10):
                    msgs.append({"role": "assistant", "content": f"work {i} " + ("a" * 8000)})
                    msgs.append({"role": "user", "content": f"reply {i} " + ("b" * 8000)})
                msgs.append({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "tc_last", "type": "function", "function": {"name": "read", "arguments": "{}"}}],
                })
                msgs.append({"role": "tool", "tool_call_id": "tc_last", "name": "read", "content": "file body"})
                msgs.append({"role": "assistant", "content": "done reading"})

                # Save as conversation.json and compact without live TaskRun
                session.run_dir.mkdir(parents=True, exist_ok=True)
                (session.run_dir / "conversation.json").write_text(
                    json.dumps({"schema_version": 1, "messages": msgs}), encoding="utf-8"
                )
                done = session.compact("keep tool results")
                self.assertTrue(done["compacted"])
                # Oversized prefix (> 55% of 20k window) must have been summarized in multiple bounded chunks.
                self.assertGreaterEqual(len(calls), 2)
                kept = json.loads((session.run_dir / "conversation.json").read_text(encoding="utf-8"))
                # Kept tail must NEVER begin on an orphaned role == "tool" message!
                self.assertNotEqual(kept["messages"][0].get("role"), "tool")
                self.assertEqual(kept["messages"][0].get("role"), "assistant")
                self.assertTrue(kept["messages"][0].get("tool_calls"))
            finally:
                session.close()

    def test_life_work_applies_exponential_backoff_on_failed_autonomous_wakes(self):
        from harness_agent.runtime.life import Job, Life, MAIN
        from harness_agent.memory.state import Identity

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "agents"
            identity = Identity("one", root=root)
            now = [1_700_000_000.0]

            class FailingChat:
                model = "test-model"

                def complete(self, system, messages, **kw):
                    raise RuntimeError("Provider HTTP 400: maximum context length is 1000 tokens")

            life = Life(identity, model=lambda name=None: FailingChat(), clock=lambda: now[0])
            try:
                # Run _work deterministically for one job at a time without spawning threads
                with mock.patch.object(life, "_run", side_effect=RuntimeError("boom")):
                    j1 = Job("wake", MAIN, id="w1", whose="own", why=["open quiet time"], node="active_idle")
                    with mock.patch.object(life, "_next", side_effect=[j1, None]):
                        life._work(MAIN)
                    self.assertEqual(life._error_wake_streak, 1)
                    self.assertEqual(life._fault_backoff_until, 1_700_000_060.0)
                    self.assertTrue(life._view(now=1_700_000_020.0)["facts"]["fault_backoff_active"])
                    self.assertFalse(life._view(now=1_700_000_020.0)["facts"]["idle_backoff_ok"])

                    now[0] = 1_700_000_070.0
                    j2 = Job("wake", MAIN, id="w2", whose="own", why=["open quiet time"], node="active_idle")
                    with mock.patch.object(life, "_next", side_effect=[j2, None]):
                        life._work(MAIN)
                    self.assertEqual(life._error_wake_streak, 2)
                    self.assertEqual(life._fault_backoff_until, 1_700_000_190.0)

                # A subsequent successful turn resets _error_wake_streak
                with mock.patch.object(life, "_run", return_value={"answer": "ok", "chat": MAIN}):
                    j3 = Job("owner", MAIN, id="o1", text="hi")
                    with mock.patch.object(life, "_next", side_effect=[j3, None]):
                        life._work(MAIN)
                    self.assertEqual(life._error_wake_streak, 0)
            finally:
                life.chats.close()


class CompactionKvCacheAndThoughtWrapperTests(unittest.TestCase):
    def test_precompute_and_compact_now_preserve_system_extra_tools_and_reasoning_prefix(self):
        import threading

        class CapturingWrappedChat:
            model = "deepseek/deepseek-v4.1-flash-1017"
            uses_native_tools = True
            streams_text = False

            def __init__(self):
                self.calls = []

            def complete(self, system, messages, **options):
                self.calls.append({"system": system, "messages": messages, "options": dict(options)})
                return ChatReply(text="<summary>Compacted state.</summary>", usage=dict(USAGE))

        chat = CapturingWrappedChat()
        run = TaskRun.__new__(TaskRun)
        run.config = SimpleNamespace(
            system_prompt="Base workspace system prompt.",
            runtime={"mode": "program", "compact_arm_tokens": 50_000},
            max_wall_seconds=0.0,
            max_cost_usd=None,
        )
        run.chat = chat
        run.parent = None
        run.account = None
        run.identity = None
        run.system_extra = lambda: "Resident persona header."
        run._frozen_system_extra = None
        run.host_tools = {}
        run.allow_native_python = True
        run.shared_room = False
        run.authority = "owner"
        run._images = False
        run._turn_began = None
        run._waited = 0.0
        run._revision = 3
        run._condition = threading.Condition()
        run._context_tokens = 80_000
        run._compact_failures = 0
        run._precomputed = None
        run._turn_msg_start = 2
        run._said = ["solve the task"]
        run.interactive = True
        run._guides_read = {}
        run._recorded = 0
        run._recorded_last = None
        run._replaces = 0
        run._logged = 0
        run._turn_compacted = False
        run._reflex_told = {}
        run._learning_told = None
        run._last_turn_context = ""
        run._last_turn_context_body = "before compaction"
        run._last_turn_clock = ""
        run._pre_turn_context = None
        run._instructions_told = set()
        run.summary = {"model_calls": 5, "agent_seconds": 0.0, "cost_usd": 0.0}
        run.agents_usage = {"cost_usd": 0.0}
        run.charge_up = lambda: None
        run._save = lambda: None
        run._record = lambda: None
        run.trace = SimpleNamespace(emit=lambda *a, **kw: None)
        run.directory = Path(tempfile.gettempdir())
        run.messages = [
            {"role": "user", "content": "initial task " + ("x" * 20_000)},
            {
                "role": "assistant",
                "content": "prior turn answer",
                "reasoning_details": [{"type": "reasoning.text", "index": 0, "text": "old reasoning"}],
            },
            {"role": "user", "content": "follow-up " + ("y" * 20_000)},
            {
                "role": "assistant",
                "content": "current turn work",
                "reasoning_details": [{"type": "reasoning.text", "index": 0, "text": "intra-turn reasoning"}],
            },
            {"role": "user", "content": "latest tool feedback " + ("z" * 20_000)},
        ]

        # 1. Precomputed background compaction (_precompute_if_due)
        run._precompute_if_due(limit=100_000)
        self.assertIsNotNone(run._precomputed)
        ahead_thought = run._precomputed["thought"]
        self.assertTrue(ahead_thought.back(5.0), "compaction-ahead thread did not finish")
        self.assertIsNone(ahead_thought.error)
        self.assertEqual(len(chat.calls), 1)
        pre_call = chat.calls[0]
        self.assertEqual(pre_call["system"], "Resident persona header.\n\nBase workspace system prompt.")
        self.assertIsNotNone(pre_call["options"].get("cancellation"))
        self.assertTrue(pre_call["options"].get("tools"), "compaction-ahead must send active native tools for KV cache")
        # Prior-turn reasoning stripped; intra-turn reasoning kept (identical to main _think())
        self.assertNotIn("reasoning_details", pre_call["messages"][1])
        self.assertIn("reasoning_details", pre_call["messages"][3])

        # 2. Synchronous compaction (_compact_now -> _ask_role)
        submitted = []

        class ImmediateQueue:
            def submit(self, thought):
                submitted.append(thought)
                thought.reply = thought.complete()
                thought.ready.set()

        run._thoughts = ImmediateQueue()
        run._cancelled_origins = set()
        run._compact_now(loop=SimpleNamespace())
        self.assertEqual(run._last_turn_context_body, "")
        self.assertEqual(len(chat.calls), 2)
        sync_call = chat.calls[1]
        self.assertEqual(sync_call["system"], "Resident persona header.\n\nBase workspace system prompt.")
        self.assertIsNotNone(sync_call["options"].get("cancellation"))
        self.assertEqual(sync_call["options"].get("tools"), pre_call["options"].get("tools"))
        self.assertNotIn("reasoning_details", sync_call["messages"][1])
        self.assertIn("reasoning_details", sync_call["messages"][3])

    def test_thought_complete_forwards_cancellation_and_tools_to_wrapped_chat_models(self):
        from harness.runtime.decision.thoughts import Thought

        tools = [{"type": "function", "function": {"name": "python", "parameters": {"type": "object"}}}]

        class ExplicitWrapper:
            def __init__(self):
                self.seen = None

            def complete(self, system, messages, *, cancellation=None, tools=None):
                self.seen = (cancellation, tools)
                return ChatReply(text="ok", usage=dict(USAGE))

        class KwargsWrapper:
            def __init__(self):
                self.seen = None

            def complete(self, system, messages, **kwargs):
                self.seen = (kwargs.get("cancellation"), kwargs.get("tools"))
                return ChatReply(text="ok", usage=dict(USAGE))

        class MinimalFakeChat:
            def __init__(self):
                self.called = False

            def complete(self, system, messages):
                self.called = True
                return ChatReply(text="ok", usage=dict(USAGE))

        w1 = ExplicitWrapper()
        t1 = Thought("compaction", "compact", w1, "sys", [{"role": "user", "content": "hi"}], timeout=10, tools=tools)
        t1.complete()
        self.assertIs(w1.seen[0], t1.cancellation)
        self.assertEqual(w1.seen[1], tools)

        w2 = KwargsWrapper()
        t2 = Thought("compaction", "compact", w2, "sys", [{"role": "user", "content": "hi"}], timeout=10, tools=tools)
        t2.complete()
        self.assertIs(w2.seen[0], t2.cancellation)
        self.assertEqual(w2.seen[1], tools)

        w3 = MinimalFakeChat()
        t3 = Thought("compaction", "compact", w3, "sys", [{"role": "user", "content": "hi"}], timeout=10, tools=tools)
        t3.complete()
        self.assertTrue(w3.called)


if __name__ == "__main__":
    unittest.main()
