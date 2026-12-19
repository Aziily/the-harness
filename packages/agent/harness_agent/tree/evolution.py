"""Pure Behavior Tree evolution helpers: Gate 0 irreversible prohibition, generalizable
predicate filtering, counterexample discriminating-predicate inference, replay gates,
negative safety sentinels, and persona-free blank-model prompt construction.

All helpers in this module are pure stdlib + `harness_agent.tree.reactions` (no disk I/O
and no cognitive/persona state), consumed by `MaintenanceEngine` and `_LifeContextMixin`.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Iterable

from harness_agent.tree.reactions import (
    PROTECTED_EVENTS,
    check_answer,
    check_condition,
    holds,
)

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

# Gate 0: effects that are strictly barred from 1-shot solidification into 0-LLM reflexes.
IRREVERSIBLE_EFFECTS: frozenset[str] = frozenset({
    "irreversible",
    "delete",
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
        if _UUID_LIKE.match(s) or _PATH_LIKE.search(s):
            return True
        return False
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


def normalize_do_for_tree(do: dict[str, Any]) -> dict[str, Any]:
    """Normalize both Format-8 native `do` payloads and compact prototype `{type: ...}`
    payloads into validated Format-8 `Tree` answers (stripping non-BT effect metadata)."""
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
            return check_answer({"wake": {"whose": "own", "mode": "wake"}})
        if dtype == "skill" and do.get("skill"):
            out: dict[str, Any] = {"skill": str(do["skill"]).strip()}
            if isinstance(do.get("args"), dict):
                out["args"] = dict(do["args"])
            return check_answer(out)
        raise ValueError(f"unsupported do.type {dtype!r}")

    cleaned = {k: v for k, v in do.items() if k not in ("effect", "effects")}
    return check_answer(cleaned)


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


def build_negative_sentinel_views(
    places: Iterable[str] = (),
    *,
    now: float = 0.0,
) -> list[dict[str, Any]]:
    """Build deterministic negative safety sentinels for Gate 4 (reflex leaves MUST NEVER
    swallow direct owner messages, owner room messages, `evolution.*` signals, or protected events)."""
    unique_places = sorted({str(p).strip() for p in places if str(p).strip()} | {"main", "commons", "self"})
    sentinels: list[dict[str, Any]] = []

    for pl in unique_places:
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
                        "room": pl.lstrip("#") or "lounge",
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
) -> str:
    """Build a strictly objective, persona-free maintenance prompt for blank-model evolution."""
    return (
        "You are an objective, persona-free Behavior Tree maintenance engine.\n"
        "Inspect ONLY the resident's objective settled episodes below.\n"
        "1. Classify the most recent settled wakeup with `wake_verdict`:\n"
        "  - 'valuable': real substantive progress, novel problem solved, or genuine positive interaction that existing 0-LLM rules could not replace.\n"
        "  - 'wasted': no-op/silent wake on routine noise, ignored outreach, redundant repeat, or something a 0-LLM reflex can absorb.\n"
        "  - 'context_gap': the wakeup itself was warranted, but context injection was missing or too broad.\n"
        "  Note: episodes include objective `precursor_nodes` (recent 0-LLM/world nodes leading to the wake), `crowding_cost`, and `trigger_signature`.\n"
        "2. Decide if ONE generalizable, reversible leaf should be solidified into the Behavior Tree:\n"
        "  - Use action='solidify_reflex' (parent='awake_own', do={'body': {'mood': '...', 'activity': '...', 'gesture': '...', 'note': '...'}} or {'nothing': true})\n"
        "    ONLY when the resident deliberately stayed silent on a routine non-owner event class.\n"
        "  - Use action='solidify_inject' (parent='context_assembly', do={'inject': {'text': '<1 concise operational rule>'}})\n"
        "    when the resident completed a distinct, reusable workflow on a recurring event class.\n"
        "  - Use action='none' if nothing reusable or distinct should be added.\n"
        "Rules:\n"
        "  - `when` MUST be a valid Format-8 condition using generalizable predicates\n"
        "    (e.g. {'event': '...'}, {'event': '...', 'match': {...}}, {'all': [...]})\n"
        "    and MUST include a specific non-wildcard constraint (NEVER always=true, empty, or place-only).\n"
        "  - `match` can match scalar fields from `trigger_data` (e.g. {'severity': 'info'})\n"
        "    or list fields (e.g. {'tags': {'contains': 'routine'}}).\n"
        "  - When `action` is 'solidify_reflex' or 'solidify_inject', `node_name` is REQUIRED\n"
        "    (a short descriptive snake_case name).\n"
        "  - NEVER use one-off IDs, timestamps, UUIDs, SHAs, or filesystem paths in `when`.\n"
        "  - NEVER match owner messages, owner room speech, or evolution.* signals in a reflex leaf.\n"
        "  - Do NOT duplicate existing soft nodes.\n"
        f"Existing soft nodes: {json.dumps(existing_soft_nodes, ensure_ascii=False)}\n"
        f"Settled episodes (newest first): {json.dumps(settled_episodes, ensure_ascii=False)}\n"
        "Return ONLY one compact JSON object, e.g.:\n"
        '{"wake_verdict":"wasted","target_branch":"unhandled_world","action":"solidify_reflex","node_name":"...","parent":"awake_own","when":{"event":"..."},"do":{"body":{"mood":"calm","activity":"watching","gesture":"nod","note":"..."}},"about":"..."}\n'
        'or {"wake_verdict":"context_gap","target_branch":"unhandled_world","action":"solidify_inject","node_name":"...","parent":"context_assembly","when":{"event":"..."},"do":{"inject":{"text":"..."}},"about":"..."}\n'
        'or {"wake_verdict":"valuable","target_branch":"cognitive_world_probe","action":"none","reason":"..."}'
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
        "You are an objective, persona-free Behavior Tree maintenance pass.\n"
        "A solidified 0-LLM leaf succeeded on the positive event but failed on the counterexample event.\n"
        f"Existing leaf JSON: {json.dumps(node_view, ensure_ascii=False)}\n"
        f"Positive event: {json.dumps(positive_event, ensure_ascii=False)}\n"
        f"Counterexample event: {json.dumps(counterexample_event, ensure_ascii=False)}\n"
        'Return ONLY a compact JSON object with key "discriminating_when" using a valid generalizable\n'
        "Format-8 condition (NO IDs, timestamps, UUIDs, SHAs, or absolute paths) that matches the\n"
        'counterexample event and does NOT match the positive event. Example:\n'
        '{"discriminating_when": {"event": "world.ping", "match": {"severity": "critical"}}}'
    )
