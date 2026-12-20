"""Global skill sources & promoted skills: set up once on this computer (`$HARNESS_DATA/skills`
and `$HARNESS_DATA/skill-sources.json`), with per-bot access controlled via `Identity.access_policy()`
and per-bot SHA-256 execution approvals in `<identity>/global-skill-approvals.json`.

A skill is a folder with a SKILL.md (the format Agent Skills, OpenClaw, Hermes and Claude Code
share), so skills written elsewhere can be brought in once globally. A source is named the way
harness install and harness agent adopt name where something comes from:

    a folder or a SKILL.md on this computer       ~/skills/expenses, ./SKILL.md
    a repository                                  github:OWNER/REPO[#FOLDER], git:URL[@REF][#FOLDER],
                                                  https://github.com/OWNER/REPO[/tree/REF/FOLDER]
    an archive or one SKILL.md at an address      https://example.com/skills.zip, https://example.com/SKILL.md

It holds one skill (a SKILL.md at its top) or several (every folder in it with a SKILL.md).
Legacy per-identity `skill-sources.json` entries and `source == "installed"` skills are migrated
under an exclusive lock (startup / explicit write paths only — never inside GET handlers) into
the global catalog while preserving collisions locally, backing up `skill-sources.json` to
`skill-sources.json.migrated.bak`, and adding `[access]` deny entries for identities that did
not originally own each migrated skill so upgrading never widens access.

The host route /api/agent/skill_sources is skill_sources(); harness skills and
harness.sdk.Agent do the same."""

import contextlib
import hashlib
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path

from harness.sdk import Problem, file_lock

from harness_agent.memory.learning import parse_skill_md
from harness_agent.memory.state import (
    Identity,
    access_policy_lock,
    agents_root,
    identities as list_identities,
    read,
    save,
)

FILE = "skill-sources.json"
APPROVALS_FILE = "global-skill-approvals.json"
# How deep in a source a SKILL.md is looked for, and how many skills one source may bring.
DEPTH, MOST = 5, 200
SKIPPED = {".git", "node_modules", "__pycache__", ".venv"}

_LOCK_GUARD = threading.Lock()
_DIR_LOCKS: dict[str, threading.RLock] = {}
_LOCK_DEPTH = threading.local()


@contextlib.contextmanager
def _migration_lock(base_dir: Path):
    """Re-entrant per-directory lock combining an in-process RLock and an OS file lock."""
    resolved = Path(base_dir).expanduser().resolve()
    key = str(resolved)
    with _LOCK_GUARD:
        rlock = _DIR_LOCKS.get(key)
        if rlock is None:
            rlock = threading.RLock()
            _DIR_LOCKS[key] = rlock
    depths = getattr(_LOCK_DEPTH, "depths", None)
    if depths is None:
        depths = {}
        _LOCK_DEPTH.depths = depths
    with rlock:
        depth = depths.get(key, 0)
        depths[key] = depth + 1
        try:
            if depth == 0:
                lock_path = resolved / ".skill-migration.lock"
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                with file_lock(lock_path):
                    yield
            else:
                yield
        finally:
            rem = depths.get(key, 1) - 1
            if rem <= 0:
                depths.pop(key, None)
            else:
                depths[key] = rem


def _data_dir(life=None, data_dir: Path | None = None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    from harness.sdk import data as harness_data

    return Path(harness_data())


def global_skills_root(data_dir: Path | None = None, *, life=None) -> Path:
    return _data_dir(life=life, data_dir=data_dir) / "skills"


def _sources_file(data_dir: Path | None = None, *, life=None) -> Path:
    return _data_dir(life=life, data_dir=data_dir) / FILE


def _kept(data_dir: Path | None = None, *, life=None) -> list:
    return [dict(row) for row in read(_sources_file(data_dir, life=life), [])]


def _slug(name) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", str(name).lower()).strip("_")[:60] or "skill"


def _spec(text: str) -> str:
    """The source as harness.packages.sources parses it (github:OWNER/REPO[#FOLDER] is its git form)."""
    github = re.match(r"^github:([A-Za-z0-9-]+)/([A-Za-z0-9._-]+?)(?:\.git)?(?:#(.*))?$", text)
    if github:
        return f"git:github.com/{github.group(1)}/{github.group(2)}" + (f"#{github.group(3)}" if github.group(3) else "")
    return text


def _fetched(text: str, into: Path, log) -> tuple:
    """(the folder holding what the source `text` has, its kind: path, git or url)."""
    from harness.sdk import package_sources as sources

    text = str(text or "").strip()
    if not text:
        raise Problem("name where the skills come from", "a folder, a SKILL.md, github:OWNER/REPO, or an address",
                      code="no_source")
    local = Path(os.path.expanduser(text))
    try:
        if local.is_file() and local.suffix.lower() == ".md":
            folder = into / "one"
            folder.mkdir(parents=True)
            shutil.copyfile(local, folder / "SKILL.md")
            return folder, "path"
        if re.match(r"^https?://", text) and text.split("?")[0].lower().endswith(".md"):
            from harness.sdk import open_url

            log(f"downloading {text}")
            with open_url(text, timeout=60) as response:
                data = response.read(1_000_001)
            if len(data) > 1_000_000:
                raise ValueError("larger than 1 MB")
            folder = into / "one"
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_bytes(data)
            return folder, "url"
        parsed = sources.parse(_spec(text))
        if parsed.kind == "registry":
            raise ValueError("this names a package of the registry, not a place skills are kept")
        folder, _ = sources.fetch(parsed, into, log=log)
        return Path(folder), parsed.kind
    except Problem:
        raise
    except (ValueError, OSError) as error:
        raise Problem(f"{text} could not be read: {' '.join(str(error).split())[:300]}",
                      "give a folder or a SKILL.md here, github:OWNER/REPO[#FOLDER], or the address of an archive "
                      "or of a SKILL.md", code="source_unreadable") from None


def _skills_in(folder: Path) -> list:
    """The skills a source holds: [(folder, {name, description, body})], itself when it has a
    SKILL.md at its top, else every folder in it that has one."""
    found = []
    tops = [folder] if (folder / "SKILL.md").is_file() else []
    if not tops:
        for root, folders, files in os.walk(folder):
            folders[:] = sorted(name for name in folders if name not in SKIPPED)
            if len(Path(root).relative_to(folder).parts) >= DEPTH:
                folders[:] = []
            if "SKILL.md" in files:
                tops.append(Path(root))
                folders[:] = []  # a skill's own folders are its files
    for top in tops[:MOST]:
        try:
            found.append((top, parse_skill_md((top / "SKILL.md").read_text(encoding="utf-8", errors="replace"))))
        except ValueError:
            continue
    return found


def _tree_digest(folder: Path, *, ignore_origin: bool = True) -> str:
    """Deterministic SHA-256 digest of all non-ignored files in `folder` (including hidden dirs/files)."""
    h = hashlib.sha256()
    root = Path(folder)
    if not root.is_dir():
        return ""
    entries: list[tuple[str, Path]] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED and not (Path(current) / d).is_symlink())
        for fname in sorted(files):
            if fname in SKIPPED:
                continue
            if ignore_origin and fname == "origin.json" and Path(current) == root:
                continue
            p = Path(current) / fname
            if p.is_symlink() or not p.is_file():
                continue
            entries.append((p.relative_to(root).as_posix(), p))
    entries.sort(key=lambda item: item[0])
    for rel, p in entries:
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        h.update(p.read_bytes())
        h.update(b"\x00")
    return h.hexdigest()


def _copy_skill_tree(src: Path, dst: Path, *, ignore_root_files: tuple[str, ...] = ()) -> None:
    """Copy a skill folder without copying or dereferencing symlinks (matching `_tree_digest`)."""
    src_root = Path(src).resolve()
    root_ignored = set(ignore_root_files)

    def _ignore(directory: str, names: list[str]) -> set[str]:
        base = Path(directory)
        at_root = base.resolve() == src_root
        return {
            name
            for name in names
            if name in SKIPPED
            or (at_root and name in root_ignored)
            or (base / name).is_symlink()
        }

    shutil.copytree(src, dst, ignore=_ignore)


def _staging_dir(parent: Path, prefix: str) -> Path:
    return parent / f".{prefix}-{os.getpid()}-{threading.get_ident()}-{secrets.token_hex(4)}"


# -- Per-bot SHA-256 execution approvals for global executable skills --------------------


def program_sha256(path: Path) -> str:
    """Hex SHA-256 digest of a skill program file."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _approvals_path(identity) -> Path:
    return Path(identity.directory) / APPROVALS_FILE


def read_global_skill_approvals(identity) -> dict:
    raw = read(_approvals_path(identity), {}, recover=True)
    return dict(raw) if isinstance(raw, dict) else {}


def record_global_skill_approval(
    identity,
    name: str,
    digest: str,
    *,
    evidence: str = "own_test",
    tested: float | None = None,
) -> dict:
    """Persist per-identity SHA-256 approval for a global executable skill."""
    approvals = read_global_skill_approvals(identity)
    entry = {
        "sha256": str(digest),
        "evidence": str(evidence or "own_test"),
        "tested": float(time.time() if tested is None else tested),
        "test": "passed",
    }
    approvals[str(name)] = entry
    save(_approvals_path(identity), approvals)
    return entry


def global_skill_approval(identity, name: str, folder: Path) -> dict | None:
    """Return `identity`'s valid SHA-256 approval record for a global skill program, or None."""
    folder = Path(folder)
    proposed = folder / "program.proposed.py"
    if proposed.is_file() and not proposed.is_symlink():
        target = proposed
    else:
        prog = folder / "program.py"
        if not prog.is_file() or prog.is_symlink():
            return None
        target = prog
    approvals = read_global_skill_approvals(identity)
    entry = approvals.get(str(name))
    if not isinstance(entry, dict) or entry.get("test") != "passed":
        return None
    try:
        current_sha = program_sha256(target)
    except OSError:
        return None
    if not entry.get("sha256") or entry.get("sha256") != current_sha:
        return None
    return entry


def global_skill_approved_program(identity, name: str, folder: Path) -> Path | None:
    """Return the executable program Path for a global skill ONLY if approved for `identity`
    (or explicitly promoted from a verified local skill via `promote_learned_skill`)."""
    folder = Path(folder)
    proposed = folder / "program.proposed.py"
    if proposed.is_file() and not proposed.is_symlink():
        return proposed if global_skill_approval(identity, name, folder) is not None else None
    prog = folder / "program.py"
    if prog.is_file() and not prog.is_symlink():
        origin = read(folder / "origin.json", {}, recover=True)
        if isinstance(origin, dict) and origin.get("source") == "promoted":
            return prog
        return prog if global_skill_approval(identity, name, folder) is not None else None
    return None


# -- Locked, atomic, non-destructive migration -------------------------------------------


def _backup_legacy_file(legacy_file: Path) -> Path:
    bak = legacy_file.with_name(f"{FILE}.migrated.bak")
    if bak.exists():
        bak = legacy_file.with_name(f"{FILE}.migrated.{int(time.time())}.{secrets.token_hex(2)}.bak")
    os.replace(legacy_file, bak)
    return bak


def migrate_legacy_identity_sources(data_dir: Path | None = None, *, root: Path | None = None) -> dict:
    """Locked, atomic, non-destructive migration of legacy per-identity `skill-sources.json`
    and `source == 'installed'` skills into `<data_dir>/skill-sources.json` and `<data_dir>/skills/`.

    Safety invariants:
    - Protected by `_migration_lock(base_dir)` (in-process RLock + cross-process OS file lock).
    - Never called from GET handlers; runs on startup and explicit write paths only.
    - Copies each skill into a sibling staging folder, verifies integrity, then atomically renames.
    - Collisions with differing contents (e.g. another bot's customized skill or tested `program.py`)
      are NEVER deleted; the colliding folder stays locally with `source="local", migration_preserved=True`.
    - Migrated legacy `installed` skills with `program.py` are stored as `program.proposed.py` in
      the global catalog with per-bot SHA-256 approval recorded ONLY for the bot that tested it.
    - Legacy `<identity>/skill-sources.json` is backed up to `skill-sources.json.migrated.bak`.
    - Bots that did not originally own a newly migrated skill receive an explicit `access.skills.deny`
      entry so upgrading never widens access.
    """
    from harness.sdk import access as access_mod

    base_dir = _data_dir(data_dir=data_dir)
    ag_root = Path(root) if root is not None else agents_root()
    if not ag_root.is_dir():
        return {"migrated_sources": 0, "migrated_skills": 0, "preserved_collisions": [], "access_denied": {}}

    with _migration_lock(base_dir):
        if not ag_root.is_dir():
            return {"migrated_sources": 0, "migrated_skills": 0, "preserved_collisions": [], "access_denied": {}}

        g_root = global_skills_root(base_dir)
        g_sources_file = _sources_file(base_dir)
        existing_sources = _kept(base_dir)
        seen_from = {row.get("from"): row for row in existing_sources if isinstance(row, dict) and row.get("from")}
        taken_ids = {row.get("id") for row in existing_sources if isinstance(row, dict) and row.get("id")}

        # Snapshot every identity's existing skills BEFORE mutating anything so we know
        # exactly which bots originally had each skill (prevents access widening).
        known_identity_ids = set(list_identities(ag_root))
        id_dirs = [
            p for p in sorted(ag_root.iterdir(), key=lambda item: item.name.lower())
            if p.is_dir() and not p.name.startswith(".")
        ]
        owners_by_skill: dict[str, set[str]] = {}
        for id_dir in id_dirs:
            legacy_skills_dir = id_dir / "skills"
            if legacy_skills_dir.is_dir():
                for sdir in legacy_skills_dir.iterdir():
                    if sdir.is_dir() and not sdir.is_symlink() and not sdir.name.startswith("."):
                        owners_by_skill.setdefault(sdir.name, set()).add(id_dir.name)

        sources_dirty = False
        migrated_sources = 0
        migrated_skills = 0
        skills_needing_access_deny: set[str] = set()
        preserved_collisions: list[dict] = []
        legacy_files_to_backup: list[Path] = []
        clean_dirs_to_remove: list[tuple[Path, Path]] = []
        source_id_remaps: dict[str, dict[str, str]] = {}

        # Phase 1a: Merge legacy `skill-sources.json` entries in memory and record any
        # per-identity source ID renames/deduplications before staging skills.
        for id_dir in id_dirs:
            bid = id_dir.name
            legacy_file = id_dir / FILE
            if not (legacy_file.is_file() and not legacy_file.is_symlink()):
                continue
            id_remap = source_id_remaps.setdefault(bid, {})
            legacy_rows = read(legacy_file, [], recover=True)
            if isinstance(legacy_rows, dict) and isinstance(legacy_rows.get("sources"), list):
                legacy_rows = legacy_rows["sources"]
            if isinstance(legacy_rows, list):
                for row in legacy_rows:
                    if not isinstance(row, dict) or not row.get("from"):
                        continue
                    src_from = row["from"]
                    old_id = str(row.get("id") or "").strip()
                    if src_from in seen_from:
                        target_row = seen_from[src_from]
                        target_id = str(target_row.get("id") or "").strip()
                        if old_id and target_id:
                            id_remap[old_id] = target_id
                        merged = sorted({*(target_row.get("skills") or ()), *(row.get("skills") or ())})
                        if merged != target_row.get("skills"):
                            target_row["skills"] = merged
                            sources_dirty = True
                        continue
                    rid = str(row.get("id") or _slug(Path(src_from.split("#")[-1].rstrip("/")).stem or "source")[:24])
                    if rid in taken_ids:
                        base = rid[:20]
                        rid = next(f"{base}_{n}" for n in range(2, 1000) if f"{base}_{n}" not in taken_ids)
                    taken_ids.add(rid)
                    if old_id:
                        id_remap[old_id] = rid
                    new_row = {**row, "id": rid}
                    existing_sources.append(new_row)
                    seen_from[src_from] = new_row
                    sources_dirty = True
                    migrated_sources += 1
            legacy_files_to_backup.append(legacy_file)

        def _resolved_skill_source_id(bid: str, origin: dict) -> str | None:
            orig_from = origin.get("from")
            if orig_from and orig_from in seen_from:
                target_id = str(seen_from[orig_from].get("id") or "").strip()
                if target_id:
                    return target_id
            orig_source_id = str(origin.get("skill_source") or "").strip()
            if orig_source_id:
                remapped = source_id_remaps.get(bid, {}).get(orig_source_id)
                if remapped:
                    return remapped
            return None

        # Phase 1b: Stage legacy installed skills into temporary sibling folders and
        # classify duplicates/collisions without publishing anything yet.
        staged_moves: list[dict] = []
        planned_staging_by_skill: dict[str, Path] = {}
        preserved_to_mark: list[tuple[Path, dict, str, str]] = []
        access_denied: dict[str, list[str]] = {}

        try:
            for id_dir in id_dirs:
                bid = id_dir.name
                legacy_skills_dir = id_dir / "skills"
                if not legacy_skills_dir.is_dir():
                    continue
                for sdir in sorted(legacy_skills_dir.iterdir(), key=lambda p: p.name.lower()):
                    if not sdir.is_dir() or sdir.is_symlink() or sdir.name.startswith("."):
                        continue
                    origin = read(sdir / "origin.json", {}, recover=True)
                    if not isinstance(origin, dict) or origin.get("source") != "installed":
                        continue
                    dest = g_root / sdir.name
                    g_root.mkdir(parents=True, exist_ok=True)

                    existing_target = planned_staging_by_skill.get(sdir.name)
                    if existing_target is None and dest.exists():
                        existing_target = dest

                    if existing_target is None:
                        has_prog = (sdir / "program.py").is_file() and not (sdir / "program.py").is_symlink()
                        has_prop = (sdir / "program.proposed.py").is_file() and not (sdir / "program.proposed.py").is_symlink()
                        if has_prog and has_prop:
                            # Ambiguous dual-program folder: preserve locally rather than discarding either.
                            preserved_to_mark.append((sdir, origin, bid, sdir.name))
                            continue

                        staging = _staging_dir(g_root, f"migrate-{_slug(sdir.name)[:24]}")
                        try:
                            _copy_skill_tree(sdir, staging)
                            if _tree_digest(sdir, ignore_origin=True) != _tree_digest(staging, ignore_origin=True):
                                raise OSError(f"staged copy integrity mismatch for skill {sdir.name!r}")
                            next_origin = dict(origin)
                            resolved_src_id = _resolved_skill_source_id(bid, origin)
                            if resolved_src_id:
                                next_origin["skill_source"] = resolved_src_id
                            approved_sha = None
                            if has_prog:
                                # Keep global copy unapproved for other bots; record per-bot approval
                                # ONLY for the bot that already tested this exact program.
                                os.replace(staging / "program.py", staging / "program.proposed.py")
                                approved_sha = program_sha256(staging / "program.proposed.py")
                                save(staging / "origin.json", {
                                    **{k: v for k, v in next_origin.items() if k not in ("tested", "test")},
                                    "source": "installed",
                                    "evidence": "proposed",
                                    "waits": "its own test here",
                                })
                            elif resolved_src_id and resolved_src_id != origin.get("skill_source"):
                                save(staging / "origin.json", next_origin)
                        except BaseException:
                            shutil.rmtree(staging, ignore_errors=True)
                            raise

                        planned_staging_by_skill[sdir.name] = staging
                        staged_moves.append({
                            "bid": bid,
                            "sdir": sdir,
                            "staging": staging,
                            "dest": dest,
                            "origin": next_origin,
                            "approved_sha": approved_sha,
                            "published": False,
                        })
                        skills_needing_access_deny.add(sdir.name)
                        clean_dirs_to_remove.append((sdir, dest))
                    else:
                        # Destination already exists (either on disk or staged earlier in this run):
                        # ONLY deduplicate when contents are byte-identical (including filenames and
                        # dotfiles/hidden directories, so a second bot's customization or tested
                        # program.py is never dropped).
                        if _tree_digest(sdir, ignore_origin=True) == _tree_digest(existing_target, ignore_origin=True):
                            clean_dirs_to_remove.append((sdir, dest))
                            if sdir.name not in planned_staging_by_skill and dest.is_dir():
                                dest_origin = read(dest / "origin.json", {}, recover=True)
                                if isinstance(dest_origin, dict) and dest_origin.get("source") == "installed":
                                    skills_needing_access_deny.add(sdir.name)
                        else:
                            preserved_to_mark.append((sdir, origin, bid, sdir.name))

            # Phase 2: Prevent access widening BEFORE publishing staged skills into `g_root`.
            # Any existing identity that did NOT own a migrated skill receives an explicit deny
            # rule first, so a failure during `set_access_policy()` never exposes unguarded skills
            # and a subsequent retry restores all missing deny rules cleanly.
            if skills_needing_access_deny and known_identity_ids:
                for bid in sorted(known_identity_ids):
                    ident = Identity(bid, root=ag_root, create=False)
                    with access_policy_lock(ident):
                        pol = ident.access_policy()
                        changed = False
                        denied_for_bot: list[str] = []
                        for skill_name in sorted(skills_needing_access_deny):
                            if bid in owners_by_skill.get(skill_name, ()):
                                continue
                            if access_mod.allows_item(pol, "skills", skill_name):
                                pol = access_mod.set_item_access(pol, "skills", skill_name, False)
                                changed = True
                                denied_for_bot.append(skill_name)
                        if changed:
                            ident.set_access_policy(pol)
                            access_denied[bid] = denied_for_bot

            # Phase 3: Atomically publish staged skills into `g_root` and record per-bot approvals.
            for move in staged_moves:
                os.rename(move["staging"], move["dest"])
                move["published"] = True
                if move["approved_sha"] and move["bid"] in known_identity_ids:
                    ident = Identity(move["bid"], root=ag_root, create=False)
                    record_global_skill_approval(
                        ident,
                        move["sdir"].name,
                        move["approved_sha"],
                        evidence=str(move["origin"].get("evidence") or "own_test"),
                        tested=move["origin"].get("tested"),
                    )
                migrated_skills += 1
        except BaseException:
            for move in staged_moves:
                if not move["published"]:
                    shutil.rmtree(move["staging"], ignore_errors=True)
            raise

        # Mark colliding local copies after access rules and publication have succeeded.
        for sdir, origin, bid, skill_name in preserved_to_mark:
            save(sdir / "origin.json", {
                **origin,
                "source": "local",
                "migrated_from": "installed",
                "migration_preserved": True,
            })
            preserved_collisions.append({"identity": bid, "skill": skill_name})

        # Phase 4: Persist merged global skill sources BEFORE backing up any legacy files.
        if sources_dirty:
            g_sources_file.parent.mkdir(parents=True, exist_ok=True)
            save(g_sources_file, existing_sources)

        # Back up legacy skill-sources.json files instead of unlinking.
        for legacy_file in legacy_files_to_backup:
            if legacy_file.is_file():
                try:
                    _backup_legacy_file(legacy_file)
                except OSError:
                    pass

        # Phase 5: Clean up only verified, cleanly migrated duplicate legacy skill folders.
        for sdir, dest in clean_dirs_to_remove:
            if dest.is_dir() and sdir.is_dir():
                try:
                    shutil.rmtree(sdir)
                except OSError:
                    pass

        return {
            "migrated_sources": migrated_sources,
            "migrated_skills": migrated_skills,
            "preserved_collisions": preserved_collisions,
            "access_denied": access_denied,
        }


def authorized_global_skill_dirs(identity, *, data_dir: Path | None = None) -> dict[str, Path]:
    """Return `{name: folder}` of globally enabled skills in `<data_dir>/skills` that
    `identity.access_policy()` allows and that are not shadowed by the identity's own skills."""
    from harness.sdk import Settings, access as access_mod

    base_dir = _data_dir(data_dir=data_dir)
    g_root = global_skills_root(base_dir)
    if not g_root.is_dir():
        return {}
    try:
        off = set((Settings(base_dir).get().get("skills") or {}).get("off") or ())
    except Exception:
        off = set()
    policy = identity.access_policy() if hasattr(identity, "access_policy") else None
    own_root = Path(identity.directory) / "skills"
    allowed: dict[str, Path] = {}
    for folder in sorted(g_root.iterdir(), key=lambda p: p.name.lower()):
        if folder.name.startswith(".") or not folder.is_dir() or folder.is_symlink():
            continue
        doc = folder / "SKILL.md"
        if not doc.is_file() or doc.is_symlink():
            continue
        name = folder.name
        if name in off:
            continue
        if (own_root / name / "SKILL.md").is_file():
            continue
        if policy is not None and not access_mod.allows_item(policy, "skills", name):
            continue
        allowed[name] = folder
    return allowed


def promote_learned_skill(identity, name: str, *, data_dir: Path | None = None) -> dict:
    """Copy a bot-learned skill (`<identity>/skills/<name>`) atomically into the global skills
    catalog (`<data_dir>/skills/<name>`) so any authorized Ghost Bot can use it."""
    clean = str(name or "").strip()
    if not clean or "/" in clean or "\\" in clean or clean in (".", ".."):
        raise Problem(f"invalid skill name {name!r}", "choose an existing learned skill", code="no_skill")
    raw_src = Path(identity.directory) / "skills" / clean
    if raw_src.is_symlink():
        raise Problem(f"no learned skill {clean!r} on {identity.id}", "choose an existing learned skill", code="no_skill")
    src = raw_src.resolve()
    own_root = (Path(identity.directory) / "skills").resolve()
    if own_root not in src.parents or not (src / "SKILL.md").is_file() or (src / "SKILL.md").is_symlink():
        raise Problem(f"no learned skill {clean!r} on {identity.id}", "choose an existing learned skill", code="no_skill")
    base_dir = _data_dir(data_dir=data_dir)
    slug = _slug(clean)
    with _migration_lock(base_dir):
        g_root = global_skills_root(base_dir)
        g_root.mkdir(parents=True, exist_ok=True)
        dest = g_root / slug
        staging = _staging_dir(g_root, f"promote-{slug[:24]}")
        backup = None
        try:
            _copy_skill_tree(src, staging, ignore_root_files=("origin.json",))
            save(staging / "origin.json", {
                "source": "promoted",
                "from_identity": identity.id,
                "from_name": identity.name,
                "time": time.time(),
            })
            if dest.exists():
                backup = _staging_dir(g_root, f"prev-{slug[:24]}")
                os.rename(dest, backup)
            os.rename(staging, dest)
            if backup is not None:
                shutil.rmtree(backup, ignore_errors=True)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            if backup is not None and backup.exists() and not dest.exists():
                try:
                    os.rename(backup, dest)
                except OSError:
                    pass
            raise
    return {"name": slug, "path": str(dest), "from_identity": identity.id}


def delete_global_skill(name: str, *, data_dir: Path | None = None, life=None) -> dict:
    """Delete a user-installed or promoted global skill from `<data_dir>/skills/<name>`."""
    clean = str(name or "").strip()
    if not clean or "/" in clean or "\\" in clean or clean in (".", ".."):
        raise Problem(f"invalid skill name {name!r}", "choose an existing global skill", code="no_skill")
    base_dir = _data_dir(life=life, data_dir=data_dir)
    with _migration_lock(base_dir):
        g_root = global_skills_root(base_dir).resolve()
        target = (g_root / clean).resolve()
        if g_root not in target.parents or not target.is_dir():
            raise Problem(f"no global skill {clean!r}", "only user-installed or promoted global skills can be removed here",
                          code="no_skill")
        shutil.rmtree(target)
    return {"deleted": clean}


def _existing_global_skill_names(data_dir: Path) -> set[str]:
    root = global_skills_root(data_dir)
    if not root.is_dir():
        return set()
    return {
        folder.name
        for folder in root.iterdir()
        if folder.is_dir() and not folder.name.startswith(".") and (folder / "SKILL.md").is_file()
    }


def test(life, source, log=None, *, data_dir: Path | None = None) -> dict:
    """Read a source without taking anything in: {from, kind, skills: [{name, description,
    program}], seconds}. `source`: where it is, or the id of one that was added."""
    log = log or (lambda message: None)
    base_dir = _data_dir(life=life, data_dir=data_dir)
    text = next((row["from"] for row in _kept(base_dir) if row["id"] == source), str(source or ""))
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="harness-skills-") as temporary:
        folder, kind = _fetched(text, Path(temporary), log)
        skills = [{"name": parsed["name"], "description": parsed["description"],
                   "program": (top / "program.py").is_file()} for top, parsed in _skills_in(folder)]
    if not skills:
        raise Problem(f"{text} holds no skill", "a skill is a folder with a SKILL.md that names it (name: in its "
                      "front matter)", code="no_skills")
    return {"from": text, "kind": kind, "skills": skills, "seconds": round(time.monotonic() - started, 1)}


def _take(base_dir: Path, top: Path, parsed: dict, source: dict, *, clock=time.time) -> str:
    """Stage and atomically move one skill of a source into the global skills folder."""
    name = _slug(parsed["name"])
    g_root = global_skills_root(base_dir)
    g_root.mkdir(parents=True, exist_ok=True)
    target = g_root / name
    staging = _staging_dir(g_root, f"take-{name[:24]}")
    try:
        _copy_skill_tree(top, staging)
        waits = (staging / "program.py").is_file()
        if waits:
            os.replace(staging / "program.py", staging / "program.proposed.py")
        save(staging / "origin.json", {"source": "installed", "from": source["from"], "skill_source": source["id"],
                                       "time": clock(), "evidence": "proposed",
                                       **({"waits": "its own test here"} if waits else {})})
        os.rename(staging, target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return name


def _read_in(base_dir: Path, row: dict, log, *, clock=time.time) -> tuple:
    """Read the source of `row` and take in the global skills not yet present."""
    have = _existing_global_skill_names(base_dir)
    taken, left = [], []
    with tempfile.TemporaryDirectory(prefix="harness-skills-") as temporary:
        folder, kind = _fetched(row["from"], Path(temporary), log)
        row["kind"] = kind
        found = _skills_in(folder)
        if not found:
            raise Problem(f"{row['from']} holds no skill", "a skill is a folder with a SKILL.md that names it "
                          "(name: in its front matter)", code="no_skills")
        for top, parsed in found:
            name = _slug(parsed["name"])
            if name in have:
                left.append(name)
                continue
            taken.append(_take(base_dir, top, parsed, row, clock=clock))
            have.add(name)
    row["checked"] = clock()
    row["skills"] = sorted({*row.get("skills", []), *taken})
    return taken, [name for name in left if name not in row["skills"]]


def add(life, source, log=None, *, data_dir: Path | None = None) -> dict:
    """Add a global skill source and take its skills into `<data_dir>/skills/`."""
    log = log or (lambda message: None)
    base_dir = _data_dir(life=life, data_dir=data_dir)
    with _migration_lock(base_dir):
        migrate_legacy_identity_sources(base_dir)
        clock = getattr(life, "clock", time.time) if life is not None else time.time
        text = str(source or "").strip()
        rows = _kept(base_dir)
        if any(row["from"] == text for row in rows):
            raise Problem(f"{text} is a skill source already", "the-harness skills update reads it again", code="source_exists")
        taken = {row["id"] for row in rows}
        base = _slug(Path(text.split("#")[-1].rstrip("/")).stem or "source")[:24]
        identifier = base if base not in taken else next(f"{base}_{n}" for n in range(2, 1000) if f"{base}_{n}" not in taken)
        row = {"id": identifier, "from": text, "added": clock(), "skills": []}
        added, skipped = _read_in(base_dir, row, log, clock=clock)
        save(_sources_file(base_dir), [*rows, row])
    return {"id": identifier, "from": text, "kind": row["kind"], "added": added, "skipped": skipped}


def update(life, identifier=None, log=None, *, data_dir: Path | None = None) -> dict:
    """Read global skill sources again (or the one named) and take in new skills."""
    log = log or (lambda message: None)
    base_dir = _data_dir(life=life, data_dir=data_dir)
    with _migration_lock(base_dir):
        migrate_legacy_identity_sources(base_dir)
        clock = getattr(life, "clock", time.time) if life is not None else time.time
        rows = _kept(base_dir)
        if identifier and not any(row["id"] == identifier for row in rows):
            raise Problem(f"no skill source {identifier!r}", "the-harness skills sources lists them", code="no_source")
        updated = {}
        for row in rows:
            if identifier in (None, row["id"]):
                updated[row["id"]] = _read_in(base_dir, row, log, clock=clock)[0]
        save(_sources_file(base_dir), rows)
    return {"updated": updated}


def remove(life, identifier, keep=False, *, data_dir: Path | None = None) -> dict:
    """Forget a global skill source. The skills it brought are removed with it unless `keep`."""
    base_dir = _data_dir(life=life, data_dir=data_dir)
    with _migration_lock(base_dir):
        migrate_legacy_identity_sources(base_dir)
        rows = _kept(base_dir)
        row = next((row for row in rows if row["id"] == identifier), None)
        if row is None:
            raise Problem(f"no skill source {identifier!r}", "the-harness skills sources lists them", code="no_source")
        removed = []
        g_root = global_skills_root(base_dir)
        if not keep:
            for name in row.get("skills", []):
                folder = g_root / name
                origin = read(folder / "origin.json", {}, recover=True)
                if folder.is_dir() and origin.get("skill_source") == identifier:
                    shutil.rmtree(folder)
                    removed.append(name)
        save(_sources_file(base_dir), [other for other in rows if other["id"] != identifier])
    return {"removed": identifier, "skills_removed": removed, "skills_kept": [] if not keep else row.get("skills", [])}


def listing(life=None, *, data_dir: Path | None = None) -> dict:
    """{sources: [{id, from, kind, added, checked, skills: [{name, evidence, there}]}],
    shared: [{name, package, entries, read_only}]}: read-only listing of global skill sources
    and shared libraries (never mutates filesystem state)."""
    from harness.sdk import learning_libraries as libraries

    base_dir = _data_dir(life=life, data_dir=data_dir)
    g_root = global_skills_root(base_dir)
    have = _existing_global_skill_names(base_dir)
    rows = []
    for row in _kept(base_dir):
        skills_list = []
        for name in row.get("skills", []):
            origin = read(g_root / name / "origin.json", {}, recover=True) if name in have else {}
            skills_list.append({
                "name": name,
                "evidence": origin.get("evidence") or ("owner" if name in have else None),
                "there": name in have,
            })
        rows.append({
            "id": row["id"], "from": row["from"], "kind": row.get("kind"),
            "added": row.get("added"), "checked": row.get("checked"),
            "skills": skills_list,
        })
    try:
        shared = [{"name": row.get("name"), "package": row.get("package") or "", "entries": row.get("entries"),
                   "folder": row.get("directory"), "read_only": True} for row in libraries()]
    except (OSError, ValueError):
        shared = []
    return {"sources": rows, "shared": shared}


def skill_sources(server, body):
    """GET: global skill sources and shared libraries (read-only, no migration).
    POST {action: add | remove | test | update | delete_global_skill, from | id | name, keep}:
    the sources after it, and `result`."""
    from harness_agent.host import _one

    app_dir = getattr(getattr(server, "app", None), "directory", None)
    data_dir = Path(app_dir) if app_dir else None
    action = _one(body.get("action"))
    result = None
    if action == "add":
        result = add(None, body.get("from"), data_dir=data_dir)
    elif action == "remove":
        result = remove(None, body.get("id"), keep=bool(body.get("keep")), data_dir=data_dir)
    elif action == "test":
        result = test(None, body.get("id") or body.get("from"), data_dir=data_dir)
    elif action == "update":
        result = update(None, body.get("id"), data_dir=data_dir)
    elif action == "delete_global_skill":
        result = delete_global_skill(body.get("name"), data_dir=data_dir)
    elif action:
        raise Problem(f"no action {action!r} for skill sources",
                      "the actions are add, remove, test, update and delete_global_skill",
                      code="no_action")
    return {**listing(data_dir=data_dir), **({"result": result} if result is not None else {})}
