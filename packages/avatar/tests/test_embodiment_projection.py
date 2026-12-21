"""Milestone 2B: cross-target pure projection, neutral physics and self-observation.

Python <-> Node parity is checked by running ``runtime/embodiment_runtime.mjs`` in a node
subprocess over the same case battery (skipped when no node binary is available).
"""

from __future__ import annotations

import ast
import copy
import json
import math
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from harness_avatar.projection import (  # noqa: E402
    FALLBACK_TIERS,
    FORBIDDEN_FIELDS,
    PHYSICAL_EVENT_KINDS,
    PROJECTION_SCHEMA,
    SELF_OBS_SCHEMA,
    PhysicalState,
    build_self_observation,
    canonical_json,
    hit_test_projection,
    project_embodiment,
    quantize,
    render_svg_preview,
    round4,
    validate_physical_event,
    validate_physical_state,
)

RUNTIME = PACKAGE_ROOT / "runtime" / "embodiment_runtime.mjs"
PROJECTION_SRC = PACKAGE_ROOT / "harness_avatar" / "projection.py"
SEED = "3f" * 32
PUB = "a1" * 32
CARRIER_HASH = "c7" * 32
ASSET_SHA = "5e" * 32
SIZES = (24, 34, 128, 256)
THEMES = ("light", "dark")


def procedural_embodiment(attachments=()):
    return {
        "schema": "embodiment-v2",
        "certificate": {
            "schema": "embodiment-cert-v2",
            "pubkey_hex": PUB,
            "seed_hex": SEED,
            "carrier_kind": "procedural_pack",
            "carrier_hash": CARRIER_HASH,
            "pack_id": "flat-pack-v1",
            "constraints_hash": None,
            "asset_mime": None,
            "signature_hex": "0d" * 64,
        },
        "carrier": {
            "carrier_kind": "procedural_pack",
            "seed_hex": SEED,
            "pack_id": "flat-pack-v1",
            "constraints": {},
            "asset_mime": None,
            "asset_sha256": None,
            "asset_uri": "",
            "layers": [
                {"id": "base", "kind": "primitive", "z": 0, "data": {"shape": "ellipse", "rx": 0.7, "ry": 0.62, "fill": "#F2C14E"}},
                {"id": "dot-a", "kind": "primitive", "z": 1, "data": {"shape": "circle", "r": 0.06, "fill": "token:fg"}},
                {"id": "dot-b", "kind": "primitive", "z": 1, "data": {"shape": "circle", "r": 1 / 3 / 5, "fill": "token:fg"}},
                {
                    "id": "mark",
                    "kind": "vector_svg",
                    "z": 2,
                    "data": {"paths": [{"d": "M -0.2 0.3 Q 0 0.42 0.2 0.3", "fill": "none", "stroke": "token:stroke"}]},
                },
            ],
            "ref_points": {
                "top": {"name": "top", "x": 0.0, "y": 0.7, "z": 0.0},
                "side": {"name": "side", "x": -0.62, "y": 0.00005, "z": 0.5},
            },
            "carrier_hash": CARRIER_HASH,
        },
        "attachments": list(attachments),
    }


def bound_embodiment(attachments=()):
    emb = procedural_embodiment(attachments)
    emb["certificate"]["carrier_kind"] = "bound_asset"
    emb["certificate"]["asset_mime"] = "image/png"
    emb["carrier"].update(
        {
            "carrier_kind": "bound_asset",
            "pack_id": None,
            "asset_mime": "image/png",
            "asset_sha256": ASSET_SHA,
            "asset_uri": "assets/self.png",
            "layers": [],
        }
    )
    return emb


def attachment(object_id, *, layer_id="star", ref_point="top", x=0.1, y=0.05, z=1.0, scale=1.25, rot=15.5, data=None, kind="sticker"):
    return {
        "object_id": object_id,
        "visual_hash": "9a" * 32,
        "kind": kind,
        "layer": {"id": layer_id, "kind": "primitive", "z": 0, "data": data or {"shape": "rect", "w": 0.3, "h": 1 / 3, "fill": "#bf8700"}},
        "transform": {"x": x, "y": y, "z": z, "scale": scale, "rotation_deg": rot, "ref_point": ref_point},
        "owner": "self",
        "version": 2,
    }


ATTACHMENTS = [
    attachment("obj-a"),
    attachment("obj-b", layer_id="leaf", ref_point="side", x=-0.00005, y=0.12345, z=0.25, scale=0.5, rot=-30.0,
               data={"shape": "circle", "r": 0.2, "fill": "#1a7f37", "stroke": "token:stroke"}),
    attachment("obj-c", layer_id="halo", ref_point="missing-point", x=0.0, y=0.0, z=-1.0, scale=4.0, rot=0.0,
               data={"shape": "ellipse", "rx": 0.9, "ry": 0.2, "fill": "none", "stroke": "#4493F8"}, kind="ring"),
]


def physical_variants():
    out = []
    for size in SIZES:
        for theme in THEMES:
            out.append({"theme": theme, "viewport_px": size})
    out.append({"theme": "dark", "viewport_px": 128, "active": True, "activity_level": 0.33333, "phase_rad": 3.14159,
                "motion_dx": 0.12345, "motion_dy": -0.5, "scale_pulse": 1.1, "speaking_amplitude": 0.00005})
    out.append({"theme": "light", "viewport_px": 34, "motion_dx": -1.0, "motion_dy": 1.0, "scale_pulse": 0.5})
    return out


def embodiment_variants():
    return [
        ("procedural", procedural_embodiment()),
        ("procedural+att", procedural_embodiment(ATTACHMENTS)),
        ("bound", bound_embodiment()),
        ("bound+att", bound_embodiment(ATTACHMENTS[:2])),
        ("monogram", {"fallback_tier": "monogram", "label": "Ωp", "seed_hex": SEED}),
        ("monogram-seed", {"fallback_tier": "monogram", "seed_hex": SEED}),
        ("neutral", None),
        ("neutral-explicit", {"fallback_tier": "neutral_shell"}),
        ("monogram-astral", {"fallback_tier": "monogram", "label": "\U0001F600ab", "seed_hex": SEED}),
        ("equal-z", procedural_embodiment([attachment("obj-z", layer_id="aa-front")])),
        ("astral-keys", astral_key_embodiment()),
        ("2a-bound-bitmap", bound_2a("image/png", "assets/self.png")),
        ("2a-bound-svg+att", bound_2a("image/svg+xml", "assets/self.svg", ATTACHMENTS[:1])),
        ("polygon", polygon_embodiment()),
        ("att-layer-z", procedural_embodiment([layer_z_attachment()])),
        ("2a-shapes", shapes_2a_embodiment()),
        ("2a-bound-no-uri", bound_2a("image/png", "")),
        ("svg-pad1", svg_only_embodiment(SVG_ASSET + "a")),
        ("svg-pad2", svg_only_embodiment(SVG_ASSET + "ab豆")),
    ]


def svg_only_embodiment(src):
    emb = procedural_embodiment()
    emb["carrier"]["layers"] = [{"id": "hub", "kind": "vector_svg", "z": 0, "data": {"svg": src}}]
    return emb


def shapes_2a_embodiment():
    """Layer data shapes the 2A sample pack emits (hexagon/radius, ring, crosshair/span, glyph monogram, raw svg)."""
    emb = procedural_embodiment()
    emb["carrier"]["layers"] = [
        {"id": "chassis", "kind": "primitive", "z": 0.0, "data": {"shape": "hexagon", "radius": 0.75, "fill": "#142850"}},
        {"id": "hub", "kind": "vector_svg", "z": 0.1, "data": {"svg": SVG_ASSET}},
        {"id": "inner_ring", "kind": "primitive", "z": 0.2, "data": {"shape": "ring", "r": 0.35, "stroke": "#00A8CC"}},
        {"id": "outer_glyph", "kind": "monogram", "z": 0.3, "data": {"glyph": "G2", "color": "#27496D"}},
        {"id": "cross", "kind": "primitive", "z": 0.15, "data": {"shape": "crosshair", "span": 0.5, "stroke": "#27496D"}},
        {"id": "beacon", "kind": "primitive", "z": 0.4, "data": {"shape": "beacon", "radius": 0.2, "stops": [0.0, 0.5, 1.0]}},
    ]
    return emb


def layer_z_attachment():
    att = attachment("obj-d", ref_point="side", z=0.25)
    att["layer"]["z"] = 0.5
    return att


SVG_ASSET = "<svg xmlns='http://www.w3.org/2000/svg' viewBox='-1 -1 2 2'><circle r='1' fill='#123456'/></svg>"


def bound_2a(mime, uri, attachments=()):
    """Bound carrier in the shape 2A emits (seq 480): one z=0 asset layer with bounds."""
    emb = bound_embodiment(attachments)
    emb["carrier"]["asset_mime"] = mime
    emb["carrier"]["asset_uri"] = uri
    data = {"mime": mime, "sha256": ASSET_SHA, "uri": uri, "bounds": [-1.0, -1.0, 1.0, 1.0]}
    kind = "bitmap_ref"
    if mime == "image/svg+xml":
        kind = "vector_svg"
        data["svg"] = SVG_ASSET
    emb["carrier"]["layers"] = [{"id": "asset", "kind": kind, "z": 0.0, "data": data}]
    return emb


def polygon_embodiment():
    emb = procedural_embodiment()
    emb["carrier"]["layers"].append(
        {"id": "tri", "kind": "primitive", "z": 3, "data": {"shape": "polygon", "points": [[-0.3, -0.2], [0.3, -0.2], [0.0, 0.35]], "fill": "token:accent"}}
    )
    return emb


def astral_key_embodiment():
    # U+FF5E sorts before U+1F600 by code point but after it by UTF-16 code unit (0xD83D).
    emb = procedural_embodiment()
    emb["carrier"]["layers"][0]["data"] = {"shape": "circle", "r": 0.5, "～": 1, "\U0001F600": 2}
    return emb


EVENTS = [
    {"kind": "pointer_contact", "x": 0.0, "y": 0.0, "timestamp": 1797812000.25, "source_view": "desktop"},
    {"kind": "pointer_drag", "x": 0.1, "y": 0.75, "dx": 0.2, "dy": -0.1, "timestamp": 1797812001.0, "target_object_id": "obj-a"},
    {"kind": "pointer_dwell", "x": -0.62, "y": 0.12, "dwell_ms": 850, "timestamp": 1797812002.5},
    {"kind": "viewport_focus", "x": 0.99, "y": -0.99, "timestamp": 0},
]
HIT_POINTS = [(-1.0, -1.0), (0.0, 0.0), (0.1, 0.75), (0.13, 0.78), (-0.62, 0.1), (0.5, 0.0), (0.9, 0.0), (0.0, -0.6), (1.0, 1.0)]

BAD_PHYSICAL = [
    {"mood": "happy"},
    {"emotion": 1},
    {"Affection": 0.5},
    {"gesture": "wave"},
    {"smile": True},
    {"dialogue": "hi"},
    {"script": "x"},
    {"intent": "greet"},
    {"forced_reaction": "jump"},
    {"outfit": "a"},
    {"head": 1},
    {"face": 1},
    {"personality": "x"},
    {"blush": 0.1},
    {"unknown_key": 1},
    {"activity_level": 1.5},
    {"scale_pulse": 0.2},
    {"viewport_px": 8},
    {"viewport_px": 128.5},
    {"theme": "sepia"},
    {"active": 1},
    {"motion_dx": float("nan")},
]
BAD_EVENTS = [
    {"kind": "pointer_contact", "x": 0, "y": 0, "timestamp": 1, "mood": "x"},
    {"kind": "pointer_contact", "x": 0, "y": 0, "timestamp": 1, "gesture": "wave"},
    {"kind": "pointer_contact", "x": 0, "y": 0, "timestamp": 1, "intent": "pet"},
    {"kind": "pat_head", "x": 0, "y": 0, "timestamp": 1},
    {"kind": "hug", "x": 0, "y": 0, "timestamp": 1},
    {"kind": "pointer_contact", "x": 2, "y": 0, "timestamp": 1},
    {"kind": "pointer_contact", "x": 0, "y": 0},
    {"kind": "pointer_contact", "x": 0, "y": 0, "timestamp": -1},
    {"kind": "pointer_contact", "x": 0, "y": 0, "timestamp": 1, "source_view": "v" * 65},
    {"kind": "pointer_contact", "x": 0, "y": 0, "timestamp": 1, "target_object_id": "<script>x</script>"},
    {"kind": "pointer_contact", "x": 0, "y": 0, "timestamp": 1, "extra": 1},
]


def bad_embodiments():
    out = []
    for field in ("data", "id", "kind"):
        for payload in ("<script>alert(1)</script>", "javascript:alert(1)", 'x" onload="alert(1)', "< SCRIPT src=x>"):
            emb = procedural_embodiment()
            layer = emb["carrier"]["layers"][0]
            if field == "data":
                layer["data"] = {"fill": payload}
            else:
                layer[field] = payload
            out.append(emb)
    for key in ("onclick", "onLoad", "mood", "face", "script", "smile"):
        emb = procedural_embodiment()
        emb["carrier"]["layers"][0]["data"] = {key: "1"}
        out.append(emb)
    emb = procedural_embodiment([attachment("x", data={"shape": "circle", "nested": {"emotion": "joy"}})])
    out.append(emb)
    emb = procedural_embodiment([attachment("x", data={"d": "M0 0", "href": "data:text/html,<b>"})])
    out.append(emb)
    emb = procedural_embodiment()
    emb["carrier"]["ref_points"]["head"] = {"name": "head", "x": 0, "y": 0, "z": 0}
    out.append(emb)
    emb = procedural_embodiment([attachment("dup"), attachment("dup")])
    out.append(emb)
    emb = procedural_embodiment([attachment("x", scale=0)])
    out.append(emb)
    emb = procedural_embodiment()
    emb["mood"] = "x"
    out.append(emb)
    emb = procedural_embodiment()
    emb["carrier"]["layers"][0]["data"] = {"fill": "a\u0007b"}
    out.append(emb)
    return out


def _deep_freeze_copy(value):
    return copy.deepcopy(value)


class ProjectionContractTests(unittest.TestCase):
    def test_quantize_is_half_up_on_doubles(self):
        self.assertEqual(quantize(0.00005), 1)
        self.assertEqual(quantize(-0.00005), 0)
        self.assertEqual(quantize(0.12345), 1235)
        self.assertEqual(quantize(1 / 3), 3333)
        self.assertEqual(quantize(2 / 3), 6667)
        self.assertEqual(round4(0.1 + 0.2), 0.3)
        for bad in (True, None, "1", float("inf"), float("nan"), 1e12):
            with self.assertRaises(ValueError):
                quantize(bad)

    def test_projection_is_pure_and_deterministic(self):
        for name, emb in embodiment_variants():
            for phys in physical_variants():
                with self.subTest(case=name, phys=phys):
                    before = _deep_freeze_copy(emb)
                    phys_before = dict(phys)
                    a = project_embodiment(emb, phys)
                    b = project_embodiment(emb, phys)
                    self.assertEqual(emb, before, "input embodiment mutated")
                    self.assertEqual(phys, phys_before, "input physical state mutated")
                    self.assertEqual(a, b)
                    self.assertRegex(a["projection_hash"], r"^[0-9a-f]{64}$")
                    self.assertEqual(a["schema"], PROJECTION_SCHEMA)
                    self.assertIn(a["tier"], FALLBACK_TIERS)
                    _assert_int_domain(self, a)

    def test_live_object_with_to_dict_is_accepted(self):
        class Live:
            def to_dict(self):
                return procedural_embodiment(ATTACHMENTS)

        self.assertEqual(
            project_embodiment(Live(), {"viewport_px": 64})["projection_hash"],
            project_embodiment(procedural_embodiment(ATTACHMENTS), {"viewport_px": 64})["projection_hash"],
        )
        self.assertEqual(
            project_embodiment(None, PhysicalState(theme="dark")),
            project_embodiment(None, {"theme": "dark"}),
        )

    def test_four_tier_fallback_chain(self):
        self.assertEqual(project_embodiment(bound_embodiment())["tier"], "bound_asset")
        self.assertEqual(project_embodiment(procedural_embodiment())["tier"], "procedural_pack")
        unusable = bound_embodiment()
        unusable["carrier"]["asset_sha256"] = "not-a-hash"
        unusable["carrier"]["layers"] = procedural_embodiment()["carrier"]["layers"]
        frame = project_embodiment(unusable)
        self.assertEqual((frame["tier"], frame["fallback_reason"]), ("procedural_pack", "bound_asset_unusable"))
        bare = procedural_embodiment()
        bare["carrier"]["layers"] = []
        self.assertEqual(project_embodiment(bare)["tier"], "monogram")
        bare["carrier"]["seed_hex"] = None
        bare["certificate"]["seed_hex"] = None
        self.assertEqual(project_embodiment(bare)["tier"], "neutral_shell")
        self.assertEqual(project_embodiment({"fallback_tier": "monogram", "label": "Op"})["tier"], "monogram")
        self.assertEqual(project_embodiment({"fallback_tier": "monogram"})["tier"], "neutral_shell")
        self.assertEqual(project_embodiment(None)["tier"], "neutral_shell")
        unsafe_uri = bound_embodiment()
        unsafe_uri["carrier"]["asset_uri"] = "https://x/a.png\" onerror=1"
        with self.assertRaises(ValueError):
            project_embodiment(unsafe_uri)

    def test_empty_attachment_set_restores_base_hash(self):
        base = project_embodiment(procedural_embodiment(), {"viewport_px": 128})
        dressed = project_embodiment(procedural_embodiment(ATTACHMENTS), {"viewport_px": 128})
        self.assertNotEqual(base["projection_hash"], dressed["projection_hash"])
        emb = procedural_embodiment(ATTACHMENTS)
        emb["attachments"] = []
        self.assertEqual(project_embodiment(emb, {"viewport_px": 128})["projection_hash"], base["projection_hash"])
        # identity block is unaffected by attachments
        self.assertEqual(base["identity"], dressed["identity"])

    def test_layer_order_and_ref_point_resolution(self):
        frame = project_embodiment(procedural_embodiment(ATTACHMENTS), {"viewport_px": 128})
        keys = [(layer["z"], layer["source_rank"], layer["id"]) for layer in frame["layers"]]
        self.assertEqual(keys, sorted(keys))
        by_obj = {layer["object_id"]: layer for layer in frame["layers"] if layer["source"] == "attachment"}
        self.assertEqual((by_obj["obj-a"]["x"], by_obj["obj-a"]["y"], by_obj["obj-a"]["z"]), (1000, 7500, 10000))
        self.assertEqual((by_obj["obj-b"]["x"], by_obj["obj-b"]["y"], by_obj["obj-b"]["z"]), (-6200, 1236, 7500))
        self.assertEqual((by_obj["obj-c"]["x"], by_obj["obj-c"]["y"], by_obj["obj-c"]["z"]), (0, 0, -10000))
        self.assertEqual(frame["layers"][0]["object_id"], "obj-c")  # z=-1 draws first
        # pixel mapping: normalized (0, 0.75) on 128px -> (64, 16)
        self.assertEqual((by_obj["obj-a"]["px"], by_obj["obj-a"]["py"]), (704000, 160000))

    def test_2a_shaped_bound_carriers(self):
        bitmap = project_embodiment(bound_2a("image/png", "assets/self.png"), {"viewport_px": 128})
        self.assertEqual(bitmap["tier"], "bound_asset")
        self.assertEqual([layer["id"] for layer in bitmap["layers"]], ["asset"])  # no synthesized duplicate
        self.assertEqual((bitmap["layers"][0]["half_w"], bitmap["layers"][0]["half_h"]), (10000, 10000))
        svg_frame = project_embodiment(bound_2a("image/svg+xml", "assets/self.svg"), {"viewport_px": 128})
        svg = render_svg_preview(svg_frame)
        self.assertIn('<image href="assets/self.svg"', svg)
        self.assertNotIn("#123456", svg)  # inline asset markup is hashed but never emitted
        big = bound_2a("image/svg+xml", "assets/self.svg")
        big["carrier"]["layers"][0]["data"]["svg"] = SVG_ASSET + " " * 6000
        self.assertEqual(project_embodiment(big)["tier"], "bound_asset")
        evil = bound_2a("image/svg+xml", "assets/self.svg")
        evil["carrier"]["layers"][0]["data"]["svg"] = "<svg onload='x()'/>"
        with self.assertRaises(ValueError):
            project_embodiment(evil)
        # attachment depth = ref_point.z + transform.z + layer.z
        att = attachment("obj-d", ref_point="side", z=0.25)
        att["layer"]["z"] = 0.5
        frame = project_embodiment(procedural_embodiment([att]))
        self.assertEqual([layer["z"] for layer in frame["layers"] if layer["object_id"] == "obj-d"], [12500])

    def test_2a_pack_shapes_render_faithfully(self):
        frame = project_embodiment(shapes_2a_embodiment(), {"viewport_px": 128})
        by_id = {layer["id"]: layer for layer in frame["layers"]}
        self.assertEqual((by_id["chassis"]["half_w"], by_id["beacon"]["half_w"], by_id["cross"]["half_w"]), (7500, 2000, 5000))
        svg = render_svg_preview(frame)
        self.assertIn('<polygon points="0,-0.75 -0.6495,-0.375 -0.6495,0.375 0,0.75 0.6495,0.375 0.6495,-0.375" fill="#142850"/>', svg)
        self.assertIn('<circle r="0.35" fill="none" stroke="#00a8cc"', svg)
        self.assertIn('<path d="M -0.5 0 L 0.5 0 M 0 -0.5 L 0 0.5" fill="none" stroke="#27496d"', svg)
        self.assertIn('fill="#27496d">G2</text>', svg)
        self.assertNotIn('<circle r="0.8"', svg)  # a glyph without a radius draws no disc
        self.assertIn('<circle r="0.2" fill="#1f2328"/>', svg)
        self.assertIn('href="data:image/svg+xml;base64,', svg)
        self.assertNotIn("<svg xmlns='http", svg)  # raw asset markup never inlined
        no_uri = project_embodiment(bound_2a("image/png", ""))
        self.assertEqual((no_uri["tier"], no_uri["fallback_reason"]), ("bound_asset", None))

    def test_polygon_shape_renders_points(self):
        frame = project_embodiment(polygon_embodiment(), {"viewport_px": 128})
        tri = [layer for layer in frame["layers"] if layer["id"] == "tri"][0]
        self.assertEqual((tri["half_w"], tri["half_h"]), (3000, 3500))
        self.assertIn('<polygon points="-0.3,-0.2 0.3,-0.2 0,0.35"', render_svg_preview(frame))

    def test_equal_z_draws_carrier_before_attachment(self):
        frame = project_embodiment(procedural_embodiment([attachment("obj-z", layer_id="aa-front")]), {"viewport_px": 128})
        at_z1 = [(layer["source"], layer["id"]) for layer in frame["layers"] if layer["z"] == 10000]
        self.assertEqual(at_z1, [("carrier", "dot-a"), ("carrier", "dot-b"), ("attachment", "aa-front")])

    def test_canonical_key_order_is_by_code_point(self):
        frame = project_embodiment(astral_key_embodiment(), {"viewport_px": 128})
        self.assertIn('"～":10000,"\U0001F600":20000', canonical_json(frame))

    def test_monogram_label_keeps_two_code_points(self):
        frame = project_embodiment({"fallback_tier": "monogram", "label": "\U0001F600ab"})
        self.assertEqual(frame["layers"][0]["data"]["label"], "\U0001F600a")

    def test_physical_state_rejects_psychological_and_unknown_fields(self):
        for raw in BAD_PHYSICAL:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                validate_physical_state(raw)
        for field in FORBIDDEN_FIELDS:
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_physical_state({field: 0})
        ok = validate_physical_state({"viewport_px": 128.0, "theme": "dark"})
        self.assertEqual((ok.viewport_px, ok.theme), (128, "dark"))

    def test_physical_events_are_neutral_only(self):
        self.assertEqual(set(PHYSICAL_EVENT_KINDS), {
            "pointer_contact", "pointer_move", "pointer_drag", "pointer_release", "pointer_dwell", "viewport_focus"})
        for raw in BAD_EVENTS:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                validate_physical_event(raw)
        for field in FORBIDDEN_FIELDS:
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_physical_event({"kind": "pointer_move", "x": 0, "y": 0, "timestamp": 1, field: 1})
        ev = validate_physical_event(EVENTS[1])
        self.assertEqual(ev["target_object_id"], "obj-a")
        self.assertEqual(ev["dwell_ms"], 0)

    def test_layer_injection_and_forbidden_keys_fail_closed(self):
        for emb in bad_embodiments():
            with self.subTest(emb=json.dumps(emb)[:160]), self.assertRaises(ValueError):
                project_embodiment(emb)

    def test_svg_preview_is_clean_at_all_sizes_and_themes(self):
        import xml.etree.ElementTree as ET

        for name, emb in embodiment_variants():
            for phys in physical_variants():
                with self.subTest(case=name, phys=phys):
                    frame = project_embodiment(emb, phys)
                    svg = render_svg_preview(frame)
                    self.assertEqual(svg, render_svg_preview(frame))
                    root = ET.fromstring(svg)
                    v = str(phys["viewport_px"])
                    self.assertEqual((root.get("width"), root.get("height")), (v, v))
                    low = svg.lower()
                    self.assertNotIn("<script", low)
                    self.assertNotIn("javascript:", low)
                    self.assertNotIn("<foreignobject", low)
                    for el in root.iter():
                        for attr in el.attrib:
                            self.assertFalse(attr.lower().startswith("on"), attr)
                    self.assertIn(frame["tokens"]["bg"], svg)
        # text labels are escaped
        svg = render_svg_preview(project_embodiment({"fallback_tier": "monogram", "label": "&<"}))
        self.assertIn("&amp;&lt;", svg)

    def test_hit_test_returns_topmost_layer(self):
        frame = project_embodiment(procedural_embodiment(ATTACHMENTS), {"viewport_px": 128})
        self.assertEqual(hit_test_projection(frame, 0.1, 0.75), {"source": "attachment", "id": "star", "object_id": "obj-a"})
        self.assertEqual(hit_test_projection(frame, -0.62, 0.12), {"source": "attachment", "id": "leaf", "object_id": "obj-b"})
        self.assertEqual(hit_test_projection(frame, 0.0, 0.0)["source"], "carrier")
        self.assertIsNone(hit_test_projection(frame, -1.0, -1.0))
        with self.assertRaises(ValueError):
            hit_test_projection(frame, 1.5, 0)

    def test_self_observation_is_structural_and_prose_free(self):
        obs = build_self_observation(procedural_embodiment(ATTACHMENTS), {"viewport_px": 128}, EVENTS)
        self.assertEqual(obs["schema"], SELF_OBS_SCHEMA)
        self.assertEqual((obs["pubkey_hex"], obs["seed_hex"], obs["carrier_digest"]), (PUB, SEED, CARRIER_HASH))
        self.assertEqual([a["object_id"] for a in obs["attachments"]], ["obj-a", "obj-b", "obj-c"])
        self.assertEqual(sorted(obs["ref_points"]), ["side", "top"])
        self.assertEqual(obs["projection_hash"], project_embodiment(procedural_embodiment(ATTACHMENTS), {"viewport_px": 128})["projection_hash"])
        self.assertEqual(obs["recent_interactions"][1]["hit"]["object_id"], "obj-a")
        self.assertEqual(len(obs["recent_interactions"]), len(EVENTS))
        _assert_int_domain(self, obs)
        blob = canonical_json(obs).lower()
        for word in FORBIDDEN_FIELDS:
            self.assertNotIn(f'"{word}"', blob)
        many = build_self_observation(None, None, [dict(EVENTS[0], timestamp=float(i)) for i in range(40)])
        self.assertEqual(len(many["recent_interactions"]), 16)
        self.assertEqual(many["recent_interactions"][0]["timestamp"], 24 * 10000)

    def test_source_has_no_clock_randomness_or_anatomy_enums(self):
        tree = ast.parse(PROJECTION_SRC.read_text(encoding="utf-8"))
        imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                    for alias in node.names}
        imported |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
        self.assertFalse(imported & {"time", "random", "datetime", "secrets", "uuid", "os"}, imported)
        js = RUNTIME.read_text(encoding="utf-8")
        for token in ("Date.now", "new Date", "Math.random", "performance.now", "Math.sin", "Math.cos", "import "):
            self.assertNotIn(token, js)

    def test_whitespace_allowed_only_in_layer_data_values(self):
        project_embodiment(svg_only_embodiment("<svg xmlns='http://www.w3.org/2000/svg'>\n\t<circle r='1'/>\r\n</svg>"))
        for ws in ("\t", "\n", "\r"):
            emb = procedural_embodiment()
            emb["carrier"]["layers"][0]["id"] = f"a{ws}b"
            with self.assertRaises(ValueError):
                project_embodiment(emb)
            with self.assertRaises(ValueError):
                validate_physical_event({"kind": "pointer_move", "x": 0, "y": 0, "timestamp": 1, "source_view": f"v{ws}"})

    def test_embedding_elements_and_whitespace_uris_rejected(self):
        for tag in ("foreignObject", "FOREIGNOBJECT", "iframe", "object", "embed", "/script", " / script"):
            with self.assertRaises(ValueError):
                project_embodiment(svg_only_embodiment(f"<svg><{tag}>x</svg>"))
        emb = procedural_embodiment()
        emb["carrier"]["layers"] = [{"id": "img", "kind": "bitmap_ref", "z": 0, "data": {"uri": "https://x.test/a\n.png"}}]
        self.assertNotIn("<image", render_svg_preview(project_embodiment(emb)))


def _assert_int_domain(tc, value):
    if isinstance(value, dict):
        for v in value.values():
            _assert_int_domain(tc, v)
    elif isinstance(value, list):
        for v in value:
            _assert_int_domain(tc, v)
    else:
        tc.assertNotIsInstance(value, float, "frame must hold no floats")


def _python_results(cases):
    out = []
    for case in cases:
        if case["op"] == "project":
            frame = project_embodiment(case["emb"], case["phys"])
            out.append({
                "hash": frame["projection_hash"],
                "frame": canonical_json(frame),
                "svg": render_svg_preview(frame),
                "hits": [hit_test_projection(frame, x, y) for x, y in HIT_POINTS],
                "obs": canonical_json(build_self_observation(case["emb"], case["phys"], EVENTS)),
            })
        else:
            fn = {"physical": validate_physical_state, "event": validate_physical_event, "embodiment": project_embodiment}[case["op"]]
            try:
                fn(case["raw"])
                out.append({"rejected": False})
            except ValueError:
                out.append({"rejected": True})
    return out


JS_DRIVER = r"""
import { readFileSync } from "node:fs";
import * as R from %s;
const cases = JSON.parse(readFileSync(0, "utf8"));
const HITS = %s;
const EVENTS = %s;
const out = cases.map((c) => {
  if (c.op === "project") {
    const f = R.projectEmbodiment(c.emb, c.phys);
    return {
      hash: f.projection_hash,
      frame: R.canonicalJson(f),
      svg: R.renderSvgPreview(f),
      hits: HITS.map(([x, y]) => R.hitTestProjection(f, x, y)),
      obs: R.canonicalJson(R.buildSelfObservation(c.emb, c.phys, EVENTS)),
    };
  }
  const fn = { physical: R.validatePhysicalState, event: R.validatePhysicalEvent, embodiment: R.projectEmbodiment }[c.op];
  try { fn(c.raw); return { rejected: false }; } catch (e) { return { rejected: true }; }
});
process.stdout.write(JSON.stringify(out));
"""


class PythonNodeParityTests(unittest.TestCase):
    def test_python_and_node_agree_bit_for_bit(self):
        node = os.environ.get("HARNESS_TEST_NODE") or shutil.which("node")
        if not node:
            self.skipTest("node binary not available for Python<->JS parity verification")
        cases = [{"op": "project", "emb": emb, "phys": phys} for _, emb in embodiment_variants() for phys in physical_variants()]
        cases += [{"op": "physical", "raw": raw} for raw in BAD_PHYSICAL if not _has_nan(raw)]
        cases += [{"op": "event", "raw": raw} for raw in BAD_EVENTS]
        cases += [{"op": "embodiment", "raw": raw} for raw in bad_embodiments()]
        cases += [{"op": "event", "raw": raw} for raw in EVENTS]
        script = JS_DRIVER % (json.dumps(RUNTIME.resolve().as_uri()), json.dumps(HIT_POINTS), json.dumps(EVENTS))
        proc = subprocess.run(
            [node, "--input-type=module", "-e", script],
            input=json.dumps(cases),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        js = json.loads(proc.stdout)
        py = _python_results(cases)
        self.assertEqual(len(js), len(py))
        projected = 0
        for i, (a, b) in enumerate(zip(py, js)):
            with self.subTest(i=i, op=cases[i]["op"]):
                self.assertEqual(a, b)
                if cases[i]["op"] == "project":
                    projected += 1
                elif cases[i]["raw"] not in EVENTS:
                    self.assertTrue(a["rejected"], cases[i]["raw"])
        self.assertEqual(projected, len(embodiment_variants()) * len(physical_variants()))


def _has_nan(raw):
    return any(isinstance(v, float) and math.isnan(v) for v in raw.values())


if __name__ == "__main__":
    unittest.main()
