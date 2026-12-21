"""An identity's growing Standard Behavior Tree (Format 8, single-root + native Git).

Strictly follows textbook Standard Behavior Tree semantics (Colledanchise & Ögren /
BehaviorTree.CPP / ROS 2 Nav2) with ZERO custom traversal dialects and ZERO `learned_*`
container ghettos:
  - Single canonical root (`root`, `Parallel[collect]`) and ONE universal `tick(root, B)`:
      selector  (?)  left-to-right exclusive priority; short-circuits on first SUCCESS/RUNNING
                     and halts any previously RUNNING right siblings.
      sequence  (->) left-to-right ordered chain; re-evaluates preconditions every tick;
                     returns first FAILURE/RUNNING, SUCCESS when all children succeed.
      parallel  (=>) evaluates all enabled children in the same tick without short-circuiting;
                     writes situated context (`inject` leaves) to the Blackboard while running
                     safety and priority dispatch in the same standard tick.
  - Standard decorators (optional `decorator` dict on any node):
      inverter, cooldown (seconds), retry (max_attempts), force_success, subtree (target_name).
  - Node Structural Equivalence:
      Every node is a first-class citizen in one unified tree, differing ONLY in
      `invariant` (`"hard"` vs `"soft"`). Any `soft` leaf or subtree can be edited, moved,
      disabled, or wrapped in-place (`op="wrap"`) into arbitrarily deep semantic subtrees.
  - Native Git Version Control (`<identity>/tree/.git/`):
      One-file-per-node layout (`manifest.json` + `nodes/<name>.json`) with fractional
      `(parent, order)` ordering so orthogonal extension & rule branches merge cleanly via
      stock `git merge`. Runtime telemetry (`uses`, `done`, `failed`, `last`, `evidence`)
      lives outside Git in `<identity>/tree-stats.json` so `git status` stays clean across
      unlimited ticks.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
import fnmatch
import inspect
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Iterable, Sequence

from harness.sdk import Reflexes, atomic_write
from harness_agent.memory.state import read
from harness_agent.tree.dynamics import (
    DEFAULT_FLIP_HORIZON,
    DYNAMICS_FILENAME,
    REFRACTORY_THRESHOLD,
    SLOW_WEIGHT_BASELINE,
    CognitiveDynamics,
)
from harness_agent.tree.tree_git import (
    CANONICAL_CONTROL_NODES,
    FORMAT,
    SEED_NODE_NAMES,
    SELECTOR_SELECTIONS,
    T_MIN_HARD_NODES,
    TreeGitRepo,
    _canonical_node_payload,
    _node_filename,
    init_tree_repo,
    load_nodes_from_dir,
    node_display_label,
    remove_node_file,
    tree_migration_lock,
    write_node_file,
)

# Standard Behavior Tree three-state return codes.
SUCCESS = "SUCCESS"
FAILURE = "FAILURE"
RUNNING = "RUNNING"
STATUSES = (SUCCESS, FAILURE, RUNNING)

NODE_KINDS = ("selector", "sequence", "parallel", "leaf")
PARALLEL_POLICIES = ("collect", "all", "any")
INVARIANTS = ("hard", "soft")
ANSWERS = ("skill", "inject", "wake", "stop", "block_stop", "remind", "body", "nothing")
DEFAULT_BEFORE_STOP_MAX_BLOCKS = 2
MAX_BEFORE_STOP_BLOCKS = 5
BODY_FRAME_FIELDS = frozenset({"mood", "activity", "gesture", "note"})
NOTIFY_KINDS = ("approval", "limit", "failed", "login")
EVIDENCE = ("builtin", "owner", "proposed", "own_test", "replayed", "effective")
EVIDENCE_RANK = {"proposed": 0, "own_test": 1, "replayed": 2, "effective": 3}
HABIT_STAGES = ("proposed", "shadow", "active")

# Stateless read-only context providers P_ctx (0 token unless assembled by an `inject` leaf).
CONTEXT_PROVIDERS = (
    "wake_envelope",
    "clock",
    "budget",
    "calendar",
    "intentions",
    "spaces_overview",
    "places",
    "norms",
    "tree_outline",
    "place_verbs",
    "plan_contract",
    "action_ledger",
    "experience",
    "curated_experience_shared",
    "open_commitments",
    "open_commitments_shared",
    "shadow_habits",
    "hot_memory",
)
# Providers restricted by L4 safety boundary when `chat_others == True` (Theorem 3.1 + I8 defense-in-depth).
PRIVATE_CONTEXT_PROVIDERS = frozenset({
    "wake_envelope",
    "budget",
    "calendar",
    "intentions",
    "spaces_overview",
    "places",
    "norms",
    "tree_outline",
    "experience",
    "open_commitments",
    "shadow_habits",
})

# Canonical core facts documented for convenience; Blackboard fact paths are open-ended
# (any dotted path such as `action.name`, `action.args.path`, `idle_seconds`, etc. is valid).
FACTS = (
    "battery",
    "owner_active",
    "owner_idle_seconds",
    "desktop_input_active",
    "desktop_input_idle_seconds",
    "working_in",
    "asleep",
    "sleep_notified",
    "paused",
    "busy",
    "hour",
    "weekday",
    "is_weekend",
    "hours_left_today",
    "daily_budget",
    "own_left_usd",
    "own_budget_ratio",
    "own_spent_1h_usd",
    "own_hourly_allowance_usd",
    "own_calls_1h",
    "own_hourly_calls_allowance",
    "pace_ok",
    "proactive_mode",
    "learning_mode",
    "chat_mode",
    "chat_kind",
    "chat_others",
    "chat_trust",
    "room_addressed",
    "room_from_owner",
    "room_addressed_other",
    "room_pending_count",
    "chat_busy",
    "place_thread_busy",
    "has_pending_work",
    "idle_seconds",
    "chat_quiet_seconds",
    "pending_review",
    "pending_review_chat",
    "unconsolidated_turns",
    "unconsolidated_memories",
    "substantive_turns_since_dream",
    "memory_delta_count",
    "hot_memory_ratio",
    "store_memory_ratio",
    "since_consolidated",
    "workspace_used_mb",
    "workspace_quota_mb",
    "workspace_usage_ratio",
    "calendar_active_block",
    "upcoming_blocks_today",
    "free_slot_minutes",
    "settled_unmaintained_episodes",
    "idle_settled",
    "fault_backoff_active",
    "idle_backoff_ok",
    "context_fill_ratio",
    "context_fill_source",
    "compacting",
    "compact_backoff_ok",
    "uncurated_experience",
    "habit_evidence_ready",
    "last_assistant_message",
    "stop_block_count",
    "stop_hook_active",
    "turn_level",
    "turn_whose",
    "job_kind",
    "tool_calls_in_turn",
    "tool_calls_count",
    "skills_invoked_in_turn",
    "unclosed_contracts",
    "unclosed_contract_count",
    "turn_has_unclosed_contract",
    "open_active_holes",
    "open_active_holes_count",
    "pending_receipts_in_turn",
    "turn_has_pending_receipt",
    "turn_has_scheduled_followup",
)

PROTECTED_EVENTS = frozenset({
    "owner.message",
    "approval.waiting",
    "channel.login_expired",
    "sleep.deferred_ready",
})
PROMOTE_USES, PROMOTE_RATE = 1, 0.8
# A learned node is disabled once at least DEMOTE_USES of its last RECENT_OUTCOMES outcomes are
# known and fewer than DEMOTE_RATE of them succeeded.
DEMOTE_USES, DEMOTE_RATE, RECENT_OUTCOMES = 3, 0.25, 10


def is_executable_skill_row(srow: dict[str, Any] | None) -> bool:
    """True when `srow` represents a live, non-archived executable program skill
    (not a `SKILL.md`-only behavior without `program.py`)."""
    if not isinstance(srow, dict) or not srow:
        return False
    if srow.get("archived"):
        return False
    if srow.get("instructions_only"):
        return False
    if str(srow.get("kind") or "program").strip().lower() == "behavior":
        return False
    return True

_FACT_OPS = frozenset({
    "is", "not_is", "in", "not_in", "has", "contains", "matches",
    "below", "lte", "above", "gte", "exists",
})

# Legacy Format 1..7 builtin node names mapped to their Format 8 equivalents during migration.
_LEGACY_BUILTIN_MAP = {
    "named": "named",
    "failed": "action_failed",
    "action_failed": "action_failed",
    "approval": "approval_waiting",
    "approval_waiting": "approval_waiting",
    "backlog_piled": "unhandled_world",
    "unhandled_world": "unhandled_world",
    "idle_recheck": "active_idle",
    "active_idle": "active_idle",
    "sleep_notice": "sleep_entered",
    "sleep_entered": "sleep_entered",
    "desktop_yield": "desktop_yield",
    "channel_login_expired": "channel_login_expired",
    "owner_message": "owner_message",
    "owner_calendar_due": "owner_calendar_due",
    "agent_calendar_due": "agent_calendar_due",
    "deferred_wakeup": "deferred_wakeup",
    "learning_evolution": "learning_evolution",
    "dreaming": "dreaming",
    "quiet_review": "quiet_review",
    "intention_due": "intention_due",
    "practice_due": "practice_due",
    "ctx_owner_private": "base_context",
    "ctx_autonomous_wake": "wake_context",
    "ctx_plan_mode": "plan_mode_context",
    "ctx_shared_space": "shared_space_context",
}

_LEGACY_DROPPED_SLOTS = frozenset({
    "midnight_reset",
    "morning_brief",
    "ctx_private",
    "ctx_learned",
    "learned_reactive",
    "learned_proactive",
    "proactive_act",
    "proactive_wakes",
})


def check_decorator(decorator: Any) -> dict | None:
    """Validate optional standard Behavior Tree decorator specification."""
    if decorator is None:
        return None
    if not isinstance(decorator, dict) or not decorator:
        raise ValueError("decorator must be a nonempty object: inverter, cooldown, refractory, retry, force_success, or subtree")
    allowed = {"inverter", "cooldown", "refractory", "retry", "force_success", "subtree"}
    unknown = set(decorator) - allowed
    if unknown:
        raise ValueError(f"unknown decorator key(s): {', '.join(sorted(unknown))}")
    out: dict[str, Any] = {}
    if "inverter" in decorator:
        out["inverter"] = bool(decorator["inverter"])
    if "force_success" in decorator:
        out["force_success"] = bool(decorator["force_success"])
    if "cooldown" in decorator:
        cd = float(decorator["cooldown"])
        if cd < 0:
            raise ValueError("cooldown must be >= 0 seconds")
        out["cooldown"] = cd
    if "refractory" in decorator:
        # Soft pacing: the node's fatigue recovers on this timescale and real drives shift it.
        rf = float(decorator["refractory"])
        if rf <= 0 or rf > 7 * 86400:
            raise ValueError("refractory must be > 0 and <= 604800 seconds")
        out["refractory"] = rf
    if "retry" in decorator:
        attempts = int(decorator["retry"])
        if attempts < 1 or attempts > 10:
            raise ValueError("retry must be between 1 and 10")
        out["retry"] = attempts
    if "subtree" in decorator:
        target = str(decorator["subtree"] or "").strip()
        if not target:
            raise ValueError("subtree decorator requires a target node name")
        out["subtree"] = target
    return out


def check_condition(condition, depth=0) -> dict:
    """Validate an objective Blackboard/event/outcome/action condition (open-ended, schema-agnostic)."""
    if depth > 12 or not isinstance(condition, dict) or len(condition) == 0:
        raise ValueError("a condition is an object: always, event, outcome, action, fact, all, any or not")
    keys = set(condition)
    if keys == {"always"}:
        return {"always": bool(condition["always"])}
    if keys & {"all", "any"}:
        (name,) = keys & {"all", "any"}
        if keys != {name} or not isinstance(condition[name], list) or not condition[name]:
            raise ValueError(f"{name} is a nonempty list of conditions")
        return {name: [check_condition(part, depth + 1) for part in condition[name]]}
    if "not" in keys:
        if keys != {"not"}:
            raise ValueError("not takes one condition")
        return {"not": check_condition(condition["not"], depth + 1)}
    if "event" in keys:
        if not keys <= {"event", "match", "place", "own"}:
            raise ValueError("an event condition is {event, match?, place?, own?}")
        if "own" in condition and not isinstance(condition["own"], bool):
            raise ValueError("event.own must be boolean")
        kinds = condition["event"]
        if not (isinstance(kinds, str) or (isinstance(kinds, list) and kinds and all(isinstance(k, str) for k in kinds))):
            raise ValueError("event is a kind, a list of kinds, or *")
        match = condition.get("match", {})
        if not isinstance(match, dict):
            raise ValueError("match is {field: value}")
        for k, v in match.items():
            if isinstance(v, dict) and not (set(v) <= {"matches", "contains", "in", "not_is", "below", "above", "lte", "gte"}):
                raise ValueError(
                    f"match[{k!r}] must be a scalar, list, or operator dict; "
                    "match looks up keys directly inside event.data (e.g. {'ok': true}, not {'data': {'ok': true}})"
                )
        return dict(condition)
    if "action" in keys:
        if not keys <= {"action", "match", "place"}:
            raise ValueError("an action condition is {action, match?, place?}")
        verbs = condition["action"]
        if not (isinstance(verbs, str) or (isinstance(verbs, list) and verbs and all(isinstance(v, str) for v in verbs))):
            raise ValueError("action is an open verb string, a list of verbs, or *")
        match = condition.get("match", {})
        if not isinstance(match, dict):
            raise ValueError("action.match is {field: value}")
        return dict(condition)
    if "outcome" in keys:
        if not keys <= {"outcome", "verb", "place"}:
            raise ValueError("an outcome condition is {outcome: [ends], verb?, place?}")
        ends = condition["outcome"]
        if not isinstance(ends, list) or not ends or not set(ends) <= {"done", "refused", "failed", "cancelled", "unknown"}:
            raise ValueError("outcome lists ends: done, refused, failed, cancelled, unknown")
        return dict(condition)
    if "drive_gte" in keys:
        if keys != {"drive_gte"}:
            raise ValueError("a drive_gte condition is {'drive_gte': number}")
        val = condition["drive_gte"]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError("drive_gte must be a number")
        return {"drive_gte": float(val)}
    if "fact" in keys:
        path = condition["fact"]
        if not isinstance(path, str) or not path.strip():
            raise ValueError("fact must be a nonempty Blackboard key or dotted path")
        ops = keys - {"fact"}
        if len(ops) != 1 or not ops <= _FACT_OPS:
            raise ValueError(f"a fact condition has one operator from {', '.join(sorted(_FACT_OPS))}")
        if "in" in condition and not isinstance(condition["in"], (list, tuple)):
            raise ValueError("fact `in` requires a list of values")
        if "not_in" in condition and not isinstance(condition["not_in"], (list, tuple)):
            raise ValueError("fact `not_in` requires a list of values")
        return dict(condition)
    raise ValueError("a condition is always, event, outcome, action, fact, all, any or not")


def check_answer(answer):
    """Validate an action leaf answer: skill, inject, wake, stop(+remind), block_stop, remind, body, or nothing."""
    if answer is None:
        return None
    if not isinstance(answer, dict) or not answer:
        raise ValueError("an answer is one of: skill, inject, wake, stop, block_stop, remind, body, or nothing")
    kinds = set(answer) - {"args", "notify"}
    valid = ({"skill"}, {"inject"}, {"wake"}, {"stop"}, {"stop", "remind"}, {"block_stop"}, {"remind"}, {"body"}, {"nothing"})
    if kinds not in valid or ("args" in answer and kinds != {"skill"}):
        raise ValueError("an answer is one of: skill, inject, wake, stop, block_stop, remind, body, or nothing "
                         "(stopping may come with a reminder)")
    if "notify" in answer and answer["notify"] not in NOTIFY_KINDS:
        raise ValueError(f"notify is one of {', '.join(NOTIFY_KINDS)}")
    if "skill" in answer and (not isinstance(answer["skill"], str) or not answer["skill"].strip()):
        raise ValueError("skill names the skill to call")
    if "inject" in answer:
        inj = answer["inject"]
        if isinstance(inj, str):
            if not inj.strip():
                raise ValueError("inject text must be nonempty")
            return {**answer, "inject": {"text": inj.strip()}}
        if isinstance(inj, dict):
            text = str(inj.get("text") or "").strip()
            mem = inj.get("memory") or []
            sk = inj.get("skills") or []
            provs = inj.get("providers") or []
            if not isinstance(mem, list) or not isinstance(sk, list) or not isinstance(provs, list):
                raise ValueError("inject.providers, inject.memory, and inject.skills must be lists of strings")
            cleaned_provs = [str(p).strip() for p in provs if str(p).strip()]
            unknown_provs = [p for p in cleaned_provs if p not in CONTEXT_PROVIDERS]
            if unknown_provs:
                raise ValueError(
                    f"unknown inject provider(s): {', '.join(unknown_provs)} "
                    f"(allowed: {', '.join(CONTEXT_PROVIDERS)})"
                )
            if not text and not mem and not sk and not cleaned_provs:
                raise ValueError("inject must specify providers, text, memory, or skills")
            cleaned = {
                **({"providers": cleaned_provs} if cleaned_provs else {}),
                **({"text": text} if text else {}),
                **({"memory": [str(m).strip() for m in mem if str(m).strip()]} if mem else {}),
                **({"skills": [str(s).strip() for s in sk if str(s).strip()]} if sk else {}),
                **({"id": str(inj["id"]).strip()} if inj.get("id") else {}),
            }
            return {**answer, "inject": cleaned}
        raise ValueError("inject is a string or {providers?, text?, memory?, skills?, id?}")
    if "remind" in answer and not isinstance(answer["remind"], str):
        raise ValueError("remind is the text to remind the owner with")
    if "wake" in answer:
        wake = answer["wake"]
        if isinstance(wake, bool):
            if not wake:
                raise ValueError("wake must be true or {whose, mode?}")
        elif isinstance(wake, dict):
            allowed_wake = {"whose", "mode", "reflex_miss", "settle_on_quiet", "emit_settled"}
            unknown_wake = set(wake) - allowed_wake
            if unknown_wake:
                raise ValueError(f"unknown wake key(s): {', '.join(sorted(unknown_wake))}")
            if wake.get("whose") not in ("owner", "own", "from_event", "from_outcome"):
                raise ValueError("wake.whose is owner, own, from_event or from_outcome")
            if wake.get("mode", "wake") not in ("turn", "wake"):
                raise ValueError("wake.mode is turn or wake")
            for bkey in ("reflex_miss", "settle_on_quiet", "emit_settled"):
                if bkey in wake and not isinstance(wake[bkey], bool):
                    raise ValueError(f"wake.{bkey} must be boolean")
        else:
            raise ValueError("wake must be true or {whose, mode?}")
    if "stop" in answer:
        stop = answer["stop"]
        if stop is True or stop in ("chat", "all"):
            pass
        elif isinstance(stop, dict) and set(stop) in ({"place_kind"}, {"place"}):
            pass
        else:
            raise ValueError("stop is true, 'chat', 'all', {'place_kind': ...} or {'place': ...}")
    if "block_stop" in answer:
        bs = answer["block_stop"]
        if bs is True:
            return {**answer, "block_stop": True}
        if isinstance(bs, str):
            text = bs.strip()
            if not text:
                raise ValueError("block_stop string reason must be nonempty")
            return {**answer, "block_stop": {"reason": text}}
        if isinstance(bs, dict):
            allowed_bs = {"reason", "max_blocks", "detail"}
            unknown_bs = set(bs) - allowed_bs
            if unknown_bs:
                raise ValueError(f"unknown block_stop key(s): {', '.join(sorted(unknown_bs))}")
            cleaned_bs: dict[str, Any] = {}
            if "reason" in bs:
                r = str(bs.get("reason") or "").strip()
                if not r:
                    raise ValueError("block_stop.reason must be a nonempty string")
                cleaned_bs["reason"] = r
            if "detail" in bs and bs["detail"] is not None:
                d = str(bs["detail"]).strip()
                if d:
                    cleaned_bs["detail"] = d
            if "max_blocks" in bs and bs["max_blocks"] is not None:
                mb = bs["max_blocks"]
                if isinstance(mb, bool) or not isinstance(mb, int) or mb < 1 or mb > MAX_BEFORE_STOP_BLOCKS:
                    raise ValueError(f"block_stop.max_blocks must be an integer between 1 and {MAX_BEFORE_STOP_BLOCKS}")
                cleaned_bs["max_blocks"] = mb
            if not cleaned_bs:
                raise ValueError("block_stop object must specify at least 'reason' or 'max_blocks'")
            return {**answer, "block_stop": cleaned_bs}
        raise ValueError("block_stop must be true, a nonempty reason string, or {reason?, max_blocks?, detail?}")
    if "body" in answer:
        body = answer["body"]
        if not isinstance(body, dict) or not body:
            raise ValueError("body must be a nonempty object with mood, activity, gesture, or note")
        unknown_body = set(body) - BODY_FRAME_FIELDS
        if unknown_body:
            raise ValueError(
                f"unknown body key(s): {', '.join(sorted(unknown_body))} "
                f"(allowed: {', '.join(sorted(BODY_FRAME_FIELDS))})"
            )
        cleaned_body: dict[str, str] = {}
        for k, v in body.items():
            if v is None:
                continue
            if not isinstance(v, str):
                raise ValueError(f"body.{k} must be a string")
            s = v.strip()
            if s:
                cleaned_body[k] = s
        if not cleaned_body:
            raise ValueError("body must specify at least one nonempty field from mood, activity, gesture, or note")
        return {**answer, "body": cleaned_body}
    return dict(answer)


_MISSING = object()


def _lookup(obj: Any, path: str) -> Any:
    """Resolve a flat key or dotted path on nested dicts, returning `_MISSING` if absent."""
    if not isinstance(obj, dict):
        return _MISSING
    if path in obj:
        return obj[path]
    cur: Any = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return _MISSING
    return cur


def _value(obj: Any, path: str) -> Any:
    """Resolve a flat key or dotted path on nested dicts."""
    val = _lookup(obj, path)
    return None if val is _MISSING else val


def _match_value(have: Any, wanted: Any) -> bool:
    if isinstance(wanted, list):
        if isinstance(have, (list, tuple, set)):
            return bool(wanted) and (have in wanted or all(item in have for item in wanted))
        return have in wanted
    if isinstance(wanted, dict):
        if not wanted:
            return False
        matched_any = False
        if "matches" in wanted:
            matched_any = True
            pat = str(wanted["matches"])
            if isinstance(have, (list, tuple, set)):
                if not any(fnmatch.fnmatch(str(item), pat) for item in have):
                    return False
            elif have is None or not fnmatch.fnmatch(str(have), pat):
                return False
        if "contains" in wanted:
            matched_any = True
            needle = wanted["contains"]
            if isinstance(have, str):
                if str(needle).lower() not in have.lower():
                    return False
            elif isinstance(have, (list, tuple, set)):
                if needle not in have:
                    return False
            else:
                return False
        if "in" in wanted:
            matched_any = True
            if have not in wanted["in"]:
                return False
        if "not_is" in wanted:
            matched_any = True
            if have == wanted["not_is"]:
                return False
        for op_key in ("below", "lte", "above", "gte"):
            if op_key in wanted:
                matched_any = True
                if have is None:
                    return False
                try:
                    rhs = wanted[op_key]
                    if op_key == "below" and not (have < rhs):
                        return False
                    if op_key == "lte" and not (have <= rhs):
                        return False
                    if op_key == "above" and not (have > rhs):
                        return False
                    if op_key == "gte" and not (have >= rhs):
                        return False
                except TypeError:
                    return False
        return matched_any
    return have == wanted


_DRIVE_EPS = 1e-9


def _node_key_for_drive(node: Any) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        return str(node.get("name") or "")
    return str(getattr(node, "name", "") or "")


def _exact_effective_drive(
    dyn: Any,
    node: Any,
    *,
    now: float,
    loops: Iterable[Any] | None = None,
) -> float:
    """Evaluate continuous drive `D_b(t)` at full float64 precision without 5-decimal rounding
    staircase artifacts, staying 100% faithful to `dyn.effective_drive` overrides."""
    loop_tuple = tuple(loops) if loops else ()
    eff = float(dyn.effective_drive(node, now=now, loops=loop_tuple))
    if (
        hasattr(dyn, "_lock")
        and hasattr(dyn, "_states")
        and callable(getattr(dyn, "_recovered_weight", None))
        and callable(getattr(dyn, "_decayed_values", None))
        and callable(getattr(dyn, "node_loop_drive", None))
        and hasattr(dyn, "beta_activation")
        and hasattr(dyn, "gamma_fatigue")
    ):
        name = _node_key_for_drive(node)
        with dyn._lock:
            st = dyn._states.get(name)
            if st is None:
                w, a, f = 1.0, 0.0, 0.0
            else:
                w = float(dyn._recovered_weight(st, now))
                a, f = dyn._decayed_values(st, now)
        tension = float(dyn.node_loop_drive(node, now, loop_tuple))
        raw = w + float(dyn.beta_activation) * float(a) - float(dyn.gamma_fatigue) * float(f) + tension
        if abs(raw - eff) <= 5.01e-6:
            return raw
    return eff


def _exact_recovery_drive(
    dyn: Any,
    node: Any,
    *,
    now: float,
    loops: Iterable[Any] | None = None,
) -> float:
    """Evaluate refractory recovery signal `R_b(t)` at full float64 precision, staying 100%
    faithful to `dyn.recovery_drive` overrides."""
    loop_tuple = tuple(loops) if loops else ()
    rec = float(dyn.recovery_drive(node, now=now, loops=loop_tuple))
    if (
        hasattr(dyn, "_lock")
        and hasattr(dyn, "_states")
        and callable(getattr(dyn, "_decayed_values", None))
        and callable(getattr(dyn, "node_loop_drive", None))
        and hasattr(dyn, "gamma_fatigue")
    ):
        name = _node_key_for_drive(node)
        with dyn._lock:
            st = dyn._states.get(name)
            f = 0.0 if st is None else float(dyn._decayed_values(st, now)[1])
        tension = float(dyn.node_loop_drive(node, now, loop_tuple))
        raw = SLOW_WEIGHT_BASELINE - float(dyn.gamma_fatigue) * f + tension
        if abs(raw - rec) <= 5.01e-6:
            return raw
    return rec


def _exact_gate_drive(
    dyn: Any,
    node: Any,
    *,
    now: float,
    loops: Iterable[Any] | None = None,
) -> float:
    """Evaluate competition gate drive `D_b(t) = w_b(t) - gamma_f * f_b(t) + tension_b(t)`
    (excluding fast afterglow, matching `EquilibriumDynamics.gate_drive(..., precise=True)`)."""
    loop_tuple = tuple(loops) if loops else ()
    gd_fn = getattr(dyn, "gate_drive", None)
    if callable(gd_fn):
        sig = inspect.signature(gd_fn)
        params = sig.parameters
        if "precise" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return float(gd_fn(node, now=now, loops=loop_tuple, precise=True))
        return float(gd_fn(node, now=now, loops=loop_tuple))
    if (
        hasattr(dyn, "_lock")
        and hasattr(dyn, "_states")
        and callable(getattr(dyn, "_recovered_weight", None))
        and callable(getattr(dyn, "_decayed_values", None))
        and callable(getattr(dyn, "node_loop_drive", None))
        and hasattr(dyn, "gamma_fatigue")
    ):
        name = _node_key_for_drive(node)
        with dyn._lock:
            st = dyn._states.get(name)
            if st is None:
                w, f = SLOW_WEIGHT_BASELINE, 0.0
            else:
                w = float(dyn._recovered_weight(st, now))
                f = float(dyn._decayed_values(st, now)[1])
        tension = float(dyn.node_loop_drive(node, now, loop_tuple))
        return w - float(dyn.gamma_fatigue) * f + tension
    return _exact_effective_drive(dyn, node, now=now, loops=loop_tuple)


def holds(condition: dict, view: dict) -> bool:
    """Evaluate a pure read-only Condition against Blackboard `view` ({event?, action?, facts, now})."""
    if "always" in condition:
        return bool(condition["always"])
    if "all" in condition:
        return all(holds(part, view) for part in condition["all"])
    if "any" in condition:
        return any(holds(part, view) for part in condition["any"])
    if "not" in condition:
        return not holds(condition["not"], view)
    event = view.get("event")
    if "event" in condition:
        if not event or event.get("kind") == "asp.outcome":
            return False
        kinds = condition["event"]
        if kinds != "*" and event.get("kind") not in ([kinds] if isinstance(kinds, str) else kinds):
            return False
        if condition.get("place") and event.get("place") != condition["place"]:
            return False
        data = event.get("data") or {}
        match = condition.get("match") or {}
        event_is_own = bool(event.get("own"))
        # Explicit opt-in invariant for `own=True` events:
        # An event branch that does NOT explicitly declare `own` (via top-level `own`,
        # `match.own`, or `match.provenance`) matches only outside (`own=False`) events,
        # preventing existing branches written for external changes from firing on the
        # agent's own edits. Internal host handoffs (`room.handoff`) remain dispatched by `named`.
        explicit_own = ("own" in condition) or ("own" in match) or ("provenance" in match)
        if "own" in condition and event_is_own != bool(condition["own"]):
            return False
        if event_is_own and not explicit_own and event.get("kind") != "room.handoff":
            return False
        for field_name, wanted in match.items():
            # Host envelope `scope`, `own`, and `provenance` are strictly trusted and NEVER read from untrusted event data.
            if field_name == "scope":
                have = event.get("scope")
            elif field_name == "own":
                have = event_is_own
            elif field_name == "provenance":
                have = event.get("provenance") or ("own" if event_is_own else "external")
            else:
                have = _value(data, field_name)
                if have is None and field_name in ("addressed", "place", "by", "source"):
                    have = event.get(field_name)
            if not _match_value(have, wanted):
                return False
        return True
    if "action" in condition:
        act = view.get("action")
        if act is None:
            act = (view.get("facts") or {}).get("action")
        if not isinstance(act, dict):
            return False
        candidates = {
            v for v in (act.get("name"), act.get("verb"), act.get("tool"))
            if isinstance(v, str) and v
        }
        aliases = act.get("aliases")
        if isinstance(aliases, (list, tuple, set)):
            for alias in aliases:
                if isinstance(alias, str) and alias:
                    candidates.add(alias)
        verbs = condition["action"]
        wanted_verbs = [verbs] if isinstance(verbs, str) else list(verbs)
        if verbs != "*" and not any(v in wanted_verbs for v in candidates):
            return False
        if condition.get("place") and act.get("place") != condition["place"]:
            return False
        args = act.get("args") if isinstance(act.get("args"), dict) else {}
        for field_name, wanted in (condition.get("match") or {}).items():
            have = _value(args, field_name)
            if have is None:
                have = _value(act, field_name)
            if not _match_value(have, wanted):
                return False
        return True
    if "outcome" in condition:
        if not event or event.get("kind") != "asp.outcome" or event.get("end") not in condition["outcome"]:
            return False
        if condition.get("verb") and event.get("verb") != condition["verb"]:
            return False
        return not condition.get("place") or event.get("place") == condition["place"]
    if "drive_gte" in condition:
        threshold = float(condition["drive_gte"])
        dyn = view.get("_dynamics") or view.get("dynamics")
        node_ref = view.get("_node")
        if dyn is not None and node_ref is not None:
            now_val = float(view.get("now") if view.get("now") is not None else time.time())
            loops = view.get("loops") or ()
            return _exact_effective_drive(dyn, node_ref, now=now_val, loops=loops) >= threshold - _DRIVE_EPS
        facts = view.get("facts") or {}
        if "drive" in facts and isinstance(facts["drive"], (int, float)):
            return float(facts["drive"]) >= threshold - _DRIVE_EPS
        return 1.0 >= threshold - _DRIVE_EPS
    if "fact" in condition:
        facts = view.get("facts") or {}
        path = condition["fact"]
        have = _value(facts, path)
        if have is None and path.startswith("action.") and isinstance(view.get("action"), dict):
            have = _value(view["action"], path[len("action."):])
        if "exists" in condition:
            return (have is not None) == bool(condition["exists"])
        if "is" in condition:
            return have == condition["is"]
        if "not_is" in condition:
            return have != condition["not_is"]
        if "in" in condition:
            return have in condition["in"]
        if "not_in" in condition:
            return have not in condition["not_in"]
        if "has" in condition:
            return isinstance(have, (list, tuple, set)) and condition["has"] in have
        if "contains" in condition:
            needle = condition["contains"]
            if isinstance(have, str):
                return str(needle).lower() in have.lower()
            if isinstance(have, (list, tuple, set)):
                return needle in have
            return False
        if "matches" in condition:
            pat = str(condition["matches"])
            if isinstance(have, (list, tuple, set)):
                return any(fnmatch.fnmatch(str(item), pat) for item in have)
            return have is not None and fnmatch.fnmatch(str(have), pat)
        if have is None:
            return False
        try:
            if "below" in condition:
                return have < condition["below"]
            if "lte" in condition:
                return have <= condition["lte"]
            if "above" in condition:
                return have > condition["above"]
            if "gte" in condition:
                return have >= condition["gte"]
        except TypeError:
            return False
    return False


def extract_matched_condition(condition: Any, view: dict | None = None) -> dict[str, Any] | None:
    """Extract the concrete non-trivial (`always`-stripped) condition predicate(s) that
    actually held under `view` so causal ledger provenance records real gating predicates
    rather than trivial `always` pass-throughs."""
    if not isinstance(condition, dict) or not condition:
        return None
    if "always" in condition:
        return None
    if "all" in condition and isinstance(condition["all"], list):
        parts = [
            p for p in (extract_matched_condition(sub, view) for sub in condition["all"])
            if p is not None
        ]
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else {"all": parts}
    if "any" in condition and isinstance(condition["any"], list):
        branches = condition["any"]
        if view is not None:
            matched = [sub for sub in branches if isinstance(sub, dict) and holds(sub, view)]
            if matched:
                parts = [
                    p for p in (extract_matched_condition(sub, view) for sub in matched)
                    if p is not None
                ]
                if not parts:
                    return None
                return parts[0] if len(parts) == 1 else {"any": parts}
        parts = [
            p for p in (extract_matched_condition(sub, view) for sub in branches)
            if p is not None
        ]
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else {"any": parts}
    return deepcopy(condition)


def holds_tri(
    condition: dict,
    view: dict,
    *,
    missing_out: set[str] | None = None,
) -> bool | None:
    """Kleene strong three-valued (`True` | `False` | `None = Unknown`) condition evaluator
    for offline trace replay & dry-run preview (`no_silent_state_folding`).

    Strictly preserves live `holds()` semantics untouched; differs ONLY when a `fact` key
    referenced by `condition` is absent from `view['facts']`:
      - Missing fact -> `None` (`Unknown`) and recorded in `missing_out` (if provided).
      - `not(None)` -> `None` (NEVER turns an unrecorded fact into `True`).
      - `all([...])`: any `False` -> `False`; else any `None` -> `None`; else `True`.
      - `any([...])`: any `True` -> `True`; else any `None` -> `None`; else `False`.
    """
    if "always" in condition:
        return bool(condition["always"])
    if "all" in condition:
        saw_unknown = False
        local_missing: set[str] | None = set() if missing_out is not None else None
        for part in condition["all"]:
            res = holds_tri(part, view, missing_out=local_missing)
            if res is False:
                return False
            if res is None:
                saw_unknown = True
        if saw_unknown:
            if missing_out is not None and local_missing:
                missing_out.update(local_missing)
            return None
        return True
    if "any" in condition:
        saw_unknown = False
        local_missing = set() if missing_out is not None else None
        for part in condition["any"]:
            res = holds_tri(part, view, missing_out=local_missing)
            if res is True:
                return True
            if res is None:
                saw_unknown = True
        if saw_unknown:
            if missing_out is not None and local_missing:
                missing_out.update(local_missing)
            return None
        return False
    if "not" in condition:
        res = holds_tri(condition["not"], view, missing_out=missing_out)
        return None if res is None else (not res)
    if "event" in condition or "action" in condition or "outcome" in condition:
        return holds(condition, view)
    if "drive_gte" in condition:
        dyn = view.get("_dynamics") or view.get("dynamics")
        node_ref = view.get("_node")
        if dyn is not None and node_ref is not None:
            return holds(condition, view)
        facts = view.get("facts")
        if isinstance(facts, dict) and isinstance(facts.get("drive"), (int, float)):
            return float(facts["drive"]) >= float(condition["drive_gte"])
        if missing_out is not None:
            missing_out.add("drive_gte")
        return None
    if "fact" in condition:
        facts = view.get("facts")
        path = condition["fact"]
        have = _lookup(facts, path)
        if have is _MISSING and path.startswith("action.") and isinstance(view.get("action"), dict):
            have = _lookup(view["action"], path[len("action."):])
        if have is _MISSING:
            if missing_out is not None:
                missing_out.add(path)
            return None
        if "exists" in condition:
            return (have is not None) == bool(condition["exists"])
        if "is" in condition:
            return have == condition["is"]
        if "not_is" in condition:
            return have != condition["not_is"]
        if "in" in condition:
            return have in condition["in"]
        if "not_in" in condition:
            return have not in condition["not_in"]
        if "has" in condition:
            return isinstance(have, (list, tuple, set)) and condition["has"] in have
        if "contains" in condition:
            needle = condition["contains"]
            if isinstance(have, str):
                return str(needle).lower() in have.lower()
            if isinstance(have, (list, tuple, set)):
                return needle in have
            return False
        if "matches" in condition:
            pat = str(condition["matches"])
            if isinstance(have, (list, tuple, set)):
                return any(fnmatch.fnmatch(str(item), pat) for item in have)
            return have is not None and fnmatch.fnmatch(str(have), pat)
        if have is None:
            return False
        try:
            if "below" in condition:
                return have < condition["below"]
            if "lte" in condition:
                return have <= condition["lte"]
            if "above" in condition:
                return have > condition["above"]
            if "gte" in condition:
                return have >= condition["gte"]
        except TypeError:
            return False
    return False


def _matches_event_or_outcome(
    condition: dict,
    view: dict,
    *,
    cond_eval: Callable[[dict, dict], bool] | None = None,
) -> bool:
    """True iff `condition` has an active event/outcome branch that genuinely matches `view['event']`
    (ignoring pure-fact branches inside `any` so hybrid event|situation leaves match their own
    explicit event without ever stealing unrelated events)."""
    if not isinstance(condition, dict) or not view.get("event"):
        return False
    check = cond_eval or holds
    if "event" in condition or "outcome" in condition:
        return bool(check(condition, view))
    if "all" in condition:
        parts = condition["all"]
        return (
            any(_matches_event_or_outcome(p, view, cond_eval=check) for p in parts)
            and all(bool(check(p, view)) for p in parts)
        )
    if "any" in condition:
        return any(_matches_event_or_outcome(p, view, cond_eval=check) for p in condition["any"])
    return False


def is_situation(condition: dict) -> bool:
    """Whether `condition` is a state/situation predicate (not an ephemeral event/outcome)."""
    if "always" in condition:
        return True
    if "all" in condition or "any" in condition:
        return all(is_situation(part) for part in (condition.get("all") or condition.get("any") or ()))
    if "not" in condition:
        return is_situation(condition["not"])
    return "fact" in condition or "action" in condition or "drive_gte" in condition


def is_event_driven(condition: dict) -> bool:
    """True when `condition` mentions an ephemeral `event` or `outcome`."""
    if "all" in condition or "any" in condition:
        return any(is_event_driven(part) for part in (condition.get("all") or condition.get("any") or ()))
    if "not" in condition:
        return is_event_driven(condition["not"])
    return "event" in condition or "outcome" in condition


def _contains_unconstrained_wildcard(condition: dict) -> bool:
    if "all" in condition:
        return all(_contains_unconstrained_wildcard(p) for p in condition["all"])
    if "any" in condition:
        return any(_contains_unconstrained_wildcard(p) for p in condition["any"])
    if "not" in condition:
        return False
    if "event" in condition:
        if condition["event"] != "*":
            return False
        match = condition.get("match") or {}
        concrete_match = {k: v for k, v in match.items() if k != "scope"}
        return not condition.get("place") and not concrete_match
    return False


def _shadows_named(condition: dict) -> bool:
    if "all" in condition:
        return all(_shadows_named(p) for p in condition["all"])
    if "any" in condition:
        return any(_shadows_named(p) for p in condition["any"])
    if "not" in condition:
        return False
    if "event" in condition and condition["event"] == "*":
        match = condition.get("match") or {}
        return match.get("addressed") is not False and not (condition.get("place") and set(match) - {"scope"})
    return False


def _matches_protected_event(condition: dict) -> bool:
    if "all" in condition or "any" in condition:
        parts = condition.get("all") or condition.get("any")
        return any(_matches_protected_event(p) for p in parts)
    if "not" in condition:
        return _matches_protected_event(condition["not"])
    if "event" in condition:
        ev = condition["event"]
        kinds = [ev] if isinstance(ev, str) else ev
        return bool(set(kinds) & PROTECTED_EVENTS)
    return False


def _infer_kind(node: dict, has_children: bool = False) -> str:
    k = str(node.get("kind") or "").strip().lower()
    if k in NODE_KINDS:
        return k
    if node.get("do") is None or has_children:
        return "selector"
    return "leaf"


def _sort_key(node: dict) -> tuple[float, str]:
    return (float(node.get("order") if node.get("order") is not None else 100.0), str(node.get("name") or ""))


def _ancestors_in_map(nodes: dict[str, dict[str, Any]], name: str) -> list[str]:
    """Return path from root to `name`, raising ValueError on cycle or missing ancestor."""
    parts: list[str] = []
    seen: set[str] = set()
    cur_name: str | None = name
    while cur_name is not None:
        if cur_name in seen:
            raise ValueError(f"cycle detected in behavior tree involving {cur_name!r}")
        node = nodes.get(cur_name)
        if node is None:
            raise ValueError(f"missing parent node {cur_name!r} referenced by {name!r}")
        seen.add(cur_name)
        parts.append(cur_name)
        cur_name = node.get("parent")
    parts.reverse()
    return parts


_CATCH_ALL_SEED_LEAVES = frozenset({
    "unhandled_world",
    "active_idle",
    "named",
    "owner_message",
    "owner_direct",
})


def path_of_in_map(nodes: dict[str, dict[str, Any]], name: str) -> list[str]:
    """Cycle-safe root-to-node path over any node map; returns `[]` if `name` is absent."""
    parts: list[str] = []
    seen: set[str] = set()
    cur = nodes.get(name) if isinstance(nodes, dict) else None
    while isinstance(cur, dict):
        cname = str(cur.get("name") or "")
        if not cname or cname in seen:
            break
        seen.add(cname)
        parts.append(cname)
        parent = cur.get("parent")
        cur = nodes.get(parent) if parent is not None else None
    parts.reverse()
    return parts


def lowest_common_ancestor_in_map(
    nodes: dict[str, dict[str, Any]],
    names: Iterable[str],
) -> str | None:
    """Return the deepest common ancestor across all existing nodes in `names` (or None)."""
    paths = [path_of_in_map(nodes, str(n)) for n in names if str(n or "").strip()]
    paths = [p for p in paths if p]
    if not paths:
        return None
    lca: str | None = None
    for layer in zip(*paths):
        first = layer[0]
        if all(item == first for item in layer):
            lca = first
        else:
            break
    return lca


def _is_concrete_match_value(val: Any) -> bool:
    if val is None or val == "" or val == [] or val == {}:
        return False
    if isinstance(val, dict):
        for op_k, op_v in val.items():
            if op_k == "matches" and str(op_v or "").strip() in ("", "*"):
                continue
            if _is_concrete_match_value(op_v):
                return True
        return False
    if isinstance(val, list):
        return any(_is_concrete_match_value(item) for item in val)
    return True


def condition_is_narrowed(condition: Any) -> bool:
    """True when `condition` genuinely narrows scope (concrete non-wildcard event kind,
    concrete place/match constraint, concrete action/outcome, or non-trivial fact check).
    Rejects bare `{"always": True}`, bare wildcard `{"event": "*"}`, or `{"event": "*", "match": {"scope": "world"}}`."""
    if not isinstance(condition, dict) or not condition:
        return False
    if "always" in condition:
        return False
    if "all" in condition:
        parts = condition.get("all")
        return isinstance(parts, list) and any(condition_is_narrowed(p) for p in parts)
    if "any" in condition:
        parts = condition.get("any")
        return isinstance(parts, list) and bool(parts) and all(condition_is_narrowed(p) for p in parts)
    if "not" in condition:
        return condition_is_narrowed(condition.get("not"))
    if "event" in condition:
        ev = condition["event"]
        if isinstance(ev, str):
            if ev.strip() and ev.strip() != "*":
                return True
        elif isinstance(ev, list):
            if any(isinstance(k, str) and k.strip() and k.strip() != "*" for k in ev):
                return True
        if isinstance(condition.get("place"), str) and condition["place"].strip():
            return True
        match = condition.get("match")
        if isinstance(match, dict):
            for k, v in match.items():
                if k == "scope":
                    continue
                if _is_concrete_match_value(v):
                    return True
        return False
    if "action" in condition:
        act = condition["action"]
        if isinstance(act, str):
            if act.strip() and act.strip() != "*":
                return True
        elif isinstance(act, list):
            if any(isinstance(v, str) and v.strip() and v.strip() != "*" for v in act):
                return True
        if isinstance(condition.get("place"), str) and condition["place"].strip():
            return True
        match = condition.get("match")
        if isinstance(match, dict):
            return any(_is_concrete_match_value(v) for v in match.values())
        return False
    if "outcome" in condition:
        ends = condition.get("outcome")
        return isinstance(ends, list) and bool(ends)
    if "drive_gte" in condition:
        return isinstance(condition.get("drive_gte"), (int, float)) and not isinstance(condition.get("drive_gte"), bool)
    if "fact" in condition:
        return isinstance(condition.get("fact"), str) and bool(condition["fact"].strip())
    return False


def is_fallback_leaf(node: dict[str, Any] | None) -> bool:
    """Identify catch-all/fallback leaves cleanly without domain priors: seed catch-all
    leaves (`unhandled_world`, `active_idle`, `named`, `owner_message`), reflex-miss /
    idle-settle catchers, or any leaf whose `when` is bare `always` or unconstrained wildcard `*`."""
    if not isinstance(node, dict):
        return False
    if _infer_kind(node) != "leaf" or node.get("do") is None:
        return False
    name = str(node.get("name") or "").strip()
    if name in _CATCH_ALL_SEED_LEAVES:
        return True
    do = node.get("do")
    if isinstance(do, dict):
        wake = do.get("wake")
        if isinstance(wake, dict) and (wake.get("reflex_miss") or wake.get("settle_on_quiet")):
            return True
    return not condition_is_narrowed(node.get("when"))


def _canonical_action_signature(do: Any) -> str | None:
    if not isinstance(do, dict) or not do:
        return None
    if "inject" in do and isinstance(do["inject"], dict):
        inj = do["inject"]
        parts: list[str] = []
        if inj.get("memory"):
            parts.append("memory=" + ",".join(sorted(str(m).strip() for m in inj["memory"] if str(m).strip())))
        if inj.get("skills"):
            parts.append("skills=" + ",".join(sorted(str(s).strip() for s in inj["skills"] if str(s).strip())))
        if inj.get("providers"):
            parts.append("providers=" + ",".join(sorted(str(p).strip() for p in inj["providers"] if str(p).strip())))
        if inj.get("text"):
            parts.append("text=" + " ".join(str(inj["text"]).split()).strip().lower()[:120])
        return "inject:" + "|".join(parts) if parts else None
    if "skill" in do:
        sname = str(do.get("skill") or "").strip()
        if not sname:
            return None
        args = do.get("args")
        return f"skill:{sname}" + (f":{json.dumps(args, sort_keys=True, ensure_ascii=False)}" if args else "")
    if "nothing" in do:
        return "nothing"
    if "wake" in do:
        return "wake:" + json.dumps(do["wake"], sort_keys=True, ensure_ascii=False)
    if "stop" in do:
        return "stop:" + json.dumps(do["stop"], sort_keys=True, ensure_ascii=False)
    if "block_stop" in do:
        return "block_stop:" + json.dumps(do["block_stop"], sort_keys=True, ensure_ascii=False)
    if "remind" in do:
        return "remind:" + " ".join(str(do["remind"]).split()).strip().lower()[:120]
    return json.dumps(do, sort_keys=True, ensure_ascii=False)


def _condition_is_event_only_branch(cond: Any) -> bool:
    if not isinstance(cond, dict):
        return False
    if "event" in cond:
        return True
    if "all" in cond and isinstance(cond["all"], list):
        return any(_condition_is_event_only_branch(p) for p in cond["all"])
    return False


def _when_subsumes(earlier_when: Any, later_when: Any) -> str | None:
    """Return a non-empty reason string when `earlier_when` identically matches or strictly
    subsumes `later_when` inside a `selector`, else `None`."""
    if not isinstance(earlier_when, dict) or not isinstance(later_when, dict):
        return None
    if earlier_when == later_when:
        return "identical_condition"
    if earlier_when == {"always": True}:
        return "always_subsumes"
    if isinstance(later_when.get("all"), list) and earlier_when in later_when["all"]:
        return "conjunction_subsumed"
    if "event" in earlier_when and _condition_is_event_only_branch(later_when):
        e_ev = earlier_when.get("event")
        e_place = earlier_when.get("place")
        e_match = earlier_when.get("match") or {}
        e_own = earlier_when.get("own")
        # Extract target event clause(s) from later_when
        later_ev_clauses = (
            [later_when]
            if "event" in later_when
            else [p for p in (later_when.get("all") or ()) if isinstance(p, dict) and "event" in p]
        )
        for lc in later_ev_clauses:
            if e_own is not None and lc.get("own") != e_own:
                continue
            if e_own is None and lc.get("own") is True:
                continue
            l_ev = lc.get("event")
            l_place = lc.get("place")
            l_match = lc.get("match") or {}
            ev_covers = (
                e_ev == "*"
                or e_ev == l_ev
                or (isinstance(e_ev, list) and isinstance(l_ev, str) and l_ev in e_ev)
                or (isinstance(e_ev, list) and isinstance(l_ev, list) and set(l_ev) <= set(e_ev))
            )
            if not ev_covers:
                continue
            if e_place and e_place != l_place:
                continue
            if e_match:
                if not all(l_match.get(k) == v for k, v in e_match.items()):
                    continue
            if e_ev == "*":
                return "wildcard_place_subsumes" if e_place else "wildcard_event_subsumes"
            return "broader_event_subsumes"
    return None


_CDL_PRED_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)\s*\((.*)\)$")
_CDL_NEG_PREFIX_RE = re.compile(r"^(?:not\s+|!\s*|~\s*)(.+)$", re.IGNORECASE)
_CDL_NOT_CALL_RE = re.compile(r"^not\s*\((.+)\)$", re.IGNORECASE)
_CDL_ASSIGN_RE = re.compile(r"^(.+?)\s*(?:==|:=|=)\s*(.+)$")


def _split_pred_args(arg_str: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    quote: str | None = None
    for ch in arg_str:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            cur.append(ch)
            continue
        if ch in ("(", "[", "{"):
            depth += 1
            cur.append(ch)
            continue
        if ch in (")", "]", "}"):
            depth = max(0, depth - 1)
            cur.append(ch)
            continue
        if ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail or parts:
        parts.append(tail)
    return parts


def normalize_cdl_achieves(achieves: Any) -> str:
    """Canonical normalized form of a CDL `achieves` declaration (whitespace-collapsed;
    predicate names casefolded while concrete predicate arguments preserve case)."""
    raw = " ".join(str(achieves or "").split()).strip()
    if not raw:
        return ""
    m = _CDL_PRED_RE.fullmatch(raw)
    if not m:
        return raw.casefold()
    pred = m.group(1).strip().casefold()
    args_raw = m.group(2).strip()
    if not args_raw:
        return f"{pred}()"
    args = [a.strip() for a in _split_pred_args(args_raw)]
    return f"{pred}({', '.join(args)})"


def cdl_achieves_equivalent(
    ach_a: Any,
    ach_b: Any,
    *,
    params_a: dict[str, Any] | None = None,
    params_b: dict[str, Any] | None = None,
) -> bool:
    """True when two CDL `achieves` declarations represent the same goal (normalized string
    equality OR same predicate name + arity where differing positions are formal params;
    predicate names and formal `params` are case-insensitive while literal args are case-sensitive)."""
    na = normalize_cdl_achieves(ach_a)
    nb = normalize_cdl_achieves(ach_b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ma = _CDL_PRED_RE.fullmatch(na)
    mb = _CDL_PRED_RE.fullmatch(nb)
    if not (ma and mb):
        return False
    if ma.group(1) != mb.group(1):
        return False
    args_a = _split_pred_args(ma.group(2)) if ma.group(2).strip() else []
    args_b = _split_pred_args(mb.group(2)) if mb.group(2).strip() else []
    if len(args_a) != len(args_b):
        return False
    pa = {str(k).strip().casefold() for k in (params_a or {}).keys() if str(k).strip()}
    pb = {str(k).strip().casefold() for k in (params_b or {}).keys() if str(k).strip()}
    for xa, xb in zip(args_a, args_b):
        if xa == xb:
            continue
        if (xa.casefold() in pa) and (xb.casefold() in pb):
            continue
        return False
    return True


def _normalize_skills_map(skills: Any) -> dict[str, dict[str, Any]]:
    """Normalize a skills dict or list of skill rows into `{name: row}`."""
    if isinstance(skills, dict):
        return {str(k): v for k, v in skills.items() if isinstance(v, dict)}
    if isinstance(skills, (list, tuple)):
        out: dict[str, dict[str, Any]] = {}
        for row in skills:
            if isinstance(row, dict) and row.get("name"):
                out[str(row["name"])] = row
        return out
    return {}


def _condition_specificity(condition: Any) -> int:
    """Deterministic structural specificity score for ordering selector branches
    (higher = narrower condition)."""
    if not isinstance(condition, dict) or not condition:
        return 0
    if "always" in condition:
        return 0
    if "all" in condition and isinstance(condition["all"], list):
        return sum(_condition_specificity(p) for p in condition["all"])
    if "any" in condition and isinstance(condition["any"], list):
        parts = [_condition_specificity(p) for p in condition["any"]]
        return min(parts) if parts else 0
    if "not" in condition:
        return 1 + _condition_specificity(condition["not"])
    score = 0
    if "event" in condition:
        ev = condition["event"]
        if isinstance(ev, str) and ev.strip() and ev.strip() != "*":
            score += 2
        elif isinstance(ev, list) and ev:
            non_wc = [k for k in ev if isinstance(k, str) and k.strip() and k.strip() != "*"]
            score += 2 if len(non_wc) == 1 else (1 if non_wc else 0)
        if isinstance(condition.get("place"), str) and condition["place"].strip():
            score += 2
        if "own" in condition:
            score += 1
        match = condition.get("match")
        if isinstance(match, dict):
            for k, v in match.items():
                if k == "scope":
                    continue
                if _is_concrete_match_value(v):
                    score += 2
        return score
    if "action" in condition:
        act = condition["action"]
        if isinstance(act, str) and act.strip() and act.strip() != "*":
            score += 2
        elif isinstance(act, list) and act:
            non_wc = [k for k in act if isinstance(k, str) and k.strip() and k.strip() != "*"]
            score += 2 if len(non_wc) == 1 else (1 if non_wc else 0)
        if isinstance(condition.get("place"), str) and condition["place"].strip():
            score += 2
        match = condition.get("match")
        if isinstance(match, dict):
            for v in match.values():
                if _is_concrete_match_value(v):
                    score += 2
        return score
    if "outcome" in condition:
        score += 2
        if condition.get("verb"):
            score += 2
        if condition.get("place"):
            score += 2
        return score
    if "drive_gte" in condition:
        return 2
    if "fact" in condition:
        return 2
    return 0


def _is_narrower_condition(cand_when: Any, existing_when: Any) -> bool:
    """Return True when `cand_when` should precede `existing_when` inside a `Selector`
    (strict subsumption wins; otherwise higher specificity wins; ties favor new candidate)."""
    if _when_subsumes(existing_when, cand_when):
        return True
    if _when_subsumes(cand_when, existing_when):
        return False
    return _condition_specificity(cand_when) >= _condition_specificity(existing_when)


def _parse_cdl_scalar(raw: Any) -> Any:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw
    s = str(raw or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none"):
        return None
    try:
        if re.fullmatch(r"-?\d+", s):
            return int(s)
        if re.fullmatch(r"-?\d+\.\d+", s):
            return float(s)
    except ValueError:
        pass
    return low


def _parse_cdl_effect_assignment(raw_effect: Any) -> dict[str, Any] | None:
    """Parse a declarative CDL `effects` string into `{raw, full, prefix, field, value}` for
    deterministic static contradiction checking against `assert_pre`."""
    raw = " ".join(str(raw_effect or "").split()).strip()
    if not raw:
        return None
    negated = False
    lhs = raw
    val: Any = True

    m_assign = _CDL_ASSIGN_RE.fullmatch(raw)
    if m_assign:
        lhs = m_assign.group(1).strip()
        val = _parse_cdl_scalar(m_assign.group(2).strip())
    else:
        m_not_call = _CDL_NOT_CALL_RE.fullmatch(raw)
        if m_not_call:
            lhs = m_not_call.group(1).strip()
            negated = True
            val = False
        else:
            m_neg = _CDL_NEG_PREFIX_RE.fullmatch(raw)
            if m_neg:
                lhs = m_neg.group(1).strip()
                negated = True
                val = False

    # Strip predicate call arguments on any segment, e.g. `pr.merged(repo, branch)` -> `pr.merged`
    lhs_no_args = re.sub(r"\([^)]*\)", "", lhs).strip().lower()
    lhs_no_args = re.sub(r"\s+", "_", lhs_no_args).strip("._")
    if not lhs_no_args:
        return None
    if "." in lhs_no_args:
        prefix, field_name = lhs_no_args.rsplit(".", 1)
    else:
        prefix, field_name = None, lhs_no_args
    return {
        "raw": raw,
        "full": lhs_no_args,
        "full_flat": lhs_no_args.replace(".", "_"),
        "prefix": prefix,
        "field": field_name,
        "value": val,
        "negated": negated,
    }


def _cdl_values_contradict(eff_val: Any, expected: Any) -> bool:
    """True when an earlier effect value `eff_val` statically contradicts `expected`."""
    if isinstance(expected, dict):
        if "is" in expected:
            return _parse_cdl_scalar(eff_val) != _parse_cdl_scalar(expected["is"])
        if "not_is" in expected:
            return _parse_cdl_scalar(eff_val) == _parse_cdl_scalar(expected["not_is"])
        if "in" in expected and isinstance(expected["in"], (list, tuple)):
            norm_list = [_parse_cdl_scalar(x) for x in expected["in"]]
            return _parse_cdl_scalar(eff_val) not in norm_list
        if "not_in" in expected and isinstance(expected["not_in"], (list, tuple)):
            norm_list = [_parse_cdl_scalar(x) for x in expected["not_in"]]
            return _parse_cdl_scalar(eff_val) in norm_list
        return False
    norm_eff = _parse_cdl_scalar(eff_val)
    norm_exp = _parse_cdl_scalar(expected)
    if type(norm_eff) is bool or type(norm_exp) is bool:
        if type(norm_eff) is bool and type(norm_exp) is bool:
            return norm_eff != norm_exp
        return False
    return norm_eff != norm_exp


def _prefix_matches_verb(eff_prefix: str | None, verb: str) -> bool:
    if not eff_prefix:
        return True
    p_flat = eff_prefix.replace(".", "_").lower()
    v_flat = verb.replace(".", "_").lower()
    if p_flat == v_flat:
        return True
    v_tokens = {tok for tok in v_flat.split("_") if tok}
    p_tokens = [tok for tok in p_flat.split("_") if tok]
    return bool(p_tokens) and all(tok in v_tokens for tok in p_tokens)


def _effect_matches_observe_key(
    eff: dict[str, Any],
    verb: str,
    pre_field: str | None,
    *,
    single_expect_key: bool = False,
) -> str | None:
    """Return canonical matched key if `eff` targets the state variable checked by
    `observe(verb, expect[pre_field])`, else `None`."""
    v_norm = verb.strip().lower()
    v_flat = v_norm.replace(".", "_")
    if pre_field is None:
        if eff["full"] == v_norm or eff["full_flat"] == v_flat:
            return v_norm
        return None
    f_norm = pre_field.strip().lower()
    # Direct qualified match: `git_clean.clean` or `git.clean` matching `verb="git_clean", field="clean"`
    if eff["full"] == f"{v_norm}.{f_norm}" or eff["full_flat"] == f"{v_flat}_{f_norm}":
        return f"{v_norm}.{f_norm}"
    # Field matches + compatible prefix (unqualified `clean = false`, or `pr.state` vs `read_pr_status`)
    if eff["field"] == f_norm and _prefix_matches_verb(eff["prefix"], v_norm):
        return f"{v_norm}.{f_norm}"
    # Whole-verb boolean negation: `git_clean = false` / `not git_clean` vs `observe(git_clean, {clean: true})`
    if (
        single_expect_key
        and isinstance(eff["value"], bool)
        and (eff["full"] == v_norm or eff["full_flat"] == v_flat)
    ):
        return f"{v_norm}.{f_norm}"
    return None


def _audit_ordered_skill_steps(
    ordered_steps: list[dict[str, Any]],
    *,
    source: str,
    container: str,
    skills_map: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Walk an ordered sequence of steps (`{step_id, kind, skill?, goal?}`), tracking latest
    declared `effects` and flagging any later step's `assert_pre` that contradicts an earlier
    effect without an intervening restoring effect."""
    conflicts: list[dict[str, Any]] = []
    # Map normalized effect target key (`eff["full"]`) -> (eff_dict, step_id, skill_name)
    active_effects: dict[str, tuple[dict[str, Any], str, str]] = {}

    for step in ordered_steps:
        skind = step.get("kind")
        if skind == "achieve":
            # An explicit `achieve` hole may restore/establish its target goal predicate;
            # clear matching stale negative effects on that goal key to prevent false positives.
            goal_eff = _parse_cdl_effect_assignment(step.get("goal"))
            if goal_eff is not None:
                active_effects.pop(goal_eff["full"], None)
            continue
        if skind != "skill":
            continue
        sname = str(step.get("skill") or "").strip()
        step_id = str(step.get("step_id") or sname).strip()
        srow = skills_map.get(sname)
        if not isinstance(srow, dict) or srow.get("archived"):
            continue

        # 1. Check this step's `assert_pre` against currently active earlier effects
        assert_pre = srow.get("assert_pre")
        if isinstance(assert_pre, list) and active_effects:
            for pre in assert_pre:
                if isinstance(pre, dict) and str(pre.get("kind") or "").strip().lower() == "observe":
                    verb = str(pre.get("verb") or "").strip()
                    if not verb or "expect" not in pre:
                        continue
                    expect = pre.get("expect")
                    if isinstance(expect, dict):
                        single_key = len(expect) == 1
                        for pre_field, wanted in expect.items():
                            pf = str(pre_field or "").strip()
                            if not pf:
                                continue
                            # Check matching active effects (most specific / latest applied)
                            for eff, earlier_step, earlier_skill in active_effects.values():
                                matched_key = _effect_matches_observe_key(
                                    eff, verb, pf, single_expect_key=single_key,
                                )
                                if matched_key is None:
                                    continue
                                if _cdl_values_contradict(eff["value"], wanted):
                                    conflicts.append({
                                        "source": source,
                                        "container": container,
                                        "earlier_step": earlier_step,
                                        "earlier_skill": earlier_skill,
                                        "earlier_effect": eff["raw"],
                                        "later_step": step_id,
                                        "later_skill": sname,
                                        "later_assert_pre": pre,
                                        "key": matched_key,
                                        "effect_value": eff["value"],
                                        "expected_value": wanted,
                                        "reason": (
                                            f"{earlier_skill} declares effect {eff['raw']!r} contradicting "
                                            f"{sname} assert_pre on {matched_key!r}"
                                        ),
                                    })
                    else:
                        for eff, earlier_step, earlier_skill in active_effects.values():
                            matched_key = _effect_matches_observe_key(eff, verb, None)
                            if matched_key is None:
                                continue
                            if _cdl_values_contradict(eff["value"], expect):
                                conflicts.append({
                                    "source": source,
                                    "container": container,
                                    "earlier_step": earlier_step,
                                    "earlier_skill": earlier_skill,
                                    "earlier_effect": eff["raw"],
                                    "later_step": step_id,
                                    "later_skill": sname,
                                    "later_assert_pre": pre,
                                    "key": matched_key,
                                    "effect_value": eff["value"],
                                    "expected_value": expect,
                                    "reason": (
                                        f"{earlier_skill} declares effect {eff['raw']!r} contradicting "
                                        f"{sname} assert_pre on {matched_key!r}"
                                    ),
                                })
                elif isinstance(pre, str):
                    parsed_pre = _parse_cdl_effect_assignment(pre)
                    if parsed_pre is None:
                        continue
                    for eff, earlier_step, earlier_skill in active_effects.values():
                        if eff["full"] == parsed_pre["full"] or eff["full_flat"] == parsed_pre["full_flat"]:
                            if _cdl_values_contradict(eff["value"], parsed_pre["value"]):
                                conflicts.append({
                                    "source": source,
                                    "container": container,
                                    "earlier_step": earlier_step,
                                    "earlier_skill": earlier_skill,
                                    "earlier_effect": eff["raw"],
                                    "later_step": step_id,
                                    "later_skill": sname,
                                    "later_assert_pre": pre,
                                    "key": parsed_pre["full"],
                                    "effect_value": eff["value"],
                                    "expected_value": parsed_pre["value"],
                                    "reason": (
                                        f"{earlier_skill} declares effect {eff['raw']!r} contradicting "
                                        f"{sname} assert_pre {pre!r}"
                                    ),
                                })

        # 2. Apply this step's declared `effects` to active_effects (overriding prior values on same target)
        effects = srow.get("effects")
        if isinstance(effects, list):
            for raw_eff in effects:
                parsed = _parse_cdl_effect_assignment(raw_eff)
                if parsed is not None:
                    # Also clear any previous entry sharing the exact same full_flat or unqualified field
                    # when restoring/overwriting the same state key
                    stale_keys = [
                        k for k, (prev_eff, _, _) in active_effects.items()
                        if k == parsed["full"]
                        or prev_eff["full_flat"] == parsed["full_flat"]
                        or (
                            parsed["prefix"] is None
                            and prev_eff["field"] == parsed["field"]
                        )
                        or (
                            prev_eff["prefix"] is None
                            and prev_eff["field"] == parsed["field"]
                        )
                    ]
                    for sk in stale_keys:
                        active_effects.pop(sk, None)
                    active_effects[parsed["full"]] = (parsed, step_id, sname)

    return conflicts


def _extract_ordered_skill_steps_sequences(steps_spec: Any) -> list[list[dict[str, Any]]]:
    """Extract ordered step lists from a skill's CDL `steps` spec (`sequential` and
    `promotable` L -> M -> R; `unordered` children are not ordered relative to each other)."""
    if not steps_spec:
        return []

    def _flatten_ordered(node: Any, counter: list[int]) -> list[dict[str, Any]]:
        if isinstance(node, list):
            seq: list[dict[str, Any]] = []
            for item in node:
                seq.extend(_flatten_ordered(item, counter))
            return seq
        if not isinstance(node, dict):
            return []
        if "sequential" in node:
            return _flatten_ordered(node["sequential"], counter)
        if "promotable" in node:
            prom = node["promotable"]
            if isinstance(prom, dict):
                seq = []
                for part in ("left", "middle", "right"):
                    seq.extend(_flatten_ordered(prom.get(part) or [], counter))
                return seq
            if isinstance(prom, list):
                return _flatten_ordered(prom, counter)
            return []
        if "unordered" in node:
            # Unordered items have no fixed relative order; skip intra-block conflict claims.
            return []
        if "skill" in node:
            sname = str(node["skill"] or "").strip()
            if sname:
                idx = counter[0]
                counter[0] += 1
                return [{"kind": "skill", "skill": sname, "step_id": f"{sname}#{idx}"}]
            return []
        if "achieve" in node and isinstance(node["achieve"], dict):
            goal = str(node["achieve"].get("goal") or "").strip()
            if goal:
                idx = counter[0]
                counter[0] += 1
                return [{"kind": "achieve", "goal": goal, "step_id": f"achieve#{idx}"}]
        return []

    ordered = _flatten_ordered(steps_spec, [0])
    return [ordered] if len(ordered) >= 2 else []


def _when_is_always_false(cond: Any, _depth: int = 0) -> bool:
    """True when a BT node condition is statically always false under `holds()`."""
    if _depth > 16 or not isinstance(cond, dict) or not cond:
        return False
    if set(cond) == {"always"}:
        return not bool(cond["always"])
    if set(cond) == {"all"} and isinstance(cond["all"], list):
        return any(_when_is_always_false(part, _depth + 1) for part in cond["all"])
    if set(cond) == {"any"} and isinstance(cond["any"], list):
        return all(_when_is_always_false(part, _depth + 1) for part in cond["any"])
    if set(cond) == {"not"}:
        inner = cond["not"]
        return isinstance(inner, dict) and bool(inner) and _when_is_unconditional(inner, _depth + 1)
    return False


def _when_is_unconditional(cond: Any, _depth: int = 0) -> bool:
    """True when a BT node condition imposes no concrete guard under `holds()`
    (`None`, `{}`, `{"always": True}`, `all` of unconditional parts, `any` with
    any unconditional branch, or `not` of an always-false condition)."""
    if _depth > 16:
        return False
    if cond is None:
        return True
    if not isinstance(cond, dict):
        return False
    if not cond:
        return True
    if set(cond) == {"always"}:
        return bool(cond["always"])
    if set(cond) == {"all"} and isinstance(cond["all"], list):
        return all(_when_is_unconditional(part, _depth + 1) for part in cond["all"])
    if set(cond) == {"any"} and isinstance(cond["any"], list):
        return any(_when_is_unconditional(part, _depth + 1) for part in cond["any"])
    if set(cond) == {"not"}:
        return _when_is_always_false(cond["not"], _depth + 1)
    return False


def audit_nodes_topology(
    nodes: dict[str, dict[str, Any]],
    *,
    recent_traces: list[dict[str, Any]] | None = None,
    skills: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pure read-only Growing Behavior Tree topology & CDL health audit (SSOT shared by
    `Tree.topology_audit`, `Tree.audit`, `migration.doctor`, `life__state`, and API/ACP
    dreaming & review consolidation)."""
    if not isinstance(nodes, dict):
        nodes = {}
    skills_map = _normalize_skills_map(skills)
    children_map: dict[str | None, list[dict[str, Any]]] = {}
    for node in nodes.values():
        if isinstance(node, dict) and node.get("name"):
            children_map.setdefault(node.get("parent"), []).append(node)
    for kids in children_map.values():
        kids.sort(key=_sort_key)

    def _eff_enabled(nname: str) -> bool:
        return Tree._is_effectively_enabled_in_map(nname, nodes)

    # 1. lift_candidates: equivalent non-seed enabled soft leaves sharing an LCA within one plane
    action_groups: dict[tuple[str, str], list[str]] = {}
    for name, node in nodes.items():
        if name in SEED_NODE_NAMES or node.get("invariant") != "soft":
            continue
        if str(node.get("stage") or "active").strip().lower() in ("proposed", "shadow"):
            continue
        if not _eff_enabled(name):
            continue
        kids = children_map.get(name, ())
        if _infer_kind(node, bool(kids)) != "leaf" or node.get("do") is None:
            continue
        sig = _canonical_action_signature(node.get("do"))
        if not sig:
            continue
        path = path_of_in_map(nodes, name)
        plane = path[1] if len(path) >= 2 else "root"
        action_groups.setdefault((plane, sig), []).append(name)

    lift_candidates: list[dict[str, Any]] = []
    for (_plane, sig), group_names in action_groups.items():
        if len(group_names) < 2:
            continue
        sorted_names = sorted(group_names)
        lca = lowest_common_ancestor_in_map(nodes, sorted_names)
        if not lca:
            continue
        lift_candidates.append({
            "lca": lca,
            "ancestor_chain": path_of_in_map(nodes, lca),
            "nodes": sorted_names,
            "shared_action": sig,
            "count": len(sorted_names),
        })
    lift_candidates.sort(key=lambda item: (-item["count"], item["lca"], item["shared_action"]))

    # 2. shadowed_siblings: earlier enabled leaf in a selector subsuming a later enabled sibling
    shadowed_siblings: list[dict[str, Any]] = []
    for p_name, p_node in sorted(nodes.items()):
        kids = children_map.get(p_name, ())
        if not kids or not _eff_enabled(p_name):
            continue
        if _infer_kind(p_node, True) != "selector":
            continue
        if str(p_node.get("selection") or "").strip().lower() == "modulated":
            continue
        active_kids = [
            c for c in kids
            if c.get("enabled", True)
            and str(c.get("stage") or "active").strip().lower() not in ("proposed", "shadow")
        ]
        reported_later: set[str] = set()
        for idx, earlier in enumerate(active_kids):
            e_name = earlier["name"]
            if _infer_kind(earlier, bool(children_map.get(e_name))) != "leaf":
                continue
            e_do = earlier.get("do")
            if not isinstance(e_do, dict) or "inject" in e_do:
                continue
            e_dec = earlier.get("decorator") if isinstance(earlier.get("decorator"), dict) else {}
            if e_dec.get("cooldown") or e_dec.get("refractory") or e_dec.get("inverter"):
                continue
            for later in active_kids[idx + 1:]:
                l_name = later["name"]
                if l_name in reported_later:
                    continue
                reason = _when_subsumes(earlier.get("when"), later.get("when"))
                if reason:
                    reported_later.add(l_name)
                    shadowed_siblings.append({
                        "parent": p_name,
                        "earlier": e_name,
                        "shadowed": l_name,
                        "reason": reason,
                    })

    # 3. single_child_wrappers: degenerate non-seed soft composites with <= 1 child
    single_child_wrappers: list[dict[str, Any]] = []
    for name, node in sorted(nodes.items()):
        if name in SEED_NODE_NAMES or node.get("invariant") != "soft":
            continue
        if (node.get("origin") or {}).get("by") == "owner":
            continue
        kids = children_map.get(name, ())
        kind = _infer_kind(node, bool(kids))
        if kind not in ("selector", "sequence", "parallel"):
            continue
        if len(kids) <= 1:
            single_child_wrappers.append({
                "node": name,
                "parent": node.get("parent"),
                "children": [c["name"] for c in kids],
                "ancestor_chain": path_of_in_map(nodes, name),
            })

    # 4. flat_sprawl: >= 6 non-seed enabled custom soft leaves directly under one parent
    flat_sprawl: list[dict[str, Any]] = []
    for p_name, kids in sorted(children_map.items(), key=lambda kv: str(kv[0] or "")):
        if p_name is None:
            continue
        custom_leaves = [
            c["name"]
            for c in kids
            if c["name"] not in SEED_NODE_NAMES
            and c.get("invariant") == "soft"
            and c.get("enabled", True)
            and _infer_kind(c, bool(children_map.get(c["name"]))) == "leaf"
        ]
        if len(custom_leaves) >= 6:
            flat_sprawl.append({
                "parent": p_name,
                "count": len(custom_leaves),
                "nodes": custom_leaves,
                "ancestor_chain": path_of_in_map(nodes, p_name),
            })

    # 5. recent_anchors: persisted tick-time matched_path records from decision-trace.jsonl
    recent_anchors: list[dict[str, Any]] = []
    if recent_traces:
        anchor_counts: dict[tuple[str, ...], int] = {}
        for row in recent_traces:
            if not isinstance(row, dict):
                continue
            mpath = row.get("matched_path")
            if isinstance(mpath, (list, tuple)) and mpath:
                clean = tuple(str(p).strip() for p in mpath if isinstance(p, str) and p.strip())
                if clean:
                    anchor_counts[clean] = anchor_counts.get(clean, 0) + 1
        for path_tuple, cnt in sorted(anchor_counts.items(), key=lambda kv: (-kv[1], kv[0][-1], kv[0]))[:20]:
            leaf = path_tuple[-1]
            recent_anchors.append({
                "path": list(path_tuple),
                "leaf": leaf,
                "count": cnt,
                "still_present": leaf in nodes,
            })

    # 6. CDL Finding 1: same_goal_scattered — enabled leaves whose skills share the same
    #    `achieves` scattered across different branches / non-sibling or non-Selector locations.
    same_goal_scattered: list[dict[str, Any]] = []
    if skills_map:
        goal_clusters: list[dict[str, Any]] = []
        for name in sorted(nodes.keys()):
            node = nodes[name]
            if not _eff_enabled(name):
                continue
            if str(node.get("stage") or "active").strip().lower() in ("proposed", "shadow"):
                continue
            if _infer_kind(node, bool(children_map.get(name))) != "leaf":
                continue
            do = node.get("do")
            if not isinstance(do, dict) or not isinstance(do.get("skill"), str):
                continue
            sname = str(do["skill"]).strip()
            srow = skills_map.get(sname)
            if not isinstance(srow, dict) or srow.get("archived"):
                continue
            ach = str(srow.get("achieves") or "").strip()
            if not ach:
                continue
            sparams = srow.get("params") if isinstance(srow.get("params"), dict) else None
            placed = False
            for cluster in goal_clusters:
                if cdl_achieves_equivalent(
                    ach,
                    cluster["achieves"],
                    params_a=sparams,
                    params_b=cluster["params"],
                ):
                    cluster["entries"].append((name, sname, node.get("parent")))
                    placed = True
                    break
            if not placed:
                goal_clusters.append({
                    "achieves": ach,
                    "params": sparams,
                    "entries": [(name, sname, node.get("parent"))],
                })
        for cluster in goal_clusters:
            entries = cluster["entries"]
            if len(entries) < 2:
                continue
            leaf_names = sorted(e[0] for e in entries)
            parents = {e[2] for e in entries}
            single_parent = next(iter(parents)) if len(parents) == 1 else None
            grouped_in_selector = bool(
                single_parent is not None
                and single_parent in nodes
                and _infer_kind(nodes[single_parent], bool(children_map.get(single_parent))) == "selector"
            )
            if grouped_in_selector:
                continue
            lca = lowest_common_ancestor_in_map(nodes, leaf_names)
            same_goal_scattered.append({
                "achieves": cluster["achieves"],
                "nodes": leaf_names,
                "skills": sorted({e[1] for e in entries}),
                "parents": sorted(str(p or "") for p in parents),
                "lca": lca,
                "ancestor_chain": path_of_in_map(nodes, lca) if lca else [],
                "count": len(leaf_names),
                "recommendation": "group_in_selector_or_consolidate",
            })
        same_goal_scattered.sort(key=lambda item: (-item["count"], item["achieves"].casefold(), item["nodes"]))

    # 7. CDL Finding 2: effect_conflict — static conflict inside an enabled BT `Sequence`
    #    or sequential skill `steps` where an earlier step's `effects` contradicts a later
    #    step's `assert_pre`.
    effect_conflict: list[dict[str, Any]] = []
    if skills_map:
        for p_name, p_node in sorted(nodes.items()):
            kids = children_map.get(p_name, ())
            if len(kids) < 2 or not _eff_enabled(p_name):
                continue
            if _infer_kind(p_node, True) != "sequence":
                continue
            ordered_steps: list[dict[str, Any]] = []
            for child in kids:
                if not child.get("enabled", True):
                    continue
                if str(child.get("stage") or "active").strip().lower() in ("proposed", "shadow"):
                    continue
                c_do = child.get("do")
                if isinstance(c_do, dict) and isinstance(c_do.get("skill"), str):
                    ordered_steps.append({
                        "kind": "skill",
                        "skill": str(c_do["skill"]).strip(),
                        "step_id": child["name"],
                    })
            if len(ordered_steps) >= 2:
                effect_conflict.extend(
                    _audit_ordered_skill_steps(
                        ordered_steps,
                        source="bt_sequence",
                        container=p_name,
                        skills_map=skills_map,
                    )
                )
        for sname in sorted(skills_map.keys()):
            srow = skills_map[sname]
            if not isinstance(srow, dict) or srow.get("archived"):
                continue
            steps_spec = srow.get("steps")
            if not steps_spec:
                continue
            for seq_steps in _extract_ordered_skill_steps_sequences(steps_spec):
                effect_conflict.extend(
                    _audit_ordered_skill_steps(
                        seq_steps,
                        source="skill_steps",
                        container=sname,
                        skills_map=skills_map,
                    )
                )
        effect_conflict.sort(
            key=lambda item: (
                item["source"],
                item["container"],
                item["earlier_step"],
                item["later_step"],
                item["key"],
            )
        )

    # 8. CDL Finding 3: check_health_warnings — skills with check_disputed >= 2 OR
    #    dispute ratio > 25% when (check_disputed + checked) >= 2 -> `check_needs_repair`.
    check_health_warnings: list[dict[str, Any]] = []
    if skills_map:
        for sname in sorted(skills_map.keys()):
            srow = skills_map[sname]
            if not isinstance(srow, dict) or srow.get("archived"):
                continue
            disputed = max(0, int(srow.get("check_disputed") or 0))
            if disputed <= 0:
                continue
            raw_checked = srow.get("checked")
            if raw_checked is not None:
                checked = max(0, int(raw_checked or 0))
            else:
                checked = max(0, int(srow.get("achieved") or 0)) + max(0, int(srow.get("unachieved") or 0))
            denom = checked + disputed
            dispute_ratio = round(disputed / denom, 4) if denom > 0 else 0.0
            if disputed >= 2 or (denom >= 2 and (disputed / denom) > 0.25):
                chk = srow.get("check") if isinstance(srow.get("check"), dict) else {}
                check_health_warnings.append({
                    "skill": sname,
                    "check_disputed": disputed,
                    "checked": checked,
                    "dispute_ratio": dispute_ratio,
                    "check_needs_repair": True,
                    "recommendation": "check_needs_repair",
                    "action": "repair_check_do_not_demote_skill",
                    **({"achieves": str(srow["achieves"]).strip()} if srow.get("achieves") else {}),
                    **({"check_kind": str(chk["kind"])} if chk.get("kind") else {}),
                })
        check_health_warnings.sort(
            key=lambda item: (-item["check_disputed"], -item["dispute_ratio"], item["skill"])
        )

    # 9. unconditional_context_inject: non-seed, enabled, active, non-owner soft `inject` leaves
    #    reachable from `root` whose entire ancestor path strictly below `root` down to the leaf
    #    has zero concrete guard (covers both `root -> context_assembly -> ...` and `root -> ...`).
    unconditional_context_inject: list[dict[str, Any]] = []
    for name, node in sorted(nodes.items()):
        if name in SEED_NODE_NAMES or node.get("invariant") != "soft":
            continue
        if (node.get("origin") or {}).get("by") == "owner":
            continue
        if str(node.get("stage") or "active").strip().lower() in ("proposed", "shadow"):
            continue
        if not _eff_enabled(name):
            continue
        if _infer_kind(node, bool(children_map.get(name))) != "leaf":
            continue
        do = node.get("do")
        if not isinstance(do, dict) or "inject" not in do or do.get("inject") is None:
            continue
        inj = do.get("inject")
        if not isinstance(inj, (dict, str)):
            continue
        path = path_of_in_map(nodes, name)
        if not path or path[0] != "root":
            continue
        sub_path = path[1:]
        if not sub_path:
            continue
        if all(_when_is_unconditional((nodes.get(anc) or {}).get("when")) for anc in sub_path):
            inject_memories = list(inj.get("memory") or ()) if isinstance(inj, dict) else []
            unconditional_context_inject.append({
                "node": name,
                "parent": node.get("parent"),
                "ancestor_chain": path,
                "inject_memories": inject_memories,
                "recommendation": "add_concrete_guard_or_remove",
            })

    return {
        "lift_candidates": lift_candidates,
        "shadowed_siblings": shadowed_siblings,
        "single_child_wrappers": single_child_wrappers,
        "flat_sprawl": flat_sprawl,
        "recent_anchors": recent_anchors,
        "same_goal_scattered": same_goal_scattered,
        "effect_conflict": effect_conflict,
        "check_health_warnings": check_health_warnings,
        "unconditional_context_inject": unconditional_context_inject,
        "has_findings": bool(
            lift_candidates
            or shadowed_siblings
            or single_child_wrappers
            or flat_sprawl
            or same_goal_scattered
            or effect_conflict
            or check_health_warnings
            or unconditional_context_inject
        ),
    }


def validate_tree_invariants(
    nodes: dict[str, dict[str, Any]],
    *,
    authority: str = "git",
) -> None:
    """Formal Invariant Gate verified before every commit, checkout, merge, rebase, cherry-pick,
    revert, reset, or pull (Theorems 1, 3, 4, 5).

    `authority`:
      - `"git"`: strict external/load-time gate (all T_min hard nodes must be intact and enabled;
                 soft nodes may not violate hard prefix dominance or shadow `named`/`PROTECTED_EVENTS`).
      - `"own"`: same strict safety gate for agent self-evolution.
      - `"owner"`: owner-initiated edits (owner may disable non-root nodes or add custom owner rules,
                   but still cannot delete/corrupt hard kernel nodes or break single-root well-formedness).
    """
    if not isinstance(nodes, dict) or "root" not in nodes:
        raise ValueError("behavior tree must contain a single 'root' node")
    root = nodes["root"]
    if root.get("parent") is not None:
        raise ValueError("'root' must have parent=None")
    if root.get("kind") != "parallel":
        raise ValueError("'root' must be a parallel composite node")
    if not root.get("enabled", True):
        raise ValueError("'root' cannot be disabled")
    if root.get("invariant") != "hard":
        raise ValueError("'root' must remain invariant='hard'")

    # 1. Single-root acyclicity & per-node schema validity
    children_map: dict[str | None, list[dict[str, Any]]] = {}
    for name, node in nodes.items():
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError(f"invalid node name {name!r}")
        if node.get("invariant") not in INVARIANTS:
            raise ValueError(f"node {name!r} has invalid invariant {node.get('invariant')!r}")
        kind = node.get("kind")
        if kind not in NODE_KINDS:
            raise ValueError(f"node {name!r} has invalid kind {kind!r}")
        if kind == "parallel" and node.get("policy", "collect") not in PARALLEL_POLICIES:
            raise ValueError(f"parallel node {name!r} has invalid policy {node.get('policy')!r}")
        raw_sel = node.get("selection")
        if raw_sel is not None:
            clean_sel = str(raw_sel).strip().lower()
            if clean_sel not in SELECTOR_SELECTIONS:
                raise ValueError(f"node {name!r} has invalid selection {raw_sel!r}")
            if clean_sel != "ordered" and kind != "selector":
                raise ValueError(f"non-selector node {name!r} cannot set selection={raw_sel!r}")
            if clean_sel == "modulated" and node.get("invariant") == "hard":
                raise ValueError(
                    f"hard invariant selector {name!r} cannot use selection='modulated'"
                )
        check_condition(node.get("when"))
        check_answer(node.get("do"))
        if node.get("decorator") is not None:
            check_decorator(node.get("decorator"))
        raw_stage = node.get("stage")
        if raw_stage is not None:
            clean_stage = str(raw_stage).strip().lower()
            if clean_stage not in HABIT_STAGES:
                raise ValueError(f"node {name!r} has invalid stage {raw_stage!r}")
            if node.get("invariant") == "hard" and clean_stage != "active":
                raise ValueError(
                    f"hard invariant node {name!r} cannot have non-active stage {raw_stage!r}"
                )
        parent = node.get("parent")
        if name != "root" and parent is None:
            raise ValueError(f"non-root node {name!r} cannot have parent=None (single-root invariant)")
        path = _ancestors_in_map(nodes, name)
        if path[0] != "root":
            raise ValueError(f"node {name!r} is disconnected from 'root'")
        if isinstance(node.get("do"), dict) and "block_stop" in node["do"]:
            if "before_stop" not in path:
                raise ValueError(f"block_stop leaf {name!r} must be attached inside the 'before_stop' subtree")
        children_map.setdefault(parent, []).append(node)

    # 2. Required T_min hard kernel intact (Anti-Lobotomy)
    for hard_name, expected in T_MIN_HARD_NODES.items():
        actual = nodes.get(hard_name)
        if actual is None:
            raise ValueError(f"required hard kernel node {hard_name!r} is missing")
        if actual.get("invariant") != "hard":
            raise ValueError(f"hard kernel node {hard_name!r} cannot be downgraded to soft")
        if actual.get("kind") != expected["kind"]:
            raise ValueError(f"hard kernel node {hard_name!r} kind was altered")
        if actual.get("when") != expected["when"] or actual.get("do") != expected["do"]:
            raise ValueError(f"hard kernel node {hard_name!r} condition or action was altered")
        if actual.get("stage") is not None and str(actual.get("stage") or "").strip().lower() != "active":
            raise ValueError(
                f"hard kernel node {hard_name!r} cannot have non-active stage {actual.get('stage')!r}"
            )
        if actual.get("selection") is not None and str(actual.get("selection") or "").strip().lower() != "ordered":
            raise ValueError(
                f"hard kernel node {hard_name!r} cannot have non-ordered selection {actual.get('selection')!r}"
            )
        if authority in ("git", "own") and not actual.get("enabled", True):
            raise ValueError(f"hard kernel node {hard_name!r} cannot be disabled under {authority!r} gate")

    # 3. Hard Prefix Dominance under `dispatch` and soft-node safety checks (Theorem 1 & 4)
    if authority in ("git", "own"):
        dispatch_kids = sorted(children_map.get("dispatch", ()), key=_sort_key)
        hard_prefix_orders = [
            float(n.get("order") or 0.0)
            for n in dispatch_kids
            if n["name"] in ("owner_message", "owner_calendar_due") and n.get("invariant") == "hard"
        ]
        hard_floor = max(hard_prefix_orders) if hard_prefix_orders else 100.0
        named_node = nodes.get("named")
        named_order = float(named_node.get("order") or 500.0) if named_node else 500.0

        for name, node in nodes.items():
            if node.get("invariant") == "hard":
                continue
            # Owner-authored soft nodes are allowed unless checked under git/own? Under git,
            # external/remote trees cannot smuggle protected-event hijacks or prefix overrides either.
            path = _ancestors_in_map(nodes, name)
            is_owner_authored = (node.get("origin") or {}).get("by") == "owner"
            if "safety" in path and not is_owner_authored:
                raise ValueError(f"soft node {name!r} cannot attach inside hard 'safety' subtree")
            if node.get("parent") == "dispatch" and not is_owner_authored:
                if float(node.get("order") or 0.0) <= hard_floor:
                    raise ValueError(
                        f"soft node {name!r} (order={node.get('order')}) cannot precede hard owner prefix (order<={hard_floor})"
                    )
            if not is_owner_authored:
                when = node["when"]
                if _matches_protected_event(when):
                    raise ValueError(f"soft node {name!r} cannot intercept protected core events")
                if name != "unhandled_world" and _contains_unconstrained_wildcard(when):
                    raise ValueError(f"soft node {name!r} cannot use unconstrained wildcard event '*'")
                # Check shadowing of `named` for any soft node ordered before `named` under `dispatch`
                if "dispatch" in path and len(path) >= 3:
                    top_in_dispatch = nodes[path[2]]
                    if top_in_dispatch["name"] != "named" and float(top_in_dispatch.get("order") or 0.0) < named_order:
                        if _shadows_named(when):
                            raise ValueError(f"soft node {name!r} before 'named' cannot shadow 'named' with wildcard '*'")


@dataclass
class TickResult:
    """Outcome of one canonical Behavior Tree tick over a Blackboard."""

    status: str = FAILURE
    taken: list[dict[str, Any]] = field(default_factory=list)
    contexts: list[dict[str, Any]] = field(default_factory=list)
    halted: list[str] = field(default_factory=list)
    lit_paths: list[list[str]] = field(default_factory=list)
    next_cooldown_at: float | None = None
    body_frame: dict[str, Any] | None = None
    modulated_scores: dict[str, float] = field(default_factory=dict)

    @property
    def primary(self) -> dict[str, Any] | None:
        return self.taken[0] if self.taken else None


def _condition_has_drive_gte(cond: Any) -> bool:
    if not isinstance(cond, dict):
        return False
    if "drive_gte" in cond:
        return True
    for key in ("all", "any"):
        sub = cond.get(key)
        if isinstance(sub, list) and any(_condition_has_drive_gte(c) for c in sub):
            return True
    if isinstance(cond.get("not"), dict):
        return _condition_has_drive_gte(cond["not"])
    return False


def _extract_drive_thresholds(cond: Any) -> tuple[float, ...]:
    if not isinstance(cond, dict):
        return ()
    out: list[float] = []
    if "drive_gte" in cond:
        val = cond["drive_gte"]
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            out.append(float(val))
    for key in ("all", "any"):
        sub = cond.get(key)
        if isinstance(sub, list):
            for c in sub:
                out.extend(_extract_drive_thresholds(c))
    # Do not extract under `not` since `not drive_gte` flips downward rather than upward
    return tuple(out)


def _extract_required_events(cond: Any) -> frozenset[str] | None:
    """Return exact set of `event.kind` values required by `cond`, or None if wildcard/non-event."""
    if not isinstance(cond, dict) or not cond:
        return None
    if "event" in cond:
        kinds = cond["event"]
        if kinds == "*":
            return None
        if isinstance(kinds, str):
            return frozenset({kinds})
        if isinstance(kinds, list):
            if "*" in kinds:
                return None
            return frozenset(str(k) for k in kinds)
        return None
    if "outcome" in cond:
        return frozenset({"asp.outcome"})
    if "all" in cond and isinstance(cond["all"], list):
        narrowed: frozenset[str] | None = None
        for sub in cond["all"]:
            sk = _extract_required_events(sub)
            if sk is not None:
                narrowed = sk if narrowed is None else (narrowed & sk)
        return narrowed
    if "any" in cond and isinstance(cond["any"], list) and cond["any"]:
        union: set[str] = set()
        for sub in cond["any"]:
            sk = _extract_required_events(sub)
            if sk is None:
                return None
            union.update(sk)
        return frozenset(union)
    return None


def _names_event(cond: Any, kind: str) -> bool:
    """True when `cond` explicitly names event `kind` (exactly or by a non-`*` pattern) outside a `not`.

    Used for specificity in modulated competition: a branch written for this very event outranks
    a generic branch that merely tolerates any event, before drive orders branches within a tier."""
    if not kind or not isinstance(cond, dict) or not cond:
        return False
    if "event" in cond:
        raw = cond["event"]
        kinds = [raw] if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
        for k in kinds:
            k = str(k)
            if k == "*" or not k:
                continue
            if k == kind or (any(ch in k for ch in "*?[") and fnmatch.fnmatchcase(kind, k)):
                return True
        return False
    if "outcome" in cond:
        return kind == "asp.outcome"
    for key in ("all", "any"):
        if isinstance(cond.get(key), list):
            return any(_names_event(sub, kind) for sub in cond[key])
    return False


def _refractory_of(node: dict[str, Any]) -> float | None:
    dec = node.get("decorator") if isinstance(node.get("decorator"), dict) else {}
    rf = dec.get("refractory")
    return float(rf) if isinstance(rf, (int, float)) and not isinstance(rf, bool) and rf > 0 else None


def _is_silence_absorber(answer: Any) -> bool:
    return isinstance(answer, dict) and set(answer) == {"nothing"} and bool(answer.get("nothing"))


def _is_passive_answer(answer: Any) -> bool:
    """Zero-cost posture or silence leaves (`body` / `nothing`): they act on nothing outside."""
    if not isinstance(answer, dict) or not answer:
        return False
    return set(answer) <= {"body", "nothing"}


def _extract_required_places(cond: Any) -> frozenset[str] | None:
    """Return exact set of `event.place` values required by `cond`, or None if unconstrained."""
    if not isinstance(cond, dict) or not cond:
        return None
    if "event" in cond or "outcome" in cond:
        pl = cond.get("place")
        if isinstance(pl, str) and pl:
            return frozenset({pl})
        return None
    if "all" in cond and isinstance(cond["all"], list):
        narrowed: frozenset[str] | None = None
        for sub in cond["all"]:
            sp = _extract_required_places(sub)
            if sp is not None:
                narrowed = sp if narrowed is None else (narrowed & sp)
        return narrowed
    if "any" in cond and isinstance(cond["any"], list) and cond["any"]:
        union: set[str] = set()
        for sub in cond["any"]:
            sp = _extract_required_places(sub)
            if sp is None:
                return None
            union.update(sp)
        return frozenset(union)
    return None


def _extract_required_actions(cond: Any) -> frozenset[str] | None:
    """Return exact set of `action` verbs required by `cond`, or None if unconstrained."""
    if not isinstance(cond, dict) or not cond:
        return None
    if "action" in cond:
        verbs = cond["action"]
        if verbs == "*":
            return None
        if isinstance(verbs, str):
            return frozenset({verbs})
        if isinstance(verbs, list):
            if "*" in verbs:
                return None
            return frozenset(str(v) for v in verbs)
        return None
    if "all" in cond and isinstance(cond["all"], list):
        narrowed: frozenset[str] | None = None
        for sub in cond["all"]:
            sa = _extract_required_actions(sub)
            if sa is not None:
                narrowed = sa if narrowed is None else (narrowed & sa)
        return narrowed
    if "any" in cond and isinstance(cond["any"], list) and cond["any"]:
        union: set[str] = set()
        for sub in cond["any"]:
            sa = _extract_required_actions(sub)
            if sa is None:
                return None
            union.update(sa)
        return frozenset(union)
    return None


class _SignalIndex:
    """Value-bucketed child index per parent node for O(K_match) signal dispatch.

    Provably equivalent to linear child scanning: nodes with `inverter` or `force_success`
    decorators are always retained as wildcards, and parents fall back to full ordered
    children whenever `running` is non-empty so standard BT preemption/halting is preserved.
    """

    def __init__(
        self,
        children_map: dict[str | None, list[dict[str, Any]]],
        by_name: dict[str, dict[str, Any]],
    ) -> None:
        self.all_children: dict[str, list[dict[str, Any]]] = {}
        self.event_buckets: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.event_wildcards: dict[str, list[dict[str, Any]]] = {}
        self.req_places: dict[str, frozenset[str]] = {}
        self.req_actions: dict[str, frozenset[str]] = {}
        self.has_drive_gte: dict[str, bool] = {}
        self.threshold_nodes: list[tuple[dict[str, Any], tuple[float, ...]]] = []
        self.refractory_nodes: list[dict[str, Any]] = []
        self.passive_nodes: frozenset[str] = frozenset()
        self.modulated_selectors: list[dict[str, Any]] = []
        self.modulated_leaf_nodes: list[dict[str, Any]] = []
        self.modulated_wake_nodes: list[dict[str, Any]] = []
        self.modulated_wake_names: frozenset[str] = frozenset()
        passive: set[str] = set()

        for name, node in by_name.items():
            when = node.get("when")
            has_dg = _condition_has_drive_gte(when)
            self.has_drive_gte[name] = has_dg
            enabled = bool(node.get("enabled", True))
            stage_active = (
                node.get("invariant") == "hard"
                or str(node.get("stage") or "active").strip().lower() not in ("proposed", "shadow")
            )
            if _is_passive_answer(node.get("do")):
                passive.add(name)
            if enabled and stage_active:
                if has_dg:
                    ths = _extract_drive_thresholds(when)
                    if ths:
                        self.threshold_nodes.append((node, ths))
                ndec = node.get("decorator") if isinstance(node.get("decorator"), dict) else {}
                if ndec.get("refractory") and node.get("invariant") != "hard":
                    self.refractory_nodes.append(node)
                kind = _infer_kind(node, bool(children_map.get(name)))
                if (
                    kind == "selector"
                    and node.get("invariant") != "hard"
                    and str(node.get("selection") or "ordered").strip().lower() == "modulated"
                ):
                    self.modulated_selectors.append(node)
        self.passive_nodes = frozenset(passive)

        def _ancestors_active(node_name: str) -> bool:
            cur = by_name.get(node_name)
            visited: set[str] = set()
            while cur is not None:
                cname = str(cur.get("name") or "")
                if cname in visited:
                    return False
                visited.add(cname)
                if not cur.get("enabled", True):
                    return False
                if (
                    cur.get("invariant") != "hard"
                    and str(cur.get("stage") or "active").strip().lower() in ("proposed", "shadow")
                ):
                    return False
                pname = cur.get("parent")
                cur = by_name.get(str(pname)) if pname is not None else None
            return True

        seen_mod_leaves: set[str] = set()
        mod_wakes: list[dict[str, Any]] = []
        for sel in self.modulated_selectors:
            sname = str(sel.get("name") or "")
            if not sname or not _ancestors_active(sname):
                continue
            stack = list(children_map.get(sname, ()))
            visited_sub: set[str] = {sname}
            while stack:
                ch = stack.pop(0)
                cname = str(ch.get("name") or "")
                if not cname or cname in visited_sub:
                    continue
                visited_sub.add(cname)
                if not ch.get("enabled", True):
                    continue
                if (
                    ch.get("invariant") != "hard"
                    and str(ch.get("stage") or "active").strip().lower() in ("proposed", "shadow")
                ):
                    continue
                sub_kids = children_map.get(cname, ())
                ckind = _infer_kind(ch, bool(sub_kids))
                if sub_kids:
                    stack.extend(sub_kids)
                cdo = ch.get("do")
                if ckind == "leaf" and isinstance(cdo, dict) and cname not in seen_mod_leaves:
                    seen_mod_leaves.add(cname)
                    self.modulated_leaf_nodes.append(ch)
                    if "wake" in cdo:
                        mod_wakes.append(ch)
        self.modulated_wake_nodes = mod_wakes
        self.modulated_wake_names = frozenset(str(n["name"]) for n in mod_wakes)

        for parent, kids in children_map.items():
            if parent is None:
                continue
            self.all_children[parent] = list(kids)
            buckets: dict[str, list[dict[str, Any]]] = {}
            wilds: list[dict[str, Any]] = []
            for child in kids:
                cname = child["name"]
                if not child.get("enabled", True):
                    continue
                if child.get("invariant") != "hard" and str(child.get("stage") or "active").strip().lower() in ("proposed", "shadow"):
                    continue
                dec = child.get("decorator") if isinstance(child.get("decorator"), dict) else {}
                if dec.get("inverter") or dec.get("force_success"):
                    wilds.append(child)
                    continue
                when = child.get("when")
                req_ev = _extract_required_events(when)
                req_pl = _extract_required_places(when)
                req_act = _extract_required_actions(when)
                if req_pl is not None:
                    self.req_places[cname] = req_pl
                if req_act is not None:
                    self.req_actions[cname] = req_act
                if req_ev is None:
                    wilds.append(child)
                else:
                    for k in req_ev:
                        buckets.setdefault(k, []).append(child)
            self.event_buckets[parent] = buckets
            self.event_wildcards[parent] = wilds

    def candidate_children(
        self,
        parent: str,
        view: dict,
        *,
        running: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        all_kids = self.all_children.get(parent)
        if not all_kids:
            return []
        if running:
            return list(all_kids)

        buckets = self.event_buckets.get(parent)
        wilds = self.event_wildcards.get(parent, ())
        event = view.get("event") if isinstance(view, dict) else None
        ev_kind = event.get("kind") if isinstance(event, dict) else None
        ev_place = event.get("place") if isinstance(event, dict) else None

        if not buckets:
            candidates = list(wilds)
        elif ev_kind is None:
            candidates = list(wilds)
        else:
            matched = buckets.get(str(ev_kind))
            if not matched:
                candidates = list(wilds)
            elif not wilds:
                candidates = list(matched)
            else:
                candidates = list(matched) + list(wilds)
                candidates.sort(key=_sort_key)

        if not candidates:
            return []

        act = view.get("action") if isinstance(view, dict) else None
        if act is None and isinstance(view, dict):
            facts = view.get("facts")
            if isinstance(facts, dict):
                act = facts.get("action")
        act_verbs: set[str] | None = None
        if isinstance(act, dict):
            act_verbs = {
                v for v in (act.get("name"), act.get("verb"), act.get("tool"))
                if isinstance(v, str) and v
            }
            aliases = act.get("aliases")
            if isinstance(aliases, (list, tuple, set)):
                for a in aliases:
                    if isinstance(a, str) and a:
                        act_verbs.add(a)

        out: list[dict[str, Any]] = []
        for child in candidates:
            cname = child["name"]
            rpl = self.req_places.get(cname)
            if rpl is not None and ev_place not in rpl:
                continue
            ract = self.req_actions.get(cname)
            if ract is not None:
                if act_verbs is None or ract.isdisjoint(act_verbs):
                    continue
            out.append(child)
        return out


_IDLE_PROBE_EVENT: dict[str, Any] = {
    "kind": "world.idle",
    "scope": "internal",
    "place": "main",
    "data": {},
}


def _effective_explicit_drive_threshold(cond: Any) -> float | None:
    """Extract the effective upward `drive_gte` threshold required by `cond`, if any."""
    if not isinstance(cond, dict) or not cond:
        return None
    if "drive_gte" in cond:
        val = cond["drive_gte"]
        return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None
    if "all" in cond and isinstance(cond["all"], list):
        vals = [
            t for t in (_effective_explicit_drive_threshold(p) for p in cond["all"])
            if t is not None
        ]
        return max(vals) if vals else None
    if "any" in cond and isinstance(cond["any"], list) and cond["any"]:
        vals = [_effective_explicit_drive_threshold(p) for p in cond["any"]]
        if all(v is not None for v in vals):
            return min(v for v in vals if v is not None)
    return None


def _condition_allows_event(
    cond: Any,
    event: dict[str, Any],
    *,
    view_facts: dict[str, Any] | None = None,
) -> bool:
    """True when `cond` can hold for `event` once `drive_gte` crosses upward."""
    if not isinstance(cond, dict) or not cond:
        return True
    if "always" in cond:
        return bool(cond["always"])
    if "drive_gte" in cond:
        return True
    if "action" in cond or "outcome" in cond:
        return False
    if "event" in cond:
        return holds(cond, {"event": event})
    if "fact" in cond:
        return holds(cond, {"facts": view_facts}) if view_facts is not None else True
    if "all" in cond and isinstance(cond["all"], list):
        return all(_condition_allows_event(p, event, view_facts=view_facts) for p in cond["all"])
    if "any" in cond and isinstance(cond["any"], list):
        return any(_condition_allows_event(p, event, view_facts=view_facts) for p in cond["any"])
    if "not" in cond and isinstance(cond["not"], dict):
        sub = cond["not"]
        if "drive_gte" in sub:
            return True
        if is_situation(sub):
            return holds(cond, {"facts": view_facts}) if view_facts is not None else True
        return not _condition_allows_event(sub, event, view_facts=view_facts)
    return True


def _condition_allows_situation(
    cond: Any,
    *,
    view_facts: dict[str, Any] | None = None,
) -> bool:
    """True when `cond` can hold on a pure state/situation tick (`event=None`) once `drive_gte` holds."""
    if not isinstance(cond, dict) or not cond:
        return True
    if "always" in cond:
        return bool(cond["always"])
    if "drive_gte" in cond:
        return True
    if "event" in cond or "outcome" in cond or "action" in cond:
        return False
    if "fact" in cond:
        return holds(cond, {"facts": view_facts}) if view_facts is not None else True
    if "all" in cond and isinstance(cond["all"], list):
        return all(_condition_allows_situation(p, view_facts=view_facts) for p in cond["all"])
    if "any" in cond and isinstance(cond["any"], list):
        return any(_condition_allows_situation(p, view_facts=view_facts) for p in cond["any"])
    if "not" in cond and isinstance(cond["not"], dict):
        sub = cond["not"]
        if "drive_gte" in sub:
            return True
        if is_situation(sub):
            return holds(cond, {"facts": view_facts}) if view_facts is not None else True
        return True
    return True


def _polish_upward_root(
    gap_fn: Callable[[float], float],
    t_cand: float,
    *,
    deadline: float,
) -> float:
    """Ensure a root `t_cand` from `next_threshold_crossing` lands on the non-negative side
    `0 <= gap_fn(t*) <= ~1e-12` even if the solver terminated at midpoint within `1e-7`."""
    v0 = gap_fn(t_cand)
    if v0 >= 0.0 or v0 < -1e-5 or t_cand >= deadline:
        return t_cand
    for step in (1e-7, 1e-5, 1e-3, 5e-2):
        hi = min(deadline, t_cand + step)
        if hi <= t_cand:
            break
        if gap_fn(hi) >= 0.0:
            lo = t_cand
            for _ in range(36):
                mid = 0.5 * (lo + hi)
                if gap_fn(mid) >= 0.0:
                    hi = mid
                else:
                    lo = mid
            return hi
    return t_cand


def _is_due_commitment_wake(node: dict[str, Any]) -> bool:
    """Scheduled due commitments (`intention.due` / `calendar.due` without `refractory` or
    explicit `drive_gte`) execute when due instead of being silently starved by high `gamma(t)`."""
    if _refractory_of(node) is not None:
        return False
    when = node.get("when")
    if _condition_has_drive_gte(when):
        return False
    req_ev = _extract_required_events(when)
    return bool(req_ev and req_ev <= frozenset({"intention.due", "calendar.due"}))


def _is_own_budget_wake(wake_cfg: Any, event: dict[str, Any] | None = None) -> bool:
    """True when a `wake` answer spends autonomous `own` budget rather than `owner` reserve."""
    data = (event.get("data") or {}) if isinstance(event, dict) else {}
    if isinstance(wake_cfg, dict):
        spec = wake_cfg.get("whose", "from_event")
        if spec == "owner":
            return False
        if spec == "own":
            return True
        if spec == "from_outcome":
            return not bool(isinstance(event, dict) and event.get("origin_whose") == "owner")
        return not bool(data.get("owner"))
    return not bool(data.get("owner"))


class ModulatedTreeDispatcher:
    """Dynamic equilibrium threshold gate, wake-jump accounting, and zero-polling flip-clock
    dispatcher coupling a Standard Behavior Tree (`Tree`) to `CognitiveDynamics` /
    `EquilibriumDynamics` (Theorem 2).

    Backward-compatible by capability inspection (`equilibrium_state`, `record_wake`, and
    `inspect.signature(next_threshold_crossing)`): when bound to a baseline `CognitiveDynamics`
    without `equilibrium_state`, all modulated selectors degrade cleanly to baseline drive +
    refractory competition.
    """

    def __init__(
        self,
        tree: "Tree",
        dynamics: Any | None = None,
        *,
        eps: float = _DRIVE_EPS,
    ) -> None:
        self.tree = tree
        self.eps = max(0.0, float(eps))
        # Zero-cost competition leaves (a posture) applied on an idle dispatch and not yet
        # re-armed: excluded from the next selection until their gate drive drops below the
        # wake boundary, so one crossing applies them once and an eligible sibling can win.
        self._applied_postures: set[str] = set()
        # One idle probe at a time: a second caller sees what the first one applied.
        self._idle_probe_lock = threading.RLock()
        if dynamics is not None and tree.dynamics is not dynamics:
            tree.dynamics = dynamics
            if hasattr(tree, "_signal_index") and hasattr(dynamics, "passive_nodes"):
                dynamics.passive_nodes = tree._signal_index.passive_nodes
        tree._dispatcher = self

    @property
    def dynamics(self) -> Any:
        return self.tree.dynamics

    def has_equilibrium(self) -> bool:
        return callable(getattr(self.dynamics, "equilibrium_state", None))

    def has_record_wake(self) -> bool:
        return callable(getattr(self.dynamics, "record_wake", None))

    def supports_dynamic_crossing(self) -> bool:
        if not self.has_equilibrium():
            return False
        fn = getattr(self.dynamics, "next_threshold_crossing", None)
        if not callable(fn):
            return False
        sig = inspect.signature(fn)
        params = sig.parameters
        if "threshold" in params:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    def current_gamma(self, now: float) -> float | None:
        """Pure read-only lookup of pre-jump `gamma(t-)` via `equilibrium_state(now)['gamma']`."""
        if not self.has_equilibrium():
            return None
        eq = self.dynamics.equilibrium_state(float(now))
        if isinstance(eq, dict) and eq.get("gamma") is not None:
            return float(eq["gamma"])
        return None

    def gate_drive(
        self,
        node: Any,
        *,
        now: float,
        loops: Iterable[Any] | None = None,
    ) -> float:
        """Competition drive compared with `gamma(t)`: `w_b(t) - gamma_f * f_b(t) + tension_b(t)`."""
        return _exact_gate_drive(self.dynamics, node, now=float(now), loops=loops)

    def effective_drive(
        self,
        node: Any,
        *,
        now: float,
        loops: Iterable[Any] | None = None,
    ) -> float:
        return _exact_effective_drive(self.dynamics, node, now=float(now), loops=loops)

    def recovery_drive(
        self,
        node: Any,
        *,
        now: float,
        loops: Iterable[Any] | None = None,
    ) -> float:
        return _exact_recovery_drive(self.dynamics, node, now=float(now), loops=loops)

    def allows_modulated_leaf(
        self,
        node: dict[str, Any],
        *,
        now: float,
        loops: Iterable[Any] | None = None,
        gamma: float | None = None,
    ) -> bool:
        """Enforce `gate_drive(b, t) >= gamma(t)` on autonomous `wake` candidates inside
        `modulated` selectors while leaving 0-LLM `nothing` absorbers, `body` posture rests,
        `skill` / `stop` / `remind` leaves, and due commitments unblocked (`dLambda/dgamma < 0`)."""
        do = node.get("do")
        if not (isinstance(do, dict) and "wake" in do):
            return True
        if _is_due_commitment_wake(node):
            return True
        g = self.current_gamma(now) if gamma is None else gamma
        if g is None:
            return True
        return self.gate_drive(node, now=now, loops=loops) >= float(g) - self.eps

    def _call_record_wake(
        self,
        now: float,
        *,
        woke: bool,
        node_name: str | None,
        persist: bool,
    ) -> dict[str, float] | None:
        fn = getattr(self.dynamics, "record_wake", None)
        if not callable(fn):
            return None
        sig = inspect.signature(fn)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if has_varkw or "woke" in params:
            kwargs["woke"] = bool(woke)
        if has_varkw or "node_name" in params:
            kwargs["node_name"] = node_name
        if has_varkw or "persist" in params:
            kwargs["persist"] = bool(persist)
        pos_params = [
            p for p in params.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if pos_params or any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values()):
            return fn(float(now), **kwargs)
        if has_varkw or "now" in params:
            kwargs["now"] = float(now)
        return fn(**kwargs)

    def record_dispatch_outcome(
        self,
        taken: Sequence[dict[str, Any]],
        *,
        now: float,
        event: dict[str, Any] | None = None,
        persist_wake: bool = True,
        persist_non_wake: bool = False,
    ) -> dict[str, float] | None:
        """Settle one Behavior Tree control dispatch against `dynamics.record_wake`:
        - `woke=True` (`lambda -> lambda + 1/tau_lambda`) when a selected control leaf wakes on `own` budget;
        - `woke=False` (continuous state advance only) for `owner`-funded turns, 0-LLM hits, or `gamma(t)` suppression."""
        if not self.has_record_wake():
            return None
        wake_item = next(
            (
                item for item in taken
                if isinstance(item, dict) and "wake" in (item.get("answer") or {})
            ),
            None,
        )
        if wake_item is not None:
            node_name = str(wake_item.get("node") or "").strip() or None
            wake_cfg = (wake_item.get("answer") or {}).get("wake")
            spends_own = _is_own_budget_wake(wake_cfg, event)
            return self._call_record_wake(
                now,
                woke=spends_own,
                node_name=node_name,
                persist=persist_wake if spends_own else persist_non_wake,
            )
        chosen: str | None = None
        for item in taken:
            if not isinstance(item, dict):
                continue
            path = item.get("path") or ()
            if len(path) >= 2 and path[1] == "self_maintenance":
                continue
            chosen = str(item.get("node") or "").strip() or None
            if chosen:
                break
        if chosen is None and taken:
            first = taken[0]
            if isinstance(first, dict):
                chosen = str(first.get("node") or "").strip() or None
        return self._call_record_wake(
            now,
            woke=False,
            node_name=chosen,
            persist=persist_non_wake,
        )

    def _call_next_threshold_crossing(
        self,
        node: Any,
        *,
        threshold: float | None,
        now: float,
        loops: tuple[Any, ...],
        horizon_seconds: float,
        include_activation: bool = True,
        not_before: float | None = None,
    ) -> float | None:
        fn = getattr(self.dynamics, "next_threshold_crossing", None)
        if not callable(fn):
            return None
        sig = inspect.signature(fn)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        eff_now = float(now)
        eff_horizon = float(horizon_seconds)
        kwargs: dict[str, Any] = {}
        if threshold is None and not_before is not None and float(not_before) > eff_now:
            if has_varkw or "not_before" in params:
                kwargs["not_before"] = float(not_before)
            else:
                shift = float(not_before) - eff_now
                eff_now = float(not_before)
                eff_horizon = max(0.0, eff_horizon - shift)
        if has_varkw or "threshold" in params:
            kwargs["threshold"] = threshold
        if has_varkw or "now" in params:
            kwargs["now"] = eff_now
        if has_varkw or "loops" in params:
            kwargs["loops"] = loops
        if has_varkw or "horizon_seconds" in params:
            kwargs["horizon_seconds"] = eff_horizon
        if (has_varkw or "include_activation" in params) and (threshold is not None or not include_activation):
            kwargs["include_activation"] = bool(include_activation)
        elif (has_varkw or "include_activation" in params) and not include_activation:
            kwargs["include_activation"] = False
        return fn(node, **kwargs)

    def next_node_ready_time(
        self,
        node: dict[str, Any],
        *,
        now: float,
        loops: Iterable[Any] | None = None,
        horizon_seconds: float = DEFAULT_FLIP_HORIZON,
        cooldown_until: float | None = None,
    ) -> float | None:
        """Earliest `t* in (now, now + horizon_seconds]` where a modulated `wake` candidate
        simultaneously satisfies:
          (a) `decorator.refractory` recovery (`R_b(t*) >= REFRACTORY_THRESHOLD`),
          (b) dynamic equilibrium threshold (`gate_drive(b, t*) >= gamma(t*)`), and
          (c) explicit `drive_gte` threshold (`effective_drive(b, t*) >= theta_explicit`), if declared."""
        now_val = float(now)
        horizon = max(0.0, float(horizon_seconds))
        if horizon <= 0.0:
            return None
        deadline = now_val + horizon
        loop_tuple = tuple(loops) if loops else ()
        t = max(now_val, float(cooldown_until)) if cooldown_until is not None else now_val
        if t > deadline:
            return None

        has_refractory = bool(_refractory_of(node) is not None and node.get("invariant") != "hard")
        theta_explicit = _effective_explicit_drive_threshold(node.get("when"))
        dyn_eq = self.has_equilibrium() and not _is_due_commitment_wake(node)
        dyn_cross = self.supports_dynamic_crossing()

        for _ in range(12):
            rem = deadline - t
            if has_refractory:
                rec_t = self.recovery_drive(node, now=t, loops=loop_tuple)
                if rec_t < REFRACTORY_THRESHOLD - self.eps:
                    if rem <= 0.0:
                        return None
                    t_ref = self._call_next_threshold_crossing(
                        node,
                        threshold=REFRACTORY_THRESHOLD,
                        now=t,
                        loops=loop_tuple,
                        horizon_seconds=rem,
                        include_activation=False,
                    )
                    if t_ref is None or float(t_ref) <= t or float(t_ref) > deadline:
                        return None
                    t = _polish_upward_root(
                        lambda tau: self.recovery_drive(node, now=tau, loops=loop_tuple) - REFRACTORY_THRESHOLD,
                        float(t_ref),
                        deadline=deadline,
                    )
                    continue

            if dyn_eq:
                gamma_t = self.current_gamma(t)
                if gamma_t is not None:
                    gdrv_t = self.gate_drive(node, now=t, loops=loop_tuple)
                    if gdrv_t < gamma_t - self.eps:
                        if not dyn_cross or rem <= 0.0:
                            return None
                        t_g = self._call_next_threshold_crossing(
                            node,
                            threshold=None,
                            now=now_val,
                            loops=loop_tuple,
                            horizon_seconds=horizon,
                            include_activation=False,
                            not_before=t if t > now_val else None,
                        )
                        if t_g is None or float(t_g) <= t or float(t_g) > deadline:
                            return None
                        t = _polish_upward_root(
                            lambda tau: (
                                self.gate_drive(node, now=tau, loops=loop_tuple)
                                - float(self.current_gamma(tau) or 0.0)
                            ),
                            float(t_g),
                            deadline=deadline,
                        )
                        continue

            if theta_explicit is not None:
                drv_t = self.effective_drive(node, now=t, loops=loop_tuple)
                if drv_t < theta_explicit - self.eps:
                    if rem <= 0.0:
                        return None
                    t_e = self._call_next_threshold_crossing(
                        node,
                        threshold=theta_explicit,
                        now=t,
                        loops=loop_tuple,
                        horizon_seconds=rem,
                        include_activation=True,
                    )
                    if t_e is None or float(t_e) <= t or float(t_e) > deadline:
                        return None
                    t = _polish_upward_root(
                        lambda tau: self.effective_drive(node, now=tau, loops=loop_tuple) - theta_explicit,
                        float(t_e),
                        deadline=deadline,
                    )
                    continue

            return t if (now_val < t <= deadline) else None
        return None

    def _matches_world_idle_path(
        self,
        node: dict[str, Any],
        *,
        view_facts: dict[str, Any] | None = None,
    ) -> bool:
        path_names = self.tree.path_of(str(node.get("name") or ""))
        path_nodes = [self.tree._by_name[p] for p in path_names if p in self.tree._by_name]
        if not path_nodes:
            return False
        has_event_guard = any(not is_situation(pn.get("when") or {}) for pn in path_nodes)
        if not has_event_guard:
            return False
        return all(
            _condition_allows_event(pn.get("when"), _IDLE_PROBE_EVENT, view_facts=view_facts)
            for pn in path_nodes
        )

    def _is_flip_clock_wake_candidate(
        self,
        node: dict[str, Any],
        *,
        now: float,
        loops: tuple[Any, ...],
        view: dict[str, Any] | None = None,
        for_world_idle: bool = False,
    ) -> bool:
        view_facts = (
            view.get("facts")
            if (isinstance(view, dict) and isinstance(view.get("facts"), dict))
            else None
        )
        if self._matches_world_idle_path(node, view_facts=view_facts):
            return True
        if for_world_idle:
            return False
        nname = str(node.get("name") or "")
        if self.tree._signal_index.has_drive_gte.get(nname):
            return True
        if (
            _refractory_of(node) is not None
            and node.get("invariant") != "hard"
            and self.recovery_drive(node, now=now, loops=loops) < REFRACTORY_THRESHOLD - self.eps
        ):
            return True
        path_names = self.tree.path_of(nname)
        path_nodes = [self.tree._by_name[p] for p in path_names if p in self.tree._by_name]
        if (
            path_nodes
            and all(is_situation(pn.get("when") or {}) for pn in path_nodes)
            and all(_condition_allows_situation(pn.get("when"), view_facts=view_facts) for pn in path_nodes)
        ):
            if view_facts is not None:
                return True
            state_of = getattr(self.dynamics, "state_of", None)
            if callable(state_of) and state_of(nname) is not None:
                return True
        return False

    def next_flip_time(
        self,
        *,
        now: float | None = None,
        horizon_seconds: float = DEFAULT_FLIP_HORIZON,
        loops: Iterable[Any] | None = None,
        view: dict[str, Any] | None = None,
        for_world_idle: bool = False,
    ) -> float | None:
        """Unified zero-polling flip clock aggregating active cooldown expiries, joint
        `(refractory, D_b(t) >= gamma(t), drive_gte)` crossings for modulated wake candidates,
        non-wake `drive_gte` / refractory crossings, and eligible modulated selector crossovers."""
        with self.tree._lock:
            now_val = float(now) if now is not None else time.time()
            horizon = max(0.0, float(horizon_seconds))
            if horizon <= 0.0:
                return None
            deadline = now_val + horizon
            loop_tuple = tuple(loops) if loops else ()
            index = self.tree._signal_index
            mod_wake_names = index.modulated_wake_names
            view_facts = (
                view.get("facts")
                if (isinstance(view, dict) and isinstance(view.get("facts"), dict))
                else None
            )
            candidates: list[float] = []

            # 1. Active cooldown expiries (tracking per-node expiry for joint wake readiness)
            cooldown_until_by_node: dict[str, float] = {}
            for (nname, _scope), last_at in self.tree._cooldowns.items():
                node = self.tree._by_name.get(nname)
                if node is None or not node.get("enabled", True):
                    continue
                dec = node.get("decorator") if isinstance(node.get("decorator"), dict) else {}
                cd = dec.get("cooldown")
                if not cd:
                    continue
                exp = float(last_at) + float(cd)
                if now_val < exp <= deadline:
                    prev = cooldown_until_by_node.get(nname)
                    cooldown_until_by_node[nname] = max(prev, exp) if prev is not None else exp
                    if nname not in mod_wake_names:
                        candidates.append(exp)

            # 2. Joint (cooldown + refractory + gamma(t) + explicit drive_gte) ready times for modulated wake leaves
            for node in index.modulated_wake_nodes:
                nname = str(node.get("name") or "")
                cd_anc_vals = [
                    cooldown_until_by_node[p]
                    for p in self.tree.path_of(nname)
                    if p in cooldown_until_by_node
                ]
                cd_until = max(cd_anc_vals) if cd_anc_vals else None
                if not self._is_flip_clock_wake_candidate(
                    node,
                    now=now_val,
                    loops=loop_tuple,
                    view=view,
                    for_world_idle=for_world_idle,
                ) and cd_until is None:
                    continue
                t_ready = self.next_node_ready_time(
                    node,
                    now=now_val,
                    loops=loop_tuple,
                    horizon_seconds=horizon,
                    cooldown_until=cd_until,
                )
                if t_ready is not None and now_val < t_ready <= deadline:
                    candidates.append(t_ready)

            # 3. Non-wake `drive_gte` threshold crossings and non-wake refractory re-entries
            for node, thresholds in index.threshold_nodes:
                if node["name"] in mod_wake_names:
                    continue
                if for_world_idle and not self._matches_world_idle_path(node, view_facts=view_facts):
                    continue
                for th in thresholds:
                    t_cross = self._call_next_threshold_crossing(
                        node,
                        threshold=th,
                        now=now_val,
                        loops=loop_tuple,
                        horizon_seconds=horizon,
                        include_activation=True,
                    )
                    if t_cross is not None and now_val < t_cross <= deadline:
                        candidates.append(t_cross)

            for node in index.refractory_nodes:
                if node["name"] in mod_wake_names:
                    continue
                if for_world_idle and not self._matches_world_idle_path(node, view_facts=view_facts):
                    continue
                t_back = self._call_next_threshold_crossing(
                    node,
                    threshold=REFRACTORY_THRESHOLD,
                    now=now_val,
                    loops=loop_tuple,
                    horizon_seconds=horizon,
                    include_activation=False,
                )
                if t_back is not None and now_val < t_back <= deadline:
                    candidates.append(t_back)

            # 4. Modulated selector incumbent crossovers (filtered to challengers eligible at t_x)
            for sel in index.modulated_selectors:
                kids = [
                    c for c in self.tree._children.get(sel["name"], ())
                    if c.get("enabled", True)
                    and (
                        c.get("invariant") == "hard"
                        or str(c.get("stage") or "active").strip().lower() not in ("proposed", "shadow")
                    )
                ]
                if len(kids) < 2:
                    continue
                inc_name = self.dynamics.get_incumbent(sel["name"])
                inc_node = next((c for c in kids if c["name"] == inc_name), None)
                if inc_node is None:
                    ranked, _ = self.dynamics.rank_children(sel["name"], kids, now=now_val, loops=loop_tuple)
                    inc_node = ranked[0] if ranked else None
                if inc_node is None:
                    continue
                for ch in kids:
                    if ch["name"] == inc_node["name"]:
                        continue
                    if for_world_idle and not self._matches_world_idle_path(ch, view_facts=view_facts):
                        continue
                    t_x = self.dynamics.next_selector_crossover(
                        inc_node,
                        ch,
                        now=now_val,
                        loops=loop_tuple,
                        horizon_seconds=horizon,
                    )
                    if t_x is None or not (now_val < t_x <= deadline):
                        continue
                    if ch["name"] in mod_wake_names:
                        if (
                            _refractory_of(ch) is not None
                            and ch.get("invariant") != "hard"
                            and self.recovery_drive(ch, now=t_x, loops=loop_tuple) < REFRACTORY_THRESHOLD - self.eps
                        ):
                            continue
                        if not self.allows_modulated_leaf(ch, now=t_x, loops=loop_tuple):
                            continue
                        th_ch = _effective_explicit_drive_threshold(ch.get("when"))
                        if th_ch is not None and self.effective_drive(ch, now=t_x, loops=loop_tuple) < th_ch - self.eps:
                            continue
                    candidates.append(t_x)

            return min(candidates) if candidates else None

    def should_probe_idle(
        self,
        sit_view: dict[str, Any],
        *,
        now: float,
        next_flip_at: float | None = None,
    ) -> bool:
        """True when `now >= next_flip_at` or an enabled competition `world.idle` branch is
        already above all of its `(refractory, gamma(t), explicit drive_gte)` gates right now."""
        if next_flip_at is not None and float(now) >= float(next_flip_at):
            return True
        loops = tuple(sit_view.get("loops") or ())
        view_facts = sit_view.get("facts") if isinstance(sit_view.get("facts"), dict) else None
        index = self.tree._signal_index
        dyn_eq = self.has_equilibrium()
        gamma_now = self.current_gamma(now) if dyn_eq else None

        for node in index.modulated_leaf_nodes:
            if not self._matches_world_idle_path(node, view_facts=view_facts):
                continue
            if (
                _refractory_of(node) is not None
                and node.get("invariant") != "hard"
                and self.recovery_drive(node, now=now, loops=loops) < REFRACTORY_THRESHOLD - self.eps
            ):
                continue
            th_exp = _effective_explicit_drive_threshold(node.get("when"))
            do = node.get("do")
            is_wake = isinstance(do, dict) and "wake" in do
            if is_wake and gamma_now is not None and not _is_due_commitment_wake(node):
                if self.gate_drive(node, now=now, loops=loops) < gamma_now - self.eps:
                    continue
                if th_exp is not None and self.effective_drive(node, now=now, loops=loops) < th_exp - self.eps:
                    continue
                return True
            elif th_exp is not None:
                if self.effective_drive(node, now=now, loops=loops) >= th_exp - self.eps:
                    return True
        return False

    def dispatch(
        self,
        view: dict[str, Any],
        *,
        judge_event: bool | None = None,
        exclude_nodes: set[str] | frozenset[str] | None = None,
        record_use: bool = True,
    ) -> TickResult:
        """Dispatch one Blackboard `view` through the modulated Behavior Tree, enforcing
        `D_b(t) >= gamma(t)` on modulated `wake` candidates and settling `record_wake` once."""
        use_judge = (view.get("event") is not None) if judge_event is None else bool(judge_event)
        if use_judge:
            return self.tree.judge_tick(
                view,
                exclude_nodes=exclude_nodes,
                record_use=record_use,
            )
        return self.tree.tick(view, record_use=record_use)

    def tick_drive_flip(
        self,
        life: Any,
        sit_view: dict[str, Any],
        *,
        now: float,
        default_chat: str = "main",
    ) -> dict[str, Any] | None:
        """Zero-polling flip-clock tick shared with `_LifeTreeMixin._tick_drive_flip`."""
        if getattr(life, "busy", None) or getattr(life, "asleep_since", None) or getattr(life, "paused", False):
            return None
        loops = tuple(sit_view.get("loops") or ())
        index = getattr(self.tree, "_signal_index", None)
        competitions = {
            str(sel.get("name") or "")
            for sel in (getattr(index, "modulated_selectors", None) or ())
        } or {"cognitive_branches"}
        with self._idle_probe_lock:
            return self._tick_drive_flip_locked(
                life, sit_view, now=now, default_chat=default_chat, loops=loops, competitions=competitions,
            )

    def _rearm_applied_postures(self, *, now: float, loops: tuple) -> None:
        """Re-arm each applied posture whose gate drive has dropped below the wake boundary
        (gamma(t); the refractory threshold without an equilibrium)."""
        gamma = self.current_gamma(now) if self.has_equilibrium() else None
        threshold = REFRACTORY_THRESHOLD if gamma is None else gamma
        for name in list(self._applied_postures):
            node = self.tree._by_name.get(name)
            if node is None or not node.get("enabled", True):
                self._applied_postures.discard(name)
                continue
            if self.gate_drive(node, now=now, loops=loops) < threshold - self.eps:
                self._applied_postures.discard(name)

    def _tick_drive_flip_locked(
        self,
        life: Any,
        sit_view: dict[str, Any],
        *,
        now: float,
        default_chat: str,
        loops: tuple,
        competitions: set[str],
    ) -> dict[str, Any] | None:
        next_at = getattr(life, "_next_world_flip_at", None)
        matched_taken: dict[str, Any] | None = None
        self._rearm_applied_postures(now=now, loops=loops)
        if self.should_probe_idle(sit_view, now=now, next_flip_at=next_at):
            facts = sit_view.get("facts") if isinstance(sit_view.get("facts"), dict) else {}
            idle_ev = {
                "kind": "world.idle",
                "scope": "internal",
                "place": "main",
                "time": float(now),
                "data": {
                    "idle_seconds": facts.get("idle_seconds", 0.0),
                    "unread_world_changes": facts.get("unread_world_changes", 0),
                },
            }
            idle_view = {**sit_view, "event": idle_ev, "now": float(now)}
            res = self.dispatch(
                idle_view, judge_event=True, record_use=True,
                exclude_nodes=frozenset(self._applied_postures),
            )
            for taken in res.taken:
                path = taken.get("path") or ()
                if competitions.intersection(path):
                    matched_taken = taken
                    answer_fn = getattr(life, "_answer", None)
                    if callable(answer_fn):
                        answer_fn(default_chat, taken, idle_ev, view=idle_view)
                        answer = taken.get("answer") if isinstance(taken.get("answer"), dict) else {}
                        if taken.get("node") and "wake" not in answer:
                            self._applied_postures.add(str(taken["node"]))
                    break
        try:
            life._next_world_flip_at = self.next_flip_time(
                now=now,
                loops=loops,
                view=sit_view,
                for_world_idle=True,
            )
        except Exception:
            life._next_world_flip_at = None
        return matched_taken


class Tree:
    """One identity's single-root Standard Behavior Tree backed by a real native Git repo
    (`<identity>/tree/.git/`) with externalized runtime telemetry (`<identity>/tree-stats.json`)."""

    def __init__(self, identity, *, initial_branch: str = "main"):
        self.identity = identity
        self.repo_dir: Path = identity.directory / "tree"
        self.stats_path: Path = identity.directory / "tree-stats.json"
        self.dynamics_path: Path = identity.directory / DYNAMICS_FILENAME
        self.legacy_path: Path = identity.directory / "reactions.json"
        self.path: Path = self.repo_dir / "manifest.json"
        self._lock = threading.RLock()
        self._running: set[str] = set()
        self._cooldowns: dict[tuple[str, str], float] = {}
        self._batch_depth = 0
        self._mutation_depth = 0
        self._batch_paths: set[str] = set()
        self._batch_messages: list[str] = []
        self._batch_author = "agent"
        self._stats_fingerprint: tuple[bool, int, int, str] | None = None
        self._disk_tree_sig: tuple[str, int, int, int] | None = None
        self.lit: list[str] = []
        self.git = TreeGitRepo(self.repo_dir)
        self.dynamics = CognitiveDynamics(path=self.dynamics_path)

        with tree_migration_lock(identity.directory):
            with self._lock:
                if (identity.directory / ".upgrade-pending.json").is_file():
                    from harness_agent.tree.migration import _recover_pending_upgrade_locked

                    _recover_pending_upgrade_locked(identity.directory)
                fresh = not (self.repo_dir / "manifest.json").exists()
                if fresh:
                    init_tree_repo(self.repo_dir, initial_branch=initial_branch)
                self._stats: dict[str, dict[str, Any]] = self._load_stats()
                self._reload_from_disk()
                self._seed_missing_situation_cooldowns()
                if fresh and self.legacy_path.exists():
                    legacy = read(self.legacy_path, None)
                    if isinstance(legacy, dict) and legacy.get("nodes"):
                        self._migrate_legacy(legacy)
                elif not fresh:
                    self._upgrade_legacy_control_nodes()

    def clone_memory(self) -> "Tree":
        """Return a pure in-memory clone of this Behavior Tree for zero-side-effect
        dry-run validation and trace replay. Never writes to disk, stats, or Git."""
        with self._lock:
            clone = object.__new__(Tree)
            clone.identity = self.identity
            clone.repo_dir = self.repo_dir
            clone.stats_path = self.stats_path
            clone.dynamics_path = self.dynamics_path
            clone.legacy_path = self.legacy_path
            clone.path = self.path
            clone._lock = threading.RLock()
            clone._running = set()
            clone._cooldowns = {}
            clone._batch_depth = 0
            clone._mutation_depth = 0
            clone._batch_paths = set()
            clone._batch_messages = []
            clone._batch_author = "agent"
            clone._stats_fingerprint = None
            clone._disk_tree_sig = None
            clone.lit = []
            clone.git = None
            clone.dynamics = self.dynamics.clone_memory()
            clone._in_memory = True
            clone._manifest = deepcopy(self._manifest)
            clone._stats = deepcopy(self._stats)
            clone._mem_nodes = self._raw_nodes_map()
            clone.data = {
                "format": FORMAT,
                "root": clone._manifest.get("root", "root"),
                "branch": self.data.get("branch", "main"),
                "head": self.data.get("head", ""),
                "nodes": [],
            }
            clone._reload_from_disk()
            return clone

    def parent_nodes(self) -> list[str]:
        """Names of container nodes in the live tree that can accept child nodes."""
        with self._lock:
            return [
                n["name"]
                for n in self._in_order()
                if _infer_kind(n, bool(self._children.get(n["name"]))) in ("selector", "sequence", "parallel")
            ]

    # ── Storage & Native Git Reloading ──

    def _stats_disk_fingerprint(self) -> tuple[bool, int, int, str]:
        """Return a deterministic content+stat fingerprint of `tree-stats.json` (or absent sentinel)
        so `_reload_from_disk` detects external rollbacks, edits, or deletions of `tree-stats.json`."""
        try:
            st = self.stats_path.stat()
            raw = self.stats_path.read_bytes()
        except OSError:
            return (False, 0, 0, "")
        import hashlib
        return (True, int(st.st_size), int(st.st_mtime_ns), hashlib.sha256(raw).hexdigest()[:16])

    def _load_stats(self) -> dict[str, dict[str, Any]]:
        self._stats_fingerprint = self._stats_disk_fingerprint()
        raw = read(self.stats_path, None)
        if isinstance(raw, dict):
            raw_cds = raw.get("cooldowns")
            if isinstance(raw_cds, dict):
                loaded_cds: dict[tuple[str, str], float] = {}
                for node_name, scopes in raw_cds.items():
                    if not isinstance(scopes, dict):
                        continue
                    for scope_key, ts in scopes.items():
                        try:
                            val = float(ts)
                        except (TypeError, ValueError):
                            continue
                        if val > 0:
                            loaded_cds[(str(node_name), str(scope_key))] = val
                self._cooldowns = loaded_cds
            if isinstance(raw.get("nodes"), dict):
                return deepcopy(raw["nodes"])
        return {}

    def _seed_missing_situation_cooldowns(self) -> None:
        """Upgrade bridge: for pre-existing `tree-stats.json` files that recorded `last`
        before `cooldowns` persistence existed, seed global cooldowns for situation nodes
        carrying a `cooldown` decorator so restarts never bypass an active cooldown window."""
        for name, node in self._by_name.items():
            dec = node.get("decorator") if isinstance(node.get("decorator"), dict) else {}
            if not dec.get("cooldown"):
                continue
            if not is_situation(node.get("when") or {}):
                continue
            if any(k[0] == name for k in self._cooldowns):
                continue
            last_ts = (self._stats.get(name) or {}).get("last")
            if isinstance(last_ts, (int, float)) and float(last_ts) > 0:
                self._cooldowns[(name, "global")] = float(last_ts)

    def _serialize_cooldowns(self) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        by_name = getattr(self, "_by_name", None) or {}
        for (node_name, scope_key), ts in self._cooldowns.items():
            if by_name:
                node = by_name.get(node_name)
                if node is None:
                    continue
                dec = node.get("decorator") if isinstance(node.get("decorator"), dict) else {}
                if not dec.get("cooldown"):
                    continue
            try:
                val = float(ts)
            except (TypeError, ValueError):
                continue
            if val > 0:
                out.setdefault(str(node_name), {})[str(scope_key)] = val
        return out

    def _save_stats(self) -> None:
        if getattr(self, "_in_memory", False):
            return
        cds = self._serialize_cooldowns()
        payload: dict[str, Any] = {"format": FORMAT, "nodes": self._stats}
        if cds:
            payload["cooldowns"] = cds
        atomic_write(
            self.stats_path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )
        self._stats_fingerprint = self._stats_disk_fingerprint()

    def _node_stats(self, name: str) -> dict[str, Any]:
        st = self._stats.get(name)
        if st is None:
            st = {"uses": 0, "done": 0, "failed": 0, "last": None}
            self._stats[name] = st
        return st

    def _keeps_failing(self, name: str) -> bool:
        recent = self._stats.get(name, {}).get("recent") or []
        return len(recent) >= DEMOTE_USES and sum(recent) / len(recent) < DEMOTE_RATE

    def _restart_changed_records(self, changed: list[dict[str, Any]]) -> None:
        """A node that is new, enabled again, or given another condition or action is judged
        on what it does from now on."""
        restarted = False
        for node in changed:
            old = self.node(node["name"])
            if (
                old is None
                or (node.get("enabled", True) and not old.get("enabled", True))
                or any(node.get(key) != old.get(key) for key in ("when", "do"))
            ):
                restarted |= self._stats.get(node["name"], {}).pop("recent", None) is not None
        if restarted:
            self._save_stats()

    def _merge_runtime_view(self, raw_node: dict[str, Any]) -> dict[str, Any]:
        """Return an in-memory node dict combining pure declarative Git fields with externalized stats."""
        row = deepcopy(raw_node)
        st = self._stats.get(row["name"], {})
        row["under"] = row.get("parent")  # ergonomic alias for callers
        row["core"] = row.get("invariant") == "hard"
        row["editable"] = row.get("invariant") != "hard"
        row["uses"] = int(st.get("uses") or 0)
        row["done"] = int(st.get("done") or 0)
        row["failed"] = int(st.get("failed") or 0)
        if st.get("last") is not None:
            row["last"] = st.get("last")
        if st.get("evidence"):
            row["evidence"] = st["evidence"]
        elif row["name"] in SEED_NODE_NAMES:
            row["evidence"] = "builtin"
        elif (row.get("origin") or {}).get("by") == "owner":
            row["evidence"] = "owner"
        else:
            row["evidence"] = "proposed"
        raw_stage_val = raw_node.get("stage")
        if raw_stage_val is not None:
            clean_stage = str(raw_stage_val).strip().lower()
            if clean_stage not in HABIT_STAGES:
                raise ValueError(f"node {row['name']!r} has invalid stage {raw_stage_val!r}")
            if (row.get("invariant") == "hard" or row.get("name") in T_MIN_HARD_NODES) and clean_stage != "active":
                raise ValueError(
                    f"hard invariant node {row['name']!r} cannot have non-active stage {raw_stage_val!r}"
                )
            row["stage"] = clean_stage
        else:
            row["stage"] = "active"
        raw_sel_val = raw_node.get("selection")
        if raw_sel_val is not None:
            clean_sel = str(raw_sel_val).strip().lower()
            if clean_sel not in SELECTOR_SELECTIONS:
                raise ValueError(f"node {row['name']!r} has invalid selection {raw_sel_val!r}")
            if clean_sel != "ordered" and row.get("kind") != "selector":
                raise ValueError(f"non-selector node {row['name']!r} cannot have selection={raw_sel_val!r}")
            if (row.get("invariant") == "hard" or row.get("name") in T_MIN_HARD_NODES) and clean_sel == "modulated":
                raise ValueError(
                    f"hard invariant selector {row['name']!r} cannot use selection='modulated'"
                )
            row["selection"] = clean_sel
        elif row.get("kind") == "selector":
            row["selection"] = "ordered"
        if st.get("promoted_from"):
            row["promoted_from"] = st["promoted_from"]
        if st.get("promoted_by"):
            row["promoted_by"] = st["promoted_by"]
        if st.get("source_event_seqs"):
            row["source_event_seqs"] = list(st["source_event_seqs"])
        if "first_fire_reported" in st:
            row["first_fire_reported"] = bool(st["first_fire_reported"])
        return row

    def mark_promoted_provenance(
        self,
        name: str,
        *,
        promoted_from: str,
        promoted_by: str,
        source_event_seqs: list[int] | tuple[int, ...] = (),
        visibility: str = "private",
        source_room: str = "",
    ) -> None:
        """Persist provenance metadata for a newly promoted habit so its first authorized-audience
        disclosure carries concise origin + source_event_seqs attribution (I5 / A4)."""
        clean_vis = str(visibility or "private").strip().lower()
        if clean_vis not in ("private", "shared"):
            clean_vis = "private"
        clean_room = str(source_room or "").strip().lstrip("#") if clean_vis == "shared" else ""
        if clean_vis == "shared" and not clean_room:
            clean_vis = "private"
        with self._lock:
            st = self._node_stats(name)
            st["promoted_from"] = str(promoted_from)
            st["promoted_by"] = str(promoted_by)
            st["source_event_seqs"] = [int(s) for s in source_event_seqs if isinstance(s, int) and s > 0]
            st["provenance_visibility"] = clean_vis
            if clean_room:
                st["provenance_source_room"] = clean_room
            else:
                st.pop("provenance_source_room", None)
            st["first_fire_reported"] = False
            st["promoted_at"] = time.time()
            node = self.node(name)
            if node is not None:
                node["promoted_from"] = st["promoted_from"]
                node["promoted_by"] = st["promoted_by"]
                node["source_event_seqs"] = list(st["source_event_seqs"])
                node["provenance_visibility"] = clean_vis
                if clean_room:
                    node["provenance_source_room"] = clean_room
                node["first_fire_reported"] = False
            self._save_stats()

    def _build_first_fire_provenance_unlocked(self, name: str) -> dict[str, Any] | None:
        st = self._stats.get(name)
        node = self.node(name)
        origin = (node.get("origin") or {}) if isinstance(node, dict) else {}
        promoted_from = str(
            (st.get("promoted_from") if isinstance(st, dict) else None)
            or origin.get("promoted_from")
            or ""
        ).strip()
        if not promoted_from:
            return None
        if isinstance(st, dict) and st.get("first_fire_reported") is True:
            return None
        promoted_by = str(
            (st.get("promoted_by") if isinstance(st, dict) else None)
            or origin.get("promoted_by")
            or "goal_completion"
        ).strip()
        raw_seqs = (
            (st.get("source_event_seqs") if isinstance(st, dict) else None)
            or origin.get("source_event_seqs")
            or []
        )
        seqs = [int(s) for s in raw_seqs if isinstance(s, int) and s > 0]
        raw_vis = str(
            (st.get("provenance_visibility") if isinstance(st, dict) else None)
            or origin.get("provenance_visibility")
            or "private"
        ).strip().lower()
        vis = raw_vis if raw_vis in ("private", "shared") else "private"
        src_room = str(
            (st.get("provenance_source_room") if isinstance(st, dict) else None)
            or origin.get("provenance_source_room")
            or ""
        ).strip().lstrip("#")
        if vis == "shared" and not src_room:
            vis = "private"
        seq_str = ",".join(str(s) for s in seqs)
        tag = f"origin={promoted_from} ({promoted_by})" + (f" seqs=[{seq_str}]" if seq_str else "")
        return {
            "node": name,
            "promoted_from": promoted_from,
            "promoted_by": promoted_by,
            "source_event_seqs": seqs,
            "visibility": vis,
            **({"source_room": src_room} if src_room else {}),
            "tag": tag,
        }

    def peek_first_fire_provenance(self, name: str) -> dict[str, Any] | None:
        """Read-only inspection of pending first-fire provenance (NEVER mutates `first_fire_reported`).
        Used by audience gates (A4) so firing in an unauthorized room never burns the owner's
        one-time disclosure."""
        with self._lock:
            return self._build_first_fire_provenance_unlocked(name)

    def consume_first_fire_provenance(self, name: str) -> dict[str, Any] | None:
        """Idempotently consume first-fire provenance on a newly promoted habit (I5).
        Returns concise provenance metadata on the very first authorized disclosure and persists
        `first_fire_reported=True` in `tree-stats.json`; returns `None` on all subsequent fires."""
        with self._lock:
            prov = self._build_first_fire_provenance_unlocked(name)
            if prov is None:
                return None
            st = self._node_stats(name)
            st["promoted_from"] = prov["promoted_from"]
            st["promoted_by"] = prov["promoted_by"]
            st["source_event_seqs"] = list(prov["source_event_seqs"])
            st["provenance_visibility"] = prov["visibility"]
            if prov.get("source_room"):
                st["provenance_source_room"] = prov["source_room"]
            st["first_fire_reported"] = True
            st["first_fired_at"] = time.time()
            node = self.node(name)
            if isinstance(node, dict):
                node["first_fire_reported"] = True
            self._save_stats()
            return prov

    def _reload_from_disk(self) -> None:
        if getattr(self, "_in_memory", False):
            with self._lock:
                merged = [self._merge_runtime_view(n) for n in self._mem_nodes.values()]
                self.data = {
                    "format": FORMAT,
                    "root": self._manifest.get("root", "root"),
                    "branch": self.data.get("branch", "main"),
                    "head": self.data.get("head", ""),
                    "nodes": merged,
                }
                self._build()
            return
        with tree_migration_lock(self.identity.directory):
            with self._lock:
                if (self.identity.directory / ".upgrade-pending.json").is_file():
                    from harness_agent.tree.migration import _recover_pending_upgrade_locked

                    _recover_pending_upgrade_locked(self.identity.directory)
                prev_data = getattr(self, "data", None)
                prev_head = str(prev_data.get("head") or "") if isinstance(prev_data, dict) else ""
                prev_branch = str(prev_data.get("branch") or "") if isinstance(prev_data, dict) else ""
                disk_branch = self.git.current_branch()
                disk_head = self.git.head_sha()
                disk_stats_fp = self._stats_disk_fingerprint()
                external_stats_changed = (
                    self._stats_fingerprint is not None and disk_stats_fp != self._stats_fingerprint
                )
                external_git_changed = (
                    (bool(prev_head) and bool(disk_head) and disk_head != prev_head)
                    or (bool(prev_branch) and bool(disk_branch) and disk_branch != prev_branch)
                )
                reloaded_stats = False
                if external_stats_changed or external_git_changed:
                    self._cooldowns = {}
                    self._stats = self._load_stats()
                    reloaded_stats = True
                if hasattr(self, "dynamics") and self.dynamics is not None:
                    self.dynamics.reload_if_changed()
                manifest, raw_nodes = load_nodes_from_dir(self.repo_dir)
                for nname, nraw in raw_nodes.items():
                    if nraw.get("stage") is not None:
                        clean_s = str(nraw.get("stage")).strip().lower()
                        if clean_s not in HABIT_STAGES:
                            raise ValueError(
                                f"node {nname!r} on disk has invalid stage {nraw.get('stage')!r}"
                            )
                        if (nraw.get("invariant") == "hard" or nname in T_MIN_HARD_NODES) and clean_s != "active":
                            raise ValueError(
                                f"hard invariant node {nname!r} on disk has forbidden non-active stage "
                                f"{nraw.get('stage')!r}"
                            )
                    if nraw.get("selection") is not None:
                        clean_sel = str(nraw.get("selection")).strip().lower()
                        if clean_sel not in SELECTOR_SELECTIONS:
                            raise ValueError(
                                f"node {nname!r} on disk has invalid selection {nraw.get('selection')!r}"
                            )
                        if clean_sel != "ordered" and nraw.get("kind") != "selector":
                            raise ValueError(
                                f"non-selector node {nname!r} on disk cannot set selection={nraw.get('selection')!r}"
                            )
                        if (nraw.get("invariant") == "hard" or nname in T_MIN_HARD_NODES) and clean_sel == "modulated":
                            raise ValueError(
                                f"hard invariant selector {nname!r} on disk cannot use selection='modulated'"
                            )
                self._manifest = manifest
                merged = [self._merge_runtime_view(n) for n in raw_nodes.values()]
                self.data = {
                    "format": FORMAT,
                    "root": manifest.get("root", "root"),
                    "branch": disk_branch,
                    "head": disk_head,
                    "nodes": merged,
                }
                self._build()
                if reloaded_stats:
                    self._seed_missing_situation_cooldowns()
                self._disk_tree_sig = self._disk_tree_version()

    def _disk_tree_version(self) -> tuple[str, int, int, int]:
        """Ultra-lightweight disk version signature (zero subprocesses, zero full-file hashing)
        covering `.git/HEAD` + resolved ref, `manifest.json`, and `nodes/*.json` mtime/count."""
        if getattr(self, "_in_memory", False):
            return ("", 0, 0, 0)
        head_token = ""
        git_dir = self.repo_dir / ".git"
        head_file = git_dir / "HEAD"
        try:
            head_raw = head_file.read_text(encoding="utf-8", errors="replace").strip()
            if head_raw.startswith("ref:"):
                ref_rel = head_raw[4:].strip()
                ref_path = git_dir / ref_rel
                if ref_path.is_file():
                    head_token = f"{ref_rel}:{ref_path.read_text(encoding='utf-8', errors='replace').strip()}"
                else:
                    packed = git_dir / "packed-refs"
                    packed_mt = int(packed.stat().st_mtime_ns) if packed.is_file() else 0
                    head_token = f"{ref_rel}:packed:{packed_mt}"
            else:
                head_token = head_raw
        except OSError:
            head_token = ""
        try:
            manifest_mt = int((self.repo_dir / "manifest.json").stat().st_mtime_ns)
        except OSError:
            manifest_mt = 0
        nodes_count = 0
        nodes_max_mt = 0
        nodes_dir = self.repo_dir / "nodes"
        try:
            with os.scandir(nodes_dir) as it:
                for entry in it:
                    if not entry.name.endswith(".json"):
                        continue
                    nodes_count += 1
                    try:
                        mt = int(entry.stat(follow_symlinks=False).st_mtime_ns)
                        if mt > nodes_max_mt:
                            nodes_max_mt = mt
                    except OSError:
                        pass
        except OSError:
            pass
        return (head_token, manifest_mt, nodes_count, nodes_max_mt)

    def reload(self) -> None:
        """Reload the Behavior Tree and externalized stats/dynamics from disk."""
        self._reload_from_disk()

    def reload_if_changed(self) -> bool:
        """Hot-reload from disk if another process (e.g. CLI upgrade/edit) updated the tree."""
        if getattr(self, "_in_memory", False):
            return False
        if self._mutation_depth > 0 or self._batch_depth > 0:
            return False
        sig = self._disk_tree_version()
        if self._disk_tree_sig is not None and sig == self._disk_tree_sig:
            return False
        self._reload_from_disk()
        return True

    @contextmanager
    def _mutation_lock(self, *, sync_disk: bool = True):
        """Acquire the global Behavior Tree lock hierarchy (`tree_migration_lock` -> `self._lock`)
        and reload the latest on-disk state once at the outermost mutation entry so concurrent
        upgrades, rollbacks, or peer-process edits are never silently overwritten."""
        if getattr(self, "_in_memory", False):
            with self._lock:
                yield
            return
        with tree_migration_lock(self.identity.directory):
            with self._lock:
                is_outer = self._mutation_depth == 0
                self._mutation_depth += 1
                try:
                    if is_outer and sync_disk and self._batch_depth == 0:
                        self._reload_from_disk()
                    yield
                finally:
                    self._mutation_depth -= 1

    def _validate_loaded_nodes(self, nodes: dict[str, dict[str, Any]]) -> None:
        validate_tree_invariants(nodes, authority="git")

    @contextmanager
    def batch(self, message: str | None = None, *, author: str = "owner"):
        """Group multiple tree mutations into a single atomic native Git commit.
        Every operation inside the batch still enforces `validate_tree_invariants`
        immediately; if any operation raises, the entire batch rolls back cleanly."""
        with self._mutation_lock(sync_disk=True):
            self._batch_depth += 1
            if self._batch_depth == 1:
                self._batch_paths.clear()
                self._batch_messages.clear()
                self._batch_author = author
            try:
                yield self
            except Exception:
                self._batch_depth -= 1
                if self._batch_depth == 0:
                    self._batch_paths.clear()
                    self._batch_messages.clear()
                    self.git.restore_worktree()
                    self._reload_from_disk()
                raise
            else:
                self._batch_depth -= 1
                if self._batch_depth == 0 and self._batch_paths:
                    paths = sorted(self._batch_paths)
                    msg = message or (
                        self._batch_messages[0]
                        if len(self._batch_messages) == 1
                        else f"batch({len(self._batch_messages)}): " + "; ".join(self._batch_messages[:4])
                    )
                    self._batch_paths.clear()
                    self._batch_messages.clear()
                    sha = self.git.commit_all(msg, author=self._batch_author, paths=paths)
                    self.data["branch"] = self.git.current_branch()
                    self.data["head"] = sha
                    self._disk_tree_sig = self._disk_tree_version()

    def _commit_nodes(self, message: str, *, author: str = "agent", changed: list[dict[str, Any]] | None = None, removed: list[str] | None = None) -> str:
        """Write only touched node files and create one atomic native Git commit (or defer
        inside `with tree.batch():`). Holds `tree_migration_lock` and rejects stale writes
        if on-disk HEAD or branch diverged concurrently."""
        if getattr(self, "_in_memory", False):
            with self._lock:
                if changed:
                    for node in changed:
                        self._mem_nodes[node["name"]] = _canonical_node_payload(node)
                if removed:
                    for name in removed:
                        self._mem_nodes.pop(name, None)
                return self.data.get("head", "")
        with self._mutation_lock(sync_disk=False):
            if (self.identity.directory / ".upgrade-pending.json").is_file():
                from harness_agent.tree.migration import _recover_pending_upgrade_locked

                _recover_pending_upgrade_locked(self.identity.directory)
            if self._batch_depth == 0:
                disk_head = self.git.head_sha()
                mem_head = str(self.data.get("head") or "")
                disk_branch = self.git.current_branch()
                mem_branch = str(self.data.get("branch") or "")
                if (mem_head and disk_head and disk_head != mem_head) or (
                    mem_branch and disk_branch and disk_branch != mem_branch
                ):
                    raise ValueError(
                        f"tree conflict: on-disk tree changed concurrently "
                        f"({mem_branch}@{mem_head[:10]} -> {disk_branch}@{disk_head[:10]}); "
                        "reload and retry"
                    )
            paths: list[str] = []
            if changed:
                self._restart_changed_records(changed)
                for node in changed:
                    write_node_file(self.repo_dir, node)
                    paths.append(f"nodes/{_node_filename(node['name'])}")
            if removed:
                for name in removed:
                    remove_node_file(self.repo_dir, name)
                    paths.append(f"nodes/{_node_filename(name)}")
            if self._batch_depth > 0:
                self._batch_paths.update(paths)
                self._batch_messages.append(message)
                return self.data.get("head", "")
            sha = self.git.commit_all(message, author=author, paths=paths or None)
            self.data["branch"] = self.git.current_branch()
            self.data["head"] = sha
            self._disk_tree_sig = self._disk_tree_version()
            return sha

    def _migrate_legacy(self, old: dict[str, Any]) -> None:
        """Migrate Format 1..7 `reactions.json` into the Format 8 Git repository without losing
        any custom/owner/learned node or builtin enabled/telemetry state."""
        _, disk_nodes = load_nodes_from_dir(self.repo_dir)
        changed: list[dict[str, Any]] = []
        custom_raw: list[dict[str, Any]] = []

        for node in old.get("nodes") or ():
            if not isinstance(node, dict) or not node.get("name"):
                continue
            name = str(node["name"])
            if node.get("source") == "builtin":
                if name in _LEGACY_DROPPED_SLOTS:
                    continue
                mapped = _LEGACY_BUILTIN_MAP.get(name, name)
                if mapped in disk_nodes:
                    # Preserve enabled flag and runtime telemetry
                    disk_nodes[mapped]["enabled"] = bool(node.get("enabled", True))
                    changed.append(disk_nodes[mapped])
                    st = self._node_stats(mapped)
                    st["uses"] = int(node.get("uses") or 0)
                    st["done"] = int(node.get("done") or 0)
                    st["failed"] = int(node.get("failed") or 0)
                    if node.get("last") is not None:
                        st["last"] = node.get("last")
                continue
            if name in disk_nodes or name in _LEGACY_DROPPED_SLOTS:
                continue
            custom_raw.append(dict(node))

        # Place custom nodes in topological order, remapping retired Format 1..7 slot parents
        placed: set[str] = set(disk_nodes)
        remaining = list(custom_raw)
        next_ctx_order = 260.0
        next_dispatch_order = 350.0
        next_awake_order = 350.0
        next_tail_order = 800.0

        for _ in range(len(remaining) + 1):
            if not remaining:
                break
            next_round: list[dict[str, Any]] = []
            progressed = False
            for row in remaining:
                old_under = row.get("under")
                do = row.get("do")
                is_inject = isinstance(do, dict) and "inject" in do
                if old_under in ("context_assembly", "ctx_private", "ctx_learned") or (is_inject and old_under in (None, "learned_reactive", "learned_proactive")):
                    parent = "context_assembly" if "context_assembly" in disk_nodes else "root"
                    order = next_ctx_order
                    next_ctx_order += 10.0
                elif old_under == "learned_reactive":
                    parent = "dispatch"
                    order = next_dispatch_order
                    next_dispatch_order += 10.0
                elif old_under in ("learned_proactive", "proactive_act", "proactive_wakes"):
                    parent = "awake_own"
                    order = next_awake_order
                    next_awake_order += 10.0
                elif old_under is None:
                    parent = "dispatch"
                    order = next_tail_order
                    next_tail_order += 10.0
                elif old_under in placed:
                    parent = str(old_under)
                    sib_orders = [float(n.get("order") or 100.0) for n in disk_nodes.values() if n.get("parent") == parent]
                    order = (max(sib_orders) + 10.0) if sib_orders else 100.0
                else:
                    next_round.append(row)
                    continue

                origin = dict(row.get("origin") or {})
                if row.get("source") == "owner" and "by" not in origin:
                    origin["by"] = "owner"
                try:
                    migrated = _canonical_node_payload({
                        "name": row["name"],
                        "parent": parent,
                        "order": order,
                        "kind": _infer_kind(row),
                        "policy": row.get("policy"),
                        "invariant": "soft",
                        "enabled": bool(row.get("enabled", True)),
                        "about": str(row.get("about") or row["name"]),
                        "when": check_condition(row.get("when") or {"always": True}),
                        "do": check_answer(row.get("do")),
                        "decorator": check_decorator(row.get("decorator")) if row.get("decorator") else None,
                        "origin": origin or None,
                    })
                except ValueError:
                    continue
                disk_nodes[migrated["name"]] = migrated
                changed.append(migrated)
                placed.add(migrated["name"])
                st = self._node_stats(migrated["name"])
                st["uses"] = int(row.get("uses") or 0)
                st["done"] = int(row.get("done") or 0)
                st["failed"] = int(row.get("failed") or 0)
                if row.get("last") is not None:
                    st["last"] = row.get("last")
                if row.get("evidence"):
                    st["evidence"] = str(row["evidence"])
                progressed = True
            remaining = next_round
            if not progressed:
                break

        if changed:
            self._save_stats()
            self._commit_nodes("migrate legacy reactions.json to Format 8", author="system", changed=changed)
            self._reload_from_disk()
        elif self._stats:
            self._save_stats()
            self._reload_from_disk()

    def _upgrade_legacy_control_nodes(self) -> list[str]:
        """Idempotently upgrade unmodified pre-event-driven Format-8 builtin control nodes
        (`active_idle`, `thought_momentum`, `quiet_review`, `dreaming`, `unhandled_world`)
        to canonical SSOT definitions from `tree_git.CANONICAL_CONTROL_NODES`.
        Preserves `enabled`, `order`, `parent`, `origin`, and any custom user/agent edits."""
        _, disk_nodes = load_nodes_from_dir(self.repo_dir)
        updated_map = deepcopy(disk_nodes)
        changed: list[dict[str, Any]] = []

        def _has_clause(expr: Any, target: dict[str, Any]) -> bool:
            if expr == target:
                return True
            if isinstance(expr, dict):
                return any(_has_clause(v, target) for v in expr.values())
            if isinstance(expr, list):
                return any(_has_clause(item, target) for item in expr)
            return False

        def _node_ever_in_git_history(node_name: str) -> bool:
            if self.git is not None and self.git.is_repo():
                from harness_agent.tree.tree_git import _run_git
                proc = _run_git(
                    self.repo_dir,
                    "log",
                    "-n",
                    "1",
                    "--format=%H",
                    "--",
                    f"nodes/{node_name}.json",
                    check=False,
                )
                return bool(proc.returncode == 0 and (proc.stdout or "").strip())
            return node_name in self._stats

        def _any_node_injects_provider(nodes_map: dict[str, dict[str, Any]], provider: str) -> bool:
            for node in nodes_map.values():
                do = node.get("do") if isinstance(node, dict) else None
                inj = do.get("inject") if isinstance(do, dict) else None
                provs = inj.get("providers") if isinstance(inj, dict) else None
                if isinstance(provs, list) and provider in provs:
                    return True
            return False

        for name, canon in CANONICAL_CONTROL_NODES.items():
            cur = updated_map.get(name)
            if not isinstance(cur, dict):
                if name in ("skill_escalated", "skill_unachieved_model_step", "skill_unachieved", "skill_achieve_hole"):
                    parent_name = canon.get("parent")
                    if parent_name in updated_map and not _node_ever_in_git_history(name):
                        clean = _canonical_node_payload(deepcopy(canon))
                        updated_map[name] = clean
                        changed.append(clean)
                elif name == "hot_memory_context":
                    parent_name = canon.get("parent")
                    if (
                        parent_name in updated_map
                        and not _any_node_injects_provider(updated_map, "hot_memory")
                        and not _node_ever_in_git_history(name)
                    ):
                        clean = _canonical_node_payload(deepcopy(canon))
                        updated_map[name] = clean
                        changed.append(clean)
                continue
            cand = deepcopy(cur)
            modified = False
            do_wake = cand.get("do", {}).get("wake") if isinstance(cand.get("do"), dict) else None

            if name == "active_idle":
                legacy_when = (
                    _has_clause(cand.get("when"), {"fact": "idle_backoff_ok", "is": True})
                    or _has_clause(cand.get("when"), {"fact": "idle_seconds", "gte": 10})
                )
                missing_settle = isinstance(do_wake, dict) and "settle_on_quiet" not in do_wake
                if legacy_when:
                    cand["when"] = deepcopy(canon["when"])
                    cand["about"] = canon["about"]
                    modified = True
                if missing_settle:
                    cand["do"] = deepcopy(canon["do"])
                    modified = True
            elif name == "thought_momentum":
                if isinstance(do_wake, dict) and ("settle_on_quiet" not in do_wake or "emit_settled" not in do_wake):
                    new_wake = dict(do_wake)
                    new_wake.setdefault("settle_on_quiet", True)
                    new_wake.setdefault("emit_settled", False)
                    cand["do"] = {**cand["do"], "wake": new_wake}
                    modified = True
            elif name == "quiet_review":
                if (
                    _has_clause(cand.get("when"), {"fact": "chat_quiet_seconds", "gte": 120})
                    and not _has_clause(cand.get("when"), {"not": {"fact": "has_pending_work", "is": True}})
                ):
                    cand["when"] = deepcopy(canon["when"])
                    cand["about"] = canon["about"]
                    modified = True
            elif name == "dreaming":
                legacy_timer_dream = (
                    _has_clause(cand.get("when"), {"fact": "idle_seconds", "gte": 300})
                    and _has_clause(cand.get("when"), {"fact": "since_consolidated", "gte": 900})
                )
                legacy_raw_count_dream = (
                    _has_clause(cand.get("when"), {"fact": "unconsolidated_turns", "gte": 3})
                    and _has_clause(cand.get("when"), {"fact": "unconsolidated_memories", "gte": 12})
                    and not _has_clause(cand.get("when"), {"fact": "substantive_turns_since_dream", "gte": 12})
                )
                prev_store_ratio_dream_when = {
                    "any": [
                        {"all": [
                            {"not": {"fact": "desktop_input_active", "is": True}},
                            {"not": {"fact": "owner_active", "is": True}},
                            {"event": "learning.consolidate_ready"},
                        ]},
                        {"all": [
                            {"not": {"fact": "desktop_input_active", "is": True}},
                            {"not": {"fact": "owner_active", "is": True}},
                            {"fact": "busy", "is": False},
                            {"not": {"fact": "has_pending_work", "is": True}},
                            {"fact": "dreaming", "is": False},
                            {"any": [
                                {"fact": "substantive_turns_since_dream", "gte": 12},
                                {"fact": "memory_delta_count", "gte": 5},
                                {"all": [
                                    {"fact": "hot_memory_ratio", "gte": 0.75},
                                    {"fact": "memory_delta_count", "gte": 1},
                                ]},
                                {"all": [
                                    {"fact": "store_memory_ratio", "gte": 0.85},
                                    {"fact": "memory_delta_count", "gte": 1},
                                ]},
                            ]},
                        ]},
                    ]
                }
                legacy_store_ratio_dream = cand.get("when") == prev_store_ratio_dream_when
                if legacy_timer_dream or legacy_raw_count_dream or legacy_store_ratio_dream:
                    cand["when"] = deepcopy(canon["when"])
                    cand["about"] = canon["about"]
                    modified = True
                # The earlier builtin ran before quiet_review. Upgrade order so pending chat
                # reviews run before consolidation, with zero hardcoded cooldown.
                if cand.get("when") == canon["when"] and cand.get("order") == 100.0:
                    cand["order"] = canon["order"]
                    modified = True
            elif name == "unhandled_world":
                if (
                    cand.get("decorator") == {"cooldown": 120.0}
                    and isinstance(do_wake, dict)
                    and "reflex_miss" not in do_wake
                ):
                    cand["decorator"] = None
                    if cand.get("when") == {"event": "*", "match": {"scope": "world"}}:
                        cand["when"] = deepcopy(canon["when"])
                    new_wake = dict(do_wake)
                    new_wake["reflex_miss"] = True
                    cand["do"] = {**cand["do"], "wake": new_wake}
                    modified = True

            if modified:
                clean = _canonical_node_payload(cand)
                updated_map[name] = clean
                changed.append(clean)

        if not changed:
            return []
        self._validate_loaded_nodes(updated_map)
        names = [n["name"] for n in changed]
        self._commit_nodes(
            f"migrate builtin control nodes ({', '.join(names)}) to event-driven semantics",
            author="system",
            changed=changed,
        )
        self._reload_from_disk()
        return names

    # ── In-Memory Index & Structural Helpers ──

    def _build(self) -> None:
        """Rebuild fast parent->ordered-children index and core Reflexes path lookup."""
        by_name: dict[str, dict[str, Any]] = {}
        children: dict[str | None, list[dict[str, Any]]] = {}
        for node in self.data["nodes"]:
            node["under"] = node.get("parent")
            by_name[node["name"]] = node
            children.setdefault(node.get("parent"), []).append(node)
        for plist in children.values():
            plist.sort(key=_sort_key)
        self._by_name = by_name
        self._children = children
        self._signal_index = _SignalIndex(children, by_name)
        self.dynamics.passive_nodes = self._signal_index.passive_nodes

        ordered = self._in_order()
        self.data["nodes"] = ordered
        reflexes = Reflexes(1.0)
        for node in ordered:
            condition = node["when"]
            answer = node.get("do")
            reflexes.set(
                node["name"],
                lambda view, c=condition: holds(c, view),
                (lambda a=answer: a) if answer else None,
                under=node.get("parent"),
            )
            if not node.get("enabled", True):
                reflexes.nodes[node["name"]].stopped = True
        self.reflexes = reflexes

    def _in_order(self) -> list[dict[str, Any]]:
        """Deterministic pre-order traversal from `root` respecting fractional `(order, name)`."""
        out: list[dict[str, Any]] = []
        seen: set[str] = set()

        def walk(parent: str | None) -> None:
            for node in self._children.get(parent, ()):
                if node["name"] in seen:
                    continue
                seen.add(node["name"])
                out.append(node)
                walk(node["name"])

        walk(None)
        for node in self.data["nodes"]:
            if node["name"] not in seen:
                seen.add(node["name"])
                out.append(node)
        return out

    def context_of(self, action: str) -> list[str]:
        """Names of the nodes that answer the action `action` (a skill that runs), in tree order."""
        def names(expr) -> bool:
            if isinstance(expr, dict):
                wanted = expr.get("action")
                if wanted == action or (isinstance(wanted, (list, tuple)) and action in wanted):
                    return True
                return any(names(value) for value in expr.values())
            return isinstance(expr, list) and any(names(item) for item in expr)

        return [node["name"] for node in self.data["nodes"] if names(node.get("when"))]

    def path_of(self, name: str) -> list[str]:
        parts: list[str] = []
        seen: set[str] = set()
        cur = self._by_name.get(name)
        while cur is not None and cur["name"] not in seen:
            seen.add(cur["name"])
            parts.append(cur["name"])
            parent = cur.get("parent")
            cur = self._by_name.get(parent) if parent is not None else None
        parts.reverse()
        return parts

    def lowest_common_ancestor(self, names: Iterable[str]) -> str | None:
        """Return the deepest common ancestor across all existing nodes in `names` (or None)."""
        with self._lock:
            return lowest_common_ancestor_in_map(self._by_name, names)

    @staticmethod
    def is_fallback_leaf(node: dict[str, Any] | None) -> bool:
        """Identify catch-all/fallback leaves cleanly without domain priors."""
        return is_fallback_leaf(node)

    def topology_audit(
        self,
        *,
        recent_traces: list[dict[str, Any]] | None = None,
        skills: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Pure read-only Growing Behavior Tree topology & CDL health audit (lift candidates,
        shadowed siblings, single-child wrappers, flat sprawl, persisted trace anchors,
        `same_goal_scattered`, `effect_conflict`, `check_health_warnings`, and
        `unconditional_context_inject`)."""
        with self._lock:
            return audit_nodes_topology(
                self._raw_nodes_map(),
                recent_traces=recent_traces,
                skills=skills,
            )

    def matched_conditions_on_path(
        self,
        path: Iterable[str],
        view: dict | None = None,
    ) -> list[dict[str, Any]]:
        """Collect all concrete non-`always` `when` conditions satisfied along `path` (root -> leaf)."""
        out: list[dict[str, Any]] = []
        for anc_name in path:
            anc = self._by_name.get(anc_name)
            if anc is None:
                continue
            mc = extract_matched_condition(anc.get("when"), view)
            if mc is not None:
                out.append(mc)
        return out

    def subtree_names(self, root_name: str) -> set[str]:
        out = {root_name}
        stack = [root_name]
        while stack:
            cur = stack.pop()
            for ch in self._children.get(cur, ()):
                if ch["name"] not in out:
                    out.add(ch["name"])
                    stack.append(ch["name"])
        return out

    def node(self, name: str) -> dict[str, Any] | None:
        return self._by_name.get(name) if hasattr(self, "_by_name") else next(
            (n for n in self.data["nodes"] if n["name"] == name), None
        )

    @classmethod
    def _condition_has_action(cls, cond: Any) -> bool:
        if not isinstance(cond, dict):
            return False
        if "action" in cond:
            return True
        for key in ("all", "any"):
            sub = cond.get(key)
            if isinstance(sub, list) and any(cls._condition_has_action(c) for c in sub):
                return True
        if isinstance(cond.get("not"), dict):
            return cls._condition_has_action(cond["not"])
        return False

    def is_action_scoped(self, name: str) -> bool:
        """True when `name` or any ancestor along its path to root declares an `action` condition."""
        seen: set[str] = set()
        cur = self.node(name)
        while cur is not None:
            cname = str(cur.get("name") or "")
            if not cname or cname in seen:
                break
            seen.add(cname)
            if self._condition_has_action(cur.get("when")):
                return True
            parent_name = cur.get("parent")
            cur = self.node(str(parent_name)) if parent_name else None
        return False

    def node_ever_in_git_history(self, name: str) -> bool:
        """True when `nodes/<name>.json` has ever existed in this tree's Git history (or stats)."""
        if not name:
            return False
        if self.git is not None and self.git.is_repo():
            from harness_agent.tree.tree_git import _run_git

            proc = _run_git(
                self.repo_dir,
                "log",
                "-n",
                "1",
                "--format=%H",
                "--",
                f"nodes/{name}.json",
                check=False,
            )
            return bool(proc.returncode == 0 and (proc.stdout or "").strip())
        return name in self._stats

    def was_explicitly_removed(self, name: str) -> bool:
        """True when `name` is currently absent from the live tree but existed in Git history
        (a removal tombstone preventing background compilers from resurrecting deleted nodes)."""
        if not name or self.node(name) is not None:
            return False
        return self.node_ever_in_git_history(name)

    def _raw_nodes_map(self) -> dict[str, dict[str, Any]]:
        return {n["name"]: _canonical_node_payload(n) for n in self.data["nodes"]}

    def _halt_subtree(self, name: str, halted: list[str], running: set[str],
                      on_halt: Callable[[str], None] | None) -> None:
        for member in self.subtree_names(name):
            if member in running:
                running.discard(member)
                halted.append(member)
                if on_halt is not None:
                    on_halt(member)

    def mark_running(self, name: str, running: bool = True) -> None:
        """Mark an action leaf as currently RUNNING (or completed/halted)."""
        with self._lock:
            if running:
                self._running.add(name)
            else:
                self._running.discard(name)

    @classmethod
    def _condition_uses_chat_scope(cls, cond: Any) -> bool:
        if not isinstance(cond, dict):
            return False
        if cond.get("fact") in ("chat", "chat_place", "chat_kind", "chat_others"):
            return True
        for key in ("all", "any"):
            sub = cond.get(key)
            if isinstance(sub, list) and any(cls._condition_uses_chat_scope(c) for c in sub):
                return True
        if isinstance(cond.get("not"), dict):
            return cls._condition_uses_chat_scope(cond["not"])
        return False

    def _cooldown_scope(self, view: dict, node: dict | None = None) -> str:
        ev = view.get("event")
        if isinstance(ev, dict):
            place = ev.get("place") or ""
            kind = ev.get("kind") or ""
            ev_chat = ev.get("chat") or (view.get("facts") or {}).get("chat")
            if ev_chat:
                return f"{place}:{ev_chat}:{kind}"
            data = ev.get("data")
            if isinstance(data, dict):
                sub = data.get("chat") or data.get("room")
                if sub:
                    return f"{place}:{sub}:{kind}"
            return f"{place}:{kind}"
        act = view.get("action")
        if isinstance(act, dict):
            return f"{act.get('place') or ''}:{act.get('name') or act.get('verb') or ''}"
        # Global situation nodes (like `active_idle`) do not depend on a specific chat, so their
        # cooldown scope is canonical `"global"` regardless of what `facts["chat"]` a caller passed.
        if node is not None and not self._condition_uses_chat_scope(node.get("when")):
            return "global"
        return str((view.get("facts") or {}).get("chat") or "global")

    def clear_cooldown(self, node_name: str, scope_key: str | None = None) -> None:
        """Clear runtime cooldown state for `node_name` (optionally scoped to one key)."""
        with self._lock:
            changed = False
            if scope_key is None:
                for k in [k for k in self._cooldowns if k[0] == node_name]:
                    self._cooldowns.pop(k, None)
                    changed = True
            else:
                if self._cooldowns.pop((node_name, scope_key), None) is not None:
                    changed = True
            if changed:
                self._save_stats()

    def candidate_children(self, parent_name: str, view: dict) -> list[dict[str, Any]]:
        """Return value-bucketed candidate children for `parent_name` under `view`."""
        with self._lock:
            return self._signal_index.candidate_children(parent_name, view)

    @property
    def dispatcher(self) -> ModulatedTreeDispatcher:
        """High-cohesion modulated dispatcher binding `(self, self.dynamics)`."""
        disp = getattr(self, "_dispatcher", None)
        if not isinstance(disp, ModulatedTreeDispatcher) or disp.tree is not self:
            disp = ModulatedTreeDispatcher(self)
            self._dispatcher = disp
        return disp

    def next_flip_time(
        self,
        *,
        now: float | None = None,
        horizon_seconds: float = DEFAULT_FLIP_HORIZON,
        loops: Iterable[Any] | None = None,
        view: dict[str, Any] | None = None,
        for_world_idle: bool = False,
    ) -> float | None:
        """Unified zero-polling flip clock aggregating active cooldown expiries, exact
        joint `(refractory, D_b(t) >= gamma(t), drive_gte)` crossings for modulated wake
        candidates, non-wake threshold/refractory crossings, and selector crossovers."""
        return self.dispatcher.next_flip_time(
            now=now,
            horizon_seconds=horizon_seconds,
            loops=loops,
            view=view,
            for_world_idle=for_world_idle,
        )

    # ── Canonical Standard Behavior Tree Evaluator (Single-Root, Zero Dialects) ──

    def _modulated_child_rank_key(
        self,
        node: dict[str, Any],
        view: dict,
        *,
        ev_kind: str,
        now: float,
        loops: Sequence[Any],
        eval_when: Callable[[dict, dict], bool] | None,
        accept: Callable[[dict], bool] | None,
        running: set[str],
        in_modulated: bool,
        modulated_gamma: float | None,
        call_stack: set[str],
    ) -> tuple[int, int]:
        """Compute `(specificity_rank, absorber_rank)` for a child of a modulated selector.

        Resolves the leaf/path that `node` will actually select for `(view, now)` without side
        effects (honoring ordered first-match, nested modulated ranking, sequence/parallel
        composition, subtree delegation, decorators, and enabled/stage/when/cooldown/refractory/
        gamma/accept gates), and propagates event specificity (`_names_event`) and pure silence-
        absorber status (`_is_silence_absorber`) from that winning path.
        """
        def _rank_key_from_probe(pres: tuple[str, bool, bool, bool, bool]) -> tuple[int, int]:
            outcome, named, is_silence, has_action, blocked_named = pres
            if outcome == "match":
                return (0 if named else 1, 0 if (has_action and is_silence) else 1)
            if outcome == "blocked":
                # Preserve event specificity so temporal/gamma-blocked branches still get tried
                # ahead of generic fallbacks (recording `cooldown_blocked_out`), without ever
                # earning the silence-absorber tier.
                return (0 if blocked_named else 1, 1)
            return (1, 1)

        def _probe(
            cur: dict[str, Any],
            *,
            parent_named: bool,
            cur_in_mod: bool,
            cur_gamma: float | None,
            stack: frozenset[str],
        ) -> tuple[str, bool, bool, bool, bool]:
            cname = cur["name"]
            if not cur.get("enabled", True):
                return ("miss", False, False, False, False)
            if cur.get("invariant") != "hard" and str(cur.get("stage") or "active").strip().lower() in (
                "proposed",
                "shadow",
            ):
                return ("miss", False, False, False, False)

            dec = cur.get("decorator") if isinstance(cur.get("decorator"), dict) else {}
            scope_key = self._cooldown_scope(view, cur)

            def _check_when() -> bool:
                if eval_when is not None:
                    return bool(eval_when(cur, view))
                if self._signal_index.has_drive_gte.get(cname):
                    return holds(cur["when"], {**view, "_dynamics": self.dynamics, "_node": cur})
                return holds(cur["when"], view)

            own_named = bool(ev_kind) and _names_event(cur.get("when"), ev_kind)
            path_named = parent_named or own_named

            if dec.get("cooldown"):
                last_at = self._cooldowns.get((cname, scope_key))
                if last_at is not None and (now - last_at) < float(dec["cooldown"]):
                    if _check_when() and (accept is None or cur.get("do") is None or accept(cur)):
                        return ("blocked", False, False, False, path_named)
                    return ("miss", False, False, False, False)

            if dec.get("refractory") and cur.get("invariant") != "hard":
                if _exact_recovery_drive(self.dynamics, cur, now=now, loops=loops) < REFRACTORY_THRESHOLD - _DRIVE_EPS:
                    if _check_when() and (accept is None or cur.get("do") is None or accept(cur)):
                        return ("blocked", False, False, False, path_named)
                    return ("miss", False, False, False, False)

            if not _check_when():
                if dec.get("inverter") or dec.get("force_success"):
                    return ("match", False, False, False, False)
                return ("miss", False, False, False, False)

            node_do = cur.get("do")
            if cur_in_mod and isinstance(node_do, dict) and "wake" in node_do:
                eff_gamma = self.dispatcher.current_gamma(now) if cur_gamma is None else cur_gamma
                if eff_gamma is not None and not self.dispatcher.allows_modulated_leaf(
                    cur,
                    now=now,
                    loops=loops,
                    gamma=eff_gamma,
                ):
                    if accept is None or accept(cur):
                        return ("blocked", False, False, False, path_named)
                    return ("miss", False, False, False, False)

            def _apply_post(
                outcome: str,
                named: bool,
                silence: bool,
                has_action: bool,
                blocked_named: bool,
            ) -> tuple[str, bool, bool, bool, bool]:
                if dec.get("inverter"):
                    if outcome == "match":
                        return ("miss", False, False, False, False)
                    return ("match", False, False, False, False)
                if dec.get("force_success") and outcome != "match":
                    return ("match", False, False, False, blocked_named)
                return (outcome, named, silence, has_action, blocked_named)

            if dec.get("subtree"):
                target_name = str(dec["subtree"])
                target = self._by_name.get(target_name)
                if target is None or target_name in stack:
                    return _apply_post("miss", False, False, False, False)
                sub_res = _probe(
                    target,
                    parent_named=path_named,
                    cur_in_mod=cur_in_mod,
                    cur_gamma=cur_gamma,
                    stack=stack | {target_name},
                )
                return _apply_post(*sub_res)

            kids = self._children.get(cname, ())
            kind = _infer_kind(cur, has_children=bool(kids))

            if kind == "selector" and kids:
                sub_cands = (
                    list(kids)
                    if eval_when is not None
                    else self._signal_index.candidate_children(cname, view, running=running)
                )
                sub_is_mod = (
                    cur.get("invariant") != "hard"
                    and str(cur.get("selection") or "ordered").strip().lower() == "modulated"
                )
                next_in_mod = cur_in_mod or sub_is_mod
                next_gamma = cur_gamma
                if sub_is_mod:
                    if next_gamma is None:
                        next_gamma = self.dispatcher.current_gamma(now)
                    if sub_cands:
                        sub_ranked, _ = self.dynamics.rank_children(cname, sub_cands, now=now, loops=loops)
                        sub_probes = [
                            _probe(
                                ch,
                                parent_named=False,
                                cur_in_mod=next_in_mod,
                                cur_gamma=next_gamma,
                                stack=stack,
                            )
                            for ch in sub_ranked
                        ]
                        sub_probes.sort(key=_rank_key_from_probe)
                        any_blocked = False
                        blocked_named = False
                        for pres in sub_probes:
                            if pres[0] == "match":
                                return _apply_post(
                                    pres[0],
                                    path_named or pres[1],
                                    pres[2],
                                    pres[3],
                                    pres[4],
                                )
                            if pres[0] == "blocked":
                                any_blocked = True
                                blocked_named = blocked_named or path_named or pres[4]
                        if node_do is not None and (accept is None or accept(cur)):
                            return _apply_post("match", path_named, _is_silence_absorber(node_do), True, False)
                        if any_blocked:
                            return _apply_post("blocked", False, False, False, blocked_named)
                        return _apply_post("miss", False, False, False, False)
                any_blocked = False
                blocked_named = False
                for ch in sub_cands:
                    pres = _probe(
                        ch,
                        parent_named=path_named,
                        cur_in_mod=next_in_mod,
                        cur_gamma=next_gamma,
                        stack=stack,
                    )
                    if pres[0] == "match":
                        return _apply_post(*pres)
                    if pres[0] == "blocked":
                        any_blocked = True
                        blocked_named = blocked_named or pres[4]
                if node_do is not None and (accept is None or accept(cur)):
                    return _apply_post("match", path_named, _is_silence_absorber(node_do), True, False)
                if any_blocked:
                    return _apply_post("blocked", False, False, False, blocked_named)
                return _apply_post("miss", False, False, False, False)

            if kind == "sequence" and kids:
                seq_named = path_named
                seq_has_action = False
                seq_all_silence = True
                for ch in kids:
                    pres = _probe(
                        ch,
                        parent_named=path_named,
                        cur_in_mod=cur_in_mod,
                        cur_gamma=cur_gamma,
                        stack=stack,
                    )
                    if pres[0] != "match":
                        if pres[0] == "blocked":
                            return _apply_post("blocked", False, False, False, seq_named or pres[4])
                        return _apply_post("miss", False, False, False, False)
                    seq_named = seq_named or pres[1]
                    if pres[3]:
                        seq_has_action = True
                        if not pres[2]:
                            seq_all_silence = False
                return _apply_post("match", seq_named, seq_has_action and seq_all_silence, seq_has_action, False)

            if kind == "parallel" and kids:
                policy = str(cur.get("policy") or "collect").lower()
                eval_kids = (
                    self._signal_index.candidate_children(cname, view, running=running)
                    if (policy == "collect" and eval_when is None)
                    else kids
                )
                matched_children: list[tuple[str, bool, bool, bool, bool]] = []
                any_failed = False
                any_blocked = False
                blocked_named = False
                for ch in eval_kids:
                    pres = _probe(
                        ch,
                        parent_named=path_named,
                        cur_in_mod=cur_in_mod,
                        cur_gamma=cur_gamma,
                        stack=stack,
                    )
                    if pres[0] == "match":
                        matched_children.append(pres)
                    else:
                        any_failed = True
                        if pres[0] == "blocked":
                            any_blocked = True
                            blocked_named = blocked_named or pres[4]
                succeeded = (not any_failed and bool(eval_kids)) if policy == "all" else bool(matched_children)
                if not succeeded:
                    if any_blocked:
                        return _apply_post("blocked", False, False, False, path_named or blocked_named)
                    return _apply_post("miss", False, False, False, False)
                par_named = path_named or any(p[1] for p in matched_children)
                par_has_action = any(p[3] for p in matched_children)
                par_silence = par_has_action and all(p[2] for p in matched_children if p[3])
                return _apply_post("match", par_named, par_silence, par_has_action, False)

            if node_do is None:
                parent_node = self._by_name.get(cur.get("parent")) if cur.get("parent") else None
                parent_kind = _infer_kind(parent_node, True) if parent_node else "selector"
                if parent_kind == "sequence" and kind == "leaf":
                    return _apply_post("match", path_named, False, False, False)
                return _apply_post("miss", False, False, False, False)
            if accept is not None and not accept(cur):
                return _apply_post("miss", False, False, False, False)
            return _apply_post("match", path_named, _is_silence_absorber(node_do), True, False)

        return _rank_key_from_probe(
            _probe(
                node,
                parent_named=False,
                cur_in_mod=in_modulated,
                cur_gamma=modulated_gamma,
                stack=frozenset(call_stack),
            )
        )

    def _eval_node(
        self,
        node: dict[str, Any],
        view: dict,
        *,
        executor: Callable[[dict, dict], str] | None = None,
        on_halt: Callable[[str], None] | None = None,
        accept: Callable[[dict], bool] | None = None,
        eval_when: Callable[[dict, dict], bool] | None = None,
        record_use: bool = True,
        taken_out: list[dict[str, Any]],
        contexts_out: list[dict[str, Any]],
        halted_out: list[str],
        lit_out: list[list[str]],
        call_stack: set[str],
        running: set[str],
        cooldown_blocked_out: list[float] | None = None,
        body_frames_out: list[dict[str, Any]] | None = None,
        modulated_scores_out: dict[str, float] | None = None,
        dynamics_dirty_out: list[bool] | None = None,
        in_modulated: bool = False,
        modulated_gamma: float | None = None,
    ) -> str:
        name = node["name"]
        if not node.get("enabled", True):
            self._halt_subtree(name, halted_out, running, on_halt)
            return FAILURE
        if node.get("invariant") != "hard" and str(node.get("stage") or "active").strip().lower() in ("proposed", "shadow"):
            self._halt_subtree(name, halted_out, running, on_halt)
            return FAILURE

        dec = node.get("decorator") if isinstance(node.get("decorator"), dict) else {}
        now = float(view.get("now") if view.get("now") is not None else time.time())
        scope_key = self._cooldown_scope(view, node)

        def _check_when() -> bool:
            if eval_when is not None:
                return bool(eval_when(node, view))
            if self._signal_index.has_drive_gte.get(name):
                return holds(node["when"], {**view, "_dynamics": self.dynamics, "_node": node})
            return holds(node["when"], view)

        # Cooldown decorator gate
        if dec.get("cooldown"):
            last_at = self._cooldowns.get((name, scope_key))
            if last_at is not None and (now - last_at) < float(dec["cooldown"]):
                if cooldown_blocked_out is not None:
                    cond_ok = _check_when()
                    if cond_ok and (accept is None or node.get("do") is None or accept(node)):
                        cooldown_blocked_out.append(last_at + float(dec["cooldown"]))
                return FAILURE

        # Soft refractory gate: fatigue (not a wall clock) decides when the node may act again.
        if dec.get("refractory") and node.get("invariant") != "hard":
            loops_rf = view.get("loops") if isinstance(view.get("loops"), (list, tuple)) else ()
            if _exact_recovery_drive(self.dynamics, node, now=now, loops=loops_rf) < REFRACTORY_THRESHOLD - _DRIVE_EPS:
                if cooldown_blocked_out is not None:
                    cond_ok = _check_when()
                    if cond_ok and (accept is None or node.get("do") is None or accept(node)):
                        t_back = self.dynamics.next_threshold_crossing(
                            node, threshold=REFRACTORY_THRESHOLD, now=now, loops=loops_rf,
                            include_activation=False,
                        )
                        if t_back is not None:
                            cooldown_blocked_out.append(t_back)
                return FAILURE

        # Guard (`when`) condition evaluation
        cond_ok = _check_when()
        if not cond_ok:
            self._halt_subtree(name, halted_out, running, on_halt)
            status = FAILURE
            if dec.get("inverter") or dec.get("force_success"):
                return SUCCESS
            return status

        # Dynamic equilibrium threshold gate `D_b(t) >= gamma(t)` strictly for LLM `wake` leaves
        # inside `modulated` selectors (`nothing`, `body`, `skill`, `stop`, `remind` stay unblocked).
        node_do = node.get("do")
        if in_modulated and isinstance(node_do, dict) and "wake" in node_do:
            eff_gamma = self.dispatcher.current_gamma(now) if modulated_gamma is None else modulated_gamma
            if eff_gamma is not None:
                loops_mod = view.get("loops") if isinstance(view.get("loops"), (list, tuple)) else ()
                if not self.dispatcher.allows_modulated_leaf(
                    node,
                    now=now,
                    loops=loops_mod,
                    gamma=eff_gamma,
                ):
                    if cooldown_blocked_out is not None and (accept is None or accept(node)):
                        t_ready = self.dispatcher.next_node_ready_time(
                            node,
                            now=now,
                            loops=loops_mod,
                        )
                        if t_ready is not None:
                            cooldown_blocked_out.append(t_ready)
                    self._halt_subtree(name, halted_out, running, on_halt)
                    return FAILURE

        # Subtree decorator delegation
        if dec.get("subtree"):
            target_name = str(dec["subtree"])
            target = self._by_name.get(target_name)
            if target is None or target_name in call_stack:
                return FAILURE
            call_stack.add(target_name)
            try:
                status = self._eval_node(
                    target, view, executor=executor, on_halt=on_halt, accept=accept,
                    eval_when=eval_when, record_use=record_use, taken_out=taken_out,
                    contexts_out=contexts_out, halted_out=halted_out, lit_out=lit_out,
                    call_stack=call_stack, running=running, cooldown_blocked_out=cooldown_blocked_out,
                    body_frames_out=body_frames_out, modulated_scores_out=modulated_scores_out,
                    dynamics_dirty_out=dynamics_dirty_out,
                    in_modulated=in_modulated, modulated_gamma=modulated_gamma,
                )
            finally:
                call_stack.discard(target_name)
            return self._apply_post_decorators(name, status, dec, now, scope_key, record_cooldown=record_use)

        kids = self._children.get(name, ())
        kind = _infer_kind(node, has_children=bool(kids))
        max_attempts = int(dec.get("retry") or 1)
        status = FAILURE

        for _attempt in range(max_attempts):
            if kind == "parallel" and kids:
                policy = str(node.get("policy") or "collect").lower()
                eval_kids = (
                    self._signal_index.candidate_children(name, view, running=running)
                    if (policy == "collect" and eval_when is None)
                    else kids
                )
                child_statuses: list[str] = []
                for ch in eval_kids:
                    st = self._eval_node(
                        ch, view, executor=executor, on_halt=on_halt, accept=accept,
                        eval_when=eval_when, record_use=record_use, taken_out=taken_out,
                        contexts_out=contexts_out, halted_out=halted_out, lit_out=lit_out,
                        call_stack=call_stack, running=running, cooldown_blocked_out=cooldown_blocked_out,
                        body_frames_out=body_frames_out, modulated_scores_out=modulated_scores_out,
                        dynamics_dirty_out=dynamics_dirty_out,
                        in_modulated=in_modulated, modulated_gamma=modulated_gamma,
                    )
                    child_statuses.append(st)
                if policy == "all":
                    if FAILURE in child_statuses:
                        status = FAILURE
                    elif RUNNING in child_statuses:
                        status = RUNNING
                    else:
                        status = SUCCESS
                elif policy == "any":
                    if SUCCESS in child_statuses:
                        status = SUCCESS
                    elif RUNNING in child_statuses:
                        status = RUNNING
                    else:
                        status = FAILURE
                else:  # "collect": non-short-circuiting simultaneous evaluation
                    if RUNNING in child_statuses:
                        status = RUNNING
                    elif SUCCESS in child_statuses:
                        status = SUCCESS
                    else:
                        status = FAILURE
            elif kind == "sequence" and kids:
                status = SUCCESS
                for idx, ch in enumerate(kids):
                    st = self._eval_node(
                        ch, view, executor=executor, on_halt=on_halt, accept=accept,
                        eval_when=eval_when, record_use=record_use, taken_out=taken_out,
                        contexts_out=contexts_out, halted_out=halted_out, lit_out=lit_out,
                        call_stack=call_stack, running=running, cooldown_blocked_out=cooldown_blocked_out,
                        body_frames_out=body_frames_out, modulated_scores_out=modulated_scores_out,
                        dynamics_dirty_out=dynamics_dirty_out,
                        in_modulated=in_modulated, modulated_gamma=modulated_gamma,
                    )
                    if st != SUCCESS:
                        for rest in kids[idx + 1:]:
                            self._halt_subtree(rest["name"], halted_out, running, on_halt)
                        status = st
                        break
            elif kind == "selector" and kids:
                status = FAILURE
                cand_kids = (
                    list(kids)
                    if eval_when is not None
                    else self._signal_index.candidate_children(name, view, running=running)
                )
                is_modulated = (
                    node.get("invariant") != "hard"
                    and str(node.get("selection") or "ordered").strip().lower() == "modulated"
                )
                child_in_mod = in_modulated or is_modulated
                child_gamma = modulated_gamma
                if is_modulated:
                    if child_gamma is None:
                        child_gamma = self.dispatcher.current_gamma(now)
                    if cand_kids:
                        loops = view.get("loops") if isinstance(view.get("loops"), (list, tuple)) else ()
                        ranked, scores = self.dynamics.rank_children(name, cand_kids, now=now, loops=loops)
                        # Conflict resolution: specificity first (a branch written for this very event
                        # outranks one that accepts any moment), then silence absorbers (`nothing`: a
                        # learned "this is noise" judgement filters before anything acts on it), then
                        # drive. A `body` posture (rest) is an alternative way to spend the moment and
                        # competes with wakes on drive, so rest and exploration still rotate.
                        ev = view.get("event") if isinstance(view.get("event"), dict) else None
                        ev_kind = str(ev.get("kind") or "") if ev else ""
                        ranked = sorted(
                            ranked,
                            key=lambda c: self._modulated_child_rank_key(
                                c,
                                view,
                                ev_kind=ev_kind,
                                now=now,
                                loops=loops,
                                eval_when=eval_when,
                                accept=accept,
                                running=running,
                                in_modulated=child_in_mod,
                                modulated_gamma=child_gamma,
                                call_stack=call_stack,
                            ),
                        )
                        cand_kids = ranked
                        if modulated_scores_out is not None:
                            modulated_scores_out.update(scores)
                for idx, ch in enumerate(cand_kids):
                    st = self._eval_node(
                        ch, view, executor=executor, on_halt=on_halt, accept=accept,
                        eval_when=eval_when, record_use=record_use, taken_out=taken_out,
                        contexts_out=contexts_out, halted_out=halted_out, lit_out=lit_out,
                        call_stack=call_stack, running=running, cooldown_blocked_out=cooldown_blocked_out,
                        body_frames_out=body_frames_out, modulated_scores_out=modulated_scores_out,
                        dynamics_dirty_out=dynamics_dirty_out,
                        in_modulated=child_in_mod, modulated_gamma=child_gamma,
                    )
                    if st in (SUCCESS, RUNNING):
                        if is_modulated and record_use:
                            self.dynamics.set_incumbent(name, ch["name"], now=now, persist=False)
                            if dynamics_dirty_out is not None:
                                dynamics_dirty_out.append(True)
                        for rest in cand_kids[idx + 1:]:
                            self._halt_subtree(rest["name"], halted_out, running, on_halt)
                        status = st
                        break
                if status == FAILURE and node.get("do") is not None:
                    status = self._exec_leaf(
                        node, view, executor=executor, accept=accept, record_use=record_use,
                        taken_out=taken_out, contexts_out=contexts_out, lit_out=lit_out, running=running,
                        body_frames_out=body_frames_out, dynamics_dirty_out=dynamics_dirty_out,
                    )
            else:
                if node.get("do") is None:
                    # Pure condition leaf inside a Sequence succeeds; an empty composite fails cleanly.
                    parent_node = self._by_name.get(node.get("parent")) if node.get("parent") else None
                    parent_kind = _infer_kind(parent_node, True) if parent_node else "selector"
                    status = SUCCESS if (parent_kind == "sequence" and kind == "leaf") else FAILURE
                else:
                    status = self._exec_leaf(
                        node, view, executor=executor, accept=accept, record_use=record_use,
                        taken_out=taken_out, contexts_out=contexts_out, lit_out=lit_out, running=running,
                        body_frames_out=body_frames_out, dynamics_dirty_out=dynamics_dirty_out,
                    )

            if status != FAILURE:
                break

        return self._apply_post_decorators(name, status, dec, now, scope_key, record_cooldown=record_use)

    def _apply_post_decorators(
        self,
        name: str,
        status: str,
        dec: dict,
        now: float,
        scope_key: str,
        *,
        record_cooldown: bool = True,
    ) -> str:
        if record_cooldown and status in (SUCCESS, RUNNING) and dec.get("cooldown"):
            self._cooldowns[(name, scope_key)] = now
        if dec.get("inverter"):
            if status == SUCCESS:
                status = FAILURE
            elif status == FAILURE:
                status = SUCCESS
        if dec.get("force_success") and status == FAILURE:
            status = SUCCESS
        return status

    def _exec_leaf(
        self,
        node: dict[str, Any],
        view: dict,
        *,
        executor: Callable[[dict, dict], str] | None,
        accept: Callable[[dict], bool] | None,
        record_use: bool,
        taken_out: list[dict[str, Any]],
        contexts_out: list[dict[str, Any]],
        lit_out: list[list[str]],
        running: set[str],
        body_frames_out: list[dict[str, Any]] | None = None,
        dynamics_dirty_out: list[bool] | None = None,
    ) -> str:
        if accept is not None and not accept(node):
            return FAILURE
        answer = node.get("do")
        if answer is None:
            return FAILURE
        path = self.path_of(node["name"])
        now = float(view.get("now") if view.get("now") is not None else time.time())
        if "inject" in answer:
            inj = deepcopy(answer["inject"])
            contexts_out.append({
                "node": node["name"],
                "path": path,
                "about": node.get("about"),
                **inj,
            })
            lit_out.append(path)
            if record_use:
                st = self._node_stats(node["name"])
                st["uses"] = int(st.get("uses") or 0) + 1
                st["last"] = now
                node["uses"] = st["uses"]
                node["last"] = now
            return SUCCESS

        status = executor(node, view) if executor is not None else SUCCESS
        if status not in STATUSES:
            status = SUCCESS if status else FAILURE
        if status == RUNNING:
            running.add(node["name"])
        else:
            running.discard(node["name"])
        if status in (SUCCESS, RUNNING):
            if record_use:
                st = self._node_stats(node["name"])
                st["uses"] = int(st.get("uses") or 0) + 1
                st["last"] = now
                node["uses"] = st["uses"]
                node["last"] = now
                self.lit = list(path)
                if node.get("invariant") != "hard":
                    self.dynamics.record_activation(
                        node["name"], now=now, refractory=_refractory_of(node), persist=False,
                    )
                    if dynamics_dirty_out is not None:
                        dynamics_dirty_out.append(True)
            if "body" in answer and body_frames_out is not None:
                body_frames_out.append({
                    "node": node["name"],
                    "path": path,
                    "at": now,
                    **deepcopy(answer["body"]),
                })
            taken_out.append({
                "node": node["name"],
                "answer": deepcopy(answer),
                "path": path,
                "matched_conditions": self.matched_conditions_on_path(path, view),
                "about": node.get("about"),
                "rank": self._rank(node["name"]),
                "status": status,
            })
            lit_out.append(path)
        return status

    def tick(
        self,
        view: dict,
        *,
        root_name: str | None = None,
        executor: Callable[[dict, dict], str] | None = None,
        on_halt: Callable[[str], None] | None = None,
        accept: Callable[[dict], bool] | None = None,
        eval_when: Callable[[dict, dict], bool] | None = None,
        record_use: bool = True,
        _skip_reload: bool = False,
    ) -> TickResult:
        """One universal canonical Standard Behavior Tree tick from `root` (or `root_name`).

        Zero custom traversal dialects: `root` (`Parallel[collect]`) runs `safety`, context
        `inject` subtrees, and `dispatch` (`Selector`) under pure textbook BT semantics.
        Telemetry writes go strictly to `tree-stats.json` and `tree-dynamics.json`, keeping
        `<identity>/tree` Git clean.
        """
        if not _skip_reload:
            self.reload_if_changed()
        with self._lock:
            res = TickResult()
            target_name = root_name or self._manifest.get("root", "root")
            root = self._by_name.get(target_name)
            if root is None:
                return res
            now = float(view.get("now") if view.get("now") is not None else time.time())
            # Fixed same-timestamp invariant: read pre-jump `gamma(t-)` via `equilibrium_state(now)`
            # BEFORE evaluating BT competition, and settle `record_wake(now, ...)` LAST.
            pre_tick_gamma = self.dispatcher.current_gamma(now) if record_use else None
            cooldown_blocked: list[float] = []
            body_frames: list[dict[str, Any]] = []
            dynamics_dirty: list[bool] = []
            res.status = self._eval_node(
                root,
                view,
                executor=executor,
                on_halt=on_halt,
                accept=accept,
                eval_when=eval_when,
                record_use=record_use,
                taken_out=res.taken,
                contexts_out=res.contexts,
                halted_out=res.halted,
                lit_out=res.lit_paths,
                call_stack=set(),
                running=self._running if record_use else self._running.copy(),
                cooldown_blocked_out=cooldown_blocked,
                body_frames_out=body_frames,
                modulated_scores_out=res.modulated_scores,
                dynamics_dirty_out=dynamics_dirty,
                modulated_gamma=pre_tick_gamma,
            )
            if cooldown_blocked:
                res.next_cooldown_at = min(cooldown_blocked)
            if body_frames:
                res.body_frame = body_frames[-1]
            if record_use and (res.taken or res.contexts):
                self._save_stats()
            if record_use:
                in_mem = bool(getattr(self, "_in_memory", False))
                ev_obj = view.get("event") if isinstance(view.get("event"), dict) else None
                recorded = self.dispatcher.record_dispatch_outcome(
                    res.taken,
                    now=now,
                    event=ev_obj,
                    persist_wake=not in_mem,
                    persist_non_wake=bool(dynamics_dirty) and not in_mem,
                )
                if recorded is None and dynamics_dirty and not in_mem:
                    self.dynamics.persist(now=now)
            return res

    def assemble_context(
        self,
        view: dict,
        *,
        record_use: bool = False,
        exclude_nodes: set[str] | frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """Run one zero-LLM canonical tick from `root` collecting all active `inject` leaves
        (across Parallel, Selector, and Sequence subtrees) into deduplicated working context.
        When `exclude_nodes` is provided, the full tree still evaluates cleanly (preserving
        Selector override semantics), while already-injected leaves are skipped from output
        and usage recording."""
        res = self.tick(
            view,
            accept=lambda n: isinstance(n.get("do"), dict) and "inject" in n["do"],
            record_use=False,
        )
        excluded = set(exclude_nodes or ())
        providers: list[str] = []
        texts: list[str] = []
        memories: list[str] = []
        skills: list[str] = []
        matched_nodes: list[str] = []
        all_matched_nodes: list[str] = []
        applied_items: list[dict[str, Any]] = []
        seen_prov: set[str] = set()
        seen_text: set[str] = set()
        seen_mem: set[str] = set()
        seen_skill: set[str] = set()
        memory_sources: dict[str, list[str]] = {}
        now = float(view.get("now") if view.get("now") is not None else time.time())
        recorded_any = False
        for item in res.contexts:
            nname = item["node"]
            all_matched_nodes.append(nname)
            if nname in excluded:
                continue
            matched_nodes.append(nname)
            applied_items.append(item)
            if record_use:
                with self._lock:
                    st = self._node_stats(nname)
                    st["uses"] = int(st.get("uses") or 0) + 1
                    st["last"] = now
                    node_obj = self._by_name.get(nname)
                    if node_obj is not None:
                        node_obj["uses"] = st["uses"]
                        node_obj["last"] = now
                    recorded_any = True
            for p in item.get("providers") or ():
                if p not in seen_prov:
                    seen_prov.add(p)
                    providers.append(p)
            t = str(item.get("text") or "").strip()
            if t and t not in seen_text:
                seen_text.add(t)
                texts.append(t)
            for m in item.get("memory") or ():
                if m not in seen_mem:
                    seen_mem.add(m)
                    memories.append(m)
                srcs = memory_sources.setdefault(m, [])
                if nname not in srcs:
                    srcs.append(nname)
            for s in item.get("skills") or ():
                if s not in seen_skill:
                    seen_skill.add(s)
                    skills.append(s)
        if recorded_any:
            with self._lock:
                self._save_stats()
        return {
            "providers": providers,
            "texts": texts,
            "memory": memories,
            "memory_sources": memory_sources,
            "skills": skills,
            "nodes": matched_nodes,
            "all_nodes": all_matched_nodes,
            "items": applied_items,
        }

    @staticmethod
    def _summarize_when(when: Any) -> str:
        """Compact human-readable summary of a Behavior Tree `when` condition (SSOT for provenance)."""
        if not isinstance(when, dict) or not when:
            return "always"
        if when.get("always"):
            return "always"
        if "action" in when:
            act = when["action"]
            if isinstance(act, list):
                return f"action in [{', '.join(str(x) for x in act)}]"
            return f"action={act}"
        if "event" in when:
            ev = str(when["event"])
            if when.get("place"):
                return f"event={ev} @ {when['place']}"
            return f"event={ev}"
        if "fact" in when:
            fact = str(when["fact"])
            for op in ("is", "in", "gte", "lte", "above", "below", "has"):
                if op in when:
                    return f"{fact} {op} {when[op]}"
            return fact
        if "not" in when:
            return f"not ({Tree._summarize_when(when['not'])})"
        if "all" in when and isinstance(when["all"], list):
            parts = [Tree._summarize_when(c) for c in when["all"] if isinstance(c, dict)]
            return " & ".join(parts) if parts else "always"
        if "any" in when and isinstance(when["any"], list):
            parts = [Tree._summarize_when(c) for c in when["any"] if isinstance(c, dict)]
            return " | ".join(parts) if parts else "always"
        return json.dumps(when, ensure_ascii=False)[:120]

    def memory_mount_index(self) -> dict[str, list[dict[str, Any]]]:
        """Reverse index `{memory_key: [{node, enabled, when, about}, ...]}` across the entire
        Behavior Tree (SSOT shared by `life__recall` and the App Memory UI)."""
        index: dict[str, list[dict[str, Any]]] = {}
        with self._lock:
            nodes = list(self._by_name.values())
            by_name = dict(self._by_name)
        for node in nodes:
            do = node.get("do")
            if not isinstance(do, dict):
                continue
            inj = do.get("inject")
            if not isinstance(inj, dict):
                continue
            mem_keys = inj.get("memory")
            if not isinstance(mem_keys, list) or not mem_keys:
                continue
            name = str(node.get("name") or "")
            # Combine own `when` with nearest ancestor guards so provenance shows full mount condition.
            guards: list[str] = []
            cur = node
            seen_anc: set[str] = set()
            while cur is not None and str(cur.get("name") or "") not in seen_anc:
                cname = str(cur.get("name") or "")
                seen_anc.add(cname)
                w = cur.get("when")
                if isinstance(w, dict) and w and not w.get("always"):
                    guards.append(self._summarize_when(w))
                pname = cur.get("parent")
                cur = by_name.get(pname) if pname else None
            guards.reverse()
            when_summary = " & ".join(guards) if guards else "always"
            ref = {
                "node": name,
                "enabled": bool(node.get("enabled", True)),
                "when": when_summary[:160],
                "about": str(node.get("about") or "")[:160],
            }
            for key in mem_keys:
                k = str(key or "").strip()
                if not k:
                    continue
                bucket = index.setdefault(k, [])
                if not any(item["node"] == name for item in bucket):
                    bucket.append({**ref, "address": k})
        return index

    @staticmethod
    def _is_effectively_enabled_in_map(name: str, by_name: dict[str, dict[str, Any]]) -> bool:
        """True iff `name` and every ancestor up to `root` are enabled."""
        cur = by_name.get(name)
        seen: set[str] = set()
        while cur is not None:
            cname = str(cur.get("name") or "")
            if not cname or cname in seen:
                break
            seen.add(cname)
            if not bool(cur.get("enabled", True)):
                return False
            pname = cur.get("parent")
            cur = by_name.get(pname) if pname else None
        return bool(seen)

    def enabled_memory_refs(self) -> dict[str, list[str]]:
        """Map `{mem_ref: sorted_enabled_node_names}` for all effectively enabled BT nodes
        mounting `do.inject.memory` (respects disabled ancestor composites)."""
        out: dict[str, list[str]] = {}
        with self._lock:
            by_name = dict(self._by_name)
        for name, node in by_name.items():
            if not self._is_effectively_enabled_in_map(name, by_name):
                continue
            do = node.get("do")
            if not isinstance(do, dict):
                continue
            inj = do.get("inject")
            if not isinstance(inj, dict):
                continue
            mem_keys = inj.get("memory")
            if not isinstance(mem_keys, list) or not mem_keys:
                continue
            for key in mem_keys:
                k = str(key or "").strip()
                if not k:
                    continue
                bucket = out.setdefault(k, [])
                if name not in bucket:
                    bucket.append(name)
        return {k: sorted(v) for k, v in sorted(out.items())}

    def memory_inject_nodes(self) -> list[dict[str, Any]]:
        """Snapshot of all effectively enabled BT nodes declaring `do.inject.memory`,
        with their telemetry `uses` count (SSOT for `tree_memory_ledger`)."""
        rows: list[dict[str, Any]] = []
        with self._lock:
            by_name = dict(self._by_name)
            stats_copy = {k: dict(v) for k, v in (self._stats or {}).items() if isinstance(v, dict)}
        for name in sorted(by_name):
            node = by_name[name]
            if not self._is_effectively_enabled_in_map(name, by_name):
                continue
            do = node.get("do")
            if not isinstance(do, dict):
                continue
            inj = do.get("inject")
            if not isinstance(inj, dict):
                continue
            mem_keys = [str(k or "").strip() for k in (inj.get("memory") or ()) if str(k or "").strip()]
            if not mem_keys:
                continue
            st = stats_copy.get(name) or {}
            uses = max(int(node.get("uses") or 0), int(st.get("uses") or 0))
            rows.append({
                "name": name,
                "parent": node.get("parent"),
                "invariant": str(node.get("invariant") or "soft"),
                "origin": dict(node.get("origin") or {}) if isinstance(node.get("origin"), dict) else {},
                "about": str(node.get("about") or "")[:160],
                "when": self._summarize_when(node.get("when"))[:120],
                "memory": mem_keys,
                "uses": uses,
                "last": node.get("last") or st.get("last"),
            })
        return rows

    def sibling_inject_nodes(
        self,
        parent_name: str,
        *,
        exclude: set[str] | frozenset[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Direct sibling nodes under `parent_name` (excluding `exclude`) that inject memory."""
        if not parent_name:
            return []
        excl = set(exclude or ())
        out: list[dict[str, Any]] = []
        with self._lock:
            kids = list(self._children.get(parent_name, ()))
        for sib in kids:
            sname = str(sib.get("name") or "")
            if not sname or sname in excl:
                continue
            do = sib.get("do")
            if not isinstance(do, dict):
                continue
            inj = do.get("inject")
            if not isinstance(inj, dict):
                continue
            mem_keys = [str(k or "").strip() for k in (inj.get("memory") or ()) if str(k or "").strip()]
            if not mem_keys:
                continue
            out.append({
                "node": sname,
                "parent": parent_name,
                "enabled": bool(sib.get("enabled", True)),
                "when": self._summarize_when(sib.get("when"))[:100],
                "memory": mem_keys,
                "about": str(sib.get("about") or "")[:120],
            })
        return out

    def _check_inject_memory_ambiguity(self, do: dict | None, *, private: bool = True) -> None:
        """Reject mounting an ambiguous bare `key` in `do.inject.memory` when >1 active memory
        entries exist across different `(scope, place/chat)` targets (and no canonical prefix
        disambiguates it), listing the candidate canonical addresses."""
        if not isinstance(do, dict) or not isinstance(do.get("inject"), dict):
            return
        mem_refs = do["inject"].get("memory")
        if not isinstance(mem_refs, list) or not mem_refs:
            return
        if self.identity is None or not hasattr(self.identity, "_all_entries"):
            return
        from harness_agent.memory.state import (
            _entry_has_sealed_payload,
            canonical_address_for_row,
            parse_memory_address,
        )

        use_idx = hasattr(self.identity, "memory_index_entries_for_key")
        active = None if use_idx else self.identity._all_entries(archived=False)
        for raw_ref in mem_refs:
            ref = str(raw_ref or "").strip()
            if not ref:
                continue
            ref_scope, _, _, ref_key = parse_memory_address(ref)
            if ref_scope is not None:
                continue
            cands = (
                self.identity.memory_index_entries_for_key(ref_key, include_archive=False)
                if use_idx
                else [r for r in (active or ()) if str(r.get("key") or "") == ref_key]
            )
            matches = [
                r for r in cands
                if private or not _entry_has_sealed_payload(r)
            ]
            addrs = sorted({canonical_address_for_row(r) for r in matches})
            if len(addrs) > 1:
                raise ValueError(
                    f"ambiguous bare memory key {ref!r} matches multiple active entries ({', '.join(addrs)}); "
                    "use an explicit canonical address (e.g. scoped:<key>, global:<key>, project:<place>:<key>, chat:<chat>:<key>)"
                )

    def rewrite_memory_refs(
        self,
        old_addresses: set[str] | list[str] | tuple[str, ...],
        new_address: str,
    ) -> list[dict[str, Any]]:
        """Atomically rewrite any Behavior Tree `do.inject.memory` prefixed pointers matching
        `old_addresses` to `new_address` in a single Git commit. Returns the list of rewritten
        nodes `[{node, enabled, old_address, new_address}]`."""
        old_set = {str(a).strip() for a in (old_addresses or ()) if str(a).strip()}
        target_addr = str(new_address or "").strip()
        if not old_set or not target_addr or target_addr in old_set:
            return []
        rewritten: list[dict[str, Any]] = []
        with self._mutation_lock(sync_disk=True):
            proposed = self._raw_nodes_map()
            changed_names: set[str] = set()
            for nname, node in list(proposed.items()):
                if node.get("invariant") == "hard":
                    continue
                do = node.get("do")
                if not isinstance(do, dict):
                    continue
                inj = do.get("inject")
                if not isinstance(inj, dict):
                    continue
                mem_list = inj.get("memory")
                if not isinstance(mem_list, list) or not mem_list:
                    continue
                new_mem: list[str] = []
                node_changed = False
                for entry in mem_list:
                    s = str(entry or "").strip()
                    if s in old_set:
                        if target_addr not in new_mem:
                            new_mem.append(target_addr)
                        rewritten.append({
                            "node": nname,
                            "enabled": bool(node.get("enabled", True)),
                            "from_address": s,
                            "to_address": target_addr,
                            "old_address": s,
                            "new_address": target_addr,
                        })
                        node_changed = True
                    elif s and s not in new_mem:
                        new_mem.append(s)
                if node_changed:
                    updated = _canonical_node_payload(node)
                    updated_inj = dict(updated["do"]["inject"])
                    updated_inj["memory"] = new_mem
                    updated["do"] = {**updated["do"], "inject": updated_inj}
                    proposed[nname] = updated
                    changed_names.add(nname)
            if not changed_names:
                return []
            self._validate_loaded_nodes(proposed)
            self._commit_nodes(
                f"rewrite memory pointers to {target_addr} ({', '.join(sorted(changed_names))})",
                changed=[proposed[n] for n in sorted(changed_names)],
                author="agent",
            )
            self._reload_from_disk()
        return rewritten

    def behaviors_for_place(self, place_id: str) -> list[str]:
        """Return sorted learned behavior names that have active `inject` branches scoped to
        `chat_place == place_id` (used to surface concise place-specific trigger hints)."""
        pid = str(place_id or "").strip()
        if not pid:
            return []

        def _collect_clauses(when: Any, actions_out: set[str], places_out: set[str]) -> None:
            if not isinstance(when, dict):
                return
            if "action" in when:
                act = when["action"]
                if isinstance(act, str) and act.strip():
                    actions_out.add(act.strip())
                elif isinstance(act, list):
                    for item in act:
                        if isinstance(item, str) and item.strip():
                            actions_out.add(item.strip())
            if when.get("fact") == "chat_place":
                if "is" in when and isinstance(when["is"], str):
                    places_out.add(when["is"].strip())
                if "in" in when and isinstance(when["in"], list):
                    for item in when["in"]:
                        if isinstance(item, str):
                            places_out.add(item.strip())
            if when.get("place") and isinstance(when["place"], str):
                places_out.add(when["place"].strip())
            for branch_key in ("all", "any"):
                sub = when.get(branch_key)
                if isinstance(sub, list):
                    for child in sub:
                        _collect_clauses(child, actions_out, places_out)

        found: set[str] = set()
        with self._lock:
            nodes = list(self._by_name.values())
            by_name = dict(self._by_name)
        for node in nodes:
            if not node.get("enabled", True):
                continue
            do = node.get("do")
            if not isinstance(do, dict) or "inject" not in do:
                continue
            actions: set[str] = set()
            places: set[str] = set()
            cur = node
            seen_anc: set[str] = set()
            disabled_anc = False
            while cur is not None and str(cur.get("name") or "") not in seen_anc:
                cname = str(cur.get("name") or "")
                seen_anc.add(cname)
                if not cur.get("enabled", True):
                    disabled_anc = True
                    break
                _collect_clauses(cur.get("when"), actions, places)
                pname = cur.get("parent")
                cur = by_name.get(pname) if pname else None
            if not disabled_anc and pid in places and actions:
                found.update(actions)
        return sorted(found)

    def judge_tick(
        self,
        view: dict,
        *,
        exclude_nodes: set[str] | frozenset[str] | None = None,
        eval_when: Callable[[dict, dict], bool] | None = None,
        record_use: bool = True,
    ) -> TickResult:
        """Evaluate event/outcome-driven control leaves via canonical `tick(root)`.
        Returns the full `TickResult` so multi-step `Sequence` subtrees execute in order and
        `Selector` fallbacks can advance cleanly when a prior skill leaf fails at runtime.

        A leaf qualifies when it or any ancestor composite along `path_of(leaf)` is genuinely
        event/outcome-driven for `view`, so composite subtrees that factor out an `event` or
        `outcome` guard dispatch their pure-fact and fallback children without falling through
        to lower-priority catchers, while hybrid `any(event, facts)` ancestors/leaves still
        never steal unrelated events."""
        no_event = {**view, "event": None}
        excluded = set(exclude_nodes or ())

        def _node_matches_event_drive(node: dict[str, Any]) -> bool:
            when = node.get("when")
            if not isinstance(when, dict) or is_situation(when):
                return False
            if eval_when is None:
                return _matches_event_or_outcome(when, view) or not holds(when, no_event)
            cond_eval = lambda c, v, _n=node: eval_when({**_n, "when": c}, v)
            return _matches_event_or_outcome(when, view, cond_eval=cond_eval) or not eval_when(node, no_event)

        def accept_fn(n: dict[str, Any]) -> bool:
            name = str(n.get("name") or "")
            if name in excluded:
                return False
            if isinstance(n.get("do"), dict) and ("inject" in n["do"] or "block_stop" in n["do"]):
                return False
            if _node_matches_event_drive(n):
                return True
            for anc_name in reversed(self.path_of(name)[:-1]):
                anc = self._by_name.get(anc_name)
                if anc is not None and _node_matches_event_drive(anc):
                    return True
            return False

        eff_record_use = record_use
        if eff_record_use and excluded:
            with self._lock:
                pending = getattr(self, "_pending_skill_dispatches", None)
                if isinstance(pending, dict):
                    unfailed = pending.get(id(view))
                    if unfailed and (excluded & unfailed):
                        eff_record_use = False

        res = self.tick(
            view,
            accept=accept_fn,
            eval_when=eval_when,
            record_use=eff_record_use,
        )
        if eff_record_use and res.taken:
            skill_nodes = {
                str(t.get("node") or "")
                for t in res.taken
                if isinstance(t, dict) and "skill" in (t.get("answer") or {}) and t.get("node")
            }
            if skill_nodes:
                with self._lock:
                    pending = getattr(self, "_pending_skill_dispatches", None)
                    if not isinstance(pending, dict):
                        pending = {}
                        self._pending_skill_dispatches = pending
                    while len(pending) >= 16:
                        pending.pop(next(iter(pending)))
                    pending[id(view)] = skill_nodes
        return res

    def judge(
        self,
        view: dict,
        *,
        eval_when: Callable[[dict, dict], bool] | None = None,
        record_use: bool = True,
    ) -> dict[str, Any] | None:
        """Select the highest-priority event/outcome-driven control leaf via canonical `tick(root)`.
        Pure-fact situation leaves never steal unrelated events, while hybrid (event | situation)
        leaves still match when their explicit event arrives."""
        return self.judge_tick(view, eval_when=eval_when, record_use=record_use).primary

    def judge_situations(self, view: dict, held: set) -> list[dict[str, Any]]:
        """Rising-edge evaluation of state/situation control leaves via the single canonical
        `tick(root, B)` evaluator (zero custom traversal dialects)."""
        self.reload_if_changed()
        with self._lock:
            sit_view = {**view, "event": None}
            now = float(sit_view.get("now") if sit_view.get("now") is not None else time.time())
            res = self.tick(
                sit_view,
                accept=lambda n: not (isinstance(n.get("do"), dict) and ("inject" in n["do"] or "block_stop" in n["do"])),
                record_use=False,
                _skip_reload=True,
            )
            active = list(res.taken)
            active_names = {item["node"] for item in active}
            newly = [item for item in active if item["node"] not in held]
            held.clear()
            held.update(active_names)
            dynamics_dirty = False
            for item in newly:
                nname = item["node"]
                node = self._by_name.get(nname)
                if node is not None:
                    for anc_name in item.get("path") or (nname,):
                        anc = self._by_name.get(anc_name)
                        if anc is None:
                            continue
                        dec = anc.get("decorator") if isinstance(anc.get("decorator"), dict) else {}
                        if dec.get("cooldown"):
                            anc_scope = self._cooldown_scope(sit_view, anc)
                            self._cooldowns[(anc_name, anc_scope)] = now
                    st = self._node_stats(nname)
                    st["uses"] = int(st.get("uses") or 0) + 1
                    st["last"] = now
                    node["uses"] = st["uses"]
                    node["last"] = now
                    if node.get("invariant") != "hard":
                        self.dynamics.record_activation(
                            nname, now=now, refractory=_refractory_of(node), persist=False,
                        )
                        dynamics_dirty = True
                self.lit = list(item["path"])
            if newly:
                self._save_stats()
                in_mem = bool(getattr(self, "_in_memory", False))
                recorded = self.dispatcher.record_dispatch_outcome(
                    newly,
                    now=now,
                    persist_wake=not in_mem,
                    persist_non_wake=bool(dynamics_dirty) and not in_mem,
                )
                if recorded is None and dynamics_dirty and not in_mem:
                    self.dynamics.persist(now=now)
            return newly

    def judge_situation(self, view: dict, held: set) -> dict[str, Any] | None:
        fired = self.judge_situations(view, held)
        return fired[0] if fired else None

    def _rank(self, name: str) -> list[int]:
        ranks: list[int] = []
        cur = self._by_name.get(name)
        seen: set[str] = set()
        while cur is not None and cur["name"] not in seen:
            seen.add(cur["name"])
            sibs = self._children.get(cur.get("parent"), ())
            try:
                ranks.insert(0, [s["name"] for s in sibs].index(cur["name"]))
            except ValueError:
                break
            parent = cur.get("parent")
            cur = self._by_name.get(parent) if parent is not None else None
        return ranks

    # ── Externalized Telemetry & Auto-Demotion ──

    def counted(self, name: str, done: bool, *, force_demote: bool = False) -> bool:
        """Record execution outcome in `tree-stats.json`; auto-demote failing non-seed soft nodes
        (`_keeps_failing`, or immediately when `force_demote=True`) via an explicit Git commit."""
        should_demote = False
        with self._lock:
            if not done:
                pending = getattr(self, "_pending_skill_dispatches", None)
                if isinstance(pending, dict):
                    for sset in pending.values():
                        sset.discard(name)
            node = self.node(name)
            if node is None:
                return False
            st = self._node_stats(name)
            if done:
                st["done"] = int(st.get("done") or 0) + 1
            else:
                st["failed"] = int(st.get("failed") or 0) + 1
            st["recent"] = [*(st.get("recent") or ()), int(bool(done))][-RECENT_OUTCOMES:]
            node["done"] = st["done"]
            node["failed"] = st["failed"]

            is_owner = (node.get("origin") or {}).get("by") == "owner"
            if (
                node.get("invariant") == "soft"
                and name not in SEED_NODE_NAMES
                and not is_owner
                and node.get("enabled", True)
                and (force_demote or self._keeps_failing(name))
            ):
                should_demote = True
            else:
                self._save_stats()
        if not should_demote:
            return False
        demoted = False
        with self._mutation_lock(sync_disk=True):
            node = self.node(name)
            if (
                node is not None
                and node.get("invariant") == "soft"
                and name not in SEED_NODE_NAMES
                and (node.get("origin") or {}).get("by") != "owner"
                and node.get("enabled", True)
                and (force_demote or self._keeps_failing(name))
            ):
                st = self._node_stats(name)
                node["enabled"] = False
                st["evidence"] = "proposed"
                node["evidence"] = "proposed"
                demoted = True
                self._commit_nodes(f"auto-demote failing node {name}", author="system", changed=[node])
                self._reload_from_disk()
            self._save_stats()
        return demoted

    def audit(
        self,
        *,
        skills: dict[str, Any] | None = None,
        recent_traces: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Consolidation health audit: promote effective nodes in telemetry, auto-demote
        failing or non-executable skill nodes, and report read-only topology health."""
        promoted, demoted = [], []
        with self._mutation_lock(sync_disk=True):
            demoted_nodes: list[dict[str, Any]] = []
            stats_changed = False
            for node in self.data["nodes"]:
                name = node["name"]
                if node.get("invariant") != "soft" or name in SEED_NODE_NAMES:
                    continue
                if (node.get("origin") or {}).get("by") == "owner":
                    continue
                st = self._node_stats(name)
                done = int(st.get("done") or 0)
                failed = int(st.get("failed") or 0)
                total = done + failed
                do = node.get("do")
                broken_skill = False
                if skills is not None and isinstance(do, dict) and "skill" in do:
                    sname = str(do.get("skill") or "")
                    if not sname.startswith("builtin."):
                        broken_skill = not is_executable_skill_row(skills.get(sname))
                if (self._keeps_failing(name) or broken_skill) and node.get("enabled", True):
                    node["enabled"] = False
                    st["evidence"] = "proposed"
                    node["evidence"] = "proposed"
                    demoted.append(name)
                    demoted_nodes.append(node)
                    stats_changed = True
                elif (
                    not broken_skill
                    and total >= PROMOTE_USES
                    and done / total >= PROMOTE_RATE
                    and node.get("evidence") in ("proposed", "own_test", "replayed")
                ):
                    st["evidence"] = "effective"
                    node["evidence"] = "effective"
                    promoted.append(name)
                    stats_changed = True
            if stats_changed:
                self._save_stats()
            if demoted_nodes:
                self._commit_nodes(
                    f"audit auto-demote {', '.join(demoted)}",
                    author="system",
                    changed=demoted_nodes,
                )
                self._reload_from_disk()
            topo_audit = self.topology_audit(recent_traces=recent_traces, skills=skills)
        return {"promoted": promoted, "demoted": demoted, "topology_audit": topo_audit}

    def set_evidence(self, name: str, evidence: str) -> None:
        if evidence not in EVIDENCE:
            raise ValueError(f"evidence is one of {', '.join(EVIDENCE)}")
        with self._lock:
            node = self.node(name)
            if node is not None:
                st = self._node_stats(name)
                st["evidence"] = evidence
                node["evidence"] = evidence
                self._save_stats()

    # ── Fractional Ordering & Tree Surgery Algebra (Node Structural Equivalence) ──

    def _resolve_parent_and_order(
        self,
        *,
        parent: str | None,
        before: str | None,
        after: str | None,
        order: float | None,
        do: dict | None,
        authority: str,
        exclude: str | None = None,
        nodes_map: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[str, float]:
        def _lookup(nm: str | None) -> dict[str, Any] | None:
            if nm is None:
                return None
            return nodes_map.get(nm) if nodes_map is not None else self.node(nm)

        def _kids(pname: str) -> list[dict[str, Any]]:
            if nodes_map is None:
                return [s for s in self._children.get(pname, ()) if s["name"] != exclude]
            return sorted(
                [n for n in nodes_map.values() if n.get("parent") == pname and n["name"] != exclude],
                key=lambda n: (float(n.get("order") or 0.0), n["name"]),
            )

        # Infer parent from `before` or `after` sibling when omitted
        if parent is None:
            if before is not None:
                ref = _lookup(before)
                if ref is None:
                    raise ValueError(f"before={before!r} names no node in the tree")
                parent = ref.get("parent")
            elif after is not None:
                ref = _lookup(after)
                if ref is None:
                    raise ValueError(f"after={after!r} names no node in the tree")
                parent = ref.get("parent")
            elif isinstance(do, dict) and "inject" in do:
                parent = "context_assembly" if _lookup("context_assembly") is not None else "root"
            else:
                parent = "dispatch"

        if parent is None:
            raise ValueError("cannot attach another root node; specify parent='root' or a composite node")
        pnode = _lookup(parent)
        if pnode is None:
            raise ValueError(f"no node {parent!r} to hang it under")
        sibs = _kids(parent)
        pkind = _infer_kind(pnode, bool(sibs))
        if pkind == "leaf" and not is_situation(pnode["when"]):
            raise ValueError(f"{parent!r} is an event leaf; wrap it first or hang under a composite/situation node")

        if order is not None:
            return parent, float(order)
        if before is not None:
            idx = next((i for i, s in enumerate(sibs) if s["name"] == before), None)
            if idx is None:
                raise ValueError(f"before={before!r} names no sibling under {parent!r}")
            target_order = float(sibs[idx]["order"])
            if idx == 0:
                return parent, target_order - 10.0
            prev_order = float(sibs[idx - 1]["order"])
            mid = (prev_order + target_order) / 2.0
            return parent, mid if (prev_order < mid < target_order) else (target_order - 1e-4)
        if after is not None:
            idx = next((i for i, s in enumerate(sibs) if s["name"] == after), None)
            if idx is None:
                raise ValueError(f"after={after!r} names no sibling under {parent!r}")
            target_order = float(sibs[idx]["order"])
            if idx == len(sibs) - 1:
                return parent, target_order + 10.0
            next_order = float(sibs[idx + 1]["order"])
            mid = (target_order + next_order) / 2.0
            return parent, mid if (target_order < mid < next_order) else (target_order + 1e-4)

        # Smart semantic defaults when neither before/after/order is given:
        # 1. `inject` or context composite directly under `root` sits right before `dispatch`
        is_ctx_under_root = (
            parent == "root"
            and ((isinstance(do, dict) and "inject" in do) or do is None)
            and any(s["name"] == "dispatch" for s in sibs)
        )
        if is_ctx_under_root:
            disp_idx = next(i for i, s in enumerate(sibs) if s["name"] == "dispatch")
            disp_order = float(sibs[disp_idx]["order"])
            prev_order = float(sibs[disp_idx - 1]["order"]) if disp_idx > 0 else 200.0
            return parent, (prev_order + disp_order) / 2.0
        # 2. `own` node directly under `dispatch` sits right before `named` (after owner_message/owner_calendar_due)
        if parent == "dispatch" and authority == "own" and any(s["name"] == "named" for s in sibs):
            named_idx = next(i for i, s in enumerate(sibs) if s["name"] == "named")
            named_order = float(sibs[named_idx]["order"])
            prev_order = float(sibs[named_idx - 1]["order"]) if named_idx > 0 else 200.0
            return parent, (prev_order + named_order) / 2.0
        return parent, (max(float(s["order"]) for s in sibs) + 10.0) if sibs else 100.0

    def _check_executable_skill_do(self, do: dict | None, *, skills=None) -> None:
        if not (isinstance(do, dict) and "skill" in do) or skills is None:
            return
        sname = do["skill"]
        if sname.startswith("builtin."):
            return
        srow = skills.get(sname)
        if srow and not srow.get("archived") and not is_executable_skill_row(srow):
            raise ValueError(
                f"skill {sname!r} is an instruction-only behavior (no program.py) and cannot run as a "
                "0-LLM tree skill; mount its context via do={'inject': ...} or invoke it manually via run_skill"
            )

    def _check_own_skill_and_leaf(self, when: dict, do: dict | None, *, kind: str, skills=None) -> None:
        is_container = kind in ("selector", "sequence", "parallel") or (do is None and is_situation(when))
        if not do and not is_container:
            raise ValueError(
                "a leaf event rule requires an explicit answer "
                "(e.g. {'nothing': True}, {'inject': ...}, {'wake': True}, or {'skill': ...})"
            )
        if do and "skill" in do:
            sname = do["skill"]
            if sname.startswith("builtin."):
                raise ValueError("cannot attach a builtin lifecycle skill to a soft rule")
            if skills is not None:
                srow = skills.get(sname)
                if not srow or srow.get("archived"):
                    raise ValueError(f"skill {sname!r} does not exist or is archived")
                self._check_executable_skill_do(do, skills=skills)
                ev_level = srow.get("evidence", "proposed")
                if EVIDENCE_RANK.get(ev_level, 0) < EVIDENCE_RANK["own_test"]:
                    raise ValueError(f"skill {sname!r} has not passed own_test")

    def _evolve_batch(
        self,
        ops: list[dict[str, Any]],
        *,
        authority: str,
        skills=None,
        origin=None,
    ) -> dict[str, Any]:
        """Atomically apply an ordered sequence of Standard BT ops (`add`, `wrap`, `edit`,
        `move`, `enable`, `disable`, `remove`), validate all invariants once on the final
        topology, and land everything in a single native Git commit."""
        if not isinstance(ops, list) or not ops:
            raise ValueError("batch requires a non-empty `ops` list")
        if len(ops) > 24:
            raise ValueError("batch supports at most 24 operations at once")
        proposed = self._raw_nodes_map()
        changed_names: set[str] = set()
        removed_names: set[str] = set()
        applied: list[str] = []

        def _guard_existing(node: dict[str, Any], op_name: str) -> None:
            if authority == "own":
                if node.get("invariant") == "hard":
                    raise ValueError(f"cannot {op_name} hard invariant node {node['name']!r}")
                if (node.get("origin") or {}).get("by") == "owner":
                    raise ValueError(f"cannot {op_name} owner-authored node {node['name']!r}")

        for idx, spec in enumerate(ops):
            if not isinstance(spec, dict):
                raise ValueError(f"batch ops[{idx}] must be an object")
            sub_op = str(spec.get("op") or "add").strip().lower()
            sub_name = str(spec.get("name") or "").strip()
            if sub_op in ("edit", "move", "enable", "disable", "remove") and not sub_name:
                sub_name = str(spec.get("target") or "").strip()
            sub_parent = spec.get("parent") if spec.get("parent") is not None else spec.get("under")
            node_origin = dict(origin) if isinstance(origin, dict) else ({"by": "owner"} if authority == "owner" else None)

            if sub_op == "add":
                if not sub_name or len(sub_name) > 80:
                    raise ValueError(f"batch ops[{idx}]: node name must be 1-80 characters")
                if sub_name in proposed:
                    raise ValueError(f"batch ops[{idx}]: a node {sub_name!r} is in the tree already")
                checked_when = check_condition(spec["when"] if spec.get("when") else {"always": True})
                checked_do = check_answer(spec.get("do"))
                checked_dec = check_decorator(spec.get("decorator"))
                if spec.get("kind") is not None:
                    eff_kind = str(spec["kind"]).strip().lower()
                elif checked_do is not None:
                    eff_kind = "leaf"
                else:
                    eff_kind = "selector" if is_situation(checked_when) else "leaf"
                if eff_kind not in NODE_KINDS:
                    raise ValueError(f"batch ops[{idx}]: node kind must be one of {', '.join(NODE_KINDS)}")
                eff_policy = None
                if eff_kind == "parallel":
                    eff_policy = str(spec.get("policy") or "collect").strip().lower()
                    if eff_policy not in PARALLEL_POLICIES:
                        raise ValueError(f"batch ops[{idx}]: parallel policy must be one of {', '.join(PARALLEL_POLICIES)}")
                eff_selection = None
                if spec.get("selection") is not None:
                    eff_selection = str(spec["selection"]).strip().lower()
                    if eff_selection not in SELECTOR_SELECTIONS:
                        raise ValueError(f"batch ops[{idx}]: selection must be one of {', '.join(SELECTOR_SELECTIONS)}")
                    if eff_selection != "ordered" and eff_kind != "selector":
                        raise ValueError(f"batch ops[{idx}]: only selector nodes may set selection={eff_selection!r}")
                if authority == "own":
                    self._check_own_skill_and_leaf(checked_when, checked_do, kind=eff_kind, skills=skills)
                elif skills is not None:
                    self._check_executable_skill_do(checked_do, skills=skills)
                self._check_inject_memory_ambiguity(checked_do, private=True)
                eff_parent, eff_order = self._resolve_parent_and_order(
                    parent=sub_parent,
                    before=spec.get("before"),
                    after=spec.get("after"),
                    order=spec.get("order"),
                    do=checked_do,
                    authority=authority,
                    nodes_map=proposed,
                )
                proposed[sub_name] = _canonical_node_payload({
                    "name": sub_name,
                    "parent": eff_parent,
                    "order": eff_order,
                    "kind": eff_kind,
                    **({"policy": eff_policy} if eff_policy else {}),
                    **({"selection": eff_selection} if eff_selection == "modulated" else {}),
                    **({"tags": list(spec["tags"])} if isinstance(spec.get("tags"), (list, tuple)) else {}),
                    **({"decorator": checked_dec} if checked_dec else {}),
                    "invariant": "soft",
                    "enabled": True,
                    "about": str(spec.get("about") or "").strip() or sub_name,
                    "when": checked_when,
                    "do": checked_do,
                    **({"origin": node_origin} if node_origin else {}),
                })
                changed_names.add(sub_name)
                removed_names.discard(sub_name)
                applied.append(f"add:{sub_name}")

            elif sub_op == "wrap":
                tgt_name = str(spec.get("target") or "").strip()
                if not tgt_name or not sub_name:
                    raise ValueError(f"batch ops[{idx}]: wrap requires `target` and `name`")
                tgt = proposed.get(tgt_name)
                if tgt is None:
                    raise ValueError(f"batch ops[{idx}]: no node {tgt_name!r} to wrap")
                if tgt_name == "root":
                    raise ValueError(f"batch ops[{idx}]: cannot wrap 'root'")
                _guard_existing(tgt, "wrap")
                if sub_name in proposed:
                    raise ValueError(f"batch ops[{idx}]: a node {sub_name!r} is in the tree already")
                eff_kind = str(spec.get("kind") or "selector").strip().lower()
                if eff_kind not in ("selector", "sequence", "parallel"):
                    raise ValueError(f"batch ops[{idx}]: wrap kind must be selector, sequence, or parallel")
                eff_policy = None
                if eff_kind == "parallel":
                    eff_policy = str(spec.get("policy") or "collect").strip().lower()
                    if eff_policy not in PARALLEL_POLICIES:
                        raise ValueError(f"batch ops[{idx}]: parallel policy must be one of {', '.join(PARALLEL_POLICIES)}")
                eff_selection = None
                if spec.get("selection") is not None:
                    eff_selection = str(spec["selection"]).strip().lower()
                    if eff_selection not in SELECTOR_SELECTIONS:
                        raise ValueError(f"batch ops[{idx}]: selection must be one of {', '.join(SELECTOR_SELECTIONS)}")
                    if eff_selection != "ordered" and eff_kind != "selector":
                        raise ValueError(f"batch ops[{idx}]: only selector nodes may set selection={eff_selection!r}")
                checked_when = check_condition(spec["when"] if spec.get("when") else {"always": True})
                proposed[sub_name] = _canonical_node_payload({
                    "name": sub_name,
                    "parent": tgt["parent"],
                    "order": float(tgt["order"]),
                    "kind": eff_kind,
                    **({"policy": eff_policy} if eff_policy else {}),
                    **({"selection": eff_selection} if eff_selection == "modulated" else {}),
                    "invariant": "soft",
                    "enabled": True,
                    "about": str(spec.get("about") or "").strip() or sub_name,
                    "when": checked_when,
                    "do": None,
                    **({"origin": node_origin} if node_origin else {}),
                })
                updated_tgt = _canonical_node_payload(tgt)
                updated_tgt["parent"] = sub_name
                updated_tgt["order"] = 100.0
                if spec.get("target_when") is not None:
                    updated_tgt["when"] = check_condition(spec["target_when"])
                proposed[tgt_name] = updated_tgt
                changed_names.update({sub_name, tgt_name})
                removed_names.discard(sub_name)
                applied.append(f"wrap:{tgt_name}->{sub_name}")

            elif sub_op == "edit":
                node = proposed.get(sub_name)
                if node is None:
                    raise ValueError(f"batch ops[{idx}]: no node {sub_name!r}")
                _guard_existing(node, "edit")
                if spec.get("stage") is not None:
                    req_s = str(spec["stage"]).strip().lower()
                    if req_s not in HABIT_STAGES:
                        raise ValueError(f"batch ops[{idx}]: stage must be one of {', '.join(HABIT_STAGES)}")
                    if node.get("invariant") == "hard" and req_s != "active":
                        raise ValueError(f"batch ops[{idx}]: hard invariant node {sub_name!r} stage cannot be {req_s!r}")
                    cur_s = str(node.get("stage") or "active").strip().lower()
                    if cur_s in ("proposed", "shadow") and req_s == "active" and authority != "owner":
                        raise ValueError(
                            f"batch ops[{idx}]: cannot self-promote {cur_s} habit {sub_name!r} to active"
                        )
                updated = _canonical_node_payload(node)
                if spec.get("about") is not None:
                    updated["about"] = str(spec["about"]).strip() or sub_name
                if spec.get("kind") is not None:
                    k = str(spec["kind"]).strip().lower()
                    if k not in NODE_KINDS:
                        raise ValueError(f"batch ops[{idx}]: node kind must be one of {', '.join(NODE_KINDS)}")
                    updated["kind"] = k
                    if k == "parallel" and "policy" not in updated:
                        updated["policy"] = "collect"
                    elif k != "parallel":
                        updated.pop("policy", None)
                    if k != "selector":
                        updated.pop("selection", None)
                if spec.get("policy") is not None:
                    p = str(spec["policy"]).strip().lower()
                    if p not in PARALLEL_POLICIES:
                        raise ValueError(f"batch ops[{idx}]: parallel policy must be one of {', '.join(PARALLEL_POLICIES)}")
                    updated["policy"] = p
                if spec.get("selection") is not None:
                    sel = str(spec["selection"]).strip().lower()
                    if sel not in SELECTOR_SELECTIONS:
                        raise ValueError(f"batch ops[{idx}]: selection must be one of {', '.join(SELECTOR_SELECTIONS)}")
                    if sel != "ordered" and updated.get("kind") != "selector":
                        raise ValueError(f"batch ops[{idx}]: only selector nodes may set selection={sel!r}")
                    if sel == "modulated" and node.get("invariant") == "hard":
                        raise ValueError(f"batch ops[{idx}]: hard invariant selector {sub_name!r} cannot use selection='modulated'")
                    if sel == "modulated":
                        updated["selection"] = sel
                    else:
                        updated.pop("selection", None)
                if "tags" in spec:
                    raw_tags = spec.get("tags")
                    if raw_tags:
                        updated["tags"] = [str(t).strip() for t in raw_tags if str(t).strip()]
                    else:
                        updated.pop("tags", None)
                if spec.get("decorator") is not None:
                    dec = check_decorator(spec["decorator"])
                    if dec:
                        updated["decorator"] = dec
                    else:
                        updated.pop("decorator", None)
                if spec.get("when") is not None:
                    updated["when"] = check_condition(spec["when"])
                if "do" in spec:
                    updated["do"] = check_answer(spec["do"])
                if authority == "own":
                    self._check_own_skill_and_leaf(updated["when"], updated.get("do"), kind=updated["kind"], skills=skills)
                elif skills is not None:
                    self._check_executable_skill_do(updated.get("do"), skills=skills)
                if "do" in spec:
                    self._check_inject_memory_ambiguity(updated.get("do"), private=True)
                proposed[sub_name] = updated
                changed_names.add(sub_name)
                applied.append(f"edit:{sub_name}")

            elif sub_op == "move":
                node = proposed.get(sub_name)
                if node is None:
                    raise ValueError(f"batch ops[{idx}]: no node {sub_name!r}")
                _guard_existing(node, "move")
                eff_parent, eff_order = self._resolve_parent_and_order(
                    parent=sub_parent if sub_parent is not None else node.get("parent"),
                    before=spec.get("before"),
                    after=spec.get("after"),
                    order=spec.get("order"),
                    do=node.get("do"),
                    authority=authority,
                    exclude=sub_name,
                    nodes_map=proposed,
                )
                updated = _canonical_node_payload(node)
                updated["parent"] = eff_parent
                updated["order"] = eff_order
                proposed[sub_name] = updated
                changed_names.add(sub_name)
                applied.append(f"move:{sub_name}->{eff_parent}")

            elif sub_op in ("enable", "disable"):
                node = proposed.get(sub_name)
                if node is None:
                    raise ValueError(f"batch ops[{idx}]: no node {sub_name!r}")
                _guard_existing(node, sub_op)
                if sub_op == "enable" and skills is not None:
                    self._check_executable_skill_do(node.get("do"), skills=skills)
                updated = _canonical_node_payload(node)
                updated["enabled"] = (sub_op == "enable")
                proposed[sub_name] = updated
                changed_names.add(sub_name)
                applied.append(f"{sub_op}:{sub_name}")

            elif sub_op == "remove":
                node = proposed.get(sub_name)
                if node is None:
                    raise ValueError(f"batch ops[{idx}]: no node {sub_name!r}")
                _guard_existing(node, "remove")
                if node.get("invariant") == "hard":
                    raise ValueError(f"batch ops[{idx}]: cannot remove hard invariant node {sub_name!r}")
                # Remove node and its subtree
                stack = [sub_name]
                to_drop: set[str] = set()
                while stack:
                    cur = stack.pop()
                    if cur in to_drop:
                        continue
                    cur_node = proposed.get(cur)
                    if cur_node is not None:
                        _guard_existing(cur_node, "remove")
                        if cur_node.get("invariant") == "hard":
                            raise ValueError(f"batch ops[{idx}]: cannot remove hard descendant {cur!r}")
                        to_drop.add(cur)
                        for ch_name, ch_node in proposed.items():
                            if ch_node.get("parent") == cur:
                                stack.append(ch_name)
                for dn in to_drop:
                    proposed.pop(dn, None)
                    changed_names.discard(dn)
                    removed_names.add(dn)
                applied.append(f"remove:{sub_name}")
            else:
                raise ValueError(f"batch ops[{idx}]: unsupported op {sub_op!r}")

        validate_tree_invariants(proposed, authority=authority)
        changed_payloads = [proposed[n] for n in sorted(changed_names) if n in proposed]
        self._commit_nodes(
            f"batch evolve ({len(ops)} ops): {', '.join(applied[:6])}",
            author=authority,
            changed=changed_payloads,
            removed=sorted(removed_names),
        )
        self._reload_from_disk()
        return {
            "batch": len(ops),
            "applied": applied,
            "nodes": [self.node(n) for n in sorted(changed_names) if self.node(n) is not None],
        }

    def evolve(
        self,
        *,
        authority: str,
        op: str,
        name: str = "",
        when=None,
        do=None,
        parent=None,
        under=None,
        before=None,
        after=None,
        order=None,
        target: str | None = None,
        anchor_leaf: str | None = None,
        about=None,
        kind: str | None = None,
        policy: str | None = None,
        selection: str | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
        decorator: dict | None = None,
        stage: str | None = None,
        l4_verified_promotion: bool = False,
        ops: list[dict[str, Any]] | None = None,
        skills=None,
        places=None,
        origin=None,
    ) -> dict[str, Any]:
        """Governed tree evolution supporting arbitrary-depth Standard BT growth
        (`add`, `edit`, `move`, `wrap`, `enable`, `disable`, `remove`, `batch`) backed by atomic Git commits."""
        if authority not in ("owner", "own"):
            raise ValueError("only the owner or the agent's own initiative may evolve the behavior tree")
        if op not in ("add", "edit", "move", "wrap", "enable", "disable", "remove", "batch"):
            raise ValueError(f"unknown tree_evolve op {op!r}")
        eff_parent = parent if parent is not None else under

        with self._mutation_lock(sync_disk=True):
            if op == "batch":
                return self._evolve_batch(ops or [], authority=authority, skills=skills, origin=origin)
            if op == "wrap":
                tgt_name = str(target or name or "").strip()
                wrapper_name = str(name if target else (about or f"{tgt_name}_group")).strip()
                if not target:
                    raise ValueError("wrap requires `target` (existing node to wrap) and `name` (new composite name)")
                return self.wrap(
                    tgt_name,
                    wrapper_name,
                    kind=kind or "selector",
                    when=when,
                    policy=policy,
                    selection=selection,
                    about=about or "",
                    authority=authority,
                    origin=origin,
                )

            node_name = (
                str(name or target or "").strip()
                if op in ("edit", "move", "enable", "disable", "remove")
                else name
            )
            existing = self.node(node_name)
            if authority == "own" and existing is not None:
                if existing.get("invariant") == "hard":
                    raise ValueError(f"cannot {op} hard invariant node {node_name!r}")
                if (existing.get("origin") or {}).get("by") == "owner":
                    raise ValueError(f"cannot {op} owner-authored node {node_name!r}")

            if op == "add":
                checked_when = check_condition(when if when else {"always": True})
                checked_do = check_answer(do)
                checked_dec = check_decorator(decorator)
                if kind is not None:
                    eff_kind = str(kind).strip().lower()
                elif checked_do is not None:
                    eff_kind = "leaf"
                else:
                    eff_kind = "selector" if is_situation(checked_when) else "leaf"
                if authority == "own":
                    self._check_own_skill_and_leaf(checked_when, checked_do, kind=eff_kind, skills=skills)
                elif skills is not None:
                    self._check_executable_skill_do(checked_do, skills=skills)
                self._check_inject_memory_ambiguity(checked_do, private=True)
                node_origin = dict(origin) if isinstance(origin, dict) else {}
                if authority == "owner" and "by" not in node_origin:
                    node_origin["by"] = "owner"
                return self.add(
                    name,
                    checked_when,
                    checked_do,
                    parent=eff_parent,
                    before=before,
                    after=after,
                    order=order,
                    anchor_leaf=anchor_leaf,
                    about=about or "",
                    kind=eff_kind,
                    policy=policy,
                    selection=selection,
                    tags=tags,
                    decorator=checked_dec,
                    stage=stage,
                    authority=authority,
                    skills=skills,
                    origin=node_origin or None,
                )

            if existing is None:
                raise ValueError(f"no node {node_name!r}")
            if op == "edit":
                if existing.get("invariant") == "hard" and (when is not None or do is not None or kind is not None):
                    raise ValueError("a hard invariant node's condition, kind, and action cannot be changed")
                new_when = check_condition(when) if when is not None else existing["when"]
                new_do = check_answer(do) if do is not None else existing.get("do")
                new_dec = check_decorator(decorator) if decorator is not None else existing.get("decorator")
                new_kind = kind or existing.get("kind") or _infer_kind(existing)
                if authority == "own":
                    self._check_own_skill_and_leaf(new_when, new_do, kind=new_kind, skills=skills)
                elif skills is not None:
                    self._check_executable_skill_do(new_do, skills=skills)
                if do is not None:
                    self._check_inject_memory_ambiguity(new_do, private=True)
                return self.edit(
                    node_name,
                    about=about,
                    when=new_when if when is not None else None,
                    do=new_do if do is not None else None,
                    kind=kind,
                    policy=policy,
                    selection=selection,
                    tags=tags,
                    decorator=new_dec if decorator is not None else None,
                    stage=stage,
                    l4_verified_promotion=l4_verified_promotion,
                    authority=authority,
                )
            if op == "move":
                return self.move(node_name, parent=eff_parent, before=before, after=after, order=order, authority=authority)
            if op in ("enable", "disable"):
                if op == "enable" and skills is not None:
                    self._check_executable_skill_do(existing.get("do"), skills=skills)
                return self.enable(node_name, op == "enable", authority=authority)
            if op == "remove":
                self.remove(node_name, authority=authority)
                return {"removed": node_name}
            raise ValueError(f"unknown tree_evolve op {op!r}")

    def find_same_achieves_leaf(
        self,
        achieves: str | None,
        *,
        skills: Any = None,
        params: dict[str, Any] | None = None,
        exclude: set[str] | frozenset[str] = frozenset(),
        authority: str = "own",
    ) -> dict[str, Any] | None:
        """Locate an enabled dispatch-plane leaf referencing a skill with equivalent `achieves`
        (preferring editable soft leaves over protected leaves, deterministic in tree order)."""
        if not normalize_cdl_achieves(achieves):
            return None
        skills_map = _normalize_skills_map(skills)
        if not skills_map:
            return None
        editable_match: dict[str, Any] | None = None
        protected_match: dict[str, Any] | None = None
        for node in self._in_order():
            nname = node["name"]
            if nname in exclude or not self._is_effectively_enabled_in_map(nname, self._by_name):
                continue
            if str(node.get("stage") or "active").strip().lower() in ("proposed", "shadow"):
                continue
            if _infer_kind(node, bool(self._children.get(nname))) != "leaf":
                continue
            npath = self.path_of(nname)
            if "safety" in npath or "context_assembly" in npath:
                continue
            nd = node.get("do")
            if not isinstance(nd, dict) or not isinstance(nd.get("skill"), str):
                continue
            sname = str(nd["skill"]).strip()
            srow = skills_map.get(sname)
            if not isinstance(srow, dict) or srow.get("archived"):
                continue
            sib_ach = str(srow.get("achieves") or "").strip()
            if not sib_ach:
                continue
            sib_params = srow.get("params") if isinstance(srow.get("params"), dict) else None
            if not cdl_achieves_equivalent(achieves, sib_ach, params_a=params, params_b=sib_params):
                continue
            sib_is_hard = (node.get("invariant") == "hard") or (nname == "root")
            sib_is_owner = (node.get("origin") or {}).get("by") == "owner"
            sib_is_fallback = is_fallback_leaf(node)
            if not sib_is_hard and not sib_is_owner and not sib_is_fallback:
                if editable_match is None:
                    editable_match = node
            elif protected_match is None:
                protected_match = node
        return editable_match if editable_match is not None else protected_match

    def add(
        self,
        name: str,
        when,
        do,
        *,
        parent=None,
        under=None,
        before=None,
        after=None,
        order: float | None = None,
        anchor_leaf: str | None = None,
        about: str = "",
        kind: str | None = None,
        policy: str | None = None,
        selection: str | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
        decorator: dict | None = None,
        stage: str | None = None,
        invariant: str = "soft",
        authority: str = "owner",
        evidence: str | None = None,
        skills=None,
        origin=None,
    ) -> dict[str, Any]:
        """Add any Standard Behavior Tree node under `parent` (alias `under`), validating all
        invariants and creating one atomic native Git commit.

        Default Growing Behavior Tree growth protocol (when `anchor_leaf` is supplied and no
        explicit `parent`/`under`/`before`/`after`/`order` is given for a non-`inject` dispatch leaf):
          - Case 1 (editable specific soft leaf): atomically wraps `anchor_leaf` in a new `selector`
            placing the new narrower leaf first (`order=100.0`) and `anchor_leaf` second (`order=200.0`).
          - Case 2 (protected `hard`/`owner` leaf or catch-all/fallback leaf): never mutates or wraps
            `anchor_leaf`; requires a narrowed `when` on fallback anchors. When anchored on a fallback
            leaf and `do` references a skill declaring `achieves`, performs CDL Dual-Index lookup for
            an enabled same-`achieves` leaf (wrapping editable siblings into a shared `Selector` with
            narrower condition first, or inserting before a protected sibling in its parent `Selector`).
            Otherwise inserts as sibling before `anchor_leaf` (or nearest legal slot without weakening
            L4/owner priority).
          - Case 3 (explicit placement, composite, or `inject` leaf): preserves existing placement."""
        with self._mutation_lock(sync_disk=True):
            if not isinstance(name, str) or not name.strip() or len(name) > 80:
                raise ValueError("a node's name is 1-80 characters")
            if invariant not in INVARIANTS:
                raise ValueError(f"invariant must be one of {', '.join(INVARIANTS)}")
            if authority == "own" and invariant == "hard":
                raise ValueError("agent cannot create invariant='hard' nodes")
            if self.node(name) is not None:
                raise ValueError(f"a node {name!r} is in the tree already")
            when = check_condition(when if when else {"always": True})
            do = check_answer(do)
            dec = check_decorator(decorator)
            eff_kind = str(kind or ("leaf" if do is not None else "selector")).strip().lower()
            if eff_kind not in NODE_KINDS:
                raise ValueError(f"node kind must be one of {', '.join(NODE_KINDS)}")
            eff_policy = None
            if eff_kind == "parallel":
                eff_policy = str(policy or "collect").strip().lower()
                if eff_policy not in PARALLEL_POLICIES:
                    raise ValueError(f"parallel policy must be one of {', '.join(PARALLEL_POLICIES)}")
            eff_selection: str | None = None
            if selection is not None:
                eff_selection = str(selection).strip().lower()
                if eff_selection not in SELECTOR_SELECTIONS:
                    raise ValueError(f"selector selection must be one of {', '.join(SELECTOR_SELECTIONS)}")
                if eff_selection != "ordered" and eff_kind != "selector":
                    raise ValueError(f"non-selector node {name!r} cannot set selection={selection!r}")
                if eff_selection == "modulated" and invariant == "hard":
                    raise ValueError(f"hard invariant selector {name!r} cannot use selection='modulated'")
            eff_tags = [str(t).strip() for t in tags if str(t).strip()] if isinstance(tags, (list, tuple)) else None

            raw_parent = parent if parent is not None else under
            has_explicit_placement = (
                raw_parent is not None or before is not None or after is not None or order is not None
            )
            eff_stage: str | None = None
            if stage is not None:
                s = str(stage).strip().lower()
                if s not in HABIT_STAGES:
                    raise ValueError(f"stage must be one of {', '.join(HABIT_STAGES)}")
                if invariant == "hard" and s != "active":
                    raise ValueError(f"hard invariant node {name!r} cannot have non-active stage {s!r}")
                eff_stage = s
            node_origin = dict(origin) if isinstance(origin, dict) else ({"by": "owner"} if authority == "owner" else None)

            is_inject = isinstance(do, dict) and "inject" in do
            is_dispatch_leaf = (eff_kind == "leaf") and (do is not None) and (not is_inject)
            clean_anchor = str(anchor_leaf or "").strip() or None
            anchor = self.node(clean_anchor) if (clean_anchor and not has_explicit_placement and is_dispatch_leaf) else None

            if anchor is not None and clean_anchor is not None:
                anchor_kind = _infer_kind(anchor, bool(self._children.get(clean_anchor)))
                anchor_is_hard = (anchor.get("invariant") == "hard") or (clean_anchor == "root")
                anchor_is_owner = (anchor.get("origin") or {}).get("by") == "owner"
                anchor_is_fallback = is_fallback_leaf(anchor)

                # Case 1: editable specific soft leaf -> atomic in-place local_wrap
                if (
                    anchor_kind == "leaf"
                    and not anchor_is_hard
                    and not anchor_is_owner
                    and not anchor_is_fallback
                ):
                    proposed = self._raw_nodes_map()
                    base_wrap = f"{clean_anchor[:70]}_refine"
                    wrapper_name = base_wrap
                    suffix = 2
                    while wrapper_name in proposed or wrapper_name == name:
                        wrapper_name = f"{clean_anchor[:64]}_refine_{suffix}"
                        suffix += 1
                    wrapper = _canonical_node_payload({
                        "name": wrapper_name,
                        "parent": anchor.get("parent"),
                        "order": float(anchor.get("order") if anchor.get("order") is not None else 100.0),
                        "kind": "selector",
                        "invariant": "soft",
                        "enabled": True,
                        "about": f"refined branch for {clean_anchor}",
                        "when": {"always": True},
                        "do": None,
                        **({"origin": node_origin} if node_origin else {}),
                    })
                    candidate = _canonical_node_payload({
                        "name": name,
                        "parent": wrapper_name,
                        "order": 100.0,
                        "kind": eff_kind,
                        **({"decorator": dec} if dec else {}),
                        **({"stage": eff_stage} if eff_stage in ("proposed", "shadow") else {}),
                        "invariant": invariant,
                        "enabled": True,
                        "about": about or name,
                        "when": when,
                        "do": do,
                        **({"origin": node_origin} if node_origin else {}),
                    })
                    updated_anchor = _canonical_node_payload(anchor)
                    updated_anchor["parent"] = wrapper_name
                    updated_anchor["order"] = 200.0
                    proposed[wrapper_name] = wrapper
                    proposed[name] = candidate
                    proposed[clean_anchor] = updated_anchor
                    validate_tree_invariants(proposed, authority=authority)

                    if evidence:
                        self._node_stats(name)["evidence"] = evidence
                        self._save_stats()
                    self._commit_nodes(
                        f"refine {clean_anchor} via {wrapper_name}: add {name}",
                        author=authority,
                        changed=[wrapper, candidate, updated_anchor],
                    )
                    self._reload_from_disk()
                    out = dict(self.node(name) or {})
                    out["growth_mode"] = "local_wrap"
                    out["ancestor_chain"] = self.path_of(name)
                    out["wrapped_leaf"] = clean_anchor
                    out["wrapper"] = wrapper_name
                    return out

                # Case 2: protected hard/owner leaf or catch-all fallback leaf
                if anchor_is_fallback and not condition_is_narrowed(when):
                    raise ValueError(
                        f"default growth anchored on fallback leaf {clean_anchor!r} requires a narrowed "
                        "`when` condition (specify a concrete non-wildcard event kind, place, match field, "
                        "action, or fact; bare always/wildcard '*' is rejected)"
                    )

                # Case 2 (CDL Dual-Index Growth at Fallback): if adding a skill rule with `achieves`
                # at a fallback anchor, group with an existing enabled same-`achieves` leaf.
                skills_map = _normalize_skills_map(skills)
                if anchor_is_fallback and isinstance(do, dict) and isinstance(do.get("skill"), str) and skills_map:
                    new_srow = skills_map.get(str(do["skill"]).strip())
                    new_ach = str((new_srow or {}).get("achieves") or "").strip() if isinstance(new_srow, dict) else ""
                    new_params = (
                        new_srow.get("params")
                        if isinstance(new_srow, dict) and isinstance(new_srow.get("params"), dict)
                        else None
                    )
                    if new_ach:
                        sib = self.find_same_achieves_leaf(
                            new_ach,
                            skills=skills_map,
                            params=new_params,
                            exclude={clean_anchor, name},
                            authority=authority,
                        )
                        if sib is not None:
                            sib_name = sib["name"]
                            sib_is_hard = (sib.get("invariant") == "hard") or (sib_name == "root")
                            sib_is_owner = (sib.get("origin") or {}).get("by") == "owner"
                            sib_is_fallback = is_fallback_leaf(sib)

                            # Path 2A: editable soft sibling -> group in shared Selector (narrower first)
                            if not sib_is_hard and not sib_is_owner and not sib_is_fallback:
                                sib_parent = sib.get("parent")
                                sib_parent_node = self.node(sib_parent) if sib_parent else None
                                can_join_existing_goal_sel = False
                                if (
                                    isinstance(sib_parent_node, dict)
                                    and sib_parent not in SEED_NODE_NAMES
                                    and sib_parent_node.get("invariant") == "soft"
                                    and (sib_parent_node.get("origin") or {}).get("by") != "owner"
                                    and _infer_kind(sib_parent_node, True) == "selector"
                                    and sib_parent_node.get("when") == {"always": True}
                                ):
                                    p_kids = [
                                        c for c in self._children.get(sib_parent, ())
                                        if c.get("enabled", True)
                                    ]
                                    if p_kids and all(
                                        _infer_kind(c, bool(self._children.get(c["name"]))) == "leaf"
                                        and isinstance(c.get("do"), dict)
                                        and isinstance(c["do"].get("skill"), str)
                                        and isinstance(skills_map.get(c["do"]["skill"]), dict)
                                        and cdl_achieves_equivalent(
                                            new_ach,
                                            skills_map[c["do"]["skill"]].get("achieves"),
                                            params_a=new_params,
                                            params_b=(
                                                skills_map[c["do"]["skill"]].get("params")
                                                if isinstance(skills_map[c["do"]["skill"]].get("params"), dict)
                                                else None
                                            ),
                                        )
                                        for c in p_kids
                                    ):
                                        can_join_existing_goal_sel = True

                                if can_join_existing_goal_sel and sib_parent:
                                    p_kids = list(self._children.get(sib_parent, ()))
                                    before_kid = next(
                                        (
                                            c["name"]
                                            for c in p_kids
                                            if c.get("enabled", True)
                                            and _is_narrower_condition(when, c.get("when"))
                                        ),
                                        None,
                                    )
                                    eff_parent, eff_order = self._resolve_parent_and_order(
                                        parent=sib_parent,
                                        before=before_kid,
                                        after=None,
                                        order=None,
                                        do=do,
                                        authority=authority,
                                    )
                                    candidate = _canonical_node_payload({
                                        "name": name,
                                        "parent": eff_parent,
                                        "order": eff_order,
                                        "kind": eff_kind,
                                        **({"decorator": dec} if dec else {}),
                                        **({"stage": eff_stage} if eff_stage in ("proposed", "shadow") else {}),
                                        "invariant": invariant,
                                        "enabled": True,
                                        "about": about or name,
                                        "when": when,
                                        "do": do,
                                        **({"origin": node_origin} if node_origin else {}),
                                    })
                                    proposed = self._raw_nodes_map()
                                    proposed[name] = candidate
                                    validate_tree_invariants(proposed, authority=authority)
                                    if evidence:
                                        self._node_stats(name)["evidence"] = evidence
                                        self._save_stats()
                                    self._commit_nodes(
                                        f"dual-index add {name} into goal selector {sib_parent}",
                                        author=authority,
                                        changed=[candidate],
                                    )
                                    self._reload_from_disk()
                                    out = dict(self.node(name) or {})
                                    out["growth_mode"] = "goal_selector_join"
                                    out["ancestor_chain"] = self.path_of(name)
                                    out["wrapper"] = sib_parent
                                    out["goal_sibling"] = sib_name
                                    out["achieves"] = new_ach
                                    out["anchor_leaf"] = clean_anchor
                                    return out

                                proposed = self._raw_nodes_map()
                                base_wrap = f"{sib_name[:66]}_goal_sel"
                                wrapper_name = base_wrap
                                suffix = 2
                                while wrapper_name in proposed or wrapper_name == name:
                                    wrapper_name = f"{sib_name[:60]}_goal_sel_{suffix}"
                                    suffix += 1
                                new_first = _is_narrower_condition(when, sib.get("when"))
                                wrapper = _canonical_node_payload({
                                    "name": wrapper_name,
                                    "parent": sib.get("parent"),
                                    "order": float(sib.get("order") if sib.get("order") is not None else 100.0),
                                    "kind": "selector",
                                    "invariant": "soft",
                                    "enabled": True,
                                    "about": f"goal selector for {new_ach[:80]}",
                                    "when": {"always": True},
                                    "do": None,
                                    **({"origin": node_origin} if node_origin else {}),
                                })
                                candidate = _canonical_node_payload({
                                    "name": name,
                                    "parent": wrapper_name,
                                    "order": 100.0 if new_first else 200.0,
                                    "kind": eff_kind,
                                    **({"decorator": dec} if dec else {}),
                                    **({"stage": eff_stage} if eff_stage in ("proposed", "shadow") else {}),
                                    "invariant": invariant,
                                    "enabled": True,
                                    "about": about or name,
                                    "when": when,
                                    "do": do,
                                    **({"origin": node_origin} if node_origin else {}),
                                })
                                updated_sib = _canonical_node_payload(sib)
                                updated_sib["parent"] = wrapper_name
                                updated_sib["order"] = 200.0 if new_first else 100.0
                                proposed[wrapper_name] = wrapper
                                proposed[name] = candidate
                                proposed[sib_name] = updated_sib
                                validate_tree_invariants(proposed, authority=authority)

                                if evidence:
                                    self._node_stats(name)["evidence"] = evidence
                                    self._save_stats()
                                self._commit_nodes(
                                    f"dual-index wrap {sib_name} + {name} in {wrapper_name}",
                                    author=authority,
                                    changed=[wrapper, candidate, updated_sib],
                                )
                                self._reload_from_disk()
                                out = dict(self.node(name) or {})
                                out["growth_mode"] = "goal_wrap"
                                out["ancestor_chain"] = self.path_of(name)
                                out["wrapped_leaf"] = sib_name
                                out["goal_sibling"] = sib_name
                                out["wrapper"] = wrapper_name
                                out["achieves"] = new_ach
                                out["anchor_leaf"] = clean_anchor
                                return out

                            # Path 2B: protected same-achieves sibling -> preserve protection invariants,
                            # insert right before sibling in its parent Selector when legally allowed.
                            sib_parent = sib.get("parent")
                            sib_parent_node = self.node(sib_parent) if sib_parent else None
                            if (
                                isinstance(sib_parent_node, dict)
                                and _infer_kind(sib_parent_node, bool(self._children.get(sib_parent))) == "selector"
                            ):
                                try:
                                    eff_parent, eff_order = self._resolve_parent_and_order(
                                        parent=sib_parent,
                                        before=sib_name,
                                        after=None,
                                        order=None,
                                        do=do,
                                        authority=authority,
                                    )
                                    candidate = _canonical_node_payload({
                                        "name": name,
                                        "parent": eff_parent,
                                        "order": eff_order,
                                        "kind": eff_kind,
                                        **({"decorator": dec} if dec else {}),
                                        **({"stage": eff_stage} if eff_stage in ("proposed", "shadow") else {}),
                                        "invariant": invariant,
                                        "enabled": True,
                                        "about": about or name,
                                        "when": when,
                                        "do": do,
                                        **({"origin": node_origin} if node_origin else {}),
                                    })
                                    proposed = self._raw_nodes_map()
                                    proposed[name] = candidate
                                    validate_tree_invariants(proposed, authority=authority)
                                except ValueError:
                                    pass
                                else:
                                    if evidence:
                                        self._node_stats(name)["evidence"] = evidence
                                        self._save_stats()
                                    self._commit_nodes(
                                        f"dual-index add {name} before protected {sib_name} under {eff_parent}",
                                        author=authority,
                                        changed=[candidate],
                                    )
                                    self._reload_from_disk()
                                    out = dict(self.node(name) or {})
                                    out["growth_mode"] = "goal_before_protected"
                                    out["ancestor_chain"] = self.path_of(name)
                                    out["goal_sibling"] = sib_name
                                    out["achieves"] = new_ach
                                    out["anchor_leaf"] = clean_anchor
                                    return out

                anchor_parent = anchor.get("parent")
                eff_parent, eff_order = self._resolve_parent_and_order(
                    parent=anchor_parent,
                    before=clean_anchor if anchor_parent is not None else None,
                    after=None,
                    order=None,
                    do=do,
                    authority=authority,
                )
                candidate = _canonical_node_payload({
                    "name": name,
                    "parent": eff_parent,
                    "order": eff_order,
                    "kind": eff_kind,
                    **({"decorator": dec} if dec else {}),
                    **({"stage": eff_stage} if eff_stage in ("proposed", "shadow") else {}),
                    "invariant": invariant,
                    "enabled": True,
                    "about": about or name,
                    "when": when,
                    "do": do,
                    **({"origin": node_origin} if node_origin else {}),
                })
                proposed = self._raw_nodes_map()
                proposed[name] = candidate
                try:
                    validate_tree_invariants(proposed, authority=authority)
                except ValueError:
                    anchor_path = self.path_of(clean_anchor)
                    can_walk_to_legal_slot = (
                        (anchor_is_hard or "safety" in anchor_path)
                        and not _matches_protected_event(when)
                        and not _contains_unconstrained_wildcard(when)
                    )
                    if not can_walk_to_legal_slot:
                        raise
                    eff_parent, eff_order = self._resolve_parent_and_order(
                        parent="dispatch",
                        before=None,
                        after=None,
                        order=None,
                        do=do,
                        authority=authority,
                    )
                    candidate = _canonical_node_payload({**candidate, "parent": eff_parent, "order": eff_order})
                    proposed = self._raw_nodes_map()
                    proposed[name] = candidate
                    validate_tree_invariants(proposed, authority=authority)

                if evidence:
                    self._node_stats(name)["evidence"] = evidence
                    self._save_stats()
                self._commit_nodes(
                    f"add {eff_kind} {name} before anchor {clean_anchor} under {eff_parent}",
                    author=authority,
                    changed=[candidate],
                )
                self._reload_from_disk()
                out = dict(self.node(name) or {})
                out["growth_mode"] = "before_anchor"
                out["ancestor_chain"] = self.path_of(name)
                out["anchor_leaf"] = clean_anchor
                return out

            # Case 3: explicit placement, composite, inject leaf, or no compatible anchor -> backward-compatible
            eff_parent, eff_order = self._resolve_parent_and_order(
                parent=raw_parent, before=before, after=after, order=order, do=do, authority=authority,
            )
            candidate = _canonical_node_payload({
                "name": name,
                "parent": eff_parent,
                "order": eff_order,
                "kind": eff_kind,
                **({"policy": eff_policy} if eff_policy else {}),
                **({"selection": eff_selection} if eff_selection == "modulated" else {}),
                **({"tags": eff_tags} if eff_tags else {}),
                **({"decorator": dec} if dec else {}),
                **({"stage": eff_stage} if eff_stage in ("proposed", "shadow") else {}),
                "invariant": invariant,
                "enabled": True,
                "about": about or name,
                "when": when,
                "do": do,
                **({"origin": node_origin} if node_origin else {}),
            })
            proposed = self._raw_nodes_map()
            proposed[name] = candidate
            validate_tree_invariants(proposed, authority=authority)

            if evidence:
                self._node_stats(name)["evidence"] = evidence
                self._save_stats()
            self._commit_nodes(f"add {eff_kind} {name} under {eff_parent}", author=authority, changed=[candidate])
            self._reload_from_disk()
            out = dict(self.node(name) or {})
            out["growth_mode"] = "explicit" if has_explicit_placement else "default_slot"
            out["ancestor_chain"] = self.path_of(name)
            return out

    def wrap(
        self,
        target: str,
        wrapper_name: str,
        *,
        kind: str = "selector",
        when=None,
        policy: str | None = None,
        selection: str | None = None,
        about: str = "",
        authority: str = "owner",
        origin=None,
    ) -> dict[str, Any]:
        """Wrap an existing `soft` node `target` in-place inside a new composite container
        `wrapper_name`, allowing any leaf to organically split into a deep semantic subtree."""
        with self._mutation_lock(sync_disk=True):
            tgt = self.node(target)
            if tgt is None:
                raise ValueError(f"no node {target!r} to wrap")
            if target == "root":
                raise ValueError("cannot wrap 'root'")
            if authority == "own" and tgt.get("invariant") == "hard":
                raise ValueError(f"cannot wrap hard invariant node {target!r}")
            if authority == "own" and (tgt.get("origin") or {}).get("by") == "owner":
                raise ValueError(f"cannot wrap owner-authored node {target!r}")
            if not isinstance(wrapper_name, str) or not wrapper_name.strip() or len(wrapper_name) > 80:
                raise ValueError("wrapper name must be 1-80 characters")
            if self.node(wrapper_name) is not None:
                raise ValueError(f"a node {wrapper_name!r} is in the tree already")
            eff_kind = str(kind or "selector").strip().lower()
            if eff_kind not in ("selector", "sequence", "parallel"):
                raise ValueError("wrap kind must be selector, sequence, or parallel")
            eff_policy = None
            if eff_kind == "parallel":
                eff_policy = str(policy or "collect").strip().lower()
                if eff_policy not in PARALLEL_POLICIES:
                    raise ValueError(f"parallel policy must be one of {', '.join(PARALLEL_POLICIES)}")
            eff_selection: str | None = None
            if selection is not None:
                eff_selection = str(selection).strip().lower()
                if eff_selection not in SELECTOR_SELECTIONS:
                    raise ValueError(f"selector selection must be one of {', '.join(SELECTOR_SELECTIONS)}")
                if eff_selection != "ordered" and eff_kind != "selector":
                    raise ValueError(f"wrap kind {eff_kind!r} cannot set selection={selection!r}")
            checked_when = check_condition(when if when else {"always": True})
            node_origin = dict(origin) if isinstance(origin, dict) else ({"by": "owner"} if authority == "owner" else None)

            wrapper = _canonical_node_payload({
                "name": wrapper_name,
                "parent": tgt["parent"],
                "order": float(tgt["order"]),
                "kind": eff_kind,
                **({"policy": eff_policy} if eff_policy else {}),
                **({"selection": eff_selection} if eff_selection == "modulated" else {}),
                "invariant": "soft",
                "enabled": True,
                "about": about or wrapper_name,
                "when": checked_when,
                "do": None,
                **({"origin": node_origin} if node_origin else {}),
            })
            updated_tgt = _canonical_node_payload(tgt)
            updated_tgt["parent"] = wrapper_name
            updated_tgt["order"] = 100.0

            proposed = self._raw_nodes_map()
            proposed[wrapper_name] = wrapper
            proposed[target] = updated_tgt
            validate_tree_invariants(proposed, authority=authority)

            self._commit_nodes(
                f"wrap {target} inside {wrapper_name} ({eff_kind})",
                author=authority,
                changed=[wrapper, updated_tgt],
            )
            self._reload_from_disk()
            return self.node(wrapper_name)

    def move(
        self,
        name: str,
        *,
        parent=None,
        under=None,
        before=None,
        after=None,
        order: float | None = None,
        authority: str = "owner",
    ) -> dict[str, Any]:
        """Reparent and/or reorder a `soft` node via fractional `order` (touches 1 file)."""
        with self._mutation_lock(sync_disk=True):
            node = self.node(name)
            if node is None:
                raise ValueError(f"no node {name!r}")
            if name == "root" or node.get("invariant") == "hard":
                raise ValueError(f"hard invariant node {name!r} cannot be moved")
            raw_parent = parent if parent is not None else under
            if raw_parent is None and before is None and after is None:
                raw_parent = node.get("parent")
            eff_parent, eff_order = self._resolve_parent_and_order(
                parent=raw_parent, before=before, after=after, order=order,
                do=node.get("do"), authority=authority, exclude=name,
            )
            if eff_parent == name or name in self.path_of(eff_parent):
                raise ValueError("a node cannot hang under itself")

            updated = _canonical_node_payload(node)
            updated["parent"] = eff_parent
            updated["order"] = eff_order
            proposed = self._raw_nodes_map()
            proposed[name] = updated
            validate_tree_invariants(proposed, authority=authority)

            self._commit_nodes(f"move {name} under {eff_parent}", author=authority, changed=[updated])
            self._reload_from_disk()
            return self.node(name)

    def edit(
        self,
        name: str,
        *,
        about=None,
        when=None,
        do=None,
        kind: str | None = None,
        policy: str | None = None,
        selection: str | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
        decorator: dict | None = None,
        stage: str | None = None,
        l4_verified_promotion: bool = False,
        authority: str = "owner",
    ) -> dict[str, Any]:
        """Update a node's description, condition, action, composite kind, selection, decorator, or maturation stage."""
        with self._mutation_lock(sync_disk=True):
            node = self.node(name)
            if node is None:
                raise ValueError(f"no node {name!r}")
            if node.get("invariant") == "hard" and (when is not None or do is not None or kind is not None):
                raise ValueError("a hard invariant node's condition, kind, and action cannot be changed")
            if node.get("invariant") == "hard" and stage is not None and str(stage).strip().lower() != "active":
                raise ValueError(
                    f"hard invariant node {name!r} cannot be set to non-active stage {stage!r}"
                )
            if node.get("invariant") == "hard" and selection is not None and str(selection).strip().lower() != "ordered":
                raise ValueError(
                    f"hard invariant selector {name!r} cannot use selection={selection!r}"
                )
            updated = _canonical_node_payload(node)
            if stage is not None:
                s = str(stage).strip().lower()
                if s not in HABIT_STAGES:
                    raise ValueError(f"stage must be one of {', '.join(HABIT_STAGES)}")
                cur_stage = str(node.get("stage") or "active").strip().lower()
                if cur_stage in ("proposed", "shadow") and s == "active":
                    if authority != "owner" and not l4_verified_promotion:
                        raise ValueError(
                            f"cannot self-promote {cur_stage} habit {name!r} to active without "
                            "host-verified goal_completion adoptions or owner confirmation"
                        )
                if s in ("proposed", "shadow"):
                    updated["stage"] = s
                else:
                    updated.pop("stage", None)
            if about is not None:
                updated["about"] = str(about).strip() or name
            if kind is not None:
                k = str(kind).strip().lower()
                if k not in NODE_KINDS:
                    raise ValueError(f"node kind must be one of {', '.join(NODE_KINDS)}")
                updated["kind"] = k
                if k == "parallel" and "policy" not in updated:
                    updated["policy"] = "collect"
                elif k != "parallel":
                    updated.pop("policy", None)
                if k != "selector":
                    updated.pop("selection", None)
            if policy is not None:
                p = str(policy).strip().lower()
                if p not in PARALLEL_POLICIES:
                    raise ValueError(f"parallel policy must be one of {', '.join(PARALLEL_POLICIES)}")
                updated["policy"] = p
            if selection is not None:
                sel = str(selection).strip().lower()
                if sel not in SELECTOR_SELECTIONS:
                    raise ValueError(f"selector selection must be one of {', '.join(SELECTOR_SELECTIONS)}")
                if sel != "ordered" and updated.get("kind") != "selector":
                    raise ValueError(f"non-selector node {name!r} cannot set selection={selection!r}")
                if sel == "modulated" and node.get("invariant") == "hard":
                    raise ValueError(f"hard invariant selector {name!r} cannot use selection='modulated'")
                if sel == "modulated":
                    updated["selection"] = sel
                else:
                    updated.pop("selection", None)
            if tags is not None:
                clean_tags = [str(t).strip() for t in tags if str(t).strip()]
                if clean_tags:
                    updated["tags"] = clean_tags
                else:
                    updated.pop("tags", None)
            if decorator is not None:
                dec = check_decorator(decorator)
                if dec:
                    updated["decorator"] = dec
                else:
                    updated.pop("decorator", None)
            if when is not None:
                checked = check_condition(when)
                if self._children.get(name) and _infer_kind(updated, True) == "leaf" and not is_situation(checked):
                    raise ValueError(f"{name!r} has children; its condition must stay a situation or composite")
                updated["when"] = checked
            if do is not None:
                updated["do"] = check_answer(do)

            proposed = self._raw_nodes_map()
            proposed[name] = updated
            validate_tree_invariants(proposed, authority=authority)

            self._commit_nodes(f"edit {name}", author=authority, changed=[updated])
            self._reload_from_disk()
            return self.node(name)

    def enable(self, name: str, on: bool = True, *, authority: str = "owner") -> dict[str, Any]:
        with self._mutation_lock(sync_disk=True):
            node = self.node(name)
            if node is None:
                raise ValueError(f"no node {name!r}")
            if name == "root" and not on:
                raise ValueError("'root' cannot be disabled")
            if authority == "own" and node.get("invariant") == "hard":
                raise ValueError(f"cannot {'enable' if on else 'disable'} hard invariant node {name!r}")
            updated = _canonical_node_payload(node)
            updated["enabled"] = bool(on)
            proposed = self._raw_nodes_map()
            proposed[name] = updated
            validate_tree_invariants(proposed, authority=authority)

            self._commit_nodes(f"{'enable' if on else 'disable'} {name}", author=authority, changed=[updated])
            self._reload_from_disk()
            return self.node(name)

    def remove(self, name: str, *, authority: str = "owner") -> None:
        with self._mutation_lock(sync_disk=True):
            node = self.node(name)
            if node is None:
                raise ValueError(f"no node {name!r}")
            if name == "root" or node.get("invariant") == "hard":
                raise ValueError("a hard invariant node cannot be deleted")
            gone = self.subtree_names(name)
            if any((self.node(g) or {}).get("invariant") == "hard" for g in gone):
                raise ValueError("cannot remove a subtree containing a hard invariant node")
            proposed = {k: v for k, v in self._raw_nodes_map().items() if k not in gone}
            validate_tree_invariants(proposed, authority=authority)

            self._commit_nodes(f"remove {name}", author=authority, removed=sorted(gone))
            self._reload_from_disk()

    def restore_node_snapshot(
        self,
        name: str,
        before_payload: dict[str, Any] | None,
        *,
        authority: str = "owner",
        reason: str = "rollback consolidation batch",
        clear_provenance: bool = False,
        provenance_before: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Surgically restore or remove ONE soft node in the Behavior Tree (I6 / G4a / G4b).

        Never uses blind `git reset --hard`, so subsequent owner BT edits/additions on other nodes
        are 100% preserved. Strictly enforces L4 hard-invariant immunity and `validate_tree_invariants`."""
        if str(authority or "").strip().lower() != "owner":
            raise ValueError("only owner authority may rollback behavior tree nodes")
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("node name is required")
        if clean_name == "root" or clean_name in T_MIN_HARD_NODES:
            raise ValueError(f"cannot rollback hard invariant node {clean_name!r}")
        if isinstance(before_payload, dict) and before_payload.get("invariant") == "hard":
            raise ValueError(f"cannot rollback hard invariant node {clean_name!r}")

        with self._mutation_lock(sync_disk=True):
            live = self.node(clean_name)
            if live is not None and live.get("invariant") == "hard":
                raise ValueError(f"cannot rollback hard invariant node {clean_name!r}")
            raw_map = self._raw_nodes_map()
            if before_payload is None:
                if clean_name in raw_map:
                    children = [
                        n["name"] for n in raw_map.values()
                        if n.get("parent") == clean_name and n["name"] != clean_name
                    ]
                    if children:
                        raise ValueError(f"has_subsequent_children: {sorted(children)}")
                    proposed = {k: v for k, v in raw_map.items() if k != clean_name}
                    validate_tree_invariants(proposed, authority="owner")
                    self._commit_nodes(f"{reason}: remove {clean_name}", author="owner", removed=[clean_name])
                    self._reload_from_disk()
                if clear_provenance:
                    st_nodes = self._stats
                    if clean_name in st_nodes:
                        st_nodes.pop(clean_name, None)
                        self._save_stats()
                return {"removed": clean_name, "node": None, "head": self.git.head_sha()}

            restored = _canonical_node_payload(dict(before_payload))
            restored["name"] = clean_name
            parent_name = restored.get("parent")
            if parent_name and parent_name not in raw_map:
                raise ValueError(f"missing_parent:{parent_name}")
            proposed = dict(raw_map)
            proposed[clean_name] = restored
            validate_tree_invariants(proposed, authority="owner")
            self._commit_nodes(f"{reason}: restore {clean_name}", author="owner", changed=[restored])
            self._reload_from_disk()
            if clear_provenance or provenance_before is not None:
                st_nodes = self._stats
                if provenance_before is None:
                    cur_st = st_nodes.get(clean_name)
                    if isinstance(cur_st, dict):
                        for pk in (
                            "promoted_from",
                            "promoted_by",
                            "source_event_seqs",
                            "provenance_visibility",
                            "provenance_source_room",
                            "first_fire_reported",
                            "first_fired_at",
                        ):
                            cur_st.pop(pk, None)
                        if not cur_st:
                            st_nodes.pop(clean_name, None)
                else:
                    cur_st = st_nodes.setdefault(clean_name, {})
                    cur_st.update(dict(provenance_before))
                self._save_stats()
            return {"restored": clean_name, "node": self.node(clean_name), "head": self.git.head_sha()}

    # ── Real Native Git Branching, Merging, Rebasing & Distribution ──

    def git_status(self) -> dict[str, Any]:
        with self._lock:
            return self.git.status()

    def git_branches(self) -> list[str]:
        with self._lock:
            return self.git.branches()

    def git_log(self, limit: int = 20, *, include_nodes: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            return self.git.log(limit=limit, include_nodes=include_nodes)

    def git_history_page(self, *, limit: int, offset: int) -> dict[str, Any]:
        with self._lock:
            st = self.git.status()
            head = st.get("head") or ""
            return {
                "branch": st.get("branch") or "",
                "head": head[:10],
                "history_head": head,
                "total_commits": self.git.commit_count(),
                "log": self.git.log(limit=limit, include_nodes=True, offset=offset),
            }

    def git_commit_count(self) -> int:
        with self._lock:
            return self.git.commit_count()

    def git_commit_diff(self, ref: str) -> str:
        with self._lock:
            return self.git.commit_diff(ref)

    def git_diff(self, ref_a: str | None = None, ref_b: str | None = None) -> str:
        with self._lock:
            return self.git.diff(ref_a, ref_b)

    def git_branch(self, name: str, *, start_point: str | None = None, delete: bool = False) -> dict[str, Any]:
        with self._mutation_lock(sync_disk=True):
            return self.git.branch(name, start_point=start_point, delete=delete)

    def git_checkout(self, ref: str, *, create: bool = False, start_point: str | None = None) -> dict[str, Any]:
        with self._mutation_lock(sync_disk=True):
            out = self.git.checkout(ref, create=create, start_point=start_point, validator=self._validate_loaded_nodes)
            self._reload_from_disk()
            return out

    def git_merge(self, source_ref: str, *, strategy_option: str | None = None) -> dict[str, Any]:
        with self._mutation_lock(sync_disk=True):
            out = self.git.merge(source_ref, strategy_option=strategy_option, validator=self._validate_loaded_nodes)
            if out.get("ok"):
                self._reload_from_disk()
            return out

    def git_rebase(self, onto_ref: str) -> dict[str, Any]:
        with self._mutation_lock(sync_disk=True):
            out = self.git.rebase(onto_ref, validator=self._validate_loaded_nodes)
            if out.get("ok"):
                self._reload_from_disk()
            return out

    def git_cherry_pick(self, commit_ref: str) -> dict[str, Any]:
        with self._mutation_lock(sync_disk=True):
            out = self.git.cherry_pick(commit_ref, validator=self._validate_loaded_nodes)
            if out.get("ok"):
                self._reload_from_disk()
            return out

    def git_revert(self, commit_ref: str) -> dict[str, Any]:
        with self._mutation_lock(sync_disk=True):
            out = self.git.revert(commit_ref, validator=self._validate_loaded_nodes)
            if out.get("ok"):
                self._reload_from_disk()
            return out

    def git_reset(self, ref: str) -> dict[str, Any]:
        with self._mutation_lock(sync_disk=True):
            out = self.git.reset(ref, validator=self._validate_loaded_nodes)
            if out.get("ok"):
                self._reload_from_disk()
            return out

    def git_pull(self, remote: str = "origin", branch: str | None = None) -> dict[str, Any]:
        with self._mutation_lock(sync_disk=True):
            out = self.git.pull(remote, branch, validator=self._validate_loaded_nodes)
            if out.get("ok"):
                self._reload_from_disk()
            return out

    # ── Browsing & Introspection ──

    def level(self, path=()) -> dict[str, Any]:
        self.reload_if_changed()
        path = [name for name in path if name]
        parent = path[-1] if path else None
        if parent is not None and self.node(parent) is None:
            raise ValueError(f"no node {parent!r}")
        rows = []
        for node in self._children.get(parent, ()):
            below = self.subtree_names(node["name"]) - {node["name"]}
            label = node_display_label(node)
            rows.append({
                "name": node["name"],
                "about": node.get("about"),
                **({"label": label} if label else {}),
                "parent": node.get("parent"),
                "under": node.get("parent"),
                "order": node.get("order"),
                "kind": _infer_kind(node, bool(below)),
                **({"policy": node["policy"]} if node.get("policy") else {}),
                **({"decorator": node["decorator"]} if node.get("decorator") else {}),
                "invariant": node.get("invariant", "soft"),
                "core": node.get("invariant") == "hard",
                "custom": node["name"] not in SEED_NODE_NAMES,
                "editable": node.get("invariant") != "hard",
                "when": node["when"],
                "do": node.get("do"),
                "evidence": node.get("evidence"),
                "enabled": node.get("enabled", True),
                "uses": node.get("uses", 0),
                "done": node.get("done", 0),
                "failed": node.get("failed", 0),
                "children": len(below),
                "last": node.get("last"),
                "lit": node["name"] in self.lit,
                "origin": node.get("origin"),
            })
        return {"path": path, "nodes": rows}

    def full(self) -> dict[str, Any]:
        self.reload_if_changed()
        with self._lock:
            totals = {
                "total": 0,
                "enabled": 0,
                "custom": 0,
                "hard": 0,
                "leaves": 0,
                "active_lit": len(self.lit),
                "total_uses": 0,
            }

            def build(parent: str | None) -> list[dict[str, Any]]:
                out = []
                for node in self._children.get(parent, ()):
                    kids = build(node["name"])
                    label = node_display_label(node)
                    kind = _infer_kind(node, bool(kids))
                    is_hard = node.get("invariant") == "hard"
                    is_custom = node["name"] not in SEED_NODE_NAMES
                    is_enabled = node.get("enabled", True) is not False
                    uses = int(node.get("uses") or 0)
                    totals["total"] += 1
                    if is_enabled:
                        totals["enabled"] += 1
                    if is_custom:
                        totals["custom"] += 1
                    if is_hard:
                        totals["hard"] += 1
                    if kind == "leaf":
                        totals["leaves"] += 1
                    totals["total_uses"] += uses
                    out.append({
                        "name": node["name"],
                        "about": node.get("about") or node["name"],
                        **({"label": label} if label else {}),
                        "parent": node.get("parent"),
                        "under": node.get("parent"),
                        "order": node.get("order"),
                        "kind": kind,
                        **({"policy": node["policy"]} if node.get("policy") else {}),
                        **({"decorator": node["decorator"]} if node.get("decorator") else {}),
                        "invariant": node.get("invariant", "soft"),
                        "core": is_hard,
                        "custom": is_custom,
                        "editable": not is_hard,
                        "when": node["when"],
                        "do": node.get("do"),
                        "evidence": node.get("evidence"),
                        "enabled": is_enabled,
                        "uses": uses,
                        "done": node.get("done", 0),
                        "failed": node.get("failed", 0),
                        "last": node.get("last"),
                        "lit": node["name"] in self.lit,
                        "origin": node.get("origin"),
                        "situation": is_situation(node["when"]) or kind in ("selector", "sequence", "parallel"),
                        "children": kids,
                    })
                return out

            st = self.git.status()
            nodes = build(None)
            return {
                "format": FORMAT,
                "root": self._manifest.get("root", "root"),
                "nodes": nodes,
                "lit": list(self.lit),
                "summary": totals,
                "git": {
                    "available": st["git"],
                    "branch": st["branch"],
                    "head": st["head"][:10] if st["head"] else "",
                    "clean": st["clean"],
                    "branches": self.git.branches(),
                    "total_commits": self.git.commit_count(),
                    "log": self.git.log(limit=12, include_nodes=True),
                },
            }

    def describe(self, root_name: str | None = None) -> str:
        """Compact tree outline for the model or audit reports (shows composite kind, invariant,
        decorators, when condition, and action)."""
        self.reload_if_changed()
        lines = []
        target = root_name or self._manifest.get("root", "root")
        allowed = self.subtree_names(target) if self.node(target) else None
        base_depth = (len(self.path_of(target)) - 1) if self.node(target) else 0
        for node in self._in_order():
            if allowed is not None and node["name"] not in allowed:
                continue
            depth = max(0, len(self.path_of(node["name"])) - 1 - base_depth)
            kids = self._children.get(node["name"], ())
            kind = _infer_kind(node, bool(kids))
            badge = {"selector": "?", "sequence": "->", "parallel": "=>", "leaf": "•"}.get(kind, "•")
            answer = node.get("do") or {}
            does = next(iter(answer), "—") if answer else f"({kind})"
            dec_txt = f" @{json.dumps(node['decorator'], ensure_ascii=False)}" if node.get("decorator") else ""
            inv_txt = " [hard]" if node.get("invariant") == "hard" else ""
            lines.append(
                "  " * depth
                + f"- [{badge}] {node['name']}{inv_txt}: {node.get('about')} "
                + f"[{json.dumps(node['when'], ensure_ascii=False)}{dec_txt} → {does}]"
                + ("" if node.get("enabled", True) else " (disabled)")
            )
        return "\n".join(lines)

    def describe_focused(
        self,
        *,
        active_nodes: Iterable[str] = (),
        place: str | None = None,
        max_nodes: int = 8,
        state_tool: str = "life__state",
    ) -> str:
        """Compact focused summary of recently active or setting-relevant reflexes instead of
        dumping the entire tree every turn. Full tree remains accessible via `describe()` / `state`."""
        with self._lock:
            nodes_in_order = self._in_order()
            total = len(nodes_in_order)
            enabled_count = sum(1 for n in nodes_in_order if n.get("enabled", True))
            custom_count = sum(1 for n in nodes_in_order if n["name"] not in SEED_NODE_NAMES)
            active_set = {str(n).strip() for n in (active_nodes or ()) if str(n).strip()}
            place_str = str(place or "").strip()

            ranked: list[tuple[int, float, dict[str, Any]]] = []
            seen: set[str] = set()
            for node in nodes_in_order:
                nname = node["name"]
                if nname in seen or not node.get("enabled", True):
                    continue
                ans = node.get("do") or {}
                if not ans:
                    continue
                is_custom = nname not in SEED_NODE_NAMES
                when_txt = json.dumps(node.get("when") or {}, ensure_ascii=False)
                place_hit = bool(place_str and f'"{place_str}"' in when_txt)
                uses = int(node.get("uses") or 0)
                last_ts = float(node.get("last") or 0.0)
                if nname in active_set:
                    prio = 0
                elif is_custom and place_hit:
                    prio = 1
                elif uses > 0 and is_custom:
                    prio = 2
                elif uses > 0 and node.get("invariant") != "hard":
                    prio = 3
                elif is_custom:
                    prio = 4
                else:
                    continue
                seen.add(nname)
                ranked.append((prio, -last_ts, node))

            ranked.sort(key=lambda item: (item[0], item[1], item[2]["name"]))
            chosen = [item[2] for item in ranked[: max(1, int(max_nodes or 8))]]
            lines = [
                f"- {total} nodes total ({enabled_count} enabled, {custom_count} custom); full tree via {state_tool}."
            ]
            for node in chosen:
                nname = node["name"]
                ans = node.get("do") or {}
                does = next(iter(ans), "—")
                uses = int(node.get("uses") or 0)
                uses_bit = f", uses={uses}" if uses > 0 else ""
                about = str(node.get("about") or "").strip()
                lines.append(f"- [•] {nname}: {about} [{does}{uses_bit}]")
            return "\n".join(lines)

    def describe_custom_context(self) -> str:
        """Compact outline of ONLY non-seed Behavior Tree context subtrees (custom `inject`
        leaves and their non-seed composite containers). Returns empty string when none exist."""
        with self._lock:
            nodes_in_order = self._in_order()
            keep: set[str] = set()
            for node in nodes_in_order:
                nname = node["name"]
                if nname in SEED_NODE_NAMES:
                    continue
                ans = node.get("do") or {}
                is_custom_inject = isinstance(ans, dict) and "inject" in ans
                is_custom_composite = ans == {} and _infer_kind(node, bool(self._children.get(nname))) in ("parallel", "selector", "sequence")
                if is_custom_inject:
                    keep.add(nname)
                    cur = node.get("parent")
                    while cur and cur not in SEED_NODE_NAMES and cur in self._by_name:
                        keep.add(cur)
                        cur = self._by_name[cur].get("parent")
                elif is_custom_composite and "action" in json.dumps(node.get("when") or {}):
                    keep.add(nname)
            if not keep:
                return ""
            lines: list[str] = []
            for node in nodes_in_order:
                nname = node["name"]
                if nname not in keep:
                    continue
                path = [p for p in self.path_of(nname) if p in keep]
                depth = max(0, len(path) - 1)
                kids = self._children.get(nname, ())
                kind = _infer_kind(node, bool(kids))
                badge = {"selector": "?", "sequence": "->", "parallel": "=>", "leaf": "•"}.get(kind, "•")
                pol = f"[{node.get('policy') or 'collect'}]" if kind == "parallel" else ""
                ans = node.get("do") or {}
                if isinstance(ans, dict) and "inject" in ans:
                    inj = ans["inject"]
                    parts: list[str] = []
                    if isinstance(inj, dict):
                        if inj.get("memory"):
                            parts.append(f"memory={inj['memory']}")
                        if inj.get("skills"):
                            parts.append(f"skills={inj['skills']}")
                        if inj.get("providers"):
                            parts.append(f"providers={inj['providers']}")
                        if inj.get("text"):
                            parts.append(f"text={str(inj['text'])[:60]!r}")
                    does = "inject(" + ", ".join(parts) + ")"
                else:
                    does = f"({kind}{pol})"
                parent_hint = f" (under {node.get('parent')})" if depth == 0 and node.get("parent") not in (None, "root") else ""
                lines.append(
                    "  " * depth
                    + f"- [{badge}] {nname}{parent_hint}: {json.dumps(node['when'], ensure_ascii=False)} → {does}"
                    + ("" if node.get("enabled", True) else " (disabled)")
                )
            return "\n".join(lines)
