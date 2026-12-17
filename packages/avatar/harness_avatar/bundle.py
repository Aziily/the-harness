"""Bundle loader, verifier, deterministic packer, and atomic slot mutator for .charpack."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any
import zipfile

from .models import (
    ALLOWED_SLOT_KEYS,
    CharacterManifest,
    MutableSlots,
    is_safe_rel_path,
)

MANIFEST_FILENAME = "manifest.json"
_ZIP_FIXED_DATE_TIME = (2026, 1, 1, 0, 0, 0)
_ZIP_SYMLINK_MODE = stat.S_IFLNK

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_or_api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}\b")),
    ("inline_credential", re.compile(r"(?i)\b(?:api_key|secret_key|access_token|password)\s*[:=]\s*\S{6,}")),
)

_PRIVATE_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_drive_path", re.compile(r"(?:^|[\s\"'=])[A-Za-z]:[\\/]")),
    ("windows_users_path", re.compile(r"(?i)[\\/]Users[\\/][^\\/\s]+")),
    ("unix_home_path", re.compile(r"(?:^|[\s\"'=])(?:/Users/|/home/|/root/|~/)")),
    ("file_uri", re.compile(r"(?i)\bfile://")),
)


def compute_bytes_sha256(data: bytes) -> str:
    """Compute lowercase hex SHA-256 of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(path: Path | str) -> str:
    """Compute lowercase hex SHA-256 of a file on disk."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def scan_manifest_hygiene(data: Any, *, prefix: str = "manifest") -> list[str]:
    """Scan all string values in a manifest for embedded secrets or private local paths."""
    findings: list[str] = []

    def _walk(node: Any, where: str) -> None:
        if isinstance(node, dict):
            for key, val in node.items():
                _walk(val, f"{where}.{key}")
        elif isinstance(node, list):
            for idx, val in enumerate(node):
                _walk(val, f"{where}[{idx}]")
        elif isinstance(node, str):
            for label, pattern in _SECRET_PATTERNS:
                if pattern.search(node):
                    findings.append(f"{where} contains prohibited secret pattern ({label})")
            for label, pattern in _PRIVATE_PATH_PATTERNS:
                if pattern.search(node):
                    findings.append(f"{where} contains prohibited private local path ({label})")

    _walk(data, prefix)
    return findings


def validate_manifest_dict(data: dict[str, Any]) -> CharacterManifest:
    """Validate raw manifest dictionary against protocol schema and hygiene rules."""
    manifest = CharacterManifest.from_dict(data)
    hygiene_errors = scan_manifest_hygiene(data)
    if hygiene_errors:
        raise ValueError("; ".join(hygiene_errors))
    return manifest


@dataclass(frozen=True)
class AuditReport:
    """Verification report produced by verify_charpack()."""

    ok: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    drifted_targets: tuple[str, ...] = ()
    manifest: CharacterManifest | None = None
    source_kind: str = ""

    @property
    def clean(self) -> bool:
        return self.ok and not self.drifted_targets

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "clean": self.clean,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "drifted_targets": list(self.drifted_targets),
            "source_kind": self.source_kind,
            "character_id": self.manifest.dna.id if self.manifest is not None else None,
        }


@dataclass(frozen=True)
class LoadedCharpack:
    """Verified, confined .charpack handle for either directory or zip archive sources."""

    manifest: CharacterManifest
    source: Path
    source_kind: str
    drifted_targets: tuple[str, ...] = ()
    files: tuple[str, ...] = ()

    def read_asset(self, rel_path: str) -> bytes:
        """Read a bundle asset safely after verifying path confinement."""
        if not is_safe_rel_path(rel_path):
            raise ValueError(f"unsafe bundle path: {rel_path!r}")
        if self.source_kind == "directory":
            root = self.source.resolve()
            candidate = self.source.joinpath(*rel_path.split("/"))
            if candidate.is_symlink():
                raise ValueError(f"symlink asset is not allowed: {rel_path!r}")
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root):
                raise ValueError(f"path escapes bundle root: {rel_path!r}")
            if not resolved.is_file():
                raise FileNotFoundError(f"asset not found in bundle: {rel_path!r}")
            return resolved.read_bytes()
        if self.source_kind == "archive":
            with zipfile.ZipFile(self.source, "r") as zf:
                try:
                    info = zf.getinfo(rel_path)
                except KeyError as exc:
                    raise FileNotFoundError(f"asset not found in archive: {rel_path!r}") from exc
                if _is_zip_symlink(info):
                    raise ValueError(f"symlink entry is not allowed in archive: {rel_path!r}")
                return zf.read(info)
        raise ValueError(f"unknown source_kind: {self.source_kind!r}")


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == _ZIP_SYMLINK_MODE


def _collect_dir_files(root: Path) -> tuple[list[str], list[str]]:
    """Walk a directory bundle, returning (safe_rel_paths, errors)."""
    errors: list[str] = []
    rel_paths: list[str] = []
    root_resolved = root.resolve()

    for current, dirnames, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        # Check directories for symlinks before descending.
        keep_dirs: list[str] = []
        for dname in sorted(dirnames):
            dpath = current_path / dname
            rel = dpath.relative_to(root).as_posix()
            if dpath.is_symlink():
                errors.append(f"symlink directory is forbidden inside bundle: {rel}")
                continue
            keep_dirs.append(dname)
        dirnames[:] = keep_dirs

        for fname in sorted(filenames):
            fpath = current_path / fname
            rel = fpath.relative_to(root).as_posix()
            if fpath.is_symlink():
                errors.append(f"symlink file is forbidden inside bundle: {rel}")
                continue
            if not is_safe_rel_path(rel):
                errors.append(f"unsafe relative file path inside bundle: {rel!r}")
                continue
            resolved = fpath.resolve()
            if not resolved.is_relative_to(root_resolved):
                errors.append(f"file escapes bundle root: {rel}")
                continue
            rel_paths.append(rel)

    return sorted(rel_paths), errors


def _audit_loaded_assets(
    manifest: CharacterManifest,
    read_bytes,
    has_file,
    errors: list[str],
    warnings: list[str],
) -> tuple[str, ...]:
    """Verify anchor hash, optional views, target entries, optional target hashes, and drift."""
    if not has_file(manifest.anchor.path):
        errors.append(f"anchor file missing: {manifest.anchor.path}")
    else:
        actual_anchor_sha = compute_bytes_sha256(read_bytes(manifest.anchor.path))
        if actual_anchor_sha != manifest.anchor.sha256:
            errors.append(
                f"anchor sha256 mismatch for {manifest.anchor.path}: "
                f"expected {manifest.anchor.sha256}, got {actual_anchor_sha}"
            )

    for view_name, view_path in sorted(manifest.anchor.views.items()):
        if not has_file(view_path):
            errors.append(f"anchor view '{view_name}' missing: {view_path}")

    drifted: list[str] = []
    for target_name, artifact in sorted(manifest.targets.items()):
        if not has_file(artifact.entry):
            errors.append(f"target '{target_name}' entry missing: {artifact.entry}")
        elif artifact.sha256 is not None:
            actual_target_sha = compute_bytes_sha256(read_bytes(artifact.entry))
            if actual_target_sha != artifact.sha256:
                errors.append(
                    f"target '{target_name}' sha256 mismatch for {artifact.entry}: "
                    f"expected {artifact.sha256}, got {actual_target_sha}"
                )
        if artifact.derived_from_anchor_sha256 != manifest.anchor.sha256:
            drifted.append(target_name)
            warnings.append(
                f"target '{target_name}' drifted from anchor.sha256 "
                f"(derived={artifact.derived_from_anchor_sha256[:12]}, anchor={manifest.anchor.sha256[:12]})"
            )
    return tuple(drifted)


def verify_charpack(source: Path | str, *, fail_on_drift: bool = False) -> AuditReport:
    """Verify a directory .charpack/ or zip .charpack archive and return an AuditReport."""
    path = Path(source)
    errors: list[str] = []
    warnings: list[str] = []

    if not path.exists():
        return AuditReport(ok=False, errors=(f"charpack path does not exist: {path}",))

    if path.is_dir():
        source_kind = "directory"
        if path.is_symlink():
            return AuditReport(ok=False, errors=("charpack root directory must not be a symlink",), source_kind=source_kind)
        files, walk_errors = _collect_dir_files(path)
        errors.extend(walk_errors)
        file_set = set(files)
        if MANIFEST_FILENAME not in file_set:
            errors.append(f"missing {MANIFEST_FILENAME} at bundle root")
            return AuditReport(ok=False, errors=tuple(errors), warnings=tuple(warnings), source_kind=source_kind)
        try:
            raw_manifest = json.loads((path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
            manifest = validate_manifest_dict(raw_manifest)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            errors.append(f"invalid {MANIFEST_FILENAME}: {exc}")
            return AuditReport(ok=False, errors=tuple(errors), warnings=tuple(warnings), source_kind=source_kind)

        drifted = _audit_loaded_assets(
            manifest,
            read_bytes=lambda rel: (path.joinpath(*rel.split("/"))).read_bytes(),
            has_file=lambda rel: rel in file_set,
            errors=errors,
            warnings=warnings,
        )
        if fail_on_drift and drifted:
            errors.append(f"drifted target(s) disallowed in strict mode: {', '.join(drifted)}")
        return AuditReport(
            ok=len(errors) == 0,
            errors=tuple(errors),
            warnings=tuple(warnings),
            drifted_targets=drifted,
            manifest=manifest,
            source_kind=source_kind,
        )

    if path.is_file():
        source_kind = "archive"
        if not zipfile.is_zipfile(path):
            return AuditReport(ok=False, errors=(f"not a valid zip .charpack archive: {path}",), source_kind=source_kind)
        try:
            with zipfile.ZipFile(path, "r") as zf:
                entries: dict[str, zipfile.ZipInfo] = {}
                for info in zf.infolist():
                    name = info.filename
                    if info.is_dir():
                        trimmed = name.rstrip("/")
                        if trimmed and not is_safe_rel_path(trimmed):
                            errors.append(f"unsafe directory entry in archive: {name!r}")
                        continue
                    if _is_zip_symlink(info):
                        errors.append(f"symlink entry is forbidden in archive: {name!r}")
                        continue
                    if not is_safe_rel_path(name):
                        errors.append(f"unsafe path entry in archive: {name!r}")
                        continue
                    if name in entries:
                        errors.append(f"duplicate path entry in archive: {name!r}")
                        continue
                    entries[name] = info

                if MANIFEST_FILENAME not in entries:
                    errors.append(f"missing {MANIFEST_FILENAME} at archive root")
                    return AuditReport(ok=False, errors=tuple(errors), warnings=tuple(warnings), source_kind=source_kind)

                try:
                    raw_manifest = json.loads(zf.read(entries[MANIFEST_FILENAME]).decode("utf-8"))
                    manifest = validate_manifest_dict(raw_manifest)
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                    errors.append(f"invalid {MANIFEST_FILENAME}: {exc}")
                    return AuditReport(ok=False, errors=tuple(errors), warnings=tuple(warnings), source_kind=source_kind)

                drifted = _audit_loaded_assets(
                    manifest,
                    read_bytes=lambda rel: zf.read(entries[rel]),
                    has_file=lambda rel: rel in entries,
                    errors=errors,
                    warnings=warnings,
                )
        except (OSError, zipfile.BadZipFile) as exc:
            return AuditReport(ok=False, errors=(f"failed to read archive: {exc}",), source_kind=source_kind)

        if fail_on_drift and drifted:
            errors.append(f"drifted target(s) disallowed in strict mode: {', '.join(drifted)}")
        return AuditReport(
            ok=len(errors) == 0,
            errors=tuple(errors),
            warnings=tuple(warnings),
            drifted_targets=drifted,
            manifest=manifest,
            source_kind=source_kind,
        )

    return AuditReport(ok=False, errors=(f"unsupported charpack source: {path}",))


def load_charpack(source: Path | str) -> LoadedCharpack:
    """Load and verify a .charpack directory or archive."""
    path = Path(source)
    report = verify_charpack(path)
    if not report.ok or report.manifest is None:
        raise ValueError("; ".join(report.errors) or f"invalid charpack: {path}")

    if report.source_kind == "directory":
        files, _ = _collect_dir_files(path)
    else:
        with zipfile.ZipFile(path, "r") as zf:
            files = sorted(info.filename for info in zf.infolist() if not info.is_dir())

    return LoadedCharpack(
        manifest=report.manifest,
        source=path,
        source_kind=report.source_kind,
        drifted_targets=report.drifted_targets,
        files=tuple(files),
    )


def pack_charpack(source_dir: Path | str, out_zip: Path | str, *, allow_drift: bool = True) -> Path:
    """Validate a directory bundle and pack it into a deterministic .charpack zip archive."""
    src = Path(source_dir)
    if not src.is_dir():
        raise ValueError(f"pack_charpack source must be a directory: {src}")
    report = verify_charpack(src, fail_on_drift=not allow_drift)
    if not report.ok:
        raise ValueError("; ".join(report.errors))

    files, walk_errors = _collect_dir_files(src)
    if walk_errors:
        raise ValueError("; ".join(walk_errors))

    out_path = Path(out_zip)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".charpack-", suffix=".tmp", dir=str(out_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for rel in sorted(files):
                data = src.joinpath(*rel.split("/")).read_bytes()
                info = zipfile.ZipInfo(filename=rel, date_time=_ZIP_FIXED_DATE_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3  # Unix
                info.external_attr = 0o100644 << 16
                zf.writestr(info, data)
        os.replace(tmp_path, out_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return out_path


def update_slots(charpack_dir: Path | str, **slot_updates: Any) -> CharacterManifest:
    """Atomically mutate only manifest.slots while proving dna and anchor remain invariant."""
    root = Path(charpack_dir)
    if not root.is_dir():
        raise ValueError(f"update_slots requires a directory charpack: {root}")
    unknown = sorted(set(slot_updates.keys()) - ALLOWED_SLOT_KEYS)
    if unknown:
        raise ValueError(
            "update_slots may only modify mutable slot fields "
            f"({', '.join(sorted(ALLOWED_SLOT_KEYS))}); rejected: {', '.join(unknown)}"
        )

    loaded = load_charpack(root)
    before_dict = loaded.manifest.to_dict()
    before_dna_bytes = json.dumps(before_dict["dna"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    before_anchor_bytes = json.dumps(before_dict["anchor"], sort_keys=True, separators=(",", ":")).encode("utf-8")

    merged_slots_dict = dict(before_dict["slots"])
    for key, value in slot_updates.items():
        if key == "accessories" and isinstance(value, tuple):
            merged_slots_dict[key] = list(value)
        else:
            merged_slots_dict[key] = value

    # Validate new slots and full manifest (including hygiene checks).
    new_slots = MutableSlots.from_dict(merged_slots_dict)
    candidate_dict = dict(before_dict)
    candidate_dict["slots"] = new_slots.to_dict()
    updated_manifest = validate_manifest_dict(candidate_dict)

    after_dict = updated_manifest.to_dict()
    after_dna_bytes = json.dumps(after_dict["dna"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    after_anchor_bytes = json.dumps(after_dict["anchor"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    if after_dna_bytes != before_dna_bytes or after_anchor_bytes != before_anchor_bytes:
        raise RuntimeError("invariant violation: dna or anchor changed during update_slots")

    manifest_path = root / MANIFEST_FILENAME
    payload = json.dumps(after_dict, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=str(root))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
        os.replace(tmp_path, manifest_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    return updated_manifest
