"""Contracts for continuous open-slot calendar agency, Blackboard calendar facts,
due-before-idle tick priority, calendar block outcome writeback, daily_calls pacing,
and zero-guidance end_turn_silent semantics."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT / "tests"), str(_ROOT / "src"), str(_ROOT / "packages" / "agent"), str(_ROOT / "packages" / "app")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness import settings as harness_settings
from harness.runtime.decision.model import USAGE, ChatReply
from harness_agent.runtime.life import CALENDAR, CALENDAR_NATIVE, WAKE, WAKE_NATIVE, Life
from harness_agent.memory.state import Identity


def _wait(cond, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for condition")


class _ScriptedChat:
    model = "stub-offline"

    def __init__(self, replies):
        self._replies = list(replies)
        self.calls = []

    def complete(self, system, messages, **_kw):
        self.calls.append((system, messages))
        text = self._replies.pop(0) if self._replies else "<done>ok</done>"
        return ChatReply(text=text, usage=dict(USAGE))


class TestContinuousCalendarAgency(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._old_data = os.environ.get("HARNESS_DATA")
        self._old_home = os.environ.get("HARNESS_HOME")
        self.addCleanup(self._restore_environment)
        os.environ["HARNESS_DATA"] = str(self.root / "data")
        os.environ["HARNESS_HOME"] = str(self.root / "home")
        if hasattr(harness_settings, "reload"):
            harness_settings.reload()

    def _restore_environment(self):
        if self._old_data is None:
            os.environ.pop("HARNESS_DATA", None)
        else:
            os.environ["HARNESS_DATA"] = self._old_data
        if self._old_home is None:
            os.environ.pop("HARNESS_HOME", None)
        else:
            os.environ["HARNESS_HOME"] = self._old_home

    def _make_life(self, chat, *, now_ref):
        ident = Identity("default")
        ident.set_setting("proactive", "on")
        lf = Life(ident, model=lambda *a, **k: chat, clock=lambda: now_ref[0], orient_on_start=False)
        lf.start()
        return lf

    def test_blackboard_calendar_facts_active_block_early_finish_and_open_slot(self):
        # 2026-12-01 10:00:00 local time
        base = time.mktime((2026, 12, 1, 10, 0, 0, 0, 0, -1))
        now = [base]
        lf = self._make_life(_ScriptedChat([]), now_ref=now)
        try:
            # 1. Empty calendar -> open slot with remaining minutes of day (cold boot starts settled).
            f0 = lf._view(now=now[0])["facts"]
            self.assertFalse(f0["calendar_active_block"])
            self.assertEqual(f0["upcoming_blocks_today"], 0)
            self.assertGreater(f0["free_slot_minutes"], 600)
            self.assertTrue(f0["idle_settled"])

            # 2. Schedule an upcoming block 45 minutes from now -> free_slot_minutes == 45.
            blk = lf.calendar.add("Block A", base + 45 * 60, until=base + 75 * 60, kind="plan", by="agent")
            f1 = lf._view(now=now[0])["facts"]
            self.assertFalse(f1["calendar_active_block"])
            self.assertEqual(f1["upcoming_blocks_today"], 1)
            self.assertEqual(f1["free_slot_minutes"], 45)

            # 3. Advance inside Block A (10:50) -> calendar_active_block=True, free_slot_minutes=0.
            now[0] = base + 50 * 60
            f2 = lf._view(now=now[0])["facts"]
            self.assertTrue(f2["calendar_active_block"])
            self.assertEqual(f2["free_slot_minutes"], 0)

            # active_idle MUST NOT fire while inside an active scheduled block.
            sits = lf.tree.judge_situations(lf._view(now=now[0]), set())
            self.assertNotIn("active_idle", [s["node"] for s in sits])

            # 4. Agent completes Block A early via update(outcome=...) -> slot opens immediately!
            lf.calendar.update(blk["id"], by="agent", outcome="finished early")
            f3 = lf._view(now=now[0])["facts"]
            self.assertFalse(f3["calendar_active_block"])
            self.assertGreater(f3["free_slot_minutes"], 0)

            # Calendar context provider reports objective open-slot fact (zero guidance).
            cal_ctx = lf._resolve_context_provider("calendar", "main", native_agent=True)
            self.assertIn("Current calendar slot: open", cal_ctx)
        finally:
            lf.close()

    def test_continuous_open_slot_agency_silent_work_no_backoff_and_empty_spin_breaker(self):
        base = time.mktime((2026, 12, 1, 10, 0, 0, 0, 0, -1))
        now = [base]
        # Turn 1 (introverted/silent real work): calls life.remember silently, ends with <done> (no owner message).
        # Turn 2 (continues immediately without 30m/2h lock!): zero-action quiet exit -> latches settled (0 polling).
        chat = _ScriptedChat([
            "<python>\nlife.remember('note1', 'worked silently in personal space')\n</python>",
            "<done>saved note silently</done>",
            "<done>nothing</done>",
            "<done>SHOULD_NEVER_BE_CALLED</done>",
        ])
        lf = self._make_life(chat, now_ref=now)
        try:
            # Verify seed active_idle has NO 1800s idle lock and NO 7200s cooldown.
            node = lf.tree.node("active_idle")
            self.assertIsNotNone(node)
            self.assertFalse((node.get("decorator") or {}).get("cooldown"))
            # Disable thought_momentum here so this test isolates pure active_idle rising-edge flow.
            if lf.tree.node("thought_momentum") is not None:
                lf.tree.evolve(authority="owner", op="disable", name="thought_momentum")

            # Real activity unsettles cold boot -> active_idle fires immediately with zero 10s/30m wait!
            lf._mark_active(now[0])
            lf._tick()
            _wait(lambda: len(chat.calls) >= 2 and not lf.busy)

            # Silent substantive work (remember + <done>) keeps the agent in active flow (not settled)!
            self.assertFalse(lf._idle_settled)
            self.assertTrue(lf._view(now=now[0])["facts"]["idle_backoff_ok"])

            # Next tick fires immediately (zero 10s/2h cooldown prior!).
            lf._tick()
            _wait(lambda: len(chat.calls) >= 3 and not lf.busy)

            # Turn 2 was a quiet zero-action exit -> latches settled: 0 polling at +15s, +185s, +30m, +2h!
            self.assertTrue(lf._idle_settled)
            for dt in (15.0, 60.0, 185.0, 1800.0, 7200.0):
                self.assertFalse(lf._view(now=now[0] + dt)["facts"]["idle_backoff_ok"])
                now[0] += dt
                lf._tick()
            time.sleep(0.2)
            self.assertEqual(len(chat.calls), 3)

            # Persisted across restart: a fresh Life instance stays settled without spurious re-wake.
            ident = lf.identity
            lf.close()
            lf2 = Life(ident, model=lambda *a, **k: chat, clock=lambda: now[0], orient_on_start=False)
            lf2.start()
            try:
                self.assertTrue(lf2._idle_settled)
                now[0] += 3600.0
                lf2._tick()
                time.sleep(0.15)
                self.assertEqual(len(chat.calls), 3)
            finally:
                lf2.close()
        finally:
            if lf.alive:
                lf.close()

    def test_quiet_thought_momentum_triggers_idle_backoff_and_prevents_spin(self):
        base = time.mktime((2026, 12, 1, 14, 0, 0, 0, 0, -1))
        now = [base]
        chat = _ScriptedChat([
            "哈哈，真猜中了！",
            "<done>quiet</done>",
            "<done>quiet in lounge</done>",
            "<done>replied to mention</done>",
            "<done>intention executed</done>",
        ])
        lf = self._make_life(chat, now_ref=now)
        try:
            # Owner turn settles -> thought_momentum wakes once and exits quietly with no work.
            lf.say("main", "？你怎么猜到的", wait=True)
            _wait(lambda: len(chat.calls) >= 2 and not lf.busy)
            self.assertTrue(lf._idle_settled)
            self.assertFalse(lf._view(now=now[0] + 15.0)["facts"]["idle_backoff_ok"])
            self.assertFalse(lf._view(now=now[0] + 7200.0)["facts"]["idle_backoff_ok"])

            # Ticking across minutes, hours, and midnight rollover must burn ZERO extra LLM calls!
            for dt in (15.0, 60.0, 190.0, 1800.0, 7200.0):
                now[0] = base + dt
                lf._tick()
            # Midnight rollover (agent.reset) must also NOT disturb a settled resting agent.
            now[0] = base + 12 * 3600.0
            lf._tick()
            time.sleep(0.2)
            self.assertEqual(len(chat.calls), 2)
            self.assertTrue(lf._idle_settled)

            # Unaddressed chatter in a shared room (others=True, addressed=False) must NOT
            # clear main's idle latch or wake active_idle!
            lf.places["commons"] = type(
                "_FakeSharedPlace",
                (),
                {
                    "id": "commons",
                    "kind": "commons",
                    "online": True,
                    "row": {"id": "commons", "kind": "commons", "title": "Commons", "proactive": "do"},
                    "close": lambda self: None,
                },
            )()
            before_act = lf._last_activity_at
            lf._event(
                "commons",
                {
                    "type": "commons.message",
                    "data": {
                        "chat": "room:lounge",
                        "room": "lounge",
                        "name": "deepseek",
                        "text": "just chatting with fable",
                        "others": True,
                    },
                },
            )
            self.assertTrue(lf._idle_settled)
            self.assertEqual(lf._last_activity_at, before_act)
            # Even after the room's silent wake finishes, main stays settled with 0 active_idle wakes.
            _wait(lambda: len(chat.calls) >= 3 and not lf.busy and not lf._queued)
            calls_after_lounge = len(chat.calls)
            now[0] += 600.0
            lf._tick()
            time.sleep(0.15)
            self.assertTrue(lf._idle_settled)
            self.assertEqual(len(chat.calls), calls_after_lounge)

            # Real new activity: direct @mention (addressed=True) clears the idle latch!
            lf._event(
                "commons",
                {
                    "type": "commons.message",
                    "data": {
                        "chat": "room:lounge",
                        "room": "lounge",
                        "name": "deepseek",
                        "text": "@default ping",
                        "mentions": ["default"],
                        "others": True,
                    },
                },
            )
            self.assertFalse(lf._idle_settled)
            self.assertTrue(lf._view(now=now[0])["facts"]["idle_backoff_ok"])
            _wait(lambda: len(chat.calls) >= calls_after_lounge + 1 and not lf.busy and not lf._queued)

            # Settle again, then verify due intention wakes and clears the latch.
            lf._idle_settled = True
            calls_before_intend = len(chat.calls)
            lf.intend("main", {"what": "check back later", "in_minutes": 30})
            now[0] += 31 * 60.0
            lf._tick()
            _wait(lambda: len(chat.calls) > calls_before_intend and not lf.busy)
            self.assertFalse(lf._idle_settled)
        finally:
            lf.close()

    def test_calendar_due_beats_open_slot_and_auto_writes_outcome(self):
        base = time.mktime((2026, 12, 1, 10, 0, 0, 0, 0, -1))
        now = [base]
        chat = _ScriptedChat([
            "<done>completed scheduled work</done>",
        ])
        lf = self._make_life(chat, now_ref=now)
        try:
            row = lf.calendar.add("Focus Block", base + 60, until=base + 1860, kind="plan", by="agent")
            # Jump past block start (65s >= 10s so active_idle would also want to fire if tick order were wrong).
            now[0] = base + 65
            lf._tick()
            _wait(lambda: len(chat.calls) >= 1 and not lf.busy)

            # Verify calendar.due fired (not active_idle) and outcome was written back onto the block.
            updated = next(r for r in lf.calendar.entries if r["id"] == row["id"])
            self.assertEqual(updated.get("outcome"), "completed scheduled work")
            self.assertIsNotNone(updated.get("completed_at"))
            woken_rows = [r for r in lf.chats.read("main") if r.get("event") == "woken"]
            self.assertTrue(woken_rows)
            self.assertIn("on the calendar: Focus Block", " ".join(woken_rows[0].get("why") or []))
        finally:
            lf.close()

    def test_daily_calendar_catchup_completes_only_the_occurrence_that_ran(self):
        day = 86400
        start = time.mktime((2026, 12, 1, 9, 0, 0, 0, 0, -1))
        now = [start - 60]
        chat = _ScriptedChat(["<done>first report</done>", "<done>fourth report</done>"])
        life = self._make_life(chat, now_ref=now)
        self.addCleanup(life.close)
        entry = life.calendar.add("Daily report", start, repeat="daily", by="owner")

        def projected():
            rows = life.calendar.week(start, start + 5 * day)["entries"]
            return [(r.get("outcome"), r.get("completed_at")) for r in rows if r["id"] == entry["id"]]

        now[0] = start + 5
        life._tick()
        _wait(lambda: len(chat.calls) == 1 and not life.busy)
        with self.subTest("future occurrence"):
            self.assertEqual(projected()[1], (None, None))

        now[0] = start + 3 * day + 5
        life._tick()
        _wait(lambda: len(chat.calls) >= 2 and not life.busy)
        with self.subTest("latest stored result"):
            self.assertEqual((entry["outcome"], entry["completed_at"]), ("fourth report", now[0]))
        with self.subTest("week after catch-up"):
            self.assertEqual(projected(), [("first report", start + 5), (None, None), (None, None),
                                           ("fourth report", now[0]), (None, None)])

    def test_weekly_late_completion_preserves_the_explicit_result_on_its_due_date(self):
        from unittest.mock import patch

        week = 7 * 86400
        start = time.mktime((2026, 12, 1, 9, 0, 0, 0, 0, -1))
        now = [start - 60]

        class LateReply(_ScriptedChat):
            def complete(self, system, messages, **options):
                now[0] = start + week + 5
                return super().complete(system, messages, **options)

        chat = LateReply([])
        # Only advance the calendar when this test explicitly ticks it.
        with patch("harness_agent.runtime.life.Life._loop_look", lambda self: None):
            life = self._make_life(chat, now_ref=now)
            try:
                row = life.calendar.add("Weekly report", start, until=start + 1800, repeat="weekly", by="agent")
                chat._replies.extend([
                    f"<python>\nlife.calendar(op='update', id='{row['id']}', outcome='detailed report')\n</python>",
                    "<done>generic summary</done>",
                ])
                now[0] = start + 5
                life._tick()
                _wait(lambda: len(chat.calls) >= 2 and not life.busy)
                rows = [r for r in life.calendar.week(start, start + 2 * week)["entries"] if r["id"] == row["id"]]
                self.assertEqual([(r.get("outcome"), r.get("completed_at")) for r in rows],
                                 [("detailed report", now[0]), (None, None)])
                self.assertTrue(life.calendar.slot_snapshot(now[0])["calendar_active_block"])
            finally:
                life.close()

    def test_saved_legacy_result_survives_the_next_recurring_completion(self):
        from harness_agent.places.calendar import Calendar

        start = time.mktime((2026, 12, 1, 9, 0, 0, 0, 0, -1))
        now = [start - 60]
        life = Life(Identity("legacy"), clock=lambda: now[0], orient_on_start=False)
        self.addCleanup(life.close)
        row = life.calendar.add("Old report", start, repeat="daily")
        # An older version dispatched day four but left day one's result on the series.
        day_four = start + 3 * 86400
        row.update(done=day_four + 5, completed_at=start + 5, outcome="old report")
        life.calendar.path.write_text(json.dumps([row]), encoding="utf-8")
        calendar = Calendar(life)
        calendar.record_outcome(row["id"], "new report", completed_at=day_four + 5)
        calendar = Calendar(life)
        rows = [r for r in calendar.week(start, day_four + 1)["entries"] if r["id"] == row["id"]]
        self.assertEqual([r["outcome"] for r in rows], ["old report", None, None, "new report"])

    def test_daily_calls_hourly_pacing_and_sleep_exhaustion(self):
        from datetime import date as Date, datetime
        import json as _json

        today_10am = datetime.combine(Date.today(), datetime.min.time()).replace(hour=10).timestamp()
        now = [today_10am]
        lf = self._make_life(_ScriptedChat([]), now_ref=now)
        try:
            # 14 hours left today, cap = 14 unpriced calls -> hourly pace is ~1 call/hour.
            lf.identity.set_setting("daily_calls", 14)
            ledger = lf.identity.directory / "usage" / f"{Date.today().isoformat()}.jsonl"
            ledger.parent.mkdir(parents=True, exist_ok=True)

            def _append_calls(count: int, when: float) -> None:
                with ledger.open("a", encoding="utf-8") as fh:
                    for _ in range(count):
                        fh.write(_json.dumps({
                            "time": when,
                            "model": "local/llama",
                            "cost_usd": 0.0,
                            "priced": False,
                            "basis": "local",
                            "source": {"kind": "chat", "id": "main", "whose": "own"},
                        }) + "\n")

            self.assertTrue(lf._view(now=now[0])["facts"]["pace_ok"])
            self.assertFalse(lf._view(now=now[0])["facts"]["asleep"])

            # Record 1 own unpriced call in the current hour -> pace_ok drops to False on Blackboard
            # (Behavior Tree governs pacing; L4 may_wake only enforces daily asleep boundary).
            _append_calls(1, now[0] - 10)
            self.assertFalse(lf._view(now=now[0])["facts"]["pace_ok"])
            self.assertIsNone(lf.may_wake("own"))

            # After an hour passes, pace_ok returns True.
            self.assertTrue(lf._view(now=now[0] + 3700)["facts"]["pace_ok"])

            # Exhaust all 14 calls -> _sleep_check puts agent asleep.
            _append_calls(13, now[0] - 10)
            lf._sleep_check()
            self.assertTrue(bool(lf.asleep_since))
            self.assertEqual(lf.may_wake("own"), "asleep")
        finally:
            lf.close()

    def test_wake_prompts_decouple_silence_from_inaction_without_guidance(self):
        for blob, send in ((WAKE, "life.send("), (WAKE_NATIVE, "life__send(")):
            self.assertNotIn("not a mandatory command", blob)
            self.assertIn("sends nothing to this conversation", blob)
            self.assertIn("end_turn_silent", blob)
            self.assertIn(send, blob)
        for blob in (CALENDAR, CALENDAR_NATIVE):
            self.assertIn('op="update"', blob)
            self.assertIn("outcome", blob)


if __name__ == "__main__":
    unittest.main()
