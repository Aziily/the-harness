"""An identity's chats: the main conversation, one chat per place it is connected to, and
the chats started with "New chat". Each chat has a folder under sessions/<chat>/ for its
metadata (meta.json), model context (state.json), and attachments (files/), while all
chat records are stored in a single SQLite WAL database (sessions/chats.db) indexed by
(chat, seq) for O(log N) cursor pagination and concurrent reads.

    kind      main (the owner's private chat with it, whatever the channel), place (one
              environment: a group of a chat channel, a project folder, a browser, ...), new
              (one piece of work), earlier (a conversation of an earlier version: read only,
              continued as a new chat)
    place     the place a place chat belongs to, and `thing` inside it (a group of a channel)
    title     what the list shows
    unread    records since the owner last opened it (the list marks it)
    waiting   what it waits for ("desktop": a single-body environment another chat uses;
              "approval"), or null
    pinned    kept on top of the list, under the main conversation
    model     the model list's entry this chat uses instead of the identity's, or null;
              effort: its reasoning effort for this chat, or null
    pruned_before   records older than this were dropped (agent.keep_days): what points
              back at them shows as expired
    archived  out of the list until it is taken back (it still records what happens)

Legacy per-chat events.jsonl files from earlier versions are imported automatically into
sessions/chats.db on first access (streaming line-by-line, stripping oversized prompt
dumps from model_request rows) without mutating the original files."""
import atexit
import heapq
import itertools
import json
import mimetypes
import random
import re
import shutil
import sqlite3
import threading
import time
import uuid
import weakref
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import quote

from harness.sdk import Problem, atomic_write
from harness_agent.memory.state import identifier, read, save

MAIN = "main"
MAINTENANCE = "__maintenance__"
KINDS = ("main", "place", "new", "earlier", "maintenance")
INTERNAL_KINDS = frozenset({"maintenance"})
INTERNAL_CHATS = frozenset({MAINTENANCE})
TITLE_SOURCES = ("default", "auto", "user")
DEFAULT_TITLES = ("", "New chat", "New conversation", "新对话")
# Records the list does not count as new for the owner (legacy export; unread/activity use whitelists below).
QUIET = {"model_request", "model_reply", "model_cancelled", "wake_queued", "compacted", "opened", "intention",
         "turn_started", "queue", "task_step", "checkpoint", "life", "dreamed", "deferred", "awake",
         "approval_answer", "queued", "action", "outcome", "reaction", "learned", "summary", "interrupted",
         "woken", "done", "handoff_status"}
# Whitelist of user-facing records that mark a chat unread and represent real conversation activity.
_ALERT_EVENTS = frozenset({"reply", "reminder", "channel", "error", "asleep", "spending_limit"})
_SYSTEM_EVENT_KINDS = frozenset({"agent.reset", "folder.changed"})
# Events that prove at least one real user/autonomous turn occurred in a chat.
_TURN_EVENTS = frozenset({"user", "reply", "done", "turn_started"})
# The records a search of the chats reads: what was said.
SAID = ("user", "reply")
DB_FILENAME = "chats.db"

_SQLITE_TIMEOUT_SEC = 30.0
_SQLITE_BUSY_TIMEOUT_MS = 30000
_LOCK_RETRY_ATTEMPTS = 6
_LOCK_RETRY_BASE_SEC = 0.05
_LOCK_RETRY_MAX_SEC = 1.0


def _is_locked_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg

_OPEN_LOCK = threading.Lock()
_OPEN_CHATS: "weakref.WeakSet[Chats]" = weakref.WeakSet()


def _close_all_open() -> None:
    with _OPEN_LOCK:
        instances = list(_OPEN_CHATS)
    for inst in instances:
        try:
            inst.close()
        except Exception:
            pass


atexit.register(_close_all_open)


def close_chats_under(path: Path | str) -> None:
    """Close any open Chats SQLite handles rooted inside `path` (Windows rmtree safety)."""
    try:
        target = Path(path).resolve()
    except OSError:
        target = Path(path)
    with _OPEN_LOCK:
        instances = list(_OPEN_CHATS)
    for inst in instances:
        try:
            root = inst.root.resolve()
        except OSError:
            root = inst.root
        if root == target or target in root.parents:
            try:
                inst.close()
            except Exception:
                pass


def outcome_fields(outcome: dict) -> dict:
    """An action's outcome (as a place gives it: end, result, reason {code, text, data}, ...)
    as the fields of an `outcome` record: its end, its result, its reason as the line the
    frontends show (the text, else the code), and the whole outcome under `outcome` (whose `seq`
    numbers the space's record, not the chat's)."""
    reason = outcome.get("reason")
    if isinstance(reason, dict):
        reason = reason.get("text") or reason.get("code")
    return {"end": outcome.get("end"),
            **({"result": outcome["result"]} if outcome.get("result") is not None else {}),
            **({"reason": reason} if reason else {}),
            "outcome": outcome}


def _counts_as_unread(event: str, data: dict, *, quiet: bool = False) -> bool:
    """Whether a newly appended record should mark the chat unread for the owner."""
    if quiet or data.get("from_owner"):
        return False
    if event in _ALERT_EVENTS:
        return True
    if event == "approval":
        # Cross-chat copies routed to MAIN carry in_chat; only the owning chat marks unread.
        return not data.get("in_chat")
    if event == "artifact":
        return bool(data.get("request_approval"))
    if event == "outcome":
        # Safety-layer refusals need owner attention (and cross-chat TUI notices); routine done/failed steps stay quiet.
        return data.get("end") == "refused"
    if event == "event":
        if str(data.get("kind") or "") in _SYSTEM_EVENT_KINDS:
            return False
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        return bool(str(payload.get("text") or "").strip()) or bool(data.get("addressed"))
    return False


def _counts_as_activity(event: str, data: dict, *, quiet: bool = False) -> bool:
    """Whether a record is a real conversation turn boundary that updates the chat's `updated` time."""
    if event == "user":
        return True
    return _counts_as_unread(event, data, quiet=quiet)


def _format_elapsed(seconds: float) -> str:
    """Compact objective relative elapsed label (pure clock delta, no cognitive heuristics)."""
    secs = max(0, int(seconds))
    if secs < 60:
        return "just now"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    return f"{days}d ago"


def _reaction_order(data: dict) -> tuple[int, bool]:
    """A versioned write outranks a legacy notification, even after a removal."""
    rev = data.get("reaction_rev")
    return (rev if type(rev) is int and rev >= 0 else -1, isinstance(data.get("active"), bool))


def _compact_preview(raw, limit: int = 120) -> str:
    """Single-line compact snippet for Inbox/sidebar thread previews."""
    text = str(raw or "").strip()
    if not text:
        return ""
    # Skip fenced-code markers and heading prefixes on the first readable line.
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("```")]
    joined = " ".join(lines) if lines else text
    joined = re.sub(r"^[#>*\-\s]+", "", joined).strip()
    joined = " ".join(joined.split())
    if len(joined) > limit:
        return joined[: max(1, limit - 1)].rstrip() + "…"
    return joined


def _preview_text(event: str, data: dict) -> str:
    """Short user-facing preview text derived from a chat record, or empty string."""
    if data.get("in_chat"):
        return ""
    if event in ("reply", "user"):
        return _compact_preview(data.get("text"))
    if event == "artifact":
        return _compact_preview(data.get("title") or data.get("name"))
    if event == "child_chat":
        return _compact_preview(data.get("summary") or data.get("title"))
    if event == "error" and data.get("job"):
        return _compact_preview(data.get("error"))
    if event == "approval" and data.get("state") == "waiting":
        return _compact_preview(data.get("what") or data.get("verb"))
    return ""


def _compact_record_for_store(row: dict) -> dict:
    """Keep chat transcript storage compact: strip multi-MB prompt arrays from model_request rows."""
    if row.get("event") == "model_request" and "messages" in row:
        msgs = row.get("messages")
        compact = {k: v for k, v in row.items() if k != "messages"}
        if isinstance(msgs, list):
            compact.setdefault("message_count", len(msgs))
        return compact
    return row


def _slim_row(seq: int, event: str, time_val, payload: str, *, slim: bool) -> dict | None:
    if slim and event in ("model_request", "model_reply"):
        out = {"seq": seq, "event": event}
        if time_val is not None:
            out["time"] = time_val
        return out
    try:
        row = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(row, dict):
        return None
    row.setdefault("seq", seq)
    return row


TITLE_LENGTH = 200
# Maximum length for a lightweight non-turn-taking message reaction token (e.g. emoji / short glyph).
REACTION_MAX_LEN = 16
# The largest file attached to a message.
ATTACHMENT_BYTES = 20 * 1024 * 1024


REWOUND_CHARS, REWOUND_LINES, REWOUND_MESSAGE = 12000, 60, 4000
REWOUND_HEAD = ("The conversation before this point, as kept after the owner rewound it (anything said "
                "after it was taken back):")
FORKED_HEAD = ("Context forked from parent conversation (prior exchanges up to the fork point; "
               "continue independently from here):")
COMPACTION_KEEPS = 2   # the messages a compaction keeps as they were (session.compact)


def rewound_summary(rows, *, earlier: str | None = None, head: str = REWOUND_HEAD) -> str:
    """The conversation kept by a rewind or fork, as the summary the next turn reads: the summary of
    the last compaction kept (else `earlier`, one whose record was pruned before all kept
    records), then the owner's messages and the replies the compaction kept and after it,
    newest kept when it is long; empty when nothing was said."""
    base, dialogue = earlier, []
    for row in rows:
        if row.get("event") == "compacted" and row.get("summary"):
            # A compaction summarizes all but the last exchange, which stays as it was.
            base, dialogue = str(row["summary"]), dialogue[-COMPACTION_KEEPS:]
            continue
        text = str(row.get("text") or "").strip()
        files = [str(item.get("name") or "file") for item in row.get("files") or () if isinstance(item, dict)]
        if files:
            text = (text + " " if text else "") + f"(attached: {', '.join(files)})"
        if not text:
            continue
        if row.get("event") == "user":
            dialogue.append(f"[user] {text[:REWOUND_MESSAGE]}")
        elif row.get("event") == "reply":
            dialogue.append(f"[assistant] {text[:REWOUND_MESSAGE]}")
    base_part = f"Earlier summary: {base[:4000]}" if base else ""
    dialogue = dialogue[-REWOUND_LINES:]
    budget = REWOUND_CHARS - len(head) - len(base_part) - 2
    while dialogue and sum(len(line) + 1 for line in dialogue) > budget:
        dialogue.pop(0)
    if not base_part and not dialogue:
        return ""
    return "\n".join([head, *([base_part] if base_part else []), *dialogue])


_DIALOGUE_ANCHOR_EVENTS = (
    "user",
    "reply",
    "commentary",
    "artifact",
    "preview",
    "child_chat",
    "approval",
    "error",
    "interrupted",
    "asleep",
    "spending_limit",
    "channel",
    "summary",
    "calendar",
)
_BOOKKEEPING_SKIP_EVENTS = (
    "model_request",
    "model_reply",
    "queued",
    "wake_queued",
    "turn_started",
    "compacted",
    "opened",
    "intention",
    "span_start",
    "span_end",
    "approval_answer",
    "deferred",
    "awake",
    "dreamed",
    "model_cancelled",
    "queue",
    "checkpoint",
    "msg_reaction",
)
_INTERNAL_META_VERBS = frozenset({
    "tree_evolve",
    "learn_skill",
    "forget_skill",
    "remember",
    "forget",
    "intend",
    "norm",
    "persona",
    "place_policy",
    "note_parent",
    "reaction",
})
_ANCHOR_SQL = ", ".join(f"'{ev}'" for ev in _DIALOGUE_ANCHOR_EVENTS)
_BOOKKEEPING_SQL = ", ".join(f"'{ev}'" for ev in _BOOKKEEPING_SKIP_EVENTS)


def commons_reaction_segment(event):
    if not isinstance(event, dict) or event.get("kind") != "commons.reaction" or event.get("place") != "commons":
        return None
    data = event.get("data")
    if not isinstance(data, dict) or data.get("text") or event.get("addressed") or data.get("addressed"):
        return None
    for key in ("room", "sender", "message_id", "reaction"):
        if not isinstance(data.get(key), str) or not data[key]:
            return None
    return (data["room"], event.get("provenance"), event.get("scope"), event.get("own"), data.get("from_owner"))


def _reaction_key(event):
    data = event["data"]
    return data["sender"], data["message_id"], data["reaction"]


def _prefer_event(previous, event):
    """Prefer a revision, then explicit state, then a timestamp for legacy adds only."""
    old, new = previous["data"], event["data"]
    a, b = old.get("reaction_rev"), new.get("reaction_rev")
    a = a if type(a) is int and a >= 0 else -1
    b = b if type(b) is int and b >= 0 else -1
    if a != b:
        return b > a
    explicit_old = isinstance(old.get("active"), bool)
    explicit_new = isinstance(new.get("active"), bool)
    if explicit_old or explicit_new:
        return explicit_new
    if a >= 0:
        return True
    a, b = old.get("time", previous.get("time")), new.get("time", event.get("time"))
    return not isinstance(a, (int, float)) or (isinstance(b, (int, float)) and b >= a)


def compact_commons_reactions(events, *, limit: int | None = None):
    """Project a reaction segment for display only. Never consume events using projected rows."""
    if limit is not None and limit <= 0:
        return []
    rows = []
    reaction_positions = []
    for segment, run in itertools.groupby(events, commons_reaction_segment):
        if segment is None:
            rows.extend(run)
            continue
        latest = {}
        for event in run:
            key = _reaction_key(event)
            if key in latest and not _prefer_event(latest[key], event):
                continue
            # Keep the original position of the selected event relative to other senders.
            latest.pop(key, None)
            latest[key] = event
        if limit is not None:
            reaction_positions.extend(range(len(rows), len(rows) + len(latest)))
        rows.extend(latest.values())
    if limit is not None and len(rows) > limit:
        drop = set(reaction_positions[:len(rows) - limit])
        return [row for i, row in enumerate(rows) if i not in drop][-limit:]
    return rows


def _reaction_extras(rows):
    """Resolve each uninterrupted run of reactions from oldest to newest."""
    segment = None
    winners = {}
    for row in rows:
        rec = _slim_row(*row, slim=False) if row[1] == "event" else None
        current = commons_reaction_segment(rec)
        if current != segment:
            yield from (saved for _, saved in winners.values())
            winners.clear()
            segment = current
        if current is not None:
            key = _reaction_key(rec)
            previous = winners.get(key)
            if previous is None or _prefer_event(previous[0], rec):
                winners[key] = (rec, row)
    yield from (saved for _, saved in winners.values())


def _commons_window(conn, chat, after, before, limit):
    """Page by non-reaction rows, advancing cursors over every consumed record."""
    forward = before is None and after > 0
    query = "SELECT seq, event, time, payload FROM records WHERE chat = ? "
    if forward:
        rows = conn.execute(query + "AND seq > ? ORDER BY seq ASC", (chat, after))
    elif before is not None:
        rows = conn.execute(query + "AND seq < ? ORDER BY seq DESC", (chat, before))
    else:
        rows = conn.execute(query + "ORDER BY seq DESC", (chat,))

    # A full page has no room for reactions. Find its boundaries before
    # allocating any per-voter state.
    required = []
    first = last = None
    has_more = has_taps = False
    for row in rows:
        rec = _slim_row(*row, slim=False) if row[1] == "event" else None
        if commons_reaction_segment(rec) is None:
            if len(required) == limit:
                has_more = True
                break
            required.append(row)
        else:
            has_taps = True
        if first is None:
            first = row[0]
        last = row[0]

    bounds = (first, last) if forward else (last, first)
    if has_taps and len(required) < limit:
        # Only a partial page needs extras. Resolve the entire consumed range
        # chronologically in the same snapshot before trimming any removals.
        window = conn.execute(query + "AND seq BETWEEN ? AND ? ORDER BY seq", (chat, *bounds))
        required.extend(heapq.nlargest(limit - len(required), _reaction_extras(window)))
    return sorted(required), has_more, bounds


def _is_human_message_event(rec: dict) -> bool:
    if rec.get("event") != "event":
        return False
    data = rec.get("data")
    return isinstance(data, dict) and bool(data.get("text")) and bool(data.get("name") or data.get("from"))


def _is_restart_resume_wake(rec: dict) -> bool:
    if rec.get("event") != "woken":
        return False
    for item in (rec.get("why") or ()):
        raw = item if isinstance(item, str) else (
            (item.get("why") or item.get("kind") or "") if isinstance(item, dict) else ""
        )
        if raw == "resumed_after_restart":
            return True
    return False


_HANDOFF_ACTION_ID_RE = re.compile(r"#handoff-[0-9A-Za-z_-]+")


def _extract_page_handoff_ids(records: list[dict]) -> set[str]:
    """Collect `#handoff-...` action IDs initiated by tool/action records on a page."""
    found: set[str] = set()
    for rec in records:
        if rec.get("event") not in ("task_step", "outcome", "action_result"):
            continue
        res = rec.get("result")
        if isinstance(res, dict):
            direct = res.get("action_id")
            if isinstance(direct, str) and direct.startswith("#handoff-"):
                found.add(direct)
            val = res.get("value")
            if isinstance(val, dict):
                nested = val.get("action_id")
                if isinstance(nested, str) and nested.startswith("#handoff-"):
                    found.add(nested)
            elif isinstance(val, str) and "#handoff-" in val:
                found.update(_HANDOFF_ACTION_ID_RE.findall(val))
        elif isinstance(res, str) and "#handoff-" in res:
            found.update(_HANDOFF_ACTION_ID_RE.findall(res))
    return found


_ACTIVITY_EVENTS = frozenset({"action", "task_step", "outcome", "action_result"})


def _meta_action_key(action_rec: dict | None) -> str | None:
    if not isinstance(action_rec, dict):
        return None
    args = action_rec.get("args")
    if not isinstance(args, dict):
        return None
    for field in ("key", "name", "id"):
        val = args.get(field)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def _filter_segment_activity(segment: list[dict]) -> tuple[list[dict], bool]:
    """Filter one wake/turn segment's activity and internal meta-verb records.

    - Keeps paired `action` + `outcome` for unresolved failed/refused internal meta verbs so
      the UI renders semantic labels with args instead of an orphan `verb()`.
    - Suppresses transient internal meta-verb failures when a subsequent call in the SAME
      segment to the SAME `(verb, key)` finishes with `end='done'`.
    - Drops ordinary successful/in-flight internal meta-verb records.
    - Returns `(kept_records, has_unresolved_failure)`.
    """
    open_meta_actions: dict[str, list[int]] = {}
    outcome_pair_action: dict[int, int | None] = {}
    outcome_identity: dict[int, tuple[str, str | None]] = {}
    last_done_idx: dict[tuple[str, str | None], int] = {}

    for idx, item in enumerate(segment):
        ev = item.get("event")
        verb = str(item.get("verb") or "")
        if ev == "action" and verb in _INTERNAL_META_VERBS:
            open_meta_actions.setdefault(verb, []).append(idx)
        elif ev == "outcome" and verb in _INTERNAL_META_VERBS:
            stack = open_meta_actions.get(verb)
            act_idx = stack.pop() if stack else None
            outcome_pair_action[idx] = act_idx
            key = _meta_action_key(segment[act_idx] if act_idx is not None else None)
            ident = (verb, key)
            outcome_identity[idx] = ident
            if item.get("end") == "done":
                last_done_idx[ident] = idx

    keep_meta_indices: set[int] = set()
    has_unresolved_failure = False

    for idx, item in enumerate(segment):
        ev = item.get("event")
        if ev == "outcome" and str(item.get("verb") or "") in _INTERNAL_META_VERBS:
            if item.get("end") in ("failed", "refused"):
                ident = outcome_identity[idx]
                if last_done_idx.get(ident, -1) > idx:
                    continue
                has_unresolved_failure = True
                act_idx = outcome_pair_action.get(idx)
                if act_idx is not None:
                    keep_meta_indices.add(act_idx)
                keep_meta_indices.add(idx)
        elif ev == "outcome" and item.get("end") in ("failed", "refused"):
            has_unresolved_failure = True
        elif ev == "task_step" and item.get("ok") is False:
            has_unresolved_failure = True

    kept: list[dict] = []
    for idx, item in enumerate(segment):
        ev = item.get("event")
        if ev in ("action", "outcome") and str(item.get("verb") or "") in _INTERNAL_META_VERBS:
            if idx in keep_meta_indices:
                kept.append(item)
            continue
        if ev in _ACTIVITY_EVENTS or ev == "handoff_status":
            kept.append(item)
    return kept, has_unresolved_failure


def _strip_silent_background_records(records: list[dict]) -> list[dict]:
    """Drop silent background wake runs and quiet background/internal-meta records while
    preserving all dialogue turns, substantive wake outputs (reply/artifact/approval/error),
    their associated tool steps (with paired meta `action`+`outcome` on unresolved failures),
    note-free `done` boundaries after flushed activity runs, and silent `handoff_status` receipts."""
    out: list[dict] = []
    wake_buf: list[dict] | None = None
    turn_buf: list[dict] = []
    has_open_activity = False

    def _emit_activity(items: list[dict]) -> None:
        nonlocal has_open_activity
        for item in items:
            out.append(item)
            if item.get("event") in _ACTIVITY_EVENTS:
                has_open_activity = True

    def _flush_turn_buf() -> None:
        if not turn_buf:
            return
        kept, _ = _filter_segment_activity(turn_buf)
        turn_buf.clear()
        _emit_activity(kept)

    def _close_wake(*, force_substantive: bool = False) -> None:
        nonlocal wake_buf
        if wake_buf is None:
            return
        buf = wake_buf
        wake_buf = None
        kept, has_unresolved = _filter_segment_activity(buf)
        if force_substantive or has_unresolved:
            _emit_activity(kept)
        else:
            for item in buf:
                if item.get("event") == "handoff_status":
                    out.append(item)

    for rec in records:
        ev = rec.get("event")
        if ev == "woken":
            if wake_buf is not None:
                _close_wake(force_substantive=False)
            else:
                _flush_turn_buf()
            if _is_restart_resume_wake(rec):
                out.append(rec)
                has_open_activity = False
            else:
                wake_buf = [rec]
            continue

        if wake_buf is not None:
            if ev == "done":
                _close_wake(force_substantive=False)
                if has_open_activity:
                    out.append({k: v for k, v in rec.items() if k != "note"})
                    has_open_activity = False
                continue
            if ev == "handoff_status":
                wake_buf.append(rec)
                continue
            if ev in ("reaction", "learned", "review") or (ev == "event" and not _is_human_message_event(rec)):
                wake_buf.append(rec)
                continue
            if ev == "life" and rec.get("state") in ("started", "stopped"):
                wake_buf.append(rec)
                continue
            if ev in _ACTIVITY_EVENTS:
                wake_buf.append(rec)
                continue
            if ev == "user":
                _close_wake(force_substantive=False)
                out.append(rec)
                has_open_activity = False
                continue
            # Substantive wake output (reply, artifact, approval, error, interrupted, etc.)
            _close_wake(force_substantive=True)
            out.append(rec)
            has_open_activity = False
            continue

        if ev in ("reaction", "learned", "review"):
            continue
        if ev == "event" and not _is_human_message_event(rec):
            continue
        if ev == "life" and rec.get("state") in ("started", "stopped"):
            continue
        if ev in _ACTIVITY_EVENTS or ev == "handoff_status":
            turn_buf.append(rec)
            continue
        if ev == "done":
            _flush_turn_buf()
            if has_open_activity:
                out.append({k: v for k, v in rec.items() if k != "note"})
                has_open_activity = False
            continue
        _flush_turn_buf()
        out.append(rec)
        has_open_activity = False

    if wake_buf is not None:
        _close_wake(force_substantive=False)
    else:
        _flush_turn_buf()
    return out


class Chats:
    """The chats of one identity (its sessions/ folder and sessions/chats.db SQLite WAL store)."""

    def __init__(self, identity):
        self.identity = identity
        self.root = identity.directory / "sessions"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / DB_FILENAME
        self._lock = threading.RLock()
        self._cond = threading.Condition()
        self._version = 0
        self._global_version = 0
        self._chat_versions: dict[str, int] = {}
        self._seq: dict[str, int] = {}
        self._migrated_cache: dict[str, tuple[int, int]] = {}
        self._legacy_updated: dict[str, tuple[tuple[int, int], float]] = {}
        self._legacy_preview: dict[str, tuple[tuple[int, int], str]] = {}
        self._kind_cache: dict[str, str] = {}
        self._meta_cache: dict[str, tuple[tuple[int, int], dict]] = {}
        self._conn: sqlite3.Connection | None = None
        self._sqlite_timeout_sec: float = _SQLITE_TIMEOUT_SEC
        self._sqlite_busy_timeout_ms: int = _SQLITE_BUSY_TIMEOUT_MS
        self._lock_retry_attempts: int = _LOCK_RETRY_ATTEMPTS
        self._lock_retry_base_sec: float = _LOCK_RETRY_BASE_SEC
        self._lock_retry_max_sec: float = _LOCK_RETRY_MAX_SEC
        with _OPEN_LOCK:
            _OPEN_CHATS.add(self)
        self.ensure(MAIN, kind="main", title="Main conversation")

    def _retry_sleep(self, attempt: int) -> None:
        base = max(0.0, float(self._lock_retry_base_sec))
        cap = max(base, float(self._lock_retry_max_sec))
        delay = min(cap, base * (2 ** attempt)) * random.uniform(0.75, 1.25)
        if delay > 0:
            time.sleep(delay)

    def _db(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                self.root.mkdir(parents=True, exist_ok=True)
                attempts = max(1, int(self._lock_retry_attempts))
                for attempt in range(attempts):
                    conn = sqlite3.connect(
                        str(self.db_path),
                        timeout=float(self._sqlite_timeout_sec),
                        check_same_thread=False,
                    )
                    try:
                        conn.execute(f"PRAGMA busy_timeout={max(0, int(self._sqlite_busy_timeout_ms))}")
                        mode_row = conn.execute("PRAGMA journal_mode").fetchone()
                        current_mode = str(mode_row[0]).lower() if (mode_row and mode_row[0] is not None) else ""
                        if current_mode != "wal":
                            conn.execute("PRAGMA journal_mode=WAL")
                        conn.execute("PRAGMA synchronous=NORMAL")
                        existing = {
                            (str(row[0]), str(row[1]))
                            for row in conn.execute(
                                "SELECT type, name FROM sqlite_master WHERE name IN "
                                "('records', 'idx_records_chat_event_seq', 'migrated_legacy')"
                            ).fetchall()
                        }
                        if (
                            ("table", "records") not in existing
                            or ("index", "idx_records_chat_event_seq") not in existing
                            or ("table", "migrated_legacy") not in existing
                        ):
                            conn.execute(
                                """CREATE TABLE IF NOT EXISTS records (
                                    chat    TEXT NOT NULL,
                                    seq     INTEGER NOT NULL,
                                    event   TEXT NOT NULL,
                                    time    REAL,
                                    payload TEXT NOT NULL,
                                    PRIMARY KEY (chat, seq)
                                )"""
                            )
                            conn.execute(
                                "CREATE INDEX IF NOT EXISTS idx_records_chat_event_seq "
                                "ON records (chat, event, seq)"
                            )
                            conn.execute(
                                """CREATE TABLE IF NOT EXISTS migrated_legacy (
                                    chat     TEXT PRIMARY KEY,
                                    size     INTEGER NOT NULL,
                                    mtime_ns INTEGER NOT NULL
                                )"""
                            )
                            conn.commit()
                        self._conn = conn
                        break
                    except BaseException as exc:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        if _is_locked_error(exc) and attempt + 1 < attempts:
                            self._retry_sleep(attempt)
                            continue
                        raise
            return self._conn

    def _run_write(self, fn):
        """Run a SQLite write callback inside BEGIN IMMEDIATE with rollback and lock retries.
        Caller must hold `self._lock`."""
        attempts = max(1, int(self._lock_retry_attempts))
        for attempt in range(attempts):
            conn = self._db()
            if conn.in_transaction:
                try:
                    conn.rollback()
                except Exception:
                    pass
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = fn(conn)
                conn.commit()
                return result
            except BaseException as exc:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except Exception:
                    pass
                if _is_locked_error(exc) and attempt + 1 < attempts:
                    self._retry_sleep(attempt)
                    continue
                raise

    def __enter__(self) -> "Chats":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        """Close the SQLite WAL connection cleanly (required before deleting identity on Windows)."""
        with self._lock:
            conn = self._conn
            self._conn = None
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def backup_db(self, dest_path: Path | str) -> bool:
        """Write a consistent SQLite snapshot of sessions/chats.db to `dest_path` using sqlite3 backup API."""
        with self._lock:
            if self._conn is None and not self.db_path.is_file():
                return False
            src = self._db()
            dst = sqlite3.connect(str(dest_path))
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
            return True

    def _ensure_migrated(self, chat: str) -> None:
        """Import a legacy sessions/<chat>/events.jsonl once into SQLite WAL (streaming, low RAM)."""
        events_path = self.folder(chat) / "events.jsonl"
        try:
            st = events_path.stat()
        except OSError:
            return
        sig = (st.st_size, st.st_mtime_ns)
        if self._migrated_cache.get(chat) == sig:
            return
        with self._lock:
            if self._migrated_cache.get(chat) == sig:
                return
            conn = self._db()
            row = conn.execute(
                "SELECT size, mtime_ns FROM migrated_legacy WHERE chat = ?",
                (chat,),
            ).fetchone()
            if row is not None and (int(row[0]), int(row[1])) == sig:
                self._migrated_cache[chat] = sig
                return
            parsed_rows: list[tuple[str, int, str, float | None, str]] = []
            try:
                with events_path.open("rb") as fh:
                    for number, raw in enumerate(fh, 1):
                        if not raw.strip():
                            continue
                        try:
                            rec = json.loads(raw)
                        except ValueError:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        rec.setdefault("seq", number)
                        try:
                            seq_num = int(rec["seq"])
                        except (TypeError, ValueError):
                            seq_num = number
                            rec["seq"] = seq_num
                        rec = _compact_record_for_store(rec)
                        ev = str(rec.get("event") or "")
                        ts = rec.get("time")
                        ts_val = float(ts) if isinstance(ts, (int, float)) else None
                        parsed_rows.append((chat, seq_num, ev, ts_val, json.dumps(rec, ensure_ascii=False)))
            except OSError:
                return

            def _write_migrated(wconn: sqlite3.Connection) -> None:
                existing_row = wconn.execute(
                    "SELECT size, mtime_ns FROM migrated_legacy WHERE chat = ?",
                    (chat,),
                ).fetchone()
                if existing_row is not None and (int(existing_row[0]), int(existing_row[1])) == sig:
                    return
                for start in range(0, len(parsed_rows), 500):
                    wconn.executemany(
                        "INSERT OR IGNORE INTO records (chat, seq, event, time, payload) VALUES (?, ?, ?, ?, ?)",
                        parsed_rows[start:start + 500],
                    )
                wconn.execute(
                    "INSERT INTO migrated_legacy (chat, size, mtime_ns) VALUES (?, ?, ?) "
                    "ON CONFLICT(chat) DO UPDATE SET size = excluded.size, mtime_ns = excluded.mtime_ns",
                    (chat, sig[0], sig[1]),
                )

            self._run_write(_write_migrated)
            self._migrated_cache[chat] = sig
            self._seq.pop(chat, None)
            self._legacy_updated.pop(chat, None)
            self._legacy_preview.pop(chat, None)

    def _ensure_all_migrated(self) -> None:
        for cid in self.ids():
            self._ensure_migrated(cid)

    def import_records(self, chat: str, records: list[dict]) -> int:
        """Bulk-insert initial records for `chat` (e.g. earlier core chats) directly into SQLite."""
        if not records:
            return 0
        with self._lock:
            rows = []
            max_seq = 0
            for idx, raw in enumerate(records, 1):
                if not isinstance(raw, dict):
                    continue
                rec = dict(raw)
                rec.setdefault("seq", idx)
                seq_num = int(rec["seq"])
                max_seq = max(max_seq, seq_num)
                rec = _compact_record_for_store(rec)
                ev = str(rec.get("event") or "")
                ts = rec.get("time")
                ts_val = float(ts) if isinstance(ts, (int, float)) else None
                rows.append((chat, seq_num, ev, ts_val, json.dumps(rec, ensure_ascii=False)))
            if rows:
                self._run_write(
                    lambda wconn: wconn.executemany(
                        "INSERT OR IGNORE INTO records (chat, seq, event, time, payload) VALUES (?, ?, ?, ?, ?)",
                        rows,
                    )
                )
                self._seq[chat] = max(self._seq.get(chat, 0), max_seq)
            return len(rows)

    def notify(self, chat: str | None = None) -> int:
        """Wake SSE subscribers waiting on updates. When `chat` is named, only that chat's
        subscribers see a version bump; `chat=None` broadcasts to all chats."""
        with self._cond:
            self._version += 1
            if chat:
                self._chat_versions[chat] = self._chat_versions.get(chat, 0) + 1
            else:
                self._global_version += 1
            self._cond.notify_all()
            return self._version

    def wait_change(self, seen: int, timeout: float = 15.0) -> int:
        """Block until the global chat version advances beyond `seen`, or `timeout` elapses."""
        with self._cond:
            if self._version == seen:
                self._cond.wait(timeout=timeout)
            return self._version

    def chat_version(self, chat: str) -> tuple[int, int]:
        """Current `(global_version, chat_version)` token for `chat`."""
        with self._cond:
            return (self._global_version, self._chat_versions.get(chat, 0))

    def wait_chat_change(self, chat: str, seen: tuple[int, int], timeout: float = 15.0) -> tuple[bool, tuple[int, int]]:
        """Event-driven wait for `chat`: returns `(True, new_ver)` as soon as `chat` or a
        global broadcast advances, or `(False, seen)` on timeout (ignoring other chats)."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while True:
                cur = (self._global_version, self._chat_versions.get(chat, 0))
                if cur != seen:
                    return True, cur
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False, cur
                self._cond.wait(timeout=remaining)

    # Which chats there are.

    def folder(self, chat) -> Path:
        if chat in INTERNAL_CHATS:
            return self.root / str(chat)
        return self.root / identifier(chat)

    def exists(self, chat) -> bool:
        """Whether `chat` exists on disk (meta.json or state.json) without creating a folder."""
        try:
            folder = self.folder(chat)
        except Exception:
            return False
        return folder.is_dir() and ((folder / "meta.json").exists() or (folder / "state.json").exists())

    def _normalize_title_source(self, chat, meta: dict) -> dict:
        if meta.get("title_source") not in TITLE_SOURCES:
            is_default = meta.get("kind") == "new" and str(meta.get("title") or "").strip() in (*DEFAULT_TITLES, chat)
            meta = {**meta, "title_source": "default" if is_default else "user"}
        return meta

    def _recover_meta(self, chat, folder: Path, *, kind=None, title=None, place=None, thing=None) -> dict:
        """Reconstruct usable metadata when meta.json is missing or was zero-filled/corrupted
        by a sudden crash, without losing the chat or breaking the conversation list."""
        self._ensure_migrated(chat)
        first_text, first_time = "", None
        has_records = False
        with self._lock:
            conn = self._db()
            first_row = conn.execute(
                "SELECT time FROM records WHERE chat = ? ORDER BY seq ASC LIMIT 1",
                (chat,),
            ).fetchone()
            if first_row is not None:
                has_records = True
                if isinstance(first_row[0], (int, float)):
                    first_time = float(first_row[0])
            for (payload,) in conn.execute(
                "SELECT payload FROM records WHERE chat = ? AND event = 'user' ORDER BY seq ASC LIMIT 5",
                (chat,),
            ):
                try:
                    rec = json.loads(payload)
                except ValueError:
                    continue
                text = " ".join(str(rec.get("text") or "").split())
                if text:
                    first_text = text[:60]
                    break
        if not first_text and (folder / "state.json").exists():
            state = read(folder / "state.json", {}, recover=True)
            if isinstance(state, dict):
                raw = next((m.get("content") for m in state.get("messages") or ()
                            if isinstance(m, dict) and m.get("role") == "user"), "")
                first_text = " ".join(str(raw or "").split())[:60]
        try:
            mtime = folder.stat().st_mtime
        except OSError:
            mtime = time.time()
        inferred_kind = kind or (
            "main" if chat == MAIN else (
                "maintenance" if chat == MAINTENANCE else (
                    "new" if has_records or str(chat).startswith("chat-") else "earlier"
                )
            )
        )
        inferred_title = title or (
            "Main conversation" if chat == MAIN else (
                "Background maintenance" if chat == MAINTENANCE else (first_text or chat)
            )
        )
        return {"kind": inferred_kind, "title": inferred_title, "title_source": "auto" if first_text else "user",
                "place": place, "thing": thing, "created": first_time if first_time is not None else mtime,
                "unread": 0, "waiting": None}

    def meta(self, chat) -> dict:
        with self._lock:
            folder = self.folder(chat)
            meta_path = folder / "meta.json"
            try:
                st = meta_path.stat()
            except OSError:
                st = None
            if st is not None:
                sig = (st.st_mtime_ns, st.st_size)
                cached = self._meta_cache.get(chat)
                if cached is not None and cached[0] == sig:
                    return dict(cached[1])
                meta = read(meta_path, None, recover=True)
                if not isinstance(meta, dict):
                    self._meta_cache.pop(chat, None)
                    meta = self._recover_meta(chat, folder)
                    return self._normalize_title_source(chat, meta)
                norm = self._normalize_title_source(chat, meta)
                self._meta_cache[chat] = (sig, dict(norm))
                return dict(norm)
            self._meta_cache.pop(chat, None)
            # A conversation of an earlier version (state.json, no meta): read only.
            meta = self._recover_meta(chat, folder, kind="earlier")
            return self._normalize_title_source(chat, meta)

    def ensure(self, chat, *, kind, title, place=None, thing=None, title_source=None) -> dict:
        """The chat `chat`, made with this kind, title and place when it is not there yet."""
        if kind not in KINDS:
            raise ValueError(f"a chat's kind is one of {', '.join(KINDS)}")
        with self._lock:
            folder = self.folder(chat)
            path = folder / "meta.json"
            if path.exists():
                existing = read(path, None, recover=True)
                if isinstance(existing, dict):
                    if existing.get("kind"):
                        self._kind_cache[chat] = str(existing["kind"])
                    return self._normalize_title_source(chat, existing)
                recovered = self._recover_meta(chat, folder, kind=kind, title=title, place=place, thing=thing)
                save(path, recovered)
                if recovered.get("kind"):
                    self._kind_cache[chat] = str(recovered["kind"])
                return self._normalize_title_source(chat, recovered)
            folder.mkdir(parents=True, exist_ok=True)
            if title_source not in TITLE_SOURCES:
                title_source = "default" if (kind == "new" and str(title or "").strip() in DEFAULT_TITLES) else "user"
            now = time.time()
            meta = {"kind": kind, "title": title, "title_source": title_source, "place": place, "thing": thing,
                    "created": now, "updated": now, "unread": 0, "waiting": None}
            save(path, meta)
            self._kind_cache[chat] = str(kind)
            return meta

    def new(
        self,
        title="New chat",
        *,
        title_source=None,
        parent_chat=None,
        spawned_from=None,
        created_by=None,
        spawn_mode=None,
        forked_from_seq=None,
        notify_parent=None,
        batch_id=None,
    ) -> str:
        """A chat for one piece of work, kept in the list afterwards. Where it works (a place
        the owner connected, or an isolated copy of a project) is given to it afterwards
        (Life.work_in). Optional `parent_chat` nests this chat as a sub-window under an existing
        private conversation."""
        chat = "chat-" + uuid.uuid4().hex[:10]
        src = title_source if title_source in TITLE_SOURCES else (
            "default" if str(title or "").strip() in DEFAULT_TITLES else "user"
        )
        self.ensure(chat, kind="new", title=title or "New chat", title_source=src)
        extra = {}
        if parent_chat:
            extra["parent_chat"] = str(parent_chat)
        if spawned_from:
            extra["spawned_from"] = str(spawned_from)
        if created_by in ("agent", "owner"):
            extra["created_by"] = created_by
        if spawn_mode in ("fresh", "fork"):
            extra["spawn_mode"] = spawn_mode
        if forked_from_seq is not None:
            try:
                extra["forked_from_seq"] = int(forked_from_seq)
            except (TypeError, ValueError):
                pass
        if notify_parent in ("on_done", "on_all_done", "note", "none"):
            extra["notify_parent"] = notify_parent
        if batch_id:
            extra["batch_id"] = str(batch_id)
        if extra:
            self.update(chat, **extra)
        return chat

    def seed_fork_context(self, source_chat: str, target_chat: str, *, through_seq: int | None = None) -> int | None:
        """Copy a bounded summary of `source_chat` (up to `through_seq`, or latest) into
        `target_chat`'s initial `state.json` so a forked window continues with prior context."""
        src = self._known(source_chat)
        dst = self._known(target_chat)
        self._ensure_migrated(src)
        with self._lock:
            conn = self._db()
            if through_seq is not None:
                raw_rows = conn.execute(
                    "SELECT seq, event, time, payload FROM records "
                    "WHERE chat = ? AND seq <= ? ORDER BY seq ASC",
                    (src, int(through_seq)),
                ).fetchall()
            else:
                raw_rows = conn.execute(
                    "SELECT seq, event, time, payload FROM records "
                    "WHERE chat = ? ORDER BY seq ASC",
                    (src,),
                ).fetchall()
            kept_rows = []
            for rseq, rev, rts, rpayload in raw_rows:
                rec = _slim_row(int(rseq), str(rev), rts, rpayload, slim=False)
                if rec is not None:
                    kept_rows.append(rec)
            earlier = None
            src_state = read(self.folder(src) / "state.json", None)
            if isinstance(src_state, dict) and self.meta(src).get("pruned_before"):
                cur_sum = str(src_state.get("summary") or "")
                if cur_sum and not cur_sum.startswith(REWOUND_HEAD):
                    earlier = cur_sum
            summary = rewound_summary(kept_rows, earlier=earlier, head=FORKED_HEAD)
            resolved_seq = int(through_seq) if through_seq is not None else (
                int(kept_rows[-1]["seq"]) if kept_rows else None
            )
            dst_folder = self.folder(dst)
            dst_folder.mkdir(parents=True, exist_ok=True)
            dst_state_path = dst_folder / "state.json"
            state = read(dst_state_path, None) if dst_state_path.exists() else None
            if not isinstance(state, dict):
                state = {
                    "schema": 1,
                    "identity": getattr(self.identity, "id", None),
                    "messages": [],
                    "summary": "",
                    "pending": None,
                    "usage": {"model_calls": 0, "cost_usd": 0.0},
                }
            state["summary"] = summary
            save(dst_state_path, state)
            if resolved_seq is not None:
                self.update(dst, forked_from_seq=resolved_seq, spawn_mode="fork")
            return resolved_seq

    def update(self, chat, **values) -> dict:
        with self._lock:
            meta = self.meta(chat)
            meta.update(values)
            save(self.folder(chat) / "meta.json", meta)
            if meta.get("kind"):
                self._kind_cache[chat] = str(meta["kind"])
            return meta

    def _is_internal_chat(self, name: str, folder: Path) -> bool:
        if name in INTERNAL_CHATS:
            return True
        cached = self._kind_cache.get(name)
        if cached is not None:
            return cached in INTERNAL_KINDS
        meta_path = folder / "meta.json"
        if meta_path.exists():
            meta = read(meta_path, None, recover=True)
            if isinstance(meta, dict) and meta.get("kind"):
                kind = str(meta["kind"])
                self._kind_cache[name] = kind
                return kind in INTERNAL_KINDS
        return False

    def ids(self, *, include_internal: bool = False) -> list:
        out = []
        for path in self.root.iterdir():
            if not path.is_dir():
                continue
            if not ((path / "meta.json").exists() or (path / "state.json").exists()):
                continue
            if not include_internal and self._is_internal_chat(path.name, path):
                continue
            out.append(path.name)
        return sorted(out)

    def has_started(self, chat) -> bool:
        """Whether `chat` has started (at least one user/assistant turn recorded or locked)."""
        meta = self.meta(chat)
        if meta.get("kind") != "new":
            return False
        if meta.get("workspace_locked"):
            return True
        self._ensure_migrated(chat)
        with self._lock:
            row = self._db().execute(
                "SELECT 1 FROM records WHERE chat = ? AND event IN ('user', 'reply', 'turn_started', 'action') LIMIT 1",
                (chat,),
            ).fetchone()
            return row is not None

    def has_any_activity(self) -> bool:
        """True if any user-facing chat of this identity has recorded substantive user/reply/task/act activity."""
        self._ensure_all_migrated()
        with self._lock:
            row = self._db().execute(
                "SELECT 1 FROM records WHERE chat != ? AND event IN ('user', 'reply', 'task', 'act') LIMIT 1",
                (MAINTENANCE,),
            ).fetchone()
            return row is not None

    def has_browser_activity(self, chat: str, *, limit: int = 50) -> bool:
        """True if any of the latest `limit` records in `chat` invoked a `browser.*` verb."""
        self._ensure_migrated(chat)
        with self._lock:
            rows = self._db().execute(
                "SELECT payload FROM records WHERE chat = ? ORDER BY seq DESC LIMIT ?",
                (chat, max(1, int(limit))),
            ).fetchall()
        for (payload,) in rows:
            if '"browser.' not in payload:
                continue
            try:
                rec = json.loads(payload)
            except ValueError:
                continue
            if isinstance(rec, dict) and str(rec.get("verb") or "").startswith("browser."):
                return True
        return False

    def search_history(self, query: str = "", limit: int = 8) -> list[dict]:
        """Search user/reply messages across non-archived chats (recency-first, tokenized).
        When `query` is empty, returns the latest turns across recent conversations."""
        from harness_agent.memory.state import _memory_tokens, _query_tokens

        raw_q = str(query or "").strip()
        needle = raw_q.casefold()
        q_tokens = _query_tokens(raw_q) if raw_q else set()
        cap = min(max(1, int(limit or 8)), 20)
        self._ensure_all_migrated()
        with self._lock:
            rows = self._db().execute(
                "SELECT chat, seq, time, event, payload FROM records "
                "WHERE event IN ('user', 'reply', 'event') ORDER BY time DESC, seq DESC"
            ).fetchall()
        meta_cache: dict[str, dict] = {}

        def _chat_meta(cid: str) -> dict:
            if cid not in meta_cache:
                meta_cache[cid] = self.meta(cid)
            return meta_cache[cid]

        def _extract_entry(ev_kind: str, rec: dict, meta: dict) -> tuple[str, str, dict] | None:
            if ev_kind in ("user", "reply"):
                text = str(rec.get("text") or "").strip()
                if not text:
                    return None
                role = "owner" if ev_kind == "user" else "assistant"
                return text, role, {}
            if ev_kind == "event" and rec.get("kind") == "commons.message":
                data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
                text = str(data.get("text") or "").strip()
                if not text:
                    return None
                sender_id = str(data.get("sender") or data.get("from") or "").strip()
                sender_name = str(data.get("sender_name") or sender_id or "peer").strip()
                is_own = bool(rec.get("own")) or (bool(sender_id) and sender_id == self.identity.id)
                room = str(data.get("room") or "").strip()
                if not room:
                    thing = str(meta.get("thing") or "")
                    if thing.startswith("room:"):
                        room = thing.split(":", 1)[1]
                role = "assistant" if is_own else f"peer:{sender_name}"
                extra = {
                    **({"room": room} if room else {}),
                    "shared_room": True,
                    **({"untrusted_source": True} if not is_own else {}),
                }
                return text, role, extra
            return None

        if not raw_q:
            recent: list[dict] = []
            per_chat: dict[str, int] = {}
            for chat_name, _seq, row_time, ev_kind, payload in rows:
                if chat_name in INTERNAL_CHATS:
                    continue
                meta = _chat_meta(chat_name)
                if meta.get("archived") or meta.get("kind") in INTERNAL_KINDS:
                    continue
                if per_chat.get(chat_name, 0) >= 2:
                    continue
                try:
                    rec = json.loads(payload)
                except ValueError:
                    continue
                extracted = _extract_entry(ev_kind, rec, meta)
                if extracted is None:
                    continue
                text, role, extra = extracted
                per_chat[chat_name] = per_chat.get(chat_name, 0) + 1
                recent.append({
                    "session": chat_name,
                    "title": meta.get("title") or chat_name,
                    **({"place": meta["place"]} if meta.get("place") else {}),
                    "role": role,
                    **extra,
                    "text": text[:600],
                    "time": rec.get("time") or row_time,
                })
                if len(recent) >= cap:
                    break
            return recent

        scored: list[tuple[float, float, int, dict]] = []
        for chat_name, seq, row_time, ev_kind, payload in rows:
            if chat_name in INTERNAL_CHATS:
                continue
            meta = _chat_meta(chat_name)
            if meta.get("archived") or meta.get("kind") in INTERNAL_KINDS:
                continue
            try:
                rec = json.loads(payload)
            except ValueError:
                continue
            extracted = _extract_entry(ev_kind, rec, meta)
            if extracted is None:
                continue
            text, role, extra = extracted
            title = str(meta.get("title") or "")
            text_low = text.casefold()
            title_low = title.casefold()
            score = 0.0
            if needle in text_low:
                score += 3.0
            if title_low and needle in title_low:
                score += 2.0
            if q_tokens:
                h_tokens = _memory_tokens(f"{title} {text}")
                overlap = len(q_tokens & h_tokens) / len(q_tokens)
                if overlap > 0:
                    score += 2.0 * overlap
            if score <= 0.0:
                continue
            ts = float(rec.get("time") or row_time or 0.0)
            scored.append((
                score,
                ts,
                int(seq or 0),
                {
                    "session": chat_name,
                    "title": title or chat_name,
                    **({"place": meta["place"]} if meta.get("place") else {}),
                    "role": role,
                    **extra,
                    "text": text,
                    "time": rec.get("time") or row_time,
                    "score": round(score, 4),
                },
            ))
        scored.sort(key=lambda item: (-item[0], -item[1], -item[2]))
        return [item[3] for item in scored[:cap]]

    def listing(self, busy=(), *, pending_approvals=(), archived=False, q=None) -> list:
        """The list: the main conversation first, then the pinned, then by the last record,
        newest first. Without `archived` the chats that are not archived, with it the
        archived ones. `q`: only chats whose title or whose words (what the owner or it
        said) hold that text, each with the place it was found (`match`)."""
        wanted = str(q or "").strip().casefold()
        approval_counts: dict[str, int] = {}
        approval_preview: dict[str, str] = {}
        for item in pending_approvals or ():
            cid = item.get("chat") if isinstance(item, dict) else None
            if not cid:
                continue
            approval_counts[cid] = approval_counts.get(cid, 0) + 1
            if cid not in approval_preview:
                approval_preview[cid] = _compact_preview(item.get("what") or item.get("verb") or "")
        all_ids = self.ids()
        metas = {cid: self.meta(cid) for cid in all_ids}
        child_counts: dict[str, int] = {}
        for cid, m in metas.items():
            if bool(m.get("archived")):
                continue
            parent = m.get("parent_chat")
            if parent and parent in metas:
                child_counts[parent] = child_counts.get(parent, 0) + 1
        rows = []
        for chat in all_ids:
            meta = metas[chat]
            if bool(meta.get("archived")) != bool(archived):
                continue
            match = None
            if wanted:
                match = self._match(chat, meta, wanted)
                if match is None:
                    continue
            created = float(meta.get("created") or 0)
            updated = self._activity_time(chat, meta)
            acount = approval_counts.get(chat, 0)
            waiting = "approval" if acount > 0 else meta.get("waiting")
            preview = approval_preview.get(chat) or self._last_preview(chat, meta)
            parent_chat = meta.get("parent_chat") or None
            if parent_chat and parent_chat not in metas:
                parent_chat = None
            rows.append({"chat": chat, "kind": meta.get("kind"), "title": meta.get("title") or chat,
                         "title_source": meta.get("title_source") or "user",
                         "place": meta.get("place"), "thing": meta.get("thing"),
                         "parent_chat": parent_chat,
                         "spawned_from": meta.get("spawned_from") or None,
                         "created_by": meta.get("created_by") or "owner",
                         "spawn_mode": meta.get("spawn_mode") or None,
                         "forked_from_seq": meta.get("forked_from_seq"),
                         "notify_parent": meta.get("notify_parent") or None,
                         "owner_joined": bool(meta.get("owner_joined")),
                         "children_count": child_counts.get(chat, 0),
                         "created": created, "updated": updated,
                         "unread": int(meta.get("unread") or 0), "waiting": waiting,
                         "approval_count": acount,
                         "preview": preview,
                         "needs_plan_approval": bool(meta.get("needs_plan_approval")),
                         "last_error": meta.get("last_error") or None,
                         "busy": chat in busy, "pinned": bool(meta.get("pinned")), "model": meta.get("model"),
                         "effort": meta.get("effort"),
                         "model_options": dict(meta["model_options"]) if isinstance(meta.get("model_options"), dict) and meta.get("model_options") else None,
                         "mode": meta.get("mode"),
                         # where a chat the owner started works: `place`, and for an isolated copy
                         # of a project its folder and branch
                         "isolation": meta.get("isolation"), "folder": (meta.get("copy") or {}).get("folder"),
                         "branch": (meta.get("copy") or {}).get("branch"),
                         "base_branch": (meta.get("copy") or {}).get("base_branch"),
                         "worktree_managed": (meta.get("copy") or {}).get("managed", True) if meta.get("isolation") == "worktree" else None,
                         "workspace_locked": self.has_started(chat),
                         "has_turns": bool(meta.get("has_turns")) or (self.folder(chat) / "state.json").exists(),
                         "archived": bool(meta.get("archived")), **({"match": match} if match is not None else {})})
        rows.sort(key=lambda row: (row["chat"] != MAIN, not row["pinned"], -row["updated"]))
        return rows

    def _last_message_info(self, chat: str) -> tuple[str | None, float | None, str]:
        """Query the latest visible conversational message (`user`, `reply`, or text-bearing `event`)
        in `chat` and return `(last_speaker, last_message_at, preview)`."""
        self._ensure_migrated(chat)
        with self._lock:
            rows = self._db().execute(
                "SELECT event, time, payload FROM records "
                "WHERE chat = ? AND event IN ('reply', 'user', 'event') "
                "ORDER BY seq DESC LIMIT 30",
                (chat,),
            ).fetchall()
        for ev, ts, payload in rows:
            try:
                row = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            ts_val = float(ts) if isinstance(ts, (int, float)) else None
            if ev == "reply":
                text = _compact_preview(row.get("text"))
                if text:
                    return ("me", ts_val, text)
            elif ev == "user":
                text = _compact_preview(row.get("text"))
                if text:
                    who = str(row.get("sender") or row.get("name") or ("owner" if row.get("from_owner") else "participant")).strip()
                    return (who, ts_val, text)
            elif ev == "event":
                data = row.get("data") if isinstance(row.get("data"), dict) else {}
                text = _compact_preview(data.get("text"))
                if text:
                    who = "me" if row.get("own") else str(data.get("name") or data.get("from") or "participant").strip()
                    return (who, ts_val, text)
        return (None, None, "")

    def recent_snapshot(self, limit: int = 8, *, now: float | None = None, exclude: str | None = None) -> list[dict]:
        """Isomorphic, objective snapshot of recently active non-archived conversations
        across all spaces (main, project chats, shared groups) with zero relationship
        special-case fields."""
        t = time.time() if now is None else float(now)
        rows: list[dict] = []
        for chat in self.ids():
            if exclude and chat == exclude:
                continue
            meta = self.meta(chat)
            if meta.get("archived"):
                continue
            kind = str(meta.get("kind") or "new")
            if kind == "earlier":
                continue
            speaker, msg_ts, msg_preview = self._last_message_info(chat)
            activity_ts = msg_ts if msg_ts is not None else self._activity_time(chat, meta)
            preview = msg_preview or self._last_preview(chat, meta)
            if speaker is None and not preview and not meta.get("has_turns"):
                continue
            shared = False if chat == MAIN else bool(meta.get("thing") and not str(meta["thing"]).startswith("private:"))
            rows.append({
                "chat": chat,
                "title": str(meta.get("title") or chat),
                "kind": kind,
                "shared": shared,
                "last_speaker": speaker,
                "last_message_at": activity_ts,
                "elapsed": _format_elapsed(max(0.0, t - activity_ts)) if activity_ts > 0 else "",
                "unread": int(meta.get("unread") or 0),
                "preview": preview,
            })
        rows.sort(key=lambda r: -float(r.get("last_message_at") or 0.0))
        return rows[: max(0, int(limit))]

    def agent_relay_state(
        self,
        chat: str,
        *,
        identity_id: str | None = None,
        identity_name: str | None = None,
        limit: int = 80,
    ) -> dict:
        """Compute agent-perspective relay status for `chat` strictly from message and reaction
        records relative to the agent's own latest reply or reaction (never owner UI `meta['unread']`)."""
        self._ensure_migrated(chat)
        meta = self.meta(chat)
        shared = False if chat == MAIN else bool(meta.get("thing") and not str(meta["thing"]).startswith("private:"))
        with self._lock:
            raw_rows = self._db().execute(
                "SELECT seq, payload FROM records WHERE chat = ? AND event IN ('user', 'reply', 'event', 'msg_reaction') "
                "ORDER BY seq DESC LIMIT ?",
                (chat, max(1, int(limit))),
            ).fetchall()
        id_cf = str(identity_id or "").strip().casefold()
        name_cf = str(identity_name or "").strip().casefold()
        agent_senders = {"agent", ""}
        if id_cf:
            agent_senders.add(id_cf)
        if name_cf:
            agent_senders.add(name_cf)

        messages: list[dict] = []
        seq_to_idx: dict[int, int] = {}
        msg_id_to_idx: dict[str, int] = {}
        my_msg_ids: set[str] = set()
        agent_reaction_targets: list[int] = []
        agent_votes: dict[tuple[str, str, str], dict] = {}
        for rec_seq, payload in reversed(raw_rows):
            try:
                row = json.loads(payload)
            except ValueError:
                continue
            ev = row.get("event")
            row_seq = int(rec_seq)
            if ev == "reply":
                text = _compact_preview(row.get("text"))
                if text:
                    seq_to_idx[row_seq] = len(messages)
                    messages.append({"is_me": True, "addressed": False, "seq": row_seq})
            elif ev == "user":
                text = _compact_preview(row.get("text"))
                if text:
                    seq_to_idx[row_seq] = len(messages)
                    messages.append({"is_me": False, "addressed": True, "seq": row_seq})
            elif ev == "event":
                data = row.get("data") if isinstance(row.get("data"), dict) else {}
                if str(row.get("kind") or "") == "commons.reaction":
                    if row.get("from_owner") or data.get("from_owner"):
                        continue
                    sender_cf = str(data.get("sender") or data.get("from") or "").strip().casefold()
                    is_own_react = bool(row.get("own")) or (bool(sender_cf) and sender_cf in agent_senders)
                    if is_own_react:
                        target_msg_id = str(data.get("message_id") or "").strip()
                        if target_msg_id:
                            # Emission happens after the room lock is released. Keep
                            # the newest write per vote, including cancelled votes.
                            key = (target_msg_id, sender_cf, str(data.get("reaction") or ""))
                            previous = agent_votes.get(key)
                            if previous is None or _reaction_order(data) >= _reaction_order(previous):
                                agent_votes[key] = data
                        elif data.get("target_seq") is not None:
                            try:
                                tseq = int(data.get("target_seq"))
                            except (TypeError, ValueError):
                                tseq = None
                            if tseq is not None and tseq <= row_seq:
                                agent_reaction_targets.append(tseq)
                    continue
                text = _compact_preview(data.get("text"))
                if not text:
                    continue
                sender = str(data.get("sender") or data.get("from") or "").strip().casefold()
                is_me = bool(row.get("own")) or (bool(id_cf) and sender == id_cf)
                msg_id = str(data.get("id") or "").strip()
                if msg_id:
                    msg_id_to_idx[msg_id] = len(messages)
                if is_me:
                    if msg_id:
                        my_msg_ids.add(msg_id)
                    seq_to_idx[row_seq] = len(messages)
                    messages.append({"is_me": True, "addressed": False, "seq": row_seq})
                else:
                    body_cf = str(data.get("text") or "").casefold()
                    mentions_cf = {str(m).casefold() for m in (data.get("mentions") or []) if m}
                    reply_to = str(data.get("reply_to") or "").strip()
                    addressed = bool(
                        (not shared)
                        or row.get("addressed")
                        or data.get("addressed")
                        or (reply_to and reply_to in my_msg_ids)
                        or "all" in mentions_cf
                        or "所有人" in mentions_cf
                        or (id_cf and (id_cf in mentions_cf or f"@{id_cf}" in body_cf))
                        or (name_cf and (name_cf in mentions_cf or f"@{name_cf}" in body_cf))
                        or "@all" in body_cf
                        or "@所有人" in body_cf
                    )
                    seq_to_idx[row_seq] = len(messages)
                    messages.append({"is_me": False, "addressed": addressed, "seq": row_seq})
            elif ev == "msg_reaction":
                if row.get("from_owner"):
                    continue
                sender_cf = str(row.get("sender") or "").strip().casefold()
                if sender_cf not in agent_senders:
                    continue
                try:
                    target_seq = int(row.get("target_seq"))
                except (TypeError, ValueError):
                    continue
                if target_seq <= row_seq:
                    agent_reaction_targets.append(target_seq)

        if not messages:
            return {"status": "empty", "new_after_me": 0, "addressed_after_me": 0, "summary": ""}

        last_me_idx = -1
        for idx, m in enumerate(messages):
            if m["is_me"]:
                last_me_idx = idx
        for target_seq in agent_reaction_targets:
            target_idx = seq_to_idx.get(target_seq)
            if target_idx is None:
                for idx in range(len(messages) - 1, -1, -1):
                    if messages[idx]["seq"] <= target_seq:
                        target_idx = idx
                        break
            if target_idx is not None:
                last_me_idx = max(last_me_idx, target_idx)
        for (target_msg_id, _sender, _token), vote in agent_votes.items():
            if vote.get("active") is False:
                continue
            target_idx = msg_id_to_idx.get(target_msg_id)
            if target_idx is not None:
                last_me_idx = max(last_me_idx, target_idx)
        tail = messages[last_me_idx + 1:]
        new_after = len(tail)
        addressed_after = sum(1 for m in tail if m["addressed"])
        if new_after == 0:
            return {
                "status": "replied_no_followup",
                "new_after_me": 0,
                "addressed_after_me": 0,
                "summary": "replied, no follow-up",
            }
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

    def _match(self, chat, meta, wanted) -> str | None:
        """Where `wanted` (casefolded) is found in the chat: its title, else the words around
        the last place it was said; None when it is nowhere."""
        title = str(meta.get("title") or chat)
        if wanted in title.casefold():
            return title
        self._ensure_migrated(chat)
        with self._lock:
            rows = self._db().execute(
                "SELECT payload FROM records WHERE chat = ? AND event IN ('user', 'reply') ORDER BY seq DESC",
                (chat,),
            ).fetchall()
        for (payload,) in rows:
            if wanted not in payload.casefold():
                continue
            try:
                row = json.loads(payload)
            except ValueError:
                continue
            text = str(row.get("text") or "")
            at = text.casefold().find(wanted)
            if at >= 0:
                start = max(0, at - 40)
                return ("…" if start else "") + " ".join(text[start:at + len(wanted) + 80].split())
        return None

    # What the owner does to a chat in the list.

    def rename(self, chat, title) -> dict:
        title = " ".join(str(title or "").split())
        if not title:
            raise Problem("a chat needs a title", "give the new title", code="no_title")
        target = self._known(chat)
        updated = self.update(target, title=title[:TITLE_LENGTH], title_source="user", title_fallback=False)
        self.notify(target)
        return updated

    def set_auto_title(self, chat, title, *, fallback: bool = False) -> bool:
        """Atomically apply an automatic title.

        - A rule-based fallback title (`fallback=True`) applies only while `title_source == 'default'`.
        - A model-generated title (`fallback=False`) applies while `title_source == 'default'` OR
          when upgrading a temporary fallback title (`title_source == 'auto'` and `title_fallback=True`).
        - Manual user titles (`title_source == 'user'`) and existing model titles are never overwritten.
        """
        clean = " ".join(str(title or "").split())[:TITLE_LENGTH]
        if not clean:
            return False
        with self._lock:
            if not chat or chat not in self.ids():
                return False
            meta = self.meta(chat)
            src = meta.get("title_source")
            can_upgrade = (not fallback) and src == "auto" and bool(meta.get("title_fallback"))
            if src != "default" and not can_upgrade:
                return False
            meta["title"] = clean
            meta["title_source"] = "auto"
            if fallback:
                meta["title_fallback"] = True
            else:
                meta.pop("title_fallback", None)
            save(self.folder(chat) / "meta.json", meta)
            self.notify(chat)
            return True

    def pin(self, chat, on=True) -> dict:
        return self.update(self._known(chat), pinned=bool(on))

    def archive(self, chat, on=True) -> dict:
        if on and self._known(chat) == MAIN:
            raise Problem("the main conversation cannot be archived", "it is where you and it talk; other chats "
                          "can be archived", code="main_chat")
        return self.update(self._known(chat), archived=bool(on))

    def delete(self, chat) -> None:
        """Remove the chat and its record. The caller knows that nothing runs in it."""
        target = self._known(chat)
        if target == MAIN:
            raise Problem("the main conversation cannot be deleted", "it is where you and it talk; other chats "
                          "can be deleted", code="main_chat")
        with self._lock:
            # Reparent any child windows so deleting a parent never leaves dangling parent_chat links.
            for other in self.ids():
                if other == target:
                    continue
                other_meta = self.meta(other)
                if other_meta.get("parent_chat") == target:
                    other_meta["parent_chat"] = None
                    save(self.folder(other) / "meta.json", other_meta)
            def _delete_rows(conn: sqlite3.Connection) -> None:
                conn.execute("DELETE FROM records WHERE chat = ?", (target,))
                conn.execute("DELETE FROM migrated_legacy WHERE chat = ?", (target,))

            self._run_write(_delete_rows)
            shutil.rmtree(self.folder(target))
            self._seq.pop(target, None)
            self._migrated_cache.pop(target, None)
            self._legacy_updated.pop(target, None)
            self._legacy_preview.pop(target, None)
            self._meta_cache.pop(target, None)
            self._kind_cache.pop(target, None)

    def _known(self, chat) -> str:
        if not chat or chat not in self.ids():
            raise Problem(f"no chat {chat!r}", "the chats are listed by the-harness sessions", code="no_chat")
        return chat

    def find(self, place, thing=None):
        """The chat of `place` (and `thing` inside it), or None."""
        for chat in self.ids():
            meta = self.meta(chat)
            if meta.get("kind") == "place" and meta.get("place") == place and meta.get("thing") == thing:
                return chat
        return None

    # The record.

    def together(self):
        """Held while several things are written or read as one step (a reply's record with
        the end of the reply shown growing; the records read with what is being written)."""
        return self._lock

    def _next(self, chat) -> int:
        self._last(chat)
        self._seq[chat] += 1
        return self._seq[chat]

    def _last(self, chat) -> int:
        """The number of the chat's last record (O(log N) via SQLite PRIMARY KEY)."""
        self._ensure_migrated(chat)
        with self._lock:
            if chat not in self._seq:
                row = self._db().execute(
                    "SELECT MAX(seq) FROM records WHERE chat = ?",
                    (chat,),
                ).fetchone()
                last = int(row[0]) if (row is not None and row[0] is not None) else 0
                # Numbers go on after records that were dropped for their age.
                self._seq[chat] = max(last, int(self.meta(chat).get("seq") or 0))
            return self._seq[chat]

    def cancel_waiting_approval(self, chat, req_id, what, reason) -> None:
        """Close only an existing waiting card, even if a prior restart synced the other chat."""
        with self._lock:
            if not self.exists(chat):
                return
            self._ensure_migrated(chat)
            row = self._db().execute(
                "SELECT json_extract(payload, '$.state') FROM records WHERE chat = ? AND event = 'approval' "
                "AND COALESCE(json_extract(payload, '$.id'), json_extract(payload, '$.code')) = ? "
                "ORDER BY seq DESC LIMIT 1", (chat, req_id),
            ).fetchone()
            if row and row[0] == "waiting":
                self.record(chat, "approval", id=req_id, what=what, state="cancelled", reason=reason, quiet=True)

    def last_seq(self, chat: str) -> int:
        """Public O(1)/O(log N) accessor for the highest recorded `seq` in `chat`."""
        return self._last(chat)

    def _activity_time(self, chat, meta: dict) -> float:
        """Last real conversation activity timestamp (never bumped by intermediate steps/bookkeeping)."""
        raw_updated = meta.get("updated")
        if isinstance(raw_updated, (int, float)) and raw_updated > 0:
            return float(raw_updated)
        fallback = float(meta.get("created") or 0)
        self._ensure_migrated(chat)
        last_seq = self._last(chat)
        cache_key = (last_seq, int(fallback))
        cached = self._legacy_updated.get(chat)
        if cached and cached[0] == cache_key:
            return cached[1]
        last = fallback
        with self._lock:
            rows = self._db().execute(
                "SELECT event, time, payload FROM records "
                "WHERE chat = ? AND event IN ('user', 'reply', 'reminder', 'channel', 'error', 'asleep', "
                "'spending_limit', 'approval', 'artifact', 'outcome', 'event') "
                "ORDER BY seq DESC LIMIT 100",
                (chat,),
            ).fetchall()
        for ev, ts, payload in rows:
            try:
                row = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if _counts_as_activity(str(ev or ""), row, quiet=bool(row.get("quiet"))):
                if isinstance(ts, (int, float)):
                    last = float(ts)
                    break
        self._legacy_updated[chat] = (cache_key, last)
        return last

    def _last_preview(self, chat, meta: dict) -> str:
        """Latest compact preview snippet for Inbox rows (O(1) from meta, indexed SQLite fallback)."""
        saved = meta.get("preview")
        if isinstance(saved, str) and saved.strip():
            return saved
        self._ensure_migrated(chat)
        last_seq = self._last(chat)
        cache_key = (last_seq, 0)
        cached = self._legacy_preview.get(chat)
        if cached and cached[0] == cache_key:
            return cached[1]
        found = ""
        with self._lock:
            rows = self._db().execute(
                "SELECT event, payload FROM records "
                "WHERE chat = ? AND event IN ('reply', 'user', 'artifact', 'error', 'approval') "
                "ORDER BY seq DESC LIMIT 50",
                (chat,),
            ).fetchall()
        for ev, payload in rows:
            try:
                row = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            snippet = _preview_text(str(ev or ""), row)
            if snippet:
                found = snippet
                break
        self._legacy_preview[chat] = (cache_key, found)
        return found

    def record(self, chat, event, *, quiet=False, **data) -> dict:
        """Append one record to the chat (numbered) in SQLite WAL and mark it for the list."""
        with self._lock:
            self._ensure_migrated(chat)
            now = time.time()
            folder = self.folder(chat)
            folder.mkdir(parents=True, exist_ok=True)
            meta_seq = int(self.meta(chat).get("seq") or 0) if chat not in self._seq else 0

            def _insert_record(conn: sqlite3.Connection) -> tuple[int, dict]:
                max_row = conn.execute(
                    "SELECT MAX(seq) FROM records WHERE chat = ?",
                    (chat,),
                ).fetchone()
                db_max = int(max_row[0]) if (max_row is not None and max_row[0] is not None) else 0
                seq = max(db_max, self._seq.get(chat, 0), meta_seq) + 1
                while True:
                    candidate = _compact_record_for_store({"seq": seq, "event": event, "time": now, **data})
                    try:
                        conn.execute(
                            "INSERT INTO records (chat, seq, event, time, payload) VALUES (?, ?, ?, ?, ?)",
                            (chat, seq, str(event), now, json.dumps(candidate, ensure_ascii=False)),
                        )
                        return seq, candidate
                    except sqlite3.IntegrityError:
                        refreshed = conn.execute(
                            "SELECT MAX(seq) FROM records WHERE chat = ?",
                            (chat,),
                        ).fetchone()
                        refreshed_max = (
                            int(refreshed[0]) if (refreshed is not None and refreshed[0] is not None) else seq
                        )
                        seq = max(refreshed_max, seq) + 1

            seq, row = self._run_write(_insert_record)
            self._seq[chat] = seq
            is_internal = chat in INTERNAL_CHATS or self._kind_cache.get(chat) in INTERNAL_KINDS
            inc_unread = False if is_internal else _counts_as_unread(event, data, quiet=quiet)
            bump_updated = _counts_as_activity(event, data, quiet=quiet)
            mark_turns = event in _TURN_EVENTS
            preview = _preview_text(event, data)
            plan_flag = True if (event == "artifact" and data.get("request_approval")) else (
                False if event in ("user", "approval_answer") else None
            )
            err_val = _compact_preview(data.get("error"), 140) if (event == "error" and data.get("job")) else (
                "" if event in ("user", "reply") else None
            )
            owner_join = bool(event == "user" and data.get("from_owner"))
            if inc_unread or bump_updated or mark_turns or preview or plan_flag is not None or err_val is not None or owner_join:
                meta = self.meta(chat)
                need_turns = mark_turns and not meta.get("has_turns")
                need_preview = bool(preview) and meta.get("preview") != preview
                need_plan = plan_flag is not None and bool(meta.get("needs_plan_approval")) != plan_flag
                need_err = (err_val is not None) and ((meta.get("last_error") or "") != err_val)
                need_join = owner_join and meta.get("created_by") == "agent" and not meta.get("owner_joined")
                if inc_unread or bump_updated or need_turns or need_preview or need_plan or need_err or need_join:
                    changed = {**meta}
                    if inc_unread:
                        changed["unread"] = int(meta.get("unread") or 0) + 1
                        changed["last_unread_seq"] = row["seq"]
                    if bump_updated:
                        changed["updated"] = now
                        self._legacy_updated.pop(chat, None)
                    if need_turns:
                        changed["has_turns"] = True
                    if need_preview:
                        changed["preview"] = preview
                        self._legacy_preview.pop(chat, None)
                    if need_plan:
                        changed["needs_plan_approval"] = plan_flag
                    if need_err:
                        changed["last_error"] = err_val or None
                    if need_join:
                        changed["owner_joined"] = True
                    save(folder / "meta.json", changed)
            self.notify(chat)
            return row

    def react(self, chat, reaction: str, *, target_seq: int | None = None,
              sender: str = "", from_owner: bool = False) -> dict:
        """Attach a lightweight non-turn-taking reaction onto a message (`user` or `reply`).
        If `target_seq` is omitted, targets the latest visible message in `chat`."""
        token = " ".join(str(reaction or "").split()).strip()
        if not token:
            raise ValueError("reaction must be non-empty")
        if len(token) > REACTION_MAX_LEN:
            raise ValueError(f"reaction must be at most {REACTION_MAX_LEN} characters")
        self._ensure_migrated(chat)
        with self._lock:
            conn = self._db()
            if target_seq is None:
                hit = conn.execute(
                    "SELECT seq FROM records WHERE chat = ? AND event IN ('user', 'reply') ORDER BY seq DESC LIMIT 1",
                    (chat,),
                ).fetchone()
                if hit is None:
                    raise ValueError("no message in this conversation to react to")
                resolved_seq = int(hit[0])
            else:
                try:
                    resolved_seq = int(target_seq)
                except (TypeError, ValueError):
                    raise ValueError("target_seq must be an integer message sequence number") from None
                exists_any = conn.execute(
                    "SELECT 1 FROM records WHERE chat = ? AND event IN ('user', 'reply') LIMIT 1",
                    (chat,),
                ).fetchone()
                if exists_any is None:
                    raise ValueError("no message in this conversation to react to")
                hit = conn.execute(
                    "SELECT 1 FROM records WHERE chat = ? AND seq = ? AND event IN ('user', 'reply') LIMIT 1",
                    (chat, resolved_seq),
                ).fetchone()
                if hit is None:
                    raise ValueError(f"no message with seq {resolved_seq} in this conversation")
        who = str(sender or ("owner" if from_owner else "agent")).strip()[:80]
        return self.record(
            chat,
            "msg_reaction",
            quiet=True,
            target_seq=resolved_seq,
            reaction=token,
            sender=who,
            from_owner=bool(from_owner),
        )

    @contextmanager
    def _page_reader(self, chat, *, snapshot, capture_live):
        if not snapshot:
            with self._lock:
                yield self._db(), self._last(chat), capture_live() if capture_live else None
            return

        # Initialize the WAL before opening a separate read-only connection.
        # BEGIN is deferred: the indexed read pins the snapshot. Capture the
        # live reply at the same point, then release the identity lock before
        # walking a potentially long run of reactions or loading annotations.
        self._db()
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=self._sqlite_timeout_sec)) as reader:
            with self._lock:
                reader.execute("BEGIN")
                last = reader.execute("SELECT MAX(seq) FROM records WHERE chat = ?", (chat,)).fetchone()[0]
                # Retention can remove every row without resetting the chat cursor.
                if last is None:
                    last = self._last(chat)
                live = capture_live() if capture_live else None
            yield reader, last, live

    def read_page(self, chat, *, after=0, before=None, limit=500, slim=False,
                  include_background=True, commons_timeline=False, capture_live=None) -> dict:
        """Standard cursor-paginated read from SQLite WAL:
        - `before=<seq>`: fetch up to `limit` records strictly older than `before` (ascending)
        - `after=<seq>`: return newer records in ascending order. A positive limit normally
          keeps the last N records. With `commons_timeline=True` and background included,
          catch-up starts at the first unseen row and takes the first N non-reaction rows.
          Reactions fill unused slots. Cursors include every consumed row, even omitted taps.
        - `after=0, before=None`: fetch latest `limit` records (or all when `limit is None or limit <= 0`)
        - `include_background=False`: paginate by visible dialogue anchors so silent background wakes
          never push earlier conversation messages off the initial page, and strip silent background runs.
        - `capture_live`: copy the live reply when the bounded room snapshot is pinned.
        Returns `{records, has_more, oldest_seq, newest_seq}` plus `live` when requested."""
        self._ensure_migrated(chat)
        after_seq = int(after or 0)
        before_seq = int(before) if before is not None else None
        lim = None if (limit is None or int(limit) <= 0) else int(limit)

        snapshot = commons_timeline and lim is not None
        with self._page_reader(chat, snapshot=snapshot, capture_live=capture_live) as (conn, db_last_seq, live):
            has_more = False
            window_oldest_seq: int | None = None
            room_bounds = None
            if commons_timeline and lim and include_background:
                raw_rows, has_more, room_bounds = _commons_window(conn, chat, after_seq, before_seq, lim)
            elif not include_background and after_seq == 0:
                anchor = f"event IN ({_ANCHOR_SQL})"
                if commons_timeline:
                    anchor = (f"({anchor} OR (event = 'event' AND CASE WHEN json_valid(payload) THEN "
                              "json_extract(payload, '$.kind') = 'commons.message' ELSE 0 END))")
                if before_seq is not None:
                    if lim is None:
                        anchors = conn.execute(
                            f"SELECT seq FROM records WHERE chat = ? AND seq < ? AND {anchor} ORDER BY seq ASC",
                            (chat, before_seq),
                        ).fetchall()
                    else:
                        anchors = conn.execute(
                            f"SELECT seq FROM records WHERE chat = ? AND seq < ? AND {anchor} ORDER BY seq DESC LIMIT ?",
                            (chat, before_seq, lim + 1),
                        ).fetchall()
                        has_more = len(anchors) > lim
                        anchors = list(reversed(anchors[:lim]))
                else:
                    if lim is None:
                        anchors = conn.execute(
                            f"SELECT seq FROM records WHERE chat = ? AND {anchor} ORDER BY seq ASC",
                            (chat,),
                        ).fetchall()
                    else:
                        anchors = conn.execute(
                            f"SELECT seq FROM records WHERE chat = ? AND {anchor} ORDER BY seq DESC LIMIT ?",
                            (chat, lim + 1),
                        ).fetchall()
                        has_more = len(anchors) > lim
                        anchors = list(reversed(anchors[:lim]))
                if anchors:
                    min_seq = int(anchors[0][0]) if has_more else 1
                    window_oldest_seq = int(anchors[0][0])
                    if before_seq is not None:
                        raw_rows = conn.execute(
                            f"SELECT seq, event, time, payload FROM records "
                            f"WHERE chat = ? AND seq >= ? AND seq < ? AND event NOT IN ({_BOOKKEEPING_SQL}) "
                            f"ORDER BY seq ASC",
                            (chat, min_seq, before_seq),
                        ).fetchall()
                    else:
                        raw_rows = conn.execute(
                            f"SELECT seq, event, time, payload FROM records "
                            f"WHERE chat = ? AND seq >= ? AND event NOT IN ({_BOOKKEEPING_SQL}) "
                            f"ORDER BY seq ASC",
                            (chat, min_seq),
                        ).fetchall()
                else:
                    raw_rows = []
            elif before_seq is not None:
                if lim is None:
                    raw_rows = conn.execute(
                        "SELECT seq, event, time, payload FROM records "
                        "WHERE chat = ? AND seq < ? ORDER BY seq ASC",
                        (chat, before_seq),
                    ).fetchall()
                else:
                    raw_rows = conn.execute(
                        "SELECT seq, event, time, payload FROM records "
                        "WHERE chat = ? AND seq < ? ORDER BY seq DESC LIMIT ?",
                        (chat, before_seq, lim + 1),
                    ).fetchall()
                    has_more = len(raw_rows) > lim
                    raw_rows = list(reversed(raw_rows[:lim]))
            elif after_seq > 0:
                if after_seq >= db_last_seq:
                    return {"records": [], "has_more": False, "oldest_seq": None, "newest_seq": None,
                            **({"live": live} if capture_live else {})}
                if lim is None:
                    raw_rows = conn.execute(
                        "SELECT seq, event, time, payload FROM records "
                        "WHERE chat = ? AND seq > ? ORDER BY seq ASC",
                        (chat, after_seq),
                    ).fetchall()
                else:
                    raw_rows = conn.execute(
                        "SELECT seq, event, time, payload FROM records "
                        "WHERE chat = ? AND seq > ? ORDER BY seq DESC LIMIT ?",
                        (chat, after_seq, lim + 1),
                    ).fetchall()
                    has_more = len(raw_rows) > lim
                    raw_rows = list(reversed(raw_rows[:lim]))
            else:
                if lim is None:
                    raw_rows = conn.execute(
                        "SELECT seq, event, time, payload FROM records "
                        "WHERE chat = ? ORDER BY seq ASC",
                        (chat,),
                    ).fetchall()
                else:
                    raw_rows = conn.execute(
                        "SELECT seq, event, time, payload FROM records "
                        "WHERE chat = ? ORDER BY seq DESC LIMIT ?",
                        (chat, lim + 1),
                    ).fetchall()
                    has_more = len(raw_rows) > lim
                    raw_rows = list(reversed(raw_rows[:lim]))

            result = []
            for seq, ev, ts, payload in raw_rows:
                rec = _slim_row(int(seq), str(ev), ts, payload, slim=slim)
                if rec is not None:
                    result.append(rec)

            if not include_background:
                result = _strip_silent_background_records(result)

            # Attach checkpoint and msg_reaction rows onto matching user/reply records in this page
            # (including annotations recorded on later pages after a user/reply message).
            users_by_seq = {row["seq"]: row for row in result if row.get("event") == "user"}
            msgs_by_seq = {row["seq"]: row for row in result if row.get("event") in ("user", "reply")}
            if msgs_by_seq:
                min_seq = min(msgs_by_seq)
                ann_rows = conn.execute(
                    "SELECT seq, event, payload FROM records "
                    "WHERE chat = ? AND event IN ('checkpoint', 'msg_reaction') AND seq >= ? "
                    "ORDER BY seq ASC",
                    (chat, min_seq),
                ).fetchall()
                for seq, ev, payload in ann_rows:
                    try:
                        ann = json.loads(payload)
                    except ValueError:
                        continue
                    if not isinstance(ann, dict):
                        continue
                    target = ann.get("target_seq")
                    if ev == "checkpoint" and target in users_by_seq and ann.get("checkpoint"):
                        users_by_seq[target]["checkpoint"] = ann["checkpoint"]
                    elif ev == "msg_reaction" and target in msgs_by_seq and ann.get("reaction"):
                        bucket = msgs_by_seq[target].setdefault("reactions", [])
                        bucket.append({
                            "seq": int(ann.get("seq") or seq),
                            "reaction": ann["reaction"],
                            "sender": ann.get("sender") or "",
                            "from_owner": bool(ann.get("from_owner")),
                            "time": ann.get("time"),
                        })

            oldest_seq = result[0]["seq"] if result else window_oldest_seq
            newest_seq = (
                db_last_seq
                if (not include_background and before_seq is None and db_last_seq > 0)
                else (result[-1]["seq"] if result else None)
            )

            if room_bounds is not None:
                oldest_seq, newest_seq = room_bounds

            # When loading an older page (`before=seq`), carry along any later-page `handoff_status`
            # receipts whose `action_id` was initiated on this page without shifting page cursors.
            if before_seq is not None and result:
                page_handoff_ids = _extract_page_handoff_ids(result)
                if page_handoff_ids:
                    present_seqs = {int(r["seq"]) for r in result if r.get("seq") is not None}
                    later_rows = conn.execute(
                        "SELECT seq, event, time, payload FROM records "
                        "WHERE chat = ? AND event = 'handoff_status' AND seq >= ? "
                        "ORDER BY seq ASC",
                        (chat, before_seq),
                    ).fetchall()
                    for seq, ev, ts, payload in later_rows:
                        if int(seq) in present_seqs:
                            continue
                        rec = _slim_row(int(seq), str(ev), ts, payload, slim=slim)
                        if rec is not None and str(rec.get("action_id") or "") in page_handoff_ids:
                            result.append(rec)
                            present_seqs.add(int(seq))

        return {
            "records": result,
            **({"live": live} if capture_live else {}),
            "has_more": has_more,
            "oldest_seq": oldest_seq,
            "newest_seq": newest_seq,
        }

    def read_handoff_statuses(self, chat, *, after_seq: int = 0, limit: int = 8) -> list[dict]:
        """Return silent `handoff_status` records for `chat` strictly newer than `after_seq`,
        bounded to the latest `limit` rows in ascending `seq` order."""
        self._ensure_migrated(chat)
        after = max(0, int(after_seq or 0))
        lim = max(1, int(limit or 8))
        with self._lock:
            raw_rows = self._db().execute(
                "SELECT seq, event, time, payload FROM records "
                "WHERE chat = ? AND event = 'handoff_status' AND seq > ? "
                "ORDER BY seq DESC LIMIT ?",
                (chat, after, lim),
            ).fetchall()
        rows: list[dict] = []
        for seq, ev, ts, payload in reversed(raw_rows):
            rec = _slim_row(int(seq), str(ev), ts, payload, slim=False)
            if rec is not None:
                rows.append(rec)
        return rows

    def resolved_handoff_action_ids(self, chat) -> set[str]:
        """Return all `action_id`s that already have a `handoff_status` receipt on `chat`."""
        self._ensure_migrated(chat)
        with self._lock:
            raw_rows = self._db().execute(
                "SELECT payload FROM records WHERE chat = ? AND event = 'handoff_status'",
                (chat,),
            ).fetchall()
        resolved: set[str] = set()
        for (payload,) in raw_rows:
            try:
                data = json.loads(payload)
            except ValueError:
                continue
            if isinstance(data, dict):
                aid = str(data.get("action_id") or "").strip()
                if aid:
                    resolved.add(aid)
        return resolved

    def read(self, chat, after=0, limit=500, *, before=None, slim=False, include_background=True) -> list:
        return self.read_page(
            chat,
            after=after,
            before=before,
            limit=limit,
            slim=slim,
            include_background=include_background,
        )["records"]

    def prune(self, chat, before) -> int:
        """Drop the chat's records older than `before` (seconds): how many went. Their
        numbers are not given again, and the chat remembers up to when it was pruned."""
        with self._lock:
            self._ensure_migrated(chat)
            last = self._last(chat)

            def _prune_rows(conn: sqlite3.Connection) -> int:
                cur = conn.execute(
                    "DELETE FROM records WHERE chat = ? AND COALESCE(time, 0) < ?",
                    (chat, float(before)),
                )
                count = int(cur.rowcount or 0)
                if count:
                    conn.execute("DELETE FROM migrated_legacy WHERE chat = ?", (chat,))
                return count

            dropped = self._run_write(_prune_rows)
            if dropped:
                self._migrated_cache.pop(chat, None)
                try:
                    (self.folder(chat) / "events.jsonl").unlink(missing_ok=True)
                except OSError:
                    pass
                self.update(chat, pruned_before=before, seq=max(last, self._seq.get(chat, 0)))
            return dropped

    def expired(self, chat, time) -> bool:
        """Whether the chat's record of that time is gone: the chat is, or it was pruned past it."""
        if not chat or chat not in self.ids(include_internal=True):
            return True
        return float(time or 0) < float(self.meta(chat).get("pruned_before") or 0)

    # Files the owner attached to a message of the chat.

    def attach(self, chat, name, content: bytes, kind="") -> dict:
        """Keep a file for a message of `chat` (its files/ folder): {id, name, mime, size, type, url}."""
        name = Path(str(name or "file")).name[:120] or "file"
        if len(content) > ATTACHMENT_BYTES:
            raise Problem(f"{name} is larger than the {ATTACHMENT_BYTES // (1024 * 1024)} MB an attachment may be",
                          "attach a smaller file, or put it in a folder the agent works in", code="too_large")
        chat_id = self._known(chat)
        identifier = "f" + uuid.uuid4().hex[:10]
        folder = self.folder(chat_id) / "files"
        folder.mkdir(parents=True, exist_ok=True)
        file = f"{identifier}-{name}"
        (folder / file).write_bytes(content)
        raw_kind = str(kind or "").split(";")[0].strip().lower()
        guessed, _ = mimetypes.guess_type(name)
        mime = raw_kind if (raw_kind and raw_kind != "application/octet-stream") else (guessed or raw_kind or "application/octet-stream")
        url = f"/api/app/attachments/{quote(identifier, safe='')}?identity={quote(self.identity.id, safe='')}&chat={quote(chat_id, safe='')}"
        row = {"id": identifier, "name": name, "size": len(content), "mime": mime, "type": mime,
               "url": url, "file": file, "time": time.time()}
        with self._lock:
            rows = read(folder / "index.json", [])
            save(folder / "index.json", [*rows, row])
        return row

    def attachments(self, chat, ids) -> list:
        """The rows of the attachments `ids` of `chat`; a Problem names one that is not there."""
        rows = {row["id"]: row for row in read(self.folder(chat) / "files" / "index.json", [])}
        missing = [identifier for identifier in ids if identifier not in rows]
        if missing:
            raise Problem(f"no attachment {missing[0]} in this chat", "attach the file again", code="no_attachment")
        return [rows[identifier] for identifier in ids]

    def _has_unread_after(self, chat, through: int, meta: dict) -> bool:
        """True iff any unread-worthy record exists after `through` (quiet background wakes/steps never block read)."""
        saved = meta.get("last_unread_seq")
        if isinstance(saved, int) and saved > 0:
            return saved > through
        if self._last(chat) <= through:
            return False
        with self._lock:
            rows = self._db().execute(
                "SELECT event, payload FROM records WHERE chat = ? AND seq > ? ORDER BY seq ASC",
                (chat, int(through)),
            ).fetchall()
        for ev, payload in rows:
            try:
                row = json.loads(payload)
            except ValueError:
                continue
            if isinstance(row, dict) and _counts_as_unread(str(ev or ""), row, quiet=bool(row.get("quiet"))):
                return True
        return False

    def opened(self, chat, through=None) -> None:
        """The owner looked at it: clear unread count and acknowledged failure alert. With
        `through`, the last record shown: an unread-worthy record written after it is not seen yet,
        and the chat stays unread until it is."""
        with self._lock:
            meta = self.meta(chat)
            if not meta.get("unread") and not meta.get("last_error"):
                return
            if through is not None and self._has_unread_after(chat, int(through), meta):
                return
            meta["unread"] = 0
            meta["last_error"] = None
            save(self.folder(chat) / "meta.json", meta)
        self.notify(chat)

    def rewind(self, chat, seq: int) -> dict:
        """Truncate `chat`'s transcript and model context to strictly before record `seq`.
        Returns {chat, rewound_to, text, checkpoint, records} so the UI can put the
        rewound message back in the composer and optionally restore its git checkpoint."""
        target_seq = int(seq)
        with self._lock:
            target_chat = self._known(chat)
            self._ensure_migrated(target_chat)
            conn = self._db()
            folder = self.folder(target_chat)
            hit = conn.execute(
                "SELECT payload FROM records WHERE chat = ? AND seq = ?",
                (target_chat, target_seq),
            ).fetchone()
            if hit is None:
                raise Problem(f"no record #{target_seq} in this chat", "pick an earlier message to rewind to", code="no_record")
            target = json.loads(hit[0])
            checkpoint = target.get("checkpoint")
            if checkpoint is None:
                cp_rows = conn.execute(
                    "SELECT payload FROM records WHERE chat = ? AND event = 'checkpoint' AND seq >= ? ORDER BY seq ASC",
                    (target_chat, target_seq),
                ).fetchall()
                for (cp_payload,) in cp_rows:
                    try:
                        cp = json.loads(cp_payload)
                    except ValueError:
                        continue
                    if cp.get("target_seq") == target_seq and cp.get("checkpoint"):
                        checkpoint = cp["checkpoint"]
                        break
            # A compaction at or after the target: its summary may hold what goes (rewinding to
            # a compaction takes it back too).
            compacted_after = conn.execute(
                "SELECT 1 FROM records WHERE chat = ? AND event = 'compacted' AND seq >= ? LIMIT 1",
                (target_chat, target_seq),
            ).fetchone() is not None
            def _rewind_rows(wconn: sqlite3.Connection) -> None:
                wconn.execute("DELETE FROM records WHERE chat = ? AND seq >= ?", (target_chat, target_seq))
                wconn.execute("DELETE FROM migrated_legacy WHERE chat = ?", (target_chat,))

            self._run_write(_rewind_rows)
            self._migrated_cache.pop(target_chat, None)
            try:
                (folder / "events.jsonl").unlink(missing_ok=True)
            except OSError:
                pass
            kept_raw = conn.execute(
                "SELECT seq, event, time, payload FROM records WHERE chat = ? ORDER BY seq ASC",
                (target_chat,),
            ).fetchall()
            kept_rows = []
            for rseq, rev, rts, rpayload in kept_raw:
                rec = _slim_row(int(rseq), str(rev), rts, rpayload, slim=False)
                if rec is not None:
                    kept_rows.append(rec)
            self._seq[target_chat] = kept_rows[-1]["seq"] if kept_rows else 0
            # The model's own context (the run's checkpoint) is cleared by the rewind; what the
            # next turn carries of the past is rebuilt from the records kept, and a summary of
            # a compaction made at or after the target (it may hold what goes) is not kept.
            state_path = folder / "state.json"
            state = read(state_path, None) if state_path.exists() else None
            if not isinstance(state, dict):
                state = {"schema": 1, "identity": getattr(self.identity, "id", None), "messages": [],
                         "summary": "", "pending": None}
            # A summary with no compaction record left is kept only when the records were pruned
            # (the compaction was before every record kept, so before the target).
            pruned = bool(self.meta(target_chat).get("pruned_before"))
            current = state.get("summary") or ""
            # One an earlier rewind wrote is the transcript's, not a compaction's: not kept.
            earlier = current if pruned and not compacted_after and current and \
                not current.startswith(REWOUND_HEAD) else None
            state["messages"] = []   # the mirror of a run that is gone (its indexes no longer match)
            state["pending"] = None
            state["summary"] = rewound_summary(kept_rows, earlier=earlier)
            save(state_path, state)
            last_updated = float(self.meta(target_chat).get("created") or 0)
            last_preview = ""
            needs_plan = False
            for row in kept_rows:
                ev = str(row.get("event") or "")
                if _counts_as_activity(ev, row, quiet=bool(row.get("quiet"))):
                    t = row.get("time")
                    if isinstance(t, (int, float)):
                        last_updated = float(t)
                snip = _preview_text(ev, row)
                if snip:
                    last_preview = snip
                if ev == "artifact" and row.get("request_approval"):
                    needs_plan = True
                elif ev in ("user", "approval_answer"):
                    needs_plan = False
            self._legacy_updated.pop(target_chat, None)
            self._legacy_preview.pop(target_chat, None)
            self.update(target_chat, unread=0, updated=last_updated, preview=last_preview,
                        last_error=None, needs_plan_approval=needs_plan)
            self.notify(target_chat)
            return {"chat": target_chat, "rewound_to": target_seq, "text": target.get("text") or "",
                    "checkpoint": checkpoint, "records": kept_rows}


def write_meta(path, meta) -> None:
    atomic_write(path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
