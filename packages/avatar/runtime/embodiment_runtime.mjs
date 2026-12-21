// Ghost Bot v2 Milestone 2B: stateless cross-target projection, neutral physics, self-observation.
//
// Zero-dependency ES module (Node.js 20+ and browsers). Mirrors harness_avatar/projection.py bit
// for bit: every number is quantized once to an integer count of 1e-4 units with
// floor(x * 10000 + 0.5); everything after that is exact integer arithmetic (no trigonometry);
// the frame holds only integers, strings, booleans and null; projection_hash is SHA-256 of the
// sorted-key (code point order) compact UTF-8 JSON of the frame without the hash field.
// SHA-256 is implemented here so projection stays synchronous in both Node and browsers.

export const PROJECTION_SCHEMA = "embodiment-projection-v2";
export const SELF_OBS_SCHEMA = "embodiment-self-obs-v2";
export const FALLBACK_TIERS = Object.freeze(["bound_asset", "procedural_pack", "monogram", "neutral_shell"]);
export const PHYSICAL_EVENT_KINDS = Object.freeze([
  "pointer_contact",
  "pointer_move",
  "pointer_drag",
  "pointer_release",
  "pointer_dwell",
  "viewport_focus",
]);
export const FORBIDDEN_FIELDS = Object.freeze([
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
]);
export const PHYSICAL_STATE_KEYS = Object.freeze([
  "active",
  "activity_level",
  "phase_rad",
  "motion_dx",
  "motion_dy",
  "scale_pulse",
  "speaking_amplitude",
  "theme",
  "viewport_px",
]);
export const PHYSICAL_EVENT_KEYS = Object.freeze([
  "kind",
  "x",
  "y",
  "dx",
  "dy",
  "dwell_ms",
  "target_object_id",
  "timestamp",
  "source_view",
]);
export const THEME_TOKENS = Object.freeze({
  light: Object.freeze({
    accent: "#0969da",
    bg: "#ffffff",
    fg: "#1f2328",
    muted: "#656d76",
    shell: "#d0d7de",
    stroke: "#1f2328",
  }),
  dark: Object.freeze({
    accent: "#4493f8",
    bg: "#0d1117",
    fg: "#e6edf3",
    muted: "#8d96a0",
    shell: "#30363d",
    stroke: "#e6edf3",
  }),
});
export const Q = 10000;

const MONOGRAM_PALETTE = ["#cf222e", "#bf8700", "#1a7f37", "#0969da", "#8250df", "#bf3989"];
const SAFE_ASSET_MIMES = new Set(["image/png", "image/webp", "image/jpeg", "image/svg+xml"]);
const RECENT_INTERACTIONS_MAX = 16;
const FORBIDDEN = new Set(FORBIDDEN_FIELDS);
const NUM_LIMIT = 1e11;
const STR_LIMIT = 4096;
const DATA_STR_LIMIT = 1000000; // layer data strings (e.g. an inline svg asset); ids stay short
const ID_LIMIT = 128;
const HEX64 = /^[0-9a-f]{64}$/;
const COLOR = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/;
const PATH_D = /^[MmLlHhVvCcSsQqTtAaZz0-9eE.,+\- ]{1,65536}$/;
const INJECTION = new RegExp(
  "<[ \\t\\r\\n]*/?[ \\t\\r\\n]*(?:[Ss][Cc][Rr][Ii][Pp][Tt]|[Ff][Oo][Rr][Ee][Ii][Gg][Nn][Oo][Bb][Jj][Ee][Cc][Tt]|[Ii][Ff][Rr][Aa][Mm][Ee]|[Oo][Bb][Jj][Ee][Cc][Tt]|[Ee][Mm][Bb][Ee][Dd])" +
    "|[Jj][Aa][Vv][Aa][Ss][Cc][Rr][Ii][Pp][Tt][ \\t\\r\\n]*:" +
    "|[Vv][Bb][Ss][Cc][Rr][Ii][Pp][Tt][ \\t\\r\\n]*:" +
    "|[Dd][Aa][Tt][Aa][ \\t\\r\\n]*:[ \\t\\r\\n]*[Tt][Ee][Xx][Tt]/[Hh][Tt][Mm][Ll]" +
    "|(?<![A-Za-z0-9_])[Oo][Nn][A-Za-z]+[ \\t\\r\\n]*=",
);
const SAFE_URI = /^(?:https:\/\/[^ \t\r\n"'<>]+|data:image\/(?:png|webp|jpeg);base64,[A-Za-z0-9+/=]+|[A-Za-z0-9._\-/]+)$/;
const PATH_NUMBER = /-?(?:[0-9]+[.]?[0-9]*|[.][0-9]+)(?:[eE][-+]?[0-9]+)?/g;
// Unit vertices (radius 1, apex up, SVG y-down) for named regular polygons, precomputed and
// quantized once so neither runtime evaluates trigonometry.
const REGULAR = {
  triangle: [[0, -10000], [-8660, 5000], [8660, 5000]],
  pentagon: [[0, -10000], [-9511, -3090], [-5878, 8090], [5878, 8090], [9511, -3090]],
  hexagon: [[0, -10000], [-8660, -5000], [-8660, 5000], [0, 10000], [8660, 5000], [8660, -5000]],
  heptagon: [[0, -10000], [-7818, -6235], [-9749, 2225], [-4339, 9010], [4339, 9010], [9749, 2225], [7818, -6235]],
  octagon: [[0, -10000], [-7071, -7071], [-10000, 0], [-7071, 7071], [0, 10000], [7071, 7071], [10000, 0], [7071, -7071]],
};
const DEFAULT_HALF = { carrier: 8000, attachment: 2500 };

// ── numeric core ──────────────────────────────────────────────────────────────

function isNumber(v) {
  return typeof v === "number";
}

export function quantize(value) {
  if (!isNumber(value)) throw new Error(`expected a number, got ${value === null ? "null" : typeof value}`);
  if (!Number.isFinite(value) || Math.abs(value) > NUM_LIMIT) throw new Error("number must be finite and within +/-1e11");
  return Math.floor(value * 10000 + 0.5);
}

export function round4(value) {
  return quantize(value) / Q;
}

function floorDiv(a, b) {
  // exact floor division for safe integers, b > 0
  let q = Math.trunc(a / b);
  while (q * b > a) q -= 1;
  while ((q + 1) * b <= a) q += 1;
  return q;
}

function divHalfUp(n, d) {
  return floorDiv(2 * n + d, 2 * d);
}

function fmtQ(q) {
  const sign = q < 0 ? "-" : "";
  const a = q < 0 ? -q : q;
  const whole = floorDiv(a, Q);
  const frac = a - whole * Q;
  if (frac === 0) return `${sign}${whole}`;
  return `${sign}${whole}.${String(frac).padStart(4, "0")}`.replace(/0+$/, "");
}

// ── string helpers ────────────────────────────────────────────────────────────

function asciiLower(text) {
  let out = "";
  for (const ch of text) out += ch >= "A" && ch <= "Z" ? String.fromCharCode(ch.charCodeAt(0) + 32) : ch;
  return out;
}

function cpLength(text) {
  let n = 0;
  for (const _ of text) n += 1;
  return n;
}

function cmpCodePoints(a, b) {
  const ai = a[Symbol.iterator]();
  const bi = b[Symbol.iterator]();
  for (;;) {
    const x = ai.next();
    const y = bi.next();
    if (x.done && y.done) return 0;
    if (x.done) return -1;
    if (y.done) return 1;
    const cx = x.value.codePointAt(0);
    const cy = y.value.codePointAt(0);
    if (cx !== cy) return cx < cy ? -1 : 1;
  }
}

function isPlainObject(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

// ── validation helpers ────────────────────────────────────────────────────────

function checkStr(value, field, { limit = STR_LIMIT, allowEmpty = true, allowWhitespace = false } = {}) {
  if (typeof value !== "string") throw new Error(`${field}: expected a string`);
  if (cpLength(value) > limit) throw new Error(`${field}: longer than ${limit} chars`);
  if (!allowEmpty && value.length === 0) throw new Error(`${field}: must not be empty`);
  for (let i = 0; i < value.length; i += 1) {
    const c = value.charCodeAt(i);
    if (allowWhitespace && (c === 0x09 || c === 0x0a || c === 0x0d)) continue;
    if (c < 0x20 || c === 0x7f) throw new Error(`${field}: control characters or lone surrogates are not allowed`);
    if (c >= 0xd800 && c <= 0xdbff) {
      const n = value.charCodeAt(i + 1);
      if (!(n >= 0xdc00 && n <= 0xdfff)) throw new Error(`${field}: control characters or lone surrogates are not allowed`);
      i += 1;
    } else if (c >= 0xdc00 && c <= 0xdfff) {
      throw new Error(`${field}: control characters or lone surrogates are not allowed`);
    }
  }
  if (INJECTION.test(value)) throw new Error(`${field}: script or event-handler content is not allowed`);
  return value;
}

function checkKey(key, where) {
  checkStr(key, `${where} key`, { limit: ID_LIMIT, allowEmpty: false });
  const low = asciiLower(key);
  if (FORBIDDEN.has(low)) throw new Error(`${where}: forbidden field '${key}'`);
  if (low.startsWith("on")) throw new Error(`${where}: event-handler style key '${key}' is not allowed`);
  return key;
}

function sanitizeData(value, where, depth = 0) {
  if (depth > 8) throw new Error(`${where}: nesting too deep`);
  if (value === null || typeof value === "boolean") return value;
  if (isNumber(value)) return quantize(value);
  if (typeof value === "string") return checkStr(value, where, { limit: DATA_STR_LIMIT, allowWhitespace: true });
  if (Array.isArray(value)) {
    if (value.length > 256) throw new Error(`${where}: too many items`);
    return value.map((v) => sanitizeData(v, `${where}[]`, depth + 1));
  }
  if (isPlainObject(value)) {
    const out = {};
    for (const [k, v] of Object.entries(value)) out[checkKey(k, where)] = sanitizeData(v, `${where}.${k}`, depth + 1);
    return out;
  }
  throw new Error(`${where}: unsupported value type ${typeof value}`);
}

function num(raw, key, dflt, lo, hi, where) {
  const value = Object.prototype.hasOwnProperty.call(raw, key) ? raw[key] : dflt;
  if (!isNumber(value)) throw new Error(`${where}.${key}: expected a number`);
  if (!Number.isFinite(value)) throw new Error(`${where}.${key}: must be finite`);
  if ((lo !== null && value < lo) || (hi !== null && value > hi)) throw new Error(`${where}.${key}: out of range [${lo}, ${hi}]`);
  return quantize(value);
}

function rejectUnknown(raw, allowed, where) {
  const allowedSet = new Set(allowed);
  for (const key of Object.keys(raw)) {
    if (FORBIDDEN.has(asciiLower(key))) throw new Error(`${where}: forbidden field '${key}'`);
    if (!allowedSet.has(key)) throw new Error(`${where}: unknown field '${key}'`);
  }
}

function get(raw, key, dflt) {
  return Object.prototype.hasOwnProperty.call(raw, key) ? raw[key] : dflt;
}

// ── neutral physical state ────────────────────────────────────────────────────

export function validatePhysicalState(raw) {
  if (raw === null || raw === undefined) raw = {};
  if (!isPlainObject(raw)) throw new Error("physical_state: expected a mapping");
  const where = "physical_state";
  rejectUnknown(raw, PHYSICAL_STATE_KEYS, where);
  const active = get(raw, "active", false);
  if (typeof active !== "boolean") throw new Error(`${where}.active: expected a bool`);
  const theme = get(raw, "theme", "light");
  if (theme !== "light" && theme !== "dark") throw new Error(`${where}.theme: must be 'light' or 'dark'`);
  const viewport = get(raw, "viewport_px", 128);
  if (!Number.isInteger(viewport) || viewport < 16 || viewport > 2048) {
    throw new Error(`${where}.viewport_px: expected an int in [16, 2048]`);
  }
  const q = {
    activity_level: num(raw, "activity_level", 0.0, 0.0, 1.0, where),
    phase_rad: num(raw, "phase_rad", 0.0, -NUM_LIMIT, NUM_LIMIT, where),
    motion_dx: num(raw, "motion_dx", 0.0, -1.0, 1.0, where),
    motion_dy: num(raw, "motion_dy", 0.0, -1.0, 1.0, where),
    scale_pulse: num(raw, "scale_pulse", 1.0, 0.5, 1.5, where),
    speaking_amplitude: num(raw, "speaking_amplitude", 0.0, 0.0, 1.0, where),
  };
  const out = { active, theme, viewport_px: viewport };
  for (const [k, v] of Object.entries(q)) out[k] = v / Q;
  return Object.freeze(out);
}

function physicalQuantized(p) {
  return {
    active: p.active,
    activity_level: quantize(p.activity_level),
    motion_dx: quantize(p.motion_dx),
    motion_dy: quantize(p.motion_dy),
    phase_rad: quantize(p.phase_rad),
    scale_pulse: quantize(p.scale_pulse),
    speaking_amplitude: quantize(p.speaking_amplitude),
    theme: p.theme,
    viewport_px: p.viewport_px,
  };
}

// ── neutral physical events ───────────────────────────────────────────────────

export function validatePhysicalEvent(raw) {
  if (!isPlainObject(raw)) throw new Error("physical_event: expected a mapping");
  const where = "physical_event";
  rejectUnknown(raw, PHYSICAL_EVENT_KEYS, where);
  const kind = get(raw, "kind", undefined);
  if (!PHYSICAL_EVENT_KINDS.includes(kind)) throw new Error(`${where}.kind: must be one of ${PHYSICAL_EVENT_KINDS.join(", ")}`);
  for (const required of ["x", "y", "timestamp"]) {
    if (!Object.prototype.hasOwnProperty.call(raw, required)) throw new Error(`${where}.${required}: required`);
  }
  const target = get(raw, "target_object_id", null);
  if (target !== null) checkStr(target, `${where}.target_object_id`, { limit: ID_LIMIT, allowEmpty: false });
  const sourceView = checkStr(get(raw, "source_view", ""), `${where}.source_view`, { limit: 64 });
  const q = {
    x: num(raw, "x", 0.0, -1.0, 1.0, where),
    y: num(raw, "y", 0.0, -1.0, 1.0, where),
    dx: num(raw, "dx", 0.0, -2.0, 2.0, where),
    dy: num(raw, "dy", 0.0, -2.0, 2.0, where),
    dwell_ms: num(raw, "dwell_ms", 0, 0.0, NUM_LIMIT, where),
    timestamp: num(raw, "timestamp", 0.0, 0.0, NUM_LIMIT, where),
  };
  const out = { kind };
  for (const [k, v] of Object.entries(q)) out[k] = v / Q;
  out.target_object_id = target;
  out.source_view = sourceView;
  return out;
}

function eventQuantized(e) {
  return {
    dwell_ms: quantize(e.dwell_ms),
    dx: quantize(e.dx),
    dy: quantize(e.dy),
    kind: e.kind,
    source_view: e.source_view,
    target_object_id: e.target_object_id,
    timestamp: quantize(e.timestamp),
    x: quantize(e.x),
    y: quantize(e.y),
  };
}

// ── embodiment input ──────────────────────────────────────────────────────────

function hex64OrNull(v) {
  return typeof v === "string" && HEX64.test(v) ? v : null;
}

function optStr(v, field, limit = STR_LIMIT) {
  if (v === null || v === undefined) return null;
  return checkStr(v, field, { limit });
}

function normLayer(raw, where) {
  if (!isPlainObject(raw)) throw new Error(`${where}: expected a mapping`);
  rejectUnknown(raw, ["id", "kind", "z", "data"], where);
  const id = checkStr(get(raw, "id", undefined), `${where}.id`, { limit: ID_LIMIT, allowEmpty: false });
  const kind = checkStr(get(raw, "kind", undefined), `${where}.kind`, { limit: ID_LIMIT, allowEmpty: false });
  const data = get(raw, "data", {});
  if (!isPlainObject(data)) throw new Error(`${where}.data: expected a mapping`);
  return { id, kind, z: num(raw, "z", 0.0, -NUM_LIMIT, NUM_LIMIT, where), data: sanitizeData(data, `${where}.data`) };
}

function normRefPoints(raw) {
  if (raw === null || raw === undefined) return {};
  if (!isPlainObject(raw)) throw new Error("carrier.ref_points: expected a mapping");
  const out = {};
  for (const [name, point] of Object.entries(raw)) {
    checkKey(name, "carrier.ref_points");
    const where = `carrier.ref_points.${name}`;
    if (!isPlainObject(point)) throw new Error(`${where}: expected a mapping`);
    rejectUnknown(point, ["name", "x", "y", "z"], where);
    out[name] = {
      x: num(point, "x", 0.0, -1.0, 1.0, where),
      y: num(point, "y", 0.0, -1.0, 1.0, where),
      z: num(point, "z", 0.0, -NUM_LIMIT, NUM_LIMIT, where),
    };
  }
  return out;
}

function normAttachment(raw, index) {
  const where = `attachments[${index}]`;
  if (!isPlainObject(raw)) throw new Error(`${where}: expected a mapping`);
  rejectUnknown(raw, ["object_id", "visual_hash", "kind", "layer", "transform", "owner", "version"], where);
  const transform = get(raw, "transform", null) || {};
  if (!isPlainObject(transform)) throw new Error(`${where}.transform: expected a mapping`);
  const tw = `${where}.transform`;
  rejectUnknown(transform, ["x", "y", "z", "scale", "rotation_deg", "ref_point"], tw);
  const scale = get(transform, "scale", 1.0);
  if (!isNumber(scale) || !(scale > 0.0 && scale <= 4.0)) throw new Error(`${tw}.scale: expected a number in (0, 4]`);
  const refPoint = get(transform, "ref_point", null);
  if (refPoint !== null) checkStr(refPoint, `${tw}.ref_point`, { limit: ID_LIMIT });
  const version = get(raw, "version", 0);
  if (!Number.isInteger(version) || version < 0) throw new Error(`${where}.version: expected a non-negative int`);
  return {
    object_id: checkStr(get(raw, "object_id", undefined), `${where}.object_id`, { limit: ID_LIMIT, allowEmpty: false }),
    visual_hash: checkStr(get(raw, "visual_hash", ""), `${where}.visual_hash`, { limit: ID_LIMIT }),
    kind: checkStr(get(raw, "kind", ""), `${where}.kind`, { limit: ID_LIMIT }),
    owner: checkStr(get(raw, "owner", ""), `${where}.owner`, { limit: ID_LIMIT }),
    version,
    layer: normLayer(get(raw, "layer", undefined), `${where}.layer`),
    transform: {
      x: num(transform, "x", 0.0, -4.0, 4.0, tw),
      y: num(transform, "y", 0.0, -4.0, 4.0, tw),
      z: num(transform, "z", 1.0, -NUM_LIMIT, NUM_LIMIT, tw),
      scale: quantize(scale),
      rotation_deg: num(transform, "rotation_deg", 0.0, -36000.0, 36000.0, tw),
      ref_point: refPoint,
    },
  };
}

function asMapping(obj) {
  if (obj === null || obj === undefined) return null;
  if (isPlainObject(obj) && typeof obj.toDict !== "function") return obj;
  if (typeof obj.toDict === "function") return obj.toDict();
  if (typeof obj.to_dict === "function") return obj.to_dict();
  throw new Error("expected a mapping or an object with toDict()");
}

function normalizeEmbodiment(embodiment) {
  const raw = asMapping(embodiment);
  const norm = {
    tier: "neutral_shell",
    fallback_reason: null,
    pubkey_hex: null,
    seed_hex: null,
    carrier_kind: null,
    carrier_hash: null,
    pack_id: null,
    asset: null,
    carrier_layers: [],
    ref_points: {},
    attachments: [],
    label: null,
  };
  if (raw === null) {
    norm.fallback_reason = "no_embodiment";
    return norm;
  }
  if (!isPlainObject(raw)) throw new Error("embodiment: expected a mapping");
  for (const key of Object.keys(raw)) {
    if (FORBIDDEN.has(asciiLower(key))) throw new Error(`embodiment: forbidden field '${key}'`);
  }
  if (!Object.prototype.hasOwnProperty.call(raw, "carrier")) {
    rejectUnknown(raw, ["fallback_tier", "label", "seed_hex"], "embodiment");
    const tier = get(raw, "fallback_tier", "neutral_shell");
    if (tier !== "monogram" && tier !== "neutral_shell") {
      throw new Error("embodiment.fallback_tier: must be 'monogram' or 'neutral_shell'");
    }
    const label = optStr(get(raw, "label", null), "embodiment.label", 64);
    const seed = hex64OrNull(get(raw, "seed_hex", null));
    norm.seed_hex = seed;
    if (tier === "monogram" && (label || seed)) {
      norm.tier = "monogram";
      norm.label = label;
    } else {
      norm.fallback_reason = tier === "neutral_shell" ? "explicit_neutral_shell" : "monogram_without_label";
    }
    return norm;
  }
  rejectUnknown(raw, ["schema", "certificate", "carrier", "attachments"], "embodiment");
  const cert = get(raw, "certificate", null) || {};
  const carrier = get(raw, "carrier", null) || {};
  if (!isPlainObject(cert) || !isPlainObject(carrier)) throw new Error("embodiment: certificate and carrier must be mappings");
  for (const key of [...Object.keys(cert), ...Object.keys(carrier)]) {
    if (FORBIDDEN.has(asciiLower(key))) throw new Error(`embodiment: forbidden field '${key}'`);
  }
  norm.pubkey_hex = hex64OrNull(cert.pubkey_hex);
  norm.seed_hex = hex64OrNull(carrier.seed_hex) || hex64OrNull(cert.seed_hex);
  norm.carrier_kind = optStr(get(carrier, "carrier_kind", null), "carrier.carrier_kind", ID_LIMIT);
  norm.carrier_hash = hex64OrNull(carrier.carrier_hash) || hex64OrNull(cert.carrier_hash);
  norm.pack_id = optStr(get(carrier, "pack_id", null), "carrier.pack_id", ID_LIMIT);
  const layersRaw = get(carrier, "layers", null) || [];
  if (!Array.isArray(layersRaw)) throw new Error("carrier.layers: expected a list");
  norm.carrier_layers = layersRaw.map((layer, i) => normLayer(layer, `carrier.layers[${i}]`));
  norm.ref_points = normRefPoints(get(carrier, "ref_points", null));
  const attsRaw = get(raw, "attachments", null) || [];
  if (!Array.isArray(attsRaw)) throw new Error("embodiment.attachments: expected a list");
  const atts = attsRaw.map((a, i) => normAttachment(a, i));
  const seen = new Set();
  for (const a of atts) {
    if (seen.has(a.object_id)) throw new Error(`attachments: duplicate object_id '${a.object_id}'`);
    seen.add(a.object_id);
  }
  norm.attachments = atts;

  const assetUri = optStr(get(carrier, "asset_uri", null), "carrier.asset_uri") || "";
  const assetSha = hex64OrNull(carrier.asset_sha256);
  const assetMime = get(carrier, "asset_mime", null);
  const reasons = [];
  if (norm.carrier_kind === "bound_asset") {
    // The asset is bound by hash; a uri is optional (rendering falls back to a shell box).
    if (assetSha && typeof assetMime === "string" && SAFE_ASSET_MIMES.has(assetMime)) {
      norm.tier = "bound_asset";
      const safeUri = assetUri && SAFE_URI.test(assetUri) ? assetUri : "";
      norm.asset = { mime: assetMime, sha256: assetSha, uri: safeUri };
      return norm;
    }
    reasons.push("bound_asset_unusable");
  }
  if (norm.carrier_layers.length) {
    norm.tier = "procedural_pack";
  } else if (norm.seed_hex) {
    norm.tier = "monogram";
    reasons.push("no_carrier_layers");
  } else {
    norm.tier = "neutral_shell";
    reasons.push("no_carrier_layers_or_seed");
  }
  norm.fallback_reason = reasons.length ? reasons.join(",") : null;
  return norm;
}

// ── projection ────────────────────────────────────────────────────────────────

function qint(v) {
  return Number.isInteger(v) ? v : null;
}

function points(value) {
  // [[x, y], ...] of quantized ints, or [] when the shape does not match
  if (!Array.isArray(value) || value.length === 0) return [];
  const out = [];
  for (const item of value) {
    if (!(Array.isArray(item) && item.length === 2 && qint(item[0]) !== null && qint(item[1]) !== null)) return [];
    out.push([item[0], item[1]]);
  }
  return out;
}

function radiusOf(data) {
  const r = qint(data.r);
  return r !== null ? r : qint(data.radius);
}

const B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

function base64Utf8(text) {
  const bytes = new TextEncoder().encode(text);
  let out = "";
  for (let i = 0; i < bytes.length; i += 3) {
    const n = (bytes[i] << 16) | ((bytes[i + 1] || 0) << 8) | (bytes[i + 2] || 0);
    out += B64[(n >> 18) & 63] + B64[(n >> 12) & 63];
    out += i + 1 < bytes.length ? B64[(n >> 6) & 63] : "=";
    out += i + 2 < bytes.length ? B64[n & 63] : "=";
  }
  return out;
}

function halfBox(kind, data, source) {
  // Axis-aligned half extents [hx, hy] before scaling; rotation is not applied to the box.
  const r = radiusOf(data);
  if (r !== null) return [Math.abs(r), Math.abs(r)];
  const w = qint(data.w);
  const h = qint(data.h);
  if (w !== null || h !== null) return [floorDiv(Math.abs(w || 0), 2), floorDiv(Math.abs(h || 0), 2)];
  const rx = qint(data.rx);
  const ry = qint(data.ry);
  if (rx !== null || ry !== null) return [Math.abs(rx || 0), Math.abs(ry || 0)];
  const bounds = data.bounds;
  if (Array.isArray(bounds) && bounds.length === 4 && bounds.every((b) => qint(b) !== null)) {
    return [Math.max(Math.abs(bounds[0]), Math.abs(bounds[2])), Math.max(Math.abs(bounds[1]), Math.abs(bounds[3]))];
  }
  const pts = points(data.points);
  if (pts.length) return [Math.max(...pts.map((p) => Math.abs(p[0]))), Math.max(...pts.map((p) => Math.abs(p[1])))];
  const span = qint(data.span);
  if (span !== null) return [Math.abs(span), Math.abs(span)];
  if (kind === "bitmap_ref") return [Q, Q]; // drawn over the full [-1, 1] box
  if (kind === "vector_svg") {
    // Bounding square over every coordinate in the path data, about the layer origin.
    const items = Array.isArray(data.paths) ? data.paths : [data];
    let best = null;
    for (const item of items) {
      const d = isPlainObject(item) ? item.d : undefined;
      if (typeof d === "string" && PATH_D.test(d)) {
        for (const token of d.match(PATH_NUMBER) || []) {
          const v = Math.abs(quantize(Number(token)));
          best = best === null || v > best ? v : best;
        }
      }
    }
    if (best !== null) return [best, best];
  }
  const half = DEFAULT_HALF[source];
  return [half, half];
}

function baseLayers(norm) {
  const tier = norm.tier;
  if (tier === "bound_asset") {
    // A 2A bound carrier already declares its asset layer; synthesize one only when absent.
    if (norm.carrier_layers.length) return norm.carrier_layers.map((l) => ({ ...l }));
    return [{ id: "carrier:asset", kind: "bitmap_ref", z: 0, data: { ...norm.asset } }];
  }
  if (tier === "procedural_pack") return norm.carrier_layers.map((l) => ({ ...l }));
  if (tier === "monogram") {
    const seed = norm.seed_hex;
    let label = norm.label ? norm.label : seed ? seed.slice(0, 2) : "";
    label = Array.from(label).slice(0, 2).join("");
    const colorIndex = seed ? parseInt(seed.slice(0, 2), 16) % MONOGRAM_PALETTE.length : 0;
    return [{ id: "carrier:monogram", kind: "monogram", z: 0, data: { fill: MONOGRAM_PALETTE[colorIndex], label, r: 8000 } }];
  }
  return [{ id: "carrier:neutral_shell", kind: "primitive", z: 0, data: { fill: "token:shell", r: 8000, shape: "circle" } }];
}

function frameWithoutHash(norm, phys) {
  const pq = physicalQuantized(phys);
  const viewport = phys.viewport_px;
  const pulse = pq.scale_pulse;
  const offsetX = divHalfUp(pq.motion_dx * 500, Q);
  const offsetY = divHalfUp(pq.motion_dy * 500, Q);
  const unit = viewport * 5000;

  const entries = [];
  for (const layer of baseLayers(norm)) {
    entries.push({
      source: "carrier",
      source_rank: 0,
      id: layer.id,
      object_id: null,
      kind: layer.kind,
      z: layer.z,
      x: 0,
      y: 0,
      scale: Q,
      rotation: 0,
      data: layer.data,
    });
  }
  for (const att of norm.attachments) {
    const t = att.transform;
    const ref = t.ref_point ? norm.ref_points[t.ref_point] : undefined;
    const [rx, ry, rz] = ref ? [ref.x, ref.y, ref.z] : [0, 0, 0];
    entries.push({
      source: "attachment",
      source_rank: 1,
      id: att.layer.id,
      object_id: att.object_id,
      kind: att.layer.kind,
      z: rz + t.z + att.layer.z,
      x: rx + t.x,
      y: ry + t.y,
      scale: t.scale,
      rotation: t.rotation_deg,
      data: att.layer.data,
    });
  }
  entries.sort(
    (a, b) =>
      a.z - b.z ||
      a.source_rank - b.source_rank ||
      cmpCodePoints(a.id, b.id) ||
      cmpCodePoints(a.object_id || "", b.object_id || ""),
  );

  const layers = entries.map((e) => {
    const x = divHalfUp(e.x * pulse, Q) + offsetX;
    const y = divHalfUp(e.y * pulse, Q) + offsetY;
    const effScale = divHalfUp(e.scale * pulse, Q);
    const [bx, by] = halfBox(e.kind, e.data, e.source);
    const halfW = divHalfUp(bx * effScale, Q);
    const halfH = divHalfUp(by * effScale, Q);
    return {
      data: e.data,
      half_h: halfH,
      half_w: halfW,
      id: e.id,
      kind: e.kind,
      object_id: e.object_id,
      px: divHalfUp((x + Q) * viewport, 2),
      py: divHalfUp((Q - y) * viewport, 2),
      rotation: e.rotation,
      scale: effScale,
      source: e.source,
      source_rank: e.source_rank,
      unit_scale: divHalfUp(unit * effScale, Q),
      visible: Math.max(halfW, halfH) * viewport >= Q,
      x,
      y,
      z: e.z,
    };
  });
  return {
    fallback_reason: norm.fallback_reason,
    identity: {
      carrier_hash: norm.carrier_hash,
      carrier_kind: norm.carrier_kind,
      pack_id: norm.pack_id,
      pubkey_hex: norm.pubkey_hex,
      seed_hex: norm.seed_hex,
    },
    layers,
    physical: pq,
    schema: PROJECTION_SCHEMA,
    theme: phys.theme,
    tier: norm.tier,
    tokens: { ...THEME_TOKENS[phys.theme] },
    transform: { offset_x: offsetX, offset_y: offsetY, pulse, unit },
    viewport_px: viewport,
  };
}

export function canonicalJson(value) {
  if (value === null) return "null";
  if (typeof value === "boolean") return value ? "true" : "false";
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) throw new Error("canonical JSON holds only safe integers");
    return String(value);
  }
  if (typeof value === "string") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (isPlainObject(value)) {
    const keys = Object.keys(value).sort(cmpCodePoints);
    return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJson(value[k])}`).join(",")}}`;
  }
  throw new Error(`canonical JSON: unsupported value ${typeof value}`);
}

// ── SHA-256 (FIPS 180-4), synchronous, over UTF-8 ─────────────────────────────

const K256 = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98, 0x12835b01,
  0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc,
  0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147,
  0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116, 0x1e376c08,
  0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
  0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

export function sha256Hex(text) {
  const msg = new TextEncoder().encode(text);
  const bitLen = msg.length * 8;
  const total = (((msg.length + 9 + 63) >> 6) << 6);
  const buf = new Uint8Array(total);
  buf.set(msg);
  buf[msg.length] = 0x80;
  const view = new DataView(buf.buffer);
  view.setUint32(total - 8, Math.floor(bitLen / 0x100000000), false);
  view.setUint32(total - 4, bitLen >>> 0, false);
  const h = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
  const w = new Uint32Array(64);
  const rotr = (x, n) => (x >>> n) | (x << (32 - n));
  for (let off = 0; off < total; off += 64) {
    for (let i = 0; i < 16; i += 1) w[i] = view.getUint32(off + i * 4, false);
    for (let i = 16; i < 64; i += 1) {
      const s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3);
      const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, hh] = h;
    for (let i = 0; i < 64; i += 1) {
      const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const t1 = (hh + S1 + ch + K256[i] + w[i]) >>> 0;
      const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const mj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (S0 + mj) >>> 0;
      hh = g;
      g = f;
      f = e;
      e = (d + t1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (t1 + t2) >>> 0;
    }
    h[0] = (h[0] + a) >>> 0;
    h[1] = (h[1] + b) >>> 0;
    h[2] = (h[2] + c) >>> 0;
    h[3] = (h[3] + d) >>> 0;
    h[4] = (h[4] + e) >>> 0;
    h[5] = (h[5] + f) >>> 0;
    h[6] = (h[6] + g) >>> 0;
    h[7] = (h[7] + hh) >>> 0;
  }
  return Array.from(h, (x) => x.toString(16).padStart(8, "0")).join("");
}

function hashFrame(frame) {
  const body = {};
  for (const [k, v] of Object.entries(frame)) if (k !== "projection_hash") body[k] = v;
  return sha256Hex(canonicalJson(body));
}

export function projectEmbodiment(embodiment, physicalState = null) {
  const norm = normalizeEmbodiment(embodiment);
  const phys = validatePhysicalState(physicalState);
  const frame = frameWithoutHash(norm, phys);
  frame.projection_hash = hashFrame(frame);
  return frame;
}

// ── SVG preview ───────────────────────────────────────────────────────────────

function xml(text) {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function color(value, tokens, dflt) {
  if (typeof value === "string") {
    if (value.startsWith("token:") && Object.prototype.hasOwnProperty.call(tokens, value.slice(6))) return tokens[value.slice(6)];
    if (COLOR.test(value)) return asciiLower(value);
    if (value === "none") return "none";
  }
  return tokens[dflt];
}

function qAttr(data, key, dflt) {
  const v = qint(data[key]);
  return fmtQ(v === null ? dflt : v);
}

function layerSvg(layer, tokens) {
  const data = layer.data;
  const kind = layer.kind;
  const fill = color(data.fill, tokens, layer.source === "attachment" ? "accent" : "fg");
  const stroke = Object.prototype.hasOwnProperty.call(data, "stroke") ? color(data.stroke, tokens, "stroke") : "none";
  const strokeAttr = stroke !== "none" ? ` stroke="${stroke}" stroke-width="1" vector-effect="non-scaling-stroke"` : "";
  if (kind === "primitive") {
    const shape = Object.prototype.hasOwnProperty.call(data, "shape") ? data.shape : "circle";
    if (shape === "rect") {
      let w = qint(data.w);
      let h = qint(data.h);
      w = w === null ? 5000 : Math.abs(w);
      h = h === null ? 5000 : Math.abs(h);
      return (
        `<rect x="${fmtQ(-floorDiv(w, 2))}" y="${fmtQ(-floorDiv(h, 2))}" width="${fmtQ(w)}" height="${fmtQ(h)}" ` +
        `fill="${fill}"${strokeAttr}/>`
      );
    }
    if (shape === "ellipse") return `<ellipse rx="${qAttr(data, "rx", 5000)}" ry="${qAttr(data, "ry", 3000)}" fill="${fill}"${strokeAttr}/>`;
    if (shape === "polygon") {
      const pts = points(data.points);
      if (pts.length) {
        const coords = pts.map(([px, py]) => `${fmtQ(px)},${fmtQ(py)}`).join(" ");
        return `<polygon points="${coords}" fill="${fill}"${strokeAttr}/>`;
      }
    }
    let radius = radiusOf(data);
    radius = radius === null ? 2500 : Math.abs(radius);
    if (typeof shape === "string" && Object.prototype.hasOwnProperty.call(REGULAR, shape)) {
      const coords = REGULAR[shape].map(([ux, uy]) => `${fmtQ(divHalfUp(ux * radius, Q))},${fmtQ(divHalfUp(uy * radius, Q))}`).join(" ");
      return `<polygon points="${coords}" fill="${fill}"${strokeAttr}/>`;
    }
    const line = color(data.stroke, tokens, "stroke");
    const lineAttr = ` stroke="${line}" stroke-width="1" vector-effect="non-scaling-stroke"`;
    if (shape === "ring") return `<circle r="${fmtQ(radius)}" fill="none"${lineAttr}/>`;
    if (shape === "crosshair") {
      let s = qint(data.span);
      s = s === null ? 5000 : Math.abs(s);
      const d = `M ${fmtQ(-s)} 0 L ${fmtQ(s)} 0 M 0 ${fmtQ(-s)} L 0 ${fmtQ(s)}`;
      return `<path d="${d}" fill="none"${lineAttr}/>`;
    }
    return `<circle r="${fmtQ(radius)}" fill="${fill}"${strokeAttr}/>`;
  }
  if (kind === "vector_svg") {
    const items = Array.isArray(data.paths) ? data.paths : [data];
    const out = [];
    for (const item of items) {
      if (!isPlainObject(item)) continue;
      const d = item.d;
      if (typeof d === "string" && PATH_D.test(d)) {
        const pf = color(item.fill, tokens, "fg");
        const ps = Object.prototype.hasOwnProperty.call(item, "stroke") ? color(item.stroke, tokens, "stroke") : "none";
        const sa = ps !== "none" ? ` stroke="${ps}" stroke-width="1" vector-effect="non-scaling-stroke"` : "";
        out.push(`<path d="${xml(d)}" fill="${pf}"${sa}/>`);
      }
    }
    if (out.length) return out.join("");
    const uri = data.uri;
    if (typeof uri === "string" && SAFE_URI.test(uri)) {
      return `<image href="${xml(uri)}" x="-1" y="-1" width="2" height="2" preserveAspectRatio="xMidYMid meet"/>`;
    }
    const svgSrc = data.svg;
    if (typeof svgSrc === "string" && svgSrc) {
      // never inlined as markup: referenced as an image (script-disabled context), base64 of UTF-8
      return `<image href="data:image/svg+xml;base64,${base64Utf8(svgSrc)}" x="-1" y="-1" width="2" height="2" preserveAspectRatio="xMidYMid meet"/>`;
    }
    return `<rect x="-0.25" y="-0.25" width="0.5" height="0.5" fill="${tokens.shell}"/>`;
  }
  if (kind === "bitmap_ref") {
    const uri = data.uri;
    if (typeof uri === "string" && SAFE_URI.test(uri)) {
      return `<image href="${xml(uri)}" x="-1" y="-1" width="2" height="2" preserveAspectRatio="xMidYMid meet"/>`;
    }
    return `<rect x="-0.8" y="-0.8" width="1.6" height="1.6" fill="${tokens.shell}"/>`;
  }
  if (kind === "monogram") {
    const key = ["label", "glyph", "text"].find((k) => typeof data[k] === "string");
    const label = key ? data[key] : "";
    const radius = radiusOf(data);
    const tint = color(
      Object.prototype.hasOwnProperty.call(data, "fill") ? data.fill : data.color,
      tokens,
      layer.source === "attachment" ? "accent" : "fg",
    );
    const disc = radius !== null ? `<circle r="${fmtQ(Math.abs(radius))}" fill="${tint}"/>` : "";
    let text = "";
    if (label) {
      const textFill = disc ? tokens.bg : tint;
      text =
        `<text x="0" y="0" text-anchor="middle" dominant-baseline="central" font-family="system-ui, sans-serif" ` +
        `font-size="0.8" font-weight="600" fill="${textFill}">${xml(label)}</text>`;
    }
    return disc + text;
  }
  return `<rect x="-0.25" y="-0.25" width="0.5" height="0.5" fill="${tokens.shell}"/>`;
}

export function renderSvgPreview(projectedFrame) {
  const v = projectedFrame.viewport_px;
  const tokens = projectedFrame.tokens;
  const parts = [
    `<svg xmlns="http://www.w3.org/2000/svg" width="${v}" height="${v}" viewBox="0 0 ${v} ${v}" ` +
      `data-projection="${projectedFrame.projection_hash}">`,
    `<rect width="${v}" height="${v}" fill="${tokens.bg}"/>`,
  ];
  for (const layer of projectedFrame.layers) {
    if (!layer.visible) continue;
    let transform = `translate(${fmtQ(layer.px)} ${fmtQ(layer.py)})`;
    if (layer.rotation) transform += ` rotate(${fmtQ(layer.rotation)})`;
    transform += ` scale(${fmtQ(layer.unit_scale)})`;
    parts.push(`<g transform="${transform}">${layerSvg(layer, tokens)}</g>`);
  }
  parts.push("</svg>");
  return parts.join("");
}

// ── hit test and self-observation ─────────────────────────────────────────────

export function hitTestProjection(projectedFrame, x, y) {
  if (!isNumber(x) || !isNumber(y) || !(x >= -1.0 && x <= 1.0 && y >= -1.0 && y <= 1.0)) {
    throw new Error("hit test point must be numbers in [-1, 1]");
  }
  const xq = quantize(x);
  const yq = quantize(y);
  const layers = projectedFrame.layers;
  for (let i = layers.length - 1; i >= 0; i -= 1) {
    const layer = layers[i];
    if (!layer.visible) continue;
    if (Math.abs(xq - layer.x) <= layer.half_w && Math.abs(yq - layer.y) <= layer.half_h) {
      return { id: layer.id, object_id: layer.object_id, source: layer.source };
    }
  }
  return null;
}

export function buildSelfObservation(embodiment, physicalState = null, recentEvents = []) {
  const norm = normalizeEmbodiment(embodiment);
  const phys = validatePhysicalState(physicalState);
  const frame = frameWithoutHash(norm, phys);
  frame.projection_hash = hashFrame(frame);
  const events = Array.from(recentEvents, validatePhysicalEvent).slice(-RECENT_INTERACTIONS_MAX);
  const interactions = events.map((ev) => {
    const item = eventQuantized(ev);
    item.hit = hitTestProjection(frame, ev.x, ev.y);
    return item;
  });
  const attachments = [...norm.attachments]
    .sort((a, b) => cmpCodePoints(a.object_id, b.object_id))
    .map((a) => ({
      kind: a.kind,
      object_id: a.object_id,
      owner: a.owner,
      transform: { ...a.transform },
      version: a.version,
      visual_hash: a.visual_hash,
    }));
  const refPoints = {};
  for (const [k, v] of Object.entries(norm.ref_points)) refPoints[k] = { ...v };
  return {
    attachments,
    carrier_digest: norm.carrier_hash,
    carrier_kind: norm.carrier_kind,
    pack_id: norm.pack_id,
    physical_state: physicalQuantized(phys),
    projection_hash: frame.projection_hash,
    pubkey_hex: norm.pubkey_hex,
    recent_interactions: interactions,
    ref_points: refPoints,
    schema: SELF_OBS_SCHEMA,
    seed_hex: norm.seed_hex,
    tier: norm.tier,
  };
}
