"""M5 settlement on the real Life, world, behavior tree and equilibrium clock."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import helpers  # noqa: F401
from harness_agent.memory import state
from harness_agent.places.commons import CommonsSpace
from harness_agent.runtime.life import MAIN, Job, Life
from harness_agent.tree.settlement import EvolutionSettler
from harness_agent.tree.tree_git import EXT_NEXTGEN_NODES
from test_evolution_closure_invariants import _ManualClock, _no_model


class TestEventSettlement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, HARNESS_HOME=tmp.name, HARNESS_DATA=tmp.name))
        self.clock = _ManualClock()
        self.commons = CommonsSpace(Path(tmp.name) / "commons", clock=self.clock)
        self.addCleanup(self.commons.close)
        self.ident = state.create("event-settlement")
        self._start()

    def _start(self):
        self.life = Life(self.ident, clock=self.clock, orient_on_start=False)
        self.life.start()
        self.life.paused = True
        self.addCleanup(self.life.close)
        self.life.attach_commons(self.commons, connect_place=False)
        self.maint = self.life.maintenance

    def _post(self):
        job = Job("wake", MAIN, node="cognitive_world_probe")
        job.started = self.clock()
        self.life._stamp_wake_dispatch(job)
        msg = self.commons.post_message("lounge", "question", sender_id=self.ident.id, sender_name=self.ident.name)
        self.life._record_settled_turn_episode(
            MAIN, job, [{"kind": "world.changed", "place": "commons"}],
            [{"event": "action", "verb": "life__commons"}],
            has_substantive_work=True, ended_silently=False,
        )
        return msg["id"]

    def _record(self, **kwargs):
        return self.maint.record_settled_episode(
            branch="unhandled_world", world_version=self.life.world.version,
            trigger_event={"kind": "world.heartbeat"}, **kwargs,
        )

    def _ready(self):
        return self.life._view(chat=MAIN, now=self.clock())["facts"]["settled_unmaintained_episodes"]

    def test_reply_immediately_ready_and_observation_is_pure(self):
        msg = self._post()
        self.assertEqual(self._ready(), 0, "the wake's own post cannot close its window")
        self.assertFalse(self.maint.has_due_settlement(self.clock()))
        self.commons.post_message("lounge", "answer", sender_id="bob", sender_name="Bob", reply_to=msg)
        before = self.maint.state_path.read_bytes()
        for _ in range(2):
            self.assertTrue(self.maint.has_due_settlement(self.clock()))
            self.assertEqual(self._ready(), 1)
        self.assertEqual(self.maint.state_path.read_bytes(), before)
        (out,) = self.maint.settle_due_wakes(blank_runner=_no_model)
        self.assertEqual((out["gain"], out["y_k"]), (1, 1))
        self.assertIsNone(self.maint.next_settlement_deadline())
        self.assertFalse(self.maint.has_due_settlement(self.clock()))
        self.assertEqual(self.maint.settle_due_wakes(blank_runner=_no_model), [])

    def test_non_list_verdict_settles_real_reply_once(self):
        msg = self._post()
        self.commons.post_message("lounge", "answer", sender_id="bob", sender_name="Bob", reply_to=msg)
        self.assertTrue(self.maint.has_due_settlement(self.clock()))
        dyn = self.life.tree.dynamics
        branch = "cognitive_world_probe"
        before = dyn.ensure_node(branch, now=self.clock()).slow_weight

        def runner(request):
            return '{"settlements":1}' if "event" not in request else ""

        result = self.maint.maintain_from_settled_episodes(blank_runner=runner)
        (row,) = result["settlements"]
        self.assertEqual((row["episode_id"], row["gain"], row["y_k"]), (1, 1, 1))
        after = dyn.state_of(branch).slow_weight
        self.assertGreater(after, before)
        self.assertFalse(self.maint.has_due_settlement(self.clock()))
        self.assertIsNone(self.maint.next_settlement_deadline())
        self.assertEqual(self._ready(), 0)
        retry = self.maint.maintain_from_settled_episodes(blank_runner=runner)
        self.assertNotIn("settlements", retry)
        self.assertEqual(dyn.state_of(branch).slow_weight, after)
        self.assertEqual(len(self.maint.state_snapshot()["settler"]["settled"]), 1)

    def test_invalid_ids_do_not_alias_or_abort_valid_verdicts(self):
        msg = self._post()
        self.commons.post_message("lounge", "answer", sender_id="bob", sender_name="Bob", reply_to=msg)
        second = self._post()
        self.commons.post_message("lounge", "second answer", sender_id="bob", sender_name="Bob", reply_to=second)
        reply = """{"settlements":[
            {"episode_id":true,"gain":0}, {"episode_id":1.5,"gain":0},
            {"episode_id":1e309,"gain":0}, {"episode_id":[1],"gain":0},
            {"episode_id":2,"gain":0}
        ]}"""
        rows = self.maint.settle_due_wakes(blank_runner=lambda req: reply)
        self.assertEqual([(r["episode_id"], r["gain"]) for r in rows], [(1, 1), (2, 0)])
        self.assertFalse(self.maint.has_due_settlement(self.clock()))

    def test_frozen_deadlines_restart_and_inclusive_timeout(self):
        dyn = self.life.tree.dynamics
        dyn.target_wake_rate = 1 / 80
        self._post()
        start = self.clock()
        self.assertEqual(self.maint.next_settlement_deadline(), start + 80)
        self.clock.advance(1)
        dyn.target_wake_rate = 1 / 10
        self._post()
        self.life.close()
        self._start()
        self.assertEqual(self.maint.next_settlement_deadline(), start + 11)
        self.clock.advance(9)
        self.assertFalse(self.maint.has_due_settlement(self.clock()))
        self.clock.advance(1)
        self.assertTrue(self.maint.has_due_settlement(self.clock()))
        (out,) = self.maint.settle_due_wakes(blank_runner=_no_model)
        self.assertEqual((out["episode_id"], out["y_k"]), (2, 0))
        self.assertEqual(self.maint.next_settlement_deadline(), start + 80)
        self.assertFalse(self.maint.has_due_settlement(self.clock()))
        self.clock.advance(69)
        (out,) = self.maint.settle_due_wakes(blank_runner=_no_model)
        self.assertEqual((out["episode_id"], out["y_k"]), (1, 0))
        self.assertIsNone(self.maint.next_settlement_deadline())

    def test_delay_override_only_fills_missing_deadline(self):
        self.life.tree.dynamics.target_wake_rate = 0.0
        self._post()
        data = self.maint.state_snapshot()["settler"]
        (row,) = data["pending"]
        self.assertEqual(row["deadline_ts"], self.clock() + 1 / 1e-6)
        row["deadline_ts"] = self.clock() + 30
        self.assertEqual(EvolutionSettler.from_state(data, default_delay_s=7).pending()[0].deadline_ts,
                         self.clock() + 30)
        del row["deadline_ts"]
        self.assertEqual(EvolutionSettler.from_state(data, default_delay_s=7).pending()[0].deadline_ts,
                         self.clock() + 7)

    def test_local_silent_and_failed_wakes_are_terminal(self):
        self._record(was_silent=True)
        self._record(verbs=["life__remember"], has_substantive_work=True)
        self._record(status="error")
        self._record(status="failed")
        self.assertTrue(self.maint.has_due_settlement(self.clock()))
        self.assertEqual(self._ready(), 4)
        result = self.maint.maintain_from_settled_episodes(blank_runner=_no_model)
        rows = result["settlements"]
        self.assertEqual([r["episode_id"] for r in rows], [1, 2, 3, 4])
        self.assertTrue(all(r["net_reward"] < 0 for r in rows))
        self.assertEqual(self._ready(), 0)
        self.assertIsNone(self.maint.next_settlement_deadline())
        self.assertEqual(self.maint.snapshot()["valuable_wakes"], 1)
        self.assertEqual(self.maint.snapshot()["wasted_wakes"], 1)

    def test_growth_tracks_out_of_order_credit_across_restart(self):
        msg = self._post()
        self._record(was_silent=True)
        first = self.maint.maintain_from_settled_episodes(blank_runner=_no_model)
        self.assertEqual([r["episode_id"] for r in first["settlements"]], [2])
        self.assertEqual(self.maint.snapshot()["valuable_wakes"], 0)
        self.assertEqual(self.maint.snapshot()["wasted_wakes"], 1)
        self.assertEqual(self._ready(), 0)
        self.life.close()
        self._start()
        self.commons.post_message("lounge", "answer", sender_id="bob", sender_name="Bob", reply_to=msg)
        self.assertEqual(self._ready(), 1)
        second = self.maint.maintain_from_settled_episodes(blank_runner=_no_model)
        self.assertEqual([(r["episode_id"], r["gain"]) for r in second["settlements"]], [(1, 1)])
        self.assertEqual(self.maint.snapshot()["valuable_wakes"], 1)
        self.assertEqual(self.maint.snapshot()["wasted_wakes"], 1)
        self.assertEqual(self._ready(), 0)
        self.assertEqual(self.maint.maintain_from_settled_episodes(blank_runner=_no_model)["reason"],
                         "no_settled_episodes")

    def test_pending_only_does_not_feed_growth_or_expire_on_actorless_changes(self):
        self._post()
        before = self.life.world.version
        self.life.world.advance_clock(self.clock.advance(1))
        events = self.life.world.trajectory_since(before, agent_id=self.ident.id)["events"]
        self.assertTrue(any(not e.get("actor") for e in events))
        self.assertFalse(self.maint.has_due_settlement(self.clock()))
        self.assertEqual(self._ready(), 0)
        res = self.maint.maintain_from_settled_episodes(blank_runner=_no_model)
        self.assertEqual(res["reason"], "no_settled_episodes")
        self.assertEqual(self.maint.snapshot()["last_blank_episode_id"], 0)
        self.assertEqual(len(self.maint.state_snapshot()["settler"]["pending"]), 1)

    def test_one_tick_drains_ready_growth_beyond_one_prompt(self):
        self.life.blank_llm_fn = _no_model
        for _ in range(9):
            self._record(was_silent=True)
        self.life.paused = False
        self.life._tick()
        self.assertFalse(self.maint.has_due_settlement(self.clock()))
        self.assertIsNone(self.maint.next_settlement_deadline())
        self.assertEqual(self._ready(), 0)
        snap = self.maint.snapshot()
        self.assertEqual(snap["last_blank_episode_id"], 9)
        self.assertEqual(snap["wasted_wakes"], 9)
        self.assertEqual(snap["blank_maintenance_runs"], 2)
        self.life._tick()
        self.assertEqual(self.maint.snapshot()["blank_maintenance_runs"], 2)

    def test_growth_reports_the_successful_tail_batch(self):
        for _ in range(9):
            self._record(was_silent=True)

        def runner(request):
            if len(request["event"]["data"]["settled_episodes"]) > 1:
                return '{"action":"none"}'
            return json.dumps({
                "action": "solidify_reflex", "node_name": "quiet_heartbeat",
                "when": {"event": "world.heartbeat"}, "do": {"nothing": True},
                "about": "Ignore routine heartbeats",
            })

        result = self.maint.run_evolve_blank(MAIN, args={"blank_runner": runner})
        first, tail = result["growth_batches"]
        self.assertFalse(first["solidified"])
        self.assertTrue(tail["solidified"], tail["reason"])
        self.assertIsNotNone(self.life.tree.node("quiet_heartbeat"))
        self.assertTrue(result["solidified"])
        for field in ("node_name", "action", "reason", "commit_sha"):
            self.assertEqual(result[field], tail[field])
        self.assertEqual(len(result["settlements"]), 9)
        self.assertEqual(self._ready(), 0)

    def test_idle_defaults_preserve_both_existing_dispatch_paths(self):
        tree = self.life.tree.clone_memory()
        for name, parent, event in (
            ("custom_quiet", "cognitive_branches", "world.custom"),
            ("absorbed_change", "awake_own", "world.changed"),
        ):
            tree.add(name, when={"event": event}, do={"nothing": True}, parent=parent,
                     order=90.0, kind="leaf", about="Handle a known change", authority="owner")
        now = self.clock()
        for weight in (0.5, 1.8):
            tree.dynamics.set_slow_weight("cognitive_world_probe", weight, now=now, persist=False)
            for kind, expected in (("world.custom", "custom_quiet"), ("world.changed", "absorbed_change")):
                with self.subTest(weight=weight, kind=kind):
                    event = {"kind": kind, "scope": "world", "place": "ops", "data": {}}
                    view = self.life._view(event, chat=MAIN, now=now)
                    view["facts"].update(asleep=False, paused=False, busy=False, chat_busy=False,
                                         proactive_mode="on", pace_ok=True, idle_backoff_ok=True)
                    self.assertEqual(tree.judge_tick(view, record_use=False).primary["node"], expected)

    def test_seed_gates(self):
        nodes = {n["name"]: n for n in EXT_NEXTGEN_NODES}
        maintenance = nodes["evolution_blank_maintenance"]
        self.assertNotIn("chat_quiet_seconds", json.dumps(maintenance["when"]))
        self.assertNotIn("cooldown", maintenance.get("decorator", {}))
        for name in ("body_idle_settle", "cognitive_world_probe"):
            self.assertNotIn("drive_gte", json.dumps(nodes[name]["when"]))
            self.assertNotIn("refractory", nodes[name].get("decorator", {}))
        self.assertEqual(nodes["cognitive_branches"]["selection"], "modulated")
        self.assertEqual(nodes["body_idle_settle"]["when"], {"event": "world.idle"})
        self.assertIn({"event": "world.idle"}, nodes["cognitive_world_probe"]["when"]["all"])
        self.assertEqual(nodes["idle_fallback"]["selection"], "modulated")
        awake_order = self.life.tree.node("awake_own")["order"]
        self.assertLess(nodes["cognitive_branches"]["order"], awake_order)
        self.assertGreater(nodes["idle_fallback"]["order"], awake_order)
        for name in ("body_idle_settle", "cognitive_world_probe"):
            self.assertEqual(nodes[name]["parent"], "idle_fallback")
