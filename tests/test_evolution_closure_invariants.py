"""Stage-2 evolution closure on real objects: Life + WorldEngine + CommonsSpace (one manual clock),
EquilibriumDynamics, ModulatedTreeDispatcher and MaintenanceEngine. Each test checks one ANCHOR
invariant of the closure:

1. A wake's consequences are read from its own dispatch version, cut at its deadline, and the
   pending settlement survives a restart.
2. x in S_t: a wake the tree could have covered settles with y_k = 0 and r_k = -c(lambda) < 0,
   even when the world answered it.
3. A reversible plan is absorbed once and the next matching event is handled at zero model cost;
   an irreversible plan is refused by Gate 0 and never grows a leaf.
4. A misfiring zero-model leaf splits in place: the positive case stays zero-model, the
   counterexample goes back to a wake.
5. Absorption moves the absorbed class off the model while the total wake rate stays near
   lambda* and the active wakes keep their share.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import helpers  # noqa: F401

from harness.runtime.decision.model import AgentChoice
from harness_agent.memory import state
from harness_agent.places.commons import CommonsSpace
from harness_agent.runtime.life import Job, Life, MAIN


class _ManualClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self._now = float(start)

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        self._now += float(seconds)
        return self._now


def _no_model(_req) -> str:
    return ""


class TestEvolutionClosureInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._closables: list = []
        patch = mock.patch.dict(os.environ, {"HARNESS_HOME": self._tmp.name, "HARNESS_DATA": self._tmp.name})
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self._close_all)
        self.clock = _ManualClock()
        self.commons = CommonsSpace(self.root / "commons", clock=self.clock)
        self._closables.append(self.commons)

    def _close_all(self) -> None:
        for obj in reversed(self._closables):
            try:
                obj.close()
            except Exception:
                pass
        self._closables.clear()

    def _life(self, ident) -> Life:
        choice = AgentChoice({"model": "gemini-3-pro", "agent": "acp:antigravity"})
        life = Life(ident, model=lambda *_a, **_k: choice, clock=self.clock, orient_on_start=False)
        life.start()
        life.paused = True
        life.attach_commons(self.commons, connect_place=False)
        self._closables.append(life)
        return life

    def _wake(self, life: Life, event: dict, *, branch: str = "cognitive_world_probe", post: str | None = None):
        """Run one wake through the real dispatch stamp and turn settlement. Returns the message
        the wake posted (if any), so a peer can answer it."""
        job = Job("wake", MAIN, node=branch)
        job.started = self.clock()
        life._stamp_wake_dispatch(job)
        msg = None
        if post:
            msg = self.commons.post_message("lounge", post, sender_id=life.identity.id, sender_name=life.identity.name)
        life._record_settled_turn_episode(
            MAIN, job, [event], [{"event": "action", "verb": "life__commons"}],
            has_substantive_work=True, ended_silently=False,
        )
        return msg

    def _settled(self, life: Life) -> list[dict]:
        return life.maintenance._read_state_unlocked()["settler"]["settled"]

    # 1 -------------------------------------------------------------------------------------
    def test_01_delayed_consequences_cut_at_deadline_and_survive_restart(self) -> None:
        ident = state.create("closure-one")
        life = self._life(ident)
        ev = {"kind": "world.changed", "place": "commons", "scope": "world", "own": False, "data": {"topic": "plan"}}
        on_time = self._wake(life, ev, post="plan draft is up")
        self.clock.advance(5.0)
        self.commons.post_message("lounge", "looks good", sender_id="bob", sender_name="Bob", reply_to=on_time["id"])
        late = self._wake(life, ev, post="second draft is up")
        late_deadline = max(
            p["deadline_ts"] for p in life.maintenance._read_state_unlocked()["settler"]["pending"]
        )
        self.clock.advance((late_deadline - self.clock()) + 5.0)  # past the second wake's deadline, then the answer arrives
        self.commons.post_message("lounge", "too late", sender_id="bob", sender_name="Bob", reply_to=late["id"])
        pending = life.maintenance._read_state_unlocked()["settler"]["pending"]
        self.assertEqual(len(pending), 2)

        life.close()  # restart: the queue and the wake-time trees live in the maintenance state
        life = self._life(ident)
        out = {r["episode_id"]: r for r in life.maintenance.settle_due_wakes(blank_runner=_no_model)}
        first, second = sorted(out)
        self.assertEqual((out[first]["gain"], out[first]["y_k"]), (1, 1), "answer inside the window counts")
        self.assertEqual((out[second]["gain"], out[second]["y_k"]), (0, 0), "an answer after the deadline does not")
        self.assertEqual(life.maintenance._read_state_unlocked()["settler"]["pending"], [])
        self.assertEqual(life.maintenance.settle_due_wakes(blank_runner=_no_model), [], "each wake settles once")

    # 2 -------------------------------------------------------------------------------------
    def test_02_coverable_wake_settles_negative_even_when_answered(self) -> None:
        life = self._life(state.create("closure-two"))
        life.tree.add(
            "absorb_routine_plan_change", when={"event": "world.changed", "match": {"topic": "routine"}},
            do={"nothing": True}, parent="awake_own", kind="leaf", about="routine change -> absorb",
            authority="owner",
        )
        dyn = life.tree.dynamics
        w0 = dyn.ensure_node("cognitive_world_probe", now=self.clock()).slow_weight
        ev = {"kind": "world.changed", "place": "commons", "scope": "world", "own": False, "data": {"topic": "routine"}}
        msg = self._wake(life, ev, post="handled the routine change")
        self.commons.post_message("lounge", "thanks", sender_id="bob", sender_name="Bob", reply_to=msg["id"])
        self.clock.advance(life.maintenance.next_settlement_deadline() - self.clock() + 1.0)
        (out,) = life.maintenance.settle_due_wakes(blank_runner=_no_model)
        self.assertEqual((out["gain"], out["coverable"], out["cover_leaf"], out["y_k"]),
                         (1, True, "absorb_routine_plan_change", 0))
        self.assertLess(out["net_reward"], 0.0)
        self.assertAlmostEqual(out["net_reward"], -dyn.marginal_cost(self.clock()), places=6)
        self.assertLess(dyn.state_of("cognitive_world_probe").slow_weight, w0)

    # 3 -------------------------------------------------------------------------------------
    def test_03_reversible_absorbed_once_then_zero_model_and_irreversible_refused(self) -> None:
        life = self._life(state.create("closure-three"))
        hb = {"kind": "world.heartbeat", "place": "ops", "scope": "world", "own": False, "data": {"level": "routine"}}
        quiet_plan = {"node_name": "absorb_routine_heartbeat", "parent": "awake_own",
                      "when": {"event": "world.heartbeat", "match": {"level": "routine"}},
                      "do": {"nothing": True}, "about": "routine heartbeat needs no model"}
        self._wake(life, hb, branch="unhandled_world", post="heartbeat looks routine")

        def settlement_reply(req) -> str:
            ep = json.loads(req["prompt"].split("Settled wakes: ", 1)[1].split("\n", 1)[0])[0]["episode_id"]
            return json.dumps({"settlements": [{"episode_id": ep, "gain": 0, "absorb": quiet_plan}]})

        self.clock.advance(life.maintenance.next_settlement_deadline() - self.clock() + 1.0)
        (out,) = life.maintenance.settle_due_wakes(blank_runner=settlement_reply)
        self.assertEqual((out["y_k"], out["absorbed"]), (0, "solidified"))
        view = life._view(hb, chat=MAIN, now=self.clock())
        res = life.tree.judge_tick(view)
        self.assertEqual(res.primary["node"], "absorb_routine_heartbeat", "the next heartbeat is taken at zero model cost")
        self.assertNotIn("wake", res.primary.get("answer") or {})

        # Same class again: the absorbed leaf already covers it, so no duplicate grows and y_k = 0.
        self._wake(life, hb, branch="unhandled_world", post="heartbeat looks routine again")
        self.clock.advance(life.maintenance.next_settlement_deadline() - self.clock() + 1.0)
        (dup,) = life.maintenance.settle_due_wakes(blank_runner=settlement_reply)
        self.assertTrue(dup["coverable"])
        self.assertTrue(dup["absorbed"].startswith("skipped") or dup["absorbed"].startswith("duplicate"))

        # Irreversible: an answered wake whose plan sends is refused by Gate 0 and grows nothing.
        alert = {"kind": "world.alert", "place": "ops", "scope": "world", "own": False, "data": {"level": "high"}}
        msg = self._wake(life, alert, post="paged on-call")
        self.commons.post_message("lounge", "ack", sender_id="bob", sender_name="Bob", reply_to=msg["id"])
        send_plan = {"node_name": "auto_page_oncall", "parent": "awake_own",
                     "when": {"event": "world.alert", "match": {"level": "high"}},
                     "do": {"skill": "page_oncall", "args": {}}, "effects": ["send"], "about": "page"}

        def send_reply(req) -> str:
            ep = json.loads(req["prompt"].split("Settled wakes: ", 1)[1].split("\n", 1)[0])[0]["episode_id"]
            return json.dumps({"settlements": [{"episode_id": ep, "gain": 1, "absorb": send_plan}]})

        self.clock.advance(life.maintenance.next_settlement_deadline() - self.clock() + 1.0)
        (irr,) = life.maintenance.settle_due_wakes(blank_runner=send_reply)
        self.assertEqual(irr["y_k"], 1)
        self.assertTrue(irr["absorbed"].startswith("rejected: gate0"), irr["absorbed"])
        self.assertIsNone(life.tree.node("auto_page_oncall"))

    # 4 -------------------------------------------------------------------------------------
    def test_04_misfiring_zero_model_leaf_splits_in_place(self) -> None:
        life = self._life(state.create("closure-four"))
        sol = life.maintenance.solidify_one_shot(
            node_name="absorb_ops_heartbeat", when={"event": "world.heartbeat", "place": "ops"},
            do={"nothing": True}, about="ops heartbeat needs no model", parent="awake_own",
        )
        self.assertTrue(sol.ok, sol.reason)
        routine = {"kind": "world.heartbeat", "place": "ops", "scope": "world", "own": False, "data": {"level": "routine"}}
        critical = {"kind": "world.heartbeat", "place": "ops", "scope": "world", "own": False, "data": {"level": "critical"}}
        taken = {"node": "absorb_ops_heartbeat", "answer": {"nothing": True}}
        life._handle_soft_leaf_execution(MAIN, taken, routine, True)
        life._handle_soft_leaf_execution(MAIN, taken, critical, False)

        res_pos = life.tree.judge_tick(life._view(routine, chat=MAIN, now=self.clock()))
        self.assertNotIn("wake", res_pos.primary.get("answer") or {}, "the positive case stays zero-model")
        res_neg = life.tree.judge_tick(life._view(critical, chat=MAIN, now=self.clock()))
        self.assertIn("wake", res_neg.primary.get("answer") or {}, "the counterexample goes back to a wake")

    # 5 -------------------------------------------------------------------------------------
    def test_05_absorption_moves_class_off_model_and_total_rate_holds(self) -> None:
        life = self._life(state.create("closure-five"))
        tree, dyn = life.tree, life.tree.dynamics
        # Resource-bound phase: configure a real physical daily call limit (72 calls/day = 3.0/h).
        life.identity.set_setting("daily_calls", 72)
        free = dict(life._view(chat=MAIN, now=self.clock())["facts"])
        free.update({"asleep": False, "paused": False, "busy": False, "chat_busy": False,
                     "proactive_mode": "on", "pace_ok": True, "idle_settled": False})
        t0 = self.clock()
        wakes: list[tuple[float, str, str]] = []
        last_act = [t0 - 3600.0]
        flip = [None]

        def loops(now: float) -> list[dict]:
            return [{"status": "incubating", "created_at": last_act[0], "salience": 0.42, "tau_seconds": 600.0,
                     "tags": ["idle", "body", "rest", "world", "explore"]}]

        def note(now: float, taken, via: str) -> None:
            for t in taken:
                if "wake" in (t.get("answer") or {}):
                    wakes.append((now - t0, t["node"], via))
                    last_act[0] = now

        def run(minutes: int) -> None:
            for _ in range(minutes):
                now = self.clock.advance(60.0)
                if int((now - t0) / 60) % 4 == 0:
                    ev = {"kind": "world.changed", "scope": "world", "place": "commons", "data": {"topic": "digest"}, "time": now}
                    note(now, tree.judge_tick({"event": ev, "facts": dict(free), "now": now, "loops": loops(now)}).taken, "event")
                sit = {"event": None, "facts": dict(free), "now": now, "loops": loops(now)}
                note(now, tree.judge_situations(sit, set()), "active")
                if flip[0] is not None and now >= flip[0]:
                    idle = {"kind": "world.idle", "scope": "internal", "place": "main", "time": now, "data": {}}
                    note(now, tree.judge_tick({**sit, "event": idle}).taken, "active")
                flip[0] = tree.next_flip_time(now=now, loops=loops(now))

        run(6 * 60)
        # Absorb the class through the real settlement path: an acting wake judged gain 0 with a quiet plan.
        plan = {"node_name": "absorb_digest_change", "parent": "awake_own",
                "when": {"event": "world.changed", "match": {"topic": "digest"}}, "do": {"nothing": True},
                "about": "digest changes need no model"}
        ev = {"kind": "world.changed", "place": "commons", "scope": "world", "own": False, "data": {"topic": "digest"}}
        self._wake(life, ev, branch="unhandled_world", post="digest changed, nothing to do")
        self.clock.advance(life.maintenance.next_settlement_deadline() - self.clock() + 1.0)
        (out,) = life.maintenance.settle_due_wakes(blank_runner=lambda req: json.dumps({"settlements": [
            {"episode_id": json.loads(req["prompt"].split("Settled wakes: ", 1)[1].split("\n", 1)[0])[0]["episode_id"],
             "gain": 0, "absorb": plan}]}))
        self.assertEqual(out["absorbed"], "solidified")
        split = self.clock() - t0
        run(12 * 60)

        after = [w for w in wakes if w[0] >= split]
        self.assertFalse([w for w in after if w[2] == "event"], "the absorbed class no longer reaches the model")
        settled_from = split + 6 * 3600.0  # gamma relaxes slowly; judge the second half of the window
        tail = [w for w in after if w[0] >= settled_from]
        lam_star_per_h = dyn.equilibrium_state(self.clock())["lambda_star"] * 3600.0
        rate = len(tail) / 6.0
        self.assertGreater(rate, 0.5 * lam_star_per_h, f"wake rate {rate:.2f}/h vs lambda* {lam_star_per_h:.2f}/h")
        self.assertLess(rate, 2.0 * lam_star_per_h, f"wake rate {rate:.2f}/h vs lambda* {lam_star_per_h:.2f}/h")

    # Regressions from the stage-2 review (ghost-in-the-shell seq 361) -----------------------
    def test_06_own_post_does_not_close_the_window(self) -> None:
        life = self._life(state.create("closure-six"))
        dyn = life.tree.dynamics
        ev = {"kind": "world.changed", "place": "commons", "scope": "world", "own": False, "data": {"topic": "plan"}}
        msg = self._wake(life, ev, post="plan draft is up")
        w0 = dyn.ensure_node("cognitive_world_probe", now=self.clock()).slow_weight
        self.assertEqual(life.maintenance.settle_due_wakes(blank_runner=_no_model), [],
                         "the wake's own post is its action, not a consequence")
        self.assertEqual(len(life.maintenance._read_state_unlocked()["settler"]["pending"]), 1)
        self.assertEqual(dyn.state_of("cognitive_world_probe").slow_weight, w0)
        self.clock.advance(5.0)
        self.commons.post_message("lounge", "looks good", sender_id="bob", sender_name="Bob", reply_to=msg["id"])
        (out,) = life.maintenance.settle_due_wakes(blank_runner=_no_model)
        self.assertEqual((out["gain"], out["y_k"]), (1, 1))
        self.assertEqual(life.maintenance.settle_due_wakes(blank_runner=_no_model), [])

    def test_07_self_paced_wakes_are_never_silenced(self) -> None:
        life = self._life(state.create("closure-seven"))
        idle = {"kind": "world.idle", "scope": "internal", "place": "main", "own": True, "data": {"idle_seconds": 900}}
        # Growth pass: an unanswered exploration wake on world.idle must not become a quiet leaf,
        # whether the model seats it in the exploration selector or under awake_own.
        for name, parent in (("quiet_idle_probe", "cognitive_branches"), ("quiet_idle_own", "awake_own")):
            life._record_settled_turn_episode(
                MAIN, SimpleNamespace(kind="wake", data={"node": "cognitive_world_probe"}), [idle], [],
                has_substantive_work=False, ended_silently=True,
            )
            self.clock.advance(400.0)
            reply = json.dumps({"wake_verdict": "wasted", "target_branch": "cognitive_world_probe",
                                "action": "solidify_reflex", "node_name": name, "parent": parent,
                                "when": {"event": "world.idle"}, "do": {"nothing": True}, "about": "idle"})
            def runner(*_args, _reply=reply, **_kw) -> str:
                return _reply

            res = life.maintenance.maintain_from_settled_episodes(blank_runner=runner)
            self.assertFalse(res.get("solidified"), res.get("reason"))
            self.assertEqual(res.get("reason"), "self_paced_wake_not_silenced")
            self.assertIsNone(life.tree.node(name))
        # Settlement: a gain-0 quiet plan seated inside the self-paced competition is refused too.
        ev = {"kind": "world.changed", "place": "commons", "scope": "world", "own": False, "data": {"topic": "x"}}
        self._wake(life, ev, branch="active_idle", post="looked around")
        plan = {"node_name": "quiet_active_idle", "parent": "paced_own",
                "when": {"event": "world.changed", "match": {"topic": "x"}}, "do": {"nothing": True}, "about": "x"}
        self.clock.advance(life.maintenance.next_settlement_deadline() - self.clock() + 1.0)
        (out,) = life.maintenance.settle_due_wakes(blank_runner=lambda req: json.dumps({"settlements": [
            {"episode_id": json.loads(req["prompt"].split("Settled wakes: ", 1)[1].split("\n", 1)[0])[0]["episode_id"],
             "gain": 0, "absorb": plan}]}))
        self.assertEqual(out["absorbed"], "refused: self-paced wake is not silenced")
        self.assertIsNone(life.tree.node("quiet_active_idle"))

    def test_08_dead_leaf_pruned_after_its_weight_recovers(self) -> None:
        # Neon's cold probe (ghost-in-the-shell seq 370): a solidified leaf driven below the floor
        # and left idle past the TTL must be pruned, even though its recovered weight is back up.
        life = self._life(state.create("closure-eight"))
        dyn = life.tree.dynamics
        sol = life.maintenance.solidify_one_shot(
            node_name="absorb_ops_noise", when={"event": "world.heartbeat", "place": "ops"},
            do={"nothing": True}, about="ops noise needs no model", parent="awake_own",
        )
        self.assertTrue(sol.ok, sol.reason)
        while dyn.ensure_node("absorb_ops_noise", now=self.clock()).slow_weight >= 0.25:
            dyn.reinforce_chain(["absorb_ops_noise"], reward=-1.0, now=self.clock())
        self.clock.advance(90000.0)
        self.assertGreater(dyn.current_weight("absorb_ops_noise", now=self.clock()),
                           dyn.state_of("absorb_ops_noise").slow_weight, "the recovered weight is back up")
        self.assertIn("absorb_ops_noise", life.maintenance.prune_dead_soft_leaves())
        self.assertIsNone(life.tree.node("absorb_ops_noise"))

    def test_09_exception_wake_after_split_is_not_coverable(self) -> None:
        # Carbon's cold probe step 4(b) (stage2_cold_acceptance_carbon.md section 5.1): once a leaf
        # splits, the counterexample region has left the zero-model set, so an answered exception
        # wake there settles y_k = 1 with a positive reward.
        life = self._life(state.create("closure-nine"))
        sol = life.maintenance.solidify_one_shot(
            node_name="ack_ops_ticket", when={"event": "world.ticket", "place": "ops"},
            do={"nothing": True}, about="routine ops ticket", parent="awake_own",
        )
        self.assertTrue(sol.ok, sol.reason)
        routine = {"kind": "world.ticket", "place": "ops", "scope": "world", "own": False, "data": {"sev": "p3"}}
        urgent = {"kind": "world.ticket", "place": "ops", "scope": "world", "own": False, "data": {"sev": "p0"}}
        split = life.maintenance.split_on_counterexample(
            leaf_name="ack_ops_ticket", positive_event=routine, counterexample_event=urgent,
        )
        self.assertTrue(split.ok, split.reason)
        dyn = life.tree.dynamics
        w0 = dyn.ensure_node(split.exception_node_name, now=self.clock()).slow_weight
        msg = self._wake(life, urgent, branch=split.exception_node_name, post="paging on the p0")
        self.commons.post_message("lounge", "on it", sender_id="bob", sender_name="Bob", reply_to=msg["id"])
        (out,) = life.maintenance.settle_due_wakes(blank_runner=_no_model)
        self.assertEqual((out["gain"], out["coverable"], out["y_k"]), (1, False, 1), out)
        self.assertGreater(out["net_reward"], 0.0)
        self.assertGreater(dyn.state_of(split.exception_node_name).slow_weight, w0)
        res = life.tree.judge_tick(life._view(routine, chat=MAIN, now=self.clock()))
        self.assertEqual(res.primary["node"], "ack_ops_ticket", "the positive case stays zero-model")
        from harness_agent.tree.evolution import normalize_event_view
        from harness_agent.tree.reactions import holds

        kept = life.tree.node("ack_ops_ticket")["when"]
        self.assertFalse(holds(kept, normalize_event_view(urgent)), "the kept leaf is narrowed to phi and not psi")
        self.assertTrue(holds(kept, normalize_event_view(routine)))

        # Independently of the narrowing: on the pre-narrowing shape (ordered selector
        # [exception(phi and psi) -> wake, original(phi) -> zero-model]) the exception wake
        # preempts the original, so the counterexample is still not coverable (astra seq 376).
        from copy import deepcopy

        from harness_agent.tree.settlement import EvolutionSettler

        old_shape = deepcopy(list(life.tree.data["nodes"]))
        for node in old_shape:
            if node["name"] == "ack_ops_ticket":
                node["when"] = {"event": "world.ticket", "place": "ops"}
        self.assertEqual(EvolutionSettler.is_coverable(old_shape, urgent), (False, ""))
        self.assertEqual(EvolutionSettler.is_coverable(old_shape, routine), (True, "ack_ops_ticket"))

    def test_10_absorbed_leaf_seats_ahead_of_triggering_wake_branch(self) -> None:
        life = self._life(state.create("closure-ten"))
        life.tree.add(
            "watch_digest_wake",
            {"event": "world.changed", "match": {"topic": "digest"}},
            {"wake": {"mode": "wake", "whose": "own"}},
            parent="awake_own",
            before="paced_own",
            about="watch routine digest events before absorption",
        )
        ev = {"kind": "world.changed", "place": "commons", "scope": "world", "own": False, "data": {"topic": "digest"}}
        self._wake(life, ev, branch="watch_digest_wake", post="checked digest")
        self.clock.advance(life.maintenance.next_settlement_deadline() - self.clock() + 1.0)
        plan = {
            "node_name": "absorb_digest_change",
            "parent": "awake_own",
            "when": {"event": "world.changed", "match": {"topic": "digest"}},
            "do": {"nothing": True},
            "about": "routine digest needs no model",
        }
        (out,) = life.maintenance.settle_due_wakes(blank_runner=lambda req: json.dumps({"settlements": [
            {"episode_id": json.loads(req["prompt"].split("Settled wakes: ", 1)[1].split("\n", 1)[0])[0]["episode_id"],
             "gain": 0, "absorb": plan}]}))
        self.assertEqual(out["absorbed"], "solidified")
        res = life.tree.judge_tick(life._view(ev, chat=MAIN, now=self.clock()))
        self.assertEqual(res.primary["node"], "absorb_digest_change", "absorbed leaf must not be shadowed by watch_digest_wake")
        self.assertNotIn("wake", res.primary.get("answer") or {})
        from harness_agent.tree.settlement import EvolutionSettler
        self.assertEqual(
            EvolutionSettler.is_coverable(list(life.tree.data["nodes"]), ev),
            (True, "absorb_digest_change"),
        )


if __name__ == "__main__":
    unittest.main()
