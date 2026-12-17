"""Target selection, unified frame compilation, proprioception, and neutral event validation."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
import math
from typing import Any

from .models import (
    FALLBACK_CHAIN,
    PROTOCOL_VERSION,
    TARGET_KINDS,
    BodyGesture,
    BodyState,
    CharacterManifest,
    CompiledTargetFrame,
    NeutralInteractionEvent,
    ProprioceptionSummary,
    TargetSelection,
)
from .targets import (
    compile_anchor_image,
    compile_avatar_25d,
    compile_live2d,
    compile_model_3d,
    compile_monogram,
    compile_sprite_2d,
)

PROPRIOCEPTION_MAX_CHARS = 220


def select_target(
    manifest: CharacterManifest,
    *,
    supported_targets: Iterable[str] | None = None,
    prefer: str | None = None,
    allow_drifted: bool = False,
) -> TargetSelection:
    """Deterministically select a rendering target following FALLBACK_CHAIN.

    Skips any target whose derived_from_anchor_sha256 differs from manifest.anchor.sha256
    unless allow_drifted=True.
    """
    if supported_targets is None:
        supported_set = set(FALLBACK_CHAIN)
    else:
        supported_list = list(supported_targets)
        invalid = [t for t in supported_list if t not in FALLBACK_CHAIN]
        if invalid:
            raise ValueError(f"unsupported target name(s): {', '.join(invalid)}")
        supported_set = set(supported_list)

    if prefer is not None and prefer not in FALLBACK_CHAIN:
        raise ValueError(f"prefer must be one of {', '.join(FALLBACK_CHAIN)} (got {prefer!r})")

    ordered: list[str] = []
    if prefer is not None and prefer in supported_set:
        ordered.append(prefer)
    for item in FALLBACK_CHAIN:
        if item in supported_set and item not in ordered:
            ordered.append(item)

    drifted_skipped: list[str] = []
    for candidate in ordered:
        if candidate in TARGET_KINDS:
            artifact = manifest.targets.get(candidate)
            if artifact is None:
                continue
            is_drifted = artifact.derived_from_anchor_sha256 != manifest.anchor.sha256
            if is_drifted and not allow_drifted:
                drifted_skipped.append(candidate)
                continue
            if candidate == prefer:
                reason = "preferred_drifted" if is_drifted else "preferred"
            elif is_drifted:
                reason = "drifted_allowed"
            else:
                reason = "highest_available_target"
            return TargetSelection(
                target=candidate,
                reason=reason,
                drifted_skipped=tuple(drifted_skipped),
                artifact=artifact,
            )
        if candidate == "anchor_image":
            reason = (
                "preferred"
                if candidate == prefer
                else ("fallback_after_drift" if drifted_skipped else "fallback_anchor_image")
            )
            return TargetSelection(
                target="anchor_image",
                reason=reason,
                drifted_skipped=tuple(drifted_skipped),
                artifact=None,
            )
        if candidate == "monogram":
            reason = (
                "preferred"
                if candidate == prefer
                else ("fallback_after_drift" if drifted_skipped else "fallback_monogram")
            )
            return TargetSelection(
                target="monogram",
                reason=reason,
                drifted_skipped=tuple(drifted_skipped),
                artifact=None,
            )

    return TargetSelection(
        target="monogram",
        reason="fallback_after_drift" if drifted_skipped else "fallback_monogram_no_supported_target",
        drifted_skipped=tuple(drifted_skipped),
        artifact=None,
    )


def compile_frame(
    manifest: CharacterManifest,
    state: BodyState,
    *,
    gesture: BodyGesture | None = None,
    supported_targets: Iterable[str] | None = None,
    prefer: str | None = None,
    allow_drifted: bool = False,
) -> CompiledTargetFrame:
    """Resolve target and compile BodyState + optional BodyGesture into a CompiledTargetFrame."""
    selection = select_target(
        manifest,
        supported_targets=supported_targets,
        prefer=prefer,
        allow_drifted=allow_drifted,
    )
    active_gesture = gesture if (gesture is not None and gesture.kind != "none") else None
    slots = manifest.slots

    if selection.target == "avatar_25d":
        params = compile_avatar_25d(state, gesture=active_gesture, slots=slots)
    elif selection.target == "live2d":
        params = compile_live2d(state, gesture=active_gesture, slots=slots)
    elif selection.target == "sprite_2d":
        params = compile_sprite_2d(state, gesture=active_gesture, slots=slots)
    elif selection.target == "model_3d":
        params = compile_model_3d(state, gesture=active_gesture, slots=slots)
    elif selection.target == "anchor_image":
        params = compile_anchor_image(manifest, state, slots=slots)
    else:
        params = compile_monogram(manifest, state, slots=slots)

    return CompiledTargetFrame(
        protocol_version=PROTOCOL_VERSION,
        character_id=manifest.dna.id,
        target=selection.target,
        fallback_reason=selection.reason,
        drifted_skipped=selection.drifted_skipped,
        params=params,
        state=state,
        gesture=active_gesture,
        slots=slots,
    )


def validate_interaction_event(raw: NeutralInteractionEvent | dict[str, Any]) -> NeutralInteractionEvent:
    """Validate an upward interaction event, enforcing strictly neutral physical cues."""
    if isinstance(raw, NeutralInteractionEvent):
        return raw
    return NeutralInteractionEvent.from_dict(raw)


def _format_fixed2(value: float) -> str:
    """Format a [0, 1] float to 2 decimals with deterministic half-up rounding.

    Matches `formatFixed2()` in `packages/avatar/runtime/body_runtime.js`.
    """
    scaled = math.floor(float(value) * 1_000_000_000.0 + 0.5)
    cents = (scaled + 5_000_000) // 10_000_000
    whole, frac = divmod(cents, 100)
    return f"{whole}.{frac:02d}"


def _format_proprioception_line(
    *,
    character_id: str,
    active_target: str,
    state: BodyState,
    outfit: str,
    status_badge: str | None,
    event_tokens: Sequence[str],
) -> str:
    base = (
        f"[body id={character_id} target={active_target} mode={state.context_mode} "
        f"mood={state.mood}({_format_fixed2(state.intensity)}) act={state.activity} "
        f"energy={_format_fixed2(state.energy)} speak={1 if state.speaking else 0} outfit={outfit}"
    )
    badge_part = f" badge={status_badge}" if status_badge else ""
    events_part = f" cues={','.join(event_tokens)}" if event_tokens else ""

    candidate = f"{base}{badge_part}{events_part}]"
    if len(candidate) <= PROPRIOCEPTION_MAX_CHARS:
        return candidate

    # Drop oldest cues first while preserving factual state fields.
    trimmed_events = list(event_tokens)
    while trimmed_events:
        trimmed_events = trimmed_events[1:]
        ep = f" cues={','.join(trimmed_events)}" if trimmed_events else ""
        candidate = f"{base}{badge_part}{ep}]"
        if len(candidate) <= PROPRIOCEPTION_MAX_CHARS:
            return candidate

    # Drop optional badge if still over limit.
    candidate = f"{base}]"
    if len(candidate) <= PROPRIOCEPTION_MAX_CHARS:
        return candidate

    # Hard cap fallback with ellipsis.
    return candidate[: PROPRIOCEPTION_MAX_CHARS - 4] + "...]"


def proprioception_summary(
    manifest: CharacterManifest,
    state: BodyState,
    *,
    active_target: str | None = None,
    recent_events: Sequence[NeutralInteractionEvent | dict[str, Any]] = (),
) -> ProprioceptionSummary:
    """Build a compact, factual low-token ProprioceptionSummary (<= 220 chars)."""
    resolved_target = active_target or select_target(manifest).target
    validated_events = [validate_interaction_event(ev) for ev in recent_events]
    tail_events = validated_events[-3:]
    event_tokens = tuple(f"{ev.kind}@{ev.region}" for ev in tail_events)

    line = _format_proprioception_line(
        character_id=manifest.dna.id,
        active_target=resolved_target,
        state=state,
        outfit=manifest.slots.outfit,
        status_badge=manifest.slots.status_badge,
        event_tokens=event_tokens,
    )
    return ProprioceptionSummary(
        character_id=manifest.dna.id,
        active_target=resolved_target,
        mood=state.mood,
        activity=state.activity,
        context_mode=state.context_mode,
        energy=state.energy,
        speaking=state.speaking,
        outfit=manifest.slots.outfit,
        status_badge=manifest.slots.status_badge,
        recent_events=event_tokens,
        summary_line=line,
    )
