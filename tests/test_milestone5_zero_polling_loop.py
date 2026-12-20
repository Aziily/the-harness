"""Milestone 5, route 2: the life loop sleeps until something is due instead of polling.

`Life._loop()` blocks on its inbox until the earliest instant a time-driven clock comes due
(`Life._next_loop_wake_time`): the flip clock, a settlement deadline, an intention, a calendar
entry, a cooldown release, the day rollover, a feed check, or an event-free situation condition
changing truth. Each test runs a real `Life` on a real clock and checks *when* it looked."""

from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT / "tests"), str(_ROOT / "src"), str(_ROOT / "packages" / "agent")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness import settings as harness_settings
from harness.runtime.decision.model import USAGE, ChatReply
from harness_agent.memory.state import Identity
from harness_agent.places.chats import MAIN
from harness.sdk import SpendingLimit
from harness_agent.runtime.life import LOOP_WAKE_SLACK, Job, Life
from harness_agent.runtime.session import Interrupted

# A timed wake may land this much after its instant (thread scheduling on a loaded CI box).
LATE = 0.35


class _Done:
    model = "stub-offline"

    def complete(self, system, messages, **_kw):
        return ChatReply(text="<done>ok</done>", usage=dict(USAGE))


class _Raises:
    model = "stub-offline"

    def __init__(self, error):
        self.error = error

    def complete(self, system, messages, **_kw):
        raise self.error


def _wait(cond, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return bool(cond())


class ZeroPollingLoopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        saved = {k: os.environ.get(k) for k in ("HARNESS_DATA", "HARNESS_HOME")}

        def restore():
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            if hasattr(harness_settings, "reload"):
                harness_settings.reload()

        self.addCleanup(restore)
        os.environ["HARNESS_DATA"] = str(root / "data")
        os.environ["HARNESS_HOME"] = str(root / "home")
        if hasattr(harness_settings, "reload"):
            harness_settings.reload()

    def _life(self, *, offset: float = 0.0, name: str = "zero-poll") -> Life:
        ident = Identity(name)
        ident.set_setting("proactive", "on")
        life = Life(ident, model=lambda *a, **k: _Done(), clock=lambda: time.time() + offset, orient_on_start=False)
        life.looks: list[float] = []
        life.items: list[tuple[float, str]] = []
        looked, handled = life._loop_look, life._loop_item

        def look():
            life.looks.append(life.clock())
            return looked()

        def item(it):
            life.items.append((life.clock(), str(it[0])))
            return handled(it)

        life._loop_look = look
        life._loop_item = item

        def close():
            _wait(lambda: not life.busy, timeout=10)
            life.close()

        self.addCleanup(close)
        return life

    def _settle_asleep(self, life: Life, *, beyond: float) -> float:
        """Start `life`, wait until it sleeps with no wake planned within `beyond` seconds."""
        if not life._loop_thread_ident:
            life.start()
        self.assertTrue(_wait(lambda: life._loop_thread_ident is not None and life.inbox.empty() and not life.busy))
        time.sleep(0.2)
        planned = life._loop_planned_wake
        now = life.clock()
        # Precondition, not the verdict: nothing is legitimately due inside the window.
        self.assertTrue(planned is None or planned - now > beyond,
                        f"setup: a wake is planned {planned and planned - now:.2f}s out ({life._loop_wake_clocks(now)})")
        return now

    def _assert_looked_at(self, life: Life, at: float, *, after: int) -> None:
        self.assertTrue(_wait(lambda: any(t >= at - LOOP_WAKE_SLACK for t in life.looks[after:]), timeout=at - life.clock() + 5))
        first = next(t for t in life.looks[after:] if t >= at - LOOP_WAKE_SLACK)
        early = [t for t in life.looks[after:] if t < at - LOOP_WAKE_SLACK]
        self.assertEqual(early, [], f"looked {[round(at - t, 3) for t in early]}s before the instant")
        self.assertLess(first - at, LATE, f"looked {first - at:.3f}s after the instant")

    def test_idle_five_seconds_has_no_wakeup(self):
        life = self._life()
        self._settle_asleep(life, beyond=6.0)
        idle0, looks0, items0 = life.loop_idle_wakeups, len(life.looks), len(life.items)
        time.sleep(5.0)
        self.assertEqual(life.loop_idle_wakeups - idle0, 0)
        self.assertEqual(life.looks[looks0:], [])
        self.assertEqual(life.items[items0:], [])

    def test_new_event_wakes_the_sleeping_loop_within_milliseconds(self):
        life = self._life()
        self._settle_asleep(life, beyond=6.0)
        n = len(life.items)
        t0 = life.clock()
        life.inbox.put(("feed_items", []))
        self.assertTrue(_wait(lambda: len(life.items) > n, timeout=2))
        self.assertLess(life.items[n][0] - t0, 0.05)
        self.assertEqual(life.loop_idle_wakeups, 0)

    def test_close_wakes_a_sleeping_loop_at_once(self):
        life = self._life()
        self._settle_asleep(life, beyond=6.0)
        thread = life._loop_thread
        t0 = time.monotonic()
        life.close()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - t0, 0.5)

    def test_flip_clock_instant_wakes_the_loop(self):
        life = self._life()
        self._settle_asleep(life, beyond=6.0)
        n = len(life.looks)
        at = life.clock() + 0.6
        life._next_world_flip_at = at
        life._rearm_loop()
        self._assert_looked_at(life, at, after=n)
        self.assertEqual(life.loop_idle_wakeups, 0)

    def test_settlement_deadline_wakes_and_settles(self):
        life = self._life()
        self._settle_asleep(life, beyond=6.0)
        at = life.clock() + 0.6
        settled: list[float] = []
        maint = life.maintenance
        maint.next_settlement_deadline = lambda: (at if not settled else None)
        maint.has_due_settlement = lambda now: bool(not settled and now >= at)
        maint.settle_due_wakes = lambda **kw: settled.append(life.clock()) or []
        n = len(life.looks)
        life._rearm_loop()
        self._assert_looked_at(life, at, after=n)
        self.assertTrue(_wait(lambda: bool(settled), timeout=2))
        self.assertGreaterEqual(settled[0], at - LOOP_WAKE_SLACK)
        self.assertLess(settled[0] - at, LATE)

    def test_arrived_consequence_settles_before_the_loop_blocks_again(self):
        life = self._life()
        self._settle_asleep(life, beyond=6.0)
        deadline = life.clock() + 60.0
        arrived = threading.Event()
        settled: list[float] = []
        maint = life.maintenance
        maint.next_settlement_deadline = lambda: (deadline if not settled else None)
        maint.has_due_settlement = lambda now: bool(not settled and (arrived.is_set() or now >= deadline))
        maint.settle_due_wakes = lambda **kw: settled.append(life.clock()) or []
        life._rearm_loop()
        time.sleep(0.2)
        self.assertEqual(settled, [])
        arrived.set()
        t0 = life.clock()
        life.inbox.put(("feed_items", []))   # the world event carrying the reply
        self.assertTrue(_wait(lambda: bool(settled), timeout=2))
        self.assertLess(settled[0] - t0, 0.2)

    def test_intention_added_by_a_tool_while_asleep_wakes_at_its_instant(self):
        life = self._life()
        life.start()
        session = life._session(MAIN)
        far = session.extras["intend"]({"what": "far thread", "in_minutes": 1.0})
        self.assertIn("intended", far)
        self._settle_asleep(life, beyond=30.0)
        self.assertAlmostEqual(life._loop_planned_wake, far["intended"]["at"], delta=0.01)

        n = len(life.looks)
        done: dict = {}
        worker = threading.Thread(target=lambda: done.update(session.extras["intend"]({"what": "near thread", "in_minutes": 1.0 / 60})))
        worker.start()
        worker.join(5)
        at = done["intended"]["at"]
        self._assert_looked_at(life, at, after=n)
        self.assertTrue(_wait(lambda: all(r.get("id") != done["intended"]["id"] or not r.get("at")
                                          for r in life.intentions), timeout=3))
        self.assertEqual(life.loop_idle_wakeups, 0)

    def test_calendar_entry_wakes_at_its_start(self):
        life = self._life()
        self._settle_asleep(life, beyond=6.0)
        n = len(life.looks)
        at = life.clock() + 0.8
        row = life.calendar.add("Probe block", at, by="agent")
        life._rearm_loop()
        self._assert_looked_at(life, at, after=n)
        self.assertTrue(_wait(lambda: any(r["id"] == row["id"] and r.get("done") for r in life.calendar.entries), timeout=3))

    def test_cooldown_release_wakes_at_its_instant(self):
        life = self._life()
        self._settle_asleep(life, beyond=6.0)
        n = len(life.looks)
        at = life.clock() + 0.6
        life._cooldown_recheck_at["probe-chat"] = at
        life._rearm_loop()
        self._assert_looked_at(life, at, after=n)

    def test_day_rollover_wakes_at_local_midnight(self):
        midnight = (datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()
        life = self._life(offset=midnight - 1.0 - time.time())
        life.start()
        self.assertTrue(_wait(lambda: life._loop_thread_ident is not None and life.inbox.empty()))
        before = life.day
        self.assertLess(life.clock(), midnight)
        self._assert_looked_at(life, midnight, after=0)
        self.assertTrue(_wait(lambda: life.day != before, timeout=1.0), f"day did not roll over from {before}")
        self.assertEqual(life.day, datetime.fromtimestamp(midnight).date().isoformat())

    def _situation_leaf(self, life: Life, name: str, op: str, delta: float) -> float:
        t = life.clock()
        idle = float(life._view(now=t, read_only=True)["facts"]["idle_seconds"])
        threshold = round(idle + delta, 2)
        life.tree.add(name, when={"fact": "idle_seconds", op: threshold}, do={"nothing": True},
                      under="dispatch", about="probe: a situation that time alone changes")
        self.assertIn(name, [n for n, _ in life._situation_conditions()])
        return t + (threshold - idle)

    def test_situation_condition_rising_edge_wakes_at_the_crossing(self):
        life = self._life()
        self._settle_asleep(life, beyond=6.0)
        n = len(life.looks)
        at = self._situation_leaf(life, "probe_idle_rises", "gte", 1.0)
        life._rearm_loop()
        self._assert_looked_at(life, at, after=n)
        self.assertTrue(_wait(lambda: "probe_idle_rises" in life.held, timeout=2))

    def test_situation_condition_falling_edge_rearms_a_held_leaf(self):
        life = self._life()
        self._settle_asleep(life, beyond=6.0)
        at = self._situation_leaf(life, "probe_idle_falls", "lte", 1.0)
        life.inbox.put(("feed_items", []))   # a burst: the leaf is judged true and held
        self.assertTrue(_wait(lambda: "probe_idle_falls" in life.held, timeout=2))
        n = len(life.looks)
        self._assert_looked_at(life, at, after=n)
        self.assertTrue(_wait(lambda: "probe_idle_falls" not in life.held, timeout=2))

    # ── Settlement registration and re-plan signals from outside the loop ──

    def _spy_settlement(self, life: Life) -> tuple[list[dict], list[float]]:
        """Record `record_settled_episode` calls; a registered wake is due at once."""
        recorded: list[dict] = []
        settled: list[float] = []
        maint = life.maintenance
        real = maint.record_settled_episode

        def record(**kw):
            recorded.append(kw)
            return real(**kw)

        maint.record_settled_episode = record
        maint.next_settlement_deadline = lambda: None
        maint.has_due_settlement = lambda now: bool(len(recorded) > len(settled))
        maint.settle_due_wakes = lambda **kw: settled.append(life.clock()) or []
        return recorded, settled

    def _raising_life(self, error, name: str) -> Life:
        ident = Identity(name)
        ident.set_setting("proactive", "on")
        life = Life(ident, model=lambda *a, **k: _Raises(error), clock=time.time, orient_on_start=False)
        self.addCleanup(life.close)
        return life

    def test_failed_wake_is_registered_once_with_its_dispatch_stamp(self):
        life = self._raising_life(RuntimeError("model exploded"), "fail-registers")
        recorded, _settled = self._spy_settlement(life)
        job = Job("wake", MAIN, why=["probe failure"], whose="own", paced=False)
        job.started = life.clock()
        life._stamp_wake_dispatch(job)
        stamp = job.data["world_version"]
        with self.assertRaises(RuntimeError):
            life._run(MAIN, job)
        failed = [kw for kw in recorded if kw.get("status") == "failed"]
        self.assertEqual(len(recorded), 1, recorded)
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["world_version"], stamp)
        self.assertIs(failed[0]["wake_tree"], job.wake_tree_snapshot)
        self.assertIsNotNone(job.wake_tree_snapshot)

    def test_failure_after_registration_does_not_register_twice(self):
        life = self._life(name="fail-after-register")
        recorded, _settled = self._spy_settlement(life)
        real_persist = life._persist

        def persist(*a, **k):
            if recorded:   # the episode is in: fail on the way out of the turn
                raise RuntimeError("after the episode was recorded")
            return real_persist(*a, **k)

        life._persist = persist
        self.addCleanup(lambda: setattr(life, "_persist", real_persist))
        job = Job("wake", MAIN, why=[], whose="own", paced=False)
        job.started = life.clock()
        life._stamp_wake_dispatch(job)
        with self.assertRaises(RuntimeError):
            life._run(MAIN, job)
        self.assertEqual([kw.get("status") for kw in recorded], ["completed"])

    def test_budget_sleep_and_interruption_are_not_failures(self):
        # Raised where the session raises them: the spending check opening the turn, and the stop
        # check right after it.
        for error in (SpendingLimit("probe limit"), Interrupted("probe stop")):
            with self.subTest(error=type(error).__name__):
                life = self._life(name=f"not-failed-{type(error).__name__.lower()}")
                recorded, _settled = self._spy_settlement(life)
                session = life._session(MAIN)

                def refuse(error=error):
                    raise error

                session._check_spending_before = refuse
                job = Job("wake", MAIN, why=["probe"], whose="own", paced=False)
                job.started = life.clock()
                life._stamp_wake_dispatch(job)
                out = life._run(MAIN, job)
                self.assertIn("asleep" if isinstance(error, SpendingLimit) else "chat", out or {})
                self.assertEqual([kw for kw in recorded if kw.get("status") == "failed"], [])

    def test_paused_or_asleep_life_does_not_settle_on_its_own(self):
        for state in ("paused", "asleep"):
            with self.subTest(state=state):
                life = self._life(name=f"no-settle-{state}")
                recorded, settled = self._spy_settlement(life)
                self._settle_asleep(life, beyond=6.0)
                if state == "paused":
                    life.paused = True
                else:
                    life.asleep_since = life.clock()
                recorded.append({"status": "completed"})   # a queued wake whose reply arrived
                theirs = {"kind": "world.room_updated", "actor": "peer-agent", "version": 3}
                threading.Thread(target=lambda: life._on_world_rule_event(theirs)).start()
                life.inbox.put(("feed_items", []))
                time.sleep(0.4)
                self.assertEqual(settled, [])
                life.paused, life.asleep_since = False, None
                life.inbox.put(("feed_items", []))
                self.assertTrue(_wait(lambda: bool(settled), timeout=2), "settles once it may act again")

    def test_wake_registered_in_another_chat_wakes_the_loop_to_settle(self):
        life = self._life(name="room-wake-settles")
        recorded, settled = self._spy_settlement(life)
        self._settle_asleep(life, beyond=6.0)
        chat = life.chats.new("Probe project")
        job = Job("wake", chat, why=["probe room wake"], whose="own", paced=False)
        job.started = life.clock()
        life._stamp_wake_dispatch(job)
        worker = threading.Thread(target=lambda: life._run(chat, job))
        worker.start()
        worker.join(15)
        self.assertTrue(recorded, "setup: the wake was not recorded")
        done_at = life.clock()
        self.assertTrue(_wait(lambda: bool(settled), timeout=2), "the loop never re-checked settlement")
        self.assertLess(settled[0] - done_at, 0.3)

    def test_world_event_from_another_actor_rechecks_settlement_without_a_turn(self):
        life = self._life(name="world-rechecks")
        recorded, settled = self._spy_settlement(life)
        self._settle_asleep(life, beyond=6.0)
        recorded.append({"status": "completed"})   # one queued wake whose reply is now in the world
        busy_before = set(life.busy)
        mine = {"kind": "world.room_updated", "actor": life.identity.id, "version": 1}
        threading.Thread(target=lambda: life._on_world_rule_event(mine)).start()
        time.sleep(0.3)
        self.assertEqual(settled, [], "its own write is not a consequence")
        t0 = life.clock()
        theirs = {"kind": "world.room_updated", "actor": "peer-agent", "version": 2}
        threading.Thread(target=lambda: life._on_world_rule_event(theirs)).start()
        self.assertTrue(_wait(lambda: bool(settled), timeout=2))
        self.assertLess(settled[0] - t0, 0.2)
        self.assertEqual(set(life.busy), busy_before)

    # ── Writes made outside the loop ──

    def _charge(self, identity) -> None:
        model = type("M", (), {"prices": {"input": 1.0, "output": 0}, "model": "m"})()
        identity.account().charge(model, {"input_tokens": 1, "output_tokens": 0}, {"kind": "chat", "id": "x", "whose": "own"})

    def test_settings_write_elsewhere_gets_one_look(self):
        life = self._life(name="settings-look")
        self._settle_asleep(life, beyond=6.0)
        n = len(life.looks)
        t0 = life.clock()
        threading.Thread(target=lambda: Identity(life.identity.id).set_setting("proactive", "off")).start()
        self.assertTrue(_wait(lambda: len(life.looks) > n, timeout=2), "a settings write went unheard")
        self.assertLess(life.looks[n] - t0, 0.3)
        self.assertEqual(life.loop_idle_wakeups, 0)

    def test_spending_charge_elsewhere_gets_one_look(self):
        life = self._life(name="charge-look")
        self._settle_asleep(life, beyond=6.0)
        n = len(life.looks)
        t0 = life.clock()
        threading.Thread(target=lambda: self._charge(Identity(life.identity.id))).start()
        self.assertTrue(_wait(lambda: len(life.looks) > n, timeout=2), "a charge went unheard")
        self.assertLess(life.looks[n] - t0, 0.3)

    def test_another_identitys_writes_are_not_heard(self):
        life = self._life(name="hears-only-itself")
        self._settle_asleep(life, beyond=6.0)
        n = len(life.looks)
        other = Identity("someone-else")
        other.set_setting("proactive", "off")
        self._charge(other)
        time.sleep(0.5)
        self.assertEqual(life.looks[n:], [])

    def test_budget_sleep_rechecks_within_a_minute_and_awake_does_not(self):
        life = self._life(name="budget-recheck")
        now = life.clock()
        self.assertIsNone(life._loop_wake_clocks(now)["budget_sleep"])
        life.asleep_since = now
        recheck = life._loop_wake_clocks(now)["budget_sleep"]
        self.assertIsNotNone(recheck)
        self.assertLessEqual(recheck - now, 60.0)
        self.assertLessEqual(life._next_loop_wake_time(now) - now, 60.0)
        life.asleep_since = None
        self.assertIsNone(life._loop_wake_clocks(now)["budget_sleep"])

    def test_wake_plan_reads_only_strictly_future_instants(self):
        life = self._life()
        now = life.clock()
        life._next_world_flip_at = now - 5.0
        life._cooldown_recheck_at["stale"] = now - 1.0
        # A deadline that passed without settling (the settle step failed) stays in the queue.
        life.maintenance.next_settlement_deadline = lambda: life.clock() - 2.0
        life.maintenance.has_due_settlement = lambda _now: False
        clocks = life._loop_wake_clocks(now)
        self.assertTrue(all(t is None or t > now for t in clocks.values()), clocks)
        planned = life._next_loop_wake_time(now)
        self.assertTrue(planned is None or planned > now)
        # The loop does not spin on the stale instant.
        self._settle_asleep(life, beyond=3.0)
        looks0, items0 = len(life.looks), len(life.items)
        time.sleep(1.0)
        self.assertEqual(life.looks[looks0:], [])
        self.assertEqual(life.items[items0:], [])
        self.assertEqual(life.loop_idle_wakeups, 0)

    def test_resume_and_unpause_own_wake_loop_when_waiting_empty(self):
        life = self._life(name="resume-empty-waiting")
        self._settle_asleep(life, beyond=6.0)
        self.assertEqual(life.waiting, {})

        # 1. Bare resume() with empty waiting wakes the sleeping loop and settles due work.
        settled: list[float] = []
        due = False
        life.maintenance.has_due_settlement = lambda _now: due
        life.maintenance.settle_due_wakes = lambda now=None, **_kw: (settled.append(life.clock()), [])[1]
        life.pause()
        self._settle_asleep(life, beyond=6.0)
        due = True
        life.inbox.put(("rearm", None))
        time.sleep(0.15)
        self.assertEqual(settled, [], "paused life must not auto-settle")

        t0 = life.clock()
        life.resume()
        self.assertTrue(_wait(lambda: len(settled) == 1, timeout=2.0), "bare resume() failed to wake sleeping loop")
        self.assertLess(settled[0] - t0, 0.3)

        # 2. pause_own(False) with empty waiting also wakes the sleeping loop.
        due = False
        life.pause_own(True)
        self._settle_asleep(life, beyond=6.0)
        looks0 = len(life.looks)
        t1 = life.clock()
        life.pause_own(False)
        self.assertTrue(_wait(lambda: len(life.looks) > looks0, timeout=2.0), "pause_own(False) failed to wake loop")
        self.assertLess(life.looks[looks0] - t1, 0.3)

    def test_resume_across_frozen_settlement_deadline_preserves_boundary(self):
        from harness_agent.places.commons import CommonsSpace
        from harness_agent.runtime.life import Job, MAIN

        def _run_case(*, reply_offset_from_deadline: float) -> tuple[int, bool]:
            now_box = [1_700_000_000.0]
            clock = lambda: now_box[0]
            root = Path(self._tmp.name)
            commons = CommonsSpace(root / f"commons-boundary-{reply_offset_from_deadline}", clock=clock)
            commons.start()
            self.addCleanup(commons.close)
            ident = Identity(f"resume-boundary-{int(reply_offset_from_deadline)}")
            ident.set_setting("proactive", "on")
            life = Life(ident, model=lambda *a, **k: _Done(), clock=clock, orient_on_start=False)
            self.addCleanup(lambda: (_wait(lambda: not life.busy, timeout=10), life.close()))
            life.attach_commons(commons)
            life.tree.evolve(authority="owner", op="disable", name="active_idle")
            life.tree.evolve(authority="owner", op="disable", name="idle_fallback")

            seen_prompts: list[str] = []

            def _blank_runner(request):
                if isinstance(request, dict) and "prompt" in request:
                    seen_prompts.append(str(request.get("prompt") or ""))
                return '{"settlements": []}'

            life.blank_llm_fn = _blank_runner
            life.pause()
            life.start()
            self.assertTrue(_wait(lambda: life.places["commons"].online, timeout=2.0))
            self.assertTrue(_wait(lambda: life._loop_thread_ident is not None and life.inbox.empty() and not life.busy, timeout=2.0))
            time.sleep(0.15)

            # Record a wake with a posted Commons message while paused so waiting stays empty.
            job = Job("wake", MAIN, node="cognitive_world_probe")
            job.started = clock()
            life._stamp_wake_dispatch(job)
            m0 = commons.post_message(
                "lounge",
                "status update",
                sender_id=life.identity.id,
                sender_name=life.identity.name,
            )
            life._record_settled_turn_episode(
                MAIN,
                job,
                [{"kind": "world.changed", "place": "commons"}],
                [{"event": "action", "verb": "life__commons"}],
                has_substantive_work=True,
                ended_silently=False,
            )
            deadline = life.maintenance.next_settlement_deadline()
            self.assertIsNotNone(deadline)
            life.waiting.clear()

            # Advance clock to D + offset and post Bob's reply directly to Commons.
            now_box[0] = float(deadline) + float(reply_offset_from_deadline)
            commons.post_message(
                "lounge",
                "bob reply",
                sender_id="bob",
                sender_name="Bob",
                reply_to=m0["id"],
            )
            # Drain Bob's async room delivery while STILL paused, then clear waiting so
            # bare resume() sees waiting == {} and cannot start a second room turn.
            self.assertTrue(
                _wait(lambda: any(life.waiting.values()) and life.inbox.empty(), timeout=2.0),
                "expected paused life to queue Bob's room message before clearing waiting",
            )
            time.sleep(0.05)
            # Advance past D+2 and resume with NO extra signal (waiting still empty).
            now_box[0] = float(deadline) + 2.0
            life.waiting.clear()
            settled_rows = lambda: list((life.maintenance.state_snapshot().get("settler") or {}).get("settled") or ())
            self.assertEqual(len(settled_rows()), 0, "paused life must not settle before resume")
            life.resume()
            self.assertTrue(
                _wait(lambda: len(settled_rows()) == 1, timeout=2.0),
                f"bare resume() at D+2 did not auto-settle (offset={reply_offset_from_deadline})",
            )
            time.sleep(0.15)
            rows = settled_rows()
            self.assertEqual(len(rows), 1, "must settle exactly once")
            has_bob_in_scoring = any("bob" in p.lower() for p in seen_prompts) and int(rows[0].get("gain") or 0) == 1
            return len(rows), has_bob_in_scoring

        c_before, bob_before = _run_case(reply_offset_from_deadline=-1.0)
        c_after, bob_after = _run_case(reply_offset_from_deadline=+1.0)
        self.assertEqual(c_before, 1)
        self.assertEqual(c_after, 1)
        self.assertTrue(bob_before, "reply at D-1s must enter the scoring trajectory")
        self.assertFalse(bob_after, "reply at D+1s must NOT enter the scoring trajectory")


if __name__ == "__main__":
    unittest.main()
