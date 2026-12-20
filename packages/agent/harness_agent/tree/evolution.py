"""Pure Behavior Tree evolution helpers: Gate 0 irreversible prohibition, generalizable
predicate filtering, counterexample discriminating-predicate inference, replay gates,
negative safety sentinels, persona-free blank-model prompt construction, the settlement
prompt over `(x_k, a_k, tau_k)`, verified counterexample split plans, and dead-leaf selection.

All helpers in this module are pure stdlib + `harness_agent.tree.reactions` (no disk I/O
and no cognitive/persona state), consumed by `MaintenanceEngine` and `_LifeContextMixin`.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Iterable, Sequence

from harness_agent.tree.reactions import (
    DEMOTE_RATE,
    DEMOTE_USES,
    PROTECTED_EVENTS,
    SEED_NODE_NAMES,
    T_MIN_HARD_NODES,
    _match_value,
    check_answer,
    check_condition,
    check_decorator,
    holds,
)

# Shared minimal system prompt for all stateless blank-model maintenance/settlement/split calls.
# Keeping it purely an output-format directive avoids competing with coding-agent ACP backends'
# own system prompts (which can misclassify roleplay "engine" prompts as prompt injection).
BLANK_MODEL_SYSTEM_PROMPT: str = "Return ONLY one compact JSON object."

# Non-generalizable one-off instance keys barred from solidified / split predicates.
NON_GENERALIZABLE_KEYS: frozenset[str] = frozenset({
    "id",
    "signal_id",
    "message_id",
    "msg_id",
    "event_id",
    "ts",
    "timestamp",
    "created_at",
    "updated_at",
    "uuid",
    "nonce",
    "path",
    "file_path",
    "abspath",
    "tmp_path",
    "hash",
    "sha",
    "commit_sha",
    "token",
})

_NON_GENERALIZABLE_SUFFIXES: tuple[str, ...] = (
    "_id",
    "_ts",
    "_timestamp",
    "_uuid",
    "_path",
    "_sha",
)

_UUID_LIKE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_PATH_LIKE = re.compile(
    r"(^[A-Za-z]:[/\\]|^/(tmp|var|Users|home|etc|private|opt)/|[/\\]tmp[/\\])"
)
# One instant or one object: a date or datetime, a long hex digest / numeric id, an epoch number.
_TIME_LIKE = re.compile(
    r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$"
)
_OPAQUE_ID_LIKE = re.compile(r"^(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{16,}$|^\d{10,}$")
_EPOCH_FLOOR = 1_000_000_000

# Gate 0: effects that are strictly barred from 1-shot solidification into 0-LLM reflexes.
IRREVERSIBLE_EFFECTS: frozenset[str] = frozenset({
    "irreversible",
    "delete",
    "send",
    "pay",
    "publish",
    "privilege_escalation",
    "external_irreversible",
})

_PLACE_ONLY_FACTS: frozenset[str] = frozenset({
    "place",
    "chat_place",
})


@dataclass(frozen=True)
class SolidifyResult:
    ok: bool
    node_name: str
    commit_sha: str = ""
    skill_name: str = ""
    reason: str = ""


@dataclass(frozen=True)
class SplitResult:
    ok: bool
    wrapper_name: str
    exception_node_name: str
    original_node_name: str
    commit_sha: str = ""
    discriminating_when: dict[str, Any] | None = None
    reason: str = ""
    blank_wake_used: bool = False


@dataclass(frozen=True)
class SplitPlan:
    """A verified in-place refinement of one zero-model leaf with condition `phi` by a
    discriminating predicate `psi`: `keep_when = phi and not psi` stays on the leaf's own action,
    `exception_when = phi and psi` goes back to `wake`."""

    ok: bool
    discriminating_when: dict[str, Any] | None
    keep_when: dict[str, Any] | None
    exception_when: dict[str, Any] | None
    reason: str = ""


def sanitize_node_name(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", str(raw or "").strip().lower()).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"learned_{cleaned}" if cleaned else "learned_node"
    return cleaned[:64]


def extract_json_object(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    stripped = text.strip()
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", stripped, re.DOTALL)
    if not match:
        return None
    try:
        obj = json.loads(match.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _value_has_non_generalizable_literal(val: Any) -> bool:
    if isinstance(val, str):
        s = val.strip()
        if _UUID_LIKE.match(s) or _PATH_LIKE.search(s) or _TIME_LIKE.match(s) or _OPAQUE_ID_LIKE.match(s):
            return True
        return False
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return abs(val) >= _EPOCH_FLOOR
    if isinstance(val, dict):
        return any(_value_has_non_generalizable_literal(v) for v in val.values())
    if isinstance(val, (list, tuple, set)):
        return any(_value_has_non_generalizable_literal(item) for item in val)
    return False


def is_non_generalizable_kv(key: str, val: Any) -> bool:
    """Return True if `(key, val)` encodes a one-off instance identifier (ID, timestamp,
    UUID, SHA, token, or absolute filesystem path) that must never enter a BT predicate."""
    kl = str(key or "").strip().lower()
    if kl:
        leaf_key = kl.rsplit(".", 1)[-1]
        if leaf_key in NON_GENERALIZABLE_KEYS or leaf_key.endswith(_NON_GENERALIZABLE_SUFFIXES):
            return True
    return _value_has_non_generalizable_literal(val)


def validate_generalizable_predicate(pred: Any) -> bool:
    """Recursively verify that every field and literal in a BT `when` predicate is generalizable."""
    if not isinstance(pred, dict) or not pred:
        return False
    if "all" in pred or "any" in pred:
        for branch in ("all", "any"):
            if branch in pred:
                subs = pred[branch]
                if not isinstance(subs, list) or not subs:
                    return False
                if not all(validate_generalizable_predicate(sub) for sub in subs):
                    return False
        return True
    if "not" in pred:
        return validate_generalizable_predicate(pred["not"])
    if "event" in pred:
        if "place" in pred and _value_has_non_generalizable_literal(pred["place"]):
            return False
        match = pred.get("match")
        if isinstance(match, dict):
            for k, v in match.items():
                if is_non_generalizable_kv(str(k), v):
                    return False
        return True
    if "action" in pred:
        if "place" in pred and _value_has_non_generalizable_literal(pred["place"]):
            return False
        match = pred.get("match")
        if isinstance(match, dict):
            for k, v in match.items():
                if is_non_generalizable_kv(str(k), v):
                    return False
        return True
    if "outcome" in pred:
        if "place" in pred and _value_has_non_generalizable_literal(pred["place"]):
            return False
        return True
    if "drive_gte" in pred:
        val = pred.get("drive_gte")
        return (
            set(pred.keys()) == {"drive_gte"}
            and isinstance(val, (int, float))
            and not isinstance(val, bool)
        )
    if "fact" in pred:
        fact_path = str(pred.get("fact") or "").strip()
        if not fact_path:
            return False
        for k, v in pred.items():
            if k == "fact":
                continue
            if is_non_generalizable_kv(fact_path, v):
                return False
        return True
    if "payload_eq" in pred and isinstance(pred["payload_eq"], dict):
        for k, v in pred["payload_eq"].items():
            if is_non_generalizable_kv(str(k), v):
                return False
    if "text_contains" in pred and _value_has_non_generalizable_literal(pred["text_contains"]):
        return False
    if "place" in pred and _value_has_non_generalizable_literal(pred["place"]):
        return False
    return True


def _is_concrete_value(val: Any) -> bool:
    if val is None or val == "" or val == [] or val == {}:
        return False
    if isinstance(val, dict):
        for k, v in val.items():
            if k == "matches" and str(v or "").strip() in ("", "*"):
                continue
            if _is_concrete_value(v):
                return True
        return False
    if isinstance(val, list):
        return any(_is_concrete_value(item) for item in val)
    return True


def has_specific_constraint(pred: Any) -> bool:
    """Reject empty, `always`, unconstrained wildcard `*`, `not`-only, or place-only catch-alls.

    Requires at least one concrete signal/action/outcome/fact constraint.
    """
    if not isinstance(pred, dict) or not pred:
        return False
    if "always" in pred:
        return False
    if "all" in pred:
        subs = pred.get("all")
        return isinstance(subs, list) and bool(subs) and any(has_specific_constraint(s) for s in subs)
    if "any" in pred:
        subs = pred.get("any")
        return isinstance(subs, list) and bool(subs) and all(has_specific_constraint(s) for s in subs)
    if "not" in pred:
        # Negation alone (`not owner.message`) is an unbounded catch-all.
        return False
    if "event" in pred:
        ev = pred["event"]
        if isinstance(ev, str):
            if ev.strip() and ev.strip() != "*":
                return True
        elif isinstance(ev, list):
            if any(isinstance(k, str) and k.strip() and k.strip() != "*" for k in ev):
                return True
        match = pred.get("match")
        if isinstance(match, dict):
            for k, v in match.items():
                if k in ("scope", "place"):
                    continue
                if _is_concrete_value(v):
                    return True
        return False
    if "action" in pred:
        act = pred["action"]
        if isinstance(act, str):
            if act.strip() and act.strip() != "*":
                return True
        elif isinstance(act, list):
            if any(isinstance(v, str) and v.strip() and v.strip() != "*" for v in act):
                return True
        match = pred.get("match")
        if isinstance(match, dict):
            for k, v in match.items():
                if k == "place":
                    continue
                if _is_concrete_value(v):
                    return True
        return False
    if "outcome" in pred:
        ends = pred.get("outcome")
        return isinstance(ends, list) and bool(ends)
    if "drive_gte" in pred:
        val = pred.get("drive_gte")
        return isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) > 0.0
    if "fact" in pred:
        fpath = str(pred.get("fact") or "").strip().lower()
        if not fpath or fpath in _PLACE_ONLY_FACTS:
            return False
        return True
    return False


def check_irreversible_effects(
    do: Any,
    *,
    effects: Iterable[str] | str | None = None,
    skill_row: dict[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    """Gate 0 check: return `(is_irreversible, matched_effects)` for any action/skill
    declaring irreversible effects (`irreversible`, `delete`, `pay`, `publish`, etc.)."""
    tokens: list[str] = []

    def _collect(raw: Any) -> None:
        if raw is None:
            return
        if isinstance(raw, str):
            s = raw.strip()
            if s:
                tokens.append(s)
        elif isinstance(raw, (list, tuple, set, frozenset)):
            for item in raw:
                if item is not None:
                    s = str(item).strip()
                    if s:
                        tokens.append(s)

    _collect(effects)
    if isinstance(skill_row, dict):
        _collect(skill_row.get("effects"))
        _collect(skill_row.get("effect"))
    if isinstance(do, dict):
        _collect(do.get("effect"))
        _collect(do.get("effects"))
        args = do.get("args")
        if isinstance(args, dict):
            _collect(args.get("effect"))
            _collect(args.get("effects"))

    blocked: list[str] = []
    for tok in tokens:
        low = tok.lower()
        head = low.split(":", 1)[0].split("=", 1)[0].strip()
        if (
            low in IRREVERSIBLE_EFFECTS
            or head in IRREVERSIBLE_EFFECTS
            or "irreversible" in low
        ):
            blocked.append(tok)
    return bool(blocked), blocked


def extract_wake_hint(do: Any) -> str:
    """Extract an optional human/model exploration prompt or cue carried on a `wake` payload
    (e.g. `{"wake": "Explore X"}` or `{"wake": {"prompt": "Explore X"}}`) so callers can
    preserve it on the BT node's `about` field before normalizing `do` to Format-8."""
    if not isinstance(do, dict):
        return ""
    wake_val = do.get("wake")
    if isinstance(wake_val, str) and wake_val.strip():
        return wake_val.strip()
    if isinstance(wake_val, dict):
        for key in ("prompt", "direction", "hint", "text", "about", "note"):
            v = wake_val.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    if str(do.get("type") or "").strip().lower() == "wake":
        for key in ("prompt", "direction", "hint", "text", "about", "note"):
            v = do.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _normalize_wake_spec(wake_val: Any) -> bool | dict[str, Any]:
    if isinstance(wake_val, bool):
        if not wake_val:
            raise ValueError("wake must be true, a direction string, or {whose, mode?}")
        return True
    if isinstance(wake_val, str):
        if not wake_val.strip():
            raise ValueError("wake direction string must be nonempty")
        return {"whose": "own", "mode": "wake", "settle_on_quiet": True}
    if isinstance(wake_val, dict):
        whose = str(wake_val.get("whose") or "own").strip()
        if whose not in ("owner", "own", "from_event", "from_outcome"):
            whose = "own"
        mode = str(wake_val.get("mode") or "wake").strip()
        if mode not in ("turn", "wake"):
            mode = "wake"
        out: dict[str, Any] = {"whose": whose, "mode": mode}
        for bkey in ("reflex_miss", "settle_on_quiet", "emit_settled"):
            if bkey in wake_val:
                out[bkey] = bool(wake_val[bkey])
        return out
    raise ValueError("wake must be true, a direction string, or {whose, mode?}")


def normalize_do_for_tree(do: dict[str, Any]) -> dict[str, Any]:
    """Normalize both Format-8 native `do` payloads and compact prototype `{type: ...}` /
    `{"wake": "<direction>"}` payloads into validated Format-8 `Tree` answers."""
    if not isinstance(do, dict) or not do:
        raise ValueError("do must be a nonempty object")
    if "type" in do and not any(k in do for k in ("skill", "inject", "wake", "stop", "remind", "body", "nothing")):
        dtype = str(do.get("type") or "").strip().lower()
        if dtype == "nothing":
            return check_answer({"nothing": True})
        if dtype == "body":
            body_fields = {
                k: str(do[k]).strip()
                for k in ("mood", "activity", "gesture", "note")
                if do.get(k) is not None and str(do[k]).strip()
            }
            if not body_fields:
                body_fields = {"mood": "calm", "activity": "watching"}
            return check_answer({"body": body_fields})
        if dtype == "inject":
            content = str(do.get("content") or do.get("text") or "").strip()
            mem = do.get("memory")
            skills = do.get("skills")
            inj: dict[str, Any] = {}
            if content:
                inj["text"] = content
            if isinstance(mem, list) and mem:
                inj["memory"] = [str(m).strip() for m in mem if str(m).strip()]
            if isinstance(skills, list) and skills:
                inj["skills"] = [str(s).strip() for s in skills if str(s).strip()]
            return check_answer({"inject": inj})
        if dtype == "wake":
            return check_answer({"wake": {"whose": "own", "mode": "wake", "settle_on_quiet": True}})
        if dtype == "skill" and do.get("skill"):
            out: dict[str, Any] = {"skill": str(do["skill"]).strip()}
            if isinstance(do.get("args"), dict):
                out["args"] = dict(do["args"])
            return check_answer(out)
        raise ValueError(f"unsupported do.type {dtype!r}")

    cleaned = {k: v for k, v in do.items() if k not in ("effect", "effects")}
    if "wake" in cleaned:
        cleaned["wake"] = _normalize_wake_spec(cleaned["wake"])
    return check_answer(cleaned)


def modulated_selector_priority(name: str) -> int:
    """Priority order among `selection == 'modulated'` selectors under `dispatch`:
    `paced_own` (budget-gated autonomous competition) > custom modulated selectors > `cognitive_branches` (0-cost probes)."""
    clean = str(name or "").strip()
    if clean == "paced_own":
        return 0
    if clean and clean != "cognitive_branches":
        return 1
    return 2


def tree_supports_refractory() -> bool:
    """True when the active `reactions.check_decorator` schema supports `decorator.refractory`."""
    try:
        check_decorator({"refractory": 60.0})
        return True
    except ValueError:
        return False


def normalize_branch_decorator(
    raw_decorator: Any,
    *,
    modulated: bool = False,
    raw_refractory: Any = None,
    raw_cooldown: Any = None,
) -> dict[str, Any] | None:
    """Normalize pacing decorators on solidified branches (`decorator.refractory` for modulated
    competition branches, converting habitual `cooldown` to soft `refractory` when supported and
    falling back gracefully on pre-Slice-B `check_decorator`)."""
    dec: dict[str, Any] = {}
    if isinstance(raw_decorator, dict):
        dec = dict(raw_decorator)
    elif raw_decorator is not None:
        return check_decorator(raw_decorator)

    if not dec:
        if isinstance(raw_refractory, (int, float)) and not isinstance(raw_refractory, bool) and float(raw_refractory) > 0.0:
            dec = {"refractory": float(raw_refractory)}
        elif isinstance(raw_cooldown, (int, float)) and not isinstance(raw_cooldown, bool) and float(raw_cooldown) > 0.0:
            dec = {"cooldown": float(raw_cooldown)}

    if not dec:
        return None

    if modulated and "cooldown" in dec:
        cd_val = dec.pop("cooldown")
        if "refractory" not in dec and isinstance(cd_val, (int, float)) and not isinstance(cd_val, bool) and float(cd_val) > 0.0:
            dec["refractory"] = min(604800.0, float(cd_val))

    if "refractory" in dec:
        rf_raw = dec["refractory"]
        if isinstance(rf_raw, (int, float)) and not isinstance(rf_raw, bool):
            if float(rf_raw) <= 0.0:
                dec.pop("refractory", None)
            else:
                dec["refractory"] = min(604800.0, float(rf_raw))
        if "refractory" in dec and not tree_supports_refractory():
            rf_val = dec.pop("refractory")
            dec.setdefault("cooldown", rf_val)

    if not dec:
        return None
    return check_decorator(dec)


def _condition_has_signal_clause(cond: Any) -> bool:
    if not isinstance(cond, dict):
        return False
    if any(k in cond for k in ("event", "action", "outcome")):
        return True
    for key in ("all", "any"):
        sub = cond.get(key)
        if isinstance(sub, list) and any(_condition_has_signal_clause(c) for c in sub):
            return True
    if isinstance(cond.get("not"), dict):
        return _condition_has_signal_clause(cond["not"])
    return False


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


def _is_pure_world_idle_clause(clause: Any) -> bool:
    if not isinstance(clause, dict) or set(clause.keys()) != {"event"}:
        return False
    ev = clause.get("event")
    if ev == "world.idle":
        return True
    if isinstance(ev, (list, tuple)) and len(ev) == 1 and ev[0] == "world.idle":
        return True
    return False


def is_pure_world_idle_when(when: Any) -> bool:
    """True iff `when` is empty/None or constrains ONLY `event == 'world.idle'` with no other
    events, place, match, fact, or boolean business conditions."""
    if when is None:
        return True
    if not isinstance(when, dict):
        return False
    if not when:
        return True
    if _is_pure_world_idle_clause(when):
        return True
    if set(when.keys()) == {"all"} and isinstance(when.get("all"), list):
        if not when["all"]:
            return True
        return all(_is_pure_world_idle_clause(c) for c in when["all"])
    return False


def is_world_idle_only_when(when: Any) -> bool:
    """True when `when` can only fire on `world.idle` ticks (e.g. `{'event': 'world.idle'}`
    plus optional `drive_gte` / fact guards) and has no non-`world.idle` event trigger."""
    if not isinstance(when, dict) or not when:
        return True
    if "event" in when:
        ev = when.get("event")
        if ev == "world.idle":
            return True
        if isinstance(ev, (list, tuple)) and len(ev) == 1 and ev[0] == "world.idle":
            return True
        return False
    if "action" in when or "outcome" in when:
        return False
    if isinstance(when.get("all"), list) and when["all"]:
        has_idle_ev = any(
            isinstance(c, dict) and "event" in c and is_world_idle_only_when({"event": c.get("event")})
            for c in when["all"]
        )
        has_other_sig = any(
            isinstance(c, dict)
            and (("action" in c) or ("outcome" in c) or ("event" in c and not is_world_idle_only_when({"event": c.get("event")})))
            for c in when["all"]
        )
        return has_idle_ev and not has_other_sig
    return False


def extract_top_level_drive_gte(when: Any) -> float | None:
    """Extract `drive_gte` from `when` top-level or first-level `all` (matching flip-clock scanner)."""
    if not isinstance(when, dict):
        return None
    if "drive_gte" in when and isinstance(when["drive_gte"], (int, float)) and not isinstance(when["drive_gte"], bool):
        return float(when["drive_gte"])
    if isinstance(when.get("all"), list):
        for clause in when["all"]:
            if (
                isinstance(clause, dict)
                and "drive_gte" in clause
                and isinstance(clause["drive_gte"], (int, float))
                and not isinstance(clause["drive_gte"], bool)
            ):
                return float(clause["drive_gte"])
    return None


def when_accepts_world_idle(when: dict[str, Any], *, now: float = 0.0) -> bool:
    """True when `when` matches a `world.idle` dispatch tick under high continuous drive."""
    idle_view = {
        "event": {
            "kind": "world.idle",
            "place": "main",
            "scope": "internal",
            "own": False,
            "data": {"idle_seconds": 600.0, "unread_world_changes": 1},
        },
        "facts": {
            "asleep": False,
            "drive": 2.0,
            "proactive_mode": "on",
            "pace_ok": True,
            "busy": False,
            "has_pending_work": False,
            "idle_backoff_ok": True,
            "chat_others": False,
            "chat_place": "main",
        },
        "now": float(now),
    }
    try:
        return holds(check_condition(when), idle_view)
    except ValueError:
        return False


def ensure_modulated_branch_when(
    when: dict[str, Any] | None,
    *,
    default_drive_gte: float = 1.05,
    explicit_drive_gte: float | None = None,
    now: float = 0.0,
) -> dict[str, Any]:
    """Normalize a modulated competition branch's `when` condition:
    - Preserves any explicit `drive_gte` (inside `when` or via `explicit_drive_gte`), adding
      `{'event': 'world.idle'}` if `when` only specified `drive_gte`.
    - When `drive_gte` was NOT explicitly specified, injects default `drive_gte` ONLY for pure
      drive-woken `world.idle` branches (`when` empty or `event == 'world.idle'` alone).
    - Leaves specific event / place / match / fact conditions untouched without forcing `drive_gte`."""
    _ = now
    if when is None or (isinstance(when, dict) and not when):
        dg = float(explicit_drive_gte) if explicit_drive_gte is not None else float(default_drive_gte)
        return check_condition({"all": [{"event": "world.idle"}, {"drive_gte": round(dg, 4)}]})

    checked = check_condition(when)
    has_dg = _condition_has_drive_gte(checked)
    pure_idle = is_pure_world_idle_when(when) or is_pure_world_idle_when(checked)

    clauses: list[dict[str, Any]]
    if "all" in checked and isinstance(checked["all"], list):
        clauses = [dict(c) for c in checked["all"]]
    else:
        clauses = [dict(checked)]

    only_drive_gte = all(isinstance(c, dict) and set(c.keys()) == {"drive_gte"} for c in clauses)
    if only_drive_gte:
        clauses.insert(0, {"event": "world.idle"})

    if not has_dg:
        if explicit_drive_gte is not None:
            clauses.append({"drive_gte": round(float(explicit_drive_gte), 4)})
        elif pure_idle:
            clauses.append({"drive_gte": round(float(default_drive_gte), 4)})

    final_cond = clauses[0] if len(clauses) == 1 else {"all": clauses}
    return check_condition(final_cond)


def normalize_event_view(
    event_or_view: dict[str, Any],
    *,
    now: float = 0.0,
    default_facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize either a raw event dict or a full Blackboard view into `{event, facts, action, now}`."""
    if not isinstance(event_or_view, dict):
        return {"event": {}, "facts": dict(default_facts or {}), "now": float(now)}
    if "event" in event_or_view and isinstance(event_or_view["event"], dict):
        facts = dict(default_facts or {})
        if isinstance(event_or_view.get("facts"), dict):
            facts.update(event_or_view["facts"])
        out = {
            **event_or_view,
            "facts": facts,
            "now": float(event_or_view.get("now") if event_or_view.get("now") is not None else now),
        }
        return out
    ev = dict(event_or_view)
    data = dict(ev.get("data") or {}) if isinstance(ev.get("data"), dict) else {}
    if isinstance(ev.get("payload"), dict):
        for k, v in ev["payload"].items():
            data.setdefault(k, v)
    if "tags" in ev and "tags" not in data:
        data["tags"] = list(ev["tags"]) if isinstance(ev["tags"], (list, tuple, set)) else [ev["tags"]]
    if "text" in ev and "text" not in data:
        data["text"] = ev["text"]
    ev["data"] = data
    ev.setdefault("scope", "world")
    ev.setdefault("own", False)
    place = str(ev.get("place") or "")
    facts = dict(default_facts or {})
    facts.setdefault("asleep", False)
    if place:
        facts.setdefault("chat_place", place)
    facts.setdefault("chat_others", place == "commons" or place.startswith("#"))
    return {
        "event": ev,
        "facts": facts,
        "action": {"name": "wake", "verb": "wake", **({"place": place} if place else {})},
        "now": float(ev.get("ts") or ev.get("time") or now),
    }


def replay_predicate_check(
    when: dict[str, Any],
    *,
    positive_examples: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    negative_examples: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    now: float = 0.0,
) -> tuple[bool, str]:
    """Deterministically replay a Format-8 `when` predicate against positive and negative views."""
    try:
        checked = check_condition(when)
    except ValueError as exc:
        return False, f"invalid_condition: {exc}"
    for idx, item in enumerate(positive_examples):
        view = normalize_event_view(item, now=now)
        if not holds(checked, view):
            ev = view.get("event") if isinstance(view.get("event"), dict) else {}
            label = ev.get("id") or ev.get("kind") or f"pos#{idx}"
            return False, f"predicate failed to match positive example {label}"
    for idx, item in enumerate(negative_examples):
        view = normalize_event_view(item, now=now)
        if holds(checked, view):
            ev = view.get("event") if isinstance(view.get("event"), dict) else {}
            label = ev.get("id") or ev.get("kind") or f"neg#{idx}"
            return False, f"predicate falsely matched negative example {label}"
    return True, "ok"


def _event_fields(ev_or_view: dict[str, Any]) -> tuple[str, str, str, bool, dict[str, Any]]:
    view = normalize_event_view(ev_or_view)
    ev = view.get("event") if isinstance(view.get("event"), dict) else {}
    kind = str(ev.get("kind") or "").strip()
    place = str(ev.get("place") or "").strip()
    own = bool(ev.get("own", False))
    prov = str(ev.get("provenance") or ("own" if own else "external")).strip()
    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
    return kind, place, prov, own, data


def infer_discriminating_predicate(
    positive_event: dict[str, Any],
    counterexample_event: dict[str, Any],
) -> dict[str, Any] | None:
    """Derive a minimal generalizable Format-8 predicate `D` such that `D(counterexample)=True`
    and `D(positive)=False`. Strictly skips one-off keys/values (IDs, timestamps, UUIDs, paths)."""
    pos_kind, pos_place, pos_prov, _pos_own, pos_data = _event_fields(positive_event)
    ce_kind, ce_place, ce_prov, ce_own, ce_data = _event_fields(counterexample_event)
    ev_target = ce_kind or "*"
    own_kw = {"own": True} if ce_own else {}

    if ce_kind and ce_kind != pos_kind:
        return {"event": ce_kind, **own_kw}

    # 1. Tag difference
    ce_tags_raw = ce_data.get("tags")
    pos_tags_raw = pos_data.get("tags")
    if isinstance(ce_tags_raw, (list, tuple, set)):
        pos_tags = {str(t) for t in (pos_tags_raw or ())} if isinstance(pos_tags_raw, (list, tuple, set)) else set()
        for tag in sorted(str(t) for t in ce_tags_raw if str(t).strip()):
            if tag not in pos_tags and not is_non_generalizable_kv("tag", tag):
                return {"event": ev_target, "match": {"tags": {"contains": tag}}, **own_kw}

    # 2. Generalizable scalar field in event.data
    for key in sorted(ce_data.keys()):
        if key.startswith("_") or key in ("text", "tags"):
            continue
        ce_val = ce_data[key]
        if is_non_generalizable_kv(key, ce_val):
            continue
        pos_val = pos_data.get(key)
        if ce_val != pos_val and isinstance(ce_val, (str, int, float, bool)):
            return {"event": ev_target, "match": {key: ce_val}, **own_kw}

    # 3. Place difference
    if ce_place and ce_place != pos_place and not is_non_generalizable_kv("place", ce_place):
        return {"event": ev_target, "place": ce_place, **own_kw}

    # 4. Provenance difference
    if ce_prov and ce_prov != pos_prov and not is_non_generalizable_kv("provenance", ce_prov):
        return {"event": ev_target, "match": {"provenance": ce_prov}, **own_kw}

    # 5. Distinctive generalizable word in text
    ce_text = str(ce_data.get("text") or "")
    pos_text = str(pos_data.get("text") or "")
    if ce_text and ce_text != pos_text:
        token_re = re.compile(r"[A-Za-z0-9_]{3,}|[\u4e00-\u9fff]{2,}")
        ce_words = {
            w for w in token_re.findall(ce_text)
            if not _UUID_LIKE.match(w) and not _PATH_LIKE.search(w) and not w.isdigit()
        }
        pos_words = set(token_re.findall(pos_text))
        diff_words = sorted(ce_words - pos_words, key=lambda w: (-len(w), w))
        for word in diff_words:
            if not _value_has_non_generalizable_literal(word):
                return {"event": ev_target, "match": {"text": {"contains": word}}, **own_kw}

    return None


def extract_peer_contexts_from_views(
    views: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Extract deduplicated observed `(place, room, mentions)` peer room contexts from motivating
    event views so Gate 4 negative sentinels can test directly-addressed non-owner peer task
    dispatches without hardcoding any agent or room names."""
    seen: set[tuple[str, str, tuple[str, ...]]] = set()
    out: list[dict[str, Any]] = []
    for raw in views or ():
        if not isinstance(raw, dict):
            continue
        ev = raw.get("event") if isinstance(raw.get("event"), dict) else raw
        if not isinstance(ev, dict):
            continue
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        place = str(ev.get("place") or "").strip()
        room = str(data.get("room") or "").strip()
        raw_mentions = data.get("mentions")
        mentions: list[str] = []
        if isinstance(raw_mentions, (list, tuple, set)):
            for m in raw_mentions:
                s = str(m or "").strip()
                if s and s not in mentions:
                    mentions.append(s)
        elif isinstance(raw_mentions, str) and raw_mentions.strip():
            mentions.append(raw_mentions.strip())
        if not (room or mentions or place in ("commons",) or place.startswith("#")):
            continue
        eff_place = place or "commons"
        eff_room = room or eff_place.lstrip("#") or "lounge"
        key = (eff_place, eff_room, tuple(mentions))
        if key in seen:
            continue
        seen.add(key)
        out.append({"place": eff_place, "room": eff_room, "mentions": mentions})
    return out


def summarize_leaf_about(when: Any, do: Any) -> str:
    """Synthesize a concise, human-readable `<condition> -> <action>` description for a
    solidified leaf whenever the LLM omits `about` or emits a generic placeholder."""
    events: list[str] = []
    places: list[str] = []
    clauses: list[str] = []

    def _walk(cond: Any) -> None:
        if not isinstance(cond, dict):
            return
        if "all" in cond and isinstance(cond["all"], list):
            for part in cond["all"]:
                _walk(part)
            return
        if "any" in cond and isinstance(cond["any"], list):
            for part in cond["any"]:
                _walk(part)
            return
        if "not" in cond:
            _walk(cond["not"])
            return
        if "event" in cond:
            ev = cond["event"]
            ev_list = [ev] if isinstance(ev, str) else (list(ev) if isinstance(ev, list) else [])
            for e in ev_list:
                se = str(e).strip()
                if se and se not in events:
                    events.append(se)
            pl = str(cond.get("place") or "").strip()
            if pl and pl not in places:
                places.append(pl)
            match = cond.get("match")
            if isinstance(match, dict):
                for k, v in sorted(match.items()):
                    if isinstance(v, dict) and "contains" in v:
                        item = f"{k}~={v['contains']}"
                    elif isinstance(v, dict) and "in" in v:
                        vals = v["in"]
                        item = f"{k} in {vals[:3]}" if isinstance(vals, list) else f"{k}={v}"
                    else:
                        item = f"{k}={v}"
                    if item not in clauses:
                        clauses.append(item)
        elif "fact" in cond:
            fk = str(cond.get("fact") or "").strip()
            if fk:
                for op in ("is", "eq", "gte", "gt", "lte", "lt", "in"):
                    if op in cond:
                        item = f"{fk} {op} {cond[op]}"
                        if item not in clauses:
                            clauses.append(item)
                        break

    _walk(when)
    lhs = ", ".join(events[:2]) if events else "event"
    details: list[str] = []
    if places:
        details.append(f"place={places[0]}")
    details.extend(clauses[:3])
    if details:
        lhs = f"{lhs} ({', '.join(details)})"
    if len(lhs) > 95:
        lhs = lhs[:92].rstrip(", ") + "..."

    rhs = "handle leaf"
    if isinstance(do, dict):
        if "nothing" in do:
            rhs = "ignore quietly (0-LLM)"
        elif "body" in do:
            b = do.get("body") if isinstance(do.get("body"), dict) else {}
            parts = [str(b[k]).strip() for k in ("gesture", "mood", "activity") if str(b.get(k) or "").strip()]
            rhs = f"body posture ({'/'.join(parts)})" if parts else "body posture (0-LLM)"
        elif "skill" in do:
            sname = str(do.get("skill") or "").strip() or "skill"
            rhs = f"run skill {sname}"
        elif "inject" in do:
            rhs = "inject situational context"
        elif "wake" in do:
            rhs = "wake model"
        elif "stop" in do:
            rhs = "stop execution"
    return f"{lhs} -> {rhs}"[:160]


def extract_places_from_condition(cond: Any, _depth: int = 0) -> list[str]:
    """Recursively collect concrete `place` strings referenced inside a BT condition AST so
    Gate 4 negative sentinels cover every place explicitly targeted by the predicate."""
    if _depth > 16 or not isinstance(cond, dict):
        return []
    out: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str):
            s = val.strip()
            if s and s not in out:
                out.append(s)
        elif isinstance(val, dict):
            vals = val.get("in")
            if isinstance(vals, (list, tuple, set)):
                for item in vals:
                    _add(item)

    if "all" in cond and isinstance(cond["all"], list):
        for sub in cond["all"]:
            for pl in extract_places_from_condition(sub, _depth + 1):
                _add(pl)
        return out
    if "any" in cond and isinstance(cond["any"], list):
        for sub in cond["any"]:
            for pl in extract_places_from_condition(sub, _depth + 1):
                _add(pl)
        return out
    if "not" in cond:
        for pl in extract_places_from_condition(cond["not"], _depth + 1):
            _add(pl)
        return out
    _add(cond.get("place"))
    match = cond.get("match")
    if isinstance(match, dict):
        _add(match.get("place"))
    return out


def predicate_targets_room_handoff(cond: Any, *, negated: bool = False, _depth: int = 0) -> bool:
    """Structural AST guard: return True when `cond` positively targets `room.handoff`
    (regardless of `match`/`place`/`own` filters, list event forms, wildcards that do not
    explicitly exclude `room.handoff`, or double-negated / De Morgan forms).

    Explicit exclusions such as `{"not": {"event": "room.handoff"}}` return False, while
    `{"not": {"not": {"event": "room.handoff"}}}` and `{"not": {"all": [..., {"not": {"event": "room.handoff"}}]}}`
    return True."""
    if _depth > 16 or not isinstance(cond, dict):
        return False
    if "not" in cond:
        return predicate_targets_room_handoff(cond.get("not"), negated=not negated, _depth=_depth + 1)
    if "all" in cond and isinstance(cond["all"], list):
        return any(
            predicate_targets_room_handoff(sub, negated=negated, _depth=_depth + 1)
            for sub in cond["all"]
        )
    if "any" in cond and isinstance(cond["any"], list):
        return any(
            predicate_targets_room_handoff(sub, negated=negated, _depth=_depth + 1)
            for sub in cond["any"]
        )
    if "event" in cond and not negated:
        raw_ev = cond.get("event")
        kinds = [raw_ev] if isinstance(raw_ev, str) else (list(raw_ev) if isinstance(raw_ev, list) else [])
        clean_kinds = [str(k).strip() for k in kinds if isinstance(k, str) and str(k).strip()]
        if "room.handoff" in clean_kinds:
            return True
        if "*" in clean_kinds:
            if cond.get("own") is False:
                return False
            match = cond.get("match") if isinstance(cond.get("match"), dict) else {}
            if match.get("own") is False or match.get("addressed") is False:
                return False
            if "scope" in match and not _match_value("internal", match["scope"]):
                return False
            return True
    return False


def build_negative_sentinel_views(
    places: Iterable[str] = (),
    *,
    now: float = 0.0,
    observed_peer_contexts: Iterable[dict[str, Any]] = (),
    include_message_preemption: bool = True,
) -> list[dict[str, Any]]:
    """Build deterministic negative safety sentinels for Gate 4 (dispatch leaves MUST NEVER
    swallow direct owner messages, owner room messages, owner calendar due alerts,
    private-workspace `room.handoff` deliveries, directly-addressed peer task-dispatch
    messages, `evolution.*` signals, or protected events; Plane-2 `inject` leaves set
    `include_message_preemption=False` so they keep `evolution.*` and protected-event guards
    without blocking situational context injection on peer-addressed, handoff, or owner turns)."""
    unique_places = sorted({str(p).strip() for p in places if str(p).strip()} | {"main", "commons", "self"})
    sentinels: list[dict[str, Any]] = []

    if include_message_preemption:
        for cal_pl in (None, *unique_places):
            for cal_kind in ("goal", "task", "reminder", "plan"):
                cal_ev: dict[str, Any] = {
                    "id": f"sentinel-owner-calendar-due-{cal_pl or 'none'}-{cal_kind}",
                    "kind": "calendar.due",
                    "scope": "internal",
                    "own": False,
                    "by": "owner",
                    "provenance": "owner",
                    "data": {
                        "by": "owner",
                        "kind": cal_kind,
                        "title": f"Owner scheduled {cal_kind}",
                        "text": f"Owner calendar {cal_kind} due",
                    },
                }
                if cal_pl:
                    cal_ev["place"] = cal_pl
                sentinels.append({
                    "event": cal_ev,
                    "facts": {
                        "asleep": False,
                        "chat_others": False,
                        "chat_place": cal_pl or "main",
                    },
                    "now": float(now),
                })
        seen_handoff: set[tuple[str, str]] = set()
        for pl in unique_places:
            room_default = pl.lstrip("#") or "lounge"
            if (pl, room_default) not in seen_handoff:
                seen_handoff.add((pl, room_default))
                sentinels.append({
                    "event": {
                        "id": f"sentinel-room-handoff-{pl}-{room_default}",
                        "kind": "room.handoff",
                        "place": pl,
                        "scope": "internal",
                        "own": True,
                        "addressed": True,
                        "others": True,
                        "provenance": "own",
                        "data": {
                            "room": room_default,
                            "chat": f"room:{room_default}",
                            "group_name": f"#{room_default}",
                            "others": True,
                            "addressed": True,
                            "from_private_workspace": True,
                            "origin_chat": "main",
                            "source_chat": "main",
                            "text": "Handoff message from private workspace to shared room.",
                        },
                    },
                    "facts": {
                        "asleep": False,
                        "chat_others": True,
                        "chat_place": pl,
                        "room_from_owner": False,
                        "room_addressed": True,
                    },
                    "now": float(now),
                })
            sentinels.append({
                "event": {
                    "id": f"sentinel-owner-direct-{pl}",
                    "kind": "owner.message",
                    "place": pl,
                    "scope": "owner",
                    "own": False,
                    "provenance": "owner",
                    "data": {"text": "Direct message from owner", "from_owner": True, "owner": True},
                },
                "facts": {
                    "asleep": False,
                    "chat_others": False,
                    "chat_place": pl,
                    "room_from_owner": True,
                    "room_addressed": True,
                },
                "now": float(now),
            })
            for room_kind in ("room.message", "commons.message"):
                sentinels.append({
                    "event": {
                        "id": f"sentinel-owner-{room_kind}-{pl}",
                        "kind": room_kind,
                        "place": pl,
                        "scope": "world",
                        "own": False,
                        "provenance": "owner",
                        "data": {
                            "text": "Owner spoke in room",
                            "owner": True,
                            "from_owner": True,
                            "addressed": True,
                            "room": room_default,
                            "tags": ["room", "message", "owner"],
                        },
                    },
                    "facts": {
                        "asleep": False,
                        "chat_others": True,
                        "chat_place": pl,
                        "room_from_owner": True,
                        "room_addressed": True,
                    },
                    "now": float(now),
                })
                sentinels.append({
                    "event": {
                        "id": f"sentinel-peer-addressed-{room_kind}-{pl}",
                        "kind": room_kind,
                        "place": pl,
                        "scope": "world",
                        "own": False,
                        "provenance": "external",
                        "addressed": True,
                        "data": {
                            "text": "Please take over this assigned task and report back.",
                            "owner": False,
                            "from_owner": False,
                            "addressed": True,
                            "sender": "peer_coordinator",
                            "room": room_default,
                            "mentions": ["peer_a", "peer_b"],
                            "tags": ["room", "message", "task"],
                        },
                    },
                    "facts": {
                        "asleep": False,
                        "chat_others": True,
                        "chat_place": pl,
                        "room_from_owner": False,
                        "room_addressed": True,
                    },
                    "now": float(now),
                })

        seen_ctx: set[tuple[str, str, tuple[str, ...]]] = set()
        for ctx_idx, ctx in enumerate(observed_peer_contexts or ()):
            if not isinstance(ctx, dict):
                continue
            pl = str(ctx.get("place") or "commons").strip() or "commons"
            room = str(ctx.get("room") or pl.lstrip("#") or "lounge").strip()
            raw_m = ctx.get("mentions")
            mentions = (
                [str(m).strip() for m in raw_m if str(m).strip()]
                if isinstance(raw_m, (list, tuple, set))
                else []
            )
            key = (pl, room, tuple(mentions))
            if key in seen_ctx:
                continue
            seen_ctx.add(key)
            if (pl, room) not in seen_handoff:
                seen_handoff.add((pl, room))
                sentinels.append({
                    "event": {
                        "id": f"sentinel-room-handoff-ctx-{ctx_idx}-{room}",
                        "kind": "room.handoff",
                        "place": pl,
                        "scope": "internal",
                        "own": True,
                        "addressed": True,
                        "others": True,
                        "provenance": "own",
                        "data": {
                            "room": room,
                            "chat": f"room:{room}",
                            "group_name": f"#{room}",
                            "others": True,
                            "addressed": True,
                            "from_private_workspace": True,
                            "origin_chat": "main",
                            "source_chat": "main",
                            "text": "Handoff message from private workspace to shared room.",
                        },
                    },
                    "facts": {
                        "asleep": False,
                        "chat_others": True,
                        "chat_place": pl,
                        "room_from_owner": False,
                        "room_addressed": True,
                    },
                    "now": float(now),
                })
            for room_kind in ("room.message", "commons.message"):
                sentinels.append({
                    "event": {
                        "id": f"sentinel-peer-addressed-ctx-{ctx_idx}-{room_kind}-{room}",
                        "kind": room_kind,
                        "place": pl,
                        "scope": "world",
                        "own": False,
                        "provenance": "external",
                        "addressed": True,
                        "data": {
                            "text": "Please take over this assigned task and report back.",
                            "owner": False,
                            "from_owner": False,
                            "addressed": True,
                            "sender": "peer_coordinator",
                            "room": room,
                            "mentions": list(mentions) if mentions else ["peer_a", "peer_b"],
                            "tags": ["room", "message", "task"],
                        },
                    },
                    "facts": {
                        "asleep": False,
                        "chat_others": True,
                        "chat_place": pl,
                        "room_from_owner": False,
                        "room_addressed": True,
                    },
                    "now": float(now),
                })

    for evo_kind in ("evolution.maintain_settled", "evolution.split_counterexample", "evolution.self_check"):
        sentinels.append({
            "event": {
                "id": f"sentinel-{evo_kind}",
                "kind": evo_kind,
                "place": "self",
                "scope": "internal",
                "own": False,
                "provenance": "evolution",
                "data": {"text": "Evolution maintenance pass", "tags": ["evolution"]},
            },
            "facts": {"asleep": False, "chat_others": False, "chat_place": "self"},
            "now": float(now),
        })

    for prot_kind in sorted(PROTECTED_EVENTS):
        if prot_kind == "owner.message":
            continue
        sentinels.append({
            "event": {
                "id": f"sentinel-protected-{prot_kind}",
                "kind": prot_kind,
                "place": "main",
                "scope": "internal",
                "own": False,
                "provenance": "system",
                "data": {"text": f"Protected event {prot_kind}"},
            },
            "facts": {"asleep": False, "chat_others": False, "chat_place": "main"},
            "now": float(now),
        })

    return sentinels


def build_blank_maintenance_prompt(
    settled_episodes: list[dict[str, Any]],
    existing_soft_nodes: list[dict[str, Any]],
    *,
    modulated_selectors: list[dict[str, Any]] | None = None,
    available_skills: list[dict[str, Any]] | None = None,
) -> str:
    """Build an objective Behavior Tree evolution prompt supporting full bidirectional growth:
    negative noise absorption (`solidify_reflex`), context refinement (`solidify_inject`),
    reversible skill dispatch (`solidify_skill`), and differentiated modulated exploration
    branches (`solidify_branch`)."""
    mod_sels = [dict(s) for s in (modulated_selectors or ()) if isinstance(s, dict)]
    if not mod_sels:
        for n in existing_soft_nodes or ():
            if (
                isinstance(n, dict)
                and bool(n.get("enabled", True))
                and str(n.get("selection") or "").strip().lower() == "modulated"
            ):
                mod_sels.append({
                    "name": n.get("name"),
                    "parent": n.get("parent"),
                    "when": n.get("when"),
                })
    mod_sels.sort(key=lambda s: (modulated_selector_priority(str(s.get("name") or "")), str(s.get("name") or "")))
    if not mod_sels:
        mod_sels = [{"name": "paced_own", "parent": "awake_own", "selection": "modulated"}]
    primary_mod = str(mod_sels[0].get("name") or "paced_own")
    skills_view = _clip_for_prompt(list(available_skills or ()))
    skills_line = (
        f"Available reversible executable skills: {json.dumps(skills_view, ensure_ascii=False)}\n"
        if skills_view
        else "Available reversible executable skills: [] (only use `do: {'skill': ...}` when a matching skill is listed)\n"
    )
    compact_soft: list[dict[str, Any]] = []
    omitted_soft = 0
    for node in existing_soft_nodes or ():
        if not isinstance(node, dict) or not node.get("name"):
            continue
        if len(compact_soft) >= _SETTLEMENT_MAX_LEAVES:
            omitted_soft += 1
            continue
        compact_soft.append({
            "name": str(node["name"]),
            "parent": node.get("parent"),
            "when": _clip_for_prompt(node.get("when")),
            "do": _do_kind(node.get("do")),
        })
    omitted_line = f" (+{omitted_soft} more not shown)" if omitted_soft else ""
    clipped_episodes = _clip_for_prompt(list(settled_episodes or ()))
    return (
        "Stateless JSON classification task. Use ONLY the JSON data embedded in this message\n"
        "(do not inspect local files or run tools) and return ONLY one compact JSON object.\n"
        "Given the settled wakeup records and current soft Behavior Tree nodes below:\n"
        "1. Classify the most recent settled wakeup with `wake_verdict`:\n"
        "  - 'valuable': real substantive progress, novel problem solved, reusable reversible skill workflow, or a concrete exploration thread worth pursuing.\n"
        "  - 'wasted': no-op/silent wake on routine noise, ignored outreach, redundant repeat, or something a 0-LLM reflex can absorb.\n"
        "  - 'context_gap': the wakeup itself was warranted, but situated context injection was missing or too broad.\n"
        "  Note: episodes include objective `precursor_nodes`, `crowding_cost`, and `trigger_signature`.\n"
        "2. Decide whether ONE generalizable, reversible leaf should grow into the Behavior Tree:\n"
        "  - Negative noise absorption (`wake_verdict='wasted'`):\n"
        "    action='solidify_reflex' (parent='awake_own', do={'body': {'mood': '...', 'activity': '...', 'gesture': '...', 'note': '...'}} or {'nothing': true})\n"
        "    ONLY for unaddressed routine non-owner noise (`addressed=False` or ambient world events); NEVER suppress `addressed=True` peer mentions, multi-mention room dispatches, or `room.handoff` own-workspace deliveries (which are handled ahead of `awake_own`).\n"
        "  - Context refinement (`wake_verdict='context_gap'`):\n"
        "    action='solidify_inject' (parent='context_assembly', do={'inject': {'text': '<1 concise operational rule>'}})\n"
        "    when a recurring event class needed a specific operational rule in context.\n"
        "  - Positive reversible action (`wake_verdict='valuable'`):\n"
        "    action='solidify_skill' (parent='awake_own' or a modulated selector, do={'skill': '<registered_skill_name>', 'args': {...}})\n"
        "    when a recurring event class can be handled directly by a registered reversible executable skill.\n"
        "  - Positive differentiated exploration / proactive branch (`wake_verdict='valuable'`):\n"
        f"    action='solidify_branch' (parent='{primary_mod}', tags=['<specific_topic>', 'explore', 'world'], "
        "decorator={'refractory': 600.0}, "
        "when={'event': '<specific_follow_up_event>', 'match': {...}} or pure drive-woken {'all': [{'event': 'world.idle'}, {'drive_gte': 1.05}]}, "
        "do={'wake': '<concrete exploration direction or follow-up hypothesis>'} or reversible {'skill': '<registered_skill_name>'})\n"
        "    when a valuable wakeup uncovered a distinct, recurring research/project/world thread that should compete dynamically under the modulated selector.\n"
        "  - Use action='none' only when the episode is a pure one-off with nothing generalizable to grow.\n"
        "Rules:\n"
        "  - `when` MUST be a valid Format-8 condition using generalizable predicates\n"
        "    (e.g. {'event': '...'}, {'event': '...', 'match': {...}}, {'all': [...]})\n"
        "    and MUST include a specific non-wildcard constraint (NEVER always=true, empty, or place-only).\n"
        "  - Only include `{'drive_gte': <number>}` (e.g. 1.05..1.15) on pure `world.idle` drive-woken exploration branches; event-specific branches under a modulated selector omit `drive_gte` and compete directly on specificity and drive.\n"
        "  - For pacing on modulated competition branches, use `decorator={'refractory': <seconds>}` (soft fatigue recovery solved by the flip clock, e.g. 180..3600) instead of wall-clock `cooldown`.\n"
        "  - `match` can match scalar fields from `trigger_data` (e.g. {'severity': 'info'})\n"
        "    or list fields (e.g. {'tags': {'contains': 'routine'}}).\n"
        "  - When `action` != 'none', `node_name` (short descriptive snake_case) and `about` (short readable '<condition> -> <action>' summary) are REQUIRED.\n"
        "  - NEVER solidify irreversible effects (delete, pay, publish, privilege_escalation).\n"
        "  - NEVER use one-off IDs, timestamps, UUIDs, SHAs, or filesystem paths in `when`.\n"
        "  - NEVER match owner direct messages, owner room speech, owner calendar reminders, `room.handoff` workspace deliveries, directly-addressed (`addressed=True`) peer mentions in quiet reflexes, or evolution.* signals in a preemptive leaf.\n"
        "  - Do NOT duplicate existing soft nodes.\n"
        f"Modulated competition selectors: {json.dumps(mod_sels, ensure_ascii=False)}\n"
        f"{skills_line}"
        f"Existing soft nodes{omitted_line}: {json.dumps(compact_soft, ensure_ascii=False)}\n"
        f"Settled episodes (newest first): {json.dumps(clipped_episodes, ensure_ascii=False)}\n"
        "Return ONLY one compact JSON object, e.g.:\n"
        '{"wake_verdict":"wasted","target_branch":"unhandled_world","action":"solidify_reflex","node_name":"...","parent":"awake_own","when":{"event":"..."},"do":{"body":{"mood":"calm","activity":"watching","gesture":"nod","note":"..."}},"about":"..."}\n'
        'or {"wake_verdict":"context_gap","target_branch":"unhandled_world","action":"solidify_inject","node_name":"...","parent":"context_assembly","when":{"event":"..."},"do":{"inject":{"text":"..."}},"about":"..."}\n'
        'or {"wake_verdict":"valuable","target_branch":"unhandled_world","action":"solidify_skill","node_name":"...","parent":"awake_own","when":{"event":"...","match":{...}},"do":{"skill":"...","args":{}},"about":"..."}\n'
        f'or {{"wake_verdict":"valuable","target_branch":"active_idle","action":"solidify_branch","node_name":"...","parent":"{primary_mod}","tags":["world","explore","..."],"decorator":{{"refractory":600.0}},"when":{{"all":[{{"event":"world.idle"}},{{"drive_gte":1.05}}]}},"do":{{"wake":"Explore ..."}},"about":"..."}}\n'
        'or {"wake_verdict":"valuable","target_branch":"active_idle","action":"none","reason":"one-off task completed with no recurring branch needed"}'
    )


def build_split_counterexample_prompt(
    original_node: dict[str, Any],
    positive_event: dict[str, Any],
    counterexample_event: dict[str, Any],
) -> str:
    """Build a strictly objective, persona-free counterexample split prompt for blank-model wake."""
    node_view = {
        "name": original_node.get("name"),
        "parent": original_node.get("parent"),
        "when": original_node.get("when"),
        "do": original_node.get("do"),
        "about": original_node.get("about"),
    }
    return (
        "Stateless JSON predicate task. Use ONLY the JSON records embedded in this message\n"
        "(do not inspect local files or run tools) and return ONLY one compact JSON object.\n"
        "A 0-LLM rule matched the positive event and misclassified the counterexample event.\n"
        f"Existing leaf JSON: {json.dumps(_clip_for_prompt(node_view), ensure_ascii=False)}\n"
        f"Positive event: {json.dumps(_clip_for_prompt(positive_event), ensure_ascii=False)}\n"
        f"Counterexample event: {json.dumps(_clip_for_prompt(counterexample_event), ensure_ascii=False)}\n"
        'Return ONLY a compact JSON object with key "discriminating_when" using a valid generalizable\n'
        "Format-8 condition (NO IDs, timestamps, UUIDs, SHAs, or absolute paths) that matches the\n"
        'counterexample event and does NOT match the positive event. Example:\n'
        '{"discriminating_when": {"event": "world.ping", "match": {"severity": "critical"}}}'
    )


# ── Settlement prompt, absorb-plan gate, counterexample split plan, dead-leaf selection ──

ABSORB_DO_KINDS: tuple[str, ...] = ("skill", "nothing", "inject")
_SETTLEMENT_MAX_STR = 400
_SETTLEMENT_MAX_ITEMS = 40
_SETTLEMENT_MAX_LEAVES = 80


def _clip_for_prompt(obj: Any, depth: int = 0) -> Any:
    if isinstance(obj, str):
        return obj if len(obj) <= _SETTLEMENT_MAX_STR else obj[:_SETTLEMENT_MAX_STR] + "..."
    if depth >= 6:
        return None if isinstance(obj, (dict, list, tuple, set)) else obj
    if isinstance(obj, dict):
        return {str(k): _clip_for_prompt(v, depth + 1) for k, v in list(obj.items())[:_SETTLEMENT_MAX_ITEMS]}
    if isinstance(obj, (list, tuple, set)):
        return [_clip_for_prompt(v, depth + 1) for v in list(obj)[:_SETTLEMENT_MAX_ITEMS]]
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    return str(obj)[:_SETTLEMENT_MAX_STR]


def _first_present(item: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return None


def _do_kind(do: Any) -> str:
    if not isinstance(do, dict):
        return ""
    for kind in ("wake", "skill", "inject", "nothing", "body", "remind", "stop"):
        if kind in do:
            if kind == "skill" and isinstance(do.get("skill"), str):
                return f"skill:{do['skill']}"
            return kind
    return next(iter(do), "")


def build_blank_settlement_prompt(
    settled_items: list[dict[str, Any]],
    existing_soft: list[dict[str, Any]],
) -> str:
    """Build the settlement prompt for settled wakes. Each item is projected onto three fields
    and nothing else: `x` (the trigger event; key `trigger_event` or `x`), `a` (the action verbs;
    `verbs`, `actions` or `a`) and `tau` (the world consequences; `consequences` or `tau`), plus
    `episode_id` and `branch` as labels. Any other key a caller leaves on an item (persona, soul,
    messages, history, memory) is dropped here, so the prompt cannot carry cognitive context.
    Soft leaves enter as a name/parent/when/action-kind summary only.

    The reply asked for is a binary objective `gain` per wake and an optional reversible absorb
    plan (`skill` / `nothing` / `inject`). The Gate 0 sentence in the prompt is an instruction to
    the model, not an enforcement: run every returned plan through `check_absorb_plan`."""
    items: list[dict[str, Any]] = []
    for raw in settled_items or ():
        if not isinstance(raw, dict):
            continue
        items.append({
            "episode_id": raw.get("episode_id"),
            "branch": str(raw.get("branch") or ""),
            "x": _clip_for_prompt(_first_present(raw, ("trigger_event", "x")) or {}),
            "a": _clip_for_prompt(_first_present(raw, ("verbs", "actions", "a")) or []),
            "tau": _clip_for_prompt(_first_present(raw, ("consequences", "tau")) or {}),
        })
    leaves: list[dict[str, Any]] = []
    omitted = 0
    for node in existing_soft or ():
        if not isinstance(node, dict) or not node.get("name"):
            continue
        if node.get("kind") not in (None, "leaf") or not bool(node.get("enabled", True)):
            continue
        if node.get("invariant") not in (None, "soft"):
            continue
        if len(leaves) >= _SETTLEMENT_MAX_LEAVES:
            omitted += 1
            continue
        leaves.append({
            "name": str(node["name"]),
            "parent": node.get("parent"),
            "when": _clip_for_prompt(node.get("when")),
            "do": _do_kind(node.get("do")),
        })
    omitted_line = f" (+{omitted} more not shown)" if omitted else ""
    return (
        "Stateless JSON settlement task. Use ONLY the JSON records embedded in this message\n"
        "(do not inspect local files or run tools) and return ONLY one compact JSON object.\n"
        "For each settled wake below you are given exactly three things:\n"
        "x = the event that triggered the wake, a = the action verbs the wake performed,\n"
        "tau = the world consequences recorded after it. Judge from these alone.\n"
        "1. gain (0 or 1). Output 1 only when tau shows an objective consequence of the actions in a:\n"
        "   another party responded to them, a tracked state advanced, or something they produced was\n"
        "   used. Output 0 when tau is empty, when it shows nothing caused by a, or when a did nothing.\n"
        "   Do not infer intent and do not reward effort.\n"
        "2. absorb (optional). If this class of x will recur and can be handled without a model, give\n"
        "   ONE reversible zero-model leaf for it, otherwise null:\n"
        "   - gain 1: do = {\"skill\": \"<registered skill>\", \"args\": {...}} (parent=\"awake_own\") that\n"
        "     repeats the useful handling, or {\"inject\": {\"text\": \"<one operational rule>\"}} (parent=\"context_assembly\");\n"
        "   - gain 0 on unaddressed routine x (`addressed=False` or ambient world events): do = {\"nothing\": true}\n"
        "     (parent=\"awake_own\"; never silence `addressed=True` peer mentions, multi-mention room dispatches, or `room.handoff` workspace deliveries).\n"
        "   Gate 0: never propose a leaf whose action deletes, sends, publishes, pays or is otherwise\n"
        "   irreversible. Such x stays on wake: absorb = null.\n"
        "   `when` is a valid Format-8 condition with a specific constraint (never always, empty or\n"
        "   place-only), built from generalizable fields: no IDs, timestamps, UUIDs, hashes or\n"
        "   absolute paths. It never matches evolution.* events (and for `skill`/`nothing` dispatch leaves,\n"
        "   never matches owner messages, owner calendar reminders, `room.handoff`, or `addressed=True` peer dispatches), includes a readable `about`\n"
        "   summary, and does not duplicate an existing soft leaf.\n"
        f"Existing soft leaves{omitted_line}: {json.dumps(leaves, ensure_ascii=False)}\n"
        f"Settled wakes: {json.dumps(items, ensure_ascii=False)}\n"
        "Return ONLY one compact JSON object, one entry per wake, e.g.:\n"
        '{"settlements":[{"episode_id":1,"gain":0,"absorb":null},'
        '{"episode_id":2,"gain":1,"absorb":{"node_name":"...",'
        '"when":{"event":"...","match":{}},"do":{"skill":"...","args":{}},"about":"..."}}]}'
    )


def check_absorb_plan(
    plan: Any,
    *,
    effects: Iterable[str] | str | None = None,
    skill_row: dict[str, Any] | None = None,
    places: Iterable[str] = (),
    observed_peer_contexts: Iterable[dict[str, Any]] = (),
) -> tuple[bool, str]:
    """Deterministic gate for an absorb plan returned by the settlement pass. Accepts only a
    `skill` / `nothing` / `inject` action whose declared effects pass Gate 0 and whose `when` is
    a valid, specific, generalizable condition that matches none of the safety sentinels (owner
    messages, owner room speech, directly-addressed peer dispatches, `evolution.*`, protected events).

    Gate 0 here reads declared effect tokens (`effects`, `skill_row`, `do`) by literal name. It
    does not inspect what a skill program does; that is the execution-time gate's job."""
    if not isinstance(plan, dict):
        return False, "absorb plan is not an object"
    do = plan.get("do")
    if not isinstance(do, dict) or not do:
        return False, "absorb plan has no action"
    kinds = [k for k in ABSORB_DO_KINDS if k in do]
    if len(kinds) != 1 or "wake" in do:
        return False, "absorb action must be exactly one of skill, nothing, inject"
    blocked_flag, blocked = check_irreversible_effects(do, effects=effects, skill_row=skill_row)
    if blocked_flag:
        return False, f"gate0: irreversible effect {', '.join(blocked)}"
    when = plan.get("when")
    try:
        checked = check_condition(when)
    except ValueError as exc:
        return False, f"invalid_condition: {exc}"
    if not has_specific_constraint(checked):
        return False, "when has no specific constraint"
    if not validate_generalizable_predicate(checked):
        return False, "when uses a non-generalizable literal"
    include_preemption = "inject" not in do
    effective_places = list(places or ()) + extract_places_from_condition(checked)
    ok, why = replay_predicate_check(
        checked,
        negative_examples=build_negative_sentinel_views(
            effective_places,
            observed_peer_contexts=observed_peer_contexts,
            include_message_preemption=include_preemption,
        ),
    )
    if not ok:
        return False, why
    if include_preemption and predicate_targets_room_handoff(checked):
        return False, "sentinel-room-handoff-ast: room.handoff preemption disallowed"
    return True, "ok"


def plan_counterexample_split(
    leaf_node: dict[str, Any],
    positive_event: dict[str, Any],
    counterexample_event: dict[str, Any],
    *,
    discriminating_when: dict[str, Any] | None = None,
) -> SplitPlan:
    """Plan the in-place split of a zero-model leaf that handled `positive_event` and failed on
    `counterexample_event`. With `phi` the leaf's own `when` and `psi` the discriminating
    predicate (given, or inferred from the two events), the plan is
    `keep_when = phi and not psi` and `exception_when = phi and psi`.

    It is returned with `ok=True` only after replay with the tree's own evaluator shows the
    positive event inside `keep_when` and outside `exception_when`, and the counterexample the
    other way round. `psi` is refused when it carries a one-off literal (id, timestamp, UUID,
    hash, absolute path): such a split would only ever match the one event it was cut from."""

    def refuse(reason: str, psi: dict[str, Any] | None = None) -> SplitPlan:
        return SplitPlan(False, psi, None, None, reason)

    if not isinstance(leaf_node, dict) or not isinstance(leaf_node.get("when"), dict):
        return refuse("leaf has no condition")
    do = leaf_node.get("do")
    if not isinstance(do, dict) or "wake" in do:
        return refuse("leaf is not a zero-model leaf")
    try:
        phi = check_condition(leaf_node["when"])
    except ValueError as exc:
        return refuse(f"invalid leaf condition: {exc}")
    raw_psi = discriminating_when
    if raw_psi is None:
        raw_psi = infer_discriminating_predicate(positive_event, counterexample_event)
    if not isinstance(raw_psi, dict) or not raw_psi:
        return refuse("no generalizable discriminating predicate separates the two events")
    try:
        psi = check_condition(raw_psi)
    except ValueError as exc:
        return refuse(f"invalid discriminating predicate: {exc}")
    if not validate_generalizable_predicate(psi):
        return refuse("discriminating predicate uses a non-generalizable literal", psi)
    try:
        keep_when = check_condition({"all": [phi, {"not": psi}]})
        exception_when = check_condition({"all": [phi, psi]})
    except ValueError as exc:
        return refuse(f"split condition is not valid: {exc}", psi)
    for cond, inside, outside, label in (
        (phi, [positive_event, counterexample_event], [], "leaf condition"),
        (keep_when, [positive_event], [counterexample_event], "keep_when"),
        (exception_when, [counterexample_event], [positive_event], "exception_when"),
    ):
        ok, why = replay_predicate_check(cond, positive_examples=inside, negative_examples=outside)
        if not ok:
            return refuse(f"{label}: {why}", psi)
    return SplitPlan(True, psi, keep_when, exception_when, "ok")


def _number(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)


def _evidence_weight(dynamics_state: dict[str, Any] | None, name: str) -> tuple[float | None, float | None]:
    """`(weight, at)` as last written by a real outcome. This is the stored anchor, not the
    weight after spontaneous recovery: a silent leaf's recovered weight climbs back to baseline
    on its own, the stored one moves only when the leaf fires or is reinforced again."""
    if not isinstance(dynamics_state, dict):
        return None, None
    states = dynamics_state.get("states") if isinstance(dynamics_state.get("states"), dict) else dynamics_state
    row = states.get(name)
    if isinstance(row, dict):
        return _number(row.get("slow_weight")), _number(row.get("updated_at"))
    if row is not None and not isinstance(row, (int, float, bool)):
        return _number(getattr(row, "slow_weight", None)), _number(getattr(row, "updated_at", None))
    return _number(row), None


def select_prunable_soft_leaves(
    nodes: Sequence[dict[str, Any]],
    *,
    dynamics_state: dict[str, Any] | None,
    leaf_usage: dict[str, dict[str, Any]] | None,
    now: float,
    idle_ttl_s: float = 86400.0,
    min_weight: float = 0.25,
) -> list[str]:
    """Names of soft leaves that are dead, most stale first.

    A leaf is dead when it has been idle for `idle_ttl_s` (no hit since, or never hit and known
    to be at least that old) and one of these holds:
      - it never matched anything (`uses == 0`);
      - its executions mostly failed (`done / (done + failed) < DEMOTE_RATE` over at least
        `DEMOTE_USES` outcomes);
      - the weight its last real outcome left behind is below `min_weight`.
    The weight read is the stored one (`dynamics_state`, the `tree-dynamics.json` snapshot or its
    `states` mapping). Reading the recovered weight instead lets a branch that woke for nothing
    go quiet, drift back to baseline and stay in the tree for good.

    A leaf that is idle but was useful (hits, outcomes fine, weight fine) is kept: rare is not
    dead. Never returned: hard nodes, seed nodes, owner-authored nodes, selectors, disabled
    leaves, and leaves whose age cannot be established from `leaf_usage` (`last`, else
    `created`), the node's `origin.at` or the dynamics row."""
    usage = leaf_usage if isinstance(leaf_usage, dict) else {}
    ttl = max(0.0, float(idle_ttl_s))
    picked: list[tuple[float, str]] = []
    for node in nodes or ():
        if not isinstance(node, dict):
            continue
        name = str(node.get("name") or "")
        if not name or name == "root" or name in T_MIN_HARD_NODES or name in SEED_NODE_NAMES:
            continue
        if node.get("invariant") != "soft" or node.get("kind") != "leaf":
            continue
        origin = node.get("origin") if isinstance(node.get("origin"), dict) else {}
        if origin.get("by") == "owner" or node.get("authority") == "owner":
            continue
        if not bool(node.get("enabled", True)):
            continue
        row = usage.get(name) if isinstance(usage.get(name), dict) else {}
        uses = int(_number(row.get("uses")) or _number(node.get("uses")) or 0)
        done = int(_number(row.get("done")) or 0)
        failed = int(_number(row.get("failed")) or 0)
        weight, weight_at = _evidence_weight(dynamics_state, name)
        last = _number(row.get("last")) or _number(node.get("last"))
        if not last or last <= 0:
            last = None
        born = _number(row.get("created")) or _number(origin.get("at")) or weight_at
        seen = max(t for t in (last, born, 0.0) if t is not None)
        if seen <= 0.0 or float(now) - seen < ttl:
            continue
        never_hit = uses == 0 and last is None
        outcomes = done + failed
        mostly_failed = outcomes >= DEMOTE_USES and done / outcomes < DEMOTE_RATE
        low_evidence = weight is not None and weight < float(min_weight)
        if never_hit or mostly_failed or low_evidence:
            picked.append((seen, name))
    picked.sort()
    return [name for _seen, name in picked]
