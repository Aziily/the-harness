"""Two-timescale cognitive dynamics for modulated Behavior Tree selectors.

Every Behavior Tree node `u` carries continuous state evaluated analytically at any
timestamp `t` with zero polling timers:

  1. Slow weight `w(u) in [0.1, 2.0]` (long-term habit reliability):
     Updated gently from real outcomes (`reinforce`). Momentary fast fatigue never
     erases a strong slow weight.
  2. Fast activation `a(u, t) in [-1.0, 1.0]` and fatigue `f(u, t) in [0.0, 1.5]`:
     Analytically decayed between ticks:
         a(u, t) = a(u, t0) * exp(-(t - t0) / tau_a)
         f(u, t) = f(u, t0) * exp(-(t - t0) / tau_f)
     Firing a node adds calibrated activation (`0.22`) and stronger local fatigue (`0.58`)
     so repeated identical situations rotate naturally across competing branches while
     positive hysteresis (`0.08`) prevents micro-jitter chatter.
  3. Signed sparse lateral coupling `E(u -> v) in [-1.0, 1.0]`:
     Positive edges spread associative excitation; negative edges express lateral
     inhibition without overwriting explicit negative links during Hebbian co-activation.
  4. Exact O(1) flip clock (`next_threshold_crossing`, `next_selector_crossover`):
     Recursive Rolle bracketing + bisection over finite real exponential polynomials,
     catching arbitrarily narrow rebound windows with zero polling.
  5. Spontaneous recovery: a slow weight pushed below the neutral baseline by negative
     outcomes relaxes back analytically, `w(t) = 1 - (1 - w0) * exp(-dt / tau_w)`, so one noisy
     verdict cannot starve a generic branch forever while repeated evidence still holds it down.
     Weights above baseline (earned habits) do not decay.
  6. Soft refractory period: a node declaring `decorator.refractory = R` gets a fatigue time
     constant chosen so that, from rest, its recovery `1 + tension - gamma*f` climbs back to
     `REFRACTORY_THRESHOLD` after `R` seconds (`tau_for_refractory`). Recovery is measured
     against the neutral baseline, not the slow weight: a strong habit must not fire back-to-back
     and a weak one is not silenced by the gate (weight ranks siblings and feeds `drive_gte`). A refractory only ever
     lengthens recovery: below the natural fatigue recovery (~37 min at the defaults) the node
     keeps its natural fatigue time constant, so a short debounce never makes it more eager. Fast activation is
     deliberately excluded from this gate: it ranks siblings, but a node's own afterglow or a
     partner's lateral excitation must not cut its recovery short (that loop runs away). Open-loop
     tension and the slow weight shift the real re-entry time; the flip clock solves it exactly.
  7. Causal credit only flows through nodes that act: zero-cost posture/silence nodes
     (`passive_nodes`) are excluded from precursor credit in `reinforce_chain`.
  8. KKT primal-dual wake-rate homeostasis (one global pair, evaluated in closed form between events):
     the wake rate `lambda(t)` is an exponentially weighted count of wakes (each wake adds
     `1/tau_lambda`, then it decays), and the resource shadow price `mu(t) = gamma(t) - gamma_0 >= 0`
     integrates capacity pressure against the live physical ceiling `lambda_cap(t)` (derived from
     real accounting budget/calls, online AIMD subscription rate-limit feedback, and serial turn
     duration — zero hardcoded wake-rate quota):
         lambda(t) = lambda0 * exp(-dt / tau_lambda)
         d mu / dt = Pi_{[0, mu_max]}(kappa * (lambda - lambda_cap))
         gamma(t)  = gamma_0 + mu(t)
     as a projected dynamics: on a bound `gamma` stays there only while the drift points outward
     and leaves at the exact instant the drift reverses (`_threshold_segments`). In the
     resource-bound phase (`Lambda(gamma_0, S) > lambda_cap`), `mu*(S) > 0` and total wake rate
     conserves at `lambda_cap`; in the opportunity-bound phase (`Lambda(gamma_0, S) <= lambda_cap`),
     `mu(t)` hits `0` in finite time and wake rate settles endogenously at `Lambda(gamma_0, S)`.
     `gamma_max` sits above every reachable gate drive, so on the upper bound no gated branch can
     pass. A self-paced wake branch competes when its gate drive `D_b = w_b - gamma_f * f_b + tension_b`
     reaches `gamma(t)`; `next_threshold_crossing(node, now=..., threshold=None)` solves `D_b(t) = gamma(t)`
     exactly (exponential polynomial plus a linear term, per `gamma` segment). The marginal cost of
     one more wake rises with both shadow price `mu` and load `lambda / lambda_cap`:
         u = mu / mu_0 + lambda / lambda_cap,   c(lambda, mu) = c_min + (c_max - c_min) * u / (1 + u)
     and the single reward of a settled wake is `r = y - c(lambda, mu)`.

Runtime state persists strictly OUTSIDE `<identity>/tree/.git/` in
`<identity>/tree-dynamics.json`, keeping the native Git working tree 100% clean.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import threading
import time
from typing import Any, Iterable, Sequence

from harness.sdk import atomic_read_text, atomic_write

DYNAMICS_FORMAT = 1
DYNAMICS_FILENAME = "tree-dynamics.json"

HYSTERESIS_MARGIN = 0.08
DEFAULT_ACTIVATION_BOOST = 0.22
DEFAULT_FATIGUE_GAIN = 0.58
DEFAULT_BETA_ACTIVATION = 0.65
DEFAULT_GAMMA_FATIGUE = 0.55
DEFAULT_SPREAD_ALPHA = 0.35
DEFAULT_TAU_ACTIVATION = 900.0
DEFAULT_TAU_FATIGUE = 1200.0
DEFAULT_MAX_OUT_DEGREE = 16
SLOW_WEIGHT_BASELINE = 1.0
SLOW_WEIGHT_MIN = 0.1
SLOW_WEIGHT_MAX = 2.0
# Open-loop tension on a node is `min(LOOP_TENSION_CAP, sum) * (FLOOR + SLOPE * w)`.
LOOP_TENSION_CAP = 1.5
LOOP_TENSION_WEIGHT_FLOOR = 0.4
LOOP_TENSION_WEIGHT_SLOPE = 0.6
# Least upper bound of the gate drive `D_b = w - gamma_f * f + tension` over every state the
# dynamics can hold: weight on its upper clip, no fatigue, tension on its cap.
GATE_DRIVE_SUPREMUM = SLOW_WEIGHT_MAX + LOOP_TENSION_CAP * (
    LOOP_TENSION_WEIGHT_FLOOR + LOOP_TENSION_WEIGHT_SLOPE * SLOW_WEIGHT_MAX
)
DEFAULT_TAU_WEIGHT_RECOVERY = 21600.0
REFRACTORY_THRESHOLD = 0.95
DEFAULT_FLIP_HORIZON = 86400.0

# KKT primal-dual wake-rate homeostasis (lambda, mu = gamma - gamma_0). Rates are wakes per second.
DEFAULT_TAU_WAKE_RATE = 3600.0
# Physical serial execution prior before the first turn duration is measured (1 wake per turn).
DEFAULT_TURN_SECONDS = 60.0
DEFAULT_SERIAL_CAPACITY_RATE = 1.0 / DEFAULT_TURN_SECONDS
MIN_CAPACITY_RATE = 1.0 / 86400.0
DEFAULT_AIMD_BETA = 0.75
DEFAULT_AIMD_PROBE_SCALE = 0.25
DEFAULT_SHADOW_PRICE_SCALE = 1.0
DEFAULT_EMA_ALPHA = 0.2
# kappa: scales the shadow-price integral `d mu / dt = kappa * (lambda - lambda_cap)`.
DEFAULT_THRESHOLD_GAIN = 0.1
DEFAULT_THRESHOLD_MIN = 0.6
# gamma_max sits above every reachable gate drive, so on the upper bound no gated branch can
# pass: the gated wake rate there is zero by construction and the equilibrium threshold is
# interior whenever the wakes that bypass the gate stay below the physical capacity ceiling.
DEFAULT_THRESHOLD_MAX = round(GATE_DRIVE_SUPREMUM + 0.1, 6)
# Start at zero shadow price (mu = 0, gamma = gamma_0) and tighten only on capacity pressure.
DEFAULT_THRESHOLD_INITIAL = DEFAULT_THRESHOLD_MIN
DEFAULT_COST_MIN = 0.15
DEFAULT_COST_MAX = 0.85
DEFAULT_RATE_DISPERSION = 0.05


def tau_for_refractory(
    refractory_seconds: float,
    *,
    threshold: float = REFRACTORY_THRESHOLD,
    gamma_fatigue: float = DEFAULT_GAMMA_FATIGUE,
    fatigue_gain: float = DEFAULT_FATIGUE_GAIN,
) -> float:
    """Fatigue time constant `tau_f` such that a node fired once from rest (w = baseline,
    f = fatigue_gain, no tension) recovers exactly to `threshold` after `refractory_seconds`.

    Solves `w - gamma*gain*exp(-R/tau_f) = threshold` in closed form."""
    r = max(1.0, float(refractory_seconds))
    dip = gamma_fatigue * fatigue_gain
    rhs = SLOW_WEIGHT_BASELINE - float(threshold)
    if rhs <= 0.0 or rhs >= dip:
        return max(1.0, r)
    return max(1.0, r / math.log(dip / rhs))


@dataclass
class NodeDynamicsState:
    slow_weight: float = 1.0
    fast_activation: float = 0.0
    fatigue: float = 0.0
    updated_at: float = 0.0
    tau_activation: float = DEFAULT_TAU_ACTIVATION
    tau_fatigue: float = DEFAULT_TAU_FATIGUE
    fire_count: int = 0


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def _node_name(node: Any) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        return str(node.get("name") or "")
    return str(getattr(node, "name", "") or "")


def _node_tags(node: Any) -> tuple[str, ...]:
    raw: Any = None
    if isinstance(node, dict):
        raw = node.get("tags")
    elif not isinstance(node, str):
        raw = getattr(node, "tags", None)
    if not raw or not isinstance(raw, (list, tuple, set, frozenset)):
        return ()
    return tuple(str(t).strip().lower() for t in raw if str(t).strip())


def _node_order(node: Any) -> float:
    if isinstance(node, dict):
        val = node.get("order")
        return float(val) if val is not None else 100.0
    val = getattr(node, "order", None)
    return float(val) if val is not None else 100.0


def _loop_field(loop: Any, key: str, default: Any = None) -> Any:
    if isinstance(loop, dict):
        return loop.get(key, default)
    return getattr(loop, key, default)


def _eval_exp_poly(terms: list[tuple[float, float]], c0: float, tau: float) -> float:
    """Evaluate sum_k c_k * exp(-mu_k * tau) - c0."""
    val = -c0
    for c, mu in terms:
        val += c * math.exp(-mu * tau)
    return val


def _all_positive_roots_exp_poly(
    terms: list[tuple[float, float]],
    c0: float,
    *,
    max_tau: float,
    tol: float = 1e-11,
) -> list[float]:
    """Exact O(1) root finder for finite real exponential polynomials via recursive Rolle bracketing.

    Guarantees zero missed narrow rebound windows over arbitrarily large horizons.
    """
    if max_tau <= tol:
        return []
    merged: dict[float, float] = {}
    for c, mu in terms:
        if abs(c) <= 1e-15 or mu < 0.0:
            continue
        merged[mu] = merged.get(mu, 0.0) + c
    clean = [(c, mu) for mu, c in merged.items() if abs(c) > 1e-15]
    if not clean:
        return []

    if len(clean) == 1:
        c, mu = clean[0]
        if mu <= 0.0 or c0 == 0.0 or c * c0 <= 0.0:
            return []
        ratio = c0 / c
        if 0.0 < ratio < 1.0:
            t = -math.log(ratio) / mu
            return [t] if tol < t <= max_tau else []
        return []

    clean.sort(key=lambda item: item[1])
    if abs(c0) <= 1e-15:
        mu0 = clean[0][1]
        c_const = -clean[0][0]
        shifted = [(c, mu - mu0) for c, mu in clean[1:]]
        return _all_positive_roots_exp_poly(shifted, c_const, max_tau=max_tau, tol=tol)

    deriv = [(-c * mu, mu) for c, mu in clean if mu > 0.0]
    crit_points: list[float] = []
    if len(deriv) >= 2:
        mu0 = deriv[0][1]
        c_const = -deriv[0][0]
        shifted = [(c, mu - mu0) for c, mu in deriv[1:]]
        crit_points = _all_positive_roots_exp_poly(shifted, c_const, max_tau=max_tau, tol=tol)

    knots = [0.0] + [t for t in crit_points if tol < t < max_tau] + [max_tau]
    roots: list[float] = []
    for left, right in zip(knots, knots[1:]):
        if right <= left:
            continue
        f_l = _eval_exp_poly(clean, c0, left)
        f_r = _eval_exp_poly(clean, c0, right)
        if abs(f_r) <= tol and right > tol:
            roots.append(right)
            continue
        if abs(f_l) <= tol:
            eps = min(1e-9, 0.01 * (right - left))
            f_l = _eval_exp_poly(clean, c0, left + eps)
            left = left + eps
        if f_l * f_r < 0.0:
            lo, hi = left, right
            v_lo = f_l
            for _ in range(72):
                mid = 0.5 * (lo + hi)
                v_mid = _eval_exp_poly(clean, c0, mid)
                if abs(v_mid) <= tol or (hi - lo) <= tol * max(1.0, mid):
                    lo = hi = mid
                    break
                if v_lo * v_mid <= 0.0:
                    hi = mid
                else:
                    lo = mid
                    v_lo = v_mid
            root = 0.5 * (lo + hi)
            if tol < root <= max_tau:
                roots.append(root)
    roots.sort()
    dedup: list[float] = []
    for r in roots:
        if not dedup or abs(r - dedup[-1]) > 1e-8:
            dedup.append(r)
    return dedup


def _all_positive_roots_exp_poly_linear(
    terms: list[tuple[float, float]],
    slope: float,
    c0: float,
    *,
    max_tau: float,
    tol: float = 1e-11,
) -> list[float]:
    """All roots in `(0, max_tau]` of `g(tau) = sum_k c_k * exp(-mu_k * tau) + slope * tau - c0`.

    `g'` is an exponential polynomial minus a constant, so its zeros come from
    `_all_positive_roots_exp_poly`; `g` is monotone between consecutive critical points and
    each bracket holds at most one root (Rolle), found by bisection. No polling, no missed
    narrow window."""
    if max_tau <= tol:
        return []
    if abs(slope) <= 1e-18:
        return _all_positive_roots_exp_poly(terms, c0, max_tau=max_tau, tol=tol)
    const = -float(c0)
    merged: dict[float, float] = {}
    for c, mu in terms:
        if abs(c) <= 1e-15 or mu < 0.0:
            continue
        if mu == 0.0:
            const += c
            continue
        merged[mu] = merged.get(mu, 0.0) + c
    clean = [(c, mu) for mu, c in merged.items() if abs(c) > 1e-15]

    def g(tau: float) -> float:
        val = const + slope * tau
        for c, mu in clean:
            val += c * math.exp(-mu * tau)
        return val

    crit: list[float] = []
    if clean:
        # g'(tau) = slope - sum c*mu*exp(-mu*tau) = 0
        crit = _all_positive_roots_exp_poly(
            [(c * mu, mu) for c, mu in clean], slope, max_tau=max_tau, tol=tol,
        )
    knots = [0.0] + [t for t in crit if tol < t < max_tau] + [max_tau]
    roots: list[float] = []
    for left, right in zip(knots, knots[1:]):
        if right <= left:
            continue
        f_l = g(left)
        f_r = g(right)
        if abs(f_r) <= tol and right > tol:
            roots.append(right)
            continue
        if abs(f_l) <= tol:
            eps = min(1e-9, 0.01 * (right - left))
            left = left + eps
            f_l = g(left)
        if f_l * f_r < 0.0:
            lo, hi = left, right
            v_lo = f_l
            for _ in range(200):
                mid = 0.5 * (lo + hi)
                v_mid = g(mid)
                if v_mid == 0.0 or (hi - lo) <= 1e-13 * max(1.0, mid):
                    lo = hi = mid
                    break
                if v_lo * v_mid < 0.0:
                    hi = mid
                else:
                    lo = mid
                    v_lo = v_mid
            root = 0.5 * (lo + hi)
            if tol < root <= max_tau:
                roots.append(root)
    roots.sort()
    dedup: list[float] = []
    for r in roots:
        if not dedup or abs(r - dedup[-1]) > 1e-8:
            dedup.append(r)
    return dedup


@dataclass
class EquilibriumState:
    """Global KKT primal-dual state: `wake_rate` = lambda (wakes/s), `threshold` = gamma = gamma_0 + mu."""

    wake_rate: float = 0.0
    threshold: float = DEFAULT_THRESHOLD_INITIAL
    updated_at: float = 0.0
    wake_count: int = 0


@dataclass
class CapacityState:
    """Physical sustainable wake-rate ceiling `lambda_cap(t)` (wakes/s) from real accounting,
    online AIMD subscription congestion feedback, and measured serial turn duration."""

    mean_turn_seconds: float = DEFAULT_TURN_SECONDS
    turn_samples: int = 0
    mean_cost_usd: float = 0.0
    cost_samples: int = 0
    budget_rate: float | None = None
    calls_rate: float | None = None
    aimd_rate: float | None = None
    aimd_updated_at: float = 0.0
    aimd_congestion_at: float = 0.0
    congestion_count: int = 0
    fixed_rate: float | None = None


def wake_cost(
    wake_rate: float,
    *,
    capacity: float = DEFAULT_SERIAL_CAPACITY_RATE,
    target: float | None = None,
    shadow_price: float = 0.0,
    shadow_scale: float = DEFAULT_SHADOW_PRICE_SCALE,
    cost_min: float = DEFAULT_COST_MIN,
    cost_max: float = DEFAULT_COST_MAX,
) -> float:
    """Marginal cost `c(lambda, mu)` inside `[cost_min, cost_max) subset (0, 1)`.

    Strictly increasing in both instantaneous load `lambda / lambda_cap` and KKT shadow price
    `mu = gamma - gamma_0 >= 0`. Reduces to `c_0` at `(lambda=0, mu=0)` and to
    `c_0 + (c_max - c_0) * lambda / (lambda + lambda_cap)` when `mu = 0`."""
    lam = max(0.0, float(wake_rate))
    cap = max(1e-12, float(target if target is not None else capacity))
    mu = max(0.0, float(shadow_price))
    mu_scale = max(1e-12, float(shadow_scale))
    pressure = mu / mu_scale + lam / cap
    return float(cost_min) + (float(cost_max) - float(cost_min)) * pressure / (1.0 + pressure)


def _softplus(x: float) -> float:
    return x + math.log1p(math.exp(-x)) if x > 0.0 else math.log1p(math.exp(x))


def expected_wake_rate(
    threshold: float,
    branches: Iterable[dict[str, Any]],
    *,
    dispersion: float = DEFAULT_RATE_DISPERSION,
) -> dict[str, float]:
    """Mean-field wake rate `Lambda(gamma, S)` of a branch population.

    Each branch is `{"rate": opportunities per second, "drive": D_b, "kind": "active" | "passive",
    "covered": bool}`. An opportunity turns into a wake when the branch drive, blurred by a logistic
    spread of width `dispersion` (momentary fatigue/tension differences), reaches `gamma`:
    `P = 1 / (1 + exp(-(D_b - gamma) / dispersion))`. A `covered` branch belongs to the absorbed set
    `S` (a zero-model leaf answers it) and wakes nothing. `Lambda` is strictly decreasing in `gamma`."""
    width = max(1e-9, float(dispersion))
    out = {"total": 0.0, "active": 0.0, "passive": 0.0}
    for br in branches or ():
        if not isinstance(br, dict) or br.get("covered"):
            continue
        rate = max(0.0, float(br.get("rate") or 0.0))
        if rate <= 0.0:
            continue
        z = (float(br.get("drive", SLOW_WEIGHT_BASELINE)) - float(threshold)) / width
        p = 1.0 / (1.0 + math.exp(-z)) if z >= 0.0 else math.exp(z) / (1.0 + math.exp(z))
        kind = "active" if str(br.get("kind") or "passive") == "active" else "passive"
        out[kind] += rate * p
        out["total"] += rate * p
    return out


def equilibrium_threshold(
    branches: Iterable[dict[str, Any]],
    *,
    capacity: float = DEFAULT_SERIAL_CAPACITY_RATE,
    target: float | None = None,
    lo: float = DEFAULT_THRESHOLD_MIN,
    hi: float = DEFAULT_THRESHOLD_MAX,
    dispersion: float = DEFAULT_RATE_DISPERSION,
) -> float:
    """`gamma*(S) = gamma_0 + mu*(S)`: KKT equilibrium threshold for physical ceiling `lambda_cap`.

    In the opportunity-bound phase (`Lambda(gamma_0, S) <= lambda_cap`), `mu* = 0` and `gamma* = lo`.
    In the resource-bound phase (`Lambda(gamma_0, S) > lambda_cap`), solves `Lambda(gamma*, S) = lambda_cap`."""
    cap = float(target if target is not None else capacity)
    pop = [b for b in (branches or ()) if isinstance(b, dict)]
    if expected_wake_rate(lo, pop, dispersion=dispersion)["total"] <= cap:
        return float(lo)
    if expected_wake_rate(hi, pop, dispersion=dispersion)["total"] >= cap:
        return float(hi)
    a, b = float(lo), float(hi)
    for _ in range(200):
        mid = 0.5 * (a + b)
        if expected_wake_rate(mid, pop, dispersion=dispersion)["total"] > cap:
            a = mid
        else:
            b = mid
        if b - a <= 1e-14:
            break
    return 0.5 * (a + b)


def lyapunov_value(
    wake_rate: float,
    threshold: float,
    branches: Iterable[dict[str, Any]],
    *,
    capacity: float = DEFAULT_SERIAL_CAPACITY_RATE,
    target: float | None = None,
    tau: float = DEFAULT_TAU_WAKE_RATE,
    gain: float = DEFAULT_THRESHOLD_GAIN,
    lo: float = DEFAULT_THRESHOLD_MIN,
    hi: float = DEFAULT_THRESHOLD_MAX,
    dispersion: float = DEFAULT_RATE_DISPERSION,
) -> float:
    """`V(lambda, mu) = (lambda - lambda_cap)^2 / 2 + (1 / (kappa * tau)) * int_{gamma*}^{gamma} (lambda_cap - Lambda(s)) ds`.

    Along the resource-bound KKT primal-dual flow `d lambda/dt = (Lambda(gamma_0 + mu) - lambda) / tau`,
    `d mu/dt = Pi_{[0, mu_max]}(kappa * (lambda - lambda_cap))`, one gets `dV/dt = -(lambda - lambda_cap)^2 / tau <= 0`
    in the interior and strictly `dV/dt < 0` on the boundary `mu = 0, lambda < lambda_cap`."""
    cap = float(target if target is not None else capacity)
    pop = [b for b in (branches or ()) if isinstance(b, dict) and not b.get("covered")]
    width = max(1e-9, float(dispersion))
    g_star = equilibrium_threshold(pop, capacity=cap, lo=lo, hi=hi, dispersion=dispersion)
    g = float(threshold)
    integral = cap * (g - g_star)
    for br in pop:
        rate = max(0.0, float(br.get("rate") or 0.0))
        if rate <= 0.0:
            continue
        d = float(br.get("drive", SLOW_WEIGHT_BASELINE))
        # int_{g*}^{g} rate * sigma((d - s) / width) ds
        integral -= rate * width * (_softplus((d - g_star) / width) - _softplus((d - g) / width))
    u = float(wake_rate) - cap
    return 0.5 * u * u + integral / (max(1e-12, float(gain)) * max(1e-9, float(tau)))


class CognitiveDynamics:
    """Two-timescale activation, fatigue, hysteresis, signed lateral coupling, exact flip solver,
    and the global KKT primal-dual wake-rate homeostat `(lambda, mu = gamma - gamma_0)`."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        beta_activation: float = DEFAULT_BETA_ACTIVATION,
        gamma_fatigue: float = DEFAULT_GAMMA_FATIGUE,
        spread_alpha: float = DEFAULT_SPREAD_ALPHA,
        max_out_degree: int = DEFAULT_MAX_OUT_DEGREE,
        hysteresis_margin: float = HYSTERESIS_MARGIN,
        initial_weights: dict[str, float] | None = None,
        tau_wake_rate: float = DEFAULT_TAU_WAKE_RATE,
        capacity_rate: float | None = None,
        target_wake_rate: float | None = None,
        threshold_gain: float = DEFAULT_THRESHOLD_GAIN,
        threshold_min: float = DEFAULT_THRESHOLD_MIN,
        threshold_max: float = DEFAULT_THRESHOLD_MAX,
        threshold_initial: float = DEFAULT_THRESHOLD_INITIAL,
        cost_min: float = DEFAULT_COST_MIN,
        cost_max: float = DEFAULT_COST_MAX,
        aimd_beta: float = DEFAULT_AIMD_BETA,
        aimd_probe_scale: float = DEFAULT_AIMD_PROBE_SCALE,
        shadow_price_scale: float = DEFAULT_SHADOW_PRICE_SCALE,
        initial_turn_seconds: float = DEFAULT_TURN_SECONDS,
    ) -> None:
        self.path: Path | None = Path(path) if path is not None else None
        self.tau_wake_rate = max(1.0, float(tau_wake_rate))
        pinned = capacity_rate if capacity_rate is not None else target_wake_rate
        self.aimd_beta = _clamp(aimd_beta, 0.25, 0.95)
        self.aimd_probe_scale = max(0.0, float(aimd_probe_scale))
        self.shadow_price_scale = max(1e-6, float(shadow_price_scale))
        self._cap = CapacityState(
            mean_turn_seconds=max(1.0, float(initial_turn_seconds)),
            fixed_rate=None if pinned is None else max(MIN_CAPACITY_RATE, float(pinned)),
        )
        self.threshold_gain = max(0.0, float(threshold_gain))
        self.threshold_min = float(min(threshold_min, threshold_max))
        self.threshold_max = float(max(threshold_min, threshold_max))
        self.threshold_initial = _clamp(threshold_initial, self.threshold_min, self.threshold_max)
        self.cost_min = _clamp(cost_min, 1e-6, 1.0 - 1e-6)
        self.cost_max = _clamp(max(cost_min, cost_max), self.cost_min, 1.0 - 1e-6)
        self._eq = EquilibriumState(wake_rate=0.0, threshold=self.threshold_initial)
        self.beta_activation = float(beta_activation)
        self.gamma_fatigue = float(gamma_fatigue)
        self.spread_alpha = float(spread_alpha)
        self.max_out_degree = max(1, int(max_out_degree))
        self.hysteresis_margin = max(1e-4, float(hysteresis_margin))
        self._lock = threading.RLock()
        self._states: dict[str, NodeDynamicsState] = {}
        self._edges: dict[str, dict[str, float]] = {}
        self._incumbents: dict[str, str] = {}
        self._recent_fires: list[tuple[str, float]] = []
        self._disk_fingerprint: tuple[bool, int, int, str] | None = None
        self.tau_weight_recovery = DEFAULT_TAU_WEIGHT_RECOVERY
        # Zero-cost posture/silence nodes: never on a causal path into a wake (set by the Tree).
        self.passive_nodes: frozenset[str] = frozenset()
        if self.path is not None:
            self.reload()
        if initial_weights:
            for name, w in initial_weights.items():
                if name not in self._states:
                    self._states[name] = NodeDynamicsState(slow_weight=_clamp(w, SLOW_WEIGHT_MIN, SLOW_WEIGHT_MAX))

    @property
    def capacity_rate(self) -> float:
        """Current live physical sustainable wake-rate ceiling `lambda_cap` (wakes/s)."""
        with self._lock:
            return self._effective_capacity_unlocked()[0]

    @property
    def target_wake_rate(self) -> float:
        """Alias for the live physical capacity ceiling `lambda_cap` (wakes/s)."""
        return self.capacity_rate

    @target_wake_rate.setter
    def target_wake_rate(self, value: float | None) -> None:
        with self._lock:
            self._cap.fixed_rate = None if value is None else max(0.0, float(value))

    def clone_memory(self) -> "CognitiveDynamics":
        """Return an independent in-memory copy that never writes to disk."""
        with self._lock:
            clone = CognitiveDynamics(
                path=None,
                beta_activation=self.beta_activation,
                gamma_fatigue=self.gamma_fatigue,
                spread_alpha=self.spread_alpha,
                max_out_degree=self.max_out_degree,
                hysteresis_margin=self.hysteresis_margin,
                tau_wake_rate=self.tau_wake_rate,
                capacity_rate=self._cap.fixed_rate,
                threshold_gain=self.threshold_gain,
                threshold_min=self.threshold_min,
                threshold_max=self.threshold_max,
                threshold_initial=self.threshold_initial,
                cost_min=self.cost_min,
                cost_max=self.cost_max,
                aimd_beta=self.aimd_beta,
                aimd_probe_scale=self.aimd_probe_scale,
                shadow_price_scale=self.shadow_price_scale,
                initial_turn_seconds=self._cap.mean_turn_seconds,
            )
            clone._cap = CapacityState(
                mean_turn_seconds=self._cap.mean_turn_seconds,
                turn_samples=self._cap.turn_samples,
                mean_cost_usd=self._cap.mean_cost_usd,
                cost_samples=self._cap.cost_samples,
                budget_rate=self._cap.budget_rate,
                calls_rate=self._cap.calls_rate,
                aimd_rate=self._cap.aimd_rate,
                aimd_updated_at=self._cap.aimd_updated_at,
                aimd_congestion_at=self._cap.aimd_congestion_at,
                congestion_count=self._cap.congestion_count,
                fixed_rate=self._cap.fixed_rate,
            )
            clone._eq = EquilibriumState(
                wake_rate=self._eq.wake_rate,
                threshold=self._eq.threshold,
                updated_at=self._eq.updated_at,
                wake_count=self._eq.wake_count,
            )
            clone._states = deepcopy(self._states)
            clone._edges = deepcopy(self._edges)
            clone._incumbents = dict(self._incumbents)
            clone._recent_fires = list(self._recent_fires)
            clone.passive_nodes = self.passive_nodes
            clone.tau_weight_recovery = self.tau_weight_recovery
            return clone

    def _compute_disk_fingerprint(self) -> tuple[bool, int, int, str]:
        if self.path is None:
            return (False, 0, 0, "")
        try:
            st = self.path.stat()
            raw = self.path.read_bytes()
        except OSError:
            return (False, 0, 0, "")
        return (True, int(st.st_size), int(st.st_mtime_ns), hashlib.sha256(raw).hexdigest()[:16])

    def reload(self) -> None:
        """Load persisted dynamics snapshot from `self.path` (if present and valid)."""
        with self._lock:
            self._disk_fingerprint = self._compute_disk_fingerprint()
            self._states = {}
            self._edges = {}
            self._incumbents = {}
            self._recent_fires = []
            pinned_fixed = self._cap.fixed_rate
            init_turn = self._cap.mean_turn_seconds if self._cap.turn_samples == 0 else DEFAULT_TURN_SECONDS
            self._cap = CapacityState(mean_turn_seconds=init_turn, fixed_rate=pinned_fixed)
            self._eq = EquilibriumState(wake_rate=0.0, threshold=self.threshold_initial)
            if self.path is None or not self.path.is_file():
                return
            try:
                snap = json.loads(atomic_read_text(self.path))
            except (OSError, ValueError):
                return
            if not isinstance(snap, dict):
                return
            for name, raw in (snap.get("states") or {}).items():
                if not isinstance(raw, dict):
                    continue
                self._states[str(name)] = NodeDynamicsState(
                    slow_weight=_clamp(raw.get("slow_weight", 1.0), SLOW_WEIGHT_MIN, SLOW_WEIGHT_MAX),
                    fast_activation=_clamp(raw.get("fast_activation", 0.0), -1.0, 1.0),
                    fatigue=_clamp(raw.get("fatigue", 0.0), 0.0, 1.5),
                    updated_at=float(raw.get("updated_at", 0.0)),
                    tau_activation=max(0.05, float(raw.get("tau_activation", DEFAULT_TAU_ACTIVATION))),
                    tau_fatigue=max(0.05, float(raw.get("tau_fatigue", DEFAULT_TAU_FATIGUE))),
                    fire_count=max(0, int(raw.get("fire_count", 0))),
                )
            for src, nbrs in (snap.get("edges") or {}).items():
                if not isinstance(nbrs, dict):
                    continue
                clean_nbrs = {
                    str(dst): _clamp(w, -1.0, 1.0)
                    for dst, w in nbrs.items()
                    if str(dst) != str(src) and abs(float(w)) > 1e-6
                }
                if clean_nbrs:
                    self._edges[str(src)] = clean_nbrs
            for sel, inc in (snap.get("incumbents") or {}).items():
                if isinstance(sel, str) and isinstance(inc, str) and sel and inc:
                    self._incumbents[sel] = inc
            cap_raw = snap.get("capacity")
            if isinstance(cap_raw, dict):
                try:
                    def _opt_rate(val: Any) -> float | None:
                        if val is None:
                            return None
                        fval = float(val)
                        return max(MIN_CAPACITY_RATE, fval) if fval >= 0.0 else None

                    self._cap = CapacityState(
                        mean_turn_seconds=max(1.0, float(cap_raw.get("mean_turn_seconds", init_turn))),
                        turn_samples=max(0, int(cap_raw.get("turn_samples", 0))),
                        mean_cost_usd=max(0.0, float(cap_raw.get("mean_cost_usd", 0.0))),
                        cost_samples=max(0, int(cap_raw.get("cost_samples", 0))),
                        budget_rate=_opt_rate(cap_raw.get("budget_rate")),
                        calls_rate=_opt_rate(cap_raw.get("calls_rate")),
                        aimd_rate=_opt_rate(cap_raw.get("aimd_rate")),
                        aimd_updated_at=max(0.0, float(cap_raw.get("aimd_updated_at", 0.0))),
                        aimd_congestion_at=max(0.0, float(cap_raw.get("aimd_congestion_at", 0.0))),
                        congestion_count=max(0, int(cap_raw.get("congestion_count", 0))),
                        fixed_rate=pinned_fixed if pinned_fixed is not None else _opt_rate(cap_raw.get("fixed_rate")),
                    )
                except (TypeError, ValueError):
                    self._cap = CapacityState(mean_turn_seconds=init_turn, fixed_rate=pinned_fixed)
            eq_raw = snap.get("equilibrium")
            if isinstance(eq_raw, dict):
                try:
                    self._eq = EquilibriumState(
                        wake_rate=max(0.0, float(eq_raw.get("wake_rate", 0.0))),
                        threshold=_clamp(
                            eq_raw.get("threshold", self.threshold_initial),
                            self.threshold_min,
                            self.threshold_max,
                        ),
                        updated_at=max(0.0, float(eq_raw.get("updated_at", 0.0))),
                        wake_count=max(0, int(eq_raw.get("wake_count", 0))),
                    )
                except (TypeError, ValueError):
                    self._eq = EquilibriumState(wake_rate=0.0, threshold=self.threshold_initial)

    def reload_if_changed(self) -> bool:
        """Reload from disk only if another process or rollback modified `tree-dynamics.json`."""
        with self._lock:
            if self.path is None:
                return False
            fp = self._compute_disk_fingerprint()
            if self._disk_fingerprint is not None and fp != self._disk_fingerprint:
                self.reload()
                return True
            return False

    def persist(self, *, now: float | None = None) -> None:
        """Atomically persist runtime dynamics snapshot to `<identity>/tree-dynamics.json`."""
        with self._lock:
            if self.path is None:
                return
            ts = float(now) if now is not None else time.time()
            payload: dict[str, Any] = {
                "format": DYNAMICS_FORMAT,
                "updated_at": ts,
                "states": {
                    name: {
                        "slow_weight": round(st.slow_weight, 5),
                        "fast_activation": round(st.fast_activation, 5),
                        "fatigue": round(st.fatigue, 5),
                        "updated_at": st.updated_at,
                        "tau_activation": st.tau_activation,
                        "tau_fatigue": st.tau_fatigue,
                        "fire_count": st.fire_count,
                    }
                    for name, st in sorted(self._states.items())
                },
                "edges": {
                    src: {dst: round(w, 5) for dst, w in sorted(nbrs.items())}
                    for src, nbrs in sorted(self._edges.items())
                    if nbrs
                },
            }
            if self._incumbents:
                payload["incumbents"] = dict(sorted(self._incumbents.items()))
            if self._eq.updated_at > 0.0:
                payload["equilibrium"] = {
                    "wake_rate": self._eq.wake_rate,
                    "threshold": self._eq.threshold,
                    "updated_at": self._eq.updated_at,
                    "wake_count": self._eq.wake_count,
                }
            if (
                self._cap.turn_samples > 0
                or self._cap.cost_samples > 0
                or self._cap.budget_rate is not None
                or self._cap.calls_rate is not None
                or self._cap.aimd_rate is not None
                or self._cap.fixed_rate is not None
            ):
                cap_payload: dict[str, Any] = {
                    "mean_turn_seconds": round(self._cap.mean_turn_seconds, 4),
                    "turn_samples": self._cap.turn_samples,
                    "mean_cost_usd": round(self._cap.mean_cost_usd, 8),
                    "cost_samples": self._cap.cost_samples,
                    "congestion_count": self._cap.congestion_count,
                }
                if self._cap.budget_rate is not None:
                    cap_payload["budget_rate"] = self._cap.budget_rate
                if self._cap.calls_rate is not None:
                    cap_payload["calls_rate"] = self._cap.calls_rate
                if self._cap.aimd_rate is not None:
                    cap_payload["aimd_rate"] = self._cap.aimd_rate
                    cap_payload["aimd_updated_at"] = self._cap.aimd_updated_at
                    cap_payload["aimd_congestion_at"] = self._cap.aimd_congestion_at
                if self._cap.fixed_rate is not None:
                    cap_payload["fixed_rate"] = self._cap.fixed_rate
                payload["capacity"] = cap_payload
            atomic_write(
                self.path,
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
            self._disk_fingerprint = self._compute_disk_fingerprint()

    def ensure_node(
        self,
        node_name: str,
        *,
        default_weight: float = 1.0,
        now: float = 0.0,
    ) -> NodeDynamicsState:
        with self._lock:
            st = self._states.get(node_name)
            if st is None:
                st = NodeDynamicsState(
                    slow_weight=_clamp(default_weight, SLOW_WEIGHT_MIN, SLOW_WEIGHT_MAX),
                    updated_at=float(now),
                )
                self._states[node_name] = st
            return st

    def state_of(self, node_name: str) -> NodeDynamicsState | None:
        with self._lock:
            return self._states.get(node_name)

    def set_slow_weight(
        self,
        node_name: str,
        weight: float,
        *,
        now: float = 0.0,
        persist: bool = True,
    ) -> float:
        with self._lock:
            st = self.ensure_node(node_name, default_weight=weight, now=now)
            st.slow_weight = _clamp(weight, SLOW_WEIGHT_MIN, SLOW_WEIGHT_MAX)
            if now > 0.0 and st.updated_at <= 0.0:
                st.updated_at = float(now)
            if persist:
                self.persist(now=now if now > 0.0 else None)
            return round(st.slow_weight, 5)

    def _set_edge_unlocked(self, src: str, dst: str, weight: float) -> None:
        if src == dst:
            return
        w = _clamp(weight, -1.0, 1.0)
        nbrs = self._edges.setdefault(src, {})
        if abs(w) <= 1e-6:
            nbrs.pop(dst, None)
            if not nbrs:
                self._edges.pop(src, None)
            return
        nbrs[dst] = w
        if len(nbrs) > self.max_out_degree:
            ranked = sorted(nbrs.items(), key=lambda kv: (-abs(kv[1]), kv[0]))[: self.max_out_degree]
            self._edges[src] = dict(ranked)

    def set_edge(self, src: str, dst: str, weight: float, *, persist: bool = True) -> None:
        with self._lock:
            self._set_edge_unlocked(src, dst, weight)
            if persist:
                self.persist()

    def get_edge(self, src: str, dst: str) -> float:
        with self._lock:
            return self._edges.get(src, {}).get(dst, 0.0)

    def get_incumbent(self, selector_name: str) -> str | None:
        with self._lock:
            return self._incumbents.get(selector_name)

    def set_incumbent(
        self,
        selector_name: str,
        child_name: str | None,
        *,
        now: float | None = None,
        persist: bool = True,
    ) -> None:
        with self._lock:
            if not child_name:
                self._incumbents.pop(selector_name, None)
            else:
                self._incumbents[selector_name] = str(child_name)
            if persist:
                self.persist(now=now)

    def _decayed_values(self, st: NodeDynamicsState, now: float) -> tuple[float, float]:
        dt = max(0.0, float(now) - st.updated_at) if st.updated_at > 0 else 0.0
        a = st.fast_activation * math.exp(-dt / st.tau_activation) if dt > 0 else st.fast_activation
        f = st.fatigue * math.exp(-dt / st.tau_fatigue) if dt > 0 else st.fatigue
        return a, f

    def _recovered_weight(self, st: NodeDynamicsState, now: float) -> float:
        """Slow weight at `now`, with spontaneous recovery toward baseline from below only."""
        w = st.slow_weight
        if w >= SLOW_WEIGHT_BASELINE or st.updated_at <= 0:
            return w
        dt = max(0.0, float(now) - st.updated_at)
        if dt <= 0.0:
            return w
        return SLOW_WEIGHT_BASELINE - (SLOW_WEIGHT_BASELINE - w) * math.exp(-dt / self.tau_weight_recovery)

    def current_weight(self, node_name: str, *, now: float) -> float:
        with self._lock:
            st = self._states.get(node_name)
            return SLOW_WEIGHT_BASELINE if st is None else round(self._recovered_weight(st, now), 5)

    def _materialize_unlocked(self, node_name: str, now: float) -> NodeDynamicsState:
        st = self._states.get(node_name)
        if st is None:
            st = NodeDynamicsState(updated_at=float(now))
            self._states[node_name] = st
            return st
        a, f = self._decayed_values(st, now)
        st.slow_weight = self._recovered_weight(st, now)
        st.fast_activation = a
        st.fatigue = f
        st.updated_at = float(now)
        return st

    def loop_tension(self, loop: Any, now: float) -> float:
        status = _loop_field(loop, "status", "")
        if status not in ("active", "incubating"):
            return 0.0
        created_at = float(_loop_field(loop, "created_at", 0.0) or 0.0)
        salience = float(_loop_field(loop, "salience", 0.0) or 0.0)
        tau_seconds = max(1.0, float(_loop_field(loop, "tau_seconds", 3600.0) or 3600.0))
        age = max(0.0, float(now) - created_at)
        return salience * (1.0 - math.exp(-age / tau_seconds))

    def node_loop_drive(self, node: Any, now: float, loops: Iterable[Any] = ()) -> float:
        node_tags = set(_node_tags(node))
        if not node_tags:
            return 0.0
        loop_list = list(loops) if loops else []
        if not loop_list:
            return 0.0
        name = _node_name(node)
        with self._lock:
            st = self._states.get(name)
            slow_w = self._recovered_weight(st, now) if st is not None else 1.0
        total = 0.0
        for lp in loop_list:
            if _loop_field(lp, "status", "") not in ("active", "incubating"):
                continue
            raw_lp_tags = _loop_field(lp, "tags", None)
            if not raw_lp_tags:
                continue
            lp_tags = {str(t).strip().lower() for t in raw_lp_tags if str(t).strip()}
            overlap = len(node_tags & lp_tags)
            if overlap == 0:
                continue
            ratio = overlap / max(1, len(node_tags))
            total += self.loop_tension(lp, now) * ratio
        return min(LOOP_TENSION_CAP, total) * (LOOP_TENSION_WEIGHT_FLOOR + LOOP_TENSION_WEIGHT_SLOPE * slow_w)

    def effective_drive(
        self,
        node: Any,
        *,
        now: float,
        loops: Iterable[Any] | None = None,
        precise: bool = False,
    ) -> float:
        """Compute current continuous drive `score(u, t)` without mutating state
        (`precise=True` skips the 5-decimal display rounding)."""
        name = _node_name(node)
        with self._lock:
            st = self._states.get(name)
            if st is None:
                w, a, f = 1.0, 0.0, 0.0
            else:
                w = self._recovered_weight(st, now)
                a, f = self._decayed_values(st, now)
        tension = self.node_loop_drive(node, now, loops or ())
        val = w + self.beta_activation * a - self.gamma_fatigue * f + tension
        return val if precise else round(val, 5)

    def gate_drive(
        self,
        node: Any,
        *,
        now: float,
        loops: Iterable[Any] | None = None,
        precise: bool = False,
    ) -> float:
        """Competition drive compared with the wake threshold: `D_b(t) = w_b(t) - gamma_f * f_b(t)
        + tension_b(t)`. Learned weight and open-loop tension raise it, fatigue lowers it; the fast
        afterglow is left out so a branch cannot hold its own gate open."""
        name = _node_name(node)
        with self._lock:
            st = self._states.get(name)
            if st is None:
                w, f = SLOW_WEIGHT_BASELINE, 0.0
            else:
                w = self._recovered_weight(st, now)
                f = self._decayed_values(st, now)[1]
        tension = self.node_loop_drive(node, now, loops or ())
        val = w - self.gamma_fatigue * f + tension
        return val if precise else round(val, 5)

    # ── KKT primal-dual wake-rate homeostat (lambda, mu = gamma - gamma_0) ───

    def _effective_capacity_unlocked(self) -> tuple[float, str]:
        """Return `(lambda_cap, binding_source)` (wakes/s) from live physical limits."""
        cap = self._cap
        if cap.fixed_rate is not None:
            return max(0.0, float(cap.fixed_rate)), "fixed"
        serial = 1.0 / max(1.0, float(cap.mean_turn_seconds))
        best_rate, best_source = serial, "serial"
        for src, rate in (
            ("budget", cap.budget_rate),
            ("calls", cap.calls_rate),
            ("aimd", cap.aimd_rate),
        ):
            if rate is not None:
                cand = max(MIN_CAPACITY_RATE, float(rate))
                if cand < best_rate:
                    best_rate, best_source = cand, src
        return max(MIN_CAPACITY_RATE, best_rate), best_source

    def _materialize_eq_unlocked(self, now: float) -> tuple[float, float]:
        """Advance `(lambda, gamma)` exactly to `now` in place before any capacity or event jump."""
        lam, gam = self._eq_values_unlocked(now)
        self._eq.wake_rate = lam
        self._eq.threshold = gam
        if float(now) > 0.0:
            self._eq.updated_at = max(self._eq.updated_at, float(now))
        return lam, gam

    def _advance_aimd_unlocked(self, now: float, *, mu: float) -> None:
        """Additive increase on the inferred subscription ceiling only while congestion-free
        and pushing against the AIMD cap (`mu > 0`)."""
        cap = self._cap
        if cap.fixed_rate is not None or cap.aimd_rate is None or self.aimd_probe_scale <= 0.0:
            return
        t = float(now)
        if cap.aimd_updated_at <= 0.0:
            cap.aimd_updated_at = t
            return
        dt = t - cap.aimd_updated_at
        if dt <= 0.0:
            return
        _eff, src = self._effective_capacity_unlocked()
        if mu > 1e-9 and src == "aimd":
            serial = 1.0 / max(1.0, float(cap.mean_turn_seconds))
            alpha_probe = self.aimd_probe_scale / (self.tau_wake_rate * self.tau_wake_rate)
            cap.aimd_rate = min(serial, max(MIN_CAPACITY_RATE, float(cap.aimd_rate) + alpha_probe * dt))
        cap.aimd_updated_at = t

    def sync_capacity(
        self,
        now: float,
        *,
        daily_budget: float = 0.0,
        reserve: float = 0.0,
        spent_usd: float = 0.0,
        daily_calls: int = 0,
        unpriced_calls: int = 0,
        seconds_left_today: float = 86400.0,
        recent_costs_usd: Iterable[float] = (),
        recent_turn_seconds: Iterable[float] = (),
        persist: bool = False,
    ) -> dict[str, Any]:
        """Update physical capacity bounds from live accounting telemetry without introducing
        any hardcoded wake-rate quota. Materializes `(lambda, gamma)` at `now` first so the
        piecewise trajectory remains exact and continuous."""
        with self._lock:
            t = float(now)
            _lam, gam = self._materialize_eq_unlocked(t)
            cap = self._cap
            if cap.fixed_rate is None:
                if cap.cost_samples == 0:
                    pos_costs = [float(c) for c in recent_costs_usd if c is not None and float(c) > 0.0]
                    if pos_costs:
                        cap.mean_cost_usd = sum(pos_costs) / len(pos_costs)
                        cap.cost_samples = len(pos_costs)
                if cap.turn_samples == 0:
                    pos_turns = [float(s) for s in recent_turn_seconds if s is not None and float(s) > 0.0]
                    if pos_turns:
                        cap.mean_turn_seconds = max(1.0, sum(pos_turns) / len(pos_turns))
                        cap.turn_samples = len(pos_turns)

                span_s = max(3600.0, float(seconds_left_today))
                if float(daily_budget) > 0.0:
                    left_usd = float(daily_budget) - float(reserve) - float(spent_usd)
                    if left_usd <= 0.0:
                        cap.budget_rate = MIN_CAPACITY_RATE
                    elif cap.mean_cost_usd > 0.0:
                        cap.budget_rate = max(MIN_CAPACITY_RATE, left_usd / (cap.mean_cost_usd * span_s))
                    else:
                        cap.budget_rate = None
                else:
                    cap.budget_rate = None

                if int(daily_calls) > 0:
                    calls_left = max(0, int(daily_calls) - int(unpriced_calls))
                    cap.calls_rate = max(MIN_CAPACITY_RATE, calls_left / span_s)
                else:
                    cap.calls_rate = None

            if persist:
                self.persist(now=t)
            return self.equilibrium_state(t)

    def record_turn_metrics(
        self,
        now: float,
        *,
        duration_seconds: float | None = None,
        cost_usd: float | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Record a completed non-throttled model turn: update measured physical turn duration
        and per-turn cost EMAs, and perform ACK-clocked AIMD additive probing when pushing
        against a subscription rate ceiling."""
        with self._lock:
            t = float(now)
            _lam, gam = self._materialize_eq_unlocked(t)
            mu = max(0.0, gam - self.threshold_min)
            self._advance_aimd_unlocked(t, mu=mu)
            cap = self._cap
            if duration_seconds is not None and float(duration_seconds) > 0.0:
                dur = max(1.0, float(duration_seconds))
                if cap.turn_samples <= 0:
                    cap.mean_turn_seconds = dur
                else:
                    cap.mean_turn_seconds = (1.0 - DEFAULT_EMA_ALPHA) * cap.mean_turn_seconds + DEFAULT_EMA_ALPHA * dur
                cap.turn_samples += 1
            if cost_usd is not None and float(cost_usd) > 0.0:
                c = float(cost_usd)
                if cap.cost_samples <= 0 or cap.mean_cost_usd <= 0.0:
                    cap.mean_cost_usd = c
                else:
                    cap.mean_cost_usd = (1.0 - DEFAULT_EMA_ALPHA) * cap.mean_cost_usd + DEFAULT_EMA_ALPHA * c
                cap.cost_samples += 1
            if persist:
                self.persist(now=t)
            return self.equilibrium_state(t)

    def record_congestion(
        self,
        now: float,
        *,
        retry_after: float | None = None,
        beta: float | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Record a real provider rate-limit / quota throttle event (`429` / `rate_limit`).

        Follows RFC 5681 AIMD single-decrease-per-congestion-epoch discipline: apply multiplicative
        decrease on the first congestion, when `retry_after` reveals a tighter ceiling, when a
        throttle still occurs after `lambda` has cooled to `<= aimd_rate`, or after a full
        `tau_wake_rate` epoch; never cascade `beta^n -> 0` across back-to-back 429s in one burst.
        Each congestion event also nudges shadow price `mu` upward immediately to damp bursts."""
        with self._lock:
            t = float(now)
            lam, gam = self._materialize_eq_unlocked(t)
            cap = self._cap
            cur_cap, _src = self._effective_capacity_unlocked()
            b = self.aimd_beta if beta is None else _clamp(beta, 0.25, 0.95)
            retry_rate = (
                1.0 / (max(1.0, float(cap.mean_turn_seconds)) + float(retry_after))
                if retry_after is not None and float(retry_after) > 0.0
                else None
            )
            candidates = [cur_cap]
            if lam > 0.0:
                candidates.append(lam)
            if retry_rate is not None:
                candidates.append(retry_rate)
            should_decrease = (
                cap.aimd_rate is None
                or (retry_rate is not None and b * retry_rate < cap.aimd_rate)
                or (lam > 0.0 and lam <= cap.aimd_rate)
                or (t - cap.aimd_congestion_at >= self.tau_wake_rate)
            )
            if should_decrease:
                cap.aimd_rate = max(MIN_CAPACITY_RATE, b * min(candidates))
                cap.aimd_congestion_at = t
            cap.aimd_updated_at = t
            cap.congestion_count += 1
            congestion_step = min(0.25, max(0.05, 2.0 * self.threshold_gain))
            self._eq.threshold = _clamp(
                max(gam, self.threshold_min) + congestion_step,
                self.threshold_min,
                self.threshold_max,
            )
            if persist:
                self.persist(now=t)
            return self.equilibrium_state(t)

    def _free_threshold(self, gamma_s: float, lam_s: float, dt: float) -> float:
        """Unconstrained `gamma` after `dt` seconds from `(gamma_s, lam_s)` with no wake in between."""
        tau = self.tau_wake_rate
        cap_rate = max(MIN_CAPACITY_RATE, self._effective_capacity_unlocked()[0])
        return (
            gamma_s
            + self.threshold_gain * tau * lam_s * (1.0 - math.exp(-dt / tau))
            - self.threshold_gain * cap_rate * dt
        )

    def _threshold_segments(
        self,
        lam0: float,
        gamma0: float,
        horizon: float,
    ) -> list[tuple[str, float, float, float, float]]:
        """Projected `gamma` trajectory over `[0, horizon]` with no wake in between, as segments
        `(kind, start, end, gamma_at_start, lambda_at_start)`:

        - `"free"`: `gamma(x) = _free_threshold(gamma_at_start, lambda_at_start, x - start)`
        - `"hold"`: `gamma` rests on a bound (`gamma_at_start`).

        `lambda` only decays, so the drift `kappa * (lambda - lambda_cap)` changes sign at most once
        (at `t1 = tau * ln(lambda0 / lambda_cap)`): `gamma` rises, may rest on `gamma_max` until `t1`,
        then falls and comes to rest on `gamma_0` (`mu = 0`) for good."""
        tau = self.tau_wake_rate
        kap = self.threshold_gain
        ls = max(MIN_CAPACITY_RATE, self._effective_capacity_unlocked()[0])
        lo, hi = self.threshold_min, self.threshold_max
        horizon = max(0.0, float(horizon))
        g = _clamp(gamma0, lo, hi)
        lam = max(0.0, float(lam0))
        segs: list[tuple[str, float, float, float, float]] = []
        if kap <= 0.0 or horizon <= 0.0:
            return [("hold", 0.0, horizon, g, lam)]
        t = 0.0
        if lam > ls:
            t1 = tau * math.log(lam / ls)
            if g >= hi:
                end = min(t1, horizon)
                segs.append(("hold", 0.0, end, hi, lam))
                if t1 >= horizon:
                    return segs
                t, g, lam = t1, hi, ls
            elif self._free_threshold(g, lam, t1) > hi:
                a, b = 0.0, t1
                for _ in range(200):
                    mid = 0.5 * (a + b)
                    if self._free_threshold(g, lam, mid) < hi:
                        a = mid
                    else:
                        b = mid
                    if b - a <= 1e-13 * max(1.0, b):
                        break
                t_hit = b
                segs.append(("free", 0.0, min(t_hit, horizon), g, lam))
                if t_hit >= horizon:
                    return segs
                segs.append(("hold", t_hit, min(t1, horizon), hi, lam * math.exp(-t_hit / tau)))
                if t1 >= horizon:
                    return segs
                t, g, lam = t1, hi, ls
            # else: the rise never reaches gamma_max; the same free arc continues into the fall.
        if lam <= ls and g <= lo:
            segs.append(("hold", t, horizon, lo, lam))
            return segs
        # Free arc from (t, g, lam): after its maximum it decreases monotonically to gamma_min.
        peak_dt = tau * math.log(lam / ls) if lam > ls else 0.0
        span = horizon - t
        if self._free_threshold(g, lam, span) > lo or span <= peak_dt:
            segs.append(("free", t, horizon, g, lam))
            return segs
        a, b = peak_dt, span
        for _ in range(200):
            mid = 0.5 * (a + b)
            if self._free_threshold(g, lam, mid) > lo:
                a = mid
            else:
                b = mid
            if b - a <= 1e-13 * max(1.0, b):
                break
        dt_min = b
        segs.append(("free", t, t + dt_min, g, lam))
        if t + dt_min < horizon:
            segs.append(("hold", t + dt_min, horizon, lo, lam * math.exp(-dt_min / tau)))
        return segs

    def _segment_threshold(self, seg: tuple[str, float, float, float, float], x: float) -> float:
        kind, start, _end, g_s, lam_s = seg
        if kind == "hold":
            return g_s
        return _clamp(self._free_threshold(g_s, lam_s, max(0.0, x - start)), self.threshold_min, self.threshold_max)

    def _eq_values_unlocked(self, now: float) -> tuple[float, float]:
        """`(lambda(now), gamma(now))` from the stored anchor, in closed form. A homeostat that
        has never been observed starts its clock at the first instant it is asked about."""
        eq = self._eq
        g0 = _clamp(eq.threshold, self.threshold_min, self.threshold_max)
        if eq.updated_at <= 0.0:
            if float(now) > 0.0:
                eq.updated_at = float(now)
            return eq.wake_rate, g0
        dt = float(now) - eq.updated_at
        if dt <= 0.0:
            return eq.wake_rate, g0
        lam = eq.wake_rate * math.exp(-dt / self.tau_wake_rate)
        segs = self._threshold_segments(eq.wake_rate, g0, dt)
        return lam, self._segment_threshold(segs[-1], dt)

    def wake_threshold(self, now: float) -> float:
        """`gamma(now) = gamma_0 + mu(now)`: the drive a self-paced wake branch must reach right now."""
        with self._lock:
            return self._eq_values_unlocked(now)[1]

    def shadow_price(self, now: float) -> float:
        """`mu(now) = max(0, gamma(now) - gamma_0)`: KKT capacity shadow price at `now`."""
        with self._lock:
            return max(0.0, self._eq_values_unlocked(now)[1] - self.threshold_min)

    def marginal_cost(self, now: float) -> float:
        """`c(lambda(now), mu(now))`, strictly increasing in load and shadow price, inside `(0, 1)`."""
        return float(self.equilibrium_state(now)["cost"])

    def net_reward(self, y_k: int, *, now: float) -> float:
        """The single reward of a settled wake: `r_k = y_k - c(lambda(now), mu(now))`.
        `y_k = 0` is always negative and `y_k = 1` always positive because `c` lies in `(0, 1)`."""
        return float(bool(y_k)) - self.marginal_cost(now)

    def equilibrium_state(self, now: float) -> dict[str, Any]:
        """Read-only closed-form KKT state at `now`."""
        with self._lock:
            lam, gam = self._eq_values_unlocked(now)
            cap_rate, binding_source = self._effective_capacity_unlocked()
        mu = max(0.0, gam - self.threshold_min)
        cost = wake_cost(
            lam,
            capacity=cap_rate,
            shadow_price=mu,
            shadow_scale=self.shadow_price_scale,
            cost_min=self.cost_min,
            cost_max=self.cost_max,
        )
        return {
            "lambda": lam,
            "gamma": gam,
            "mu": mu,
            "lambda_cap": cap_rate,
            "lambda_star": cap_rate,
            "cost": cost,
            "regime": "resource_bound" if mu > 1e-9 else "opportunity_bound",
            "binding_source": binding_source,
        }

    def record_wake(
        self,
        now: float,
        *,
        woke: bool,
        node_name: str | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Advance `(lambda, gamma)` exactly to `now` (the left limit), then, if a wake happened,
        apply the jump `lambda += 1 / tau_lambda`. `node_name` is the branch that woke (kept for
        callers' bookkeeping; the homeostat is global). Returns `equilibrium_state(now)`."""
        del node_name
        with self._lock:
            lam, gam = self._eq_values_unlocked(now)
            self._eq.wake_rate = lam
            self._eq.threshold = gam
            self._eq.updated_at = max(self._eq.updated_at, float(now))
            if woke:
                self._eq.wake_rate = lam + 1.0 / self.tau_wake_rate
                self._eq.wake_count += 1
            if persist:
                self.persist(now=now)
        return self.equilibrium_state(now)

    def recovery_drive(
        self,
        node: Any,
        *,
        now: float,
        loops: Iterable[Any] | None = None,
    ) -> float:
        """Refractory gate signal: `1 + tension(t) - gamma * f(t)` (no weight, no fast activation)."""
        name = _node_name(node)
        with self._lock:
            st = self._states.get(name)
            f = 0.0 if st is None else self._decayed_values(st, now)[1]
        tension = self.node_loop_drive(node, now, loops or ())
        return round(SLOW_WEIGHT_BASELINE - self.gamma_fatigue * f + tension, 5)

    def rank_children(
        self,
        selector_name: str,
        children: Sequence[Any],
        *,
        now: float,
        loops: Iterable[Any] | None = None,
        hysteresis_margin: float | None = None,
    ) -> tuple[list[Any], dict[str, float]]:
        """Rank selector children by effective drive plus positive hysteresis on the incumbent."""
        margin = self.hysteresis_margin if hysteresis_margin is None else max(0.0, float(hysteresis_margin))
        loop_tuple = tuple(loops) if loops else ()
        with self._lock:
            incumbent = self._incumbents.get(selector_name)
        scored: list[tuple[float, float, float, str, Any]] = []
        raw_scores: dict[str, float] = {}
        for child in children:
            cname = _node_name(child)
            raw = self.effective_drive(child, now=now, loops=loop_tuple)
            raw_scores[cname] = raw
            eff = raw + (margin if cname == incumbent else 0.0)
            scored.append((eff, raw, _node_order(child), cname, child))
        scored.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))
        return [item[4] for item in scored], raw_scores

    def record_activation(
        self,
        node_name: str,
        *,
        now: float,
        activation_boost: float = DEFAULT_ACTIVATION_BOOST,
        fatigue_gain: float = DEFAULT_FATIGUE_GAIN,
        coactivation_window: float = 600.0,
        refractory: float | None = None,
        persist: bool = True,
    ) -> dict[str, float]:
        """Record that `node_name` fired: add calibrated afterglow + refractory fatigue dip
        and propagate bounded signed 1-hop lateral impulses. `refractory` (seconds) sets the
        node's fatigue time constant via `tau_for_refractory` so the declared pacing is soft."""
        with self._lock:
            st = self._materialize_unlocked(node_name, now)
            if refractory is not None and float(refractory) > 0.0:
                st.tau_fatigue = max(
                    DEFAULT_TAU_FATIGUE,
                    tau_for_refractory(
                        float(refractory),
                        gamma_fatigue=self.gamma_fatigue,
                        fatigue_gain=fatigue_gain,
                    ),
                )
            st.fast_activation = _clamp(st.fast_activation + activation_boost, -1.0, 1.0)
            st.fatigue = _clamp(st.fatigue + fatigue_gain, 0.0, 1.5)
            st.fire_count += 1

            cutoff = float(now) - coactivation_window
            self._recent_fires = [(n, t) for (n, t) in self._recent_fires if t >= cutoff]
            for prev_node, _ in self._recent_fires:
                if prev_node != node_name:
                    old = self._edges.get(prev_node, {}).get(node_name, 0.0)
                    if old >= 0.0:
                        self._set_edge_unlocked(prev_node, node_name, old + 0.15 * (1.0 - old))
                    old_rev = self._edges.get(node_name, {}).get(prev_node, 0.0)
                    if old_rev >= 0.0:
                        self._set_edge_unlocked(node_name, prev_node, old_rev + 0.10 * (1.0 - old_rev))
            self._recent_fires.append((node_name, float(now)))

            spread_effects: dict[str, float] = {}
            for nbr, edge_w in list(self._edges.get(node_name, {}).items()):
                if abs(edge_w) <= 1e-6:
                    continue
                delta = self.spread_alpha * edge_w * max(0.35, activation_boost)
                nbr_st = self._materialize_unlocked(nbr, now)
                nbr_st.fast_activation = _clamp(nbr_st.fast_activation + delta, -1.0, 1.0)
                spread_effects[nbr] = round(delta, 4)

            if persist:
                self.persist(now=now)
            return spread_effects

    def reinforce(
        self,
        node_name: str,
        *,
        reward: float,
        now: float,
        learning_rate: float = 0.08,
        fatigue_delta: float = 0.0,
        persist: bool = True,
    ) -> float:
        """Slow-timescale weight update from real outcome (+1 good, -1 bad/wasted)."""
        with self._lock:
            st = self._materialize_unlocked(node_name, now)
            r = _clamp(reward, -1.0, 1.0)
            st.slow_weight = _clamp(st.slow_weight + learning_rate * r, SLOW_WEIGHT_MIN, SLOW_WEIGHT_MAX)
            if r > 0.0:
                st.fatigue = _clamp(st.fatigue - 0.10 * r, 0.0, 1.5)
            elif r < 0.0:
                st.fast_activation = _clamp(st.fast_activation + 0.25 * r, -1.0, 1.0)
                if fatigue_delta > 0.0:
                    st.fatigue = _clamp(st.fatigue + float(fatigue_delta), 0.0, 1.5)
            if persist:
                self.persist(now=now)
            return round(st.slow_weight, 5)

    def reinforce_chain(
        self,
        chain: Sequence[str] | str,
        precursor_nodes: Sequence[str] = (),
        *,
        reward: float | None = None,
        net_value: float | None = None,
        now: float,
        learning_rate: float = 0.08,
        precursor_decay: float = 0.6,
        fatigue_delta: float = 0.0,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Propagate one settled reward along a causal chain.

        `reinforce_chain(chain, reward=r, now=t)`: `chain[0]` is the branch that woke and
        `chain[1:]` its precursors, nearest first. Returns `{node_name: new_slow_weight}`.

        Legacy form `reinforce_chain(target, precursors, net_value=r, now=t)` is the same update
        and returns `{'target_weight', 'net_value', 'precursors', 'edges_updated'}`.

        A positive reward strengthens the target and (with exponential hop decay) the acting
        precursors, relieves their fatigue and reinforces the directed edges `precursor -> target`;
        a negative reward weakens them. Posture/silence nodes take no credit and no blame.
        """
        chain_form = not isinstance(chain, str)
        if chain_form:
            seq = [str(x or "").strip() for x in (chain or ())]
            seq = [x for x in seq if x]
            if not seq:
                return {}
            target_node = seq[0]
            precursor_nodes = tuple(seq[1:]) + tuple(precursor_nodes or ())
        else:
            target_node = chain
        value = reward if reward is not None else net_value
        if value is None:
            raise TypeError("reinforce_chain needs reward= (or the legacy net_value=)")
        r = _clamp(value, -1.5, 1.5)
        decay = _clamp(precursor_decay, 0.1, 0.95)
        seen: set[str] = {str(target_node or "").strip()}
        chain: list[str] = []
        passive = self.passive_nodes
        skipped_passive: list[str] = []
        for raw in precursor_nodes or ():
            cname = str(raw or "").strip()
            if cname and cname in passive:
                # A posture/silence node cannot have caused the wake: no credit, no blame.
                if cname not in skipped_passive:
                    skipped_passive.append(cname)
                continue
            if cname and cname not in seen:
                seen.add(cname)
                chain.append(cname)
                if len(chain) >= 6:
                    break
        precursor_weights: dict[str, float] = {}
        edges_updated: list[str] = []
        with self._lock:
            t_st = self._materialize_unlocked(target_node, now)
            t_st.slow_weight = _clamp(t_st.slow_weight + learning_rate * r, SLOW_WEIGHT_MIN, SLOW_WEIGHT_MAX)
            if r > 0.0:
                t_st.fatigue = _clamp(t_st.fatigue - 0.10 * r, 0.0, 1.5)
            elif r < 0.0:
                t_st.fast_activation = _clamp(t_st.fast_activation + 0.25 * r, -1.0, 1.0)
                if fatigue_delta > 0.0:
                    t_st.fatigue = _clamp(t_st.fatigue + float(fatigue_delta), 0.0, 1.5)
            target_weight = round(t_st.slow_weight, 5)

            for hop, pname in enumerate(chain):
                hop_r = r * (decay ** (hop + 1))
                p_st = self._materialize_unlocked(pname, now)
                p_st.slow_weight = _clamp(p_st.slow_weight + learning_rate * hop_r, SLOW_WEIGHT_MIN, SLOW_WEIGHT_MAX)
                if hop_r > 0.0:
                    p_st.fatigue = _clamp(p_st.fatigue - 0.08 * hop_r, 0.0, 1.5)
                elif hop_r < 0.0:
                    p_st.fast_activation = _clamp(p_st.fast_activation + 0.15 * hop_r, -1.0, 1.0)
                    p_st.fatigue = _clamp(p_st.fatigue + 0.12 * abs(hop_r), 0.0, 1.5)
                precursor_weights[pname] = round(p_st.slow_weight, 5)

                old_edge = self._edges.get(pname, {}).get(target_node, 0.0)
                edge_delta = 0.12 * hop_r if hop_r >= 0.0 else 0.10 * hop_r
                self._set_edge_unlocked(pname, target_node, old_edge + edge_delta)
                edges_updated.append(f"{pname}->{target_node}")

            if persist:
                self.persist(now=now)
        if chain_form:
            return {target_node: target_weight, **precursor_weights}
        return {
            "target_weight": target_weight,
            "net_value": round(r, 5),
            "precursors": precursor_weights,
            "edges_updated": edges_updated,
            **({"skipped_passive": skipped_passive} if skipped_passive else {}),
        }

    def inject_impulse(
        self,
        node_name: str,
        *,
        delta_activation: float,
        now: float,
        persist: bool = True,
    ) -> float:
        """External or associative fast impulse without firing fatigue."""
        with self._lock:
            st = self._materialize_unlocked(node_name, now)
            st.fast_activation = _clamp(st.fast_activation + delta_activation, -1.0, 1.0)
            if persist:
                self.persist(now=now)
            return round(st.fast_activation, 5)

    def _exp_poly_for_node(
        self,
        node: Any,
        *,
        now: float,
        loops: Sequence[Any],
        include_activation: bool = True,
        weighted: bool = False,
    ) -> tuple[float, list[tuple[float, float]], bool]:
        """Return `(const_offset, [(coeff, rate), ...], has_loops)` for unconstrained drive(now+tau)
        (for `recovery_drive` when `include_activation=False`, or for `gate_drive` when
        additionally `weighted=True`).

        Every component is an exact exponential in tau: activation and fatigue decay, the
        spontaneous recovery of a sub-baseline slow weight, and open-loop tension scaled by that
        (recovering) weight — products of exponentials are exponentials with summed rates."""
        name = _node_name(node)
        with self._lock:
            st = self._states.get(name)
            if st is None:
                w, a0, f0, tau_a, tau_f = 1.0, 0.0, 0.0, DEFAULT_TAU_ACTIVATION, DEFAULT_TAU_FATIGUE
            else:
                w = self._recovered_weight(st, now)
                a0, f0 = self._decayed_values(st, now)
                tau_a = max(0.05, st.tau_activation)
                tau_f = max(0.05, st.tau_fatigue)
            mu_w = 1.0 / max(1.0, float(self.tau_weight_recovery))

        terms: list[tuple[float, float]] = []
        if include_activation and abs(a0) > 1e-12:
            terms.append((self.beta_activation * a0, 1.0 / tau_a))
        if abs(f0) > 1e-12:
            terms.append((-self.gamma_fatigue * f0, 1.0 / tau_f))

        recovering = w < SLOW_WEIGHT_BASELINE - 1e-12
        if not include_activation and not weighted:
            # recovery_drive: neutral baseline instead of the slow weight (tension stays w-scaled)
            const_offset = SLOW_WEIGHT_BASELINE
        elif recovering:
            const_offset = SLOW_WEIGHT_BASELINE
            terms.append((-(SLOW_WEIGHT_BASELINE - w), mu_w))
        else:
            const_offset = w
        has_loops = False
        node_tags = set(_node_tags(node))
        if node_tags and loops:
            for lp in loops:
                if _loop_field(lp, "status", "") not in ("active", "incubating"):
                    continue
                raw_lp_tags = _loop_field(lp, "tags", None)
                if not raw_lp_tags:
                    continue
                lp_tags = {str(t).strip().lower() for t in raw_lp_tags if str(t).strip()}
                overlap = len(node_tags & lp_tags)
                if overlap == 0:
                    continue
                has_loops = True
                ratio = overlap / max(1, len(node_tags))
                tau_lp = max(1.0, float(_loop_field(lp, "tau_seconds", 3600.0) or 3600.0))
                mu_lp = 1.0 / tau_lp
                created_at = float(_loop_field(lp, "created_at", 0.0) or 0.0)
                salience = float(_loop_field(lp, "salience", 0.0) or 0.0)
                age0 = max(0.0, float(now) - created_at)
                base = salience * ratio
                e_lp = math.exp(-age0 / tau_lp)
                if recovering:
                    # base * (1 - D e^{-mu_w t}) * (1 - E e^{-mu_lp t}), D = 0.6 (1 - w0)
                    d_w = LOOP_TENSION_WEIGHT_SLOPE * (SLOW_WEIGHT_BASELINE - w)
                    const_offset += base
                    terms.append((-base * e_lp, mu_lp))
                    terms.append((-base * d_w, mu_w))
                    terms.append((base * d_w * e_lp, mu_lp + mu_w))
                else:
                    amp = (LOOP_TENSION_WEIGHT_FLOOR + LOOP_TENSION_WEIGHT_SLOPE * w) * base
                    const_offset += amp
                    terms.append((-amp * e_lp, mu_lp))
        return const_offset, terms, has_loops

    def next_threshold_crossing(
        self,
        node: Any,
        *,
        now: float,
        threshold: float | None = None,
        loops: Iterable[Any] | None = None,
        horizon_seconds: float = DEFAULT_FLIP_HORIZON,
        include_activation: bool = True,
        not_before: float | None = None,
    ) -> float | None:
        """Exact O(1) earliest `t` in `(now, now + horizon_seconds]` where
        `effective_drive(node, t)` (or `recovery_drive` with `include_activation=False`)
        crosses upward across `threshold`. Zero polling.

        With `threshold=None` the moving wake threshold is used: the earliest `t` where the
        competition drive `D_b(t) = gate_drive(node, t)` reaches `gamma(t)`, assuming no wake in
        between, solved per `gamma` segment (free arc: exponential polynomial plus a linear term;
        resting on a bound: exponential polynomial). `not_before` (only with `threshold=None`)
        asks for the earliest such `t >= not_before` instead, e.g. the end of a refractory period."""
        loop_tuple = tuple(loops) if loops else ()
        if threshold is None:
            return self._next_gate_crossing(
                node,
                now=float(now),
                loops=loop_tuple,
                horizon=float(horizon_seconds),
                not_before=not_before,
            )

        def signal(t: float) -> float:
            if include_activation:
                return self.effective_drive(node, now=t, loops=loop_tuple)
            return self.recovery_drive(node, now=t, loops=loop_tuple)

        cur = signal(now)
        if cur >= threshold:
            return None

        const_offset, terms, has_loops = self._exp_poly_for_node(
            node, now=now, loops=loop_tuple, include_activation=include_activation,
        )

        if terms:
            roots = _all_positive_roots_exp_poly(
                terms,
                float(threshold) - const_offset,
                max_tau=float(horizon_seconds),
            )
            for dt in roots:
                t_cand = float(now) + dt
                if signal(t_cand + 1e-6) >= threshold - 1e-5:
                    return t_cand

        if has_loops and signal(float(now) + float(horizon_seconds)) >= threshold:
            lo, hi = float(now), float(now) + float(horizon_seconds)
            for _ in range(40):
                mid = 0.5 * (lo + hi)
                if signal(mid) >= threshold:
                    hi = mid
                else:
                    lo = mid
            return hi
        return None

    def _next_gate_crossing(
        self,
        node: Any,
        *,
        now: float,
        loops: tuple[Any, ...],
        horizon: float,
        not_before: float | None = None,
    ) -> float | None:
        horizon = max(0.0, horizon)
        x0 = max(0.0, float(not_before) - now) if not_before is not None else 0.0
        if x0 > horizon:
            return None
        with self._lock:
            lam0, gam0 = self._eq_values_unlocked(now)
            cap_rate = max(MIN_CAPACITY_RATE, self._effective_capacity_unlocked()[0])
        segs = self._threshold_segments(lam0, gam0, horizon)

        def gamma_at(x: float) -> float:
            for seg in segs:
                if x <= seg[2]:
                    return self._segment_threshold(seg, x)
            return self._segment_threshold(segs[-1], x)

        def gap(x: float) -> float:
            return self.gate_drive(node, now=now + x, loops=loops, precise=True) - gamma_at(x)

        if horizon <= 0.0:
            return None
        if gap(x0) >= 0.0:
            # Already open at the starting instant: nothing to wait for, or wait for `not_before`.
            return now + x0 if x0 > 0.0 else None
        const_offset, terms, has_loops = self._exp_poly_for_node(
            node, now=now, loops=loops, include_activation=False, weighted=True,
        )
        tau = self.tau_wake_rate
        kap = self.threshold_gain
        for seg in segs:
            kind, start, end, g_s, lam_s = seg
            width = end - start
            if width <= 0.0:
                continue
            shifted = [(c * math.exp(-mu * start), mu) for c, mu in terms]
            if kind == "hold":
                roots = _all_positive_roots_exp_poly(shifted, g_s - const_offset, max_tau=width) if shifted else []
            else:
                # D(x) - gamma(x) = sum c e^{-mu x} + kappa*tau*lam_s e^{-x/tau} + kappa*lambda_cap x
                #                   - (g_s + kappa*tau*lam_s - const_offset)
                roots = _all_positive_roots_exp_poly_linear(
                    shifted + [(kap * tau * lam_s, 1.0 / tau)],
                    kap * cap_rate,
                    g_s + kap * tau * lam_s - const_offset,
                    max_tau=width,
                )
            for r in roots:
                x = start + r
                if x <= x0:
                    continue
                if gap(min(horizon, x + 1e-6)) >= -1e-9:
                    return now + x
        if has_loops and gap(horizon) >= 0.0:
            # Tension is capped (`min(LOOP_TENSION_CAP, total)`), which the exponential form does not carry.
            lo_x, hi_x = x0, horizon
            for _ in range(80):
                mid = 0.5 * (lo_x + hi_x)
                if gap(mid) >= 0.0:
                    hi_x = mid
                else:
                    lo_x = mid
            return now + hi_x
        return None

    def next_selector_crossover(
        self,
        incumbent: Any,
        challenger: Any,
        *,
        now: float,
        loops: Iterable[Any] | None = None,
        hysteresis_margin: float | None = None,
        horizon_seconds: float = DEFAULT_FLIP_HORIZON,
    ) -> float | None:
        """Exact O(1) earliest `t` in `(now, now + horizon_seconds]` where `challenger` overtakes
        `incumbent` across `hysteresis_margin` (`drive(challenger, t) - drive(incumbent, t) >= margin`)."""
        margin = self.hysteresis_margin if hysteresis_margin is None else max(0.0, float(hysteresis_margin))
        loop_tuple = tuple(loops) if loops else ()
        cur_gap = self.effective_drive(challenger, now=now, loops=loop_tuple) - self.effective_drive(
            incumbent, now=now, loops=loop_tuple
        )
        if cur_gap >= margin:
            return None

        c_ch, terms_ch, loops_ch = self._exp_poly_for_node(challenger, now=now, loops=loop_tuple)
        c_in, terms_in, loops_in = self._exp_poly_for_node(incumbent, now=now, loops=loop_tuple)
        diff_terms = list(terms_ch) + [(-c, mu) for c, mu in terms_in]
        diff_const = c_ch - c_in

        if diff_terms:
            roots = _all_positive_roots_exp_poly(
                diff_terms,
                margin - diff_const,
                max_tau=float(horizon_seconds),
            )
            for dt in roots:
                t_cand = float(now) + dt
                gap = self.effective_drive(challenger, now=t_cand + 1e-6, loops=loop_tuple) - self.effective_drive(
                    incumbent, now=t_cand + 1e-6, loops=loop_tuple
                )
                if gap >= margin - 1e-5:
                    return t_cand

        if (loops_ch or loops_in):
            end_t = float(now) + float(horizon_seconds)
            end_gap = self.effective_drive(challenger, now=end_t, loops=loop_tuple) - self.effective_drive(
                incumbent, now=end_t, loops=loop_tuple
            )
            if end_gap >= margin:
                lo, hi = float(now), end_t
                for _ in range(40):
                    mid = 0.5 * (lo + hi)
                    g = self.effective_drive(challenger, now=mid, loops=loop_tuple) - self.effective_drive(
                        incumbent, now=mid, loops=loop_tuple
                    )
                    if g >= margin:
                        hi = mid
                    else:
                        lo = mid
                return hi
        return None

    def summarize_lived_state(
        self,
        nodes: dict[str, Any],
        *,
        now: float,
        loops: Iterable[Any] = (),
        top_n: int = 3,
    ) -> str:
        """Produce a concise, natural lived-state summary without RPG numeric bars."""
        with self._lock:
            primed: list[tuple[float, str]] = []
            fatigued: list[tuple[float, str]] = []
            for name, node in nodes.items():
                inv = node.get("invariant") if isinstance(node, dict) else getattr(node, "invariant", "soft")
                enabled = node.get("enabled", True) if isinstance(node, dict) else getattr(node, "enabled", True)
                if inv != "soft" or not enabled or name not in self._states:
                    continue
                st = self._states[name]
                a, f = self._decayed_values(st, now)
                about = node.get("about") if isinstance(node, dict) else getattr(node, "about", "")
                label = str(about or name)
                if a >= 0.2:
                    primed.append((a, label))
                if f >= 0.45:
                    fatigued.append((f, label))

        primed.sort(reverse=True)
        fatigued.sort(reverse=True)

        lines: list[str] = []
        if primed:
            lines.append("Currently drawn toward: " + "; ".join(lbl for _, lbl in primed[:top_n]))
        if fatigued:
            lines.append("Recently saturated with: " + "; ".join(lbl for _, lbl in fatigued[:2]))

        active_loops = sorted(
            [lp for lp in loops if _loop_field(lp, "status", "") in ("active", "incubating")],
            key=lambda lp: self.loop_tension(lp, now),
            reverse=True,
        )
        if active_loops:
            top_loops = [
                f"{_loop_field(lp, 'title', '') or _loop_field(lp, 'what', '')} "
                f"({_loop_field(lp, 'kind', 'thread')}, place={_loop_field(lp, 'place', '')})"
                for lp in active_loops[:top_n]
            ]
            lines.append("Open threads on mind: " + "; ".join(top_loops))

        return "\n".join(lines) if lines else "Settled and quiet; no strong residual pull."
