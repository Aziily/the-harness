import test from "node:test";
import assert from "node:assert/strict";

import {
  ACTIVITIES,
  CONTEXT_MODES,
  FALLBACK_CHAIN,
  GESTURES,
  MOODS,
  NEUTRAL_EVENT_KINDS,
  PROTOCOL_VERSION,
  compileAvatar25d,
  compileFrame,
  compileLive2d,
  compileModel3d,
  compileSprite2d,
  createBodyRuntime,
  normalizeBodyState,
  proprioceptionLine,
  selectTarget,
  validateNeutralEvent,
} from "../runtime/body_runtime.js";

const ANCHOR_SHA = "a".repeat(64);
const STALE_SHA = "b".repeat(64);

function makeManifest(overrides = {}) {
  return {
    protocol_version: PROTOCOL_VERSION,
    dna: {
      id: "neon",
      name: "Neon",
      archetype: "field-researcher",
      palette: {
        primary: "#18222F",
        secondary: "#2B3A4D",
        accent: "#3DD6C6",
      },
      silhouette: "short-bob-jacket-compact",
      traits_visual: ["teal-accent-pin"],
      proportions: { head_ratio: 0.22 },
      monogram: "NE",
    },
    anchor: {
      path: "anchor/front.png",
      sha256: ANCHOR_SHA,
      mime: "image/png",
      width: 512,
      height: 512,
      style_tag: "cel-flat-v1",
    },
    slots: {
      outfit: "lab-coat",
      accessories: ["visor"],
      held_item: "notebook",
      status_badge: "focus",
      theme_accent: "#3DD6C6",
    },
    targets: {
      model_3d: { entry: "targets/model_3d/neon.vrm", derived_from_anchor_sha256: ANCHOR_SHA },
      live2d: { entry: "targets/live2d/neon.model3.json", derived_from_anchor_sha256: ANCHOR_SHA },
      avatar_25d: { entry: "targets/avatar_25d/rig.json", derived_from_anchor_sha256: ANCHOR_SHA },
      sprite_2d: { entry: "targets/sprite_2d/sheet.png", derived_from_anchor_sha256: ANCHOR_SHA },
    },
    ...overrides,
  };
}

test("exports canonical protocol constants and normalizes body state", () => {
  assert.equal(PROTOCOL_VERSION, "0.1");
  assert.deepEqual(FALLBACK_CHAIN, [
    "model_3d",
    "live2d",
    "avatar_25d",
    "sprite_2d",
    "anchor_image",
    "monogram",
  ]);
  assert.equal(MOODS.length, 10);
  assert.equal(ACTIVITIES.length, 8);
  assert.equal(CONTEXT_MODES.length, 4);
  assert.equal(GESTURES.length, 10);
  assert.equal(NEUTRAL_EVENT_KINDS.length, 5);

  const defaults = normalizeBodyState({});
  assert.deepEqual(defaults, {
    mood: "neutral",
    intensity: 0.5,
    energy: 0.7,
    activity: "idle",
    context_mode: "talk",
    gaze: [0, 0],
    speaking: false,
    mouth_open: 0,
  });

  assert.throws(() => normalizeBodyState({ mood: "hyper" }), /state\.mood/);
  assert.throws(() => normalizeBodyState({ intensity: 1.5 }), /state\.intensity/);
  assert.throws(() => normalizeBodyState({ gaze: [0, 2] }), /state\.gaze\[1\]/);
});

test("selectTarget follows deterministic fallback chain and skips drifted targets", () => {
  const manifest = makeManifest();
  assert.equal(selectTarget(manifest).target, "model_3d");
  assert.equal(selectTarget(manifest, { prefer: "avatar_25d" }).target, "avatar_25d");

  const drifted = makeManifest({
    targets: {
      model_3d: { entry: "targets/model_3d/neon.vrm", derived_from_anchor_sha256: STALE_SHA },
      live2d: { entry: "targets/live2d/neon.model3.json", derived_from_anchor_sha256: STALE_SHA },
      avatar_25d: { entry: "targets/avatar_25d/rig.json", derived_from_anchor_sha256: ANCHOR_SHA },
    },
  });

  const sel = selectTarget(drifted);
  assert.equal(sel.target, "avatar_25d");
  assert.deepEqual(sel.drifted_skipped, ["model_3d", "live2d"]);

  const selAllow = selectTarget(drifted, { allowDrifted: true });
  assert.equal(selAllow.target, "model_3d");
  assert.equal(selAllow.reason, "drifted_allowed");

  const selFallback = selectTarget(drifted, { supportedTargets: ["model_3d", "live2d", "anchor_image", "monogram"] });
  assert.equal(selFallback.target, "anchor_image");
  assert.equal(selFallback.reason, "fallback_after_drift");

  const selMonogram = selectTarget(drifted, { supportedTargets: ["live2d"] });
  assert.equal(selMonogram.target, "monogram");
  assert.equal(selMonogram.reason, "fallback_after_drift");
});

test("all four compilers produce bounded deterministic outputs", () => {
  const manifest = makeManifest();
  const state = {
    mood: "warm",
    intensity: 0.7,
    energy: 0.8,
    activity: "speaking",
    context_mode: "talk",
    gaze: [-0.4, 0.2],
    speaking: true,
    mouth_open: 0.5,
  };
  const gesture = { kind: "wave", duration_ms: 400, intensity: 0.6 };

  const a25 = compileAvatar25d(state, gesture, manifest.slots);
  assert.equal(a25.mouth_shape, "open");
  assert.equal(a25.mouth_open, 0.5);
  assert.equal(a25.layer_slots.outfit, "lab-coat");

  const l2d = compileLive2d(state, gesture, manifest.slots);
  assert.equal(l2d.ParamMouthOpenY, 0.5);
  assert.equal(l2d.ParamEyeBallX, -0.4);

  const sp = compileSprite2d(state, gesture, manifest.slots);
  assert.equal(sp.clip, "gesture_wave");
  assert.equal(sp.facing, "left");
  assert.equal(sp.emote_bubble, "wave");

  const m3d = compileModel3d(state, gesture, manifest.slots);
  assert.equal(m3d.posture, "conversing");
  assert.equal(m3d.aa, 0.5);

  const frame = compileFrame(manifest, state, { gesture, prefer: "live2d" });
  assert.equal(frame.target, "live2d");
  assert.equal(frame.character_id, "neon");
  assert.deepEqual(frame.params, l2d);
});

test("validateNeutralEvent enforces strictly neutral upward cues", () => {
  const valid = validateNeutralEvent({
    kind: "pointer_hover",
    region: "face",
    timestamp: 1796890001,
    source_view: "talk",
  });
  assert.deepEqual(valid, {
    kind: "pointer_hover",
    region: "face",
    timestamp: 1796890001,
    source_view: "talk",
  });

  for (const key of ["emotion", "affection", "dialogue", "forced_reaction", "script"]) {
    assert.throws(
      () =>
        validateNeutralEvent({
          kind: "pointer_tap",
          region: "head",
          timestamp: 1796890002,
          source_view: "talk",
          [key]: "forced",
        }),
      /zero-forced-acting/
    );
  }
});

test("createBodyRuntime manages state, gesture decay, neutral events, and proprioception", () => {
  const manifest = makeManifest();
  const seenEvents = [];
  let scheduledFn = null;
  let scheduledMs = null;
  let cancelled = false;

  const runtime = createBodyRuntime(manifest, {
    supportedTargets: ["avatar_25d", "anchor_image", "monogram"],
    onEvent: (ev) => seenEvents.push(ev),
    scheduleTimer: (fn, ms) => {
      scheduledFn = fn;
      scheduledMs = ms;
      return "timer-1";
    },
    cancelTimer: () => {
      cancelled = true;
    },
  });

  const frame1 = runtime.setState({ mood: "curious", activity: "thinking", context_mode: "work" });
  assert.equal(frame1.target, "avatar_25d");
  assert.equal(frame1.state.mood, "curious");

  let decayedFrame = null;
  const frame2 = runtime.triggerGesture({ kind: "nod", duration_ms: 350, intensity: 0.8 }, (f) => {
    decayedFrame = f;
  });
  assert.equal(frame2.gesture.kind, "nod");
  assert.equal(scheduledMs, 350);

  scheduledFn();
  assert.equal(runtime.getGesture(), null);
  assert.notEqual(decayedFrame, null);
  assert.equal(decayedFrame.gesture, null);

  runtime.emitInteraction({
    kind: "pointer_tap",
    region: "badge",
    timestamp: 1796890010,
    source_view: "work",
  });
  assert.equal(seenEvents.length, 1);

  const line = runtime.getProprioception();
  assert.ok(line.length <= 220);
  assert.ok(line.includes("target=avatar_25d"));
  assert.ok(line.includes("cues=pointer_tap@badge"));

  // Verify standalone proprioceptionLine parity helper too.
  const directLine = proprioceptionLine(manifest, runtime.getState(), {
    activeTarget: "avatar_25d",
    recentEvents: seenEvents,
  });
  assert.equal(line, directLine);

  // Trigger another gesture then dispose to verify timer cleanup.
  runtime.triggerGesture({ kind: "wave", duration_ms: 500, intensity: 0.5 });
  runtime.dispose();
  assert.equal(cancelled, true);
});

test("invalid triggerGesture does not cancel or strand an active gesture timer", async () => {
  const manifest = makeManifest();

  // Deterministic fake-timer check: invalid input must not cancel the previous timer.
  let scheduledFn = null;
  let cancelCount = 0;
  let decayedFrame = null;
  const fakeRuntime = createBodyRuntime(manifest, {
    scheduleTimer: (fn) => {
      scheduledFn = fn;
      return "timer-wave";
    },
    cancelTimer: () => {
      cancelCount += 1;
    },
  });

  fakeRuntime.triggerGesture({ kind: "wave", duration_ms: 200 }, (frame) => {
    decayedFrame = frame;
  });
  assert.throws(() => fakeRuntime.triggerGesture({ kind: "invalid" }), /gesture\.kind/);
  assert.throws(() => fakeRuntime.triggerGesture({ kind: "nod", duration_ms: -1 }), /duration_ms/);
  assert.equal(cancelCount, 0);
  assert.equal(fakeRuntime.getGesture()?.kind, "wave");

  scheduledFn();
  assert.equal(fakeRuntime.getGesture(), null);
  assert.notEqual(decayedFrame, null);
  assert.equal(decayedFrame.gesture, null);

  // Real-timer repro: wave(200ms) -> invalid gesture caught -> expires to null after 350ms.
  const realRuntime = createBodyRuntime(manifest);
  try {
    realRuntime.triggerGesture({ kind: "wave", duration_ms: 200 });
    assert.throws(() => realRuntime.triggerGesture({ kind: "invalid" }), /gesture\.kind/);
    assert.equal(realRuntime.getGesture()?.kind, "wave");
    await new Promise((resolve) => setTimeout(resolve, 350));
    assert.equal(realRuntime.getGesture(), null);
  } finally {
    realRuntime.dispose();
  }
});

test("proprioceptionLine uses deterministic half-up 2-decimal formatting", () => {
  const manifest = makeManifest();
  const cases = [
    [0.0, 1.0, "0.00", "1.00"],
    [0.125, 0.375, "0.13", "0.38"],
    [0.625, 0.875, "0.63", "0.88"],
    [0.145, 0.255, "0.15", "0.26"],
    [0.995, 0.005, "1.00", "0.01"],
  ];
  for (const [intensity, energy, expI, expE] of cases) {
    const line = proprioceptionLine(
      manifest,
      { mood: "neutral", intensity, energy },
      { activeTarget: "avatar_25d" }
    );
    assert.ok(
      line.includes(`mood=neutral(${expI})`) && line.includes(`energy=${expE}`),
      `expected (${expI}, ${expE}) for (${intensity}, ${energy}), got: ${line}`
    );
  }
});
