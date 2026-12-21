import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

import {
  FALLBACK_TIERS,
  FORBIDDEN_FIELDS,
  PHYSICAL_EVENT_KINDS,
  PROJECTION_SCHEMA,
  SELF_OBS_SCHEMA,
  buildSelfObservation,
  canonicalJson,
  hitTestProjection,
  projectEmbodiment,
  quantize,
  renderSvgPreview,
  round4,
  sha256Hex,
  validatePhysicalEvent,
  validatePhysicalState,
} from "../runtime/embodiment_runtime.mjs";

// Fixtures mirror tests/test_embodiment_projection.py; GOLDEN hashes were produced by the
// Python implementation (harness_avatar/projection.py), so these assertions pin cross-language
// parity even when only the Node suite runs.
const SEED = "3f".repeat(32);
const PUB = "a1".repeat(32);
const CARRIER_HASH = "c7".repeat(32);
const ASSET_SHA = "5e".repeat(32);

const GOLDEN = {
  procedural_att_128_light: "825d541ba83ece9f2e8e8b349b589fafed17b2f5b15ca6a2e9da1c61475dc3f8",
  procedural_att_24_dark: "08d1242add6847d4f26db758bc99c09ef85742d4d002b96f10d46664eda5dbd7",
  procedural_128_light: "e65fb93be0856735530b9585f48c554f8f18c1abefcfedcf6a9701ffe275dc73",
  bound_att_34_light: "c92a7c80f1f812386a9b89e0ea1cc8aba9b0c7a69b3707e114219437f6909585",
  monogram_256_dark: "ad9968d8c9ff85b9b2500574694700731ffddfa1635daa5cc9fd14c5805c161b",
  neutral_default: "f53e1305241cef551efc4c7887f6c85dd1c244141e9e0d53a66f0c485e5d1484",
  physics_variant: "09613a2906f8be5e9cc8e78a058f86e8b818ea5d8533a709b762297055e5b2f5",
  self_obs_sha: "a7593c6b722a9389e2cf6ecb50ad7fb1aede40711e2657697b9c38d098da0693",
  astral_keys_128: "e7079c8f54fa28523ffd833df6a0b66e58c68a6612a327d9f605a3f5fe272bb8",
  equal_z_128: "04ba30cdbe947f06bbb5b0541d6fdccd5afacf3320b412551a968ec4137d0d66",
  svg_procedural_att_128_light: "4c4c415c72955ad3cca1c55ac5669f14f77a8ef7ec733602daca8c3c236451c6",
  bound_svg_2a_34_dark: "cbd8058e237ad7d87c57ea14c3e182f038a80d7715a215d0eaaa515340b01c40",
  polygon_128_light: "29d3324549b1a1aa727cf69826e4cfd634f591acd71280d6f0cefc9813e3534f",
  shapes_2a_128: "28c93cc0faf65e6aff42cfa56c170d565713235051c8b32408938de6e3e54759",
  svg_shapes_2a_128: "77dec115a54afca1db55461759f1e3efe73511884348fc52eb33968c036e36dd",
  bound_no_uri_default: "dc1defcb5433fde12de2e8680b8f66f10fc1db4cb12037d9b148b91a57f0bcb0",
};

function shapes2aEmbodiment() {
  // layer data shapes the 2A sample pack emits
  const emb = proceduralEmbodiment();
  emb.carrier.layers = [
    { id: "chassis", kind: "primitive", z: 0.0, data: { shape: "hexagon", radius: 0.75, fill: "#142850" } },
    { id: "hub", kind: "vector_svg", z: 0.1, data: { svg: SVG_ASSET } },
    { id: "inner_ring", kind: "primitive", z: 0.2, data: { shape: "ring", r: 0.35, stroke: "#00A8CC" } },
    { id: "outer_glyph", kind: "monogram", z: 0.3, data: { glyph: "G2", color: "#27496D" } },
    { id: "cross", kind: "primitive", z: 0.15, data: { shape: "crosshair", span: 0.5, stroke: "#27496D" } },
    { id: "beacon", kind: "primitive", z: 0.4, data: { shape: "beacon", radius: 0.2, stops: [0.0, 0.5, 1.0] } },
  ];
  return emb;
}

const SVG_ASSET = "<svg xmlns='http://www.w3.org/2000/svg' viewBox='-1 -1 2 2'><circle r='1' fill='#123456'/></svg>";

function bound2a(mime, uri, attachments = []) {
  // bound carrier in the shape 2A emits: one z=0 asset layer with bounds
  const emb = boundEmbodiment(attachments);
  emb.carrier.asset_mime = mime;
  emb.carrier.asset_uri = uri;
  const data = { mime, sha256: ASSET_SHA, uri, bounds: [-1.0, -1.0, 1.0, 1.0] };
  let kind = "bitmap_ref";
  if (mime === "image/svg+xml") {
    kind = "vector_svg";
    data.svg = SVG_ASSET;
  }
  emb.carrier.layers = [{ id: "asset", kind, z: 0.0, data }];
  return emb;
}

function polygonEmbodiment() {
  const emb = proceduralEmbodiment();
  emb.carrier.layers.push({
    id: "tri",
    kind: "primitive",
    z: 3,
    data: { shape: "polygon", points: [[-0.3, -0.2], [0.3, -0.2], [0.0, 0.35]], fill: "token:accent" },
  });
  return emb;
}

function astralKeyEmbodiment() {
  // U+FF5E sorts before U+1F600 by code point but after it by UTF-16 code unit (0xD83D).
  const emb = proceduralEmbodiment();
  emb.carrier.layers[0].data = { shape: "circle", r: 0.5, "～": 1, "\u{1F600}": 2 };
  return emb;
}

function proceduralEmbodiment(attachments = []) {
  return {
    schema: "embodiment-v2",
    certificate: {
      schema: "embodiment-cert-v2",
      pubkey_hex: PUB,
      seed_hex: SEED,
      carrier_kind: "procedural_pack",
      carrier_hash: CARRIER_HASH,
      pack_id: "flat-pack-v1",
      constraints_hash: null,
      asset_mime: null,
      signature_hex: "0d".repeat(64),
    },
    carrier: {
      carrier_kind: "procedural_pack",
      seed_hex: SEED,
      pack_id: "flat-pack-v1",
      constraints: {},
      asset_mime: null,
      asset_sha256: null,
      asset_uri: "",
      layers: [
        { id: "base", kind: "primitive", z: 0, data: { shape: "ellipse", rx: 0.7, ry: 0.62, fill: "#F2C14E" } },
        { id: "dot-a", kind: "primitive", z: 1, data: { shape: "circle", r: 0.06, fill: "token:fg" } },
        { id: "dot-b", kind: "primitive", z: 1, data: { shape: "circle", r: 1 / 3 / 5, fill: "token:fg" } },
        {
          id: "mark",
          kind: "vector_svg",
          z: 2,
          data: { paths: [{ d: "M -0.2 0.3 Q 0 0.42 0.2 0.3", fill: "none", stroke: "token:stroke" }] },
        },
      ],
      ref_points: {
        top: { name: "top", x: 0.0, y: 0.7, z: 0.0 },
        side: { name: "side", x: -0.62, y: 0.00005, z: 0.5 },
      },
      carrier_hash: CARRIER_HASH,
    },
    attachments: [...attachments],
  };
}

function boundEmbodiment(attachments = []) {
  const emb = proceduralEmbodiment(attachments);
  emb.certificate.carrier_kind = "bound_asset";
  emb.certificate.asset_mime = "image/png";
  Object.assign(emb.carrier, {
    carrier_kind: "bound_asset",
    pack_id: null,
    asset_mime: "image/png",
    asset_sha256: ASSET_SHA,
    asset_uri: "assets/self.png",
    layers: [],
  });
  return emb;
}

function attachment(objectId, opts = {}) {
  const { layerId = "star", refPoint = "top", x = 0.1, y = 0.05, z = 1.0, scale = 1.25, rot = 15.5, data, kind = "sticker" } = opts;
  return {
    object_id: objectId,
    visual_hash: "9a".repeat(32),
    kind,
    layer: { id: layerId, kind: "primitive", z: 0, data: data || { shape: "rect", w: 0.3, h: 1 / 3, fill: "#bf8700" } },
    transform: { x, y, z, scale, rotation_deg: rot, ref_point: refPoint },
    owner: "self",
    version: 2,
  };
}

const ATTACHMENTS = [
  attachment("obj-a"),
  attachment("obj-b", {
    layerId: "leaf",
    refPoint: "side",
    x: -0.00005,
    y: 0.12345,
    z: 0.25,
    scale: 0.5,
    rot: -30.0,
    data: { shape: "circle", r: 0.2, fill: "#1a7f37", stroke: "token:stroke" },
  }),
  attachment("obj-c", {
    layerId: "halo",
    refPoint: "missing-point",
    x: 0.0,
    y: 0.0,
    z: -1.0,
    scale: 4.0,
    rot: 0.0,
    data: { shape: "ellipse", rx: 0.9, ry: 0.2, fill: "none", stroke: "#4493F8" },
    kind: "ring",
  }),
];

const PHYSICS_VARIANT = {
  theme: "dark",
  viewport_px: 128,
  active: true,
  activity_level: 0.33333,
  phase_rad: 3.14159,
  motion_dx: 0.12345,
  motion_dy: -0.5,
  scale_pulse: 1.1,
  speaking_amplitude: 5e-5,
};

const EVENTS = [
  { kind: "pointer_contact", x: 0.0, y: 0.0, timestamp: 1797812000.25, source_view: "desktop" },
  { kind: "pointer_drag", x: 0.1, y: 0.75, dx: 0.2, dy: -0.1, timestamp: 1797812001.0, target_object_id: "obj-a" },
  { kind: "pointer_dwell", x: -0.62, y: 0.12, dwell_ms: 850, timestamp: 1797812002.5 },
  { kind: "viewport_focus", x: 0.99, y: -0.99, timestamp: 0 },
];

function deepFreeze(value) {
  if (value && typeof value === "object") {
    Object.freeze(value);
    for (const v of Object.values(value)) deepFreeze(v);
  }
  return value;
}

test("pure-JS SHA-256 matches node:crypto, including multi-block and non-ASCII input", () => {
  const samples = ["", "abc", "a".repeat(55), "a".repeat(56), "a".repeat(64), "a".repeat(1000), "Ωp 豆眼 \u{1F600}", "x\"y\\z"];
  for (let n = 0; n < 130; n += 7) samples.push("q".repeat(n) + "é");
  for (const s of samples) assert.equal(sha256Hex(s), createHash("sha256").update(s, "utf8").digest("hex"), JSON.stringify(s));
});

test("quantize is half-up on doubles and rejects non-numbers", () => {
  assert.equal(quantize(0.00005), 1);
  assert.equal(quantize(-0.00005), 0);
  assert.equal(quantize(0.12345), 1235);
  assert.equal(quantize(1 / 3), 3333);
  assert.equal(quantize(2 / 3), 6667);
  assert.equal(round4(0.1 + 0.2), 0.3);
  for (const bad of [true, null, "1", Infinity, NaN, 1e12]) assert.throws(() => quantize(bad));
});

test("golden projection hashes equal the Python implementation", () => {
  assert.equal(projectEmbodiment(proceduralEmbodiment(ATTACHMENTS), { viewport_px: 128, theme: "light" }).projection_hash, GOLDEN.procedural_att_128_light);
  assert.equal(projectEmbodiment(proceduralEmbodiment(ATTACHMENTS), { viewport_px: 24, theme: "dark" }).projection_hash, GOLDEN.procedural_att_24_dark);
  assert.equal(projectEmbodiment(proceduralEmbodiment(), { viewport_px: 128, theme: "light" }).projection_hash, GOLDEN.procedural_128_light);
  assert.equal(projectEmbodiment(boundEmbodiment(ATTACHMENTS.slice(0, 2)), { viewport_px: 34, theme: "light" }).projection_hash, GOLDEN.bound_att_34_light);
  assert.equal(
    projectEmbodiment({ fallback_tier: "monogram", label: "Ωp", seed_hex: SEED }, { viewport_px: 256, theme: "dark" }).projection_hash,
    GOLDEN.monogram_256_dark,
  );
  assert.equal(projectEmbodiment(null, null).projection_hash, GOLDEN.neutral_default);
  assert.equal(projectEmbodiment(proceduralEmbodiment(ATTACHMENTS), PHYSICS_VARIANT).projection_hash, GOLDEN.physics_variant);
  const obs = buildSelfObservation(proceduralEmbodiment(ATTACHMENTS), { viewport_px: 128 }, EVENTS);
  assert.equal(sha256Hex(canonicalJson(obs)), GOLDEN.self_obs_sha);
});

test("equal z draws carrier before attachment; keys sort by code point; monogram keeps two code points", () => {
  const eqz = projectEmbodiment(proceduralEmbodiment([attachment("obj-z", { layerId: "aa-front" })]), { viewport_px: 128 });
  assert.deepEqual(
    eqz.layers.filter((l) => l.z === 10000).map((l) => [l.source, l.id]),
    [["carrier", "dot-a"], ["carrier", "dot-b"], ["attachment", "aa-front"]],
  );
  assert.equal(eqz.projection_hash, GOLDEN.equal_z_128);
  const astral = projectEmbodiment(astralKeyEmbodiment(), { viewport_px: 128 });
  assert.ok(canonicalJson(astral).includes('"～":10000,"\u{1F600}":20000'));
  assert.equal(astral.projection_hash, GOLDEN.astral_keys_128);
  assert.equal(projectEmbodiment({ fallback_tier: "monogram", label: "\u{1F600}ab" }).layers[0].data.label, "\u{1F600}a");
});

test("2A-shaped bound carriers and polygon layers", () => {
  const bitmap = projectEmbodiment(bound2a("image/png", "assets/self.png"), { viewport_px: 128 });
  assert.equal(bitmap.tier, "bound_asset");
  assert.deepEqual(bitmap.layers.map((l) => l.id), ["asset"]);
  const svgFrame = projectEmbodiment(bound2a("image/svg+xml", "assets/self.svg", ATTACHMENTS.slice(0, 1)), { viewport_px: 34, theme: "dark" });
  assert.equal(svgFrame.projection_hash, GOLDEN.bound_svg_2a_34_dark);
  const svg = renderSvgPreview(svgFrame);
  assert.ok(svg.includes('<image href="assets/self.svg"'));
  assert.ok(!svg.includes("#123456"));
  const evil = bound2a("image/svg+xml", "assets/self.svg");
  evil.carrier.layers[0].data.svg = "<svg onload='x()'/>";
  assert.throws(() => projectEmbodiment(evil));
  // attachment depth = ref_point.z + transform.z + layer.z
  const att = attachment("obj-d", { refPoint: "side", z: 0.25 });
  att.layer.z = 0.5;
  const zf = projectEmbodiment(proceduralEmbodiment([att]));
  assert.deepEqual(zf.layers.filter((l) => l.object_id === "obj-d").map((l) => l.z), [12500]);
  const poly = projectEmbodiment(polygonEmbodiment(), { viewport_px: 128 });
  assert.equal(poly.projection_hash, GOLDEN.polygon_128_light);
  assert.ok(renderSvgPreview(poly).includes('<polygon points="-0.3,-0.2 0.3,-0.2 0,0.35"'));
});

test("2A pack shapes render faithfully and match Python", () => {
  const frame = projectEmbodiment(shapes2aEmbodiment(), { viewport_px: 128 });
  assert.equal(frame.projection_hash, GOLDEN.shapes_2a_128);
  const svg = renderSvgPreview(frame);
  assert.equal(sha256Hex(svg), GOLDEN.svg_shapes_2a_128);
  assert.ok(svg.includes('<polygon points="0,-0.75 -0.6495,-0.375 -0.6495,0.375 0,0.75 0.6495,0.375 0.6495,-0.375" fill="#142850"/>'));
  assert.ok(svg.includes('href="data:image/svg+xml;base64,'));
  assert.ok(!svg.includes("<svg xmlns='http"));
  const noUri = projectEmbodiment(bound2a("image/png", ""));
  assert.deepEqual([noUri.tier, noUri.fallback_reason], ["bound_asset", null]);
  assert.equal(noUri.projection_hash, GOLDEN.bound_no_uri_default);
});

test("inline svg assets are base64-referenced exactly like Buffer (all padding lengths, non-ASCII)", () => {
  for (const extra of ["", "a", "ab", "abc", "é", "豆", "\u{1F600}"]) {
    const src = `<svg xmlns='http://www.w3.org/2000/svg'><title>${extra}</title></svg>`;
    const emb = proceduralEmbodiment();
    emb.carrier.layers = [{ id: "hub", kind: "vector_svg", z: 0, data: { svg: src } }];
    const svg = renderSvgPreview(projectEmbodiment(emb, { viewport_px: 64 }));
    const b64 = svg.match(/data:image\/svg\+xml;base64,([A-Za-z0-9+/=]*)"/)[1];
    assert.equal(b64, Buffer.from(src, "utf8").toString("base64"), JSON.stringify(extra));
  }
});

test("projection is pure: frozen inputs, repeatable output, integer-only frame", () => {
  const emb = deepFreeze(proceduralEmbodiment(ATTACHMENTS));
  const phys = deepFreeze({ ...PHYSICS_VARIANT });
  const a = projectEmbodiment(emb, phys);
  const b = projectEmbodiment(emb, phys);
  assert.deepEqual(a, b);
  assert.equal(a.schema, PROJECTION_SCHEMA);
  assert.ok(FALLBACK_TIERS.includes(a.tier));
  const walk = (v) => {
    if (typeof v === "number") assert.ok(Number.isSafeInteger(v), `non-integer ${v}`);
    else if (v && typeof v === "object") Object.values(v).forEach(walk);
  };
  walk(a);
});

test("four-tier fallback chain", () => {
  assert.equal(projectEmbodiment(boundEmbodiment()).tier, "bound_asset");
  assert.equal(projectEmbodiment(proceduralEmbodiment()).tier, "procedural_pack");
  const unusable = boundEmbodiment();
  unusable.carrier.asset_sha256 = "not-a-hash";
  unusable.carrier.layers = proceduralEmbodiment().carrier.layers;
  const f = projectEmbodiment(unusable);
  assert.deepEqual([f.tier, f.fallback_reason], ["procedural_pack", "bound_asset_unusable"]);
  const bare = proceduralEmbodiment();
  bare.carrier.layers = [];
  assert.equal(projectEmbodiment(bare).tier, "monogram");
  bare.carrier.seed_hex = null;
  bare.certificate.seed_hex = null;
  assert.equal(projectEmbodiment(bare).tier, "neutral_shell");
  assert.equal(projectEmbodiment({ fallback_tier: "monogram" }).tier, "neutral_shell");
  assert.equal(projectEmbodiment(null).tier, "neutral_shell");
});

test("empty attachment set restores the base hash", () => {
  const base = projectEmbodiment(proceduralEmbodiment(), { viewport_px: 128 });
  const dressed = projectEmbodiment(proceduralEmbodiment(ATTACHMENTS), { viewport_px: 128 });
  assert.notEqual(base.projection_hash, dressed.projection_hash);
  const cleared = proceduralEmbodiment(ATTACHMENTS);
  cleared.attachments = [];
  assert.equal(projectEmbodiment(cleared, { viewport_px: 128 }).projection_hash, base.projection_hash);
  assert.deepEqual(base.identity, dressed.identity);
});

test("physical state and events reject psychological, humanoid and unknown fields", () => {
  for (const field of FORBIDDEN_FIELDS) {
    assert.throws(() => validatePhysicalState({ [field]: 0 }), field);
    assert.throws(() => validatePhysicalEvent({ kind: "pointer_move", x: 0, y: 0, timestamp: 1, [field]: 1 }), field);
  }
  assert.throws(() => validatePhysicalState({ Mood: 1 }));
  assert.throws(() => validatePhysicalState({ unknown_key: 1 }));
  assert.throws(() => validatePhysicalState({ viewport_px: 128.5 }));
  assert.throws(() => validatePhysicalState({ theme: "sepia" }));
  assert.throws(() => validatePhysicalEvent({ kind: "pat_head", x: 0, y: 0, timestamp: 1 }));
  assert.throws(() => validatePhysicalEvent({ kind: "pointer_contact", x: 0, y: 0 }));
  assert.throws(() => validatePhysicalEvent({ kind: "pointer_contact", x: 0, y: 0, timestamp: 1, target_object_id: "<script>" }));
  assert.deepEqual([...PHYSICAL_EVENT_KINDS].sort(), [
    "pointer_contact",
    "pointer_drag",
    "pointer_dwell",
    "pointer_move",
    "pointer_release",
    "viewport_focus",
  ]);
});

test("layer data injection and forbidden keys fail closed", () => {
  const payloads = ["<script>alert(1)</script>", "javascript:alert(1)", 'x" onload="alert(1)', "< SCRIPT src=x>"];
  for (const p of payloads) {
    const emb = proceduralEmbodiment();
    emb.carrier.layers[0].data = { fill: p };
    assert.throws(() => projectEmbodiment(emb), p);
  }
  for (const key of ["onclick", "onLoad", "mood", "face", "script", "smile"]) {
    const emb = proceduralEmbodiment();
    emb.carrier.layers[0].data = { [key]: "1" };
    assert.throws(() => projectEmbodiment(emb), key);
  }
  assert.throws(() => projectEmbodiment(proceduralEmbodiment([attachment("x", { data: { nested: { emotion: "joy" } } })])));
  assert.throws(() => projectEmbodiment(proceduralEmbodiment([attachment("d"), attachment("d")])));
});

test("SVG preview is deterministic and clean across sizes and themes", () => {
  for (const viewport of [24, 34, 128, 256]) {
    for (const theme of ["light", "dark"]) {
      for (const emb of [proceduralEmbodiment(ATTACHMENTS), boundEmbodiment(ATTACHMENTS), { fallback_tier: "monogram", label: "&<" }, null]) {
        const frame = projectEmbodiment(emb, { viewport_px: viewport, theme });
        const svg = renderSvgPreview(frame);
        assert.equal(svg, renderSvgPreview(frame));
        assert.ok(svg.startsWith(`<svg xmlns="http://www.w3.org/2000/svg" width="${viewport}" height="${viewport}"`));
        const low = svg.toLowerCase();
        assert.ok(!low.includes("<script"));
        assert.ok(!low.includes("javascript:"));
        assert.ok(!/\son[a-z]+=/.test(low), "event attribute in SVG");
        assert.ok(svg.includes(frame.tokens.bg));
      }
    }
  }
  assert.ok(renderSvgPreview(projectEmbodiment({ fallback_tier: "monogram", label: "&<" })).includes("&amp;&lt;"));
  const golden = renderSvgPreview(projectEmbodiment(proceduralEmbodiment(ATTACHMENTS), { viewport_px: 128, theme: "light" }));
  assert.equal(sha256Hex(golden), GOLDEN.svg_procedural_att_128_light);
});

test("forbidden data keys are matched case-insensitively (ASCII)", () => {
  for (const key of ["MOOD", "Face", "OnClick", "sCrIpT"]) {
    const emb = proceduralEmbodiment();
    emb.carrier.layers[0].data = { [key]: 1 };
    assert.throws(() => projectEmbodiment(emb), key);
  }
});

test("hit test returns the topmost layer", () => {
  const frame = projectEmbodiment(proceduralEmbodiment(ATTACHMENTS), { viewport_px: 128 });
  assert.deepEqual(hitTestProjection(frame, 0.1, 0.75), { id: "star", object_id: "obj-a", source: "attachment" });
  assert.deepEqual(hitTestProjection(frame, -0.62, 0.12), { id: "leaf", object_id: "obj-b", source: "attachment" });
  assert.equal(hitTestProjection(frame, 0.0, 0.0).source, "carrier");
  assert.equal(hitTestProjection(frame, -1.0, -1.0), null);
  assert.throws(() => hitTestProjection(frame, 1.5, 0));
});

test("self-observation is structural and prose-free", () => {
  const obs = buildSelfObservation(proceduralEmbodiment(ATTACHMENTS), { viewport_px: 128 }, EVENTS);
  assert.equal(obs.schema, SELF_OBS_SCHEMA);
  assert.deepEqual([obs.pubkey_hex, obs.seed_hex, obs.carrier_digest], [PUB, SEED, CARRIER_HASH]);
  assert.deepEqual(obs.attachments.map((a) => a.object_id), ["obj-a", "obj-b", "obj-c"]);
  assert.equal(obs.recent_interactions[1].hit.object_id, "obj-a");
  const blob = canonicalJson(obs).toLowerCase();
  for (const word of FORBIDDEN_FIELDS) assert.ok(!blob.includes(`"${word}"`), word);
  const many = buildSelfObservation(null, null, Array.from({ length: 40 }, (_, i) => ({ ...EVENTS[0], timestamp: i })));
  assert.equal(many.recent_interactions.length, 16);
});

test("runtime source has no clock, randomness, trigonometry or imports", () => {
  const src = readFileSync(new URL("../runtime/embodiment_runtime.mjs", import.meta.url), "utf8");
  for (const token of ["Date.now", "new Date", "Math.random", "performance.now", "Math.sin", "Math.cos", "import "]) {
    assert.ok(!src.includes(token), token);
  }
});

test("tab/CR/LF only in layer data values; embedding elements and whitespace URIs rejected", () => {
  const svgOnly = (src) => {
    const emb = proceduralEmbodiment();
    emb.carrier.layers = [{ id: "hub", kind: "vector_svg", z: 0, data: { svg: src } }];
    return emb;
  };
  projectEmbodiment(svgOnly("<svg xmlns='http://www.w3.org/2000/svg'>\n\t<circle r='1'/>\r\n</svg>"));
  for (const ws of ["\t", "\n", "\r"]) {
    const emb = proceduralEmbodiment();
    emb.carrier.layers[0].id = `a${ws}b`;
    assert.throws(() => projectEmbodiment(emb));
    assert.throws(() => validatePhysicalEvent({ kind: "pointer_move", x: 0, y: 0, timestamp: 1, source_view: `v${ws}` }));
  }
  for (const tag of ["foreignObject", "FOREIGNOBJECT", "iframe", "object", "embed", "/script", " / script"]) {
    assert.throws(() => projectEmbodiment(svgOnly(`<svg><${tag}>x</svg>`)), tag);
  }
  const emb = proceduralEmbodiment();
  emb.carrier.layers = [{ id: "img", kind: "bitmap_ref", z: 0, data: { uri: "https://x.test/a\n.png" } }];
  assert.ok(!renderSvgPreview(projectEmbodiment(emb)).includes("<image"));
});
