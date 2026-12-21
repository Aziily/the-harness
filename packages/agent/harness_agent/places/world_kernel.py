"""Unified World Kernel (`world-v2`): one entity protocol, five symmetric rules.

Pure Python 3.11+ standard library plus `harness.sdk` atomic file helpers. This is the
fixed layer of the Ghost Bot v2 world: every thing in the world is an `Entity` with the
same eleven attributes, and the only behaviour the kernel adds is `R_min`, five rules that
read and write those attributes and never look at `kind`.

Model
-----
* One public mutation is one *wave*. It is staged on a copy, closed under the rules, and
  committed (memory and disk) at once; any failure leaves memory and disk as they were.
* The world has one monotonic `version` (the trajectory cursor): it advances by one for
  every committed wave that recorded at least one event.
* A write that names no `state` keeps the state it finds, except that it ends a `conflict`
  or `blocked` mark. Staleness ends only when a writer declares another state.
* `Entity.version` is the entity's own revision and its CAS token. It advances when the
  entity's content changes: a direct write, an expiry, or a stale mark from a changed
  reference. Receipts and meters (`exposed`, `conflict`, `refusal`, load, fatigue, budget)
  are written without advancing it, so an observation, a clock tick, or somebody's refused
  or conflicting attempt never invalidates another writer's token.
* Visibility: `vis` holds actor ids, or `PUBLIC_VIS` for everyone. The entity itself and
  its `owner` always see it. `vis` governs writing as well as reading.
* Capability: an action's `effect` and any `cap` granted to an entity must lie inside the
  caller's ceiling, which is `allowed_cap` when given and `DEFAULT_CAP` (no
  `irreversible`) otherwise. A ceiling that permits writing permits reading.

Rules (each can be switched off through `disabled_rules`)
---------------------------------------------------------
* `clock_and_exposure`: `advance_clock` turns entities past `expires_at` stale; every
  version advance is recorded in `payload["exposed"][source_id]` of the source itself, its
  owner, the entities its `vis` names and, for a public source, every individual (an
  entity that owns itself); the entry is removed again when the source disappears or
  stops being visible. Exposure is terminal: it triggers no rule.
* `ref_invalidation`: a version advance or removal marks everything that reaches it over
  `refs` stale, breadth first, each edge once, to the fixed point. An edge carries the
  mark only to a dependent that (itself or its owner) may see the source.
* `version_conflict`: a stale `expected_version` changes nothing and leaves a receipt and
  `state="conflict"` on the target and on the actor.
* `physical_cost_and_fatigue`: actions add load, spend budget and tire a branch on the
  actor entity; load and fatigue decay exponentially with the clock; an actor whose
  budget is spent is blocked until the budget is rewritten.
* `egress_boundary_guard`: fail closed on acting across `vis`, on an effect or a required
  or granted `cap` outside the ceiling, on a change without an actor, on changing `vis`
  or `cap` of somebody else's entity, and on referencing an entity the actor cannot see.

Kernel-written payload keys: `exposed`, `stale_refs`, `expired_at`, `conflict`,
`refusal`, `boundary_refusals`, `load`, `load_at`, `busy`, `budget`, `asleep`,
`fatigue`. Read as configuration: `load_tau`, `fatigue_tau`, `busy_threshold`.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from harness.sdk import atomic_read_text, atomic_write, file_lock

ENTITY_STATES = frozenset({"fresh", "stale", "conflict", "unread", "busy", "blocked", "failed", "ok"})
CAP_TOKENS = frozenset({"read", "reversible", "irreversible"})

PUBLIC_VIS = "*"
DEFAULT_CAP = frozenset({"read", "reversible"})
DEFAULT_LOAD_TAU = 60.0
DEFAULT_BUSY_THRESHOLD = 1.0

_ENTITY_FIELDS = (
    "id", "kind", "version", "owner", "vis", "cap", "refs", "payload", "state", "updated_at", "expires_at",
)


class WorldKernelStateError(ValueError):
    """The state file exists but is not a readable `world-v2` document."""


def _str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(str(item) for item in value)


def _num(value: Any, default: float | None) -> float | None:
    """A finite float, or `default` for anything that is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    number = float(value)
    return number if math.isfinite(number) else default


def _amount(value: Any, name: str) -> float:
    number = _num(value, None)
    if number is None or number < 0:
        raise ValueError(f"{name} must be finite and nonnegative")
    return number


def _json_payload(value: Any) -> dict[str, Any]:
    """Normalize a payload to exactly what a reload from disk would give back."""
    if not isinstance(value, dict):
        raise ValueError("payload must be a dict")
    try:
        return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise ValueError("payload must be finite JSON data") from exc


@dataclass(frozen=True)
class Entity:
    """The universal eleven-attribute entity. `kind` is an open label the kernel never reads."""

    id: str
    kind: str
    version: int = 0
    owner: str = ""
    vis: tuple[str, ...] = ()
    cap: frozenset[str] = frozenset()
    refs: tuple[str, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)
    state: str = "fresh"
    updated_at: float = 0.0
    expires_at: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "vis", _str_tuple(self.vis))
        object.__setattr__(self, "refs", _str_tuple(self.refs))
        object.__setattr__(self, "cap", frozenset(_str_tuple(self.cap)))

    def _row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "version": int(self.version),
            "owner": self.owner,
            "vis": list(self.vis),
            "cap": sorted(self.cap),
            "refs": list(self.refs),
            "payload": self.payload,
            "state": self.state,
            "updated_at": float(self.updated_at),
            "expires_at": None if self.expires_at is None else float(self.expires_at),
        }

    def to_dict(self) -> dict[str, Any]:
        row = self._row()
        row["payload"] = deepcopy(self.payload)
        return row

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Entity:
        if not isinstance(raw, dict):
            raise ValueError("entity must be a dict")
        entity_id = str(raw.get("id") or "").strip()
        if not entity_id:
            raise ValueError("entity id is required")
        payload = raw.get("payload")
        expires = raw.get("expires_at")
        return cls(
            id=entity_id,
            kind=str(raw.get("kind") or ""),
            version=max(0, int(raw.get("version") or 0)),
            owner=str(raw.get("owner") or ""),
            vis=_str_tuple(raw.get("vis")),
            cap=frozenset(_str_tuple(raw.get("cap"))),
            refs=_str_tuple(raw.get("refs")),
            payload=_json_payload(payload if payload is not None else {}),
            state=str(raw.get("state") or "fresh"),
            updated_at=float(raw.get("updated_at") or 0.0),
            expires_at=None if expires is None else float(expires),
        )


class _Wave:
    """Staged consequences of one public mutation."""

    __slots__ = ("seq", "ts", "entities", "before", "direct", "by", "sources", "events", "dirty", "refusals")

    def __init__(self, seq: int, ts: float, entities: dict[str, Entity]) -> None:
        self.seq = seq
        self.ts = ts
        self.entities = dict(entities)
        # Entities whose version advanced or that were removed -> their value before the wave.
        self.before: dict[str, Entity | None] = {}
        self.direct: set[str] = set()
        self.by: dict[str, str] = {}
        self.sources: list[str] = []
        self.events: list[dict[str, Any]] = []
        self.dirty = False
        self.refusals = 0


class WorldKernel:
    """Single connected entity state graph closed under the five `R_min` rules."""

    SCHEMA = "world-v2"
    RULE_NAMES = (
        "clock_and_exposure",
        "ref_invalidation",
        "version_conflict",
        "physical_cost_and_fatigue",
        "egress_boundary_guard",
    )

    def __init__(
        self,
        state_path: Path | str | None = None,
        *,
        clock: Callable[[], float] = time.time,
        disabled_rules: frozenset[str] = frozenset(),
    ) -> None:
        disabled = frozenset(disabled_rules)
        unknown = disabled - frozenset(self.RULE_NAMES)
        if unknown:
            raise ValueError(f"unknown rules: {sorted(unknown)}")
        self.state_path: Path | None = Path(state_path) if state_path is not None else None
        self.trajectory_path: Path | None = (
            self.state_path.with_name(f"{self.state_path.stem}.trajectory.jsonl")
            if self.state_path is not None
            else None
        )
        self.clock = clock
        self.disabled_rules = disabled
        self._lock = threading.RLock()
        self._entities: dict[str, Entity] = {}
        self._version = 0
        self._now = 0.0
        self._watermarks: dict[str, int] = {}
        self._boundary_refusals = 0
        self._history: list[dict[str, Any]] = []
        self._persisted_history_count = 0
        self._load()

    # -- persistence -----------------------------------------------------------------

    def _persisted(self) -> dict[str, Any]:
        return {
            "schema": self.SCHEMA,
            "version": self._version,
            "now": self._now,
            "entities": {eid: ent._row() for eid, ent in sorted(self._entities.items())},
            "watermarks": dict(sorted(self._watermarks.items())),
            "boundary_refusals": self._boundary_refusals,
        }

    def _load_trajectory_file(self, max_version: int) -> list[dict[str, Any]]:
        if self.trajectory_path is None or not self.trajectory_path.is_file():
            return []
        by_seq: dict[int, dict[str, Any]] = {}
        raw_bytes = self.trajectory_path.read_bytes()
        lines = raw_bytes.splitlines(keepends=True)
        offset = 0
        valid_prefix = 0
        last_idx = len(lines) - 1
        for idx, raw_line in enumerate(lines):
            next_offset = offset + len(raw_line)
            if idx == last_idx and not raw_line.endswith(b"\n"):
                # Unterminated trailing line (power-loss torn write or missing '\n'): heal by truncating tail.
                break
            stripped = raw_line.decode("utf-8").strip()
            if not stripped:
                if valid_prefix == offset:
                    valid_prefix = next_offset
                offset = next_offset
                continue
            row = json.loads(stripped)
            if not isinstance(row, dict):
                raise ValueError(f"trajectory line {idx + 1} must be a JSON object")
            seq = row.get("seq")
            events = row.get("events")
            if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1 or not isinstance(events, list):
                raise ValueError(f"trajectory line {idx + 1} has invalid wave record")
            if seq <= max_version:
                by_seq[seq] = row
                valid_prefix = next_offset
            offset = next_offset
        if valid_prefix < len(raw_bytes) and self.state_path is not None:
            # The caller holds the state lock: `max_version` is still the snapshot on disk.
            with open(self.trajectory_path, "r+b") as out:
                out.truncate(valid_prefix)
                out.flush()
                try:
                    os.fsync(out.fileno())
                except OSError:
                    pass
        return [by_seq[seq] for seq in sorted(by_seq)]

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.is_file():
            return
        # Snapshot and trajectory are read as one pair, under the lock every commit holds from
        # its trajectory append to its snapshot write. Read apart, a row another kernel is
        # committing looks like an orphan tail beyond the snapshot, and healing it deletes it.
        with file_lock(self.state_path.with_name(self.state_path.name + ".lock")):
            self._load_locked()

    def _load_locked(self) -> None:
        try:
            raw = json.loads(atomic_read_text(self.state_path))
            if not isinstance(raw, dict) or raw.get("schema") != self.SCHEMA:
                raise ValueError(f"expected schema {self.SCHEMA!r}")
            entities = {}
            for row in raw.get("entities", {}).values():
                ent = self._validated(Entity.from_dict(row))
                entities[ent.id] = ent
            watermarks = {str(k): max(0, int(v)) for k, v in raw.get("watermarks", {}).items()}
            version = max(0, int(raw.get("version") or 0))
            now = _num(raw.get("now"), 0.0)
            refusals = max(0, int(raw.get("boundary_refusals") or 0))
            if self.trajectory_path is not None and self.trajectory_path.is_file():
                history = self._load_trajectory_file(version)
                persisted_count = len(history)
            else:
                legacy_by_seq = {
                    row["seq"]: row
                    for row in raw.get("history", [])
                    if isinstance(row, dict)
                    and isinstance(row.get("seq"), int)
                    and not isinstance(row.get("seq"), bool)
                    and 1 <= row["seq"] <= version
                    and isinstance(row.get("events"), list)
                }
                history = [legacy_by_seq[seq] for seq in sorted(legacy_by_seq)]
                persisted_count = 0
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            # Never start empty over a file we cannot read: the next save would destroy it.
            raise WorldKernelStateError(f"unreadable world state at {self.state_path}: {exc}") from exc
        self._entities = entities
        self._watermarks = watermarks
        self._history = history
        self._persisted_history_count = persisted_count
        self._version = version
        self._now = now
        self._boundary_refusals = refusals

    def _save_unlocked(self, *, extra_row: dict[str, Any] | None = None) -> None:
        if self.state_path is None:
            return
        text = json.dumps(self._persisted(), ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        if self._persisted_history_count < len(self._history):
            pending_rows = self._history[self._persisted_history_count:]
            if extra_row is not None:
                pending_rows.append(extra_row)
        elif extra_row is not None:
            pending_rows = [extra_row]
        else:
            pending_rows = []
        chunk_bytes = (
            "".join(
                json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
                for row in pending_rows
            ).encode("utf-8")
            if pending_rows
            else b""
        )
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.state_path.with_name(self.state_path.name + ".lock")):
            traj_path = self.trajectory_path
            traj_existed = bool(traj_path is not None and traj_path.exists())
            traj_orig_size = traj_path.stat().st_size if (traj_path is not None and traj_existed) else 0
            attempted_append = False
            try:
                if pending_rows and traj_path is not None:
                    attempted_append = True
                    with open(traj_path, "ab") as out:
                        out.write(chunk_bytes)
                        out.flush()
                        try:
                            os.fsync(out.fileno())
                        except OSError:
                            pass
                atomic_write(self.state_path, text)
            except BaseException:
                if attempted_append and traj_path is not None:
                    try:
                        if traj_existed:
                            if traj_path.exists() and traj_path.stat().st_size != traj_orig_size:
                                with open(traj_path, "r+b") as out:
                                    out.truncate(traj_orig_size)
                                    out.flush()
                                    try:
                                        os.fsync(out.fileno())
                                    except OSError:
                                        pass
                        else:
                            traj_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise
            if pending_rows:
                self._persisted_history_count = len(self._history) + (1 if extra_row is not None else 0)

    def save(self) -> None:
        with self._lock:
            self._save_unlocked()

    # -- wave machinery ----------------------------------------------------------------

    def _run(
        self, op: Callable[[_Wave], dict[str, Any]], *, now: float | None = None, reader: str | None = None,
    ) -> dict[str, Any]:
        """Stage `op`, close it under the rules, then commit memory and disk together.

        The result is addressed to `reader`: it carries the events and the entity view
        that actor may see, and everything when there is no reader (the clock).
        """
        with self._lock:
            raw_ts = self.clock() if now is None else now
            ts = _num(raw_ts, None)
            if ts is None:
                raise ValueError("world time must be finite")
            # Commit times never go backwards: one cursor, one order.
            ts = max(ts, self._now)
            wave = _Wave(self._version + 1, ts, self._entities)
            result = op(wave)
            self._rule_ref_invalidation(wave)
            self._rule_exposure(wave)
            changed = bool(wave.events) or wave.dirty
            if changed:
                row = {"seq": wave.seq, "ts": ts, "events": wave.events} if wave.events else None
                saved = (
                    self._entities, self._version, self._now, self._boundary_refusals,
                    self._watermarks, self._persisted_history_count,
                )
                # The kernel's time is the time of its last committed wave: memory never runs ahead of disk.
                self._now = ts
                self._entities = wave.entities
                self._boundary_refusals += wave.refusals
                self._watermarks = {k: v for k, v in self._watermarks.items() if k in wave.entities or k not in saved[0]}
                if row is not None:
                    self._version = wave.seq
                try:
                    self._save_unlocked(extra_row=row)
                except BaseException:
                    (
                        self._entities, self._version, self._now, self._boundary_refusals,
                        self._watermarks, self._persisted_history_count,
                    ) = saved
                    raise
                if row is not None:
                    self._history.append(row)
            result["world_version"] = self._version
            result["events"] = json.loads(json.dumps(
                [event for event in wave.events if self._addressed(event, reader)]
            ))
            subject = result.get("entity_id")
            if subject:
                ent = self._entities.get(subject)
                result["entity"] = self._view(ent, reader) if ent is not None else None
            return result

    def _emit(self, wave: _Wave, rule: str, event: str, ent: Entity, actor: str, **extra: Any) -> None:
        wave.events.append({
            "seq": wave.seq,
            "ts": wave.ts,
            "rule": rule,
            "type": event,
            "entity_id": ent.id,
            "actor": actor,
            "entity_version": ent.version,
            "state": ent.state,
            "audience": sorted({ent.id, ent.owner, *ent.vis} - {""}),
            **extra,
        })

    def _advance(
        self, wave: _Wave, ent: Entity, before: Entity | None, rule: str, event: str, actor: str,
        *, direct: bool = False, **extra: Any,
    ) -> None:
        """Stage a version advance: the trigger of exposure and reference invalidation."""
        wave.before.setdefault(ent.id, before)
        wave.entities[ent.id] = ent
        if direct:
            wave.direct.add(ent.id)
            wave.by[ent.id] = actor
            wave.sources.append(ent.id)
        self._emit(wave, rule, event, ent, actor, **extra)

    def _mark(self, wave: _Wave, ent: Entity, rule: str, event: str, actor: str, **extra: Any) -> None:
        """Stage a receipt or meter change: no version advance, no further rule."""
        wave.entities[ent.id] = ent
        self._emit(wave, rule, event, ent, actor, **extra)

    # -- shared attribute predicates ---------------------------------------------------

    @staticmethod
    def _can_see(actor_id: str, ent: Entity) -> bool:
        if PUBLIC_VIS in ent.vis:
            return True
        return bool(actor_id) and (actor_id == ent.id or actor_id == ent.owner or actor_id in ent.vis)

    @staticmethod
    def _addressed(event: dict[str, Any], reader: str | None) -> bool:
        """Whether a trajectory event may be shown to `reader` (`None` reads everything)."""
        if reader is None:
            return True
        audience = event.get("audience", ())
        return PUBLIC_VIS in audience or (bool(reader) and reader in audience)

    @staticmethod
    def _audience(ent: Entity, entities: dict[str, Entity]) -> list[str]:
        """Ids of the existing entities a change of `ent` is exposed to.

        Always `ent` itself, its owner and those its `vis` names. A public entity is also
        exposed to every individual, that is every entity that owns itself. A public thing
        is not written into every other thing: that would store the square of the world.
        """
        named = {ent.id, ent.owner, *ent.vis}
        if PUBLIC_VIS in ent.vis:
            named.update(eid for eid, other in entities.items() if other.owner == eid)
        return [eid for eid in sorted(named) if eid in entities]

    @staticmethod
    def _may_name(holder: Entity, other: Entity | None) -> bool:
        """A receipt on `holder` may name `other` only if all who see `holder` may see `other`."""
        if other is None or holder.id == other.id or PUBLIC_VIS in other.vis:
            return True
        if PUBLIC_VIS in holder.vis:
            return False
        return {holder.id, holder.owner, *holder.vis} - {""} <= {other.id, other.owner, *other.vis}

    def _view(self, ent: Entity, reader: str | None) -> dict[str, Any]:
        """`ent` as `reader` may read it: its exposure map is cut to what the reader may see.

        An entity's `exposed` map names everything the entity itself can see. Read by the
        entity or its owner it is whole; anybody else gets only the entries about sources
        that are visible to them too, so a widely visible observer publishes nothing.
        """
        exposed = ent.payload.get("exposed")
        if reader is None or (reader and reader in (ent.id, ent.owner)) or not isinstance(exposed, dict):
            return ent.to_dict()
        row = replace(ent, payload={key: value for key, value in ent.payload.items() if key != "exposed"}).to_dict()
        row["payload"]["exposed"] = {
            source_id: deepcopy(entry) for source_id, entry in exposed.items()
            if source_id in self._entities and self._can_see(reader, self._entities[source_id])
        }
        return row

    def _validated(self, ent: Entity) -> Entity:
        if not isinstance(ent, Entity):
            raise ValueError("entity must be an Entity")
        if not isinstance(ent.id, str) or not ent.id.strip() or ent.id == PUBLIC_VIS:
            raise ValueError("entity id must be a non-empty string other than the public token")
        if ent.state not in ENTITY_STATES:
            raise ValueError(f"unknown entity state {ent.state!r}")
        if not ent.cap <= CAP_TOKENS:
            raise ValueError(f"unknown cap tokens {sorted(ent.cap - CAP_TOKENS)}")
        if ent.expires_at is not None and _num(ent.expires_at, None) is None:
            raise ValueError("expires_at must be finite or None")
        return replace(ent, payload=_json_payload(ent.payload))

    # -- rule 1: clock_and_exposure ----------------------------------------------------

    def _rule_clock(self, wave: _Wave) -> None:
        if "clock_and_exposure" in self.disabled_rules:
            return
        for eid in sorted(wave.entities):
            ent = wave.entities[eid]
            if ent.expires_at is None or wave.ts < ent.expires_at:
                continue
            if ent.payload.get("expired_at") == ent.expires_at:
                continue
            expired = replace(
                ent, state="stale", version=ent.version + 1, updated_at=wave.ts,
                payload={**ent.payload, "expired_at": ent.expires_at},
            )
            self._advance(wave, expired, ent, "clock_and_exposure", "expired", "", direct=True)

    def _rule_exposure(self, wave: _Wave) -> None:
        if "clock_and_exposure" in self.disabled_rules or not wave.before:
            return
        deltas: dict[str, dict[str, dict[str, Any] | None]] = {}
        for source_id, before in wave.before.items():
            after = wave.entities.get(source_id)
            reached: set[str] = set()
            if after is not None:
                entry = {
                    "version": after.version, "updated_at": wave.ts, "state": after.state,
                    "seq": wave.seq, "by": wave.by.get(source_id, ""),
                }
                for observer_id in self._audience(after, wave.entities):
                    reached.add(observer_id)
                    deltas.setdefault(observer_id, {})[source_id] = entry
            if before is not None:
                for observer_id in self._audience(before, wave.entities):
                    if observer_id not in reached:
                        deltas.setdefault(observer_id, {})[source_id] = None
        for observer_id, delta in deltas.items():
            observer = wave.entities[observer_id]
            old = observer.payload.get("exposed")
            exposed = dict(old) if isinstance(old, dict) else {}
            for source_id, entry in delta.items():
                if entry is None:
                    exposed.pop(source_id, None)
                else:
                    exposed[source_id] = entry
            if exposed != old:
                wave.entities[observer_id] = replace(observer, payload={**observer.payload, "exposed": exposed})

    # -- rule 2: ref_invalidation ------------------------------------------------------

    def _rule_ref_invalidation(self, wave: _Wave) -> None:
        if "ref_invalidation" in self.disabled_rules or not wave.sources:
            return
        dependents: dict[str, list[str]] = {}
        for eid in sorted(wave.entities):
            for ref in wave.entities[eid].refs:
                dependents.setdefault(ref, []).append(eid)
        expanded: set[str] = set()
        bumped: set[str] = set()
        frontier = list(wave.sources)
        while frontier:
            delta: list[str] = []
            for source_id in frontier:
                if source_id in expanded:
                    continue
                expanded.add(source_id)
                faces = [face for face in (wave.before.get(source_id), wave.entities.get(source_id)) if face]
                for dep_id in dependents.get(source_id, ()):
                    # A direct write decided its own state in this wave.
                    if dep_id == source_id or dep_id in wave.direct:
                        continue
                    dep = wave.entities[dep_id]
                    # A stale mark tells the dependent that its source moved. It travels only
                    # to a dependent that may see the source, as it was or as it is now.
                    if not any(self._can_see(who, face) for face in faces for who in (dep.id, dep.owner)):
                        continue
                    raw = dep.payload.get("stale_refs")
                    known = {str(item) for item in raw} if isinstance(raw, list) else set()
                    if dep.state == "stale" and source_id in known:
                        continue  # not a new fact: nothing to derive from it again
                    first = dep_id not in bumped
                    bumped.add(dep_id)
                    marked = replace(
                        dep,
                        state="stale",
                        version=dep.version + (1 if first else 0),
                        updated_at=wave.ts if first else dep.updated_at,
                        payload={**dep.payload, "stale_refs": sorted(known | {source_id})},
                    )
                    if first:
                        self._advance(wave, marked, dep, "ref_invalidation", "stale", "", source=source_id)
                        delta.append(dep_id)
                    else:
                        wave.entities[dep_id] = marked
            frontier = delta

    # -- rule 3: version_conflict ------------------------------------------------------

    def _rule_version_conflict(
        self, wave: _Wave, actor_id: str, target: Entity, expected_version: int | None,
    ) -> dict[str, Any] | None:
        if "version_conflict" in self.disabled_rules or expected_version is None:
            return None
        if int(expected_version) == target.version:
            return None
        for eid in dict.fromkeys((target.id, actor_id)):
            ent = wave.entities.get(eid)
            if ent is None:
                continue
            nameable = self._may_name(ent, target)
            named = target.id if nameable else ""
            actual = target.version if nameable else None
            receipt = {
                "actor": actor_id, "target": named, "expected_version": int(expected_version),
                "actual_version": actual, "at": wave.ts, "seq": wave.seq,
            }
            marked = replace(ent, state="conflict", payload={**ent.payload, "conflict": receipt})
            self._mark(
                wave, marked, "version_conflict", "conflict", actor_id,
                target=named, expected_version=int(expected_version), actual_version=actual,
            )
        return {
            "ok": False, "conflict": True, "refused": False, "reason": "version_conflict",
            "entity_id": target.id, "expected_version": int(expected_version), "actual_version": target.version,
        }

    # -- rule 4: physical_cost_and_fatigue ---------------------------------------------

    @staticmethod
    def _meters(payload: dict[str, Any], now: float) -> tuple[float, dict[str, float], float]:
        """Load and per-branch fatigue decayed to `now`, plus the busy threshold."""
        tau = _num(payload.get("load_tau"), None)
        if tau is None or tau <= 0:
            tau = DEFAULT_LOAD_TAU
        fatigue_tau = _num(payload.get("fatigue_tau"), None)
        if fatigue_tau is None or fatigue_tau <= 0:
            fatigue_tau = tau
        elapsed = max(0.0, now - (_num(payload.get("load_at"), now) or 0.0))
        load = max(0.0, _num(payload.get("load"), 0.0) or 0.0) * math.exp(-elapsed / tau)
        raw = payload.get("fatigue")
        fatigue = {}
        if isinstance(raw, dict):
            for branch, value in raw.items():
                fatigue[str(branch)] = max(0.0, _num(value, 0.0) or 0.0) * math.exp(-elapsed / fatigue_tau)
        threshold = _num(payload.get("busy_threshold"), None)
        return load, fatigue, DEFAULT_BUSY_THRESHOLD if threshold is None else threshold

    def _rule_cost_gate(self, wave: _Wave, actor_id: str, cost: float) -> dict[str, Any] | None:
        """An actor whose budget is spent cannot pay for another action."""
        if "physical_cost_and_fatigue" in self.disabled_rules or cost <= 0:
            return None
        actor = wave.entities.get(actor_id)
        budget = _num(actor.payload.get("budget"), None) if actor is not None else None
        if budget is None or budget > 0:
            return None
        receipt = {"reason": "budget_exhausted", "actor": actor_id, "cost": cost, "at": wave.ts, "seq": wave.seq}
        marked = replace(actor, state="blocked", payload={**actor.payload, "refusal": receipt, "asleep": True})
        self._mark(wave, marked, "physical_cost_and_fatigue", "blocked", actor_id, reason="budget_exhausted")
        return {"ok": False, "refused": True, "conflict": False, "reason": "budget_exhausted"}

    def _rule_cost(self, wave: _Wave, actor_id: str, cost: float, branch_id: str, fatigue_delta: float) -> None:
        if "physical_cost_and_fatigue" in self.disabled_rules:
            return
        actor = wave.entities.get(actor_id)
        if actor is None:
            return
        payload = actor.payload
        tired = bool(branch_id) and fatigue_delta > 0
        metered = cost > 0 or tired or "load" in payload or isinstance(payload.get("fatigue"), dict)
        changes: dict[str, Any] = {}
        busy = bool(payload.get("busy"))
        if metered:
            load, fatigue, threshold = self._meters(payload, wave.ts)
            load += cost
            if tired:
                fatigue[branch_id] = fatigue.get(branch_id, 0.0) + fatigue_delta
            busy = load >= threshold
            changes.update(load=load, load_at=wave.ts, busy=busy)
            if fatigue:
                changes["fatigue"] = fatigue
        budget = _num(payload.get("budget"), None)
        spent = False
        if budget is not None:
            budget = max(0.0, budget - cost)
            spent = budget <= 0
            changes.update(budget=budget, asleep=spent)
        if spent:
            state = "blocked"
        elif busy:
            state = "busy"
        elif actor.state in ("busy", "blocked", "conflict"):
            state = "ok"  # the last attempt went through: its transient mark is over
        else:
            state = actor.state
        updated = replace(actor, state=state, payload={**payload, **changes})
        if updated == actor:
            return
        self._mark(
            wave, updated, "physical_cost_and_fatigue", "metered", actor_id,
            cost=cost, branch_id=branch_id, load=updated.payload.get("load"), busy=busy,
            **({"budget": budget} if budget is not None else {}),
        )

    def _rule_cost_tick(self, wave: _Wave) -> None:
        """Materialize decay at the new clock; only a busy flip is a trajectory fact."""
        if "physical_cost_and_fatigue" in self.disabled_rules:
            return
        for eid in sorted(wave.entities):
            ent = wave.entities[eid]
            payload = ent.payload
            if "load" not in payload and not isinstance(payload.get("fatigue"), dict):
                continue
            load, fatigue, threshold = self._meters(payload, wave.ts)
            busy = load >= threshold
            changes: dict[str, Any] = {"load": load, "load_at": wave.ts, "busy": busy}
            if isinstance(payload.get("fatigue"), dict):
                changes["fatigue"] = fatigue
            state = "ok" if ent.state == "busy" and not busy else ent.state
            updated = replace(ent, state=state, payload={**payload, **changes})
            if updated == ent:
                continue
            if busy != bool(payload.get("busy")) or state != ent.state:
                self._mark(wave, updated, "physical_cost_and_fatigue", "recovered", "", load=load, busy=busy)
            else:
                wave.entities[eid] = updated
                wave.dirty = True

    # -- rule 5: egress_boundary_guard -------------------------------------------------

    def _rule_guard(
        self,
        wave: _Wave,
        actor_id: str,
        *,
        target: Entity | None,
        effect: str,
        allowed_cap: frozenset[str] | None,
        target_vis: tuple[str, ...] = (),
        required: frozenset[str] | None = None,
        grant: frozenset[str] | None = None,
        new_vis: tuple[str, ...] | None = None,
        allowed_vis: tuple[str, ...] | None = None,
        new_refs: tuple[str, ...] | None = None,
        subject: Entity | None = None,
    ) -> str:
        """Return the refusal reason, or '' when the action stays inside the boundary.

        `required` is what the action needs, `grant` is the `cap` it would leave on an
        entity; both must fit the ceiling, and only a grant is a change of ownership-held
        attributes. `subject` is the entity being created, when there is no target yet.
        """
        if "egress_boundary_guard" in self.disabled_rules:
            return ""
        if effect not in CAP_TOKENS:
            return "unknown_effect"
        if target is not None:
            if not self._can_see(actor_id, target):
                return "cross_vis"
        elif target_vis and PUBLIC_VIS not in target_vis and actor_id not in target_vis:
            return "cross_vis"
        if effect != "read" and not actor_id:
            return "anonymous"  # a change to the world has somebody to answer for it
        ceiling = (DEFAULT_CAP if allowed_cap is None else frozenset(allowed_cap)) & CAP_TOKENS
        if effect not in ceiling and not (effect == "read" and ceiling):
            return f"unauthorized_{effect}"
        for wanted in (required, grant):
            if wanted is not None and not frozenset(wanted) <= ceiling:
                return "excess_cap"
        if target is not None and actor_id not in (target.id, target.owner):
            changes_vis = new_vis is not None and set(new_vis) != set(target.vis)
            changes_cap = grant is not None and frozenset(grant) != target.cap
            if changes_vis or changes_cap:
                return "not_owner"
        if allowed_vis is not None and new_vis is not None and PUBLIC_VIS not in allowed_vis:
            # The actor, the owner and the entity itself see it whatever `vis` says.
            held = subject if subject is not None else target
            always = {actor_id} | ({held.id, held.owner} if held is not None else set())
            if not set(new_vis) - always <= set(allowed_vis):
                return "vis_escalation"
        if new_refs is not None:
            held = set(target.refs) if target is not None else set()
            for ref in new_refs:
                seen = wave.entities.get(ref)
                if ref not in held and seen is not None and not self._can_see(actor_id, seen):
                    return "cross_vis_ref"
        return ""

    def _refuse(
        self, wave: _Wave, actor_id: str, target: Entity | None, target_id: str, reason: str, effect: str,
    ) -> dict[str, Any]:
        wave.refusals += 1
        recorded = False
        for eid in dict.fromkeys((actor_id, target.id if target is not None else "")):
            ent = wave.entities.get(eid)
            if ent is None:
                continue
            # The actor's own audience must not learn the id of a target it may not see.
            named = target_id if self._may_name(ent, target) else ""
            receipt = {
                "reason": reason, "actor": actor_id, "target": named, "effect": effect,
                "at": wave.ts, "seq": wave.seq,
            }
            changes: dict[str, Any] = {"refusal": receipt}
            if eid == actor_id:
                count = ent.payload.get("boundary_refusals")
                changes["boundary_refusals"] = (count if isinstance(count, int) else 0) + 1
            marked = replace(ent, state="blocked", payload={**ent.payload, **changes})
            self._mark(
                wave, marked, "egress_boundary_guard", "refused", actor_id,
                reason=reason, effect=effect, target=named,
            )
            recorded = True
        if not recorded:
            wave.events.append({
                "seq": wave.seq, "ts": wave.ts, "rule": "egress_boundary_guard", "type": "refused",
                "entity_id": "", "actor": actor_id, "entity_version": 0, "state": "blocked",
                "audience": [actor_id] if actor_id else [], "reason": reason, "effect": effect, "target": target_id,
            })
        return {"ok": False, "refused": True, "conflict": False, "reason": reason}

    # -- mutations ---------------------------------------------------------------------

    def create_entity(
        self,
        entity: Entity,
        *,
        actor_id: str,
        allowed_vis: tuple[str, ...] | None = None,
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        actor = str(actor_id or "").strip()
        new = self._validated(entity)

        def op(wave: _Wave) -> dict[str, Any]:
            if new.id in wave.entities:
                return {"ok": False, "refused": False, "conflict": False, "reason": "exists"}
            reason = self._rule_guard(
                wave, actor, target=None, effect="reversible", allowed_cap=allowed_cap,
                grant=new.cap, new_vis=new.vis,
                allowed_vis=None if allowed_vis is None else _str_tuple(allowed_vis), new_refs=new.refs,
                subject=new,
            )
            if reason:
                return self._refuse(wave, actor, None, new.id, reason, "reversible")
            # A restored entity keeps the revision it had, so tokens held against it stay valid.
            created = replace(new, version=max(1, new.version), updated_at=wave.ts)
            self._advance(wave, created, None, "write", "created", actor, direct=True)
            return {"ok": True, "refused": False, "conflict": False, "entity_id": new.id}

        return self._run(op, reader=actor)

    def write_entity(
        self,
        entity_id: str,
        *,
        actor_id: str,
        expected_version: int | None = None,
        payload: dict[str, Any] | None = None,
        payload_patch: dict[str, Any] | None = None,
        refs: tuple[str, ...] | None = None,
        state: str | None = None,
        expires_at: float | None = ...,
        vis: tuple[str, ...] | None = None,
        cap: frozenset[str] | None = None,
        effect: str = "reversible",
        cost: float = 0.0,
        branch_id: str = "",
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        actor = str(actor_id or "").strip()
        target_id = str(entity_id or "")
        price = _amount(cost, "cost")
        new_payload = None if payload is None else _json_payload(payload)
        patch = None if payload_patch is None else _json_payload(payload_patch)
        new_refs = None if refs is None else _str_tuple(refs)
        new_vis = None if vis is None else _str_tuple(vis)
        new_cap = None if cap is None else frozenset(_str_tuple(cap))
        if new_cap is not None and not new_cap <= CAP_TOKENS:
            raise ValueError(f"unknown cap tokens {sorted(new_cap - CAP_TOKENS)}")
        if state is not None and state not in ENTITY_STATES:
            raise ValueError(f"unknown entity state {state!r}")
        if expires_at is not ... and expires_at is not None and _num(expires_at, None) is None:
            raise ValueError("expires_at must be finite or None")

        def op(wave: _Wave) -> dict[str, Any]:
            current = wave.entities.get(target_id)
            if current is None:
                return {"ok": False, "refused": False, "conflict": False, "reason": "not_found"}
            reason = self._rule_guard(
                wave, actor, target=current, effect=effect, allowed_cap=allowed_cap,
                grant=new_cap, new_vis=new_vis, new_refs=new_refs,
            )
            if reason:
                return self._refuse(wave, actor, current, target_id, reason, effect)
            blocked = self._rule_cost_gate(wave, actor, price)
            if blocked is not None:
                return blocked
            conflict = self._rule_version_conflict(wave, actor, current, expected_version)
            if conflict is not None:
                return conflict
            content = dict(current.payload) if new_payload is None else dict(new_payload)
            if patch is not None:
                content.update(patch)
            if state is not None:
                next_state = state
            elif current.state in ("conflict", "blocked"):
                next_state = "fresh"  # a receipt of a failed attempt ends with the next write that lands
            else:
                # Anything else is kept: only a write that says so declares a stale entity fresh again.
                next_state = current.state
            if next_state != "stale":
                content.pop("stale_refs", None)  # declared current against its references as they are now
            written = replace(
                current,
                version=current.version + 1,
                updated_at=wave.ts,
                payload=content,
                state=next_state,
                refs=current.refs if new_refs is None else new_refs,
                vis=current.vis if new_vis is None else new_vis,
                cap=current.cap if new_cap is None else new_cap,
                expires_at=current.expires_at if expires_at is ... else expires_at,
            )
            self._advance(wave, written, current, "write", "written", actor, direct=True, effect=effect)
            self._rule_cost(wave, actor, price, str(branch_id or ""), price)
            return {"ok": True, "refused": False, "conflict": False, "entity_id": target_id}

        return self._run(op, reader=actor)

    def remove_entity(
        self,
        entity_id: str,
        *,
        actor_id: str,
        expected_version: int | None = None,
        effect: str = "reversible",
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        actor = str(actor_id or "").strip()
        target_id = str(entity_id or "")

        def op(wave: _Wave) -> dict[str, Any]:
            current = wave.entities.get(target_id)
            if current is None:
                return {"ok": False, "refused": False, "conflict": False, "reason": "not_found"}
            reason = self._rule_guard(wave, actor, target=current, effect=effect, allowed_cap=allowed_cap)
            if reason:
                return self._refuse(wave, actor, current, target_id, reason, effect)
            conflict = self._rule_version_conflict(wave, actor, current, expected_version)
            if conflict is not None:
                return conflict
            del wave.entities[target_id]
            wave.before.setdefault(target_id, current)
            wave.sources.append(target_id)
            self._emit(wave, "write", "removed", current, actor, effect=effect)
            self._rule_cost(wave, actor, 0.0, "", 0.0)
            return {"ok": True, "refused": False, "conflict": False, "removed": current.to_dict()}

        return self._run(op, reader=actor)

    def record_action(
        self,
        actor_id: str,
        *,
        target_id: str = "",
        effect: str = "reversible",
        cost: float = 1.0,
        branch_id: str = "",
        fatigue_delta: float = 1.0,
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        actor = str(actor_id or "").strip()
        subject = str(target_id or "")
        price = _amount(cost, "cost")
        tire = _amount(fatigue_delta, "fatigue_delta")

        def op(wave: _Wave) -> dict[str, Any]:
            target = wave.entities.get(subject) if subject else None
            reason = self._rule_guard(wave, actor, target=target, effect=effect, allowed_cap=allowed_cap)
            if reason:
                return self._refuse(wave, actor, target, subject, reason, effect)
            blocked = self._rule_cost_gate(wave, actor, price)
            if blocked is not None:
                return blocked
            self._rule_cost(wave, actor, price, str(branch_id or ""), tire)
            return {"ok": True, "refused": False, "conflict": False, "entity_id": actor}

        return self._run(op, reader=actor)

    def check_boundary(
        self,
        actor_id: str,
        *,
        target_id: str = "",
        target_vis: tuple[str, ...] = (),
        effect: str = "read",
        required_cap: frozenset[str] | None = None,
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """Ask the guard without acting. A refusal is recorded exactly like a refused action."""
        actor = str(actor_id or "").strip()
        subject = str(target_id or "")
        required = None if required_cap is None else frozenset(_str_tuple(required_cap))

        def op(wave: _Wave) -> dict[str, Any]:
            target = wave.entities.get(subject) if subject else None
            reason = self._rule_guard(
                wave, actor, target=target, effect=effect, allowed_cap=allowed_cap,
                target_vis=_str_tuple(target_vis), required=required,
            )
            if reason:
                return self._refuse(wave, actor, target, subject, reason, effect)
            return {"ok": True, "refused": False, "conflict": False, "reason": ""}

        return self._run(op, reader=actor)

    def advance_clock(self, now: float) -> list[dict[str, Any]]:
        """The only way time acts on the world: expiry and decay at an explicit instant."""
        moment = _num(now, None)
        if moment is None:
            raise ValueError("world time must be finite")

        def op(wave: _Wave) -> dict[str, Any]:
            self._rule_clock(wave)
            self._rule_cost_tick(wave)
            return {}

        return self._run(op, now=moment)["events"]

    # -- reads -------------------------------------------------------------------------

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    @property
    def boundary_refusals(self) -> int:
        with self._lock:
            return self._boundary_refusals

    def get_entity(self, entity_id: str) -> Entity | None:
        with self._lock:
            ent = self._entities.get(str(entity_id or ""))
            return None if ent is None else replace(ent, payload=deepcopy(ent.payload))

    def list_entities(self, *, kind: str | None = None, owner: str | None = None) -> list[Entity]:
        with self._lock:
            return [
                replace(ent, payload=deepcopy(ent.payload))
                for _, ent in sorted(self._entities.items())
                if (kind is None or ent.kind == kind) and (owner is None or ent.owner == owner)
            ]

    def observe(self, actor_id: str) -> dict[str, Any]:
        """The actor's own entity in full plus exactly the entities whose `vis` permits it."""
        actor = str(actor_id or "").strip()
        with self._lock:
            me = self._entities.get(actor) if actor else None
            others = [
                ent for eid, ent in sorted(self._entities.items())
                if eid != actor and self._can_see(actor, ent)
            ]
            watermark = self._watermarks.get(actor, 0)
            exposed = me.payload.get("exposed") if me is not None else None
            unread = sorted(
                source_id for source_id, entry in (exposed.items() if isinstance(exposed, dict) else ())
                if isinstance(entry, dict) and source_id != actor and entry.get("by") != actor
                and isinstance(entry.get("seq"), int) and entry["seq"] > watermark
            )
            return {
                "schema": self.SCHEMA,
                "world_version": self._version,
                "actor_id": actor,
                "self": None if me is None else me.to_dict(),
                "entities": [self._view(ent, actor) for ent in others],
                "ids": sorted(([actor] if me is not None else []) + [ent.id for ent in others]),
                "watermark": watermark,
                "unread": unread,
            }

    def trajectory_since(self, since_version: int, *, actor_id: str | None = None) -> dict[str, Any]:
        """Committed waves after `since_version`. Resume from the returned `to_version`."""
        start = max(0, int(since_version))
        actor = None if actor_id is None else str(actor_id).strip()
        with self._lock:
            expected_waves = max(0, self._version - start)
            covered_waves = 0
            events = []
            for row in self._history:
                seq = row["seq"]
                if seq <= start:
                    continue
                if seq <= self._version:
                    covered_waves += 1
                for event in row["events"]:
                    if self._addressed(event, actor):
                        events.append(json.loads(json.dumps(event)))
            return {
                "from_version": start,
                "to_version": max(start, self._version),
                "events": events,
                "truncated": covered_waves < expected_waves,
            }

    def advance_watermark(self, actor_id: str, version: int) -> int:
        """Monotonic read cursor. Reading changes neither the world version nor any entity."""
        actor = str(actor_id or "").strip()
        if not actor:
            return 0
        with self._lock:
            previous = self._watermarks.get(actor, 0)
            target = max(previous, min(int(version), self._version))
            if target == previous:
                return previous
            self._watermarks[actor] = target
            try:
                self._save_unlocked()
            except BaseException:
                if previous:
                    self._watermarks[actor] = previous
                else:
                    self._watermarks.pop(actor, None)
                raise
            return target

    def snapshot(self, actor_id: str | None = None) -> dict[str, Any]:
        """Read-only view: the whole world for `None`, otherwise only what the actor may see."""
        actor = None if actor_id is None else str(actor_id).strip()
        with self._lock:
            visible = [
                ent for _, ent in sorted(self._entities.items())
                if actor is None or self._can_see(actor, ent)
            ]
            states: dict[str, int] = {}
            for ent in visible:
                states[ent.state] = states.get(ent.state, 0) + 1
            if actor is None:
                watermarks = dict(sorted(self._watermarks.items()))
                refusals = self._boundary_refusals
            else:
                watermarks = {actor: self._watermarks.get(actor, 0)}
                mine = self._entities.get(actor)
                count = mine.payload.get("boundary_refusals") if mine is not None else 0
                refusals = count if isinstance(count, int) else 0
            return {
                "schema": self.SCHEMA,
                "version": self._version,
                "now": self._now,
                "actor_id": actor,
                "entity_count": len(visible),
                "counts_by_state": dict(sorted(states.items())),
                "entities": [self._view(ent, actor) for ent in visible],
                "watermarks": watermarks,
                "boundary_refusals": refusals,
                "active_rules": [name for name in self.RULE_NAMES if name not in self.disabled_rules],
                "disabled_rules": sorted(self.disabled_rules),
            }
