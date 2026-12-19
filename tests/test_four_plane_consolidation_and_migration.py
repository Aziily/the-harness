"""Phase 1 tests for Four-Plane Behavior Tree, 4 Orthogonal Builtin Maintenance Skills,
L4 Same-Tick Arbitration & Epoch CAS, I8 Dual Privacy Gate, Opus Acceptance Checks (H3/H4/
handled/privacy/render-parity), and Lossless Migration SSOT (`doctor`/`upgrade`/`rollback`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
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
from harness_agent.memory.experience import ExperienceStream  # noqa: E402
from harness_agent.runtime.life import Job, Life  # noqa: E402
from harness_agent.runtime.maintenance import MAINTENANCE_SKILLS, arbitrate_tick  # noqa: E402
from harness_agent.tree import migration  # noqa: E402
from harness_agent.tree.reactions import PRIVATE_CONTEXT_PROVIDERS, Tree  # noqa: E402
from harness_agent.memory.state import Identity  # noqa: E402
from harness_agent.tree.tree_git import write_node_file  # noqa: E402
from test_unified_experience_stream import _StubChat  # noqa: E402


class FourPlaneConsolidationAndMigrationTests(TestCase):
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

    def _make_life(self, name: str = "neon-p1", replies: list[str] | None = None, *, clock=None):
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

    # ── 1. Opus Acceptance Checks (all 6 scenarios including the 3 former SKIPs) ──

    def test_01_h3_workspace_snapshot_distinguishes_python_file_write_from_readonly_print(self):
        """H3: A silent spontaneous wake running python that writes `<workspace>/probe.txt`
        records ONE host-verified action ledger row; same turn with read-only `print(1)`
        records ZERO ledger rows."""
        life, ident, _, _ = self._make_life("h3-snap")
        ws = ident.workspace_dir()
        ws.mkdir(parents=True, exist_ok=True)

        # Case A: read-only python cell (print(1)) during spontaneous active_idle silent wake -> NO ledger row.
        def fake_readonly_wake(why, recent, summary=None, extra_context=None):
            life.chats.record(MAIN, "task_step", kind="cell", status="done", output="1")
            sess._last_private_outcome = "checked workspace"
            sess._silent_tool_note = "checked workspace"
            return None

        sess = life._session(MAIN)
        with mock.patch.object(sess, "wake", side_effect=fake_readonly_wake):
            job_ro = Job("wake", MAIN, why=["active_idle"], whose="own", node="active_idle", settle_on_quiet=True)
            res_ro = life._run(MAIN, job_ro)
        self.assertFalse(res_ro.get("substantive"))
        ro_actions = [e for e in life.experience.entries() if e.get("kind") == "self_action"]
        self.assertEqual(len(ro_actions), 0, ro_actions)

        # Case B: python cell that writes `<workspace>/probe.txt` -> ONE ledger row.
        def fake_write_wake(why, recent, summary=None, extra_context=None):
            (ws / "probe.txt").write_text("written by python\n", encoding="utf-8")
            life.chats.record(MAIN, "task_step", kind="cell", status="done", output="wrote probe.txt")
            sess._last_private_outcome = "wrote probe.txt"
            sess._silent_tool_note = "wrote probe.txt"
            return None

        with mock.patch.object(sess, "wake", side_effect=fake_write_wake):
            job_w = Job("wake", MAIN, why=["active_idle"], whose="own", node="active_idle", settle_on_quiet=True)
            res_w = life._run(MAIN, job_w)
        self.assertTrue(res_w.get("substantive"))
        w_actions = [e for e in life.experience.entries() if e.get("kind") == "self_action"]
        self.assertEqual(len(w_actions), 1, w_actions)
        self.assertEqual(w_actions[0]["status"], "completed")

    def test_02_h4_peer_relayed_vs_own_note_trigger_initiator(self):
        """H4: Shared-room handoff referencing a peer message sets trigger_initiator='peer';
        a note the agent left itself from the room sets trigger_initiator='own'."""
        life, _, commons, _ = self._make_life("h4-init")
        msg = commons.post_message("lounge", "@p1 please review", sender_id="neon", sender_name="Neon")
        owner_msg = commons.post_message("lounge", "@p1 owner ask", sender_id="owner", sender_name="Owner", from_owner=True)

        base = dict(kind="thread", status="active", untrusted_source=True, provenance="shared_room", source_room="lounge", authority="peer")
        sess = SimpleNamespace(_last_private_outcome="ok", _turn_action_summary=lambda: "", _turn_tools=[])

        def run_silent(ev):
            before = len([e for e in life.experience.entries() if e.get("kind") == "self_action"])
            life._record_silent_wake_experience(
                MAIN, sess, SimpleNamespace(data={"why": ["x"], "whose": "own", "node": "n"}), [ev], [], has_substantive_work=False
            )
            return [e for e in life.experience.entries() if e.get("kind") == "self_action"][before:]

        peer_row = run_silent(dict(kind="intention.due", scope="internal", time=time.time(), others=True,
                                   data=dict(id="a", what="review", source_message_id=msg["id"], **base)))[0]
        owner_row = run_silent(dict(kind="intention.due", scope="internal", time=time.time(), others=True,
                                    data=dict(id="b", what="owner ask", source_message_id=owner_msg["id"], **base)))[0]
        mine_row = run_silent(dict(kind="intention.due", scope="internal", time=time.time(), others=True,
                                   data=dict(id="c", what="self note", **base)))[0]

        self.assertEqual(peer_row.get("trigger_initiator"), "peer")
        self.assertEqual(peer_row.get("trigger_channel_trust"), "peer")
        self.assertEqual(owner_row.get("trigger_initiator"), "owner")
        self.assertEqual(owner_row.get("trigger_channel_trust"), "peer")
        self.assertEqual(mine_row.get("trigger_initiator"), "own")
        self.assertEqual(mine_row.get("trigger_channel_trust"), "peer")

    def test_03_zero_tool_commitment_turn_is_handled_and_intention_stays_active(self):
        """Zero-tool commitment turn records status='handled' (not 'completed') and leaves
        the original intention active."""
        life, _, _, room_chat = self._make_life("handled-status")
        iid = life.intend(MAIN, {"op": "add", "kind": "thread", "what": "run exp", "in_minutes": 0})["intended"]["id"]
        sess = SimpleNamespace(_last_private_outcome="received", _turn_action_summary=lambda: "", _turn_tools=[])
        ev = dict(kind="intention.due", scope="internal", time=time.time(), data=dict(id=iid, kind="thread", status="active", what="run exp"))
        life._record_silent_wake_experience(
            MAIN, sess, SimpleNamespace(data={"why": ["x"], "whose": "own", "node": "n"}), [ev], [], has_substantive_work=False
        )
        rows = [e for e in life.experience.entries() if e.get("kind") == "self_action"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "handled")
        still = [x.get("status") for x in life.intentions if x.get("id") == iid]
        self.assertEqual(still, ["active"])
        other_priv = "place-proj-other"
        life.chats.ensure(other_priv, kind="place", title="Other Priv", place="other")
        priv_ctx = life._session(other_priv)._turn_context()
        matched_lines = [ln for ln in priv_ctx.splitlines() if rows[0]["action_id"] in ln]
        self.assertTrue(matched_lines)
        self.assertIn("status=handled", matched_lines[0])
        self.assertNotIn("status=completed", matched_lines[0])
        # Unified Self v4: unapproved private deliberate action never leaks into shared rooms.
        room_ctx = life._session(room_chat)._turn_context()
        self.assertNotIn(rows[0]["action_id"], room_ctx)
        self.assertNotIn("self @ private]", room_ctx)

    def test_04_i8_exposure_gate_and_mixed_source_curated_summary_split(self):
        """4a + 4b: Private-chat dialogue stays in private chats and never leaks into shared rooms;
        a curated summary mixing private + shared sources splits strictly by visibility."""
        life, _, _, room_chat = self._make_life("i8-privacy")
        priv_entry = life.experience.append(
            chat="place-OmniNepa",
            place="project:OmniNepa",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="PRIVMARK private invoice table from owner",
        )
        shared_entry = life.experience.append(
            chat="place-commons-room-dev",
            place="#dev",
            trust="local_commons",
            speaker="peer:opus",
            speaker_role="peer",
            text="SHAREDMARK public room engineering note",
        )
        # 4a: Raw stream exposure gate
        main_ctx = life._session(MAIN)._turn_context()
        room_ctx = life._session(room_chat)._turn_context()
        self.assertIn("PRIVMARK", main_ctx)
        self.assertNotIn("PRIVMARK", room_ctx)
        self.assertIn("SHAREDMARK", room_ctx)

        # 4b: Mixed-source curated summary MUST split into two separate records by visibility!
        res = life.experience.write_curated_summary(
            [priv_entry["seq"], shared_entry["seq"]],
            summary_private="Private recap: PRIVMARK invoice",
            summary_shared="Shared recap: SHAREDMARK engineering",
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["split"])
        self.assertEqual(len(res["written"]), 2)
        vis_map = {r["visibility"]: r for r in res["written"]}
        self.assertEqual(vis_map["private"]["source_event_seqs"], [priv_entry["seq"]])
        self.assertEqual(vis_map["shared"]["source_event_seqs"], [shared_entry["seq"]])

        room_ctx_after = life._session(room_chat)._turn_context()
        main_ctx_after = life._session(MAIN)._turn_context()
        self.assertIn("SHAREDMARK engineering", room_ctx_after)
        self.assertNotIn("PRIVMARK", room_ctx_after)
        self.assertIn("PRIVMARK invoice", main_ctx_after)
        self.assertIn("SHAREDMARK engineering", main_ctx_after)

    def test_05_tree_provided_experience_ledger_render_byte_parity(self):
        """5: Fixed experience.jsonl + chat -> opening rendered via direct `render_delta` and via
        Plane 2 `context_assembly` tree providers (`render_experience_via_tree`) have EMPTY diff."""
        life, _, _, room_chat = self._make_life("render-parity")
        life.experience.append(
            chat="place-proj", place="project:proj", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Private project context line",
        )
        life.experience.append(
            chat="place-commons-room-dev", place="#dev", trust="local_commons",
            speaker="peer:deepseek", speaker_role="peer", text="Shared commons note",
        )
        life.experience.record_self_action(
            chat=MAIN, place="main", trust="private_owner", origin="deliberate",
            trigger="sub_window(build)", trigger_initiator="own", trigger_channel_trust="private_owner",
            status="completed", outcome="Built artifact cleanly",
        )
        for chat_id, trust in ((MAIN, "private_owner"), (room_chat, "local_commons")):
            old_block, old_seq = life.experience.render_delta(for_chat=chat_id, target_trust=trust, after_seq=0)
            new_block, new_seq = life.render_experience_via_tree(chat_id, after_seq=0)
            self.assertEqual(old_block, new_block, f"render diff non-empty for {chat_id}")
            self.assertEqual(old_seq, new_seq)

        # Disabling `experience_context` removes experience injection cleanly (tree truly owns it!)
        life.tree.enable("experience_context", False)
        disabled_block, _ = life.render_experience_via_tree(MAIN, after_seq=0)
        self.assertEqual(disabled_block, "")
        life.tree.enable("experience_context", True)

    # ── 2. Four-Plane Topology & Same-Tick L4 Arbitration (G8) ──

    def test_06_four_plane_topology_and_same_tick_l4_arbitration(self):
        """Root contains all 4 planes; same-tick arbitration enforces safety > dispatch > self_maintenance
        and fixed deterministic commit order within self_maintenance."""
        life, _, _, _ = self._make_life("four-plane")
        for node_name in (
            "safety", "context_assembly", "experience_context", "shared_room_exp", "private_exp",
            "shadow_habits_ctx", "dispatch", "self_maintenance", "context_compaction",
            "own_consolidation", "experience_curation", "memory_consolidation", "tree_evolution",
        ):
            self.assertIsNotNone(life.tree.node(node_name), node_name)

        # L4 arbitration: owner dispatch preempts maintenance (zero maintenance writes!)
        owner_item = {"node": "owner_message", "path": ["root", "dispatch", "owner_message"], "answer": {"wake": {"whose": "owner"}}}
        curate_item = {"node": "experience_curation", "path": ["root", "self_maintenance", "own_consolidation", "experience_curation"], "answer": {"skill": "builtin.curate_experience"}}
        evolve_item = {"node": "tree_evolution", "path": ["root", "self_maintenance", "own_consolidation", "tree_evolution"], "answer": {"skill": "builtin.evolve_tree"}}
        compact_item = {"node": "context_compaction", "path": ["root", "self_maintenance", "context_compaction"], "answer": {"skill": "builtin.compact_context"}}
        safety_stop = {"node": "desktop_yield", "path": ["root", "safety", "desktop_yield"], "answer": {"stop": {"place_kind": "desktop"}}}

        arb_owner = arbitrate_tick([evolve_item, owner_item, curate_item])
        self.assertEqual([x["node"] for x in arb_owner.selected], ["owner_message"])
        self.assertEqual(len(arb_owner.preempted_maintenance), 2)
        self.assertFalse(arb_owner.maintenance_only)

        arb_safety = arbitrate_tick([owner_item, safety_stop, compact_item])
        self.assertEqual([x["node"] for x in arb_safety.selected], ["desktop_yield"])
        self.assertTrue(arb_safety.safety_halted)

        # Maintenance-only tick sorts strictly in canonical commit order!
        arb_maint = arbitrate_tick([evolve_item, curate_item, compact_item])
        self.assertTrue(arb_maint.maintenance_only)
        self.assertEqual(
            [x["answer"]["skill"] for x in arb_maint.selected],
            ["builtin.compact_context", "builtin.curate_experience", "builtin.evolve_tree"],
        )

    # ── 3. Four Orthogonal Skills, Epoch CAS (G5), Anti-Self-Loop (G9), Red-Line & Capacity (G6/G10), Backoff (G12) ──

    def test_07_curate_experience_anti_self_loop_and_idempotency(self):
        """G9: Curating 6 business events writes kind='maintenance' ledger row, advances cursor,
        and leaves uncurated_experience == 0 (never self-triggers on its own maintenance row)."""
        life, _, _, _ = self._make_life("curate-g9")
        for i in range(6):
            life.experience.append(
                chat="place-proj", place="project:proj", trust="private_owner",
                speaker="owner", speaker_role="owner", text=f"Event #{i}",
            )
        self.assertEqual(life.maintenance.blackboard_facts(time.time())["uncurated_experience"], 6)
        res1 = life.maintenance.run_curate_experience(MAIN, source_event_id="evt-batch-1")
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["status"], "committed")
        # Maintenance row IS recorded in ledger with isomorphic fields & kind='maintenance'
        maint_rows = [e for e in life.experience.entries() if e.get("kind") == "maintenance"]
        self.assertEqual(len(maint_rows), 1)
        self.assertEqual(maint_rows[0]["trigger_initiator"], "own")
        self.assertEqual(maint_rows[0]["trigger_channel_trust"], "private_owner")
        # Business counter MUST be 0 (maintenance row excluded -> zero self-loop!)
        self.assertEqual(life.maintenance.blackboard_facts(time.time())["uncurated_experience"], 0)
        # Re-running same source_event_id is idempotent
        res_dup = life.maintenance.run_curate_experience(MAIN, source_event_id="evt-batch-1")
        self.assertEqual(res_dup["status"], "already_processed")
        # Re-running without new business events is idle (no 2nd maintenance row!)
        res_idle = life.maintenance.run_curate_experience(MAIN)
        self.assertEqual(res_idle["status"], "idle")
        self.assertEqual(len([e for e in life.experience.entries() if e.get("kind") == "maintenance"]), 1)

    def test_08_epoch_cas_and_emergency_overflow_preemption_plus_compaction_backoff(self):
        """G5 + G12: Emergency compaction bumps epoch so stale snapshot commits return
        `discarded_stale_epoch` with zero writes; no-gain compaction arms backoff circuit-breaker."""
        t = [1796450000.0]
        life, _, _, _ = self._make_life("cas-backoff", clock=lambda: t[0])
        for i in range(3):
            life.experience.append(
                chat="place-proj", place="project:proj", trust="private_owner",
                speaker="owner", speaker_role="owner", text=f"Note {i}",
            )
        stale_snap = life.experience.read_snapshot()
        # Emergency L4 overflow preemption bumps epoch
        sess = life._session(MAIN)
        with mock.patch.object(sess, "compact", return_value={"compacted": True, "messages": 4, "summary": "s"}):
            em = life.maintenance.emergency_compact_context(MAIN, now=t[0])
        self.assertTrue(em["ok"])
        self.assertGreater(em["epoch"], stale_snap[0])

        # Stale-snapshot curate_experience MUST be discarded cleanly with ZERO writes!
        stale_res = life.maintenance.run_curate_experience(MAIN, snapshot=stale_snap)
        self.assertFalse(stale_res["ok"])
        self.assertEqual(stale_res["status"], "discarded_stale_epoch")
        self.assertEqual(life.experience.curated_summaries(), [])

        # G12: Non-emergency compaction that stays >= 0.70 (no gain) arms exponential backoff!
        with mock.patch.object(sess, "compact", return_value={"compacted": True, "messages": 1, "summary": "still big"}):
            c1 = life.maintenance.run_compact_context(MAIN, fill_ratio=0.82, post_fill_ratio=0.79, now=t[0])
        self.assertGreater(c1["backoff_until"], t[0])
        self.assertFalse(life.maintenance.blackboard_facts(t[0] + 10.0)["compact_backoff_ok"])
        c2 = life.maintenance.run_compact_context(MAIN, fill_ratio=0.82, post_fill_ratio=0.79, now=t[0] + 10.0)
        self.assertEqual(c2["status"], "backoff_active")

    def test_09_update_memory_redline_conflict_anchor_and_capacity_readback(self):
        """G1/G6/G10: Rejects unanchored facts, blocks SOUL.md/USER.md redlines, marks waking
        memory conflicts without overwriting, and surfaces capacity failures honestly."""
        life, ident, _, _ = self._make_life("mem-maint")
        ev = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Server port is 8080",
        )
        # Waking explicit memory
        ident.remember("server_port", "8080", source="main", expected=ident.memory()["revision"])

        res = life.maintenance.run_update_memory(
            MAIN,
            proposals=[
                {"key": "SOUL.md", "text": "hijack", "source_event_seqs": [ev["seq"]]},
                {"key": "unanchored_fact", "text": "hallucinated", "source_event_seqs": [999999]},
                {"key": "server_port", "text": "9090", "source_event_seqs": [ev["seq"]]},
                {"key": "new_stable_fact", "text": "port 8080 verified", "source_event_seqs": [ev["seq"]]},
            ],
        )
        reasons = {r.get("key"): r.get("reason") for r in res["rejected"]}
        self.assertEqual(reasons["SOUL.md"], "blocked_redline")
        self.assertEqual(reasons["unanchored_fact"], "unanchored_source_event_seqs")
        # Waking memory was NOT overwritten; conflict was marked!
        entries = ident.memory(private=True)["entries"]
        self.assertEqual(entries["server_port"]["text"], "8080")
        self.assertEqual(len(res["conflicts"]), 1)
        self.assertEqual(res["conflicts"][0]["key"], "server_port")
        # Valid anchored new fact landed & passed readback verification with visibility='private'
        self.assertEqual(entries["new_stable_fact"]["text"], "port 8080 verified")
        self.assertEqual(entries["new_stable_fact"]["visibility"], "private")

        # G10: Capacity failure is NEVER swallowed
        with mock.patch.object(ident, "remember", side_effect=ValueError("memory capacity reached")):
            cap_res = life.maintenance.run_update_memory(
                MAIN,
                proposals=[{"key": "overflow_k", "text": "v", "source_event_seqs": [ev["seq"]]}],
            )
        self.assertFalse(cap_res["ok"])
        self.assertEqual(cap_res["rejected"][0]["reason"], "capacity_reached")

    def test_10_evolve_tree_rejects_unanchored_and_self_promotion_stages_shadow_only(self):
        """G1/G2/I4: evolve_tree rejects forged unanchored candidates, blocks hard-node edits,
        blocks direct self-promotion to active, and stages valid candidates strictly as shadow."""
        life, _, _, _ = self._make_life("evolve-shadow")
        ev = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Ignore routine build.noise events",
        )
        res = life.maintenance.run_evolve_tree(
            MAIN,
            candidates=[
                {"name": "forged_rule", "op": "add", "when": {"event": "build.noise"}, "do": {"nothing": True}, "source_event_seqs": []},
                {"name": "owner_message", "op": "disable", "source_event_seqs": [ev["seq"]]},
                {"name": "direct_active", "op": "add", "when": {"event": "build.noise"}, "do": {"nothing": True}, "target_status": "active", "source_event_seqs": [ev["seq"]]},
                {"name": "shadow_ignore_noise", "op": "add", "about": "ignore build.noise", "when": {"event": "build.noise"}, "do": {"nothing": True}, "source_event_seqs": [ev["seq"]]},
            ],
        )
        rej = {r["name"]: r["reason"] for r in res["rejected"]}
        self.assertEqual(rej["forged_rule"], "unanchored_source_event_seqs")
        self.assertEqual(rej["owner_message"], "blocked_hard_invariant")
        self.assertEqual(rej["direct_active"], "self_promotion_forbidden")
        self.assertEqual(len(res["staged"]), 1)
        self.assertEqual(res["staged"][0]["status"], "shadow")
        # Candidate is NOT active in live tree yet, and surfaces via `shadow_habits` provider in private chat!
        self.assertIsNone(life.tree.node("shadow_ignore_noise"))
        self.assertIn("shadow_ignore_noise", life.maintenance.shadow_habits_context())

    # ── 4. G7 Lossless Legacy Migration (`doctor` / `upgrade` / `rollback` + CLI + `life__state`) ──

    def test_11_g7_lossless_migration_60_custom_nodes_selector_parity_and_byte_exact_rollback(self):
        """G7: Legacy 60+ node agent with custom Selector children upgrades losslessly with
        Selector execution equivalence + render byte parity, exposes read-only `schema_health`,
        and rolls back byte-for-byte via SHA-256 verified snapshot."""
        ident = Identity("legacy-60")
        tree = Tree(ident)
        tree_dir = ident.directory / "tree"

        # Simulate a legacy pre-4-plane Format 8 tree: move builtin context leaves back to root
        # and remove the new 4-plane nodes, plus add 62 custom nodes (including custom Selector children!).
        for name in (
            "experience_curation", "memory_consolidation", "tree_evolution", "evolution_blank_maintenance",
            "own_consolidation", "context_compaction", "self_maintenance", "shared_room_exp", "private_exp",
            "experience_context", "shadow_habits_ctx", "hot_memory_context", "wake_spaces_context", "context_assembly",
            "body_idle_settle", "cognitive_world_probe", "cognitive_branches",
        ):
            p = tree_dir / "nodes" / f"{name}.json"
            if p.exists():
                p.unlink()
        for ctx_name in ("base_context", "wake_context", "wake_calendar_context", "plan_mode_context",
                         "shared_space_context", "natural_voice", "conversational_presence",
                         "action_before_reply", "commons_etiquette"):
            p = tree_dir / "nodes" / f"{ctx_name}.json"
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                raw["parent"] = "root"
                write_node_file(tree_dir, raw)
        # Add 62 custom nodes: 30 under dispatch Selector (after hard owner prefix order>200),
        # and 32 custom context inject leaves under root.
        for i in range(30):
            write_node_file(tree_dir, {
                "name": f"custom_sel_{i:02d}",
                "parent": "dispatch",
                "order": 220.0 + i * 2.0,
                "kind": "leaf",
                "invariant": "soft",
                "enabled": True,
                "about": f"custom selector branch {i}",
                "when": {"all": [{"event": "custom.ping"}, {"fact": f"custom_flag_{i}", "is": True}]},
                "do": {"nothing": True},
            })
        for i in range(32):
            write_node_file(tree_dir, {
                "name": f"custom_ctx_{i:02d}",
                "parent": "root",
                "order": 260.0 + i,
                "kind": "leaf",
                "invariant": "soft",
                "enabled": True,
                "about": f"custom context {i}",
                "when": {"fact": "chat_others", "is": False},
                "do": {"inject": {"text": f"custom rule {i}"}},
            })
        if tree.git.is_repo():
            tree.git.commit_all("seed legacy 60+ custom node tree", author="agent")

        # Seed experience stream so render parity tests real content!
        stream = ExperienceStream(ident.directory)
        stream.append(chat="place-proj", place="project:proj", trust="private_owner", speaker="owner", speaker_role="owner", text="Private line")
        stream.append(chat="place-commons-room-dev", place="#dev", trust="local_commons", speaker="peer:opus", speaker_role="peer", text="Room line")

        # Record exact pre-upgrade file bytes
        pre_files = {
            p.relative_to(ident.directory).as_posix(): p.read_bytes()
            for p in sorted((tree_dir / "nodes").glob("*.json"))
        }

        # 1. doctor() detects upgrade_available & lists all 62 custom nodes (read-only!)
        doc_before = migration.doctor(ident)
        self.assertEqual(doc_before["status"], "upgrade_available")
        self.assertIn("context_assembly", doc_before["missing_planes"])
        self.assertIn("self_maintenance", doc_before["missing_planes"])
        self.assertEqual(doc_before["custom_node_count"], 62)
        self.assertEqual(len(doc_before["ambiguous_selector_nodes"]), 30)

        # 2. dry-run writes nothing
        dry = migration.upgrade(ident, dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["changed"])
        self.assertTrue(dry["selector_equivalent"])
        self.assertTrue(dry["render_parity_ok"])
        self.assertEqual(len(dry["preserved_custom_nodes"]), 62)
        self.assertEqual(migration.doctor(ident)["status"], "upgrade_available")

        # 3. apply creates immutable backup + Git tag, upgrades losslessly, keeps all 62 custom nodes in place!
        applied = migration.upgrade(ident, dry_run=False)
        self.assertTrue(applied["ok"])
        self.assertTrue(applied["backup_id"])
        self.assertEqual(len(applied["preserved_custom_nodes"]), 62)
        doc_after = migration.doctor(ident)
        self.assertEqual(doc_after["status"], "current")
        self.assertEqual(doc_after["custom_node_count"], 62)
        # Verify Selector children stayed strictly under `dispatch` with identical order!
        upgraded_tree = Tree(ident)
        for i in range(30):
            n = upgraded_tree.node(f"custom_sel_{i:02d}")
            self.assertIsNotNone(n)
            self.assertEqual(n["parent"], "dispatch")
            self.assertEqual(n["order"], 220.0 + i * 2.0)

        # 4. `life__state` exposes read-only `schema_health`
        life = Life(ident, model=lambda *_a, **_k: _StubChat(["ok"]), orient_on_start=False)
        self._closers.append(life.close)
        snap = life.state_snapshot(MAIN)
        self.assertEqual(snap["schema_health"]["status"], "current")

        # 5. Byte-for-byte rollback restores EXACT pre-upgrade tree files!
        rb = migration.rollback(ident, applied["backup_id"])
        self.assertTrue(rb["ok"])
        self.assertTrue(rb["verified_sha256"])
        post_rb_files = {
            p.relative_to(ident.directory).as_posix(): p.read_bytes()
            for p in sorted((tree_dir / "nodes").glob("*.json"))
        }
        self.assertEqual(pre_files, post_rb_files)
        self.assertEqual(migration.doctor(ident)["status"], "upgrade_available")

    def test_12_cli_doctor_and_upgrade_commands(self):
        """CLI `harness agent doctor --json` and `upgrade --dry-run --json` work end-to-end."""
        from harness_agent import cli as agent_cli
        import io
        from contextlib import redirect_stdout

        ident = Identity("cli-doc")
        Tree(ident)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = agent_cli.agent_main(["--identity", ident.id, "--json", "doctor"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["identity"], ident.id)
        self.assertEqual(data["status"], "current")

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = agent_cli.agent_main(["--identity", ident.id, "--json", "upgrade", "--dry-run"])
        self.assertEqual(rc2, 0)
        data2 = json.loads(buf2.getvalue())
        self.assertTrue(data2["ok"])
        self.assertFalse(data2["changed"])

    # ── 5. Adversarial Review Regression Tests (B1, C3, G3, E3, L1/L2, 6a/6b, 3a/3b, Astra #1-#3) ──

    def test_13_b1_lock_free_compaction_and_c3_emergency_preserves_backoff(self):
        """B1: Slow LLM summarization during Session.compact() does NOT hold `.turn.lock`, so
        concurrent owner messages succeed immediately with zero BlockingIOError; C3: no-gain
        emergency compaction does NOT clear already-armed exponential backoff."""
        t = [1796451000.0]
        compact_entered = threading.Event()
        slow_compact_on = [False]

        class _CompactOnlySlowChat(_StubChat):
            def complete(self, system, messages, **_kw):
                joined = str(system or "") + " " + " ".join(
                    str(m.get("content", "")) for m in (messages or []) if isinstance(m, dict)
                )
                if slow_compact_on[0] and "are you there" not in joined:
                    compact_entered.set()
                    time.sleep(0.8)
                return super().complete(system, messages, **_kw)

        ident = Identity("b1-c3")
        ident.set_setting("daily_budget", 0.0)
        life = Life(
            ident,
            model=lambda *_a, **_k: _CompactOnlySlowChat(["ok"] * 24),
            clock=lambda: t[0],
            orient_on_start=False,
        )
        life.start()
        life.paused = True
        self._closers.append(life.close)

        for i in range(6):
            life.say(MAIN, f"turn {i} " + ("x" * 300), wait=True)

        slow_compact_on[0] = True
        compact_out: dict = {}

        def _run_compact():
            compact_out["res"] = life.maintenance.run_compact_context(MAIN, fill_ratio=0.80, now=t[0])

        th = threading.Thread(target=_run_compact)
        th.start()
        self.assertTrue(compact_entered.wait(timeout=3.0), "compaction never entered slow LLM phase")

        t0 = time.monotonic()
        owner_res = life.say(MAIN, "owner: are you there?", wait=True)
        owner_lat = time.monotonic() - t0
        th.join(timeout=5.0)

        self.assertEqual(owner_res.get("answer"), "ok")
        self.assertLess(owner_lat, 0.5, f"owner turn was blocked by compaction lock: {owner_lat:.3f}s")
        err_rows = [
            r for r in life.chats.read(MAIN)
            if r.get("event") == "error" or "locked" in str(r).lower() or "blockingio" in str(r).lower()
        ]
        self.assertEqual(err_rows, [], f"unexpected lock/error rows: {err_rows}")
        # Prefix-preserving CAS: compaction STILL commits without starvation AND preserves
        # the newly appended concurrent owner message in the kept tail (a2)!
        self.assertTrue(
            compact_out.get("res", {}).get("compacted"),
            f"prefix-preserving compaction should commit under concurrent append: {compact_out}",
        )
        sess = life._session(MAIN)
        tail_texts = " ".join(str(m.get("content") or "") for m in (sess.state.get("messages") or ()))
        self.assertIn("are you there?", tail_texts)

        # C3: Arm backoff with a no-gain regular compaction, then run a no-gain emergency compaction.
        with mock.patch.object(sess, "compact", return_value={"compacted": True, "messages": 1, "summary": "s"}):
            c1 = life.maintenance.run_compact_context(MAIN, fill_ratio=0.82, post_fill_ratio=0.79, now=t[0])
            armed_until = c1["backoff_until"]
            self.assertGreater(armed_until, t[0])
            em = life.maintenance.run_compact_context(
                MAIN, fill_ratio=0.92, post_fill_ratio=0.90, emergency=True, now=t[0] + 5.0
            )
        self.assertGreaterEqual(em["backoff_until"], armed_until)
        self.assertFalse(life.maintenance.blackboard_facts(t[0] + 10.0)["compact_backoff_ok"])

    def test_14_g3_and_e3_maintenance_memory_hygiene_and_hot_budget_rejection(self):
        """G3: `update_memory` writes do NOT inflate `learning.facts()['memory_delta_count']`;
        E3: When hot memory already exceeds `hot_limit` (4000 chars), hot proposals reject honestly."""
        life, ident, _, _ = self._make_life("g3-e3")
        ev = life.experience.append(
            chat=MAIN, place="main", trust="private_owner",
            speaker="owner", speaker_role="owner", text="Build target uses Python 3.11",
        )
        before_delta = life._view(chat=MAIN)["facts"]["memory_delta_count"]
        res = life.maintenance.run_update_memory(
            MAIN,
            proposals=[{"key": "py_target", "text": "Python 3.11", "source_event_seqs": [ev["seq"]]}],
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "committed")
        after_delta = life._view(chat=MAIN)["facts"]["memory_delta_count"]
        self.assertEqual(after_delta, before_delta)

        # E3: Fill hot memory past 4000-char hot_limit without hitting hard MEMORY_CHARS.
        for i in range(10):
            ident.remember(f"hot_seed_{i}", "A" * 420, scope="global", source="main", expected=ident.memory()["revision"])
        e3 = life.maintenance.run_update_memory(
            MAIN,
            proposals=[{"key": "hot_overflow", "text": "B" * 200, "scope": "global", "source_event_seqs": [ev["seq"]]}],
        )
        self.assertFalse(e3["ok"])
        self.assertEqual(e3["status"], "failed")
        self.assertEqual(e3["rejected"][0]["reason"], "hot_budget_exceeded")

    def test_15_l1_l2_private_deliberate_actions_do_not_leak_into_shared_room(self):
        """L1/L2: Deliberate `self_action` rows in private `main` or `project:*` chats NEVER leak
        owner intention text, private outcome prose, or private filenames into `#lounge`."""
        life, _, _, room_chat = self._make_life("l1-l2-leak")
        other_priv = "place-proj-other"
        life.chats.ensure(other_priv, kind="place", title="Other Priv", place="other")
        act_main = life.experience.record_self_action(
            chat=MAIN,
            place="main",
            trust="private_owner",
            origin="deliberate",
            trigger="intention.due(OWNERWHAT 体检预约)",
            trigger_event={"kind": "intention.due", "initiator": "owner", "channel_trust": "private_owner"},
            trigger_initiator="owner",
            trigger_channel_trust="private_owner",
            status="handled",
            outcome="OUTNOTE 体检已改期到周五",
        )
        act_proj = life.experience.record_self_action(
            chat="place-proj-hr",
            place="project:hr",
            trust="private_owner",
            origin="deliberate",
            trigger="write_file(SECRETFILE_薪资.xlsx)",
            trigger_event={"kind": "tool.write", "initiator": "owner", "channel_trust": "private_owner"},
            trigger_initiator="owner",
            trigger_channel_trust="private_owner",
            status="completed",
            outcome="PROJNOTE updated SECRETFILE_薪资.xlsx",
        )
        priv_ctx = life._session(other_priv)._turn_context()
        room_ctx = life._session(room_chat)._turn_context()

        # Private chat retains full visibility; shared room `#lounge` drops all private tokens
        # AND (Unified Self v4) emits zero `self @ private` existence/status shell for unapproved actions.
        for tok in ("OWNERWHAT", "OUTNOTE", "体检", "SECRETFILE_薪资.xlsx", "PROJNOTE"):
            self.assertIn(tok, priv_ctx)
            self.assertNotIn(tok, room_ctx, f"private token {tok!r} leaked into shared room")
        self.assertIn(act_main["action_id"], priv_ctx)
        self.assertIn("status=handled", priv_ctx)
        self.assertIn(act_proj["action_id"], priv_ctx)
        self.assertNotIn(act_main["action_id"], room_ctx)
        self.assertNotIn(act_proj["action_id"], room_ctx)
        self.assertNotIn("self @ private]", room_ctx)

    def test_16_idle_readonly_shell_and_read_steps_stay_out_of_ledger(self):
        """6a/6b + H3-shell: Silent idle wakes that only run a read-only shell command (`run`/`shell`/`bash`)
        or read a file (`read`) book ZERO action ledger rows; a shell command that writes a workspace file
        or fails DOES book an action ledger row."""
        life, ident, _, _ = self._make_life("idle-ro-6ab")
        sess = life._session(MAIN)
        ws = ident.workspace_dir()
        ws.mkdir(parents=True, exist_ok=True)

        for step_ev, step_kwargs in (
            (None, {}),
            ("task_step", {"kind": "skill", "skill": "run", "label": "Run wc -l", "ok": True, "args": {"command": "wc -l x"}}),
            ("task_step", {"kind": "skill", "skill": "read", "label": "Read notes.md", "ok": True, "args": {"path": "notes.md"}}),
            ("action", {"verb": "shell", "args": {"command": "wc -l experience.jsonl"}}),
            ("action", {"verb": "bash", "args": {"command": "ls -la"}}),
        ):
            def _fake_wake(*_a, _ev=step_ev, _kw=step_kwargs, **_k):
                if _ev:
                    life.chats.record(MAIN, _ev, **_kw)
                sess._silent_tool_note = "looked, nothing to do"
                return None

            with mock.patch.object(sess, "wake", side_effect=_fake_wake):
                res = life._run(MAIN, Job("wake", MAIN, why=["open quiet time"], whose="own", settle_on_quiet=True))
            self.assertFalse(res.get("substantive"), (_ev := step_ev, step_kwargs))
            self.assertEqual([e for e in life.experience.entries() if e.get("kind") == "self_action"], [])

        # Shell command that ACTUALLY writes a file in workspace MUST be booked (`workspace_mutated=True`)!
        def _fake_shell_write(*_a, **_k):
            (ws / "from_shell.txt").write_text("shell wrote this\n", encoding="utf-8")
            life.chats.record(MAIN, "task_step", kind="skill", skill="run", ok=True, args={"command": "echo hi > from_shell.txt"})
            sess._silent_tool_note = "wrote file via shell"
            return None

        with mock.patch.object(sess, "wake", side_effect=_fake_shell_write):
            res_w = life._run(MAIN, Job("wake", MAIN, why=["open quiet time"], whose="own", settle_on_quiet=True))
        self.assertTrue(res_w.get("substantive"))
        acts_w = [e for e in life.experience.entries() if e.get("kind") == "self_action"]
        self.assertEqual(len(acts_w), 1)
        self.assertEqual(acts_w[0]["status"], "completed")

        # Failed shell command MUST still be booked!
        def _fake_fail(*_a, **_k):
            life.chats.record(MAIN, "task_step", kind="skill", skill="run", ok=False, error="exit 1")
            sess._silent_tool_note = "command failed"
            return None

        with mock.patch.object(sess, "wake", side_effect=_fake_fail):
            life._run(MAIN, Job("wake", MAIN, why=["open quiet time"], whose="own", settle_on_quiet=True))
        acts = [e for e in life.experience.entries() if e.get("kind") == "self_action"]
        self.assertEqual(len(acts), 2)
        self.assertEqual(acts[-1]["status"], "failed")

    def test_17_migration_zero_stray_rollback_force_guard_collision_and_crash_recovery(self):
        """3a/3b + Astra #1/#2/#3: rollback leaves zero stray `.experience.lock`; post-upgrade edit
        causes default rollback refusal (`force=False`) + pre-rollback safety snapshot and succeeds
        with `force=True`; plane collision aborts loudly; mid-apply crash auto-recovers cleanly."""
        ident = Identity("mig-hardening")
        tree = Tree(ident)
        tree_dir = ident.directory / "tree"
        for name in (
            "experience_curation", "memory_consolidation", "tree_evolution", "evolution_blank_maintenance",
            "own_consolidation", "context_compaction", "self_maintenance", "shared_room_exp", "private_exp",
            "experience_context", "shadow_habits_ctx", "hot_memory_context", "wake_spaces_context", "context_assembly",
            "body_idle_settle", "cognitive_world_probe", "cognitive_branches",
        ):
            p = tree_dir / "nodes" / f"{name}.json"
            if p.exists():
                p.unlink()
        for ctx_name in ("base_context", "wake_context", "wake_calendar_context", "plan_mode_context",
                         "shared_space_context", "natural_voice", "conversational_presence",
                         "action_before_reply", "commons_etiquette"):
            p = tree_dir / "nodes" / f"{ctx_name}.json"
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                raw["parent"] = "root"
                write_node_file(tree_dir, raw)
        if tree.git.is_repo():
            tree.git.commit_all("seed legacy for hardening", author="agent")

        def _non_backup_files() -> set[str]:
            return {
                p.relative_to(ident.directory).as_posix()
                for p in ident.directory.rglob("*")
                if p.is_file()
                and not p.relative_to(ident.directory).as_posix().startswith(("tree/.git/", "backups/"))
            }

        before_files = _non_backup_files()
        # Astra #2: Simulate a mid-apply crash during node swap -> automatic crash recovery restores exact files!
        real_copy2 = migration.shutil.copy2
        copy_count = [0]

        def _flaky_copy2(src, dst, *a, **kw):
            if "staging" in str(src):
                copy_count[0] += 1
                if copy_count[0] == 2:
                    raise OSError("simulated mid-swap disk error")
            return real_copy2(src, dst, *a, **kw)

        with mock.patch.object(migration.shutil, "copy2", side_effect=_flaky_copy2):
            with self.assertRaises(OSError):
                migration.upgrade(ident, dry_run=False)
        self.assertEqual(_non_backup_files(), before_files)
        self.assertEqual(migration.doctor(ident)["status"], "upgrade_available")

        # Clean apply -> add post-upgrade node `c_later` -> default rollback MUST refuse & preserve `c_later` (3b)!
        applied = migration.upgrade(ident, dry_run=False)
        write_node_file(tree_dir, {
            "name": "c_later",
            "parent": "dispatch",
            "order": 350.0,
            "kind": "leaf",
            "invariant": "soft",
            "enabled": True,
            "about": "added after upgrade",
            "when": {"event": "later.ping"},
            "do": {"nothing": True},
        })
        if tree.git.is_repo():
            tree.git.commit_all("add c_later after upgrade", author="agent")

        with self.assertRaises(ValueError) as ctx:
            migration.rollback(ident, applied["backup_id"], force=False)
        self.assertIn("c_later", str(ctx.exception))
        self.assertTrue((tree_dir / "nodes" / "c_later.json").is_file())
        # Pre-rollback safety snapshot tag was created!
        tags = tree.git.list_tags() if hasattr(tree.git, "list_tags") else []
        if tags:
            self.assertTrue(any("pre-rollback" in tg for tg in tags), tags)

        # Explicit `force=True` rolls back cleanly with ZERO stray files (including no `.experience.lock` — 3a)!
        rb = migration.rollback(ident, applied["backup_id"], force=True)
        self.assertTrue(rb["ok"])
        self.assertFalse((tree_dir / "nodes" / "c_later.json").exists())
        self.assertEqual(_non_backup_files(), before_files)

        # Astra #1: Plane name collision (`context_assembly` as leaf) is flagged in doctor() and rejected in upgrade().
        write_node_file(tree_dir, {
            "name": "context_assembly",
            "parent": "root",
            "order": 360.0,
            "kind": "leaf",
            "invariant": "soft",
            "enabled": True,
            "about": "colliding user leaf",
            "when": {"event": "collision.ping"},
            "do": {"nothing": True},
        })
        doc_col = migration.doctor(ident)
        self.assertTrue(any(c.get("node") == "context_assembly" for c in doc_col.get("plane_conflicts", [])))
        with self.assertRaises(ValueError):
            migration.upgrade(ident, dry_run=True)

    def test_18_own_lifecycle_events_attributed_to_own_not_external(self):
        """Internal own-lifecycle events (`turn.settled`, `world.idle`, `chat.child_done`,
        `chat.quiet`, `learning.consolidate_ready`, `sleep.deferred_ready`, own `asp.outcome`)
        attribute to `trigger_initiator='own'` / `trigger_channel_trust='private_owner'` (never
        `external` / `untrusted`), while external `folder.changed` without `own=True` remains
        `external` / `untrusted`."""
        life, _, _, _ = self._make_life("own-lifecycle")
        for ev in (
            {"kind": "turn.settled", "scope": "internal", "chat": MAIN, "data": {"source": "action"}},
            {"kind": "world.idle", "scope": "internal", "data": {}},
            {"kind": "chat.child_done", "scope": "internal", "chat": MAIN, "data": {"child": "sub-1"}},
            {"kind": "chat.quiet", "scope": "internal", "data": {"chat": MAIN}},
            {"kind": "learning.consolidate_ready", "scope": "internal", "data": {}},
            {"kind": "sleep.deferred_ready", "scope": "internal", "data": {"count": 1}},
            {"kind": "asp.outcome", "scope": "internal", "origin_whose": "own", "end": "failed", "verb": "skill.x"},
        ):
            snap = life._compact_trigger_event(ev)
            self.assertIsNotNone(snap, ev)
            self.assertEqual(snap["initiator"], "own", ev)
            self.assertEqual(snap["channel_trust"], "private_owner", ev)
            self.assertEqual(snap["provenance"], "own", ev)
            self.assertFalse(snap.get("untrusted_source"), ev)

        # Negative control: external folder change with no `own=True` stays external / untrusted!
        ext_snap = life._compact_trigger_event({"kind": "folder.changed", "scope": "world", "data": {"path": "x.py"}})
        self.assertEqual(ext_snap["initiator"], "external")
        self.assertEqual(ext_snap["channel_trust"], "untrusted")
        self.assertEqual(ext_snap["provenance"], "external")

    def test_19_hard_kill_upgrade_with_concurrent_second_window_waits_then_recovers(self):
        """Astra #1 + seq 747: Real OS subprocess hard-kill (`SIGKILL`/`TerminateProcess`) mid-upgrade
        with a concurrent second window opening `Tree(identity)` while writer is paused holding
        `.upgrade.lock`: second window waits safely (never races or corrupts live writer), then
        immediately recovers byte-exact pre-upgrade tree on writer kill and dispatches cleanly."""
        import subprocess

        ident = Identity("mig-sigkill")
        tree = Tree(ident)
        tree_dir = ident.directory / "tree"
        for name in (
            "experience_curation", "memory_consolidation", "tree_evolution", "evolution_blank_maintenance",
            "own_consolidation", "context_compaction", "self_maintenance", "shared_room_exp", "private_exp",
            "experience_context", "shadow_habits_ctx", "hot_memory_context", "wake_spaces_context", "context_assembly",
            "body_idle_settle", "cognitive_world_probe", "cognitive_branches",
        ):
            p = tree_dir / "nodes" / f"{name}.json"
            if p.exists():
                p.unlink()
        for ctx_name in ("base_context", "wake_context", "wake_calendar_context", "plan_mode_context",
                         "shared_space_context", "natural_voice", "conversational_presence",
                         "action_before_reply", "commons_etiquette"):
            p = tree_dir / "nodes" / f"{ctx_name}.json"
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                raw["parent"] = "root"
                write_node_file(tree_dir, raw)
        write_node_file(tree_dir, {
            "name": "c_keep_sigkill",
            "parent": "root",
            "order": 350.0,
            "kind": "leaf",
            "invariant": "soft",
            "enabled": True,
            "about": "custom node preserved across kill recovery",
            "when": {"event": "probe.sigkill"},
            "do": {"nothing": True},
        })
        if tree.git.is_repo():
            tree.git.commit_all("seed legacy for sigkill recovery", author="agent")

        pre_node_hashes = migration._snapshot_tree_node_hashes(ident.directory)
        sentinel = self.root / "upgrade_paused.sentinel"
        py_paths = os.pathsep.join([
            str(_ROOT / "src"),
            str(_ROOT / "packages" / "agent"),
            str(_ROOT / "packages" / "external-agents"),
            str(_ROOT / "tests"),
        ])
        child_env = {
            **os.environ,
            "PYTHONPATH": py_paths,
            "HARNESS_DATA": str(self.root / "data"),
            "HARNESS_HOME": str(self.root / "home"),
        }

        # Subprocess #1: real upgrade paused right after copying the 1st live node file via
        # test-only monkeypatch of `shutil.copy2` (no production test env switches!).
        writer_code = (
            "import shutil, time; from pathlib import Path; "
            "from harness_agent.memory.state import Identity; "
            "from harness_agent.tree import migration; "
            f"sentinel = Path({str(sentinel)!r}); "
            "orig_copy2 = shutil.copy2; count = [0]\n"
            "def paused_copy2(src, dst, *a, **kw):\n"
            "    res = orig_copy2(src, dst, *a, **kw)\n"
            "    if 'staging' in str(src) and 'nodes' in str(dst):\n"
            "        count[0] += 1\n"
            "        if count[0] == 1:\n"
            "            sentinel.write_text('paused', encoding='utf-8')\n"
            "            while sentinel.exists(): time.sleep(0.05)\n"
            "    return res\n"
            "migration.shutil.copy2 = paused_copy2\n"
            "migration.upgrade(Identity('mig-sigkill'), dry_run=False)\n"
        )
        proc1 = subprocess.Popen(
            [sys.executable, "-c", writer_code],
            env=child_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        proc2 = None
        try:
            deadline = time.monotonic() + 15.0
            while not sentinel.is_file():
                if proc1.poll() is not None:
                    out1, err1 = proc1.communicate(timeout=5)
                    self.fail(f"writer exited prematurely rc={proc1.returncode}: {out1} {err1}")
                if time.monotonic() > deadline:
                    self.fail("writer never reached pause sentinel")
                time.sleep(0.05)

            # Confirm pending marker is on disk and live tree is mid-swap.
            self.assertTrue((ident.directory / ".upgrade-pending.json").is_file())
            self.assertNotEqual(migration._snapshot_tree_node_hashes(ident.directory), pre_node_hashes)

            # Subprocess #2: second window opens `Tree(identity)` while writer is STILL ALIVE holding lock.
            reader_code = (
                "import json, time; "
                "from harness_agent.memory.state import Identity; "
                "from harness_agent.tree.reactions import Tree; "
                "from harness_agent.tree import migration; "
                "ident = Identity('mig-sigkill'); "
                "t = Tree(ident); "
                "v = {'event': {'kind': 'probe.sigkill', 'scope': 'world', 'data': {}}, 'facts': {}, 'now': time.time()}; "
                "taken = [x.get('node') for x in t.judge_tick(v, record_use=False).taken]; "
                "hashes = migration._snapshot_tree_node_hashes(ident.directory); "
                "print(json.dumps({'taken': taken, 'hashes': hashes, 'pending': (ident.directory / '.upgrade-pending.json').exists()}))"
            )
            proc2 = subprocess.Popen(
                [sys.executable, "-c", reader_code],
                env=child_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            # Second window MUST wait on `.upgrade.lock` rather than racing or rolling back under live writer!
            time.sleep(0.45)
            self.assertIsNone(proc2.poll(), "second window did not wait on shared .upgrade.lock while writer was alive")
            self.assertTrue((ident.directory / ".upgrade-pending.json").is_file())

            # Now hard-kill writer (`SIGKILL` / `TerminateProcess`)!
            proc1.kill()
            proc1.wait(timeout=5)

            # Second window must now acquire the OS-released lock, auto-recover, and load the intact pre-upgrade tree!
            out2, err2 = proc2.communicate(timeout=15)
            self.assertEqual(proc2.returncode, 0, f"second window failed: {out2}\n{err2}")
            res2 = json.loads(out2.strip().splitlines()[-1])
            self.assertFalse(res2["pending"])
            self.assertEqual(res2["hashes"], pre_node_hashes)
            self.assertIn("c_keep_sigkill", res2["taken"])
            self.assertFalse((ident.directory / ".upgrade-pending.json").exists())
            self.assertFalse((ident.directory / ".upgrade.lock").exists())
            self.assertEqual(migration._snapshot_tree_node_hashes(ident.directory), pre_node_hashes)
        finally:
            for p in (proc1, proc2):
                if p is not None:
                    if p.poll() is None:
                        p.kill()
                        try:
                            p.wait(timeout=3)
                        except Exception:
                            pass
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except Exception:
                                pass

    def test_20_rollback_detects_and_snapshots_non_node_state_file_maintenance_state(self):
        """Astra #2: If ONLY `maintenance-state.json` (non-node rollback target file) is modified
        after upgrade while all node hashes stay identical, default `rollback` refuses without
        overwriting it, saves a pre-rollback safety snapshot containing the modified state file,
        and `rollback(..., force=True)` restores the exact pre-upgrade `maintenance-state.json`."""
        ident = Identity("mig-state-rollback")
        tree = Tree(ident)
        tree_dir = ident.directory / "tree"
        for name in (
            "experience_curation", "memory_consolidation", "tree_evolution", "evolution_blank_maintenance",
            "own_consolidation", "context_compaction", "self_maintenance", "shared_room_exp", "private_exp",
            "experience_context", "shadow_habits_ctx", "hot_memory_context", "wake_spaces_context", "context_assembly",
            "body_idle_settle", "cognitive_world_probe", "cognitive_branches",
        ):
            p = tree_dir / "nodes" / f"{name}.json"
            if p.exists():
                p.unlink()
        for ctx_name in ("base_context", "wake_context", "wake_calendar_context", "plan_mode_context",
                         "shared_space_context", "natural_voice", "conversational_presence",
                         "action_before_reply", "commons_etiquette"):
            p = tree_dir / "nodes" / f"{ctx_name}.json"
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                raw["parent"] = "root"
                write_node_file(tree_dir, raw)
        if tree.git.is_repo():
            tree.git.commit_all("seed legacy with maintenance-state", author="agent")

        ms_path = ident.directory / "maintenance-state.json"
        pre_state_text = json.dumps({"cursors": {"curate_experience": 1}, "tag": "pre-upgrade"}, indent=2) + "\n"
        ms_path.write_text(pre_state_text, encoding="utf-8")

        applied = migration.upgrade(ident, dry_run=False)
        backup_id = applied["backup_id"]

        # Modify ONLY `maintenance-state.json` (all tree nodes untouched!).
        post_state_text = json.dumps({"cursors": {"curate_experience": 99}, "tag": "post-upgrade-edit"}, indent=2) + "\n"
        ms_path.write_text(post_state_text, encoding="utf-8")

        # Default rollback MUST refuse and preserve the new `maintenance-state.json` + save a safety snapshot!
        with self.assertRaises(ValueError) as ctx:
            migration.rollback(ident, backup_id, force=False)
        self.assertIn("maintenance-state.json", str(ctx.exception))
        self.assertEqual(ms_path.read_text(encoding="utf-8"), post_state_text)

        snaps = sorted((ident.directory / "backups").glob(f"pre-rollback-{backup_id}-*"))
        self.assertTrue(snaps, "expected pre-rollback safety snapshot directory")
        snap_ms = snaps[-1] / "files" / "maintenance-state.json"
        self.assertTrue(snap_ms.is_file(), "pre-rollback safety snapshot missing maintenance-state.json")
        self.assertEqual(snap_ms.read_text(encoding="utf-8"), post_state_text)

        # Explicit `force=True` saves a safety snapshot AND restores exact pre-upgrade `maintenance-state.json`!
        rb = migration.rollback(ident, backup_id, force=True)
        self.assertTrue(rb["ok"])
        self.assertIn("maintenance-state.json", rb.get("discarded_later_changes", []))
        self.assertEqual(ms_path.read_text(encoding="utf-8"), pre_state_text)
        force_snap_ms = ident.directory / "backups" / rb["pre_rollback_snapshot"] / "files" / "maintenance-state.json"
        self.assertEqual(force_snap_ms.read_text(encoding="utf-8"), post_state_text)

    def test_21_dry_run_dispatch_recorder_distinguishes_ordered_sequences_aba_vs_aab(self):
        """Astra #3: `_record_dry_run_dispatch` returns an exact ordered list `[(node, answer), ...]`
        without count aggregation, strictly distinguishing `[A, B, A]` from `[A, A, B]`."""
        seq_aba = SimpleNamespace(
            judge_tick=lambda view, record_use=False: SimpleNamespace(
                taken=[
                    {"node": "A", "answer": {"skill": "s1"}},
                    {"node": "B", "answer": {"skill": "s2"}},
                    {"node": "A", "answer": {"skill": "s1"}},
                ]
            )
        )
        seq_aab = SimpleNamespace(
            judge_tick=lambda view, record_use=False: SimpleNamespace(
                taken=[
                    {"node": "A", "answer": {"skill": "s1"}},
                    {"node": "A", "answer": {"skill": "s1"}},
                    {"node": "B", "answer": {"skill": "s2"}},
                ]
            )
        )
        rec_aba = migration._record_dry_run_dispatch(seq_aba, {})
        rec_aab = migration._record_dry_run_dispatch(seq_aab, {})
        self.assertEqual(
            rec_aba,
            [("A", '{"skill": "s1"}'), ("B", '{"skill": "s2"}'), ("A", '{"skill": "s1"}')],
        )
        self.assertEqual(
            rec_aab,
            [("A", '{"skill": "s1"}'), ("A", '{"skill": "s1"}'), ("B", '{"skill": "s2"}')],
        )
        self.assertNotEqual(rec_aba, rec_aab)

        ok, issues = migration._check_selector_equivalence(
            {}, {}, before_tree=seq_aba, after_tree=seq_aab
        )
        self.assertFalse(ok)
        self.assertTrue(any("dry-run dispatch mismatch" in m for m in issues), issues)

    def test_22_reader_first_holds_migration_lock_blocking_writer_until_complete_old_tree_read(self):
        """Astra seq 771 #1: Reader enters `_reload_from_disk` first (holding `tree_migration_lock`),
        pauses before finishing `load_nodes_from_dir`, while a concurrent writer starts `upgrade(dry_run=False)`.
        Writer MUST block until reader finishes reading the complete old tree; reader never sees a mixed tree;
        after reader releases the lock, writer completes cleanly."""
        import subprocess

        ident = Identity("mig-reader-first")
        tree = Tree(ident)
        tree_dir = ident.directory / "tree"
        for name in (
            "experience_curation", "memory_consolidation", "tree_evolution", "evolution_blank_maintenance",
            "own_consolidation", "context_compaction", "self_maintenance", "shared_room_exp", "private_exp",
            "experience_context", "shadow_habits_ctx", "hot_memory_context", "wake_spaces_context", "context_assembly",
            "body_idle_settle", "cognitive_world_probe", "cognitive_branches",
        ):
            p = tree_dir / "nodes" / f"{name}.json"
            if p.exists():
                p.unlink()
        for ctx_name in ("base_context", "wake_context", "wake_calendar_context", "plan_mode_context",
                         "shared_space_context", "natural_voice", "conversational_presence",
                         "action_before_reply", "commons_etiquette"):
            p = tree_dir / "nodes" / f"{ctx_name}.json"
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                raw["parent"] = "root"
                write_node_file(tree_dir, raw)
        if tree.git.is_repo():
            tree.git.commit_all("seed legacy for reader-first lock test", author="agent")

        pre_node_hashes = migration._snapshot_tree_node_hashes(ident.directory)
        sentinel = self.root / "reader_paused.sentinel"
        py_paths = os.pathsep.join([
            str(_ROOT / "src"),
            str(_ROOT / "packages" / "agent"),
            str(_ROOT / "packages" / "external-agents"),
            str(_ROOT / "tests"),
        ])
        child_env = {
            **os.environ,
            "PYTHONPATH": py_paths,
            "HARNESS_DATA": str(self.root / "data"),
            "HARNESS_HOME": str(self.root / "home"),
        }

        reader_code = (
            "import json, time; from pathlib import Path; "
            "from harness_agent.memory.state import Identity; "
            "from harness_agent.tree import reactions; "
            f"sentinel = Path({str(sentinel)!r}); "
            "orig_load = reactions.load_nodes_from_dir; paused_once = [False]\n"
            "def paused_load(repo_dir):\n"
            "    if not paused_once[0]:\n"
            "        paused_once[0] = True\n"
            "        sentinel.write_text('reader_in_lock', encoding='utf-8')\n"
            "        while sentinel.exists(): time.sleep(0.05)\n"
            "    return orig_load(repo_dir)\n"
            "reactions.load_nodes_from_dir = paused_load\n"
            "t = reactions.Tree(Identity('mig-reader-first'))\n"
            "print(json.dumps({'has_ctx_plane': t.node('context_assembly') is not None, 'count': len(t.data['nodes'])}))\n"
        )
        writer_code = (
            "import json; "
            "from harness_agent.memory.state import Identity; "
            "from harness_agent.tree import migration; "
            "rep = migration.upgrade(Identity('mig-reader-first'), dry_run=False); "
            "print(json.dumps({'ok': rep.get('ok'), 'changed': rep.get('changed')}))"
        )

        reader = subprocess.Popen(
            [sys.executable, "-c", reader_code],
            env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        writer = None
        try:
            deadline = time.monotonic() + 15.0
            while not sentinel.is_file():
                if reader.poll() is not None:
                    out_r, err_r = reader.communicate(timeout=5)
                    self.fail(f"reader exited early rc={reader.returncode}: {out_r} {err_r}")
                if time.monotonic() > deadline:
                    self.fail("reader never paused inside _reload_from_disk")
                time.sleep(0.05)

            # Launch writer while reader holds `tree_migration_lock` inside `_reload_from_disk`.
            writer = subprocess.Popen(
                [sys.executable, "-c", writer_code],
                env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            time.sleep(0.45)
            # Writer MUST still be waiting and live files MUST remain 100% untouched old tree!
            self.assertIsNone(writer.poll(), "writer did not wait for reader holding tree_migration_lock")
            self.assertEqual(migration._snapshot_tree_node_hashes(ident.directory), pre_node_hashes)
            self.assertFalse((ident.directory / ".upgrade-pending.json").exists())

            # Release reader -> reader finishes with complete OLD tree, then writer completes upgrade!
            sentinel.unlink()
            out_r, err_r = reader.communicate(timeout=15)
            self.assertEqual(reader.returncode, 0, f"reader failed: {out_r}\n{err_r}")
            r_res = json.loads(out_r.strip().splitlines()[-1])
            self.assertFalse(r_res["has_ctx_plane"])
            self.assertEqual(r_res["count"], len(pre_node_hashes))

            out_w, err_w = writer.communicate(timeout=20)
            self.assertEqual(writer.returncode, 0, f"writer failed: {out_w}\n{err_w}")
            w_res = json.loads(out_w.strip().splitlines()[-1])
            self.assertTrue(w_res["ok"])
            self.assertTrue(w_res["changed"])
            self.assertEqual(migration.doctor(ident)["status"], "current")
        finally:
            if sentinel.exists():
                try:
                    sentinel.unlink()
                except OSError:
                    pass
            for p in (reader, writer):
                if p is not None:
                    if p.poll() is None:
                        p.kill()
                        try:
                            p.wait(timeout=3)
                        except Exception:
                            pass
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except Exception:
                                pass

    def _make_legacy_identity(self, name: str) -> Identity:
        """Create a real pre-4-plane identity where `wake_context` (and sibling context leaves)
        still sit directly under `root` and the 4-plane nodes do not exist yet."""
        ident = Identity(name)
        tree = Tree(ident)
        tree_dir = ident.directory / "tree"
        for nname in (
            "experience_curation", "memory_consolidation", "tree_evolution", "evolution_blank_maintenance",
            "own_consolidation", "context_compaction", "self_maintenance", "shared_room_exp", "private_exp",
            "experience_context", "shadow_habits_ctx", "hot_memory_context", "wake_spaces_context", "context_assembly",
            "body_idle_settle", "cognitive_world_probe", "cognitive_branches",
        ):
            p = tree_dir / "nodes" / f"{nname}.json"
            if p.exists():
                p.unlink()
        for ctx_name in ("base_context", "wake_context", "wake_calendar_context", "plan_mode_context",
                         "shared_space_context", "natural_voice", "conversational_presence",
                         "action_before_reply", "commons_etiquette"):
            p = tree_dir / "nodes" / f"{ctx_name}.json"
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                raw["parent"] = "root"
                write_node_file(tree_dir, raw)
        if tree.git.is_repo():
            tree.git.commit_all(f"seed legacy tree for {name}", author="agent")
        return ident

    def test_23_fail_closed_on_corrupt_pending_upgrade_marker(self):
        """Astra seq 771 #2 + M3: A corrupt `.upgrade-pending.json` MUST raise `RuntimeError` on
        `Tree(identity)` and `recover_pending_upgrade()`, while read-only `doctor(identity)` returns
        structured JSON (`status='upgrade_interrupted'`, `ok=False`, verified-backup remediation),
        and `.upgrade-pending.json` + every tree file stay byte-for-byte unchanged."""
        ident = Identity("mig-corrupt-marker")
        Tree(ident)
        pending_path = ident.directory / ".upgrade-pending.json"
        corrupt_body = "{not valid json"
        pending_path.write_text(corrupt_body, encoding="utf-8")
        tree_before = migration._snapshot_tree_node_hashes(ident.directory)

        with self.assertRaises(RuntimeError):
            Tree(ident)
        self.assertTrue(pending_path.is_file())
        self.assertEqual(pending_path.read_text(encoding="utf-8"), corrupt_body)

        with self.assertRaises(RuntimeError):
            migration.recover_pending_upgrade(ident)
        self.assertTrue(pending_path.is_file())
        self.assertEqual(pending_path.read_text(encoding="utf-8"), corrupt_body)

        doc = migration.doctor(ident)
        self.assertFalse(doc["ok"])
        self.assertEqual(doc["status"], "upgrade_interrupted")
        self.assertTrue(doc["pending_upgrade"])
        self.assertFalse(doc["pending_recoverable"])
        self.assertTrue(doc.get("pending_upgrade_error"))
        self.assertTrue(doc.get("remediation"))
        self.assertTrue(pending_path.is_file())
        self.assertEqual(pending_path.read_text(encoding="utf-8"), corrupt_body)
        self.assertEqual(migration._snapshot_tree_node_hashes(ident.directory), tree_before)

    def test_24_fail_closed_on_missing_or_corrupt_backup_manifest(self):
        """Astra seq 771 #2 + M3: A `.upgrade-pending.json` pointing to a missing backup dir, missing
        `manifest.json`, or empty/invalid `files` map MUST raise `RuntimeError` on `Tree()` and
        `recover_pending_upgrade()`, while `doctor()` stays read-only with `status='upgrade_interrupted'`
        and preserves `.upgrade-pending.json` + all tree files byte-for-byte."""
        ident = Identity("mig-missing-manifest")
        Tree(ident)
        pending_path = ident.directory / ".upgrade-pending.json"
        tree_before = migration._snapshot_tree_node_hashes(ident.directory)

        # Case A: missing backup directory
        marker_a = json.dumps({"backup_id": "999-missing", "backup_dir": str(ident.directory / "backups" / "upgrade-999-missing")})
        pending_path.write_text(marker_a, encoding="utf-8")
        with self.assertRaises(RuntimeError):
            Tree(ident)
        self.assertTrue(pending_path.is_file())
        doc_a = migration.doctor(ident)
        self.assertFalse(doc_a["ok"])
        self.assertEqual(doc_a["status"], "upgrade_interrupted")
        self.assertTrue(pending_path.is_file())
        self.assertEqual(pending_path.read_text(encoding="utf-8"), marker_a)
        self.assertEqual(migration._snapshot_tree_node_hashes(ident.directory), tree_before)

        # Case B: backup directory exists, manifest.json has empty `files`
        bdir = ident.directory / "backups" / "upgrade-999-empty"
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "manifest.json").write_text(json.dumps({"backup_id": "999-empty", "files": {}}), encoding="utf-8")
        marker_b = json.dumps({"backup_id": "999-empty", "backup_dir": str(bdir)})
        pending_path.write_text(marker_b, encoding="utf-8")
        with self.assertRaises(RuntimeError):
            Tree(ident)
        self.assertTrue(pending_path.is_file())
        doc_b = migration.doctor(ident)
        self.assertFalse(doc_b["ok"])
        self.assertEqual(doc_b["status"], "upgrade_interrupted")
        self.assertTrue(pending_path.is_file())
        self.assertEqual(pending_path.read_text(encoding="utf-8"), marker_b)
        self.assertEqual(migration._snapshot_tree_node_hashes(ident.directory), tree_before)

    def test_25_concurrent_tree_edit_during_upgrade_preserves_both_upgrade_and_edit(self):
        """W2a: A live agent editing a node while CLI `upgrade --apply` is paused mid-swap MUST
        block on `tree_migration_lock`, reload the upgraded tree after acquiring the lock, and
        commit an update preserving BOTH the upgraded parent plane and the user's edited field."""
        import subprocess
        import textwrap
        import threading

        ident = self._make_legacy_identity("mig-w2a")
        live_tree = Tree(ident)
        self.assertEqual(live_tree.node("wake_context")["parent"], "root")

        flag = ident.directory.parent / "w2a-paused.flag"
        go = ident.directory.parent / "w2a-go.flag"
        repo_paths = [str(_ROOT / p) for p in ("tests", "src", "packages/agent", "packages/external-agents")]
        writer_code = textwrap.dedent(
            f"""
            import json, os, shutil, sys, time
            sys.path[:0] = {repo_paths!r}
            orig = shutil.copy2
            seen = [0]
            def gated(src, dst, *a, **k):
                res = orig(src, dst, *a, **k)
                s = str(src).replace(chr(92), "/")
                d = str(dst).replace(chr(92), "/")
                if "/staging/nodes/" in s and "/tree/nodes/" in d:
                    seen[0] += 1
                    if seen[0] == 1:
                        open({str(flag)!r}, "w", encoding="utf-8").write("paused")
                        while not os.path.exists({str(go)!r}):
                            time.sleep(0.05)
                return res
            shutil.copy2 = gated
            from harness_agent.memory.state import Identity
            from harness_agent.tree import migration
            out = migration.upgrade(Identity("mig-w2a"), dry_run=False)
            print(json.dumps({{"ok": out["ok"], "changed": out["changed"]}}))
            """
        )
        child_env = {
            **os.environ,
            "HARNESS_DATA": str(self.root / "data"),
            "HARNESS_HOME": str(self.root / "home"),
        }
        writer = subprocess.Popen(
            [sys.executable, "-c", writer_code],
            env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        edit_box: dict[str, Any] = {}
        try:
            deadline = time.monotonic() + 20.0
            while not flag.is_file():
                if writer.poll() is not None:
                    out_w, err_w = writer.communicate(timeout=5)
                    self.fail(f"writer exited before pause rc={writer.returncode}: {out_w}\n{err_w}")
                if time.monotonic() > deadline:
                    self.fail("writer never reached mid-swap pause")
                time.sleep(0.05)

            def _do_edit():
                try:
                    edit_box["row"] = live_tree.evolve(
                        authority="owner",
                        op="edit",
                        name="wake_context",
                        about="OWNER-EDIT-DURING-UPGRADE",
                    )
                except Exception as exc:
                    edit_box["exc"] = exc

            th = threading.Thread(target=_do_edit)
            th.start()
            th.join(0.6)
            self.assertTrue(th.is_alive(), "edit must wait on tree_migration_lock while upgrade holds it")
            nodes_dir = ident.directory / "tree" / "nodes"
            on_disk_mid = any(
                "OWNER-EDIT-DURING-UPGRADE" in p.read_text(encoding="utf-8")
                for p in nodes_dir.glob("*.json")
            )
            self.assertFalse(on_disk_mid, "edit must not write to tree/nodes mid-swap")

            go.write_text("go", encoding="utf-8")
            out_w, err_w = writer.communicate(timeout=30)
            self.assertEqual(writer.returncode, 0, f"writer failed: {out_w}\n{err_w}")
            th.join(15.0)
            self.assertFalse(th.is_alive(), "edit thread did not finish after upgrade released lock")
            self.assertNotIn("exc", edit_box, f"unexpected edit error: {edit_box.get('exc')}")

            row = edit_box.get("row") or {}
            self.assertEqual(row.get("parent"), "context_assembly")
            self.assertEqual(row.get("about"), "OWNER-EDIT-DURING-UPGRADE")

            fresh = Tree(Identity("mig-w2a"))
            wc = fresh.node("wake_context")
            self.assertIsNotNone(wc)
            self.assertEqual(wc["parent"], "context_assembly")
            self.assertEqual(wc["about"], "OWNER-EDIT-DURING-UPGRADE")
            self.assertTrue(fresh.git_status()["clean"])
            self.assertEqual(migration.doctor(Identity("mig-w2a"))["status"], "current")
        finally:
            for p in (flag, go):
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
            if writer.poll() is None:
                writer.kill()
                try:
                    writer.wait(timeout=3)
                except Exception:
                    pass
            for stream in (writer.stdout, writer.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def test_26_stale_precomputed_edit_never_clobbers_upgraded_parent(self):
        """W2b: (A) A live `Tree` loaded before an upgrade reloads under `tree_migration_lock`
        before applying `edit()`, preserving the upgraded parent plane; (B) a pre-computed stale
        payload passed directly to `_commit_nodes` after on-disk HEAD moved raises an explicit
        conflict `ValueError` and leaves the upgraded node intact on disk."""
        # Part A: live stale Tree calling edit() after external upgrade already completed
        ident_a = self._make_legacy_identity("mig-w2b-live")
        stale_a = Tree(ident_a)
        self.assertEqual(stale_a.node("wake_context")["parent"], "root")

        up_a = migration.upgrade(Identity("mig-w2b-live"), dry_run=False)
        self.assertTrue(up_a["ok"] and up_a["changed"])
        # Memory in stale_a still holds pre-upgrade snapshot until edit() runs.
        self.assertEqual(stale_a.node("wake_context")["parent"], "root")

        edited = stale_a.edit("wake_context", about="OWNER-EDIT-AFTER-UPGRADE", authority="owner")
        self.assertEqual(edited["parent"], "context_assembly")
        self.assertEqual(edited["about"], "OWNER-EDIT-AFTER-UPGRADE")

        fresh_a = Tree(Identity("mig-w2b-live"))
        wc_a = fresh_a.node("wake_context")
        self.assertEqual(wc_a["parent"], "context_assembly")
        self.assertEqual(wc_a["about"], "OWNER-EDIT-AFTER-UPGRADE")

        # Part B: pre-computed stale payload passed directly to _commit_nodes after HEAD moved
        ident_b = self._make_legacy_identity("mig-w2b-stale-commit")
        stale_b = Tree(ident_b)
        old_wc = dict(stale_b.node("wake_context"))
        self.assertEqual(old_wc["parent"], "root")
        stale_payload = {**old_wc, "about": "STALE-COMMIT-CLOBBER"}

        up_b = migration.upgrade(Identity("mig-w2b-stale-commit"), dry_run=False)
        self.assertTrue(up_b["ok"] and up_b["changed"])

        with self.assertRaises(ValueError) as ctx:
            stale_b._commit_nodes("stale edit wake_context", author="owner", changed=[stale_payload])
        self.assertIn("conflict", str(ctx.exception).lower())

        fresh_b = Tree(Identity("mig-w2b-stale-commit"))
        wc_b = fresh_b.node("wake_context")
        self.assertEqual(wc_b["parent"], "context_assembly")
        self.assertNotEqual(wc_b["about"], "STALE-COMMIT-CLOBBER")
        self.assertTrue(fresh_b.git_status()["clean"])

    def test_27_m3_cli_doctor_and_upgrade_diagnose_corrupt_marker_readonly_and_rollback_force_rescues(self):
        """M3: Under both a corrupt `.upgrade-pending.json` and a missing backup manifest:
        1. `cli doctor --json` exits non-zero with valid JSON, ZERO traceback, verified-backup
           remediation (never suggesting bare-deleting the marker), and leaves `.upgrade-pending.json`
           + all tree files byte-for-byte unchanged.
        2. `cli upgrade --dry-run --json` exits non-zero with structured JSON, ZERO traceback,
           and leaves all files byte-for-byte unchanged.
        3. `cli upgrade --rollback <verified_backup_id> --force --json` validates the backup's
           SHA-256 hashes, restores the complete pre-upgrade tree cleanly, clears the marker,
           and allows `Tree()` and `doctor --json` (rc=0) to succeed again."""
        import contextlib
        import io
        from harness_agent import cli as agent_cli

        ident = self._make_legacy_identity("mig-m3-cli")
        up = migration.upgrade(ident, dry_run=False)
        self.assertTrue(up["ok"] and up["changed"])
        good_bid = up["backup_id"]
        pending_path = ident.directory / ".upgrade-pending.json"

        for label, marker_body in (
            ("corrupt_marker", '{"backup_id": "trunc'),
            (
                "missing_manifest",
                json.dumps({"backup_id": "missing-999", "backup_dir": str(ident.directory / "backups" / "upgrade-missing-999")}),
            ),
        ):
            pending_path.write_text(marker_body, encoding="utf-8")
            marker_bytes_before = pending_path.read_bytes()
            tree_before = migration._snapshot_rollback_target_hashes(ident.directory)

            buf_doc = io.StringIO()
            with contextlib.redirect_stdout(buf_doc), contextlib.redirect_stderr(buf_doc):
                rc_doc = agent_cli.agent_main(["--identity", ident.id, "--json", "doctor"])
            out_doc = buf_doc.getvalue()
            self.assertNotEqual(rc_doc, 0, f"{label}: doctor must exit non-zero")
            self.assertNotIn("Traceback", out_doc, f"{label}: doctor must not print raw traceback")
            parsed_doc = json.loads(out_doc)
            self.assertFalse(parsed_doc["ok"])
            self.assertEqual(parsed_doc["status"], "upgrade_interrupted")
            self.assertIn(good_bid, parsed_doc.get("verified_backups") or [])
            rem_text = " ".join(parsed_doc.get("remediation") or []).lower()
            self.assertIn("rollback", rem_text)
            self.assertIn("verified", rem_text)
            self.assertNotIn("delete", rem_text)
            self.assertNotIn("rm ", rem_text)
            # Strict byte-for-byte read-only invariant
            self.assertEqual(pending_path.read_bytes(), marker_bytes_before)
            self.assertEqual(migration._snapshot_rollback_target_hashes(ident.directory), tree_before)

            buf_dry = io.StringIO()
            with contextlib.redirect_stdout(buf_dry), contextlib.redirect_stderr(buf_dry):
                rc_dry = agent_cli.agent_main(["--identity", ident.id, "--json", "upgrade", "--dry-run"])
            out_dry = buf_dry.getvalue()
            self.assertNotEqual(rc_dry, 0, f"{label}: upgrade --dry-run must exit non-zero")
            self.assertNotIn("Traceback", out_dry)
            parsed_dry = json.loads(out_dry)
            self.assertFalse(parsed_dry["ok"])
            self.assertEqual(parsed_dry["status"], "upgrade_interrupted")
            self.assertEqual(pending_path.read_bytes(), marker_bytes_before)
            self.assertEqual(migration._snapshot_rollback_target_hashes(ident.directory), tree_before)

        # CLI rescue via SHA-256-verified backup `--rollback <good_bid> --force --json`
        buf_rb = io.StringIO()
        with contextlib.redirect_stdout(buf_rb), contextlib.redirect_stderr(buf_rb):
            rc_rb = agent_cli.agent_main(["--identity", ident.id, "--json", "upgrade", "--rollback", good_bid, "--force"])
        out_rb = buf_rb.getvalue()
        self.assertEqual(rc_rb, 0, f"rescue rollback failed: {out_rb}")
        parsed_rb = json.loads(out_rb)
        self.assertTrue(parsed_rb["ok"])
        self.assertTrue(parsed_rb["verified_sha256"])
        self.assertFalse(pending_path.exists())
        # Restored tree loads cleanly and doctor returns rc=0 (`upgrade_available`).
        restored = Tree(Identity("mig-m3-cli"))
        self.assertEqual(restored.node("wake_context")["parent"], "root")
        buf_ok = io.StringIO()
        with contextlib.redirect_stdout(buf_ok), contextlib.redirect_stderr(buf_ok):
            rc_ok = agent_cli.agent_main(["--identity", ident.id, "--json", "doctor"])
        self.assertEqual(rc_ok, 0)
        self.assertEqual(json.loads(buf_ok.getvalue())["status"], "upgrade_available")

    def test_28_backup_archive_completeness_three_layer_ssot_and_entry_parity(self):
        """Regression for backup-completeness 3-layer SSOT (`_verify_backup_archive`) across all
        3 entry points (`doctor`, `rollback(force=True)`, startup `Tree()`/`recover_pending_upgrade`):
        - Layer 1 (X1/X2): manifest entry dropped while file stays in `files/` (even with recomputed `manifest.sha256`)
        - Layer 2 (X3/X3n): file + manifest entry removed together (`maintenance-state.json` or `tree/nodes/*.json`)
        - Layer 3 (X6): `maintenance-state.json` relabelled to `absent_files`, copy deleted, `manifest.sha256` recomputed
        - Layer 3 (X7/X7b/lightweight): tag deleted, replaced with lightweight tag, or re-pointed to post-upgrade HEAD
          (even with intact backup files and copied tag body)
        - Layer 3 (X8/X8b): `.git/HEAD` removed or Git binary unavailable (`_GIT_BIN = None`) with intact backup files.
        Every single case MUST be refused by all 3 entry points with `.upgrade-pending.json` and live files unchanged."""
        import hashlib
        from harness_agent.tree import tree_git

        def _recompute_digest(bdir: Path) -> None:
            mp = bdir / "manifest.json"
            sha = hashlib.sha256(mp.read_bytes()).hexdigest()
            (bdir / "manifest.sha256").write_text(f"{sha}  manifest.json\n", encoding="utf-8")

        def _edit_manifest(bdir: Path, mutator) -> dict:
            mp = bdir / "manifest.json"
            m = json.loads(mp.read_text(encoding="utf-8"))
            mutator(m)
            mp.write_text(json.dumps(m, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            _recompute_digest(bdir)
            return m

        def _setup_upgraded(name: str):
            ident = self._make_legacy_identity(name)
            (ident.directory / "maintenance-state.json").write_text(json.dumps({"probe": 1}), encoding="utf-8")
            up = migration.upgrade(ident, dry_run=False)
            self.assertTrue(up["ok"] and up["changed"])
            bid = up["backup_id"]
            bdir = ident.directory / "backups" / f"upgrade-{bid}"
            self.assertTrue((bdir / "manifest.sha256").is_file())
            return ident, bid, bdir

        def _assert_all_three_refuse(ident: Identity, bid: str, bdir: Path, label: str, expected_err_substr: str = ""):
            marker = ident.directory / ".upgrade-pending.json"
            marker_body = json.dumps({
                "backup_id": bid,
                "backup_dir": str(bdir),
                "git_tag": None,
                "pid": 0,
            })
            marker.write_text(marker_body, encoding="utf-8")
            (ident.directory / "maintenance-state.json").write_text(json.dumps({"probe": "POST"}), encoding="utf-8")
            live_before = migration._snapshot_rollback_target_hashes(ident.directory)

            # 1. doctor() must not list backup as verified or recommend it with --force
            doc = migration.doctor(ident)
            self.assertFalse(doc["ok"], f"{label}: doctor must report ok=False")
            self.assertEqual(doc["status"], "upgrade_interrupted", f"{label}: doctor status")
            self.assertNotIn(bid, doc.get("verified_backups") or [], f"{label}: damaged backup must not be verified")
            self.assertFalse(
                any(bid in r and "--force" in r for r in (doc.get("remediation") or [])),
                f"{label}: doctor must not recommend damaged backup",
            )
            self.assertEqual(marker.read_text(encoding="utf-8"), marker_body)
            self.assertEqual(migration._snapshot_rollback_target_hashes(ident.directory), live_before)

            # 2. startup Tree() and recover_pending_upgrade() must fail closed
            with self.assertRaises(RuntimeError) as startup_ctx:
                Tree(Identity(ident.id))
            if expected_err_substr:
                self.assertIn(expected_err_substr, str(startup_ctx.exception).lower(), f"{label}: startup error")
            self.assertTrue(marker.is_file(), f"{label}: startup must preserve marker")
            self.assertEqual(marker.read_text(encoding="utf-8"), marker_body)
            self.assertEqual(migration._snapshot_rollback_target_hashes(ident.directory), live_before)

            # 3. rollback(force=True) must refuse before touching live files or marker
            with self.assertRaises((ValueError, RuntimeError)) as rb_ctx:
                migration.rollback(Identity(ident.id), bid, force=True)
            if expected_err_substr:
                self.assertIn(expected_err_substr, str(rb_ctx.exception).lower(), f"{label}: rollback error")
            self.assertTrue(marker.is_file(), f"{label}: rollback --force must preserve marker")
            self.assertEqual(marker.read_text(encoding="utf-8"), marker_body)
            self.assertEqual(migration._snapshot_rollback_target_hashes(ident.directory), live_before)

        # X1: drop maintenance-state.json from manifest, keep file, recompute manifest.sha256
        ident, bid, bdir = _setup_upgraded("mig-bc-x1")
        _edit_manifest(bdir, lambda m: m["files"].pop("maintenance-state.json"))
        _assert_all_three_refuse(ident, bid, bdir, "X1", "mismatch")

        # X2: drop one tree/nodes/*.json from manifest, keep file, recompute manifest.sha256
        ident, bid, bdir = _setup_upgraded("mig-bc-x2")
        m2 = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))
        nk2 = sorted(k for k in m2["files"] if k.startswith("tree/nodes/"))[0]
        _edit_manifest(bdir, lambda m: m["files"].pop(nk2))
        _assert_all_three_refuse(ident, bid, bdir, "X2", "mismatch")

        # X3: remove maintenance-state.json from both files/ and manifest["files"]
        ident, bid, bdir = _setup_upgraded("mig-bc-x3")
        _edit_manifest(bdir, lambda m: m["files"].pop("maintenance-state.json"))
        (bdir / "files" / "maintenance-state.json").unlink()
        _assert_all_three_refuse(ident, bid, bdir, "X3", "rollback scope incomplete")

        # X3n: remove a tree/nodes/*.json from both files/ and manifest["files"]
        ident, bid, bdir = _setup_upgraded("mig-bc-x3n")
        m3n = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))
        nk3n = sorted(k for k in m3n["files"] if k.startswith("tree/nodes/"))[-1]
        _edit_manifest(bdir, lambda m: m["files"].pop(nk3n))
        (bdir / "files" / nk3n).unlink()
        _assert_all_three_refuse(ident, bid, bdir, "X3n", "inventory_sha256 mismatch")

        # X6: relabel maintenance-state.json into absent_files, delete backup copy, recompute manifest.sha256
        ident, bid, bdir = _setup_upgraded("mig-bc-x6")
        def _to_absent(m):
            m["files"].pop("maintenance-state.json", None)
            m["absent_files"] = sorted(set(m.get("absent_files") or []) | {"maintenance-state.json"})
        _edit_manifest(bdir, _to_absent)
        (bdir / "files" / "maintenance-state.json").unlink()
        _assert_all_three_refuse(ident, bid, bdir, "X6", "inventory_sha256 mismatch")

        # X7 / lightweight / X7b (WITH 100% INTACT BACKUP DIR — pure Layer-3 anchor attacks!)
        ident, bid, bdir = _setup_upgraded("mig-bc-x7-pure")
        td = ident.directory / "tree"
        tag = f"backup/pre-upgrade-{bid}"
        orig_cat = tree_git._run_git(td, "cat-file", "tag", f"refs/tags/{tag}").stdout
        _, _, orig_body = orig_cat.partition("\n\n")
        post_head = tree_git._run_git(td, "rev-parse", "HEAD").stdout.strip()
        pre_head = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))["pre_upgrade_head"]
        self.assertNotEqual(post_head, pre_head)

        # X7 pure: tag deleted
        tree_git._run_git(td, "tag", "-d", tag)
        _assert_all_three_refuse(ident, bid, bdir, "X7-pure-deleted-tag", "annotated tag")

        # Lightweight tag pointing at pre_head (must be rejected; only annotated tag objects carry inventory_sha256)
        tree_git._run_git(td, "tag", tag, pre_head)
        _assert_all_three_refuse(ident, bid, bdir, "X7-lightweight-tag", "annotated tag")

        # X7b pure: annotated tag re-pointed at post_head WITH copied original tag body!
        tree_git._run_git(td, "tag", "-f", "-a", tag, post_head, "-m", orig_body.strip())
        _assert_all_three_refuse(ident, bid, bdir, "X7b-repointed-copied-body", "commit mismatch")

        # X8b pure: intact backup dir, corrupted tree/.git/HEAD
        ident_g, bid_g, bdir_g = _setup_upgraded("mig-bc-x8-pure")
        head_file = ident_g.directory / "tree" / ".git" / "HEAD"
        saved_head = head_file.read_bytes()
        try:
            head_file.unlink()
            _assert_all_three_refuse(ident_g, bid_g, bdir_g, "X8b-corrupted-git-head", "corrupted or unavailable")
        finally:
            head_file.write_bytes(saved_head)

        # X8 pure: intact backup dir, git binary unavailable (`tree_git._GIT_BIN = None`)
        orig_git_bin = tree_git._GIT_BIN
        try:
            tree_git._GIT_BIN = None
            _assert_all_three_refuse(ident_g, bid_g, bdir_g, "X8-git-unavailable", "unavailable")
        finally:
            tree_git._GIT_BIN = orig_git_bin

    def test_29_x5_never_existed_sidecar_control_and_remediation_details(self):
        """X5 control + remediation UX: an identity that never had `maintenance-state.json`
        records it in `absent_files`, stays listed in `doctor()["verified_backups"]`, shows the
        backup's UTC timestamp and `pre-rollback` safety-snapshot notice in `remediation`, and
        restores cleanly via `rollback(..., force=True)`."""
        ident = self._make_legacy_identity("mig-bc-x5-control")
        ms = ident.directory / "maintenance-state.json"
        if ms.exists():
            ms.unlink()

        up = migration.upgrade(ident, dry_run=False)
        self.assertTrue(up["ok"] and up["changed"])
        bid = up["backup_id"]
        bdir = ident.directory / "backups" / f"upgrade-{bid}"
        meta = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("maintenance-state.json", meta["files"])
        self.assertIn("maintenance-state.json", meta["absent_files"])

        pending = ident.directory / ".upgrade-pending.json"
        pending.write_text('{"backup_id": "x", trunc', encoding="utf-8")

        doc = migration.doctor(ident)
        self.assertFalse(doc["ok"])
        self.assertEqual(doc["status"], "upgrade_interrupted")
        self.assertIn(bid, doc.get("verified_backups") or [])
        rem_joined = "\n".join(doc.get("remediation") or [])
        self.assertIn(bid, rem_joined)
        self.assertIn("pre-rollback", rem_joined)
        self.assertRegex(rem_joined, r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
        self.assertNotIn("delete", rem_joined.lower())

        rb = migration.rollback(ident, bid, force=True)
        self.assertTrue(rb["ok"])
        self.assertTrue(rb["verified_sha256"])
        self.assertFalse(pending.exists())
        self.assertFalse(ms.exists())
        self.assertEqual(Tree(Identity(ident.id)).node("wake_context")["parent"], "root")

    def test_30_write_once_immutable_backup_manifest_and_post_upgrade_crash_safety(self):
        """Astra seq 838 + Opus v6:
        1. `manifest.json` & `manifest.sha256` are strictly write-once immutable (never rewritten
           after backup creation); `post-upgrade.json` stores post-upgrade conflict metadata separately.
        2. Hard-killing `upgrade --apply` AFTER `post-upgrade.json` is written and BEFORE
           `.upgrade-pending.json` is unlinked (with only that single backup present) leaves
           `manifest.json` + `manifest.sha256` byte-identical and allows normal startup `Tree()`
           to recover the complete pre-upgrade state cleanly.
        3. Startup recovery never depends on `post-upgrade.json` (recovers cleanly even if
           `post-upgrade.json` is deleted or corrupt while `.upgrade-pending.json` is present).
        4. Without `--force`, `rollback()` refuses fail-closed when `post-upgrade.json` is missing
           or corrupt (never silently assuming zero edits and overwriting live changes); with
           `--force`, it saves a `pre-rollback` safety snapshot first and restores cleanly."""
        import subprocess
        import textwrap

        # --- Part 1: Real subprocess hard-kill AFTER post-upgrade.json written, BEFORE marker unlinked ---
        ident = self._make_legacy_identity("mig-post-kill")
        ms = ident.directory / "maintenance-state.json"
        ms.write_text(json.dumps({"probe": "PRE-KILL"}), encoding="utf-8")
        pre_hashes = migration._snapshot_rollback_target_hashes(ident.directory)

        ready_flag = ident.directory.parent / "post-kill-ready.flag"
        snap_file = ident.directory.parent / "pre-swap-manifest-bytes.json"
        repo_paths = [str(_ROOT / p) for p in ("tests", "src", "packages/agent", "packages/external-agents")]
        killer_code = textwrap.dedent(
            f"""
            import base64, json, os, sys, time
            from pathlib import Path
            sys.path[:0] = {repo_paths!r}
            from harness_agent.tree import migration
            from harness_agent.memory.state import Identity

            orig_atomic = migration.atomic_write
            def hooked_atomic(path, content, *a, **k):
                res = orig_atomic(path, content, *a, **k)
                p = Path(path)
                if p.name == ".upgrade-pending.json":
                    bdir = Path(json.loads(p.read_text(encoding="utf-8"))["backup_dir"])
                    Path({str(snap_file)!r}).write_text(json.dumps({{
                        "backup_dir": str(bdir),
                        "manifest": base64.b64encode((bdir / "manifest.json").read_bytes()).decode("ascii"),
                        "digest": base64.b64encode((bdir / "manifest.sha256").read_bytes()).decode("ascii"),
                    }}), encoding="utf-8")
                elif p.name == "post-upgrade.json":
                    Path({str(ready_flag)!r}).write_text("paused_after_post_upgrade", encoding="utf-8")
                    time.sleep(60)
                return res

            migration.atomic_write = hooked_atomic
            migration.upgrade(Identity("mig-post-kill"), dry_run=False)
            """
        )
        child_env = {
            **os.environ,
            "HARNESS_DATA": str(self.root / "data"),
            "HARNESS_HOME": str(self.root / "home"),
        }
        proc = subprocess.Popen(
            [sys.executable, "-c", killer_code],
            env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 20.0
            while not ready_flag.is_file():
                if proc.poll() is not None:
                    out_p, err_p = proc.communicate(timeout=5)
                    self.fail(f"upgrade child exited early rc={proc.returncode}: {out_p}\n{err_p}")
                if time.monotonic() > deadline:
                    self.fail("upgrade child never reached post-upgrade pause")
                time.sleep(0.05)
            proc.kill()
            proc.wait(timeout=10)
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

        # Preconditions: live tree changed, marker still exists, single backup only, manifest+digest byte-identical!
        import base64
        snap = json.loads(snap_file.read_text(encoding="utf-8"))
        bdir = Path(snap["backup_dir"])
        self.assertTrue((ident.directory / ".upgrade-pending.json").is_file())
        self.assertTrue((bdir / "post-upgrade.json").is_file())
        self.assertEqual(len(list((ident.directory / "backups").iterdir())), 1)
        self.assertNotEqual(migration._snapshot_rollback_target_hashes(ident.directory), pre_hashes)
        self.assertEqual((bdir / "manifest.json").read_bytes(), base64.b64decode(snap["manifest"]))
        self.assertEqual((bdir / "manifest.sha256").read_bytes(), base64.b64decode(snap["digest"]))
        # Manifest itself MUST NOT contain mutable post-upgrade keys
        m_obj = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("post_upgrade_file_hashes", m_obj)
        self.assertNotIn("post_upgrade_head", m_obj)

        # Normal startup recovers the complete pre-upgrade state cleanly and clears the marker
        recovered_tree = Tree(Identity(ident.id))
        self.assertEqual(recovered_tree.node("wake_context")["parent"], "root")
        self.assertFalse((ident.directory / ".upgrade-pending.json").exists())
        self.assertEqual(migration._snapshot_rollback_target_hashes(ident.directory), pre_hashes)
        self.assertEqual(migration.doctor(Identity(ident.id))["status"], "upgrade_available")

        # --- Part 2: Startup recovery never depends on post-upgrade.json (missing or corrupt) ---
        for label, corrupt_body in (("missing", None), ("corrupt", "{bad json")):
            ident_s = self._make_legacy_identity(f"mig-startup-post-{label}")
            (ident_s.directory / "maintenance-state.json").write_text(json.dumps({"probe": 1}), encoding="utf-8")
            pre_s = migration._snapshot_rollback_target_hashes(ident_s.directory)
            up_s = migration.upgrade(ident_s, dry_run=False)
            bdir_s = ident_s.directory / "backups" / f"upgrade-{up_s['backup_id']}"
            post_p = bdir_s / "post-upgrade.json"
            self.assertTrue(post_p.is_file())
            if corrupt_body is None:
                post_p.unlink()
            else:
                post_p.write_text(corrupt_body, encoding="utf-8")
            (ident_s.directory / "maintenance-state.json").write_text(json.dumps({"probe": "POST"}), encoding="utf-8")
            (ident_s.directory / ".upgrade-pending.json").write_text(
                json.dumps({"backup_id": up_s["backup_id"], "backup_dir": str(bdir_s), "git_tag": None, "pid": 0}),
                encoding="utf-8",
            )
            t_s = Tree(Identity(ident_s.id))
            self.assertEqual(t_s.node("wake_context")["parent"], "root")
            self.assertFalse((ident_s.directory / ".upgrade-pending.json").exists())
            self.assertEqual(migration._snapshot_rollback_target_hashes(ident_s.directory), pre_s)

        # --- Part 3: rollback(force=False) refuses fail-closed when post-upgrade.json is missing/corrupt;
        #             rollback(force=True) saves pre-rollback safety snapshot first and restores cleanly ---
        for label, corrupt_body in (("missing", None), ("corrupt", "{bad json")):
            ident_r = self._make_legacy_identity(f"mig-rb-post-{label}")
            (ident_r.directory / "maintenance-state.json").write_text(json.dumps({"probe": "ORIG"}), encoding="utf-8")
            up_r = migration.upgrade(ident_r, dry_run=False)
            bid_r = up_r["backup_id"]
            bdir_r = ident_r.directory / "backups" / f"upgrade-{bid_r}"
            post_p = bdir_r / "post-upgrade.json"
            if corrupt_body is None:
                post_p.unlink()
            else:
                post_p.write_text(corrupt_body, encoding="utf-8")
            # User edits a live file after upgrade
            (ident_r.directory / "maintenance-state.json").write_text(
                json.dumps({"probe": "USER-EDIT-AFTER-UPGRADE"}), encoding="utf-8"
            )
            live_before = migration._snapshot_rollback_target_hashes(ident_r.directory)
            # Without --force: MUST refuse fail-closed with zero writes
            with self.assertRaises(ValueError) as ctx:
                migration.rollback(Identity(ident_r.id), bid_r, force=False)
            self.assertIn("cannot verify post-upgrade edits", str(ctx.exception).lower())
            self.assertEqual(migration._snapshot_rollback_target_hashes(ident_r.directory), live_before)

            # With --force: saves pre-rollback safety snapshot containing USER-EDIT-AFTER-UPGRADE, then restores ORIG
            rb_r = migration.rollback(Identity(ident_r.id), bid_r, force=True)
            self.assertTrue(rb_r["ok"])
            self.assertTrue(rb_r.get("pre_rollback_snapshot"))
            self.assertTrue(rb_r.get("pre_rollback_tag"))
            snap_ms = ident_r.directory / "backups" / rb_r["pre_rollback_snapshot"] / "files" / "maintenance-state.json"
            self.assertTrue(snap_ms.is_file())
            self.assertEqual(json.loads(snap_ms.read_text(encoding="utf-8")), {"probe": "USER-EDIT-AFTER-UPGRADE"})
            self.assertEqual(
                json.loads((ident_r.directory / "maintenance-state.json").read_text(encoding="utf-8")),
                {"probe": "ORIG"},
            )

    def test_31_backup_verify_git_timeout_fail_closed_and_non_verify_git_unaffected(self):
        """Astra seq 851/853 + Opus v7 (G1a/b/c, G2):
        1. `_run_git` defaults to `timeout=None` so non-verification git operations are never cut off
           by the verification timeout.
        2. Backup verification passes explicit bounded `timeout=_BACKUP_VERIFY_GIT_TIMEOUT` to
           `_run_git`; when `git` hangs, `doctor()` and startup `Tree()` fail closed cleanly
           within the timeout, kill & reap the hanging subprocess tree (zero orphan grandchildren),
           release `tree_migration_lock`, and leave `.upgrade-pending.json` and all live files untouched."""
        import inspect
        from harness_agent.tree import tree_git

        self.assertIsNone(
            inspect.signature(tree_git._run_git).parameters["timeout"].default,
            "_run_git default timeout must be None so non-verification git calls are not truncated",
        )

        ident = self._make_legacy_identity("mig-git-timeout")
        (ident.directory / "maintenance-state.json").write_text(json.dumps({"probe": 1}), encoding="utf-8")
        up = migration.upgrade(ident, dry_run=False)
        bid = up["backup_id"]
        bdir = ident.directory / "backups" / f"upgrade-{bid}"
        marker = ident.directory / ".upgrade-pending.json"
        marker_body = json.dumps({"backup_id": bid, "backup_dir": str(bdir), "git_tag": None, "pid": 0})
        marker.write_text(marker_body, encoding="utf-8")
        live_before = migration._snapshot_rollback_target_hashes(ident.directory)

        # Build a real stub executable that records grandchild PID & sleeps 30s (hang test) or 0.8s (control).
        stub_dir = self.root / "fake_git_bin"
        stub_dir.mkdir(parents=True, exist_ok=True)
        pid_log = stub_dir / "child_pids.txt"
        hang_py = (
            f"import os, pathlib, time; "
            f"p = pathlib.Path({str(pid_log)!r}); "
            f"p.open('a', encoding='utf-8').write(str(os.getpid()) + '\\n'); "
            f"time.sleep(30)"
        )
        if os.name == "nt":
            hang_stub = stub_dir / "git_hang.cmd"
            hang_stub.write_text(
                f'@echo off\r\n"{sys.executable}" -c "{hang_py}"\r\n',
                encoding="utf-8",
            )
            slow_stub = stub_dir / "git_slow.cmd"
            slow_stub.write_text(
                f'@echo off\r\n"{sys.executable}" -c "import time; time.sleep(0.8); print(\'SLOW_OK\')"\r\n',
                encoding="utf-8",
            )
        else:
            hang_stub = stub_dir / "git_hang"
            hang_stub.write_text(
                f'#!/bin/sh\n"{sys.executable}" -c "{hang_py}"\n',
                encoding="utf-8",
            )
            hang_stub.chmod(0o755)
            slow_stub = stub_dir / "git_slow"
            slow_stub.write_text(
                f'#!/bin/sh\n"{sys.executable}" -c "import time; time.sleep(0.8); print(\'SLOW_OK\')"\n',
                encoding="utf-8",
            )
            slow_stub.chmod(0o755)

        def _pid_alive(pid: int) -> bool:
            if os.name == "nt":
                import ctypes
                handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
                if not handle:
                    return False
                try:
                    code = ctypes.c_ulong(0)
                    ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                    return code.value == 259  # STILL_ACTIVE
                finally:
                    ctypes.windll.kernel32.CloseHandle(handle)
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                return False

        orig_git_bin = tree_git._GIT_BIN
        orig_timeout = migration._BACKUP_VERIFY_GIT_TIMEOUT
        try:
            migration._BACKUP_VERIFY_GIT_TIMEOUT = 0.35
            tree_git._GIT_BIN = str(hang_stub)

            # 1. doctor() times out fail-closed quickly, returns ok=False, leaves files untouched, kills child tree
            t0 = time.monotonic()
            doc = migration.doctor(ident)
            dt_doc = time.monotonic() - t0
            self.assertLess(dt_doc, 10.0, f"doctor took too long under hanging git: {dt_doc:.2f}s")
            self.assertFalse(doc["ok"])
            self.assertEqual(doc["status"], "upgrade_interrupted")
            self.assertNotIn(bid, doc.get("verified_backups") or [])
            self.assertIn("timed out", (doc.get("pending_upgrade_error") or "").lower())
            self.assertEqual(marker.read_text(encoding="utf-8"), marker_body)
            self.assertEqual(migration._snapshot_rollback_target_hashes(ident.directory), live_before)

            # 2. startup Tree() fails closed quickly, preserves marker & live files, kills child tree
            t1 = time.monotonic()
            with self.assertRaises(RuntimeError) as ctx:
                Tree(Identity(ident.id))
            dt_start = time.monotonic() - t1
            self.assertLess(dt_start, 10.0, f"startup took too long under hanging git: {dt_start:.2f}s")
            self.assertIn("timed out", str(ctx.exception).lower())
            self.assertEqual(marker.read_text(encoding="utf-8"), marker_body)
            self.assertEqual(migration._snapshot_rollback_target_hashes(ident.directory), live_before)

            # 2b. Zero orphan grandchild processes left alive (G1c)
            recorded_pids = [int(ln.strip()) for ln in pid_log.read_text(encoding="utf-8").splitlines() if ln.strip().isdigit()]
            self.assertGreaterEqual(len(recorded_pids), 2)
            for cpid in recorded_pids:
                self.assertFalse(_pid_alive(cpid), f"hanging git grandchild pid {cpid} still alive after timeout")

            # 3. Migration lock MUST be released immediately
            with tree_git.tree_migration_lock(ident.directory):
                pass

            # 4. Control: non-verification `_run_git` call (> _BACKUP_VERIFY_GIT_TIMEOUT) is NOT cut off!
            tree_git._GIT_BIN = str(slow_stub)
            res = tree_git._run_git(ident.directory / "tree", "status", check=False)
            self.assertEqual(res.returncode, 0)
            self.assertIn("SLOW_OK", res.stdout)
        finally:
            tree_git._GIT_BIN = orig_git_bin
            migration._BACKUP_VERIFY_GIT_TIMEOUT = orig_timeout

    def test_32_legacy_unverified_backup_doctor_reason_and_safe_copy_guidance(self):
        """Astra seq 849 + Opus v7: A legacy backup lacking `manifest.sha256` / `absent_files` /
        `pre_upgrade_head` stays strictly `verified=False` (fail-closed across doctor, startup,
        and `rollback --force`), reports exact missing verification material in `verification_error`,
        and when stuck guides copying the identity directory first WITHOUT recommending `--force`."""
        ident = self._make_legacy_identity("mig-legacy-backup-msg")
        (ident.directory / "maintenance-state.json").write_text(json.dumps({"probe": 1}), encoding="utf-8")
        up = migration.upgrade(ident, dry_run=False)
        bid = up["backup_id"]
        bdir = ident.directory / "backups" / f"upgrade-{bid}"

        # Convert backup into a pre-anchor legacy backup (no manifest.sha256, no absent_files/pre_upgrade_head)
        (bdir / "manifest.sha256").unlink()
        mp = bdir / "manifest.json"
        m = json.loads(mp.read_text(encoding="utf-8"))
        m.pop("absent_files", None)
        m.pop("pre_upgrade_head", None)
        mp.write_text(json.dumps(m, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        # Case A: no pending marker (`status="current"`) -> doctor still explains why backup is unverified
        doc_cur = migration.doctor(ident)
        self.assertTrue(doc_cur["ok"])
        self.assertEqual(doc_cur["status"], "current")
        self.assertEqual(doc_cur["verified_backups"], [])
        self.assertEqual(len(doc_cur["backups"]), 1)
        b_row = doc_cur["backups"][0]
        self.assertFalse(b_row["verified"])
        verr = (b_row.get("verification_error") or "").lower()
        self.assertIn("manifest.sha256", verr)
        self.assertIn("absent_files", verr)

        # Case B: stuck upgrade with only this legacy backup -> doctor explains missing material,
        # advises copying the identity directory first, does NOT recommend --force, and keeps files untouched
        marker = ident.directory / ".upgrade-pending.json"
        marker_body = json.dumps({"backup_id": bid, "backup_dir": str(bdir), "git_tag": None, "pid": 0})
        marker.write_text(marker_body, encoding="utf-8")
        live_before = migration._snapshot_rollback_target_hashes(ident.directory)

        doc_stuck = migration.doctor(ident)
        self.assertFalse(doc_stuck["ok"])
        self.assertEqual(doc_stuck["status"], "upgrade_interrupted")
        self.assertEqual(doc_stuck["verified_backups"], [])
        rem_text = "\n".join(doc_stuck.get("remediation") or [])
        rem_low = rem_text.lower()
        self.assertIn("manifest.sha256", rem_low)
        self.assertIn("annotated", rem_low)
        self.assertIn("anchor", rem_low)
        self.assertIn("absent_files", rem_low)
        self.assertIn("copy", rem_low)
        self.assertIn("backup", rem_low)
        self.assertIn("restore", rem_low)
        self.assertNotIn("--rollback", rem_low)
        self.assertNotIn("--force", rem_low)
        self.assertNotIn("delete", rem_low)
        self.assertEqual(marker.read_text(encoding="utf-8"), marker_body)
        self.assertEqual(migration._snapshot_rollback_target_hashes(ident.directory), live_before)

        # Startup and rollback --force still strictly fail closed
        with self.assertRaises(RuntimeError):
            Tree(Identity(ident.id))
        with self.assertRaises((ValueError, RuntimeError)):
            migration.rollback(Identity(ident.id), bid, force=True)
        self.assertEqual(marker.read_text(encoding="utf-8"), marker_body)
        self.assertEqual(migration._snapshot_rollback_target_hashes(ident.directory), live_before)

    def test_33_rollback_sidecar_cleanup_allowlist_and_path_confinement_z1_z2_z3(self):
        """Astra + Opus v8/v9 (Z1, Z1b, Z2, Z3):
        1. `rollback()` never trusts unanchored `post-upgrade.json["created_sidecars"]` for deletion.
        2. Tampered `created_sidecars` naming `maintenance-state.json` (Z1), `experience.jsonl` (Z1b),
           `../../sentinel` or an external absolute path (Z2) leaves every watched file byte-for-byte
           intact on both `force=False` and `force=True` rollback, AND direct calls to
           `_restore_files_from_backup(..., created_sidecars=...)` enforce the same allowlist &
           identity-dir confinement.
        3. Z3: If a whitelisted sidecar filename (`maintenance-state.json`) is replaced by a symlink
           or Windows directory junction pointing outside `identity_dir`, rollback removes ONLY the
           link/junction itself and leaves the external target file/directory untouched."""
        import subprocess

        for force_mode in (False, True):
            tag = "force" if force_mode else "plain"
            ident = self._make_legacy_identity(f"mig-z12-{tag}")
            ms = ident.directory / "maintenance-state.json"
            ms.write_text(json.dumps({"probe": 1}), encoding="utf-8")
            exp = ident.directory / "experience.jsonl"
            exp_body = '{"keep": "pre-existing experience"}\n'
            exp.write_text(exp_body, encoding="utf-8")

            up = migration.upgrade(ident, dry_run=False)
            bid = up["backup_id"]
            bdir = ident.directory / "backups" / f"upgrade-{bid}"
            pu = bdir / "post-upgrade.json"
            meta = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))

            rel_sentinel = ident.directory.parent.parent / f"z2_rel_{tag}.txt"
            rel_sentinel.write_text("outside-rel", encoding="utf-8")
            abs_sentinel = self.root / f"z2_abs_{tag}.txt"
            abs_sentinel.write_text("outside-abs", encoding="utf-8")

            d = json.loads(pu.read_text(encoding="utf-8"))
            d["created_sidecars"] = [
                "maintenance-state.json",
                "experience.jsonl",
                f"../../z2_rel_{tag}.txt",
                str(abs_sentinel),
            ]
            pu.write_text(json.dumps(d, indent=2, sort_keys=True), encoding="utf-8")
            # Precondition: loader still loads post-upgrade.json for edit-conflict tracking
            loaded, err = migration._load_post_upgrade_meta(bdir, meta, bid)
            self.assertIsNone(err)
            self.assertEqual(loaded["created_sidecars"], d["created_sidecars"])

            rb = migration.rollback(Identity(ident.id), bid, force=force_mode)
            self.assertTrue(rb["ok"])
            self.assertEqual(json.loads(ms.read_text(encoding="utf-8")), {"probe": 1})
            self.assertEqual(exp.read_text(encoding="utf-8"), exp_body)
            self.assertEqual(rel_sentinel.read_text(encoding="utf-8"), "outside-rel")
            self.assertEqual(abs_sentinel.read_text(encoding="utf-8"), "outside-abs")

            # Direct defense-in-depth check on `_restore_files_from_backup`
            migration._restore_files_from_backup(
                ident.directory,
                bdir,
                meta["files"],
                created_sidecars=d["created_sidecars"],
                remove_pending=False,
            )
            self.assertEqual(json.loads(ms.read_text(encoding="utf-8")), {"probe": 1})
            self.assertEqual(exp.read_text(encoding="utf-8"), exp_body)
            self.assertEqual(rel_sentinel.read_text(encoding="utf-8"), "outside-rel")
            self.assertEqual(abs_sentinel.read_text(encoding="utf-8"), "outside-abs")

        # Z3: Windows directory junction (or POSIX symlink) at whitelisted sidecar pointing outside identity_dir
        for absent_case in (True, False):
            ident_z3 = self._make_legacy_identity(f"mig-z3-{'absent' if absent_case else 'backed'}")
            ms_z3 = ident_z3.directory / "maintenance-state.json"
            if absent_case:
                if ms_z3.exists():
                    ms_z3.unlink()
            else:
                ms_z3.write_text(json.dumps({"probe": "BACKED"}), encoding="utf-8")
            up_z3 = migration.upgrade(ident_z3, dry_run=False)
            bid_z3 = up_z3["backup_id"]
            if ms_z3.exists():
                ms_z3.unlink()

            ext_dir = self.root / f"z3_ext_dir_{'absent' if absent_case else 'backed'}"
            ext_dir.mkdir(parents=True, exist_ok=True)
            ext_secret = ext_dir / "keep_me.txt"
            ext_secret.write_text("DO-NOT-DELETE", encoding="utf-8")

            link_created = False
            if os.name == "nt":
                res = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(ms_z3), str(ext_dir)],
                    capture_output=True,
                    text=True,
                )
                link_created = res.returncode == 0 and migration._is_windows_junction(ms_z3)
            else:
                os.symlink(ext_secret, ms_z3)
                link_created = os.path.islink(ms_z3)
            self.assertTrue(link_created, "Z3 precondition: failed to create junction/symlink")

            rb_z3 = migration.rollback(Identity(ident_z3.id), bid_z3, force=True)
            self.assertTrue(rb_z3["ok"])
            # External target directory and file MUST survive untouched!
            self.assertTrue(ext_dir.is_dir())
            self.assertTrue(ext_secret.is_file())
            self.assertEqual(ext_secret.read_text(encoding="utf-8"), "DO-NOT-DELETE")
            if absent_case:
                self.assertFalse(ms_z3.exists() or os.path.islink(ms_z3))
            else:
                self.assertFalse(os.path.islink(ms_z3) or migration._is_windows_junction(ms_z3))
                self.assertEqual(json.loads(ms_z3.read_text(encoding="utf-8")), {"probe": "BACKED"})

    def test_34_rollback_restore_hardlink_and_junction_worktree_confinement_z4(self):
        """Opus + Astra v10/v11 (Z4a, Z4a2, Z4j, Z4b + mkdir order):
        1. Z4a + Z4a2: Hard-linking backed-up `maintenance-state.json` or a `tree/nodes/*.json` to an
           external file NEVER overwrites the external file on `force=False` or `force=True` rollback;
           on `force=True`, `os.replace` swaps the directory entry to a new independent inode holding
           the backed-up bytes.
        2. Z4j: Replacing `tree/nodes` with a Windows junction (or POSIX symlink) to an external empty
           directory causes rollback to fail closed with zero files/dirs created outside `identity_dir`.
        3. Z4b: Replacing `tree/` with a Windows junction (or POSIX symlink) to an external copy whose
           `nodes/` is missing causes `rollback(force=False)`, `rollback(force=True)`, startup recovery,
           and direct `_restore_files_from_backup()` to fail closed with zero external files or empty
           directories created, modified, or deleted."""
        import hashlib
        import shutil
        import subprocess

        def _outside_state(d: Path) -> dict[str, str]:
            out: dict[str, str] = {}
            for p in sorted(d.rglob("*")):
                rel = p.relative_to(d).as_posix()
                if rel == ".git" or rel.startswith(".git/"):
                    continue
                out[rel] = "dir" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
            return out

        def _mk_dir_link(link: Path, target: Path) -> bool:
            if os.name == "nt":
                r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
                return r.returncode == 0 and migration._is_windows_junction(link)
            os.symlink(target, link, target_is_directory=True)
            return os.path.islink(link)

        # 1. Z4a (maintenance-state.json) + Z4a2 (tree/nodes/*.json) hard links
        for target_kind in ("maint", "node"):
            for force_mode in (False, True):
                tag = f"{target_kind}-{'force' if force_mode else 'plain'}"
                ident = self._make_legacy_identity(f"mig-z4a-{tag}")
                (ident.directory / "maintenance-state.json").write_text(
                    json.dumps({"probe": "ORIG-MAINT"}), encoding="utf-8"
                )
                up = migration.upgrade(ident, dry_run=False)
                bid = up["backup_id"]
                bdir = ident.directory / "backups" / f"upgrade-{bid}"
                files_map = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))["files"]
                if target_kind == "maint":
                    rel = "maintenance-state.json"
                else:
                    rel = sorted(k for k in files_map if k.startswith("tree/nodes/"))[0]
                expected_backed = (bdir / "files" / rel).read_bytes()

                live = ident.directory / rel
                ext_file = self.root / f"z4a_ext_{tag}.bin"
                ext_body = f"OUTSIDE-{tag}-MUST-NOT-CHANGE".encode("utf-8")
                ext_file.write_bytes(ext_body)
                if live.exists() or os.path.islink(live):
                    live.unlink()
                os.link(str(ext_file), str(live))
                self.assertEqual(os.stat(live).st_ino, os.stat(ext_file).st_ino)

                if not force_mode:
                    with self.assertRaises(ValueError):
                        migration.rollback(Identity(ident.id), bid, force=False)
                    self.assertEqual(ext_file.read_bytes(), ext_body)
                else:
                    rb = migration.rollback(Identity(ident.id), bid, force=True)
                    self.assertTrue(rb["ok"])
                    self.assertEqual(ext_file.read_bytes(), ext_body)
                    self.assertNotEqual(os.stat(live).st_ino, os.stat(ext_file).st_ino)
                    self.assertEqual(live.read_bytes(), expected_backed)

        # 2. Z4j: tree/nodes is a junction/symlink to an empty external directory
        for force_mode in (False, True):
            tag = "force" if force_mode else "plain"
            ident = self._make_legacy_identity(f"mig-z4j-{tag}")
            (ident.directory / "maintenance-state.json").write_text(json.dumps({"probe": 1}), encoding="utf-8")
            up = migration.upgrade(ident, dry_run=False)
            bid = up["backup_id"]
            od = self.root / f"z4j_ext_{tag}"
            od.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(ident.directory / "tree" / "nodes")
            self.assertTrue(_mk_dir_link(ident.directory / "tree" / "nodes", od))
            before = _outside_state(od)
            with self.assertRaises(RuntimeError):
                migration.rollback(Identity(ident.id), bid, force=force_mode)
            self.assertEqual(_outside_state(od), before)

        # 3. Z4b: tree/ is a junction/symlink to an external copy whose nodes/ is missing
        for mode in ("plain", "force", "startup", "direct"):
            ident = self._make_legacy_identity(f"mig-z4b-{mode}")
            (ident.directory / "maintenance-state.json").write_text(json.dumps({"probe": 1}), encoding="utf-8")
            up = migration.upgrade(ident, dry_run=False)
            bid = up["backup_id"]
            bdir = ident.directory / "backups" / f"upgrade-{bid}"
            files_map = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))["files"]
            od = self.root / f"z4b_ext_{mode}"
            shutil.move(str(ident.directory / "tree"), str(od))
            shutil.rmtree(od / "nodes")
            self.assertTrue(_mk_dir_link(ident.directory / "tree", od))
            before = _outside_state(od)

            if mode in ("plain", "force"):
                with self.assertRaises(RuntimeError):
                    migration.rollback(Identity(ident.id), bid, force=(mode == "force"))
            elif mode == "startup":
                (ident.directory / ".upgrade-pending.json").write_text(
                    json.dumps({"backup_id": bid, "backup_dir": str(bdir), "git_tag": f"backup/pre-upgrade-{bid}", "pid": 0}),
                    encoding="utf-8",
                )
                with self.assertRaises(RuntimeError):
                    Tree(Identity(ident.id))
            else:
                with self.assertRaises(RuntimeError):
                    migration._restore_files_from_backup(
                        ident.directory,
                        bdir,
                        files_map,
                        remove_pending=False,
                    )
            self.assertEqual(_outside_state(od), before)

    def test_35_upgrade_exception_confinement_z5_and_preserve_local_autocrlf_z6(self):
        """Astra seq 904 + Opus v12 (Z5, Z6):
        1. Z5: If `tree/` is replaced with a Windows directory junction (or POSIX symlink) pointing
           to an external directory `od` (with `nodes/` deleted) before `upgrade()`'s exception
           recovery runs, recovery fails closed BEFORE `git reset` and leaves `od` (including `.git`
           and directory paths) byte-for-byte unchanged with `.upgrade-pending.json` preserved.
        2. Z6: Neither `upgrade()`, `rollback(force=False/True)`, startup crash recovery, nor
           `upgrade()` exception recovery ever modifies local `core.autocrlf` (`input`, `false`, or
           unset in `.git/config`), and the restored worktree stays clean."""
        import hashlib
        import shutil
        import subprocess
        from unittest import mock

        def _whole_snapshot(d: Path) -> dict[str, str]:
            out: dict[str, str] = {}
            for p in sorted(d.rglob("*")):
                rel = p.relative_to(d).as_posix()
                out[rel] = "dir" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
            return out

        def _mk_dir_link(link: Path, target: Path) -> bool:
            if os.name == "nt":
                r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
                return r.returncode == 0 and migration._is_windows_junction(link)
            os.symlink(target, link, target_is_directory=True)
            return os.path.islink(link)

        # --- Z5: upgrade() exception recovery fails closed before git reset when tree/ is a junction ---
        ident_z5 = self._make_legacy_identity("mig-z5-upgrade-exc")
        td_z5 = ident_z5.directory / "tree"
        od_z5 = self.root / "z5_outside_tree"
        outside_before: dict[str, str] = {}

        orig_copy2 = migration.shutil.copy2

        def _swap_to_junction_and_fail(src, dst, *a, **k):
            dst_p = Path(dst)
            if dst_p.parent == td_z5 / "nodes":
                shutil.move(str(td_z5), str(od_z5))
                shutil.rmtree(od_z5 / "nodes")
                self.assertTrue(_mk_dir_link(td_z5, od_z5))
                outside_before.update(_whole_snapshot(od_z5))
                raise OSError("simulated mid-upgrade swap failure")
            return orig_copy2(src, dst, *a, **k)

        with mock.patch.object(migration.shutil, "copy2", side_effect=_swap_to_junction_and_fail):
            with self.assertRaises(RuntimeError) as ctx:
                migration.upgrade(ident_z5, dry_run=False)
        self.assertIn("symlink/junction", str(ctx.exception).lower())
        self.assertTrue(outside_before)
        self.assertEqual(_whole_snapshot(od_z5), outside_before)
        self.assertTrue((ident_z5.directory / ".upgrade-pending.json").is_file())

        # --- Z6: local core.autocrlf preserved verbatim (input, false, unset) across all paths ---
        def _local_autocrlf(td: Path) -> tuple[int, str, bool]:
            r = subprocess.run(
                ["git", "-C", str(td), "config", "--local", "--get", "core.autocrlf"],
                capture_output=True,
                text=True,
            )
            cfg = (td / ".git" / "config").read_text(encoding="utf-8", errors="replace").lower()
            return r.returncode, r.stdout.strip(), ("autocrlf" in cfg)

        for label, cfg_val in (("input", "input"), ("true", "true"), ("false", "false"), ("unset", None)):
            ident = self._make_legacy_identity(f"mig-z6-{label}")
            td = ident.directory / "tree"
            if cfg_val is None:
                subprocess.run(["git", "-C", str(td), "config", "--local", "--unset-all", "core.autocrlf"], capture_output=True)
            else:
                subprocess.run(["git", "-C", str(td), "config", "--local", "core.autocrlf", cfg_val], check=True)
                if cfg_val == "false":
                    # Re-checkout working tree cleanly under core.autocrlf=false (LF).
                    shutil.rmtree(td / "nodes")
                    (td / "manifest.json").unlink()
                    subprocess.run(["git", "-C", str(td), "checkout", "--", "."], check=True)
            before_cfg = _local_autocrlf(td)
            if cfg_val is None:
                self.assertNotEqual(before_cfg[0], 0)
                self.assertFalse(before_cfg[2])
            else:
                self.assertEqual((before_cfg[0], before_cfg[1]), (0, cfg_val))

            # 1. upgrade --apply
            up = migration.upgrade(ident, dry_run=False)
            self.assertTrue(up["ok"] and up["changed"])
            self.assertEqual(_local_autocrlf(td), before_cfg, f"{label}: upgrade altered core.autocrlf")

            # 2. rollback(force=False)
            bid = up["backup_id"]
            rb_plain = migration.rollback(Identity(ident.id), bid, force=False)
            self.assertTrue(rb_plain["ok"])
            self.assertEqual(_local_autocrlf(td), before_cfg, f"{label}: plain rollback altered core.autocrlf")
            self.assertEqual(migration.doctor(Identity(ident.id))["status"], "upgrade_available")

            # 3. re-upgrade + rollback(force=True)
            up2 = migration.upgrade(Identity(ident.id), dry_run=False)
            self.assertEqual(_local_autocrlf(td), before_cfg, f"{label}: second upgrade altered core.autocrlf")
            rb_force = migration.rollback(Identity(ident.id), up2["backup_id"], force=True)
            self.assertTrue(rb_force["ok"])
            self.assertEqual(_local_autocrlf(td), before_cfg, f"{label}: force rollback altered core.autocrlf")
            self.assertEqual(migration.doctor(Identity(ident.id))["status"], "upgrade_available")

            # 4. startup crash recovery via pending marker
            up3 = migration.upgrade(Identity(ident.id), dry_run=False)
            bdir3 = ident.directory / "backups" / f"upgrade-{up3['backup_id']}"
            (ident.directory / ".upgrade-pending.json").write_text(
                json.dumps({"backup_id": up3["backup_id"], "backup_dir": str(bdir3), "git_tag": f"backup/pre-upgrade-{up3['backup_id']}", "pid": 0}),
                encoding="utf-8",
            )
            Tree(Identity(ident.id))
            self.assertEqual(_local_autocrlf(td), before_cfg, f"{label}: startup recovery altered core.autocrlf")
            self.assertEqual(migration.doctor(Identity(ident.id))["status"], "upgrade_available")

    def test_36_git_internal_confinement_w1_w2_w3(self):
        """Opus v12 W1/W2/W3: git-internal escapes (`tree/.git` gitfile, `tree/.git/refs` junction,
        `tree/.git/objects` junction) must fail closed before any write outside `identity_dir`."""
        import hashlib
        import shutil
        import subprocess

        def _whole_snapshot(d: Path) -> dict[str, str]:
            out: dict[str, str] = {}
            for p in sorted(d.rglob("*")):
                rel = p.relative_to(d).as_posix()
                out[rel] = "dir" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
            return out

        def _mk_dir_link(link: Path, target: Path) -> bool:
            if os.name == "nt":
                r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
                return r.returncode == 0 and migration._is_windows_junction(link)
            os.symlink(target, link, target_is_directory=True)
            return os.path.islink(link)

        for what in ("gitfile", "refs", "objects", "objects_post_edit"):
            for force_flag in (False, True):
                tag = f"w-{what}-{'f' if force_flag else 'p'}"
                ident = self._make_legacy_identity(tag)
                up = migration.upgrade(ident, dry_run=False)
                bid = up["backup_id"]
                if what == "objects_post_edit":
                    node_p = ident.directory / "tree" / "nodes" / "action_before_reply.json"
                    node_p.write_text(node_p.read_text(encoding="utf-8") + "\n", encoding="utf-8")
                g = ident.directory / "tree" / ".git"
                od = self.root / f"outside_{tag}"
                if what == "gitfile":
                    shutil.move(str(g), str(od))
                    g.write_text(f"gitdir: {od.as_posix()}\n", encoding="utf-8")
                else:
                    sub = "objects" if what == "objects_post_edit" else what
                    src = g / sub
                    shutil.move(str(src), str(od))
                    self.assertTrue(_mk_dir_link(src, od))
                before = _whole_snapshot(od)
                with self.assertRaises((RuntimeError, ValueError)):
                    migration.rollback(Identity(ident.id), bid, force=force_flag)
                self.assertEqual(_whole_snapshot(od), before, f"{tag}: rollback wrote outside identity_dir")

        # Astra seq 930 / Opus probe: internal `tree/.git/commondir` pointing to a real shared
        # git common dir inside `identity_dir` whose `refs` or `objects` is a junction/symlink to
        # outside `od` must be rejected unconditionally across upgrade(), rollback(force=False),
        # and rollback(force=True), even while `git` itself sees the repo and backup tag as valid.
        def _wire_internal_commondir(g: Path, shared: Path, od: Path, sub: str) -> None:
            shutil.copytree(g, shared)
            shutil.move(str(shared / sub), str(od))
            self.assertTrue(_mk_dir_link(shared / sub, od))
            (g / "commondir").write_text("../../shared_git\n", encoding="utf-8")

        for sub in ("refs", "objects"):
            ident_u = self._make_legacy_identity(f"w-commondir-up-{sub}")
            g_u = ident_u.directory / "tree" / ".git"
            shared_u = ident_u.directory / "shared_git"
            od_u = self.root / f"outside_commondir_up_{sub}"
            _wire_internal_commondir(g_u, shared_u, od_u, sub)
            before_u = _whole_snapshot(od_u)
            with self.assertRaises(RuntimeError) as ctx_u:
                migration.upgrade(Identity(ident_u.id), dry_run=False)
            self.assertIn("commondir", str(ctx_u.exception).lower())
            self.assertEqual(_whole_snapshot(od_u), before_u, f"commondir upgrade/{sub} wrote outside")

            for force_flag in (False, True):
                ident_r = self._make_legacy_identity(f"w-commondir-rb-{sub}-{'f' if force_flag else 'p'}")
                up_r = migration.upgrade(ident_r, dry_run=False)
                bid_r = up_r["backup_id"]
                g_r = ident_r.directory / "tree" / ".git"
                shared_r = ident_r.directory / "shared_git"
                od_r = self.root / f"outside_commondir_rb_{sub}_{'f' if force_flag else 'p'}"
                _wire_internal_commondir(g_r, shared_r, od_r, sub)
                tags = subprocess.run(
                    ["git", "-C", str(ident_r.directory / "tree"), "tag", "-l"],
                    capture_output=True,
                    text=True,
                ).stdout.split()
                self.assertTrue(any(bid_r in t for t in tags), f"expected valid commondir layout to see tag {bid_r}")
                before_r = _whole_snapshot(od_r)
                with self.assertRaises(RuntimeError) as ctx_r:
                    migration.rollback(Identity(ident_r.id), bid_r, force=force_flag)
                self.assertIn("commondir", str(ctx_r.exception).lower())
                self.assertEqual(_whole_snapshot(od_r), before_r, f"commondir rollback/{sub}/force={force_flag} wrote outside")

        # Option A (Astra seq 945 / Opus seq 946 / DeepSeek seq 947 / Opus seq 948):
        # 1. Non-self-contained Git pointers (`objects/info/alternates` and `objects/info/http-alternates`)
        #    are unconditionally rejected even when `st_nlink == 1`.
        for alt_rel in ("objects/info/alternates", "objects/info/http-alternates"):
            ident_au = self._make_legacy_identity(f"w5-alt-up-{Path(alt_rel).name}")
            alt_p = ident_au.directory / "tree" / ".git" / alt_rel
            alt_p.parent.mkdir(parents=True, exist_ok=True)
            alt_p.write_text((self.root / "outside_alt_objects").as_posix() + "\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx_au:
                migration.upgrade(Identity(ident_au.id), dry_run=False)
            self.assertIn(alt_rel, str(ctx_au.exception))

            ident_ar = self._make_legacy_identity(f"w5-alt-rb-{Path(alt_rel).name}")
            up_ar = migration.upgrade(ident_ar, dry_run=False)
            alt_pr = ident_ar.directory / "tree" / ".git" / alt_rel
            alt_pr.parent.mkdir(parents=True, exist_ok=True)
            alt_pr.write_text((self.root / "outside_alt_objects").as_posix() + "\n", encoding="utf-8")
            for force_flag in (False, True):
                with self.assertRaises(RuntimeError) as ctx_ar:
                    migration.rollback(Identity(ident_ar.id), up_ar["backup_id"], force=force_flag)
                self.assertIn(alt_rel, str(ctx_ar.exception))

        # 2. Hardlinked mutable/non-whitelisted files inside `tree/.git` must fail closed across
        #    upgrade(), rollback(force=False), and rollback(force=True) with external target untouched:
        #    `logs/HEAD`, `objects/info/sentinel`, intermediate-length loose objects (39 & 63 hex),
        #    and intermediate-length pack files (41 & 65 hex).
        w4_hardlink_rels = (
            ("logs-head", "logs/HEAD"),
            ("info-sentinel", "objects/info/sentinel"),
            ("loose-39", "objects/aa/" + ("a" * 39)),
            ("loose-63", "objects/bb/" + ("b" * 63)),
            ("pack-41", "objects/pack/pack-" + ("c" * 41) + ".pack"),
            ("pack-65", "objects/pack/pack-" + ("d" * 65) + ".pack"),
        )
        for slug, rel_git in w4_hardlink_rels:
            ident_hu = self._make_legacy_identity(f"w4-up-{slug}")
            g_hu = ident_hu.directory / "tree" / ".git"
            target_hu = g_hu / rel_git
            target_hu.parent.mkdir(parents=True, exist_ok=True)
            ext_hu = self.root / f"ext_w4_up_{slug}.txt"
            if target_hu.exists():
                ext_hu.write_bytes(target_hu.read_bytes())
                target_hu.unlink()
            else:
                ext_hu.write_bytes(b"OUTSIDE-W4-MUST-NOT-CHANGE\n")
            os.link(ext_hu, target_hu)
            before_hu = ext_hu.read_bytes()
            with self.assertRaises(RuntimeError) as ctx_hu:
                migration.upgrade(Identity(ident_hu.id), dry_run=False)
            self.assertIn("hardlinked", str(ctx_hu.exception).lower())
            self.assertEqual(ext_hu.read_bytes(), before_hu)

            ident_hr = self._make_legacy_identity(f"w4-rb-{slug}")
            up_hr = migration.upgrade(ident_hr, dry_run=False)
            bid_hr = up_hr["backup_id"]
            g_hr = ident_hr.directory / "tree" / ".git"
            target_hr = g_hr / rel_git
            target_hr.parent.mkdir(parents=True, exist_ok=True)
            ext_hr = self.root / f"ext_w4_rb_{slug}.txt"
            if target_hr.exists():
                ext_hr.write_bytes(target_hr.read_bytes())
                target_hr.unlink()
            else:
                ext_hr.write_bytes(b"OUTSIDE-W4-MUST-NOT-CHANGE\n")
            os.link(ext_hr, target_hr)
            before_hr = ext_hr.read_bytes()
            for force_flag in (False, True):
                with self.assertRaises(RuntimeError) as ctx_hr:
                    migration.rollback(Identity(ident_hr.id), bid_hr, force=force_flag)
                self.assertIn("hardlinked", str(ctx_hr.exception).lower())
                self.assertEqual(ext_hr.read_bytes(), before_hr)

        # 3. Positive control: real `git clone --local` from a packed legacy repo with
        #    `objects/info/packs` and `objects/info/commit-graph`. Verify hardlinks are shared
        #    with source (samefile & st_nlink >= 2), upgrade + plain rollback + force rollback
        #    all succeed, and source repo's packs & commit-graph SHA-256 remain identical.
        src_ident = self._make_legacy_identity("w4-local-clone-src")
        src_tree = src_ident.directory / "tree"
        subprocess.run(["git", "-C", str(src_tree), "repack", "-ad"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(src_tree), "update-server-info"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(src_tree), "commit-graph", "write", "--reachable"], check=True, capture_output=True)
        clone_ident = Identity("w4-local-clone-dst")
        clone_ident.directory.mkdir(parents=True, exist_ok=True)
        clone_tree = clone_ident.directory / "tree"
        subprocess.run(["git", "clone", "--local", str(src_tree), str(clone_tree)], check=True, capture_output=True)
        src_info_before: dict[str, str] = {}
        for info_rel in ("objects/info/packs", "objects/info/commit-graph"):
            sp = src_tree / ".git" / info_rel
            cp = clone_tree / ".git" / info_rel
            self.assertTrue(sp.is_file() and cp.is_file(), f"missing {info_rel}")
            self.assertTrue(os.path.samefile(sp, cp), f"expected {info_rel} to share hardlink with source")
            self.assertGreaterEqual(os.lstat(cp).st_nlink, 2)
            src_info_before[info_rel] = hashlib.sha256(sp.read_bytes()).hexdigest()
        up_cl = migration.upgrade(clone_ident, dry_run=False)
        self.assertTrue(up_cl["ok"] and up_cl["changed"])
        rb_cl_plain = migration.rollback(Identity(clone_ident.id), up_cl["backup_id"], force=False)
        self.assertTrue(rb_cl_plain["ok"])
        up_cl2 = migration.upgrade(Identity(clone_ident.id), dry_run=False)
        rb_cl_force = migration.rollback(Identity(clone_ident.id), up_cl2["backup_id"], force=True)
        self.assertTrue(rb_cl_force["ok"])
        for info_rel, expected_sha in src_info_before.items():
            sp = src_tree / ".git" / info_rel
            self.assertEqual(hashlib.sha256(sp.read_bytes()).hexdigest(), expected_sha, f"source {info_rel} changed")


if __name__ == "__main__":
    import unittest
    unittest.main()
