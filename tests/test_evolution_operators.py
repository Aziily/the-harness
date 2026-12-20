"""Tree evolution operators: the three contracts the evolution closure rests on.

(a) The settlement prompt carries only `(x_k, a_k, tau_k)` and a summary of soft leaves: nothing
    else a caller leaves on an item reaches the model. It asks for a binary `gain` and an optional
    reversible absorb plan, and `check_absorb_plan` (Gate 0 on declared effects, generalizable
    specific `when`, safety sentinels) decides whether a returned plan may grow.
(b) A counterexample split is `keep = phi and not psi`, `exception = phi and psi`, verified with
    the tree's own evaluator: the positive event stays on the zero-model leaf, the counterexample
    goes back to `wake`, on a real tree. A `psi` cut from a one-off literal is refused.
(c) Dead-leaf selection does not depend on a weight that recovers by itself: a branch that woke
    for nothing and went quiet is still selected after its recovered weight is back at baseline.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest import TestCase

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

from harness_agent.memory.state import Identity  # noqa: E402
from harness_agent.tree.dynamics import CognitiveDynamics  # noqa: E402
from harness_agent.tree.evolution import (  # noqa: E402
    SplitPlan,
    build_blank_settlement_prompt,
    check_absorb_plan,
    plan_counterexample_split,
    select_prunable_soft_leaves,
)
from harness_agent.tree.reactions import SEED_NODE_NAMES, Tree, check_condition, holds  # noqa: E402

FREE = {
    "asleep": False, "paused": False, "busy": False, "chat_busy": False, "place_thread_busy": False,
    "proactive_mode": "on", "pace_ok": True, "learning_mode": "off", "chat_others": False,
    "has_pending_work": False, "calendar_active_block": False, "free_slot_minutes": 60,
    "idle_settled": False, "fault_backoff_active": False, "idle_backoff_ok": True,
}
PING_LEAF = {
    "name": "quiet_ping", "kind": "leaf", "invariant": "soft", "parent": "awake_own",
    "when": {"event": "world.ping"}, "do": {"nothing": True},
}
ROUTINE = {"kind": "world.ping", "scope": "world", "place": "commons",
           "data": {"severity": "info", "tags": ["routine"]}}
URGENT = {"kind": "world.ping", "scope": "world", "place": "commons",
          "data": {"severity": "critical", "tags": ["routine"], "request_id": "r-5521"}}


def _view(event: dict) -> dict:
    return {"event": {**event, "own": False}, "facts": dict(FREE), "now": 1_000.0,
            "action": {"name": "wake", "verb": "wake"}}


class SettlementPromptTests(TestCase):
    def test_prompt_carries_only_x_a_tau_and_the_soft_leaf_summary(self):
        items = [{
            "episode_id": 7,
            "branch": "unhandled_world",
            "trigger_event": {"kind": "commons.message", "place": "commons", "data": {"text": "X_MARK"}},
            "verbs": ["commons.send", "A_MARK"],
            "consequences": {"events": [{"kind": "commons.message", "data": {"text": "TAU_MARK"}}], "to_version": 12},
            "persona": "PERSONA_LEAK", "soul": "SOUL_LEAK", "memory": {"k": "MEMORY_LEAK"},
            "messages": [{"role": "user", "content": "HISTORY_LEAK"}], "history": "HISTORY_LEAK_2",
            "summary": "SUMMARY_LEAK",
        }]
        soft = [
            dict(PING_LEAF, about="ABOUT_LEAK", origin={"by": "agent", "note": "ORIGIN_LEAK"}),
            {"name": "hard_guard", "kind": "leaf", "invariant": "hard", "when": {"event": "a"}, "do": {"stop": True}},
            {"name": "some_selector", "kind": "selector", "invariant": "soft"},
            {"name": "switched_off", "kind": "leaf", "invariant": "soft", "enabled": False,
             "when": {"event": "b"}, "do": {"nothing": True}},
        ]
        prompt = build_blank_settlement_prompt(items, soft)
        for kept in ("X_MARK", "A_MARK", "TAU_MARK", "quiet_ping", '"episode_id": 7'):
            self.assertIn(kept, prompt)
        for leaked in ("PERSONA_LEAK", "SOUL_LEAK", "MEMORY_LEAK", "HISTORY_LEAK", "SUMMARY_LEAK",
                       "ABOUT_LEAK", "ORIGIN_LEAK", "hard_guard", "some_selector", "switched_off"):
            self.assertNotIn(leaked, prompt)
        # what it asks for: a binary gain and an optional reversible plan, with Gate 0 stated
        self.assertIn("gain (0 or 1)", prompt)
        for kind in ('"skill"', '"nothing"', '"inject"'):
            self.assertIn(kind, prompt)
        for barred in ("deletes", "sends", "publishes", "pays", "irreversible"):
            self.assertIn(barred, prompt)
        example = json.loads(prompt.rsplit("e.g.:\n", 1)[1])
        self.assertEqual([s["gain"] for s in example["settlements"]], [0, 1])

    def test_absorb_plan_gate_refuses_irreversible_and_unsafe_plans(self):
        when = {"event": "world.ping", "match": {"severity": "info"}}
        for do in ({"nothing": True}, {"inject": {"text": "check the queue first"}},
                   {"skill": "digest_feed", "args": {}}):
            self.assertEqual(check_absorb_plan({"when": when, "do": do}), (True, "ok"), do)
        # Gate 0 on declared effects, wherever they are declared
        for effect in ("delete", "send", "publish", "pay", "irreversible", "send:room", "external_irreversible"):
            for kwargs, do in (
                ({}, {"skill": "s", "effects": [effect]}),
                ({"effects": [effect]}, {"skill": "s"}),
                ({"skill_row": {"name": "s", "effects": [effect]}}, {"skill": "s"}),
            ):
                ok, why = check_absorb_plan({"when": when, "do": do}, **kwargs)
                self.assertFalse(ok, (effect, do, kwargs))
                self.assertTrue(why.startswith("gate0"), why)
        # only zero-model actions can be absorbed
        self.assertFalse(check_absorb_plan({"when": when, "do": {"wake": True}})[0])
        self.assertFalse(check_absorb_plan({"when": when, "do": {"skill": "s", "nothing": True}})[0])
        # catch-alls, one-off literals, and anything that would swallow the owner or the evolution pass
        for bad_when in (
            {"always": True},
            {"event": "*"},
            {"event": "world.ping", "match": {"request_id": "r-5521"}},
            {"event": "world.ping", "match": {"note": "9b2d6c1e-0f4a-4c1b-8a57-3e1d2c4b5a69"}},
            {"event": "owner.message"},
            {"event": "evolution.maintain_settled"},
            {"event": "commons.message", "match": {"tags": {"contains": "room"}}},
        ):
            self.assertFalse(check_absorb_plan({"when": bad_when, "do": {"nothing": True}})[0], bad_when)


class CounterexampleSplitTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="evo-ops-"))
        self._old_env = {k: os.environ.get(k) for k in ("HARNESS_HOME", "HARNESS_DATA", "HARNESS_CACHE")}
        for key in self._old_env:
            os.environ[key] = str(self.root / key.lower())

    def tearDown(self) -> None:
        for key, val in self._old_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        shutil.rmtree(self.root, ignore_errors=True)

    def test_split_separates_the_two_events_on_a_real_tree(self):
        plan = plan_counterexample_split(PING_LEAF, ROUTINE, URGENT)
        self.assertTrue(plan.ok, plan.reason)
        # the inferred psi skipped the one-off request id and took the generalizable field
        self.assertEqual(plan.discriminating_when, {"event": "world.ping", "match": {"severity": "critical"}})
        keep, exc = check_condition(plan.keep_when), check_condition(plan.exception_when)
        self.assertTrue(holds(keep, _view(ROUTINE)) and not holds(exc, _view(ROUTINE)))
        self.assertTrue(holds(exc, _view(URGENT)) and not holds(keep, _view(URGENT)))

        tree = Tree(Identity("evo-ops"))
        tree.add("quiet_ping", when=plan.keep_when, do=PING_LEAF["do"], parent="awake_own",
                 before="paced_own", kind="leaf", about="routine ping", authority="own")
        tree.add("quiet_ping_exception", when=plan.exception_when, do={"wake": True}, parent="awake_own",
                 before="quiet_ping", kind="leaf", about="ping that needs a look", authority="own")

        def taken(event: dict) -> list[tuple[str, dict]]:
            tick = tree.judge_tick({"event": {**event, "time": 1_000.0}, "facts": dict(FREE),
                                    "now": 1_000.0, "loops": []})
            return [(t["node"], t.get("answer") or {}) for t in tick.taken]

        self.assertEqual(taken(ROUTINE), [("quiet_ping", {"nothing": True})])
        self.assertEqual(taken(URGENT), [("quiet_ping_exception", {"wake": True})])
        # a third event of the routine class stays zero-model, a third urgent one wakes
        self.assertEqual(taken({**ROUTINE, "data": {"severity": "debug"}})[0][0], "quiet_ping")
        self.assertEqual(taken({**URGENT, "data": {"severity": "critical"}})[0][0], "quiet_ping_exception")

    def test_one_off_literals_and_non_separating_predicates_are_refused(self):
        one_offs = (
            {"event": "world.ping", "match": {"request_id": "r-5521"}},                       # id key
            {"event": "world.ping", "match": {"ref": "9b2d6c1e-0f4a-4c1b-8a57-3e1d2c4b5a69"}},  # uuid
            {"event": "world.ping", "match": {"source": "C:\\Users\\someone\\note.txt"}},      # absolute path
            {"event": "world.ping", "match": {"source": "/tmp/run-1/out.json"}},
            {"event": "world.ping", "match": {"seen": "2026-12-19T23:00:00Z"}},               # timestamp
            {"event": "world.ping", "match": {"seen": 1797741106.05}},                         # epoch
            {"event": "world.ping", "match": {"digest": "3c303054c1018322aa10"}},              # hash
        )
        for psi in one_offs:
            plan = plan_counterexample_split(PING_LEAF, ROUTINE, URGENT, discriminating_when=psi)
            self.assertFalse(plan.ok, psi)
            self.assertIsNone(plan.keep_when)
            self.assertIn("non-generalizable", plan.reason)
        # a predicate that holds on the positive event does not separate anything
        same_side = plan_counterexample_split(
            PING_LEAF, ROUTINE, URGENT, discriminating_when={"event": "world.ping", "match": {"tags": {"contains": "routine"}}},
        )
        self.assertFalse(same_side.ok)
        # events that differ only in a one-off field have no generalizable split
        twin = {**ROUTINE, "data": {**ROUTINE["data"], "request_id": "r-9"}}
        self.assertEqual(
            plan_counterexample_split(PING_LEAF, ROUTINE, twin),
            SplitPlan(False, None, None, None, "no generalizable discriminating predicate separates the two events"),
        )
        # the counterexample must be an event the leaf actually took, and the leaf must be zero-model
        stranger = {"kind": "world.other", "place": "commons", "data": {"severity": "critical"}}
        self.assertFalse(plan_counterexample_split(PING_LEAF, ROUTINE, stranger).ok)
        self.assertFalse(plan_counterexample_split({**PING_LEAF, "do": {"wake": True}}, ROUTINE, URGENT).ok)


class DeadLeafSelectionTests(TestCase):
    T0 = 5_000_000.0
    DAY = 86_400.0

    @staticmethod
    def _leaf(name: str, **over) -> dict:
        return {"name": name, "kind": "leaf", "invariant": "soft", "parent": "paced_own",
                "when": {"event": "world.idle"}, "do": {"wake": True}, "enabled": True, **over}

    def test_a_branch_that_woke_for_nothing_is_selected_after_its_weight_recovered(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "tree-dynamics.json"
            dyn = CognitiveDynamics(path=path)
            for k in range(8):
                dyn.reinforce_chain(["vain_branch"], reward=-1.5, now=self.T0 + k, persist=True)
            dyn.reinforce_chain(["earning_branch"], reward=1.0, now=self.T0, persist=True)
            later = self.T0 + 2 * self.DAY
            # the weight the dispatcher sees has drifted back to baseline: a rule reading it never fires
            self.assertGreater(dyn.current_weight("vain_branch", now=later), 0.99)
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            self.assertLess(snapshot["states"]["vain_branch"]["slow_weight"], 0.25)
            nodes = [self._leaf("vain_branch"), self._leaf("earning_branch")]
            usage = {"vain_branch": {"uses": 8, "last": self.T0 + 7},
                     "earning_branch": {"uses": 1, "last": self.T0}}
            self.assertEqual(
                select_prunable_soft_leaves(nodes, dynamics_state=snapshot, leaf_usage=usage, now=later),
                ["vain_branch"],
            )
            # still firing inside the window: left to the competition, not removed
            self.assertEqual(
                select_prunable_soft_leaves(nodes, dynamics_state=snapshot, leaf_usage=usage,
                                            now=self.T0 + 0.5 * self.DAY),
                [],
            )

    def test_usage_rules_and_protection(self):
        now = self.T0 + 3 * self.DAY
        old = self.T0
        nodes = [
            self._leaf("never_matched", do={"nothing": True}),
            self._leaf("keeps_failing", do={"skill": "s"}),
            self._leaf("rare_but_useful", do={"skill": "s"}),
            self._leaf("just_grown", do={"nothing": True}),
            self._leaf("age_unknown", do={"nothing": True}),
            self._leaf("owner_made", origin={"by": "owner"}),
            self._leaf("guard", invariant="hard"),
            self._leaf("switched_off", enabled=False),
            {"name": "a_selector", "kind": "selector", "invariant": "soft", "enabled": True},
            self._leaf(sorted(SEED_NODE_NAMES)[0]),
        ]
        usage = {
            "never_matched": {"uses": 0, "created": old},
            "keeps_failing": {"uses": 5, "done": 1, "failed": 4, "last": old + 100.0},
            "rare_but_useful": {"uses": 4, "done": 4, "failed": 0, "last": old},
            "just_grown": {"uses": 0, "created": now - 600.0},
            "age_unknown": {"uses": 0},
            "owner_made": {"uses": 0, "created": old},
            "guard": {"uses": 0, "created": old},
            "switched_off": {"uses": 0, "created": old},
            "a_selector": {"uses": 0, "created": old},
            sorted(SEED_NODE_NAMES)[0]: {"uses": 0, "created": old},
        }
        self.assertEqual(
            select_prunable_soft_leaves(nodes, dynamics_state=None, leaf_usage=usage, now=now),
            ["never_matched", "keeps_failing"],
        )
        # a low stored weight alone condemns an idle leaf, in either accepted state shape
        for state in ({"states": {"rare_but_useful": {"slow_weight": 0.2, "updated_at": old}}},
                      {"rare_but_useful": {"slow_weight": 0.2, "updated_at": old}}):
            self.assertIn(
                "rare_but_useful",
                select_prunable_soft_leaves(nodes, dynamics_state=state, leaf_usage=usage, now=now),
            )
        self.assertNotIn(
            "rare_but_useful",
            select_prunable_soft_leaves(nodes, dynamics_state={"rare_but_useful": {"slow_weight": 0.2}},
                                        leaf_usage=usage, now=now, min_weight=0.1),
        )
