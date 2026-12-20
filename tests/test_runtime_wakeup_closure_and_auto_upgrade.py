"""Contract & integration tests for Phase 5B:
1. Main-loop zero-context blank-model maintenance (`builtin.evolve_blank`) triggered from
   `Life` settled episodes (`settled_unmaintained_episodes`) via `self_maintenance`, enforcing:
   - strict zero cognitive context (`has_cognitive_context == False`)
   - `valuable` verdict reinforcing upstream branch slow_weight & easing fatigue
   - `wasted` verdict attenuating upstream branch slow_weight & raising fatigue + 1-shot
     solidifying a 0-LLM leaf (next matching event handled at 0-LLM)
   - `context_gap` verdict preserving wake branch weight & recording context branch for refinement
   - automatic counterexample wrap-splitting (`split_on_counterexample`) when a solidified soft
     leaf misfires on a distinct counterexample event
   - modulated competition under `cognitive_branches` (`body_idle_settle` vs `cognitive_world_probe`)
2. Startup automatic lossless Behavior Tree upgrade in `Life.__init__` (both legacy 4plane-v1
   and placeholder `evolution_blank_maintenance` `do.wake`), preserving 100% custom nodes +
   creating verified backup tag + loading upgraded tree directly into memory, plus automatic
   runtime hot-reload when an external process modifies the on-disk tree.
3. CLI `harness agent doctor --all`, `harness agent upgrade --all --dry-run/--apply`, and
   `harness agent status --all` (and rejecting `--all --rollback`).
4. Desktop built-in terminal `_terminal_env()` inheriting active channel `HARNESS_HOME` and
   `HARNESS_DATA`.
5. Host `/api/agent/state` SSOT endpoint returning `health`, `maintenance`, `body`, and
   optional `world`.
"""

from __future__ import annotations

import contextlib
import gc
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "app"),
    str(_ROOT / "packages" / "external-agents"),
    str(_ROOT / "packages" / "workspace"),
    str(_ROOT / "tests"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.runtime.decision.model import USAGE, AgentChoice, ChatReply
from harness_agent import cli as agent_cli
from harness_agent import host as agent_host
from harness_agent.memory.state import Identity, RETIRED
from harness_agent.places.chats import MAIN
from harness_agent.runtime.life import Life
from harness_agent.tree import migration
from harness_agent.tree.evolution import build_blank_maintenance_prompt
from harness_agent.tree.reactions import SUCCESS, Tree, _match_value, check_condition, holds
from harness_agent.tree.tree_git import write_node_file
from harness_app import terminal as app_terminal


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class _ScriptedBlankModel:
    """Stub model that records every blank invocation and returns scripted JSON replies in order."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls: list[list[dict]] = []
        self.model = "stub-phase5b"
        self.provider = "stub"

    def _next(self, messages) -> str:
        self.calls.append(messages)
        if self.replies:
            return self.replies.pop(0)
        return '{"wake_verdict":"valuable","action":"none","reason":"default"}'

    def ask(self, messages, **kwargs):
        return self._next(messages)

    def chat(self, messages, **kwargs):
        return self._next(messages)

    def complete(self, messages, **kwargs):
        return ChatReply(text=self._next(messages), usage=dict(USAGE))

    def __call__(self, messages, **kwargs):
        return self._next(messages)

    def close(self) -> None:
        return None


class TestRuntimeWakeupClosureAndAutoUpgrade(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="harness_p5b_")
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

    def _make_life(self, name: str, replies: list[str] | None = None):
        clock = _FakeClock()
        ident = Identity(name)
        ident.set_setting("daily_budget", 0.0)
        (ident.directory / "SOUL.md").write_text("# Soul\nTOP_SECRET_PERSONA_MARKER\n", encoding="utf-8")
        (ident.directory / "USER.md").write_text("# User\nTOP_SECRET_OWNER_MARKER\n", encoding="utf-8")
        stub = _ScriptedBlankModel(replies or [])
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

    # ── 1. Main-loop blank maintenance, wake_verdict dynamics, 1-shot solidification & auto-split ──

    def test_01_main_loop_blank_maintenance_verdicts_dynamics_solidify_and_autosplit(self) -> None:
        replies = [
            # Pass 1: valuable wake -> reinforce `cognitive_world_probe`
            json.dumps({
                "wake_verdict": "valuable",
                "target_branch": "cognitive_world_probe",
                "action": "none",
                "reason": "substantive progress on novel world change",
            }),
            # Pass 2: wasted wake -> attenuate `unhandled_world` + 1-shot solidify 0-LLM reflex
            json.dumps({
                "wake_verdict": "wasted",
                "target_branch": "unhandled_world",
                "action": "solidify_reflex",
                "node_name": "absorb_routine_heartbeat",
                "parent": "awake_own",
                "when": {"event": "world.heartbeat", "match": {"level": "routine"}},
                "do": {"body": {"mood": "calm", "activity": "watching", "gesture": "nod", "note": "ok"}},
                "about": "Absorb routine heartbeat at 0 LLM",
            }),
            # Pass 3: context_gap -> do NOT penalize wake branch, mark context branch
            json.dumps({
                "wake_verdict": "context_gap",
                "target_branch": "cognitive_world_probe",
                "context_branch": "base_context",
                "action": "none",
                "reason": "warranted wake lacked domain context",
            }),
        ]
        life, _ident, clock, stub = self._make_life("p5b-loop", replies=replies)

        # Verify evolution_blank_maintenance uses builtin.evolve_blank (NOT legacy do.wake placeholder)
        ebm = life.tree.node("evolution_blank_maintenance")
        self.assertIsNotNone(ebm)
        self.assertEqual(ebm["do"], {"skill": "builtin.evolve_blank"})

        # Step A: Record a valuable settled episode -> situation tick fires evolution_blank_maintenance
        w_probe_before = life.tree.dynamics.effective_drive("cognitive_world_probe", now=clock())
        life._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "cognitive_world_probe"}),
            [{"kind": "world.changed", "place": "studio", "scope": "world", "own": False, "data": {"topic": "layout"}}],
            [{"event": "action", "verb": "edit_file"}],
            has_substantive_work=True,
            ended_silently=False,
        )
        self.assertEqual(life._view(chat=MAIN, now=clock())["facts"]["settled_unmaintained_episodes"], 1)

        # Regression guard: at t=120s (< 300s quiet threshold), evolution_blank_maintenance must NOT fire spuriously
        clock.advance(120.0)
        life.paused = False
        life._tick()
        self.assertEqual(len(stub.calls), 0, "120s quiet must not trigger 300s-gated blank maintenance")

        # Advance past chat_quiet_seconds >= 300 and run the real Life._tick() main loop
        clock.advance(185.0)
        life._tick()
        self.assertEqual(len(stub.calls), 1)
        # Strict zero-context isolation: persona/owner secrets never leak into blank prompt
        joined_p1 = json.dumps(stub.calls[0], ensure_ascii=False)
        self.assertNotIn("TOP_SECRET_PERSONA_MARKER", joined_p1)
        self.assertNotIn("TOP_SECRET_OWNER_MARKER", joined_p1)

        st1 = life.state_snapshot(MAIN)
        self.assertEqual(st1["maintenance"]["valuable_wakes"], 1)
        self.assertEqual(st1["maintenance"]["blank_maintenance_runs"], 1)
        self.assertEqual(st1["maintenance"]["settled_unmaintained_episodes"], 0)
        self.assertEqual(st1["health"]["valuable_wakes"], 1)
        self.assertEqual(st1["health"]["wake_value_ratio"], 1.0)
        # Credit comes only from settlement (r_k = y_k - c(lambda)): the verdict is booked, but
        # this wake drew no consequence by its deadline, so it pays c(lambda) and weakens.
        w_probe_after_val = life.tree.dynamics.state_of("cognitive_world_probe").slow_weight
        self.assertLess(w_probe_after_val, w_probe_before)

        # Step B: Record a wasted silent wake on world.heartbeat -> blank pass attenuates branch & 1-shot solidifies
        w_unhandled_before = life.tree.dynamics.ensure_node("unhandled_world", now=clock()).slow_weight
        life._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "unhandled_world"}),
            [{"kind": "world.heartbeat", "place": "ops", "scope": "world", "own": False, "data": {"level": "routine"}}],
            [],
            has_substantive_work=False,
            ended_silently=True,
        )
        # Advance past evolution_blank_maintenance cooldown (300s) + quiet window (>= 300s)
        clock.advance(305.0)
        life.held.clear()
        life._tick()
        self.assertEqual(len(stub.calls), 2)

        st2 = life.state_snapshot(MAIN)
        self.assertEqual(st2["maintenance"]["wasted_wakes"], 1)
        self.assertEqual(st2["maintenance"]["oneshot_solidified"], 1)
        self.assertAlmostEqual(st2["health"]["wake_value_ratio"], 0.5, places=3)
        unhandled_st = life.tree.dynamics.state_of("unhandled_world")
        # Settlement applies one reinforce_chain (r_k = -c(lambda)); there is no extra verdict fatigue.
        self.assertLess(unhandled_st.slow_weight, w_unhandled_before)

        # Next matching world.heartbeat is immediately absorbed at 0-LLM by `absorb_routine_heartbeat`!
        calls_before_0llm = len(stub.calls)
        hb_ev = {"kind": "world.heartbeat", "place": "ops", "scope": "world", "own": False, "data": {"level": "routine"}}
        hb_view = life._view(hb_ev, chat=MAIN, now=clock())
        hb_res = life.tree.judge_tick(hb_view)
        self.assertEqual(hb_res.status, SUCCESS)
        self.assertEqual(hb_res.primary["node"], "absorb_routine_heartbeat")
        self.assertTrue(life._answer(MAIN, hb_res.primary, hb_ev, view=hb_view))
        self.assertEqual(len(stub.calls), calls_before_0llm)

        # Step C: Record a context_gap episode -> does NOT penalize wake branch weight, marks context branch
        w_probe_pre_gap = life.tree.dynamics.state_of("cognitive_world_probe").slow_weight
        life._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "cognitive_world_probe"}),
            [{"kind": "world.changed", "place": "studio", "scope": "world", "own": False, "data": {"topic": "spec"}}],
            [{"event": "action", "verb": "read_file"}],
            has_substantive_work=True,
            ended_silently=False,
        )
        clock.advance(305.0)
        life.held.clear()
        life._tick()
        self.assertEqual(len(stub.calls), 3)
        st3 = life.state_snapshot(MAIN)
        self.assertEqual(st3["maintenance"]["context_gap_wakes"], 1)
        self.assertIn("base_context", st3["maintenance"]["context_gap_branches"])
        # The context_gap verdict adds no penalty of its own; the unanswered wake still pays
        # c(lambda) once, through settlement.
        settled_c = life.maintenance._read_state_unlocked()["settler"]["settled"][-1]
        self.assertEqual((settled_c["branch"], settled_c["y_k"]), ("cognitive_world_probe", 0))
        self.assertLess(life.tree.dynamics.state_of("cognitive_world_probe").slow_weight, w_probe_pre_gap)

        # Step D: Counterexample misfire on a solidified soft skill leaf automatically wraps/splits in place!
        sol_sk = life.maintenance.solidify_one_shot(
            node_name="auto_handle_alert",
            when={"event": "world.alert"},
            do={"skill": "check_alert"},
            about="Handle routine alerts",
        )
        self.assertTrue(sol_sk.ok)
        pos_alert = {"kind": "world.alert", "place": "ops", "scope": "world", "own": False, "data": {"severity": "info"}}
        ce_alert = {"kind": "world.alert", "place": "ops", "scope": "world", "own": False, "data": {"severity": "critical"}}
        skill_outcomes = [{"end": "done"}, {"end": "failed"}]
        life.hooks["skill"] = lambda *_a, **_k: skill_outcomes.pop(0)
        pos_view = life._view(pos_alert, chat=MAIN, now=clock())
        pos_taken = life.tree.judge_tick(pos_view).primary
        self.assertEqual(pos_taken["node"], "auto_handle_alert")
        self.assertTrue(life._answer(MAIN, pos_taken, pos_alert, view=pos_view))
        ce_view = life._view(ce_alert, chat=MAIN, now=clock())
        ce_taken = life.tree.judge_tick(ce_view).primary
        self.assertEqual(ce_taken["node"], "auto_handle_alert")
        self.assertFalse(life._answer(MAIN, ce_taken, ce_alert, view=ce_view))

        # Verify in-place wrap split happened automatically and routes critical counterexample to wake!
        self.assertGreaterEqual(life.state_snapshot(MAIN)["maintenance"]["counterexample_splits"], 1)
        self.assertIsNotNone(life.tree.node("auto_handle_alert_split"))
        ce_tick = life.tree.judge_tick(life._view(ce_alert, chat=MAIN, now=clock()), record_use=False)
        self.assertEqual(ce_tick.primary["node"], "auto_handle_alert_exception")
        self.assertIn("wake", ce_tick.primary["answer"])

    def test_02_cognitive_branches_modulated_competition_between_body_and_probe(self) -> None:
        life, _ident, clock, _stub = self._make_life("p5b-modulated")
        self.assertIsNotNone(life.tree.node("cognitive_world_probe"))

        # Boost `cognitive_world_probe` above `body_idle_settle` -> probe wins world.idle
        life.tree.dynamics.set_slow_weight("cognitive_world_probe", 1.45, now=clock())
        life.tree.dynamics.set_slow_weight("body_idle_settle", 1.20, now=clock())
        life._idle_settled = False
        idle_ev = {"kind": "world.idle", "scope": "internal", "time": clock(), "data": {}}
        v1 = life._view(idle_ev, chat=MAIN, now=clock())
        r1 = life.tree.judge_tick(v1, record_use=True)
        self.assertEqual(r1.primary["node"], "cognitive_world_probe")
        self.assertIn("wake", r1.primary["answer"])

        # After `cognitive_world_probe` fires (cooldown + fatigue), `body_idle_settle` wins next world.idle
        clock.advance(5.0)
        v2 = life._view(idle_ev, chat=MAIN, now=clock())
        r2 = life.tree.judge_tick(v2, record_use=True)
        self.assertEqual(r2.primary["node"], "body_idle_settle")
        self.assertIn("body", r2.primary["answer"])

    # ── 2. Startup automatic lossless upgrade & runtime disk-tree hot reload ──

    def test_03_startup_auto_upgrade_and_external_disk_hot_reload(self) -> None:
        ident = Identity("p5b-autoup")
        ident.set_setting("daily_budget", 0.0)
        tree = Tree(ident)
        tree_dir = ident.directory / "tree"

        # Simulate an older 4plane-v2 tree with placeholder `evolution_blank_maintenance` (`do.wake`),
        # missing `cognitive_world_probe`, plus a custom node that MUST be preserved 100%.
        probe_path = tree_dir / "nodes" / "cognitive_world_probe.json"
        if probe_path.exists():
            probe_path.unlink()
        write_node_file(
            tree_dir,
            {
                "name": "evolution_blank_maintenance",
                "parent": "self_maintenance",
                "order": 300.0,
                "kind": "leaf",
                "invariant": "soft",
                "enabled": True,
                "about": "settled evolution event -> blank-model maintenance entry",
                "when": {"event": ["evolution.maintain_settled", "evolution.split_counterexample"]},
                "do": {"wake": {"whose": "own", "mode": "wake"}},
            },
        )
        write_node_file(
            tree_dir,
            {
                "name": "custom_owner_sentinel",
                "parent": "context_assembly",
                "order": 350.0,
                "kind": "leaf",
                "invariant": "soft",
                "enabled": True,
                "about": "preserved custom rule",
                "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                "do": {"inject": {"text": "keep me"}},
            },
        )
        tree.git.commit_all("seed legacy placeholder tree", author="agent")

        doc_before = migration.doctor(ident)
        self.assertEqual(doc_before["status"], "upgrade_available")
        self.assertIn("evolution_blank_maintenance", doc_before["outdated_nodes"])
        self.assertIn("cognitive_world_probe", doc_before["missing_nodes"])

        # Booting `Life(ident)` automatically applies the lossless upgrade before loading `Tree`!
        life = Life(ident, model=lambda *_a, **_k: _ScriptedBlankModel([]), orient_on_start=False)
        self._closables.append(life)

        doc_after = migration.doctor(ident)
        self.assertEqual(doc_after["status"], "current")
        self.assertEqual(doc_after["outdated_nodes"], [])
        self.assertEqual(doc_after["missing_nodes"], [])
        self.assertTrue(doc_after["verified_backups"], "Startup auto-upgrade must leave a verified backup tag")

        # In-memory tree immediately reflects the upgraded nodes AND preserves custom node
        self.assertIsNotNone(life.tree.node("custom_owner_sentinel"))
        self.assertIsNotNone(life.tree.node("cognitive_world_probe"))
        self.assertEqual(life.tree.node("evolution_blank_maintenance")["do"], {"skill": "builtin.evolve_blank"})

        # External process mutates the on-disk tree -> running `life.tree` hot-reloads automatically!
        ext_tree = Tree(ident)
        ext_tree.add(
            "external_cli_added_leaf",
            {"event": "world.external_ping"},
            {"nothing": True},
            parent="awake_own",
            before="paced_own",
            about="added by external CLI process",
            authority="owner",
        )
        # Without manual reload, next tick / state_snapshot on live `life` sees the new node!
        ping_ev = {"kind": "world.external_ping", "place": "main", "scope": "world", "own": False, "data": {}}
        tick_res = life.tree.judge_tick(life._view(ping_ev, chat=MAIN), record_use=False)
        self.assertEqual(tick_res.primary["node"], "external_cli_added_leaf")
        snap = life.state_snapshot(MAIN)
        self.assertIn("external_cli_added_leaf", {n["name"] for n in snap["tree_nodes"]})

    # ── 3. CLI `--all` batch doctor / upgrade / status ──

    def test_04_cli_doctor_upgrade_status_all_flags(self) -> None:
        id_a = Identity("alpha")
        id_b = Identity("beta")
        id_ret = Identity("retired-bot")
        for ident in (id_a, id_b, id_ret):
            Tree(ident)
        # Mark `retired-bot` as retired -> `--all` must skip it
        (id_ret.directory / RETIRED).write_text(json.dumps({"time": time.time()}), encoding="utf-8")

        # Downgrade `beta` by removing `cognitive_world_probe`
        beta_probe = id_b.directory / "tree" / "nodes" / "cognitive_world_probe.json"
        beta_probe.unlink()
        Tree(id_b).git.commit_all("simulate older beta tree", author="agent")

        def _run_cli(argv: list[str]) -> tuple[int, str, str]:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = agent_cli.agent_main(argv)
            return rc, out.getvalue(), err.getvalue()

        # doctor --all --json
        rc, out, _ = _run_cli(["doctor", "--all", "--json"])
        self.assertEqual(rc, 0)
        doc_data = json.loads(out)
        self.assertEqual(doc_data["count"], 2)
        by_id = {row["identity"]: row for row in doc_data["identities"]}
        self.assertEqual(set(by_id), {"alpha", "beta"})
        self.assertEqual(by_id["alpha"]["status"], "current")
        self.assertEqual(by_id["beta"]["status"], "upgrade_available")

        # upgrade --all --dry-run --json
        rc, out, _ = _run_cli(["upgrade", "--all", "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        dry_data = json.loads(out)
        self.assertTrue(dry_data["dry_run"])
        self.assertEqual(dry_data["changed"], 1)
        self.assertEqual(dry_data["unchanged"], 1)
        self.assertEqual(migration.doctor(id_b)["status"], "upgrade_available")

        # upgrade --all --apply --json
        rc, out, _ = _run_cli(["upgrade", "--all", "--apply", "--json"])
        self.assertEqual(rc, 0)
        apply_data = json.loads(out)
        self.assertFalse(apply_data["dry_run"])
        self.assertEqual(apply_data["changed"], 1)
        self.assertEqual(apply_data["failed"], 0)
        self.assertEqual(migration.doctor(id_b)["status"], "current")

        # upgrade --all --rollback refused cleanly
        rc, _, _ = _run_cli(["upgrade", "--all", "--rollback", "123-abc"])
        self.assertEqual(rc, 2)

        # status --all shows SSOT tree/wake_value summary
        rc, out, _ = _run_cli(["status", "--all"])
        self.assertEqual(rc, 0)
        self.assertIn("alpha", out)
        self.assertIn("beta", out)
        self.assertIn("wake_value=", out)

    # ── 4. Desktop built-in terminal inherits HARNESS_HOME / HARNESS_DATA ──

    def test_05_terminal_env_inherits_channel_harness_home_and_data(self) -> None:
        dev_home = (self.root / "channel-dev-home").resolve()
        dev_data = (self.root / "channel-dev-data").resolve()
        with mock.patch("harness.sdk.home", return_value=dev_home), \
                mock.patch("harness.sdk.data", return_value=dev_data):
            env = app_terminal._terminal_env(base_env={"PATH": os.environ.get("PATH", "")})
        self.assertEqual(env["HARNESS_HOME"], str(dev_home))
        self.assertEqual(env["HARNESS_DATA"], str(dev_data))
        self.assertEqual(env["PYTHONUTF8"], "1")

    # ── 5. Host `/api/agent/state` SSOT endpoint (with optional `world`) ──

    def test_06_host_state_api_exposes_ssot_health_maintenance_body_and_optional_world(self) -> None:
        life, ident, _clock, _stub = self._make_life("p5b-state")
        fake_server = SimpleNamespace(background={"agent": SimpleNamespace(life=lambda _id: life)})

        # With live Phase 5A unified WorldEngine attached -> `health`, `maintenance`, and `world` included
        snap1 = agent_host.agent_state(fake_server, {"identity": ident.id})
        self.assertIn("health", snap1)
        self.assertIn("maintenance", snap1)
        self.assertIn("wake_value_ratio", snap1["health"])
        self.assertIn("zero_llm_ratio", snap1["health"])
        self.assertIn("world", snap1)
        self.assertIn("version", snap1["world"])
        self.assertIn("entity_count", snap1["world"])

        # Without world engine -> `world` omitted cleanly (graceful degradation)
        orig_world = getattr(life, "world", None)
        try:
            life.world = None
            snap2 = agent_host.agent_state(fake_server, {"identity": ident.id})
            self.assertNotIn("world", snap2)
        finally:
            life.world = orig_world
        self.assertIn("state", agent_host.api)
        self.assertIn("world", agent_host.api)

    # ── 6. Real-LLM blank maintenance matching, trigger_data exposure & fallback node_name ──

    def test_07_match_value_list_subset_and_scalar_membership(self) -> None:
        # List `have` matched against list `wanted`: exact match & superset match, missing item & empty rejected
        self.assertTrue(_match_value(["heartbeat", "routine"], ["heartbeat", "routine"]))
        self.assertTrue(_match_value(["heartbeat", "routine", "ops"], ["heartbeat", "routine"]))
        self.assertTrue(_match_value(("heartbeat", "routine"), ["routine"]))
        self.assertFalse(_match_value(["heartbeat"], ["heartbeat", "routine"]))
        self.assertFalse(_match_value(["heartbeat", "routine"], []))
        # Nested list literal still matches via `have in wanted`
        self.assertTrue(_match_value(["a", "b"], [["a", "b"], ["c"]]))
        # Scalar `have` preserves original `have in wanted` semantics
        self.assertTrue(_match_value("info", ["info", "debug"]))
        self.assertFalse(_match_value("error", ["info", "debug"]))
        self.assertFalse(_match_value("info", []))

        cond = check_condition({"event": "world.heartbeat", "match": {"tags": ["heartbeat", "routine"]}})
        self.assertTrue(
            holds(cond, {"event": {"kind": "world.heartbeat", "data": {"tags": ["heartbeat", "routine", "ops"]}}})
        )
        self.assertFalse(
            holds(cond, {"event": {"kind": "world.heartbeat", "data": {"tags": ["heartbeat"]}}})
        )

    def test_08_blank_maintenance_exposes_trigger_data_matches_list_tags_and_avoids_learned_node_collision(self) -> None:
        # Prompt must instruct blank model on trigger_data scalar/list matching and required node_name
        sample_prompt = build_blank_maintenance_prompt([], [])
        self.assertIn("trigger_data", sample_prompt)
        self.assertIn("contains", sample_prompt)
        self.assertIn("node_name", sample_prompt)

        replies = [
            # Real Haiku-style pass 1: matches list `tags` directly and omits `node_name`
            json.dumps({
                "wake_verdict": "wasted",
                "target_branch": "unhandled_world",
                "action": "solidify_reflex",
                "parent": "awake_own",
                "when": {"event": "world.heartbeat", "match": {"tags": ["heartbeat", "routine"]}},
                "do": {"nothing": True},
                "about": "Ignore routine heartbeat pings",
            }),
            # Real Haiku-style pass 2: second distinct rule on same trigger_kind, also omitting `node_name`
            json.dumps({
                "wake_verdict": "wasted",
                "target_branch": "unhandled_world",
                "action": "solidify_reflex",
                "parent": "awake_own",
                "when": {"event": "world.heartbeat", "match": {"severity": "debug"}},
                "do": {"nothing": True},
                "about": "Ignore debug heartbeat pings",
            }),
        ]
        life, _ident, clock, stub = self._make_life("p5b-haiku-fix", replies=replies)

        # Episode 1 with objective trigger_data (`severity`, `level`) + `tags`
        life._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "unhandled_world"}),
            [{
                "kind": "world.heartbeat",
                "place": "ops",
                "scope": "world",
                "own": False,
                "data": {"severity": "info", "level": "routine", "tags": ["heartbeat", "routine"]},
            }],
            [],
            has_substantive_work=False,
            ended_silently=True,
        )
        res1 = life.maintenance.maintain_from_settled_episodes(chat=MAIN)
        self.assertTrue(res1["solidified"], f"expected solidification to succeed, got {res1}")
        self.assertNotEqual(res1["node_name"], "learned_node")
        self.assertTrue(res1["node_name"].startswith("reflex_world_heartbeat"), res1["node_name"])
        self.assertTrue(res1["commit_sha"])
        self.assertIsNotNone(life.tree.node(res1["node_name"]))
        self.assertIsNone(life.tree.node("learned_node"))

        # Verify `settled_summary` exposed `trigger_data` (`severity`/`level`) to the blank model
        prompt1 = "\n".join(str(m.get("content") or "") for m in stub.calls[0])
        self.assertIn("trigger_data", prompt1)
        self.assertIn('"severity": "info"', prompt1)
        self.assertIn('"level": "routine"', prompt1)

        # Episode 2 on same trigger_kind with different `severity` -> fallback name must not collide
        clock.advance(10.0)
        life._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "unhandled_world"}),
            [{
                "kind": "world.heartbeat",
                "place": "ops",
                "scope": "world",
                "own": False,
                "data": {"severity": "debug", "tags": ["heartbeat", "debug"]},
            }],
            [],
            has_substantive_work=False,
            ended_silently=True,
        )
        res2 = life.maintenance.maintain_from_settled_episodes(chat=MAIN)
        self.assertTrue(res2["solidified"], f"second omitted-name solidification failed: {res2}")
        self.assertNotEqual(res2["node_name"], "learned_node")
        self.assertNotEqual(res2["node_name"], res1["node_name"])
        self.assertTrue(res2["node_name"].startswith("reflex_world_heartbeat"), res2["node_name"])
        self.assertIsNotNone(life.tree.node(res2["node_name"]))

    # ── 7. Overnight maintenance zero-spin regressions (ACP AgentChoice + memory_consolidation) ──

    def test_09_acp_agent_choice_blank_maintenance_advances_cursor_updates_verdicts_and_stops_spinning(self) -> None:
        clock = _FakeClock()
        ident = Identity("p5b-acp-nospin")
        ident.set_setting("daily_budget", 0.0)
        acp_choice = AgentChoice({"model": "antigravity", "agent": "acp:antigravity"})
        acp_close_calls = 0
        orig_acp_close = acp_choice.close

        def _track_acp_close():
            nonlocal acp_close_calls
            acp_close_calls += 1
            return orig_acp_close()

        acp_choice.close = _track_acp_close  # type: ignore[method-assign]
        life = Life(
            ident,
            model=lambda *_a, **_k: acp_choice,
            clock=clock,
            orient_on_start=False,
        )
        life.start()
        life.paused = False
        self._closables.append(life)

        w_probe_before = life.tree.dynamics.ensure_node("cognitive_world_probe", now=clock()).slow_weight
        w_unhandled_before = life.tree.dynamics.ensure_node("unhandled_world", now=clock()).slow_weight

        # Record 1 substantive episode + 1 silent noise episode
        life._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "cognitive_world_probe"}),
            [{"kind": "world.changed", "place": "repo", "scope": "world", "own": False, "data": {"topic": "diff"}}],
            [{"event": "action", "verb": "edit_file"}],
            has_substantive_work=True,
            ended_silently=False,
        )
        clock.advance(5.0)
        life._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "unhandled_world"}),
            [{"kind": "world.heartbeat", "place": "ops", "scope": "world", "own": False, "data": {"level": "routine"}}],
            [],
            has_substantive_work=False,
            ended_silently=True,
        )
        self.assertEqual(life._view(chat=MAIN, now=clock())["facts"]["settled_unmaintained_episodes"], 2)

        # Advance 305s and tick with no ACP blank_complete hook installed: must NOT raise ValueError
        # from AgentChoice.complete(), must advance cursor and deterministically update verdicts.
        clock.advance(305.0)
        life.held.clear()
        with mock.patch("harness.sdk.first", return_value=None):
            life._tick()

        st1 = life.state_snapshot(MAIN)["maintenance"]
        self.assertEqual(st1["blank_maintenance_runs"], 1)
        self.assertGreaterEqual(st1["last_blank_episode_id"], 2)
        self.assertEqual(st1["settled_unmaintained_episodes"], 0)
        self.assertEqual(st1["valuable_wakes"], 1)
        self.assertEqual(st1["wasted_wakes"], 1)
        # Both wakes settle with no consequence: each pays c(lambda) once (r_k = y_k - c(lambda)).
        self.assertLess(life.tree.dynamics.state_of("cognitive_world_probe").slow_weight, w_probe_before)
        self.assertLess(life.tree.dynamics.state_of("unhandled_world").slow_weight, w_unhandled_before)
        self.assertEqual(acp_close_calls, 0, "Shared MAIN model handle must never be closed by blank maintenance")

        # Advance another 305s and tick again: blank_maintenance_runs MUST NOT spin!
        clock.advance(305.0)
        life.held.clear()
        life._tick()
        st2 = life.state_snapshot(MAIN)["maintenance"]
        self.assertEqual(st2["blank_maintenance_runs"], 1)
        self.assertEqual(st2["settled_unmaintained_episodes"], 0)

        # Verify borrowed shared MAIN API model handle is also never closed on normal blank runs
        life_api, _ident_api, clock_api, stub_api = self._make_life(
            "p5b-borrowed-handle",
            replies=[json.dumps({"wake_verdict": "valuable", "action": "none", "reason": "ok"})],
        )
        api_close_calls = 0

        def _track_api_close():
            nonlocal api_close_calls
            api_close_calls += 1

        stub_api.close = _track_api_close  # type: ignore[method-assign]
        life_api._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "cognitive_world_probe"}),
            [{"kind": "world.changed", "place": "repo", "scope": "world", "own": False, "data": {"topic": "x"}}],
            [{"event": "action", "verb": "edit_file"}],
            has_substantive_work=True,
            ended_silently=False,
        )
        clock_api.advance(305.0)
        life_api.paused = False
        life_api.held.clear()
        life_api._tick()
        self.assertEqual(len(stub_api.calls), 1)
        self.assertEqual(api_close_calls, 0, "Borrowed MAIN ChatModel must not be closed in _invoke_blank_model")

        # Verify ACP identity with explicit review_model uses the API review_model for blank maintenance
        review_stub = _ScriptedBlankModel([
            json.dumps({"wake_verdict": "valuable", "target_branch": "cognitive_world_probe", "action": "none", "reason": "via_review_model"})
        ])
        life.review_model = lambda: review_stub
        life._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "cognitive_world_probe"}),
            [{"kind": "world.changed", "place": "repo", "scope": "world", "own": False, "data": {"topic": "review"}}],
            [{"event": "action", "verb": "edit_file"}],
            has_substantive_work=True,
            ended_silently=False,
        )
        clock.advance(305.0)
        life.held.clear()
        life._tick()
        self.assertEqual(len(review_stub.calls), 1)
        self.assertEqual(life.state_snapshot(MAIN)["maintenance"]["valuable_wakes"], 2)

    def test_10_memory_consolidation_clears_unconsolidated_turns_and_stops_spinning(self) -> None:
        life, _ident, clock, _stub = self._make_life(
            "p5b-mem-nospin",
            replies=[json.dumps({"wake_verdict": "valuable", "action": "none", "reason": "ok"})],
        )
        life.paused = False

        # Record a settled episode (providing objective chat_quiet_seconds after quiet_review drains)
        # and persist 3 unconsolidated turns in learning-state.json.
        life._record_settled_turn_episode(
            MAIN,
            SimpleNamespace(data={"node": "cognitive_world_probe"}),
            [{"kind": "world.changed", "place": "repo", "scope": "world", "own": False, "data": {"topic": "m"}}],
            [{"event": "action", "verb": "edit_file"}],
            has_substantive_work=True,
            ended_silently=False,
        )
        with life.learning._lock:
            life.learning.state["unconsolidated_turns"] = 3
            life.learning._save()
        self.assertEqual(life._view(chat=MAIN, now=clock())["facts"]["unconsolidated_turns"], 3)

        # Advance past chat_quiet_seconds >= 300 -> memory_consolidation fires builtin.update_memory once
        clock.advance(305.0)
        self.assertGreaterEqual(life._view(chat=MAIN, now=clock())["facts"]["chat_quiet_seconds"], 300.0)
        life.held.clear()
        life._tick()

        self.assertEqual(int(life.learning.state.get("unconsolidated_turns") or 0), 0)
        self.assertEqual(life._view(chat=MAIN, now=clock())["facts"]["unconsolidated_turns"], 0)
        uses_after_first = int((life.tree.node("memory_consolidation") or {}).get("uses") or 0)
        self.assertEqual(uses_after_first, 1)

        # Advance another 305s -> memory_consolidation MUST NOT re-trigger
        clock.advance(305.0)
        life.held.clear()
        life._tick()
        uses_after_second = int((life.tree.node("memory_consolidation") or {}).get("uses") or 0)
        self.assertEqual(uses_after_second, 1)


if __name__ == "__main__":
    unittest.main()
