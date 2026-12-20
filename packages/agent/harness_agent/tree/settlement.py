"""Delayed credit for model wakes. The caller owns persistence and absorption."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from threading import RLock
from typing import Any

from harness_agent.tree.dynamics import DEFAULT_SERIAL_CAPACITY_RATE
from harness_agent.tree.evolution import normalize_do_for_tree, normalize_event_view
from harness_agent.tree.reactions import (
    _infer_kind,
    _matches_event_or_outcome,
    _sort_key,
    holds,
    is_situation,
)


@dataclass(frozen=True)
class PendingWake:
    episode_id: int
    chat: str
    branch: str
    trigger_event: dict[str, Any]
    verbs: tuple[str, ...]
    precursor_nodes: tuple[str, ...]
    world_version: int
    wake_ts: float
    deadline_ts: float
    has_substantive_work: bool = False
    was_silent: bool = False
    context_nodes: tuple[str, ...] = ()
    terminal: bool = False


@dataclass(frozen=True)
class SettlementOutcome:
    episode_id: int
    y_k: int
    gain: int
    coverable: bool
    cover_leaf: str
    net_reward: float
    marginal_cost: float
    branch: str
    precursor_nodes: tuple[str, ...]
    chain_result: dict[str, Any] | None
    consequences: dict[str, Any]
    should_absorb: bool
    settled_ts: float


class EvolutionSettler:
    """Track outstanding episodes and one-shot credit independently of delivery cursors."""

    def __init__(
        self,
        *,
        capacity_rate: float | None = None,
        target_wake_rate: float | None = None,
        default_delay_s: float | None = None,
        min_delay_s: float | None = None,
        max_delay_s: float | None = None,
    ) -> None:
        # lambda_cap is measured in wakes per second. Tests may override the period.
        rate = (
            target_wake_rate
            if target_wake_rate is not None
            else (capacity_rate if capacity_rate is not None else DEFAULT_SERIAL_CAPACITY_RATE)
        )
        if default_delay_s is not None:
            self.default_delay_s = float(default_delay_s)
        else:
            raw_delay = 1.0 / max(float(rate), 1e-6)
            if min_delay_s is not None:
                raw_delay = max(float(min_delay_s), raw_delay)
            if max_delay_s is not None:
                raw_delay = min(float(max_delay_s), raw_delay)
            self.default_delay_s = raw_delay
        self._lock = RLock()
        self._pending: dict[int, PendingWake] = {}
        self._claimed: set[int] = set()
        self._settled: dict[int, SettlementOutcome] = {}

    def to_state(self) -> dict[str, Any]:
        # A claim lasts only until settle or restart. A checkpoint taken after
        # collect_due must still contain the original wake and query cursor.
        with self._lock:
            return {
                "pending": [asdict(p) for p in self._pending.values()],
                "settled": [asdict(r) for r in self._settled.values()],
            }

    @classmethod
    def from_state(
        cls,
        data: dict[str, Any],
        *,
        capacity_rate: float | None = None,
        target_wake_rate: float | None = None,
        default_delay_s: float | None = None,
        min_delay_s: float | None = None,
        max_delay_s: float | None = None,
    ) -> EvolutionSettler:
        queue = cls(
            capacity_rate=capacity_rate,
            target_wake_rate=target_wake_rate,
            default_delay_s=default_delay_s,
            min_delay_s=min_delay_s,
            max_delay_s=max_delay_s,
        )
        for row in data.get("settled", ()):
            receipt = SettlementOutcome(
                **{**row, "precursor_nodes": tuple(row["precursor_nodes"])}
            )
            queue._settled[receipt.episode_id] = receipt
        for row in data.get("pending", ()):
            fields = dict(row)
            for key in ("verbs", "precursor_nodes", "context_nodes"):
                fields[key] = tuple(fields.get(key, ()))
            fields.setdefault("deadline_ts", fields["wake_ts"] + queue.default_delay_s)
            queue.enqueue(PendingWake(**fields))
        return queue

    def enqueue(self, pending: PendingWake) -> PendingWake:
        with self._lock:
            if pending.episode_id in self._settled:
                return pending
            recorded = self._pending.setdefault(pending.episode_id, deepcopy(pending))
            return deepcopy(recorded)

    def pending(self) -> list[PendingWake]:
        with self._lock:
            return [
                deepcopy(p)
                for key, p in self._pending.items()
                if key not in self._claimed
            ]

    @staticmethod
    def is_coverable(
        tree_nodes: Sequence[dict[str, Any]], trigger_event: dict[str, Any]
    ) -> tuple[bool, str]:
        """Find a matching zero-model path in the supplied wake-time snapshot."""
        # Maintenance also imports the settler at runtime. Use its canonical
        # built-in skill classification without an import cycle at startup.
        from harness_agent.runtime.maintenance import classify_tick_plane

        view = normalize_event_view(trigger_event)
        if not isinstance(trigger_event.get("event"), dict):
            # Raw events precede the wake. The replay helper's synthetic
            # wake action would light up context providers on every event.
            view.pop("action", None)

        # As in Tree.judge_tick, a general situation (e.g. shared-room
        # context) does not answer an event. The event guard may live on a
        # composite. Settlement also admits event-specific inject leaves.
        no_event = {**view, "event": None}
        children = defaultdict(list)
        for node in tree_nodes:
            children[node.get("parent")].append(node)

        # Each subtree answers MISS (nothing here takes x), WAKE (a wake takes it) or COVER (a
        # zero-model leaf takes it). An ordered selector stops at its first child that does not
        # miss, as dispatch does: a wake seated before a broader zero-model leaf preempts it, so
        # x is not covered. Modulated selectors and other composites scan every child, a COVER
        # anywhere winning, as before.
        miss, wake, cover = (0, ""), (1, ""), 2

        def visit(node, event_matched):
            name = node["name"]
            if name == "self_maintenance" or not node.get("enabled", True):
                return miss
            if node.get("invariant") != "hard" and str(
                node.get("stage")
            ).strip().lower() in ("shadow", "proposed"):
                return miss
            when = node.get("when") or {"always": True}
            if not holds(when, view):
                return miss
            if not event_matched and not is_situation(when):
                event_matched = _matches_event_or_outcome(when, view) or not holds(
                    when, no_event
                )
            kind = _infer_kind(node, bool(children.get(name)))
            if kind != "leaf":
                ordered = kind == "selector" and str(
                    node.get("selection") or "ordered"
                ).strip().lower() != "modulated"
                return scan(children.get(name, ()), event_matched, ordered)
            if not event_matched or not node.get("do"):
                return miss
            answer = normalize_do_for_tree(node["do"])
            if "wake" in answer:
                return wake
            if not {"skill", "nothing", "inject"}.intersection(answer):
                return miss
            if classify_tick_plane({"answer": answer}) == "self_maintenance":
                return miss
            return (cover, name)

        def scan(kids, event_matched, ordered):
            seen_wake = False
            for child in sorted(kids, key=_sort_key):
                result = visit(child, event_matched)
                if result[0] == cover:
                    return result
                if result[0] == wake[0]:
                    if ordered:
                        return wake
                    seen_wake = True
            return wake if seen_wake else miss

        result = scan(children.get(None, ()), not view["event"].get("kind"), False)
        return (True, result[1]) if result[0] == cover else (False, "")

    def due(
        self,
        now: float,
        *,
        read_consequences: Callable[[int, str], dict[str, Any]] | None = None,
    ) -> Iterator[tuple[PendingWake, dict[str, Any]]]:
        """Readiness without a claim. Terminal actions have no external consequence window."""
        for p in self.pending():
            if p.terminal:
                yield p, {}
                continue
            trajectory = read_consequences(p.world_version, p.chat) if read_consequences else {}
            if trajectory.get("events") or now >= p.deadline_ts:
                yield p, trajectory

    def collect_due(
        self,
        now: float,
        *,
        read_consequences: Callable[[int, str], dict[str, Any]] | None = None,
    ) -> list[tuple[PendingWake, dict[str, Any]]]:
        """Claim arrived or expired episodes using explicit, non-consuming reads.

        The reader takes (world_version, chat). After a late scan the caller
        must re-read through deadline_ts before judging gain, including the
        historical agent state. Filtering just the returned events is unsafe.
        """
        # Never call into Life while holding the queue lock. Stage the reads
        # before claiming so a failed lookup cannot strand a partial batch.
        ready = list(self.due(now, read_consequences=read_consequences))
        with self._lock:
            batch = [
                (p, t)
                for p, t in ready
                if p.episode_id in self._pending and p.episode_id not in self._claimed
            ]
            self._claimed.update(p.episode_id for p, _ in batch)
            return batch

    def settle(
        self,
        pending: PendingWake,
        *,
        tree_nodes: Sequence[dict[str, Any]],
        dynamics: Any,
        consequences: dict[str, Any],
        gain: bool | int,
        now: float,
    ) -> SettlementOutcome:
        """Score once against the frozen tree, at the current marginal cost."""
        key = pending.episode_id
        with self._lock:
            if key in self._settled:
                return deepcopy(self._settled[key])
            p = self._pending.get(key, pending)
            self._claimed.discard(key)
            covered, leaf = self.is_coverable(tree_nodes, p.trigger_event)
            y_k = int(bool(gain) and not covered)
            cost = dynamics.marginal_cost(now)
            reward = dynamics.net_reward(y_k, now=now)
            chain = dynamics.reinforce_chain(
                [p.branch, *p.precursor_nodes], reward=reward, now=now
            )
            outcome = SettlementOutcome(
                episode_id=key,
                y_k=y_k,
                gain=int(bool(gain)),
                coverable=covered,
                cover_leaf=leaf,
                net_reward=reward,
                marginal_cost=cost,
                branch=p.branch,
                precursor_nodes=p.precursor_nodes,
                chain_result=chain,
                consequences=consequences,
                should_absorb=bool(y_k),
                settled_ts=now,
            )
            # Keep a receipt for out-of-order retries, without archiving the
            # world trajectory or reissuing the one-shot absorption decision.
            self._settled[key] = replace(
                outcome, consequences={}, chain_result=None, should_absorb=False
            )
            self._pending.pop(key, None)
            return outcome
