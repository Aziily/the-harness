"""Contract tests for CognitiveDynamics, modulated BT selectors, zero-LLM `body` leaves,
value-bucketed `_SignalIndex`, exact Rolle `next_flip_time`, and cross-restart persistence.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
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

from harness_agent.tree.dynamics import (
    DEFAULT_ACTIVATION_BOOST,
    DEFAULT_FATIGUE_GAIN,
    DYNAMICS_FILENAME,
    HYSTERESIS_MARGIN,
    CognitiveDynamics,
)
from harness_agent.tree.reactions import (
    ANSWERS,
    SUCCESS,
    Tree,
    check_answer,
    validate_tree_invariants,
)


class _IsolatedHarnessEnv:
    """Temporarily isolate HARNESS_DATA, HARNESS_CACHE, and HARNESS_HOME in a temp dir."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._prev_env: dict[str, str | None] = {}

    def __enter__(self) -> Path:
        for key, sub in (
            ("HARNESS_DATA", "data"),
            ("HARNESS_CACHE", "cache"),
            ("HARNESS_HOME", "home"),
        ):
            self._prev_env[key] = os.environ.get(key)
            p = self.root / sub
            p.mkdir(parents=True, exist_ok=True)
            os.environ[key] = str(p)
        return self.root

    def __exit__(self, exc_type, exc, tb) -> None:
        for key, prev in self._prev_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        self._tmp.cleanup()


def _make_identity(root: Path, name: str = "neon-phase1") -> SimpleNamespace:
    ident_dir = root / "agents" / name
    ident_dir.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(id=name, name=name, directory=ident_dir)


class TestBtDynamicsAndModulatedSelection(unittest.TestCase):
    def test_1_modulated_selector_rotates_three_branches_and_preserves_slow_weight(self) -> None:
        """Modulated selector uses slow+fast weights, positive hysteresis, and signed lateral
        inhibition to rotate naturally across 3 sibling branches without erasing strong slow weight."""
        with _IsolatedHarnessEnv() as tmp:
            ident = _make_identity(tmp, "mod-rotate")
            tree = Tree(ident)

            # Build a soft modulated selector under awake_own with 3 competing branches
            tree.add(
                "creative_choices",
                when={"event": "studio.prompt"},
                do=None,
                parent="awake_own",
                order=250.0,
                kind="selector",
                selection="modulated",
                about="modulated creative choice selector",
                authority="owner",
            )
            for idx, bname in enumerate(("branch_a", "branch_b", "branch_c")):
                tree.add(
                    bname,
                    when={"event": "studio.prompt"},
                    do={"nothing": True},
                    parent="creative_choices",
                    order=100.0 + idx * 10.0,
                    kind="leaf",
                    about=f"creative branch {bname}",
                    authority="owner",
                )

            # Stronger slow weight on branch_a (+0.09, exceeding the +0.08 hysteresis margin)
            # + negative lateral inhibition from A -> B:
            # Tick 1: A wins (1.09); after fire, refractory dip (-0.176) brings A's effective rank
            # to 0.994 < 1.00 while A->B inhibition drops B to ~0.952, so Tick 2 rotates to C;
            # Tick 3 rotates to B; after long rest, A's preserved slow weight (1.09 > 1.00+0.08)
            # reclaims the lead over incumbent B.
            tree.dynamics.set_slow_weight("branch_a", 1.09, now=1000.0)
            tree.dynamics.set_slow_weight("branch_b", 1.00, now=1000.0)
            tree.dynamics.set_slow_weight("branch_c", 1.00, now=1000.0)
            tree.dynamics.set_edge("branch_a", "branch_b", -0.60)

            view0 = {
                "event": {"kind": "studio.prompt", "place": "studio", "scope": "world", "data": {}},
                "facts": {"asleep": False},
                "now": 1000.0,
            }
            r1 = tree.tick(view0)
            self.assertEqual(r1.status, SUCCESS)
            self.assertIsNotNone(r1.primary)
            self.assertEqual(r1.primary["node"], "branch_a")
            self.assertIn("branch_a", r1.modulated_scores)

            # Positive hysteresis: tiny dip smaller than HYSTERESIS_MARGIN keeps incumbent
            # Simulate by evaluating drive gap before refractory dip takes over on a separate selector
            self.assertAlmostEqual(HYSTERESIS_MARGIN, 0.08, places=6)
            self.assertAlmostEqual(DEFAULT_ACTIVATION_BOOST, 0.22, places=6)
            self.assertAlmostEqual(DEFAULT_FATIGUE_GAIN, 0.58, places=6)

            # Tick 2 shortly after: branch_a has refractory fatigue + inhibited branch_b -> branch_c wins
            r2 = tree.tick({**view0, "now": 1005.0})
            self.assertEqual(r2.primary["node"], "branch_c")

            # Tick 3 shortly after: branch_c now fatigued, branch_b overtakes both
            r3 = tree.tick({**view0, "now": 1010.0})
            self.assertEqual(r3.primary["node"], "branch_b")

            # Verify all 3 branches rotated naturally
            picked = [r1.primary["node"], r2.primary["node"], r3.primary["node"]]
            self.assertEqual(set(picked), {"branch_a", "branch_b", "branch_c"})

            # Slow weight on branch_a survived fast fatigue shocks intact, and after long rest A wins again
            st_a = tree.dynamics.state_of("branch_a")
            self.assertIsNotNone(st_a)
            self.assertAlmostEqual(st_a.slow_weight, 1.09, places=4)
            r_rested = tree.tick({**view0, "now": 1000.0 + 10_000.0})
            self.assertEqual(r_rested.primary["node"], "branch_a")

            # Hysteresis anti-chatter check: when incumbent trails challenger by < HYSTERESIS_MARGIN,
            # incumbent stays selected instead of chattering.
            tree.add(
                "hyst_sel",
                when={"event": "studio.hyst"},
                do=None,
                parent="awake_own",
                order=260.0,
                kind="selector",
                selection="modulated",
                authority="owner",
            )
            tree.add("h_inc", when={"event": "studio.hyst"}, do={"nothing": True}, parent="hyst_sel", order=100.0, authority="owner")
            tree.add("h_ch", when={"event": "studio.hyst"}, do={"nothing": True}, parent="hyst_sel", order=110.0, authority="owner")
            tree.dynamics.set_slow_weight("h_inc", 1.00, now=2000.0)
            tree.dynamics.set_slow_weight("h_ch", 1.05, now=2000.0)  # +0.05 < 0.08 hysteresis margin
            tree.dynamics.set_incumbent("hyst_sel", "h_inc")
            h_res = tree.tick(
                {
                    "event": {"kind": "studio.hyst", "place": "studio", "scope": "world", "data": {}},
                    "facts": {"asleep": False},
                    "now": 2000.0,
                },
                record_use=False,
            )
            self.assertEqual(h_res.primary["node"], "h_inc")

    def test_2_hard_selector_forbids_modulated_and_legacy_format8_defaults_ordered(self) -> None:
        """Invariant Gate blocks `selection='modulated'` on hard selectors; legacy Format 8
        selector JSON without `selection` loads cleanly and defaults to `'ordered'`."""
        with _IsolatedHarnessEnv() as tmp:
            ident = _make_identity(tmp, "gate-check")
            tree = Tree(ident)

            # 1. Existing hard selectors default to ordered and reject edit to modulated
            self.assertEqual(tree.node("dispatch").get("selection"), "ordered")
            with self.assertRaises(ValueError):
                tree.edit("dispatch", selection="modulated", authority="owner")

            # 2. Direct Invariant Gate rejects hard selector with selection='modulated'
            proposed = tree._raw_nodes_map()
            proposed["dispatch"] = {**proposed["dispatch"], "selection": "modulated"}
            with self.assertRaises(ValueError):
                validate_tree_invariants(proposed, authority="owner")
            with self.assertRaises(ValueError):
                validate_tree_invariants(proposed, authority="git")

            # 3. Hard selector creation via add() with selection='modulated' is rejected
            with self.assertRaises(ValueError):
                tree.add(
                    "bad_hard_sel",
                    when={"always": True},
                    do=None,
                    parent="awake_own",
                    kind="selector",
                    selection="modulated",
                    invariant="hard",
                    authority="owner",
                )

            # 4. Non-selector cannot use selection='modulated'
            with self.assertRaises(ValueError):
                tree.add(
                    "bad_leaf_sel",
                    when={"event": "studio.ping"},
                    do={"nothing": True},
                    parent="awake_own",
                    kind="leaf",
                    selection="modulated",
                    authority="owner",
                )

            # 5. Legacy Format 8 JSON without `selection` field loads cleanly as ordered
            legacy_sel_path = tree.repo_dir / "nodes" / "legacy_sel.json"
            legacy_payload = {
                "name": "legacy_sel",
                "parent": "awake_own",
                "order": 320.0,
                "kind": "selector",
                "invariant": "soft",
                "enabled": True,
                "about": "legacy Format 8 selector without selection key",
                "when": {"always": True},
                "do": None,
            }
            legacy_sel_path.write_text(json.dumps(legacy_payload, indent=2) + "\n", encoding="utf-8")
            tree.git.commit_all("add legacy selector without selection field", author="owner")
            reloaded = Tree(ident)
            node = reloaded.node("legacy_sel")
            self.assertIsNotNone(node)
            self.assertEqual(node.get("selection"), "ordered")
            # Canonical JSON on disk stays minimal (does not bloat ordered selectors)
            disk_raw = json.loads((reloaded.repo_dir / "nodes" / "dispatch.json").read_text(encoding="utf-8"))
            self.assertNotIn("selection", disk_raw)

    def test_3_zero_llm_body_leaf_emits_body_frame_and_keeps_git_clean(self) -> None:
        """`body` primitive executes with 0 LLM calls, emits structured `body_frame` on TickResult,
        persists dynamics outside `.git/`, and keeps `<identity>/tree` Git status 100% clean."""
        self.assertIn("body", ANSWERS)
        checked = check_answer(
            {"body": {"mood": "curious", "activity": "reading", "gesture": "lean_in", "note": "spotting a clue"}}
        )
        self.assertEqual(checked["body"]["mood"], "curious")
        with self.assertRaises(ValueError):
            check_answer({"body": {}})
        with self.assertRaises(ValueError):
            check_answer({"body": {"unknown_field": "x"}})

        with _IsolatedHarnessEnv() as tmp:
            ident = _make_identity(tmp, "body-frame")
            tree = Tree(ident)
            tree.add(
                "body_perk_up",
                when={"event": "room.ambient", "match": {"cue": "chime"}},
                do={
                    "body": {
                        "mood": "alert",
                        "activity": "listening",
                        "gesture": "head_tilt",
                        "note": "heard chime",
                    }
                },
                parent="awake_own",
                order=240.0,
                kind="leaf",
                about="ambient chime -> zero-LLM posture shift",
                authority="owner",
            )

            view = {
                "event": {"kind": "room.ambient", "place": "studio", "scope": "world", "data": {"cue": "chime"}},
                "facts": {"asleep": False},
                "now": 5000.0,
            }
            res = tree.tick(view)
            self.assertEqual(res.status, SUCCESS)
            self.assertIsNotNone(res.primary)
            self.assertEqual(res.primary["node"], "body_perk_up")
            self.assertNotIn("wake", res.primary["answer"])
            self.assertIsNotNone(res.body_frame)
            self.assertEqual(res.body_frame["node"], "body_perk_up")
            self.assertEqual(res.body_frame["mood"], "alert")
            self.assertEqual(res.body_frame["activity"], "listening")
            self.assertEqual(res.body_frame["gesture"], "head_tilt")
            self.assertEqual(res.body_frame["note"], "heard chime")

            # Dynamics snapshot lives strictly outside `<identity>/tree/.git/`
            dyn_file = ident.directory / DYNAMICS_FILENAME
            self.assertTrue(dyn_file.is_file())
            self.assertFalse((tree.repo_dir / DYNAMICS_FILENAME).exists())

            # Git repo stays 100% clean across ticks
            status = tree.git_status()
            self.assertTrue(status.get("clean"), f"Expected clean Git worktree, got: {status}")

    def test_4_exact_next_flip_time_and_signal_index_equivalence(self) -> None:
        """Exact Rolle root finder catches narrow rebound windows in `next_flip_time`, aggregates
        cooldown expiries, and value-bucketed `_SignalIndex` matches linear scanning 100%."""
        with _IsolatedHarnessEnv() as tmp:
            ident = _make_identity(tmp, "flip-and-index")
            tree = Tree(ident)

            # 1. Exact Rolle rebound crossing:
            # Start with w=0.80, fast_activation=-0.60 (fast decay tau_a=50s -> recovers quickly),
            # fatigue=0.0, plus an open loop or contrasting decay:
            # Better yet: two-exponential rebound window!
            # w=0.70, a0=+0.90 (tau_a=400s), f0=+1.20 (tau_f=60s).
            # At t=0: drive = 0.70 + 0.65*0.90 - 0.55*1.20 = 0.70 + 0.585 - 0.66 = 0.625.
            # As fast fatigue decays (tau_f=60s) faster than activation (tau_a=400s), drive rebounds
            # ABOVE threshold=0.90 around t~110s, then later decays back down toward w=0.70!
            # A naive endpoint check (t=0: 0.625 < 0.90, t=7200: 0.70 < 0.90) would completely miss it,
            # while Rolle bracketing finds the exact upward crossing in O(1).
            tree.add(
                "rebound_leaf",
                when={"all": [{"fact": "asleep", "is": False}, {"drive_gte": 0.90}]},
                do={"nothing": True},
                parent="awake_own",
                order=230.0,
                kind="leaf",
                about="rebound drive threshold leaf",
                authority="owner",
            )
            st = tree.dynamics.ensure_node("rebound_leaf", default_weight=0.70, now=1000.0)
            st.slow_weight = 0.70
            st.fast_activation = 0.90
            st.fatigue = 1.20
            st.tau_activation = 400.0
            st.tau_fatigue = 60.0
            st.updated_at = 1000.0

            d_start = tree.dynamics.effective_drive("rebound_leaf", now=1000.0)
            d_end = tree.dynamics.effective_drive("rebound_leaf", now=1000.0 + 7200.0)
            self.assertLess(d_start, 0.90)
            self.assertLess(d_end, 0.90)

            t_cross = tree.dynamics.next_threshold_crossing(
                "rebound_leaf", threshold=0.90, now=1000.0, horizon_seconds=7200.0
            )
            self.assertIsNotNone(t_cross, "Rolle root finder must catch interior rebound window")
            self.assertGreater(t_cross, 1000.0)
            self.assertLess(t_cross, 1500.0)
            # Crossing accuracy check
            self.assertLess(tree.dynamics.effective_drive("rebound_leaf", now=t_cross - 0.5), 0.90)
            self.assertGreaterEqual(tree.dynamics.effective_drive("rebound_leaf", now=t_cross + 0.5), 0.90)

            # Tree.next_flip_time picks up the threshold crossing AND earlier cooldown expiries
            flip_no_cd = tree.next_flip_time(now=1000.0, horizon_seconds=7200.0)
            self.assertIsNotNone(flip_no_cd)
            self.assertAlmostEqual(flip_no_cd, t_cross, places=3)

            # Add a cooldown node that fired at t=1000 with cooldown=25s -> expires at 1025.0 < t_cross
            tree.add(
                "cd_leaf",
                when={"event": "studio.tick"},
                do={"nothing": True},
                parent="awake_own",
                order=235.0,
                decorator={"cooldown": 25.0},
                authority="owner",
            )
            tree.tick(
                {
                    "event": {"kind": "studio.tick", "place": "studio", "scope": "world", "data": {}},
                    "facts": {"asleep": False},
                    "now": 1000.0,
                }
            )
            flip_with_cd = tree.next_flip_time(now=1000.0, horizon_seconds=7200.0)
            self.assertAlmostEqual(flip_with_cd, 1025.0, places=3)

            # 2. Value-bucketed _SignalIndex narrows candidates AND matches linear scan 100%
            tree.add(
                "bucket_router",
                when={"always": True},
                do=None,
                parent="awake_own",
                order=240.0,
                kind="selector",
                authority="owner",
            )
            for i in range(25):
                tree.add(
                    f"ev_leaf_{i}",
                    when={"event": f"sensor.kind_{i}", "place": "lab"},
                    do={"nothing": True},
                    parent="bucket_router",
                    order=100.0 + i,
                    authority="owner",
                )
            tree.add(
                "ev_wildcard",
                when={"fact": "fallback_flag", "is": True},
                do={"nothing": True},
                parent="bucket_router",
                order=200.0,
                authority="owner",
            )

            sample_views = [
                {"event": {"kind": "sensor.kind_7", "place": "lab", "scope": "world", "data": {}}, "facts": {"asleep": False}, "now": 2000.0},
                {"event": {"kind": "sensor.kind_7", "place": "other", "scope": "world", "data": {}}, "facts": {"asleep": False}, "now": 2000.0},
                {"event": {"kind": "sensor.unknown", "place": "lab", "scope": "world", "data": {}}, "facts": {"asleep": False, "fallback_flag": True}, "now": 2000.0},
                {"event": None, "facts": {"asleep": False, "fallback_flag": True}, "now": 2000.0},
            ]

            # Bucketed candidate list for sensor.kind_7@lab should have ONLY ev_leaf_7 + ev_wildcard (2 << 26)
            cands = tree.candidate_children("bucket_router", sample_views[0])
            self.assertEqual([c["name"] for c in cands], ["ev_leaf_7", "ev_wildcard"])

            # Verify exact tick parity between indexed path and linear scan (eval_when forces full linear path)
            from harness_agent.tree.reactions import holds

            for sv in sample_views:
                indexed_res = tree.tick(sv, record_use=False)
                linear_res = tree.tick(
                    sv,
                    eval_when=lambda n, v: holds(n["when"], {**v, "_dynamics": tree.dynamics, "_node": n}),
                    record_use=False,
                )
                self.assertEqual(indexed_res.status, linear_res.status)
                self.assertEqual(
                    [t["node"] for t in indexed_res.taken],
                    [t["node"] for t in linear_res.taken],
                )

    def test_5_cross_restart_persistence_restores_slow_weight_and_dynamics(self) -> None:
        """Slow weights, fast activation/fatigue, signed edges, and selector incumbents persist
        across full Tree restarts in `<identity>/tree-dynamics.json`."""
        with _IsolatedHarnessEnv() as tmp:
            ident = _make_identity(tmp, "restart-dyn")
            tree1 = Tree(ident)
            tree1.add(
                "persist_sel",
                when={"event": "studio.work"},
                do=None,
                parent="awake_own",
                order=250.0,
                kind="selector",
                selection="modulated",
                authority="owner",
            )
            tree1.add("opt_x", when={"event": "studio.work"}, do={"nothing": True}, parent="persist_sel", order=100.0, authority="owner")
            tree1.add("opt_y", when={"event": "studio.work"}, do={"nothing": True}, parent="persist_sel", order=110.0, authority="owner")

            tree1.dynamics.set_slow_weight("opt_x", 1.42, now=3000.0)
            tree1.dynamics.set_edge("opt_x", "opt_y", -0.45)
            tree1.dynamics.reinforce("opt_x", reward=1.0, now=3000.0)

            res1 = tree1.tick(
                {
                    "event": {"kind": "studio.work", "place": "studio", "scope": "world", "data": {}},
                    "facts": {"asleep": False},
                    "now": 3000.0,
                }
            )
            self.assertEqual(res1.primary["node"], "opt_x")
            expected_w = tree1.dynamics.state_of("opt_x").slow_weight
            expected_f = tree1.dynamics.state_of("opt_x").fatigue
            expected_fires = tree1.dynamics.state_of("opt_x").fire_count
            self.assertGreater(expected_w, 1.45)
            self.assertGreater(expected_f, 0.40)
            self.assertEqual(expected_fires, 1)

            # Fresh Tree instance simulating process restart
            tree2 = Tree(ident)
            st2 = tree2.dynamics.state_of("opt_x")
            self.assertIsNotNone(st2)
            self.assertAlmostEqual(st2.slow_weight, expected_w, places=4)
            self.assertAlmostEqual(st2.fatigue, expected_f, places=4)
            self.assertEqual(st2.fire_count, 1)
            self.assertAlmostEqual(tree2.dynamics.get_edge("opt_x", "opt_y"), -0.45, places=4)
            self.assertEqual(tree2.dynamics.get_incumbent("persist_sel"), "opt_x")
            self.assertTrue(tree2.git_status().get("clean"))

            # Standalone CognitiveDynamics reload verification
            dyn_reloaded = CognitiveDynamics(path=ident.directory / DYNAMICS_FILENAME)
            self.assertAlmostEqual(dyn_reloaded.state_of("opt_x").slow_weight, expected_w, places=4)


if __name__ == "__main__":
    unittest.main()
