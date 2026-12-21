"""Open object protocol and reversible DIY construction primitives (Ghost Bot v2 M1B).

Implements the domain-agnostic open object contract ``o = (entity, actions, vis, cap, view?)``
and reversible lifecycle primitives (``create``, ``test``, ``mount``, ``compose``,
``unmount``, ``invoke``) over ``WorldKernelPort`` using standard-library Python 3.11+
and ``harness.sdk`` atomic persistence helpers only.
"""
from __future__ import annotations

import ast
import contextlib
import copy
import hashlib
import html
import importlib
import json
import math
import re
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from harness.sdk import atomic_read_text, atomic_write, file_lock

SCHEMA = "open-objects-v2"

ENTITY_STATES: frozenset[str] = frozenset(
    {"fresh", "stale", "conflict", "unread", "busy", "blocked", "failed", "ok"}
)
CAP_TOKENS: frozenset[str] = frozenset({"read", "reversible", "irreversible"})
_EFFECT_RANK: dict[str, int] = {"read": 1, "reversible": 2, "irreversible": 3}

_MAX_ACTION_CODE_CHARS = 65_536
_DEFAULT_STEP_LIMIT = 50_000
_MAX_RANGE_SPAN = 20_000
_MAX_SEQ_REPEAT = 100_000
_MAX_SHIFT_BITS = 4_096
_MAX_EXP_RESULT_BITS = 16_384
_MAX_TRIVIAL_EXP = 1_000_000
_MAX_MUL_BITS = 32_768


@dataclass(frozen=True)
class _LocalEntity:
    """Isomorphic 11-attribute fallback Entity used when ``world_kernel`` is absent."""

    id: str
    kind: str
    version: int
    owner: str
    vis: tuple[str, ...]
    cap: frozenset[str]
    refs: tuple[str, ...]
    payload: dict[str, Any]
    state: str
    updated_at: float
    expires_at: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", str(self.id))
        object.__setattr__(self, "kind", str(self.kind))
        object.__setattr__(self, "version", int(self.version))
        object.__setattr__(self, "owner", str(self.owner))
        object.__setattr__(self, "vis", tuple(str(v) for v in self.vis))
        object.__setattr__(self, "cap", frozenset(str(c) for c in self.cap))
        object.__setattr__(self, "refs", tuple(str(r) for r in self.refs))
        object.__setattr__(self, "payload", copy.deepcopy(dict(self.payload)))
        object.__setattr__(self, "state", str(self.state))
        object.__setattr__(self, "updated_at", float(self.updated_at))
        object.__setattr__(
            self,
            "expires_at",
            None if self.expires_at is None else float(self.expires_at),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "version": int(self.version),
            "owner": self.owner,
            "vis": list(self.vis),
            "cap": sorted(self.cap),
            "refs": list(self.refs),
            "payload": copy.deepcopy(self.payload),
            "state": self.state,
            "updated_at": float(self.updated_at),
            "expires_at": None if self.expires_at is None else float(self.expires_at),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> _LocalEntity:
        if not isinstance(raw, Mapping):
            raise TypeError("Entity.from_dict expects a mapping")
        raw_payload = raw.get("payload")
        if raw_payload is None:
            payload_dict: dict[str, Any] = {}
        elif isinstance(raw_payload, Mapping):
            payload_dict = copy.deepcopy(dict(raw_payload))
        else:
            raise TypeError("Entity payload must be a mapping")
        return cls(
            id=str(raw["id"]),
            kind=str(raw["kind"]),
            version=int(raw.get("version", 1)),
            owner=str(raw["owner"]),
            vis=tuple(str(v) for v in (raw.get("vis") or ())),
            cap=frozenset(str(c) for c in (raw.get("cap") or ())),
            refs=tuple(str(r) for r in (raw.get("refs") or ())),
            payload=payload_dict,
            state=str(raw.get("state", "fresh")),
            updated_at=float(raw.get("updated_at", 0.0)),
            expires_at=None if raw.get("expires_at") is None else float(raw["expires_at"]),
        )


try:
    from harness_agent.places.world_kernel import (  # type: ignore[import-not-found]
        Entity as _ImportedKernelEntity,
    )
except ImportError:  # pragma: no cover - standalone M1B before M1A lands
    _ImportedKernelEntity = None

Entity: type[Any] = _ImportedKernelEntity if _ImportedKernelEntity is not None else _LocalEntity


def _resolve_entity_cls() -> type[Any]:
    """Return ``world_kernel.Entity`` whenever importable, else local 11-field ``Entity``."""
    if _ImportedKernelEntity is not None:
        return _ImportedKernelEntity
    with contextlib.suppress(ImportError):
        mod = importlib.import_module("harness_agent.places.world_kernel")
        candidate = getattr(mod, "Entity", None)
        if candidate is not None:
            return candidate
    return _LocalEntity


@runtime_checkable
class WorldKernelPort(Protocol):
    """Frozen structural port matching Milestone 1A ``WorldKernel``."""

    def create_entity(
        self,
        entity: Any,
        *,
        actor_id: str,
        allowed_vis: tuple[str, ...] | None = None,
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]: ...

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
        expires_at: Any = ...,
        vis: tuple[str, ...] | None = None,
        cap: frozenset[str] | None = None,
        effect: str = "reversible",
        cost: float = 0.0,
        branch_id: str = "",
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]: ...

    def remove_entity(
        self,
        entity_id: str,
        *,
        actor_id: str,
        expected_version: int | None = None,
        effect: str = "reversible",
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]: ...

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
    ) -> dict[str, Any]: ...

    def check_boundary(
        self,
        actor_id: str,
        *,
        target_id: str = "",
        target_vis: tuple[str, ...] = (),
        effect: str = "read",
        required_cap: frozenset[str] | None = None,
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]: ...

    def get_entity(self, entity_id: str) -> Any: ...

    def list_entities(
        self,
        *,
        kind: str | None = None,
        owner: str | None = None,
    ) -> list[Any]: ...

    def observe(self, actor_id: str) -> dict[str, Any]: ...


def _kernel_ok(res: Any) -> bool:
    """Interpret kernel port response dictionaries fail-closed."""
    if not isinstance(res, Mapping):
        return False
    if "ok" in res and not bool(res["ok"]):
        return False
    if "allowed" in res and not bool(res["allowed"]):
        return False
    if res.get("blocked") is True or res.get("conflict") is True:
        return False
    status = res.get("status")
    if isinstance(status, str) and status.lower() in {
        "blocked",
        "conflict",
        "error",
        "failed",
        "refused",
    }:
        return False
    if "ok" not in res and "allowed" not in res and res.get("error"):
        return False
    return True


def _entity_to_dict(raw: Any) -> dict[str, Any] | None:
    """Normalize an ``Entity`` instance or mapping returned by ``WorldKernelPort``."""
    if raw is None:
        return None
    if hasattr(raw, "to_dict") and callable(raw.to_dict):
        data = raw.to_dict()
        if isinstance(data, Mapping):
            raw = data
    if isinstance(raw, Mapping):
        return {
            "id": str(raw["id"]),
            "kind": str(raw["kind"]),
            "version": int(raw.get("version", 1)),
            "owner": str(raw["owner"]),
            "vis": [str(v) for v in (raw.get("vis") or ())],
            "cap": sorted(str(c) for c in (raw.get("cap") or ())),
            "refs": [str(r) for r in (raw.get("refs") or ())],
            "payload": copy.deepcopy(dict(raw.get("payload") or {})),
            "state": str(raw.get("state", "fresh")),
            "updated_at": float(raw.get("updated_at", 0.0)),
            "expires_at": None if raw.get("expires_at") is None else float(raw["expires_at"]),
        }
    return {
        "id": str(raw.id),
        "kind": str(raw.kind),
        "version": int(raw.version),
        "owner": str(raw.owner),
        "vis": [str(v) for v in raw.vis],
        "cap": sorted(str(c) for c in raw.cap),
        "refs": [str(r) for r in raw.refs],
        "payload": copy.deepcopy(dict(raw.payload)),
        "state": str(raw.state),
        "updated_at": float(raw.updated_at),
        "expires_at": None if raw.expires_at is None else float(raw.expires_at),
    }


def _highest_effect(effects: Iterable[str]) -> str:
    best = "read"
    best_rank = 0
    for eff in effects:
        rank = _EFFECT_RANK.get(str(eff), 0)
        if rank > best_rank:
            best = str(eff)
            best_rank = rank
    return best


def _ensure_strict_json(value: Any, *, path: str = "value") -> tuple[bool, str]:
    """Validate that ``value`` consists exclusively of strict RFC-8259 JSON primitives."""
    if value is None or isinstance(value, (bool, str)):
        return True, ""
    if isinstance(value, int):
        return True, ""
    if isinstance(value, float):
        if not math.isfinite(value):
            return False, f"{path} contains non-finite float"
        return True, ""
    if isinstance(value, list):
        for idx, item in enumerate(value):
            ok, err = _ensure_strict_json(item, path=f"{path}[{idx}]")
            if not ok:
                return False, err
        return True, ""
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                return False, f"{path} key {k!r} must be str"
            ok, err = _ensure_strict_json(v, path=f"{path}.{k}")
            if not ok:
                return False, err
        return True, ""
    return False, f"{path} of type {type(value).__name__} is not JSON-serializable"


@dataclass(frozen=True)
class ActionSpec:
    """Pure-Python 0-LLM action contract attached to an ``OpenObjectSpec``."""

    name: str
    effect: str
    cost: float = 0.5
    code: str = ""
    timeout_s: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "effect": self.effect,
            "cost": self.cost,
            "code": self.code,
            "timeout_s": self.timeout_s,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ActionSpec:
        if not isinstance(raw, Mapping):
            raise TypeError("ActionSpec.from_dict expects a mapping")
        return cls(
            name=str(raw.get("name", "")),
            effect=str(raw.get("effect", "")),
            cost=float(raw["cost"]) if "cost" in raw and raw["cost"] is not None else 0.5,
            code=str(raw["code"]) if "code" in raw and raw["code"] is not None else "",
            timeout_s=(
                float(raw["timeout_s"])
                if "timeout_s" in raw and raw["timeout_s"] is not None
                else 1.0
            ),
        )


@dataclass(frozen=True)
class OpenObjectSpec:
    """Domain-agnostic open object contract ``o = (entity, actions, vis, cap, view?)``."""

    id: str
    kind: str
    owner: str
    vis: tuple[str, ...]
    cap: frozenset[str]
    refs: tuple[str, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)
    expires_at: float | None = None
    actions: dict[str, ActionSpec] = field(default_factory=dict)
    view: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.vis, (list, set, frozenset)):
            object.__setattr__(self, "vis", tuple(self.vis))
        if isinstance(self.cap, (list, tuple, set)):
            object.__setattr__(self, "cap", frozenset(self.cap))
        if isinstance(self.refs, (list, set, frozenset)):
            object.__setattr__(self, "refs", tuple(self.refs))
        if isinstance(self.actions, Mapping):
            normalized_actions: dict[str, Any] = {}
            for key, val in self.actions.items():
                if isinstance(val, Mapping):
                    normalized_actions[key] = ActionSpec.from_dict(val)
                else:
                    normalized_actions[key] = val
            object.__setattr__(self, "actions", normalized_actions)

    def spec_hash(self) -> str:
        canonical = {
            "id": self.id,
            "kind": self.kind,
            "owner": self.owner,
            "vis": list(self.vis),
            "cap": sorted(self.cap, key=str),
            "refs": list(self.refs),
            "payload": self.payload,
            "expires_at": self.expires_at,
            "actions": {
                str(k): (v.to_dict() if isinstance(v, ActionSpec) else v)
                for k, v in sorted(self.actions.items(), key=lambda kv: str(kv[0]))
            },
            "view": self.view,
        }
        encoded = json.dumps(
            canonical,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "owner": self.owner,
            "vis": list(self.vis),
            "cap": sorted(str(c) for c in self.cap),
            "refs": list(self.refs),
            "payload": copy.deepcopy(self.payload),
            "expires_at": self.expires_at,
            "actions": {
                str(k): (v.to_dict() if isinstance(v, ActionSpec) else v)
                for k, v in self.actions.items()
            },
            "view": copy.deepcopy(self.view),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> OpenObjectSpec:
        if not isinstance(raw, Mapping):
            raise TypeError("OpenObjectSpec.from_dict expects a mapping")
        raw_actions = raw.get("actions") or {}
        if not isinstance(raw_actions, Mapping):
            raise TypeError("OpenObjectSpec actions must be a mapping")
        actions = {
            str(k): (v if isinstance(v, ActionSpec) else ActionSpec.from_dict(v))
            for k, v in raw_actions.items()
        }
        raw_payload = raw.get("payload")
        if raw_payload is None:
            payload: dict[str, Any] = {}
        elif isinstance(raw_payload, Mapping):
            payload = copy.deepcopy(dict(raw_payload))
        else:
            raise TypeError("OpenObjectSpec payload must be a mapping")
        raw_view = raw.get("view")
        if raw_view is not None and not isinstance(raw_view, Mapping):
            raise TypeError("OpenObjectSpec view must be a mapping or None")
        return cls(
            id=str(raw.get("id", "")),
            kind=str(raw.get("kind", "")),
            owner=str(raw.get("owner", "")),
            vis=tuple(str(v) for v in (raw.get("vis") or ())),
            cap=frozenset(str(c) for c in (raw.get("cap") or ())),
            refs=tuple(str(r) for r in (raw.get("refs") or ())),
            payload=payload,
            expires_at=None if raw.get("expires_at") is None else float(raw["expires_at"]),
            actions=actions,
            view=None if raw_view is None else copy.deepcopy(dict(raw_view)),
        )


# ---------------------------------------------------------------------------
# Visibility lattice ("*" is TOP; owner and self are always included)
# ---------------------------------------------------------------------------


def is_visible_to(
    actor_id: str,
    *,
    vis: Iterable[str],
    owner: str = "",
    entity_id: str = "",
) -> bool:
    """Evaluate visibility under the ``"*"`` top-element lattice."""
    actor = str(actor_id or "").strip()
    if not actor:
        return False
    vis_set = {str(v) for v in vis}
    if "*" in vis_set:
        return True
    if actor in vis_set:
        return True
    if owner and actor == str(owner):
        return True
    if entity_id and actor == str(entity_id):
        return True
    return False


def _intersect_visibility_bounds(
    bounds: Iterable[set[str] | None],
) -> set[str] | None:
    """Intersect visibility upper bounds where ``None`` represents ``"*"`` (TOP)."""
    finite_bound: set[str] | None = None
    for bound in bounds:
        if bound is None:
            continue
        if finite_bound is None:
            finite_bound = set(bound)
        else:
            finite_bound &= bound
    return finite_bound


def _check_visibility_within_bound(
    spec: OpenObjectSpec,
    upper_bound: set[str] | None,
) -> tuple[bool, str]:
    """Verify ``spec.vis`` and ``spec.owner`` do not escalate beyond ``upper_bound``."""
    if upper_bound is None:
        return True, ""
    vis_set = set(spec.vis)
    if "*" in vis_set:
        return False, "wildcard '*' visibility exceeds finite allowed visibility bound"
    effective_viewers = vis_set | ({spec.owner} if spec.owner else set())
    if not (effective_viewers <= upper_bound):
        excess = sorted(effective_viewers - upper_bound)
        return False, f"visibility escalates beyond allowed bound: {excess}"
    return True, ""


# ---------------------------------------------------------------------------
# Declarative view? validator (zero <script> / JS / HTML / DOM handler strings)
# ---------------------------------------------------------------------------

_EVENT_KEY_RE = re.compile(r"^on[a-zA-Z]+$")
_DANGEROUS_KEY_RE = re.compile(
    r"innerhtml|outerhtml|dangerouslysetinnerhtml|srcdoc|script|javascript",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z!%?]|<!--|<\s*/?\s*script\b", re.IGNORECASE)
_INLINE_HANDLER_RE = re.compile(r"\bon[a-zA-Z]+\s*=", re.IGNORECASE)
_JS_CALL_RE = re.compile(r"\b(?:eval|Function|setTimeout|setInterval)\s*\(")
_JS_GLOBAL_RE = re.compile(r"\b(?:document|window|globalThis)\s*\.")
_CTRL_WS_RE = re.compile(r"[\x00-\x20]+")
_DANGEROUS_SCHEMES = (
    "javascript:",
    "vbscript:",
    "livescript:",
    "data:text/html",
    "data:application/javascript",
    "data:text/javascript",
    "data:image/svg+xml",
)
_FIELD_ID_KEYS = ("key", "path", "field", "name", "bind")


def _scan_view_safe_value(value: Any, *, path: str = "view") -> tuple[bool, str]:
    if isinstance(value, str):
        candidates = (value, html.unescape(value))
        for text in candidates:
            if "\x00" in text:
                return False, f"{path} contains NUL byte"
            if _HTML_TAG_RE.search(text):
                return False, f"{path} contains raw HTML/XML tag markup"
            if _INLINE_HANDLER_RE.search(text):
                return False, f"{path} contains inline event handler attribute"
            if _JS_CALL_RE.search(text) or _JS_GLOBAL_RE.search(text):
                return False, f"{path} contains executable JS reference"
            compact = _CTRL_WS_RE.sub("", text).lower()
            for scheme in _DANGEROUS_SCHEMES:
                if scheme in compact:
                    return False, f"{path} contains dangerous URI scheme {scheme!r}"
        return True, ""
    if isinstance(value, list):
        for idx, item in enumerate(value):
            ok, err = _scan_view_safe_value(item, path=f"{path}[{idx}]")
            if not ok:
                return False, err
        return True, ""
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                return False, f"{path} key must be str"
            key_clean = k.strip()
            if _EVENT_KEY_RE.match(key_clean) or _DANGEROUS_KEY_RE.search(key_clean):
                return False, f"{path} contains forbidden DOM/script key {k!r}"
            ok_k, err_k = _scan_view_safe_value(k, path=f"{path}.<key:{k}>")
            if not ok_k:
                return False, err_k
            ok_v, err_v = _scan_view_safe_value(v, path=f"{path}.{k}")
            if not ok_v:
                return False, err_v
        return True, ""
    return True, ""


def validate_declarative_view(
    view: Any,
    action_names: Iterable[str] = (),
) -> tuple[bool, str]:
    """Validate optional declarative ``view?`` schema and zero-XSS invariant."""
    if view is None:
        return True, ""
    if not isinstance(view, dict):
        return False, "view must be a dict or None"
    ok_json, err_json = _ensure_strict_json(view, path="view")
    if not ok_json:
        return False, err_json
    try:
        json.dumps(view, allow_nan=False)
    except (TypeError, ValueError) as exc:
        return False, f"view is not strictly JSON-serializable: {exc}"

    ok_safe, err_safe = _scan_view_safe_value(view, path="view")
    if not ok_safe:
        return False, err_safe

    template = view.get("template")
    if not isinstance(template, str) or not template.strip():
        return False, "view.template must be a non-empty string"

    fields = view.get("fields")
    if not isinstance(fields, list):
        return False, "view.fields must be a list"
    for idx, binding in enumerate(fields):
        if isinstance(binding, str):
            if not binding.strip():
                return False, f"view.fields[{idx}] string binding must be non-empty"
        elif isinstance(binding, dict):
            has_id = any(
                isinstance(binding.get(k), str) and bool(binding[k].strip())
                for k in _FIELD_ID_KEYS
            )
            if not has_id:
                return (
                    False,
                    f"view.fields[{idx}] dict binding requires non-empty key in {_FIELD_ID_KEYS}",
                )
        else:
            return False, f"view.fields[{idx}] must be a field path string or binding dict"

    if "actions" in view and view["actions"] is not None:
        view_actions = view["actions"]
        if not isinstance(view_actions, list):
            return False, "view.actions must be a list of action names"
        defined_actions = set(str(a) for a in action_names)
        for idx, act_name in enumerate(view_actions):
            if not isinstance(act_name, str) or not act_name.strip():
                return False, f"view.actions[{idx}] must be a non-empty string"
            if act_name not in defined_actions:
                return False, f"view.actions references undefined action {act_name!r}"

    return True, ""


# ---------------------------------------------------------------------------
# Zero-LLM AST sandbox validator and deterministic step/timeout executor
# ---------------------------------------------------------------------------

class _SandboxAbort(BaseException):
    """Deterministic step/timeout/resource abort inheriting directly from BaseException."""


_FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "open",
        "exec",
        "eval",
        "compile",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "hasattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "type",
        "super",
        "object",
        "input",
        "breakpoint",
        "help",
        "memoryview",
        "bytearray",
        "classmethod",
        "staticmethod",
        "property",
        "exit",
        "quit",
        "os",
        "sys",
        "subprocess",
        "socket",
        "pathlib",
        "shutil",
        "ctypes",
        "importlib",
        "builtins",
        "BaseException",
        "SystemExit",
        "KeyboardInterrupt",
        "GeneratorExit",
    }
)

_FORBIDDEN_ATTRS: frozenset[str] = frozenset(
    {
        "format",
        "format_map",
        "gi_frame",
        "gi_code",
        "gi_yieldfrom",
        "cr_frame",
        "cr_code",
        "cr_await",
        "ag_frame",
        "ag_code",
        "f_globals",
        "f_locals",
        "f_builtins",
        "f_back",
        "f_code",
        "tb_frame",
        "tb_next",
        "mro",
    }
)

_TRY_STAR_TYPE = getattr(ast, "TryStar", None)
_FORBIDDEN_AST_NODES: tuple[type[ast.AST], ...] = tuple(
    t
    for t in (
        ast.Import,
        ast.ImportFrom,
        ast.ClassDef,
        ast.Global,
        ast.Nonlocal,
        ast.With,
        ast.AsyncWith,
        ast.AsyncFunctionDef,
        ast.AsyncFor,
        ast.Await,
        ast.Yield,
        ast.YieldFrom,
        _TRY_STAR_TYPE,
    )
    if t is not None
)


def _check_identifier_safe(ident: str) -> tuple[bool, str]:
    if "__" in ident:
        return False, f"dunder identifier {ident!r} is forbidden"
    if ident.startswith(("_guard", "_safe")):
        return False, f"reserved sandbox identifier {ident!r} is forbidden"
    if ident in _FORBIDDEN_NAMES:
        return False, f"identifier {ident!r} is forbidden in sandboxed actions"
    return True, ""


def validate_action_code(code: str) -> tuple[bool, str]:
    """Statically validate pure-Python action source defining ``def run(state, args, ctx)``."""
    if not isinstance(code, str) or not code.strip():
        return False, "action code must be a non-empty string"
    if len(code) > _MAX_ACTION_CODE_CHARS:
        return False, f"action code exceeds {_MAX_ACTION_CODE_CHARS} character limit"
    try:
        tree = ast.parse(code, mode="exec")
    except (SyntaxError, ValueError, RecursionError) as exc:
        return False, f"action code syntax error: {exc}"

    run_defs = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run"
    ]
    if len(run_defs) != 1:
        return False, "action code must define a single top-level 'def run(state, args, ctx)'"
    run_def = run_defs[0]
    if run_def.decorator_list:
        return False, "decorators on 'run' are forbidden"
    fn_args = run_def.args
    if (
        fn_args.posonlyargs
        or len(fn_args.args) != 3
        or fn_args.vararg is not None
        or fn_args.kwonlyargs
        or fn_args.kwarg is not None
        or fn_args.defaults
    ):
        return False, "'def run(state, args, ctx)' must take exactly 3 positional arguments"

    for node in ast.walk(tree):
        if isinstance(node, _FORBIDDEN_AST_NODES):
            return False, f"AST construct {type(node).__name__} is forbidden in sandbox"
        if isinstance(node, ast.FunctionDef):
            if node.decorator_list:
                return False, "function decorators are forbidden in sandbox"
            ok, err = _check_identifier_safe(node.name)
            if not ok:
                return False, err
        elif isinstance(node, ast.arg):
            ok, err = _check_identifier_safe(node.arg)
            if not ok:
                return False, err
        elif isinstance(node, ast.Name):
            ok, err = _check_identifier_safe(node.id)
            if not ok:
                return False, err
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                return False, f"underscore attribute access '.{node.attr}' is forbidden"
            if node.attr in _FORBIDDEN_ATTRS:
                return False, f"attribute access '.{node.attr}' is forbidden"
        elif isinstance(node, ast.ExceptHandler):
            if node.type is None:
                return False, "bare 'except:' is forbidden in sandbox; catch specific Exception"
            if node.name:
                ok, err = _check_identifier_safe(node.name)
                if not ok:
                    return False, err

    return True, ""


class _SandboxInstrumenter(ast.NodeTransformer):
    """Inject deterministic step/deadline ticks and binary-op resource guards into validated AST."""

    @staticmethod
    def _tick_call() -> ast.Call:
        return ast.Call(func=ast.Name(id="_guard_tick", ctx=ast.Load()), args=[], keywords=[])

    def _tick_stmt(self) -> ast.Expr:
        return ast.Expr(value=self._tick_call())

    def visit_Module(self, node: ast.Module) -> ast.AST:
        self.generic_visit(node)
        node.body.insert(0, self._tick_stmt())
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        node.returns = None
        for a in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ):
            a.annotation = None
        if node.args.vararg is not None:
            node.args.vararg.annotation = None
        if node.args.kwarg is not None:
            node.args.kwarg.annotation = None
        self.generic_visit(node)
        node.body.insert(0, self._tick_stmt())
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        self.generic_visit(node)
        if node.value is None:
            return ast.Pass()
        target = node.target
        return ast.Assign(targets=[target], value=node.value)

    def visit_While(self, node: ast.While) -> ast.AST:
        self.generic_visit(node)
        node.body.insert(0, self._tick_stmt())
        return node

    def visit_For(self, node: ast.For) -> ast.AST:
        self.generic_visit(node)
        node.iter = ast.Call(
            func=ast.Name(id="_guard_iter", ctx=ast.Load()),
            args=[node.iter],
            keywords=[],
        )
        node.body.insert(0, self._tick_stmt())
        return node

    def visit_comprehension(self, node: ast.comprehension) -> ast.AST:
        self.generic_visit(node)
        node.iter = ast.Call(
            func=ast.Name(id="_guard_iter", ctx=ast.Load()),
            args=[node.iter],
            keywords=[],
        )
        return node

    def visit_Lambda(self, node: ast.Lambda) -> ast.AST:
        self.generic_visit(node)
        node.body = ast.Subscript(
            value=ast.Tuple(elts=[self._tick_call(), node.body], ctx=ast.Load()),
            slice=ast.Constant(value=1),
            ctx=ast.Load(),
        )
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)
        op_tag: str | None = None
        if isinstance(node.op, ast.Pow):
            op_tag = "pow"
        elif isinstance(node.op, ast.LShift):
            op_tag = "lshift"
        elif isinstance(node.op, ast.Mult):
            op_tag = "mult"
        if op_tag is None:
            return node
        return ast.Call(
            func=ast.Name(id="_guard_binop", ctx=ast.Load()),
            args=[ast.Constant(value=op_tag), node.left, node.right],
            keywords=[],
        )


def _compile_sandboxed_action(code: str) -> Any:
    ok, err = validate_action_code(code)
    if not ok:
        raise ValueError(err)
    tree = ast.parse(code, mode="exec")
    instrumented = _SandboxInstrumenter().visit(tree)
    ast.fix_missing_locations(instrumented)
    return compile(instrumented, "<open_object_action>", "exec")


def _safe_range(*args: int) -> range:
    r = range(*args)
    if len(r) > _MAX_RANGE_SPAN:
        raise _SandboxAbort(f"range span {len(r)} exceeds {_MAX_RANGE_SPAN}")
    return r


_SAFE_BUILTINS: dict[str, Any] = {
    "None": None,
    "False": False,
    "True": True,
    "bool": bool,
    "int": int,
    "float": float,
    "str": str,
    "tuple": tuple,
    "list": list,
    "dict": dict,
    "set": set,
    "frozenset": frozenset,
    "len": len,
    "min": min,
    "max": max,
    "sum": sum,
    "abs": abs,
    "round": round,
    "sorted": sorted,
    "reversed": reversed,
    "enumerate": enumerate,
    "zip": zip,
    "all": all,
    "any": any,
    "isinstance": isinstance,
    "range": _safe_range,
    "Exception": Exception,
    "ValueError": ValueError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "TypeError": TypeError,
    "ZeroDivisionError": ZeroDivisionError,
    "RuntimeError": RuntimeError,
}

_ALLOWED_RETURN_KEYS: frozenset[str] = frozenset(
    {"payload_patch", "payload", "refs", "state", "expires_at", "result"}
)
_MUTATION_RETURN_KEYS: frozenset[str] = frozenset(
    {"payload_patch", "payload", "refs", "state", "expires_at"}
)


def _execute_sandboxed_action(
    action: ActionSpec,
    *,
    state_view: dict[str, Any],
    call_args: dict[str, Any],
    ctx_view: dict[str, Any],
    max_steps: int = _DEFAULT_STEP_LIMIT,
) -> dict[str, Any]:
    """Execute ``action.code`` in a 0-LLM deterministic sandbox and validate output."""
    try:
        compiled = _compile_sandboxed_action(action.code)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_action_code", "reason": str(exc)}

    steps = 0
    deadline = time.perf_counter() + float(action.timeout_s)

    def _guard_tick() -> bool:
        nonlocal steps
        steps += 1
        if steps > max_steps:
            raise _SandboxAbort(f"step limit exceeded ({max_steps})")
        if (steps & 63) == 0 or steps == 1:
            if time.perf_counter() > deadline:
                raise _SandboxAbort(f"action timeout exceeded ({action.timeout_s}s)")
        return True

    def _guard_iter(iterable: Any) -> Any:
        _guard_tick()
        for item in iterable:
            _guard_tick()
            yield item

    def _guard_binop(op_tag: str, left: Any, right: Any) -> Any:
        _guard_tick()
        if op_tag == "pow":
            if isinstance(left, (int, float)) and isinstance(right, (int, float)):
                if abs(right) > _MAX_TRIVIAL_EXP:
                    raise _SandboxAbort("exponent magnitude limit exceeded")
                if isinstance(left, int) and isinstance(right, int) and right > 0 and abs(left) > 1:
                    est_bits = right * max(1, abs(left).bit_length() - 1)
                    if est_bits > _MAX_EXP_RESULT_BITS:
                        raise _SandboxAbort("exponent bit-size limit exceeded")
            return left**right
        if op_tag == "lshift":
            if isinstance(right, int) and (right < 0 or right > _MAX_SHIFT_BITS):
                raise _SandboxAbort("bit-shift limit exceeded")
            return left << right
        if op_tag == "mult":
            if isinstance(left, (str, bytes, list, tuple)) and isinstance(right, int):
                if len(left) * max(0, right) > _MAX_SEQ_REPEAT:
                    raise _SandboxAbort("sequence repetition limit exceeded")
            elif isinstance(right, (str, bytes, list, tuple)) and isinstance(left, int):
                if len(right) * max(0, left) > _MAX_SEQ_REPEAT:
                    raise _SandboxAbort("sequence repetition limit exceeded")
            elif isinstance(left, int) and isinstance(right, int):
                if left.bit_length() + right.bit_length() > _MAX_MUL_BITS:
                    raise _SandboxAbort("integer multiplication size limit exceeded")
            return left * right
        raise _SandboxAbort(f"unsupported guarded op {op_tag!r}")

    sandbox_globals: dict[str, Any] = {
        "__builtins__": dict(_SAFE_BUILTINS),
        "_guard_tick": _guard_tick,
        "_guard_iter": _guard_iter,
        "_guard_binop": _guard_binop,
    }

    try:
        exec(compiled, sandbox_globals, sandbox_globals)  # noqa: S102
        run_fn = sandbox_globals.get("run")
        if not callable(run_fn):
            return {"ok": False, "error": "missing_entrypoint", "reason": "run is not callable"}
        raw_out = run_fn(state_view, call_args, ctx_view)
        if time.perf_counter() > deadline:
            raise _SandboxAbort(f"action timeout exceeded ({action.timeout_s}s)")
    except _SandboxAbort as exc:
        return {"ok": False, "error": "sandbox_limit_exceeded", "reason": str(exc)}
    except RecursionError:
        return {"ok": False, "error": "sandbox_limit_exceeded", "reason": "recursion depth exceeded"}
    except Exception as exc:
        return {"ok": False, "error": "action_runtime_error", "reason": f"{type(exc).__name__}: {exc}"}

    if not isinstance(raw_out, dict):
        return {
            "ok": False,
            "error": "invalid_action_output",
            "reason": "run(state, args, ctx) must return a dict",
        }
    unknown_keys = set(raw_out.keys()) - _ALLOWED_RETURN_KEYS
    if unknown_keys:
        return {
            "ok": False,
            "error": "invalid_action_output",
            "reason": f"unsupported return keys: {sorted(unknown_keys)}",
        }
    ok_json, err_json = _ensure_strict_json(raw_out, path="return")
    if not ok_json:
        return {"ok": False, "error": "invalid_action_output", "reason": err_json}

    if action.effect == "read":
        attempted_mutations = [k for k in _MUTATION_RETURN_KEYS if k in raw_out and raw_out[k] is not None]
        if "expires_at" in raw_out and "expires_at" not in attempted_mutations:
            attempted_mutations.append("expires_at")
        if attempted_mutations:
            return {
                "ok": False,
                "error": "read_effect_mutation_forbidden",
                "reason": f"read action attempted state mutation via {sorted(attempted_mutations)}",
            }

    if "payload_patch" in raw_out and raw_out["payload_patch"] is not None:
        if not isinstance(raw_out["payload_patch"], dict):
            return {
                "ok": False,
                "error": "invalid_action_output",
                "reason": "payload_patch must be a dict",
            }
    if "payload" in raw_out and raw_out["payload"] is not None:
        if not isinstance(raw_out["payload"], dict):
            return {
                "ok": False,
                "error": "invalid_action_output",
                "reason": "payload must be a dict",
            }
    if "refs" in raw_out and raw_out["refs"] is not None:
        if not isinstance(raw_out["refs"], list) or not all(
            isinstance(r, str) and bool(r.strip()) for r in raw_out["refs"]
        ):
            return {
                "ok": False,
                "error": "invalid_action_output",
                "reason": "refs must be a list of non-empty entity id strings",
            }
    if "state" in raw_out and raw_out["state"] is not None:
        if not isinstance(raw_out["state"], str) or raw_out["state"] not in ENTITY_STATES:
            return {
                "ok": False,
                "error": "invalid_action_output",
                "reason": f"state must be one of {sorted(ENTITY_STATES)}",
            }
    if "expires_at" in raw_out and raw_out["expires_at"] is not None:
        if isinstance(raw_out["expires_at"], bool) or not isinstance(
            raw_out["expires_at"], (int, float)
        ):
            return {
                "ok": False,
                "error": "invalid_action_output",
                "reason": "expires_at must be a finite float/int or None",
            }

    return {"ok": True, "output": copy.deepcopy(raw_out), "steps": steps}


def _build_action_inputs(
    *,
    entity_id: str,
    kind: str,
    owner: str,
    version: int,
    entity_state: str,
    vis: Iterable[str],
    cap: Iterable[str],
    refs: Iterable[str],
    payload: Mapping[str, Any],
    actor_id: str,
    call_args: Mapping[str, Any] | None,
    dry_run: bool,
    sources: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    payload_copy = copy.deepcopy(dict(payload))
    state_view = copy.deepcopy(payload_copy)
    state_view.setdefault("payload", copy.deepcopy(payload_copy))
    state_view.setdefault("state", str(entity_state))
    state_view.setdefault("refs", [str(r) for r in refs])
    state_view.setdefault("version", int(version))
    state_view.setdefault("id", str(entity_id))
    state_view.setdefault("kind", str(kind))
    state_view.setdefault("owner", str(owner))

    args_copy = copy.deepcopy(dict(call_args or {}))
    ctx_view = {
        "actor_id": str(actor_id),
        "object_id": str(entity_id),
        "kind": str(kind),
        "owner": str(owner),
        "version": int(version),
        "entity_state": str(entity_state),
        "refs": [str(r) for r in refs],
        "vis": [str(v) for v in vis],
        "cap": sorted(str(c) for c in cap),
        "dry_run": bool(dry_run),
        "sources": copy.deepcopy(sources),
    }
    return state_view, args_copy, ctx_view


# ---------------------------------------------------------------------------
# Specification validator
# ---------------------------------------------------------------------------


def validate_action_spec(action: Any, *, expected_name: str | None = None) -> tuple[bool, str]:
    if not isinstance(action, ActionSpec):
        return False, "action entry must be an ActionSpec"
    if not isinstance(action.name, str) or not action.name.strip():
        return False, "action.name must be a non-empty string"
    if expected_name is not None and action.name != expected_name:
        return False, f"action key {expected_name!r} does not match ActionSpec.name {action.name!r}"
    if not isinstance(action.effect, str) or action.effect not in CAP_TOKENS:
        return False, f"action.effect {action.effect!r} must be one of {sorted(CAP_TOKENS)}"
    if isinstance(action.cost, bool) or not isinstance(action.cost, (int, float)):
        return False, "action.cost must be a finite non-negative number"
    if not math.isfinite(float(action.cost)) or float(action.cost) < 0.0:
        return False, "action.cost must be >= 0.0 and finite"
    if isinstance(action.timeout_s, bool) or not isinstance(action.timeout_s, (int, float)):
        return False, "action.timeout_s must be a finite number"
    if not math.isfinite(float(action.timeout_s)) or not (0.0 < float(action.timeout_s) <= 10.0):
        return False, "action.timeout_s must satisfy 0.0 < timeout_s <= 10.0"
    return validate_action_code(action.code)


def validate_open_object_spec(spec: Any) -> tuple[bool, str]:
    """Validate all structural, capability, AST, and declarative view invariants of ``spec``."""
    if not isinstance(spec, OpenObjectSpec):
        return False, "spec must be an OpenObjectSpec instance"
    if not isinstance(spec.id, str) or not spec.id.strip():
        return False, "spec.id must be a non-empty string"
    if not isinstance(spec.kind, str) or not spec.kind.strip():
        return False, "spec.kind must be a non-empty string"
    if not isinstance(spec.owner, str) or not spec.owner.strip():
        return False, "spec.owner must be a non-empty string"
    if not isinstance(spec.vis, tuple) or not all(
        isinstance(v, str) and bool(v.strip()) for v in spec.vis
    ):
        return False, "spec.vis must be a tuple of non-empty strings"
    if not isinstance(spec.cap, frozenset) or not all(isinstance(c, str) for c in spec.cap):
        return False, "spec.cap must be a frozenset of capability tokens"
    unknown_caps = set(spec.cap) - CAP_TOKENS
    if unknown_caps:
        return False, f"spec.cap contains unknown tokens: {sorted(unknown_caps)}"
    if not isinstance(spec.refs, tuple) or not all(
        isinstance(r, str) and bool(r.strip()) for r in spec.refs
    ):
        return False, "spec.refs must be a tuple of non-empty entity id strings"
    if not isinstance(spec.payload, dict):
        return False, "spec.payload must be a dict"
    ok_payload, err_payload = _ensure_strict_json(spec.payload, path="spec.payload")
    if not ok_payload:
        return False, err_payload
    if spec.expires_at is not None:
        if isinstance(spec.expires_at, bool) or not isinstance(spec.expires_at, (int, float)):
            return False, "spec.expires_at must be a finite float or None"
        if not math.isfinite(float(spec.expires_at)):
            return False, "spec.expires_at must be finite"

    if not isinstance(spec.actions, dict):
        return False, "spec.actions must be a dict[str, ActionSpec]"
    for act_key, act_spec in spec.actions.items():
        if not isinstance(act_key, str) or not act_key.strip():
            return False, "action key must be a non-empty string"
        ok_act, err_act = validate_action_spec(act_spec, expected_name=act_key)
        if not ok_act:
            return False, f"action {act_key!r}: {err_act}"

    ok_view, err_view = validate_declarative_view(spec.view, spec.actions.keys())
    if not ok_view:
        return False, err_view

    try:
        spec.spec_hash()
    except (TypeError, ValueError) as exc:
        return False, f"spec cannot be canonically hashed: {exc}"
    return True, ""


# ---------------------------------------------------------------------------
# Persistent registry & reversible DIY lifecycle
# ---------------------------------------------------------------------------

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_RLOCKS: dict[str, threading.RLock] = {}
_PATH_LOCK_DEPTH = threading.local()


@dataclass
class _ObjectRecord:
    spec: OpenObjectSpec
    mounted: bool = False
    test_passed: bool = False
    test_hash: str | None = None
    tested_at: float | None = None
    tested_by: str = ""
    created_at: float = 0.0
    created_by: str = ""
    mounted_at: float | None = None
    unmounted_at: float | None = None
    composed_from: tuple[str, ...] = ()
    entity_snapshot: dict[str, Any] | None = None
    audit_receipts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec": self.spec.to_dict(),
            "mounted": bool(self.mounted),
            "test_passed": bool(self.test_passed),
            "test_hash": self.test_hash,
            "tested_at": self.tested_at,
            "tested_by": self.tested_by,
            "created_at": self.created_at,
            "created_by": self.created_by,
            "mounted_at": self.mounted_at,
            "unmounted_at": self.unmounted_at,
            "composed_from": list(self.composed_from),
            "entity_snapshot": copy.deepcopy(self.entity_snapshot),
            "audit_receipts": copy.deepcopy(self.audit_receipts),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> _ObjectRecord:
        spec = OpenObjectSpec.from_dict(raw["spec"])
        snap = raw.get("entity_snapshot")
        receipts = raw.get("audit_receipts")
        return cls(
            spec=spec,
            mounted=bool(raw.get("mounted", False)),
            test_passed=bool(raw.get("test_passed", False)),
            test_hash=None if raw.get("test_hash") is None else str(raw["test_hash"]),
            tested_at=None if raw.get("tested_at") is None else float(raw["tested_at"]),
            tested_by=str(raw.get("tested_by", "")),
            created_at=float(raw.get("created_at", 0.0)),
            created_by=str(raw.get("created_by", "")),
            mounted_at=None if raw.get("mounted_at") is None else float(raw["mounted_at"]),
            unmounted_at=None if raw.get("unmounted_at") is None else float(raw["unmounted_at"]),
            composed_from=tuple(str(s) for s in (raw.get("composed_from") or ())),
            entity_snapshot=copy.deepcopy(dict(snap)) if isinstance(snap, Mapping) else None,
            audit_receipts=(
                [copy.deepcopy(dict(r)) for r in receipts if isinstance(r, Mapping)]
                if isinstance(receipts, list)
                else []
            ),
        )


class OpenObjectRegistry:
    """Reversible DIY open object lifecycle registry backed by ``WorldKernelPort``."""

    SCHEMA = SCHEMA

    def __init__(
        self,
        kernel: WorldKernelPort,
        state_path: Path | str | None = None,
    ) -> None:
        self._kernel = kernel
        self._state_path = Path(state_path) if state_path is not None else None
        self._mem_lock = threading.RLock()
        self._records: dict[str, _ObjectRecord] = {}
        self._audit_log: list[dict[str, Any]] = []
        if self._state_path is not None and self._state_path.exists():
            with self._locked():
                self._load_and_reconcile_locked()

    @property
    def kernel(self) -> WorldKernelPort:
        return self._kernel

    @property
    def state_path(self) -> Path | None:
        return self._state_path

    @contextlib.contextmanager
    def _locked(self):
        if self._state_path is None:
            with self._mem_lock:
                yield
            return
        resolved = self._state_path.expanduser().resolve()
        key = str(resolved)
        lock_file = resolved.with_name(f".{resolved.name}.lock")
        with _PATH_LOCKS_GUARD:
            rlock = _PATH_RLOCKS.get(key)
            if rlock is None:
                rlock = threading.RLock()
                _PATH_RLOCKS[key] = rlock
        depths = getattr(_PATH_LOCK_DEPTH, "depths", None)
        if depths is None:
            depths = {}
            _PATH_LOCK_DEPTH.depths = depths
        with self._mem_lock, rlock:
            depth = depths.get(key, 0)
            depths[key] = depth + 1
            try:
                if depth == 0:
                    resolved.parent.mkdir(parents=True, exist_ok=True)
                    with file_lock(lock_file):
                        yield
                else:
                    yield
            finally:
                rem = depths.get(key, 1) - 1
                if rem <= 0:
                    depths.pop(key, None)
                else:
                    depths[key] = rem

    def _persist_locked(self) -> None:
        if self._state_path is None:
            return
        doc = {
            "schema": SCHEMA,
            "objects": {
                obj_id: rec.to_dict()
                for obj_id, rec in sorted(self._records.items(), key=lambda kv: kv[0])
            },
            "audit_log": self._audit_log,
        }
        serialized = json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        atomic_write(self._state_path, serialized + "\n")

    def _load_and_reconcile_locked(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        raw_text = atomic_read_text(self._state_path)
        doc = json.loads(raw_text)
        if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
            raise ValueError(f"unsupported open object registry schema: {doc.get('schema')!r}")
        raw_objects = doc.get("objects") or {}
        if not isinstance(raw_objects, Mapping):
            raise ValueError("persisted registry 'objects' must be a mapping")
        raw_audit = doc.get("audit_log") or []
        self._audit_log = (
            [copy.deepcopy(dict(a)) for a in raw_audit if isinstance(a, Mapping)]
            if isinstance(raw_audit, list)
            else []
        )

        dirty = False
        loaded: dict[str, _ObjectRecord] = {}
        for obj_id, raw_rec in raw_objects.items():
            if not isinstance(raw_rec, Mapping):
                continue
            rec = _ObjectRecord.from_dict(raw_rec)
            ok_spec, _ = validate_open_object_spec(rec.spec)
            if ok_spec:
                live_hash = rec.spec.spec_hash()
            else:
                live_hash = ""
            if not ok_spec or not rec.test_hash or rec.test_hash != live_hash:
                if rec.test_passed or rec.test_hash is not None or rec.mounted:
                    dirty = True
                rec.test_passed = False
                rec.test_hash = None
                rec.mounted = False
            elif rec.mounted:
                existing = _entity_to_dict(self._kernel.get_entity(rec.spec.id))
                if existing is not None:
                    rec.entity_snapshot = existing
                else:
                    restored = self._instantiate_entity(rec)
                    restore_cap = frozenset(rec.spec.cap) | frozenset({"read", "reversible"})
                    c_res = self._kernel.create_entity(
                        restored,
                        actor_id=rec.spec.owner,
                        allowed_vis=rec.spec.vis,
                        allowed_cap=restore_cap,
                    )
                    if _kernel_ok(c_res):
                        latest = _entity_to_dict(self._kernel.get_entity(rec.spec.id))
                        if latest is not None:
                            rec.entity_snapshot = latest
                    else:
                        rec.mounted = False
                        dirty = True
            loaded[str(obj_id)] = rec

        self._records = loaded
        if dirty:
            self._persist_locked()

    def _instantiate_entity(self, rec: _ObjectRecord, *, now_ts: float | None = None) -> Any:
        entity_cls = _resolve_entity_cls()
        ts = float(time.time() if now_ts is None else now_ts)
        snap = rec.entity_snapshot
        if snap is not None and rec.mounted:
            return entity_cls(
                id=rec.spec.id,
                kind=rec.spec.kind,
                version=int(snap.get("version", 1)),
                owner=rec.spec.owner,
                vis=tuple(str(v) for v in snap.get("vis", rec.spec.vis)),
                cap=frozenset(str(c) for c in snap.get("cap", rec.spec.cap)),
                refs=tuple(str(r) for r in snap.get("refs", rec.spec.refs)),
                payload=copy.deepcopy(dict(snap.get("payload") or {})),
                state=str(snap.get("state", "fresh")),
                updated_at=float(snap.get("updated_at", ts)),
                expires_at=(
                    None if snap.get("expires_at") is None else float(snap["expires_at"])
                ),
            )
        return entity_cls(
            id=rec.spec.id,
            kind=rec.spec.kind,
            version=1,
            owner=rec.spec.owner,
            vis=tuple(rec.spec.vis),
            cap=frozenset(rec.spec.cap),
            refs=tuple(rec.spec.refs),
            payload=copy.deepcopy(rec.spec.payload),
            state="fresh",
            updated_at=ts,
            expires_at=rec.spec.expires_at,
        )

    def _enforce_spec_boundaries_locked(
        self,
        actor_id: str,
        spec: OpenObjectSpec,
        *,
        allowed_cap: frozenset[str],
        allowed_vis: tuple[str, ...] | None,
        source_vis_bound: set[str] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Enforce capability ceiling and visibility lattice bounds via ``check_boundary``."""
        norm_allowed_cap = frozenset(str(c) for c in allowed_cap)
        unknown_allowed = norm_allowed_cap - CAP_TOKENS
        if unknown_allowed:
            return False, {
                "ok": False,
                "error": "invalid_allowed_cap",
                "reason": f"unknown capability tokens in allowed_cap: {sorted(unknown_allowed)}",
            }

        action_effects = frozenset(
            a.effect
            for a in spec.actions.values()
            if isinstance(a, ActionSpec) and a.effect in CAP_TOKENS
        )
        effective_req_cap = frozenset(spec.cap) | action_effects
        effective_vis_for_actor = (
            ("*",)
            if "*" in spec.vis
            else tuple(dict.fromkeys((*spec.vis, spec.owner)))
        )

        # 1. Capability ceiling against caller's allowed_cap.
        if not (effective_req_cap <= norm_allowed_cap):
            excess = effective_req_cap - norm_allowed_cap
            b_res = self._kernel.check_boundary(
                actor_id,
                target_id="",
                target_vis=effective_vis_for_actor,
                effect=_highest_effect(excess),
                required_cap=effective_req_cap,
                allowed_cap=norm_allowed_cap,
            )
            return False, {
                "ok": False,
                "error": "capability_escalation",
                "reason": f"object requires {sorted(effective_req_cap)} > allowed {sorted(norm_allowed_cap)}",
                "boundary": b_res,
            }

        # 2. Every action effect must also fit inside spec.cap itself (no undeclared action effect).
        if not (action_effects <= frozenset(spec.cap)):
            undeclared = action_effects - frozenset(spec.cap)
            b_res = self._kernel.check_boundary(
                actor_id,
                target_id="",
                target_vis=effective_vis_for_actor,
                effect=_highest_effect(undeclared),
                required_cap=action_effects,
                allowed_cap=frozenset(spec.cap),
            )
            return False, {
                "ok": False,
                "error": "action_effect_exceeds_object_cap",
                "reason": f"action effects {sorted(action_effects)} exceed spec.cap {sorted(spec.cap)}",
                "boundary": b_res,
            }

        # 3. Visibility lattice ceiling (intersecting allowed_vis and optional compose source bound).
        caller_vis_bound: set[str] | None = None
        if allowed_vis is not None:
            vis_tokens = {str(v) for v in allowed_vis if str(v).strip()}
            if "*" not in vis_tokens:
                caller_vis_bound = vis_tokens | {actor_id}

        combined_vis_bound = _intersect_visibility_bounds((caller_vis_bound, source_vis_bound))
        ok_vis, vis_reason = _check_visibility_within_bound(spec, combined_vis_bound)
        if not ok_vis:
            denied_sentinel = (f"__vis_escalation_denied_for_{actor_id}__",)
            b_res = self._kernel.check_boundary(
                actor_id,
                target_id="",
                target_vis=denied_sentinel,
                effect=_highest_effect(effective_req_cap),
                required_cap=effective_req_cap or frozenset({"read"}),
                allowed_cap=norm_allowed_cap,
            )
            return False, {
                "ok": False,
                "error": "visibility_escalation",
                "reason": vis_reason,
                "boundary": b_res,
            }

        # 4. Actor itself must be visible in the created/mounted object.
        if not is_visible_to(actor_id, vis=spec.vis, owner=spec.owner, entity_id=spec.id):
            denied_sentinel = (f"__vis_self_invisible_for_{actor_id}__",)
            b_res = self._kernel.check_boundary(
                actor_id,
                target_id="",
                target_vis=denied_sentinel,
                effect="reversible",
                required_cap=effective_req_cap or frozenset({"reversible"}),
                allowed_cap=norm_allowed_cap,
            )
            return False, {
                "ok": False,
                "error": "visibility_escalation",
                "reason": "actor_id would not have visibility on target spec",
                "boundary": b_res,
            }

        # 5. Confirm kernel egress boundary guard approval.
        req_for_kernel = effective_req_cap or frozenset({"read"})
        b_res = self._kernel.check_boundary(
            actor_id,
            target_id="",
            target_vis=effective_vis_for_actor,
            effect=_highest_effect(req_for_kernel),
            required_cap=req_for_kernel,
            allowed_cap=norm_allowed_cap,
        )
        if not _kernel_ok(b_res):
            return False, {
                "ok": False,
                "error": "boundary_denied",
                "reason": "kernel boundary guard refused operation",
                "boundary": b_res,
            }

        return True, {"ok": True, "boundary": b_res}

    def _compute_sources_vis_bound_locked(
        self,
        actor_id: str,
        source_ids: tuple[str, ...],
        *,
        allowed_cap: frozenset[str],
    ) -> tuple[bool, set[str] | None, dict[str, Any]]:
        """Verify every source in ``source_ids`` is mounted & visible, returning viewer intersection."""
        norm_allowed_cap = frozenset(str(c) for c in allowed_cap)
        bounds: list[set[str] | None] = []
        for sid in source_ids:
            if not isinstance(sid, str) or not sid.strip():
                return False, None, {
                    "ok": False,
                    "error": "invalid_source_id",
                    "reason": "source_ids must contain non-empty strings",
                }
            live_src = _entity_to_dict(self._kernel.get_entity(sid))
            rec = self._records.get(sid)

            # Check cross-vis boundary BEFORE revealing mount status of private objects.
            if live_src is not None:
                src_vis = tuple(live_src["vis"])
                src_owner = str(live_src["owner"])
                b_res = self._kernel.check_boundary(
                    actor_id,
                    target_id=sid,
                    target_vis=src_vis,
                    effect="read",
                    required_cap=frozenset({"read"}),
                    allowed_cap=norm_allowed_cap,
                )
                if not is_visible_to(
                    actor_id, vis=src_vis, owner=src_owner, entity_id=sid
                ) or not _kernel_ok(b_res):
                    return False, None, {
                        "ok": False,
                        "error": "source_access_denied",
                        "reason": "source object is not accessible",
                    }
            elif rec is not None and not is_visible_to(
                actor_id, vis=rec.spec.vis, owner=rec.spec.owner, entity_id=sid
            ):
                denied_sentinel = (f"__vis_source_denied_for_{actor_id}__",)
                self._kernel.check_boundary(
                    actor_id,
                    target_id="",
                    target_vis=denied_sentinel,
                    effect="read",
                    required_cap=frozenset({"read"}),
                    allowed_cap=norm_allowed_cap,
                )
                return False, None, {
                    "ok": False,
                    "error": "source_access_denied",
                    "reason": "source object is not accessible",
                }

            if rec is None or not rec.mounted or live_src is None:
                return False, None, {
                    "ok": False,
                    "error": "source_not_mounted",
                    "reason": f"source object {sid!r} is not mounted",
                }

            src_vis_set = set(live_src["vis"])
            if "*" in src_vis_set:
                bounds.append(None)
            else:
                owner_tok = str(live_src["owner"])
                bounds.append(src_vis_set | ({owner_tok} if owner_tok else set()))

        return True, _intersect_visibility_bounds(bounds), {}

    def _record_audit_locked(
        self,
        rec: _ObjectRecord,
        *,
        event: str,
        actor_id: str,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        receipt: dict[str, Any] = {
            "event": event,
            "object_id": rec.spec.id,
            "actor_id": actor_id,
            "at": time.time(),
            "spec_hash": rec.spec.spec_hash(),
        }
        if detail:
            receipt.update(copy.deepcopy(detail))
        rec.audit_receipts.append(receipt)
        self._audit_log.append(copy.deepcopy(receipt))
        return receipt

    def create(
        self,
        actor_id: str,
        spec: OpenObjectSpec,
        *,
        allowed_cap: frozenset[str],
        allowed_vis: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Validate ``spec``, enforce capability/visibility ceiling, and stage unmounted draft."""
        actor = str(actor_id or "").strip()
        if not actor:
            return {"ok": False, "error": "invalid_actor", "reason": "actor_id must be non-empty"}

        if isinstance(spec, OpenObjectSpec):
            ok_bounds, bound_res = self._enforce_spec_boundaries_precheck(
                actor, spec, allowed_cap=allowed_cap, allowed_vis=allowed_vis
            )
            if not ok_bounds:
                return bound_res

        ok_spec, err_spec = validate_open_object_spec(spec)
        if not ok_spec:
            return {"ok": False, "error": "invalid_spec", "reason": err_spec}

        with self._locked():
            ok_b, b_err = self._enforce_spec_boundaries_locked(
                actor,
                spec,
                allowed_cap=allowed_cap,
                allowed_vis=allowed_vis,
            )
            if not ok_b:
                return b_err

            existing = self._records.get(spec.id)
            if existing is not None and existing.mounted:
                return {
                    "ok": False,
                    "error": "already_mounted",
                    "reason": f"object {spec.id!r} is currently mounted; unmount before replacing",
                }

            stored_spec = copy.deepcopy(spec)
            now_ts = time.time()
            rec = _ObjectRecord(
                spec=stored_spec,
                mounted=False,
                test_passed=False,
                test_hash=None,
                created_at=now_ts,
                created_by=actor,
                composed_from=(),
                entity_snapshot=None,
                audit_receipts=(
                    copy.deepcopy(existing.audit_receipts) if existing is not None else []
                ),
            )
            self._record_audit_locked(rec, event="create", actor_id=actor)
            self._records[stored_spec.id] = rec
            self._persist_locked()
            return {
                "ok": True,
                "object_id": stored_spec.id,
                "mounted": False,
                "spec_hash": stored_spec.spec_hash(),
            }

    def _enforce_spec_boundaries_precheck(
        self,
        actor_id: str,
        spec: OpenObjectSpec,
        *,
        allowed_cap: frozenset[str],
        allowed_vis: tuple[str, ...] | None,
    ) -> tuple[bool, dict[str, Any]]:
        """Ensure capability/visibility escalation still logs a kernel refusal even on malformed AST/view."""
        if not isinstance(spec.cap, frozenset) or not isinstance(spec.vis, tuple):
            return True, {}
        if not all(isinstance(c, str) and c in CAP_TOKENS for c in spec.cap):
            return True, {}
        if not all(isinstance(v, str) and bool(v.strip()) for v in spec.vis):
            return True, {}
        action_effects = frozenset(
            a.effect
            for a in (spec.actions.values() if isinstance(spec.actions, Mapping) else ())
            if isinstance(a, ActionSpec) and isinstance(a.effect, str) and a.effect in CAP_TOKENS
        )
        norm_allowed_cap = frozenset(str(c) for c in allowed_cap if str(c) in CAP_TOKENS)
        effective_req = frozenset(spec.cap) | action_effects
        if not (effective_req <= norm_allowed_cap) or not (action_effects <= frozenset(spec.cap)):
            with self._locked():
                return self._enforce_spec_boundaries_locked(
                    actor_id,
                    spec,
                    allowed_cap=allowed_cap,
                    allowed_vis=allowed_vis,
                )
        if allowed_vis is not None:
            vis_tokens = {str(v) for v in allowed_vis if str(v).strip()}
            if "*" not in vis_tokens:
                ok_v, _ = _check_visibility_within_bound(spec, vis_tokens | {actor_id})
                if not ok_v:
                    with self._locked():
                        return self._enforce_spec_boundaries_locked(
                            actor_id,
                            spec,
                            allowed_cap=allowed_cap,
                            allowed_vis=allowed_vis,
                        )
        return True, {}

    def compose(
        self,
        actor_id: str,
        new_spec: OpenObjectSpec,
        source_ids: tuple[str, ...],
        *,
        allowed_cap: frozenset[str],
        allowed_vis: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Compose a new draft object across mounted visible ``source_ids`` with zero privilege escalation."""
        actor = str(actor_id or "").strip()
        if not actor:
            return {"ok": False, "error": "invalid_actor", "reason": "actor_id must be non-empty"}
        if not isinstance(source_ids, (tuple, list)) or len(source_ids) == 0:
            return {
                "ok": False,
                "error": "empty_sources",
                "reason": "compose requires at least one source object id",
            }
        dedup_sources = tuple(dict.fromkeys(source_ids))

        with self._locked():
            ok_src, src_vis_bound, src_err = self._compute_sources_vis_bound_locked(
                actor,
                dedup_sources,
                allowed_cap=allowed_cap,
            )
            if not ok_src:
                return src_err

            if not isinstance(new_spec, OpenObjectSpec):
                return {
                    "ok": False,
                    "error": "invalid_spec",
                    "reason": "new_spec must be an OpenObjectSpec instance",
                }
            if new_spec.id in dedup_sources:
                return {
                    "ok": False,
                    "error": "self_compose_forbidden",
                    "reason": "composed object id must be distinct from source_ids",
                }

            merged_refs = tuple(dict.fromkeys((*new_spec.refs, *dedup_sources)))
            bound_spec = OpenObjectSpec(
                id=new_spec.id,
                kind=new_spec.kind,
                owner=new_spec.owner,
                vis=new_spec.vis,
                cap=new_spec.cap,
                refs=merged_refs,
                payload=copy.deepcopy(new_spec.payload),
                expires_at=new_spec.expires_at,
                actions=copy.deepcopy(new_spec.actions),
                view=copy.deepcopy(new_spec.view),
            )

            ok_b, b_err = self._enforce_spec_boundaries_locked(
                actor,
                bound_spec,
                allowed_cap=allowed_cap,
                allowed_vis=allowed_vis,
                source_vis_bound=src_vis_bound,
            )
            if not ok_b:
                return b_err

            ok_spec, err_spec = validate_open_object_spec(bound_spec)
            if not ok_spec:
                return {"ok": False, "error": "invalid_spec", "reason": err_spec}

            existing = self._records.get(bound_spec.id)
            if existing is not None and existing.mounted:
                return {
                    "ok": False,
                    "error": "already_mounted",
                    "reason": f"object {bound_spec.id!r} is currently mounted; unmount first",
                }

            rec = _ObjectRecord(
                spec=bound_spec,
                mounted=False,
                test_passed=False,
                test_hash=None,
                created_at=time.time(),
                created_by=actor,
                composed_from=dedup_sources,
                entity_snapshot=None,
                audit_receipts=(
                    copy.deepcopy(existing.audit_receipts) if existing is not None else []
                ),
            )
            self._record_audit_locked(
                rec,
                event="compose",
                actor_id=actor,
                detail={"composed_from": list(dedup_sources), "refs": list(merged_refs)},
            )
            self._records[bound_spec.id] = rec
            self._persist_locked()
            return {
                "ok": True,
                "object_id": bound_spec.id,
                "mounted": False,
                "refs": list(merged_refs),
                "composed_from": list(dedup_sources),
                "spec_hash": bound_spec.spec_hash(),
            }

    def test(
        self,
        actor_id: str,
        object_id: str,
        test_cases: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Run sandboxed dry-run test cases on an isolated copy (zero mutation to live kernel)."""
        actor = str(actor_id or "").strip()
        if not actor:
            return {"ok": False, "error": "invalid_actor", "reason": "actor_id must be non-empty"}
        if not isinstance(test_cases, list):
            return {"ok": False, "error": "invalid_test_cases", "reason": "test_cases must be a list"}

        with self._locked():
            rec = self._records.get(str(object_id))
            if rec is None:
                return {"ok": False, "error": "not_found", "reason": f"unknown object {object_id!r}"}

            if not is_visible_to(
                actor, vis=rec.spec.vis, owner=rec.spec.owner, entity_id=rec.spec.id
            ):
                denied_sentinel = (f"__vis_test_denied_for_{actor}__",)
                self._kernel.check_boundary(
                    actor,
                    target_id="",
                    target_vis=denied_sentinel,
                    effect="read",
                    required_cap=frozenset({"read"}),
                    allowed_cap=frozenset({"read"}),
                )
                return {
                    "ok": False,
                    "error": "boundary_denied",
                    "reason": "cross_vis_denied",
                }

            ok_spec, err_spec = validate_open_object_spec(rec.spec)
            if not ok_spec:
                rec.test_passed = False
                rec.test_hash = None
                self._persist_locked()
                return {"ok": False, "error": "invalid_spec", "reason": err_spec}

            if rec.spec.actions and len(test_cases) == 0:
                rec.test_passed = False
                rec.test_hash = None
                self._persist_locked()
                return {
                    "ok": False,
                    "error": "empty_test_cases",
                    "reason": "objects declaring actions require at least one test case",
                }

            sim_payload = copy.deepcopy(rec.spec.payload)
            sim_refs = list(rec.spec.refs)
            sim_state = "fresh"
            sim_version = 1
            sim_expires_at = rec.spec.expires_at

            sources_snapshot = self._collect_visible_sources_locked(actor, sim_refs)
            case_reports: list[dict[str, Any]] = []
            all_passed = True

            for idx, case in enumerate(test_cases):
                if not isinstance(case, Mapping):
                    all_passed = False
                    case_reports.append(
                        {"index": idx, "passed": False, "error": "test case must be a dict"}
                    )
                    continue

                act_name = str(case.get("action") or "")
                raw_args = case.get("args")
                if raw_args is None:
                    call_args: dict[str, Any] = {}
                elif isinstance(raw_args, Mapping):
                    call_args = copy.deepcopy(dict(raw_args))
                else:
                    all_passed = False
                    case_reports.append(
                        {"index": idx, "action": act_name, "passed": False, "error": "args must be a dict"}
                    )
                    continue

                expect_ok = bool(case.get("expect_ok", True))
                expect_subset = case.get("expect_payload_subset")
                if expect_subset is not None and not isinstance(expect_subset, Mapping):
                    all_passed = False
                    case_reports.append(
                        {
                            "index": idx,
                            "action": act_name,
                            "passed": False,
                            "error": "expect_payload_subset must be a dict or None",
                        }
                    )
                    continue

                action = rec.spec.actions.get(act_name)
                if action is None:
                    actual_ok = False
                    exec_res: dict[str, Any] = {
                        "ok": False,
                        "error": "unknown_action",
                        "reason": f"unknown action {act_name!r}",
                    }
                elif action.effect not in rec.spec.cap:
                    actual_ok = False
                    exec_res = {
                        "ok": False,
                        "error": "action_effect_exceeds_object_cap",
                        "reason": f"action effect {action.effect!r} not in spec.cap",
                    }
                else:
                    state_view, args_copy, ctx_view = _build_action_inputs(
                        entity_id=rec.spec.id,
                        kind=rec.spec.kind,
                        owner=rec.spec.owner,
                        version=sim_version,
                        entity_state=sim_state,
                        vis=rec.spec.vis,
                        cap=rec.spec.cap,
                        refs=sim_refs,
                        payload=sim_payload,
                        actor_id=actor,
                        call_args=call_args,
                        dry_run=True,
                        sources=sources_snapshot,
                    )
                    exec_res = _execute_sandboxed_action(
                        action,
                        state_view=state_view,
                        call_args=args_copy,
                        ctx_view=ctx_view,
                    )
                    actual_ok = bool(exec_res.get("ok"))

                actual_result = None
                if actual_ok and action is not None:
                    out = exec_res["output"]
                    actual_result = out.get("result")
                    if action.effect != "read":
                        if out.get("payload") is not None:
                            sim_payload = copy.deepcopy(out["payload"])
                        if out.get("payload_patch") is not None:
                            sim_payload.update(copy.deepcopy(out["payload_patch"]))
                        if out.get("refs") is not None:
                            sim_refs = [str(r) for r in out["refs"]]
                            sources_snapshot = self._collect_visible_sources_locked(actor, sim_refs)
                        if out.get("state") is not None:
                            sim_state = str(out["state"])
                        if "expires_at" in out:
                            sim_expires_at = (
                                None if out["expires_at"] is None else float(out["expires_at"])
                            )
                        sim_version += 1

                case_passed = actual_ok == expect_ok
                mismatch_reason = ""
                if not case_passed:
                    mismatch_reason = (
                        f"expected ok={expect_ok}, got ok={actual_ok} ({exec_res.get('reason', '')})"
                    )
                elif expect_subset is not None:
                    for key, expected_val in expect_subset.items():
                        if key not in sim_payload or sim_payload[key] != expected_val:
                            case_passed = False
                            mismatch_reason = (
                                f"payload[{key!r}] expected {expected_val!r}, got {sim_payload.get(key)!r}"
                            )
                            break
                if case_passed and "expect_result" in case and actual_result != case["expect_result"]:
                    case_passed = False
                    mismatch_reason = (
                        f"result expected {case['expect_result']!r}, got {actual_result!r}"
                    )
                if case_passed and "expect_state" in case and sim_state != case["expect_state"]:
                    case_passed = False
                    mismatch_reason = (
                        f"state expected {case['expect_state']!r}, got {sim_state!r}"
                    )

                if not case_passed:
                    all_passed = False

                report: dict[str, Any] = {
                    "index": idx,
                    "action": act_name,
                    "passed": case_passed,
                    "actual_ok": actual_ok,
                    "payload": copy.deepcopy(sim_payload),
                    "state": sim_state,
                    "expires_at": sim_expires_at,
                    "result": copy.deepcopy(actual_result),
                }
                if not actual_ok:
                    report["error"] = exec_res.get("error")
                    report["reason"] = exec_res.get("reason")
                if mismatch_reason:
                    report["mismatch"] = mismatch_reason
                case_reports.append(report)

            if all_passed:
                verified_hash = rec.spec.spec_hash()
                rec.test_passed = True
                rec.test_hash = verified_hash
                rec.tested_at = time.time()
                rec.tested_by = actor
                self._record_audit_locked(
                    rec,
                    event="test_passed",
                    actor_id=actor,
                    detail={"test_hash": verified_hash, "case_count": len(test_cases)},
                )
                self._persist_locked()
                return {
                    "ok": True,
                    "object_id": rec.spec.id,
                    "test_passed": True,
                    "test_hash": verified_hash,
                    "cases": case_reports,
                }

            rec.test_passed = False
            rec.test_hash = None
            self._record_audit_locked(
                rec,
                event="test_failed",
                actor_id=actor,
                detail={"case_count": len(test_cases)},
            )
            self._persist_locked()
            return {
                "ok": False,
                "error": "test_cases_failed",
                "object_id": rec.spec.id,
                "test_passed": False,
                "test_hash": None,
                "cases": case_reports,
            }

    def mount(
        self,
        actor_id: str,
        object_id: str,
        *,
        allowed_cap: frozenset[str],
        allowed_vis: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Atomically mount a verified open object into ``WorldKernelPort``."""
        actor = str(actor_id or "").strip()
        if not actor:
            return {"ok": False, "error": "invalid_actor", "reason": "actor_id must be non-empty"}

        with self._locked():
            rec = self._records.get(str(object_id))
            if rec is None:
                return {"ok": False, "error": "not_found", "reason": f"unknown object {object_id!r}"}
            if rec.mounted:
                return {
                    "ok": False,
                    "error": "already_mounted",
                    "reason": f"object {object_id!r} is already mounted",
                }

            ok_spec, err_spec = validate_open_object_spec(rec.spec)
            if not ok_spec:
                rec.test_passed = False
                rec.test_hash = None
                self._persist_locked()
                return {"ok": False, "error": "invalid_spec", "reason": err_spec}

            live_hash = rec.spec.spec_hash()
            if not rec.test_passed or not rec.test_hash or rec.test_hash != live_hash:
                return {
                    "ok": False,
                    "error": "untested_or_hash_mismatch",
                    "reason": "object must pass test() matching current spec_hash before mount()",
                    "spec_hash": live_hash,
                    "test_hash": rec.test_hash,
                }

            src_vis_bound: set[str] | None = None
            if rec.composed_from:
                ok_src, src_vis_bound, src_err = self._compute_sources_vis_bound_locked(
                    actor,
                    rec.composed_from,
                    allowed_cap=allowed_cap,
                )
                if not ok_src:
                    return src_err

            ok_b, b_err = self._enforce_spec_boundaries_locked(
                actor,
                rec.spec,
                allowed_cap=allowed_cap,
                allowed_vis=allowed_vis,
                source_vis_bound=src_vis_bound,
            )
            if not ok_b:
                return b_err

            now_ts = time.time()
            entity = self._instantiate_entity(rec, now_ts=now_ts)
            norm_allowed_cap = frozenset(str(c) for c in allowed_cap)
            c_res = self._kernel.create_entity(
                entity,
                actor_id=actor,
                allowed_vis=allowed_vis,
                allowed_cap=norm_allowed_cap,
            )
            if not _kernel_ok(c_res):
                return {
                    "ok": False,
                    "error": "kernel_create_refused",
                    "reason": str(c_res.get("reason") or c_res.get("error") or "create_entity failed"),
                    "kernel": c_res,
                }

            rec.mounted = True
            rec.mounted_at = now_ts
            live_ent = _entity_to_dict(self._kernel.get_entity(rec.spec.id))
            rec.entity_snapshot = (
                live_ent if live_ent is not None else _entity_to_dict(entity)
            )
            receipt = self._record_audit_locked(
                rec,
                event="mount",
                actor_id=actor,
                detail={"test_hash": live_hash},
            )
            self._persist_locked()
            return {
                "ok": True,
                "object_id": rec.spec.id,
                "mounted": True,
                "spec_hash": live_hash,
                "test_hash": rec.test_hash,
                "version": rec.entity_snapshot["version"] if rec.entity_snapshot else 1,
                "receipt": receipt,
                "kernel": c_res,
            }

    def unmount(
        self,
        actor_id: str,
        object_id: str,
        *,
        allowed_cap: frozenset[str],
    ) -> dict[str, Any]:
        """Reversibly unmount an object via ``kernel.remove_entity`` and persist audit receipt."""
        actor = str(actor_id or "").strip()
        if not actor:
            return {"ok": False, "error": "invalid_actor", "reason": "actor_id must be non-empty"}
        norm_allowed_cap = frozenset(str(c) for c in allowed_cap)

        with self._locked():
            rec = self._records.get(str(object_id))
            live_ent = _entity_to_dict(self._kernel.get_entity(str(object_id)))
            if rec is None:
                return {"ok": False, "error": "not_found", "reason": f"unknown object {object_id!r}"}

            target_vis = (
                tuple(live_ent["vis"]) if live_ent is not None else tuple(rec.spec.vis)
            )
            target_owner = (
                str(live_ent["owner"]) if live_ent is not None else str(rec.spec.owner)
            )

            # Check cross-vis & reversible capability boundary before acting.
            b_res = self._kernel.check_boundary(
                actor,
                target_id=rec.spec.id if live_ent is not None else "",
                target_vis=target_vis,
                effect="reversible",
                required_cap=frozenset({"reversible"}),
                allowed_cap=norm_allowed_cap,
            )
            if (
                not is_visible_to(
                    actor, vis=target_vis, owner=target_owner, entity_id=rec.spec.id
                )
                or "reversible" not in norm_allowed_cap
                or not _kernel_ok(b_res)
            ):
                return {
                    "ok": False,
                    "error": "boundary_denied",
                    "reason": "unmount denied by visibility or capability boundary",
                    "boundary": b_res,
                }

            if not rec.mounted:
                return {
                    "ok": False,
                    "error": "not_mounted",
                    "reason": f"object {object_id!r} is not currently mounted",
                }

            rm_res = self._kernel.remove_entity(
                rec.spec.id,
                actor_id=actor,
                effect="reversible",
                allowed_cap=norm_allowed_cap,
            )
            if not _kernel_ok(rm_res):
                return {
                    "ok": False,
                    "error": "kernel_remove_refused",
                    "reason": str(rm_res.get("reason") or rm_res.get("error") or "remove_entity failed"),
                    "kernel": rm_res,
                }

            now_ts = time.time()
            rec.mounted = False
            rec.unmounted_at = now_ts
            rec.entity_snapshot = None
            receipt = self._record_audit_locked(
                rec,
                event="unmount",
                actor_id=actor,
                detail={
                    "previous_version": live_ent["version"] if live_ent is not None else 1
                },
            )
            self._persist_locked()
            return {
                "ok": True,
                "object_id": rec.spec.id,
                "mounted": False,
                "receipt": receipt,
                "kernel": rm_res,
            }

    def invoke(
        self,
        actor_id: str,
        object_id: str,
        action_name: str,
        args: dict[str, Any] | None = None,
        *,
        expected_version: int | None = None,
        allowed_cap: frozenset[str],
        branch_id: str = "",
    ) -> dict[str, Any]:
        """Execute a mounted object's sandboxed 0-LLM action and commit through ``WorldKernelPort``."""
        actor = str(actor_id or "").strip()
        if not actor:
            return {"ok": False, "error": "invalid_actor", "reason": "actor_id must be non-empty"}
        if args is not None and not isinstance(args, Mapping):
            return {"ok": False, "error": "invalid_args", "reason": "args must be a dict or None"}
        norm_allowed_cap = frozenset(str(c) for c in allowed_cap)

        with self._locked():
            rec = self._records.get(str(object_id))
            live_ent = _entity_to_dict(self._kernel.get_entity(str(object_id)))
            if rec is None or not rec.mounted or live_ent is None:
                return {
                    "ok": False,
                    "error": "not_mounted",
                    "reason": f"object {object_id!r} is not mounted",
                }

            live_vis = tuple(live_ent["vis"])
            live_owner = str(live_ent["owner"])
            live_cap = frozenset(live_ent["cap"])
            object_cap = frozenset(rec.spec.cap) & live_cap
            effective_allowed_cap = norm_allowed_cap & object_cap

            candidate_action = rec.spec.actions.get(str(action_name))
            probe_effect = candidate_action.effect if candidate_action is not None else "read"

            # 1. Visibility check FIRST so private objects never leak action existence.
            if not is_visible_to(
                actor, vis=live_vis, owner=live_owner, entity_id=rec.spec.id
            ):
                b_res = self._kernel.check_boundary(
                    actor,
                    target_id=rec.spec.id,
                    target_vis=live_vis,
                    effect=probe_effect,
                    required_cap=frozenset({probe_effect}),
                    allowed_cap=effective_allowed_cap,
                )
                return {
                    "ok": False,
                    "error": "boundary_denied",
                    "reason": "cross_vis_denied",
                    "boundary": b_res,
                }

            if candidate_action is None:
                return {
                    "ok": False,
                    "error": "unknown_action",
                    "reason": f"object {object_id!r} has no action {action_name!r}",
                }

            # 2. Capability check against intersection of caller allowed_cap and object cap.
            req_cap = frozenset({candidate_action.effect})
            b_res = self._kernel.check_boundary(
                actor,
                target_id=rec.spec.id,
                target_vis=live_vis,
                effect=candidate_action.effect,
                required_cap=req_cap,
                allowed_cap=effective_allowed_cap,
            )
            if candidate_action.effect not in effective_allowed_cap or not _kernel_ok(b_res):
                return {
                    "ok": False,
                    "error": "boundary_denied",
                    "reason": (
                        f"action effect {candidate_action.effect!r} denied under effective cap "
                        f"{sorted(effective_allowed_cap)}"
                    ),
                    "boundary": b_res,
                }

            # 3. Prepare isolated deep-copied state and visible ref snapshots.
            sources_snapshot = self._collect_visible_sources_locked(actor, live_ent["refs"])
            state_view, args_copy, ctx_view = _build_action_inputs(
                entity_id=rec.spec.id,
                kind=live_ent["kind"],
                owner=live_owner,
                version=int(live_ent["version"]),
                entity_state=str(live_ent["state"]),
                vis=live_vis,
                cap=object_cap,
                refs=live_ent["refs"],
                payload=live_ent["payload"],
                actor_id=actor,
                call_args=args,
                dry_run=False,
                sources=sources_snapshot,
            )

            exec_res = _execute_sandboxed_action(
                candidate_action,
                state_view=state_view,
                call_args=args_copy,
                ctx_view=ctx_view,
            )
            if not exec_res.get("ok"):
                if exec_res.get("error") == "read_effect_mutation_forbidden":
                    b_mut = self._kernel.check_boundary(
                        actor,
                        target_id=rec.spec.id,
                        target_vis=live_vis,
                        effect="reversible",
                        required_cap=frozenset({"reversible"}),
                        allowed_cap=frozenset({"read"}),
                    )
                    exec_res["boundary"] = b_mut
                return {
                    "ok": False,
                    "object_id": rec.spec.id,
                    "action": candidate_action.name,
                    "error": exec_res["error"],
                    "reason": exec_res.get("reason", ""),
                    **(
                        {"boundary": exec_res["boundary"]}
                        if "boundary" in exec_res
                        else {}
                    ),
                }

            out = exec_res["output"]

            # 4. Commit through WorldKernelPort so all 5 pure-attribute world rules fire.
            if candidate_action.effect == "read":
                k_res = self._kernel.record_action(
                    actor,
                    target_id=rec.spec.id,
                    effect="read",
                    cost=float(candidate_action.cost),
                    branch_id=branch_id,
                    fatigue_delta=float(candidate_action.cost),
                    allowed_cap=effective_allowed_cap,
                )
                if not _kernel_ok(k_res):
                    return {
                        "ok": False,
                        "object_id": rec.spec.id,
                        "action": candidate_action.name,
                        "error": "kernel_action_refused",
                        "reason": str(k_res.get("reason") or k_res.get("error") or "record_action failed"),
                        "kernel": k_res,
                    }
                return {
                    "ok": True,
                    "object_id": rec.spec.id,
                    "action": candidate_action.name,
                    "effect": "read",
                    "version": int(live_ent["version"]),
                    "state": str(live_ent["state"]),
                    "result": out.get("result"),
                    "kernel": k_res,
                }

            write_kwargs: dict[str, Any] = {
                "actor_id": actor,
                "expected_version": expected_version,
                "payload": out.get("payload"),
                "payload_patch": out.get("payload_patch"),
                "refs": (
                    tuple(str(r) for r in out["refs"])
                    if "refs" in out and out["refs"] is not None
                    else None
                ),
                "state": out.get("state"),
                "effect": candidate_action.effect,
                "cost": float(candidate_action.cost),
                "branch_id": branch_id,
                "allowed_cap": effective_allowed_cap,
            }
            if "expires_at" in out:
                write_kwargs["expires_at"] = (
                    None if out["expires_at"] is None else float(out["expires_at"])
                )

            k_res = self._kernel.write_entity(rec.spec.id, **write_kwargs)
            refreshed = _entity_to_dict(self._kernel.get_entity(rec.spec.id))
            if refreshed is not None:
                rec.entity_snapshot = refreshed
                self._persist_locked()

            if not _kernel_ok(k_res):
                return {
                    "ok": False,
                    "object_id": rec.spec.id,
                    "action": candidate_action.name,
                    "error": str(k_res.get("error") or k_res.get("status") or "write_rejected"),
                    "reason": str(k_res.get("reason") or "kernel refused write_entity"),
                    "conflict": bool(
                        k_res.get("conflict") is True or k_res.get("status") == "conflict"
                    ),
                    "version": (
                        int(refreshed["version"]) if refreshed is not None else int(live_ent["version"])
                    ),
                    "state": (
                        str(refreshed["state"]) if refreshed is not None else str(live_ent["state"])
                    ),
                    "kernel": k_res,
                }

            final_ent = refreshed if refreshed is not None else live_ent
            return {
                "ok": True,
                "object_id": rec.spec.id,
                "action": candidate_action.name,
                "effect": candidate_action.effect,
                "version": int(final_ent["version"]),
                "state": str(final_ent["state"]),
                "payload": copy.deepcopy(final_ent["payload"]),
                "expires_at": final_ent["expires_at"],
                "result": out.get("result"),
                "kernel": k_res,
            }

    def _collect_visible_sources_locked(
        self,
        actor_id: str,
        ref_ids: Iterable[str],
    ) -> dict[str, dict[str, Any]]:
        sources: dict[str, dict[str, Any]] = {}
        for ref_id in ref_ids:
            ref_ent = _entity_to_dict(self._kernel.get_entity(str(ref_id)))
            if ref_ent is None:
                continue
            if not is_visible_to(
                actor_id,
                vis=ref_ent["vis"],
                owner=ref_ent["owner"],
                entity_id=ref_ent["id"],
            ):
                continue
            sources[str(ref_id)] = {
                "id": ref_ent["id"],
                "kind": ref_ent["kind"],
                "version": ref_ent["version"],
                "owner": ref_ent["owner"],
                "state": ref_ent["state"],
                "payload": copy.deepcopy(ref_ent["payload"]),
                "updated_at": ref_ent["updated_at"],
                "expires_at": ref_ent["expires_at"],
            }
        return sources

    def _serialize_record_locked(self, rec: _ObjectRecord) -> dict[str, Any]:
        live_ent = (
            _entity_to_dict(self._kernel.get_entity(rec.spec.id)) if rec.mounted else None
        )
        if live_ent is not None:
            rec.entity_snapshot = live_ent
        src = live_ent if live_ent is not None else None
        try:
            current_hash = rec.spec.spec_hash()
        except (TypeError, ValueError):
            current_hash = ""
        return {
            "id": rec.spec.id,
            "kind": rec.spec.kind,
            "owner": src["owner"] if src is not None else rec.spec.owner,
            "vis": list(src["vis"]) if src is not None else list(rec.spec.vis),
            "cap": list(src["cap"]) if src is not None else sorted(rec.spec.cap),
            "refs": list(src["refs"]) if src is not None else list(rec.spec.refs),
            "payload": (
                copy.deepcopy(src["payload"])
                if src is not None
                else copy.deepcopy(rec.spec.payload)
            ),
            "state": src["state"] if src is not None else "unmounted",
            "version": int(src["version"]) if src is not None else 0,
            "updated_at": float(src["updated_at"]) if src is not None else rec.created_at,
            "expires_at": (
                src["expires_at"] if src is not None else rec.spec.expires_at
            ),
            "mounted": bool(rec.mounted and live_ent is not None),
            "test_passed": bool(rec.test_passed and rec.test_hash == current_hash),
            "test_hash": rec.test_hash,
            "spec_hash": current_hash,
            "composed_from": list(rec.composed_from),
            "spec": rec.spec.to_dict(),
            "view": copy.deepcopy(rec.spec.view),
            "actions": {k: v.to_dict() for k, v in rec.spec.actions.items()},
            "audit_receipts": copy.deepcopy(rec.audit_receipts),
        }

    def get_object(
        self,
        object_id: str,
        *,
        actor_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Return serialized object record, filtered by ``actor_id`` visibility when supplied."""
        with self._locked():
            rec = self._records.get(str(object_id))
            if rec is None:
                return None
            live_ent = (
                _entity_to_dict(self._kernel.get_entity(rec.spec.id))
                if rec.mounted
                else None
            )
            vis = live_ent["vis"] if live_ent is not None else rec.spec.vis
            owner = live_ent["owner"] if live_ent is not None else rec.spec.owner
            if actor_id is not None and not is_visible_to(
                actor_id, vis=vis, owner=owner, entity_id=rec.spec.id
            ):
                return None
            return self._serialize_record_locked(rec)

    def list_objects(
        self,
        *,
        mounted_only: bool = True,
        actor_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List registered objects with strict ``"*"`` lattice filtering when ``actor_id`` is set."""
        with self._locked():
            out: list[dict[str, Any]] = []
            for obj_id in sorted(self._records.keys()):
                rec = self._records[obj_id]
                if mounted_only and not rec.mounted:
                    continue
                live_ent = (
                    _entity_to_dict(self._kernel.get_entity(rec.spec.id))
                    if rec.mounted
                    else None
                )
                if mounted_only and live_ent is None:
                    continue
                vis = live_ent["vis"] if live_ent is not None else rec.spec.vis
                owner = live_ent["owner"] if live_ent is not None else rec.spec.owner
                if actor_id is not None and not is_visible_to(
                    actor_id, vis=vis, owner=owner, entity_id=rec.spec.id
                ):
                    continue
                out.append(self._serialize_record_locked(rec))
            return out


__all__ = [
    "CAP_TOKENS",
    "ENTITY_STATES",
    "SCHEMA",
    "ActionSpec",
    "Entity",
    "OpenObjectRegistry",
    "OpenObjectSpec",
    "WorldKernelPort",
    "is_visible_to",
    "validate_action_code",
    "validate_action_spec",
    "validate_declarative_view",
    "validate_open_object_spec",
]
