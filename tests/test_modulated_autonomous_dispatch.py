"""Contract tests: autonomous wakes compete inside one modulated selector (`paced_own`).

- Fresh seeds and migrated live trees run `paced_own` (budget gate: proactive on & pace_ok) as a
  modulated competition over `intention_due`, `thought_momentum`, `unhandled_world`, `active_idle`
  and every custom/learned child, which keep their place and declared order (tie-break only).
- Branches written for the current event outrank generic ones, silence absorbers (`nothing`)
  outrank wakes of the same specificity, and within a tier drive decides (a `body` rest competes
  on drive), so positive reinforcement makes a branch win the next competition.
- Declared pacing is a soft `refractory` (fatigue time constant) solved by the flip clock, not a
  wall-clock cooldown; open-loop tension brings the branch back sooner.
- Posture/silence nodes never enter the causal chain; sub-baseline weights recover over time.
- Migration of a legacy tree keeps every custom node byte-identical.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest import TestCase, mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "tests"),
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "external-agents"),
    str(_ROOT / "packages" / "workspace"),
    str(_ROOT / "packages" / "app"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import helpers  # noqa: F401, E402
from harness_agent.memory.state import Identity  # noqa: E402
from harness_agent.places.chats import MAIN  # noqa: E402
from harness_agent.runtime.life_tree import _LifeTreeMixin  # noqa: E402
from harness_agent.tree import migration  # noqa: E402
from harness_agent.tree.dynamics import (  # noqa: E402
    REFRACTORY_THRESHOLD,
    CognitiveDynamics,
    tau_for_refractory,
)
from harness_agent.tree.reactions import Tree  # noqa: E402
from harness_agent.tree.tree_git import (  # noqa: E402
    COMPETITION_MEMBERS,
    COMPETITION_SELECTOR,
    RULE_AUTONOMOUS_NODES,
    THOUGHT_MOMENTUM_NODE,
    T_MIN_NODES,
    write_node_file,
)

_FREE_FACTS = {
    "asleep": False,
    "paused": False,
    "busy": False,
    "chat_busy": False,
    "place_thread_busy": False,
    "proactive_mode": "on",
    "pace_ok": True,
    "learning_mode": "off",
    "chat_others": False,
    "has_pending_work": False,
    "calendar_active_block": False,
    "free_slot_minutes": 60,
    "idle_settled": False,
    "fault_backoff_active": False,
    "idle_backoff_ok": True,
    "owner_active": False,
    "desktop_input_active": False,
}


def _view(now: float, event: dict | None = None, *, loops=(), **facts) -> dict:
    return {"event": event, "facts": {**_FREE_FACTS, **facts}, "now": now, "loops": list(loops)}


def _taken(tree: Tree, view: dict, *, record_use: bool = False) -> list[str]:
    return [t["node"] for t in tree.tick(view, record_use=record_use).taken]


class ModulatedAutonomousDispatchTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(
            os.environ,
            {"HARNESS_DATA": str(self.root / "data"), "HARNESS_HOME": str(self.root / "home")},
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _nodes(self, tree: Tree) -> dict[str, dict]:
        return {n["name"]: n for n in tree.data["nodes"]}

    # 1 ─ seed layout ────────────────────────────────────────────────────────────
    def test_fresh_seed_puts_autonomous_wakes_in_one_modulated_competition(self):
        ident = Identity("seed-layout")
        tree = Tree(ident)
        nodes = self._nodes(tree)
        comp = nodes[COMPETITION_SELECTOR]
        self.assertEqual(COMPETITION_SELECTOR, "paced_own")
        self.assertEqual(comp["parent"], "awake_own")
        self.assertEqual(comp.get("selection"), "modulated")
        self.assertEqual(nodes["cognitive_branches"].get("selection"), "modulated")
        for name in COMPETITION_MEMBERS:
            self.assertEqual(nodes[name]["parent"], COMPETITION_SELECTOR, name)
        for n in nodes.values():
            if n.get("parent") == COMPETITION_SELECTOR:
                self.assertNotIn("cooldown", n.get("decorator") or {}, n["name"])
        self.assertEqual(nodes["active_idle"]["decorator"], {"refractory": 1200.0})
        self.assertNotIn("refractory", nodes["cognitive_world_probe"].get("decorator", {}))
        # Owner-direct and hard safety stay outside the competition, ahead of the budget gate.
        self.assertEqual(nodes["owner_message"]["parent"], "dispatch")
        self.assertLess(nodes["owner_message"]["order"], nodes["awake_own"]["order"])
        self.assertEqual(migration.doctor(ident)["status"], "current")
        self.assertFalse(migration.doctor(ident)["modulated_dispatch_pending"])

    # 2 ─ specificity, then drive; reinforcement wins the next competition ───────
    def test_event_specific_branch_beats_generic_even_with_lower_drive(self):
        tree = Tree(Identity("specificity"))
        tree.dynamics.set_slow_weight("active_idle", 2.0, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("intention_due", 0.3, now=1000.0, persist=False)
        taken = _taken(tree, _view(1000.0, {"kind": "intention.due", "scope": "internal", "data": {}}))
        self.assertIn("intention_due", taken)
        self.assertNotIn("active_idle", taken)

    def test_silence_absorber_keeps_precedence_over_a_same_event_wake(self):
        tree = Tree(Identity("absorber"))
        tree.add(
            "project_room_message",
            when={"event": "commons.message", "place": "commons"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR, order=260.0, kind="leaf",
            about="project room message -> wake", authority="owner",
        )
        tree.dynamics.set_slow_weight("project_room_message", 2.0, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("commons_sidebar_quiet", 0.2, now=1000.0, persist=False)
        cm = {"kind": "commons.message", "place": "commons", "scope": "world", "data": {}}
        quiet = _taken(tree, _view(1000.0, cm, room_addressed_other=True))
        self.assertIn("commons_sidebar_quiet", quiet)
        self.assertNotIn("project_room_message", quiet)
        loud = _taken(tree, _view(1001.0, cm, room_addressed_other=False))
        self.assertIn("project_room_message", loud)

    def test_positive_reinforcement_makes_a_branch_win_the_next_competition(self):
        tree = Tree(Identity("reinforce-wins"))
        ev = {"kind": "world.changed", "scope": "world", "place": "commons", "data": {}}
        # Two seed branches that both accept this moment generically: drive decides.
        tree.dynamics.set_slow_weight("active_idle", 1.3, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("unhandled_world", 1.0, now=1000.0, persist=False)
        self.assertIn("active_idle", _taken(tree, _view(1000.0, ev)))
        for _ in range(6):
            tree.dynamics.reinforce_chain("unhandled_world", (), net_value=1.0, now=1001.0, persist=False)
        taken = _taken(tree, _view(1002.0, ev))
        self.assertIn("unhandled_world", taken)
        self.assertNotIn("active_idle", taken)

        # A newly grown branch hangs into the same competition and is ranked with the rest.
        for name in ("grown_digest_a", "grown_digest_b"):
            tree.add(
                name,
                when={"event": "world.changed", "place": "commons"},
                do={"wake": {"whose": "own", "mode": "wake"}},
                parent=COMPETITION_SELECTOR,
                order=500.0,
                kind="leaf",
                about=f"grown branch {name}",
                authority="owner",
            )
        first = [n for n in _taken(tree, _view(1003.0, ev)) if n.startswith("grown_")]
        self.assertEqual(first, ["grown_digest_a"])  # tie -> declared order/name
        tree.dynamics.reinforce_chain("grown_digest_b", (), net_value=1.0, now=1004.0, persist=False)
        second = [n for n in _taken(tree, _view(1005.0, ev)) if n.startswith("grown_")]
        self.assertEqual(second, ["grown_digest_b"])

    def test_flip_clock_answers_a_grown_drive_branch_under_paced_own(self):
        tree = Tree(Identity("flip-grown"))
        tree.add(
            "grown_idle_reader",
            when={"all": [{"event": "world.idle"}, {"drive_gte": 1.05}]},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR, order=450.0, kind="leaf",
            tags=["world", "explore"], about="grown idle reader", authority="owner",
        )
        tree.dynamics.set_slow_weight("grown_idle_reader", 1.2, now=100.0, persist=False)
        answered: list[str] = []
        life = SimpleNamespace(
            tree=tree, busy=set(), asleep_since=None, paused=False, _next_world_flip_at=None,
            _answer=lambda chat, taken, ev, view=None: answered.append(taken["node"]),
        )
        _LifeTreeMixin._tick_drive_flip(life, _view(100.0, idle_settled=True), now=100.0)
        self.assertEqual(answered, ["grown_idle_reader"])

    # 3 ─ refractory instead of cooldown, solved by the flip clock ───────────────
    def test_refractory_is_soft_pacing_solved_exactly_by_the_flip_clock(self):
        tree = Tree(Identity("refractory"))
        tree.edit("active_idle", decorator={"refractory": 7200.0}, authority="owner")
        t0 = 10_000.0
        self.assertIn("active_idle", _taken(tree, _view(t0), record_use=True))
        self.assertNotIn("active_idle", _taken(tree, _view(t0 + 30.0)))
        self.assertAlmostEqual(tree.dynamics.state_of("active_idle").tau_fatigue, tau_for_refractory(7200.0), places=6)
        back = tree.dynamics.next_threshold_crossing(
            tree.node("active_idle"), threshold=REFRACTORY_THRESHOLD, now=t0 + 30.0,
            include_activation=False,
        )
        self.assertAlmostEqual(back - t0, 7200.0, delta=0.5)
        self.assertAlmostEqual(tree.next_flip_time(now=t0 + 30.0), back, delta=1e-6)
        self.assertNotIn("active_idle", _taken(tree, _view(back - 2.0)))
        self.assertIn("active_idle", _taken(tree, _view(back + 2.0)))

        # Open-loop tension (unread world changes) brings the same branch back much sooner.
        loops = [{"id": "world_unread", "status": "active", "created_at": t0 - 600.0,
                  "salience": 0.1, "tau_seconds": 240.0, "tags": ["world", "explore", "probe", "novelty"]}]
        pulled = tree.dynamics.next_threshold_crossing(
            tree.node("active_idle"), threshold=REFRACTORY_THRESHOLD, now=t0 + 30.0, loops=loops,
            include_activation=False,
        )
        self.assertIsNotNone(pulled)
        self.assertLess(pulled, back - 1800.0)
        # A strong pull (salience 0.6) makes it available right away, despite fresh fatigue.
        strong = [{**loops[0], "salience": 0.6}]
        self.assertGreaterEqual(
            tree.dynamics.recovery_drive(tree.node("active_idle"), now=t0 + 30.0, loops=strong),
            REFRACTORY_THRESHOLD,
        )

    def test_refractory_never_shortens_natural_fatigue_and_ignores_afterglow(self):
        for r in (120.0, 1200.0, 3600.0, 7200.0):
            dyn = CognitiveDynamics()
            dyn.record_activation("x", now=500.0, refractory=r, persist=False)
            t = dyn.next_threshold_crossing("x", threshold=REFRACTORY_THRESHOLD, now=501.0, include_activation=False)
            plain = CognitiveDynamics()
            plain.record_activation("x", now=500.0, persist=False)
            t_nat = plain.next_threshold_crossing("x", threshold=REFRACTORY_THRESHOLD, now=501.0, include_activation=False)
            self.assertAlmostEqual(t - 500.0, max(r, t_nat - 500.0), delta=1e-3 * max(r, 1000.0))
        # Lateral excitation from a partner raises drive (ranking) but not recovery (the gate).
        dyn = CognitiveDynamics()
        dyn.set_edge("partner", "x", 1.0, persist=False)
        dyn.record_activation("x", now=500.0, refractory=1200.0, persist=False)
        rec_ref = dyn.recovery_drive("x", now=507.0)
        drv_ref = dyn.effective_drive("x", now=507.0)
        for k in range(5):
            dyn.record_activation("partner", now=502.0 + k, persist=False)
        self.assertAlmostEqual(dyn.recovery_drive("x", now=507.0), rec_ref, places=4)
        self.assertGreater(dyn.effective_drive("x", now=507.0), drv_ref + 0.1)

    # 4 ─ causal credit: posture/silence nodes are not blamed ───────────────────
    def test_passive_precursors_get_no_blame_and_never_enter_the_chain(self):
        tree = Tree(Identity("causal"))
        passive = tree.dynamics.passive_nodes
        self.assertIn("body_idle_settle", passive)
        self.assertIn("commons_sidebar_quiet", passive)
        self.assertNotIn("cognitive_world_probe", passive)
        res = tree.dynamics.reinforce_chain(
            "cognitive_world_probe", ["body_idle_settle", "some_skill_leaf"],
            net_value=-1.25, fatigue_delta=0.25, now=2000.0, persist=False,
        )
        self.assertEqual(res.get("skipped_passive"), ["body_idle_settle"])
        self.assertNotIn("body_idle_settle", res["precursors"])
        self.assertLess(res["precursors"]["some_skill_leaf"], 1.0)
        self.assertEqual(tree.dynamics.current_weight("body_idle_settle", now=2000.0), 1.0)

        life = SimpleNamespace(tree=tree)
        _LifeTreeMixin._record_precursor(life, "body_idle_settle", "world.idle", MAIN, 2000.0)
        self.assertEqual(getattr(life, "_recent_precursors", []), [])
        _LifeTreeMixin._record_precursor(life, "some_skill_leaf", "world.changed", MAIN, 2001.0)
        self.assertEqual([p[0] for p in life._recent_precursors], ["some_skill_leaf"])

    # 5 ─ a single noisy verdict cannot starve a generic probe forever ──────────
    def test_sub_baseline_weight_recovers_and_flip_clock_stays_exact(self):
        dyn = CognitiveDynamics()
        dyn.set_slow_weight("probe", 0.62, now=100.0, persist=False)
        w6 = dyn.current_weight("probe", now=100.0 + 6 * 3600.0)
        self.assertGreater(w6, 0.85)
        self.assertLess(w6, 1.0)
        dyn.set_slow_weight("habit", 1.5, now=100.0, persist=False)
        self.assertEqual(dyn.current_weight("habit", now=100.0 + 48 * 3600.0), 1.5)

        node = {"name": "probe", "tags": ["world"]}
        loops = [{"status": "active", "created_at": 0.0, "salience": 0.5, "tau_seconds": 600.0, "tags": ["world"]}]
        t = dyn.next_threshold_crossing(node, threshold=1.15, now=100.0, loops=loops)
        self.assertIsNotNone(t, "recovering weight + tension must eventually re-cross the probe threshold")
        self.assertLess(dyn.effective_drive(node, now=t - 1.0, loops=loops), 1.15)
        self.assertGreaterEqual(dyn.effective_drive(node, now=t + 1.0, loops=loops), 1.15)

    # 6 ─ lossless migration of a legacy live tree ───────────────────────────────
    def test_legacy_tree_switches_to_competition_and_keeps_custom_nodes_byte_identical(self):
        ident = Identity("legacy-modulated")
        tree = Tree(ident)
        tree_dir = ident.directory / "tree"
        legacy = {n["name"]: json.loads(json.dumps(n)) for n in (*RULE_AUTONOMOUS_NODES, THOUGHT_MOMENTUM_NODE)}
        uw = next(json.loads(json.dumps(n)) for n in T_MIN_NODES if n["name"] == "unhandled_world")
        uw.update(parent="paced_own", order=300.0, decorator={"cooldown": 120.0})
        legacy["unhandled_world"] = uw
        legacy["paced_own"].pop("selection", None)
        legacy["active_idle"].pop("tags", None)
        legacy["active_idle"]["decorator"] = {"cooldown": 7200.0}
        for name in ("paced_own", *COMPETITION_MEMBERS):
            write_node_file(tree_dir, legacy[name])
        probe = self._nodes(tree)["cognitive_world_probe"]
        # The legacy probe belonged to cognitive_branches, before idle_fallback existed.
        write_node_file(tree_dir, {**probe, "parent": "cognitive_branches", "decorator": {"cooldown": 180.0}})
        customs = {
            "project_room_message": {
                "name": "project_room_message", "parent": "paced_own", "order": 260.0, "kind": "leaf",
                "invariant": "soft", "enabled": True, "about": "project room message -> wake",
                "decorator": {"cooldown": 60.0},
                "when": {"event": "commons.message", "place": "commons"},
                "do": {"wake": {"whose": "own", "mode": "wake"}},
            },
            "learned_feed_ignore": {
                "name": "learned_feed_ignore", "parent": "awake_own", "order": 499.0, "kind": "leaf",
                "invariant": "soft", "enabled": True, "about": "feed noise -> ignore",
                "when": {"event": "feed.item"}, "do": {"nothing": True},
            },
            "learned_world_digest": {
                "name": "learned_world_digest", "parent": "paced_own", "order": 290.0, "kind": "leaf",
                "invariant": "soft", "enabled": True, "about": "grown exploration branch",
                "when": {"event": "world.changed"}, "do": {"wake": {"whose": "own", "mode": "wake"}},
            },
        }
        for node in customs.values():
            write_node_file(tree_dir, node)
        tree.git.commit_all("seed legacy fixed-order autonomous layout", author="agent")
        custom_bytes = {n: (tree_dir / "nodes" / f"{n}.json").read_bytes() for n in customs}

        doc = migration.doctor(ident)
        self.assertEqual(doc["status"], "upgrade_available")
        self.assertTrue(doc["modulated_dispatch_pending"])
        dry = migration.upgrade(ident, dry_run=True)
        self.assertTrue(dry["selector_equivalent"])
        self.assertEqual(
            set(dry["updated_nodes"]),
            {"paced_own", "active_idle", "unhandled_world", "cognitive_world_probe"},
        )
        applied = migration.upgrade(ident, dry_run=False)
        self.assertTrue(applied["ok"])

        after = Tree(ident)
        nodes = self._nodes(after)
        self.assertEqual(nodes["paced_own"].get("selection"), "modulated")
        self.assertEqual(nodes["paced_own"]["when"], legacy["paced_own"]["when"])
        for name in COMPETITION_MEMBERS:
            self.assertEqual(nodes[name]["parent"], "paced_own")
        self.assertEqual(nodes["active_idle"]["decorator"], {"refractory": 7200.0})
        self.assertEqual(nodes["active_idle"]["tags"], ["idle", "explore", "world"])
        self.assertEqual(nodes["unhandled_world"]["decorator"], {"refractory": 120.0})
        self.assertEqual(nodes["cognitive_world_probe"]["decorator"], {"refractory": 180.0})
        self.assertNotIn("decorator", nodes["intention_due"])
        for name, raw in custom_bytes.items():
            self.assertEqual((tree_dir / "nodes" / f"{name}.json").read_bytes(), raw, name)
        self.assertEqual(migration.doctor(ident)["status"], "current")
        self.assertTrue(after.git.status().get("clean", True))

        # The grown branch for this exact event now wins over the generic catch-all it sat behind.
        wc = {"kind": "world.changed", "place": "commons", "scope": "world", "data": {}}
        taken = _taken(after, _view(5000.0, wc))
        self.assertIn("learned_world_digest", taken)
        self.assertNotIn("unhandled_world", taken)

        # One-time switch: an explicit cooldown the agent sets afterwards is its own choice.
        after.edit("active_idle", decorator={"cooldown": 900.0}, authority="owner")
        self.assertEqual(migration.doctor(ident)["status"], "current")


class ModulatedCompositeChildSortingTests(TestCase):
    """Contract tests for composite-child specificity & silence-absorber sorting under
    modulated selectors (`paced_own` and nested modulated selectors)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(
            os.environ,
            {"HARNESS_DATA": str(self.root / "data"), "HARNESS_HOME": str(self.root / "home")},
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_ordered_composite_silence_absorber_beats_higher_drive_wakes(self):
        """Opus seq=460 regression: `paced_own -> known_quiet_events(always) -> shared_feed_items(nothing)`
        must beat higher-drive `unhandled_world` and same-event wakes on matching events,
        and align with `EvolutionSettler.is_coverable`."""
        from harness_agent.tree.settlement import EvolutionSettler

        tree = Tree(Identity("composite-quiet"))
        tree.add(
            "known_quiet_events",
            when={"always": True},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=250.0,
            kind="selector",
            about="grouped quiet event filters",
            authority="owner",
        )
        tree.add(
            "shared_feed_items",
            when={"event": "feed.item", "match": {"source": "hn"}},
            do={"nothing": True},
            parent="known_quiet_events",
            order=100.0,
            kind="leaf",
            about="routine hn feed item -> stay quiet",
            authority="owner",
        )
        # First verify opus's exact production layout (`known_quiet_events` vs higher-drive `unhandled_world`).
        tree.dynamics.set_slow_weight("unhandled_world", 2.5, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("known_quiet_events", 0.2, now=1000.0, persist=False)
        hn_ev = {"kind": "feed.item", "scope": "world", "place": "feeds", "data": {"source": "hn"}}
        taken_uw = _taken(tree, _view(1000.0, hn_ev))
        self.assertIn("shared_feed_items", taken_uw)
        self.assertNotIn("unhandled_world", taken_uw)

        tree.add(
            "feed_item_wake",
            when={"event": "feed.item"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=260.0,
            kind="leaf",
            about="general feed item -> wake",
            authority="owner",
        )
        # Give both wakes much higher drive than the composite quiet group.
        tree.dynamics.set_slow_weight("feed_item_wake", 2.5, now=1000.0, persist=False)

        taken = _taken(tree, _view(1000.0, hn_ev))
        self.assertIn("shared_feed_items", taken)
        self.assertNotIn("unhandled_world", taken)
        self.assertNotIn("feed_item_wake", taken)
        self.assertEqual(
            EvolutionSettler.is_coverable(list(tree.data["nodes"]), _view(1000.0, hn_ev)),
            (True, "shared_feed_items"),
        )

        # Non-matching payload: composite must not falsely block `feed_item_wake`.
        other_ev = {"kind": "feed.item", "scope": "world", "place": "feeds", "data": {"source": "arxiv"}}
        taken_other = _taken(tree, _view(1001.0, other_ev))
        self.assertIn("feed_item_wake", taken_other)
        self.assertNotIn("shared_feed_items", taken_other)

    def test_ordered_composite_wake_before_nothing_gets_no_absorber_bonus(self):
        """Opus seq=462 counterexample: an ordered sub-selector whose first matching leaf is
        `wake` followed by `nothing` must NOT receive a silence-absorber bonus."""
        from harness_agent.tree.settlement import EvolutionSettler

        tree = Tree(Identity("composite-wake-first"))
        tree.add(
            "mixed_sub",
            when={"always": True},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=250.0,
            kind="selector",
            about="ordered sub-selector: wake first, nothing second",
            authority="owner",
        )
        tree.add(
            "mixed_wake",
            when={"event": "feed.item"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent="mixed_sub",
            order=100.0,
            kind="leaf",
            decorator={"refractory": 600.0},
            about="wake on feed.item",
            authority="owner",
        )
        tree.add(
            "mixed_quiet",
            when={"event": "feed.item"},
            do={"nothing": True},
            parent="mixed_sub",
            order=200.0,
            kind="leaf",
            about="fallback silence on feed.item",
            authority="owner",
        )
        tree.add(
            "peer_wake",
            when={"event": "feed.item"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=260.0,
            kind="leaf",
            about="competing feed.item wake",
            authority="owner",
        )

        ev = {"kind": "feed.item", "scope": "world", "place": "feeds", "data": {}}
        # When `mixed_wake` is eligible, `mixed_sub` selects a wake -> competes on drive with `peer_wake`.
        tree.dynamics.set_slow_weight("mixed_sub", 0.4, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("peer_wake", 2.2, now=1000.0, persist=False)
        taken = _taken(tree, _view(1000.0, ev))
        self.assertIn("peer_wake", taken)
        self.assertNotIn("mixed_wake", taken)
        self.assertEqual(
            EvolutionSettler.is_coverable(list(tree.data["nodes"]), _view(1000.0, ev)),
            (False, ""),
        )

        # Even if `mixed_sub` has higher drive, a real silence absorber sibling must beat it.
        tree.add(
            "peer_quiet",
            when={"event": "feed.item"},
            do={"nothing": True},
            parent=COMPETITION_SELECTOR,
            order=270.0,
            kind="leaf",
            about="genuine silence absorber",
            authority="owner",
        )
        tree.dynamics.set_slow_weight("mixed_sub", 2.5, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("peer_quiet", 0.2, now=1000.0, persist=False)
        taken_q = _taken(tree, _view(1000.0, ev))
        self.assertIn("peer_quiet", taken_q)
        self.assertNotIn("mixed_wake", taken_q)

        # Once `mixed_wake` is gated by refractory, `mixed_sub` ACTUALLY selects `mixed_quiet` (`nothing`),
        # so removing `peer_quiet` lets `mixed_sub` absorb ahead of higher-drive `peer_wake`.
        tree.remove("peer_quiet", authority="owner")
        tree.dynamics.set_slow_weight("mixed_sub", 0.3, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("peer_wake", 2.5, now=1000.0, persist=False)
        tree.dynamics.record_activation("mixed_wake", now=1000.0, refractory=600.0, persist=False)
        taken_gated = _taken(tree, _view(1005.0, ev))
        self.assertIn("mixed_quiet", taken_gated)
        self.assertNotIn("peer_wake", taken_gated)

        # Same check under `gamma(t)` gating (after refractory has fully recovered): when
        # `mixed_wake` is below `gamma(t)` while `peer_wake` is above `gamma(t)`, `mixed_sub`
        # selects `mixed_quiet` (`nothing`) and absorbs ahead of `peer_wake`.
        tree.dynamics.set_slow_weight("mixed_wake", 0.5, now=20000.0, persist=False)
        tree.dynamics.set_slow_weight("mixed_sub", 0.3, now=20000.0, persist=False)
        tree.dynamics.set_slow_weight("peer_wake", 2.5, now=20000.0, persist=False)
        with mock.patch.object(tree.dispatcher, "current_gamma", return_value=1.5):
            taken_gamma = _taken(tree, _view(20000.0, ev))
        self.assertIn("mixed_quiet", taken_gamma)
        self.assertNotIn("peer_wake", taken_gamma)

    def test_nested_ordered_and_nested_modulated_sub_selectors(self):
        """Nested ordered and nested modulated sub-selectors propagate their winning leaf's
        specificity and absorber status cleanly without false boosts."""
        tree = Tree(Identity("nested-selectors"))
        # 1. Nested ordered: outer_ordered -> inner_ordered -> deep_quiet(nothing)
        tree.add(
            "outer_ordered",
            when={"always": True},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=240.0,
            kind="selector",
            authority="owner",
        )
        tree.add(
            "inner_ordered",
            when={"always": True},
            do=None,
            parent="outer_ordered",
            order=100.0,
            kind="selector",
            authority="owner",
        )
        tree.add(
            "deep_quiet",
            when={"event": "feed.item", "match": {"tag": "deep"}},
            do={"nothing": True},
            parent="inner_ordered",
            order=100.0,
            kind="leaf",
            authority="owner",
        )
        tree.dynamics.set_slow_weight("unhandled_world", 2.5, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("outer_ordered", 0.2, now=1000.0, persist=False)
        ev_deep = {"kind": "feed.item", "scope": "world", "place": "feeds", "data": {"tag": "deep"}}
        taken_deep = _taken(tree, _view(1000.0, ev_deep))
        self.assertIn("deep_quiet", taken_deep)
        self.assertNotIn("unhandled_world", taken_deep)

        # 2. Nested modulated where inner silence absorber wins inside `inner_mod`.
        tree.add(
            "inner_mod",
            when={"always": True},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=250.0,
            kind="selector",
            selection="modulated",
            authority="owner",
        )
        tree.add(
            "inner_mod_wake",
            when={"event": "repo.ping"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent="inner_mod",
            order=100.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "inner_mod_quiet",
            when={"event": "repo.ping"},
            do={"nothing": True},
            parent="inner_mod",
            order=200.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "outer_ping_wake",
            when={"event": "repo.ping"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=260.0,
            kind="leaf",
            authority="owner",
        )
        tree.dynamics.set_slow_weight("inner_mod_wake", 2.5, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("inner_mod_quiet", 0.2, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("inner_mod", 0.2, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("outer_ping_wake", 2.5, now=1000.0, persist=False)
        ev_ping = {"kind": "repo.ping", "scope": "world", "place": "repo", "data": {}}
        taken_ping = _taken(tree, _view(1000.0, ev_ping))
        self.assertIn("inner_mod_quiet", taken_ping)
        self.assertNotIn("outer_ping_wake", taken_ping)

        # 3. Nested modulated counterexample: specific wake beats generic nothing inside `inner_mod2`,
        # so `inner_mod2` must NOT get an absorber bonus over a higher-drive outer specific wake.
        tree.add(
            "inner_mod2",
            when={"always": True},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=255.0,
            kind="selector",
            selection="modulated",
            authority="owner",
        )
        tree.add(
            "inner_mod2_spec_wake",
            when={"event": "repo.alert"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent="inner_mod2",
            order=100.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "inner_mod2_generic_quiet",
            when={"event": "*"},
            do={"nothing": True},
            parent="inner_mod2",
            order=200.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "outer_alert_wake",
            when={"event": "repo.alert"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=265.0,
            kind="leaf",
            authority="owner",
        )
        tree.dynamics.set_slow_weight("inner_mod2", 0.3, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("outer_alert_wake", 2.4, now=1000.0, persist=False)
        ev_alert = {"kind": "repo.alert", "scope": "world", "place": "repo", "data": {}}
        taken_alert = _taken(tree, _view(1000.0, ev_alert))
        self.assertIn("outer_alert_wake", taken_alert)
        self.assertNotIn("inner_mod2_spec_wake", taken_alert)

        # 4. Nested modulated selector that ITSELF names `repo.notice` still ranks its own children
        # by their local specificity (so `inner_mod3_spec_wake` beats higher-drive wildcard `nothing`,
        # preventing a false absorber boost on `inner_mod3`).
        tree.add(
            "inner_mod3",
            when={"event": "repo.notice"},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=256.0,
            kind="selector",
            selection="modulated",
            authority="owner",
        )
        tree.add(
            "inner_mod3_generic_quiet",
            when={"event": "*"},
            do={"nothing": True},
            parent="inner_mod3",
            order=100.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "inner_mod3_spec_wake",
            when={"event": "repo.notice"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent="inner_mod3",
            order=200.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "outer_notice_wake",
            when={"event": "repo.notice"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=266.0,
            kind="leaf",
            authority="owner",
        )
        tree.dynamics.set_slow_weight("inner_mod3_generic_quiet", 2.5, now=1000.0, persist=False)
        # Keep `inner_mod3_spec_wake` above `gamma_min` (0.6) while well below `inner_mod3_generic_quiet`
        # so it is runnable and beats the wildcard absorber on local specificity.
        tree.dynamics.set_slow_weight("inner_mod3_spec_wake", 0.9, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("inner_mod3", 0.3, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("outer_notice_wake", 2.4, now=1000.0, persist=False)
        ev_notice = {"kind": "repo.notice", "scope": "world", "place": "repo", "data": {}}
        taken_notice = _taken(tree, _view(1000.0, ev_notice))
        self.assertIn("outer_notice_wake", taken_notice)
        self.assertNotIn("inner_mod3_spec_wake", taken_notice)
        self.assertNotIn("inner_mod3_generic_quiet", taken_notice)

        # Conversely, when `inner_mod3_spec_wake` drops below `gamma(t)` (0.2 < 0.6), `inner_mod3`
        # falls through to `inner_mod3_generic_quiet` (`nothing`) and absorbs ahead of `outer_notice_wake`.
        tree.dynamics.set_slow_weight("inner_mod3_spec_wake", 0.2, now=1001.0, persist=False)
        taken_notice_gated = _taken(tree, _view(1001.0, ev_notice))
        self.assertIn("inner_mod3_generic_quiet", taken_notice_gated)
        self.assertNotIn("outer_notice_wake", taken_notice_gated)

    def test_sequence_parallel_and_subtree_decorator_propagation(self):
        """Sequence, parallel, and subtree-decorator composites propagate specificity cleanly
        and only earn the silence-absorber tier when every executed action is `nothing`."""
        tree = Tree(Identity("composite-kinds"))
        # 1. Pure-silence sequence: [condition leaf naming event, nothing leaf]
        tree.add(
            "seq_quiet",
            when={"always": True},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=240.0,
            kind="sequence",
            authority="owner",
        )
        tree.add(
            "seq_quiet_guard",
            when={"event": "ci.heartbeat"},
            do=None,
            parent="seq_quiet",
            order=100.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "seq_quiet_act",
            when={"always": True},
            do={"nothing": True},
            parent="seq_quiet",
            order=200.0,
            kind="leaf",
            authority="owner",
        )
        tree.dynamics.set_slow_weight("unhandled_world", 2.5, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("seq_quiet", 0.2, now=1000.0, persist=False)
        ev_hb = {"kind": "ci.heartbeat", "scope": "world", "place": "ci", "data": {}}
        taken_hb = _taken(tree, _view(1000.0, ev_hb))
        self.assertIn("seq_quiet_act", taken_hb)
        self.assertNotIn("unhandled_world", taken_hb)

        # 1b. Mixed sequence [wake, nothing] is NOT a pure silence absorber.
        tree.add(
            "seq_mixed",
            when={"always": True},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=242.0,
            kind="sequence",
            authority="owner",
        )
        tree.add(
            "seq_mixed_wake",
            when={"event": "ci.deploy"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent="seq_mixed",
            order=100.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "seq_mixed_quiet",
            when={"always": True},
            do={"nothing": True},
            parent="seq_mixed",
            order=200.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "peer_deploy_quiet",
            when={"event": "ci.deploy"},
            do={"nothing": True},
            parent=COMPETITION_SELECTOR,
            order=243.0,
            kind="leaf",
            authority="owner",
        )
        tree.dynamics.set_slow_weight("seq_mixed", 2.5, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("peer_deploy_quiet", 0.2, now=1000.0, persist=False)
        ev_deploy = {"kind": "ci.deploy", "scope": "world", "place": "ci", "data": {}}
        taken_deploy = _taken(tree, _view(1000.0, ev_deploy))
        self.assertIn("peer_deploy_quiet", taken_deploy)
        self.assertNotIn("seq_mixed_wake", taken_deploy)

        # 2. Mixed parallel [nothing, wake] is NOT a pure silence absorber.
        tree.add(
            "par_mixed",
            when={"always": True},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=245.0,
            kind="parallel",
            policy="collect",
            authority="owner",
        )
        tree.add(
            "par_quiet",
            when={"event": "ci.build"},
            do={"nothing": True},
            parent="par_mixed",
            order=100.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "par_wake",
            when={"event": "ci.build"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent="par_mixed",
            order=200.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "peer_build_quiet",
            when={"event": "ci.build"},
            do={"nothing": True},
            parent=COMPETITION_SELECTOR,
            order=250.0,
            kind="leaf",
            authority="owner",
        )
        tree.dynamics.set_slow_weight("par_mixed", 2.5, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("peer_build_quiet", 0.2, now=1000.0, persist=False)
        ev_build = {"kind": "ci.build", "scope": "world", "place": "ci", "data": {}}
        taken_build = _taken(tree, _view(1000.0, ev_build))
        self.assertIn("peer_build_quiet", taken_build)
        self.assertNotIn("par_wake", taken_build)

        # 3. Subtree decorator delegates to a reusable quiet selector.
        tree.add(
            "reusable_quiet_sub",
            when={"always": True},
            do=None,
            parent="awake_own",
            order=990.0,
            kind="selector",
            authority="owner",
        )
        tree.add(
            "reusable_quiet_leaf",
            when={"event": "ci.metrics"},
            do={"nothing": True},
            parent="reusable_quiet_sub",
            order=100.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "delegated_quiet",
            when={"always": True},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=248.0,
            kind="leaf",
            decorator={"subtree": "reusable_quiet_sub"},
            authority="owner",
        )
        tree.dynamics.set_slow_weight("delegated_quiet", 0.2, now=1000.0, persist=False)
        ev_metrics = {"kind": "ci.metrics", "scope": "world", "place": "ci", "data": {}}
        taken_metrics = _taken(tree, _view(1000.0, ev_metrics))
        self.assertIn("reusable_quiet_leaf", taken_metrics)
        self.assertNotIn("unhandled_world", taken_metrics)

    def test_disabled_or_non_matching_composite_gets_no_bonus_and_body_wake_drive_preserved(self):
        """Disabled/shadow/non-matching composites get no priority boost; parent-scoped event
        guards inherit into matching leaves; peer wake and body branches preserve drive order."""
        tree = Tree(Identity("composite-disabled-and-drive"))
        # Parent composite names event; child leaf checks payload match.
        tree.add(
            "feed_group",
            when={"event": "feed.item"},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=240.0,
            kind="selector",
            authority="owner",
        )
        tree.add(
            "feed_group_hn",
            when={"event": "*", "match": {"source": "hn"}},
            do={"nothing": True},
            parent="feed_group",
            order=100.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "disabled_quiet_group",
            when={"always": True},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=230.0,
            kind="selector",
            authority="owner",
        )
        tree.add(
            "disabled_quiet_leaf",
            when={"event": "feed.item"},
            do={"nothing": True},
            parent="disabled_quiet_group",
            order=100.0,
            kind="leaf",
            authority="owner",
        )
        tree.enable("disabled_quiet_group", False, authority="owner")
        tree.add(
            "wake_a",
            when={"event": "feed.item"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=250.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "wake_b",
            when={"event": "feed.item"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=260.0,
            kind="leaf",
            authority="owner",
        )
        tree.dynamics.set_slow_weight("feed_group", 0.2, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("wake_a", 1.2, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("wake_b", 2.0, now=1000.0, persist=False)

        # Matching payload inherits parent specificity + child silence absorber -> wins.
        ev_hn = {"kind": "feed.item", "scope": "world", "place": "feeds", "data": {"source": "hn"}}
        self.assertIn("feed_group_hn", _taken(tree, _view(1000.0, ev_hn)))

        # Non-matching payload -> both `feed_group` and `disabled_quiet_group` step aside;
        # genuine drive competition picks `wake_b` over `wake_a`.
        ev_other = {"kind": "feed.item", "scope": "world", "place": "feeds", "data": {"source": "other"}}
        taken_other = _taken(tree, _view(1001.0, ev_other))
        self.assertIn("wake_b", taken_other)
        self.assertNotIn("wake_a", taken_other)

        # Peer body composite vs wake leaf on `world.idle`: drive competition preserved.
        tree.add(
            "body_group",
            when={"always": True},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=270.0,
            kind="selector",
            authority="owner",
        )
        tree.add(
            "body_rest",
            when={"event": "world.idle"},
            do={"body": {"mood": "calm", "activity": "idle", "gesture": "rest"}},
            parent="body_group",
            order=100.0,
            kind="leaf",
            authority="owner",
        )
        tree.add(
            "idle_wake",
            when={"event": "world.idle"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=280.0,
            kind="leaf",
            authority="owner",
        )
        ev_idle = {"kind": "world.idle", "scope": "internal", "place": "main", "data": {}}
        tree.dynamics.set_slow_weight("body_group", 0.8, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("idle_wake", 2.0, now=1000.0, persist=False)
        self.assertIn("idle_wake", _taken(tree, _view(1002.0, ev_idle)))
        tree.dynamics.set_slow_weight("body_group", 2.4, now=1000.0, persist=False)
        tree.dynamics.set_slow_weight("idle_wake", 0.8, now=1000.0, persist=False)
        self.assertIn("body_rest", _taken(tree, _view(1003.0, ev_idle)))
