"""Milestone 5, contract-driven tree self-check and upgrade.

The upgrade no longer recognises old builtins by remembered values. The target of a required
plane node is its current seed definition; what the platform last wrote is read from the tree's
own Git history. These tests use made-up "old" values on purpose: nothing here or in the module
knows any past seed.

(a) A tree whose builtins the platform wrote under an older contract, with a custom node and an
    owner-edited builtin, upgrades on boot: untouched builtins become the target, the owner's
    edit is carried over clause by clause, the custom node is byte-identical, and the next boot
    changes nothing. When the target moves again the same tree follows it.
(b) Edits that collide with the contract are found, kept or merged minimally, and reported per
    node with their source and a field diff; static pacing an author put inside the competition
    is reported and left alone.
(c) A rewrite of a custom node that changes dispatch is refused with the tree untouched, and a
    failure after the swap restores every byte.
(e) The behaviour gate judges a changed dispatch by who lost the event. A builtin whose own
    timing changed, taking idle ticks nobody of the resident's was catching, upgrades. A target
    that lets a builtin take an event from a learned leaf, or a non-idle event from the generic
    builtin fallback, is refused with the tree untouched and the loss named per leaf; so is a
    target that moves a builtin group behind a leaf that then swallows what a custom leaf in the
    group used to catch.
(d) The backup verifies and `rollback` returns the pre-upgrade bytes.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401

from harness_agent.memory import state
from harness_agent.tree import migration
from harness_agent.tree.reactions import Tree, check_condition, holds
from harness_agent.tree.tree_git import _run_git, write_node_file

MAINT = "evolution_blank_maintenance"
PROBE = "cognitive_world_probe"
SETTLE = "body_idle_settle"
GROUP = "cognitive_branches"
ROOM = {"fact": "chat_place", "is": "study"}
OLD_GATE = {"fact": "chat_quiet_seconds", "gte": 4242}


def _tree_bytes(identity) -> dict[str, str]:
    tree_dir = identity.directory / "tree"
    files = [tree_dir / "manifest.json", *sorted((tree_dir / "nodes").glob("*.json"))]
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files if p.is_file()}


def _view(facts: dict, event: str = "") -> dict:
    return {"event": {"kind": event, "scope": "world", "data": {}, "own": False}, "facts": facts, "now": 1.0}


WORLD_EVENTS = ["world.idle", "world.changed", "world.collision"]


def _clauses(when: dict) -> list:
    return list(when["all"]) if "all" in when else [when]


def _idle_leaf(name: str, *, gated: bool, events, parent: str = GROUP) -> dict:
    """One seed generation's definition of a builtin idle leaf, written out by the test so that
    it does not depend on what the shipped seed looks like today: placed under `parent`,
    answering `events`, with a made-up static drive threshold and refractory when `gated`."""
    node = json.loads(json.dumps(migration._CANONICAL_ALL_BY_NAME[name]))
    node["parent"] = parent
    node.pop("decorator", None)
    facts = [c for c in _clauses(node["when"]) if "fact" in c]
    node["when"] = {"all": [{"event": events}, *facts, *([{"drive_gte": 1.31}] if gated else [])]}
    if gated:
        node["decorator"] = {"refractory": 77.0}
    return node


def _maint(*, gated: bool) -> dict:
    node = json.loads(json.dumps(migration._CANONICAL_ALL_BY_NAME[MAINT]))
    node.pop("decorator", None)
    branch = next(c for c in node["when"]["any"] if "all" in c)
    branch["all"] = [c for c in branch["all"] if c.get("fact") != "chat_quiet_seconds"]
    if gated:
        branch["all"].append({"fact": "chat_quiet_seconds", "gte": 99})
        node["decorator"] = {"cooldown": 31.0}
    return node


def _gated_generation() -> dict:
    """A seed generation with static pacing on all three nodes and both idle leaves in the group
    that sits ahead of `awake_own`."""
    return {
        MAINT: _maint(gated=True),
        PROBE: _idle_leaf(PROBE, gated=True, events=WORLD_EVENTS),
        SETTLE: _idle_leaf(SETTLE, gated=True, events="world.idle"),
    }


class ContractMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        patch = mock.patch.dict(os.environ, {"HARNESS_HOME": self._tmp.name, "HARNESS_DATA": self._tmp.name})
        patch.start()
        self.addCleanup(patch.stop)

    def _old_platform_tree(self, name: str):
        """A tree whose maintenance and probe builtins were written by the platform under an
        older contract (system-authored commit), plus one custom leaf."""
        ident = state.create(name)
        tree = Tree(ident)
        tree_dir = ident.directory / "tree"
        target = migration._CANONICAL_ALL_BY_NAME
        old_maint = json.loads(json.dumps(target[MAINT]))
        old_maint["decorator"] = {"cooldown": 777.0}
        gated = next(c for c in old_maint["when"]["any"] if "all" in c)
        gated["all"] = [c for c in gated["all"] if c.get("fact") != "chat_quiet_seconds"] + [OLD_GATE]
        old_probe = json.loads(json.dumps(target[PROBE]))
        old_probe.pop("tags", None)
        write_node_file(tree_dir, old_maint)
        write_node_file(tree_dir, old_probe)
        tree.git.commit_all("seed layer of an older release", author="system")
        tree = Tree(ident)
        tree.add("custom_ping_quiet", when={"event": "world.custom_ping"}, do={"nothing": True},
                 about="agent-grown leaf", parent="awake_own", authority="own")
        return ident, old_maint

    def _owner_adds_room(self, ident) -> None:
        tree = Tree(ident)
        when = json.loads(json.dumps(tree.node(MAINT)["when"]))
        next(c for c in when["any"] if "all" in c)["all"].append(ROOM)
        tree.edit(MAINT, when=when, authority="owner")

    # (a) -----------------------------------------------------------------------------------
    def test_fresh_tree_has_nothing_to_change(self) -> None:
        ident = state.create("m5-fresh")
        Tree(ident)
        doc = migration.doctor(ident)
        self.assertEqual((doc["status"], doc["outdated_nodes"], doc["contract_findings"]), ("current", [], []))
        self.assertIsNone(migration.auto_upgrade_if_eligible(ident))

    def test_old_platform_tree_upgrades_on_boot_and_keeps_the_owner_edit(self) -> None:
        ident, _old = self._old_platform_tree("m5-boot")
        self._owner_adds_room(ident)
        custom_before = (ident.directory / "tree" / "nodes" / "custom_ping_quiet.json").read_bytes()

        doc = migration.doctor(ident)
        self.assertEqual(doc["status"], "upgrade_available")
        by_node = {f["node"]: f for f in doc["contract_findings"]}
        self.assertEqual((by_node[PROBE]["source"], by_node[PROBE]["action"]), ("builtin", "replace"))
        self.assertEqual((by_node[MAINT]["source"], by_node[MAINT]["action"]), ("owner", "merge"))

        report = migration.auto_upgrade_if_eligible(ident)
        self.assertTrue(report and report.get("ok"), report)
        tree = Tree(ident)
        target = migration._CANONICAL_ALL_BY_NAME
        # untouched builtin: exactly the target
        self.assertEqual(
            {f: tree.node(PROBE).get(f) for f in migration._CONTRACT_FIELDS},
            {f: target[PROBE].get(f) for f in migration._CONTRACT_FIELDS},
        )
        # owner-edited builtin: contract applied around the edit
        maint = tree.node(MAINT)
        gated = next(c for c in maint["when"]["any"] if "all" in c)["all"]
        self.assertIn(ROOM, gated)
        self.assertNotIn(OLD_GATE, gated)
        self.assertEqual(maint.get("decorator"), target[MAINT].get("decorator"))
        target_gated = next(c for c in target[MAINT]["when"]["any"] if "all" in c)["all"]
        self.assertCountEqual([c for c in gated if c != ROOM], target_gated)
        # custom node untouched, each change reported with its source and a field diff
        self.assertEqual((ident.directory / "tree" / "nodes" / "custom_ping_quiet.json").read_bytes(), custom_before)
        diffs = {d["node"]: d for d in report["node_diffs"]}
        self.assertEqual(diffs[MAINT]["source"], "owner")
        self.assertEqual(diffs[MAINT]["fields"]["decorator"]["before"], {"cooldown": 777.0})
        self.assertIn("when", diffs[MAINT]["fields"])
        self.assertTrue(migration.doctor(ident)["verified_backups"])
        # history still says: platform wrote the node, then the owner edited it
        log = _run_git(ident.directory / "tree", "log", "-2", "--format=%an|%s", "--", f"nodes/{MAINT}.json").stdout
        self.assertEqual(log.splitlines()[0].split("|")[0], "Owner")
        self.assertTrue(log.splitlines()[1].split("|")[1].startswith("upgrade:"))
        # so the next boot finds nothing to do and the owner's clause is still there
        self.assertEqual(migration.doctor(ident)["status"], "current")
        self.assertIsNone(migration.auto_upgrade_if_eligible(ident))
        self.assertIn(ROOM, next(c for c in Tree(ident).node(MAINT)["when"]["any"] if "all" in c)["all"])

    def test_the_same_tree_follows_the_target_when_the_seed_drops_its_static_gates(self) -> None:
        ident, _old = self._old_platform_tree("m5-follow")
        self._owner_adds_room(ident)
        with mock.patch.dict(migration._CANONICAL_ALL_BY_NAME, _gated_generation()):
            self.assertTrue(migration.auto_upgrade_if_eligible(ident)["ok"])
            self.assertEqual(Tree(ident).node(MAINT)["decorator"], {"cooldown": 31.0})
        # The seed moves on: no quiet gate and no cooldown on maintenance; the probe loses its
        # static drive threshold and refractory and answers idle ticks only.
        new_maint = _maint(gated=False)
        new_probe = _idle_leaf(PROBE, gated=False, events="world.idle")
        moved_on = {**_gated_generation(), MAINT: new_maint, PROBE: new_probe}
        # A leaf the gate is told to treat as an untouched builtin that answers idle ticks.
        Tree(ident).add("idle_fallback_sim", do={"nothing": True}, about="stand-in builtin idle absorber",
                        when={"all": [{"event": "world.idle"}, {"fact": "unread_world_changes", "lte": 0}]},
                        parent="paced_own", authority="own")
        builtin = frozenset(migration.SEED_NODE_NAMES) | {"idle_fallback_sim"}
        with mock.patch.dict(migration._CANONICAL_ALL_BY_NAME, moved_on), \
                mock.patch.object(migration, "SEED_NODE_NAMES", builtin):
            report = migration.auto_upgrade_if_eligible(ident)
            self.assertTrue(report and report.get("ok"), report)
            tree = Tree(ident)
            self.assertEqual(tree.node(PROBE)["when"], new_probe["when"])
            self.assertIsNone(tree.node(PROBE).get("decorator"))
            maint = tree.node(MAINT)
            self.assertIsNone(maint.get("decorator"))
            self.assertNotIn("chat_quiet_seconds", json.dumps(maint["when"]))
            when = check_condition(maint["when"])
            facts = {"settled_unmaintained_episodes": 1, "asleep": False, "learning_mode": "on",
                     "busy": False, "has_pending_work": False}
            # the owner's room still bounds the situational branch, with the old gate gone
            self.assertTrue(holds(when, _view({**facts, "chat_place": "study"})))
            self.assertFalse(holds(when, _view({**facts, "chat_place": "lounge"})))
            self.assertEqual(migration.doctor(ident)["status"], "current")
            # the probe's own timing changed (idle ticks it used to sit out) and no leaf of the
            # resident's lost anything: reported, not refused
            self.assertGreater(report["behavior_changes"][PROBE]["newly_fires"], 0)
            self.assertNotIn("custom_ping_quiet", report["behavior_consequences"])
            # a builtin handing it an idle tick is the contract's effect; the world-scoped
            # fallback never had the idle tick (the runtime does not emit it world-scoped)
            self.assertIn("idle_fallback_sim", report["behavior_consequences"])
            self.assertNotIn("unhandled_world", report["behavior_consequences"])
            # a pacing decorator the seed dropped leaves no key behind, in the file either
            for name in (PROBE, MAINT):
                on_disk = json.loads((ident.directory / "tree" / "nodes" / f"{name}.json").read_text(encoding="utf-8"))
                self.assertNotIn("decorator", on_disk)
        source = Path(migration.__file__).read_text(encoding="utf-8")
        self.assertNotIn("chat_quiet_seconds", source)
        self.assertFalse(hasattr(migration, "_is_upgradable_builtin_placeholder"))

    # (b) -----------------------------------------------------------------------------------
    def test_colliding_edits_are_found_kept_or_merged_minimally(self) -> None:
        ident, _old = self._old_platform_tree("m5-collide")
        tree = Tree(ident)
        # the agent re-paced the maintenance node itself and dropped a tag set on nothing else
        tree.edit(MAINT, decorator={"cooldown": 55.0}, authority="own")
        tree.add("paced_custom", when={"all": [{"event": "world.idle"}, {"drive_gte": 1.4}]},
                 do={"wake": True}, decorator={"refractory": 900.0}, about="agent's own paced branch",
                 parent="paced_own", authority="own")
        report = migration.upgrade(ident, dry_run=False)
        findings = {(f["node"], f["reason"]): f for f in report["contract_findings"]}
        maint = findings[(MAINT, "seed_contract")]
        self.assertEqual((maint["source"], maint["action"]), ("agent", "merge"))
        self.assertIn("decorator", maint["kept_fields"])
        self.assertIn("when", maint["fields"])       # the contract's part went in
        tree = Tree(ident)
        self.assertEqual(tree.node(MAINT)["decorator"], {"cooldown": 55.0})   # the agent's part stayed
        self.assertNotIn(OLD_GATE, next(c for c in tree.node(MAINT)["when"]["any"] if "all" in c)["all"])
        static = findings[("paced_custom", "static_gate_in_competition")]
        self.assertEqual((static["action"], sorted(static["gates"])), ("keep", ["drive_gte", "refractory"]))
        self.assertEqual(tree.node("paced_custom")["decorator"], {"refractory": 900.0})
        self.assertNotIn("paced_custom", report["updated_nodes"])

    def test_an_edit_the_layout_step_rewrites_is_still_an_edit_after_the_upgrade(self) -> None:
        ident = state.create("m5-layout")
        tree = Tree(ident)
        tree_dir = ident.directory / "tree"
        # A tree from before the competition layout, where the agent had paced the probe itself.
        legacy_gate = json.loads(json.dumps(tree.node("paced_own")))
        legacy_gate.pop("selection", None)
        write_node_file(tree_dir, legacy_gate)
        tree.git.commit_all("fixed-order layout of an older release", author="system")
        Tree(ident).edit(PROBE, decorator={"cooldown": 55.0}, authority="own")

        report = migration.upgrade(ident, dry_run=False)
        self.assertIn("paced_own", report["updated_nodes"])
        # whatever the layout step did to the agent's pacing, it is still the agent's and stays
        for _boot in range(2):
            self.assertIn(55.0, (Tree(ident).node(PROBE).get("decorator") or {}).values())
            doc = migration.doctor(ident)
            self.assertEqual((doc["status"], doc["outdated_nodes"]), ("current", []))
            self.assertIsNone(migration.auto_upgrade_if_eligible(ident))
        finding = next(f for f in migration.doctor(ident)["contract_findings"] if f["node"] == PROBE)
        self.assertEqual((finding["source"], finding["action"]), ("agent", "keep"))

    def test_condition_merge_keeps_what_was_added_and_refuses_what_it_cannot_separate(self) -> None:
        base = {"any": [{"event": "e"}, {"all": [{"fact": "a", "gte": 1}, {"fact": "q", "gte": 9}]}]}
        target = {"any": [{"event": "e"}, {"all": [{"fact": "a", "gte": 1}]}]}
        wrapped = {"all": [{"fact": "room", "is": "x"}, base]}
        self.assertEqual(migration._merge_condition(wrapped, base, target),
                         {"all": [{"fact": "room", "is": "x"}, target]})
        inner = {"any": [{"event": "e"}, {"all": [{"fact": "a", "gte": 1}, {"fact": "q", "gte": 9}, {"fact": "room", "is": "x"}]}]}
        self.assertEqual(migration._merge_condition(inner, base, target),
                         {"any": [{"event": "e"}, {"all": [{"fact": "a", "gte": 1}, {"fact": "room", "is": "x"}]}]})
        removed_one = {"any": [{"all": [{"fact": "a", "gte": 1}, {"fact": "q", "gte": 9}]}]}   # edit dropped the event branch
        self.assertEqual(migration._merge_condition(removed_one, base, target), {"any": [{"all": [{"fact": "a", "gte": 1}]}]})
        rewritten = {"event": "something.else"}                                              # no shared structure
        self.assertIs(migration._merge_condition(rewritten, base, target), migration._NO_MERGE)
        # a decorator emptied by the merge (edit removed one key, contract the other) is dropped
        node = {"name": "n", "kind": "leaf", "do": {"nothing": True}, "when": {"event": "e"}}
        merged, _changed, _kept = migration._three_way_node(
            {**node, "decorator": {"refractory": 9.0}},
            {**node, "decorator": {"refractory": 9.0, "cooldown": 5.0}},
            node,
        )
        self.assertNotIn("decorator", merged)
        # a probe view opens a guard that is written as a negation
        guard = {"all": [{"event": "e"}, {"not": {"fact": "busy", "is": True}}]}
        self.assertTrue(holds(check_condition(guard), migration._boundary_views([guard], {}, 1.0)[0]))

    # (c) -----------------------------------------------------------------------------------
    def test_a_rewrite_that_changes_dispatch_is_refused_and_an_equivalent_one_is_recorded(self) -> None:
        ident, _old = self._old_platform_tree("m5-gate")
        before = _tree_bytes(ident)
        head = Tree(ident).git.head_sha()

        def widen(name, node, _ctx):
            if name == "custom_ping_quiet":
                return {**node, "when": {"event": ["world.custom_ping", "intention.due"]}}
            return None

        with self.assertRaises(ValueError) as caught:
            migration.upgrade(ident, dry_run=False, adapters=[widen])
        self.assertIn("adapter rewrite changes dispatch", str(caught.exception))
        self.assertEqual(_tree_bytes(ident), before)
        self.assertEqual(Tree(ident).git.head_sha(), head)
        self.assertFalse((ident.directory / migration._UPGRADE_PENDING_NAME).exists())

        def same_meaning(name, node, _ctx):
            if name == "custom_ping_quiet":
                return {**node, "when": {"all": [{"event": "world.custom_ping"}]}}
            return None

        report = migration.upgrade(ident, dry_run=False, adapters=[same_meaning])
        self.assertEqual(report["adapted_nodes"], ["custom_ping_quiet"])
        diff = next(d for d in report["node_diffs"] if d["node"] == "custom_ping_quiet")
        self.assertEqual((diff["source"], diff["action"]), ("agent", "adapt"))
        self.assertEqual(diff["fields"]["when"]["after"], {"all": [{"event": "world.custom_ping"}]})

    def test_a_failure_after_the_swap_restores_every_byte(self) -> None:
        ident, _old = self._old_platform_tree("m5-atomic")
        self._owner_adds_room(ident)
        before = _tree_bytes(ident)
        head = Tree(ident).git.head_sha()
        real = migration.TreeGitRepo.commit_all

        def fail_on_reapply(repo, message, **kw):
            if message.startswith("reapply"):
                raise RuntimeError("disk full")
            return real(repo, message, **kw)

        with mock.patch.object(migration.TreeGitRepo, "commit_all", fail_on_reapply):
            with self.assertRaises(RuntimeError):
                migration.upgrade(ident, dry_run=False)
        self.assertEqual(_tree_bytes(ident), before)
        self.assertEqual(Tree(ident).git.head_sha(), head)
        self.assertFalse((ident.directory / migration._UPGRADE_PENDING_NAME).exists())
        self.assertEqual(migration.doctor(ident)["status"], "upgrade_available")

    # (e) -----------------------------------------------------------------------------------
    def _assert_refused_untouched(self, ident, before, head) -> None:
        self.assertEqual(_tree_bytes(ident), before)
        self.assertEqual(Tree(ident).git.head_sha(), head)
        self.assertFalse((ident.directory / migration._UPGRADE_PENDING_NAME).exists())

    def _resident_on_the_gated_generation(self, name: str):
        """An old platform tree brought to the gated generation: both idle leaves gated, in the
        group ahead of `awake_own`."""
        ident, _old = self._old_platform_tree(name)
        with mock.patch.dict(migration._CANONICAL_ALL_BY_NAME, _gated_generation()):
            self.assertTrue(migration.auto_upgrade_if_eligible(ident)["ok"])
        return ident

    def test_a_target_that_takes_events_from_learned_leaves_or_the_fallback_is_refused(self) -> None:
        ident = self._resident_on_the_gated_generation("m5-preempt")
        tree = Tree(ident)
        tree.add("learned_idle_quiet", when={"all": [{"event": "world.idle"}, {"fact": "unread_world_changes", "lte": 0}]},
                 do={"nothing": True}, about="learned: an idle tick with nothing unread needs no wake",
                 parent="paced_own", authority="own")
        tree.add("learned_changed_quiet", when={"event": "world.changed"}, do={"nothing": True},
                 about="learned: this kind of change needs no wake", parent="paced_own", authority="own")
        before, head = _tree_bytes(ident), Tree(ident).git.head_sha()
        # Static gates gone, the group still ahead of `awake_own`, the probe still listing
        # non-idle world events.
        loose = {
            **_gated_generation(),
            PROBE: _idle_leaf(PROBE, gated=False, events=WORLD_EVENTS),
            SETTLE: _idle_leaf(SETTLE, gated=False, events="world.idle"),
        }
        with mock.patch.dict(migration._CANONICAL_ALL_BY_NAME, loose):
            report = migration.auto_upgrade_if_eligible(ident)
            self.assertFalse(report["ok"], report)
            lost = {(v["leaf"], v["source"], v["event"]): v for v in report["behavior_violations"]}
            for key in (("learned_idle_quiet", "agent", "world.idle"),
                        ("learned_changed_quiet", "agent", "world.changed"),
                        ("unhandled_world", "builtin", "world.collision")):
                self.assertIn(key, lost, report["behavior_violations"])
                self.assertTrue(set(lost[key]["taken_by"]) & {PROBE, SETTLE}, lost[key])
                self.assertGreater(lost[key]["views"], 0)
            self.assertIn("learned_idle_quiet", report["error"])
            self._assert_refused_untouched(ident, before, head)
            self.assertEqual(migration.doctor(ident)["status"], "upgrade_available")

    def test_moving_a_builtin_group_behind_the_fallback_is_refused_when_a_custom_leaf_lived_in_it(self) -> None:
        ident = self._resident_on_the_gated_generation("m5-regroup")
        target = migration._CANONICAL_ALL_BY_NAME
        moved = json.loads(json.dumps(target[GROUP]))
        moved["order"] = float(target["awake_own"]["order"]) + 25.0
        with mock.patch.dict(migration._CANONICAL_ALL_BY_NAME, {**_gated_generation(), GROUP: moved}):
            # With nothing of the resident's inside the group the move itself is the contract's.
            plan = migration.upgrade(ident, dry_run=True)
            self.assertTrue(plan["ok"] and GROUP in plan["updated_nodes"], plan)
            Tree(ident).add("custom_world_quiet", when={"event": "world.custom"}, do={"nothing": True},
                            about="agent-grown absorber inside the group", parent=GROUP, authority="own")
            before, head = _tree_bytes(ident), Tree(ident).git.head_sha()
            with self.assertRaises(migration.UpgradeRefused) as caught:
                migration.upgrade(ident, dry_run=False)
            self.assertEqual(
                [(v["leaf"], v["source"], v["event"], v["taken_by"]) for v in caught.exception.violations],
                [("custom_world_quiet", "agent", "world.custom", ["unhandled_world"])],
            )
            self._assert_refused_untouched(ident, before, head)

    def test_idle_leaves_moved_under_a_new_selector_behind_the_resident_leaves_upgrade(self) -> None:
        ident = self._resident_on_the_gated_generation("m5-rehome")
        tree = Tree(ident)
        tree.add("learned_idle_quiet", when={"all": [{"event": "world.idle"}, {"fact": "unread_world_changes", "lte": 0}]},
                 do={"nothing": True}, about="learned idle absorber", parent="paced_own", authority="own")
        tree.add("custom_world_quiet", when={"event": "world.custom"}, do={"nothing": True},
                 about="agent-grown absorber inside the group", parent=GROUP, authority="own")
        nodes_dir = ident.directory / "tree" / "nodes"
        kept = {n: (nodes_dir / f"{n}.json").read_bytes() for n in ("learned_idle_quiet", "custom_world_quiet", GROUP)}
        # The seed gains a selector of its own behind `awake_own` and re-homes the two builtin
        # idle leaves there, without their static gates; the old group stays where it is.
        target = migration._CANONICAL_ALL_BY_NAME
        home = {**json.loads(json.dumps(target[GROUP])), "name": "idle_branches_sim",
                "order": float(target["awake_own"]["order"]) + 25.0}
        seed = {
            **_gated_generation(),
            "idle_branches_sim": home,
            PROBE: _idle_leaf(PROBE, gated=False, events="world.idle", parent="idle_branches_sim"),
            SETTLE: _idle_leaf(SETTLE, gated=False, events="world.idle", parent="idle_branches_sim"),
        }
        with mock.patch.dict(migration._CANONICAL_ALL_BY_NAME, seed):
            report = migration.auto_upgrade_if_eligible(ident)
            self.assertTrue(report and report.get("ok"), report)
            self.assertEqual(report["added_nodes"], ["idle_branches_sim"])
            tree = Tree(ident)
            self.assertEqual(tree.node("idle_branches_sim")["selection"], "modulated")
            self.assertEqual((tree.node(PROBE)["parent"], tree.node(SETTLE)["parent"]),
                             ("idle_branches_sim", "idle_branches_sim"))
            self.assertEqual({n: (nodes_dir / f"{n}.json").read_bytes() for n in kept}, kept)
            self.assertEqual(migration.doctor(ident)["status"], "current")
        # the required set follows the seed table as well, so what the seed adds stays in step later
        self.assertEqual(
            set(migration._NEXTGEN_REQUIRED_NODES), {n["name"] for n in migration.EXT_NEXTGEN_NODES},
        )

    # (d) -----------------------------------------------------------------------------------
    def test_backup_verifies_and_rollback_returns_the_old_bytes(self) -> None:
        ident, _old = self._old_platform_tree("m5-rollback")
        self._owner_adds_room(ident)
        before = _tree_bytes(ident)
        report = migration.upgrade(ident, dry_run=False)
        self.assertNotEqual(_tree_bytes(ident), before)
        self.assertIn(report["backup_id"], migration.doctor(ident)["verified_backups"])
        back = migration.rollback(ident, report["backup_id"])
        self.assertTrue(back.get("ok"), back)
        self.assertEqual(_tree_bytes(ident), before)


if __name__ == "__main__":
    unittest.main()
