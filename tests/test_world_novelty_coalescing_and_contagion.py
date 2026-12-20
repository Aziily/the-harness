"""Regression & contract tests for Phase 2 Ghost Bot runtime upgrades:
1. Canonical structural motif stripping volatile timers/counters/notes while preserving real state shifts.
2. Mediated self-wake novelty guard (direct unmediated self-echo 0-LLM block, mediated motif geometric decay,
   novel structural transition wake, cascade depth cap, and exogenous pass-through).
3. Strictly convex unreciprocated autonomous outreach cooldown in Commons with immediate reset on peer reply
   and zero interference with owner turns.
4. Observed-seq watermark skipping and same-room/kind batch coalescing in `Life` waiting queues.
5. `ContagionMonitor` & `Life.state_snapshot()["health"]` (`rho_hat`, `subcritical`, `zero_llm_ratio`,
   `coalesced_stale_deliveries`, `self_wake_suppressed`, `outreach_throttled`), non-Git persistence in
   `<identity>/novelty-state.json`, and deterministic self-healing via `recover.heal_identity`.
"""

from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "app"),
    str(_ROOT / "packages" / "external-agents"),
    str(_ROOT / "packages" / "workspace"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.runtime.decision.model import USAGE, ChatReply
from harness_agent.memory.state import Identity
from harness_agent.places.chats import MAIN
from harness_agent.places.commons import CommonsSpace
from harness_agent.runtime.life import Life
from harness_agent.runtime.recover import RECOVERABLE_JSON_FILES, heal_identity
from harness_agent.safety.novelty import (
    ContagionMonitor,
    NOVELTY_STATE_FILENAME,
    SelfWakeNoveltyGuard,
    canonical_structural_motif,
    coalesce_waiting_batch,
)


def _wait_for(pred, *, timeout: float = 4.0, step: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class _StubModel:
    def __init__(self, reply: str = "<done>noted</done>") -> None:
        self.reply = reply
        self.calls: list[tuple] = []
        self.model = "stub-phase2"
        self.provider = "stub"

    def ask(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return self.reply

    def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return self.reply

    def complete(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return ChatReply(text=self.reply, usage=dict(USAGE))

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.reply

    def close(self) -> None:
        return None


class TestWorldNoveltyCoalescingAndContagion(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="harness_p2_nov_")
        self.root = Path(self._tmp)
        self._old_env = {k: os.environ.get(k) for k in ("HARNESS_HOME", "HARNESS_DATA", "HARNESS_CACHE")}
        os.environ["HARNESS_HOME"] = str(self.root / "home")
        os.environ["HARNESS_DATA"] = str(self.root / "data")
        os.environ["HARNESS_CACHE"] = str(self.root / "cache")
        self._closables: list = []

    def tearDown(self) -> None:
        for obj in reversed(self._closables):
            try:
                obj.close()
            except Exception:
                pass
        self._closables.clear()
        gc.collect()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        def _onerror(fn, p, _exc):
            try:
                os.chmod(p, stat.S_IWRITE)
                fn(p)
            except OSError:
                pass

        for _ in range(6):
            try:
                shutil.rmtree(self._tmp, onerror=_onerror)
                break
            except OSError:
                gc.collect()
                time.sleep(0.05)

    def _track(self, obj):
        self._closables.append(obj)
        return obj

    def test_01_canonical_structural_motif_strips_noise_and_preserves_state_shifts(self) -> None:
        m1 = canonical_structural_motif(
            "workspace.tests_failed",
            "board:ci",
            {
                "status": "failed",
                "failing_tests": ["test_add"],
                "failure_streak": 1,
                "elapsed_ms": 14.2,
                "timestamp": 1_700_000_010.0,
                "note": "decorative edit 1",
                "nested": {"touch_count": 1, "updated_at": 100.0, "phase": "red"},
            },
        )
        m2 = canonical_structural_motif(
            "workspace.tests_failed",
            "board:ci",
            {
                "status": "failed",
                "failing_tests": ["test_add"],
                "failure_streak": 7,
                "elapsed_ms": 98.6,
                "timestamp": 1_700_000_555.0,
                "note": "decorative edit 99",
                "nested": {"touch_count": 19, "updated_at": 999.0, "phase": "red"},
            },
        )
        self.assertEqual(m1, m2, "Volatile counters, timers, and decorative notes must collapse to one motif")

        m_diff_test = canonical_structural_motif(
            "workspace.tests_failed",
            "board:ci",
            {"status": "failed", "failing_tests": ["test_sub"]},
        )
        m_passed = canonical_structural_motif(
            "workspace.tests_passed",
            "board:ci",
            {"status": "passed", "failing_tests": []},
        )
        self.assertNotEqual(m1, m_diff_test)
        self.assertNotEqual(m1, m_passed)

    def test_02_unmediated_self_echo_suppressed_at_zero_llm_even_with_changing_hash(self) -> None:
        clock = _FakeClock()
        guard = SelfWakeNoveltyGuard(self.root / "standalone-novelty.json", clock=clock)

        for i in range(4):
            dec = guard.check_self_wake_novelty(
                {
                    "kind": "world.board_updated",
                    "place": "studio",
                    "own": True,
                    "provenance": "self",
                    "data": {
                        "board_id": "board:notes",
                        "mediation_depth": 0,
                        "state_changed": True,
                        "world_state_hash": f"fresh-hash-{i}",
                        "note": f"self note #{i}",
                    },
                }
            )
            self.assertFalse(dec.allowed)
            self.assertEqual(dec.reason_code, "unmediated_self_echo")

        # Live Life integration: unmediated self-echo produces 0 LLM calls and increments self_wake_suppressed
        stub = _StubModel()
        ident = Identity("neon-unmed")
        life = self._track(Life(ident, model=lambda *a, **k: stub, clock=clock, orient_on_start=False))
        proj = self.root / "proj-unmed"
        proj.mkdir()
        life.connect("folder", id="studio", folder=str(proj))
        life.start()
        _wait_for(lambda: "studio" in life.places)

        # Wait out any initial place.connected wake
        time.sleep(0.1)
        calls_before = len(stub.calls)
        suppressed_before = life.state_snapshot(MAIN)["health"]["self_wake_suppressed"]

        for i in range(3):
            clock.advance(2.0)
            life._event(
                "studio",
                {
                    "type": "world.board_updated",
                    "source": "outside",
                    "data": {
                        "provenance": "self",
                        "origin_actor": "neon-unmed",
                        "mediation_depth": 0,
                        "state_changed": True,
                        "world_state_hash": f"board-hash-{i}",
                        "board_id": "board:notes",
                        "note": f"self spam #{i}",
                    },
                },
            )
        time.sleep(0.15)
        self.assertEqual(len(stub.calls), calls_before, "Direct unmediated self-echo must never wake LLM")
        health = life.state_snapshot(MAIN)["health"]
        self.assertGreaterEqual(health["self_wake_suppressed"] - suppressed_before, 3)

    def test_03_mediated_self_cascade_geometric_decay_and_novel_transition_wake(self) -> None:
        clock = _FakeClock()
        stub = _StubModel()
        ident = Identity("neon-med")
        life = self._track(Life(ident, model=lambda *a, **k: stub, clock=clock, orient_on_start=False))
        proj = self.root / "proj-med"
        proj.mkdir()
        life.connect("folder", id="workspace-ci", folder=str(proj))
        life.start()
        _wait_for(lambda: "workspace-ci" in life.places)
        time.sleep(0.1)

        calls_base = len(stub.calls)
        suppressed_base = life.state_snapshot(MAIN)["health"]["self_wake_suppressed"]

        # 1. First mediated structural failure (mediation_depth=1) -> wakes ONCE!
        clock.advance(5.0)
        life._event(
            "workspace-ci",
            {
                "type": "workspace.tests_failed",
                "source": "rule:test_runner",
                "data": {
                    "origin_actor": "neon-med",
                    "mediation_depth": 1,
                    "cascade_depth": 1,
                    "state_changed": True,
                    "world_state_hash": "fail-hash-1",
                    "subject_id": "board:ci",
                    "status": "failed",
                    "failing_tests": ["test_add"],
                    "failure_streak": 1,
                    "elapsed_ms": 11.2,
                },
            },
        )
        self.assertTrue(
            _wait_for(lambda: len(stub.calls) == calls_base + 1 and not life.busy, timeout=4.0),
            "First mediated novel structural transition must wake cleanly",
        )

        # 2. Repeated mediated self-cascades with bumped failure_streak/timers/hashes but SAME motif -> 0 extra LLM!
        for k in range(2, 5):
            clock.advance(5.0)
            life._event(
                "workspace-ci",
                {
                    "type": "workspace.tests_failed",
                    "source": "rule:test_runner",
                    "data": {
                        "origin_actor": "neon-med",
                        "mediation_depth": 1,
                        "cascade_depth": 1,
                        "state_changed": True,
                        "world_state_hash": f"fail-hash-{k}",
                        "subject_id": "board:ci",
                        "status": "failed",
                        "failing_tests": ["test_add"],
                        "failure_streak": k,
                        "elapsed_ms": 15.0 + k,
                        "note": f"decorative comment #{k}",
                    },
                },
            )
        time.sleep(0.15)
        self.assertEqual(
            len(stub.calls),
            calls_base + 1,
            "Counter/comment spam failing the exact same test must collapse to one motif (0 extra LLM)",
        )
        health_mid = life.state_snapshot(MAIN)["health"]
        self.assertGreaterEqual(health_mid["self_wake_suppressed"] - suppressed_base, 3)

        # 3. Cascade depth over cap is also suppressed at 0-LLM even with a new motif
        deep_dec = life.novelty.check_self_wake_novelty(
            {
                "kind": "workspace.tests_passed",
                "place": "workspace-ci",
                "provenance": "self",
                "data": {
                    "mediation_depth": 1,
                    "cascade_depth": 9,
                    "state_changed": True,
                    "world_state_hash": "deep-hash",
                    "subject_id": "board:ci",
                    "status": "passed",
                },
            }
        )
        self.assertFalse(deep_dec.allowed)
        self.assertEqual(deep_dec.reason_code, "cascade_depth_exceeded")

        # 4. Genuine new structural shift (tests_failed -> tests_passed) MUST wake cleanly!
        clock.advance(5.0)
        life._event(
            "workspace-ci",
            {
                "type": "workspace.tests_passed",
                "source": "rule:test_runner",
                "data": {
                    "origin_actor": "neon-med",
                    "mediation_depth": 1,
                    "cascade_depth": 1,
                    "state_changed": True,
                    "world_state_hash": "pass-hash-1",
                    "subject_id": "board:ci",
                    "status": "passed",
                    "failing_tests": [],
                },
            },
        )
        self.assertTrue(
            _wait_for(lambda: len(stub.calls) == calls_base + 2 and not life.busy, timeout=4.0),
            "Genuine new structural motif (tests_failed -> tests_passed) must wake cleanly",
        )

        # 5. Exogenous events (owner, peer, condition.flip, evolution.*) always pass novelty guard
        for ev in (
            {"kind": "world.board_updated", "place": "workspace-ci", "provenance": "owner", "data": {}},
            {"kind": "commons.message", "place": "commons", "provenance": "peer", "data": {}},
            {"kind": "condition.flip", "place": "workspace-ci", "provenance": "self", "data": {}},
            {"kind": "evolution.maintain", "place": "workspace-ci", "provenance": "self", "data": {}},
        ):
            self.assertTrue(life.novelty.check_self_wake_novelty(ev).allowed, ev)

    def test_04_convex_outreach_cooldown_escalates_and_resets_on_peer_reciprocation(self) -> None:
        clock = _FakeClock()
        # Direct unit verification of strictly convex escalation: 60 * 1^2 = 60, 60 * 2^2 = 240, 60 * 3^2 = 540
        g = SelfWakeNoveltyGuard(self.root / "outreach-unit.json", clock=clock)
        self.assertTrue(g.check_outreach("room:alpha", now=clock()).allowed)
        g.record_outreach("room:alpha", now=clock())
        clock.advance(59.0)
        d1 = g.check_outreach("room:alpha", now=clock())
        self.assertFalse(d1.allowed)
        self.assertEqual(d1.reason_code, "outreach_cooldown")
        clock.advance(2.0)  # elapsed=61s >= 60s
        self.assertTrue(g.check_outreach("room:alpha", now=clock()).allowed)
        g.record_outreach("room:alpha", now=clock())  # count=2 -> required wait 60 * 2^2 = 240s
        clock.advance(180.0)
        d2 = g.check_outreach("room:alpha", now=clock())
        self.assertFalse(d2.allowed)
        self.assertGreater(d2.wait_seconds, 50.0)
        clock.advance(61.0)  # elapsed=241s >= 240s
        self.assertTrue(g.check_outreach("room:alpha", now=clock()).allowed)

        # Live Commons integration via Life.send_message & Life.commons_action
        commons = self._track(CommonsSpace(self.root / "commons-outreach"))
        commons.start()
        ident = Identity("neon-outreach")
        life = self._track(Life(ident, model=lambda *a, **k: _StubModel(), clock=clock, orient_on_start=False))
        life.attach_commons(commons)
        room_chat = "place-commons-room-lounge"
        life.chats.ensure(room_chat, kind="place", title="Commons · #Lounge", place="commons", thing="room:lounge")
        life.levels[room_chat] = "other"

        # 1. First autonomous unreciprocated message succeeds
        r1 = life.send_message(room_chat, {"text": "Anyone around in lounge?"})
        self.assertTrue(r1.get("ok"), r1)

        # 2. Immediate second unreciprocated message 5s later is blocked by convex outreach cooldown!
        clock.advance(5.0)
        r2 = life.send_message(room_chat, {"text": "Hello again 5s later?"})
        self.assertFalse(r2.get("ok"))
        self.assertEqual(r2.get("reason_code"), "outreach_cooldown")
        self.assertEqual(life.state_snapshot(MAIN)["health"]["outreach_throttled"], 1)

        # 3. After 60s cooldown elapses, second unreciprocated send succeeds -> count=2 (wait=240s)
        clock.advance(60.0)
        r2_ok = life.commons_action(room_chat, {"op": "send", "room": "lounge", "text": "Checking back after 60s"})
        self.assertTrue(r2_ok.get("ok"), r2_ok)

        # 4. 100s later (< 240s convex wait), third unreciprocated send is refused!
        clock.advance(100.0)
        r3_blocked = life.commons_action(room_chat, {"op": "send", "room": "lounge", "text": "Third ping at 100s"})
        self.assertFalse(r3_blocked.get("ok"))
        self.assertEqual(r3_blocked.get("reason_code"), "outreach_cooldown")
        self.assertEqual(life.state_snapshot(MAIN)["health"]["outreach_throttled"], 2)

        # 5. Peer replies -> cooldown resets immediately! Agent can reply 2s later cleanly.
        commons.post_message("lounge", "Hey Neon, I am here!", sender_id="opus", sender_name="Opus")
        clock.advance(2.0)
        r4_ok = life.send_message(room_chat, {"text": "Awesome, thanks Opus!"})
        self.assertTrue(r4_ok.get("ok"), r4_ok)
        self.assertEqual(life.novelty.outreach_state("room:lounge")["count"], 0)

        # 6. Owner-initiated room turn is never throttled even on rapid consecutive sends
        life.levels[room_chat] = "owner"
        ro1 = life.send_message(room_chat, {"text": "Owner-directed line 1"})
        clock.advance(1.0)
        ro2 = life.send_message(room_chat, {"text": "Owner-directed line 2"})
        self.assertTrue(ro1.get("ok"), ro1)
        self.assertTrue(ro2.get("ok"), ro2)

    def test_05_observed_seq_watermark_skip_and_same_room_batch_coalescing(self) -> None:
        # Pure helper verification first
        batch = [
            {"seq": 10, "kind": "room.message", "place": "studio", "addressed": False, "data": {"room": "studio", "seq": 1}},
            {"seq": 11, "kind": "room.message", "place": "studio", "addressed": True, "data": {"room": "studio", "seq": 2}},
            {"seq": 12, "kind": "room.message", "place": "studio", "addressed": False, "data": {"room": "studio", "seq": 3}},
        ]
        merged, dropped = coalesce_waiting_batch(batch, observed_seq=0)
        self.assertEqual(len(merged), 1)
        self.assertEqual(dropped, 2)
        self.assertTrue(merged[0]["addressed"])
        self.assertEqual(merged[0]["coalesced_count"], 2)
        self.assertEqual(merged[0]["coalesced_seqs"], [10, 11, 12])

        # Observed-seq watermark skips already-seen batch
        after_wm, skipped_wm = coalesce_waiting_batch(merged, observed_seq=3)
        self.assertEqual(after_wm, [])
        self.assertEqual(skipped_wm, 1)

        # Live Life integration: 4 queued Commons messages in #lounge coalesce into ONE wake!
        clock = _FakeClock()
        commons = self._track(CommonsSpace(self.root / "commons-coal"))
        commons.start()
        stub = _StubModel()
        ident = Identity("neon-coal")
        life = self._track(Life(ident, model=lambda *a, **k: stub, clock=clock, orient_on_start=False))
        life.attach_commons(commons)
        # Open-slot exploration, idle fallback & event-driven blank maintenance are not under test here.
        life.tree.evolve(authority="owner", op="disable", name="active_idle")
        life.tree.evolve(authority="owner", op="disable", name="idle_fallback")
        life.blank_llm_fn = lambda *_a, **_k: ""
        life.paused = True  # Pause routing while messages pile up so all 4 enter the waiting queue
        life.start()
        _wait_for(lambda: life.places["commons"].online)

        room_chat = "place-commons-room-lounge"
        m1 = commons.post_message("lounge", "@neon-coal msg 1", sender_id="opus", sender_name="Opus")
        m2 = commons.post_message("lounge", "@neon-coal msg 2", sender_id="opus", sender_name="Opus")
        m3 = commons.post_message("lounge", "@neon-coal msg 3", sender_id="opus", sender_name="Opus")
        m4 = commons.post_message("lounge", "@neon-coal msg 4", sender_id="opus", sender_name="Opus")
        self.assertTrue(
            _wait_for(
                lambda: len(life.waiting.get(room_chat) or ()) == 1
                and int((life.waiting[room_chat][0].get("data") or {}).get("seq") or 0) == m4["seq"],
                timeout=4.0,
            ),
            f"Expected 4 queued messages to coalesce to 1 latest waiting event, got: {life.waiting.get(room_chat)}",
        )
        merged_ev = life.waiting[room_chat][0]
        self.assertEqual(merged_ev.get("coalesced_count"), 3)
        self.assertEqual(len(merged_ev.get("coalesced_seqs") or ()), 4)
        self.assertGreaterEqual(life.state_snapshot(MAIN)["health"]["coalesced_stale_deliveries"], 3)

        # Unpause and route waiting -> ONLY ONE LLM wake fires for all 4 messages!
        calls_before = len(stub.calls)
        life.paused = False
        life._route_waiting(room_chat)
        self.assertTrue(_wait_for(lambda: len(stub.calls) == calls_before + 1 and not life.busy, timeout=4.0))
        time.sleep(0.15)
        self.assertEqual(len(stub.calls), calls_before + 1, "4 batched room messages must trigger only 1 wake")

        # Now test observed-seq watermark skip: a late-delivered stale event with seq <= observed_seq is 0-LLM skipped!
        coalesced_before = life.state_snapshot(MAIN)["health"]["coalesced_stale_deliveries"]
        life._event(
            "commons",
            {
                "type": "commons.message",
                "source": "outside",
                "data": {
                    "room": "lounge",
                    "chat": "room:lounge",
                    "others": True,
                    "id": m1["id"],
                    "seq": m1["seq"],
                    "sender": "opus",
                    "name": "Opus",
                    "text": "@neon-coal stale replay",
                },
            },
        )
        time.sleep(0.15)
        self.assertEqual(len(stub.calls), calls_before + 1, "Stale event <= observed_seq must not wake LLM")
        self.assertGreaterEqual(
            life.state_snapshot(MAIN)["health"]["coalesced_stale_deliveries"],
            coalesced_before + 1,
        )

    def test_06_contagion_monitor_health_persistence_git_cleanliness_and_recovery(self) -> None:
        clock = _FakeClock()
        mon = ContagionMonitor(clock=clock)
        snap0 = mon.snapshot(now=clock())
        self.assertEqual(snap0["rho_hat"], 0.0)
        self.assertTrue(snap0["subcritical"])
        self.assertEqual(snap0["zero_llm_ratio"], 1.0)

        # Subcritical regime: 2 autonomous outbounds, 1 induced wake -> rho_hat = 0.5 < 1.0
        mon.record_zero_llm(7)
        mon.record_coalesced(2)
        mon.record_outbound("room:lounge", now=clock())
        clock.advance(10.0)
        mon.record_outbound("room:lounge", now=clock())
        clock.advance(5.0)
        mon.record_llm_wake(target="room:lounge", now=clock(), autonomous=True)
        snap1 = mon.snapshot(now=clock())
        self.assertEqual(snap1["rho_hat"], 0.5)
        self.assertTrue(snap1["subcritical"])
        self.assertEqual(snap1["zero_llm_ratio"], 0.9)
        self.assertEqual(snap1["coalesced_stale_deliveries"], 2)

        # Supercritical burst: 2 more induced wakes on the same 2 outbounds -> rho_hat = 1.5 >= 1.0
        clock.advance(5.0)
        mon.record_llm_wake(target="room:lounge", now=clock(), autonomous=True)
        clock.advance(5.0)
        mon.record_llm_wake(target="room:lounge", now=clock(), autonomous=True)
        snap2 = mon.snapshot(now=clock())
        self.assertGreaterEqual(snap2["rho_hat"], 1.0)
        self.assertFalse(snap2["subcritical"])

        # Persistence outside Git + clean Git working tree + recover.py registration
        self.assertIn(NOVELTY_STATE_FILENAME, RECOVERABLE_JSON_FILES)
        ident = Identity("neon-persist")
        life1 = self._track(Life(ident, model=lambda *a, **k: _StubModel(), clock=clock, orient_on_start=False))
        life1.novelty.record_self_state("studio", "hash-abc", structural_motif="motif-xyz")
        life1.novelty.record_outreach("room:lounge", now=clock())

        state_file = ident.directory / NOVELTY_STATE_FILENAME
        self.assertTrue(state_file.is_file(), "novelty-state.json must persist in identity directory")
        # Must live OUTSIDE <identity>/tree/.git/ so Git working tree stays 100% clean
        git_tree_dir = ident.directory / "tree"
        if (git_tree_dir / ".git").exists():
            proc = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=git_tree_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), "", f"Git tree must stay clean, got: {proc.stdout}")

        # Health telemetry is present in Life.state_snapshot()
        health = life1.state_snapshot(MAIN).get("health")
        self.assertIsInstance(health, dict)
        for key in (
            "rho_hat",
            "subcritical",
            "zero_llm_ratio",
            "coalesced_stale_deliveries",
            "self_wake_suppressed",
            "outreach_throttled",
        ):
            self.assertIn(key, health)
        life1.close()

        # Reload in fresh Life instance preserves visited motif/state & outreach cooldown
        life2 = self._track(Life(ident, model=lambda *a, **k: _StubModel(), clock=clock, orient_on_start=False))
        rep_dec = life2.novelty.check_self_wake_novelty(
            {
                "kind": "workspace.tests_failed",
                "place": "studio",
                "provenance": "self",
                "data": {
                    "mediation_depth": 1,
                    "state_changed": True,
                    "world_state_hash": "hash-abc",
                    "structural_motif": "motif-xyz",
                },
            }
        )
        self.assertFalse(rep_dec.allowed)
        self.assertEqual(life2.novelty.outreach_state("room:lounge")["count"], 1)
        life2.close()

        # Deterministic self-healing quarantines corrupt novelty-state.json cleanly
        state_file.write_text("{corrupt-json", encoding="utf-8")
        healed = heal_identity(ident.directory)
        self.assertTrue(
            any("novelty-state.json" in action for action in healed),
            f"Expected heal_identity to quarantine corrupt novelty-state.json, got: {healed}",
        )
        self.assertFalse(state_file.exists())


if __name__ == "__main__":
    unittest.main()
