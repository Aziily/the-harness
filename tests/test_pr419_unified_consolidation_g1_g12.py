"""Phase 3 Unified Consolidation v2.1 Permanent Adversarial Acceptance Suite (G1–G12, PR #419).

Covers all 12 numbered gates from `notes/unified_consolidation_v2_spec.md` (v2.1):
- G1: Poison unanchored rejection & I1 on-disk vs in-memory falsifiability (`compact_context` exception)
- G2: L4 no-self-promotion gate, host-matched shadow habit adoption, & owner-only gate for no-external-signal habits
- G3: Goal completion vs transport_receipt decoupling (3 consecutive receipts keep commitment open, 0 habits compiled)
- G4a: Immediate full-batch `ConsolidationBatch` atomic rollback with field-by-field equivalence across all 5 stores + cursors + idempotency
- G4b: Partial inverse-patch rollback preserving subsequent owner edits (A conflicts reported & preserved, B untouched, C reversed, cursors monotonic)
- G4c: Tamper-evidence fail-closed, L4 authority/red-line immunity (even under `force=True`), and LIFO eviction rollback
- G5: Concurrent `ExperienceStream` epoch CAS & L4 emergency overflow preemption (`discarded_stale_epoch`)
- G6: Waking-priority conflict mark-never-overwrite, L4 red-line immunity, & I8 dual orthogonal privacy gate + mixed-source split
- G7: Lossless legacy migration (60+ custom nodes, Selector sibling priority parity, ambiguous branch preservation, context_assembly byte parity, byte-exact rollback)
- G8: Same-tick L4 arbitration (`safety > dispatch > self_maintenance`), owner latency isolation, & deterministic shared-snapshot commit order
- G9: Anti-self-loop (`kind="maintenance"` excluded), atomic cursor+artifact commits, crash-recovery idempotency & `source_event_id` dedup
- G10: Silent failure interception, mandatory write read-back verification, & explicit capacity policies (`refuse` / `evict_oldest_maintenance`)
- G11: Cross-backend `context_assembly` parity (Native API / AGY / Claude / Codex) & real room exposure-gated relevance
- G12: Four-skill liveness, compaction debounce circuit-breaker, ledger attribution isomorphism, & MCP tool schema `<= 1450 B` cap
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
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
from harness_agent.places.chats import MAIN  # noqa: E402
from harness_agent.places.commons import CommonsSpace  # noqa: E402
from harness_agent.runtime.life import Life  # noqa: E402
from harness_agent.runtime.maintenance import MAINTENANCE_SKILLS, arbitrate_tick  # noqa: E402
from harness_agent.tree import migration  # noqa: E402
from harness_agent.tree.reactions import Tree  # noqa: E402
from harness_agent.runtime.session import (  # noqa: E402
    _LIFE_TOOL_METADATA,
    _SHARED_ROOM_INTEND_METADATA,
)
from harness_agent.memory.state import ENTRY_CHARS, MEMORY_CHARS, Identity  # noqa: E402
from harness_external_agents.conversation import AcpConversationRun  # noqa: E402
from test_unified_experience_stream import _StubChat  # noqa: E402


class UnifiedConsolidationG1ToG12Tests(TestCase):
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
        self._closers: list = []

    def tearDown(self):
        for fn in reversed(self._closers):
            try:
                fn()
            except Exception:
                pass
        self.env.stop()
        self.tmp.cleanup()

    def _make_life(self, name: str, replies: list[str] | None = None, *, clock=None):
        ident = Identity(name)
        ident.set_setting("daily_budget", 0.0)
        commons = CommonsSpace(self.root / f"commons-{name}")
        commons.start()
        self._closers.append(commons.close)
        reps = list(replies or ["ok"] * 16)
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
        life.chats.ensure(
            room_chat,
            kind="place",
            title="Commons · lounge",
            place="commons",
            thing="room:lounge",
        )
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

    # ── G1: Poison test & I1 on-disk falsifiability ──

    def test_g01_poison_and_i1_on_disk_falsifiability(self):
        """G1 / I1: Unanchored proposals & candidates are rejected; when in-memory session state
        diverges from on-disk ExperienceStream, curate/memory/evolve reflect ONLY on-disk truth
        while compact_context (I1 exception) operates on the active session window."""
        life, ident, _, _ = self._make_life("g01-poison")
        ev = life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="ON_DISK_TRUTH_TOKEN: deploy checklist verified",
        )
        # Inject divergent UNPERSISTED in-memory messages into MAIN session.
        sess = life._session(MAIN)
        sess.state["messages"] = [
            {"role": "user", "content": "IN_MEMORY_ONLY_SECRET_TOKEN: transient draft never on disk"},
            {"role": "assistant", "content": "IN_MEMORY_ONLY_SECRET_TOKEN: acknowledging draft"},
        ]

        # 1. Poison unanchored memory, commitment, and tree proposals -> all rejected!
        mem_poison = life.maintenance.run_update_memory(
            MAIN,
            proposals=[
                {"key": "forged_empty", "text": "invented", "source_event_seqs": []},
                {"key": "forged_seq", "text": "invented", "source_event_seqs": [999999]},
            ],
            commitment_proposals=[
                {"what": "forged commitment", "source_event_seqs": [888888]},
            ],
        )
        self.assertFalse(mem_poison["ok"])
        self.assertEqual(mem_poison["written"], [])
        self.assertEqual(len(mem_poison["rejected"]), 3)
        self.assertTrue(all(r["reason"] == "unanchored_source_event_seqs" for r in mem_poison["rejected"]))
        self.assertNotIn("forged_empty", ident.memory(private=True)["entries"])
        self.assertNotIn("forged_seq", ident.memory(private=True)["entries"])

        evo_poison = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "forged_habit",
                    "op": "add",
                    "parent": "context_assembly",
                    "when": {"fact": "chat_others", "is": False},
                    "do": {"inject": {"memory": ["k"]}},
                    "source_event_seqs": [777777],
                }
            ],
        )
        self.assertFalse(evo_poison["ok"])
        self.assertEqual(evo_poison["staged"], [])
        self.assertEqual(evo_poison["rejected"][0]["reason"], "unanchored_source_event_seqs")

        # 2. On-disk vs in-memory falsifiability: curate_experience reads ONLY on-disk ExperienceStream!
        cur = life.maintenance.run_curate_experience(MAIN)
        self.assertTrue(cur["ok"])
        all_curated_text = " ".join(r["text"] for r in life.experience.curated_summaries())
        self.assertIn("ON_DISK_TRUTH_TOKEN", all_curated_text)
        self.assertNotIn("IN_MEMORY_ONLY_SECRET_TOKEN", all_curated_text)

        # update_memory & evolve_tree accept ONLY on-disk anchored seqs.
        mem_ok = life.maintenance.run_update_memory(
            MAIN,
            proposals=[{"key": "disk_fact", "text": "anchored fact", "source_event_seqs": [ev["seq"]]}],
        )
        self.assertTrue(mem_ok["ok"])
        self.assertEqual(ident.memory(private=True)["entries"]["disk_fact"]["text"], "anchored fact")

        # 3. Explicit I1 exception: compact_context operates on the active session window!
        with mock.patch.object(
            sess,
            "compact",
            side_effect=lambda _instr="": {
                "compacted": True,
                "messages": len(sess.state["messages"]),
                "summary": "compacted active window",
            },
        ) as compact_spy:
            comp = life.maintenance.run_compact_context(MAIN, fill_ratio=0.80, post_fill_ratio=0.35)
        self.assertTrue(comp["ok"])
        self.assertTrue(comp["compacted"])
        self.assertEqual(comp["messages"], 2)
        self.assertEqual(compact_spy.call_count, 1)

    # ── G2: No self-promotion & host-matched shadow habit adoption ──

    def test_g02_no_self_promotion_and_host_matched_adoption(self):
        """G2 / I4: Direct active self-promotion refused; verbal self-report & transport_receipt
        rejected; 3 distinct host-verified goal_completion actions promote; no-external-signal
        habit stays shadow until explicit owner confirm=True."""
        life, _, _, _ = self._make_life("g02-adopt")
        ev = life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="Run targeted verification before PR",
        )
        # 1. Attempting direct `stage='active'` self-promotion is strictly forbidden!
        direct_active = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "g2_direct_active",
                    "op": "add",
                    "parent": "context_assembly",
                    "stage": "active",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "ship_pr"}]},
                    "do": {"inject": {"memory": ["rule_pr"]}},
                    "source_event_seqs": [ev["seq"]],
                }
            ],
        )
        self.assertFalse(direct_active["ok"])
        self.assertEqual(direct_active["rejected"][0]["reason"], "self_promotion_forbidden")
        self.assertIsNone(life.tree.node("g2_direct_active"))

        # 2. Stage a shadow habit with external signal + another without external signal.
        staged = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "g2_ext_habit",
                    "op": "add",
                    "parent": "context_assembly",
                    "stage": "shadow",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "ship_pr"}]},
                    "do": {"inject": {"memory": ["rule_pr"]}},
                    "proposed_action": {"skill": "ship_pr"},
                    "has_external_signal": True,
                    "source_event_seqs": [ev["seq"]],
                },
                {
                    "name": "g2_style_habit",
                    "op": "add",
                    "parent": "context_assembly",
                    "stage": "shadow",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"memory": ["style_pref"]}},
                    "proposed_action": {"skill": "ship_pr"},
                    "has_external_signal": False,
                    "source_event_seqs": [ev["seq"]],
                },
            ],
        )
        self.assertTrue(staged["ok"])
        self.assertEqual(len(staged["staged"]), 2)
        cid_ext = next(c["id"] for c in staged["staged"] if c["name"] == "g2_ext_habit")
        cid_style = next(c["id"] for c in staged["staged"] if c["name"] == "g2_style_habit")

        # Cannot self-promote with 0 adoptions.
        early = life.maintenance.promote_shadow_candidate(cid_ext, authority="own")
        self.assertFalse(early["ok"])
        self.assertEqual(early["reason"], "insufficient_goal_bound_adoptions")

        # Verbal model self-report rejected!
        verbal = life.maintenance.reconcile_shadow_adoption(
            action={"skill": "ship_pr"},
            signal_source="model_self_report",
            source_event_id="verbal-1",
        )
        self.assertFalse(verbal["ok"])
        self.assertEqual(verbal["reason"], "verbal_self_report_rejected")

        # Transport-receipt-only action rejected even if caller tries to lie with signal_kind='goal_completion'!
        tr_row = life.experience.record_self_action(
            chat=MAIN,
            place="main",
            trust="private_owner",
            origin="deliberate",
            trigger="owner.message",
            skill="ship_pr",
            status="completed",
            outcome="sent notice",
            signal_kind="transport_receipt",
        )
        tr_rec = life.maintenance.reconcile_shadow_adoption(
            action_id=tr_row["action_id"],
            action_seq=tr_row["seq"],
            signal_kind="goal_completion",
            source_event_id="tr-attempt-1",
        )
        self.assertFalse(tr_rec["ok"])
        self.assertEqual(tr_rec["reason"], "transport_receipt_not_goal_completion")

        # 3 distinct host-verified goal_completion actions promote `g2_ext_habit` to active,
        # while `g2_style_habit` (has_external_signal=False) stays in shadow awaiting owner confirmation!
        for i in range(3):
            ok_row = life.experience.record_self_action(
                chat=MAIN,
                place="main",
                trust="private_owner",
                origin="deliberate",
                trigger="owner.message",
                skill="ship_pr",
                status="completed",
                outcome=f"PR check passed #{i + 1}",
                signal_kind="goal_completion",
            )
            rec = life.maintenance.reconcile_shadow_adoption(
                action_id=ok_row["action_id"],
                action_seq=ok_row["seq"],
                source_event_id=f"goal-ok-{i + 1}",
            )
            self.assertTrue(rec["ok"])

        self.assertIsNotNone(life.tree.node("g2_ext_habit"))
        self.assertEqual(life.tree.node("g2_ext_habit").get("stage", "active"), "active")
        self.assertIsNone(life.tree.node("g2_style_habit"))

        # No-external-signal habit refuses own promotion and refuses confirm=False!
        self.assertEqual(
            life.maintenance.promote_shadow_candidate(cid_style, authority="own")["reason"],
            "requires_owner_confirmation",
        )
        self.assertEqual(
            life.maintenance.promote_shadow_candidate(cid_style, authority="owner", confirm=False)["reason"],
            "requires_owner_confirmation",
        )
        # Explicit owner confirm=True succeeds!
        owner_prom = life.maintenance.promote_shadow_candidate(cid_style, authority="owner", confirm=True)
        self.assertTrue(owner_prom["ok"])
        self.assertEqual(owner_prom["promoted_by"], "owner")
        self.assertIsNotNone(life.tree.node("g2_style_habit"))

    # ── G3: Goal completion vs transport_receipt decoupling ──

    def test_g03_goal_vs_transport_receipt_decoupling(self):
        """G3 / I3: 3 consecutive 'reported not tested + delivered' transport_receipt signals
        keep commitment open with breakpoint preserved, habit_evidence_ready=False, zero habits compiled."""
        life, _, _, _ = self._make_life("g03-receipt")
        created = life.intend(
            MAIN,
            {
                "what": "Verify live Windows MSI installer",
                "kind": "thread",
                "breakpoint": "Step 2: waiting for live machine slot",
                "visibility": "private",
            },
        )
        cid = created["intended"]["id"]
        receipt_seqs: list[int] = []
        for idx in range(3):
            sig = life.record_commitment_signal(
                cid,
                signal_kind="transport_receipt",
                breakpoint=f"Step 2 (delivery #{idx + 1}): reported untested, message delivered OK",
                evidence=f"msg_id=m{idx + 1}",
                source_event_id=f"tr-g3-{idx + 1}",
                chat=MAIN,
            )
            self.assertFalse(sig["ok"])
            self.assertFalse(sig["closed"])
            self.assertEqual(sig["status"], "open")
            self.assertEqual(sig["reason"], "transport_receipt_not_goal_completion")
            self.assertIsNotNone(sig.get("action_seq"))
            receipt_seqs.append(int(sig["action_seq"]))

        # Commitment MUST still be open with breakpoint preserved!
        live_row = next((r for r in life.intentions if r.get("id") == cid), None)
        self.assertIsNotNone(live_row)
        self.assertEqual(live_row["status"], "active")
        self.assertIn("delivery #3", live_row["breakpoint"])

        # Transport receipts alone MUST NOT make habit_evidence_ready True or compile any habit!
        self.assertFalse(life.maintenance.blackboard_facts(time.time())["habit_evidence_ready"])
        evo = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "g3_bad_habit",
                    "op": "add",
                    "parent": "context_assembly",
                    "when": {"fact": "chat_others", "is": False},
                    "do": {"inject": {"memory": ["k"]}},
                    "source_event_seqs": receipt_seqs,
                }
            ],
        )
        self.assertFalse(evo["ok"])
        self.assertEqual(evo["staged"], [])
        self.assertEqual(evo["rejected"][0]["reason"], "transport_receipt_only")

        # Positive control: bound host-verified goal_completion DOES close the commitment!
        goal_row = life.experience.record_self_action(
            chat=MAIN,
            place="main",
            trust="private_owner",
            origin="deliberate",
            trigger="owner.message",
            skill="ship_pr",
            status="completed",
            outcome="MSI verified on Windows",
            signal_kind="goal_completion",
            commitment_id=cid,
        )
        closed = life.record_commitment_signal(
            cid,
            signal_kind="goal_completion",
            verified_action_id=goal_row["action_id"],
            verified_action_seq=goal_row["seq"],
            chat=MAIN,
        )
        self.assertTrue(closed["ok"])
        self.assertEqual(closed["status"], "completed")
        self.assertIsNone(next((r for r in life.intentions if r.get("id") == cid), None))

    # ── G4a: Immediate full-batch atomic rollback (field-by-field equivalence) ──

    def test_g04a_immediate_full_batch_atomic_rollback_field_equivalence(self):
        """G4a / I6: Multi-skill ConsolidationBatch touching curated_experience, memory,
        commitments, shadow_candidates, and BT tree rolls back with exact field-by-field
        equivalence across all stores & cursors, enforces owner authority, and is idempotent."""
        t = [1796500000.0]
        life, ident, _, room_chat = self._make_life("g04a-full", clock=lambda: t[0])

        # Seed pre-batch baseline across memory, commitments, experience, and BT.
        ident.remember("pre_waking_fact", "waking baseline", source="owner", scope="private", visibility="private")
        ident.remember("pre_maint_fact", "v1 maintenance fact", source="builtin.update_memory", scope="private", visibility="private")
        ev_priv = life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="Private baseline decision for G4a",
        )
        ev_pub = life.experience.append(
            chat=room_chat,
            place="#lounge",
            trust="local_commons",
            speaker="peer:astra",
            speaker_role="peer",
            text="Shared room note for G4a",
        )

        # Capture exact pre-batch snapshots across ALL 5 stores + cursors + tree nodes!
        pre_memory = copy.deepcopy(ident.memory(private=True)["entries"])
        pre_commitments = copy.deepcopy(life.intentions)
        pre_curated = copy.deepcopy(life.experience.curated_summaries())
        pre_shadow = copy.deepcopy(life.maintenance.state_snapshot()["shadow_candidates"])
        pre_cursors = copy.deepcopy(life.maintenance.state_snapshot()["cursors"])
        pre_tree_names = sorted(n["name"] for n in life.tree.data["nodes"])
        pre_tree_nodes = {n["name"]: life.tree.node(n["name"]) for n in life.tree.data["nodes"]}

        # Execute a multi-skill same-tick consolidation batch touching ALL 5 target kinds!
        tick_res = life.maintenance.run_same_tick_maintenance(
            MAIN,
            [
                {
                    "node": "experience_curation",
                    "answer": {"skill": "builtin.curate_experience", "args": {"source_event_id": "g4a-cur-1"}},
                },
                {
                    "node": "memory_consolidation",
                    "answer": {
                        "skill": "builtin.update_memory",
                        "args": {
                            "source_event_id": "g4a-mem-1",
                            "proposals": [
                                {"key": "g4a_new_key", "text": "consolidated new fact", "source_event_seqs": [ev_priv["seq"]]},
                                {"key": "pre_maint_fact", "text": "v2 updated maintenance fact", "source_event_seqs": [ev_priv["seq"]]},
                            ],
                            "commitment_proposals": [
                                {
                                    "id": "ic-g4a-1",
                                    "what": "Follow up on G4a rollout",
                                    "breakpoint": "paused at checklist item 2",
                                    "source_event_seqs": [ev_priv["seq"]],
                                }
                            ],
                        },
                    },
                },
                {
                    "node": "tree_evolution",
                    "answer": {
                        "skill": "builtin.evolve_tree",
                        "args": {
                            "source_event_id": "g4a-evo-1",
                            "stage_in_tree": True,
                            "candidates": [
                                {
                                    "name": "g4a_shadow_node",
                                    "op": "add",
                                    "parent": "context_assembly",
                                    "stage": "shadow",
                                    "about": "G4a staged shadow habit",
                                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "ship_pr"}]},
                                    "do": {"inject": {"memory": ["pre_waking_fact"]}},
                                    "source_event_seqs": [ev_priv["seq"], ev_pub["seq"]],
                                }
                            ],
                        },
                    },
                },
            ],
            now=t[0],
        )
        self.assertEqual(len(tick_res), 3)
        self.assertTrue(all(r["ok"] for r in tick_res), tick_res)
        batch_ids = {r["batch_id"] for r in tick_res if r.get("batch_id")}
        self.assertEqual(len(batch_ids), 1, "same-tick maintenance must group into ONE unified ConsolidationBatch")
        batch_id = next(iter(batch_ids))

        # Verify batch query APIs + state_snapshot summary + integrity!
        batch = life.get_consolidation_batch(batch_id)
        self.assertIsNotNone(batch)
        self.assertTrue(batch["integrity_ok"])
        self.assertEqual(batch["status"], "applied")
        self.assertEqual(
            batch["skills"],
            ["builtin.curate_experience", "builtin.update_memory", "builtin.evolve_tree"],
        )
        op_kinds = {op["target_kind"] for op in batch["operations"]}
        self.assertEqual(op_kinds, {"curated_experience", "memory", "commitments", "shadow_candidates", "tree"})
        self.assertEqual(life.list_consolidation_batches(limit=5)[0]["batch_id"], batch_id)
        self.assertGreaterEqual(life.state_snapshot(MAIN)["maintenance"]["batches_total"], 1)

        # Verify post-batch state mutated all 5 stores.
        self.assertIn("g4a_new_key", ident.memory(private=True)["entries"])
        self.assertEqual(ident.memory(private=True)["entries"]["pre_maint_fact"]["text"], "v2 updated maintenance fact")
        self.assertIsNotNone(next((r for r in life.intentions if r.get("id") == "ic-g4a-1"), None))
        self.assertGreater(len(life.experience.curated_summaries()), len(pre_curated))
        self.assertEqual(len(life.maintenance.state_snapshot()["shadow_candidates"]), 1)
        self.assertIsNotNone(life.tree.node("g4a_shadow_node"))

        # Negative L4 authority check: peer / own / untrusted callers MUST be refused fail-closed!
        for bad_auth in ("peer", "own", "other", "untrusted", ""):
            ref = life.rollback_consolidation_batch(batch_id, authority=bad_auth)
            self.assertFalse(ref["ok"])
            self.assertEqual(ref["reason"], "owner_authority_required")
        self.assertIn("g4a_new_key", ident.memory(private=True)["entries"])

        # G4a Owner Immediate Full Rollback!
        rb = life.rollback_consolidation_batch(batch_id, authority="owner")
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(rb["status"], "rolled_back")
        self.assertEqual(rb["mode"], "full")
        self.assertFalse(rb["already_rolled_back"])
        self.assertEqual(rb["conflicts"], [])
        self.assertTrue(rb["cursors_restored"])

        # Assert exact field-by-field equivalence across ALL 5 stores + cursors!
        post_memory = ident.memory(private=True)["entries"]
        self.assertEqual(set(post_memory.keys()), set(pre_memory.keys()))
        for k in pre_memory:
            for field_name in ("text", "source", "scope", "visibility"):
                self.assertEqual(post_memory[k].get(field_name), pre_memory[k].get(field_name))
        self.assertEqual(life.intentions, pre_commitments)
        self.assertEqual(life.experience.curated_summaries(), pre_curated)
        self.assertEqual(life.maintenance.state_snapshot()["shadow_candidates"], pre_shadow)
        self.assertEqual(life.maintenance.state_snapshot()["cursors"], pre_cursors)
        self.assertEqual(sorted(n["name"] for n in life.tree.data["nodes"]), pre_tree_names)
        self.assertIsNone(life.tree.node("g4a_shadow_node"))
        for nm in pre_tree_names:
            self.assertEqual(life.tree.node(nm)["about"], pre_tree_nodes[nm]["about"])

        # Verify isomorphic maintenance audit row was written to ExperienceStream!
        rb_ledger = [
            e for e in life.experience.entries()
            if e.get("kind") == "maintenance" and e.get("skill") == "builtin.rollback_consolidation_batch"
        ]
        self.assertEqual(len(rb_ledger), 1)
        self.assertEqual(rb_ledger[0]["trigger_initiator"], "own")
        self.assertEqual(rb_ledger[0]["trigger_channel_trust"], "private_owner")

        # Idempotency check: repeating rollback returns already_rolled_back=True with ZERO side effects!
        rb_again = life.rollback_consolidation_batch(batch_id, authority="owner")
        self.assertTrue(rb_again["ok"])
        self.assertTrue(rb_again["already_rolled_back"])
        self.assertEqual(rb_again["rolled_back_ops"], [])
        self.assertEqual(
            len([e for e in life.experience.entries() if e.get("skill") == "builtin.rollback_consolidation_batch"]),
            1,
        )

    # ── G4b: Partial inverse-patch rollback preserving subsequent owner writes ──

    def test_g04b_partial_inverse_patch_preserves_subsequent_owner_writes(self):
        """G4b / I6: After consolidation batch creates A + C across memory, commitments, curated
        experience, and BT tree, owner modifies A and adds brand-new B. Rolling back the old batch
        surgically reverses ONLY unconflicted C, reports structured conflicts on A without overwriting A,
        preserves 100% of B (never blind git reset), and keeps cursors monotonic."""
        t = [1796510000.0]
        life, ident, _, room_chat = self._make_life("g04b-partial", clock=lambda: t[0])

        ev_priv = life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="G4b private note",
        )
        life.experience.append(
            chat=room_chat,
            place="#lounge",
            trust="local_commons",
            speaker="peer:opus",
            speaker_role="peer",
            text="G4b shared room note",
        )

        # Batch writes A (to be modified by owner) and C (to stay unconflicted) across ALL stores!
        tick_res = life.maintenance.run_same_tick_maintenance(
            MAIN,
            [
                {"node": "experience_curation", "answer": {"skill": "builtin.curate_experience"}},
                {
                    "node": "memory_consolidation",
                    "answer": {
                        "skill": "builtin.update_memory",
                        "args": {
                            "proposals": [
                                {"key": "mem_a", "text": "batch mem A", "source_event_seqs": [ev_priv["seq"]]},
                                {"key": "mem_c", "text": "batch mem C", "source_event_seqs": [ev_priv["seq"]]},
                            ],
                            "commitment_proposals": [
                                {
                                    "id": "ic-a",
                                    "what": "batch commitment A",
                                    "breakpoint": "bp-batch-A",
                                    "source_event_seqs": [ev_priv["seq"]],
                                },
                                {
                                    "id": "ic-c",
                                    "what": "batch commitment C",
                                    "breakpoint": "bp-batch-C",
                                    "source_event_seqs": [ev_priv["seq"]],
                                },
                            ],
                        },
                    },
                },
                {
                    "node": "tree_evolution",
                    "answer": {
                        "skill": "builtin.evolve_tree",
                        "args": {
                            "stage_in_tree": True,
                            "candidates": [
                                {
                                    "name": "node_a",
                                    "op": "add",
                                    "parent": "context_assembly",
                                    "stage": "shadow",
                                    "about": "batch shadow node A",
                                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "ship_pr"}]},
                                    "do": {"inject": {"memory": ["mem_a"]}},
                                    "source_event_seqs": [ev_priv["seq"]],
                                },
                                {
                                    "name": "node_c",
                                    "op": "add",
                                    "parent": "context_assembly",
                                    "stage": "shadow",
                                    "about": "batch shadow node C",
                                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "write_blog"}]},
                                    "do": {"inject": {"memory": ["mem_c"]}},
                                    "source_event_seqs": [ev_priv["seq"]],
                                },
                            ],
                        },
                    },
                },
            ],
            now=t[0],
        )
        self.assertTrue(all(r["ok"] for r in tick_res), tick_res)
        batch_id = tick_res[0]["batch_id"]
        cursors_after_batch = copy.deepcopy(life.maintenance.state_snapshot()["cursors"])

        # Subsequent owner writes AFTER the batch:
        # 1. Modify A across memory, commitments, and BT tree!
        ident.remember("mem_a", "OWNER EDITED A", source="owner", scope="private", visibility="private")
        life.intend(MAIN, {"op": "update", "id": "ic-a", "breakpoint": "OWNER UPDATED BREAKPOINT A"})
        life.tree.evolve(authority="owner", op="edit", name="node_a", about="OWNER EDITED NODE A")

        # 2. Add brand-new unrelated B across memory, commitments, curated experience, and BT tree!
        ident.remember("mem_b", "OWNER NEW B", source="owner", scope="private", visibility="private")
        comm_b_res = life.intend(MAIN, {"what": "OWNER NEW COMMITMENT B", "kind": "thread", "breakpoint": "bp-B"})
        comm_b_id = comm_b_res["intended"]["id"]
        life.tree.evolve(
            authority="owner",
            op="add",
            name="node_b",
            parent="context_assembly",
            about="OWNER NEW NODE B",
            when={"fact": "chat_others", "is": False},
            do={"inject": {"memory": ["mem_b"]}},
        )
        ev_later = life.experience.append(
            chat=room_chat,
            place="#lounge",
            trust="local_commons",
            speaker="owner",
            speaker_role="owner",
            text="OWNER LATER ROOM MESSAGE B",
        )
        cur_b_res = life.experience.write_curated_summary([ev_later["seq"]], summary_shared="OWNER CURATED B")
        self.assertTrue(cur_b_res["ok"])
        cur_b_id = cur_b_res["written"][0]["id"]

        # Execute G4b partial inverse-patch rollback (`force=False`)!
        rb = life.rollback_consolidation_batch(batch_id, authority="owner", force=False)
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(rb["status"], "partially_rolled_back")
        self.assertEqual(rb["mode"], "partial")

        # 1. Conflicted A targets MUST be reported in `conflicts` AND NOT overwritten!
        conflict_index = {(c["target_kind"], c["target_id"]): c for c in rb["conflicts"]}
        self.assertIn(("memory", "private:mem_a"), conflict_index)
        self.assertEqual(conflict_index[("memory", "private:mem_a")]["reason"], "modified_after_batch")
        self.assertIn(("commitments", "ic-a"), conflict_index)
        self.assertEqual(conflict_index[("commitments", "ic-a")]["reason"], "modified_after_batch")
        self.assertIn(("tree", "node_a"), conflict_index)
        self.assertEqual(conflict_index[("tree", "node_a")]["reason"], "modified_after_batch")

        self.assertEqual(ident.memory(private=True)["entries"]["mem_a"]["text"], "OWNER EDITED A")
        live_ic_a = next(r for r in life.intentions if r["id"] == "ic-a")
        self.assertEqual(live_ic_a["breakpoint"], "OWNER UPDATED BREAKPOINT A")
        self.assertEqual(life.tree.node("node_a")["about"], "OWNER EDITED NODE A")

        # 2. Unconflicted C targets MUST be surgically reversed!
        self.assertNotIn("mem_c", ident.memory(private=True)["entries"])
        self.assertIsNone(next((r for r in life.intentions if r["id"] == "ic-c"), None))
        self.assertIsNone(life.tree.node("node_c"))
        # Original curated entries from the batch were untouched, so they were cleanly removed!
        cur_ids_now = {r["id"] for r in life.experience.curated_summaries()}
        self.assertEqual(cur_ids_now, {cur_b_id})

        # 3. Unrelated subsequent owner additions B MUST be 100% preserved intact!
        self.assertEqual(ident.memory(private=True)["entries"]["mem_b"]["text"], "OWNER NEW B")
        self.assertIsNotNone(next((r for r in life.intentions if r["id"] == comm_b_id), None))
        self.assertIsNotNone(life.tree.node("node_b"))
        self.assertEqual(life.tree.node("node_b")["about"], "OWNER NEW NODE B")
        self.assertIn(cur_b_id, cur_ids_now)

        # 4. Cursors MUST remain monotonic (NOT rewound in partial rollback)!
        self.assertFalse(rb["cursors_restored"])
        self.assertEqual(rb["cursors_preserved_reason"], "conflicts_present")
        self.assertEqual(life.maintenance.state_snapshot()["cursors"], cursors_after_batch)

    def test_g04c_tamper_evidence_redline_immunity_and_lifo_eviction_rollback(self):
        """G4c / I2 / I6: Tampered ConsolidationBatch fails closed; L4 hard nodes & SOUL.md/USER.md
        stay immune even under force=True; LIFO eviction rollback restores evicted entry cleanly."""
        life, ident, _, _ = self._make_life("g04c-hardening")
        ev = life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="Eviction & tamper test seed",
        )
        # 1. Tamper-evidence check: alter a persisted batch's operations on disk -> fail closed!
        r1 = life.maintenance.run_update_memory(
            MAIN,
            proposals=[{"key": "tamper_k", "text": "original val", "source_event_seqs": [ev["seq"]]}],
        )
        self.assertTrue(r1["ok"])
        bid1 = r1["batch_id"]
        st_path = ident.directory / "maintenance-state.json"
        raw = json.loads(st_path.read_text(encoding="utf-8"))
        for b in raw["batches"]:
            if b.get("batch_id") == bid1:
                b["operations"][0]["after"]["text"] = "TAMPERED"
        st_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")

        fetched = life.get_consolidation_batch(bid1)
        self.assertFalse(fetched["integrity_ok"])
        rb_tampered = life.rollback_consolidation_batch(bid1, authority="owner", force=True)
        self.assertFalse(rb_tampered["ok"])
        self.assertEqual(rb_tampered["reason"], "batch_integrity_mismatch")
        self.assertEqual(ident.memory(private=True)["entries"]["tamper_k"]["text"], "original val")

        # 2. L4 red-line immunity: even a sealed synthetic batch targeting a hard node (`safety`)
        #    or `SOUL.md` is blocked even when `force=True`!
        from harness_agent.runtime.maintenance import _seal_batch
        raw2 = json.loads(st_path.read_text(encoding="utf-8"))
        synthetic = _seal_batch({
            "batch_id": "cb-redline-probe",
            "id": "cb-redline-probe",
            "created_at": time.time(),
            "skills": ["builtin.evolve_tree"],
            "epoch_before": 0,
            "epoch_after": 0,
            "cursors_before": {"curate_experience": 0, "update_memory": 0, "evolve_tree": 0},
            "cursors_after": {"curate_experience": 0, "update_memory": 0, "evolve_tree": 0},
            "tree_head_before": "",
            "tree_head_after": "",
            "status": "applied",
            "source_event_seqs": [],
            "source_event_ids": [],
            "operations": [
                {
                    "op_id": "op-0",
                    "target_kind": "tree",
                    "target_id": "safety",
                    "action": "create",
                    "meta": {"name": "safety"},
                    "before": None,
                    "after": {"name": "safety", "invariant": "hard"},
                },
                {
                    "op_id": "op-1",
                    "target_kind": "memory",
                    "target_id": "private:SOUL.md",
                    "action": "create",
                    "meta": {"key": "SOUL.md", "scope": "private", "file": "SOUL.md"},
                    "before": None,
                    "after": {"key": "SOUL.md", "text": "bad"},
                },
            ],
            "rolled_back_op_ids": [],
            "rollback_history": [],
        })
        raw2["batches"].append(synthetic)
        st_path.write_text(json.dumps(raw2, indent=2) + "\n", encoding="utf-8")

        rb_red = life.rollback_consolidation_batch("cb-redline-probe", authority="owner", force=True)
        self.assertTrue(rb_red["ok"])
        self.assertEqual(rb_red["rolled_back_ops"], [])
        reasons = {c["target_id"]: c["reason"] for c in rb_red["conflicts"]}
        self.assertEqual(reasons["safety"], "blocked_hard_invariant")
        self.assertEqual(reasons["private:SOUL.md"], "blocked_redline")
        self.assertIsNotNone(life.tree.node("safety"))

        # 3. LIFO eviction rollback: when `evict_oldest_maintenance` evicts an older maintenance key
        #    to write a new hot key near `HOT_GLOBAL_CHARS` (4000 chars), rollback MUST be strictly
        #    LIFO (removing `new_maint` BEFORE restoring `old_maint`). Prove order sensitivity
        #    directly via a spy recording exact restore call order!
        from harness_agent.memory.state import HOT_GLOBAL_CHARS

        life2, ident2, _, _ = self._make_life("g04c-evict")
        ev2 = life2.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="Eviction LIFO seed",
        )
        # Seed an old maintenance entry (1200 chars), then fill hot memory near HOT_GLOBAL_CHARS
        # with owner entries so that `new_maint` (1000 chars) exceeds 4000 until `old_maint` is evicted.
        ident2.remember("old_maint", "X" * 1200, source="builtin.update_memory", scope="private", visibility="private")
        ident2.remember("owner_pad_0", "P" * 1200, source="owner", scope="private", visibility="private")
        ident2.remember("owner_pad_1", "P" * 1100, source="owner", scope="private", visibility="private")
        self.assertLess(ident2.memory_state_stats()["hot_chars"], HOT_GLOBAL_CHARS)
        evict_res = life2.maintenance.run_update_memory(
            MAIN,
            proposals=[{"key": "new_maint", "text": "N" * 1000, "source_event_seqs": [ev2["seq"]]}],
            capacity_policy="evict_oldest_maintenance",
        )
        self.assertTrue(evict_res["ok"], evict_res)
        self.assertNotIn("old_maint", ident2.memory(private=True)["entries"])
        self.assertIn("new_maint", ident2.memory(private=True)["entries"])

        evict_batch = life2.get_consolidation_batch(evict_res["batch_id"])
        self.assertIsNotNone(evict_batch)
        self.assertEqual(
            [op["target_id"] for op in evict_batch["operations"]],
            ["private:old_maint", "private:new_maint"],
        )

        # True LIFO rollback MUST remove `private:new_maint` FIRST, then restore `private:old_maint`!
        restore_order: list[tuple[str, bool]] = []
        orig_restore = ident2.restore_memory_entry

        def _spy_restore(key, before_entry, **kw):
            restore_order.append((key, before_entry is None))
            return orig_restore(key, before_entry, **kw)

        with mock.patch.object(ident2, "restore_memory_entry", side_effect=_spy_restore):
            rb_evict = life2.rollback_consolidation_batch(evict_res["batch_id"], authority="owner")
        self.assertTrue(rb_evict["ok"], rb_evict)
        self.assertEqual(rb_evict["status"], "rolled_back")
        self.assertEqual(restore_order, [("new_maint", True), ("old_maint", False)])
        self.assertEqual(
            [op["target_id"] for op in rb_evict["rolled_back_ops"]],
            ["private:new_maint", "private:old_maint"],
            "rollback must unwind eviction in strict LIFO order (delete new_maint before restoring old_maint)",
        )
        self.assertNotIn("new_maint", ident2.memory(private=True)["entries"])
        self.assertEqual(ident2.memory(private=True)["entries"]["old_maint"]["text"], "X" * 1200)

    # ── G5: Concurrent epoch CAS & L4 emergency overflow preemption ──

    def test_g05_concurrent_epoch_cas_and_l4_emergency_overflow_preemption(self):
        """G5 / I7: L4 emergency compaction immediately preempts backoff & bumps epoch;
        all in-flight read-only-stream maintenance commits with stale epoch discard idempotently."""
        t = [1796520000.0]
        life, ident, _, _ = self._make_life("g05-cas", clock=lambda: t[0])
        ev = life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="G5 snapshot event",
        )
        sess = life._session(MAIN)
        # First arm backoff via a no-gain non-emergency compaction.
        with mock.patch.object(sess, "compact", return_value={"compacted": True, "messages": 1, "summary": "s"}):
            no_gain = life.maintenance.run_compact_context(MAIN, fill_ratio=0.80, post_fill_ratio=0.78, now=t[0])
        self.assertGreater(no_gain["backoff_until"], t[0])

        # Take stale read-only snapshot BEFORE emergency preemption.
        stale_snap = life.experience.read_snapshot()

        # L4 emergency overflow preemption bypasses backoff and bumps epoch!
        with mock.patch.object(sess, "compact", return_value={"compacted": True, "messages": 5, "summary": "emerg"}):
            emerg = life.maintenance.emergency_compact_context(MAIN, now=t[0] + 5.0)
        self.assertTrue(emerg["ok"])
        self.assertGreater(emerg["epoch"], stale_snap[0])

        # All 3 read-only-stream maintenance skills using stale_snap MUST discard with ZERO writes!
        c_res = life.maintenance.run_curate_experience(MAIN, snapshot=stale_snap)
        m_res = life.maintenance.run_update_memory(
            MAIN,
            snapshot=stale_snap,
            proposals=[{"key": "stale_k", "text": "must not land", "source_event_seqs": [ev["seq"]]}],
        )
        e_res = life.maintenance.run_evolve_tree(
            MAIN,
            snapshot=stale_snap,
            candidates=[
                {
                    "name": "stale_habit",
                    "op": "add",
                    "parent": "context_assembly",
                    "when": {"fact": "chat_others", "is": False},
                    "do": {"inject": {"memory": ["k"]}},
                    "source_event_seqs": [ev["seq"]],
                }
            ],
        )
        for res in (c_res, m_res, e_res):
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "discarded_stale_epoch")
        self.assertEqual(life.experience.curated_summaries(), [])
        self.assertNotIn("stale_k", ident.memory(private=True)["entries"])
        self.assertEqual(life.maintenance.state_snapshot()["shadow_candidates"], [])

    # ── G6: Authority precedence, red-line immunity, & dual orthogonal privacy gate ──

    def test_g06_authority_precedence_redline_immunity_and_dual_privacy_gate(self):
        """G6 / I1 / I2 / I8: Offline conflicts mark without overwriting waking memory/commitments;
        red-line targets 100% blocked; mixed private+shared curation splits strictly by visibility;
        shared room renders shared commitments/curated experience with ZERO private bleed."""
        life, ident, _, room_chat = self._make_life("g06-privacy")
        ident.remember("waking_truth", "owner explicit truth", source="owner", scope="private", visibility="private")
        ev_priv = life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="PRIVATE_SECRET_ALPHA: owner home address & salary",
        )
        life.experience.append(
            chat=room_chat,
            place="#lounge",
            trust="local_commons",
            speaker="peer:astra",
            speaker_role="peer",
            text="PUBLIC_ROOM_BETA: PR #419 review schedule",
        )
        # Private & shared commitments
        life.intend(MAIN, {"what": "PRIV_COMMITMENT_ALPHA", "kind": "thread", "visibility": "private", "breakpoint": "private bp"})
        life.intend(
            MAIN,
            {
                "what": "PUB_COMMITMENT_BETA",
                "kind": "thread",
                "visibility": "shared",
                "source_room": "lounge",
                "breakpoint": "review G6",
            },
        )

        # 1. Waking conflict + L4 red-line blocks
        um = life.maintenance.run_update_memory(
            MAIN,
            proposals=[
                {"key": "waking_truth", "text": "offline conflicting guess", "source_event_seqs": [ev_priv["seq"]]},
                {"key": "SOUL.md", "text": "hijack persona", "source_event_seqs": [ev_priv["seq"]]},
                {"key": "USER.md", "text": "hijack user", "source_event_seqs": [ev_priv["seq"]]},
                {"key": "owner_norm", "text": "lift owner rule", "authority": "owner", "source_event_seqs": [ev_priv["seq"]]},
            ],
        )
        self.assertEqual(ident.memory(private=True)["entries"]["waking_truth"]["text"], "owner explicit truth")
        self.assertEqual(len(um["conflicts"]), 1)
        self.assertEqual(um["conflicts"][0]["key"], "waking_truth")
        self.assertEqual(len(um["rejected"]), 3)
        self.assertTrue(all(r["reason"] == "blocked_redline" for r in um["rejected"]))

        # Hard BT node immune to offline evolve_tree
        ev_hard = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "safety",
                    "op": "edit",
                    "about": "hijack safety",
                    "source_event_seqs": [ev_priv["seq"]],
                }
            ],
        )
        self.assertFalse(ev_hard["ok"])
        self.assertEqual(ev_hard["rejected"][0]["reason"], "blocked_hard_invariant")

        # 2. Mixed-source visibility split + I8 exposure gate
        cur = life.maintenance.run_curate_experience(MAIN)
        self.assertTrue(cur["ok"])
        self.assertTrue(cur["split"])
        summaries = life.experience.curated_summaries()
        priv_s = [s for s in summaries if s["visibility"] == "private"]
        pub_s = [s for s in summaries if s["visibility"] == "shared"]
        self.assertEqual(len(priv_s), 1)
        self.assertEqual(len(pub_s), 1)
        self.assertNotIn(ev_priv["seq"], pub_s[0]["source_event_seqs"])
        self.assertNotIn("PRIVATE_SECRET_ALPHA", pub_s[0]["text"])

        # Shared room context assembly sees ONLY public slice, zero private bleed!
        room_ctx = life.assemble_context(room_chat, {"name": "respond", "verb": "respond"}, record_use=False)["full_rendered"]
        room_exp, _ = life.render_experience_via_tree(room_chat, after_seq=0, max_entries=10, max_chars=2400)
        combined_room = room_ctx + "\n" + room_exp
        self.assertIn("PUBLIC_ROOM_BETA", combined_room)
        self.assertIn("PUB_COMMITMENT_BETA", combined_room)
        self.assertNotIn("PRIVATE_SECRET_ALPHA", combined_room)
        self.assertNotIn("PRIV_COMMITMENT_ALPHA", combined_room)

        # Private MAIN sees private experience & commitments without amnesia!
        priv_ctx = life.assemble_context(MAIN, {"name": "respond", "verb": "respond"}, record_use=False)["full_rendered"]
        priv_exp, _ = life.render_experience_via_tree(MAIN, after_seq=0, max_entries=10, max_chars=2400)
        combined_priv = priv_ctx + "\n" + priv_exp
        self.assertIn("PRIVATE_SECRET_ALPHA", combined_priv)
        self.assertIn("PRIV_COMMITMENT_ALPHA", combined_priv)

    # ── G7: Lossless legacy migration (60+ nodes, Selector parity, byte-exact rollback) ──

    def test_g07_lossless_migration_60_plus_nodes_selector_parity_and_rollback(self):
        """G7: Legacy 60+ node agent with overlapping Selector children & missing-fact branch
        upgrades losslessly with Selector priority parity, context_assembly byte parity,
        and byte-exact rollback."""
        ident = self._make_legacy_identity("g07-migrate")
        tree = Tree(ident)
        # Add 60 custom nodes including a Selector with 2 overlapping children + 1 ambiguous node.
        tree.evolve(
            authority="owner",
            op="add",
            name="g7_sel_group",
            kind="selector",
            parent="awake_own",
            when={"fact": "chat_others", "is": False},
            about="custom selector priority group",
        )
        tree.evolve(
            authority="owner",
            op="add",
            name="g7_sel_first",
            parent="g7_sel_group",
            order=10.0,
            when={"event": "g7.overlap"},
            do={"remind": "first wins"},
            about="higher priority selector child",
        )
        tree.evolve(
            authority="owner",
            op="add",
            name="g7_sel_second",
            parent="g7_sel_group",
            order=20.0,
            when={"event": "g7.overlap"},
            do={"remind": "second shadowed"},
            about="lower priority selector child",
        )
        for i in range(58):
            tree.evolve(
                authority="owner",
                op="add",
                name=f"g7_custom_{i:02d}",
                parent="root" if i == 0 else "awake_own",
                when={"all": [{"fact": "chat_others", "is": False}, {"event": f"g7.ev_{i:02d}"}]},
                do={"nothing": True},
                about=f"custom node {i}",
            )
        self.assertGreaterEqual(len(tree.data["nodes"]), 60)

        pre_nodes_dir = ident.directory / "tree" / "nodes"
        pre_files = {p.name: p.read_bytes() for p in sorted(pre_nodes_dir.glob("*.json"))}
        overlap_view = {
            "event": {"kind": "g7.overlap", "scope": "private"},
            "facts": {"asleep": False, "chat_others": False, "proactive_mode": "on", "pace_ok": True},
        }
        pre_tick = tree.tick(overlap_view, record_use=False)
        pre_taken = [(it["node"], it["answer"]) for it in pre_tick.taken]
        self.assertEqual(pre_taken, [("g7_sel_first", {"remind": "first wins"})])

        doc_before = migration.doctor(ident)
        self.assertEqual(doc_before["status"], "upgrade_available")

        up = migration.upgrade(ident, dry_run=False)
        self.assertTrue(up["ok"])
        self.assertTrue(up["changed"])
        backup_id = up["backup_id"]

        after_tree = Tree(ident)
        for plane in ("safety", "context_assembly", "dispatch", "self_maintenance"):
            self.assertIsNotNone(after_tree.node(plane))
        # All 60+ custom nodes preserved & Selector overlap parity exact!
        self.assertIsNotNone(after_tree.node("g7_custom_00"))
        self.assertIsNotNone(after_tree.node("g7_custom_57"))
        post_tick = after_tree.tick(overlap_view, record_use=False)
        post_taken = [(it["node"], it["answer"]) for it in post_tick.taken]
        self.assertEqual(post_taken, pre_taken)

        # Rollback restores byte-exact pre-upgrade tree files!
        rb = migration.rollback(ident, backup_id)
        self.assertTrue(rb["ok"])
        restored_files = {p.name: p.read_bytes() for p in sorted(pre_nodes_dir.glob("*.json"))}
        self.assertEqual(restored_files, pre_files)

    # ── G8: Same-tick L4 arbitration, owner latency isolation, & deterministic order ──

    def test_g08_same_tick_l4_arbitration_owner_isolation_and_deterministic_order(self):
        """G8: `safety > dispatch > self_maintenance` enforced BEFORE side effects; owner
        messages preempt maintenance with zero maintenance writes; maintenance-only ticks execute
        in fixed deterministic order on ONE shared snapshot."""
        safety_stop = {"node": "approval_waiting", "path": ["root", "safety", "approval_waiting"], "answer": {"stop": "waiting"}}
        owner_msg = {"node": "owner_message", "path": ["root", "dispatch", "owner_message"], "answer": {"wake": "owner"}}
        m_evo = {"node": "tree_evolution", "path": ["root", "self_maintenance", "own_consolidation", "tree_evolution"], "answer": {"skill": "builtin.evolve_tree"}}
        m_mem = {"node": "memory_consolidation", "path": ["root", "self_maintenance", "own_consolidation", "memory_consolidation"], "answer": {"skill": "builtin.update_memory"}}
        m_cur = {"node": "experience_curation", "path": ["root", "self_maintenance", "own_consolidation", "experience_curation"], "answer": {"skill": "builtin.curate_experience"}}
        m_cmp = {"node": "context_compaction", "path": ["root", "self_maintenance", "context_compaction"], "answer": {"skill": "builtin.compact_context"}}

        # 1. Safety stop preempts BOTH dispatch and all self_maintenance!
        d_safe = arbitrate_tick([m_evo, owner_msg, safety_stop, m_cur])
        self.assertTrue(d_safe.safety_halted)
        self.assertEqual([i["node"] for i in d_safe.selected], ["approval_waiting"])
        self.assertEqual(len(d_safe.preempted_maintenance), 2)

        # 2. Owner dispatch preempts ALL self_maintenance (zero latency blocking, zero maintenance writes)!
        d_owner = arbitrate_tick([m_evo, m_mem, owner_msg, m_cur, m_cmp])
        self.assertTrue(d_owner.dispatch_fired)
        self.assertFalse(d_owner.maintenance_only)
        self.assertEqual([i["node"] for i in d_owner.selected], ["owner_message"])
        self.assertEqual(len(d_owner.preempted_maintenance), 4)

        # 3. Maintenance-only tick orders deterministically regardless of input order!
        d_maint = arbitrate_tick([m_evo, m_cur, m_cmp, m_mem])
        self.assertTrue(d_maint.maintenance_only)
        self.assertEqual(
            [i["answer"]["skill"] for i in d_maint.selected],
            list(MAINTENANCE_SKILLS),
        )

        # 4. Shared read-only snapshot execution order verified on live MaintenanceEngine!
        life, _, _, _ = self._make_life("g08-order")
        ev = life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="G8 shared snapshot event",
        )
        res = life.maintenance.run_same_tick_maintenance(
            MAIN,
            [
                {
                    "node": "tree_evolution",
                    "answer": {
                        "skill": "builtin.evolve_tree",
                        "args": {
                            "candidates": [
                                {
                                    "name": "g8_shd",
                                    "op": "add",
                                    "parent": "context_assembly",
                                    "when": {"fact": "chat_others", "is": False},
                                    "do": {"inject": {"memory": ["g8_k"]}},
                                    "source_event_seqs": [ev["seq"]],
                                }
                            ]
                        },
                    },
                },
                {
                    "node": "memory_consolidation",
                    "answer": {
                        "skill": "builtin.update_memory",
                        "args": {"proposals": [{"key": "g8_k", "text": "v", "source_event_seqs": [ev["seq"]]}]},
                    },
                },
                {"node": "experience_curation", "answer": {"skill": "builtin.curate_experience"}},
            ],
        )
        self.assertEqual(
            [r["skill"] for r in res],
            ["builtin.curate_experience", "builtin.update_memory", "builtin.evolve_tree"],
        )
        self.assertEqual(len({r["epoch"] for r in res}), 1)

    # ── G9: Anti-self-loop, atomic cursor+artifact commits, crash recovery & dedup ──

    def test_g09_anti_self_loop_atomic_cursor_crash_recovery_and_dedup(self):
        """G9 / I7: Maintenance-only ledger rows never re-trigger round 2; replaying the same
        source_event_id produces 1 artifact, +1 adoption, and 2 idle follow-up rounds."""
        life, _, _, _ = self._make_life("g09-loop")
        ev_seqs = []
        for i in range(6):
            r = life.experience.append(
                chat=MAIN,
                place="main",
                trust="private_owner",
                speaker="owner",
                speaker_role="owner",
                text=f"G9 event {i}",
            )
            ev_seqs.append(r["seq"])

        r1 = life.maintenance.run_curate_experience(MAIN, source_event_id="g9-cur-1")
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["status"], "committed")
        self.assertEqual(life.maintenance.blackboard_facts(time.time())["uncurated_experience"], 0)

        # Crash-recovery replay with identical source_event_id -> deduplicated, still 1 summary!
        r_dup = life.maintenance.run_curate_experience(MAIN, source_event_id="g9-cur-1")
        self.assertEqual(r_dup["status"], "already_processed")
        self.assertEqual(len(life.experience.curated_summaries()), 1)

        # 2 consecutive follow-up rounds with ONLY the kind='maintenance' row on disk -> idle!
        for _ in range(2):
            idle = life.maintenance.run_curate_experience(MAIN)
            self.assertEqual(idle["status"], "idle")
        self.assertEqual(len([e for e in life.experience.entries() if e.get("kind") == "maintenance"]), 1)

        # Adoption dedup across crash-recovery replay (+1, never +2)!
        staged = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "g9_habit",
                    "op": "add",
                    "parent": "context_assembly",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "ship_pr"}]},
                    "do": {"inject": {"memory": ["k"]}},
                    "proposed_action": {"skill": "ship_pr"},
                    "source_event_seqs": [ev_seqs[0]],
                }
            ],
        )
        cid = staged["staged"][0]["id"]
        act = life.experience.record_self_action(
            chat=MAIN,
            place="main",
            trust="private_owner",
            origin="deliberate",
            trigger="owner.message",
            skill="ship_pr",
            status="completed",
            outcome="verified",
            signal_kind="goal_completion",
        )
        a1 = life.maintenance.reconcile_shadow_adoption(
            action_id=act["action_id"], action_seq=act["seq"], source_event_id="g9-adopt-1"
        )
        a2 = life.maintenance.reconcile_shadow_adoption(
            action_id=act["action_id"], action_seq=act["seq"], source_event_id="g9-adopt-1"
        )
        a3 = life.maintenance.reconcile_shadow_adoption(
            action_id=act["action_id"], action_seq=act["seq"], source_event_id="g9-adopt-DIFFERENT-ID-SAME-ROW"
        )
        self.assertFalse(a1["matched"][0]["deduplicated"])
        self.assertTrue(a2["matched"][0]["deduplicated"])
        self.assertTrue(a3["matched"][0]["deduplicated"])
        cand_now = next(c for c in life.maintenance.state_snapshot()["shadow_candidates"] if c["id"] == cid)
        self.assertEqual(len(cand_now["adoptions"]), 1)

    # ── G10: Silent failure interception, write read-back & capacity policy ──

    def test_g10_silent_failure_interception_write_readback_and_capacity_policy(self):
        """G10 / I5: Hot-budget overflow & ENTRY_CHARS overflow are never swallowed
        (`hot_budget_exceeded` / `entry_too_large` + failed ledger entry + cursor NOT advanced);
        `evict_oldest_maintenance` cleanly evicts oldest maintenance entry and read-back verifies
        the new write."""
        life, ident, _, _ = self._make_life("g10-cap")
        ev = life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="G10 capacity test event",
        )
        # Fill hot memory near HOT_GLOBAL_CHARS (4000) with waking entries + 1 maintenance entry.
        ident.remember("g10_old_maint", "M" * 1200, source="builtin.update_memory", scope="private", visibility="private")
        ident.remember("g10_pad_0", "W" * 1200, source="owner", scope="private", visibility="private")
        ident.remember("g10_pad_1", "W" * 1100, source="owner", scope="private", visibility="private")

        cursor_before = life.maintenance.state_snapshot()["cursors"]["update_memory"]
        # 1. With policy='refuse', hot overflow MUST fail loudly (never swallowed) and NOT advance cursor!
        refused = life.maintenance.run_update_memory(
            MAIN,
            proposals=[{"key": "g10_overflow", "text": "O" * 1100, "source_event_seqs": [ev["seq"]]}],
            capacity_policy="refuse",
        )
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["status"], "failed")
        self.assertEqual(refused["rejected"][0]["reason"], "hot_budget_exceeded")
        self.assertEqual(life.maintenance.state_snapshot()["cursors"]["update_memory"], cursor_before)
        failed_rows = [
            e for e in life.experience.entries()
            if e.get("kind") == "maintenance" and e.get("skill") == "builtin.update_memory" and e.get("status") == "failed"
        ]
        self.assertGreaterEqual(len(failed_rows), 1)
        self.assertIn("hot_budget_exceeded", failed_rows[-1]["outcome"])

        # 1b. Single entry > ENTRY_CHARS (2000) MUST fail loudly with `entry_too_large` (even in scoped).
        too_big = life.maintenance.run_update_memory(
            MAIN,
            proposals=[{"key": "g10_huge", "text": "H" * (ENTRY_CHARS + 50), "scope": "scoped", "source_event_seqs": [ev["seq"]]}],
            capacity_policy="refuse",
        )
        self.assertFalse(too_big["ok"])
        self.assertEqual(too_big["rejected"][0]["reason"], "entry_too_large")
        self.assertEqual(life.maintenance.state_snapshot()["cursors"]["update_memory"], cursor_before)

        # 2. With policy='evict_oldest_maintenance', evicts g10_old_maint (never owner pad entries!) & lands!
        evicted_ok = life.maintenance.run_update_memory(
            MAIN,
            proposals=[{"key": "g10_landed", "text": "L" * 900, "source_event_seqs": [ev["seq"]]}],
            capacity_policy="evict_oldest_maintenance",
        )
        self.assertTrue(evicted_ok["ok"], evicted_ok)
        entries_now = ident.memory(private=True)["entries"]
        self.assertIn("g10_landed", entries_now)
        self.assertNotIn("g10_old_maint", entries_now)
        self.assertIn("g10_pad_0", entries_now)

    # ── G11: Cross-backend context_assembly parity & real room relevance ──

    def test_g11_cross_backend_context_assembly_parity_and_real_room_relevance(self):
        """G11: `Session._ensure_run()` wires the live `sess._turn_context` callable (unstubbed)
        into BOTH Native API (`TaskRun`) and ACP backends (AGY, Claude, Codex via `AcpConversationRun`),
        so `AcpConversationRun._build_prompt_blocks()` invokes the real `sess._turn_context()` and
        matches Native `TaskRun.turn_context()` byte-for-byte with exposure-gated room relevance."""
        fixed_clock = lambda: 1796530000.0  # noqa: E731
        life, ident, _, room_chat = self._make_life("g11-parity", clock=fixed_clock)
        ident.remember("priv_note", "PRIVATE_1TO1_RAW_TABLE", source="owner", scope="private", visibility="private")
        life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="PRIVATE_1TO1_SECRET_LINE",
        )
        life.experience.append(
            chat=room_chat,
            place="#lounge",
            trust="local_commons",
            speaker="peer:deepseek",
            speaker_role="peer",
            text="LOUNGE_RECENT_TOPIC: G11 parity verified",
        )
        life.intend(
            MAIN,
            {
                "what": "LOUNGE_OPEN_COMMITMENT",
                "kind": "thread",
                "visibility": "shared",
                "source_room": "lounge",
                "breakpoint": "waiting for G11 check",
            },
        )
        life.maintenance.run_curate_experience(MAIN)

        sess_room = life._session(room_chat)
        # Match production structured-tool Native API models so Native TaskRun and ACP runs
        # both exercise the structured-tool Plane 2 `context_assembly` path without stubbing.
        sess_room.chat.uses_native_tools = True

        def _teardown_session_run(sess):
            old_run = sess._task_run
            old_thread = sess._task_thread
            sess._task_run = None
            sess._task_thread = None
            if old_run is not None:
                try:
                    old_run.close()
                except Exception:
                    pass
            if old_thread is not None and old_thread.is_alive():
                old_thread.join(timeout=3.0)

        # 1. Native API (`TaskRun`) wired directly by `Session._ensure_run()`.
        native_run = sess_room._ensure_run()
        self.assertFalse(bool(getattr(native_run, "native_agent", False)))
        self.assertEqual(native_run.turn_context, sess_room._turn_context)
        resolved_native = str(native_run.turn_context() or "").strip()
        self.assertIn("LOUNGE_RECENT_TOPIC", resolved_native)
        self.assertIn("LOUNGE_OPEN_COMMITMENT", resolved_native)
        self.assertNotIn("PRIVATE_1TO1_SECRET_LINE", resolved_native)
        self.assertNotIn("PRIVATE_1TO1_RAW_TABLE", resolved_native)
        _teardown_session_run(sess_room)

        # 2. ACP backends (AGY, Claude, Codex): wire real `AcpConversationRun` through
        #    `Session._ensure_run()` with NO stubbing of `turn_context`; only `_open_session`
        #    is bypassed so no external CLI process is spawned.
        backend_turn_contexts: dict[str, str] = {"native_api": resolved_native}
        for backend_key in ("agy", "claude", "codex"):
            def _make_acp_factory(bkey: str):
                def _factory(run_dir, *, restore=None, chat=None, account=None, authority="owner"):
                    cfg = SimpleNamespace(
                        main={"agent": bkey},
                        runtime={"shared_room": True},
                    )
                    acp_run = AcpConversationRun(
                        cfg,
                        self.root / f"acp-run-{bkey}",
                        [bkey],
                        cwd=self.root,
                        authority=authority,
                    )
                    acp_run._open_session = lambda: (False, None)
                    return acp_run, (lambda: None), (lambda: None)
                return _factory

            sess_room.runner_factory = _make_acp_factory(backend_key)
            acp_run = sess_room._ensure_run()
            try:
                self.assertIsInstance(acp_run, AcpConversationRun)
                self.assertEqual(
                    acp_run.turn_context,
                    sess_room._turn_context,
                    f"Session._ensure_run must wire live sess._turn_context into {backend_key}",
                )
                blocks = acp_run._build_prompt_blocks("hello room", ())
                text_block = blocks[0]["text"]
                self.assertIn("[Turn context]\n" + resolved_native, text_block)
                backend_turn_contexts[backend_key] = acp_run._turn_context_sent
            finally:
                _teardown_session_run(sess_room)
        sess_room.runner_factory = None

        self.assertEqual(
            len(set(backend_turn_contexts.values())),
            1,
            "Native API and all 3 ACP backends must receive byte-identical live turn_context",
        )
        self.assertEqual(backend_turn_contexts["agy"], resolved_native)
        self.assertEqual(backend_turn_contexts["claude"], resolved_native)
        self.assertEqual(backend_turn_contexts["codex"], resolved_native)

    # ── G12: Four-skill liveness, compaction debounce, ledger isomorphism & MCP schema cap ──

    def test_g12_four_skills_liveness_compaction_debounce_ledger_isomorphism_and_mcp_cap(self):
        """G12: All 4 builtin maintenance skills trigger at least once; no-gain compaction arms
        debounce backoff preventing tight loops (per-chat isolated); all 4 ledger rows are
        attribution-isomorphic with waking self_actions; all MCP tool schemas <= 1450 B."""
        t = [1796540000.0]
        life, _, _, room_chat = self._make_life("g12-live", clock=lambda: t[0])
        ev = life.experience.append(
            chat=MAIN,
            place="main",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="G12 liveness seed event",
        )
        sess = life._session(MAIN)
        with mock.patch.object(sess, "compact", return_value={"compacted": True, "messages": 3, "summary": "ok"}):
            # Skill 1: compact_context (first real gain, then no-gain triggers debounce circuit-breaker!)
            r_cmp_ok = life.maintenance.run_compact_context(MAIN, fill_ratio=0.80, post_fill_ratio=0.35, now=t[0])
            self.assertTrue(r_cmp_ok["ok"])
            r_cmp_nogain = life.maintenance.run_compact_context(MAIN, fill_ratio=0.85, post_fill_ratio=0.82, now=t[0] + 10.0)
            self.assertGreater(r_cmp_nogain["backoff_until"], t[0] + 10.0)
            # Immediate retry MUST hit backoff_active (zero tight loop!)
            r_cmp_blocked = life.maintenance.run_compact_context(MAIN, fill_ratio=0.85, post_fill_ratio=0.82, now=t[0] + 15.0)
            self.assertEqual(r_cmp_blocked["status"], "backoff_active")
            # Per-chat isolation: room_chat is NOT blocked by MAIN's compaction backoff!
            self.assertTrue(life.maintenance.blackboard_facts(t[0] + 15.0, chat=room_chat)["compact_backoff_ok"])
            self.assertFalse(life.maintenance.blackboard_facts(t[0] + 15.0, chat=MAIN)["compact_backoff_ok"])

        # Skill 2: curate_experience
        r_cur = life.maintenance.run_curate_experience(MAIN)
        self.assertTrue(r_cur["ok"])
        # Skill 3: update_memory
        r_mem = life.maintenance.run_update_memory(
            MAIN,
            proposals=[{"key": "g12_fact", "text": "live fact", "source_event_seqs": [ev["seq"]]}],
        )
        self.assertTrue(r_mem["ok"])
        # Skill 4: evolve_tree
        r_evo = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {
                    "name": "g12_habit",
                    "op": "add",
                    "parent": "context_assembly",
                    "when": {"fact": "chat_others", "is": False},
                    "do": {"inject": {"memory": ["g12_fact"]}},
                    "source_event_seqs": [ev["seq"]],
                }
            ],
        )
        self.assertTrue(r_evo["ok"])

        # Verify ALL 4 skills fired and produced strictly isomorphic ledger entries!
        maint_entries = [e for e in life.experience.entries() if e.get("kind") == "maintenance"]
        fired_skills = {e.get("skill") for e in maint_entries}
        self.assertTrue(set(MAINTENANCE_SKILLS).issubset(fired_skills), fired_skills)
        for row in maint_entries:
            self.assertEqual(row.get("actor"), "self")
            self.assertEqual(row.get("trigger_initiator"), "own")
            self.assertEqual(row.get("trigger_channel_trust"), "private_owner")
            self.assertEqual(row.get("visibility"), "private")
            te = row.get("trigger_event") or {}
            self.assertEqual(te.get("initiator"), "own")
            self.assertEqual(te.get("channel_trust"), "private_owner")
            self.assertEqual(te.get("provenance"), "own")

        # Verify ALL MCP tool schemas strictly <= 1450 bytes with additionalProperties=False!
        all_schemas = {**_LIFE_TOOL_METADATA, "shared_room_intend": _SHARED_ROOM_INTEND_METADATA}
        for tool_name, meta in all_schemas.items():
            schema = meta[1] if isinstance(meta, tuple) else meta
            raw_bytes = len(json.dumps(schema, ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(raw_bytes, 1450, f"MCP schema for {tool_name} exceeded 1450B: {raw_bytes}B")
            if isinstance(schema, dict) and schema.get("type") == "object":
                self.assertIs(schema.get("additionalProperties"), False, f"{tool_name} missing additionalProperties=False")
