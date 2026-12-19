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


class CognitiveDynamics:
    """Two-timescale activation, fatigue, hysteresis, signed lateral coupling, and exact flip solver."""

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
    ) -> None:
        self.path: Path | None = Path(path) if path is not None else None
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
        if self.path is not None:
            self.reload()
        if initial_weights:
            for name, w in initial_weights.items():
                if name not in self._states:
                    self._states[name] = NodeDynamicsState(slow_weight=_clamp(w, 0.1, 2.0))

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
            )
            clone._states = deepcopy(self._states)
            clone._edges = deepcopy(self._edges)
            clone._incumbents = dict(self._incumbents)
            clone._recent_fires = list(self._recent_fires)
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
                    slow_weight=_clamp(raw.get("slow_weight", 1.0), 0.1, 2.0),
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
                    slow_weight=_clamp(default_weight, 0.1, 2.0),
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
            st.slow_weight = _clamp(weight, 0.1, 2.0)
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

    def _materialize_unlocked(self, node_name: str, now: float) -> NodeDynamicsState:
        st = self._states.get(node_name)
        if st is None:
            st = NodeDynamicsState(updated_at=float(now))
            self._states[node_name] = st
            return st
        a, f = self._decayed_values(st, now)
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
            slow_w = st.slow_weight if st is not None else 1.0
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
        return min(1.5, total) * (0.4 + 0.6 * slow_w)

    def effective_drive(
        self,
        node: Any,
        *,
        now: float,
        loops: Iterable[Any] | None = None,
    ) -> float:
        """Compute current continuous drive `score(u, t)` without mutating state."""
        name = _node_name(node)
        with self._lock:
            st = self._states.get(name)
            if st is None:
                w, a, f = 1.0, 0.0, 0.0
            else:
                w = st.slow_weight
                a, f = self._decayed_values(st, now)
        tension = self.node_loop_drive(node, now, loops or ())
        return round(w + self.beta_activation * a - self.gamma_fatigue * f + tension, 5)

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
        persist: bool = True,
    ) -> dict[str, float]:
        """Record that `node_name` fired: add calibrated afterglow + refractory fatigue dip
        and propagate bounded signed 1-hop lateral impulses."""
        with self._lock:
            st = self._materialize_unlocked(node_name, now)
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
            st.slow_weight = _clamp(st.slow_weight + learning_rate * r, 0.1, 2.0)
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
        target_node: str,
        precursor_nodes: Sequence[str] = (),
        *,
        net_value: float,
        now: float,
        learning_rate: float = 0.08,
        precursor_decay: float = 0.6,
        fatigue_delta: float = 0.0,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Propagate net-value outcome (`net_value`) to `target_node` and causally preceding nodes.

        Positive `net_value` (valuable novel wake) strengthens both `target_node` and the
        precursor zero-LLM/exploration nodes that led into it (with exponential hop decay),
        relieves their fatigue, and reinforces directed causal edges `precursor -> target`.
        Negative `net_value` (wasted/ignored wake) weakens them and adds local fatigue.
        """
        r = _clamp(net_value, -1.5, 1.5)
        decay = _clamp(precursor_decay, 0.1, 0.95)
        seen: set[str] = {str(target_node or "").strip()}
        chain: list[str] = []
        for raw in precursor_nodes or ():
            cname = str(raw or "").strip()
            if cname and cname not in seen:
                seen.add(cname)
                chain.append(cname)
                if len(chain) >= 6:
                    break
        precursor_weights: dict[str, float] = {}
        edges_updated: list[str] = []
        with self._lock:
            t_st = self._materialize_unlocked(target_node, now)
            t_st.slow_weight = _clamp(t_st.slow_weight + learning_rate * r, 0.1, 2.0)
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
                p_st.slow_weight = _clamp(p_st.slow_weight + learning_rate * hop_r, 0.1, 2.0)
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
        return {
            "target_weight": target_weight,
            "net_value": round(r, 5),
            "precursors": precursor_weights,
            "edges_updated": edges_updated,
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
    ) -> tuple[float, list[tuple[float, float]], bool]:
        """Return `(const_offset, [(coeff, rate), ...], has_loops)` for unconstrained drive(now+tau)."""
        name = _node_name(node)
        with self._lock:
            st = self._states.get(name)
            if st is None:
                w, a0, f0, tau_a, tau_f = 1.0, 0.0, 0.0, DEFAULT_TAU_ACTIVATION, DEFAULT_TAU_FATIGUE
            else:
                w = st.slow_weight
                a0, f0 = self._decayed_values(st, now)
                tau_a = max(0.05, st.tau_activation)
                tau_f = max(0.05, st.tau_fatigue)

        terms: list[tuple[float, float]] = []
        if abs(a0) > 1e-12:
            terms.append((self.beta_activation * a0, 1.0 / tau_a))
        if abs(f0) > 1e-12:
            terms.append((-self.gamma_fatigue * f0, 1.0 / tau_f))

        const_offset = w
        has_loops = False
        node_tags = set(_node_tags(node))
        if node_tags and loops:
            scale = 0.4 + 0.6 * w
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
                created_at = float(_loop_field(lp, "created_at", 0.0) or 0.0)
                salience = float(_loop_field(lp, "salience", 0.0) or 0.0)
                age0 = max(0.0, float(now) - created_at)
                amp = scale * salience * ratio
                const_offset += amp
                terms.append((-amp * math.exp(-age0 / tau_lp), 1.0 / tau_lp))
        return const_offset, terms, has_loops

    def next_threshold_crossing(
        self,
        node: Any,
        *,
        threshold: float,
        now: float,
        loops: Iterable[Any] | None = None,
        horizon_seconds: float = 7200.0,
    ) -> float | None:
        """Exact O(1) earliest `t` in `(now, now + horizon_seconds]` where
        `effective_drive(node, t)` crosses upward across `threshold`. Zero polling."""
        loop_tuple = tuple(loops) if loops else ()
        cur = self.effective_drive(node, now=now, loops=loop_tuple)
        if cur >= threshold:
            return None

        const_offset, terms, has_loops = self._exp_poly_for_node(node, now=now, loops=loop_tuple)

        if terms:
            roots = _all_positive_roots_exp_poly(
                terms,
                float(threshold) - const_offset,
                max_tau=float(horizon_seconds),
            )
            for dt in roots:
                t_cand = float(now) + dt
                if self.effective_drive(node, now=t_cand + 1e-6, loops=loop_tuple) >= threshold - 1e-5:
                    return t_cand

        if has_loops and self.effective_drive(node, now=float(now) + float(horizon_seconds), loops=loop_tuple) >= threshold:
            lo, hi = float(now), float(now) + float(horizon_seconds)
            for _ in range(40):
                mid = 0.5 * (lo + hi)
                if self.effective_drive(node, now=mid, loops=loop_tuple) >= threshold:
                    hi = mid
                else:
                    lo = mid
            return hi
        return None

    def next_selector_crossover(
        self,
        incumbent: Any,
        challenger: Any,
        *,
        now: float,
        loops: Iterable[Any] | None = None,
        hysteresis_margin: float | None = None,
        horizon_seconds: float = 7200.0,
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
