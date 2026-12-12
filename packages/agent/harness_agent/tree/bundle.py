"""Portable Skill-Tree Bundle export (Share) and 3-way semantic Preview / Merge engine.

A Ghost Bot's capabilities live across two coupled structures:
  1. Its Git-backed Behavior Tree (`<identity>/tree/nodes/*.json`), where soft nodes define
     situations, reflexes, context injectors, and triggers (`do.skill` / `do.inject.skills`).
  2. Its learned / installed skills (`<identity>/skills/<name>/` and `<identity>/library/`).

This module provides a clean, L4-safe protocol for sharing and merging skill trees across:
  - Portable JSON bundles (`format: "harness.skill_tree.v1"`)
  - Another local Identity on this computer (`source_identity`)
  - Another Git branch in the current identity's Behavior Tree (`source_branch`)

Safety invariants preserved:
  - Hard-invariant L4 guardrails (`invariant == "hard"`) are never exported or overwritten.
  - Local computer paths, group identifiers, and secrets/credentials are scrubbed or blocked
    before export (reusing `harness_agent.identity.take` privacy checks).
  - Imported executable skill code (`program.py`) lands as `program.proposed.py` with
    `evidence: "proposed"` until tested locally — never auto-executed on import.
  - Every merge mutation executes inside `Tree.batch()` with atomic `validate_tree_invariants`
    verification and a single native Git commit (or full rollback on failure).
"""
from __future__ import annotations

from copy import deepcopy
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

from harness.sdk import atomic_write, data as harness_data, hidden_window_kwargs
from harness_agent.identity import take
from harness_agent.memory.learning import parse_skill_md
from harness_agent.memory.state import Identity, read, save
from harness_agent.tree.reactions import Tree
from harness_agent.tree.tree_git import (
    SEED_NODE_NAMES,
    _canonical_node_payload,
    _run_git,
    _validate_git_ref,
    node_display_label,
)

BUNDLE_FORMAT = "harness.skill_tree.v1"
VALID_STRATEGIES = frozenset({"skip", "theirs", "rename"})
_SAFE_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,59}$")
_SAFE_NODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_SEMANTIC_NODE_KEYS = ("parent", "kind", "policy", "decorator", "about", "when", "do")


def _slug_skill(name: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", str(name or "").lower()).strip("_")[:60] or "skill"


def _slug_node(name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "")).strip("._-")[:64]
    if not clean or not clean[0].isalnum():
        clean = "node_" + (clean or "imported")
    return clean


def _unique_name(base: str, existing: set[str], suffix: str = "_imported") -> str:
    candidate = f"{base}{suffix}"
    if candidate not in existing:
        return candidate
    idx = 2
    while f"{candidate}_{idx}" in existing:
        idx += 1
    return f"{candidate}_{idx}"


def extract_skill_refs(nodes: list[dict[str, Any]]) -> list[str]:
    """Return sorted non-builtin skill names referenced by `do.skill` or `do.inject.skills`."""
    found: set[str] = set()
    for node in nodes:
        do_val = node.get("do")
        if not isinstance(do_val, dict):
            continue
        sk = do_val.get("skill")
        if isinstance(sk, str) and sk.strip() and not sk.strip().startswith("builtin."):
            found.add(sk.strip())
        inj = do_val.get("inject")
        if isinstance(inj, dict):
            skills = inj.get("skills")
            if isinstance(skills, list):
                for item in skills:
                    if isinstance(item, str) and item.strip() and not item.strip().startswith("builtin."):
                        found.add(item.strip())
    return sorted(found)


def _rewrite_skill_refs(do_val: Any, renames: dict[str, str]) -> Any:
    if not renames or not isinstance(do_val, dict):
        return deepcopy(do_val)
    out = deepcopy(do_val)
    sk = out.get("skill")
    if isinstance(sk, str) and sk in renames:
        out["skill"] = renames[sk]
    inj = out.get("inject")
    if isinstance(inj, dict) and isinstance(inj.get("skills"), list):
        out["inject"]["skills"] = [renames.get(s, s) if isinstance(s, str) else s for s in inj["skills"]]
    return out


def load_nodes_from_git_ref(tree: Tree, ref: str) -> dict[str, dict[str, Any]]:
    """Read all `nodes/*.json` from a Git branch/tag/commit without modifying the working tree."""
    if not tree.git.is_repo():
        raise ValueError("git repository not available for this behavior tree")
    clean_ref = _validate_git_ref(ref, "ref")
    ls = _run_git(tree.git.dir, "ls-tree", "-r", "--name-only", clean_ref, "--", "nodes", check=False)
    if ls.returncode != 0:
        raise ValueError((ls.stderr or ls.stdout or f"unknown git ref {clean_ref!r}").strip())
    nodes: dict[str, dict[str, Any]] = {}
    for rel in sorted(ln.strip() for ln in ls.stdout.splitlines() if ln.strip().endswith(".json")):
        show = _run_git(tree.git.dir, "show", f"{clean_ref}:{rel}", check=False)
        if show.returncode != 0:
            continue
        try:
            raw = json.loads(show.stdout)
        except ValueError:
            continue
        if isinstance(raw, dict) and raw.get("name"):
            nodes[str(raw["name"])] = _canonical_node_payload(raw)
    return nodes


def _collect_skill_payload(identity: Identity, names: list[str], places: list[str]) -> list[dict[str, Any]]:
    """Collect sanitized text files for the requested skills from `identity`."""
    all_skills = take.skills_of(identity)
    exported: list[dict[str, Any]] = []
    for name in sorted(set(names)):
        raw_files = all_skills.get(name)
        if not raw_files:
            continue
        text_files: dict[str, str] = {}
        for rel, content in sorted(raw_files.items()):
            try:
                decoded = content.decode("utf-8")
            except UnicodeDecodeError:
                continue
            for place in places:
                decoded = decoded.replace(place, "~")
            text_files[rel] = decoded
        if "SKILL.md" not in text_files:
            continue
        try:
            parsed = parse_skill_md(text_files["SKILL.md"])
            desc = str(parsed.get("description") or "").strip()
        except ValueError:
            desc = ""
        exported.append({
            "name": name,
            "description": desc,
            "files": text_files,
            "has_program": "program.py" in text_files,
            "has_test": "test.py" in text_files,
        })
    return exported


def _topo_sort_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order nodes so any parent inside `nodes` appears before its children."""
    by_name = {str(n["name"]): n for n in nodes}
    ordered: list[dict[str, Any]] = []
    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(name: str) -> None:
        if name in visited or name in visiting:
            return
        visiting.add(name)
        node = by_name[name]
        parent = node.get("parent")
        if isinstance(parent, str) and parent in by_name:
            visit(parent)
        visiting.discard(name)
        visited.add(name)
        ordered.append(node)

    for item in sorted(nodes, key=lambda n: (float(n.get("order") or 100.0), str(n["name"]))):
        visit(str(item["name"]))
    return ordered


def _node_export_dict(node: dict[str, Any], places: list[str], replaced: dict[str, str], known: list[str]) -> dict[str, Any]:
    raw = {
        key: deepcopy(node.get(key))
        for key in ("name", "parent", "order", "kind", "policy", "decorator", "about", "when", "do", "enabled")
        if key in node and node.get(key) is not None
    }
    if "enabled" not in raw:
        raw["enabled"] = bool(node.get("enabled", True))
    return take._placeholders(take._scrubbed(raw, places), replaced, known)


def export_skill_tree(
    identity: Identity,
    *,
    tree: Tree | None = None,
    root_node: str | None = None,
    include_skills: bool = True,
    extra_skills: list[str] | tuple[str, ...] = (),
    include_all_soft: bool = False,
) -> dict[str, Any]:
    """Export a sanitized, portable Skill-Tree Bundle (`harness.skill_tree.v1`).

    - If `root_node` is provided, exports `root_node` and all of its non-hard descendants.
    - Otherwise exports all custom (non-seed, non-hard) nodes, or all soft nodes if
      `include_all_soft=True`.
    - Automatically discovers and bundles skills referenced by `do.skill` / `do.inject.skills`
      plus any `extra_skills`.
    - Refuses export with `ValueError` if any local secret/credential appears in the payload.
    """
    live_tree = tree or Tree(identity)
    all_nodes = list(live_tree.data.get("nodes", []))
    hard_excluded: list[str] = []

    if root_node:
        if live_tree.node(root_node) is None:
            raise ValueError(f"no node {root_node!r} in behavior tree")
        allowed = live_tree.subtree_names(root_node)
        selected_raw = []
        for node in all_nodes:
            if node["name"] not in allowed:
                continue
            if node.get("invariant") == "hard":
                hard_excluded.append(node["name"])
                continue
            selected_raw.append(node)
    else:
        selected_raw = []
        for node in all_nodes:
            if node.get("invariant") == "hard":
                hard_excluded.append(node["name"])
                continue
            if include_all_soft or node["name"] not in SEED_NODE_NAMES:
                selected_raw.append(node)

    places = take._places()
    known = take._known_groups(identity)
    replaced: dict[str, str] = {}
    exported_nodes = _topo_sort_nodes([
        _node_export_dict(node, places, replaced, known)
        for node in selected_raw
    ])

    referenced_skills = extract_skill_refs(exported_nodes)
    want_skills = list(referenced_skills) + [str(s).strip() for s in (extra_skills or ()) if str(s).strip()]
    exported_skills = _collect_skill_payload(identity, want_skills, places) if include_skills else []

    st = live_tree.git.status()
    bundle: dict[str, Any] = {
        "format": BUNDLE_FORMAT,
        "exported_at": round(time.time(), 3),
        "source": {
            "identity": identity.id,
            "name": identity.name,
            "branch": st.get("branch") or "main",
            "head": (st.get("head") or "")[:10],
            "root_node": root_node or None,
        },
        "nodes": exported_nodes,
        "skills": exported_skills,
        "scrubbed": {
            "groups_replaced": len(replaced),
            "hard_invariants_excluded": sorted(set(hard_excluded)),
        },
        "summary": {
            "node_count": len(exported_nodes),
            "skill_count": len(exported_skills),
            "referenced_skills": referenced_skills,
        },
    }

    # L4 Secret Gate: never let any credential leave in a shared skill-tree bundle.
    serialized = json.dumps(bundle, ensure_ascii=False).encode("utf-8")
    for secret in take._secrets(identity):
        if secret.encode("utf-8") in serialized:
            raise ValueError("skill-tree bundle holds a credential of this computer: remove it before sharing")

    return bundle


def validate_bundle(bundle: Any) -> dict[str, Any]:
    """Validate structure and path safety of a `harness.skill_tree.v1` bundle."""
    if not isinstance(bundle, dict):
        raise ValueError("skill-tree bundle must be a JSON object")
    fmt = bundle.get("format")
    if fmt != BUNDLE_FORMAT:
        raise ValueError(f"unsupported skill-tree bundle format {fmt!r} (expected {BUNDLE_FORMAT!r})")
    nodes = bundle.get("nodes")
    skills = bundle.get("skills", [])
    if not isinstance(nodes, list):
        raise ValueError("bundle 'nodes' must be a list")
    if not isinstance(skills, list):
        raise ValueError("bundle 'skills' must be a list")

    clean_nodes: list[dict[str, Any]] = []
    seen_nodes: set[str] = set()
    for raw in nodes:
        if not isinstance(raw, dict):
            raise ValueError("every node entry in bundle must be an object")
        name = str(raw.get("name") or "").strip()
        if not name or not _SAFE_NODE_NAME_RE.match(name):
            raise ValueError(f"invalid node name in bundle: {name!r}")
        if name in seen_nodes:
            raise ValueError(f"duplicate node {name!r} in bundle")
        seen_nodes.add(name)
        when = raw.get("when")
        if when is not None and not isinstance(when, dict):
            raise ValueError(f"node {name!r} has non-object 'when' condition")
        clean_nodes.append(deepcopy(raw))

    clean_skills: list[dict[str, Any]] = []
    seen_skills: set[str] = set()
    for raw in skills:
        if not isinstance(raw, dict):
            raise ValueError("every skill entry in bundle must be an object")
        name = _slug_skill(str(raw.get("name") or ""))
        if not name or not _SAFE_SKILL_NAME_RE.match(name):
            raise ValueError(f"invalid skill name in bundle: {raw.get('name')!r}")
        if name in seen_skills:
            raise ValueError(f"duplicate skill {name!r} in bundle")
        seen_skills.add(name)
        files = raw.get("files")
        if not isinstance(files, dict) or "SKILL.md" not in files:
            raise ValueError(f"skill {name!r} must include a SKILL.md file")
        clean_files: dict[str, str] = {}
        for rel, content in files.items():
            rel_str = str(rel or "").replace("\\", "/")
            if not rel_str or rel_str.startswith("/") or ".." in Path(rel_str).parts:
                raise ValueError(f"unsafe relative file path {rel!r} in skill {name!r}")
            if not isinstance(content, str):
                raise ValueError(f"skill {name!r} file {rel_str!r} must be text")
            clean_files[rel_str] = content
        clean_skills.append({
            "name": name,
            "description": str(raw.get("description") or ""),
            "files": clean_files,
            "has_program": "program.py" in clean_files,
            "has_test": "test.py" in clean_files,
        })

    return {
        "format": BUNDLE_FORMAT,
        "exported_at": bundle.get("exported_at"),
        "source": dict(bundle.get("source") or {}),
        "nodes": _topo_sort_nodes(clean_nodes),
        "skills": clean_skills,
        "scrubbed": dict(bundle.get("scrubbed") or {}),
    }


def _semantic_node_view(node: dict[str, Any]) -> dict[str, Any]:
    kind = str(node.get("kind") or ("leaf" if node.get("do") is not None else "selector"))
    out = {
        "parent": node.get("parent"),
        "kind": kind,
        "about": str(node.get("about") or node.get("name") or ""),
        "when": node.get("when") if node.get("when") is not None else {"always": True},
        "do": node.get("do"),
    }
    if kind == "parallel":
        out["policy"] = str(node.get("policy") or "collect")
    if node.get("decorator"):
        out["decorator"] = node.get("decorator")
    return out


def _diff_node_fields(ours: dict[str, Any], theirs: dict[str, Any]) -> list[str]:
    a = _semantic_node_view(ours)
    b = _semantic_node_view(theirs)
    keys = sorted(set(a) | set(b))
    return [k for k in keys if a.get(k) != b.get(k)]


def _existing_skill_files(identity: Identity, name: str) -> dict[str, str] | None:
    folder = identity.directory / "skills" / name
    if not folder.is_dir() or not (folder / "SKILL.md").is_file():
        return None
    out: dict[str, str] = {}
    for path in sorted(folder.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(folder).as_posix()
        if rel in ("origin.json",) or "__pycache__" in rel:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        # Compare proposed program under canonical "program.py" key if no active program exists
        key = "program.py" if rel == "program.proposed.py" and not (folder / "program.py").is_file() else rel
        out[key] = text
    return out


def _resolve_incoming_bundle(
    target_identity: Identity,
    target_tree: Tree,
    *,
    bundle: dict[str, Any] | None = None,
    share_id: str | None = None,
    source_identity: Identity | None = None,
    source_tree: Tree | None = None,
    source_branch: str | None = None,
    root_node: str | None = None,
    include_skills: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve one of (bundle, share_id, source_identity, source_branch) into a validated bundle + source meta."""
    if share_id:
        resolved = resolve_share_id(share_id, root=target_identity.root.parent)
        clean = validate_bundle(resolved["bundle"])
        src = clean.get("source") or {}
        meta = {
            "kind": "share_id",
            "share_id": resolved["share_id"],
            "provider": resolved["provider"],
            "url": resolved.get("url") or "",
            "label": f"{resolved['share_id']} ({src.get('name') or src.get('identity') or resolved['provider']})",
            **src,
        }
        return clean, meta

    if bundle is not None:
        clean = validate_bundle(bundle)
        src = clean.get("source") or {}
        meta = {
            "kind": "bundle",
            "label": src.get("name") or src.get("identity") or "External bundle",
            **src,
        }
        return clean, meta

    if source_identity is not None:
        exported = export_skill_tree(
            source_identity,
            tree=source_tree,
            root_node=root_node,
            include_skills=include_skills,
        )
        clean = validate_bundle(exported)
        meta = {
            "kind": "identity",
            "identity": source_identity.id,
            "label": source_identity.name or source_identity.id,
            "branch": exported["source"].get("branch", "main"),
            "root_node": root_node or None,
        }
        return clean, meta

    if source_branch:
        branch_nodes = load_nodes_from_git_ref(target_tree, source_branch)
        target_by_name = {n["name"]: n for n in target_tree.data.get("nodes", [])}
        diff_nodes: list[dict[str, Any]] = []
        for name, node in sorted(branch_nodes.items()):
            if node.get("invariant") == "hard":
                continue
            existing = target_by_name.get(name)
            if existing is None or _diff_node_fields(existing, node):
                diff_nodes.append(node)
        if root_node:
            # Restrict to subtree within source_branch
            children_map: dict[str | None, list[str]] = {}
            for n in branch_nodes.values():
                children_map.setdefault(n.get("parent"), []).append(n["name"])
            allowed: set[str] = set()
            stack = [root_node]
            while stack:
                cur = stack.pop()
                if cur in allowed or cur not in branch_nodes:
                    continue
                allowed.add(cur)
                stack.extend(children_map.get(cur, ()))
            diff_nodes = [n for n in branch_nodes.values() if n["name"] in allowed and n.get("invariant") != "hard"]
        clean = validate_bundle({
            "format": BUNDLE_FORMAT,
            "exported_at": round(time.time(), 3),
            "source": {
                "identity": target_identity.id,
                "name": target_identity.name,
                "branch": source_branch,
                "root_node": root_node or None,
            },
            "nodes": diff_nodes,
            "skills": [],
        })
        meta = {
            "kind": "branch",
            "identity": target_identity.id,
            "branch": source_branch,
            "label": f"branch:{source_branch}",
            "root_node": root_node or None,
        }
        return clean, meta

    raise ValueError("specify one merge source: share_id, bundle, source_identity, or source_branch")


def _build_preview_tree(
    target_tree: Tree,
    node_plans: list[dict[str, Any]],
    skill_renames: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Build a virtual merged tree hierarchy annotated with `merge_status` for graph visualization."""
    base_full = target_tree.full()["nodes"]

    def clone_existing(nodes: list[dict[str, Any]], by_name: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for n in nodes:
            item = {
                "name": n["name"],
                "about": n.get("about") or n["name"],
                **({"label": n["label"]} if n.get("label") else {}),
                "parent": n.get("parent"),
                "kind": n.get("kind") or "leaf",
                "invariant": n.get("invariant", "soft"),
                "enabled": n.get("enabled", True),
                "do": n.get("do"),
                "when": n.get("when"),
                "merge_status": "existing",
                "children": [],
            }
            by_name[item["name"]] = item
            item["children"] = clone_existing(n.get("children") or [], by_name)
            out.append(item)
        return out

    by_name: dict[str, dict[str, Any]] = {}
    roots = clone_existing(base_full, by_name)

    for plan in node_plans:
        name = plan["name"]
        status = plan["status"]
        strategy = plan["strategy"]
        final_name = plan["final_name"]
        incoming = plan["incoming"]

        if status == "protected":
            if name in by_name:
                by_name[name]["merge_status"] = "protected"
            continue
        if status == "same":
            if name in by_name:
                by_name[name]["merge_status"] = "same"
            continue
        if status == "conflict" and strategy in ("skip", "theirs"):
            if name in by_name:
                by_name[name]["merge_status"] = "conflict"
                by_name[name]["merge_strategy"] = strategy
                by_name[name]["diff_fields"] = plan["diff_fields"]
                if strategy == "theirs":
                    by_name[name]["do"] = _rewrite_skill_refs(incoming.get("do"), skill_renames or {})
            continue

        # status == "add" OR (status == "conflict" and strategy == "rename")
        parent_name = plan["resolved_parent"]
        parent_obj = by_name.get(parent_name) or by_name.get("awake_own") or by_name.get("dispatch") or (roots[0] if roots else None)
        virtual = {
            "name": final_name,
            "original_name": name,
            "about": incoming.get("about") or final_name,
            **({"label": node_display_label(incoming)} if node_display_label(incoming) else {}),
            "parent": parent_obj["name"] if parent_obj else None,
            "kind": incoming.get("kind") or ("leaf" if incoming.get("do") is not None else "selector"),
            "invariant": "soft",
            "enabled": incoming.get("enabled", True),
            "do": _rewrite_skill_refs(incoming.get("do"), skill_renames or {}),
            "when": incoming.get("when"),
            "merge_status": "rename" if status == "conflict" else "add",
            "merge_strategy": strategy,
            "children": [],
        }
        by_name[final_name] = virtual
        if parent_obj is not None:
            parent_obj["children"].append(virtual)
        else:
            roots.append(virtual)

    return roots


def preview_skill_tree_merge(
    target_identity: Identity,
    *,
    target_tree: Tree | None = None,
    bundle: dict[str, Any] | None = None,
    share_id: str | None = None,
    source_identity: Identity | None = None,
    source_tree: Tree | None = None,
    source_branch: str | None = None,
    root_node: str | None = None,
    include_skills: bool = True,
    default_strategy: str = "skip",
    node_strategies: dict[str, str] | None = None,
    skill_strategies: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compute a dry-run semantic diff & merge plan without mutating disk or Git."""
    strategy_default = str(default_strategy or "skip").strip().lower()
    if strategy_default not in VALID_STRATEGIES:
        raise ValueError(f"invalid default_strategy {default_strategy!r}: use skip, theirs, or rename")

    live_tree = target_tree or Tree(target_identity)
    clean_bundle, source_meta = _resolve_incoming_bundle(
        target_identity,
        live_tree,
        bundle=bundle,
        share_id=share_id,
        source_identity=source_identity,
        source_tree=source_tree,
        source_branch=source_branch,
        root_node=root_node,
        include_skills=include_skills,
    )

    node_strat_map = {str(k): str(v).lower() for k, v in (node_strategies or {}).items()}
    skill_strat_map = {str(k): str(v).lower() for k, v in (skill_strategies or {}).items()}

    existing_nodes = {n["name"]: n for n in live_tree.data.get("nodes", [])}
    reserved_node_names = set(existing_nodes)
    node_renames: dict[str, str] = {}
    node_plans: list[dict[str, Any]] = []

    fallback_parent = "awake_own" if "awake_own" in existing_nodes else ("dispatch" if "dispatch" in existing_nodes else "root")

    for raw in clean_bundle["nodes"]:
        name = str(raw["name"])
        existing = existing_nodes.get(name)
        chosen = node_strat_map.get(name, strategy_default)
        if chosen not in VALID_STRATEGIES:
            chosen = strategy_default

        raw_parent = raw.get("parent")
        resolved_parent = node_renames.get(raw_parent, raw_parent) if isinstance(raw_parent, str) else fallback_parent
        parent_fallback = False
        if not resolved_parent or (resolved_parent not in reserved_node_names and resolved_parent not in existing_nodes):
            resolved_parent = fallback_parent
            parent_fallback = True

        if existing is not None:
            if existing.get("invariant") == "hard":
                node_plans.append({
                    "name": name,
                    "final_name": name,
                    "status": "protected",
                    "strategy": "skip",
                    "diff_fields": _diff_node_fields(existing, raw),
                    "resolved_parent": existing.get("parent"),
                    "parent_fallback": False,
                    "ours": _semantic_node_view(existing),
                    "theirs": _semantic_node_view(raw),
                    "incoming": raw,
                    "reason": "hard invariant node cannot be overwritten",
                })
                continue
            diffs = _diff_node_fields(existing, raw)
            if not diffs:
                node_plans.append({
                    "name": name,
                    "final_name": name,
                    "status": "same",
                    "strategy": "skip",
                    "diff_fields": [],
                    "resolved_parent": existing.get("parent"),
                    "parent_fallback": False,
                    "ours": _semantic_node_view(existing),
                    "theirs": _semantic_node_view(raw),
                    "incoming": raw,
                })
                continue
            final_name = name
            if chosen == "rename":
                final_name = _unique_name(_slug_node(name), reserved_node_names)
                reserved_node_names.add(final_name)
                node_renames[name] = final_name
            node_plans.append({
                "name": name,
                "final_name": final_name,
                "status": "conflict",
                "strategy": chosen,
                "diff_fields": diffs,
                "resolved_parent": resolved_parent,
                "parent_fallback": parent_fallback,
                "ours": _semantic_node_view(existing),
                "theirs": _semantic_node_view(raw),
                "incoming": raw,
            })
        else:
            reserved_node_names.add(name)
            node_plans.append({
                "name": name,
                "final_name": name,
                "status": "add",
                "strategy": "add",
                "diff_fields": [],
                "resolved_parent": resolved_parent,
                "parent_fallback": parent_fallback,
                "ours": None,
                "theirs": _semantic_node_view(raw),
                "incoming": raw,
            })

    # Skill classification
    existing_skill_names = {
        p.name for p in (target_identity.directory / "skills").iterdir()
        if p.is_dir() and (p / "SKILL.md").is_file()
    } if (target_identity.directory / "skills").is_dir() else set()
    reserved_skills = set(existing_skill_names)
    skill_plans: list[dict[str, Any]] = []

    for sk in clean_bundle["skills"]:
        name = sk["name"]
        chosen = skill_strat_map.get(name, strategy_default)
        if chosen not in VALID_STRATEGIES:
            chosen = strategy_default
        ours_files = _existing_skill_files(target_identity, name)
        theirs_files = sk["files"]
        if ours_files is None:
            reserved_skills.add(name)
            skill_plans.append({
                "name": name,
                "final_name": name,
                "status": "add",
                "strategy": "add",
                "description": sk.get("description") or "",
                "has_program": sk.get("has_program", False),
                "has_test": sk.get("has_test", False),
                "changed_files": sorted(theirs_files),
                "diff": "",
                "files": theirs_files,
            })
            continue
        changed_files = sorted({
            rel for rel in (set(ours_files) | set(theirs_files))
            if ours_files.get(rel) != theirs_files.get(rel)
        })
        if not changed_files:
            skill_plans.append({
                "name": name,
                "final_name": name,
                "status": "same",
                "strategy": "skip",
                "description": sk.get("description") or "",
                "has_program": sk.get("has_program", False),
                "has_test": sk.get("has_test", False),
                "changed_files": [],
                "diff": "",
                "files": theirs_files,
            })
            continue
        diff_lines: list[str] = []
        for rel in changed_files[:3]:
            diff_lines.extend(difflib.unified_diff(
                (ours_files.get(rel) or "").splitlines(),
                (theirs_files.get(rel) or "").splitlines(),
                fromfile=f"ours/{name}/{rel}",
                tofile=f"theirs/{name}/{rel}",
                lineterm="",
                n=2,
            ))
        final_name = name
        if chosen == "rename":
            final_name = _unique_name(name, reserved_skills)
            reserved_skills.add(final_name)
        skill_plans.append({
            "name": name,
            "final_name": final_name,
            "status": "conflict",
            "strategy": chosen,
            "description": sk.get("description") or "",
            "has_program": sk.get("has_program", False),
            "has_test": sk.get("has_test", False),
            "changed_files": changed_files,
            "diff": "\n".join(diff_lines[:80]),
            "files": theirs_files,
        })

    summary = {
        "nodes_add": sum(1 for n in node_plans if n["status"] == "add"),
        "nodes_conflict": sum(1 for n in node_plans if n["status"] == "conflict"),
        "nodes_same": sum(1 for n in node_plans if n["status"] == "same"),
        "nodes_protected": sum(1 for n in node_plans if n["status"] == "protected"),
        "skills_add": sum(1 for s in skill_plans if s["status"] == "add"),
        "skills_conflict": sum(1 for s in skill_plans if s["status"] == "conflict"),
        "skills_same": sum(1 for s in skill_plans if s["status"] == "same"),
        "total_changes": (
            sum(1 for n in node_plans if n["status"] == "add" or (n["status"] == "conflict" and n["strategy"] in ("theirs", "rename")))
            + sum(1 for s in skill_plans if s["status"] == "add" or (s["status"] == "conflict" and s["strategy"] in ("theirs", "rename")))
        ),
    }

    skill_renames_preview = {
        sp["name"]: sp["final_name"]
        for sp in skill_plans
        if sp["status"] == "conflict" and sp["strategy"] == "rename" and sp["final_name"] != sp["name"]
    }
    preview_tree = _build_preview_tree(live_tree, node_plans, skill_renames_preview)

    # Strip full file bodies from preview response to keep payload lean
    public_nodes = [{k: v for k, v in p.items() if k != "incoming"} for p in node_plans]
    public_skills = [{k: v for k, v in p.items() if k != "files"} for p in skill_plans]

    return {
        "ok": True,
        "source": source_meta,
        "summary": summary,
        "nodes": public_nodes,
        "skills": public_skills,
        "preview_tree": preview_tree,
        "_plan_nodes": node_plans,
        "_plan_skills": skill_plans,
    }


def _write_merged_skill(
    target_identity: Identity,
    final_name: str,
    files: dict[str, str],
    source_label: str,
) -> None:
    """Install a merged skill into `<target>/skills/<final_name>` preserving L4 safety
    (incoming `program.py` lands as `program.proposed.py` until locally tested)."""
    target_dir = target_identity.directory / "skills" / final_name
    target_dir.mkdir(parents=True, exist_ok=True)
    waits = False
    for rel, content in sorted(files.items()):
        dest_rel = rel
        if rel == "program.py":
            dest_rel = "program.proposed.py"
            waits = True
        dest = (target_dir / dest_rel).resolve()
        if target_dir.resolve() not in dest.parents and dest != target_dir.resolve():
            raise ValueError(f"unsafe path {rel!r} while writing skill {final_name!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8", newline="\n")
    # If overwriting an existing skill that had an active program.py, remove active program so proposed waits
    if waits and (target_dir / "program.py").is_file():
        (target_dir / "program.py").unlink(missing_ok=True)
    save(target_dir / "origin.json", {
        "source": "merged",
        "from": source_label,
        "time": time.time(),
        "evidence": "proposed",
        **({"waits": "its own test here (the-harness agent adopt --test)"} if waits else {}),
    })


def apply_skill_tree_merge(
    target_identity: Identity,
    *,
    target_tree: Tree | None = None,
    bundle: dict[str, Any] | None = None,
    share_id: str | None = None,
    source_identity: Identity | None = None,
    source_tree: Tree | None = None,
    source_branch: str | None = None,
    root_node: str | None = None,
    include_skills: bool = True,
    default_strategy: str = "skip",
    node_strategies: dict[str, str] | None = None,
    skill_strategies: dict[str, str] | None = None,
    enable_imported: bool = False,
) -> dict[str, Any]:
    """Atomically apply a skill-tree merge into `target_identity` and its Behavior Tree."""
    live_tree = target_tree or Tree(target_identity)
    plan = preview_skill_tree_merge(
        target_identity,
        target_tree=live_tree,
        bundle=bundle,
        share_id=share_id,
        source_identity=source_identity,
        source_tree=source_tree,
        source_branch=source_branch,
        root_node=root_node,
        include_skills=include_skills,
        default_strategy=default_strategy,
        node_strategies=node_strategies,
        skill_strategies=skill_strategies,
    )

    source_label = str(plan["source"].get("label") or plan["source"].get("identity") or "skill-tree")
    node_plans: list[dict[str, Any]] = plan["_plan_nodes"]
    skill_plans: list[dict[str, Any]] = plan["_plan_skills"]

    skills_added: list[str] = []
    skills_updated: list[str] = []
    skills_renamed: list[dict[str, str]] = []
    skills_skipped: list[str] = []
    skill_renames: dict[str, str] = {}

    for sp in skill_plans:
        status = sp["status"]
        strategy = sp["strategy"]
        name = sp["name"]
        final_name = sp["final_name"]
        if status == "same" or (status == "conflict" and strategy == "skip"):
            skills_skipped.append(name)
            continue
        _write_merged_skill(target_identity, final_name, sp["files"], source_label)
        if status == "add":
            skills_added.append(final_name)
        elif strategy == "rename":
            skill_renames[name] = final_name
            skills_renamed.append({"from": name, "to": final_name})
        else:
            skills_updated.append(final_name)

    nodes_added: list[str] = []
    nodes_updated: list[str] = []
    nodes_renamed: list[dict[str, str]] = []
    nodes_skipped: list[str] = []

    commit_msg = f"merge skill-tree from {source_label}"
    with live_tree.batch(commit_msg, author="owner"):
        for np in node_plans:
            status = np["status"]
            strategy = np["strategy"]
            name = np["name"]
            final_name = np["final_name"]
            inc = np["incoming"]
            if status in ("same", "protected") or (status == "conflict" and strategy == "skip"):
                nodes_skipped.append(name)
                continue

            parent_ref = np["resolved_parent"]
            do_val = _rewrite_skill_refs(inc.get("do"), skill_renames)
            when_val = deepcopy(inc.get("when")) if inc.get("when") is not None else {"always": True}
            kind = inc.get("kind") or ("leaf" if do_val is not None else "selector")
            about = str(inc.get("about") or final_name)
            origin = {"merged_from": source_label, "original_name": name}

            if status == "add" or (status == "conflict" and strategy == "rename"):
                live_tree.add(
                    final_name,
                    when_val,
                    do_val,
                    parent=parent_ref,
                    order=inc.get("order"),
                    about=about,
                    kind=kind,
                    policy=inc.get("policy"),
                    decorator=inc.get("decorator"),
                    authority="owner",
                    evidence="proposed",
                    origin=origin,
                )
                if not enable_imported:
                    live_tree.enable(final_name, False, authority="owner")
                if status == "add":
                    nodes_added.append(final_name)
                else:
                    nodes_renamed.append({"from": name, "to": final_name})
            elif status == "conflict" and strategy == "theirs":
                live_tree.edit(
                    name,
                    about=about,
                    when=when_val,
                    do=do_val,
                    kind=kind,
                    policy=inc.get("policy"),
                    decorator=inc.get("decorator"),
                    authority="owner",
                )
                cur_node = live_tree.node(name)
                if cur_node is not None and parent_ref and cur_node.get("parent") != parent_ref:
                    live_tree.move(name, parent=parent_ref, authority="owner")
                nodes_updated.append(name)

    full_tree = live_tree.full()
    return {
        "ok": True,
        "source": plan["source"],
        "applied": {
            "nodes_added": nodes_added,
            "nodes_updated": nodes_updated,
            "nodes_renamed": nodes_renamed,
            "nodes_skipped": nodes_skipped,
            "skills_added": skills_added,
            "skills_updated": skills_updated,
            "skills_renamed": skills_renamed,
            "skills_skipped": skills_skipped,
        },
        "head": (full_tree.get("git") or {}).get("head", ""),
        "branch": (full_tree.get("git") or {}).get("branch", ""),
        "tree": full_tree,
    }


# ── Share ID Registry (bare IDs, st:<id>, gist:<gist_id>, gh:<owner>/<repo>[@ref][#<path>]) ──

DEFAULT_UPSTREAM_REGISTRY = "EvolvingLMMs-Lab/the-harness-skill-trees"
_BARE_ID_RE = re.compile(r"^([a-z0-9][a-z0-9_-]{1,79})$")
_ST_ID_RE = re.compile(r"^st:([a-z0-9][a-z0-9_-]{1,79})$")
_GIST_ID_RE = re.compile(r"^(?:gist:|https://gist\.github\.com/(?:[^/]+/)?)([a-fA-F0-9]{8,64})(?:/.*)?$")
_GH_ID_RE = re.compile(
    r"^(?:gh:|github:|https://github\.com/)([A-Za-z0-9-]+)/([A-Za-z0-9._-]+?)(?:\.git)?(?:@([A-Za-z0-9._/-]+))?(?:#([^#\s]+))?$"
)


def upstream_registry_repo() -> str:
    return str(os.environ.get("HARNESS_SKILL_TREE_REGISTRY") or DEFAULT_UPSTREAM_REGISTRY).strip()


def snapshot_tree_at_ref(tree: Tree, ref: str) -> dict[str, Any]:
    """Build a nested tree payload for any historical Git commit/branch without touching HEAD."""
    raw_nodes = load_nodes_from_git_ref(tree, ref)
    children_map: dict[str | None, list[dict[str, Any]]] = {}
    for n in raw_nodes.values():
        children_map.setdefault(n.get("parent"), []).append(n)
    for kids in children_map.values():
        kids.sort(key=lambda item: (float(item.get("order") if item.get("order") is not None else 100.0), str(item["name"])))

    def build(parent: str | None) -> list[dict[str, Any]]:
        out = []
        for n in children_map.get(parent, ()):
            kids = build(n["name"])
            lbl = node_display_label(n)
            out.append({
                "name": n["name"],
                "about": n.get("about") or n["name"],
                **({"label": lbl} if lbl else {}),
                "parent": n.get("parent"),
                "order": n.get("order"),
                "kind": n.get("kind") or ("selector" if kids or n.get("do") is None else "leaf"),
                "invariant": n.get("invariant", "soft"),
                "core": n.get("invariant") == "hard",
                "enabled": n.get("enabled", True),
                "when": n.get("when"),
                "do": n.get("do"),
                "origin": n.get("origin"),
                "children": kids,
            })
        return out

    return {"ok": True, "ref": ref, "nodes": build(None), "count": len(raw_nodes)}


def registry_dir(root: Path | None = None) -> Path:
    base = Path(root) if root is not None else Path(harness_data())
    path = base / "skill-tree-registry"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _http_get_json(url: str, *, headers: dict[str, str] | None = None, timeout: float = 15.0) -> Any:
    req = Request(url, headers={"User-Agent": "the-harness-skill-tree", **(headers or {})})
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2_000_000)
    except URLError as err:
        raise ValueError(f"failed to fetch {url}: {err}") from None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError as err:
        raise ValueError(f"invalid JSON from {url}: {err}") from None


def publish_skill_tree_id(
    identity: Identity,
    *,
    tree: Tree | None = None,
    root_node: str | None = None,
    include_skills: bool = True,
    extra_skills: list[str] | tuple[str, ...] = (),
    target: str = "local",
    slug: str | None = None,
    public: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    """Export a sanitized skill-tree bundle and publish it under a Share ID.

    Supported targets:
      - `local` (default): content-addressed `<slug>-<sha6>` in `<harness_data>/skill-tree-registry/`
      - `gist`: publishes via GitHub Gist (`gh gist create` or `GITHUB_TOKEN` Gist API) -> `gist:<id>`
    """
    bundle = export_skill_tree(
        identity,
        tree=tree,
        root_node=root_node,
        include_skills=include_skills,
        extra_skills=extra_skills,
    )
    payload_bytes = (json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    digest = hashlib.sha256(payload_bytes).hexdigest()[:6]
    base_slug = re.sub(r"[^a-z0-9-]+", "-", str(slug or root_node or identity.id).lower()).strip("-")[:36] or "tree"
    clean_target = str(target or "local").strip().lower()

    if clean_target == "gist":
        filename = f"{base_slug}.skilltree.json"
        desc = f"The Harness Skill Tree: {identity.name} ({bundle['summary']['node_count']} nodes, {bundle['summary']['skill_count']} skills)"
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
        if token:
            body = json.dumps({
                "description": desc,
                "public": bool(public),
                "files": {filename: {"content": payload_bytes.decode("utf-8")}},
            }).encode("utf-8")
            req = Request(
                "https://api.github.com/gists",
                data=body,
                method="POST",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "Content-Type": "application/json",
                    "User-Agent": "the-harness-skill-tree",
                },
            )
            try:
                with urlopen(req, timeout=20) as resp:
                    created = json.loads(resp.read(1_000_000).decode("utf-8"))
            except URLError as err:
                raise ValueError(f"GitHub Gist publish failed: {err}") from None
            gist_id = str(created.get("id") or "").strip()
            if not gist_id:
                raise ValueError("GitHub Gist API returned no gist id")
            return {
                "ok": True,
                "share_id": f"gist:{gist_id}",
                "provider": "gist",
                "url": str(created.get("html_url") or f"https://gist.github.com/{gist_id}"),
                "summary": bundle["summary"],
                "bundle": bundle,
            }
        gh_bin = shutil.which("gh")
        if not gh_bin:
            raise ValueError("publishing to GitHub Gist requires `gh` CLI (logged in) or GITHUB_TOKEN")
        import tempfile
        with tempfile.TemporaryDirectory(prefix="harness-gist-") as tmp:
            fpath = Path(tmp) / filename
            fpath.write_bytes(payload_bytes)
            cmd = [gh_bin, "gist", "create", str(fpath), "--desc", desc]
            if public:
                cmd.append("--public")
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False, **hidden_window_kwargs())
            if res.returncode != 0:
                raise ValueError((res.stderr or res.stdout or "gh gist create failed").strip())
            url = res.stdout.strip().splitlines()[-1].strip()
            m = _GIST_ID_RE.match(url)
            gist_id = m.group(1) if m else url.rsplit("/", 1)[-1]
            return {
                "ok": True,
                "share_id": f"gist:{gist_id}",
                "provider": "gist",
                "url": url,
                "summary": bundle["summary"],
                "bundle": bundle,
            }

    if clean_target != "local":
        raise ValueError(f"unsupported publish target {target!r}: use 'local' or 'gist'")

    reg_root = registry_dir(root if root is not None else identity.root.parent)
    short_id = f"{base_slug}-{digest}"
    share_id = short_id
    record = {
        "share_id": share_id,
        "provider": "upstream-registry",
        "registry": upstream_registry_repo(),
        "title": f"{identity.name} · {root_node or 'custom skill tree'}",
        "author": identity.name or identity.id,
        "created_at": round(time.time(), 3),
        "summary": bundle["summary"],
        "bundle": bundle,
    }
    atomic_write(reg_root / f"{short_id}.json", json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    return {
        "ok": True,
        "share_id": share_id,
        "provider": "upstream-registry",
        "registry": record["registry"],
        "url": "",
        "title": record["title"],
        "summary": bundle["summary"],
        "bundle": bundle,
    }


def list_published_share_ids(root: Path | None = None) -> list[dict[str, Any]]:
    """List Skill-Tree Share IDs registered in the local registry (newest first)."""
    reg_root = registry_dir(root)
    rows: list[dict[str, Any]] = []
    for path in sorted(reg_root.glob("*.json")):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or not rec.get("share_id"):
            continue
        rows.append({
            "share_id": rec["share_id"],
            "provider": rec.get("provider", "local"),
            "title": rec.get("title") or rec["share_id"],
            "author": rec.get("author") or "",
            "created_at": rec.get("created_at") or 0,
            "summary": rec.get("summary") or {},
        })
    rows.sort(key=lambda r: float(r.get("created_at") or 0), reverse=True)
    return rows


def resolve_share_id(share_id: str, *, root: Path | None = None) -> dict[str, Any]:
    """Resolve a Share ID seamlessly across local cache, upstream registry, GitHub Gist, or GitHub repo.

    Users can paste a bare Share ID (e.g. `research-ops-500d81`), `st:<id>`, `gist:<id>`,
    or `gh:<owner>/<repo>[@ref][#<path>]` without needing to pick a backend.
    """
    raw = str(share_id or "").strip()
    if not raw:
        raise ValueError("share_id must be non-empty (e.g. research-ops-500d81)")

    m_st = _ST_ID_RE.match(raw)
    m_bare = _BARE_ID_RE.match(raw)
    if m_st or m_bare:
        short_id = m_st.group(1) if m_st else m_bare.group(1)
        reg_root = registry_dir(root)
        target = (reg_root / f"{short_id}.json").resolve()
        if reg_root.resolve() in target.parents and target.is_file():
            rec = json.loads(target.read_text(encoding="utf-8"))
            clean = validate_bundle(rec.get("bundle") if isinstance(rec, dict) and "bundle" in rec else rec)
            return {
                "ok": True,
                "share_id": rec.get("share_id") if isinstance(rec, dict) and rec.get("share_id") else short_id,
                "provider": rec.get("provider", "upstream-registry") if isinstance(rec, dict) else "upstream-registry",
                "title": rec.get("title") if isinstance(rec, dict) else short_id,
                "url": "",
                "bundle": clean,
            }
        # Transparently query upstream community registry repo when not in local cache
        repo_slug = upstream_registry_repo()
        if "/" in repo_slug and not os.environ.get("HARNESS_OFFLINE_REGISTRY"):
            raw_url = f"https://raw.githubusercontent.com/{repo_slug}/main/trees/{short_id}.skilltree.json"
            try:
                parsed = _http_get_json(raw_url, timeout=8.0)
                clean = validate_bundle(parsed)
                return {
                    "ok": True,
                    "share_id": short_id,
                    "provider": "upstream-registry",
                    "url": f"https://github.com/{repo_slug}/blob/main/trees/{short_id}.skilltree.json",
                    "bundle": clean,
                }
            except ValueError:
                pass
        raise ValueError(f"share id {raw!r} not found in local cache or upstream registry ({repo_slug})")

    m_gist = _GIST_ID_RE.match(raw)
    if m_gist:
        gist_id = m_gist.group(1)
        headers: dict[str, str] = {"Accept": "application/vnd.github+json"}
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
        if token:
            headers["Authorization"] = f"Bearer {token}"
        gist = _http_get_json(f"https://api.github.com/gists/{gist_id}", headers=headers)
        files = gist.get("files") if isinstance(gist, dict) else None
        if not isinstance(files, dict) or not files:
            raise ValueError(f"GitHub Gist {gist_id} contains no files")
        chosen = None
        for fname, fmeta in files.items():
            if fname.endswith(".skilltree.json") or fname.endswith(".json"):
                chosen = fmeta
                break
        if not isinstance(chosen, dict):
            raise ValueError(f"GitHub Gist {gist_id} has no .skilltree.json file")
        content = chosen.get("content")
        if chosen.get("truncated") and chosen.get("raw_url"):
            parsed = _http_get_json(str(chosen["raw_url"]))
        else:
            parsed = json.loads(str(content or ""))
        clean = validate_bundle(parsed)
        return {
            "ok": True,
            "share_id": f"gist:{gist_id}",
            "provider": "gist",
            "url": str(gist.get("html_url") or f"https://gist.github.com/{gist_id}"),
            "bundle": clean,
        }

    m_gh = _GH_ID_RE.match(raw)
    if m_gh:
        owner, repo, ref, sub = m_gh.group(1), m_gh.group(2), m_gh.group(3) or "main", m_gh.group(4) or "skilltree.json"
        if ".." in Path(sub).parts or sub.startswith("/"):
            raise ValueError(f"unsafe bundle path {sub!r} in GitHub share id")
        rel_path = sub if sub.endswith(".json") else f"skill-trees/{sub}.skilltree.json"
        raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{rel_path}"
        parsed = _http_get_json(raw_url)
        clean = validate_bundle(parsed)
        return {
            "ok": True,
            "share_id": f"gh:{owner}/{repo}@{ref}#{rel_path}",
            "provider": "github",
            "url": f"https://github.com/{owner}/{repo}/blob/{ref}/{rel_path}",
            "bundle": clean,
        }

    raise ValueError(
        f"unrecognized share id {raw!r}: use st:<id>, gist:<gist_id>, or gh:<owner>/<repo>[@ref][#<path>]"
    )


# ── Lossless Local Subtree-to-Node Compression & Decompression ──


def _collect_subtree_nodes(tree: Tree, root_node: str) -> list[dict[str, Any]]:
    if tree.node(root_node) is None:
        raise ValueError(f"no node {root_node!r} in behavior tree")
    allowed = tree.subtree_names(root_node)
    nodes = [deepcopy(n) for n in tree.data.get("nodes", []) if n["name"] in allowed]
    return _topo_sort_nodes(nodes)


def _compose_compressed_when(subtree_nodes: list[dict[str, Any]], root_node: dict[str, Any]) -> dict[str, Any]:
    """Synthesize a clean trigger condition covering the active leaves of the compressed subtree."""
    root_when = root_node.get("when")
    leaf_whens: list[dict[str, Any]] = []
    seen_json: set[str] = set()
    for n in subtree_nodes:
        if n["name"] == root_node["name"]:
            continue
        if n.get("enabled") is False:
            continue
        if n.get("do") is None:
            continue
        w = n.get("when")
        if isinstance(w, dict) and w != {"always": True}:
            sig = json.dumps(w, sort_keys=True)
            if sig not in seen_json:
                seen_json.add(sig)
                leaf_whens.append(deepcopy(w))
    if not leaf_whens:
        return deepcopy(root_when) if isinstance(root_when, dict) else {"always": True}
    if len(leaf_whens) == 1:
        return leaf_whens[0]
    return {"any": leaf_whens}


def _synthesize_compressed_skill_md(
    skill_name: str,
    root_node: dict[str, Any],
    subtree_nodes: list[dict[str, Any]],
    ref_skills: list[str],
) -> str:
    """Build a crisp, auditable SKILL.md describing the compressed local subtree dispatch table."""
    desc = f"Compressed subtree skill from `{root_node['name']}` ({len(subtree_nodes)} nodes -> 1 node)."
    lines = [
        "---",
        f"name: {skill_name}",
        f"description: {desc}",
        "---",
        "",
        f"# {skill_name}",
        "",
        f"Compressed from Behavior Tree subtree `{root_node['name']}` ({root_node.get('about') or root_node['name']}).",
        "",
        "## Sub-rules folded into this node",
    ]
    for n in subtree_nodes:
        if n["name"] == root_node["name"]:
            continue
        when_s = json.dumps(n.get("when"), ensure_ascii=False, sort_keys=True)
        do_s = json.dumps(n.get("do"), ensure_ascii=False, sort_keys=True)
        lines.append(f"- **{n['name']}** ({n.get('about') or n['name']}): when `{when_s}` -> `{do_s}`")
    if ref_skills:
        lines.extend(["", "## Delegated sub-skills", *[f"- `{s}`" for s in ref_skills]])
    lines.append("")
    return "\n".join(lines)


def list_compression_candidates(identity: Identity, *, tree: Tree | None = None) -> dict[str, Any]:
    """Identify local soft subtrees eligible for Subtree->1-Node compression, already-compressed
    nodes eligible for lossless decompression, and read-only topology audit hints."""
    live_tree = tree or Tree(identity)
    nodes_by_name = {n["name"]: n for n in live_tree.data.get("nodes", [])}
    children_map: dict[str | None, list[dict[str, Any]]] = {}
    for n in live_tree.data.get("nodes", []):
        children_map.setdefault(n.get("parent"), []).append(n)

    candidates: list[dict[str, Any]] = []
    compressed_nodes: list[dict[str, Any]] = []

    for name, node in sorted(nodes_by_name.items()):
        origin = node.get("origin") if isinstance(node.get("origin"), dict) else {}
        if isinstance(origin.get("compressed_subtree"), list) and origin["compressed_subtree"]:
            snap = origin["compressed_subtree"]
            compressed_nodes.append({
                "name": name,
                "about": node.get("about") or name,
                "parent": node.get("parent"),
                "original_count": len(snap),
                "skill": (node.get("do") or {}).get("skill") if isinstance(node.get("do"), dict) else None,
                "original_nodes": [s.get("name") for s in snap if isinstance(s, dict)],
                "can_decompress": True,
            })
            continue

        if node.get("invariant") == "hard" or name in SEED_NODE_NAMES:
            continue
        kids = children_map.get(name, [])
        if not kids:
            continue
        subtree = _collect_subtree_nodes(live_tree, name)
        if any(n.get("invariant") == "hard" for n in subtree):
            continue
        ref_skills = extract_skill_refs(subtree)
        leaf_count = sum(1 for n in subtree if n.get("do") is not None)
        candidates.append({
            "root_node": name,
            "about": node.get("about") or name,
            "parent": node.get("parent"),
            "total_nodes": len(subtree),
            "descendant_count": len(subtree) - 1,
            "leaf_count": leaf_count,
            "nodes_saved": len(subtree) - 1,
            "referenced_skills": ref_skills,
            "node_names": [n["name"] for n in subtree],
            "suggested_skill": _slug_skill(f"{name}_bundle"),
        })

    candidates.sort(key=lambda c: (-c["nodes_saved"], c["root_node"]))
    audit = live_tree.topology_audit() if hasattr(live_tree, "topology_audit") else {}
    return {
        "ok": True,
        "candidates": candidates,
        "compressed": compressed_nodes,
        "audit": {
            "lift_candidates": audit.get("lift_candidates") or [],
            "shadowed_siblings": audit.get("shadowed_siblings") or [],
        },
    }


def preview_compress_subtree(
    identity: Identity,
    *,
    tree: Tree | None = None,
    root_node: str,
    new_name: str | None = None,
    skill_name: str | None = None,
) -> dict[str, Any]:
    """Dry-run preview of compressing a local soft subtree into a single compact node."""
    live_tree = tree or Tree(identity)
    subtree = _collect_subtree_nodes(live_tree, root_node)
    if len(subtree) < 2:
        raise ValueError(f"subtree {root_node!r} must have at least 1 child node to compress")
    if any(n.get("invariant") == "hard" for n in subtree):
        raise ValueError(f"subtree {root_node!r} contains hard-invariant nodes and cannot be compressed")

    root_obj = next(n for n in subtree if n["name"] == root_node)
    final_node_name = _slug_node(new_name or root_node)
    if final_node_name != root_node and live_tree.node(final_node_name) is not None:
        raise ValueError(f"node {final_node_name!r} already exists")

    ref_skills = extract_skill_refs(subtree)
    final_skill_name = _slug_skill(skill_name or f"{final_node_name}_bundle")
    composed_when = _compose_compressed_when(subtree, root_obj)
    skill_md = _synthesize_compressed_skill_md(final_skill_name, root_obj, subtree, ref_skills)
    compressed_about = f"[Compressed {len(subtree)}→1] {root_obj.get('about') or root_node}"

    # Build virtual preview tree replacing `root_node` subtree with single compressed node
    base_full = live_tree.full()["nodes"]

    def rewrite(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for item in items:
            if item["name"] == root_node:
                out.append({
                    "name": final_node_name,
                    "about": compressed_about,
                    "parent": item.get("parent"),
                    "kind": "leaf",
                    "invariant": "soft",
                    "enabled": item.get("enabled", True),
                    "when": composed_when,
                    "do": {"skill": final_skill_name},
                    "merge_status": "compress",
                    "compressed_count": len(subtree),
                    "children": [],
                })
            else:
                out.append({**item, "merge_status": "existing", "children": rewrite(item.get("children") or [])})
        return out

    return {
        "ok": True,
        "root_node": root_node,
        "final_name": final_node_name,
        "parent": root_obj.get("parent"),
        "skill_name": final_skill_name,
        "about": compressed_about,
        "before_count": len(subtree),
        "after_count": 1,
        "nodes_saved": len(subtree) - 1,
        "folded_nodes": [n["name"] for n in subtree],
        "referenced_skills": ref_skills,
        "composed_when": composed_when,
        "skill_md": skill_md,
        "preview_tree": rewrite(base_full),
        "_subtree": subtree,
        "_root_obj": root_obj,
    }


def compress_subtree(
    identity: Identity,
    *,
    tree: Tree | None = None,
    root_node: str,
    new_name: str | None = None,
    skill_name: str | None = None,
) -> dict[str, Any]:
    """Atomically compress a local soft subtree (`N` nodes) into 1 compact node + composite skill,
    recording a lossless `compressed_subtree` snapshot for one-click decompression."""
    live_tree = tree or Tree(identity)
    plan = preview_compress_subtree(
        identity,
        tree=live_tree,
        root_node=root_node,
        new_name=new_name,
        skill_name=skill_name,
    )
    subtree: list[dict[str, Any]] = plan["_subtree"]
    root_obj: dict[str, Any] = plan["_root_obj"]
    final_name: str = plan["final_name"]
    final_skill: str = plan["skill_name"]

    # Write synthesized composite skill
    sk_dir = identity.directory / "skills" / final_skill
    sk_dir.mkdir(parents=True, exist_ok=True)
    atomic_write(sk_dir / "SKILL.md", plan["skill_md"])
    save(sk_dir / "origin.json", {
        "source": "compressed",
        "from_subtree": root_node,
        "folded_nodes": plan["folded_nodes"],
        "referenced_skills": plan["referenced_skills"],
        "time": time.time(),
        "evidence": "own_test",
    })

    # Lossless snapshot of original subtree nodes
    snapshot = [
        {
            k: deepcopy(n.get(k))
            for k in ("name", "parent", "order", "kind", "policy", "decorator", "about", "when", "do", "enabled")
            if k in n and n.get(k) is not None
        }
        for n in subtree
    ]
    origin = {
        "compressed_from": root_node,
        "compressed_count": len(subtree),
        "compressed_skill": final_skill,
        "compressed_subtree": snapshot,
    }

    commit_msg = f"compress subtree {root_node} ({len(subtree)} -> 1 node: {final_name})"
    with live_tree.batch(commit_msg, author="owner"):
        # Remove entire old subtree (Tree.remove removes root + descendants atomically)
        live_tree.remove(root_node, authority="owner")
        live_tree.add(
            final_name,
            plan["composed_when"],
            {"skill": final_skill},
            parent=root_obj.get("parent"),
            order=root_obj.get("order"),
            about=plan["about"],
            kind="leaf",
            authority="owner",
            evidence="own_test",
            origin=origin,
        )
        if root_obj.get("enabled") is False:
            live_tree.enable(final_name, False, authority="owner")

    full_tree = live_tree.full()
    return {
        "ok": True,
        "compressed": {
            "from_root": root_node,
            "node": final_name,
            "skill": final_skill,
            "before_count": len(subtree),
            "after_count": 1,
            "nodes_saved": len(subtree) - 1,
        },
        "head": (full_tree.get("git") or {}).get("head", ""),
        "tree": full_tree,
    }


def decompress_node(
    identity: Identity,
    *,
    tree: Tree | None = None,
    node_name: str,
) -> dict[str, Any]:
    """Losslessly expand a previously compressed node back into its original subtree."""
    live_tree = tree or Tree(identity)
    node = live_tree.node(node_name)
    if node is None:
        raise ValueError(f"no node {node_name!r} in behavior tree")
    origin = node.get("origin") if isinstance(node.get("origin"), dict) else {}
    snapshot = origin.get("compressed_subtree")
    if not isinstance(snapshot, list) or not snapshot:
        raise ValueError(f"node {node_name!r} is not a compressed subtree node")

    ordered = _topo_sort_nodes([dict(n) for n in snapshot if isinstance(n, dict) and n.get("name")])
    restored: list[str] = []
    commit_msg = f"decompress node {node_name} (1 -> {len(ordered)} nodes)"
    with live_tree.batch(commit_msg, author="owner"):
        live_tree.remove(node_name, authority="owner")
        for item in ordered:
            live_tree.add(
                str(item["name"]),
                item.get("when") if isinstance(item.get("when"), dict) else {"always": True},
                item.get("do"),
                parent=item.get("parent"),
                order=item.get("order"),
                about=str(item.get("about") or item["name"]),
                kind=item.get("kind"),
                policy=item.get("policy"),
                decorator=item.get("decorator"),
                authority="owner",
                evidence="own_test",
            )
            if item.get("enabled") is False:
                live_tree.enable(str(item["name"]), False, authority="owner")
            restored.append(str(item["name"]))

    full_tree = live_tree.full()
    return {
        "ok": True,
        "decompressed": {
            "from_node": node_name,
            "restored_nodes": restored,
            "count": len(restored),
        },
        "head": (full_tree.get("git") or {}).get("head", ""),
        "tree": full_tree,
    }
