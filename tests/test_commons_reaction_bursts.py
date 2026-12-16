"""A burst can be compact in the prompt without changing the underlying events."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_commons_room_read_position import ROOM_CHAT, _StubChat, _last_prompt
from harness_agent import host
from harness_agent.memory.state import Identity
from harness_agent.places import chats as chat_store
from harness_agent.places.commons import CommonsSpace
from harness_agent.runtime.life import Job, Life
from harness_agent.places.chats import compact_commons_reactions


def _tap(**fields):
    data = {"room": "lounge", "sender": "a", "message_id": "m", "reaction": "tap", **fields}
    return {"kind": "commons.reaction", "place": "commons", "time": 10, "data": data}


def _message(text="stop"):
    return {"kind": "commons.message", "place": "commons", "time": 10,
            "data": {"room": "lounge", "id": "s", "sender": "b", "text": text}}


class ReactionBudgetTests(unittest.TestCase):
    def test_mixed_formats_prefer_version_then_explicit_state_before_clock(self):
        removed = _tap(active=False, reaction_rev=2, time=1)
        legacy = _tap(time=99)
        explicit = _tap(active=False, time=2)
        restored = _tap(active=True, reaction_rev=3, time=0)
        for winner, other in (
            (removed, legacy), (removed, _tap(active=True, time=99)),
            (removed, _tap(active=True, reaction_rev=1)), (explicit, legacy),
            (restored, removed), (restored, legacy),
        ):
            for pair in ([winner, other], [other, winner]):
                with self.subTest(pair=pair):
                    self.assertEqual(compact_commons_reactions(pair, limit=1), [winner])
        unversioned_add = _tap(active=True, time=1)
        self.assertEqual(compact_commons_reactions([explicit, unversioned_add]), [unversioned_add])
        self.assertEqual(compact_commons_reactions([unversioned_add, explicit]), [explicit])
        self.assertEqual(compact_commons_reactions([removed, _message(), legacy]), [removed, _message(), legacy])

    def test_text_survives_every_position_and_small_budget(self):
        taps = [_tap() for _ in range(566)]
        message = _message()
        for i in range(len(taps) + 1):
            events = taps[:i] + [message] + taps[i:]
            for limit in (1, 2, 3):
                rows = compact_commons_reactions(events, limit=limit)
                self.assertIn(message, rows, (i, limit))
                self.assertEqual(len(rows), min(limit, 1 + bool(i) + (i < len(taps))))
                self.assertTrue(all("count" not in r["data"] for r in rows))
                if i < len(taps) and limit > 1:
                    self.assertIs(rows[-1], taps[-1])

    def test_interleaved_senders_and_state_changes_keep_separate_targets_and_text(self):
        run = [_tap(sender=sender, time=i) for i in range(200) for sender in ("a", "b")]
        rows = compact_commons_reactions([_message("first"), *run, _message("last")])
        self.assertEqual(rows, [_message("first"), *run[-2:], _message("last")])
        self.assertEqual(compact_commons_reactions([*run, _message(), *run], limit=1), [_message()])
        self.assertEqual(compact_commons_reactions([_tap(time=5), _tap(time=5, name="new"),
                                                   _tap(time=None), _tap(time=1)]), [_tap(time=5, name="new")])
        removed = _tap(active=False, reaction_rev=2, time=1)
        added = _tap(active=True, reaction_rev=1, time=2)
        self.assertEqual(compact_commons_reactions([added, removed, added]), [removed])
        self.assertEqual(compact_commons_reactions([added, _message(), removed]), [added, _message(), removed])
        other = _tap(sender="a", message_id="other")
        self.assertEqual(compact_commons_reactions([_tap(), other, _tap()]), [other, _tap()])

    def test_multiple_messages_keep_their_original_tail_when_over_budget(self):
        a, b, c = _message("one"), _message("two"), _message("three")
        events = [a, _tap(), b, _tap(), c, _tap()]
        self.assertEqual(compact_commons_reactions(events, limit=2), [b, c])
        self.assertEqual(compact_commons_reactions(events, limit=0), [])
        self.assertEqual(compact_commons_reactions([], limit=1), [])


class ReactionBurstTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(mock.patch.dict(os.environ, {"HARNESS_HOME": tmp.name, "HARNESS_DATA": tmp.name}))
        self.stub = _StubChat()
        self.life = Life(Identity("burst"), model=lambda *a, **k: self.stub, orient_on_start=False)
        self.addCleanup(self.life.close)
        self.life.chats.ensure(ROOM_CHAT, kind="place", title="Lounge", place="commons", thing="room:lounge")
        self.session = self.life._session(ROOM_CHAT)

    def _wake_rows(self, events):
        self.session.wake(["room"], events)
        lines = _last_prompt(self.stub).splitlines()
        return json.loads(next(s for s in reversed(lines) if s.startswith("[{") and '"kind": "commons.' in s))

    def _page(self, **kwargs):
        server = SimpleNamespace(background={"agent": SimpleNamespace(life=lambda _id=None: self.life)})
        return host.chat(server, {"chat": ROOM_CHAT, "limit": 1, **kwargs})

    def _record(self, event):
        return self.life.chats.record(ROOM_CHAT, "event", kind=event["kind"], place="commons",
                                      data={"name": "Peer", **event["data"]})["seq"]

    def test_page_resolves_mixed_taps_before_limiting_in_both_directions(self):
        anchor = self._record(_tap(time=0))
        removed = self._record(_tap(active=False, reaction_rev=2, time=1))
        self._record(_tap(active=True, reaction_rev=1, time=12))
        end = self._record(_tap(time=99))
        for opts in ({}, {"after": anchor}, {"before": end + 1}):
            with self.subTest(opts=opts):
                page = self._page(**opts)
                self.assertEqual([r["seq"] for r in page["records"]], [removed])
                self.assertFalse(page["records"][0]["data"]["active"])
                oldest = removed if "after" in opts else anchor
                self.assertEqual((page["oldest_seq"], page["newest_seq"]), (oldest, end))
        restored = self._record(_tap(active=True, reaction_rev=3, time=0))
        for opts in ({}, {"after": anchor}):
            self.assertEqual(self._page(**opts)["records"][0]["seq"], restored)
        self.assertEqual(len(self._page(all=True)["records"]), 5)

    def test_writer_can_finish_during_scan_without_tearing_the_live_reply(self):
        chats = self.life.chats
        start = self._record(_message("start"))
        last = self._record(_tap())
        self.life.live[ROOM_CHAT] = {"text": "typing", "step": {"label": "working"}}
        scanning, resume = threading.Event(), threading.Event()
        window = chat_store._commons_window

        def paused_read(*args, **kwargs):
            scanning.set()
            self.assertTrue(resume.wait(10))
            return window(*args, **kwargs)

        def finish():
            chats.record("main", "user", text="unrelated")
            with chats.together():
                chats.record(ROOM_CHAT, "reply", text="finished")
                self.life.live.pop(ROOM_CHAT)["step"]["label"] = "done"

        with ThreadPoolExecutor(max_workers=2) as workers, mock.patch.object(chat_store, "_commons_window", paused_read):
            first = workers.submit(self._page, limit=2)
            try:
                self.assertTrue(scanning.wait(5))
                workers.submit(finish).result(timeout=5)
            finally:
                resume.set()
            page = first.result(timeout=5)

        self.assertEqual([r["seq"] for r in page["records"]], [start, last])
        self.assertEqual(page["newest_seq"], last)
        self.assertEqual(page["live"], {"text": "typing", "step": {"label": "working"}})
        delta = self._page(after=last)
        self.assertEqual([r["text"] for r in delta["records"]], ["finished"])
        self.assertIsNone(delta["live"])

    def test_transcript_pages_follow_raw_positions_with_interleaved_reactions(self):
        record, page = self._record, self._page

        def texts(res):
            return [e["data"]["text"] for e in res["records"] if e.get("kind") == "commons.message"]

        first = record(_message("first"))
        for i in range(400):
            if i == 200:
                middle = record(_message("stop"))
            last = record(_tap(sender="a" if i % 2 else "b", time=None))
        latest = page()
        self.assertEqual(texts(latest), ["stop"])
        self.assertEqual(latest["newest_seq"], last)
        self.assertTrue(latest["has_more"])
        self.assertEqual(texts(page(before=latest["oldest_seq"])), ["first"])
        self.assertEqual(texts(page(before=middle)), ["first"])
        self.assertEqual(texts(page(background="0")), ["stop"])
        new = record(_message("next"))
        delta = page(after=first)
        self.assertEqual(texts(delta), ["stop"])
        self.assertEqual(delta["newest_seq"], last)
        self.assertEqual(page(after=first)["records"], delta["records"])
        self.assertEqual(texts(page(after=delta["newest_seq"])), ["next"])
        self.assertEqual(page(after=new)["records"], [])
        self.assertEqual(len(page(all=True)["records"]), 403)
        record(_tap(active=True, reaction_rev=1))
        end = record(_tap(active=False, reaction_rev=2))
        only_taps = page(after=new)
        self.assertEqual(only_taps["newest_seq"], end)
        self.assertFalse(only_taps["records"][0]["data"]["active"])

    def test_full_page_never_builds_state_for_discarded_reactions(self):
        anchor = self._record(_tap())
        first = self._record(_message("first"))
        self._record(_tap(active=False, reaction_rev=2))
        self._record(_tap(active=True, reaction_rev=1))
        second = self._record(_message("second"))
        end = self._record(_tap())
        with mock.patch.object(chat_store, "_reaction_key", wraps=chat_store._reaction_key) as key:
            for options in ({}, {"before": end + 1}, {"after": anchor}):
                page = self._page(limit=2, **options)
                self.assertEqual([r["seq"] for r in page["records"]], [first, second])
                self.assertEqual(page["newest_seq"], end)
                self.assertFalse(page["has_more"])
            key.assert_not_called()

        # With one spare slot, keep the newest resolved vote, including a removal.
        partial = self._page(before=end, limit=3)
        self.assertEqual([r["seq"] for r in partial["records"]], [first, first + 1, second])
        self.assertFalse(partial["records"][1]["data"]["active"])

    def test_history_merge_does_not_displace_a_persisted_text_below_the_cursor(self):
        space = CommonsSpace(self.root / "space")
        self.addCleanup(space.close)
        self.life.attach_commons(space, connect_place=False)
        space.post_message("lounge", "gap", sender_id="b", sender_name="B")
        records = [dict(_message(), seq=1, event="event"), dict(_tap(), seq=2, event="event")]
        rows = host._merge_commons_room_history(self.life, ROOM_CHAT, records, limit=2)
        self.assertEqual([r["data"]["text"] for r in rows], ["stop", "gap"])

    def test_burst_in_wake_prompt_keeps_text_and_unmodified_turn_events(self):
        events = [_tap(time=i) for i in range(566)]
        events.insert(546, _message())
        before = json.dumps(events)
        seen = []
        execute = self.session._execute_turn

        def capture(*args, **kwargs):
            seen.extend(self.session._active_turn_events())
            return execute(*args, **kwargs)

        with mock.patch.object(self.session, "_execute_turn", side_effect=capture):
            rows = self._wake_rows(events)
        self.assertEqual(len(rows), 3)
        self.assertEqual([r["data"].get("time") for r in rows], [545, None, 565])
        self.assertEqual(rows[1]["data"], _message()["data"])
        self.assertEqual(json.dumps(seen), before)
        self.assertEqual(json.dumps(events), before)

    def test_do_not_merge_across_room_trust_text_or_non_reaction_boundaries(self):
        boundaries = [
            _tap(room="elsewhere"), _tap(text="status"), {**_tap(), "kind": "commons.presence"},
            _tap(addressed=True), _tap(message_id=""), {**_tap(), "place": "remote"},
            {**_tap(), "provenance": "external"}, _tap(from_owner=True), _message(),
        ]
        events = [e for b in boundaries for e in (_tap(), b, _tap(), _message("break"))]
        events.extend([_tap(message_id=""), _tap(message_id="")])
        events.extend([{**_tap(), "place": "remote"} for _ in range(2)])
        rows = self._wake_rows(events)
        self.assertEqual([r["data"] for r in rows], [e["data"] for e in events])

    def test_partial_queue_reads_and_retries_do_not_move_or_recount_messages(self):
        space = CommonsSpace(self.root / "rooms")
        self.addCleanup(space.close)
        self.life.attach_commons(space, connect_place=False)
        anchor = space.post_message("lounge", "topic", sender_id="a", sender_name="A")

        def receive(kind, data, source=None):
            self.life._event("commons", {"type": kind, "data": data, "source": source})

        def tap():
            # Replay an older server's events without generating duplicate writes today.
            receive("commons.reaction", dict(_tap()["data"], message_id=anchor["id"],
                                             chat="room:lounge", others=True, name="A"))

        with mock.patch.object(space, "_emit_asp", receive), mock.patch.object(self.life, "paused", True):
            for _ in range(3):
                tap()
            stop = space.post_message("lounge", "stop", sender_id="b", sender_name="B")
            tap()
            tap()

        seqs = [e["seq"] for e in self.life.waiting[ROOM_CHAT]]
        job = Job("wake", ROOM_CHAT, consume_seqs=seqs[:2])
        first = self.life._take_wake_events(ROOM_CHAT, job)
        self.assertEqual(self.life._take_wake_events(ROOM_CHAT, job), [])
        overlap = Job("wake", ROOM_CHAT, consume_seqs=seqs[1:5])
        middle = self.life._take_wake_events(ROOM_CHAT, overlap)
        self.assertEqual(self.life._take_wake_events(ROOM_CHAT, overlap), [])
        rest = middle + self.life._take_wake_events(ROOM_CHAT, Job("wake", ROOM_CHAT))
        self.assertEqual([e["seq"] for e in first + rest], seqs)
        self.assertEqual(len(self._wake_rows(first)), 1)
        rows = self._wake_rows(rest)
        self.assertEqual([r["kind"] for r in rows], ["commons.reaction", "commons.message", "commons.reaction"])
        self.assertEqual(rows[1]["data"]["id"], stop["id"])
        self.assertEqual(self._wake_rows(rest), rows)
        history = space.read_room()["messages"]
        self.assertEqual(history[0]["reactions"], [])
        self.assertEqual([m["id"] for m in history], [anchor["id"], stop["id"]])

    def test_stale_summary_folds_before_the_200_line_tail_and_keeps_messages(self):
        self.life.identity.set_setting("stale_hours", 1.0)
        old = [_tap()] * 283 + [_message()] + [_tap()] * 283
        recent = {**_tap(), "time": self.life.clock()}
        live, summary = self.life._split(old + [recent])
        self.assertIn("stop", summary)
        self.assertEqual(live, [recent])
        self.assertIn("567 earlier events", summary)
        self.assertEqual(summary.count("commons.reaction added"), 2)
        self.assertEqual(len(summary.splitlines()), 4)

        # Changing targets prevents run folding. Drop the oldest taps first.
        old = [_message()] + [_tap(message_id=str(i), reaction=str(i)) for i in range(250)]
        _, summary = self.life._split(old)
        lines = summary.splitlines()
        self.assertEqual(len(lines), 201)
        self.assertIn("stop", lines[1])
        self.assertTrue(lines[2].endswith('commons.reaction added "51" on 51'))
        self.assertTrue(lines[-1].endswith('commons.reaction added "249" on 249'))
        # Preserve the existing per-message text cap regardless of intervening taps.
        _, summary = self.life._split([_message("x" * 201)] + [_tap()] * 201)
        self.assertIn("x" * 200, summary)
        self.assertNotIn("x" * 201, summary)
        unknown = {**_tap(), "time": None}
        recent, summary = self.life._split([unknown, _tap(active=False)])
        self.assertEqual(recent, [unknown])
        self.assertIn("commons.reaction removed", summary)
