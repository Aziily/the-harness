"""Data models and constants for Character & Embodiment Protocol v0.1.

Pure Python 3.11 standard library module. No imports from harness internals
or third-party packages.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Any

PROTOCOL_VERSION = "0.1"

ANCHOR_MIMES: tuple[str, ...] = (
    "image/png",
    "image/webp",
    "image/jpeg",
    "image/svg+xml",
)

TARGET_KINDS: tuple[str, ...] = (
    "model_3d",
    "live2d",
    "avatar_25d",
    "sprite_2d",
)

FALLBACK_CHAIN: tuple[str, ...] = (
    "model_3d",
    "live2d",
    "avatar_25d",
    "sprite_2d",
    "anchor_image",
    "monogram",
)

MOODS: tuple[str, ...] = (
    "neutral",
    "calm",
    "curious",
    "focused",
    "warm",
    "amused",
    "tired",
    "alert",
    "skeptical",
    "proud",
)

ACTIVITIES: tuple[str, ...] = (
    "idle",
    "thinking",
    "listening",
    "speaking",
    "working",
    "reading",
    "exploring",
    "resting",
)

CONTEXT_MODES: tuple[str, ...] = (
    "talk",
    "work",
    "world",
    "compact",
)

GESTURES: tuple[str, ...] = (
    "nod",
    "tilt",
    "wave",
    "blink",
    "glance",
    "lean_in",
    "sigh",
    "shrug",
    "celebrate",
    "none",
)

NEUTRAL_EVENT_KINDS: tuple[str, ...] = (
    "pointer_hover",
    "pointer_tap",
    "proximity_enter",
    "proximity_leave",
    "viewport_focus",
)

NEUTRAL_EVENT_REGIONS: tuple[str, ...] = (
    "head",
    "face",
    "body",
    "badge",
    "near",
    "canvas",
)

FORBIDDEN_EVENT_FIELDS: frozenset[str] = frozenset(
    {
        "emotion",
        "affection",
        "dialogue",
        "forced_reaction",
        "script",
        "mood",
        "reply",
        "intent",
        "personality",
        "reaction",
    }
)

ALLOWED_SLOT_KEYS: frozenset[str] = frozenset(
    {
        "outfit",
        "accessories",
        "held_item",
        "status_badge",
        "theme_accent",
    }
)

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MONOGRAM_RE = re.compile(r"^[A-Za-z0-9]{1,4}$")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def is_safe_rel_path(value: str) -> bool:
    """Return True if value is a safe bundle-relative POSIX path without traversal."""
    if not isinstance(value, str) or not value or len(value) > 240:
        return False
    if "\\" in value or ":" in value or "\x00" in value:
        return False
    if value.startswith("/") or value.endswith("/"):
        return False
    segments = value.split("/")
    for seg in segments:
        if seg in ("", ".", ".."):
            return False
        if not _SAFE_SEGMENT_RE.match(seg):
            return False
    return True


def _require_str(value: Any, name: str, *, min_len: int = 1, max_len: int = 160) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if len(value) < min_len or len(value) > max_len:
        raise ValueError(f"{name} length must be between {min_len} and {max_len}")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError(f"{name} must not contain control characters")
    return value


def _require_opt_str(value: Any, name: str, *, max_len: int = 160) -> str | None:
    if value is None:
        return None
    return _require_str(value, name, min_len=1, max_len=max_len)


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _require_int(value: Any, name: str, *, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < lo or value > hi:
        raise ValueError(f"{name} must be between {lo} and {hi}")
    return value


def _require_float(value: Any, name: str, *, lo: float, hi: float, exclusive_lo: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite")
    if (exclusive_lo and num <= lo) or (not exclusive_lo and num < lo) or num > hi:
        raise ValueError(f"{name} must be within ({lo}, {hi}]" if exclusive_lo else f"{name} must be within [{lo}, {hi}]")
    return num


def _require_enum(value: Any, allowed: tuple[str, ...], name: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(allowed)} (got {value!r})")
    return value


def _require_hex_color(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _HEX_COLOR_RE.match(value):
        raise ValueError(f"{name} must be a #RRGGBB or #RRGGBBAA hex color")
    return value


def _require_sha256(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.match(value):
        raise ValueError(f"{name} must be a 64-character lowercase hex SHA-256 digest")
    return value


def _require_rel_path(value: Any, name: str) -> str:
    if not is_safe_rel_path(value):
        raise ValueError(f"{name} must be a safe bundle-relative POSIX path (got {value!r})")
    return value


def _check_unknown_keys(data: dict[str, Any], allowed: set[str] | frozenset[str], context: str) -> None:
    unknown = sorted(set(data.keys()) - set(allowed))
    if unknown:
        raise ValueError(f"{context} contains unknown field(s): {', '.join(unknown)}")


@dataclass(frozen=True)
class IdentityDNA:
    """Immutable identity specification shared across all rendered targets."""

    id: str
    name: str
    archetype: str
    palette: dict[str, str]
    silhouette: str
    traits_visual: tuple[str, ...]
    proportions: dict[str, float]
    monogram: str

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _ID_RE.match(self.id):
            raise ValueError(f"dna.id must match ^[a-z0-9][a-z0-9._-]{{0,63}}$ (got {self.id!r})")
        _require_str(self.name, "dna.name", max_len=80)
        _require_str(self.archetype, "dna.archetype", max_len=80)
        _require_str(self.silhouette, "dna.silhouette", max_len=160)
        if not isinstance(self.monogram, str) or not _MONOGRAM_RE.match(self.monogram):
            raise ValueError("dna.monogram must be 1 to 4 alphanumeric characters")
        if not isinstance(self.palette, dict):
            raise ValueError("dna.palette must be an object")
        for req in ("primary", "secondary", "accent"):
            if req not in self.palette:
                raise ValueError(f"dna.palette missing required color '{req}'")
        clean_palette: dict[str, str] = {}
        for k, v in self.palette.items():
            _require_str(k, "dna.palette key", max_len=32)
            clean_palette[k] = _require_hex_color(v, f"dna.palette.{k}")
        object.__setattr__(self, "palette", clean_palette)

        if not isinstance(self.traits_visual, (list, tuple)):
            raise ValueError("dna.traits_visual must be a list of strings")
        if len(self.traits_visual) > 16:
            raise ValueError("dna.traits_visual may contain at most 16 items")
        clean_traits = tuple(_require_str(item, "dna.traits_visual[]", max_len=64) for item in self.traits_visual)
        object.__setattr__(self, "traits_visual", clean_traits)

        if not isinstance(self.proportions, dict):
            raise ValueError("dna.proportions must be an object")
        clean_props: dict[str, float] = {}
        for k, v in self.proportions.items():
            _require_str(k, "dna.proportions key", max_len=48)
            clean_props[k] = _require_float(v, f"dna.proportions.{k}", lo=0.0, hi=10.0, exclusive_lo=True)
        object.__setattr__(self, "proportions", clean_props)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "archetype": self.archetype,
            "palette": dict(self.palette),
            "silhouette": self.silhouette,
            "traits_visual": list(self.traits_visual),
            "proportions": dict(self.proportions),
            "monogram": self.monogram,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> IdentityDNA:
        if not isinstance(data, dict):
            raise ValueError("dna must be an object")
        allowed = {"id", "name", "archetype", "palette", "silhouette", "traits_visual", "proportions", "monogram"}
        _check_unknown_keys(data, allowed, "dna")
        missing = sorted(allowed - set(data.keys()))
        if missing:
            raise ValueError(f"dna missing required field(s): {', '.join(missing)}")
        return cls(
            id=data["id"],
            name=data["name"],
            archetype=data["archetype"],
            palette=data["palette"],
            silhouette=data["silhouette"],
            traits_visual=tuple(data["traits_visual"]) if isinstance(data["traits_visual"], list) else data["traits_visual"],
            proportions=data["proportions"],
            monogram=data["monogram"],
        )


@dataclass(frozen=True)
class VisualAnchor:
    """Canonical visual anchor asset and its cryptographic SHA-256 identity."""

    path: str
    sha256: str
    mime: str
    width: int
    height: int
    style_tag: str
    views: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_rel_path(self.path, "anchor.path")
        _require_sha256(self.sha256, "anchor.sha256")
        _require_enum(self.mime, ANCHOR_MIMES, "anchor.mime")
        _require_int(self.width, "anchor.width", lo=1, hi=16384)
        _require_int(self.height, "anchor.height", lo=1, hi=16384)
        _require_str(self.style_tag, "anchor.style_tag", max_len=64)
        if not isinstance(self.views, dict):
            raise ValueError("anchor.views must be an object")
        clean_views: dict[str, str] = {}
        for k, v in self.views.items():
            _require_str(k, "anchor.views key", max_len=32)
            clean_views[k] = _require_rel_path(v, f"anchor.views.{k}")
        object.__setattr__(self, "views", clean_views)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "path": self.path,
            "sha256": self.sha256,
            "mime": self.mime,
            "width": self.width,
            "height": self.height,
            "style_tag": self.style_tag,
        }
        if self.views:
            out["views"] = dict(self.views)
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VisualAnchor:
        if not isinstance(data, dict):
            raise ValueError("anchor must be an object")
        allowed = {"path", "sha256", "mime", "width", "height", "style_tag", "views"}
        _check_unknown_keys(data, allowed, "anchor")
        required = {"path", "sha256", "mime", "width", "height", "style_tag"}
        missing = sorted(required - set(data.keys()))
        if missing:
            raise ValueError(f"anchor missing required field(s): {', '.join(missing)}")
        return cls(
            path=data["path"],
            sha256=data["sha256"],
            mime=data["mime"],
            width=data["width"],
            height=data["height"],
            style_tag=data["style_tag"],
            views=data.get("views") or {},
        )


@dataclass(frozen=True)
class MutableSlots:
    """Everyday mutable presentation slots that never alter identity DNA or anchor."""

    outfit: str = "default"
    accessories: tuple[str, ...] = ()
    held_item: str | None = None
    status_badge: str | None = None
    theme_accent: str | None = None

    def __post_init__(self) -> None:
        _require_str(self.outfit, "slots.outfit", max_len=64)
        if not isinstance(self.accessories, (list, tuple)):
            raise ValueError("slots.accessories must be a list of strings")
        if len(self.accessories) > 16:
            raise ValueError("slots.accessories may contain at most 16 items")
        clean_acc = tuple(_require_str(item, "slots.accessories[]", max_len=48) for item in self.accessories)
        object.__setattr__(self, "accessories", clean_acc)
        _require_opt_str(self.held_item, "slots.held_item", max_len=48)
        _require_opt_str(self.status_badge, "slots.status_badge", max_len=32)
        if self.theme_accent is not None:
            _require_hex_color(self.theme_accent, "slots.theme_accent")

    def to_dict(self) -> dict[str, Any]:
        return {
            "outfit": self.outfit,
            "accessories": list(self.accessories),
            "held_item": self.held_item,
            "status_badge": self.status_badge,
            "theme_accent": self.theme_accent,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MutableSlots:
        if not isinstance(data, dict):
            raise ValueError("slots must be an object")
        _check_unknown_keys(data, ALLOWED_SLOT_KEYS, "slots")
        raw_acc = data.get("accessories", ())
        return cls(
            outfit=data.get("outfit", "default"),
            accessories=tuple(raw_acc) if isinstance(raw_acc, list) else raw_acc,
            held_item=data.get("held_item"),
            status_badge=data.get("status_badge"),
            theme_accent=data.get("theme_accent"),
        )


@dataclass(frozen=True)
class TargetArtifact:
    """Mounted carrier artifact derived from the canonical visual anchor."""

    entry: str
    derived_from_anchor_sha256: str
    sha256: str | None = None
    capabilities: tuple[str, ...] = ()
    license: str | None = None
    source: str | None = None

    def __post_init__(self) -> None:
        _require_rel_path(self.entry, "target.entry")
        _require_sha256(self.derived_from_anchor_sha256, "target.derived_from_anchor_sha256")
        if self.sha256 is not None:
            _require_sha256(self.sha256, "target.sha256")
        if not isinstance(self.capabilities, (list, tuple)):
            raise ValueError("target.capabilities must be a list of strings")
        if len(self.capabilities) > 32:
            raise ValueError("target.capabilities may contain at most 32 items")
        clean_caps = tuple(_require_str(c, "target.capabilities[]", max_len=48) for c in self.capabilities)
        object.__setattr__(self, "capabilities", clean_caps)
        _require_opt_str(self.license, "target.license", max_len=80)
        _require_opt_str(self.source, "target.source", max_len=160)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "entry": self.entry,
            "derived_from_anchor_sha256": self.derived_from_anchor_sha256,
        }
        if self.sha256 is not None:
            out["sha256"] = self.sha256
        if self.capabilities:
            out["capabilities"] = list(self.capabilities)
        if self.license is not None:
            out["license"] = self.license
        if self.source is not None:
            out["source"] = self.source
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TargetArtifact:
        if not isinstance(data, dict):
            raise ValueError("target artifact must be an object")
        allowed = {"entry", "derived_from_anchor_sha256", "sha256", "capabilities", "license", "source"}
        _check_unknown_keys(data, allowed, "target")
        for req in ("entry", "derived_from_anchor_sha256"):
            if req not in data:
                raise ValueError(f"target missing required field '{req}'")
        raw_caps = data.get("capabilities", ())
        return cls(
            entry=data["entry"],
            derived_from_anchor_sha256=data["derived_from_anchor_sha256"],
            sha256=data.get("sha256"),
            capabilities=tuple(raw_caps) if isinstance(raw_caps, list) else raw_caps,
            license=data.get("license"),
            source=data.get("source"),
        )


@dataclass(frozen=True)
class CharacterManifest:
    """Four-layer .charpack manifest combining DNA, visual anchor, slots, and targets."""

    dna: IdentityDNA
    anchor: VisualAnchor
    slots: MutableSlots = field(default_factory=MutableSlots)
    targets: dict[str, TargetArtifact] = field(default_factory=dict)
    protocol_version: str = PROTOCOL_VERSION

    def __post_init__(self) -> None:
        if self.protocol_version != PROTOCOL_VERSION:
            raise ValueError(f"unsupported protocol_version {self.protocol_version!r} (expected {PROTOCOL_VERSION!r})")
        if not isinstance(self.dna, IdentityDNA):
            raise ValueError("manifest.dna must be an IdentityDNA instance")
        if not isinstance(self.anchor, VisualAnchor):
            raise ValueError("manifest.anchor must be a VisualAnchor instance")
        if not isinstance(self.slots, MutableSlots):
            raise ValueError("manifest.slots must be a MutableSlots instance")
        if not isinstance(self.targets, dict):
            raise ValueError("manifest.targets must be a mapping")
        clean_targets: dict[str, TargetArtifact] = {}
        for key, value in self.targets.items():
            _require_enum(key, TARGET_KINDS, "manifest.targets key")
            if not isinstance(value, TargetArtifact):
                raise ValueError(f"manifest.targets.{key} must be a TargetArtifact instance")
            clean_targets[key] = value
        object.__setattr__(self, "targets", clean_targets)

    def drifted_targets(self) -> tuple[str, ...]:
        """Return target names whose derived_from_anchor_sha256 differs from anchor.sha256."""
        return tuple(
            name
            for name in TARGET_KINDS
            if name in self.targets and self.targets[name].derived_from_anchor_sha256 != self.anchor.sha256
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_version": self.protocol_version,
            "dna": self.dna.to_dict(),
            "anchor": self.anchor.to_dict(),
            "slots": self.slots.to_dict(),
            "targets": {key: self.targets[key].to_dict() for key in sorted(self.targets)},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CharacterManifest:
        if not isinstance(data, dict):
            raise ValueError("manifest must be a JSON object")
        allowed = {"protocol_version", "dna", "anchor", "slots", "targets"}
        _check_unknown_keys(data, allowed, "manifest")
        missing = sorted(allowed - set(data.keys()))
        if missing:
            raise ValueError(f"manifest missing required field(s): {', '.join(missing)}")
        raw_targets = data["targets"]
        if not isinstance(raw_targets, dict):
            raise ValueError("manifest.targets must be an object")
        targets: dict[str, TargetArtifact] = {}
        for key, value in raw_targets.items():
            _require_enum(key, TARGET_KINDS, "manifest.targets key")
            targets[key] = TargetArtifact.from_dict(value)
        return cls(
            protocol_version=data["protocol_version"],
            dna=IdentityDNA.from_dict(data["dna"]),
            anchor=VisualAnchor.from_dict(data["anchor"]),
            slots=MutableSlots.from_dict(data["slots"]),
            targets=targets,
        )


@dataclass(frozen=True)
class BodyState:
    """View-agnostic body state authored by the agent or its Behavior Tree."""

    mood: str = "neutral"
    intensity: float = 0.5
    energy: float = 0.7
    activity: str = "idle"
    context_mode: str = "talk"
    gaze: tuple[float, float] = (0.0, 0.0)
    speaking: bool = False
    mouth_open: float = 0.0

    def __post_init__(self) -> None:
        _require_enum(self.mood, MOODS, "state.mood")
        object.__setattr__(self, "intensity", _require_float(self.intensity, "state.intensity", lo=0.0, hi=1.0))
        object.__setattr__(self, "energy", _require_float(self.energy, "state.energy", lo=0.0, hi=1.0))
        _require_enum(self.activity, ACTIVITIES, "state.activity")
        _require_enum(self.context_mode, CONTEXT_MODES, "state.context_mode")
        if not isinstance(self.gaze, (list, tuple)) or len(self.gaze) != 2:
            raise ValueError("state.gaze must be a 2-element [x, y] pair")
        gx = _require_float(self.gaze[0], "state.gaze[0]", lo=-1.0, hi=1.0)
        gy = _require_float(self.gaze[1], "state.gaze[1]", lo=-1.0, hi=1.0)
        object.__setattr__(self, "gaze", (gx, gy))
        _require_bool(self.speaking, "state.speaking")
        object.__setattr__(self, "mouth_open", _require_float(self.mouth_open, "state.mouth_open", lo=0.0, hi=1.0))

    def to_dict(self) -> dict[str, Any]:
        return {
            "mood": self.mood,
            "intensity": self.intensity,
            "energy": self.energy,
            "activity": self.activity,
            "context_mode": self.context_mode,
            "gaze": [self.gaze[0], self.gaze[1]],
            "speaking": self.speaking,
            "mouth_open": self.mouth_open,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BodyState:
        if not isinstance(data, dict):
            raise ValueError("body state must be an object")
        allowed = {"mood", "intensity", "energy", "activity", "context_mode", "gaze", "speaking", "mouth_open"}
        _check_unknown_keys(data, allowed, "body_state")
        return cls(
            mood=data.get("mood", "neutral"),
            intensity=data.get("intensity", 0.5),
            energy=data.get("energy", 0.7),
            activity=data.get("activity", "idle"),
            context_mode=data.get("context_mode", "talk"),
            gaze=tuple(data["gaze"]) if isinstance(data.get("gaze"), list) else data.get("gaze", (0.0, 0.0)),
            speaking=data.get("speaking", False),
            mouth_open=data.get("mouth_open", 0.0),
        )


@dataclass(frozen=True)
class BodyGesture:
    """Transient physical gesture overlay compiled onto the active target."""

    kind: str = "none"
    duration_ms: int = 0
    intensity: float = 0.5

    def __post_init__(self) -> None:
        _require_enum(self.kind, GESTURES, "gesture.kind")
        _require_int(self.duration_ms, "gesture.duration_ms", lo=0, hi=30000)
        object.__setattr__(self, "intensity", _require_float(self.intensity, "gesture.intensity", lo=0.0, hi=1.0))

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "duration_ms": self.duration_ms,
            "intensity": self.intensity,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BodyGesture:
        if not isinstance(data, dict):
            raise ValueError("gesture must be an object")
        allowed = {"kind", "duration_ms", "intensity"}
        _check_unknown_keys(data, allowed, "gesture")
        return cls(
            kind=data.get("kind", "none"),
            duration_ms=data.get("duration_ms", 0),
            intensity=data.get("intensity", 0.5),
        )


@dataclass(frozen=True)
class NeutralInteractionEvent:
    """Strictly neutral physical cue emitted upward by a renderer view."""

    kind: str
    region: str
    timestamp: float
    source_view: str

    def __post_init__(self) -> None:
        _require_enum(self.kind, NEUTRAL_EVENT_KINDS, "event.kind")
        _require_enum(self.region, NEUTRAL_EVENT_REGIONS, "event.region")
        object.__setattr__(self, "timestamp", _require_float(self.timestamp, "event.timestamp", lo=0.0, hi=1e13))
        _require_str(self.source_view, "event.source_view", max_len=64)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "region": self.region,
            "timestamp": self.timestamp,
            "source_view": self.source_view,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NeutralInteractionEvent:
        if not isinstance(data, dict):
            raise ValueError("interaction event must be an object")
        forbidden_present = sorted(set(data.keys()) & FORBIDDEN_EVENT_FIELDS)
        if forbidden_present:
            raise ValueError(
                "interaction event violates zero-forced-acting invariant; "
                f"forbidden prescriptive field(s): {', '.join(forbidden_present)}"
            )
        allowed = {"kind", "region", "timestamp", "source_view"}
        _check_unknown_keys(data, allowed, "interaction_event")
        missing = sorted(allowed - set(data.keys()))
        if missing:
            raise ValueError(f"interaction event missing required field(s): {', '.join(missing)}")
        return cls(
            kind=data["kind"],
            region=data["region"],
            timestamp=data["timestamp"],
            source_view=data["source_view"],
        )


@dataclass(frozen=True)
class ProprioceptionSummary:
    """Compact low-token summary of live body state for agent self-awareness."""

    character_id: str
    active_target: str
    mood: str
    activity: str
    context_mode: str
    energy: float
    speaking: bool
    outfit: str
    status_badge: str | None = None
    recent_events: tuple[str, ...] = ()
    summary_line: str = ""

    def __post_init__(self) -> None:
        _require_str(self.character_id, "proprioception.character_id", max_len=64)
        _require_enum(self.active_target, FALLBACK_CHAIN, "proprioception.active_target")
        _require_enum(self.mood, MOODS, "proprioception.mood")
        _require_enum(self.activity, ACTIVITIES, "proprioception.activity")
        _require_enum(self.context_mode, CONTEXT_MODES, "proprioception.context_mode")
        object.__setattr__(self, "energy", _require_float(self.energy, "proprioception.energy", lo=0.0, hi=1.0))
        _require_bool(self.speaking, "proprioception.speaking")
        _require_str(self.outfit, "proprioception.outfit", max_len=64)
        _require_opt_str(self.status_badge, "proprioception.status_badge", max_len=32)
        if len(self.summary_line) > 220:
            raise ValueError("proprioception.summary_line must be at most 220 characters")

    def to_prompt_line(self) -> str:
        return self.summary_line

    def to_dict(self) -> dict[str, Any]:
        return {
            "character_id": self.character_id,
            "active_target": self.active_target,
            "mood": self.mood,
            "activity": self.activity,
            "context_mode": self.context_mode,
            "energy": self.energy,
            "speaking": self.speaking,
            "outfit": self.outfit,
            "status_badge": self.status_badge,
            "recent_events": list(self.recent_events),
            "summary_line": self.summary_line,
        }


@dataclass(frozen=True)
class TargetSelection:
    """Result of deterministic target resolution along FALLBACK_CHAIN."""

    target: str
    reason: str
    drifted_skipped: tuple[str, ...] = ()
    artifact: TargetArtifact | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "reason": self.reason,
            "drifted_skipped": list(self.drifted_skipped),
            "artifact": self.artifact.to_dict() if self.artifact is not None else None,
        }


@dataclass(frozen=True)
class CompiledTargetFrame:
    """Unified output of compiling BodyState + optional BodyGesture onto one target."""

    protocol_version: str
    character_id: str
    target: str
    fallback_reason: str
    drifted_skipped: tuple[str, ...]
    params: dict[str, Any]
    state: BodyState
    gesture: BodyGesture | None
    slots: MutableSlots

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_version": self.protocol_version,
            "character_id": self.character_id,
            "target": self.target,
            "fallback_reason": self.fallback_reason,
            "drifted_skipped": list(self.drifted_skipped),
            "params": dict(self.params),
            "state": self.state.to_dict(),
            "gesture": self.gesture.to_dict() if self.gesture is not None else None,
            "slots": self.slots.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CompiledTargetFrame:
        if not isinstance(data, dict):
            raise ValueError("compiled frame must be an object")
        allowed = {
            "protocol_version",
            "character_id",
            "target",
            "fallback_reason",
            "drifted_skipped",
            "params",
            "state",
            "gesture",
            "slots",
        }
        _check_unknown_keys(data, allowed, "compiled_frame")
        missing = sorted(allowed - set(data.keys()))
        if missing:
            raise ValueError(f"compiled frame missing required field(s): {', '.join(missing)}")
        return cls(
            protocol_version=data["protocol_version"],
            character_id=data["character_id"],
            target=_require_enum(data["target"], FALLBACK_CHAIN, "compiled_frame.target"),
            fallback_reason=_require_str(data["fallback_reason"], "compiled_frame.fallback_reason", max_len=64),
            drifted_skipped=tuple(data["drifted_skipped"]),
            params=dict(data["params"]),
            state=BodyState.from_dict(data["state"]),
            gesture=BodyGesture.from_dict(data["gesture"]) if data["gesture"] is not None else None,
            slots=MutableSlots.from_dict(data["slots"]),
        )
