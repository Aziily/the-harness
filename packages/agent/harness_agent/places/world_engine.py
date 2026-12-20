"""Unified World Engine: ontology-consistent state graph, local-rule collision engine,
resident agent embodiment, observation watermarks, and SSOT read-only snapshots.

Pure Python 3.11+ standard library. Unifies personal folder workspaces (`FolderPlace`)
and shared local spaces (`CommonsSpace`) into a single reality-consistent world model:

- Every entity (`agent:<id>`, `file:<place>:<relpath>`, `quality:<place>`,
  `room:<slug>`, `shared_file:<path>`, `board:<item_id>`) is grounded in real disk/runtime
  state with a monotonic world `version` and deterministic `content_hash` (strict raw-byte
  SHA-256 for files so Windows CRLF/LF bytes are never silently re-encoded).
- Local rules (`file_to_quality`, `quality_to_board`, `peer_co_observation`,
  `boundary_guard`) and attribute dependencies close over each logical write wave.
- Multiple `Life` instances attached to the same `CommonsSpace` share one `WorldEngine`
  instance, enabling genuine multi-agent causal propagation without fake rooms or scripts.
- `snapshot(agent_id=None)` exposes a single-source-of-truth read-only view for backend,
  desktop GUI, TUI, and CLI without leaking secrets or private file contents.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import wraps
from pathlib import Path
from typing import Any

from harness.sdk import atomic_read_text, atomic_write, file_lock

WORLD_SCHEMA = "world-v1"
WORLD_STATE_FILENAME = "world-state.json"
DEFAULT_MAX_CASCADE_EVENTS = 16
MAX_RECENT_COLLISIONS = 64
MAX_EVENT_LOG = 256
VALID_QUALITY_STATUSES = frozenset({"pass", "fail", "stale", "unknown"})


def bytes_sha256(raw: bytes) -> str:
    """Return lowercase SHA-256 hex digest of raw bytes."""
    return hashlib.sha256(raw).hexdigest()


def raw_bytes_sha256(path: Path) -> tuple[bytes, str]:
    """Read raw file bytes directly without newline translation and return `(raw, sha256)`."""
    raw = path.read_bytes()
    return raw, hashlib.sha256(raw).hexdigest()


def canonical_entity_hash(payload: Any) -> str:
    """Return a deterministic 24-hex SHA-256 hash of a structured payload."""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def normalize_quality_status(raw: Any) -> str:
    """Normalize check/test status tokens into `pass`, `fail`, `stale`, or `unknown`."""
    low = str(raw or "").strip().lower()
    if low in ("pass", "passed", "ok", "done", "success", "succeeded", "green"):
        return "pass"
    if low in ("fail", "failed", "error", "errored", "timeout", "red"):
        return "fail"
    if low in ("stale", "dirty", "outdated", "modified"):
        return "stale"
    return "unknown"


def validate_relative_path(rel_path: str, *, root: Path | None = None) -> tuple[bool, str, Path | None]:
    """Validate that `rel_path` is a safe relative path contained strictly within `root` (if given).

    Fail-closed against NUL bytes, drive specifiers, `..` traversal, control chars,
    and symlink escapes outside `root`.
    """
    raw = str(rel_path or "").strip()
    if not raw or "\x00" in raw:
        return False, "empty_or_nul_path", None
    norm = raw.replace("\\", "/")
    if norm.startswith("/") or ":" in norm:
        return False, "absolute_or_drive_path", None
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return False, "empty_path", None
    if any(p in (".", "..") or any(ord(ch) < 32 for ch in p) for p in parts):
        return False, "path_traversal", None
    clean = "/".join(parts)
    if len(clean) > 400:
        return False, "path_too_long", None
    if root is None:
        return True, clean, None
    try:
        base = root.resolve()
        candidate = (base / clean).resolve()
        candidate.relative_to(base)
    except (OSError, ValueError):
        return False, "path_escapes_root", None
    return True, clean, candidate


@dataclass
class WorldEntity:
    """One ontology-consistent entity in the unified world state graph."""

    entity_id: str
    kind: str
    source: str = ""
    version: int = 0
    content_hash: str = ""
    place: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "kind": self.kind,
            "source": self.source,
            "version": int(self.version),
            "content_hash": self.content_hash,
            "place": self.place,
            "data": deepcopy(self.data),
            "updated_at": float(self.updated_at),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> WorldEntity | None:
        if not isinstance(raw, dict):
            return None
        eid = str(raw.get("entity_id") or "").strip()
        kind = str(raw.get("kind") or "").strip()
        if not eid or not kind:
            return None
        return cls(
            entity_id=eid,
            kind=kind,
            source=str(raw.get("source") or ""),
            version=max(0, int(raw.get("version") or 0)),
            content_hash=str(raw.get("content_hash") or ""),
            place=str(raw.get("place") or ""),
            data=deepcopy(raw.get("data")) if isinstance(raw.get("data"), dict) else {},
            updated_at=float(raw.get("updated_at") or 0.0),
        )


@dataclass
class LocalRule:
    """Declarative local collision rule executed deterministically by `WorldEngine.step_rules()`."""

    name: str
    triggers: tuple[str, ...]
    handler: Callable[[WorldEngine, dict[str, Any]], list[dict[str, Any]]]
    description: str = ""
    enabled: bool = True

    def matches(self, event_kind: str) -> bool:
        if not self.enabled:
            return False
        return "*" in self.triggers or event_kind in self.triggers


@dataclass
class WorldState:
    """In-memory and persistable state backing `WorldEngine`."""

    version: int = 0
    entities: dict[str, WorldEntity] = field(default_factory=dict)
    watermarks: dict[str, int] = field(default_factory=dict)
    recent_collisions: list[dict[str, Any]] = field(default_factory=list)
    event_log: list[dict[str, Any]] = field(default_factory=list)
    cascade_truncations: int = 0
    history: list[dict] = field(default_factory=list)
    boundary_refusals: int = 0

    def to_persisted_dict(self) -> dict[str, Any]:
        return {
            "schema": WORLD_SCHEMA,
            "version": int(self.version),
            "watermarks": {str(k): max(0, int(v)) for k, v in sorted(self.watermarks.items())},
            "entities": {eid: ent.to_dict() for eid, ent in sorted(self.entities.items())},
            "recent_collisions": [deepcopy(c) for c in self.recent_collisions[-MAX_RECENT_COLLISIONS:]],
            "cascade_truncations": int(self.cascade_truncations),
            "history": self.history,
            "event_log": self.event_log[-MAX_EVENT_LOG:],
            "boundary_refusals": int(self.boundary_refusals),
        }

    @classmethod
    def from_persisted_dict(cls, raw: dict[str, Any]) -> WorldState:
        st = cls()
        if not isinstance(raw, dict):
            return st
        st.version = max(0, int(raw.get("version") or 0))
        wm = raw.get("watermarks")
        if isinstance(wm, dict):
            for k, v in wm.items():
                key = str(k or "").strip()
                if key:
                    try:
                        st.watermarks[key] = max(0, int(v))
                    except (TypeError, ValueError):
                        continue
        ents = raw.get("entities")
        if isinstance(ents, dict):
            for erow in ents.values():
                ent = WorldEntity.from_dict(erow)
                if ent is not None:
                    st.entities[ent.entity_id] = ent
        colls = raw.get("recent_collisions")
        if isinstance(colls, list):
            st.recent_collisions = [deepcopy(c) for c in colls if isinstance(c, dict)][-MAX_RECENT_COLLISIONS:]
        st.cascade_truncations = max(0, int(raw.get("cascade_truncations") or 0))
        st.history = list(raw.get("history") or ())
        st.event_log = list(raw.get("event_log") or ())[-MAX_EVENT_LOG:]
        if not st.history and st.version:
            # Pre-journal snapshots provide one baseline, not invented past events.
            st.history.append({
                "version": st.version, "ts": max((e.updated_at for e in st.entities.values()), default=0),
                "events": [], "participants": [],
                "agents": {k[6:]: deepcopy(e.data) for k, e in st.entities.items() if k.startswith("agent:")},
            })
        st.boundary_refusals = max(0, int(raw.get("boundary_refusals") or 0))
        return st


# ---------------------------------------------------------------------------
# Built-in declarative local collision rules (Dwarf Fortress Emergence Core)
# ---------------------------------------------------------------------------


def _rule_file_to_quality(engine: WorldEngine, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Map real file hash changes to `quality:<place>` staleness, and check receipts to quality updates."""
    kind = str(event.get("kind") or "")
    place = str(event.get("place") or "").strip()
    if not place:
        return []
    actor = str(event.get("actor") or "").strip()
    qid = f"quality:{place}"

    if kind in ("world.file_changed", "world.shared_file_changed"):
        files = list(event.get("files") or ())
        if not files and event.get("path"):
            files = [str(event["path"])]
        if not files:
            return []
        existing = engine.get_entity(qid)
        prev_status = str(existing.data.get("status") or "unknown") if existing is not None else "unknown"
        prev_git = deepcopy(existing.data.get("git")) if (existing and isinstance(existing.data.get("git"), dict)) else None
        git_info = event.get("git") if isinstance(event.get("git"), dict) else prev_git
        q_data: dict[str, Any] = {
            "place": place,
            "status": "stale",
            "previous_status": prev_status,
            "summary": f"files changed: {', '.join(files[:5])}"[:240],
            "stale_files": files[:20],
            "exit_code": existing.data.get("exit_code") if existing is not None else None,
            "command": existing.data.get("command", "") if existing is not None else "",
            **({"git": deepcopy(git_info)} if git_info else {}),
        }
        ent, _ = engine._ingest_entity(
            qid,
            "quality",
            source=f"rule:file_to_quality:{place}",
            place=place,
            data=q_data,
            # Another edit of the same shared path may leave the stale payload
            # unchanged. Its version must still exceed earlier read cursors.
            force_bump=kind == "world.shared_file_changed",
        )
        return [
            {
                "kind": "world.rule.quality_stale",
                "rule": "file_to_quality",
                "place": place,
                "entity_id": qid,
                "subject_id": qid,
                "status": "stale",
                "previous_status": prev_status,
                "files": files[:20],
                "actor": actor,
                "version": ent.version,
                "world_seq": ent.version,
                "world_state_hash": ent.content_hash,
                "mediated": True,
                "rule_cascade": True,
            }
        ]

    if kind == "world.check_recorded":
        status = normalize_quality_status(event.get("status"))
        prev_status = str(event.get("previous_status") or "unknown")
        summary = str(event.get("summary") or "")[:240]
        ent = engine.get_entity(qid)
        ver = ent.version if ent is not None else engine.version
        shash = ent.content_hash if ent is not None else canonical_entity_hash({"qid": qid, "status": status})
        return [
            {
                "kind": "world.rule.quality_changed",
                "rule": "file_to_quality",
                "place": place,
                "entity_id": qid,
                "subject_id": qid,
                "status": status,
                "previous_status": prev_status,
                "summary": summary,
                "exit_code": event.get("exit_code"),
                "board_id": event.get("board_id"),
                "target_item": event.get("target_item"),
                "actor": actor,
                "version": ver,
                "world_seq": ver,
                "world_state_hash": shash,
                "mediated": True,
                "rule_cascade": True,
            }
        ]
    return []


def _board_item_matches_place(ent: WorldEntity, place: str, *, board_id: str | None = None, target_item: str | None = None) -> bool:
    data = ent.data if isinstance(ent.data, dict) else {}
    item_board = str(data.get("board_id") or "default").strip()
    item_id = str(data.get("item_id") or "").strip()
    if board_id and item_board != str(board_id).strip():
        return False
    if target_item:
        return item_id == str(target_item).strip()
    payload = data.get("entry") if isinstance(data.get("entry"), dict) else data
    candidates = {
        str(payload.get("place") or "").strip(),
        str(payload.get("target") or "").strip(),
        str(payload.get("project") or "").strip(),
        str(data.get("place") or "").strip(),
        item_id,
    }
    return bool(place and place in candidates)


def _rule_quality_to_board(engine: WorldEngine, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Collide quality transitions (`pass`/`fail`/`stale`) onto linked Commons board items using CAS.

    Updates ONLY the objective `verification` state on matching board items—never overrides
    agent task ownership or makes decisions on any agent's behalf.
    """
    kind = str(event.get("kind") or "")
    if kind not in ("world.rule.quality_stale", "world.rule.quality_changed"):
        return []
    place = str(event.get("place") or "").strip()
    status = normalize_quality_status(event.get("status"))
    if not place or status not in ("pass", "fail", "stale"):
        return []
    target_board = str(event.get("board_id") or "").strip() or None
    target_item = str(event.get("target_item") or "").strip() or None
    summary = str(event.get("summary") or "")[:200]
    actor = str(event.get("actor") or "").strip()

    board_entities = [
        ent for ent in engine.list_entities(kind="board")
        if _board_item_matches_place(ent, place, board_id=target_board, target_item=target_item)
    ]
    produced: list[dict[str, Any]] = []
    for ent in board_entities:
        data = deepcopy(ent.data)
        item_board = str(data.get("board_id") or "default")
        item_id = str(data.get("item_id") or ent.entity_id.split(":", 1)[-1])
        entry_payload = dict(data.get("entry")) if isinstance(data.get("entry"), dict) else {}
        prev_verif = str(entry_payload.get("verification") or data.get("verification") or "")
        if prev_verif == status and entry_payload.get("verification_summary", "") == summary:
            continue

        board_ver = int(data.get("board_version") or 0)
        cas_ok = True
        commons = engine.commons_space
        if commons is not None and hasattr(commons, "read_board") and hasattr(commons, "update_board"):
            cas_ok = False
            for _attempt in range(2):
                snap = commons.read_board(item_board)
                cur_ver = int(snap.get("version") or 0)
                cur_entries = snap.get("entries") if isinstance(snap.get("entries"), dict) else {}
                if item_id not in cur_entries:
                    break
                res = commons.update_board(
                    item_board,
                    actor_id=f"world:{actor}" if actor else "world:rule",
                    actor_name="World Engine",
                    expected_version=cur_ver,
                    updates={
                        item_id: {
                            "verification": status,
                            "verification_place": place,
                            "verification_summary": summary,
                            "verification_world_version": engine.version,
                        }
                    },
                    _from_world_rule=True,
                )
                if res.get("ok"):
                    board_ver = int(res.get("version") or cur_ver + 1)
                    updated_entries = res.get("entries") if isinstance(res.get("entries"), dict) else {}
                    if isinstance(updated_entries.get(item_id), dict):
                        entry_payload = deepcopy(updated_entries[item_id])
                    cas_ok = True
                    break
                if res.get("reason") != "version_mismatch":
                    break
        if not cas_ok:
            continue

        entry_payload["verification"] = status
        entry_payload["verification_place"] = place
        entry_payload["verification_summary"] = summary
        data["verification"] = status
        data["board_version"] = board_ver
        data["entry"] = entry_payload
        updated_ent, _meta = engine.upsert_entity(
            ent.entity_id,
            "board",
            source=ent.source or f"commons:board:{item_board}",
            place="commons",
            data=data,
        )
        produced.append(
            {
                "kind": "world.rule.board_collided",
                "rule": "quality_to_board",
                "place": "commons",
                "source_place": place,
                "board_id": item_board,
                "item_id": item_id,
                "entity_id": updated_ent.entity_id,
                "subject_id": updated_ent.entity_id,
                "verification": status,
                "previous_verification": prev_verif,
                "board_version": board_ver,
                "actor": actor,
                "version": updated_ent.version,
                "world_seq": updated_ent.version,
                "world_state_hash": updated_ent.content_hash,
                "mediated": True,
                "rule_cascade": True,
            }
        )
    return produced


# Links can occur in titles, summaries and previews, including Markdown and HTML.
# Keep visible labels and relative shared-file names such as notes/roadmap.md.
_TOPIC_URL_START = re.compile(
    r"https?://|www\.|(?<!\w)/|(?<![\w.-])(?:[\w-]+\.)+[a-z]{2,}/",
    re.IGNORECASE,
)


def _without_topic_urls(text: str) -> str:
    """Keep visible text even when Markdown links are adjacent."""
    parts = []
    pos = 0
    while match := _TOPIC_URL_START.search(text, pos):
        parts.append(text[pos:match.start()])
        pos = match.end()
        # Parentheses in paths and array indices in queries belong to the URL.
        # An unmatched closer ends the link, e.g. [info](.../Topic_(Blog))[next].
        closers = []
        while pos < len(text):
            ch = text[pos]
            if ch.isspace() or ch in """<>"'，。；）】、！？：”’""":
                break
            if ch in "([":
                closers.append(")" if ch == "(" else "]")
            elif ch in ")]" and (not closers or closers.pop() != ch):
                break
            pos += 1
    parts.append(text[pos:])
    return " ".join(parts)


def _extract_topic_tokens(text: str) -> set[str]:
    """Extract lowercase alphanumeric/CJK topic tokens (>= 3 chars) for objective overlap matching."""
    raw = _without_topic_urls(str(text or "")).lower()
    tokens: set[str] = set()
    buf: list[str] = []
    for ch in raw:
        if ch.isalnum() or ch in ("_", "-"):
            buf.append(ch)
        else:
            if len(buf) >= 3:
                tokens.add("".join(buf))
            buf.clear()
    if len(buf) >= 3:
        tokens.add("".join(buf))
    # Drop ultra-common stopwords.
    tokens -= {"the", "and", "for", "with", "from", "that", "this", "into", "about", "http", "https", "www", "com"}
    return tokens


def _rule_shared_file_to_artifact(engine: WorldEngine, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Track cross-agent edits on shared files and emit `world.rule.artifact_collided`."""
    if str(event.get("kind") or "") != "world.shared_file_changed":
        return []
    path = str(event.get("path") or "").strip()
    if not path:
        return []
    actor = str(event.get("actor") or "").strip()
    op = str(event.get("op") or "write").strip()
    eid = f"artifact:{path}"
    existing = engine.get_entity(eid)
    prev_data = dict(existing.data) if existing is not None else {}
    authors: list[str] = [str(a) for a in (prev_data.get("authors") or ()) if str(a).strip()]
    if actor and actor not in authors:
        authors.append(actor)
    edit_count = int(prev_data.get("edit_count") or 0) + 1
    ent, meta = engine._ingest_entity(
        eid,
        "artifact",
        source="rule:shared_file_to_artifact",
        place="commons",
        data={
            "path": path,
            "op": op,
            "sha256": str(event.get("sha256") or ""),
            "last_actor": actor,
            "authors": authors[-12:],
            "multi_author": len(authors) > 1,
            "edit_count": edit_count,
        },
    )
    if not meta.get("changed"):
        return []
    return [
        {
            "kind": "world.rule.artifact_collided",
            "rule": "shared_file_to_artifact",
            "place": "commons",
            "entity_id": eid,
            "subject_id": eid,
            "path": path,
            "op": op,
            "actor": actor,
            "authors": authors[-12:],
            "multi_author": len(authors) > 1,
            "edit_count": edit_count,
            "version": ent.version,
            "world_seq": ent.version,
            "world_state_hash": ent.content_hash,
            "mediated": True,
            "rule_cascade": True,
        }
    ]


def _rule_feed_to_topic(engine: WorldEngine, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Collide newly ingested world feed items against existing world entities (boards, shared files, rooms)."""
    if str(event.get("kind") or "") != "world.feed_ingested":
        return []
    eid = str(event.get("entity_id") or "").strip()
    title = str(event.get("title") or "").strip()
    summary = str(event.get("summary") or "").strip()
    if not eid or not title:
        return []
    item_tokens = _extract_topic_tokens(f"{title} {summary}")
    related: list[str] = []
    if item_tokens:
        for cand_kind in ("board", "shared_file", "artifact", "room"):
            for ent in engine.list_entities(kind=cand_kind):
                cand_text = " ".join(
                    str(ent.data.get(k) or "")
                    for k in ("path", "item_id", "title", "room", "slug", "last_preview", "board_id")
                )
                if item_tokens & _extract_topic_tokens(cand_text):
                    related.append(ent.entity_id)
                    if len(related) >= 6:
                        break
            if len(related) >= 6:
                break
    ev_ver = int(event.get("version") or engine.version)
    return [
        {
            "kind": "world.rule.world_signal",
            "rule": "feed_to_topic",
            "place": str(event.get("place") or "commons"),
            "entity_id": eid,
            "subject_id": eid,
            "feed_id": str(event.get("feed_id") or ""),
            "feed_title": str(event.get("feed_title") or ""),
            "title": title[:160],
            "url": str(event.get("url") or "")[:240],
            "related_entities": related,
            "actor": str(event.get("actor") or ""),
            "version": ev_ver,
            "world_seq": ev_ver,
            "world_state_hash": str(event.get("world_state_hash") or canonical_entity_hash({"eid": eid, "related": related})),
            "mediated": True,
            "rule_cascade": True,
        }
    ]


def _rule_room_activity_to_presence(engine: WorldEngine, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Surface real ambient shared-room activity as `world.rule.room_active`."""
    kind = str(event.get("kind") or "")
    if kind != "world.room_updated":
        return []
    room = str(event.get("room") or "").strip()
    if not room:
        return []
    actor = str(event.get("actor") or "").strip()
    ev_ver = int(event.get("version") or engine.version)
    eid = f"room:{room}"
    return [
        {
            "kind": "world.rule.room_active",
            "rule": "room_activity_to_presence",
            "place": "commons",
            "room": room,
            "seq": event.get("seq"),
            "message_id": event.get("message_id", ""),
            "entity_id": eid,
            "subject_id": eid,
            "source_kind": kind,
            "actor": actor,
            "version": ev_ver,
            "world_seq": ev_ver,
            "world_state_hash": str(event.get("world_state_hash") or canonical_entity_hash({"room": room, "ver": ev_ver})),
            "mediated": True,
            "rule_cascade": True,
        }
    ]


def _rule_peer_co_observation(engine: WorldEngine, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Compute peers in the shared causal cone whose observation watermark lags behind this state change.

    Skips peers whose `observed_version >= event_version` and preserves mediated self-origin
    metadata so `SelfWakeNoveltyGuard` can distinguish novel rule mediation from echo loops.
    """
    kind = str(event.get("kind") or "")
    if kind in ("world.peer_observed", "world.boundary_refused"):
        return []
    ev_ver = int(event.get("version") or engine.version)
    actor = str(event.get("actor") or "").strip()
    place = str(event.get("place") or "").strip()
    entity_id = str(event.get("entity_id") or "").strip()

    targets: list[str] = []
    skipped_superseded: list[str] = []
    for ent in engine.list_entities(kind="agent"):
        aid = str(ent.data.get("id") or ent.entity_id.split(":", 1)[-1]).strip()
        if not aid:
            continue
        if actor and aid == actor:
            continue
        wm = engine.watermark_for(aid)
        if wm >= ev_ver > 0:
            skipped_superseded.append(aid)
            continue
        targets.append(aid)

    if not targets:
        return []
    return [
        {
            "kind": "world.peer_observed",
            "rule": "peer_co_observation",
            "place": place or "commons",
            "entity_id": entity_id or f"world:{place or 'commons'}",
            "subject_id": entity_id or f"world:{place or 'commons'}",
            "source_event_kind": kind,
            "actor": actor,
            "target_agents": targets,
            "skipped_superseded": skipped_superseded,
            "version": ev_ver,
            "world_seq": ev_ver,
            "world_state_hash": str(event.get("world_state_hash") or canonical_entity_hash({
                "kind": kind,
                "entity_id": entity_id,
                "place": place,
                "status": event.get("status") or event.get("verification") or "",
            })),
            "mediated": True,
            "rule_cascade": True,
            **({"room": event["room"]} if event.get("room") else {}),
            **({"board_id": event["board_id"]} if event.get("board_id") else {}),
            **({"item_id": event["item_id"]} if event.get("item_id") else {}),
            **({"verification": event["verification"]} if event.get("verification") else {}),
            **({"status": event["status"]} if event.get("status") else {}),
        }
    ]


def _rule_boundary_guard(engine: WorldEngine, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Fail-closed guard separating internal world rules from out-of-bounds or unauthorized external writes."""
    kind = str(event.get("kind") or "")
    if kind != "world.write_attempt":
        return []
    authorized = bool(event.get("authorized", True))
    raw_path = str(event.get("path") or "")
    raw_root = event.get("root")
    root_path = Path(raw_root) if raw_root else None
    place = str(event.get("place") or "").strip()
    actor = str(event.get("actor") or "").strip()

    reason = ""
    if not authorized:
        reason = "unauthorized_write"
    elif raw_path:
        ok, err_or_clean, _resolved = validate_relative_path(raw_path, root=root_path)
        if not ok:
            reason = err_or_clean
    if not reason:
        return []

    engine.record_boundary_refusal()
    return [
        {
            "kind": "world.boundary_refused",
            "rule": "boundary_guard",
            "place": place,
            "entity_id": f"boundary:{place or 'world'}",
            "subject_id": f"boundary:{place or 'world'}",
            "action": str(event.get("action") or "write"),
            "path": raw_path[:240],
            "reason": reason,
            "refused": True,
            "actor": actor,
            "version": engine.version,
            "world_seq": engine.version,
            "world_state_hash": canonical_entity_hash({"reason": reason, "path": raw_path[:120], "place": place}),
            "mediated": True,
            "rule_cascade": True,
        }
    ]


def _is_commons_echo(agent_id: str, event: dict[str, Any]) -> bool:
    """Direct consequences of one's own Commons post/edit are already known.

    Keep the log and global read cursor intact: a previous peer event on the
    same entity can still be unread. Other consequences (e.g. checks) are novel.
    """
    return (
        bool(agent_id)
        and event.get("place") == "commons"
        and event.get("actor") == agent_id
        and event.get("kind") in (
            "world.rule.room_active",
            "world.rule.artifact_collided",
            "world.rule.quality_stale",
        )
    )


@dataclass
class _Wave:
    """One serialized input and all its consequences share a logical instant."""

    ts: float
    start: int
    events: list[dict] = field(default_factory=list)
    agents: dict[str, dict | None] = field(default_factory=dict)
    participants: set[str] = field(default_factory=set)
    notifications: list[dict] = field(default_factory=list)

    def seal(self, state: WorldState) -> None:
        """Publish one ACK cursor after all rewrites, even for nested rules."""
        # Notifications and method results reference the same staged events.
        # Preserve the fact's revision separately from the resumable cursor.
        for event in self.events:
            event.update(source_version=event["version"], version=state.version, world_seq=state.version)
        state.event_log.extend(deepcopy(self.notifications))
        for ev in self.notifications:
            if ev["kind"].startswith("world.rule.") or ev["kind"] == "world.boundary_refused":
                state.recent_collisions.append({
                    k: ev[k] for k in ("event_id", "kind", "rule", "place", "entity_id",
                                       "version", "world_seq", "source_version", "time",
                                       "status", "verification", "reason") if k in ev
                })
        del state.event_log[:-MAX_EVENT_LOG]
        del state.recent_collisions[:-MAX_RECENT_COLLISIONS]


def _atomic(method):
    """Commit a public mutation once, then deliver callbacks outside the lock."""
    @wraps(method)
    def run(self, *args, **kwargs):
        with self._lock:
            if self._wave is not None:
                return method(self, *args, **kwargs)
            ts = kwargs.get("timestamp")
            seed = args[0] if args else kwargs.get("seed_event")
            if seed is None:
                seed = kwargs.get("trigger_event")
            if isinstance(seed, dict):
                ts = seed.get("ts", seed.get("time"))
            now = float(self.clock() if ts is None else ts)
            if not math.isfinite(now):
                raise ValueError("world time must be finite")
            # A single resumable version cursor requires nondecreasing commit
            # times. Late inputs retain their source time but never backdate state.
            history = self._state.history
            committed = len(history)
            wave = _Wave(max(now, history[-1]["ts"] if history else 0.0), self._state.version)
            # Entities are replaced, never mutated. Stage only the mutable
            # indexes so a failed rewrite can't publish half of a time slice.
            before = self._state
            previous_event_seq = self._event_seq
            self._state = replace(
                before, entities=before.entities.copy(), watermarks=before.watermarks.copy(),
                event_log=before.event_log.copy(), recent_collisions=before.recent_collisions.copy(),
            )
            self._wave = wave
            try:
                result = method(self, *args, **kwargs)
                changed = self._state.version != wave.start
                if changed:
                    wave.seal(self._state)
                # ACKs may add a timestamped agent snapshot at the same cursor.
                # Replay applies snapshots in append order, even below its lower bound.
                if changed or wave.agents:
                    history.append({
                        "ts": wave.ts, "version": self._state.version,
                        "events": deepcopy(wave.events), "agents": wave.agents,
                        "participants": sorted(wave.participants),
                    })
                if changed or self._state.watermarks != before.watermarks:
                    self._wave = None
                    self._save_unlocked()
            except BaseException:
                del history[committed:]
                self._state = before
                self._event_seq = previous_event_seq
                raise
            finally:
                self._wave = None
        self._notify_subscribers(wave.notifications)
        return result
    return run


class _AttributeClosure:
    """Semi-naive propagation: visit each outgoing edge once for this fact.

    Entities declare incoming dependencies in data['depends_on']. A diamond
    records both stale edges but only one unread fact. No identifiers, types
    or versions decide how a dependent is rewritten.
    """

    def __init__(self, engine: WorldEngine, seed: dict):
        self.engine = engine
        self.actor = str(seed.get("actor") or "").strip()
        self.place = str(seed.get("place") or "")
        self.now = engine._wave.ts
        self.root = str(seed.get("entity_id") or "")
        self.origin = f"agent:{self.actor}" if self.actor else self.root
        self.expanded: set[str] = set()
        self.counted: set[str] = set()
        self.dependents: dict[str, list[str]] = {}
        for ent in engine._state.entities.values():
            deps = ent.data.get("depends_on", ())
            if isinstance(deps, str):
                deps = [deps]
            if isinstance(deps, (tuple, list)):
                for source in deps:
                    self.dependents.setdefault(str(source), []).append(ent.entity_id)

    def _patch(self, eid: str, changes: dict, kind: str = "attributes_changed") -> list[dict]:
        ent = self.engine._state.entities.get(eid)
        if ent is None or all(ent.data.get(k) == v for k, v in changes.items()):
            return []
        updated, _ = self.engine.upsert_entity(
            eid, ent.kind, source=ent.source, place=ent.place, data={**ent.data, **changes},
            content_hash=ent.data.get("sha256") or "",
        )
        # Never broadcast an agent's internal attributes. The full state is
        # available only in the requested agent's trajectory snapshot.
        targets = [eid[6:]] if eid.startswith("agent:") and eid[6:] != self.actor else []
        return [{
            "kind": f"world.rule.{kind}", "entity_id": eid, "subject_id": eid,
            "actor": self.actor, "place": self.place or ent.place, "target_agents": targets,
            "changed": sorted(changes), "version": updated.version,
            "world_state_hash": updated.content_hash,
        }]

    def _propagate(self, source: str) -> list[dict]:
        if not source or source in self.expanded:
            return []
        self.expanded.add(source)
        output = []
        for eid in self.dependents.get(source, ()):
            if eid in (self.root, self.origin, source):
                continue
            ent = self.engine._state.entities.get(eid)
            if ent is None:
                continue
            stale = set(ent.data.get("stale_deps") or ())
            stale.add(source)
            changes = {"stale_deps": sorted(stale)}
            if eid not in self.counted:
                changes["unread_count"] = int(ent.data.get("unread_count", 0)) + 1
                self.counted.add(eid)
            output.extend(self._patch(eid, changes))
        return output

    def _load(self, ent: WorldEntity, cost: float) -> dict:
        data = ent.data
        elapsed = max(0.0, self.now - float(data.get("load_at", ent.updated_at)))
        tau = float(data.get("load_tau", 60.0))
        if not math.isfinite(tau) or tau <= 0:
            raise ValueError("load_tau must be finite and positive")
        load = float(data.get("load", 0)) * math.exp(-elapsed / tau) + cost
        return {"load": load, "load_at": self.now, "busy": load >= float(data.get("busy_threshold", 1))}

    def _tick(self) -> list[dict]:
        output = []
        for ent in list(self.engine._state.entities.values()):
            data = ent.data
            changes = {}
            if "load" in data:
                changes.update(self._load(ent, 0))
            if data.get("deadline") is not None:
                changes["timed_out"] = self.now >= float(data["deadline"])
            if changes:
                output.extend(self._patch(ent.entity_id, changes))
        return output

    def apply(self, _engine: WorldEngine, event: dict) -> list[dict]:
        kind = event.get("kind")
        eid = str(event.get("entity_id") or "")
        if kind == "world.peer_observed":
            return []
        if kind == "world.clock":
            return self._tick()
        actor_id = f"agent:{self.actor}" if self.actor else eid
        if kind == "world.conflict":
            other = str(event.get("other_actor") or "").strip()
            conflict = {k: event.get(k) for k in (
                "entity_id", "actor", "other_actor", "expected_version", "actual_version",
            )}
            output = []
            for key in dict.fromkeys((eid, actor_id, f"agent:{other}")):
                output.extend(self._patch(key, {"conflict": conflict}, "conflict"))
            return output
        if kind == "world.boundary_refused" and self.actor:
            denials = self.engine._state.entities.get(actor_id)
            count = int(denials.data.get("boundary_refusals", 0)) if denials else 0
            return self._patch(actor_id, {"boundary_refusals": count + 1})
        output = []
        if kind in ("world.action", "world.room_updated", "world.shared_file_changed"):
            # A missing actor must not turn an invalid action into a receipt.
            cost = float(event.get("cost", 1))
            if not math.isfinite(cost) or cost < 0:
                raise ValueError("cost must be finite and nonnegative")
            actor = self.engine._state.entities.get(actor_id)
            if actor and (self.actor or kind == "world.action"):
                output.extend(self._patch(actor_id, self._load(actor, cost)))
        if kind != "world.write_attempt":
            output.extend(self._propagate(eid))
            if kind == "world.file_changed":
                for path in event.get("files", ()):
                    output.extend(self._propagate(f"file:{self.place}:{path}"))
        return output


class WorldEngine:
    """Ontology-consistent unified state world + declarative local-rule collision engine."""

    def __init__(
        self,
        state_path: Path | str | None = None,
        *,
        clock=time.time,
        max_cascade_events: int = DEFAULT_MAX_CASCADE_EVENTS,
        commons_space=None,
    ) -> None:
        self.state_path: Path | None = Path(state_path) if state_path is not None else None
        self.clock = clock
        self._wave: _Wave | None = None
        self.max_cascade_events = max(1, int(max_cascade_events))
        self.commons_space = commons_space
        self._lock = threading.RLock()
        self._state = WorldState()
        self._rules: dict[str, LocalRule] = {}
        self._subscribers: dict[str, Callable[[dict[str, Any]], None]] = {}
        self._event_seq = 0
        self._register_default_rules()
        self._builtins = tuple(r.handler for r in self._rules.values())
        self._load()

    def _register_default_rules(self) -> None:
        self.register_rule(
            LocalRule(
                name="file_to_quality",
                triggers=("world.file_changed", "world.shared_file_changed", "world.check_recorded"),
                handler=_rule_file_to_quality,
                description="Mark quality stale on real file hash changes and emit quality_changed on check receipts.",
            )
        )
        self.register_rule(
            LocalRule(
                name="quality_to_board",
                triggers=("world.rule.quality_stale", "world.rule.quality_changed"),
                handler=_rule_quality_to_board,
                description="Collide quality transitions onto linked Commons board items via optimistic CAS.",
            )
        )
        self.register_rule(
            LocalRule(
                name="shared_file_to_artifact",
                triggers=("world.shared_file_changed",),
                handler=_rule_shared_file_to_artifact,
                description="Track cross-agent shared artifact edits and emit artifact_collided transitions.",
            )
        )
        self.register_rule(
            LocalRule(
                name="feed_to_topic",
                triggers=("world.feed_ingested",),
                handler=_rule_feed_to_topic,
                description="Match newly ingested world feed items against active boards, rooms, and shared files.",
            )
        )
        self.register_rule(
            LocalRule(
                name="room_activity_to_presence",
                triggers=("world.room_updated",),
                handler=_rule_room_activity_to_presence,
                description="Surface real shared-room activity as ambient room_active signals.",
            )
        )
        self.register_rule(
            LocalRule(
                name="peer_co_observation",
                triggers=(
                    "world.room_updated",
                    "world.shared_file_changed",
                    "world.board_synced",
                    "world.agent_updated",
                    "world.rule.quality_stale",
                    "world.rule.quality_changed",
                    "world.rule.board_collided",
                    "world.rule.artifact_collided",
                    "world.rule.world_signal",
                    "world.rule.room_active",
                ),
                handler=_rule_peer_co_observation,
                description="Notify co-located peers whose observation watermark lags behind a state transition.",
            )
        )
        self.register_rule(
            LocalRule(
                name="boundary_guard",
                triggers=("world.write_attempt",),
                handler=_rule_boundary_guard,
                description="Fail-closed refusal for out-of-bounds paths or unauthorized external write attempts.",
            )
        )

    # -- persistence ---------------------------------------------------------------------

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.is_file():
            return
        try:
            raw = json.loads(atomic_read_text(self.state_path))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            self._state = WorldState.from_persisted_dict(raw)

    def _save_unlocked(self) -> None:
        if self.state_path is None or self._wave is not None:
            return
        payload = json.dumps(self._state.to_persisted_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.state_path.with_suffix(self.state_path.suffix + ".lock")
        with file_lock(lock_path):
            atomic_write(self.state_path, payload)

    def save(self) -> None:
        with self._lock:
            self._save_unlocked()

    # -- rule registry & subscriptions ---------------------------------------------------

    def register_rule(self, rule: LocalRule) -> None:
        with self._lock:
            self._rules[rule.name] = rule

    def unregister_rule(self, name: str) -> bool:
        with self._lock:
            return self._rules.pop(str(name), None) is not None

    def active_rule_names(self) -> list[str]:
        with self._lock:
            return [name for name, rule in self._rules.items() if rule.enabled]

    def subscribe(self, agent_id: str, callback: Callable[[dict[str, Any]], None]) -> None:
        key = str(agent_id or "").strip()
        if not key or not callable(callback):
            return
        with self._lock:
            self._subscribers[key] = callback

    def unsubscribe(self, agent_id: str) -> None:
        key = str(agent_id or "").strip()
        if not key:
            return
        with self._lock:
            self._subscribers.pop(key, None)

    def _notify_subscribers(self, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        with self._lock:
            subs = list(self._subscribers.items())
        if not subs:
            return
        for ev in events:
            kind = str(ev.get("kind") or "")
            targets = ev.get("target_agents")
            target_set = {str(t) for t in targets} if isinstance(targets, (list, tuple, set)) else None
            for aid, cb in subs:
                if target_set is not None and aid not in target_set:
                    continue
                if kind == "world.peer_observed" and target_set is None:
                    continue
                if _is_commons_echo(aid, ev):
                    continue
                try:
                    cb(deepcopy(ev))
                except Exception:
                    logging.getLogger(__name__).exception("World notification callback failed")

    # -- core properties & entity graph --------------------------------------------------

    @property
    def version(self) -> int:
        with self._lock:
            return int(self._state.version)

    def record_boundary_refusal(self) -> None:
        with self._lock:
            self._state.boundary_refusals += 1
            self._save_unlocked()

    def get_entity(self, entity_id: str) -> WorldEntity | None:
        with self._lock:
            ent = self._state.entities.get(str(entity_id))
            return deepcopy(ent) if ent is not None else None

    def list_entities(self, kind: str | None = None, place: str | None = None) -> list[WorldEntity]:
        with self._lock:
            out: list[WorldEntity] = []
            for ent in self._state.entities.values():
                if kind is not None and ent.kind != kind:
                    continue
                if place is not None and ent.place != place:
                    continue
                out.append(deepcopy(ent))
            out.sort(key=lambda e: (e.kind, e.entity_id))
            return out

    @_atomic
    def upsert_entity(
        self,
        entity_id: str,
        kind: str,
        *,
        source: str = "",
        content_hash: str = "",
        place: str = "",
        data: dict[str, Any] | None = None,
        timestamp: float | None = None,
        force_bump: bool = False,
    ) -> tuple[WorldEntity, dict[str, Any]]:
        eid = str(entity_id or "").strip()
        ekind = str(kind or "").strip()
        if not eid or not ekind:
            raise ValueError("entity_id and kind are required")
        payload = deepcopy(data) if isinstance(data, dict) else {}
        chash = str(content_hash or "").strip() or canonical_entity_hash(payload)
        now = self._wave.ts

        with self._lock:
            existing = self._state.entities.get(eid)
            if (
                existing is not None
                and not force_bump
                and existing.kind == ekind
                and existing.source == str(source or existing.source)
                and existing.content_hash == chash
                and existing.place == str(place)
                and existing.data == payload
            ):
                return deepcopy(existing), {"ok": True, "changed": False, "version": existing.version}

            self._state.version += 1
            ver = self._state.version
            ent = WorldEntity(
                entity_id=eid,
                kind=ekind,
                source=str(source or (existing.source if existing is not None else "")),
                version=ver,
                content_hash=chash,
                place=str(place),
                data=payload,
                updated_at=now,
            )
            self._state.entities[eid] = ent
            if eid.startswith("agent:"):
                self._wave.agents[eid[6:]] = deepcopy(payload)
            return deepcopy(ent), {"ok": True, "changed": True, "version": ver}

    def _ingest_entity(self, entity_id: str, kind: str, *, data: dict, **kwargs):
        """Refresh domain fields without erasing independent rule state.

        A direct upsert is still a complete replacement, so the caller can
        deliberately remove a dependency or clear a conflict.
        """
        current = self._state.entities.get(entity_id)
        if current is not None:
            preserved = {
                key: current.data[key] for key in (
                    "depends_on", "stale_deps", "unread_count", "conflict", "boundary_refusals",
                    "load", "load_at", "load_tau", "busy", "busy_threshold", "deadline", "timed_out",
                ) if key in current.data
            }
            data = {**preserved, **data}
        return self.upsert_entity(entity_id, kind, data=data, **kwargs)

    @_atomic
    def remove_entity(self, entity_id: str) -> bool:
        eid = str(entity_id or "").strip()
        with self._lock:
            if eid not in self._state.entities:
                return False
            self._state.entities.pop(eid)
            self._state.version += 1
            if eid.startswith("agent:"):
                self._wave.agents[eid[6:]] = None
            return True

    def merge_from(self, other: WorldEngine) -> None:
        """Merge entities and watermarks from a standalone `WorldEngine` into this shared engine."""
        if other is self:
            return
        with other._lock:
            other_ents = [deepcopy(e) for e in other._state.entities.values()]
            other_wms = dict(other._state.watermarks)
        for ent in other_ents:
            if self.get_entity(ent.entity_id) is None:
                self.upsert_entity(
                    ent.entity_id,
                    ent.kind,
                    source=ent.source,
                    content_hash=ent.content_hash,
                    place=ent.place,
                    data=ent.data,
                    timestamp=ent.updated_at,
                )
        for aid, wm in other_wms.items():
            if wm > 0:
                self.advance_watermark(aid, wm)

    # -- domain state ingestion helpers --------------------------------------------------

    @_atomic
    def sync_agent(
        self,
        agent_id: str,
        *,
        name: str | None = None,
        place: str | None = None,
        presence: str | None = None,
        body: dict[str, Any] | None = None,
        busy: bool | None = None,
        asleep: bool | None = None,
        budget_ratio: float | None = None,
        emit_rules: bool = True,
    ) -> dict[str, Any]:
        """Upsert `agent:<id>` first-class entity reflecting live runtime embodiment."""
        aid = str(agent_id or "").strip()
        if not aid:
            raise ValueError("agent_id is required")
        eid = f"agent:{aid}"
        with self._lock:
            existing = self._state.entities.get(eid)
            prev = deepcopy(existing.data) if existing is not None else {}
            wm = int(self._state.watermarks.get(aid, 0))
            if aid not in self._state.watermarks:
                self._state.watermarks[aid] = wm
            next_data: dict[str, Any] = {
                **prev,
                "id": aid,
                "name": str(name if name is not None else prev.get("name") or aid),
                "place": str(place if place is not None else prev.get("place") or ""),
                "presence": str(presence if presence is not None else prev.get("presence") or "")[:160],
                "body": deepcopy(body) if isinstance(body, dict) else (deepcopy(prev.get("body")) if isinstance(prev.get("body"), dict) else None),
                "busy": bool(busy) if busy is not None else bool(prev.get("busy", False)),
                "asleep": bool(asleep) if asleep is not None else bool(prev.get("asleep", False)),
                "budget_ratio": (
                    round(max(0.0, min(1.0, float(budget_ratio))), 4)
                    if budget_ratio is not None
                    else (prev.get("budget_ratio") if prev.get("budget_ratio") is not None else 1.0)
                ),
                "observed_version": wm,
            }
            eff_place = next_data["place"] or "commons"
            ent, meta = self.upsert_entity(
                eid,
                "agent",
                source=f"runtime:agent:{aid}",
                place=eff_place,
                data=next_data,
            )
        emitted: list[dict[str, Any]] = []
        if meta.get("changed") and emit_rules:
            emitted = self.step_rules(
                {
                    "kind": "world.agent_updated",
                    "entity_id": eid,
                    "place": eff_place,
                    "actor": aid,
                    "version": ent.version,
                    "world_state_hash": ent.content_hash,
                    "data": next_data,
                }
            )
        return {"ok": True, "entity": ent.to_dict(), "changed": bool(meta.get("changed")), "events": emitted}

    def check_boundary(
        self,
        action: str,
        *,
        path: str = "",
        root: Path | str | None = None,
        authorized: bool = True,
        place: str = "",
        actor: str = "",
    ) -> dict[str, Any]:
        """Fail-closed boundary check for external/workspace write attempts."""
        root_path = Path(root) if root is not None else None
        ok_path = True
        reason = ""
        clean_path = str(path or "")
        if not authorized:
            ok_path = False
            reason = "unauthorized_write"
        elif path:
            ok_path, clean_or_err, _resolved = validate_relative_path(path, root=root_path)
            if ok_path:
                clean_path = clean_or_err
            else:
                reason = clean_or_err
        if ok_path:
            return {"ok": True, "refused": False, "path": clean_path}

        events = self.step_rules(
            {
                "kind": "world.write_attempt",
                "action": str(action or "write"),
                "path": str(path or ""),
                "root": str(root_path) if root_path is not None else None,
                "authorized": bool(authorized),
                "place": str(place or ""),
                "actor": str(actor or ""),
                "version": self.version,
            }
        )
        refusal_ev = next((e for e in events if e.get("kind") == "world.boundary_refused"), None)
        return {
            "ok": False,
            "refused": True,
            "reason": reason or (refusal_ev.get("reason") if refusal_ev else "boundary_refused"),
            "event": refusal_ev,
            "events": events,
        }

    @_atomic
    def record_folder_files(
        self,
        place: str,
        folder: Path | str,
        rel_paths: list[str],
        *,
        git_info: dict[str, Any] | None = None,
        actor: str = "",
        emit_rules: bool = True,
    ) -> dict[str, Any]:
        """Ingest real personal-space files using strict raw-byte SHA-256 and step local rules."""
        pid = str(place or "").strip()
        if not pid:
            raise ValueError("place is required")
        root = Path(folder)
        changed_files: list[str] = []
        file_hashes: dict[str, str] = {}
        refused: list[dict[str, Any]] = []

        for raw_rel in rel_paths or ():
            ok, clean_or_err, resolved = validate_relative_path(str(raw_rel), root=root)
            if not ok or resolved is None:
                res_b = self.check_boundary(
                    "folder_file",
                    path=str(raw_rel),
                    root=root,
                    authorized=True,
                    place=pid,
                    actor=actor,
                )
                refused.append(res_b)
                continue

            eid = f"file:{pid}:{clean_or_err}"
            if resolved.is_file():
                try:
                    raw, digest = raw_bytes_sha256(resolved)
                except OSError:
                    continue
                _, meta = self._ingest_entity(
                    eid,
                    "file",
                    source=str(resolved),
                    content_hash=digest,
                    place=pid,
                    data={
                        "place": pid,
                        "relpath": clean_or_err,
                        "sha256": digest,
                        "size": len(raw),
                        "exists": True,
                        **({"git": deepcopy(git_info)} if isinstance(git_info, dict) else {}),
                    },
                )
                file_hashes[clean_or_err] = digest
                if meta.get("changed"):
                    changed_files.append(clean_or_err)
            else:
                if self.remove_entity(eid):
                    changed_files.append(clean_or_err)
                    file_hashes[clean_or_err] = ""

        if isinstance(git_info, dict):
            qid = f"quality:{pid}"
            existing_q = self.get_entity(qid)
            q_data = deepcopy(existing_q.data) if existing_q is not None else {"place": pid, "status": "unknown", "summary": ""}
            q_data["git"] = deepcopy(git_info)
            self.upsert_entity(qid, "quality", source=str(root), place=pid, data=q_data)

        emitted: list[dict[str, Any]] = []
        if changed_files and emit_rules:
            emitted = self.step_rules(
                {
                    "kind": "world.file_changed",
                    "place": pid,
                    "files": changed_files,
                    "file_hashes": file_hashes,
                    "git": deepcopy(git_info) if isinstance(git_info, dict) else None,
                    "actor": str(actor or ""),
                    "version": self.version,
                }
            )
        return {
            "ok": not refused,
            "place": pid,
            "changed_files": changed_files,
            "file_hashes": file_hashes,
            "refused": refused,
            "events": emitted,
            "version": self.version,
        }

    @_atomic
    def record_quality_check(
        self,
        place: str,
        *,
        status: str,
        summary: str = "",
        command: str = "",
        exit_code: int | None = None,
        git_info: dict[str, Any] | None = None,
        actor: str = "",
        board_id: str | None = None,
        target_item: str | None = None,
        emit_rules: bool = True,
    ) -> dict[str, Any]:
        """Record a real project check/test outcome onto `quality:<place>` and run local rules."""
        pid = str(place or "").strip()
        if not pid:
            raise ValueError("place is required")
        norm_status = normalize_quality_status(status)
        qid = f"quality:{pid}"
        existing = self.get_entity(qid)
        prev_status = str(existing.data.get("status") or "unknown") if existing is not None else "unknown"
        prev_git = deepcopy(existing.data.get("git")) if (existing and isinstance(existing.data.get("git"), dict)) else None
        clean_summary = " ".join(str(summary or "").split()).strip()[:240]
        q_data: dict[str, Any] = {
            "place": pid,
            "status": norm_status,
            "previous_status": prev_status,
            "summary": clean_summary,
            "command": str(command or "")[:200],
            "exit_code": exit_code,
            **({"git": deepcopy(git_info)} if isinstance(git_info, dict) else ({"git": prev_git} if prev_git else {})),
        }
        ent, meta = self._ingest_entity(
            qid,
            "quality",
            source=f"check:{pid}",
            place=pid,
            data=q_data,
        )
        emitted: list[dict[str, Any]] = []
        if emit_rules:
            emitted = self.step_rules(
                {
                    "kind": "world.check_recorded",
                    "place": pid,
                    "entity_id": qid,
                    "status": norm_status,
                    "previous_status": prev_status,
                    "summary": clean_summary,
                    "exit_code": exit_code,
                    "board_id": board_id,
                    "target_item": target_item,
                    "actor": str(actor or ""),
                    "version": ent.version,
                }
            )
        return {
            "ok": True,
            "entity": ent.to_dict(),
            "changed": bool(meta.get("changed")),
            "events": emitted,
            "version": self.version,
        }

    def record_room_activity(
        self,
        room: str,
        *,
        seq: int,
        title: str = "",
        sender: str = "",
        members: list[str] | None = None,
        message_id: str = "",
        reply_to: str | None = None,
        reply_to_actor: str | None = None,
        emit_rules: bool = True,
    ) -> dict[str, Any]:
        """Record a post. Only standalone engines accept caller-supplied reply IDs."""
        slug = str(room or "lounge").strip() or "lounge"
        seq = max(0, int(seq or 0))
        sender = str(sender or "")
        message_id = str(message_id or "")
        if self.commons_space is not None:
            # Commons can call back into the engine under its own lock. Resolve
            # attribution before taking the world lock, never from fan-out.
            reply_to = reply_to_actor = None
            lookup = getattr(self.commons_space, "get_message", None)
            if emit_rules and message_id and sender and callable(lookup):
                try:
                    row = lookup(message_id, room=slug)
                except (KeyError, ValueError, OSError):
                    row = None
                if (
                    isinstance(row, dict) and row.get("id") == message_id
                    and row.get("room") == slug and row.get("seq") == seq
                    and row.get("sender") == sender
                ):
                    preview = row.get("reply_preview")
                    if isinstance(preview, dict) and preview.get("id") == row.get("reply_to"):
                        reply_to = row.get("reply_to")
                        reply_to_actor = preview.get("sender")
        # Never pass the message or preview (which contains an excerpt) into
        # a rule, snapshot or the trajectory journal.
        reply = {}
        if (
            isinstance(reply_to, str) and reply_to.strip()
            and isinstance(reply_to_actor, str) and reply_to_actor.strip()
        ):
            reply = {"reply_to": reply_to.strip(), "reply_to_actor": reply_to_actor.strip()}
        return self._record_room_activity(
            slug, seq=seq, title=title, sender=sender, members=members,
            message_id=message_id, reply=reply, emit_rules=emit_rules,
        )

    @_atomic
    def _record_room_activity(
        self, slug: str, *, seq: int, title: str, sender: str, members: list[str] | None,
        message_id: str, reply: dict[str, str], emit_rules: bool,
    ) -> dict[str, Any]:
        eid = f"room:{slug}"
        existing = self.get_entity(eid)
        previous = existing.data if existing else {}
        # Hydration supplies the high sequence and title without a message.
        # Never transplant a previous author's identity to a different post.
        same_post = (
            not emit_rules and seq == previous.get("seq")
            and (not message_id or message_id == previous.get("last_message_id"))
            and (not sender or sender == previous.get("last_sender"))
        )
        if same_post:
            sender = previous.get("last_sender") or sender
            message_id = previous.get("last_message_id") or message_id
        merged_members = set(members if members is not None else previous.get("members") or ())
        if sender:
            merged_members.add(sender)
        ent, meta = self._ingest_entity(
            eid,
            "room",
            source=f"commons:room:{slug}",
            place="commons",
            data={
                **(previous if same_post else {}),
                "room": slug,
                "title": str(title or previous.get("title") or slug),
                "seq": seq,
                "last_sender": sender,
                "last_message_id": message_id,
                "members": sorted(merged_members),
            },
        )
        emitted: list[dict[str, Any]] = []
        if meta.get("changed") and emit_rules:
            emitted = self.step_rules(
                {
                    "kind": "world.room_updated",
                    "place": "commons",
                    "room": slug,
                    "entity_id": eid,
                    "seq": seq,
                    "message_id": message_id,
                    "actor": sender,
                    **reply,
                    "version": ent.version,
                    "world_state_hash": ent.content_hash,
                }
            )
        return {"ok": True, "entity": ent.to_dict(), "changed": bool(meta.get("changed")), "events": emitted}

    @_atomic
    def record_feed_item(
        self,
        feed_id: str,
        item_id: str,
        *,
        title: str,
        url: str = "",
        summary: str = "",
        feed_title: str = "",
        actor: str = "",
        place: str = "commons",
        emit_rules: bool = True,
    ) -> dict[str, Any]:
        """Ingest a real external world feed item into `WorldEngine` and trigger local topic rules."""
        fid = str(feed_id or "feed").strip() or "feed"
        iid = str(item_id or "").strip()
        clean_title = str(title or "").strip()
        if not iid:
            iid = canonical_entity_hash({"feed_id": fid, "title": clean_title, "url": str(url or "")})[:16]
        eid = f"feed:{fid}:{iid}"
        ent, meta = self._ingest_entity(
            eid,
            "feed_item",
            source=f"feed:{fid}",
            place=str(place or "commons"),
            data={
                "feed_id": fid,
                "feed_title": str(feed_title or "")[:120],
                "item_id": iid,
                "title": clean_title[:200],
                "url": str(url or "")[:300],
                "summary": str(summary or "")[:300],
            },
        )
        emitted: list[dict[str, Any]] = []
        if meta.get("changed") and emit_rules:
            emitted = self.step_rules(
                {
                    "kind": "world.feed_ingested",
                    "place": str(place or "commons"),
                    "entity_id": eid,
                    "feed_id": fid,
                    "feed_title": str(feed_title or "")[:120],
                    "item_id": iid,
                    "title": clean_title[:200],
                    "url": str(url or "")[:300],
                    "summary": str(summary or "")[:300],
                    "actor": str(actor or ""),
                    "version": ent.version,
                    "world_state_hash": ent.content_hash,
                }
            )
        return {"ok": True, "entity": ent.to_dict(), "changed": bool(meta.get("changed")), "events": emitted}

    @_atomic
    def record_shared_file(
        self,
        rel_path: str,
        *,
        root_dir: Path | str | None = None,
        sha256: str = "",
        size: int = 0,
        op: str = "write",
        sender: str = "",
        emit_rules: bool = True,
    ) -> dict[str, Any]:
        root = Path(root_dir) if root_dir is not None else None
        ok, clean_or_err, resolved = validate_relative_path(rel_path, root=root)
        if not ok:
            return self.check_boundary(
                "shared_file",
                path=rel_path,
                root=root,
                authorized=True,
                place="commons",
                actor=sender,
            )
        eid = f"shared_file:{clean_or_err}"
        existing = self.get_entity(eid)
        if existing and existing.data.get("author"):
            self._wave.participants.add(existing.data["author"])
        if op == "delete":
            removed = self.remove_entity(eid)
            emitted = (
                self.step_rules(
                    {
                        "kind": "world.shared_file_changed",
                        "entity_id": eid,
                        "place": "commons",
                        "path": clean_or_err,
                        "files": [clean_or_err],
                        "op": "delete",
                        "sha256": "",
                        "actor": str(sender or ""),
                        "version": self.version,
                    }
                )
                if (removed and emit_rules)
                else []
            )
            return {"ok": True, "removed": removed, "path": clean_or_err, "events": emitted}

        digest = str(sha256 or "").strip().lower()
        byte_size = max(0, int(size or 0))
        if resolved is not None and resolved.is_file():
            try:
                raw, disk_digest = raw_bytes_sha256(resolved)
                digest = disk_digest
                byte_size = len(raw)
            except OSError:
                pass
        previous = existing.data if existing else {}
        same_file = not emit_rules and digest and previous.get("sha256") == digest
        if same_file and not sender:
            sender = previous.get("author") or ""
        ent, meta = self._ingest_entity(
            eid,
            "shared_file",
            source=str(resolved) if resolved is not None else f"commons:file:{clean_or_err}",
            content_hash=digest or canonical_entity_hash({"path": clean_or_err, "size": byte_size}),
            place="commons",
            data={
                **(previous if same_file else {}),
                "path": clean_or_err,
                "sha256": digest,
                "size": byte_size,
                "author": str(sender or ""),
            },
        )
        emitted = []
        if meta.get("changed") and emit_rules:
            emitted = self.step_rules(
                {
                    "kind": "world.shared_file_changed",
                    "place": "commons",
                    "entity_id": eid,
                    "path": clean_or_err,
                    "files": [clean_or_err],
                    "op": op,
                    "sha256": digest,
                    "actor": str(sender or ""),
                    "version": ent.version,
                    "world_state_hash": ent.content_hash,
                }
            )
        return {"ok": True, "entity": ent.to_dict(), "changed": bool(meta.get("changed")), "events": emitted}

    @_atomic
    def record_board_state(
        self,
        board_id: str,
        entries: dict[str, Any],
        *,
        board_version: int = 0,
        claimed_by: str = "",
        actor: str = "",
        emit_rules: bool = True,
    ) -> dict[str, Any]:
        slug = str(board_id or "default").strip() or "default"
        clean_entries = entries if isinstance(entries, dict) else {}
        seen_eids: set[str] = set()
        any_changed = False

        for raw_key, val in clean_entries.items():
            item_id = str(raw_key or "").strip()
            if not item_id:
                continue
            eid = f"board:{item_id}" if slug == "default" else f"board:{slug}:{item_id}"
            seen_eids.add(eid)
            entry_dict = deepcopy(val) if isinstance(val, dict) else {"value": deepcopy(val)}
            item_claimed = str(entry_dict.get("claimed_by") or claimed_by or "").strip()
            item_place = str(entry_dict.get("place") or entry_dict.get("target") or entry_dict.get("project") or "").strip()
            verification = str(entry_dict.get("verification") or "").strip()
            ent, meta = self._ingest_entity(
                eid,
                "board",
                source=f"commons:board:{slug}",
                place="commons",
                data={
                    "board_id": slug,
                    "item_id": item_id,
                    "board_version": int(board_version or 0),
                    "claimed_by": item_claimed,
                    **({"place": item_place} if item_place else {}),
                    **({"verification": verification} if verification else {}),
                    "entry": entry_dict,
                },
            )
            if meta.get("changed"):
                any_changed = True

        # Remove board entities belonging to this board_id that were deleted
        for ent in self.list_entities(kind="board"):
            if (
                str(ent.data.get("board_id") or "default") == slug
                and ent.entity_id not in seen_eids
                and self.remove_entity(ent.entity_id)
            ):
                any_changed = True

        emitted: list[dict[str, Any]] = []
        if any_changed and emit_rules:
            emitted = self.step_rules(
                {
                    "kind": "world.board_synced",
                    "place": "commons",
                    "board_id": slug,
                    "board_version": int(board_version or 0),
                    "entity_id": f"board:{slug}",
                    "actor": str(actor or ""),
                    "version": self.version,
                }
            )
        return {
            "ok": True,
            "board_id": slug,
            "changed": any_changed,
            "events": emitted,
            "version": self.version,
        }

    # -- deterministic local-rule stepper ------------------------------------------------

    @_atomic
    def step_rules(
        self, seed_event: dict[str, Any] | None = None, *,
        max_cascade: int | None = None, trigger_event: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Close a single input under the built-in rules and attribute edges.

        Only extension handlers need a default fuel guard: they can generate
        infinitely many *different* facts. An explicit max_cascade limits all.
        """
        if seed_event is None:
            seed_event = trigger_event
        if not isinstance(seed_event, dict) or not seed_event.get("kind"):
            return []
        wave = self._wave
        seed = deepcopy(seed_event)
        # Compare against the entity revision, never the global cursor. A
        # failed precondition is a conflict, not a successful change receipt.
        if seed["kind"] == "world.entity_changed" and "expected_version" in seed:
            target = self._state.entities.get(seed.get("entity_id"))
            actual = target.version if target else 0
            if int(seed["expected_version"]) != actual:
                seed.update(kind="world.conflict", actual_version=actual)
                if target and not seed.get("other_actor"):
                    data = target.data
                    seed["other_actor"] = data.get("author") or data.get("last_sender") or data.get("last_actor")
        if self._state.version == wave.start:
            self._state.version += 1
        source_time = seed.get("ts", seed.get("time"))
        if source_time is not None and source_time != wave.ts:
            seed["source_ts"] = source_time
        seed.update(version=self.version, world_seq=self.version, time=wave.ts, ts=wave.ts)
        # Keep outcome metadata, not filesystem roots, message bodies or private payloads.
        wave.events.append({k: v for k, v in seed.items() if k not in ("root", "data", "text", "content")})
        for key in ("actor", "other_actor", "reply_to_actor", "agent_id"):
            if seed.get(key):
                wave.participants.add(str(seed[key]))

        closure = _AttributeClosure(self, seed)
        attribute_rule = LocalRule("attribute_closure", ("*",), closure.apply)
        rules = [*self._rules.values(), attribute_rule]
        pending = deque([seed])
        emitted = []
        seen = set()
        extension_fuel = self.max_cascade_events
        limit = None if max_cascade is None else max(1, int(max_cascade))
        truncated = False
        while pending:
            current = pending.popleft()
            depth = int(current.get("cascade_depth", 0)) + 1
            kind = current["kind"]
            if limit is not None and len(emitted) >= limit:
                truncated = True
                break
            for rule in rules:
                if not rule.matches(kind):
                    continue
                extension = rule is not attribute_rule and rule.handler not in self._builtins
                if extension and extension_fuel <= 0:
                    truncated = True
                    continue
                # Extensions can mutate the same staged entities as built-ins.
                # Let either failure abort the wave before any callback runs.
                produced = rule.handler(self, current) or []
                for raw in produced:
                    if not isinstance(raw, dict) or not raw.get("kind"):
                        continue
                    if (limit is not None and len(emitted) >= limit) or (extension and extension_fuel <= 0):
                        truncated = True
                        break
                    # A fresh transport id, timestamp or version doesn't make
                    # a reflected fact new. Attribute propagation separately
                    # tracks visited edges to bound even state-changing cycles.
                    signature = canonical_entity_hash({
                        k: v for k, v in raw.items() if k not in (
                            "version", "world_seq", "event_id", "ts", "time", "cascade_depth",
                            "mediated", "rule_cascade", "rule",
                        ) and not (raw["kind"] == "world.peer_observed" and k == "source_event_kind")
                    })
                    if signature in seen:
                        continue
                    seen.add(signature)
                    if extension:
                        extension_fuel -= 1
                    ev = deepcopy(raw)
                    self._event_seq += 1
                    ev.setdefault("event_id", f"wev-{self._event_seq}-{secrets.token_hex(3)}")
                    ev.setdefault("rule", rule.name)
                    # Built-ins may produce several distinct entity revisions
                    # in one call. Extensions cannot supply arbitrary cursors.
                    revision = self.version if extension else raw.get("version", self.version)
                    ev.update(time=wave.ts, ts=wave.ts, version=revision,
                              world_seq=revision, cascade_depth=depth)
                    ev.setdefault("mediated", True)
                    ev.setdefault("rule_cascade", True)
                    if ev["kind"] == "world.peer_observed":
                        ev["notification_only"] = True
                    emitted.append(ev)
                    # Rule handlers get a separate input so they cannot rewrite
                    # an earlier receipt while the cascade is still running.
                    pending.append(deepcopy(ev))
                    wave.events.append(ev)
                    wave.notifications.append(ev)
        if truncated:
            self._state.cascade_truncations += 1
        return emitted

    def trajectory_since(
        self, since_version: int, *, agent_id: str | None = None,
        place: str | None = None, until_ts: float | None = None,
    ) -> dict[str, Any]:
        """Read committed waves, independently of notification delivery and ACKs.

        The cursor is global. Resume with the same filters. New events carry
        the wave's final version and world_seq plus the individual source_version.
        ACKs update agent_state without changing that cursor. Only the original
        room event carries reply_to and reply_to_actor. Broadcast delivery,
        prior participation and derived room activity do not identify a reply.
        """
        start = max(0, int(since_version))
        cutoff = math.inf if until_ts is None else float(until_ts)
        if math.isnan(cutoff):
            raise ValueError("invalid cutoff")
        aid = str(agent_id or "").strip()
        end = start
        events = []
        state = None
        with self._lock:
            for row in self._state.history:
                if row["ts"] > cutoff:
                    break
                if aid in row["agents"]:
                    state = row["agents"][aid]
                if row["version"] <= start:
                    continue
                end = row["version"]
                if aid and aid not in row["participants"] and aid not in row["agents"]:
                    continue
                for ev in row["events"]:
                    if ev["version"] <= start:
                        continue
                    if place is not None and place != ev.get("place"):
                        continue
                    if aid and ev.get("notification_only"):
                        continue
                    subject = ev.get("entity_id", "")
                    if (
                        aid and ev.get("rule") == "attribute_closure"
                        and subject.startswith("agent:") and subject != f"agent:{aid}"
                    ):
                        continue
                    events.append(deepcopy(ev))
            return {"from_version": start, "to_version": end, "events": events,
                    "agent_state": deepcopy(state)}

    def advance_clock(self, now: float) -> list[dict[str, Any]]:
        """Advance through an explicit clock fact. No timer or polling thread."""
        return self.step_rules({"kind": "world.clock", "ts": now})

    # -- observation watermarks & batch coalescing ---------------------------------------

    def watermark_for(self, agent_id: str) -> int:
        aid = str(agent_id or "").strip()
        if not aid:
            return 0
        with self._lock:
            return max(0, int(self._state.watermarks.get(aid, 0)))

    @_atomic
    def advance_watermark(self, agent_id: str, version: int) -> int:
        """Monotonically advance `agent_id`'s observation watermark and persist."""
        aid = str(agent_id or "").strip()
        if not aid:
            return 0
        ver = max(0, int(version or 0))
        with self._lock:
            prev = max(0, int(self._state.watermarks.get(aid, 0)))
            nxt = max(prev, ver)
            if nxt == prev:
                return prev
            self._state.watermarks[aid] = nxt
            ent = self._state.entities.get(f"agent:{aid}")
            if ent is not None:
                # Observation metadata must not invalidate an entity CAS,
                # restart its load clock, or generate another unread change.
                data = {**ent.data, "observed_version": nxt}
                self._state.entities[ent.entity_id] = replace(
                    ent, data=data, content_hash=canonical_entity_hash(data),
                )
                self._wave.agents[aid] = deepcopy(data)
            return nxt

    def coalesce_superseded(
        self,
        agent_id: str,
        events: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Drop events at or below `agent_id`'s watermark and collapse superseded duplicates."""
        wm = self.watermark_for(agent_id)
        surviving: list[dict[str, Any]] = []
        for raw in events or ():
            if not isinstance(raw, dict):
                continue
            ver = int(raw.get("version") or raw.get("world_seq") or 0)
            if wm > 0 and ver > 0 and ver <= wm:
                continue
            targets = raw.get("target_agents")
            if isinstance(targets, (list, tuple, set)) and agent_id and str(agent_id) not in {str(t) for t in targets}:
                continue
            if _is_commons_echo(agent_id, raw):
                continue
            surviving.append(deepcopy(raw))

        if len(surviving) <= 1:
            return surviving

        latest_by_key: dict[tuple[str, str, str], int] = {}
        counts_by_key: dict[tuple[str, str, str], int] = {}
        for idx, ev in enumerate(surviving):
            key = (
                str(ev.get("kind") or ""),
                str(ev.get("place") or ""),
                str(ev.get("entity_id") or ev.get("subject_id") or ""),
            )
            counts_by_key[key] = counts_by_key.get(key, 0) + 1
            prev_idx = latest_by_key.get(key)
            if prev_idx is None:
                latest_by_key[key] = idx
            else:
                prev_ver = int(surviving[prev_idx].get("version") or surviving[prev_idx].get("world_seq") or 0)
                cur_ver = int(ev.get("version") or ev.get("world_seq") or 0)
                if cur_ver >= prev_ver:
                    latest_by_key[key] = idx

        kept_indices = set(latest_by_key.values())
        out: list[dict[str, Any]] = []
        for idx, ev in enumerate(surviving):
            if idx not in kept_indices:
                continue
            key = (
                str(ev.get("kind") or ""),
                str(ev.get("place") or ""),
                str(ev.get("entity_id") or ev.get("subject_id") or ""),
            )
            dropped = max(0, counts_by_key.get(key, 1) - 1)
            if dropped > 0:
                ev["coalesced_count"] = int(ev.get("coalesced_count") or 0) + dropped
            out.append(ev)
        return out

    def pending_for(self, agent_id: str, *, limit: int = 64) -> list[dict[str, Any]]:
        """Return coalesced world events newer than `agent_id`'s observation watermark."""
        aid = str(agent_id or "").strip()
        with self._lock:
            raw_log = list(self._state.event_log)
        coalesced = self.coalesce_superseded(aid, raw_log)
        lim = max(1, int(limit or 64))
        return coalesced[-lim:]

    # -- SSOT read-only snapshot ---------------------------------------------------------

    def snapshot(self, agent_id: str | None = None) -> dict[str, Any]:
        """Return a structured, lightweight, secret-free SSOT snapshot for backend/GUI/TUI/CLI."""
        aid = str(agent_id or "").strip() or None
        with self._lock:
            counts_by_kind: dict[str, int] = {}
            agents_out: list[dict[str, Any]] = []
            board_out: list[dict[str, Any]] = []
            qualities_out: list[dict[str, Any]] = []

            for ent in sorted(self._state.entities.values(), key=lambda e: (e.kind, e.entity_id)):
                counts_by_kind[ent.kind] = counts_by_kind.get(ent.kind, 0) + 1
                if ent.kind == "agent":
                    d = ent.data
                    ent_aid = str(d.get("id") or ent.entity_id.split(":", 1)[-1])
                    agents_out.append(
                        {
                            "entity_id": ent.entity_id,
                            "id": ent_aid,
                            "name": str(d.get("name") or ent_aid),
                            "place": str(d.get("place") or ""),
                            "presence": str(d.get("presence") or ""),
                            "body": deepcopy(d.get("body")) if isinstance(d.get("body"), dict) else None,
                            "busy": bool(d.get("busy", False)),
                            "asleep": bool(d.get("asleep", False)),
                            "budget_ratio": d.get("budget_ratio", 1.0),
                            "observed_version": int(self._state.watermarks.get(ent_aid, d.get("observed_version", 0))),
                            "version": int(ent.version),
                            "updated_at": float(ent.updated_at),
                        }
                    )
                elif ent.kind == "board":
                    d = ent.data
                    entry = d.get("entry") if isinstance(d.get("entry"), dict) else {}
                    board_out.append(
                        {
                            "entity_id": ent.entity_id,
                            "board_id": str(d.get("board_id") or "default"),
                            "item_id": str(d.get("item_id") or ""),
                            "board_version": int(d.get("board_version") or 0),
                            "claimed_by": str(d.get("claimed_by") or entry.get("claimed_by") or ""),
                            "place": str(d.get("place") or entry.get("place") or entry.get("target") or ""),
                            "verification": str(d.get("verification") or entry.get("verification") or ""),
                            "version": int(ent.version),
                            "updated_at": float(ent.updated_at),
                        }
                    )
                elif ent.kind == "quality":
                    d = ent.data
                    qualities_out.append(
                        {
                            "entity_id": ent.entity_id,
                            "place": str(d.get("place") or ent.place),
                            "status": str(d.get("status") or "unknown"),
                            "summary": str(d.get("summary") or "")[:240],
                            "exit_code": d.get("exit_code"),
                            **({"git": deepcopy(d["git"])} if isinstance(d.get("git"), dict) else {}),
                            "version": int(ent.version),
                            "updated_at": float(ent.updated_at),
                        }
                    )

            watermarks = {str(k): int(v) for k, v in sorted(self._state.watermarks.items())}
            if aid is not None and aid not in watermarks:
                watermarks[aid] = 0

            return {
                "schema": WORLD_SCHEMA,
                "version": int(self._state.version),
                "entity_count": len(self._state.entities),
                "counts_by_kind": counts_by_kind,
                "agents": agents_out,
                "board": board_out,
                "qualities": qualities_out,
                "active_rules": [name for name, rule in self._rules.items() if rule.enabled],
                "recent_collisions": [deepcopy(c) for c in self._state.recent_collisions[-20:]],
                "cascade_cap": int(self.max_cascade_events),
                "watermarks": watermarks,
            }
