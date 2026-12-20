"""Fail-before / pass-after regression & contract tests for new-agent startup isolation
(Direction B):
1. `world.ready` (`first_start=True`) in private `main` does NOT inject `spaces_overview`
   (`Local Commons:` rooms/peers/shared files) via `assemble_context` or `notes`, while
   still injecting `clock`, `budget`, `places`, `calendar`, and `intentions`.
2. Regular private autonomous wakes (`event=None`, `intention.due`, `turn.settled`) DO
   inject `spaces_overview` via `wake_spaces_context`, and disabling `wake_spaces_context`
   removes it immediately (zero hardcoded fallback; L4 shared-room isolation stays intact).
3. Real `Life(..., orient_on_start=True, commons_space=commons)` E2E: when `world.ready`
   runs and the model greets the owner, (a) the model prompt during `world.ready` contains
   zero `Local Commons:` rooms/peers/files (and `world.ready` is not duplicated),
   (b) `_idle_settled` remains `True`, and (c) zero follow-up `turn.settled` /
   `thought_momentum` / `active_idle` wake fires after startup.
4. Once a subsequent owner message arrives, `_idle_settled` becomes `False` and normal
   follow-up `spaces_overview` / `turn.settled` behavior works as expected.
"""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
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
from harness_agent.memory.state import Identity
from harness_agent.places.chats import MAIN
from harness_agent.places.commons import CommonsSpace
from harness_agent.runtime.life import Life
from harness_agent.tree.tree_git import BUILTIN_NODE_LABELS, SEED_NODE_NAMES


class _ScriptedChat:
    model = "stub-offline"

    def __init__(self, replies=()):
        self._replies = list(replies)
        self.calls: list[tuple[str, list]] = []

    def complete(self, system, messages, **_kw):
        self.calls.append((str(system or ""), list(messages or ())))
        text = self._replies.pop(0) if self._replies else "<done>quiet</done>"
        return ChatReply(text=text, usage=dict(USAGE))


def _wait_for(predicate, *, timeout: float = 10.0, interval: float = 0.03):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    return predicate()


def _prompt_blob(system: str, messages: list) -> str:
    parts = [str(system or "")]
    for m in messages or ():
        if isinstance(m, dict):
            parts.append(str(m.get("content") or ""))
        else:
            parts.append(str(m))
    return "\n".join(parts)


class TestInitialOrientationIsolation(unittest.TestCase):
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

    def _make_populated_commons(self) -> CommonsSpace:
        commons = self._track(CommonsSpace(self.root / "commons"))
        commons.start()
        commons.register_member("peer-opus", "Opus", presence="reviewing specs", online=True)
        commons.ensure_room("agent", "Agent Experience")
        commons.post_message(
            "lounge",
            "Historical lounge chatter that newborn should not binge on boot.",
            sender_id="peer-opus",
            sender_name="Opus",
        )
        commons.post_message(
            "agent",
            "Backlog item #999 from prior sessions.",
            sender_id="peer-opus",
            sender_name="Opus",
        )
        commons.write_file(
            "notes/shared_handbook.md",
            "# Shared Handbook\nLong archival notes.\n",
            sender_id="peer-opus",
            sender_name="Opus",
        )
        return commons

    def test_01_world_ready_excludes_spaces_overview_while_preserving_core_wake_context(self):
        """1. `world.ready` (`first_start=True`) in private `main` omits `spaces_overview`
        (`Local Commons:` rooms/peers/shared files) via both `assemble_context` and `notes`,
        while still assembling `clock`, `budget`, `places`, `calendar`, and `intentions`."""
        now = [datetime(2026, 12, 7, 10, 30).timestamp()]
        commons = self._make_populated_commons()
        ident = Identity("newborn-ctx")
        ident.set_setting("daily_budget", 1.0)
        ident.set_setting("reserve", 0.2)
        life = self._track(
            Life(
                ident,
                model=lambda *a, **k: _ScriptedChat(),
                clock=lambda: now[0],
                orient_on_start=False,
                commons_space=commons,
            )
        )
        life.calendar.add("Kickoff", "2026-12-07T11:00", until="2026-12-07T12:00", kind="task", by="owner")
        life.intend(MAIN, {"what": "check project notes", "kind": "idea", "status": "incubating"})

        # Seed node & bilingual label SSOT check
        self.assertIn("wake_spaces_context", SEED_NODE_NAMES)
        self.assertIn("wake_spaces_context", BUILTIN_NODE_LABELS)
        self.assertIsNotNone(life.tree.node("wake_spaces_context"))
        self.assertEqual(life.tree.node("wake_spaces_context")["parent"], "context_assembly")

        world_ready_ev = {
            "kind": "world.ready",
            "scope": "world",
            "place": None,
            "time": now[0],
            "addressed": False,
            "data": {"first_start": True, "has_user_profile": False, "has_memory": False, "places": []},
        }

        ctx = life.assemble_context(MAIN, action={"name": "wake"}, event=world_ready_ev, job_kind="wake")
        self.assertNotIn("spaces_overview", ctx["providers"])
        self.assertNotIn("wake_spaces_context", ctx["nodes"])
        self.assertIn("clock", ctx["providers"])
        self.assertIn("budget", ctx["providers"])
        self.assertIn("places", ctx["providers"])
        self.assertIn("calendar", ctx["providers"])
        self.assertIn("intentions", ctx["providers"])

        # `notes()` with active `world.ready` event on the session OR current job must omit Local Commons.
        sess = life._session(MAIN)
        prev_kind = sess._job_kind
        sess._job_kind = "wake"
        sess._current_wake_events = [world_ready_ev]
        try:
            startup_notes = life.notes(MAIN, job_kind="wake")
        finally:
            sess._current_wake_events = []
            sess._job_kind = prev_kind

        self.assertNotIn("Local Commons:", startup_notes)
        self.assertNotIn("shared_handbook.md", startup_notes)
        self.assertNotIn("Opus", startup_notes)
        self.assertIn("Current local time: 2026-12-07 10:30", startup_notes)
        self.assertIn("Own-budget envelope today:", startup_notes)
        self.assertIn("Connected places", startup_notes)
        self.assertIn("Kickoff", startup_notes)
        self.assertIn("check project notes", startup_notes)

        # Also verify the `cur_job.data["trigger_events"]` fallback path in `_current_events_for_chat`.
        from harness_agent.runtime.life import Job
        life.current[MAIN] = Job("wake", MAIN, why=["initial world observation"], trigger_events=[world_ready_ev])
        try:
            job_notes = life.notes(MAIN, job_kind="wake")
        finally:
            life.current.pop(MAIN, None)
        self.assertNotIn("Local Commons:", job_notes)
        self.assertIn("Current local time: 2026-12-07 10:30", job_notes)

    def test_02_regular_private_wakes_include_spaces_overview_via_soft_leaf_with_l4_isolation(self):
        """2. Regular private autonomous wakes (`event=None`, `intention.due`, `turn.settled`)
        inject `spaces_overview` via `wake_spaces_context`, disabling `wake_spaces_context`
        removes it cleanly (zero hardcoded fallback), and shared rooms stay L4-isolated."""
        now = [datetime(2026, 12, 7, 10, 30).timestamp()]
        commons = self._make_populated_commons()
        ident = Identity("regular-wake")
        ident.set_setting("daily_budget", 1.0)
        ident.set_setting("reserve", 0.2)
        life = self._track(
            Life(
                ident,
                model=lambda *a, **k: _ScriptedChat(),
                clock=lambda: now[0],
                orient_on_start=False,
                commons_space=commons,
            )
        )

        # (a) event=None, intention.due, turn.settled all match `wake_spaces_context`
        for label, ev in (
            ("event=None", None),
            ("intention.due", {"kind": "intention.due", "scope": "internal", "time": now[0], "data": {"id": "i1", "what": "follow up"}}),
            ("turn.settled", {"kind": "turn.settled", "scope": "internal", "time": now[0], "data": {"source": "dialogue"}}),
        ):
            ctx = life.assemble_context(MAIN, action={"name": "wake"}, event=ev, job_kind="wake")
            self.assertIn("spaces_overview", ctx["providers"], f"missing spaces_overview for {label}")
            self.assertIn("wake_spaces_context", ctx["nodes"], f"wake_spaces_context not matched for {label}")

        wake_notes = life.notes(MAIN, job_kind="wake")
        self.assertIn("Local Commons:", wake_notes)
        self.assertIn("shared_handbook.md", wake_notes)
        self.assertIn("Opus", wake_notes)

        # (b) Disabling `wake_spaces_context` removes `spaces_overview` immediately (zero fallback)
        life.tree.enable("wake_spaces_context", False)
        try:
            ctx_off = life.assemble_context(MAIN, action={"name": "wake"}, event=None, job_kind="wake")
            self.assertNotIn("spaces_overview", ctx_off["providers"])
            self.assertIn("clock", ctx_off["providers"])
            self.assertIn("budget", ctx_off["providers"])
            notes_off = life.notes(MAIN, job_kind="wake")
            self.assertNotIn("Local Commons:", notes_off)
            self.assertIn("Own-budget envelope today:", notes_off)
        finally:
            life.tree.enable("wake_spaces_context", True)

        # (c) Shared multi-participant room stays strictly L4-isolated
        room_chat = "place-commons-room-lounge"
        life.chats.ensure(
            room_chat, kind="place", title="Commons · #Lounge",
            place="commons", thing="room:lounge",
        )
        shared_ctx = life.assemble_context(room_chat, action={"name": "wake"}, event=None, job_kind="wake")
        self.assertNotIn("spaces_overview", shared_ctx["providers"])
        shared_notes = life.notes(room_chat, job_kind="wake")
        self.assertNotIn("Local Commons:", shared_notes)
        self.assertNotIn("shared_handbook.md", shared_notes)

    def test_03_e2e_orient_on_start_isolates_commons_and_does_not_chain_followups(self):
        """3. Real `Life(..., orient_on_start=True, commons_space=commons)` E2E:
        when `world.ready` runs and the model greets the owner:
        (a) model prompt during `world.ready` contains zero `Local Commons:` rooms/peers/files,
        (b) `_idle_settled` remains `True`,
        (c) zero follow-up `turn.settled` / `thought_momentum` / `active_idle` wake fires."""
        now = [datetime(2026, 12, 7, 10, 30).timestamp()]
        commons = self._make_populated_commons()
        ident = Identity("newborn-e2e")
        # Model greets owner via `life.send(...)` on `world.ready` (substantive startup greeting)
        chat = _ScriptedChat([
            '<python>\nlife.send("Hello! Ready whenever you are.")\n</python>',
            "<done>greeted owner</done>",
            "<done>UNEXPECTED_FOLLOWUP_WAKE</done>",
        ])
        life = self._track(
            Life(
                ident,
                model=lambda *a, **k: chat,
                clock=lambda: now[0],
                orient_on_start=True,
                commons_space=commons,
            )
        )
        life.blank_llm_fn = lambda *_a, **_k: ""
        life.start()
        try:
            # Wait for the initial orientation wake to finish completely and life to go idle.
            done = _wait_for(
                lambda: (
                    any(r.get("event") in ("done", "reply") for r in life.chats.read(MAIN))
                    and not life.busy
                    and not life.queues.get(MAIN)
                ),
                timeout=10.0,
            )
            self.assertTrue(done, "initial orientation wake did not complete")

            # Give the event loop a generous window to confirm zero chained follow-up wakes fire.
            time.sleep(0.45)

            # (a) Every model call during `world.ready` must have zero `Local Commons:` / rooms / peers / files.
            self.assertGreaterEqual(len(chat.calls), 1)
            for idx, (sys_txt, msgs) in enumerate(chat.calls):
                blob = _prompt_blob(sys_txt, msgs)
                self.assertNotIn("Local Commons:", blob, f"call #{idx} leaked Local Commons on world.ready")
                self.assertNotIn("shared_handbook.md", blob, f"call #{idx} leaked shared Commons files on world.ready")
                self.assertNotIn("Backlog item #999", blob, f"call #{idx} leaked room history on world.ready")
                self.assertNotIn("Opus", blob, f"call #{idx} leaked online peer on world.ready")

            # Ensure `world.ready` was NOT duplicated in the startup wake prompt.
            first_user_msgs = "\n".join(str(m.get("content") or "") for m in chat.calls[0][1] if isinstance(m, dict))
            self.assertEqual(first_user_msgs.count('"world.ready"'), 1, "world.ready event was duplicated in prompt")

            # Confirm the greeting actually ran (`reply` event delivered) so this tests the
            # real `has_substantive_work=True` startup closure path!
            rows = life.chats.read(MAIN)
            self.assertTrue(
                any(r.get("event") == "reply" and "Hello! Ready whenever you are." in str(r.get("text") or "") for r in rows),
                f"expected startup greeting reply in chat rows, got {rows}",
            )

            # (b) `_idle_settled` remains True after pure initial orientation.
            self.assertTrue(life._idle_settled, "_idle_settled must remain True after pure world.ready orientation")

            # (c) Zero follow-up `turn.settled` / `thought_momentum` / `active_idle` wakes fired.
            woken_rows = [r for r in rows if r.get("event") == "woken"]
            self.assertEqual(len(woken_rows), 1, f"expected exactly 1 startup wake, got {woken_rows}")
            chained_reactions = [
                r for r in rows
                if r.get("event") == "reaction" and r.get("node") in ("thought_momentum", "active_idle")
            ]
            self.assertEqual(chained_reactions, [], f"unexpected post-startup reactions: {chained_reactions}")
        finally:
            life.close()

    def test_04_subsequent_owner_message_clears_idle_settled_and_restores_normal_followup(self):
        """4. After initial orientation, a real owner message clears `_idle_settled` to False
        and restores normal `turn.settled` / `spaces_overview` follow-up behavior."""
        now = [datetime(2026, 12, 7, 10, 30).timestamp()]
        commons = self._make_populated_commons()
        ident = Identity("newborn-after-owner")
        chat = _ScriptedChat([
            # Turn 1: initial `world.ready` orientation greeting
            '<python>\nlife.send("Hi there!")\n</python>',
            "<done>oriented</done>",
            # Turn 2: reply to real owner message
            "Got it, I will check in on the workspace now.",
            # Turn 3: follow-up `turn.settled` (`thought_momentum`) autonomous wake
            "<done>follow-up complete</done>",
        ])
        life = self._track(
            Life(
                ident,
                model=lambda *a, **k: chat,
                clock=lambda: now[0],
                orient_on_start=True,
                commons_space=commons,
            )
        )
        life.blank_llm_fn = lambda *_a, **_k: ""
        life.start()
        try:
            self.assertTrue(
                _wait_for(
                    lambda: (
                        any(r.get("event") in ("done", "reply") for r in life.chats.read(MAIN))
                        and not life.busy
                        and not life.queues.get(MAIN)
                    ),
                    timeout=10.0,
                )
            )
            self.assertTrue(life._idle_settled)
            calls_after_startup = len(chat.calls)

            # Owner sends a message -> `_idle_settled` must clear & `thought_momentum` follow-up fires.
            life.say(MAIN, "Hey! Feel free to look around Commons now.")
            settled_fired = _wait_for(
                lambda: any(
                    r.get("event") == "reaction" and r.get("node") == "thought_momentum"
                    for r in life.chats.read(MAIN)
                ),
                timeout=10.0,
            )
            self.assertTrue(settled_fired, "expected thought_momentum follow-up after real owner turn")

            # Wait for the follow-up wake to complete.
            self.assertTrue(
                _wait_for(
                    lambda: len(chat.calls) >= calls_after_startup + 2 and not life.busy and not life.queues.get(MAIN),
                    timeout=10.0,
                )
            )

            # Check that `_idle_settled` became False when owner spoke (or settled cleanly after quiet follow-up),
            # AND that the follow-up wake received `Local Commons:` via `wake_spaces_context`!
            followup_sys, followup_msgs = chat.calls[-1]
            followup_blob = _prompt_blob(followup_sys, followup_msgs)
            self.assertIn("Local Commons:", followup_blob)
            self.assertIn("shared_handbook.md", followup_blob)
            self.assertIn("Opus", followup_blob)

            # Also verify a direct owner message immediately flips `_idle_settled` to False
            # even when `thought_momentum` and `active_idle` are disabled.
            life.tree.enable("thought_momentum", False)
            life.tree.enable("active_idle", False)
            life.tree.enable("quiet_review", False)
            life.tree.enable("idle_fallback", False)
            life.blank_llm_fn = lambda *_a, **_k: ""
            life._idle_settled = True
            chat._replies.append("Sure thing.")
            res = life.say(MAIN, "Quick check.", wait=True)
            self.assertEqual((res or {}).get("answer"), "Sure thing.")
            self.assertFalse(life._idle_settled, "owner message must clear _idle_settled to False")
        finally:
            life.close()


if __name__ == "__main__":
    unittest.main()
