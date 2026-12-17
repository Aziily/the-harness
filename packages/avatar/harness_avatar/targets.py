"""Deterministic, 0-LLM cross-target body-language compilers.

All numerical formulas and rounding (4 decimal places) are kept in strict parity
with `packages/avatar/runtime/body_runtime.js`.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from .models import BodyGesture, BodyState, CharacterManifest, MutableSlots


@dataclass(frozen=True)
class _MoodProfile:
    head_tilt: float
    eye_open: float
    brow_lift: float
    mouth_form: float
    mouth_shape: str
    blush: float
    vrm_happy: float
    vrm_relaxed: float
    vrm_surprised: float
    vrm_angry: float
    vrm_sad: float


@dataclass(frozen=True)
class _GestureDelta:
    pitch_deg: float
    yaw_deg: float
    roll_deg: float
    eye_delta: float
    brow_delta: float
    mouth_delta: float
    body_x: float


MOOD_PROFILES: dict[str, _MoodProfile] = {
    "neutral": _MoodProfile(0.0, 0.85, 0.0, 0.0, "neutral", 0.0, 0.0, 0.2, 0.0, 0.0, 0.0),
    "calm": _MoodProfile(2.0, 0.72, 0.05, 0.25, "smile", 0.05, 0.15, 0.85, 0.0, 0.0, 0.0),
    "curious": _MoodProfile(8.0, 0.95, 0.45, 0.15, "o", 0.0, 0.1, 0.0, 0.45, 0.0, 0.0),
    "focused": _MoodProfile(-3.0, 0.78, -0.25, -0.05, "flat", 0.0, 0.0, 0.1, 0.0, 0.15, 0.0),
    "warm": _MoodProfile(4.0, 0.80, 0.15, 0.65, "smile", 0.30, 0.65, 0.45, 0.0, 0.0, 0.0),
    "amused": _MoodProfile(6.0, 0.76, 0.30, 0.85, "smile", 0.25, 0.90, 0.15, 0.0, 0.0, 0.0),
    "tired": _MoodProfile(-6.0, 0.45, -0.35, -0.25, "flat", 0.0, 0.0, 0.25, 0.0, 0.0, 0.55),
    "alert": _MoodProfile(0.0, 1.00, 0.60, -0.10, "open", 0.0, 0.0, 0.0, 0.85, 0.20, 0.0),
    "skeptical": _MoodProfile(-7.0, 0.68, -0.20, -0.20, "smirk", 0.0, 0.0, 0.0, 0.10, 0.35, 0.0),
    "proud": _MoodProfile(5.0, 0.82, 0.35, 0.70, "smirk", 0.15, 0.75, 0.20, 0.0, 0.0, 0.0),
}

GESTURE_DELTAS: dict[str, _GestureDelta] = {
    "none": _GestureDelta(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    "nod": _GestureDelta(-10.0, 0.0, 0.0, 0.0, 0.1, 0.05, 0.0),
    "tilt": _GestureDelta(0.0, 4.0, 12.0, 0.05, 0.2, 0.0, 2.0),
    "wave": _GestureDelta(2.0, 6.0, 5.0, 0.05, 0.2, 0.25, 5.0),
    "blink": _GestureDelta(0.0, 0.0, 0.0, -0.95, 0.0, 0.0, 0.0),
    "glance": _GestureDelta(0.0, 12.0, 2.0, 0.0, 0.1, 0.0, 1.5),
    "lean_in": _GestureDelta(6.0, 0.0, 3.0, 0.1, 0.2, 0.05, 3.0),
    "sigh": _GestureDelta(-8.0, 0.0, -4.0, -0.35, -0.25, -0.15, -2.0),
    "shrug": _GestureDelta(2.0, -4.0, 8.0, 0.0, 0.35, -0.1, -3.0),
    "celebrate": _GestureDelta(6.0, 0.0, 6.0, 0.1, 0.45, 0.4, 6.0),
}

CONTEXT_SCALE: dict[str, float] = {
    "talk": 1.0,
    "work": 0.75,
    "world": 1.15,
    "compact": 0.60,
}

SPRITE_ACTIVITY_CLIP: dict[str, str] = {
    "idle": "idle",
    "thinking": "think",
    "listening": "listen",
    "speaking": "talk",
    "working": "work",
    "reading": "read",
    "exploring": "walk",
    "resting": "rest",
}

POSTURE_BY_ACTIVITY: dict[str, str] = {
    "idle": "standing",
    "thinking": "pondering",
    "listening": "attentive",
    "speaking": "conversing",
    "working": "seated_work",
    "reading": "reading",
    "exploring": "walking",
    "resting": "relaxed_rest",
}


def _clamp(value: float, lo: float, hi: float) -> float:
    return lo if value < lo else hi if value > hi else value


def _round4(value: float) -> float:
    # Identical IEEE-754 binary64 half-up rounding to JS Math.floor(v * 10000 + 0.5) / 10000.
    rounded = math.floor(float(value) * 10000.0 + 0.5) / 10000.0
    return 0.0 if rounded == 0.0 else rounded


def _resolve_inputs(
    state: BodyState,
    gesture: BodyGesture | None,
    slots: MutableSlots | None,
) -> tuple[_MoodProfile, _GestureDelta, str, float, float, float, float, float, dict[str, Any]]:
    profile = MOOD_PROFILES[state.mood]
    if gesture is not None and gesture.kind != "none":
        g_kind = gesture.kind
        g_delta = GESTURE_DELTAS[g_kind]
        g_intensity = gesture.intensity
    else:
        g_kind = "none"
        g_delta = GESTURE_DELTAS["none"]
        g_intensity = 0.0

    scale_i = 0.35 + 0.65 * state.intensity
    ctx_scale = CONTEXT_SCALE[state.context_mode]
    eff_mouth_open = _clamp(
        state.mouth_open if state.mouth_open > 0.0 else (0.35 if state.speaking else 0.0),
        0.0,
        1.0,
    )
    eye_open = _clamp(profile.eye_open + (state.energy - 0.5) * 0.15 + g_delta.eye_delta * g_intensity, 0.0, 1.0)
    slots_dict = (slots or MutableSlots()).to_dict()
    return profile, g_delta, g_kind, g_intensity, scale_i, ctx_scale, eff_mouth_open, eye_open, slots_dict


def compile_avatar_25d(
    state: BodyState,
    *,
    gesture: BodyGesture | None = None,
    slots: MutableSlots | None = None,
) -> dict[str, Any]:
    """Compile BodyState + BodyGesture into layered 2.5D avatar parameters."""
    profile, g_delta, _g_kind, gi, scale_i, ctx_scale, eff_mouth_open, eye_open, slots_dict = _resolve_inputs(
        state, gesture, slots
    )
    head_tilt_deg = _clamp((profile.head_tilt * scale_i + g_delta.roll_deg * gi) * ctx_scale, -25.0, 25.0)
    brow_lift = _clamp((profile.brow_lift * scale_i + g_delta.brow_delta * gi) * ctx_scale, -1.0, 1.0)
    mouth_shape = "open" if (state.speaking and eff_mouth_open >= 0.25) else profile.mouth_shape
    blush = _clamp(profile.blush * scale_i, 0.0, 1.0)
    act_breath = 0.06 if state.activity in ("exploring", "speaking") else (-0.04 if state.activity == "resting" else 0.0)
    breath_rate_hz = _clamp(0.18 + state.energy * 0.22 + act_breath, 0.1, 0.6)

    return {
        "head_tilt_deg": _round4(head_tilt_deg),
        "eye_open": _round4(eye_open),
        "brow_lift": _round4(brow_lift),
        "mouth_shape": mouth_shape,
        "mouth_open": _round4(eff_mouth_open),
        "blush": _round4(blush),
        "breath_rate_hz": _round4(breath_rate_hz),
        "gaze_x": _round4(_clamp(state.gaze[0], -1.0, 1.0)),
        "gaze_y": _round4(_clamp(state.gaze[1], -1.0, 1.0)),
        "layer_slots": slots_dict,
    }


def compile_live2d(
    state: BodyState,
    *,
    gesture: BodyGesture | None = None,
    slots: MutableSlots | None = None,
) -> dict[str, Any]:
    """Compile BodyState + BodyGesture into Live2D Cubism parameter values."""
    profile, g_delta, _g_kind, gi, scale_i, ctx_scale, eff_mouth_open, eye_open, _slots_dict = _resolve_inputs(
        state, gesture, slots
    )
    brow_l = _clamp((profile.brow_lift * scale_i + g_delta.brow_delta * gi) * ctx_scale, -1.0, 1.0)
    brow_r = _clamp(brow_l + (0.25 if state.mood == "skeptical" else 0.0), -1.0, 1.0)
    eye_r = _clamp(eye_open - (0.08 if state.mood == "skeptical" else 0.0), 0.0, 1.0)

    return {
        "ParamAngleX": _round4(_clamp((state.gaze[0] * 18.0 + g_delta.yaw_deg * gi) * ctx_scale, -30.0, 30.0)),
        "ParamAngleY": _round4(_clamp((state.gaze[1] * 15.0 + g_delta.pitch_deg * gi) * ctx_scale, -30.0, 30.0)),
        "ParamAngleZ": _round4(_clamp((profile.head_tilt * scale_i + g_delta.roll_deg * gi) * ctx_scale, -30.0, 30.0)),
        "ParamEyeLOpen": _round4(eye_open),
        "ParamEyeROpen": _round4(eye_r),
        "ParamEyeBallX": _round4(_clamp(state.gaze[0], -1.0, 1.0)),
        "ParamEyeBallY": _round4(_clamp(state.gaze[1], -1.0, 1.0)),
        "ParamBrowLY": _round4(brow_l),
        "ParamBrowRY": _round4(brow_r),
        "ParamMouthForm": _round4(_clamp(profile.mouth_form * scale_i + g_delta.mouth_delta * gi, -1.0, 1.0)),
        "ParamMouthOpenY": _round4(eff_mouth_open),
        "ParamBreath": _round4(_clamp(0.25 + state.energy * 0.5, 0.0, 1.0)),
        "ParamBodyAngleX": _round4(_clamp((state.gaze[0] * 5.0 + g_delta.body_x * gi) * ctx_scale, -10.0, 10.0)),
    }


def compile_sprite_2d(
    state: BodyState,
    *,
    gesture: BodyGesture | None = None,
    slots: MutableSlots | None = None,
) -> dict[str, Any]:
    """Compile BodyState + BodyGesture into a 2D sprite animation clip spec."""
    _profile, _g_delta, g_kind, _gi, _scale_i, _ctx_scale, _eff_mouth_open, _eye_open, slots_dict = _resolve_inputs(
        state, gesture, slots
    )
    if g_kind not in ("none", "blink"):
        clip = f"gesture_{g_kind}"
    else:
        clip = SPRITE_ACTIVITY_CLIP[state.activity]

    act_fps = 4.0 if state.activity in ("exploring", "speaking") else (-2.0 if state.activity == "resting" else 0.0)
    fps = int(_clamp(int(4.0 + state.energy * 8.0 + act_fps + 0.5), 2, 16))
    if state.gaze[0] < -0.25:
        facing = "left"
    elif state.gaze[0] > 0.25:
        facing = "right"
    else:
        facing = "front"

    emote_bubble: str | None = None
    if g_kind in ("wave", "celebrate", "sigh", "shrug"):
        emote_bubble = g_kind
    elif state.mood in ("curious", "amused", "alert", "tired", "proud") and state.intensity >= 0.4:
        emote_bubble = state.mood

    return {
        "clip": clip,
        "fps": fps,
        "facing": facing,
        "emote_bubble": emote_bubble,
        "slots": slots_dict,
    }


def compile_model_3d(
    state: BodyState,
    *,
    gesture: BodyGesture | None = None,
    slots: MutableSlots | None = None,
) -> dict[str, Any]:
    """Compile BodyState + BodyGesture into VRM / ARKit BlendShape weights and head pose."""
    profile, g_delta, g_kind, gi, scale_i, ctx_scale, eff_mouth_open, eye_open, _slots_dict = _resolve_inputs(
        state, gesture, slots
    )
    happy = _clamp(profile.vrm_happy * scale_i + (0.25 * gi if g_kind in ("wave", "celebrate") else 0.0), 0.0, 1.0)
    sad = _clamp(profile.vrm_sad * scale_i + (0.20 * gi if g_kind == "sigh" else 0.0), 0.0, 1.0)

    return {
        "happy": _round4(happy),
        "relaxed": _round4(_clamp(profile.vrm_relaxed * scale_i, 0.0, 1.0)),
        "surprised": _round4(_clamp(profile.vrm_surprised * scale_i, 0.0, 1.0)),
        "angry": _round4(_clamp(profile.vrm_angry * scale_i, 0.0, 1.0)),
        "sad": _round4(sad),
        "aa": _round4(eff_mouth_open),
        "blink": _round4(_clamp(1.0 - eye_open, 0.0, 1.0)),
        "look_x": _round4(_clamp(state.gaze[0], -1.0, 1.0)),
        "look_y": _round4(_clamp(state.gaze[1], -1.0, 1.0)),
        "head_pitch": _round4(_clamp((state.gaze[1] * 15.0 + g_delta.pitch_deg * gi) * ctx_scale, -30.0, 30.0)),
        "head_yaw": _round4(_clamp((state.gaze[0] * 18.0 + g_delta.yaw_deg * gi) * ctx_scale, -30.0, 30.0)),
        "head_roll": _round4(_clamp((profile.head_tilt * scale_i + g_delta.roll_deg * gi) * ctx_scale, -25.0, 25.0)),
        "posture": POSTURE_BY_ACTIVITY[state.activity],
    }


def compile_anchor_image(
    manifest: CharacterManifest,
    state: BodyState,
    *,
    slots: MutableSlots | None = None,
) -> dict[str, Any]:
    """Compile static visual anchor fallback payload."""
    return {
        "anchor_path": manifest.anchor.path,
        "anchor_sha256": manifest.anchor.sha256,
        "mime": manifest.anchor.mime,
        "width": manifest.anchor.width,
        "height": manifest.anchor.height,
        "mood": state.mood,
        "activity": state.activity,
        "slots": (slots or manifest.slots).to_dict(),
    }


def compile_monogram(
    manifest: CharacterManifest,
    state: BodyState,
    *,
    slots: MutableSlots | None = None,
) -> dict[str, Any]:
    """Compile minimal monogram fallback payload."""
    return {
        "monogram": manifest.dna.monogram,
        "palette": dict(manifest.dna.palette),
        "mood": state.mood,
        "activity": state.activity,
        "speaking": state.speaking,
        "slots": (slots or manifest.slots).to_dict(),
    }
