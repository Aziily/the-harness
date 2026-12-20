"""Finite witnesses for the WorldEngine contracts, not a proof of unbounded reachability."""

import json
import math
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from harness_agent.places.commons import CommonsFileConflict, CommonsSpace
from harness_agent.places.world_engine import LocalRule, WorldEngine


class WorldEngineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "world.json"
        self.now = 0.0
        self.world = WorldEngine(self.path, clock=lambda: self.now)

    def reload(self):
        self.world = WorldEngine(self.path, clock=lambda: self.now)
        return self.world

    def data(self, eid):
        return self.world.get_entity(eid).data

    def test_no_capacity_refusal_or_feed_eviction(self):
        w = self.world
        for i in range(310):
            ent, meta = w.upsert_entity(f"x:{i}", "node", data={"value": i})
            self.assertTrue(meta["ok"] and meta["changed"])
            self.assertEqual(ent.data["value"], i)
        for i in range(30):
            w.record_feed_item("rss", str(i), title="item", emit_rules=False)
        snap = self.reload().snapshot()
        self.assertEqual(snap["entity_count"], 340)
        self.assertNotIn("entity_cap", snap)
        self.assertEqual(self.data("feed:rss:0")["title"], "item")
        self.assertEqual(
            [self.data(f"x:{i}")["value"] for i in range(310)], list(range(310))
        )

    def test_diamond_cycle_and_tail(self):
        w = self.world
        # Dependency edges go in both directions across kinds. A is in a cycle.
        edges = {
            "x": ["agent:b"],
            "agent:a": ["x"],
            "y": ["x"],
            "agent:b": ["agent:a", "y"],
        }
        prev = "agent:b"
        for i in range(40):
            edges[str(i)] = [prev]
            prev = str(i)
        for key, deps in edges.items():
            kind = "agent" if key.startswith("agent:") else "node"
            w.upsert_entity(key, kind, data={"depends_on": deps})
        w.step_rules({"kind": "world.entity_changed", "entity_id": "x"})
        self.assertEqual(self.data("agent:b")["stale_deps"], ["agent:a", "y"])
        self.assertEqual(self.data("agent:a")["stale_deps"], ["x"])
        self.assertEqual(self.data("x").get("unread_count", 0), 0)
        for key in set(edges) - {"x"}:
            self.assertEqual(self.data(key)["unread_count"], 1)
        w.sync_agent("a", busy=True)
        self.assertTrue(self.data("agent:a")["busy"])
        self.assertEqual(self.data("agent:a")["depends_on"], ["x"])
        self.assertEqual(self.data("x")["stale_deps"], ["agent:b"])
        self.assertEqual(self.data("agent:b")["unread_count"], 2)
        self.assertEqual(self.data(prev)["unread_count"], 2)
        self.assertEqual(w._state.cascade_truncations, 0)
        self.assertEqual(self.reload().get_entity(prev).data["unread_count"], 2)

    def test_symmetry_under_kind_exchange(self):
        def collide(kinds):
            w = WorldEngine(clock=lambda: 0)
            for key, kind, source in zip(("a", "b", "c"), kinds, ("c", "a", "b")):
                w.upsert_entity(key, kind, data={"depends_on": [source]})
            w.step_rules({"kind": "world.action", "entity_id": "a", "cost": 3})
            return [w.get_entity(e).data for e in "abc"]

        result = collide(["agent", "object", "agent"])
        self.assertEqual(result, collide(["object", "agent", "object"]))
        self.assertEqual(result[0]["load"], 3)
        self.assertEqual(result[2]["stale_deps"], ["b"])

    def test_consumption_timeouts_and_refusal(self):
        w = self.world
        w.upsert_entity("agent:a", "agent", data={"deadline": 3, "load_tau": 1})
        w.upsert_entity("job", "job", data={"depends_on": ["agent:a"], "deadline": 4})
        w.step_rules({"kind": "world.action", "actor": "a", "cost": 2, "place": "repo"})
        self.assertTrue(self.data("agent:a")["busy"])
        self.assertEqual(self.data("job")["unread_count"], 1)
        self.now = 3
        w.advance_clock(3)
        self.assertTrue(self.data("agent:a")["timed_out"])
        self.assertFalse(self.data("agent:a")["busy"])
        self.assertLess(self.data("agent:a")["load"], 1)
        self.assertFalse(self.data("job").get("timed_out"))
        w.advance_clock(4)
        self.assertTrue(self.data("job")["timed_out"])
        old = w.version
        self.assertTrue(
            w.check_boundary("write", actor="a", authorized=False, place="repo")[
                "refused"
            ]
        )
        self.assertTrue(w.record_shared_file("../x", sender="a")["refused"])
        self.assertIsNone(w.get_entity("shared_file:../x"))
        tr = self.reload().trajectory_since(old, agent_id="a")
        self.assertEqual(tr["agent_state"]["boundary_refusals"], 2)
        self.assertEqual(
            sum(e["kind"] == "world.boundary_refused" for e in tr["events"]), 2
        )

    def test_replay_after_cutoff_with_real_peer_and_later_conflict(self):
        w = self.world
        for k in "abc":
            w.sync_agent(k, emit_rules=False)
        w.upsert_entity(
            "job", "job", data={"depends_on": ["room:lab"]}, place="commons"
        )
        w.upsert_entity(
            "agent:a", "agent", data={"depends_on": ["job"]}, place="commons"
        )
        w.record_room_activity("lab", seq=1, sender="a", message_id="one")
        start = w.version
        self.now = 2
        w.record_room_activity(
            "lab",
            seq=2,
            sender="b",
            message_id="two",
            reply_to="one",
            reply_to_actor="a",
        )
        mid = w.version
        middle = self.data("agent:a")
        # Keep entity count fixed but evict the reply from the notification
        # ring. Test against the input sequence, not two equally truncated reads.
        count = len(w.list_entities())
        self.now = 2.5
        for index in range(305):
            w.step_rules(
                {
                    "kind": "world.action",
                    "actor": "a",
                    "index": index,
                    "place": "commons",
                    "cost": 1,
                }
            )
        self.assertEqual(len(w.list_entities()), count)
        self.now = 3
        w.step_rules(
            {
                "kind": "world.conflict",
                "place": "commons",
                "actor": "c",
                "other_actor": "a",
                "entity_id": "room:lab",
                "expected_version": 1,
                "actual_version": 2,
            }
        )
        end = w.version
        for eid in ("room:lab", "agent:a", "agent:c"):
            self.assertEqual(self.data(eid)["conflict"]["actual_version"], 2)
        self.assertNotIn("conflict", self.data("agent:b"))
        all_rows = w.trajectory_since(start, agent_id="a", place="commons")
        w = self.reload()
        self.assertTrue(w._state.event_log)
        self.assertFalse(any(e.get("message_id") == "two" for e in w._state.event_log))
        first = w.trajectory_since(start, agent_id="a", place="commons", until_ts=2)
        self.assertEqual((first["from_version"], first["to_version"]), (start, mid))
        self.assertEqual(first["agent_state"], middle)
        self.assertNotIn("conflict", first["agent_state"])
        replies = [e for e in first["events"] if e["kind"] == "world.room_updated"]
        self.assertEqual(
            [
                (e["actor"], e["message_id"], e["reply_to"], e["reply_to_actor"])
                for e in replies
            ],
            [("b", "two", "one", "a")],
        )
        self.assertTrue(any(e["entity_id"] == "agent:a" for e in first["events"]))
        self.assertTrue(
            all(start < e["version"] <= mid and e["ts"] == 2 for e in first["events"])
        )
        second = w.trajectory_since(first["to_version"], agent_id="a", place="commons")
        self.assertEqual(second["to_version"], end)
        self.assertEqual(
            [e["index"] for e in second["events"] if e["kind"] == "world.action"],
            list(range(305)),
        )
        self.assertEqual(
            [e["actor"] for e in second["events"] if e["kind"] == "world.conflict"],
            ["c"],
        )
        self.assertFalse(
            any(e["kind"] == "world.room_updated" for e in second["events"])
        )
        self.assertTrue(
            any(e["kind"] == "world.rule.conflict" for e in second["events"])
        )
        self.assertTrue(all(e["version"] > mid for e in second["events"]))
        self.assertEqual(first["events"] + second["events"], all_rows["events"])
        self.assertEqual(
            w.trajectory_since(start, agent_id="a", place="elsewhere")["events"], []
        )
        self.assertEqual(
            w.trajectory_since(start, agent_id="c", until_ts=2)["events"], []
        )
        second["agent_state"].clear()
        self.assertIn("conflict", w.trajectory_since(end, agent_id="a")["agent_state"])

    def test_silent_updates_zero_deletion_and_late_arrival(self):
        w = self.world
        w.sync_agent("a", busy=False, emit_rules=False)
        v0 = w.version
        self.now = 5
        w.sync_agent("a", busy=True, emit_rules=False)
        self.now = 2  # clock rollback must not backdate a later version
        w.step_rules({"kind": "world.error", "actor": "a", "ts": 1, "reason": "late"})
        self.now = 8
        w.remove_entity("agent:a")
        w = self.reload()
        early = w.trajectory_since(0, agent_id="a", until_ts=0)
        self.assertEqual(early["to_version"], v0)
        self.assertFalse(early["agent_state"]["busy"])
        self.assertEqual(w.trajectory_since(0, until_ts=4)["to_version"], v0)
        mid = w.trajectory_since(v0, agent_id="a", until_ts=5)
        self.assertTrue(mid["agent_state"]["busy"])
        self.assertTrue(
            any(e["reason"] == "late" and e["ts"] == 5 for e in mid["events"])
        )
        self.assertIsNone(w.trajectory_since(0, agent_id="a")["agent_state"])

    def test_history_exceeds_notification_ring_and_excludes_echoes(self):
        w = self.world
        callbacks = []
        w.subscribe("a", callbacks.append)
        w.sync_agent("a", emit_rules=False)
        w.sync_agent("b", emit_rules=False)
        for i in range(1, 135):
            self.now = i
            w.record_room_activity("lab", seq=i, sender="a" if i % 2 else "b")
        self.assertFalse(any(e["actor"] == "a" for e in callbacks))
        self.assertFalse(any(e["actor"] == "a" for e in w.pending_for("a")))
        events = self.reload().trajectory_since(0)["events"]
        self.assertEqual(
            [e["seq"] for e in events if e["kind"] == "world.room_updated"],
            list(range(1, 135)),
        )

    def test_structural_growth(self):
        # The isomorphism invariant is the multiset of in/out degrees of a path.
        w = WorldEngine(clock=lambda: 0)
        w.sync_agent("root", emit_rules=False)
        previous = "agent:root"
        shapes = set()
        for i in range(32):
            eid = f"node:{i}"
            w.upsert_entity(eid, "node", data={"depends_on": [previous]})
            w.step_rules({"kind": "world.entity_changed", "entity_id": "agent:root"})
            entities = w.list_entities()
            deps = [e.data.get("depends_on", []) for e in entities]
            shapes.add(
                tuple(
                    sorted(
                        (
                            len(e.data.get("depends_on", [])),
                            sum(e.entity_id in d for d in deps),
                        )
                        for e in entities
                    )
                )
            )
            self.assertEqual(w.get_entity(eid).data["unread_count"], 1)
            previous = eid
        self.assertEqual(len(shapes), 32)

    def test_repeated_custom_rule_fact_does_not_spin(self):
        w = self.world

        def reflect(engine, event):
            return [{"kind": "ping", "entity_id": "x", "version": event["version"] + 1}]

        w.register_rule(LocalRule("reflect", ("ping", "start"), reflect))
        result = w.step_rules({"kind": "start"})
        self.assertEqual(len(result), 1)
        self.assertEqual(w._state.cascade_truncations, 0)

    def test_concurrent_writers(self):
        w = self.world
        with ThreadPoolExecutor(4) as pool:
            list(
                pool.map(
                    lambda i: w.record_room_activity(f"room{i}", seq=1, sender=str(i)),
                    range(16),
                )
            )
        events = w.trajectory_since(0)["events"]
        self.assertEqual(
            len([e for e in events if e["kind"] == "world.room_updated"]), 16
        )
        self.assertEqual(
            [e["version"] for e in events], sorted(e["version"] for e in events)
        )

    def test_file_edits_are_coalesced_after_filtering_echoes(self):
        w = self.world
        sent = {aid: [] for aid in "abc"}
        for aid, received in sent.items():
            w.sync_agent(aid, emit_rules=False)
            w.subscribe(aid, received.append)
        for i, aid in enumerate("bab"):
            w.record_shared_file("plan.md", sender=aid, sha256=str(i))
        for aid, expected in zip("abc", ["bb", "a", "bab"]):
            self.assertFalse(any(e["actor"] == aid for e in sent[aid]))
            for kind in ("world.rule.artifact_collided", "world.rule.quality_stale"):
                self.assertEqual(
                    [e["actor"] for e in sent[aid] if e["kind"] == kind], list(expected)
                )
                pending = [e for e in w.pending_for(aid) if e["kind"] == kind]
                self.assertEqual([e["actor"] for e in pending], [expected[-1]])
        self.assertEqual(self.data("artifact:plan.md")["edit_count"], 3)
        version = w.version
        w.advance_watermark("a", version)
        w.advance_watermark("a", version - 1)
        w = self.reload()
        self.assertEqual(w.pending_for("a"), [])
        self.assertEqual(w.watermark_for("a"), version)
        self.assertTrue(w.pending_for("b"))
        self.assertEqual(
            w.trajectory_since(0, agent_id="a")["agent_state"]["observed_version"],
            version,
        )
        self.assertEqual(
            len(
                [
                    e
                    for e in w.trajectory_since(0)["events"]
                    if e["kind"] == "world.shared_file_changed"
                ]
            ),
            3,
        )

    def test_room_notifications_ack_the_whole_wave_even_at_equal_times(self):
        w = self.world
        for aid in "ab":
            w.sync_agent(aid, emit_rules=False)
        w.upsert_entity("index", "node", data={"depends_on": ["room:lab"]})
        w.upsert_entity("tail", "node", data={"depends_on": ["index"]})
        start = w.version
        delivered = []
        w.subscribe("b", delivered.append)
        self.now = 1
        waves = []
        for seq in (1, 2):
            result = w.record_room_activity("lab", seq=seq, sender="a")
            end = w.version
            source = result["entity"]["version"]
            self.assertLess(source, end)
            self.assertEqual(w.get_entity("tail").version, end)
            waves.append((end, result["events"]))
            (peer,) = [
                e for e in result["events"] if e["kind"] == "world.peer_observed"
            ]
            self.assertEqual(peer["version"], end)
            self.assertEqual(peer["source_version"], source)
            self.assertIn(peer, delivered)
            for event in result["events"]:
                self.assertEqual((event["version"], event["world_seq"]), (end, end))
                # One invocation rewrites both the actor and the index. Each
                # receipt still identifies its own revision, not the last one.
                self.assertEqual(
                    event["source_version"], w.get_entity(event["entity_id"]).version
                )

        (mid, first), (end, second) = waves
        self.assertLess(mid, end)
        self.assertEqual([e["version"] for e in delivered], [mid, mid, end, end])
        pending = w.pending_for("b")
        self.assertEqual(len(pending), 2)
        self.assertTrue(
            all(e["version"] == end and e["coalesced_count"] == 1 for e in pending)
        )
        self.assertEqual(w.pending_for("a"), [])
        self.assertEqual(w._state.event_log, first + second)
        self.assertEqual(
            [c["version"] for c in w.snapshot()["recent_collisions"]],
            [
                e["version"]
                for e in first + second
                if e["kind"].startswith("world.rule.")
            ],
        )
        # Caller-owned results must not alias durable history or the unread ring.
        second[0]["version"] = -1
        for engine in (w, self.reload()):
            self.assertEqual(engine.pending_for("b"), pending)
            self.assertEqual(engine.trajectory_since(start, until_ts=0)["events"], [])
            full = engine.trajectory_since(start, until_ts=1)
            tail = engine.trajectory_since(mid)
            self.assertEqual(full["to_version"], end)
            self.assertEqual(
                [e["version"] for e in full["events"]],
                [mid] * (1 + len(first)) + [end] * (1 + len(second)),
            )
            self.assertEqual(tail["events"], full["events"][1 + len(first) :])
            self.assertEqual(tail["events"][0]["seq"], 2)
            self.assertEqual(tail["events"][1:], engine._state.event_log[len(first) :])
        w = self.world
        w.advance_watermark("b", mid)
        self.assertTrue(w.pending_for("b"))
        w.advance_watermark("b", end)
        self.assertEqual(w.pending_for("b"), [])

    def test_ack_history_at_one_version_survives_restart_without_new_events(self):
        w = self.world
        w.sync_agent("a", emit_rules=False)
        w.sync_agent("b", emit_rules=False)
        self.now = 1
        w.record_room_activity("lab", seq=1, sender="b")
        end = w.version
        entity = w.get_entity("agent:a")
        history = w.trajectory_since(0)
        callbacks = []
        w.subscribe("b", callbacks.append)
        self.now = 2
        w.advance_watermark("a", entity.version)
        self.now = 3
        w.advance_watermark("a", end)
        w.advance_watermark("b", end)
        self.now = 4
        before = self.path.read_bytes()
        for ack in (end, end - 1):
            self.assertEqual(w.advance_watermark("a", ack), end)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(callbacks, [])
        for engine in (w, self.reload()):
            self.assertEqual(engine.version, end)
            self.assertEqual(engine.trajectory_since(0), history)
            self.assertEqual(engine.watermark_for("b"), end)
            current = engine.get_entity("agent:a")
            self.assertEqual(current.version, entity.version)
            self.assertEqual(current.updated_at, entity.updated_at)
            self.assertEqual(current.data["observed_version"], end)
            self.assertEqual(engine.pending_for("a"), [])
            for cutoff, expected in [(1, 0), (2, entity.version), (3, end)]:
                view = engine.trajectory_since(end, agent_id="a", until_ts=cutoff)
                self.assertEqual(view["agent_state"]["observed_version"], expected)
                self.assertEqual(view["to_version"], end)
                self.assertEqual(view["events"], [])
            self.assertFalse(engine.sync_agent("a")["changed"])

    def test_ack_before_registration_persists_without_creating_an_entity(self):
        w = self.world
        w.record_room_activity("lab", seq=1, sender="b")
        end = w.version
        w.advance_watermark("a", end)
        w = self.reload()
        self.assertEqual(w.version, end)
        self.assertEqual(w.watermark_for("a"), end)
        self.assertIsNone(w.get_entity("agent:a"))
        self.assertIsNone(w.trajectory_since(end, agent_id="a")["agent_state"])
        self.assertEqual(w.sync_agent("a")["entity"]["data"]["observed_version"], end)

    def test_ack_save_failure_restores_state_and_unread(self):
        w = self.world
        w.sync_agent("a", emit_rules=False)
        w.record_room_activity("lab", seq=1, sender="b")
        unread = w.pending_for("a")
        self.assertTrue(unread)
        self.now = 2
        with patch(
            "harness_agent.places.world_engine.atomic_write", side_effect=OSError
        ):
            self.assert_wave_rollback(
                lambda: w.advance_watermark("a", w.version), OSError
            )
        self.assertEqual(w.pending_for("a"), unread)

    def test_delivery_to_observer_is_not_a_reply(self):
        w = self.world
        for aid in "abc":
            w.sync_agent(aid, emit_rules=False)
        w.record_room_activity(
            "lab", seq=1, sender="a", members=list("abc"), message_id="q"
        )
        start = w.version
        w.record_room_activity(
            "lab", seq=2, sender="b", message_id="r", reply_to="q", reply_to_actor="a"
        )
        self.assertTrue(w.pending_for("c"))
        self.assertEqual(w.watermark_for("c"), 0)
        self.assertEqual(w.trajectory_since(start, agent_id="c")["events"], [])
        self.assertTrue(
            any(
                e["actor"] == "b"
                for e in w.trajectory_since(start, agent_id="a")["events"]
            )
        )
        self.assertEqual(
            len([e for e in w.pending_for("c") if e["kind"] == "world.peer_observed"]),
            1,
        )

    def assert_wave_rollback(self, action, error=ValueError):
        w = self.world
        callbacks = []
        w.subscribe("b", callbacks.append)
        before = self.path.read_bytes()
        state = w.snapshot()
        entities = w.list_entities()
        history = w.trajectory_since(0)
        agent_view = w.trajectory_since(0, agent_id="a")
        unread = w.pending_for("b")
        seq = w._event_seq
        with self.assertRaises(error):
            action()
        self.assertEqual(callbacks, [])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(w._event_seq, seq)
        self.assertEqual(w.snapshot(), state)
        # Extension registrations are process-local. Compare all persisted
        # fields against the original bytes, including the notification ring.
        for engine in (w, WorldEngine(self.path, clock=lambda: self.now)):
            self.assertEqual(engine._state.to_persisted_dict(), json.loads(before))
            self.assertEqual(engine.list_entities(), entities)
            self.assertEqual(engine.trajectory_since(0), history)
            self.assertEqual(engine.trajectory_since(0, agent_id="a"), agent_view)
            self.assertEqual(engine.pending_for("b"), unread)

    def test_failed_tick_does_not_publish_a_partial_change(self):
        w = self.world
        w.upsert_entity(
            "agent:a", "agent", data={"load": 1, "load_at": 0, "load_tau": 10}
        )
        w.upsert_entity("bad", "job", data={"load": 1, "load_tau": 0})
        self.assert_wave_rollback(lambda: w.advance_clock(20))
        self.assertEqual(w.version, 2)
        w.remove_entity("bad")
        w.advance_clock(20)
        self.assertAlmostEqual(self.data("agent:a")["load"], math.exp(-2))

    def test_invalid_cost_is_atomic_even_for_an_unknown_actor(self):
        w = self.world
        w.sync_agent("a", emit_rules=False)
        w.record_room_activity("existing", seq=1, sender="a")
        self.assertTrue(w.pending_for("b"))
        for actor in ("a", "unknown"):
            for cost in (-1, math.inf, math.nan):
                with self.subTest(actor=actor, cost=cost):
                    event = {"kind": "world.action", "actor": actor, "cost": cost}
                    self.assert_wave_rollback(lambda event=event: w.step_rules(event))

    def test_late_failure_discards_staged_notifications_and_revisions(self):
        w = self.world
        w.sync_agent("a", emit_rules=False)
        w.sync_agent("b", emit_rules=False)

        # The room and its first notifications already exist in the staged
        # wave when the extension fails. No partial writes may survive.
        def fail(engine, _event):
            engine.advance_watermark("b", engine.version)
            engine.upsert_entity("partial", "job", data={"stage": 1})
            raise ValueError("rejected")

        w.register_rule(LocalRule("fault", ("world.rule.room_active",), fail))
        self.assert_wave_rollback(
            lambda: w.record_room_activity("lab", seq=1, sender="a")
        )
        w.unregister_rule("fault")
        callbacks = []
        w.subscribe("b", callbacks.append)
        w.record_room_activity("lab", seq=1, sender="a")
        self.assertEqual(
            sum(e["kind"] == "world.rule.room_active" for e in callbacks), 1
        )
        self.assertEqual(w.watermark_for("b"), 0)
        self.assertIsNone(w.get_entity("partial"))

    def test_persistence_failure_after_rule_evaluation_discards_wave(self):
        w = self.world
        w.sync_agent("a", emit_rules=False)
        w.sync_agent("b", emit_rules=False)

        # An actual unsupported JSON payload fails during the final save.
        def invalid(engine, _event):
            engine.upsert_entity("bad", "job", data={"invalid": {1, 2}})
            return []

        w.register_rule(LocalRule("invalid", ("world.rule.room_active",), invalid))
        self.assert_wave_rollback(
            lambda: w.record_room_activity("lab", seq=1, sender="a"), TypeError
        )

    def test_actor_cycle_does_not_turn_own_action_into_unread(self):
        w = self.world
        w.upsert_entity("agent:a", "agent", data={"depends_on": ["job"]})
        w.upsert_entity("job", "object", data={"depends_on": ["agent:a"]})
        w.step_rules({"kind": "world.action", "actor": "a", "cost": 2})
        self.assertEqual(self.data("job")["unread_count"], 1)
        self.assertEqual(self.data("agent:a").get("unread_count", 0), 0)

    def test_stale_version_marks_both_writers_without_replacing_content(self):
        w = self.world
        for aid in "ab":
            w.sync_agent(aid, emit_rules=False)
        w.record_shared_file("plan.md", sender="a", sha256="original")
        eid = "shared_file:plan.md"
        current = w.get_entity(eid).version
        w.step_rules(
            {
                "kind": "world.entity_changed",
                "actor": "b",
                "entity_id": eid,
                "expected_version": current - 1,
                "place": "commons",
            }
        )
        for key in (eid, "agent:a", "agent:b"):
            self.assertEqual(self.data(key)["conflict"]["actual_version"], current)
        self.assertEqual(w.get_entity(eid).content_hash, "original")
        self.assertEqual(self.data(eid)["author"], "a")

    def test_urls_are_not_topics_but_visible_link_labels_are(self):
        w = self.world
        w.record_room_activity("blog", title="Daily", seq=1)
        for i, summary in enumerate(
            [
                "https://host.test/posts/Topic_(Blog)",
                "https://example.com/search?tags[]=blog",
                "[info](https://example.test/Topic_(Blog))",
                "[Blog](https://example.test/info)",
            ]
        ):
            result = w.record_feed_item("rss", str(i), title="Redis", summary=summary)
            found = any(
                "room:blog" in e.get("related_entities", ()) for e in result["events"]
            )
            self.assertEqual(found, i == 3)

    def test_real_file_refresh_preserves_dependency_graph_and_raw_digest(self):
        w = self.world
        folder = self.path.parent
        f = folder / "plan.txt"
        f.write_bytes(b"first\r\n")
        w.sync_agent("a", emit_rules=False)
        eid = "file:repo:plan.txt"
        w.upsert_entity(eid, "file", place="repo", data={"depends_on": ["agent:a"]})
        w.upsert_entity(
            "quality:repo", "quality", place="repo", data={"depends_on": [eid]}
        )
        w.upsert_entity(
            "agent:b", "agent", place="repo", data={"depends_on": ["quality:repo"]}
        )
        first = w.record_folder_files("repo", folder, ["plan.txt"])
        self.assertEqual(self.data("agent:b")["unread_count"], 1)
        w.sync_agent("a", busy=True)
        self.assertEqual(self.data("agent:b")["unread_count"], 2)
        self.assertEqual(
            w.get_entity(eid).content_hash, first["file_hashes"]["plan.txt"]
        )
        self.assertEqual(
            w.record_folder_files("repo", folder, ["plan.txt"])["changed_files"], []
        )
        f.write_bytes(b"second\r\n")
        w.record_folder_files("repo", folder, ["plan.txt"])
        self.reload()
        self.assertEqual(self.data("agent:b")["unread_count"], 3)
        self.assertEqual(self.data(eid)["depends_on"], ["agent:a"])

    def test_shared_file_peer_response_not_unrelated_broadcast(self):
        w = self.world
        for aid in "abc":
            w.sync_agent(aid, emit_rules=False)
        w.record_shared_file("plan.md", sender="a", sha256="first")
        start = w.version
        w.record_shared_file("plan.md", sender="b", sha256="second")
        w.record_shared_file("other.md", sender="c", sha256="third")
        events = self.reload().trajectory_since(start, agent_id="a", place="commons")[
            "events"
        ]
        self.assertEqual(
            [e["actor"] for e in events if e["kind"] == "world.shared_file_changed"],
            ["b"],
        )
        self.assertFalse(any(e["kind"] == "world.peer_observed" for e in events))

    def test_distinct_extension_facts_still_have_a_limit(self):
        w = WorldEngine(max_cascade_events=4)

        def generate(_engine, event):
            return [{"kind": "ping", "index": event["index"] + 1}]

        w.register_rule(LocalRule("generate", ("ping",), generate))
        result = w.step_rules({"kind": "ping", "index": 0})
        self.assertEqual([e["index"] for e in result], [1, 2, 3, 4])
        self.assertEqual(w._state.cascade_truncations, 1)

    def commons(self):
        space = CommonsSpace(self.path.parent / "commons", clock=lambda: self.now)
        self.addCleanup(space.close)
        return space

    def test_real_reply_is_not_notification_fanout_or_same_room_chatter(self):
        space = self.commons()
        w = space.world_engine
        for aid in "abc":
            space.register_member(aid, aid)
        # C has spoken here too. Neither past activity nor fan-out is a reply.
        space.post_message("lounge", "unrelated-C", sender_id="c", sender_name="c")
        question = space.post_message(
            "lounge", "private-question", sender_id="a", sender_name="a"
        )
        start = w.version
        self.now = 1
        reply = space.post_message(
            "lounge",
            "private-answer",
            sender_id="b",
            sender_name="b",
            reply_to=question["id"],
        )
        mid = w.version
        self.now = 2
        space.post_message("lounge", "unrelated-B", sender_id="b", sender_name="b")
        raw = w.trajectory_since(start)["events"]
        self.assertEqual(
            [e["kind"] for e in raw if e.get("reply_to_actor") == "a"],
            ["world.room_updated"],
        )
        self.assertTrue(
            any(
                e["kind"] == "world.peer_observed"
                and e["actor"] == "b"
                and {"a", "c"}.issubset(e["target_agents"])
                for e in raw
            )
        )

        def messages(aid):
            return [
                e
                for e in w.trajectory_since(start, agent_id=aid, place="commons")[
                    "events"
                ]
                if e["kind"] == "world.room_updated"
            ]

        self.assertEqual(messages("c"), [])
        self.assertEqual([e["message_id"] for e in messages("a")], [reply["id"]])
        (actual,) = messages("a")
        self.assertEqual(
            (actual["actor"], actual["reply_to"], actual["reply_to_actor"]),
            ("b", question["id"], "a"),
        )
        self.assertEqual(len(messages("b")), 2)
        self.assertNotIn("reply_to", messages("b")[-1])
        self.assertNotIn("reply_to_actor", messages("b")[-1])
        self.assertEqual(
            w.trajectory_since(start, agent_id="a", until_ts=1)["to_version"], mid
        )
        saved = w.state_path.read_text(encoding="utf8")
        for secret in (
            "private-question",
            "private-answer",
            "unrelated-B",
            "reply_preview",
            "excerpt",
        ):
            self.assertNotIn(secret, saved)

    def test_real_overwrite_and_failed_cas_have_distinct_receipts(self):
        space = self.commons()
        w = space.world_engine
        for aid in "abc":
            space.register_member(aid, aid)
        first = space.write_file("plan.md", "alpha", sender_id="a", sender_name="a")
        start = w.version
        self.now = 1
        second = space.write_file(
            "plan.md",
            "charlie",
            sender_id="c",
            sender_name="c",
            expected_sha=first["sha256"],
        )
        end = w.version
        self.now = 2
        with self.assertRaises(CommonsFileConflict):
            space.write_file(
                "plan.md",
                "failed",
                sender_id="b",
                sender_name="b",
                expected_sha=first["sha256"],
            )
        self.assertEqual(w.version, end)
        self.assertEqual(w.trajectory_since(end)["events"], [])
        self.assertEqual(w.trajectory_since(start, agent_id="b")["events"], [])
        for aid in "ac":
            events = w.trajectory_since(start, agent_id=aid, place="commons")["events"]
            (collision,) = [
                e for e in events if e["kind"] == "world.rule.artifact_collided"
            ]
            self.assertEqual(
                (collision["actor"], collision["authors"], collision["edit_count"]),
                ("c", ["a", "c"], 2),
            )
            self.assertTrue(collision["multi_author"])
            self.assertFalse(any(e["kind"] == "world.conflict" for e in events))
        self.assertEqual(
            w.get_entity("shared_file:plan.md").content_hash, second["sha256"]
        )
        self.assertEqual(w.get_entity("artifact:plan.md").data["last_actor"], "c")

    def test_silent_hydration_and_later_watermark_preserve_prior_snapshot(self):
        space = self.commons()
        w = space.world_engine
        for aid in "ab":
            space.register_member(aid, aid)
        question = space.post_message(
            "lounge", "question", sender_id="a", sender_name="a"
        )
        space.write_file("x.md", "sample", sender_id="a", sender_name="a")
        start = w.version
        self.now = 2
        answer = space.post_message(
            "lounge", "answer", sender_id="b", sender_name="b", reply_to=question["id"]
        )
        before = w.trajectory_since(start, agent_id="a", until_ts=2)
        self.assertEqual(before["agent_state"]["observed_version"], 0)
        self.assertEqual(
            [e["reply_to"] for e in before["events"] if e.get("reply_to_actor") == "a"],
            [question["id"]],
        )
        mid = w.version
        self.now = 3
        w.advance_watermark("a", mid)
        after = w.get_entity("agent:a").data
        self.assertEqual(after["observed_version"], mid)
        room, file = [
            w.get_entity(eid).data for eid in ("room:lounge", "shared_file:x.md")
        ]
        self.assertEqual(room["last_message_id"], answer["id"])
        self.assertEqual(room["last_sender"], "b")
        space.close()
        self.now = 4
        restarted = self.commons().world_engine
        self.assertEqual(restarted.get_entity("room:lounge").data, room)
        self.assertEqual(restarted.get_entity("shared_file:x.md").data, file)
        self.assertEqual(restarted.get_entity("agent:a").data, after)
        self.assertEqual(
            restarted.trajectory_since(start, agent_id="a", until_ts=2), before
        )
        self.assertEqual(
            restarted.trajectory_since(mid, agent_id="a")["agent_state"], after
        )
        self.assertEqual(restarted.trajectory_since(mid)["events"], [])
        self.assertEqual(restarted.pending_for("a"), [])

    def test_bound_message_lookup_rejects_mismatched_receipts(self):
        space = self.commons()
        q = space.post_message("lounge", "question", sender_id="a", sender_name="a")
        r = space.post_message(
            "lounge", "answer", sender_id="b", sender_name="b", reply_to=q["id"]
        )
        for mid, seq, sender in (
            (r["id"], r["seq"] + 1, "b"),
            (r["id"], r["seq"], "c"),
            ("missing", r["seq"], "b"),
        ):
            w = WorldEngine(commons_space=space)
            w.record_room_activity(
                "lounge",
                seq=seq,
                sender=sender,
                message_id=mid,
                reply_to=q["id"],
                reply_to_actor="a",
            )
            self.assertEqual(w.trajectory_since(0, agent_id="a")["events"], [])
            self.assertFalse(
                any("reply_to" in e for e in w.trajectory_since(0)["events"])
            )

    def test_metadata_only_refresh_does_not_erase_or_reassign_attribution(self):
        w = self.world
        w.record_room_activity("lab", seq=5, sender="a", message_id="five")
        w.record_shared_file("x.md", sha256="abc", size=3, sender="a")
        for key in ("room:lab", "shared_file:x.md"):
            ent = w.get_entity(key)
            w.upsert_entity(
                key,
                ent.kind,
                source=ent.source,
                place=ent.place,
                # A file keeps its byte digest. Structured room data gets a new hash.
                content_hash=ent.data.get("sha256", ""),
                data={**ent.data, "depends_on": ["test"], "priority": 2},
            )
        start = w.version
        w.record_room_activity("lab", seq=5, emit_rules=False)
        w.record_shared_file("x.md", sha256="abc", size=3, emit_rules=False)
        self.assertEqual(w.version, start)
        self.assertEqual(self.data("room:lab")["priority"], 2)
        self.assertEqual(self.data("shared_file:x.md")["author"], "a")
        w.record_room_activity("lab", seq=6, emit_rules=False)
        w.record_shared_file("x.md", sha256="def", size=3, emit_rules=False)
        self.assertFalse(self.data("room:lab")["last_message_id"])
        self.assertFalse(self.data("room:lab")["last_sender"])
        self.assertFalse(self.data("shared_file:x.md")["author"])
        self.assertEqual(self.data("shared_file:x.md")["depends_on"], ["test"])
        self.assertEqual(self.reload().trajectory_since(start)["events"], [])
