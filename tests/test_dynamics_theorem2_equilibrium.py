"""Theorem 2 contracts: frozen model, one reward, and the wake-rate equilibrium `(lambda, gamma)`.

(a) Between events the closed form of `(lambda(t), gamma(t))` equals a fine-step RK4 integration of
    the projected dynamics (`gamma` kept in `[gamma_min, gamma_max]`, leaving a bound the instant
    the drift reverses), and `next_threshold_crossing(threshold=None)` returns the first instant
    `D_b(t) = gamma(t)` with no earlier crossing.
(b) For a fixed absorbed set `S`, the mean-field flow `d lambda/dt = (Lambda(gamma, S) - lambda)/tau`,
    `d gamma/dt = kappa (lambda - lambda*)` makes the Lyapunov function `V` decrease monotonically
    from a high and from a low initial state and converges to `(lambda*, gamma*(S))`.
    This is a statement about the mean-field ODE with the model field `expected_wake_rate`; the
    event-level process (`lambda` jumps by `1/tau` at each wake) is not monotone in `V`.
    `gamma_max` lies above every reachable gate drive, so the gated wake rate on the upper bound is
    zero and branches lifted by open-loop tension cannot walk through a saturated gate.
(c) Enlarging `S` keeps `lambda` at `lambda*`, lowers `gamma*`, and moves exactly the absorbed
    passive wake rate over to active branches.
(d) `c(lambda)` is strictly increasing inside `(0, 1)`; `r = y - c(lambda)` keeps its sign.
(e) The event-level process (wakes drawn from the same field, `lambda` jumping by `1/tau`) stays
    bounded and its long-run wake rate settles on `lambda*`; the state survives a reload and old
    call forms keep their behaviour.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import random
import sys
import tempfile
from unittest import TestCase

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

from harness_agent.tree.dynamics import (  # noqa: E402
    DEFAULT_AIMD_BETA,
    DEFAULT_COST_MIN,
    DEFAULT_SERIAL_CAPACITY_RATE,
    DEFAULT_TAU_WAKE_RATE,
    DEFAULT_THRESHOLD_GAIN,
    DEFAULT_THRESHOLD_MAX,
    DEFAULT_THRESHOLD_MIN,
    DEFAULT_TURN_SECONDS,
    GATE_DRIVE_SUPREMUM,
    REFRACTORY_THRESHOLD,
    CognitiveDynamics,
    EquilibriumState,
    equilibrium_threshold,
    expected_wake_rate,
    lyapunov_value,
    wake_cost,
)

TAU = DEFAULT_TAU_WAKE_RATE
# Pinned physical capacity rate used in synthetic RK4 / mean-field / event-level reference tests.
LSTAR = 3.0 / 3600.0
KAPPA = DEFAULT_THRESHOLD_GAIN
G_LO = DEFAULT_THRESHOLD_MIN
G_HI = DEFAULT_THRESHOLD_MAX
# The closed-form and flip-root cases are built to walk onto both bounds within a ten-hour clip.
# That needs a band far narrower than the shipped one (whose upper bound sits above every
# reachable drive), so they pin their own gain and upper bound.
N_KAPPA = 0.05
N_HI = 1.3


def _anchored(lam0: float, gam0: float, t0: float, *, narrow: bool = False, cap: float = LSTAR) -> CognitiveDynamics:
    kw = {"threshold_gain": N_KAPPA, "threshold_max": N_HI} if narrow else {}
    dyn = CognitiveDynamics(path=None, capacity_rate=cap, **kw)
    dyn._eq = EquilibriumState(wake_rate=lam0, threshold=gam0, updated_at=t0)
    return dyn


def _rk4_projected(lam0: float, gam0: float, total: float, step: float, marks: list[float]) -> dict[float, tuple[float, float]]:
    """Independent reference: RK4 on `d lambda/dt = -lambda/tau`, `d gamma/dt = kappa (lambda - lambda*)`,
    with `gamma` projected back into `[G_LO, N_HI]` after every step (the drift does not depend on
    `gamma`, so the per-step projection is the projected dynamics)."""
    lam, gam, t = lam0, min(N_HI, max(G_LO, gam0)), 0.0
    out: dict[float, tuple[float, float]] = {}
    pending = sorted(marks)
    n = round(total / step)
    for i in range(n + 1):
        while pending and abs(pending[0] - t) <= step * 1e-6:
            out[pending.pop(0)] = (lam, gam)
        if i == n:
            break
        k1 = -lam / TAU
        k2 = -(lam + 0.5 * step * k1) / TAU
        k3 = -(lam + 0.5 * step * k2) / TAU
        k4 = -(lam + step * k3) / TAU
        lam_mid = lam + 0.5 * step * k2
        lam_end = lam + step * (k1 + 2.0 * k2 + 2.0 * k3 + k4) / 6.0
        # Simpson on the gamma drift (it only depends on lambda)
        dg = step * N_KAPPA * ((lam - LSTAR) + 4.0 * (lam_mid - LSTAR) + (lam_end - LSTAR)) / 6.0
        gam = min(N_HI, max(G_LO, gam + dg))
        lam = lam_end
        t = (i + 1) * step
    return out


class ClosedFormAndFlipTests(TestCase):
    def test_closed_form_matches_fine_step_rk4_through_both_bounds(self):
        cases = [
            ("rise, rest on gamma_max, fall, rest on gamma_min", 6.0 * LSTAR, 0.95),
            ("start on gamma_max with outward drift", 2.5 * LSTAR, N_HI),
            ("start on gamma_min with inward drift", 3.0 * LSTAR, G_LO),
            ("decay only, fall to gamma_min", 0.4 * LSTAR, 1.1),
            ("small overshoot that never reaches gamma_max", 1.6 * LSTAR, 0.8),
            ("at rest on gamma_min", 0.0, G_LO),
        ]
        total, step = 36_000.0, 0.5
        marks = [float(m) for m in range(0, int(total) + 1, 300)]
        worst = 0.0
        for label, lam0, gam0 in cases:
            ref = _rk4_projected(lam0, gam0, total, step, marks)
            dyn = _anchored(lam0, gam0, 1_000.0, narrow=True)
            touched = set()
            for m in marks:
                state = dyn.equilibrium_state(1_000.0 + m)
                lam_ref, gam_ref = ref[m]
                worst = max(worst, abs(state["lambda"] - lam_ref), abs(state["gamma"] - gam_ref))
                self.assertLess(abs(state["lambda"] - lam_ref), 1e-7, (label, m))
                self.assertLess(abs(state["gamma"] - gam_ref), 1e-7, (label, m))
                if abs(state["gamma"] - N_HI) < 1e-12:
                    touched.add("hi")
                if abs(state["gamma"] - G_LO) < 1e-12:
                    touched.add("lo")
            if label.startswith("rise, rest"):
                self.assertEqual(touched, {"hi", "lo"}, label)
        self.assertLess(worst, 1e-7)

    def test_whole_clip_of_the_free_solution_is_not_the_projected_dynamics(self):
        # After resting on gamma_max the threshold must leave the bound when lambda crosses lambda*,
        # not later when the unconstrained solution happens to come back under the bound.
        lam0, gam0, t0 = 6.0 * LSTAR, 0.95, 7_000.0
        dyn = _anchored(lam0, gam0, t0, narrow=True)
        t1 = TAU * math.log(lam0 / LSTAR)
        probe = t1 + 1_800.0
        free = gam0 + N_KAPPA * TAU * lam0 * (1.0 - math.exp(-probe / TAU)) - N_KAPPA * LSTAR * probe
        whole_clip = min(N_HI, max(G_LO, free))
        self.assertAlmostEqual(whole_clip, N_HI, places=9)
        self.assertLess(dyn.wake_threshold(t0 + probe), N_HI - 0.01)
        self.assertAlmostEqual(dyn.wake_threshold(t0 + t1), N_HI, places=9)

    def test_wake_is_a_left_limit_then_a_jump_of_one_over_tau(self):
        dyn = _anchored(1.3 * LSTAR, 1.0, 100.0, narrow=True)
        before = dyn.equilibrium_state(700.0)
        after = dyn.record_wake(700.0, woke=True, node_name="active_idle", persist=False)
        self.assertAlmostEqual(after["lambda"] - before["lambda"], 1.0 / TAU, places=15)
        self.assertAlmostEqual(after["gamma"], before["gamma"], places=15)
        idle = dyn.record_wake(900.0, woke=False, persist=False)
        self.assertAlmostEqual(idle["lambda"], after["lambda"] * math.exp(-200.0 / TAU), places=15)
        self.assertEqual(dyn._eq.wake_count, 1)
        # Re-anchoring at an intermediate instant does not change the trajectory.
        a = _anchored(4.0 * LSTAR, 0.9, 500.0, narrow=True)
        b = _anchored(4.0 * LSTAR, 0.9, 500.0, narrow=True)
        for t in (750.0, 3_500.0, 9_500.0, 20_500.0):
            b.record_wake(t, woke=False, persist=False)
        for t in (20_500.0, 26_500.0, 40_500.0):
            self.assertAlmostEqual(a.wake_threshold(t), b.wake_threshold(t), places=10)
            self.assertAlmostEqual(
                a.equilibrium_state(t)["lambda"], b.equilibrium_state(t)["lambda"], places=15,
            )

    def _assert_first_crossing(self, dyn: CognitiveDynamics, node, now: float, loops=(), horizon: float = 86_400.0):
        t_star = dyn.next_threshold_crossing(node, now=now, threshold=None, loops=loops, horizon_seconds=horizon)

        def gap(t: float) -> float:
            return dyn.gate_drive(node, now=t, loops=loops, precise=True) - dyn.wake_threshold(t)

        self.assertLess(gap(now), 0.0)
        end = t_star if t_star is not None else now + horizon
        n = 40_000
        for i in range(1, n):
            t = now + (end - now) * i / n
            self.assertLess(gap(t), 1e-9, f"earlier crossing at +{t - now:.3f}s")
        if t_star is not None:
            self.assertLess(abs(gap(t_star)), 1e-7)
            self.assertGreater(gap(min(now + horizon, t_star + 5.0)), -1e-9)
        return t_star

    def test_flip_root_is_exact_and_first_on_every_gamma_segment(self):
        now = 50_000.0
        # 1. gamma falling (lambda below target): a weak, tired branch meets it on the free arc
        dyn = _anchored(0.5 * LSTAR, 1.05, now, narrow=True)
        dyn.set_slow_weight("weak", 0.82, now=now, persist=False)
        dyn.record_activation("weak", now=now, persist=False)
        t = self._assert_first_crossing(dyn, "weak", now)
        self.assertIsNotNone(t)
        # 2. burst: gamma rises, rests on gamma_max, falls; a rested default branch re-enters on the fall
        dyn = _anchored(LSTAR + 12.0 / TAU, 0.95, now, narrow=True)
        dyn.ensure_node("rested", now=now)
        t = self._assert_first_crossing(dyn, "rested", now + 1_800.0)
        self.assertIsNotNone(t)
        self.assertGreater(t - now, TAU * math.log((LSTAR + 12.0 / TAU) / LSTAR))
        # 3. strong tired habit: its recovery overtakes gamma while gamma still rests on gamma_max
        dyn = _anchored(9.0 * LSTAR, N_HI, now, narrow=True)
        dyn.set_slow_weight("habit", 1.55, now=now, persist=False)
        for _ in range(2):
            dyn.record_activation("habit", now=now, persist=False)
        t = self._assert_first_crossing(dyn, "habit", now)
        self.assertIsNotNone(t)
        self.assertAlmostEqual(dyn.wake_threshold(t), N_HI, places=9)
        # 4. open-loop tension pulls a tagged branch across a rising gamma
        dyn = _anchored(2.0 * LSTAR, 1.02, now, narrow=True)
        node = {"name": "tagged", "tags": ["world", "explore"]}
        dyn.record_activation("tagged", now=now, persist=False)
        loops = [{"id": "u", "status": "active", "created_at": now - 30.0, "salience": 0.5,
                  "tau_seconds": 900.0, "tags": ["world", "explore"]}]
        t = self._assert_first_crossing(dyn, node, now, loops=loops)
        self.assertIsNotNone(t)
        # 5. a branch held at the weight floor never reaches gamma_min within the horizon
        dyn = _anchored(0.0, G_LO, now, narrow=True)
        dyn.tau_weight_recovery = 1e12
        dyn.set_slow_weight("floored", 0.1, now=now, persist=False)
        self.assertIsNone(self._assert_first_crossing(dyn, "floored", now, horizon=20_000.0))

    def test_not_before_returns_the_first_open_instant_after_a_refractory(self):
        now = 10_000.0
        dyn = _anchored(LSTAR + 12.0 / TAU, 0.95, now, narrow=True)
        dyn.ensure_node("rested", now=now)
        entry = dyn.next_threshold_crossing("rested", now=now + 1_800.0, threshold=None)
        # Asking for a later start than the natural entry returns that start (the gate is open by then).
        self.assertAlmostEqual(
            dyn.next_threshold_crossing("rested", now=now + 1_800.0, threshold=None, not_before=entry + 600.0),
            entry + 600.0, places=6,
        )
        # Asking for an earlier start still returns the natural entry.
        self.assertAlmostEqual(
            dyn.next_threshold_crossing("rested", now=now + 1_800.0, threshold=None, not_before=now + 2_400.0),
            entry, places=6,
        )


def _population(*, covered: tuple[str, ...] = ()) -> list[dict]:
    rows = [
        {"name": "mentions", "kind": "passive", "rate": 0.5 * LSTAR, "drive": 1.25},
        {"name": "world_noise", "kind": "passive", "rate": 6.0 * LSTAR, "drive": 1.10},
        {"name": "digest", "kind": "passive", "rate": 3.0 * LSTAR, "drive": 1.05},
        {"name": "idle_explore", "kind": "active", "rate": 4.0 * LSTAR, "drive": 0.95},
        {"name": "thread_followup", "kind": "active", "rate": 2.0 * LSTAR, "drive": 1.05},
    ]
    return [{**r, "covered": r["name"] in covered} for r in rows]


def _mean_field(pop: list[dict], lam0: float, gam0: float, *, total: float, step: float):
    """RK4 on the mean-field flow with the projected gamma; yields `(t, lambda, gamma)` each step."""
    def rhs(lam: float, gam: float) -> tuple[float, float]:
        field = expected_wake_rate(gam, pop)["total"]
        dg = KAPPA * (lam - LSTAR)
        if (gam >= G_HI and dg > 0.0) or (gam <= G_LO and dg < 0.0):
            dg = 0.0
        return (field - lam) / TAU, dg

    lam, gam = lam0, gam0
    yield 0.0, lam, gam
    n = round(total / step)
    for i in range(n):
        a1, b1 = rhs(lam, gam)
        a2, b2 = rhs(lam + 0.5 * step * a1, min(G_HI, max(G_LO, gam + 0.5 * step * b1)))
        a3, b3 = rhs(lam + 0.5 * step * a2, min(G_HI, max(G_LO, gam + 0.5 * step * b2)))
        a4, b4 = rhs(lam + step * a3, min(G_HI, max(G_LO, gam + step * b3)))
        lam = lam + step * (a1 + 2.0 * a2 + 2.0 * a3 + a4) / 6.0
        gam = min(G_HI, max(G_LO, gam + step * (b1 + 2.0 * b2 + 2.0 * b3 + b4) / 6.0))
        yield (i + 1) * step, lam, gam


class MeanFieldEquilibriumTests(TestCase):
    def test_field_is_strictly_decreasing_in_gamma(self):
        pop = _population()
        prev = None
        for i in range(141):
            g = G_LO - 0.2 + 0.01 * i
            cur = expected_wake_rate(g, pop)["total"]
            if prev is not None:
                self.assertLess(cur, prev)
            prev = cur

    def test_lyapunov_decreases_monotonically_from_high_and_low_states(self):
        pop = _population()
        g_star = equilibrium_threshold(pop, capacity=LSTAR)
        self.assertTrue(G_LO < g_star < G_HI)
        self.assertAlmostEqual(expected_wake_rate(g_star, pop)["total"], LSTAR, delta=1e-12)
        self.assertAlmostEqual(lyapunov_value(LSTAR, g_star, pop, capacity=LSTAR), 0.0, delta=1e-18)
        for label, lam0, gam0 in (("high", 8.0 * LSTAR, G_LO), ("low", 0.0, G_HI), ("boundary_low", 0.2 * LSTAR, G_LO)):
            prev_v = None
            v0 = lyapunov_value(lam0, gam0, pop, capacity=LSTAR)
            last = (lam0, gam0)
            for _t, lam, gam in _mean_field(pop, lam0, gam0, total=240_000.0, step=2.0):
                v = lyapunov_value(lam, gam, pop, capacity=LSTAR)
                self.assertGreaterEqual(v, -1e-18)
                if prev_v is not None:
                    self.assertLessEqual(v, prev_v + 1e-15 * max(1.0, v0), label)
                prev_v = v
                last = (lam, gam)
            self.assertAlmostEqual(last[0], LSTAR, delta=1e-9, msg=label)
            self.assertAlmostEqual(last[1], g_star, delta=1e-6, msg=label)
            self.assertLess(prev_v, 1e-9 * v0, label)

    def test_opportunity_bound_phase_drives_shadow_price_to_zero_in_finite_time(self):
        # Phase 2 (KKT complementary slackness): Lambda(gamma_0, S) < lambda_cap => mu -> 0
        # in finite time and lambda converges endogenously to Lambda(gamma_0, S).
        quiet_pop = [
            {"name": "rare_novelty", "kind": "active", "rate": 0.4 * LSTAR, "drive": 1.05},
        ]
        lam_nat = expected_wake_rate(G_LO, quiet_pop)["total"]
        self.assertLess(lam_nat, LSTAR)
        self.assertAlmostEqual(equilibrium_threshold(quiet_pop, capacity=LSTAR), G_LO, delta=1e-15)
        hit_zero_at = None
        last = (0.0, 0.0)
        for t, lam, gam in _mean_field(quiet_pop, 4.0 * LSTAR, 1.35, total=120_000.0, step=2.0):
            if hit_zero_at is None and gam <= G_LO + 1e-12:
                hit_zero_at = t
            last = (lam, gam)
        self.assertIsNotNone(hit_zero_at)
        self.assertLess(hit_zero_at, 60_000.0)
        self.assertAlmostEqual(last[1], G_LO, delta=1e-12)
        self.assertAlmostEqual(last[0], lam_nat, delta=1e-9)

    def test_enlarging_the_absorbed_set_lowers_gamma_and_shifts_rate_to_active(self):
        s1 = _population(covered=("digest",))
        s2 = _population(covered=("digest", "world_noise"))
        g1 = equilibrium_threshold(s1, capacity=LSTAR)
        *_, (_t, lam1, gam1) = _mean_field(s1, 3.0 * LSTAR, 1.0, total=240_000.0, step=2.0)
        self.assertAlmostEqual(lam1, LSTAR, delta=1e-9)
        self.assertAlmostEqual(gam1, g1, delta=1e-6)
        before = expected_wake_rate(gam1, s1)
        # Step: `world_noise` gets absorbed by a zero-model leaf while the system sits at equilibrium.
        dip = expected_wake_rate(gam1, s2)["total"]
        self.assertLess(dip, LSTAR)
        *_, (_t, lam2, gam2) = _mean_field(s2, lam1, gam1, total=240_000.0, step=2.0)
        g2 = equilibrium_threshold(s2, capacity=LSTAR)
        after = expected_wake_rate(gam2, s2)
        self.assertAlmostEqual(lam2, LSTAR, delta=1e-9)
        self.assertAlmostEqual(gam2, g2, delta=1e-6)
        self.assertLess(g2, g1 - 0.01)
        d_active = after["active"] - before["active"]
        d_passive = after["passive"] - before["passive"]
        self.assertGreater(d_active, 0.0)
        self.assertAlmostEqual(d_active, -d_passive, delta=1e-9)
        self.assertAlmostEqual(after["total"], before["total"], delta=1e-9)
        # Shadow-price cost also strictly falls once absorption relieves scarcity.
        c1 = wake_cost(lam1, capacity=LSTAR, shadow_price=gam1 - G_LO)
        c2 = wake_cost(lam2, capacity=LSTAR, shadow_price=gam2 - G_LO)
        self.assertLess(c2, c1)


class CostAndRewardTests(TestCase):
    def test_cost_is_strictly_increasing_in_rate_and_shadow_price_inside_unit_interval(self):
        prev = None
        for i in range(4001):
            lam = LSTAR * i / 100.0
            c = wake_cost(lam, capacity=LSTAR)
            self.assertTrue(0.0 < c < 1.0)
            if prev is not None:
                self.assertGreater(c, prev)
            prev = c
        self.assertAlmostEqual(wake_cost(0.0, capacity=LSTAR), 0.15, places=12)
        self.assertAlmostEqual(wake_cost(LSTAR, capacity=LSTAR), 0.5, places=12)
        self.assertLess(wake_cost(1e9, capacity=LSTAR), 0.85)
        # Strictly increasing in KKT shadow price mu and strictly decreasing in capacity.
        prev_mu = None
        for j in range(101):
            mu = 0.05 * j
            c_mu = wake_cost(LSTAR, capacity=LSTAR, shadow_price=mu)
            self.assertTrue(0.0 < c_mu < 1.0)
            if prev_mu is not None:
                self.assertGreater(c_mu, prev_mu)
            prev_mu = c_mu
        self.assertGreater(wake_cost(LSTAR, capacity=LSTAR), wake_cost(LSTAR, capacity=10.0 * LSTAR))

    def test_reward_sign_invariants_and_cost_follows_the_wake_rate(self):
        dyn = CognitiveDynamics(path=None, capacity_rate=LSTAR)
        t = 5_000.0
        last_cost = None
        for k in range(40):
            state = dyn.record_wake(t, woke=True, persist=False)
            self.assertAlmostEqual(dyn.marginal_cost(t), state["cost"], places=15)
            self.assertLess(dyn.net_reward(0, now=t), 0.0)
            self.assertGreater(dyn.net_reward(1, now=t), 0.0)
            self.assertAlmostEqual(dyn.net_reward(1, now=t) - dyn.net_reward(0, now=t), 1.0, places=12)
            if last_cost is not None:
                self.assertGreater(state["cost"], last_cost)
            last_cost = state["cost"]
            t += 20.0
        # Resting lowers the rate, hence the cost, hence a redundant wake costs less afterwards.
        busy = dyn.net_reward(0, now=t)
        rested = dyn.net_reward(0, now=t + 6.0 * 3600.0)
        self.assertGreater(rested, busy)
        self.assertLess(rested, 0.0)

    def test_reinforce_chain_accepts_the_chain_form_and_the_legacy_form(self):
        a = CognitiveDynamics(path=None)
        b = CognitiveDynamics(path=None)
        new = a.reinforce_chain(["leaf", "near", "far"], reward=-0.6, now=100.0, persist=False)
        old = b.reinforce_chain("leaf", ("near", "far"), net_value=-0.6, now=100.0, persist=False)
        self.assertEqual(set(new), {"leaf", "near", "far"})
        self.assertAlmostEqual(new["leaf"], old["target_weight"], places=12)
        self.assertAlmostEqual(new["near"], old["precursors"]["near"], places=12)
        self.assertAlmostEqual(new["far"], old["precursors"]["far"], places=12)
        self.assertLess(new["leaf"], new["near"])
        self.assertLess(new["near"], new["far"])
        self.assertEqual(a.reinforce_chain([], reward=1.0, now=1.0, persist=False), {})
        with self.assertRaises(TypeError):
            a.reinforce_chain(["leaf"], now=1.0, persist=False)


class EventLevelProcessTests(TestCase):
    def _run(self, pop: list[dict], *, hours: float, seed: int, lam0: float, gam0: float):
        """Opportunities arrive as a Poisson stream per branch; one passes with the same logistic
        probability the mean field uses, evaluated at the closed-form `gamma(t)`. A pass is a wake
        (`woke=True`: `lambda` jumps); anything else only advances time (`woke=False`)."""
        rng = random.Random(seed)
        live = [b for b in pop if not b.get("covered")]
        total_rate = sum(b["rate"] for b in live)
        dyn = _anchored(lam0, gam0, 1_000.0)
        t, end = 1_000.0, 1_000.0 + hours * 3600.0
        wakes = {"active": 0, "passive": 0}
        lam_integral = gam_integral = 0.0
        lam_max = 0.0
        on_bound = 0
        steps = 0
        half = 1_000.0 + 0.5 * hours * 3600.0
        while True:
            dt = rng.expovariate(total_rate)
            if t + dt > end:
                break
            before = dyn.equilibrium_state(t + dt)
            if t >= half:
                # exact integral of lambda over the gap; gamma by the trapezoid rule (smooth)
                lam_now = dyn.equilibrium_state(t)["lambda"]
                lam_integral += lam_now * TAU * (1.0 - math.exp(-dt / TAU))
                gam_integral += 0.5 * (dyn.wake_threshold(t) + before["gamma"]) * dt
            t += dt
            pick = rng.random() * total_rate
            for br in live:
                pick -= br["rate"]
                if pick <= 0.0:
                    break
            p = expected_wake_rate(before["gamma"], [br])["total"] / br["rate"]
            woke = rng.random() < p
            after = dyn.record_wake(t, woke=woke, node_name=br["name"], persist=False)
            if woke:
                wakes[br["kind"]] += 1
                self.assertAlmostEqual(after["lambda"] - before["lambda"], 1.0 / TAU, places=15)
            else:
                self.assertAlmostEqual(after["lambda"], before["lambda"], places=15)
            self.assertAlmostEqual(after["gamma"], before["gamma"], places=12)
            self.assertTrue(G_LO <= after["gamma"] <= G_HI)
            lam_max = max(lam_max, after["lambda"])
            if after["gamma"] in (G_LO, G_HI):
                on_bound += 1
            steps += 1
        span = end - half
        return {
            "dyn": dyn,
            "wakes": wakes,
            "lam_mean": lam_integral / span,
            "gam_mean": gam_integral / span,
            "lam_max": lam_max,
            "on_bound": on_bound,
            "steps": steps,
            "hours": hours,
        }

    def test_event_trajectory_is_bounded_and_settles_on_the_target_rate(self):
        pop = _population(covered=("digest",))
        g_star = equilibrium_threshold(pop, capacity=LSTAR)
        for seed, lam0, gam0 in ((7, 8.0 * LSTAR, G_LO), (11, 0.0, G_HI)):
            out = self._run(pop, hours=600.0, seed=seed, lam0=lam0, gam0=gam0)
            self.assertGreater(out["steps"], 10_000)
            # bounded: the estimator never runs away (each wake adds 1/tau, then decays)
            self.assertLess(out["lam_max"], 12.0 * LSTAR)
            # integral action: the long-run mean rate is the target, the threshold sits near gamma*
            self.assertAlmostEqual(out["lam_mean"] / LSTAR, 1.0, delta=0.05)
            self.assertAlmostEqual(out["gam_mean"], g_star, delta=0.03)
            total = out["wakes"]["active"] + out["wakes"]["passive"]
            self.assertAlmostEqual(total / (out["hours"] * 3600.0 * LSTAR), 1.0, delta=0.08)

    def test_event_trajectory_shifts_wakes_to_active_when_the_absorbed_set_grows(self):
        s1 = _population(covered=("digest",))
        s2 = _population(covered=("digest", "world_noise"))
        a = self._run(s1, hours=600.0, seed=3, lam0=LSTAR, gam0=equilibrium_threshold(s1, capacity=LSTAR))
        b = self._run(s2, hours=600.0, seed=3, lam0=LSTAR, gam0=equilibrium_threshold(s1, capacity=LSTAR))
        self.assertLess(b["gam_mean"], a["gam_mean"] - 0.02)
        self.assertAlmostEqual(b["lam_mean"] / LSTAR, 1.0, delta=0.05)
        share_a = a["wakes"]["active"] / max(1, a["wakes"]["active"] + a["wakes"]["passive"])
        share_b = b["wakes"]["active"] / max(1, b["wakes"]["active"] + b["wakes"]["passive"])
        self.assertGreater(share_b, share_a + 0.2)


def _tension_run(hours: float, **kw) -> dict:
    """Two self-paced branches whose drive is lifted by open-loop tension, ticked every minute the
    way the tree does: an idle loop that restarts at the last wake and an unread loop that grows
    with a world change every four minutes. The stronger branch wakes when its gate drive reaches
    `gamma(t)`. A third branch without tags (no tension) is only watched."""
    kw.setdefault("capacity_rate", LSTAR)
    dyn = CognitiveDynamics(path=None, **kw)
    t0 = 2_000_000.0
    idle = {"name": "idle_explore", "tags": ["idle", "rest", "explore"]}
    probe = {"name": "world_probe", "tags": ["world", "explore", "probe"]}
    plain = {"name": "plain_event"}
    last_act = t0 - 3_600.0
    unread: list[float] = []
    wakes: list[tuple[int, float]] = []
    gamma_peak = 0.0
    on_top = plain_open = ticks = 0
    for minute in range(int(hours * 60)):
        now = t0 + 60.0 * minute
        if minute % 4 == 0:
            unread.append(now)
        loops = [{"status": "incubating", "created_at": last_act, "salience": 0.42, "tau_seconds": 600.0,
                  "tags": ["idle", "body", "rest", "world", "explore"]}]
        if unread:
            loops.append({"status": "active", "created_at": min(unread),
                          "salience": min(0.65, 0.28 + 0.1 * len(unread)), "tau_seconds": 240.0,
                          "tags": ["world", "explore", "probe", "novelty"]})
        gamma = dyn.wake_threshold(now)
        gamma_peak = max(gamma_peak, gamma)
        ticks += 1
        on_top += gamma >= dyn.threshold_max - 1e-12
        plain_open += dyn.gate_drive(plain, now=now, precise=True) >= gamma
        drive, node = max(
            ((dyn.gate_drive(n, now=now, loops=loops, precise=True), n) for n in (idle, probe)),
            key=lambda c: c[0],
        )
        if drive >= gamma:
            dyn.record_activation(node["name"], now=now, persist=False)
            dyn.record_wake(now, woke=True, node_name=node["name"], persist=False)
            wakes.append((minute, drive))
            last_act = now
            unread.clear()
    second_half = [w for w in wakes if w[0] >= hours * 30]
    return {
        "dyn": dyn,
        "rate_second_half": len(second_half) / (hours * 1800.0),
        "drive_peak": max(w[1] for w in wakes),
        "gamma_peak": gamma_peak,
        "share_on_top": on_top / ticks,
        "share_plain_open": plain_open / ticks,
    }


class GateBoundTests(TestCase):
    def test_gamma_max_is_above_every_reachable_gate_drive(self):
        dyn = CognitiveDynamics(path=None)
        self.assertEqual(dyn.threshold_max, DEFAULT_THRESHOLD_MAX)
        self.assertGreater(dyn.threshold_max, GATE_DRIVE_SUPREMUM)
        rng = random.Random(20261219)
        now = 700_000.0
        tags = ["world", "explore", "probe", "idle"]
        worst = -math.inf
        for i in range(2_000):
            name = f"n{i}"
            node = {"name": name, "tags": rng.sample(tags, rng.randint(0, 4))}
            # asked-for weights far outside the clip, fatigue from 0 to 3 firings, any rest since
            dyn.set_slow_weight(name, rng.uniform(-1.0, 5.0), now=now, persist=False)
            for _ in range(rng.randint(0, 3)):
                dyn.record_activation(name, now=now, persist=False)
            loops = [
                {"status": rng.choice(["active", "incubating"]), "created_at": now - rng.uniform(0.0, 1e6),
                 "salience": rng.uniform(0.0, 50.0), "tau_seconds": rng.uniform(1.0, 7_200.0),
                 "tags": rng.sample(tags, rng.randint(1, 4))}
                for _ in range(rng.randint(0, 5))
            ]
            at = now + rng.uniform(0.0, 200_000.0)
            drive = dyn.gate_drive(node, now=at, loops=loops, precise=True)
            worst = max(worst, drive)
            self.assertLessEqual(drive, GATE_DRIVE_SUPREMUM + 1e-12, (name, drive))
        # repeated maximal reward cannot push a weight, and with it the drive, past the bound
        for k in range(200):
            dyn.reinforce_chain(["habit"], reward=1.5, now=now + k, persist=False)
        strong = {"name": "habit", "tags": ["world"]}
        flood = [{"status": "active", "created_at": now - 1e7, "salience": 100.0, "tau_seconds": 60.0,
                  "tags": ["world"]}]
        top = dyn.gate_drive(strong, now=now + 1e6, loops=flood, precise=True)
        # the bound is attained (weight on its clip, fatigue gone, tension on its cap), so it is the
        # least one; and a threshold resting on gamma_max shuts even that branch
        self.assertAlmostEqual(top, GATE_DRIVE_SUPREMUM, places=9)
        self.assertGreater(worst, 0.9 * GATE_DRIVE_SUPREMUM)
        shut = _anchored(5.0 * LSTAR, G_HI, now)
        for k in range(200):
            shut.reinforce_chain(["habit"], reward=1.5, now=now + k, persist=False)
        self.assertLess(shut.gate_drive(strong, now=now + 300.0, loops=flood, precise=True), shut.wake_threshold(now + 300.0))

    def test_tension_lifted_branches_meet_an_interior_threshold_not_a_saturated_one(self):
        # A band that ends below the reachable drive (the earlier 1.3): the threshold sits on its
        # upper bound, tension carries the branches across it, and the rate stays above target.
        narrow = _tension_run(24.0, threshold_max=N_HI, threshold_gain=N_KAPPA)
        self.assertGreater(narrow["drive_peak"], N_HI)
        self.assertGreater(narrow["share_on_top"], 0.5)
        self.assertGreater(narrow["rate_second_half"], 1.5 * LSTAR)
        # The shipped band: same run, the threshold settles strictly inside and the rate on target.
        out = _tension_run(24.0)
        self.assertEqual(out["share_on_top"], 0.0)
        self.assertLess(out["gamma_peak"], GATE_DRIVE_SUPREMUM)
        self.assertAlmostEqual(out["rate_second_half"] / LSTAR, 1.0, delta=0.1)
        # The threshold now sits above a rested branch that has no tension to lift it.
        self.assertGreater(out["dyn"].wake_threshold(2_000_000.0 + 24.0 * 3_600.0), 1.0)
        self.assertLess(out["share_plain_open"], 0.1)

    def test_a_snapshot_saved_on_the_earlier_upper_bound_keeps_working(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "tree-dynamics.json"
            t0 = 400_000.0
            for stored, loaded in ((1.3, 1.3), (9.9, G_HI)):
                path.write_text(json.dumps({"format": 1, "states": {}, "equilibrium": {
                    "wake_rate": 2.0 * LSTAR, "threshold": stored, "updated_at": t0, "wake_count": 40,
                }}), encoding="utf-8")
                dyn = CognitiveDynamics(path=path, capacity_rate=LSTAR)
                self.assertAlmostEqual(dyn.wake_threshold(t0), loaded, places=12)
                # no longer pinned: above-target rate keeps raising a threshold loaded at 1.3
                if stored == 1.3:
                    self.assertGreater(dyn.wake_threshold(t0 + 600.0), 1.3)
                # and a quiet stretch brings either one back down to open
                self.assertAlmostEqual(dyn.wake_threshold(t0 + 20.0 * 3_600.0), G_LO, places=12)


class PersistenceAndCompatibilityTests(TestCase):
    def test_state_survives_a_reload_and_lives_outside_the_git_tree(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "tree-dynamics.json"
            dyn = CognitiveDynamics(path=path, capacity_rate=LSTAR)
            t0 = 300_000.0
            dyn.record_wake(t0, woke=True, node_name="active_idle", persist=True)
            dyn.record_wake(t0 + 90.0, woke=True, persist=True)
            snap = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(snap["equilibrium"]["wake_count"], 2)
            self.assertNotIn(".git", path.parts)
            again = CognitiveDynamics(path=path)
            for dt in (90.0, 900.0, 7_200.0, 60_000.0):
                a = dyn.equilibrium_state(t0 + dt)
                b = again.equilibrium_state(t0 + dt)
                self.assertEqual(
                    set(a),
                    {"lambda", "gamma", "mu", "lambda_cap", "lambda_star", "cost", "regime", "binding_source"},
                )
                self.assertAlmostEqual(a["lambda"], b["lambda"], places=15)
                self.assertAlmostEqual(a["gamma"], b["gamma"], places=12)
            clone = dyn.clone_memory()
            clone.record_wake(t0 + 100.0, woke=True, persist=True)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["equilibrium"]["wake_count"], 2)

    def test_a_snapshot_without_the_homeostat_loads_at_zero_rate_and_zero_shadow_price(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "tree-dynamics.json"
            path.write_text(json.dumps({"format": 1, "states": {"x": {"slow_weight": 1.2}}}), encoding="utf-8")
            dyn = CognitiveDynamics(path=path)
            state = dyn.equilibrium_state(42_000.0)
            self.assertAlmostEqual(state["lambda"], 0.0, places=15)
            self.assertAlmostEqual(state["gamma"], G_LO, places=15)
            self.assertAlmostEqual(state["mu"], 0.0, places=15)
            self.assertEqual(state["regime"], "opportunity_bound")
            self.assertEqual(state["binding_source"], "serial")
            self.assertAlmostEqual(state["lambda_cap"], DEFAULT_SERIAL_CAPACITY_RATE, places=12)
            self.assertAlmostEqual(dyn.state_of("x").slow_weight, 1.2, places=12)
            later = dyn.equilibrium_state(42_000.0 + 3_600.0)
            self.assertAlmostEqual(later["lambda"], 0.0, places=15)
            self.assertAlmostEqual(later["gamma"], G_LO, places=15)

    def test_default_state_starts_open_and_tightens_only_on_evidence(self):
        """Upgrading an existing tree must not shut its branches: the first observed threshold is
        `gamma_min`, it stays there while the wake rate is at or below capacity, and it rises only
        under a sustained rate above capacity, then comes back."""
        t0 = 900_000.0
        dyn = CognitiveDynamics(path=None, capacity_rate=LSTAR)
        self.assertAlmostEqual(dyn.wake_threshold(t0), G_LO, places=15)
        for name, weight in (("habit", 1.4), ("plain", 1.0), ("worn", 0.816), ("weak", 0.62)):
            dyn.set_slow_weight(name, weight, now=t0, persist=False)
            self.assertGreaterEqual(dyn.gate_drive(name, now=t0, precise=True), dyn.wake_threshold(t0), name)
            self.assertIsNone(dyn.next_threshold_crossing(name, now=t0, threshold=None), name)
        # a branch that has just fired once is still above the open threshold five minutes later
        dyn.record_activation("plain", now=t0, persist=False)
        self.assertGreaterEqual(dyn.gate_drive("plain", now=t0 + 300.0, precise=True), dyn.wake_threshold(t0 + 300.0))
        # no wakes for a day: nothing moves
        self.assertAlmostEqual(dyn.wake_threshold(t0 + 86_400.0), G_LO, places=15)
        # waking exactly at the capacity rate for six hours barely lifts it
        at_target = CognitiveDynamics(path=None, capacity_rate=LSTAR)
        for k in range(18):
            at_target.record_wake(t0 + 1_200.0 * k, woke=True, persist=False)
        self.assertLess(at_target.wake_threshold(t0 + 6.0 * 3_600.0), G_LO + 0.06)
        # three times the capacity rate for six hours tightens it well above a rested default branch
        busy = CognitiveDynamics(path=None, capacity_rate=LSTAR)
        for k in range(54):
            busy.record_wake(t0 + 400.0 * k, woke=True, persist=False)
        peak = busy.wake_threshold(t0 + 6.0 * 3_600.0)
        self.assertGreater(peak, 1.0)
        self.assertLessEqual(peak, G_HI)
        # and a quiet day brings it back down to open
        self.assertAlmostEqual(busy.wake_threshold(t0 + 30.0 * 3_600.0), G_LO, places=12)

    def test_numeric_threshold_calls_keep_their_old_behaviour(self):
        now = 5_000.0
        dyn = CognitiveDynamics(path=None, capacity_rate=LSTAR, threshold_initial=1.1)
        dyn.record_activation("x", now=now, persist=False)
        for _ in range(30):
            dyn.record_wake(now, woke=True, persist=False)
        busy = dyn.next_threshold_crossing("x", threshold=REFRACTORY_THRESHOLD, now=now, include_activation=False)
        plain = CognitiveDynamics(path=None, capacity_rate=LSTAR)
        plain.record_activation("x", now=now, persist=False)
        calm = plain.next_threshold_crossing("x", threshold=REFRACTORY_THRESHOLD, now=now, include_activation=False)
        self.assertIsNotNone(calm)
        self.assertAlmostEqual(busy, calm, places=9)
        self.assertAlmostEqual(
            dyn.effective_drive("x", now=now + 60.0), plain.effective_drive("x", now=now + 60.0), places=12,
        )
        # the moving threshold only enters when no number is given
        self.assertGreater(dyn.next_threshold_crossing("x", now=now, threshold=None), busy)


class KKTPhysicalCapacityAndAIMDTests(TestCase):
    def test_no_hardcoded_three_per_hour_constant_in_dynamics_module(self):
        import harness_agent.tree.dynamics as dyn_mod

        self.assertFalse(hasattr(dyn_mod, "DEFAULT_TARGET_WAKE_RATE"))
        dyn = CognitiveDynamics(path=None)
        eq = dyn.equilibrium_state(1_000.0)
        self.assertEqual(eq["binding_source"], "serial")
        self.assertAlmostEqual(eq["lambda_cap"], 1.0 / DEFAULT_TURN_SECONDS, places=12)
        self.assertEqual(eq["mu"], 0.0)
        self.assertEqual(eq["regime"], "opportunity_bound")

    def test_budget_and_calls_derive_live_physical_capacity(self):
        dyn = CognitiveDynamics(path=None)
        t = 10_000.0
        # 1. Priced API: $5 budget, $1 reserve, $0 spent, $0.10/wake, 10h remaining -> 4.0 wakes/h
        eq = dyn.sync_capacity(
            t,
            daily_budget=5.0,
            reserve=1.0,
            spent_usd=0.0,
            seconds_left_today=10.0 * 3600.0,
            recent_costs_usd=[0.10, 0.10],
        )
        self.assertEqual(eq["binding_source"], "budget")
        self.assertAlmostEqual(eq["lambda_cap"] * 3600.0, 4.0, places=6)
        # Raising daily budget to $21 immediately raises lambda_cap to 20.0 wakes/h
        eq_high = dyn.sync_capacity(
            t + 60.0,
            daily_budget=21.0,
            reserve=1.0,
            spent_usd=0.0,
            seconds_left_today=10.0 * 3600.0,
        )
        self.assertEqual(eq_high["binding_source"], "budget")
        self.assertAlmostEqual(eq_high["lambda_cap"] * 3600.0, 20.0, places=6)
        # 2. Unpriced daily call cap tighter than budget binds automatically
        eq_calls = dyn.sync_capacity(
            t + 120.0,
            daily_budget=21.0,
            reserve=1.0,
            spent_usd=0.0,
            daily_calls=48,
            unpriced_calls=0,
            seconds_left_today=24.0 * 3600.0,
        )
        self.assertEqual(eq_calls["binding_source"], "calls")
        self.assertAlmostEqual(eq_calls["lambda_cap"] * 3600.0, 2.0, places=6)
        # 3. Switching to an unlimited subscription (both 0) drops artificial bounds back to serial
        eq_unlim = dyn.sync_capacity(t + 180.0, daily_budget=0.0, daily_calls=0)
        self.assertEqual(eq_unlim["binding_source"], "serial")
        self.assertAlmostEqual(eq_unlim["lambda_cap"], 1.0 / DEFAULT_TURN_SECONDS, places=12)

    def test_subscription_aimd_discovers_unknown_hidden_rate_limits_across_tiers(self):
        def simulate_hidden_tier(hidden_per_hour: float) -> dict[str, float]:
            hidden_rate = hidden_per_hour / 3600.0
            dyn = CognitiveDynamics(path=None, initial_turn_seconds=20.0)
            t = 100_000.0
            accepted = 0
            throttled = 0
            # 120h simulated subscription run where demand wants up to 40/h (every 90s)
            for step in range(4_800):
                t += 90.0
                eq = dyn.equilibrium_state(t)
                # Demand branch with drive 1.15 competes against live threshold gamma(t)
                if 1.15 < eq["gamma"]:
                    continue
                after = dyn.record_wake(t, woke=True, persist=False)
                if after["lambda"] > hidden_rate:
                    dyn.record_congestion(t, persist=False)
                    throttled += 1
                else:
                    dyn.record_turn_metrics(t, duration_seconds=20.0, persist=False)
                    accepted += 1
            final = dyn.equilibrium_state(t)
            return {
                "aimd_per_hour": final["lambda_cap"] * 3600.0,
                "binding": final["binding_source"],
                "accepted_per_hour": accepted / 120.0,
                "throttled": throttled,
            }

        pro = simulate_hidden_tier(5.0)
        max_tier = simulate_hidden_tier(18.0)
        self.assertEqual(pro["binding"], "aimd")
        self.assertEqual(max_tier["binding"], "aimd")
        # Both tiers self-discover their hidden capacity without any hardcoded rate constant
        self.assertGreater(pro["aimd_per_hour"], 0.4 * 5.0)
        self.assertLessEqual(pro["aimd_per_hour"], 1.1 * 5.0)
        self.assertGreater(max_tier["aimd_per_hour"], 2.0 * pro["aimd_per_hour"])
        self.assertLessEqual(max_tier["aimd_per_hour"], 1.1 * 18.0)
        self.assertGreater(max_tier["accepted_per_hour"], 2.0 * pro["accepted_per_hour"])

    def test_opportunity_bound_branches_self_tune_to_world_novelty_rate(self):
        # Unlimited local compute (mu = 0): fast-changing world keeps high weight & short cadence,
        # dead world (p = 0) gets negative reward r = -c_0 and suppresses itself below gamma_0.
        dyn = CognitiveDynamics(path=None)
        t = 50_000.0
        for _step in range(80):
            t += 120.0
            dyn.record_activation("alive_world", now=t, persist=False)
            dyn.record_activation("dead_world", now=t, persist=False)
            r_alive = dyn.net_reward(1, now=t)
            r_dead = dyn.net_reward(0, now=t)
            self.assertAlmostEqual(r_alive, 1.0 - DEFAULT_COST_MIN, delta=0.02)
            self.assertAlmostEqual(r_dead, -DEFAULT_COST_MIN, delta=0.02)
            dyn.reinforce_chain(["alive_world"], reward=r_alive, now=t, persist=False)
            dyn.reinforce_chain(["dead_world"], reward=r_dead, now=t, persist=False)
        self.assertEqual(dyn.equilibrium_state(t)["mu"], 0.0)
        # Even after local fatigue fully decays, alive stays well above gamma_0 and dead stays suppressed below gamma_0.
        rested_t = t + 3_600.0
        self.assertGreater(dyn.gate_drive("alive_world", now=rested_t, precise=True), dyn.wake_threshold(rested_t))
        self.assertLess(dyn.gate_drive("dead_world", now=rested_t, precise=True), dyn.wake_threshold(rested_t))

    def test_real_life_runtime_wires_budget_turn_metrics_and_429_aimd(self):
        import os
        from unittest.mock import patch
        from harness_agent.memory import state as agent_state
        from harness_agent.runtime.life import Life

        now_box = [1_700_000_000.0]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            with patch.dict(os.environ, {"HARNESS_HOME": tmp, "HARNESS_DATA": tmp}):
                ident = agent_state.create("kkt-live-wire")
                life = Life(ident, clock=lambda: now_box[0], orient_on_start=False)
                try:
                    # 1. Pure read_only snapshot does not mutate dynamics
                    life._budget_snapshot(now_box[0], settings={"daily_calls": 48}, read_only=True)
                    self.assertEqual(life.tree.dynamics.equilibrium_state(now_box[0])["binding_source"], "serial")

                    # 2. Live snapshot syncs daily_calls into physical capacity
                    life._budget_snapshot(now_box[0], settings={"daily_calls": 48}, read_only=False)
                    eq_calls = life.tree.dynamics.equilibrium_state(now_box[0])
                    self.assertEqual(eq_calls["binding_source"], "calls")
                    self.assertGreater(eq_calls["lambda_cap"], 0.0)

                    # 3. Completed turn updates real physical turn duration & cost EMA
                    started = now_box[0]
                    now_box[0] += 45.0
                    life._record_capacity_turn_metrics(started, {"usage": {"cost_usd": 0.12}})
                    self.assertAlmostEqual(life.tree.dynamics._cap.mean_turn_seconds, 45.0, places=6)
                    self.assertAlmostEqual(life.tree.dynamics._cap.mean_cost_usd, 0.12, places=6)

                    # 4. Real 429 error with retry-after triggers AIMD congestion backoff & persists
                    life.tree.dynamics.sync_capacity(now_box[0], daily_budget=0.0, daily_calls=0)
                    life.tree.dynamics.record_wake(now_box[0], woke=True, persist=True)
                    life._record_capacity_congestion(
                        RuntimeError("Provider HTTP 429: rate limit exceeded; retry-after: 120"),
                        now=now_box[0],
                    )
                    eq_429 = life.tree.dynamics.equilibrium_state(now_box[0])
                    self.assertEqual(eq_429["binding_source"], "aimd")
                    expected_cap = DEFAULT_AIMD_BETA * min(
                        1.0 / 45.0,
                        life.tree.dynamics._eq.wake_rate,
                        1.0 / (45.0 + 120.0),
                    )
                    self.assertAlmostEqual(eq_429["lambda_cap"], expected_cap, places=9)
                    # Survives reload from disk
                    reloaded = CognitiveDynamics(path=life.tree.dynamics_path)
                    self.assertEqual(reloaded.equilibrium_state(now_box[0])["binding_source"], "aimd")
                    self.assertAlmostEqual(reloaded.equilibrium_state(now_box[0])["lambda_cap"], expected_cap, places=9)
                finally:
                    life.close()
