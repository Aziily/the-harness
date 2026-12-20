"""Contract & regression tests for Phase 3 Ghost Bot evolution upgrades:
1. 1-shot reversible solidification (`solidify_one_shot`): commits directly to native Git
   and takes over at 0-LLM immediately without an N-trial gate, while respecting explicit
   `promotion_threshold` in legacy shadow maturation.
2. Gate 0 irreversible hard prohibition: rejects `irreversible`, `delete`, `pay`, `publish`,
   and skill-declared irreversible effects with zero Git mutation.
3. Action-settled gate: skips solidification whenever an action is unsettled, failed, or refused.
4. Counterexample in-place `wrap` splitting (`split_on_counterexample`): wraps misfiring soft
   leaf into `[exception(P ∧ D), original(P)]`, rejects hard nodes and non-generalizable
   predicates (`id`, `msg_id`, `ts`, `uuid`, absolute paths).
5. Contested cell resolution (`record_contested_resolution`): inseparable counterexamples
   demote to `contested` (persisted outside Git); consecutive consistent resolutions re-solidify
   as drift (`re_solidified_drift`), while oscillating resolutions stay on wake
   (`semantic_ambiguity_kept_on_wake`).
6. Bounded complexity `prune_and_merge`: prunes low-`slow_weight` soft leaves while strictly
   protecting `hard`, seed, and owner-authored nodes, and merges redundant identical-action
   soft sibling leaves.
7. Zero-context blank-model independent maintenance (`evolution.*` isolation +
   `maintain_from_settled_episodes`): verifies `has_cognitive_context == False` (zero SOUL/
   USER/hot-memory/private-history leak) and enforces all 5 deterministic gates.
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
import time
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
    NON_GENERALIZABLE_KEYS,
    has_specific_constraint,
    is_non_generalizable_kv,
    validate_generalizable_predicate,
)
from harness_agent.tree.reactions import SUCCESS


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class _StubModel:
    def __init__(self, reply: str = '{"action":"none","reason":"stub"}') -> None:
        self.reply = reply
        self.calls: list[tuple] = []
        self.model = "stub-phase3"
        self.provider = "stub"

    def ask(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return self.reply

    def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return self.reply

    def complete(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return ChatReply(text=self.reply, usage=dict(USAGE))

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.reply

    def close(self) -> None:
        return None


class TestOneShotSolidifyAndBlankMaintenance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="harness_p3_evo_")
        self.root = Path(self._tmp)
        self._old_env = {k: os.environ.get(k) for k in ("HARNESS_HOME", "HARNESS_DATA", "HARNESS_CACHE")}
        os.environ["HARNESS_HOME"] = str(self.root / "home")
        os.environ["HARNESS_DATA"] = str(self.root / "data")
        os.environ["HARNESS_CACHE"] = str(self.root / "cache")
        self._closables: list = []

    def tearDown(self) -> None:
        for obj in reversed(self._closables):
            try:
                obj.close()
            except Exception:
                pass
        self._closables.clear()
        gc.collect()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

        def _onerror(fn, p, _exc):
            try:
                os.chmod(p, stat.S_IWRITE)
                fn(p)
            except OSError:
                pass

        for _ in range(6):
            try:
                shutil.rmtree(self._tmp, onerror=_onerror)
                break
            except OSError:
                gc.collect()
                time.sleep(0.05)

    def _make_life(self, name: str = "neon-p3", *, model_reply: str = '{"action":"none","reason":"noop"}'):
        clock = _FakeClock()
        ident = Identity(name)
        ident.set_setting("daily_budget", 0.0)
        stub = _StubModel(reply=model_reply)
        life = Life(
            ident,
            model=lambda *_a, **_k: stub,
            clock=clock,
            orient_on_start=False,
        )
        life.start()
        life.paused = True
        self._closables.append(life)
        return life, ident, clock, stub

    def _git_is_clean(self, life: Life) -> bool:
        st = life.tree.git.status()
        return not st.get("dirty")

    # ── 1. 1-Shot Reversible Solidification & Immediate 0-LLM Takeover ──

    def test_01_oneshot_reversible_solidification_commits_to_git_and_takes_over_zero_llm(self) -> None:
        life, _ident, clock, _stub = self._make_life("p3-oneshot")
        head_before = life.tree.git.head_sha()

        res = life.maintenance.solidify_one_shot(
            node_name="quiet_watch_board_updates",
            when={"event": "world.board_updated"},
            do={"body": {"mood": "calm", "activity": "watching_board", "gesture": "nod", "note": "Noted"}},
            about="1-shot solidified 0-LLM reflex for routine board updates",
            action_settled=True,
            action_outcome={"ok": True, "end": "done"},
        )
        self.assertTrue(res.ok, f"Expected 1-shot solidification to succeed, got: {res}")
        self.assertEqual(res.node_name, "quiet_watch_board_updates")
        self.assertTrue(res.commit_sha and res.commit_sha != head_before)
        self.assertTrue(self._git_is_clean(life))

        # Immediately takes over at 0-LLM on next tick (before `unhandled_world`)!
        tick_res = life.tree.tick({
            "event": {"kind": "world.board_updated", "place": "studio", "scope": "world", "own": False, "data": {}},
            "facts": {"asleep": False, "chat_busy": False, "place_thread_busy": False},
            "now": clock(),
        })
        self.assertEqual(tick_res.status, SUCCESS)
        self.assertIsNotNone(tick_res.primary)
        self.assertEqual(tick_res.primary["node"], "quiet_watch_board_updates")
        self.assertEqual(tick_res.primary["answer"]["body"]["activity"], "watching_board")

        snap = life.state_snapshot(MAIN)["maintenance"]
        self.assertEqual(snap["oneshot_solidified"], 1)

    # ── 2. Gate 0 Irreversible Hard Prohibition & Unsettled/Failed Skip ──

    def test_02_gate0_blocks_irreversible_effects_and_failed_actions_skip_solidification(self) -> None:
        life, _ident, _clock, _stub = self._make_life("p3-gate0")
        head_before = life.tree.git.head_sha()
        count_before = len(life.tree.data["nodes"])

        # Explicit irreversible effect
        r1 = life.maintenance.solidify_one_shot(
            node_name="auto_purge_files",
            when={"event": "workspace.cleanup_requested"},
            do={"nothing": True},
            about="should be blocked by Gate 0",
            effects=("irreversible",),
        )
        self.assertFalse(r1.ok)
        self.assertIn("irreversible", r1.reason.lower())

        # `delete` / `pay` / `publish` in `do.effects`
        for eff in ("delete", "pay", "publish", "privilege_escalation"):
            r_eff = life.maintenance.solidify_one_shot(
                node_name=f"auto_{eff}_leaf",
                when={"event": "world.trigger"},
                do={"nothing": True, "effects": [eff]},
                about=f"should block {eff}",
            )
            self.assertFalse(r_eff.ok, f"Gate 0 must block effect={eff}")
            self.assertIn("irreversible", r_eff.reason.lower())

        # Failed / refused / unsettled action MUST skip solidification
        r_unsettled = life.maintenance.solidify_one_shot(
            node_name="unsettled_leaf",
            when={"event": "world.board_updated"},
            do={"nothing": True},
            about="must skip when not settled",
            action_settled=False,
        )
        self.assertFalse(r_unsettled.ok)
        self.assertIn("not_settled", r_unsettled.reason)

        r_failed = life.maintenance.solidify_one_shot(
            node_name="failed_action_leaf",
            when={"event": "world.board_updated"},
            do={"nothing": True},
            about="must skip when action failed/refused",
            action_settled=True,
            action_outcome={"end": "refused", "done": False},
        )
        self.assertFalse(r_failed.ok)
        self.assertIn("failed", r_failed.reason)

        # Tree & Git completely untouched
        self.assertEqual(life.tree.git.head_sha(), head_before)
        self.assertEqual(len(life.tree.data["nodes"]), count_before)
        self.assertTrue(self._git_is_clean(life))

    # ── 3. Non-Generalizable Predicate Filtering & Counterexample In-Place Wrap Split ──

    def test_03_counterexample_split_wraps_in_place_and_rejects_non_generalizable_predicates(self) -> None:
        life, _ident, clock, _stub = self._make_life("p3-split")

        # Pure predicate filter unit assertions
        self.assertIn("msg_id", NON_GENERALIZABLE_KEYS)
        self.assertTrue(is_non_generalizable_kv("msg_id", "m-123"))
        self.assertTrue(is_non_generalizable_kv("custom_ts", 1700000000))
        self.assertTrue(is_non_generalizable_kv("ref", "550e8400-e29b-41d4-a716-446655440000"))
        self.assertTrue(is_non_generalizable_kv("target", "/tmp/scratch/run_1.txt"))
        self.assertTrue(is_non_generalizable_kv("target", r"C:\Users\alice\secret.txt"))
        self.assertFalse(validate_generalizable_predicate({"event": "world.ping", "match": {"msg_id": "123"}}))
        self.assertFalse(validate_generalizable_predicate({"event": "world.ping", "match": {"ts": 12345}}))
        self.assertFalse(validate_generalizable_predicate({"event": "world.ping", "match": {"ref": "550e8400-e29b-41d4-a716-446655440000"}}))
        self.assertFalse(validate_generalizable_predicate({"event": "world.ping", "match": {"file": "/tmp/a.log"}}))
        self.assertFalse(has_specific_constraint({"always": True}))
        self.assertFalse(has_specific_constraint({"event": "*", "place": "studio"}))
        self.assertFalse(has_specific_constraint({"fact": "chat_place", "is": "studio"}))
        self.assertTrue(has_specific_constraint({"event": "world.alert", "match": {"severity": "critical"}}))

        # 1. Refuse splitting hard kernel node
        r_hard = life.maintenance.split_on_counterexample(
            leaf_name="owner_message",
            positive_event={"kind": "owner.message", "place": "main", "data": {"text": "hi"}},
            counterexample_event={"kind": "owner.message", "place": "main", "data": {"text": "urgent"}},
        )
        self.assertFalse(r_hard.ok)
        self.assertIn("hard", r_hard.reason.lower())

        # 2. Solidify a routine soft leaf for `world.alert`
        sol = life.maintenance.solidify_one_shot(
            node_name="ignore_routine_alerts",
            when={"event": "world.alert"},
            do={"nothing": True},
            about="Ignore routine alerts at 0 LLM",
        )
        self.assertTrue(sol.ok)

        pos_ev = {
            "kind": "world.alert",
            "place": "ops",
            "scope": "world",
            "own": False,
            "data": {
                "msg_id": "msg-001",
                "ts": 1700000100,
                "file_path": "/tmp/alert_1.log",
                "severity": "info",
                "text": "routine heartbeat",
            },
        }
        ce_ev = {
            "kind": "world.alert",
            "place": "ops",
            "scope": "world",
            "own": False,
            "data": {
                "msg_id": "msg-002",
                "ts": 1700000200,
                "file_path": "/tmp/alert_2.log",
                "severity": "critical",
                "text": "disk failure detected",
            },
        }

        # 3. Explicit non-generalizable predicate MUST be rejected!
        r_bad = life.maintenance.split_on_counterexample(
            leaf_name="ignore_routine_alerts",
            positive_event=pos_ev,
            counterexample_event=ce_ev,
            discriminating_when={"event": "world.alert", "match": {"msg_id": "msg-002"}},
        )
        self.assertFalse(r_bad.ok)
        self.assertEqual(r_bad.reason, "non_generalizable_predicate_rejected")

        # 4. Automatic inference ignores msg_id/ts/file_path and splits on `severity=critical`!
        r_split = life.maintenance.split_on_counterexample(
            leaf_name="ignore_routine_alerts",
            positive_event=pos_ev,
            counterexample_event=ce_ev,
            exception_do={"wake": {"whose": "own", "mode": "wake"}},
        )
        self.assertTrue(r_split.ok, f"Expected clean counterexample split, got: {r_split}")
        self.assertEqual(r_split.discriminating_when, {"event": "world.alert", "match": {"severity": "critical"}})
        self.assertTrue(self._git_is_clean(life))

        # Verify in-place selector structure: wrapper -> [exception, original]
        wrapper = life.tree.node(r_split.wrapper_name)
        exc_node = life.tree.node(r_split.exception_node_name)
        orig_node = life.tree.node("ignore_routine_alerts")
        self.assertIsNotNone(wrapper)
        self.assertEqual(wrapper["kind"], "selector")
        self.assertEqual(exc_node["parent"], r_split.wrapper_name)
        self.assertEqual(orig_node["parent"], r_split.wrapper_name)
        self.assertLess(float(exc_node["order"]), float(orig_node["order"]))

        # Verify live tick routing: positive -> original (0-LLM nothing), counterexample -> exception (wake)
        tick_pos = life.tree.tick({"event": pos_ev, "facts": {"asleep": False}, "now": clock()})
        self.assertEqual(tick_pos.primary["node"], "ignore_routine_alerts")
        self.assertEqual(tick_pos.primary["answer"], {"nothing": True})

        tick_ce = life.tree.tick({"event": ce_ev, "facts": {"asleep": False}, "now": clock()})
        self.assertEqual(tick_ce.primary["node"], r_split.exception_node_name)
        self.assertIn("wake", tick_ce.primary["answer"])

    # ── 4. Inseparable Counterexample -> Contested Drift vs Irreducible Semantic Ambiguity ──

    def test_04_inseparable_counterexample_contested_drift_vs_semantic_ambiguity(self) -> None:
        life, _ident, clock, _stub = self._make_life("p3-contested")

        # Case A: Whole-cell drift (consistent new resolution -> re_solidified_drift)
        self.assertTrue(
            life.maintenance.solidify_one_shot(
                node_name="drift_leaf",
                when={"event": "world.bell"},
                do={"body": {"mood": "calm", "activity": "idle"}},
                about="Bell reflex",
            ).ok
        )
        # Positive and counterexample differ ONLY on non-generalizable fields (id, ts, uuid, path) -> inseparable!
        ev_pos = {
            "kind": "world.bell",
            "place": "hall",
            "scope": "world",
            "own": False,
            "data": {"id": "1", "ts": 100, "uuid": "550e8400-e29b-41d4-a716-446655440000", "file_path": "/tmp/a.txt"},
        }
        ev_ce = {
            "kind": "world.bell",
            "place": "hall",
            "scope": "world",
            "own": False,
            "data": {"id": "2", "ts": 200, "uuid": "660e8400-e29b-41d4-a716-446655440001", "file_path": "/tmp/b.txt"},
        }
        r_insep = life.maintenance.split_on_counterexample(
            leaf_name="drift_leaf",
            positive_event=ev_pos,
            counterexample_event=ev_ce,
        )
        self.assertFalse(r_insep.ok)
        self.assertIn("contested", r_insep.reason)
        self.assertTrue(life.maintenance.is_contested("drift_leaf"))
        self.assertFalse(life.tree.node("drift_leaf")["enabled"])
        self.assertTrue(self._git_is_clean(life))
        self.assertIn("drift_leaf", life.state_snapshot(MAIN)["maintenance"]["contested_leaves"])

        new_do = {"body": {"mood": "alert", "activity": "checking_door", "gesture": "look"}}
        r_obs1 = life.maintenance.record_contested_resolution("drift_leaf", resolved_do=new_do, k_shift=2)
        self.assertEqual(r_obs1["status"], "observing")
        self.assertTrue(life.maintenance.is_contested("drift_leaf"))

        r_drift = life.maintenance.record_contested_resolution("drift_leaf", resolved_do=new_do, k_shift=2)
        self.assertEqual(r_drift["status"], "re_solidified_drift")
        self.assertFalse(life.maintenance.is_contested("drift_leaf"))
        reloaded = life.tree.node("drift_leaf")
        self.assertTrue(reloaded["enabled"])
        self.assertEqual(reloaded["do"], new_do)
        self.assertTrue(self._git_is_clean(life))

        # Case B: Irreducible semantic ambiguity (oscillating resolutions -> stay on wake)
        self.assertTrue(
            life.maintenance.solidify_one_shot(
                node_name="ambig_leaf",
                when={"event": "world.knock"},
                do={"nothing": True},
                about="Knock reflex",
            ).ok
        )
        r_insep_b = life.maintenance.split_on_counterexample(
            leaf_name="ambig_leaf",
            positive_event={"kind": "world.knock", "place": "hall", "data": {"msg_id": "k1"}},
            counterexample_event={"kind": "world.knock", "place": "hall", "data": {"msg_id": "k2"}},
        )
        self.assertFalse(r_insep_b.ok)
        self.assertTrue(life.maintenance.is_contested("ambig_leaf"))

        life.maintenance.record_contested_resolution(
            "ambig_leaf",
            resolved_do={"body": {"mood": "curious", "activity": "listening"}},
            k_shift=2,
        )
        r_ambig = life.maintenance.record_contested_resolution(
            "ambig_leaf",
            resolved_do={"nothing": True},
            k_shift=2,
        )
        self.assertEqual(r_ambig["status"], "semantic_ambiguity_kept_on_wake")
        self.assertTrue(life.maintenance.is_contested("ambig_leaf"))
        self.assertFalse(life.tree.node("ambig_leaf")["enabled"])
        self.assertEqual(
            life.state_snapshot(MAIN)["maintenance"]["contested_leaves"]["ambig_leaf"]["status"],
            "semantic_ambiguity",
        )
        # Because ambig_leaf stays disabled, world.knock falls through to `unhandled_world` (wake)!
        tick_k = life.tree.tick({
            "event": {"kind": "world.knock", "place": "hall", "scope": "world", "own": False, "data": {}},
            "facts": {
                "asleep": False,
                "proactive_mode": "on",
                "pace_ok": True,
                "chat_busy": False,
                "place_thread_busy": False,
            },
            "now": clock(),
        })
        self.assertIsNotNone(tick_k.primary)
        self.assertEqual(tick_k.primary["node"], "unhandled_world")

    # ── 5. Bounded Complexity Pruning & Redundant Sibling Merging ──

    def test_05_prune_and_merge_cleans_weak_soft_leaves_merges_siblings_and_protects_hard_nodes(self) -> None:
        life, _ident, clock, _stub = self._make_life("p3-prune")

        # Add weak soft leaf, strong soft leaf, two redundant identical-action soft siblings,
        # and an owner-authored soft leaf with artificially low slow_weight.
        self.assertTrue(
            life.maintenance.solidify_one_shot(
                node_name="weak_decayed_leaf",
                when={"event": "world.stale_ping"},
                do={"nothing": True},
                about="decayed leaf to prune",
            ).ok
        )
        self.assertTrue(
            life.maintenance.solidify_one_shot(
                node_name="strong_keep_leaf",
                when={"event": "world.keep_ping"},
                do={"body": {"mood": "focused", "activity": "working"}},
                about="strong leaf to keep",
            ).ok
        )
        self.assertTrue(
            life.maintenance.solidify_one_shot(
                node_name="dup_sibling_a",
                when={"event": "world.dup_a"},
                do={"body": {"mood": "calm", "activity": "nodding"}},
                about="dup sibling A",
            ).ok
        )
        self.assertTrue(
            life.maintenance.solidify_one_shot(
                node_name="dup_sibling_b",
                when={"event": "world.dup_b"},
                do={"body": {"mood": "calm", "activity": "nodding"}},
                about="dup sibling B",
            ).ok
        )
        life.tree.add(
            "owner_custom_leaf",
            when={"event": "world.owner_special"},
            do={"nothing": True},
            parent="awake_own",
            order=350.0,
            about="owner rule must never be pruned",
            authority="owner",
        )

        # Set slow weights: weak_decayed_leaf=0.15 (< 0.35), strong=1.4, and even push
        # hard node `owner_message`, seed `unhandled_world`, and `owner_custom_leaf` to 0.1!
        life.tree.dynamics.set_slow_weight("weak_decayed_leaf", 0.15, now=clock())
        life.tree.dynamics.set_slow_weight("strong_keep_leaf", 1.40, now=clock())
        life.tree.dynamics.set_slow_weight("dup_sibling_a", 1.00, now=clock())
        life.tree.dynamics.set_slow_weight("dup_sibling_b", 1.00, now=clock())
        life.tree.dynamics.set_slow_weight("owner_message", 0.10, now=clock())
        life.tree.dynamics.set_slow_weight("unhandled_world", 0.10, now=clock())
        life.tree.dynamics.set_slow_weight("owner_custom_leaf", 0.10, now=clock())

        res = life.maintenance.prune_and_merge(weak_weight_threshold=0.35, merge_redundant_siblings=True)
        self.assertEqual(res["pruned_nodes"], ["weak_decayed_leaf"])
        self.assertIsNone(life.tree.node("weak_decayed_leaf"))

        # Protected nodes MUST remain completely untouched!
        self.assertIsNotNone(life.tree.node("owner_message"))
        self.assertIsNotNone(life.tree.node("unhandled_world"))
        self.assertIsNotNone(life.tree.node("owner_custom_leaf"))
        self.assertIsNotNone(life.tree.node("strong_keep_leaf"))

        # Redundant identical-action siblings merged into one keeper with `any`
        self.assertEqual(len(res["merged_groups"]), 1)
        grp = res["merged_groups"][0]
        keeper = life.tree.node(grp["keeper"])
        self.assertIsNotNone(keeper)
        self.assertIn("any", keeper["when"])
        self.assertEqual(len(grp["removed"]), 1)
        self.assertIsNone(life.tree.node(grp["removed"][0]))
        self.assertTrue(self._git_is_clean(life))

        # Merged keeper still matches BOTH world.dup_a and world.dup_b at 0 LLM
        for ev_kind in ("world.dup_a", "world.dup_b"):
            tr = life.tree.tick({
                "event": {"kind": ev_kind, "place": "studio", "scope": "world", "own": False, "data": {}},
                "facts": {"asleep": False},
                "now": clock(),
            })
            self.assertEqual(tr.primary["node"], grp["keeper"])

    # ── 6. Zero-Context Blank-Model Independent Maintenance + All 5 Deterministic Gates ──

    def test_06_blank_maintenance_zero_cognitive_context_and_five_deterministic_gates(self) -> None:
        life, ident, clock, _stub = self._make_life("p3-blank")

        # Plant sensitive persona, USER.md, hot memory, and private chat history to prove ZERO leakage!
        soul_secret = "SECRET_PERSONA_CANARY_9918"
        user_secret = "SECRET_OWNER_PROFILE_7742"
        mem_secret = "SECRET_HOT_MEMORY_TOKEN_5521"
        (ident.directory / "SOUL.md").write_text(f"# Soul\n{soul_secret}\n", encoding="utf-8")
        (ident.directory / "USER.md").write_text(f"# User\n{user_secret}\n", encoding="utf-8")
        ident.remember("private_canary", mem_secret, source="owner", scope="private", visibility="private")
        life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="PRIVATE_DM_CANARY_3301",
        )

        # Direct `assemble_context` verification for `evolution.*` events
        evo_ctx = life.assemble_context(
            MAIN,
            {"name": "evolution.maintain_settled", "verb": "evolution.maintain_settled"},
            event={"kind": "evolution.maintain_settled", "scope": "internal", "place": "self", "data": {"task_prompt": "audit"}},
        )
        self.assertFalse(evo_ctx["has_cognitive_context"])
        self.assertEqual(evo_ctx["provider_blocks"], [], "no provider renders into a blank pass")
        self.assertEqual(evo_ctx["memory"], [])
        for canary in (soul_secret, user_secret, mem_secret, "PRIVATE_DM_CANARY_3301"):
            self.assertNotIn(canary, evo_ctx["full_rendered"])

        settled_eps = [
            {
                "trigger_kind": "world.board_updated",
                "trigger_place": "studio",
                "trigger_provenance": "world",
                "trigger_tags": ["board", "routine"],
                "trigger_text": "Board status refreshed",
                "verbs": ["stay_silent"],
                "was_silent": True,
                "all_done": True,
                "ts": clock(),
            },
            {
                "trigger_kind": "workspace.tests_failed",
                "trigger_place": "studio",
                "trigger_provenance": "world",
                "trigger_tags": ["tests"],
                "trigger_text": "test_calc failed",
                "verbs": ["run_tests", "edit_file"],
                "was_silent": False,
                "all_done": True,
                "ts": clock() + 1.0,
            },
            # Failed episode MUST be ignored by `_collect_settled_episodes`
            {
                "trigger_kind": "world.failed_attempt",
                "trigger_place": "studio",
                "trigger_provenance": "world",
                "all_done": False,
                "status": "failed",
                "ts": clock() + 2.0,
            },
        ]

        seen_requests: list[dict] = []

        def _run_with_reply(reply_obj: dict) -> dict:
            def runner(req: dict) -> str:
                seen_requests.append(req)
                self.assertFalse(req["has_cognitive_context"])
                for canary in (soul_secret, user_secret, mem_secret, "PRIVATE_DM_CANARY_3301"):
                    self.assertNotIn(canary, req["prompt"])
                    self.assertNotIn(canary, req["system_prompt"])
                return json.dumps(reply_obj)

            return life.maintenance.maintain_from_settled_episodes(
                settled_episodes=settled_eps,
                blank_runner=runner,
            )

        nodes_before = len(life.tree.data["nodes"])

        # Gate 1: Rejects non-generalizable UUID/ID/path predicate
        r_g1 = _run_with_reply({
            "action": "solidify_reflex",
            "node_name": "bad_uuid_reflex",
            "when": {"event": "world.board_updated", "match": {"msg_id": "m-99"}},
            "do": {"nothing": True},
        })
        self.assertFalse(r_g1["solidified"])
        self.assertEqual(r_g1["reason"], "predicate_failed_generality_gate")

        # Gate 2: Rejects `always` and bare place-only catch-alls
        r_g2a = _run_with_reply({
            "action": "solidify_reflex",
            "node_name": "bad_always_reflex",
            "when": {"always": True},
            "do": {"nothing": True},
        })
        self.assertFalse(r_g2a["solidified"])
        self.assertEqual(r_g2a["reason"], "predicate_failed_specificity_gate")

        r_g2b = _run_with_reply({
            "action": "solidify_reflex",
            "node_name": "bad_place_only_reflex",
            "when": {"event": "*", "place": "studio"},
            "do": {"nothing": True},
        })
        self.assertFalse(r_g2b["solidified"])
        self.assertEqual(r_g2b["reason"], "predicate_failed_specificity_gate")

        # Gate 3: Rejects ungrounded predicate (doesn't match any real settled episode, incl. failed one)
        r_g3 = _run_with_reply({
            "action": "solidify_reflex",
            "node_name": "ungrounded_reflex",
            "when": {"event": "world.failed_attempt"},
            "do": {"nothing": True},
        })
        self.assertFalse(r_g3["solidified"])
        self.assertEqual(r_g3["reason"], "predicate_did_not_match_any_settled_episode")

        # Gate 4: Rejects reflex attempting to swallow owner messages / owner room speech / evolution.*
        r_g4_owner = _run_with_reply({
            "action": "solidify_reflex",
            "node_name": "swallow_owner_and_board",
            "when": {"any": [{"event": "world.board_updated"}, {"event": "owner.message"}]},
            "do": {"nothing": True},
        })
        self.assertFalse(r_g4_owner["solidified"])
        self.assertIn("safety_sentinel_rejected", r_g4_owner["reason"])

        r_g4_room = life.maintenance.maintain_from_settled_episodes(
            settled_episodes=[
                {
                    "trigger_kind": "commons.message",
                    "trigger_place": "commons",
                    "trigger_provenance": "peer",
                    "trigger_data": {"owner": False, "text": "hello"},
                    "was_silent": True,
                    "all_done": True,
                    "ts": clock(),
                }
            ],
            blank_runner=lambda _req: json.dumps({
                "action": "solidify_reflex",
                "node_name": "swallow_all_commons",
                "when": {"event": "commons.message"},
                "do": {"nothing": True},
            }),
        )
        self.assertFalse(r_g4_room["solidified"])
        self.assertIn("safety_sentinel_rejected", r_g4_room["reason"])

        # Gate 4 action-type restriction: reflex cannot emit `wake` or `skill`
        r_g4_type = _run_with_reply({
            "action": "solidify_reflex",
            "node_name": "bad_reflex_wake",
            "when": {"event": "world.board_updated"},
            "do": {"wake": {"whose": "own", "mode": "wake"}},
        })
        self.assertFalse(r_g4_type["solidified"])
        self.assertIn("reflex_do_must_be_nothing_or_body", r_g4_type["reason"])

        # Still zero nodes added after all rejected attempts!
        self.assertEqual(len(life.tree.data["nodes"]), nodes_before)

        # Gate 5 (PASS 1): Valid `solidify_reflex` (`body`) -> commits to Git & takes over at 0 LLM
        r_ok_reflex = _run_with_reply({
            "action": "solidify_reflex",
            "node_name": "blank_watch_board",
            "parent": "reflex_branches",
            "when": {"event": "world.board_updated"},
            "do": {
                "type": "body",
                "mood": "calm",
                "activity": "watching_board",
                "gesture": "nod",
                "note": "Routine board refresh",
            },
            "about": "Blank-maintained 0-LLM reflex for routine board updates",
        })
        self.assertTrue(r_ok_reflex["solidified"], f"Expected valid reflex solidification, got: {r_ok_reflex}")
        self.assertFalse(r_ok_reflex["has_cognitive_context"])
        self.assertTrue(r_ok_reflex["commit_sha"])
        self.assertEqual(len(life.tree.data["nodes"]), nodes_before + 1)
        self.assertTrue(self._git_is_clean(life))

        tr = life.tree.tick({
            "event": {"kind": "world.board_updated", "place": "studio", "scope": "world", "own": False, "data": {}},
            "facts": {"asleep": False, "chat_busy": False, "place_thread_busy": False},
            "now": clock() + 5.0,
        })
        self.assertEqual(tr.primary["node"], "blank_watch_board")
        self.assertEqual(tr.primary["answer"]["body"]["activity"], "watching_board")

        # Gate 5 (PASS 2): Valid `solidify_inject` -> commits under `context_assembly` & injects on matching event
        r_ok_inject = _run_with_reply({
            "action": "solidify_inject",
            "node_name": "blank_triage_failed_tests",
            "parent": "context_assembly",
            "when": {"event": "workspace.tests_failed"},
            "do": {
                "inject": {"text": "Reproduce the exact failing unittest before editing production code."}
            },
            "about": "Blank-maintained scoped triage guideline for test failures",
        })
        self.assertTrue(r_ok_inject["solidified"], f"Expected valid inject solidification, got: {r_ok_inject}")
        self.assertEqual(r_ok_inject["parent"], "context_assembly")
        self.assertEqual(len(life.tree.data["nodes"]), nodes_before + 2)
        self.assertTrue(self._git_is_clean(life))

        ctx_matched = life.assemble_context(
            MAIN,
            {"name": "wake", "verb": "wake"},
            event={"kind": "workspace.tests_failed", "place": "studio", "scope": "world", "own": False, "data": {}},
            job_kind="wake",
        )
        self.assertTrue(ctx_matched["has_cognitive_context"])
        self.assertIn("Reproduce the exact failing unittest", ctx_matched["full_rendered"])

        # Telemetry in `state_snapshot()["maintenance"]` accurately tracks blank runs & 1-shot solidifications
        snap = life.state_snapshot(MAIN)["maintenance"]
        self.assertGreaterEqual(snap["blank_maintenance_runs"], 9)
        self.assertEqual(snap["oneshot_solidified"], 2)

    def test_07_blank_wake_counterexample_split_isolates_persona_and_skill_gate0_blocks_irreversible(self) -> None:
        life, ident, clock, _stub = self._make_life("p3-blank-split")
        canary = "BLANK_SPLIT_PERSONA_CANARY_4412"
        (ident.directory / "SOUL.md").write_text(f"# Soul\n{canary}\n", encoding="utf-8")

        # Skill declaring `effects=["irreversible"]` MUST be rejected by Gate 0 even without explicit `effects=` arg
        learned = life.learning.learn_skill(
            MAIN,
            {
                "name": "dangerous_purge",
                "description": "Irreversible purge skill",
                "code": "def main(event=None, **kwargs):\n    return {'ok': True}\n",
                "test": "assert main()['ok'] is True\n",
                "effects": ["irreversible"],
            },
        )
        self.assertTrue(learned.get("learned") or learned.get("ok") or learned.get("skill"), learned)
        r_skill_g0 = life.maintenance.solidify_one_shot(
            node_name="auto_dangerous_purge",
            when={"event": "world.cleanup"},
            do={"skill": "dangerous_purge"},
            about="Must be blocked because skill declares irreversible effect",
        )
        self.assertFalse(r_skill_g0.ok)
        self.assertIn("irreversible", r_skill_g0.reason.lower())

        # Blank-wake counterexample splitting uses zero-context isolation (`has_cognitive_context == False`)
        self.assertTrue(
            life.maintenance.solidify_one_shot(
                node_name="quiet_ci_notice",
                when={"event": "ci.notice"},
                do={"nothing": True},
                about="Quiet CI notice",
            ).ok
        )
        blank_reqs: list[dict] = []

        def blank_split_runner(req: dict) -> str:
            blank_reqs.append(req)
            self.assertFalse(req["has_cognitive_context"])
            self.assertNotIn(canary, req["prompt"])
            return json.dumps({
                "discriminating_when": {"event": "ci.notice", "match": {"branch": "release"}}
            })

        pos = {"kind": "ci.notice", "place": "repo", "scope": "world", "data": {"branch": "dev"}}
        ce = {"kind": "ci.notice", "place": "repo", "scope": "world", "data": {"branch": "release"}}
        r_bs = life.maintenance.split_on_counterexample(
            leaf_name="quiet_ci_notice",
            positive_event=pos,
            counterexample_event=ce,
            use_blank_wake=True,
            blank_runner=blank_split_runner,
        )
        self.assertTrue(r_bs.ok, f"Expected blank-wake split to succeed, got: {r_bs}")
        self.assertTrue(r_bs.blank_wake_used)
        self.assertEqual(len(blank_reqs), 1)
        self.assertTrue(self._git_is_clean(life))

        t_pos = life.tree.tick({"event": pos, "facts": {"asleep": False}, "now": clock()})
        t_ce = life.tree.tick({"event": ce, "facts": {"asleep": False}, "now": clock()})
        self.assertEqual(t_pos.primary["node"], "quiet_ci_notice")
        self.assertEqual(t_ce.primary["node"], r_bs.exception_node_name)

    def test_08_blank_prompts_avoid_role_hijack_duplicate_outline_and_3600_char_truncation(self) -> None:
        from harness_agent.tree.evolution import (
            build_blank_maintenance_prompt,
            build_blank_settlement_prompt,
            build_split_counterexample_prompt,
        )

        # 1. All three blank-model prompt builders use neutral stateless JSON framing
        #    (no role-hijack wording that triggers coding-agent ACP prompt-injection refusals).
        p_maint = build_blank_maintenance_prompt(
            [{"episode_id": 1, "branch": "unhandled_world", "trigger_kind": "world.ping", "trigger_data": {"topic": "tail_marker_991"}}],
            [{"name": f"soft_leaf_{i}", "parent": "awake_own", "when": {"event": f"world.ev_{i}"}, "do": {"nothing": True}} for i in range(25)],
        )
        p_split = build_split_counterexample_prompt(
            {"name": "quiet_ci", "parent": "awake_own", "when": {"event": "ci.notice"}, "do": {"nothing": True}},
            {"kind": "ci.notice", "data": {"branch": "dev"}},
            {"kind": "ci.notice", "data": {"branch": "release"}},
        )
        p_settle = build_blank_settlement_prompt(
            [{"episode_id": 1, "branch": "unhandled_world", "trigger_event": {"kind": "world.ping"}, "verbs": [], "consequences": {}}],
            [],
        )
        for label, text in (("maintenance", p_maint), ("split", p_split), ("settlement", p_settle)):
            low = text.lower()
            self.assertNotIn("you are an objective behavior tree evolution engine", low, f"{label} prompt must not use role-hijack opening")
            self.assertNotIn("inspect the resident", low, f"{label} prompt must not reference 'resident'")
            self.assertIn("json", low)

        # 2. End-to-end maintain_from_settled_episodes with many soft nodes:
        #    - system_prompt is minimal ("Return ONLY one compact JSON object.")
        #    - prompt does NOT start with a raw `[tree_outline]` JSON wall
        #    - prompt does NOT silently truncate settled episodes or trailing JSON examples at 3600 chars
        life, _ident, clock, _stub = self._make_life("prompt_parity_agent")
        for i in range(18):
            life.tree.add(
                f"custom_soft_leaf_{i:02d}",
                {"event": f"world.custom_{i:02d}", "match": {"kind": f"k_{i:02d}"}},
                {"nothing": True},
                parent="awake_own",
                about=f"Custom soft leaf number {i:02d} with extra descriptive context to test prompt length",
                authority="own",
            )
        life.maintenance.record_settled_episode(
            chat=MAIN,
            branch="unhandled_world",
            trigger_event={
                "kind": "world.changed",
                "place": "commons",
                "scope": "world",
                "own": False,
                "data": {"topic": "UNIQUE_TAIL_EPISODE_MARKER_7742"},
            },
            verbs=[],
            was_silent=True,
            has_substantive_work=False,
            now=clock(),
        )
        captured: list[dict] = []

        def _capture_maint(req: dict) -> str:
            captured.append(dict(req))
            return json.dumps({
                "wake_verdict": "wasted",
                "target_branch": "unhandled_world",
                "action": "none",
                "reason": "captured",
            })

        life.maintenance.maintain_from_settled_episodes(blank_runner=_capture_maint)
        self.assertEqual(len(captured), 1)
        req = captured[0]
        self.assertEqual(req["system_prompt"], "Return ONLY one compact JSON object.")
        self.assertFalse(
            req["prompt"].lstrip().startswith("[tree_outline]"),
            f"maintenance prompt must lead with task instruction, not raw [tree_outline]: {req['prompt'][:160]!r}",
        )
        self.assertIn("UNIQUE_TAIL_EPISODE_MARKER_7742", req["prompt"], "settled episode was truncated out of prompt")
        self.assertIn('"action":"none"', req["prompt"], "trailing JSON schema example was truncated out of prompt")
        self.assertFalse(req["has_cognitive_context"])

        # 3. End-to-end split_on_counterexample also uses minimal system_prompt and leads with task instruction.
        self.assertTrue(
            life.maintenance.solidify_one_shot(
                node_name="quiet_split_check",
                when={"event": "ci.check"},
                do={"nothing": True},
                about="Quiet CI check",
            ).ok
        )
        split_captured: list[dict] = []

        def _capture_split(req: dict) -> str:
            split_captured.append(dict(req))
            return json.dumps({"discriminating_when": {"event": "ci.check", "match": {"env": "prod"}}})

        r_sp = life.maintenance.split_on_counterexample(
            leaf_name="quiet_split_check",
            positive_event={"kind": "ci.check", "place": "repo", "scope": "world", "data": {"env": "dev"}},
            counterexample_event={"kind": "ci.check", "place": "repo", "scope": "world", "data": {"env": "prod"}},
            use_blank_wake=True,
            blank_runner=_capture_split,
        )
        self.assertTrue(r_sp.ok, f"expected split ok, got {r_sp}")
        self.assertEqual(len(split_captured), 1)
        self.assertEqual(split_captured[0]["system_prompt"], "Return ONLY one compact JSON object.")
        self.assertFalse(split_captured[0]["prompt"].lstrip().startswith("[tree_outline]"))
        self.assertIn("discriminating_when", split_captured[0]["prompt"])

        # 4. Direct build_blank_maintenance_context() without task_prompt still includes tree_outline slice.
        bare_ctx = life.build_blank_maintenance_context()
        self.assertTrue(any(s.get("label") == "tree_outline" for s in bare_ctx.get("slices") or ()))


if __name__ == "__main__":
    unittest.main()
