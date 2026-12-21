"""Ghost Bot v2 Milestone 2B: stateless cross-target projection, neutral physics, self-observation.

Pure Python 3.11+ standard library. Mirrors ``runtime/embodiment_runtime.mjs`` bit for bit.

Determinism scheme (shared with the JS runtime):

* Every number entering the projection is quantized once to an integer count of 1e-4 units with
  ``quantize(x) = floor(float(x) * 10000 + 0.5)`` (half-up). Both runtimes use IEEE-754 doubles,
  so this step is identical; every later step is integer arithmetic (``_div_half_up``), with no
  trigonometry or other transcendental functions anywhere.
* The projected frame therefore holds only ints, strings, booleans and ``None``. Its canonical
  form is sorted-key compact UTF-8 JSON (key order by code point), and ``projection_hash`` is the
  SHA-256 of that form computed without the hash field itself.
* Normalized space is ``[-1, 1]^2`` with y pointing up; pixel space has the origin top-left.
  Layer-local geometry (``r``, ``w``, ``h``, path data) is in normalized units, SVG orientation.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "FALLBACK_TIERS",
    "FORBIDDEN_FIELDS",
    "PHYSICAL_EVENT_KEYS",
    "PHYSICAL_EVENT_KINDS",
    "PHYSICAL_STATE_KEYS",
    "PROJECTION_SCHEMA",
    "SELF_OBS_SCHEMA",
    "THEME_TOKENS",
    "PhysicalState",
    "Q",
    "build_self_observation",
    "canonical_json",
    "hit_test_projection",
    "project_embodiment",
    "quantize",
    "render_svg_preview",
    "round4",
    "validate_physical_event",
    "validate_physical_state",
]

PROJECTION_SCHEMA = "embodiment-projection-v2"
SELF_OBS_SCHEMA = "embodiment-self-obs-v2"
FALLBACK_TIERS = ("bound_asset", "procedural_pack", "monogram", "neutral_shell")
PHYSICAL_EVENT_KINDS = (
    "pointer_contact",
    "pointer_move",
    "pointer_drag",
    "pointer_release",
    "pointer_dwell",
    "viewport_focus",
)
FORBIDDEN_FIELDS = frozenset(
    {
        "mood",
        "emotion",
        "affection",
        "personality",
        "gesture",
        "blush",
        "smile",
        "dialogue",
        "script",
        "intent",
        "forced_reaction",
        "outfit",
        "head",
        "face",
    }
)
PHYSICAL_STATE_KEYS = (
    "active",
    "activity_level",
    "phase_rad",
    "motion_dx",
    "motion_dy",
    "scale_pulse",
    "speaking_amplitude",
    "theme",
    "viewport_px",
)
PHYSICAL_EVENT_KEYS = (
    "kind",
    "x",
    "y",
    "dx",
    "dy",
    "dwell_ms",
    "target_object_id",
    "timestamp",
    "source_view",
)
THEME_TOKENS: dict[str, dict[str, str]] = {
    "light": {
        "accent": "#0969da",
        "bg": "#ffffff",
        "fg": "#1f2328",
        "muted": "#656d76",
        "shell": "#d0d7de",
        "stroke": "#1f2328",
    },
    "dark": {
        "accent": "#4493f8",
        "bg": "#0d1117",
        "fg": "#e6edf3",
        "muted": "#8d96a0",
        "shell": "#30363d",
        "stroke": "#e6edf3",
    },
}
MONOGRAM_PALETTE = ("#cf222e", "#bf8700", "#1a7f37", "#0969da", "#8250df", "#bf3989")
SAFE_ASSET_MIMES = frozenset({"image/png", "image/webp", "image/jpeg", "image/svg+xml"})
LAYER_KINDS = frozenset({"vector_svg", "primitive", "bitmap_ref", "monogram"})
RECENT_INTERACTIONS_MAX = 16

Q = 10000
_NUM_LIMIT = 1e11
_STR_LIMIT = 4096
_DATA_STR_LIMIT = 1_000_000  # layer data strings (e.g. an inline svg asset); ids stay short
_ID_LIMIT = 128
# Patterns are ASCII-explicit with no flags so Python ``re`` and JS ``RegExp`` agree exactly
# (no Unicode-aware word boundaries, whitespace classes or IGNORECASE folding). Anchored checks use ``fullmatch``.
_HEX64 = re.compile(r"[0-9a-f]{64}")
_COLOR = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})")
_PATH_D = re.compile(r"[MmLlHhVvCcSsQqTtAaZz0-9eE.,+\- ]{1,65536}")
_INJECTION = re.compile(
    r"<[ \t\r\n]*/?[ \t\r\n]*(?:[Ss][Cc][Rr][Ii][Pp][Tt]|[Ff][Oo][Rr][Ee][Ii][Gg][Nn][Oo][Bb][Jj][Ee][Cc][Tt]|[Ii][Ff][Rr][Aa][Mm][Ee]|[Oo][Bb][Jj][Ee][Cc][Tt]|[Ee][Mm][Bb][Ee][Dd])"
    r"|[Jj][Aa][Vv][Aa][Ss][Cc][Rr][Ii][Pp][Tt][ \t\r\n]*:"
    r"|[Vv][Bb][Ss][Cc][Rr][Ii][Pp][Tt][ \t\r\n]*:"
    r"|[Dd][Aa][Tt][Aa][ \t\r\n]*:[ \t\r\n]*[Tt][Ee][Xx][Tt]/[Hh][Tt][Mm][Ll]"
    r"|(?<![A-Za-z0-9_])[Oo][Nn][A-Za-z]+[ \t\r\n]*="
)
_SAFE_URI = re.compile(r"(?:https://[^ \t\r\n\"'<>]+|data:image/(?:png|webp|jpeg);base64,[A-Za-z0-9+/=]+|[A-Za-z0-9._\-/]+)")

_PATH_NUMBER = re.compile(r"-?(?:[0-9]+[.]?[0-9]*|[.][0-9]+)(?:[eE][-+]?[0-9]+)?")

# Unit vertices (radius 1, apex up, SVG y-down) for named regular polygons, precomputed and
# quantized once so neither runtime evaluates trigonometry.
_REGULAR = {
    "triangle": ((0, -10000), (-8660, 5000), (8660, 5000)),
    "pentagon": ((0, -10000), (-9511, -3090), (-5878, 8090), (5878, 8090), (9511, -3090)),
    "hexagon": ((0, -10000), (-8660, -5000), (-8660, 5000), (0, 10000), (8660, 5000), (8660, -5000)),
    "heptagon": ((0, -10000), (-7818, -6235), (-9749, 2225), (-4339, 9010), (4339, 9010), (9749, 2225), (7818, -6235)),
    "octagon": ((0, -10000), (-7071, -7071), (-10000, 0), (-7071, 7071), (0, 10000), (7071, 7071), (10000, 0), (7071, -7071)),
}

_DEFAULT_HALF = {"carrier": 8000, "attachment": 2500}


# ── numeric core ────────────────────────────────────────────────────────────────


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def quantize(value: Any) -> int:
    """Half-up quantization to an integer count of 1e-4 units (shared with JS ``quantize``)."""
    if not _is_number(value):
        raise ValueError(f"expected a number, got {type(value).__name__}")
    f = float(value)
    if not math.isfinite(f) or abs(f) > _NUM_LIMIT:
        raise ValueError("number must be finite and within +/-1e11")
    return math.floor(f * 10000.0 + 0.5)


def round4(value: Any) -> float:
    """Half-up fixed 4-decimal rounding."""
    return quantize(value) / Q


def _div_half_up(n: int, d: int) -> int:
    """Integer division rounding half up (``d > 0``)."""
    return (2 * n + d) // (2 * d)


def _fmt_q(q: int) -> str:
    """Render a quantized int as a minimal decimal string (``12500 -> '1.25'``)."""
    sign = "-" if q < 0 else ""
    a = -q if q < 0 else q
    whole, frac = divmod(a, Q)
    if frac == 0:
        return f"{sign}{whole}"
    return f"{sign}{whole}.{frac:04d}".rstrip("0")


# ── validation helpers ──────────────────────────────────────────────────────────


def _ascii_lower(text: str) -> str:
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


def _check_str(
    value: Any,
    field: str,
    *,
    limit: int = _STR_LIMIT,
    allow_empty: bool = True,
    allow_whitespace: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field}: expected a string")
    if len(value) > limit:
        raise ValueError(f"{field}: longer than {limit} chars")
    if not allow_empty and not value:
        raise ValueError(f"{field}: must not be empty")
    for ch in value:
        o = ord(ch)
        if allow_whitespace and o in (0x09, 0x0A, 0x0D):
            continue
        if o < 0x20 or o == 0x7F or 0xD800 <= o <= 0xDFFF:
            raise ValueError(f"{field}: control characters or lone surrogates are not allowed")
    if _INJECTION.search(value):
        raise ValueError(f"{field}: script or event-handler content is not allowed")
    return value


def _check_key(key: Any, where: str) -> str:
    _check_str(key, f"{where} key", limit=_ID_LIMIT, allow_empty=False)
    low = _ascii_lower(key)
    if low in FORBIDDEN_FIELDS:
        raise ValueError(f"{where}: forbidden field {key!r}")
    if low.startswith("on"):
        raise ValueError(f"{where}: event-handler style key {key!r} is not allowed")
    return key


def _sanitize_data(value: Any, where: str, depth: int = 0) -> Any:
    """Deep-copy layer data into the canonical value domain (numbers quantized)."""
    if depth > 8:
        raise ValueError(f"{where}: nesting too deep")
    if value is None or isinstance(value, bool):
        return value
    if _is_number(value):
        return quantize(value)
    if isinstance(value, str):
        return _check_str(value, where, limit=_DATA_STR_LIMIT, allow_whitespace=True)
    if isinstance(value, Mapping):
        return {_check_key(k, where): _sanitize_data(v, f"{where}.{k}", depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if len(value) > 256:
            raise ValueError(f"{where}: too many items")
        return [_sanitize_data(v, f"{where}[]", depth + 1) for v in value]
    raise ValueError(f"{where}: unsupported value type {type(value).__name__}")


def _num(raw: Mapping[str, Any], key: str, default: float, lo: float | None, hi: float | None, where: str) -> int:
    value = raw.get(key, default)
    if not _is_number(value):
        raise ValueError(f"{where}.{key}: expected a number")
    f = float(value)
    if not math.isfinite(f):
        raise ValueError(f"{where}.{key}: must be finite")
    if (lo is not None and f < lo) or (hi is not None and f > hi):
        raise ValueError(f"{where}.{key}: out of range [{lo}, {hi}]")
    return quantize(f)


def _as_int(value: Any) -> Any:
    """Integral floats count as ints (JSON ``128.0`` is ``128`` in JS)."""
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return value


def _reject_unknown(raw: Mapping[str, Any], allowed: Iterable[str], where: str) -> None:
    allowed_set = set(allowed)
    for key in raw:
        if not isinstance(key, str):
            raise ValueError(f"{where}: non-string key")
        if _ascii_lower(key) in FORBIDDEN_FIELDS:
            raise ValueError(f"{where}: forbidden field {key!r}")
        if key not in allowed_set:
            raise ValueError(f"{where}: unknown field {key!r}")


def _as_mapping(obj: Any) -> Any:
    if obj is None or isinstance(obj, Mapping):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    raise ValueError("expected a mapping or an object with to_dict()")


# ── neutral physical state q_i(t) ──────────────────────────────────────────────


@dataclass(frozen=True)
class PhysicalState:
    """Objective physical/runtime signals only. No psychological or humanoid fields."""

    active: bool = False
    activity_level: float = 0.0
    phase_rad: float = 0.0
    motion_dx: float = 0.0
    motion_dy: float = 0.0
    scale_pulse: float = 1.0
    speaking_amplitude: float = 0.0
    theme: str = "light"
    viewport_px: int = 128

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> PhysicalState:
        return validate_physical_state(raw)

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in PHYSICAL_STATE_KEYS}

    def quantized(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "activity_level": quantize(self.activity_level),
            "motion_dx": quantize(self.motion_dx),
            "motion_dy": quantize(self.motion_dy),
            "phase_rad": quantize(self.phase_rad),
            "scale_pulse": quantize(self.scale_pulse),
            "speaking_amplitude": quantize(self.speaking_amplitude),
            "theme": self.theme,
            "viewport_px": self.viewport_px,
        }


def validate_physical_state(raw: Mapping[str, Any] | PhysicalState | None) -> PhysicalState:
    """Fail-closed validation of ``q_i(t)``; unknown and psychological/humanoid keys are rejected."""
    if isinstance(raw, PhysicalState):
        raw = raw.to_dict()
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ValueError("physical_state: expected a mapping")
    where = "physical_state"
    _reject_unknown(raw, PHYSICAL_STATE_KEYS, where)
    active = raw.get("active", False)
    if not isinstance(active, bool):
        raise ValueError(f"{where}.active: expected a bool")
    theme = raw.get("theme", "light")
    if not isinstance(theme, str) or theme not in THEME_TOKENS:
        raise ValueError(f"{where}.theme: must be 'light' or 'dark'")
    viewport = _as_int(raw.get("viewport_px", 128))
    if not isinstance(viewport, int) or isinstance(viewport, bool) or not 16 <= viewport <= 2048:
        raise ValueError(f"{where}.viewport_px: expected an int in [16, 2048]")
    q = {
        "activity_level": _num(raw, "activity_level", 0.0, 0.0, 1.0, where),
        "phase_rad": _num(raw, "phase_rad", 0.0, -_NUM_LIMIT, _NUM_LIMIT, where),
        "motion_dx": _num(raw, "motion_dx", 0.0, -1.0, 1.0, where),
        "motion_dy": _num(raw, "motion_dy", 0.0, -1.0, 1.0, where),
        "scale_pulse": _num(raw, "scale_pulse", 1.0, 0.5, 1.5, where),
        "speaking_amplitude": _num(raw, "speaking_amplitude", 0.0, 0.0, 1.0, where),
    }
    return PhysicalState(
        active=active,
        theme=theme,
        viewport_px=viewport,
        **{k: v / Q for k, v in q.items()},
    )


# ── neutral physical events u ──────────────────────────────────────────────────


def validate_physical_event(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Fail-closed validation of a neutral physical interaction event; returns a normalized copy."""
    if not isinstance(raw, Mapping):
        raise ValueError("physical_event: expected a mapping")
    where = "physical_event"
    _reject_unknown(raw, PHYSICAL_EVENT_KEYS, where)
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in PHYSICAL_EVENT_KINDS:
        raise ValueError(f"{where}.kind: must be one of {PHYSICAL_EVENT_KINDS}")
    for required in ("x", "y", "timestamp"):
        if required not in raw:
            raise ValueError(f"{where}.{required}: required")
    target = raw.get("target_object_id")
    if target is not None:
        _check_str(target, f"{where}.target_object_id", limit=_ID_LIMIT, allow_empty=False)
    source_view = _check_str(raw.get("source_view", ""), f"{where}.source_view", limit=64)
    q = {
        "x": _num(raw, "x", 0.0, -1.0, 1.0, where),
        "y": _num(raw, "y", 0.0, -1.0, 1.0, where),
        "dx": _num(raw, "dx", 0.0, -2.0, 2.0, where),
        "dy": _num(raw, "dy", 0.0, -2.0, 2.0, where),
        "dwell_ms": _num(raw, "dwell_ms", 0, 0.0, _NUM_LIMIT, where),
        "timestamp": _num(raw, "timestamp", 0.0, 0.0, _NUM_LIMIT, where),
    }
    return {
        "kind": kind,
        **{k: v / Q for k, v in q.items()},
        "target_object_id": target,
        "source_view": source_view,
    }


def _event_quantized(event: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "dwell_ms": quantize(event["dwell_ms"]),
        "dx": quantize(event["dx"]),
        "dy": quantize(event["dy"]),
        "kind": event["kind"],
        "source_view": event["source_view"],
        "target_object_id": event["target_object_id"],
        "timestamp": quantize(event["timestamp"]),
        "x": quantize(event["x"]),
        "y": quantize(event["y"]),
    }


# ── embodiment input (2A ``EmbodimentState.to_dict()`` shape) ──────────────────


def _hex64_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and _HEX64.fullmatch(value) else None


def _opt_str(value: Any, field: str, limit: int = _STR_LIMIT) -> str | None:
    if value is None:
        return None
    return _check_str(value, field, limit=limit)


def _layer(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where}: expected a mapping")
    _reject_unknown(raw, ("id", "kind", "z", "data"), where)
    layer_id = _check_str(raw.get("id"), f"{where}.id", limit=_ID_LIMIT, allow_empty=False)
    kind = _check_str(raw.get("kind"), f"{where}.kind", limit=_ID_LIMIT, allow_empty=False)
    data = raw.get("data", {})
    if not isinstance(data, Mapping):
        raise ValueError(f"{where}.data: expected a mapping")
    return {
        "id": layer_id,
        "kind": kind,
        "z": _num(raw, "z", 0.0, -_NUM_LIMIT, _NUM_LIMIT, where),
        "data": _sanitize_data(data, f"{where}.data"),
    }


def _ref_points(raw: Any) -> dict[str, dict[str, int]]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("carrier.ref_points: expected a mapping")
    out: dict[str, dict[str, int]] = {}
    for name, point in raw.items():
        _check_key(name, "carrier.ref_points")
        where = f"carrier.ref_points.{name}"
        if not isinstance(point, Mapping):
            raise ValueError(f"{where}: expected a mapping")
        _reject_unknown(point, ("name", "x", "y", "z"), where)
        out[name] = {
            "x": _num(point, "x", 0.0, -1.0, 1.0, where),
            "y": _num(point, "y", 0.0, -1.0, 1.0, where),
            "z": _num(point, "z", 0.0, -_NUM_LIMIT, _NUM_LIMIT, where),
        }
    return out


def _attachment(raw: Any, index: int) -> dict[str, Any]:
    where = f"attachments[{index}]"
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where}: expected a mapping")
    _reject_unknown(raw, ("object_id", "visual_hash", "kind", "layer", "transform", "owner", "version"), where)
    transform = raw.get("transform") or {}
    if not isinstance(transform, Mapping):
        raise ValueError(f"{where}.transform: expected a mapping")
    tw = f"{where}.transform"
    _reject_unknown(transform, ("x", "y", "z", "scale", "rotation_deg", "ref_point"), tw)
    scale = transform.get("scale", 1.0)
    if not _is_number(scale) or not (0.0 < float(scale) <= 4.0):
        raise ValueError(f"{tw}.scale: expected a number in (0, 4]")
    ref_point = transform.get("ref_point")
    if ref_point is not None:
        _check_str(ref_point, f"{tw}.ref_point", limit=_ID_LIMIT)
    version = _as_int(raw.get("version", 0))
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise ValueError(f"{where}.version: expected a non-negative int")
    return {
        "object_id": _check_str(raw.get("object_id"), f"{where}.object_id", limit=_ID_LIMIT, allow_empty=False),
        "visual_hash": _check_str(raw.get("visual_hash", ""), f"{where}.visual_hash", limit=_ID_LIMIT),
        "kind": _check_str(raw.get("kind", ""), f"{where}.kind", limit=_ID_LIMIT),
        "owner": _check_str(raw.get("owner", ""), f"{where}.owner", limit=_ID_LIMIT),
        "version": version,
        "layer": _layer(raw.get("layer"), f"{where}.layer"),
        "transform": {
            "x": _num(transform, "x", 0.0, -4.0, 4.0, tw),
            "y": _num(transform, "y", 0.0, -4.0, 4.0, tw),
            "z": _num(transform, "z", 1.0, -_NUM_LIMIT, _NUM_LIMIT, tw),
            "scale": quantize(scale),
            "rotation_deg": _num(transform, "rotation_deg", 0.0, -36000.0, 36000.0, tw),
            "ref_point": ref_point,
        },
    }


def _normalize_embodiment(embodiment: Any) -> dict[str, Any]:
    """Validate and pick the fallback tier. Forbidden content raises; missing pieces fall back."""
    raw = _as_mapping(embodiment)
    norm: dict[str, Any] = {
        "tier": "neutral_shell",
        "fallback_reason": None,
        "pubkey_hex": None,
        "seed_hex": None,
        "carrier_kind": None,
        "carrier_hash": None,
        "pack_id": None,
        "asset": None,
        "carrier_layers": [],
        "ref_points": {},
        "attachments": [],
        "label": None,
    }
    if raw is None:
        norm["fallback_reason"] = "no_embodiment"
        return norm
    if not isinstance(raw, Mapping):
        raise ValueError("embodiment: expected a mapping")
    for key in raw:
        if isinstance(key, str) and _ascii_lower(key) in FORBIDDEN_FIELDS:
            raise ValueError(f"embodiment: forbidden field {key!r}")

    if "carrier" not in raw:
        _reject_unknown(raw, ("fallback_tier", "label", "seed_hex"), "embodiment")
        tier = raw.get("fallback_tier", "neutral_shell")
        if tier not in ("monogram", "neutral_shell"):
            raise ValueError("embodiment.fallback_tier: must be 'monogram' or 'neutral_shell'")
        label = _opt_str(raw.get("label"), "embodiment.label", 64)
        seed = _hex64_or_none(raw.get("seed_hex"))
        norm["seed_hex"] = seed
        if tier == "monogram" and (label or seed):
            norm["tier"] = "monogram"
            norm["label"] = label
        else:
            norm["fallback_reason"] = "explicit_neutral_shell" if tier == "neutral_shell" else "monogram_without_label"
        return norm

    _reject_unknown(raw, ("schema", "certificate", "carrier", "attachments"), "embodiment")
    cert = raw.get("certificate") or {}
    carrier = raw.get("carrier") or {}
    if not isinstance(cert, Mapping) or not isinstance(carrier, Mapping):
        raise ValueError("embodiment: certificate and carrier must be mappings")
    for key in list(cert) + list(carrier):
        if isinstance(key, str) and _ascii_lower(key) in FORBIDDEN_FIELDS:
            raise ValueError(f"embodiment: forbidden field {key!r}")
    norm["pubkey_hex"] = _hex64_or_none(cert.get("pubkey_hex"))
    norm["seed_hex"] = _hex64_or_none(carrier.get("seed_hex")) or _hex64_or_none(cert.get("seed_hex"))
    norm["carrier_kind"] = _opt_str(carrier.get("carrier_kind"), "carrier.carrier_kind", _ID_LIMIT)
    norm["carrier_hash"] = _hex64_or_none(carrier.get("carrier_hash")) or _hex64_or_none(cert.get("carrier_hash"))
    norm["pack_id"] = _opt_str(carrier.get("pack_id"), "carrier.pack_id", _ID_LIMIT)
    layers_raw = carrier.get("layers") or []
    if not isinstance(layers_raw, (list, tuple)):
        raise ValueError("carrier.layers: expected a list")
    norm["carrier_layers"] = [_layer(layer, f"carrier.layers[{i}]") for i, layer in enumerate(layers_raw)]
    norm["ref_points"] = _ref_points(carrier.get("ref_points"))
    atts_raw = raw.get("attachments") or []
    if not isinstance(atts_raw, (list, tuple)):
        raise ValueError("embodiment.attachments: expected a list")
    atts = [_attachment(a, i) for i, a in enumerate(atts_raw)]
    seen: set[str] = set()
    for a in atts:
        if a["object_id"] in seen:
            raise ValueError(f"attachments: duplicate object_id {a['object_id']!r}")
        seen.add(a["object_id"])
    norm["attachments"] = atts

    asset_uri = _opt_str(carrier.get("asset_uri"), "carrier.asset_uri") or ""
    asset_sha = _hex64_or_none(carrier.get("asset_sha256"))
    asset_mime = carrier.get("asset_mime")
    reasons: list[str] = []
    if norm["carrier_kind"] == "bound_asset":
        # The asset is bound by hash; a uri is optional (rendering falls back to a shell box).
        if asset_sha and isinstance(asset_mime, str) and asset_mime in SAFE_ASSET_MIMES:
            norm["tier"] = "bound_asset"
            safe_uri = asset_uri if asset_uri and _SAFE_URI.fullmatch(asset_uri) else ""
            norm["asset"] = {"mime": asset_mime, "sha256": asset_sha, "uri": safe_uri}
            return norm
        reasons.append("bound_asset_unusable")
    if norm["carrier_layers"]:
        norm["tier"] = "procedural_pack"
    elif norm["seed_hex"]:
        norm["tier"] = "monogram"
        reasons.append("no_carrier_layers")
    else:
        norm["tier"] = "neutral_shell"
        reasons.append("no_carrier_layers_or_seed")
    norm["fallback_reason"] = ",".join(reasons) or None
    return norm


# ── projection R_m ──────────────────────────────────────────────────────────────


def _qint(value: Any) -> int | None:
    """A quantized number from sanitized data (ints only; bools excluded)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _points(value: Any) -> list[tuple[int, int]]:
    """``[[x, y], ...]`` of quantized ints, or ``[]`` when the shape does not match."""
    if not isinstance(value, list) or not value:
        return []
    out = []
    for item in value:
        if not (isinstance(item, list) and len(item) == 2 and _qint(item[0]) is not None and _qint(item[1]) is not None):
            return []
        out.append((item[0], item[1]))
    return out


def _radius(data: Mapping[str, Any]) -> int | None:
    r = _qint(data.get("r"))
    return r if r is not None else _qint(data.get("radius"))


def _half_box(kind: str, data: Mapping[str, Any], source: str) -> tuple[int, int]:
    """Axis-aligned half extents ``(hx, hy)`` in normalized x1e4 units, before scaling.

    Rotation is not applied to the box (the hit box is the unrotated layer box).
    """
    r = _radius(data)
    if r is not None:
        return abs(r), abs(r)
    w, h = _qint(data.get("w")), _qint(data.get("h"))
    if w is not None or h is not None:
        return abs(w or 0) // 2, abs(h or 0) // 2
    rx, ry = _qint(data.get("rx")), _qint(data.get("ry"))
    if rx is not None or ry is not None:
        return abs(rx or 0), abs(ry or 0)
    bounds = data.get("bounds")
    if isinstance(bounds, list) and len(bounds) == 4 and all(_qint(b) is not None for b in bounds):
        return max(abs(bounds[0]), abs(bounds[2])), max(abs(bounds[1]), abs(bounds[3]))
    pts = _points(data.get("points"))
    if pts:
        return max(abs(px) for px, _ in pts), max(abs(py) for _, py in pts)
    span = _qint(data.get("span"))
    if span is not None:
        return abs(span), abs(span)
    if kind == "bitmap_ref":
        return Q, Q  # drawn over the full [-1, 1] box
    if kind == "vector_svg":
        # Bounding square over every coordinate in the path data, about the layer origin
        # (exact for absolute commands; relative commands are documented as approximate).
        paths = data.get("paths")
        items = paths if isinstance(paths, list) else [data]
        best = None
        for item in items:
            d = item.get("d") if isinstance(item, Mapping) else None
            if isinstance(d, str) and _PATH_D.fullmatch(d):
                for token in _PATH_NUMBER.findall(d):
                    v = abs(quantize(float(token)))
                    best = v if best is None or v > best else best
        if best is not None:
            return best, best
    half = _DEFAULT_HALF[source]
    return half, half


def _base_layers(norm: Mapping[str, Any]) -> list[dict[str, Any]]:
    tier = norm["tier"]
    if tier == "bound_asset":
        # A 2A bound carrier already declares its asset layer; synthesize one only when absent.
        if norm["carrier_layers"]:
            return [dict(layer) for layer in norm["carrier_layers"]]
        return [{"id": "carrier:asset", "kind": "bitmap_ref", "z": 0, "data": dict(norm["asset"])}]
    if tier == "procedural_pack":
        return [dict(layer) for layer in norm["carrier_layers"]]
    if tier == "monogram":
        seed = norm["seed_hex"]
        label = norm["label"] if norm["label"] else (seed[:2] if seed else "")
        label = "".join(list(label)[:2])
        color_index = int(seed[:2], 16) % len(MONOGRAM_PALETTE) if seed else 0
        return [
            {
                "id": "carrier:monogram",
                "kind": "monogram",
                "z": 0,
                "data": {"fill": MONOGRAM_PALETTE[color_index], "label": label, "r": 8000},
            }
        ]
    return [{"id": "carrier:neutral_shell", "kind": "primitive", "z": 0, "data": {"fill": "token:shell", "r": 8000, "shape": "circle"}}]


def _frame_without_hash(norm: Mapping[str, Any], phys: PhysicalState) -> dict[str, Any]:
    pq = phys.quantized()
    viewport = phys.viewport_px
    pulse = pq["scale_pulse"]
    offset_x = _div_half_up(pq["motion_dx"] * 500, Q)
    offset_y = _div_half_up(pq["motion_dy"] * 500, Q)
    unit = viewport * 5000  # pixels per normalized unit, x1e4

    entries: list[dict[str, Any]] = []
    for layer in _base_layers(norm):
        entries.append(
            {
                "source": "carrier",
                "source_rank": 0,
                "id": layer["id"],
                "object_id": None,
                "kind": layer["kind"],
                "z": layer["z"],
                "x": 0,
                "y": 0,
                "scale": Q,
                "rotation": 0,
                "data": layer["data"],
            }
        )
    for att in norm["attachments"]:
        t = att["transform"]
        ref = norm["ref_points"].get(t["ref_point"]) if t["ref_point"] else None
        rx, ry, rz = (ref["x"], ref["y"], ref["z"]) if ref else (0, 0, 0)
        entries.append(
            {
                "source": "attachment",
                "source_rank": 1,
                "id": att["layer"]["id"],
                "object_id": att["object_id"],
                "kind": att["layer"]["kind"],
                "z": rz + t["z"] + att["layer"]["z"],
                "x": rx + t["x"],
                "y": ry + t["y"],
                "scale": t["scale"],
                "rotation": t["rotation_deg"],
                "data": att["layer"]["data"],
            }
        )
    entries.sort(key=lambda e: (e["z"], e["source_rank"], e["id"].encode("utf-8"), (e["object_id"] or "").encode("utf-8")))

    layers: list[dict[str, Any]] = []
    for e in entries:
        x = _div_half_up(e["x"] * pulse, Q) + offset_x
        y = _div_half_up(e["y"] * pulse, Q) + offset_y
        eff_scale = _div_half_up(e["scale"] * pulse, Q)
        bx, by = _half_box(e["kind"], e["data"], e["source"])
        half_w = _div_half_up(bx * eff_scale, Q)
        half_h = _div_half_up(by * eff_scale, Q)
        layers.append(
            {
                "data": e["data"],
                "half_h": half_h,
                "half_w": half_w,
                "id": e["id"],
                "kind": e["kind"],
                "object_id": e["object_id"],
                "px": _div_half_up((x + Q) * viewport, 2),
                "py": _div_half_up((Q - y) * viewport, 2),
                "rotation": e["rotation"],
                "scale": eff_scale,
                "source": e["source"],
                "source_rank": e["source_rank"],
                "unit_scale": _div_half_up(unit * eff_scale, Q),
                "visible": max(half_w, half_h) * viewport >= Q,
                "x": x,
                "y": y,
                "z": e["z"],
            }
        )
    return {
        "fallback_reason": norm["fallback_reason"],
        "identity": {
            "carrier_hash": norm["carrier_hash"],
            "carrier_kind": norm["carrier_kind"],
            "pack_id": norm["pack_id"],
            "pubkey_hex": norm["pubkey_hex"],
            "seed_hex": norm["seed_hex"],
        },
        "layers": layers,
        "physical": pq,
        "schema": PROJECTION_SCHEMA,
        "theme": phys.theme,
        "tier": norm["tier"],
        "tokens": dict(THEME_TOKENS[phys.theme]),
        "transform": {"offset_x": offset_x, "offset_y": offset_y, "pulse": pulse, "unit": unit},
        "viewport_px": viewport,
    }


def canonical_json(value: Any) -> str:
    """Sorted-key compact JSON; the frame domain holds only ints, strings, bools, None."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _hash_frame(frame: Mapping[str, Any]) -> str:
    body = {k: v for k, v in frame.items() if k != "projection_hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def project_embodiment(embodiment: Any, physical_state: Mapping[str, Any] | PhysicalState | None = None) -> dict[str, Any]:
    """Stateless 0-LLM projection ``R_m(phi_i, W_i(t), q_i(t))``. Pure: no clock, no randomness, no mutation."""
    norm = _normalize_embodiment(embodiment)
    phys = validate_physical_state(physical_state)
    frame = _frame_without_hash(norm, phys)
    frame["projection_hash"] = _hash_frame(frame)
    return frame


# ── SVG preview ─────────────────────────────────────────────────────────────────


def _xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;")


def _color(value: Any, tokens: Mapping[str, str], default: str) -> str:
    if isinstance(value, str):
        if value.startswith("token:") and value[6:] in tokens:
            return tokens[value[6:]]
        if _COLOR.fullmatch(value):
            return _ascii_lower(value)
        if value == "none":
            return "none"
    return tokens[default]


def _q_attr(data: Mapping[str, Any], key: str, default: int) -> str:
    v = _qint(data.get(key))
    return _fmt_q(default if v is None else v)


def _layer_svg(layer: Mapping[str, Any], tokens: Mapping[str, str]) -> str:
    data = layer["data"]
    kind = layer["kind"]
    fill = _color(data.get("fill"), tokens, "accent" if layer["source"] == "attachment" else "fg")
    stroke = _color(data.get("stroke"), tokens, "stroke") if "stroke" in data else "none"
    stroke_attr = f' stroke="{stroke}" stroke-width="1" vector-effect="non-scaling-stroke"' if stroke != "none" else ""
    if kind == "primitive":
        shape = data.get("shape", "circle")
        if shape == "rect":
            w = _qint(data.get("w"))
            h = _qint(data.get("h"))
            w = 5000 if w is None else abs(w)
            h = 5000 if h is None else abs(h)
            return (
                f'<rect x="{_fmt_q(-(w // 2))}" y="{_fmt_q(-(h // 2))}" width="{_fmt_q(w)}" height="{_fmt_q(h)}" '
                f'fill="{fill}"{stroke_attr}/>'
            )
        if shape == "ellipse":
            return f'<ellipse rx="{_q_attr(data, "rx", 5000)}" ry="{_q_attr(data, "ry", 3000)}" fill="{fill}"{stroke_attr}/>'
        if shape == "polygon":
            pts = _points(data.get("points"))
            if pts:
                coords = " ".join(f"{_fmt_q(px)},{_fmt_q(py)}" for px, py in pts)
                return f'<polygon points="{coords}" fill="{fill}"{stroke_attr}/>'
        radius = _radius(data)
        radius = 2500 if radius is None else abs(radius)
        if isinstance(shape, str) and shape in _REGULAR:
            coords = " ".join(
                f"{_fmt_q(_div_half_up(ux * radius, Q))},{_fmt_q(_div_half_up(uy * radius, Q))}" for ux, uy in _REGULAR[shape]
            )
            return f'<polygon points="{coords}" fill="{fill}"{stroke_attr}/>'
        line = _color(data.get("stroke"), tokens, "stroke")
        line_attr = f' stroke="{line}" stroke-width="1" vector-effect="non-scaling-stroke"'
        if shape == "ring":
            return f'<circle r="{_fmt_q(radius)}" fill="none"{line_attr}/>'
        if shape == "crosshair":
            s = _qint(data.get("span"))
            s = 5000 if s is None else abs(s)
            d = f"M {_fmt_q(-s)} 0 L {_fmt_q(s)} 0 M 0 {_fmt_q(-s)} L 0 {_fmt_q(s)}"
            return f'<path d="{d}" fill="none"{line_attr}/>'
        return f'<circle r="{_fmt_q(radius)}" fill="{fill}"{stroke_attr}/>'
    if kind == "vector_svg":
        paths = data.get("paths")
        items = paths if isinstance(paths, list) else [data]
        out = []
        for item in items:
            if not isinstance(item, Mapping):
                continue
            d = item.get("d")
            if isinstance(d, str) and _PATH_D.fullmatch(d):
                pf = _color(item.get("fill"), tokens, "fg")
                ps = _color(item.get("stroke"), tokens, "stroke") if "stroke" in item else "none"
                sa = f' stroke="{ps}" stroke-width="1" vector-effect="non-scaling-stroke"' if ps != "none" else ""
                out.append(f'<path d="{_xml(d)}" fill="{pf}"{sa}/>')
        if out:
            return "".join(out)
        uri = data.get("uri")
        if isinstance(uri, str) and _SAFE_URI.fullmatch(uri):
            return f'<image href="{_xml(uri)}" x="-1" y="-1" width="2" height="2" preserveAspectRatio="xMidYMid meet"/>'
        svg_src = data.get("svg")
        if isinstance(svg_src, str) and svg_src:
            # Never inlined as markup: referenced as an image (script-disabled context), base64 of UTF-8.
            b64 = base64.b64encode(svg_src.encode("utf-8")).decode("ascii")
            return f'<image href="data:image/svg+xml;base64,{b64}" x="-1" y="-1" width="2" height="2" preserveAspectRatio="xMidYMid meet"/>'
        return f'<rect x="-0.25" y="-0.25" width="0.5" height="0.5" fill="{tokens["shell"]}"/>'
    if kind == "bitmap_ref":
        uri = data.get("uri")
        if isinstance(uri, str) and _SAFE_URI.fullmatch(uri):
            return f'<image href="{_xml(uri)}" x="-1" y="-1" width="2" height="2" preserveAspectRatio="xMidYMid meet"/>'
        return f'<rect x="-0.8" y="-0.8" width="1.6" height="1.6" fill="{tokens["shell"]}"/>'
    if kind == "monogram":
        label = next((data[k] for k in ("label", "glyph", "text") if isinstance(data.get(k), str)), "")
        radius = _radius(data)
        tint = _color(data["fill"] if "fill" in data else data.get("color"), tokens, "accent" if layer["source"] == "attachment" else "fg")
        disc = f'<circle r="{_fmt_q(abs(radius))}" fill="{tint}"/>' if radius is not None else ""
        text = ""
        if label:
            text_fill = tokens["bg"] if disc else tint
            text = (
                f'<text x="0" y="0" text-anchor="middle" dominant-baseline="central" font-family="system-ui, sans-serif" '
                f'font-size="0.8" font-weight="600" fill="{text_fill}">{_xml(label)}</text>'
            )
        return disc + text
    return f'<rect x="-0.25" y="-0.25" width="0.5" height="0.5" fill="{tokens["shell"]}"/>'


def render_svg_preview(projected_frame: Mapping[str, Any]) -> str:
    """Deterministic SVG for a projected frame. No script, no event attributes, escaped text."""
    v = projected_frame["viewport_px"]
    tokens = projected_frame["tokens"]
    parts = [
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{v}" height="{v}" viewBox="0 0 {v} {v}" '
            f'data-projection="{projected_frame["projection_hash"]}">'
        ),
        f'<rect width="{v}" height="{v}" fill="{tokens["bg"]}"/>',
    ]
    for layer in projected_frame["layers"]:
        if not layer["visible"]:
            continue
        transform = f'translate({_fmt_q(layer["px"])} {_fmt_q(layer["py"])})'
        if layer["rotation"]:
            transform += f' rotate({_fmt_q(layer["rotation"])})'
        transform += f' scale({_fmt_q(layer["unit_scale"])})'
        parts.append(f'<g transform="{transform}">{_layer_svg(layer, tokens)}</g>')
    parts.append("</svg>")
    return "".join(parts)


# ── hit test and self-observation ───────────────────────────────────────────────


def hit_test_projection(projected_frame: Mapping[str, Any], x: float, y: float) -> dict[str, Any] | None:
    """Topmost visible layer whose unrotated half-extent box contains ``(x, y)`` in ``[-1, 1]^2``."""
    if not (_is_number(x) and _is_number(y)) or not (-1.0 <= float(x) <= 1.0 and -1.0 <= float(y) <= 1.0):
        raise ValueError("hit test point must be numbers in [-1, 1]")
    xq, yq = quantize(x), quantize(y)
    for layer in reversed(projected_frame["layers"]):
        if not layer["visible"]:
            continue
        if abs(xq - layer["x"]) <= layer["half_w"] and abs(yq - layer["y"]) <= layer["half_h"]:
            return {"id": layer["id"], "object_id": layer["object_id"], "source": layer["source"]}
    return None


def build_self_observation(
    embodiment: Any,
    physical_state: Mapping[str, Any] | PhysicalState | None = None,
    recent_events: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Self-observation snapshot ``obs_i``: identity, carrier, attachments, physics, interactions. No prose."""
    norm = _normalize_embodiment(embodiment)
    phys = validate_physical_state(physical_state)
    frame = _frame_without_hash(norm, phys)
    frame["projection_hash"] = _hash_frame(frame)
    events = [validate_physical_event(e) for e in recent_events][-RECENT_INTERACTIONS_MAX:]
    interactions = []
    for ev in events:
        item = _event_quantized(ev)
        item["hit"] = hit_test_projection(frame, ev["x"], ev["y"])
        interactions.append(item)
    attachments = [
        {
            "kind": a["kind"],
            "object_id": a["object_id"],
            "owner": a["owner"],
            "transform": dict(a["transform"]),
            "version": a["version"],
            "visual_hash": a["visual_hash"],
        }
        for a in sorted(norm["attachments"], key=lambda a: a["object_id"].encode("utf-8"))
    ]
    return {
        "attachments": attachments,
        "carrier_digest": norm["carrier_hash"],
        "carrier_kind": norm["carrier_kind"],
        "pack_id": norm["pack_id"],
        "physical_state": phys.quantized(),
        "projection_hash": frame["projection_hash"],
        "pubkey_hex": norm["pubkey_hex"],
        "recent_interactions": interactions,
        "ref_points": {k: dict(v) for k, v in norm["ref_points"].items()},
        "schema": SELF_OBS_SCHEMA,
        "seed_hex": norm["seed_hex"],
        "tier": norm["tier"],
    }
