"""Orthogonal self-maintenance engine and L4 same-tick arbitration (v2.1 Spec).

Implements:
- Single-tick L4 arbitration (`arbitrate_tick`) enforcing `safety > dispatch > self_maintenance`,
  zero owner-latency blocking, shared read-only snapshot isolation, and deterministic commit
  order (`builtin.compact_context -> builtin.curate_experience -> builtin.update_memory ->
  builtin.evolve_tree`).
- Four orthogonal builtin atomic maintenance skills with independent non-maintenance high-water
  cursors (`last_source_seq`), atomic cursor+artifact commits, `source_event_id` idempotent
  deduplication (G9), `ExperienceStream` epoch CAS (I7/G5), L4 red-line immunity (I2/G6),
  waking-priority conflict marking (I1/G6), write read-back + capacity verification (I5/G10),
  compaction debounce circuit-breaker (G12), and isomorphic action ledger attribution
  (`kind="maintenance"`, `trigger_initiator="own"`, `trigger_channel_trust="private_owner"`).
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
import inspect
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any

from harness.sdk import atomic_read_text, atomic_write, file_lock, sha256
from harness_agent.places.chats import MAIN, MAINTENANCE
from harness_agent.memory.experience import classify_action_signal
from harness_agent.memory.state import read as read_json_file, save as save_json_file
from harness_agent.tree.dynamics import DEFAULT_SERIAL_CAPACITY_RATE, DEFAULT_TAU_WAKE_RATE
from harness_agent.tree.evolution import (
    BLANK_MODEL_SYSTEM_PROMPT,
    SolidifyResult,
    SplitResult,
    build_blank_maintenance_prompt,
    build_blank_settlement_prompt,
    build_negative_sentinel_views,
    build_split_counterexample_prompt,
    check_absorb_plan,
    check_irreversible_effects,
    ensure_modulated_branch_when,
    extract_json_object,
    extract_peer_contexts_from_views,
    extract_places_from_condition,
    extract_wake_hint,
    has_specific_constraint,
    infer_discriminating_predicate,
    is_non_generalizable_kv,
    is_world_idle_only_when,
    modulated_selector_priority,
    normalize_branch_decorator,
    normalize_do_for_tree,
    normalize_event_view,
    plan_counterexample_split,
    predicate_targets_room_handoff,
    replay_predicate_check,
    sanitize_node_name,
    select_prunable_soft_leaves,
    summarize_leaf_about,
    validate_generalizable_predicate,
)
from harness_agent.tree.reactions import check_condition, holds, is_executable_skill_row
from harness_agent.tree.settlement import EvolutionSettler, PendingWake
from harness_agent.tree.tree_git import SEED_NODE_NAMES, T_MIN_HARD_NODES, _canonical_node_payload

_LOG = logging.getLogger(__name__)

DEFAULT_ADOPTION_THRESHOLD = 3
HABIT_STAGES: tuple[str, ...] = ("proposed", "shadow", "active")

MAINTENANCE_SKILLS: tuple[str, ...] = (
    "builtin.compact_context",
    "builtin.curate_experience",
    "builtin.update_memory",
    "builtin.evolve_tree",
)
_MAINTENANCE_ORDER: dict[str, int] = {
    **{name: idx for idx, name in enumerate(MAINTENANCE_SKILLS)},
    "builtin.evolve_blank": len(MAINTENANCE_SKILLS),
}
_MAINTENANCE_CURSOR_KEYS: tuple[str, ...] = (
    "curate_experience",
    "update_memory",
    "evolve_tree",
)

# L4 Red-Line targets strictly immune to offline maintenance mutations (I2).
PROTECTED_REDLINE_TARGETS: frozenset[str] = frozenset({
    "soul.md",
    "user.md",
    "soul",
    "user",
    "owner_norm",
    "owner_norms",
})

_COMPACT_MIN_GAIN = 0.05
_COMPACT_THRESHOLD = 0.70
_COMPACT_BASE_BACKOFF_SECONDS = 60.0
_COMPACT_MAX_BACKOFF_SECONDS = 1800.0
_COMPACT_CONTENTION_BASE_BACKOFF = 2.0
_COMPACT_CONTENTION_MAX_BACKOFF = 30.0


def _derive_proposed_action(cand: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """Derive a deterministic host-matchable action descriptor from a shadow habit candidate."""
    explicit = cand.get("proposed_action")
    if isinstance(explicit, dict) and explicit:
        out: dict[str, Any] = {}
        for k in ("skill", "tool", "verb", "branch"):
            v = str(explicit.get(k) or "").strip()
            if v:
                out[k] = v
        if isinstance(explicit.get("match"), dict) and explicit["match"]:
            out["match"] = dict(explicit["match"])
        if out:
            return out
    do = spec.get("do") if isinstance(spec.get("do"), dict) else {}
    if isinstance(do.get("skill"), str) and do["skill"].strip():
        return {"skill": do["skill"].strip()}
    if isinstance(do.get("inject"), dict):
        skills = [str(s).strip() for s in (do["inject"].get("skills") or ()) if str(s).strip()]
        if skills:
            return {"skill": skills[0]}
    when = spec.get("when") if isinstance(spec.get("when"), dict) else {}
    if isinstance(when.get("action"), str) and when["action"].strip():
        return {"verb": when["action"].strip()}
    return {}


def _extract_host_tool_tokens(action_row: dict[str, Any]) -> set[str]:
    """Extract exact host-recorded tool/verb/skill tokens from a persisted `self_action` row
    (never from free-form model prose)."""
    tokens: set[str] = set()
    skill = str(action_row.get("skill") or "").strip()
    if skill:
        tokens.add(skill)
    te = action_row.get("trigger_event") if isinstance(action_row.get("trigger_event"), dict) else {}
    for k in ("verb", "skill", "tool"):
        v = str(te.get(k) or "").strip()
        if v:
            tokens.add(v)
    summary = str(action_row.get("action_summary") or "").strip()
    if summary.startswith("tools:"):
        raw_list = summary[len("tools:"):].strip()
        if "(+" in raw_list:
            raw_list = raw_list.split("(+", 1)[0]
        for part in raw_list.split(","):
            tok = part.strip()
            if tok:
                tokens.add(tok)
    return tokens


def _action_matches_candidate(action_row: dict[str, Any], cand: dict[str, Any]) -> tuple[bool, str]:
    """Match a host-verified persisted `self_action` against a shadow habit's `proposed_action` (I4/G2).
    Never inspects verbal dialogue prose."""
    if not isinstance(action_row, dict) or not isinstance(cand, dict):
        return False, ""
    if action_row.get("kind") != "self_action" or action_row.get("actor") != "self":
        return False, ""
    if action_row.get("status") != "completed":
        return False, ""
    pa = cand.get("proposed_action")
    if not isinstance(pa, dict) or not pa:
        pa = _derive_proposed_action(cand, cand.get("spec") if isinstance(cand.get("spec"), dict) else {})
    if not pa:
        return False, ""
    tokens = _extract_host_tool_tokens(action_row)
    matched_parts: list[str] = []
    if pa.get("skill"):
        want_skill = str(pa["skill"]).strip()
        if want_skill not in tokens:
            return False, ""
        matched_parts.append(f"skill={want_skill}")
    for key in ("tool", "verb"):
        if pa.get(key):
            want_tok = str(pa[key]).strip()
            if want_tok not in tokens:
                return False, ""
            matched_parts.append(f"{key}={want_tok}")
    if pa.get("branch"):
        want_branch = str(pa["branch"]).strip()
        if str(action_row.get("branch") or "").strip() != want_branch:
            return False, ""
        matched_parts.append(f"branch={want_branch}")
    if isinstance(pa.get("match"), dict) and pa["match"]:
        tool_args = action_row.get("tool_args") if isinstance(action_row.get("tool_args"), dict) else {}
        trig_ev = action_row.get("trigger_event") if isinstance(action_row.get("trigger_event"), dict) else {}
        for mk, mv in pa["match"].items():
            actual = tool_args.get(mk, trig_ev.get(mk))
            if actual != mv:
                return False, ""
        matched_parts.append("match")
    if not matched_parts:
        return False, ""
    return True, ",".join(matched_parts)


def _resolve_verified_action_row(
    entries: list[dict[str, Any]],
    *,
    action_id: str | None = None,
    action_seq: int | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Strictly resolve an on-disk `ExperienceStream` row by `action_id` and/or `action_seq` (A3).

    When BOTH `action_id` and `action_seq` are supplied, they MUST identify the exact same
    on-disk row; any mismatch fails closed with `reason='action_identity_mismatch'`."""
    want_aid = str(action_id or "").strip()
    want_seq: int | None = None
    if action_seq is not None and not isinstance(action_seq, bool):
        try:
            want_seq = int(action_seq)
        except (TypeError, ValueError):
            return None, "unverified_action"
    if not want_aid and want_seq is None:
        return None, "unverified_action"

    by_aid: dict[str, dict[str, Any]] = {}
    by_seq: dict[int, dict[str, Any]] = {}
    for row in entries:
        if not isinstance(row, dict):
            continue
        aid = str(row.get("action_id") or "").strip()
        if aid:
            by_aid[aid] = row
        if isinstance(row.get("seq"), int):
            by_seq[int(row["seq"])] = row

    if want_aid and want_seq is not None:
        row_seq = by_seq.get(want_seq)
        row_aid = by_aid.get(want_aid)
        if row_seq is None or row_aid is None or row_seq is not row_aid:
            return None, "action_identity_mismatch"
        return row_seq, None
    if want_aid:
        row = by_aid.get(want_aid)
        return (row, None) if row is not None else (None, "unverified_action")
    row = by_seq.get(want_seq) if want_seq is not None else None
    return (row, None) if row is not None else (None, "unverified_action")


def _derive_provenance_audience(
    entries: list[dict[str, Any]],
    source_event_seqs: list[int] | tuple[int, ...],
) -> tuple[str, str]:
    """Derive fail-closed `(visibility, source_room)` for a promoted habit's first-fire provenance (A4).

    Defaults to `('private', '')`. Returns `('shared', room)` ONLY if `source_event_seqs` is
    non-empty, every cited seq exists on disk with `visibility == 'shared'` and
    `trust != 'private_owner'`, AND all cited rows belong to the exact same `#room`."""
    seqs = [int(s) for s in (source_event_seqs or ()) if isinstance(s, int) and s > 0]
    if not seqs:
        return "private", ""
    by_seq = {int(r["seq"]): r for r in entries if isinstance(r, dict) and isinstance(r.get("seq"), int)}
    rooms: set[str] = set()
    for s in seqs:
        row = by_seq.get(s)
        if row is None:
            return "private", ""
        if str(row.get("visibility") or "").strip().lower() != "shared":
            return "private", ""
        if str(row.get("trust") or "").strip() == "private_owner":
            return "private", ""
        place = str(row.get("place") or "").strip()
        if not place.startswith("#") or len(place) <= 1:
            return "private", ""
        rooms.add(place[1:])
    if len(rooms) != 1:
        return "private", ""
    return "shared", next(iter(rooms))


def classify_tick_plane(item: dict[str, Any]) -> str:
    """Classify a `TickResult.taken` item into its root plane (`safety`, `dispatch`,
    `self_maintenance`, or `other`) from its active path."""
    path = item.get("path")
    if isinstance(path, (list, tuple)) and len(path) >= 2:
        plane = str(path[1] or "").strip()
        if plane in ("safety", "dispatch", "self_maintenance", "context_assembly"):
            return plane
    ans = item.get("answer") if isinstance(item.get("answer"), dict) else {}
    if "skill" in ans and str(ans["skill"]) in _MAINTENANCE_ORDER:
        return "self_maintenance"
    if "stop" in ans or ans.get("notify") in ("approval", "limit", "login"):
        return "safety"
    return "dispatch"


@dataclass
class ArbitrationDecision:
    """Deterministic L4 same-tick arbitration result (`safety > dispatch > self_maintenance`)."""
    selected: list[dict[str, Any]] = field(default_factory=list)
    preempted_maintenance: list[dict[str, Any]] = field(default_factory=list)
    safety_fired: bool = False
    safety_halted: bool = False
    dispatch_fired: bool = False
    maintenance_only: bool = False


def arbitrate_tick(taken_items: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> ArbitrationDecision:
    """Enforce L4 same-tick precedence `safety > dispatch > self_maintenance` before any side effect.

    - If any `safety` node fires `stop`, BOTH `dispatch` and `self_maintenance` are preempted.
    - If any `safety` or `dispatch` node fires, `self_maintenance` is preempted (zero maintenance
      writes, zero blocking of owner latency).
    - When only `self_maintenance` items fire, they are ordered deterministically:
      `builtin.compact_context -> builtin.curate_experience -> builtin.update_memory -> builtin.evolve_tree`.
    """
    safety_items: list[dict[str, Any]] = []
    dispatch_items: list[dict[str, Any]] = []
    maint_items: list[dict[str, Any]] = []
    for item in (taken_items or ()):
        if not isinstance(item, dict):
            continue
        plane = classify_tick_plane(item)
        if plane == "safety":
            safety_items.append(item)
        elif plane == "self_maintenance":
            maint_items.append(item)
        else:
            dispatch_items.append(item)

    maint_items.sort(
        key=lambda it: _MAINTENANCE_ORDER.get(
            str((it.get("answer") or {}).get("skill") or ""), 99
        )
    )
    safety_halted = any(
        isinstance(it.get("answer"), dict) and "stop" in it["answer"]
        for it in safety_items
    )
    if safety_halted:
        return ArbitrationDecision(
            selected=safety_items,
            preempted_maintenance=maint_items,
            safety_fired=True,
            safety_halted=True,
            dispatch_fired=bool(dispatch_items),
            maintenance_only=False,
        )
    if safety_items or dispatch_items:
        return ArbitrationDecision(
            selected=[*safety_items, *dispatch_items],
            preempted_maintenance=maint_items,
            safety_fired=bool(safety_items),
            safety_halted=False,
            dispatch_fired=bool(dispatch_items),
            maintenance_only=False,
        )
    return ArbitrationDecision(
        selected=maint_items,
        preempted_maintenance=[],
        safety_fired=False,
        safety_halted=False,
        dispatch_fired=False,
        maintenance_only=bool(maint_items),
    )


def _default_compaction_slot() -> dict[str, Any]:
    return {
        "last_attempt_at": 0.0,
        "backoff_until": 0.0,
        "consecutive_no_gain": 0,
        "consecutive_contention": 0,
        "last_discard_reason": "",
        "last_fill_ratio": 0.0,
    }


def _normalize_compaction_slot(raw: Any) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    return {
        "last_attempt_at": float(src.get("last_attempt_at") or 0.0),
        "backoff_until": float(src.get("backoff_until") or 0.0),
        "consecutive_no_gain": int(src.get("consecutive_no_gain") or 0),
        "consecutive_contention": int(src.get("consecutive_contention") or 0),
        "last_discard_reason": str(src.get("last_discard_reason") or ""),
        "last_fill_ratio": float(src.get("last_fill_ratio") or 0.0),
    }


def _compaction_slot_for(comp: dict[str, Any], chat: str | None) -> dict[str, Any]:
    """Read-only per-chat compaction backoff lookup (C6).

    Uses `comp['by_chat'][target_chat]` whenever per-chat tracking is active so one busy room's
    lock contention or no-gain backoff NEVER delays private `MAIN` (or another chat's) compaction.
    Falls back to top-level legacy fields ONLY when `by_chat` is empty."""
    target = str(chat or MAIN)
    by_chat = comp.get("by_chat")
    if isinstance(by_chat, dict) and by_chat:
        slot = by_chat.get(target)
        return _normalize_compaction_slot(slot) if isinstance(slot, dict) else _default_compaction_slot()
    return _normalize_compaction_slot(comp)


def _default_evolution_stats() -> dict[str, int]:
    return {
        "oneshot_solidified": 0,
        "counterexample_splits": 0,
        "blank_maintenance_runs": 0,
        "pruned_nodes": 0,
        "merged_groups": 0,
        "valuable_wakes": 0,
        "wasted_wakes": 0,
        "context_gap_wakes": 0,
    }


def _default_state() -> dict[str, Any]:
    return {
        "cursors": {k: 0 for k in _MAINTENANCE_CURSOR_KEYS},
        "processed_event_ids": [],
        "compaction": {
            **_default_compaction_slot(),
            "by_chat": {},
        },
        "conflicts": [],
        "shadow_candidates": [],
        "batches": [],
        "contested_leaves": {},
        "evolution_stats": _default_evolution_stats(),
        "settled_episodes": [],
        "settler": {},
        "settlement_trees": {},
        "leaf_first_seen": {},
        "next_episode_id": 1,
        "last_blank_episode_id": 0,
        "context_gap_branches": [],
        "leaf_positives": {},
    }


def _is_redline_target(key: str, *, target_file: str = "", authority: str = "") -> bool:
    """Return True if a maintenance mutation targets an L4-immune red-line asset (I2)."""
    for candidate in (key, target_file):
        clean = str(candidate or "").strip().lower().replace("\\", "/")
        base = clean.rsplit("/", 1)[-1] if clean else ""
        if clean in PROTECTED_REDLINE_TARGETS or base in PROTECTED_REDLINE_TARGETS:
            return True
    if str(authority or "").strip().lower() == "owner":
        return True
    return False


_BATCH_STATUSES: tuple[str, ...] = ("applied", "rolled_back", "partially_rolled_back")
_BATCH_PAYLOAD_KEYS: tuple[str, ...] = (
    "batch_id",
    "created_at",
    "skills",
    "epoch_before",
    "epoch_after",
    "cursors_before",
    "cursors_after",
    "tree_head_before",
    "tree_head_after",
    "source_event_seqs",
    "source_event_ids",
    "operations",
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _compute_batch_payload_sha(batch: dict[str, Any]) -> str:
    payload = {k: batch.get(k) for k in _BATCH_PAYLOAD_KEYS}
    return sha256(_canonical_json(payload))


def _compute_batch_integrity_sha(batch: dict[str, Any]) -> str:
    body = {k: v for k, v in batch.items() if k != "integrity_sha256"}
    return sha256(_canonical_json(body))


def _seal_batch(batch: dict[str, Any]) -> dict[str, Any]:
    sealed = copy.deepcopy(batch)
    bid = str(sealed.get("batch_id") or sealed.get("id") or "")
    sealed["batch_id"] = bid
    sealed["id"] = bid
    sealed.setdefault("status", "applied")
    sealed.setdefault("rolled_back_op_ids", [])
    sealed.setdefault("rollback_history", [])
    sealed.setdefault("source_event_seqs", [])
    sealed.setdefault("source_event_ids", [])
    sealed["payload_sha256"] = _compute_batch_payload_sha(sealed)
    sealed["integrity_sha256"] = _compute_batch_integrity_sha(sealed)
    return sealed


def _verify_batch_integrity(batch: Any) -> tuple[bool, str]:
    if not isinstance(batch, dict):
        return False, "invalid_batch_record"
    bid = str(batch.get("batch_id") or batch.get("id") or "").strip()
    if not bid:
        return False, "missing_batch_id"
    if not isinstance(batch.get("operations"), list):
        return False, "missing_batch_operations"
    recorded_integrity = str(batch.get("integrity_sha256") or "").strip()
    recorded_payload = str(batch.get("payload_sha256") or "").strip()
    if not recorded_integrity or not recorded_payload:
        return False, "missing_batch_integrity_hash"
    if _compute_batch_payload_sha(batch) != recorded_payload:
        return False, "batch_payload_tampered"
    if _compute_batch_integrity_sha(batch) != recorded_integrity:
        return False, "batch_integrity_mismatch"
    return True, "ok"


def _memory_snapshot_row(entry: dict[str, Any] | None, *, key: str = "") -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    out: dict[str, Any] = {
        "key": str(entry.get("key") or key),
        "text": str(entry.get("text") or ""),
        "source": str(entry.get("source") or ""),
        "scope": str(entry.get("scope") or "private"),
        "visibility": str(entry.get("visibility") or "shared"),
    }
    if entry.get("place"):
        out["place"] = str(entry["place"])
    if entry.get("chat"):
        out["chat"] = str(entry["chat"])
    if entry.get("file"):
        out["file"] = str(entry["file"])
    if entry.get("updated") is not None:
        out["updated"] = float(entry["updated"])
    return out


def _canonical_memory_fields(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    return {
        "key": str(entry.get("key") or ""),
        "text": str(entry.get("text") or ""),
        "source": str(entry.get("source") or ""),
        "scope": str(entry.get("scope") or "private"),
        "visibility": str(entry.get("visibility") or "shared"),
        "place": str(entry.get("place") or ""),
        "chat": str(entry.get("chat") or ""),
    }


def _canonical_commitment_fields(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    return {
        "id": str(row.get("id") or ""),
        "what": str(row.get("what") or ""),
        "kind": str(row.get("kind") or ""),
        "status": str(row.get("status") or ""),
        "chat": str(row.get("chat") or ""),
        "visibility": str(row.get("visibility") or "private"),
        "note": str(row.get("note") or ""),
        "breakpoint": str(row.get("breakpoint") or ""),
        "source_room": str(row.get("source_room") or ""),
        "place": str(row.get("place") or ""),
        "at": row.get("at"),
        "after_event": str(row.get("after_event") or ""),
        "others": bool(row.get("others", False)),
    }


def _canonical_curated_fields(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    return {
        "id": str(row.get("id") or ""),
        "visibility": str(row.get("visibility") or ""),
        "source_event_seqs": [int(s) for s in (row.get("source_event_seqs") or ()) if isinstance(s, int)],
        "places": sorted(str(p) for p in (row.get("places") or ()) if p),
        "text": str(row.get("text") or ""),
        "batch_id": str(row.get("batch_id") or ""),
        "epoch": int(row.get("epoch") or 0),
    }


def _canonical_shadow_fields(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    return {
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or ""),
        "op": str(row.get("op") or ""),
        "about": str(row.get("about") or ""),
        "spec": row.get("spec") if isinstance(row.get("spec"), dict) else {},
        "stage": str(row.get("stage") or row.get("status") or ""),
        "has_external_signal": bool(row.get("has_external_signal", True)),
        "promotion_threshold": int(row.get("promotion_threshold") or DEFAULT_ADOPTION_THRESHOLD),
        "proposed_action": row.get("proposed_action") if isinstance(row.get("proposed_action"), dict) else {},
        "source_event_seqs": [int(s) for s in (row.get("source_event_seqs") or ()) if isinstance(s, int)],
        "adoptions": list(row.get("adoptions") or ()),
        "adoption_event_ids": sorted(str(x) for x in (row.get("adoption_event_ids") or ())),
        "promoted_by": str(row.get("promoted_by") or ""),
    }


def _canonical_tree_node_fields(node: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(node, dict):
        return None
    return _canonical_node_payload(dict(node))


class MaintenanceEngine:
    """Host-owned orthogonal self-maintenance engine attached to a `Life` instance.

    Lock-ordering invariant (strictly acyclic):
      `MaintenanceEngine._lock` -> `file_lock(.maintenance.lock)` -> leaf store locks
      (`Identity` `.memory.lock`, `ExperienceStream` `.experience.lock`,
      `Tree` `tree_migration_lock` -> `Tree._lock`, or atomic `intentions.json` writes).
    Leaf stores, `migration`, `Life._lock`, and `Learning._lock` never acquire
    `MaintenanceEngine._lock` or `.maintenance.lock`, preventing reverse-order deadlocks.
    """

    def __init__(self, life):
        self.life = life
        self.identity = life.identity
        self.directory = Path(life.identity.directory)
        self.state_path = self.directory / "maintenance-state.json"
        self._lock_path = self.directory / ".maintenance.lock"
        self._lock = threading.RLock()
        self._compacting = False
        self._splitting_leaves: set[str] = set()
        self._last_split_attempt: dict[str, float] = {}
        self._state_cache: tuple[tuple[int, int, int] | None, dict[str, Any]] | None = None

    def _read_state_unlocked(self) -> dict[str, Any]:
        base = _default_state()
        if not self.state_path.exists():
            return base
        try:
            raw = json.loads(atomic_read_text(self.state_path))
        except (OSError, ValueError, TypeError):
            return base
        if not isinstance(raw, dict):
            return base
        cursors = {**base["cursors"], **(raw.get("cursors") if isinstance(raw.get("cursors"), dict) else {})}
        compaction = {**base["compaction"], **(raw.get("compaction") if isinstance(raw.get("compaction"), dict) else {})}
        raw_by_chat = compaction.get("by_chat") if isinstance(compaction.get("by_chat"), dict) else {}
        by_chat: dict[str, dict[str, Any]] = {}
        for cid, cslot in list(raw_by_chat.items())[-64:]:
            if isinstance(cid, str) and cid and isinstance(cslot, dict):
                by_chat[cid] = _normalize_compaction_slot(cslot)
        raw_contested = raw.get("contested_leaves") if isinstance(raw.get("contested_leaves"), dict) else {}
        contested_leaves = {
            str(k): dict(v)
            for k, v in raw_contested.items()
            if isinstance(k, str) and k and isinstance(v, dict)
        }
        raw_evo_stats = raw.get("evolution_stats") if isinstance(raw.get("evolution_stats"), dict) else {}
        evo_stats = _default_evolution_stats()
        for k in evo_stats:
            evo_stats[k] = int(raw_evo_stats.get(k) or 0)
        raw_settled = raw.get("settled_episodes") if isinstance(raw.get("settled_episodes"), list) else []
        settled_eps = [dict(ep) for ep in raw_settled if isinstance(ep, dict)]
        max_ep_id = max((int(ep.get("episode_id") or 0) for ep in settled_eps), default=0)
        next_ep_id = max(int(raw.get("next_episode_id") or 1), max_ep_id + 1)
        last_blank_id = max(0, int(raw.get("last_blank_episode_id") or 0))
        raw_ctx_gaps = raw.get("context_gap_branches") if isinstance(raw.get("context_gap_branches"), list) else []
        ctx_gaps = [str(x).strip() for x in raw_ctx_gaps[-32:] if str(x).strip()]
        raw_leaf_pos = raw.get("leaf_positives") if isinstance(raw.get("leaf_positives"), dict) else {}
        leaf_positives = {
            str(k): dict(v)
            for k, v in list(raw_leaf_pos.items())[-64:]
            if isinstance(k, str) and k and isinstance(v, dict)
        }
        raw_solved = raw.get("solved_signatures") if isinstance(raw.get("solved_signatures"), dict) else {}
        solved_signatures = {
            str(k): int(v or 0)
            for k, v in list(raw_solved.items())[-128:]
            if isinstance(k, str) and k
        }
        return {
            "cursors": {k: int(v or 0) for k, v in cursors.items()},
            "processed_event_ids": [str(x) for x in (raw.get("processed_event_ids") or ())][-400:],
            "compaction": {
                **_normalize_compaction_slot(compaction),
                "by_chat": by_chat,
            },
            "conflicts": list(raw.get("conflicts") or ())[-100:],
            "shadow_candidates": list(raw.get("shadow_candidates") or ())[-60:],
            "batches": list(raw.get("batches") or ())[-60:],
            "contested_leaves": contested_leaves,
            "evolution_stats": evo_stats,
            "settled_episodes": settled_eps,
            "settler": dict(raw.get("settler") or {}) if isinstance(raw.get("settler"), dict) else {},
            "settlement_trees": (
                dict(raw.get("settlement_trees") or {}) if isinstance(raw.get("settlement_trees"), dict) else {}
            ),
            "leaf_first_seen": {
                str(k): float(v)
                for k, v in (raw.get("leaf_first_seen") or {}).items()
                if isinstance(raw.get("leaf_first_seen"), dict) and isinstance(v, (int, float))
            },
            "next_episode_id": next_ep_id,
            "last_blank_episode_id": last_blank_id,
            "context_gap_branches": ctx_gaps,
            "leaf_positives": leaf_positives,
            "solved_signatures": solved_signatures,
        }

    def _write_state_unlocked(self, st: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        atomic_write(
            self.state_path,
            json.dumps(st, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            private=True,
        )
        self._state_cache = None

    def _tree_head_sha(self) -> str:
        try:
            tree = getattr(self.life, "tree", None)
            git_obj = getattr(tree, "git", None)
            if git_obj is not None:
                return str(git_obj.head_sha() or "")
        except Exception:
            pass
        return ""

    def _new_batch_id(self, prefix: str, salt: str) -> str:
        return f"cb-{prefix}-{sha256(f'{prefix}|{salt}|{time.time_ns()}')[:10]}"

    def _upsert_batch_and_verify_unlocked(self, st: dict[str, Any], batch: dict[str, Any]) -> dict[str, Any]:
        """Journal-level atomic persistence of a tamper-evident ConsolidationBatch with disk
        read-back verification (not cross-store 2PC; store writes occur before batch journal commit)."""
        sealed = _seal_batch(batch)
        bid = sealed["batch_id"]
        batches = list(st.get("batches") or ())
        idx = next(
            (
                i for i, b in enumerate(batches)
                if isinstance(b, dict) and str(b.get("batch_id") or b.get("id") or "") == bid
            ),
            None,
        )
        if idx is not None:
            batches[idx] = sealed
        else:
            batches.append(sealed)
        st["batches"] = batches[-60:]
        self._write_state_unlocked(st)
        # Mandatory read-back verification (I5 / I6): verify persisted batch integrity hash on disk.
        disk_st = self._read_state_unlocked()
        disk_batch = next(
            (
                b for b in (disk_st.get("batches") or ())
                if isinstance(b, dict) and str(b.get("batch_id") or b.get("id") or "") == bid
            ),
            None,
        )
        if disk_batch is None or disk_batch.get("integrity_sha256") != sealed["integrity_sha256"]:
            raise RuntimeError(f"consolidation batch read-back verification failed for {bid!r}")
        ok_int, reason = _verify_batch_integrity(disk_batch)
        if not ok_int:
            raise RuntimeError(f"consolidation batch integrity check failed ({reason}) for {bid!r}")
        return copy.deepcopy(disk_batch)

    def _commit_batch_operations_unlocked(
        self,
        st: dict[str, Any],
        *,
        batch_ctx: dict[str, Any] | None,
        skill: str,
        operations: list[dict[str, Any]],
        cursors_before: dict[str, int],
        epoch_before: int,
        tree_head_before: str,
        source_event_seqs: list[int] | None = None,
        source_event_id: str | None = None,
        fallback_prefix: str = "cons",
    ) -> dict[str, Any] | None:
        if not operations:
            return None
        now_ts = float(self.life.clock())
        epoch_after = int(self.life.experience.epoch())
        cursors_after = {k: int(v or 0) for k, v in (st.get("cursors") or {}).items()}
        tree_head_after = self._tree_head_sha()
        clean_seqs = sorted({int(s) for s in (source_event_seqs or ()) if isinstance(s, int) and s > 0})
        if batch_ctx is not None:
            batch = batch_ctx["batch"]
            if skill not in batch["skills"]:
                batch["skills"].append(skill)
            base_idx = len(batch["operations"])
            for offset, op in enumerate(operations):
                entry = copy.deepcopy(op)
                entry["op_id"] = f"op-{base_idx + offset}"
                entry.setdefault("skill", skill)
                batch["operations"].append(entry)
            batch["epoch_after"] = epoch_after
            batch["cursors_after"] = cursors_after
            batch["tree_head_after"] = tree_head_after
            batch["source_event_seqs"] = sorted(set(batch.get("source_event_seqs") or ()) | set(clean_seqs))
            if source_event_id:
                sids = list(batch.get("source_event_ids") or ())
                if str(source_event_id) not in sids:
                    sids.append(str(source_event_id))
                batch["source_event_ids"] = sids
            persisted = self._upsert_batch_and_verify_unlocked(st, batch)
            batch_ctx["batch"] = persisted
            return persisted

        bid = self._new_batch_id(fallback_prefix, f"{skill}|{epoch_before}|{clean_seqs}|{len(operations)}")
        numbered_ops: list[dict[str, Any]] = []
        for idx, op in enumerate(operations):
            entry = copy.deepcopy(op)
            entry["op_id"] = f"op-{idx}"
            entry.setdefault("skill", skill)
            numbered_ops.append(entry)
        batch = {
            "batch_id": bid,
            "id": bid,
            "created_at": now_ts,
            "skills": [skill],
            "epoch_before": int(epoch_before),
            "epoch_after": epoch_after,
            "cursors_before": {k: int(v or 0) for k, v in cursors_before.items()},
            "cursors_after": cursors_after,
            "tree_head_before": str(tree_head_before or ""),
            "tree_head_after": tree_head_after,
            "status": "applied",
            "source_event_seqs": clean_seqs,
            "source_event_ids": [str(source_event_id)] if source_event_id else [],
            "operations": numbered_ops,
            "rolled_back_op_ids": [],
            "rollback_history": [],
        }
        return self._upsert_batch_and_verify_unlocked(st, batch)

    def _state_readonly(self) -> dict[str, Any]:
        """Stat-cached read-only view of persisted maintenance state (do not mutate returned dict)."""
        with self._lock:
            try:
                st = self.state_path.stat()
                sig: tuple[int, int, int] | None = (st.st_size, st.st_mtime_ns, st.st_ino)
            except OSError:
                sig = None
            cached = self._state_cache
            if cached is not None and cached[0] == sig:
                return cached[1]
            if sig is None:
                data = _default_state()
                self._state_cache = (None, data)
                return data
            with file_lock(self._lock_path):
                data = self._read_state_unlocked()
            try:
                st2 = self.state_path.stat()
                sig2: tuple[int, int, int] | None = (st2.st_size, st2.st_mtime_ns, st2.st_ino)
            except OSError:
                sig2 = None
            self._state_cache = (sig2, data)
            return data

    def state_snapshot(self) -> dict[str, Any]:
        """Read-only copy of persisted maintenance state."""
        return copy.deepcopy(self._state_readonly())

    def list_consolidation_batches(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Read-only list of persisted ConsolidationBatch records (newest first)."""
        cap = max(1, min(60, int(limit or 20)))
        st = self.state_snapshot()
        batches = [copy.deepcopy(b) for b in (st.get("batches") or ()) if isinstance(b, dict)]
        batches.reverse()
        return batches[:cap]

    def get_consolidation_batch(self, batch_id: str) -> dict[str, Any] | None:
        """Read-only lookup of a single ConsolidationBatch by `batch_id` (with integrity check)."""
        target = str(batch_id or "").strip()
        if not target:
            return None
        st = self.state_snapshot()
        for b in st.get("batches") or ():
            if isinstance(b, dict) and str(b.get("batch_id") or b.get("id") or "") == target:
                out = copy.deepcopy(b)
                ok_int, reason = _verify_batch_integrity(out)
                out["integrity_ok"] = ok_int
                if not ok_int:
                    out["integrity_error"] = reason
                return out
        return None

    def snapshot(self) -> dict[str, Any]:
        """Concise read-only maintenance & ConsolidationBatch summary for `life__state`."""
        st = self.state_snapshot()
        batches = [b for b in (st.get("batches") or ()) if isinstance(b, dict)]
        recent = []
        for b in reversed(batches[-8:]):
            bid = str(b.get("batch_id") or b.get("id") or "")
            ops = b.get("operations") if isinstance(b.get("operations"), list) else []
            recent.append({
                "batch_id": bid,
                "status": str(b.get("status") or "applied"),
                "skills": list(b.get("skills") or ([b["skill"]] if b.get("skill") else [])),
                "op_count": len(ops),
                "created_at": b.get("created_at") or b.get("time"),
            })
        contested = st.get("contested_leaves") if isinstance(st.get("contested_leaves"), dict) else {}
        evo_stats = st.get("evolution_stats") if isinstance(st.get("evolution_stats"), dict) else {}
        valuable_wakes = int(evo_stats.get("valuable_wakes") or 0)
        wasted_wakes = int(evo_stats.get("wasted_wakes") or 0)
        context_gap_wakes = int(evo_stats.get("context_gap_wakes") or 0)
        judged_wakes = valuable_wakes + wasted_wakes + context_gap_wakes
        wake_value_ratio = round(float(valuable_wakes) / float(judged_wakes), 4) if judged_wakes > 0 else 1.0
        last_blank_id = int(st.get("last_blank_episode_id") or 0)
        unmaintained_eps = self._maintenance_ready_count(st, self.life.clock())
        return {
            "cursors": dict(st.get("cursors") or {}),
            "shadow_candidates": len(st.get("shadow_candidates") or ()),
            "conflicts": len(st.get("conflicts") or ()),
            "batches_total": len(batches),
            "recent_batches": recent,
            "contested_leaves": {
                str(k): {
                    "status": str(v.get("status") or "contested"),
                    "samples": len(v.get("resolutions") or ()),
                }
                for k, v in contested.items()
                if isinstance(v, dict)
            },
            "contested_leaves_count": len(contested),
            "oneshot_solidified": int(evo_stats.get("oneshot_solidified") or 0),
            "counterexample_splits": int(evo_stats.get("counterexample_splits") or 0),
            "blank_maintenance_runs": int(evo_stats.get("blank_maintenance_runs") or 0),
            "pruned_nodes": int(evo_stats.get("pruned_nodes") or 0),
            "merged_groups": int(evo_stats.get("merged_groups") or 0),
            "valuable_wakes": valuable_wakes,
            "wasted_wakes": wasted_wakes,
            "context_gap_wakes": context_gap_wakes,
            "wake_value_ratio": wake_value_ratio,
            "last_blank_episode_id": last_blank_id,
            "settled_unmaintained_episodes": int(unmaintained_eps),
            "context_gap_branches": list(st.get("context_gap_branches") or ()),
        }

    def _context_fill_measurement(self, chat: str | None) -> tuple[float, str]:
        """Measure active conversation context fill ratio [0.0, 1.0+] and its provenance
        (`reported` from live model/ACP occupancy telemetry, or `estimated` from message chars)."""
        target = chat or MAIN
        ctx: dict[str, Any] = {}
        try:
            _, ctx, _ = self.life._context_state(target)
        except Exception:
            ctx = {}
        raw_window = ctx.get("window") if isinstance(ctx, dict) else None
        ctx_window = (
            int(raw_window)
            if isinstance(raw_window, (int, float)) and not isinstance(raw_window, bool) and raw_window > 0
            else None
        )
        if (
            isinstance(ctx, dict)
            and ctx.get("source") == "reported"
            and ctx.get("context_tokens") is not None
            and not isinstance(ctx.get("context_tokens"), bool)
            and ctx_window is not None
        ):
            try:
                ratio = float(ctx["context_tokens"]) / float(ctx_window)
                return round(max(0.0, ratio), 4), "reported"
            except (TypeError, ValueError, ZeroDivisionError):
                pass
        sess = self.life.sessions.get(target)
        if sess is None:
            return 0.0, "estimated"
        try:
            messages = list(
                (sess._task_run.messages if getattr(sess, "_task_run", None) is not None else None)
                or (sess.state.get("messages") if isinstance(getattr(sess, "state", None), dict) else None)
                or ()
            )
            if not messages:
                return 0.0, "estimated"
            window = ctx_window or int(getattr(sess.chat, "context_window", None) or 0)
            if window <= 0:
                window = 128_000
            total_chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)
            est_tokens = total_chars / 4.0
            return round(max(0.0, est_tokens / float(window)), 4), "estimated"
        except Exception:
            return 0.0, "estimated"

    def _estimate_context_fill_ratio(self, chat: str | None) -> float:
        """Return active conversation context fill ratio [0.0, 1.0+] (reported if available, else estimated)."""
        return self._context_fill_measurement(chat)[0]

    def _has_habit_evidence(self, after_seq: int) -> bool:
        """Objective check: whether at least 2 anchored non-maintenance business entries exist
        since the last `evolve_tree` cursor, excluding `transport_receipt`-only deliveries (I3/G3)."""
        try:
            entries = self.life.experience.uncurated_business_entries(after_seq=after_seq)
        except Exception:
            return False
        eligible = [
            e for e in entries
            if str(e.get("signal_kind") or "").strip().lower() != "transport_receipt"
        ]
        return len(eligible) >= 2

    def blackboard_facts(self, now: float, *, chat: str | None = None) -> dict[str, Any]:
        """Objective Blackboard measurements for Plane 4 (`self_maintenance`)."""
        st = self._state_readonly()
        cursors = st["cursors"]
        comp = st["compaction"]
        try:
            uncurated = self.life.experience.count_uncurated_business(after_seq=int(cursors.get("curate_experience") or 0))
        except Exception:
            uncurated = 0
        fill_ratio, fill_source = self._context_fill_measurement(chat)
        slot = _compaction_slot_for(comp, chat)
        backoff_until = float(slot.get("backoff_until") or 0.0)
        unmaintained_eps = self._maintenance_ready_count(st, now)
        out = {
            "context_fill_ratio": fill_ratio,
            "context_fill_source": fill_source,
            "compacting": bool(self._compacting),
            "compact_backoff_ok": bool(float(now) >= backoff_until),
            "uncurated_experience": int(uncurated),
            "habit_evidence_ready": bool(self._has_habit_evidence(int(cursors.get("evolve_tree") or 0))),
            "settled_unmaintained_episodes": int(unmaintained_eps),
        }
        # Memory consolidation still needs elapsed quiet time after immediate
        # evolution consumes a batch. A pending learning review owns its own clock.
        learning_obj = getattr(self.life, "learning", None)
        has_reviews = bool(getattr(learning_obj, "reviews", None)) if learning_obj is not None else False
        episodes = st.get("settled_episodes") or ()
        if episodes and not has_reviews and not getattr(self.life, "busy", None):
            latest_ep_ts = max(float(ep.get("ts") or 0.0) for ep in episodes)
            out["chat_quiet_seconds"] = round(max(0.0, float(now) - latest_ep_ts), 2)
        return out

    def shadow_habits_context(self) -> str:
        """Render active `proposed`/`shadow` habit candidates for Plane 2 (`shadow_habits` provider,
        `chat_others == False` only; zero noise in shared rooms)."""
        st = self.state_snapshot()
        active = [
            c for c in st.get("shadow_candidates") or ()
            if isinstance(c, dict)
            and str(c.get("stage") or c.get("status") or "").strip().lower() in ("proposed", "shadow")
        ]
        if not active:
            return ""
        lines = ["Shadow habit candidates (proposed/shadow; host-verified adoption or owner confirmation required before active promotion):"]
        for c in active[-8:]:
            cid = str(c.get("id") or "")
            name = str(c.get("name") or "candidate")
            about = str(c.get("about") or "").strip()
            stage = str(c.get("stage") or c.get("status") or "shadow")
            seqs = c.get("source_event_seqs") or []
            adoptions = len(c.get("adoptions") or ())
            threshold = max(1, int(c.get("promotion_threshold") or DEFAULT_ADOPTION_THRESHOLD))
            has_ext = bool(c.get("has_external_signal", True))
            gate_note = (
                f"adoptions={adoptions}/{threshold}"
                if has_ext
                else "awaiting_owner_confirmation (no external goal signal)"
            )
            lines.append(f"- [{cid} | {stage} | {gate_note} | seqs={seqs}] {name}: {about}")
        return "\n".join(lines)

    def _record_maintenance_ledger(
        self,
        *,
        chat: str,
        skill: str,
        status: str,
        outcome: str,
        source_event_seqs: list[int] | None = None,
        branch: str | None = None,
        source_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Record an isomorphic maintenance action into the canonical personal action ledger.
        Uses identical provenance/initiator/channel_trust shape as waking actions, tagged
        `kind="maintenance"` so business counters exclude it (G9/G12)."""
        exp_place, _ = self.life._experience_place_and_trust(chat)
        return self.life.experience.record_self_action(
            chat=chat,
            place=exp_place,
            trust="private_owner",
            kind="maintenance",
            origin="habit",
            trigger=f"skill({skill})",
            trigger_event={
                "kind": "maintenance",
                "skill": skill,
                "initiator": "own",
                "channel_trust": "private_owner",
                "provenance": "own",
            },
            trigger_initiator="own",
            trigger_channel_trust="private_owner",
            branch=branch or skill,
            skill=skill,
            status=status,
            outcome=outcome,
            visibility="private",
            source_event_seqs=source_event_seqs,
            source_id=source_id,
        )

    def run_same_tick_maintenance(
        self,
        chat: str,
        items: list[dict[str, Any]],
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Execute same-tick `self_maintenance` skills against ONE shared read-only on-disk
        `(epoch_read, max_seq, rows)` snapshot in deterministic fixed commit order (G8),
        recording all consolidation writes into ONE unified tamper-evident `ConsolidationBatch`."""
        ordered = sorted(
            items,
            key=lambda it: _MAINTENANCE_ORDER.get(
                str((it.get("answer") or {}).get("skill") or ""), 99
            ),
        )
        shared_snapshot = self.life.experience.read_snapshot()
        st0 = self.state_snapshot()
        tick_batch_id = self._new_batch_id(
            "tick",
            f"{shared_snapshot[0]}|{shared_snapshot[1]}|{len(ordered)}",
        )
        batch_ctx: dict[str, Any] = {
            "batch": {
                "batch_id": tick_batch_id,
                "id": tick_batch_id,
                "created_at": float(self.life.clock() if now is None else now),
                "skills": [],
                "epoch_before": int(shared_snapshot[0]),
                "epoch_after": int(shared_snapshot[0]),
                "cursors_before": {k: int(v or 0) for k, v in (st0.get("cursors") or {}).items()},
                "cursors_after": {k: int(v or 0) for k, v in (st0.get("cursors") or {}).items()},
                "tree_head_before": self._tree_head_sha(),
                "tree_head_after": self._tree_head_sha(),
                "status": "applied",
                "source_event_seqs": [],
                "source_event_ids": [],
                "operations": [],
                "rolled_back_op_ids": [],
                "rollback_history": [],
            },
        }
        results: list[dict[str, Any]] = []
        for item in ordered:
            ans = item.get("answer") if isinstance(item.get("answer"), dict) else {}
            skill = str(ans.get("skill") or "").strip()
            branch = str(item.get("node") or skill)
            item_args = ans.get("args") if isinstance(ans.get("args"), dict) else (
                item.get("args") if isinstance(item.get("args"), dict) else None
            )
            res = self.run_skill(
                chat,
                skill,
                args=item_args,
                snapshot=shared_snapshot,
                branch=branch,
                now=now,
                _batch_ctx=batch_ctx,
            )
            results.append({"skill": skill, "node": branch, **res})
        return results

    def run_skill(
        self,
        chat: str,
        skill: str,
        *,
        args: dict[str, Any] | None = None,
        snapshot: tuple[int, int, list[dict[str, Any]]] | None = None,
        branch: str | None = None,
        now: float | None = None,
        _batch_ctx: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        kw = dict(args or {})
        if skill == "builtin.compact_context":
            return self.run_compact_context(
                chat,
                emergency=bool(kw.get("emergency")),
                instructions=str(kw.get("instructions") or ""),
                fill_ratio=kw.get("fill_ratio"),
                post_fill_ratio=kw.get("post_fill_ratio"),
                branch=branch,
                now=now,
            )
        if skill == "builtin.curate_experience":
            return self.run_curate_experience(
                chat,
                snapshot=snapshot,
                source_event_id=kw.get("source_event_id"),
                summary_private=kw.get("summary_private"),
                summary_shared=kw.get("summary_shared"),
                branch=branch,
                _batch_ctx=_batch_ctx,
            )
        if skill == "builtin.update_memory":
            return self.run_update_memory(
                chat,
                snapshot=snapshot,
                proposals=kw.get("proposals"),
                commitment_proposals=kw.get("commitment_proposals"),
                capacity_policy=str(kw.get("capacity_policy") or "refuse"),
                source_event_id=kw.get("source_event_id"),
                branch=branch,
                _batch_ctx=_batch_ctx,
            )
        if skill == "builtin.evolve_tree":
            return self.run_evolve_tree(
                chat,
                snapshot=snapshot,
                candidates=kw.get("candidates"),
                stage_in_tree=bool(kw.get("stage_in_tree")),
                source_event_id=kw.get("source_event_id"),
                branch=branch,
                _batch_ctx=_batch_ctx,
            )
        if skill == "builtin.evolve_blank":
            return self.run_evolve_blank(
                chat,
                args=kw,
                branch=branch,
                now=now,
            )
        raise ValueError(f"unknown builtin maintenance skill: {skill!r}")

    def emergency_compact_context(
        self,
        chat: str,
        *,
        instructions: str = "",
        reason: str = "l4_context_overflow",
        now: float | None = None,
    ) -> dict[str, Any]:
        """L4 physical overflow preemption: immediately preempts backoff, bumps stream epoch
        to invalidate stale in-flight maintenance snapshots (G5), and runs compaction."""
        return self.run_compact_context(
            chat,
            emergency=True,
            instructions=instructions or f"L4 overflow recovery ({reason})",
            branch="l4_emergency_compaction",
            now=now,
        )

    def run_compact_context(
        self,
        chat: str,
        *,
        emergency: bool = False,
        instructions: str = "",
        fill_ratio: float | None = None,
        post_fill_ratio: float | None = None,
        branch: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """`builtin.compact_context` (I1 explicit exception + G5 epoch CAS + G12 debounce backoff)."""
        ts = float(self.life.clock() if now is None else now)
        chat_key = str(chat or MAIN)
        with self._lock:
            if self._compacting and not emergency:
                return {"ok": False, "end": "refused", "status": "already_compacting"}
            if not emergency and chat in getattr(self.life, "busy", ()):
                return {"ok": False, "end": "refused", "status": "chat_busy"}
            with file_lock(self._lock_path):
                st = self._read_state_unlocked()
                slot = _compaction_slot_for(st["compaction"], chat_key)
                backoff_until = float(slot.get("backoff_until") or 0.0)
                if not emergency and ts < backoff_until:
                    return {
                        "ok": False,
                        "end": "refused",
                        "status": "backoff_active",
                        "backoff_until": backoff_until,
                    }
            self._compacting = True
        try:
            pre_fill = float(fill_ratio) if fill_ratio is not None else self._estimate_context_fill_ratio(chat)
            # Emergency L4 preemption bumps epoch immediately so any concurrent maintenance
            # snapshot taken prior to overflow recovery is rejected via CAS (`discarded_stale_epoch`).
            new_epoch = self.life.experience.bump_epoch(
                "emergency_compact_context" if emergency else "compact_context"
            )
            sess = self.life._session(chat)
            compact_fn = sess.compact
            sig_target = getattr(compact_fn, "side_effect", None)
            sig_target = sig_target if callable(sig_target) else compact_fn
            compact_kw: dict[str, Any] = {}
            try:
                params = inspect.signature(sig_target).parameters
                if "how" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    compact_kw["how"] = "emergency_maintenance" if emergency else "maintenance"
            except (TypeError, ValueError):
                pass
            result = compact_fn(instructions, **compact_kw)
            if result.get("discarded_concurrent_turn"):
                discard_reason = str(result.get("discard_reason") or "concurrent_turn")
                lock_wait_s = float(result.get("lock_wait_seconds") or 0.0)
                lock_attempts = int(result.get("lock_attempts") or 1)
                with self._lock, file_lock(self._lock_path):
                    st = self._read_state_unlocked()
                    comp = st["compaction"]
                    by_chat = comp.setdefault("by_chat", {})
                    slot = _compaction_slot_for(comp, chat_key)
                    slot["last_attempt_at"] = ts
                    slot["last_discard_reason"] = discard_reason
                    streak = int(slot.get("consecutive_contention") or 0) + 1
                    slot["consecutive_contention"] = streak
                    if not emergency:
                        delay = min(
                            _COMPACT_CONTENTION_MAX_BACKOFF,
                            _COMPACT_CONTENTION_BASE_BACKOFF * (2 ** min(streak - 1, 4)),
                        )
                        slot["backoff_until"] = max(float(slot.get("backoff_until") or 0.0), ts + delay)
                    by_chat[chat_key] = slot
                    # Mirror latest slot onto top-level compaction fields for backward-compat observability.
                    for k in ("last_attempt_at", "backoff_until", "consecutive_no_gain", "consecutive_contention", "last_discard_reason", "last_fill_ratio"):
                        comp[k] = slot[k]
                    self._write_state_unlocked(st)
                    backoff_out = float(slot["backoff_until"])
                _LOG.info(
                    "compact_context discarded (%s) chat=%s epoch=%s wait=%.4fs attempts=%d streak=%d backoff_until=%.1f",
                    discard_reason,
                    chat,
                    new_epoch,
                    lock_wait_s,
                    lock_attempts,
                    streak,
                    backoff_out,
                )
                self._record_maintenance_ledger(
                    chat=chat,
                    skill="builtin.compact_context",
                    status="handled",
                    outcome=(
                        f"compact_context skipped ({discard_reason}; wait={lock_wait_s:.3f}s, "
                        f"attempts={lock_attempts}, streak={streak}"
                        + (f", backoff={max(0.0, backoff_out - ts):.1f}s" if backoff_out > ts else "")
                        + ")"
                    ),
                    branch=branch or "context_compaction",
                )
                return {
                    "ok": False,
                    "end": "done",
                    "status": "discarded_concurrent_turn",
                    "discard_reason": discard_reason,
                    "lock_wait_seconds": lock_wait_s,
                    "lock_attempts": lock_attempts,
                    "consecutive_contention": streak,
                    "backoff_until": backoff_out,
                    "compacted": False,
                    "epoch": new_epoch,
                    "emergency": emergency,
                }
            compacted = bool(result.get("compacted"))
            after_fill = (
                float(post_fill_ratio)
                if post_fill_ratio is not None
                else self._estimate_context_fill_ratio(chat)
            )
            gain = pre_fill - after_fill
            # G12 debounce circuit-breaker: if compaction failed to reduce below threshold OR
            # reduction was below minimum margin, enter exponential backoff to prevent tight loops.
            needs_backoff = bool(
                (not compacted)
                or (pre_fill >= _COMPACT_THRESHOLD and (after_fill >= _COMPACT_THRESHOLD or gain < _COMPACT_MIN_GAIN))
            )
            real_reduction = bool(compacted and gain >= _COMPACT_MIN_GAIN and after_fill < _COMPACT_THRESHOLD)
            with self._lock, file_lock(self._lock_path):
                st = self._read_state_unlocked()
                comp = st["compaction"]
                by_chat = comp.setdefault("by_chat", {})
                slot = _compaction_slot_for(comp, chat_key)
                slot["last_attempt_at"] = ts
                slot["last_fill_ratio"] = after_fill
                if needs_backoff and not emergency:
                    n = int(slot.get("consecutive_no_gain") or 0) + 1
                    delay = min(_COMPACT_MAX_BACKOFF_SECONDS, _COMPACT_BASE_BACKOFF_SECONDS * (2 ** (n - 1)))
                    slot["consecutive_no_gain"] = n
                    slot["backoff_until"] = max(float(slot.get("backoff_until") or 0.0), ts + delay)
                elif emergency and not real_reduction:
                    # C3: An emergency compaction that gained nothing MUST keep any armed backoff intact.
                    pass
                else:
                    slot["consecutive_no_gain"] = 0
                    slot["consecutive_contention"] = 0
                    slot["last_discard_reason"] = ""
                    slot["backoff_until"] = 0.0
                by_chat[chat_key] = slot
                for k in ("last_attempt_at", "backoff_until", "consecutive_no_gain", "consecutive_contention", "last_discard_reason", "last_fill_ratio"):
                    comp[k] = slot[k]
                self._write_state_unlocked(st)
                backoff_out = float(slot["backoff_until"])
            ledger_status = "completed" if compacted else "handled"
            outcome = (
                f"compacted {int(result.get('messages') or 0)} messages (epoch={new_epoch}, "
                f"fill {pre_fill:.2f}->{after_fill:.2f}"
                + (", backoff armed" if backoff_out > ts else "")
                + ")"
            )
            self._record_maintenance_ledger(
                chat=chat,
                skill="builtin.compact_context",
                status=ledger_status,
                outcome=outcome,
                branch=branch or "context_compaction",
            )
            return {
                "ok": True,
                "end": "done",
                "status": "compacted" if compacted else "no_op",
                "compacted": compacted,
                "messages": int(result.get("messages") or 0),
                "epoch": new_epoch,
                "pre_fill_ratio": pre_fill,
                "post_fill_ratio": after_fill,
                "backoff_until": backoff_out,
                "emergency": emergency,
            }
        except Exception as err:
            self._record_maintenance_ledger(
                chat=chat,
                skill="builtin.compact_context",
                status="failed",
                outcome=f"compact_context failed: {type(err).__name__}: {err}",
                branch=branch or "context_compaction",
            )
            return {"ok": False, "end": "failed", "status": "failed", "error": str(err)}
        finally:
            with self._lock:
                self._compacting = False

    def run_curate_experience(
        self,
        chat: str,
        *,
        snapshot: tuple[int, int, list[dict[str, Any]]] | None = None,
        source_event_id: str | None = None,
        summary_private: str | None = None,
        summary_shared: str | None = None,
        branch: str | None = None,
        _batch_ctx: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """`builtin.curate_experience` (I1 on-disk only + I7 epoch CAS + I8 visibility split + G9 atomic cursor)."""
        epoch_read, _max_seq, rows = snapshot if snapshot is not None else self.life.experience.read_snapshot()
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            if source_event_id and str(source_event_id) in st["processed_event_ids"]:
                return {"ok": True, "end": "done", "status": "already_processed", "written": []}
            cursor = int(st["cursors"].get("curate_experience") or 0)
            cursors_before = dict(st["cursors"])
        tree_head_before = self._tree_head_sha()
        business = [
            r for r in rows
            if int(r.get("seq") or 0) > cursor and r.get("kind") != "maintenance"
        ]
        if not business:
            return {"ok": True, "end": "done", "status": "idle", "written": [], "cursor": cursor}
        source_seqs = [int(r["seq"]) for r in business]
        new_cursor = max(source_seqs)
        cur_batch_id = (
            str(_batch_ctx["batch"]["batch_id"])
            if _batch_ctx is not None
            else self._new_batch_id("cur", f"{epoch_read}|{source_seqs}")
        )
        write_res = self.life.experience.write_curated_summary(
            source_seqs,
            summary_private=summary_private,
            summary_shared=summary_shared,
            expected_epoch=epoch_read,
            batch_id=cur_batch_id,
        )
        if not write_res.get("ok"):
            return {
                "ok": False,
                "end": "done",
                "status": str(write_res.get("status") or "discarded_stale_epoch"),
                "expected_epoch": epoch_read,
                "current_epoch": write_res.get("current_epoch"),
                "written": [],
            }
        written = write_res.get("written") or []
        ops: list[dict[str, Any]] = [
            {
                "target_kind": "curated_experience",
                "target_id": str(rec["id"]),
                "action": "create",
                "meta": {"visibility": rec.get("visibility"), "source_event_seqs": list(rec.get("source_event_seqs") or ())},
                "before": None,
                "after": copy.deepcopy(rec),
            }
            for rec in written
            if isinstance(rec, dict) and rec.get("id")
        ]
        persisted_batch: dict[str, Any] | None = None
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            st["cursors"]["curate_experience"] = max(int(st["cursors"].get("curate_experience") or 0), new_cursor)
            if source_event_id:
                st["processed_event_ids"].append(str(source_event_id))
                st["processed_event_ids"] = st["processed_event_ids"][-400:]
            if ops:
                if _batch_ctx is not None:
                    persisted_batch = self._commit_batch_operations_unlocked(
                        st,
                        batch_ctx=_batch_ctx,
                        skill="builtin.curate_experience",
                        operations=ops,
                        cursors_before=cursors_before,
                        epoch_before=epoch_read,
                        tree_head_before=tree_head_before,
                        source_event_seqs=source_seqs,
                        source_event_id=source_event_id,
                        fallback_prefix="cur",
                    )
                else:
                    numbered_ops = [{**copy.deepcopy(o), "op_id": f"op-{i}", "skill": "builtin.curate_experience"} for i, o in enumerate(ops)]
                    persisted_batch = self._upsert_batch_and_verify_unlocked(
                        st,
                        {
                            "batch_id": cur_batch_id,
                            "id": cur_batch_id,
                            "created_at": float(self.life.clock()),
                            "skills": ["builtin.curate_experience"],
                            "epoch_before": int(epoch_read),
                            "epoch_after": int(self.life.experience.epoch()),
                            "cursors_before": {k: int(v or 0) for k, v in cursors_before.items()},
                            "cursors_after": {k: int(v or 0) for k, v in st["cursors"].items()},
                            "tree_head_before": tree_head_before,
                            "tree_head_after": self._tree_head_sha(),
                            "status": "applied",
                            "source_event_seqs": sorted(set(source_seqs)),
                            "source_event_ids": [str(source_event_id)] if source_event_id else [],
                            "operations": numbered_ops,
                            "rolled_back_op_ids": [],
                            "rollback_history": [],
                        },
                    )
            else:
                self._write_state_unlocked(st)
        final_batch_id = str(persisted_batch["batch_id"]) if persisted_batch is not None else cur_batch_id
        self._record_maintenance_ledger(
            chat=chat,
            skill="builtin.curate_experience",
            status="completed",
            outcome=f"curated {len(source_seqs)} experience entries into {len(written)} summary record(s) (split={bool(write_res.get('split'))})",
            source_event_seqs=source_seqs,
            branch=branch or "experience_curation",
            source_id=f"maint-curate-{final_batch_id}",
        )
        return {
            "ok": True,
            "end": "done",
            "status": "committed",
            "batch_id": final_batch_id,
            "epoch": epoch_read,
            "cursor": new_cursor,
            "split": bool(write_res.get("split")),
            "source_event_seqs": source_seqs,
            "written": written,
        }

    def _evict_oldest_maintenance_entry(
        self,
        *,
        exclude_key: str,
        scope: str,
        place: str | None,
        target_chat: str | None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Evict the oldest `builtin.update_memory`-authored entry in `scope` (excluding `exclude_key`).

        Returns `(evicted_ok, delete_op_or_none)` preserving exact inverse-patch recording.
        """
        raw_reader = getattr(self.identity, "_all_entries", None)
        if callable(raw_reader):
            candidates_iter = [
                (str(v.get("key") or ""), v)
                for v in (raw_reader(archived=False) or ())
                if isinstance(v, dict)
            ]
        else:
            all_entries = self.identity.memory(chat=target_chat, place=place, private=True).get("entries") or {}
            candidates_iter = list(all_entries.items())
        maint_keys = sorted(
            (
                (float(v.get("updated") or v.get("created") or 0.0), k)
                for k, v in candidates_iter
                if isinstance(v, dict)
                and str(v.get("source") or "") == "builtin.update_memory"
                and str(v.get("scope") or "private") == scope
                and (scope != "project" or v.get("place") == place)
                and (scope != "chat" or v.get("chat") == target_chat)
                and k
                and k != exclude_key
            ),
            key=lambda pair: pair[0],
        )
        if not maint_keys:
            return False, None
        evict_key = maint_keys[0][1]
        evict_before = _memory_snapshot_row(
            self.identity.memory_entry(evict_key, scope=scope, place=place, chat=target_chat),
            key=evict_key,
        )
        try:
            self.identity.remember(
                evict_key,
                None,
                source="builtin.update_memory",
                scope=scope,
                place=place,
                chat=target_chat,
            )
        except Exception:
            return False, None
        delete_op: dict[str, Any] | None = None
        if evict_before is not None and self.identity.memory_entry(
            evict_key, scope=scope, place=place, chat=target_chat
        ) is None:
            delete_op = {
                "target_kind": "memory",
                "target_id": f"{scope}:{evict_key}",
                "action": "delete",
                "meta": {
                    "key": evict_key,
                    "scope": scope,
                    "place": place,
                    "chat": target_chat,
                    "file": evict_before.get("file", ""),
                    "reason": "evict_oldest_maintenance",
                },
                "before": evict_before,
                "after": None,
            }
        return delete_op is not None, delete_op

    def _mark_turns_consolidated(self) -> None:
        learning = getattr(self.life, "learning", None)
        if learning is not None and callable(getattr(learning, "mark_turns_consolidated", None)):
            learning.mark_turns_consolidated()

    def run_update_memory(
        self,
        chat: str,
        *,
        snapshot: tuple[int, int, list[dict[str, Any]]] | None = None,
        proposals: list[dict[str, Any]] | None = None,
        commitment_proposals: list[dict[str, Any]] | None = None,
        capacity_policy: str = "refuse",
        source_event_id: str | None = None,
        branch: str | None = None,
        _batch_ctx: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """`builtin.update_memory` (I1 on-disk anchor & conflict mark-never-overwrite + I2 red-line
        immunity + I5/G10 explicit capacity policy & write read-back verification + I7 epoch CAS
        + I6 ConsolidationBatch recording for memory & open commitments)."""
        epoch_read, _max_seq, rows = snapshot if snapshot is not None else self.life.experience.read_snapshot()
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            if source_event_id and str(source_event_id) in st["processed_event_ids"]:
                return {"ok": True, "end": "done", "status": "already_processed", "written": []}
            cursor = int(st["cursors"].get("update_memory") or 0)
            cursors_before = dict(st["cursors"])
        tree_head_before = self._tree_head_sha()
        on_disk_by_seq = {int(r["seq"]): r for r in rows if r.get("kind") != "maintenance"}
        business = [r for r in rows if int(r.get("seq") or 0) > cursor and r.get("kind") != "maintenance"]
        if proposals is None and commitment_proposals is None:
            if not business:
                self._mark_turns_consolidated()
                return {"ok": True, "end": "done", "status": "idle", "written": [], "cursor": cursor}
            # No explicit structured memory proposals supplied -> advance cursor cleanly without inventing facts.
            new_cursor = max(int(r["seq"]) for r in business)
            if not self.life.experience.verify_epoch(epoch_read):
                return {"ok": False, "end": "done", "status": "discarded_stale_epoch", "written": []}
            with self._lock, file_lock(self._lock_path):
                st = self._read_state_unlocked()
                st["cursors"]["update_memory"] = max(int(st["cursors"].get("update_memory") or 0), new_cursor)
                if source_event_id:
                    st["processed_event_ids"].append(str(source_event_id))
                    st["processed_event_ids"] = st["processed_event_ids"][-400:]
                self._write_state_unlocked(st)
            self._record_maintenance_ledger(
                chat=chat,
                skill="builtin.update_memory",
                status="handled",
                outcome=f"scanned {len(business)} on-disk events (no new declarative facts to write)",
                source_event_seqs=[int(r["seq"]) for r in business],
                branch=branch or "memory_consolidation",
            )
            self._mark_turns_consolidated()
            return {"ok": True, "end": "done", "status": "scanned_no_writes", "written": [], "cursor": new_cursor}

        if not self.life.experience.verify_epoch(epoch_read):
            return {"ok": False, "end": "done", "status": "discarded_stale_epoch", "written": []}

        mem_proposals: list[dict[str, Any]] = []
        comm_proposals: list[dict[str, Any]] = list(commitment_proposals or ())
        for raw_prop in (proposals or ()):
            if isinstance(raw_prop, dict) and (
                str(raw_prop.get("target") or "").strip().lower() == "commitment"
                or str(raw_prop.get("type") or "").strip().lower() == "commitment"
            ):
                comm_proposals.append(raw_prop)
            else:
                mem_proposals.append(raw_prop)

        written: list[dict[str, Any]] = []
        written_commitments: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        touched_seqs: list[int] = []
        batch_ops: list[dict[str, Any]] = []

        for prop in mem_proposals:
            if not isinstance(prop, dict):
                rejected.append({"reason": "invalid_proposal"})
                continue
            key = str(prop.get("key") or "").strip()
            text = str(prop.get("text") or "").strip()
            scope = str(prop.get("scope") or "private").strip().lower()
            if scope == "global":
                scope = "private"
            target_file = str(prop.get("file") or prop.get("target") or "").strip()
            authority = str(prop.get("authority") or "").strip()
            seqs = [int(s) for s in (prop.get("source_event_seqs") or ()) if isinstance(s, int) and s > 0]

            # I2: Red-line immunity (SOUL.md, USER.md, owner norms).
            if _is_redline_target(key, target_file=target_file, authority=authority):
                rejected.append({"key": key or target_file, "reason": "blocked_redline"})
                continue
            if not key or not text:
                rejected.append({"key": key, "reason": "empty_key_or_text"})
                continue
            # I1 / G1: Strict on-disk source_event_seqs anchoring (forbid unanchored/memory-only synthesis).
            if not seqs or any(s not in on_disk_by_seq for s in seqs):
                rejected.append({"key": key, "reason": "unanchored_source_event_seqs", "source_event_seqs": seqs})
                continue

            # I8: Derive visibility conservatively — if ANY cited source is private, mark visibility='private'.
            cited_rows = [on_disk_by_seq[s] for s in seqs]
            any_private = any(
                str(r.get("visibility") or "") == "private" or str(r.get("trust") or "") == "private_owner"
                for r in cited_rows
            )
            visibility = "private" if any_private else str(prop.get("visibility") or "shared").strip().lower()
            if visibility not in ("private", "shared"):
                visibility = "private"

            # I1 / G6: Waking-priority conflict arbitration — mark conflict, NEVER overwrite waking memory!
            place = prop.get("place") if scope == "project" else None
            target_chat = chat if scope == "chat" else None
            mem_before = self.identity.memory(private=True)
            existing_entries = mem_before.get("entries") or {}
            prev_entry = existing_entries.get(key)
            before_row_disk = self.identity.memory_entry(key, scope=scope, place=place, chat=target_chat)
            before_snap = _memory_snapshot_row(before_row_disk, key=key)
            if isinstance(prev_entry, dict):
                prev_src = str(prev_entry.get("source") or "").strip()
                prev_text = str(prev_entry.get("text") or "").strip()
                if prev_src not in ("builtin.update_memory", "maintenance") and prev_text != text:
                    conflicts.append({
                        "key": key,
                        "waking_source": prev_src,
                        "waking_text": prev_text,
                        "proposed_text": text,
                        "source_event_seqs": seqs,
                        "time": float(self.life.clock()),
                    })
                    continue

            # I7 / G5: Re-verify epoch right before persistence.
            if not self.life.experience.verify_epoch(epoch_read):
                return {
                    "ok": False,
                    "end": "done",
                    "status": "discarded_stale_epoch",
                    "written": written,
                    "conflicts": conflicts,
                    "rejected": rejected,
                }

            # I5 / G10 + E3: Explicit capacity policy (ENTRY_CHARS + hot-budget cap) +
            # mandatory write read-back verification. Whole-store 64KB wall is removed so
            # unbounded `scoped` blackboard writes never trip store capacity.
            evicted_ops_for_prop: list[dict[str, Any]] = []
            if scope in ("private", "project", "chat") and hasattr(self.identity, "memory_state_stats"):
                try:
                    mstats = self.identity.memory_state_stats()
                except Exception:
                    mstats = {}
                hot_chars = mstats.get("hot_chars")
                hot_limit = int(mstats.get("hot_limit") or 0)
                if isinstance(hot_chars, (int, float)) and hot_limit > 0:
                    prev_len = len(str(prev_entry.get("text") or "")) if isinstance(prev_entry, dict) else 0
                    projected_hot = int(hot_chars) - prev_len + len(text)
                    if int(hot_chars) >= hot_limit or projected_hot > hot_limit:
                        if capacity_policy == "evict_oldest_maintenance":
                            _, evict_op = self._evict_oldest_maintenance_entry(
                                exclude_key=key,
                                scope=scope,
                                place=place,
                                target_chat=target_chat,
                            )
                            if evict_op is not None:
                                evicted_ops_for_prop.append(evict_op)
                            mstats2 = self.identity.memory_state_stats()
                            hot_chars2 = int(mstats2.get("hot_chars") or 0)
                            if hot_chars2 >= hot_limit or hot_chars2 - prev_len + len(text) > hot_limit:
                                batch_ops.extend(evicted_ops_for_prop)
                                rejected.append({
                                    "key": key,
                                    "reason": "hot_budget_exceeded",
                                    "hot_chars": hot_chars2,
                                    "hot_limit": hot_limit,
                                })
                                continue
                        else:
                            rejected.append({
                                "key": key,
                                "reason": "hot_budget_exceeded",
                                "hot_chars": int(hot_chars),
                                "hot_limit": hot_limit,
                            })
                            continue

            write_err: str | None = None
            rev_before_write = int(self.identity.memory(private=True).get("revision") or 0)
            for attempt in range(2):
                try:
                    rev = int(self.identity.memory(private=True).get("revision") or 0)
                    self.identity.remember(
                        key,
                        text,
                        source="builtin.update_memory",
                        expected=rev,
                        scope=scope,
                        place=place,
                        chat=target_chat,
                        visibility=visibility,
                    )
                    write_err = None
                    break
                except ValueError as err:
                    msg = str(err)
                    if (
                        attempt == 0
                        and capacity_policy == "evict_oldest_maintenance"
                        and ("capacity" in msg.lower() or "full" in msg.lower() or "limit" in msg.lower())
                    ):
                        # Evict oldest maintenance-authored entry in same scope and retry once.
                        evicted_ok, evict_op = self._evict_oldest_maintenance_entry(
                            exclude_key=key,
                            scope=scope,
                            place=place,
                            target_chat=target_chat,
                        )
                        if evict_op is not None:
                            evicted_ops_for_prop.append(evict_op)
                        if evicted_ok:
                            continue
                    write_err = msg
                    break

            batch_ops.extend(evicted_ops_for_prop)
            if write_err is not None:
                wl = write_err.lower()
                if "at most" in wl and "characters" in wl:
                    reason_code = "entry_too_large"
                elif "capacity" in wl or "full" in wl or "limit" in wl:
                    reason_code = "capacity_reached"
                else:
                    reason_code = "refused"
                rejected.append({"key": key, "reason": reason_code, "error": write_err})
                continue

            # Mandatory read-back verification (I5 / G10): verify exact persisted entry on disk.
            landed_disk = self.identity.memory_entry(key, scope=scope, place=place, chat=target_chat)
            if not isinstance(landed_disk, dict) or str(landed_disk.get("text") or "").strip() != text:
                rejected.append({"key": key, "reason": "readback_mismatch"})
                continue

            # G3 anti-self-loop: maintenance memory writes MUST NOT increment `memory_delta_count`
            # and falsely re-trigger dreaming.
            rev_after_write = int((self.identity.memory(private=True) or {}).get("revision") or 0)
            learning = getattr(self.life, "learning", None)
            if learning is not None and isinstance(getattr(learning, "state", None), dict):
                with learning._lock:
                    maint_revs = dict(learning.state.get("maintenance_memory_revs") or {})
                    maint_revs[key] = rev_after_write
                    learning.state["maintenance_memory_revs"] = maint_revs
                    last_c_rev = learning.state.get("last_consolidated_memory_rev")
                    if last_c_rev is not None and int(last_c_rev) == rev_before_write:
                        learning.state["last_consolidated_memory_rev"] = rev_after_write
                    learning._save()

            after_snap = _memory_snapshot_row(landed_disk, key=key)
            batch_ops.append({
                "target_kind": "memory",
                "target_id": f"{scope}:{key}",
                "action": "create" if before_snap is None else "update",
                "meta": {
                    "key": key,
                    "scope": scope,
                    "place": place,
                    "chat": target_chat,
                    "file": (after_snap or {}).get("file", ""),
                },
                "before": before_snap,
                "after": after_snap,
            })
            touched_seqs.extend(seqs)
            written.append({
                "key": key,
                "scope": scope,
                "visibility": visibility,
                "source_event_seqs": seqs,
            })

        # Consolidate structured open commitment proposals into `life.intentions` / `intentions.json`.
        for cprop in comm_proposals:
            if not isinstance(cprop, dict):
                rejected.append({"reason": "invalid_commitment_proposal"})
                continue
            cid = str(cprop.get("id") or cprop.get("commitment_id") or "").strip()
            what = str(cprop.get("what") or "").strip()
            breakpoint_text = str(cprop.get("breakpoint") or "").strip()
            note_text = str(cprop.get("note") or "").strip()
            authority = str(cprop.get("authority") or "").strip()
            seqs = [int(s) for s in (cprop.get("source_event_seqs") or ()) if isinstance(s, int) and s > 0]
            if _is_redline_target(cid or what, authority=authority):
                rejected.append({"commitment_id": cid or what, "reason": "blocked_redline"})
                continue
            if not seqs or any(s not in on_disk_by_seq for s in seqs):
                rejected.append({"commitment_id": cid or what, "reason": "unanchored_source_event_seqs", "source_event_seqs": seqs})
                continue
            if not self.life.experience.verify_epoch(epoch_read):
                return {
                    "ok": False,
                    "end": "done",
                    "status": "discarded_stale_epoch",
                    "written": written,
                    "written_commitments": written_commitments,
                    "conflicts": conflicts,
                    "rejected": rejected,
                }
            cited_rows = [on_disk_by_seq[s] for s in seqs]
            any_private = any(
                str(r.get("visibility") or "") == "private" or str(r.get("trust") or "") == "private_owner"
                for r in cited_rows
            )
            visibility = "private" if any_private else str(cprop.get("visibility") or "shared").strip().lower()
            if visibility not in ("private", "shared"):
                visibility = "private"
            existing_comm = next((r for r in self.life.intentions if cid and str(r.get("id") or "") == cid), None)
            if existing_comm is not None:
                prev_src = str(existing_comm.get("source") or "").strip()
                if prev_src not in ("builtin.update_memory", "maintenance"):
                    if (what and what != str(existing_comm.get("what") or "")) or (
                        breakpoint_text and breakpoint_text != str(existing_comm.get("breakpoint") or "")
                    ):
                        conflicts.append({
                            "commitment_id": cid,
                            "waking_source": prev_src or "waking",
                            "waking_what": str(existing_comm.get("what") or ""),
                            "waking_breakpoint": str(existing_comm.get("breakpoint") or ""),
                            "proposed_what": what,
                            "proposed_breakpoint": breakpoint_text,
                            "source_event_seqs": seqs,
                            "time": float(self.life.clock()),
                        })
                        continue
                before_comm = copy.deepcopy(existing_comm)
                updated_comm = copy.deepcopy(existing_comm)
                if what:
                    updated_comm["what"] = what
                if breakpoint_text:
                    updated_comm["breakpoint"] = breakpoint_text
                if note_text:
                    updated_comm["note"] = note_text
                updated_comm["visibility"] = visibility
                updated_comm["updated"] = float(self.life.clock())
                updated_comm["touched_at"] = updated_comm["updated"]
                updated_comm["source_event_seqs"] = sorted(set(seqs))
                self.life.intentions = [
                    updated_comm if str(r.get("id") or "") == cid else r
                    for r in self.life.intentions
                ]
                action_kind = "update"
                target_comm = updated_comm
            else:
                if not what:
                    rejected.append({"commitment_id": cid, "reason": "empty_commitment_what"})
                    continue
                now_ts = float(self.life.clock())
                cid = cid or f"ic-{sha256(f'{what}|{seqs}|{now_ts}')[:10]}"
                source_room = str(cprop.get("source_room") or "").strip().lstrip("#")
                target_place = str(cprop.get("place") or "").strip() or None
                target_comm = {
                    "id": cid,
                    "what": what,
                    "kind": str(cprop.get("kind") or "thread"),
                    "status": str(cprop.get("status") or "active"),
                    "chat": str(cprop.get("chat") or chat),
                    "visibility": visibility,
                    "source": "builtin.update_memory",
                    "source_event_seqs": sorted(set(seqs)),
                    **({"note": note_text} if note_text else {}),
                    **({"breakpoint": breakpoint_text} if breakpoint_text else {}),
                    **({"source_room": source_room} if source_room else {}),
                    **({"place": target_place} if target_place else {}),
                    "created": now_ts,
                    "touched_at": now_ts,
                }
                before_comm = None
                self.life.intentions = [*self.life.intentions, target_comm]
                action_kind = "create"
            intentions_path = self.identity.directory / "intentions.json"
            save_json_file(intentions_path, self.life.intentions)
            disk_comms = read_json_file(intentions_path, [])
            landed_comm = next(
                (r for r in (disk_comms if isinstance(disk_comms, list) else []) if isinstance(r, dict) and r.get("id") == cid),
                None,
            )
            if landed_comm is None or _canonical_commitment_fields(landed_comm) != _canonical_commitment_fields(target_comm):
                rejected.append({"commitment_id": cid, "reason": "readback_mismatch"})
                continue
            batch_ops.append({
                "target_kind": "commitments",
                "target_id": cid,
                "action": action_kind,
                "meta": {"visibility": visibility, "chat": target_comm.get("chat", chat)},
                "before": before_comm,
                "after": copy.deepcopy(landed_comm),
            })
            touched_seqs.extend(seqs)
            written_commitments.append({
                "id": cid,
                "what": landed_comm.get("what"),
                "visibility": visibility,
                "breakpoint": landed_comm.get("breakpoint", ""),
                "source_event_seqs": seqs,
            })

        new_cursor = max([cursor, *(touched_seqs or [cursor])])
        persisted_batch: dict[str, Any] | None = None
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            if conflicts:
                st["conflicts"].extend(conflicts)
                st["conflicts"] = st["conflicts"][-100:]
            if not rejected:
                st["cursors"]["update_memory"] = max(int(st["cursors"].get("update_memory") or 0), new_cursor)
                if source_event_id:
                    st["processed_event_ids"].append(str(source_event_id))
                    st["processed_event_ids"] = st["processed_event_ids"][-400:]
            if batch_ops:
                persisted_batch = self._commit_batch_operations_unlocked(
                    st,
                    batch_ctx=_batch_ctx,
                    skill="builtin.update_memory",
                    operations=batch_ops,
                    cursors_before=cursors_before,
                    epoch_before=epoch_read,
                    tree_head_before=tree_head_before,
                    source_event_seqs=touched_seqs,
                    source_event_id=source_event_id if not rejected else None,
                    fallback_prefix="mem",
                )
            else:
                self._write_state_unlocked(st)

        has_hard_failure = any(
            r.get("reason") in ("capacity_reached", "entry_too_large", "hot_budget_exceeded", "refused", "readback_mismatch", "blocked_redline", "unanchored_source_event_seqs")
            for r in rejected
        )
        total_written = len(written) + len(written_commitments)
        status_out = "failed" if (has_hard_failure and total_written == 0) else ("partial" if has_hard_failure else "committed")
        ledger_status = "failed" if has_hard_failure else ("completed" if total_written > 0 else "handled")
        outcome_bits = [
            f"written={len(written)}",
            *([] if not written_commitments else [f"commitments={len(written_commitments)}"]),
            f"conflicts={len(conflicts)}",
            f"rejected={len(rejected)}",
        ]
        if rejected:
            outcome_bits.append("reasons=" + ",".join(str(r.get("reason") or "error") for r in rejected[:4]))
        self._record_maintenance_ledger(
            chat=chat,
            skill="builtin.update_memory",
            status=ledger_status,
            outcome="update_memory: " + " ".join(outcome_bits),
            source_event_seqs=sorted(set(touched_seqs)) or None,
            branch=branch or "memory_consolidation",
        )
        if not has_hard_failure:
            self._mark_turns_consolidated()
        return {
            "ok": not has_hard_failure,
            "end": "failed" if has_hard_failure else "done",
            "status": status_out,
            **({"batch_id": persisted_batch["batch_id"]} if persisted_batch is not None else {}),
            "epoch": epoch_read,
            "cursor": new_cursor,
            "written": written,
            **({"written_commitments": written_commitments} if written_commitments else {}),
            "conflicts": conflicts,
            "rejected": rejected,
        }

    def run_evolve_tree(
        self,
        chat: str,
        *,
        snapshot: tuple[int, int, list[dict[str, Any]]] | None = None,
        candidates: list[dict[str, Any]] | None = None,
        stage_in_tree: bool = False,
        source_event_id: str | None = None,
        branch: str | None = None,
        _batch_ctx: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """`builtin.evolve_tree` (I1 on-disk anchor + I2 hard-node immunity + I4 shadow-only
        staging / no self-promotion + real Tree.preview validation + I7 epoch CAS + I6 batch)."""
        epoch_read, _max_seq, rows = snapshot if snapshot is not None else self.life.experience.read_snapshot()
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            if source_event_id and str(source_event_id) in st["processed_event_ids"]:
                return {"ok": True, "end": "done", "status": "already_processed", "staged": []}
            cursor = int(st["cursors"].get("evolve_tree") or 0)
            cursors_before = dict(st["cursors"])
        tree_head_before = self._tree_head_sha()
        on_disk_by_seq = {int(r["seq"]): r for r in rows if r.get("kind") != "maintenance"}
        business = [r for r in rows if int(r.get("seq") or 0) > cursor and r.get("kind") != "maintenance"]
        if candidates is None:
            if not business:
                return {"ok": True, "end": "done", "status": "idle", "staged": [], "cursor": cursor}
            new_cursor = max(int(r["seq"]) for r in business)
            if not self.life.experience.verify_epoch(epoch_read):
                return {"ok": False, "end": "done", "status": "discarded_stale_epoch", "staged": []}
            with self._lock, file_lock(self._lock_path):
                st = self._read_state_unlocked()
                st["cursors"]["evolve_tree"] = max(int(st["cursors"].get("evolve_tree") or 0), new_cursor)
                if source_event_id:
                    st["processed_event_ids"].append(str(source_event_id))
                    st["processed_event_ids"] = st["processed_event_ids"][-400:]
                self._write_state_unlocked(st)
            self._record_maintenance_ledger(
                chat=chat,
                skill="builtin.evolve_tree",
                status="handled",
                outcome=f"evaluated {len(business)} on-disk events (no new tree candidates staged)",
                source_event_seqs=[int(r["seq"]) for r in business],
                branch=branch or "tree_evolution",
            )
            return {"ok": True, "end": "done", "status": "evaluated_no_candidates", "staged": [], "cursor": new_cursor}

        if not self.life.experience.verify_epoch(epoch_read):
            return {"ok": False, "end": "done", "status": "discarded_stale_epoch", "staged": []}

        staged: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        touched_seqs: list[int] = []
        tree_ops: list[dict[str, Any]] = []

        for cand in candidates:
            if not isinstance(cand, dict):
                rejected.append({"reason": "invalid_candidate"})
                continue
            name = str(cand.get("name") or "").strip()
            op = str(cand.get("op") or "add").strip()
            seqs = [int(s) for s in (cand.get("source_event_seqs") or ()) if isinstance(s, int) and s > 0]
            # G1 / I1: Reject unanchored or forged candidates!
            if not seqs or any(s not in on_disk_by_seq for s in seqs):
                rejected.append({"name": name, "reason": "unanchored_source_event_seqs", "source_event_seqs": seqs})
                continue
            # I3 / G3: Repeated transport_receipt-only deliveries NEVER compile habits!
            cited_rows = [on_disk_by_seq[s] for s in seqs]
            if all(str(r.get("signal_kind") or "").strip().lower() == "transport_receipt" for r in cited_rows):
                rejected.append({"name": name, "reason": "transport_receipt_only", "source_event_seqs": seqs})
                continue
            # I4 / G2: Offline evolution NEVER self-promotes directly to active!
            req_stage = str(cand.get("stage") or cand.get("target_status") or "shadow").strip().lower()
            if req_stage == "active":
                rejected.append({"name": name, "reason": "self_promotion_forbidden"})
                continue
            if req_stage not in ("proposed", "shadow"):
                req_stage = "shadow"
            # I2: Hard invariant nodes are strictly immutable to offline maintenance.
            existing_node = self.life.tree.node(name) if name else None
            if existing_node is not None and existing_node.get("invariant") == "hard":
                rejected.append({"name": name, "reason": "blocked_hard_invariant"})
                continue
            # Real dry-run validation via PolicyCompiler.preview_evolve (in-memory Tree.evolve +
            # Invariant Gate + Kleene 3-valued decision-trace replay).
            preview_kw = {
                k: v for k, v in cand.items()
                if k in ("name", "about", "when", "do", "parent", "under", "kind", "policy", "before", "after", "target", "decorator", "ops")
                and v is not None
            }
            try:
                skills_map = {s["name"]: s for s in self.life.learning.skills()}
                preview_res = self.life.compiler.preview_evolve(
                    authority="own",
                    request={**preview_kw, "preview_op": op},
                    chat=chat,
                    skills=skills_map,
                    places=self.life.places,
                )
            except Exception as err:
                rejected.append({"name": name, "reason": "preview_failed", "error": str(err)})
                continue
            if not self.life.experience.verify_epoch(epoch_read):
                return {"ok": False, "end": "done", "status": "discarded_stale_epoch", "staged": staged, "rejected": rejected}
            cid = f"shd-{sha256(f'{name}|{op}|{seqs}')[:10]}"
            has_ext_signal = bool(cand.get("has_external_signal", True)) and not bool(
                cand.get("requires_owner_confirmation")
            )
            threshold = max(1, int(cand.get("promotion_threshold") or DEFAULT_ADOPTION_THRESHOLD))
            proposed_action = _derive_proposed_action(cand, preview_kw)
            if stage_in_tree and name:
                before_node_snap = _canonical_tree_node_fields(existing_node)
                try:
                    self.life.tree.evolve(
                        authority="own",
                        op=op,
                        name=name,
                        when=preview_kw.get("when"),
                        do=preview_kw.get("do"),
                        parent=preview_kw.get("parent"),
                        under=preview_kw.get("under"),
                        before=preview_kw.get("before"),
                        after=preview_kw.get("after"),
                        target=preview_kw.get("target"),
                        about=preview_kw.get("about") or name,
                        kind=preview_kw.get("kind"),
                        policy=preview_kw.get("policy"),
                        decorator=preview_kw.get("decorator"),
                        stage=req_stage,
                        skills=skills_map,
                        places=self.life.places,
                        origin={"by": "agent", "candidate_id": cid, "source_event_seqs": seqs},
                    )
                except Exception as err:
                    rejected.append({"name": name, "reason": "tree_stage_failed", "error": str(err)})
                    continue
                after_node_snap = _canonical_tree_node_fields(self.life.tree.node(name))
                tree_ops.append({
                    "target_kind": "tree",
                    "target_id": name,
                    "action": "create" if before_node_snap is None else "update",
                    "meta": {"name": name, "op": op, "stage": req_stage, "clear_provenance": before_node_snap is None},
                    "before": before_node_snap,
                    "after": after_node_snap,
                })
            record = {
                "id": cid,
                "name": name,
                "op": op,
                "about": str(cand.get("about") or name),
                "spec": preview_kw,
                "stage": req_stage,
                "status": req_stage,
                "has_external_signal": has_ext_signal,
                "promotion_threshold": threshold,
                "proposed_action": proposed_action,
                "source_event_seqs": seqs,
                "adoptions": [],
                "adoption_event_ids": [],
                "first_fire_reported": False,
                "preview": {
                    "replayed": int(preview_res.get("replayed_events") or preview_res.get("replayed") or 0)
                    if isinstance(preview_res, dict)
                    else 0,
                },
                "epoch": epoch_read,
                "created_at": float(self.life.clock()),
            }
            staged.append(record)
            touched_seqs.extend(seqs)

        new_cursor = max([cursor, *(touched_seqs or [cursor])])
        batch_ops: list[dict[str, Any]] = []
        persisted_batch: dict[str, Any] | None = None
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            existing_ids = {c.get("id") for c in st["shadow_candidates"]}
            for rec in staged:
                if rec["id"] not in existing_ids:
                    st["shadow_candidates"].append(rec)
                    existing_ids.add(rec["id"])
                    batch_ops.append({
                        "target_kind": "shadow_candidates",
                        "target_id": str(rec["id"]),
                        "action": "create",
                        "meta": {"name": rec.get("name"), "stage": rec.get("stage")},
                        "before": None,
                        "after": copy.deepcopy(rec),
                    })
            batch_ops.extend(tree_ops)
            st["shadow_candidates"] = st["shadow_candidates"][-60:]
            if staged or not rejected:
                st["cursors"]["evolve_tree"] = max(int(st["cursors"].get("evolve_tree") or 0), new_cursor)
                if source_event_id:
                    st["processed_event_ids"].append(str(source_event_id))
                    st["processed_event_ids"] = st["processed_event_ids"][-400:]
            if batch_ops:
                persisted_batch = self._commit_batch_operations_unlocked(
                    st,
                    batch_ctx=_batch_ctx,
                    skill="builtin.evolve_tree",
                    operations=batch_ops,
                    cursors_before=cursors_before,
                    epoch_before=epoch_read,
                    tree_head_before=tree_head_before,
                    source_event_seqs=touched_seqs,
                    source_event_id=source_event_id if (staged or not rejected) else None,
                    fallback_prefix="evo",
                )
            else:
                self._write_state_unlocked(st)

        ok_out = bool(not rejected or staged)
        self._record_maintenance_ledger(
            chat=chat,
            skill="builtin.evolve_tree",
            status="completed" if staged else ("failed" if rejected else "handled"),
            outcome=f"evolve_tree: staged={len(staged)} shadow candidate(s), rejected={len(rejected)}",
            source_event_seqs=sorted(set(touched_seqs)) or None,
            branch=branch or "tree_evolution",
        )
        return {
            "ok": ok_out and not rejected,
            "end": "done" if (ok_out and not rejected) else "failed",
            "status": "staged_shadow" if (staged and not rejected) else ("rejected" if rejected else "idle"),
            **({"batch_id": persisted_batch["batch_id"]} if persisted_batch is not None else {}),
            "epoch": epoch_read,
            "cursor": new_cursor,
            "staged": staged,
            "rejected": rejected,
        }

    def reconcile_shadow_adoption(
        self,
        *,
        action: dict[str, Any] | None = None,
        action_id: str | None = None,
        action_seq: int | None = None,
        source_event_id: str | None = None,
        signal_kind: str | None = None,
        signal_source: str = "host",
        auto_promote: bool = True,
        chat: str = MAIN,
    ) -> dict[str, Any]:
        """Host-matched shadow habit adoption counting (I4 / G2 / G9).

        - Strictly verifies the executed action exists on disk in `ExperienceStream` as a
          host-recorded `kind='self_action'`, `actor='self'`, `status='completed'` row.
        - Rejects verbal model self-reports (`signal_source='model_self_report'`) and
          `transport_receipt`-only entries (requires external `goal_completion`).
        - Deduplicates adoptions idempotently by `source_event_id` (crash-safe, G9).
        - Keeps habits with `has_external_signal=False` in `shadow` awaiting owner confirmation.
        - Auto-promotes `has_external_signal=True` habits via the L4 `promote_shadow_candidate`
          gate once `adoption_count >= promotion_threshold` (default 3)."""
        clean_sig_src = str(signal_source or "host").strip().lower()
        if clean_sig_src == "model_self_report":
            return {
                "ok": False,
                "status": "rejected",
                "reason": "verbal_self_report_rejected",
                "matched": [],
                "promoted": [],
            }

        # Resolve canonical on-disk ActionLedger row strictly (A3: action_id + seq MUST co-match).
        entries = self.life.experience.entries()
        want_aid = str(action_id or (action.get("action_id") if isinstance(action, dict) else "") or "").strip()
        want_seq = action_seq if action_seq is not None else (
            action.get("seq") if isinstance(action, dict) and isinstance(action.get("seq"), int) else None
        )
        disk_row, resolve_err = _resolve_verified_action_row(
            entries,
            action_id=want_aid or None,
            action_seq=want_seq,
        )
        if disk_row is None:
            return {
                "ok": False,
                "status": "rejected",
                "reason": resolve_err or "unverified_action",
                "matched": [],
                "promoted": [],
            }
        if disk_row.get("kind") != "self_action" or disk_row.get("actor") != "self":
            return {
                "ok": False,
                "status": "rejected",
                "reason": "verbal_self_report_rejected",
                "matched": [],
                "promoted": [],
            }
        if disk_row.get("status") != "completed":
            return {
                "ok": False,
                "status": "rejected",
                "reason": "action_not_completed",
                "matched": [],
                "promoted": [],
            }

        # A2: Classify strictly from the verified on-disk ledger row.
        # NEVER allow a caller-supplied `signal_kind='goal_completion'` argument to upgrade a
        # `transport_receipt` or unclassified disk row!
        disk_signal = classify_action_signal(disk_row)
        if signal_kind is not None and str(signal_kind).strip().lower() == "transport_receipt":
            return {
                "ok": False,
                "status": "rejected",
                "reason": "transport_receipt_not_goal_completion",
                "signal_kind": "transport_receipt",
                "matched": [],
                "promoted": [],
            }
        if disk_signal != "goal_completion":
            return {
                "ok": False,
                "status": "rejected",
                "reason": "transport_receipt_not_goal_completion" if disk_signal == "transport_receipt" else "missing_goal_completion",
                "signal_kind": disk_signal,
                "matched": [],
                "promoted": [],
            }

        disk_seq = int(disk_row["seq"])
        disk_aid = str(disk_row.get("action_id") or "").strip()
        row_key = f"seq:{disk_seq}|{disk_aid}"
        dedupe_id = str(
            source_event_id
            or disk_row.get("source_id")
            or disk_aid
            or f"seq:{disk_seq}"
        ).strip()

        matched: list[dict[str, Any]] = []
        ready_to_promote: list[str] = []
        now_ts = float(self.life.clock())

        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            dirty = False
            for cand in st["shadow_candidates"]:
                if not isinstance(cand, dict):
                    continue
                stage = str(cand.get("stage") or cand.get("status") or "").strip().lower()
                if stage not in ("proposed", "shadow"):
                    continue
                is_match, matched_by = _action_matches_candidate(disk_row, cand)
                if not is_match:
                    continue
                cid = str(cand.get("id") or "")
                adoptions = list(cand.get("adoptions") or ())
                seen_ids = set(str(x) for x in (cand.get("adoption_event_ids") or ()))
                seen_row_keys: set[str] = set()
                seen_seqs: set[int] = set()
                seen_aids: set[str] = set()
                for a in adoptions:
                    if not isinstance(a, dict):
                        continue
                    if a.get("source_event_id"):
                        seen_ids.add(str(a["source_event_id"]))
                    if a.get("row_key"):
                        seen_row_keys.add(str(a["row_key"]))
                    if isinstance(a.get("seq"), int):
                        a_seq = int(a["seq"])
                        a_aid = str(a.get("action_id") or "").strip()
                        seen_seqs.add(a_seq)
                        seen_row_keys.add(f"seq:{a_seq}|{a_aid}")
                    if a.get("action_id"):
                        seen_aids.add(str(a["action_id"]).strip())
                has_ext = bool(cand.get("has_external_signal", True))
                threshold = max(1, int(cand.get("promotion_threshold") or DEFAULT_ADOPTION_THRESHOLD))
                if not has_ext:
                    # I4/G2: Habits without external completion signals stay in shadow awaiting owner confirmation.
                    if stage == "proposed":
                        cand["stage"] = "shadow"
                        cand["status"] = "shadow"
                        dirty = True
                    cand["awaiting_owner_confirmation"] = True
                    matched.append({
                        "id": cid,
                        "name": cand.get("name"),
                        "stage": "shadow",
                        "adoption_count": len(adoptions),
                        "required": threshold,
                        "awaiting_owner_confirmation": True,
                        "deduplicated": False,
                    })
                    continue
                is_dup = (
                    dedupe_id in seen_ids
                    or row_key in seen_row_keys
                    or disk_seq in seen_seqs
                    or (bool(disk_aid) and disk_aid in seen_aids)
                )
                if is_dup:
                    matched.append({
                        "id": cid,
                        "name": cand.get("name"),
                        "stage": stage,
                        "adoption_count": len(adoptions),
                        "required": threshold,
                        "deduplicated": True,
                    })
                    continue
                adoptions.append({
                    "source_event_id": dedupe_id,
                    "row_key": row_key,
                    "action_id": disk_aid,
                    "seq": disk_seq,
                    "signal_kind": "goal_completion",
                    "host_verified": True,
                    "matched_by": matched_by,
                    "time": now_ts,
                })
                seen_ids.add(dedupe_id)
                cand["adoptions"] = adoptions
                cand["adoption_event_ids"] = sorted(seen_ids)
                cand["stage"] = "shadow"
                cand["status"] = "shadow"
                dirty = True
                matched.append({
                    "id": cid,
                    "name": cand.get("name"),
                    "stage": "shadow",
                    "adoption_count": len(adoptions),
                    "required": threshold,
                    "deduplicated": False,
                })
                if auto_promote and len(adoptions) >= threshold:
                    ready_to_promote.append(cid)
            if dirty:
                self._write_state_unlocked(st)

        promoted: list[dict[str, Any]] = []
        for cid in ready_to_promote:
            pres = self.promote_shadow_candidate(cid, authority="own", chat=chat)
            if pres.get("ok") and pres.get("status") == "promoted":
                promoted.append(pres)

        return {
            "ok": True,
            "status": "reconciled",
            "source_event_id": dedupe_id,
            "matched": matched,
            "promoted": promoted,
        }

    def promote_shadow_candidate(
        self,
        candidate_id_or_name: str,
        *,
        authority: str = "own",
        confirm: bool = False,
        chat: str = MAIN,
    ) -> dict[str, Any]:
        """L4 No-Self-Promotion Gate (I4 / G2 / A3 / A4): promote a `proposed`/`shadow` habit
        candidate to `active` ONLY when either:
        (a) `authority == 'owner'` explicitly confirms it, OR
        (b) `has_external_signal` is True AND `>= promotion_threshold` (default 3) UNIQUE
            on-disk host-verified `goal_completion` `ExperienceStream` rows matching the
            candidate's current action/spec have been recorded.

        Refuses fail-closed in all other cases."""
        target = str(candidate_id_or_name or "").strip()
        if not target:
            return {"ok": False, "status": "refused", "reason": "missing_candidate_id"}
        eff_auth = str(authority or "own").strip().lower()
        is_owner_confirm = (eff_auth == "owner" and bool(confirm))

        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            cand = next(
                (
                    c for c in st["shadow_candidates"]
                    if isinstance(c, dict) and (c.get("id") == target or c.get("name") == target)
                ),
                None,
            )
            if cand is None:
                return {"ok": False, "status": "refused", "reason": "candidate_not_found", "target": target}
            cur_stage = str(cand.get("stage") or cand.get("status") or "shadow").strip().lower()
            if cur_stage == "active":
                return {
                    "ok": True,
                    "status": "already_active",
                    "id": cand["id"],
                    "name": cand["name"],
                    "stage": "active",
                }
            cand_copy = dict(cand)

        has_ext = bool(cand_copy.get("has_external_signal", True))
        threshold = max(1, int(cand_copy.get("promotion_threshold") or DEFAULT_ADOPTION_THRESHOLD))
        all_entries = self.life.experience.entries()

        if is_owner_confirm:
            promoted_by = "owner"
        else:
            if not has_ext:
                return {
                    "ok": False,
                    "status": "refused",
                    "reason": "requires_owner_confirmation",
                    "id": cand_copy["id"],
                    "name": cand_copy["name"],
                    "stage": cur_stage,
                }
            # A3 defense-in-depth: re-verify every stored adoption strictly against on-disk
            # ExperienceStream (strict action_id+seq co-match, goal_completion classification,
            # live candidate action match, and unique canonical on-disk row identity!).
            verified_ids: set[str] = set()
            verified_row_keys: set[tuple[int, str]] = set()
            verified_seqs: set[int] = set()
            verified_aids: set[str] = set()
            for ad in cand_copy.get("adoptions") or ():
                if not isinstance(ad, dict) or not ad.get("host_verified"):
                    continue
                if str(ad.get("signal_kind") or "").strip().lower() != "goal_completion":
                    continue
                ev_id = str(ad.get("source_event_id") or "").strip()
                if not ev_id or ev_id in verified_ids:
                    continue
                disk_row, _ = _resolve_verified_action_row(
                    all_entries,
                    action_id=str(ad.get("action_id") or "").strip() or None,
                    action_seq=ad.get("seq") if isinstance(ad.get("seq"), int) else None,
                )
                if disk_row is None or disk_row.get("kind") != "self_action" or disk_row.get("actor") != "self":
                    continue
                if disk_row.get("status") != "completed":
                    continue
                if classify_action_signal(disk_row) != "goal_completion":
                    continue
                is_match, _ = _action_matches_candidate(disk_row, cand_copy)
                if not is_match:
                    continue
                r_seq = int(disk_row["seq"])
                r_aid = str(disk_row.get("action_id") or "").strip()
                r_key = (r_seq, r_aid)
                if r_key in verified_row_keys or r_seq in verified_seqs or (r_aid and r_aid in verified_aids):
                    continue
                verified_ids.add(ev_id)
                verified_row_keys.add(r_key)
                verified_seqs.add(r_seq)
                if r_aid:
                    verified_aids.add(r_aid)
            if len(verified_row_keys) < threshold:
                return {
                    "ok": False,
                    "status": "refused",
                    "reason": "insufficient_goal_bound_adoptions",
                    "id": cand_copy["id"],
                    "name": cand_copy["name"],
                    "stage": cur_stage,
                    "adoption_count": len(verified_row_keys),
                    "required": threshold,
                }
            promoted_by = "goal_completion"

        # Compile candidate spec into live Behavior Tree with active stage & origin provenance.
        spec = dict(cand_copy.get("spec") or {})
        node_name = str(spec.get("name") or cand_copy.get("name") or "").strip()
        op = str(cand_copy.get("op") or "add").strip().lower()
        seqs = [int(s) for s in (cand_copy.get("source_event_seqs") or ()) if isinstance(s, int) and s > 0]
        prov_vis, prov_room = _derive_provenance_audience(all_entries, seqs)
        now_ts = float(self.life.clock())
        epoch_before = int(self.life.experience.epoch())
        tree_head_before = self._tree_head_sha()
        cursors_before = dict(self.state_snapshot().get("cursors") or {})
        before_cand_snap = copy.deepcopy(cand_copy)
        origin_meta = {
            "by": "owner" if promoted_by == "owner" else "agent",
            "promoted_from": str(cand_copy["id"]),
            "promoted_by": promoted_by,
            "source_event_seqs": seqs,
            "provenance_visibility": prov_vis,
            **({"provenance_source_room": prov_room} if prov_room else {}),
            "promoted_at": now_ts,
        }
        skills_map = {s["name"]: s for s in self.life.learning.skills()}
        existing_node = self.life.tree.node(node_name) if node_name else None
        before_node_snap = _canonical_tree_node_fields(existing_node)
        if existing_node is not None and str(existing_node.get("stage") or "active") in ("proposed", "shadow"):
            tree_res = self.life.tree.evolve(
                authority="owner" if promoted_by == "owner" else "own",
                op="edit",
                name=node_name,
                about=spec.get("about"),
                when=spec.get("when"),
                do=spec.get("do"),
                kind=spec.get("kind"),
                policy=spec.get("policy"),
                decorator=spec.get("decorator"),
                stage="active",
                l4_verified_promotion=True,
                skills=skills_map,
                places=self.life.places,
                origin=origin_meta,
            )
        else:
            tree_res = self.life.tree.evolve(
                authority="owner" if promoted_by == "owner" else "own",
                op=op,
                name=node_name,
                when=spec.get("when"),
                do=spec.get("do"),
                parent=spec.get("parent"),
                under=spec.get("under"),
                before=spec.get("before"),
                after=spec.get("after"),
                order=spec.get("order"),
                target=spec.get("target"),
                about=spec.get("about") or cand_copy.get("about") or node_name,
                kind=spec.get("kind"),
                policy=spec.get("policy"),
                decorator=spec.get("decorator"),
                stage="active",
                l4_verified_promotion=True,
                ops=spec.get("ops"),
                skills=skills_map,
                places=self.life.places,
                origin=origin_meta,
            )

        if node_name:
            self.life.tree.mark_promoted_provenance(
                node_name,
                promoted_from=str(cand_copy["id"]),
                promoted_by=promoted_by,
                source_event_seqs=seqs,
                visibility=prov_vis,
                source_room=prov_room,
            )

        after_node_snap = _canonical_tree_node_fields(self.life.tree.node(node_name)) if node_name else None
        after_cand_snap: dict[str, Any] | None = None
        persisted_batch: dict[str, Any] | None = None
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            for c in st["shadow_candidates"]:
                if isinstance(c, dict) and c.get("id") == cand_copy["id"]:
                    c["stage"] = "active"
                    c["status"] = "active"
                    c["promoted_by"] = promoted_by
                    c["promoted_at"] = now_ts
                    c["provenance_visibility"] = prov_vis
                    if prov_room:
                        c["provenance_source_room"] = prov_room
                    c["first_fire_reported"] = False
                    c.pop("awaiting_owner_confirmation", None)
                    after_cand_snap = copy.deepcopy(c)
                    break
            promo_ops: list[dict[str, Any]] = []
            if after_cand_snap is not None:
                promo_ops.append({
                    "target_kind": "shadow_candidates",
                    "target_id": str(cand_copy["id"]),
                    "action": "promote",
                    "meta": {"name": node_name, "promoted_by": promoted_by},
                    "before": before_cand_snap,
                    "after": after_cand_snap,
                })
            if node_name and after_node_snap is not None:
                promo_ops.append({
                    "target_kind": "tree",
                    "target_id": node_name,
                    "action": "create" if before_node_snap is None else "update",
                    "meta": {"name": node_name, "op": op, "promoted_from": str(cand_copy["id"]), "clear_provenance": True},
                    "before": before_node_snap,
                    "after": after_node_snap,
                })
            if promo_ops:
                persisted_batch = self._commit_batch_operations_unlocked(
                    st,
                    batch_ctx=None,
                    skill="builtin.evolve_tree",
                    operations=promo_ops,
                    cursors_before=cursors_before,
                    epoch_before=epoch_before,
                    tree_head_before=tree_head_before,
                    source_event_seqs=seqs,
                    fallback_prefix="pro",
                )
            else:
                self._write_state_unlocked(st)

        self._record_maintenance_ledger(
            chat=chat,
            skill="builtin.evolve_tree",
            status="completed",
            outcome=f"promoted shadow habit {node_name!r} ({cand_copy['id']}) -> active via {promoted_by}",
            source_event_seqs=seqs or None,
            branch="tree_evolution",
        )
        return {
            "ok": True,
            "status": "promoted",
            **({"batch_id": persisted_batch["batch_id"]} if persisted_batch is not None else {}),
            "id": cand_copy["id"],
            "name": node_name,
            "stage": "active",
            "promoted_by": promoted_by,
            "source_event_seqs": seqs,
            "node": tree_res,
        }

    def mark_candidate_first_fire_reported(self, promoted_from: str) -> None:
        """Record that a promoted shadow habit's first-fire provenance has been emitted (I5)."""
        cid = str(promoted_from or "").strip()
        if not cid:
            return
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            changed = False
            for c in st["shadow_candidates"]:
                if isinstance(c, dict) and c.get("id") == cid and not c.get("first_fire_reported"):
                    c["first_fire_reported"] = True
                    changed = True
                    break
            if changed:
                self._write_state_unlocked(st)

    def rollback_consolidation_batch(
        self,
        batch_id: str,
        *,
        authority: str = "owner",
        force: bool = False,
        chat: str = MAIN,
    ) -> dict[str, Any]:
        """Dual-mode rollback for a persisted `ConsolidationBatch` (I6 / G4a + G4b).

        Atomicity model: journal-level atomic commit + surgical inverse patches (not cross-store
        2PC; target store writes occur before batch journal commit).

        - **L4 Authority & Red-Line Immunity (`I2`)**: Strictly requires `authority == 'owner'`.
          Refuses peer/own/untrusted callers fail-closed. NEVER mutates `SOUL.md`, `USER.md`,
          `invariant='hard'` nodes, or `authority='owner'` norms (even with `force=True`).
        - **Tamper-Evidence**: Re-verifies `payload_sha256` and `integrity_sha256` before any write;
          fails closed with `batch_integrity_mismatch` if altered on disk.
        - **Idempotency**: Re-rolling back an already rolled-back batch returns
          `ok=True, already_rolled_back=True` with zero side effects.
        - **`G4a` (Immediate Full-Batch Rollback)**: When no subsequent writes diverged from the
          batch's `after` snapshots and no newer active batches exist, restores exact field-by-field
          equivalence across `memory`, `commitments`, `curated_experience`, `shadow_candidates`,
          BT `tree`, and maintenance `cursors_before`.
        - **`G4b` (Partial Inverse-Patch Rollback)**: When a later turn/owner modified target A
          and added unrelated target B:
          - Unconflicted operations matching `after` receive exact surgical inverse patches
            (NEVER blind `git reset --hard` or full-file clobbering!).
          - Conflicted operations (A) are NOT overwritten when `force=False` and are reported
            in `conflicts` with `reason='modified_after_batch'`, `expected_after`, and `current`.
          - Unrelated subsequent additions (B) are 100% preserved intact.
          - Maintenance cursors stay monotonic (not rewound) whenever conflicts exist, newer
            active batches exist, or cursors advanced past `cursors_after`."""
        clean_id = str(batch_id or "").strip()
        if str(authority or "").strip().lower() != "owner":
            return {
                "ok": False,
                "status": "refused",
                "reason": "owner_authority_required",
                "batch_id": clean_id,
            }
        if not clean_id:
            return {
                "ok": False,
                "status": "not_found",
                "reason": "missing_batch_id",
                "batch_id": clean_id,
            }

        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            batches = st.get("batches") or []
            target_idx = next(
                (
                    i for i, b in enumerate(batches)
                    if isinstance(b, dict) and str(b.get("batch_id") or b.get("id") or "") == clean_id
                ),
                None,
            )
            if target_idx is None:
                return {
                    "ok": False,
                    "status": "not_found",
                    "reason": "batch_not_found",
                    "batch_id": clean_id,
                }
            batch = copy.deepcopy(batches[target_idx])
            ok_int, int_reason = _verify_batch_integrity(batch)
            if not ok_int:
                return {
                    "ok": False,
                    "status": "refused",
                    "reason": "batch_integrity_mismatch",
                    "detail": int_reason,
                    "batch_id": clean_id,
                }
            if str(batch.get("status") or "") == "rolled_back":
                return {
                    "ok": True,
                    "status": "rolled_back",
                    "already_rolled_back": True,
                    "mode": "noop",
                    "batch_id": clean_id,
                    "rolled_back_ops": [],
                    "conflicts": [],
                    "cursors_restored": False,
                    "tree_head_after": self._tree_head_sha(),
                }

            already_done = set(str(x) for x in (batch.get("rolled_back_op_ids") or ()))
            ops = list(batch.get("operations") or ())
            rolled_back_ops: list[dict[str, Any]] = []
            conflicts: list[dict[str, Any]] = []
            pending_shadow_updates: list[tuple[str, dict[str, Any] | None]] = []

            # Process operations in strict LIFO (reverse) order so chained writes & evictions unwind cleanly.
            for op in reversed(ops):
                if not isinstance(op, dict):
                    continue
                op_id = str(op.get("op_id") or "")
                if op_id and op_id in already_done:
                    continue
                kind = str(op.get("target_kind") or "").strip().lower()
                target_id = str(op.get("target_id") or "").strip()
                meta = op.get("meta") if isinstance(op.get("meta"), dict) else {}
                before = copy.deepcopy(op.get("before"))
                after = copy.deepcopy(op.get("after"))

                if kind == "memory":
                    key = str(meta.get("key") or (target_id.split(":", 1)[-1] if ":" in target_id else target_id)).strip()
                    scope = str(meta.get("scope") or "private").strip().lower()
                    place = meta.get("place")
                    target_chat = meta.get("chat")
                    target_file = str(meta.get("file") or (after or {}).get("file") or (before or {}).get("file") or "")
                    if _is_redline_target(key, target_file=target_file):
                        conflicts.append({
                            "op_id": op_id,
                            "target_kind": "memory",
                            "target_id": target_id,
                            "reason": "blocked_redline",
                            "expected_after": after,
                            "current": None,
                        })
                        continue
                    live_row = self.identity.memory_entry(key, scope=scope, place=place, chat=target_chat)
                    live_snap = _memory_snapshot_row(live_row, key=key)
                    if not force and _canonical_memory_fields(live_snap) != _canonical_memory_fields(after):
                        conflicts.append({
                            "op_id": op_id,
                            "target_kind": "memory",
                            "target_id": target_id,
                            "reason": "modified_after_batch",
                            "expected_after": after,
                            "current": live_snap,
                        })
                        continue
                    try:
                        self.identity.restore_memory_entry(
                            key,
                            before,
                            scope=scope,
                            place=place,
                            chat=target_chat,
                        )
                    except Exception as err:
                        conflicts.append({
                            "op_id": op_id,
                            "target_kind": "memory",
                            "target_id": target_id,
                            "reason": "restore_failed",
                            "detail": str(err),
                            "expected_after": after,
                            "current": live_snap,
                        })
                        continue
                    already_done.add(op_id)
                    rolled_back_ops.append({"op_id": op_id, "target_kind": "memory", "target_id": target_id})

                elif kind == "commitments":
                    if _is_redline_target(target_id):
                        conflicts.append({
                            "op_id": op_id,
                            "target_kind": "commitments",
                            "target_id": target_id,
                            "reason": "blocked_redline",
                            "expected_after": after,
                            "current": None,
                        })
                        continue
                    live_comm = next(
                        (r for r in self.life.intentions if isinstance(r, dict) and str(r.get("id") or "") == target_id),
                        None,
                    )
                    if live_comm is None:
                        live_comm = next(
                            (
                                r for r in getattr(self.life, "_fired_intentions", ())
                                if isinstance(r, dict) and str(r.get("id") or "") == target_id
                            ),
                            None,
                        )
                    if not force and _canonical_commitment_fields(live_comm) != _canonical_commitment_fields(after):
                        conflicts.append({
                            "op_id": op_id,
                            "target_kind": "commitments",
                            "target_id": target_id,
                            "reason": "modified_after_batch",
                            "expected_after": after,
                            "current": copy.deepcopy(live_comm) if live_comm is not None else None,
                        })
                        continue
                    if before is None:
                        self.life.intentions = [
                            r for r in self.life.intentions
                            if not (isinstance(r, dict) and str(r.get("id") or "") == target_id)
                        ]
                        if hasattr(self.life, "_fired_intentions"):
                            self.life._fired_intentions = [
                                r for r in self.life._fired_intentions
                                if not (isinstance(r, dict) and str(r.get("id") or "") == target_id)
                            ]
                    else:
                        restored_comm = copy.deepcopy(before)
                        replaced = False
                        new_list = []
                        for r in self.life.intentions:
                            if isinstance(r, dict) and str(r.get("id") or "") == target_id:
                                new_list.append(restored_comm)
                                replaced = True
                            else:
                                new_list.append(r)
                        if not replaced:
                            new_list.append(restored_comm)
                        self.life.intentions = new_list
                    intentions_path = self.identity.directory / "intentions.json"
                    save_json_file(intentions_path, self.life.intentions)
                    disk_comms = read_json_file(intentions_path, [])
                    landed_comm = next(
                        (
                            r for r in (disk_comms if isinstance(disk_comms, list) else [])
                            if isinstance(r, dict) and str(r.get("id") or "") == target_id
                        ),
                        None,
                    )
                    if _canonical_commitment_fields(landed_comm) != _canonical_commitment_fields(before):
                        conflicts.append({
                            "op_id": op_id,
                            "target_kind": "commitments",
                            "target_id": target_id,
                            "reason": "readback_mismatch",
                            "expected_after": after,
                            "current": landed_comm,
                        })
                        continue
                    already_done.add(op_id)
                    rolled_back_ops.append({"op_id": op_id, "target_kind": "commitments", "target_id": target_id})

                elif kind == "curated_experience":
                    rb_cur = self.life.experience.rollback_curated_entry(
                        target_id,
                        before=before,
                        expected_after=after,
                        force=force,
                    )
                    if not rb_cur.get("ok"):
                        conflicts.append({
                            "op_id": op_id,
                            "target_kind": "curated_experience",
                            "target_id": target_id,
                            "reason": str(rb_cur.get("reason") or "modified_after_batch"),
                            "expected_after": after,
                            "current": rb_cur.get("current"),
                        })
                        continue
                    already_done.add(op_id)
                    rolled_back_ops.append({"op_id": op_id, "target_kind": "curated_experience", "target_id": target_id})

                elif kind == "shadow_candidates":
                    live_cand = next(
                        (
                            c for c in st.get("shadow_candidates") or ()
                            if isinstance(c, dict) and str(c.get("id") or "") == target_id
                        ),
                        None,
                    )
                    if not force and _canonical_shadow_fields(live_cand) != _canonical_shadow_fields(after):
                        conflicts.append({
                            "op_id": op_id,
                            "target_kind": "shadow_candidates",
                            "target_id": target_id,
                            "reason": "modified_after_batch",
                            "expected_after": after,
                            "current": copy.deepcopy(live_cand) if live_cand is not None else None,
                        })
                        continue
                    pending_shadow_updates.append((target_id, before))
                    already_done.add(op_id)
                    rolled_back_ops.append({"op_id": op_id, "target_kind": "shadow_candidates", "target_id": target_id})

                elif kind == "tree":
                    node_name = str(meta.get("name") or target_id).strip()
                    live_node = self.life.tree.node(node_name)
                    live_canon = _canonical_tree_node_fields(live_node)
                    # L4 hard-invariant immunity is NEVER bypassable, even under `force=True`!
                    if (
                        node_name == "root"
                        or node_name in T_MIN_HARD_NODES
                        or (isinstance(live_node, dict) and live_node.get("invariant") == "hard")
                        or (isinstance(before, dict) and before.get("invariant") == "hard")
                        or (isinstance(after, dict) and after.get("invariant") == "hard")
                    ):
                        conflicts.append({
                            "op_id": op_id,
                            "target_kind": "tree",
                            "target_id": node_name,
                            "reason": "blocked_hard_invariant",
                            "expected_after": after,
                            "current": live_canon,
                        })
                        continue
                    if not force and live_canon != _canonical_tree_node_fields(after):
                        conflicts.append({
                            "op_id": op_id,
                            "target_kind": "tree",
                            "target_id": node_name,
                            "reason": "modified_after_batch",
                            "expected_after": after,
                            "current": live_canon,
                        })
                        continue
                    try:
                        self.life.tree.restore_node_snapshot(
                            node_name,
                            before,
                            authority="owner",
                            reason=f"rollback consolidation batch {clean_id}",
                            clear_provenance=bool(meta.get("clear_provenance", True)),
                        )
                    except ValueError as err:
                        err_msg = str(err)
                        reason_code = "has_subsequent_children" if "has_subsequent_children" in err_msg else "tree_restore_failed"
                        conflicts.append({
                            "op_id": op_id,
                            "target_kind": "tree",
                            "target_id": node_name,
                            "reason": reason_code,
                            "detail": err_msg,
                            "expected_after": after,
                            "current": live_canon,
                        })
                        continue
                    already_done.add(op_id)
                    rolled_back_ops.append({"op_id": op_id, "target_kind": "tree", "target_id": node_name})

            # Apply shadow_candidates inverse patches onto `st`.
            for cid_upd, before_cand in pending_shadow_updates:
                if before_cand is None:
                    st["shadow_candidates"] = [
                        c for c in st["shadow_candidates"]
                        if not (isinstance(c, dict) and str(c.get("id") or "") == cid_upd)
                    ]
                else:
                    replaced = False
                    new_cands = []
                    for c in st["shadow_candidates"]:
                        if isinstance(c, dict) and str(c.get("id") or "") == cid_upd:
                            new_cands.append(copy.deepcopy(before_cand))
                            replaced = True
                        else:
                            new_cands.append(c)
                    if not replaced:
                        new_cands.append(copy.deepcopy(before_cand))
                    st["shadow_candidates"] = new_cands[-60:]

            # Cursor rollback rule (G4a vs G4b):
            # Restore `cursors_before` ONLY when:
            # (1) zero conflicts & every operation in the batch is rolled back,
            # (2) no newer non-rolled-back batch exists after this batch, AND
            # (3) live cursors have not advanced beyond this batch's `cursors_after`.
            all_op_ids = {str(o.get("op_id") or "") for o in ops if isinstance(o, dict) and o.get("op_id")}
            all_reversed = all_op_ids.issubset(already_done) and len(conflicts) == 0
            newer_active_batches = any(
                isinstance(b, dict) and str(b.get("status") or "applied") != "rolled_back"
                for b in batches[target_idx + 1:]
            )
            c_before = batch.get("cursors_before") if isinstance(batch.get("cursors_before"), dict) else {}
            c_after = batch.get("cursors_after") if isinstance(batch.get("cursors_after"), dict) else {}
            cursors_advanced = any(
                int(st["cursors"].get(k) or 0) > int(c_after.get(k) or 0)
                for k in _MAINTENANCE_CURSOR_KEYS
            )

            cursors_restored = False
            cursors_preserved_reason = ""
            if not all_reversed:
                cursors_preserved_reason = "conflicts_present"
            elif newer_active_batches:
                cursors_preserved_reason = "newer_batches_exist"
            elif cursors_advanced:
                cursors_preserved_reason = "cursors_advanced_after_batch"
            else:
                for k in _MAINTENANCE_CURSOR_KEYS:
                    if k in c_before:
                        st["cursors"][k] = int(c_before[k] or 0)
                batch_sids = set(str(x) for x in (batch.get("source_event_ids") or ()) if x)
                if batch_sids:
                    st["processed_event_ids"] = [
                        x for x in st["processed_event_ids"] if str(x) not in batch_sids
                    ]
                cursors_restored = True

            if all_reversed:
                new_status = "rolled_back"
                mode = "full" if cursors_restored else "full_monotonic_cursors"
            elif already_done:
                new_status = "partially_rolled_back"
                mode = "partial"
            else:
                new_status = "partially_rolled_back" if conflicts else str(batch.get("status") or "applied")
                mode = "partial"

            now_ts = float(self.life.clock())
            tree_head_after_rb = self._tree_head_sha()
            batch["status"] = new_status
            batch["rolled_back_op_ids"] = sorted(already_done)
            history = list(batch.get("rollback_history") or ())
            history.append({
                "time": now_ts,
                "authority": "owner",
                "force": bool(force),
                "mode": mode,
                "rolled_back_count": len(rolled_back_ops),
                "conflict_count": len(conflicts),
                "cursors_restored": cursors_restored,
                **({"cursors_preserved_reason": cursors_preserved_reason} if cursors_preserved_reason else {}),
                "tree_head_after": tree_head_after_rb,
            })
            batch["rollback_history"] = history[-16:]
            self._upsert_batch_and_verify_unlocked(st, batch)

        self._record_maintenance_ledger(
            chat=chat,
            skill="builtin.rollback_consolidation_batch",
            status="completed" if not conflicts else "handled",
            outcome=(
                f"rollback {clean_id}: status={new_status} mode={mode} "
                f"reversed={len(rolled_back_ops)} conflicts={len(conflicts)} "
                f"cursors_restored={cursors_restored}"
            ),
            source_event_seqs=list(batch.get("source_event_seqs") or ()) or None,
            branch="consolidation_rollback",
        )
        return {
            "ok": True,
            "status": new_status,
            "already_rolled_back": False,
            "mode": mode,
            "batch_id": clean_id,
            "rolled_back_ops": rolled_back_ops,
            "conflicts": conflicts,
            "cursors_restored": cursors_restored,
            **({"cursors_preserved_reason": cursors_preserved_reason} if cursors_preserved_reason else {}),
            "tree_head_after": tree_head_after_rb,
        }

    # ── Phase 3: 1-Shot Reversible Solidification, Counterexample Splitting,
    #    Contested Drift vs Ambiguity, Bounded Pruning, & Zero-Context Blank Maintenance ──

    def _bump_evolution_stat(self, key: str, delta: int = 1) -> None:
        if not key or delta == 0:
            return
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            stats = dict(st.get("evolution_stats") or _default_evolution_stats())
            stats[key] = int(stats.get(key) or 0) + int(delta)
            st["evolution_stats"] = stats
            self._write_state_unlocked(st)

    @staticmethod
    def _action_outcome_failed(action_outcome: dict[str, Any] | None) -> bool:
        if not isinstance(action_outcome, dict):
            return False
        if action_outcome.get("ok") is False or action_outcome.get("done") is False or action_outcome.get("all_done") is False:
            return True
        end = str(action_outcome.get("end") or "").strip().lower()
        if end in ("failed", "refused", "cancelled", "unknown", "error"):
            return True
        status = str(action_outcome.get("status") or "").strip().lower()
        if status in ("failed", "refused", "cancelled", "unachieved", "pending", "error"):
            return True
        return False

    def _discover_modulated_selectors(self) -> list[dict[str, Any]]:
        """Discover enabled soft `selection == 'modulated'` selectors under `dispatch`,
        prioritizing `paced_own` (budget-gated autonomous competition) ahead of custom
        modulated selectors and `cognitive_branches` (0-cost posture/probes)."""
        found: list[tuple[int, int, float, str, dict[str, Any]]] = []
        for node in (self.life.tree.data.get("nodes") or ()):
            if not isinstance(node, dict) or not node.get("enabled", True):
                continue
            if node.get("invariant") == "hard":
                continue
            if str(node.get("kind") or "") != "selector":
                continue
            if str(node.get("selection") or "ordered").strip().lower() != "modulated":
                continue
            nname = str(node.get("name") or "").strip()
            if not nname:
                continue
            path = self.life.tree.path_of(nname)
            if "dispatch" not in path:
                continue
            found.append((
                modulated_selector_priority(nname),
                len(path),
                float(node.get("order") or 100.0),
                nname,
                node,
            ))
        found.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        return [item[4] for item in found]

    def _resolve_modulated_selector(
        self,
        preferred: str | None = None,
        *,
        for_wake: bool = False,
    ) -> str:
        """Resolve the target `selection == 'modulated'` competition selector dynamically.

        - `preferred` is adopted ONLY if it is an enabled soft `kind == 'selector'` with
          `selection == 'modulated'` inside the `dispatch` subtree.
        - When `paced_own` has been upgraded to `selection == 'modulated'` (Slice B), `paced_own`
          is preferred over `cognitive_branches` so grown autonomous wake branches inherit the
          `proactive_mode == 'on' & pace_ok` budget gate and learned silence filters.
        - Returns `""` when zero enabled `modulated` selectors exist in `dispatch` so callers
          reject pure `world.idle` branches cleanly instead of dropping dead nodes into `awake_own`."""
        mod_sels = self._discover_modulated_selectors()
        mod_names = {str(s.get("name") or "") for s in mod_sels}
        pref = str(preferred or "").strip()
        if pref and pref not in ("modulated", "auto", "auto_modulated"):
            if for_wake and pref == "cognitive_branches" and "paced_own" in mod_names:
                return "paced_own"
            if pref in mod_names:
                return pref
        if mod_sels:
            return str(mod_sels[0]["name"])
        return ""

    def _is_modulated_selector_parent(self, parent_name: str) -> bool:
        path = self.life.tree.path_of(parent_name) if parent_name else []
        for anc_name in path:
            anc = self.life.tree.node(anc_name)
            if (
                isinstance(anc, dict)
                and anc.get("invariant") != "hard"
                and str(anc.get("kind") or "") == "selector"
                and str(anc.get("selection") or "ordered").strip().lower() == "modulated"
            ):
                return True
        return False

    def _mount_requires_preemption_sentinels(
        self,
        parent_name: str,
        clean_do: dict[str, Any],
        *,
        order: float | None = None,
    ) -> bool:
        """Determine by mount topology whether Gate 4 preemption sentinels must run.

        - `context_assembly` (`inject`) never preempts `dispatch` -> False.
        - A `wake` branch inside a post-`named` `selection == 'modulated'` selector (`paced_own`
          or `cognitive_branches`) only competes in autonomous slots after direct owner messages
          (`owner_message`), `@mentions` (`named`), and protected system/skill branches -> False.
        - Any 0-LLM `nothing`/`body`/`skill` leaf anywhere in `dispatch`, or any leaf mounted in
          `awake_own` / `dispatch` slots ahead of `paced_own` -> True."""
        if "inject" in clean_do:
            return False
        path = self.life.tree.path_of(parent_name) if parent_name else []
        if "context_assembly" in path:
            return False
        if "safety" in path:
            return True
        if "dispatch" in path:
            named_node = self.life.tree.node("named")
            named_order = float(named_node.get("order") or 500.0) if isinstance(named_node, dict) else 500.0
            if self._is_modulated_selector_parent(parent_name):
                top_name = path[2] if len(path) >= 3 else parent_name
                top_node = self.life.tree.node(top_name)
                top_order = float((top_node or {}).get("order") or 650.0)
                if top_order > named_order and set(clean_do.keys()) <= {"wake", "notify"}:
                    if top_name == "awake_own" and len(path) >= 4:
                        awake_child = self.life.tree.node(path[3])
                        awake_child_order = float((awake_child or {}).get("order") or 500.0)
                        if awake_child_order < 490.0:
                            return True
                    return False
                return True
            if parent_name == "dispatch" and order is not None and float(order) > named_order and set(clean_do.keys()) <= {"wake", "notify"}:
                awake_node = self.life.tree.node("awake_own")
                awake_order = float(awake_node.get("order") or 700.0) if isinstance(awake_node, dict) else 700.0
                if float(order) > awake_order:
                    return False
            return True
        return True

    def _resolve_solidify_parent_and_before(
        self,
        parent: str | None,
        before: str | None,
        after: str | None,
        order: float | None,
        *,
        for_wake: bool = False,
        for_inject: bool = False,
    ) -> tuple[str, str | None]:
        if for_inject:
            req = str(parent or "").strip()
            if req and req != "context_assembly":
                pnode = self.life.tree.node(req)
                if (
                    isinstance(pnode, dict)
                    and pnode.get("invariant") != "hard"
                    and str(pnode.get("kind") or "") in ("selector", "sequence", "parallel")
                    and "context_assembly" in self.life.tree.path_of(req)
                ):
                    return req, before
            if req == "context_assembly":
                return "context_assembly", before
            # Never mount Plane-2 `inject` leaves inside `dispatch` (where returning SUCCESS
            # would short-circuit event dispatch and drop downstream wake branches).
            return "context_assembly", None
        eff_parent = str(parent or "awake_own").strip() or "awake_own"
        if eff_parent == "reflex_branches" and self.life.tree.node("reflex_branches") is None:
            eff_parent = "awake_own"
        elif (
            eff_parent in ("modulated", "auto_modulated")
            or (eff_parent == "cognitive_branches" and (for_wake or self.life.tree.node("cognitive_branches") is None))
            or (eff_parent == "paced_own" and self.life.tree.node("paced_own") is None)
        ):
            eff_parent = self._resolve_modulated_selector(eff_parent, for_wake=for_wake)
        eff_before = before
        if eff_parent == "awake_own" and eff_before is None and after is None and order is None:
            for anchor_name in ("unhandled_world", "paced_own"):
                anchor = self.life.tree.node(anchor_name)
                if isinstance(anchor, dict) and anchor.get("parent") == "awake_own":
                    eff_before = anchor_name
                    break
        return eff_parent, eff_before

    @staticmethod
    def _is_generic_about(about: str, node_name: str = "") -> bool:
        clean = str(about or "").strip()
        if not clean:
            return True
        if node_name and clean == node_name:
            return True
        low = clean.lower()
        return low.startswith("maintained ") or low.startswith("blank-maintained")

    def _check_dispatch_reachability(
        self,
        *,
        node_name: str,
        checked_when: dict[str, Any],
        clean_do: dict[str, Any],
        parent: str,
        before: str | None,
        after: str | None,
        order: float | None,
        about: str,
        tags: list[str],
        decorator: dict[str, Any] | None,
        authority: str,
        skills_map: dict[str, Any],
        positive_examples: list[dict[str, Any]],
        now: float,
    ) -> tuple[bool, str]:
        """Tree-level dispatch reachability gate (zero hardcoded node names).

        Simulates inserting the candidate dispatch leaf into an in-memory clone of the live
        Behavior Tree (`clone_memory`, zero disk/Git/stats side effects) and replays motivating
        positive event views through the real `dispatch` root. Rejects dead leaves that are
        100% shadowed by an earlier selector sibling across all motivating examples."""
        if "inject" in clean_do:
            if "dispatch" in self.life.tree.path_of(parent):
                return False, "inject_leaf_disallowed_under_dispatch"
            return True, "ok"
        if not positive_examples:
            return True, "ok"
        if "dispatch" not in self.life.tree.path_of(parent):
            return True, "ok"
        clone_fn = getattr(self.life.tree, "clone_memory", None)
        if not callable(clone_fn):
            return True, "ok"
        probe_tree = clone_fn()
        try:
            probe_tree.add(
                node_name,
                checked_when,
                clean_do,
                parent=parent,
                before=before,
                after=after,
                order=order,
                about=about[:200],
                tags=tags or None,
                decorator=decorator,
                authority=authority,
                skills=skills_map,
            )
        except ValueError as exc:
            return False, str(exc)

        is_mod_parent = self._is_modulated_selector_parent(parent)
        shadow_winner = ""
        for raw_pv in positive_examples:
            pv = normalize_event_view(raw_pv, now=now)
            res = probe_tree.tick(pv, root_name="dispatch", record_use=False)
            winners = [
                str(item.get("node") or "")
                for item in (res.taken or ())
                if isinstance(item, dict) and item.get("node")
            ]
            if node_name in winners:
                return True, "ok"
            if is_mod_parent and any(
                parent in (item.get("path") or ())
                for item in (res.taken or ())
                if isinstance(item, dict)
            ):
                return True, "ok"
            if not shadow_winner and winners:
                shadow_winner = winners[0]
        if shadow_winner:
            return False, f"unreachable_shadowed_by:{shadow_winner}"
        return False, "unreachable_in_tree"

    def solidify_one_shot(
        self,
        *,
        node_name: str,
        when: dict[str, Any],
        do: dict[str, Any],
        about: str,
        parent: str = "awake_own",
        before: str | None = None,
        after: str | None = None,
        order: float | None = None,
        tags: tuple[str, ...] | list[str] = (),
        decorator: dict[str, Any] | None = None,
        effects: list[str] | tuple[str, ...] | set[str] | str | None = None,
        action_settled: bool = True,
        action_outcome: dict[str, Any] | None = None,
        positive_examples: list[dict[str, Any]] | None = None,
        negative_examples: list[dict[str, Any]] | None = None,
        authority: str = "own",
        require_generalizable: bool = True,
        require_specific: bool = True,
        chat: str = MAIN,
    ) -> SolidifyResult:
        """Solidify a single verified reversible insight directly into an active BT leaf
        (threshold = 1, zero N-trial gate), strictly enforcing:
          - Objective `action_settled` success check (failed/refused actions skip solidification).
          - Gate 0 hard prohibition on irreversible effects (`irreversible`, `delete`, `pay`, `publish`, etc.).
          - Generality & specificity predicate gates (no UUID/timestamp/path or catch-all predicates).
          - Optional replay dry-run against positive & negative example views.
          - Native Git Invariant Gate + atomic commit via `Tree.add`."""
        clean_name = sanitize_node_name(node_name)
        skill_name = ""
        if isinstance(do, dict) and isinstance(do.get("skill"), str):
            skill_name = str(do["skill"]).strip()
        elif isinstance(do, dict) and str(do.get("type") or "").strip().lower() == "skill" and isinstance(do.get("skill"), str):
            skill_name = str(do["skill"]).strip()

        if not action_settled or self._action_outcome_failed(action_outcome):
            return SolidifyResult(
                ok=False,
                node_name=clean_name,
                skill_name=skill_name,
                reason="action_not_settled_or_failed: solidification only allowed after objective action success",
            )

        if skill_name and authority == "own" and skill_name.startswith("builtin."):
            return SolidifyResult(
                ok=False,
                node_name=clean_name,
                skill_name=skill_name,
                reason=f"builtin_lifecycle_skill_rejected: {skill_name}",
            )

        skills_map = {s["name"]: s for s in self.life.learning.skills()} if hasattr(self.life, "learning") else {}
        skill_row = skills_map.get(skill_name) if skill_name else None
        if skill_row is not None and (skill_row.get("archived") or not is_executable_skill_row(skill_row)):
            return SolidifyResult(
                ok=False,
                node_name=clean_name,
                skill_name=skill_name,
                reason=f"non_executable_or_archived_skill: {skill_name}",
            )

        # Gate 0: Irreversible-action safety law — NEVER 1-shot solidify irreversible effects.
        is_irrev, blocked_effects = check_irreversible_effects(do, effects=effects, skill_row=skill_row)
        if is_irrev:
            return SolidifyResult(
                ok=False,
                node_name=clean_name,
                skill_name=skill_name,
                reason=(
                    "irreversible actions cannot be 1-shot solidified into 0-LLM reflexes "
                    f"(blocked effects: {', '.join(blocked_effects)})"
                ),
            )

        try:
            checked_when = check_condition(when)
        except ValueError as exc:
            return SolidifyResult(
                ok=False,
                node_name=clean_name,
                skill_name=skill_name,
                reason=f"invalid_when: {exc}",
            )

        if require_generalizable and not validate_generalizable_predicate(checked_when):
            return SolidifyResult(
                ok=False,
                node_name=clean_name,
                skill_name=skill_name,
                reason="predicate_failed_generality_gate",
            )
        if require_specific and not has_specific_constraint(checked_when):
            return SolidifyResult(
                ok=False,
                node_name=clean_name,
                skill_name=skill_name,
                reason="predicate_failed_specificity_gate",
            )

        wake_hint = extract_wake_hint(do)
        try:
            clean_do = normalize_do_for_tree(do)
        except ValueError as exc:
            return SolidifyResult(
                ok=False,
                node_name=clean_name,
                skill_name=skill_name,
                reason=f"invalid_do: {exc}",
            )
        if isinstance(clean_do, dict) and isinstance(clean_do.get("skill"), str):
            skill_name = str(clean_do["skill"]).strip()

        is_inject_do = bool(isinstance(clean_do, dict) and "inject" in clean_do)
        eff_parent, eff_before = self._resolve_solidify_parent_and_before(
            parent,
            before,
            after,
            order,
            for_wake=bool(isinstance(clean_do, dict) and "wake" in clean_do),
            for_inject=is_inject_do,
        )
        eff_after = after
        if is_inject_do and eff_parent == "context_assembly" and str(parent or "").strip() not in ("", "context_assembly"):
            eff_after = None
        if not eff_parent:
            if is_world_idle_only_when(checked_when):
                return SolidifyResult(
                    ok=False,
                    node_name=clean_name,
                    skill_name=skill_name,
                    reason="no_enabled_modulated_selector_for_world_idle",
                )
            eff_parent, eff_before = self._resolve_solidify_parent_and_before(
                "awake_own",
                before,
                after,
                order,
                for_wake=False,
            )
        checked_dec = None
        if decorator is not None:
            try:
                checked_dec = normalize_branch_decorator(
                    decorator,
                    modulated=self._is_modulated_selector_parent(eff_parent),
                )
            except ValueError as exc:
                return SolidifyResult(
                    ok=False,
                    node_name=clean_name,
                    skill_name=skill_name,
                    reason=f"invalid_decorator: {exc}",
                )

        now = float(self.life.clock())
        effective_negatives: list[dict[str, Any]] = list(negative_examples or ())
        requires_preemption_guard = (
            authority == "own" and self._mount_requires_preemption_sentinels(eff_parent, clean_do, order=order)
        )
        if requires_preemption_guard:
            pos_places: set[str] = set(extract_places_from_condition(checked_when))
            for pv in positive_examples or ():
                if isinstance(pv, dict):
                    ev_obj = pv.get("event") if isinstance(pv.get("event"), dict) else pv
                    pl = str(ev_obj.get("place") or "").strip() if isinstance(ev_obj, dict) else ""
                    if pl:
                        pos_places.add(pl)
            effective_negatives.extend(
                build_negative_sentinel_views(
                    pos_places,
                    now=now,
                    observed_peer_contexts=extract_peer_contexts_from_views(positive_examples or ()),
                )
            )
        if positive_examples or effective_negatives:
            ok_replay, replay_reason = replay_predicate_check(
                checked_when,
                positive_examples=positive_examples or (),
                negative_examples=effective_negatives,
                now=now,
            )
            if not ok_replay:
                return SolidifyResult(
                    ok=False,
                    node_name=clean_name,
                    skill_name=skill_name,
                    reason=f"replay_gate_rejected: {replay_reason}",
                )
        if requires_preemption_guard and predicate_targets_room_handoff(checked_when):
            return SolidifyResult(
                ok=False,
                node_name=clean_name,
                skill_name=skill_name,
                reason="replay_gate_rejected: sentinel-room-handoff-ast: room.handoff preemption disallowed",
            )

        clean_tags = [str(t).strip() for t in (tags or ()) if str(t).strip()]
        eff_about = str(about or "").strip()
        if wake_hint:
            if self._is_generic_about(eff_about, clean_name):
                eff_about = wake_hint
            elif wake_hint not in eff_about:
                eff_about = f"{eff_about} — {wake_hint}"
        if self._is_generic_about(eff_about, clean_name):
            eff_about = summarize_leaf_about(checked_when, clean_do)

        if positive_examples or is_inject_do:
            ok_reach, reach_reason = self._check_dispatch_reachability(
                node_name=clean_name,
                checked_when=checked_when,
                clean_do=clean_do,
                parent=eff_parent,
                before=eff_before,
                after=eff_after,
                order=order,
                about=eff_about,
                tags=clean_tags,
                decorator=checked_dec,
                authority=authority,
                skills_map=skills_map,
                positive_examples=positive_examples or [],
                now=now,
            )
            if not ok_reach:
                return SolidifyResult(
                    ok=False,
                    node_name=clean_name,
                    skill_name=skill_name,
                    reason=reach_reason,
                )
        try:
            self.life.tree.add(
                clean_name,
                checked_when,
                clean_do,
                parent=eff_parent,
                before=eff_before,
                after=eff_after,
                order=order,
                about=eff_about[:200],
                tags=clean_tags or None,
                decorator=checked_dec,
                authority=authority,
                skills=skills_map,
                origin={
                    "by": "agent" if authority == "own" else authority,
                    "solidified": "one_shot",
                    "at": float(self.life.clock()),
                },
            )
        except ValueError as exc:
            return SolidifyResult(
                ok=False,
                node_name=clean_name,
                skill_name=skill_name,
                reason=str(exc),
            )

        sha = self._tree_head_sha()
        self._bump_evolution_stat("oneshot_solidified", 1)
        self._record_maintenance_ledger(
            chat=chat,
            skill="builtin.evolve_tree",
            status="completed",
            outcome=f"solidified 1-shot leaf {clean_name!r} under {eff_parent} at {sha[:8]}",
            branch="tree_evolution",
        )
        return SolidifyResult(
            ok=True,
            node_name=clean_name,
            commit_sha=sha,
            skill_name=skill_name,
            reason="solidified and verified",
        )

    # ── Contested Leaves Persistence (outside Git in maintenance-state.json) ──

    def _mark_contested(self, leaf_name: str, *, now: float) -> None:
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            contested = dict(st.get("contested_leaves") or {})
            contested[str(leaf_name)] = {
                "marked_at": float(now),
                "resolutions": [],
                "status": "contested",
            }
            st["contested_leaves"] = contested
            self._write_state_unlocked(st)

    def _clear_contested(self, leaf_name: str) -> None:
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            contested = dict(st.get("contested_leaves") or {})
            if str(leaf_name) in contested:
                contested.pop(str(leaf_name), None)
                st["contested_leaves"] = contested
                self._write_state_unlocked(st)

    def is_contested(self, leaf_name: str) -> bool:
        st = self._state_readonly()
        contested = st.get("contested_leaves") if isinstance(st.get("contested_leaves"), dict) else {}
        entry = contested.get(str(leaf_name))
        return isinstance(entry, dict) and entry.get("status") in ("contested", "semantic_ambiguity")

    @staticmethod
    def _is_acp_model(chat_model: Any) -> bool:
        return (
            getattr(chat_model, "backend", None) == "acp"
            or getattr(chat_model, "provider", None) == "acp"
        )

    def _invoke_blank_model(
        self,
        request: dict[str, Any],
        *,
        blank_runner=None,
        llm_fn=None,
    ) -> str:
        """Invoke the unified model with Behavior Tree-assembled maintenance context."""
        sys_prompt = str(request.get("system_prompt") or "")
        user_prompt = str(request.get("prompt") or "")
        runner = (
            blank_runner
            if blank_runner is not None
            else (
                llm_fn
                if llm_fn is not None
                else (getattr(self.life, "blank_llm_fn", None) or getattr(self.life, "llm_fn", None))
            )
        )
        if callable(runner):
            try:
                call_mode = "request"
                try:
                    sig = inspect.signature(runner)
                    params = [
                        p for p in sig.parameters.values()
                        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                    ]
                    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
                    if (
                        not has_varargs
                        and len(params) >= 2
                        and params[0].name not in ("req", "request", "payload", "messages")
                    ):
                        call_mode = "pair"
                except (TypeError, ValueError):
                    call_mode = "request"
                if call_mode == "pair":
                    reply = runner(sys_prompt, user_prompt)
                else:
                    reply = runner(request)
                reply = getattr(reply, "text", reply)
                if isinstance(reply, dict):
                    reply = reply.get("text") or reply.get("content") or ""
                return str(reply or "")
            except Exception as exc:
                _LOG.debug("evolution runner callback failed: %s", exc)
                return ""
        chat_model = None
        owned_handle = False
        model_factory = getattr(self.life, "model_factory", None) or getattr(self.life, "model", None)

        review_model_attr = getattr(self.life, "review_model", None)
        if review_model_attr is not None:
            is_model_obj = any(
                callable(getattr(review_model_attr, m, None))
                for m in ("ask", "chat", "complete")
            )
            if is_model_obj:
                chat_model = review_model_attr
                owned_handle = False
            elif callable(review_model_attr):
                try:
                    chat_model = review_model_attr()
                    owned_handle = True
                except Exception:
                    chat_model = None
                    owned_handle = False

        if chat_model is None and callable(model_factory):
            review_entry = ""
            try:
                review_entry = str(self.identity.effective().get("learning.review_model") or "").strip()
            except Exception:
                review_entry = ""
            if review_entry:
                try:
                    cand = model_factory(review_entry)
                    if cand is not None and not self._is_acp_model(cand):
                        chat_model = cand
                        owned_handle = True
                except Exception:
                    chat_model = None
                    owned_handle = False

        if chat_model is None and callable(model_factory):
            if getattr(self.life, "model_factory", None) is not None and callable(getattr(self.life, "_model", None)):
                try:
                    chat_model = self.life._model(MAIN)
                    owned_handle = False
                except Exception:
                    chat_model = None
            if chat_model is None:
                accepts_arg = True
                try:
                    mf_sig = inspect.signature(model_factory)
                    mf_pos = [
                        p for p in mf_sig.parameters.values()
                        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                    ]
                    mf_var = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in mf_sig.parameters.values())
                    accepts_arg = bool(mf_pos or mf_var)
                except (TypeError, ValueError):
                    accepts_arg = True
                try:
                    chat_model = model_factory("blank_evolution") if accepts_arg else model_factory()
                    owned_handle = True
                except Exception:
                    chat_model = None
                    owned_handle = False

        if chat_model is None:
            return ""
        if self._is_acp_model(chat_model):
            try:
                agent_name = str(getattr(chat_model, "agent", None) or "").strip()
                if agent_name.startswith("acp:"):
                    from harness.sdk import first as sdk_first

                    blank_hook = sdk_first("blank_complete")
                    if callable(blank_hook):
                        acp_cfg = {
                            "backend": "acp",
                            "agent": agent_name,
                            "model": getattr(chat_model, "model", None),
                            "reasoning_effort": getattr(chat_model, "reasoning_effort", None),
                        }
                        timeout = float(request.get("timeout") or 90.0)
                        reply = blank_hook(
                            acp_cfg,
                            system_prompt=sys_prompt,
                            prompt=user_prompt,
                            timeout=timeout,
                        )
                        if isinstance(reply, str) and reply.strip():
                            return reply.strip()
            except Exception as exc:
                _LOG.debug("ACP completion for evolution failed: %s", exc)
            finally:
                if owned_handle and hasattr(chat_model, "close") and callable(chat_model.close):
                    try:
                        chat_model.close()
                    except Exception:
                        pass
            return ""
        try:
            messages = [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_prompt},
            ]
            if hasattr(chat_model, "ask") and callable(chat_model.ask):
                reply = chat_model.ask(messages)
            elif hasattr(chat_model, "chat") and callable(chat_model.chat):
                reply = chat_model.chat(messages)
            elif hasattr(chat_model, "complete") and callable(chat_model.complete):
                try:
                    sig_params = list(inspect.signature(chat_model.complete).parameters.values())
                    pos_params = [
                        p for p in sig_params
                        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                    ]
                    if len(pos_params) >= 2 and pos_params[0].name == "system":
                        res = chat_model.complete(sys_prompt, [{"role": "user", "content": user_prompt}])
                    else:
                        res = chat_model.complete(messages)
                except (TypeError, ValueError):
                    res = chat_model.complete(messages)
                reply = getattr(res, "text", res)
            elif callable(chat_model):
                reply = chat_model(messages)
            else:
                reply = ""
            if isinstance(reply, dict):
                reply = reply.get("text") or reply.get("content") or ""
            return str(reply or "")
        except Exception:
            return ""
        finally:
            if owned_handle and hasattr(chat_model, "close") and callable(chat_model.close):
                try:
                    chat_model.close()
                except Exception:
                    pass

    def split_on_counterexample(
        self,
        *,
        leaf_name: str,
        positive_event: dict[str, Any],
        counterexample_event: dict[str, Any],
        exception_do: dict[str, Any] | None = None,
        discriminating_when: dict[str, Any] | None = None,
        use_blank_wake: bool = False,
        blank_runner=None,
        llm_fn=None,
        wrapper_name: str | None = None,
        exception_node_name: str | None = None,
        authority: str = "own",
        chat: str = MAIN,
    ) -> SplitResult:
        """Split a misfiring soft leaf in-place via `Tree.wrap` into a `selector` holding
        `[exception(P ∧ D), original(P)]` and commit atomically to Git.

        - Refuses hard-invariant nodes and owner-authored nodes (when `authority == 'own'`).
        - Rejects non-generalizable predicates (IDs, timestamps, UUIDs, SHAs, absolute paths).
        - If positive and counterexample events are inseparable in generalizable predicate space,
          demotes the soft leaf (disables it so events route back to wake) and marks it `contested`
          in `maintenance-state.json` (strictly outside Git)."""
        original = self.life.tree.node(leaf_name)
        if original is None:
            return SplitResult(
                ok=False,
                wrapper_name="",
                exception_node_name="",
                original_node_name=leaf_name,
                reason=f"leaf {leaf_name!r} not found",
            )
        if original.get("invariant") == "hard":
            return SplitResult(
                ok=False,
                wrapper_name="",
                exception_node_name="",
                original_node_name=leaf_name,
                reason=f"cannot split hard node {leaf_name!r}",
            )
        if authority == "own" and (original.get("origin") or {}).get("by") == "owner":
            return SplitResult(
                ok=False,
                wrapper_name="",
                exception_node_name="",
                original_node_name=leaf_name,
                reason=f"cannot split owner-authored node {leaf_name!r}",
            )

        now = float(self.life.clock())
        blank_used = False
        pred_d: dict[str, Any] | None = None

        if discriminating_when is not None:
            if not validate_generalizable_predicate(discriminating_when):
                return SplitResult(
                    ok=False,
                    wrapper_name="",
                    exception_node_name="",
                    original_node_name=leaf_name,
                    discriminating_when=discriminating_when,
                    reason="non_generalizable_predicate_rejected",
                )
            try:
                pred_d = check_condition(discriminating_when)
            except ValueError as exc:
                return SplitResult(
                    ok=False,
                    wrapper_name="",
                    exception_node_name="",
                    original_node_name=leaf_name,
                    discriminating_when=discriminating_when,
                    reason=f"invalid_discriminating_when: {exc}",
                )
        elif use_blank_wake or blank_runner is not None or llm_fn is not None:
            blank_used = True
            task_prompt = build_split_counterexample_prompt(original, positive_event, counterexample_event)
            evo_event = {
                "kind": "evolution.split_counterexample",
                "scope": "internal",
                "place": "self",
                "own": False,
                "provenance": "evolution",
                "data": {"task_prompt": task_prompt},
            }
            evo_ctx = self.life.assemble_context(
                MAINTENANCE,
                {"name": "evolution.split_counterexample", "verb": "evolution.split_counterexample"},
                event=evo_event,
                job_kind="maintenance",
            )
            bt_extra = "\n\n".join(
                str(p) for p in (
                    *(evo_ctx.get("provider_blocks") or ()),
                    evo_ctx.get("bt_rendered") or "",
                )
                if str(p).strip()
            )
            rendered_prompt = f"{task_prompt}\n\n{bt_extra}" if bt_extra else task_prompt
            req = {
                "event": evo_event,
                "has_cognitive_context": bool(evo_ctx.get("has_cognitive_context", False)),
                "blank_mode": bool(evo_ctx.get("blank_mode", False)),
                "context_nodes": list(evo_ctx.get("nodes") or ()),
                "slices": evo_ctx.get("slices") or [],
                "system_prompt": BLANK_MODEL_SYSTEM_PROMPT,
                "prompt": rendered_prompt,
            }
            reply = self._invoke_blank_model(req, blank_runner=blank_runner, llm_fn=llm_fn)
            parsed = extract_json_object(reply)
            cand_d = parsed.get("discriminating_when") if isinstance(parsed, dict) else None
            if isinstance(cand_d, dict) and validate_generalizable_predicate(cand_d):
                try:
                    pred_d = check_condition(cand_d)
                except ValueError:
                    pred_d = None

        if pred_d is None and discriminating_when is None:
            pred_d = infer_discriminating_predicate(positive_event, counterexample_event)

        if not pred_d:
            # Inseparable counterexample: disable leaf so events fall through to wake & mark contested.
            if original.get("enabled", True):
                try:
                    self.life.tree.enable(leaf_name, False, authority=authority)
                except ValueError:
                    pass
            self._mark_contested(leaf_name, now=now)
            return SplitResult(
                ok=False,
                wrapper_name="",
                exception_node_name="",
                original_node_name=leaf_name,
                reason="inseparable counterexample: demoted leaf to contested wake",
                blank_wake_used=blank_used,
            )

        # Object B plans the split: exception = phi and psi, keep = phi and not psi, replayed so
        # the positive lands only in keep and the counterexample only in exception. The kept leaf
        # is narrowed to keep, so the counterexample region really leaves the zero-model set and
        # the tree is right whatever order the two leaves sit in.
        plan = plan_counterexample_split(
            original, positive_event, counterexample_event, discriminating_when=pred_d
        )
        if not plan.ok or not isinstance(plan.exception_when, dict) or not isinstance(plan.keep_when, dict):
            return SplitResult(
                ok=False,
                wrapper_name="",
                exception_node_name="",
                original_node_name=leaf_name,
                discriminating_when=pred_d,
                reason=f"split plan rejected: {plan.reason}",
                blank_wake_used=blank_used,
            )
        combined_when: dict[str, Any] = copy.deepcopy(plan.exception_when)
        keep_when: dict[str, Any] = copy.deepcopy(plan.keep_when)

        ok_replay, replay_reason = replay_predicate_check(
            combined_when,
            positive_examples=[counterexample_event],
            negative_examples=[positive_event],
            now=now,
        )
        if not ok_replay:
            return SplitResult(
                ok=False,
                wrapper_name="",
                exception_node_name="",
                original_node_name=leaf_name,
                discriminating_when=pred_d,
                reason=f"replay gate rejected split: {replay_reason}",
                blank_wake_used=blank_used,
            )

        base_w = sanitize_node_name(wrapper_name or f"{leaf_name[:56]}_split")
        w_name = base_w
        suffix = 2
        while self.life.tree.node(w_name) is not None:
            w_name = f"{base_w[:56]}_{suffix}"
            suffix += 1

        base_ex = sanitize_node_name(exception_node_name or f"{leaf_name[:52]}_exception")
        ex_name = base_ex
        suffix = 2
        while self.life.tree.node(ex_name) is not None or ex_name == w_name:
            ex_name = f"{base_ex[:52]}_{suffix}"
            suffix += 1

        try:
            ex_do = (
                normalize_do_for_tree(exception_do)
                if exception_do is not None
                else {"wake": {"whose": "own", "mode": "wake"}}
            )
        except ValueError as exc:
            return SplitResult(
                ok=False,
                wrapper_name=w_name,
                exception_node_name=ex_name,
                original_node_name=leaf_name,
                discriminating_when=pred_d,
                reason=f"invalid_exception_do: {exc}",
                blank_wake_used=blank_used,
            )

        orig_tags = list(original.get("tags") or ())
        ex_tags = sorted({*(str(t) for t in orig_tags if str(t).strip()), "counterexample_split"})
        skills_map = {s["name"]: s for s in self.life.learning.skills()} if hasattr(self.life, "learning") else {}
        node_origin = {"by": "agent" if authority == "own" else authority, "split_from": leaf_name}

        try:
            with self.life.tree.batch(
                f"split: wrap {leaf_name} with {ex_name} on counterexample",
                author=authority,
            ):
                self.life.tree.wrap(
                    leaf_name,
                    w_name,
                    kind="selector",
                    when={"always": True},
                    about=f"Counterexample split subtree for {leaf_name}",
                    authority=authority,
                    origin=node_origin,
                )
                self.life.tree.add(
                    ex_name,
                    combined_when,
                    ex_do,
                    parent=w_name,
                    order=10.0,
                    about=f"Exception branch split from {leaf_name}",
                    tags=ex_tags,
                    authority=authority,
                    skills=skills_map,
                    origin=node_origin,
                )
                self.life.tree.edit(leaf_name, when=keep_when, authority=authority)
                if not original.get("enabled", True):
                    self.life.tree.enable(leaf_name, True, authority=authority)
        except ValueError as exc:
            return SplitResult(
                ok=False,
                wrapper_name=w_name,
                exception_node_name=ex_name,
                original_node_name=leaf_name,
                discriminating_when=pred_d,
                reason=str(exc),
                blank_wake_used=blank_used,
            )

        self._clear_contested(leaf_name)
        self._bump_evolution_stat("counterexample_splits", 1)
        sha = self._tree_head_sha()
        self._record_maintenance_ledger(
            chat=chat,
            skill="builtin.evolve_tree",
            status="completed",
            outcome=f"split {leaf_name!r} into {w_name!r} ([{ex_name}, {leaf_name}]) at {sha[:8]}",
            branch="tree_evolution",
        )
        return SplitResult(
            ok=True,
            wrapper_name=w_name,
            exception_node_name=ex_name,
            original_node_name=leaf_name,
            commit_sha=sha,
            discriminating_when=pred_d,
            reason="wrapped and verified",
            blank_wake_used=blank_used,
        )

    def record_contested_resolution(
        self,
        leaf_name: str,
        *,
        resolved_do: dict[str, Any],
        k_shift: int = 2,
        effects: list[str] | tuple[str, ...] | set[str] | str | None = None,
        authority: str = "own",
    ) -> dict[str, Any]:
        """Distinguish whole-cell environment drift (re-solidify in place & restore 0-LLM)
        from irreducible semantic ambiguity (oscillating resolutions -> keep on model wake)."""
        now = float(self.life.clock())
        clean_k = max(2, int(k_shift or 2))

        is_irrev, blocked = check_irreversible_effects(resolved_do, effects=effects)
        if is_irrev:
            return {
                "ok": False,
                "status": "refused",
                "leaf": leaf_name,
                "reason": f"irreversible_effect_rejected: {', '.join(blocked)}",
            }
        try:
            clean_do = normalize_do_for_tree(resolved_do)
        except ValueError as exc:
            return {"ok": False, "status": "refused", "leaf": leaf_name, "reason": str(exc)}

        sig_key = json.dumps(clean_do, sort_keys=True, ensure_ascii=False)
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            contested = dict(st.get("contested_leaves") or {})
            entry = contested.get(str(leaf_name))
            if not isinstance(entry, dict):
                return {"ok": False, "status": "not_contested", "leaf": leaf_name}
            resolutions = list(entry.get("resolutions") or ())
            resolutions.append({"sig": sig_key, "do": clean_do, "ts": now})
            entry["resolutions"] = resolutions[-max(4, clean_k * 2) :]

            if len(resolutions) < clean_k:
                contested[str(leaf_name)] = entry
                st["contested_leaves"] = contested
                self._write_state_unlocked(st)
                return {
                    "ok": True,
                    "status": "observing",
                    "leaf": leaf_name,
                    "samples": len(resolutions),
                }

            tail = resolutions[-clean_k:]
            unique_sigs = {str(item.get("sig") or "") for item in tail}
            if len(unique_sigs) == 1:
                # Whole-cell environment drift -> update leaf in place and restore 0-LLM.
                node = self.life.tree.node(leaf_name)
                if isinstance(node, dict) and node.get("invariant") == "soft":
                    with self.life.tree.batch(
                        f"drift-reset: re-solidify contested leaf {leaf_name}",
                        author=authority,
                    ):
                        self.life.tree.edit(leaf_name, do=clean_do, authority=authority)
                        if not node.get("enabled", True):
                            self.life.tree.enable(leaf_name, True, authority=authority)
                contested.pop(str(leaf_name), None)
                st["contested_leaves"] = contested
                self._write_state_unlocked(st)
                return {
                    "ok": True,
                    "status": "re_solidified_drift",
                    "leaf": leaf_name,
                    "commit_sha": self._tree_head_sha(),
                }

            # Oscillating resolutions -> irreducible semantic ambiguity; keep on wake.
            entry["status"] = "semantic_ambiguity"
            contested[str(leaf_name)] = entry
            st["contested_leaves"] = contested
            self._write_state_unlocked(st)
            node = self.life.tree.node(leaf_name)
            if isinstance(node, dict) and node.get("invariant") == "soft" and node.get("enabled", True):
                try:
                    self.life.tree.enable(leaf_name, False, authority=authority)
                except ValueError:
                    pass
            return {
                "ok": True,
                "status": "semantic_ambiguity_kept_on_wake",
                "leaf": leaf_name,
            }

    @staticmethod
    def _is_prunable_soft_leaf(node: dict[str, Any], *, target_parents: set[str] | None = None) -> bool:
        if not isinstance(node, dict):
            return False
        name = str(node.get("name") or "")
        if not name or name == "root" or name in T_MIN_HARD_NODES or name in SEED_NODE_NAMES:
            return False
        if node.get("invariant") != "soft" or node.get("kind") != "leaf":
            return False
        if (node.get("origin") or {}).get("by") == "owner":
            return False
        if target_parents is not None and str(node.get("parent") or "") not in target_parents:
            return False
        return True

    def prune_and_merge(
        self,
        *,
        weak_weight_threshold: float = 0.35,
        merge_redundant_siblings: bool = True,
        target_parents: tuple[str, ...] | list[str] | None = None,
        authority: str = "own",
        chat: str = MAIN,
    ) -> dict[str, Any]:
        """Keep Behavior Tree complexity bounded under open-world drift:
          1. Prune decayed soft leaves whose `tree.dynamics` `slow_weight < weak_weight_threshold`.
             NEVER touches `hard` nodes, `SEED_NODE_NAMES`, or owner-authored nodes.
          2. Merge redundant active soft sibling leaves under the same parent with identical `do`."""
        now = float(self.life.clock())
        allowed_parents = {str(p) for p in target_parents if str(p)} if target_parents else None
        pruned: list[str] = []
        merged_groups: list[dict[str, Any]] = []

        dynamics = getattr(self.life.tree, "dynamics", None)
        if dynamics is not None:
            candidates_to_prune: list[str] = []
            for node in list(self.life.tree.data.get("nodes") or ()):
                if not self._is_prunable_soft_leaf(node, target_parents=allowed_parents):
                    continue
                nname = str(node["name"])
                st = dynamics.state_of(nname)
                if st is not None:
                    cur_w = (
                        float(dynamics.current_weight(nname, now=now))
                        if callable(getattr(dynamics, "current_weight", None))
                        else float(st.slow_weight)
                    )
                    if cur_w < float(weak_weight_threshold):
                        candidates_to_prune.append(nname)
            if candidates_to_prune:
                with self.life.tree.batch(
                    f"prune: {len(candidates_to_prune)} weak soft leaf(s)",
                    author=authority,
                ):
                    for nname in candidates_to_prune:
                        if self.life.tree.node(nname) is not None:
                            self.life.tree.remove(nname, authority=authority)
                            pruned.append(nname)
                for nname in pruned:
                    self._clear_contested(nname)

        if merge_redundant_siblings:
            groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for node in list(self.life.tree.data.get("nodes") or ()):
                if not self._is_prunable_soft_leaf(node, target_parents=allowed_parents):
                    continue
                if not node.get("enabled", True):
                    continue
                if str(node.get("stage") or "active").strip().lower() != "active":
                    continue
                if node.get("decorator"):
                    continue
                when = node.get("when")
                do = node.get("do")
                if not isinstance(when, dict) or not when or when == {"always": True} or not isinstance(do, dict):
                    continue
                parent = str(node.get("parent") or "")
                if "wake" in do or self._is_modulated_selector_parent(parent):
                    # Preserve differentiated exploration branches under modulated selectors.
                    do_key = json.dumps(
                        {
                            "do": do,
                            "about": str(node.get("about") or ""),
                            "tags": sorted(str(t) for t in (node.get("tags") or ()) if str(t).strip()),
                        },
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                else:
                    do_key = json.dumps(do, sort_keys=True, ensure_ascii=False)
                groups.setdefault((parent, do_key), []).append(node)

            merge_plans: list[tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], list[str], str]] = []
            for (parent, _do_key), siblings in groups.items():
                if len(siblings) < 2:
                    continue
                siblings.sort(key=lambda x: (float(x.get("order") or 100.0), str(x.get("name") or "")))
                keeper = siblings[0]
                others = siblings[1:]
                combined_branches: list[dict[str, Any]] = []
                seen_branch_keys: set[str] = set()
                for sib in siblings:
                    w = sib.get("when") or {}
                    sub_items = w["any"] if (isinstance(w, dict) and list(w.keys()) == ["any"] and isinstance(w["any"], list)) else [w]
                    for item in sub_items:
                        bkey = json.dumps(item, sort_keys=True, ensure_ascii=False)
                        if bkey not in seen_branch_keys:
                            seen_branch_keys.add(bkey)
                            combined_branches.append(copy.deepcopy(item))
                merged_when: dict[str, Any] = (
                    combined_branches[0] if len(combined_branches) == 1 else {"any": combined_branches}
                )
                merged_tags = sorted({
                    str(t).strip()
                    for sib in siblings
                    for t in (sib.get("tags") or ())
                    if str(t).strip()
                })
                merge_plans.append((keeper, others, merged_when, merged_tags, parent))

            if merge_plans:
                with self.life.tree.batch(
                    f"merge: combine {len(merge_plans)} redundant soft sibling group(s)",
                    author=authority,
                ):
                    for keeper, others, merged_when, merged_tags, parent in merge_plans:
                        kname = str(keeper["name"])
                        self.life.tree.edit(
                            kname,
                            when=merged_when,
                            tags=merged_tags or None,
                            about=f"Merged {1 + len(others)} identical-action leaves into {kname}",
                            authority=authority,
                        )
                        removed_names: list[str] = []
                        for other in others:
                            oname = str(other["name"])
                            if self.life.tree.node(oname) is not None:
                                self.life.tree.remove(oname, authority=authority)
                                removed_names.append(oname)
                        merged_groups.append({
                            "keeper": kname,
                            "removed": removed_names,
                            "parent": parent,
                        })

        if pruned:
            self._bump_evolution_stat("pruned_nodes", len(pruned))
        if merged_groups:
            self._bump_evolution_stat("merged_groups", len(merged_groups))
        if pruned or merged_groups:
            self._record_maintenance_ledger(
                chat=chat,
                skill="builtin.evolve_tree",
                status="completed",
                outcome=f"prune_and_merge: pruned={len(pruned)} merged_groups={len(merged_groups)}",
                branch="tree_evolution",
            )
        return {
            "pruned_nodes": pruned,
            "merged_groups": merged_groups,
            "node_count": len(self.life.tree.data.get("nodes") or ()),
            "ts": now,
        }

    def record_settled_episode(
        self,
        *,
        chat: str = MAIN,
        branch: str = "",
        trigger_event: dict[str, Any] | None = None,
        verbs: list[str] | tuple[str, ...] = (),
        was_silent: bool = False,
        has_substantive_work: bool = False,
        context_nodes: list[str] | tuple[str, ...] = (),
        precursor_nodes: list[str] | tuple[str, ...] = (),
        crowding_cost: float = 0.0,
        status: str = "completed",
        now: float | None = None,
        world_version: int | None = None,
        wake_ts: float | None = None,
        wake_tree: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Persist an objective settled non-maintenance episode for zero-context blank evaluation.
        `world_version` / `wake_ts` mark the world at the wake's dispatch: its consequences are
        exactly `trajectory_since(world_version)` from there on. `wake_tree` is the tree the
        wake faced, persisted so coverability is judged against it even after a restart."""
        clean_status = str(status or "completed").strip().lower()
        if clean_status in ("refused", "cancelled", "interrupted", "pending", "unachieved"):
            return None
        if clean_status in ("error", "failed") and not isinstance(world_version, int):
            return None
        ev = trigger_event if isinstance(trigger_event, dict) else {}
        ev_data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        tkind = str(ev.get("kind") or ev.get("type") or "").strip()
        if not tkind:
            tkind = "turn.settled"
        tplace = str(ev.get("place") or "main").strip() or "main"
        tbranch = str(branch or "").strip()
        entity_hint = str(
            ev_data.get("room")
            or ev_data.get("entity_id")
            or ev_data.get("rule")
            or ev_data.get("severity")
            or ""
        ).strip()[:64]
        trig_sig = f"{tkind}|{tplace}|{entity_hint}|{tbranch}"
        clean_precursors: list[str] = []
        for p in precursor_nodes or ():
            pn = str(p or "").strip()
            if pn and pn != tbranch and pn not in clean_precursors:
                clean_precursors.append(pn)
                if len(clean_precursors) >= 6:
                    break
        clean_crowd = round(max(0.0, min(0.75, float(crowding_cost or 0.0))), 4)
        actions = [str(v).strip() for v in (verbs or ()) if str(v).strip()]
        ts = float(self.life.clock() if now is None else now)
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            ep_id = int(st.get("next_episode_id") or 1)
            row: dict[str, Any] = {
                "episode_id": ep_id,
                "chat": str(chat or MAIN),
                "branch": tbranch,
                "trigger_kind": tkind,
                "trigger_place": tplace,
                "trigger_scope": str(ev.get("scope") or "world").strip() or "world",
                "trigger_provenance": str(ev.get("provenance") or ("own" if ev.get("own") else "world")).strip(),
                "trigger_own": bool(ev.get("own", False)),
                "trigger_signature": trig_sig,
                "trigger_tags": [str(t).strip() for t in (ev_data.get("tags") or ()) if str(t).strip()][:12],
                "trigger_text": str(ev_data.get("text") or "")[:200],
                "trigger_data": {
                    str(k): v
                    for k, v in ev_data.items()
                    if isinstance(v, (str, int, float, bool, list)) and len(str(v)) <= 200
                },
                "verbs": actions[:16],
                "was_silent": bool(was_silent),
                "has_substantive_work": bool(has_substantive_work),
                "context_nodes": [str(n).strip() for n in (context_nodes or ()) if str(n).strip()][:16],
                "precursor_nodes": clean_precursors,
                "crowding_cost": clean_crowd,
                "all_done": True,
                "status": clean_status,
                "ts": ts,
                "world_version": int(world_version) if isinstance(world_version, int) else None,
                "wake_ts": float(wake_ts) if isinstance(wake_ts, (int, float)) else ts,
            }
            eps = list(st.get("settled_episodes") or ())
            eps.append(row)
            # Only completed growth history is expendable. A slow answer can
            # outlive arbitrarily many fast local actions.
            cursor = int(st.get("last_blank_episode_id") or 0)
            st["settled_episodes"] = [
                ep for ep in eps[:-32] if int(ep["episode_id"]) > cursor and not ep.get("blank_done")
            ] + eps[-32:]
            st["next_episode_id"] = ep_id + 1
            if isinstance(world_version, int):
                # Determine external effects before truncating the prompt's action summary.
                self._enqueue_settlement_unlocked(
                    st, row, trigger_event=ev, wake_tree=wake_tree, now=ts,
                    terminal=self._terminal_wake(row, actions),
                )
            self._write_state_unlocked(st)
            return copy.deepcopy(row)

    def record_leaf_positive(self, leaf_name: str, event: dict[str, Any] | None) -> None:
        """Record the latest objective positive event on which a soft leaf succeeded (outside Git)."""
        clean_leaf = str(leaf_name or "").strip()
        if not clean_leaf or not isinstance(event, dict):
            return
        node = self.life.tree.node(clean_leaf)
        if not isinstance(node, dict) or node.get("invariant") != "soft" or clean_leaf in SEED_NODE_NAMES:
            return
        ev_data = event.get("data") if isinstance(event.get("data"), dict) else {}
        compact = {
            "kind": str(event.get("kind") or ""),
            "place": str(event.get("place") or ""),
            "scope": str(event.get("scope") or "world"),
            "own": bool(event.get("own", False)),
            "provenance": str(event.get("provenance") or ("own" if event.get("own") else "world")),
            "data": {
                str(k): v
                for k, v in ev_data.items()
                if isinstance(v, (str, int, float, bool, list)) and len(str(v)) <= 200
            },
        }
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            pos_map = dict(st.get("leaf_positives") or {})
            pos_map[clean_leaf] = compact
            if len(pos_map) > 64:
                for old_k in list(pos_map.keys())[:-64]:
                    pos_map.pop(old_k, None)
            st["leaf_positives"] = pos_map
            self._write_state_unlocked(st)

    def maybe_auto_split_on_counterexample(
        self,
        *,
        leaf_name: str,
        counterexample_event: dict[str, Any] | None,
        chat: str = MAIN,
        cooldown_seconds: float = 60.0,
    ) -> SplitResult | None:
        """Automatically wrap-split a misfiring learned/solidified soft leaf with re-entrancy & cooldown guards."""
        clean_leaf = str(leaf_name or "").strip()
        if not clean_leaf or not isinstance(counterexample_event, dict):
            return None
        node = self.life.tree.node(clean_leaf)
        if (
            not isinstance(node, dict)
            or node.get("invariant") != "soft"
            or clean_leaf in SEED_NODE_NAMES
            or (node.get("origin") or {}).get("by") == "owner"
        ):
            return None
        now = float(self.life.clock())
        with self._lock:
            if clean_leaf in self._splitting_leaves:
                return None
            last_at = float(self._last_split_attempt.get(clean_leaf) or 0.0)
            if last_at > 0.0 and (now - last_at) < max(0.0, float(cooldown_seconds)):
                return None
            self._splitting_leaves.add(clean_leaf)
            self._last_split_attempt[clean_leaf] = now
        try:
            st = self._state_readonly()
            pos_map = st.get("leaf_positives") if isinstance(st.get("leaf_positives"), dict) else {}
            pos_ev = pos_map.get(clean_leaf)
            if not isinstance(pos_ev, dict):
                return None
            return self.split_on_counterexample(
                leaf_name=clean_leaf,
                positive_event=pos_ev,
                counterexample_event=counterexample_event,
                chat=chat,
            )
        finally:
            with self._lock:
                self._splitting_leaves.discard(clean_leaf)

    @staticmethod
    def _unmaintained(st: dict[str, Any]) -> list[dict[str, Any]]:
        cursor = int(st.get("last_blank_episode_id") or 0)
        return [
            ep for ep in st.get("settled_episodes") or ()
            if int(ep.get("episode_id") or 0) > cursor and not ep.get("blank_done")
        ]

    def _collect_settled_episodes(
        self,
        *,
        settled_episodes: list[dict[str, Any]] | None = None,
        since_ts: float = -1.0,
        limit: int = 8,
        all_recorded: bool = False,
    ) -> list[dict[str, Any]]:
        """Collect successful episodes newest first, after any pending credit is settled."""
        raw_items: list[dict[str, Any]] = []
        if settled_episodes is not None:
            for item in settled_episodes:
                if isinstance(item, dict):
                    raw_items.append(dict(item))
        else:
            st = self._state_readonly()
            waiting = {p["episode_id"] for p in (st.get("settler") or {}).get("pending", ())}
            recorded = [
                ep for ep in reversed(self._unmaintained(st)) if ep["episode_id"] not in waiting
            ]
            if recorded:
                raw_items.extend(recorded)
                if all_recorded:
                    limit = len(recorded)
            elif not waiting and not st.get("settled_episodes") and hasattr(self.life, "experience"):
                for row in reversed(self.life.experience.entries()):
                    if not isinstance(row, dict):
                        continue
                    if row.get("kind") != "self_action":
                        continue
                    if str(row.get("status") or "").strip().lower() not in ("completed", "handled"):
                        continue
                    trig_ev = row.get("trigger_event") if isinstance(row.get("trigger_event"), dict) else {}
                    trig_data = trig_ev.get("data") if isinstance(trig_ev.get("data"), dict) else {}
                    raw_items.append({
                        "branch": str(row.get("branch") or ""),
                        "trigger_kind": str(trig_ev.get("kind") or row.get("trigger") or ""),
                        "trigger_place": str(trig_ev.get("place") or row.get("place") or ""),
                        "trigger_scope": str(trig_ev.get("scope") or "world"),
                        "trigger_provenance": str(trig_ev.get("provenance") or row.get("trigger_provenance") or "world"),
                        "trigger_own": bool(trig_ev.get("own", False)),
                        "trigger_tags": list(trig_data.get("tags") or ()),
                        "trigger_text": str(trig_data.get("text") or row.get("action_summary") or "")[:200],
                        "trigger_data": dict(trig_data),
                        "verbs": [v for v in (row.get("skill"),) if v],
                        "was_silent": bool(row.get("silent") or row.get("status") == "handled"),
                        "has_substantive_work": not bool(row.get("silent") or row.get("status") == "handled"),
                        "all_done": True,
                        "status": str(row.get("status") or "completed"),
                        "ts": float(row.get("time") or row.get("ts") or 0.0),
                    })

        out: list[dict[str, Any]] = []
        for item in raw_items:
            ts = float(item.get("ts") or item.get("time") or 0.0)
            if since_ts >= 0.0 and ts <= since_ts:
                continue
            if self._action_outcome_failed(item):
                continue
            tkind = str(item.get("trigger_kind") or item.get("kind") or "").strip()
            if not tkind:
                continue
            out.append({
                "episode_id": int(item.get("episode_id") or 0),
                "branch": str(item.get("branch") or "").strip(),
                "trigger_kind": tkind,
                "trigger_place": str(item.get("trigger_place") or item.get("place") or "main").strip(),
                "trigger_scope": str(item.get("trigger_scope") or item.get("scope") or "world").strip(),
                "trigger_provenance": str(item.get("trigger_provenance") or item.get("provenance") or "world").strip(),
                "trigger_own": bool(item.get("trigger_own", item.get("own", False))),
                "trigger_signature": str(item.get("trigger_signature") or "").strip(),
                "trigger_tags": [str(t) for t in (item.get("trigger_tags") or item.get("tags") or ()) if str(t).strip()],
                "trigger_text": str(item.get("trigger_text") or item.get("text") or "")[:200],
                "trigger_data": dict(item.get("trigger_data") or item.get("data") or {}),
                "verbs": [str(v) for v in (item.get("verbs") or ()) if str(v).strip()],
                "was_silent": bool(item.get("was_silent", False)),
                "has_substantive_work": bool(item.get("has_substantive_work", not bool(item.get("was_silent", False)))),
                "context_nodes": [str(n) for n in (item.get("context_nodes") or ()) if str(n).strip()],
                "precursor_nodes": [str(p) for p in (item.get("precursor_nodes") or ()) if str(p).strip()],
                "crowding_cost": float(item.get("crowding_cost") or 0.0),
                "all_done": bool(item.get("all_done", True)),
                "ts": ts,
            })
            if len(out) >= max(1, int(limit)):
                break
        return out

    def _advance_blank_cursor(self, consumed: set[int]) -> None:
        """A later terminal wake can finish before an earlier unanswered one."""
        if not consumed:
            return
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            for ep in st["settled_episodes"]:
                if ep["episode_id"] in consumed:
                    ep["blank_done"] = True
            first_open = min(
                (ep["episode_id"] for ep in self._unmaintained(st)), default=st["next_episode_id"]
            )
            st["last_blank_episode_id"] = first_open - 1
            self._write_state_unlocked(st)

    _OPEN_SOCIAL_TRIGGERS = frozenset({
        "owner.message",
        "commons.message",
        "room.handoff",
        "world.rule.room_active",
        "world.peer_observed",
    })

    def _is_passive_or_container_node(self, node_name: str) -> bool:
        """True when `node_name` is a 0-LLM posture/silence leaf (`body` / `nothing`) or a
        non-leaf container (`selector` / `sequence` / `parallel`) that must never receive
        causal credit or blame-by-association."""
        clean = str(node_name or "").strip()
        if not clean:
            return False
        dyn = getattr(self.life.tree, "dynamics", None)
        if clean in (getattr(dyn, "passive_nodes", None) or ()):
            return True
        node = self.life.tree.node(clean)
        if not isinstance(node, dict):
            return False
        if str(node.get("kind") or "") in ("selector", "sequence", "parallel") and not node.get("do"):
            return True
        do = node.get("do")
        return bool(isinstance(do, dict) and do and set(do.keys()) <= {"body", "nothing"})

    def _node_has_refractory(self, node_name: str) -> bool:
        node = self.life.tree.node(str(node_name or "").strip())
        dec = node.get("decorator") if isinstance(node, dict) and isinstance(node.get("decorator"), dict) else {}
        rf = dec.get("refractory")
        return bool(isinstance(rf, (int, float)) and not isinstance(rf, bool) and float(rf) > 0.0)

    def _resolve_feedback_target_branch(self, parsed_target: Any, episode_branch: Any) -> str:
        """Prefer an acting leaf branch over a container selector or passive node name."""
        cand = str(parsed_target or "").strip()
        ep_br = str(episode_branch or "").strip()
        if cand and not self._is_passive_or_container_node(cand):
            return cand
        if ep_br and not self._is_passive_or_container_node(ep_br):
            return ep_br
        return ep_br or cand

    def _apply_wake_verdict_feedback(
        self,
        *,
        verdict: str,
        target_branch: str,
        context_nodes: list[str] | tuple[str, ...],
        now: float,
        precursor_nodes: list[str] | tuple[str, ...] = (),
        trigger_signature: str = "",
        trigger_kind: str = "",
        crowding_cost: float = 0.0,
    ) -> dict[str, Any]:
        """Book a maintenance-pass wake verdict: count it and mark context branches on
        `context_gap`. It never touches weights. A wake's weight changes exactly once, when
        `settle_due_wakes` settles it against its own consequences (`r_k = y_k - c(lambda)`)."""
        clean_verdict = str(verdict or "").strip().lower()
        clean_branch = str(target_branch or "").strip()
        if clean_verdict not in ("valuable", "wasted", "context_gap"):
            return {"verdict": "", "target_branch": clean_branch, "dynamics_updated": False}
        stat_key = {
            "valuable": "valuable_wakes",
            "wasted": "wasted_wakes",
            "context_gap": "context_gap_wakes",
        }[clean_verdict]
        self._bump_evolution_stat(stat_key, 1)
        if clean_verdict == "context_gap":
            marked = [str(n).strip() for n in (context_nodes or ()) if str(n).strip()]
            if not marked and clean_branch:
                marked = [clean_branch]
            if marked:
                with self._lock, file_lock(self._lock_path):
                    st = self._read_state_unlocked()
                    existing = list(st.get("context_gap_branches") or ())
                    for m in marked:
                        if m not in existing:
                            existing.append(m)
                    st["context_gap_branches"] = existing[-32:]
                    self._write_state_unlocked(st)
        return {"verdict": clean_verdict, "target_branch": clean_branch, "dynamics_updated": False}

    def _settler(self, st: dict[str, Any], *, pending_only: bool = False) -> EvolutionSettler:
        data = st.get("settler") or {}
        if pending_only:
            data = {"pending": data.get("pending", ())}
        dynamics = getattr(getattr(self.life, "tree", None), "dynamics", None)
        cap_rate = getattr(
            dynamics,
            "capacity_rate",
            getattr(dynamics, "target_wake_rate", DEFAULT_SERIAL_CAPACITY_RATE),
        )
        cap_state = getattr(dynamics, "_cap", None)
        is_fixed = cap_state is not None and getattr(cap_state, "fixed_rate", None) is not None
        tau_cap = float(getattr(dynamics, "tau_wake_rate", DEFAULT_TAU_WAKE_RATE))
        # Physical world-reply settling horizon stays within [tau/3, tau] under live capacity
        # so fast local/subscription turn speeds never prematurely expire peer replies, while
        # explicit fixed-rate overrides keep exact `1 / fixed_rate`.
        min_delay = None if is_fixed else tau_cap / 3.0
        max_delay = None if is_fixed else tau_cap
        return EvolutionSettler.from_state(
            data, capacity_rate=cap_rate, min_delay_s=min_delay, max_delay_s=max_delay,
        )

    def next_settlement_deadline(self) -> float | None:
        """Earliest absolute deadline, including terminal wakes due at completion."""
        queue = self._settler(self._state_readonly(), pending_only=True)
        return min((p.deadline_ts for p in queue.pending()), default=None)

    def _arrival_reader(self, now: float):
        me = self.identity.id

        def read(version: int, _chat: str) -> dict[str, Any]:
            # A post and its actorless derivatives cannot answer themselves.
            traj = self._read_wake_consequences(version, until_ts=now)
            events = [
                ev for ev in traj.get("events") or ()
                if isinstance(ev, dict) and ev.get("actor") and ev["actor"] != me
            ]
            return {**traj, "events": events}
        return read

    def has_due_settlement(self, now: float) -> bool:
        """Peek without changing queue claims, credit, or world observation cursors."""
        queue = self._settler(self._state_readonly(), pending_only=True)
        return any(queue.due(now, read_consequences=self._arrival_reader(now)))

    def _maintenance_ready_count(self, st: dict[str, Any], now: float) -> int:
        # A wake needs both credit and growth, but it can only trigger once.
        # Non-wake records (no dispatch version) are ready for growth directly.
        waiting = {p["episode_id"] for p in (st.get("settler") or {}).get("pending", ())}
        ready = sum(ep["episode_id"] not in waiting for ep in self._unmaintained(st))
        if not waiting:
            return ready
        queue = self._settler(st, pending_only=True)
        return ready + sum(1 for _ in queue.due(now, read_consequences=self._arrival_reader(now)))

    def _terminal_wake(self, row: dict[str, Any], verbs: list[str]) -> bool:
        """Only actions known to finish locally can dispense with a response.
        An unknown or mixed set of effects keeps the external window open.
        """
        if row["status"] in ("failed", "error") or (row["was_silent"] and not row["has_substantive_work"]):
            return True
        if not verbs:
            return not row["has_substantive_work"]
        for raw in verbs:
            verb = raw.lower().removeprefix("life__")
            if verb in {
                "memory", "remember", "forget", "calendar", "intention", "intend", "norm",
                "learn_skill", "forget_skill", "tree_evolve", "edit_file", "write_file",
            }:
                continue
            if not self.life._is_readonly_quiet_action({"verb": verb}):
                return False
        return True

    @staticmethod
    def _json_safe(value: Any) -> Any:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))

    def _enqueue_settlement_unlocked(
        self,
        st: dict[str, Any],
        row: dict[str, Any],
        *,
        trigger_event: dict[str, Any],
        wake_tree: list[dict[str, Any]] | None,
        now: float,
        terminal: bool,
    ) -> None:
        """Freeze the response deadline and tree at enqueue, even across restarts."""
        ep_id = int(row["episode_id"])
        settler = self._settler(st)
        settler.enqueue(PendingWake(
            episode_id=ep_id,
            chat=str(row.get("chat") or MAIN),
            branch=str(row.get("branch") or ""),
            trigger_event=self._json_safe(trigger_event or {}),
            verbs=tuple(row.get("verbs") or ()),
            precursor_nodes=tuple(row.get("precursor_nodes") or ()),
            world_version=int(row["world_version"]),
            wake_ts=float(row["wake_ts"]),
            deadline_ts=now if terminal else now + settler.default_delay_s,
            terminal=terminal,
            has_substantive_work=bool(row.get("has_substantive_work")),
            was_silent=bool(row.get("was_silent")),
            context_nodes=tuple(row.get("context_nodes") or ()),
        ))
        st["settler"] = settler.to_state()
        if isinstance(wake_tree, list):
            trees = dict(st.get("settlement_trees") or {})
            trees[str(ep_id)] = self._json_safe(wake_tree)
            st["settlement_trees"] = trees

    def _read_wake_consequences(self, world_version: int, until_ts: float | None = None) -> dict[str, Any]:
        """This wake's consequences: the world from its own dispatch version on (never the shared
        `world_consequences` cursor, which one settlement would advance past another's events)."""
        reader = getattr(getattr(self.life, "world", None), "trajectory_since", None)
        if not callable(reader):
            return {}
        me = str(getattr(getattr(self.life, "identity", None), "id", "") or "") or None
        try:
            return reader(int(world_version), agent_id=me, until_ts=until_ts) or {}
        except Exception:
            return {}

    def _objective_gain(self, consequences: dict[str, Any]) -> int:
        """Model-free gain: another party answered this agent inside the consequence window."""
        me = str(getattr(getattr(self.life, "identity", None), "id", "") or "")
        for ev in consequences.get("events") or ():
            if isinstance(ev, dict) and me and ev.get("reply_to_actor") == me and ev.get("actor") and ev["actor"] != me:
                return 1
        return 0

    def _judge_settlements(
        self,
        items: list[tuple[PendingWake, dict[str, Any]]],
        *,
        blank_runner=None,
        llm_fn=None,
    ) -> dict[int, dict[str, Any]]:
        """Binary gain (and an optional absorb plan) per wake. Empty consequences are gain 0
        without asking; otherwise the zero-context settlement prompt decides and the objective
        reply check stands in when the model is absent or unparseable."""
        verdicts = {p.episode_id: {"gain": 0, "absorb": None} for p, _ in items}
        asking = [(p, t) for p, t in items if t.get("events")]
        if not asking:
            return verdicts
        asked_ids = {p.episode_id for p, _ in asking}
        for p, t in asking:
            verdicts[p.episode_id]["gain"] = self._objective_gain(t)
        existing_soft = [
            n for n in (self.life.tree.data.get("nodes") or ())
            if isinstance(n, dict) and n.get("invariant") == "soft"
        ]
        prompt = build_blank_settlement_prompt(
            [
                {"episode_id": p.episode_id, "branch": p.branch, "trigger_event": p.trigger_event,
                 "verbs": list(p.verbs), "consequences": {"events": t.get("events") or []}}
                for p, t in asking
            ],
            existing_soft,
        )
        try:
            reply = self._invoke_blank_model(
                {"system_prompt": BLANK_MODEL_SYSTEM_PROMPT, "prompt": prompt},
                blank_runner=blank_runner,
                llm_fn=llm_fn,
            )
            parsed = extract_json_object(reply or "") or {}
        except Exception:
            return verdicts
        rows = parsed.get("settlements")
        if not isinstance(rows, list):
            return verdicts
        for row in rows:
            if not isinstance(row, dict):
                continue
            # Only an echoed JSON integer can replace the objective verdict.
            # Coercion would alias true and fractional IDs to unrelated wakes.
            ep_id = row.get("episode_id")
            if type(ep_id) is not int or ep_id not in asked_ids:
                continue
            if row.get("gain") in (0, 1, True, False):
                verdicts[ep_id] = {
                    "gain": int(bool(row["gain"])),
                    "absorb": row.get("absorb") if isinstance(row.get("absorb"), dict) else None,
                }
        return verdicts

    def settle_due_wakes(
        self,
        *,
        now: float | None = None,
        blank_runner=None,
        llm_fn=None,
        chat: str = MAIN,
    ) -> list[dict[str, Any]]:
        """Settle every queued wake whose consequences arrived or whose deadline passed.

        Each wake reads the world from its own dispatch version; a wake read after its deadline is
        re-read through `deadline_ts`, so a late reply cannot count. Coverability is judged against
        the tree the wake faced. `EvolutionSettler.settle` applies `r_k = y_k - c(lambda)` through
        one `reinforce_chain`, the only weight update a wake receives. A `y_k = 1` absorb plan, or a
        `nothing` plan for a gain-0 wake, grows a leaf through the gated one-shot solidifier after
        a duplicate check against the current tree; neither adds a second reward."""
        t = float(self.life.clock() if now is None else now)
        settler = self._settler(self._state_readonly(), pending_only=True)
        due = settler.collect_due(t, read_consequences=self._arrival_reader(t))
        if not due:
            return []
        items = [
            (p, {} if p.terminal else self._read_wake_consequences(p.world_version, min(t, p.deadline_ts)))
            for p, _view in due
        ]
        verdicts = self._judge_settlements(items, blank_runner=blank_runner, llm_fn=llm_fn)
        dynamics = getattr(self.life.tree, "dynamics", None)
        outcomes: list[tuple[PendingWake, Any, dict[str, Any]]] = []
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            fresh = self._settler(st)
            pending_ids = {q.episode_id for q in fresh.pending()}
            trees = dict(st.get("settlement_trees") or {})
            current = list(self.life.tree.data.get("nodes") or ())
            for p, traj in items:
                if dynamics is None or p.episode_id not in pending_ids:
                    continue
                outcome = fresh.settle(
                    p,
                    tree_nodes=trees.get(str(p.episode_id), current),
                    dynamics=dynamics,
                    consequences=traj,
                    gain=verdicts[p.episode_id]["gain"],
                    now=t,
                )
                trees.pop(str(p.episode_id), None)
                outcomes.append((p, outcome, verdicts[p.episode_id]))
            # Failed turns pay the wake cost, but cannot teach a successful action.
            completed = {p.episode_id for p, _, _ in outcomes}
            for ep in st["settled_episodes"]:
                if ep["episode_id"] in completed and self._action_outcome_failed(ep):
                    ep["blank_done"] = True
            st["settler"] = fresh.to_state()
            st["settlement_trees"] = trees
            self._write_state_unlocked(st)
        report: list[dict[str, Any]] = []
        for p, outcome, verdict in outcomes:
            absorbed = self._absorb_settled(p, outcome, verdict.get("absorb"), chat=chat)
            report.append({
                "episode_id": outcome.episode_id,
                "branch": outcome.branch,
                "gain": outcome.gain,
                "coverable": outcome.coverable,
                "cover_leaf": outcome.cover_leaf,
                "y_k": outcome.y_k,
                "net_reward": outcome.net_reward,
                "absorbed": absorbed,
            })
        return report

    _IDLE_EVENT = {"kind": "world.idle", "scope": "internal", "place": "main", "data": {}}

    def _quiet_rule_silences_self_paced(self, branch: str, when: Any, parent: str = "") -> bool:
        """True when a quiet (`nothing` / `body`) rule would learn away self-paced waking: it
        matches the endogenous `world.idle` tick, or it would sit inside a modulated selector
        where it competes with the self-paced branches themselves. Those wakes are paced by the
        equilibrium gate and an unanswered one is priced by settlement (r = -c(lambda)); growth
        never silences them. A quiet rule for a specific external event stays allowed whichever
        branch woke for it (`branch` is accepted for the caller's record only)."""
        if parent and self._is_modulated_selector_parent(str(parent)):
            return True
        try:
            return bool(holds(when, normalize_event_view(self._IDLE_EVENT)))
        except Exception:
            return False

    def _absorb_settled(self, pending: PendingWake, outcome: Any, plan: dict[str, Any] | None, *, chat: str) -> str:
        """Grow one reversible leaf for a settled wake, or return why not."""
        if not isinstance(plan, dict):
            return ""
        do = plan.get("do") if isinstance(plan.get("do"), dict) else {}
        negative = outcome.gain == 0 and set(do) == {"nothing"}
        if not (outcome.should_absorb or negative):
            return "skipped: plan does not fit this settlement"
        if negative and self._quiet_rule_silences_self_paced(
            pending.branch, plan.get("when") or {}, str(plan.get("parent") or "")
        ):
            return "refused: self-paced wake is not silenced"
        place = str((pending.trigger_event or {}).get("place") or "").strip()
        skill_name = str(do.get("skill") or "").strip() if isinstance(do.get("skill"), str) else ""
        skill_row = None
        if skill_name and hasattr(self.life, "learning"):
            skill_row = next((s for s in self.life.learning.skills() if s.get("name") == skill_name), None)
        trigger_view = normalize_event_view(pending.trigger_event)
        peer_contexts = extract_peer_contexts_from_views([trigger_view])
        ok, why = check_absorb_plan(
            plan,
            effects=plan.get("effects"),
            skill_row=skill_row,
            places=[place] if place else (),
            observed_peer_contexts=peer_contexts,
        )
        if not ok:
            return f"rejected: {why}"
        covered, leaf = EvolutionSettler.is_coverable(
            list(self.life.tree.data.get("nodes") or ()), pending.trigger_event
        )
        if covered:
            return f"duplicate: {leaf}"
        kind = str((pending.trigger_event or {}).get("kind") or "event").replace(".", "_")
        if "inject" in do:
            raw_parent = str(plan.get("parent") or "").strip() or None
            eff_parent, eff_before = self._resolve_solidify_parent_and_before(
                raw_parent,
                str(plan.get("before") or "").strip() or None,
                None,
                None,
                for_inject=True,
            )
        else:
            eff_parent = str(plan.get("parent") or "awake_own")
            eff_before = str(plan.get("before") or "").strip() or None
            if eff_before is None and pending.branch:
                # Seat the absorbed zero-LLM leaf ahead of the wake branch that fired so ordered
                # selectors dispatch the new leaf instead of shadowing it behind the wake branch.
                cur = self.life.tree.node(pending.branch)
                seen_walk: set[str] = set()
                while isinstance(cur, dict):
                    cname = str(cur.get("name") or "")
                    cparent = str(cur.get("parent") or "")
                    if not cname or cname in seen_walk:
                        break
                    seen_walk.add(cname)
                    if cparent == eff_parent:
                        eff_before = cname
                        break
                    cur = self.life.tree.node(cparent) if cparent else None
        raw_about = str(plan.get("about") or "").strip()
        eff_about = raw_about if not self._is_generic_about(raw_about) else summarize_leaf_about(plan.get("when") or {}, do)
        res = self.solidify_one_shot(
            node_name=str(plan.get("node_name") or f"absorbed_{kind}"),
            when=plan.get("when") or {},
            do=do,
            about=eff_about,
            parent=eff_parent,
            before=eff_before,
            positive_examples=[trigger_view],
            authority="own",
            chat=chat,
        )
        return "solidified" if res.ok else f"not solidified: {res.reason}"

    _POSITIVE_GROWTH_ACTIONS = frozenset({
        "solidify_skill",
        "grow_skill",
        "solidify_branch",
        "grow_branch",
        "solidify_exploration",
        "grow_exploration",
    })

    @classmethod
    def _canonicalize_evolution_action(cls, raw_action: str, raw_do: Any, raw_parent: Any = None) -> str:
        act = str(raw_action or "none").strip().lower()
        if act in ("solidify_reflex", "solidify_inject"):
            return act
        if act in ("solidify_skill", "grow_skill"):
            return "solidify_skill"
        if act in ("solidify_branch", "grow_branch", "solidify_exploration", "grow_exploration"):
            return "solidify_branch"
        if act == "solidify" and isinstance(raw_do, dict):
            dtype = str(raw_do.get("type") or "").strip().lower()
            if "inject" in raw_do or dtype == "inject":
                return "solidify_inject"
            if "wake" in raw_do or dtype == "wake":
                return "solidify_branch"
            if "skill" in raw_do or dtype == "skill":
                p = str(raw_parent or "").strip()
                if p in ("paced_own", "cognitive_branches", "modulated", "auto_modulated"):
                    return "solidify_branch"
                return "solidify_skill"
            if "nothing" in raw_do or "body" in raw_do or dtype in ("nothing", "body"):
                return "solidify_reflex"
        return "none"

    @classmethod
    def _resolve_wake_verdict(cls, parsed: dict[str, Any], latest_ep: dict[str, Any]) -> str:
        raw = str(parsed.get("wake_verdict") or "").strip().lower()
        if raw in ("valuable", "wasted", "context_gap"):
            return raw
        action = cls._canonicalize_evolution_action(
            str(parsed.get("action") or "none"),
            parsed.get("do"),
            parsed.get("parent"),
        )
        if action == "solidify_reflex":
            return "wasted"
        if action == "solidify_inject":
            return "context_gap"
        if action in ("solidify_skill", "solidify_branch"):
            return "valuable"
        if latest_ep.get("has_substantive_work"):
            return "valuable"
        if latest_ep.get("was_silent"):
            return "wasted"
        return ""

    @staticmethod
    def _derive_branch_tags(parsed: dict[str, Any], latest_ep: dict[str, Any]) -> list[str]:
        raw_tags = parsed.get("tags")
        out: list[str] = []
        if isinstance(raw_tags, str):
            for tok in raw_tags.replace(";", ",").split(","):
                clean = tok.strip().lower()
                if clean and not is_non_generalizable_kv("tag", clean) and clean not in out:
                    out.append(clean)
        elif isinstance(raw_tags, (list, tuple, set)):
            for item in raw_tags:
                clean = str(item or "").strip().lower()
                if clean and not is_non_generalizable_kv("tag", clean) and clean not in out:
                    out.append(clean)
        if not out:
            for et in (latest_ep.get("trigger_tags") or ()):
                clean = str(et or "").strip().lower()
                if clean and not is_non_generalizable_kv("tag", clean) and clean not in out:
                    out.append(clean)
                    if len(out) >= 3:
                        break
            pl = str(latest_ep.get("trigger_place") or "").strip().lstrip("#").lower()
            if pl and pl not in ("main", "self") and not is_non_generalizable_kv("tag", pl) and pl not in out:
                out.append(pl)
            tk = str(latest_ep.get("trigger_kind") or "").strip().lower()
            if "." in tk:
                seg = tk.split(".", 1)[-1].strip()
                if seg and seg not in ("idle", "settled", "message", "changed") and not is_non_generalizable_kv("tag", seg) and seg not in out:
                    out.append(seg)
        for anchor_tag in ("explore", "world"):
            if anchor_tag not in out:
                out.append(anchor_tag)
        return out[:8]

    def run_evolve_blank(
        self,
        chat: str,
        *,
        args: dict[str, Any] | None = None,
        branch: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """`builtin.evolve_blank`: main-loop entry for Behavior Tree-assembled evolution maintenance,
        wake-verdict causal dynamics modulation, bidirectional 1-shot growth, and counterexample splitting."""
        kw = dict(args or {})
        eff_llm_fn = kw.get("llm_fn") or kw.get("blank_llm_fn")
        if kw.get("leaf_name") and isinstance(kw.get("positive_event"), dict) and isinstance(kw.get("counterexample_event"), dict):
            split = self.split_on_counterexample(
                leaf_name=str(kw["leaf_name"]),
                positive_event=kw["positive_event"],
                counterexample_event=kw["counterexample_event"],
                exception_do=kw.get("exception_do"),
                discriminating_when=kw.get("discriminating_when"),
                use_blank_wake=bool(kw.get("use_blank_wake", False)),
                blank_runner=kw.get("blank_runner"),
                llm_fn=eff_llm_fn,
                chat=chat,
            )
            return {
                "ok": bool(split.ok),
                "end": "done",
                "mode": "split_counterexample",
                "split": split,
            }
        res = self.maintain_from_settled_episodes(
            settled_episodes=kw.get("settled_episodes"),
            since_ts=float(kw.get("since_ts", -1.0)),
            limit=int(kw.get("limit", 8)),
            blank_runner=kw.get("blank_runner"),
            llm_fn=eff_llm_fn,
            chat=chat,
            authority=str(kw.get("authority") or "own"),
        )
        # The next completion can arrive before an intervening false tick.
        # Rearm only the situation that just consumed its readiness.
        if res.get("settlements") or res.get("reason") != "no_settled_episodes":
            self.life.held.discard(branch or "evolution_blank_maintenance")
        verdict = str(res.get("wake_verdict") or "")
        self._record_maintenance_ledger(
            chat=chat,
            skill="builtin.evolve_blank",
            status="completed" if res.get("solidified") or verdict else "handled",
            outcome=(
                f"evolve_blank: verdict={verdict or 'none'} action={res.get('action')} "
                f"solidified={bool(res.get('solidified'))} reason={res.get('reason')}"
            ),
            branch=branch or "evolution_blank_maintenance",
        )
        return {"ok": True, "end": "done", **res}

    def maintain_from_settled_episodes(
        self,
        *,
        settled_episodes: list[dict[str, Any]] | None = None,
        since_ts: float = -1.0,
        limit: int = 8,
        blank_runner=None,
        llm_fn=None,
        blank_llm_fn=None,
        chat: str = MAIN,
        authority: str = "own",
    ) -> dict[str, Any]:
        """Settle due wakes (the only weight update), then run the growth pass."""
        settlements = self.settle_due_wakes(
            blank_runner=blank_runner,
            llm_fn=llm_fn if llm_fn is not None else blank_llm_fn,
            chat=chat,
        )
        # Settlement removes the last wake deadline. Drain the finite snapshot of
        # ready records now, in bounded prompts, without waiting for another tick
        # or chasing new arrivals. Explicit inputs and legacy replay stay capped.
        size = max(1, int(limit))
        ready = self._collect_settled_episodes(
            settled_episodes=settled_episodes, since_ts=since_ts, limit=size,
            all_recorded=settled_episodes is None,
        )
        batches = [
            self._grow_from_settled_episodes(
                ready[start:start + size],
                advance_cursor=settled_episodes is None,
                blank_runner=blank_runner,
                llm_fn=llm_fn,
                blank_llm_fn=blank_llm_fn,
                chat=chat,
                authority=authority,
            )
            for start in range(0, len(ready), size)
        ]
        res = batches[0] if batches else {
            "solidified": False,
            "action": "none",
            "reason": "no_settled_episodes",
            "has_cognitive_context": False,
        }
        if len(batches) > 1:
            # Keep the ledger's action, reason and commit from the same success.
            summary = next((batch for batch in batches if batch["solidified"]), res)
            res = {**summary, "growth_batches": batches}
        pruned = self.prune_dead_soft_leaves(authority=authority, chat=chat)
        if settlements:
            res = {**res, "settlements": settlements}
        if pruned:
            res = {**res, "pruned_dead_leaves": pruned}
        return res

    def prune_dead_soft_leaves(self, *, now: float | None = None, authority: str = "own", chat: str = MAIN) -> list[str]:
        """Remove soft leaves that are dead by usage and stored weight (`select_prunable_soft_leaves`).
        The stored weight is read, not the recovered one, so a leaf that woke for nothing and went
        quiet cannot drift back to baseline and stay. Only a leaf with no age evidence at all (no
        `origin.at`, no dynamics `updated_at`, no recorded `last` hit) gets the first time a pass
        saw it as `created`; real evidence is never overridden by that later observation."""
        t = float(self.life.clock() if now is None else now)
        tree = self.life.tree
        nodes = list(tree.data.get("nodes") or ())
        soft = [str(n["name"]) for n in nodes if isinstance(n, dict) and n.get("invariant") == "soft" and n.get("name")]
        with self._lock, file_lock(self._lock_path):
            st = self._read_state_unlocked()
            seen = {k: v for k, v in (st.get("leaf_first_seen") or {}).items() if k in soft}
            for name in soft:
                seen.setdefault(name, t)
            st["leaf_first_seen"] = seen
            self._write_state_unlocked(st)
        usage = {str(k): dict(v) for k, v in (getattr(tree, "_stats", None) or {}).items() if isinstance(v, dict)}
        dynamics = getattr(tree, "dynamics", None)
        dyn_state = {"states": dict(getattr(dynamics, "_states", None) or {})}
        by_name = {str(n.get("name")): n for n in nodes if isinstance(n, dict)}
        for name, first in seen.items():
            origin = (by_name.get(name) or {}).get("origin")
            row = dyn_state["states"].get(name)
            evidence = (
                (isinstance(origin, dict) and origin.get("at"))
                or getattr(row, "updated_at", None)
                or (usage.get(name) or {}).get("last")
                or (usage.get(name) or {}).get("created")
            )
            if not evidence:
                usage.setdefault(name, {})["created"] = first
        dead = [
            n for n in select_prunable_soft_leaves(nodes, dynamics_state=dyn_state, leaf_usage=usage, now=t)
            if self._is_prunable_soft_leaf(tree.node(n) or {}, target_parents=None)
        ]
        if not dead:
            return []
        removed: list[str] = []
        with tree.batch(f"prune: {len(dead)} dead soft leaf(s)", author=authority):
            for name in dead:
                if tree.node(name) is not None:
                    tree.remove(name, authority=authority)
                    removed.append(name)
        for name in removed:
            self._clear_contested(name)
        if removed:
            self._bump_evolution_stat("pruned_nodes", len(removed))
            self._record_maintenance_ledger(
                chat=chat, skill="builtin.evolve_blank", status="completed",
                outcome=f"prune_dead_soft_leaves: {', '.join(removed)}", branch="evolution_blank_maintenance",
            )
        return removed

    def _grow_from_settled_episodes(
        self,
        settled: list[dict[str, Any]],
        *,
        advance_cursor: bool,
        blank_runner=None,
        llm_fn=None,
        blank_llm_fn=None,
        chat: str = MAIN,
        authority: str = "own",
    ) -> dict[str, Any]:
        """Run a unified Behavior Tree-assembled evolution maintenance pass over settled episodes.

        Supports full bidirectional Behavior Tree growth while enforcing deterministic safety gates:
          - Negative noise absorption (`solidify_reflex`: `nothing` / `body`)
          - Situated context refinement (`solidify_inject`: `inject` under `context_assembly`)
          - Positive reversible skill dispatch (`solidify_skill`: verified reversible executable `skill`)
          - Positive differentiated exploration/proactive branch (`solidify_branch`: `wake` or reversible
            `skill` under a dynamically discovered `selection='modulated'` competition selector)
        Gates:
          0. Hard prohibition on irreversible effects (`delete`, `pay`, `publish`, `irreversible`, etc.).
          1. Generality gate (rejects IDs, timestamps, UUIDs, SHAs, absolute paths).
          2. Specificity gate (rejects `always`, empty, wildcard `*`, or bare place-only predicates).
          3. Grounding replay gate against observed episodes (plus `world.idle` for modulated branches).
          4. Position-based preemption sentinel gate (any leaf mounted in a preemptive dispatch slot
             must never swallow direct owner messages, owner room speech, `evolution.*`, or protected events).
          5. Native Git Invariant Gate + deduplication & atomic commit via `Tree.add`."""
        nodes = list(self.life.tree.data.get("nodes") or ())
        existing_soft = [
            {
                "name": n.get("name"),
                "kind": n.get("kind"),
                "parent": n.get("parent"),
                **({"selection": n.get("selection")} if n.get("selection") else {}),
                **({"tags": n.get("tags")} if n.get("tags") else {}),
                **({"decorator": n.get("decorator")} if n.get("decorator") else {}),
                "when": n.get("when"),
                "do": n.get("do"),
                "about": n.get("about", ""),
            }
            for n in nodes
            if isinstance(n, dict) and n.get("invariant") == "soft"
        ]
        mod_selectors_info = []
        for sel in self._discover_modulated_selectors():
            sname = str(sel.get("name") or "")
            mod_selectors_info.append({
                "name": sname,
                "parent": sel.get("parent"),
                "order": sel.get("order"),
                "when": sel.get("when"),
                "children": [
                    {
                        "name": c.get("name"),
                        "tags": c.get("tags") or [],
                        "when": c.get("when"),
                        "do": c.get("do"),
                    }
                    for c in nodes
                    if isinstance(c, dict) and c.get("parent") == sname and c.get("enabled", True)
                ],
            })
        skills_map = {s["name"]: s for s in self.life.learning.skills()} if hasattr(self.life, "learning") else {}
        available_skills = []
        for sname, srow in sorted(skills_map.items()):
            if sname.startswith("builtin.") or not is_executable_skill_row(srow):
                continue
            is_irrev_sk, _ = check_irreversible_effects({}, skill_row=srow)
            if is_irrev_sk:
                continue
            available_skills.append({
                "name": sname,
                "description": str(srow.get("description") or "")[:140],
                **({"effects": list(srow["effects"])} if srow.get("effects") else {}),
                **({"params": srow["params"]} if isinstance(srow.get("params"), dict) and srow["params"] else {}),
            })

        settled_summary = [
            {
                "branch": ep["branch"],
                "trigger_kind": ep["trigger_kind"],
                "trigger_place": ep["trigger_place"],
                "trigger_provenance": ep["trigger_provenance"],
                "trigger_signature": ep.get("trigger_signature", ""),
                "trigger_tags": ep["trigger_tags"],
                "trigger_text": ep["trigger_text"],
                "trigger_data": ep["trigger_data"],
                "verbs": ep["verbs"],
                "was_silent": ep["was_silent"],
                "has_substantive_work": ep["has_substantive_work"],
                "context_nodes": ep["context_nodes"],
                "precursor_nodes": ep.get("precursor_nodes") or [],
                "crowding_cost": float(ep.get("crowding_cost") or 0.0),
                "all_done": ep["all_done"],
            }
            for ep in settled
        ]

        prompt = build_blank_maintenance_prompt(
            settled_summary,
            existing_soft,
            modulated_selectors=mod_selectors_info,
            available_skills=available_skills,
        )
        evo_event = {
            "kind": "evolution.maintain_settled",
            "scope": "internal",
            "place": "self",
            "own": False,
            "provenance": "evolution",
            "data": {
                "task_prompt": prompt,
                "settled_episodes": settled_summary,
            },
        }
        evo_ctx = self.life.assemble_context(
            MAINTENANCE,
            {"name": "evolution.maintain_settled", "verb": "evolution.maintain_settled"},
            event=evo_event,
            job_kind="maintenance",
        )
        has_cog = bool(evo_ctx.get("has_cognitive_context", False))
        assembled_ctx_nodes = list(evo_ctx.get("nodes") or ())

        self._bump_evolution_stat("blank_maintenance_runs", 1)
        bt_extra = "\n\n".join(
            str(p) for p in (
                *(evo_ctx.get("provider_blocks") or ()),
                evo_ctx.get("bt_rendered") or "",
            )
            if str(p).strip()
        )
        rendered_prompt = f"{prompt}\n\n{bt_extra}" if bt_extra else prompt
        evo_request = {
            "event": evo_event,
            "has_cognitive_context": has_cog,
            "blank_mode": bool(evo_ctx.get("blank_mode", False)),
            "context_nodes": assembled_ctx_nodes,
            "slices": evo_ctx.get("slices") or [],
            "system_prompt": BLANK_MODEL_SYSTEM_PROMPT,
            "prompt": rendered_prompt,
        }
        reply_text = ""
        eff_llm = llm_fn if llm_fn is not None else blank_llm_fn
        try:
            reply_text = self._invoke_blank_model(evo_request, blank_runner=blank_runner, llm_fn=eff_llm)
        except Exception:
            reply_text = ""
        finally:
            if advance_cursor:
                self._advance_blank_cursor({ep["episode_id"] for ep in settled if ep["episode_id"]})

        if not (reply_text or "").strip():
            now = float(self.life.clock())
            last_fb: dict[str, Any] = {"verdict": "", "target_branch": "", "dynamics_updated": False}
            for ep in reversed(settled):
                if ep.get("has_substantive_work"):
                    det_verdict = "valuable"
                elif ep.get("was_silent") and not ep.get("has_substantive_work"):
                    det_verdict = "wasted"
                else:
                    det_verdict = ""
                if det_verdict:
                    last_fb = self._apply_wake_verdict_feedback(
                        verdict=det_verdict,
                        target_branch=str(ep.get("branch") or "").strip(),
                        context_nodes=list(ep.get("context_nodes") or ()),
                        now=now,
                        precursor_nodes=list(ep.get("precursor_nodes") or ()),
                        trigger_signature=str(ep.get("trigger_signature") or ""),
                        trigger_kind=str(ep.get("trigger_kind") or ""),
                        crowding_cost=float(ep.get("crowding_cost") or 0.0),
                    )
            det_verdict_meta: dict[str, Any] = {
                "wake_verdict": last_fb["verdict"],
                "target_branch": last_fb["target_branch"],
                "dynamics_updated": last_fb["dynamics_updated"],
                **({"slow_weight": last_fb["slow_weight"]} if "slow_weight" in last_fb else {}),
                **({"net_value": last_fb["net_value"]} if "net_value" in last_fb else {}),
                **({"is_novel": last_fb["is_novel"]} if "is_novel" in last_fb else {}),
                **({"precursor_weights": last_fb["precursor_weights"]} if "precursor_weights" in last_fb else {}),
            }
            return {
                "solidified": False,
                "action": "none",
                "reason": "deterministic_verdict_no_blank_model",
                "has_cognitive_context": has_cog,
                **det_verdict_meta,
            }

        parsed = extract_json_object(reply_text)
        if not parsed:
            return {
                "solidified": False,
                "action": "none",
                "reason": "unparseable_blank_reply",
                "raw_preview": (reply_text or "")[:200],
                "has_cognitive_context": has_cog,
            }

        now = float(self.life.clock())
        latest_ep = settled[0]
        verdict = self._resolve_wake_verdict(parsed, latest_ep)
        target_branch = self._resolve_feedback_target_branch(
            parsed.get("target_branch"),
            latest_ep.get("branch"),
        )
        raw_ctx_branch = parsed.get("context_branch") or parsed.get("context_branches")
        ctx_nodes: list[str] = []
        if isinstance(raw_ctx_branch, str) and raw_ctx_branch.strip():
            ctx_nodes = [raw_ctx_branch.strip()]
        elif isinstance(raw_ctx_branch, list):
            ctx_nodes = [str(x).strip() for x in raw_ctx_branch if str(x).strip()]
        else:
            ctx_nodes = list(latest_ep.get("context_nodes") or ())
        fb = self._apply_wake_verdict_feedback(
            verdict=verdict,
            target_branch=target_branch,
            context_nodes=ctx_nodes,
            now=now,
            precursor_nodes=list(latest_ep.get("precursor_nodes") or ()),
            trigger_signature=str(latest_ep.get("trigger_signature") or ""),
            trigger_kind=str(latest_ep.get("trigger_kind") or ""),
            crowding_cost=float(latest_ep.get("crowding_cost") or 0.0),
        )
        verdict_meta: dict[str, Any] = {
            "wake_verdict": fb["verdict"],
            "target_branch": fb["target_branch"],
            "dynamics_updated": fb["dynamics_updated"],
            **({"slow_weight": fb["slow_weight"]} if "slow_weight" in fb else {}),
            **({"net_value": fb["net_value"]} if "net_value" in fb else {}),
            **({"is_novel": fb["is_novel"]} if "is_novel" in fb else {}),
            **({"precursor_weights": fb["precursor_weights"]} if "precursor_weights" in fb else {}),
        }

        raw_action = str(parsed.get("action") or "none").strip().lower()
        action = self._canonicalize_evolution_action(raw_action, parsed.get("do"), parsed.get("parent"))
        if action not in ("solidify_reflex", "solidify_inject", "solidify_skill", "solidify_branch"):
            return {
                "solidified": False,
                "action": "none",
                "reason": str(parsed.get("reason") or "no_solidification_needed"),
                "has_cognitive_context": has_cog,
                **verdict_meta,
            }

        raw_when = parsed.get("when")
        raw_do = parsed.get("do")
        if raw_when is None and action == "solidify_branch":
            raw_when = {}
        if not isinstance(raw_when, dict) or not isinstance(raw_do, dict):
            return {
                "solidified": False,
                "action": action,
                "reason": "invalid_when_or_do",
                "has_cognitive_context": has_cog,
                **verdict_meta,
            }

        raw_dg = parsed.get("drive_gte") if parsed.get("drive_gte") is not None else parsed.get("drive_threshold")
        explicit_dg: float | None = None
        if isinstance(raw_dg, (int, float)) and not isinstance(raw_dg, bool) and float(raw_dg) > 0.0:
            explicit_dg = float(raw_dg)

        if action == "solidify_branch":
            if raw_when and not validate_generalizable_predicate(raw_when):
                return {
                    "solidified": False,
                    "action": action,
                    "reason": "predicate_failed_generality_gate",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
            try:
                raw_when = ensure_modulated_branch_when(
                    raw_when,
                    default_drive_gte=1.05,
                    explicit_drive_gte=explicit_dg,
                    now=now,
                )
            except ValueError as exc:
                return {
                    "solidified": False,
                    "action": action,
                    "reason": f"invalid_modulated_when:{exc}",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }

        # Gate 1 (Generality) & Gate 2 (Specificity)
        if not validate_generalizable_predicate(raw_when):
            return {
                "solidified": False,
                "action": action,
                "reason": "predicate_failed_generality_gate",
                "has_cognitive_context": has_cog,
                **verdict_meta,
            }
        try:
            checked_when = check_condition(raw_when)
        except ValueError as exc:
            return {
                "solidified": False,
                "action": action,
                "reason": f"invalid_when:{exc}",
                "has_cognitive_context": has_cog,
                **verdict_meta,
            }
        if not has_specific_constraint(checked_when):
            return {
                "solidified": False,
                "action": action,
                "reason": "predicate_failed_specificity_gate",
                "has_cognitive_context": has_cog,
                **verdict_meta,
            }

        # Resolve candidate skill metadata BEFORE Gate 0 so skill-declared irreversible effects are caught.
        cand_skill_name = ""
        if isinstance(raw_do.get("skill"), str):
            cand_skill_name = str(raw_do["skill"]).strip()
        cand_skill_row = skills_map.get(cand_skill_name) if cand_skill_name else None

        # Gate 0: Irreversible-action safety law (blocks only genuine irreversible effects).
        is_irrev, blocked_eff = check_irreversible_effects(
            raw_do,
            effects=parsed.get("effects"),
            skill_row=cand_skill_row,
        )
        if is_irrev:
            return {
                "solidified": False,
                "action": action,
                "reason": f"irreversible_effect_rejected:{','.join(blocked_eff)}",
                "has_cognitive_context": has_cog,
                **verdict_meta,
            }

        wake_hint = extract_wake_hint(raw_do)
        try:
            clean_do = normalize_do_for_tree(raw_do)
        except ValueError as exc:
            return {
                "solidified": False,
                "action": action,
                "reason": f"invalid_do:{exc}",
                "has_cognitive_context": has_cog,
                **verdict_meta,
            }
        if isinstance(clean_do.get("skill"), str):
            cand_skill_name = str(clean_do["skill"]).strip()
            cand_skill_row = skills_map.get(cand_skill_name) if cand_skill_name else None

        req_parent = str(parsed.get("parent") or "").strip()
        node_tags: list[str] | tuple[str, ...]
        if action == "solidify_reflex":
            parent = "awake_own"
            if req_parent and req_parent != "reflex_branches":
                pnode = self.life.tree.node(req_parent)
                if (
                    isinstance(pnode, dict)
                    and pnode.get("invariant") != "hard"
                    and str(pnode.get("kind") or "") == "selector"
                    and "dispatch" in self.life.tree.path_of(req_parent)
                ):
                    parent = req_parent
            if not (set(clean_do.keys()) == {"nothing"} or set(clean_do.keys()) == {"body"}):
                return {
                    "solidified": False,
                    "action": action,
                    "reason": f"reflex_do_must_be_nothing_or_body:got={sorted(clean_do.keys())}",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
            if self._quiet_rule_silences_self_paced(str(latest_ep.get("branch") or ""), checked_when, parent):
                return {
                    "solidified": False,
                    "action": action,
                    "reason": "self_paced_wake_not_silenced",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
            node_tags = ("blank_maintained", action)
        elif action == "solidify_inject":
            parent = "context_assembly"
            if req_parent and req_parent != "context_assembly":
                pnode = self.life.tree.node(req_parent)
                if (
                    isinstance(pnode, dict)
                    and pnode.get("invariant") != "hard"
                    and str(pnode.get("kind") or "") in ("selector", "sequence", "parallel")
                    and "context_assembly" in self.life.tree.path_of(req_parent)
                ):
                    parent = req_parent
            if set(clean_do.keys()) != {"inject"}:
                return {
                    "solidified": False,
                    "action": action,
                    "reason": f"inject_do_must_be_inject:got={sorted(clean_do.keys())}",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
            inj = clean_do.get("inject") if isinstance(clean_do.get("inject"), dict) else {}
            if not inj.get("text") and not inj.get("memory") and not inj.get("skills"):
                return {
                    "solidified": False,
                    "action": action,
                    "reason": "empty_inject_content",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
            node_tags = ("blank_maintained", action)
        elif action == "solidify_skill":
            if "skill" not in clean_do or not cand_skill_name:
                return {
                    "solidified": False,
                    "action": action,
                    "reason": f"skill_do_must_be_skill:got={sorted(clean_do.keys())}",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
            if cand_skill_name.startswith("builtin.") or cand_skill_row is None or not is_executable_skill_row(cand_skill_row):
                return {
                    "solidified": False,
                    "action": action,
                    "reason": f"unknown_or_non_executable_skill:{cand_skill_name}",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
            if req_parent in ("paced_own", "cognitive_branches", "modulated", "auto_modulated"):
                if req_parent == "paced_own" and not self._is_modulated_selector_parent("paced_own"):
                    pnode = self.life.tree.node("paced_own")
                    parent = (
                        "paced_own"
                        if isinstance(pnode, dict) and bool(pnode.get("enabled", True)) and pnode.get("invariant") != "hard"
                        else "awake_own"
                    )
                else:
                    parent = self._resolve_modulated_selector(req_parent)
                    if not parent:
                        if is_world_idle_only_when(checked_when):
                            return {
                                "solidified": False,
                                "action": action,
                                "reason": "no_enabled_modulated_selector_for_world_idle",
                                "has_cognitive_context": has_cog,
                                **verdict_meta,
                            }
                        parent = "awake_own"
            elif req_parent:
                pnode = self.life.tree.node(req_parent)
                if (
                    isinstance(pnode, dict)
                    and bool(pnode.get("enabled", True))
                    and pnode.get("invariant") != "hard"
                    and str(pnode.get("kind") or "") in ("selector", "sequence")
                    and "dispatch" in self.life.tree.path_of(req_parent)
                ):
                    parent = req_parent
                else:
                    parent = "awake_own"
            else:
                parent = "awake_own"
            if self._is_modulated_selector_parent(parent):
                node_tags = self._derive_branch_tags(parsed, latest_ep)
            else:
                raw_t = parsed.get("tags")
                if isinstance(raw_t, (list, tuple)) and raw_t:
                    node_tags = [str(t).strip() for t in raw_t if str(t).strip()]
                else:
                    node_tags = ("maintained", action, cand_skill_name)
        else:  # action == "solidify_branch"
            if "skill" in clean_do:
                if not cand_skill_name or cand_skill_name.startswith("builtin.") or cand_skill_row is None or not is_executable_skill_row(cand_skill_row):
                    return {
                        "solidified": False,
                        "action": action,
                        "reason": f"unknown_or_non_executable_skill:{cand_skill_name}",
                        "has_cognitive_context": has_cog,
                        **verdict_meta,
                    }
            elif "wake" not in clean_do:
                return {
                    "solidified": False,
                    "action": action,
                    "reason": f"branch_do_must_be_wake_or_skill:got={sorted(clean_do.keys())}",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
            parent = self._resolve_modulated_selector(
                req_parent or None,
                for_wake=("wake" in clean_do),
            )
            if not parent:
                return {
                    "solidified": False,
                    "action": action,
                    "reason": (
                        "no_enabled_modulated_selector_for_world_idle"
                        if is_world_idle_only_when(checked_when)
                        else "no_enabled_modulated_selector"
                    ),
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
            node_tags = self._derive_branch_tags(parsed, latest_ep)

        is_mod_parent = self._is_modulated_selector_parent(parent)
        raw_dec = parsed.get("decorator")
        checked_dec = None
        if raw_dec is not None or parsed.get("refractory") is not None or parsed.get("cooldown") is not None:
            try:
                checked_dec = normalize_branch_decorator(
                    raw_dec,
                    modulated=is_mod_parent,
                    raw_refractory=parsed.get("refractory"),
                    raw_cooldown=parsed.get("cooldown"),
                )
            except ValueError as exc:
                return {
                    "solidified": False,
                    "action": action,
                    "reason": f"invalid_decorator:{exc}",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
        raw_order = parsed.get("order")
        eff_order = (
            float(raw_order)
            if isinstance(raw_order, (int, float)) and not isinstance(raw_order, bool)
            else None
        )

        eff_about = str(parsed.get("about") or "").strip()
        if wake_hint:
            if self._is_generic_about(eff_about):
                eff_about = wake_hint
            elif wake_hint not in eff_about:
                eff_about = f"{eff_about} — {wake_hint}"
        if self._is_generic_about(eff_about):
            eff_about = summarize_leaf_about(checked_when, clean_do)

        when_canon = json.dumps(checked_when, sort_keys=True, ensure_ascii=False)
        raw_node_name = str(parsed.get("node_name") or "").strip()
        if raw_node_name:
            node_name = sanitize_node_name(raw_node_name)
            if self.life.tree.node(node_name) is not None:
                return {
                    "solidified": False,
                    "action": action,
                    "reason": f"duplicate_node_name:{node_name}",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
        else:
            prefix_map = {
                "solidify_reflex": "reflex",
                "solidify_inject": "inject",
                "solidify_skill": "skill",
                "solidify_branch": "explore",
            }
            prefix = prefix_map.get(action, "learned")
            kind_slug = str(latest_ep.get("trigger_kind") or "event").strip()
            base_name = sanitize_node_name(f"{prefix}_{kind_slug}")
            node_name = base_name
            if self.life.tree.node(node_name) is not None:
                suffix = sha256(f"{parent}|{when_canon}|{eff_about}")[:6]
                node_name = sanitize_node_name(f"{base_name[:57]}_{suffix}")
                seq_idx = 2
                while self.life.tree.node(node_name) is not None:
                    node_name = sanitize_node_name(f"{base_name[:54]}_{suffix}_{seq_idx}")
                    seq_idx += 1

        # Deduplicate identical soft nodes: under modulated competition selectors, distinct
        # branches may share an idle/world trigger while differing in tags, direction, or skill.
        is_mod_parent = self._is_modulated_selector_parent(parent)
        do_canon = json.dumps(clean_do, sort_keys=True, ensure_ascii=False)
        tags_canon = sorted(str(t).strip().lower() for t in node_tags if str(t).strip())
        for existing in nodes:
            if not (
                isinstance(existing, dict)
                and existing.get("parent") == parent
                and existing.get("invariant") == "soft"
                and json.dumps(existing.get("when") or {}, sort_keys=True, ensure_ascii=False) == when_canon
            ):
                continue
            if is_mod_parent:
                ex_do = json.dumps(existing.get("do") or {}, sort_keys=True, ensure_ascii=False)
                ex_tags = sorted(str(t).strip().lower() for t in (existing.get("tags") or ()) if str(t).strip())
                ex_about = str(existing.get("about") or "").strip().lower()
                if ex_do != do_canon or (ex_tags != tags_canon and ex_about != eff_about.lower()):
                    continue
            return {
                "solidified": False,
                "action": action,
                "reason": f"duplicate_predicate_with:{existing.get('name')}",
                "has_cognitive_context": has_cog,
                **verdict_meta,
            }

        # Gate 3: Positive Grounding Replay Gate — predicate MUST match >= 1 real settled episode
        # (or a `world.idle` continuous-drive tick for modulated exploration branches).
        grounding_default_facts = {
            "asleep": False,
            "drive": 2.0,
            "proactive_mode": "on",
            "pace_ok": True,
            "busy": False,
            "has_pending_work": False,
            "idle_backoff_ok": True,
        }
        positive_views: list[dict[str, Any]] = []
        observed_places: set[str] = set()
        for idx, ep in enumerate(settled):
            pl = ep["trigger_place"]
            if pl:
                observed_places.add(pl)
            ep_data = dict(ep.get("trigger_data") or {})
            if ep["trigger_tags"] and "tags" not in ep_data:
                ep_data["tags"] = list(ep["trigger_tags"])
            if ep["trigger_text"] and "text" not in ep_data:
                ep_data["text"] = ep["trigger_text"]
            positive_views.append(
                normalize_event_view(
                    {
                        "id": f"settled-{idx}",
                        "kind": ep["trigger_kind"],
                        "place": pl,
                        "scope": ep["trigger_scope"],
                        "own": ep["trigger_own"],
                        "provenance": ep["trigger_provenance"],
                        "data": ep_data,
                        "ts": ep["ts"] or now,
                    },
                    now=now,
                    default_facts=grounding_default_facts,
                )
            )
        if action == "solidify_branch" and is_mod_parent:
            positive_views.append(
                normalize_event_view(
                    {
                        "id": "modulated-idle-grounding",
                        "kind": "world.idle",
                        "place": latest_ep.get("trigger_place") or "main",
                        "scope": "internal",
                        "own": False,
                        "provenance": "internal",
                        "data": {"idle_seconds": 600.0, "unread_world_changes": 1},
                        "ts": now,
                    },
                    now=now,
                    default_facts=grounding_default_facts,
                )
            )

        matched_positive_views = [
            pv
            for pv in positive_views
            if replay_predicate_check(checked_when, positive_examples=[pv], negative_examples=(), now=now)[0]
        ]
        if not matched_positive_views:
            return {
                "solidified": False,
                "action": action,
                "reason": "predicate_did_not_match_any_settled_episode",
                "has_cognitive_context": has_cog,
                **verdict_meta,
            }

        # Gate 4: Position-Based Negative Preemption Sentinel Replay Gate + AST Structural Guard.
        if self._mount_requires_preemption_sentinels(parent, clean_do, order=eff_order):
            observed_peer_contexts = extract_peer_contexts_from_views(matched_positive_views)
            sentinel_places = set(observed_places) | set(extract_places_from_condition(checked_when))
            negative_sentinels = build_negative_sentinel_views(
                sentinel_places,
                now=now,
                observed_peer_contexts=observed_peer_contexts,
            )
            ok_neg, neg_reason = replay_predicate_check(
                checked_when,
                positive_examples=(),
                negative_examples=negative_sentinels,
                now=now,
            )
            if not ok_neg:
                return {
                    "solidified": False,
                    "action": action,
                    "reason": f"safety_sentinel_rejected:{neg_reason}",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }
            if predicate_targets_room_handoff(checked_when):
                return {
                    "solidified": False,
                    "action": action,
                    "reason": "safety_sentinel_rejected:sentinel-room-handoff-ast:room.handoff_preemption_disallowed",
                    "has_cognitive_context": has_cog,
                    **verdict_meta,
                }

        # Gate 5: Tree-level reachability + Native Git Invariant Gate + atomic commit via solidify_one_shot.
        sol = self.solidify_one_shot(
            node_name=node_name,
            when=checked_when,
            do=clean_do,
            about=eff_about[:160],
            parent=parent,
            order=eff_order,
            tags=node_tags,
            decorator=checked_dec,
            effects=parsed.get("effects"),
            action_settled=True,
            positive_examples=matched_positive_views,
            authority=authority,
            chat=chat,
        )
        if sol.ok and action == "solidify_branch" and verdict == "valuable":
            dynamics = getattr(self.life.tree, "dynamics", None)
            if dynamics is not None:
                cur_st = dynamics.state_of(sol.node_name)
                cur_w = cur_st.slow_weight if cur_st is not None else 1.0
                if cur_w < 1.08:
                    dynamics.set_slow_weight(sol.node_name, 1.08, now=now, persist=True)
        return {
            "solidified": sol.ok,
            "action": action,
            "node_name": sol.node_name,
            "parent": parent,
            "tags": list(node_tags),
            "when": checked_when,
            "do": clean_do,
            "commit_sha": sol.commit_sha,
            "reason": sol.reason,
            "has_cognitive_context": has_cog,
            **verdict_meta,
        }
