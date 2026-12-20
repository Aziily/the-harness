"""The places an identity is connected to: its environments, each a chat of its own.

places.json in the identity folder lists them:

    {"id": "room", "kind": "space", "title": "The shared room", "address": "ws://..."}
    {"id": "chat-2", "kind": "space", "title": "Example chat", "channel": "chat",
     "serve": ["chat", "--config", "channels/chat-2.json"], "values": {"dm": "pairing"},
     "secrets": {"CHAT_TOKEN": "HARNESS_CHANNEL_CHAT_2_TOKEN"}}
    {"id": "project", "kind": "folder", "title": "project · the-harness", "folder": "/path",
     "check": "python -m pytest -q"}
    {"id": "browser", "kind": "browser", "title": "browser"}
    {"id": "desktop", "kind": "desktop", "title": "desktop"}

A space is entered through the Agent Space Protocol at its address (a space a package
serves, `serve`, is started by the life and entered at the address it prints); what it
pushes reaches the life as events. A chat channel's account is such a space (`channel`: its
kind, channels.py): `values` are its settings, and `secrets` names the credentials it is
given in its environment ({variable: the name it is kept under}), never kept here. A folder is watched: a change of its files is an event,
and the check it declares (its CI, run on a change) ends with an outcome like any action,
done or failed. Work in a folder, a browser or on the desktop goes through the task engine
(Host.task) with that environment. The desktop has one body: one chat uses it at a time.

Every place has `proactive` (spaces.<id>.proactive): off, learn or do; by default do for
folders and browsers, learn for the desktop, off for chat spaces.

A chat the owner starts can be given one of these places to work in (Life.work_in), as a
session of Claude Code or Codex is opened on a project: its work is then done there. For a
project folder that is a git repository it can be an isolated copy instead (copy): a git
worktree on a branch of the chat's own, so that nothing changes in the project itself until
that branch is merged."""
import contextlib
import ctypes
import fnmatch
import json
import os
import re
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from harness_agent.memory.state import identifier, read, save

KINDS = ("space", "folder", "ssh", "browser", "desktop")
# Environments with one body: one chat at a time.
SINGLE_BODY = ("desktop",)
PROACTIVE = ("off", "learn", "do")
DEFAULT_PROACTIVE = {"folder": "do", "ssh": "do", "browser": "off", "desktop": "off", "space": "off"}
# A folder's files are looked at this often on fallback polling; a change is told once nothing changed for QUIET.
LOOK_SECONDS, QUIET_SECONDS = 3.0, 2.0
# A space's action outcome is waited for ACT; a space not there is tried again after RETRY, doubling up to RETRY_MAX.
ACT_SECONDS, RETRY_SECONDS, RETRY_MAX = 90.0, 10.0, 300.0
DEFAULT_MAX_CASCADE_EVENTS = 16
IGNORED = frozenset({
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", ".venv", "venv", ".tox", ".nox", ".harness",
    ".claude", ".worktrees", "target", "dist", "build", ".next", ".nuxt",
    ".cache", "out", "coverage",
})
IGNORED_PREFIXES = (".wt-",)


def _gitignore_dirs(folder: Path) -> frozenset[str]:
    """Simple top-level directory names listed in `.gitignore` (no globs or negations)."""
    gitignore = folder / ".gitignore"
    try:
        lines = gitignore.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return frozenset()
    names = set()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        if any(ch in line for ch in "*?[]"):
            continue
        cleaned = line.lstrip("/").rstrip("/")
        if cleaned and "/" not in cleaned and "\\" not in cleaned:
            names.add(cleaned)
    return frozenset(names)


def _ignored_dir_name(name: str, extra: frozenset[str] = frozenset()) -> bool:
    return name in IGNORED or name in extra or any(name.startswith(prefix) for prefix in IGNORED_PREFIXES)


def _ignored_rel(rel: str, extra: frozenset[str] = frozenset()) -> bool:
    from harness.sdk import approval as approval_ssot

    if approval_ssot.is_ephemeral_acp_hook_path(rel):
        return True
    parts = rel.replace("\\", "/").strip("/").split("/")
    return any(_ignored_dir_name(part, extra) for part in parts if part)


_MOUNT_POINT_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _lstat_rel(root: Path, norm: str) -> os.stat_result | None:
    """lstat a normalized relative path without following symlinks or junctions at any level."""
    parts = [part for part in norm.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        return None
    cur = root
    for part in parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode) or getattr(st, "st_reparse_tag", 0) == _MOUNT_POINT_TAG:
            return None
    target = cur / parts[-1]
    try:
        st = os.lstat(target)
    except OSError:
        return None
    if getattr(st, "st_reparse_tag", 0) == _MOUNT_POINT_TAG:
        return None
    return st


class _WinDirWatcher:
    """Zero-polling Windows directory watcher backed by overlapped ReadDirectoryChangesW.
    Blocks cleanly in kernel space (0% CPU while idle) and wakes immediately on file
    changes or close()."""

    FILE_ACTION_ADDED = 1
    FILE_ACTION_REMOVED = 2
    FILE_ACTION_MODIFIED = 3
    FILE_ACTION_RENAMED_OLD_NAME = 4
    FILE_ACTION_RENAMED_NEW_NAME = 5

    _FILE_LIST_DIRECTORY = 0x0001
    _FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_AND_OVERLAPPED = 0x02000000 | 0x40000000
    _NOTIFY_FILTER = 0x00000001 | 0x00000002 | 0x00000008 | 0x00000010  # file/dir name, size, last_write
    _WAIT_OBJECT_0 = 0x00000000
    _WAIT_TIMEOUT = 0x00000102
    _INFINITE = 0xFFFFFFFF
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _ERROR_IO_PENDING = 997
    _ERROR_NOTIFY_ENUM_DIR = 1022
    _BUF_SIZE = 65536

    def __init__(self, folder: Path):
        from ctypes import wintypes

        if os.name != "nt":
            raise OSError("Windows ReadDirectoryChangesW is only available on Windows")
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _OVERLAPPED(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateEventW.restype = wintypes.HANDLE
        k32.SetEvent.argtypes = [wintypes.HANDLE]
        k32.SetEvent.restype = wintypes.BOOL
        k32.ResetEvent.argtypes = [wintypes.HANDLE]
        k32.ResetEvent.restype = wintypes.BOOL
        k32.ReadDirectoryChangesW.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_OVERLAPPED), ctypes.c_void_p,
        ]
        k32.ReadDirectoryChangesW.restype = wintypes.BOOL
        k32.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD]
        k32.WaitForMultipleObjects.restype = wintypes.DWORD
        k32.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED), ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
        k32.GetOverlappedResult.restype = wintypes.BOOL
        k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        k32.CancelIoEx.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        self._k32 = k32
        self._wintypes = wintypes
        self._closed = False
        self._armed = False
        self._lock = threading.Lock()
        self._buf = ctypes.create_string_buffer(self._BUF_SIZE)
        self._handle = k32.CreateFileW(
            str(folder), self._FILE_LIST_DIRECTORY, self._FILE_SHARE_ALL, None,
            self._OPEN_EXISTING, self._FILE_FLAG_BACKUP_AND_OVERLAPPED, None,
        )
        if not self._handle or self._handle == self._INVALID_HANDLE_VALUE:
            raise OSError(ctypes.get_last_error(), f"CreateFileW failed for {folder}")
        self._io_event = k32.CreateEventW(None, True, False, None)
        self._stop_event = k32.CreateEventW(None, True, False, None)
        if not self._io_event or not self._stop_event:
            self.close()
            raise OSError(ctypes.get_last_error(), "CreateEventW failed")
        self._ov = _OVERLAPPED()
        self._ov.hEvent = self._io_event
        self._wait_handles = (wintypes.HANDLE * 2)(self._stop_event, self._io_event)

    def _arm(self) -> None:
        if self._armed:
            return
        self._k32.ResetEvent(self._io_event)
        self._ov.Internal = 0
        self._ov.InternalHigh = 0
        self._ov.Offset = 0
        self._ov.OffsetHigh = 0
        ok = self._k32.ReadDirectoryChangesW(
            self._handle, self._buf, self._BUF_SIZE, True, self._NOTIFY_FILTER,
            None, ctypes.byref(self._ov), None,
        )
        if not ok:
            err = ctypes.get_last_error()
            if err != self._ERROR_IO_PENDING:
                raise OSError(err, "ReadDirectoryChangesW failed")
        self._armed = True

    def _parse_events(self, nbytes: int) -> list[tuple[int, str]]:
        raw = self._buf.raw[:nbytes]
        offset = 0
        events: list[tuple[int, str]] = []
        while offset + 12 <= len(raw):
            next_off, action, name_len = struct.unpack_from("<III", raw, offset)
            name_start = offset + 12
            name_end = min(len(raw), name_start + name_len)
            name = raw[name_start:name_end].decode("utf-16-le", errors="ignore")
            if name:
                events.append((int(action), name))
            if not next_off:
                break
            offset += next_off
        return events

    def _parse(self, nbytes: int) -> list[str]:
        return [name for _action, name in self._parse_events(nbytes) if name]

    def wait_events(self, timeout: float | None = None) -> list[tuple[int, str]] | None:
        """Return [(action, rel_path), ...], [(0, "")] on kernel buffer overflow,
        [] on timeout, or None when closed."""
        if self._closed:
            return None
        self._arm()
        ms = self._INFINITE if timeout is None else max(0, int(timeout * 1000))
        res = self._k32.WaitForMultipleObjects(2, self._wait_handles, False, ms)
        if res == self._WAIT_OBJECT_0:
            return None
        if res == self._WAIT_TIMEOUT:
            return []
        if res != self._WAIT_OBJECT_0 + 1:
            raise OSError(ctypes.get_last_error(), f"WaitForMultipleObjects failed ({res})")
        self._armed = False
        transferred = self._wintypes.DWORD(0)
        if not self._k32.GetOverlappedResult(self._handle, ctypes.byref(self._ov), ctypes.byref(transferred), False):
            if self._closed:
                return None
            err = ctypes.get_last_error()
            if err == self._ERROR_NOTIFY_ENUM_DIR:
                return [(0, "")]
            raise OSError(err, "GetOverlappedResult failed")
        if not transferred.value:
            return [(0, "")]
        return self._parse_events(int(transferred.value))

    def wait_changes(self, timeout: float | None = None) -> list[str] | None:
        """Return changed relative paths, [] on timeout, or None when closed."""
        events = self.wait_events(timeout=timeout)
        if events is None:
            return None
        return [name for _action, name in events if name]

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            stop_ev = getattr(self, "_stop_event", None)
            io_ev = getattr(self, "_io_event", None)
            handle = getattr(self, "_handle", None)
            if stop_ev:
                self._k32.SetEvent(stop_ev)
            if handle and handle != self._INVALID_HANDLE_VALUE:
                self._k32.CancelIoEx(handle, None)
                self._k32.CloseHandle(handle)
                self._handle = None
            if io_ev:
                self._k32.CloseHandle(io_ev)
                self._io_event = None
            if stop_ev:
                self._k32.CloseHandle(stop_ev)
                self._stop_event = None


def load(identity) -> list:
    return [dict(row) for row in read(identity.directory / "places.json", [])]


def store(identity, rows) -> None:
    save(identity.directory / "places.json", rows)


PROJECT_KINDS = ("folder", "ssh")


def reorder(identity, order) -> list:
    """Reorder project places (`folder`/`ssh`) in places.json while keeping non-project places
    at their slots and preserving any unlisted projects in their relative order."""
    if not isinstance(order, (list, tuple)):
        raise ValueError("order must be a list of place ids")
    rows = load(identity)
    wanted: list[str] = []
    seen: set[str] = set()
    for item in order:
        pid = str(item or "").strip()
        if pid and pid not in seen:
            seen.add(pid)
            wanted.append(pid)
    project_rows = [r for r in rows if r.get("kind") in PROJECT_KINDS]
    by_id = {r["id"]: r for r in project_rows}
    ordered_projects = [by_id[pid] for pid in wanted if pid in by_id]
    included = {r["id"] for r in ordered_projects}
    ordered_projects.extend(r for r in project_rows if r["id"] not in included)
    it = iter(ordered_projects)
    merged = [next(it) if r.get("kind") in PROJECT_KINDS else r for r in rows]
    store(identity, merged)
    return merged


def add(identity, kind, *, id=None, title=None, **fields) -> dict:
    """Connect a place (harness agent connect, Settings › Computer and Connectors)."""
    if kind not in KINDS:
        raise ValueError(f"a place is one of {', '.join(KINDS)}")
    rows = load(identity)
    place = identifier(id or kind)
    if any(row["id"] == place for row in rows):
        raise ValueError(f"place {place!r} is connected already")
    if kind == "folder":
        folder = Path(fields.get("folder") or "").expanduser()
        if not folder.is_dir():
            raise ValueError("a folder place needs an existing folder")
        fields["folder"] = str(folder.resolve())
    if kind == "ssh":
        from harness.sdk import ssh as harness_ssh

        spec = harness_ssh.normalize_spec(
            fields.get("host") or fields.get("target") or "",
            user=fields.get("user"),
            port=fields.get("port"),
            folder=fields.get("folder") or fields.get("path") or "~",
            target=fields.get("target"),
        )
        fields = {k: v for k, v in fields.items() if k not in ("host", "user", "port", "folder", "path", "target")}
        fields.update(spec)
    if kind == "space" and not (fields.get("address") or fields.get("serve")):
        raise ValueError("a space place needs its address (or what serves it)")
    ssh_leaf = ""
    if kind == "ssh":
        raw_f = str(fields.get("folder") or "~").replace("\\", "/").rstrip("/")
        ssh_leaf = raw_f.rsplit("/", 1)[-1] if raw_f and raw_f != "~" else "~"
    default_title = (
        f"{kind} · {Path(fields['folder']).name}" if kind == "folder"
        else f"{ssh_leaf} @ {fields['target']}" if kind == "ssh"
        else place
    )
    initial_proactive = fields.pop("proactive", None)
    if initial_proactive is not None and initial_proactive not in PROACTIVE:
        raise ValueError(f"proactive policy is one of {', '.join(PROACTIVE)}")
    row = {"id": place, "kind": kind, "title": title or default_title, **fields}
    if initial_proactive is not None and hasattr(identity, "settings_section") and hasattr(identity, "set_section"):
        spaces = identity.settings_section("spaces")
        spaces.setdefault(place, {})["proactive"] = initial_proactive
        identity.set_section("spaces", spaces)
    rows.append(row)
    store(identity, rows)
    return row


def remove(identity, place) -> None:
    store(identity, [row for row in load(identity) if row["id"] != place])


def project_id(rows, folder: Path) -> str:
    """An id for the place of the project `folder`: its name, as an id, with a number after it
    when another place has that one."""
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", folder.name).strip("-")[:48] or "project"
    if not name[0].isalnum():
        name = "p" + name
    taken, at, wanted = {row["id"] for row in rows}, 2, name
    while wanted in taken:
        wanted, at = f"{name}-{at}", at + 1
    return wanted


def ssh_project_id(rows, host: str, remote_path: str) -> str:
    leaf = remote_path.rstrip("/").split("/")[-1] if remote_path and remote_path != "~" else ""
    raw = f"ssh-{host}" + (f"-{leaf}" if leaf and leaf != "~" else "")
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", raw).strip("-")[:48] or "ssh-project"
    if not name[0].isalnum():
        name = "s" + name
    taken, at, wanted = {row["id"] for row in rows}, 2, name
    while wanted in taken:
        wanted, at = f"{name}-{at}", at + 1
    return wanted


def ssh_config_hosts(config_path: Path | None = None) -> list[dict]:
    """Parse standard ~/.ssh/config Host aliases (including recursive Include) for quick SSH setup."""
    from harness.sdk import ssh as harness_ssh

    return harness_ssh.parse_ssh_config(config_path)


def _git(folder, *words) -> subprocess.CompletedProcess:
    from harness.sdk import hidden_window_kwargs, noninteractive_environment

    return subprocess.run(["git", "-C", str(folder), *words], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=120, stdin=subprocess.DEVNULL,
                          env=noninteractive_environment(), **hidden_window_kwargs())


def repository(folder) -> Path | None:
    """The root of the git repository `folder` is in, or None."""
    try:
        found = _git(folder, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(found.stdout.strip()) if found.returncode == 0 and found.stdout.strip() else None


def git_workspace_info(folder) -> dict:
    """Inspect a local git repository: current branch, local branches, and registered worktrees."""
    root = repository(folder)
    if root is None:
        return {"git": False, "root": "", "current_branch": "", "branches": [], "worktrees": []}
    cur = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if cur == "HEAD":
        cur = ""
    raw_branches = _git(root, "for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", "refs/heads").stdout.splitlines()
    branches = [b.strip() for b in raw_branches if b.strip()][:60]
    if cur and cur not in branches:
        branches.insert(0, cur)
    worktrees: list[dict] = []
    wt_out = _git(root, "worktree", "list", "--porcelain")
    if wt_out.returncode == 0:
        entry: dict = {}
        for line in [*wt_out.stdout.splitlines(), ""]:
            if not line.strip():
                if entry.get("path") and not entry.get("bare"):
                    p = Path(entry["path"])
                    try:
                        rp = str(p.resolve())
                    except OSError:
                        rp = str(p)
                    worktrees.append({
                        "path": rp,
                        "name": p.name or rp,
                        "branch": entry.get("branch", ""),
                        "head": entry.get("head", "")[:12],
                        "main": len(worktrees) == 0,
                    })
                entry = {}
                continue
            key, _, val = line.partition(" ")
            val = val.strip()
            if key == "worktree":
                entry["path"] = val
            elif key == "HEAD":
                entry["head"] = val
            elif key == "branch":
                entry["branch"] = val.removeprefix("refs/heads/")
            elif key == "bare":
                entry["bare"] = True
    return {"git": True, "root": str(root.resolve()), "current_branch": cur, "branches": branches, "worktrees": worktrees}


def copy(identity, chat, folder, *, base_branch: str | None = None, existing_path: str | None = None) -> dict:
    """Bind a chat to an isolated git worktree of `folder`:
    - When `existing_path` is provided, verifies it is a registered worktree of the same git
      repository and binds it with `managed=False` (never deleted when the chat is removed).
    - Otherwise creates a managed worktree at `worktrees/<chat>` on branch `harness/<chat>`,
      optionally branched from `base_branch`."""
    root = repository(folder)
    if root is None:
        raise ValueError("an isolated copy needs a git repository, and this folder is in none")
    resolved_folder = Path(folder).resolve()
    inside = resolved_folder.relative_to(root.resolve())

    if existing_path:
        wanted = Path(existing_path).expanduser().resolve()
        if not wanted.is_dir():
            raise ValueError("the chosen worktree directory does not exist")
        info = git_workspace_info(root)
        matched = next((wt for wt in info["worktrees"] if Path(wt["path"]).resolve() == wanted), None)
        if matched is None:
            raise ValueError("the chosen path is not a registered git worktree of this repository")
        branch = matched.get("branch") or _git(wanted, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        target_folder = (wanted / inside) if (wanted / inside).is_dir() else wanted
        return {
            "folder": str(target_folder),
            "root": str(wanted),
            "origin": str(resolved_folder),
            "branch": branch,
            "managed": False,
        }

    base = str(base_branch or "").strip()
    if base:
        if base.startswith("-") or ".." in base or any(ch.isspace() for ch in base):
            raise ValueError(f"invalid base branch {base!r}")
        verified = _git(root, "rev-parse", "--verify", "--quiet", base)
        if verified.returncode != 0:
            raise ValueError(f"base branch {base!r} does not exist in this repository")

    target = Path(identity.directory) / "worktrees" / identifier(chat)
    branch = f"harness/{identifier(chat)}"
    if not target.is_dir():
        target.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["worktree", "add", "-b", branch, str(target), *([base] if base else [])]
        made = _git(root, *cmd)
        if made.returncode != 0 and not base:  # the branch is there already (the copy was removed): on it again
            made = _git(root, "worktree", "add", str(target), branch)
        if made.returncode != 0:
            raise ValueError("git could not make the copy: " + " ".join((made.stderr or made.stdout).split())[:300])
    return {
        "folder": str(target / inside),
        "root": str(target),
        "origin": str(resolved_folder),
        "branch": branch,
        **({"base_branch": base} if base else {}),
        "managed": True,
    }


def drop_copy(meta: dict) -> bool:
    """Remove a chat's managed isolated copy when nothing in it is uncommitted (git refuses to
    remove one with changes; unmanaged pre-existing user worktrees are never removed)."""
    copied = meta.get("copy") or {}
    if copied.get("managed") is False:
        return False
    if not copied.get("root") or not copied.get("origin"):
        return False
    try:
        removed = _git(copied["origin"], "worktree", "remove", copied["root"]).returncode == 0
        if removed and str(copied.get("branch") or "").startswith("harness/"):
            _git(copied["origin"], "branch", "-d", copied["branch"])
        return removed
    except (OSError, subprocess.SubprocessError):
        return False


def worktree_status(meta: dict) -> dict:
    """Status of a chat's isolated git worktree: branch, base branch, ahead count, dirty files."""
    copied = meta.get("copy") or {}
    root, origin, branch = copied.get("root"), copied.get("origin"), copied.get("branch")
    if not root or not origin or not branch or not Path(root).is_dir():
        return {"is_worktree": False}
    base = copied.get("base_branch") or _git(origin, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "main"
    status = _git(root, "status", "--porcelain").stdout.splitlines()
    ahead_out = _git(origin, "rev-list", "--count", f"{base}..{branch}").stdout.strip()
    ahead = int(ahead_out) if ahead_out.isdigit() else 0
    return {"is_worktree": True, "branch": branch, "base_branch": base, "root": root,
            "origin": origin, "ahead": ahead, "dirty": len(status), "managed": copied.get("managed", True)}


def merge_copy(meta: dict) -> dict:
    """Merge a chat's isolated worktree branch back into its project's current branch."""
    info = worktree_status(meta)
    if not info.get("is_worktree"):
        raise ValueError("this chat does not work in a git worktree")
    if info["dirty"]:
        raise ValueError(f"commit or revert {info['dirty']} uncommitted change(s) in the worktree before merging")
    origin, branch, base = info["origin"], info["branch"], info["base_branch"]
    origin_dirty = _git(origin, "status", "--porcelain").stdout.splitlines()
    if origin_dirty:
        raise ValueError(f"project working tree ({base}) has uncommitted changes; commit or stash them first")
    merged = _git(origin, "merge", "--no-edit", branch)
    if merged.returncode != 0:
        _git(origin, "merge", "--abort")
        detail = " ".join((merged.stderr or merged.stdout).split())[:300]
        raise ValueError(f"merge conflict merging {branch} into {base}: {detail}")
    return {"merged": True, "branch": branch, "base_branch": base, "ahead": info["ahead"]}


def discard_copy(meta: dict) -> dict:
    """Force-remove a chat's managed isolated worktree and delete its harness/* branch."""
    info = worktree_status(meta)
    if not info.get("is_worktree"):
        raise ValueError("this chat does not work in a git worktree")
    if info.get("managed") is False:
        raise ValueError("this worktree belongs to your repository and was not created by The Harness")
    origin, root, branch = info["origin"], info["root"], info["branch"]
    removed = _git(origin, "worktree", "remove", "--force", root)
    if removed.returncode != 0:
        detail = " ".join((removed.stderr or removed.stdout).split())[:300]
        raise ValueError(f"could not remove worktree: {detail}")
    if branch.startswith("harness/"):
        _git(origin, "branch", "-D", branch)
    return {"discarded": True, "branch": branch}


def snapshot_folder(folder: Path | str | None) -> dict | None:
    """Create a lightweight, non-intrusive git snapshot of a working tree before a user turn.
    Uses `git stash create` (never touches HEAD, index, or `git stash list`) plus the list of
    pre-existing untracked files so rewinding can restore files accurately."""
    if not folder:
        return None
    root = repository(folder)
    if root is None:
        return None
    head = _git(root, "rev-parse", "--verify", "HEAD")
    if head.returncode != 0:
        return None
    head_sha = head.stdout.strip()
    stash = _git(root, "stash", "create")
    sha = stash.stdout.strip() if stash.returncode == 0 and stash.stdout.strip() else head_sha
    st = _git(root, "status", "--porcelain", "-uall")
    untracked = []
    if st.returncode == 0:
        for line in st.stdout.splitlines():
            if line.startswith("?? "):
                rel = line[3:].strip().strip('"').replace("\\", "/")
                if rel:
                    untracked.append(rel)
    return {"sha": sha, "head": head_sha, "root": str(root), "untracked": untracked[:500]}


def restore_folder(folder: Path | str | None, checkpoint: dict | None) -> bool:
    """Restore a git working tree to a previously captured snapshot_folder() checkpoint."""
    if not folder or not checkpoint or not checkpoint.get("sha"):
        return False
    root = repository(folder)
    if root is None:
        return False
    sha = str(checkpoint["sha"])
    if _git(root, "cat-file", "-e", sha).returncode != 0:
        raise ValueError(f"checkpoint {sha[:8]} is no longer present in git objects")
    # Restore tracked working tree files to the exact tree of `sha`, keeping HEAD and index clean
    res = _git(root, "read-tree", "--reset", "-u", sha)
    if res.returncode != 0:
        raise ValueError((res.stderr or res.stdout or "git read-tree failed").strip()[:300])
    _git(root, "reset", "--mixed", "HEAD")
    # Remove untracked files created after the checkpoint while preserving pre-existing untracked files
    keep_untracked = set(checkpoint.get("untracked") or ())
    st = _git(root, "status", "--porcelain", "-uall")
    if st.returncode == 0:
        base = root.resolve()
        for line in st.stdout.splitlines():
            if not line.startswith("?? "):
                continue
            rel = line[3:].strip().strip('"').replace("\\", "/")
            if not rel or rel in keep_untracked:
                continue
            target = (base / rel).resolve()
            if base in target.parents and target.exists():
                if target.is_dir():
                    from harness_agent.memory.state import rmtree_force
                    rmtree_force(target, ignore_errors=True)
                else:
                    try:
                        target.unlink()
                    except OSError:
                        pass
    return True


def proactive(identity, place: dict) -> str:
    """spaces.<id>.proactive for this identity: off, learn or do."""
    own = (identity.settings_section("spaces").get(place["id"]) or {}) if hasattr(identity, "settings_section") else {}
    value = own.get("proactive") or place.get("proactive")
    if value in PROACTIVE:
        return value
    if place.get("kind") == "space" and place.get("goal"):
        return "do"  # a group the owner gave it a goal in
    return DEFAULT_PROACTIVE.get(place.get("kind"), "off")


def is_explicit_off(identity, place: dict) -> bool:
    """True when `spaces.<id>.proactive` or `place['proactive']` was explicitly set to 'off'."""
    own = (identity.settings_section("spaces").get(place["id"]) or {}) if hasattr(identity, "settings_section") else {}
    value = own.get("proactive") if "proactive" in own else place.get("proactive")
    return value == "off"


class Place:
    """A connected place: tells the life what happens there (`tell(place, entry)`)."""

    single_body = False

    def __init__(self, row, tell):
        self.row, self.id, self.kind, self.tell = row, row["id"], row["kind"], tell
        self.online = False
        self.max_cascade_events = max(1, int(row.get("max_cascade_events") or DEFAULT_MAX_CASCADE_EVENTS))
        self.cascade_truncations = 0
        self.world_engine = None

    def bind_world(self, world_engine) -> None:
        """Bind this place to a `WorldEngine` instance for ontology-consistent state tracking."""
        self.world_engine = world_engine

    def bound_cascade_events(self, events) -> tuple[list, int]:
        """Enforce `max_cascade_events` conservation cap on a single propagation batch."""
        items = list(events or ())
        if len(items) <= self.max_cascade_events:
            return items, 0
        truncated = len(items) - self.max_cascade_events
        self.cascade_truncations += 1
        return items[: self.max_cascade_events], truncated

    def start(self) -> None:
        self.online = True

    def close(self) -> None:
        self.online = False

    def describe(self) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.row.get("title"), "online": self.online,
                "single_body": self.single_body}


class SpacePlace(Place):
    """A space entered at its address; started first when a package serves it.

    It follows its connection: offline while the connection is down, online again when the
    participant is back with its presence. When the space restarted (the presence could not be
    resumed) it enters again; when the space did not come back within `reconnect_for` seconds, or
    the process serving it ended, it connects again (starting that process again), at once when
    the place had been up for a while, else after `retry` seconds, doubling up to RETRY_MAX. Either
    way the life hears every entry after the last one it heard."""

    _CHILD_GRACE_SECONDS = 3.0

    def __init__(self, row, tell, *, key=None, folder=None, act_timeout=ACT_SECONDS, reconnect_for=None,
                 retry=RETRY_SECONDS):
        super().__init__(row, tell)
        self.key, self.folder = key, folder
        # act_timeout: how long an action's outcome is waited for; reconnect_for: how long a
        # dropped connection may take to come back (None: the environment's default).
        self.act_timeout, self.reconnect_for, self.retry = act_timeout, reconnect_for, retry
        self.environment = None
        self.presence = None
        self.child = None
        self._child_tree = None
        self._child_grace = self._CHILD_GRACE_SECONDS
        self._child_cleanup_lock = threading.Lock()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._entering = None    # the token of the thread that is entering
        self._after = None       # where the life was in the space's record when the place lost it
        self._wait = retry       # how long to wait before the next try
        self._entered = 0.0      # when it was entered last (time.monotonic)
        self._told = None        # the reason it is offline, as last told

    def _serve(self) -> str:
        args = [sys.executable, "-m", "harness.space.serve", *self.row["serve"]]
        if self.key is not None and "--owner" not in args:
            # The identity this account belongs to may take the owner role there.
            args += ["--owner", self.key.identity]
        from harness.sdk import ProcessTree, hidden_window_kwargs, python_path

        log = Path(self.folder or ".") / "logs" / f"place-{self.id}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        secrets = {}
        if self.row.get("secrets"):
            from harness.sdk import Credentials, data

            kept = Credentials(data())
            secrets = {name: kept.secret(key) for name, key in self.row["secrets"].items() if kept.secret(key)}

        spawn_kwargs = hidden_window_kwargs() if os.name == "nt" else {"start_new_session": True}
        env = {
            **os.environ,
            **secrets,
            "PYTHONPATH": python_path(os.environ.get("PYTHONPATH")),
            "HARNESS_SPACE_WATCH_STDIN": "1",
        }
        with log.open("ab") as stderr_log:
            child = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_log,
                cwd=self.folder,
                env=env,
                **spawn_kwargs,
            )
        try:
            tree = ProcessTree(child)
        except Exception:
            self._terminate_child(child, None)
            raise
        with self._lock:
            if self._stop.is_set():
                stopped_early = True
            else:
                stopped_early = False
                self.child = child
                self._child_tree = tree
        if stopped_early:
            self._terminate_child(child, tree)
            raise RuntimeError(f"the space of {self.id} was closed while starting")
        # Keep child.stdout open after reading the ready line until _watch()/_stop_child()
        # closes it so the child never hits a premature broken pipe during normal operation.
        try:
            line = child.stdout.readline()
        except (OSError, ValueError):
            line = b""
        if not line:
            raise RuntimeError(f"the space of {self.id} did not start (exit {child.poll()})")
        return json.loads(line)["space"]

    def start(self) -> None:
        self._begin()

    def _begin(self, delay=0.0, *, closing=None) -> None:
        """Enter on a thread of its own, one at a time: after closing the environment it lost
        (and the process that served it) and waiting `delay` seconds."""
        with self._lock:
            if self._entering is not None or self._stop.is_set():
                return
            self._entering = token = object()
        threading.Thread(target=self._enter, args=(token, delay, closing), name=f"place-{self.id}",
                         daemon=True).start()

    def _enter(self, token, delay=0.0, closing=None) -> None:
        from harness.sdk import SpaceEnvironment

        try:
            if closing is not None:
                closing.close()
                self._stop_child()
            if delay and self._stop.wait(delay):
                return
            while not self._stop.is_set():
                environment = None
                try:
                    address = self.row.get("address") or self._serve()
                    role = "owner" if self.row.get("serve") and self.key is not None else None
                    options = {} if self.reconnect_for is None else {"reconnect_for": self.reconnect_for}
                    environment = SpaceEnvironment.connect(address, key=self.key, timeout=60, role=role, **options)
                    environment.on_connection(lambda change, environment=environment:
                                              self._connection(environment, change))
                    environment.listen(lambda entry: self.tell(self.id, entry), after=self._after)
                    environment.on_outcome(lambda outcome, verb: self.tell(self.id, {
                        "type": "asp.outcome", "verb": verb, "end": getattr(outcome.end, "value", outcome.end),
                        "reason": getattr(outcome.reason, "code", None) if outcome.reason else None,
                        "source": f"presence/{self.presence}"}))
                    with self._lock:
                        stopped = self._stop.is_set()
                        child = self.child
                        if not stopped:   # entered: losing it from now on enters again
                            self.environment, self.presence = environment, environment.presence
                            self._entered, self._entering = time.monotonic(), None
                    if stopped:
                        environment.close()
                        self._stop_child()
                        return
                    self._set_online(True, environment)
                    self._watch(child, environment)
                    return
                except Exception as error:  # an environment that is not there yet: tried again, less often
                    if environment is not None:
                        environment.close()
                    self._set_online(False, reason=f"{type(error).__name__}: {error}")
                    self._stop_child()
                    if self._stop.wait(self._wait):
                        return
                    self._wait = min(self._wait * 2, RETRY_MAX)
        finally:
            with self._lock:
                if self._entering is token:
                    self._entering = None

    def _connection(self, environment, change) -> None:
        """What came of the connection to the space (SpaceEnvironment.on_connection), on its
        participant's thread."""
        if environment is not self.environment or self._stop.is_set():
            return
        if change == "disconnect":
            self._set_online(False, reason="the connection to the space dropped")
        elif change == "reconnect":
            self._set_online(True, environment)
        elif change == "lost":
            self._set_online(False, reason="the space restarted")
            threading.Thread(target=self._again, args=(environment,), name=f"place-{self.id}", daemon=True).start()
        elif change == "gone":
            self._lose(environment, "the space did not come back")

    def _again(self, environment) -> None:
        """Enter the space that restarted again: a new presence, listening on from the last entry."""
        try:
            environment.enter()
        except Exception as error:
            self._lose(environment, f"the space restarted and could not be entered again ({type(error).__name__}: "
                                    f"{error})")
            return
        with self._lock:
            if environment is not self.environment:
                return
            self.presence = environment.presence
            self._entered = time.monotonic()
        self._set_online(True, environment)

    def _lose(self, environment, reason) -> None:
        """The place lost `environment` for good: offline, and connected again."""
        with self._lock:
            if environment is not self.environment or self._stop.is_set():
                return
            self.environment = None
            self._after = environment.position()
            if time.monotonic() - self._entered >= self._wait:
                delay, self._wait = 0.0, self.retry   # it had been up for a while: again at once
            else:
                delay, self._wait = self._wait, min(self._wait * 2, RETRY_MAX)
        self._set_online(False, reason=reason)
        self._begin(delay, closing=environment)

    def _watch(self, child, environment) -> None:
        """When the process that serves the space ends, the place has lost it."""
        if child is None:
            return

        def wait():
            code = child.wait()
            with self._child_cleanup_lock:
                with self._lock:
                    tree = self._child_tree if self.child is child else None
                    if self.child is child:
                        self._child_tree = None
                if tree is not None:
                    tree.terminate(force=False, grace=0.5)
                stdin = getattr(child, "stdin", None)
                if stdin is not None:
                    with contextlib.suppress(OSError, ValueError):
                        stdin.close()
                stdout = getattr(child, "stdout", None)
                if stdout is not None:
                    with contextlib.suppress(OSError, ValueError):
                        stdout.close()
            self._lose(environment, f"the process serving the space ended (exit {code})")

        threading.Thread(target=wait, name=f"place-{self.id}-serve", daemon=True).start()

    def _terminate_child_locked(self, child, tree) -> None:
        """Gracefully signal stdin EOF, wait briefly, then terminate the process tree.
        Caller must hold `self._child_cleanup_lock`."""
        stdin = getattr(child, "stdin", None) if child is not None else None
        if stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                stdin.close()
        if child is not None and child.poll() is None and stdin is not None:
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                child.wait(timeout=self._child_grace)
        if tree is not None:
            if child is None or child.poll() is None:
                tree.terminate(force=True)
            else:
                tree.terminate(force=False, grace=0.5)
        elif child is not None and child.poll() is None:
            with contextlib.suppress(OSError):
                child.terminate()
            try:
                child.wait(10)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    child.kill()
                with contextlib.suppress(OSError):
                    child.wait(5)
        if child is not None:
            stdout = getattr(child, "stdout", None)
            if stdout is not None:
                with contextlib.suppress(OSError, ValueError):
                    stdout.close()

    def _terminate_child(self, child, tree) -> None:
        with self._child_cleanup_lock:
            self._terminate_child_locked(child, tree)

    def _stop_child(self) -> None:
        with self._child_cleanup_lock:
            with self._lock:
                child = self.child
                tree, self._child_tree = self._child_tree, None
            if child is None and tree is None:
                return
            self._terminate_child_locked(child, tree)

    def _set_online(self, online, environment=None, *, reason=None) -> None:
        """Online (with `environment`, while it is the place's and connected with its presence)
        or offline, told to the life when that changes (and when it is offline for another
        reason; a reason is told once, not every try)."""
        with self._lock:
            if online and (environment is not self.environment or not environment.connected):
                return
            tell = online != self.online or (not online and reason != self._told)
            self.online, self._told = online, (None if online else reason)
        if tell:
            self.tell(self.id, {"type": "place.online", "data": {"online": True}, "source": "place"} if online
                      else {"type": "place.offline", "data": {"reason": reason}, "source": "place"})

    def vocabulary(self) -> dict:
        return self.environment.vocabulary() if self.environment is not None else {}

    def act(self, verb, args=None, object=None) -> dict:
        """One action in the space: its outcome as the space gave it (id, end, result, reason
        with code, text and data, effects, known, unconfirmed, seq). When none comes within
        `act_timeout` seconds, an unknown outcome that says the action may still finish and
        names its ID; the life is told its outcome if it comes."""
        from harness.sdk import outcome_message

        environment = self.environment
        if environment is None or not self.online:
            return {"end": "refused", "reason": {
                "code": "closed", "text": f"the place is offline: {self._told}" if self._told
                else "the place is not connected"}}

        def late(outcome, presence=self.presence):
            message = outcome_message(outcome)
            self.tell(self.id, {"type": "asp.outcome", "verb": verb, "end": message.get("end"),
                                "reason": (message.get("reason") or {}).get("code"), "data": message,
                                "source": f"presence/{presence}"})

        return outcome_message(environment.attempt(verb, args or {}, object=object, timeout=self.act_timeout,
                                                   late=late))

    def close(self) -> None:
        with self._lock:
            self._stop.set()
            environment, self.environment = self.environment, None
        if environment is not None:
            environment.close()
        self._stop_child()
        super().close()


class FolderPlace(Place):
    """A project folder: its changes are events; its declared check, run after a change,
    ends with an outcome (done when it passes, failed with its output when not)."""

    def __init__(self, row, tell):
        super().__init__(row, tell)
        self.folder = Path(row["folder"])
        self._stop = threading.Event()
        self._seen = None
        self._git = None
        self._watcher = None
        self._thread = None

    def describe(self) -> dict:
        # where it is, and whether a chat can work in an isolated copy of it (a git worktree)
        if self._git is None:
            self._git = repository(self.folder) is not None
        return {**super().describe(), "folder": str(self.folder), "git": self._git}

    def _walk_files(self, start_dir: Path, rel_prefix: str, extra: frozenset[str]) -> dict[str, int]:
        from harness.sdk import approval as approval_ssot

        found: dict[str, int] = {}
        stack: list[tuple[str, str]] = [(str(start_dir), rel_prefix)]
        while stack and not self._stop.is_set():
            cur_dir, prefix = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        name = entry.name
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if not _ignored_dir_name(name, extra):
                                    stack.append((entry.path, f"{prefix}{name}/"))
                            elif entry.is_file(follow_symlinks=False):
                                rel = f"{prefix}{name}"
                                if approval_ssot.is_ephemeral_acp_hook_path(rel):
                                    continue
                                found[rel] = entry.stat(follow_symlinks=False).st_mtime_ns
                        except OSError:
                            pass
            except OSError:
                pass
        return found

    def _snapshot(self) -> dict[str, int]:
        """Fast recursive os.scandir snapshot skipping VCS, caches, build artifacts, worktrees,
        Harness-managed ephemeral ACP hook configs, and top-level .gitignore directories."""
        return self._walk_files(self.folder, "", _gitignore_dirs(self.folder))

    def _snapshot_subtree(self, rel_dir: str, extra: frozenset[str]) -> dict[str, int]:
        """Snapshot non-ignored regular files inside a relative subdirectory `rel_dir`."""
        norm = rel_dir.replace("\\", "/").strip("/")
        if not norm or _ignored_rel(norm, extra):
            return {}
        st = _lstat_rel(self.folder, norm)
        if st is None or not stat.S_ISDIR(st.st_mode):
            return {}
        return self._walk_files(self.folder / norm, f"{norm}/", extra)

    def _reconcile_win_events(
        self,
        events: list[tuple[int, str]],
        seen: dict[str, int],
        extra: frozenset[str],
    ) -> tuple[set[str], frozenset[str]]:
        """Reconcile raw ReadDirectoryChangesW (action, rel_path) events against `seen`
        with 100% POSIX `_snapshot()` regular-file parity."""
        if any(action == 0 and not raw for action, raw in events):
            extra = _gitignore_dirs(self.folder)
            now = self._snapshot()
            changed = {path for path in set(now) | set(seen) if now.get(path) != seen.get(path)}
            seen.clear()
            seen.update(now)
            return changed, extra

        real_changes: set[str] = set()
        for action, raw in events:
            norm = raw.replace("\\", "/").strip("/")
            if not norm:
                continue
            if norm == ".gitignore":
                extra = _gitignore_dirs(self.folder)
                for key in [k for k in seen if _ignored_rel(k, extra)]:
                    del seen[key]
            if _ignored_rel(norm, extra):
                seen.pop(norm, None)
                continue

            st = _lstat_rel(self.folder, norm)
            if st is not None and stat.S_ISREG(st.st_mode):
                prefix = f"{norm}/"
                for key in [k for k in seen if k.startswith(prefix)]:
                    del seen[key]
                    real_changes.add(key)
                seen[norm] = st.st_mtime_ns
                real_changes.add(norm)
            elif st is not None and stat.S_ISDIR(st.st_mode):
                if norm in seen:
                    del seen[norm]
                    real_changes.add(norm)
                if action == _WinDirWatcher.FILE_ACTION_MODIFIED:
                    continue
                sub = self._snapshot_subtree(norm, extra)
                prefix = f"{norm}/"
                for key in [k for k in seen if k.startswith(prefix) and k not in sub]:
                    del seen[key]
                    real_changes.add(key)
                for key, mtime_ns in sub.items():
                    if seen.get(key) != mtime_ns:
                        seen[key] = mtime_ns
                        real_changes.add(key)
            else:
                if norm in seen:
                    del seen[norm]
                    real_changes.add(norm)
                prefix = f"{norm}/"
                for key in [k for k in seen if k.startswith(prefix)]:
                    del seen[key]
                    real_changes.add(key)
        return real_changes, extra

    def start(self) -> None:
        # Non-blocking startup: never stall host/life boot walking huge repositories synchronously.
        self.online = True
        self._thread = threading.Thread(target=self._watch, name=f"place-{self.id}", daemon=True)
        self._thread.start()
        if self.row.get("check"):
            # Where the check stands when it is connected (or the life starts again).
            threading.Thread(target=self.check, name=f"check-{self.id}", daemon=True).start()

    def _git_snapshot(self) -> dict | None:
        """Lightweight bounded git snapshot (branch, HEAD, dirty count); called ONLY on
        connect and after debounced file changes, never on empty polls."""
        if not (self.folder / ".git").exists():
            return None
        from harness.sdk import hidden_window_kwargs

        flags = hidden_window_kwargs()
        try:
            br = subprocess.run(
                ["git", "-C", str(self.folder), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True, text=True, timeout=0.5, stdin=subprocess.DEVNULL, **flags,
            )
            if br.returncode != 0:
                return None
            head = subprocess.run(
                ["git", "-C", str(self.folder), "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, timeout=0.5, stdin=subprocess.DEVNULL, **flags,
            )
            st = subprocess.run(
                ["git", "-C", str(self.folder), "status", "--porcelain"],
                capture_output=True, text=True, timeout=0.5, stdin=subprocess.DEVNULL, **flags,
            )
            dirty_lines = [ln for ln in (st.stdout or "").splitlines() if ln.strip()] if st.returncode == 0 else []
            return {
                "branch": br.stdout.strip(),
                "head": head.stdout.strip() if head.returncode == 0 else "",
                "dirty": len(dirty_lines),
            }
        except (OSError, subprocess.SubprocessError):
            return None

    def _raw_file_hashes(self, files: list[str]) -> dict[str, str]:
        """Compute strict raw-byte SHA-256 digests for existing regular files under `self.folder`."""
        from harness_agent.places.world_engine import raw_bytes_sha256, validate_relative_path

        out: dict[str, str] = {}
        for rel in files:
            ok, clean, target = validate_relative_path(rel, root=self.folder)
            if not ok or target is None or not target.is_file():
                continue
            try:
                _raw, digest = raw_bytes_sha256(target)
                out[clean] = digest
            except OSError:
                continue
        return out

    def _emit_changes(self, pending: set[str]) -> None:
        files = sorted(pending)[:50]
        git_info = self._git_snapshot()
        file_hashes = self._raw_file_hashes(files)
        payload = {
            "files": files,
            **({"file_hashes": file_hashes} if file_hashes else {}),
            **({"git": git_info} if git_info else {}),
        }
        self.tell(self.id, {"type": "folder.changed", "data": payload, "source": "outside"})
        if self.row.get("check") and not all(fnmatch.fnmatch(f, "*.md") for f in files):
            self.check()

    def _watch_windows(self, watcher_factory=None) -> bool:
        """Use native Windows ReadDirectoryChangesW when available (0% idle CPU)."""
        if (watcher_factory is None and os.name != "nt") or not self.folder.is_dir():
            return False
        factory = _WinDirWatcher if watcher_factory is None else watcher_factory
        try:
            watcher = factory(self.folder)
        except OSError:
            return False
        self._watcher = watcher
        try:
            if hasattr(watcher, "_arm"):
                watcher._arm()
            extra = _gitignore_dirs(self.folder)
            seen = self._snapshot()
            self._seen = seen
            pending: set[str] = set()
            since = 0.0
            while not self._stop.is_set():
                wait_for = None
                if pending:
                    left = QUIET_SECONDS - (time.monotonic() - since)
                    if left <= 0:
                        batch = set(pending)
                        pending.clear()
                        self._emit_changes(batch)
                        continue
                    wait_for = left
                if hasattr(watcher, "wait_events"):
                    events = watcher.wait_events(timeout=wait_for)
                else:
                    raw_changes = watcher.wait_changes(timeout=wait_for)
                    events = (
                        None
                        if raw_changes is None
                        else [(_WinDirWatcher.FILE_ACTION_MODIFIED, p) for p in raw_changes]
                    )
                if events is None:
                    break
                if events:
                    real_changes, extra = self._reconcile_win_events(events, seen, extra)
                    if real_changes:
                        pending |= real_changes
                        since = time.monotonic()
        except OSError:
            return False
        finally:
            watcher.close()
            if self._watcher is watcher:
                self._watcher = None
        return True

    def _watch_poll(self) -> None:
        """Adaptive os.scandir polling fallback for platforms without native recursive watching."""
        if self._seen is None:
            self._seen = self._snapshot()
        pending: set[str] = set()
        since = 0.0
        scan_seconds = 0.0
        while not self._stop.is_set():
            wait_for = min(LOOK_SECONDS, QUIET_SECONDS) if pending else max(LOOK_SECONDS, scan_seconds * 4.0)
            if self._stop.wait(wait_for):
                break
            began = time.monotonic()
            now = self._snapshot()
            scan_seconds = time.monotonic() - began
            if self._stop.is_set():
                break
            changed = {path for path in set(now) | set(self._seen) if now.get(path) != self._seen.get(path)}
            self._seen = now
            if changed:
                pending |= changed
                since = time.monotonic()
                continue
            if pending and time.monotonic() - since >= QUIET_SECONDS:
                batch = set(pending)
                pending.clear()
                self._emit_changes(batch)

    def _watch(self) -> None:
        if self._watch_windows():
            return
        if not self._stop.is_set():
            self._watch_poll()

    def check(self) -> dict:
        """Run the declared check now: an outcome of the verb folder.check."""
        command = self.row["check"]
        started = time.time()
        try:
            from harness.sdk import hidden_window_kwargs, noninteractive_environment

            done = subprocess.run(command, shell=True, cwd=self.folder, capture_output=True, text=True,
                                  timeout=float(self.row.get("check_timeout") or 900), encoding="utf-8",
                                  errors="replace", stdin=subprocess.DEVNULL, env=noninteractive_environment(),
                                  **hidden_window_kwargs())
            end = "done" if done.returncode == 0 else "failed"
            output = (done.stdout + done.stderr)[-4000:]
            code = done.returncode
        except subprocess.TimeoutExpired:
            end, output, code = "failed", "the check ran out of time", None
        outcome = {"type": "asp.outcome", "verb": "folder.check", "end": end, "source": "place",
                   "data": {"command": command, "exit": code, "output": output, "seconds": round(time.time() - started, 1)}}
        self.tell(self.id, outcome)
        return outcome

    def close(self) -> None:
        self._stop.set()
        watcher = self._watcher
        if watcher is not None:
            watcher.close()
        super().close()


class SshPlace(Place):
    """A remote project connected over SSH (user@host:/path)."""

    def __init__(self, row, tell):
        super().__init__(row, tell)
        self.host = str(row.get("host") or "")
        self.user = str(row.get("user") or "")
        self.port = row.get("port")
        self.folder = str(row.get("folder") or "~")
        self.target = str(row.get("target") or (f"{self.user}@{self.host}" if self.user else self.host))

    def describe(self) -> dict:
        return {
            **super().describe(),
            "host": self.host,
            "user": self.user,
            "port": self.port,
            "folder": self.folder,
            "target": self.target,
            "ssh": True,
            "git": False,
        }


class TaskPlace(Place):
    """A browser or the desktop: reached through the task engine's environment of that kind."""

    def __init__(self, row, tell):
        super().__init__(row, tell)
        self.single_body = row["kind"] in SINGLE_BODY


def open_place(row, tell, *, key=None, folder=None) -> Place:
    if row["kind"] == "space":
        return SpacePlace(row, tell, key=key, folder=folder)
    if row["kind"] == "folder":
        return FolderPlace(row, tell)
    if row["kind"] == "ssh":
        return SshPlace(row, tell)
    return TaskPlace(row, tell)
