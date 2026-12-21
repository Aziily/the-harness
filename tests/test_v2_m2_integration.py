"""Ghost Bot v2 Milestone 2: independent zero-stub cross-language E2E cold acceptance.

Binds the real Slice 2A embodiment kernel (``harness_avatar.embodiment``) directly
into BOTH the real Python pure projection runtime (``harness_avatar.projection``)
and the real Node.js pure projection runtime (``packages/avatar/runtime/embodiment_runtime.mjs``)
with zero mocks or stubs, plus independent RFC 8032 Ed25519 verification against
Node's ``node:crypto``.
"""

from __future__ import annotations

import ast
import base64
import copy
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
AVATAR_PKG = ROOT / "packages" / "avatar"
RUNTIME_MJS = AVATAR_PKG / "runtime" / "embodiment_runtime.mjs"
EMBODIMENT_PY = AVATAR_PKG / "harness_avatar" / "embodiment.py"
PROJECTION_PY = AVATAR_PKG / "harness_avatar" / "projection.py"

if str(AVATAR_PKG) not in sys.path:
    sys.path.insert(0, str(AVATAR_PKG))

import harness_avatar  # noqa: E402
from harness_avatar import (  # noqa: E402
    EMBODIMENT_SCHEMA,
    FALLBACK_TIERS,
    FORBIDDEN_FIELDS,
    PHYSICAL_EVENT_KINDS,
    PROJECTION_SCHEMA,
    SELF_OBS_SCHEMA,
    AttachmentNotFoundError,
    BaseCarrier,
    EmbodimentState,
    IdentityCertificate,
    LocalTransform,
    PhysicalState,
    RefPoint,
    VisualAttachment,
    VisualLayer,
    VisualPackManifest,
    attach_object,
    bind_custom_asset_carrier,
    build_self_observation,
    canonical_json,
    carrier_identity_digest,
    clear_attachments,
    compute_constraints_hash,
    derive_birth_seed,
    detach_object,
    ed25519_sign,
    ed25519_verify,
    generate_keypair,
    hit_test_projection,
    project_embodiment,
    public_key_from_seed,
    render_svg_preview,
    resolve_attachment_transform,
    sample_procedural_carrier,
    sign_certificate,
    transform_object,
    validate_physical_event,
    validate_physical_state,
    verify_certificate,
)

# Minimal valid PNG & WebP byte payloads for bound_asset tests.
_MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)
_MINIMAL_WEBP = b"RIFF\x1a\x00\x00\x00WEBPVP8L\x0e\x00\x00\x00/\x00\x00\x00\x00\x07\x10\x11\x11\x88\x88\xfe\x07\x00"
_MULTILINE_SAFE_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="-1 -1 2 2">\n'
    b'\t<circle cx="0" cy="0" r="0.72" fill="#2b4c7e"/>\n'
    b'\t<circle cx="-0.22" cy="-0.08" r="0.09" fill="#f7f9fc"/>\n'
    b'\t<circle cx="0.22" cy="-0.08" r="0.09" fill="#f7f9fc"/>\n'
    b'\t<!-- unicode marker: \xe8\xb1\x86\xe8\xb1\x86\xe7\x9c\xbc -->\n'
    b"</svg>\n"
)

_NODE_BRIDGE_SCRIPT = r"""
import { pathToFileURL } from "node:url";
import fs from "node:fs";

const runtimeUrl = pathToFileURL(process.argv[1]).href;
const mod = await import(runtimeUrl);
const raw = fs.readFileSync(0, "utf8");
const req = JSON.parse(raw);

if (req.op === "evaluate_cases") {
  const results = [];
  for (const item of req.cases) {
    const frame = mod.projectEmbodiment(item.embodiment, item.physical_state);
    const svg = mod.renderSvgPreview(frame);
    const hits = (item.hit_probes || []).map(([x, y]) => mod.hitTestProjection(frame, x, y));
    const obs = mod.buildSelfObservation(item.embodiment, item.physical_state, item.events || []);
    results.push({
      name: item.name,
      projection_hash: frame.projection_hash,
      canonical_frame: mod.canonicalJson(frame),
      svg,
      hits,
      canonical_obs: mod.canonicalJson(obs),
    });
  }
  process.stdout.write(JSON.stringify({ results }));
} else if (req.op === "expect_rejects") {
  const outcomes = [];
  for (const item of req.cases) {
    let rejected = false;
    let error = "";
    try {
      if (item.target === "project") {
        mod.projectEmbodiment(item.embodiment, item.physical_state ?? null);
      } else if (item.target === "physical_state") {
        mod.validatePhysicalState(item.payload);
      } else if (item.target === "physical_event") {
        mod.validatePhysicalEvent(item.payload);
      } else {
        throw new Error("unknown target");
      }
    } catch (err) {
      rejected = true;
      error = String(err?.message || err);
    }
    outcomes.push({ name: item.name, rejected, error });
  }
  process.stdout.write(JSON.stringify({ outcomes }));
} else {
  throw new Error(`Unknown op: ${req.op}`);
}
"""


def _node_bin() -> str:
    node = shutil.which("node")
    if not node:
        raise RuntimeError("node binary is required for M2 cross-language E2E verification")
    return node


def _run_node_bridge(payload: dict) -> dict:
    proc = subprocess.run(
        [_node_bin(), "--input-type=module", "-e", _NODE_BRIDGE_SCRIPT, str(RUNTIME_MJS)],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(proc.stdout)


def _sample_open_pack() -> VisualPackManifest:
    """Non-humanoid procedural visual pack exercising all 2A/2B layer & shape primitives."""
    return VisualPackManifest(
        pack_id="open-geometric-sticker-v2",
        version="2.0.0",
        palettes={
            "cobalt": {"primary": "#142850", "accent": "#00a8cc", "detail": "#27496d"},
            "amber": {"primary": "#4a2511", "accent": "#e07a5f", "detail": "#f2cc8f"},
        },
        axes={
            "shell": (
                {
                    "id": "hex_core",
                    "kind": "primitive",
                    "z": 0.0,
                    "data": {"shape": "hexagon", "radius": 0.76, "fill": "$primary"},
                    "ref_points": {
                        "apex": {"x": 0.0, "y": 0.68, "z": 0.2},
                        "rim_east": {"x": 0.62, "y": 0.0, "z": 0.1},
                    },
                },
                {
                    "id": "tri_core",
                    "kind": "primitive",
                    "z": 0.0,
                    "data": {"shape": "triangle", "radius": 0.78, "fill": "$primary"},
                    "ref_points": {
                        "apex": {"x": 0.0, "y": 0.70, "z": 0.2},
                        "rim_east": {"x": 0.52, "y": -0.15, "z": 0.1},
                    },
                },
            ),
            "ring_trim": (
                {
                    "id": "orbit_ring",
                    "kind": "primitive",
                    "z": 0.15,
                    "data": {"shape": "ring", "radius": 0.36, "stroke": "$accent"},
                },
                {
                    "id": "reticle",
                    "kind": "primitive",
                    "z": 0.15,
                    "data": {"shape": "crosshair", "span": 0.45, "stroke": "$accent"},
                },
            ),
            "emblem": (
                {
                    "id": "glyph_tag",
                    "kind": "monogram",
                    "z": 0.3,
                    "data": {"glyph": "N2", "color": "$detail"},
                },
                {
                    "id": "vector_mark",
                    "kind": "vector_svg",
                    "z": 0.3,
                    "data": {
                        "svg": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-1 -1 2 2"><circle r="0.28" fill="$accent"/></svg>',
                    },
                },
            ),
        },
    )


def _make_attachment(
    object_id: str,
    *,
    kind: str = "world.visual_pin",
    layer_kind: str = "primitive",
    layer_data: dict | None = None,
    layer_z: float = 0.0,
    transform: LocalTransform | None = None,
    owner: str = "agent-neon",
    version: int = 1,
) -> VisualAttachment:
    data = layer_data if layer_data is not None else {"shape": "circle", "r": 0.18, "fill": "#ff6b6b"}
    layer = VisualLayer(id=f"layer:{object_id}", kind=layer_kind, z=layer_z, data=data)
    visual_hash = hashlib.sha256(
        json.dumps(layer.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return VisualAttachment(
        object_id=object_id,
        visual_hash=visual_hash,
        kind=kind,
        layer=layer,
        transform=transform or LocalTransform(x=0.0, y=0.0, z=1.0, scale=1.0, rotation_deg=0.0),
        owner=owner,
        version=version,
    )


class Milestone2CrossLanguageE2ETests(unittest.TestCase):
    """Independent zero-stub cross-language E2E acceptance suite for M2A + M2B."""

    def _assert_py_node_parity(self, cases: list[dict]) -> list[dict]:
        """Run every case through Python projection AND Node embodiment_runtime.mjs and assert byte-for-byte parity."""
        node_resp = _run_node_bridge({"op": "evaluate_cases", "cases": cases})
        node_results = node_resp["results"]
        self.assertEqual(len(node_results), len(cases))

        py_outputs: list[dict] = []
        for item, node_res in zip(cases, node_results):
            emb = item["embodiment"]
            phys = item["physical_state"]
            events = item.get("events", [])
            probes = item.get("hit_probes", [])

            py_frame = project_embodiment(emb, phys)
            py_svg = render_svg_preview(py_frame)
            py_hits = [hit_test_projection(py_frame, x, y) for x, y in probes]
            py_obs = build_self_observation(emb, phys, events)

            label = item["name"]
            self.assertEqual(py_frame["schema"], PROJECTION_SCHEMA, label)
            self.assertEqual(py_obs["schema"], SELF_OBS_SCHEMA, label)
            self.assertEqual(py_frame["projection_hash"], node_res["projection_hash"], f"hash drift: {label}")
            self.assertEqual(canonical_json(py_frame), node_res["canonical_frame"], f"frame IR drift: {label}")
            self.assertEqual(py_svg, node_res["svg"], f"SVG preview drift: {label}")
            self.assertEqual(py_hits, node_res["hits"], f"hit-test drift: {label}")
            self.assertEqual(canonical_json(py_obs), node_res["canonical_obs"], f"self-obs drift: {label}")

            # Verify every SVG preview is well-formed XML with zero script or inline event markup.
            root = ET.fromstring(py_svg)
            self.assertTrue(root.tag.endswith("svg"), label)
            low_svg = py_svg.lower()
            for banned in ("<script", "javascript:", "vbscript:", "foreignobject", "onload=", "onclick="):
                self.assertNotIn(banned, low_svg, f"unsafe SVG markup {banned!r} in {label}")

            py_outputs.append(
                {
                    "name": label,
                    "frame": py_frame,
                    "svg": py_svg,
                    "hits": py_hits,
                    "obs": py_obs,
                }
            )
        return py_outputs

    def test_01_procedural_carrier_multi_size_and_dual_theme_cross_language_parity(self) -> None:
        pack = _sample_open_pack()
        sk1, pk1 = generate_keypair()
        sk2, pk2 = generate_keypair()
        seed1 = derive_birth_seed(pk1)
        seed2 = derive_birth_seed(pk2)
        self.assertNotEqual(seed1, seed2)

        constraints = {"shell": "hex_core", "palette": "cobalt"}
        carrier1 = sample_procedural_carrier(pack, seed1, constraints=constraints)
        cert1 = sign_certificate(
            sk1,
            carrier_kind="procedural_pack",
            carrier_hash=carrier1.carrier_hash,
            pack_id=pack.pack_id,
            constraints_hash=compute_constraints_hash(constraints),
        )
        ok, reason = verify_certificate(cert1)
        self.assertTrue(ok, reason)
        state1 = EmbodimentState(certificate=cert1, carrier=carrier1)

        carrier2 = sample_procedural_carrier(pack, seed2, constraints={"shell": "tri_core", "palette": "amber"})
        cert2 = sign_certificate(
            sk2,
            carrier_kind="procedural_pack",
            carrier_hash=carrier2.carrier_hash,
            pack_id=pack.pack_id,
            constraints_hash=compute_constraints_hash({"shell": "tri_core", "palette": "amber"}),
        )
        state2 = EmbodimentState(certificate=cert2, carrier=carrier2)

        cases: list[dict] = []
        for theme in ("light", "dark"):
            for viewport in (24, 34, 128, 320):
                cases.append(
                    {
                        "name": f"proc-hex-{theme}-{viewport}",
                        "embodiment": state1.to_dict(),
                        "physical_state": {"theme": theme, "viewport_px": viewport, "active": True, "activity_level": 0.4},
                        "hit_probes": [(0.0, 0.0), (0.95, 0.95)],
                    }
                )
        cases.append(
            {
                "name": "proc-tri-dark-128",
                "embodiment": state2.to_dict(),
                "physical_state": {"theme": "dark", "viewport_px": 128},
                "hit_probes": [(0.0, 0.0)],
            }
        )

        outputs = self._assert_py_node_parity(cases)
        # Light and dark themes at same viewport produce distinct projection hashes and distinct theme tokens.
        light_34 = next(o for o in outputs if o["name"] == "proc-hex-light-34")
        dark_34 = next(o for o in outputs if o["name"] == "proc-hex-dark-34")
        self.assertEqual(light_34["frame"]["tier"], "procedural_pack")
        self.assertNotEqual(light_34["frame"]["projection_hash"], dark_34["frame"]["projection_hash"])
        self.assertNotEqual(light_34["frame"]["tokens"]["bg"], dark_34["frame"]["tokens"]["bg"])
        # Distinct identities produce distinct projection hashes.
        hex_dark_128 = next(o for o in outputs if o["name"] == "proc-hex-dark-128")
        tri_dark_128 = next(o for o in outputs if o["name"] == "proc-tri-dark-128")
        self.assertNotEqual(hex_dark_128["frame"]["projection_hash"], tri_dark_128["frame"]["projection_hash"])

    def test_02_bound_custom_assets_png_webp_and_multiline_svg_cross_language_parity(self) -> None:
        sk, pk = generate_keypair()
        seed = derive_birth_seed(pk)
        refs = {"crown_pin": RefPoint(name="crown_pin", x=0.0, y=0.72, z=0.2)}

        png_with_uri = bind_custom_asset_carrier(
            seed,
            _MINIMAL_PNG,
            asset_mime="image/png",
            asset_uri="assets/custom_neon.png",
            ref_points=refs,
        )
        png_no_uri = bind_custom_asset_carrier(
            seed,
            _MINIMAL_PNG,
            asset_mime="image/png",
            asset_uri="",
            ref_points=refs,
        )
        webp_data_uri = bind_custom_asset_carrier(
            seed,
            _MINIMAL_WEBP,
            asset_mime="image/webp",
            asset_uri=f"data:image/webp;base64,{base64.b64encode(_MINIMAL_WEBP).decode('ascii')}",
            ref_points=refs,
        )
        svg_no_uri = bind_custom_asset_carrier(
            seed,
            _MULTILINE_SAFE_SVG,
            asset_mime="image/svg+xml",
            asset_uri="",
            ref_points=refs,
        )

        states: list[tuple[str, EmbodimentState, bytes]] = []
        for label, carrier, raw_bytes in (
            ("bound-png-uri", png_with_uri, _MINIMAL_PNG),
            ("bound-png-empty-uri", png_no_uri, _MINIMAL_PNG),
            ("bound-webp-data-uri", webp_data_uri, _MINIMAL_WEBP),
            ("bound-multiline-svg-empty-uri", svg_no_uri, _MULTILINE_SAFE_SVG),
        ):
            cert = sign_certificate(
                sk,
                carrier_kind="bound_asset",
                carrier_hash=carrier.carrier_hash,
                asset_mime=carrier.asset_mime,
            )
            ok, reason = verify_certificate(cert, carrier_bytes=raw_bytes)
            self.assertTrue(ok, f"{label}: {reason}")
            states.append((label, EmbodimentState(certificate=cert, carrier=carrier), raw_bytes))

        cases = [
            {
                "name": label,
                "embodiment": st.to_dict(),
                "physical_state": {"theme": "dark", "viewport_px": 128},
                "hit_probes": [(0.0, 0.0), (0.85, -0.85)],
            }
            for label, st, _ in states
        ]
        outputs = self._assert_py_node_parity(cases)
        by_name = {o["name"]: o for o in outputs}

        for label in by_name:
            self.assertEqual(by_name[label]["frame"]["tier"], "bound_asset", label)

        # PNG with URI renders <image href="assets/custom_neon.png" .../>
        self.assertIn('href="assets/custom_neon.png"', by_name["bound-png-uri"]["svg"])
        # Empty-URI PNG still keeps bound_asset tier and renders fallback box safely
        self.assertNotIn("<image", by_name["bound-png-empty-uri"]["svg"])
        # WebP data URI renders inline image href
        self.assertIn("data:image/webp;base64,", by_name["bound-webp-data-uri"]["svg"])
        # Multi-line raw SVG with empty URI is safely base64-encoded inside <image>, never raw XML markup
        svg_out = by_name["bound-multiline-svg-empty-uri"]["svg"]
        expected_b64 = base64.b64encode(_MULTILINE_SAFE_SVG).decode("ascii")
        self.assertIn(f'href="data:image/svg+xml;base64,{expected_b64}"', svg_out)
        self.assertNotIn("unicode marker", svg_out)

    def test_03_reversible_attachment_algebra_and_4tier_fallback_cross_language_parity(self) -> None:
        pack = _sample_open_pack()
        sk, pk = generate_keypair()
        seed = derive_birth_seed(pk)
        carrier = sample_procedural_carrier(pack, seed, constraints={"shell": "hex_core", "palette": "cobalt"})
        cert = sign_certificate(
            sk,
            carrier_kind="procedural_pack",
            carrier_hash=carrier.carrier_hash,
            pack_id=pack.pack_id,
            constraints_hash=compute_constraints_hash({"shell": "hex_core", "palette": "cobalt"}),
        )
        bare_state = EmbodimentState(certificate=cert, carrier=carrier)
        bare_digest = carrier_identity_digest(bare_state.carrier, seed)
        bare_carrier_dict = bare_state.carrier.to_dict()
        bare_cert_dict = bare_state.certificate.to_dict()

        pin_a = _make_attachment(
            "obj:antenna_01",
            kind="diy.antenna",
            layer_data={"shape": "polygon", "points": [[-0.12, -0.10], [0.12, -0.10], [0.0, 0.22]], "fill": "#ffbe0b"},
            transform=LocalTransform(x=0.0, y=0.05, z=1.0, scale=1.0, rotation_deg=0.0, ref_point="apex"),
        )
        pin_b = _make_attachment(
            "obj:badge_02",
            kind="world.badge",
            layer_data={"shape": "rect", "w": 0.30, "h": 0.20, "fill": "#3a86ff"},
            transform=LocalTransform(x=0.10, y=-0.05, z=2.0, scale=0.8, rotation_deg=15.0, ref_point="rim_east"),
        )

        # Verify resolve_attachment_transform matches ref_point composition
        resolved_a = resolve_attachment_transform(carrier, pin_a)
        self.assertAlmostEqual(resolved_a["x"], 0.0, places=6)
        self.assertAlmostEqual(resolved_a["y"], 0.73, places=6)

        st_1 = attach_object(bare_state, pin_a)
        st_2 = transform_object(
            st_1,
            "obj:antenna_01",
            LocalTransform(x=0.05, y=-0.02, z=1.5, scale=1.25, rotation_deg=-20.0, ref_point="apex"),
        )
        st_3 = attach_object(st_2, pin_b)
        st_4 = detach_object(st_3, "obj:antenna_01")
        st_5 = clear_attachments(st_3)
        st_6 = detach_object(st_4, "obj:badge_02")

        # Strict non-mutation & SHA256(phi_i, g_i) invariance across EVERY step
        for step_name, st in (
            ("bare", bare_state),
            ("attach_a", st_1),
            ("transform_a", st_2),
            ("attach_b", st_3),
            ("detach_a", st_4),
            ("clear", st_5),
            ("detach_all", st_6),
        ):
            self.assertEqual(carrier_identity_digest(st.carrier, seed), bare_digest, step_name)
            self.assertEqual(st.carrier.to_dict(), bare_carrier_dict, step_name)
            self.assertEqual(st.certificate.to_dict(), bare_cert_dict, step_name)

        phys = {"theme": "light", "viewport_px": 128}
        cases = [
            {"name": "alg-bare", "embodiment": bare_state.to_dict(), "physical_state": phys, "hit_probes": [(0.0, 0.73), (0.72, -0.05)]},
            {"name": "alg-attach-a", "embodiment": st_1.to_dict(), "physical_state": phys, "hit_probes": [(0.0, 0.73), (0.0, 0.0)]},
            {"name": "alg-transform-a", "embodiment": st_2.to_dict(), "physical_state": phys, "hit_probes": [(0.05, 0.66), (0.0, 0.0)]},
            {"name": "alg-attach-b", "embodiment": st_3.to_dict(), "physical_state": phys, "hit_probes": [(0.72, -0.05), (0.05, 0.66)]},
            {"name": "alg-detach-a", "embodiment": st_4.to_dict(), "physical_state": phys, "hit_probes": [(0.72, -0.05), (0.05, 0.66)]},
            {"name": "alg-clear", "embodiment": st_5.to_dict(), "physical_state": phys, "hit_probes": [(0.0, 0.73), (0.72, -0.05)]},
            {"name": "alg-detach-all", "embodiment": st_6.to_dict(), "physical_state": phys, "hit_probes": [(0.0, 0.73), (0.72, -0.05)]},
            # Fallback chain tiers 3 & 4
            {"name": "tier-monogram", "embodiment": {"fallback_tier": "monogram", "label": "NE", "seed_hex": seed}, "physical_state": phys, "hit_probes": [(0.0, 0.0)]},
            {"name": "tier-neutral-shell", "embodiment": None, "physical_state": phys, "hit_probes": [(0.0, 0.0)]},
        ]
        outputs = self._assert_py_node_parity(cases)
        by_name = {o["name"]: o for o in outputs}

        # Topmost mounted attachment is hit at its resolved coordinates.
        self.assertEqual(by_name["alg-attach-a"]["hits"][0]["object_id"], "obj:antenna_01")
        self.assertEqual(by_name["alg-attach-b"]["hits"][0]["object_id"], "obj:badge_02")

        # Clearing or detaching all attachments losslessly restores exact base projection_hash & SVG!
        self.assertEqual(by_name["alg-clear"]["frame"]["projection_hash"], by_name["alg-bare"]["frame"]["projection_hash"])
        self.assertEqual(by_name["alg-clear"]["svg"], by_name["alg-bare"]["svg"])
        self.assertEqual(by_name["alg-detach-all"]["frame"]["projection_hash"], by_name["alg-bare"]["frame"]["projection_hash"])
        self.assertEqual(by_name["alg-detach-all"]["svg"], by_name["alg-bare"]["svg"])

        # Fallback tiers match expected hierarchy
        self.assertEqual(FALLBACK_TIERS, ("bound_asset", "procedural_pack", "monogram", "neutral_shell"))
        self.assertEqual(by_name["tier-monogram"]["frame"]["tier"], "monogram")
        self.assertEqual(by_name["tier-neutral-shell"]["frame"]["tier"], "neutral_shell")

        # Transforming a non-existent attachment fails cleanly with AttachmentNotFoundError
        with self.assertRaises(AttachmentNotFoundError):
            transform_object(bare_state, "obj:missing", LocalTransform())

    def test_04_neutral_physics_and_self_observation_closure_loop(self) -> None:
        pack = _sample_open_pack()
        sk, pk = generate_keypair()
        seed = derive_birth_seed(pk)
        carrier = sample_procedural_carrier(pack, seed, constraints={"shell": "hex_core", "palette": "cobalt"})
        cert = sign_certificate(
            sk,
            carrier_kind="procedural_pack",
            carrier_hash=carrier.carrier_hash,
            pack_id=pack.pack_id,
            constraints_hash=compute_constraints_hash({"shell": "hex_core", "palette": "cobalt"}),
        )
        state0 = EmbodimentState(certificate=cert, carrier=carrier)

        phys = PhysicalState(
            active=True,
            activity_level=0.75,
            phase_rad=1.5708,
            motion_dx=0.12,
            motion_dy=-0.08,
            scale_pulse=1.05,
            speaking_amplitude=0.35,
            theme="dark",
            viewport_px=128,
        )
        events_before = [
            {
                "kind": "pointer_contact",
                "x": 0.0,
                "y": 0.0,
                "dx": 0.0,
                "dy": 0.0,
                "dwell_ms": 120.0,
                "target_object_id": None,
                "timestamp": 1796500001.25,
                "source_view": "stage",
            },
            {
                "kind": "pointer_drag",
                "x": 0.0,
                "y": 0.68,
                "dx": 0.04,
                "dy": 0.06,
                "dwell_ms": 240.0,
                "target_object_id": None,
                "timestamp": 1796500002.50,
                "source_view": "stage",
            },
        ]

        # Step 1: self-observation reads (phi_i, W_i=empty, q_i, u)
        # Step 2: agent reacts to contact by mounting a visual object at the observed apex ref_point
        mounted_pin = _make_attachment(
            "obj:self_mounted_star",
            kind="diy.star_marker",
            transform=LocalTransform(x=0.0, y=0.0, z=1.2, scale=1.0, rotation_deg=0.0, ref_point="apex"),
        )
        state1 = attach_object(state0, mounted_pin)
        events_after = [
            {
                "kind": "pointer_dwell",
                "x": 0.0,
                "y": 0.70,
                "dx": 0.0,
                "dy": 0.0,
                "dwell_ms": 800.0,
                "target_object_id": "obj:self_mounted_star",
                "timestamp": 1796500005.0,
                "source_view": "stage",
            },
            {
                "kind": "viewport_focus",
                "x": 0.0,
                "y": 0.0,
                "timestamp": 1796500006.0,
                "source_view": "rail",
            },
        ]

        cases = [
            {
                "name": "self-obs-before-mount",
                "embodiment": state0.to_dict(),
                "physical_state": phys.to_dict(),
                "events": events_before,
                "hit_probes": [(0.0, 0.0), (0.0, 0.70)],
            },
            {
                "name": "self-obs-after-mount",
                "embodiment": state1.to_dict(),
                "physical_state": phys.to_dict(),
                "events": events_after,
                "hit_probes": [(0.0, 0.70)],
            },
        ]
        outputs = self._assert_py_node_parity(cases)
        obs0 = outputs[0]["obs"]
        obs1 = outputs[1]["obs"]

        # Verify self-observation captures (phi_i, W_i, q_i, u) accurately
        self.assertEqual(obs0["pubkey_hex"], pk.hex())
        self.assertEqual(obs0["seed_hex"], seed)
        self.assertEqual(obs0["carrier_digest"], carrier.carrier_hash)
        self.assertEqual(obs0["attachments"], [])
        self.assertEqual(len(obs0["recent_interactions"]), 2)
        self.assertEqual(obs0["recent_interactions"][0]["hit"]["source"], "carrier")

        self.assertEqual(obs1["carrier_digest"], obs0["carrier_digest"])
        self.assertNotEqual(obs1["projection_hash"], obs0["projection_hash"])
        self.assertEqual(len(obs1["attachments"]), 1)
        self.assertEqual(obs1["attachments"][0]["object_id"], "obj:self_mounted_star")
        self.assertEqual(obs1["recent_interactions"][0]["hit"]["object_id"], "obj:self_mounted_star")

        # Verify ZERO forbidden psychological/humanoid field names appear anywhere in self-observation JSON keys
        def _collect_keys(node: object) -> set[str]:
            found: set[str] = set()
            if isinstance(node, dict):
                for k, v in node.items():
                    found.add(k.lower())
                    found.update(_collect_keys(v))
            elif isinstance(node, list):
                for item in node:
                    found.update(_collect_keys(item))
            return found

        self.assertEqual(_collect_keys(obs0) & FORBIDDEN_FIELDS, set())
        self.assertEqual(_collect_keys(obs1) & FORBIDDEN_FIELDS, set())
        self.assertEqual(set(PHYSICAL_EVENT_KINDS), {
            "pointer_contact",
            "pointer_move",
            "pointer_drag",
            "pointer_release",
            "pointer_dwell",
            "viewport_focus",
        })

    def test_05_adversarial_crypto_xss_neutrality_and_bounds_rejection(self) -> None:
        # 5a. Independent RFC 8032 Ed25519 bidirectional verification against Node's OpenSSL node:crypto
        sk, pk = generate_keypair()
        seed = derive_birth_seed(pk)
        carrier = bind_custom_asset_carrier(seed, _MINIMAL_PNG, asset_mime="image/png", asset_uri="assets/a.png")
        cert = sign_certificate(sk, carrier_kind="bound_asset", carrier_hash=carrier.carrier_hash, asset_mime="image/png")

        crypto_script = r"""
const crypto = require("node:crypto");
const req = JSON.parse(process.argv[1]);
const spkiPrefix = Buffer.from("302a300506032b6570032100", "hex");
const pubKey = crypto.createPublicKey({
  key: Buffer.concat([spkiPrefix, Buffer.from(req.pub, "hex")]),
  format: "der",
  type: "spki",
});
const pySigValidInNode = crypto.verify(null, Buffer.from(req.msg, "hex"), pubKey, Buffer.from(req.sig, "hex"));
const { publicKey, privateKey } = crypto.generateKeyPairSync("ed25519");
const nodePub = publicKey.export({ format: "der", type: "spki" }).subarray(-32);
const nodeSeed = privateKey.export({ format: "der", type: "pkcs8" }).subarray(-32);
const nodeMsg = Buffer.from("m2-cold-acceptance-rfc8032", "utf8");
const nodeSig = crypto.sign(null, nodeMsg, privateKey);
process.stdout.write(JSON.stringify({
  pySigValidInNode,
  nodePub: nodePub.toString("hex"),
  nodeSeed: nodeSeed.toString("hex"),
  nodeMsg: nodeMsg.toString("hex"),
  nodeSig: nodeSig.toString("hex"),
}));
"""
        msg = b"ghost-bot-v2:m2:e2e-ed25519-check"
        sig = ed25519_sign(sk, msg)
        proc = subprocess.run(
            [_node_bin(), "-e", crypto_script, json.dumps({"pub": pk.hex(), "msg": msg.hex(), "sig": sig.hex()})],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        cres = json.loads(proc.stdout)
        self.assertTrue(cres["pySigValidInNode"])
        self.assertEqual(public_key_from_seed(bytes.fromhex(cres["nodeSeed"])), bytes.fromhex(cres["nodePub"]))
        self.assertEqual(ed25519_sign(bytes.fromhex(cres["nodeSeed"]), bytes.fromhex(cres["nodeMsg"])), bytes.fromhex(cres["nodeSig"]))
        self.assertTrue(ed25519_verify(bytes.fromhex(cres["nodePub"]), bytes.fromhex(cres["nodeMsg"]), bytes.fromhex(cres["nodeSig"])))

        # 5b. 100% offline certificate tampering rejection
        base_cert = cert.to_dict()
        _, other_pk = generate_keypair()
        flipped_sig = ("0" if base_cert["signature_hex"][0] != "0" else "1") + base_cert["signature_hex"][1:]
        tamper_cases = [
            ("tampered_pubkey", {**base_cert, "pubkey_hex": other_pk.hex()}, _MINIMAL_PNG),
            ("tampered_seed", {**base_cert, "seed_hex": derive_birth_seed(other_pk)}, _MINIMAL_PNG),
            ("tampered_carrier_hash", {**base_cert, "carrier_hash": hashlib.sha256(b"fake").hexdigest()}, _MINIMAL_PNG),
            ("tampered_asset_mime", {**base_cert, "asset_mime": "image/webp"}, _MINIMAL_PNG),
            ("tampered_signature", {**base_cert, "signature_hex": flipped_sig}, _MINIMAL_PNG),
            ("swapped_asset_bytes", base_cert, _MINIMAL_WEBP),
        ]
        for label, bad_cert, raw_bytes in tamper_cases:
            ok, _ = verify_certificate(bad_cert, carrier_bytes=raw_bytes)
            self.assertFalse(ok, f"tamper case should be rejected: {label}")

        # 5c. 100% XSS / dangerous SVG / external href rejection in embodiment.py
        evil_svgs = [
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg">\n  <script>alert(1)</script>\n</svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"\n  onload\n="alert(1)"><circle r="1"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><div/></foreignObject></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><image href="https://evil.example/a.png"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)"><circle r="1"/></a></svg>',
        ]
        for evil in evil_svgs:
            with self.assertRaises(ValueError, msg=f"embodiment.py should reject {evil!r}"):
                bind_custom_asset_carrier(seed, evil, asset_mime="image/svg+xml")

        # 5d. 100% XSS, forbidden psychological/humanoid fields, and out-of-bounds rejection in BOTH Python and Node
        valid_state_dict = EmbodimentState(certificate=cert, carrier=carrier).to_dict()
        reject_cases: list[dict] = []

        # XSS in layer data (including multiline script/handler/foreignObject)
        for idx, payload in enumerate(
            (
                "<svg>\n<script>alert(1)</script>\n</svg>",
                "<svg\n  onclick\n='x()'/>",
                "<svg><foreignObject><div/></foreignObject></svg>",
                "javascript\n:alert(1)",
                "data\t:\ttext/html,<b>x</b>",
            )
        ):
            bad_emb = copy.deepcopy(valid_state_dict)
            bad_emb["carrier"]["layers"][0]["data"]["svg"] = payload
            reject_cases.append({"name": f"xss-data-{idx}", "target": "project", "embodiment": bad_emb})

        # Forbidden psychological/humanoid fields in PhysicalState and PhysicalEvent
        for field_name in sorted(FORBIDDEN_FIELDS):
            reject_cases.append({"name": f"phys-forbidden-{field_name}", "target": "physical_state", "payload": {field_name: 1}})
            reject_cases.append(
                {
                    "name": f"event-forbidden-{field_name}",
                    "target": "physical_event",
                    "payload": {"kind": "pointer_contact", "x": 0.0, "y": 0.0, "timestamp": 1.0, field_name: "x"},
                }
            )

        # Out-of-bounds physical state & attachment transforms
        reject_cases.append({"name": "phys-viewport-too-small", "target": "physical_state", "payload": {"viewport_px": 8}})
        reject_cases.append({"name": "phys-scale-pulse-oob", "target": "physical_state", "payload": {"scale_pulse": 2.0}})
        bad_att_emb = copy.deepcopy(valid_state_dict)
        bad_att_emb["attachments"] = [
            {
                "object_id": "bad",
                "visual_hash": "a" * 64,
                "kind": "pin",
                "layer": {"id": "l1", "kind": "primitive", "z": 0.0, "data": {"shape": "circle", "r": 0.2}},
                "transform": {"x": 0.0, "y": 0.0, "z": 1.0, "scale": 5.0, "rotation_deg": 0.0, "ref_point": None},
                "owner": "a",
                "version": 1,
            }
        ]
        reject_cases.append({"name": "att-scale-oob", "target": "project", "embodiment": bad_att_emb})

        # Verify Python rejects 100%
        for rc in reject_cases:
            with self.assertRaises(ValueError, msg=f"Python should reject {rc['name']}"):
                if rc["target"] == "project":
                    project_embodiment(rc["embodiment"], rc.get("physical_state"))
                elif rc["target"] == "physical_state":
                    validate_physical_state(rc["payload"])
                elif rc["target"] == "physical_event":
                    validate_physical_event(rc["payload"])

        # Verify Node rejects 100%
        node_reject = _run_node_bridge({"op": "expect_rejects", "cases": reject_cases})
        for outcome in node_reject["outcomes"]:
            self.assertTrue(outcome["rejected"], f"Node should reject {outcome['name']}")

        # Verify newline-injected URI inside data.uri is NOT emitted as <image href="..."> in either runtime
        newline_uri_emb = copy.deepcopy(valid_state_dict)
        newline_uri_emb["carrier"]["layers"][0]["data"]["uri"] = "https://example.com/a\nb.png"
        out_nl = self._assert_py_node_parity(
            [{"name": "newline-uri-blocked", "embodiment": newline_uri_emb, "physical_state": {"viewport_px": 128}}]
        )
        self.assertNotIn("<image", out_nl[0]["svg"])

        # Verify LocalTransform & RefPoint bounds in embodiment.py
        for bad_kwargs in (
            {"x": 1.5},
            {"y": -1.5},
            {"scale": 0.0},
            {"scale": 4.1},
            {"x": math.nan},
            {"rotation_deg": math.inf},
        ):
            with self.assertRaises(ValueError):
                LocalTransform(**bad_kwargs)

    def test_06_axiom2_static_purity_and_public_api_exports(self) -> None:
        # 6a. Public package exports preserve v1 AND expose M2A + M2B cleanly
        expected_exports = {
            # v1 preserved
            "CharacterManifest",
            "compile_frame",
            "load_charpack",
            "verify_charpack",
            # M2A
            "EMBODIMENT_SCHEMA",
            "IdentityCertificate",
            "BaseCarrier",
            "VisualPackManifest",
            "VisualLayer",
            "RefPoint",
            "LocalTransform",
            "VisualAttachment",
            "EmbodimentState",
            "generate_keypair",
            "derive_birth_seed",
            "sign_certificate",
            "verify_certificate",
            "sample_procedural_carrier",
            "bind_custom_asset_carrier",
            "attach_object",
            "transform_object",
            "detach_object",
            "clear_attachments",
            # M2B
            "PROJECTION_SCHEMA",
            "SELF_OBS_SCHEMA",
            "PhysicalState",
            "project_embodiment",
            "render_svg_preview",
            "hit_test_projection",
            "build_self_observation",
            "validate_physical_state",
            "validate_physical_event",
        }
        missing = expected_exports - set(harness_avatar.__all__)
        self.assertEqual(missing, set(), f"Missing public exports in harness_avatar.__all__: {sorted(missing)}")
        for sym in expected_exports:
            self.assertTrue(hasattr(harness_avatar, sym), f"Missing attribute harness_avatar.{sym}")

        # 6b. Static AST purity: zero network, zero LLM, zero external dependencies in embodiment.py & projection.py
        forbidden_imports = {
            "urllib",
            "http",
            "socket",
            "ssl",
            "requests",
            "httpx",
            "aiohttp",
            "openai",
            "anthropic",
            "subprocess",
        }
        for py_file in (EMBODIMENT_PY, PROJECTION_PY):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imported.add(node.module.split(".")[0])
            self.assertEqual(imported & forbidden_imports, set(), f"Forbidden imports in {py_file.name}: {imported & forbidden_imports}")
            self.assertTrue(imported <= set(sys.stdlib_module_names), f"Non-stdlib imports in {py_file.name}: {imported - set(sys.stdlib_module_names)}")

        # projection.py must have zero clock/randomness imports
        proj_tree = ast.parse(PROJECTION_PY.read_text(encoding="utf-8"), filename=str(PROJECTION_PY))
        proj_imports = {
            alias.name.split(".")[0]
            for node in ast.walk(proj_tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module.split(".")[0]
            for node in ast.walk(proj_tree)
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
        }
        self.assertEqual(proj_imports & {"time", "datetime", "random", "secrets", "os"}, set())

        # embodiment_runtime.mjs must have zero imports, zero fetch/network, zero clock/randomness
        js_src = RUNTIME_MJS.read_text(encoding="utf-8")
        for banned_token in ("import ", "require(", "fetch(", "XMLHttpRequest", "WebSocket", "Date.", "Math.random", "Math.sin", "Math.cos"):
            self.assertNotIn(banned_token, js_src, f"Forbidden token {banned_token!r} in embodiment_runtime.mjs")


if __name__ == "__main__":
    unittest.main()
