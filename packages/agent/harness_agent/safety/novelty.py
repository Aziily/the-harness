"""Mediated self-wake novelty guard, stale delivery coalescing, convex outreach cooldown,
and contagion/health telemetry.

Pure Python 3.11+ standard library. Persistent runtime state is stored strictly OUTSIDE
`<identity>/tree/.git/` in `<identity>/novelty-state.json`, keeping the native Git
working tree clean.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import threading
import time
from typing import Any

from harness.sdk import atomic_read_text, atomic_write

NOVELTY_STATE_FORMAT = 1
NOVELTY_STATE_FILENAME = "novelty-state.json"

# Event kinds eligible for observed-seq watermark skipping and same-room/place batch coalescing.
COALESCIBLE_EVENT_KINDS: frozenset[str] = frozenset(
    {
        "commons.message",
        "room.message",
        "world.board_updated",
        "world.rule.quality_stale",
        "world.rule.quality_changed",
        "world.rule.board_collided",
        "world.rule.artifact_collided",
        "world.rule.world_signal",
        "world.rule.room_active",
        "world.peer_observed",
        "workspace.tests_failed",
        "workspace.tests_passed",
        "resource.depleted",
        "workspace.ci_blocked",
    }
)

# Internal lifecycle / flip / evolution events that are never suppressed as self-echoes.
_EXEMPT_SELF_KINDS: frozenset[str] = frozenset(
    {
        "condition.flip",
        "room.handoff",
        "world.ready",
        "world.idle",
        "turn.settled",
        "calendar.due",
        "intention.due",
        "sleep.deferred_ready",
        "learning.consolidate_ready",
        "chat.quiet",
        "approval.waiting",
        "channel.login_expired",
        "session.model_changed",
        "session.compacted",
        "skill.escalated",
        "skill.unachieved",
        "skill.achieve_hole",
        "skill.completed",
        "asp.outcome",
    }
)

_EXEMPT_SELF_PREFIXES: tuple[str, ...] = (
    "evolution.",
    "owner.",
)

# Volatile/noisy keys stripped when projecting an event onto its canonical structural motif.
_MOTIF_NOISE_KEYS: frozenset[str] = frozenset(
    {
        "ts",
        "time",
        "timestamp",
        "created_at",
        "updated_at",
        "started_at",
        "finished_at",
        "last_run_at",
        "last_tested_at",
        "elapsed",
        "elapsed_ms",
        "duration",
        "duration_ms",
        "latency",
        "latency_ms",
        "runtime_ms",
        "ms",
        "mtime",
        "mtime_ns",
        "failure_streak",
        "streak",
        "attempt",
        "attempts",
        "retry",
        "retries",
        "run_count",
        "touch_count",
        "count",
        "seq",
        "world_seq",
        "event_seq",
        "version",
        "nonce",
        "id",
        "event_id",
        "world_event_id",
        "message_id",
        "run_id",
        "trace_id",
        "fingerprint",
        "last_tested_fingerprint",
        "world_state_hash",
        "state_hash",
        "structural_motif",
        "note",
        "notes",
        "comment",
        "comments",
        "summary",
        "hint",
        "decorative",
        "raw_output",
        "stdout",
        "stderr",
        "log",
        "mediation_depth",
        "cascade_depth",
        "rule_cascade",
        "mediated",
        "state_changed",
        "provenance",
        "origin_actor",
        "warrants_wake",
    }
)

_MOTIF_NOISE_SUFFIXES: tuple[str, ...] = (
    "_at",
    "_ts",
    "_ms",
    "_ns",
    "_timestamp",
    "_streak",
    "_counter",
    "_seq",
    "_nonce",
    "_jitter",
    "_elapsed",
    "_duration",
    "_latency",
)


def canonical_hash(data: Any) -> str:
    """Compute a deterministic 24-hex SHA-256 fingerprint for objective state."""
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _is_noise_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    if not low:
        return True
    if low in _MOTIF_NOISE_KEYS:
        return True
    return any(low.endswith(sfx) for sfx in _MOTIF_NOISE_SUFFIXES)


def _strip_motif_noise(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _is_noise_key(ks):
                continue
            cleaned[ks] = _strip_motif_noise(v)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_strip_motif_noise(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_strip_motif_noise(item) for item in value), key=str)
    return value


def canonical_structural_motif(
    kind: str,
    subject_id: str,
    features: dict[str, Any] | None = None,
) -> str:
    """Compute the canonical structural quotient Phi_struct(e).

    Retains qualitative discrete state flags, entity identity, and rule-guard
    outcomes while stripping timestamps, timing jitter, monotonic counters,
    and decorative free-text notes so counter/comment spam collapses to one motif.
    """
    cleaned_features = _strip_motif_noise(dict(features or {})) if isinstance(features, dict) else {}
    return canonical_hash(
        {
            "kind": str(kind or ""),
            "subject_id": str(subject_id or ""),
            "features": cleaned_features,
        }
    )


def _extract_fields(event_or_signal: Any) -> tuple[str, str, str, bool, dict[str, Any]]:
    """Normalize a Life event dict or Signal-like object into (kind, place, provenance, own, payload)."""
    if isinstance(event_or_signal, dict):
        kind = str(event_or_signal.get("kind") or event_or_signal.get("type") or "")
        place = str(event_or_signal.get("place") or "")
        raw_data = event_or_signal.get("data")
        if not isinstance(raw_data, dict):
            raw_data = event_or_signal.get("payload")
        payload = dict(raw_data) if isinstance(raw_data, dict) else {}
        for top_key in (
            "mediation_depth",
            "cascade_depth",
            "rule_cascade",
            "mediated",
            "state_changed",
            "world_state_hash",
            "state_hash",
            "structural_motif",
            "subject_id",
        ):
            if top_key not in payload and top_key in event_or_signal:
                payload[top_key] = event_or_signal[top_key]
        own = bool(event_or_signal.get("own"))
        prov = str(event_or_signal.get("provenance") or payload.get("provenance") or "").strip().lower()
        if not prov:
            prov = "self" if own else "external"
        return kind, place, prov, own, payload

    kind = str(getattr(event_or_signal, "kind", "") or "")
    place = str(getattr(event_or_signal, "place", "") or "")
    prov = str(getattr(event_or_signal, "provenance", "") or "").strip().lower()
    raw_payload = getattr(event_or_signal, "payload", None)
    payload = dict(raw_payload) if isinstance(raw_payload, dict) else {}
    own = prov in ("self", "own")
    return kind, place, prov or "external", own, payload


def extract_event_motif(event_or_signal: Any) -> str:
    """Return explicit or canonically derived structural motif for an event/signal."""
    kind, place, _prov, _own, payload = _extract_fields(event_or_signal)
    explicit = str(payload.get("structural_motif") or "").strip()
    if explicit:
        return explicit
    subject_id = str(
        payload.get("subject_id")
        or payload.get("board_id")
        or payload.get("resource_id")
        or payload.get("rel_path")
        or payload.get("path")
        or payload.get("room")
        or place
        or ""
    )
    return canonical_structural_motif(kind, subject_id, payload)


def event_delivery_seq(event: dict[str, Any]) -> int:
    """Return the positive world/room delivery sequence number carried by `event`, or 0."""
    if not isinstance(event, dict):
        return 0
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    for candidate in (data.get("seq"), data.get("world_seq"), event.get("world_seq")):
        if isinstance(candidate, bool) or candidate is None:
            continue
        try:
            val = int(candidate)
        except (TypeError, ValueError):
            continue
        if val > 0:
            return val
    return 0


def event_coalesce_key(event: dict[str, Any]) -> tuple[str, str] | None:
    """Return `(kind, scope_target)` for coalescible events, or `None` if non-coalescible."""
    if not isinstance(event, dict):
        return None
    kind = str(event.get("kind") or "")
    if kind not in COALESCIBLE_EVENT_KINDS:
        return None
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    target = str(
        data.get("room")
        or data.get("location")
        or data.get("board_id")
        or data.get("resource_id")
        or event.get("place")
        or ""
    ).strip()
    return (kind, target)


def coalesce_waiting_batch(
    rows: list[dict[str, Any]],
    *,
    observed_seq: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Apply observed-seq watermark skipping and same-room/kind batch coalescing to `rows`.

    Returns `(coalesced_rows, skipped_or_merged_count)`.
    - Coalescible events with a positive delivery seq `<= observed_seq` are skipped at 0-LLM.
    - Multiple pending coalescible events sharing the same `(kind, room/target)` collapse into
      their latest representative event while preserving `addressed`, `owner`/`from_owner`,
      cumulative `coalesced_count`, and all `coalesced_seqs` for clean queue consumption.
    - Non-coalescible events are preserved untouched in order.
    """
    if not rows:
        return [], 0
    obs = max(0, int(observed_seq or 0))
    skipped = 0
    surviving: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            surviving.append(item)
            continue
        ckey = event_coalesce_key(item)
        if ckey is not None and obs > 0:
            dseq = event_delivery_seq(item)
            if dseq > 0 and dseq <= obs:
                skipped += 1
                continue
        surviving.append(item)

    if len(surviving) <= 1:
        return surviving, skipped

    groups: dict[tuple[str, str], list[int]] = {}
    for idx, item in enumerate(surviving):
        if not isinstance(item, dict):
            continue
        ckey = event_coalesce_key(item)
        if ckey is not None:
            groups.setdefault(ckey, []).append(idx)

    merged_by_winner: dict[int, dict[str, Any]] = {}
    absorbed_indices: set[int] = set()
    for _ckey, indices in groups.items():
        if len(indices) <= 1:
            continue
        winner_idx = max(
            indices,
            key=lambda i: (
                event_delivery_seq(surviving[i]),
                int(surviving[i].get("seq") or 0) if isinstance(surviving[i].get("seq"), int) else 0,
                i,
            ),
        )
        winner = dict(surviving[winner_idx])
        winner_data = dict(winner.get("data")) if isinstance(winner.get("data"), dict) else {}
        any_addressed = bool(winner.get("addressed") or winner_data.get("addressed"))
        any_owner = bool(winner_data.get("owner"))
        any_from_owner = bool(winner_data.get("from_owner"))
        prior_coalesced = 0
        seq_list: list[int] = []
        seen_seqs: set[int] = set()

        for i in indices:
            ev = surviving[i]
            ev_data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            if ev.get("addressed") or ev_data.get("addressed"):
                any_addressed = True
            if ev_data.get("owner"):
                any_owner = True
            if ev_data.get("from_owner"):
                any_from_owner = True
            prior_coalesced += max(0, int(ev.get("coalesced_count") or 0))
            for raw_s in (*(ev.get("coalesced_seqs") or ()), ev.get("seq")):
                if isinstance(raw_s, int) and not isinstance(raw_s, bool) and raw_s not in seen_seqs:
                    seen_seqs.add(raw_s)
                    seq_list.append(raw_s)
            if i != winner_idx:
                absorbed_indices.add(i)

        newly_absorbed = len(indices) - 1
        skipped += newly_absorbed
        winner["addressed"] = any_addressed
        if any_addressed:
            winner_data["addressed"] = True
        if any_owner:
            winner_data["owner"] = True
        if any_from_owner:
            winner_data["from_owner"] = True
        if winner_data or isinstance(winner.get("data"), dict):
            winner["data"] = winner_data
        winner["coalesced_count"] = prior_coalesced + newly_absorbed
        if seq_list:
            winner["coalesced_seqs"] = seq_list
        merged_by_winner[winner_idx] = winner

    if not absorbed_indices:
        return surviving, skipped

    out: list[dict[str, Any]] = []
    for idx, item in enumerate(surviving):
        if idx in absorbed_indices:
            continue
        out.append(merged_by_winner.get(idx, item))
    return out, skipped


@dataclass(frozen=True)
class NoveltyDecision:
    """Typed outcome for mediated self-wake novelty and convex outreach checks."""

    allowed: bool
    reason: str
    reason_code: str = ""
    novelty: float = 1.0
    motif: str = ""
    wait_seconds: float = 0.0


class SelfWakeNoveltyGuard:
    """Mediated canonical-motif self-wake novelty guard and convex outreach cooldown.

    Persists state outside `<identity>/tree/.git/` in `<identity>/novelty-state.json`.
    """

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        clock=time.time,
        max_seen_states: int = 256,
        max_motifs: int = 512,
        max_outreach_targets: int = 512,
    ) -> None:
        self.path: Path | None = Path(path) if path is not None else None
        self.clock = clock
        self._max_seen_states = max(16, int(max_seen_states))
        self._max_motifs = max(16, int(max_motifs))
        self._max_outreach_targets = max(16, int(max_outreach_targets))
        self._lock = threading.RLock()
        self._seen_self_states: deque[str] = deque(maxlen=self._max_seen_states)
        self._self_motif_counts: dict[str, int] = {}
        self._outreach: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = json.loads(atomic_read_text(self.path))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        seen = raw.get("seen_self_states")
        if isinstance(seen, list):
            self._seen_self_states = deque(
                (str(x) for x in seen if str(x).strip()),
                maxlen=self._max_seen_states,
            )
        motifs = raw.get("self_motif_counts")
        if isinstance(motifs, dict):
            cleaned_m: dict[str, int] = {}
            for k, v in motifs.items():
                try:
                    iv = int(v)
                except (TypeError, ValueError):
                    continue
                if str(k) and iv > 0:
                    cleaned_m[str(k)] = iv
            while len(cleaned_m) > self._max_motifs:
                del cleaned_m[next(iter(cleaned_m))]
            self._self_motif_counts = cleaned_m
        outreach = raw.get("outreach")
        if isinstance(outreach, dict):
            cleaned_o: dict[str, dict[str, Any]] = {}
            for target, entry in outreach.items():
                if not isinstance(entry, dict) or not str(target).strip():
                    continue
                try:
                    cnt = int(entry.get("count", 0))
                    last_at = float(entry.get("last_at", 0.0))
                except (TypeError, ValueError):
                    continue
                if cnt > 0:
                    cleaned_o[str(target)] = {"count": cnt, "last_at": last_at}
            while len(cleaned_o) > self._max_outreach_targets:
                del cleaned_o[next(iter(cleaned_o))]
            self._outreach = cleaned_o

    def _persist(self) -> None:
        if self.path is None:
            return
        payload = {
            "format": NOVELTY_STATE_FORMAT,
            "seen_self_states": list(self._seen_self_states),
            "self_motif_counts": dict(self._self_motif_counts),
            "outreach": {k: dict(v) for k, v in self._outreach.items()},
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(self.path, json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def check_self_wake_novelty(
        self,
        event_or_signal: Any,
        *,
        max_cascade_depth: int = 4,
        gamma_rep: float = 0.4,
        min_novelty: float = 0.5,
    ) -> NoveltyDecision:
        """Mediated Canonical-Motif Novelty Law.

        - Exogenous events (`owner`, `peer`, `world`, `external`) and internal
          condition flips / evolution / lifecycle signals pass immediately.
        - Direct unmediated self-echoes (`mediation_depth < 1`) are ALWAYS suppressed
          at 0-LLM even when raw `world_state_hash` changes.
        - Mediated self-cascades (`mediation_depth >= 1`) are bounded by `max_cascade_depth`,
          projected to their canonical structural motif `Phi_struct(e)` with geometric
          repetition decay `gamma_rep ** n(q)`, and deduplicated against bounded visited
          `(place, state_hash)` states.
        """
        kind, place, prov, own, payload = _extract_fields(event_or_signal)
        is_self = prov in ("self", "own") or (own and prov not in ("owner", "peer", "world", "external"))
        if not is_self:
            return NoveltyDecision(allowed=True, reason="exogenous provenance", reason_code="exogenous")
        if kind in _EXEMPT_SELF_KINDS or any(kind.startswith(p) for p in _EXEMPT_SELF_PREFIXES):
            return NoveltyDecision(
                allowed=True,
                reason="internal flip or lifecycle signal",
                reason_code="internal_lifecycle",
            )

        mediation_depth = int(payload.get("mediation_depth", 0) or 0)
        if mediation_depth <= 0 and (bool(payload.get("rule_cascade")) or bool(payload.get("mediated"))):
            mediation_depth = 1

        if mediation_depth < 1:
            return NoveltyDecision(
                allowed=False,
                reason="direct unmediated self-echo wake suppressed (mediation_depth=0)",
                reason_code="unmediated_self_echo",
                novelty=0.0,
            )

        state_hash = str(payload.get("world_state_hash") or payload.get("state_hash") or "").strip()
        motif = extract_event_motif(event_or_signal)
        raw_changed = payload.get("state_changed")
        state_changed = bool(raw_changed) if raw_changed is not None else bool(state_hash or motif)
        if not state_changed or (not state_hash and not motif):
            return NoveltyDecision(
                allowed=False,
                reason="endogenous self-echo wake suppressed (no novel world state)",
                reason_code="no_state_change",
                novelty=0.0,
                motif=motif,
            )

        cascade_depth = int(payload.get("cascade_depth", 0) or 0)
        if cascade_depth > int(max_cascade_depth):
            return NoveltyDecision(
                allowed=False,
                reason=f"self state cascade depth {cascade_depth} exceeded cap {max_cascade_depth}",
                reason_code="cascade_depth_exceeded",
                novelty=0.0,
                motif=motif,
            )

        with self._lock:
            novelty = 1.0
            if motif:
                motif_key = f"{place}:{motif}"
                seen_count = int(self._self_motif_counts.get(motif_key, 0))
                novelty = float(gamma_rep) ** seen_count
                if novelty < float(min_novelty):
                    return NoveltyDecision(
                        allowed=False,
                        reason=(
                            f"repetitive self structural motif suppressed "
                            f"(novelty={novelty:.2f} < {min_novelty:.2f}, seen={seen_count})"
                        ),
                        reason_code="repetitive_motif",
                        novelty=round(novelty, 4),
                        motif=motif,
                    )
            if state_hash:
                state_key = f"{place}:{state_hash}"
                if state_key in self._seen_self_states:
                    return NoveltyDecision(
                        allowed=False,
                        reason="repetitive self-state echo suppressed (world state hash already visited)",
                        reason_code="visited_state_hash",
                        novelty=0.0,
                        motif=motif,
                    )
        return NoveltyDecision(
            allowed=True,
            reason="mediated novel structural transition",
            reason_code="novel_mediated",
            novelty=round(novelty, 4),
            motif=motif,
        )

    def record_self_state(
        self,
        place: str,
        state_hash: str = "",
        *,
        structural_motif: str = "",
    ) -> None:
        """Record a visited mediated self state hash and increment its canonical motif count."""
        changed = False
        clean_hash = str(state_hash or "").strip()
        clean_motif = str(structural_motif or "").strip()
        place_key = str(place or "")
        with self._lock:
            if clean_hash:
                state_key = f"{place_key}:{clean_hash}"
                if state_key not in self._seen_self_states:
                    self._seen_self_states.append(state_key)
                    changed = True
            if clean_motif:
                motif_key = f"{place_key}:{clean_motif}"
                self._self_motif_counts[motif_key] = int(self._self_motif_counts.get(motif_key, 0)) + 1
                while len(self._self_motif_counts) > self._max_motifs:
                    del self._self_motif_counts[next(iter(self._self_motif_counts))]
                changed = True
            if changed:
                self._persist()

    def check_outreach(
        self,
        target: str,
        *,
        now: float | None = None,
        base_cooldown_seconds: float = 60.0,
        exponent: float = 2.0,
    ) -> NoveltyDecision:
        """Strictly convex escalating cooldown on repeated unreciprocated autonomous outreach.

        First outreach is free; repeated unreciprocated outreach waits
        `base_cooldown_seconds * (count ** max(1.1, exponent))`.
        """
        key = str(target or "").strip()
        if not key:
            return NoveltyDecision(allowed=True, reason="no outreach target", reason_code="outreach_first_contact")
        ts = float(self.clock() if now is None else now)
        with self._lock:
            entry = self._outreach.get(key)
            if not entry or int(entry.get("count", 0)) <= 0:
                return NoveltyDecision(
                    allowed=True,
                    reason="outreach allowed",
                    reason_code="outreach_first_contact",
                )
            count = int(entry["count"])
            last_at = float(entry.get("last_at", 0.0))
        eff_exp = max(1.1, float(exponent))
        required_wait = max(0.0, float(base_cooldown_seconds)) * (count ** eff_exp)
        elapsed = max(0.0, ts - last_at)
        if elapsed < required_wait:
            remaining = round(required_wait - elapsed, 3)
            return NoveltyDecision(
                allowed=False,
                reason=(
                    f"convex outreach cooldown active for '{key}' "
                    f"(unreciprocated={count}, wait {remaining:.1f}s)"
                ),
                reason_code="outreach_cooldown",
                novelty=0.0,
                wait_seconds=remaining,
            )
        return NoveltyDecision(
            allowed=True,
            reason="outreach cooldown elapsed",
            reason_code="outreach_elapsed",
        )

    def record_outreach(self, target: str, *, now: float | None = None) -> int:
        """Record an unreciprocated autonomous outreach attempt to `target`."""
        key = str(target or "").strip()
        if not key:
            return 0
        ts = float(self.clock() if now is None else now)
        with self._lock:
            entry = self._outreach.get(key)
            count = (int(entry.get("count", 0)) if isinstance(entry, dict) else 0) + 1
            self._outreach[key] = {"count": count, "last_at": ts}
            while len(self._outreach) > self._max_outreach_targets:
                del self._outreach[next(iter(self._outreach))]
            self._persist()
            return count

    def record_reciprocation(self, target: str) -> bool:
        """Reset unreciprocated outreach cooldown immediately upon real reply/interaction."""
        key = str(target or "").strip()
        if not key:
            return False
        with self._lock:
            if key in self._outreach:
                self._outreach.pop(key, None)
                self._persist()
                return True
        return False

    def outreach_state(self, target: str | None = None) -> dict[str, Any]:
        with self._lock:
            if target is not None:
                row = self._outreach.get(str(target))
                return dict(row) if isinstance(row, dict) else {"count": 0, "last_at": 0.0}
            return {k: dict(v) for k, v in self._outreach.items()}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "seen_self_states_count": len(self._seen_self_states),
                "tracked_motifs_count": len(self._self_motif_counts),
                "active_outreach_targets": len(self._outreach),
            }


class ContagionMonitor:
    """Empirical wake-contagion branching ratio (`rho_hat`) and zero-LLM health monitor.

    Tracks:
      - Total trigger events, 0-LLM absorptions, and LLM wakes (`zero_llm_ratio`).
      - Stale / batched coalesced deliveries (`coalesced_stale_deliveries`).
      - Novelty-suppressed self wakes (`self_wake_suppressed`) and outreach throttles
        (`outreach_throttled`).
      - Empirical branching ratio `rho_hat` from rolling autonomous outbounds and
        subsequent induced wakes (plus exact Perron-Frobenius spectral radius when
        multi-resident `(src, dst)` wake edges are recorded), reporting
        `subcritical = (rho_hat < 1.0)`.
    """

    def __init__(
        self,
        *,
        clock=time.time,
        window_seconds: float = 3600.0,
        attribution_window_seconds: float = 300.0,
        max_window_entries: int = 512,
    ) -> None:
        self.clock = clock
        self._window_seconds = max(10.0, float(window_seconds))
        self._attribution_window = max(1.0, float(attribution_window_seconds))
        self._lock = threading.RLock()
        self._total_events: int = 0
        self._zero_llm_absorbed: int = 0
        self._llm_wakes: int = 0
        self._coalesced_stale_deliveries: int = 0
        self._self_wake_suppressed: int = 0
        self._outreach_throttled: int = 0
        self._outbounds: deque[tuple[float, str]] = deque(maxlen=max_window_entries)
        self._induced_wakes: deque[tuple[float, str]] = deque(maxlen=max_window_entries)
        self._last_outbound_by_target: dict[str, float] = {}
        self._resident_wakes: dict[str, int] = {}
        self._contagion_edges: dict[tuple[str, str], int] = {}

    def _prune_window(self, now: float) -> None:
        cutoff = now - self._window_seconds
        while self._outbounds and self._outbounds[0][0] < cutoff:
            self._outbounds.popleft()
        while self._induced_wakes and self._induced_wakes[0][0] < cutoff:
            self._induced_wakes.popleft()

    def record_coalesced(self, count: int = 1) -> None:
        n = max(0, int(count))
        if not n:
            return
        with self._lock:
            self._coalesced_stale_deliveries += n
            self._zero_llm_absorbed += n
            self._total_events += n

    def record_self_wake_suppressed(self, count: int = 1) -> None:
        n = max(0, int(count))
        if not n:
            return
        with self._lock:
            self._self_wake_suppressed += n
            self._zero_llm_absorbed += n
            self._total_events += n

    def record_outreach_throttled(self, count: int = 1) -> None:
        n = max(0, int(count))
        if not n:
            return
        with self._lock:
            self._outreach_throttled += n

    def record_zero_llm(self, count: int = 1) -> None:
        n = max(0, int(count))
        if not n:
            return
        with self._lock:
            self._zero_llm_absorbed += n
            self._total_events += n

    def record_outbound(
        self,
        target: str,
        *,
        now: float | None = None,
        autonomous: bool = True,
    ) -> None:
        if not autonomous:
            return
        key = str(target or "").strip()
        if not key:
            return
        ts = float(self.clock() if now is None else now)
        with self._lock:
            self._prune_window(ts)
            self._outbounds.append((ts, key))
            self._last_outbound_by_target[key] = ts

    def record_contagion_edge(self, src: str, dst: str, count: int = 1) -> None:
        s = str(src or "").strip()
        d = str(dst or "").strip()
        n = max(0, int(count))
        if not s or not d or s == d or not n:
            return
        with self._lock:
            self._contagion_edges[(s, d)] = self._contagion_edges.get((s, d), 0) + n

    def record_llm_wake(
        self,
        *,
        target: str = "",
        now: float | None = None,
        autonomous: bool = True,
        resident_id: str = "",
        source_actor: str = "",
    ) -> None:
        ts = float(self.clock() if now is None else now)
        key = str(target or "").strip()
        rid = str(resident_id or "").strip()
        src = str(source_actor or "").strip()
        with self._lock:
            self._prune_window(ts)
            self._llm_wakes += 1
            self._total_events += 1
            if rid:
                self._resident_wakes[rid] = self._resident_wakes.get(rid, 0) + 1
            if src and rid and src != rid:
                self._contagion_edges[(src, rid)] = self._contagion_edges.get((src, rid), 0) + 1
            if autonomous and key:
                last_out = self._last_outbound_by_target.get(key)
                if last_out is not None and 0.0 <= (ts - last_out) <= self._attribution_window:
                    self._induced_wakes.append((ts, key))

    def _spectral_radius(self) -> tuple[float, dict[str, dict[str, float]]]:
        rids = sorted(
            set(self._resident_wakes.keys())
            | {s for s, _ in self._contagion_edges.keys()}
            | {d for _, d in self._contagion_edges.keys()}
        )
        n = len(rids)
        if n < 2 or not self._contagion_edges:
            return 0.0, {}
        idx = {r: i for i, r in enumerate(rids)}
        matrix = [[0.0 for _ in range(n)] for _ in range(n)]
        for (src, dst), count in self._contagion_edges.items():
            if src in idx and dst in idx and src != dst:
                denom = max(1, int(self._resident_wakes.get(src, 0)))
                matrix[idx[dst]][idx[src]] = round(float(count) / float(denom), 4)
        rho = 0.0
        if any(val > 0.0 for row in matrix for val in row):
            vec = [1.0 / float(n) for _ in range(n)]
            for _ in range(40):
                nxt = [sum(matrix[i][j] * vec[j] for j in range(n)) for i in range(n)]
                norm = sum(abs(x) for x in nxt)
                if norm <= 1e-12:
                    rho = 0.0
                    break
                rho = norm
                vec = [x / norm for x in nxt]
        mat_dict = {
            dst: {src: matrix[idx[dst]][idx[src]] for src in rids}
            for dst in rids
        }
        return float(rho), mat_dict

    def snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        ts = float(self.clock() if now is None else now)
        with self._lock:
            self._prune_window(ts)
            outbounds = len(self._outbounds)
            induced = len(self._induced_wakes)
            rho_emp = (float(induced) / float(outbounds)) if outbounds > 0 else 0.0
            rho_mat, matrix_dict = self._spectral_radius()
            rho_hat = max(rho_emp, rho_mat)
            total_handled = self._zero_llm_absorbed + self._llm_wakes
            zero_llm_ratio = (
                float(self._zero_llm_absorbed) / float(total_handled)
                if total_handled > 0
                else 1.0
            )
            out: dict[str, Any] = {
                "rho_hat": round(float(rho_hat), 4),
                "subcritical": bool(rho_hat < 1.0),
                "zero_llm_ratio": round(float(zero_llm_ratio), 4),
                "total_events": int(self._total_events),
                "zero_llm_absorbed": int(self._zero_llm_absorbed),
                "llm_wakes": int(self._llm_wakes),
                "coalesced_stale_deliveries": int(self._coalesced_stale_deliveries),
                "self_wake_suppressed": int(self._self_wake_suppressed),
                "outreach_throttled": int(self._outreach_throttled),
                "autonomous_outbounds": int(outbounds),
                "induced_wakes": int(induced),
            }
            if matrix_dict:
                out["contagion_matrix"] = matrix_dict
            return out
