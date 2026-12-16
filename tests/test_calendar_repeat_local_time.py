"""A repeating calendar entry keeps its local time across daylight-saving changes: a daily
09:00 is at 09:00 on the day after the clocks move, not at 08:00 or 10:00. Results recorded
before this (keyed by elapsed-second occurrences) still belong to their occurrence."""
import os
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

import helpers  # noqa: F401  (source paths)

# US Eastern: clocks go forward 2026-03-08 02:00 and back 2026-11-01 02:00.
EASTERN = "EST5EDT,M3.2.0,M11.1.0"


class RepeatLocalTimeTests(TestCase):
    def setUp(self):
        if not hasattr(time, "tzset"):
            self.skipTest("requires time.tzset")
        self.addCleanup(time.tzset)
        env = mock.patch.dict(os.environ, {"TZ": EASTERN})
        env.start()
        self.addCleanup(env.stop)
        time.tzset()
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def calendar(self, now):
        from harness_agent.places.calendar import Calendar

        clock = [now.timestamp()]
        life = SimpleNamespace(identity=SimpleNamespace(directory=self.folder), chats=mock.Mock(),
                               clock=lambda: clock[0], paused_own=False)
        return Calendar(life), clock

    def local(self, seconds):
        return datetime.fromtimestamp(seconds)

    def test_daily_and_weekly_repeats_keep_local_time_across_both_changes(self):
        from harness_agent.places.calendar import _occurrence_at

        cases = [
            ("daily", datetime(2026, 3, 6, 9), datetime(2026, 3, 9, 12), datetime(2026, 3, 9, 9)),
            ("daily", datetime(2026, 10, 30, 9), datetime(2026, 11, 2, 12), datetime(2026, 11, 2, 9)),
            ("weekly", datetime(2026, 3, 2, 9), datetime(2026, 3, 9, 12), datetime(2026, 3, 9, 9)),
            ("weekly", datetime(2026, 10, 26, 9), datetime(2026, 11, 2, 12), datetime(2026, 11, 2, 9)),
        ]
        for repeat, first, when, expected in cases:
            with self.subTest(repeat=repeat, first=first):
                row = {"at": first.timestamp(), "repeat": repeat}
                self.assertEqual(self.local(_occurrence_at(row, when.timestamp())), expected)
                # Just before that occurrence, the latest one is still the one before it.
                before = _occurrence_at(row, (expected - timedelta(minutes=30)).timestamp())
                self.assertLess(before, expected.timestamp())
                self.assertEqual(self.local(before).time(), first.time())

    def test_week_and_day_snapshot_place_repeats_at_their_local_time(self):
        now = datetime(2026, 3, 9, 8, 30)
        calendar, _ = self.calendar(now)
        with mock.patch.object(calendar, "_placed", lambda row: None):
            calendar.add("stand-up", datetime(2026, 3, 5, 9), until=datetime(2026, 3, 5, 9, 15), repeat="daily")
        week = calendar.week(start=datetime(2026, 3, 5).timestamp(), end=datetime(2026, 3, 12).timestamp())
        starts = [self.local(row["start"]) for row in week["entries"] if row.get("planned")]
        self.assertEqual([at.date().day for at in starts], [5, 6, 7, 8, 9, 10, 11])
        self.assertEqual({at.time() for at in starts}, {datetime(2026, 1, 1, 9).time()})
        snapshot = calendar.slot_snapshot(now.timestamp())
        self.assertEqual(self.local(snapshot["next_block"]["start"]), datetime(2026, 3, 9, 9))
        self.assertEqual(snapshot["free_slot_minutes"], 30)

    def test_tomorrow_at_a_time_is_the_next_local_date(self):
        from harness_agent.places.calendar import _time

        for now, expected in ((datetime(2026, 3, 7, 10), datetime(2026, 3, 8, 9)),
                              (datetime(2026, 10, 31, 10), datetime(2026, 11, 1, 9))):
            with self.subTest(now=now):
                self.assertEqual(self.local(_time("09:00", now=now.timestamp())), expected)

    def test_a_time_skipped_by_the_change_comes_just_after_it_that_day_only(self):
        from harness_agent.places.calendar import _occurrence_at

        row = {"at": datetime(2026, 3, 6, 2, 30).timestamp(), "repeat": "daily"}
        on_the_day = self.local(_occurrence_at(row, datetime(2026, 3, 8, 12).timestamp()))
        self.assertEqual((on_the_day.date(), on_the_day.hour, on_the_day.minute), (datetime(2026, 3, 8).date(), 3, 30))
        self.assertEqual(self.local(_occurrence_at(row, datetime(2026, 3, 9, 12).timestamp())),
                         datetime(2026, 3, 9, 2, 30))

    def test_results_recorded_the_old_way_still_belong_to_their_occurrence(self):
        now = datetime(2026, 3, 9, 12)
        calendar, _ = self.calendar(now)
        with mock.patch.object(calendar, "_placed", lambda row: None):
            entry = calendar.add("stand-up", datetime(2026, 3, 5, 9), repeat="daily")
        # Before repeats kept local time, the 03-09 occurrence was four whole days of seconds
        # after the first: 10:00 local once the clocks had gone forward.
        old_mar9 = entry["at"] + 4 * 86400
        old_mar10 = entry["at"] + 5 * 86400
        self.assertEqual(self.local(old_mar9), datetime(2026, 3, 9, 10))
        calendar.entries[0]["occurrence_results"] = {
            str(float(old_mar9)): {"outcome": "notes written", "completed_at": old_mar9 + 60}}
        week = calendar.week(start=datetime(2026, 3, 9).timestamp(), end=datetime(2026, 3, 10).timestamp())
        self.assertEqual([(self.local(r["start"]), r["outcome"]) for r in week["entries"] if r.get("planned")],
                         [(datetime(2026, 3, 9, 9), "notes written")])
        # A result already recorded the old way is not written over.
        calendar.record_outcome(entry["id"], "again", completed_at=old_mar9 + 120, due_at=old_mar9)
        self.assertEqual(len(calendar.entries[0]["occurrence_results"]), 1)
        # A due event from before the upgrade still records its occurrence's outcome.
        recorded = calendar.record_outcome(entry["id"], "notes written", completed_at=old_mar10 + 60, due_at=old_mar10)
        self.assertIsNotNone(recorded)
        week = calendar.week(start=datetime(2026, 3, 10).timestamp(), end=datetime(2026, 3, 11).timestamp())
        self.assertEqual([(self.local(r["start"]), r["outcome"]) for r in week["entries"] if r.get("planned")],
                         [(datetime(2026, 3, 10, 9), "notes written")])

    def test_an_occurrence_the_old_scheduler_ran_is_not_run_again_after_an_upgrade(self):
        # Review on #799: the old scheduler ran the 11-01 occurrence of a daily 09:00 at 08:00
        # (elapsed seconds after the clocks went back) and saved `done`. Loaded by this version,
        # the same occurrence, now at 09:00, must not be dispatched a second time.
        now = datetime(2026, 11, 1, 9, 0, 30)
        calendar, _ = self.calendar(now)
        with mock.patch.object(calendar, "_placed", lambda row: None):
            entry = calendar.add("send the report", datetime(2026, 10, 30, 9), repeat="daily")
        old_nov1 = entry["at"] + 2 * 86400
        self.assertEqual(self.local(old_nov1), datetime(2026, 11, 1, 8))
        calendar.entries[0]["done"] = old_nov1 + 5   # saved by the old version: no done_through
        self.assertEqual(calendar.peek_due(now.timestamp()), [])
        self.assertEqual(calendar.peek_due(datetime(2026, 11, 1, 23).timestamp()), [])
        nxt = calendar.peek_due(datetime(2026, 11, 2, 9, 0, 30).timestamp())
        self.assertEqual([self.local(row["due_at"]) for row in nxt], [datetime(2026, 11, 2, 9)])
        # Spring: the old scheduler ran 03-09 at 10:00; this version must not run it again.
        calendar.entries[0].update({"at": datetime(2026, 3, 6, 9).timestamp(), "done": None})
        calendar.entries[0].pop("done_through", None)
        old_mar9 = calendar.entries[0]["at"] + 3 * 86400
        self.assertEqual(self.local(old_mar9), datetime(2026, 3, 9, 10))
        calendar.entries[0]["done"] = old_mar9 + 5
        self.assertEqual(calendar.peek_due(datetime(2026, 3, 9, 10, 30).timestamp()), [])
        self.assertEqual([self.local(row["due_at"]) for row in calendar.peek_due(datetime(2026, 3, 10, 9, 1).timestamp())],
                         [datetime(2026, 3, 10, 9)])

    def test_an_occurrence_taken_up_late_does_not_swallow_the_next_one(self):
        # Taken up the morning after (the computer was off), between where the next occurrence
        # used to be and where it is now: the next one still comes due at its local time.
        calendar, _ = self.calendar(datetime(2026, 11, 2, 8, 30))
        with mock.patch.object(calendar, "_placed", lambda row: None):
            entry = calendar.add("stand-up", datetime(2026, 10, 30, 9), repeat="daily")
        late = datetime(2026, 11, 2, 8, 30).timestamp()
        due, = calendar.due(late)
        self.assertEqual(self.local(due["due_at"]), datetime(2026, 11, 1, 9))
        nxt = calendar.peek_due(datetime(2026, 11, 2, 9, 0, 30).timestamp())
        self.assertEqual([(row["id"], self.local(row["due_at"])) for row in nxt], [(entry["id"], datetime(2026, 11, 2, 9))])

    def test_an_old_style_due_at_records_its_outcome_through_update_too(self):
        now = datetime(2026, 3, 9, 12)
        calendar, _ = self.calendar(now)
        with mock.patch.object(calendar, "_placed", lambda row: None):
            entry = calendar.add("stand-up", datetime(2026, 3, 6, 9), repeat="daily")
        old_mar9 = entry["at"] + 3 * 86400
        self.assertEqual(self.local(old_mar9), datetime(2026, 3, 9, 10))
        calendar.update(entry["id"], outcome="notes written", due_at=old_mar9)
        week = calendar.week(start=datetime(2026, 3, 9).timestamp(), end=datetime(2026, 3, 10).timestamp())
        self.assertEqual([(self.local(r["start"]), r["outcome"]) for r in week["entries"] if r.get("planned")],
                         [(datetime(2026, 3, 9, 9), "notes written")])
        # A time that is no occurrence at all is still refused.
        with self.assertRaises(ValueError):
            calendar.update(entry["id"], outcome="x", due_at=old_mar9 + 60)

    def test_a_first_time_in_the_repeated_fall_back_hour_keeps_which_one_it_was(self):
        from harness_agent.places.calendar import _occurrence_at

        second = datetime(2026, 11, 1, 1, 30, fold=1).timestamp()   # 01:30 EST, the second one
        self.assertEqual(second - datetime(2026, 11, 1, 1, 30).timestamp(), 3600)
        row = {"at": second, "repeat": "daily"}
        self.assertEqual(_occurrence_at(row, second + 1), second)
        calendar, _ = self.calendar(datetime(2026, 11, 1, 3))
        with mock.patch.object(calendar, "_placed", lambda row: None):
            calendar.add("night job", second, repeat="daily")
        week = calendar.week(start=datetime(2026, 11, 1).timestamp(), end=datetime(2026, 11, 3).timestamp())
        starts = [r["start"] for r in week["entries"] if r.get("planned")]
        self.assertEqual(starts[0], second)
        self.assertEqual(self.local(starts[1]), datetime(2026, 11, 2, 1, 30))
