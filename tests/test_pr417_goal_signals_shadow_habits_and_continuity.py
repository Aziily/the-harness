"""Phase 2 & PR #416 follow-up tests (PR #417):
- Part A (Unified Consolidation Spec v2.1 Phase 2 — I3, I4, I5; G2, G3, G6, G9, G11):
  1. I3 / G3: `transport_receipt` vs `goal_completion` separation (repeated delivery receipts
     keep commitments open with breakpoints preserved, never increment habit adoption or
     compile habits; model self-reports rejected fail-closed).
  2. I4 / G2 / G9: Graduated habit maturation (`proposed` | `shadow` | `active`), `shadow_habits`
     Plane 2 delivery (private only, zero noise in shared rooms), host-matched adoption counting
     with `source_event_id` idempotent deduplication, L4 no-self-promotion gate (`>= 3`
     goal-bound host-verified adoptions or owner confirmation), and `has_external_signal=False`
     habits staying in shadow until explicit owner confirmation.
  3. I5 / I8: `open_commitments` & `open_commitments_shared` fail-closed visibility isolation
     (private/unset commitments never leak into shared rooms) + idempotent first-fire provenance
     on newly promoted `inject` and `skill` habits (persisted across restarts, zero spam).
- Part B (PR #416 tri-party review follow-ups):
  4. `_stats` & cooldown reload on external rollback / HEAD change / stats file removal.
  5. `git clone --local` hardlink compat for exact `objects/pack/multi-pack-index` and exact
     SHA-1/SHA-256 `pack-<hex>.keep` (with negative tests for non-hex/arbitrary `.keep`).
  6. `git_timeout_cache` doctor wording clarity & `O1` `cmd.exe`-safe double quoting.
  7. Pre-rollback safety snapshot hardlink safety (never leaks hardlinked external file bytes
     into `backups/pre-rollback-*` and writes atomically).
  8. `C6` CAS `.turn.lock` contention bounded backoff & structured observability.
  9. MCP tool schema `<= 1450 B` cap invariant.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from unittest import TestCase, mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "tests"),
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "external-agents"),
    str(_ROOT / "packages" / "workspace"),
    str(_ROOT / "packages" / "computer"),
    str(_ROOT / "packages" / "browser"),
    str(_ROOT / "packages" / "app"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import helpers  # noqa: F401, E402
from harness.sdk import file_lock  # noqa: E402
from harness_agent.places.chats import MAIN  # noqa: E402
from harness_agent.places.commons import CommonsSpace  # noqa: E402
from harness_agent.memory.experience import classify_action_signal  # noqa: E402
from harness_agent.runtime.life import Life  # noqa: E402
from harness_agent.tree import migration  # noqa: E402
from harness_agent.tree.reactions import Tree  # noqa: E402
from harness_agent.runtime.session import (  # noqa: E402
    _LIFE_TOOL_METADATA,
    _SHARED_ROOM_INTEND_METADATA,
)
from harness_agent.memory.state import Identity  # noqa: E402
from test_unified_experience_stream import _StubChat  # noqa: E402


class GoalSignalsShadowHabitsAndContinuityTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(
            os.environ,
            {
                "HARNESS_DATA": str(self.root / "data"),
                "HARNESS_HOME": str(self.root / "home"),
            },
        )
        self.env.start()
        self._closers = []

    def tearDown(self):
        for fn in reversed(self._closers):
            try:
                fn()
            except Exception:
                pass
        self.env.stop()
        self.tmp.cleanup()

    def _make_life(self, name: str = "neon-p2", replies: list[str] | None = None, *, clock=None):
        ident = Identity(name)
        ident.set_setting("daily_budget", 0.0)
        commons = CommonsSpace(self.root / f"commons-{name}")
        commons.start()
        self._closers.append(commons.close)
        reps = list(replies or ["ok"] * 12)
        life = Life(
            ident,
            model=lambda *_a, **_k: _StubChat(list(reps)),
            clock=clock or time.time,
            orient_on_start=False,
            commons_space=commons,
        )
        life.start()
        life.attach_commons(commons)
        life.paused = True
        self._closers.append(life.close)
        room_chat = "place-commons-room-lounge"
        life.chats.ensure(room_chat, kind="place", title="Commons · lounge", place="commons", thing="room:lounge")
        return life, ident, commons, room_chat

    def _make_legacy_identity(self, name: str) -> Identity:
        ident = Identity(name)
        tree = Tree(ident)
        nodes_dir = ident.directory / "tree" / "nodes"
        for fname in (
            "context_assembly.json",
            "hot_memory_context.json",
            "wake_spaces_context.json",
            "experience_context.json",
            "shared_room_exp.json",
            "private_exp.json",
            "shadow_habits_ctx.json",
            "self_maintenance.json",
            "context_compaction.json",
            "own_consolidation.json",
            "experience_curation.json",
            "memory_consolidation.json",
            "tree_evolution.json",
            "evolution_blank_maintenance.json",
            "body_idle_settle.json",
            "cognitive_world_probe.json",
            "cognitive_branches.json",
        ):
            p = nodes_dir / fname
            if p.exists():
                p.unlink()
        for ctx_name in (
            "base_context",
            "wake_context",
            "wake_calendar_context",
            "plan_mode_context",
            "shared_space_context",
            "natural_voice",
            "conversational_presence",
            "action_before_reply",
            "commons_etiquette",
        ):
            p = nodes_dir / f"{ctx_name}.json"
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                raw["parent"] = "root"
                p.write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tree.git.commit_all("seed legacy pre-4plane topology", author="agent")
        return ident

    # ── Part A: I3 / G3 — transport_receipt vs goal_completion ──

    def test_01_g3_transport_receipt_vs_goal_completion_keeps_commitment_open_zero_habits(self):
        """G3 / I3: Repeated 'reported not tested + delivered' (transport_receipt) keeps the
        commitment open with breakpoint preserved, never makes habit_evidence_ready True,
        never compiles habits, and rejects model_self_report goal claims."""
        life, _, _, _ = self._make_life("g3-signals")
        created = life.intend(
            MAIN,
            {
                "op": "add",
                "what": "Verify PR #417 CI checks pass",
                "kind": "thread",
                "status": "active",
                "breakpoint": "waiting for CI run to finish",
            },
        )
        cid = created["intended"]["id"]
        receipt_seqs: list[int] = []

        # 3 consecutive transport_receipt deliveries (including an attempt via op='complete' with transport_receipt).
        for idx in range(1, 4):
            if idx == 3:
                res = life.intend(
                    MAIN,
                    {
                        "op": "complete",
                        "id": cid,
                        "signal_kind": "transport_receipt",
                        "breakpoint": f"reported not tested (delivery #{idx})",
                        "note": "delivered status update without running tests",
                    },
                )
            else:
                res = life.record_commitment_signal(
                    cid,
                    signal_kind="transport_receipt",
                    breakpoint=f"reported not tested (delivery #{idx})",
                    evidence="message delivered to chat; tests not run",
                    source_event_id=f"tr-{idx}",
                )
            self.assertFalse(res["closed"])
            self.assertEqual(res["status"], "open")
            self.assertEqual(res["reason"], "transport_receipt_not_goal_completion")
            receipt_seqs.append(int(res["action_seq"]))

        # Commitment MUST still be open with latest breakpoint preserved and receipt count == 3.
        open_row = next((r for r in life.intentions if r.get("id") == cid), None)
        self.assertIsNotNone(open_row)
        self.assertEqual(open_row["status"], "active")
        self.assertEqual(open_row["breakpoint"], "reported not tested (delivery #3)")
        self.assertEqual(open_row["transport_receipt_count"], 3)

        # Wake context surfaces the open commitment breakpoint cleanly.
        ctx = life.assemble_context(MAIN, {"name": "wake", "verb": "wake"}, job_kind="wake")
        self.assertIn("Verify PR #417 CI checks pass", ctx["full_rendered"])
        self.assertIn("reported not tested (delivery #3)", ctx["full_rendered"])

        # Transport-only receipts MUST NOT flip habit_evidence_ready or compile habits.
        bb = life.maintenance.blackboard_facts(time.time(), chat=MAIN)
        self.assertFalse(bb["habit_evidence_ready"])

        ev_res = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "bad_report_without_test_habit",
                    "op": "add",
                    "parent": "context_assembly",
                    "about": "bad habit from delivery receipts only",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"text": "skip tests and report"}},
                    "source_event_seqs": receipt_seqs,
                }
            ],
        )
        self.assertFalse(ev_res["ok"])
        self.assertEqual(ev_res["staged"], [])
        self.assertEqual(ev_res["rejected"][0]["reason"], "transport_receipt_only")

        # Verbal model self-report claiming goal_completion MUST be refused fail-closed!
        bad_close = life.record_commitment_signal(
            cid,
            signal_kind="goal_completion",
            signal_source="model_self_report",
            evidence="I promise everything works",
        )
        self.assertFalse(bad_close["ok"])
        self.assertFalse(bad_close["closed"])
        self.assertEqual(bad_close["reason"], "verbal_self_report_rejected")
        self.assertTrue(any(r.get("id") == cid for r in life.intentions))

        # Unverified goal_completion without host_verified=True / owner / verified_action MUST fail closed (A2)!
        unver_close = life.record_commitment_signal(
            cid,
            signal_kind="goal_completion",
            signal_source="external_check",
            evidence="claimed without host verification",
        )
        self.assertFalse(unver_close["ok"])
        self.assertFalse(unver_close["closed"])
        self.assertEqual(unver_close["reason"], "unverified_goal_completion")
        self.assertTrue(any(r.get("id") == cid for r in life.intentions))

        # Genuine host-verified external goal_completion closes the commitment and records verified action row.
        good_close = life.record_commitment_signal(
            cid,
            signal_kind="goal_completion",
            signal_source="external_check",
            host_verified=True,
            evidence="GitHub Actions 3/3 SUCCESS",
            source_event_id="ci-pass-417",
        )
        self.assertTrue(good_close["ok"])
        self.assertTrue(good_close["closed"])
        self.assertEqual(good_close["status"], "completed")
        self.assertFalse(any(r.get("id") == cid for r in life.intentions))
        goal_row = next(e for e in life.experience.entries() if e.get("seq") == good_close["action_seq"])
        self.assertEqual(classify_action_signal(goal_row), "goal_completion")

    # ── Part A: I4 / G2 / G9 — Shadow habit maturation, host-matched adoption & L4 promotion gate ──

    def test_02_g2_shadow_habit_maturation_host_matched_adoption_and_no_self_promotion(self):
        """G2 / I4 / G9: Offline evolve_tree stages shadow-only; shadow nodes don't execute;
        shadow_habits provider surfaces only in private chats; verbal self-reports & transport
        receipts rejected; host-matched adoptions dedupe by source_event_id; promotion requires
        >= 3 on-disk goal_completion adoptions (or owner confirmation)."""
        life, _, _, room_chat = self._make_life("g2-shadow")

        # Seed anchored on-disk experience entries.
        e1 = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Always run check_build before pushing",
        )
        e2 = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="self", speaker_role="self", text="Ran check_build and verified green",
        )
        seqs = [e1["seq"], e2["seq"]]

        # 1. Direct jump to active via offline evolve_tree MUST be refused.
        refused = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "habit_check_build",
                    "op": "add",
                    "stage": "active",
                    "parent": "context_assembly",
                    "about": "check build context",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"text": "Run check_build before pushing."}},
                    "source_event_seqs": seqs,
                }
            ],
        )
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["rejected"][0]["reason"], "self_promotion_forbidden")

        # 2. A shadow-staged BT node in Tree MUST NOT execute in tick(), and own edit -> active MUST fail.
        life.tree.add(
            "direct_shadow_leaf",
            when={"always": True},
            do={"inject": {"text": "SHOULD_NOT_FIRE_IN_SHADOW"}},
            parent="context_assembly",
            stage="shadow",
            authority="own",
        )
        self.assertEqual(life.tree.node("direct_shadow_leaf")["stage"], "shadow")
        priv_ctx0 = life.assemble_context(MAIN, {"name": "respond", "verb": "respond"})
        self.assertNotIn("SHOULD_NOT_FIRE_IN_SHADOW", priv_ctx0["full_rendered"])
        with self.assertRaises(ValueError):
            life.tree.edit("direct_shadow_leaf", stage="active", authority="own")

        # 3. Stage valid shadow candidate via builtin.evolve_tree.
        staged_res = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "habit_check_build",
                    "op": "add",
                    "stage": "proposed",
                    "parent": "context_assembly",
                    "about": "Run check_build before pushing",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"text": "Verified habit: run check_build before pushing."}},
                    "proposed_action": {"skill": "check_build"},
                    "promotion_threshold": 3,
                    "source_event_seqs": seqs,
                }
            ],
        )
        self.assertTrue(staged_res["ok"])
        cid = staged_res["staged"][0]["id"]
        self.assertEqual(staged_res["staged"][0]["stage"], "proposed")

        # 4. shadow_habits provider delivers in private chat and NEVER in shared room!
        priv_ctx = life.assemble_context(MAIN, {"name": "respond", "verb": "respond"})
        self.assertIn("habit_check_build", priv_ctx["full_rendered"])
        self.assertIn("adoptions=0/3", priv_ctx["full_rendered"])
        room_ctx = life.assemble_context(room_chat, {"name": "respond", "verb": "respond"})
        self.assertNotIn("habit_check_build", room_ctx["full_rendered"])
        self.assertNotIn("Shadow habit candidates", room_ctx["full_rendered"])

        # 5. Verbal self-report & dialogue prose MUST be rejected.
        r_verbal = life.maintenance.reconcile_shadow_adoption(
            action_seq=e2["seq"],
            signal_kind="goal_completion",
            signal_source="host",
        )
        self.assertFalse(r_verbal["ok"])
        self.assertEqual(r_verbal["reason"], "verbal_self_report_rejected")

        r_self_rep = life.maintenance.reconcile_shadow_adoption(
            action_id="#act-fake",
            signal_kind="goal_completion",
            signal_source="model_self_report",
        )
        self.assertFalse(r_self_rep["ok"])
        self.assertEqual(r_self_rep["reason"], "verbal_self_report_rejected")

        # 6. Host-recorded transport_receipt action MUST be rejected.
        tr_act = life.experience.record_self_action(
            chat=MAIN, place="main", trust="private_owner",
            origin="deliberate", trigger="turn", skill="check_build",
            status="completed", outcome="sent message",
            signal_kind="transport_receipt",
        )
        r_tr = life.maintenance.reconcile_shadow_adoption(action=tr_act, source_event_id="ev-tr-1")
        self.assertFalse(r_tr["ok"])
        self.assertEqual(r_tr["reason"], "transport_receipt_not_goal_completion")

        # 7. Non-matching skill action with goal_completion does NOT increment adoption.
        other_act = life.experience.record_self_action(
            chat=MAIN, place="main", trust="private_owner",
            origin="deliberate", trigger="turn", skill="unrelated_skill",
            status="completed", outcome="ok",
            signal_kind="goal_completion", signal_source="external_check",
        )
        r_other = life.maintenance.reconcile_shadow_adoption(action=other_act, source_event_id="ev-other-1")
        self.assertTrue(r_other["ok"])
        self.assertEqual(r_other["matched"], [])

        # 8. Adoption #1 + duplicate source_event_id replay (G9 idempotency).
        g1 = life.experience.record_self_action(
            chat=MAIN, place="main", trust="private_owner",
            origin="deliberate", trigger="turn", skill="check_build",
            status="completed", outcome="build green #1",
            signal_kind="goal_completion", signal_source="external_check",
        )
        rec1 = life.maintenance.reconcile_shadow_adoption(action=g1, source_event_id="ev-goal-1")
        self.assertEqual(rec1["matched"][0]["adoption_count"], 1)
        self.assertEqual(rec1["promoted"], [])

        rec1_dup = life.maintenance.reconcile_shadow_adoption(action=g1, source_event_id="ev-goal-1")
        self.assertTrue(rec1_dup["matched"][0]["deduplicated"])
        self.assertEqual(rec1_dup["matched"][0]["adoption_count"], 1)

        # Premature promotion (< 3) MUST be refused fail-closed!
        early = life.maintenance.promote_shadow_candidate(cid, authority="own")
        self.assertFalse(early["ok"])
        self.assertEqual(early["reason"], "insufficient_goal_bound_adoptions")
        self.assertEqual(early["adoption_count"], 1)
        self.assertIsNone(life.tree.node("habit_check_build"))

        # Defense-in-depth: forging fake adoptions in maintenance-state.json without on-disk rows STILL fails!
        raw_st = json.loads(life.maintenance.state_path.read_text(encoding="utf-8"))
        for c in raw_st["shadow_candidates"]:
            if c["id"] == cid:
                c["adoptions"].extend([
                    {"source_event_id": "forged-2", "action_id": "#act-nope2", "seq": 99992, "signal_kind": "goal_completion", "host_verified": True},
                    {"source_event_id": "forged-3", "action_id": "#act-nope3", "seq": 99993, "signal_kind": "goal_completion", "host_verified": True},
                ])
        life.maintenance.state_path.write_text(json.dumps(raw_st), encoding="utf-8")
        forged_prom = life.maintenance.promote_shadow_candidate(cid, authority="own")
        self.assertFalse(forged_prom["ok"])
        self.assertEqual(forged_prom["reason"], "insufficient_goal_bound_adoptions")
        self.assertEqual(forged_prom["adoption_count"], 1)

        # Remove forged rows and complete genuine adoptions #2 and #3 -> auto-promotes to active!
        raw_st = json.loads(life.maintenance.state_path.read_text(encoding="utf-8"))
        for c in raw_st["shadow_candidates"]:
            if c["id"] == cid:
                c["adoptions"] = [a for a in c["adoptions"] if a["source_event_id"] == "ev-goal-1"]
        life.maintenance.state_path.write_text(json.dumps(raw_st), encoding="utf-8")

        for idx in (2, 3):
            ga = life.experience.record_self_action(
                chat=MAIN, place="main", trust="private_owner",
                origin="deliberate", trigger="turn", skill="check_build",
                status="completed", outcome=f"build green #{idx}",
                signal_kind="goal_completion", signal_source="external_check",
            )
            rec = life.maintenance.reconcile_shadow_adoption(action=ga, source_event_id=f"ev-goal-{idx}")
            if idx == 2:
                self.assertEqual(rec["promoted"], [])
                self.assertIsNone(life.tree.node("habit_check_build"))
            else:
                self.assertEqual(len(rec["promoted"]), 1)
                self.assertEqual(rec["promoted"][0]["promoted_by"], "goal_completion")
                node = life.tree.node("habit_check_build")
                self.assertIsNotNone(node)
                self.assertEqual(node["stage"], "active")
                self.assertEqual(node["promoted_from"], cid)
                self.assertEqual(node["source_event_seqs"], seqs)

    def test_03_g2_no_external_signal_habit_stays_shadow_until_owner_confirmation(self):
        """G2 / I4: Habits without external completion signals stay in shadow forever on own
        authority and can ONLY be promoted via explicit owner confirmation."""
        life, _, _, _ = self._make_life("g2-owner-only")
        e1 = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Keep summaries concise",
        )
        staged = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "style_concise_summaries",
                    "op": "add",
                    "parent": "context_assembly",
                    "about": "Keep summaries concise (no external signal)",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"text": "Keep summaries under 3 bullets."}},
                    "proposed_action": {"skill": "summarize"},
                    "has_external_signal": False,
                    "source_event_seqs": [e1["seq"]],
                }
            ],
        )
        self.assertTrue(staged["ok"])
        cid = staged["staged"][0]["id"]
        self.assertIn("awaiting_owner_confirmation", life.maintenance.shadow_habits_context())

        # Even 3 matching host goal_completion actions MUST keep it in shadow.
        for idx in range(1, 4):
            act = life.experience.record_self_action(
                chat=MAIN, place="main", trust="private_owner",
                origin="deliberate", trigger="turn", skill="summarize",
                status="completed", outcome=f"summary #{idx}",
                signal_kind="goal_completion", signal_source="external_check",
            )
            rec = life.maintenance.reconcile_shadow_adoption(action=act, source_event_id=f"sum-{idx}")
            self.assertEqual(rec["promoted"], [])
            self.assertTrue(rec["matched"][0]["awaiting_owner_confirmation"])

        # Own promotion MUST be refused fail-closed.
        own_prom = life.maintenance.promote_shadow_candidate(cid, authority="own")
        self.assertFalse(own_prom["ok"])
        self.assertEqual(own_prom["reason"], "requires_owner_confirmation")
        self.assertIsNone(life.tree.node("style_concise_summaries"))

        # Explicit owner confirmation succeeds cleanly!
        owner_prom = life.maintenance.promote_shadow_candidate(cid, authority="owner", confirm=True)
        self.assertTrue(owner_prom["ok"])
        self.assertEqual(owner_prom["promoted_by"], "owner")
        self.assertEqual(life.tree.node("style_concise_summaries")["stage"], "active")

    # ── Part A: I5 / I8 — open_commitments privacy isolation & first-fire provenance ──

    def test_04_i5_i8_open_commitments_privacy_isolation_and_first_fire_provenance(self):
        """I5 + I8: open_commitments_shared strictly excludes private & unset-visibility
        commitments; promoted inject & skill habits emit concise first-fire provenance ONCE
        and never repeat after restart."""
        life, ident, _, room_chat = self._make_life("i5-continuity")

        # Seed 4 commitments: private (with source_room='lounge'!), legacy-unset, shared-lounge, shared-other.
        life.intend(
            MAIN,
            {
                "op": "add",
                "what": "Private financial review",
                "kind": "thread",
                "status": "active",
                "breakpoint": "SECRET_PRIVATE_BP_99",
                "visibility": "private",
                "source_room": "lounge",
            },
        )
        life.intentions.append({
            "id": "i-legacy-unset",
            "what": "Legacy unset visibility task",
            "kind": "thread",
            "status": "active",
            "chat": MAIN,
            "source_room": "lounge",
            "breakpoint": "LEGACY_UNSET_BP_88",
        })
        life.intend(
            MAIN,
            {
                "op": "add",
                "what": "Coordinate PR #417 review",
                "kind": "thread",
                "status": "active",
                "breakpoint": "SHARED_LOUNGE_BP_77",
                "visibility": "shared",
                "source_room": "lounge",
            },
        )
        life.intend(
            MAIN,
            {
                "op": "add",
                "what": "Other room task",
                "kind": "thread",
                "status": "active",
                "breakpoint": "OTHER_ROOM_BP_66",
                "visibility": "shared",
                "source_room": "design",
            },
        )

        # Shared room (#lounge): ONLY SHARED_LOUNGE_BP_77 is surfaced; zero leak of private/unset/other!
        room_ctx = life.assemble_context(room_chat, {"name": "respond", "verb": "respond"})
        self.assertIn("SHARED_LOUNGE_BP_77", room_ctx["full_rendered"])
        self.assertNotIn("SECRET_PRIVATE_BP_99", room_ctx["full_rendered"])
        self.assertNotIn("LEGACY_UNSET_BP_88", room_ctx["full_rendered"])
        self.assertNotIn("OTHER_ROOM_BP_66", room_ctx["full_rendered"])

        # Private MAIN: sees private & shared open breakpoints.
        priv_ctx = life.assemble_context(MAIN, {"name": "wake", "verb": "wake"}, job_kind="wake")
        self.assertIn("SECRET_PRIVATE_BP_99", priv_ctx["full_rendered"])
        self.assertIn("SHARED_LOUNGE_BP_77", priv_ctx["full_rendered"])

        # First-fire provenance on a newly promoted inject habit (fires ONCE, persisted across restart).
        e1 = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Remember deploy checklist",
        )
        st_inj = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "habit_deploy_check",
                    "op": "add",
                    "parent": "context_assembly",
                    "about": "deploy checklist",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"text": "Check staging health before release."}},
                    "has_external_signal": False,
                    "source_event_seqs": [e1["seq"]],
                }
            ],
        )
        cid_inj = st_inj["staged"][0]["id"]
        prom_inj = life.maintenance.promote_shadow_candidate(cid_inj, authority="owner", confirm=True)
        self.assertTrue(prom_inj["ok"])

        fire1 = life.assemble_context(MAIN, {"name": "respond", "verb": "respond"}, record_use=True)
        self.assertIn("Check staging health before release.", fire1["full_rendered"])
        self.assertIn(f"[first_fire:habit_deploy_check | origin={cid_inj}", fire1["full_rendered"])
        self.assertEqual(len(fire1.get("first_fire_provenance") or []), 1)

        # 2nd fire MUST NOT emit first_fire tag again!
        fire2 = life.assemble_context(MAIN, {"name": "respond", "verb": "respond"}, record_use=True)
        self.assertIn("Check staging health before release.", fire2["full_rendered"])
        self.assertNotIn("[first_fire:habit_deploy_check", fire2["full_rendered"])
        self.assertIsNone(fire2.get("first_fire_provenance"))

        # Restart persistence: fresh Tree loaded from disk also reports None on subsequent fire.
        reloaded = Tree(Identity(ident.id))
        self.assertIsNone(reloaded.consume_first_fire_provenance("habit_deploy_check"))
        cand_row = next(c for c in life.maintenance.state_snapshot()["shadow_candidates"] if c["id"] == cid_inj)
        self.assertTrue(cand_row["first_fire_reported"])

        # First-fire provenance on a newly promoted executable skill habit via _run_skill!
        skill_res = life.learning.learn_skill(
            MAIN,
            {
                "name": "ping_probe",
                "description": "Echo probe",
                "code": "def main(event=None, **args):\n    return {'pong': True}\n",
                "test": "assert main()['pong'] is True\n",
            },
        )
        self.assertNotIn("error", skill_res, skill_res)
        self.assertTrue(any(s["name"] == "ping_probe" for s in life.learning.skills()), skill_res)
        st_sk = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "habit_ping_probe",
                    "op": "add",
                    "parent": "awake_own",
                    "about": "run ping_probe on custom event",
                    "when": {"event": "probe.ping"},
                    "do": {"skill": "ping_probe"},
                    "has_external_signal": False,
                    "source_event_seqs": [e1["seq"]],
                }
            ],
        )
        cid_sk = st_sk["staged"][0]["id"]
        prom_sk = life.maintenance.promote_shadow_candidate(cid_sk, authority="owner", confirm=True)
        self.assertTrue(prom_sk["ok"])

        taken = {"node": "habit_ping_probe", "answer": {"skill": "ping_probe"}, "path": ["root", "dispatch", "awake_own", "habit_ping_probe"]}
        ev = {"kind": "probe.ping", "scope": "world", "data": {"id": 1}}
        out1 = life.run_skill(MAIN, "ping_probe", {}, ev, taken)
        self.assertEqual(out1.get("end"), "done")
        self.assertIsNotNone(out1.get("first_fire_provenance"))
        self.assertEqual(out1["first_fire_provenance"]["promoted_from"], cid_sk)
        ledger_rows = [r for r in life.experience.entries() if r.get("kind") == "self_action" and r.get("branch") == "habit_ping_probe"]
        self.assertEqual(len(ledger_rows), 1)
        self.assertEqual(ledger_rows[0]["first_fire_provenance"]["promoted_from"], cid_sk)

        out2 = life.run_skill(MAIN, "ping_probe", {}, ev, taken)
        self.assertEqual(out2.get("end"), "done")
        self.assertIsNone(out2.get("first_fire_provenance"))

    # ── Part B #1: _stats reload on external rollback ──

    def test_05_part_b1_tree_reloads_stats_and_cooldowns_on_external_rollback(self):
        """Part B #1: When an external process rolls back tree/ + tree-stats.json (or deletes
        tree-stats.json), a live Tree's `_mutation_lock` -> `_reload_from_disk()` reloads
        `_stats` from disk instead of clobbering rolled-back stats with stale in-memory state."""
        ident = self._make_legacy_identity("b1-stats-reload")
        # Seed pre-upgrade tree-stats.json with uses=5 on `owner_message`.
        stats_path = ident.directory / "tree-stats.json"
        stats_path.write_text(
            json.dumps({"format": 8, "nodes": {"owner_message": {"uses": 5, "done": 5, "failed": 0, "last": 100.0}}}, indent=2) + "\n",
            encoding="utf-8",
        )
        up = migration.upgrade(ident, dry_run=False)
        bid = up["backup_id"]

        # Open a live Tree instance and mutate in-memory & on-disk stats to uses=99.
        live_tree = Tree(Identity(ident.id))
        self.assertEqual(live_tree.node("owner_message")["uses"], 5)
        live_tree._node_stats("owner_message")["uses"] = 99
        live_tree._save_stats()
        self.assertEqual(live_tree.node("owner_message")["uses"], 5)  # not rebuilt yet

        # External rollback restores pre-upgrade HEAD and tree-stats.json (uses=5).
        rb = migration.rollback(Identity(ident.id), bid, force=True)
        self.assertTrue(rb["ok"])
        disk_after_rb = json.loads(stats_path.read_text(encoding="utf-8"))
        self.assertEqual(disk_after_rb["nodes"]["owner_message"]["uses"], 5)

        # Now perform a mutation on `live_tree` (which still held uses=99 in memory!).
        live_tree.add(
            "after_rb_leaf",
            when={"always": True},
            do={"inject": {"text": "post-rb"}},
            parent="root",
            authority="owner",
        )
        # Live tree MUST have reloaded uses=5 from disk (never stale 99)!
        self.assertEqual(live_tree.node("owner_message")["uses"], 5)
        live_tree._save_stats()
        disk_final = json.loads(stats_path.read_text(encoding="utf-8"))
        self.assertEqual(disk_final["nodes"]["owner_message"]["uses"], 5)

        # Also verify when tree-stats.json is deleted externally (e.g. rollback absent_files):
        stats_path.unlink()
        live_tree._reload_from_disk()
        self.assertEqual(live_tree._stats, {})
        self.assertEqual(live_tree.node("owner_message")["uses"], 0)

    # ── Part B #2: git clone --local multi-pack-index & exact hex .keep compat ──

    def test_06_part_b2_git_clone_local_multi_pack_index_and_keep_hardlink_compat(self):
        """Part B #2: Real `git clone --local` with hardlinked `objects/pack/multi-pack-index`
        and exact SHA-1 `objects/pack/pack-<40hex>.keep` succeeds cleanly; arbitrary/non-hex
        `.keep` and other `objects/pack/*` hardlinks are rejected fail-closed."""
        src_ident = self._make_legacy_identity("b2-clone-src")
        src_tree = src_ident.directory / "tree"
        subprocess.run(["git", "-C", str(src_tree), "repack", "-ad"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(src_tree), "multi-pack-index", "write"], check=True, capture_output=True)

        pack_dir = src_tree / ".git" / "objects" / "pack"
        packs = list(pack_dir.glob("pack-*.pack"))
        self.assertTrue(packs, "expected packed repo")
        keep_name = packs[0].name[:-len(".pack")] + ".keep"
        (pack_dir / keep_name).write_text("keep pack\n", encoding="utf-8")
        self.assertTrue((pack_dir / "multi-pack-index").is_file())

        dst_ident = Identity("b2-clone-dst")
        dst_tree = dst_ident.directory / "tree"
        if dst_tree.exists():
            shutil.rmtree(dst_tree)
        subprocess.run(
            ["git", "clone", "--local", str(src_tree), str(dst_tree)],
            check=True,
            capture_output=True,
        )
        # Verify real hardlinks shared with source for both multi-pack-index and pack-<hex>.keep.
        for rel in ("objects/pack/multi-pack-index", f"objects/pack/{keep_name}"):
            sp = src_tree / ".git" / rel
            dp = dst_tree / ".git" / rel
            self.assertTrue(dp.is_file(), f"missing cloned {rel}")
            self.assertTrue(os.path.samefile(sp, dp), f"expected {rel} to be hardlinked")
            self.assertGreaterEqual(os.lstat(dp).st_nlink, 2)

        # Positive: upgrade + plain rollback + force rollback MUST all succeed!
        up = migration.upgrade(Identity(dst_ident.id), dry_run=False)
        self.assertTrue(up["ok"])
        rb1 = migration.rollback(Identity(dst_ident.id), up["backup_id"], force=False)
        self.assertTrue(rb1["ok"])
        up2 = migration.upgrade(Identity(dst_ident.id), dry_run=False)
        rb2 = migration.rollback(Identity(dst_ident.id), up2["backup_id"], force=True)
        self.assertTrue(rb2["ok"])

        # Negative: arbitrary/non-hex .keep and other objects/pack/* hardlinks MUST fail closed!
        bad_rels = (
            "objects/pack/arbitrary.keep",
            "objects/pack/pack-not-a-hex-digest.keep",
            f"objects/pack/pack-{'a' * 39}.keep",
            f"objects/pack/pack-{'a' * 41}.keep",
            "objects/pack/multi-pack-index.lock",
            "objects/pack/evil.tmp",
        )
        for idx, rel in enumerate(bad_rels):
            bad_ident = self._make_legacy_identity(f"b2-neg-{idx}")
            ext = self.root / f"b2_ext_{idx}.bin"
            ext.write_bytes(b"EXT-MUST-REJECT")
            target = bad_ident.directory / "tree" / ".git" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                target.unlink()
            os.link(str(ext), str(target))
            with self.assertRaises(RuntimeError) as ctx:
                migration.upgrade(Identity(bad_ident.id), dry_run=False)
            self.assertIn("hardlinked", str(ctx.exception).lower(), f"failed to reject {rel}")
            self.assertEqual(ext.read_bytes(), b"EXT-MUST-REJECT")

    # ── Part B #3: git_timeout_cache wording & O1 cmd.exe-safe quoting ──

    def test_07_part_b3_git_timeout_cache_wording_and_o1_cmd_safe_quoting(self):
        """Part B #3: Remediation CLI hints use cmd.exe-safe double quotes (zero single-quoted
        `'backup/*'`); doctor git_timeout_cache reports clear skipped wording for git_status &
        subsequent backups instead of repeating backup #1's tag name."""
        ident = self._make_legacy_identity("b3-wording")
        rems = migration.pending_upgrade_remediation(ident.directory, identity_id=ident.id, backups=[])
        joined = "\n".join(rems)
        self.assertNotIn("'backup/*'", joined)
        self.assertIn('"backup/*"', joined)
        self.assertIn(f'git -C "{ident.directory / "tree"}" tag -l "backup/*"', joined)

        # Create 2 backups so doctor verifies backup #1, times out, and short-circuits backup #2 + git_status.
        up1 = migration.upgrade(ident, dry_run=False)
        bid1 = up1["backup_id"]
        bdir1 = ident.directory / "backups" / f"upgrade-{bid1}"
        # Duplicate backup #1 under a second backup id to exercise cached timeout across backups.
        bid2 = "9999999999-bbbbbbbb"
        bdir2 = ident.directory / "backups" / f"upgrade-{bid2}"
        shutil.copytree(bdir1, bdir2)
        mf2 = json.loads((bdir2 / "manifest.json").read_text(encoding="utf-8"))
        mf2["backup_id"] = bid2
        mf2["git_tag"] = f"backup/pre-upgrade-{bid2}"
        migration._write_manifest_with_digest(bdir2, mf2)

        def fake_timeout_git(*_args, **_kwargs):
            return subprocess.CompletedProcess(args=["git"], returncode=124, stdout="", stderr="timed out")

        with mock.patch.object(migration, "_run_git", side_effect=fake_timeout_git):
            with mock.patch.object(
                migration.TreeGitRepo,
                "status",
                return_value={"git": True, "clean": False, "timed_out": True, "error": "git status timed out"},
            ):
                doc = migration.doctor(Identity(ident.id))

        self.assertFalse(doc["ok"])
        self.assertEqual(doc["status"], "needs_attention")
        b_by_id = {b["backup_id"]: b for b in doc["backups"]}
        self.assertIn("timed out", b_by_id[bid1]["verification_error"].lower())
        self.assertIn("skipped git verification", b_by_id[bid2]["verification_error"].lower())
        self.assertNotIn(f"backup/pre-upgrade-{bid1}", b_by_id[bid2]["verification_error"])

    # ── Part B #4: Pre-rollback safety snapshot hardlink safety ──

    def test_08_part_b4_pre_rollback_snapshot_hardlink_safety(self):
        """Part B #4: Pre-rollback safety snapshot never copies hardlinked external file bytes
        into `backups/pre-rollback-*/files/`, records skipped_hardlinks, and leaves external
        target untouched."""
        ident = self._make_legacy_identity("b4-presnap-hl")
        (ident.directory / "maintenance-state.json").write_text(
            json.dumps({"probe": "ORIG"}), encoding="utf-8"
        )
        up = migration.upgrade(ident, dry_run=False)
        bid = up["backup_id"]

        ext_secret = self.root / "external_secret.txt"
        secret_bytes = b"TOP_SECRET_OUTSIDE_ROOT_BYTES_DO_NOT_LEAK"
        ext_secret.write_bytes(secret_bytes)

        live_maint = ident.directory / "maintenance-state.json"
        live_maint.unlink()
        os.link(str(ext_secret), str(live_maint))

        rb = migration.rollback(Identity(ident.id), bid, force=True)
        self.assertTrue(rb["ok"])
        self.assertEqual(ext_secret.read_bytes(), secret_bytes)

        snap_name = rb["pre_rollback_snapshot"]
        self.assertTrue(snap_name)
        snap_dir = ident.directory / "backups" / snap_name
        snap_maint = snap_dir / "files" / "maintenance-state.json"
        self.assertFalse(snap_maint.exists(), "hardlinked external file must NOT be copied into pre-rollback snapshot")
        snap_manifest = json.loads((snap_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("maintenance-state.json", snap_manifest.get("skipped_hardlinks") or [])
        self.assertNotIn("maintenance-state.json", snap_manifest.get("files") or {})
        self.assertNotEqual(os.stat(live_maint).st_ino, os.stat(ext_secret).st_ino)

    # ── Part B #5: C6 CAS lock contention bounded backoff & observability ──

    def test_09_part_b5_c6_cas_lock_contention_backoff_and_observability(self):
        """Part B #5 (C6): `.turn.lock` contention during Session.compact() retries with bounded
        backoff within 0.5s, reports structured `discard_reason='turn_lock_timeout'`, `lock_attempts`,
        `lock_wait_seconds`, arms bounded contention backoff in MaintenanceEngine, and writes a
        structured maintenance ledger entry."""
        now_box = [1796451000.0]
        life, _, _, _ = self._make_life("c6-cas-lock", replies=["ok"] * 24, clock=lambda: now_box[0])
        for i in range(6):
            life.say(MAIN, f"turn {i} " + ("x" * 300), wait=True)
        sess = life._session(MAIN)

        # Hold `.turn.lock` in another thread across the compact attempt.
        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def _hold_turn_lock():
            with file_lock(sess.directory / ".turn.lock", blocking=True):
                lock_acquired.set()
                release_lock.wait(timeout=5.0)

        holder = threading.Thread(target=_hold_turn_lock, daemon=True)
        holder.start()
        self.assertTrue(lock_acquired.wait(timeout=2.0))
        try:
            res = life.maintenance.run_compact_context(MAIN, now=now_box[0])
        finally:
            release_lock.set()
            holder.join(timeout=2.0)

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "discarded_concurrent_turn")
        self.assertEqual(res["discard_reason"], "turn_lock_timeout")
        self.assertGreaterEqual(res["lock_attempts"], 2)
        self.assertGreater(res["lock_wait_seconds"], 0.0)
        self.assertEqual(res["consecutive_contention"], 1)
        self.assertGreater(res["backoff_until"], now_box[0])

        # Structured maintenance ledger row recorded for observability!
        maint_rows = [
            r for r in life.experience.entries()
            if r.get("kind") == "maintenance" and r.get("skill") == "builtin.compact_context"
        ]
        self.assertEqual(len(maint_rows), 1)
        self.assertIn("turn_lock_timeout", maint_rows[0]["outcome"])

        # Immediate non-emergency retry is cleanly throttled by contention backoff.
        res2 = life.maintenance.run_compact_context(MAIN, now=now_box[0] + 0.5)
        self.assertEqual(res2["status"], "backoff_active")

    # ── MCP schema <= 1450B contract ──

    def test_10_mcp_tool_schemas_stay_within_1450_bytes(self):
        """All life__* MCP tool schemas (including updated intend + shared intend) stay <= 1450 B."""
        for k, (desc, schema) in _LIFE_TOOL_METADATA.items():
            raw = json.dumps({"name": f"life__{k}", "description": desc, "inputSchema": schema}, ensure_ascii=False).encode("utf-8")
            self.assertLessEqual(len(raw), 1450, f"life__{k} exceeded 1450 B ({len(raw)} B)")
        sdesc, sschema = _SHARED_ROOM_INTEND_METADATA
        sraw = json.dumps({"name": "life__intend", "description": sdesc, "inputSchema": sschema}, ensure_ascii=False).encode("utf-8")
        self.assertLessEqual(len(sraw), 1450, f"shared life__intend exceeded 1450 B ({len(sraw)} B)")
        self.assertIn("breakpoint", _LIFE_TOOL_METADATA["intend"][1]["properties"])
        self.assertIn("visibility", _LIFE_TOOL_METADATA["intend"][1]["properties"])
        self.assertIn("breakpoint", sschema["properties"])

    # ── Hardening Regressions (A1–A5 from #Lounge tri-party static review) ──

    def test_11_a1_hard_invariant_stage_protection_runtime_and_load_time(self):
        """A1: Legacy trees omitting `stage` on hard nodes load and fire normally; setting
        non-active `stage` on hard invariants via edit/add/batch/tree_evolve/disk-load is
        rejected fail-closed, and `_eval_node` never skips hard nodes."""
        from harness_agent.tree.reactions import validate_tree_invariants

        life, ident, _, _ = self._make_life("a1-hard-stage")

        # 1. Positive legacy control: disk hard nodes without `stage` load & fire normally.
        owner_msg_file = ident.directory / "tree" / "nodes" / "owner_message.json"
        raw_om = json.loads(owner_msg_file.read_text(encoding="utf-8"))
        self.assertNotIn("stage", raw_om)
        reloaded_ok = Tree(Identity(ident.id))
        self.assertEqual(reloaded_ok.node("owner_message")["stage"], "active")
        ev = {"kind": "owner.message", "scope": "world", "data": {"owner": True, "text": "hi"}}
        taken = reloaded_ok.judge(life._view(ev, chat=MAIN))
        self.assertIsNotNone(taken)
        self.assertEqual(taken["node"], "owner_message")

        # 2. Runtime mutation guards (both owner and own authority, edit/add/batch/tree_evolve).
        for auth in ("owner", "own"):
            life.levels[MAIN] = auth
            res_ev = life.tree_evolve(MAIN, {"op": "edit", "name": "desktop_yield", "stage": "shadow"})
            self.assertIn("error", res_ev)
            with self.assertRaises(ValueError):
                life.tree.edit("owner_message", stage="shadow", authority=auth)
            with self.assertRaises(ValueError):
                life.tree.edit("owner_message", stage="proposed", authority=auth)
            with self.assertRaises(ValueError):
                life.tree.evolve(
                    authority=auth,
                    op="batch",
                    ops=[{"op": "edit", "name": "owner_message", "stage": "shadow"}],
                )
        with self.assertRaises(ValueError):
            life.tree.add(
                "custom_hard_shadow",
                when={"always": True},
                do={"nothing": True},
                parent="dispatch",
                invariant="hard",
                stage="shadow",
                authority="owner",
            )
        # Hard invariant still fires!
        taken_after = life.tree.judge(life._view(ev, chat=MAIN))
        self.assertEqual(taken_after["node"], "owner_message")

        # 3. Defense-in-depth in `_eval_node`: even an in-memory hard node with stage='shadow' executes.
        mem = life.tree.clone_memory()
        mem.node("owner_message")["stage"] = "shadow"
        self.assertEqual(mem.judge(life._view(ev, chat=MAIN))["node"], "owner_message")

        # 4. Load-time & validate_tree_invariants guard against external tampered Git tree on disk.
        raw_nodes = life.tree._raw_nodes_map()
        raw_nodes["desktop_yield"]["stage"] = "shadow"
        with self.assertRaises(ValueError):
            validate_tree_invariants(raw_nodes, authority="git")
        dy_file = ident.directory / "tree" / "nodes" / "desktop_yield.json"
        dy_orig = dy_file.read_text(encoding="utf-8")
        try:
            for bad_stage in ("shadow", "proposed", "bogus"):
                dy_tampered = json.loads(dy_orig)
                dy_tampered["stage"] = bad_stage
                dy_file.write_text(json.dumps(dy_tampered, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"hard node stage={bad_stage!r} must fail closed at load"):
                    Tree(Identity(ident.id))
                with self.assertRaises(ValueError, msg=f"_merge_runtime_view must reject hard stage={bad_stage!r}"):
                    life.tree._merge_runtime_view(dy_tampered)
        finally:
            dy_file.write_text(dy_orig, encoding="utf-8")

    def test_12_a2_host_verified_completion_evidence_and_no_signal_kind_override(self):
        """A2: `reconcile_shadow_adoption()` strictly classifies from verified disk rows and
        NEVER lets caller `signal_kind='goal_completion'` upgrade a transport_receipt or
        unclassified row; `record_commitment_signal(goal_completion)` requires owner,
        verified on-disk goal_completion action, or host_verified=True + trusted source."""
        life, _, _, _ = self._make_life("a2-evidence")
        e1 = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Verify builds before push",
        )
        st = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "habit_a2_verify",
                    "op": "add",
                    "parent": "context_assembly",
                    "about": "verify builds",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"text": "Run tests before push."}},
                    "proposed_action": {"skill": "run_tests"},
                    "source_event_seqs": [e1["seq"]],
                }
            ],
        )
        self.assertTrue(st["ok"])

        # 1. Caller passing signal_kind='goal_completion' MUST NOT upgrade a transport_receipt disk row!
        tr_row = life.experience.record_self_action(
            chat=MAIN, place="main", trust="private_owner",
            origin="deliberate", trigger="turn", skill="run_tests",
            status="completed", outcome="sent message",
            signal_kind="transport_receipt",
        )
        r_up1 = life.maintenance.reconcile_shadow_adoption(
            action=tr_row,
            signal_kind="goal_completion",
            source_event_id="try-upgrade-tr",
        )
        self.assertFalse(r_up1["ok"])
        self.assertEqual(r_up1["reason"], "transport_receipt_not_goal_completion")

        # 2. Caller passing signal_kind='goal_completion' MUST NOT upgrade an unclassified disk row!
        plain_row = life.experience.record_self_action(
            chat=MAIN, place="main", trust="private_owner",
            origin="deliberate", trigger="turn", skill="run_tests",
            status="completed", outcome="ran something",
        )
        r_up2 = life.maintenance.reconcile_shadow_adoption(
            action=plain_row,
            signal_kind="goal_completion",
            source_event_id="try-upgrade-plain",
        )
        self.assertFalse(r_up2["ok"])
        self.assertEqual(r_up2["reason"], "missing_goal_completion")

        # 3. record_commitment_signal(goal_completion) rejects default/unverified calls & mismatched action refs.
        cid = life.intend(
            MAIN,
            {"op": "add", "what": "Ship A2 fix", "kind": "thread", "status": "active", "breakpoint": "running tests"},
        )["intended"]["id"]

        bad_default = life.record_commitment_signal(cid, signal_kind="goal_completion", evidence="trust me")
        self.assertFalse(bad_default["ok"])
        self.assertFalse(bad_default["closed"])
        self.assertEqual(bad_default["reason"], "unverified_goal_completion")

        bad_tr_ref = life.record_commitment_signal(
            cid,
            signal_kind="goal_completion",
            verified_action_id=tr_row["action_id"],
            verified_action_seq=tr_row["seq"],
        )
        self.assertFalse(bad_tr_ref["ok"])
        self.assertFalse(bad_tr_ref["closed"])

        # H8: On-disk goal_completion evidence MUST be bound to the exact target commitment!
        # (a) Unbound goal_completion disk row -> refused (`unbound_commitment_evidence`), breakpoint preserved.
        unbound_row = life.experience.record_self_action(
            chat=MAIN, place="main", trust="private_owner",
            origin="deliberate", trigger="turn", skill="run_tests",
            status="completed", outcome="unrelated tests green",
            signal_kind="goal_completion", signal_source="test_runner",
        )
        bad_unbound = life.record_commitment_signal(
            cid,
            signal_kind="goal_completion",
            verified_action_id=unbound_row["action_id"],
            verified_action_seq=unbound_row["seq"],
        )
        self.assertFalse(bad_unbound["ok"])
        self.assertFalse(bad_unbound["closed"])
        self.assertEqual(bad_unbound["reason"], "unbound_commitment_evidence")
        still_open_u = next((r for r in life.intentions if r.get("id") == cid), None)
        self.assertIsNotNone(still_open_u)
        self.assertEqual(still_open_u["breakpoint"], "running tests")

        # (b) Evidence bound to a DIFFERENT commitment A -> refused (`commitment_binding_mismatch`), B stays open.
        cid_other = life.intend(
            MAIN,
            {"op": "add", "what": "Other commitment A", "kind": "thread", "status": "active", "breakpoint": "bp A"},
        )["intended"]["id"]
        other_bound_row = life.experience.record_self_action(
            chat=MAIN, place="main", trust="private_owner",
            origin="deliberate", trigger="turn", skill="run_tests",
            status="completed", outcome="tests green for A",
            signal_kind="goal_completion", signal_source="test_runner",
            commitment_id=cid_other,
        )
        bad_wrong_bind = life.record_commitment_signal(
            cid,
            signal_kind="goal_completion",
            verified_action_id=other_bound_row["action_id"],
            verified_action_seq=other_bound_row["seq"],
        )
        self.assertFalse(bad_wrong_bind["ok"])
        self.assertFalse(bad_wrong_bind["closed"])
        self.assertEqual(bad_wrong_bind["reason"], "commitment_binding_mismatch")
        still_open_w = next((r for r in life.intentions if r.get("id") == cid), None)
        self.assertIsNotNone(still_open_w)
        self.assertEqual(still_open_w["breakpoint"], "running tests")

        # (c) Co-matched real on-disk goal_completion row bound to `cid` closes cleanly!
        verified_row = life.experience.record_self_action(
            chat=MAIN, place="main", trust="private_owner",
            origin="deliberate", trigger="turn", skill="run_tests",
            status="completed", outcome="all tests green",
            signal_kind="goal_completion", signal_source="test_runner",
            commitment_id=cid,
        )
        bad_mismatch = life.record_commitment_signal(
            cid,
            signal_kind="goal_completion",
            verified_action_id=verified_row["action_id"],
            verified_action_seq=tr_row["seq"],
        )
        self.assertFalse(bad_mismatch["ok"])
        self.assertEqual(bad_mismatch["reason"], "action_identity_mismatch")

        ok_ref = life.record_commitment_signal(
            cid,
            signal_kind="goal_completion",
            verified_action_id=verified_row["action_id"],
            verified_action_seq=verified_row["seq"],
            evidence="verified via test_runner",
        )
        self.assertTrue(ok_ref["ok"])
        self.assertTrue(ok_ref["closed"])
        self.assertIsNone(next((r for r in life.intentions if r.get("id") == cid), None))

        # Owner authority also closes cleanly!
        cid2 = life.intend(
            MAIN,
            {"op": "add", "what": "Owner confirmed task", "kind": "thread", "status": "active", "breakpoint": "waiting"},
        )["intended"]["id"]
        ok_owner = life.record_commitment_signal(
            cid2, signal_kind="goal_completion", authority="owner", evidence="owner confirmed",
        )
        self.assertTrue(ok_owner["ok"])
        self.assertTrue(ok_owner["closed"])

    def test_13_a3_strict_action_co_match_row_dedup_and_promotion_reverification(self):
        """A3: action_id+seq must co-match the exact same disk row; re-reporting the same disk
        row under different source_event_ids deduplicates cleanly; promotion re-verifies unique
        disk rows AND live candidate action match."""
        life, _, _, _ = self._make_life("a3-dedup")
        e1 = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Run lint_check",
        )
        st = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "habit_a3_lint",
                    "op": "add",
                    "parent": "context_assembly",
                    "about": "run lint_check",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"text": "Run lint_check first."}},
                    "proposed_action": {"skill": "lint_check"},
                    "promotion_threshold": 3,
                    "source_event_seqs": [e1["seq"]],
                }
            ],
        )
        cid = st["staged"][0]["id"]

        a1 = life.experience.record_self_action(
            chat=MAIN, place="main", trust="private_owner",
            origin="deliberate", trigger="turn", skill="lint_check",
            status="completed", outcome="lint ok 1",
            signal_kind="goal_completion", signal_source="ci",
        )
        a2 = life.experience.record_self_action(
            chat=MAIN, place="main", trust="private_owner",
            origin="deliberate", trigger="turn", skill="unrelated_tool",
            status="completed", outcome="other ok",
            signal_kind="goal_completion", signal_source="ci",
        )

        # 1. Mismatched action_id + action_seq MUST fail closed!
        mis = life.maintenance.reconcile_shadow_adoption(
            action_id=a1["action_id"],
            action_seq=a2["seq"],
            source_event_id="mismatch-1",
        )
        self.assertFalse(mis["ok"])
        self.assertEqual(mis["reason"], "action_identity_mismatch")

        # 2. Re-reporting the SAME disk row under DIFFERENT source_event_ids MUST deduplicate!
        r1 = life.maintenance.reconcile_shadow_adoption(action=a1, source_event_id="ev-alpha")
        self.assertEqual(r1["matched"][0]["adoption_count"], 1)
        self.assertFalse(r1["matched"][0]["deduplicated"])

        r2 = life.maintenance.reconcile_shadow_adoption(action=a1, source_event_id="ev-beta")
        self.assertTrue(r2["matched"][0]["deduplicated"])
        self.assertEqual(r2["matched"][0]["adoption_count"], 1)

        r3 = life.maintenance.reconcile_shadow_adoption(action=a1, source_event_id="ev-gamma")
        self.assertTrue(r3["matched"][0]["deduplicated"])
        self.assertEqual(r3["matched"][0]["adoption_count"], 1)
        self.assertEqual(r3["promoted"], [])

        # 3. Direct tamper: 3 adoption records pointing to the SAME disk row under 3 different ev_ids -> counts as 1!
        raw_st = json.loads(life.maintenance.state_path.read_text(encoding="utf-8"))
        for c in raw_st["shadow_candidates"]:
            if c["id"] == cid:
                c["adoptions"] = [
                    {"source_event_id": f"dup-{i}", "action_id": a1["action_id"], "seq": a1["seq"], "signal_kind": "goal_completion", "host_verified": True}
                    for i in range(3)
                ]
        life.maintenance.state_path.write_text(json.dumps(raw_st), encoding="utf-8")
        p_dup = life.maintenance.promote_shadow_candidate(cid, authority="own")
        self.assertFalse(p_dup["ok"])
        self.assertEqual(p_dup["reason"], "insufficient_goal_bound_adoptions")
        self.assertEqual(p_dup["adoption_count"], 1)

        # 4. Direct tamper: 3 distinct unrelated goal_completion disk rows (wrong skill!) -> counts as 0!
        u_rows = [
            life.experience.record_self_action(
                chat=MAIN, place="main", trust="private_owner",
                origin="deliberate", trigger="turn", skill="wrong_skill",
                status="completed", outcome=f"wrong {i}",
                signal_kind="goal_completion", signal_source="ci",
            )
            for i in range(3)
        ]
        raw_st = json.loads(life.maintenance.state_path.read_text(encoding="utf-8"))
        for c in raw_st["shadow_candidates"]:
            if c["id"] == cid:
                c["adoptions"] = [
                    {"source_event_id": f"wrong-{i}", "action_id": r["action_id"], "seq": r["seq"], "signal_kind": "goal_completion", "host_verified": True}
                    for i, r in enumerate(u_rows)
                ]
        life.maintenance.state_path.write_text(json.dumps(raw_st), encoding="utf-8")
        p_wrong = life.maintenance.promote_shadow_candidate(cid, authority="own")
        self.assertFalse(p_wrong["ok"])
        self.assertEqual(p_wrong["reason"], "insufficient_goal_bound_adoptions")
        self.assertEqual(p_wrong["adoption_count"], 0)

    def test_14_a4_first_fire_provenance_audience_gate_across_all_three_sites(self):
        """A4: Private-origin promoted habits firing FIRST in a shared room emit ZERO private
        provenance across assemble_context / _answer / run_skill AND do NOT burn
        `first_fire_reported`; subsequent private owner fire discloses once, and 2nd private
        fire does not repeat."""
        life, _, _, room_chat = self._make_life("a4-audience")
        priv_ev = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Private owner instruction",
        )
        # Learn an executable skill for the run_skill fire site.
        life.learning.learn_skill(
            MAIN,
            {
                "name": "a4_probe",
                "description": "Probe",
                "code": "def main(event=None, **args):\n    return {'ok': True}\n",
                "test": "assert main()['ok'] is True\n",
            },
        )
        st = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "a4_priv_inject",
                    "op": "add",
                    "parent": "context_assembly",
                    "about": "private inject habit",
                    "when": {"action": "respond"},
                    "do": {"inject": {"text": "Injected reminder."}},
                    "has_external_signal": False,
                    "source_event_seqs": [priv_ev["seq"]],
                },
                {
                    "name": "a4_priv_nothing",
                    "op": "add",
                    "parent": "awake_own",
                    "about": "private reaction habit",
                    "when": {"event": "a4.custom"},
                    "do": {"nothing": True},
                    "has_external_signal": False,
                    "source_event_seqs": [priv_ev["seq"]],
                },
                {
                    "name": "a4_priv_skill",
                    "op": "add",
                    "parent": "awake_own",
                    "about": "private skill habit",
                    "when": {"event": "a4.skill"},
                    "do": {"skill": "a4_probe"},
                    "has_external_signal": False,
                    "source_event_seqs": [priv_ev["seq"]],
                },
            ],
        )
        self.assertTrue(st["ok"])
        for rec in st["staged"]:
            pr = life.maintenance.promote_shadow_candidate(rec["id"], authority="owner", confirm=True)
            self.assertTrue(pr["ok"])

        # 1. Fire ALL THREE FIRST in shared room `#lounge` -> ZERO provenance emitted & NOT consumed!
        room_ctx = life.assemble_context(room_chat, {"name": "respond", "verb": "respond"}, record_use=True)
        self.assertIsNone(room_ctx.get("first_fire_provenance"))
        self.assertNotIn("[first_fire:a4_priv_inject", room_ctx["full_rendered"])
        self.assertIsNotNone(life.tree.peek_first_fire_provenance("a4_priv_inject"))

        taken_n = {"node": "a4_priv_nothing", "answer": {"nothing": True}, "path": ["root", "dispatch", "awake_own", "a4_priv_nothing"]}
        life._answer(room_chat, taken_n, {"kind": "a4.custom", "scope": "world", "data": {}})
        room_reactions = [r for r in life.chats.read(room_chat) if r.get("event") == "reaction" and r.get("node") == "a4_priv_nothing"]
        self.assertTrue(room_reactions)
        self.assertNotIn("first_fire_provenance", room_reactions[-1])
        self.assertIsNotNone(life.tree.peek_first_fire_provenance("a4_priv_nothing"))

        taken_s = {"node": "a4_priv_skill", "answer": {"skill": "a4_probe"}, "path": ["root", "dispatch", "awake_own", "a4_priv_skill"]}
        room_sk_out = life.run_skill(room_chat, "a4_probe", {}, {"kind": "a4.skill", "scope": "world", "data": {}}, taken_s)
        self.assertIsNone(room_sk_out.get("first_fire_provenance"))
        room_sk_rows = [r for r in life.experience.entries() if r.get("branch") == "a4_priv_skill"]
        self.assertEqual(len(room_sk_rows), 1)
        self.assertNotIn("first_fire_provenance", room_sk_rows[0])
        self.assertIsNotNone(life.tree.peek_first_fire_provenance("a4_priv_skill"))

        # 1b. H9: Fire ALL THREE in an UNKNOWN / UNREGISTERED chat -> fail-closed ZERO disclosure & NOT consumed!
        unknown_chat = "unregistered-probe-chat"
        unk_ctx = life.assemble_context(unknown_chat, {"name": "respond", "verb": "respond"}, record_use=True)
        self.assertIsNone(unk_ctx.get("first_fire_provenance"))
        self.assertNotIn("[first_fire:a4_priv_inject", unk_ctx["full_rendered"])
        self.assertIsNotNone(life.tree.peek_first_fire_provenance("a4_priv_inject"))
        self.assertFalse((life.tree._stats.get("a4_priv_inject") or {}).get("first_fire_reported", False))

        life._answer(unknown_chat, taken_n, {"kind": "a4.custom", "scope": "world", "data": {}})
        unk_reactions = [r for r in life.chats.read(unknown_chat) if r.get("event") == "reaction" and r.get("node") == "a4_priv_nothing"]
        self.assertTrue(unk_reactions)
        self.assertNotIn("first_fire_provenance", unk_reactions[-1])
        self.assertIsNotNone(life.tree.peek_first_fire_provenance("a4_priv_nothing"))
        self.assertFalse((life.tree._stats.get("a4_priv_nothing") or {}).get("first_fire_reported", False))

        unk_sk_out = life.run_skill(unknown_chat, "a4_probe", {}, {"kind": "a4.skill", "scope": "world", "data": {}}, taken_s)
        self.assertIsNone(unk_sk_out.get("first_fire_provenance"))
        self.assertIsNotNone(life.tree.peek_first_fire_provenance("a4_priv_skill"))
        self.assertFalse((life.tree._stats.get("a4_priv_skill") or {}).get("first_fire_reported", False))

        # 2. Now fire ALL THREE in private `MAIN` -> owner receives one-time disclosure & consumed!
        priv_ctx = life.assemble_context(MAIN, {"name": "respond", "verb": "respond"}, record_use=True)
        self.assertEqual(len(priv_ctx.get("first_fire_provenance") or []), 1)
        self.assertIn("[first_fire:a4_priv_inject", priv_ctx["full_rendered"])
        self.assertIsNone(life.tree.peek_first_fire_provenance("a4_priv_inject"))

        life._answer(MAIN, taken_n, {"kind": "a4.custom", "scope": "world", "data": {}})
        main_reactions = [r for r in life.chats.read(MAIN) if r.get("event") == "reaction" and r.get("node") == "a4_priv_nothing"]
        self.assertIn("first_fire_provenance", main_reactions[-1])
        self.assertIsNone(life.tree.peek_first_fire_provenance("a4_priv_nothing"))

        main_sk_out = life.run_skill(MAIN, "a4_probe", {}, {"kind": "a4.skill", "scope": "world", "data": {}}, taken_s)
        self.assertIsNotNone(main_sk_out.get("first_fire_provenance"))
        self.assertIsNone(life.tree.peek_first_fire_provenance("a4_priv_skill"))

        # 3. 2nd fire in MAIN -> NOT repeated!
        priv_ctx2 = life.assemble_context(MAIN, {"name": "respond", "verb": "respond"}, record_use=True)
        self.assertIsNone(priv_ctx2.get("first_fire_provenance"))
        main_sk_out2 = life.run_skill(MAIN, "a4_probe", {}, {"kind": "a4.skill", "scope": "world", "data": {}}, taken_s)
        self.assertIsNone(main_sk_out2.get("first_fire_provenance"))

    def test_15_a5_mcp_and_life_tool_surface_anti_spoofing_audit(self):
        """A5: External tool callers cannot spoof `authority`, `l4_verified_promotion`,
        `_owner_authored`, `host_verified`, `signal_source`, or `signal_kind='goal_completion'`
        through `life.tree_evolve`, `life.intend`, or MCP schemas."""
        life, _, _, _ = self._make_life("a5-surface")
        life.levels[MAIN] = "own"

        # 1. Spoofing authority/l4_verified_promotion/_owner_authored on tree_evolve(edit/add/promote) fails closed!
        life.tree.add(
            "a5_shadow_leaf",
            when={"always": True},
            do={"inject": {"text": "shadow"}},
            parent="context_assembly",
            stage="shadow",
            authority="own",
        )
        spoof_edit = life.tree_evolve(
            MAIN,
            {
                "op": "edit",
                "name": "a5_shadow_leaf",
                "stage": "active",
                "authority": "owner",
                "l4_verified_promotion": True,
                "_owner_authored": True,
            },
        )
        self.assertIn("error", spoof_edit)
        self.assertEqual(life.tree.node("a5_shadow_leaf")["stage"], "shadow")

        spoof_add = life.tree_evolve(
            MAIN,
            {
                "op": "add",
                "name": "a5_own_leaf",
                "parent": "context_assembly",
                "when": {"fact": "chat_others", "is": False},
                "do": {"inject": {"text": "own"}},
                "authority": "owner",
                "_owner_authored": True,
            },
        )
        self.assertIn("added", spoof_add)
        self.assertEqual((life.tree.node("a5_own_leaf").get("origin") or {}).get("by"), "agent")

        e1 = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Note",
        )
        st = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "a5_cand",
                    "op": "add",
                    "parent": "context_assembly",
                    "about": "owner only",
                    "when": {"fact": "chat_others", "is": False},
                    "do": {"inject": {"text": "x"}},
                    "has_external_signal": False,
                    "source_event_seqs": [e1["seq"]],
                }
            ],
        )
        cid = st["staged"][0]["id"]
        spoof_prom = life.tree_evolve(
            MAIN,
            {"op": "promote", "target": cid, "authority": "owner", "confirm": True},
        )
        self.assertFalse(spoof_prom["ok"])
        self.assertEqual(spoof_prom["reason"], "requires_owner_confirmation")

        # 2. Spoofing signal_kind='goal_completion' on life.intend(op='complete') MUST NOT write a goal_completion ledger row!
        before_goals = [r for r in life.experience.entries() if classify_action_signal(r) == "goal_completion"]
        int_id = life.intend(
            MAIN,
            {"op": "add", "what": "Manual thread", "kind": "thread", "status": "active", "breakpoint": "step 1"},
        )["intended"]["id"]
        comp = life.intend(
            MAIN,
            {
                "op": "complete",
                "id": int_id,
                "signal_kind": "goal_completion",
                "signal_source": "external_check",
                "host_verified": True,
                "authority": "owner",
            },
        )
        self.assertEqual(comp.get("complete"), int_id)
        after_goals = [r for r in life.experience.entries() if classify_action_signal(r) == "goal_completion"]
        self.assertEqual(len(after_goals), len(before_goals))

        # 3. MCP schemas forbid unknown properties & never expose privilege/verification spoofing params.
        forbidden_props = {"authority", "l4_verified_promotion", "host_verified", "signal_source", "signal_kind", "_owner_authored"}
        for name, (_, schema) in (
            ("intend", _LIFE_TOOL_METADATA["intend"]),
            ("tree_evolve", _LIFE_TOOL_METADATA["tree_evolve"]),
            ("shared_intend", _SHARED_ROOM_INTEND_METADATA),
        ):
            self.assertFalse(schema.get("additionalProperties", True), f"{name} must set additionalProperties=False")
            props = set((schema.get("properties") or {}).keys())
            self.assertEqual(props & forbidden_props, set(), f"{name} exposed forbidden props: {props & forbidden_props}")

    def test_16_opus_confirm_false_never_triggers_owner_confirmation(self):
        """Opus addendum #2: `promote_shadow_candidate(cid, authority='owner', confirm=False)` MUST
        NOT trigger owner confirmation (fixing dead `bool(confirm or eff_auth == 'owner')` branch)."""
        life, _ident, _, _ = self._make_life("opus-confirm-false")
        s1 = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Remember style rule 1",
        )["seq"]
        s2 = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Remember style rule 2",
        )["seq"]

        ev = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "style_confirm_guard",
                    "op": "add",
                    "parent": "context_assembly",
                    "about": "style habit requiring explicit confirm=True",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"text": "keep replies crisp"}},
                    "has_external_signal": False,
                    "source_event_seqs": [s1, s2],
                }
            ],
            source_event_id="ev-confirm-false-1",
        )
        self.assertTrue(ev["ok"])
        cid = ev["staged"][0]["id"]

        # authority='owner' with confirm=False MUST fail closed (NOT silently confirm!).
        refused = life.maintenance.promote_shadow_candidate(cid, authority="owner", confirm=False)
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["status"], "refused")
        self.assertEqual(refused["reason"], "requires_owner_confirmation")
        self.assertIsNone(life.tree.node("style_confirm_guard"))

        # Default confirm=False with authority='owner' ALSO refuses!
        refused_default = life.maintenance.promote_shadow_candidate(cid, authority="owner")
        self.assertFalse(refused_default["ok"])
        self.assertEqual(refused_default["reason"], "requires_owner_confirmation")
        self.assertIsNone(life.tree.node("style_confirm_guard"))

        # Explicit authority='owner' + confirm=True succeeds.
        ok = life.maintenance.promote_shadow_candidate(cid, authority="owner", confirm=True)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["status"], "promoted")
        self.assertEqual(ok["promoted_by"], "owner")
        self.assertIsNotNone(life.tree.node("style_confirm_guard"))

    def test_17_opus_multi_pack_index_p2_hardlink_break_and_bitmap_rev_regex(self):
        """Opus addendum #3: Empirically verify P2 premise — `git multi-pack-index write --bitmap`
        on a `git clone --local` repo breaks hardlinks cleanly (`nlink` 2 -> 1) without mutating
        source `multi-pack-index` or `multi-pack-index-<hex>.bitmap` SHA-256, and lock exact
        `_is_hardlink_allowed_git_rel` positive/negative regex boundaries for 40/64-hex bitmap/rev."""
        import hashlib
        from harness_agent.tree.migration import _assert_subtree_no_links, _is_hardlink_allowed_git_rel

        def _sha256(p: Path) -> str:
            return hashlib.sha256(p.read_bytes()).hexdigest()

        # 1. Exact regex positive & negative boundary controls (40-hex SHA-1, 64-hex SHA-256).
        hex40 = "a" * 40
        hex64 = "b" * 64
        for good in (
            "objects/pack/multi-pack-index",
            f"objects/pack/multi-pack-index-{hex40}.bitmap",
            f"objects/pack/multi-pack-index-{hex40}.rev",
            f"objects/pack/multi-pack-index-{hex64}.bitmap",
            f"objects/pack/multi-pack-index-{hex64}.rev",
        ):
            self.assertTrue(_is_hardlink_allowed_git_rel(good), f"expected allowed: {good}")
        for bad in (
            f"objects/pack/multi-pack-index-{'a' * 39}.bitmap",
            f"objects/pack/multi-pack-index-{'a' * 41}.bitmap",
            f"objects/pack/multi-pack-index-{'b' * 63}.rev",
            f"objects/pack/multi-pack-index-{'b' * 65}.rev",
            f"objects/pack/multi-pack-index-{hex40}.lock",
            f"objects/pack/multi-pack-index-{hex40}.pack",
            f"objects/pack/multi-pack-index-{hex40}.tmp",
            "objects/pack/multi-pack-index.lock",
            f"objects/pack/multi-pack-index-{'g' * 40}.bitmap",
            f"objects/pack/multi-pack-index-{hex40.upper()}.bitmap",
        ):
            self.assertFalse(_is_hardlink_allowed_git_rel(bad), f"expected rejected: {bad}")

        # 2. Real Git empirical P2 proof: clone --local hardlinks multi-pack-index + bitmap,
        # passes `_assert_subtree_no_links`, and rewriting breaks hardlinks without touching source.
        src = Path(self.tmp.name) / "p2-midx-src"
        dst_parent = Path(self.tmp.name) / "p2-midx-ident"
        dst = dst_parent / "tree"
        src.mkdir(parents=True)
        dst_parent.mkdir(parents=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=src, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "p2@test.local"], cwd=src, check=True)
        subprocess.run(["git", "config", "user.name", "P2"], cwd=src, check=True)
        for i in range(3):
            (src / f"f{i}.txt").write_text(f"payload {i}\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=src, check=True)
            subprocess.run(["git", "commit", "-m", f"c{i}"], cwd=src, check=True, capture_output=True)
        subprocess.run(["git", "repack", "-ad"], cwd=src, check=True, capture_output=True)
        r_midx = subprocess.run(
            ["git", "multi-pack-index", "write", "--bitmap"],
            cwd=src,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_midx.returncode, 0, r_midx.stderr)
        src_pack = src / ".git" / "objects" / "pack"
        src_midx = src_pack / "multi-pack-index"
        self.assertTrue(src_midx.is_file())
        src_bitmaps = sorted(src_pack.glob("multi-pack-index-*.bitmap"))
        self.assertGreaterEqual(len(src_bitmaps), 1)

        subprocess.run(["git", "clone", "--local", str(src), str(dst)], check=True, capture_output=True)
        dst_pack = dst / ".git" / "objects" / "pack"
        dst_midx = dst_pack / "multi-pack-index"
        self.assertTrue(dst_midx.is_file())
        self.assertEqual(os.stat(dst_midx).st_nlink, 2)
        self.assertTrue(os.path.samefile(src_midx, dst_midx))
        dst_orig_bitmap = dst_pack / src_bitmaps[0].name
        self.assertTrue(dst_orig_bitmap.is_file())
        self.assertEqual(os.stat(dst_orig_bitmap).st_nlink, 2)
        self.assertTrue(os.path.samefile(src_bitmaps[0], dst_orig_bitmap))

        # Confinement check accepts the real clone --local repo with hardlinked MIDX + bitmap!
        _assert_subtree_no_links(dst_parent.resolve(), dst_parent, dst / ".git")

        src_midx_sha = _sha256(src_midx)
        src_bitmap_sha = _sha256(src_bitmaps[0])

        # Mutate clone, repack, and rewrite multi-pack-index --bitmap.
        (dst / "extra.txt").write_text("diverged clone data\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=dst, check=True)
        subprocess.run(["git", "commit", "-m", "extra"], cwd=dst, check=True, capture_output=True)
        subprocess.run(["git", "repack", "-d"], cwd=dst, check=True, capture_output=True)
        r_rewrite = subprocess.run(
            ["git", "multi-pack-index", "write", "--bitmap"],
            cwd=dst,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_rewrite.returncode, 0, r_rewrite.stderr)

        # Hardlink broken cleanly (`nlink` 2 -> 1); source files completely untouched!
        self.assertEqual(os.stat(dst_midx).st_nlink, 1)
        self.assertFalse(os.path.samefile(src_midx, dst_midx))
        self.assertEqual(_sha256(src_midx), src_midx_sha)
        self.assertEqual(os.stat(src_midx).st_nlink, 1)
        self.assertTrue(src_bitmaps[0].is_file())
        self.assertEqual(_sha256(src_bitmaps[0]), src_bitmap_sha)
        self.assertEqual(os.stat(src_bitmaps[0]).st_nlink, 1)

    def test_18_opus_c6_per_chat_compaction_backoff_isolation(self):
        """Opus addendum #4 (C6): Compaction backoff is scoped per `chat_id` under
        `st['compaction']['by_chat'][chat]`, so CAS lock contention in a busy shared room
        NEVER delays private `MAIN` compaction or flips `MAIN`'s `compact_backoff_ok`."""
        life, _ident, _, _ = self._make_life("opus-c6-per-chat")
        now = 1796460000.0
        room_chat = "commons-lounge"

        class _ContendedRoomSession:
            def __init__(self):
                self.calls = 0

            def compact(self, _instructions: str = "") -> dict:
                self.calls += 1
                return {
                    "compacted": False,
                    "discarded_concurrent_turn": True,
                    "discard_reason": "phase1_lock_contention",
                    "lock_wait_seconds": 0.5,
                    "lock_attempts": 4,
                    "messages": 10,
                }

        class _HealthyMainSession:
            def __init__(self):
                self.calls = 0

            def compact(self, _instructions: str = "") -> dict:
                self.calls += 1
                return {"compacted": True, "messages": 4}

        room_sess = _ContendedRoomSession()
        main_sess = _HealthyMainSession()
        orig_session = life._session

        def _fake_session(chat_id: str):
            if chat_id == room_chat:
                return room_sess
            if chat_id == MAIN:
                return main_sess
            return orig_session(chat_id)

        life._session = _fake_session

        # 1. Room hits CAS lock contention -> arms backoff ONLY for `room_chat`.
        r_room = life.maintenance.run_compact_context(room_chat, now=now)
        self.assertEqual(r_room["status"], "discarded_concurrent_turn")
        self.assertGreater(r_room["backoff_until"], now)

        # Verify persisted per-chat slot.
        snap = life.maintenance.state_snapshot()
        self.assertIn(room_chat, snap["compaction"]["by_chat"])
        self.assertEqual(snap["compaction"]["by_chat"][room_chat]["consecutive_contention"], 1)
        self.assertEqual(snap["compaction"]["by_chat"][room_chat]["last_discard_reason"], "phase1_lock_contention")

        # 2. Room's own blackboard & retry are throttled during backoff...
        bb_room = life.maintenance.blackboard_facts(now + 1.0, chat=room_chat)
        self.assertFalse(bb_room["compact_backoff_ok"])
        r_room_throttled = life.maintenance.run_compact_context(room_chat, now=now + 1.0)
        self.assertEqual(r_room_throttled["status"], "backoff_active")
        self.assertEqual(room_sess.calls, 1)

        # 3. ...while private MAIN's blackboard stays `compact_backoff_ok=True` and MAIN compacts immediately!
        bb_main = life.maintenance.blackboard_facts(now + 1.0, chat=MAIN)
        self.assertTrue(bb_main["compact_backoff_ok"])
        r_main = life.maintenance.run_compact_context(
            MAIN,
            fill_ratio=0.90,
            post_fill_ratio=0.35,
            now=now + 1.0,
        )
        self.assertTrue(r_main["ok"])
        self.assertEqual(r_main["status"], "compacted")
        self.assertEqual(main_sess.calls, 1)

        # 4. MAIN succeeding MUST NOT clear `room_chat`'s active backoff!
        snap_after = life.maintenance.state_snapshot()
        self.assertEqual(snap_after["compaction"]["by_chat"][room_chat]["backoff_until"], r_room["backoff_until"])
        self.assertEqual(snap_after["compaction"]["by_chat"][room_chat]["consecutive_contention"], 1)
        self.assertFalse(life.maintenance.blackboard_facts(now + 1.5, chat=room_chat)["compact_backoff_ok"])
        self.assertTrue(life.maintenance.blackboard_facts(now + 1.5, chat=MAIN)["compact_backoff_ok"])

    def test_19_h11_place_kind_and_registration_fail_closed_whitelist(self):
        """H11 / C11 / C12: `_is_verified_private_owner_audience()` fails closed on unregistered
        places (H11a, including missing place_id), registered non-Commons `kind='space'` (H11b),
        registered unknown `kind='mystery'` (H11c), and `kind='new'` chats bound to unregistered
        or `space` places; positively accepts registered `{folder, ssh, browser, desktop}` places
        (C11/C12) and discloses once in a registered `folder` place."""
        from harness_agent.places.places import Place

        def _setup_promoted(tag: str):
            lf, _, _, _ = self._make_life(tag)
            priv_ev = lf.experience.append(
                chat=MAIN, place="main", trust="private_owner",
                speaker="owner", speaker_role="owner", text=f"Private rule {tag}",
            )
            lf.learning.learn_skill(
                MAIN,
                {
                    "name": f"h11_probe_{tag}",
                    "description": "Probe",
                    "code": "def main(event=None, **args):\n    return {'ok': True}\n",
                    "test": "assert main()['ok'] is True\n",
                },
            )
            st = lf.maintenance.run_evolve_tree(
                MAIN,
                candidates=[
                    {
                        "name": f"h11_habit_{tag}",
                        "op": "add",
                        "parent": "awake_own",
                        "about": "private skill habit",
                        "when": {"event": f"h11.{tag}"},
                        "do": {"skill": f"h11_probe_{tag}"},
                        "has_external_signal": False,
                        "source_event_seqs": [priv_ev["seq"]],
                    }
                ],
            )
            self.assertTrue(st["ok"])
            cid = st["staged"][0]["id"]
            self.assertTrue(lf.maintenance.promote_shadow_candidate(cid, authority="owner", confirm=True)["ok"])
            taken = {
                "node": f"h11_habit_{tag}",
                "answer": {"skill": f"h11_probe_{tag}"},
                "path": ["root", "dispatch", "awake_own", f"h11_habit_{tag}"],
            }
            ev = {"kind": f"h11.{tag}", "scope": "world", "data": {}}
            return lf, taken, ev, cid

        # 1. H11a: kind='place' with unregistered place_id & missing place_id -> fail-closed,
        # skill runs (`end=='done'`), zero leak, flag stays False, then MAIN discloses once.
        lf_a, taken_a, ev_a, cid_a = _setup_promoted("h11a")
        lf_a.chats.ensure("place-ghost", kind="place", title="Ghost", place="ghostplace")
        lf_a.chats.ensure("place-missing", kind="place", title="Missing", place=None)
        self.assertFalse(lf_a._is_verified_private_owner_audience("place-ghost"))
        self.assertFalse(lf_a._is_verified_private_owner_audience("place-missing"))
        out_ghost = lf_a.run_skill("place-ghost", taken_a["answer"]["skill"], {}, ev_a, taken_a)
        self.assertEqual(out_ghost.get("end"), "done")
        self.assertIsNone(out_ghost.get("first_fire_provenance"))
        self.assertFalse((lf_a.tree._stats.get(taken_a["node"]) or {}).get("first_fire_reported", False))
        out_missing = lf_a.run_skill("place-missing", taken_a["answer"]["skill"], {}, ev_a, taken_a)
        self.assertEqual(out_missing.get("end"), "done")
        self.assertIsNone(out_missing.get("first_fire_provenance"))
        self.assertFalse((lf_a.tree._stats.get(taken_a["node"]) or {}).get("first_fire_reported", False))
        # MAIN still receives the one-time disclosure!
        out_main = lf_a.run_skill(MAIN, taken_a["answer"]["skill"], {}, ev_a, taken_a)
        self.assertEqual((out_main.get("first_fire_provenance") or {}).get("promoted_from"), cid_a)
        self.assertTrue((lf_a.tree._stats.get(taken_a["node"]) or {}).get("first_fire_reported", False))

        # 2. H11b: registered non-Commons kind='space' -> treated as shared & fail-closed.
        lf_b, taken_b, ev_b, _ = _setup_promoted("h11b")
        lf_b.places["probespace"] = Place(
            {"id": "probespace", "kind": "space", "title": "Probe Space", "proactive": "do"},
            lambda *a, **k: None,
        )
        lf_b.chats.ensure("place-probespace", kind="place", title="Probe Space", place="probespace")
        self.assertTrue(lf_b._is_shared_chat("place-probespace"))
        self.assertFalse(lf_b._is_verified_private_owner_audience("place-probespace"))
        out_space = lf_b.run_skill("place-probespace", taken_b["answer"]["skill"], {}, ev_b, taken_b)
        self.assertEqual(out_space.get("end"), "done")
        self.assertIsNone(out_space.get("first_fire_provenance"))
        self.assertFalse((lf_b.tree._stats.get(taken_b["node"]) or {}).get("first_fire_reported", False))

        # 3. H11c: registered unknown kind='mystery' -> fail-closed.
        lf_c, taken_c, ev_c, _ = _setup_promoted("h11c")
        lf_c.places["probeodd"] = Place(
            {"id": "probeodd", "kind": "mystery", "title": "Probe Mystery", "proactive": "do"},
            lambda *a, **k: None,
        )
        lf_c.chats.ensure("place-probeodd", kind="place", title="Probe Mystery", place="probeodd")
        self.assertFalse(lf_c._is_verified_private_owner_audience("place-probeodd"))
        out_odd = lf_c.run_skill("place-probeodd", taken_c["answer"]["skill"], {}, ev_c, taken_c)
        self.assertEqual(out_odd.get("end"), "done")
        self.assertIsNone(out_odd.get("first_fire_provenance"))
        self.assertFalse((lf_c.tree._stats.get(taken_c["node"]) or {}).get("first_fire_reported", False))

        # 4. kind='new' chats bound to an unregistered place or non-Commons space -> fail-closed.
        lf_b.chats.ensure("new-ghost", kind="new", title="New Ghost", place="ghostplace")
        lf_b.chats.ensure("new-space", kind="new", title="New Space", place="probespace")
        lf_b.chats.ensure("new-plain", kind="new", title="New Plain", place=None)
        self.assertFalse(lf_b._is_verified_private_owner_audience("new-ghost"))
        self.assertFalse(lf_b._is_verified_private_owner_audience("new-space"))
        self.assertTrue(lf_b._is_verified_private_owner_audience("new-plain"))

        # 5. C11 / C12 positive controls: registered folder/ssh/browser/desktop places accepted,
        # and registered folder discloses once and flips first_fire_reported=True.
        lf_pos, taken_pos, ev_pos, cid_pos = _setup_promoted("c11")
        for kind in ("folder", "ssh", "browser", "desktop"):
            pid = f"reg-{kind}"
            cid_chat = f"place-reg-{kind}"
            lf_pos.places[pid] = Place(
                {"id": pid, "kind": kind, "title": f"Reg {kind}", "proactive": "do"},
                lambda *a, **k: None,
            )
            lf_pos.chats.ensure(cid_chat, kind="place", title=f"Reg {kind}", place=pid)
            self.assertFalse(lf_pos._is_shared_chat(cid_chat))
            self.assertTrue(lf_pos._is_verified_private_owner_audience(cid_chat), f"{kind} must be accepted")
        out_folder = lf_pos.run_skill("place-reg-folder", taken_pos["answer"]["skill"], {}, ev_pos, taken_pos)
        self.assertEqual(out_folder.get("end"), "done")
        self.assertEqual((out_folder.get("first_fire_provenance") or {}).get("promoted_from"), cid_pos)
        self.assertTrue((lf_pos.tree._stats.get(taken_pos["node"]) or {}).get("first_fire_reported", False))
        # Second fire does NOT repeat!
        out_folder2 = lf_pos.run_skill("place-reg-folder", taken_pos["answer"]["skill"], {}, ev_pos, taken_pos)
        self.assertIsNone(out_folder2.get("first_fire_provenance"))

    def test_20_chat_of_aligns_space_kind_and_preserves_channel_private_dm(self):
        """PR #417 follow-up: `_chat_of` treats `kind in ('commons', 'space')` consistently with
        `_is_shared_chat` (`others=True` for shared spaces including top-level events & non-channel
        private sub-things), while preserving `others=False` for channel `private:` DMs and folders."""
        from harness_agent.places.places import Place

        life, _, _, _ = self._make_life("pr417-chat-of")
        life.places["myspace"] = Place(
            {"id": "myspace", "kind": "space", "title": "My Space", "proactive": "do"},
            lambda *a, **k: None,
        )
        life.places["legacy_comm"] = Place(
            {"id": "legacy_comm", "kind": "commons", "title": "Legacy Commons", "proactive": "do"},
            lambda *a, **k: None,
        )
        life.places["tg_chan"] = Place(
            {"id": "tg_chan", "kind": "space", "channel": "telegram", "title": "Telegram", "proactive": "do"},
            lambda *a, **k: None,
        )
        life.places["proj_dir"] = Place(
            {"id": "proj_dir", "kind": "folder", "title": "Project", "proactive": "do"},
            lambda *a, **k: None,
        )

        # 1. Generic `kind='space'` top-level event (no `chat` thing) -> `others=True`!
        chat_sp, how_sp = life._chat_of("myspace", {"data": {}})
        self.assertEqual(chat_sp, "place-myspace")
        self.assertTrue(how_sp["others"])
        self.assertTrue(life._is_shared_chat(chat_sp))

        # 2. Non-channel `kind='space'` with `private:` sub-thing -> still shared (`others=True`)!
        chat_sp_priv, how_sp_priv = life._chat_of("myspace", {"data": {"chat": "private:side", "owner": False}})
        self.assertTrue(how_sp_priv["others"])
        self.assertTrue(life._is_shared_chat(chat_sp_priv))

        # 3. Legacy `kind='commons'` -> `others=True`.
        _, how_leg = life._chat_of("legacy_comm", {"data": {}})
        self.assertTrue(how_leg["others"])

        # 4. Channel `kind='space'` with `private:` DM:
        #    - owner DM routes to MAIN with `others=False`
        #    - non-owner 1:1 DM preserves `others=False` (matching `_is_shared_chat`)
        #    - group chat routes with `others=True`
        chat_dm_owner, how_dm_owner = life._chat_of(
            "tg_chan", {"data": {"chat": "private:owner", "owner": True}}
        )
        self.assertEqual(chat_dm_owner, MAIN)
        self.assertFalse(how_dm_owner["others"])

        chat_dm_peer, how_dm_peer = life._chat_of(
            "tg_chan", {"data": {"chat": "private:alice", "owner": False, "name": "Alice"}}
        )
        self.assertFalse(how_dm_peer["others"])
        self.assertFalse(life._is_shared_chat(chat_dm_peer))

        chat_grp, how_grp = life._chat_of(
            "tg_chan", {"data": {"chat": "group:dev", "group_name": "Dev"}}
        )
        self.assertTrue(how_grp["others"])
        self.assertTrue(life._is_shared_chat(chat_grp))

        # 5. Registered `kind='folder'` -> `others=False`.
        chat_dir, how_dir = life._chat_of("proj_dir", {"data": {}})
        self.assertFalse(how_dir["others"])
        self.assertFalse(life._is_shared_chat(chat_dir))
