"""Regression tests for per-room/per-chat BT cooldown scoping and automatic
BT-deadline release of cooldown-suppressed `waiting[chat]` events."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "tests"),
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "external-agents"),
    str(_ROOT / "packages" / "workspace"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.runtime.decision.model import USAGE, ChatReply
from harness_agent.places.commons import CommonsSpace
from harness_agent.runtime.life import Life
from harness_agent.memory.state import Identity


def _wait_for(predicate, timeout: float = 5.0, interval: float = 0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    return predicate()


class _Clock:
    def __init__(self, start: float = 1_796_400_000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now


class _NoTasks:
    def run(self, *_a, **_kw):
        raise AssertionError("no task execution expected in unit test")


class _StubModel:
    model = "stub-offline"

    def __init__(self, replies=()):
        self._replies = list(replies)
        self.calls: list[tuple[str, list]] = []

    def complete(self, system, messages, **_kw):
        self.calls.append((system, messages))
        text = self._replies.pop(0) if self._replies else "<done>noted</done>"
        return ChatReply(text=text, usage=dict(USAGE))


class CooldownScopeAndWaitingReleaseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {
                "HARNESS_DATA": str(self.root / "data"),
                "HARNESS_HOME": str(self.root / "home"),
            },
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

    def _make_commons(self, subdir: str = "commons") -> CommonsSpace:
        commons = self._track(CommonsSpace(self.root / subdir))
        commons.start()
        return commons

    def _make_life(
        self,
        ident: Identity,
        commons: CommonsSpace,
        model: _StubModel,
        clock: _Clock,
    ) -> Life:
        life = self._track(
            Life(
                ident,
                model=lambda *_a, **_kw: model,
                tasks=lambda _row: _NoTasks(),
                clock=clock,
                orient_on_start=False,
                commons_space=commons,
            )
        )
        # Keep event-driven blank maintenance off the chat stub so `model.calls`
        # measures only room/chat wakes under test.
        life.blank_llm_fn = lambda *_a, **_kw: ""
        life.attach_commons(commons)
        return life

    def _commons_entry(self, room: str, seq: int, text: str, *, owner: bool = True) -> dict:
        return {
            "type": "commons.message",
            "data": {
                "room": room,
                "chat": f"room:{room}",
                "seq": seq,
                "id": f"m-{room}-{seq}",
                "sender": "owner" if owner else "peer:opus",
                "name": "Owner" if owner else "opus",
                "owner": owner,
                "from_owner": owner,
                "addressed": False,
                "mentions": [],
                "text": text,
            },
        }

    def test_01_cross_room_cooldown_isolation_and_data_room_fallback(self):
        clock = _Clock(1_796_400_000.0)
        commons = self._make_commons("commons-1")
        commons.ensure_room("blog", title="Blog")
        commons.ensure_room("agent", title="Agent")
        ident = Identity("neon-iso")
        ident.set_setting("daily_budget", 0.0)
        ident.set_setting("proactive", "on")
        model = _StubModel()
        life = self._make_life(ident, commons, model, clock)

        # Unit-level _cooldown_scope checks (facts.chat, event.chat, data.room, data.chat, fallback)
        self.assertEqual(
            life.tree._cooldown_scope(
                {
                    "event": {"place": "commons", "kind": "commons.message", "data": {"room": "blog"}},
                    "facts": {"chat": "place-commons-room-blog"},
                }
            ),
            "commons:place-commons-room-blog:commons.message",
        )
        self.assertEqual(
            life.tree._cooldown_scope(
                {
                    "event": {"place": "commons", "kind": "commons.message", "data": {"room": "agent"}},
                    "facts": {},
                }
            ),
            "commons:agent:commons.message",
        )
        self.assertEqual(
            life.tree._cooldown_scope(
                {
                    "event": {"place": "slack", "kind": "slack.message", "data": {"chat": "C123"}},
                    "facts": {},
                }
            ),
            "slack:C123:slack.message",
        )
        self.assertEqual(
            life.tree._cooldown_scope(
                {
                    "event": {"place": "proj", "kind": "folder.changed", "data": {"files": ["a.py"]}},
                    "facts": {},
                }
            ),
            "proj:folder.changed",
        )

        # Put a 120s cooldown on unhandled_world
        life.tree.evolve(
            authority="owner",
            op="edit",
            name="unhandled_world",
            decorator={"cooldown": 120.0},
        )
        wakes: list[tuple[str, str, str | None]] = []
        life.wake = lambda c, why, **kw: wakes.append((c, why, kw.get("node")))

        # t=0: unaddressed message in #blog triggers wake & heats #blog cooldown
        life._event("commons", self._commons_entry("blog", 1, "blog update"))
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0][0], "place-commons-room-blog")
        self.assertEqual(wakes[0][2], "unhandled_world")

        # t=20: unaddressed owner message in #agent MUST wake immediately (NOT blocked by #blog!)
        clock.now += 20.0
        life._event("commons", self._commons_entry("agent", 1, "do it now"))
        self.assertEqual(
            len(wakes),
            2,
            "#blog cooldown must NOT suppress an unrelated message in #agent",
        )
        self.assertEqual(wakes[1][0], "place-commons-room-agent")
        self.assertEqual(wakes[1][2], "unhandled_world")

    def test_02_same_room_cooldown_throttles_then_auto_releases_waiting_on_tick(self):
        clock = _Clock(1_796_400_000.0)
        commons = self._make_commons("commons-2")
        commons.ensure_room("agent", title="Agent")
        ident = Identity("neon-release")
        ident.set_setting("daily_budget", 0.0)
        ident.set_setting("proactive", "on")
        model = _StubModel(["<done>turn1</done>", "<done>turn2</done>"])
        life = self._make_life(ident, commons, model, clock)
        life.tree.evolve(
            authority="owner",
            op="edit",
            name="unhandled_world",
            decorator={"cooldown": 120.0},
        )
        life.start()

        room_chat = "place-commons-room-agent"
        t0 = clock.now

        # t=0: message 1 wakes #agent and completes
        life._event("commons", self._commons_entry("agent", 1, "first message"))
        self.assertTrue(_wait_for(lambda: len(model.calls) == 1 and room_chat not in life.busy))
        self.assertFalse(life.waiting.get(room_chat))

        # t=20: message 2 in SAME room is throttled by active 120s cooldown
        clock.now = t0 + 20.0
        life._event("commons", self._commons_entry("agent", 2, "follow-up during cooldown"))
        time.sleep(0.1)
        self.assertEqual(len(model.calls), 1, "same-room cooldown must throttle during 120s window")
        self.assertEqual(len(life.waiting.get(room_chat) or ()), 1)
        self.assertAlmostEqual(life._cooldown_recheck_at.get(room_chat, 0.0), t0 + 120.0, places=3)

        # t=119: still inside cooldown -> _tick() must NOT wake early
        clock.now = t0 + 119.0
        life._tick()
        time.sleep(0.1)
        self.assertEqual(len(model.calls), 1)
        self.assertIn(room_chat, life._cooldown_recheck_at)

        # t=120: cooldown elapsed -> _tick() auto-releases waiting[room_chat] and wakes #agent!
        clock.now = t0 + 120.0
        life._tick()
        self.assertTrue(
            _wait_for(lambda: len(model.calls) == 2 and room_chat not in life.busy),
            "waiting event suppressed by cooldown must auto-wake once cooldown elapses on _tick()",
        )
        self.assertFalse(life.waiting.get(room_chat))
        self.assertNotIn(room_chat, life._cooldown_recheck_at)

    def test_03_cooldown_deferred_event_already_seen_produces_zero_spurious_wake(self):
        clock = _Clock(1_796_400_000.0)
        commons = self._make_commons("commons-3")
        commons.ensure_room("agent", title="Agent")
        ident = Identity("neon-seen")
        ident.set_setting("daily_budget", 0.0)
        ident.set_setting("proactive", "on")
        model = _StubModel(["<done>turn1</done>", "<done>unexpected</done>"])
        life = self._make_life(ident, commons, model, clock)
        life.tree.evolve(
            authority="owner",
            op="edit",
            name="unhandled_world",
            decorator={"cooldown": 120.0},
        )
        life.start()

        room_chat = "place-commons-room-agent"
        t0 = clock.now

        # t=0: first message wakes and completes
        life._event("commons", self._commons_entry("agent", 1, "first"))
        self.assertTrue(_wait_for(lambda: len(model.calls) == 1 and room_chat not in life.busy))

        # t=20: second message deferred by cooldown
        clock.now = t0 + 20.0
        life._event("commons", self._commons_entry("agent", 2, "already read elsewhere"))
        self.assertEqual(len(life.waiting.get(room_chat) or ()), 1)
        self.assertIn(room_chat, life._cooldown_recheck_at)

        # t=50: marked seen before cooldown elapses -> prunes waiting & clears deadline
        clock.now = t0 + 50.0
        life._mark_commons_seen(room_chat, "agent", 2)
        self.assertFalse(life.waiting.get(room_chat))
        self.assertNotIn(room_chat, life._cooldown_recheck_at)

        # t=120: _tick() must produce ZERO spurious wake
        clock.now = t0 + 120.0
        life._tick()
        time.sleep(0.15)
        self.assertEqual(len(model.calls), 1, "already-seen cooldown event must not cause spurious wake")

    def test_04_mismatched_cooldown_node_does_not_populate_next_cooldown_at(self):
        clock = _Clock(1_796_400_000.0)
        commons = self._make_commons("commons-4")
        ident = Identity("neon-mismatch")
        ident.set_setting("daily_budget", 0.0)
        ident.set_setting("proactive", "on")
        model = _StubModel()
        life = self._make_life(ident, commons, model, clock)

        # Add a custom event node with 120s cooldown that ONLY matches foo.bar
        life.tree.evolve(
            authority="owner",
            op="add",
            name="only_foo_wake",
            parent="awake_own",
            before="paced_own",
            when={"event": "foo.bar"},
            do={"wake": True},
            decorator={"cooldown": 120.0},
        )
        # Also heat up active_idle (a pure-fact situation node with 1800s cooldown)
        life.tree.evolve(authority="owner", op="enable", name="active_idle")
        life.tree.evolve(
            authority="owner",
            op="edit",
            name="active_idle",
            when={"all": [{"fact": "paused", "is": False}]},
            decorator={"cooldown": 1800.0},
        )
        # Disable unhandled_world so unrelated baz.qux matches nothing
        life.tree.evolve(authority="owner", op="disable", name="unhandled_world")

        t0 = clock.now
        # Fire active_idle so its 1800s cooldown is hot
        life.tree.judge_situations(life._view(now=t0), life.held)
        # Fire only_foo_wake on foo.bar so its 120s cooldown is hot
        foo_ev = {"kind": "foo.bar", "place": "other", "scope": "world", "data": {}, "own": False}
        res_foo = life.tree.judge_tick(life._view(foo_ev, chat="place-other", now=t0))
        self.assertTrue(res_foo.taken)
        self.assertEqual(res_foo.primary["node"], "only_foo_wake")

        # At t+10, evaluate an UNRELATED event baz.qux:
        # Neither only_foo_wake (when does not match) nor active_idle (not accepted by judge_tick)
        # may populate next_cooldown_at!
        baz_ev = {"kind": "baz.qux", "place": "other", "scope": "world", "data": {}, "own": False}
        res_baz = life.tree.judge_tick(life._view(baz_ev, chat="place-other", now=t0 + 10.0))
        self.assertFalse(res_baz.taken)
        self.assertIsNone(
            res_baz.next_cooldown_at,
            "mismatched or unaccepted cooldown nodes must not leak into next_cooldown_at",
        )

        # Sanity: a matching foo.bar at t+10 DOES populate next_cooldown_at = t0 + 120.0
        res_foo2 = life.tree.judge_tick(life._view(foo_ev, chat="place-other", now=t0 + 10.0))
        self.assertFalse(res_foo2.taken)
        self.assertAlmostEqual(res_foo2.next_cooldown_at or 0.0, t0 + 120.0, places=3)

    def test_05_restart_continuity_re_registers_persisted_cooldown_and_releases_on_tick(self):
        clock = _Clock(1_796_400_000.0)
        commons = self._make_commons("commons-5")
        commons.ensure_room("agent", title="Agent")
        ident1 = Identity("neon-restart")
        ident1.set_setting("daily_budget", 0.0)
        ident1.set_setting("proactive", "on")
        model1 = _StubModel(["<done>turn1</done>"])
        life1 = self._make_life(ident1, commons, model1, clock)
        life1.tree.evolve(
            authority="owner",
            op="edit",
            name="unhandled_world",
            decorator={"cooldown": 120.0},
        )
        life1.start()

        room_chat = "place-commons-room-agent"
        t0 = clock.now

        # t=0: first message wakes & completes, persisting cooldown in tree-stats.json
        life1._event("commons", self._commons_entry("agent", 1, "before restart"))
        self.assertTrue(_wait_for(lambda: len(model1.calls) == 1 and room_chat not in life1.busy))

        # t=20: second message suppressed by cooldown -> persisted in life.json waiting
        clock.now = t0 + 20.0
        life1._event("commons", self._commons_entry("agent", 2, "deferred before restart"))
        self.assertEqual(len(life1.waiting.get(room_chat) or ()), 1)

        # Shut down life1 cleanly at t=30
        clock.now = t0 + 30.0
        life1.close()
        self._closables.remove(life1)

        # Boot fresh life2 at t=40 (80s of persisted cooldown still remaining)
        clock.now = t0 + 40.0
        ident2 = Identity("neon-restart")
        model2 = _StubModel(["<done>after-restart-turn</done>"])
        life2 = self._make_life(ident2, commons, model2, clock)
        life2.start()

        # Wait for start()'s queued route_waiting to run on _loop
        self.assertTrue(
            _wait_for(lambda: room_chat in life2._cooldown_recheck_at),
            "restart route_waiting must re-register _cooldown_recheck_at for persisted cooldown",
        )
        self.assertAlmostEqual(life2._cooldown_recheck_at[room_chat], t0 + 120.0, places=3)
        self.assertEqual(len(model2.calls), 0, "must not wake before persisted cooldown elapses")

        # Advance clock to t=120 and tick -> releases waiting and wakes!
        clock.now = t0 + 120.0
        life2._tick()
        self.assertTrue(
            _wait_for(lambda: len(model2.calls) == 1 and room_chat not in life2.busy),
            "after restart, _tick() must release waiting once persisted cooldown elapses",
        )
        self.assertFalse(life2.waiting.get(room_chat))
        self.assertNotIn(room_chat, life2._cooldown_recheck_at)

    def test_06_failed_wake_before_popping_waiting_does_not_requeue_or_clear_cooldown(self):
        """Regression for #321: if a wake fails before popping self.waiting (including
        empty-message exceptions or missing-key setup failures), finally must not
        re-queue route_waiting or clear unhandled_world cooldown, and must set fault backoff."""
        for label, exc_factory in (
            ("missing_key", lambda: RuntimeError("Set OPENROUTER_API_KEY before selecting the openrouter backend")),
            ("empty_message", lambda: RuntimeError()),
        ):
            with self.subTest(case=label):
                clock = _Clock(1_796_500_000.0)
                commons = self._make_commons(f"commons-6-{label}")
                commons.ensure_room("agent", title="Agent")
                ident = Identity(f"neon-fail-guard-{label}")
                ident.set_setting("daily_budget", 0.0)
                ident.set_setting("proactive", "on")
                model = _StubModel(["<done>unreachable</done>"])
                life = self._make_life(ident, commons, model, clock)
                life.tree.evolve(
                    authority="owner",
                    op="edit",
                    name="unhandled_world",
                    decorator={"cooldown": 120.0},
                )

                session_attempts = 0

                def failing_session(*args, **kwargs):
                    nonlocal session_attempts
                    session_attempts += 1
                    raise exc_factory()

                life._session = failing_session  # type: ignore[assignment]
                life.start()

                room_chat = "place-commons-room-agent"
                t0 = clock.now
                life._event("commons", self._commons_entry("agent", 1, "trigger failing wake"))

                self.assertTrue(
                    _wait_for(lambda: session_attempts == 1 and room_chat not in life.busy),
                    f"{label}: expected exactly one failed wake attempt",
                )
                # Give the loop a moment to ensure no tight retry spin occurs.
                time.sleep(0.15)
                self.assertEqual(
                    session_attempts,
                    1,
                    f"{label}: failed wake before popping waiting must not spin-retry",
                )
                self.assertGreater(
                    life._fault_backoff_until,
                    t0,
                    f"{label}: failed wake must engage fault backoff",
                )
                # Pending world event was never popped, and unhandled_world cooldown remains active.
                pending = list(life.waiting.get(room_chat) or ())
                self.assertTrue(pending)
                res = life.tree.judge_tick(life._view(pending[0], chat=room_chat, now=t0 + 5.0))
                self.assertFalse(res.taken, f"{label}: unhandled_world cooldown must remain hot after failed wake")
                self.assertAlmostEqual(res.next_cooldown_at or 0.0, t0 + 120.0, places=3)


if __name__ == "__main__":
    unittest.main()
