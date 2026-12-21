"""First-principles embodiment kernel (pure Python 3.11+ standard library).

Provides offline RFC 8032 PureEdDSA Ed25519 key generation, signing, and
verification; deterministic 256-bit birth seed derivation; cryptographic
identity certificates; dual immutable base carriers (procedural visual packs
and bound custom visual assets) in normalized local coordinates [-1, 1]^2 + z;
and a pure, reversible local-transform attachment algebra.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
from dataclasses import dataclass, field
import hashlib
import html
import json
import math
import re
import secrets
from typing import Any

EMBODIMENT_SCHEMA = "embodiment-v2"
CERT_SCHEMA = "embodiment-cert-v2"
SEED_DOMAIN = b"ghost-bot-v2:avatar:seed:v1"
SAFE_ASSET_MIMES = frozenset(
    {
        "image/png",
        "image/webp",
        "image/jpeg",
        "image/svg+xml",
    }
)
VISUAL_LAYER_KINDS = frozenset(
    {
        "vector_svg",
        "primitive",
        "bitmap_ref",
        "monogram",
    }
)
CARRIER_KINDS = frozenset(
    {
        "procedural_pack",
        "bound_asset",
    }
)

_CERT_SIGN_DOMAIN = b"ghost-bot-v2:avatar:cert:v2:"

_HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_HEX128_RE = re.compile(r"\A[0-9a-f]{128}\Z")
_PALETTE_TOKEN_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_-]*)")

# Security filters for SVG payloads and VisualLayer JSON strings.
_INLINE_LISTENER_ATTR_RE = re.compile(r"(?<![A-Za-z0-9_])on[A-Za-z]+\s*=", re.IGNORECASE)
_INLINE_LISTENER_KEY_RE = re.compile(
    r"\Aon(?!(?:ly|ce|to|line)\Z)[a-z]{2,}\Z",
    re.IGNORECASE,
)
_DANGEROUS_TAG_RE = re.compile(
    r"<\s*/?\s*(?:[A-Za-z_][\w.-]*:)?(?:script|foreignobject|iframe|object|embed|applet|meta|base)\b",
    re.IGNORECASE,
)
_EVAL_CALL_RE = re.compile(r"(?<![A-Za-z0-9_])eval\s*\(", re.IGNORECASE)
_FUNCTION_CTOR_RE = re.compile(r"(?<![A-Za-z0-9_])Function\s*\(")
_XML_ENTITY_DECL_RE = re.compile(r"<!\s*ENTITY\b", re.IGNORECASE)
_EXTERNAL_HREF_RE = re.compile(
    r"(?:^|[\s\"'])((?:xlink:)?href)\s*=\s*[\"']?\s*(?:https?:|//)",
    re.IGNORECASE,
)
_SVG_OPEN_TAG_RE = re.compile(r"<\s*(?:[A-Za-z_][\w.-]*:)?svg\b", re.IGNORECASE)
_SVG_CLOSE_TAG_RE = re.compile(
    r"(?:</\s*(?:[A-Za-z_][\w.-]*:)?svg\s*>|/\s*>)",
    re.IGNORECASE,
)
_COMPACT_STRIP_RE = re.compile(r"[\x00-\x20\x7f]+")
_ASCII_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_FORBIDDEN_COMPACT_SUBSTRINGS: tuple[str, ...] = (
    "<script",
    "</script",
    "javascript:",
    "vbscript:",
    "data:text/html",
    "data:application/javascript",
    "data:text/javascript",
    "data:application/ecmascript",
    "foreignobject",
    "<iframe",
    "</iframe",
    "<object",
    "</object",
    "<embed",
    "</embed",
)

# ---------------------------------------------------------------------------
# RFC 8032 Section 5.1 PureEdDSA Ed25519 Curve Parameters & Group Arithmetic
# ---------------------------------------------------------------------------

_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)
_BY = (4 * pow(5, _P - 2, _P)) % _P
_BX = 15112221349535400772501151409588531511454012693041857206046113283949847762202
_IDENTITY_POINT = (0, 1, 1, 0)
_BASE_POINT = (_BX, _BY, 1, (_BX * _BY) % _P)

_ExtendedPoint = tuple[int, int, int, int]


def _point_add(p1: _ExtendedPoint, p2: _ExtendedPoint) -> _ExtendedPoint:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (t1 * 2 * _D * t2) % _P
    d = (z1 * 2 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _point_double(pt: _ExtendedPoint) -> _ExtendedPoint:
    x1, y1, z1, _ = pt
    a = (x1 * x1) % _P
    b = (y1 * y1) % _P
    c = (2 * z1 * z1) % _P
    h = (a + b) % _P
    x_plus_y = (x1 + y1) % _P
    e = (h - (x_plus_y * x_plus_y) % _P) % _P
    g = (a - b) % _P
    f = (c + g) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _scalar_mul(scalar: int, pt: _ExtendedPoint) -> _ExtendedPoint:
    if scalar < 0:
        raise ValueError("scalar must be non-negative")
    acc = _IDENTITY_POINT
    addend = pt
    k = scalar
    while k > 0:
        if k & 1:
            acc = _point_add(acc, addend)
        addend = _point_double(addend)
        k >>= 1
    return acc


def _points_equal(p1: _ExtendedPoint, p2: _ExtendedPoint) -> bool:
    x1, y1, z1, _ = p1
    x2, y2, z2, _ = p2
    return ((x1 * z2 - x2 * z1) % _P == 0) and ((y1 * z2 - y2 * z1) % _P == 0)


def _is_identity_point(pt: _ExtendedPoint) -> bool:
    x, y, z, _ = pt
    return (x % _P == 0) and ((y - z) % _P == 0)


def _mul_cofactor_8(pt: _ExtendedPoint) -> _ExtendedPoint:
    return _point_double(_point_double(_point_double(pt)))


def _point_encode(pt: _ExtendedPoint) -> bytes:
    x, y, z, _ = pt
    z_inv = pow(z, _P - 2, _P)
    ax = (x * z_inv) % _P
    ay = (y * z_inv) % _P
    encoded = bytearray(ay.to_bytes(32, "little"))
    encoded[31] |= (ax & 1) << 7
    return bytes(encoded)


def _point_decode(raw: bytes) -> _ExtendedPoint | None:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 32:
        return None
    buf = bytes(raw)
    y = int.from_bytes(buf, "little") & ((1 << 255) - 1)
    x_sign = (buf[31] >> 7) & 1
    if y >= _P:
        return None

    y2 = (y * y) % _P
    u = (y2 - 1) % _P
    v = (_D * y2 + 1) % _P
    x2 = (u * pow(v, _P - 2, _P)) % _P

    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _SQRT_M1) % _P
    if (x * x - x2) % _P != 0:
        return None

    if x == 0 and x_sign == 1:
        return None
    if (x & 1) != x_sign:
        x = _P - x

    if ((-x * x + y2) % _P) != ((1 + _D * ((x * x) % _P) * y2) % _P):
        return None
    return (x, y, 1, (x * y) % _P)


def _expand_private_seed(seed: bytes) -> tuple[int, bytes]:
    if not isinstance(seed, bytes) or len(seed) != 32:
        raise ValueError("Ed25519 private seed must be 32 bytes")
    digest = hashlib.sha512(seed).digest()
    clamped = bytearray(digest[:32])
    clamped[0] &= 248
    clamped[31] &= 127
    clamped[31] |= 64
    scalar = int.from_bytes(clamped, "little")
    return scalar, digest[32:]


def public_key_from_seed(seed: bytes) -> bytes:
    """Derive a 32-byte RFC 8032 Ed25519 public key from a 32-byte private seed."""
    scalar, _ = _expand_private_seed(seed)
    return _point_encode(_scalar_mul(scalar, _BASE_POINT))


def generate_keypair() -> tuple[bytes, bytes]:
    """Generate a random 32-byte Ed25519 private seed and its 32-byte public key."""
    seed = secrets.token_bytes(32)
    return seed, public_key_from_seed(seed)


def ed25519_sign(seed: bytes, msg: bytes) -> bytes:
    """Produce a deterministic 64-byte RFC 8032 PureEdDSA Ed25519 signature."""
    scalar, prefix = _expand_private_seed(seed)
    if not isinstance(msg, (bytes, bytearray)):
        raise ValueError("msg must be bytes or bytearray")
    msg_bytes = bytes(msg)
    pubkey = _point_encode(_scalar_mul(scalar, _BASE_POINT))
    r = int.from_bytes(hashlib.sha512(prefix + msg_bytes).digest(), "little") % _L
    r_enc = _point_encode(_scalar_mul(r, _BASE_POINT))
    k = int.from_bytes(hashlib.sha512(r_enc + pubkey + msg_bytes).digest(), "little") % _L
    s = (r + k * scalar) % _L
    return r_enc + s.to_bytes(32, "little")


def ed25519_verify(pubkey: bytes, msg: bytes, sig: bytes) -> bool:
    """Verify an RFC 8032 Ed25519 signature strictly and fail-closed."""
    if (
        not isinstance(pubkey, (bytes, bytearray))
        or not isinstance(msg, (bytes, bytearray))
        or not isinstance(sig, (bytes, bytearray))
    ):
        return False
    pub_bytes = bytes(pubkey)
    msg_bytes = bytes(msg)
    sig_bytes = bytes(sig)
    if len(pub_bytes) != 32 or len(sig_bytes) != 64:
        return False

    a_pt = _point_decode(pub_bytes)
    if a_pt is None:
        return False
    if _is_identity_point(_mul_cofactor_8(a_pt)):
        return False

    r_enc = sig_bytes[:32]
    r_pt = _point_decode(r_enc)
    if r_pt is None:
        return False

    s_val = int.from_bytes(sig_bytes[32:], "little")
    if s_val < 0 or s_val >= _L:
        return False

    k = int.from_bytes(hashlib.sha512(r_enc + pub_bytes + msg_bytes).digest(), "little") % _L
    lhs = _scalar_mul(s_val, _BASE_POINT)
    rhs = _point_add(r_pt, _scalar_mul(k, a_pt))
    return _points_equal(lhs, rhs) and _points_equal(_mul_cofactor_8(lhs), _mul_cofactor_8(rhs))


def derive_birth_seed(pubkey_bytes: bytes) -> str:
    """Derive the deterministic 256-bit birth seed hex from a 32-byte public key."""
    if not isinstance(pubkey_bytes, bytes) or len(pubkey_bytes) != 32:
        raise ValueError("pubkey_bytes must be 32 bytes")
    return hashlib.sha256(SEED_DOMAIN + pubkey_bytes).hexdigest()


# ---------------------------------------------------------------------------
# Helpers: Validation, Canonical JSON, and Layer/SVG Hygiene
# ---------------------------------------------------------------------------


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.match(value))


def _is_hex128(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX128_RE.match(value))


def _require_non_empty_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _require_finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    coerced = float(value)
    if not math.isfinite(coerced):
        raise ValueError(f"{label} must be finite")
    return 0.0 if coerced == 0.0 else coerced


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def _canonical_sha256(payload: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _unescape_iterative(text: str, rounds: int = 3) -> str:
    current = text
    for _ in range(rounds):
        nxt = html.unescape(current)
        if nxt == current:
            break
        current = nxt
    return current


def _check_safe_string(text: str) -> tuple[bool, str]:
    if "\x00" in text:
        return False, "null_byte_detected"
    unescaped = _unescape_iterative(text)
    if "\x00" in unescaped:
        return False, "encoded_null_byte_detected"

    spaced = _ASCII_CTRL_RE.sub(" ", unescaped)
    compact = _COMPACT_STRIP_RE.sub("", unescaped).lower()

    for token in _FORBIDDEN_COMPACT_SUBSTRINGS:
        if token in compact:
            return False, f"forbidden_token:{token}"

    if _DANGEROUS_TAG_RE.search(text) or _DANGEROUS_TAG_RE.search(spaced):
        return False, "dangerous_markup_tag"
    if _INLINE_LISTENER_ATTR_RE.search(text) or _INLINE_LISTENER_ATTR_RE.search(spaced):
        return False, "inline_listener_attribute"
    if _EVAL_CALL_RE.search(text) or _EVAL_CALL_RE.search(spaced):
        return False, "eval_invocation"
    if _FUNCTION_CTOR_RE.search(text) or _FUNCTION_CTOR_RE.search(spaced):
        return False, "function_constructor"
    if _XML_ENTITY_DECL_RE.search(text) or _XML_ENTITY_DECL_RE.search(spaced):
        return False, "xml_entity_declaration"
    return True, "ok"


def _validate_safe_string(text: str, label: str = "value") -> None:
    ok, reason = _check_safe_string(text)
    if not ok:
        raise ValueError(f"unsafe content in {label}: {reason}")


def _check_svg_bytes(raw_bytes: bytes) -> tuple[bool, str, str]:
    if not isinstance(raw_bytes, bytes) or len(raw_bytes) == 0:
        return False, "empty_svg_bytes", ""
    try:
        svg_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False, "invalid_utf8_svg", ""

    ok, reason = _check_safe_string(svg_text)
    if not ok:
        return False, reason, ""

    unescaped = _ASCII_CTRL_RE.sub(" ", _unescape_iterative(svg_text))
    if not _SVG_OPEN_TAG_RE.search(svg_text) or not _SVG_CLOSE_TAG_RE.search(svg_text):
        return False, "missing_svg_element", ""
    if _EXTERNAL_HREF_RE.search(svg_text) or _EXTERNAL_HREF_RE.search(unescaped):
        return False, "external_svg_href", ""
    return True, "ok", svg_text


def _validate_svg_bytes(raw_bytes: bytes) -> str:
    ok, reason, svg_text = _check_svg_bytes(raw_bytes)
    if not ok:
        raise ValueError(f"invalid or unsafe SVG asset: {reason}")
    return svg_text


def _normalize_json_data(val: Any) -> Any:
    """Recursively validate and normalize arbitrary data to pure JSON types."""
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return int(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError("non-finite float is forbidden in JSON layer data")
        return 0.0 if val == 0.0 else float(val)
    if isinstance(val, str):
        return str(val)
    if isinstance(val, (list, tuple)):
        return [_normalize_json_data(item) for item in val]
    if isinstance(val, Mapping):
        out: dict[str, Any] = {}
        for k, v in val.items():
            if not isinstance(k, str):
                raise ValueError("JSON mapping keys must be strings")
            out[str(k)] = _normalize_json_data(v)
        return out
    raise ValueError(f"unsupported non-JSON value type: {type(val).__name__}")


def _validate_safe_json_tree(val: Any, path: str = "data") -> None:
    if isinstance(val, str):
        _validate_safe_string(val, path)
    elif isinstance(val, list):
        for idx, item in enumerate(val):
            _validate_safe_json_tree(item, f"{path}[{idx}]")
    elif isinstance(val, dict):
        for k, v in val.items():
            if _INLINE_LISTENER_KEY_RE.match(k.strip()):
                raise ValueError(f"unsafe listener key in {path}: {k}")
            _validate_safe_string(k, f"{path}.<key>")
            _validate_safe_json_tree(v, f"{path}.{k}")


def _normalize_constraints_value(val: Any) -> Any:
    if isinstance(val, (list, tuple, set, frozenset)):
        normalized_items = [_normalize_constraints_value(item) for item in val]
        unique_by_key: dict[bytes, Any] = {}
        for item in normalized_items:
            unique_by_key[_canonical_json_bytes(item)] = item
        return [unique_by_key[key] for key in sorted(unique_by_key)]
    if isinstance(val, Mapping):
        out: dict[str, Any] = {}
        for k, v in val.items():
            if not isinstance(k, str):
                raise ValueError("constraint mapping keys must be strings")
            out[str(k)] = _normalize_constraints_value(v)
        return out
    return _normalize_json_data(val)


def _normalize_constraints_dict(constraints: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if constraints is None:
        return None
    if not isinstance(constraints, Mapping):
        raise ValueError("constraints must be a mapping or None")
    normalized = _normalize_constraints_value(constraints)
    assert isinstance(normalized, dict)
    _validate_safe_json_tree(normalized, "constraints")
    return normalized


def compute_constraints_hash(constraints: Mapping[str, Any] | None) -> str | None:
    """Compute a deterministic 64-hex SHA-256 digest for optional sampling constraints."""
    normalized = _normalize_constraints_dict(constraints)
    if normalized is None:
        return None
    return _canonical_sha256(normalized)


# ---------------------------------------------------------------------------
# Identity Certificate
# ---------------------------------------------------------------------------

_CERT_FIELDS = frozenset(
    {
        "schema",
        "pubkey_hex",
        "seed_hex",
        "carrier_kind",
        "carrier_hash",
        "pack_id",
        "constraints_hash",
        "asset_mime",
        "signature_hex",
    }
)


def _cert_signing_bytes(
    *,
    schema: str,
    pubkey_hex: str,
    seed_hex: str,
    carrier_kind: str,
    carrier_hash: str,
    pack_id: str | None,
    constraints_hash: str | None,
    asset_mime: str | None,
) -> bytes:
    payload = {
        "asset_mime": asset_mime,
        "carrier_hash": carrier_hash,
        "carrier_kind": carrier_kind,
        "constraints_hash": constraints_hash,
        "pack_id": pack_id,
        "pubkey_hex": pubkey_hex,
        "schema": schema,
        "seed_hex": seed_hex,
    }
    return _CERT_SIGN_DOMAIN + _canonical_json_bytes(payload)


@dataclass(frozen=True)
class IdentityCertificate:
    """Offline-verifiable cryptographic certificate binding identity key, seed, and carrier."""

    schema: str
    pubkey_hex: str
    seed_hex: str
    carrier_kind: str
    carrier_hash: str
    pack_id: str | None = None
    constraints_hash: str | None = None
    asset_mime: str | None = None
    signature_hex: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "pubkey_hex": self.pubkey_hex,
            "seed_hex": self.seed_hex,
            "carrier_kind": self.carrier_kind,
            "carrier_hash": self.carrier_hash,
            "pack_id": self.pack_id,
            "constraints_hash": self.constraints_hash,
            "asset_mime": self.asset_mime,
            "signature_hex": self.signature_hex,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> IdentityCertificate:
        if not isinstance(raw, Mapping):
            raise ValueError("IdentityCertificate.from_dict expects a mapping")
        unknown = set(raw.keys()) - _CERT_FIELDS
        if unknown:
            raise ValueError(f"unknown IdentityCertificate fields: {sorted(unknown)}")
        required = ("schema", "pubkey_hex", "seed_hex", "carrier_kind", "carrier_hash")
        for key in required:
            if key not in raw or not isinstance(raw[key], str):
                raise ValueError(f"IdentityCertificate field {key!r} must be a string")
        pack_id = raw.get("pack_id")
        constraints_hash = raw.get("constraints_hash")
        asset_mime = raw.get("asset_mime")
        signature_hex = raw.get("signature_hex", "")
        if pack_id is not None and not isinstance(pack_id, str):
            raise ValueError("pack_id must be a string or None")
        if constraints_hash is not None and not isinstance(constraints_hash, str):
            raise ValueError("constraints_hash must be a string or None")
        if asset_mime is not None and not isinstance(asset_mime, str):
            raise ValueError("asset_mime must be a string or None")
        if not isinstance(signature_hex, str):
            raise ValueError("signature_hex must be a string")
        return cls(
            schema=raw["schema"],
            pubkey_hex=raw["pubkey_hex"],
            seed_hex=raw["seed_hex"],
            carrier_kind=raw["carrier_kind"],
            carrier_hash=raw["carrier_hash"],
            pack_id=pack_id,
            constraints_hash=constraints_hash,
            asset_mime=asset_mime,
            signature_hex=signature_hex,
        )


def sign_certificate(
    private_seed: bytes,
    *,
    carrier_kind: str,
    carrier_hash: str,
    pack_id: str | None = None,
    constraints_hash: str | None = None,
    asset_mime: str | None = None,
) -> IdentityCertificate:
    """Sign an offline identity certificate binding public key, birth seed, and base carrier."""
    pubkey_bytes = public_key_from_seed(private_seed)
    if not _is_hex64(carrier_hash):
        raise ValueError("carrier_hash must be 64 lowercase hex characters")

    if carrier_kind == "procedural_pack":
        if not isinstance(pack_id, str) or not pack_id.strip():
            raise ValueError("procedural_pack certificate requires non-empty pack_id")
        if asset_mime is not None:
            raise ValueError("procedural_pack certificate requires asset_mime=None")
        if constraints_hash is not None and not _is_hex64(constraints_hash):
            raise ValueError("constraints_hash must be None or 64 lowercase hex characters")
    elif carrier_kind == "bound_asset":
        if not isinstance(asset_mime, str) or asset_mime not in SAFE_ASSET_MIMES:
            raise ValueError("bound_asset certificate requires asset_mime in SAFE_ASSET_MIMES")
        if pack_id is not None:
            raise ValueError("bound_asset certificate requires pack_id=None")
        if constraints_hash is not None:
            raise ValueError("bound_asset certificate requires constraints_hash=None")
    else:
        raise ValueError(f"unsupported carrier_kind: {carrier_kind!r}")

    pubkey_hex = pubkey_bytes.hex()
    seed_hex = derive_birth_seed(pubkey_bytes)
    msg = _cert_signing_bytes(
        schema=CERT_SCHEMA,
        pubkey_hex=pubkey_hex,
        seed_hex=seed_hex,
        carrier_kind=carrier_kind,
        carrier_hash=carrier_hash,
        pack_id=pack_id,
        constraints_hash=constraints_hash,
        asset_mime=asset_mime,
    )
    sig_hex = ed25519_sign(private_seed, msg).hex()
    return IdentityCertificate(
        schema=CERT_SCHEMA,
        pubkey_hex=pubkey_hex,
        seed_hex=seed_hex,
        carrier_kind=carrier_kind,
        carrier_hash=carrier_hash,
        pack_id=pack_id,
        constraints_hash=constraints_hash,
        asset_mime=asset_mime,
        signature_hex=sig_hex,
    )


def verify_certificate(
    cert: IdentityCertificate | dict[str, Any],
    *,
    carrier_bytes: bytes | None = None,
) -> tuple[bool, str]:
    """Verify an IdentityCertificate offline in fail-closed mode without raising."""
    try:
        if isinstance(cert, IdentityCertificate):
            schema = cert.schema
            pubkey_hex = cert.pubkey_hex
            seed_hex = cert.seed_hex
            carrier_kind = cert.carrier_kind
            carrier_hash = cert.carrier_hash
            pack_id = cert.pack_id
            constraints_hash = cert.constraints_hash
            asset_mime = cert.asset_mime
            signature_hex = cert.signature_hex
        elif isinstance(cert, Mapping):
            if set(cert.keys()) - _CERT_FIELDS:
                return False, "unexpected_certificate_fields"
            schema = cert.get("schema")
            pubkey_hex = cert.get("pubkey_hex")
            seed_hex = cert.get("seed_hex")
            carrier_kind = cert.get("carrier_kind")
            carrier_hash = cert.get("carrier_hash")
            pack_id = cert.get("pack_id")
            constraints_hash = cert.get("constraints_hash")
            asset_mime = cert.get("asset_mime")
            signature_hex = cert.get("signature_hex")
        else:
            return False, "invalid_certificate_type"

        if not isinstance(schema, str) or schema != CERT_SCHEMA:
            return False, "invalid_schema"
        if not _is_hex64(pubkey_hex):
            return False, "invalid_pubkey_hex"
        if not _is_hex64(seed_hex):
            return False, "invalid_seed_hex"
        if not _is_hex64(carrier_hash):
            return False, "invalid_carrier_hash"
        if not _is_hex128(signature_hex):
            return False, "invalid_signature_hex"

        if carrier_kind == "procedural_pack":
            if not isinstance(pack_id, str) or not pack_id.strip():
                return False, "invalid_pack_id"
            if asset_mime is not None:
                return False, "unexpected_asset_mime"
            if constraints_hash is not None and not _is_hex64(constraints_hash):
                return False, "invalid_constraints_hash"
        elif carrier_kind == "bound_asset":
            if not isinstance(asset_mime, str) or asset_mime not in SAFE_ASSET_MIMES:
                return False, "invalid_asset_mime"
            if pack_id is not None:
                return False, "unexpected_pack_id"
            if constraints_hash is not None:
                return False, "unexpected_constraints_hash"
        else:
            return False, "invalid_carrier_kind"

        pubkey_bytes = bytes.fromhex(pubkey_hex)
        if derive_birth_seed(pubkey_bytes) != seed_hex:
            return False, "seed_pubkey_mismatch"

        msg = _cert_signing_bytes(
            schema=schema,
            pubkey_hex=pubkey_hex,
            seed_hex=seed_hex,
            carrier_kind=carrier_kind,
            carrier_hash=carrier_hash,
            pack_id=pack_id,
            constraints_hash=constraints_hash,
            asset_mime=asset_mime,
        )
        sig_bytes = bytes.fromhex(signature_hex)
        if not ed25519_verify(pubkey_bytes, msg, sig_bytes):
            return False, "invalid_signature"

        if carrier_bytes is not None:
            if not isinstance(carrier_bytes, bytes) or len(carrier_bytes) == 0:
                return False, "invalid_carrier_bytes"
            if hashlib.sha256(carrier_bytes).hexdigest() != carrier_hash:
                return False, "carrier_bytes_hash_mismatch"
            if asset_mime == "image/svg+xml":
                svg_ok, svg_reason, _ = _check_svg_bytes(carrier_bytes)
                if not svg_ok:
                    return False, f"unsafe_svg_carrier_bytes:{svg_reason}"

        return True, "ok"
    except Exception:
        return False, "verification_error"


# ---------------------------------------------------------------------------
# Normalized Local Space & Dual Immutable Base Carriers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RefPoint:
    """Named geometric reference point in normalized local space [-1, 1]^2 + z."""

    name: str
    x: float
    y: float
    z: float = 0.0

    def __post_init__(self) -> None:
        name = _require_non_empty_str(self.name, "RefPoint.name")
        _validate_safe_string(name, "RefPoint.name")
        x = _require_finite_float(self.x, "RefPoint.x")
        y = _require_finite_float(self.y, "RefPoint.y")
        z = _require_finite_float(self.z, "RefPoint.z")
        if x < -1.0 or x > 1.0:
            raise ValueError("RefPoint.x must lie within [-1.0, 1.0]")
        if y < -1.0 or y > 1.0:
            raise ValueError("RefPoint.y must lie within [-1.0, 1.0]")
        object.__setattr__(self, "x", x)
        object.__setattr__(self, "y", y)
        object.__setattr__(self, "z", z)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "x": self.x,
            "y": self.y,
            "z": self.z,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RefPoint:
        if not isinstance(raw, Mapping):
            raise ValueError("RefPoint.from_dict expects a mapping")
        unknown = set(raw.keys()) - {"name", "x", "y", "z"}
        if unknown:
            raise ValueError(f"unknown RefPoint fields: {sorted(unknown)}")
        for req in ("name", "x", "y"):
            if req not in raw:
                raise ValueError(f"missing RefPoint field: {req}")
        return cls(
            name=raw["name"],
            x=raw["x"],
            y=raw["y"],
            z=raw.get("z", 0.0),
        )


@dataclass(frozen=True)
class VisualLayer:
    """Declarative visual primitive layer with depth ordering and pure-JSON data."""

    id: str
    kind: str
    z: float = 0.0
    data: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        layer_id = _require_non_empty_str(self.id, "VisualLayer.id")
        _validate_safe_string(layer_id, "VisualLayer.id")
        if not isinstance(self.kind, str) or self.kind not in VISUAL_LAYER_KINDS:
            raise ValueError(f"VisualLayer.kind must be one of {sorted(VISUAL_LAYER_KINDS)}")
        z = _require_finite_float(self.z, "VisualLayer.z")
        if not isinstance(self.data, Mapping):
            raise ValueError("VisualLayer.data must be a mapping")
        normalized_data = _normalize_json_data(self.data)
        assert isinstance(normalized_data, dict)
        _validate_safe_json_tree(normalized_data, "VisualLayer.data")
        if self.kind == "vector_svg" and isinstance(normalized_data.get("svg"), str):
            _validate_svg_bytes(normalized_data["svg"].encode("utf-8"))
        object.__setattr__(self, "z", z)
        object.__setattr__(self, "data", normalized_data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "z": self.z,
            "data": copy.deepcopy(self.data),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> VisualLayer:
        if not isinstance(raw, Mapping):
            raise ValueError("VisualLayer.from_dict expects a mapping")
        unknown = set(raw.keys()) - {"id", "kind", "z", "data"}
        if unknown:
            raise ValueError(f"unknown VisualLayer fields: {sorted(unknown)}")
        for req in ("id", "kind"):
            if req not in raw:
                raise ValueError(f"missing VisualLayer field: {req}")
        return cls(
            id=raw["id"],
            kind=raw["kind"],
            z=raw.get("z", 0.0),
            data=raw.get("data", {}),
        )


@dataclass(frozen=True)
class VisualPackManifest:
    """Open procedural visual pack manifest with orthogonal axes and palettes."""

    pack_id: str
    version: str
    axes: dict[str, tuple[dict[str, Any], ...]]
    palettes: dict[str, dict[str, str]]
    manifest_hash: str = ""

    def __post_init__(self) -> None:
        pack_id = _require_non_empty_str(self.pack_id, "VisualPackManifest.pack_id")
        version = _require_non_empty_str(self.version, "VisualPackManifest.version")
        _validate_safe_string(pack_id, "VisualPackManifest.pack_id")
        _validate_safe_string(version, "VisualPackManifest.version")

        if not isinstance(self.axes, Mapping) or len(self.axes) == 0:
            raise ValueError("VisualPackManifest.axes must be a non-empty mapping")
        norm_axes: dict[str, tuple[dict[str, Any], ...]] = {}
        for axis_name, options in self.axes.items():
            _require_non_empty_str(axis_name, "axis_name")
            _validate_safe_string(axis_name, "axis_name")
            if (
                not isinstance(options, Sequence)
                or isinstance(options, (str, bytes, bytearray))
                or len(options) == 0
            ):
                raise ValueError(f"axis {axis_name!r} must have at least one option")
            norm_opts: list[dict[str, Any]] = []
            for idx, opt in enumerate(options):
                if not isinstance(opt, Mapping):
                    raise ValueError(f"option {idx} on axis {axis_name!r} must be a mapping")
                norm_opt = _normalize_json_data(opt)
                assert isinstance(norm_opt, dict)
                _validate_safe_json_tree(norm_opt, f"axes.{axis_name}[{idx}]")
                norm_opts.append(norm_opt)
            norm_axes[axis_name] = tuple(norm_opts)

        if not isinstance(self.palettes, Mapping):
            raise ValueError("VisualPackManifest.palettes must be a mapping")
        norm_palettes: dict[str, dict[str, str]] = {}
        for pal_id, pal_map in self.palettes.items():
            _require_non_empty_str(pal_id, "palette_id")
            _validate_safe_string(pal_id, "palette_id")
            if not isinstance(pal_map, Mapping):
                raise ValueError(f"palette {pal_id!r} must be a mapping")
            norm_pal: dict[str, str] = {}
            for tok, val in pal_map.items():
                _require_non_empty_str(tok, f"palette[{pal_id!r}] key")
                if not isinstance(val, str) or not val:
                    raise ValueError(f"palette[{pal_id!r}][{tok!r}] must be a non-empty string")
                _validate_safe_string(tok, f"palette.{pal_id}.<key>")
                _validate_safe_string(val, f"palette.{pal_id}.{tok}")
                norm_pal[tok] = val
            norm_palettes[pal_id] = norm_pal

        computed_hash = _canonical_sha256(
            {
                "axes": {k: list(v) for k, v in norm_axes.items()},
                "pack_id": pack_id,
                "palettes": norm_palettes,
                "version": version,
            }
        )
        if not isinstance(self.manifest_hash, str):
            raise ValueError("manifest_hash must be a string")
        if self.manifest_hash == "":
            resolved_hash = computed_hash
        elif self.manifest_hash == computed_hash:
            resolved_hash = computed_hash
        else:
            raise ValueError("VisualPackManifest.manifest_hash mismatch")

        object.__setattr__(self, "axes", norm_axes)
        object.__setattr__(self, "palettes", norm_palettes)
        object.__setattr__(self, "manifest_hash", resolved_hash)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "version": self.version,
            "axes": {k: copy.deepcopy(list(v)) for k, v in self.axes.items()},
            "palettes": copy.deepcopy(self.palettes),
            "manifest_hash": self.manifest_hash,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> VisualPackManifest:
        if not isinstance(raw, Mapping):
            raise ValueError("VisualPackManifest.from_dict expects a mapping")
        unknown = set(raw.keys()) - {"pack_id", "version", "axes", "palettes", "manifest_hash"}
        if unknown:
            raise ValueError(f"unknown VisualPackManifest fields: {sorted(unknown)}")
        for req in ("pack_id", "version", "axes", "palettes"):
            if req not in raw:
                raise ValueError(f"missing VisualPackManifest field: {req}")
        return cls(
            pack_id=raw["pack_id"],
            version=raw["version"],
            axes=raw["axes"],
            palettes=raw["palettes"],
            manifest_hash=raw.get("manifest_hash", ""),
        )


_CARRIER_FIELDS = frozenset(
    {
        "carrier_kind",
        "seed_hex",
        "pack_id",
        "constraints",
        "asset_mime",
        "asset_sha256",
        "asset_uri",
        "layers",
        "ref_points",
        "carrier_hash",
    }
)


@dataclass(frozen=True)
class BaseCarrier:
    """Immutable base visual carrier sampled from a pack or bound to a custom asset."""

    carrier_kind: str
    seed_hex: str
    pack_id: str | None = None
    constraints: dict[str, Any] | None = None
    asset_mime: str | None = None
    asset_sha256: str | None = None
    asset_uri: str = ""
    layers: tuple[VisualLayer, ...] = ()
    ref_points: dict[str, RefPoint] = field(default_factory=dict)
    carrier_hash: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.carrier_kind, str) or self.carrier_kind not in CARRIER_KINDS:
            raise ValueError(f"carrier_kind must be one of {sorted(CARRIER_KINDS)}")
        if not _is_hex64(self.seed_hex):
            raise ValueError("BaseCarrier.seed_hex must be 64 lowercase hex characters")
        if not isinstance(self.asset_uri, str):
            raise ValueError("BaseCarrier.asset_uri must be a string")
        _validate_safe_string(self.asset_uri, "BaseCarrier.asset_uri")

        if (
            not isinstance(self.layers, Sequence)
            or isinstance(self.layers, (str, bytes, bytearray))
            or len(self.layers) == 0
        ):
            raise ValueError("BaseCarrier.layers must be a non-empty sequence of VisualLayer")
        norm_layers: list[VisualLayer] = []
        for layer in self.layers:
            if not isinstance(layer, VisualLayer):
                raise ValueError("BaseCarrier.layers items must be VisualLayer instances")
            norm_layers.append(layer)
        layers_tuple = tuple(norm_layers)

        if not isinstance(self.ref_points, Mapping):
            raise ValueError("BaseCarrier.ref_points must be a mapping")
        norm_ref_points: dict[str, RefPoint] = {}
        for rp_key, rp_val in self.ref_points.items():
            if not isinstance(rp_key, str) or not isinstance(rp_val, RefPoint):
                raise ValueError("BaseCarrier.ref_points must map str names to RefPoint")
            if rp_key != rp_val.name:
                raise ValueError(
                    f"ref_point key {rp_key!r} does not match RefPoint.name {rp_val.name!r}"
                )
            norm_ref_points[rp_key] = rp_val

        norm_constraints = _normalize_constraints_dict(self.constraints)

        if self.carrier_kind == "procedural_pack":
            _require_non_empty_str(self.pack_id, "BaseCarrier.pack_id")
            assert self.pack_id is not None
            _validate_safe_string(self.pack_id, "BaseCarrier.pack_id")
            if self.asset_mime is not None:
                raise ValueError("procedural_pack BaseCarrier requires asset_mime=None")
            if self.asset_sha256 is not None:
                raise ValueError("procedural_pack BaseCarrier requires asset_sha256=None")
            if self.asset_uri != "":
                raise ValueError("procedural_pack BaseCarrier requires empty asset_uri")
            if not isinstance(self.carrier_hash, str):
                raise ValueError("carrier_hash must be a string")
            if self.carrier_hash == "":
                resolved_hash = _canonical_sha256(
                    {
                        "constraints": norm_constraints,
                        "layers": [layer.to_dict() for layer in layers_tuple],
                        "pack_id": self.pack_id,
                        "ref_points": {
                            k: rp.to_dict() for k, rp in sorted(norm_ref_points.items())
                        },
                        "seed_hex": self.seed_hex,
                    }
                )
            elif _is_hex64(self.carrier_hash):
                resolved_hash = self.carrier_hash
            else:
                raise ValueError("BaseCarrier.carrier_hash must be 64 lowercase hex characters")
        else:
            if self.pack_id is not None:
                raise ValueError("bound_asset BaseCarrier requires pack_id=None")
            if norm_constraints is not None:
                raise ValueError("bound_asset BaseCarrier requires constraints=None")
            if not isinstance(self.asset_mime, str) or self.asset_mime not in SAFE_ASSET_MIMES:
                raise ValueError("bound_asset BaseCarrier requires asset_mime in SAFE_ASSET_MIMES")
            if not _is_hex64(self.asset_sha256):
                raise ValueError("bound_asset BaseCarrier requires 64-hex asset_sha256")
            assert self.asset_sha256 is not None
            for layer in layers_tuple:
                layer_sha = (
                    layer.data.get("sha256")
                    if "sha256" in layer.data
                    else layer.data.get("asset_sha256")
                )
                if layer_sha is not None and layer_sha != self.asset_sha256:
                    raise ValueError("bound_asset layer sha256 mismatch")
                layer_mime = (
                    layer.data.get("mime")
                    if "mime" in layer.data
                    else layer.data.get("asset_mime")
                )
                if layer_mime is not None and layer_mime != self.asset_mime:
                    raise ValueError("bound_asset layer mime mismatch")
                if self.asset_mime == "image/svg+xml" and "svg" in layer.data:
                    svg_str = layer.data["svg"]
                    if not isinstance(svg_str, str):
                        raise ValueError("bound_asset SVG layer field must be a string")
                    svg_bytes = svg_str.encode("utf-8")
                    _validate_svg_bytes(svg_bytes)
                    if hashlib.sha256(svg_bytes).hexdigest() != self.asset_sha256:
                        raise ValueError("bound_asset SVG content digest mismatch")
            if not isinstance(self.carrier_hash, str):
                raise ValueError("carrier_hash must be a string")
            if self.carrier_hash == "":
                resolved_hash = self.asset_sha256
            elif self.carrier_hash == self.asset_sha256:
                resolved_hash = self.asset_sha256
            else:
                raise ValueError("bound_asset BaseCarrier requires carrier_hash == asset_sha256")

        object.__setattr__(self, "constraints", norm_constraints)
        object.__setattr__(self, "layers", layers_tuple)
        object.__setattr__(self, "ref_points", norm_ref_points)
        object.__setattr__(self, "carrier_hash", resolved_hash)

    def to_dict(self) -> dict[str, Any]:
        return {
            "carrier_kind": self.carrier_kind,
            "seed_hex": self.seed_hex,
            "pack_id": self.pack_id,
            "constraints": copy.deepcopy(self.constraints),
            "asset_mime": self.asset_mime,
            "asset_sha256": self.asset_sha256,
            "asset_uri": self.asset_uri,
            "layers": [layer.to_dict() for layer in self.layers],
            "ref_points": {k: rp.to_dict() for k, rp in self.ref_points.items()},
            "carrier_hash": self.carrier_hash,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> BaseCarrier:
        if not isinstance(raw, Mapping):
            raise ValueError("BaseCarrier.from_dict expects a mapping")
        unknown = set(raw.keys()) - _CARRIER_FIELDS
        if unknown:
            raise ValueError(f"unknown BaseCarrier fields: {sorted(unknown)}")
        for req in ("carrier_kind", "seed_hex", "layers"):
            if req not in raw:
                raise ValueError(f"missing BaseCarrier field: {req}")
        raw_layers = raw["layers"]
        if not isinstance(raw_layers, Sequence) or isinstance(raw_layers, (str, bytes, bytearray)):
            raise ValueError("BaseCarrier.layers must be a sequence")
        layers = tuple(
            item if isinstance(item, VisualLayer) else VisualLayer.from_dict(item)
            for item in raw_layers
        )
        raw_rps = raw.get("ref_points", {})
        if not isinstance(raw_rps, Mapping):
            raise ValueError("BaseCarrier.ref_points must be a mapping")
        ref_points = {
            k: (v if isinstance(v, RefPoint) else RefPoint.from_dict(v))
            for k, v in raw_rps.items()
        }
        return cls(
            carrier_kind=raw["carrier_kind"],
            seed_hex=raw["seed_hex"],
            pack_id=raw.get("pack_id"),
            constraints=raw.get("constraints"),
            asset_mime=raw.get("asset_mime"),
            asset_sha256=raw.get("asset_sha256"),
            asset_uri=raw.get("asset_uri", ""),
            layers=layers,
            ref_points=ref_points,
            carrier_hash=raw.get("carrier_hash", ""),
        )


def _substitute_palette_tokens(value: Any, palette: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        if not palette:
            return value
        return _PALETTE_TOKEN_RE.sub(
            lambda m: palette[m.group(1)] if m.group(1) in palette else m.group(0),
            value,
        )
    if isinstance(value, list):
        return [_substitute_palette_tokens(item, palette) for item in value]
    if isinstance(value, tuple):
        return [_substitute_palette_tokens(item, palette) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _substitute_palette_tokens(v, palette) for k, v in value.items()}
    return value


def _option_matches_rule(option: Mapping[str, Any], rule: Any) -> bool:
    if isinstance(rule, str):
        return option.get("id") == rule
    if isinstance(rule, (list, tuple, set, frozenset)):
        if len(rule) == 0:
            return False
        if not all(isinstance(item, str) for item in rule):
            raise ValueError("sequence/set axis constraint items must be strings")
        return option.get("id") in set(rule)
    if isinstance(rule, Mapping):
        norm_rule = _normalize_json_data(rule)
        assert isinstance(norm_rule, dict)
        opt_data = option.get("data")
        for key, expected in norm_rule.items():
            if key in option:
                if option[key] != expected:
                    return False
            elif isinstance(opt_data, Mapping) and key in opt_data:
                if opt_data[key] != expected:
                    return False
            else:
                return False
        return True
    raise ValueError(f"unsupported constraint rule type: {type(rule).__name__}")


def _extract_option_ref_points(spec: Any) -> dict[str, RefPoint]:
    out: dict[str, RefPoint] = {}
    if spec is None:
        return out
    if isinstance(spec, Mapping):
        for name, val in spec.items():
            if not isinstance(name, str):
                raise ValueError("ref_point key must be a string")
            if isinstance(val, RefPoint):
                rp = val
            elif isinstance(val, Mapping):
                rp = RefPoint(
                    name=val.get("name", name),
                    x=val["x"],
                    y=val["y"],
                    z=val.get("z", 0.0),
                )
            elif isinstance(val, (list, tuple)) and len(val) in (2, 3):
                rp = RefPoint(
                    name=name,
                    x=val[0],
                    y=val[1],
                    z=val[2] if len(val) == 3 else 0.0,
                )
            else:
                raise ValueError(f"invalid ref_point entry for {name!r}")
            if rp.name != name:
                raise ValueError(f"ref_point key {name!r} does not match name {rp.name!r}")
            out[name] = rp
        return out
    if isinstance(spec, (list, tuple)):
        for item in spec:
            rp = item if isinstance(item, RefPoint) else RefPoint.from_dict(item)
            out[rp.name] = rp
        return out
    raise ValueError("option ref_points must be a mapping or sequence")


def _extract_option_layers(
    axis_name: str,
    option: Mapping[str, Any],
    palette: Mapping[str, str],
    seen_ids: set[str],
) -> list[VisualLayer]:
    layers_out: list[VisualLayer] = []
    if "layers" in option:
        raw_layers = option["layers"]
        if (
            not isinstance(raw_layers, (list, tuple))
            or len(raw_layers) == 0
        ):
            raise ValueError(f"option layers on axis {axis_name!r} must be a non-empty list")
        opt_tag = str(option.get("id", "opt"))
        for idx, spec in enumerate(raw_layers):
            if not isinstance(spec, Mapping):
                raise ValueError(f"layer spec {idx} on axis {axis_name!r} must be a mapping")
            base_id = str(spec.get("id") or f"{axis_name}:{opt_tag}:{idx}")
            layer_id = f"{axis_name}:{base_id}" if base_id in seen_ids else base_id
            seen_ids.add(layer_id)
            if "data" in spec:
                if not isinstance(spec["data"], Mapping):
                    raise ValueError("layer spec 'data' must be a mapping")
                raw_data = dict(spec["data"])
            else:
                raw_data = {
                    k: v for k, v in spec.items() if k not in {"id", "kind", "z", "ref_points"}
                }
            resolved_data = _substitute_palette_tokens(raw_data, palette)
            default_kind = "vector_svg" if "svg" in resolved_data else "primitive"
            layer_kind = spec.get("kind", default_kind)
            layer_z = spec.get("z", 0.0)
            layers_out.append(
                VisualLayer(
                    id=layer_id,
                    kind=layer_kind,
                    z=layer_z,
                    data=resolved_data,
                )
            )
        return layers_out

    raw_id = option.get("id")
    base_id = _require_non_empty_str(raw_id, f"option.id on axis {axis_name!r}")
    layer_id = f"{axis_name}:{base_id}" if base_id in seen_ids else base_id
    seen_ids.add(layer_id)
    if "data" in option:
        if not isinstance(option["data"], Mapping):
            raise ValueError("option 'data' must be a mapping")
        raw_data = dict(option["data"])
    else:
        raw_data = {
            k: v
            for k, v in option.items()
            if k not in {"id", "kind", "z", "ref_points", "layers"}
        }
    resolved_data = _substitute_palette_tokens(raw_data, palette)
    default_kind = "vector_svg" if "svg" in resolved_data else "primitive"
    layer_kind = option.get("kind", default_kind)
    layer_z = option.get("z", 0.0)
    layers_out.append(
        VisualLayer(
            id=layer_id,
            kind=layer_kind,
            z=layer_z,
            data=resolved_data,
        )
    )
    return layers_out


def sample_procedural_carrier(
    pack: VisualPackManifest,
    seed_hex: str,
    *,
    constraints: dict[str, Any] | None = None,
) -> BaseCarrier:
    """Deterministically sample a procedural BaseCarrier from a VisualPackManifest."""
    if not isinstance(pack, VisualPackManifest):
        raise ValueError("pack must be a VisualPackManifest")
    if not _is_hex64(seed_hex):
        raise ValueError("seed_hex must be 64 lowercase hex characters")

    if constraints is not None:
        if not isinstance(constraints, Mapping):
            raise ValueError("constraints must be a mapping or None")
        for key in constraints:
            if not isinstance(key, str):
                raise ValueError("constraint keys must be strings")
            if key != "palette" and key not in pack.axes:
                raise ValueError(f"unknown constraint axis: {key!r}")

    norm_constraints = _normalize_constraints_dict(constraints)

    selected_palette: dict[str, str] = {}
    if pack.palettes:
        candidate_palettes = sorted(pack.palettes.keys())
        if constraints is not None and "palette" in constraints:
            p_rule = constraints["palette"]
            if isinstance(p_rule, str):
                candidate_palettes = [pid for pid in candidate_palettes if pid == p_rule]
            elif isinstance(p_rule, (list, tuple, set, frozenset)):
                if not all(isinstance(item, str) for item in p_rule):
                    raise ValueError("palette constraint collection items must be strings")
                allowed_palettes = set(p_rule)
                candidate_palettes = [pid for pid in candidate_palettes if pid in allowed_palettes]
            else:
                raise ValueError("invalid palette constraint")
            if not candidate_palettes:
                raise ValueError("palette constraint matched zero palettes")
        p_digest = hashlib.sha256(
            f"{seed_hex}:{pack.pack_id}:palette".encode("utf-8")
        ).digest()
        chosen_pid = candidate_palettes[int.from_bytes(p_digest, "big") % len(candidate_palettes)]
        selected_palette = dict(pack.palettes[chosen_pid])
    elif constraints is not None and "palette" in constraints:
        raise ValueError("palette constraint cannot be satisfied when pack.palettes is empty")

    layers: list[VisualLayer] = []
    ref_points: dict[str, RefPoint] = {}
    seen_layer_ids: set[str] = set()

    for axis_name in sorted(pack.axes.keys()):
        candidates = list(pack.axes[axis_name])
        if constraints is not None and axis_name in constraints:
            rule = constraints[axis_name]
            candidates = [opt for opt in candidates if _option_matches_rule(opt, rule)]
            if not candidates:
                raise ValueError(f"constraint for axis {axis_name!r} matched zero options")
        axis_digest = hashlib.sha256(
            f"{seed_hex}:{pack.pack_id}:{axis_name}".encode("utf-8")
        ).digest()
        chosen_opt = candidates[int.from_bytes(axis_digest, "big") % len(candidates)]
        layers.extend(_extract_option_layers(axis_name, chosen_opt, selected_palette, seen_layer_ids))
        if "ref_points" in chosen_opt:
            ref_points.update(_extract_option_ref_points(chosen_opt["ref_points"]))

    carrier_hash = _canonical_sha256(
        {
            "constraints": norm_constraints,
            "layers": [layer.to_dict() for layer in layers],
            "manifest_hash": pack.manifest_hash,
            "pack_id": pack.pack_id,
            "ref_points": {k: rp.to_dict() for k, rp in sorted(ref_points.items())},
            "seed_hex": seed_hex,
        }
    )

    return BaseCarrier(
        carrier_kind="procedural_pack",
        seed_hex=seed_hex,
        pack_id=pack.pack_id,
        constraints=norm_constraints,
        asset_mime=None,
        asset_sha256=None,
        asset_uri="",
        layers=tuple(layers),
        ref_points=ref_points,
        carrier_hash=carrier_hash,
    )


def bind_custom_asset_carrier(
    seed_hex: str,
    asset_bytes: bytes,
    *,
    asset_mime: str,
    asset_uri: str = "",
    ref_points: dict[str, RefPoint] | None = None,
) -> BaseCarrier:
    """Bind a custom visual asset (PNG/WebP/JPEG/safe SVG) as an immutable BaseCarrier."""
    if not _is_hex64(seed_hex):
        raise ValueError("seed_hex must be 64 lowercase hex characters")
    if not isinstance(asset_bytes, bytes) or len(asset_bytes) == 0:
        raise ValueError("asset_bytes must be non-empty bytes")
    if not isinstance(asset_mime, str) or asset_mime not in SAFE_ASSET_MIMES:
        raise ValueError(f"asset_mime must be one of {sorted(SAFE_ASSET_MIMES)}")
    if not isinstance(asset_uri, str):
        raise ValueError("asset_uri must be a string")
    _validate_safe_string(asset_uri, "asset_uri")

    raw_sha = hashlib.sha256(asset_bytes).hexdigest()
    bounds = [-1.0, -1.0, 1.0, 1.0]

    if asset_mime == "image/svg+xml":
        svg_text = _validate_svg_bytes(asset_bytes)
        base_layer = VisualLayer(
            id="carrier_asset",
            kind="vector_svg",
            z=0.0,
            data={
                "mime": asset_mime,
                "sha256": raw_sha,
                "uri": asset_uri,
                "svg": svg_text,
                "bounds": bounds,
            },
        )
    else:
        base_layer = VisualLayer(
            id="carrier_asset",
            kind="bitmap_ref",
            z=0.0,
            data={
                "mime": asset_mime,
                "sha256": raw_sha,
                "uri": asset_uri,
                "bounds": bounds,
            },
        )

    resolved_ref_points = dict(ref_points) if ref_points is not None else {}
    return BaseCarrier(
        carrier_kind="bound_asset",
        seed_hex=seed_hex,
        pack_id=None,
        constraints=None,
        asset_mime=asset_mime,
        asset_sha256=raw_sha,
        asset_uri=asset_uri,
        layers=(base_layer,),
        ref_points=resolved_ref_points,
        carrier_hash=raw_sha,
    )


def carrier_identity_digest(carrier: BaseCarrier, seed_hex: str) -> str:
    """Compute the invariant 64-hex identity digest of (BaseCarrier, birth seed)."""
    if not isinstance(carrier, BaseCarrier):
        raise ValueError("carrier must be a BaseCarrier")
    if not _is_hex64(seed_hex):
        raise ValueError("seed_hex must be 64 lowercase hex characters")
    if carrier.seed_hex != seed_hex:
        raise ValueError("carrier.seed_hex does not match seed_hex")
    return _canonical_sha256({"carrier": carrier.to_dict(), "seed_hex": seed_hex})


# ---------------------------------------------------------------------------
# Reversible Local-Transform Attachment Algebra
# ---------------------------------------------------------------------------


class AttachmentNotFoundError(KeyError, ValueError):
    """Raised when transforming an attachment object_id that is not mounted."""

    def __str__(self) -> str:
        return Exception.__str__(self)


@dataclass(frozen=True)
class LocalTransform:
    """Bounded local geometric transform relative to a reference point or origin."""

    x: float = 0.0
    y: float = 0.0
    z: float = 1.0
    scale: float = 1.0
    rotation_deg: float = 0.0
    ref_point: str | None = None

    def __post_init__(self) -> None:
        x = _require_finite_float(self.x, "LocalTransform.x")
        y = _require_finite_float(self.y, "LocalTransform.y")
        z = _require_finite_float(self.z, "LocalTransform.z")
        scale = _require_finite_float(self.scale, "LocalTransform.scale")
        rotation_deg = _require_finite_float(self.rotation_deg, "LocalTransform.rotation_deg")

        if x < -1.0 or x > 1.0:
            raise ValueError("LocalTransform.x must lie within [-1.0, 1.0]")
        if y < -1.0 or y > 1.0:
            raise ValueError("LocalTransform.y must lie within [-1.0, 1.0]")
        if scale <= 0.0 or scale > 4.0:
            raise ValueError("LocalTransform.scale must satisfy 0.0 < scale <= 4.0")
        if self.ref_point is not None:
            _require_non_empty_str(self.ref_point, "LocalTransform.ref_point")
            _validate_safe_string(self.ref_point, "LocalTransform.ref_point")

        object.__setattr__(self, "x", x)
        object.__setattr__(self, "y", y)
        object.__setattr__(self, "z", z)
        object.__setattr__(self, "scale", scale)
        object.__setattr__(self, "rotation_deg", rotation_deg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "x": self.x,
            "y": self.y,
            "z": self.z,
            "scale": self.scale,
            "rotation_deg": self.rotation_deg,
            "ref_point": self.ref_point,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> LocalTransform:
        if not isinstance(raw, Mapping):
            raise ValueError("LocalTransform.from_dict expects a mapping")
        unknown = set(raw.keys()) - {"x", "y", "z", "scale", "rotation_deg", "ref_point"}
        if unknown:
            raise ValueError(f"unknown LocalTransform fields: {sorted(unknown)}")
        return cls(
            x=raw.get("x", 0.0),
            y=raw.get("y", 0.0),
            z=raw.get("z", 1.0),
            scale=raw.get("scale", 1.0),
            rotation_deg=raw.get("rotation_deg", 0.0),
            ref_point=raw.get("ref_point"),
        )


_ATTACHMENT_FIELDS = frozenset(
    {
        "object_id",
        "visual_hash",
        "kind",
        "layer",
        "transform",
        "owner",
        "version",
    }
)


@dataclass(frozen=True)
class VisualAttachment:
    """Open-ended visual object mounted onto a BaseCarrier via LocalTransform."""

    object_id: str
    visual_hash: str
    kind: str
    layer: VisualLayer
    transform: LocalTransform = field(default_factory=LocalTransform)
    owner: str = ""
    version: int = 0

    def __post_init__(self) -> None:
        _require_non_empty_str(self.object_id, "VisualAttachment.object_id")
        _validate_safe_string(self.object_id, "VisualAttachment.object_id")
        if not _is_hex64(self.visual_hash):
            raise ValueError("VisualAttachment.visual_hash must be 64 lowercase hex characters")
        _require_non_empty_str(self.kind, "VisualAttachment.kind")
        _validate_safe_string(self.kind, "VisualAttachment.kind")
        if not isinstance(self.layer, VisualLayer):
            raise ValueError("VisualAttachment.layer must be a VisualLayer")
        if not isinstance(self.transform, LocalTransform):
            raise ValueError("VisualAttachment.transform must be a LocalTransform")
        if not isinstance(self.owner, str):
            raise ValueError("VisualAttachment.owner must be a string")
        _validate_safe_string(self.owner, "VisualAttachment.owner")
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 0:
            raise ValueError("VisualAttachment.version must be a non-negative integer")
        object.__setattr__(self, "version", int(self.version))

    def to_dict(self) -> dict[str, Any]:
        return {
            "object_id": self.object_id,
            "visual_hash": self.visual_hash,
            "kind": self.kind,
            "layer": self.layer.to_dict(),
            "transform": self.transform.to_dict(),
            "owner": self.owner,
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> VisualAttachment:
        if not isinstance(raw, Mapping):
            raise ValueError("VisualAttachment.from_dict expects a mapping")
        unknown = set(raw.keys()) - _ATTACHMENT_FIELDS
        if unknown:
            raise ValueError(f"unknown VisualAttachment fields: {sorted(unknown)}")
        for req in ("object_id", "visual_hash", "kind", "layer"):
            if req not in raw:
                raise ValueError(f"missing VisualAttachment field: {req}")
        raw_layer = raw["layer"]
        layer = raw_layer if isinstance(raw_layer, VisualLayer) else VisualLayer.from_dict(raw_layer)
        raw_transform = raw.get("transform")
        if raw_transform is None:
            transform = LocalTransform()
        elif isinstance(raw_transform, LocalTransform):
            transform = raw_transform
        else:
            transform = LocalTransform.from_dict(raw_transform)
        return cls(
            object_id=raw["object_id"],
            visual_hash=raw["visual_hash"],
            kind=raw["kind"],
            layer=layer,
            transform=transform,
            owner=raw.get("owner", ""),
            version=raw.get("version", 0),
        )


@dataclass(frozen=True, init=False)
class EmbodimentState:
    """Verified embodiment state pairing an immutable carrier with reversible attachments."""

    schema: str
    certificate: IdentityCertificate
    carrier: BaseCarrier
    attachments: tuple[VisualAttachment, ...]

    def __init__(
        self,
        schema: Any = EMBODIMENT_SCHEMA,
        certificate: Any = None,
        carrier: Any = None,
        attachments: Sequence[VisualAttachment] = (),
    ) -> None:
        if isinstance(schema, IdentityCertificate):
            if certificate is None and isinstance(carrier, BaseCarrier):
                resolved_carrier = carrier
                resolved_attachments = attachments
            elif carrier is not None:
                if attachments != ():
                    raise ValueError("duplicate attachments arguments")
                resolved_carrier = certificate
                resolved_attachments = carrier
            else:
                resolved_carrier = certificate
                resolved_attachments = attachments
            resolved_cert = schema
            resolved_schema = EMBODIMENT_SCHEMA
        else:
            resolved_schema = schema
            resolved_cert = certificate
            resolved_carrier = carrier
            resolved_attachments = attachments

        if not isinstance(resolved_schema, str) or resolved_schema != EMBODIMENT_SCHEMA:
            raise ValueError(f"EmbodimentState.schema must equal {EMBODIMENT_SCHEMA!r}")
        if not isinstance(resolved_cert, IdentityCertificate):
            raise ValueError("EmbodimentState.certificate must be an IdentityCertificate")
        if not isinstance(resolved_carrier, BaseCarrier):
            raise ValueError("EmbodimentState.carrier must be a BaseCarrier")

        ok, reason = verify_certificate(resolved_cert)
        if not ok:
            raise ValueError(f"EmbodimentState certificate verification failed: {reason}")
        if resolved_cert.seed_hex != resolved_carrier.seed_hex:
            raise ValueError("certificate.seed_hex does not match carrier.seed_hex")
        if resolved_cert.carrier_kind != resolved_carrier.carrier_kind:
            raise ValueError("certificate.carrier_kind does not match carrier.carrier_kind")
        if resolved_cert.carrier_hash != resolved_carrier.carrier_hash:
            raise ValueError("certificate.carrier_hash does not match carrier.carrier_hash")
        if resolved_cert.pack_id != resolved_carrier.pack_id:
            raise ValueError("certificate.pack_id does not match carrier.pack_id")
        if resolved_cert.asset_mime != resolved_carrier.asset_mime:
            raise ValueError("certificate.asset_mime does not match carrier.asset_mime")
        if resolved_cert.constraints_hash is not None:
            if resolved_cert.constraints_hash != compute_constraints_hash(
                resolved_carrier.constraints
            ):
                raise ValueError("certificate.constraints_hash does not match carrier.constraints")

        if not isinstance(resolved_attachments, Sequence) or isinstance(
            resolved_attachments, (str, bytes, bytearray)
        ):
            raise ValueError("EmbodimentState.attachments must be a sequence of VisualAttachment")
        seen_object_ids: set[str] = set()
        norm_attachments: list[VisualAttachment] = []
        for item in resolved_attachments:
            if not isinstance(item, VisualAttachment):
                raise ValueError("EmbodimentState.attachments items must be VisualAttachment")
            if item.object_id in seen_object_ids:
                raise ValueError(f"duplicate VisualAttachment object_id: {item.object_id!r}")
            seen_object_ids.add(item.object_id)
            norm_attachments.append(item)

        object.__setattr__(self, "schema", resolved_schema)
        object.__setattr__(self, "certificate", resolved_cert)
        object.__setattr__(self, "carrier", resolved_carrier)
        object.__setattr__(self, "attachments", tuple(norm_attachments))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "certificate": self.certificate.to_dict(),
            "carrier": self.carrier.to_dict(),
            "attachments": [att.to_dict() for att in self.attachments],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EmbodimentState:
        if not isinstance(raw, Mapping):
            raise ValueError("EmbodimentState.from_dict expects a mapping")
        unknown = set(raw.keys()) - {"schema", "certificate", "carrier", "attachments"}
        if unknown:
            raise ValueError(f"unknown EmbodimentState fields: {sorted(unknown)}")
        for req in ("certificate", "carrier"):
            if req not in raw:
                raise ValueError(f"missing EmbodimentState field: {req}")
        schema = raw.get("schema", EMBODIMENT_SCHEMA)
        raw_cert = raw["certificate"]
        cert = (
            raw_cert
            if isinstance(raw_cert, IdentityCertificate)
            else IdentityCertificate.from_dict(raw_cert)
        )
        raw_carrier = raw["carrier"]
        carrier = (
            raw_carrier if isinstance(raw_carrier, BaseCarrier) else BaseCarrier.from_dict(raw_carrier)
        )
        raw_atts = raw.get("attachments", ())
        if not isinstance(raw_atts, Sequence) or isinstance(raw_atts, (str, bytes, bytearray)):
            raise ValueError("EmbodimentState.attachments must be a sequence")
        attachments = tuple(
            item if isinstance(item, VisualAttachment) else VisualAttachment.from_dict(item)
            for item in raw_atts
        )
        return cls(
            schema=schema,
            certificate=cert,
            carrier=carrier,
            attachments=attachments,
        )


def attach_object(state: EmbodimentState, attachment: VisualAttachment) -> EmbodimentState:
    """Mount or update an attachment by object_id without mutating the prior state."""
    if not isinstance(state, EmbodimentState):
        raise ValueError("state must be an EmbodimentState")
    if not isinstance(attachment, VisualAttachment):
        raise ValueError("attachment must be a VisualAttachment")

    replaced = False
    updated: list[VisualAttachment] = []
    for existing in state.attachments:
        if existing.object_id == attachment.object_id:
            updated.append(attachment)
            replaced = True
        else:
            updated.append(existing)
    if not replaced:
        updated.append(attachment)
    return EmbodimentState(
        schema=state.schema,
        certificate=state.certificate,
        carrier=state.carrier,
        attachments=tuple(updated),
    )


def transform_object(
    state: EmbodimentState,
    object_id: str,
    transform: LocalTransform,
) -> EmbodimentState:
    """Update the LocalTransform of an existing attachment without mutating state."""
    if not isinstance(state, EmbodimentState):
        raise ValueError("state must be an EmbodimentState")
    _require_non_empty_str(object_id, "object_id")
    if not isinstance(transform, LocalTransform):
        raise ValueError("transform must be a LocalTransform")

    found = False
    updated: list[VisualAttachment] = []
    for existing in state.attachments:
        if existing.object_id == object_id:
            found = True
            updated.append(
                VisualAttachment(
                    object_id=existing.object_id,
                    visual_hash=existing.visual_hash,
                    kind=existing.kind,
                    layer=existing.layer,
                    transform=transform,
                    owner=existing.owner,
                    version=existing.version,
                )
            )
        else:
            updated.append(existing)
    if not found:
        raise AttachmentNotFoundError(f"attachment not found: {object_id!r}")
    return EmbodimentState(
        schema=state.schema,
        certificate=state.certificate,
        carrier=state.carrier,
        attachments=tuple(updated),
    )


def detach_object(state: EmbodimentState, object_id: str) -> EmbodimentState:
    """Idempotently remove an attachment by object_id without mutating state."""
    if not isinstance(state, EmbodimentState):
        raise ValueError("state must be an EmbodimentState")
    if not isinstance(object_id, str):
        raise ValueError("object_id must be a string")
    remaining = tuple(item for item in state.attachments if item.object_id != object_id)
    return EmbodimentState(
        schema=state.schema,
        certificate=state.certificate,
        carrier=state.carrier,
        attachments=remaining,
    )


def clear_attachments(state: EmbodimentState) -> EmbodimentState:
    """Remove all attachments and losslessly restore the bare base carrier state."""
    if not isinstance(state, EmbodimentState):
        raise ValueError("state must be an EmbodimentState")
    return EmbodimentState(
        schema=state.schema,
        certificate=state.certificate,
        carrier=state.carrier,
        attachments=(),
    )


def resolve_attachment_transform(
    carrier: BaseCarrier,
    attachment: VisualAttachment,
) -> dict[str, float]:
    """Resolve an attachment's LocalTransform against carrier ref_points or origin (0, 0, 0)."""
    if not isinstance(carrier, BaseCarrier):
        raise ValueError("carrier must be a BaseCarrier")
    if not isinstance(attachment, VisualAttachment):
        raise ValueError("attachment must be a VisualAttachment")
    t = attachment.transform
    if t.ref_point is not None and t.ref_point in carrier.ref_points:
        rp = carrier.ref_points[t.ref_point]
        ax, ay, az = rp.x, rp.y, rp.z
    else:
        ax, ay, az = 0.0, 0.0, 0.0
    return {
        "x": float(ax + t.x),
        "y": float(ay + t.y),
        "z": float(az + t.z),
        "scale": float(t.scale),
        "rotation_deg": float(t.rotation_deg),
    }


__all__ = [
    "AttachmentNotFoundError",
    "BaseCarrier",
    "CARRIER_KINDS",
    "CERT_SCHEMA",
    "EMBODIMENT_SCHEMA",
    "EmbodimentState",
    "IdentityCertificate",
    "LocalTransform",
    "RefPoint",
    "SAFE_ASSET_MIMES",
    "SEED_DOMAIN",
    "VISUAL_LAYER_KINDS",
    "VisualAttachment",
    "VisualLayer",
    "VisualPackManifest",
    "attach_object",
    "bind_custom_asset_carrier",
    "carrier_identity_digest",
    "clear_attachments",
    "compute_constraints_hash",
    "derive_birth_seed",
    "detach_object",
    "ed25519_sign",
    "ed25519_verify",
    "generate_keypair",
    "public_key_from_seed",
    "resolve_attachment_transform",
    "sample_procedural_carrier",
    "sign_certificate",
    "transform_object",
    "verify_certificate",
]
