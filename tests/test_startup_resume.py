"""Regression and contract tests for default-ON autostart and startup auto-resume."""
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import threading
import time
from unittest import TestCase, mock

import helpers  # noqa: F401  (source paths)

from harness import settings
from harness.core.http import Preempted
from harness.host import login
from harness.runtime.decision.model import ChatReply
from harness_agent.runtime.life import Life, MAX_AUTO_RESUME_ATTEMPTS
from harness_agent.memory.state import Identity, save as state_save


def wait_for(predicate, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class StartupResumeTests(TestCase):
    def test_calendar_result_after_graceful_restart(self):
        self._check_calendar_restart(crashed=False)

    def test_calendar_result_after_restart_from_started_queue(self):
        self._check_calendar_restart(crashed=True)

    def _check_calendar_restart(self, *, crashed):
        from harness_agent.memory.state import read

        with tempfile.TemporaryDirectory() as tmp:
            identity = Identity("calendar-restart", root=tmp)
            due = time.mktime((2026, 12, 1, 9, 0, 0, 0, 0, -1))
            now = [due - 60]
            entered = threading.Event()

            class BlockingModel:
                def complete(self, system, messages, cancellation=None, **kwargs):
                    entered.set()
                    if not cancellation.event.wait(10):
                        raise AssertionError("calendar turn did not receive shutdown")
                    raise Preempted()

            # The loop looks at time only when this test ticks it explicitly.
            with mock.patch("harness_agent.runtime.life.Life._loop_look", lambda self: None):
                first = Life(identity, model=BlockingModel, clock=lambda: now[0])
                first.start()
                try:
                    entry = first.calendar.add("Morning report", due, repeat="daily", by="agent")
                    other = first.calendar.add("Other plan", due + 3600, by="agent")
                    now[0] = due + 5
                    first._tick()
                    self.assertTrue(entered.wait(10))
                    running = read(first.state_path, {})
                    self.assertTrue(any(r.get("started") for r in running["queue"]))
                finally:
                    first.close()
                if crashed:
                    # Reopen the durable queue captured while the model was still running.
                    state_save(first.state_path, running)

                class ResumingModel:
                    def complete(self, system, messages, **kwargs):
                        return ChatReply(text="<done>finished after restart</done>", usage={})

                now[0] = due + 86400 + 5
                restored = Life(identity, model=ResumingModel, clock=lambda: now[0])
                restored.start()
                try:
                    self.assertTrue(wait_for(lambda: any(
                        r["event"] == "done" and r.get("note") == "finished after restart"
                        for r in restored.chats.read("main")) and not restored.busy))
                    rows = restored.calendar.week(due, now[0] + 60)["entries"]
                    self.assertEqual([(r["outcome"], r.get("completed_at")) for r in rows
                                      if r["id"] == entry["id"]],
                                     [("finished after restart", now[0]), (None, None)])
                    self.assertEqual([r["outcome"] for r in rows if r["id"] == other["id"]], [None])
                finally:
                    restored.close()

    def test_defaults_and_cross_frontend_page_placement(self):
        described = settings.described()
        self.assertIs(described["agent"]["autostart"]["default"], True)
        self.assertIs(described["agent"]["auto_resume"]["default"], True)
        self.assertEqual(settings.page_of("agent", "autostart"), "general")
        self.assertEqual(settings.page_of("agent", "auto_resume"), "general")
        self.assertTrue(described["agent"]["auto_resume"]["title"]["zh"])
        self.assertTrue(described["agent"]["auto_resume"]["about"]["zh"])

    def test_restart_resolves_stale_approval_cards_in_main_and_requesting_chat(self):
        # Include a previous-version cancellation and a partially written cancellation.
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            identity = Identity("approval-restart", root=tmp)
            first = Life(identity, orient_on_start=False)
            cleanup.callback(first.chats.close)
            other = first.chats.new("Fixture project")
            requests = []
            reason = "the host restarted while it waited"
            for req_id, state in [("apr_active", "waiting"), ("apr_old", "cancelled")]:
                item = {"id": req_id, "what": "Save fixture note", "chat": other, "state": state}
                requests.append({**item, **({"reason": reason} if state == "cancelled" else {})})
                for chat in ("main", other):
                    first.chats.record(chat, "approval", id=req_id, what=item["what"], state="waiting")
            first.chats.record("main", "approval", id="apr_old", state="cancelled", reason=reason)
            state_save(first.approvals.path, {"requests": requests})

            for boot in range(2):
                restored = Life(identity, orient_on_start=False)
                cleanup.callback(restored.chats.close)
                self.assertEqual(restored.approvals.pending(), [])
                for chat in ("main", other):
                    for item in requests:
                        with self.subTest(boot=boot, chat=chat, request=item["id"]):
                            states = [r["state"] for r in restored.chats.read(chat)
                                      if r["event"] == "approval" and r.get("id") == item["id"]]
                            self.assertEqual(states, ["waiting", "cancelled"])

    def test_restart_drops_obsolete_approval_reminders_from_waiting_events(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            identity = Identity("approval-events", root=tmp)
            life = Life(identity, orient_on_start=False)
            cleanup.callback(life.chats.close)
            approval = {"kind": "approval.waiting", "place": None, "data": {"id": "apr_dropped"}}
            other = {"kind": "fixture.ready", "place": None, "data": {}}
            state_save(life.state_path, {"waiting": {"main": [approval, other]}})
            reopened = Life(identity, orient_on_start=False)
            cleanup.callback(reopened.chats.close)
            self.assertEqual(reopened.waiting["main"], [other])

    def test_explicit_autostart_choice_writes_default_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"HARNESS_DATA": tmp}), \
                    mock.patch.object(login, "uninstall"), \
                    mock.patch.object(login, "install"):
                login.autostart(False)
                marker = Path(tmp) / "host" / "shell-autostart-default"
                self.assertTrue(marker.is_file(), "turning autostart off must record shell-autostart-default marker")

    def test_graceful_shutdown_auto_resumes_on_next_start_without_duplicate_user(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        identity = Identity("default", root=tmp.name)

        entered = threading.Event()

        class BlockingModel:
            def complete(self, system, messages, on_text=None, cancellation=None, **kwargs):
                entered.set()
                while cancellation is not None and not cancellation.event.wait(0.05):
                    pass
                raise Preempted()

        life1 = Life(identity, model=lambda *a, **k: BlockingModel())
        life1.start()
        life1.say("main", "finish the migration script", wait=False)
        self.assertTrue(entered.wait(10.0))
        life1.close()

        resumed_seen = []

        class ResumingModel:
            def complete(self, system, messages, **kwargs):
                resumed_seen.append(messages)
                return ChatReply(text="Resumed and finished the migration script.", usage={})

        life2 = Life(identity, model=lambda *a, **k: ResumingModel())
        life2.start()
        self.addCleanup(life2.close)
        self.assertTrue(
            wait_for(lambda: any(r.get("event") == "reply" and "Resumed and finished" in r.get("text", "")
                                 for r in life2.chats.read("main")), timeout=20.0),
            "Life.start() should auto-resume the turn interrupted by Life.close()",
        )
        rows = life2.chats.read("main")
        user_rows = [r for r in rows if r.get("event") == "user"]
        self.assertEqual(len(user_rows), 1, "Auto-resume must not emit a duplicate user bubble")
        woken_rows = [r for r in rows if r.get("event") == "woken"]
        self.assertTrue(any("resumed_after_restart" in (r.get("why") or []) for r in woken_rows))
        self.assertTrue(resumed_seen and any("resumed_after_restart" in str(m) for m in resumed_seen[0]))
        self.assertFalse(any("You were woken autonomously" in str(m) for m in resumed_seen[0]),
                         "Restart-resume of owner work must not inject the hands-off autonomous wake preamble")

    def test_hard_crash_auto_resumes_and_respects_opt_out_and_crash_loop_cap(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        identity = Identity("default", root=tmp.name)

        # 1. Opt-out: agent.auto_resume = False does NOT auto-resume on boot.
        with tempfile.TemporaryDirectory() as data_tmp:
            with mock.patch.dict(os.environ, {"HARNESS_DATA": data_tmp}):
                settings.Settings(Path(data_tmp)).update({"agent": {"auto_resume": False}})
                state_save(identity.directory / "life-state.json", {
                    "paused": False, "paused_own": False, "day": "2026-12-01", "asleep_since": None, "held": [],
                    "queue": [{"id": "j1", "kind": "owner", "chat": "main", "text": "build report", "started": True}],
                    "waiting": {},
                })
                calls = []

                class CountingModel:
                    def complete(self, system, messages, **kwargs):
                        calls.append(messages)
                        return ChatReply(text="should not run", usage={})

                life_off = Life(identity, model=lambda *a, **k: CountingModel())
                life_off.start()
                time.sleep(0.3)
                life_off.close()
                self.assertEqual(calls, [], "auto_resume=False must not auto-resume on boot")

        # 2. Crash-loop cap: auto_resume_attempt >= MAX_AUTO_RESUME_ATTEMPTS stops auto-resuming.
        with tempfile.TemporaryDirectory() as data_tmp:
            with mock.patch.dict(os.environ, {"HARNESS_DATA": data_tmp}):
                state_save(identity.directory / "life-state.json", {
                    "paused": False, "paused_own": False, "day": "2026-12-01", "asleep_since": None, "held": [],
                    "queue": [{
                        "id": "j-loop", "kind": "wake", "chat": "main", "whose": "owner",
                        "why": ["resumed_after_restart"], "auto_resume_attempt": MAX_AUTO_RESUME_ATTEMPTS,
                        "started": True,
                    }],
                    "waiting": {},
                })
                calls = []

                class CountingModel:
                    def complete(self, system, messages, **kwargs):
                        calls.append(messages)
                        return ChatReply(text="should not loop", usage={})

                life_cap = Life(identity, model=lambda *a, **k: CountingModel())
                life_cap.start()
                time.sleep(0.3)
                life_cap.close()
                self.assertEqual(calls, [], "crash-loop cap must stop auto-resume after MAX_AUTO_RESUME_ATTEMPTS")

    def test_user_stopped_turn_is_never_auto_resumed_after_restart(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        identity = Identity("default", root=tmp.name)

        entered = threading.Event()

        class BlockingModel:
            def complete(self, system, messages, on_text=None, cancellation=None, **kwargs):
                entered.set()
                while cancellation is not None and not cancellation.event.wait(0.05):
                    pass
                raise Preempted()

        life1 = Life(identity, model=lambda *a, **k: BlockingModel())
        life1.start()
        life1.say("main", "long task", wait=False)
        self.assertTrue(entered.wait(10.0))
        life1.stop("main")
        self.assertTrue(wait_for(lambda: "main" not in life1.busy))
        life1.close()

        calls = []

        class CountingModel:
            def complete(self, system, messages, **kwargs):
                calls.append(messages)
                return ChatReply(text="should not run", usage={})

        life2 = Life(identity, model=lambda *a, **k: CountingModel())
        life2.start()
        time.sleep(0.3)
        life2.close()
        self.assertEqual(calls, [], "Manually stopped turn must never auto-resume on restart")
