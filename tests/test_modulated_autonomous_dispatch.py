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
