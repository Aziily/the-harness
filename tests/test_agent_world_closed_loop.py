"""End-to-end contract tests for the coupled Agent x World closed loop:
  1. ACP `blank_complete` extension hook parity (zero-context, zero-tool, fail-closed permissions).
  2. Causal precursor credit propagation (`reinforce_chain`) + novelty/crowding net-value accounting.
  3. Analytic flip-clock (`next_flip_time`) and 0-LLM `body_idle_settle`
     and modulated `cognitive_world_probe` without polling loops.
  4. Multi-space `WorldEngine` local collisions (`shared_file_to_artifact`, `feed_to_topic`,
     `room_activity_to_presence`, `peer_co_observation`) preserving private-place L4 authority.
  5. Lossless boot auto-upgrade syncing `cognitive_branches`/`body_idle_settle`/`cognitive_world_probe`
     while preserving all custom nodes.
  6. Full multi-agent Agent x World closed loop with ACP blank-model solidification and 0-LLM takeover.
"""

from __future__ import annotations

from concurrent.futures import Future
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import helpers  # noqa: F401

from harness.runtime.decision.model import AgentChoice
from harness_agent.memory import state
from harness_agent.places.commons import CommonsSpace
from harness_agent.places.world_engine import WorldEngine
from harness_agent.runtime.life import Life, MAIN
from harness_agent.tree.migration import auto_upgrade_if_eligible
from harness_agent.tree.reactions import Tree
from harness_external_agents.conversation import blank_complete_acp


class _ManualClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self._now = float(start)

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        self._now += float(seconds)
        return self._now


class _StubModel:
    def __init__(self, replies: list[str] | None = None) -> None:
        self._replies = list(replies or [])
        self.calls: list[dict] = []

    def complete(self, system: str, prompt: str = "", **_kw):
        self.calls.append({"system": system, "prompt": prompt})
        text = self._replies.pop(0) if self._replies else '{"wake_verdict":"valuable","action":"none"}'
        return SimpleNamespace(text=text, tool_calls=[], usage=None)

    def close(self) -> None:
        pass


class _FakeAcpRpcPeer:
    """In-memory JSON-RPC peer for deterministic offline verification of `blank_complete_acp`."""

    def __init__(self, *, reply_text: str, send_permission: bool = True, send_elicitation: bool = True) -> None:
        self.reply_text = reply_text
        self.send_permission = send_permission
        self.send_elicitation = send_elicitation
        self.requests: list[tuple[str, dict]] = []
        self.notifications: list[tuple[str, dict]] = []
        self.permission_replies: list[tuple[str, dict]] = []
        self.elicitation_replies: list[tuple[str, dict]] = []
        self.unregistered: list[tuple[str, bool]] = []
        self._handlers: dict[str, object] = {}

    def ensure_peer(self):
        return self

    def register(self, sid: str, handler) -> None:
        self._handlers[sid] = handler

    def unregister(self, sid: str, *, close_remote: bool = False) -> None:
        self._handlers.pop(sid, None)
        self.unregistered.append((sid, close_remote))

    def reply(self, identifier, *, result=None, error=None) -> None:
        if str(identifier).startswith("perm-"):
            self.permission_replies.append((str(identifier), result or error))
        else:
            self.elicitation_replies.append((str(identifier), result or error))

    def notify(self, method: str, params: dict) -> None:
        self.notifications.append((method, dict(params)))

    def request(self, method: str, params: dict) -> Future:
        self.requests.append((method, dict(params)))
        fut: Future = Future()
        if method == "session/new":
            fut.set_result({"sessionId": "blank-sid-1", "configOptions": [], "modes": {}})
            return fut
        if method == "session/prompt":
            sid = str(params["sessionId"])
            handler = self._handlers.get(sid)
            if handler is not None:
                if self.send_permission:
                    handler.on_acp_permission("perm-1", {"toolCall": {"title": "shell"}})
                if self.send_elicitation:
                    handler.on_acp_elicitation("elic-1", {"mode": "form"})
                handler.on_acp_update(
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": self.reply_text},
                    }
                )
            fut.set_result({"stopReason": "end_turn"})
            return fut
        fut.set_result({})
        return fut


class _FakePeerPool:
    def __init__(self, shared_peer: _FakeAcpRpcPeer) -> None:
        self.shared_peer = shared_peer
        self.get_calls: list[dict] = []

    def get(self, agent, argv, environment=None, auth_method=None, *, scope_key=None):
        self.get_calls.append(
            {"agent": agent, "argv": list(argv), "scope_key": scope_key, "auth_method": auth_method}
        )
        return self.shared_peer


class TestAgentWorldClosedLoop(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._closables: list = []
        self._env_patch = mock.patch.dict(
            os.environ,
            {"HARNESS_HOME": self._tmp.name, "HARNESS_DATA": self._tmp.name},
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.addCleanup(self._close_all)

    def _close_all(self) -> None:
        for obj in reversed(self._closables):
            try:
                obj.close()
            except Exception:
                pass
        self._closables.clear()

    def test_01_acp_blank_complete_hook_parity_and_fail_closed_permissions(self) -> None:
        """ACP blank_complete opens a zero-tool ephemeral session in an empty temp cwd,
        auto-denies permissions/elicitations fail-closed, closes session, and drives 1-shot
        solidification identically to API models."""
        verdict_json = json.dumps(
            {
                "wake_verdict": "wasted",
                "target_branch": "unhandled_world",
                "action": "solidify_reflex",
                "node_name": "absorb_acp_routine_ping",
                "parent": "awake_own",
                "when": {"event": "world.ping", "match": {"severity": "info"}},
                "do": {"nothing": True},
                "about": "routine info ping -> absorb at zero LLM cost",
            }
        )
        fake_peer = _FakeAcpRpcPeer(reply_text=verdict_json)
        fake_pool = _FakePeerPool(fake_peer)

        reply = blank_complete_acp(
            "acp:antigravity",
            ["agy", "acp"],
            system_prompt="Return compact JSON only.",
            prompt="Inspect settled episodes.",
            model="gemini-3-pro",
            peer_pool=fake_pool,
            timeout=10.0,
        )
        self.assertEqual(reply, verdict_json)
        self.assertEqual(fake_pool.get_calls[0]["scope_key"], "blank_evolution")
        new_req = next(p for m, p in fake_peer.requests if m == "session/new")
        self.assertEqual(new_req["mcpServers"], [], "Blank ACP session must mount zero MCP tools")
        self.assertTrue(
            "harness-blank-" in Path(new_req["cwd"]).name,
            "Blank ACP session must run in an empty isolated temp cwd",
        )
        self.assertEqual(
            fake_peer.permission_replies,
            [("perm-1", {"outcome": {"outcome": "cancelled"}})],
            "Permission requests in blank mode must fail closed",
        )
        self.assertEqual(
            fake_peer.elicitation_replies,
            [("elic-1", {"action": "decline"})],
            "Elicitations in blank mode must decline fail closed",
        )
        self.assertEqual(fake_peer.unregistered, [("blank-sid-1", True)])

        # End-to-end through MaintenanceEngine with an ACP AgentChoice model!
        ident = state.create("acp-parity-bot")
        clock = _ManualClock()
        acp_choice = AgentChoice({"model": "gemini-3-pro", "agent": "acp:antigravity"})
        life = Life(ident, model=lambda *_a, **_k: acp_choice, clock=clock, orient_on_start=False)
        life.start()
        life.paused = False
        self._closables.append(life)

        life._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "unhandled_world"}),
            [{"kind": "world.ping", "place": "ops", "scope": "world", "own": False, "data": {"severity": "info"}}],
            [],
            has_substantive_work=False,
            ended_silently=True,
        )
        clock.advance(305.0)
        life.held.clear()

        def _fake_blank_hook(cfg, *, system_prompt="", prompt="", timeout=45.0):
            self.assertEqual(cfg["backend"], "acp")
            self.assertEqual(cfg["agent"], "acp:antigravity")
            return verdict_json

        with mock.patch("harness.sdk.first", return_value=_fake_blank_hook):
            life._tick()

        self.assertIsNotNone(
            life.tree.node("absorb_acp_routine_ping"),
            "ACP backend must 1-shot solidify via blank_complete hook with full API parity",
        )
        st = life.state_snapshot(MAIN)["maintenance"]
        self.assertEqual(st["wasted_wakes"], 1)
        self.assertEqual(st["oneshot_solidified"], 1)

    def test_02_causal_chain_credit_propagation_and_novelty_net_value(self) -> None:
        """Settlement is the only credit: r_k = y_k - c(lambda). A wake answered inside its window
        (y_k = 1) strengthens the wake branch, its acting precursor and their edge; a wake with no
        consequence (y_k = 0) costs exactly c(lambda) in (0, 1) and weakens both; a context_gap
        verdict is booked without touching weights; a posture precursor gets neither credit nor
        blame."""
        ident = state.create("causal-credit-bot")
        clock = _ManualClock()
        stub = _StubModel()
        life = Life(ident, model=lambda *_a, **_k: stub, clock=clock, orient_on_start=False)
        life.start()
        life.paused = False
        self._closables.append(life)
        world = life.world
        world.clock = clock
        maint = life.maintenance
        no_model = {"blank_runner": lambda _req: ""}

        dyn = life.tree.dynamics
        w_target_0 = dyn.ensure_node("cognitive_world_probe", now=clock()).slow_weight
        w_pre_0 = dyn.ensure_node("world_digest_skill", now=clock()).slow_weight
        self.assertEqual(dyn.get_edge("world_digest_skill", "cognitive_world_probe"), 0.0)
        trigger = {"kind": "world.rule.quality_stale", "place": "repo", "scope": "world", "data": {}}

        def wake(precursors: list[str]) -> None:
            maint.record_settled_episode(
                branch="cognitive_world_probe", trigger_event=trigger, verbs=["life__commons"],
                has_substantive_work=True, precursor_nodes=precursors,
                world_version=world.version, wake_ts=clock(), now=clock(),
            )

        # 1) Answered inside the window: y_k = 1, positive reward, credit flows to the precursor.
        wake(["world_digest_skill"])
        world.record_room_activity("lounge", seq=1, sender="peer", members=["peer", ident.id],
                                   message_id="m2", reply_to="m1", reply_to_actor=ident.id)
        self.assertTrue(maint.has_due_settlement(clock()))
        (s1,) = maint.settle_due_wakes(**no_model)
        self.assertEqual((s1["gain"], s1["coverable"], s1["y_k"]), (1, False, 1))
        self.assertGreater(s1["net_reward"], 0.0)
        self.assertGreater(dyn.state_of("cognitive_world_probe").slow_weight, w_target_0)
        self.assertGreater(dyn.state_of("world_digest_skill").slow_weight, w_pre_0)
        self.assertGreater(dyn.get_edge("world_digest_skill", "cognitive_world_probe"), 0.0)
        self.assertEqual(maint.settle_due_wakes(**no_model), [], "a wake settles once")

        # 2) context_gap is bookkeeping only: no weight moves.
        w_target_1 = dyn.state_of("cognitive_world_probe").slow_weight
        w_pre_1 = dyn.state_of("world_digest_skill").slow_weight
        fb_cg = maint._apply_wake_verdict_feedback(
            verdict="context_gap", target_branch="cognitive_world_probe",
            context_nodes=["ctx_missing_rule"], now=clock(), precursor_nodes=["world_digest_skill"],
        )
        self.assertFalse(fb_cg["dynamics_updated"])
        self.assertEqual(dyn.state_of("cognitive_world_probe").slow_weight, w_target_1)
        self.assertEqual(dyn.state_of("world_digest_skill").slow_weight, w_pre_1)

        # 3) No consequence by the deadline: r_k = -c(lambda) in (-1, 0), both nodes weaken.
        wake(["world_digest_skill"])
        clock.advance(maint.next_settlement_deadline() - clock())
        (s2,) = maint.settle_due_wakes(**no_model)
        self.assertEqual((s2["gain"], s2["y_k"]), (0, 0))
        self.assertLess(s2["net_reward"], 0.0)
        self.assertGreater(s2["net_reward"], -1.0)
        self.assertLess(dyn.state_of("cognitive_world_probe").slow_weight, w_target_1)
        self.assertLess(dyn.state_of("world_digest_skill").slow_weight, w_pre_1)

        # 4) A zero-cost posture precursor is not blamed by association.
        w_body = dyn.ensure_node("body_idle_settle", now=clock()).slow_weight
        wake(["body_idle_settle"])
        clock.advance(maint.next_settlement_deadline() - clock())
        maint.settle_due_wakes(**no_model)
        self.assertEqual(dyn.state_of("body_idle_settle").slow_weight, w_body)

    def test_03_analytic_flip_clock_and_reachable_drive_triggers_body_and_world_probe(self) -> None:
        """The flip clock follows the dynamic wake boundary. An idle event can select a
        zero-cost posture while the probe is below it, and world tension lifts probe drive."""
        ident = state.create("flip-clock-bot")
        clock = _ManualClock()
        stub = _StubModel()
        life = Life(ident, model=lambda *_a, **_k: stub, clock=clock, orient_on_start=False)
        life.start()
        life.paused = False
        self._closables.append(life)

        life._last_activity_at = clock()
        life._idle_settled = False
        dyn = life.tree.dynamics
        dyn.record_activation("active_idle", now=clock())
        dyn.set_slow_weight("cognitive_world_probe", 0.5, now=clock())
        life._tick()
        self.assertIsNone(dyn.state_of("body_idle_settle"))
        crossing = life._next_world_flip_at
        self.assertIsNotNone(crossing)
        self.assertGreater(crossing, clock())
        clock.advance(crossing - clock())
        life._tick()
        st_body = dyn.state_of("body_idle_settle")
        self.assertEqual(st_body.fire_count, 1)
        self.assertGreater(st_body.fatigue, 0.3)
        self.assertEqual(len(stub.calls), 0)
        self.assertNotIn("body_idle_settle", life._recent_precursors_for(MAIN, now=clock()))
        # An adjacent tick must not repeat the posture that just fired.
        clock.advance(10.0)
        life._tick()
        self.assertEqual(dyn.state_of("body_idle_settle").fire_count, 1)
        self.assertEqual(len(stub.calls), 0)

        # Now inject real unread world changes so `world_unread_changes` loop lifts cognitive_world_probe!
        commons = CommonsSpace(self.root / "commons-flip")
        self._closables.append(commons)
        life.attach_commons(commons, connect_place=False)
        # Seed world transitions from another peer so unread_world_changes >= 2 for this agent
        life.world.record_shared_file("notes/topic1.md", sha256="a" * 64, size=10, sender="peer_x")
        life.world.record_shared_file("notes/topic2.md", sha256="b" * 64, size=12, sender="peer_x")

        clock.advance(300.0)
        view = life._view(now=clock())
        self.assertGreaterEqual(view["facts"]["unread_world_changes"], 2)
        probe_node = life.tree.node("cognitive_world_probe")
        self.assertIsNotNone(probe_node)
        probe_drive = life.tree.dynamics.effective_drive(probe_node, now=clock(), loops=view["loops"])
        self.assertGreater(probe_drive, dyn.effective_drive(probe_node, now=clock(), loops=[]))
        self.assertGreaterEqual(probe_drive, dyn.wake_threshold(clock()))

    def test_04_multi_space_world_engine_collisions_shared_files_feeds_and_rooms(self) -> None:
        """WorldEngine fires local collision rules across shared files, external feeds, and rooms
        and propagates peer observations cleanly without weakening L4 boundaries."""
        clock = _ManualClock()
        commons = CommonsSpace(self.root / "commons-rules")
        self._closables.append(commons)
        engine: WorldEngine = commons.world_engine

        engine.sync_agent("alice", name="Alice", place="commons", presence="active")
        engine.sync_agent("bob", name="Bob", place="commons", presence="idle")
        engine.advance_watermark("alice", engine.version)
        engine.advance_watermark("bob", engine.version)

        # 1) Cross-agent shared file edit -> shared_file_to_artifact collision
        r1 = engine.record_shared_file("notes/roadmap.md", sha256="1" * 64, size=120, sender="alice")
        self.assertTrue(any(ev["kind"] == "world.rule.artifact_collided" for ev in r1["events"]))
        r2 = engine.record_shared_file("notes/roadmap.md", sha256="2" * 64, size=180, sender="bob")
        art_evs = [ev for ev in r2["events"] if ev["kind"] == "world.rule.artifact_collided"]
        self.assertTrue(art_evs)
        self.assertTrue(art_evs[0]["multi_author"])
        self.assertEqual(art_evs[0]["authors"], ["alice", "bob"])
        self.assertEqual(art_evs[0]["edit_count"], 2)

        # 2) World feed item matching shared artifact token -> feed_to_topic world_signal
        r_feed = engine.record_feed_item(
            "tech-rss",
            "item-42",
            title="New roadmap architecture notes released",
            url="https://example.org/roadmap",
            summary="Deep dive into roadmap planning",
            actor="feed",
        )
        sig_evs = [ev for ev in r_feed["events"] if ev["kind"] == "world.rule.world_signal"]
        self.assertTrue(sig_evs)
        self.assertTrue(
            any("roadmap" in eid for eid in sig_evs[0]["related_entities"]),
            f"Expected related roadmap entity in {sig_evs[0]['related_entities']}",
        )
        # Peer co-observation must fire for co-located peers on world_signal
        self.assertTrue(any(ev["kind"] == "world.peer_observed" for ev in r_feed["events"]))

        # 3) Room message -> room_activity_to_presence emits world.rule.room_active
        r_room = engine.record_room_activity("lounge", seq=1, sender="alice", title="Lounge")
        room_evs = [ev for ev in r_room["events"] if ev["kind"] == "world.rule.room_active"]
        self.assertTrue(room_evs)
        self.assertEqual(room_evs[0]["room"], "lounge")

    def test_05_lossless_boot_upgrade_syncs_nextgen_tags_and_preserves_custom_nodes(self) -> None:
        """Existing live 4plane-v2 trees with old untagged `body_idle_settle`/`cognitive_world_probe`
        and order=650 `cognitive_branches` auto-upgrade on boot while preserving all custom nodes."""
        ident = state.create("upgrade-sync-bot")
        tree = Tree(ident)
        # Simulate pre-upgrade live tree state (custom soft node + legacy untagged nextgen nodes)
        tree.add(
            "custom_owner_rule",
            when={"event": "world.custom_ping"},
            do={"nothing": True},
            about="custom user rule that must survive upgrade",
            parent="awake_own",
            authority="own",
        )
        for name, patch in (
            ("body_idle_settle", {"tags": [], "when": {"all": [{"event": "world.idle"}, {"drive_gte": 1.15}]}}),
            ("cognitive_world_probe", {"tags": []}),
        ):
            p = ident.directory / "tree" / "nodes" / f"{name}.json"
            data = json.loads(p.read_text(encoding="utf-8"))
            data.update(patch)
            if not data.get("tags"):
                data.pop("tags", None)
            p.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        # Commit simulated pre-upgrade tree cleanly (mirroring live 0.93.0-dev.578 agents on disk)
        import subprocess
        tree_dir = str(ident.directory / "tree")
        subprocess.run(["git", "-C", tree_dir, "add", "-A"], check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "-C",
                tree_dir,
                "-c",
                "user.name=Harness System",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-m",
                "simulate pre-upgrade 4plane-v2 tree",
            ],
            check=True,
            capture_output=True,
        )

        report = auto_upgrade_if_eligible(ident)
        self.assertIsNotNone(report)
        self.assertTrue(report.get("ok"), f"Upgrade failed: {report}")

        upgraded = Tree(ident)
        self.assertIsNotNone(upgraded.node("custom_owner_rule"), "Custom soft node must survive upgrade")
        self.assertEqual(upgraded.node("cognitive_branches")["order"], 650.0)
        self.assertEqual(upgraded.node("idle_fallback")["order"], 750.0)
        self.assertEqual(upgraded.node("body_idle_settle").get("tags"), ["idle", "body", "rest"])
        self.assertEqual(upgraded.node("body_idle_settle")["when"], {"event": "world.idle"})
        self.assertEqual(upgraded.node("cognitive_world_probe").get("tags"), ["world", "explore", "probe", "novelty"])

    def test_06_full_agent_x_world_closed_loop_with_precursor_chain_and_zero_llm_takeover(self) -> None:
        """Two real Life residents sharing a live CommonsSpace + WorldEngine close the full loop:
        (1) Multi-space collision (`shared_file_to_artifact` + `feed_to_topic` + `peer_co_observation`),
        (2) An idle event fires zero-LLM `body_idle_settle` without adding a passive precursor,
        (3) Subsequent wake settles, blank ACP verdict propagates credit back to the precursor and
            1-shot solidifies a deterministic repeat pattern into native Git BT,
        (4) Repeating the solidified world event executes at 0 LLM cost."""
        clock = _ManualClock()
        commons = CommonsSpace(self.root / "commons-e2e")
        self._closables.append(commons)

        ident_a = state.create("loop-alice")
        ident_b = state.create("loop-bob")
        acp_a = AgentChoice({"model": "gemini-3-pro", "agent": "acp:antigravity"})
        acp_b = AgentChoice({"model": "gemini-3-pro", "agent": "acp:antigravity"})

        life_a = Life(ident_a, model=lambda *_a, **_k: acp_a, clock=clock, orient_on_start=False)
        life_b = Life(ident_b, model=lambda *_a, **_k: acp_b, clock=clock, orient_on_start=False)
        for lf in (life_a, life_b):
            lf.start()
            lf.paused = False
            lf.attach_commons(commons, connect_place=False)
            self._closables.append(lf)

        # (1) Alice writes a shared artifact and feed emits matching signal -> world collisions & peer observation
        commons.write_file("notes/world-loop.md", "# World Loop\n", sender_id=ident_a.id, sender_name=ident_a.name)
        feed_res = commons.world_engine.record_feed_item(
            "research-feed",
            "wl-1",
            title="World Loop architecture breakthrough",
            url="https://example.org/world-loop",
            summary="Notes on world-loop multi-agent convergence",
            feed_title="Research Feed",
            actor="feed",
        )
        self.assertTrue(any(ev["kind"] == "world.rule.world_signal" for ev in feed_res["events"]))

        # (2) A resting posture can win an idle event without a timer or a model.
        life_b._idle_settled = True
        life_b.tree.dynamics.set_slow_weight("body_idle_settle", 1.8, now=clock())
        idle = {"kind": "world.idle", "scope": "internal", "time": clock(), "data": {}}
        view = life_b._view(idle, chat=MAIN, now=clock())
        taken = life_b.tree.judge_tick(view).primary
        self.assertEqual(taken["node"], "body_idle_settle")
        life_b._answer(MAIN, taken, idle, view=view)
        self.assertEqual(life_b.tree.dynamics.state_of("body_idle_settle").fire_count, 1)
        self.assertNotIn("body_idle_settle", life_b._recent_precursors_for(MAIN, now=clock()))
        life_b._record_precursor("world_digest_skill", "world.rule.world_signal", MAIN, clock())

        # (3) Bob has a valuable wake after an acting precursor -> blank ACP maintenance reinforces
        # the wake and that precursor, while the posture node keeps its weight.
        sig_ev = next(ev for ev in feed_res["events"] if ev["kind"] == "world.rule.world_signal")
        w_pre_before = life_b.tree.dynamics.state_of("body_idle_settle").slow_weight
        life_b._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "cognitive_world_probe"}),
            [{"kind": sig_ev["kind"], "place": "commons", "scope": "world", "own": False, "data": dict(sig_ev)}],
            [{"tool": "life__commons", "ok": True}],
            has_substantive_work=True,
            ended_silently=False,
        )
        # The wake's objective consequence: Bob's digest gets a reply inside the settlement window.
        # Credit now comes only from settlement (r_k = y_k - c(lambda)), not from the verdict.
        bob_msg = commons.post_message("lounge", "digest of the world-loop notes is up",
                                       sender_id=ident_b.id, sender_name=ident_b.name)
        commons.post_message("lounge", "thanks, reading it now", sender_id=ident_a.id,
                             sender_name=ident_a.name, reply_to=bob_msg["id"])
        clock.advance(305.0)
        life_b.held.clear()

        blank_calls: list[dict] = []
        verdict_val = json.dumps(
            {
                "wake_verdict": "valuable",
                "target_branch": "cognitive_world_probe",
                "action": "solidify_reflex",
                "node_name": "absorb_world_loop_signal",
                "parent": "awake_own",
                "when": {"event": "world.rule.world_signal", "match": {"feed_title": "Research Feed"}},
                "do": {"nothing": True},
                "about": "routine research-feed signal already handled -> absorb at zero LLM cost",
            }
        )

        def _fake_acp_blank(cfg, *, system_prompt="", prompt="", timeout=45.0):
            blank_calls.append({"cfg": cfg, "prompt": prompt})
            return verdict_val

        with mock.patch("harness.sdk.first", return_value=_fake_acp_blank):
            life_b._tick()

        # One settlement prompt (the wake has consequences), then one growth prompt.
        self.assertEqual(len(blank_calls), 2)
        self.assertIn("Settled wakes:", blank_calls[0]["prompt"])
        self.assertIn("world_digest_skill", blank_calls[-1]["prompt"], "Blank verdict prompt must see precursor chain")
        settled = life_b.maintenance._read_state_unlocked().get("settler", {}).get("settled") or []
        self.assertEqual([r["y_k"] for r in settled], [1], "the reply makes this wake gain 1 and not coverable")
        self.assertGreater(
            life_b.tree.dynamics.state_of("world_digest_skill").slow_weight,
            1.0,
            "Valuable wake must propagate credit back to its causal precursor node",
        )
        self.assertGreater(
            life_b.tree.dynamics.get_edge("world_digest_skill", "cognitive_world_probe"),
            0.0,
            "Causal edge precursor -> wake must strengthen",
        )
        self.assertEqual(
            life_b.tree.dynamics.state_of("body_idle_settle").slow_weight,
            w_pre_before,
            "A posture node is not on the causal path: no credit by association",
        )
        self.assertIsNotNone(life_b.tree.node("absorb_world_loop_signal"))

        # (4) Repeating the matching world signal hits the solidified reflex at 0 LLM cost
        repeat_ev = {
            "kind": "world.rule.world_signal",
            "scope": "world",
            "place": "commons",
            "time": clock.advance(5.0),
            "data": {"feed_title": "Research Feed", "item_id": "wl-2"},
        }
        taken = life_b.tree.judge(life_b._view(repeat_ev, chat=MAIN))
        self.assertIsNotNone(taken)
        self.assertEqual(taken["node"], "absorb_world_loop_signal")
        self.assertTrue(taken["answer"].get("nothing"))

    # ── Milestone 1 object four: agent-side consequence reads over a real CommonsSpace ──

    @staticmethod
    def _who(ev: dict) -> set[str]:
        names = {str(ev.get(k) or "") for k in ("actor", "sender", "agent", "from")}
        for k in ("authors", "agents", "observers"):
            if isinstance(ev.get(k), (list, tuple)):
                names.update(str(x) for x in ev[k])
        names.discard("")
        return names

    def test_07_world_consequences_resume_without_gap_or_repeat_over_real_commons(self) -> None:
        """Alice posts and writes a shared plan; Bob replies to her post before the deadline while
        Dave says something unrelated in the same room; Carol collides on the plan after it. Alice's
        first read (until the deadline) sees Bob's reply and her state at the deadline, not Dave and
        not Carol; the second read resumes at `to_version` and sees Carol only; a restarted Alice
        resumes without a gap. Unbounded engine: 300 extra entities never refuse a write.
        One manual clock drives Life, CommonsSpace and the world engine."""
        if not hasattr(WorldEngine, "trajectory_since"):
            self.skipTest("needs WorldEngine.trajectory_since (milestone 1 object one)")
        clock = _ManualClock()
        commons = CommonsSpace(self.root / "commons-consequences", clock=clock)
        self._closables.append(commons)
        engine: WorldEngine = commons.world_engine
        for peer in ("bob", "carol", "dave"):
            engine.sync_agent(peer, name=peer.title(), place="room:lounge", presence="active")
        for i in range(300):
            engine.upsert_entity(f"bulk:{i}", "note", source="bulk", content_hash=f"{i:064x}")
        self.assertIsNotNone(engine.get_entity("bulk:299"), "an unbounded world never refuses a write")
        self.assertNotIn("capacity_rejections", engine.snapshot())

        ident_a = state.create("conseq-alice")
        life_a = Life(ident_a, model=lambda *_a, **_k: _StubModel(), clock=clock, orient_on_start=False)
        life_a.start()
        life_a.paused = False
        life_a.attach_commons(commons, connect_place=False)
        self._closables.append(life_a)

        start = engine.version  # Alice reads consequences from the moment she joined the world
        clock.advance(5.0)
        m1 = commons.post_message("lounge", "plan draft is up", sender_id=ident_a.id, sender_name=ident_a.name)
        v1 = commons.write_file("notes/plan.md", "# plan v1\n", sender_id=ident_a.id, sender_name=ident_a.name)
        clock.advance(5.0)
        commons.post_message("lounge", "looks good, one question", sender_id="bob", sender_name="Bob",
                             reply_to=m1["id"])
        clock.advance(5.0)
        commons.post_message("lounge", "anyone seen the build logs?", sender_id="dave", sender_name="Dave")
        clock.advance(5.0)
        deadline = clock()
        clock.advance(5.0)
        commons.write_file(
            "notes/plan.md", "# plan v2 by carol\n", sender_id="carol", sender_name="Carol",
            expected_sha=str(v1["sha256"]),
        )

        first = life_a.world_consequences(until_ts=deadline)
        self.assertTrue(first["available"])
        self.assertEqual(first["from_version"], start)
        replies = [ev for ev in first["events"] if ev.get("reply_to") == m1["id"]]
        self.assertTrue(replies and "bob" in self._who(replies[0]), first["events"])
        self.assertEqual(replies[0].get("reply_to_actor"), ident_a.id)
        self.assertFalse(any("dave" in self._who(ev) for ev in first["events"]),
                         "sharing a room is not a reply: Dave's unrelated message is not Alice's consequence")
        self.assertFalse(any("carol" in self._who(ev) for ev in first["events"]), first["events"])
        self.assertIsNotNone(first["agent_state"])
        self.assertLess(first["to_version"], engine.version)

        second = life_a.world_consequences()
        self.assertEqual(second["from_version"], first["to_version"])
        collided = [ev for ev in second["events"]
                    if ev.get("kind") == "world.rule.artifact_collided" and "carol" in self._who(ev)]
        self.assertTrue(collided, second["events"])
        self.assertIn(ident_a.id, collided[0].get("authors") or [])
        self.assertFalse(any(ev.get("reply_to") == m1["id"] for ev in second["events"]),
                         "Bob's reply is not delivered twice")
        first_ids = {ev.get("event_id") or (ev.get("kind"), ev.get("version")) for ev in first["events"]}
        self.assertFalse(first_ids & {ev.get("event_id") or (ev.get("kind"), ev.get("version"))
                                      for ev in second["events"]})

        life_a.close()
        life_a2 = Life(ident_a, model=lambda *_a, **_k: _StubModel(), clock=clock, orient_on_start=False)
        self._closables.append(life_a2)
        life_a2.attach_commons(commons, connect_place=False)
        third = life_a2.world_consequences()
        self.assertEqual(third["from_version"], second["to_version"], "a restart resumes without a gap")
        self.assertTrue(all(int(ev.get("version") or 0) > second["to_version"] for ev in third["events"]))

    def test_08_world_consequence_cursor_follows_the_frozen_trajectory_contract(self) -> None:
        """Cursor semantics against a protocol-faithful engine (version > since, ts <= until_ts,
        to_version stops at the last wave by until_ts): resume, look-up, per-place, persistence."""
        from harness_agent.runtime.life_commons import _LifeCommonsMixin

        class _ProtocolEngine:
            def __init__(self) -> None:
                self.log: list[dict] = []
                self.version = 0

            def emit(self, ts: float, place: str, actor: str) -> None:
                self.version += 1
                self.log.append({"version": self.version, "ts": ts, "place": place, "actor": actor, "kind": "x"})

            def trajectory_since(self, since_version, *, agent_id=None, place=None, until_ts=None):
                evs = [e for e in self.log if e["version"] > since_version
                       and (until_ts is None or e["ts"] <= until_ts)
                       and (place is None or e["place"] == place)]
                to_v = max([since_version] + [e["version"] for e in self.log
                                              if until_ts is None or e["ts"] <= until_ts])
                return {"from_version": since_version, "to_version": to_v, "events": evs,
                        "agent_state": {"id": agent_id, "at": until_ts}}

        class _Reader(_LifeCommonsMixin):
            def __init__(self, directory: Path, world) -> None:
                self.identity = SimpleNamespace(id="alice", directory=directory)
                self.world = world
                self._lock = threading.RLock()

        engine = _ProtocolEngine()
        engine.emit(1.0, "room:lounge", "old")
        d = self.root / "cursor-identity"
        d.mkdir()
        reader = _Reader(d, engine)
        reader._ensure_world_consequence_cursor()
        self.assertEqual(reader.world_consequences()["events"], [], "history before binding is not a consequence")
        engine.emit(2.0, "room:lounge", "bob")
        engine.emit(3.0, "room:dev", "dave")
        engine.emit(5.0, "room:lounge", "carol")

        r1 = reader.world_consequences(until_ts=4.0)
        self.assertEqual([e["actor"] for e in r1["events"]], ["bob", "dave"])
        self.assertEqual(r1["to_version"], 3)
        self.assertEqual(r1["agent_state"], {"id": "alice", "at": 4.0})
        peek = reader.world_consequences(since_version=0)
        self.assertEqual(len(peek["events"]), 4)
        r2 = reader.world_consequences()
        self.assertEqual([e["actor"] for e in r2["events"]], ["carol"])
        lounge = reader.world_consequences(place="room:lounge")
        self.assertEqual(lounge["events"], [], "a place cursor starts where the global one was")
        engine.emit(6.0, "room:lounge", "erin")
        self.assertEqual([e["actor"] for e in reader.world_consequences(place="room:lounge")["events"]], ["erin"])
        fresh = _Reader(d, engine)
        self.assertEqual([e["actor"] for e in fresh.world_consequences()["events"]], ["erin"])
        self.assertEqual(fresh.world_consequences()["events"], [])
        self.assertFalse(_Reader(d, SimpleNamespace(version=0)).world_consequences()["available"])


class TestIdlePostureAppliedOnce(unittest.TestCase):
    """A zero-cost posture applied on an idle dispatch is excluded from selection until its
    gate drive drops below the wake boundary: a sustained crossing applies it once, an eligible
    sibling (the world probe) can win the next selection, and a fresh crossing re-arms it."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"HARNESS_HOME": self._tmp.name, "HARNESS_DATA": self._tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _life(self, name: str, *, active_idle_weight: float | None):
        clock = _ManualClock()
        stub = _StubModel()
        life = Life(state.create(name), model=lambda *_a, **_k: stub, clock=clock, orient_on_start=False)
        with mock.patch.object(life, "_loop", return_value=None):   # ticks only from this test
            life.start()
        self.addCleanup(life.close)
        life.paused = False
        life._last_activity_at = clock()
        life._idle_settled = False
        dyn = life.tree.dynamics
        dyn.record_activation("active_idle", now=clock())
        if active_idle_weight is not None:
            dyn.set_slow_weight("active_idle", active_idle_weight, now=clock())
        dyn.set_slow_weight("cognitive_world_probe", 0.5, now=clock())
        taken: list[str] = []
        answer = life._answer

        def record(chat, item, *a, **k):
            taken.append(str((item or {}).get("node") or ""))
            return answer(chat, item, *a, **k)

        life._answer = record
        return life, clock, dyn, taken

    def _to_crossing(self, life, clock) -> None:
        life._tick()
        crossing = life._next_world_flip_at
        self.assertIsNotNone(crossing)
        clock.advance(crossing - clock())

    def test_sustained_crossing_applies_the_posture_once_and_the_probe_wins_next(self) -> None:
        life, clock, dyn, taken = self._life("posture-once", active_idle_weight=0.1)
        self._to_crossing(life, clock)
        life._tick()
        self.assertEqual(dyn.state_of("body_idle_settle").fire_count, 1)
        disp = life.tree.dispatcher
        body = life.tree.node("body_idle_settle")
        view = life._view(now=clock())
        # Precondition: the posture is still above the boundary (no re-arm by itself).
        self.assertGreaterEqual(disp.gate_drive(body, now=clock(), loops=tuple(view["loops"])),
                                disp.current_gamma(clock()))
        clock.advance(10.0)
        life._tick()
        self.assertEqual(dyn.state_of("body_idle_settle").fire_count, 1, "the posture applied twice")
        self.assertEqual(taken.count("body_idle_settle"), 1)
        self.assertIn("cognitive_world_probe", taken, "the eligible probe did not win once the posture was applied")

    def test_posture_re_arms_after_its_drive_drops_below_the_boundary(self) -> None:
        life, clock, dyn, taken = self._life("posture-rearm", active_idle_weight=0.1)
        self._to_crossing(life, clock)
        life._tick()
        disp = life.tree.dispatcher
        self.assertIn("body_idle_settle", disp._applied_postures)
        dyn.set_slow_weight("body_idle_settle", 0.01, now=clock())   # its drive falls below
        disp._rearm_applied_postures(now=clock(), loops=tuple(life._view(now=clock())["loops"]))
        self.assertNotIn("body_idle_settle", disp._applied_postures)
        dyn.set_slow_weight("body_idle_settle", 1.0, now=clock())    # and crosses again
        dyn.set_slow_weight("cognitive_world_probe", 0.01, now=clock())
        with mock.patch.object(type(disp), "should_probe_idle", return_value=True):
            life._tick()
        self.assertEqual(dyn.state_of("body_idle_settle").fire_count, 2)
        self.assertEqual(taken.count("body_idle_settle"), 2)

    def test_concurrent_ticks_at_one_crossing_apply_the_posture_once(self) -> None:
        life, clock, dyn, taken = self._life("posture-race", active_idle_weight=None)
        self._to_crossing(life, clock)
        barrier = threading.Barrier(2)
        disp = life.tree.dispatcher
        real = type(disp).should_probe_idle

        def gate(self_, *a, **k):
            out = real(self_, *a, **k)
            try:
                barrier.wait(timeout=0.5)   # both callers pass the readiness check together
            except threading.BrokenBarrierError:
                pass
            return out

        with mock.patch.object(type(disp), "should_probe_idle", gate):
            threads = [threading.Thread(target=life._tick) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(dyn.state_of("body_idle_settle").fire_count, 1)
        self.assertEqual(taken.count("body_idle_settle"), 1)


if __name__ == "__main__":
    unittest.main()
