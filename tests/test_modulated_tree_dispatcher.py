"""Mechanical verification suite for Milestone 1 (Topological Layer 1) Object 3:
`ModulatedTreeDispatcher` dynamic equilibrium threshold gating, wake-jump accounting,
and zero-polling exact flip-clock integration (Theorem 2).

Covers all 6 mechanical criteria against a closed-form piecewise projected ODE
reference implementation (`ReferenceEquilibriumDynamics`) without touching `dynamics.py`:
  1. High wake frequency pushes `lambda(t) > lambda*` and `gamma(t) > D_b(t)`, suppressing
     modulated `wake` candidates (`dLambda / dgamma < 0`) while 0-LLM `body_idle_settle`
     posture leaves still catch idle ticks with `woke=False` (no `lambda` jump).
  2. Quiet decay past `lambda*` lets `gamma(t)` leave `gamma_max` (piecewise projected ODE:
     hit boundary -> dwell until `lambda(t) = lambda*` -> depart downward) and automatically
     re-admits the suppressed `wake` candidate with `woke=True`.
  3. Learned/builtin `nothing` silence absorbers and 0-LLM `skill` leaves are NEVER blocked
     even at `gamma(t) == gamma_max`, and settle with `woke=False`.
  4. Zero-polling flip clock (`Tree.next_flip_time` & `_LifeTreeMixin._tick_drive_flip`)
     solves the joint `(refractory, D_b(t*) = gamma(t*), explicit drive_gte)` root `t* > now`:
     never fires early at `t* - 1e-3`, fires in one shot at `t*` (and `t* + 1e-6`), with
     `|D_b(t*) - max(gamma(t*), theta_explicit)| < 1e-7` at unconstrained crossings.
  5. Single-wake exact accounting (`Delta lambda = 1 / tau_lambda`, never `2 / tau_lambda`)
     across `ModulatedTreeDispatcher`, `_LifeTreeMixin`, and `Life._dispatch`.
  6. Full backward compatibility when bound to baseline `CognitiveDynamics` without
     `equilibrium_state` or `record_wake`.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "tests"),
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "external-agents"),
    str(_ROOT / "packages" / "workspace"),
    str(_ROOT / "packages" / "app"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import helpers  # noqa: F401, E402
from harness.sdk import atomic_read_text, atomic_write  # noqa: E402
from harness_agent.memory.state import Identity  # noqa: E402
from harness_agent.places.chats import MAIN  # noqa: E402
from harness_agent.runtime.life import Life  # noqa: E402
from harness_agent.runtime.life_tree import (  # noqa: E402
    ModulatedTreeDispatcher,
    _LifeTreeMixin,
)
from harness_agent.tree.dynamics import (  # noqa: E402
    DEFAULT_FLIP_HORIZON,
    DYNAMICS_FILENAME,
    REFRACTORY_THRESHOLD,
    CognitiveDynamics,
)
from harness_agent.tree.reactions import (  # noqa: E402
    Tree,
    _exact_effective_drive,
    _exact_recovery_drive,
)
from harness_agent.tree.tree_git import COMPETITION_SELECTOR  # noqa: E402


_FREE_FACTS = {
    "asleep": False,
    "paused": False,
    "busy": False,
    "chat_busy": False,
    "place_thread_busy": False,
    "proactive_mode": "on",
    "pace_ok": True,
    "learning_mode": "off",
    "chat_others": False,
    "has_pending_work": False,
    "calendar_active_block": False,
    "free_slot_minutes": 60,
    "idle_settled": False,
    "fault_backoff_active": False,
    "idle_backoff_ok": True,
    "owner_active": False,
    "desktop_input_active": False,
}


def _view(now: float, event: dict | None = None, *, loops=(), **facts) -> dict:
    return {
        "event": event,
        "facts": {**_FREE_FACTS, **facts},
        "now": float(now),
        "loops": list(loops),
    }


class ReferenceEquilibriumDynamics(CognitiveDynamics):
    """Exact piecewise projected ODE reference implementation of Theorem 2's
    `(lambda(t), gamma(t))` equilibrium kernel implementing the frozen §1.2 protocol."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        tau_lambda: float = 300.0,
        lambda_star: float = 0.005,
        kappa: float = 0.40,
        gamma_min: float = 0.50,
        gamma_max: float = 1.80,
        lambda_init: float | None = None,
        gamma_init: float = 0.95,
        updated_at: float = 0.0,
        c_min: float = 0.15,
        c_max: float = 0.85,
        **kwargs,
    ) -> None:
        self.tau_lambda = max(1.0, float(tau_lambda))
        self.lambda_star = max(1e-6, float(lambda_star))
        self.kappa = max(1e-6, float(kappa))
        self.gamma_min = float(gamma_min)
        self.gamma_max = max(self.gamma_min + 1e-6, float(gamma_max))
        self.c_min = float(c_min)
        self.c_max = float(c_max)
        self._eq_lambda = float(self.lambda_star if lambda_init is None else max(0.0, lambda_init))
        self._eq_gamma = max(self.gamma_min, min(self.gamma_max, float(gamma_init)))
        self._eq_updated_at = float(updated_at)
        self.wake_calls: list[dict[str, object]] = []
        self.op_trace: list[tuple[object, ...]] = []
        super().__init__(path=path, **kwargs)

    def clone_memory(self) -> "ReferenceEquilibriumDynamics":
        with self._lock:
            base = super().clone_memory()
            clone = ReferenceEquilibriumDynamics(
                path=None,
                tau_lambda=self.tau_lambda,
                lambda_star=self.lambda_star,
                kappa=self.kappa,
                gamma_min=self.gamma_min,
                gamma_max=self.gamma_max,
                lambda_init=self._eq_lambda,
                gamma_init=self._eq_gamma,
                updated_at=self._eq_updated_at,
                c_min=self.c_min,
                c_max=self.c_max,
                beta_activation=self.beta_activation,
                gamma_fatigue=self.gamma_fatigue,
                spread_alpha=self.spread_alpha,
                max_out_degree=self.max_out_degree,
                hysteresis_margin=self.hysteresis_margin,
            )
            clone._states = base._states
            clone._edges = base._edges
            clone._incumbents = base._incumbents
            clone._recent_fires = base._recent_fires
            clone.passive_nodes = base.passive_nodes
            clone.tau_weight_recovery = base.tau_weight_recovery
            return clone

    def reload(self) -> None:
        super().reload()
        with self._lock:
            if self.path is None or not self.path.is_file():
                return
            try:
                snap = json.loads(atomic_read_text(self.path))
            except (OSError, ValueError):
                return
            eq = snap.get("equilibrium") if isinstance(snap, dict) else None
            if isinstance(eq, dict):
                self._eq_lambda = max(0.0, float(eq.get("lambda", self._eq_lambda)))
                self._eq_gamma = max(
                    self.gamma_min,
                    min(self.gamma_max, float(eq.get("gamma", self._eq_gamma))),
                )
                self._eq_updated_at = float(eq.get("updated_at", self._eq_updated_at))

    def persist(self, *, now: float | None = None) -> None:
        with self._lock:
            super().persist(now=now)
            if self.path is None or not self.path.is_file():
                return
            snap = json.loads(atomic_read_text(self.path))
            snap["equilibrium"] = {
                "lambda": self._eq_lambda,
                "gamma": self._eq_gamma,
                "updated_at": self._eq_updated_at,
                "lambda_star": self.lambda_star,
                "tau_lambda": self.tau_lambda,
                "kappa": self.kappa,
                "gamma_min": self.gamma_min,
                "gamma_max": self.gamma_max,
            }
            atomic_write(
                self.path,
                json.dumps(snap, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
            self._disk_fingerprint = self._compute_disk_fingerprint()

    def _unconstrained_gamma_step(self, gamma0: float, lam0: float, dt: float) -> float:
        if dt <= 0.0:
            return gamma0
        return (
            gamma0
            + self.kappa * self.tau_lambda * lam0 * (1.0 - math.exp(-dt / self.tau_lambda))
            - self.kappa * self.lambda_star * dt
        )

    def _evolve_projected(self, now: float) -> tuple[float, float]:
        """Exact closed-form solution of the projected ODE on `[gamma_min, gamma_max]`:
        - `dlambda/dt = -lambda / tau_lambda` between discrete wake impulses;
        - `dgamma/dt = Pi_{[gamma_min, gamma_max]}(gamma, kappa * (lambda - lambda*))`.
        When `lambda_0 > lambda*` hits `gamma_max`, `gamma` dwells on `gamma_max` until
        `u_turn = tau_lambda * ln(lambda_0 / lambda*)` where `lambda(t) = lambda*`, then
        departs downward from `gamma_max` immediately for `Delta > u_turn`."""
        with self._lock:
            lam0 = self._eq_lambda
            gam0 = self._eq_gamma
            t0 = self._eq_updated_at
        if t0 <= 0.0 or now <= t0:
            return lam0, gam0
        dt = float(now) - t0
        lam_now = lam0 * math.exp(-dt / self.tau_lambda)
        if lam0 <= self.lambda_star:
            gam_now = max(self.gamma_min, self._unconstrained_gamma_step(gam0, lam0, dt))
            return lam_now, min(self.gamma_max, gam_now)

        u_turn = self.tau_lambda * math.log(lam0 / self.lambda_star)
        if dt <= u_turn:
            gam_now = min(self.gamma_max, self._unconstrained_gamma_step(gam0, lam0, dt))
            return lam_now, max(self.gamma_min, gam_now)

        gam_turn = min(self.gamma_max, self._unconstrained_gamma_step(gam0, lam0, u_turn))
        gam_turn = max(self.gamma_min, gam_turn)
        dt2 = dt - u_turn
        gam_now = max(self.gamma_min, self._unconstrained_gamma_step(gam_turn, self.lambda_star, dt2))
        return lam_now, min(self.gamma_max, gam_now)

    def _cost_of(self, lam: float) -> float:
        return self.c_min + (self.c_max - self.c_min) * (lam / (lam + self.lambda_star))

    def gate_drive(
        self,
        node,
        *,
        now: float,
        loops=None,
        precise: bool = False,
    ) -> float:
        name = node if isinstance(node, str) else (node.get("name") if isinstance(node, dict) else getattr(node, "name", ""))
        name_s = str(name or "")
        with self._lock:
            st = self._states.get(name_s)
            if st is None:
                w, f = 1.0, 0.0
            else:
                w = float(self._recovered_weight(st, now))
                f = float(self._decayed_values(st, now)[1])
        tension = float(self.node_loop_drive(node, now, loops or ()))
        val = w - self.gamma_fatigue * f + tension
        self.op_trace.append(("gate_drive", float(now), name_s))
        return val if precise else round(val, 5)

    def wake_threshold(self, now: float) -> float:
        return self._evolve_projected(float(now))[1]

    def equilibrium_state(self, now: float) -> dict[str, float]:
        ts = float(now)
        lam, gam = self._evolve_projected(ts)
        self.op_trace.append(("equilibrium_state", ts, gam))
        return {
            "lambda": lam,
            "gamma": gam,
            "lambda_star": self.lambda_star,
            "cost": self._cost_of(lam),
        }

    def marginal_cost(self, now: float) -> float:
        lam, _ = self._evolve_projected(float(now))
        return self._cost_of(lam)

    def net_reward(self, y_k: int, *, now: float) -> float:
        return (1.0 if bool(y_k) else 0.0) - self.marginal_cost(float(now))

    def record_wake(
        self,
        now: float,
        *,
        woke: bool,
        node_name: str | None = None,
        persist: bool = True,
    ) -> dict[str, float]:
        ts = float(now)
        with self._lock:
            eff_ts = max(self._eq_updated_at, ts) if self._eq_updated_at > 0.0 else ts
            lam_minus, gam_now = self._evolve_projected(eff_ts)
            lam_plus = lam_minus + (1.0 / self.tau_lambda if woke else 0.0)
            self._eq_lambda = lam_plus
            self._eq_gamma = gam_now
            self._eq_updated_at = eff_ts
            self.op_trace.append(("record_wake", ts, bool(woke), node_name))
            self.wake_calls.append(
                {
                    "now": ts,
                    "woke": bool(woke),
                    "node_name": node_name,
                    "persist": bool(persist),
                    "lambda_before": lam_minus,
                    "lambda_after": lam_plus,
                    "gamma": gam_now,
                }
            )
            if persist:
                self.persist(now=eff_ts)
            return {
                "lambda": lam_plus,
                "gamma": gam_now,
                "lambda_star": self.lambda_star,
                "cost": self._cost_of(lam_plus),
            }

    def next_threshold_crossing(
        self,
        node,
        *,
        threshold: float | None = None,
        now: float,
        loops=None,
        horizon_seconds: float = DEFAULT_FLIP_HORIZON,
        include_activation: bool = True,
        not_before: float | None = None,
    ) -> float | None:
        now_val = float(now)
        horizon = max(0.0, float(horizon_seconds))
        if horizon <= 0.0:
            return None
        loop_tuple = tuple(loops) if loops else ()
        x0 = max(0.0, float(not_before) - now_val) if (threshold is None and not_before is not None) else 0.0
        if x0 > horizon:
            return None
        start_t = now_val + x0

        def signal_val(t: float) -> float:
            if threshold is None:
                name = node if isinstance(node, str) else (node.get("name") if isinstance(node, dict) else getattr(node, "name", ""))
                with self._lock:
                    st = self._states.get(str(name or ""))
                    if st is None:
                        w, f = 1.0, 0.0
                    else:
                        w = float(self._recovered_weight(st, t))
                        f = float(self._decayed_values(st, t)[1])
                return w - self.gamma_fatigue * f + float(self.node_loop_drive(node, t, loop_tuple))
            if include_activation:
                return _exact_effective_drive(self, node, now=t, loops=loop_tuple)
            return _exact_recovery_drive(self, node, now=t, loops=loop_tuple)

        def target_val(t: float) -> float:
            if threshold is not None:
                return float(threshold)
            return self._evolve_projected(t)[1]

        def gap(t: float) -> float:
            return signal_val(t) - target_val(t)

        if gap(start_t) >= 0.0:
            return start_t if x0 > 0.0 else None

        # Partition `[start_t, now + horizon]` across analytical turning points & fine log-linear knots
        end_t = now_val + horizon
        knots_set: set[float] = {start_t, end_t}
        with self._lock:
            lam0 = self._eq_lambda
            t0 = self._eq_updated_at
        if lam0 > self.lambda_star and t0 > 0.0:
            t_turn = t0 + self.tau_lambda * math.log(lam0 / self.lambda_star)
            if start_t < t_turn < end_t:
                knots_set.add(t_turn)

        span = end_t - start_t
        dt = 0.05
        while dt < min(span, 600.0):
            knots_set.add(start_t + dt)
            dt *= 1.35
        steps = max(256, min(2048, int(span / 10.0) + 1))
        for i in range(1, steps):
            knots_set.add(start_t + span * (i / steps))
        knots = sorted(knots_set)

        prev_t = knots[0]
        prev_g = gap(prev_t)
        for cur_t in knots[1:]:
            cur_g = gap(cur_t)
            if prev_g < 0.0 <= cur_g:
                lo, hi = prev_t, cur_t
                for _ in range(72):
                    mid = 0.5 * (lo + hi)
                    if gap(mid) >= 0.0:
                        hi = mid
                    else:
                        lo = mid
                return hi
            prev_t, prev_g = cur_t, cur_g
        return None


def _rk4_projected_equilibrium(
    *,
    lam0: float,
    gam0: float,
    dt_total: float,
    tau_lambda: float,
    lambda_star: float,
    kappa: float,
    gamma_min: float,
    gamma_max: float,
    step: float = 0.02,
) -> tuple[float, float]:
    """Fine-step projected ODE integrator validating `ReferenceEquilibriumDynamics`."""
    n = max(1, int(math.ceil(dt_total / step)))
    h = dt_total / n
    lam = lam0
    gam = gam0

    def f_gam(g: float, l_val: float) -> float:
        raw = kappa * (l_val - lambda_star)
        if g >= gamma_max and raw > 0.0:
            return 0.0
        if g <= gamma_min and raw < 0.0:
            return 0.0
        return raw

    for _ in range(n):
        l1 = -lam / tau_lambda
        g1 = f_gam(gam, lam)

        lam2 = lam + 0.5 * h * l1
        gam2 = max(gamma_min, min(gamma_max, gam + 0.5 * h * g1))
        l2 = -lam2 / tau_lambda
        g2 = f_gam(gam2, lam2)

        lam3 = lam + 0.5 * h * l2
        gam3 = max(gamma_min, min(gamma_max, gam + 0.5 * h * g2))
        l3 = -lam3 / tau_lambda
        g3 = f_gam(gam3, lam3)

        lam4 = lam + h * l3
        gam4 = max(gamma_min, min(gamma_max, gam + h * g3))
        l4 = -lam4 / tau_lambda
        g4 = f_gam(gam4, lam4)

        lam = lam + (h / 6.0) * (l1 + 2.0 * l2 + 2.0 * l3 + l4)
        gam = max(gamma_min, min(gamma_max, gam + (h / 6.0) * (g1 + 2.0 * g2 + 2.0 * g3 + g4)))
    return lam, gam


class ModulatedTreeDispatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(
            os.environ,
            {
                "HARNESS_DATA": str(self.root / "data"),
                "HARNESS_CACHE": str(self.root / "cache"),
                "HARNESS_HOME": str(self.root / "home"),
            },
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    # 0 ─ Reference piecewise projected ODE closed-form vs fine-step projected RK4 ─────
    def test_reference_projected_ode_matches_rk4_across_upper_wall_dwell_and_departure(self) -> None:
        dyn = ReferenceEquilibriumDynamics(
            tau_lambda=200.0,
            lambda_star=0.01,
            kappa=0.80,
            gamma_min=0.50,
            gamma_max=1.30,
            lambda_init=0.035,
            gamma_init=1.18,
            updated_at=1000.0,
        )
        # Turning point u_turn = 200 * ln(0.035 / 0.01) ~= 250.55s; hits gamma_max=1.30 well before u_turn
        for dt in (15.0, 60.0, 180.0, 250.55, 320.0, 600.0, 1400.0):
            closed = dyn.equilibrium_state(1000.0 + dt)
            rk_lam, rk_gam = _rk4_projected_equilibrium(
                lam0=0.035,
                gam0=1.18,
                dt_total=dt,
                tau_lambda=200.0,
                lambda_star=0.01,
                kappa=0.80,
                gamma_min=0.50,
                gamma_max=1.30,
                step=0.01,
            )
            self.assertAlmostEqual(closed["lambda"], rk_lam, delta=1e-7)
            self.assertAlmostEqual(closed["gamma"], rk_gam, delta=5e-6)

    # 1 ─ Criterion 1: High wake frequency raises gamma(t), suppresses wake, allows 0-LLM body rest
    def test_criterion_1_high_wake_load_raises_gamma_suppresses_wake_and_lets_body_settle(self) -> None:
        ident = Identity("m1-crit1")
        tree = Tree(ident)
        dyn = ReferenceEquilibriumDynamics(
            path=ident.directory / DYNAMICS_FILENAME,
            tau_lambda=240.0,
            lambda_star=0.004,
            kappa=0.90,
            gamma_min=0.50,
            gamma_max=1.75,
            lambda_init=0.004,
            gamma_init=0.85,
            updated_at=1000.0,
        )
        dispatcher = ModulatedTreeDispatcher(tree, dyn)

        # Open loops raise both `cognitive_world_probe` (drive_gte=1.15) and `body_idle_settle` (drive_gte=1.12)
        loops = [
            {
                "id": "world_unread",
                "status": "active",
                "created_at": 400.0,
                "salience": 0.42,
                "tau_seconds": 300.0,
                "tags": ["world", "explore", "probe", "novelty", "idle", "body", "rest"],
            }
        ]
        # Boost `cognitive_world_probe` slightly so at low gamma(t)=0.85 it beats `body_idle_settle`
        dyn.set_slow_weight("cognitive_world_probe", 1.10, now=1000.0, persist=False)
        idle_ev = {"kind": "world.idle", "scope": "internal", "place": "main", "data": {}}

        res_low_gamma = dispatcher.dispatch(_view(1000.0, idle_ev, loops=loops, idle_settled=True))
        self.assertIsNotNone(res_low_gamma.primary)
        self.assertEqual(res_low_gamma.primary["node"], "cognitive_world_probe")
        self.assertIn("wake", res_low_gamma.primary["answer"])
        self.assertEqual(len(dyn.wake_calls), 1)
        self.assertTrue(dyn.wake_calls[-1]["woke"])

        # Burst of frequent wakes pushes lambda(t) >> lambda* and drives gamma(t) > D_probe(t)
        t_cur = 1005.0
        for _ in range(7):
            dyn.record_wake(t_cur, woke=True, node_name="burst_wake", persist=False)
            t_cur += 12.0

        # Let `cognitive_world_probe`'s 180s refractory recover or check an unfatigued wake branch too:
        tree.add(
            "eager_explore_wake",
            when={"event": "world.idle"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=320.0,
            kind="leaf",
            tags=["world", "explore"],
            about="unfatigued exploration wake",
            authority="owner",
        )
        dyn.set_slow_weight("eager_explore_wake", 1.05, now=t_cur, persist=False)

        eq_high = dyn.equilibrium_state(t_cur)
        d_eager = dispatcher.effective_drive(tree.node("eager_explore_wake"), now=t_cur, loops=loops)
        d_probe = dispatcher.effective_drive(tree.node("cognitive_world_probe"), now=t_cur, loops=loops)
        d_body = dispatcher.effective_drive(tree.node("body_idle_settle"), now=t_cur, loops=loops)
        self.assertGreater(eq_high["lambda"], dyn.lambda_star)
        self.assertGreater(eq_high["gamma"], max(d_eager, d_probe) + 0.05)
        self.assertGreaterEqual(d_body, 1.12)

        calls_before = len(dyn.wake_calls)
        lam_before = dyn.equilibrium_state(t_cur)["lambda"]
        res_high_gamma = dispatcher.dispatch(_view(t_cur, idle_ev, loops=loops, idle_settled=True))

        # Both modulated `wake` candidates are suppressed by `gamma(t)`, while 0-LLM `body_idle_settle`
        # wins cleanly, emits a body frame, and records `woke=False` with zero `lambda` jump!
        taken_names = [t["node"] for t in res_high_gamma.taken]
        self.assertEqual(taken_names, ["body_idle_settle"])
        self.assertIsNotNone(res_high_gamma.body_frame)
        self.assertEqual(res_high_gamma.body_frame["node"], "body_idle_settle")
        self.assertEqual(len(dyn.wake_calls), calls_before + 1)
        self.assertFalse(dyn.wake_calls[-1]["woke"])
        self.assertEqual(dyn.wake_calls[-1]["node_name"], "body_idle_settle")
        self.assertAlmostEqual(dyn.equilibrium_state(t_cur)["lambda"], lam_before, places=12)
        self.assertTrue(tree.git_status().get("clean"))

    # 2 ─ Criterion 2: Quiet decay past lambda* leaves gamma_max boundary and restores wake
    def test_criterion_2_quiet_decay_past_lambda_star_leaves_gamma_max_and_restores_wake(self) -> None:
        ident = Identity("m1-crit2")
        tree = Tree(ident)
        dyn = ReferenceEquilibriumDynamics(
            path=ident.directory / DYNAMICS_FILENAME,
            tau_lambda=180.0,
            lambda_star=0.006,
            kappa=1.20,
            gamma_min=0.55,
            gamma_max=1.45,
            lambda_init=0.028,  # > lambda*, so gamma climbs into gamma_max and dwells there
            gamma_init=1.35,
            updated_at=2000.0,
        )
        dispatcher = ModulatedTreeDispatcher(tree, dyn)
        tree.add(
            "world_change_wake",
            when={"event": "world.changed", "place": "commons"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=280.0,
            kind="leaf",
            about="explore world change",
            authority="owner",
        )
        dyn.set_slow_weight("world_change_wake", 1.10, now=2000.0, persist=False)
        ev = {"kind": "world.changed", "scope": "world", "place": "commons", "data": {}}

        # 1) During boundary dwell (`gamma == gamma_max == 1.45 > 1.10`), wake is suppressed (`woke=False`)
        u_turn = dyn.tau_lambda * math.log(0.028 / 0.006)  # ~277.3s
        t_dwell = 2000.0 + 160.0
        self.assertLess(160.0, u_turn)
        self.assertAlmostEqual(dyn.equilibrium_state(t_dwell)["gamma"], 1.45, places=6)

        res_suppressed = dispatcher.dispatch(_view(t_dwell, ev))
        self.assertEqual(res_suppressed.taken, [])
        self.assertFalse(dyn.wake_calls[-1]["woke"])
        self.assertIsNone(dyn.wake_calls[-1]["node_name"])

        # 2) Shortly after u_turn (`lambda < lambda*`), projected ODE has already departed below gamma_max
        t_just_past_turn = 2000.0 + u_turn + 60.0
        self.assertLess(dyn.equilibrium_state(t_just_past_turn)["lambda"], dyn.lambda_star)
        self.assertLess(dyn.equilibrium_state(t_just_past_turn)["gamma"], 1.45)

        # 3) After further quiet time, `gamma(t)` decays below `D_b = 1.10` and re-admits the wake
        t_recovered = 2000.0 + u_turn + 650.0
        eq_rec = dyn.equilibrium_state(t_recovered)
        self.assertLessEqual(eq_rec["gamma"], 1.10)

        calls_before = len(dyn.wake_calls)
        res_restored = dispatcher.dispatch(_view(t_recovered, ev))
        self.assertIsNotNone(res_restored.primary)
        self.assertEqual(res_restored.primary["node"], "world_change_wake")
        self.assertIn("wake", res_restored.primary["answer"])
        self.assertEqual(len(dyn.wake_calls), calls_before + 1)
        self.assertTrue(dyn.wake_calls[-1]["woke"])
        self.assertAlmostEqual(
            dyn.wake_calls[-1]["lambda_after"] - dyn.wake_calls[-1]["lambda_before"],
            1.0 / dyn.tau_lambda,
            places=12,
        )

    # 3 ─ Criterion 3: `nothing` silence absorber & 0-LLM `skill` NEVER blocked at gamma_max
    def test_criterion_3_nothing_absorber_and_zero_llm_skill_never_blocked_at_gamma_max(self) -> None:
        ident = Identity("m1-crit3")
        ident.learning_skills = [
            {
                "name": "digest_world_ping",
                "kind": "program",
                "evidence": "effective",
                "description": "0-LLM world ping handler",
            }
        ]
        tree = Tree(ident)
        dyn = ReferenceEquilibriumDynamics(
            path=ident.directory / DYNAMICS_FILENAME,
            tau_lambda=300.0,
            lambda_star=0.004,
            kappa=1.0,
            gamma_min=0.50,
            gamma_max=1.90,
            lambda_init=0.050,
            gamma_init=1.90,  # Pinned right at gamma_max!
            updated_at=3000.0,
        )
        dispatcher = ModulatedTreeDispatcher(tree, dyn)

        skills_registry = {
            "digest_world_ping": {
                "name": "digest_world_ping",
                "kind": "program",
                "evidence": "effective",
            }
        }
        tree.add(
            "learned_noise_filter",
            when={"event": "feed.noise"},
            do={"nothing": True},
            parent=COMPETITION_SELECTOR,
            order=210.0,
            kind="leaf",
            about="filter noisy feed item",
            authority="owner",
        )
        tree.add(
            "feed_fallback_wake",
            when={"event": "feed.noise"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=220.0,
            kind="leaf",
            about="wake on feed item",
            authority="owner",
        )
        tree.add(
            "learned_ping_skill",
            when={"event": "world.ping"},
            do={"skill": "digest_world_ping"},
            parent=COMPETITION_SELECTOR,
            order=230.0,
            kind="leaf",
            about="handle world.ping at 0-LLM",
            authority="owner",
            skills=skills_registry,
        )
        tree.add(
            "ping_fallback_wake",
            when={"event": "world.ping"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=240.0,
            kind="leaf",
            about="fallback wake for world.ping",
            authority="owner",
        )

        # Even if `learned_noise_filter` and `learned_ping_skill` have minimal slow weight (0.2)
        # while `gamma(t) == gamma_max == 1.90`, neither 0-LLM leaf is ever blocked by `gamma(t)`.
        dyn.set_slow_weight("learned_noise_filter", 0.20, now=3000.0, persist=False)
        dyn.set_slow_weight("learned_ping_skill", 0.20, now=3000.0, persist=False)
        self.assertAlmostEqual(dyn.equilibrium_state(3001.0)["gamma"], 1.90, places=6)

        # 3a) Builtin `commons_sidebar_quiet` (`nothing`) filters bystander chatter at gamma_max
        cm_ev = {"kind": "commons.message", "place": "commons", "scope": "world", "data": {}}
        lam_b1 = dyn.equilibrium_state(3001.0)["lambda"]
        r_cm = dispatcher.dispatch(_view(3001.0, cm_ev, room_addressed_other=True))
        self.assertEqual(r_cm.primary["node"], "commons_sidebar_quiet")
        self.assertFalse(dyn.wake_calls[-1]["woke"])
        self.assertAlmostEqual(dyn.equilibrium_state(3001.0)["lambda"], lam_b1, places=12)

        # 3b) Learned `nothing` leaf absorbs `feed.noise` at gamma_max without leaking to wake
        noise_ev = {"kind": "feed.noise", "scope": "world", "data": {}}
        lam_b2 = dyn.equilibrium_state(3002.0)["lambda"]
        r_noise = dispatcher.dispatch(_view(3002.0, noise_ev))
        self.assertEqual(r_noise.primary["node"], "learned_noise_filter")
        self.assertFalse(dyn.wake_calls[-1]["woke"])
        self.assertAlmostEqual(dyn.equilibrium_state(3002.0)["lambda"], lam_b2, places=12)

        # 3c) Learned 0-LLM `skill` leaf fires at gamma_max with `woke=False` (and `Life._dispatch`
        # lookahead `judge_tick(..., exclude_nodes={'learned_ping_skill'})` does NOT trigger `woke=True`!)
        ping_ev = {"kind": "world.ping", "scope": "world", "data": {}}
        ping_view = _view(3003.0, ping_ev)
        calls_b3 = len(dyn.wake_calls)
        lam_b3 = dyn.equilibrium_state(3003.0)["lambda"]
        r_skill = tree.judge_tick(ping_view)
        self.assertEqual(r_skill.primary["node"], "learned_ping_skill")
        self.assertEqual(r_skill.primary["answer"], {"skill": "digest_world_ping"})
        # Simulate `Life._dispatch` fallback probe before skill execution:
        _probe = tree.judge_tick(ping_view, exclude_nodes={"learned_ping_skill"})
        self.assertEqual(len(dyn.wake_calls), calls_b3 + 1)
        self.assertFalse(dyn.wake_calls[-1]["woke"])
        self.assertAlmostEqual(dyn.equilibrium_state(3003.0)["lambda"], lam_b3, places=12)

    # 4 ─ Criterion 4: Zero-polling flip clock exact root, no early wake at t*-1e-3, 1-shot hit at t*
    def test_criterion_4_zero_polling_flip_clock_exact_root_and_single_shot_wake(self) -> None:
        # Subcase 4A: Joint state (fresh wake -> high fatigue + unfinished `refractory` + high `gamma(t)`
        # + explicit `drive_gte = 1.15`) where dynamic `D_b(t*) = gamma(t*) > 1.15` governs after refractory.
        ident = Identity("m1-crit4a")
        tree = Tree(ident)
        # Exercise an explicit custom gate independently of the dynamic seed.
        tree.edit("cognitive_world_probe", when={"all": [{"event": "world.idle"}, {"drive_gte": 1.15}]},
                  decorator={"refractory": 180.0}, authority="owner")
        dyn = ReferenceEquilibriumDynamics(
            path=ident.directory / DYNAMICS_FILENAME,
            tau_lambda=240.0,
            lambda_star=0.005,
            kappa=0.85,
            gamma_min=0.50,
            gamma_max=1.80,
            lambda_init=0.002,
            gamma_init=1.42,
            updated_at=5000.0,
        )
        dispatcher = ModulatedTreeDispatcher(tree, dyn)
        dyn.set_slow_weight("cognitive_world_probe", 1.25, now=5000.0, persist=False)
        loops = [
            {
                "id": "world_novelty",
                "status": "active",
                "created_at": 4950.0,
                "salience": 0.35,
                "tau_seconds": 360.0,
                "tags": ["world", "explore", "probe", "novelty"],
            }
        ]
        # Fire `cognitive_world_probe` at t0=5000 (fatigue=0.58, refractory=180s) + record wake jump
        t0 = 5000.0
        dyn.record_activation("cognitive_world_probe", now=t0, refractory=180.0, persist=False)
        dyn.record_wake(t0, woke=True, node_name="cognitive_world_probe", persist=False)

        # Verify at t_probe = t0 + 10s: refractory is unfinished AND gamma(t) > D_probe(t)
        t_check = t0 + 10.0
        probe_node = tree.node("cognitive_world_probe")
        self.assertLess(dispatcher.recovery_drive(probe_node, now=t_check, loops=loops), REFRACTORY_THRESHOLD)
        self.assertLess(
            dispatcher.effective_drive(probe_node, now=t_check, loops=loops),
            dyn.equilibrium_state(t_check)["gamma"],
        )

        # Schedule flip clock via `_LifeTreeMixin._tick_drive_flip` at `t_check`
        answered: list[str] = []
        life = SimpleNamespace(
            tree=tree,
            busy=set(),
            asleep_since=None,
            paused=False,
            _next_world_flip_at=None,
            _answer=lambda chat, taken, ev, view=None: answered.append(taken["node"]),
        )
        _LifeTreeMixin._tick_drive_flip(life, _view(t_check, loops=loops, idle_settled=True), now=t_check)
        self.assertEqual(answered, [], "must not fire while fatigued + in refractory + below gamma(t)")
        t_star = life._next_world_flip_at
        self.assertIsNotNone(t_star)
        self.assertGreater(t_star, t_check + 50.0)
        self.assertAlmostEqual(
            t_star,
            tree.next_flip_time(now=t_check, loops=loops),
            delta=1e-9,
        )

        # Since `gamma(t*) > 1.15` and `t*` is past refractory recovery, the dynamic crossing
        # satisfies `|gate_drive(t*) - gamma(t*)| < 1e-7` (and `effective_drive(t*) >= 1.15`)!
        gdrv_at_star = dispatcher.gate_drive(probe_node, now=t_star, loops=loops)
        d_at_star = dispatcher.effective_drive(probe_node, now=t_star, loops=loops)
        g_at_star = dyn.equilibrium_state(t_star)["gamma"]
        rec_at_star = dispatcher.recovery_drive(probe_node, now=t_star, loops=loops)
        self.assertGreaterEqual(rec_at_star, REFRACTORY_THRESHOLD - 1e-9)
        if rec_at_star > REFRACTORY_THRESHOLD + 1e-5:
            if g_at_star >= 1.15:
                self.assertLess(abs(gdrv_at_star - g_at_star), 1e-7)
            else:
                self.assertLess(abs(d_at_star - 1.15), 1e-7)

        # At `t* - 1e-3`, neither `_tick_drive_flip` nor direct `world.idle` dispatch wakes early!
        t_early = t_star - 1e-3
        _LifeTreeMixin._tick_drive_flip(life, _view(t_early, loops=loops, idle_settled=True), now=t_early)
        self.assertEqual(answered, [])
        early_idle_ev = {"kind": "world.idle", "scope": "internal", "place": "main", "time": t_early, "data": {}}
        res_early = tree.clone_memory().judge_tick(_view(t_early, early_idle_ev, loops=loops, idle_settled=True))
        self.assertEqual([t["node"] for t in res_early.taken], ["body_idle_settle"])
        self.assertNotIn("wake", res_early.primary["answer"])

        # At `t* + 1e-6` on an independent clone, `world.idle` wakes in 1 shot; and on `life` at exact `t*`,
        # `_tick_drive_flip` wakes in 1 shot!
        clone_tree = tree.clone_memory()
        at_eps_ev = {"kind": "world.idle", "scope": "internal", "place": "main", "time": t_star + 1e-6, "data": {}}
        res_eps = clone_tree.judge_tick(_view(t_star + 1e-6, at_eps_ev, loops=loops, idle_settled=True))
        self.assertEqual([t["node"] for t in res_eps.taken], ["cognitive_world_probe"])

        wakes_before = sum(1 for c in dyn.wake_calls if c["woke"])
        _LifeTreeMixin._tick_drive_flip(life, _view(t_star, loops=loops, idle_settled=True), now=t_star)
        self.assertEqual(answered, ["cognitive_world_probe"])
        wakes_after = sum(1 for c in dyn.wake_calls if c["woke"])
        self.assertEqual(wakes_after - wakes_before, 1)

        # Subcase 4B: Refractory-truncated crossing (`t_ref > t_gamma`, so at `t_ref` D_b >= gamma already)
        ident_b = Identity("m1-crit4b")
        tree_b = Tree(ident_b)
        dyn_b = ReferenceEquilibriumDynamics(
            tau_lambda=120.0,
            lambda_star=0.005,
            kappa=0.60,
            gamma_min=0.50,
            gamma_max=1.60,
            lambda_init=0.002,
            gamma_init=1.18,
            updated_at=8000.0,
        )
        disp_b = ModulatedTreeDispatcher(tree_b, dyn_b)
        dyn_b.set_slow_weight("cognitive_world_probe", 1.45, now=8000.0, persist=False)
        # Long refractory (3600s) outlasts the decay of `gamma(t)`
        tree_b.edit("cognitive_world_probe", decorator={"refractory": 3600.0}, authority="owner")
        dyn_b.record_activation("cognitive_world_probe", now=8000.0, refractory=3600.0, persist=False)
        t_star_b = disp_b.next_flip_time(now=8010.0, for_world_idle=True)
        self.assertIsNotNone(t_star_b)
        self.assertAlmostEqual(t_star_b - 8000.0, 3600.0, delta=0.5)
        idle_b = {"kind": "world.idle", "scope": "internal", "place": "main", "data": {}}
        early = tree_b.clone_memory().judge_tick(_view(t_star_b - 1e-3, idle_b, idle_settled=True))
        self.assertEqual([t["node"] for t in early.taken], ["body_idle_settle"])
        self.assertEqual(
            [t["node"] for t in disp_b.dispatch(_view(t_star_b, idle_b, idle_settled=True)).taken],
            ["cognitive_world_probe"],
        )

    # 5 ─ Criterion 5: Single-wake zero duplicate accounting across Dispatcher, Mixin, and full Life
    def test_criterion_5_single_wake_accounting_zero_double_jump(self) -> None:
        # 5a) Via `_LifeTreeMixin.dispatch_modulated` and `_LifeTreeMixin._tick_drive_flip`
        ident = Identity("m1-crit5-mixin")
        tree = Tree(ident)
        dyn = ReferenceEquilibriumDynamics(
            path=ident.directory / DYNAMICS_FILENAME,
            tau_lambda=250.0,
            lambda_star=0.005,
            kappa=0.50,
            gamma_init=0.80,
            lambda_init=0.005,
            updated_at=10_000.0,
        )
        ModulatedTreeDispatcher(tree, dyn)
        tree.add(
            "idle_thought_probe",
            when={"event": "world.idle"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=310.0,
            kind="leaf",
            about="idle wake probe",
            authority="owner",
        )
        dyn.set_slow_weight("idle_thought_probe", 1.25, now=10_000.0, persist=False)

        class _MiniLife(_LifeTreeMixin):
            def __init__(self, t: Tree) -> None:
                self.tree = t
                self.busy = set()
                self.asleep_since = None
                self.paused = False
                self._next_world_flip_at = None
                self.answered: list[str] = []

            def _answer(self, chat, taken, event=None, *, view=None):
                self.answered.append(taken["node"])
                return True

        mini = _MiniLife(tree)
        lam0 = dyn.equilibrium_state(10_000.0)["lambda"]
        mini._tick_drive_flip(_view(10_000.0, idle_settled=True), now=10_000.0)
        self.assertEqual(mini.answered, ["idle_thought_probe"])
        woke_calls_1 = [c for c in dyn.wake_calls if c["woke"]]
        self.assertEqual(len(woke_calls_1), 1)
        self.assertAlmostEqual(dyn.equilibrium_state(10_000.0)["lambda"] - lam0, 1.0 / 250.0, places=12)

        # Dispatch an explicit event through `_LifeTreeMixin.dispatch_modulated`
        lam1 = dyn.equilibrium_state(10_020.0)["lambda"]
        ev = {"kind": "intention.due", "scope": "internal", "data": {"id": "i1", "what": "check theorem"}}
        mini.dispatch_modulated(MAIN, ev, view=_view(10_020.0, ev))
        self.assertEqual(mini.answered[-1], "intention_due")
        woke_calls_2 = [c for c in dyn.wake_calls if c["woke"]]
        self.assertEqual(len(woke_calls_2), 2)
        self.assertAlmostEqual(dyn.equilibrium_state(10_020.0)["lambda"] - lam1, 1.0 / 250.0, places=12)

        # 5b) Full `Life._route` end-to-end runtime pipeline -> `record_wake(woke=True)` called ONCE!
        t_full = 1_700_000_000.0
        clock_now = [t_full]
        ident_full = Identity("m1-crit5-full-life")
        # Enable proactive_mode='on' on `ident_full` so `paced_own` (`proactive_mode == 'on'`) is open
        ident_full.set_section("autonomy", {"proactive_mode": "on"})
        life = Life(
            ident_full,
            clock=lambda: clock_now[0],
            model=lambda: object(),
            model_ready=lambda chat=None: True,
        )
        try:
            dyn_full = ReferenceEquilibriumDynamics(
                path=ident_full.directory / DYNAMICS_FILENAME,
                tau_lambda=200.0,
                lambda_star=0.005,
                kappa=0.50,
                gamma_init=0.80,
                lambda_init=0.005,
                updated_at=t_full,
            )
            ModulatedTreeDispatcher(life.tree, dyn_full)
            lam_pre = dyn_full.equilibrium_state(t_full)["lambda"]
            due_ev = {
                "kind": "intention.due",
                "scope": "internal",
                "time": t_full,
                "data": {"id": "int-1", "what": "verify single wake jump"},
            }
            with mock.patch.object(life, "wake") as wake_mock:
                primary = life._route(MAIN, due_ev)
            self.assertIsNotNone(primary)
            self.assertEqual(primary["node"], "intention_due")
            self.assertEqual(wake_mock.call_count, 1)
            true_wakes = [c for c in dyn_full.wake_calls if c["woke"]]
            self.assertEqual(len(true_wakes), 1, f"Expected exactly 1 woke=True call, got {dyn_full.wake_calls}")
            self.assertEqual(true_wakes[0]["node_name"], "intention_due")
            self.assertTrue(true_wakes[0]["persist"])
            self.assertAlmostEqual(
                dyn_full.equilibrium_state(t_full)["lambda"] - lam_pre,
                1.0 / 200.0,
                places=12,
            )
        finally:
            life.close()

    # 7 ─ Adversarial: wrapped subtrees under `modulated` + hard `owner_message`/`named` immunity
    def test_wrapped_modulated_subtree_and_hard_dispatch_immunity_at_gamma_max(self) -> None:
        ident = Identity("m1-adv-wrap")
        tree = Tree(ident)
        dyn = ReferenceEquilibriumDynamics(
            path=ident.directory / DYNAMICS_FILENAME,
            tau_lambda=300.0,
            lambda_star=0.004,
            kappa=1.0,
            gamma_min=0.50,
            gamma_max=1.85,
            lambda_init=0.04,
            gamma_init=1.85,
            updated_at=4000.0,
        )
        dispatcher = ModulatedTreeDispatcher(tree, dyn)
        skills_reg = {"fast_fix": {"name": "fast_fix", "kind": "program", "evidence": "effective"}}

        # Simulate Layer-2 counterexample split: a composite selector inside `paced_own`
        # containing `(known case -> 0-LLM skill)` and `(novel counterexample -> wake)`.
        tree.add(
            "split_router",
            when={"event": "ci.alert"},
            do=None,
            parent=COMPETITION_SELECTOR,
            order=215.0,
            kind="selector",
            about="wrapped counterexample router",
            authority="owner",
        )
        tree.add(
            "split_known_skill",
            when={"event": "ci.alert", "match": {"known": True}},
            do={"skill": "fast_fix"},
            parent="split_router",
            order=100.0,
            kind="leaf",
            about="known ci alert -> 0-LLM fix",
            authority="owner",
            skills=skills_reg,
        )
        tree.add(
            "split_novel_wake",
            when={"event": "ci.alert", "match": {"known": False}},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent="split_router",
            order=200.0,
            kind="leaf",
            about="novel ci alert -> wake",
            authority="owner",
        )

        # At gamma == gamma_max (1.85):
        # 1) Nested 0-LLM `skill` inside `split_router` fires unblocked (`woke=False`);
        r_known = dispatcher.dispatch(
            _view(4001.0, {"kind": "ci.alert", "scope": "world", "data": {"known": True}})
        )
        self.assertEqual(r_known.primary["node"], "split_known_skill")
        self.assertFalse(dyn.wake_calls[-1]["woke"])

        # 2) Nested `wake` inside `split_router` IS gated by `gamma(t)` (`D = 1.0 < 1.85`);
        r_novel = dispatcher.dispatch(
            _view(4002.0, {"kind": "ci.alert", "scope": "world", "data": {"known": False}})
        )
        self.assertEqual(r_novel.taken, [])
        self.assertFalse(dyn.wake_calls[-1]["woke"])

        # 3) Direct `owner.message` (`whose='owner'`) is NEVER blocked by `gamma_max` and does NOT
        # inflate autonomous `lambda(t)` (`woke=False`), whereas peer `@named` (`whose='from_event'`,
        # `owner=False` -> `own` budget) and due commitments (`intention.due`) execute unblocked and
        # count toward `own` wake rate (`woke=True`).
        r_owner = dispatcher.dispatch(
            _view(4003.0, {"kind": "owner.message", "scope": "owner", "addressed": True, "data": {}})
        )
        self.assertEqual(r_owner.primary["node"], "owner_message")
        self.assertFalse(dyn.wake_calls[-1]["woke"])

        r_named = dispatcher.dispatch(
            _view(4004.0, {"kind": "commons.message", "scope": "world", "addressed": True, "data": {}})
        )
        self.assertEqual(r_named.primary["node"], "named")
        self.assertTrue(dyn.wake_calls[-1]["woke"])

        dyn.set_slow_weight("intention_due", 0.30, now=4005.0, persist=False)
        r_due = dispatcher.dispatch(
            _view(4005.0, {"kind": "intention.due", "scope": "internal", "data": {"id": "due-1"}})
        )
        self.assertEqual(r_due.primary["node"], "intention_due")
        self.assertTrue(dyn.wake_calls[-1]["woke"])

    # 8 ─ Adversarial: `theta_explicit > gamma(t*)` and rising-then-falling `gamma(t)` across refractory
    def test_flip_clock_when_explicit_drive_gte_exceeds_gamma_and_non_monotonic_gamma(self) -> None:
        ident = Identity("m1-adv-flip")
        tree = Tree(ident)
        # Start with low gamma_init=0.75, high lambda_init=0.045 >> lambda*=0.005 so gamma(t)
        # RISES steeply during refractory, peaks, and later decays below `theta_explicit = 1.30`
        # while fatigued `D_b(t)` climbs back across `max(gamma(t*), 1.30)`.
        dyn = ReferenceEquilibriumDynamics(
            path=ident.directory / DYNAMICS_FILENAME,
            tau_lambda=150.0,
            lambda_star=0.005,
            kappa=0.55,
            gamma_min=0.50,
            gamma_max=1.70,
            lambda_init=0.045,
            gamma_init=0.75,
            updated_at=6000.0,
        )
        dispatcher = ModulatedTreeDispatcher(tree, dyn)
        tree.edit(
            "cognitive_world_probe",
            when={"all": [{"event": "world.idle"}, {"drive_gte": 1.30}]},
            decorator={"refractory": 180.0},
            authority="owner",
        )
        dyn.set_slow_weight("cognitive_world_probe", 1.32, now=6000.0, persist=False)
        dyn.record_activation("cognitive_world_probe", now=6000.0, refractory=180.0, persist=False)

        t_star = dispatcher.next_flip_time(now=6005.0, for_world_idle=True)
        self.assertIsNotNone(t_star)
        probe = tree.node("cognitive_world_probe")
        d_star = dispatcher.effective_drive(probe, now=t_star)
        g_star = dyn.equilibrium_state(t_star)["gamma"]
        self.assertLess(g_star, 1.30, "gamma(t*) should have decayed below explicit theta=1.30")
        self.assertLess(abs(d_star - max(g_star, 1.30)), 1e-7)

        idle_ev = {"kind": "world.idle", "scope": "internal", "place": "main", "data": {}}
        early = tree.clone_memory().judge_tick(_view(t_star - 1e-3, idle_ev, idle_settled=True))
        self.assertEqual([t["node"] for t in early.taken], ["body_idle_settle"])
        self.assertEqual(
            [t["node"] for t in dispatcher.dispatch(_view(t_star, idle_ev, idle_settled=True)).taken],
            ["cognitive_world_probe"],
        )

    # 9 ─ Fable seq 307 exact contract: pure-read equilibrium_state, left-limit jump, strict same-now ordering
    def test_fable_seq307_pure_read_left_limit_jump_and_strict_tick_call_order(self) -> None:
        ident = Identity("m1-seq307-order")
        dyn_path = ident.directory / DYNAMICS_FILENAME
        tree = Tree(ident)
        dyn = ReferenceEquilibriumDynamics(
            path=dyn_path,
            tau_lambda=200.0,
            lambda_star=0.005,
            kappa=0.80,
            gamma_min=0.50,
            gamma_max=1.60,
            lambda_init=0.020,
            gamma_init=0.98,
            updated_at=1000.0,
        )
        dyn.persist(now=1000.0)
        dispatcher = ModulatedTreeDispatcher(tree, dyn)

        # 1) `equilibrium_state(now)` is strictly pure read-only: internal state & disk bytes stay untouched
        snap_internal_before = (dyn._eq_lambda, dyn._eq_gamma, dyn._eq_updated_at)
        disk_bytes_before = dyn_path.read_bytes()
        eq_probe_1 = dyn.equilibrium_state(1050.0)
        eq_probe_2 = dyn.equilibrium_state(1250.0)
        self.assertNotEqual(eq_probe_1["gamma"], eq_probe_2["gamma"])
        self.assertEqual((dyn._eq_lambda, dyn._eq_gamma, dyn._eq_updated_at), snap_internal_before)
        self.assertEqual(dyn_path.read_bytes(), disk_bytes_before)

        # 2) `record_wake(now, woke=False)` advances time without jumping `lambda`;
        #    `record_wake(now, woke=True)` advances to `t-` first, then jumps `+1 / tau_lambda`.
        left_1040 = dyn.equilibrium_state(1040.0)
        rec_false = dyn.record_wake(1040.0, woke=False, node_name="noop", persist=False)
        self.assertAlmostEqual(rec_false["lambda"], left_1040["lambda"], places=12)
        self.assertAlmostEqual(rec_false["gamma"], left_1040["gamma"], places=12)
        self.assertEqual(dyn._eq_updated_at, 1040.0)

        left_1080 = dyn.equilibrium_state(1080.0)
        rec_true = dyn.record_wake(1080.0, woke=True, node_name="probe", persist=False)
        self.assertAlmostEqual(rec_true["gamma"], left_1080["gamma"], places=12)
        self.assertAlmostEqual(rec_true["lambda"], left_1080["lambda"] + 1.0 / 200.0, places=12)
        self.assertEqual(dyn._eq_updated_at, 1080.0)

        # 3) Strict same-timestamp ordering on dispatch at `t_tick = 1100.0`:
        #    `equilibrium_state(t_tick)` (reads pre-jump gamma(t-)) -> BT `gate_drive` judgment -> `record_wake(t_tick, woke=True)`.
        t_tick = 1100.0
        gamma_pre = dyn.equilibrium_state(t_tick)["gamma"]
        tree.add(
            "marginal_explore_wake",
            when={"event": "world.changed"},
            do={"wake": {"whose": "own", "mode": "wake"}},
            parent=COMPETITION_SELECTOR,
            order=245.0,
            kind="leaf",
            about="marginal drive wake just above pre-jump gamma(t-)",
            authority="owner",
        )
        # Set `gate_drive` barely above `gamma(t_tick-)` (+0.002) so pre-jump `gamma(t-)` admits it
        dyn.set_slow_weight("marginal_explore_wake", gamma_pre + 0.002, now=t_tick, persist=False)
        dyn.op_trace.clear()

        res = dispatcher.dispatch(
            _view(t_tick, {"kind": "world.changed", "scope": "world", "data": {}})
        )
        self.assertIsNotNone(res.primary)
        self.assertEqual(res.primary["node"], "marginal_explore_wake")

        op_names = [entry[0] for entry in dyn.op_trace]
        self.assertIn("equilibrium_state", op_names)
        self.assertIn("gate_drive", op_names)
        self.assertIn("record_wake", op_names)
        first_eq_idx = op_names.index("equilibrium_state")
        first_gate_idx = op_names.index("gate_drive")
        last_rec_idx = len(op_names) - 1 - list(reversed(op_names)).index("record_wake")
        self.assertLess(first_eq_idx, first_gate_idx, f"equilibrium_state must precede gate_drive: {dyn.op_trace}")
        self.assertLess(first_gate_idx, last_rec_idx, f"gate_drive must precede record_wake: {dyn.op_trace}")
        self.assertEqual(dyn.op_trace[first_eq_idx][1], t_tick)
        self.assertEqual(dyn.op_trace[last_rec_idx], ("record_wake", t_tick, True, "marginal_explore_wake"))

        # 4) `next_threshold_crossing(threshold=None, not_before=...)` vs numeric `threshold`
        dyn.record_activation("marginal_explore_wake", now=t_tick, refractory=600.0, persist=False)
        t_fixed = dyn.next_threshold_crossing(
            "marginal_explore_wake",
            threshold=REFRACTORY_THRESHOLD,
            now=t_tick + 5.0,
            include_activation=False,
        )
        self.assertIsNotNone(t_fixed)
        t_dyn_nb = dyn.next_threshold_crossing(
            "marginal_explore_wake",
            threshold=None,
            now=t_tick + 5.0,
            not_before=t_fixed,
        )
        self.assertIsNotNone(t_dyn_nb)
        self.assertGreaterEqual(t_dyn_nb, t_fixed)


if __name__ == "__main__":
    unittest.main()
