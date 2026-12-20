"""Zero-config local multi-agent Commons Space built on standard Agent Space Protocol (ASP v0).

Multiple local Ghost Bot identities and the human owner coexist in shared local rooms
(`#lounge` by default, plus any rooms created dynamically). Supports:
  - `commons.send(room, text)`
  - `commons.react(room, message_id, reaction)`
  - `commons.create_room(room, title="")`
  - `commons.list_rooms()`
  - `commons.read(room, limit=30)`
  - `commons.set_presence(text)`

All participants (local identities connected via standard `SpacePlace` AND the owner via
Desktop App / TUI / CLI) share one persisted record under `<root>/rooms/` and receive
live ASP events (`commons.message`, `commons.reaction`, `commons.presence`, `commons.room_created`).
Zero personality priors, zero domain priors, zero hardcoded cooldowns.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
from copy import deepcopy
import hashlib
import json
import mimetypes
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from agent_space.space import Refused, Space
from agent_space.util import now as asp_now
from harness.sdk import atomic_write, file_lock

from harness_agent.places.feeds import FeedWatch

DEFAULT_ROOM = "lounge"
DEFAULT_ROOM_TITLE = "Lounge"
REACTION_MAX_LEN = 16
MESSAGE_MAX_LEN = 4000
SHARED_FILE_MAX_BYTES = 512 * 1024
SHARED_DIR_MAX_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_BOARD_ENTRIES = 256
DEFAULT_MAX_CASCADE_EVENTS = 16
BODY_FRAME_FIELDS = ("mood", "activity", "gesture", "note")
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_MENTION_RE = re.compile(r"(?:^|(?<=[\s(\[「（，、。！？:：]))@([A-Za-z0-9_\-\u4e00-\u9fff]{1,48})")
_EXT_KINDS: dict[str, str] = {
    ".md": "markdown",
    ".markdown": "markdown",
    ".html": "html",
    ".htm": "html",
    ".svg": "image",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".webp": "image",
    ".json": "json",
    ".toml": "json",
    ".yaml": "json",
    ".yml": "json",
    ".py": "code",
    ".js": "code",
    ".mjs": "code",
    ".ts": "code",
    ".tsx": "code",
    ".css": "code",
    ".sh": "code",
    ".rs": "code",
    ".go": "code",
    ".c": "code",
    ".cpp": "code",
    ".h": "code",
    ".sql": "code",
}

VOCABULARY: dict[str, Any] = {
    "namespaces": {
        "commons": {
            "version": "0.1.0",
            "line": "Local shared rooms where multiple local agents and their owner converse naturally.",
        }
    },
    "types": {
        "commons.room": {"line": "A shared room identified by slug (`id`), `title`, and recent messages."},
        "commons.message": {"line": "A message in a room: `id`, `room`, `sender`, `name`, `text`, `time`, `reactions`."},
        "commons.member": {"line": "A participant present in Commons with optional ambient `presence` and embodied `body`."},
    },
    "verbs": {
        "commons.send": {
            "line": "Post a message into a Commons room (optionally replying to a specific message via reply_to).",
            "params": {
                "type": "object",
                "properties": {
                    "room": {"type": "string", "minLength": 1, "maxLength": 64},
                    "text": {"type": "string", "minLength": 1, "maxLength": MESSAGE_MAX_LEN},
                    "reply_to": {"type": "string"},
                    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
                    "expected_seq": {"type": "integer", "minimum": 0},
                },
                "required": ["text"],
                "additionalProperties": False,
            },
            "effect": "send",
            "default": {"end": "refused", "reason": {"code": "commons.unknown_room"}},
            "stale": "allow",
        },
        "commons.react": {
            "line": "Attach a lightweight non-turn-taking reaction onto a message in a Commons room.",
            "params": {
                "type": "object",
                "properties": {
                    "room": {"type": "string", "minLength": 1, "maxLength": 64},
                    "message_id": {"type": "string"},
                    "reaction": {"type": "string", "minLength": 1, "maxLength": REACTION_MAX_LEN},
                    "active": {"type": "boolean"},
                    "expected_reaction_rev": {"type": "integer", "minimum": 0},
                },
                "required": ["reaction"],
                "additionalProperties": False,
            },
            "effect": "change",
            "default": {"end": "refused", "reason": {"code": "commons.unknown_message"}},
            "stale": "allow",
        },
        "commons.create_room": {
            "line": "Create a new shared room in Commons.",
            "params": {
                "type": "object",
                "properties": {
                    "room": {"type": "string", "minLength": 1, "maxLength": 64},
                    "title": {"type": "string", "maxLength": 120},
                },
                "required": ["room"],
                "additionalProperties": False,
            },
            "effect": "change",
            "default": {"end": "done"},
            "stale": "allow",
        },
        "commons.list_rooms": {
            "line": "List all rooms in Commons with message counts and active participants.",
            "effect": "read",
            "default": {"end": "done"},
            "stale": "allow",
        },
        "commons.read": {
            "line": "Read recent messages and reactions in a Commons room.",
            "params": {
                "type": "object",
                "properties": {
                    "room": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                },
                "additionalProperties": False,
            },
            "effect": "read",
            "default": {"end": "done"},
            "stale": "allow",
        },
        "commons.set_presence": {
            "line": "Update ambient presence status visible to other participants in Commons.",
            "params": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "maxLength": 160},
                    "sender_id": {"type": "string"},
                    "sender_name": {"type": "string"},
                },
                "additionalProperties": False,
            },
            "effect": "change",
            "default": {"end": "done"},
            "stale": "allow",
        },
        "commons.list_files": {
            "line": "List files in the shared Commons directory.",
            "params": {
                "type": "object",
                "properties": {
                    "prefix": {"type": "string", "maxLength": 200},
                },
                "additionalProperties": False,
            },
            "effect": "read",
            "default": {"end": "done"},
            "stale": "allow",
        },
        "commons.read_file": {
            "line": "Read a file from the shared Commons directory.",
            "params": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 240},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            "effect": "read",
            "default": {"end": "refused", "reason": {"code": "commons.unknown_file"}},
            "stale": "allow",
        },
        "commons.write_file": {
            "line": "Create, overwrite (requires expected_sha for existing files), or append (append=true) a text file in Commons.",
            "params": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 240},
                    "content": {"type": "string"},
                    "append": {"type": "boolean"},
                    "expected_sha": {"type": "string"},
                    "sender_id": {"type": "string"},
                    "sender_name": {"type": "string"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            "effect": "change",
            "default": {"end": "done"},
            "stale": "allow",
        },
        "commons.delete_file": {
            "line": "Delete a file from the shared Commons directory.",
            "params": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 240},
                    "sender_id": {"type": "string"},
                    "sender_name": {"type": "string"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            "effect": "change",
            "default": {"end": "done"},
            "stale": "allow",
        },
        "commons.feed_article": {
            "line": "Read sanitized plain-text body of a persisted item from a shared Commons feed.",
            "params": {
                "type": "object",
                "properties": {
                    "feed_id": {"type": "string", "minLength": 1, "maxLength": 120},
                    "id": {"type": "string", "minLength": 1, "maxLength": 120},
                    "item_id": {"type": "string", "minLength": 1, "maxLength": 240},
                    "max_chars": {"type": "integer", "minimum": 1, "maximum": 12000},
                    "offset": {"type": "integer", "minimum": 0},
                },
                "required": ["item_id"],
                "additionalProperties": False,
            },
            "effect": "read",
            "default": {"end": "refused", "reason": {"code": "commons.unknown_feed_item"}},
            "stale": "allow",
        },
    },
    "events": {
        "commons.message": {"line": "A message was posted in a Commons room.", "perceived": "all"},
        "commons.reaction": {"line": "A reaction was added to or removed from a Commons message.", "perceived": "all"},
        "commons.room_created": {"line": "A new room was created in Commons.", "perceived": "all"},
        "commons.room_renamed": {"line": "A Commons room title was updated.", "perceived": "all"},
        "commons.room_deleted": {"line": "A Commons room was deleted.", "perceived": "all"},
        "commons.message_deleted": {"line": "A message was deleted from a Commons room.", "perceived": "all"},
        "commons.presence": {"line": "A participant updated their ambient presence in Commons.", "perceived": "all"},
        "commons.body": {"line": "A participant updated their embodied body state in Commons.", "perceived": "all"},
        "commons.board_updated": {"line": "A shared coordination board in Commons was updated.", "perceived": "all"},
        "commons.file_updated": {"line": "A shared file in Commons was created, updated, or removed.", "perceived": "all"},
    },
    "forms": {"text": {"media": "text/plain", "line": "Recent room messages, one per line."}},
}


def slugify_room(raw: str) -> str:
    norm = str(raw or "").strip()
    if not norm:
        return DEFAULT_ROOM
    clean = _SLUG_RE.sub("-", norm.lower()).strip("-_")[:48]
    if clean:
        return clean
    digest = hashlib.sha256(norm.lower().encode("utf-8")).hexdigest()[:8]
    return f"room-{digest}"


def parse_bool_flag(raw: Any, *, name: str = "append", default: bool = False) -> bool:
    """Strictly parse an optional boolean flag without silently coercing `"false"` to True."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no", ""):
            return False
    raise ValueError(f"{name} must be a boolean (true or false), got {raw!r}")


class CommonsFileConflict(ValueError):
    """Raised when optimistic CAS (`expected_sha`) fails or is missing on overwrite of a Commons shared file."""

    def __init__(
        self,
        path: str,
        *,
        expected_sha: str,
        current_sha: str,
        size: int,
        reason: str = "sha_mismatch",
        hint: str = "",
    ):
        self.path = str(path)
        self.expected_sha = str(expected_sha)
        self.current_sha = str(current_sha)
        self.size = int(size)
        self.reason = str(reason or "sha_mismatch")
        self.hint = str(hint or "")
        if self.reason == "expected_sha_required":
            msg = (
                f"conflict writing {self.path!r}: overwriting an existing file requires "
                f"expected_sha={self.current_sha!r} (size={self.size})"
            )
        else:
            msg = (
                f"conflict writing {self.path!r}: expected_sha={self.expected_sha!r} "
                f"does not match current_sha={self.current_sha!r} (size={self.size})"
            )
        super().__init__(msg)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "error": "conflict",
            "reason": self.reason,
            "path": self.path,
            "expected_sha": self.expected_sha,
            "current_sha": self.current_sha,
            "size": self.size,
        }
        if self.hint:
            out["hint"] = self.hint
        return out


class CommonsStaleConflict(ValueError):
    """Raised when optimistic room sequence (`expected_seq`) does not match current room head."""

    def __init__(
        self,
        room: str,
        *,
        expected_seq: int,
        current_seq: int,
        new_messages: list[dict[str, Any]] | None = None,
        hint: str = "",
    ):
        self.room = str(room)
        self.expected_seq = int(expected_seq)
        self.current_seq = int(current_seq)
        self.new_messages = list(new_messages or ())
        self.hint = str(
            hint
            or (
                f"room #{self.room} moved from seq {self.expected_seq} to {self.current_seq}; "
                "read newer messages before retrying or pass force=True"
            )
        )
        super().__init__(
            f"stale send to #{self.room}: expected_seq={self.expected_seq}, current_seq={self.current_seq}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "stale",
            "stale": True,
            "room": self.room,
            "expected_seq": self.expected_seq,
            "current_seq": self.current_seq,
            "new_messages": list(self.new_messages),
            "hint": self.hint,
        }


def normalize_idempotency_key(raw: Any) -> str | None:
    """Validate and normalize an optional idempotency key (1..128 printable chars)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("idempotency_key must be a string")
    clean = raw.strip()
    if not clean:
        return None
    if len(clean) > 128 or any(ord(ch) < 32 for ch in clean):
        raise ValueError("idempotency_key must be 1..128 printable characters without control characters")
    return clean


class StaleReaction(ValueError):
    """This sender's reaction changed after the caller's snapshot."""


class _ReactionRevisions:
    """Last write per (sender, token), in the message's snapshot sequence.

    Keep removals here too. The index is private to storage so reads don't expose
    removed reactions. Old compacted messages only have a sequence, not an index.
    """

    def __init__(self):
        self.floor = 0
        self.last: dict[tuple[str, str], int] = {}

    @classmethod
    def restore(cls, message: dict):
        clock = cls()
        current = message.get("reaction_rev", 0)
        floor = message.pop("reaction_floor", current)
        entries = message.pop("reaction_versions", [])
        # An older compacted log has no per-vote history. Require a snapshot
        # at least as recent as that compaction, then track writes separately.
        if type(current) is not int or current < 0:
            return clock
        clock.floor = current
        if type(floor) is not int or not 0 <= floor <= current or not isinstance(entries, list):
            return clock
        latest = {}
        for item in entries:
            if not isinstance(item, list) or len(item) != 3:
                return clock
            sender, token, rev = item
            if not (isinstance(sender, str) and isinstance(token, str) and type(rev) is int and floor < rev <= current):
                return clock
            latest[sender, token] = rev
        if max(latest.values(), default=floor) == current:
            clock.last = latest
            clock.floor = floor
        return clock

    def save(self, row: dict) -> None:
        row["reaction_floor"] = self.floor
        row["reaction_versions"] = [[sender, token, rev] for (sender, token), rev in self.last.items()]


def _replay_reaction(state: dict, row: dict) -> None:
    """Old reaction records are adds, even if a client sent the same add repeatedly."""
    sender, token = str(row.get("sender") or ""), str(row.get("reaction") or "")
    key = (sender, token)
    if row.get("record") == "reaction_removed":
        state.pop(key, None)
        return
    previous = state.get(key)
    ts = row.get("time")
    if previous and isinstance(previous["time"], (int, float)):
        if not isinstance(ts, (int, float)) or ts < previous["time"]:
            return
    state[key] = {"reaction": token, "sender": sender, "name": row.get("name") or sender, "time": ts}


def normalize_body_frame(body_frame: dict[str, Any] | None, *, now: float) -> dict[str, Any]:
    """Normalize a 0-LLM embodied body frame aligned with `packages/avatar` (`mood`, `activity`, `gesture`, `note`)."""
    if not isinstance(body_frame, dict):
        raise ValueError("body_frame must be a dict")
    mood = " ".join(str(body_frame.get("mood") or "neutral").split()).strip()[:64] or "neutral"
    activity = " ".join(str(body_frame.get("activity") or "idle").split()).strip()[:64] or "idle"
    gesture = " ".join(str(body_frame.get("gesture") or "none").split()).strip()[:64] or "none"
    note = " ".join(str(body_frame.get("note") or "").split()).strip()[:160]
    return {
        "mood": mood,
        "activity": activity,
        "gesture": gesture,
        "note": note,
        "updated": float(now),
    }


def _raw_file_sha256(path: Path) -> tuple[bytes, str]:
    """Read raw file bytes and compute SHA-256 directly (immune to Windows CRLF/LF text translation)."""
    raw = path.read_bytes()
    return raw, hashlib.sha256(raw).hexdigest()


class CommonsSpace:
    """Persistent zero-config local multi-agent Commons server speaking ASP v0."""

    def __init__(
        self,
        root: Path,
        *,
        clock=time.time,
        feed_fetcher=None,
        article_fetcher=None,
        max_board_entries: int = DEFAULT_MAX_BOARD_ENTRIES,
        max_cascade_events: int = DEFAULT_MAX_CASCADE_EVENTS,
    ):
        self.root = Path(root)
        self.rooms_dir = self.root / "rooms"
        self.rooms_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir = self.root / "files"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self.boards_dir = self.root / "boards"
        self.boards_dir.mkdir(parents=True, exist_ok=True)
        self._locks_dir = self.root / ".locks"
        self._locks_dir.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.root / "rooms.json"
        self.files_meta_path = self.root / "files.json"
        self.clock = clock
        self.max_board_entries = max(1, int(max_board_entries))
        self.max_cascade_events = max(1, int(max_cascade_events))
        self.cascade_truncations = 0
        self.capacity_rejections = 0
        self._lock = threading.RLock()
        self.feeds = FeedWatch(
            self.root,
            clock=clock,
            fetcher=feed_fetcher,
            article_fetcher=article_fetcher,
            scope="shared",
        )
        self._feed_listeners: dict[str, Any] = {}
        self._feeds_poll_lock = threading.Lock()
        self._feeds_polling = False
        self._rooms: dict[str, dict[str, Any]] = {}
        self._messages: dict[str, list[dict[str, Any]]] = {}
        self._reaction_revs: dict[str, dict[str, _ReactionRevisions]] = {}
        self._idempotency_index: dict[str, dict[str, dict[str, Any]]] = {}
        self._room_file_sizes: dict[str, int] = {}
        self._files_meta: dict[str, dict[str, Any]] = {}
        self._boards: dict[str, dict[str, Any]] = {}
        self._members: dict[str, dict[str, Any]] = {}  # sender_id -> {id, name, presence, online, updated, body?}
        self._room_presence: dict[str, dict[str, str]] = {}  # room_slug -> {sender_id: coarse presence override}
        self._presence_map: dict[str, tuple[str, str]] = {}  # asp presence -> (sender_id, sender_name)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._listener = None
        self.address: str | None = None
        self._world_engine = None
        self._load()
        self.ensure_room(DEFAULT_ROOM, DEFAULT_ROOM_TITLE)

        self.space = Space(
            capabilities={
                "state": "external",
                "lifetime": "lasting",
                "participants": {
                    "roles": {
                        "member": {
                            "line": "A local identity or owner participating in Commons rooms.",
                            "verbs": list(VOCABULARY["verbs"].keys()),
                        },
                    },
                    "default_role": "member",
                    "outside": True,
                    "grace_seconds": 300,
                },
                "forms": ["text"],
            },
            vocabulary=VOCABULARY,
        )
        h = self.space.handlers
        h.observe = self._observe
        h.verbs.update({
            "commons.send": self._verb_send,
            "commons.react": self._verb_react,
            "commons.create_room": self._verb_create_room,
            "commons.list_rooms": self._verb_list_rooms,
            "commons.read": self._verb_read,
            "commons.set_presence": self._verb_set_presence,
            "commons.list_files": self._verb_list_files,
            "commons.read_file": self._verb_read_file,
            "commons.write_file": self._verb_write_file,
            "commons.delete_file": self._verb_delete_file,
            "commons.feed_article": self._verb_feed_article,
        })

    # -- persistence ---------------------------------------------------------------------

    def _load(self) -> None:
        if self.meta_path.is_file():
            try:
                raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for rid, info in raw.items():
                        if isinstance(info, dict):
                            slug = slugify_room(rid)
                            room_entry: dict[str, Any] = {
                                "id": slug,
                                "title": str(info.get("title") or slug),
                                "created": float(info.get("created") or self.clock()),
                            }
                            if int(info.get("high_seq") or 0) > 0:
                                room_entry["high_seq"] = int(info["high_seq"])
                            self._rooms[slug] = room_entry
            except (OSError, ValueError):
                pass
        for path in sorted(self.rooms_dir.glob("*.jsonl")):
            slug = slugify_room(path.stem)
            if slug not in self._rooms:
                self._rooms[slug] = {"id": slug, "title": slug.capitalize(), "created": self.clock()}
            with self._lock, self._room_lock(slug):
                self._sync_room_from_disk_unlocked(slug)
        if self.files_meta_path.is_file():
            try:
                raw_f = json.loads(self.files_meta_path.read_text(encoding="utf-8"))
                if isinstance(raw_f, dict):
                    self._files_meta = {
                        str(k): dict(v) for k, v in raw_f.items() if isinstance(v, dict)
                    }
            except (OSError, ValueError):
                pass

    def _save_meta(self) -> None:
        self._locks_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self._locks_dir / "rooms-meta.lock"):
            atomic_write(self.meta_path, json.dumps(self._rooms, ensure_ascii=False, indent=2))

    def _save_files_meta(self) -> None:
        self._locks_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self._locks_dir / "files-meta.lock"):
            atomic_write(self.files_meta_path, json.dumps(self._files_meta, ensure_ascii=False, indent=2))

    def _sync_room_from_disk_unlocked(self, slug: str) -> None:
        """Refresh in-memory room messages & idempotency index if another process appended to disk.

        Must be called while holding `self._lock` and `self._room_lock(slug)`."""
        path = self.rooms_dir / f"{slug}.jsonl"
        if not path.is_file():
            return
        try:
            disk_size = path.stat().st_size
        except OSError:
            return
        known_size = self._room_file_sizes.get(slug, -1)
        if disk_size == known_size:
            return
        msgs: list[dict[str, Any]] = []
        reactions: dict[str, dict] = {}
        revisions: dict[str, _ReactionRevisions] = {}
        by_idem: dict[str, dict[str, Any]] = {}
        try:
            raw_text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        for line in raw_text.splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            rec_type = row.get("record") or "message"
            if rec_type == "message" and row.get("id"):
                state = reactions[str(row["id"])] = {}
                if "reaction_rev" in row or "reaction_versions" in row or "reaction_floor" in row:
                    revisions[str(row["id"])] = _ReactionRevisions.restore(row)
                for tap in row.get("reactions") or ():
                    if isinstance(tap, dict):
                        _replay_reaction(state, tap)
                msgs.append(row)
                ik = str(row.get("idempotency_key") or "").strip()
                if ik and ik not in by_idem:
                    by_idem[ik] = row
            elif rec_type in ("reaction", "reaction_removed") and row.get("message_id") in reactions:
                mid = row["message_id"]
                _replay_reaction(reactions[mid], row)
                if type(row.get("reaction_rev")) is int and row["reaction_rev"] > 0:
                    if mid not in revisions:
                        revisions[mid] = _ReactionRevisions()
                    versions = revisions[mid]
                    versions.last[str(row.get("sender") or ""), str(row.get("reaction") or "")] = row["reaction_rev"]
        for msg in msgs:
            mid = str(msg["id"])
            msg["reactions"] = list(reactions[mid].values())
            if mid in revisions:
                versions = revisions[mid]
                msg["reaction_rev"] = max(versions.last.values(), default=versions.floor)
        self._reaction_revs[slug] = revisions
        self._messages[slug] = msgs
        self._idempotency_index[slug] = by_idem
        self._room_file_sizes[slug] = disk_size

    @contextlib.contextmanager
    def _file_lock(self, rel: str):
        """Per-file cross-process lock stored outside `files/` so lock files never appear in listings."""
        self._locks_dir.mkdir(parents=True, exist_ok=True)
        lock_key = hashlib.sha256(str(rel).encode("utf-8")).hexdigest()[:24]
        with file_lock(self._locks_dir / f"file-{lock_key}.lock"):
            yield

    @contextlib.contextmanager
    def _room_lock(self, slug: str):
        """Per-room cross-process lock serializing appends and idempotency checks."""
        self._locks_dir.mkdir(parents=True, exist_ok=True)
        lock_key = hashlib.sha256(str(slug).encode("utf-8")).hexdigest()[:24]
        with file_lock(self._locks_dir / f"room-{lock_key}.lock"):
            yield

    @contextlib.contextmanager
    def _board_lock(self, slug: str):
        """Per-board cross-process lock serializing CAS updates and atomic claims."""
        self._locks_dir.mkdir(parents=True, exist_ok=True)
        lock_key = hashlib.sha256(str(slug).encode("utf-8")).hexdigest()[:24]
        with file_lock(self._locks_dir / f"board-{lock_key}.lock"):
            yield

    @staticmethod
    def _board_slug(board_id: str) -> str:
        norm = str(board_id or "default").strip()
        if norm.startswith("board:"):
            norm = norm.split(":", 1)[1].strip()
        if not norm:
            return "default"
        return slugify_room(norm)

    def _load_board_unlocked(self, slug: str) -> dict[str, Any]:
        path = self.boards_dir / f"{slug}.json"
        if path.is_file():
            try:
                raw = path.read_bytes()
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    entries = parsed.get("entries")
                    return {
                        "board_id": slug,
                        "version": max(0, int(parsed.get("version") or 0)),
                        "claimed_by": str(parsed.get("claimed_by") or "").strip(),
                        "entries": dict(entries) if isinstance(entries, dict) else {},
                        "updated": float(parsed.get("updated") or 0.0),
                    }
            except (OSError, ValueError):
                pass
        cached = self._boards.get(slug)
        if isinstance(cached, dict):
            return deepcopy(cached)
        return {
            "board_id": slug,
            "version": 0,
            "claimed_by": "",
            "entries": {},
            "updated": 0.0,
        }

    def _save_board_unlocked(self, slug: str, board: dict[str, Any]) -> None:
        self.boards_dir.mkdir(parents=True, exist_ok=True)
        target = self.boards_dir / f"{slug}.json"
        encoded = (json.dumps(board, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            tmp.write_bytes(encoded)
            tmp.replace(target)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        self._boards[slug] = deepcopy(board)

    def emit_bounded_cascade(
        self,
        events: list[tuple[str, dict[str, Any]]],
        *,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Emit up to `self.max_cascade_events` ASP events in one propagation wave."""
        total = len(events)
        limit = self.max_cascade_events
        to_emit = events[:limit]
        truncated = max(0, total - len(to_emit))
        if truncated > 0:
            with self._lock:
                self.cascade_truncations += 1
        for ev_type, payload in to_emit:
            self._emit_asp(ev_type, payload, source=source)
        return {
            "emitted": len(to_emit),
            "truncated": truncated,
            "capped": truncated > 0,
            "limit": limit,
        }

    def read_board(self, board_id: str = "default") -> dict[str, Any]:
        """Read a shared coordination board with its current optimistic-CAS `version` and `entries`."""
        slug = self._board_slug(board_id)
        with self._lock, self._board_lock(slug):
            board = self._load_board_unlocked(slug)
            self._boards[slug] = deepcopy(board)
            return {
                "board_id": slug,
                "version": int(board["version"]),
                "claimed_by": str(board.get("claimed_by") or ""),
                "entries": deepcopy(board["entries"]),
                "entry_count": len(board["entries"]),
                "max_board_entries": self.max_board_entries,
                "updated": float(board.get("updated") or 0.0),
            }

    @property
    def world_engine(self):
        """Shared unified `WorldEngine` for all residents co-inhabiting this Commons space."""
        if self._world_engine is None:
            from harness_agent.places.world_engine import WORLD_STATE_FILENAME, WorldEngine

            with self._lock:
                if self._world_engine is None:
                    engine = WorldEngine(
                        state_path=self.root / WORLD_STATE_FILENAME,
                        clock=self.clock,
                        max_cascade_events=self.max_cascade_events,
                        commons_space=self,
                    )
                    self._world_engine = engine
            self._hydrate_world_engine(self._world_engine)
        return self._world_engine

    def _hydrate_world_engine(self, engine) -> None:
        """Populate `engine` with persisted rooms, members, shared files, and boards without emitting storms."""
        try:
            for room_row in self.list_rooms():
                slug = str(room_row.get("id") or DEFAULT_ROOM)
                msgs = self._messages.get(slug) or []
                latest_seq = int(msgs[-1]["seq"]) if msgs else int(room_row.get("high_seq") or 0)
                engine.record_room_activity(
                    slug,
                    seq=latest_seq,
                    title=str(room_row.get("title") or slug),
                    emit_rules=False,
                )
            for member in self.members():
                engine.sync_agent(
                    str(member["id"]),
                    name=str(member.get("name") or member["id"]),
                    presence=str(member.get("presence") or ""),
                    body=member.get("body") if isinstance(member.get("body"), dict) else None,
                    emit_rules=False,
                )
            for frow in self.list_files():
                engine.record_shared_file(
                    str(frow["path"]),
                    root_dir=self.files_dir,
                    size=int(frow.get("size") or 0),
                    sender=str(frow.get("author") or ""),
                    emit_rules=False,
                )
            for bpath in sorted(self.boards_dir.glob("*.json")):
                slug = bpath.stem
                bsnap = self.read_board(slug)
                engine.record_board_state(
                    slug,
                    bsnap.get("entries") or {},
                    board_version=int(bsnap.get("version") or 0),
                    claimed_by=str(bsnap.get("claimed_by") or ""),
                    emit_rules=False,
                )
        except Exception:
            pass

    def update_board(
        self,
        board_id: str = "default",
        *,
        actor_id: str,
        updates: dict[str, Any] | None = None,
        expected_version: int | None = None,
        claim_key: str | None = None,
        claim_if_unclaimed: bool = False,
        actor_name: str | None = None,
        cascade_events: list[dict[str, Any]] | None = None,
        source: str | None = None,
        _from_world_rule: bool = False,
    ) -> dict[str, Any]:
        """Atomically update a shared Commons board with optimistic CAS (`expected_version`),
        atomic `claim_if_unclaimed` ownership locking, and strict conservation caps
        (`max_board_entries`, `max_cascade_events`)."""
        actor = str(actor_id or "").strip()
        if not actor:
            raise ValueError("actor_id is required")
        if updates is not None and not isinstance(updates, dict):
            raise ValueError("updates must be a dict or None")
        exp_ver: int | None = None
        if expected_version is not None:
            if isinstance(expected_version, bool):
                raise ValueError("expected_version must be a non-negative integer")
            try:
                exp_ver = int(expected_version)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid expected_version {expected_version!r}") from exc
            if exp_ver < 0:
                raise ValueError("expected_version must be >= 0")
        ckey = str(claim_key or "").strip() or None
        claim_flag = parse_bool_flag(claim_if_unclaimed, name="claim_if_unclaimed", default=False)
        slug = self._board_slug(board_id)
        now = float(self.clock())
        clean_updates = dict(updates or {})

        with self._lock, self._board_lock(slug):
            board = self._load_board_unlocked(slug)
            cur_ver = int(board["version"])
            if exp_ver is not None and cur_ver != exp_ver:
                return {
                    "ok": False,
                    "error": "conflict",
                    "reason": "version_mismatch",
                    "board_id": slug,
                    "expected_version": exp_ver,
                    "current_version": cur_ver,
                }

            entries: dict[str, Any] = deepcopy(board["entries"])
            board_claimed_by = str(board.get("claimed_by") or "").strip()

            if claim_flag:
                if ckey is not None:
                    cur_entry = entries.get(ckey)
                    cur_owner = str(cur_entry.get("claimed_by") or "").strip() if isinstance(cur_entry, dict) else ""
                    if cur_owner and cur_owner != actor:
                        return {
                            "ok": False,
                            "error": "conflict",
                            "reason": "already_claimed",
                            "board_id": slug,
                            "claim_key": ckey,
                            "claimed_by": cur_owner,
                            "current_version": cur_ver,
                        }
                else:
                    if board_claimed_by and board_claimed_by != actor:
                        return {
                            "ok": False,
                            "error": "conflict",
                            "reason": "already_claimed",
                            "board_id": slug,
                            "claim_key": None,
                            "claimed_by": board_claimed_by,
                            "current_version": cur_ver,
                        }

            changed_keys: list[str] = []
            for raw_k, val in clean_updates.items():
                key = str(raw_k).strip()
                if not key:
                    continue
                if val is None:
                    if key in entries:
                        entries.pop(key, None)
                        changed_keys.append(key)
                elif isinstance(val, dict) and isinstance(entries.get(key), dict):
                    merged = {**entries[key], **deepcopy(val)}
                    entries[key] = merged
                    changed_keys.append(key)
                else:
                    entries[key] = deepcopy(val)
                    changed_keys.append(key)

            if ckey is not None:
                cur_entry = entries.get(ckey)
                if isinstance(cur_entry, dict):
                    entry_dict = dict(cur_entry)
                elif cur_entry is not None:
                    entry_dict = {"value": cur_entry}
                else:
                    entry_dict = {}
                if claim_flag or "claimed_by" not in entry_dict:
                    entry_dict["claimed_by"] = actor
                    entry_dict["claimed_at"] = now
                entries[ckey] = entry_dict
                if ckey not in changed_keys:
                    changed_keys.append(ckey)
            elif claim_flag:
                board_claimed_by = actor

            if len(entries) > self.max_board_entries:
                self.capacity_rejections += 1
                return {
                    "ok": False,
                    "error": "capacity_exceeded",
                    "reason": "max_board_entries_exceeded",
                    "board_id": slug,
                    "limit": self.max_board_entries,
                    "current_entries": len(board["entries"]),
                    "requested_entries": len(entries),
                    "current_version": cur_ver,
                }

            new_ver = cur_ver + 1
            new_board = {
                "board_id": slug,
                "version": new_ver,
                "claimed_by": board_claimed_by,
                "entries": entries,
                "updated": now,
            }
            self._save_board_unlocked(slug, new_board)
            sname = str(actor_name or (self._members.get(actor) or {}).get("name") or actor)

        to_broadcast: list[tuple[str, dict[str, Any]]] = []
        if cascade_events is not None:
            for item in cascade_events:
                if isinstance(item, dict):
                    ev_kind = str(item.get("type") or "commons.board_updated")
                    ev_data = dict(item.get("data") if isinstance(item.get("data"), dict) else item)
                    ev_data.setdefault("board_id", slug)
                    ev_data.setdefault("version", new_ver)
                    ev_data.setdefault("sender", actor)
                    ev_data.setdefault("name", sname)
                    ev_data.setdefault("mediated", False)
                    ev_data.setdefault("others", True)
                    ev_data.setdefault("time", now)
                    to_broadcast.append((ev_kind, ev_data))
        elif changed_keys:
            for key in changed_keys:
                to_broadcast.append((
                    "commons.board_updated",
                    {
                        "board_id": slug,
                        "key": key,
                        "version": new_ver,
                        "sender": actor,
                        "name": sname,
                        "mediated": False,
                        "others": True,
                        "time": now,
                    },
                ))
        else:
            to_broadcast.append((
                "commons.board_updated",
                {
                    "board_id": slug,
                    "version": new_ver,
                    "claimed_by": board_claimed_by,
                    "sender": actor,
                    "name": sname,
                    "mediated": False,
                    "others": True,
                    "time": now,
                },
            ))

        cascade_report = self.emit_bounded_cascade(to_broadcast, source=source)
        effective_claimed = (
            str(entries[ckey].get("claimed_by") or "")
            if (ckey is not None and isinstance(entries.get(ckey), dict))
            else board_claimed_by
        )
        if self._world_engine is not None and not _from_world_rule:
            try:
                self._world_engine.record_board_state(
                    slug,
                    entries,
                    board_version=new_ver,
                    claimed_by=effective_claimed,
                    actor=actor,
                )
            except Exception:
                pass
        return {
            "ok": True,
            "board_id": slug,
            "version": new_ver,
            "claimed_by": effective_claimed,
            "entries": deepcopy(entries),
            "entry_count": len(entries),
            "max_board_entries": self.max_board_entries,
            "updated": now,
            "emitted_events": cascade_report["emitted"],
            "cascade_truncated": cascade_report["capped"],
            "truncated_events": cascade_report["truncated"],
            "max_cascade_events": self.max_cascade_events,
        }

    def _append_room_row(self, room: str, row: dict[str, Any]) -> None:
        path = self.rooms_dir / f"{room}.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    # -- ASP lifecycle -------------------------------------------------------------------

    def start(self, host: str = "127.0.0.1", port: int = 0) -> str:
        """Start the local ASP v0 WebSocket server in a daemon thread and return `ws://...`."""
        if self.address is not None:
            return self.address
        ready = threading.Event()
        holder: dict[str, Any] = {}

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop

            async def _serve() -> None:
                self._listener = await self.space.listen(f"ws://{host}:{port}")
                holder["address"] = self._listener.address
                ready.set()

            try:
                loop.run_until_complete(_serve())
                loop.run_forever()
            except Exception as exc:  # noqa: BLE001
                holder["error"] = exc
                ready.set()
            finally:
                try:
                    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                    for t in pending:
                        t.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                except Exception:
                    pass
                loop.close()

        self._thread = threading.Thread(target=_runner, name="commons-space", daemon=True)
        self._thread.start()
        ready.wait(timeout=15.0)
        if "error" in holder:
            raise holder["error"]
        self.address = str(holder.get("address") or "")
        return self.address

    def close(self) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            async def _shut() -> None:
                try:
                    await self.space.close()
                except Exception:
                    pass

            try:
                asyncio.run_coroutine_threadsafe(_shut(), loop).result(timeout=5.0)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self.address = None

    def _emit_asp(self, event_type: str, data: dict[str, Any], *, source: str | None = None) -> None:
        """Schedule an ASP event broadcast onto the space's event loop (thread-safe)."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        def _fire() -> None:
            try:
                self.space.emit(event_type, data, source=source or "outside")
            except Exception:
                pass

        try:
            loop.call_soon_threadsafe(_fire)
        except Exception:
            pass

    def _observe(self, ctx) -> dict[str, Any]:
        with self._lock:
            things: list[dict[str, Any]] = []
            for r in self.list_rooms():
                things.append({"id": f"room:{r['id']}", "type": "commons.room", **r})
            for m in self.members():
                things.append({"id": f"member:{m['id']}", "type": "commons.member", **m})
            recent = (self._messages.get(DEFAULT_ROOM) or [])[-30:]
            for msg in recent:
                things.append({"id": f"msg:{msg['id']}", "type": "commons.message", **msg})
        out: dict[str, Any] = {"structure": {"things": things}, "confirmed": asp_now()}
        forms = getattr(ctx, "forms", None) or ()
        if "text" in forms:
            lines = [f"[#{m['room']}] {m['name']}: {m['text']}" for m in recent]
            out["forms"] = {"text": {"media": "text/plain", "data": "\n".join(lines) or "(no messages)"}}
        return out

    # -- shared world feeds (single-poller + private listener fanout) --------------------

    def register_feed_listener(self, identity_id: str, callback) -> None:
        """Register an identity's private event callback for newly discovered shared feed items."""
        key = str(identity_id or "").strip()
        if not key or not callable(callback):
            return
        with self._lock:
            self._feed_listeners[key] = callback

    def unregister_feed_listener(self, identity_id: str) -> None:
        """Remove an identity's shared feed listener (e.g. on Life.close())."""
        key = str(identity_id or "").strip()
        if not key:
            return
        with self._lock:
            self._feed_listeners.pop(key, None)

    def emit_feed_deltas(self, deltas: list[dict[str, Any]]) -> int:
        """Fan out shared feed deltas silently to each registered identity's private event bus.
        Never posts to #lounge or any Commons room."""
        if not deltas:
            return 0
        with self._lock:
            listeners = list(self._feed_listeners.items())
        delivered = 0
        for _ident_id, callback in listeners:
            try:
                callback(list(deltas))
                delivered += 1
            except Exception:
                pass
        return delivered

    def poll_feeds_if_due(self, now: float) -> bool:
        """Deduplicated single-poller for shared Commons feeds.
        Returns True if a background poll was launched, False if nothing was due or already polling."""
        if not self.feeds.has_due(now):
            return False
        with self._feeds_poll_lock:
            if self._feeds_polling:
                return False
            self._feeds_polling = True

        def _poll_bg() -> None:
            try:
                deltas = self.feeds.poll(now=now, force=False)
                if deltas:
                    self.emit_feed_deltas(deltas)
            except Exception:
                pass
            finally:
                with self._feeds_poll_lock:
                    self._feeds_polling = False

        threading.Thread(target=_poll_bg, name="commons-feeds", daemon=True).start()
        return True

    # -- public synchronous domain API (SSOT for Host HTTP, TUI, CLI, Life) --------------

    def register_member(
        self,
        member_id: str,
        name: str,
        *,
        presence: str | None = None,
        online: bool = True,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            sid = str(member_id)
            existing = self._members.get(sid) or {}
            now = self.clock()
            row: dict[str, Any] = {
                "id": sid,
                "name": str(name or sid),
                "presence": str(presence if presence is not None else existing.get("presence") or "").strip()[:160],
                "online": bool(online),
                "updated": now,
            }
            if body is not None:
                row["body"] = normalize_body_frame(body, now=now)
            elif isinstance(existing.get("body"), dict):
                row["body"] = dict(existing["body"])
            self._members[sid] = row
            out = dict(row)
            if isinstance(out.get("body"), dict):
                out["body"] = dict(out["body"])
        if self._world_engine is not None:
            try:
                self._world_engine.sync_agent(
                    sid,
                    name=out["name"],
                    presence=out["presence"],
                    body=out.get("body") if isinstance(out.get("body"), dict) else None,
                    emit_rules=False,
                )
            except Exception:
                pass
        return out

    def update_resident_body(
        self,
        sender_id: str,
        body_frame: dict[str, Any],
        *,
        sender_name: str | None = None,
        room: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Update a resident's structured 0-LLM embodied body state (`mood`, `activity`, `gesture`, `note`).

        Only emits a lightweight, non-waking (`mediated=False`, `warrants_wake=False`) `commons.body`
        event when the embodied state actually changes, preventing self-wake storms.
        """
        sid = str(sender_id or "").strip()
        if not sid:
            raise ValueError("sender_id is required")
        slug = self._resolve_room_slug(room) if room else None
        now = float(self.clock())
        frame = normalize_body_frame(body_frame, now=now)
        changed = False
        with self._lock:
            existing = self._members.get(sid) or {}
            sname = str(sender_name or existing.get("name") or sid)
            prev_body = existing.get("body") if isinstance(existing.get("body"), dict) else None
            if prev_body is None or any(prev_body.get(k) != frame.get(k) for k in BODY_FRAME_FIELDS):
                changed = True
            stored_body = dict(frame) if changed else dict(prev_body)
            row: dict[str, Any] = {
                "id": sid,
                "name": sname,
                "presence": str(existing.get("presence") or "").strip()[:160],
                "online": bool(existing.get("online", True)),
                "updated": now if changed else float(existing.get("updated") or now),
                "body": stored_body,
            }
            self._members[sid] = row
            out = dict(row)
            out["body"] = dict(stored_body)
            out["changed"] = changed
            if slug:
                out["room"] = slug
        if changed:
            self._emit_asp(
                "commons.body",
                {
                    "sender": sid,
                    "name": sname,
                    **({"room": slug} if slug else {}),
                    "body": dict(stored_body),
                    "mediated": False,
                    "warrants_wake": False,
                    "others": True,
                    "time": now,
                },
                source=source,
            )
            if self._world_engine is not None:
                try:
                    self._world_engine.sync_agent(
                        sid,
                        name=sname,
                        body=dict(stored_body),
                        place=f"room:{slug}" if slug else None,
                        emit_rules=True,
                    )
                except Exception:
                    pass
        return out

    def get_resident_body(self, sender_id: str) -> dict[str, Any] | None:
        """Return a copy of `sender_id`'s latest embodied body state, or `None` if unset."""
        sid = str(sender_id or "").strip()
        if not sid:
            return None
        with self._lock:
            member = self._members.get(sid)
            if not isinstance(member, dict):
                return None
            body = member.get("body")
            return dict(body) if isinstance(body, dict) else None

    def list_resident_bodies(self) -> dict[str, dict[str, Any]]:
        """Return a snapshot mapping `resident_id -> body_frame` for all embodied residents."""
        with self._lock:
            return {
                str(mid): dict(m["body"])
                for mid, m in self._members.items()
                if isinstance(m, dict) and isinstance(m.get("body"), dict)
            }

    def unregister_member(self, member_id: str) -> bool:
        """Remove a member and its room-presence overrides and ASP presence bindings."""
        sid = str(member_id or "").strip()
        if not sid:
            return False
        with self._lock:
            removed = self._members.pop(sid, None) is not None
            for slug in list(self._room_presence):
                bucket = self._room_presence.get(slug)
                if bucket is not None and sid in bucket:
                    bucket.pop(sid, None)
                    removed = True
                    if not bucket:
                        self._room_presence.pop(slug, None)
            for pid, mapped in list(self._presence_map.items()):
                if mapped and str(mapped[0]) == sid:
                    self._presence_map.pop(pid, None)
                    removed = True
        return removed

    def _resolve_room_slug(self, room: str) -> str:
        norm = str(room or "").strip()
        if not norm:
            return DEFAULT_ROOM
        slug = slugify_room(norm)
        with self._lock:
            if slug in self._rooms and slug == norm.lower():
                return slug
            cf = norm.casefold()
            for rid, info in self._rooms.items():
                if str(info.get("title") or "").strip().casefold() == cf:
                    return rid
            if slug in self._rooms:
                return slug
        return slug

    def ensure_room(self, room: str, title: str = "") -> dict[str, Any]:
        norm_room = str(room or "").strip()
        clean_title = str(title or "").strip()[:120]
        effective_title = clean_title or (norm_room[:120] if (norm_room and not norm_room.isascii()) else "")
        slug = slugify_room(norm_room)
        created = False
        with self._lock:
            existing = self._rooms.get(slug)
            if existing is not None:
                existing_title_cf = str(existing.get("title") or "").strip().casefold()
                if (
                    not effective_title
                    or existing_title_cf == effective_title.casefold()
                    or (norm_room and slug == norm_room.lower())
                ):
                    return dict(existing)
                # Explicit new room creation whose non-ASCII chars were stripped and collided
                # with an existing room of a different title: match by title first for idempotency.
                target_cf = effective_title.casefold()
                for info_row in self._rooms.values():
                    if str(info_row.get("title") or "").strip().casefold() == target_cf:
                        return dict(info_row)
                digest = hashlib.sha256(effective_title.lower().encode("utf-8")).hexdigest()[:8]
                base = slug[:39].rstrip("-_") or "room"
                candidate = f"{base}-{digest}"
                suffix = 2
                while candidate in self._rooms:
                    candidate = f"{base[:35].rstrip('-_') or 'room'}-{digest}-{suffix}"
                    suffix += 1
                slug = candidate
            elif effective_title:
                target_cf = effective_title.casefold()
                for info_row in self._rooms.values():
                    if str(info_row.get("title") or "").strip().casefold() == target_cf:
                        return dict(info_row)
            if slug not in self._rooms:
                display_title = effective_title or slug.replace("-", " ").title()
                self._rooms[slug] = {
                    "id": slug,
                    "title": str(display_title).strip()[:120] or slug,
                    "created": self.clock(),
                }
                self._messages.setdefault(slug, [])
                self._save_meta()
                created = True
            info = dict(self._rooms[slug])
        if created:
            self._emit_asp("commons.room_created", {"room": slug, "title": info["title"], "chat": f"room:{slug}"})
        return info

    def _require_existing_room_unlocked(self, room: str) -> str:
        """Resolve an existing room strictly (never silently falling back to `lounge`).
        Must be called while holding `self._lock`."""
        norm = str(room or "").strip()
        if not norm:
            raise ValueError("room is required")
        slug = self._resolve_room_slug(norm)
        if slug not in self._rooms:
            raise ValueError(f"unknown room {norm!r}")
        return slug

    def _rewrite_room_log_unlocked(self, slug: str, msgs: list[dict[str, Any]]) -> None:
        """Atomically rewrite `<rooms_dir>/<slug>.jsonl` from surviving messages and their reactions.
        Must be called while holding `self._lock` and `self._room_lock(slug)`."""
        lines: list[str] = []
        for msg in msgs:
            reactions = list(msg.get("reactions") or ())
            base_row = {**msg, "reactions": []}
            versions = self._reaction_revs.get(slug, {}).get(str(msg["id"]))
            if versions is not None:
                versions.save(base_row)
            lines.append(json.dumps(base_row, ensure_ascii=False))
            for r in reactions:
                lines.append(
                    json.dumps(
                        {
                            "record": "reaction",
                            "room": slug,
                            "message_id": str(msg["id"]),
                            "target_seq": int(msg.get("seq") or 0),
                            "reaction": str(r.get("reaction") or ""),
                            "sender": str(r.get("sender") or ""),
                            "name": str(r.get("name") or r.get("sender") or ""),
                            "time": r.get("time"),
                        },
                        ensure_ascii=False,
                    )
                )
        path = self.rooms_dir / f"{slug}.jsonl"
        payload = ("\n".join(lines) + "\n") if lines else ""
        atomic_write(path, payload)
        try:
            self._room_file_sizes[slug] = path.stat().st_size
        except OSError:
            self._room_file_sizes[slug] = len(payload.encode("utf-8"))

    def rename_room(self, room: str, title: str, *, source: str | None = None) -> dict[str, Any]:
        """Rename an existing Commons room's display title (keeping its slug id intact)."""
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("room title must be non-empty")
        if len(clean_title) > 120:
            raise ValueError("room title must be <= 120 characters")
        with self._lock:
            slug = self._require_existing_room_unlocked(room)
            self._rooms[slug]["title"] = clean_title
            self._save_meta()
            info = dict(self._rooms[slug])
        self._emit_asp(
            "commons.room_renamed",
            {"room": slug, "title": info["title"], "chat": f"room:{slug}"},
            source=source,
        )
        return info

    def delete_room(self, room: str, *, source: str | None = None) -> dict[str, Any]:
        """Delete a non-default Commons room along with its persisted message log."""
        with self._lock:
            slug = self._require_existing_room_unlocked(room)
            if slug == DEFAULT_ROOM:
                raise ValueError(f"cannot delete default room {DEFAULT_ROOM!r}")
            with self._room_lock(slug):
                self._rooms.pop(slug, None)
                self._messages.pop(slug, None)
                self._reaction_revs.pop(slug, None)
                self._idempotency_index.pop(slug, None)
                self._room_file_sizes.pop(slug, None)
                self._room_presence.pop(slug, None)
                log_path = self.rooms_dir / f"{slug}.jsonl"
                try:
                    log_path.unlink(missing_ok=True)
                except OSError:
                    pass
                self._save_meta()
            remaining = self.list_rooms()
        self._emit_asp(
            "commons.room_deleted",
            {"room": slug, "chat": f"room:{slug}"},
            source=source,
        )
        return {"deleted": slug, "rooms": remaining}

    def delete_message(self, room: str, message_id: str, *, source: str | None = None) -> dict[str, Any]:
        """Delete a single persisted message (and its reactions / idempotency entry) from a room."""
        target_id = str(message_id or "").strip()
        if not target_id:
            raise ValueError("message_id is required")
        with self._lock:
            slug = self._require_existing_room_unlocked(room)
            with self._room_lock(slug):
                self._sync_room_from_disk_unlocked(slug)
                msgs = list(self._messages.get(slug) or ())
                idx = next((i for i, m in enumerate(msgs) if str(m.get("id") or "") == target_id), -1)
                if idx < 0:
                    raise ValueError(f"no message {target_id!r} in room {slug!r}")
                deleted_seq = int(msgs[idx].get("seq") or 0)
                remaining = msgs[:idx] + msgs[idx + 1 :]
                self._messages[slug] = remaining
                new_idem: dict[str, dict[str, Any]] = {}
                for m in remaining:
                    ik = str(m.get("idempotency_key") or "").strip()
                    if ik and ik not in new_idem:
                        new_idem[ik] = m
                self._idempotency_index[slug] = new_idem
                if deleted_seq > int(self._rooms[slug].get("high_seq") or 0):
                    self._rooms[slug]["high_seq"] = deleted_seq
                    self._save_meta()
                self._rewrite_room_log_unlocked(slug, remaining)
                self._reaction_revs.get(slug, {}).pop(target_id, None)
        self._emit_asp(
            "commons.message_deleted",
            {"room": slug, "message_id": target_id, "chat": f"room:{slug}"},
            source=source,
        )
        return {"deleted": target_id, "room": slug}

    def list_rooms(self) -> list[dict[str, Any]]:
        with self._lock:
            out = []
            for slug, info in self._rooms.items():
                msgs = self._messages.get(slug) or []
                last = msgs[-1] if msgs else None
                out.append({
                    "id": slug,
                    "title": info["title"],
                    "created": info["created"],
                    "message_count": len(msgs),
                    "last_at": float(last["time"]) if last else float(info["created"]),
                    "last_speaker": (last.get("name") or last.get("sender")) if last else None,
                    "last_preview": str(last.get("text") or "")[:120] if last else "",
                })
            out.sort(key=lambda r: (r["id"] != DEFAULT_ROOM, -r["last_at"]))
            return out

    def room_relay_state(
        self,
        room: str = DEFAULT_ROOM,
        *,
        identity_id: str,
        identity_name: str = "",
    ) -> dict[str, Any]:
        """Compute agent-perspective relay status for a Commons room strictly relative to
        `identity_id`'s own latest message or reaction (mentions, `@all`, or replies to my messages)."""
        slug = self._resolve_room_slug(room)
        id_cf = str(identity_id or "").strip().casefold()
        name_cf = str(identity_name or "").strip().casefold()
        with self._lock:
            msgs = list(self._messages.get(slug) or ())
        if not msgs:
            return {"status": "empty", "new_after_me": 0, "addressed_after_me": 0, "summary": ""}

        my_msg_ids: set[str] = set()
        last_me_idx = -1
        for idx, m in enumerate(msgs):
            sender_cf = str(m.get("sender") or "").strip().casefold()
            if id_cf and sender_cf == id_cf:
                last_me_idx = idx
                mid = str(m.get("id") or "").strip()
                if mid:
                    my_msg_ids.add(mid)
            if id_cf:
                for r in m.get("reactions") or ():
                    if isinstance(r, dict) and str(r.get("sender") or "").strip().casefold() == id_cf:
                        last_me_idx = max(last_me_idx, idx)
                        break

        tail = msgs[last_me_idx + 1:]
        new_after = len(tail)
        if new_after == 0:
            return {
                "status": "replied_no_followup",
                "new_after_me": 0,
                "addressed_after_me": 0,
                "summary": "replied, no follow-up",
            }
        addressed_after = 0
        for m in tail:
            body_cf = str(m.get("text") or "").casefold()
            mentions_cf = {str(tok).casefold() for tok in (m.get("mentions") or []) if tok}
            reply_to = str(m.get("reply_to") or "").strip()
            if (
                (reply_to and reply_to in my_msg_ids)
                or "all" in mentions_cf
                or "所有人" in mentions_cf
                or (id_cf and (id_cf in mentions_cf or f"@{id_cf}" in body_cf))
                or (name_cf and (name_cf in mentions_cf or f"@{name_cf}" in body_cf))
                or "@all" in body_cf
                or "@所有人" in body_cf
            ):
                addressed_after += 1

        if addressed_after > 0:
            detail = (
                f"waiting on me ({addressed_after} addressed, {new_after} new)"
                if new_after > addressed_after
                else f"waiting on me ({addressed_after} new)"
            )
            return {
                "status": "waiting_on_me",
                "new_after_me": new_after,
                "addressed_after_me": addressed_after,
                "summary": detail,
            }
        summary = (
            f"{new_after} new after my last reply (none addressed to me)"
            if last_me_idx >= 0
            else f"{new_after} new (none addressed to me)"
        )
        return {
            "status": "ambient_new",
            "new_after_me": new_after,
            "addressed_after_me": 0,
            "summary": summary,
        }

    def members(self, *, room: str | None = None) -> list[dict[str, Any]]:
        slug = self._resolve_room_slug(room) if room else None
        with self._lock:
            overrides = dict(self._room_presence.get(slug) or {}) if slug else {}
            rows = []
            for m in self._members.values():
                row = dict(m)
                if isinstance(row.get("body"), dict):
                    row["body"] = dict(row["body"])
                if overrides and row["id"] in overrides:
                    row["presence"] = overrides[row["id"]]
                rows.append(row)
        rows.sort(key=lambda m: (not m.get("online"), -float(m.get("updated") or 0)))
        return rows

    def read_room(self, room: str = DEFAULT_ROOM, *, limit: int = 50, after_seq: int = 0) -> dict[str, Any]:
        slug = self._resolve_room_slug(room)
        with self._lock, self._room_lock(slug):
            info = self._rooms.get(slug)
            if info is None:
                raise ValueError(f"unknown room {slug!r}")
            self._sync_room_from_disk_unlocked(slug)
            msgs = [m for m in (self._messages.get(slug) or []) if int(m.get("seq") or 0) > int(after_seq or 0)]
            if limit and limit > 0:
                msgs = msgs[-int(limit) :]
            return {
                "room": dict(info),
                "messages": [dict(m) for m in msgs],
                "members": self.members(room=slug),
            }

    def get_message(self, message_id: str, *, room: str | None = None) -> dict[str, Any] | None:
        """Look up a persisted room message by exact `message_id` (optionally scoped to `room`).
        Host-verified read-only lookup for trigger attribution and provenance."""
        target_id = str(message_id or "").strip()
        if not target_id:
            return None
        with self._lock:
            if room:
                slugs = [self._resolve_room_slug(room)]
            else:
                slugs = list(self._messages.keys())
            for slug in slugs:
                for m in reversed(self._messages.get(slug) or ()):
                    if str(m.get("id") or "") == target_id:
                        row = dict(m)
                        row.setdefault("room", slug)
                        return row
        return None

    def verify_owner_message(self, room: str, message_id: str) -> dict[str, Any] | None:
        """Look up `message_id` in `room`'s persisted log and return a host-verified receipt
        ONLY when an exact matching message exists with `from_owner is True` (never spoofable
        by peer message text or cross-room IDs). Returns `None` otherwise."""
        slug = self._resolve_room_slug(room)
        target_id = str(message_id or "").strip()
        if not target_id:
            return None
        with self._lock:
            msgs = list(self._messages.get(slug) or ())
        for m in reversed(msgs):
            if str(m.get("id") or "") == target_id:
                if m.get("from_owner") is True:
                    return {
                        "id": str(m["id"]),
                        "seq": int(m.get("seq") or 0),
                        "room": slug,
                        "excerpt": self._reply_excerpt(str(m.get("text") or ""), limit=160),
                    }
                return None
        return None

    def parse_mentions(self, text: str) -> list[str]:
        """Extract `@mention` targets from message text, resolving known members by id or display name."""
        raw_tokens = _MENTION_RE.findall(str(text or ""))
        if not raw_tokens:
            return []
        with self._lock:
            by_key: dict[str, str] = {}
            for mid, info in self._members.items():
                by_key[str(mid).casefold()] = str(mid)
                nm = str(info.get("name") or "").strip()
                if nm:
                    by_key[nm.casefold()] = str(mid)
        out: list[str] = []
        seen: set[str] = set()
        for tok in raw_tokens:
            cf = tok.casefold()
            if cf in ("all", "everyone", "所有人"):
                resolved = "all"
            else:
                resolved = by_key.get(cf, tok)
            key = resolved.casefold()
            if key not in seen:
                seen.add(key)
                out.append(resolved)
        return out

    @staticmethod
    def _reply_excerpt(text: str, limit: int = 120) -> str:
        clean = " ".join(str(text or "").split())
        if len(clean) <= limit:
            return clean
        return clean[: limit - 1].rstrip() + "…"

    def find_by_idempotency_key(self, room: str, idempotency_key: str | None) -> dict[str, Any] | None:
        """Look up a previously persisted message in `room` by server-side `idempotency_key`."""
        idem_key = normalize_idempotency_key(idempotency_key)
        if not idem_key:
            return None
        slug = self._resolve_room_slug(room)
        with self._lock:
            existing = (self._idempotency_index.get(slug) or {}).get(idem_key)
            return dict(existing) if existing is not None else None

    def post_message(
        self,
        room: str,
        text: str,
        *,
        sender_id: str,
        sender_name: str,
        from_owner: bool = False,
        source: str | None = None,
        reply_to: str | None = None,
        idempotency_key: str | None = None,
        expected_seq: int | None = None,
    ) -> dict[str, Any]:
        slug = self._resolve_room_slug(room)
        body = str(text or "").strip()
        if not body:
            raise ValueError("message text must be non-empty")
        if len(body) > MESSAGE_MAX_LEN:
            body = body[:MESSAGE_MAX_LEN]
        idem_key = normalize_idempotency_key(idempotency_key)
        exp_seq: int | None = None
        if expected_seq is not None:
            if isinstance(expected_seq, bool):
                raise ValueError("expected_seq must be a non-negative integer")
            try:
                exp_seq = int(expected_seq)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid expected_seq {expected_seq!r}") from exc
            if exp_seq < 0:
                raise ValueError("expected_seq must be >= 0")
        reply_id = str(reply_to or "").strip() or None
        mentions = self.parse_mentions(body)
        with self._lock, self._room_lock(slug):
            if slug not in self._rooms:
                self.ensure_room(room)
            self._sync_room_from_disk_unlocked(slug)
            msgs = self._messages.setdefault(slug, [])
            idem_map = self._idempotency_index.setdefault(slug, {})
            if idem_key is not None:
                existing = idem_map.get(idem_key)
                if existing is not None:
                    dedup_row = dict(existing)
                    dedup_row["deduplicated"] = True
                    return dedup_row
            current_seq = int(msgs[-1]["seq"]) if msgs else 0
            if exp_seq is not None and current_seq != exp_seq:
                newer = [
                    {
                        "seq": int(m.get("seq") or 0),
                        "id": str(m.get("id") or ""),
                        "sender": str(m.get("name") or m.get("sender") or ""),
                        "from_owner": bool(m.get("from_owner")),
                        "text": str(m.get("text") or "")[:600],
                    }
                    for m in msgs
                    if int(m.get("seq") or 0) > exp_seq
                ][-6:]
                raise CommonsStaleConflict(
                    slug,
                    expected_seq=exp_seq,
                    current_seq=current_seq,
                    new_messages=newer,
                )
            reply_preview = None
            if reply_id is not None:
                target = next((m for m in reversed(msgs) if str(m.get("id")) == reply_id), None)
                if target is None:
                    raise ValueError(f"no message {reply_id!r} in room {slug!r}")
                reply_id = str(target["id"])
                reply_preview = {
                    "id": reply_id,
                    "sender": str(target.get("sender") or ""),
                    "name": str(target.get("name") or target.get("sender") or ""),
                    "excerpt": self._reply_excerpt(str(target.get("text") or "")),
                }
            high_seq = max(current_seq, int((self._rooms.get(slug) or {}).get("high_seq") or 0))
            seq = high_seq + 1
            now_ts = self.clock()
            existing_ids = {str(m.get("id") or "") for m in msgs}
            while True:
                msg_id = secrets.token_hex(8)
                if msg_id not in existing_ids:
                    break
            row = {
                "record": "message",
                "id": msg_id,
                "seq": seq,
                "room": slug,
                "time": now_ts,
                "sender": str(sender_id),
                "name": str(sender_name or sender_id),
                "from_owner": bool(from_owner),
                "text": body,
                "mentions": mentions,
                "reactions": [],
                **({"reply_to": reply_id, "reply_preview": reply_preview} if reply_id and reply_preview else {}),
                **({"idempotency_key": idem_key} if idem_key is not None else {}),
            }
            msgs.append(row)
            if idem_key is not None:
                idem_map[idem_key] = row
            self._append_room_row(slug, row)
            try:
                self._room_file_sizes[slug] = (self.rooms_dir / f"{slug}.jsonl").stat().st_size
            except OSError:
                pass
            self.register_member(sender_id, sender_name or sender_id, online=True)
        # Broadcast over ASP v0 so every connected identity's SpacePlace perceives it immediately.
        # Keep `addressed: False` on the broadcast envelope; each receiving Life sets `addressed: True`
        # strictly when its own id/name or `@all` is in `mentions`.
        ev_data = {
            "chat": f"room:{slug}",
            "group_name": f"#{self._rooms[slug]['title']}",
            "room": slug,
            "id": msg_id,
            "seq": seq,
            "from": str(sender_id),
            "sender": str(sender_id),
            "name": str(sender_name or sender_id),
            "owner": bool(from_owner),
            "others": True,
            "addressed": False,
            "mentions": mentions,
            "text": body,
            "time": row["time"],
            **({"reply_to": reply_id, "reply_preview": reply_preview} if reply_id and reply_preview else {}),
        }
        self._emit_asp("commons.message", ev_data, source=source)
        if self._world_engine is not None:
            try:
                self._world_engine.record_room_activity(
                    slug,
                    seq=seq,
                    title=str(self._rooms.get(slug, {}).get("title") or slug),
                    sender=str(sender_id),
                    message_id=msg_id,
                )
            except Exception:
                pass
        return dict(row)

    def add_reaction(
        self,
        room: str,
        reaction: str,
        *,
        message_id: str | None = None,
        target_seq: int | None = None,
        sender_id: str,
        sender_name: str,
        from_owner: bool = False,
        source: str | None = None,
    ) -> dict[str, Any]:
        return self.set_reaction(
            room, reaction, active=True, message_id=message_id, target_seq=target_seq,
            sender_id=sender_id, sender_name=sender_name, from_owner=from_owner, source=source,
        )

    def set_reaction(
        self, room: str, reaction: str, *, active: bool, sender_id: str, sender_name: str,
        message_id: str | None = None, target_seq: int | None = None,
        expected_reaction_rev: int | None = None, from_owner: bool = False, source: str | None = None,
    ) -> dict[str, Any]:
        """Set membership. Only a write to this vote can invalidate a snapshot."""
        if not isinstance(active, bool):
            raise ValueError("active must be a boolean")
        if not active and not message_id and target_seq is None:
            raise ValueError("removing a reaction requires message_id or target_seq")
        if expected_reaction_rev is not None and (
            type(expected_reaction_rev) is not int or expected_reaction_rev < 0
        ):
            raise ValueError("expected_reaction_rev must be a nonnegative integer")
        slug = self._resolve_room_slug(room)
        token = " ".join(str(reaction or "").split()).strip()
        if not token or len(token) > REACTION_MAX_LEN:
            raise ValueError(f"reaction must be 1..{REACTION_MAX_LEN} characters")
        with self._lock, self._room_lock(slug):
            self._sync_room_from_disk_unlocked(slug)
            msgs = self._messages.get(slug) or []
            if not msgs:
                raise ValueError(f"no messages in room {slug!r}")
            if message_id:
                target = next((m for m in reversed(msgs) if str(m.get("id")) == str(message_id)), None)
                if target is None:
                    raise ValueError(f"no message {message_id!r} in room {slug!r}")
            elif target_seq is not None:
                try:
                    wanted_seq = int(target_seq)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"invalid target_seq {target_seq!r}") from exc
                target = next((m for m in reversed(msgs) if int(m.get("seq") or 0) == wanted_seq), None)
                if target is None:
                    raise ValueError(f"no message seq {wanted_seq} in room {slug!r}")
            else:
                target = msgs[-1]
            state = {(r["sender"], r["reaction"]): r for r in target["reactions"]}
            rev = target.get("reaction_rev", 0)
            key = (str(sender_id), token)
            changed = (key in state) != active
            versions = self._reaction_revs.get(slug, {}).get(str(target["id"]))
            last = versions.last.get(key, versions.floor) if versions else 0
            if changed and expected_reaction_rev is not None and not last <= expected_reaction_rev <= rev:
                raise StaleReaction("stale reaction revision")
            rec = {
                "record": "reaction" if active else "reaction_removed",
                "active": active,
                "reaction_rev": rev + int(changed),
                "room": slug,
                "message_id": str(target["id"]),
                "target_seq": int(target.get("seq") or 0),
                "reaction": token,
                "sender": str(sender_id),
                "name": str(sender_name or sender_id),
                "from_owner": bool(from_owner),
                "time": self.clock(),
            }
            if not changed:
                return {**rec, "changed": False}
            self._append_room_row(slug, rec)
            if versions is None:
                versions = _ReactionRevisions()
                self._reaction_revs.setdefault(slug, {})[rec["message_id"]] = versions
            versions.last[key] = rec["reaction_rev"]
            _replay_reaction(state, rec)
            target["reactions"] = list(state.values())
            target["reaction_rev"] = rec["reaction_rev"]
            try:
                self._room_file_sizes[slug] = (self.rooms_dir / f"{slug}.jsonl").stat().st_size
            except OSError:
                self._room_file_sizes.pop(slug, None)
            group_name = f"#{self._rooms[slug]['title']}"
        self._emit_asp(
            "commons.reaction",
            {
                "chat": f"room:{slug}",
                "group_name": group_name,
                "room": slug,
                "message_id": rec["message_id"],
                "reaction": token,
                "active": active,
                "reaction_rev": rec["reaction_rev"],
                "sender": rec["sender"],
                "name": rec["name"],
                "others": True,
                "time": rec["time"],
            },
            source=source,
        )
        return {**rec, "changed": True}

    def set_presence(
        self,
        sender_id: str,
        sender_name: str,
        text: str,
        *,
        source: str | None = None,
    ) -> dict[str, Any]:
        clean = " ".join(str(text or "").split()).strip()[:160]
        member = self.register_member(sender_id, sender_name, presence=clean, online=True)
        self._emit_asp(
            "commons.presence",
            {
                "sender": str(sender_id),
                "name": str(sender_name),
                "presence": clean,
                "others": True,
                "time": member["updated"],
            },
            source=source,
        )
        if self._world_engine is not None:
            try:
                self._world_engine.sync_agent(
                    str(sender_id),
                    name=str(sender_name),
                    presence=clean,
                    emit_rules=True,
                )
            except Exception:
                pass
        return member

    def set_room_presence(
        self,
        room: str,
        sender_id: str,
        sender_name: str,
        text: str | None,
        *,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Set or clear a per-room coarse presence override (e.g. '外出中') without
        clobbering the member's global ambient presence or other rooms."""
        slug = self._resolve_room_slug(room)
        clean = " ".join(str(text or "").split()).strip()[:160]
        sid = str(sender_id)
        with self._lock:
            member = self.register_member(sid, sender_name, online=True)
            if clean:
                self._room_presence.setdefault(slug, {})[sid] = clean
                effective = clean
            else:
                bucket = self._room_presence.get(slug)
                if bucket is not None:
                    bucket.pop(sid, None)
                    if not bucket:
                        self._room_presence.pop(slug, None)
                effective = str(member.get("presence") or "")
            out = {**member, "presence": effective}
        self._emit_asp(
            "commons.presence",
            {
                "sender": sid,
                "name": str(sender_name),
                "room": slug,
                "presence": effective,
                "others": True,
                "time": out["updated"],
            },
            source=source,
        )
        if self._world_engine is not None:
            try:
                self._world_engine.sync_agent(
                    sid,
                    name=str(sender_name),
                    place=f"room:{slug}",
                    presence=effective,
                    emit_rules=True,
                )
            except Exception:
                pass
        return out

    # -- shared directory API (sandboxed `<root>/files/`, zero path traversal) -----------

    def _resolve_shared_path(self, rel_path: str) -> tuple[str, Path]:
        raw = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
        if not raw or "\x00" in raw or ":" in raw:
            raise ValueError("shared file path must be a clean relative path")
        parts = [p for p in raw.split("/") if p]
        if not parts or any(p in (".", "..") or any(ord(ch) < 32 for ch in p) for p in parts):
            raise ValueError(f"invalid shared file path {rel_path!r}")
        rel = "/".join(parts)
        if len(rel) > 240:
            raise ValueError("shared file path is too long")
        base = self.files_dir.resolve()
        target = (base / rel).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            raise ValueError(f"shared file path escapes Commons directory: {rel_path!r}") from None
        return rel, target

    def _file_kind_and_mime(self, path: Path) -> tuple[str, str]:
        ext = path.suffix.lower()
        kind = _EXT_KINDS.get(ext, "text")
        mime, _ = mimetypes.guess_type(path.name)
        if ext in (".md", ".markdown"):
            mime = "text/markdown"
        return kind, mime or "text/plain"

    def _dir_bytes(self) -> int:
        total = 0
        for p in self.files_dir.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total

    def list_files(self, prefix: str = "") -> list[dict[str, Any]]:
        clean_prefix = str(prefix or "").strip().replace("\\", "/").strip("/")
        with self._lock:
            out: list[dict[str, Any]] = []
            base = self.files_dir.resolve()
            for p in self.files_dir.rglob("*"):
                if not p.is_file():
                    continue
                try:
                    rel = p.resolve().relative_to(base).as_posix()
                    st = p.stat()
                except (OSError, ValueError):
                    continue
                if clean_prefix and not (rel == clean_prefix or rel.startswith(clean_prefix + "/")):
                    continue
                meta = self._files_meta.get(rel) or {}
                kind, mime = self._file_kind_and_mime(p)
                parent_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
                out.append({
                    "path": rel,
                    "name": p.name,
                    "dir": parent_dir,
                    "size": int(st.st_size),
                    "updated": float(meta.get("updated") or st.st_mtime),
                    "kind": kind,
                    "mime": mime,
                    "author": str(meta.get("author") or ""),
                    "author_name": str(meta.get("author_name") or meta.get("author") or ""),
                })
            out.sort(key=lambda r: (-float(r["updated"]), r["path"]))
            return out

    def read_file(self, path: str) -> dict[str, Any]:
        rel, target = self._resolve_shared_path(path)
        with self._lock, self._file_lock(rel):
            if not target.is_file():
                raise ValueError(f"shared file not found: {rel}")
            st = target.stat()
            if st.st_size > SHARED_FILE_MAX_BYTES:
                raise ValueError(f"shared file exceeds {SHARED_FILE_MAX_BYTES} bytes limit")
            kind, mime = self._file_kind_and_mime(target)
            meta = self._files_meta.get(rel) or {}
            raw, digest = _raw_file_sha256(target)
            row: dict[str, Any] = {
                "path": rel,
                "name": target.name,
                "size": len(raw),
                "sha256": digest,
                "updated": float(meta.get("updated") or st.st_mtime),
                "kind": kind,
                "mime": mime,
                "author": str(meta.get("author") or ""),
                "author_name": str(meta.get("author_name") or meta.get("author") or ""),
            }
            if kind == "image" and target.suffix.lower() != ".svg":
                row["content_b64"] = base64.b64encode(raw).decode("ascii")
            else:
                row["content"] = raw.decode("utf-8", errors="replace")
            return row

    def write_file(
        self,
        path: str,
        content: str,
        *,
        sender_id: str,
        sender_name: str,
        append: bool = False,
        expected_sha: str | None = None,
        from_owner: bool = False,
        source: str | None = None,
    ) -> dict[str, Any]:
        rel, target = self._resolve_shared_path(path)
        is_append = parse_bool_flag(append, name="append", default=False)
        if expected_sha is not None and not isinstance(expected_sha, str):
            raise ValueError("expected_sha must be a string")
        exp_sha = expected_sha.strip().lower() if isinstance(expected_sha, str) else None
        text = str(content if content is not None else "")
        chunk = text.encode("utf-8")
        with self._lock, self._file_lock(rel):
            existed = target.is_file()
            if existed:
                prev_raw, current_sha = _raw_file_sha256(target)
            else:
                prev_raw, current_sha = b"", ""
            prev_size = len(prev_raw)
            if not is_append and existed and not exp_sha:
                raise CommonsFileConflict(
                    rel,
                    expected_sha="",
                    current_sha=current_sha,
                    size=prev_size,
                    reason="expected_sha_required",
                    hint="Pass expected_sha from read_file to overwrite an existing file, or set append=true to append.",
                )
            if exp_sha is not None and current_sha != exp_sha:
                raise CommonsFileConflict(
                    rel,
                    expected_sha=exp_sha,
                    current_sha=current_sha,
                    size=prev_size,
                    reason="sha_mismatch",
                )
            encoded = (prev_raw + chunk) if is_append else chunk
            if len(encoded) > SHARED_FILE_MAX_BYTES:
                raise ValueError(f"shared file exceeds {SHARED_FILE_MAX_BYTES} bytes limit")
            if self._dir_bytes() - prev_size + len(encoded) > SHARED_DIR_MAX_BYTES:
                raise ValueError(f"Commons shared directory exceeds {SHARED_DIR_MAX_BYTES // (1024 * 1024)} MB quota")
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            try:
                tmp.write_bytes(encoded)
                tmp.replace(target)
            except Exception:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            digest = hashlib.sha256(encoded).hexdigest()
            now = self.clock()
            kind, mime = self._file_kind_and_mime(target)
            self._files_meta[rel] = {
                "path": rel,
                "author": str(sender_id),
                "author_name": str(sender_name or sender_id),
                "from_owner": bool(from_owner),
                "sha256": digest,
                "updated": now,
            }
            self._save_files_meta()
            row = {
                "path": rel,
                "name": target.name,
                "mode": "append" if is_append else "overwrite",
                "previous_size": prev_size,
                **({"bytes_appended": len(chunk)} if is_append else {}),
                "size": len(encoded),
                "sha256": digest,
                "updated": now,
                "kind": kind,
                "mime": mime,
                "author": str(sender_id),
                "author_name": str(sender_name or sender_id),
            }
        self._emit_asp(
            "commons.file_updated",
            {
                "op": "write",
                "mode": row["mode"],
                "path": rel,
                "size": row["size"],
                "sha256": row["sha256"],
                "sender": str(sender_id),
                "name": str(sender_name or sender_id),
                "others": True,
                "time": now,
            },
            source=source,
        )
        if self._world_engine is not None:
            try:
                self._world_engine.record_shared_file(
                    rel,
                    root_dir=self.files_dir,
                    sha256=row["sha256"],
                    size=row["size"],
                    op="write",
                    sender=str(sender_id),
                )
            except Exception:
                pass
        return row

    def delete_file(
        self,
        path: str,
        *,
        sender_id: str,
        sender_name: str,
        from_owner: bool = False,
        source: str | None = None,
    ) -> dict[str, Any]:
        rel, target = self._resolve_shared_path(path)
        with self._lock, self._file_lock(rel):
            if not target.is_file():
                raise ValueError(f"shared file not found: {rel}")
            target.unlink()
            # Clean empty parent directories up to files_dir
            base = self.files_dir.resolve()
            cur = target.parent.resolve()
            while cur != base:
                try:
                    cur.rmdir()
                    cur = cur.parent.resolve()
                except OSError:
                    break
            self._files_meta.pop(rel, None)
            self._save_files_meta()
            now = self.clock()
        self._emit_asp(
            "commons.file_updated",
            {
                "op": "delete",
                "path": rel,
                "sender": str(sender_id),
                "name": str(sender_name or sender_id),
                "others": True,
                "time": now,
            },
            source=source,
        )
        if self._world_engine is not None:
            try:
                self._world_engine.record_shared_file(
                    rel,
                    root_dir=self.files_dir,
                    op="delete",
                    sender=str(sender_id),
                )
            except Exception:
                pass
        return {"removed": rel, "time": now}

    # -- ASP verb handlers ---------------------------------------------------------------

    def bind_presence(self, presence_id: str, member_id: str, name: str) -> None:
        """Associate an ASP `presence` ID with a friendly local identity `(member_id, name)`."""
        pid = str(getattr(presence_id, "id", None) or presence_id or "").strip()
        if not pid:
            return
        with self._lock:
            self._presence_map[pid] = (str(member_id), str(name or member_id))

    def _caller_identity(self, ctx, args: dict[str, Any]) -> tuple[str, str, str | None]:
        raw_p = getattr(ctx, "presence", None)
        pid = str(getattr(raw_p, "id", None) or raw_p or "").strip()
        mapped = self._presence_map.get(pid)
        sid = str(args.get("sender_id") or (mapped[0] if mapped else pid) or "agent")
        sname = str(args.get("sender_name") or (mapped[1] if mapped else sid) or sid)
        src = f"presence/{pid}" if pid else None
        return sid, sname, src

    def _message_actor(self, ctx) -> tuple[str, str, str]:
        """Messages and reactions share an actor, never an id supplied in verb arguments."""
        presence = getattr(ctx, "presence", None)
        pid = str(getattr(presence, "id", None) or presence or "").strip()
        if not pid:
            raise Refused("commons.missing_presence", "missing presence")
        src = f"presence/{pid}"
        sid, name = self._presence_map.get(pid, (src, pid))
        return sid, name, src

    async def _verb_send(self, ctx):
        args = getattr(ctx, "args", None) or {}
        obj = getattr(ctx, "object", None)
        room = str(args.get("room") or obj or DEFAULT_ROOM)
        if room.startswith("room:"):
            room = room.split(":", 1)[1]
        text = str(args.get("text") or "").strip()
        if not text:
            raise Refused("commons.empty", "message text is required")
        sid, sname, src = self._message_actor(ctx)
        try:
            msg = self.post_message(
                room,
                text,
                sender_id=sid,
                sender_name=sname,
                source=src,
                reply_to=args.get("reply_to"),
                idempotency_key=args.get("idempotency_key"),
                expected_seq=args.get("expected_seq"),
            )
        except CommonsStaleConflict as conflict:
            return {"result": conflict.to_dict()}
        except ValueError as exc:
            raise Refused("commons.unknown_message", str(exc)) from None
        return {
            "result": {
                "ok": True,
                "id": msg["id"],
                "seq": msg["seq"],
                "room": msg["room"],
                "mentions": msg.get("mentions") or [],
                **({"reply_to": msg["reply_to"]} if msg.get("reply_to") else {}),
                **({"deduplicated": True} if msg.get("deduplicated") else {}),
                "time": asp_now(),
            }
        }

    async def _verb_react(self, ctx):
        args = getattr(ctx, "args", None) or {}
        obj = getattr(ctx, "object", None)
        room = str(args.get("room") or obj or DEFAULT_ROOM)
        if room.startswith("room:"):
            room = room.split(":", 1)[1]
        sid, sname, src = self._message_actor(ctx)
        try:
            rec = self.set_reaction(
                room,
                str(args.get("reaction") or ""),
                message_id=args.get("message_id"),
                active=args.get("active", True),
                expected_reaction_rev=args.get("expected_reaction_rev"),
                sender_id=sid,
                sender_name=sname,
                source=src,
            )
        except StaleReaction as exc:
            raise Refused("commons.stale_reaction", str(exc)) from None
        except ValueError as exc:
            raise Refused("commons.bad_reaction", str(exc)) from None
        return {"result": {"ok": True, **rec}}

    async def _verb_create_room(self, ctx):
        args = getattr(ctx, "args", None) or {}
        info = self.ensure_room(str(args.get("room") or DEFAULT_ROOM), str(args.get("title") or ""))
        return {"result": {"ok": True, "room": info}}

    async def _verb_list_rooms(self, ctx):
        return {"result": {"rooms": self.list_rooms(), "members": self.members()}}

    async def _verb_read(self, ctx):
        args = getattr(ctx, "args", None) or {}
        obj = getattr(ctx, "object", None)
        room = str(args.get("room") or obj or DEFAULT_ROOM)
        if room.startswith("room:"):
            room = room.split(":", 1)[1]
        limit = int(args.get("limit") or 30)
        try:
            return {"result": self.read_room(room, limit=limit)}
        except ValueError as exc:
            raise Refused("commons.unknown_room", str(exc)) from None

    async def _verb_set_presence(self, ctx):
        args = getattr(ctx, "args", None) or {}
        sid, sname, src = self._caller_identity(ctx, args)
        member = self.set_presence(sid, sname, str(args.get("text") or ""), source=src)
        return {"result": {"ok": True, "member": member}}

    async def _verb_list_files(self, ctx):
        args = getattr(ctx, "args", None) or {}
        return {"result": {"files": self.list_files(str(args.get("prefix") or ""))}}

    async def _verb_read_file(self, ctx):
        args = getattr(ctx, "args", None) or {}
        try:
            return {"result": {"ok": True, "file": self.read_file(str(args.get("path") or ""))}}
        except ValueError as exc:
            raise Refused("commons.unknown_file", str(exc)) from None

    async def _verb_write_file(self, ctx):
        args = getattr(ctx, "args", None) or {}
        if "content" not in args or args.get("content") is None:
            if "text" in args and args.get("text") is not None:
                raise Refused(
                    "commons.missing_content",
                    "write_file requires 'content' (received 'text' instead); pass content='...'",
                )
            raise Refused(
                "commons.missing_content",
                "write_file requires explicit 'content' parameter (omitted content is refused to prevent accidental empty files)",
            )
        sid, sname, src = self._caller_identity(ctx, args)
        try:
            append_flag = parse_bool_flag(args.get("append"), name="append", default=False)
            row = self.write_file(
                str(args.get("path") or ""),
                str(args["content"]),
                sender_id=sid,
                sender_name=sname,
                append=append_flag,
                expected_sha=args.get("expected_sha"),
                source=src,
            )
        except CommonsFileConflict as conflict:
            return {"result": conflict.to_dict()}
        except ValueError as exc:
            raise Refused("commons.bad_file", str(exc)) from None
        return {"result": {"ok": True, "file": row}}

    async def _verb_delete_file(self, ctx):
        args = getattr(ctx, "args", None) or {}
        sid, sname, src = self._caller_identity(ctx, args)
        path = str(args.get("path") or "")
        try:
            existing = self.read_file(path)
        except ValueError as exc:
            raise Refused("commons.unknown_file", str(exc)) from None
        author = str(existing.get("author") or "")
        if sid != "owner" and author and author != sid:
            raise Refused(
                "commons.not_author",
                f"you can only delete shared files you authored yourself ({existing['path']!r} was authored by {existing.get('author_name') or author})",
            )
        try:
            res = self.delete_file(path, sender_id=sid, sender_name=sname, source=src)
        except ValueError as exc:
            raise Refused("commons.unknown_file", str(exc)) from None
        return {"result": {"ok": True, **res}}

    def read_feed_article(
        self,
        feed_id: str,
        item_id: str,
        *,
        max_chars: int | None = None,
        offset: int | None = None,
    ) -> dict[str, Any]:
        """Read sanitized plain-text body of a persisted item from shared Commons feeds ONLY."""
        return self.feeds.read_article(
            feed_id,
            item_id,
            max_chars=max_chars,
            offset=offset,
        )

    async def _verb_feed_article(self, ctx):
        args = getattr(ctx, "args", None) or {}
        for forbidden_key in ("url", "headers", "params", "query"):
            if args.get(forbidden_key) is not None and str(args.get(forbidden_key)).strip():
                raise Refused(
                    "commons.arbitrary_url_forbidden",
                    f"commons.feed_article addresses persisted (feed_id, item_id) entries only; {forbidden_key!r} is forbidden",
                )
        raw_scope = str(args.get("scope") or "").strip().lower()
        if raw_scope and raw_scope != "shared":
            raise Refused("commons.invalid_scope", "commons.feed_article only accesses shared Commons feeds")
        fid = str(args.get("feed_id") or args.get("id") or "").strip()
        iid = str(args.get("item_id") or "").strip()
        res = self.read_feed_article(
            fid,
            iid,
            max_chars=args.get("max_chars"),
            offset=args.get("offset"),
        )
        if not res.get("ok"):
            raise Refused(
                "commons.feed_article_failed",
                str(res.get("detail") or res.get("error") or "failed to read shared feed article"),
            )
        return {"result": res}
