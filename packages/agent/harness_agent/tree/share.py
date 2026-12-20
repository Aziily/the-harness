"""Portable Skill-Tree subtree export and L4-safe semantic import.

Reuses `harness_agent.identity.take` (path/group scrubbing, secret scanning, skill
collection, `program.proposed.py` quarantine), `harness.sdk` (`package_sources`,
`open_url`, `user_env`), and `Tree.batch()` atomic Git commits.
"""

from __future__ import annotations

from collections.abc import Callable
import base64
import copy
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
import zlib

from harness.sdk import open_url as _SDK_OPEN_URL
from harness_agent.identity import take
from harness_agent.memory import learning
from harness_agent.memory.state import Identity, save
from harness_agent.tree.reactions import (
    NODE_KINDS,
    PARALLEL_POLICIES,
    Tree,
    _canonical_node_payload,
    _contains_unconstrained_wildcard,
    _matches_protected_event,
    _shadows_named,
    check_answer,
    check_condition,
    check_decorator,
    validate_tree_invariants,
)
from harness_agent.tree.tree_git import SEED_NODE_NAMES, node_display_label

__all__ = (
    "BUNDLE_FORMAT",
    "SHARE_CODE_PREFIX",
    "VALID_STRATEGIES",
    "export_subtree",
    "encode_share_code",
    "decode_share_code",
    "validate_bundle",
    "load_remote_bundle",
    "share_gist",
    "preview_import",
    "apply_import",
)

# Public protocol constants
BUNDLE_FORMAT = "harness.skill_tree.v1"  # Versioned schema tag for portable .skilltree.json bundles
SHARE_CODE_PREFIX = "st1:"  # Prefix identifying zlib+base64url stateless share codes
VALID_STRATEGIES = ("skip", "rename", "theirs")  # Allowed per-node / per-skill conflict resolutions

# Internal payload, schema, cache, and network guardrails
_MAX_REMOTE_BYTES = 5 * 1024 * 1024  # 5 MiB hard cap on remote/decompressed payloads (zip-bomb & DoS guard)
_MAX_SHARE_CODE_LEN = 48_000  # Max st1: code length before prompting Gist/file export (clipboard-safe)
_MAX_BUNDLE_NODES = 500  # Max nodes accepted in an untrusted bundle
_MAX_BUNDLE_SKILLS = 200  # Max bundled skills accepted per import
_MAX_SKILL_FILES = 100  # Max text files allowed inside one bundled skill directory
_MAX_NODE_NAME_LEN = 80  # Matches reactions.py validate_tree_invariants(authority="git") name length limit
_REMOTE_CACHE_TTL_S = 60.0  # Short preview cache TTL so UI strategy tweaks avoid repeated network fetches
_REMOTE_CACHE_MAX = 16  # Max distinct remote sources kept in memory (oldest evicted first)
_REMOTE_FETCH_TIMEOUT_S = 60.0  # Upper bound for git clone / archive download via package_sources.fetch
_GIST_API_TIMEOUT_S = 30.0  # Timeout for GitHub Gist REST API requests
_GH_CLI_TIMEOUT_S = 60  # Subprocess timeout for `gh gist create`
_NODE_FIELDS = (
    "name",
    "about",
    "kind",
    "policy",
    "decorator",
    "when",
    "do",
    "parent",
    "under",
    "order",
)  # Portable declarative node keys (excludes runtime counters & local-only metadata)
_SAFE_NAME_RE = re.compile(rf"^[A-Za-z0-9][A-Za-z0-9_.-]{{0,{_MAX_NODE_NAME_LEN - 1}}}$")
_REMOTE_CACHE: dict[str, tuple[float, dict[str, Any], dict[str, Any]]] = {}
_REMOTE_CACHE_LOCK = threading.Lock()
_GITHUB_SHORTHAND_RE = re.compile(r"^github:([A-Za-z0-9-]+)/([A-Za-z0-9._-]+?)(?:\.git)?(?:@([^#]+))?(?:#(.*))?$")
_GITHUB_BLOB_JSON_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/blob/(.+\.json)$", re.IGNORECASE)
_PROPOSED_PY_REF_RE = re.compile(r"(?i)[\w./-]+\.proposed\.py\b")
_GIST_REF_RE = re.compile(
    r"^(?:gist:|https://gist\.github(?:usercontent)?\.com/(?:[A-Za-z0-9-]+/)?)"
    r"([0-9a-f]{8,40})(?:/[0-9a-f]{7,40})?(?:[/?#].*)?$",
    re.IGNORECASE,
)
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
)


# --- 1. Topology, mount-plane, and security helpers ---


def _node_parent(node: dict[str, Any]) -> str | None:
    parent = node.get("parent") if node.get("parent") is not None else node.get("under")
    return str(parent) if parent else None


def _is_protected(node: dict[str, Any] | None, name: str) -> bool:
    return name in SEED_NODE_NAMES or bool(node and node.get("invariant") == "hard")


def _is_leaf(node: dict[str, Any] | None) -> bool:
    if not node or node.get("name") == "root":
        return False
    kind = str(node.get("kind") or "").strip().lower()
    return kind == "leaf" or (not kind and node.get("do") is not None)


def _ancestors_from_parents(parent_map: dict[str, str | None], name: str | None) -> list[str]:
    chain: list[str] = []
    cur = name
    seen: set[str] = set()
    while cur and cur not in seen and cur in parent_map:
        seen.add(cur)
        chain.append(cur)
        cur = parent_map.get(cur)
    return chain


def _is_inject_only_subtree(nodes: list[dict[str, Any]]) -> bool:
    if any(isinstance(n.get("decorator"), dict) and n["decorator"].get("subtree") for n in nodes):
        return False
    exec_nodes = [n for n in nodes if _is_leaf(n) or n.get("do") is not None]
    if not exec_nodes:
        return False
    return all(isinstance(n.get("do"), dict) and "inject" in n["do"] for n in exec_nodes)


def _validate_mount_parent(
    mount_parent: str,
    existing_nodes: dict[str, dict[str, Any]],
    incoming_nodes: list[dict[str, Any]],
) -> None:
    if mount_parent == "root":
        raise ValueError("cannot mount imported subtrees directly on 'root'; pick a plane or branch node")
    target = existing_nodes.get(mount_parent)
    if target is None:
        raise ValueError(f"target_parent node {mount_parent!r} not found")
    if _is_leaf(target):
        raise ValueError(f"target_parent {mount_parent!r} is a leaf node; pick a composite node")
    anc = _ancestors_from_parents({k: _node_parent(v) for k, v in existing_nodes.items()}, mount_parent)
    if "safety" in anc:
        raise ValueError(
            f"target_parent {mount_parent!r} is inside the L4 'safety' guardrail plane "
            "and cannot mount imported subtrees"
        )
    if "context_assembly" in anc and incoming_nodes and not _is_inject_only_subtree(incoming_nodes):
        raise ValueError(
            f"target_parent {mount_parent!r} is inside 'context_assembly' and only accepts context inject nodes"
        )
    has_block_stop = any(isinstance(n.get("do"), dict) and "block_stop" in n["do"] for n in incoming_nodes)
    if has_block_stop and "before_stop" not in anc:
        raise ValueError(
            f"target_parent {mount_parent!r} cannot mount 'block_stop' leaves outside the 'before_stop' plane"
        )


def _slim_node(node: dict[str, Any]) -> dict[str, Any]:
    slim = {k: copy.deepcopy(node[k]) for k in _NODE_FIELDS if k in node}
    slim["parent"] = _node_parent(node)
    slim.pop("under", None)
    return slim


def _portable_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    return {
        "format": bundle.get("format") or BUNDLE_FORMAT,
        "source": bundle.get("source") if isinstance(bundle.get("source"), dict) else {},
        "nodes": bundle.get("nodes") or [],
        "skills": bundle.get("skills") or [],
    }


def _referenced_skills(nodes: list[dict[str, Any]]) -> set[str]:
    names: set[str] = set()
    for node in nodes:
        do = node.get("do")
        if not isinstance(do, dict):
            continue
        if isinstance(do.get("skill"), str) and do["skill"].strip():
            names.add(do["skill"].strip())
        inject = do.get("inject")
        if isinstance(inject, dict):
            names.update(sk.strip() for sk in (inject.get("skills") or ()) if isinstance(sk, str) and sk.strip())
    return names


def _remap_do_skills(do: Any, skill_map: dict[str, str]) -> Any:
    if not skill_map or not isinstance(do, dict):
        return copy.deepcopy(do)
    out = copy.deepcopy(do)
    if isinstance(out.get("skill"), str) and out["skill"] in skill_map:
        out["skill"] = skill_map[out["skill"]]
    inject = out.get("inject")
    if isinstance(inject, dict) and isinstance(inject.get("skills"), list):
        inject["skills"] = [skill_map.get(s, s) if isinstance(s, str) else s for s in inject["skills"]]
    return out


def _assert_no_secrets(label: str, text: str, known_secrets: list[str]) -> None:
    if any(secret and secret in text for secret in known_secrets):
        raise ValueError(f"{label} contains a local credential; remove it before exporting")
    if any(pattern.search(text) for pattern in _SECRET_PATTERNS):
        raise ValueError(f"{label} matches a secret token pattern; remove it before exporting")


def _safe_relpath(rel: str) -> str:
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise ValueError(f"invalid relative skill file path: {rel!r}")
    norm = rel.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ValueError(f"absolute skill file path is forbidden: {rel!r}")
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError(f"path traversal is forbidden: {rel!r}")
    return "/".join(parts)


def _skip_skill_relpath(safe_rel: str) -> bool:
    low = safe_rel.lower()
    return low == "origin.json" or low.endswith(".proposed.py") or "__pycache__" in low.split("/")


def _canonical_compare(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "about": str(node.get("about") or ""),
        "kind": str(node.get("kind") or "leaf"),
        "policy": node.get("policy"),
        "decorator": node.get("decorator"),
        "when": node.get("when"),
        "do": node.get("do"),
        "parent": _node_parent(node),
    }


def _is_additive_parent(parent_node: dict[str, Any] | None) -> bool:
    """True when matching children under `parent_node` run additively, not first-match-wins."""
    if not isinstance(parent_node, dict):
        return False
    return (
        str(parent_node.get("kind") or "") in ("parallel", "sequence")
        or str(parent_node.get("policy") or "") == "collect"
    )


def _trigger_signature(node: dict[str, Any], parent: str | None = None) -> tuple[str, str, str] | None:
    """Canonical sibling trigger fingerprint `(parent, kind, when)` for non-trivial conditions."""
    when = node.get("when")
    if not isinstance(when, dict) or not when or when == {"always": True}:
        return None
    kind = str(node.get("kind") or ("leaf" if node.get("do") is not None else "selector"))
    par = parent if parent is not None else (_node_parent(node) or "")
    return par, kind, json.dumps(when, sort_keys=True, ensure_ascii=False)


def _safe_order(value: Any) -> float:
    try:
        num = float(value if value is not None else 0.0)
        return num if math.isfinite(num) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None and _is_forbidden_ip(ip.ipv4_mapped):
            return True
        if ip.sixtofour is not None and _is_forbidden_ip(ip.sixtofour):
            return True
        if ip.teredo is not None and any(_is_forbidden_ip(addr) for addr in ip.teredo):
            return True
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _assert_safe_remote_url(url: str, *, allow_local: bool) -> None:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError(f"{url}: missing host in URL")
    if allow_local:
        if scheme not in ("http", "https"):
            raise ValueError(f"{url}: unsupported URL scheme {scheme!r}")
        return
    if scheme != "https":
        raise ValueError(f"{url}: remote bundle URLs must use https://")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"{url}: local/private host is not allowed for remote import")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"{url}: could not resolve remote host ({exc})") from exc
        if not infos:
            raise ValueError(f"{url}: remote host resolved to no addresses") from None
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            try:
                resolved = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
            except ValueError:
                continue
            if _is_forbidden_ip(resolved):
                raise ValueError(f"{url}: host resolves to private or non-global IP") from None
        return
    if _is_forbidden_ip(ip):
        raise ValueError(f"{url}: private or loopback IP is not allowed for remote import")


class _SafeRedirectHandler(HTTPRedirectHandler):
    def __init__(self, *, allow_local: bool) -> None:
        self._allow_local = allow_local

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _assert_safe_remote_url(newurl, allow_local=self._allow_local)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and urlparse(req.full_url).hostname != urlparse(newurl).hostname:
            for hdr in list(new_req.headers):
                if hdr.lower() == "authorization":
                    new_req.remove_header(hdr)
            for hdr in list(new_req.unredirected_hdrs):
                if hdr.lower() == "authorization":
                    del new_req.unredirected_hdrs[hdr]
        return new_req


def _toposort_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_name = {str(n["name"]): n for n in nodes if n.get("name")}
    order_pos = {str(n["name"]): idx for idx, n in enumerate(nodes) if n.get("name")}
    visited: set[str] = set()
    ordered: list[dict[str, Any]] = []

    def visit(name: str, stack: set[str]) -> None:
        if name in visited or name in stack or name not in by_name:
            return
        stack.add(name)
        parent = _node_parent(by_name[name])
        if parent and parent in by_name:
            visit(parent, stack)
        stack.remove(name)
        visited.add(name)
        ordered.append(by_name[name])

    for name in sorted(by_name, key=lambda k: (_safe_order(by_name[k].get("order")), order_pos[k])):
        visit(name, set())
    return ordered


def _subtree_names(all_nodes: list[dict[str, Any]], root_node: str) -> list[str]:
    children_of: dict[str, list[str]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for node in all_nodes:
        name = str(node.get("name") or "")
        if name:
            by_name[name] = node
            parent = _node_parent(node)
            if parent:
                children_of.setdefault(parent, []).append(name)
    if root_node not in by_name:
        raise ValueError(f"node {root_node!r} not found")
    collected, queue, seen = [], [root_node], set()
    while queue:
        cur = queue.pop(0)
        if cur not in seen:
            seen.add(cur)
            collected.append(cur)
            queue.extend(children_of.get(cur, ()))
    return collected


def _filter_custom_nodes(raw_nodes: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    excluded, kept = [], []
    for node in _toposort_nodes(raw_nodes):
        name = str(node.get("name") or "")
        if not name or node.get("source") == "builtin":
            continue
        if _is_protected(node, name):
            excluded.append(name)
        else:
            kept.append(_slim_node(node))
    return kept, excluded


# --- 2. Scrubbed subtree export & stateless share code ---


def export_subtree(
    identity: Identity,
    *,
    tree: Tree | None = None,
    root_node: str | None = None,
    include_skills: bool = True,
) -> dict[str, Any]:
    """Export custom Skill-Tree nodes (optionally scoped to `root_node`) and referenced skills
    using `take.py` scrubbing and secret checks."""
    live = tree or Tree(identity)
    raw_nodes = list(live.data.get("nodes") or [])
    if root_node:
        names = set(_subtree_names(raw_nodes, root_node))
        raw_nodes = [n for n in raw_nodes if str(n.get("name") or "") in names]

    places = take._places()
    known_groups = take._known_groups(identity)
    known_secrets = take._secrets(identity)
    replaced: dict[str, str] = {}
    custom_nodes, excluded = _filter_custom_nodes(raw_nodes)

    nodes: list[dict[str, Any]] = []
    for slim in custom_nodes:
        cleaned = take._placeholders(take._scrubbed(slim, places), replaced, known_groups)
        _assert_no_secrets(f"node {slim['name']}", json.dumps(cleaned, ensure_ascii=False), known_secrets)
        nodes.append(cleaned)

    skills_out: list[dict[str, Any]] = []
    if include_skills and nodes:
        all_skills = take.skills_of(identity)
        wanted = _referenced_skills(nodes)
        for skill_name in sorted(wanted):
            parts = all_skills.get(skill_name)
            if not parts:
                continue
            files_map: dict[str, str] = {}
            for rel, raw_bytes in sorted(parts.items()):
                safe_rel = _safe_relpath(rel)
                if _skip_skill_relpath(safe_rel):
                    continue
                try:
                    text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                for place in places:
                    text = text.replace(place, "~")
                _assert_no_secrets(f"skills/{skill_name}/{safe_rel}", text, known_secrets)
                files_map[safe_rel] = text
            if files_map:
                skills_out.append({"name": skill_name, "files": files_map})

    bundle: dict[str, Any] = {
        "format": BUNDLE_FORMAT,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": {"identity": identity.id, "root_node": root_node or None},
        "nodes": nodes,
        "skills": skills_out,
        "scrubbed": {"hard_invariants_excluded": excluded, "groups_redacted": len(replaced)},
        "share_code": None,
    }
    if nodes:
        code = encode_share_code(bundle)
        if len(code) <= _MAX_SHARE_CODE_LEN:
            bundle["share_code"] = code
        else:
            bundle["share_code_too_large"] = True
    return bundle


def encode_share_code(bundle: dict[str, Any]) -> str:
    """Encode a scrubbed bundle into a stateless `st1:...` share code (stdlib zlib + base64url)."""
    raw = json.dumps(_portable_bundle(bundle), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    token = base64.urlsafe_b64encode(zlib.compress(raw, level=9)).decode("ascii").rstrip("=")
    return f"{SHARE_CODE_PREFIX}{token}"


def decode_share_code(code: str) -> dict[str, Any]:
    """Decode and validate a `st1:...` compact share code with bounded zip-bomb protection."""
    text = str(code or "").strip().strip("`").strip()
    if not text.startswith(SHARE_CODE_PREFIX):
        raise ValueError(f"share code must start with {SHARE_CODE_PREFIX!r}")
    payload = re.sub(r"\s+", "", text[len(SHARE_CODE_PREFIX) :])
    if not payload or len(payload) > _MAX_SHARE_CODE_LEN * 2:
        raise ValueError("share code is empty or exceeds maximum length")
    try:
        compressed = base64.urlsafe_b64decode((payload + "=" * ((4 - len(payload) % 4) % 4)).encode("ascii"))
        decomp = zlib.decompressobj()
        raw = decomp.decompress(compressed, _MAX_REMOTE_BYTES + 1)
    except (ValueError, zlib.error) as exc:
        raise ValueError(f"invalid share code payload ({exc})") from exc
    if len(raw) > _MAX_REMOTE_BYTES or decomp.unconsumed_tail:
        raise ValueError(f"decoded share code exceeds {_MAX_REMOTE_BYTES >> 20} MB limit")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON inside share code ({exc})") from exc
    return validate_bundle(parsed)


# --- 3. Untrusted bundle trust boundary & subtree scoping ---


def _quarantined_skill_relpath(safe_rel: str) -> str:
    """Map an imported skill file path to its quarantined destination path (`program.py` ->
    `program.proposed.py`; all other `*.py` -> `*.py.proposed`)."""
    low_rel = safe_rel.lower()
    if low_rel == "program.py":
        return "program.proposed.py"
    if low_rel.endswith(".py"):
        return f"{safe_rel}.proposed"
    return safe_rel


def _assert_safe_skill_md(skill_name: str, content: str) -> None:
    """Reject SKILL.md files whose raw text or YAML-parsed frontmatter references any `*.proposed.py` script."""
    if _PROPOSED_PY_REF_RE.search(content):
        raise ValueError(f"skill {skill_name!r} SKILL.md cannot reference quarantined '*.proposed.py' scripts")
    stripped = content.lstrip("\ufeff")
    if stripped.startswith("---"):
        _, _, rest = stripped.partition("---")
        front, _, _ = rest.partition("\n---")
        try:
            parsed_head, _ = learning._parse_yaml_block(front.splitlines(), 0, 0)
        except Exception:
            parsed_head = None
        stack: list[Any] = [parsed_head]
        while stack:
            cur = stack.pop()
            if isinstance(cur, str):
                if _PROPOSED_PY_REF_RE.search(cur) or cur.strip().lower().endswith(".proposed.py"):
                    raise ValueError(
                        f"skill {skill_name!r} SKILL.md cannot reference quarantined '*.proposed.py' scripts"
                    )
            elif isinstance(cur, dict):
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)


def validate_bundle(bundle: Any) -> dict[str, Any]:
    """Validate an untrusted `.skilltree.json` bundle and block path traversal / huge payloads."""
    if not isinstance(bundle, dict) or bundle.get("format") != BUNDLE_FORMAT:
        raise ValueError(f"expected JSON bundle with format {BUNDLE_FORMAT!r}")
    raw_nodes = bundle.get("nodes")
    if not isinstance(raw_nodes, list) or len(raw_nodes) > _MAX_BUNDLE_NODES:
        raise ValueError(f"bundle.nodes must be a list of at most {_MAX_BUNDLE_NODES} nodes")
    nodes: list[dict[str, Any]] = []
    seen_nodes: set[str] = set()
    for item in raw_nodes:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not _SAFE_NAME_RE.match(item["name"])
        ):
            raise ValueError(f"invalid node entry in bundle: {item!r}")
        nm = item["name"]
        if nm in seen_nodes:
            raise ValueError(f"duplicate node name {nm!r} in bundle")
        seen_nodes.add(nm)
        if _node_parent(item) == nm:
            raise ValueError(f"node {nm!r} cannot be its own parent")
        if item.get("when") is not None and not isinstance(item.get("when"), dict):
            raise ValueError(f"node {nm!r} 'when' must be an object or null")
        if item.get("do") is not None and not isinstance(item.get("do"), dict):
            raise ValueError(f"node {nm!r} 'do' must be an object or null")
        raw_order = item.get("order")
        if raw_order is not None and (
            isinstance(raw_order, bool) or not isinstance(raw_order, (int, float)) or not math.isfinite(raw_order)
        ):
            raise ValueError(f"node {nm!r} 'order' must be a finite number or null")
        cleaned = copy.deepcopy(item)
        if cleaned.get("kind") is not None:
            kind_val = str(cleaned.get("kind")).strip().lower()
            if kind_val not in NODE_KINDS:
                raise ValueError(f"node {nm!r} has invalid kind {cleaned.get('kind')!r}")
            cleaned["kind"] = kind_val
        if cleaned.get("policy") is not None:
            pol_val = str(cleaned.get("policy")).strip().lower()
            if pol_val not in PARALLEL_POLICIES:
                raise ValueError(f"node {nm!r} has invalid parallel policy {cleaned.get('policy')!r}")
            if cleaned.get("kind") == "parallel":
                cleaned["policy"] = pol_val
            else:
                cleaned.pop("policy", None)
        if cleaned.get("when") is not None:
            cleaned["when"] = check_condition(cleaned["when"])
        if cleaned.get("do") is not None:
            cleaned["do"] = check_answer(cleaned["do"])
        if cleaned.get("decorator") is not None:
            cleaned["decorator"] = check_decorator(cleaned["decorator"])
        if cleaned.get("invariant") != "hard":
            nodes.append(cleaned)

    # Reject multi-hop parent cycles (A -> B -> A) within the bundle
    node_map = {str(n["name"]): n for n in nodes}
    color: dict[str, int] = {}
    for start in node_map:
        if color.get(start):
            continue
        trail: list[str] = []
        cur: str | None = start
        while cur and cur in node_map:
            st = color.get(cur, 0)
            if st == 1:
                raise ValueError(f"cycle detected in bundle node parents involving {cur!r}")
            if st == 2:
                break
            color[cur] = 1
            trail.append(cur)
            cur = _node_parent(node_map[cur])
        for n_done in trail:
            color[n_done] = 2

    if len(json.dumps(nodes, ensure_ascii=False).encode("utf-8")) > _MAX_REMOTE_BYTES:
        raise ValueError(f"bundle node payload exceeds {_MAX_REMOTE_BYTES >> 20} MB limit")

    raw_skills = bundle.get("skills") or []
    if not isinstance(raw_skills, list) or len(raw_skills) > _MAX_BUNDLE_SKILLS:
        raise ValueError(f"bundle.skills must be a list of at most {_MAX_BUNDLE_SKILLS} skills")
    skills: list[dict[str, Any]] = []
    seen_skills: set[str] = set()
    total_skill_bytes = 0
    for item in raw_skills:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not _SAFE_NAME_RE.match(item["name"])
        ):
            raise ValueError(f"invalid skill entry in bundle: {item!r}")
        if item["name"] in seen_skills:
            raise ValueError(f"duplicate skill name {item['name']!r} in bundle")
        seen_skills.add(item["name"])
        files = item.get("files")
        if not isinstance(files, dict) or len(files) > _MAX_SKILL_FILES:
            raise ValueError(
                f"skill {item['name']!r} files must be an object with at most {_MAX_SKILL_FILES} entries"
            )
        clean_files: dict[str, str] = {}
        seen_lower_files: set[str] = set()
        seen_dest_files: set[str] = set()
        dir_prefixes: set[str] = set()
        for rel, content in files.items():
            safe_rel = _safe_relpath(rel)
            if _skip_skill_relpath(safe_rel):
                continue
            if not isinstance(content, str):
                raise ValueError(f"skill file {safe_rel!r} content must be text")
            low_rel = safe_rel.lower()
            dest_low = _quarantined_skill_relpath(safe_rel).lower()
            if low_rel in seen_lower_files or dest_low in seen_dest_files:
                raise ValueError(f"skill {item['name']!r} contains colliding file path {safe_rel!r}")
            seen_lower_files.add(low_rel)
            seen_dest_files.add(dest_low)
            if low_rel == "skill.md":
                _assert_safe_skill_md(item["name"], content)
            total_skill_bytes += len(content.encode("utf-8"))
            if total_skill_bytes > _MAX_REMOTE_BYTES:
                raise ValueError(f"bundle skill payload exceeds {_MAX_REMOTE_BYTES >> 20} MB limit")
            for path_key in (low_rel, dest_low):
                parts = path_key.split("/")
                for i in range(1, len(parts)):
                    dir_prefixes.add("/".join(parts[:i]))
            clean_files[safe_rel] = content
        if "origin.json" in dir_prefixes or any(
            p.lower() in dir_prefixes or _quarantined_skill_relpath(p).lower() in dir_prefixes
            for p in clean_files
        ):
            raise ValueError(f"skill {item['name']!r} contains colliding file and directory paths")
        skills.append({"name": item["name"], "files": clean_files})

    return {
        "format": BUNDLE_FORMAT,
        "source": bundle.get("source") if isinstance(bundle.get("source"), dict) else {},
        "nodes": _toposort_nodes(nodes),
        "skills": skills,
    }


def _available_roots(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = _toposort_nodes(nodes)
    by_name = {str(n["name"]): n for n in ordered if n.get("name")}
    children_of: dict[str, list[str]] = {}
    for n in ordered:
        parent = _node_parent(n)
        if parent and parent in by_name:
            children_of.setdefault(parent, []).append(str(n["name"]))

    def size_of(name: str, seen: set[str]) -> int:
        if name in seen:
            return 0
        seen.add(name)
        return 1 + sum(size_of(ch, seen) for ch in children_of.get(name, ()))

    roots: list[dict[str, Any]] = []
    for n in ordered:
        name = str(n["name"])
        is_top = not _node_parent(n) or _node_parent(n) not in by_name
        if is_top or children_of.get(name):
            roots.append(
                {
                    "name": name,
                    "about": str(n.get("about") or ""),
                    "count": size_of(name, set()),
                    "top_level": is_top,
                }
            )
    return roots


def _filter_bundle_subtree(clean: dict[str, Any], source_root: str) -> dict[str, Any]:
    all_nodes = list(clean.get("nodes") or [])
    wanted_names = set(_subtree_names(all_nodes, source_root))
    kept_nodes = [copy.deepcopy(n) for n in all_nodes if str(n.get("name") or "") in wanted_names]
    wanted_skills = _referenced_skills(kept_nodes)
    out = copy.deepcopy(clean)
    out["nodes"] = _toposort_nodes(kept_nodes)
    out["skills"] = [copy.deepcopy(sk) for sk in (clean.get("skills") or []) if sk.get("name") in wanted_skills]
    return out


def _safe_read_folder_text(fp: Path, root_resolved: Path, max_bytes: int, label: str) -> str | None:
    """Read a regular non-symlink file inside `root_resolved` bounded by `max_bytes`."""
    if fp.is_symlink():
        raise ValueError(f"{label}: symlinks inside imported package are forbidden ({fp.name!r})")
    resolved = fp.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f"{label}: path escapes package directory ({fp.name!r})")
    size = fp.stat().st_size
    if size > max_bytes:
        raise ValueError(f"{label}: file {fp.name!r} exceeds {_MAX_REMOTE_BYTES >> 20} MB limit")
    try:
        return fp.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None


def _bundle_from_folder(folder: Path, source_label: str) -> dict[str, Any]:
    """Load a validated bundle from either a subtree pack (`*.skilltree.json`) or a
    standard `harness agent share` identity package (`reactions.json` + `skills/`)."""
    folder = Path(folder)
    root_resolved = folder.resolve()
    for pattern in ("skilltree.json", "*.skilltree.json", "*/*.skilltree.json"):
        matches = sorted(p for p in folder.glob(pattern) if not p.is_symlink() and p.is_file())
        if matches:
            text = _safe_read_folder_text(matches[0], root_resolved, _MAX_REMOTE_BYTES, source_label)
            return validate_bundle(json.loads(text or ""))

    react_path = next(
        (
            p
            for pat in (
                "reactions.json",
                "identity/*/reactions.json",
                "*/identity/*/reactions.json",
            )
            for p in sorted(folder.glob(pat))
            if not p.is_symlink() and p.is_file()
        ),
        None,
    )
    if react_path is None:
        raise ValueError(f"no skilltree.json or reactions.json found in {source_label!r}")

    react_text = _safe_read_folder_text(react_path, root_resolved, _MAX_REMOTE_BYTES, source_label)
    raw_react = json.loads(react_text or "{}")
    nodes, _ = _filter_custom_nodes(list(raw_react.get("nodes") or []) if isinstance(raw_react, dict) else [])
    skills: list[dict[str, Any]] = []
    skills_dir = react_path.parent / "skills"
    remaining_bytes = _MAX_REMOTE_BYTES
    if skills_dir.is_dir() and not skills_dir.is_symlink():
        for sk_folder in sorted(skills_dir.iterdir()):
            if sk_folder.is_symlink() or not sk_folder.is_dir():
                continue
            skill_md = sk_folder / "SKILL.md"
            if skill_md.is_symlink() or not skill_md.is_file():
                continue
            if len(skills) >= _MAX_BUNDLE_SKILLS:
                raise ValueError(f"{source_label}: exceeds maximum {_MAX_BUNDLE_SKILLS} skills")
            files_map: dict[str, str] = {}
            for fp in sorted(sk_folder.rglob("*")):
                if fp.is_symlink():
                    raise ValueError(f"{source_label}: symlinks inside skill {sk_folder.name!r} are forbidden")
                if fp.is_dir():
                    continue
                if not fp.is_file():
                    continue
                safe_rel = _safe_relpath(fp.relative_to(sk_folder).as_posix())
                if _skip_skill_relpath(safe_rel):
                    continue
                if len(files_map) >= _MAX_SKILL_FILES:
                    raise ValueError(f"{source_label}: skill {sk_folder.name!r} exceeds {_MAX_SKILL_FILES} files")
                text = _safe_read_folder_text(fp, root_resolved, remaining_bytes, source_label)
                if text is None:
                    continue
                remaining_bytes -= len(text.encode("utf-8"))
                files_map[safe_rel] = text
            if files_map:
                skills.append({"name": sk_folder.name, "files": files_map})
    return validate_bundle(
        {
            "format": BUNDLE_FORMAT,
            "source": {"remote": source_label},
            "nodes": nodes,
            "skills": skills,
        }
    )


def _verified_ca_file() -> str | None:
    try:
        import certifi  # type: ignore[import-not-found]

        ca = certifi.where()
        if ca and Path(ca).is_file():
            return ca
    except (ImportError, OSError):
        pass
    return next(
        (c for c in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt") if Path(c).is_file()),
        None,
    )


def _fetch_json_bytes(
    url: str,
    *,
    timeout: float,
    open_url: Any,
    headers: dict[str, str] | None = None,
    body: Any = None,
    allow_local: bool = False,
) -> bytes:
    def _safe_opener_fetch(ca_file: str | None = None) -> bytes:
        req_headers = {"user-agent": "the-harness", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("content-type", "application/json")
        ctx = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
        opener = build_opener(
            ProxyHandler({}),
            _SafeRedirectHandler(allow_local=allow_local),
            HTTPSHandler(context=ctx),
        )
        req = Request(url, data=data, headers=req_headers, method="POST" if data is not None else "GET")
        with opener.open(req, timeout=timeout) as resp:
            return resp.read(_MAX_REMOTE_BYTES + 1)

    # Use redirect-validating opener for real network calls; still honor injected/mocked `open_url` in tests.
    use_stock = open_url is _SDK_OPEN_URL
    try:
        if use_stock:
            return _safe_opener_fetch()
        kw: dict[str, Any] = {"timeout": timeout}
        if headers:
            kw["headers"] = headers
        if body is not None:
            kw["body"] = body
        with open_url(url, **kw) as resp:
            return resp.read(_MAX_REMOTE_BYTES + 1)
    except OSError as exc:
        if isinstance(getattr(exc, "reason", exc), ssl.SSLCertVerificationError):
            ca_file = _verified_ca_file()
            if ca_file:
                try:
                    return _safe_opener_fetch(ca_file)
                except OSError as retry_exc:
                    raise ValueError(f"{url}: could not fetch remote bundle ({retry_exc})") from retry_exc
        raise ValueError(f"{url}: could not fetch remote bundle ({exc})") from exc


# --- 4. Remote, GitHub Gist, and package-folder transport ---


def _decode_json_bytes(raw: bytes, label: str) -> Any:
    if len(raw) > _MAX_REMOTE_BYTES:
        raise ValueError(f"{label}: payload exceeds {_MAX_REMOTE_BYTES >> 20} MB limit")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label}: invalid JSON payload ({exc})") from exc


def _github_token() -> str:
    return str(os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()


def _load_gist_bundle(gist_id: str, *, timeout: float, open_url: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    label = f"gist:{gist_id}"
    api_headers = {"Accept": "application/vnd.github+json"}
    token = _github_token()
    if token:
        api_headers["Authorization"] = f"Bearer {token}"
    try:
        raw_bytes = _fetch_json_bytes(
            f"https://api.github.com/gists/{gist_id}", timeout=timeout, open_url=open_url, headers=api_headers
        )
    except ValueError as api_err:
        # Anonymous third-party fallback when api.github.com hits shared-IP 403/429 rate limits
        cause = api_err.__cause__
        is_rate_limit = (isinstance(cause, HTTPError) and cause.code in (403, 429)) or any(
            marker in str(api_err) for marker in ("HTTP Error 403", "HTTP Error 429", "rate limit")
        )
        if is_rate_limit:
            raw_direct = _fetch_json_bytes(
                f"https://gist.github.com/{gist_id}/raw", timeout=timeout, open_url=open_url
            )
            return validate_bundle(_decode_json_bytes(raw_direct, label)), {
                "kind": "gist",
                "url": f"https://gist.github.com/{gist_id}",
                "gist_id": gist_id,
                "label": f"gist:{gist_id[:8]}",
            }
        raise
    meta = _decode_json_bytes(raw_bytes, label)
    files = meta.get("files") if isinstance(meta, dict) else None
    if not isinstance(files, dict) or not files:
        raise ValueError(f"{label}: no files found in gist")
    chosen = next(
        (
            info
            for ext in (".skilltree.json", ".json")
            for fn, info in sorted(files.items())
            if isinstance(info, dict) and str(fn).lower().endswith(ext)
        ),
        None,
    )
    if chosen is None:
        raise ValueError(f"{label}: no .skilltree.json file found in gist")
    if chosen.get("truncated") and chosen.get("raw_url"):
        raw_url = str(chosen["raw_url"])
        if not raw_url.startswith("https://gist.githubusercontent.com/"):
            raise ValueError(f"{label}: untrusted raw_url host")
        parsed_json = _decode_json_bytes(_fetch_json_bytes(raw_url, timeout=timeout, open_url=open_url), label)
    else:
        parsed_json = _decode_json_bytes(str(chosen.get("content") or "").encode("utf-8"), label)
    html_url = str(meta.get("html_url") or f"https://gist.github.com/{gist_id}")
    return validate_bundle(parsed_json), {
        "kind": "gist",
        "url": html_url,
        "gist_id": gist_id,
        "label": f"gist:{gist_id[:8]}",
    }


def load_remote_bundle(
    source_url: str,
    *,
    timeout: float = _REMOTE_FETCH_TIMEOUT_S,
    allow_local: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fetch and validate a Skill-Tree bundle from a `st1:...` share code, GitHub Gist,
    GitHub repo, git remote, archive URL, or direct HTTPS `.skilltree.json` URL."""
    from harness.sdk import open_url, package_sources

    text = str(source_url or "").strip()
    if not text:
        raise ValueError("source_url is required")
    if text.strip("`").strip().startswith(SHARE_CODE_PREFIX):
        clean = decode_share_code(text)
        return clean, {
            "kind": "share_code",
            "label": f"code:{(clean.get('source') or {}).get('identity') or 'share'}",
        }

    gist_m = _GIST_REF_RE.match(text)
    if gist_m:
        return _load_gist_bundle(gist_m.group(1), timeout=timeout, open_url=open_url)

    blob_m = _GITHUB_BLOB_JSON_RE.match(text)
    if blob_m:
        text = f"https://raw.githubusercontent.com/{blob_m.group(1)}/{blob_m.group(2)}/{blob_m.group(3)}"

    lower_path = text.lower().split("?", 1)[0].split("#", 1)[0]
    if re.match(r"^https?://", text, re.IGNORECASE) and lower_path.endswith(".json"):
        _assert_safe_remote_url(text, allow_local=allow_local)
        raw_bytes = _fetch_json_bytes(text, timeout=timeout, open_url=open_url, allow_local=allow_local)
        clean = validate_bundle(_decode_json_bytes(raw_bytes, text))
        label = str((clean.get("source") or {}).get("identity") or text.rsplit("/", 1)[-1])
        return clean, {"kind": "remote", "url": text, "label": label}

    gh = _GITHUB_SHORTHAND_RE.match(text)
    if gh:
        parsed = package_sources.Source(
            "git",
            text,
            url=f"https://github.com/{gh.group(1)}/{gh.group(2)}",
            ref=gh.group(3) or "",
            subdir=(gh.group(4) or "").strip("/"),
        )
    else:
        if not allow_local:
            # Strict remote-scheme allowlist BEFORE package_sources.parse() prevents local FS existence oracles
            # (e.g. `path:/etc/passwd`, relative paths, `file://`, `git+ssh://`, backslashes).
            low_text = text.lower()
            if not low_text.startswith(("https://", "git:https://", "git+https://", "url:https://")):
                raise ValueError(
                    f"{text}: give an st1: code, GitHub Gist URL, github:owner/repo, or https:// URL"
                )
        parsed = package_sources.parse(text)

    if parsed.kind == "registry":
        raise ValueError(f"{text}: give an st1: code, GitHub Gist URL, github:owner/repo, or .skilltree.json URL")
    if not allow_local and (
        parsed.kind == "path" or (parsed.kind == "git" and str(parsed.url or "").lower().startswith("file://"))
    ):
        raise ValueError(f"{text}: local filesystem paths are not allowed as remote import URLs")
    if parsed.kind in ("url", "git"):
        url_str = str(parsed.url or "")
        if not (allow_local and parsed.kind == "git" and url_str.lower().startswith("file://")):
            _assert_safe_remote_url(url_str, allow_local=allow_local)

    from harness.sdk import hidden_window_kwargs, user_env

    with tempfile.TemporaryDirectory(prefix="harness-tree-remote-") as tmp:
        tmp_path = Path(tmp)
        try:
            if parsed.kind == "url":
                # Download archive through redirect-validated opener capped at _MAX_REMOTE_BYTES,
                # then unpack locally via package_sources (avoiding unvalidated 3xx redirects & 200 MB cap).
                raw_arc = _fetch_json_bytes(
                    str(parsed.url or ""), timeout=timeout, open_url=open_url, allow_local=allow_local
                )
                if len(raw_arc) > _MAX_REMOTE_BYTES:
                    raise ValueError(f"{text}: archive exceeds {_MAX_REMOTE_BYTES >> 20} MB limit")
                raw_arc_name = Path(urlparse(str(parsed.url or "")).path).name
                arc_name = raw_arc_name if raw_arc_name not in ("", ".", "..") else "bundle.zip"
                arc_file = tmp_path / arc_name
                arc_file.write_bytes(raw_arc)
                local_src = package_sources.Source("path", text, path=str(arc_file), subdir=parsed.subdir)
                folder, origin = package_sources.fetch(
                    local_src, tmp_path / "unpacked", timeout=timeout, log=lambda *_: None
                )
            elif parsed.kind == "git" and not allow_local:
                git_bin = user_env.which("git")
                if git_bin is None:
                    raise ValueError(f"{text}: git is required to fetch remote git repositories")
                if parsed.ref and (parsed.ref.startswith("-") or any(c.isspace() or ord(c) < 32 for c in parsed.ref)):
                    raise ValueError(f"{text}: invalid git ref {parsed.ref!r}")
                clone_dir = tmp_path / "repo"
                env = {
                    **os.environ,
                    "GIT_ALLOW_PROTOCOL": "https",
                    "GIT_TERMINAL_PROMPT": "0",
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "http.followRedirects",
                    "GIT_CONFIG_VALUE_0": "false",
                }
                branch_args = ["--branch", parsed.ref] if parsed.ref else []
                cmd = [git_bin, "clone", "--depth", "1", *branch_args, "--", str(parsed.url), str(clone_dir)]
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    env=env,
                    **hidden_window_kwargs(),
                )
                if res.returncode != 0:
                    raise ValueError(f"{text}: git clone failed ({(res.stderr or res.stdout).strip()[-240:]})")
                folder = (clone_dir / parsed.subdir).resolve() if parsed.subdir else clone_dir.resolve()
                if not folder.is_relative_to(clone_dir.resolve()) or not folder.is_dir():
                    raise ValueError(f"{text}: subdirectory {parsed.subdir!r} not found in repository")
                origin = {"kind": "git", "url": str(parsed.url), "ref": parsed.ref, "subdir": parsed.subdir}
            else:
                folder, origin = package_sources.fetch(parsed, tmp_path, timeout=timeout, log=lambda *_: None)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise ValueError(f"{text}: could not fetch remote package ({exc})") from exc
        clean = _bundle_from_folder(folder, text)
    return clean, {"kind": "remote", "url": text, "origin": origin, "label": text}


def _create_gist_via_gh(gh: str, filename: str, desc: str, content_text: str, *, public: bool) -> tuple[str, str]:
    """Attempt `gh gist create`; returns `(url, error_message)`."""
    from harness.sdk import hidden_window_kwargs

    with tempfile.TemporaryDirectory(prefix="harness-gist-") as tmp:
        file_path = Path(tmp) / filename
        file_path.write_text(content_text, encoding="utf-8")
        cmd = [gh, "gist", "create", "--desc", desc, *(["--public"] if public else []), str(file_path)]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=_GH_CLI_TIMEOUT_S,
                **hidden_window_kwargs(),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return "", str(exc)
    if res.returncode != 0:
        return "", (res.stderr or res.stdout).strip()[-300:]
    url = next(
        (ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip().startswith("https://gist.github.com/")),
        "",
    )
    return (url, "") if url else ("", f"unexpected gh gist create output: {(res.stdout or '').strip()[:200]}")


def _create_gist_via_api(
    token: str, filename: str, desc: str, content_text: str, *, public: bool, open_url: Any
) -> str:
    """Create a Gist directly via GitHub REST API using `GH_TOKEN` / `GITHUB_TOKEN`."""
    raw_resp = _fetch_json_bytes(
        "https://api.github.com/gists",
        timeout=_GIST_API_TIMEOUT_S,
        open_url=open_url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        body={"description": desc, "public": bool(public), "files": {filename: {"content": content_text}}},
    )
    created = _decode_json_bytes(raw_resp, "GitHub Gist API")
    url = str(created.get("html_url") or "") if isinstance(created, dict) else ""
    if not url:
        msg = created.get("message") if isinstance(created, dict) else None
        raise ValueError(f"GitHub Gist API failed: {msg or 'missing html_url'}")
    return url


def share_gist(
    identity: Identity,
    *,
    tree: Tree | None = None,
    root_node: str | None = None,
    include_skills: bool = True,
    public: bool = False,
    confirm: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Create a zero-repo GitHub Gist holding the scrubbed `.skilltree.json` bundle.

    Auth fallback chain: `gh gist create` -> `GH_TOKEN`/`GITHUB_TOKEN` REST API -> actionable
    error directing the user to `gh auth login`, `GITHUB_TOKEN`, or stateless `st1:` / JSON export.
    """
    from harness.sdk import open_url, user_env

    exported = export_subtree(identity, tree=tree, root_node=root_node, include_skills=include_skills)
    if not exported["nodes"]:
        raise ValueError("no custom nodes to share in the selected scope")
    preview = {
        "destination": "github-gist",
        "public": bool(public),
        "nodes": [n["name"] for n in exported["nodes"]],
        "skills": [s["name"] for s in exported["skills"]],
        "scrubbed": exported["scrubbed"],
    }
    if confirm is None or not confirm(preview):
        return {**preview, "needs_consent": True}

    safe_root = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(root_node)).strip("._") if root_node else ""
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(identity.id)).strip("._") or "tree"
    tag = f"-{safe_root}" if safe_root else ""
    filename = f"{safe_id}{tag}.skilltree.json"
    desc = (
        f"The Harness Skill Tree ({root_node or identity.id}): "
        f"{len(exported['nodes'])} node(s), {len(exported['skills'])} skill(s)"
    )
    content_text = json.dumps(_portable_bundle(exported), ensure_ascii=False, indent=2) + "\n"

    url, gh_err = "", ""
    gh = user_env.which("gh")
    if gh is not None:
        url, gh_err = _create_gist_via_gh(gh, filename, desc, content_text, public=public)
    if not url:
        token = _github_token()
        if token:
            url = _create_gist_via_api(token, filename, desc, content_text, public=public, open_url=open_url)
        else:
            detail = (
                f"gh gist create failed ({gh_err}). "
                if gh_err
                else "GitHub Gist sharing requires `gh` CLI or GITHUB_TOKEN. "
            )
            raise ValueError(
                f"{detail}Run `gh auth login` (or `gh auth refresh -s gist`), set GITHUB_TOKEN, "
                "or copy the stateless `st1:` share code / export JSON."
            )

    gist_m = _GIST_REF_RE.match(url)
    gist_id = gist_m.group(1) if gist_m else url.rstrip("/").rsplit("/", 1)[-1]
    return {"ok": True, "url": url, "gist_id": gist_id, "share_ref": f"gist:{gist_id}", **preview}


# --- 5. Semantic conflict planning & preview tree ---


def _unique_name(base: str, taken: set[str], suffix: str = "imported") -> str:
    tag = f"_{suffix}"
    cand = f"{base[: max(1, _MAX_NODE_NAME_LEN - len(tag))]}{tag}"
    if cand not in taken:
        return cand
    i = 2
    while True:
        num_tag = f"{tag}_{i}"
        numbered = f"{base[: max(1, _MAX_NODE_NAME_LEN - len(num_tag))]}{num_tag}"
        if numbered not in taken:
            return numbered
        i += 1


def _build_preview_tree(target_tree: Tree, planned_nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_name: dict[str, dict[str, Any]] = {}
    for raw in target_tree.data.get("nodes") or []:
        name = str(raw.get("name") or "")
        if not name:
            continue
        node = copy.deepcopy(raw)
        node["merge_status"] = "existing"
        node["custom"] = name not in SEED_NODE_NAMES and node.get("invariant") != "hard"
        if not node.get("label"):
            lbl = node_display_label(node)
            if lbl:
                node["label"] = lbl
        node["children"] = []
        by_name[name] = node

    for plan in planned_nodes:
        status, strategy, final_name, payload = (
            plan["status"],
            plan["strategy"],
            plan["final_name"],
            plan["payload"],
        )
        if status == "same":
            continue
        if final_name in by_name:
            by_name[final_name]["merge_status"] = status
            by_name[final_name]["merge_source_name"] = plan["name"]
            by_name[final_name]["merge_is_existing"] = True
            by_name[final_name]["merge_conflict_reason"] = plan.get("conflict_reason")
            if status not in ("protected", "excluded"):
                by_name[final_name]["merge_strategy"] = strategy
                if strategy != "skip" and payload.get("about"):
                    by_name[final_name]["about"] = payload["about"]
        else:
            ms = (
                "excluded"
                if status == "excluded"
                else ("rename" if strategy == "rename" else ("conflict" if status == "conflict" else "add"))
            )
            entry = {
                **copy.deepcopy(payload),
                "name": final_name,
                "parent": plan["resolved_parent"],
                "custom": True,
                "enabled": status != "excluded",
                "merge_status": ms,
                "merge_strategy": strategy,
                "merge_source_name": plan["name"],
                "merge_is_existing": False,
                "merge_conflict_reason": plan.get("conflict_reason"),
                "children": [],
            }
            by_name[final_name] = entry

    roots: list[dict[str, Any]] = []
    for node in by_name.values():
        parent = _node_parent(node)
        (by_name[parent]["children"] if parent and parent in by_name and parent != node["name"] else roots).append(
            node
        )

    def sort_rec(items: list[dict[str, Any]]) -> None:
        items.sort(key=lambda n: (_safe_order(n.get("order")), str(n.get("name") or "")))
        for item in items:
            sort_rec(item["children"])

    sort_rec(roots)
    return roots


def _resolve_source(
    *,
    source_identity: Identity | None = None,
    source_tree: Tree | None = None,
    source_url: str | None = None,
    bundle: dict[str, Any] | None = None,
    include_skills: bool = True,
    allow_local_url: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if bundle is not None:
        clean = validate_bundle(bundle)
        return clean, {
            "kind": "bundle",
            "label": str((clean.get("source") or {}).get("identity") or "pack"),
        }
    if source_url:
        stripped = source_url.strip()
        is_share_code = stripped.strip("`").strip().startswith(SHARE_CODE_PREFIX)
        cache_key = f"{int(allow_local_url)}:{stripped}"
        now = time.monotonic()
        if not is_share_code:
            with _REMOTE_CACHE_LOCK:
                cached = _REMOTE_CACHE.get(cache_key)
                if cached and (now - cached[0]) < _REMOTE_CACHE_TTL_S:
                    return copy.deepcopy(cached[1]), copy.deepcopy(cached[2])
        clean, meta = load_remote_bundle(source_url, allow_local=allow_local_url)
        if not is_share_code:
            stored_at = time.monotonic()
            with _REMOTE_CACHE_LOCK:
                if cache_key not in _REMOTE_CACHE and len(_REMOTE_CACHE) >= _REMOTE_CACHE_MAX:
                    oldest = min(_REMOTE_CACHE, key=lambda k: _REMOTE_CACHE[k][0])
                    _REMOTE_CACHE.pop(oldest, None)
                _REMOTE_CACHE[cache_key] = (stored_at, copy.deepcopy(clean), copy.deepcopy(meta))
        return clean, meta
    if source_identity is not None:
        return export_subtree(source_identity, tree=source_tree, include_skills=include_skills), {
            "kind": "identity",
            "identity": source_identity.id,
            "label": source_identity.id,
        }
    raise ValueError("specify one of source_identity, source_url, or bundle")


def _cascade_excluded(ordered_nodes: list[dict[str, Any]], raw_excluded: set[str]) -> set[str]:
    if not raw_excluded:
        return set()
    excluded = set(raw_excluded)
    for n in ordered_nodes:
        parent = _node_parent(n)
        if parent and parent in excluded:
            excluded.add(str(n["name"]))
    return excluded


def _plan_skills(
    clean_skills: list[dict[str, Any]],
    existing_skills: dict[str, dict[str, bytes]],
    *,
    needed_skills: set[str] | None,
    default_strategy: str,
    skill_overrides: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    taken_skills = set(existing_skills) | {sk["name"] for sk in clean_skills}
    skill_remap: dict[str, str] = {}
    planned_skills: list[dict[str, Any]] = []
    for sk in clean_skills:
        name, files = sk["name"], sk["files"]
        if needed_skills is not None and name not in needed_skills:
            continue
        strat = skill_overrides.get(name, default_strategy)
        if strat not in VALID_STRATEGIES:
            raise ValueError(f"invalid skill strategy {strat!r} for {name!r}")
        cur_files = existing_skills.get(name)
        final = name
        if cur_files is None:
            taken_skills.add(name)
            status, eff_strat = "add", "add"
        elif {k: v.decode("utf-8", errors="replace") for k, v in cur_files.items()} == files:
            status, eff_strat = "same", "same"
        elif strat == "rename":
            final = _unique_name(name, taken_skills)
            taken_skills.add(final)
            skill_remap[name] = final
            status, eff_strat = "conflict", "rename"
        else:
            status, eff_strat = "conflict", strat
        planned_skills.append(
            {"name": name, "final_name": final, "status": status, "strategy": eff_strat, "files": files}
        )
    return planned_skills, skill_remap


def _build_trigger_index(
    existing_nodes: dict[str, dict[str, Any]],
) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    index: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for ex_name, ex_node in existing_nodes.items():
        if _is_protected(ex_node, ex_name):
            continue
        sig = _trigger_signature(ex_node)
        if sig is not None:
            index.setdefault(sig, []).append(ex_node)
    return index


def _semantic_conflict(
    node_payload: dict[str, Any],
    parent_name: str | None,
    existing_nodes: dict[str, dict[str, Any]],
    trigger_index: dict[tuple[str, str, str], list[dict[str, Any]]],
) -> tuple[str | None, str | None]:
    sig = _trigger_signature(node_payload, parent_name)
    matches = trigger_index.get(sig) if sig is not None else None
    if not matches:
        return None, None
    incoming_do = json.dumps(node_payload.get("do"), sort_keys=True, ensure_ascii=False)
    for cand in matches:
        if json.dumps(cand.get("do"), sort_keys=True, ensure_ascii=False) == incoming_do:
            return "duplicate", str(cand["name"])
    if _is_additive_parent(existing_nodes.get(parent_name or "")):
        return None, None
    return "trigger", str(matches[0]["name"])


def _validate_imported_node_l4(
    name: str,
    payload: dict[str, Any],
    resolved_parent: str | None,
    parent_map: dict[str, str | None],
    existing_nodes: dict[str, dict[str, Any]],
    planned_order: dict[str, float],
) -> None:
    """Enforce strict non-owner L4 safety invariants on every imported or overwritten node."""
    if not resolved_parent or resolved_parent == "root":
        raise ValueError(f"node {name!r} cannot mount directly on 'root'; pick a plane or branch node")
    anc = _ancestors_from_parents(parent_map, resolved_parent)
    if "safety" in anc:
        raise ValueError(f"node {name!r} cannot attach inside L4 'safety' guardrail plane")
    if "context_assembly" in anc:
        if (_is_leaf(payload) or payload.get("do") is not None) and not (
            isinstance(payload.get("do"), dict) and "inject" in payload["do"]
        ):
            raise ValueError(
                f"node {name!r} cannot attach inside 'context_assembly'; only inject context leaves are allowed"
            )
        if isinstance(payload.get("decorator"), dict) and payload["decorator"].get("subtree"):
            raise ValueError(
                f"node {name!r} inside 'context_assembly' cannot delegate via 'decorator.subtree'"
            )
    when = payload.get("when")
    if isinstance(when, dict):
        if _matches_protected_event(when):
            raise ValueError(f"imported node {name!r} cannot intercept protected core events")
        if name != "unhandled_world" and _contains_unconstrained_wildcard(when):
            raise ValueError(f"imported node {name!r} cannot use unconstrained wildcard event '*'")
        if "dispatch" in anc and _shadows_named(when):
            named_node = existing_nodes.get("named")
            named_order = float(named_node.get("order") or 500.0) if named_node else 500.0
            disp_idx = anc.index("dispatch")
            if disp_idx == 0:
                branch_order = (
                    _safe_order(payload.get("order"))
                    if payload.get("order") is not None
                    else planned_order.get(name, float("inf"))
                )
            else:
                branch_order = planned_order.get(anc[disp_idx - 1], float("inf"))
            if branch_order < named_order:
                raise ValueError(f"imported node {name!r} before 'named' cannot shadow 'named' with wildcard '*'")


def _plan_nodes(
    ordered_incoming: list[dict[str, Any]],
    existing_nodes: dict[str, dict[str, Any]],
    *,
    mount_parent: str | None,
    excluded_set: set[str],
    default_strategy: str,
    node_overrides: dict[str, str],
    skill_remap: dict[str, str],
) -> list[dict[str, Any]]:
    incoming_names = {str(n["name"]) for n in ordered_incoming if n.get("name")}
    active_incoming = {
        nm for nm in incoming_names if not _is_protected(existing_nodes.get(nm), nm)
    }
    live_children: dict[str, list[str]] = {}
    parent_map: dict[str, str | None] = {}
    planned_is_leaf: dict[str, bool] = {}
    planned_order: dict[str, float] = {}
    hard_floor_by_parent: dict[str, float] = {}
    for ex_nm, ex_nd in existing_nodes.items():
        ep = _node_parent(ex_nd)
        parent_map[ex_nm] = ep
        planned_is_leaf[ex_nm] = _is_leaf(ex_nd)
        planned_order[ex_nm] = _safe_order(ex_nd.get("order"))
        if ep:
            live_children.setdefault(ep, []).append(ex_nm)
            if ex_nd.get("invariant") == "hard":
                hard_floor_by_parent[ep] = max(hard_floor_by_parent.get(ep, 0.0), _safe_order(ex_nd.get("order")))
    orig_parent_map = dict(parent_map)
    orig_ancestors = {nm: _ancestors_from_parents(orig_parent_map, nm) for nm in existing_nodes}
    final_payloads: dict[str, dict[str, Any]] = dict(existing_nodes)
    touched_final_names: set[str] = set()
    depth_of: dict[str, int] = {}
    for raw in ordered_incoming:
        nm = str(raw["name"])
        parent = _node_parent(raw)
        depth_of[nm] = (depth_of[parent] + 1) if (parent and parent in depth_of) else 0

    trigger_index = _build_trigger_index(existing_nodes)
    taken_nodes = set(existing_nodes) | incoming_names
    active_parents = set(existing_nodes)
    node_remap: dict[str, str] = {}
    planned_nodes: list[dict[str, Any]] = []

    def _assert_safe_theirs_target(target_nm: str, node_payload: dict[str, Any], target_parent_nm: str | None) -> None:
        if target_nm in touched_final_names:
            raise ValueError(f"multiple incoming nodes cannot overwrite the same target node {target_nm!r}")
        if live_children.get(target_nm) and _is_leaf(node_payload):
            raise ValueError(f"cannot overwrite composite node {target_nm!r} (has children) with a leaf node")
        if target_parent_nm and target_nm in _ancestors_from_parents(parent_map, target_parent_nm):
            raise ValueError(f"cannot move node {target_nm!r} under its own descendant {target_parent_nm!r}")

    for raw in ordered_incoming:
        name = str(raw["name"])
        existing = existing_nodes.get(name)
        strat = node_overrides.get(name, default_strategy)
        if strat not in VALID_STRATEGIES:
            raise ValueError(f"invalid node strategy {strat!r} for {name!r}")
        is_protected_node = _is_protected(existing, name)
        orig_parent = _node_parent(raw)
        is_root = not orig_parent or orig_parent not in active_incoming
        remounted = bool(mount_parent and is_root)
        if remounted:
            resolved_parent: str | None = mount_parent
        else:
            resolved_parent = node_remap.get(orig_parent, orig_parent) if orig_parent else None
        if not resolved_parent or (
            (resolved_parent not in active_parents and resolved_parent not in excluded_set)
            or (resolved_parent in existing_nodes and planned_is_leaf.get(resolved_parent, False))
        ):
            is_inject = isinstance(raw.get("do"), dict) and "inject" in raw["do"]
            if is_inject and "context_assembly" in existing_nodes:
                resolved_parent = "context_assembly"
            elif "awake_own" in existing_nodes:
                resolved_parent = "awake_own"
            elif "dispatch" in existing_nodes:
                resolved_parent = "dispatch"
            else:
                resolved_parent = "root"
            remounted = True

        # Reject attaching an incoming child under any node whose effective planned kind is leaf
        if (
            not is_protected_node
            and name not in excluded_set
            and resolved_parent
            and planned_is_leaf.get(resolved_parent, False)
        ):
            raise ValueError(f"node {name!r} cannot attach under leaf parent {resolved_parent!r}")

        payload = copy.deepcopy(raw)
        payload["parent"] = resolved_parent
        # Clear stale order when remounting or when attaching under any selector/parent that has
        # invariant='hard' children with order >= payload.order (prevents starving named/deferred_wakeup).
        hard_floor = hard_floor_by_parent.get(resolved_parent or "", 0.0)
        if remounted or (
            hard_floor > 0.0
            and payload.get("order") is not None
            and _safe_order(payload.get("order")) <= hard_floor
        ):
            payload["order"] = None
        if "do" in payload:
            payload["do"] = _remap_do_skills(payload.get("do"), skill_remap)

        final_name = name
        conflict_reason: str | None = None
        conflict_with: str | None = None
        if is_protected_node:
            status, eff_strat = "protected", "protected"
        elif name in excluded_set:
            if existing is not None and _canonical_compare(existing) != _canonical_compare(payload):
                conflict_reason, conflict_with = "name", name
            elif existing is None:
                conflict_reason, conflict_with = _semantic_conflict(
                    payload, resolved_parent, existing_nodes, trigger_index
                )
            status, eff_strat = "excluded", "exclude"
        elif existing is not None:
            if _canonical_compare(existing) == _canonical_compare(payload):
                status, eff_strat = "same", "same"
            else:
                conflict_reason, conflict_with = "name", name
                if strat == "theirs":
                    _assert_safe_theirs_target(name, payload, resolved_parent)
                elif strat == "rename":
                    final_name = _unique_name(name, taken_nodes)
                    taken_nodes.add(final_name)
                    active_parents.add(final_name)
                    node_remap[name] = final_name
                    payload["name"] = final_name
                status, eff_strat = "conflict", strat
        else:
            conflict_reason, conflict_with = _semantic_conflict(
                payload, resolved_parent, existing_nodes, trigger_index
            )
            if conflict_reason and conflict_with:
                if strat == "theirs":
                    _assert_safe_theirs_target(conflict_with, payload, resolved_parent)
                    final_name = conflict_with
                    node_remap[name] = final_name
                    payload["name"] = final_name
                elif strat == "rename":
                    taken_nodes.add(name)
                    active_parents.add(name)
                status, eff_strat = "conflict", strat
            else:
                taken_nodes.add(name)
                active_parents.add(name)
                status, eff_strat = "add", "add"

        # Determine effective planned order (and whether `theirs` must reorder past hard kernel siblings)
        existing_target = existing_nodes.get(final_name) if eff_strat == "theirs" else None
        force_reorder = bool(
            existing_target is not None
            and hard_floor > 0.0
            and _safe_order(existing_target.get("order")) <= hard_floor
        )
        if existing_target is not None and not force_reorder and resolved_parent == _node_parent(existing_target):
            eff_order = _safe_order(existing_target.get("order"))
        elif payload.get("order") is not None:
            eff_order = _safe_order(payload.get("order"))
        else:
            eff_order = max(hard_floor + 100.0, 1000.0)

        # Update planned state for mutated nodes; full final-tree L4 verification runs post-loop so
        # multi-hop reparenting through untouched intermediate nodes can never bypass validation.
        if status == "add" or (status == "conflict" and eff_strat in ("rename", "theirs")):
            prev_par = parent_map.get(final_name)
            if prev_par and final_name in live_children.get(prev_par, ()):
                live_children[prev_par].remove(final_name)
            if resolved_parent:
                live_children.setdefault(resolved_parent, []).append(final_name)
            planned_order[final_name] = eff_order
            parent_map[final_name] = resolved_parent
            planned_is_leaf[final_name] = _is_leaf(payload)
            final_payloads[final_name] = payload
            touched_final_names.add(final_name)
            _validate_imported_node_l4(
                final_name, payload, resolved_parent, parent_map, existing_nodes, planned_order
            )
        elif not is_protected_node and name not in excluded_set and status != "same":
            # Also validate skipped/previewed roots against forbidden mount planes so Preview rejects bad packs early
            _validate_imported_node_l4(
                final_name, payload, resolved_parent, parent_map, existing_nodes, planned_order
            )
        planned_nodes.append(
            {
                "name": name,
                "final_name": final_name,
                "status": status,
                "strategy": eff_strat,
                "conflict_reason": conflict_reason,
                "conflict_with": conflict_with,
                "resolved_parent": resolved_parent,
                "force_reorder": force_reorder,
                "depth": depth_of[name],
                "payload": payload,
            }
        )

    # Final post-loop invariant pass over EVERY added, renamed, overwritten, or ancestry-changed node
    # using the complete final `parent_map` and `planned_order`.
    for nm, nd in final_payloads.items():
        if nm == "root" or (nm not in touched_final_names and _is_protected(existing_nodes.get(nm), nm)):
            continue
        final_anc = _ancestors_from_parents(parent_map, nm)
        if nm in touched_final_names or final_anc != orig_ancestors.get(nm):
            p_nm = parent_map.get(nm)
            if p_nm and nm in _ancestors_from_parents(parent_map, p_nm):
                raise ValueError(f"cycle detected after reparenting node {nm!r} under {p_nm!r}")
            _validate_imported_node_l4(nm, nd, p_nm, parent_map, existing_nodes, planned_order)

    return planned_nodes


def _summarize_plan(
    planned_nodes: list[dict[str, Any]],
    planned_skills: list[dict[str, Any]],
) -> dict[str, int]:
    summary = {
        "nodes_add": sum(1 for p in planned_nodes if p["status"] == "add"),
        "nodes_conflict": sum(1 for p in planned_nodes if p["status"] == "conflict"),
        "nodes_same": sum(1 for p in planned_nodes if p["status"] == "same"),
        "nodes_excluded": sum(1 for p in planned_nodes if p["status"] == "excluded"),
        "nodes_protected": sum(1 for p in planned_nodes if p["status"] == "protected"),
        "skills_add": sum(1 for p in planned_skills if p["status"] == "add"),
        "skills_conflict": sum(1 for p in planned_skills if p["status"] == "conflict"),
    }
    resolved_nodes = sum(
        1 for p in planned_nodes if p["status"] == "conflict" and p["strategy"] in ("rename", "theirs")
    )
    resolved_skills = sum(
        1 for p in planned_skills if p["status"] == "conflict" and p["strategy"] in ("rename", "theirs")
    )
    summary["total_changes"] = summary["nodes_add"] + summary["skills_add"] + resolved_nodes + resolved_skills
    return summary


def preview_import(
    target_identity: Identity,
    *,
    target_tree: Tree | None = None,
    source_identity: Identity | None = None,
    source_tree: Tree | None = None,
    source_url: str | None = None,
    bundle: dict[str, Any] | None = None,
    source_root: str | None = None,
    target_parent: str | None = None,
    exclude_nodes: list[str] | set[str] | None = None,
    default_strategy: str = "skip",
    node_strategies: dict[str, str] | None = None,
    skill_strategies: dict[str, str] | None = None,
    include_skills: bool = True,
    allow_local_url: bool = False,
) -> dict[str, Any]:
    """Compute a non-mutating semantic import plan with L4 protection and preview tree."""
    if default_strategy not in VALID_STRATEGIES:
        raise ValueError(f"invalid default_strategy {default_strategy!r}; expected one of {VALID_STRATEGIES}")
    live = target_tree or Tree(target_identity)
    clean_full, source_meta = _resolve_source(
        source_identity=source_identity,
        source_tree=source_tree,
        source_url=source_url,
        bundle=bundle,
        include_skills=include_skills,
        allow_local_url=allow_local_url,
    )
    available_roots = _available_roots(clean_full.get("nodes") or [])
    clean = _filter_bundle_subtree(clean_full, source_root) if source_root else clean_full

    existing_nodes = {str(n["name"]): n for n in (live.data.get("nodes") or []) if n.get("name")}
    ordered_incoming = _toposort_nodes(clean.get("nodes") or [])
    raw_excl = {str(x) for x in (exclude_nodes or ()) if x}
    excluded_set = _cascade_excluded(ordered_incoming, raw_excl)
    included_nodes = [n for n in ordered_incoming if str(n["name"]) not in excluded_set]
    mount_parent = str(target_parent).strip() if target_parent else None
    if mount_parent:
        _validate_mount_parent(mount_parent, existing_nodes, included_nodes)
    needed_skills = _referenced_skills(included_nodes) if excluded_set else None

    planned_skills: list[dict[str, Any]] = []
    skill_remap: dict[str, str] = {}
    if include_skills:
        planned_skills, skill_remap = _plan_skills(
            clean.get("skills") or [],
            take.skills_of(target_identity),
            needed_skills=needed_skills,
            default_strategy=default_strategy,
            skill_overrides=skill_strategies or {},
        )

    planned_nodes = _plan_nodes(
        ordered_incoming,
        existing_nodes,
        mount_parent=mount_parent,
        excluded_set=excluded_set,
        default_strategy=default_strategy,
        node_overrides=node_strategies or {},
        skill_remap=skill_remap,
    )
    node_keys = (
        "name",
        "final_name",
        "status",
        "strategy",
        "conflict_reason",
        "conflict_with",
        "resolved_parent",
        "depth",
    )
    return {
        "ok": True,
        "source": source_meta,
        "source_root": source_root or None,
        "target_parent": mount_parent,
        "excluded_nodes": sorted(excluded_set),
        "available_roots": available_roots,
        "summary": _summarize_plan(planned_nodes, planned_skills),
        "nodes": [
            {k: p[k] for k in node_keys}
            | {
                "kind": str(
                    p["payload"].get("kind") or ("leaf" if p["payload"].get("do") is not None else "selector")
                ),
                "about": str(p["payload"].get("about") or ""),
                "when": p["payload"].get("when"),
                "do": p["payload"].get("do"),
            }
            for p in planned_nodes
        ],
        "skills": [
            {k: p[k] for k in ("name", "final_name", "status", "strategy")} | {"files": sorted(p["files"])}
            for p in planned_skills
        ],
        "preview_tree": _build_preview_tree(live, planned_nodes),
        "_plan": {"nodes": planned_nodes, "skills": planned_skills},
    }


# --- 6. Atomic Git apply & program.py quarantine ---


def _write_quarantined_skill(identity: Identity, name: str, files: dict[str, str], source_label: str) -> None:
    """Atomically write imported skill files: `program.py` -> `program.proposed.py` (upstream
    promotion convention) and all other `*.py` scripts -> `*.py.proposed` (non-`.py` suffix so
    neither Python imports nor CDL `check.script` can execute quarantined code)."""
    skills_root = identity.directory / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    folder = skills_root / name
    stage = Path(tempfile.mkdtemp(prefix=f".stage-{name}-", dir=str(skills_root)))
    try:
        stage_resolved = stage.resolve()
        for rel, content in sorted(files.items()):
            safe_rel = _safe_relpath(rel)
            if _skip_skill_relpath(safe_rel):
                continue
            if safe_rel.lower() == "skill.md":
                _assert_safe_skill_md(name, content)
            dest_rel = _quarantined_skill_relpath(safe_rel)
            dest = (stage / dest_rel).resolve()
            if not dest.is_relative_to(stage_resolved):
                raise ValueError(f"path escapes skill directory: {rel!r}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        save(
            stage / "origin.json",
            {"source": "imported", "from": source_label, "time": time.time(), "evidence": "proposed"},
        )
        # Swap staged directory cleanly; unlink any stale live *.py (including symlinks) on overwrite
        if folder.is_symlink():
            folder.unlink()
        elif folder.exists():
            shutil.rmtree(folder)
        stage.rename(folder)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def apply_import(
    target_identity: Identity,
    *,
    target_tree: Tree | None = None,
    source_identity: Identity | None = None,
    source_tree: Tree | None = None,
    source_url: str | None = None,
    bundle: dict[str, Any] | None = None,
    source_root: str | None = None,
    target_parent: str | None = None,
    exclude_nodes: list[str] | set[str] | None = None,
    default_strategy: str = "skip",
    node_strategies: dict[str, str] | None = None,
    skill_strategies: dict[str, str] | None = None,
    include_skills: bool = True,
    enable_imported: bool = True,
    allow_local_url: bool = False,
) -> dict[str, Any]:
    """Apply a previewed Skill-Tree import atomically in one Git commit with L4 protection
    and `program.proposed.py` quarantine."""
    live = target_tree or Tree(target_identity)
    preview = preview_import(
        target_identity,
        target_tree=live,
        source_identity=source_identity,
        source_tree=source_tree,
        source_url=source_url,
        bundle=bundle,
        source_root=source_root,
        target_parent=target_parent,
        exclude_nodes=exclude_nodes,
        default_strategy=default_strategy,
        node_strategies=node_strategies,
        skill_strategies=skill_strategies,
        include_skills=include_skills,
        allow_local_url=allow_local_url,
    )
    plan = preview.pop("_plan")
    source_label = str((preview.get("source") or {}).get("label") or "import")
    applied: dict[str, list[str]] = {
        k: []
        for k in (
            "nodes_added",
            "nodes_updated",
            "nodes_renamed",
            "nodes_skipped",
            "nodes_protected",
            "skills_added",
            "skills_updated",
            "skills_renamed",
            "skills_skipped",
        )
    }

    mutations = [
        p
        for p in plan["nodes"]
        if p["status"] == "add" or (p["status"] == "conflict" and p["strategy"] in ("rename", "theirs"))
    ]
    if mutations:
        with live.batch(f"import skill tree from {source_label}", author="owner"):
            for p in plan["nodes"]:
                status, strat, final_name, payload = (
                    p["status"],
                    p["strategy"],
                    p["final_name"],
                    p["payload"],
                )
                if status == "protected":
                    applied["nodes_protected"].append(p["name"])
                elif status in ("same", "excluded") or (status == "conflict" and strat == "skip"):
                    applied["nodes_skipped"].append(p["name"])
                elif status == "add" or strat == "rename":
                    live.add(
                        final_name,
                        payload.get("when"),
                        payload.get("do"),
                        parent=p["resolved_parent"],
                        order=payload.get("order"),
                        about=str(payload.get("about") or ""),
                        kind=payload.get("kind"),
                        policy=payload.get("policy"),
                        decorator=payload.get("decorator"),
                        invariant="soft",
                        authority="owner",
                        evidence="proposed",
                        origin={"source": "imported", "from": source_label},
                    )
                    if not enable_imported:
                        live.enable(final_name, False, authority="owner")
                    applied["nodes_renamed" if strat == "rename" else "nodes_added"].append(final_name)
                elif strat == "theirs":
                    existing_cur = live.node(final_name)
                    if existing_cur is None:
                        raise ValueError(f"no node {final_name!r}")
                    inferred_kind = payload.get("kind") or ("leaf" if payload.get("do") is not None else "selector")
                    need_move = bool(
                        p["resolved_parent"]
                        and (existing_cur.get("parent") != p["resolved_parent"] or p.get("force_reorder"))
                    )
                    updated = _canonical_node_payload(existing_cur)
                    if need_move:
                        eff_parent, eff_order = live._resolve_parent_and_order(
                            parent=p["resolved_parent"],
                            before=None,
                            after=None,
                            order=None,
                            do=payload.get("do"),
                            authority="owner",
                            exclude=final_name,
                        )
                        updated["parent"] = eff_parent
                        updated["order"] = eff_order
                    updated["about"] = str(payload.get("about") or "").strip() or final_name
                    updated["kind"] = inferred_kind
                    if inferred_kind == "parallel":
                        updated["policy"] = payload.get("policy") or "collect"
                    else:
                        updated.pop("policy", None)
                    updated["when"] = check_condition(payload.get("when") or {"always": True})
                    if payload.get("do") is not None:
                        updated["do"] = check_answer(payload["do"])
                    else:
                        updated.pop("do", None)
                    if payload.get("decorator") is not None:
                        updated["decorator"] = check_decorator(payload["decorator"])
                    else:
                        updated.pop("decorator", None)
                    updated["enabled"] = bool(enable_imported)
                    updated.pop("stage", None)
                    updated["origin"] = {"source": "imported", "from": source_label}
                    proposed = live._raw_nodes_map()
                    proposed[final_name] = updated
                    validate_tree_invariants(proposed, authority="owner")
                    live._commit_nodes(f"replace {final_name}", author="owner", changed=[updated])
                    live._reload_from_disk()
                    applied["nodes_updated"].append(final_name)
            # Enforce full tree structural invariants (preserving any owner-disabled hard kernel nodes;
            # strict non-owner L4 safety on all imported/overwritten nodes was validated in _plan_nodes).
            validate_tree_invariants(live._raw_nodes_map(), authority="owner")
        # Persist `evidence="proposed"` in tree-stats.json for every `theirs`-overwritten node
        # (canonical declarative node files strip runtime `evidence`).
        for upd_nm in applied["nodes_updated"]:
            live.set_evidence(upd_nm, "proposed")
    else:
        for p in plan["nodes"]:
            applied["nodes_protected" if p["status"] == "protected" else "nodes_skipped"].append(p["name"])

    # Only write quarantined skill files after the Git tree batch commits cleanly (atomicity)
    for sk in plan["skills"]:
        if sk["status"] == "same" or (sk["status"] == "conflict" and sk["strategy"] == "skip"):
            applied["skills_skipped"].append(sk["name"])
            continue
        _write_quarantined_skill(target_identity, sk["final_name"], sk["files"], source_label)
        bucket = (
            "skills_added"
            if sk["status"] == "add"
            else ("skills_renamed" if sk["strategy"] == "rename" else "skills_updated")
        )
        applied[bucket].append(sk["final_name"])

    return {
        "ok": True,
        "source": preview["source"],
        "summary": preview["summary"],
        "applied": applied,
    }
