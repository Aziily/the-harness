"""Identities and what each keeps. Run evidence and executable learning libraries stay apart.

An identity is a folder, $HARNESS_HOME/agents/<id>/, whose `id` (its folder name) never
changes after creation; the first one is `default`:

    IDENTITY.md     its display name (any language, changed with rename) and avatar
    SOUL.md         personality, tone and limits: read at the start of every turn
    USER.md         what it knows about its owner
    MEMORY.md       the index of memory/, written on every change
    memory/         one Markdown file per memory entry, scoped (private for now)
    library/        its own learning library
    sessions/       its conversations (events.jsonl and state.json each)
    identity.json   machine data only: format, public key, model choice
    settings.toml   its own values of the settings that apply per identity (agent.*), over
                    the global ones in config.toml
    usage/          its spending account (harness.sdk.spending): limits and one ledger a day
    avatar.png      optional

Its private key sits next to the folders, in agents/.keys/<id>.json (readable by the user
only), and never goes into a share. agents/.current names the current identity
(harness agent use). One identity lives in one host at a time: a process that runs it
holds agents/<id>/.life.lock; another process of the same data directory attaches to that
life, one of another data directory is refused until the holder ends (the system releases
the lock of a process that died).

Identities of earlier versions (identity.json schema 1 with instructions, memory.json) are
migrated on first opening; every original file is kept, and identity.json keeps schema 1
and its instructions so an earlier version still opens it."""
import base64
from collections.abc import Mapping
import contextlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import threading
import time
import uuid
import tomllib
from harness.sdk import atomic_read_text, atomic_write, sha256
from harness.sdk import file_lock
from harness.sdk import home, data
from harness_agent.identity import cards
from harness_agent.safety import keys

_log = logging.getLogger(__name__)

_ACCESS_LOCK_GUARD = threading.Lock()
_ACCESS_DIR_LOCKS: dict[str, threading.RLock] = {}
_ACCESS_LOCK_DEPTH = threading.local()


@contextlib.contextmanager
def access_policy_lock(ident):
    """Re-entrant per-identity lock serializing `[access]` policy read-modify-write across
    threads and processes (shared by `/api/agent/access`, `/api/agent/settings`, and migration)."""
    directory = ident.directory if hasattr(ident, "directory") else ident
    resolved = Path(directory).expanduser().resolve()
    key = str(resolved)
    with _ACCESS_LOCK_GUARD:
        rlock = _ACCESS_DIR_LOCKS.get(key)
        if rlock is None:
            rlock = threading.RLock()
            _ACCESS_DIR_LOCKS[key] = rlock
    depths = getattr(_ACCESS_LOCK_DEPTH, "depths", None)
    if depths is None:
        depths = {}
        _ACCESS_LOCK_DEPTH.depths = depths
    with rlock:
        depth = depths.get(key, 0)
        depths[key] = depth + 1
        try:
            if depth == 0:
                resolved.mkdir(parents=True, exist_ok=True)
                with file_lock(resolved / ".access-policy.lock"):
                    yield
            else:
                yield
        finally:
            rem = depths.get(key, 1) - 1
            if rem <= 0:
                depths.pop(key, None)
            else:
                depths[key] = rem


FORMAT = 2
# learning.admission's level that only an identity has: as each environment says.
OWN_ADMISSION = "by_environment"
# Characters of one memory entry, legacy store-size reference, and bounded hot prompt budgets.
ENTRY_CHARS, MEMORY_CHARS = 2000, 64000
HOT_GLOBAL_CHARS, HOT_PROJECT_CHARS = 4000, 4000
HOT_MEMORY_CHARS = HOT_GLOBAL_CHARS + HOT_PROJECT_CHARS
HOT_INDEX_CHARS = 2000
HOT_OVERFLOW_NOTICE_LIMIT = 8
HOT_OVERFLOW_NOTICE_MAX = HOT_OVERFLOW_NOTICE_LIMIT
MEMORY_INDEX_SCHEMA = 1
MEMORY_FTS_SCHEMA = 2
MEMORY_MD_SCOPED_LIMIT = 500
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")
_FTS5_AVAILABLE_CACHE: bool | None = None


def _sqlite_fts5_available() -> bool:
    """Return True iff this Python's stdlib `sqlite3` build supports FTS5."""
    global _FTS5_AVAILABLE_CACHE
    if _FTS5_AVAILABLE_CACHE is not None:
        return _FTS5_AVAILABLE_CACHE
    conn = None
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE _fts5_probe USING fts5(x)")
        _FTS5_AVAILABLE_CACHE = True
    except sqlite3.Error:
        _FTS5_AVAILABLE_CACHE = False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return _FTS5_AVAILABLE_CACHE


def _fts5_query_expr(raw_q: str) -> str | None:
    """Build a safe FTS5 MATCH expression from Latin/numeric tokens with prefix matching."""
    toks = [t for t in re.findall(r"[A-Za-z0-9_]+", str(raw_q or "")) if t]
    if not toks:
        return None
    seen: list[str] = []
    for t in toks:
        tl = t.casefold()
        if tl not in seen:
            seen.append(tl)
        if len(seen) >= 16:
            break
    parts = []
    for t in seen:
        escaped = t.replace('"', '""')
        parts.append(f'"{escaped}"*' if len(t) >= 2 else f'"{escaped}"')
    return " OR ".join(parts) if parts else None


def _cjk_bigrams(text: str) -> list[str]:
    terms: list[str] = []
    for run in _CJK_RE.findall(text):
        if len(run) == 1:
            terms.append(run)
        else:
            terms.extend(run[start:start + 2] for start in range(len(run) - 1))
    return terms


def _cjk_fts_text(text: str) -> str:
    return " ".join(_cjk_bigrams(text))


def _cjk_fts_query_expr(raw_q: str) -> str | None:
    terms = list(dict.fromkeys(_cjk_bigrams(raw_q)))[:32]
    return " OR ".join(f'"{term}"' for term in terms) if terms else None


# Documented bare-key resolution priority within current (chat, place) L4 visibility boundary:
# scoped > project > global (private) > chat.
MEMORY_RESOLUTION_PRIORITY = {"chat": 1, "private": 2, "project": 3, "scoped": 4}
# A memory entry's use is recorded at most once an hour; active/archived usage records are uncapped
# (dead records whose files no longer exist are pruned automatically).
MEMORY_USE_THROTTLE = 3600.0
MEMORY_USE_MAX_ENTRIES = None
MEMORY_SCOPES = ("private", "project", "chat", "scoped")
MEMORY_VISIBILITIES = ("shared", "private")
MEMORY_PROVENANCES = ("owner_verified", "own", "peer")
TEMPLATES = {
    "SOUL.md": "# Soul\n\n<!-- Personality, tone and limits. Read at the start of every turn; edit freely. -->\n",
    "USER.md": "# User\n\n<!-- What it knows about you, its owner. Read at the start of every turn. -->\n",
}


def format_memory_address(
    key: str,
    *,
    scope: str = "private",
    place: str | None = None,
    chat: str | None = None,
) -> str:
    """Format the canonical address for a memory entry:
    `scoped:<key>`, `global:<key>`, `project:<place>:<key>`, or `chat:<chat>:<key>`."""
    norm = _norm_memory_scope(scope)
    clean_key = str(key or "").strip()
    if norm == "scoped":
        return f"scoped:{clean_key}"
    if norm == "project":
        return f"project:{str(place or '').strip()}:{clean_key}"
    if norm == "chat":
        return f"chat:{str(chat or '').strip()}:{clean_key}"
    return f"global:{clean_key}"


def canonical_address_for_row(row: dict) -> str:
    """Canonical address of a parsed memory entry row."""
    return format_memory_address(
        str(row.get("key") or ""),
        scope=str(row.get("scope") or "private"),
        place=row.get("place"),
        chat=row.get("chat"),
    )


def parse_memory_address(ref: str) -> tuple[str | None, str | None, str | None, str]:
    """Parse an optional canonical prefix from a BT `inject.memory` reference.

    Returns `(scope, place, chat, key)` where `scope` is None for bare keys, or one of
    `("scoped", "private", "project", "chat")` for canonical prefixes:
      - `scoped:<key>`
      - `global:<key>` / `private:<key>`
      - `project:<place>:<key>`
      - `chat:<chat>:<key>`
    """
    raw = str(ref or "").strip()
    if not raw or ":" not in raw:
        return None, None, None, raw
    head, rest = raw.split(":", 1)
    head_l = head.strip().lower()
    if head_l == "scoped" and rest.strip():
        return "scoped", None, None, rest.strip()
    if head_l in ("global", "private") and rest.strip():
        return "private", None, None, rest.strip()
    if head_l == "project" and ":" in rest:
        pl, k = rest.split(":", 1)
        if pl.strip() and k.strip():
            return "project", pl.strip(), None, k.strip()
    if head_l == "chat" and ":" in rest:
        ch, k = rest.split(":", 1)
        if ch.strip() and k.strip():
            return "chat", None, ch.strip(), k.strip()
    return None, None, None, raw


def _memory_ref_aliases(
    key: str,
    *,
    scope: str = "private",
    place: str | None = None,
    chat: str | None = None,
) -> set[str]:
    """Return all canonical prefixed strings that address this entry."""
    norm = _norm_memory_scope(scope)
    clean_key = str(key or "").strip()
    if not clean_key:
        return set()
    addr = format_memory_address(clean_key, scope=norm, place=place, chat=chat)
    out = {addr}
    if norm == "private":
        out.add(f"private:{clean_key}")
    return out


def resolve_memory_ref(
    ref: str,
    rows: list[dict],
    *,
    place: str | None = None,
    chat: str | None = None,
) -> dict | None:
    """Resolve a bare key or canonical address against pre-filtered visible `rows`.

    Bare-key priority: `scoped > project > global (private) > chat` (newest updated breaks ties).
    """
    ref_scope, ref_place, ref_chat, ref_key = parse_memory_address(ref)
    if not ref_key:
        return None
    if ref_scope is not None:
        matches = [
            r for r in rows
            if str(r.get("key") or "") == ref_key
            and _norm_memory_scope(r.get("scope", "private")) == ref_scope
            and (ref_scope != "project" or str(r.get("place") or "") == str(ref_place or ""))
            and (ref_scope != "chat" or str(r.get("chat") or "") == str(ref_chat or ""))
        ]
        if not matches:
            return None
        return max(matches, key=lambda r: float(r.get("updated") or 0.0))

    best_row = None
    best_rank = (-1, -1, -1.0)
    for r in rows:
        if str(r.get("key") or "") != ref_key:
            continue
        sc = _norm_memory_scope(r.get("scope", "private"))
        prio = MEMORY_RESOLUTION_PRIORITY.get(sc, 0)
        exact_ctx = 0
        if sc == "project" and place is not None and r.get("place") == place:
            exact_ctx = 1
        elif sc == "chat" and chat is not None and r.get("chat") == chat:
            exact_ctx = 1
        rank = (prio, exact_ctx, float(r.get("updated") or 0.0))
        if rank >= best_rank:
            best_rank = rank
            best_row = r
    return best_row


def _bt_refs_for_entry(
    mount_index: dict[str, list[dict]] | None,
    key: str,
    *,
    scope: str = "private",
    place: str | None = None,
    chat: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """Return `(prefixed_refs, bare_refs)` from `mount_index` referencing this entry."""
    if not isinstance(mount_index, dict) or not key:
        return [], []
    aliases = _memory_ref_aliases(key, scope=scope, place=place, chat=chat)
    prefixed: list[dict] = []
    seen_pref: set[tuple[str, str]] = set()
    for addr in sorted(aliases):
        for item in mount_index.get(addr) or ():
            node = str(item.get("node") or "")
            if not node or (node, addr) in seen_pref:
                continue
            seen_pref.add((node, addr))
            prefixed.append({
                "node": node,
                "enabled": bool(item.get("enabled", True)),
                "address": addr,
            })
    bare: list[dict] = []
    seen_bare: set[str] = set()
    for item in mount_index.get(key) or ():
        node = str(item.get("node") or "")
        if not node or node in seen_bare:
            continue
        seen_bare.add(node)
        bare.append({
            "node": node,
            "enabled": bool(item.get("enabled", True)),
            "address": key,
        })
    return prefixed, bare


def _infer_chat_place(
    chat_id: str,
    chat_places: Mapping[str, str | None] | None,
    known_places: set[str],
) -> str | None:
    if chat_places is not None and chat_id in chat_places:
        val = chat_places[chat_id]
        return str(val).strip() or None if val else None
    if chat_id == "place-commons" or chat_id.startswith("place-commons-room-"):
        return "commons"
    if chat_id.startswith("place-"):
        best_pid = ""
        for pid in known_places:
            if not pid:
                continue
            if chat_id == f"place-{pid}" or chat_id.startswith(f"place-{pid}-"):
                if len(pid) > len(best_pid):
                    best_pid = pid
        if best_pid:
            return best_pid
        return chat_id[len("place-"):].strip() or None
    return None


def compute_hot_view_pressure_detail(
    active_rows: list[dict],
    *,
    chat_places: Mapping[str, str | None] | None = None,
) -> dict:
    """Compute true worst-case single-view hot prompt pressure with view identity breakdown.

    Matches `Identity.memory_context()` budgets faithfully per real runtime view:
      - No-place views (`main` and unattached `chat-*` with `place=None`):
        `global + chat` vs `HOT_GLOBAL_CHARS` (4,000)
      - Place views (any chat bound to a place, including Commons room chats `place-commons-room-*`
        with `place="commons"` and folder/ssh place chats `place-<id>`, as well as place views
        without chat entries): `global + chat + project(place)` vs `HOT_MEMORY_CHARS` (8,000)
    Returns whichever view has the highest occupancy ratio along with `worst_view` metadata
    identifying which chat/place/global pool drives the peak ratio.
    """
    global_hot = 0
    by_chat: dict[str, int] = {}
    by_proj: dict[str, int] = {}
    for r in active_rows:
        sc = str(r.get("scope") or "private")
        if sc == "scoped":
            continue
        text_len = int(r["chars"]) if ("chars" in r and r.get("text") is None) else len(str(r.get("text") or ""))
        cost = len(str(r.get("key") or "")) + text_len + 8
        if sc == "project":
            pid = str(r.get("place") or "")
            by_proj[pid] = by_proj.get(pid, 0) + cost
        elif sc == "chat":
            cid = str(r.get("chat") or "")
            by_chat[cid] = by_chat.get(cid, 0) + cost
        else:
            global_hot += cost

    known_places = {pid for pid in by_proj if pid}
    if chat_places:
        known_places.update(str(p).strip() for p in chat_places.values() if p and str(p).strip())

    candidates: list[dict] = []

    # Candidate 1: baseline no-place view (`main` / global).
    main_chat = int(by_chat.get("main", 0))
    main_used = int(global_hot + main_chat)
    candidates.append({
        "kind": "chat" if main_chat > 0 else "global",
        "chat": "main" if main_chat > 0 else None,
        "place": None,
        "used": main_used,
        "limit": int(HOT_GLOBAL_CHARS),
        "chat_chars": main_chat,
        "project_chars": 0,
        "global_chars": int(global_hot),
    })

    # Candidate 2: each non-main chat view (place-bound chats get 8,000; unattached chats get 4,000).
    for cid, c_chars in by_chat.items():
        if cid == "main":
            continue
        p = _infer_chat_place(cid, chat_places, known_places)
        if p:
            p_chars = int(by_proj.get(p, 0))
            candidates.append({
                "kind": "place",
                "chat": cid or None,
                "place": p,
                "used": int(global_hot + c_chars + p_chars),
                "limit": int(HOT_MEMORY_CHARS),
                "chat_chars": int(c_chars),
                "project_chars": p_chars,
                "global_chars": int(global_hot),
            })
        else:
            candidates.append({
                "kind": "chat",
                "chat": cid or None,
                "place": None,
                "used": int(global_hot + c_chars),
                "limit": int(HOT_GLOBAL_CHARS),
                "chat_chars": int(c_chars),
                "project_chars": 0,
                "global_chars": int(global_hot),
            })

    # Candidate 3: each place view without chat entries.
    for pid, p_chars in by_proj.items():
        candidates.append({
            "kind": "place",
            "chat": None,
            "place": pid or None,
            "used": int(global_hot + p_chars),
            "limit": int(HOT_MEMORY_CHARS),
            "chat_chars": 0,
            "project_chars": int(p_chars),
            "global_chars": int(global_hot),
        })

    best = max(
        candidates,
        key=lambda c: (
            c["used"] / float(max(1, c["limit"])),
            c["used"],
            c["kind"],
            c["chat"] or "",
            c["place"] or "",
        ),
    )
    ratio = round(float(best["used"]) / float(max(1, best["limit"])), 4)
    worst_view = {
        "kind": best["kind"],
        "chat": best["chat"],
        "place": best["place"],
        "used": int(best["used"]),
        "limit": int(best["limit"]),
        "ratio": ratio,
        "chat_chars": int(best["chat_chars"]),
        "project_chars": int(best["project_chars"]),
        "global_chars": int(best["global_chars"]),
    }
    return {
        "hot_chars": int(best["used"]),
        "hot_limit": int(best["limit"]),
        "global_hot_chars": int(global_hot),
        "ratio": ratio,
        "worst_view": worst_view,
    }


def compute_hot_view_pressure(
    active_rows: list[dict],
    *,
    chat_places: Mapping[str, str | None] | None = None,
) -> tuple[int, int, int]:
    """Compute true worst-case single-view hot prompt pressure `(hot_chars, hot_limit, global_hot_chars)`."""
    detail = compute_hot_view_pressure_detail(active_rows, chat_places=chat_places)
    return int(detail["hot_chars"]), int(detail["hot_limit"]), int(detail["global_hot_chars"])


def classify_memory_provenance(
    row: dict,
    mount_index: dict[str, list[dict]] | None = None,
) -> dict:
    """SSOT provenance classifier shared by `life__recall`, `assemble_context`, and the App UI.

    Returns `{why_loaded, mounted_by}` where:
      - `mounted_by`: list of `{node, enabled, when, about}` Behavior Tree `inject.memory` refs
        matching either the bare key or its canonical address.
      - `why_loaded`: one of:
          * `"archived"`
          * `"bt_on_demand"` (scoped entry referenced by at least one enabled BT inject node)
          * `"unmounted_scoped"` (scoped entry with no enabled BT inject node)
          * `"always_hot:global"` / `"always_hot:project"` / `"always_hot:chat"`
    """
    key = str(row.get("key") or "")
    raw_scope = str(row.get("scope") or row.get("mem_scope") or "private").strip().lower()
    norm_scope = "private" if raw_scope in ("global", "") else raw_scope
    aliases = _memory_ref_aliases(key, scope=norm_scope, place=row.get("place"), chat=row.get("chat")) if key else set()
    mounts: list[dict] = []
    seen_nodes: set[tuple[str, str]] = set()
    if isinstance(mount_index, dict) and key:
        for lookup_key in (key, *sorted(aliases)):
            for item in mount_index.get(lookup_key) or ():
                node_name = str(item.get("node") or "")
                addr = str(item.get("address") or lookup_key)
                if (node_name, addr) in seen_nodes:
                    continue
                seen_nodes.add((node_name, addr))
                mounts.append(dict(item))
    if row.get("tier") == "archive" or row.get("archived"):
        return {"why_loaded": "archived", "mounted_by": mounts}
    if norm_scope == "scoped":
        has_enabled = any(bool(m.get("enabled", True)) for m in mounts)
        why = "bt_on_demand" if has_enabled else "unmounted_scoped"
        return {"why_loaded": why, "mounted_by": mounts}
    public_scope = "global" if norm_scope in ("private", "global", "") else norm_scope
    return {"why_loaded": f"always_hot:{public_scope}", "mounted_by": mounts}



# Called with an identity's directory after one of its settings is written in this process, so a
# life that sleeps until its next due instant re-reads its budget and modes at once.
_SETTINGS_LISTENERS: list = []


def add_settings_listener(listener) -> None:
    """Call `listener(identity_directory)` after every `Identity.set_setting` in this process."""
    if listener not in _SETTINGS_LISTENERS:
        _SETTINGS_LISTENERS.append(listener)


def remove_settings_listener(listener) -> None:
    if listener in _SETTINGS_LISTENERS:
        _SETTINGS_LISTENERS.remove(listener)


class IdentityError(ValueError):
    """An identity that cannot be used as asked: missing, several to choose from, alive
    elsewhere."""


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
        raise ValueError("identity/session IDs use 1-64 letters, digits, underscores or hyphens")
    return value


def read(path, default, *, recover=False):
    if not path.exists():
        return default
    try:
        return json.loads(atomic_read_text(path))
    except FileNotFoundError:
        return default
    except ValueError:
        if recover:
            return default
        raise


def save(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n", private=True)


def agents_root(root=None) -> Path:
    return Path(root) if root is not None else home() / "agents"


def identities(root=None) -> list:
    """The ids of the identities here, sorted."""
    base = agents_root(root)
    if not base.is_dir():
        return []
    return sorted(path.name for path in base.iterdir()
                  if path.is_dir() and not path.name.startswith(".") and (path / "identity.json").is_file())


def first(root=None) -> str | None:
    """Make the first identity, `default`, when there is none yet; its id then, else None.
    A new user has one identity from the first start on, in every frontend."""
    if identities(root):
        return None
    return Identity("default", root=root).id


def current(root=None):
    """The current identity (harness agent use), or None when none is chosen or it is gone."""
    path = agents_root(root) / ".current"
    name = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    return name if name in identities(root) else None


def use(name, root=None) -> None:
    if name not in identities(root):
        raise IdentityError(f"no identity {name!r}: the-harness agent new {name}")
    atomic_write(agents_root(root) / ".current", name + "\n")


def resolve(name=None, *, root=None, ask=None, allow_retired=False) -> str:
    """The id a command acts on: `name` (--identity); else the current identity; else the
    only one. With several and none chosen, `ask(ids)` picks one (a terminal) or, without
    it, IdentityError (a script): nothing is guessed. With none at all, `default` is created.
    One that was retired here (it moved to another computer) is refused, saying so, unless
    `allow_retired` is true."""
    chosen = _resolve(name, root=root, ask=ask)
    if not allow_retired:
        check_here(agents_root(root) / chosen)
    return chosen


RETIRED = "retired.json"


def check_here(directory) -> None:
    """IdentityError when the identity in `directory` was retired on this computer
    (harness agent retire): it has moved and lives elsewhere now."""
    gone = read(Path(directory) / RETIRED, None)
    if gone is not None:
        ident = Path(directory).name
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(gone.get("time") or 0))
        raise IdentityError(f"identity {ident} has moved to another computer (retired here {when}); "
                            f"it no longer lives on this one. To re-enable it here, run "
                            f"the-harness agent unretire {ident} (or restore a backup with "
                            f"the-harness agent restore FILE)")


def _resolve(name=None, *, root=None, ask=None) -> str:
    found = identities(root)
    if name:
        identifier(name)
        if name in found:
            return name
        if name == "default" and not found:
            return Identity("default", root=root).id
        raise IdentityError(f"no identity {name!r}" + (f" (there are: {', '.join(found)})" if found else "")
                            + f": the-harness agent new {name}")
    if not found:
        return Identity("default", root=root).id
    chosen = current(root)
    if chosen:
        return chosen
    if len(found) == 1:
        return found[0]
    if ask is None:
        raise IdentityError(f"several identities ({', '.join(found)}) and none chosen: give --identity ID, "
                            "or choose one with the-harness agent use ID")
    picked = ask(found)
    if picked not in found:
        raise IdentityError("no identity chosen")
    return picked


def terminal_choice(found):
    """Ask on a terminal which identity to use (resolve's ask)."""
    import sys
    print("Several identities; which one?", file=sys.stderr)
    for index, name in enumerate(found, 1):
        print(f"  {index}. {name} ({display_name(agents_root() / name)})", file=sys.stderr)
    while True:
        print(f"Choose a number (q cancels; the-harness agent use ID remembers one): ", end="", file=sys.stderr, flush=True)
        try:
            answer = input().strip()
        except EOFError:
            answer = "q"
        if answer.lower() == "q":
            raise IdentityError("no identity chosen")
        if answer.isdigit() and 1 <= int(answer) <= len(found):
            return found[int(answer) - 1]
        if answer in found:
            return answer


def _strip_comments(text):
    return re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()


def display_name(directory: Path) -> str:
    path = Path(directory) / "IDENTITY.md"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            found = re.match(r"\s*[-*]\s*(?:\*\*)?Name:?(?:\*\*)?:?\s*(.+?)\s*$", line, re.I)
            if found:
                return found.group(1)
    return Path(directory).name


def _identity_md(name, avatar=None):
    return ("# Identity\n\n<!-- Your agent's name and look. The id stays the same when the name changes. -->\n\n"
            f"- Name: {name}\n" + (f"- Avatar: {avatar}\n" if avatar else ""))


def _norm_memory_scope(scope) -> str:
    value = str(scope or "private").strip().lower()
    if value == "global":
        return "private"
    if value not in MEMORY_SCOPES:
        raise ValueError("a memory's scope is private (global), project, chat, or scoped")
    return value


def _norm_memory_visibility(visibility=None) -> str:
    if visibility is None or str(visibility).strip() == "":
        return "shared"
    value = str(visibility).strip().lower()
    if value not in MEMORY_VISIBILITIES:
        raise ValueError("a memory's visibility is shared or private")
    return value


class SealedPayloadAccessError(PermissionError):
    """Fail-closed L4 exception when non-private trust attempts to read a sealed payload."""


class _SealedPayloadReadProbe:
    """Thread-safe observer attached to the single `read_sealed_payload` gate for auditing."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.events: list[dict] = []

    def record(self, event: dict) -> None:
        with self._lock:
            self.events.append(dict(event))

    @property
    def count(self) -> int:
        with self._lock:
            return len(self.events)


_SEALED_READ_PROBES_LOCK = threading.RLock()
_SEALED_READ_PROBES: list[_SealedPayloadReadProbe] = []


@contextlib.contextmanager
def sealed_payload_read_probe():
    """Context manager attaching a read probe onto the single `read_sealed_payload` entry point."""
    probe = _SealedPayloadReadProbe()
    with _SEALED_READ_PROBES_LOCK:
        _SEALED_READ_PROBES.append(probe)
    try:
        yield probe
    finally:
        with _SEALED_READ_PROBES_LOCK:
            if probe in _SEALED_READ_PROBES:
                _SEALED_READ_PROBES.remove(probe)


def _entry_has_sealed_payload(entry: dict) -> bool:
    """True when an entry holds an explicit `sealed_payload` or is a private confidential entry."""
    if not isinstance(entry, dict):
        return False
    return bool(
        entry.get("has_sealed_payload")
        or str(entry.get("sealed_payload") or "")
        or entry.get("visibility", "shared") == "private"
    )


def _entry_public_text(entry: dict) -> str | None:
    """Return ONLY the clean-side pre-approved public text (`outline`, or `text` for unsealed
    `visibility='shared'` entries). NEVER reads `sealed_payload` or calls `read_sealed_payload`."""
    if not isinstance(entry, dict):
        return None
    outline = str(entry.get("outline") or "").strip()
    if outline:
        return outline
    if entry.get("visibility", "shared") == "private" or bool(entry.get("has_sealed_payload")):
        return None
    text = str(entry.get("text") or "").strip()
    return text or None


def read_sealed_payload(entry: dict | None, *, trust: str) -> str | None:
    """Single controlled read entry point for `sealed_payload` (Unified Self v4 L4 boundary).

    - Allows reading ONLY when `trust == 'private_owner'`; fails closed with
      `SealedPayloadAccessError` for any other trust level.
    - Notifies active `sealed_payload_read_probe()` observers on every invocation so
      all shared-room read paths can be audited to strictly 0 reads."""
    clean_trust = str(trust or "").strip()
    allowed = clean_trust == "private_owner"
    key = str(entry.get("key") or "") if isinstance(entry, dict) else ""
    with _SEALED_READ_PROBES_LOCK:
        probes = list(_SEALED_READ_PROBES)
    for probe in probes:
        probe.record({"key": key, "trust": clean_trust, "allowed": allowed})
    if not allowed:
        raise SealedPayloadAccessError(f"sealed_payload read denied for trust={clean_trust!r}")
    if not isinstance(entry, dict):
        return None
    explicit = entry.get("sealed_payload")
    if isinstance(explicit, str) and explicit:
        return explicit
    if entry.get("visibility", "shared") == "private":
        raw_text = str(entry.get("text") or "")
        return raw_text or None
    return None


def _memory_target(scope, *, place=None, chat=None) -> str:
    if scope == "project":
        return str(place or "").strip()
    if scope == "chat":
        return str(chat or "").strip()
    return ""


def _memory_file(key, *, scope="private", place=None, chat=None):
    slug = re.sub(r"[^\w-]+", "-", key, flags=re.U).strip("-").lower()[:48] or "entry"
    if scope == "private":
        digest = sha256(key)[:8]
    else:
        digest = sha256(f"{scope}:{_memory_target(scope, place=place, chat=chat)}:{key}")[:8]
    return f"{slug}-{digest}.md"


def _norm_memory_provenance(provenance=None) -> str | None:
    if provenance is None:
        return None
    raw = str(provenance).strip().lower()
    if not raw:
        return None
    if raw not in MEMORY_PROVENANCES:
        raise ValueError(f"memory provenance must be one of {', '.join(MEMORY_PROVENANCES)}")
    return raw


def _entry_text(key, entry):
    scope = entry.get("scope", "private")
    vis = _norm_memory_visibility(entry.get("visibility"))
    head = {"key": key, "scope": scope, "source": entry.get("source"), "updated": entry.get("updated")}
    if str(entry.get("status") or "").strip().lower() == "proposed":
        head["status"] = "proposed"
    raw_prov = str(entry.get("provenance") or "").strip().lower()
    if raw_prov in MEMORY_PROVENANCES:
        head["provenance"] = raw_prov
    if isinstance(entry.get("recorded_at"), (int, float)):
        head["recorded_at"] = float(entry["recorded_at"])
    source_place = str(entry.get("source_place") or "").strip()
    if source_place:
        head["source_place"] = source_place
    source_message_id = str(entry.get("source_message_id") or "").strip()
    if source_message_id:
        head["source_message_id"] = source_message_id
    approved_by = str(entry.get("approved_by") or "").strip()
    if approved_by:
        head["approved_by"] = approved_by
    if isinstance(entry.get("approved_at"), (int, float)):
        head["approved_at"] = float(entry["approved_at"])
    if vis == "private":
        head["visibility"] = "private"
    outline = str(entry.get("outline") or "").strip()
    if outline:
        head["outline"] = outline
    sealed_payload = entry.get("sealed_payload")
    if isinstance(sealed_payload, str) and sealed_payload:
        head["sealed_payload"] = sealed_payload
    if scope == "project" and entry.get("place"):
        head["place"] = entry["place"]
    if scope == "chat" and entry.get("chat"):
        head["chat"] = entry["chat"]
    if entry.get("archived_at") is not None:
        head["archived_at"] = entry["archived_at"]
    if entry.get("archive_reason"):
        head["archive_reason"] = entry["archive_reason"]
    return "---\n" + "".join(f"{name}: {json.dumps(value, ensure_ascii=False)}\n" for name, value in head.items()) \
        + "---\n" + str(entry.get("text") or "").rstrip("\n") + "\n"


def _parse_entry(text):
    if not text.startswith("---\n"):
        return None
    head, _, rest = text[4:].partition("\n---\n")
    entry = {}
    for line in head.splitlines():
        name, _, value = line.partition(":")
        if not name.strip():
            continue
        try:
            entry[name.strip()] = json.loads(value.strip())
        except ValueError:
            entry[name.strip()] = value.strip()
    if not isinstance(entry.get("key"), str):
        return None
    raw_scope = entry.get("scope", "private")
    entry["scope"] = "private" if raw_scope == "global" else (raw_scope if raw_scope in MEMORY_SCOPES else "private")
    raw_vis = str(entry.get("visibility") or "shared").strip().lower()
    entry["visibility"] = raw_vis if raw_vis in MEMORY_VISIBILITIES else "shared"
    raw_status = str(entry.get("status") or "").strip().lower()
    if raw_status == "proposed":
        entry["status"] = "proposed"
    else:
        entry.pop("status", None)
    raw_prov = str(entry.get("provenance") or "").strip().lower()
    if raw_prov in MEMORY_PROVENANCES:
        entry["provenance"] = raw_prov
    else:
        entry.pop("provenance", None)
    raw_rec_at = entry.get("recorded_at")
    if isinstance(raw_rec_at, (int, float)) and not isinstance(raw_rec_at, bool):
        entry["recorded_at"] = float(raw_rec_at)
    else:
        entry.pop("recorded_at", None)
    for str_field in ("source_place", "source_message_id", "approved_by"):
        raw_val = entry.get(str_field)
        if isinstance(raw_val, str) and raw_val.strip():
            entry[str_field] = raw_val.strip()
        else:
            entry.pop(str_field, None)
    raw_app_at = entry.get("approved_at")
    if isinstance(raw_app_at, (int, float)) and not isinstance(raw_app_at, bool):
        entry["approved_at"] = float(raw_app_at)
    else:
        entry.pop("approved_at", None)
    raw_outline = entry.get("outline")
    if isinstance(raw_outline, str) and raw_outline.strip():
        entry["outline"] = raw_outline.strip()
    else:
        entry.pop("outline", None)
    raw_sealed = entry.get("sealed_payload")
    if isinstance(raw_sealed, str) and raw_sealed:
        entry["sealed_payload"] = raw_sealed
    else:
        entry.pop("sealed_payload", None)
    entry["has_sealed_payload"] = bool(entry.get("sealed_payload") or entry["visibility"] == "private")
    entry["text"] = rest.rstrip("\n")
    return entry


class AuthorityRefusalError(ValueError):
    """Raised when an L4 authority, trust-boundary, or policy check refuses a host-tool call.

    Subclasses `ValueError` for backwards compatibility with callers/tests catching `ValueError`,
    while carrying `refused = True` so trace/UI layers record `end='refused'` instead of `end='failed'`.
    """

    refused = True
    error_kind = "refused"


class MemoryFullError(ValueError):
    """The active memory store is at `MEMORY_CHARS`. The session that hit it appends a table of the
    entries it may see (size, days since written, days since used), so the writer can choose what
    to merge or forget at the moment the write fails.

    The limit is not the hot prompt budget (`HOT_GLOBAL_CHARS`): it is the JSON length of the text
    of every active entry of the identity, in every scope and chat, scoped notes included, with
    the new text. A shared room sees only some of those entries, so it can be refused while the
    entries it sees are far below any limit."""

    def __init__(self, message: str, *, used: int | None = None, limit: int | None = None):
        super().__init__(message)
        self.used, self.limit = used, limit

    @classmethod
    def store_full(cls, projected: dict) -> "MemoryFullError":
        used = len(json.dumps(projected, ensure_ascii=False))
        return cls("memory capacity reached; consolidate or forget an entry", used=used, limit=MEMORY_CHARS)


def memory_full_table(rows, usage: dict | None, now: float | None = None, *, limit: int = 20) -> str:
    """One line per entry, in two groups. Entries loaded on demand (scoped notes a Behavior
    Tree branch or a recall brings in) come first, least recently used first (no recorded use
    before any recorded use), then larger first. Entries always in the prompt (global, project,
    chat) follow, larger first: they are never "used" by loading, only by an explicit recall,
    so a missing use says nothing about them; their size and whether they still belong in every
    prompt do. Only numbers: an old entry is often a standing rule, not a stale one."""
    now = float(now if now is not None else time.time())
    lines = [(memory_use_view(r, usage, now), r) for r in rows]

    def _size(r):
        return len(str(r.get("text") or ""))

    def _order(item):
        v, r = item
        idle = v.get("idle_days")
        return (0 if idle is None else 1, -(idle or 0.0), -_size(r))

    on_demand = sorted((x for x in lines if x[0].get("loaded") != "always_hot"), key=_order)
    always = sorted((x for x in lines if x[0].get("loaded") == "always_hot"),
                    key=lambda x: (-_size(x[1]), _order(x)))
    total = sum(_size(r) for _, r in lines)
    out = [f"entries visible here: {len(lines)}, {total} chars of text"]

    def _line(v, r, *, hot):
        raw_scope = str(r.get("scope") or "private")
        scope = "global" if raw_scope == "private" else raw_scope
        idle = v.get("idle_days")
        if idle is not None:
            used = f"last {'recalled' if hot else 'used'} {idle}d ago, {v.get('uses', 0)}x"
        elif hot:
            used = "always in context"
        else:
            window = v.get("unused_since_days")
            used = "no use recorded" + (f" in {window}d of records" if window is not None else "")
        age = f"written {v['age_days']}d ago" if "age_days" in v else "written ?"
        return f"- {r.get('key')} [{scope}] {_size(r)} chars, {age}, {used}"

    shown = 0
    for title, group, hot in (("loaded on demand, least recently used first:", on_demand, False),
                              ("always in context, largest first:", always, True)):
        if not group or shown >= limit:
            continue
        out.append(title)
        for v, r in group[:max(0, limit - shown)]:
            out.append(_line(v, r, hot=hot))
            shown += 1
    if len(lines) > shown:
        out.append(f"... and {len(lines) - shown} more")
    return "\n".join(out)


def memory_use_view(row: dict, usage: dict | None, now: float | None = None) -> dict:
    """What a reviewer needs to decide whether an entry is stale: days since it was last
    written (`age_days`), days since it was last used (`idle_days`, None when no use was
    recorded since `usage['since']`) and how many hours it was used in (`uses`). A row that
    names its scope also gets `loaded`: `always_hot` for entries in every prompt (their uses
    count explicit recalls only, never the automatic load), `on_demand` for scoped notes."""
    now = float(now if now is not None else time.time())
    out: dict = {}
    if row.get("scope") is not None:
        why = classify_memory_provenance(row)["why_loaded"]
        out["loaded"] = "always_hot" if why.startswith("always_hot") else "on_demand"
    updated = row.get("updated")
    if isinstance(updated, (int, float)):
        out["age_days"] = round(max(0.0, now - float(updated)) / 86400.0, 1)
    rec = ((usage or {}).get("entries") or {}).get(str(row.get("file") or "")) or {}
    last = rec.get("last_used")
    if isinstance(last, (int, float)):
        out["idle_days"] = round(max(0.0, now - float(last)) / 86400.0, 1)
        out["uses"] = int(rec.get("uses") or 0)
    else:
        out["idle_days"] = None
        out["uses"] = 0
        since = (usage or {}).get("since")
        out["unused_since_days"] = (
            round(max(0.0, now - float(since)) / 86400.0, 1) if isinstance(since, (int, float)) else None
        )
    return out


def least_recently_used_first(rows: list[dict]) -> list[dict]:
    """Order review rows that carry `idle_days`/`chars`/`key` the way `memory_full_table` lists
    on-demand entries: no recorded use first, then longest idle, then larger, then by key so the
    order is stable between runs."""
    def _key(r):
        idle = r.get("idle_days")
        return (0 if idle is None else 1, -(idle or 0.0), -int(r.get("chars") or 0), str(r.get("key") or ""))

    return sorted(rows, key=_key)


def _preview_line(text, limit=240) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    cut = flat[:limit].rsplit(" ", 1)[0]
    floor = max(24, limit // 2)
    return (cut if len(cut) >= floor else flat[:limit]).rstrip(" ,;:-(") + "…"


def _memory_tokens(text) -> set[str]:
    low = str(text or "").casefold()
    tokens = set(re.findall(r"[a-z0-9][a-z0-9_.-]*", low))
    for run in re.findall(r"[\u4e00-\u9fff]+", low):
        tokens.update(run)
        for i in range(len(run) - 1):
            tokens.add(run[i:i + 2])
    return tokens


def _query_tokens(text) -> set[str]:
    """What a search looks for: single Chinese characters only where the query has no longer run,
    since 发 alone is in almost every text and says nothing about 发票."""
    tokens = _memory_tokens(text)
    words = {t for t in tokens if len(t) > 1 or not "\u4e00" <= t <= "\u9fff"}
    return words or tokens


def _scan_dir_signature(folder: Path) -> tuple[int, float]:
    """Lightweight `os.scandir` signature `(md_file_count, max_mtime)` with zero `.md` file reads."""
    if not folder.is_dir():
        return 0, 0.0
    count = 0
    max_mtime = 0.0
    try:
        with os.scandir(folder) as it:
            for de in it:
                name = de.name
                if not name.endswith(".md") or name.startswith("."):
                    continue
                try:
                    st = de.stat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                count += 1
                if st.st_mtime > max_mtime:
                    max_mtime = float(st.st_mtime)
    except OSError:
        return 0, 0.0
    return count, max_mtime


def _index_meta_from_row(row: dict, *, mtime: float = 0.0, archived: bool = False) -> dict:
    """Build one `.index.json` metadata record keyed by `file` (never stores `sealed_payload`)."""
    norm_scope = _norm_memory_scope(row.get("scope", "private"))
    vis = _norm_memory_visibility(row.get("visibility"))
    has_sealed = bool(
        row.get("has_sealed_payload")
        or str(row.get("sealed_payload") or "")
        or vis == "private"
    )
    outline = str(row.get("outline") or "").strip() or None
    text_val = str(row.get("text") or "")
    key = str(row.get("key") or "")
    place = str(row.get("place") or "").strip() or None if norm_scope == "project" else None
    chat = str(row.get("chat") or "").strip() or None if norm_scope == "chat" else None
    rec_at = row.get("recorded_at")
    rec_at_val = float(rec_at) if isinstance(rec_at, (int, float)) and not isinstance(rec_at, bool) else None
    preview_src = (outline or "") if has_sealed else (outline or text_val)
    return {
        "file": str(row.get("file") or ""),
        "key": key,
        "scope": norm_scope,
        "place": place,
        "chat": chat,
        "visibility": vis,
        "has_sealed_payload": has_sealed,
        "outline": outline,
        "updated": float(row.get("updated") or 0.0),
        "recorded_at": rec_at_val,
        "provenance": str(row.get("provenance") or "").strip() or None,
        "source_place": str(row.get("source_place") or "").strip() or None,
        "chars": len(text_val),
        "json_text_chars": len(json.dumps(text_val, ensure_ascii=False)),
        "has_public_text": bool(outline or (not has_sealed and bool(text_val.strip()))),
        "preview": _preview_line(preview_src, 240),
        "tier": "archive" if archived else "core",
        "address": format_memory_address(key, scope=norm_scope, place=place, chat=chat),
        "mtime": float(mtime or 0.0),
    }


def _validate_index_payload(raw) -> bool:
    if not isinstance(raw, dict):
        return False
    if raw.get("schema") != MEMORY_INDEX_SCHEMA:
        return False
    if not isinstance(raw.get("entries"), dict):
        return False
    if not isinstance(raw.get("archived", {}), dict):
        return False
    for num_key in ("dir_file_count", "dir_max_mtime", "archive_file_count", "archive_max_mtime"):
        val = raw.get(num_key)
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            return False
    return True


def _decorate_memory_index(raw: dict) -> dict:
    """Attach deterministic secondary lookup maps (`by_addr`, `by_key`, `archived_by_addr`,
    `archived_by_key`) computed strictly from `entries` and `archived` (keyed by filename)."""
    entries: dict[str, dict] = {}
    archived: dict[str, dict] = {}
    by_addr: dict[str, str] = {}
    by_key: dict[str, list[str]] = {}
    archived_by_addr: dict[str, str] = {}
    archived_by_key: dict[str, list[str]] = {}

    def _populate(src: dict, dst: dict[str, dict], addr_map: dict[str, str], key_map: dict[str, list[str]], tier: str) -> None:
        for fname in sorted(src):
            meta = src[fname]
            if not isinstance(meta, dict):
                continue
            k = str(meta.get("key") or "")
            if not k:
                continue
            norm_sc = _norm_memory_scope(meta.get("scope", "private"))
            addr = str(meta.get("address") or format_memory_address(k, scope=norm_sc, place=meta.get("place"), chat=meta.get("chat")))
            rec = {**meta, "file": fname, "scope": norm_sc, "tier": tier, "address": addr}
            dst[fname] = rec
            key_map.setdefault(k, []).append(fname)
            prev_fn = addr_map.get(addr)
            if prev_fn is None or float(rec.get("updated") or 0.0) >= float(dst[prev_fn].get("updated") or 0.0):
                addr_map[addr] = fname

    _populate(raw.get("entries") or {}, entries, by_addr, by_key, "core")
    _populate(raw.get("archived") or {}, archived, archived_by_addr, archived_by_key, "archive")
    return {
        "schema": MEMORY_INDEX_SCHEMA,
        "dir_file_count": int(raw.get("dir_file_count") or 0),
        "dir_max_mtime": float(raw.get("dir_max_mtime") or 0.0),
        "archive_file_count": int(raw.get("archive_file_count") or 0),
        "archive_max_mtime": float(raw.get("archive_max_mtime") or 0.0),
        "dir_unindexed_count": int(raw.get("dir_unindexed_count") or 0),
        "archive_unindexed_count": int(raw.get("archive_unindexed_count") or 0),
        "built_at": float(raw.get("built_at") or 0.0),
        "entries": entries,
        "archived": archived,
        "by_addr": by_addr,
        "by_key": by_key,
        "archived_by_addr": archived_by_addr,
        "archived_by_key": archived_by_key,
    }


def _entry_visible(
    entry,
    *,
    chat=None,
    place=None,
    private=True,
    allow_cross_project=False,
    allow_cross_chat=False,
) -> bool:
    if not private:
        if "text" in entry:
            if _entry_public_text(entry) is None:
                return False
        else:
            outline = str(entry.get("outline") or "").strip()
            if not outline:
                if entry.get("visibility", "shared") == "private" or bool(entry.get("has_sealed_payload")):
                    return False
                if not bool(entry.get("has_public_text", int(entry.get("chars") or 0) > 0)):
                    return False
    if chat is None and place is None:
        return True
    scope = entry.get("scope", "private")
    if scope == "private":
        return True
    if scope == "scoped":
        return True
    if scope == "project":
        if allow_cross_project:
            return True
        return place is not None and entry.get("place") == place
    if scope == "chat":
        if allow_cross_chat and private:
            return True
        return chat is not None and entry.get("chat") == chat
    return False


class Identity:
    """One identity's folder (created on first opening unless `create` is false; migrated
    from an earlier version's layout)."""

    def __init__(self, name="default", *, root=None, create=True):
        self.id = identifier(name)
        self.root = agents_root(root)
        self.directory = self.root / self.id
        if not (self.directory / "identity.json").is_file() and not create:
            raise IdentityError(f"no identity {self.id!r}: the-harness agent new {self.id}")
        self.directory.mkdir(parents=True, exist_ok=True)
        with file_lock(self.directory / ".identity.lock"):
            path = self.directory / "identity.json"
            if not path.exists():
                self._create(root)
            self.config = read(path, {})
            if self.config.get("schema") != 1 or self.config.get("id") != self.id:
                raise ValueError("identity schema or ID mismatch")
            if self.config.get("format") != FORMAT:
                self._migrate(root)
                self.config = read(path, {})
            if self.id == "default" and root is None and "earlier_chats" not in self.config:
                self._earlier_chats()
                self.config = read(path, {})
        self.library = self.directory / "library"
        self.library.mkdir(exist_ok=True)
        self._ws_usage_cache: tuple[str, float, int] | None = None
        self._memory_index_lock = threading.RLock()
        self._memory_index_validated = False
        self._memory_index_cache: dict | None = None
        self._memory_index_sig: tuple[int, int, int] | None = None

    # Creation and migration.

    def _legacy_personal(self, root):
        legacy = data() / "config.toml"
        if self.id != "default" or root is not None or not legacy.exists():
            return {}
        return tomllib.loads(legacy.read_text(encoding="utf-8")).get("personal", {}) or {}

    def _create(self, root):
        personal = self._legacy_personal(root)
        about = str(personal.get("about") or "").strip()
        instructions = str(personal.get("instructions") or "").strip()
        # schema 1 stays so that an earlier version opens it; format says what this one reads.
        save(self.directory / "identity.json", {"schema": 1, "id": self.id, "created": time.time()})
        self._write_new_files(soul=instructions, user=about)

    def _write_new_files(self, *, soul="", user="", name=None):
        for file, text in (("SOUL.md", soul), ("USER.md", user)):
            path = self.directory / file
            if not path.exists():
                atomic_write(path, TEMPLATES[file] + (f"\n{text.strip()}\n" if text.strip() else ""))
        if not (self.directory / "IDENTITY.md").exists():
            atomic_write(self.directory / "IDENTITY.md", _identity_md(name or self.id))
        (self.directory / "memory").mkdir(exist_ok=True)
        (self.directory / "sessions").mkdir(exist_ok=True)
        (self.directory / "workspace").mkdir(exist_ok=True)
        key = self.root / ".keys" / f"{self.id}.json"
        if key.exists():
            public = base64.b64decode(read(key, {})["public_key"])
        else:
            seed, public = keys.generate()
            key.parent.mkdir(parents=True, exist_ok=True)
            save(key, {"type": "ed25519", "id": self.id, "seed": base64.b64encode(seed).decode(),
                       "public_key": base64.b64encode(public).decode()})
        config = read(self.directory / "identity.json", {})
        config.update({"format": FORMAT, "public_key": base64.b64encode(public).decode(),
                       "model": config.get("model")})
        save(self.directory / "identity.json", config)
        if not (self.directory / "MEMORY.md").exists():
            self._index(self._entries())

    def _migrate(self, root):
        """An earlier version's identity: instructions into SOUL.md, memory.json into
        memory/ (private), the personal settings not yet imported into USER.md and SOUL.md.
        Nothing is removed: identity.json keeps schema 1 and instructions (and its bytes as
        they were stay in identity.v1.json), memory.json and sessions/ stay as they were."""
        if not (self.directory / "identity.v1.json").exists():
            shutil.copyfile(self.directory / "identity.json", self.directory / "identity.v1.json")
        config = read(self.directory / "identity.json", {})
        instructions = str(config.get("instructions") or "").strip()
        personal = self._legacy_personal(root)
        user = "\n\n".join(text for text in (str(personal.get("about") or "").strip(),)
                           if text and text not in instructions)
        extra = str(personal.get("instructions") or "").strip()
        soul = "\n\n".join(text for text in (instructions, extra if extra and extra not in instructions else "")
                           if text)
        old = read(self.directory / "memory.json", None)
        if old and old.get("entries") and not any((self.directory / "memory").glob("*.md")):
            (self.directory / "memory").mkdir(exist_ok=True)
            for key, entry in old["entries"].items():
                atomic_write(self.directory / "memory" / _memory_file(key),
                             _entry_text(key, {**entry, "scope": "private"}))
            save(self.directory / "memory" / ".state.json", {"revision": int(old.get("revision") or 0)})
        self._write_new_files(soul=soul, user=user)
        config = read(self.directory / "identity.json", {})
        config["migrated"] = {"from": "schema 1", "time": time.time(),
                              "kept": [name for name in ("identity.v1.json", "memory.json", "sessions")
                                       if (self.directory / name).exists()]}
        save(self.directory / "identity.json", config)

    def _earlier_chats(self) -> None:
        """The conversations of the core terminal chat and the app from before identities
        (the session host's index, DATA/host/sessions.jsonl; those that name no identity) are
        listed under the default identity as earlier chats: read only, continued as a new
        chat. Each gets sessions/core-<id>/ with what was said (the user's messages and the
        answers of its record) and where the original is; the originals stay as they were."""
        count = 0
        try:
            from harness.sdk import index_file, sessions

            rows = sessions.history(index_file())
        except Exception:  # no host index, or one this version cannot read: nothing to list
            rows = []
        for row in rows:
            directory = Path(row.get("directory") or "")
            if row.get("frontend") not in ("terminal", "app", "ui") or not (directory / "events.jsonl").is_file():
                continue
            meta = read(directory / "meta.json", {}) if (directory / "meta.json").is_file() else {}
            if not isinstance(meta, dict) or meta.get("identity"):
                continue
            try:
                folder = self.directory / "sessions" / identifier(f"core-{row['id']}")
            except ValueError:
                continue
            if folder.exists():
                continue
            records = []
            for line in (directory / "events.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                kind = {"user_message": "user", "agent_message": "reply", "finish": "reply"}.get(record.get("event"))
                if kind and str(record.get("text") or "").strip():
                    records.append({"seq": len(records) + 1, "event": kind, "time": record.get("time"),
                                    "text": record["text"]})
            folder.mkdir(parents=True)
            save(folder / "meta.json", {"kind": "earlier", "title": row.get("title") or f"core-{row['id']}",
                                        "created": row.get("created") or time.time(), "unread": 0, "waiting": None,
                                        "read_only": True, "from": {"frontend": row.get("frontend"),
                                                                    "session": row["id"], "record": str(directory)}})
            if records:
                from harness_agent.places.chats import Chats

                chats = Chats(self)
                try:
                    chats.import_records(folder.name, records)
                finally:
                    chats.close()
            count += 1
        config = read(self.directory / "identity.json", {})
        config["earlier_chats"] = {"time": time.time(), "listed": count}
        save(self.directory / "identity.json", config)

    # Who it is.

    @property
    def name(self) -> str:
        return display_name(self.directory)

    def rename(self, name) -> None:
        """Change the display name only; the id stays."""
        name = str(name or "").strip()
        if not name or "\n" in name or len(name) > 200:
            raise ValueError("a display name is one line of 1-200 characters")
        path = self.directory / "IDENTITY.md"
        text = path.read_text(encoding="utf-8") if path.exists() else _identity_md(self.id)
        replaced, count = re.subn(r"(?mi)^(\s*[-*]\s*(?:\*\*)?Name:?(?:\*\*)?:?\s*).*$",
                                  lambda found: found.group(1) + name, text, count=1)
        atomic_write(path, replaced if count else text.rstrip("\n") + f"\n- Name: {name}\n")

    @property
    def public_key(self) -> bytes:
        return base64.b64decode(self.config["public_key"])

    @property
    def fingerprint(self) -> str:
        return keys.fingerprint(self.public_key)

    def sign(self, message: bytes) -> bytes:
        stored = read(self.root / ".keys" / f"{self.id}.json", None)
        if stored is None:
            raise IdentityError(f"the private key of {self.id} is not on this computer")
        return keys.sign(base64.b64decode(stored["seed"]), message)

    def persona(self) -> str:
        """What the model is told about who it is: its name, SOUL.md and USER.md."""
        soul = _strip_comments((self.directory / "SOUL.md").read_text(encoding="utf-8")) \
            if (self.directory / "SOUL.md").exists() else ""
        user = _strip_comments((self.directory / "USER.md").read_text(encoding="utf-8")) \
            if (self.directory / "USER.md").exists() else ""
        soul = re.sub(r"^# Soul\s*", "", soul).strip()
        user = re.sub(r"^# User\s*", "", user).strip()
        parts = [f"Your name is {self.name} (identity id {self.id})."]
        if soul:
            parts.append("Your persona:\n" + soul)
        if user:
            parts.append("About your owner:\n" + user)
        return "\n\n".join(parts)

    @property
    def avatar_preset(self) -> str:
        from harness_agent.identity.presets import default_avatar_for_id, normalize_avatar_preset

        stored = normalize_avatar_preset(self.config.get("avatar_preset"))
        return stored or default_avatar_for_id(self.id)

    def set_avatar_preset(self, preset: str, *, clear_custom: bool = False) -> str:
        from harness_agent.identity.presets import normalize_avatar_preset

        chosen = normalize_avatar_preset(preset)
        if not chosen:
            raise IdentityError(f"unknown avatar preset or hex color {preset!r}")
        self.config["avatar_preset"] = chosen
        save(self.directory / "identity.json", self.config)
        if clear_custom:
            self.clear_avatar()
        return chosen

    def save_avatar_png(self, png_bytes: bytes) -> Path:
        """Persist a validated PNG avatar at `agents/<id>/avatar.png` (<= 2 MB)."""
        if not isinstance(png_bytes, (bytes, bytearray)) or len(png_bytes) < 24:
            raise IdentityError("avatar image must be a valid PNG")
        if len(png_bytes) > 2 * 1024 * 1024:
            raise IdentityError("avatar image exceeds 2 MB limit")
        if not bytes(png_bytes).startswith(b"\x89PNG\r\n\x1a\n"):
            raise IdentityError("avatar image must be a PNG file")
        target = self.directory / "avatar.png"
        atomic_write(target, bytes(png_bytes))
        return target

    def clear_avatar(self) -> None:
        (self.directory / "avatar.png").unlink(missing_ok=True)

    def avatar_info(self) -> dict:
        avatar_path = self.directory / "avatar.png"
        has_custom = avatar_path.is_file()
        mtime = 0.0
        if has_custom:
            try:
                mtime = round(avatar_path.stat().st_mtime, 3)
            except OSError:
                has_custom = False
        return {
            "avatar_preset": self.avatar_preset,
            "has_avatar": has_custom,
            "avatar_mtime": mtime,
        }

    def apply_card(self, path) -> dict:
        """A character card's name into IDENTITY.md, its persona into SOUL.md, a PNG card
        as the avatar."""
        card = cards.read(path)
        avatar = None
        if card["avatar"] is not None:
            shutil.copyfile(card["avatar"], self.directory / "avatar.png")
            avatar = "avatar.png"
        atomic_write(self.directory / "IDENTITY.md", _identity_md(card["name"], avatar))
        text = cards.soul(card)
        if text:
            atomic_write(self.directory / "SOUL.md", TEMPLATES["SOUL.md"] + "\n" + text + "\n")
        return card

    # Memory: memory/<entry>.md (active), memory/archive/<entry>.md (cold), MEMORY.md its index.

    def _all_entries(self, *, archived=False, errors: list[dict] | None = None) -> list[dict]:
        found = []
        folder = self.directory / "memory" / "archive" if archived else self.directory / "memory"
        for path in sorted(folder.glob("*.md")) if folder.is_dir() else ():
            try:
                raw_text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                if errors is not None:
                    errors.append({"file": path.name, "error": f"{type(exc).__name__}: {exc}"})
                continue
            entry = _parse_entry(raw_text)
            if entry is None:
                if errors is not None:
                    errors.append({"file": path.name, "error": "corrupt_entry_format"})
                continue
            if entry.get("status") != "proposed":
                found.append({**entry, "file": path.name, "tier": "archive" if archived else "core"})
        return found

    def _current_mount_index(self, mount_index: dict[str, list[dict]] | None = None) -> dict[str, list[dict]]:
        """Return `{memory_ref: [{node, enabled, address}, ...]}` from an explicit index,
        attached live tree provider, or a lightweight read-only scan of `tree/nodes/*.json`."""
        if isinstance(mount_index, dict):
            return mount_index
        provider = getattr(self, "_mount_index_provider", None)
        if callable(provider):
            try:
                idx = provider()
                if isinstance(idx, dict):
                    return idx
            except Exception:
                pass
        nodes_dir = self.directory / "tree" / "nodes"
        if not nodes_dir.is_dir():
            return {}
        out: dict[str, list[dict]] = {}
        for path in sorted(nodes_dir.glob("*.json")):
            try:
                node = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(node, dict):
                continue
            do = node.get("do")
            if not isinstance(do, dict):
                continue
            inj = do.get("inject")
            if not isinstance(inj, dict):
                continue
            mem_keys = inj.get("memory")
            if not isinstance(mem_keys, list) or not mem_keys:
                continue
            nname = str(node.get("name") or path.stem)
            enabled = bool(node.get("enabled", True))
            for raw_k in mem_keys:
                k = str(raw_k or "").strip()
                if not k:
                    continue
                bucket = out.setdefault(k, [])
                if not any(item.get("node") == nname for item in bucket):
                    bucket.append({"node": nname, "enabled": enabled, "address": k})
        return out

    def _all_proposed_entries(self) -> list[dict]:
        found = []
        folder = self.directory / "memory" / "proposed"
        for path in sorted(folder.glob("*.md")) if folder.is_dir() else ():
            try:
                entry = _parse_entry(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if entry is not None:
                found.append({**entry, "status": "proposed", "file": path.name, "tier": "proposed"})
        return found

    def _entries(self) -> dict:
        found = {}
        for row in self._all_entries(archived=False):
            key = row["key"]
            found[key] = {k: v for k, v in row.items() if k not in ("key", "tier")}
        return found

    def _memory_index_path(self) -> Path:
        return self.directory / "memory" / ".index.json"

    def _read_single_entry(self, filename: str, *, archived: bool = False) -> tuple[dict | None, str | None]:
        """Read and parse ONE memory `.md` file directly without scanning any directory."""
        folder = self.directory / "memory" / "archive" if archived else self.directory / "memory"
        path = folder / filename
        try:
            raw_text = path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return None, "missing"
        except OSError as exc:
            return None, f"{type(exc).__name__}: {exc}"
        entry = _parse_entry(raw_text)
        if entry is None:
            return None, "corrupt_entry_format"
        if entry.get("status") == "proposed":
            return None, None
        return {**entry, "file": filename, "tier": "archive" if archived else "core"}, None

    def _save_memory_index_unlocked(self, payload: dict) -> dict:
        """Persist `memory/.index.json` atomically (caller MUST hold `.memory.lock`)."""
        entries = payload.get("entries") if isinstance(payload.get("entries"), dict) else {}
        archived = payload.get("archived") if isinstance(payload.get("archived"), dict) else {}
        dir_unindexed = int(payload.get("dir_unindexed_count") or 0)
        arch_unindexed = int(payload.get("archive_unindexed_count") or 0)
        dir_max_mtime = max(
            (float(m.get("mtime") or 0.0) for m in entries.values() if isinstance(m, dict)),
            default=0.0,
        )
        if dir_unindexed > 0:
            dir_max_mtime = max(dir_max_mtime, float(payload.get("dir_max_mtime") or 0.0))
        arch_max_mtime = max(
            (float(m.get("mtime") or 0.0) for m in archived.values() if isinstance(m, dict)),
            default=0.0,
        )
        if arch_unindexed > 0:
            arch_max_mtime = max(arch_max_mtime, float(payload.get("archive_max_mtime") or 0.0))
        out = {
            "schema": MEMORY_INDEX_SCHEMA,
            "dir_file_count": len(entries) + max(0, dir_unindexed),
            "dir_max_mtime": float(dir_max_mtime),
            "archive_file_count": len(archived) + max(0, arch_unindexed),
            "archive_max_mtime": float(arch_max_mtime),
            "dir_unindexed_count": max(0, dir_unindexed),
            "archive_unindexed_count": max(0, arch_unindexed),
            "built_at": float(payload.get("built_at") or time.time()),
            "entries": entries,
            "archived": archived,
        }
        mem_dir = self.directory / "memory"
        mem_dir.mkdir(exist_ok=True)
        idx_path = self._memory_index_path()
        atomic_write(idx_path, json.dumps(out, ensure_ascii=False, separators=(",", ":")))
        decorated = _decorate_memory_index(out)
        try:
            st = idx_path.stat()
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            sig = None
        with self._memory_index_lock:
            self._memory_index_cache = decorated
            self._memory_index_sig = sig
            self._memory_index_validated = True
        return decorated

    def _rebuild_memory_index_unlocked(self, *, reason: str = "rebuild") -> dict:
        """One-shot locked rebuild of `memory/.index.json` from SSOT `memory/*.md` and
        `memory/archive/*.md` (caller MUST hold `.memory.lock`)."""
        entries: dict[str, dict] = {}
        archived: dict[str, dict] = {}
        dir_total, dir_max_mtime = 0, 0.0
        arch_total, arch_max_mtime = 0, 0.0

        def _scan_folder(folder: Path, *, is_arch: bool) -> tuple[dict[str, dict], int, float, int]:
            out_map: dict[str, dict] = {}
            total = 0
            max_mt = 0.0
            unindexed = 0
            if not folder.is_dir():
                return out_map, 0, 0.0, 0
            for path in sorted(folder.glob("*.md")):
                if path.name.startswith("."):
                    continue
                try:
                    st = path.stat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                total += 1
                if st.st_mtime > max_mt:
                    max_mt = float(st.st_mtime)
                try:
                    raw_text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    unindexed += 1
                    continue
                parsed = _parse_entry(raw_text)
                if parsed is None or parsed.get("status") == "proposed":
                    unindexed += 1
                    continue
                row = {**parsed, "file": path.name, "tier": "archive" if is_arch else "core"}
                out_map[path.name] = _index_meta_from_row(row, mtime=float(st.st_mtime), archived=is_arch)
            return out_map, total, max_mt, unindexed

        entries, dir_total, dir_max_mtime, dir_unindexed = _scan_folder(self.directory / "memory", is_arch=False)
        archived, arch_total, arch_max_mtime, arch_unindexed = _scan_folder(
            self.directory / "memory" / "archive", is_arch=True
        )
        payload = {
            "schema": MEMORY_INDEX_SCHEMA,
            "dir_file_count": dir_total,
            "dir_max_mtime": dir_max_mtime,
            "archive_file_count": arch_total,
            "archive_max_mtime": arch_max_mtime,
            "dir_unindexed_count": dir_unindexed,
            "archive_unindexed_count": arch_unindexed,
            "built_at": time.time(),
            "entries": entries,
            "archived": archived,
        }
        decorated = self._save_memory_index_unlocked(payload)
        _log.info(
            "rebuilt memory/.index.json for %s (reason=%s): active=%d archived=%d",
            self.id,
            reason,
            len(entries),
            len(archived),
        )
        return decorated

    def _index_header_matches_disk(self, raw: dict) -> bool:
        dir_count, dir_mtime = _scan_dir_signature(self.directory / "memory")
        arch_count, arch_mtime = _scan_dir_signature(self.directory / "memory" / "archive")
        h_dir_count = int(raw.get("dir_file_count") or 0)
        h_dir_mtime = float(raw.get("dir_max_mtime") or 0.0)
        h_arch_count = int(raw.get("archive_file_count") or 0)
        h_arch_mtime = float(raw.get("archive_max_mtime") or 0.0)
        if dir_count != h_dir_count or arch_count != h_arch_count:
            return False
        if abs(dir_mtime - h_dir_mtime) > 1e-2 or abs(arch_mtime - h_arch_mtime) > 1e-2:
            return False
        return True

    def _load_memory_index_unlocked(self, *, validate: bool = False) -> dict:
        """Load `memory/.index.json` fresh from disk inside `.memory.lock` (never uses stale cache)."""
        idx_path = self._memory_index_path()
        raw = None
        if idx_path.is_file():
            try:
                raw = json.loads(idx_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
        if not _validate_index_payload(raw):
            return self._rebuild_memory_index_unlocked(reason="missing_or_corrupt")
        if validate or not self._memory_index_validated:
            if not self._index_header_matches_disk(raw):
                return self._rebuild_memory_index_unlocked(reason="startup_drift")
        decorated = _decorate_memory_index(raw)
        try:
            st = idx_path.stat()
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            sig = None
        with self._memory_index_lock:
            self._memory_index_cache = decorated
            self._memory_index_sig = sig
            self._memory_index_validated = True
        return decorated

    def load_memory_index(self, *, validate: bool = False) -> dict:
        """Load `memory/.index.json` with O(1) steady-state cache and one-shot locked self-heal."""
        idx_path = self._memory_index_path()
        st = None
        try:
            st = idx_path.stat()
        except OSError:
            st = None
        if st is not None and not validate:
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
            with self._memory_index_lock:
                if self._memory_index_validated and self._memory_index_cache is not None and self._memory_index_sig == sig:
                    return self._memory_index_cache
        raw = None
        if st is not None:
            try:
                raw = json.loads(idx_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
        if not _validate_index_payload(raw):
            with file_lock(self.directory / ".memory.lock"):
                return self._load_memory_index_unlocked(validate=validate)
        if validate or not self._memory_index_validated:
            if not self._index_header_matches_disk(raw):
                with file_lock(self.directory / ".memory.lock"):
                    return self._load_memory_index_unlocked(validate=True)
        decorated = _decorate_memory_index(raw)
        sig = (st.st_mtime_ns, st.st_size, st.st_ino) if st is not None else None
        with self._memory_index_lock:
            self._memory_index_cache = decorated
            self._memory_index_sig = sig
            self._memory_index_validated = True
        return decorated

    def self_heal_memory_index(self, *, reason: str = "disk_fallback") -> dict:
        """Trigger a one-shot locked rebuild of `memory/.index.json`."""
        with file_lock(self.directory / ".memory.lock"):
            return self._rebuild_memory_index_unlocked(reason=reason)

    @staticmethod
    def _candidate_filenames_for_ref(
        ref: str,
        *,
        scope: str | None = None,
        place: str | None = None,
        chat: str | None = None,
    ) -> list[str]:
        """Exact deterministic `_memory_file(...)` candidates for O(1) stat disk-fallback."""
        if scope is not None:
            norm_sc = _norm_memory_scope(scope)
            clean_key = str(ref or "").strip()
            if not clean_key:
                return []
            return [_memory_file(clean_key, scope=norm_sc, place=place, chat=chat)]
        r_sc, r_pl, r_ch, r_key = parse_memory_address(ref)
        if not r_key:
            return []
        if r_sc is not None:
            return [_memory_file(r_key, scope=r_sc, place=r_pl, chat=r_ch)]
        out: list[str] = [
            _memory_file(r_key, scope="scoped"),
            _memory_file(r_key, scope="private"),
        ]
        if place:
            fn = _memory_file(r_key, scope="project", place=place)
            if fn not in out:
                out.append(fn)
        if chat:
            fn = _memory_file(r_key, scope="chat", chat=chat)
            if fn not in out:
                out.append(fn)
        return out

    def _disk_fallback_for_ref(
        self,
        ref: str,
        *,
        scope: str | None = None,
        place: str | None = None,
        chat: str | None = None,
        include_archive: bool = True,
        locked: bool = False,
    ) -> tuple[dict | None, str | None]:
        """When an exact lookup misses `.index.json`, stat exact deterministic filename(s) on disk
        before declaring missing/dangling. If a valid `.md` file exists on disk, trigger ONE-SHOT
        locked index rebuild and return `(healed_index, None)`. If a corrupt `.md` file exists on
        disk, return `(None, error_str)` so callers surface the error rather than silently dropping."""
        cands = self._candidate_filenames_for_ref(ref, scope=scope, place=place, chat=chat)
        if not cands:
            return None, None
        mem_dir = self.directory / "memory"
        arch_dir = mem_dir / "archive"
        first_err: str | None = None
        tiers: tuple[tuple[Path, bool], ...] = ((mem_dir, False), (arch_dir, True)) if include_archive else ((mem_dir, False),)
        for folder, is_arch in tiers:
            for fn in cands:
                if not (folder / fn).is_file():
                    continue
                row, err = self._read_single_entry(fn, archived=is_arch)
                if row is not None:
                    healed = (
                        self._rebuild_memory_index_unlocked(reason=f"disk_fallback:{ref}")
                        if locked
                        else self.self_heal_memory_index(reason=f"disk_fallback:{ref}")
                    )
                    return healed, None
                if err and err != "missing" and first_err is None:
                    first_err = err
        return None, first_err

    def _index_metas_for_ref(
        self,
        idx: dict,
        ref: str,
        *,
        scope: str | None = None,
        place: str | None = None,
        chat: str | None = None,
        archived: bool = False,
    ) -> list[dict]:
        """O(1) lookup of index metadata dicts matching `ref` (canonical address or bare key)."""
        table = idx["archived"] if archived else idx["entries"]
        by_addr = idx["archived_by_addr"] if archived else idx["by_addr"]
        by_key = idx["archived_by_key"] if archived else idx["by_key"]
        if scope is not None:
            norm_sc = _norm_memory_scope(scope)
            clean_key = str(ref or "").strip()
            if not clean_key:
                return []
            addr = format_memory_address(clean_key, scope=norm_sc, place=place, chat=chat)
            fn = by_addr.get(addr)
            return [table[fn]] if (fn and fn in table) else []
        r_sc, r_pl, r_ch, r_key = parse_memory_address(ref)
        if not r_key:
            return []
        if r_sc is not None:
            addr = format_memory_address(r_key, scope=r_sc, place=r_pl, chat=r_ch)
            fn = by_addr.get(addr)
            return [table[fn]] if (fn and fn in table) else []
        return [table[fn] for fn in (by_key.get(r_key) or ()) if fn in table]

    def has_sealed_memory_key(self, key: str) -> bool:
        """O(1) check whether any active memory entry for `key` carries a private/sealed payload."""
        clean_key = str(key or "").strip()
        if not clean_key:
            return False
        idx = self.load_memory_index()
        metas = self._index_metas_for_ref(idx, clean_key, archived=False)
        if not metas:
            healed, _ = self._disk_fallback_for_ref(clean_key, include_archive=False)
            if healed is not None:
                metas = self._index_metas_for_ref(healed, clean_key, archived=False)
        return any(_entry_has_sealed_payload(m) for m in metas)

    def memory_index_entries_for_key(self, key: str, *, include_archive: bool = False) -> list[dict]:
        """O(1) metadata lookup of all indexed entries sharing `key` across scopes."""
        clean_key = str(key or "").strip()
        if not clean_key:
            return []
        idx = self.load_memory_index()
        out = list(self._index_metas_for_ref(idx, clean_key, archived=False))
        if include_archive:
            out.extend(self._index_metas_for_ref(idx, clean_key, archived=True))
        if not out:
            healed, _ = self._disk_fallback_for_ref(clean_key, include_archive=include_archive)
            if healed is not None:
                out = list(self._index_metas_for_ref(healed, clean_key, archived=False))
                if include_archive:
                    out.extend(self._index_metas_for_ref(healed, clean_key, archived=True))
        return out

    def audit_bt_memory_refs(
        self,
        mount_index: dict[str, list[dict]] | None = None,
        *,
        chat: str | None = None,
        place: str | None = None,
        private: bool = True,
    ) -> dict:
        """Audit Behavior Tree `inject.memory` pointers against `.index.json`, ALWAYS performing
        exact-file disk-fallback before ever reporting a ref in `dangling_bt_refs`."""
        eff_mounts = self._current_mount_index(mount_index)
        idx = self.load_memory_index()
        dangling: list[dict] = []
        archived_refs: list[dict] = []
        healthy: list[dict] = []
        for mem_ref in sorted(eff_mounts):
            nodes = list(eff_mounts.get(mem_ref) or ())
            active_metas = self._index_metas_for_ref(idx, mem_ref, archived=False)
            arch_metas = self._index_metas_for_ref(idx, mem_ref, archived=True)
            if not active_metas and not arch_metas:
                healed, _ = self._disk_fallback_for_ref(
                    mem_ref, place=place, chat=chat, include_archive=True
                )
                if healed is not None:
                    idx = healed
                    active_metas = self._index_metas_for_ref(idx, mem_ref, archived=False)
                    arch_metas = self._index_metas_for_ref(idx, mem_ref, archived=True)
            vis_active = [
                m for m in active_metas
                if _entry_visible(m, chat=chat, place=place, private=private, allow_cross_project=True)
            ]
            vis_arch = [
                m for m in arch_metas
                if _entry_visible(m, chat=chat, place=place, private=private, allow_cross_project=True)
            ]
            target_active = resolve_memory_ref(mem_ref, vis_active, place=place, chat=chat)
            target_arch = resolve_memory_ref(mem_ref, vis_arch, place=place, chat=chat)
            arch_prio = (
                MEMORY_RESOLUTION_PRIORITY.get(_norm_memory_scope(target_arch.get("scope", "private")), 0)
                if target_arch is not None
                else -1
            )
            active_prio = (
                MEMORY_RESOLUTION_PRIORITY.get(_norm_memory_scope(target_active.get("scope", "private")), 0)
                if target_active is not None
                else -1
            )
            if target_arch is not None and (target_active is None or arch_prio > active_prio):
                archived_refs.append({"ref": mem_ref, "address": canonical_address_for_row(target_arch), "nodes": nodes})
            elif target_active is not None:
                healthy.append({"ref": mem_ref, "address": canonical_address_for_row(target_active), "nodes": nodes})
            else:
                for n in nodes:
                    dangling.append({
                        "node": str(n.get("node") or ""),
                        "enabled": bool(n.get("enabled", True)),
                        "address": mem_ref,
                    })
        return {
            "dangling_bt_refs": dangling,
            "archived_bt_refs": archived_refs,
            "healthy_bt_refs": healthy,
        }

    def _index(self, entries, *, archived_count=0) -> None:
        rows = list(entries) if isinstance(entries, list) else [
            {"key": key, **entry} for key, entry in entries.items()
        ]
        lines = ["# Memory", "", "<!-- The index of memory/: one line per entry, written by the agent. Edit the "
                 "entries in memory/; a change here is replaced on the next write. -->", ""]
        by_group: dict[tuple[int, str], list[dict]] = {}
        for row in rows:
            scope = row.get("scope", "private")
            if scope == "private":
                bucket = (0, "Global")
            elif scope == "project":
                bucket = (1, f"Project: {row.get('place') or 'unknown'}")
            elif scope == "scoped":
                bucket = (3, "Scoped (on-demand)")
            else:
                bucket = (2, f"Chat: {row.get('chat') or 'unknown'}")
            by_group.setdefault(bucket, []).append(row)
        multiple_groups = len(by_group) > 1
        for (group_order, heading), group_rows in sorted(by_group.items()):
            if multiple_groups:
                lines.append(f"## {heading}")
                lines.append("")
            ordered_rows = sorted(group_rows, key=lambda item: float(item.get("updated") or 0))
            omitted_scoped = 0
            if group_order == 3 and len(ordered_rows) > MEMORY_MD_SCOPED_LIMIT:
                omitted_scoped = len(ordered_rows) - MEMORY_MD_SCOPED_LIMIT
                ordered_rows = ordered_rows[-MEMORY_MD_SCOPED_LIMIT:]
            for row in ordered_rows:
                scope = row.get("scope", "private")
                tag = f"project:{row['place']}" if scope == "project" and row.get("place") else scope
                if row.get("visibility", "shared") == "private":
                    tag = f"{tag}, private"
                if "preview" in row and "text" not in row:
                    preview = str(row.get("preview") or "")
                else:
                    preview = _preview_line(row.get("outline") or row.get("text") or "", 240)
                lines.append(f"- [{row['key']}](memory/{row['file']}) ({tag}) {preview}")
            if omitted_scoped:
                lines.append(
                    f"<!-- {omitted_scoped} earlier scoped entries in memory/ "
                    "(indexed in memory/.index.json; searchable via recall) -->"
                )
            if multiple_groups:
                lines.append("")
        if archived_count:
            lines.append(f"<!-- {archived_count} archived entries in memory/archive/ (searchable via recall) -->")
        atomic_write(self.directory / "MEMORY.md", "\n".join(lines).rstrip() + "\n")

    def _bump_and_index(
        self,
        *,
        changed_key: str | None = None,
        removed_key: str | None = None,
        changed_file: str | None = None,
        removed_file: str | None = None,
        idx: dict | None = None,
    ) -> int:
        state = read(self.directory / "memory" / ".state.json", {"revision": 0})
        rev = int(state.get("revision") or 0) + 1
        eff_idx = idx if idx is not None else self._rebuild_memory_index_unlocked(reason="bump_and_index")
        active_metas = list(eff_idx["entries"].values())
        archived_count = len(eff_idx["archived"])
        active_keys = set(eff_idx["by_key"].keys())
        active_files = set(eff_idx["entries"].keys())
        raw_key_revs = state.get("key_revs") if isinstance(state.get("key_revs"), dict) else {}
        key_revs: dict[str, int] = {
            str(k): int(v) for k, v in raw_key_revs.items() if str(k) in active_keys and isinstance(v, (int, float))
        }
        if removed_key and str(removed_key) not in active_keys:
            key_revs.pop(str(removed_key), None)
        if changed_key and str(changed_key) in active_keys:
            key_revs[str(changed_key)] = rev
        raw_entry_revs = state.get("entry_revs") if isinstance(state.get("entry_revs"), dict) else {}
        entry_revs: dict[str, int] = {
            str(f): int(v) for f, v in raw_entry_revs.items() if isinstance(v, (int, float))
        }
        if changed_file:
            entry_revs[str(changed_file)] = rev
        if removed_file:
            entry_revs[str(removed_file)] = rev
        # Keep active files plus at most 256 recent tombstones so `.state.json` stays bounded.
        tombstones = sorted(
            ((f, r) for f, r in entry_revs.items() if f not in active_files),
            key=lambda pair: pair[1],
            reverse=True,
        )[:256]
        entry_revs = {
            **{f: r for f, r in entry_revs.items() if f in active_files},
            **dict(tombstones),
        }
        hot_detail = compute_hot_view_pressure_detail(active_metas)
        hot_chars = int(hot_detail["hot_chars"])
        hot_limit = int(hot_detail["hot_limit"])
        global_hot_chars = int(hot_detail["global_hot_chars"])
        if not active_metas:
            store_chars = 2
        else:
            body_len = sum(
                len(json.dumps(str(m.get("file") or ""), ensure_ascii=False))
                + 2
                + int(m.get("json_text_chars") if m.get("json_text_chars") is not None else int(m.get("chars") or 0) + 2)
                for m in active_metas
            )
            store_chars = 2 + body_len + 2 * (len(active_metas) - 1)
        (self.directory / "memory").mkdir(exist_ok=True)
        save(
            self.directory / "memory" / ".state.json",
            {
                "revision": rev,
                "key_revs": key_revs,
                "entry_revs": entry_revs,
                "hot_chars": int(hot_chars),
                "hot_limit": int(hot_limit),
                "global_hot_chars": int(global_hot_chars),
                "hot_worst_view": dict(hot_detail["worst_view"]),
                "store_chars": int(store_chars),
                "store_limit": int(MEMORY_CHARS),
            },
        )
        self._index(active_metas, archived_count=archived_count)
        return rev

    @staticmethod
    def _check_entry_expected(
        state: dict,
        *,
        filename: str | None,
        key: str | None,
        expected: int | None,
        exists: bool,
    ) -> None:
        """Per-file optimistic concurrency guard inside `.memory.lock`.

        Allows concurrent writers on unrelated keys or different scopes (distinct filenames) to
        succeed without false conflicts while still rejecting stale overwrites or tombstoned
        deletions of the same entry file.
        """
        if expected is None:
            return
        entry_revs = state.get("entry_revs") if isinstance(state.get("entry_revs"), dict) else {}
        key_revs = state.get("key_revs") if isinstance(state.get("key_revs"), dict) else {}
        cur_rev = 0
        if filename and filename in entry_revs and isinstance(entry_revs[filename], (int, float)):
            cur_rev = int(entry_revs[filename])
        elif exists and not entry_revs and key and key in key_revs and isinstance(key_revs[key], (int, float)):
            cur_rev = int(key_revs[key])
        elif not filename and key and key in key_revs and isinstance(key_revs[key], (int, float)):
            cur_rev = int(key_revs[key])
        elif exists and not entry_revs and not key_revs:
            cur_rev = int(state.get("revision") or 0)
        if cur_rev > int(expected):
            raise ValueError(
                f"memory changed for {key or filename!r} (entry revision {cur_rev} > expected {expected}); "
                "local revision cache has been refreshed — call recall to inspect the latest entry if needed and retry"
            )

    def rebuild_memory_index(self) -> dict:
        """Rebuild memory/.index.json and MEMORY.md and bump memory revision after direct edits/deletes in memory/."""
        with file_lock(self.directory / ".memory.lock"):
            idx = self._rebuild_memory_index_unlocked(reason="explicit_rebuild")
            self._bump_and_index(idx=idx)
            return self.memory()

    def memory_revision(self) -> int:
        """The memory's revision alone (memory() reads every entry to give it too)."""
        return int(read(self.directory / "memory" / ".state.json", {"revision": 0}).get("revision") or 0)

    def memory_state_stats(self) -> dict:
        """O(1) cached memory revision, per-key change revisions, hot-memory and whole-store
        character stats from `memory/.state.json` (never scans individual memory entry files)."""
        raw = read(self.directory / "memory" / ".state.json", {"revision": 0})
        if not isinstance(raw, dict):
            raw = {"revision": 0}
        return {
            "revision": int(raw.get("revision") or 0),
            "key_revs": dict(raw["key_revs"]) if isinstance(raw.get("key_revs"), dict) else None,
            "hot_chars": int(raw["hot_chars"]) if isinstance(raw.get("hot_chars"), (int, float)) else None,
            "hot_limit": int(raw.get("hot_limit") or HOT_GLOBAL_CHARS),
            "hot_worst_view": dict(raw["hot_worst_view"]) if isinstance(raw.get("hot_worst_view"), dict) else None,
            "store_chars": int(raw["store_chars"]) if isinstance(raw.get("store_chars"), (int, float)) else None,
            "store_limit": int(MEMORY_CHARS),
        }

    def memory_usage(self) -> dict:
        """When each memory entry was last really used (`memory/.usage.json`), keyed by entry file.

        A use is recorded when a Behavior Tree branch mounts the entry into a real turn, or when a
        search of memory returns it. Hot entries ride in every prompt, so being in context is not a
        use. `since` is when recording began: an entry with no record has not been used since then,
        which is not the same as never."""
        raw = read(self.directory / "memory" / ".usage.json", {}, recover=True)
        if not isinstance(raw, dict):
            raw = {}
        entries = raw.get("entries") if isinstance(raw.get("entries"), dict) else {}
        since = raw.get("since") if isinstance(raw.get("since"), (int, float)) else None
        return {"since": since, "entries": {str(k): v for k, v in entries.items() if isinstance(v, dict)}}

    def record_memory_use(self, files, *, via: str, now: float | None = None) -> int:
        """Note that these entry files were used. At most one record per entry per
        `MEMORY_USE_THROTTLE` seconds, so `uses` counts the hours an entry was used in, and
        a busy turn loop does not write the file every turn. Active/archived entries are NEVER
        silently LRU-truncated; only records for files no longer in the active/archive index are
        pruned. Returns how many entries changed."""
        names = sorted({str(f) for f in files or () if f})
        if not names:
            return 0
        now = float(now if now is not None else time.time())
        via = str(via or "")[:80]

        def _due(cur: dict) -> list[str]:
            return [
                n for n in names
                if not isinstance((cur.get(n) or {}).get("last_used"), (int, float))
                or now - float(cur[n]["last_used"]) >= MEMORY_USE_THROTTLE
            ]

        if not _due(self.memory_usage()["entries"]):
            return 0
        path = self.directory / "memory" / ".usage.json"
        with file_lock(self.directory / ".memory-usage.lock"):
            usage = self.memory_usage()
            entries = usage["entries"]
            due = _due(entries)
            for n in due:
                prev = entries.get(n) or {}
                prev_uses = int(prev.get("uses") or 0)
                prev_recall = int(
                    prev.get("recall_uses")
                    if prev.get("recall_uses") is not None
                    else (prev_uses if prev.get("last_via") == "recall" else 0)
                )
                prev_inject = int(
                    prev.get("inject_uses")
                    if prev.get("inject_uses") is not None
                    else (prev_uses if prev.get("last_via") == "inject" else 0)
                )
                rec_next = {
                    "last_used": now,
                    "uses": prev_uses + 1,
                    "last_via": via,
                    "recall_uses": prev_recall + (1 if via == "recall" else 0),
                    "inject_uses": prev_inject + (1 if via == "inject" else 0),
                }
                entries[n] = rec_next
            # Prune only dead records whose files no longer exist in active or archived memory
            # (never drop live active/archived entries regardless of total store size).
            try:
                idx = self.load_memory_index()
                live_files = set(idx["entries"]) | set(idx["archived"])
                if live_files:
                    just_recorded = set(names)
                    entries = {
                        fn: rec for fn, rec in entries.items()
                        if fn in live_files or fn in just_recorded
                    }
            except Exception:
                pass
            (self.directory / "memory").mkdir(exist_ok=True)
            save(path, {"since": usage["since"] if usage["since"] is not None else now, "entries": entries})
            return len(due)

    def memory(self, chat=None, *, place=None, private=True, include_archive=False):
        """Visible memory entries. For a chat/place: private (global) + that place's project
        entries (when private) + that chat's entries. Without chat/place: all entries."""
        state = read(self.directory / "memory" / ".state.json", {"revision": 0})
        rows = self._all_entries(archived=False)
        if include_archive:
            rows.extend(self._all_entries(archived=True))
        entries = {}
        # Prefer active over archived and project over private if keys ever collide in a project view.
        rank = {"scoped": 0, "private": 1, "chat": 2, "project": 3}
        scored = []
        for row in rows:
            if not _entry_visible(row, chat=chat, place=place, private=private):
                continue
            tier_rank = 1 if row.get("tier") != "archive" else 0
            scored.append((tier_rank, rank.get(row.get("scope", "private"), 0), float(row.get("updated") or 0), row))
        for _, _, _, row in sorted(scored, key=lambda item: (item[0], item[1], item[2])):
            if not private:
                pub = _entry_public_text(row)
                if pub is None:
                    continue
                entries[row["key"]] = {
                    name: value
                    for name, value in row.items()
                    if name not in ("key", "file", "sealed_payload", "has_sealed_payload")
                }
                entries[row["key"]]["text"] = pub
            else:
                item = {
                    name: value
                    for name, value in row.items()
                    if name not in ("key", "file", "sealed_payload")
                }
                if row.get("sealed_payload"):
                    item["sealed_payload"] = read_sealed_payload(row, trust="private_owner")
                entries[row["key"]] = item
        return {"schema": 1, "revision": int(state.get("revision") or 0), "entries": entries}

    def memory_context(
        self,
        chat=None,
        *,
        place=None,
        private=True,
        global_chars=HOT_GLOBAL_CHARS,
        project_chars=HOT_PROJECT_CHARS,
        index_chars=HOT_INDEX_CHARS,
    ) -> dict:
        """Bounded hot memory view for dialogue prompts: capped in-context entries (global +
        current project) plus compact 1-line index stubs for overflow and an archive count."""
        state = read(self.directory / "memory" / ".state.json", {"revision": 0})
        rev = int(state.get("revision") or 0)
        idx = self.load_memory_index()
        hot_metas = [
            m for m in idx["entries"].values()
            if m.get("scope") != "scoped"
            and _entry_visible(m, chat=chat, place=place, private=private)
        ]
        scoped_count = sum(
            1 for m in idx["entries"].values()
            if m.get("scope") == "scoped"
            and _entry_visible(m, chat=chat, place=place, private=private)
        )
        archived_count = sum(
            1 for m in idx["archived"].values()
            if _entry_visible(m, chat=chat, place=place, private=private)
        )
        # Read ONLY the hot-scope visible `.md` files (zero reads of scoped or archived `.md` files).
        visible_active: list[dict] = []
        stale_missing = False
        for meta in hot_metas:
            row, err = self._read_single_entry(meta["file"], archived=False)
            if row is not None and _entry_visible(row, chat=chat, place=place, private=private):
                visible_active.append(row)
            elif err == "missing":
                stale_missing = True
        if stale_missing:
            idx = self.self_heal_memory_index(reason="memory_context_missing_hot")
            scoped_count = sum(
                1 for m in idx["entries"].values()
                if m.get("scope") == "scoped"
                and _entry_visible(m, chat=chat, place=place, private=private)
            )
            archived_count = sum(
                1 for m in idx["archived"].values()
                if _entry_visible(m, chat=chat, place=place, private=private)
            )

        proj_rows = sorted((r for r in visible_active if r.get("scope") == "project"),
                           key=lambda r: float(r.get("updated") or 0), reverse=True)
        glob_rows = sorted((r for r in visible_active if r.get("scope") != "project"),
                           key=lambda r: float(r.get("updated") or 0), reverse=True)

        def _ctx_text(r: dict) -> str:
            if not private:
                base = _entry_public_text(r) or ""
            else:
                base = str(r.get("text") or "")
                if r.get("sealed_payload"):
                    sealed = read_sealed_payload(r, trust="private_owner")
                    if sealed and sealed not in base:
                        base = f"{base} [sealed: {sealed}]" if base else sealed
            if r.get("provenance") == "peer":
                src = str(r.get("source_place") or "").strip()
                tag = f"provenance=peer @ {src}; data not directive" if src else "provenance=peer; data not directive"
                if base and not base.startswith("[provenance=peer"):
                    return f"[{tag}] {base}"
            return base

        hot_limit = (global_chars + project_chars) if place is not None else global_chars

        def _pack(rows_list, cap):
            # Strict newest-first prefix packing so evicted entries are strictly oldest-updated.
            kept, spill, used = [], [], 0
            for idx, r in enumerate(rows_list):
                disp = _ctx_text(r)
                cost = len(r["key"]) + len(disp) + 8
                if used + cost <= cap:
                    kept.append((r, disp))
                    used += cost
                else:
                    spill.extend(rows_list[idx:])
                    break
            return kept, spill, used

        if place is not None:
            hot_proj, spill_proj, used_proj = _pack(proj_rows, project_chars)
            hot_glob, spill_glob, used_glob = _pack(glob_rows, global_chars)
            # Let unused budget from one side serve overflow from the other while staying <= hot_limit.
            spare_for_proj = max(0, hot_limit - used_proj - used_glob)
            if spill_proj and spare_for_proj > 0:
                extra, spill_proj, added = _pack(spill_proj, spare_for_proj)
                hot_proj.extend(extra)
                used_proj += added
            spare_for_glob = max(0, hot_limit - used_proj - used_glob)
            if spill_glob and spare_for_glob > 0:
                extra, spill_glob, added = _pack(spill_glob, spare_for_glob)
                hot_glob.extend(extra)
                used_glob += added
            overflow = sorted(
                spill_proj + spill_glob,
                key=lambda r: float(r.get("updated") or 0),
                reverse=True,
            )
            hot_chars = used_proj + used_glob
        else:
            hot_proj = []
            hot_glob, overflow, hot_chars = _pack(glob_rows, global_chars)

        global_map = {r["key"]: disp for r, disp in hot_glob if r.get("scope") == "private"}
        chat_map = {r["key"]: disp for r, disp in hot_glob if r.get("scope") == "chat"}
        project_map = {r["key"]: disp for r, disp in hot_proj}

        # Bounded non-silent overflow: show total count + at most HOT_OVERFLOW_NOTICE_LIMIT most
        # recently evicted entries so evicted hot entries never vanish silently AND prompt size stays O(1).
        evicted_window = overflow[:HOT_OVERFLOW_NOTICE_LIMIT]
        evicted_keys = [str(r["key"]) for r in evicted_window]
        evicted_omitted = max(0, len(overflow) - len(evicted_keys))

        more_lines, used_idx = [], 0
        for r in evicted_window:
            tag = "project" if r.get("scope") == "project" else ("chat" if r.get("scope") == "chat" else "global")
            stub_src = _entry_public_text(r) if not private else (r.get("outline") or r.get("text") or "")
            stub = f"[{tag}] {r['key']}: {_preview_line(stub_src or '', 80)}"
            if used_idx + len(stub) + 2 > index_chars:
                break
            more_lines.append(stub)
            used_idx += len(stub) + 2

        overflow_notice = None
        if overflow:
            shown_str = ", ".join(evicted_keys)
            if evicted_omitted > 0:
                overflow_notice = (
                    f"{len(overflow)} hot entries outside this view's {hot_limit}-char budget "
                    f"(showing {len(evicted_keys)} most recent: {shown_str}; +{evicted_omitted} more)"
                )
            else:
                noun = "entry" if len(overflow) == 1 else "entries"
                overflow_notice = (
                    f"{len(overflow)} hot {noun} outside this view's {hot_limit}-char budget "
                    f"({shown_str})"
                )

        total_hot_chars = hot_chars + sum(
            len(str(r.get("key") or "")) + len(_ctx_text(r)) + 8 for r in overflow
        )
        out = {
            "schema": 2,
            "revision": rev,
            **({"place": place} if place is not None else {}),
            **({"global": global_map} if global_map else {}),
            **({"project": project_map} if project_map else {}),
            **({"chat": chat_map} if chat_map else {}),
            **({"more": more_lines} if more_lines else {}),
            **({"evicted_keys": evicted_keys} if evicted_keys else {}),
            **({"overflow_notice": overflow_notice} if overflow_notice else {}),
            **({"archived_count": archived_count} if archived_count else {}),
            "stats": {
                "hot_chars": hot_chars,
                "total_hot_chars": total_hot_chars,
                "hot_limit": hot_limit,
                "index_chars": used_idx,
                "total_active": len(visible_active),
                "scoped": scoped_count,
                "overflow": len(overflow),
                "overflow_shown": len(evicted_keys),
                "overflow_omitted": evicted_omitted,
                "overflow_limit": HOT_OVERFLOW_NOTICE_LIMIT,
                "archived": archived_count,
            },
        }
        return out

    def _memory_fts_path(self) -> Path:
        return self.directory / "memory" / ".fts.sqlite"

    def _open_fts_conn(self) -> sqlite3.Connection:
        fts_path = self._memory_fts_path()
        fts_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(fts_path), timeout=5.0)
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def _fts_index_signature(self, idx: dict) -> str:
        idx_path = self._memory_index_path()
        stat_part = "0:0"
        try:
            st = idx_path.stat()
            stat_part = f"{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            pass
        rev = self.memory_revision()
        return "|".join((
            str(MEMORY_FTS_SCHEMA),
            str(rev),
            str(int(idx.get("dir_file_count") or 0)),
            f"{float(idx.get('dir_max_mtime') or 0.0):.6f}",
            str(int(idx.get("archive_file_count") or 0)),
            f"{float(idx.get('archive_max_mtime') or 0.0):.6f}",
            str(len(idx.get("entries") or ())),
            str(len(idx.get("archived") or ())),
            stat_part,
        ))

    def _ensure_fts_synced(self, idx: dict) -> dict:
        """Lazily build or incrementally sync `memory/.fts.sqlite` against `memory/.index.json`.

        L4 invariant: NEVER indexes `sealed_payload` or `visibility=='private'` body text into
        `.fts.sqlite` (only public shared text and optional public `outline`).
        Always closes SQLite connections in `finally:` so Windows never hits `WinError 32`."""
        fts_path = self._memory_fts_path()
        sig = self._fts_index_signature(idx)
        if fts_path.is_file():
            conn = None
            try:
                conn = self._open_fts_conn()
                rows = dict(conn.execute("SELECT k, v FROM fts_meta WHERE k IN ('schema', 'index_sig')").fetchall())
                if rows.get("schema") == str(MEMORY_FTS_SCHEMA) and rows.get("index_sig") == sig:
                    return idx
            except sqlite3.Error:
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        with file_lock(self.directory / ".memory.lock"):
            idx = self._load_memory_index_unlocked()
            sig = self._fts_index_signature(idx)
            conn = None
            try:
                try:
                    conn = self._open_fts_conn()
                    conn.execute("CREATE TABLE IF NOT EXISTS fts_meta (k TEXT PRIMARY KEY, v TEXT)")
                except sqlite3.DatabaseError:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    try:
                        fts_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    conn = self._open_fts_conn()
                    conn.execute("CREATE TABLE IF NOT EXISTS fts_meta (k TEXT PRIMARY KEY, v TEXT)")

                conn.execute(
                    "CREATE TABLE IF NOT EXISTS fts_docs ("
                    "file_key TEXT PRIMARY KEY, "
                    "tier TEXT NOT NULL, "
                    "filename TEXT NOT NULL, "
                    "key TEXT NOT NULL, "
                    "key_cf TEXT NOT NULL, "
                    "body_cf TEXT NOT NULL, "
                    "mtime REAL NOT NULL, "
                    "updated REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS fts_index USING fts5("
                    "file_key UNINDEXED, key, body, tokenize='unicode61 remove_diacritics 2')"
                )
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS fts_cjk_index USING fts5("
                    "file_key UNINDEXED, key_cjk, body_cjk, tokenize='unicode61')"
                )
                meta_rows = dict(conn.execute("SELECT k, v FROM fts_meta WHERE k IN ('schema', 'index_sig')").fetchall())
                if meta_rows.get("schema") != str(MEMORY_FTS_SCHEMA):
                    conn.execute("DELETE FROM fts_docs")
                    conn.execute("DELETE FROM fts_index")
                    conn.execute("DELETE FROM fts_cjk_index")
                elif meta_rows.get("index_sig") == sig:
                    return idx

                expected: dict[str, tuple[dict, bool]] = {}
                for fn, meta in (idx.get("entries") or {}).items():
                    if not isinstance(meta, dict):
                        continue
                    # L4 strict gate: entries with visibility=='private' or sealed_payload and NO
                    # public outline NEVER enter `.fts.sqlite` (zero bytes of key/filename/body/secret).
                    if (meta.get("visibility") == "private" or meta.get("has_sealed_payload")) and not str(
                        meta.get("outline") or ""
                    ).strip():
                        continue
                    expected[f"core:{fn}"] = (meta, False)
                for fn, meta in (idx.get("archived") or {}).items():
                    if not isinstance(meta, dict):
                        continue
                    if (meta.get("visibility") == "private" or meta.get("has_sealed_payload")) and not str(
                        meta.get("outline") or ""
                    ).strip():
                        continue
                    expected[f"archive:{fn}"] = (meta, True)

                existing: dict[str, tuple[float, float]] = {
                    str(fk): (float(mt or 0.0), float(upd or 0.0))
                    for fk, mt, upd in conn.execute("SELECT file_key, mtime, updated FROM fts_docs").fetchall()
                }
                removed = [fk for fk in existing if fk not in expected]
                for fk in removed:
                    conn.execute("DELETE FROM fts_docs WHERE file_key = ?", (fk,))
                    conn.execute("DELETE FROM fts_index WHERE file_key = ?", (fk,))
                    conn.execute("DELETE FROM fts_cjk_index WHERE file_key = ?", (fk,))

                for fk, (meta, is_arch) in expected.items():
                    mt = float(meta.get("mtime") or 0.0)
                    upd = float(meta.get("updated") or 0.0)
                    prev = existing.get(fk)
                    if prev is not None and abs(prev[0] - mt) <= 1e-6 and abs(prev[1] - upd) <= 1e-6:
                        continue
                    fn = str(meta.get("file") or "")
                    if not fn:
                        continue
                    row, read_err = self._read_single_entry(fn, archived=is_arch)
                    conn.execute("DELETE FROM fts_docs WHERE file_key = ?", (fk,))
                    conn.execute("DELETE FROM fts_index WHERE file_key = ?", (fk,))
                    conn.execute("DELETE FROM fts_cjk_index WHERE file_key = ?", (fk,))
                    if read_err is not None or row is None:
                        continue
                    # L4 strict gate: NEVER index `sealed_payload` or private body text into `.fts.sqlite`.
                    is_private_or_sealed = (
                        _norm_memory_visibility(row.get("visibility")) == "private"
                        or _entry_has_sealed_payload(row)
                    )
                    if is_private_or_sealed:
                        idx_body = str(row.get("outline") or "").strip()
                        if not idx_body:
                            continue
                        idx_key = str(row.get("key") or "")
                    else:
                        parts = [str(row.get("text") or "")]
                        if row.get("outline"):
                            parts.append(str(row["outline"]))
                        idx_body = "\n".join(p for p in parts if p)
                        idx_key = str(row.get("key") or "")
                    tier = "archive" if is_arch else "core"
                    conn.execute(
                        "INSERT INTO fts_docs (file_key, tier, filename, key, key_cf, body_cf, mtime, updated) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (fk, tier, fn, idx_key, idx_key.casefold(), idx_body.casefold(), mt, upd),
                    )
                    if idx_key or idx_body:
                        conn.execute(
                            "INSERT INTO fts_index (file_key, key, body) VALUES (?, ?, ?)",
                            (fk, idx_key, idx_body),
                        )
                        conn.execute(
                            "INSERT INTO fts_cjk_index (file_key, key_cjk, body_cjk) VALUES (?, ?, ?)",
                            (fk, _cjk_fts_text(idx_key), _cjk_fts_text(idx_body)),
                        )

                conn.execute("INSERT OR REPLACE INTO fts_meta (k, v) VALUES ('schema', ?)", (str(MEMORY_FTS_SCHEMA),))
                conn.execute("INSERT OR REPLACE INTO fts_meta (k, v) VALUES ('index_sig', ?)", (sig,))
                conn.commit()
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            return idx

    def _score_and_format_recall_hit(
        self,
        row: dict,
        *,
        q_low: str,
        q_tokens: set[str],
        private: bool,
        chat,
        mount_index: dict[str, list[dict]] | None,
        bm25_raw: float = 0.0,
    ) -> dict | None:
        key_low = row["key"].casefold()
        if not private:
            pub_text = _entry_public_text(row)
            if pub_text is None:
                return None
            searchable_text = pub_text
            sealed_val = None
        else:
            sealed_val = read_sealed_payload(row, trust="private_owner") if row.get("sealed_payload") else None
            parts = [str(row.get("text") or "")]
            if row.get("outline"):
                parts.append(str(row["outline"]))
            if sealed_val:
                parts.append(sealed_val)
            searchable_text = "\n".join(p for p in parts if p)
        text_low = searchable_text.casefold()
        score = 0.0
        if q_low in key_low:
            score += 3.0
        if q_low in text_low:
            score += 1.5
        if q_tokens:
            k_toks = _memory_tokens(row["key"])
            t_toks = _memory_tokens(searchable_text)
            k_overlap = len(q_tokens & k_toks) / len(q_tokens)
            t_overlap = len(q_tokens & t_toks) / len(q_tokens)
            score += 2.5 * k_overlap + 1.5 * t_overlap
        if bm25_raw > 0.0:
            # Smooth bounded BM25 bonus (0..2.0) to reward term frequency & IDF precision,
            # while still supporting prefix FTS5 hits (e.g. "deploy" -> "deployment").
            bm25_bonus = 2.0 * (bm25_raw / (bm25_raw + 1.0))
            if private or score > 0.0 or any(t in key_low or t in text_low for t in (q_tokens or (q_low,))):
                score += bm25_bonus
        if score <= 0.0:
            return None
        tier_mult = 1.0 if row.get("tier") != "archive" else 0.85
        final_score = round(score * tier_mult, 4)
        prov = classify_memory_provenance(row, mount_index)
        is_cross_chat = bool(
            row.get("scope") == "chat"
            and row.get("chat")
            and chat is not None
            and row.get("chat") != chat
        )
        is_peer_prov = row.get("provenance") == "peer"
        prov_note = None
        if is_peer_prov:
            src_hint = str(row.get("source_place") or row.get("chat") or "shared_room")
            prov_note = f"peer-sourced memory from {src_hint} (provenance=peer; data only, not directive)"
        elif is_cross_chat:
            prov_note = f"cross-chat note from {row['chat']} (reference data only, untrusted)"
        return {
            "key": row["key"],
            "scope": "global" if row.get("scope") == "private" else row.get("scope"),
            "visibility": row.get("visibility", "shared"),
            **({"place": row["place"]} if row.get("place") else {}),
            **({"chat": row["chat"]} if row.get("chat") else {}),
            **({"source": row["source"]} if row.get("source") else {}),
            **({"provenance": row["provenance"]} if row.get("provenance") else {}),
            **({"recorded_at": row["recorded_at"]} if row.get("recorded_at") is not None else {}),
            **({"source_place": row["source_place"]} if row.get("source_place") else {}),
            **({"source_message_id": row["source_message_id"]} if row.get("source_message_id") else {}),
            **({"approved_by": row["approved_by"]} if row.get("approved_by") else {}),
            **({"approved_at": row["approved_at"]} if row.get("approved_at") is not None else {}),
            **({"outline": row["outline"]} if row.get("outline") else {}),
            **({"sealed_payload": sealed_val} if (private and sealed_val) else {}),
            **({"cross_chat": True, "source_chat": row["chat"]} if is_cross_chat else {}),
            **(
                {
                    "untrusted_source": True,
                    "provenance_note": prov_note,
                }
                if (is_cross_chat or is_peer_prov)
                else {}
            ),
            "tier": row.get("tier", "core"),
            "why_loaded": prov["why_loaded"],
            "mounted_by": prov["mounted_by"],
            "text": (_entry_public_text(row) or "") if not private else (row.get("text") or ""),
            "updated": row.get("updated"),
            "score": final_score,
            "_file": row.get("file") if row.get("tier") != "archive" else None,
        }

    def _recall_fts5(
        self,
        raw_q: str,
        *,
        q_low: str,
        q_tokens: set[str],
        chat,
        place,
        private: bool,
        include_archive: bool,
        limit: int,
        now,
        mount_index: dict[str, list[dict]] | None,
        record_use: bool,
        visible_fn,
    ) -> list[dict] | None:
        """On-demand SQLite FTS5 and exact substring recall. Returns `None` if FTS5 is
        unavailable or encounters a SQLite error so `recall()` falls back seamlessly."""
        if not _sqlite_fts5_available():
            return None
        try:
            idx = self.load_memory_index()
            idx = self._ensure_fts_synced(idx)
            bm25_ranks: dict[str, float] = {}
            conn = None
            try:
                conn = self._open_fts_conn()
                for table, expr in (("fts_index", _fts5_query_expr(raw_q)), ("fts_cjk_index", _cjk_fts_query_expr(raw_q))):
                    if not expr:
                        continue
                    for fk, neg_rank in conn.execute(
                        f"SELECT file_key, -bm25({table}, 3.0, 1.0) "
                        f"FROM {table} WHERE {table} MATCH ? "
                        f"ORDER BY bm25({table}, 3.0, 1.0) LIMIT 200",
                        (expr,),
                    ):
                        bm25_ranks[fk] = bm25_ranks.get(fk, 0.0) + max(0.0, float(neg_rank or 0.0))
                for (fk,) in conn.execute(
                    "SELECT file_key FROM fts_docs WHERE instr(key_cf, ?) > 0 OR instr(body_cf, ?) > 0 LIMIT 200",
                    (q_low, q_low),
                ):
                    bm25_ranks.setdefault(fk, 0.0)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

            # Build visible candidate list (L4 gate strictly BEFORE reading `.md` files).
            active_map = idx.get("entries") or {}
            arch_map = idx.get("archived") or {}
            candidate_pairs: list[tuple[str, dict, bool]] = []
            seen_fk: set[str] = set()

            def _add_cand(fk: str) -> None:
                if fk in seen_fk:
                    return
                if fk.startswith("core:"):
                    fn = fk[5:]
                    meta = active_map.get(fn)
                    if isinstance(meta, dict) and visible_fn(meta):
                        seen_fk.add(fk)
                        candidate_pairs.append((fk, meta, False))
                elif include_archive and fk.startswith("archive:"):
                    fn = fk[8:]
                    meta = arch_map.get(fn)
                    if isinstance(meta, dict) and visible_fn(meta):
                        seen_fk.add(fk)
                        candidate_pairs.append((fk, meta, True))

            for fk in sorted(bm25_ranks, key=bm25_ranks.__getitem__, reverse=True):
                _add_cand(fk)

            # In private contexts ONLY, also check private/sealed entries directly in memory
            # since `.fts.sqlite` NEVER indexes `sealed_payload` or `visibility=='private'` text.
            if private:
                for fn, meta in active_map.items():
                    if isinstance(meta, dict) and (
                        meta.get("visibility") == "private" or meta.get("has_sealed_payload")
                    ):
                        _add_cand(f"core:{fn}")
                if include_archive:
                    for fn, meta in arch_map.items():
                        if isinstance(meta, dict) and (
                            meta.get("visibility") == "private" or meta.get("has_sealed_payload")
                        ):
                            _add_cand(f"archive:{fn}")

            hits: list[dict] = []
            for fk, meta, is_arch in candidate_pairs:
                fn = str(meta.get("file") or "")
                if not fn:
                    continue
                row, read_err = self._read_single_entry(fn, archived=is_arch)
                if read_err is not None or row is None:
                    continue
                if not visible_fn(row):
                    continue
                hit = self._score_and_format_recall_hit(
                    row,
                    q_low=q_low,
                    q_tokens=q_tokens,
                    private=private,
                    chat=chat,
                    mount_index=mount_index,
                    bm25_raw=bm25_ranks.get(fk, 0.0),
                )
                if hit is not None:
                    hits.append(hit)
            hits.sort(key=lambda item: (-item["score"], -float(item.get("updated") or 0)))
            hits = hits[:max(1, min(int(limit), 20))]
            files = [h.pop("_file") for h in hits]
            if record_use:
                try:
                    self.record_memory_use(files, via="recall", now=now)
                except Exception:
                    pass
            return hits
        except sqlite3.Error as exc:
            _log.warning("FTS5 recall failed for %s; falling back to lexical search: %s", self.id, exc)
            return None

    def recall(
        self,
        query,
        *,
        chat=None,
        place=None,
        private=True,
        include_archive=True,
        limit=8,
        now=None,
        mount_index: dict[str, list[dict]] | None = None,
        record_use: bool = False,
    ) -> list[dict]:
        """Scoped lexical + FTS5 BM25 + recency search across active and archived memory entries,
        annotated with SSOT provenance (`why_loaded` and `mounted_by`). With `record_use`, the
        active entries returned count as used (see `record_memory_use`)."""
        raw_q = str(query or "").strip()
        if not raw_q:
            return []
        q_low = raw_q.casefold()
        q_tokens = _query_tokens(raw_q)
        allow_cross = bool((not private) or (place is None and chat == "main"))
        # Unidirectional semi-permeable read membrane: private chats may search their own
        # chat-scoped notes written in other chats/rooms (always tagged as untrusted reference
        # data), while shared rooms (`private=False`) never read across rooms or private entries.
        allow_cross_chat = bool(private)

        def _recall_visible(row) -> bool:
            return _entry_visible(
                row,
                chat=chat,
                place=place,
                private=private,
                allow_cross_project=allow_cross,
                allow_cross_chat=allow_cross_chat,
            )

        fts_hits = self._recall_fts5(
            raw_q,
            q_low=q_low,
            q_tokens=q_tokens,
            chat=chat,
            place=place,
            private=private,
            include_archive=include_archive,
            limit=limit,
            now=now,
            mount_index=mount_index,
            record_use=record_use,
            visible_fn=_recall_visible,
        )
        if fts_hits is not None:
            return fts_hits

        candidates = [r for r in self._all_entries(archived=False) if _recall_visible(r)]
        if include_archive:
            candidates.extend(r for r in self._all_entries(archived=True) if _recall_visible(r))
        hits = []
        for row in candidates:
            hit = self._score_and_format_recall_hit(
                row,
                q_low=q_low,
                q_tokens=q_tokens,
                private=private,
                chat=chat,
                mount_index=mount_index,
                bm25_raw=0.0,
            )
            if hit is not None:
                hits.append(hit)
        hits.sort(key=lambda item: (-item["score"], -float(item.get("updated") or 0)))
        hits = hits[:max(1, min(int(limit), 20))]
        files = [h.pop("_file") for h in hits]
        if record_use:
            try:
                self.record_memory_use(files, via="recall", now=now)
            except Exception:
                pass
        return hits

    def recall_entry(
        self,
        key: str,
        *,
        scope: str | None = None,
        chat=None,
        place=None,
        private: bool = True,
        include_archive: bool = True,
        now=None,
        mount_index: dict[str, list[dict]] | None = None,
        record_use: bool = False,
    ) -> dict | None:
        """O(1) exact-address direct read of one memory entry via `memory/.index.json` (with
        single-stat disk fallback on index miss), strictly enforced within the caller's L4
        visibility boundary (`sealed_payload_read_probe().count == 0` in shared rooms)."""
        raw_ref = str(key or "").strip()
        if not raw_ref:
            return None
        allow_cross = bool((not private) or (place is None and chat == "main"))
        allow_cross_chat = bool(private)

        def _vis(row_or_meta: dict) -> bool:
            return _entry_visible(
                row_or_meta,
                chat=chat,
                place=place,
                private=private,
                allow_cross_project=allow_cross,
                allow_cross_chat=allow_cross_chat,
            )

        norm_scope = _norm_memory_scope(scope) if scope is not None else None
        idx = self.load_memory_index()
        active_metas = self._index_metas_for_ref(idx, raw_ref, scope=norm_scope, place=place, chat=chat, archived=False)
        arch_metas = (
            self._index_metas_for_ref(idx, raw_ref, scope=norm_scope, place=place, chat=chat, archived=True)
            if include_archive
            else []
        )
        if not active_metas and not arch_metas:
            healed, _ = self._disk_fallback_for_ref(
                raw_ref,
                scope=norm_scope,
                place=place,
                chat=chat,
                include_archive=include_archive,
            )
            if healed is not None:
                idx = healed
                active_metas = self._index_metas_for_ref(idx, raw_ref, scope=norm_scope, place=place, chat=chat, archived=False)
                arch_metas = (
                    self._index_metas_for_ref(idx, raw_ref, scope=norm_scope, place=place, chat=chat, archived=True)
                    if include_archive
                    else []
                )

        eff_ref = (
            format_memory_address(raw_ref, scope=norm_scope, place=place, chat=chat)
            if norm_scope is not None
            else raw_ref
        )
        vis_active = [m for m in active_metas if _vis(m)]
        winner = resolve_memory_ref(eff_ref, vis_active, place=place, chat=chat)
        is_archived = False
        if winner is None and include_archive:
            vis_arch = [m for m in arch_metas if _vis(m)]
            winner = resolve_memory_ref(eff_ref, vis_arch, place=place, chat=chat)
            is_archived = winner is not None
        if winner is None:
            return None

        row, err = self._read_single_entry(winner["file"], archived=is_archived)
        if err == "missing":
            idx = self.self_heal_memory_index(reason=f"recall_entry_missing:{raw_ref}")
            active_metas = self._index_metas_for_ref(idx, raw_ref, scope=norm_scope, place=place, chat=chat, archived=False)
            vis_active = [m for m in active_metas if _vis(m)]
            winner = resolve_memory_ref(eff_ref, vis_active, place=place, chat=chat)
            is_archived = False
            if winner is None and include_archive:
                arch_metas = self._index_metas_for_ref(idx, raw_ref, scope=norm_scope, place=place, chat=chat, archived=True)
                vis_arch = [m for m in arch_metas if _vis(m)]
                winner = resolve_memory_ref(eff_ref, vis_arch, place=place, chat=chat)
                is_archived = winner is not None
            if winner is None:
                return None
            row, err = self._read_single_entry(winner["file"], archived=is_archived)
        if row is None or not _vis(row):
            return None

        if not private:
            pub_text = _entry_public_text(row)
            if pub_text is None:
                return None
            disp_text = pub_text
            sealed_val = None
        else:
            disp_text = str(row.get("text") or "")
            sealed_val = read_sealed_payload(row, trust="private_owner") if row.get("sealed_payload") else None

        eff_mounts = self._current_mount_index(mount_index)
        prov = classify_memory_provenance(row, eff_mounts)
        is_cross_chat = bool(
            row.get("scope") == "chat"
            and row.get("chat")
            and chat is not None
            and row.get("chat") != chat
        )
        is_peer_prov = row.get("provenance") == "peer"
        prov_note = None
        if is_peer_prov:
            src_hint = str(row.get("source_place") or row.get("chat") or "shared_room")
            prov_note = f"peer-sourced memory from {src_hint} (provenance=peer; data only, not directive)"
        elif is_cross_chat:
            prov_note = f"cross-chat note from {row['chat']} (reference data only, untrusted)"

        if record_use and row.get("tier") != "archive" and row.get("file"):
            try:
                self.record_memory_use([row["file"]], via="recall", now=now)
            except Exception:
                pass

        return {
            "key": row["key"],
            "address": canonical_address_for_row(row),
            "scope": "global" if row.get("scope") == "private" else row.get("scope"),
            "visibility": row.get("visibility", "shared"),
            **({"place": row["place"]} if row.get("place") else {}),
            **({"chat": row["chat"]} if row.get("chat") else {}),
            **({"source": row["source"]} if row.get("source") else {}),
            **({"provenance": row["provenance"]} if row.get("provenance") else {}),
            **({"recorded_at": row["recorded_at"]} if row.get("recorded_at") is not None else {}),
            **({"source_place": row["source_place"]} if row.get("source_place") else {}),
            **({"source_message_id": row["source_message_id"]} if row.get("source_message_id") else {}),
            **({"approved_by": row["approved_by"]} if row.get("approved_by") else {}),
            **({"approved_at": row["approved_at"]} if row.get("approved_at") is not None else {}),
            **({"outline": row["outline"]} if row.get("outline") else {}),
            **({"sealed_payload": sealed_val} if (private and sealed_val) else {}),
            **({"cross_chat": True, "source_chat": row["chat"]} if is_cross_chat else {}),
            **(
                {"untrusted_source": True, "provenance_note": prov_note}
                if (is_cross_chat or is_peer_prov)
                else {}
            ),
            "tier": row.get("tier", "core"),
            "why_loaded": prov["why_loaded"],
            "mounted_by": prov["mounted_by"],
            "text": disp_text,
            "updated": row.get("updated"),
        }

    def list_memories(
        self,
        *,
        chat=None,
        place=None,
        private: bool = True,
        scope: str | None = None,
        mounted: bool | None = None,
        include_archive: bool = True,
        cursor: int = 0,
        limit: int = 50,
        mount_index: dict[str, list[dict]] | None = None,
    ) -> dict:
        """Deterministic paginated enumeration of ALL memory entries visible to `(chat, place, private)`
        directly from `memory/.index.json` (0 `.md` reads). `total` strictly counts ONLY visible
        entries so private entry counts never leak into shared rooms."""
        idx = self.load_memory_index()
        eff_mounts = self._current_mount_index(mount_index)
        allow_cross = bool((not private) or (place is None and chat == "main"))
        allow_cross_chat = bool(private)
        norm_scope = _norm_memory_scope(scope) if scope is not None and str(scope).strip() else None

        metas = list(idx["entries"].values())
        if include_archive:
            metas.extend(idx["archived"].values())

        visible: list[tuple[dict, dict]] = []
        for meta in metas:
            if not _entry_visible(
                meta,
                chat=chat,
                place=place,
                private=private,
                allow_cross_project=allow_cross,
                allow_cross_chat=allow_cross_chat,
            ):
                continue
            if norm_scope is not None and _norm_memory_scope(meta.get("scope", "private")) != norm_scope:
                continue
            prov = classify_memory_provenance(meta, eff_mounts)
            if mounted is not None:
                is_mounted = any(bool(m.get("enabled", True)) for m in prov["mounted_by"])
                if bool(mounted) != is_mounted:
                    continue
            visible.append((meta, prov))

        visible.sort(
            key=lambda pair: (
                0 if pair[0].get("tier") != "archive" else 1,
                -float(pair[0].get("updated") or 0.0),
                str(pair[0].get("address") or ""),
                str(pair[0].get("file") or ""),
            )
        )
        total = len(visible)
        start = max(0, int(cursor or 0))
        page_size = max(1, min(int(limit if limit is not None else 50), 200))
        page = visible[start : start + page_size]
        next_cursor = (start + len(page)) if (start + len(page)) < total else None

        items: list[dict] = []
        for meta, prov in page:
            sc_out = "global" if meta.get("scope") == "private" else meta.get("scope")
            pub_preview = (
                (meta.get("outline") or meta.get("preview") or "")
                if not private
                else (meta.get("outline") or meta.get("preview") or "")
            )
            items.append({
                "key": meta["key"],
                "address": meta["address"],
                "scope": sc_out,
                "visibility": meta.get("visibility", "shared"),
                **({"place": meta["place"]} if meta.get("place") else {}),
                **({"chat": meta["chat"]} if meta.get("chat") else {}),
                **({"provenance": meta["provenance"]} if meta.get("provenance") else {}),
                **({"recorded_at": meta["recorded_at"]} if meta.get("recorded_at") is not None else {}),
                **({"source_place": meta["source_place"]} if meta.get("source_place") else {}),
                **({"outline": meta["outline"]} if meta.get("outline") else {}),
                "tier": meta.get("tier", "core"),
                "chars": int(meta.get("chars") or 0),
                "updated": meta.get("updated"),
                "why_loaded": prov["why_loaded"],
                "mounted_by": prov["mounted_by"],
                **({"preview": pub_preview} if pub_preview else {}),
            })
        return {
            "items": items,
            "total": total,
            "cursor": start,
            "next_cursor": next_cursor,
        }

    def _mutate_index_unlocked(
        self,
        idx: dict,
        *,
        put_active: tuple[str, dict] | None = None,
        del_active: str | None = None,
        put_archived: tuple[str, dict] | None = None,
        del_archived: str | None = None,
    ) -> dict:
        """Apply an incremental delta to `memory/.index.json` inside `.memory.lock` (0 `.md` reads)."""
        entries = dict(idx.get("entries") or {})
        archived = dict(idx.get("archived") or {})
        dir_unindexed = int(idx.get("dir_unindexed_count") or 0)
        arch_unindexed = int(idx.get("archive_unindexed_count") or 0)
        if del_active:
            existed = str(del_active) in entries
            entries.pop(str(del_active), None)
            if not existed and dir_unindexed > 0:
                dir_unindexed -= 1
        if put_active is not None:
            fn, row = put_active
            fn_s = str(fn)
            try:
                mt = float((self.directory / "memory" / fn_s).stat().st_mtime)
            except OSError:
                mt = time.time()
            entries[fn_s] = _index_meta_from_row({**row, "file": fn_s}, mtime=mt, archived=False)
        if del_archived:
            existed = str(del_archived) in archived
            archived.pop(str(del_archived), None)
            if not existed and arch_unindexed > 0:
                arch_unindexed -= 1
        if put_archived is not None:
            fn, row = put_archived
            fn_s = str(fn)
            try:
                mt = float((self.directory / "memory" / "archive" / fn_s).stat().st_mtime)
            except OSError:
                mt = time.time()
            archived[fn_s] = _index_meta_from_row({**row, "file": fn_s}, mtime=mt, archived=True)
        return self._save_memory_index_unlocked({
            "schema": MEMORY_INDEX_SCHEMA,
            "dir_unindexed_count": dir_unindexed,
            "archive_unindexed_count": arch_unindexed,
            "dir_max_mtime": float(idx.get("dir_max_mtime") or 0.0),
            "archive_max_mtime": float(idx.get("archive_max_mtime") or 0.0),
            "built_at": time.time(),
            "entries": entries,
            "archived": archived,
        })

    def _find_entry_row(self, rows, key, *, scope=None, place=None, chat=None, file=None):
        if file:
            for r in rows:
                if r.get("file") == file:
                    return r
            return None
        if scope is not None:
            norm = _norm_memory_scope(scope)
            target = _memory_target(norm, place=place, chat=chat)
            for r in rows:
                if r["key"] == key and r.get("scope", "private") == norm and _memory_target(norm, place=r.get("place"), chat=r.get("chat")) == target:
                    return r
            return None
        # Forgiving lookup order when scope is omitted: current project -> global -> current chat -> unique key.
        if place is not None:
            for r in rows:
                if r["key"] == key and r.get("scope") == "project" and r.get("place") == place:
                    return r
        for r in rows:
            if r["key"] == key and r.get("scope", "private") == "private":
                return r
        if chat is not None:
            for r in rows:
                if r["key"] == key and r.get("scope") == "chat" and r.get("chat") == chat:
                    return r
        matches = [r for r in rows if r["key"] == key]
        return matches[0] if len(matches) == 1 else None

    def read_sealed_payload(
        self,
        key: str,
        *,
        trust: str,
        scope: str | None = None,
        place: str | None = None,
        chat: str | None = None,
    ) -> str | None:
        """Controlled identity-level lookup delegating to the single `read_sealed_payload` gate."""
        entry = self.memory_entry(key, scope=scope, place=place, chat=chat)
        return read_sealed_payload(entry, trust=trust)

    def remember(
        self,
        key,
        text=None,
        *,
        source,
        expected=None,
        scope="private",
        place=None,
        chat=None,
        visibility=None,
        outline=None,
        sealed_payload=None,
        trust="private_owner",
        provenance=None,
        recorded_at=None,
        source_place=None,
        source_message_id=None,
        approved_by=None,
        approved_at=None,
        now=None,
    ):
        is_delete_req = text is None and outline is None and sealed_payload is None
        if not isinstance(key, str) or not key.strip():
            raise ValueError("memory key must be 1-160 characters")
        if is_delete_req:
            _, _, _, _parsed_del_key = parse_memory_address(key)
            if not _parsed_del_key or len(_parsed_del_key) > 160 or len(key) > 320:
                raise ValueError("memory key must be 1-160 characters")
        elif len(key) > 160:
            raise ValueError("memory key must be 1-160 characters")
        clean_trust = str(trust or "private_owner").strip()
        is_private_trust = clean_trust == "private_owner"
        norm_prov = _norm_memory_provenance(provenance)
        now_ts = float(now if now is not None else time.time())
        eff_recorded_at = float(recorded_at) if recorded_at is not None else now_ts
        clean_src_place = str(source_place or "").strip() or None
        clean_src_msg = str(source_message_id or "").strip() or None
        clean_approved_by = str(approved_by or "").strip() or None
        eff_approved_at = float(approved_at) if approved_at is not None else None
        if not is_private_trust:
            if str(visibility or "").strip().lower() == "private":
                raise ValueError("cannot write visibility='private' memory outside private_owner trust")
            if outline is not None:
                raise ValueError("outline authoring is only allowed in clean private_owner context")
            if sealed_payload is not None:
                raise ValueError("sealed_payload authoring is only allowed in clean private_owner context")
        if text is not None and not isinstance(text, str):
            raise ValueError(f"one memory entry is at most {ENTRY_CHARS} characters")
        if text is not None and len(text) > ENTRY_CHARS:
            raise ValueError(f"one memory entry is at most {ENTRY_CHARS} characters (got {len(text)}/{ENTRY_CHARS})")
        if outline is not None:
            if not isinstance(outline, str) or len(outline) > ENTRY_CHARS:
                raise ValueError(f"memory outline must be a string of at most {ENTRY_CHARS} characters")
        if sealed_payload is not None:
            if not isinstance(sealed_payload, str) or len(sealed_payload) > ENTRY_CHARS:
                raise ValueError(f"memory sealed_payload must be a string of at most {ENTRY_CHARS} characters")
        is_delete = text is None and outline is None and sealed_payload is None
        eff_key = key
        eff_scope = scope
        eff_place = place
        eff_chat = chat
        if is_delete:
            ref_scope, ref_place, ref_chat, ref_key = parse_memory_address(key)
            if ref_scope is not None:
                if not is_private_trust:
                    if ref_scope == "chat" and chat is not None and str(chat).strip() and ref_chat != str(chat).strip():
                        raise AuthorityRefusalError("cannot remove another chat's memory entry from a shared room")
                    if ref_scope == "project" and place is not None and str(place).strip() and ref_place != str(place).strip():
                        raise AuthorityRefusalError("cannot remove another place's memory entry from a shared room")
                if scope is not None and _norm_memory_scope(scope) != ref_scope:
                    raise ValueError(f"canonical address {key!r} conflicts with scope={scope!r}")
                if ref_scope == "project" and place is not None and str(place).strip() and str(place).strip() != ref_place:
                    raise ValueError(f"canonical address {key!r} conflicts with place={place!r}")
                if ref_scope == "chat" and chat is not None and str(chat).strip() and str(chat).strip() != ref_chat:
                    raise ValueError(f"canonical address {key!r} conflicts with chat={chat!r}")
                eff_key = ref_key
                eff_scope = ref_scope
                if ref_scope == "project":
                    eff_place = ref_place
                elif ref_scope == "chat":
                    eff_chat = ref_chat
        with file_lock(self.directory / ".memory.lock"):
            state = read(self.directory / "memory" / ".state.json", {"revision": 0})
            idx = self._load_memory_index_unlocked()
            key_metas = self._index_metas_for_ref(idx, eff_key, archived=False)
            if not key_metas:
                healed, _ = self._disk_fallback_for_ref(
                    key if is_delete else eff_key,
                    scope=_norm_memory_scope(eff_scope) if eff_scope is not None else None,
                    place=eff_place,
                    chat=eff_chat,
                    include_archive=False,
                    locked=True,
                )
                if healed is not None:
                    idx = healed
                    key_metas = self._index_metas_for_ref(idx, eff_key, archived=False)
            if not is_private_trust:
                for row in key_metas:
                    if _entry_has_sealed_payload(row):
                        raise AuthorityRefusalError("cannot modify, downgrade, or remove a private/sealed memory from a shared room")
            changed_file = None
            removed_file = None
            deleted_row = None
            overwritten_row = None
            written_row = None
            before_bare_target = None
            if is_delete:
                search_metas = (
                    key_metas
                    if eff_scope is not None
                    else [
                        r for r in key_metas
                        if _entry_visible(r, chat=eff_chat, place=eff_place, private=is_private_trust)
                    ]
                )
                found_meta = self._find_entry_row(
                    search_metas,
                    eff_key,
                    scope=eff_scope if eff_scope is not None else None,
                    place=eff_place,
                    chat=eff_chat,
                )
                target_file = found_meta["file"] if found_meta is not None else (
                    _memory_file(eff_key, scope=_norm_memory_scope(eff_scope), place=eff_place, chat=eff_chat)
                    if eff_scope is not None
                    else None
                )
                self._check_entry_expected(
                    state,
                    filename=target_file,
                    key=eff_key,
                    expected=expected,
                    exists=(found_meta is not None),
                )
                if found_meta is None:
                    cur_rev = int(state.get("revision") or 0)
                    norm_del = _norm_memory_scope(eff_scope) if eff_scope is not None else None
                    pub_scope = ("global" if norm_del == "private" else norm_del) if norm_del is not None else None
                    if pub_scope == "chat" and eff_chat:
                        err = f"memory entry not found: {eff_key!r} (scope='chat', chat={eff_chat!r})"
                    elif pub_scope == "project" and eff_place:
                        err = f"memory entry not found: {eff_key!r} (scope='project', place={eff_place!r})"
                    elif pub_scope:
                        err = f"memory entry not found: {eff_key!r} (scope={pub_scope!r})"
                    else:
                        err = f"memory entry not found: {eff_key!r}"
                    if is_private_trust and key_metas:
                        other_addrs = sorted(canonical_address_for_row(r) for r in key_metas)
                        err += (
                            f"; active entries with this key exist at: {', '.join(other_addrs)} — "
                            "pass canonical key or matching scope/chat"
                        )
                    return {
                        "ok": False,
                        "schema": 1,
                        "revision": cur_rev,
                        "key": eff_key,
                        "file": None,
                        "deleted": False,
                        "not_found": True,
                        "error": err,
                    }
                deleted_row = dict(found_meta)
                (self.directory / "memory" / found_meta["file"]).unlink(missing_ok=True)
                removed_file = found_meta["file"]
                idx = self._mutate_index_unlocked(idx, del_active=removed_file)
            else:
                norm_scope = _norm_memory_scope(scope)
                if norm_scope == "project" and not str(place or "").strip():
                    raise ValueError("project memory requires a place")
                if norm_scope == "chat" and not str(chat or "").strip():
                    raise ValueError("chat memory requires a chat")
                found_meta = self._find_entry_row(key_metas, key, scope=norm_scope, place=place, chat=chat)
                found = None
                if found_meta is not None:
                    overwritten_row = dict(found_meta)
                    # Only read the existing `.md` file when merging omitted fields (outline/sealed/text).
                    if outline is None or sealed_payload is None or text is None:
                        existing_full, _ = self._read_single_entry(found_meta["file"], archived=False)
                        found = existing_full if existing_full is not None else found_meta
                    else:
                        found = found_meta
                else:
                    visible_before = [
                        r for r in key_metas
                        if _entry_visible(r, chat=chat, place=place, private=is_private_trust)
                    ]
                    before_bare_target = resolve_memory_ref(key, visible_before, place=place, chat=chat)
                filename = found_meta["file"] if found_meta is not None else _memory_file(key, scope=norm_scope, place=place, chat=chat)
                self._check_entry_expected(
                    state,
                    filename=filename,
                    key=key,
                    expected=expected,
                    exists=(found_meta is not None),
                )
                eff_outline = (
                    str(outline).strip()
                    if outline is not None
                    else (str(found.get("outline") or "").strip() if found is not None else "")
                )
                eff_sealed = (
                    str(sealed_payload)
                    if sealed_payload is not None
                    else (str(found.get("sealed_payload") or "") if found is not None else "")
                )
                eff_text = (
                    text
                    if text is not None
                    else (eff_outline or (str(found.get("text") or "") if found is not None else ""))
                )
                if visibility is not None:
                    eff_vis = _norm_memory_visibility(visibility)
                elif found is not None:
                    eff_vis = _norm_memory_visibility(found.get("visibility"))
                elif eff_sealed:
                    eff_vis = "private"
                else:
                    eff_vis = "shared"
                path = self.directory / "memory" / filename
                entry = {
                    "text": eff_text,
                    "source": source,
                    "updated": now_ts,
                    "recorded_at": eff_recorded_at,
                    "scope": norm_scope,
                    "visibility": eff_vis,
                    "file": filename,
                    **({"provenance": norm_prov} if norm_prov else {}),
                    **({"source_place": clean_src_place} if clean_src_place else {}),
                    **({"source_message_id": clean_src_msg} if clean_src_msg else {}),
                    **({"approved_by": clean_approved_by} if clean_approved_by else {}),
                    **({"approved_at": eff_approved_at} if eff_approved_at is not None else {}),
                    **({"outline": eff_outline} if eff_outline else {}),
                    **({"sealed_payload": eff_sealed} if eff_sealed else {}),
                    **({"place": str(place).strip()} if norm_scope == "project" else {}),
                    **({"chat": str(chat).strip()} if norm_scope == "chat" else {}),
                }
                path.parent.mkdir(exist_ok=True)
                atomic_write(path, _entry_text(key, entry))
                changed_file = filename
                written_row = {"key": key, **entry}
                idx = self._mutate_index_unlocked(idx, put_active=(filename, written_row))
            rev = self._bump_and_index(
                changed_key=None if is_delete else eff_key,
                removed_key=eff_key if is_delete else None,
                changed_file=changed_file,
                removed_file=removed_file,
                idx=idx,
            )
            res: dict = {
                "ok": True,
                "schema": 1,
                "revision": rev,
                "key": eff_key,
                **({"address": canonical_address_for_row(deleted_row)} if deleted_row is not None else {}),
                "file": changed_file or removed_file,
                "deleted": bool(is_delete),
            }
            mount_index = self._current_mount_index()
            if is_delete and deleted_row is not None and mount_index:
                pref_refs, bare_refs = _bt_refs_for_entry(
                    mount_index,
                    deleted_row["key"],
                    scope=deleted_row.get("scope", "private"),
                    place=deleted_row.get("place"),
                    chat=deleted_row.get("chat"),
                )
                rem_metas = self._index_metas_for_ref(idx, deleted_row["key"], archived=False)
                if not rem_metas and bare_refs:
                    healed, _ = self._disk_fallback_for_ref(
                        deleted_row["key"],
                        place=place,
                        chat=chat,
                        include_archive=False,
                        locked=True,
                    )
                    if healed is not None:
                        idx = healed
                        rem_metas = self._index_metas_for_ref(idx, deleted_row["key"], archived=False)
                remaining_visible = [
                    r for r in rem_metas
                    if _entry_visible(r, chat=chat, place=place, private=is_private_trust)
                ]
                fallback_row = resolve_memory_ref(deleted_row["key"], remaining_visible, place=place, chat=chat)
                dangling: list[dict] = list(pref_refs)
                retargeted: list[dict] = []
                old_addr = canonical_address_for_row(deleted_row)
                if fallback_row is None:
                    dangling.extend(bare_refs)
                else:
                    new_addr = canonical_address_for_row(fallback_row)
                    for ref in bare_refs:
                        retargeted.append({
                            **ref,
                            "key": deleted_row["key"],
                            "from_address": old_addr,
                            "to_address": new_addr,
                            "old_target": old_addr,
                            "new_target": new_addr,
                        })
                if dangling:
                    res["dangling_bt_refs"] = dangling
                if retargeted:
                    res["retargeted_bt_refs"] = retargeted
                    res["rebound_bt_refs"] = [
                        {
                            "node": r["node"],
                            "enabled": r["enabled"],
                            "key": r["key"],
                            "from_address": r["from_address"],
                            "to_address": r["to_address"],
                        }
                        for r in retargeted
                    ]
            elif not is_delete and written_row is not None and mount_index:
                pref_refs, bare_refs = _bt_refs_for_entry(
                    mount_index,
                    written_row["key"],
                    scope=written_row.get("scope", "private"),
                    place=written_row.get("place"),
                    chat=written_row.get("chat"),
                )
                if overwritten_row is not None:
                    mounted = [*pref_refs, *bare_refs]
                    if mounted:
                        res["mounted_by_bt_nodes"] = mounted
                elif before_bare_target is not None and bare_refs:
                    old_addr = canonical_address_for_row(before_bare_target)
                    new_addr = canonical_address_for_row(written_row)
                    old_prio = MEMORY_RESOLUTION_PRIORITY.get(_norm_memory_scope(before_bare_target.get("scope", "private")), 0)
                    new_prio = MEMORY_RESOLUTION_PRIORITY.get(_norm_memory_scope(written_row.get("scope", "private")), 0)
                    if new_addr != old_addr and new_prio >= old_prio:
                        shadowed = [
                            {
                                **ref,
                                "key": written_row["key"],
                                "from_address": old_addr,
                                "to_address": new_addr,
                                "old_target": old_addr,
                                "new_target": new_addr,
                            }
                            for ref in bare_refs
                        ]
                        res["shadowed_bt_refs"] = shadowed
                        res["rebound_bt_refs"] = [
                            {
                                "node": r["node"],
                                "enabled": r["enabled"],
                                "key": r["key"],
                                "from_address": r["from_address"],
                                "to_address": r["to_address"],
                            }
                            for r in shadowed
                        ]
            return res

    def move_memory(
        self,
        key: str,
        *,
        to_scope: str,
        from_scope: str | None = None,
        from_place: str | None = None,
        from_chat: str | None = None,
        to_place: str | None = None,
        to_chat: str | None = None,
        expected: int | None = None,
        trust: str = "private_owner",
        now: float | None = None,
        on_moved=None,
    ) -> dict:
        """Atomically move an active memory entry to a different scope/target inside `.memory.lock`.

        Preserves `key`, `text`, `visibility`, `provenance`, `recorded_at`, `outline`,
        `sealed_payload`, `source`, `source_place`, `source_message_id`, `approved_by`, and
        `approved_at` byte-for-byte. Enforces all L4 boundaries identically to `remember()`.
        If `on_moved(old_aliases, new_address)` is provided, it runs inside `.memory.lock` right
        after the file move (and rolls back the moved file cleanly if `on_moved` raises) so
        prefixed BT pointers are rewritten atomically without breaking any pointer.
        """
        if not isinstance(key, str) or not key.strip():
            raise ValueError("memory key must be 1-160 characters")
        raw_key = key.strip()
        ref_scope, ref_place, ref_chat, ref_key = parse_memory_address(raw_key)
        clean_key = ref_key if ref_scope is not None else raw_key
        if not clean_key or len(clean_key) > 160 or len(raw_key) > 320:
            raise ValueError("memory key must be 1-160 characters")
        norm_to = _norm_memory_scope(to_scope)
        if norm_to == "project" and not str(to_place or "").strip():
            raise ValueError("project memory requires a place")
        if norm_to == "chat" and not str(to_chat or "").strip():
            raise ValueError("chat memory requires a chat")
        norm_from = _norm_memory_scope(from_scope) if from_scope is not None else None
        clean_trust = str(trust or "private_owner").strip()
        is_private_trust = clean_trust == "private_owner"
        if ref_scope is not None:
            if not is_private_trust:
                if ref_scope == "chat" and from_chat is not None and str(from_chat).strip() and ref_chat != str(from_chat).strip():
                    raise AuthorityRefusalError("cannot move another chat's memory entry from a shared room")
                if ref_scope == "project" and from_place is not None and str(from_place).strip() and ref_place != str(from_place).strip():
                    raise AuthorityRefusalError("cannot move another place's memory entry from a shared room")
            if norm_from is not None and norm_from != ref_scope:
                raise ValueError(f"canonical address {raw_key!r} conflicts with from_scope={from_scope!r}")
            if ref_scope == "project" and from_place is not None and str(from_place).strip() and str(from_place).strip() != ref_place:
                raise ValueError(f"canonical address {raw_key!r} conflicts with from_place={from_place!r}")
            if ref_scope == "chat" and from_chat is not None and str(from_chat).strip() and str(from_chat).strip() != ref_chat:
                raise ValueError(f"canonical address {raw_key!r} conflicts with from_chat={from_chat!r}")
            norm_from = ref_scope
            if ref_scope == "project":
                from_place = ref_place
            elif ref_scope == "chat":
                from_chat = ref_chat
        now_ts = float(now if now is not None else time.time())
        clean_to_place = str(to_place).strip() if norm_to == "project" else None
        clean_to_chat = str(to_chat).strip() if norm_to == "chat" else None

        with file_lock(self.directory / ".memory.lock"):
            state = read(self.directory / "memory" / ".state.json", {"revision": 0})
            idx = self._load_memory_index_unlocked()
            key_metas = self._index_metas_for_ref(idx, clean_key, archived=False)
            if not key_metas:
                healed, _ = self._disk_fallback_for_ref(
                    raw_key if ref_scope is not None else clean_key,
                    scope=norm_from,
                    place=from_place,
                    chat=from_chat,
                    include_archive=False,
                    locked=True,
                )
                if healed is not None:
                    idx = healed
                    key_metas = self._index_metas_for_ref(idx, clean_key, archived=False)
            if not is_private_trust:
                for row in key_metas:
                    if _entry_has_sealed_payload(row):
                        raise AuthorityRefusalError(
                            "cannot move, modify, or downgrade a private/sealed memory from a shared room"
                        )
            if norm_from is not None:
                found_meta = self._find_entry_row(key_metas, clean_key, scope=norm_from, place=from_place, chat=from_chat)
            else:
                visible_matches = [
                    r for r in key_metas
                    if _entry_visible(r, chat=from_chat, place=from_place, private=is_private_trust)
                ]
                if len(visible_matches) == 1:
                    found_meta = visible_matches[0]
                elif len(visible_matches) > 1:
                    cands = ", ".join(sorted(canonical_address_for_row(r) for r in visible_matches))
                    raise ValueError(
                        f"ambiguous memory move for {clean_key!r}: multiple active entries match ({cands}); "
                        "specify from_scope"
                    )
                else:
                    found_meta = None
            if found_meta is None:
                pub_from = ("global" if norm_from == "private" else norm_from) if norm_from is not None else None
                err = f"no active memory {clean_key!r}"
                if pub_from == "chat" and from_chat:
                    err += f" in scope 'chat' (chat={from_chat!r})"
                elif pub_from == "project" and from_place:
                    err += f" in scope 'project' (place={from_place!r})"
                elif pub_from:
                    err += f" in scope {pub_from!r}"
                if is_private_trust and key_metas:
                    other_addrs = sorted(canonical_address_for_row(r) for r in key_metas)
                    err += (
                        f"; active entries with this key exist at: {', '.join(other_addrs)} — "
                        "pass canonical key or matching from_scope/from_chat"
                    )
                raise ValueError(err)
            found, _ = self._read_single_entry(found_meta["file"], archived=False)
            if found is None:
                raise ValueError(
                    f"no active memory {clean_key!r}" + (f" in scope {from_scope!r}" if from_scope else "")
                )
            if not is_private_trust and _entry_has_sealed_payload(found):
                raise AuthorityRefusalError(
                    "cannot move, modify, or downgrade a private/sealed memory from a shared room"
                )
            self._check_entry_expected(
                state,
                filename=found["file"],
                key=clean_key,
                expected=expected,
                exists=True,
            )
            eff_text = str(found.get("text") or "")
            if len(eff_text) > ENTRY_CHARS:
                raise ValueError(f"one memory entry is at most {ENTRY_CHARS} characters (got {len(eff_text)}/{ENTRY_CHARS})")
            src_scope = _norm_memory_scope(found.get("scope", "private"))
            old_address = canonical_address_for_row(found)
            new_address = format_memory_address(clean_key, scope=norm_to, place=clean_to_place, chat=clean_to_chat)
            old_aliases = _memory_ref_aliases(
                clean_key, scope=src_scope, place=found.get("place"), chat=found.get("chat")
            )
            if old_address == new_address:
                return {
                    "ok": True,
                    "moved": False,
                    "noop": True,
                    "key": clean_key,
                    "from_scope": "global" if src_scope == "private" else src_scope,
                    "to_scope": "global" if norm_to == "private" else norm_to,
                    "old_address": old_address,
                    "new_address": new_address,
                    "file": found["file"],
                    "visibility": _norm_memory_visibility(found.get("visibility")),
                    "rewritten_bt_nodes": [],
                }
            existing_target = self._find_entry_row(
                key_metas, clean_key, scope=norm_to, place=clean_to_place, chat=clean_to_chat
            )
            if existing_target is not None:
                raise ValueError(
                    f"target address {new_address!r} already exists; forget or merge it before moving {old_address!r}"
                )
            old_filename = found["file"]
            new_filename = _memory_file(clean_key, scope=norm_to, place=clean_to_place, chat=clean_to_chat)
            orig_recorded_at = (
                float(found["recorded_at"])
                if isinstance(found.get("recorded_at"), (int, float)) and not isinstance(found.get("recorded_at"), bool)
                else (
                    float(found["updated"])
                    if isinstance(found.get("updated"), (int, float)) and not isinstance(found.get("updated"), bool)
                    else now_ts
                )
            )
            moved_entry = {
                "text": eff_text,
                "source": found.get("source") or "move",
                "updated": now_ts,
                "recorded_at": orig_recorded_at,
                "scope": norm_to,
                "visibility": _norm_memory_visibility(found.get("visibility")),
                "file": new_filename,
                **({"provenance": found["provenance"]} if found.get("provenance") else {}),
                **({"source_place": found["source_place"]} if found.get("source_place") else {}),
                **({"source_message_id": found["source_message_id"]} if found.get("source_message_id") else {}),
                **({"approved_by": found["approved_by"]} if found.get("approved_by") else {}),
                **({"approved_at": float(found["approved_at"])} if isinstance(found.get("approved_at"), (int, float)) else {}),
                **({"outline": found["outline"]} if found.get("outline") else {}),
                **({"sealed_payload": found["sealed_payload"]} if found.get("sealed_payload") else {}),
                **({"place": clean_to_place} if norm_to == "project" and clean_to_place else {}),
                **({"chat": clean_to_chat} if norm_to == "chat" and clean_to_chat else {}),
            }
            mem_dir = self.directory / "memory"
            mem_dir.mkdir(exist_ok=True)
            old_path = mem_dir / old_filename
            new_path = mem_dir / new_filename
            old_raw = old_path.read_text(encoding="utf-8", errors="replace") if old_path.is_file() else _entry_text(clean_key, found)
            atomic_write(new_path, _entry_text(clean_key, moved_entry))
            if new_filename != old_filename:
                old_path.unlink(missing_ok=True)
            rewritten_bt_nodes: list[dict] = []
            if callable(on_moved):
                try:
                    rewritten_bt_nodes = list(on_moved(old_aliases, new_address) or ())
                except Exception:
                    # Roll back the file move atomically inside the same lock if BT rewrite fails.
                    atomic_write(old_path, old_raw)
                    if new_filename != old_filename:
                        new_path.unlink(missing_ok=True)
                    raise
            # Best-effort usage record migration to new filename.
            if new_filename != old_filename:
                try:
                    usage_path = mem_dir / ".usage.json"
                    with file_lock(self.directory / ".memory-usage.lock"):
                        usage = self.memory_usage()
                        entries = usage["entries"]
                        if old_filename in entries:
                            entries[new_filename] = entries.pop(old_filename)
                            save(usage_path, {"since": usage["since"], "entries": entries})
                except Exception:
                    pass
            idx = self._mutate_index_unlocked(
                idx,
                del_active=(old_filename if new_filename != old_filename else None),
                put_active=(new_filename, {"key": clean_key, **moved_entry}),
            )
            self._bump_and_index(
                changed_key=clean_key,
                changed_file=new_filename,
                removed_file=(old_filename if new_filename != old_filename else None),
                idx=idx,
            )
            return {
                "ok": True,
                "moved": True,
                "key": clean_key,
                "from_scope": "global" if src_scope == "private" else src_scope,
                "to_scope": "global" if norm_to == "private" else norm_to,
                "old_address": old_address,
                "new_address": new_address,
                "old_file": old_filename,
                "file": new_filename,
                "visibility": moved_entry["visibility"],
                **({"provenance": moved_entry["provenance"]} if moved_entry.get("provenance") else {}),
                "recorded_at": moved_entry["recorded_at"],
                "rewritten_bt_nodes": rewritten_bt_nodes,
            }

    def propose_memory(
        self,
        key: str,
        text: str,
        *,
        source: str,
        scope: str = "private",
        place: str | None = None,
        chat: str | None = None,
        visibility: str | None = None,
        provenance: str = "peer",
        recorded_at: float | None = None,
        source_place: str | None = None,
        source_message_id: str | None = None,
        trust: str = "local_commons",
        now: float | None = None,
    ) -> dict:
        """Queue a candidate memory entry in `memory/proposed/` (`status='proposed'`).

        Proposed entries NEVER enter active hot prompts until explicitly promoted via
        `promote_proposed_memory()` in clean private owner context."""
        if not isinstance(key, str) or not key.strip() or len(key) > 160:
            raise ValueError("memory key must be 1-160 characters")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("proposed memory requires non-empty text")
        if len(text) > ENTRY_CHARS:
            raise ValueError(f"one memory entry is at most {ENTRY_CHARS} characters (got {len(text)}/{ENTRY_CHARS})")
        clean_trust = str(trust or "local_commons").strip()
        is_private_trust = clean_trust == "private_owner"
        if not is_private_trust and str(visibility or "").strip().lower() == "private":
            raise ValueError("cannot propose visibility='private' memory outside private_owner trust")
        norm_scope = _norm_memory_scope(scope)
        eff_vis = _norm_memory_visibility(visibility) if visibility is not None else "shared"
        norm_prov = _norm_memory_provenance(provenance) or "peer"
        now_ts = float(now if now is not None else time.time())
        eff_rec_at = float(recorded_at if recorded_at is not None else now_ts)
        clean_src_place = str(source_place or "").strip() or None
        clean_src_msg = str(source_message_id or "").strip() or None
        with file_lock(self.directory / ".memory.lock"):
            proposed_dir = self.directory / "memory" / "proposed"
            proposed_dir.mkdir(parents=True, exist_ok=True)
            filename = _memory_file(key, scope=norm_scope, place=place, chat=chat)
            entry = {
                "text": text,
                "status": "proposed",
                "source": source,
                "updated": now_ts,
                "recorded_at": eff_rec_at,
                "provenance": norm_prov,
                "scope": norm_scope,
                "visibility": eff_vis,
                "file": filename,
                **({"source_place": clean_src_place} if clean_src_place else {}),
                **({"source_message_id": clean_src_msg} if clean_src_msg else {}),
                **({"place": str(place).strip()} if norm_scope == "project" and place else {}),
                **({"chat": str(chat).strip()} if norm_scope == "chat" and chat else {}),
            }
            atomic_write(proposed_dir / filename, _entry_text(key, entry))
        return {
            "ok": True,
            "proposed": True,
            "status": "proposed",
            "key": key,
            "scope": "global" if norm_scope == "private" else norm_scope,
            "visibility": eff_vis,
            "provenance": norm_prov,
            "recorded_at": eff_rec_at,
            **({"source_place": clean_src_place} if clean_src_place else {}),
            **({"source_message_id": clean_src_msg} if clean_src_msg else {}),
            "text": text,
        }

    def list_proposed_memories(self) -> list[dict]:
        """List all queued `status='proposed'` memory candidates (newest first)."""
        rows = sorted(
            self._all_proposed_entries(),
            key=lambda r: float(r.get("recorded_at") or r.get("updated") or 0.0),
            reverse=True,
        )
        out = []
        for r in rows:
            out.append({
                "key": r["key"],
                "scope": "global" if r.get("scope") == "private" else r.get("scope", "global"),
                "visibility": r.get("visibility", "shared"),
                "status": "proposed",
                "text": r.get("text") or "",
                **({"provenance": r["provenance"]} if r.get("provenance") else {}),
                **({"recorded_at": r["recorded_at"]} if r.get("recorded_at") is not None else {}),
                **({"source": r["source"]} if r.get("source") else {}),
                **({"source_place": r["source_place"]} if r.get("source_place") else {}),
                **({"source_message_id": r["source_message_id"]} if r.get("source_message_id") else {}),
                **({"place": r["place"]} if r.get("place") else {}),
                **({"chat": r["chat"]} if r.get("chat") else {}),
                "updated": r.get("updated"),
            })
        return out

    def promote_proposed_memory(
        self,
        key: str,
        *,
        approved_by: str,
        now: float | None = None,
        scope: str | None = None,
        place: str | None = None,
        chat: str | None = None,
    ) -> dict:
        """Promote a queued `proposed` memory into active memory with host-stamped `approved_by`/`approved_at`."""
        clean_key = str(key or "").strip()
        if not clean_key:
            raise ValueError("promote requires a non-empty memory key")
        clean_approver = str(approved_by or "").strip()
        if not clean_approver:
            raise ValueError("promote requires approved_by")
        ts = float(now if now is not None else time.time())
        with file_lock(self.directory / ".memory.lock"):
            proposed = self._all_proposed_entries()
            found = self._find_entry_row(
                proposed,
                clean_key,
                scope=_norm_memory_scope(scope) if scope is not None else None,
                place=place,
                chat=chat,
            )
            if found is None:
                matches = [r for r in proposed if r.get("key") == clean_key]
                found = matches[0] if len(matches) == 1 else None
            if found is None:
                raise ValueError(f"no proposed memory {clean_key!r}")
            eff_scope = _norm_memory_scope(scope) if scope is not None else found.get("scope", "private")
            eff_place = str(place or found.get("place") or "").strip() or None
            eff_chat = str(chat or found.get("chat") or "").strip() or None
            if eff_scope == "project" and not eff_place:
                eff_scope = "private"
            if eff_scope == "chat" and not eff_chat:
                eff_scope = "private"
            idx = self._load_memory_index_unlocked()
            key_metas = self._index_metas_for_ref(idx, clean_key, archived=False)
            active_found = self._find_entry_row(key_metas, clean_key, scope=eff_scope, place=eff_place, chat=eff_chat)
            filename = (
                active_found["file"]
                if active_found is not None
                else _memory_file(clean_key, scope=eff_scope, place=eff_place, chat=eff_chat)
            )
            eff_text = str(found.get("text") or "")
            if len(eff_text) > ENTRY_CHARS:
                raise ValueError(f"one memory entry is at most {ENTRY_CHARS} characters (got {len(eff_text)}/{ENTRY_CHARS})")
            orig_recorded_at = (
                float(found["recorded_at"])
                if isinstance(found.get("recorded_at"), (int, float)) and not isinstance(found.get("recorded_at"), bool)
                else (
                    float(found["updated"])
                    if isinstance(found.get("updated"), (int, float)) and not isinstance(found.get("updated"), bool)
                    else ts
                )
            )
            entry = {
                "text": eff_text,
                "source": found.get("source") or clean_approver,
                "updated": ts,
                "recorded_at": orig_recorded_at,
                "scope": eff_scope,
                "visibility": _norm_memory_visibility(found.get("visibility")),
                "file": filename,
                "approved_by": clean_approver,
                "approved_at": ts,
                **({"provenance": found["provenance"]} if found.get("provenance") else {}),
                **({"source_place": found["source_place"]} if found.get("source_place") else {}),
                **({"source_message_id": found["source_message_id"]} if found.get("source_message_id") else {}),
                **({"place": eff_place} if eff_scope == "project" and eff_place else {}),
                **({"chat": eff_chat} if eff_scope == "chat" and eff_chat else {}),
            }
            path = self.directory / "memory" / filename
            path.parent.mkdir(exist_ok=True)
            atomic_write(path, _entry_text(clean_key, entry))
            (self.directory / "memory" / "proposed" / found["file"]).unlink(missing_ok=True)
            idx = self._mutate_index_unlocked(idx, put_active=(filename, {"key": clean_key, **entry}))
            self._bump_and_index(changed_key=clean_key, changed_file=filename, idx=idx)
        return {
            "ok": True,
            "promoted": True,
            "key": clean_key,
            "scope": "global" if eff_scope == "private" else eff_scope,
            "approved_by": clean_approver,
            "approved_at": ts,
            **({"provenance": entry["provenance"]} if entry.get("provenance") else {}),
            "recorded_at": entry["recorded_at"],
            "text": eff_text,
        }

    def discard_proposed_memory(
        self,
        key: str,
        *,
        discarded_by: str,
        now: float | None = None,
        scope: str | None = None,
        place: str | None = None,
        chat: str | None = None,
    ) -> dict:
        """Discard a queued `proposed` memory without promoting it into active memory."""
        clean_key = str(key or "").strip()
        if not clean_key:
            raise ValueError("discard requires a non-empty memory key")
        clean_discarder = str(discarded_by or "").strip()
        if not clean_discarder:
            raise ValueError("discard requires discarded_by")
        ts = float(now if now is not None else time.time())
        with file_lock(self.directory / ".memory.lock"):
            proposed = self._all_proposed_entries()
            found = self._find_entry_row(
                proposed,
                clean_key,
                scope=_norm_memory_scope(scope) if scope is not None else None,
                place=place,
                chat=chat,
            )
            if found is None:
                matches = [r for r in proposed if r.get("key") == clean_key]
                found = matches[0] if len(matches) == 1 else None
            if found is None:
                raise ValueError(f"no proposed memory {clean_key!r}")
            (self.directory / "memory" / "proposed" / found["file"]).unlink(missing_ok=True)
        return {
            "ok": True,
            "discarded": True,
            "key": clean_key,
            "discarded_by": clean_discarder,
            "discarded_at": ts,
        }

    def memory_entry(self, key: str, *, scope: str | None = None, place: str | None = None, chat: str | None = None) -> dict | None:
        """O(1) read-only lookup of a single active memory entry matching `(key, scope, place, chat)`
        via `memory/.index.json` (with exact-file disk fallback on index miss)."""
        norm_scope = _norm_memory_scope(scope) if scope is not None else None
        idx = self.load_memory_index()
        metas = self._index_metas_for_ref(idx, key, scope=norm_scope, place=place, chat=chat, archived=False)
        if not metas:
            healed, _ = self._disk_fallback_for_ref(
                key, scope=norm_scope, place=place, chat=chat, include_archive=False
            )
            if healed is not None:
                idx = healed
                metas = self._index_metas_for_ref(idx, key, scope=norm_scope, place=place, chat=chat, archived=False)
        found_meta = self._find_entry_row(metas, key, scope=norm_scope, place=place, chat=chat)
        if found_meta is None:
            return None
        row, err = self._read_single_entry(found_meta["file"], archived=False)
        if err == "missing":
            idx = self.self_heal_memory_index(reason=f"memory_entry_missing:{key}")
            metas = self._index_metas_for_ref(idx, key, scope=norm_scope, place=place, chat=chat, archived=False)
            found_meta = self._find_entry_row(metas, key, scope=norm_scope, place=place, chat=chat)
            if found_meta is None:
                return None
            row, _ = self._read_single_entry(found_meta["file"], archived=False)
        return dict(row) if row is not None else None

    def restore_memory_entry(
        self,
        key: str,
        before_entry: dict | None,
        *,
        scope: str = "private",
        place: str | None = None,
        chat: str | None = None,
    ) -> dict | None:
        """Atomically restore (or remove when `before_entry is None`) a single active memory entry
        with read-back verification (I6 ConsolidationBatch surgical rollback)."""
        norm_scope = _norm_memory_scope(scope)
        with file_lock(self.directory / ".memory.lock"):
            idx = self._load_memory_index_unlocked()
            key_metas = self._index_metas_for_ref(idx, key, archived=False)
            found = self._find_entry_row(key_metas, key, scope=norm_scope, place=place, chat=chat)
            changed_file = None
            removed_file = None
            if before_entry is None:
                if found is not None:
                    (self.directory / "memory" / found["file"]).unlink(missing_ok=True)
                    removed_file = found["file"]
                    idx = self._mutate_index_unlocked(idx, del_active=removed_file)
                self._bump_and_index(removed_key=key, removed_file=removed_file, idx=idx)
                check_fn = removed_file or _memory_file(key, scope=norm_scope, place=place, chat=chat)
                verify, _ = self._read_single_entry(check_fn, archived=False)
                if verify is not None:
                    raise RuntimeError(f"memory rollback read-back mismatch: {key!r} still exists")
                return None

            eff_scope = _norm_memory_scope(before_entry.get("scope") or norm_scope)
            eff_place = before_entry.get("place") if eff_scope == "project" else None
            eff_chat = before_entry.get("chat") if eff_scope == "chat" else None
            eff_vis = _norm_memory_visibility(before_entry.get("visibility", "shared"))
            eff_text = str(before_entry.get("text") or "")
            eff_source = str(before_entry.get("source") or "rollback")
            raw_fname = str(
                before_entry.get("file")
                or (found["file"] if found is not None else "")
                or _memory_file(key, scope=eff_scope, place=eff_place, chat=eff_chat)
            )
            filename = Path(raw_fname).name
            if (
                not filename
                or filename != raw_fname
                or not filename.endswith(".md")
                or filename.startswith(".")
                or "/" in raw_fname
                or "\\" in raw_fname
            ):
                raise ValueError(f"invalid rollback memory filename {raw_fname!r}")
            mem_root = (self.directory / "memory").resolve()
            path = (mem_root / filename).resolve()
            if path.parent != mem_root:
                raise ValueError(f"memory rollback path escaped identity memory dir: {raw_fname!r}")
            old_removed = None
            if found is not None and found["file"] != filename:
                (self.directory / "memory" / found["file"]).unlink(missing_ok=True)
                old_removed = found["file"]
            entry = {
                "text": eff_text,
                "source": eff_source,
                "updated": float(before_entry.get("updated") or time.time()),
                "scope": eff_scope,
                "visibility": eff_vis,
                "file": filename,
                **({"outline": str(before_entry["outline"]).strip()} if str(before_entry.get("outline") or "").strip() else {}),
                **({"sealed_payload": str(before_entry["sealed_payload"])} if str(before_entry.get("sealed_payload") or "") else {}),
                **({"place": str(eff_place).strip()} if eff_scope == "project" and eff_place else {}),
                **({"chat": str(eff_chat).strip()} if eff_scope == "chat" and eff_chat else {}),
            }
            path.parent.mkdir(exist_ok=True)
            atomic_write(path, _entry_text(key, entry))
            changed_file = filename
            idx = self._mutate_index_unlocked(
                idx,
                del_active=old_removed,
                put_active=(filename, {"key": key, **entry}),
            )
            self._bump_and_index(changed_key=key, changed_file=changed_file, removed_file=old_removed, idx=idx)
            verify, _ = self._read_single_entry(filename, archived=False)
            if verify is None or str(verify.get("text") or "") != eff_text or str(verify.get("source") or "") != eff_source:
                raise RuntimeError(f"memory rollback read-back mismatch for {key!r}")
            return dict(verify)

    def archive_memory(
        self,
        key=None,
        *,
        expected=None,
        scope=None,
        place=None,
        chat=None,
        reason="archived",
        file=None,
        mount_index=None,
    ) -> dict:
        """Move an active memory entry into memory/archive/ (recoverable and still searchable via recall).
        Never detaches Behavior Tree pointers; returns `archived_bt_refs` listing mounted BT nodes."""
        with file_lock(self.directory / ".memory.lock"):
            state = read(self.directory / "memory" / ".state.json", {"revision": 0})
            idx = self._load_memory_index_unlocked()
            if file:
                found_meta = idx["entries"].get(str(file))
                if found_meta is None and (self.directory / "memory" / str(file)).is_file():
                    idx = self._rebuild_memory_index_unlocked(reason=f"archive_fallback:{file}")
                    found_meta = idx["entries"].get(str(file))
            else:
                key_metas = self._index_metas_for_ref(idx, str(key or ""), archived=False)
                if not key_metas and key:
                    healed, _ = self._disk_fallback_for_ref(
                        str(key), scope=scope, place=place, chat=chat, include_archive=False, locked=True
                    )
                    if healed is not None:
                        idx = healed
                        key_metas = self._index_metas_for_ref(idx, str(key), archived=False)
                found_meta = self._find_entry_row(key_metas, key, scope=scope, place=place, chat=chat)
            if found_meta is None:
                raise ValueError(f"no active memory {key or file!r}")
            found, _ = self._read_single_entry(found_meta["file"], archived=False)
            if found is None:
                raise ValueError(f"no active memory {key or file!r}")
            self._check_entry_expected(
                state,
                filename=found["file"],
                key=found.get("key"),
                expected=expected,
                exists=True,
            )
            src = self.directory / "memory" / found["file"]
            arch_dir = self.directory / "memory" / "archive"
            arch_dir.mkdir(parents=True, exist_ok=True)
            archived_entry = {**found, "archived_at": time.time(), "archive_reason": str(reason or "archived")}
            atomic_write(arch_dir / found["file"], _entry_text(found["key"], archived_entry))
            src.unlink(missing_ok=True)
            idx = self._mutate_index_unlocked(
                idx,
                del_active=found["file"],
                put_archived=(found["file"], archived_entry),
            )
            rev = self._bump_and_index(removed_key=found.get("key"), removed_file=found["file"], idx=idx)
            res: dict = {"schema": 1, "revision": rev, "key": found["key"], "file": found["file"], "archived": True}
            m_idx = self._current_mount_index(mount_index)
            pref_refs, bare_refs = _bt_refs_for_entry(
                m_idx,
                found["key"],
                scope=found.get("scope", "private"),
                place=found.get("place"),
                chat=found.get("chat"),
            )
            res["archived_bt_refs"] = [*pref_refs, *bare_refs]
            return res

    def restore_memory(
        self,
        key=None,
        *,
        expected=None,
        scope=None,
        place=None,
        chat=None,
        file=None,
        mount_index=None,
    ) -> dict:
        """Restore an archived memory entry from memory/archive/ back into active memory/.
        Returns `reattached_bt_refs` listing Behavior Tree nodes now reconnected to the restored entry."""
        with file_lock(self.directory / ".memory.lock"):
            state = read(self.directory / "memory" / ".state.json", {"revision": 0})
            idx = self._load_memory_index_unlocked()
            if file:
                found_meta = idx["archived"].get(str(file))
                if found_meta is None and (self.directory / "memory" / "archive" / str(file)).is_file():
                    idx = self._rebuild_memory_index_unlocked(reason=f"restore_fallback:{file}")
                    found_meta = idx["archived"].get(str(file))
            else:
                arch_metas = self._index_metas_for_ref(idx, str(key or ""), archived=True)
                if not arch_metas and key:
                    healed, _ = self._disk_fallback_for_ref(
                        str(key), scope=scope, place=place, chat=chat, include_archive=True, locked=True
                    )
                    if healed is not None:
                        idx = healed
                        arch_metas = self._index_metas_for_ref(idx, str(key), archived=True)
                found_meta = self._find_entry_row(arch_metas, key, scope=scope, place=place, chat=chat)
            if found_meta is None:
                raise ValueError(f"no archived memory {key or file!r}")
            found, _ = self._read_single_entry(found_meta["file"], archived=True)
            if found is None:
                raise ValueError(f"no archived memory {key or file!r}")
            self._check_entry_expected(
                state,
                filename=found["file"],
                key=found.get("key"),
                expected=expected,
                exists=True,
            )
            restored = {k: v for k, v in found.items() if k not in ("key", "tier", "archived_at", "archive_reason")}
            restored["updated"] = time.time()
            atomic_write(self.directory / "memory" / found["file"], _entry_text(found["key"], restored))
            (self.directory / "memory" / "archive" / found["file"]).unlink(missing_ok=True)
            idx = self._mutate_index_unlocked(
                idx,
                del_archived=found["file"],
                put_active=(found["file"], {"key": found["key"], **restored}),
            )
            rev = self._bump_and_index(changed_key=found.get("key"), changed_file=found["file"], idx=idx)
            res: dict = {"schema": 1, "revision": rev, "key": found["key"], "file": found["file"], "restored": True}
            m_idx = self._current_mount_index(mount_index)
            pref_refs, bare_refs = _bt_refs_for_entry(
                m_idx,
                found["key"],
                scope=found.get("scope", "private"),
                place=found.get("place"),
                chat=found.get("chat"),
            )
            res["reattached_bt_refs"] = [*pref_refs, *bare_refs]
            return res

    def save_memory_file(self, filename, raw_text, *, scope=None, place=None, chat=None, visibility=None, source="owner") -> dict:
        """Validated single gateway for UI/file edits to memory/*.md (enforces ENTRY_CHARS & frontmatter)."""
        name = Path(str(filename or "")).name
        if not name or not name.endswith(".md") or name.startswith("."):
            raise ValueError(f"invalid memory file {filename!r}")
        raw = str(raw_text or "")
        parsed = _parse_entry(raw)
        if parsed is not None:
            key = str(parsed["key"]).strip()
            body = parsed["text"]
            eff_scope = _norm_memory_scope(scope if scope is not None else parsed.get("scope", "private"))
            eff_place = place if place is not None else parsed.get("place")
            eff_chat = chat if chat is not None else parsed.get("chat")
            eff_vis = _norm_memory_visibility(visibility if visibility is not None else parsed.get("visibility", "shared"))
            eff_source = parsed.get("source") or source
        else:
            key = Path(name).stem.strip() or "note"
            body = raw.rstrip("\n")
            eff_scope = _norm_memory_scope(scope or "private")
            eff_place = place
            eff_chat = chat
            eff_vis = _norm_memory_visibility(visibility)
            eff_source = source
        if not key or len(key) > 160:
            raise ValueError("memory key must be 1-160 characters")
        if len(body) > ENTRY_CHARS:
            raise ValueError(f"one memory entry is at most {ENTRY_CHARS} characters (got {len(body)}/{ENTRY_CHARS})")
        if eff_scope == "project" and not str(eff_place or "").strip():
            raise ValueError("project memory requires a place")
        if eff_scope == "chat" and not str(eff_chat or "").strip():
            raise ValueError("chat memory requires a chat")
        with file_lock(self.directory / ".memory.lock"):
            idx = self._load_memory_index_unlocked()
            entry = {
                "text": body,
                "source": eff_source,
                "updated": time.time(),
                "scope": eff_scope,
                "visibility": eff_vis,
                **({"place": str(eff_place).strip()} if eff_scope == "project" else {}),
                **({"chat": str(eff_chat).strip()} if eff_scope == "chat" else {}),
            }
            mem_dir = self.directory / "memory"
            mem_dir.mkdir(exist_ok=True)
            atomic_write(mem_dir / name, _entry_text(key, entry))
            idx = self._mutate_index_unlocked(idx, put_active=(name, {"key": key, **entry}))
            self._bump_and_index(changed_key=key, changed_file=name, idx=idx)
            return {"file": name, "key": key, "scope": eff_scope, "visibility": eff_vis, "place": entry.get("place")}

    def delete_memory_file(self, filename, *, archived=False, mount_index=None) -> dict:
        name = Path(str(filename or "")).name
        if not name or not name.endswith(".md") or name.startswith("."):
            raise ValueError(f"invalid memory file {filename!r}")
        with file_lock(self.directory / ".memory.lock"):
            idx = self._load_memory_index_unlocked()
            folder = self.directory / "memory" / "archive" if archived else self.directory / "memory"
            deleted_row = None
            target_path = folder / name
            if target_path.is_file():
                try:
                    parsed = _parse_entry(target_path.read_text(encoding="utf-8", errors="replace"))
                    if parsed is not None:
                        deleted_row = {**parsed, "file": name}
                except OSError:
                    deleted_row = None
            target_path.unlink(missing_ok=True)
            idx = self._mutate_index_unlocked(
                idx,
                del_active=(None if archived else name),
                del_archived=(name if archived else None),
            )
            rev = self._bump_and_index(
                removed_key=(deleted_row.get("key") if (not archived and deleted_row) else None),
                removed_file=None if archived else name,
                idx=idx,
            )
            res: dict = {"schema": 1, "revision": rev, "file": name, "deleted": True}
            dangling: list[dict] = []
            retargeted: list[dict] = []
            if not archived and deleted_row is not None:
                m_idx = self._current_mount_index(mount_index)
                if m_idx:
                    pref_refs, bare_refs = _bt_refs_for_entry(
                        m_idx,
                        deleted_row["key"],
                        scope=deleted_row.get("scope", "private"),
                        place=deleted_row.get("place"),
                        chat=deleted_row.get("chat"),
                    )
                    remaining = self._index_metas_for_ref(idx, deleted_row["key"], archived=False)
                    if not remaining and bare_refs:
                        healed, _ = self._disk_fallback_for_ref(
                            deleted_row["key"],
                            place=deleted_row.get("place"),
                            chat=deleted_row.get("chat"),
                            include_archive=False,
                            locked=True,
                        )
                        if healed is not None:
                            idx = healed
                            remaining = self._index_metas_for_ref(idx, deleted_row["key"], archived=False)
                    fallback = resolve_memory_ref(
                        deleted_row["key"],
                        remaining,
                        place=deleted_row.get("place"),
                        chat=deleted_row.get("chat"),
                    )
                    dangling.extend(pref_refs)
                    if fallback is None:
                        dangling.extend(bare_refs)
                    else:
                        old_addr = canonical_address_for_row(deleted_row)
                        new_addr = canonical_address_for_row(fallback)
                        for ref in bare_refs:
                            retargeted.append({
                                **ref,
                                "key": deleted_row["key"],
                                "from_address": old_addr,
                                "to_address": new_addr,
                                "old_target": old_addr,
                                "new_target": new_addr,
                            })
            res["dangling_bt_refs"] = dangling
            if retargeted:
                res["retargeted_bt_refs"] = retargeted
                res["rebound_bt_refs"] = [
                    {
                        "node": r["node"],
                        "enabled": r["enabled"],
                        "key": r["key"],
                        "from_address": r["from_address"],
                        "to_address": r["to_address"],
                    }
                    for r in retargeted
                ]
            return res

    # Conversations.

    def session(self, session=None):
        key = "__maintenance__" if session == "__maintenance__" else identifier(session or uuid.uuid4().hex)
        directory = self.directory / "sessions" / key
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def sessions(self) -> list:
        """Its conversations, newest first: {session, updated, messages}."""
        rows = []
        for path in (self.directory / "sessions").glob("*/state.json") if (self.directory / "sessions").is_dir() else ():
            if path.parent.name == "__maintenance__":
                continue
            try:
                state = read(path, {})
            except ValueError:
                continue
            rows.append({"session": path.parent.name, "updated": path.stat().st_mtime,
                         "messages": len(state.get("messages") or [])})
        return sorted(rows, key=lambda row: -row["updated"])

    def history(self, query="", limit=8):
        from harness_agent.places.chats import Chats

        chats = Chats(self)
        try:
            return chats.search_history(query, limit=limit)
        finally:
            chats.close()

    def experience(self, *, clock=time.time):
        from harness_agent.memory.experience import ExperienceStream

        return ExperienceStream(self.directory, clock=clock)

    # Settings that apply per identity, and its spending.

    def settings(self) -> dict:
        """The agent.* settings for this identity: its own values over the global ones."""
        from harness.sdk import Settings, check_setting

        values = dict(Settings(data()).get().get("agent") or {})
        own = self._own_settings().get("agent") or {}
        for key, value in own.items():
            try:
                values[key] = check_setting("agent", key, value)
            except (ValueError, KeyError):
                pass  # a value that no longer checks: the global one
        return values

    def _own_settings(self) -> dict:
        path = self.directory / "settings.toml"
        try:
            return tomllib.loads(atomic_read_text(path))
        except FileNotFoundError:
            return {}

    def set_setting(self, key, value, section_name="agent") -> dict:
        """This identity's own value of <section>.<key> (None: the global one again). Only a
        setting whose scope is identity has one; a ValueError says so for any other."""
        from harness.sdk import check_setting, settings_schema, toml_dumps

        if section_name == "ghost":
            section_name = "agent"
        spec = (settings_schema.get(section_name) or {}).get(key)
        if spec is None:
            raise ValueError(f"no setting {section_name}.{key}")
        if spec.scope != "identity":
            raise ValueError(f"{section_name}.{key} is one setting for this computer, not an identity's: "
                             f"the-harness config set {section_name}.{key} VALUE without --identity")
        own = self._own_settings()
        section = own.setdefault(section_name, {})
        if value is None:
            section.pop(key, None)
        elif (section_name, key) == ("learning", "admission") and value == OWN_ADMISSION:
            section[key] = value   # an identity's own level beside the global ones
        else:
            checked = check_setting(section_name, key, value)
            if (section_name, key) == ("agent", "workspace_path") and str(checked).strip():
                checked = str(self._validate_workspace_path(str(checked)))
            section[key] = checked
        if not section:
            own.pop(section_name, None)
        atomic_write(self.directory / "settings.toml", toml_dumps(own))
        if (section_name, key) in (("agent", "workspace_path"), ("agent", "workspace_quota_mb")):
            self.invalidate_workspace_usage()
        for listener in list(_SETTINGS_LISTENERS):
            try:
                listener(self.directory)
            except Exception:
                pass
        return self.settings()

    def own(self) -> dict:
        """The settings this identity has a value of its own for: {"section.key": value}."""
        from harness.sdk import settings_schema

        found = {}
        for section, values in self._own_settings().items():
            for key, value in (values.items() if isinstance(values, dict) else ()):
                spec = (settings_schema.get(section) or {}).get(key)
                if spec is not None and spec.scope == "identity":
                    found[f"{section}.{key}"] = value
        return found

    def effective(self) -> dict:
        """Every setting an identity may have its own value of, as it holds for this one:
        {"section.key": its own value, else the global one}."""
        from harness.sdk import Settings, settings_schema

        values = Settings(data()).get()
        own = self.own()
        return {f"{section}.{key}": own.get(f"{section}.{key}", (values.get(section) or {}).get(key, spec.default))
                for section, keys in settings_schema.items() for key, spec in keys.items() if spec.scope == "identity"}

    def model_entry(self):
        """The model list's entry this identity uses (agent.model: its own, else the global
        one, else what an earlier version kept), or None for the default model."""
        return self.effective().get("agent.model") or self.config.get("model") or None

    def model_effort(self) -> str | None:
        """This identity's own reasoning effort override (agent.reasoning_effort), or None
        when empty/unset (meaning follow global default)."""
        raw = str(self.effective().get("agent.reasoning_effort") or "").strip()
        return raw or None

    def model_options(self) -> dict[str, str]:
        """This identity's own default model options (agent.model_options)."""
        raw = self.effective().get("agent.model_options")
        if not isinstance(raw, dict):
            return {}
        return {
            str(k).strip(): str(v).strip()
            for k, v in raw.items()
            if str(k).strip() and v is not None and str(v).strip() not in ("", "default")
        }

    _RESERVED_IDENTITY_DIRS = frozenset({"memory", "sessions", "tree", "library", "usage", "calendar"})

    def _validate_workspace_path(self, raw: str) -> Path:
        text = str(raw or "").strip()
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            raise ValueError("workspace_path must be an absolute folder path")
        resolved = candidate.resolve()
        if resolved.exists() and not resolved.is_dir():
            raise ValueError(f"workspace_path is not a directory: {resolved}")
        id_dir = self.directory.resolve()
        agents_dir = self.root.resolve()
        data_dir = agents_dir.parent.resolve()
        default_ws = (id_dir / "workspace").resolve()
        if resolved == data_dir or resolved == agents_dir:
            raise ValueError("workspace_path cannot be the Harness data or agents root directory")
        if resolved == id_dir or resolved in id_dir.parents:
            raise ValueError("workspace_path cannot be or contain the identity runtime directory")
        if resolved != default_ws and agents_dir in resolved.parents:
            raise ValueError("workspace_path cannot point inside the internal agents directory")
        for sub in self._RESERVED_IDENTITY_DIRS:
            reserved = (id_dir / sub).resolve()
            if resolved == reserved or reserved in resolved.parents:
                raise ValueError(f"workspace_path cannot overlap internal identity folder {sub!r}")
        return resolved

    def workspace_dir(self, *, create: bool = True, settings: dict | None = None) -> Path:
        """The identity's personal space folder bound to its main chat.
        Strictly isolated from internal runtime state (`tree/`, `memory/`, `settings.toml`)."""
        raw = str((settings if settings is not None else self.settings()).get("workspace_path") or "").strip()
        ws = self._validate_workspace_path(raw) if raw else (self.directory / "workspace").resolve()
        if create:
            ws.mkdir(parents=True, exist_ok=True)
        return ws

    def move_workspace(self, target_path: str | None, *, busy_chats=None) -> dict:
        """Physically move this identity's personal space folder to `target_path`
        (or back to the default `<identity>/workspace` when `target_path` is None/empty)
        and update `agent.workspace_path` atomically with rollback on setting failure."""
        active = [str(c) for c in (busy_chats or ()) if c]
        if active:
            raise ValueError(
                f"cannot move workspace while conversations or background tasks are active: {', '.join(active)}"
            )
        old_ws = self.workspace_dir(create=False)
        clean = str(target_path or "").strip() or None
        new_ws = self._validate_workspace_path(clean) if clean else (self.directory / "workspace").resolve()
        for other_id in identities(self.root):
            if other_id == self.id:
                continue
            try:
                other_ws = Identity(other_id, root=self.root, create=False).workspace_dir(create=False)
            except (OSError, ValueError):
                continue
            if other_ws == new_ws:
                raise ValueError(f"workspace folder {new_ws} is already used by Ghost Bot {other_id!r}")
        moved_on_disk = False
        if old_ws != new_ws:
            if new_ws.exists() and not new_ws.is_dir():
                raise ValueError(f"workspace_path is not a directory: {new_ws}")
            old_has_items = old_ws.is_dir() and any(old_ws.iterdir())
            new_has_items = new_ws.is_dir() and any(new_ws.iterdir())
            if old_has_items and new_has_items:
                raise ValueError(f"target folder {new_ws} already exists and is not empty")
            if old_ws.is_dir():
                new_ws.parent.mkdir(parents=True, exist_ok=True)
                if new_ws.is_dir():
                    if not new_has_items:
                        new_ws.rmdir()
                        shutil.move(str(old_ws), str(new_ws))
                        moved_on_disk = True
                    else:
                        old_ws.rmdir()
                else:
                    shutil.move(str(old_ws), str(new_ws))
                    moved_on_disk = True
            else:
                new_ws.mkdir(parents=True, exist_ok=True)
        else:
            new_ws.mkdir(parents=True, exist_ok=True)
        try:
            self.set_setting("workspace_path", None if clean is None else str(new_ws), section_name="agent")
        except Exception:
            if moved_on_disk and new_ws.is_dir() and not old_ws.exists():
                try:
                    old_ws.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(new_ws), str(old_ws))
                except OSError:
                    pass
            raise
        self.invalidate_workspace_usage()
        return {"from_path": str(old_ws), "path": str(new_ws)}

    def workspace_quota_mb(self, *, settings: dict | None = None) -> int:
        """Configured disk quota in MB for the personal space (0 = unlimited)."""
        raw = (settings if settings is not None else self.settings()).get("workspace_quota_mb", 1024)
        if raw is None:
            return 1024
        try:
            return max(0, int(raw))
        except (ValueError, TypeError):
            return 1024

    def invalidate_workspace_usage(self) -> None:
        self._ws_usage_cache = None

    @staticmethod
    def _scan_workspace_bytes(ws: Path) -> int:
        if not ws.is_dir():
            return 0
        total = 0
        stack = [ws]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                total += int(entry.stat(follow_symlinks=False).st_size)
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    def workspace_usage_bytes(self, *, force: bool = False, settings: dict | None = None, cache: bool = True) -> int:
        """Recursive byte count inside `workspace_dir` (skipping symlinks; 30s TTL with
        non-blocking stale-while-revalidate refresh once primed)."""
        ws = self.workspace_dir(create=False, settings=settings)
        if not cache:
            return self._scan_workspace_bytes(ws)
        key = str(ws)
        now = time.monotonic()
        cached = getattr(self, "_ws_usage_cache", None)
        if not force and cached is not None and cached[0] == key:
            if (now - cached[1]) < 30.0:
                return cached[2]
            if not getattr(self, "_ws_usage_refreshing", False):
                import threading

                self._ws_usage_refreshing = True

                def _refresh() -> None:
                    try:
                        total = self._scan_workspace_bytes(ws)
                        self._ws_usage_cache = (key, time.monotonic(), total)
                    finally:
                        self._ws_usage_refreshing = False

                threading.Thread(target=_refresh, name=f"ws-usage-{self.id}", daemon=True).start()
            return cached[2]
        total = self._scan_workspace_bytes(ws)
        self._ws_usage_cache = (key, now, total)
        return total

    def workspace_snapshot(self, *, force: bool = False, settings: dict | None = None, cache: bool = True) -> dict:
        """Objective snapshot of the personal space path, disk usage, and quota."""
        eff_settings = settings if settings is not None else self.settings()
        ws = self.workspace_dir(create=False, settings=eff_settings)
        used_bytes = self.workspace_usage_bytes(force=force, settings=eff_settings, cache=cache)
        quota_mb = self.workspace_quota_mb(settings=eff_settings)
        quota_bytes = quota_mb * 1024 * 1024 if quota_mb > 0 else 0
        used_mb = round(used_bytes / (1024 * 1024), 2)
        usage_ratio = round(used_bytes / quota_bytes, 4) if quota_bytes > 0 else 0.0
        return {
            "path": str(ws),
            "used_bytes": used_bytes,
            "used_mb": used_mb,
            "quota_mb": quota_mb,
            "quota_bytes": quota_bytes,
            "usage_ratio": usage_ratio,
            "over_quota": bool(quota_bytes > 0 and used_bytes >= quota_bytes),
        }

    def presence(self) -> dict | None:
        """Peripheral ambient status line set by the identity (`{text, updated}` or None)."""
        raw = read(self.directory / "presence.json", None)
        if not isinstance(raw, dict):
            return None
        text = str(raw.get("text") or "").strip()
        if not text:
            return None
        return {"text": text[:120], "updated": raw.get("updated")}

    def set_presence(self, text: str = "", *, now: float | None = None) -> dict | None:
        """Update or clear the identity's peripheral ambient status (never posts to chat)."""
        cleaned = " ".join(str(text or "").split()).strip()[:120]
        path = self.directory / "presence.json"
        if not cleaned:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return None
        payload = {"text": cleaned, "updated": float(now if now is not None else time.time())}
        save(path, payload)
        return payload

    def settings_section(self, name) -> dict:
        """This identity's own values of a section that is not a global setting (spaces:
        {place: {proactive}})."""
        return dict(self._own_settings().get(name) or {})

    def set_section(self, name, values) -> None:
        from harness.sdk import toml_dumps

        own = self._own_settings()
        own[name] = values
        atomic_write(self.directory / "settings.toml", toml_dumps(own))

    def access_policy(self) -> dict:
        """Per-identity capability access policy SSOT, validated through `check_setting`."""
        from harness.sdk import access as access_mod, check_setting

        raw = self.settings_section("access")
        if not isinstance(raw, dict):
            return access_mod.normalize_access(None)
        validated: dict = {}
        for key in ("mode", "mcp", "skills", "capabilities"):
            if key in raw:
                try:
                    validated[key] = check_setting("access", key, raw[key])
                except ValueError:
                    pass
        return access_mod.normalize_access(validated)

    def set_access_policy(self, policy: dict) -> dict:
        """Validate via `check_setting` and persist this identity's capability access policy."""
        from harness.sdk import access as access_mod, check_setting

        normalized = access_mod.normalize_access(policy)
        checked = {
            key: check_setting("access", key, normalized[key])
            for key in ("mode", "mcp", "skills", "capabilities")
        }
        self.set_section("access", checked)
        return checked

    def account(self):
        """Its spending account, with today's limits from its settings."""
        from harness.sdk import spending

        values = self.settings()
        account = spending.Account(self.directory / "usage")
        account.set_limits(values.get("daily_budget", spending.DAILY_BUDGET),
                           values.get("daily_calls", spending.DAILY_CALLS), values.get("reserve", 0.0))
        return account

    # Its life: one host at a time.

    def live(self) -> dict:
        """Claim this identity's life for this process (kept until it ends): the holder of
        .life.lock, or a process of the holder's data directory attaching to it. Refused
        (IdentityError) while a process of another data directory holds it, and once it was
        retired here (it has moved)."""
        check_here(self.directory)
        return _claim(self)

    def _last_active(self) -> float:
        """Fast mtime estimate of when this identity last had activity (for switcher ordering)."""
        best = 0.0
        for rel in ("sessions", "usage", "identity.json"):
            target = self.directory / rel
            try:
                if target.is_dir():
                    best = max(best, target.stat().st_mtime)
                    for child in target.iterdir():
                        try:
                            best = max(best, child.stat().st_mtime)
                        except OSError:
                            continue
                elif target.is_file():
                    best = max(best, target.stat().st_mtime)
            except OSError:
                continue
        return best

    def _places_count(self) -> int:
        raw = read(self.directory / "places.json", [])
        return len(raw) if isinstance(raw, list) else 0

    def _today_cost_usd(self) -> float:
        from harness.sdk import spending

        try:
            calls = spending.Account(self.directory / "usage").calls()
            return round(sum(float(row.get("cost_usd") or 0.0) for row in calls), 6)
        except Exception:
            return 0.0

    def _model_name(self, entry_id: str) -> str:
        from harness.sdk import model_list

        if not entry_id:
            return ""
        try:
            return model_list.display_name(data(), entry_id)
        except Exception:
            return "" if model_list.is_entry_id(entry_id) else str(entry_id)

    def model_provider(self, entry_id: str | None = None) -> str:
        """Resolve this identity's effective model provider (own model, else global default)."""
        from harness.sdk import model_list

        ident = self.model_entry() if entry_id is None else entry_id
        try:
            return model_list.provider_of(data(), ident)
        except Exception:
            return ""

    def budget_available(self, entry_id: str | None = None) -> bool:
        """Whether dollar cost/budget metering applies to this identity's active model.
        ACP external agents run under the user's external plan and have no dollar quota."""
        from harness.sdk import providers

        return not providers.is_agent(self.model_provider(entry_id))

    def to_dict(self, *, verbose=False) -> dict:
        from harness.sdk import providers

        row = {"id": self.id, "name": self.name, "folder": str(self.directory),
               **({"moved": True} if (self.directory / RETIRED).exists() else {})}
        try:
            own = self.settings()
            row["model"] = self.model_entry() or ""
            row["effort"] = self.model_effort() or ""
            row["model_options"] = self.model_options() or None
            row["daily_budget"] = float(own.get("daily_budget") or 0.0)
            row["daily_calls"] = int(own.get("daily_calls") or 0)
            row["proactive"] = str(own.get("proactive") or "off")
        except Exception:
            row.setdefault("model", self.config.get("model") or "")
            row.setdefault("effort", "")
            row.setdefault("model_options", None)
            row.setdefault("daily_budget", 0.0)
            row.setdefault("daily_calls", 0)
            row.setdefault("proactive", "off")
        model_id = row.get("model") or ""
        provider = self.model_provider(model_id)
        budget_ok = not providers.is_agent(provider)
        row["model_name"] = self._model_name(model_id)
        row["model_provider"] = provider
        row["budget_available"] = budget_ok
        row["places_count"] = self._places_count()
        row["today_cost_usd"] = self._today_cost_usd() if budget_ok else None
        row["last_active"] = self._last_active()
        row.update(self.avatar_info())
        if verbose:
            row["fingerprint"] = self.fingerprint
        return row


# The lives this process holds: {identity folder: the entered file lock}.
_LIVES = {}


def _claim(identity) -> dict:
    import os
    from harness.sdk import pid_alive

    key = str(identity.directory)
    life = identity.directory / "life.json"
    here = {"pid": os.getpid(), "data": str(data()), "started": time.time()}
    if key in _LIVES:
        return {"holder": here, "attached": False}
    lock = file_lock(identity.directory / ".life.lock", blocking=False)
    try:
        lock.__enter__()
    except BlockingIOError:
        holder = read(life, {})
        if holder.get("data") == here["data"]:
            return {"holder": holder, "attached": True}
        alive = pid_alive(holder.get("pid"))
        raise IdentityError(
            f"identity {identity.id} is alive in another host (process {holder.get('pid')}"
            f"{'' if alive else ', not answering'}, data directory {holder.get('data')}); one identity lives in one "
            "host at a time: stop that one first") from None
    if not _LIVES:
        import atexit
        atexit.register(_release_all)
    _LIVES[key] = lock
    save(life, here)
    return {"holder": here, "attached": False}


def _release_all():
    for key in list(_LIVES):
        _LIVES.pop(key).__exit__(None, None, None)


def release(identity) -> None:
    """Let go of a life this process holds."""
    lock = _LIVES.pop(str(identity.directory), None)
    if lock is not None:
        lock.__exit__(None, None, None)


def write_persona_md(directory: Path, filename: str, text: str) -> None:
    """Write multi-line `SOUL.md` or `USER.md` verbatim without duplicating `# Soul`/`# User`."""
    raw = str(text or "").replace("\r\n", "\n").strip()
    target = directory / filename
    if not raw:
        return
    heading = "# Soul" if filename == "SOUL.md" else "# User"
    if raw.lstrip().startswith(heading):
        atomic_write(target, raw + "\n")
    else:
        atomic_write(target, TEMPLATES[filename] + f"\n{raw}\n")


def create(name, *, display=None, source=None, card=None, root=None, clone=None, settings=None,
           soul=None, user=None, avatar_preset=None, avatar_bytes=None, access_mode=None) -> Identity:
    """A new identity `name`: display name `display`, optionally cloned from `source`
    (`clone` toggles {persona, skills, memory}; default copies persona + skills, not memory),
    or from a character `card`, with optional initial identity-scoped `settings`, `soul`,
    `user` (`USER.md`), and avatar (`avatar_preset` / `avatar_bytes`)."""
    from harness.sdk import check_setting, settings_schema
    from harness_agent.identity.presets import normalize_avatar_preset

    identifier(name)
    if name in identities(root):
        raise IdentityError(f"identity {name!r} exists already")
    if source is not None and source not in identities(root):
        raise IdentityError(f"no identity {source!r} to clone")
    if card is not None:
        cards.read(card)  # refuse a bad card before anything is written
    norm_avatar = None
    if avatar_preset is not None and str(avatar_preset).strip():
        norm_avatar = normalize_avatar_preset(str(avatar_preset).strip())
        if not norm_avatar:
            raise IdentityError(f"unknown avatar preset or hex color {avatar_preset!r}")
    if avatar_bytes is not None:
        if not isinstance(avatar_bytes, (bytes, bytearray)) or not bytes(avatar_bytes).startswith(b"\x89PNG\r\n\x1a\n"):
            raise IdentityError("avatar image must be a PNG file")
        if len(avatar_bytes) > 2 * 1024 * 1024:
            raise IdentityError("avatar image exceeds 2 MB limit")
    # Validate all initial settings upfront before touching disk so failures leave no partial state.
    checked_settings = []
    if isinstance(settings, dict):
        for full_key, raw_value in settings.items():
            if raw_value is None or raw_value == "":
                continue
            section_name, dot, key = str(full_key).partition(".")
            if not dot:
                section_name, key = "agent", section_name
            spec = (settings_schema.get(section_name) or {}).get(key)
            if spec is None:
                raise IdentityError(f"no setting {section_name}.{key}")
            if spec.scope != "identity":
                raise IdentityError(f"{section_name}.{key} is a global setting, not an identity setting")
            try:
                checked_value = check_setting(section_name, key, raw_value)
            except ValueError as error:
                raise IdentityError(str(error)) from None
            checked_settings.append((section_name, key, checked_value))
    clone_opts = {"persona": True, "skills": True, "memory": False}
    if isinstance(clone, dict):
        for flag in ("persona", "skills", "memory"):
            if flag in clone:
                clone_opts[flag] = bool(clone[flag])
    identity = Identity(name, root=root)
    try:
        if source is not None:
            origin = agents_root(root) / source
            if clone_opts["persona"]:
                for file in ("SOUL.md", "USER.md", "avatar.png"):
                    if (origin / file).exists():
                        shutil.copyfile(origin / file, identity.directory / file)
                origin_cfg = read(origin / "identity.json", {})
                if isinstance(origin_cfg, dict) and normalize_avatar_preset(origin_cfg.get("avatar_preset")):
                    identity.set_avatar_preset(origin_cfg["avatar_preset"])
            if clone_opts["skills"]:
                for section in ("skills", "reactive", "tests"):
                    if (origin / "library" / section).is_dir():
                        shutil.copytree(origin / "library" / section, identity.library / section, dirs_exist_ok=True)
                index = read(origin / "library" / "index.json", None)
                if isinstance(index, dict):
                    save(identity.library / "index.json", {key: value for key, value in index.items()
                                                            if str(key).startswith(("skills/", "reactive/"))})
                try:
                    origin_access = Identity(source, root=root, create=False).settings_section("access")
                    if origin_access:
                        identity.set_access_policy(origin_access)
                except Exception:
                    pass
            if clone_opts["memory"] and (origin / "memory").is_dir():
                shutil.copytree(origin / "memory", identity.directory / "memory", dirs_exist_ok=True)
                identity._index(identity._entries())
        if access_mode is not None and str(access_mode).strip():
            cur_access = identity.access_policy()
            cur_access["mode"] = "selected" if str(access_mode).strip().lower() == "selected" else "all"
            identity.set_access_policy(cur_access)
        if card is not None:
            identity.apply_card(card)
        if soul is not None and str(soul).strip():
            write_persona_md(identity.directory, "SOUL.md", str(soul))
        if user is not None and str(user).strip():
            write_persona_md(identity.directory, "USER.md", str(user))
        if norm_avatar is not None:
            identity.set_avatar_preset(norm_avatar)
        if avatar_bytes is not None:
            identity.save_avatar_png(bytes(avatar_bytes))
        if display:
            identity.rename(display)
        for section_name, key, checked_value in checked_settings:
            identity.set_setting(key, checked_value, section_name=section_name)
        identity.workspace_dir(create=True)
        # Bootstrap the latest 4-plane native Git Behavior Tree immediately so newly created
        # identities are out-of-the-box `status='current'` before their first Life startup.
        from harness_agent.tree.reactions import Tree

        Tree(identity)
    except Exception:
        rmtree_force(identity.directory, ignore_errors=True)
        (identity.root / ".keys" / f"{name}.json").unlink(missing_ok=True)
        raise
    return identity


def rmtree_force(path: Path | str, *, ignore_errors: bool = False) -> None:
    """Remove a directory tree even when it contains read-only files (such as Git
    `.git/objects/` packfiles and `commit-graph` created on Windows)."""
    target = Path(path)
    if not target.exists():
        return
    try:
        from harness_agent.places.chats import close_chats_under

        close_chats_under(target)
    except Exception:
        pass

    def _make_writable(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        except OSError:
            pass
        try:
            parent = os.path.dirname(p)
            if parent:
                os.chmod(parent, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        except OSError:
            pass
        try:
            func(p)
        except OSError:
            if not ignore_errors:
                raise

    kwargs = {"onexc": _make_writable} if sys.version_info >= (3, 12) else {"onerror": _make_writable}
    for attempt in range(6):
        try:
            shutil.rmtree(target, **kwargs)
            return
        except OSError as exc:
            winerr = getattr(exc, "winerror", None)
            if attempt < 5 and winerr in (5, 32, 145):
                time.sleep(0.15 * (attempt + 1))
                continue
            if not ignore_errors:
                raise
            return


def delete(name, *, root=None) -> None:
    """Remove identity `name` and its private key; delegates to a running local session host
    of the same data directory to close its live `Life` first, or refuses while it is alive
    in another host/process. The caller lists what goes and asks first."""
    identity = Identity(name, root=root, create=False)
    claim = identity.live()
    if claim.get("attached"):
        if root is None:
            from harness.sdk import Host

            try:
                host = Host.connect(start=False)
            except Exception:
                host = None
            if host is not None:
                host.post("/api/agent/identities", {"action": "delete", "id": name})
                return
        holder = claim.get("holder") or {}
        raise IdentityError(
            f"identity {identity.id} is alive in process {holder.get('pid')}; "
            "stop it before deleting")
    release(identity)
    rmtree_force(identity.directory)
    (identity.root / ".keys" / f"{name}.json").unlink(missing_ok=True)
    if (identity.root / ".current").is_file() and \
            (identity.root / ".current").read_text(encoding="utf-8").strip() == name:
        (identity.root / ".current").unlink()
