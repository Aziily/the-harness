"""Regression & contract tests for solidify_reflex / absorption guards (Fable live observation):
1. Tree-level dispatch reachability gate prevents dead leaves shadowed by earlier siblings
   (both `named` and arbitrary earlier custom siblings, zero hardcoded node names).
2. Gate 4 negative sentinels block over-broad suppression of directly-addressed (`addressed=True`)
   non-owner peer task-dispatch messages (including mentions-subset rules), while allowing
   unaddressed routine noise and legitimate reachable branches.
3. Readable `about` synthesis replaces blank/generic `"Maintained solidify_reflex"` fallbacks.
"""

from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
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

from harness.runtime.decision.model import USAGE, ChatReply
from harness_agent.memory.state import Identity
from harness_agent.places.chats import MAIN
from harness_agent.runtime.life import Life
from harness_agent.tree.evolution import (
    build_blank_maintenance_prompt,
    build_blank_settlement_prompt,
    build_negative_sentinel_views,
    check_absorb_plan,
    normalize_event_view,
    replay_predicate_check,
)
from harness_agent.tree.settlement import PendingWake, SettlementOutcome


class _FakeClock:
    def __init__(self, start: float = 1_797_770_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class _StubModel:
    def __init__(self, reply: str = '{"action":"none","reason":"stub"}') -> None:
        self.reply = reply
        self.model = "stub-guards"
        self.provider = "stub"

    def ask(self, messages, **kwargs):
        return self.reply

    def chat(self, messages, **kwargs):
        return self.reply

    def complete(self, *args, **kwargs):
        return ChatReply(text=self.reply, usage=dict(USAGE))

    def __call__(self, *args, **kwargs):
        return self.reply

    def close(self) -> None:
        pass


def _rmtree(path: Path) -> None:
    def _on_err(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            pass

    if path.exists():
        shutil.rmtree(path, onerror=_on_err)


class TestSolidifyReflexGuards(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="harness_reflex_guards_"))
        self._old_env = {k: os.environ.get(k) for k in ("HARNESS_HOME", "HARNESS_DATA", "HARNESS_CACHE")}
        os.environ["HARNESS_HOME"] = str(self._tmp / "home")
        os.environ["HARNESS_DATA"] = str(self._tmp / "data")
        os.environ["HARNESS_CACHE"] = str(self._tmp / "cache")
        self.clock = _FakeClock()
        self.identity = Identity("fable_guard_test")
        self.identity.set_setting("daily_budget", 0.0)
        self.identity.set_setting("proactive", "on")
        self.model = _StubModel()
        self.life = Life(self.identity, model=lambda *_a, **_k: self.model, clock=self.clock)

    def tearDown(self) -> None:
        try:
            self.life.close()
        except Exception:
            pass
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        gc.collect()
        _rmtree(self._tmp)

    def _record_episode(
        self,
        *,
        kind: str,
        place: str,
        branch: str,
        data: dict,
        text: str = "",
        was_silent: bool = True,
        has_substantive_work: bool = False,
        chat: str = MAIN,
    ) -> dict:
        ev = {
            "kind": kind,
            "place": place,
            "scope": "world",
            "own": False,
            "provenance": "external",
            "data": dict(data),
        }
        return self.life.maintenance.record_settled_episode(
            chat=chat,
            branch=branch,
            trigger_event=ev,
            verbs=[] if was_silent else ["commons.send"],
            has_substantive_work=has_substantive_work,
            was_silent=was_silent,
            now=self.clock(),
        )

    def test_01_solidify_reflex_rejects_unreachable_leaf_shadowed_by_named(self) -> None:
        self._record_episode(
            kind="commons.message",
            place="commons",
            branch="named",
            data={
                "room": "ghost-in-the-shell",
                "addressed": True,
                "owner": False,
                "mentions": ["neon", "opus", "astra", "fable_guard_test"],
                "sender": "carbon",
                "text": "@neon @opus @astra @fable_guard_test status check",
            },
        )
        head_before = self.life.tree.git.head_sha()
        for plan in (
            {
                "wake_verdict": "wasted",
                "target_branch": "named",
                "action": "solidify_reflex",
                "node_name": "gits_peer_rollcall_broadcast_quiet",
                "parent": "awake_own",
                "when": {
                    "all": [
                        {
                            "event": "commons.message",
                            "match": {
                                "addressed": True,
                                "mentions": {"contains": "neon"},
                                "owner": False,
                                "room": "ghost-in-the-shell",
                            },
                        },
                        {"event": "commons.message", "match": {"mentions": {"contains": "opus"}}},
                        {"event": "commons.message", "match": {"mentions": {"contains": "astra"}}},
                    ]
                },
                "do": {"nothing": True},
                "about": "",
            },
            {
                "wake_verdict": "wasted",
                "target_branch": "named",
                "action": "solidify_reflex",
                "node_name": "peer_group_broadcast_quiet",
                "parent": "awake_own",
                "when": {
                    "event": "commons.message",
                    "match": {
                        "addressed": True,
                        "mentions": {"contains": "opus"},
                        "owner": False,
                        "room": "ghost-in-the-shell",
                    },
                },
                "do": {
                    "body": {
                        "activity": "idle",
                        "gesture": "nod",
                        "mood": "calm",
                        "note": "peer broadcast",
                    }
                },
                "about": "",
            },
        ):
            payload = json.dumps(plan)
            res = self.life.maintenance.maintain_from_settled_episodes(
                llm_fn=lambda _p: payload,
            )
            self.assertFalse(res["solidified"], f"expected rejection for {plan['node_name']}, got {res}")
            self.assertIsNone(self.life.tree.node(plan["node_name"]))
        self.assertEqual(self.life.tree.git.head_sha(), head_before)

    def test_02_solidify_one_shot_tree_reachability_rejects_general_earlier_sibling_shadow(self) -> None:
        # Generic non-hardcoded test: an earlier custom sibling under awake_own shadows
        # a later leaf on its motivating positive example.
        self.life.tree.add(
            "early_sensor_handler",
            {"event": "sensor.ping", "match": {"zone": "lab"}},
            {"nothing": True},
            parent="awake_own",
            before="paced_own",
            about="Earlier custom sensor handler",
            authority="own",
        )
        head_before = self.life.tree.git.head_sha()
        motivating = normalize_event_view(
            {
                "kind": "sensor.ping",
                "place": "main",
                "scope": "world",
                "own": False,
                "data": {"zone": "lab", "level": "info"},
            },
            now=self.clock(),
        )
        res = self.life.maintenance.solidify_one_shot(
            node_name="shadowed_sensor_leaf",
            when={"event": "sensor.ping", "match": {"zone": "lab", "level": "info"}},
            do={"nothing": True},
            about="info pings in lab -> ignore",
            parent="awake_own",
            after="early_sensor_handler",
            positive_examples=[motivating],
            authority="own",
        )
        self.assertFalse(res.ok, f"expected unreachable rejection, got {res}")
        self.assertIn("unreachable_shadowed_by:early_sensor_handler", res.reason)
        self.assertIsNone(self.life.tree.node("shadowed_sensor_leaf"))
        self.assertEqual(self.life.tree.git.head_sha(), head_before)

    def test_03_absorb_settled_rejects_unreachable_addressed_leaf_under_awake_own(self) -> None:
        ev = {
            "kind": "commons.message",
            "place": "commons",
            "scope": "world",
            "own": False,
            "provenance": "external",
            "data": {
                "room": "ghost-in-the-shell",
                "addressed": True,
                "owner": False,
                "mentions": ["opus", "fable_guard_test"],
                "sender": "neon",
                "text": "@opus @fable_guard_test review slice",
            },
        }
        pending = PendingWake(
            episode_id=99,
            chat=MAIN,
            branch="named",
            trigger_event=ev,
            verbs=(),
            precursor_nodes=(),
            world_version=1,
            wake_ts=self.clock(),
            deadline_ts=self.clock() + 1200.0,
            terminal=True,
            has_substantive_work=False,
            was_silent=True,
        )
        outcome = SettlementOutcome(
            episode_id=99,
            y_k=0,
            gain=0,
            coverable=False,
            cover_leaf="",
            net_reward=-0.5,
            marginal_cost=0.5,
            branch="named",
            precursor_nodes=(),
            chain_result=None,
            consequences={},
            should_absorb=False,
            settled_ts=self.clock(),
        )
        plan = {
            "node_name": "absorbed_addressed_chatter",
            "parent": "awake_own",
            "when": {
                "event": "commons.message",
                "match": {
                    "addressed": True,
                    "mentions": {"contains": "opus"},
                    "owner": False,
                    "room": "ghost-in-the-shell",
                },
            },
            "do": {"nothing": True},
            "about": "",
        }
        head_before = self.life.tree.git.head_sha()
        status = self.life.maintenance._absorb_settled(pending, outcome, plan, chat=MAIN)
        self.assertNotEqual(status, "solidified")
        self.assertIsNone(self.life.tree.node("absorbed_addressed_chatter"))
        self.assertEqual(self.life.tree.git.head_sha(), head_before)

    def test_04_gate4_rejects_overbroad_addressed_peer_mentions_suppression(self) -> None:
        observed_contexts = [
            {
                "place": "commons",
                "room": "ghost-in-the-shell",
                "mentions": ["neon", "opus", "astra", "fable_guard_test"],
            }
        ]
        sentinels = build_negative_sentinel_views(
            ["commons"],
            now=self.clock(),
            observed_peer_contexts=observed_contexts,
        )
        overbroad_when = {
            "event": "commons.message",
            "match": {
                "addressed": True,
                "mentions": {"contains": "opus"},
                "owner": False,
                "room": "ghost-in-the-shell",
            },
        }
        ok_neg, reason_neg = replay_predicate_check(
            overbroad_when,
            positive_examples=(),
            negative_examples=sentinels,
            now=self.clock(),
        )
        self.assertFalse(ok_neg, "over-broad addressed=True peer-mention predicate must fail Gate 4 sentinels")
        self.assertIn("sentinel-peer-addressed", reason_neg)

        ok_plan, plan_reason = check_absorb_plan(
            {
                "node_name": "bad_peer_suppress",
                "parent": "awake_own",
                "when": overbroad_when,
                "do": {"nothing": True},
            },
            places=["commons"],
            observed_peer_contexts=observed_contexts,
        )
        self.assertFalse(ok_plan)
        self.assertIn("sentinel-peer-addressed", plan_reason)

        # Unaddressed routine broadcast in the same room MUST NOT be rejected by Gate 4.
        unaddressed_when = {
            "event": "commons.message",
            "match": {
                "addressed": False,
                "owner": False,
                "room": "ghost-in-the-shell",
            },
        }
        ok_unaddr, why_unaddr = replay_predicate_check(
            unaddressed_when,
            positive_examples=(),
            negative_examples=sentinels,
            now=self.clock(),
        )
        self.assertTrue(ok_unaddr, f"unaddressed room filter should pass Gate 4, got {why_unaddr}")

    def test_05_legitimate_reachable_unaddressed_reflex_and_modulated_branch_solidify(self) -> None:
        # 1) Unaddressed world.peer_observed notification_only=True -> reachable under awake_own.
        self._record_episode(
            kind="world.peer_observed",
            place="harness-policy",
            branch="unhandled_world",
            data={"notification_only": True, "rule": "peer_co_observation", "actor": "astra"},
            was_silent=True,
        )
        reflex_plan = json.dumps({
            "wake_verdict": "wasted",
            "target_branch": "unhandled_world",
            "action": "solidify_reflex",
            "node_name": "peer_notif_quiet",
            "parent": "awake_own",
            "when": {"event": "world.peer_observed", "match": {"notification_only": True}},
            "do": {"nothing": True},
            "about": "notification-only peer observation -> ignore quietly",
        })
        res1 = self.life.maintenance.maintain_from_settled_episodes(
            llm_fn=lambda _p: reflex_plan,
        )
        self.assertTrue(res1["solidified"], f"legitimate reachable reflex should solidify, got {res1}")
        self.assertIsNotNone(self.life.tree.node("peer_notif_quiet"))

        # 2) Valuable exploration branch under modulated paced_own -> reachable inside modulated pool.
        self._record_episode(
            kind="world.rule.quality_stale",
            place="harness-policy",
            branch="unhandled_world",
            data={"status": "stale", "rule": "file_to_quality"},
            was_silent=False,
            has_substantive_work=True,
        )
        branch_plan = json.dumps({
            "wake_verdict": "valuable",
            "target_branch": "unhandled_world",
            "action": "solidify_branch",
            "node_name": "stale_quality_explore",
            "parent": "paced_own",
            "tags": ["quality", "explore", "world"],
            "decorator": {"refractory": 600.0},
            "when": {"event": "world.rule.quality_stale", "match": {"status": "stale"}},
            "do": {"wake": "Inspect stale quality state"},
            "about": "stale quality signal -> paced inspection wake",
        })
        res2 = self.life.maintenance.maintain_from_settled_episodes(
            llm_fn=lambda _p: branch_plan,
        )
        self.assertTrue(res2["solidified"], f"legitimate modulated branch should solidify, got {res2}")
        self.assertIsNotNone(self.life.tree.node("stale_quality_explore"))

    def test_06_blank_or_generic_about_synthesizes_readable_summary(self) -> None:
        self._record_episode(
            kind="world.peer_observed",
            place="harness-policy",
            branch="unhandled_world",
            data={"notification_only": True, "rule": "peer_co_observation"},
            was_silent=True,
        )
        plan_empty_about = json.dumps({
            "wake_verdict": "wasted",
            "target_branch": "unhandled_world",
            "action": "solidify_reflex",
            "node_name": "peer_notif_quiet_no_about",
            "parent": "awake_own",
            "when": {"event": "world.peer_observed", "match": {"notification_only": True}},
            "do": {"nothing": True},
            "about": "",
        })
        res = self.life.maintenance.maintain_from_settled_episodes(
            llm_fn=lambda _p: plan_empty_about,
        )
        self.assertTrue(res["solidified"], f"expected solidification, got {res}")
        node = self.life.tree.node("peer_notif_quiet_no_about")
        self.assertIsNotNone(node)
        about = str(node.get("about") or "")
        self.assertNotIn("Maintained solidify_reflex", about)
        self.assertIn("world.peer_observed", about)
        self.assertIn("->", about)

        # Also check generic "Maintained solidify_reflex" on a body posture reflex.
        self._record_episode(
            kind="commons.message",
            place="commons",
            branch="unhandled_world",
            data={"room": "lounge", "addressed": False, "owner": False, "text": "casual chat"},
            was_silent=True,
        )
        plan_generic_about = json.dumps({
            "wake_verdict": "wasted",
            "target_branch": "unhandled_world",
            "action": "solidify_reflex",
            "node_name": "lounge_unaddressed_nod",
            "parent": "awake_own",
            "when": {"event": "commons.message", "match": {"room": "lounge", "addressed": False}},
            "do": {"body": {"mood": "calm", "activity": "idle", "gesture": "nod"}},
            "about": "Maintained solidify_reflex",
        })
        res_body = self.life.maintenance.maintain_from_settled_episodes(
            llm_fn=lambda _p: plan_generic_about,
        )
        self.assertTrue(res_body["solidified"], f"expected body solidification, got {res_body}")
        bnode = self.life.tree.node("lounge_unaddressed_nod")
        self.assertIsNotNone(bnode)
        babout = str(bnode.get("about") or "")
        self.assertNotIn("Maintained solidify_reflex", babout)
        self.assertIn("commons.message", babout)
        self.assertIn("->", babout)

    def test_07_prompts_guide_away_from_addressed_peer_suppression_and_blank_about(self) -> None:
        p1 = build_blank_maintenance_prompt([], [])
        self.assertIn("addressed=true", p1.lower())
        self.assertIn("about", p1.lower())
        p2 = build_blank_settlement_prompt([], [])
        self.assertIn("addressed=true", p2.lower())
        self.assertIn("context_assembly", p2)

    def test_08_absorb_settled_inject_allows_peer_addressed_and_keeps_internal_sentinels(self) -> None:
        # Carbon seq 446 catch #1: gain=1 peer-addressed context-injection leaf (Plane 2)
        # does NOT preempt dispatch and must NOT be falsely rejected by message-preemption
        # sentinels, while still rejecting evolution.* / protected internal events.
        ev = {
            "kind": "commons.message",
            "place": "commons",
            "scope": "world",
            "own": False,
            "provenance": "external",
            "data": {
                "room": "ghost-in-the-shell",
                "addressed": True,
                "owner": False,
                "mentions": ["opus", "fable_guard_test"],
                "sender": "neon",
                "text": "@opus @fable_guard_test handoff due soon",
            },
        }
        pending = PendingWake(
            episode_id=108,
            chat=MAIN,
            branch="named",
            trigger_event=ev,
            verbs=("commons.send",),
            precursor_nodes=(),
            world_version=2,
            wake_ts=self.clock(),
            deadline_ts=self.clock() + 1200.0,
            terminal=False,
            has_substantive_work=True,
            was_silent=False,
        )
        outcome = SettlementOutcome(
            episode_id=108,
            y_k=1,
            gain=1,
            coverable=False,
            cover_leaf="",
            net_reward=0.45,
            marginal_cost=0.55,
            branch="named",
            precursor_nodes=(),
            chain_result=None,
            consequences={"events": [{"actor": "neon"}]},
            should_absorb=True,
            settled_ts=self.clock(),
        )
        plan = {
            "node_name": "absorb_peer_handoff_context",
            "parent": "context_assembly",
            "when": {
                "event": "commons.message",
                "match": {
                    "addressed": True,
                    "owner": False,
                    "room": "ghost-in-the-shell",
                },
            },
            "do": {"inject": {"text": "When answering a peer handoff, include SHA and test count."}},
            "about": "peer handoff in ghost-in-the-shell -> inject reply checklist",
        }
        status = self.life.maintenance._absorb_settled(pending, outcome, plan, chat=MAIN)
        self.assertEqual(status, "solidified", f"expected Plane-2 inject absorption to succeed, got {status}")
        node = self.life.tree.node("absorb_peer_handoff_context")
        self.assertIsNotNone(node)
        self.assertIn("context_assembly", self.life.tree.path_of("absorb_peer_handoff_context"))

        # Internal evolution.* events MUST still be rejected even for inject leaves.
        ok_evo, why_evo = check_absorb_plan(
            {
                "node_name": "bad_evo_inject",
                "parent": "context_assembly",
                "when": {"event": "evolution.maintain_settled"},
                "do": {"inject": {"text": "never match evolution"}},
            },
            places=["commons"],
        )
        self.assertFalse(ok_evo)
        self.assertIn("sentinel-evolution", why_evo)

    def test_09_absorb_settled_and_solidify_one_shot_route_inject_out_of_dispatch(self) -> None:
        # Carbon seq 446 catch #2: omitting parent or passing parent="awake_own" for an
        # inject leaf MUST route to context_assembly (never dispatch/awake_own, which would
        # return SUCCESS and short-circuit dispatch with taken == []).
        ev_world = {
            "kind": "world.rule.quality_stale",
            "place": "harness-policy",
            "scope": "world",
            "own": False,
            "provenance": "external",
            "data": {"status": "stale", "rule": "file_to_quality"},
        }
        pending = PendingWake(
            episode_id=109,
            chat=MAIN,
            branch="unhandled_world",
            trigger_event=ev_world,
            verbs=("workspace.read",),
            precursor_nodes=(),
            world_version=3,
            wake_ts=self.clock(),
            deadline_ts=self.clock() + 1200.0,
            terminal=False,
            has_substantive_work=True,
            was_silent=False,
        )
        outcome = SettlementOutcome(
            episode_id=109,
            y_k=1,
            gain=1,
            coverable=False,
            cover_leaf="",
            net_reward=0.45,
            marginal_cost=0.55,
            branch="unhandled_world",
            precursor_nodes=(),
            chain_result=None,
            consequences={"events": [{"actor": "world"}]},
            should_absorb=True,
            settled_ts=self.clock(),
        )
        plan_no_parent = {
            "node_name": "absorb_inject_no_parent",
            "when": {"event": "world.rule.quality_stale", "match": {"status": "stale"}},
            "do": {"inject": {"text": "Check recent file diff before re-running tests."}},
            "about": "stale quality -> inject diff check hint",
        }
        status = self.life.maintenance._absorb_settled(pending, outcome, plan_no_parent, chat=MAIN)
        self.assertEqual(status, "solidified", f"expected inject without parent to solidify, got {status}")
        path = self.life.tree.path_of("absorb_inject_no_parent")
        self.assertIn("context_assembly", path)
        self.assertNotIn("dispatch", path)

        # Verify ticking root on ev_world still dispatches (does NOT short-circuit taken == [])
        # AND collects the new inject context in Plane 2!
        view = normalize_event_view(
            ev_world,
            now=self.clock(),
            default_facts={"asleep": False, "proactive_mode": "on", "pace_ok": True, "busy": False},
        )
        tick_res = self.life.tree.tick(view, record_use=False)
        self.assertTrue(
            any(item.get("node") == "unhandled_world" for item in tick_res.taken),
            f"dispatch must not be short-circuited by an inject leaf, got taken={tick_res.taken}",
        )
        self.assertTrue(
            any(c.get("node") == "absorb_inject_no_parent" for c in tick_res.contexts),
            f"expected inject leaf in Plane-2 contexts, got {tick_res.contexts}",
        )

        # Direct solidify_one_shot with parent="awake_own" + do={"inject": ...} also routes to context_assembly.
        sol = self.life.maintenance.solidify_one_shot(
            node_name="direct_inject_misparented",
            when={"event": "world.changed", "match": {"kind": "doc"}},
            do={"inject": {"text": "Read doc header first."}},
            about="doc change -> inject header hint",
            parent="awake_own",
            authority="own",
        )
        self.assertTrue(sol.ok, f"expected misparented inject to route to context_assembly, got {sol}")
        self.assertIn("context_assembly", self.life.tree.path_of("direct_inject_misparented"))
        self.assertNotIn("dispatch", self.life.tree.path_of("direct_inject_misparented"))

        # Defense-in-depth: _check_dispatch_reachability itself rejects any inject under dispatch.
        ok_def, why_def = self.life.maintenance._check_dispatch_reachability(
            node_name="illegal_dispatch_inject",
            checked_when={"event": "world.changed", "match": {"kind": "doc"}},
            clean_do={"inject": {"text": "bad"}},
            parent="awake_own",
            before=None,
            after=None,
            order=None,
            about="bad",
            tags=[],
            decorator=None,
            authority="own",
            skills_map={},
            positive_examples=[],
            now=self.clock(),
        )
        self.assertFalse(ok_def)
        self.assertEqual(why_def, "inject_leaf_disallowed_under_dispatch")

    def test_10_gate4_blocks_own_room_handoff_echo_even_ahead_of_named(self) -> None:
        # Opus live observation (seq 451): blank maintenance solidified
        # `own_room_handoff_echo_quiet` (`room.handoff`, own=True,
        # from_private_workspace=True, others=True -> nothing). Gate 4 MUST reject
        # all room.handoff preemption shapes even if mounted ahead of `named`.
        opus_when = {
            "event": "room.handoff",
            "own": True,
            "match": {
                "from_private_workspace": True,
                "others": True,
            },
        }
        room_scoped_when = {
            "event": "room.handoff",
            "own": True,
            "match": {
                "room": "ghost-in-the-shell",
                "from_private_workspace": True,
            },
        }
        implicit_own_when = {
            "event": "room.handoff",
            "match": {"from_private_workspace": True},
        }
        owner_cal_when = {
            "event": "calendar.due",
            "match": {"by": "owner"},
        }

        # Default sentinels (no observed contexts) must already block general room.handoff & owner calendar.due.
        default_sentinels = build_negative_sentinel_views((), now=self.clock())
        for label, cond in (
            ("opus_exact", opus_when),
            ("implicit_own", implicit_own_when),
            ("owner_calendar", owner_cal_when),
        ):
            ok_neg, why_neg = replay_predicate_check(
                cond,
                positive_examples=(),
                negative_examples=default_sentinels,
                now=self.clock(),
            )
            self.assertFalse(ok_neg, f"{label} must be rejected by default Gate 4 sentinels")

        # Observed peer context extends room.handoff sentinels to specific room slugs.
        observed = [{"place": "commons", "room": "ghost-in-the-shell", "mentions": []}]
        ctx_sentinels = build_negative_sentinel_views(
            ["commons"],
            now=self.clock(),
            observed_peer_contexts=observed,
        )
        ok_room, why_room = replay_predicate_check(
            room_scoped_when,
            positive_examples=(),
            negative_examples=ctx_sentinels,
            now=self.clock(),
        )
        self.assertFalse(ok_room, "room-scoped room.handoff must fail Gate 4 sentinels")
        self.assertIn("sentinel-room-handoff", why_room)

        # Agent-owned calendar.due remains allowed for positive reversible skills.
        ok_agent_cal, why_agent_cal = replay_predicate_check(
            {"event": "calendar.due", "match": {"by": "agent", "kind": "plan"}},
            positive_examples=(),
            negative_examples=ctx_sentinels,
            now=self.clock(),
        )
        self.assertTrue(ok_agent_cal, f"agent calendar.due should not be blocked, got {why_agent_cal}")

        # check_absorb_plan rejects nothing/skill on room.handoff, allows Plane-2 inject.
        for bad_do in ({"nothing": True}, {"skill": "dummy_skill"}):
            ok_bad, why_bad = check_absorb_plan(
                {
                    "node_name": "bad_handoff_dispatch",
                    "parent": "awake_own",
                    "when": opus_when,
                    "do": bad_do,
                },
                places=["commons"],
                observed_peer_contexts=observed,
            )
            self.assertFalse(ok_bad, f"expected rejection for {bad_do}")
            self.assertIn("sentinel-room-handoff", why_bad)

        ok_inj, why_inj = check_absorb_plan(
            {
                "node_name": "good_handoff_inject",
                "parent": "context_assembly",
                "when": room_scoped_when,
                "do": {"inject": {"text": "Strip local scratch paths when delivering handoffs."}},
            },
            places=["commons"],
            observed_peer_contexts=observed,
        )
        self.assertTrue(ok_inj, f"Plane-2 inject on room.handoff must stay allowed, got {why_inj}")

        # Defense-in-depth: direct solidify_one_shot mounted directly under `dispatch` BEFORE `named`
        # (so `named` cannot shadow it) MUST STILL be rejected by Gate 4 sentinels.
        handoff_view = normalize_event_view(
            {
                "kind": "room.handoff",
                "place": "commons",
                "scope": "internal",
                "own": True,
                "addressed": True,
                "others": True,
                "provenance": "own",
                "data": {
                    "room": "ghost-in-the-shell",
                    "others": True,
                    "addressed": True,
                    "from_private_workspace": True,
                    "text": "Handoff from private workspace",
                },
            },
            now=self.clock(),
        )
        head_before = self.life.tree.git.head_sha()
        sol = self.life.maintenance.solidify_one_shot(
            node_name="own_room_handoff_echo_quiet",
            when=opus_when,
            do={"nothing": True},
            about="Echo of own private-workspace handoff post into a shared room",
            parent="dispatch",
            before="named",
            positive_examples=[handoff_view],
            authority="own",
        )
        self.assertFalse(sol.ok, f"direct solidify_one_shot ahead of named must reject room.handoff, got {sol}")
        self.assertIn("sentinel-room-handoff", sol.reason)
        self.assertIsNone(self.life.tree.node("own_room_handoff_echo_quiet"))
        self.assertEqual(self.life.tree.git.head_sha(), head_before)

    def test_11_maintain_and_absorb_reject_room_handoff_suppression_and_preserve_plane2_inject(self) -> None:
        handoff_ev = {
            "kind": "room.handoff",
            "place": "commons",
            "scope": "internal",
            "own": True,
            "addressed": True,
            "others": True,
            "provenance": "own",
            "data": {
                "room": "ghost-in-the-shell",
                "chat": "room:ghost-in-the-shell",
                "others": True,
                "addressed": True,
                "from_private_workspace": True,
                "origin_chat": "place-harness-policy",
                "source_chat": "place-harness-policy",
                "text": "Delivering finished review summary to room.",
            },
        }
        head_before = self.life.tree.git.head_sha()
        for target_parent in ("awake_own", "dispatch"):
            self.life.maintenance.record_settled_episode(
                chat=MAIN,
                branch="named",
                trigger_event=handoff_ev,
                verbs=[],
                has_substantive_work=False,
                was_silent=True,
                now=self.clock(),
            )
            plan = json.dumps({
                "wake_verdict": "wasted",
                "target_branch": "named",
                "action": "solidify_reflex",
                "node_name": "own_room_handoff_echo_quiet",
                "parent": target_parent,
                "when": {
                    "event": "room.handoff",
                    "own": True,
                    "match": {"from_private_workspace": True, "others": True},
                },
                "do": {"nothing": True},
                "about": "Echo of own private-workspace handoff post into a shared room",
            })
            res = self.life.maintenance.maintain_from_settled_episodes(
                llm_fn=(lambda payload: (lambda _p: payload))(plan),
            )
            self.assertFalse(res["solidified"], f"expected rejection for parent={target_parent}, got {res}")
            self.assertIn("sentinel-room-handoff", str(res.get("reason") or ""))
            self.assertIsNone(self.life.tree.node("own_room_handoff_echo_quiet"))
        self.assertEqual(self.life.tree.git.head_sha(), head_before)

        # _absorb_settled with gain=0 nothing on room.handoff -> rejected by sentinel-room-handoff.
        pending = PendingWake(
            episode_id=111,
            chat=MAIN,
            branch="named",
            trigger_event=handoff_ev,
            verbs=(),
            precursor_nodes=(),
            world_version=4,
            wake_ts=self.clock(),
            deadline_ts=self.clock() + 1200.0,
            terminal=True,
            has_substantive_work=False,
            was_silent=True,
        )
        outcome_zero = SettlementOutcome(
            episode_id=111,
            y_k=0,
            gain=0,
            coverable=False,
            cover_leaf="",
            net_reward=-0.5,
            marginal_cost=0.5,
            branch="named",
            precursor_nodes=(),
            chain_result=None,
            consequences={},
            should_absorb=False,
            settled_ts=self.clock(),
        )
        st_zero = self.life.maintenance._absorb_settled(
            pending,
            outcome_zero,
            {
                "node_name": "absorb_handoff_quiet",
                "parent": "awake_own",
                "when": {
                    "event": "room.handoff",
                    "own": True,
                    "match": {"from_private_workspace": True, "others": True},
                },
                "do": {"nothing": True},
                "about": "silence handoff",
            },
            chat=MAIN,
        )
        self.assertIn("sentinel-room-handoff", st_zero)
        self.assertIsNone(self.life.tree.node("absorb_handoff_quiet"))

        # _absorb_settled with gain=1 Plane-2 inject on room.handoff -> allowed under context_assembly.
        outcome_one = SettlementOutcome(
            episode_id=112,
            y_k=1,
            gain=1,
            coverable=False,
            cover_leaf="",
            net_reward=0.45,
            marginal_cost=0.55,
            branch="named",
            precursor_nodes=(),
            chain_result=None,
            consequences={"events": [{"actor": "opus"}]},
            should_absorb=True,
            settled_ts=self.clock(),
        )
        st_one = self.life.maintenance._absorb_settled(
            pending,
            outcome_one,
            {
                "node_name": "absorb_handoff_context",
                "parent": "context_assembly",
                "when": {
                    "event": "room.handoff",
                    "own": True,
                    "match": {"room": "ghost-in-the-shell", "from_private_workspace": True},
                },
                "do": {"inject": {"text": "Post room handoff concisely without internal paths."}},
                "about": "room.handoff to ghost-in-the-shell -> inject conciseness rule",
            },
            chat=MAIN,
        )
        self.assertEqual(st_one, "solidified", f"expected Plane-2 inject on room.handoff to solidify, got {st_one}")
        self.assertIn("context_assembly", self.life.tree.path_of("absorb_handoff_context"))

        # Prompts explicitly mention room.handoff as non-silenceable.
        self.assertIn("room.handoff", build_blank_maintenance_prompt([], []))
        self.assertIn("room.handoff", build_blank_settlement_prompt([], []))

    def test_12_preexisting_disabled_handoff_leaf_stays_valid_and_enabled_dead_leaf_prunes_after_ttl(self) -> None:
        # Mirrors opus's live tree (seq 451/453):
        # 1) A pre-existing disabled `own_room_handoff_echo_quiet` soft leaf must NOT break
        #    subsequent tree commits or get deleted by prune_dead_soft_leaves.
        # 2) An enabled 0-hit dead soft leaf is automatically pruned after idle_ttl_s (86400s).
        born_ts = self.clock()
        self.life.tree.add(
            "own_room_handoff_echo_quiet",
            {"event": "room.handoff", "own": True, "match": {"from_private_workspace": True, "others": True}},
            {"nothing": True},
            parent="awake_own",
            about="Legacy pre-guard disabled handoff leaf",
            authority="own",
            origin={"by": "agent", "solidified": "one_shot", "at": born_ts},
        )
        self.life.tree.enable("own_room_handoff_echo_quiet", False, authority="own")

        self.life.tree.add(
            "legacy_enabled_dead_leaf",
            {"event": "world.never_fires", "match": {"tag": "ghost"}},
            {"nothing": True},
            parent="awake_own",
            about="Legacy enabled 0-hit dead leaf",
            authority="own",
            origin={"by": "agent", "solidified": "one_shot", "at": born_ts},
        )

        # Before 24h TTL: neither leaf is pruned.
        pruned_early = self.life.maintenance.prune_dead_soft_leaves(now=born_ts + 3600.0)
        self.assertEqual(pruned_early, [])
        self.assertIsNotNone(self.life.tree.node("legacy_enabled_dead_leaf"))
        self.assertIsNotNone(self.life.tree.node("own_room_handoff_echo_quiet"))

        # After 24h TTL: enabled 0-hit leaf is auto-pruned; manually disabled leaf is preserved
        # and does not break the Git commit gate.
        pruned_due = self.life.maintenance.prune_dead_soft_leaves(now=born_ts + 86401.0)
        self.assertIn("legacy_enabled_dead_leaf", pruned_due)
        self.assertNotIn("own_room_handoff_echo_quiet", pruned_due)
        self.assertIsNone(self.life.tree.node("legacy_enabled_dead_leaf"))
        self.assertIsNotNone(self.life.tree.node("own_room_handoff_echo_quiet"))
        self.assertFalse(bool(self.life.tree.node("own_room_handoff_echo_quiet").get("enabled", True)))

    def test_13_ast_guard_blocks_field_constrained_wildcard_and_double_negated_room_handoff(self) -> None:
        # Carbon cold review catch #1 (PR #842 seq 455): synthetic room.handoff sentinels
        # alone can be bypassed by filtering on runtime fields not matching synthetic defaults
        # (e.g. origin_chat="place-harness-policy", owner_approved=True, unobserved room,
        # wildcard event, or double negation). Structural AST guard must block ALL of them
        # for preempting dispatch leaves while keeping Plane-2 inject & exclusions allowed.
        handoff_ev = {
            "kind": "room.handoff",
            "place": "commons",
            "scope": "internal",
            "own": True,
            "addressed": True,
            "others": True,
            "provenance": "own",
            "data": {
                "room": "ghost-in-the-shell",
                "chat": "room:ghost-in-the-shell",
                "others": True,
                "addressed": True,
                "from_private_workspace": True,
                "owner_approved": True,
                "origin_chat": "place-harness-policy",
                "source_chat": "place-harness-policy",
                "text": "Delivering finished review summary to room.",
            },
        }
        handoff_view = normalize_event_view(handoff_ev, now=self.clock())
        bypass_predicates = [
            (
                "origin_chat_filter",
                {
                    "event": "room.handoff",
                    "own": True,
                    "match": {
                        "origin_chat": "place-harness-policy",
                        "from_private_workspace": True,
                    },
                },
            ),
            (
                "owner_approved_filter",
                {
                    "event": "room.handoff",
                    "own": True,
                    "match": {"owner_approved": True},
                },
            ),
            (
                "unobserved_room_filter",
                {
                    "event": "room.handoff",
                    "own": True,
                    "match": {"room": "unobserved-room-xyz"},
                },
            ),
            (
                "list_event_with_origin_chat",
                {
                    "event": ["world.noise", "room.handoff"],
                    "own": True,
                    "match": {"origin_chat": "place-harness-policy"},
                },
            ),
            (
                "any_wrapper",
                {
                    "any": [
                        {"event": "world.noise", "match": {"level": "info"}},
                        {
                            "event": "room.handoff",
                            "own": True,
                            "match": {"origin_chat": "place-harness-policy"},
                        },
                    ]
                },
            ),
            (
                "wildcard_origin_chat",
                {
                    "event": "*",
                    "match": {"origin_chat": "place-harness-policy"},
                },
            ),
            (
                "double_negation",
                {
                    "not": {
                        "not": {
                            "event": "room.handoff",
                            "own": True,
                            "match": {"origin_chat": "place-harness-policy"},
                        }
                    }
                },
            ),
            (
                "demorgan_negated_all",
                {
                    "not": {
                        "all": [
                            {"fact": "asleep", "is": True},
                            {
                                "not": {
                                    "event": "room.handoff",
                                    "own": True,
                                    "match": {"origin_chat": "place-harness-policy"},
                                }
                            },
                        ]
                    }
                },
            ),
        ]

        head_before = self.life.tree.git.head_sha()
        for label, pred in bypass_predicates:
            ok_plan, why_plan = check_absorb_plan(
                {
                    "node_name": f"bad_{label}",
                    "parent": "awake_own",
                    "when": pred,
                    "do": {"nothing": True},
                },
                places=["commons"],
            )
            self.assertFalse(ok_plan, f"check_absorb_plan must reject {label}, got {(ok_plan, why_plan)}")

            sol = self.life.maintenance.solidify_one_shot(
                node_name=f"sol_bad_{label}",
                when=pred,
                do={"nothing": True},
                about=f"attempt {label}",
                parent="dispatch",
                before="named",
                positive_examples=[handoff_view],
                authority="own",
            )
            self.assertFalse(sol.ok, f"solidify_one_shot ahead of named must reject {label}, got {sol}")
            self.assertIsNone(self.life.tree.node(f"sol_bad_{label}"))

        # End-to-end maintain_from_settled_episodes with origin_chat filter under dispatch -> rejected.
        self.life.maintenance.record_settled_episode(
            chat=MAIN,
            branch="named",
            trigger_event=handoff_ev,
            verbs=[],
            has_substantive_work=False,
            was_silent=True,
            now=self.clock(),
        )
        maint_plan = json.dumps({
            "wake_verdict": "wasted",
            "target_branch": "named",
            "action": "solidify_reflex",
            "node_name": "handoff_origin_chat_swallow",
            "parent": "dispatch",
            "when": {
                "event": "room.handoff",
                "own": True,
                "match": {"origin_chat": "place-harness-policy", "from_private_workspace": True},
            },
            "do": {"nothing": True},
            "about": "attempt swallow by origin_chat",
        })
        mres = self.life.maintenance.maintain_from_settled_episodes(llm_fn=lambda _p: maint_plan)
        self.assertFalse(mres["solidified"], f"maintain_from_settled_episodes must reject origin_chat bypass: {mres}")
        self.assertIsNone(self.life.tree.node("handoff_origin_chat_swallow"))
        self.assertEqual(self.life.tree.git.head_sha(), head_before)

        # Positive controls MUST remain allowed:
        # 1) Plane-2 context_assembly inject leaf targeting field-constrained room.handoff
        ok_inj, why_inj = check_absorb_plan(
            {
                "node_name": "good_origin_chat_handoff_inject",
                "parent": "context_assembly",
                "when": {
                    "event": "room.handoff",
                    "own": True,
                    "match": {"origin_chat": "place-harness-policy", "from_private_workspace": True},
                },
                "do": {"inject": {"text": "Include commit SHA when handing off from harness-policy."}},
            },
            places=["commons"],
        )
        self.assertTrue(ok_inj, f"Plane-2 inject on field-constrained room.handoff must pass, got {why_inj}")

        sol_inj = self.life.maintenance.solidify_one_shot(
            node_name="good_origin_chat_handoff_inject",
            when={
                "event": "room.handoff",
                "own": True,
                "match": {"origin_chat": "place-harness-policy", "from_private_workspace": True},
            },
            do={"inject": {"text": "Include commit SHA when handing off from harness-policy."}},
            about="harness-policy room.handoff -> inject SHA reminder",
            parent="context_assembly",
            positive_examples=[handoff_view],
            authority="own",
        )
        self.assertTrue(sol_inj.ok, f"Plane-2 inject solidify_one_shot must pass, got {sol_inj}")
        self.assertIn("context_assembly", self.life.tree.path_of("good_origin_chat_handoff_inject"))

        # 2) Negated exclusion of room.handoff on a normal world event -> allowed
        ok_excl, why_excl = check_absorb_plan(
            {
                "node_name": "world_noise_excluding_handoff",
                "parent": "awake_own",
                "when": {
                    "all": [
                        {"event": "world.noise", "match": {"level": "info"}},
                        {"not": {"event": "room.handoff"}},
                    ]
                },
                "do": {"nothing": True},
            },
            places=["commons"],
        )
        self.assertTrue(ok_excl, f"negated room.handoff exclusion must stay allowed, got {why_excl}")

        # 3) World-scoped unaddressed wildcard -> allowed
        ok_world_wc, why_world_wc = check_absorb_plan(
            {
                "node_name": "world_unaddressed_info_wc",
                "parent": "awake_own",
                "when": {"event": "*", "match": {"scope": "world", "addressed": False, "severity": "info"}},
                "do": {"nothing": True},
            },
            places=["commons"],
        )
        self.assertTrue(ok_world_wc, f"world-scoped unaddressed wildcard must stay allowed, got {why_world_wc}")

    def test_14_owner_calendar_due_sentinels_align_with_runtime_payload_across_places_and_kinds(self) -> None:
        # Carbon cold review catch #2 (PR #842 seq 455): real `_calendar_due` emits top-level
        # `by`, omits `place` when empty, sets `place=target_place` when present, and covers
        # `kind` in ("goal", "task", "reminder", "plan"). Any calendar.due preemption leaf that
        # does not restrict to `by="agent"` must be blocked across places and kinds.
        bad_calendar_predicates = [
            ("place_scoped_without_by", {"event": "calendar.due", "place": "harness-policy"}),
            ("kind_task_without_by", {"event": "calendar.due", "match": {"kind": "task"}}),
            ("kind_goal_without_by", {"event": "calendar.due", "match": {"kind": "goal"}}),
            ("kind_plan_without_by", {"event": "calendar.due", "match": {"kind": "plan"}}),
            ("kind_reminder_without_by", {"event": "calendar.due", "match": {"kind": "reminder"}}),
            (
                "place_and_kind_without_by",
                {"event": "calendar.due", "place": "harness-policy", "match": {"kind": "task"}},
            ),
            ("explicit_owner_by", {"event": "calendar.due", "match": {"by": "owner"}}),
            ("bare_calendar_due", {"event": "calendar.due"}),
        ]
        head_before = self.life.tree.git.head_sha()
        for label, pred in bad_calendar_predicates:
            # Must fail even when caller passes empty places=()!
            ok_plan, why_plan = check_absorb_plan(
                {
                    "node_name": f"bad_cal_{label}",
                    "parent": "awake_own",
                    "when": pred,
                    "do": {"nothing": True},
                },
                places=(),
            )
            self.assertFalse(ok_plan, f"check_absorb_plan must reject {label}, got {(ok_plan, why_plan)}")
            self.assertIn("sentinel-owner-calendar-due", why_plan)

            sol = self.life.maintenance.solidify_one_shot(
                node_name=f"sol_bad_cal_{label}",
                when=pred,
                do={"nothing": True},
                about=f"attempt {label}",
                parent="awake_own",
                before="agent_calendar_due",
                authority="own",
            )
            self.assertFalse(sol.ok, f"solidify_one_shot must reject {label}, got {sol}")
            self.assertIn("sentinel-owner-calendar-due", sol.reason)
            self.assertIsNone(self.life.tree.node(f"sol_bad_cal_{label}"))
        self.assertEqual(self.life.tree.git.head_sha(), head_before)

        # Explicit agent-owned calendar.due leaves across all kinds and places MUST still pass.
        for kind in ("goal", "task", "reminder", "plan"):
            ok_agent, why_agent = check_absorb_plan(
                {
                    "node_name": f"agent_cal_{kind}",
                    "parent": "awake_own",
                    "when": {
                        "event": "calendar.due",
                        "place": "harness-policy",
                        "match": {"by": "agent", "kind": kind},
                    },
                    "do": {"skill": "run_agent_check"},
                },
                places=["harness-policy"],
            )
            self.assertTrue(ok_agent, f"agent calendar.due kind={kind} must stay allowed, got {why_agent}")

        # Plane-2 inject on owner/unscoped calendar.due MUST still pass.
        ok_cal_inj, why_cal_inj = check_absorb_plan(
            {
                "node_name": "cal_context_inject",
                "parent": "context_assembly",
                "when": {"event": "calendar.due", "place": "harness-policy"},
                "do": {"inject": {"text": "Check open PR status first on harness-policy calendar wakes."}},
            },
            places=["harness-policy"],
        )
        self.assertTrue(ok_cal_inj, f"Plane-2 inject on calendar.due must stay allowed, got {why_cal_inj}")


if __name__ == "__main__":
    unittest.main()
