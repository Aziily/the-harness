"""Contract and regression tests for packages/avatar (Character & Embodiment Protocol v0.1)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from harness_avatar import (  # noqa: E402
    ACTIVITIES,
    CONTEXT_MODES,
    FALLBACK_CHAIN,
    FORBIDDEN_EVENT_FIELDS,
    GESTURES,
    MOODS,
    NEUTRAL_EVENT_KINDS,
    NEUTRAL_EVENT_REGIONS,
    PROPRIOCEPTION_MAX_CHARS,
    PROTOCOL_VERSION,
    BodyGesture,
    BodyState,
    CharacterManifest,
    CompiledTargetFrame,
    IdentityDNA,
    MutableSlots,
    NeutralInteractionEvent,
    TargetArtifact,
    VisualAnchor,
    compile_avatar_25d,
    compile_frame,
    compile_live2d,
    compile_model_3d,
    compile_sprite_2d,
    compute_bytes_sha256,
    compute_file_sha256,
    load_charpack,
    pack_charpack,
    proprioception_summary,
    select_target,
    update_slots,
    validate_interaction_event,
    validate_manifest_dict,
    verify_charpack,
)


def _build_sample_charpack(
    root: Path,
    *,
    drifted_targets: set[str] | None = None,
    include_targets: tuple[str, ...] = ("model_3d", "live2d", "avatar_25d", "sprite_2d"),
    extra_manifest_overrides: dict | None = None,
) -> tuple[Path, str]:
    drifted_targets = drifted_targets or set()
    root.mkdir(parents=True, exist_ok=True)
    anchor_bytes = b"\x89PNG\r\n\x1a\nfake-anchor-image-bytes-v1"
    anchor_rel = "anchor/front.png"
    anchor_path = root / "anchor" / "front.png"
    anchor_path.parent.mkdir(parents=True, exist_ok=True)
    anchor_path.write_bytes(anchor_bytes)
    anchor_sha = compute_bytes_sha256(anchor_bytes)

    side_path = root / "anchor" / "side.png"
    side_path.write_bytes(b"\x89PNG\r\n\x1a\nfake-side-view")

    stale_sha = "0" * 64
    target_files = {
        "model_3d": ("targets/model_3d/neon.vrm", b"vrm-binary-stub"),
        "live2d": ("targets/live2d/neon.model3.json", b'{"Version": 3}'),
        "avatar_25d": ("targets/avatar_25d/rig.json", b'{"layers": ["head", "eyes"]}'),
        "sprite_2d": ("targets/sprite_2d/sheet.png", b"\x89PNG\r\n\x1a\nsprite-sheet"),
    }

    targets_manifest: dict[str, dict] = {}
    for target_name in include_targets:
        rel, raw = target_files[target_name]
        fpath = root.joinpath(*rel.split("/"))
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_bytes(raw)
        targets_manifest[target_name] = {
            "entry": rel,
            "derived_from_anchor_sha256": stale_sha if target_name in drifted_targets else anchor_sha,
            "sha256": compute_bytes_sha256(raw),
            "capabilities": ["gaze", "blink"],
            "license": "Apache-2.0",
            "source": "internal-test-fixture",
        }

    manifest = {
        "protocol_version": PROTOCOL_VERSION,
        "dna": {
            "id": "neon",
            "name": "Neon",
            "archetype": "field-researcher",
            "palette": {
                "primary": "#18222F",
                "secondary": "#2B3A4D",
                "accent": "#3DD6C6",
            },
            "silhouette": "short-bob-jacket-compact",
            "traits_visual": ["teal-accent-pin", "round-glasses"],
            "proportions": {"head_ratio": 0.22, "height_scale": 1.0},
            "monogram": "NE",
        },
        "anchor": {
            "path": anchor_rel,
            "sha256": anchor_sha,
            "mime": "image/png",
            "width": 512,
            "height": 512,
            "style_tag": "cel-flat-v1",
            "views": {"side": "anchor/side.png"},
        },
        "slots": {
            "outfit": "lab-coat",
            "accessories": ["visor"],
            "held_item": "notebook",
            "status_badge": "focus",
            "theme_accent": "#3DD6C6",
        },
        "targets": targets_manifest,
    }
    if extra_manifest_overrides:
        manifest.update(extra_manifest_overrides)
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return root, anchor_sha


class SchemaFilesTests(unittest.TestCase):
    def test_json_schemas_exist_and_align_with_constants(self):
        manifest_schema_path = PACKAGE_ROOT / "schemas" / "character.manifest.schema.json"
        body_schema_path = PACKAGE_ROOT / "schemas" / "body.protocol.schema.json"
        self.assertTrue(manifest_schema_path.is_file())
        self.assertTrue(body_schema_path.is_file())

        manifest_schema = json.loads(manifest_schema_path.read_text(encoding="utf-8"))
        body_schema = json.loads(body_schema_path.read_text(encoding="utf-8"))

        self.assertEqual(manifest_schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(manifest_schema["properties"]["protocol_version"]["const"], PROTOCOL_VERSION)
        self.assertEqual(set(manifest_schema["required"]), {"protocol_version", "dna", "anchor", "slots", "targets"})

        defs = body_schema["$defs"]
        self.assertEqual(tuple(defs["Mood"]["enum"]), MOODS)
        self.assertEqual(tuple(defs["Activity"]["enum"]), ACTIVITIES)
        self.assertEqual(tuple(defs["ContextMode"]["enum"]), CONTEXT_MODES)
        self.assertEqual(tuple(defs["GestureKind"]["enum"]), GESTURES)
        self.assertEqual(tuple(defs["TargetName"]["enum"]), FALLBACK_CHAIN)
        self.assertEqual(tuple(defs["NeutralInteractionEvent"]["properties"]["kind"]["enum"]), NEUTRAL_EVENT_KINDS)
        self.assertEqual(tuple(defs["NeutralInteractionEvent"]["properties"]["region"]["enum"]), NEUTRAL_EVENT_REGIONS)
        self.assertFalse(defs["NeutralInteractionEvent"]["additionalProperties"])


class BundleIntegrityAndSecurityTests(unittest.TestCase):
    def test_directory_and_zip_roundtrip_is_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pack_dir, anchor_sha = _build_sample_charpack(base / "neon.charpack")

            report = verify_charpack(pack_dir)
            self.assertTrue(report.ok, report.errors)
            self.assertTrue(report.clean)
            self.assertEqual(report.drifted_targets, ())
            self.assertEqual(report.source_kind, "directory")

            loaded_dir = load_charpack(pack_dir)
            self.assertEqual(loaded_dir.manifest.dna.id, "neon")
            self.assertEqual(compute_bytes_sha256(loaded_dir.read_asset("anchor/front.png")), anchor_sha)

            zip1 = pack_charpack(pack_dir, base / "out1.charpack")
            zip2 = pack_charpack(pack_dir, base / "out2.charpack")
            self.assertEqual(compute_file_sha256(zip1), compute_file_sha256(zip2))

            zip_report = verify_charpack(zip1)
            self.assertTrue(zip_report.ok, zip_report.errors)
            self.assertTrue(zip_report.clean)
            self.assertEqual(zip_report.source_kind, "archive")

            loaded_zip = load_charpack(zip1)
            self.assertEqual(loaded_zip.manifest.to_dict(), loaded_dir.manifest.to_dict())
            self.assertEqual(loaded_zip.read_asset("anchor/front.png"), loaded_dir.read_asset("anchor/front.png"))

    def test_anchor_sha256_mismatch_fails_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            pack_dir, _ = _build_sample_charpack(Path(tmp) / "tampered.charpack")
            (pack_dir / "anchor" / "front.png").write_bytes(b"corrupted-anchor-bytes")

            report = verify_charpack(pack_dir)
            self.assertFalse(report.ok)
            self.assertTrue(any("anchor sha256 mismatch" in err for err in report.errors))
            with self.assertRaises(ValueError):
                load_charpack(pack_dir)

    def test_target_drift_detected_and_strict_mode_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            pack_dir, _ = _build_sample_charpack(Path(tmp) / "drifted.charpack", drifted_targets={"model_3d", "live2d"})

            report = verify_charpack(pack_dir)
            self.assertTrue(report.ok)
            self.assertFalse(report.clean)
            self.assertEqual(report.drifted_targets, ("live2d", "model_3d"))
            self.assertEqual(len(report.warnings), 2)

            strict_report = verify_charpack(pack_dir, fail_on_drift=True)
            self.assertFalse(strict_report.ok)
            self.assertTrue(any("drifted target(s)" in err for err in strict_report.errors))

    def test_rejects_zip_path_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pack_dir, _ = _build_sample_charpack(base / "src.charpack")
            manifest_bytes = (pack_dir / "manifest.json").read_bytes()
            anchor_bytes = (pack_dir / "anchor" / "front.png").read_bytes()

            bad_traversal_zip = base / "traversal.charpack"
            with zipfile.ZipFile(bad_traversal_zip, "w") as zf:
                zf.writestr("manifest.json", manifest_bytes)
                zf.writestr("anchor/front.png", anchor_bytes)
                zf.writestr("../escape.txt", b"boom")
            rep = verify_charpack(bad_traversal_zip)
            self.assertFalse(rep.ok)
            self.assertTrue(any("unsafe path entry" in e for e in rep.errors))

            bad_symlink_zip = base / "symlink.charpack"
            with zipfile.ZipFile(bad_symlink_zip, "w") as zf:
                zf.writestr("manifest.json", manifest_bytes)
                zf.writestr("anchor/front.png", anchor_bytes)
                link_info = zipfile.ZipInfo("anchor/evil_link.png")
                link_info.create_system = 3
                link_info.external_attr = (0o120777 << 16)
                zf.writestr(link_info, "/etc/passwd")
            rep2 = verify_charpack(bad_symlink_zip)
            self.assertFalse(rep2.ok)
            self.assertTrue(any("symlink entry is forbidden" in e for e in rep2.errors))

    def test_rejects_secrets_and_private_paths_in_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            pack_dir, _ = _build_sample_charpack(Path(tmp) / "hygiene.charpack")
            raw = json.loads((pack_dir / "manifest.json").read_text(encoding="utf-8"))

            secret_manifest = json.loads(json.dumps(raw))
            secret_manifest["targets"]["live2d"]["source"] = "sk-proj1234567890abcdefghijklmnop"
            with self.assertRaisesRegex(ValueError, "secret pattern"):
                validate_manifest_dict(secret_manifest)

            path_manifest = json.loads(json.dumps(raw))
            path_manifest["targets"]["live2d"]["source"] = "C:\\Users\\alice\\private\\rig.json"
            with self.assertRaisesRegex(ValueError, "private local path"):
                validate_manifest_dict(path_manifest)

            unix_path_manifest = json.loads(json.dumps(raw))
            unix_path_manifest["dna"]["silhouette"] = "/Users/alice/avatar"
            with self.assertRaisesRegex(ValueError, "private local path"):
                validate_manifest_dict(unix_path_manifest)

    def test_update_slots_mutates_only_slots_and_preserves_dna_and_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            pack_dir, _ = _build_sample_charpack(Path(tmp) / "slots.charpack")
            before = load_charpack(pack_dir).manifest.to_dict()
            before_dna = json.dumps(before["dna"], sort_keys=True)
            before_anchor = json.dumps(before["anchor"], sort_keys=True)

            updated = update_slots(
                pack_dir,
                outfit="winter-parka",
                accessories=("scarf", "earmuffs"),
                held_item="mug",
                status_badge="reading",
                theme_accent="#60A5FA",
            )
            self.assertEqual(updated.slots.outfit, "winter-parka")
            self.assertEqual(updated.slots.accessories, ("scarf", "earmuffs"))
            self.assertEqual(updated.slots.held_item, "mug")
            self.assertEqual(updated.slots.status_badge, "reading")
            self.assertEqual(updated.slots.theme_accent, "#60A5FA")

            reloaded = load_charpack(pack_dir).manifest.to_dict()
            self.assertEqual(json.dumps(reloaded["dna"], sort_keys=True), before_dna)
            self.assertEqual(json.dumps(reloaded["anchor"], sort_keys=True), before_anchor)

            with self.assertRaisesRegex(ValueError, "mutable slot fields"):
                update_slots(pack_dir, dna={"id": "hijacked"})


class ProtocolTargetsAndGuardsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.pack_dir, self.anchor_sha = _build_sample_charpack(Path(self._tmp.name) / "neon.charpack")
        self.manifest = load_charpack(self.pack_dir).manifest

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_deterministic_fallback_chain_and_drift_skipping(self):
        # Full targets available -> picks highest in FALLBACK_CHAIN (model_3d).
        sel = select_target(self.manifest)
        self.assertEqual(sel.target, "model_3d")
        self.assertEqual(sel.reason, "highest_available_target")
        self.assertEqual(sel.drifted_skipped, ())

        # Respect supported_targets subset.
        sel2 = select_target(self.manifest, supported_targets=("avatar_25d", "sprite_2d", "monogram"))
        self.assertEqual(sel2.target, "avatar_25d")

        # Respect explicit prefer.
        sel3 = select_target(self.manifest, prefer="sprite_2d")
        self.assertEqual(sel3.target, "sprite_2d")
        self.assertEqual(sel3.reason, "preferred")

        # Skip drifted targets automatically unless allow_drifted=True.
        drifted_dir, _ = _build_sample_charpack(
            Path(self._tmp.name) / "drifted.charpack",
            drifted_targets={"model_3d", "live2d"},
        )
        drifted_manifest = load_charpack(drifted_dir).manifest
        sel4 = select_target(drifted_manifest)
        self.assertEqual(sel4.target, "avatar_25d")
        self.assertEqual(sel4.drifted_skipped, ("model_3d", "live2d"))

        sel5 = select_target(drifted_manifest, allow_drifted=True)
        self.assertEqual(sel5.target, "model_3d")
        self.assertEqual(sel5.reason, "drifted_allowed")

        # When all compiled targets are drifted, degrade cleanly to anchor_image, then monogram.
        all_drifted_dir, _ = _build_sample_charpack(
            Path(self._tmp.name) / "all_drifted.charpack",
            drifted_targets={"model_3d", "live2d", "avatar_25d", "sprite_2d"},
        )
        all_drifted = load_charpack(all_drifted_dir).manifest
        sel6 = select_target(all_drifted)
        self.assertEqual(sel6.target, "anchor_image")
        self.assertEqual(sel6.reason, "fallback_after_drift")

        sel7 = select_target(all_drifted, supported_targets=("live2d", "monogram"))
        self.assertEqual(sel7.target, "monogram")
        self.assertEqual(sel7.reason, "fallback_after_drift")

    def test_all_four_compilers_and_frame_roundtrip(self):
        state = BodyState(
            mood="curious",
            intensity=0.8,
            energy=0.75,
            activity="speaking",
            context_mode="talk",
            gaze=(0.4, -0.2),
            speaking=True,
            mouth_open=0.6,
        )
        gesture = BodyGesture(kind="tilt", duration_ms=500, intensity=0.7)

        p25 = compile_avatar_25d(state, gesture=gesture, slots=self.manifest.slots)
        self.assertEqual(
            set(p25.keys()),
            {
                "head_tilt_deg",
                "eye_open",
                "brow_lift",
                "mouth_shape",
                "mouth_open",
                "blush",
                "breath_rate_hz",
                "gaze_x",
                "gaze_y",
                "layer_slots",
            },
        )
        self.assertEqual(p25["mouth_shape"], "open")

        l2d = compile_live2d(state, gesture=gesture, slots=self.manifest.slots)
        self.assertEqual(
            set(l2d.keys()),
            {
                "ParamAngleX",
                "ParamAngleY",
                "ParamAngleZ",
                "ParamEyeLOpen",
                "ParamEyeROpen",
                "ParamEyeBallX",
                "ParamEyeBallY",
                "ParamBrowLY",
                "ParamBrowRY",
                "ParamMouthForm",
                "ParamMouthOpenY",
                "ParamBreath",
                "ParamBodyAngleX",
            },
        )

        sp = compile_sprite_2d(state, gesture=gesture, slots=self.manifest.slots)
        self.assertEqual(sp["clip"], "gesture_tilt")
        self.assertEqual(sp["facing"], "right")
        self.assertEqual(sp["emote_bubble"], "curious")

        m3d = compile_model_3d(state, gesture=gesture, slots=self.manifest.slots)
        self.assertEqual(m3d["posture"], "conversing")
        self.assertEqual(m3d["aa"], 0.6)

        frame = compile_frame(self.manifest, state, gesture=gesture, prefer="live2d")
        self.assertEqual(frame.target, "live2d")
        restored = CompiledTargetFrame.from_dict(frame.to_dict())
        self.assertEqual(restored.to_dict(), frame.to_dict())

    def test_neutral_event_guard_rejects_prescriptive_fields(self):
        good = validate_interaction_event(
            {
                "kind": "pointer_tap",
                "region": "head",
                "timestamp": 1796890000.5,
                "source_view": "talk",
            }
        )
        self.assertEqual(good.kind, "pointer_tap")
        self.assertEqual(good.region, "head")

        for forbidden_key in ("emotion", "affection", "dialogue", "forced_reaction", "script"):
            self.assertIn(forbidden_key, FORBIDDEN_EVENT_FIELDS)
            with self.assertRaisesRegex(ValueError, "zero-forced-acting"):
                validate_interaction_event(
                    {
                        "kind": "pointer_tap",
                        "region": "head",
                        "timestamp": 1796890000.5,
                        "source_view": "talk",
                        forbidden_key: "blush-and-say-hi",
                    }
                )

    def test_proprioception_summary_respects_token_budget_and_neutrality(self):
        state = BodyState(mood="focused", intensity=0.65, energy=0.8, activity="working", context_mode="work")
        events = [
            NeutralInteractionEvent(kind="pointer_hover", region="badge", timestamp=1.0, source_view="work"),
            NeutralInteractionEvent(kind="proximity_enter", region="near", timestamp=2.0, source_view="world"),
            NeutralInteractionEvent(kind="pointer_tap", region="head", timestamp=3.0, source_view="talk"),
            NeutralInteractionEvent(kind="viewport_focus", region="canvas", timestamp=4.0, source_view="talk"),
        ]
        summary = proprioception_summary(self.manifest, state, active_target="avatar_25d", recent_events=events)
        line = summary.to_prompt_line()
        self.assertLessEqual(len(line), PROPRIOCEPTION_MAX_CHARS)
        self.assertTrue(line.startswith("[body id=neon target=avatar_25d mode=work "))
        self.assertTrue(line.endswith("]"))
        self.assertIn("cues=proximity_enter@near,pointer_tap@head,viewport_focus@canvas", line)
        self.assertEqual(len(summary.recent_events), 3)

        # Even with maximum-length fields, the line strictly stays <= 220 chars.
        long_manifest = CharacterManifest(
            dna=IdentityDNA(
                id="a" * 64,
                name="Long",
                archetype="tester",
                palette={"primary": "#111111", "secondary": "#222222", "accent": "#333333"},
                silhouette="compact",
                traits_visual=(),
                proportions={"head_ratio": 0.2},
                monogram="LN",
            ),
            anchor=VisualAnchor(
                path="anchor/a.png",
                sha256="a" * 64,
                mime="image/png",
                width=64,
                height=64,
                style_tag="flat",
            ),
            slots=MutableSlots(outfit="o" * 64, status_badge="b" * 32),
            targets={},
        )
        long_summary = proprioception_summary(long_manifest, state, recent_events=events)
        self.assertLessEqual(len(long_summary.to_prompt_line()), PROPRIOCEPTION_MAX_CHARS)

    def test_python_and_js_runtime_exact_parity(self):
        node = os.environ.get("HARNESS_TEST_NODE") or shutil.which("node")
        if not node:
            self.skipTest("node binary not available for Python<->JS parity verification")

        runtime_js = PACKAGE_ROOT / "runtime" / "body_runtime.js"
        self.assertTrue(runtime_js.is_file())

        vectors = [
            {
                "state": BodyState(
                    mood="curious",
                    intensity=0.75,
                    energy=0.85,
                    activity="thinking",
                    context_mode="talk",
                    gaze=(0.35, -0.15),
                    speaking=False,
                    mouth_open=0.0,
                ),
                "gesture": BodyGesture(kind="tilt", duration_ms=400, intensity=0.6),
                "prefer": "avatar_25d",
            },
            {
                "state": BodyState(
                    mood="skeptical",
                    intensity=0.9,
                    energy=0.45,
                    activity="listening",
                    context_mode="work",
                    gaze=(-0.6, 0.25),
                    speaking=False,
                    mouth_open=0.1,
                ),
                "gesture": BodyGesture(kind="shrug", duration_ms=600, intensity=0.8),
                "prefer": "live2d",
            },
            {
                "state": BodyState(
                    mood="amused",
                    intensity=0.8,
                    energy=0.95,
                    activity="exploring",
                    context_mode="world",
                    gaze=(0.8, 0.1),
                    speaking=True,
                    mouth_open=0.0,
                ),
                "gesture": BodyGesture(kind="celebrate", duration_ms=700, intensity=0.9),
                "prefer": "sprite_2d",
            },
            {
                "state": BodyState(
                    mood="tired",
                    intensity=0.7,
                    energy=0.2,
                    activity="resting",
                    context_mode="compact",
                    gaze=(0.0, -0.5),
                    speaking=True,
                    mouth_open=0.42,
                ),
                "gesture": BodyGesture(kind="sigh", duration_ms=800, intensity=0.5),
                "prefer": "model_3d",
            },
            {
                "state": BodyState(mood="warm", intensity=0.5, energy=0.6, activity="idle", context_mode="talk"),
                "gesture": None,
                "prefer": "anchor_image",
            },
            {
                "state": BodyState(mood="proud", intensity=1.0, energy=1.0, activity="working", context_mode="work"),
                "gesture": BodyGesture(kind="blink", duration_ms=150, intensity=1.0),
                "prefer": "monogram",
            },
            # Half-way rounding boundary cases (must match half-up identically in Python and JS).
            {
                "state": BodyState(mood="neutral", intensity=0.125, energy=0.375, activity="idle", context_mode="talk"),
                "gesture": None,
                "prefer": "avatar_25d",
                "expected_prop_tokens": ("mood=neutral(0.13)", "energy=0.38"),
            },
            {
                "state": BodyState(mood="neutral", intensity=0.625, energy=0.875, activity="idle", context_mode="talk"),
                "gesture": None,
                "prefer": "avatar_25d",
                "expected_prop_tokens": ("mood=neutral(0.63)", "energy=0.88"),
            },
            {
                "state": BodyState(mood="neutral", intensity=0.145, energy=0.255, activity="idle", context_mode="talk"),
                "gesture": None,
                "prefer": "avatar_25d",
                "expected_prop_tokens": ("mood=neutral(0.15)", "energy=0.26"),
            },
            {
                "state": BodyState(mood="neutral", intensity=0.995, energy=0.005, activity="idle", context_mode="talk"),
                "gesture": None,
                "prefer": "avatar_25d",
                "expected_prop_tokens": ("mood=neutral(1.00)", "energy=0.01"),
            },
        ]

        sample_events = [
            {"kind": "pointer_tap", "region": "head", "timestamp": 1700000001, "source_view": "talk"},
            {"kind": "proximity_enter", "region": "near", "timestamp": 1700000002, "source_view": "world"},
        ]

        rounding_sweep = [k / 1000.0 for k in range(0, 1001, 5)] + [1.0 / 3.0, 2.0 / 3.0, 1.0 / 7.0]
        payload = {
            "manifest": self.manifest.to_dict(),
            "events": sample_events,
            "vectors": [
                {
                    "state": v["state"].to_dict(),
                    "gesture": v["gesture"].to_dict() if v["gesture"] is not None else None,
                    "prefer": v["prefer"],
                }
                for v in vectors
            ],
            "rounding_sweep": rounding_sweep,
        }

        js_script = (
            "import { compileFrame, proprioceptionLine } from "
            + json.dumps(runtime_js.as_uri())
            + ";\n"
            "const chunks = [];\n"
            "for await (const chunk of process.stdin) chunks.push(chunk);\n"
            "const input = JSON.parse(Buffer.concat(chunks).toString('utf8'));\n"
            "const vectors = input.vectors.map((v) => {\n"
            "  const frame = compileFrame(input.manifest, v.state, { gesture: v.gesture, prefer: v.prefer });\n"
            "  const prop = proprioceptionLine(input.manifest, v.state, { activeTarget: frame.target, recentEvents: input.events });\n"
            "  return { frame, prop };\n"
            "});\n"
            "const sweep = input.rounding_sweep.map((val) =>\n"
            "  proprioceptionLine(input.manifest, { mood: 'neutral', intensity: val, energy: val }, { activeTarget: 'avatar_25d' })\n"
            ");\n"
            "process.stdout.write(JSON.stringify({ vectors, sweep }));\n"
        )
        proc = subprocess.run(
            [node, "--input-type=module", "-e", js_script],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        js_payload = json.loads(proc.stdout)
        js_results = js_payload["vectors"]
        js_sweep = js_payload["sweep"]
        self.assertEqual(len(js_results), len(vectors))
        self.assertEqual(len(js_sweep), len(rounding_sweep))

        for idx, (vec, js_res) in enumerate(zip(vectors, js_results)):
            py_frame = compile_frame(self.manifest, vec["state"], gesture=vec["gesture"], prefer=vec["prefer"]).to_dict()
            py_prop = proprioception_summary(
                self.manifest,
                vec["state"],
                active_target=py_frame["target"],
                recent_events=sample_events,
            ).to_prompt_line()
            self.assertEqual(py_frame, js_res["frame"], f"frame mismatch on parity vector {idx} ({vec['prefer']})")
            self.assertEqual(py_prop, js_res["prop"], f"proprioception mismatch on parity vector {idx}")
            for token in vec.get("expected_prop_tokens", ()):
                self.assertIn(token, py_prop, f"missing expected token {token!r} in {py_prop!r}")

        for val, js_line in zip(rounding_sweep, js_sweep):
            py_line = proprioception_summary(
                self.manifest,
                BodyState(mood="neutral", intensity=val, energy=val),
                active_target="avatar_25d",
            ).to_prompt_line()
            self.assertEqual(py_line, js_line, f"proprioception rounding mismatch for value {val!r}")


if __name__ == "__main__":
    unittest.main()
