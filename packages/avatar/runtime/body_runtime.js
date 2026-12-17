/**
 * Zero-dependency native ES Module runtime for Character & Embodiment Protocol v0.1.
 *
 * Runs identically in Node.js (v20+/v24+) and modern browsers (`packages/app`,
 * OpenAgentWorld) with strict numerical and fallback parity with `harness_avatar`.
 */

export const PROTOCOL_VERSION = "0.1";

export const TARGET_KINDS = Object.freeze([
  "model_3d",
  "live2d",
  "avatar_25d",
  "sprite_2d",
]);

export const FALLBACK_CHAIN = Object.freeze([
  "model_3d",
  "live2d",
  "avatar_25d",
  "sprite_2d",
  "anchor_image",
  "monogram",
]);

export const MOODS = Object.freeze([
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
]);

export const ACTIVITIES = Object.freeze([
  "idle",
  "thinking",
  "listening",
  "speaking",
  "working",
  "reading",
  "exploring",
  "resting",
]);

export const CONTEXT_MODES = Object.freeze([
  "talk",
  "work",
  "world",
  "compact",
]);

export const GESTURES = Object.freeze([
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
]);

export const NEUTRAL_EVENT_KINDS = Object.freeze([
  "pointer_hover",
  "pointer_tap",
  "proximity_enter",
  "proximity_leave",
  "viewport_focus",
]);

export const NEUTRAL_EVENT_REGIONS = Object.freeze([
  "head",
  "face",
  "body",
  "badge",
  "near",
  "canvas",
]);

export const FORBIDDEN_EVENT_FIELDS = Object.freeze([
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
]);

const FORBIDDEN_EVENT_SET = new Set(FORBIDDEN_EVENT_FIELDS);
const ALLOWED_EVENT_KEYS = new Set(["kind", "region", "timestamp", "source_view"]);
const ALLOWED_STATE_KEYS = new Set([
  "mood",
  "intensity",
  "energy",
  "activity",
  "context_mode",
  "gaze",
  "speaking",
  "mouth_open",
]);
const ALLOWED_GESTURE_KEYS = new Set(["kind", "duration_ms", "intensity"]);
const PROPRIOCEPTION_MAX_CHARS = 220;

const MOOD_PROFILES = Object.freeze({
  neutral: { headTilt: 0.0, eyeOpen: 0.85, browLift: 0.0, mouthForm: 0.0, mouthShape: "neutral", blush: 0.0, vrm: [0.0, 0.2, 0.0, 0.0, 0.0] },
  calm: { headTilt: 2.0, eyeOpen: 0.72, browLift: 0.05, mouthForm: 0.25, mouthShape: "smile", blush: 0.05, vrm: [0.15, 0.85, 0.0, 0.0, 0.0] },
  curious: { headTilt: 8.0, eyeOpen: 0.95, browLift: 0.45, mouthForm: 0.15, mouthShape: "o", blush: 0.0, vrm: [0.1, 0.0, 0.45, 0.0, 0.0] },
  focused: { headTilt: -3.0, eyeOpen: 0.78, browLift: -0.25, mouthForm: -0.05, mouthShape: "flat", blush: 0.0, vrm: [0.0, 0.1, 0.0, 0.15, 0.0] },
  warm: { headTilt: 4.0, eyeOpen: 0.80, browLift: 0.15, mouthForm: 0.65, mouthShape: "smile", blush: 0.30, vrm: [0.65, 0.45, 0.0, 0.0, 0.0] },
  amused: { headTilt: 6.0, eyeOpen: 0.76, browLift: 0.30, mouthForm: 0.85, mouthShape: "smile", blush: 0.25, vrm: [0.90, 0.15, 0.0, 0.0, 0.0] },
  tired: { headTilt: -6.0, eyeOpen: 0.45, browLift: -0.35, mouthForm: -0.25, mouthShape: "flat", blush: 0.0, vrm: [0.0, 0.25, 0.0, 0.0, 0.55] },
  alert: { headTilt: 0.0, eyeOpen: 1.00, browLift: 0.60, mouthForm: -0.10, mouthShape: "open", blush: 0.0, vrm: [0.0, 0.0, 0.85, 0.20, 0.0] },
  skeptical: { headTilt: -7.0, eyeOpen: 0.68, browLift: -0.20, mouthForm: -0.20, mouthShape: "smirk", blush: 0.0, vrm: [0.0, 0.0, 0.10, 0.35, 0.0] },
  proud: { headTilt: 5.0, eyeOpen: 0.82, browLift: 0.35, mouthForm: 0.70, mouthShape: "smirk", blush: 0.15, vrm: [0.75, 0.20, 0.0, 0.0, 0.0] },
});

const GESTURE_DELTAS = Object.freeze({
  none: { pitch: 0.0, yaw: 0.0, roll: 0.0, eye: 0.0, brow: 0.0, mouth: 0.0, bodyX: 0.0 },
  nod: { pitch: -10.0, yaw: 0.0, roll: 0.0, eye: 0.0, brow: 0.1, mouth: 0.05, bodyX: 0.0 },
  tilt: { pitch: 0.0, yaw: 4.0, roll: 12.0, eye: 0.05, brow: 0.2, mouth: 0.0, bodyX: 2.0 },
  wave: { pitch: 2.0, yaw: 6.0, roll: 5.0, eye: 0.05, brow: 0.2, mouth: 0.25, bodyX: 5.0 },
  blink: { pitch: 0.0, yaw: 0.0, roll: 0.0, eye: -0.95, brow: 0.0, mouth: 0.0, bodyX: 0.0 },
  glance: { pitch: 0.0, yaw: 12.0, roll: 2.0, eye: 0.0, brow: 0.1, mouth: 0.0, bodyX: 1.5 },
  lean_in: { pitch: 6.0, yaw: 0.0, roll: 3.0, eye: 0.1, brow: 0.2, mouth: 0.05, bodyX: 3.0 },
  sigh: { pitch: -8.0, yaw: 0.0, roll: -4.0, eye: -0.35, brow: -0.25, mouth: -0.15, bodyX: -2.0 },
  shrug: { pitch: 2.0, yaw: -4.0, roll: 8.0, eye: 0.0, brow: 0.35, mouth: -0.1, bodyX: -3.0 },
  celebrate: { pitch: 6.0, yaw: 0.0, roll: 6.0, eye: 0.1, brow: 0.45, mouth: 0.4, bodyX: 6.0 },
});

const CONTEXT_SCALE = Object.freeze({
  talk: 1.0,
  work: 0.75,
  world: 1.15,
  compact: 0.60,
});

const SPRITE_ACTIVITY_CLIP = Object.freeze({
  idle: "idle",
  thinking: "think",
  listening: "listen",
  speaking: "talk",
  working: "work",
  reading: "read",
  exploring: "walk",
  resting: "rest",
});

const POSTURE_BY_ACTIVITY = Object.freeze({
  idle: "standing",
  thinking: "pondering",
  listening: "attentive",
  speaking: "conversing",
  working: "seated_work",
  reading: "reading",
  exploring: "walking",
  resting: "relaxed_rest",
});

function clamp(value, lo, hi) {
  return value < lo ? lo : value > hi ? hi : value;
}

function round4(value) {
  const rounded = Math.floor(Number(value) * 10000 + 0.5) / 10000;
  return Object.is(rounded, -0) || rounded === 0 ? 0 : rounded;
}

function formatFixed2(value) {
  // Exact deterministic half-up 2-decimal formatting (matches Python _format_fixed2).
  const scaled = Math.floor(Number(value) * 1_000_000_000 + 0.5);
  const cents = Math.floor((scaled + 5_000_000) / 10_000_000);
  const whole = Math.floor(cents / 100);
  const frac = cents % 100;
  return `${whole}.${String(frac).padStart(2, "0")}`;
}

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function requireNumber(value, name, lo, hi) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new Error(`${name} must be a finite number`);
  }
  if (value < lo || value > hi) {
    throw new Error(`${name} must be within [${lo}, ${hi}]`);
  }
  return value;
}

function normalizeSlots(rawSlots) {
  const src = isPlainObject(rawSlots) ? rawSlots : {};
  return {
    outfit: typeof src.outfit === "string" && src.outfit.length > 0 ? src.outfit : "default",
    accessories: Array.isArray(src.accessories) ? [...src.accessories] : [],
    held_item: src.held_item ?? null,
    status_badge: src.status_badge ?? null,
    theme_accent: src.theme_accent ?? null,
  };
}

export function normalizeBodyState(raw = {}) {
  if (!isPlainObject(raw)) {
    throw new Error("body state must be an object");
  }
  for (const key of Object.keys(raw)) {
    if (!ALLOWED_STATE_KEYS.has(key)) {
      throw new Error(`body_state contains unknown field: ${key}`);
    }
  }
  const mood = raw.mood ?? "neutral";
  if (!MOODS.includes(mood)) {
    throw new Error(`state.mood must be one of ${MOODS.join(", ")}`);
  }
  const activity = raw.activity ?? "idle";
  if (!ACTIVITIES.includes(activity)) {
    throw new Error(`state.activity must be one of ${ACTIVITIES.join(", ")}`);
  }
  const contextMode = raw.context_mode ?? "talk";
  if (!CONTEXT_MODES.includes(contextMode)) {
    throw new Error(`state.context_mode must be one of ${CONTEXT_MODES.join(", ")}`);
  }
  const intensity = requireNumber(raw.intensity ?? 0.5, "state.intensity", 0, 1);
  const energy = requireNumber(raw.energy ?? 0.7, "state.energy", 0, 1);
  const speaking = raw.speaking ?? false;
  if (typeof speaking !== "boolean") {
    throw new Error("state.speaking must be a boolean");
  }
  const mouthOpen = requireNumber(raw.mouth_open ?? 0.0, "state.mouth_open", 0, 1);
  const rawGaze = raw.gaze ?? [0.0, 0.0];
  if (!Array.isArray(rawGaze) || rawGaze.length !== 2) {
    throw new Error("state.gaze must be a 2-element [x, y] pair");
  }
  const gx = requireNumber(rawGaze[0], "state.gaze[0]", -1, 1);
  const gy = requireNumber(rawGaze[1], "state.gaze[1]", -1, 1);

  return {
    mood,
    intensity,
    energy,
    activity,
    context_mode: contextMode,
    gaze: [gx, gy],
    speaking,
    mouth_open: mouthOpen,
  };
}

export function normalizeBodyGesture(raw) {
  if (raw === null || raw === undefined) {
    return null;
  }
  if (!isPlainObject(raw)) {
    throw new Error("gesture must be an object");
  }
  for (const key of Object.keys(raw)) {
    if (!ALLOWED_GESTURE_KEYS.has(key)) {
      throw new Error(`gesture contains unknown field: ${key}`);
    }
  }
  const kind = raw.kind ?? "none";
  if (!GESTURES.includes(kind)) {
    throw new Error(`gesture.kind must be one of ${GESTURES.join(", ")}`);
  }
  const durationMs = raw.duration_ms ?? 0;
  if (!Number.isInteger(durationMs) || durationMs < 0 || durationMs > 30000) {
    throw new Error("gesture.duration_ms must be an integer between 0 and 30000");
  }
  const intensity = requireNumber(raw.intensity ?? 0.5, "gesture.intensity", 0, 1);
  return {
    kind,
    duration_ms: durationMs,
    intensity,
  };
}

export function validateNeutralEvent(raw) {
  if (!isPlainObject(raw)) {
    throw new Error("interaction event must be an object");
  }
  const forbidden = Object.keys(raw).filter((k) => FORBIDDEN_EVENT_SET.has(k)).sort();
  if (forbidden.length > 0) {
    throw new Error(
      `interaction event violates zero-forced-acting invariant; forbidden prescriptive field(s): ${forbidden.join(", ")}`
    );
  }
  for (const key of Object.keys(raw)) {
    if (!ALLOWED_EVENT_KEYS.has(key)) {
      throw new Error(`interaction_event contains unknown field: ${key}`);
    }
  }
  for (const req of ALLOWED_EVENT_KEYS) {
    if (!(req in raw)) {
      throw new Error(`interaction event missing required field: ${req}`);
    }
  }
  if (!NEUTRAL_EVENT_KINDS.includes(raw.kind)) {
    throw new Error(`event.kind must be one of ${NEUTRAL_EVENT_KINDS.join(", ")}`);
  }
  if (!NEUTRAL_EVENT_REGIONS.includes(raw.region)) {
    throw new Error(`event.region must be one of ${NEUTRAL_EVENT_REGIONS.join(", ")}`);
  }
  const timestamp = requireNumber(raw.timestamp, "event.timestamp", 0, 1e13);
  if (typeof raw.source_view !== "string" || raw.source_view.length === 0 || raw.source_view.length > 64) {
    throw new Error("event.source_view must be a non-empty string up to 64 characters");
  }
  for (let i = 0; i < raw.source_view.length; i += 1) {
    if (raw.source_view.charCodeAt(i) < 32) {
      throw new Error("event.source_view must not contain control characters");
    }
  }
  return {
    kind: raw.kind,
    region: raw.region,
    timestamp,
    source_view: raw.source_view,
  };
}

export function selectTarget(manifest, options = {}) {
  const {
    supportedTargets = FALLBACK_CHAIN,
    prefer = null,
    allowDrifted = false,
  } = options;

  const supportedList = Array.from(supportedTargets);
  for (const targetName of supportedList) {
    if (!FALLBACK_CHAIN.includes(targetName)) {
      throw new Error(`unsupported target name: ${targetName}`);
    }
  }
  const supportedSet = new Set(supportedList);

  if (prefer !== null && prefer !== undefined && !FALLBACK_CHAIN.includes(prefer)) {
    throw new Error(`prefer must be one of ${FALLBACK_CHAIN.join(", ")}`);
  }

  const ordered = [];
  if (prefer && supportedSet.has(prefer)) {
    ordered.push(prefer);
  }
  for (const item of FALLBACK_CHAIN) {
    if (supportedSet.has(item) && !ordered.includes(item)) {
      ordered.push(item);
    }
  }

  const targets = isPlainObject(manifest?.targets) ? manifest.targets : {};
  const anchorSha = manifest?.anchor?.sha256 ?? "";
  const driftedSkipped = [];

  for (const candidate of ordered) {
    if (TARGET_KINDS.includes(candidate)) {
      const artifact = targets[candidate];
      if (!artifact) {
        continue;
      }
      const isDrifted = artifact.derived_from_anchor_sha256 !== anchorSha;
      if (isDrifted && !allowDrifted) {
        driftedSkipped.push(candidate);
        continue;
      }
      let reason;
      if (candidate === prefer) {
        reason = isDrifted ? "preferred_drifted" : "preferred";
      } else if (isDrifted) {
        reason = "drifted_allowed";
      } else {
        reason = "highest_available_target";
      }
      return {
        target: candidate,
        reason,
        drifted_skipped: driftedSkipped,
        artifact,
      };
    }
    if (candidate === "anchor_image") {
      const reason =
        candidate === prefer
          ? "preferred"
          : driftedSkipped.length > 0
            ? "fallback_after_drift"
            : "fallback_anchor_image";
      return {
        target: "anchor_image",
        reason,
        drifted_skipped: driftedSkipped,
        artifact: null,
      };
    }
    if (candidate === "monogram") {
      const reason =
        candidate === prefer
          ? "preferred"
          : driftedSkipped.length > 0
            ? "fallback_after_drift"
            : "fallback_monogram";
      return {
        target: "monogram",
        reason,
        drifted_skipped: driftedSkipped,
        artifact: null,
      };
    }
  }

  return {
    target: "monogram",
    reason: driftedSkipped.length > 0 ? "fallback_after_drift" : "fallback_monogram_no_supported_target",
    drifted_skipped: driftedSkipped,
    artifact: null,
  };
}

function resolveInputs(rawState, rawGesture = null, rawSlots = null) {
  const state = normalizeBodyState(rawState);
  const gesture = normalizeBodyGesture(rawGesture);
  const profile = MOOD_PROFILES[state.mood];
  const hasGesture = gesture !== null && gesture.kind !== "none";
  const gKind = hasGesture ? gesture.kind : "none";
  const gDelta = GESTURE_DELTAS[gKind];
  const gi = hasGesture ? gesture.intensity : 0.0;
  const scaleI = 0.35 + 0.65 * state.intensity;
  const ctxScale = CONTEXT_SCALE[state.context_mode];
  const effMouthOpen = clamp(
    state.mouth_open > 0 ? state.mouth_open : state.speaking ? 0.35 : 0.0,
    0.0,
    1.0
  );
  const eyeOpen = clamp(profile.eyeOpen + (state.energy - 0.5) * 0.15 + gDelta.eye * gi, 0.0, 1.0);
  const slots = normalizeSlots(rawSlots);
  return { state, gesture: hasGesture ? gesture : null, profile, gKind, gDelta, gi, scaleI, ctxScale, effMouthOpen, eyeOpen, slots };
}

export function compileAvatar25d(rawState, rawGesture = null, rawSlots = null) {
  const { state, profile, gDelta, gi, scaleI, ctxScale, effMouthOpen, eyeOpen, slots } = resolveInputs(
    rawState,
    rawGesture,
    rawSlots
  );
  const headTiltDeg = clamp((profile.headTilt * scaleI + gDelta.roll * gi) * ctxScale, -25.0, 25.0);
  const browLift = clamp((profile.browLift * scaleI + gDelta.brow * gi) * ctxScale, -1.0, 1.0);
  const mouthShape = state.speaking && effMouthOpen >= 0.25 ? "open" : profile.mouthShape;
  const blush = clamp(profile.blush * scaleI, 0.0, 1.0);
  const actBreath =
    state.activity === "exploring" || state.activity === "speaking"
      ? 0.06
      : state.activity === "resting"
        ? -0.04
        : 0.0;
  const breathRateHz = clamp(0.18 + state.energy * 0.22 + actBreath, 0.1, 0.6);

  return {
    head_tilt_deg: round4(headTiltDeg),
    eye_open: round4(eyeOpen),
    brow_lift: round4(browLift),
    mouth_shape: mouthShape,
    mouth_open: round4(effMouthOpen),
    blush: round4(blush),
    breath_rate_hz: round4(breathRateHz),
    gaze_x: round4(clamp(state.gaze[0], -1.0, 1.0)),
    gaze_y: round4(clamp(state.gaze[1], -1.0, 1.0)),
    layer_slots: slots,
  };
}

export function compileLive2d(rawState, rawGesture = null, rawSlots = null) {
  const { state, profile, gDelta, gi, scaleI, ctxScale, effMouthOpen, eyeOpen } = resolveInputs(
    rawState,
    rawGesture,
    rawSlots
  );
  const browL = clamp((profile.browLift * scaleI + gDelta.brow * gi) * ctxScale, -1.0, 1.0);
  const browR = clamp(browL + (state.mood === "skeptical" ? 0.25 : 0.0), -1.0, 1.0);
  const eyeR = clamp(eyeOpen - (state.mood === "skeptical" ? 0.08 : 0.0), 0.0, 1.0);

  return {
    ParamAngleX: round4(clamp((state.gaze[0] * 18.0 + gDelta.yaw * gi) * ctxScale, -30.0, 30.0)),
    ParamAngleY: round4(clamp((state.gaze[1] * 15.0 + gDelta.pitch * gi) * ctxScale, -30.0, 30.0)),
    ParamAngleZ: round4(clamp((profile.headTilt * scaleI + gDelta.roll * gi) * ctxScale, -30.0, 30.0)),
    ParamEyeLOpen: round4(eyeOpen),
    ParamEyeROpen: round4(eyeR),
    ParamEyeBallX: round4(clamp(state.gaze[0], -1.0, 1.0)),
    ParamEyeBallY: round4(clamp(state.gaze[1], -1.0, 1.0)),
    ParamBrowLY: round4(browL),
    ParamBrowRY: round4(browR),
    ParamMouthForm: round4(clamp(profile.mouthForm * scaleI + gDelta.mouth * gi, -1.0, 1.0)),
    ParamMouthOpenY: round4(effMouthOpen),
    ParamBreath: round4(clamp(0.25 + state.energy * 0.5, 0.0, 1.0)),
    ParamBodyAngleX: round4(clamp((state.gaze[0] * 5.0 + gDelta.bodyX * gi) * ctxScale, -10.0, 10.0)),
  };
}

export function compileSprite2d(rawState, rawGesture = null, rawSlots = null) {
  const { state, gKind, slots } = resolveInputs(rawState, rawGesture, rawSlots);
  const clip = gKind !== "none" && gKind !== "blink" ? `gesture_${gKind}` : SPRITE_ACTIVITY_CLIP[state.activity];
  const actFps =
    state.activity === "exploring" || state.activity === "speaking"
      ? 4.0
      : state.activity === "resting"
        ? -2.0
        : 0.0;
  const fps = clamp(Math.floor(4.0 + state.energy * 8.0 + actFps + 0.5), 2, 16);
  const facing = state.gaze[0] < -0.25 ? "left" : state.gaze[0] > 0.25 ? "right" : "front";

  let emoteBubble = null;
  if (gKind === "wave" || gKind === "celebrate" || gKind === "sigh" || gKind === "shrug") {
    emoteBubble = gKind;
  } else if (
    (state.mood === "curious" ||
      state.mood === "amused" ||
      state.mood === "alert" ||
      state.mood === "tired" ||
      state.mood === "proud") &&
    state.intensity >= 0.4
  ) {
    emoteBubble = state.mood;
  }

  return {
    clip,
    fps,
    facing,
    emote_bubble: emoteBubble,
    slots,
  };
}

export function compileModel3d(rawState, rawGesture = null, rawSlots = null) {
  const { state, profile, gKind, gDelta, gi, scaleI, ctxScale, effMouthOpen, eyeOpen } = resolveInputs(
    rawState,
    rawGesture,
    rawSlots
  );
  const happy = clamp(profile.vrm[0] * scaleI + (gKind === "wave" || gKind === "celebrate" ? 0.25 * gi : 0.0), 0.0, 1.0);
  const sad = clamp(profile.vrm[4] * scaleI + (gKind === "sigh" ? 0.20 * gi : 0.0), 0.0, 1.0);

  return {
    happy: round4(happy),
    relaxed: round4(clamp(profile.vrm[1] * scaleI, 0.0, 1.0)),
    surprised: round4(clamp(profile.vrm[2] * scaleI, 0.0, 1.0)),
    angry: round4(clamp(profile.vrm[3] * scaleI, 0.0, 1.0)),
    sad: round4(sad),
    aa: round4(effMouthOpen),
    blink: round4(clamp(1.0 - eyeOpen, 0.0, 1.0)),
    look_x: round4(clamp(state.gaze[0], -1.0, 1.0)),
    look_y: round4(clamp(state.gaze[1], -1.0, 1.0)),
    head_pitch: round4(clamp((state.gaze[1] * 15.0 + gDelta.pitch * gi) * ctxScale, -30.0, 30.0)),
    head_yaw: round4(clamp((state.gaze[0] * 18.0 + gDelta.yaw * gi) * ctxScale, -30.0, 30.0)),
    head_roll: round4(clamp((profile.headTilt * scaleI + gDelta.roll * gi) * ctxScale, -25.0, 25.0)),
    posture: POSTURE_BY_ACTIVITY[state.activity],
  };
}

export function compileFrame(manifest, rawState, options = {}) {
  const {
    gesture = null,
    supportedTargets = FALLBACK_CHAIN,
    prefer = null,
    allowDrifted = false,
  } = options;

  const state = normalizeBodyState(rawState);
  const normalizedGesture = normalizeBodyGesture(gesture);
  const activeGesture = normalizedGesture && normalizedGesture.kind !== "none" ? normalizedGesture : null;
  const slots = normalizeSlots(manifest?.slots);
  const selection = selectTarget(manifest, { supportedTargets, prefer, allowDrifted });

  let params;
  if (selection.target === "avatar_25d") {
    params = compileAvatar25d(state, activeGesture, slots);
  } else if (selection.target === "live2d") {
    params = compileLive2d(state, activeGesture, slots);
  } else if (selection.target === "sprite_2d") {
    params = compileSprite2d(state, activeGesture, slots);
  } else if (selection.target === "model_3d") {
    params = compileModel3d(state, activeGesture, slots);
  } else if (selection.target === "anchor_image") {
    params = {
      anchor_path: manifest.anchor.path,
      anchor_sha256: manifest.anchor.sha256,
      mime: manifest.anchor.mime,
      width: manifest.anchor.width,
      height: manifest.anchor.height,
      mood: state.mood,
      activity: state.activity,
      slots,
    };
  } else {
    params = {
      monogram: manifest.dna.monogram,
      palette: { ...manifest.dna.palette },
      mood: state.mood,
      activity: state.activity,
      speaking: state.speaking,
      slots,
    };
  }

  return {
    protocol_version: PROTOCOL_VERSION,
    character_id: manifest.dna.id,
    target: selection.target,
    fallback_reason: selection.reason,
    drifted_skipped: selection.drifted_skipped,
    params,
    state,
    gesture: activeGesture,
    slots,
  };
}

export function proprioceptionLine(manifest, rawState, options = {}) {
  const state = normalizeBodyState(rawState);
  const slots = normalizeSlots(manifest?.slots);
  const activeTarget = options.activeTarget ?? selectTarget(manifest).target;
  const rawEvents = Array.isArray(options.recentEvents) ? options.recentEvents : [];
  const validated = rawEvents.map((ev) => validateNeutralEvent(ev));
  const tokens = validated.slice(-3).map((ev) => `${ev.kind}@${ev.region}`);

  const base =
    `[body id=${manifest.dna.id} target=${activeTarget} mode=${state.context_mode} ` +
    `mood=${state.mood}(${formatFixed2(state.intensity)}) act=${state.activity} ` +
    `energy=${formatFixed2(state.energy)} speak=${state.speaking ? 1 : 0} outfit=${slots.outfit}`;
  const badgePart = slots.status_badge ? ` badge=${slots.status_badge}` : "";
  const eventsPart = tokens.length > 0 ? ` cues=${tokens.join(",")}` : "";

  let candidate = `${base}${badgePart}${eventsPart}]`;
  if (candidate.length <= PROPRIOCEPTION_MAX_CHARS) {
    return candidate;
  }

  let trimmed = [...tokens];
  while (trimmed.length > 0) {
    trimmed = trimmed.slice(1);
    const ep = trimmed.length > 0 ? ` cues=${trimmed.join(",")}` : "";
    candidate = `${base}${badgePart}${ep}]`;
    if (candidate.length <= PROPRIOCEPTION_MAX_CHARS) {
      return candidate;
    }
  }

  candidate = `${base}]`;
  if (candidate.length <= PROPRIOCEPTION_MAX_CHARS) {
    return candidate;
  }
  return `${candidate.slice(0, PROPRIOCEPTION_MAX_CHARS - 4)}...]`;
}

export function createBodyRuntime(manifest, options = {}) {
  const {
    supportedTargets = FALLBACK_CHAIN,
    prefer = null,
    allowDrifted = false,
    onEvent = null,
    scheduleTimer = (fn, ms) => setTimeout(fn, ms),
    cancelTimer = (handle) => clearTimeout(handle),
  } = options;

  let currentState = normalizeBodyState({});
  let activeGesture = null;
  let gestureTimer = null;
  let recentEvents = [];

  function clearGestureTimer() {
    if (gestureTimer !== null) {
      cancelTimer(gestureTimer);
      gestureTimer = null;
    }
  }

  function currentFrame() {
    return compileFrame(manifest, currentState, {
      gesture: activeGesture,
      supportedTargets,
      prefer,
      allowDrifted,
    });
  }

  function setState(patch = {}) {
    currentState = normalizeBodyState({ ...currentState, ...patch });
    return currentFrame();
  }

  function triggerGesture(rawGesture, onDecay = null) {
    const normalized = normalizeBodyGesture(rawGesture);
    const nextGesture = normalized && normalized.kind !== "none" ? normalized : null;
    clearGestureTimer();
    activeGesture = nextGesture;
    if (activeGesture && activeGesture.duration_ms > 0) {
      gestureTimer = scheduleTimer(() => {
        gestureTimer = null;
        activeGesture = null;
        if (typeof onDecay === "function") {
          onDecay(currentFrame());
        }
      }, activeGesture.duration_ms);
    }
    return currentFrame();
  }

  function emitInteraction(rawEvent) {
    const validated = validateNeutralEvent(rawEvent);
    recentEvents = [...recentEvents.slice(-7), validated];
    if (typeof onEvent === "function") {
      onEvent(validated);
    }
    return validated;
  }

  function getProprioception() {
    const frame = currentFrame();
    return proprioceptionLine(manifest, currentState, {
      activeTarget: frame.target,
      recentEvents,
    });
  }

  function dispose() {
    clearGestureTimer();
  }

  return {
    getState: () => ({ ...currentState, gaze: [...currentState.gaze] }),
    getGesture: () => (activeGesture ? { ...activeGesture } : null),
    getRecentEvents: () => recentEvents.map((ev) => ({ ...ev })),
    resolveTarget: () => selectTarget(manifest, { supportedTargets, prefer, allowDrifted }),
    currentFrame,
    setState,
    triggerGesture,
    emitInteraction,
    getProprioception,
    dispose,
  };
}
