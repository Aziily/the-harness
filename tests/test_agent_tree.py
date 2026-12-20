"""An identity's minimal initial behaviour tree (T_0), always judged, and the model woken on
objective conditions: the 21 built-in zero-cron T_0 nodes (format 3), format-1/2 migration,
nodes under a situation, scoped desktop yield, anti-lobotomy & R11 evidence-gated tree
evolution, intentions & calendar surviving sleep, frozen-library immutability, anti-livelock
auto-demotion, accounting-layer budget replenishment (day rollover or mid-day raise), and
pressure+idle consolidation."""
from datetime import datetime
import json
import os
import tempfile
import time
from unittest import TestCase, mock

import helpers  # noqa: F401  (source paths)

from test_agent_life import NoTasks, Recorder, wait_for


class Clock:
    def __init__(self, start=None):
        self.now = start or time.time()

    def __call__(self):
        return self.now


class TreeTests(TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.env = mock.patch.dict(os.environ, {"HARNESS_HOME": self.folder.name, "HARNESS_DATA": self.folder.name})
        self.env.start()
        from harness_agent.memory.state import Identity

        self.identity = Identity("default")

    def tearDown(self):
        self.env.stop()
        self.folder.cleanup()

    def test_snapshot_legacy_source(self):
        from harness_agent.runtime.life_tree import _node_source

        self.assertEqual(_node_source({"source": "learned", "origin": {"by": "owner"}}), "learned")
        self.assertEqual(_node_source({"name": "legacy"}), "custom")
        self.assertEqual(_node_source({"source": "", "origin": None}), "custom")

    def test_snapshot_sources_after_tree_reload(self):
        from harness_agent.runtime.life import Life
        from harness_agent.tree.reactions import Tree

        tree = Tree(self.identity)
        for name, origin in (
            ("agent_rule", {"by": "agent", "chat": "main"}),
            ("owner_rule", {"by": "owner"}),
            ("unknown_rule", {"chat": "shared"}),
        ):
            tree.add(name, {"event": "ops.test"}, {"nothing": True},
                     parent="dispatch", authority="owner", origin=origin)
        life = Life(self.identity, model=lambda: Recorder([]), tasks=lambda row: NoTasks())
        snapshot = life.state_snapshot()
        sources = {n["name"]: n["source"] for n in snapshot["tree_nodes"]}
        self.assertEqual(sources["root"], "builtin")
        self.assertEqual(sources["agent_rule"], "learned")
        self.assertEqual(sources["owner_rule"], "owner")
        self.assertEqual(sources["unknown_rule"], "custom")
        self.assertEqual(snapshot["tree"]["learned"], 1)

    def test_minimal_initial_tree_nodes_can_be_disabled_not_deleted(self):
        from harness_agent.tree.reactions import FORMAT, Tree

        tree = Tree(self.identity)
        self.assertEqual(FORMAT, 8)
        # Single-root 4-plane Standard BT (Parallel[collect]) — zero `learned_*` ghettos!
        top_names = [n["name"] for n in tree.level()["nodes"]]
        self.assertEqual(top_names, ["root"])
        self.assertEqual(tree.node("root")["kind"], "parallel")
        self.assertEqual(tree.node("root")["invariant"], "hard")
        for retired in ("ctx_learned", "learned_reactive", "learned_proactive", "midnight_reset", "morning_brief", "idle_recheck", "backlog_piled"):
            self.assertIsNone(tree.node(retired), retired)
        for plane_soft in ("context_assembly", "self_maintenance"):
            self.assertIsNotNone(tree.node(plane_soft), plane_soft)
            self.assertEqual(tree.node(plane_soft)["kind"], "parallel")
            self.assertEqual(tree.node(plane_soft)["invariant"], "soft")
        for core_node in ("safety", "dispatch", "owner_message", "named", "action_failed", "awake_own", "deferred_wakeup"):
            self.assertIsNotNone(tree.node(core_node), core_node)
            self.assertEqual(tree.node(core_node)["invariant"], "hard")
        for soft_node in ("base_context", "wake_context", "dreaming", "quiet_review", "unhandled_world", "active_idle"):
            self.assertIsNotNone(tree.node(soft_node), soft_node)
            self.assertEqual(tree.node(soft_node)["invariant"], "soft")
            self.assertTrue(tree.node(soft_node).get("editable"))
        # Hard nodes cannot be deleted; owner can disable/re-enable non-root nodes
        with self.assertRaises(ValueError):
            tree.remove("named")
        with self.assertRaises(ValueError):
            tree.remove("awake_own")
        with self.assertRaises(ValueError):
            tree.enable("root", False)
        tree.enable("named", False)
        event = {"kind": "qq.message", "data": {"text": "hi"}, "addressed": True}
        self.assertIsNone(tree.judge({"event": event, "facts": {}}))
        tree.enable("named", True)
        self.assertEqual(tree.judge({"event": event, "facts": {}})["node"], "named")

    def test_format2_tree_migrates_cleanly_to_format3_dropping_cron_builtins(self):
        from harness_agent.tree.reactions import FORMAT, Tree

        legacy_v2 = {
            "format": 2,
            "nodes": [
                {"name": "midnight_reset", "about": "00:00", "when": {"event": "clock.midnight"},
                 "do": {"skill": "builtin.reset_day"}, "source": "builtin", "evidence": "builtin",
                 "enabled": True, "under": None, "uses": 3, "done": 3},
                {"name": "morning_brief", "about": "06:00", "when": {"event": "clock.morning"},
                 "do": {"skill": "builtin.morning_brief"}, "source": "builtin", "evidence": "builtin",
                 "enabled": True, "under": None, "uses": 2, "done": 2},
                {"name": "dreaming", "about": "00:30", "when": {"event": "clock.dream"},
                 "do": {"skill": "builtin.dream"}, "source": "builtin", "evidence": "builtin",
                 "enabled": False, "under": "learning_evolution", "uses": 5, "done": 4, "failed": 1},
                {"name": "my_learned_rx", "about": "custom", "when": {"event": "pr.opened", "place": "repo"},
                 "do": {"nothing": True}, "source": "learned", "evidence": "effective",
                 "enabled": True, "under": "learned_reactive", "uses": 7, "done": 7, "failed": 0},
            ],
        }
        (self.identity.directory / "reactions.json").write_text(json.dumps(legacy_v2), encoding="utf-8")
        tree = Tree(self.identity)
        self.assertEqual(tree.data["format"], FORMAT)
        self.assertIsNone(tree.node("midnight_reset"))
        self.assertIsNone(tree.node("morning_brief"))
        self.assertFalse(tree.node("dreaming")["enabled"])
        self.assertEqual(tree.node("dreaming")["uses"], 5)
        self.assertTrue(tree.node("dreaming").get("editable"))
        # Explicit Blackboard conditions remain on `dreaming` (zero fixed-duration timer priors)
        dream_when = json.dumps(tree.node("dreaming")["when"])
        self.assertIn("learning.consolidate_ready", dream_when)
        self.assertIn("substantive_turns_since_dream", dream_when)
        self.assertIn("memory_delta_count", dream_when)
        self.assertIn("hot_memory_ratio", dream_when)
        self.assertNotIn("idle_seconds", dream_when)
        self.assertIsNotNone(tree.node("my_learned_rx"))
        self.assertEqual(tree.node("my_learned_rx")["parent"], "dispatch")
        self.assertEqual(tree.node("my_learned_rx")["uses"], 7)

    def test_idle_pressure_consolidation_respects_owner_active_and_zero_idle_burn(self):
        from harness_agent.memory import learning

        clock = Clock(1_700_000_000.0)
        life = self.life(Recorder([]), clock)
        # 72h with zero activity -> never consolidates (zero idle burn)
        self.assertFalse(life.learning.consolidate_ready(clock.now + 72 * 3600))
        # Accumulate substantive turns -> ready causally with zero fixed-duration timer wait when owner is not active on desktop
        for _ in range(learning.DREAM_SUBSTANTIVE_TURNS):
            life.learning.turn_ended("main", substantive=True)
        life.record_owner_active(True, source="desktop")
        self.assertFalse(life.learning.consolidate_ready(clock.now))
        ev = {"kind": "learning.consolidate_ready", "data": {"turns": learning.DREAM_SUBSTANTIVE_TURNS}}
        self.assertIsNone(life.tree.judge(life._view(ev)))
        life.record_owner_active(False, source="desktop")
        self.assertTrue(life.learning.consolidate_ready(clock.now))
        self.assertEqual(life.tree.judge(life._view(ev))["node"], "dreaming")
        # Memory delta pressure (>=5 distinct new/updated keys) triggers consolidation once, then
        # stops re-triggering until another 5 distinct keys change (editing 1 key never returns total DB count).
        for i in range(learning.DREAM_MEMORY_DELTA):
            self.identity.remember(f"fact-{i}", f"stable fact {i}", source="owner", expected=self.identity.memory()["revision"])
        life.learning.state["unconsolidated_turns"] = 0
        life.learning.state["substantive_turns_since_dream"] = 0
        life.learning.state["last_consolidated"] = clock.now
        self.assertTrue(life.learning.consolidate_ready(clock.now))
        life.learning.dream()
        wait_for(lambda: not life.learning._dreaming)
        self.assertFalse(life.learning.consolidate_ready(clock.now + 24 * 3600))
        # Adding just 1 more small memory does NOT falsely re-trigger dreaming (delta == 1 < 5).
        self.identity.remember("fact-new-1", "fresh insight", source="owner", expected=self.identity.memory()["revision"])
        self.assertEqual(life.learning.blackboard_facts(clock.now + 1.0)["memory_delta_count"], 1)
        self.assertFalse(life.learning.consolidate_ready(clock.now + 1.0))
        # Adding 4 more distinct keys (total delta == 5) triggers immediately with zero cooldown prior.
        for i in range(2, 6):
            self.identity.remember(f"fact-new-{i}", f"fresh insight {i}", source="owner", expected=self.identity.memory()["revision"])
        self.assertEqual(life.learning.blackboard_facts(clock.now + 2.0)["memory_delta_count"], 5)
        self.assertTrue(life.learning.consolidate_ready(clock.now + 2.0))
        life.close()

    def test_midday_budget_raise_wakes_asleep_agent_and_releases_deferred_without_midnight(self):
        self.identity.set_setting("daily_budget", 2.0)
        self.identity.set_setting("reserve", 0.5)
        self.identity.set_setting("proactive", "on")
        clock = Clock(time.time())
        chat = Recorder(["<done>caught up mid-day</done>"])
        life = self.life(chat, clock)
        account = self.identity.account()
        account.charge(type("M", (), {"prices": {"input": 0.8e6, "output": 0}, "model": "m"})(),
                       {"input_tokens": 2, "output_tokens": 0}, {"kind": "chat", "id": "x", "whose": "own"})
        wait_for(lambda: life.status()["asleep"])
        life.tell("qq", {"type": "folder.changed", "data": {"addressed": True, "text": "ping"}, "source": "outside"})
        chat_id = wait_for(lambda: [r for r in life.chats.listing() if r["kind"] == "place"])[0]["chat"]
        wait_for(lambda: [r for r in life.chats.read(chat_id) if r["event"] == "deferred"])
        # Owner raises budget mid-day (no clock rollover!) -> wakes immediately and processes deferred chat
        self.identity.set_setting("daily_budget", 5.0)
        wait_for(lambda: [r for r in life.chats.read(chat_id) if r["event"] == "done"])
        self.assertFalse(life.status()["asleep"])
        self.assertTrue([r for r in life.chats.read("main") if r["event"] == "awake"])
        life.close()

    def test_format1_reactions_migrate_cleanly_to_format2_t0(self):
        from harness_agent.tree.reactions import FORMAT, Tree

        legacy = {
            "format": 1,
            "nodes": [
                {"name": "named", "about": "named", "when": {"event": "*", "match": {"addressed": True}},
                 "do": {"wake": True}, "source": "builtin", "evidence": "builtin", "enabled": False,
                 "under": None, "uses": 4, "done": 3},
                {"name": "failed", "about": "failed", "when": {"outcome": ["failed", "unknown"]},
                 "do": {"wake": True}, "source": "builtin", "evidence": "builtin", "enabled": True,
                 "under": None, "uses": 2, "done": 2},
                {"name": "approval", "about": "approval", "when": {"event": "approval.waiting"},
                 "do": {"remind": "wait"}, "source": "builtin", "evidence": "builtin", "enabled": True,
                 "under": None, "uses": 1, "done": 1},
                {"name": "custom_rule", "about": "custom", "when": {"fact": "battery", "below": 15},
                 "do": {"remind": "plug"}, "source": "owner", "evidence": "owner", "enabled": True,
                 "under": None, "uses": 0, "done": 0},
            ],
        }
        (self.identity.directory / "reactions.json").write_text(json.dumps(legacy), encoding="utf-8")
        tree = Tree(self.identity)
        self.assertEqual(tree.data["format"], FORMAT)
        self.assertFalse(tree.node("named")["enabled"])
        self.assertEqual(tree.node("action_failed")["uses"], 2)
        self.assertEqual(tree.node("approval_waiting")["uses"], 1)
        self.assertIsNotNone(tree.node("custom_rule"))
        self.assertIsNotNone(tree.node("dispatch"))
        self.assertIsNotNone(tree.node("awake_own"))

    def test_match_reads_payload_kind_without_envelope_collision(self):
        from harness_agent.tree.reactions import Tree

        tree = Tree(self.identity)
        facts = {"asleep": False, "pace_ok": True, "proactive_mode": "learn_only", "learning_mode": "on"}
        ev = {"kind": "intention.due", "data": {"id": "i1", "kind": "practice", "what": "drill"}}
        taken = tree.judge({"event": ev, "facts": facts})
        self.assertIsNotNone(taken)
        self.assertEqual(taken["node"], "practice_due")
        act_ev = {"kind": "intention.due", "data": {"id": "i2", "kind": "act", "what": "explore"}}
        self.assertIsNone(tree.judge({"event": act_ev, "facts": facts}))

    def test_a_node_under_a_situation_answers_only_in_it_and_the_path_is_lit(self):
        from harness_agent.tree.reactions import Tree

        tree = Tree(self.identity)
        tree.add("desktop", {"fact": "working_in", "has": "desktop"}, None, about="working on the desktop")
        tree.add("refused input", {"outcome": ["refused"], "verb": "desktop.input"}, {"wake": True}, under="desktop")
        with self.assertRaises(ValueError):  # nodes hang under a situation, not under an event
            tree.add("x", {"fact": "asleep", "is": True}, {"nothing": True}, under="named")
        with self.assertRaises(ValueError):  # a goal is no objective condition
            tree.add("finish the report", {"goal": "report"}, {"wake": True})
        refused = {"kind": "asp.outcome", "end": "refused", "verb": "desktop.input"}
        self.assertIsNone(tree.judge({"event": refused, "facts": {"working_in": []}}))
        taken = tree.judge({"event": refused, "facts": {"working_in": ["desktop"]}})
        self.assertEqual((taken["node"], taken["path"]), ("refused input", ["root", "dispatch", "desktop", "refused input"]))
        level = tree.level(["root", "dispatch"])
        self.assertEqual(next(n for n in level["nodes"] if n["name"] == "desktop")["children"], 1)
        self.assertTrue(next(n for n in level["nodes"] if n["name"] == "desktop")["lit"])
        self.assertEqual([n["name"] for n in tree.level(["desktop"])["nodes"]], ["refused input"])

    def test_the_earlier_node_takes_over(self):
        from harness_agent.tree.reactions import Tree

        tree = Tree(self.identity)
        tree.add("low battery", {"fact": "battery", "below": 20}, {"stop": True, "remind": "plug in"}, before="named")
        held = set()
        view = {"facts": {"battery": 15}}
        self.assertEqual(tree.judge_situation(view, held)["node"], "low battery")
        self.assertIsNone(tree.judge_situation(view, held))        # once each time it comes
        self.assertIsNone(tree.judge_situation({"facts": {"battery": 50}}, held))
        self.assertEqual(tree.judge_situation(view, held)["node"], "low battery")
        event = {"kind": "qq.message", "addressed": True, "data": {}}
        self.assertEqual(tree.judge({"event": event, "facts": {"battery": 15}})["node"], "named")

    def test_tree_evolve_enforces_anti_lobotomy_non_shadowing_and_r11_evidence_gate(self):
        from harness_agent.tree.reactions import Tree

        tree = Tree(self.identity)
        places = {"repo": {"kind": "folder"}, "group": {"kind": "space"}}
        skills = {
            "draft": {"evidence": "proposed", "archived": False},
            "tested": {"evidence": "own_test", "archived": False},
            "eff": {"evidence": "effective", "archived": False},
        }
        # 'other' authority is always refused
        with self.assertRaises(ValueError):
            tree.evolve(authority="other", op="add", name="hijack",
                        when={"event": "chat.message", "place": "group"}, do={"nothing": True}, parent="dispatch")
        # 'own' cannot delete/disable/edit hard invariant nodes, precede owner_message, or use unconstrained wildcard/protected events
        for kwargs in (
            {"op": "remove", "name": "owner_message"},
            {"op": "disable", "name": "desktop_yield"},
            {"op": "edit", "name": "awake_own", "when": {"fact": "asleep", "is": True}},
            {"op": "add", "name": "before_owner", "parent": "dispatch", "before": "owner_message",
             "when": {"event": "chat.message", "place": "group"}, "do": {"nothing": True}},
            {"op": "add", "name": "inside_safety", "parent": "safety",
             "when": {"event": "chat.message", "place": "group"}, "do": {"nothing": True}},
            {"op": "add", "name": "swallow", "parent": "dispatch", "when": {"event": "*"}, "do": {"nothing": True}},
            {"op": "add", "name": "steal", "parent": "dispatch", "when": {"event": "owner.message"}, "do": {"nothing": True}},
            {"op": "add", "name": "untested_local", "parent": "dispatch",
             "when": {"event": "folder.changed", "place": "repo"}, "do": {"skill": "draft"}},
        ):
            with self.assertRaises(ValueError, msg=str(kwargs)):
                tree.evolve(authority="own", skills=skills, places=places, **kwargs)

        # Principle 3 (zero trial-count bureaucracy): any skill passing objective `own_test`
        # attaches directly to any place (folder OR external space) immediately!
        direct = tree.evolve(authority="own", op="add", name="direct_ext", parent="dispatch",
                             when={"event": "chat.message", "place": "group", "match": {"faq": True}},
                             do={"skill": "tested"}, skills=skills, places=places)
        self.assertEqual(direct["do"], {"skill": "tested"})
        tree.evolve(authority="own", op="remove", name="direct_ext", skills=skills, places=places)

        # Soft cognitive nodes (`dreaming`, `quiet_review`, `active_idle`) CAN be edited/disabled by `own`
        tree.evolve(authority="own", op="disable", name="dreaming", skills=skills, places=places)
        self.assertFalse(tree.node("dreaming")["enabled"])
        tree.evolve(authority="own", op="enable", name="dreaming", skills=skills, places=places)
        self.assertTrue(tree.node("dreaming")["enabled"])

        # Valid full CRUD cycle for own authority directly inside unified tree (no ghetto slots!)
        added = tree.evolve(authority="own", op="add", name="auto_faq", parent="dispatch",
                            when={"event": "chat.message", "place": "group", "match": {"faq": True}},
                            do={"skill": "eff"}, skills=skills, places=places)
        self.assertEqual((added["parent"], added["invariant"]), ("dispatch", "soft"))
        tree.evolve(authority="own", op="edit", name="auto_faq",
                    when={"event": "chat.message", "place": "group", "match": {"faq": True, "addressed": True}},
                    skills=skills, places=places)
        tree.evolve(authority="own", op="disable", name="auto_faq", skills=skills, places=places)
        self.assertFalse(tree.node("auto_faq")["enabled"])
        tree.evolve(authority="own", op="enable", name="auto_faq", skills=skills, places=places)
        self.assertTrue(tree.node("auto_faq")["enabled"])
        tree.evolve(authority="own", op="move", name="auto_faq", parent="awake_own", before="paced_own", skills=skills, places=places)
        self.assertEqual(tree.node("auto_faq")["parent"], "awake_own")
        tree.evolve(authority="own", op="remove", name="auto_faq", skills=skills, places=places)
        self.assertIsNone(tree.node("auto_faq"))

    def test_failing_learned_node_auto_demotes_and_audit_promotes_effective(self):
        from harness_agent.tree.reactions import Tree

        tree = Tree(self.identity)
        tree.evolve(authority="own", op="add", name="flaky", parent="dispatch",
                    when={"event": "folder.changed", "place": "repo"}, do={"nothing": True})
        tree.evolve(authority="own", op="add", name="solid", parent="dispatch",
                    when={"event": "pr.opened", "place": "repo"}, do={"nothing": True})
        self.assertFalse(tree.counted("flaky", False))
        self.assertFalse(tree.counted("flaky", False))
        self.assertTrue(tree.counted("flaky", False))  # 3 failures -> auto-demoted + Git commit!
        self.assertFalse(tree.node("flaky")["enabled"])
        self.assertEqual(tree.node("flaky")["evidence"], "proposed")
        self.assertIn("auto-demote", tree.git_log(1)[0]["message"])
        for _ in range(5):
            tree.counted("solid", True)
        audited = tree.audit()
        self.assertEqual(audited["promoted"], ["solid"])
        self.assertEqual(tree.node("solid")["evidence"], "effective")

    def _learned(self, tree, name="habit"):
        tree.evolve(authority="own", op="add", name=name, parent="dispatch",
                    when={"event": "folder.changed", "place": "repo"}, do={"nothing": True})

    def test_a_long_good_record_does_not_shield_a_node_that_now_keeps_failing(self):
        from harness_agent.tree.reactions import Tree

        tree = Tree(self.identity)
        self._learned(tree)
        for _ in range(100):
            self.assertFalse(tree.counted("habit", True))
        failures = 1
        while not tree.counted("habit", False):
            failures += 1
            self.assertLessEqual(failures, 10)
        self.assertEqual(failures, 8)  # 2 of the last 10 succeeded: under a quarter
        self.assertFalse(tree.node("habit")["enabled"])
        self.assertEqual((tree.node("habit")["done"], tree.node("habit")["failed"]), (100, 8))

    def test_a_node_that_fails_now_and_then_stays_enabled(self):
        from harness_agent.tree.reactions import Tree

        tree = Tree(self.identity)
        self._learned(tree)
        for turn in range(60):
            self.assertFalse(tree.counted("habit", turn % 3 == 0))  # a third succeed
        self.assertEqual(tree.audit()["demoted"], [])
        self.assertTrue(tree.node("habit")["enabled"])

    def test_the_recent_record_survives_a_restart(self):
        from harness_agent.tree.reactions import Tree

        tree = Tree(self.identity)
        self._learned(tree)
        tree.counted("habit", False)
        tree.counted("habit", False)
        self.assertTrue(Tree(self.identity).counted("habit", False))

    def test_a_repaired_node_starts_a_new_record(self):
        from harness_agent.tree.reactions import Tree

        def demoted(tree, name):
            self._learned(tree, name)
            for _ in range(3):
                tree.counted(name, False)
            self.assertFalse(tree.node(name)["enabled"])

        tree = Tree(self.identity)
        for name, again in (
            ("by_enable", lambda n: tree.enable(n, authority="own")),
            ("by_batch", lambda n: tree.evolve(authority="own", op="batch", ops=[{"op": "enable", "name": n}])),
            ("by_readd", lambda n: (tree.remove(n, authority="own"), self._learned(tree, n))),
        ):
            with self.subTest(name):
                demoted(tree, name)
                again(name)
                self.assertEqual(tree.audit()["demoted"], [])
                self.assertFalse(tree.counted(name, False))
                self.assertTrue(tree.node(name)["enabled"])

        self._learned(tree, "by_edit")
        tree.counted("by_edit", False)
        tree.counted("by_edit", False)
        tree.edit("by_edit", when={"event": "folder.changed", "place": "other"}, authority="own")
        self.assertFalse(tree.counted("by_edit", False))
        tree.counted("by_edit", False)
        tree.edit("by_edit", about="only the description", authority="own")
        self.assertTrue(tree.counted("by_edit", False))  # same behavior, same record

    def life(self, chat, clock=None):
        from harness_agent.runtime.life import Life

        life = Life(self.identity, model=lambda: chat, tasks=lambda row: NoTasks(), clock=clock or time.time)
        life.start()
        return life

    def test_desktop_yield_stops_only_desktop_and_keeps_parallel_folder_running(self):
        life = self.life(Recorder([]))
        proj = os.path.join(self.folder.name, "proj")
        os.makedirs(proj)
        life.connect("desktop", id="desktop", title="Desktop")
        life.connect("folder", id="proj", title="Proj", folder=proj)
        life.busy.update({"place-desktop", "place-proj"})
        stopped = []
        with mock.patch.object(life, "stop", side_effect=lambda chat, why="": stopped.append(chat)):
            life.facts["owner_active"] = True
            for taken in life.tree.judge_situations(life._view(), life.held):
                life._answer("main", taken)
        self.assertEqual(stopped, ["place-desktop"])
        life.close()

    def test_the_owner_says_a_reaction_and_it_becomes_a_node_at_once(self):
        when = {"fact": "battery", "below": 20}
        chat = Recorder([
            f"<python>\nlife.reaction(name='low battery', about='battery below 20% -> stop, remind me', when={when!r}, do={{'stop': True, 'remind': 'Plug me in'}}, under=None)\n</python>",
            "Done: I will stop and remind you.",
        ])
        life = self.life(chat)
        life.say("main", "When the battery is below 20%, stop what you are doing and remind me to plug in", wait=True)
        node = life.tree.node("low battery")
        self.assertEqual(((node.get("origin") or {}).get("by"), node["evidence"]), ("owner", "owner"))
        life.facts["battery"] = 12
        wait_for(lambda: [r for r in life.chats.read("main") if r["event"] == "reminder"])
        life.close()

    def test_an_intention_wakes_it_when_due_and_only_the_tree_runs_until_then(self):
        self.identity.set_setting("proactive", "on")
        clock = Clock()
        chat = Recorder([
            "<python>\nlife.intend(what='look at the PR again', in_minutes=60)\n</python>",
            "I will look again in an hour",
            "<done>looked</done>",
        ])
        life = self.life(chat, clock)
        life.tree.evolve(authority="owner", op="disable", name="thought_momentum")
        life.say("main", "keep an eye on the PR", wait=True)
        self.assertEqual(len(chat.seen), 2)
        time.sleep(1.5)
        self.assertEqual(len(chat.seen), 2)          # nothing to think about: not woken
        clock.now += 3601
        life.inbox.put(("tick",))   # the loop sleeps until its next due instant; a jumped test clock says so
        wait_for(lambda: [r for r in life.chats.read("main") if r["event"] == "done"])
        woken = [r for r in life.chats.read("main") if r["event"] == "woken"]
        self.assertIn("intention due: look at the PR again", woken[-1]["why"])
        life.close()

    def test_intention_survives_sleep_and_cancel_op_removes_it(self):
        from harness import spending

        self.identity.set_setting("daily_budget", 2.0)
        self.identity.set_setting("reserve", 0.5)
        self.identity.set_setting("proactive", "on")
        clock = Clock(time.time())
        chat = Recorder(["<done>followed up after reset</done>"])
        life = self.life(chat, clock)
        # Cancel op works
        added = life.intend("main", {"what": "temp", "in_minutes": 5})["intended"]
        self.assertEqual(life.intend("main", {"op": "cancel", "id": added["id"]}), {"cancelled": added["id"]})
        # Exhaust own budget -> asleep
        account = self.identity.account()
        account.charge(type("M", (), {"prices": {"input": 0.8e6, "output": 0}, "model": "m"})(),
                       {"input_tokens": 2, "output_tokens": 0}, {"kind": "chat", "id": "x", "whose": "own"})
        wait_for(lambda: life.status()["asleep"])
        # Intention comes due while asleep -> preserved, NOT lost!
        life.intend("main", {"what": "tuesday idea", "in_minutes": 1})
        clock.now += 120
        time.sleep(1.5)
        self.assertEqual(len(life.intentions), 1)
        self.assertEqual(chat.seen, [])
        # Next day 00:00 -> reset wakes and consumes the preserved intention!
        clock.now += 86400
        with mock.patch.object(spending, "today", lambda: time.strftime("%Y-%m-%d", time.localtime(clock.now))):
            life.inbox.put(("tick",))   # a jumped test clock tells the sleeping loop
            wait_for(lambda: [r for r in life.chats.read("main") if r["event"] == "done"])
        self.assertEqual(life.intentions, [])
        life.close()

    def test_owner_calendar_fires_when_asleep_and_proactive_off(self):
        self.identity.set_setting("daily_budget", 2.0)
        self.identity.set_setting("reserve", 0.5)
        self.identity.set_setting("proactive", "off")
        clock = Clock(time.time())
        chat = Recorder(['<python>\nlife.send("owner reminder delivered")\n</python>', "<done>sent</done>"])
        life = self.life(chat, clock)
        account = self.identity.account()
        account.charge(type("M", (), {"prices": {"input": 0.8e6, "output": 0}, "model": "m"})(),
                       {"input_tokens": 2, "output_tokens": 0}, {"kind": "chat", "id": "x", "whose": "own"})
        wait_for(lambda: life.status()["asleep"])
        life.calendar.add("pay rent", datetime.fromtimestamp(clock.now + 60), kind="reminder", by="owner")
        clock.now += 120
        life.inbox.put(("tick",))   # a jumped test clock tells the sleeping loop
        wait_for(lambda: [r for r in life.chats.read("main") if r["event"] == "reply"])
        life.close()

    def test_frozen_learning_mode_prevents_dream_mutations(self):
        from harness.runtime.learning.learner import candidate

        life = self.life(Recorder([]))
        life.identity.set_setting("mode", "frozen", "learning")
        learner = life.learning.learner()
        learner.admit(candidate("skill", "keep_me", "def keep_me(): return 1\n", "assert keep_me() == 1\n"), "provisional")
        index = learner.index()
        index["skills/keep_me.py"]["admitted_at"] = time.time() - 40 * 86400
        learner._save_index(index)
        os.utime(life.identity.library / "skills" / "keep_me.py", (time.time() - 40 * 86400,) * 2)
        res = life.learning.dream()
        self.assertTrue(res.get("frozen"))
        self.assertTrue((life.identity.library / "skills" / "keep_me.py").exists())
        life.close()

    def test_asleep_its_own_matters_wait_the_owner_is_answered_and_0_00_wakes_it(self):
        from harness import spending

        self.identity.set_setting("daily_budget", 2.0)
        self.identity.set_setting("reserve", 0.5)
        self.identity.set_setting("proactive", "on")
        clock = Clock(time.time())
        chat = Recorder(["still here for you", "<done>caught up</done>"])
        life = self.life(chat, clock)
        account = self.identity.account()
        # Its own part of the budget is spent: $1.60 of $2 with $0.50 kept for the owner.
        account.charge(type("M", (), {"prices": {"input": 0.8e6, "output": 0}, "model": "m"})(),
                       {"input_tokens": 2, "output_tokens": 0}, {"kind": "chat", "id": "x", "whose": "own"})
        time.sleep(1.5)
        self.assertTrue(life.status()["asleep"])
        life.tell("qq", {"type": "folder.changed", "data": {"addressed": True, "text": "please look"}, "source": "outside"})
        chat_id = wait_for(lambda: [r for r in life.chats.listing() if r["kind"] == "place"])[0]["chat"]
        wait_for(lambda: [r for r in life.chats.read(chat_id) if r["event"] == "deferred"])
        self.assertEqual(chat.seen, [])
        self.assertEqual(life.say("main", "are you there?", wait=True)["answer"], "still here for you")
        # 0:00
        clock.now += 86400
        with mock.patch.object(spending, "today", lambda: time.strftime("%Y-%m-%d", time.localtime(clock.now))):
            wait_for(lambda: [r for r in life.chats.read(chat_id) if r["event"] == "done"])
        self.assertTrue([r for r in life.chats.read("main") if r["event"] == "awake"])
        life.close()

    def test_format3_migrates_backlog_piled_to_unhandled_world_and_prevents_scope_spoofing(self):
        from harness_agent.tree.reactions import FORMAT, Tree

        legacy_v3 = {
            "format": 3,
            "nodes": [
                {"name": "backlog_piled", "about": "old", "when": {"event": "space.piled"},
                 "do": {"wake": {"whose": "own", "mode": "wake"}}, "source": "builtin",
                 "evidence": "builtin", "enabled": False, "under": "proactive_wakes", "uses": 6, "done": 5},
            ],
        }
        (self.identity.directory / "reactions.json").write_text(json.dumps(legacy_v3), encoding="utf-8")
        tree = Tree(self.identity)
        self.assertEqual(tree.data["format"], FORMAT)
        self.assertIsNone(tree.node("backlog_piled"))
        uw = tree.node("unhandled_world")
        self.assertIsNotNone(uw)
        self.assertFalse(uw["enabled"])
        self.assertEqual(uw["uses"], 6)
        tree.enable("unhandled_world", True)

        facts = {"asleep": False, "pace_ok": True, "proactive_mode": "on", "learning_mode": "on"}
        # Untrusted payload attempting to spoof scope="world" MUST NOT match unhandled_world
        spoofed = {"kind": "external.chatter", "scope": "muted", "data": {"scope": "world"}}
        self.assertIsNone(tree.judge({"event": spoofed, "facts": facts}))
        # Internal events never fall into unhandled_world
        internal = {"kind": "agent.tick_misc", "scope": "internal", "data": {"scope": "world"}}
        self.assertIsNone(tree.judge({"event": internal, "facts": facts}))
        # Genuine host-envelope scope="world" matches unhandled_world
        world_ev = {"kind": "folder.changed", "scope": "world", "place": "proj", "data": {"files": ["a.py"]}}
        self.assertEqual(tree.judge({"event": world_ev, "facts": facts})["node"], "unhandled_world")
        # Wildcard before `named` under `dispatch` cannot shadow `named`
        with self.assertRaises(ValueError):
            tree.evolve(authority="own", op="add", name="bad_scope_wild", parent="dispatch",
                        when={"event": "*", "match": {"scope": "world"}}, do={"nothing": True})
        with self.assertRaises(ValueError):
            tree.evolve(authority="own", op="add", name="bad_place_wild", parent="dispatch",
                        when={"event": "*", "place": "proj"}, do={"nothing": True})

    def test_world_fallback_cooldown_prevents_wake_storm_while_zero_llm_reflexes_fire(self):
        self.identity.set_setting("daily_budget", 0.0)
        self.identity.set_setting("proactive", "on")
        clock = Clock(1_700_000_000.0)
        chat = Recorder(["<done>noted</done>", "<done>noted again</done>"])
        life = self.life(chat, clock)
        # Seed `unhandled_world` ships with zero hardcoded 120s cooldown prior; adding a standard
        # BT Cooldown decorator throttles wake storms cleanly while 0-LLM reflexes still fire immediately.
        self.assertFalse((life.tree.node("unhandled_world").get("decorator") or {}).get("cooldown"))
        cooldown_s = 60.0
        life.tree.evolve(authority="owner", op="edit", name="unhandled_world", decorator={"cooldown": cooldown_s})
        woken = []
        life.wake = lambda c, why, **kw: woken.append((c, why, kw.get("node")))
        proj = os.path.join(self.folder.name, "proj")
        os.makedirs(proj)
        life.connect("folder", id="proj", title="Proj", folder=proj)
        # Clear connect event cooldown window check for folder.changed
        ev1 = {"seq": 1, "time": clock.now, "kind": "folder.changed", "scope": "world", "place": "proj",
               "data": {"files": ["a.py"]}, "addressed": False, "own": False}
        ev2 = {"seq": 2, "time": clock.now + 5, "kind": "folder.changed", "scope": "world", "place": "proj",
               "data": {"files": ["b.py"]}, "addressed": False, "own": False}
        life._route("place-proj", ev1)
        life._route("place-proj", ev2)  # within explicit BT cooldown decorator -> coalesced!
        world_wakes = [w for w in woken if w[2] == "unhandled_world" and "file(s) changed" in w[1]]
        self.assertEqual(len(world_wakes), 1)
        # After cooldown elapses, next event wakes again
        clock.now += cooldown_s + 1
        ev3 = {"seq": 3, "time": clock.now, "kind": "folder.changed", "scope": "world", "place": "proj",
               "data": {"files": ["c.py"]}, "addressed": False, "own": False}
        life._route("place-proj", ev3)
        world_wakes = [w for w in woken if w[2] == "unhandled_world" and "file(s) changed" in w[1]]
        self.assertEqual(len(world_wakes), 2)
        # A 0-LLM reflex fires immediately even during cooldown!
        life.tree.evolve(authority="own", op="add", name="ignore_proj_changes", parent="awake_own", before="paced_own",
                         when={"event": "folder.changed", "place": "proj"}, do={"nothing": True})
        ev4 = {"seq": 4, "time": clock.now + 2, "kind": "folder.changed", "scope": "world", "place": "proj",
               "data": {"files": ["d.py"]}, "addressed": False, "own": False}
        life._route("place-proj", ev4)
        self.assertEqual(life.tree.node("ignore_proj_changes")["uses"], 1)
        life.close()

    def test_owner_active_decays_after_idle_and_orient_on_start_fires_once(self):
        from harness.sdk import authority as safety
        from harness_agent.runtime.life import Life

        clock = Clock(1_700_000_000.0)
        chat = Recorder(["<done>oriented silently</done>"])
        life = Life(self.identity, model=lambda: chat, tasks=lambda row: NoTasks(), clock=clock, orient_on_start=True)
        life.start()
        wait_for(lambda: [r for r in life.chats.read("main") if r["event"] == "done"])
        self.assertTrue(life._oriented)
        # Physical desktop input signal decays cleanly at safety.OWNER_SECONDS (2.0s), zero 300s lock.
        life.record_owner_active(True, source="desktop")
        self.assertTrue(life._view()["facts"]["desktop_input_active"])
        self.assertTrue(life._view()["facts"]["owner_active"])
        clock.now += safety.OWNER_SECONDS + 0.5
        self.assertFalse(life._view()["facts"]["desktop_input_active"])
        self.assertFalse(life._view()["facts"]["owner_active"])
        life.close()

    def test_soul_prior_precedes_notes_wake_only_on_wake_and_asymmetric_place_policy(self):
        # Write distinctive SOUL.md
        (self.identity.directory / "SOUL.md").write_text("# Soul\nQuiet stoic observer.\n", encoding="utf-8")
        life = self.life(Recorder(["ok"]))
        session = life._session("main")
        # Owner turn: SOUL.md appears BEFORE operational notes, and wake-only context is NOT injected
        session._job_kind = "owner"
        sys_owner = session._dynamic_system()
        self.assertIn("Quiet stoic observer.", sys_owner)
        self.assertLess(sys_owner.index("Quiet stoic observer."), sys_owner.index("Connected places"))
        self.assertNotIn("You were woken autonomously", sys_owner)
        self.assertNotIn("Your tree of reactions:", sys_owner)
        self.assertNotIn("This is your first conversation with your owner", sys_owner)
        # Wake turn: wake-only temporal/budget context IS injected after SOUL.md (zero robotic wake banner)
        session._job_kind = "wake"
        sys_wake = session._dynamic_system()
        self.assertIn("Current local time:", sys_wake)
        self.assertLess(sys_wake.index("Quiet stoic observer."), sys_wake.index("Current local time:"))
        self.assertNotIn("My behavior tree woke me", sys_wake)

        # persona(mode="replace") replaces SOUL.md cleanly
        life.levels["main"] = "owner"
        res_p = life.persona("main", {"soul": "Curious engineering partner.", "mode": "replace"})
        self.assertEqual(res_p["persona"]["soul"], "replace")
        soul_text = (self.identity.directory / "SOUL.md").read_text(encoding="utf-8")
        self.assertIn("Curious engineering partner.", soul_text)
        self.assertNotIn("Quiet stoic observer.", soul_text)

        # Asymmetric place_policy: connected folder defaults to "do"
        proj = os.path.join(self.folder.name, "proj_pol")
        os.makedirs(proj)
        life.connect("folder", id="proj_pol", title="ProjPol", folder=proj)
        from harness_agent.places import places as places_module
        self.assertEqual(places_module.proactive(self.identity, life.places["proj_pol"].row), "do")

        # Downgrade do -> off applies immediately WITHOUT approval
        asked = []
        with mock.patch.object(life.approvals, "ask", side_effect=lambda *a, **k: (asked.append(a), ("approved", "ok"))[1]):
            down = life.place_policy("main", {"place": "proj_pol", "proactive": "off"})
            self.assertTrue(down["ok"])
            self.assertEqual(down["proactive"], "off")
            self.assertEqual(asked, [])
            # Upgrade off -> do MUST call approvals.ask (rejected -> stays off)
            with mock.patch.object(life.approvals, "ask", return_value=("rejected", "no")) as rej:
                up_rej = life.place_policy("main", {"place": "proj_pol", "proactive": "do"})
                self.assertFalse(up_rej["approved"])
                self.assertEqual(up_rej["proactive"], "off")
                self.assertEqual(rej.call_count, 1)
            # Approved upgrade off -> do succeeds
            up_ok = life.place_policy("main", {"place": "proj_pol", "proactive": "do"})
            self.assertTrue(up_ok["ok"])
            self.assertEqual(up_ok["proactive"], "do")
            self.assertEqual(len(asked), 1)
        life.close()

    def test_git_ref_parity_batch_rollback_and_subprocess_budget(self):
        from harness_agent.tree import tree_git
        from harness_agent.tree.reactions import Tree
        from harness_agent.memory.state import Identity

        if not tree_git.git_available():
            self.skipTest("git binary not installed")

        # Warm the cross-process seed cache once
        Tree(Identity("seed-warm"))

        orig_run = tree_git._run_git
        calls: list[tuple[str, ...]] = []

        def spy_run(repo_dir, *args, **kwargs):
            calls.append(tuple(args))
            return orig_run(repo_dir, *args, **kwargs)

        with mock.patch.object(tree_git, "_run_git", side_effect=spy_run):
            # 1. Warm Tree(Identity) init on default branch spawns ZERO git subprocesses!
            calls.clear()
            tree = Tree(Identity("perf-check"))
            self.assertEqual(calls, [], f"expected 0 git spawns on warm init, got {calls}")

            # 2. Pure-stdlib ref queries match real git CLI output (packed refs, loose refs, detached HEAD)
            self.assertEqual(tree.git.current_branch(), orig_run(tree.repo_dir, "symbolic-ref", "--short", "HEAD").stdout.strip())
            self.assertEqual(tree.git.head_sha(), orig_run(tree.repo_dir, "rev-parse", "HEAD").stdout.strip())
            cli_branches = sorted(
                ln.strip() for ln in orig_run(tree.repo_dir, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.splitlines() if ln.strip()
            )
            self.assertEqual(tree.git.branches(), cli_branches)
            self.assertEqual(calls, [], "ref queries must not spawn git subprocesses")

            # 3. Single mutation spawns at most 2 git subprocesses (`add` + `commit`)
            calls.clear()
            tree.add("one_rule", {"event": "ops.a", "place": "p"}, {"nothing": True}, parent="dispatch")
            self.assertLessEqual(len(calls), 2, f"expected <=2 git spawns on add(), got {calls}")

            # 4. 20x full() spawns at most 2 git subprocesses total (`status` + `log`, memoized thereafter)
            calls.clear()
            for _ in range(20):
                snap = tree.full()
                self.assertTrue(snap["git"]["clean"])
            self.assertLessEqual(len(calls), 2, f"expected <=2 git spawns across 20x full(), got {calls}")

            # 5. External file modification invalidates status fingerprint cache immediately
            target_file = tree.repo_dir / "nodes" / "one_rule.json"
            original_bytes = target_file.read_bytes()
            target_file.write_bytes(original_bytes + b"\n")
            self.assertFalse(tree.git_status()["clean"])
            target_file.write_bytes(original_bytes)
            self.assertTrue(tree.git_status()["clean"])

            # 6. `tree.batch()` commits 8 nodes in ONE atomic commit (<= 2 git spawns)
            calls.clear()
            with tree.batch("add 8 rules"):
                for i in range(8):
                    tree.add(f"batch_n_{i}", {"event": f"b.{i}", "place": "p"}, {"nothing": True}, parent="dispatch")
            self.assertLessEqual(len(calls), 2, f"expected <=2 git spawns for 8-node batch, got {calls}")
            self.assertEqual(tree.git_log(1)[0]["message"], "add 8 rules")
            self.assertTrue(tree.git_status()["clean"])

            # 7. Exception inside `tree.batch()` rolls back earlier staged files cleanly
            head_before = tree.git.head_sha()
            with self.assertRaises(ValueError):
                with tree.batch("failing batch"):
                    tree.add("temp_rolled_back", {"event": "rb.1", "place": "p"}, {"nothing": True}, parent="dispatch")
                    tree.remove("owner_message")  # violates hard invariant -> raises
            self.assertEqual(tree.git.head_sha(), head_before)
            self.assertIsNone(tree.node("temp_rolled_back"))
            self.assertFalse((tree.repo_dir / "nodes" / "temp_rolled_back.json").exists())
            self.assertTrue(tree.git_status()["clean"])

        # 8. Detached HEAD parity check
        det_sha = tree.git.head_sha()
        orig_run(tree.repo_dir, "checkout", "-q", "--detach", det_sha)
        self.assertEqual(tree.git.head_sha(), det_sha)
        self.assertEqual(tree.git.current_branch(), det_sha[:10])

    def test_legacy_format8_control_nodes_auto_migrate_idempotently(self):
        """Regression test: pre-existing Format-8 agent trees whose `active_idle`,
        `thought_momentum`, `quiet_review`, `dreaming`, and `unhandled_world` lack
        `settle_on_quiet` / event-driven guards auto-upgrade on load while preserving
        `enabled` flags and custom nodes, and remain idempotent on subsequent loads."""
        from harness_agent.tree.reactions import Tree
        from harness_agent.memory.state import Identity
        from harness_agent.tree.tree_git import write_node_file

        ident = Identity("legacy-f8-agent")
        tree = Tree(ident)
        # Add a custom node and disable `dreaming` to verify owner/agent customizations survive.
        tree.add("my_custom_rule", {"event": "ops.custom", "place": "p"}, {"nothing": True}, parent="dispatch")

        # Overwrite the 5 builtin nodes on disk with exact pre-PR-#363 legacy Format-8 shapes.
        legacy_nodes = {
            "active_idle": {
                "name": "active_idle", "parent": "paced_own", "order": 400.0, "kind": "leaf",
                "invariant": "soft", "enabled": True,
                "about": "open quiet time within my waking pace -> endogenous wandering thought",
                "when": {"all": [
                    {"fact": "busy", "is": False},
                    {"fact": "has_pending_work", "is": False},
                    {"fact": "calendar_active_block", "is": False},
                    {"fact": "free_slot_minutes", "above": 0},
                    {"fact": "idle_seconds", "gte": 10},
                    {"fact": "idle_backoff_ok", "is": True},
                ]},
                "do": {"wake": {"mode": "wake", "whose": "own"}},
            },
            "thought_momentum": {
                "name": "thought_momentum", "parent": "paced_own", "order": 350.0, "kind": "leaf",
                "invariant": "soft", "enabled": True,
                "about": "a substantive turn or action settled -> continue my own train of thought",
                "when": {"all": [
                    {"event": "turn.settled"},
                    {"fact": "busy", "is": False},
                    {"fact": "has_pending_work", "is": False},
                ]},
                "do": {"wake": {"mode": "wake", "whose": "own"}},
            },
            "quiet_review": {
                "name": "quiet_review", "parent": "learning_evolution", "order": 200.0, "kind": "leaf",
                "invariant": "soft", "enabled": True,
                "about": "chat quiet after a turn (within pace) -> silent reflection review",
                "when": {"all": [
                    {"fact": "pace_ok", "is": True},
                    {"any": [
                        {"event": "chat.quiet"},
                        {"all": [
                            {"fact": "pending_review", "is": True},
                            {"fact": "chat_busy", "is": False},
                            {"fact": "chat_quiet_seconds", "gte": 120},
                        ]},
                    ]},
                ]},
                "do": {"skill": "builtin.review"},
            },
            "dreaming": {
                "name": "dreaming", "parent": "learning_evolution", "order": 100.0, "kind": "leaf",
                "invariant": "soft", "enabled": False,
                "about": "idle with unconsolidated experience -> merge memory, audit tree & skills, write DREAMS.md",
                "when": {"any": [
                    {"all": [{"fact": "owner_active", "is": False}, {"event": "learning.consolidate_ready"}]},
                    {"all": [
                        {"fact": "owner_active", "is": False},
                        {"fact": "busy", "is": False},
                        {"fact": "dreaming", "is": False},
                        {"fact": "idle_seconds", "gte": 300},
                        {"fact": "since_consolidated", "gte": 900},
                        {"fact": "unconsolidated_turns", "gte": 3},
                    ]},
                ]},
                "do": {"skill": "builtin.dream"},
            },
            "unhandled_world": {
                "name": "unhandled_world", "parent": "paced_own", "order": 300.0, "kind": "leaf",
                "invariant": "soft", "enabled": True,
                "about": "unhandled world observation -> review and adapt my reflexes",
                "decorator": {"cooldown": 120.0},
                "when": {"event": "*", "match": {"scope": "world"}},
                "do": {"wake": {"mode": "wake", "whose": "own"}},
            },
        }
        for payload in legacy_nodes.values():
            write_node_file(tree.repo_dir, payload)
        tree.git.commit_all("simulate pre-PR-363 legacy format-8 nodes", author="test")

        # Reloading Tree() auto-migrates all 5 legacy control nodes cleanly in one commit.
        migrated = Tree(ident)
        ai = migrated.node("active_idle")
        self.assertTrue(ai["do"]["wake"].get("settle_on_quiet"), ai)
        self.assertNotIn("idle_backoff_ok", json.dumps(ai["when"]))
        self.assertNotIn("idle_seconds", json.dumps(ai["when"]))
        self.assertIn("idle_settled", json.dumps(ai["when"]))

        tm = migrated.node("thought_momentum")
        self.assertIs(tm["do"]["wake"].get("settle_on_quiet"), True)
        self.assertIs(tm["do"]["wake"].get("emit_settled"), False)

        qr = migrated.node("quiet_review")
        self.assertNotIn("chat_quiet_seconds", json.dumps(qr["when"]))
        self.assertIn("has_pending_work", json.dumps(qr["when"]))

        dr = migrated.node("dreaming")
        self.assertFalse(dr["enabled"])  # owner disabled flag preserved!
        self.assertNotIn("since_consolidated", json.dumps(dr["when"]))

        uw = migrated.node("unhandled_world")
        self.assertIsNone(uw.get("decorator"))
        self.assertIs(uw["do"]["wake"].get("reflex_miss"), True)
        self.assertIsNotNone(migrated.node("my_custom_rule"))

        # Subsequent reload is 100% idempotent (0 new commits).
        head_after = migrated.git.head_sha()
        reloaded = Tree(ident)
        self.assertEqual(reloaded.git.head_sha(), head_after)

    def test_zero_event_autonomous_wake_always_settles_even_without_flag(self):
        """Defensive rising-edge invariant: any situation-driven autonomous (`whose='own'`)
        wake with zero triggering events that finishes with zero substantive work MUST
        latch `_idle_settled = True` and never spin in an infinite loop — even if the node's
        `do.wake` omitted `settle_on_quiet`."""
        from harness_agent.runtime.life import Job, Life
        from harness_agent.memory.state import Identity
        from test_agent_life import NoTasks, Recorder

        chat = Recorder(["<python>\nlife.end_turn_silent(reason='nothing new')\n</python>"])
        life = Life(Identity("idle-guard"), model=lambda: chat, tasks=lambda row: NoTasks(), orient_on_start=False)
        try:
            life._idle_settled = False
            job = Job("wake", "main", why=["open free time"], whose="own", node="active_idle")
            res = life._run("main", job)
            self.assertTrue(res.get("idle_quiet"), res)
            self.assertTrue(life._idle_settled)
        finally:
            life.close()


