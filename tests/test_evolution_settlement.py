"""Settlement invariants using the real world journal, tree predicates and dynamics."""

import json
import unittest
from copy import deepcopy
from dataclasses import replace

from harness_agent.places.world_engine import WorldEngine
from harness_agent.tree.dynamics import CognitiveDynamics
from harness_agent.tree.settlement import EvolutionSettler, PendingWake
from harness_agent.tree.tree_git import T_MIN_NODES


class SettlementTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.world = WorldEngine(clock=lambda: self.now)
        for actor in ("alice", "bob"):
            self.world.sync_agent(actor, emit_rules=False)
        self.world.record_room_activity("lab", seq=1, sender="alice", message_id="q")
        self.wake = PendingWake(
            episode_id=1,
            chat="room:lab",
            branch="explore",
            trigger_event={
                "kind": "commons.message",
                "place": "commons",
                "data": {"room": "lab"},
            },
            verbs=("post",),
            precursor_nodes=("observe", "posture"),
            world_version=self.world.version,
            wake_ts=self.now,
            deadline_ts=self.now + 30,
            has_substantive_work=True,
            context_nodes=("context",),
        )
        self.queue = EvolutionSettler()
        self.dynamics = CognitiveDynamics()
        self.dynamics.passive_nodes = frozenset({"posture"})
        self.dynamics.record_wake(self.now, woke=True, node_name=self.wake.branch)

    def read(self, version, chat):
        self.assertEqual((version, chat), (self.wake.world_version, self.wake.chat))
        return self.world.trajectory_since(
            version, agent_id="alice", place="commons", until_ts=self.now
        )

    def restart(self):
        self.queue = EvolutionSettler.from_state(
            json.loads(json.dumps(self.queue.to_state()))
        )

    def reply(self):
        self.now += 5
        self.world.record_room_activity(
            "lab",
            seq=2,
            sender="bob",
            message_id="answer",
            reply_to="q",
            reply_to_actor="alice",
        )

    def test_cover_replays_active_paths_without_running_actions(self):
        event = self.wake.trigger_event
        cover = self.queue.is_coverable
        # A raw event must not implicitly run the seed's wake-context injectors.
        self.assertEqual(cover(T_MIN_NODES, event), (False, ""))
        guard = {
            "name": "group",
            "kind": "selector",
            "when": {"event": "commons.message"},
        }
        leaf = {
            "name": "handle",
            "parent": "group",
            "when": {"event": "*", "match": {"room": "lab"}},
        }
        for answer in (
            {"nothing": True},
            {"inject": {"text": "lab"}},
            {"skill": "inspect"},
        ):
            nodes = [dict(leaf, do=answer), guard]
            before = deepcopy((nodes, event))
            self.assertEqual(cover(nodes, event), (True, "handle"))
            self.assertEqual((nodes, event), before)
            self.assertFalse(cover(nodes, dict(event, own=True))[0])
        for change in (
            {"enabled": False},
            {"stage": "shadow"},
            {"when": {"always": False}},
        ):
            self.assertFalse(cover([nodes[0], {**guard, **change}], event)[0])
        self.assertFalse(cover([guard, dict(nodes[0], enabled=False)], event)[0])
        self.assertFalse(cover([guard, dict(leaf, do={"wake": True})], event)[0])
        maintenance = {
            "name": "self_maintenance",
            "kind": "parallel",
            "when": {"always": True},
        }
        self.assertFalse(
            cover(
                [maintenance, dict(guard, parent="self_maintenance"), nodes[0]], event
            )[0]
        )

    def test_delayed_reply_restart_and_one_positive_settlement(self):
        self.queue.enqueue(self.wake)
        self.assertEqual(
            self.queue.collect_due(self.now, read_consequences=self.read), []
        )
        self.restart()
        self.assertEqual(self.queue.pending(), [self.wake])
        self.reply()
        [(pending, trajectory)] = self.queue.collect_due(
            self.now, read_consequences=self.read
        )
        self.assertEqual(trajectory["events"][0]["reply_to"], "q")
        self.assertEqual(self.queue.pending(), [])
        self.assertEqual(
            self.queue.collect_due(self.now, read_consequences=self.read), []
        )
        self.assertEqual(self.world.watermark_for("alice"), 0)
        # A checkpoint between dequeue and scoring cannot lose the episode.
        self.restart()
        self.assertEqual(
            self.queue.collect_due(self.now, read_consequences=self.read),
            [(pending, trajectory)],
        )
        inputs = {
            "tree_nodes": [],
            "dynamics": self.dynamics,
            "consequences": trajectory,
            "gain": True,
            "now": self.now,
        }
        outcome = self.queue.settle(pending, **inputs)
        self.assertEqual(outcome.consequences, trajectory)
        self.assertEqual(outcome.y_k, 1)
        self.assertTrue(outcome.should_absorb)
        self.assertEqual(outcome.net_reward, 1 - self.dynamics.marginal_cost(self.now))
        self.assertGreater(outcome.chain_result["explore"], 1)
        self.assertGreater(outcome.chain_result["observe"], 1)
        self.assertNotIn("posture", outcome.chain_result)
        self.restart()
        self.queue.enqueue(pending)
        self.assertEqual(self.queue.pending(), [])
        again = self.queue.settle(pending, **inputs)
        self.assertFalse(again.should_absorb)
        for node, weight in outcome.chain_result.items():
            self.assertEqual(self.dynamics.current_weight(node, now=self.now), weight)

    def test_deadline_inclusive_and_no_gain(self):
        later = replace(self.wake, episode_id=2, deadline_ts=self.wake.deadline_ts + 1)
        self.queue.enqueue(later)
        self.queue.enqueue(self.wake)
        self.restart()
        self.now = self.wake.deadline_ts
        [(pending, trajectory)] = self.queue.collect_due(
            self.now, read_consequences=self.read
        )
        self.assertEqual(pending, self.wake)
        self.assertEqual(trajectory["events"], [])
        self.assertEqual(self.queue.pending(), [later])
        outcome = self.queue.settle(
            pending,
            tree_nodes=[],
            dynamics=self.dynamics,
            consequences=trajectory,
            gain=0,
            now=self.now,
        )
        self.assertFalse(outcome.should_absorb)
        self.assertLess(outcome.net_reward, 0)
        self.assertEqual(self.queue.collect_due(self.now + 2)[0][0], later)
        self.assertEqual(self.queue.pending(), [])

    def test_covered_gain_costs_the_branch_and_active_precursor(self):
        self.reply()
        trajectory = self.read(self.wake.world_version, self.wake.chat)
        nodes = [
            {
                "name": "handle",
                "when": {"event": "commons.message"},
                "do": {"skill": "inspect"},
            }
        ]
        cost = self.dynamics.marginal_cost(self.now)
        outcome = self.queue.settle(
            self.wake,
            tree_nodes=nodes,
            dynamics=self.dynamics,
            consequences=trajectory,
            gain=1,
            now=self.now,
        )
        self.assertEqual(
            (outcome.gain, outcome.coverable, outcome.cover_leaf), (1, True, "handle")
        )
        self.assertEqual(outcome.y_k, 0)
        self.assertFalse(outcome.should_absorb)
        self.assertEqual(outcome.marginal_cost, cost)
        self.assertEqual(outcome.net_reward, -cost)
        self.assertLess(outcome.net_reward, 0)
        self.assertLess(
            outcome.chain_result["explore"], outcome.chain_result["observe"]
        )
        self.assertLess(outcome.chain_result["observe"], 1)
        self.assertIsNone(self.dynamics.state_of("posture"))
