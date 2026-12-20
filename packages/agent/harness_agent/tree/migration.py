"""Lossless legacy agent self-check (`doctor`), dual-equivalence `upgrade`, and byte-exact `rollback` (SSOT).

Consumed by:
- CLI (`harness agent doctor` / `harness agent upgrade --dry-run|--apply|--rollback <id> [--force]`)
- `life__state` (`schema_health` read-only snapshot)
- Desktop App startup / migration verification

Guarantees (v2.1 Spec Section 5 & G7):
1. Immutable pre-upgrade backup: Git tag `backup/pre-upgrade-<id>` + full SHA-256 file snapshot.
2. Atomic staging & crash recovery: candidate nodes are staged & validated before live swap;
   any mid-apply exception rolls back automatically so zero half-written state persists.
3. 100% custom node preservation + plane conflict detection: never drops, renames, or silently
   overwrites custom nodes or plane-name collisions.
4. Dual-equivalence verification on real in-memory candidate `Tree`:
   - Selector execution equivalence: static priority preservation + zero-side-effect dry-run
     dispatch recorder verifying identical `(node, answer, count)` across colliding siblings.
   - Context-assembly render byte-equivalence: real `candidate_tree.assemble_context(...)`
     verified against `ExperienceStream.render_delta()` on both the identity's stream AND a
     non-empty synthetic private+shared probe stream.
5. Safe byte-for-byte `--rollback <backup_id>`:
   - Cleans up upgrade-created sidecars (e.g. `.experience.lock`, new `experience-meta.json`).
   - Detects any post-upgrade tree edits/additions (e.g. `c_later`), saves a pre-rollback
     safety snapshot + Git tag first, and refuses to discard later edits unless `--force` is passed.
6. Contract-driven builtin sync (no version fingerprints): the target of a required plane node is
   its current seed definition in `tree_git`. What the platform last wrote for that node (`base`)
   is read from the tree's own Git history, so `doctor` / `upgrade` tell an untouched builtin
   (replaced by the target) from one the agent or the owner edited (three-way merged field by
   field, condition clause by clause; their edits win where both sides changed). Every change is
   listed per node with its source and a field diff. Custom nodes are rewritten only by an
   explicit adapter, and only if dispatch stays identical on replayed history and boundary probes.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
from typing import Any, Callable, Iterable, Sequence

from harness.sdk import atomic_write
from harness_agent.memory.experience import ExperienceStream
from harness_agent.tree.reactions import (
    PRIVATE_CONTEXT_PROVIDERS,
    Tree,
    _IDLE_PROBE_EVENT,
    audit_nodes_topology,
    check_condition,
    holds,
)
from harness_agent.tree.tree_git import (
    ACTION_BEFORE_REPLY_NODE,
    COMMONS_ETIQUETTE_NODE,
    CONVERSATIONAL_PRESENCE_NODE,
    EXT_BEFORE_STOP_NODES,
    EXT_CALENDAR_NODES,
    EXT_CHANNELS_NODES,
    EXT_LEARNING_NODES,
    EXT_NEXTGEN_NODES,
    EXT_PLAN_MODE_NODES,
    NATURAL_VOICE_NODE,
    RULE_AUTONOMOUS_NODES,
    SEED_NODE_NAMES,
    T_MIN_NODES,
    TreeGitRepo,
    _canonical_node_payload,
    _node_filename,
    _run_git,
    load_nodes_from_dir,
    modulated_dispatch_layout,
    needs_modulated_dispatch_layout,
    tree_migration_lock,
    write_node_file,
)

SCHEMA_VERSION = "4plane-v2"
REQUIRED_PLANES: tuple[str, ...] = ("safety", "context_assembly", "dispatch", "self_maintenance")
_UPGRADE_PENDING_NAME = ".upgrade-pending.json"
_POST_UPGRADE_NAME = "post-upgrade.json"
_BACKUP_VERIFY_GIT_TIMEOUT = 15.0
_TRANSIENT_LOCK_FILENAMES: frozenset[str] = frozenset({
    ".experience.lock",
    ".upgrade.lock",
    _UPGRADE_PENDING_NAME,
})
_STATE_SIDECAR_FILENAMES: tuple[str, ...] = (
    "tree-stats.json",
    "experience-meta.json",
    "maintenance-state.json",
)
_SIDECAR_FILENAMES: tuple[str, ...] = (
    *_STATE_SIDECAR_FILENAMES,
    ".experience.lock",
)

# Canonical builtin context leaves whose parent moves from `root` to `context_assembly` on upgrade.
_BUILTIN_CONTEXT_LEAVES: frozenset[str] = frozenset({
    "base_context",
    "wake_context",
    "wake_spaces_context",
    "wake_calendar_context",
    "plan_mode_context",
    "shared_space_context",
    "natural_voice",
    "conversational_presence",
    "action_before_reply",
    "commons_etiquette",
})

# Canonical Plane 2 + Plane 4 nodes introduced by the 4-plane topology.
_CANONICAL_ALL_BY_NAME: dict[str, dict[str, Any]] = {
    n["name"]: _canonical_node_payload(n)
    for group in (
        T_MIN_NODES,
        EXT_CHANNELS_NODES,
        EXT_CALENDAR_NODES,
        EXT_PLAN_MODE_NODES,
        EXT_LEARNING_NODES,
        RULE_AUTONOMOUS_NODES,
        EXT_NEXTGEN_NODES,
        EXT_BEFORE_STOP_NODES,
        (NATURAL_VOICE_NODE, CONVERSATIONAL_PRESENCE_NODE, ACTION_BEFORE_REPLY_NODE, COMMONS_ETIQUETTE_NODE),
    )
    for n in group
}

# Every node the seed declares in this group, in seed order (a parent before its children): a
# selector the seed adds later is created on old trees before the leaves that move under it.
_NEXTGEN_REQUIRED_NODES: tuple[str, ...] = tuple(str(n["name"]) for n in EXT_NEXTGEN_NODES)
_BEFORE_STOP_REQUIRED_NODES: tuple[str, ...] = tuple(str(n["name"]) for n in EXT_BEFORE_STOP_NODES)

_FOUR_PLANE_REQUIRED_NODES: tuple[str, ...] = (
    "context_assembly",
    "experience_context",
    "shared_room_exp",
    "private_exp",
    "shadow_habits_ctx",
    "self_maintenance",
    "context_compaction",
    "own_consolidation",
    "experience_curation",
    "memory_consolidation",
    "tree_evolution",
    *_NEXTGEN_REQUIRED_NODES,
    *_BEFORE_STOP_REQUIRED_NODES,
)

_EXPERIENCE_PROVIDERS = frozenset({"action_ledger", "experience", "curated_experience_shared"})


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _collect_condition_facts(cond: Any, out: set[str]) -> None:
    if not isinstance(cond, dict):
        return
    if "fact" in cond and isinstance(cond["fact"], str):
        out.add(cond["fact"].strip())
    for key in ("all", "any"):
        sub = cond.get(key)
        if isinstance(sub, list):
            for child in sub:
                _collect_condition_facts(child, out)
    if isinstance(cond.get("not"), dict):
        _collect_condition_facts(cond["not"], out)


def _extract_probe_inputs(cond: Any, events_out: set[str], facts_out: dict[str, Any]) -> None:
    """Extract concrete event kinds and satisfying fact values from a BT condition for
    zero-side-effect dry-run dispatch equivalence verification."""
    if not isinstance(cond, dict):
        return
    if "event" in cond:
        ev = cond["event"]
        if isinstance(ev, str) and ev and ev != "*":
            events_out.add(ev)
        elif isinstance(ev, list):
            for item in ev:
                if isinstance(item, str) and item and item != "*":
                    events_out.add(item)
    if "fact" in cond and isinstance(cond["fact"], str):
        key = cond["fact"].strip()
        if "is" in cond:
            facts_out[key] = cond["is"]
        elif "in" in cond and isinstance(cond["in"], list) and cond["in"]:
            facts_out[key] = cond["in"][0]
        elif "gte" in cond:
            facts_out[key] = cond["gte"]
        elif "above" in cond and isinstance(cond["above"], (int, float)):
            facts_out[key] = cond["above"] + 1
        elif "lte" in cond:
            facts_out[key] = cond["lte"]
        elif "below" in cond and isinstance(cond["below"], (int, float)):
            facts_out[key] = cond["below"] - 1
    for key in ("all", "any"):
        sub = cond.get(key)
        if isinstance(sub, list):
            for child in sub:
                _extract_probe_inputs(child, events_out, facts_out)


def _read_trace_rows_readonly(identity_dir: Path, limit: int = 200) -> list[dict[str, Any]]:
    """Pure read-only loader for `decision-trace.jsonl` (never creates or mutates any file)."""
    trace_path = identity_dir / "decision-trace.jsonl"
    if not trace_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in trace_path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    except OSError:
        return []
    return rows


def _read_skills_readonly(identity) -> dict[str, dict[str, Any]]:
    """Pure read-only skill & CDL check-stats loader for `doctor()` (never creates directories,
    lock files, or mutates disk state)."""
    from harness_agent.memory.learning import CDL_FRONTMATTER_KEYS, parse_skill_md

    identity_dir = identity.directory if hasattr(identity, "directory") else Path(identity)
    library_dir = identity.library if hasattr(identity, "library") else (identity_dir / "library")
    skills_dir = identity_dir / "skills"
    out: dict[str, dict[str, Any]] = {}

    # 1. Read library/index.json (if present) for executable program skills + check stats
    index_path = library_dir / "index.json"
    lib_index: dict[str, Any] = {}
    if index_path.is_file():
        try:
            loaded = json.loads(index_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                lib_index = loaded
        except (OSError, ValueError):
            lib_index = {}

    for key, row in lib_index.items():
        if not isinstance(row, dict) or row.get("forgotten"):
            continue
        clean_key = str(key)
        is_candidate = clean_key.startswith("candidates/")
        rel = clean_key[len("candidates/"):] if is_candidate else clean_key
        if not rel.startswith("skills/") or not rel.endswith(".py"):
            continue
        if not is_candidate and not (library_dir / rel).is_file():
            continue
        stem = Path(rel).stem
        sname = str((row.get("memory") or {}).get("name") or stem).strip() or stem
        if sname in out and is_candidate:
            continue
        uses_map = row.get("uses_by_revision") if isinstance(row.get("uses_by_revision"), dict) else {}
        uses = uses_map.get(row.get("revision")) if isinstance(uses_map.get(row.get("revision")), dict) else {}
        entry: dict[str, Any] = {
            "name": sname,
            "archived": False,
            "checked": int(uses.get("checked") or 0),
            "achieved": int(uses.get("achieved") or 0),
            "unachieved": int(uses.get("unachieved") or 0),
            "check_disputed": int(uses.get("check_disputed") or 0),
            "pending": int(uses.get("pending") or 0),
            "achieve_rate": uses.get("achieve_rate"),
            "check_needs_repair": bool(uses.get("check_needs_repair", False)),
        }
        out[sname] = entry

    # 2. Read skills/<name>/SKILL.md + origin.json (if present)
    if skills_dir.is_dir():
        try:
            folders = sorted(p for p in skills_dir.iterdir() if p.is_dir())
        except OSError:
            folders = []
        for folder in folders:
            md_path = folder / "SKILL.md"
            if not md_path.is_file():
                continue
            try:
                parsed = parse_skill_md(md_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                continue
            cdl = {k: parsed[k] for k in CDL_FRONTMATTER_KEYS if k in parsed}
            origin: dict[str, Any] = {}
            origin_path = folder / "origin.json"
            if origin_path.is_file():
                try:
                    loaded_origin = json.loads(origin_path.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(loaded_origin, dict):
                        origin = loaded_origin
                except (OSError, ValueError):
                    origin = {}
            sname = folder.name
            if sname in out:
                out[sname].update(cdl)
            else:
                out[sname] = {
                    "name": sname,
                    "archived": False,
                    "checked": int(origin.get("checked") or 0),
                    "achieved": int(origin.get("achieved") or 0),
                    "unachieved": int(origin.get("unachieved") or 0),
                    "check_disputed": int(origin.get("check_disputed") or 0),
                    "pending": int(origin.get("pending") or 0),
                    "achieve_rate": origin.get("achieve_rate"),
                    "check_needs_repair": bool(origin.get("check_needs_repair", False)),
                    **cdl,
                }
    return out


def _known_trace_facts(identity_dir: Path) -> set[str]:
    """Read objective fact keys observed in historical `decision-trace.jsonl` (if any)."""
    trace_path = identity_dir / "decision-trace.jsonl"
    if not trace_path.is_file():
        return set()
    facts: set[str] = set()
    try:
        for line in trace_path.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            f = row.get("facts")
            if isinstance(f, dict):
                facts.update(str(k) for k in f)
    except OSError:
        pass
    return facts


def _normalize_backup_rel(rel: str) -> str:
    """Validate a backup relative POSIX path (forbids traversal, drive prefixes, and absolute paths)."""
    if not isinstance(rel, str):
        raise ValueError(f"invalid backup path entry: {rel!r}")
    norm = rel.replace("\\", "/").strip()
    if not norm or norm != rel or norm.startswith("/") or ":" in norm:
        raise ValueError(f"unsafe backup path {rel!r}")
    parts = norm.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"unsafe backup path {rel!r}")
    return norm


def _backup_inventory_digest(meta: dict[str, Any]) -> str:
    """Canonical SHA-256 digest over the immutable pre-upgrade backup inventory
    (`backup_id`, `identity`, `schema_version`, `git_tag`, `pre_upgrade_head`, `files`, `absent_files`).

    Invariant across post-upgrade metadata updates (`post_upgrade_*`, `created_sidecars`)
    while changing whenever ANY backed-up file, hash, `absent_files` entry, `git_tag`, or
    `pre_upgrade_head` is added, removed, or modified."""
    files_raw = meta.get("files") if isinstance(meta.get("files"), dict) else {}
    absent_raw = meta.get("absent_files") if isinstance(meta.get("absent_files"), list) else []
    canonical = {
        "backup_id": str(meta.get("backup_id") or ""),
        "identity": str(meta.get("identity") or ""),
        "schema_version": str(meta.get("schema_version") or ""),
        "git_tag": meta.get("git_tag"),
        "pre_upgrade_head": str(meta.get("pre_upgrade_head") or ""),
        "files": {str(k): str(v) for k, v in sorted(files_raw.items())},
        "absent_files": sorted(str(x) for x in absent_raw),
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _write_manifest_with_digest(backup_dir: Path, manifest_payload: dict[str, Any]) -> str:
    """Atomically write `manifest.json` and its companion `manifest.sha256` digest."""
    manifest_path = backup_dir / "manifest.json"
    atomic_write(
        manifest_path,
        json.dumps(manifest_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        private=True,
    )
    manifest_sha = _file_sha256(manifest_path)
    atomic_write(
        backup_dir / "manifest.sha256",
        f"{manifest_sha}  manifest.json\n",
        private=True,
    )
    return manifest_sha


def _verify_backup_archive(
    identity_dir: Path,
    backup_dir: Path,
    *,
    expected_backup_id: str | None = None,
    expected_git_tag: str | None = None,
    git_timeout: float | None = None,
    git_timeout_cache: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Single-source-of-truth (SSOT) read-only backup archive integrity verification consumed
    identically by `doctor()`, `rollback()`, `_inspect_pending_upgrade_locked()`, and startup
    `recover_pending_upgrade()`.

    Enforces three fail-closed layers before any caller trusts or restores a backup:
      1. `manifest.sha256` byte digest + bidirectional `backup_dir/files` <-> `manifest["files"]`
         path equality (no extra, missing, or traversal files) + per-file SHA-256 verification.
      2. Explicit rollback-scope accounting: every fixed state file in `_STATE_SIDECAR_FILENAMES`
         (`tree-stats.json`, `experience-meta.json`, `maintenance-state.json`) MUST appear in
         strictly one of `files` XOR `absent_files` (distinguishing never-existed from dropped),
         and `tree/manifest.json` + at least one `tree/nodes/*.json` MUST be backed up.
      3. External immutable Git anchor: `tree/.git` MUST be available (fail-closed when Git is
         unavailable or times out after `git_timeout`s), `refs/tags/<git_tag>` MUST be an annotated
         `tag` object whose body records matching `backup_id=`, `inventory_sha256=`, and
         `manifest_sha256=`, pointing to `pre_upgrade_head`, and `git ls-tree` on that tag MUST
         match the backed-up `tree/manifest.json` + `tree/nodes/*.json` set."""
    if not backup_dir.is_dir():
        raise ValueError(f"backup directory missing at {backup_dir}")
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"missing upgrade backup manifest at {manifest_path}")

    digest_path = backup_dir / "manifest.sha256"
    if not digest_path.is_file():
        missing_materials = ["manifest.sha256"]
        try:
            legacy_meta = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(legacy_meta, dict):
                if not isinstance(legacy_meta.get("absent_files"), list):
                    missing_materials.append("absent_files")
                if not str(legacy_meta.get("pre_upgrade_head") or "").strip():
                    missing_materials.append("pre_upgrade_head")
                if not str(legacy_meta.get("git_tag") or "").strip():
                    missing_materials.append("git_tag")
        except Exception:
            pass
        raise ValueError(
            f"missing backup manifest digest at {digest_path} "
            f"(legacy/incomplete backup missing verification material: {', '.join(missing_materials)})"
        )
    try:
        digest_raw = digest_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError(f"unreadable backup manifest digest at {digest_path}: {exc}") from exc
    expected_manifest_sha = digest_raw.split()[0].lower() if digest_raw else ""
    actual_manifest_sha = _file_sha256(manifest_path)
    if not expected_manifest_sha or actual_manifest_sha != expected_manifest_sha:
        raise ValueError(f"backup manifest.sha256 mismatch at {digest_path}")

    try:
        meta = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"corrupt upgrade backup manifest at {manifest_path}: {exc}") from exc
    if not isinstance(meta, dict):
        raise ValueError(f"corrupt upgrade backup manifest at {manifest_path}: expected JSON object")

    meta_bid = str(meta.get("backup_id") or "").strip()
    if not meta_bid:
        raise ValueError(f"backup manifest at {manifest_path} missing backup_id")
    if expected_backup_id and meta_bid != expected_backup_id:
        raise ValueError(
            f"backup_id mismatch in {manifest_path}: expected {expected_backup_id!r}, got {meta_bid!r}"
        )

    files_raw = meta.get("files")
    if not isinstance(files_raw, dict) or not files_raw:
        raise ValueError(f"empty or invalid files map in upgrade backup manifest {manifest_path}")

    files_map: dict[str, str] = {}
    for rel, expected_sha in files_raw.items():
        clean_rel = _normalize_backup_rel(rel)
        if not isinstance(expected_sha, str) or len(expected_sha) != 64:
            raise ValueError(f"invalid SHA-256 entry for {clean_rel!r} in {manifest_path}")
        try:
            int(expected_sha, 16)
        except ValueError as exc:
            raise ValueError(f"non-hex SHA-256 entry for {clean_rel!r} in {manifest_path}") from exc
        files_map[clean_rel] = expected_sha.lower()

    # Layer 1: Bidirectional files/ directory <-> manifest["files"] equality + per-file SHA-256.
    files_root = backup_dir / "files"
    if not files_root.is_dir():
        raise ValueError(f"backup files directory missing at {files_root}")
    files_root_resolved = files_root.resolve()
    actual_rels = {
        p.relative_to(files_root).as_posix()
        for p in files_root.rglob("*")
        if p.is_file()
    }
    expected_rels = set(files_map)
    extra_in_dir = sorted(actual_rels - expected_rels)
    missing_in_dir = sorted(expected_rels - actual_rels)
    if extra_in_dir or missing_in_dir:
        raise ValueError(
            f"backup directory/manifest mismatch in {backup_dir} "
            f"(extra_in_files_dir={extra_in_dir[:5]}, missing_in_files_dir={missing_in_dir[:5]})"
        )
    for rel, expected_sha in files_map.items():
        src = files_root / rel
        try:
            src_resolved = src.resolve()
            src_resolved.relative_to(files_root_resolved)
        except (OSError, ValueError) as exc:
            raise ValueError(f"unsafe backup file path {rel!r} in {backup_dir}") from exc
        if not src.is_file() or _file_sha256(src) != expected_sha:
            raise ValueError(f"backup integrity check failed for {rel!r} in {backup_dir}")

    # Layer 2: Explicit rollback-scope accounting (`files` XOR `absent_files`).
    absent_raw = meta.get("absent_files")
    if not isinstance(absent_raw, list):
        raise ValueError(f"backup manifest at {manifest_path} missing required absent_files list")
    absent_set: set[str] = set()
    for item in absent_raw:
        clean_abs = _normalize_backup_rel(item)
        absent_set.add(clean_abs)
    overlap = sorted(absent_set & expected_rels)
    if overlap:
        raise ValueError(f"backup manifest lists file(s) in both files and absent_files: {', '.join(overlap)}")
    unaccounted = [
        name for name in _STATE_SIDECAR_FILENAMES
        if (name in files_map) == (name in absent_set)
    ]
    if unaccounted:
        raise ValueError(
            f"backup rollback scope incomplete for state file(s): {', '.join(unaccounted)}"
        )
    if "tree/manifest.json" not in files_map:
        raise ValueError(f"backup manifest missing required tree/manifest.json in {backup_dir}")
    backed_tree_rels = {
        rel for rel in files_map
        if rel == "tree/manifest.json" or rel.startswith("tree/nodes/")
    }
    if not any(rel.startswith("tree/nodes/") for rel in backed_tree_rels):
        raise ValueError(f"backup manifest contains no tree/nodes/*.json files in {backup_dir}")

    # Layer 3: External immutable annotated Git tag anchor & `git ls-tree` reconciliation (fail-closed).
    git_tag = str(meta.get("git_tag") or "").strip()
    if not git_tag:
        raise ValueError(f"backup manifest at {manifest_path} missing required external git_tag anchor")
    if expected_git_tag and git_tag != expected_git_tag:
        raise ValueError(
            f"backup git_tag mismatch: expected {expected_git_tag!r}, manifest has {git_tag!r}"
        )
    tree_dir = identity_dir / "tree"
    git_repo = TreeGitRepo(tree_dir)
    if not git_repo.is_repo():
        raise ValueError(
            f"tree git repository unavailable at {tree_dir}; cannot verify external backup anchor {git_tag!r}"
        )
    if git_timeout_cache:
        raise ValueError(
            f"skipped git verification of external backup anchor {git_tag!r} because an earlier "
            f"git command timed out ({git_timeout_cache[0]})"
        )

    eff_git_timeout = _BACKUP_VERIFY_GIT_TIMEOUT if git_timeout is None else git_timeout

    def _git_verify(*git_args: str):
        proc = _run_git(tree_dir, *git_args, check=False, timeout=eff_git_timeout)
        if proc.returncode == 124:
            msg = (
                f"git command timed out after {eff_git_timeout}s while verifying external backup "
                f"anchor {git_tag!r}; check for stuck git processes or lock files under tree/.git"
            )
            if git_timeout_cache is not None and not git_timeout_cache:
                git_timeout_cache.append(
                    f"git timed out after {eff_git_timeout}s under tree/.git; "
                    "check for stuck git processes or lock files"
                )
            raise ValueError(msg)
        return proc

    repo_check = _git_verify("rev-parse", "--is-inside-work-tree")
    if repo_check.returncode != 0 or repo_check.stdout.strip() != "true":
        raise ValueError(
            f"tree git repository corrupted or unavailable at {tree_dir}; cannot verify external backup anchor {git_tag!r}"
        )
    tag_ref = f"refs/tags/{git_tag}"
    type_proc = _git_verify("cat-file", "-t", tag_ref)
    if type_proc.returncode != 0 or type_proc.stdout.strip() != "tag":
        raise ValueError(
            f"external backup git tag {git_tag!r} missing or not an annotated tag object"
        )
    cat_proc = _git_verify("cat-file", "tag", tag_ref)
    if cat_proc.returncode != 0:
        raise ValueError(f"failed to read annotated backup git tag {git_tag!r}")
    tag_header, _, tag_body = cat_proc.stdout.partition("\n\n")
    header_lines = set(tag_header.splitlines())
    if f"tag {git_tag}" not in header_lines or "type commit" not in header_lines:
        raise ValueError(f"malformed annotated backup git tag {git_tag!r}")
    tag_kv: dict[str, str] = {}
    for line in tag_body.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            tag_kv[k.strip()] = v.strip()
    if tag_kv.get("backup_id") != meta_bid:
        raise ValueError(
            f"external git tag {git_tag!r} backup_id mismatch "
            f"(tag={tag_kv.get('backup_id')!r}, manifest={meta_bid!r})"
        )
    expected_inv_sha = _backup_inventory_digest(meta)
    if tag_kv.get("inventory_sha256") != expected_inv_sha:
        raise ValueError(
            f"external git tag {git_tag!r} inventory_sha256 mismatch "
            f"(backup manifest was modified or incomplete)"
        )
    if tag_kv.get("manifest_sha256") != actual_manifest_sha:
        raise ValueError(
            f"external git tag {git_tag!r} manifest_sha256 mismatch "
            f"(backup manifest.json was modified or incomplete)"
        )
    tag_commit_proc = _git_verify("rev-parse", f"{tag_ref}^{{commit}}")
    if tag_commit_proc.returncode != 0 or not tag_commit_proc.stdout.strip():
        raise ValueError(f"failed to resolve commit for backup git tag {git_tag!r}")
    tag_commit = tag_commit_proc.stdout.strip()
    expected_pre_head = str(meta.get("pre_upgrade_head") or "").strip()
    if not expected_pre_head or tag_commit != expected_pre_head:
        raise ValueError(
            f"external git tag {git_tag!r} commit mismatch "
            f"(tag={tag_commit[:12]}, expected pre_upgrade_head={expected_pre_head[:12]})"
        )

    ls_proc = _git_verify("ls-tree", "-r", "--name-only", tag_ref)
    if ls_proc.returncode != 0:
        raise ValueError(f"failed to list tree files for backup git tag {git_tag!r}")
    tracked_tree_rels = {
        f"tree/{ln.strip()}"
        for ln in ls_proc.stdout.splitlines()
        if ln.strip() and (ln.strip() == "manifest.json" or ln.strip().startswith("nodes/"))
    }
    if not tracked_tree_rels or tracked_tree_rels != backed_tree_rels:
        missing_from_backup = sorted(tracked_tree_rels - backed_tree_rels)
        extra_in_backup = sorted(backed_tree_rels - tracked_tree_rels)
        raise ValueError(
            f"backup tree files disagree with git tag {git_tag!r} "
            f"(missing_from_backup={missing_from_backup[:5]}, extra_in_backup={extra_in_backup[:5]})"
        )

    return meta, files_map


def _backup_is_verified(
    identity_dir: Path,
    backup_dir: Path,
    *,
    expected_backup_id: str | None = None,
    git_timeout_cache: list[str] | None = None,
) -> bool:
    """Read-only boolean wrapper over SSOT `_verify_backup_archive()`."""
    try:
        _verify_backup_archive(
            identity_dir,
            backup_dir,
            expected_backup_id=expected_backup_id,
            git_timeout_cache=git_timeout_cache,
        )
        return True
    except (ValueError, RuntimeError, OSError):
        return False


def _list_backups(
    identity_dir: Path,
    *,
    git_timeout_cache: list[str] | None = None,
) -> list[dict[str, Any]]:
    broot = identity_dir / "backups"
    if not broot.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(broot.iterdir(), key=lambda x: x.name):
        if not p.is_dir() or not p.name.startswith("upgrade-"):
            continue
        mf = p / "manifest.json"
        if not mf.is_file():
            continue
        try:
            meta = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(meta, dict):
            bid = str(meta.get("backup_id") or p.name[len("upgrade-"):])
            verify_err: str | None = None
            try:
                _verify_backup_archive(
                    identity_dir,
                    p,
                    expected_backup_id=bid,
                    git_timeout_cache=git_timeout_cache,
                )
                verified = True
            except (ValueError, RuntimeError, OSError) as exc:
                verified = False
                verify_err = str(exc)
            row: dict[str, Any] = {
                "backup_id": bid,
                "created_at": meta.get("created_at"),
                "git_tag": meta.get("git_tag"),
                "file_count": len(meta.get("files") or {}),
                "verified": verified,
            }
            if verify_err:
                row["verification_error"] = verify_err
            out.append(row)
    return out


def _format_utc_ts(ts: Any) -> str:
    try:
        val = float(ts)
    except (TypeError, ValueError):
        return "unknown time"
    if val <= 0:
        return "unknown time"
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(val))


def pending_upgrade_remediation(
    identity_dir: Path,
    *,
    identity_id: str | None = None,
    backups: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Build read-only remediation guidance for an interrupted/unrecoverable pending upgrade.
    When a SHA-256-verified complete backup exists, guides restoring via `--rollback <id> --force`
    with its UTC timestamp and `pre-rollback` safety-snapshot notice. When no verified backup
    exists (e.g. legacy or damaged backups only), explains which verification material is missing,
    advises copying the identity directory and verifying completeness on the copy before touching
    the original, and NEVER recommends `--force` or bare-deleting `.upgrade-pending.json`."""
    ident_name = str(identity_id or identity_dir.name)
    all_backups = backups if backups is not None else _list_backups(identity_dir)
    verified_rows = [b for b in all_backups if b.get("verified")]
    unverified_rows = [b for b in all_backups if not b.get("verified")]
    steps: list[str] = []
    if verified_rows:
        latest_row = verified_rows[-1]
        latest = latest_row["backup_id"]
        ts_label = _format_utc_ts(latest_row.get("created_at"))
        steps.append(
            f"Restore from verified complete backup {latest!r} (pre-upgrade snapshot from {ts_label}; "
            f"rolls back to that pre-upgrade state and saves a pre-rollback safety snapshot under "
            f"{identity_dir / 'backups'} before overwriting): "
            f"the-harness agent upgrade --identity {ident_name} --rollback {latest} --force"
        )
    elif unverified_rows:
        reasons = "; ".join(
            f"{b['backup_id']}: {b.get('verification_error') or 'failed verification'}"
            for b in unverified_rows
        )
        steps.append(
            f"No verified complete backup archive was found under {identity_dir / 'backups'} "
            f"(verified backups require a manifest.sha256 digest and an annotated Git tag anchor "
            f"under refs/tags/backup/pre-upgrade-*; unverified backup(s): {reasons}). "
            f"Do not run rollback against an unverified archive; if you need to restore from a "
            f'legacy backup or pre-upgrade Git tag (git -C "{identity_dir / "tree"}" tag -l "backup/*") '
            f"using the version that created it, first copy the entire identity directory "
            f"({identity_dir}) and verify tree and state file completeness on the copy before "
            f"modifying the original."
        )
    else:
        steps.append(
            f"No verified complete backup archive was found under {identity_dir / 'backups'} "
            f"(verified backups require a manifest.sha256 digest and an annotated Git tag anchor "
            f"under refs/tags/backup/pre-upgrade-*). "
            f"Before attempting any manual restore or rollback from pre-upgrade Git tags "
            f'(git -C "{identity_dir / "tree"}" tag -l "backup/*") or an external backup copy, first '
            f"copy the entire identity directory ({identity_dir}) and verify tree and state file "
            f"completeness on the copy before modifying the original."
        )
    steps.append(
        "Keep .upgrade-pending.json intact until restoration from a verified complete backup "
        "finishes so a partially migrated tree is never loaded."
    )
    return steps


# Commit subjects this module writes itself; used to read its own earlier work back from history.
_UPGRADE_COMMIT_PREFIX = "upgrade:"
_PLATFORM_AUTHOR = "Harness System"
_OWNER_AUTHOR = "Owner"
_CONTRACT_FIELDS: tuple[str, ...] = (
    "parent", "order", "kind", "about", "when", "do", "policy", "selection", "tags", "decorator",
)


def _node_provenance(tree_dir: Path, name: str) -> dict[str, Any]:
    """Who last defined node `name`, read from the tree's Git history.

    A platform write is the commit that introduced the node file, any commit by the system
    author, and any commit this module made (`upgrade:` subject). `base` is the node as of the
    latest platform write; `touched_by` is `"owner"` / `"agent"` when a later commit edited the
    file, else `None`. Without history nothing is known and callers must not assume "untouched"."""
    out: dict[str, Any] = {"known": False, "base": None, "touched_by": None}
    rel = f"nodes/{_node_filename(name)}"
    try:
        log = _run_git(
            tree_dir, "log", "--format=%H%x1f%an%x1f%s", "--", rel,
            check=False, timeout=_BACKUP_VERIFY_GIT_TIMEOUT,
        )
    except Exception:
        return out
    rows = [ln.split("\x1f", 2) for ln in (log.stdout or "").splitlines() if ln.count("\x1f") >= 2]
    if log.returncode != 0 or not rows:
        return out
    later_authors: list[str] = []
    base_sha = rows[-1][0]
    for idx, (sha, author, subject) in enumerate(rows):
        if idx == len(rows) - 1 or author == _PLATFORM_AUTHOR or subject.startswith(_UPGRADE_COMMIT_PREFIX):
            base_sha = sha
            break
        later_authors.append(author)
    try:
        shown = _run_git(tree_dir, "show", f"{base_sha}:{rel}", check=False, timeout=_BACKUP_VERIFY_GIT_TIMEOUT)
        base = _canonical_node_payload(json.loads(shown.stdout)) if shown.returncode == 0 else None
    except Exception:
        base = None
    if base is None:
        return out
    out.update({
        "known": True,
        "base": base,
        "touched_by": ("owner" if _OWNER_AUTHOR in later_authors else "agent") if later_authors else None,
    })
    return out


_NO_MERGE: Any = object()


def _substitute_subtree(cond: Any, old: Any, new: Any) -> tuple[Any, int]:
    """Replace every occurrence of sub-condition `old` inside `cond` by `new`."""
    if cond == old:
        return deepcopy(new), 1
    if isinstance(cond, dict):
        hits = 0
        out: dict[str, Any] = {}
        for key, val in cond.items():
            if key in ("all", "any") and isinstance(val, list):
                items = []
                for item in val:
                    sub, n = _substitute_subtree(item, old, new)
                    items.append(sub)
                    hits += n
                out[key] = items
            elif key == "not" and isinstance(val, dict):
                out[key], n = _substitute_subtree(val, old, new)
                hits += n
            else:
                out[key] = deepcopy(val)
        return out, hits
    return deepcopy(cond), 0


def _combinator(cond: Any) -> str:
    if isinstance(cond, dict) and len(cond) == 1:
        key = next(iter(cond))
        if key in ("all", "any") and isinstance(cond[key], list):
            return key
    return ""


def _merge_condition(current: Any, base: Any, target: Any) -> Any:
    """Three-way merge of a `when` condition: apply the contract's change (`base -> target`) to
    `current`, keeping every clause the agent or owner added or removed. Returns `_NO_MERGE` when
    the two sides cannot be told apart structurally (the caller then keeps `current`)."""
    if current == base:
        return deepcopy(target)
    if target == base:
        return deepcopy(current)
    # The edit wrapped or embedded the platform's condition unchanged: swap that part.
    swapped, hits = _substitute_subtree(current, base, target)
    if hits:
        return swapped
    key = _combinator(base)
    if not key or _combinator(current) != key or _combinator(target) != key:
        return _NO_MERGE
    cur, bas, tgt = list(current[key]), list(base[key]), list(target[key])
    dropped = [c for c in bas if c not in tgt]
    added = [c for c in tgt if c not in bas]
    merged = list(cur)
    for old in dropped:
        if old in merged:
            merged.remove(old)
            continue
        # Both sides changed this clause. Only a nested all/any can be merged further.
        kind = _combinator(old)
        mine = [c for c in merged if _combinator(c) == kind and c not in bas] if kind else []
        theirs = [c for c in added if _combinator(c) == kind] if kind else []
        if len(mine) != 1 or len(theirs) != 1:
            return _NO_MERGE
        inner = _merge_condition(mine[0], old, theirs[0])
        if inner is _NO_MERGE:
            return _NO_MERGE
        merged[merged.index(mine[0])] = inner
        added.remove(theirs[0])
    merged.extend(c for c in added if c not in merged)
    return {key: merged} if merged else _NO_MERGE


def _merge_mapping(current: Any, base: Any, target: Any) -> Any | None:
    """Key-level three-way merge for a `decorator`; a key both sides changed stays as edited."""
    cur = dict(current) if isinstance(current, dict) else {}
    bas = dict(base) if isinstance(base, dict) else {}
    tgt = dict(target) if isinstance(target, dict) else {}
    merged = dict(cur)
    for key in set(bas) | set(tgt):
        if cur.get(key) == bas.get(key) and bas.get(key) != tgt.get(key):
            if key in tgt:
                merged[key] = deepcopy(tgt[key])
            else:
                merged.pop(key, None)
    return merged or None


def _merge_tags(current: Any, base: Any, target: Any) -> Any | None:
    cur, bas, tgt = (list(x) if isinstance(x, (list, tuple)) else [] for x in (current, base, target))
    merged = [t for t in cur if not (t in bas and t not in tgt)]
    merged.extend(t for t in tgt if t not in bas and t not in merged)
    return merged or None


def _three_way_node(
    current: dict[str, Any], base: dict[str, Any], target: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[str]]:
    """Field-wise three-way merge of one builtin node. Returns `(merged, changed_fields, kept)`:
    `changed_fields[f] = {before, after}` for fields the contract moved, `kept` the fields where
    the agent's or owner's own edit stands (including those both sides changed)."""
    merged = deepcopy(current)
    changed: dict[str, dict[str, Any]] = {}
    kept: list[str] = []
    for field in _CONTRACT_FIELDS:
        cur, bas, tgt = current.get(field), base.get(field), target.get(field)
        if cur == tgt:
            continue
        if bas == tgt:
            kept.append(field)  # the contract did not move this field; the edit stands
            continue
        if cur == bas:
            new = deepcopy(tgt)
        else:
            kept.append(field)  # both moved it: merge what can be merged, the edit wins the rest
            if field == "when":
                new = _merge_condition(cur, bas, tgt)
            elif field == "decorator":
                new = _merge_mapping(cur, bas, tgt)
            elif field == "tags":
                new = _merge_tags(cur, bas, tgt)
            else:
                new = _NO_MERGE
        if new is _NO_MERGE or new == cur:
            continue
        if new is None:
            merged.pop(field, None)
        else:
            merged[field] = new
        changed[field] = {"before": deepcopy(cur), "after": deepcopy(new)}
    return _canonical_node_payload(merged), changed, kept


def _field_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        f: {"before": deepcopy(before.get(f)), "after": deepcopy(after.get(f))}
        for f in (*_CONTRACT_FIELDS, "enabled")
        if before.get(f) != after.get(f)
    }


def _owner_authored(node: dict[str, Any]) -> bool:
    return (node.get("origin") or {}).get("by") == "owner"


def _role_mismatch(existing: dict[str, Any], canonical: dict[str, Any]) -> bool:
    """A required plane leaf whose action is not the one its plane role runs."""
    ex_do = existing.get("do") if isinstance(existing.get("do"), dict) else {}
    ca_do = canonical.get("do") if isinstance(canonical.get("do"), dict) else {}
    return canonical.get("kind") == "leaf" and "skill" in ca_do and ex_do.get("skill") != ca_do.get("skill")


def _scan_builtin_contract(
    nodes: dict[str, dict[str, Any]],
    tree_dir: Path | None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Compare every required plane node with its target seed definition.

    Returns `(replacements, findings)`. `replacements[name]` is the node to write (target for an
    untouched builtin, three-way merge for an edited one). Each finding carries `node`, `source`
    (`builtin` / `agent` / `owner`), `action` (`replace` / `merge` / `keep`), `reason`, and the
    field diff. Nothing here knows any past seed value: the only inputs are the target seed, the
    live node, and what the tree's history says the platform last wrote. Merge findings carry
    the platform's last write under `_base` for `_plan_contract` to verify against."""
    replacements: dict[str, dict[str, Any]] = {}
    findings: list[dict[str, Any]] = []
    for name in _FOUR_PLANE_REQUIRED_NODES:
        if name not in nodes or name not in _CANONICAL_ALL_BY_NAME:
            continue
        current = _canonical_node_payload(nodes[name])
        target = deepcopy(_CANONICAL_ALL_BY_NAME[name])
        target["enabled"] = bool(current.get("enabled", True))
        if current.get("invariant") != "soft" or current.get("kind") != target.get("kind"):
            continue
        if all(current.get(f) == target.get(f) for f in _CONTRACT_FIELDS):
            continue
        prov = _node_provenance(tree_dir, name) if tree_dir is not None else {"known": False}
        by_owner = _owner_authored(current) or prov.get("touched_by") == "owner"
        source = "owner" if by_owner else ("agent" if prov.get("touched_by") else "builtin")
        if _role_mismatch(current, target):
            # The slot does not run its plane's action. An owner's node is reported as a
            # collision by `_detect_plane_conflicts`; anyone else's is a stale placeholder.
            if by_owner:
                continue
            replacements[name] = target
            findings.append({
                "node": name, "source": source, "action": "replace", "reason": "plane_role_action",
                "fields": _field_diff(current, target),
            })
            continue
        if not prov.get("known"):
            findings.append({
                "node": name, "source": "unknown", "action": "keep", "reason": "no_history",
                "fields": _field_diff(current, target),
            })
            continue
        base = prov["base"]
        if source == "builtin" and all(current.get(f) == base.get(f) for f in _CONTRACT_FIELDS):
            replacements[name] = target
            findings.append({
                "node": name, "source": "builtin", "action": "replace", "reason": "seed_contract",
                "fields": _field_diff(current, target),
            })
            continue
        if source == "builtin":
            source = "agent"  # differs from the last platform write without a commit: an uncommitted edit
        merged, changed, kept = _three_way_node(current, base, target)
        if changed:
            replacements[name] = merged
        findings.append({
            "node": name, "source": source, "action": "merge" if changed else "keep",
            "reason": "seed_contract", "fields": changed, "kept_fields": kept, "_base": base,
        })
    return replacements, findings


def _static_gate_findings(nodes: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Custom or owner nodes inside a modulated competition that carry their own static pacing
    (`drive_gte`, `refractory`, `cooldown`). The dispatcher still honours these next to the
    moving threshold, so they are the author's setting: reported, never rewritten here."""
    out: list[dict[str, Any]] = []
    for name in sorted(nodes):
        node = nodes[name]
        parent = nodes.get(str(node.get("parent") or ""))
        if not isinstance(parent, dict) or str(parent.get("selection") or "").lower() != "modulated":
            continue
        if name in SEED_NODE_NAMES and not _owner_authored(node):
            continue
        gates: list[str] = []
        if "drive_gte" in json.dumps(node.get("when") or {}):
            gates.append("drive_gte")
        dec = node.get("decorator") if isinstance(node.get("decorator"), dict) else {}
        gates.extend(k for k in ("refractory", "cooldown") if dec.get(k))
        if gates:
            out.append({
                "node": name, "source": "owner" if _owner_authored(node) else "agent",
                "action": "keep", "reason": "static_gate_in_competition", "gates": gates,
            })
    return out


class UpgradeRefused(ValueError):
    """The behaviour gate turned the upgrade down before anything was written. `violations`
    lists, per leaf and event kind, which nodes took over what that leaf used to catch."""

    def __init__(self, message: str, violations: Iterable[dict[str, Any]] = ()) -> None:
        super().__init__(message)
        self.violations = [dict(v) for v in violations]


def _probe_event(kind: str) -> dict[str, Any]:
    """A synthesized event of `kind`. The idle tick takes the shape the runtime itself emits (it
    is not a world-scoped observation, so the generic world fallback does not see it)."""
    if kind == _IDLE_PROBE_EVENT["kind"]:
        return {**deepcopy(_IDLE_PROBE_EVENT), "addressed": False, "own": False}
    return {"kind": kind, "scope": "world", "data": {}, "addressed": False, "own": False}


def _clause_probe_values(cond: Any, out: list[tuple[str, Any, Any]], negated: bool = False) -> None:
    """Collect `(fact, satisfying value, violating value)` for every fact clause in `cond`; a
    clause under `not` is satisfied by the value that violates it."""
    if not isinstance(cond, dict):
        return
    if isinstance(cond.get("fact"), str):
        key = cond["fact"].strip()
        pair: tuple[Any, Any] | None = None
        if "is" in cond:
            val = cond["is"]
            pair = (val, (not val) if isinstance(val, bool) else None)
        elif isinstance(cond.get("in"), list) and cond["in"]:
            pair = (cond["in"][0], None)
        elif isinstance(cond.get("gte"), (int, float)):
            pair = (cond["gte"], cond["gte"] - 1)
        elif isinstance(cond.get("above"), (int, float)):
            pair = (cond["above"] + 1, cond["above"])
        elif isinstance(cond.get("lte"), (int, float)):
            pair = (cond["lte"], cond["lte"] + 1)
        elif isinstance(cond.get("below"), (int, float)):
            pair = (cond["below"] - 1, cond["below"])
        if pair is not None:
            out.append((key, pair[1], pair[0]) if negated else (key, pair[0], pair[1]))
    for key in ("all", "any"):
        if isinstance(cond.get(key), list):
            for child in cond[key]:
                _clause_probe_values(child, out, negated)
    if isinstance(cond.get("not"), dict):
        _clause_probe_values(cond["not"], out, not negated)


def _boundary_views(conditions: Iterable[Any], base_facts: dict[str, Any], now_ts: float) -> list[dict[str, Any]]:
    """Views that sit on each condition's edges: everything satisfied, then one fact clause at a
    time pushed just outside, for every event kind the conditions mention."""
    events: set[str] = set()
    clauses: list[tuple[str, Any, Any]] = []
    for cond in conditions:
        _extract_probe_inputs(cond, events, {})
        _clause_probe_values(cond, clauses)
    facts_ok = dict(base_facts)
    for key, good, _bad in clauses:
        facts_ok[key] = good
    variants = [facts_ok]
    for key, _good, bad in clauses:
        flipped = dict(facts_ok)
        flipped[key] = bad
        if flipped not in variants:
            variants.append(flipped)
    return [
        {"event": _probe_event(ev), "facts": dict(facts), "now": now_ts}
        for ev in sorted(events) or [""]
        for facts in variants
    ]


def _node_views(
    name: str, node_maps: Iterable[dict[str, dict[str, Any]]], base_facts: dict[str, Any], now_ts: float,
) -> list[dict[str, Any]]:
    """Boundary views for one node in which it can actually be reached: its own guard together
    with the guards of its ancestors, as each given node map has them."""
    conditions: list[Any] = []
    for nodes in node_maps:
        chain: list[Any] = []
        cur, seen = name, set()
        while cur in nodes and cur not in seen:
            seen.add(cur)
            chain.append(nodes[cur].get("when"))
            cur = str(nodes[cur].get("parent") or "")
        conditions.extend(reversed(chain))
    return _boundary_views(conditions, base_facts, now_ts)


def _trace_views(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rebuild dispatch views from recorded `decision-trace.jsonl` rows (event + facts as logged)."""
    views: list[dict[str, Any]] = []
    for row in rows:
        kind = str(row.get("event_kind") or "")
        facts = row.get("facts")
        if not kind or not isinstance(facts, dict):
            continue
        event = {
            "kind": kind,
            "scope": row.get("scope") or "world",
            "place": row.get("place"),
            "addressed": bool(row.get("addressed")),
            "data": deepcopy(row.get("data")) if isinstance(row.get("data"), dict) else {},
            "own": False,
        }
        if "from_owner" in row:
            event["from_owner"] = bool(row.get("from_owner"))
        try:
            now_ts = float(row.get("time") or 0.0)
        except (TypeError, ValueError):
            now_ts = 0.0
        views.append({"event": event, "facts": dict(facts), "now": now_ts or time.time()})
    return views


def _edit_preserved(
    name: str, current: dict[str, Any], base: dict[str, Any], merged: dict[str, Any],
    views: Sequence[dict[str, Any]],
) -> list[str]:
    """Check on concrete views that a merged builtin still carries the agent's / owner's edit of
    its condition: where the edit had switched the node off it stays off, where the edit had
    switched it on it stays on. Other edited fields are compared directly."""
    issues: list[str] = []
    try:
        w_cur, w_base, w_new = (check_condition(n.get("when") or {"always": True}) for n in (current, base, merged))
    except ValueError as exc:
        return [f"{name}: merged condition invalid: {exc}"]
    if w_cur != w_base:
        for view in views:
            cur_on, base_on, new_on = holds(w_cur, view), holds(w_base, view), holds(w_new, view)
            if base_on and not cur_on and new_on:
                issues.append(f"{name}: merged condition fires where the edit had switched it off")
                break
            if cur_on and not base_on and not new_on:
                issues.append(f"{name}: merged condition lost a case the edit had added")
                break
    return issues


_PROBE_BASE_FACTS: dict[str, Any] = {
    "asleep": False,
    "paused": False,
    "busy": False,
    "chat_busy": False,
    "place_thread_busy": False,
    "proactive_mode": "on",
    "pace_ok": True,
    "learning_mode": "on",
    "chat_others": False,
    "has_pending_work": False,
    "owner_active": False,
    "desktop_input_active": False,
}


def _plan_contract(
    nodes: dict[str, dict[str, Any]],
    tree_dir: Path | None,
    identity_dir: Path | None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Contract scan plus a check of every merge on replayed history and boundary views. A merge
    that would drop part of the agent's / owner's edit is not applied: the node stays as it is
    and the finding says why. The third value maps each edited builtin to what the platform last
    wrote for it."""
    replacements, findings = _scan_builtin_contract(nodes, tree_dir)
    bases: dict[str, dict[str, Any]] = {}
    trace: list[dict[str, Any]] | None = None
    for finding in findings:
        base = finding.pop("_base", None)
        name = finding["node"]
        if base is not None:
            bases[name] = base
        if finding["action"] != "merge" or base is None:
            continue
        if trace is None:
            trace = _trace_views(_read_trace_rows_readonly(identity_dir)) if identity_dir is not None else []
        current = _canonical_node_payload(nodes[name])
        merged = replacements[name]
        views = _boundary_views(
            [current.get("when"), base.get("when"), merged.get("when")], _PROBE_BASE_FACTS, time.time(),
        ) + trace
        issues = _edit_preserved(name, current, base, merged, views)
        if issues:
            replacements.pop(name, None)
            finding.update({"action": "keep", "reason": "merge_not_verified", "issues": issues})
    return replacements, findings, bases


def _detect_plane_conflicts(
    nodes: dict[str, dict[str, Any]],
    *,
    replaceable: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Detect collisions where a pre-existing node shares a required 4-plane name with a
    conflicting kind/action, or where a required plane node is disabled (Astra #1)."""
    conflicts: list[dict[str, Any]] = []
    replaceable_set = set(replaceable)
    for req_name in (*REQUIRED_PLANES, *_FOUR_PLANE_REQUIRED_NODES):
        if req_name not in nodes or req_name not in _CANONICAL_ALL_BY_NAME:
            continue
        existing = nodes[req_name]
        canonical = _CANONICAL_ALL_BY_NAME[req_name]
        ex_kind = str(existing.get("kind") or "")
        ca_kind = str(canonical.get("kind") or "")
        if ex_kind != ca_kind:
            conflicts.append({
                "node": req_name,
                "reason": "name_collision",
                "existing_kind": ex_kind,
                "expected_kind": ca_kind,
            })
            continue
        if ca_kind == "leaf":
            ex_do = existing.get("do") if isinstance(existing.get("do"), dict) else {}
            ca_do = canonical.get("do") if isinstance(canonical.get("do"), dict) else {}
            if "skill" in ca_do and ex_do.get("skill") != ca_do.get("skill"):
                if req_name not in replaceable_set:
                    conflicts.append({
                        "node": req_name,
                        "reason": "name_collision",
                        "existing_do": ex_do,
                        "expected_do": ca_do,
                    })
                    continue
            if "inject" in ca_do and "inject" not in ex_do:
                conflicts.append({
                    "node": req_name,
                    "reason": "name_collision",
                    "existing_do": ex_do,
                    "expected_do": ca_do,
                })
                continue
            if "block_stop" in ca_do and "block_stop" not in ex_do:
                conflicts.append({
                    "node": req_name,
                    "reason": "name_collision",
                    "existing_do": ex_do,
                    "expected_do": ca_do,
                })
                continue
        if not existing.get("enabled", True):
            conflicts.append({
                "node": req_name,
                "reason": "disabled_plane_node",
            })
    return conflicts


def _build_candidate_tree(base_tree: Tree, nodes: dict[str, dict[str, Any]]) -> Tree:
    """Construct a real in-memory candidate `Tree` over `nodes` (zero disk/Git writes)."""
    cand = base_tree.clone_memory()
    cand._mem_nodes = {k: _canonical_node_payload(v) for k, v in nodes.items()}
    cand._reload_from_disk()
    return cand


def _analyze_selector_customs(
    nodes: dict[str, dict[str, Any]],
    identity_dir: Path,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Identify custom nodes and flag any custom Selector children lacking historical trace
    fact coverage so upgrade preserves them strictly in place (`pending_review`)."""
    custom_names = sorted(n for n in nodes if n not in SEED_NODE_NAMES)
    trace_facts = _known_trace_facts(identity_dir)
    ambiguous: list[dict[str, Any]] = []
    for cname in custom_names:
        node = nodes[cname]
        parent_name = node.get("parent")
        parent = nodes.get(parent_name) if parent_name else None
        if parent is not None and parent.get("kind") == "selector":
            needed_facts: set[str] = set()
            _collect_condition_facts(node.get("when"), needed_facts)
            missing_facts = sorted(f for f in needed_facts if f not in trace_facts)
            if missing_facts or not trace_facts:
                ambiguous.append({
                    "node": cname,
                    "parent": parent_name,
                    "order": float(node.get("order") or 100.0),
                    "missing_trace_facts": missing_facts,
                    "action": "keep_in_place_pending_review",
                })
    return custom_names, ambiguous


def _record_dry_run_dispatch(tree: Tree, view: dict[str, Any]) -> list[tuple[str, str]]:
    """Zero-side-effect dry-run dispatch recorder: runs real `tree.judge_tick(view, record_use=False)`
    and captures the exact ordered execution sequence `[(node_name, canonical_answer_json), ...]`
    without aggregating counts, so `[A, B, A]` and `[A, A, B]` are strictly distinguished (Astra #3)."""
    res = tree.judge_tick(view, record_use=False)
    return [
        (
            str(item.get("node") or ""),
            json.dumps(item.get("answer") or {}, sort_keys=True, ensure_ascii=False),
        )
        for item in res.taken
    ]


def _check_selector_equivalence(
    before_nodes: dict[str, dict[str, Any]],
    after_nodes: dict[str, dict[str, Any]],
    *,
    before_tree: Tree | None = None,
    after_tree: Tree | None = None,
    upgraded_builtin_nodes: set[str] | frozenset[str] | None = None,
    modulated_selectors: set[str] | frozenset[str] | None = None,
    adapted_nodes: set[str] | frozenset[str] | None = None,
    trace_rows: Iterable[dict[str, Any]] | None = None,
    observed: dict[str, dict[str, int]] | None = None,
    consequences: dict[str, int] | None = None,
    probe_every_condition: bool = False,
    edited_builtins: dict[str, str] | None = None,
    violations: list[dict[str, Any]] | None = None,
) -> tuple[bool, list[str]]:
    """Verify every pre-existing `Selector` preserves exact child membership & priority order
    AND run a real zero-side-effect dry-run dispatch recorder over `before_tree` vs `after_tree`
    to confirm identical first-action name, args, order, and count on colliding probes (G7 / Astra #3).

    A dispatch that differs is judged by who lost the event:
    - a custom, learned or owner leaf (or a builtin kept as its agent / owner edit left it, named
      in `edited_builtins`) that caught it before and no longer does: refused, whoever took it;
    - an untouched builtin leaf: it may hand an idle tick to a node the contract changed; any
      other event it loses, or a loss no contract change explains, is refused;
    - a node the contract changed, or nobody: the contract's own effect, counted in `observed`
      and `consequences`.
    Refusals are tallied per leaf, event kind and taker into `violations`."""
    issues: list[str] = []
    upgraded_set = set(upgraded_builtin_nodes or ())
    # A node rewritten by an adapter may read differently but has to dispatch identically, so its
    # text is not compared and it is never filtered out of the dry-run comparison below.
    adapted_set = set(adapted_nodes or ())
    # Children of a selector switched to modulated competition intentionally stop following a
    # fixed first-match order; membership, declared order, `when` and `do` of every custom child
    # are still checked strictly below, only the dry-run winner comparison skips them.
    competing: set[str] = set()
    for sel in modulated_selectors or ():
        stack = [sel]
        while stack:
            cur = stack.pop()
            for n in after_nodes.values():
                if n.get("parent") == cur and n["name"] not in competing:
                    competing.add(n["name"])
                    stack.append(n["name"])
    for sname, snode in before_nodes.items():
        if snode.get("kind") != "selector":
            continue
        if sname not in after_nodes or after_nodes[sname].get("kind") != "selector":
            issues.append(f"selector {sname!r} missing or kind changed")
            continue
        if after_nodes[sname].get("when") != snode.get("when") and sname not in upgraded_set:
            issues.append(f"selector {sname!r} parent guard changed")
        # Where the contract puts its own nodes is the declared change; what that does to
        # everything else is judged on the replay below. The other children keep their order.
        before_kids = sorted(
            (n for n in before_nodes.values() if n.get("parent") == sname and n["name"] not in upgraded_set),
            key=lambda n: (float(n.get("order") or 100.0), str(n["name"])),
        )
        before_names = [n["name"] for n in before_kids]
        after_kids = sorted(
            (n for n in after_nodes.values()
             if n.get("parent") == sname and n["name"] in before_nodes and n["name"] not in upgraded_set),
            key=lambda n: (float(n.get("order") or 100.0), str(n["name"])),
        )
        after_names = [n["name"] for n in after_kids]
        if before_names != after_names:
            issues.append(f"selector {sname!r} child order changed: {before_names} -> {after_names}")
        for cname in before_names:
            if cname in upgraded_set or cname in adapted_set:
                continue
            if after_nodes[cname].get("when") != before_nodes[cname].get("when"):
                issues.append(f"selector child {cname!r} condition changed")
            if after_nodes[cname].get("do") != before_nodes[cname].get("do"):
                issues.append(f"selector child {cname!r} action changed")

    # Real dry-run full-tree dispatch comparison across synthesized colliding probes (Astra #3).
    if before_tree is not None and after_tree is not None:
        probe_events: set[str] = {"owner.message", "intention.due", "skill.escalated"}
        probe_facts = dict(_PROBE_BASE_FACTS)
        for node in before_nodes.values():
            _extract_probe_inputs(node.get("when"), probe_events, probe_facts)
        now_ts = time.time()
        views = [
            {"event": _probe_event(ev_kind), "facts": dict(probe_facts), "now": now_ts}
            for ev_kind in sorted(probe_events)
        ]
        # Leaves nobody may take an event from: custom and learned leaves, owner nodes, and
        # builtins kept the way an agent / owner edit left them.
        protected: dict[str, str] = {}
        for name, node in before_nodes.items():
            if _owner_authored(node):
                protected[name] = "owner"
            elif name not in SEED_NODE_NAMES:
                protected[name] = "agent"
        for name, source in (edited_builtins or {}).items():
            protected.setdefault(name, source)
        # Edges of every condition this upgrade rewrites, on both sides of the rewrite, and the
        # events this identity actually saw.
        # `probe_every_condition` walks the edges of every guard in the tree, which is what shows
        # a rewritten leaf catching an event its siblings' guards used to leave alone.
        rewritten = sorted(
            n for n in (set(before_nodes) if probe_every_condition else (upgraded_set | adapted_set))
            if n in before_nodes and n in after_nodes
        )
        views.extend(_boundary_views(
            [nodes[n].get("when") for n in rewritten for nodes in (before_nodes, after_nodes)],
            probe_facts, now_ts,
        ) if rewritten else [])
        # Every rewritten node, and every leaf when the contract changes something, on the edges
        # of its own guard with its ancestors' guards open: views in which that node is the one
        # that catches the event.
        reachable = set(rewritten)
        if upgraded_set:
            reachable |= {
                n for n, node in before_nodes.items()
                if n not in competing and node.get("kind") not in ("selector", "parallel")
            }
        for name in sorted(reachable):
            views.extend(_node_views(name, (before_nodes, after_nodes), _PROBE_BASE_FACTS, now_ts))
        views.extend(_trace_views(trace_rows or ()))
        seen_views: set[str] = set()
        idle_kind = _IDLE_PROBE_EVENT["kind"]
        lost: dict[tuple[str, str, str, tuple[str, ...]], int] = {}
        unexplained = 0
        for view in views:
            view_key = json.dumps(view, sort_keys=True, ensure_ascii=False, default=str)
            if view_key in seen_views:
                continue
            seen_views.add(view_key)
            rec_before = _record_dry_run_dispatch(before_tree, view)
            rec_after = _record_dry_run_dispatch(after_tree, view)
            declared_before = [item for item in rec_before if item[0] in upgraded_set]
            declared_after = [item for item in rec_after if item[0] in upgraded_set]
            if observed is not None:
                fired_before = {item[0] for item in declared_before}
                fired_after = {item[0] for item in declared_after}
                for name in fired_after - fired_before:
                    observed.setdefault(name, {"newly_fires": 0, "no_longer_fires": 0})["newly_fires"] += 1
                for name in fired_before - fired_after:
                    observed.setdefault(name, {"newly_fires": 0, "no_longer_fires": 0})["no_longer_fires"] += 1
            if rec_before == rec_after:
                continue
            ev_kind = str((view.get("event") or {}).get("kind") or "")
            contract_moved = declared_before != declared_after
            takers = tuple(sorted({n for n, _ in rec_after if (n, _) not in rec_before}))
            refused = False
            for item in rec_before:
                name = item[0]
                if item in rec_after or name in competing:
                    continue
                # `name` caught this event before and does not after (or answers it differently).
                if name in upgraded_set:
                    continue  # the contract changed this node itself: declared
                source = protected.get(name)
                if source is None:
                    if ev_kind == idle_kind and any(t in upgraded_set for t in takers):
                        continue  # an idle tick moving from a builtin to a contract-changed node
                    if not contract_moved:
                        refused = True
                        if unexplained < 20:
                            issues.append(
                                f"dry-run dispatch mismatch on event={ev_kind!r}: "
                                f"before={rec_before} after={rec_after}"
                            )
                        unexplained += 1
                        continue
                    source = "builtin"
                refused = True
                key = (name, source, ev_kind, takers)
                lost[key] = lost.get(key, 0) + 1
            skip = upgraded_set | competing
            if not refused and not contract_moved and (
                [item for item in rec_before if item[0] not in skip]
                != [item for item in rec_after if item[0] not in skip]
            ):
                # something newly answers, or the order changed, with no contract change on this
                # view to explain it
                refused = True
                if unexplained < 20:
                    issues.append(
                        f"dry-run dispatch mismatch on event={ev_kind!r}: before={rec_before} after={rec_after}"
                    )
                unexplained += 1
            if not refused and consequences is not None:
                moved_names = (
                    {n for n, _ in rec_before if n not in upgraded_set}
                    ^ {n for n, _ in rec_after if n not in upgraded_set}
                )
                for name in moved_names:
                    consequences[name] = consequences.get(name, 0) + 1
        for (name, source, ev_kind, takers), count in sorted(lost.items()):
            entry = {"leaf": name, "source": source, "event": ev_kind, "taken_by": list(takers), "views": count}
            if violations is not None:
                violations.append(entry)
            issues.append(
                f"{source} leaf {name!r} no longer catches event={ev_kind!r} on {count} view(s); "
                f"taken by {list(takers) or 'nobody'}"
            )

    return len(issues) == 0, issues


def _candidate_experience_providers(after_tree: Tree, *, is_shared: bool) -> set[str]:
    """Evaluate active experience providers using the REAL candidate `Tree.assemble_context(...)`."""
    view = {
        "action": {"name": "respond", "verb": "respond", "job_kind": "owner"},
        "facts": {
            "chat_others": bool(is_shared),
            "chat_mode": "auto",
            "chat_trust": "local_commons" if is_shared else "private",
        },
        "now": time.time(),
    }
    assembled = after_tree.assemble_context(view, record_use=False)
    provs = {p for p in (assembled.get("providers") or ()) if p in _EXPERIENCE_PROVIDERS}
    if is_shared:
        provs -= set(PRIVATE_CONTEXT_PROVIDERS)
    return provs


def _check_render_parity(identity, after_tree: Tree) -> tuple[bool, list[str]]:
    """Verify byte-for-byte rendering parity between `ExperienceStream.render_delta()` and
    REAL `after_tree.assemble_context()` providers on BOTH the identity's persisted stream AND
    a non-empty synthetic private+shared probe stream (G7 / Astra #1)."""
    issues: list[str] = []
    priv_provs = _candidate_experience_providers(after_tree, is_shared=False)
    shared_provs = _candidate_experience_providers(after_tree, is_shared=True)

    # 1. Parity against identity's real persisted experience stream (if non-empty or empty).
    stream = ExperienceStream(identity.directory)
    for chat_id, trust, provs in (
        ("main", "private_owner", priv_provs),
        ("place-commons-room-lounge", "local_commons", shared_provs),
    ):
        old_block, old_seq = stream.render_delta(for_chat=chat_id, target_trust=trust, after_seq=0)
        new_block, new_seq = stream.render_for_providers(
            for_chat=chat_id, target_trust=trust, providers=provs, after_seq=0
        )
        if old_block != new_block or old_seq != new_seq:
            issues.append(
                f"render parity mismatch for {chat_id} ({trust}): "
                f"len(old)={len(old_block)} seq={old_seq} vs len(new)={len(new_block)} seq={new_seq}"
            )

    # 2. Non-empty synthetic probe stream (guards against vacuous empty-stream parity!).
    with tempfile.TemporaryDirectory(prefix="harness-mig-parity-") as probe_dir:
        probe = ExperienceStream(Path(probe_dir))
        probe.append(
            chat="place-probe-priv", place="project:probe", trust="private_owner",
            speaker="owner", speaker_role="owner", text="MIGPROBE_PRIV private detail",
        )
        probe.append(
            chat="place-commons-room-dev", place="#dev", trust="local_commons",
            speaker="peer:opus", speaker_role="peer", text="MIGPROBE_PUB shared detail",
        )
        for chat_id, trust, provs in (
            ("main", "private_owner", priv_provs),
            ("place-commons-room-lounge", "local_commons", shared_provs),
        ):
            old_b, old_s = probe.render_delta(for_chat=chat_id, target_trust=trust, after_seq=0)
            new_b, new_s = probe.render_for_providers(
                for_chat=chat_id, target_trust=trust, providers=provs, after_seq=0
            )
            if old_b != new_b or old_s != new_s:
                issues.append(f"non-empty probe parity mismatch for {chat_id} ({trust})")
            if trust == "private_owner" and ("MIGPROBE_PRIV" not in new_b or "MIGPROBE_PUB" not in new_b):
                issues.append("private probe missing expected private/public markers")
            if trust == "local_commons" and ("MIGPROBE_PUB" not in new_b or "MIGPROBE_PRIV" in new_b):
                issues.append("shared room probe failed bidirectional I8 exposure gate")

    return len(issues) == 0, issues


def doctor(identity) -> dict[str, Any]:
    """Strictly read-only self-check of an identity's Behavior Tree & state schema health (SSOT).

    Holds `tree_migration_lock` across pending-marker inspection and tree load so a concurrent
    `upgrade()` can never race `doctor()`. Never mutates `.upgrade-pending.json` or any tree file;
    when an interrupted/corrupt pending upgrade is detected, returns structured diagnostics with
    `status='upgrade_interrupted'`, `ok=False`, and verified-backup recovery guidance (M3)."""
    pending_path = identity.directory / _UPGRADE_PENDING_NAME
    pending_upgrade = False
    pending_recoverable = False
    pending_backup_id: str | None = None
    pending_err: str | None = None
    load_err: str | None = None

    git_timeout_cache: list[str] = []
    with tree_migration_lock(identity.directory):
        if pending_path.is_file():
            pending_upgrade = True
            try:
                info = _inspect_pending_upgrade_locked(
                    identity.directory,
                    git_timeout_cache=git_timeout_cache,
                )
                if info is not None:
                    pending_recoverable = True
                    pending_backup_id = str(info[0].get("backup_id") or info[2].get("backup_id") or "")
            except RuntimeError as exc:
                pending_err = str(exc)

        tree_dir = identity.directory / "tree"
        manifest: dict[str, Any] = {"format": 0, "root": "root"}
        nodes: dict[str, dict[str, Any]] = {}
        if tree_dir.is_dir():
            try:
                manifest, nodes = load_nodes_from_dir(tree_dir)
            except Exception as exc:
                load_err = str(exc)
        git_repo = TreeGitRepo(tree_dir)
        if not tree_dir.is_dir():
            git_status = {"git": False, "clean": True, "dirty": []}
        elif git_timeout_cache:
            git_status = {
                "git": True,
                "branch": "",
                "head": "",
                "clean": False,
                "dirty": [],
                "error": f"skipped git status because an earlier git command timed out ({git_timeout_cache[0]})",
                "timed_out": True,
            }
        else:
            git_status = git_repo.status(timeout=_BACKUP_VERIFY_GIT_TIMEOUT)
            if git_status.get("timed_out"):
                git_timeout_cache.append(
                    f"git status timed out after {_BACKUP_VERIFY_GIT_TIMEOUT}s under tree/.git; "
                    "check for stuck git processes or lock files"
                )
        backups = _list_backups(identity.directory, git_timeout_cache=git_timeout_cache)
        exp_epoch = ExperienceStream(identity.directory).epoch()
        contract_replacements, contract_findings, _bases = _plan_contract(
            nodes,
            tree_dir if (tree_dir.is_dir() and not git_timeout_cache) else None,
            identity.directory,
        )

    planes = {p: (p in nodes) for p in REQUIRED_PLANES}
    missing_planes = [p for p in REQUIRED_PLANES if p not in nodes]
    missing_nodes = [n for n in _FOUR_PLANE_REQUIRED_NODES if n not in nodes]
    outdated_nodes = [n for n in _FOUR_PLANE_REQUIRED_NODES if n in contract_replacements]
    contract_findings = [*contract_findings, *_static_gate_findings(nodes)]
    misplaced_context = sorted(
        name for name in _BUILTIN_CONTEXT_LEAVES
        if name in nodes and nodes[name].get("parent") == "root"
    )
    modulated_pending = bool(nodes) and needs_modulated_dispatch_layout(nodes)
    plane_conflicts = _detect_plane_conflicts(nodes, replaceable=contract_replacements)
    custom_names, ambiguous_selectors = _analyze_selector_customs(nodes, identity.directory)
    legacy_learning = sorted(n for n in ("learning_evolution", "dreaming", "quiet_review") if n in nodes)
    topology_audit = audit_nodes_topology(
        nodes,
        recent_traces=_read_trace_rows_readonly(identity.directory),
        skills=_read_skills_readonly(identity),
    )

    issues: list[str] = []
    if pending_upgrade:
        if pending_err:
            issues.append(f"Interrupted upgrade cannot be auto-recovered: {pending_err}")
        else:
            issues.append(
                f"Interrupted upgrade marker present (recoverable backup {pending_backup_id!r}); "
                "tree was not modified by read-only doctor"
            )
    if load_err:
        issues.append(f"Failed to parse tree files: {load_err}")
    if not tree_dir.is_dir() or not nodes:
        issues.append("Behavior Tree directory not initialized")
    if missing_planes:
        issues.append("Missing plane(s): " + ", ".join(missing_planes))
    if missing_nodes:
        issues.append("Missing 4-plane node(s): " + ", ".join(missing_nodes))
    if outdated_nodes:
        issues.append("Builtin node(s) behind the current seed contract: " + ", ".join(outdated_nodes))
    if misplaced_context:
        issues.append("Builtin context leaf(ves) still directly under root: " + ", ".join(misplaced_context))
    if modulated_pending:
        issues.append("Autonomous wakes still on fixed order/cooldowns outside the modulated competition")
    for conf in plane_conflicts:
        issues.append(f"Plane conflict on {conf['node']!r}: {conf['reason']}")
    if git_status.get("timed_out") or git_timeout_cache:
        issues.append(str(git_status.get("error") or git_timeout_cache[0]))
    elif not git_status.get("clean", True):
        issues.append("Behavior Tree git worktree has uncommitted changes")

    has_name_collision = any(c.get("reason") == "name_collision" for c in plane_conflicts)
    git_timed_out = bool(git_status.get("timed_out") or git_timeout_cache)
    if pending_upgrade:
        status = "upgrade_interrupted"
    elif git_timed_out or not nodes or not git_status.get("clean", True) or has_name_collision or load_err:
        status = "needs_attention"
    elif missing_planes or missing_nodes or outdated_nodes or misplaced_context or modulated_pending:
        status = "upgrade_available"
    else:
        status = "current"

    verified_backups = [b["backup_id"] for b in backups if b.get("verified")]
    remediation = (
        pending_upgrade_remediation(identity.directory, identity_id=identity.id, backups=backups)
        if pending_upgrade
        else []
    )

    return {
        "ok": (not pending_upgrade) and (not git_timed_out),
        "identity": identity.id,
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "tree_format": int(manifest.get("format") or 0),
        "node_count": len(nodes),
        "git_enabled": bool(git_status.get("git")),
        "git_clean": bool(git_status.get("clean", True)),
        "git_branch": git_status.get("branch", "main"),
        "planes": planes,
        "missing_planes": missing_planes,
        "missing_nodes": missing_nodes,
        "outdated_nodes": outdated_nodes,
        "contract_findings": contract_findings,
        "misplaced_context_nodes": misplaced_context,
        "modulated_dispatch_pending": modulated_pending,
        "plane_conflicts": plane_conflicts,
        "legacy_learning_nodes": legacy_learning,
        "custom_node_count": len(custom_names),
        "custom_nodes": custom_names,
        "ambiguous_selector_nodes": ambiguous_selectors,
        "topology_audit": topology_audit,
        "experience_epoch": exp_epoch,
        "backups": backups,
        "verified_backups": verified_backups,
        "pending_upgrade": pending_upgrade,
        **({"pending_recoverable": pending_recoverable} if pending_upgrade else {}),
        **({"pending_marker": str(pending_path)} if pending_upgrade else {}),
        **({"pending_backup_id": pending_backup_id} if pending_backup_id else {}),
        **({"pending_upgrade_error": pending_err} if pending_err else {}),
        **({"remediation": remediation} if remediation else {}),
        "issues": issues,
    }


def _plan_upgrade_nodes(
    before_nodes: dict[str, dict[str, Any]],
    replacements: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str], list[str], list[str]]:
    """Compute upgraded node map purely in memory, preserving 100% of custom nodes and
    existing Selector sibling membership and declared order (`paced_own` switches once to
    modulated competition via `modulated_dispatch_layout`)."""
    after = {k: deepcopy(v) for k, v in before_nodes.items()}
    added: list[str] = []
    moved: list[str] = []
    updated: list[str] = []

    for req_name in _FOUR_PLANE_REQUIRED_NODES:
        if req_name not in after and req_name in _CANONICAL_ALL_BY_NAME:
            after[req_name] = deepcopy(_CANONICAL_ALL_BY_NAME[req_name])
            added.append(req_name)
        elif req_name in after and replacements and req_name in replacements:
            after[req_name] = deepcopy(replacements[req_name])
            updated.append(req_name)

    # A node the contract placed under a parent this tree does not have yet: the parent comes
    # from the seed too, before anything is moved under it.
    pending = [*added, *updated]
    while pending:
        parent = str(after[pending.pop()].get("parent") or "")
        if parent and parent not in after and parent in _CANONICAL_ALL_BY_NAME:
            after[parent] = deepcopy(_CANONICAL_ALL_BY_NAME[parent])
            added.append(parent)
            pending.append(parent)

    if "context_assembly" in after:
        for ctx_name in sorted(_BUILTIN_CONTEXT_LEAVES):
            if ctx_name in after and after[ctx_name].get("parent") == "root":
                after[ctx_name]["parent"] = "context_assembly"
                moved.append(ctx_name)

    for name in modulated_dispatch_layout(after):
        if name not in added and name not in moved and name not in updated:
            updated.append(name)

    return after, added, moved, updated


def _snapshot_tree_node_hashes(identity_dir: Path) -> dict[str, str]:
    nodes_dir = identity_dir / "tree" / "nodes"
    if not nodes_dir.is_dir():
        return {}
    return {
        p.relative_to(identity_dir).as_posix(): _file_sha256(p)
        for p in sorted(nodes_dir.glob("*.json"))
    }


def _is_windows_junction(path: Path) -> bool:
    """Return True if `path` is a Windows directory junction / reparse point (without following it)."""
    if os.name != "nt":
        return False
    isj = getattr(os.path, "isjunction", None)
    if callable(isj):
        try:
            return bool(isj(path))
        except OSError:
            return False
    try:
        st = os.lstat(path)
        return bool(
            getattr(st, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
    except OSError:
        return False


def _assert_confined_ancestors(
    identity_root: Path,
    identity_dir: Path,
    rel: str,
    *,
    check_self: bool = False,
) -> None:
    """Verify every existing directory component from `identity_dir` down to `rel`'s parent
    (and `rel` itself when `check_self=True`) is neither a symlink nor a Windows directory
    junction, and resolves strictly within `identity_root` (Z4b / Astra seq 879)."""
    clean_rel = _normalize_backup_rel(rel)
    parts = Path(clean_rel).parts
    walk_parts = parts if check_self else parts[:-1]
    cur = identity_dir
    for part in walk_parts:
        cur = cur / part
        if os.path.islink(cur) or _is_windows_junction(cur):
            raise RuntimeError(
                "refusing to traverse symlink/junction inside identity directory: "
                f"{cur.relative_to(identity_dir).as_posix()!r}"
            )
        if cur.exists():
            try:
                resolved = cur.resolve(strict=False)
            except OSError as exc:
                raise RuntimeError(
                    f"cannot resolve path inside identity directory: {clean_rel!r}: {exc}"
                ) from exc
            if not resolved.is_relative_to(identity_root):
                raise RuntimeError(f"refusing to operate outside identity directory: {clean_rel!r}")
    check_target = (identity_dir / clean_rel) if check_self else (identity_dir / clean_rel).parent
    try:
        resolved_target = check_target.resolve(strict=False)
    except OSError as exc:
        raise RuntimeError(f"cannot resolve target parent for {clean_rel!r}: {exc}") from exc
    if not resolved_target.is_relative_to(identity_root):
        raise RuntimeError(f"refusing to operate outside identity directory: {clean_rel!r}")


_IMMUTABLE_GIT_OBJECT_RE = re.compile(
    r"objects/[0-9a-f]{2}/(?:[0-9a-f]{38}|[0-9a-f]{62})"
    r"|objects/pack/pack-(?:[0-9a-f]{40}|[0-9a-f]{64})\.(?:pack|idx|rev|bitmap|keep)"
    r"|objects/pack/multi-pack-index-(?:[0-9a-f]{40}|[0-9a-f]{64})\.(?:bitmap|rev)"
)
_HARDLINK_COMPAT_GIT_INFO_RELS = frozenset({
    "objects/info/packs",
    "objects/info/commit-graph",
    "objects/pack/multi-pack-index",
})
_FORBIDDEN_NON_SELF_CONTAINED_GIT_RELS = (
    "commondir",
    "objects/info/alternates",
    "objects/info/http-alternates",
)


def _is_hardlink_allowed_git_rel(rel_in_git: str) -> bool:
    """Return True ONLY for Git's strictly immutable object/pack files (exact SHA-1/SHA-256 hex
    lengths, including `.keep` lock markers and `multi-pack-index-<hex>.(bitmap|rev)`) and the
    exact `git clone --local` hardlinked index files (`objects/info/packs`,
    `objects/info/commit-graph`, `objects/pack/multi-pack-index`) that Git replaces via
    lockfile+rename (Option A / W4)."""
    return rel_in_git in _HARDLINK_COMPAT_GIT_INFO_RELS or bool(
        _IMMUTABLE_GIT_OBJECT_RE.fullmatch(rel_in_git)
    )


def _assert_subtree_no_links(identity_root: Path, identity_dir: Path, root_dir: Path) -> None:
    """Fail closed if any descendant directory or file under `root_dir` (`tree/.git`) is a symlink,
    Windows directory junction, resolves outside `identity_root`, or is a hardlinked regular file
    (`st_nlink > 1`) outside `_is_hardlink_allowed_git_rel` (W1-W4)."""
    stack = [root_dir]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError as exc:
            raise RuntimeError(
                f"cannot inspect {cur.relative_to(identity_dir).as_posix()!r}: {exc}"
            ) from exc
        for entry in entries:
            p = Path(entry.path)
            if os.path.islink(p) or _is_windows_junction(p):
                raise RuntimeError(
                    "refusing to traverse symlink/junction inside identity directory: "
                    f"{p.relative_to(identity_dir).as_posix()!r}"
                )
            try:
                resolved = p.resolve(strict=False)
            except OSError as exc:
                raise RuntimeError(
                    f"cannot resolve path inside identity directory: {p.relative_to(identity_dir).as_posix()!r}: {exc}"
                ) from exc
            if not resolved.is_relative_to(identity_root):
                raise RuntimeError(
                    f"refusing to operate outside identity directory: {p.relative_to(identity_dir).as_posix()!r}"
                )
            if entry.is_dir(follow_symlinks=False):
                stack.append(p)
            elif entry.is_file(follow_symlinks=False):
                try:
                    st = os.lstat(p)
                except OSError as exc:
                    raise RuntimeError(
                        f"cannot stat {p.relative_to(identity_dir).as_posix()!r}: {exc}"
                    ) from exc
                if st.st_nlink > 1:
                    rel_in_root = p.relative_to(root_dir).as_posix()
                    if not _is_hardlink_allowed_git_rel(rel_in_root):
                        raise RuntimeError(
                            "refusing hardlinked mutable git file inside identity directory: "
                            f"{p.relative_to(identity_dir).as_posix()!r} (st_nlink={st.st_nlink})"
                        )


def _assert_worktree_confined(identity_dir: Path, files_map: dict[str, str]) -> Path:
    """Verify `tree`, `tree/.git` (including internal git directories/files), `tree/nodes`,
    `backups`, and every target ancestor in `files_map` are confined strictly inside
    `identity_dir` with zero symlink/junction/gitfile/non-self-contained escapes.
    Must run BEFORE any disk-writing Git operation (`reset`, `create_tag`, `commit_all`),
    pre-rollback snapshot creation, or `mkdir` (Z4b / Z4j / Z5 / W1-W5)."""
    identity_root = identity_dir.resolve()
    for dir_rel in ("tree", "tree/.git", "tree/nodes", "backups"):
        _assert_confined_ancestors(identity_root, identity_dir, dir_rel, check_self=True)
    git_dir = identity_dir / "tree" / ".git"
    if git_dir.exists():
        if not git_dir.is_dir():
            raise RuntimeError("refusing to use non-directory gitfile at 'tree/.git'")
        for forbidden_rel in _FORBIDDEN_NON_SELF_CONTAINED_GIT_RELS:
            fp = git_dir / forbidden_rel
            if fp.exists() or os.path.islink(fp) or _is_windows_junction(fp):
                raise RuntimeError(
                    f"refusing non-self-contained git repository with 'tree/.git/{forbidden_rel}'; "
                    "migration requires a self-contained tree/.git directory"
                )
        _assert_subtree_no_links(identity_root, identity_dir, git_dir)
    for rel in files_map:
        _assert_confined_ancestors(identity_root, identity_dir, rel, check_self=False)
    return identity_root


def _remove_confined_entry(identity_root: Path, target: Path) -> None:
    """Remove a single rollback-scoped entry inside `identity_root` without ever following
    symlinks or Windows directory junctions into targets outside `identity_root` (Z2/Z3)."""
    try:
        parent_resolved = target.parent.resolve(strict=False)
    except OSError:
        return
    if not parent_resolved.is_relative_to(identity_root):
        return
    if os.path.islink(target):
        try:
            os.unlink(target)
        except OSError:
            pass
        return
    if _is_windows_junction(target):
        try:
            os.rmdir(target)
        except OSError:
            pass
        return
    try:
        resolved = target.resolve(strict=False)
    except OSError:
        return
    if not resolved.is_relative_to(identity_root):
        return
    if target.is_file():
        try:
            target.unlink()
        except OSError:
            pass


def _snapshot_rollback_target_hashes(
    identity_dir: Path,
    *,
    extra_rels: Iterable[str] = (),
) -> dict[str, str]:
    """Snapshot SHA-256 hashes of every rollback-scoped file under `identity_dir`:
    `tree/manifest.json`, all `tree/nodes/*.json`, all state sidecars (`tree-stats.json`,
    `experience-meta.json`, `maintenance-state.json`), plus any non-lock files in `extra_rels`."""
    hashes: dict[str, str] = {}
    tree_dir = identity_dir / "tree"
    manifest_p = tree_dir / "manifest.json"
    if manifest_p.is_file() and not os.path.islink(manifest_p):
        hashes["tree/manifest.json"] = _file_sha256(manifest_p)
    hashes.update(_snapshot_tree_node_hashes(identity_dir))
    candidate_rels = set(_STATE_SIDECAR_FILENAMES)
    for rel in extra_rels:
        clean = str(rel or "").strip().replace("\\", "/")
        if clean and clean not in _TRANSIENT_LOCK_FILENAMES and not clean.startswith("tree/nodes/"):
            candidate_rels.add(clean)
    for rel in sorted(candidate_rels):
        p = identity_dir / rel
        if os.path.islink(p) or _is_windows_junction(p):
            hashes[rel] = "<reparse-point>"
        elif p.is_file():
            hashes[rel] = _file_sha256(p)
    return hashes


def _inspect_pending_upgrade_locked(
    identity_dir: Path,
    *,
    git_timeout_cache: list[str] | None = None,
) -> tuple[dict[str, Any], Path, dict[str, Any], dict[str, str]] | None:
    """Read-only validation of `.upgrade-pending.json` and its backup archive (caller MUST hold
    `tree_migration_lock(identity_dir)`).

    - Returns `None` if `.upgrade-pending.json` does not exist.
    - Never mutates `.upgrade-pending.json` or any tree file.
    - Raises `RuntimeError` with verified-backup recovery guidance when the marker, backup dir,
      manifest, or any backed-up file fails validation."""
    pending_path = identity_dir / _UPGRADE_PENDING_NAME
    if not pending_path.is_file():
        return None
    hint = (
        f"run `the-harness agent doctor --identity {identity_dir.name}` and restore from a "
        "SHA-256-verified complete backup (`--rollback <BACKUP_ID> --force`); keep the marker intact until restored"
    )
    try:
        marker = json.loads(pending_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(
            f"corrupt pending upgrade marker at {pending_path}: {exc}; {hint}"
        ) from exc
    if not isinstance(marker, dict):
        raise RuntimeError(
            f"corrupt pending upgrade marker at {pending_path}: expected JSON object; {hint}"
        )
    backup_id = str(marker.get("backup_id") or "").strip()
    backup_dir_raw = str(marker.get("backup_dir") or "").strip()
    if not backup_id and not backup_dir_raw:
        raise RuntimeError(
            f"corrupt pending upgrade marker at {pending_path}: missing backup_id and backup_dir; {hint}"
        )
    backup_dir = Path(backup_dir_raw) if backup_dir_raw else (identity_dir / "backups" / f"upgrade-{backup_id}")
    marker_git_tag = str(marker.get("git_tag") or "").strip() or None
    try:
        meta, files_map = _verify_backup_archive(
            identity_dir,
            backup_dir,
            expected_backup_id=backup_id or None,
            expected_git_tag=marker_git_tag,
            git_timeout_cache=git_timeout_cache,
        )
    except ValueError as exc:
        raise RuntimeError(f"{exc}; {hint}") from exc
    return marker, backup_dir, meta, files_map


def _recover_pending_upgrade_locked(identity_dir: Path) -> dict[str, Any] | None:
    """Fail-closed crash recovery (caller MUST hold `tree_migration_lock(identity_dir)`).

    - If `.upgrade-pending.json` does not exist, returns `None` immediately.
    - If `.upgrade-pending.json` is unreadable/corrupt, or its backup directory / `manifest.json`
      / `files` map is missing or corrupt, or any backed-up file fails SHA-256 verification:
      PRESERVES `.upgrade-pending.json` on disk and raises `RuntimeError` so callers never
      silently load a potentially torn tree (Astra seq 771 #2).
    - Only unlinks `.upgrade-pending.json` AFTER Git reset + full SHA-256-verified file restore
      and `git update-index` all succeed."""
    inspected = _inspect_pending_upgrade_locked(identity_dir)
    if inspected is None:
        return None
    marker, backup_dir, meta, files_map = inspected
    pending_path = identity_dir / _UPGRADE_PENDING_NAME
    backup_id = str(marker.get("backup_id") or "").strip()

    tree_dir = identity_dir / "tree"
    git_repo = TreeGitRepo(tree_dir)
    git_tag = marker.get("git_tag") or meta.get("git_tag")
    # Z4b / Z4j: verify worktree & all restore ancestors are confined BEFORE any writing Git op or mkdir.
    _assert_worktree_confined(identity_dir, files_map)
    # Never depend on `post-upgrade.json` during crash recovery: cleanup is strictly bounded to
    # Git-tag-anchored `manifest["absent_files"]` intersected with `_STATE_SIDECAR_FILENAMES`.
    created_sidecars = sorted(set(meta.get("absent_files") or ()) & set(_STATE_SIDECAR_FILENAMES))
    if git_tag and git_repo.is_repo():
        git_repo.reset(git_tag)
    restored_files = _restore_files_from_backup(
        identity_dir,
        backup_dir,
        files_map,
        created_sidecars=created_sidecars,
        remove_pending=False,
    )
    if git_repo.is_repo():
        _refresh_tree_git_index(tree_dir)
    pending_path.unlink()
    return {
        "recovered": True,
        "backup_id": backup_id or str(meta.get("backup_id") or ""),
        "git_tag": git_tag,
        "restored_files": sorted(restored_files),
        "crashed_pid": marker.get("pid"),
    }


def recover_pending_upgrade(identity_or_dir) -> dict[str, Any] | None:
    """Crash-safe, fail-closed transaction recovery coordinated with `upgrade()`, `rollback()`,
    `doctor()`, and `Tree` loads via persistent external `tree_migration_lock`."""
    identity_dir = identity_or_dir.directory if hasattr(identity_or_dir, "directory") else Path(identity_or_dir)
    with tree_migration_lock(identity_dir):
        return _recover_pending_upgrade_locked(identity_dir)


def _refresh_tree_git_index(tree_dir: Path) -> None:
    """Refresh `.git/index` stat cache after byte-exact backup restore without touching `.git/config`.

    On Windows, a clean repository with mixed LF/CRLF working-tree files can have `git reset --hard`
    record a different stat size in `.git/index` than the byte-exact backup file restored by
    `_restore_files_from_backup`, causing `git status` to report spurious `M` even though `git diff`
    is empty under the repository's own `core.autocrlf`. Re-indexing ONLY files where `git diff --quiet`
    confirms zero content diff updates the `.git/index` stat cache while preserving `.git/config` and
    working-tree bytes verbatim (Z6).
    """
    _run_git(tree_dir, "update-index", "-q", "--refresh", check=False)
    dirty = _run_git(tree_dir, "diff-files", "--name-only", check=False)
    if dirty.returncode != 0 or not dirty.stdout.strip():
        return
    stat_only: list[str] = []
    for rel in dirty.stdout.splitlines():
        rel = rel.strip()
        if not rel:
            continue
        dq = _run_git(tree_dir, "diff", "--quiet", "--", rel, check=False)
        if dq.returncode == 0:
            stat_only.append(rel)
    if stat_only:
        _run_git(tree_dir, "add", "--", *stat_only, check=False)


def _restore_files_from_backup(
    identity_dir: Path,
    backup_dir: Path,
    files_map: dict[str, str],
    *,
    created_sidecars: list[str] | tuple[str, ...] = (),
    remove_pending: bool = True,
) -> list[str]:
    """Atomically restore all files recorded in `files_map`, removing any node files or
    upgrade-created sidecars absent from the pre-upgrade snapshot.

    Defense-in-depth confinement (Z1/Z1b/Z2/Z3/Z4):
    - Ancestor & worktree symlink/junction confinement is verified BEFORE deleting any live files
      or calling `mkdir` (never creates directories or files outside `identity_dir`).
    - Every backed-up file is written into a fresh same-directory temp file and swapped in via
      `os.replace(tmp, dst)` so existing hard links to external inodes are NEVER overwritten.
    - Sidecar cleanup is strictly restricted to `_STATE_SIDECAR_FILENAMES` + `.experience.lock`
      (plus `.upgrade-pending.json` when `remove_pending=True`) and NEVER deletes any path in
      `files_map`, outside `identity_dir`, or outside the fixed allowlist (e.g. `experience.jsonl`).
    - Symlinks and Windows directory junctions are unlinked/removed as links only and NEVER
      followed into targets outside `identity_dir`."""
    identity_root = _assert_worktree_confined(identity_dir, files_map)
    tree_dir = identity_dir / "tree"
    backed_node_rels = {rel for rel in files_map if rel.startswith("tree/nodes/")}
    nodes_dir = tree_dir / "nodes"
    if nodes_dir.is_dir():
        for existing in list(nodes_dir.glob("*.json")):
            rel = existing.relative_to(identity_dir).as_posix()
            if rel not in backed_node_rels:
                _remove_confined_entry(identity_root, existing)

    restored_files: list[str] = []
    for rel, expected_sha in files_map.items():
        clean_rel = _normalize_backup_rel(rel)
        src = backup_dir / "files" / clean_rel
        dst = identity_dir / clean_rel
        _assert_confined_ancestors(identity_root, identity_dir, clean_rel, check_self=False)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.parent.resolve(strict=False).is_relative_to(identity_root):
            raise RuntimeError(f"refusing to restore outside identity directory: {clean_rel!r}")
        if os.path.islink(dst):
            os.unlink(dst)
        elif _is_windows_junction(dst):
            os.rmdir(dst)
        fd, tmp_name = tempfile.mkstemp(prefix=".restore-", suffix=".tmp", dir=str(dst.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                with src.open("rb") as sfh:
                    shutil.copyfileobj(sfh, fh)
            shutil.copystat(src, tmp_path)
            if _file_sha256(tmp_path) != expected_sha:
                raise RuntimeError(f"post-rollback SHA-256 mismatch for {clean_rel!r}")
            os.replace(str(tmp_path), str(dst))
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        if _file_sha256(dst) != expected_sha:
            raise RuntimeError(f"post-rollback SHA-256 mismatch for {clean_rel!r}")
        restored_files.append(clean_rel)

    # 3a + Z1/Z1b/Z2/Z3: Clean up only allowlisted non-tree sidecars absent from the pre-upgrade snapshot.
    allowed_cleanup = frozenset(_STATE_SIDECAR_FILENAMES) | {".experience.lock"}
    if remove_pending:
        allowed_cleanup = allowed_cleanup | {_UPGRADE_PENDING_NAME}
    cleanup_candidates = set(created_sidecars) | {".experience.lock"}
    if remove_pending:
        cleanup_candidates.add(_UPGRADE_PENDING_NAME)
    for raw_rel in sorted(cleanup_candidates):
        try:
            rel = _normalize_backup_rel(raw_rel)
        except ValueError:
            continue
        if rel not in allowed_cleanup or rel in files_map:
            continue
        _remove_confined_entry(identity_root, identity_dir / rel)
    return restored_files


def upgrade(
    identity,
    *,
    dry_run: bool = True,
    verify_render_parity: bool = True,
    adapters: Sequence[Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any] | None]] = (),
) -> dict[str, Any]:
    """Lossless upgrade of a legacy identity to the 4-plane Behavior Tree topology (G7).

    Builtin plane nodes follow the current seed contract (`_plan_contract`). `adapters` are the
    hook for custom and owner nodes: each is called as `adapter(name, node, {"nodes": ...})` and
    may return a rewritten node. A rewrite is accepted only if the whole tree dispatches exactly
    as before on replayed history and boundary probes; otherwise the upgrade aborts unchanged.

    - Holds persistent external `tree_migration_lock` across the entire operation so concurrent
      `Tree` readers/writers can never observe a torn half-swapped tree (zero TOCTOU).
    - `dry_run=True` builds a real in-memory candidate `Tree`, runs plane-conflict detection,
      ordered dry-run Selector dispatch equivalence, and real candidate render parity with zero
      writes inside `identity.directory`.
    - `dry_run=False` writes persistent `.upgrade-pending.json` before touching live files,
      creates an immutable Git tag + SHA-256 file backup snapshot, stages and validates candidate
      nodes in `backups/upgrade-<id>/staging/`, swaps atomically, and auto-recovers fail-closed
      on either in-process exception or hard `SIGKILL`/`TerminateProcess`.
    """
    with tree_migration_lock(identity.directory):
        _recover_pending_upgrade_locked(identity.directory)
        tree = Tree(identity)
        tree_dir = identity.directory / "tree"
        # Capture pre-existing sidecars BEFORE running any checks so rollback leaves zero stray files (3a).
        pre_existing_sidecars = {
            name for name in _SIDECAR_FILENAMES if (identity.directory / name).is_file()
        }
        _, before_nodes = load_nodes_from_dir(tree_dir)

        replacements, contract_findings, edit_bases = _plan_contract(before_nodes, tree_dir, identity.directory)
        plane_conflicts = _detect_plane_conflicts(before_nodes, replaceable=replacements)
        name_collisions = [c for c in plane_conflicts if c.get("reason") == "name_collision"]
        if name_collisions:
            raise ValueError(
                "upgrade aborted — plane node name collision(s): "
                + ", ".join(f"{c['node']} ({c.get('existing_kind')} != {c.get('expected_kind')})" for c in name_collisions)
            )

        custom_names, ambiguous_selectors = _analyze_selector_customs(before_nodes, identity.directory)
        after_nodes, added, moved, updated = _plan_upgrade_nodes(before_nodes, replacements)
        contract_updated = set(updated)

        # Adapter hook: minimal rewrites of custom / owner nodes, each recorded with its source.
        adapted: dict[str, dict[str, Any]] = {}
        for adapter in adapters:
            for name in sorted(before_nodes):
                node = after_nodes.get(name)
                if node is None or name in contract_updated or name in added:
                    continue
                if name in SEED_NODE_NAMES and not _owner_authored(node):
                    continue
                if node.get("invariant") == "hard":
                    continue
                proposal = adapter(name, deepcopy(node), {"nodes": deepcopy(after_nodes)})
                if not isinstance(proposal, dict):
                    continue
                if proposal.get("name") != name:
                    raise ValueError(f"upgrade aborted — adapter renamed node {name!r}")
                clean = _canonical_node_payload(proposal)
                if clean == _canonical_node_payload(node):
                    continue
                after_nodes[name] = clean
                adapted[name] = {
                    "node": name,
                    "source": "owner" if _owner_authored(node) else "agent",
                    "action": "adapt",
                    "reason": "adapter",
                    "fields": _field_diff(_canonical_node_payload(before_nodes[name]), clean),
                }
        for name in adapted:
            if name not in updated and name not in moved:
                updated.append(name)

        # Validate upgraded tree structure via Invariant Gate + build real in-memory candidate trees.
        tree._validate_loaded_nodes(after_nodes)
        before_tree = _build_candidate_tree(tree, before_nodes)
        after_tree = _build_candidate_tree(tree, after_nodes)

        if adapted:
            # Adapters are judged alone first: the old tree with only their rewrites applied has
            # to dispatch exactly like the old tree, on every probe and every replayed event.
            adapt_only = {**before_nodes, **{n: after_nodes[n] for n in adapted}}
            adapt_ok, adapt_issues = _check_selector_equivalence(
                before_nodes,
                adapt_only,
                before_tree=before_tree,
                after_tree=_build_candidate_tree(tree, adapt_only),
                adapted_nodes=set(adapted),
                trace_rows=_read_trace_rows_readonly(identity.directory),
                probe_every_condition=True,
            )
            if not adapt_ok:
                raise ValueError("upgrade aborted — adapter rewrite changes dispatch: " + "; ".join(adapt_issues))

        behavior_changes: dict[str, dict[str, int]] = {}
        behavior_consequences: dict[str, int] = {}
        behavior_violations: list[dict[str, Any]] = []
        selector_ok, selector_issues = _check_selector_equivalence(
            before_nodes,
            after_nodes,
            before_tree=before_tree,
            after_tree=after_tree,
            upgraded_builtin_nodes=(set(updated) | set(added)) - set(adapted),
            adapted_nodes=set(adapted),
            trace_rows=_read_trace_rows_readonly(identity.directory),
            observed=behavior_changes,
            consequences=behavior_consequences,
            edited_builtins={
                f["node"]: f["source"] for f in contract_findings
                if f.get("source") in ("agent", "owner") and f.get("action") == "keep"
            },
            violations=behavior_violations,
            modulated_selectors={
                n for n in after_nodes
                if str(after_nodes[n].get("selection") or "ordered") == "modulated"
                and str((before_nodes.get(n) or {}).get("selection") or "ordered") != "modulated"
            },
        )
        if not selector_ok:
            raise UpgradeRefused(
                "upgrade aborted — Selector equivalence violated: " + "; ".join(selector_issues),
                behavior_violations,
            )

        render_ok, render_issues = (
            _check_render_parity(identity, after_tree) if verify_render_parity else (True, [])
        )
        if not render_ok:
            raise ValueError("upgrade aborted — context_assembly render parity violated: " + "; ".join(render_issues))

        needs_change = bool(added or moved or updated)
        report: dict[str, Any] = {
            "ok": True,
            "identity": identity.id,
            "schema_version": SCHEMA_VERSION,
            "dry_run": bool(dry_run),
            "changed": needs_change,
            "added_nodes": added,
            "moved_nodes": moved,
            "updated_nodes": updated,
            "preserved_custom_nodes": custom_names,
            "pending_review_nodes": ambiguous_selectors,
            "plane_conflicts": plane_conflicts,
            "selector_equivalent": selector_ok,
            "render_parity_ok": render_ok,
            "contract_findings": [*contract_findings, *_static_gate_findings(before_nodes)],
            "node_diffs": [
                *(f for f in contract_findings if f.get("action") in ("replace", "merge")),
                *adapted.values(),
            ],
            "adapted_nodes": sorted(adapted),
            "behavior_changes": behavior_changes,
            "behavior_consequences": behavior_consequences,
        }
        if dry_run or not needs_change:
            return report

        # Z5: verify worktree & backups are confined inside identity_dir BEFORE any disk-writing op.
        _assert_worktree_confined(identity.directory, {})

        pending_path = identity.directory / _UPGRADE_PENDING_NAME
        # Create immutable pre-upgrade backup snapshot + SHA-256 manifest + Git tag BEFORE writing!
        now_ts = time.time()
        digest = hashlib.sha256(
            f"{identity.id}|{now_ts}|{sorted(before_nodes)}".encode("utf-8")
        ).hexdigest()[:8]
        backup_id = f"{int(now_ts)}-{digest}"
        backup_dir = identity.directory / "backups" / f"upgrade-{backup_id}"
        backup_dir.mkdir(parents=True, exist_ok=True)

        git_repo = TreeGitRepo(tree_dir)
        if not git_repo.is_repo():
            raise RuntimeError(
                f"tree git repository unavailable at {tree_dir}; cannot create verifiable pre-upgrade backup"
            )
        if not git_repo.status().get("clean", True):
            git_repo.commit_all("pre-upgrade checkpoint", author="agent")
        pre_upgrade_head = git_repo.head_sha()
        if not pre_upgrade_head:
            raise RuntimeError(
                f"tree git repository at {tree_dir} has no valid HEAD commit; cannot create verifiable pre-upgrade backup"
            )

        file_hashes: dict[str, str] = {}
        targets_to_backup: list[Path] = []
        if (tree_dir / "manifest.json").is_file():
            targets_to_backup.append(tree_dir / "manifest.json")
        nodes_dir = tree_dir / "nodes"
        if nodes_dir.is_dir():
            targets_to_backup.extend(sorted(nodes_dir.glob("*.json")))
        for extra_name in _SIDECAR_FILENAMES:
            if extra_name not in pre_existing_sidecars:
                continue
            ep = identity.directory / extra_name
            if ep.is_file():
                targets_to_backup.append(ep)

        for src in targets_to_backup:
            rel = src.relative_to(identity.directory).as_posix()
            dst = backup_dir / "files" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            file_hashes[rel] = _file_sha256(dst)

        absent_files = sorted(name for name in _STATE_SIDECAR_FILENAMES if name not in file_hashes)

        # Stage candidate tree files in `backups/upgrade-<id>/staging/` and validate BEFORE swapping (Astra #2).
        staging_dir = backup_dir / "staging"
        staging_dir.mkdir(parents=True, exist_ok=True)
        if (tree_dir / "manifest.json").is_file():
            shutil.copy2(tree_dir / "manifest.json", staging_dir / "manifest.json")
        for nname, npayload in after_nodes.items():
            write_node_file(staging_dir, npayload)
        _, staged_loaded = load_nodes_from_dir(staging_dir)
        tree._validate_loaded_nodes(staged_loaded)

        git_tag = f"backup/pre-upgrade-{backup_id}"
        # Write-once immutable pre-upgrade backup manifest + digest + external annotated Git tag.
        # NEVER rewrite `manifest.json` or `manifest.sha256` after this point (eliminates the
        # post-swap crash window between manifest replacement and digest replacement).
        manifest_payload: dict[str, Any] = {
            "backup_id": backup_id,
            "identity": identity.id,
            "schema_version": SCHEMA_VERSION,
            "created_at": now_ts,
            "git_tag": git_tag,
            "pre_upgrade_head": pre_upgrade_head,
            "files": file_hashes,
            "absent_files": absent_files,
        }
        manifest_sha = _write_manifest_with_digest(backup_dir, manifest_payload)
        inventory_sha = _backup_inventory_digest(manifest_payload)
        git_repo.create_tag(
            git_tag,
            message=(
                f"Pre-upgrade immutable backup {backup_id}\n"
                f"backup_id={backup_id}\n"
                f"inventory_sha256={inventory_sha}\n"
                f"manifest_sha256={manifest_sha}"
            ),
        )
        git_tag_created = True

        # Persist transaction marker BEFORE touching live `tree/nodes/` so hard kill (SIGKILL /
        # TerminateProcess) triggers fail-closed automatic rollback on the next process's tree load.
        atomic_write(
            pending_path,
            json.dumps(
                {
                    "backup_id": backup_id,
                    "backup_dir": str(backup_dir),
                    "git_tag": git_tag if git_tag_created else None,
                    "pid": os.getpid(),
                    "started_at": time.time(),
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            private=True,
        )

        # Swap staged node files into live `tree/nodes/` with automatic crash-recovery rollback.
        changed_paths: list[str] = []
        # A builtin that carries an agent's / owner's edit and is rewritten here goes in as two
        # commits: the platform's part first (the target when the contract moved it, otherwise
        # what the platform had last written), then the node as it now stands under the editor's
        # name. History keeps saying what it said before the upgrade (platform wrote X, someone
        # edited it), which is what the next scan reads; without this the upgrade commit itself
        # would make the edit look like the platform's own text and the next boot would drop it.
        reapplied: dict[str, str] = {}
        base_dir = backup_dir / "staging-base"
        for f in contract_findings:
            name = f["node"]
            if f.get("source") not in ("agent", "owner") or name not in updated:
                continue
            if f.get("action") == "merge" and name in replacements:
                pure = deepcopy(_CANONICAL_ALL_BY_NAME[name])
            elif name in edit_bases:
                pure = deepcopy(edit_bases[name])
            else:
                continue
            pure["enabled"] = bool(after_nodes[name].get("enabled", True))
            write_node_file(base_dir, pure)
            reapplied[name] = str(f["source"])
        try:
            for name in [*added, *moved, *updated]:
                fname = _node_filename(name)
                src_dir = base_dir if name in reapplied else staging_dir
                shutil.copy2(src_dir / "nodes" / fname, tree_dir / "nodes" / fname)
                changed_paths.append(f"nodes/{fname}")
            if git_repo.is_repo():
                git_repo.commit_all(
                    f"{_UPGRADE_COMMIT_PREFIX} lossless 4-plane migration (backup {backup_id})",
                    author="agent",
                    paths=changed_paths or None,
                )
            for source in sorted(set(reapplied.values())):
                names = sorted(n for n, src in reapplied.items() if src == source)
                paths = []
                for name in names:
                    fname = _node_filename(name)
                    shutil.copy2(staging_dir / "nodes" / fname, tree_dir / "nodes" / fname)
                    paths.append(f"nodes/{fname}")
                if git_repo.is_repo():
                    git_repo.commit_all(
                        f"reapply {source} edit after upgrade: {', '.join(names)}",
                        author="owner" if source == "owner" else "agent",
                        paths=paths,
                    )
            # The live tree must be exactly the candidate that passed the gates above.
            _, live_nodes = load_nodes_from_dir(tree_dir)
            if {k: _canonical_node_payload(v) for k, v in live_nodes.items()} != {
                k: _canonical_node_payload(v) for k, v in after_nodes.items()
            }:
                raise RuntimeError("upgrade aborted — live tree differs from the verified candidate")
        except Exception:
            # Z5: verify worktree & all restore ancestors are confined BEFORE `git reset` or restore.
            _assert_worktree_confined(identity.directory, file_hashes)
            # Automatic recovery: restore pre-upgrade snapshot cleanly so zero half-written state remains.
            if git_tag_created and git_repo.is_repo():
                git_repo.reset(git_tag)
            _restore_files_from_backup(identity.directory, backup_dir, file_hashes, remove_pending=False)
            if git_repo.is_repo():
                _refresh_tree_git_index(tree_dir)
            try:
                pending_path.unlink()
            except OSError:
                pass
            raise

        created_sidecars = sorted(
            name for name in _SIDECAR_FILENAMES
            if name not in pre_existing_sidecars and (identity.directory / name).is_file()
        )
        post_upgrade_head = git_repo.head_sha() if git_repo.is_repo() else ""
        post_upgrade_payload: dict[str, Any] = {
            "backup_id": backup_id,
            "identity": identity.id,
            "schema_version": SCHEMA_VERSION,
            "created_sidecars": created_sidecars,
            "post_upgrade_head": post_upgrade_head,
            "post_upgrade_node_hashes": _snapshot_tree_node_hashes(identity.directory),
            "post_upgrade_file_hashes": _snapshot_rollback_target_hashes(
                identity.directory, extra_rels=file_hashes.keys()
            ),
        }
        atomic_write(
            backup_dir / _POST_UPGRADE_NAME,
            json.dumps(post_upgrade_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            private=True,
        )
        # Clear pending transaction marker BEFORE releasing `tree_migration_lock`.
        try:
            pending_path.unlink()
        except OSError:
            pass

        report.update({
            "backup_id": backup_id,
            "backup_dir": str(backup_dir),
            "git_tag": git_tag if git_tag_created else None,
            "file_count_backed_up": len(file_hashes),
            "post_upgrade_head": post_upgrade_head,
        })
        return report


def _load_post_upgrade_meta(
    backup_dir: Path,
    meta: dict[str, Any],
    expected_backup_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read post-upgrade baseline metadata from `backups/upgrade-<id>/post-upgrade.json`.
    Returns `(post_meta, None)` on valid baseline, or `(None, error_reason)` if missing or corrupt."""
    post_path = backup_dir / _POST_UPGRADE_NAME
    if post_path.is_file():
        try:
            data = json.loads(post_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return None, f"corrupt {_POST_UPGRADE_NAME} at {post_path}: {exc}"
        if not isinstance(data, dict):
            return None, f"corrupt {_POST_UPGRADE_NAME} at {post_path}: expected JSON object"
        data_bid = str(data.get("backup_id") or "").strip()
        if data_bid != expected_backup_id:
            return None, (
                f"{_POST_UPGRADE_NAME} backup_id mismatch at {post_path} "
                f"(expected {expected_backup_id!r}, got {data_bid!r})"
            )
        pfh = data.get("post_upgrade_file_hashes")
        if (
            not isinstance(pfh, dict)
            or not pfh
            or not all(isinstance(k, str) and k and isinstance(v, str) and len(v) == 64 for k, v in pfh.items())
        ):
            return None, f"invalid or empty post_upgrade_file_hashes in {post_path}"
        return data, None
    # Legacy fallback: pre-split manifests stored post_upgrade_file_hashes inline.
    pfh_legacy = meta.get("post_upgrade_file_hashes")
    if isinstance(pfh_legacy, dict) and pfh_legacy:
        return meta, None
    return None, f"missing {_POST_UPGRADE_NAME} at {post_path}"


def _detect_post_upgrade_changes(
    identity_dir: Path,
    meta: dict[str, Any],
    git_repo: TreeGitRepo,
    *,
    post_meta: dict[str, Any] | None = None,
) -> list[str]:
    """Detect any additions, edits, or deletions made AFTER the upgrade commit across ALL
    rollback-scoped target files (nodes, `tree/manifest.json`, `maintenance-state.json`,
    `tree-stats.json`, `experience-meta.json`, etc.) (3b / Astra #2)."""
    files_map = meta.get("files") if isinstance(meta.get("files"), dict) else {}
    baseline = post_meta if isinstance(post_meta, dict) else meta
    post_file_hashes = baseline.get("post_upgrade_file_hashes")
    changed_items: list[str] = []
    if isinstance(post_file_hashes, dict) and post_file_hashes:
        cur_file_hashes = _snapshot_rollback_target_hashes(identity_dir, extra_rels=files_map.keys())
        all_rels = sorted(set(post_file_hashes) | set(cur_file_hashes))
        for rel in all_rels:
            if post_file_hashes.get(rel) != cur_file_hashes.get(rel):
                changed_items.append(Path(rel).stem if rel.startswith("tree/nodes/") else rel)
        return changed_items

    post_hashes = baseline.get("post_upgrade_node_hashes")
    cur_hashes = _snapshot_tree_node_hashes(identity_dir)
    if isinstance(post_hashes, dict) and post_hashes:
        all_rels = sorted(set(post_hashes) | set(cur_hashes))
        for rel in all_rels:
            if post_hashes.get(rel) != cur_hashes.get(rel):
                changed_items.append(Path(rel).stem)
    else:
        post_head = str(baseline.get("post_upgrade_head") or "").strip()
        if post_head and git_repo.is_repo() and git_repo.head_sha() != post_head:
            changed_items.append("HEAD_moved_after_upgrade")
    return changed_items


def _save_pre_rollback_safety_snapshot(
    identity_dir: Path,
    clean_id: str,
    git_repo: TreeGitRepo,
    *,
    target_rels: Iterable[str] = (),
) -> tuple[str, str | None]:
    """Always preserve the FULL current pre-rollback state (all rollback-scoped target files:
    `tree/manifest.json`, `tree/nodes/*.json`, `maintenance-state.json`, `tree-stats.json`,
    `experience-meta.json`, etc. + immutable Git tag) before discarding post-upgrade edits (3b / Astra #2).

    Hardlink & confinement safety (#417):
    - Verifies `backups` and snapshot paths stay confined strictly within `identity_dir`.
    - Never copies symlinks, Windows junctions, outside-root targets, OR hardlinked live files
      (`os.lstat(src).st_nlink > 1`) into `backups/pre-rollback-*/files/` (records skipped
      hardlinked paths in `manifest.json["skipped_hardlinks"]` so external file contents never leak).
    - Writes snapshot files atomically via same-dir `mkstemp` + `copyfileobj` + `copystat` + `os.replace`
      (never `shutil.copy2` directly onto `dst`)."""
    identity_root = identity_dir.resolve()
    _assert_confined_ancestors(identity_root, identity_dir, "backups", check_self=True)
    ts = int(time.time())
    snap_name = f"pre-rollback-{clean_id}-{ts}"
    snap_dir = identity_dir / "backups" / snap_name
    if snap_dir.exists() or os.path.islink(snap_dir) or _is_windows_junction(snap_dir):
        snap_name = f"{snap_name}-{hashlib.sha256(str(time.time_ns()).encode()).hexdigest()[:6]}"
        snap_dir = identity_dir / "backups" / snap_name
    _assert_confined_ancestors(identity_root, identity_dir, f"backups/{snap_name}", check_self=True)
    snap_dir.mkdir(parents=True, exist_ok=True)
    if not snap_dir.resolve(strict=False).is_relative_to(identity_root):
        raise RuntimeError(f"refusing to write pre-rollback snapshot outside identity directory: {snap_name!r}")

    current_hashes = _snapshot_rollback_target_hashes(identity_dir, extra_rels=target_rels)
    file_hashes: dict[str, str] = {}
    skipped_hardlinks: list[str] = []
    for rel in sorted(current_hashes):
        try:
            clean_rel = _normalize_backup_rel(rel)
        except ValueError:
            continue
        _assert_confined_ancestors(identity_root, identity_dir, clean_rel, check_self=False)
        src = identity_dir / clean_rel
        if os.path.islink(src) or _is_windows_junction(src) or not src.is_file():
            continue
        try:
            src_resolved = src.resolve(strict=False)
            src_stat = os.lstat(src)
        except OSError:
            continue
        if not src_resolved.is_relative_to(identity_root):
            continue
        if src_stat.st_nlink > 1:
            skipped_hardlinks.append(clean_rel)
            continue
        dst_rel = f"backups/{snap_name}/files/{clean_rel}"
        _assert_confined_ancestors(identity_root, identity_dir, dst_rel, check_self=False)
        dst = identity_dir / dst_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.parent.resolve(strict=False).is_relative_to(identity_root):
            raise RuntimeError(f"refusing to write pre-rollback file outside identity directory: {dst_rel!r}")
        if os.path.islink(dst):
            os.unlink(dst)
        elif _is_windows_junction(dst):
            os.rmdir(dst)
        fd, tmp_name = tempfile.mkstemp(prefix=".presnap-", suffix=".tmp", dir=str(dst.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                with src.open("rb") as sfh:
                    shutil.copyfileobj(sfh, fh)
            shutil.copystat(src, tmp_path)
            os.replace(str(tmp_path), str(dst))
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        file_hashes[clean_rel] = _file_sha256(dst)
    tag_name: str | None = None
    if git_repo.is_repo():
        tag_name = f"backup/pre-rollback-{clean_id}-{ts}"
        try:
            git_repo.create_tag(tag_name, message=f"Pre-rollback safety snapshot before rolling back {clean_id}")
        except ValueError:
            tag_name = f"{tag_name}-{hashlib.sha256(str(time.time_ns()).encode()).hexdigest()[:6]}"
            git_repo.create_tag(tag_name, message=f"Pre-rollback safety snapshot before rolling back {clean_id}")
    manifest_body: dict[str, Any] = {
        "snapshot_id": snap_name,
        "git_tag": tag_name,
        "created_at": time.time(),
        "files": file_hashes,
    }
    if skipped_hardlinks:
        manifest_body["skipped_hardlinks"] = sorted(skipped_hardlinks)
    atomic_write(
        snap_dir / "manifest.json",
        json.dumps(
            manifest_body,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        private=True,
    )
    return snap_name, tag_name


def rollback(identity, backup_id: str, *, force: bool = False) -> dict[str, Any]:
    """Restore an identity byte-for-byte to a pre-upgrade backup snapshot verified by SHA-256.

    - Coordinates via persistent external `tree_migration_lock` and recovers any crashed upgrade first.
    - Cleans up upgrade-created sidecars (e.g. `.experience.lock`) absent from pre-upgrade state (3a).
    - Detects any post-upgrade edits across ALL rollback-scoped files (nodes, `tree/manifest.json`,
      `maintenance-state.json`, etc.), saves a full pre-rollback safety snapshot + Git tag first,
      and refuses to overwrite later edits unless `force=True` (3b / Astra #2).
    """
    clean_id = str(backup_id or "").strip()
    if clean_id.startswith("upgrade-"):
        clean_id = clean_id[len("upgrade-"):]
    if not clean_id:
        raise ValueError("backup_id is required")
    backup_dir = identity.directory / "backups" / f"upgrade-{clean_id}"
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"backup {clean_id!r} not found")

    with tree_migration_lock(identity.directory):
        # Verify target backup archive completeness & external Git anchor BEFORE touching any live file or marker.
        meta, files_map = _verify_backup_archive(
            identity.directory,
            backup_dir,
            expected_backup_id=clean_id,
        )
        # Z4b / Z4j: verify worktree & all restore ancestors are confined BEFORE any disk-writing Git
        # operation (`create_tag`, `config`, `reset`), pre-rollback snapshot, or `mkdir`.
        _assert_worktree_confined(identity.directory, files_map)

        # Without --force, fail closed if `.upgrade-pending.json` cannot be recovered automatically.
        # With --force, the explicitly chosen target backup above is already 100% integrity-verified,
        # allowing safe CLI recovery from a corrupt/unrecoverable `.upgrade-pending.json` (M3).
        recovered_pending: dict[str, Any] | None = None
        if not force:
            recovered_pending = _recover_pending_upgrade_locked(identity.directory)

        tree_dir = identity.directory / "tree"
        git_tag = meta.get("git_tag")
        git_repo = TreeGitRepo(tree_dir)

        # 3b / Astra #2: Load post-upgrade baseline (`post-upgrade.json`) and detect post-upgrade
        # edits across ALL target files BEFORE resetting anything!
        # Fail closed when `post-upgrade.json` is missing or corrupt without `--force` so we never
        # silently assume "no post-upgrade edits" and overwrite user changes.
        post_meta, post_err = _load_post_upgrade_meta(backup_dir, meta, clean_id)
        later_changes: list[str] = []
        pre_rollback_snapshot: str | None = None
        pre_rollback_tag: str | None = None
        if post_err is not None:
            if not force and not (recovered_pending and recovered_pending.get("backup_id") == clean_id):
                raise ValueError(
                    f"rollback refused: cannot verify post-upgrade edits ({post_err}); "
                    f"re-run with --force to discard any unverified post-upgrade edits "
                    f"(a pre-rollback safety snapshot will be saved first)"
                )
            if force:
                pre_rollback_snapshot, pre_rollback_tag = _save_pre_rollback_safety_snapshot(
                    identity.directory, clean_id, git_repo, target_rels=files_map.keys()
                )
        else:
            later_changes = _detect_post_upgrade_changes(
                identity.directory, meta, git_repo, post_meta=post_meta
            )
            if later_changes:
                pre_rollback_snapshot, pre_rollback_tag = _save_pre_rollback_safety_snapshot(
                    identity.directory, clean_id, git_repo, target_rels=files_map.keys()
                )
                if not force:
                    raise ValueError(
                        f"rollback refused: post-upgrade edits detected ({', '.join(later_changes)}); "
                        f"pre-rollback safety snapshot saved ({pre_rollback_tag or pre_rollback_snapshot}); "
                        f"re-run with --force to discard later edits"
                    )

        if git_tag and git_repo.is_repo():
            git_repo.reset(git_tag)

        # Security invariant (Z1/Z1b/Z2): NEVER trust unanchored `post-upgrade.json["created_sidecars"]`
        # for file deletion (`post-upgrade.json` is strictly for post-upgrade edit conflict detection).
        # Cleanup scope is strictly the Git-tag-anchored `manifest["absent_files"]` intersected with
        # the fixed non-tree state allowlist `_STATE_SIDECAR_FILENAMES`.
        cleanup_sidecars = sorted(
            set(meta.get("absent_files") or ()) & set(_STATE_SIDECAR_FILENAMES)
        )
        restored_files = _restore_files_from_backup(
            identity.directory,
            backup_dir,
            files_map,
            created_sidecars=cleanup_sidecars,
        )

        if git_repo.is_repo():
            _refresh_tree_git_index(tree_dir)

        return {
            "ok": True,
            "identity": identity.id,
            "backup_id": clean_id,
            "git_tag": git_tag,
            "restored_files": sorted(restored_files),
            "verified_sha256": True,
            **({"discarded_later_nodes": later_changes, "discarded_later_changes": later_changes} if later_changes else {}),
            **({"pre_rollback_snapshot": pre_rollback_snapshot} if pre_rollback_snapshot else {}),
            **({"pre_rollback_tag": pre_rollback_tag} if pre_rollback_tag else {}),
        }


def auto_upgrade_if_eligible(identity) -> dict[str, Any] | None:
    """Losslessly auto-upgrade an existing identity's Behavior Tree at startup when
    `doctor(identity)` reports `status == 'upgrade_available'` with zero plane conflicts
    and zero pending interrupted upgrades.

    Never blocks startup: any failure rolls back atomically inside `upgrade()` and returns
    `{"ok": False, "error": ...}` so the host continues loading cleanly."""
    tree_dir = identity.directory / "tree"
    if not (tree_dir / "manifest.json").is_file():
        return None
    try:
        doc = doctor(identity)
    except Exception as exc:
        return {"ok": False, "skipped": False, "error": f"doctor failed: {exc}"}
    if (
        doc.get("status") != "upgrade_available"
        or bool(doc.get("plane_conflicts"))
        or bool(doc.get("pending_upgrade"))
        or not bool(doc.get("git_clean", True))
    ):
        return None
    try:
        return upgrade(identity, dry_run=False)
    except UpgradeRefused as exc:
        return {"ok": False, "skipped": False, "error": str(exc), "behavior_violations": exc.violations}
    except Exception as exc:
        return {"ok": False, "skipped": False, "error": str(exc)}
