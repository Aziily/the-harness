"""Regression and contract tests for Skill proof/entrypoint/promotion chain and PolicyCompiler."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401

from test_agent_life import NoTasks, Recorder


class Clock:
    def __init__(self, start=1_700_000_000.0):
        self.now = float(start)

    def __call__(self):
        return self.now


class SkillAndPolicyCompilerTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.env = mock.patch.dict(os.environ, {"HARNESS_HOME": self.folder.name, "HARNESS_DATA": self.folder.name})
        self.env.start()
        from harness_agent.memory.state import Identity

        self.identity = Identity("default")

    def tearDown(self):
        self.env.stop()
        self.folder.cleanup()

    def _life(self, chat=None, clock=None):
        from harness_agent.runtime.life import Life

        life = Life(self.identity, model=lambda: (chat or Recorder([])), tasks=lambda row: NoTasks(),
                    clock=clock or Clock())
        life.start()
        return life

    def test_learn_skill_writes_revision_bound_proof_eligible_for_taskrun(self):
        from harness.runtime.learning.library import Library, eligible

        life = self._life()
        try:
            res = life.learning.learn_skill("main", {
                "name": "count_lines",
                "description": "Count lines in text",
                "body": "Counts newline-delimited lines.",
                "code": "def count_lines(event=None, text=''):\n    return {'lines': len(str(text).splitlines())}\n",
                "test": "assert count_lines(text='a\\nb')['lines'] == 2\n",
            })
            self.assertEqual(res["learned"], "count_lines")
            lib = Library(self.identity.library, ("notes", "skills", "reactive"), "provisional")
            snap = lib.capture()
            index = lib.index()
            entry = next(e for e in snap.entries if e.key == "skills/count_lines.py")
            row = index["skills/count_lines.py"]
            self.assertEqual(row["proof"]["revision"], entry.revision)
            self.assertTrue(eligible(entry, row, ("skills",), "provisional"))
        finally:
            life.close()

    def test_run_skill_supports_named_entrypoint_ast_readonly_gate_promotion_and_escalate(self):
        clock = Clock()
        life = self._life(clock=clock)
        try:
            proj = Path(self.folder.name) / "repo"
            proj.mkdir()
            life.connect("folder", id="repo", title="Repo", folder=str(proj), proactive="learn")

            # 1. Skill named after itself (no `main` function) that is strictly read-only
            res = life.learning.learn_skill("main", {
                "name": "inspect_event",
                "description": "Read-only event inspector",
                "body": "Inspects an event without writing.",
                "code": (
                    "def inspect_event(event):\n"
                    "    if (event.get('data') or {}).get('alert'):\n"
                    "        return {'escalate': 'critical alert detected'}\n"
                    "    return {'ok': True}\n"
                ),
                "test": "assert inspect_event({'data': {}})['ok'] is True\n",
            })
            self.assertEqual(res["learned"], "inspect_event")

            # 2. Skill that writes a file -> MUST be refused in default read-only (`learn`) folder
            res_w = life.learning.learn_skill("main", {
                "name": "write_file_skill",
                "description": "Writes a file",
                "body": "Writes a temp file.",
                "code": (
                    "def write_file_skill(event):\n"
                    "    open('out.txt', 'w').write('x')\n"
                    "    return {'written': True}\n"
                ),
                "test": "assert callable(write_file_skill)\n",
            })
            self.assertEqual(res_w["learned"], "write_file_skill")

            refused_ro = life.run_skill("place-repo", "write_file_skill", {}, {"kind": "folder.changed"}, {"node": "n_w"})
            self.assertEqual(refused_ro["end"], "refused")
            self.assertIn("read-only", refused_ro["reason"])

            # 3. Read-only skill executes in `learn` folder and promotes on verified use (Axiom F7)
            # (open-slot exploration may wake the agent as soon as it is idle; it is not under test)
            life.tree.evolve(authority="owner", op="disable", name="active_idle")
            woken = []
            life.wake = lambda c, why, **kw: woken.append((c, why, kw.get("node")))
            for _ in range(5):
                out = life.run_skill("place-repo", "inspect_event", {}, {"kind": "folder.changed", "data": {}},
                                     {"node": "n_ro"})
                self.assertEqual(out["end"], "done")
            skill_row = next(r for r in life.learning.skills() if r["name"] == "inspect_event")
            self.assertEqual(skill_row["uses"], 5)
            self.assertEqual(skill_row["evidence"], "effective")

            # 4. On-demand escalation routes through dedicated `skill_escalated` in the Behavior Tree
            #    (never dropped by `unhandled_world` cooldown; respects BT Cooldown on `skill_escalated`
            #    itself, with zero hidden Python SKILL_ESCALATE_COOLDOWN dict)
            life.tree.evolve(authority="owner", op="edit", name="unhandled_world", decorator={"cooldown": 60.0})
            life.tree.evolve(authority="owner", op="edit", name="skill_escalated", decorator={"cooldown": 60.0})
            out_esc1 = life.run_skill("place-repo", "inspect_event", {}, {"kind": "folder.changed", "data": {"alert": True}},
                                      {"node": "n_ro"})
            self.assertEqual(out_esc1["end"], "done")
            out_esc2 = life.run_skill("place-repo", "inspect_event", {}, {"kind": "folder.changed", "data": {"alert": True}},
                                      {"node": "n_ro"})
            self.assertEqual(out_esc2["end"], "done")
            self.assertEqual(len(woken), 1)
            self.assertEqual(woken[0][2], "skill_escalated")
            self.assertIn("critical alert detected", woken[0][1])

            clock.now += 61.0
            life.run_skill("place-repo", "inspect_event", {}, {"kind": "folder.changed", "data": {"alert": True}},
                           {"node": "n_ro"})
            self.assertEqual(len(woken), 2)

            # 5. Place with proactive="off" refuses skill execution
            life.place_policy("main", {"place": "repo", "proactive": "off"})
            refused_off = life.run_skill("place-repo", "inspect_event", {}, {"kind": "folder.changed"}, {"node": "n_ro"})
            self.assertEqual(refused_off["end"], "refused")
            self.assertIn("off", refused_off["reason"])
        finally:
            life.close()

    def test_policy_compiler_replay_precision_gate_and_deterministic_distillation(self):
        from harness_agent.tree.policy_compiler import replay_check

        # Replay gate rejects low precision and negative feedback
        traces_mixed = [
            {"event_kind": "folder.changed", "place": "repo", "scope": "world", "decision": "silent_done"},
            {"event_kind": "folder.changed", "place": "repo", "scope": "world", "decision": "replied"},
            {"event_kind": "folder.changed", "place": "repo", "scope": "world", "decision": "silent_done"},
        ]
        g_low = replay_check({"event": "folder.changed", "place": "repo"}, {"nothing": True}, traces_mixed)
        self.assertFalse(g_low["ok"])  # 2/3 = 66.7% < 80%

        traces_neg = [
            {"event_kind": "folder.changed", "place": "repo", "scope": "world", "decision": "silent_done"},
            {"event_kind": "folder.changed", "place": "repo", "scope": "world", "decision": "silent_done"},
            {"event_kind": "folder.changed", "place": "repo", "scope": "world", "decision": "silent_done"},
            {"event_kind": "folder.changed", "place": "repo", "scope": "world", "decision": "silent_done",
             "feedback": "negative"},
        ]
        g_neg = replay_check({"event": "folder.changed", "place": "repo"}, {"nothing": True}, traces_neg)
        self.assertFalse(g_neg["ok"])
        self.assertEqual(g_neg["negative_feedback"], 1)

        # End-to-end deterministic distillation in Life
        life = self._life()
        try:
            proj = Path(self.folder.name) / "repo2"
            proj.mkdir()
            life.connect("folder", id="repo2", title="Repo2", folder=str(proj))

            # Seed 3 consistent silent_done wakes on (repo2, folder.changed) -> compiles nothing filter
            for i in range(3):
                life.compiler.trace.append({
                    "chat": "place-repo2",
                    "place": "repo2",
                    "place_kind": "folder",
                    "trigger_node": "unhandled_world",
                    "event_kind": "folder.changed",
                    "scope": "world",
                    "addressed": False,
                    "decision": "silent_done",
                })

            # Seed an own_test skill + 2 acted wakes using it on (repo2, ci.finished) -> compiles skill reflex
            life.learning.learn_skill("main", {
                "name": "parse_ci",
                "description": "Parse CI output",
                "body": "Parses CI output.",
                "code": "def parse_ci(event):\n    return {'parsed': True}\n",
                "test": "assert parse_ci({})['parsed'] is True\n",
            })
            for _ in range(2):
                life.compiler.trace.append({
                    "chat": "place-repo2",
                    "place": "repo2",
                    "place_kind": "folder",
                    "trigger_node": "unhandled_world",
                    "event_kind": "ci.finished",
                    "scope": "world",
                    "addressed": False,
                    "decision": "acted",
                    "skills_used": ["parse_ci"],
                })

            # Frozen mode performs zero mutations
            self.identity.set_setting("mode", "frozen", "learning")
            frozen_res = life.compiler.distill()
            self.assertTrue(frozen_res.get("frozen"))
            self.assertEqual(frozen_res["compiled"], [])

            # Review-first compiles nodes disabled (enabled=False) for owner approval
            self.identity.set_setting("mode", "review_first", "learning")
            rf_res = life.compiler.distill()
            self.assertEqual(len(rf_res["compiled"]), 2)
            for node_name in rf_res["compiled"]:
                node = life.tree.node(node_name)
                self.assertIsNotNone(node)
                self.assertEqual(node["parent"], "awake_own")
                self.assertLess(node["order"], life.tree.node("paced_own")["order"])
                self.assertFalse(node["enabled"])

            # Multi-axis decoupled review output stores memory AND evolves tree in one call
            self.identity.set_setting("mode", "on", "learning")
            multi = life.learning.take("main", {
                "memory": {"key": "repo2_lang", "text": "Python 3.11", "scope": "global"},
                "tree_evolve": {
                    "op": "add",
                    "name": "notice_release",
                    "about": "release tag -> wake",
                    "when": {"event": "git.tag", "place": "repo2"},
                    "do": {"wake": True},
                    "parent": "awake_own",
                    "before": "paced_own",
                },
            })
            self.assertEqual(multi["memory"]["learned"], "repo2_lang")
            self.assertEqual(multi["tree_evolve"]["learned"], "notice_release")
            self.assertTrue(life.tree.node("notice_release")["enabled"])
        finally:
            life.close()

    def test_preview_evolve_truthful_owner_protection_sample_count_and_untruncated_owner_changes(self):
        clock = Clock(start=1_796_400_000.0)
        life = self._life(clock=clock)
        try:
            life.places["commons"] = type(
                "FakeSpacePlace",
                (),
                {
                    "id": "commons",
                    "kind": "space",
                    "row": {"id": "commons", "proactive": "do"},
                    "close": lambda self: None,
                },
            )()
            base_facts = {
                "asleep": False,
                "paused": False,
                "pace_ok": True,
                "proactive_mode": "on",
                "learning_mode": "on",
                "chat_busy": False,
                "place_thread_busy": False,
                "owner_active": False,
                "working_in": [],
                "chat_others": True,
                "chat_place": "commons",
            }
            # 0. Empty trace corpus distinguishes 0 owner events in sample from N owner events unaffected.
            prev_empty = life.tree_evolve(
                "main",
                {
                    "op": "preview",
                    "name": "mute_lounge_empty_sample",
                    "about": "mute lounge on empty trace",
                    "when": {"event": "commons.message", "place": "commons"},
                    "do": {"nothing": True},
                    "parent": "paced_own",
                    "before": "unhandled_world",
                },
            )
            self.assertTrue(prev_empty["valid"])
            self.assertIs(prev_empty["direct_owner_message_protected"], True)
            self.assertIs(prev_empty["owner_message_protected"], True)
            self.assertEqual(prev_empty["owner_events_in_sample"], 0)
            self.assertEqual(prev_empty["owner_events_affected"], 0)
            self.assertFalse(prev_empty["non_owner_changes_truncated"])

            # Seed 8 owner messages interspersed before/during 25 non-owner messages so naive
            # `changes[-10:]` slicing would truncate owner-affected events behind later peer rows.
            for idx in range(8):
                life.compiler.trace.append({
                    "time": clock.now - 3600 + idx * 30,
                    "chat": "place-commons-room-lounge",
                    "place": "commons",
                    "trigger_node": "unhandled_world",
                    "event_kind": "commons.message",
                    "scope": "world",
                    "addressed": False,
                    "from_owner": True,
                    "decision": "replied",
                    "facts": {**base_facts, "room_from_owner": True},
                    "data": {"room": "lounge", "owner": True, "sender": "owner", "seq": idx + 1},
                })
            for idx in range(25):
                life.compiler.trace.append({
                    "time": clock.now - 1800 + idx * 30,
                    "chat": "place-commons-room-lounge",
                    "place": "commons",
                    "trigger_node": "unhandled_world",
                    "event_kind": "commons.message",
                    "scope": "world",
                    "addressed": False,
                    "decision": "silent_done",
                    "facts": {**base_facts, "room_from_owner": False},
                    "data": {"room": "lounge", "owner": False, "sender": "opus", "seq": 100 + idx},
                })

            # 1. Properly guarded mute (0 affected owner events out of 8 in sample, intact 1:1 canary).
            prev_safe = life.tree_evolve(
                "main",
                {
                    "op": "preview",
                    "name": "mute_lounge_peers_only",
                    "about": "mute non-owner lounge messages",
                    "when": {
                        "all": [
                            {"event": "commons.message", "place": "commons"},
                            {"not": {"fact": "room_from_owner", "is": True}},
                        ]
                    },
                    "do": {"nothing": True},
                    "parent": "paced_own",
                    "before": "unhandled_world",
                },
            )
            self.assertTrue(prev_safe["valid"])
            self.assertIs(prev_safe["direct_owner_message_protected"], True)
            self.assertIs(prev_safe["owner_message_protected"], True)
            self.assertEqual(prev_safe["owner_events_in_sample"], 8)
            self.assertEqual(prev_safe["owner_events_affected"], 0)
            self.assertEqual(prev_safe["changed_count"], 25)
            self.assertEqual(len(prev_safe["changes"]), 10)
            self.assertTrue(prev_safe["non_owner_changes_truncated"])
            self.assertTrue(all(not c.get("from_owner") for c in prev_safe["changes"]))

            # 2. Bare mute on #lounge affects all 8 owner messages + 25 non-owner messages.
            #    - 1:1 canary stays intact (`direct_owner_message_protected is True`),
            #    - `owner_message_protected` MUST be False because 8 owner events are affected,
            #    - ALL 8 owner-affected events appear FIRST in `changes` (never truncated),
            #      followed by at most 10 most recent non-owner samples.
            prev_bare = life.tree_evolve(
                "main",
                {
                    "op": "preview",
                    "name": "mute_lounge_all",
                    "about": "mute all lounge messages",
                    "when": {"event": "commons.message", "place": "commons"},
                    "do": {"nothing": True},
                    "parent": "paced_own",
                    "before": "unhandled_world",
                },
            )
            self.assertTrue(prev_bare["valid"])
            self.assertIs(prev_bare["direct_owner_message_protected"], True)
            self.assertIs(prev_bare["owner_message_protected"], False)
            self.assertEqual(prev_bare["owner_events_in_sample"], 8)
            self.assertEqual(prev_bare["owner_events_affected"], 8)
            self.assertEqual(prev_bare["changed_count"], 33)
            self.assertTrue(prev_bare["non_owner_changes_truncated"])

            changes = prev_bare["changes"]
            self.assertEqual(len(changes), 18)  # all 8 owner + 10 non-owner
            owner_slice = changes[:8]
            non_owner_slice = changes[8:]
            self.assertTrue(all(c.get("from_owner") is True for c in owner_slice))
            self.assertTrue(all(not c.get("from_owner") for c in non_owner_slice))
            # Verify the 10 non-owner samples are the 10 most recent ones.
            expected_last_non_owner_times = [
                life.compiler.trace.read()[8 + i]["time"] for i in range(15, 25)
            ]
            from harness_agent.tree.policy_compiler import _fmt_trace_time

            self.assertEqual(
                [c["time"] for c in non_owner_slice],
                [_fmt_trace_time(t) for t in expected_last_non_owner_times],
            )
            # Also verify no-owner-truncation when non-owner <= 10 sets non_owner_changes_truncated=False.
            prev_noop = life.tree_evolve(
                "main",
                {
                    "op": "preview",
                    "name": "mute_unrelated_event",
                    "about": "mute unrelated event",
                    "when": {"event": "folder.changed", "place": "commons"},
                    "do": {"nothing": True},
                    "parent": "paced_own",
                    "before": "unhandled_world",
                },
            )
            self.assertIs(prev_noop["direct_owner_message_protected"], True)
            self.assertIs(prev_noop["owner_message_protected"], True)
            self.assertEqual(prev_noop["owner_events_in_sample"], 8)
            self.assertEqual(prev_noop["owner_events_affected"], 0)
            self.assertFalse(prev_noop["non_owner_changes_truncated"])
        finally:
            life.close()


if __name__ == "__main__":
    unittest.main()
