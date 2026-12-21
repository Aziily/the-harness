"""Contract, security, algebraic invariant, and purity tests for embodiment.py."""

from __future__ import annotations

import ast
from dataclasses import replace
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from harness_avatar.embodiment import (  # noqa: E402
    CERT_SCHEMA,
    EMBODIMENT_SCHEMA,
    SAFE_ASSET_MIMES,
    SEED_DOMAIN,
    AttachmentNotFoundError,
    BaseCarrier,
    EmbodimentState,
    IdentityCertificate,
    LocalTransform,
    RefPoint,
    VisualAttachment,
    VisualLayer,
    VisualPackManifest,
    _normalize_json_data,
    attach_object,
    bind_custom_asset_carrier,
    carrier_identity_digest,
    clear_attachments,
    compute_constraints_hash,
    derive_birth_seed,
    detach_object,
    ed25519_sign,
    ed25519_verify,
    generate_keypair,
    public_key_from_seed,
    resolve_attachment_transform,
    sample_procedural_carrier,
    sign_certificate,
    transform_object,
    verify_certificate,
)

EMBODIMENT_FILE = PACKAGE_ROOT / "harness_avatar" / "embodiment.py"
THIS_TEST_FILE = Path(__file__).resolve()

_ED25519_P = (1 << 255) - 19
_ED25519_L = (1 << 252) + 27742317777372353535851937790883648493

# Official RFC 8032 Section 7.1 Test Vectors for PureEdDSA Ed25519.
RFC8032_VECTORS: tuple[dict[str, str], ...] = (
    {
        "name": "TEST 1 (empty)",
        "sk": "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "pk": "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "msg": "",
        "sig": (
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        ),
    },
    {
        "name": "TEST 2 (0x72)",
        "sk": "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "pk": "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "msg": "72",
        "sig": (
            "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
            "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
        ),
    },
    {
        "name": "TEST 3 (0xaf82)",
        "sk": "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
        "pk": "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "msg": "af82",
        "sig": (
            "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
            "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"
        ),
    },
    {
        "name": "TEST SHA(abc)",
        "sk": "833fe62409237b9d62ec77587520911e9a759cec1d19755b7da901b96dca3d42",
        "pk": "ec172b93ad5e563bf4932c70e1245034c35467ef2efd4d64ebf819683467e2bf",
        "msg": (
            "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a"
            "2192992a274fc1a836ba3c23a3feebbd454d4423643ce80e2a9ac94fa54ca49f"
        ),
        "sig": (
            "dc2a4459e7369633a52b1bf277839a00201009a3efbf3ecb69bea2186c26b589"
            "09351fc9ac90b3ecfdfbc7c66431e0303dca179c138ac17ad9bef1177331a704"
        ),
    },
)


def _sample_pack() -> VisualPackManifest:
    return VisualPackManifest(
        pack_id="geometric-core-v1",
        version="1.0.0",
        axes={
            "chassis": [
                {
                    "id": "poly_hex",
                    "symmetry": "radial",
                    "kind": "primitive",
                    "z": 0.0,
                    "data": {"shape": "hexagon", "radius": 0.75, "fill": "$primary"},
                    "ref_points": {
                        "apex": {"x": 0.0, "y": 0.75, "z": 0.1},
                        "port_east": [0.65, 0.0, 0.2],
                    },
                },
                {
                    "id": "poly_oct",
                    "symmetry": "octagonal",
                    "kind": "primitive",
                    "z": 0.0,
                    "data": {"shape": "octagon", "radius": 0.8, "fill": "$primary"},
                    "ref_points": [
                        {"name": "apex", "x": 0.0, "y": 0.8, "z": 0.1},
                        {"name": "port_west", "x": -0.7, "y": 0.0, "z": 0.2},
                    ],
                },
                {
                    "id": "ring_svg",
                    "symmetry": "radial",
                    "kind": "vector_svg",
                    "z": 0.0,
                    "data": {
                        "svg": (
                            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-1 -1 2 2">'
                            '<circle cx="0" cy="0" r="0.7" fill="$primary" stroke="$accent"/>'
                            "</svg>"
                        )
                    },
                    "ref_points": {"center_hub": {"x": 0.0, "y": 0.0, "z": 0.25}},
                },
            ],
            "lattice": [
                {
                    "id": "dual_rings",
                    "tier": "dense",
                    "layers": [
                        {
                            "id": "inner_ring",
                            "kind": "primitive",
                            "z": 0.2,
                            "data": {"shape": "ring", "r": 0.35, "stroke": "$accent"},
                        },
                        {
                            "id": "outer_glyph",
                            "kind": "monogram",
                            "z": 0.3,
                            "data": {"glyph": "G2", "color": "$secondary"},
                        },
                    ],
                },
                {
                    "id": "single_crosshair",
                    "tier": "minimal",
                    "kind": "primitive",
                    "z": 0.15,
                    "data": {"shape": "crosshair", "span": 0.5, "stroke": "$secondary"},
                },
            ],
        },
        palettes={
            "cobalt": {"primary": "#142850", "secondary": "#27496D", "accent": "#00A8CC"},
            "amber": {"primary": "#2D1E12", "secondary": "#7A4E2D", "accent": "#F5A623"},
            "emerald": {"primary": "#0F2C23", "secondary": "#1F5F4B", "accent": "#3DD6A3"},
        },
    )


def _make_attachment(
    object_id: str,
    *,
    kind: str = "orbital_sensor",
    layer_kind: str = "primitive",
    x: float = 0.1,
    y: float = -0.2,
    z: float = 1.0,
    scale: float = 1.0,
    rotation_deg: float = 0.0,
    ref_point: str | None = None,
    version: int = 1,
) -> VisualAttachment:
    if layer_kind == "vector_svg":
        data = {
            "svg": (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-1 -1 2 2">'
                '<polygon points="0,-0.5 0.5,0.5 -0.5,0.5" fill="#00A8CC"/>'
                "</svg>"
            )
        }
    elif layer_kind == "bitmap_ref":
        data = {
            "mime": "image/png",
            "sha256": hashlib.sha256(object_id.encode("utf-8")).hexdigest(),
            "uri": f"asset://attachment/{object_id}.png",
            "bounds": [-0.5, -0.5, 0.5, 0.5],
        }
    elif layer_kind == "monogram":
        data = {"text": "V9", "color": "#FFFFFF"}
    else:
        data = {"shape": "beacon", "radius": 0.2, "stops": (0.0, 0.5, 1.0)}
    layer = VisualLayer(id=f"layer_{object_id}", kind=layer_kind, z=z, data=data)
    v_hash = hashlib.sha256(
        json.dumps(layer.to_dict(), sort_keys=True).encode("utf-8")
    ).hexdigest()
    return VisualAttachment(
        object_id=object_id,
        visual_hash=v_hash,
        kind=kind,
        layer=layer,
        transform=LocalTransform(
            x=x,
            y=y,
            z=z,
            scale=scale,
            rotation_deg=rotation_deg,
            ref_point=ref_point,
        ),
        owner="agent:carbon",
        version=version,
    )


class TestEd25519AndIdentityCertificate(unittest.TestCase):
    """RFC 8032 PureEdDSA Ed25519 standard vectors, Node interop, and fail-closed certs."""

    def test_rfc8032_section_7_1_official_vectors(self) -> None:
        for vec in RFC8032_VECTORS:
            with self.subTest(vector=vec["name"]):
                sk = bytes.fromhex(vec["sk"])
                expected_pk = bytes.fromhex(vec["pk"])
                msg = bytes.fromhex(vec["msg"])
                expected_sig = bytes.fromhex(vec["sig"])

                derived_pk = public_key_from_seed(sk)
                self.assertEqual(derived_pk, expected_pk)

                sig = ed25519_sign(sk, msg)
                self.assertEqual(sig, expected_sig)
                self.assertTrue(ed25519_verify(expected_pk, msg, expected_sig))
                self.assertFalse(ed25519_verify(expected_pk, msg + b"\x00", expected_sig))

    def test_node_crypto_ed25519_bidirectional_interop(self) -> None:
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node binary not installed")

        priv, pub = generate_keypair()
        msg = b"ghost-bot-v2-embodiment-interop-payload"
        sig = ed25519_sign(priv, msg)

        script = r"""
const crypto = require('node:crypto');
const input = JSON.parse(process.argv[1]);
const spkiPrefix = Buffer.from('302a300506032b6570032100', 'hex');
const pubKey = crypto.createPublicKey({
  key: Buffer.concat([spkiPrefix, Buffer.from(input.pub, 'hex')]),
  format: 'der',
  type: 'spki',
});
const ok = crypto.verify(
  null,
  Buffer.from(input.msg, 'hex'),
  pubKey,
  Buffer.from(input.sig, 'hex'),
);
const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519');
const nodeSpki = publicKey.export({ format: 'der', type: 'spki' });
const nodePkcs8 = privateKey.export({ format: 'der', type: 'pkcs8' });
const nodeRawPub = nodeSpki.subarray(nodeSpki.length - 32);
const nodeRawSeed = nodePkcs8.subarray(nodePkcs8.length - 32);
const nodeMsg = Buffer.from('node-to-python-ed25519-check', 'utf8');
const nodeSig = crypto.sign(null, nodeMsg, privateKey);
process.stdout.write(JSON.stringify({
  pythonVerifiedByNode: ok,
  nodeSeedHex: nodeRawSeed.toString('hex'),
  nodePubHex: nodeRawPub.toString('hex'),
  nodeMsgHex: nodeMsg.toString('hex'),
  nodeSigHex: nodeSig.toString('hex'),
}));
"""
        proc = subprocess.run(
            [
                node_bin,
                "-e",
                script,
                json.dumps({"pub": pub.hex(), "msg": msg.hex(), "sig": sig.hex()}),
            ],
            capture_output=True,
            text=True,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        result = json.loads(proc.stdout)
        self.assertTrue(result["pythonVerifiedByNode"])

        node_seed = bytes.fromhex(result["nodeSeedHex"])
        node_pub = bytes.fromhex(result["nodePubHex"])
        node_msg = bytes.fromhex(result["nodeMsgHex"])
        node_sig = bytes.fromhex(result["nodeSigHex"])

        self.assertEqual(public_key_from_seed(node_seed), node_pub)
        self.assertEqual(ed25519_sign(node_seed, node_msg), node_sig)
        self.assertTrue(ed25519_verify(node_pub, node_msg, node_sig))

    def test_ed25519_rejects_malleability_noncanonical_and_torsion_keys(self) -> None:
        vec = RFC8032_VECTORS[1]
        pk = bytes.fromhex(vec["pk"])
        msg = bytes.fromhex(vec["msg"])
        sig = bytes.fromhex(vec["sig"])

        # S >= L malleability check (S + L fits within 256 bits because S < 2^253).
        r_bytes = sig[:32]
        s_int = int.from_bytes(sig[32:], "little")
        malleable_s = (s_int + _ED25519_L).to_bytes(32, "little")
        self.assertFalse(ed25519_verify(pk, msg, r_bytes + malleable_s))

        # Non-canonical y >= p in public key or R.
        noncanonical_y_p = _ED25519_P.to_bytes(32, "little")
        noncanonical_y_p1 = (_ED25519_P + 1).to_bytes(32, "little")
        self.assertFalse(ed25519_verify(noncanonical_y_p, msg, sig))
        self.assertFalse(ed25519_verify(noncanonical_y_p1, msg, sig))
        self.assertFalse(ed25519_verify(pk, msg, noncanonical_y_p + sig[32:]))

        # x == 0 (at y == 1) with sign bit set to 1 must fail RFC 8032 §5.1.3 decoding.
        bad_zero_sign = bytearray((1).to_bytes(32, "little"))
        bad_zero_sign[31] |= 0x80
        self.assertFalse(ed25519_verify(bytes(bad_zero_sign), msg, sig))
        self.assertFalse(ed25519_verify(pk, msg, bytes(bad_zero_sign) + sig[32:]))

        # Small-order torsion public keys ([8]A == O): all-zero (order 4), identity, order 2.
        identity_enc = (1).to_bytes(32, "little")
        order2_enc = (_ED25519_P - 1).to_bytes(32, "little")
        zero_enc = b"\x00" * 32
        trivial_sig = identity_enc + (0).to_bytes(32, "little")
        for torsion_pk in (zero_enc, identity_enc, order2_enc):
            self.assertFalse(ed25519_verify(torsion_pk, b"any", trivial_sig))
            self.assertFalse(ed25519_verify(torsion_pk, msg, sig))

        # Wrong types and lengths fail-closed without raising.
        self.assertFalse(ed25519_verify("not-bytes", msg, sig))  # type: ignore[arg-type]
        self.assertFalse(ed25519_verify(pk, "not-bytes", sig))  # type: ignore[arg-type]
        self.assertFalse(ed25519_verify(pk, msg, "not-bytes"))  # type: ignore[arg-type]
        self.assertFalse(ed25519_verify(pk[:31], msg, sig))
        self.assertFalse(ed25519_verify(pk, msg, sig[:63]))

        with self.assertRaises(ValueError):
            public_key_from_seed(b"short")
        with self.assertRaises(ValueError):
            public_key_from_seed(bytearray(32))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ed25519_sign(b"short", b"msg")
        with self.assertRaises(ValueError):
            derive_birth_seed(b"short")

    def test_certificate_sign_verify_and_forgery_rejection(self) -> None:
        pack = _sample_pack()
        priv1, pub1 = generate_keypair()
        priv2, pub2 = generate_keypair()
        seed1 = derive_birth_seed(pub1)
        self.assertEqual(seed1, hashlib.sha256(SEED_DOMAIN + pub1).hexdigest())
        self.assertEqual(len(seed1), 64)

        constraints = {"palette": "cobalt"}
        c_hash = compute_constraints_hash(constraints)
        carrier = sample_procedural_carrier(pack, seed1, constraints=constraints)
        cert = sign_certificate(
            priv1,
            carrier_kind="procedural_pack",
            carrier_hash=carrier.carrier_hash,
            pack_id=pack.pack_id,
            constraints_hash=c_hash,
        )
        self.assertEqual(cert.schema, CERT_SCHEMA)
        self.assertEqual(IdentityCertificate.from_dict(cert.to_dict()), cert)
        self.assertEqual(verify_certificate(cert), (True, "ok"))
        self.assertEqual(verify_certificate(cert.to_dict()), (True, "ok"))

        # Tamper each protected field and ensure fail-closed rejection.
        tampered_cases = [
            replace(cert, schema="embodiment-cert-v1"),
            replace(cert, pubkey_hex=pub2.hex()),
            replace(cert, seed_hex=derive_birth_seed(pub2)),
            replace(cert, carrier_hash="0" * 64),
            replace(cert, pack_id="other-pack"),
            replace(cert, constraints_hash="f" * 64),
            replace(cert, asset_mime="image/png"),
            replace(cert, carrier_kind="bound_asset"),
            replace(cert, pubkey_hex=cert.pubkey_hex.upper()),
            replace(cert, carrier_hash=cert.carrier_hash + "\n"),
            replace(
                cert,
                signature_hex=(
                    ("0" if cert.signature_hex[0] != "0" else "1") + cert.signature_hex[1:]
                ),
            ),
        ]
        for bad_cert in tampered_cases:
            ok, reason = verify_certificate(bad_cert)
            self.assertFalse(ok, f"expected rejection for {bad_cert}, got reason={reason}")
            with self.assertRaises(ValueError):
                EmbodimentState(certificate=bad_cert, carrier=carrier)

        # Extra unexpected dictionary key or malformed container must fail-closed.
        with_extra = cert.to_dict()
        with_extra["extra"] = "injected"
        self.assertFalse(verify_certificate(with_extra)[0])
        self.assertFalse(verify_certificate(None)[0])  # type: ignore[arg-type]
        self.assertFalse(verify_certificate(42)[0])  # type: ignore[arg-type]

        # Valid certificate for carrier1 cannot be paired with a different carrier2.
        seed2 = derive_birth_seed(pub2)
        carrier2 = sample_procedural_carrier(pack, seed2)
        cert2 = sign_certificate(
            priv2,
            carrier_kind="procedural_pack",
            carrier_hash=carrier2.carrier_hash,
            pack_id=pack.pack_id,
        )
        with self.assertRaises(ValueError):
            EmbodimentState(certificate=cert, carrier=carrier2)
        with self.assertRaises(ValueError):
            EmbodimentState(certificate=cert2, carrier=carrier)

        raw_state = EmbodimentState(cert, carrier).to_dict()
        raw_state["certificate"]["signature_hex"] = "a" * 128
        with self.assertRaises(ValueError):
            EmbodimentState.from_dict(raw_state)


class TestProceduralCarrierAndManifest(unittest.TestCase):
    """Deterministic birth seed, procedural pack manifest hashing, and subspace sampling."""

    def test_deterministic_sampling_and_distinct_identities(self) -> None:
        pack = _sample_pack()
        self.assertTrue(len(pack.manifest_hash) == 64)
        self.assertEqual(VisualPackManifest.from_dict(pack.to_dict()), pack)

        # Tampered manifest_hash must raise ValueError.
        bad_manifest = pack.to_dict()
        bad_manifest["manifest_hash"] = "0" * 64
        with self.assertRaises(ValueError):
            VisualPackManifest.from_dict(bad_manifest)

        _, pub_a = generate_keypair()
        seed_a = derive_birth_seed(pub_a)
        c1 = sample_procedural_carrier(pack, seed_a)
        c2 = sample_procedural_carrier(pack, seed_a)
        self.assertEqual(c1, c2)
        self.assertEqual(c1.carrier_hash, c2.carrier_hash)
        self.assertEqual(BaseCarrier.from_dict(c1.to_dict()), c1)

        # Palette tokens must be resolved with zero leftover "$primary"/"$secondary"/"$accent".
        serialized = json.dumps(c1.to_dict())
        self.assertNotIn("$primary", serialized)
        self.assertNotIn("$secondary", serialized)
        self.assertNotIn("$accent", serialized)

        # Distinct keys span multiple distinct procedural carriers across samples.
        distinct_hashes = {
            sample_procedural_carrier(
                pack,
                derive_birth_seed(hashlib.sha256(f"pk-{i}".encode("utf-8")).digest()),
            ).carrier_hash
            for i in range(24)
        }
        self.assertGreater(len(distinct_hashes), 4)

    def test_constraints_filtering_and_unsatisfiable_errors(self) -> None:
        pack = _sample_pack()
        seed = hashlib.sha256(SEED_DOMAIN + b"\x11" * 32).hexdigest()

        # Single ID, set of IDs, and key-value dict constraints.
        constrained = sample_procedural_carrier(
            pack,
            seed,
            constraints={
                "palette": {"amber"},
                "chassis": {"symmetry": "octagonal"},
                "lattice": ["dual_rings"],
            },
        )
        self.assertEqual(constrained.layers[0].id, "poly_oct")
        self.assertEqual(constrained.layers[0].data["fill"], "#2D1E12")
        self.assertEqual([layer.id for layer in constrained.layers[1:]], ["inner_ring", "outer_glyph"])
        self.assertIn("apex", constrained.ref_points)
        self.assertIn("port_west", constrained.ref_points)

        # Order-independent constraints hash for sets.
        h1 = compute_constraints_hash({"palette": {"amber", "cobalt"}, "lattice": "dual_rings"})
        h2 = compute_constraints_hash({"lattice": "dual_rings", "palette": ["cobalt", "amber"]})
        self.assertEqual(h1, h2)

        # Inline SVG palette token resolution on ring_svg option.
        svg_carrier = sample_procedural_carrier(
            pack,
            seed,
            constraints={"palette": "emerald", "chassis": "ring_svg"},
        )
        self.assertIn("#0F2C23", svg_carrier.layers[0].data["svg"])
        self.assertIn("#3DD6A3", svg_carrier.layers[0].data["svg"])

        # Unknown axis, empty palette match, and empty option match all raise ValueError.
        with self.assertRaises(ValueError):
            sample_procedural_carrier(pack, seed, constraints={"nonexistent_axis": "x"})
        with self.assertRaises(ValueError):
            sample_procedural_carrier(pack, seed, constraints={"palette": "missing_palette"})
        with self.assertRaises(ValueError):
            sample_procedural_carrier(pack, seed, constraints={"chassis": "missing_opt"})
        with self.assertRaises(ValueError):
            sample_procedural_carrier(pack, seed, constraints={"chassis": {"symmetry": "cubic"}})

    def test_normalize_json_data_enforces_pure_json(self) -> None:
        normalized = _normalize_json_data({"coords": (1, -0.0, (True, None, "ok"))})
        self.assertEqual(normalized, {"coords": [1, 0.0, [True, None, "ok"]]})
        self.assertIsInstance(normalized["coords"], list)
        self.assertIsInstance(normalized["coords"][2], list)

        for bad in (
            math.nan,
            math.inf,
            -math.inf,
            {1: "non-str-key"},
            {"raw": b"bytes"},
            {"set": {1, 2}},
            object(),
        ):
            with self.assertRaises(ValueError):
                _normalize_json_data(bad)


class TestBoundAssetCarrierAndSvgSecurity(unittest.TestCase):
    """Equal-status bound_asset carriers, raw byte verification, and SVG hygiene gates."""

    def test_raster_and_safe_svg_bound_assets(self) -> None:
        priv, pub = generate_keypair()
        seed = derive_birth_seed(pub)

        samples: dict[str, bytes] = {
            "image/png": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR-minimal-png-fixture",
            "image/webp": b"RIFF\x24\x00\x00\x00WEBPVP8 -minimal-webp-fixture",
            "image/jpeg": b"\xff\xd8\xff\xe0\x00\x10JFIF-minimal-jpeg-fixture\xff\xd9",
            "image/svg+xml": (
                b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
                b'<defs><linearGradient id="g1"><stop offset="0%" stop-color="#142850"/>'
                b"</linearGradient></defs>"
                b'<rect x="4" y="4" width="56" height="56" rx="12" fill="url(#g1)"/>'
                b"</svg>"
            ),
        }
        self.assertEqual(set(samples.keys()), set(SAFE_ASSET_MIMES))

        for mime, raw_bytes in samples.items():
            with self.subTest(mime=mime):
                uri = f"asset://local/{mime.split('/')[1]}"
                carrier = bind_custom_asset_carrier(
                    seed,
                    raw_bytes,
                    asset_mime=mime,
                    asset_uri=uri,
                    ref_points={"center": RefPoint("center", 0.0, 0.0, 0.0)},
                )
                expected_sha = hashlib.sha256(raw_bytes).hexdigest()
                self.assertEqual(carrier.carrier_kind, "bound_asset")
                self.assertEqual(carrier.asset_sha256, expected_sha)
                self.assertEqual(carrier.carrier_hash, expected_sha)
                layer_data = carrier.layers[0].data
                if mime == "image/svg+xml":
                    self.assertEqual(
                        layer_data,
                        {
                            "mime": mime,
                            "sha256": expected_sha,
                            "uri": uri,
                            "svg": raw_bytes.decode("utf-8"),
                            "bounds": [-1.0, -1.0, 1.0, 1.0],
                        },
                    )
                else:
                    self.assertEqual(
                        layer_data,
                        {
                            "mime": mime,
                            "sha256": expected_sha,
                            "uri": uri,
                            "bounds": [-1.0, -1.0, 1.0, 1.0],
                        },
                    )

                cert = sign_certificate(
                    priv,
                    carrier_kind="bound_asset",
                    carrier_hash=carrier.carrier_hash,
                    asset_mime=mime,
                )
                self.assertEqual(verify_certificate(cert, carrier_bytes=raw_bytes), (True, "ok"))

                flipped = bytes([raw_bytes[0] ^ 0x01]) + raw_bytes[1:]
                self.assertEqual(
                    verify_certificate(cert, carrier_bytes=flipped),
                    (False, "carrier_bytes_hash_mismatch"),
                )

                state = EmbodimentState(cert, carrier)
                self.assertEqual(EmbodimentState.from_dict(state.to_dict()), state)

    def test_malicious_svg_and_unsafe_layer_rejection(self) -> None:
        _, pub = generate_keypair()
        seed = derive_birth_seed(pub)

        malicious_svgs: tuple[bytes, ...] = (
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><circle onClick = "x()"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><a href="java&#x09;script:alert(1)"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><a href="vbscript:exec(1)"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><a href="data:text/html,<h1>x</h1>"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><a href="data:application/javascript,1"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg">&#x3c;script&#x3e;alert(1)&#x3c;/script&#x3e;</svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg">&#60;script&#62;alert(1)&#60;/script&#62;</svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><div>x</div></foreignObject></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><iframe src="about:blank"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><object data="x"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><embed src="x"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><desc>eval(payload)</desc></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><desc>new Function("x")()</desc></svg>',
            b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg>&xxe;</svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><image href="https://evil.example/p.png"/></svg>',
            b"<div>not an svg root</div>",
            b"\xff\xfe\xfd-invalid-utf8",
        )
        for payload in malicious_svgs:
            with self.subTest(payload=payload[:48]):
                with self.assertRaises(ValueError):
                    bind_custom_asset_carrier(seed, payload, asset_mime="image/svg+xml")

        # Unknown MIME and empty bytes rejected.
        with self.assertRaises(ValueError):
            bind_custom_asset_carrier(seed, b"<html></html>", asset_mime="text/html")
        with self.assertRaises(ValueError):
            bind_custom_asset_carrier(seed, b"", asset_mime="image/png")

        # Verify verify_certificate also blocks malicious SVG carrier_bytes even if pre-signed.
        priv_bad, _ = generate_keypair()
        bad_svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>'
        forged_svg_cert = sign_certificate(
            priv_bad,
            carrier_kind="bound_asset",
            carrier_hash=hashlib.sha256(bad_svg).hexdigest(),
            asset_mime="image/svg+xml",
        )
        ok, reason = verify_certificate(forged_svg_cert, carrier_bytes=bad_svg)
        self.assertFalse(ok)
        self.assertIn("unsafe_svg_carrier_bytes", reason)

        # Direct VisualLayer construction also blocks script/listener strings and keys.
        with self.assertRaises(ValueError):
            VisualLayer(id="l1", kind="primitive", data={"onload": "alert(1)"})
        with self.assertRaises(ValueError):
            VisualLayer(id="l1", kind="primitive", data={"note": "&#x3c;script&#x3e;"})


class TestReversibleAttachmentAlgebraAndOpenObjects(unittest.TestCase):
    """Reversible local-transform attachment algebra, digest invariance, and open kinds."""

    def test_reversible_sequence_digest_invariance_and_constructors(self) -> None:
        pack = _sample_pack()
        priv, pub = generate_keypair()
        seed = derive_birth_seed(pub)
        carrier = sample_procedural_carrier(
            pack,
            seed,
            constraints={"chassis": "poly_hex", "lattice": "dual_rings"},
        )
        cert = sign_certificate(
            priv,
            carrier_kind="procedural_pack",
            carrier_hash=carrier.carrier_hash,
            pack_id=pack.pack_id,
            constraints_hash=compute_constraints_hash(carrier.constraints),
        )

        # All constructor forms yield identical base EmbodimentState.
        base_kw = EmbodimentState(certificate=cert, carrier=carrier)
        base_pos4 = EmbodimentState(EMBODIMENT_SCHEMA, cert, carrier, ())
        base_pos2 = EmbodimentState(cert, carrier)
        self.assertEqual(base_kw, base_pos4)
        self.assertEqual(base_kw, base_pos2)

        initial_digest = carrier_identity_digest(base_kw.carrier, base_kw.certificate.seed_hex)

        att_a = _make_attachment(
            "sensor_alpha",
            kind="orbital_sensor",
            layer_kind="vector_svg",
            x=0.2,
            y=-0.1,
            z=1.5,
            scale=1.25,
            rotation_deg=30.0,
            ref_point="apex",
        )
        att_b = _make_attachment(
            "glyph_v9",
            kind="LogicGlyph_v9",
            layer_kind="monogram",
            x=-0.3,
            y=0.4,
            z=2.0,
            scale=0.8,
            rotation_deg=-45.0,
            ref_point="undeclared_anchor",
        )
        att_c = _make_attachment(
            "field_beacon",
            kind="ambient_aura_lattice",
            layer_kind="bitmap_ref",
            x=0.0,
            y=0.0,
            z=0.5,
            scale=2.0,
        )

        s1 = attach_object(base_kw, att_a)
        self.assertEqual(base_kw.attachments, ())
        self.assertEqual(len(s1.attachments), 1)
        self.assertEqual(
            carrier_identity_digest(s1.carrier, s1.certificate.seed_hex),
            initial_digest,
        )

        s2 = attach_object(s1, att_b)
        s3 = attach_object(s2, att_c)
        self.assertEqual([a.object_id for a in s3.attachments], ["sensor_alpha", "glyph_v9", "field_beacon"])

        # Re-attaching an existing object_id updates it in place while preserving order.
        att_b_v2 = _make_attachment(
            "glyph_v9",
            kind="LogicGlyph_v9",
            layer_kind="primitive",
            x=0.05,
            y=0.1,
            z=2.2,
            scale=1.5,
            version=2,
        )
        s4 = attach_object(s3, att_b_v2)
        self.assertEqual([a.object_id for a in s4.attachments], ["sensor_alpha", "glyph_v9", "field_beacon"])
        self.assertEqual(s4.attachments[1].version, 2)

        # Transform mounted attachment.
        s5 = transform_object(
            s4,
            "sensor_alpha",
            LocalTransform(x=-0.25, y=0.15, z=1.8, scale=0.75, rotation_deg=90.0, ref_point="apex"),
        )
        self.assertEqual(
            carrier_identity_digest(s5.carrier, s5.certificate.seed_hex),
            initial_digest,
        )

        # Full JSON round-trip with arbitrary custom attachment kinds and all 4 layer kinds.
        wire_json = json.dumps(s5.to_dict())
        reloaded = EmbodimentState.from_dict(json.loads(wire_json))
        self.assertEqual(reloaded, s5)

        # Step-by-step detach + idempotent detach of absent object_id restores exact base state.
        s6 = detach_object(s5, "glyph_v9")
        s7 = detach_object(s6, "nonexistent_id")
        self.assertEqual(s6, s7)
        s8 = detach_object(detach_object(s7, "sensor_alpha"), "field_beacon")
        self.assertEqual(s8, base_kw)
        self.assertEqual(s8.to_dict(), base_kw.to_dict())
        self.assertEqual(
            carrier_identity_digest(s8.carrier, s8.certificate.seed_hex),
            initial_digest,
        )

        # clear_attachments directly restores exact base state from multi-attachment state.
        cleared = clear_attachments(s5)
        self.assertEqual(cleared, base_kw)
        self.assertEqual(cleared.to_dict(), base_kw.to_dict())
        self.assertEqual(
            carrier_identity_digest(cleared.carrier, cleared.certificate.seed_hex),
            initial_digest,
        )

    def test_resolve_transform_bounds_and_missing_attachment_error(self) -> None:
        pack = _sample_pack()
        priv, pub = generate_keypair()
        seed = derive_birth_seed(pub)
        carrier = sample_procedural_carrier(
            pack,
            seed,
            constraints={"chassis": "poly_hex", "lattice": "single_crosshair"},
        )
        cert = sign_certificate(
            priv,
            carrier_kind="procedural_pack",
            carrier_hash=carrier.carrier_hash,
            pack_id=pack.pack_id,
        )
        state = EmbodimentState(cert, carrier)

        # Declared ref_point "apex" is (0.0, 0.75, 0.1).
        on_apex = _make_attachment(
            "m1",
            x=0.25,
            y=-0.15,
            z=1.4,
            scale=1.5,
            rotation_deg=45.0,
            ref_point="apex",
        )
        resolved_apex = resolve_attachment_transform(carrier, on_apex)
        self.assertEqual(
            set(resolved_apex.keys()),
            {"x", "y", "z", "scale", "rotation_deg"},
        )
        self.assertAlmostEqual(resolved_apex["x"], 0.25)
        self.assertAlmostEqual(resolved_apex["y"], 0.60)
        self.assertAlmostEqual(resolved_apex["z"], 1.50)
        self.assertAlmostEqual(resolved_apex["scale"], 1.5)
        self.assertAlmostEqual(resolved_apex["rotation_deg"], 45.0)

        # Undeclared ref_point falls back to origin (0.0, 0.0, 0.0).
        fallback_att = _make_attachment(
            "m2",
            x=-0.4,
            y=0.3,
            z=0.9,
            scale=2.0,
            rotation_deg=-15.0,
            ref_point="unknown_ref",
        )
        self.assertEqual(
            resolve_attachment_transform(carrier, fallback_att),
            {"x": -0.4, "y": 0.3, "z": 0.9, "scale": 2.0, "rotation_deg": -15.0},
        )

        # Transforming an unmounted object_id raises AttachmentNotFoundError (KeyError & ValueError).
        with self.assertRaises(AttachmentNotFoundError) as ctx:
            transform_object(state, "unmounted", LocalTransform())
        self.assertIsInstance(ctx.exception, KeyError)
        self.assertIsInstance(ctx.exception, ValueError)

        # Duplicate attachment object_ids rejected on EmbodimentState construction.
        with self.assertRaises(ValueError):
            EmbodimentState(cert, carrier, (on_apex, on_apex))

        # Geometric bounds and bool/NaN/Inf rejection on RefPoint and LocalTransform.
        for bad_kwargs in (
            {"x": -1.01},
            {"x": 1.01},
            {"y": -1.5},
            {"y": 1.5},
            {"scale": 0.0},
            {"scale": -0.5},
            {"scale": 4.01},
            {"x": True},
            {"scale": True},
            {"z": math.nan},
            {"rotation_deg": math.inf},
        ):
            with self.assertRaises(ValueError):
                LocalTransform(**bad_kwargs)  # type: ignore[arg-type]

        for bad_rp in (
            ("", 0.0, 0.0),
            ("p", 1.2, 0.0),
            ("p", 0.0, -1.2),
            ("p", False, 0.0),
            ("p", 0.0, math.nan),
        ):
            with self.assertRaises(ValueError):
                RefPoint(*bad_rp)  # type: ignore[arg-type]


class TestEmbodimentPurityGuards(unittest.TestCase):
    """AST stdlib-only import check, zero anthropomorphic/wardrobe/mood lexicon, and LF check."""

    FORBIDDEN_TERMS: frozenset[str] = frozenset(
        {
            # Anatomy
            "head",
            "heads",
            "face",
            "faces",
            "eye",
            "eyes",
            "mouth",
            "mouths",
            "ear",
            "ears",
            "torso",
            "torsos",
            "arm",
            "arms",
            "leg",
            "legs",
            "hand",
            "hands",
            "foot",
            "feet",
            "hair",
            "tail",
            "tails",
            "wing",
            "wings",
            "limb",
            "limbs",
            "body_part",
            "body_parts",
            # Wardrobe / slots
            "hat",
            "hats",
            "shirt",
            "shirts",
            "pants",
            "coat",
            "coats",
            "dress",
            "dresses",
            "shoe",
            "shoes",
            "glasses",
            "scarf",
            "scarves",
            "outfit",
            "outfits",
            "clothing",
            "costume",
            "costumes",
            "wearable",
            "wearables",
            "wardrobe",
            "slot",
            "slots",
            # Species / style presets
            "human",
            "humans",
            "humanoid",
            "cat",
            "cats",
            "dog",
            "dogs",
            "fox",
            "foxes",
            "sticker",
            "stickers",
            "bean",
            "beans",
            # Emotions / gestures
            "mood",
            "moods",
            "emotion",
            "emotions",
            "happy",
            "sad",
            "calm",
            "gesture",
            "gestures",
            "pose",
            "poses",
            "blink",
            "blinks",
            "smile",
            "smiles",
            "nod",
            "nods",
        }
    )

    def test_ast_imports_strictly_python_stdlib(self) -> None:
        source = EMBODIMENT_FILE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(EMBODIMENT_FILE))
        stdlib = sys.stdlib_module_names

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    self.assertIn(top, stdlib, f"non-stdlib import {alias.name!r}")
                    self.assertFalse(top.startswith("harness"), f"forbidden harness import {top!r}")
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "relative imports are forbidden in embodiment.py")
                self.assertIsNotNone(node.module)
                assert node.module is not None
                top = node.module.split(".")[0]
                self.assertIn(top, stdlib, f"non-stdlib from-import {node.module!r}")
                self.assertFalse(top.startswith("harness"), f"forbidden harness import {top!r}")

    def test_zero_anthropomorphic_wardrobe_species_or_emotion_vocabulary(self) -> None:
        source = EMBODIMENT_FILE.read_text(encoding="utf-8")

        # 1. Direct case-insensitive word-boundary scan across full source (code + comments + docs).
        pattern = re.compile(
            r"\b(?:" + "|".join(re.escape(term) for term in sorted(self.FORBIDDEN_TERMS)) + r")\b",
            re.IGNORECASE,
        )
        matches = pattern.findall(source)
        self.assertEqual(matches, [], f"forbidden anthropomorphic/wardrobe terms found: {matches}")

        # 2. Sub-token scan splitting snake_case and CamelCase identifiers across full source.
        subtokens = [
            tok.lower()
            for tok in re.findall(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+", source)
        ]
        leaked = sorted(set(subtokens) & self.FORBIDDEN_TERMS)
        self.assertEqual(leaked, [], f"forbidden sub-tokens found: {leaked}")

    def test_zero_crlf_line_endings(self) -> None:
        for path in (EMBODIMENT_FILE, THIS_TEST_FILE):
            raw = path.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"CRLF detected in {path}")


if __name__ == "__main__":
    unittest.main()
