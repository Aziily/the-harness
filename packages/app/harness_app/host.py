"""What the app package gives the session host (the core calls these by name,
harness/extensions.py, and imports nothing of this package):

    pages    the app at / (ui/static/)
    api      /api/app/<name> beside the core's own /api/app/... routes:
               elsewhere  GET: the OpenClaw and Hermes agents on this computer; POST {kind}:
                          bring one over as a new identity (the agent package's take.py)
               persona    an identity's persona files (IDENTITY.md, SOUL.md, USER.md, MEMORY.md);
                          POST {identity, file, text} writes one
               skill      a skill's own files (SKILL.md and its program) for What it learned
               place      what a place chat works in: its folder's changes (git diff) and files
               about      the version, the identity's fingerprint and where its files are
               update     the desktop app's own update (update.py): what the page shows, and
                          the desktop shell's reports and the owner's Restart to update
    focus    bring the desktop shell's window to the front

The page reads and writes only the host's API; the agent's life runs in the host whether
or not a page is open."""
from pathlib import Path
import json
import mimetypes
import os
import posixpath
import re
import shutil
import subprocess
import sys
from urllib.parse import unquote, urlparse

from harness import sdk
from harness.sdk import hidden_window_kwargs

from .shell import focus  # noqa: F401  (extensions.focus)
from . import preview as _preview
from . import terminal as _terminal
from .attachments import PDF_MIME, file_response, serve_attachment as attachments
from .github_star import github_star
from .overview import overview
from .update import update

pages = {"/": "index.html"}

STATIC = Path(__file__).resolve().parents[1] / "ui" / "static"
PERSONA = ("IDENTITY.md", "SOUL.md", "USER.md", "MEMORY.md")
# Bytes of a diff the Changes tab shows.
DIFF_LIMIT = 400_000


def _one(body, key, default=None):
    value = body.get(key, default)
    return value[0] if isinstance(value, list) else value


def _agent(name):
    """The agent package's API handler `name`, or None when that package is not here."""
    for package, module in sdk.hosts():
        if package.name == "agent":
            return (getattr(module, "api", None) or {}).get(name)
    return None


def _life(server, identity):
    service = (getattr(server, "background", None) or {}).get("agent")
    if service is None:
        return None
    try:
        return service.life(identity)
    except Exception:
        return None


def _identity_row(server, identity):
    rows = (_agent("identities") or (lambda server, body: []))(server, {})
    chosen = identity or next((row["id"] for row in rows if row.get("current")), None)
    row = next((row for row in rows if row["id"] == chosen), None)
    if row is None:
        raise ValueError(f"no identity {chosen!r}")
    return row


def _elsewhere() -> list:
    try:
        from harness_agent.identity.take import found_elsewhere
    except ImportError:
        return []
    return found_elsewhere()


def elsewhere(server, body):
    """The OpenClaw and Hermes agents on this computer ("bring it over"); POST {kind}: a new
    identity from one: persona, memory and skills, never its channel tokens or keys."""
    kind = _one(body, "kind")
    if kind:
        from harness_agent.identity.take import import_from

        return import_from(str(kind))
    return {"found": _elsewhere()}


def persona(server, body):
    row = _identity_row(server, _one(body, "identity"))
    folder = Path(row["folder"])
    if body.get("file") is not None and body.get("text") is not None:
        name = str(body["file"])
        if name not in PERSONA:
            raise ValueError(f"a persona file is one of {', '.join(PERSONA)}")
        (folder / name).write_text(str(body["text"]), encoding="utf-8")
    return {"identity": row["id"], "folder": f"agents/{row['id']}/",
            "avatar_preset": row.get("avatar_preset") or "ghost-cyan",
            "has_avatar": bool(row.get("has_avatar")),
            "avatar_mtime": float(row.get("avatar_mtime") or 0.0),
            "files": [{"name": name, "text": (folder / name).read_text(encoding="utf-8")
                       if (folder / name).is_file() else ""} for name in PERSONA]}


def avatar(server, body):
    """Proxy GET/POST /api/app/avatar to the agent package's avatar SSOT handler."""
    fn = _agent("avatar")
    if fn is None:
        raise ValueError("agent package is not available")
    return fn(server, body)


def skill(server, body):
    """GET {identity?, scope?, name}: the files of a bot-learned skill or a global/package skill."""
    raw_name = str(_one(body, "name") or "").strip()
    scope = str(_one(body, "scope") or "").strip().lower()
    if (
        not raw_name
        or raw_name in (".", "..")
        or "/" in raw_name
        or "\\" in raw_name
        or ":" in raw_name
        or "\x00" in raw_name
    ):
        raise ValueError(f"no skill {raw_name!r}")

    def _read_folder(folder: Path, allowed_root: Path | None = None):
        if folder.is_symlink():
            return None
        resolved = folder.resolve()
        if allowed_root is not None and allowed_root.resolve() not in resolved.parents:
            return None
        if not resolved.is_dir():
            return None
        out = []
        for path in sorted(resolved.iterdir()):
            if path.is_symlink():
                continue
            try:
                if path.is_file() and path.suffix in (".md", ".py", ".toml") and path.stat().st_size < 64_000:
                    out.append({"name": path.name, "text": path.read_text(encoding="utf-8", errors="replace")})
            except OSError:
                continue
        return out

    files = None
    if scope != "global" and _one(body, "identity"):
        row = _identity_row(server, _one(body, "identity"))
        skills_root = Path(row["folder"]) / "skills"
        local_folder = skills_root / raw_name
        if local_folder.is_symlink():
            raise ValueError(f"no skill {raw_name!r}")
        files = _read_folder(local_folder, skills_root)
    if files is None:
        data_dir = Path(getattr(getattr(server, "app", None), "directory", None) or sdk.data())
        global_root = data_dir / "skills"
        files = _read_folder(global_root / raw_name, global_root)
    if files is None:
        app_obj = getattr(server, "app", None)
        if app_obj is not None and hasattr(app_obj, "skills"):
            for item in (app_obj.skills() or {}).get("skills") or ():
                if item.get("name") == raw_name and item.get("path"):
                    cand = Path(item["path"])
                    files = _read_folder(cand)
                    break
    if files is None:
        raise ValueError(f"no skill {raw_name!r}")
    return {"name": raw_name, "files": files}


def _place_folder(server, identity, chat, *, place_id=None):
    life = _life(server, identity)
    if life is None:
        return None
    if chat:
        meta = life.chats.meta(chat)
        pid = meta.get("place")
        copy_folder = (meta.get("copy") or {}).get("folder")
    else:
        pid = place_id
        copy_folder = None
    place = life.places.get(pid) if pid else None
    row = getattr(place, "row", None) or {}
    folder = row.get("folder") if row.get("kind") == "folder" else None
    if folder and copy_folder:
        folder = copy_folder  # this chat works in an isolated copy of the project
    if folder and Path(folder).is_dir():
        return Path(folder)
    if not pid and chat:
        try:
            ws = life.identity.workspace_dir(create=(chat == "main"))
            if ws.is_dir():
                return ws
        except (OSError, ValueError):
            return None
    return None


def folders(server, body):
    """GET {path}: the folders inside `path` on this computer, to choose a project from as an
    editor's "Open Folder" lists them: {path, parent, folders: [{name, path, git}], roots}.
    Without `path`: the home folder. Hidden folders are left out; `git` says a repository
    starts there. `roots`: the home folder and, on Windows, the drives."""
    import os
    import string

    from harness.sdk import Problem

    given = str(_one(body, "path") or "").strip()
    here = Path(given).expanduser() if given else Path.home()
    if not here.is_dir():
        raise Problem(f"there is no folder {given!r}", "give the path of a folder that exists", code="no_folder")
    here = here.resolve()
    rows = []
    try:
        for item in sorted(here.iterdir(), key=lambda entry: entry.name.lower()):
            try:
                if item.name.startswith((".", "$")) or not item.is_dir():
                    continue
                rows.append({"name": item.name, "path": str(item), "git": (item / ".git").exists()})
            except OSError:
                continue
            if len(rows) >= 500:
                break
    except OSError as error:
        raise Problem(f"{here} cannot be read: {error.strerror or error}", "choose another folder",
                      code="folder_unreadable") from None
    roots = [str(Path.home())]
    if os.name == "nt":
        roots += [f"{letter}:\\" for letter in string.ascii_uppercase if Path(f"{letter}:\\").exists()]
    return {"path": str(here), "parent": str(here.parent) if here.parent != here else None, "folders": rows,
            "git": (here / ".git").exists(), "roots": roots}


def place(server, body):
    """GET {identity, chat?, place?}: the folder the chat's or draft's place works in, its changes and its files."""
    identity = _identity_row(server, _one(body, "identity"))["id"]
    folder = _place_folder(server, identity, _one(body, "chat") or None, place_id=_one(body, "place") or None)
    if folder is None:
        return {"folder": None, "diff": "", "files": []}
    diff = ""
    try:
        diff = subprocess.run(["git", "-C", str(folder), "diff", "HEAD"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=15, stdin=subprocess.DEVNULL,
                              **hidden_window_kwargs()).stdout[:DIFF_LIMIT]
    except (OSError, subprocess.SubprocessError):
        diff = ""
    def _safe_is_dir(p: Path) -> bool:
        try:
            return p.is_dir()
        except OSError:
            return False

    files = []
    for path in sorted(folder.iterdir(), key=lambda item: (not _safe_is_dir(item), item.name.lower()))[:2000]:
        if path.name.startswith("."):
            continue
        try:
            is_dir = path.is_dir()
            st = path.stat()
        except OSError:
            continue
        files.append({"name": path.name, "dir": is_dir, "size": None if is_dir else st.st_size,
                      "modified": st.st_mtime})
    return {"folder": folder.name, "diff": diff, "files": files}


# Which `harness` a new terminal runs (shell.command): asking another install for its
# version takes a second or two, so a request is answered with what was found last and the
# answer is found again in the background.
_COMMAND = {"found": None, "at": 0.0, "busy": False}
COMMAND_SECONDS = 60.0


def _command():
    """What shell.command() found last (None the first time, and where the desktop shell's
    part of this package is not there), found again behind the request when it is old."""
    import threading
    import time

    from . import shell

    find = getattr(shell, "command", None)
    if find is None:
        return None

    def refresh():
        try:
            _COMMAND["found"] = find()
        except Exception:  # noqa: BLE001 - the page shows the version without it
            pass
        finally:
            _COMMAND.update(at=time.time(), busy=False)

    if not _COMMAND["busy"] and time.time() - _COMMAND["at"] > COMMAND_SECONDS:
        _COMMAND["busy"] = True
        threading.Thread(target=refresh, name="which-harness", daemon=True).start()
    return _COMMAND["found"]


def about(server, body):
    version = sdk.version

    try:  # the build's own version on a channel that numbers its builds (0.87.0-dev.412)
        from harness.sdk import channel

        version = channel.version()
    except ImportError:  # a core from before channels
        pass
    row = _identity_row(server, _one(body, "identity"))
    downloads = Path.home() / "Downloads"
    fingerprint = None
    workspace = None
    workspaces_root = None
    try:
        from harness_agent.memory.state import Identity

        ident = Identity(row["id"], create=False)
        fingerprint = ident.to_dict(verbose=True).get("fingerprint")
        workspace = ident.workspace_snapshot()
        workspaces_root = str((ident.root.parent / "workspaces").resolve())
    except Exception:
        fingerprint = None
        workspace = None
        workspaces_root = None
    return {"version": version, "identity": row["id"], "name": row.get("name"), "fingerprint": fingerprint,
            "folder": f"agents/{row['id']}/", "workspace": workspace,
            "workspaces_root": workspaces_root, "home_dir": str(Path.home()),
            "save_to": str(downloads if downloads.is_dir() else Path.home()),
            # The `harness` a new terminal runs ({path, mine, version, fix, ...}); null until it was found.
            "command": _command()}


_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", "target", ".mypy_cache"})
_FILE_LIMIT = 512 * 1024
_LANG_BY_EXT = {
    ".py": "python", ".js": "javascript", ".mjs": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".jsx": "javascript", ".json": "json", ".toml": "ini", ".yaml": "yaml", ".yml": "yaml", ".md": "markdown",
    ".rs": "rust", ".go": "go", ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".java": "java",
    ".sh": "bash", ".ps1": "powershell", ".css": "css", ".html": "xml", ".xml": "xml", ".sql": "sql",
}


def _safe_inside(root: Path, rel: str) -> Path:
    base = root.resolve()
    target = (base / str(rel or "").lstrip("/\\")).resolve()
    if target != base and base not in target.parents:
        raise ValueError("path must stay inside the project folder")
    return target


def _git_run(folder: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=15, stdin=subprocess.DEVNULL,
                          **hidden_window_kwargs())


_GIT_CONFLICT_CODES = frozenset({"UU", "AA", "DD", "AU", "UA", "DU", "UD", "U"})


def _dir_git_status(status: dict[str, str], prefix: str) -> str:
    """Propagate highest-priority git status from descendants to a directory (VS Code Explorer parity)."""
    codes = [v for k, v in status.items() if k.startswith(prefix)]
    if not codes:
        return ""
    if any(c in _GIT_CONFLICT_CODES for c in codes):
        return "UU"
    if any("M" in c or "D" in c or c.startswith("T") for c in codes):
        return "M"
    if any(c.startswith(("A", "R", "C")) for c in codes):
        return "A"
    if any(c == "??" for c in codes):
        return "??"
    return codes[0]


def _git_status_map(folder: Path) -> dict[str, str]:
    try:
        res = _git_run(folder, "status", "--porcelain", "-uall")
    except (OSError, subprocess.SubprocessError):
        return {}
    if res.returncode != 0:
        return {}
    out = {}
    for line in res.stdout.splitlines():
        if len(line) < 4:
            continue
        code = line[:2].strip() or "M"
        path = line[3:].strip().strip('"')
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip().strip('"')
        norm = path.replace("\\", "/")
        if not norm or norm.endswith("/"):
            continue
        out[norm] = code
    return out


def _place_ssh(server, identity, chat, *, place_id=None) -> dict | None:
    life = _life(server, identity)
    if life is None:
        return None
    pid = life.chats.meta(chat).get("place") if chat else place_id
    place = life.places.get(pid) if pid else None
    row = getattr(place, "row", None) or {}
    return dict(row) if row.get("kind") == "ssh" else None


def _ssh_client(ssh_row: dict):
    from harness.sdk import Problem, ssh as harness_ssh

    try:
        return harness_ssh.POOL.get(ssh_row)
    except harness_ssh.SshError as err:
        raise Problem(str(err), err.fix, code=err.code) from None


def _ssh_call(ssh_row: dict, method: str, params: dict | None = None, *, timeout: float = 15.0) -> dict:
    from harness.sdk import Problem, ssh as harness_ssh

    try:
        return harness_ssh.POOL.get(ssh_row).call(method, params or {}, timeout=timeout)
    except harness_ssh.SshError as err:
        raise Problem(str(err), err.fix, code=err.code) from None


def ssh_hosts(server, body):
    """GET: list SSH Host aliases parsed from ~/.ssh/config (including recursive Include)."""
    from harness.sdk import ssh as harness_ssh

    return {"hosts": harness_ssh.parse_ssh_config()}


def ssh_probe(server, body):
    """POST {host, user?, port?, path?, identity?}: verify SSH connectivity, remote $HOME, OS,
    and return previously opened folders on this host (Cursor Remote-SSH step 1)."""
    from harness.sdk import Problem, ssh as harness_ssh

    try:
        spec = harness_ssh.normalize_spec(
            _one(body, "host") or _one(body, "target") or "",
            user=_one(body, "user"),
            port=_one(body, "port"),
            folder=_one(body, "path") or _one(body, "folder") or "~",
            target=_one(body, "target"),
        )
    except ValueError as err:
        raise Problem(str(err), "enter a valid SSH host or ~/.ssh/config alias", code="bad_ssh_host") from None
    # Force a fresh probe if the user just finished authenticating in terminal
    if body.get("fresh"):
        harness_ssh.POOL.drop(spec)
    info = _ssh_call(spec, "probe", {"path": spec["folder"]}, timeout=18.0)
    recent: list[str] = []
    try:
        row = _identity_row(server, _one(body, "identity"))
        life = _life(server, row["id"])
        if life is not None:
            for pl in (getattr(life, "places", None) or {}).values():
                if getattr(pl, "kind", None) == "ssh" and pl.row.get("target") == spec["target"]:
                    f = str(pl.row.get("folder") or "").strip()
                    if f and f not in recent:
                        recent.append(f)
    except Exception:
        pass
    return {"ok": True, "spec": spec, "recent_folders": recent, **info}


def ssh_browse(server, body):
    """GET/POST {host, user?, port?, path?, hidden?}: browse remote directories (including
    arbitrary paths like /pfs/... and directory symlinks) for the Remote Folder Picker."""
    from harness.sdk import Problem, ssh as harness_ssh

    try:
        spec = harness_ssh.normalize_spec(
            _one(body, "host") or _one(body, "target") or "",
            user=_one(body, "user"),
            port=_one(body, "port"),
            folder=_one(body, "path") or "~",
            target=_one(body, "target"),
        )
    except ValueError as err:
        raise Problem(str(err), "enter a valid SSH host or ~/.ssh/config alias", code="bad_ssh_host") from None
    hidden = str(_one(body, "hidden") or "").lower() in ("1", "true", "yes")
    got = _ssh_call(spec, "browse", {"path": spec["folder"], "hidden": hidden}, timeout=15.0)
    return {"target": spec["target"], "host": spec["host"], "port": spec.get("port"), **got}


def place_tree(server, body):
    """GET {identity, chat?, place?, path?}: lazy directory listing inside a project/worktree or SSH project."""
    identity = _identity_row(server, _one(body, "identity"))["id"]
    chat = _one(body, "chat") or None
    place_id = _one(body, "place") or None
    ssh_row = _place_ssh(server, identity, chat, place_id=place_id)
    if ssh_row is not None:
        rel = str(_one(body, "path") or "").strip().replace("\\", "/").strip("/")
        got = _ssh_call(ssh_row, "tree", {"root": ssh_row.get("folder", "~"), "path": rel}, timeout=15.0)
        title = ssh_row.get("title") or f"{got.get('folder') or '~'} @ {ssh_row.get('target')}"
        return {"folder": title, "root": f"ssh://{ssh_row.get('target')}:{got.get('root') or ssh_row.get('folder')}",
                "path": got.get("path", rel), "entries": got.get("entries", []), "ssh": True}
    root = _place_folder(server, identity, chat, place_id=place_id)
    if root is None:
        return {"folder": None, "root": None, "path": "", "entries": []}
    rel = str(_one(body, "path") or "").strip().replace("\\", "/")
    target = _safe_inside(root, rel)
    if not target.is_dir():
        raise ValueError(f"not a directory: {rel!r}")
    status = _git_status_map(root)
    entries = []
    for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if item.name in _SKIP_DIRS:
            continue
        item_rel = item.relative_to(root.resolve()).as_posix()
        is_dir = item.is_dir()
        st = status.get(item_rel, "")
        if is_dir and not st:
            st = _dir_git_status(status, item_rel + "/")
        try:
            stat = item.stat()
            size = None if is_dir else stat.st_size
            mtime = stat.st_mtime
        except OSError:
            size, mtime = None, 0
        entries.append({"name": item.name, "path": item_rel, "dir": is_dir, "size": size,
                        "modified": mtime, **({"status": st} if st else {})})
        if len(entries) >= 500:
            break
    return {"folder": root.name, "root": str(root), "path": rel, "entries": entries}


_INLINE_IMAGE_MIMES = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/webp",
    "image/bmp", "image/x-icon", "image/vnd.microsoft.icon", "image/avif",
})
_INLINE_VIDEO_MIMES = frozenset({
    "video/mp4", "video/webm", "video/ogg", "video/quicktime",
    "video/x-msvideo", "video/x-matroska",
})
_INLINE_AUDIO_MIMES = frozenset({
    "audio/mpeg", "audio/mp4", "audio/aac", "audio/wav", "audio/x-wav",
    "audio/ogg", "audio/webm", "audio/flac",
})
_INLINE_MEDIA_MIMES = _INLINE_IMAGE_MIMES | _INLINE_VIDEO_MIMES | _INLINE_AUDIO_MIMES
_MIME_BY_EXT = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".bmp": "image/bmp", ".ico": "image/x-icon", ".avif": "image/avif",
    ".mp4": "video/mp4", ".webm": "video/webm", ".ogv": "video/ogg", ".mov": "video/quicktime",
    ".avi": "video/x-msvideo", ".mkv": "video/x-matroska",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".wav": "audio/wav",
    ".oga": "audio/ogg", ".ogg": "audio/ogg", ".flac": "audio/flac",
}


_LINE_SUFFIX_RE = re.compile(r"(?:#L\d+(?:-L?\d+)?|#[^/\\]+|:\d+(?::\d+)?)$", re.IGNORECASE)
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:/")


def _strip_line_suffix(path_str: str) -> str:
    """Strip trailing `#L10`, `#L10-L20`, `#fragment`, or `:line[:col]` while keeping Windows drive colons."""
    cleaned = _LINE_SUFFIX_RE.sub("", path_str)
    if cleaned and cleaned != path_str:
        return cleaned
    return path_str


def _clean_local_ref(raw: str) -> tuple[str, bool]:
    """Normalize a local path or `file://` URI and return `(path_str, is_absolute)`.

    Rejects remote file URIs (`file://host/...`), UNC paths (`//host/...`), encoded UNC (`/%2f...`), and NUL bytes.
    """
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        raise ValueError("invalid file path")
    if text.lower().startswith("file:"):
        uri = urlparse(text)
        if uri.netloc.lower() not in ("", "localhost"):
            raise ValueError("file URI must name a local path")
        path = unquote(uri.path or "")
        if "\x00" in path or not path.startswith("/") or path.replace("\\", "/").startswith("//"):
            raise ValueError("file URI must name an absolute local path")
        path = path.replace("\\", "/")
        if re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
        if uri.fragment:
            path = f"{path}#{uri.fragment}"
        return path, True
    if "%" in text:
        unquoted = unquote(text)
        if "\x00" in unquoted or unquoted.replace("\\", "/").startswith("//"):
            raise ValueError("invalid file path")
    norm = text.replace("\\", "/")
    if norm.startswith("//"):
        raise ValueError("UNC network paths are not supported")
    is_abs = bool(_WIN_DRIVE_RE.match(norm)) or norm.startswith("/")
    return norm, is_abs


def _is_private_chat_for_files(life, chat: str | None) -> bool:
    if life is None or not chat:
        return True
    try:
        meta = life.chats.meta(chat) or {}
    except Exception:
        meta = {}
    if meta.get("kind") == "room":
        return False
    levels = getattr(life, "levels", None)
    if isinstance(levels, dict) and levels.get(chat) == "other":
        return False
    pid = meta.get("place")
    place = (getattr(life, "places", None) or {}).get(pid) if pid else None
    row = getattr(place, "row", None) or {}
    if row.get("kind") == "space":
        return False
    return True


def _authorized_local_roots(server, identity: str, chat: str | None, *, place_id: str | None = None):
    """Return `(primary_root, secondary_roots)` where `secondary_roots` are `(kind, Path)` tuples."""
    primary = _place_folder(server, identity, chat, place_id=place_id)
    life = _life(server, identity)
    if not _is_private_chat_for_files(life, chat):
        return primary, []
    seen = set()
    if primary is not None:
        try:
            seen.add(primary.resolve())
        except OSError:
            pass
    secondary: list[tuple[str, Path]] = []

    def _add(kind: str, folder: Path | None):
        if folder is None:
            return
        try:
            resolved = folder.resolve()
        except OSError:
            return
        if resolved in seen or not resolved.is_dir():
            return
        seen.add(resolved)
        secondary.append((kind, resolved))

    if life is not None and getattr(life, "identity", None) is not None:
        try:
            _add("workspace", life.identity.workspace_dir(create=False))
        except (OSError, ValueError):
            pass
    if chat:
        try:
            _add("artifacts", _artifacts_dir(server, identity, chat))
        except (OSError, ValueError):
            pass
    if life is not None:
        for pid, pobj in (getattr(life, "places", None) or {}).items():
            row = getattr(pobj, "row", None) or {}
            if row.get("kind") == "folder" and row.get("folder"):
                _add(f"place:{pid}", Path(str(row["folder"])))
    return primary, secondary


_AMBIGUOUS_MATCH_LIMIT = 10


class _AmbiguousFile(ValueError):
    """A bare file reference matches several files inside the project root."""

    def __init__(self, raw_path: str, matches: list[str], truncated: bool):
        super().__init__(f"{len(matches)}{'+' if truncated else ''} files match {raw_path!r}")
        self.matches = matches
        self.truncated = truncated


def _suffix_matches(root: Path, rel: str, *, max_entries: int = 4000, limit: int = 2) -> list[Path]:
    """Files inside `root` whose relative posix path ends with `rel` (bounded BFS, at most `limit`).

    Exact-case hits win; case-insensitive hits are returned only when there is no exact one.
    """
    clean = rel.strip("/")
    if not clean or ".." in clean.split("/"):
        return []
    base = root.resolve()
    suffix = "/" + clean
    low_clean = clean.lower()
    low_suffix = "/" + low_clean
    exact_hits: list[Path] = []
    ci_hits: list[Path] = []
    queue = [base]
    visited = 0
    while queue and visited < max_entries:
        cur = queue.pop(0)
        try:
            def _is_dir_safe(p: Path) -> bool:
                try:
                    return p.is_dir()
                except OSError:
                    return False

            children = sorted(cur.iterdir(), key=lambda p: (not _is_dir_safe(p), p.name.lower()))
        except OSError:
            continue
        for item in children:
            if item.name in _SKIP_DIRS or item.is_symlink():
                continue
            visited += 1
            if item.is_dir():
                if not item.name.startswith("."):
                    queue.append(item)
            elif item.is_file():
                item_rel = item.relative_to(base).as_posix()
                if item_rel == clean or item_rel.endswith(suffix):
                    exact_hits.append(item)
                    if len(exact_hits) >= limit:
                        return exact_hits
                elif item_rel.lower() == low_clean or item_rel.lower().endswith(low_suffix):
                    if len(ci_hits) < limit:
                        ci_hits.append(item)
            if visited >= max_entries:
                break
    return exact_hits or ci_hits


def _unique_suffix_match(root: Path, rel: str, *, max_entries: int = 4000) -> Path | None:
    """Find a unique file inside `root` whose relative posix path ends with `rel` (bounded BFS)."""
    hits = _suffix_matches(root, rel, max_entries=max_entries, limit=2)
    return hits[0] if len(hits) == 1 else None


def _try_file_in_root(root: Path, rel: str) -> tuple[Path, str] | None:
    try:
        target = _safe_inside(root, rel)
    except (OSError, ValueError):
        return None
    if target.is_file():
        return target, target.relative_to(root.resolve()).as_posix()
    return None


def _resolve_place_file(server, identity: str, chat: str | None, place_id: str | None,
                        raw_path: str, *, base_dir: str | None = None) -> tuple[Path, Path, str]:
    """Resolve a user-clicked file reference strictly within authorized local roots.

    Returns `(matched_root, target_path, canonical_rel_posix)`.
    """
    from harness.sdk import Problem

    norm, is_abs = _clean_local_ref(raw_path)
    stripped = _strip_line_suffix(norm)
    candidates = [norm] if stripped == norm else [norm, stripped]
    if "%" in norm:
        for base_cand in list(candidates):
            unq = unquote(base_cand)
            if unq != base_cand and "\x00" not in unq and not unq.replace("\\", "/").startswith("//"):
                candidates.append(unq)
    primary, secondary = _authorized_local_roots(server, identity, chat, place_id=place_id)

    if is_abs:
        for cand in candidates:
            try:
                resolved = Path(cand).expanduser().resolve()
            except OSError:
                continue
            if not resolved.is_file():
                continue
            if primary is not None:
                p_base = primary.resolve()
                if resolved == p_base or p_base in resolved.parents:
                    return p_base, resolved, resolved.relative_to(p_base).as_posix()
            for kind, root in secondary:
                if resolved == root or root in resolved.parents:
                    rel_part = resolved.relative_to(root).as_posix()
                    if kind == "workspace":
                        return root, resolved, f"workspace/{rel_part}"
                    if kind == "artifacts":
                        return root, resolved, f"artifacts/{rel_part}"
                    return root, resolved, f"{root.name}/{rel_part}"
            raise Problem(
                f"file is outside connected project folders: {raw_path}",
                "open with the system app",
                code="outside_project",
            )
        raise ValueError(f"no file {raw_path!r}")

    if primary is None and not secondary:
        raise ValueError("this chat has no project folder")

    clean_base = str(base_dir or "").strip().replace("\\", "/").strip("/")
    had_traversal_attempt = False

    # 1. Doc-relative resolution (e.g. `./sub.md` or `../AGENTS.md` from a Markdown preview in `docs/TESTING.md`)
    if primary is not None and clean_base:
        for cand in candidates:
            joined = posixpath.normpath(posixpath.join(clean_base, cand))
            if joined == ".." or joined.startswith("../"):
                had_traversal_attempt = True
                continue
            hit = _try_file_in_root(primary, joined)
            if hit is not None:
                return primary, hit[0], hit[1]

    # 2. Direct project-root relative resolution (enforces strict containment against `..` escape)
    if primary is not None:
        for cand in candidates:
            rel_cand = cand.lstrip("/")
            if rel_cand.startswith("./"):
                rel_cand = rel_cand[2:]
            try:
                target = _safe_inside(primary, rel_cand)
            except ValueError:
                had_traversal_attempt = True
                continue
            if target.is_file():
                return primary, target, target.relative_to(primary.resolve()).as_posix()
            # Strip redundant root folder prefix (e.g. `harness-policy/src/harness/cli.py`)
            root_prefix = primary.name + "/"
            if rel_cand.startswith(root_prefix):
                hit = _try_file_in_root(primary, rel_cand[len(root_prefix):])
                if hit is not None:
                    return primary, hit[0], hit[1]
            elif os.name == "nt" and rel_cand.lower().startswith(root_prefix.lower()):
                hit = _try_file_in_root(primary, rel_cand[len(root_prefix):])
                if hit is not None:
                    return primary, hit[0], hit[1]

    if had_traversal_attempt:
        raise ValueError("path must stay inside the project folder")

    # 3. Explicit `workspace/` -> identity workspace_dir & `artifacts/` -> chat artifacts dir
    for kind, root in secondary:
        for cand in candidates:
            rel_cand = cand.lstrip("/")
            if rel_cand.startswith("./"):
                rel_cand = rel_cand[2:]
            if kind == "workspace":
                sub = rel_cand[len("workspace/"):] if rel_cand.startswith("workspace/") else rel_cand
                hit = _try_file_in_root(root, sub)
                if hit is not None:
                    return root, hit[0], f"workspace/{hit[1]}"
            elif kind == "artifacts":
                sub = rel_cand[len("artifacts/"):] if rel_cand.startswith("artifacts/") else rel_cand
                if "/" not in sub:
                    hit = _try_file_in_root(root, sub)
                    if hit is not None:
                        return root, hit[0], f"artifacts/{hit[1]}"

    # 4. Bounded unique suffix match inside primary project root (several matches are listed if nothing else resolves)
    ambiguous: list[Path] = []
    if primary is not None:
        for cand in candidates:
            rel_cand = cand.lstrip("/")
            if rel_cand.startswith("./"):
                rel_cand = rel_cand[2:]
            hits = _suffix_matches(primary, rel_cand, limit=_AMBIGUOUS_MATCH_LIMIT + 1)
            if len(hits) == 1:
                return primary, hits[0], hits[0].relative_to(primary.resolve()).as_posix()
            if len(hits) > 1 and not ambiguous:
                ambiguous = hits

    # 5. Connected sibling local folder places (private chats only; exact match first, then unique multi-segment suffix)
    place_roots = [root for kind, root in secondary if kind.startswith("place:")]
    if place_roots:
        for cand in candidates:
            rel_cand = cand.lstrip("/")
            if rel_cand.startswith("./"):
                rel_cand = rel_cand[2:]
            direct_hits = []
            for root in place_roots:
                hit = _try_file_in_root(root, rel_cand)
                if hit is None:
                    root_prefix = root.name + "/"
                    if rel_cand.startswith(root_prefix) or (os.name == "nt" and rel_cand.lower().startswith(root_prefix.lower())):
                        hit = _try_file_in_root(root, rel_cand[len(root_prefix):])
                if hit is not None:
                    direct_hits.append((root, hit[0], f"{root.name}/{hit[1]}"))
            if len(direct_hits) == 1:
                return direct_hits[0]
        for cand in candidates:
            rel_cand = cand.lstrip("/")
            if rel_cand.startswith("./"):
                rel_cand = rel_cand[2:]
            if "/" not in rel_cand:
                continue
            suffix_hits = []
            for root in place_roots:
                matched = _unique_suffix_match(root, rel_cand)
                if matched is not None:
                    suffix_hits.append((root, matched, f"{root.name}/{matched.relative_to(root.resolve()).as_posix()}"))
            if len(suffix_hits) == 1:
                return suffix_hits[0]

    if ambiguous:
        base = primary.resolve()
        raise _AmbiguousFile(
            raw_path,
            [hit.relative_to(base).as_posix() for hit in ambiguous[:_AMBIGUOUS_MATCH_LIMIT]],
            len(ambiguous) > _AMBIGUOUS_MATCH_LIMIT,
        )
    raise ValueError(f"no file {raw_path!r}")


def place_file(server, body):
    """GET {identity, chat?, place?, path, base_dir?, raw?}: inspect a project file, or get its bytes locally.

    A bare name that several project files end with returns `{ambiguous, query, matches, truncated}` instead.
    """
    identity = _identity_row(server, _one(body, "identity"))["id"]
    chat = _one(body, "chat") or None
    place_id = _one(body, "place") or None
    raw_input = str(_one(body, "path") or "").strip()
    if not raw_input:
        raise ValueError("path is required")
    base_dir = _one(body, "base_dir") or None
    raw_requested = str(_one(body, "raw") or "").lower() in ("1", "true")
    ssh_row = _place_ssh(server, identity, chat, place_id=place_id)
    if ssh_row is not None:
        if raw_requested:
            raise ValueError("raw files are only available in local projects")
        rel = _strip_line_suffix(raw_input).replace("\\", "/").strip("/")
        if base_dir and not rel.startswith("/"):
            clean_base = str(base_dir).strip().replace("\\", "/").strip("/")
            if clean_base and (rel.startswith("./") or rel.startswith("../")):
                joined = posixpath.normpath(posixpath.join(clean_base, rel))
                if joined != ".." and not joined.startswith("../"):
                    rel = joined
        got = _ssh_call(ssh_row, "read", {"root": ssh_row.get("folder", "~"), "path": rel, "mode": "viewer"}, timeout=15.0)
        mime = _file_mime(rel, str(got.get("name") or rel), str(got.get("text") or "").startswith("%PDF-"))
        if mime == PDF_MIME:
            got = {**got, "binary": True, "text": "", "lines": 0, "truncated": False, "language": ""}
        return {**got, "mime": mime, "full_path": f"ssh://{ssh_row.get('target')}:{got.get('full_path') or rel}", "ssh": True}
    try:
        _matched_root, target, rel = _resolve_place_file(server, identity, chat, place_id, raw_input, base_dir=base_dir)
    except _AmbiguousFile as err:
        if raw_requested:
            raise
        return {"ambiguous": True, "query": raw_input, "matches": err.matches, "truncated": err.truncated}
    size = target.stat().st_size
    with target.open("rb") as stream:
        raw = stream.read() if raw_requested else stream.read(_FILE_LIMIT)
    mime = _file_mime(rel, target.name, raw.startswith(b"%PDF-"))
    if raw_requested:
        inline_safe = mime == PDF_MIME or mime in _INLINE_MEDIA_MIMES
        return file_response(raw, mime, target.name, download=not inline_safe)
    if mime == PDF_MIME or mime in _INLINE_MEDIA_MIMES or b"\x00" in raw[:4096]:
        return {"path": rel, "name": target.name, "full_path": str(target), "binary": True,
                "mime": mime, "size": size, "text": "", "lines": 0, "truncated": False, "language": ""}
    text = raw.decode("utf-8", errors="replace")
    return {"path": rel, "name": target.name, "full_path": str(target), "binary": False,
            "mime": mime, "size": size, "text": text, "lines": text.count("\n") + (1 if text else 0),
            "truncated": size > _FILE_LIMIT, "language": _LANG_BY_EXT.get(target.suffix.lower(), "")}


def _file_mime(path: str, name: str, pdf_signature: bool) -> str:
    if pdf_signature or path.lower().endswith(".pdf") or name.lower().endswith(".pdf"):
        return PDF_MIME
    for candidate in (name, path):
        suffix = Path(candidate).suffix.lower()
        if suffix in _MIME_BY_EXT:
            return _MIME_BY_EXT[suffix]
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def place_search(server, body):
    """GET {identity, chat?, place?, q}: fuzzy path search inside a project (local or SSH) for @ mentions."""
    identity = _identity_row(server, _one(body, "identity"))["id"]
    chat = _one(body, "chat") or None
    place_id = _one(body, "place") or None
    query = str(_one(body, "q") or "").strip().lower()
    ssh_row = _place_ssh(server, identity, chat, place_id=place_id)
    if ssh_row is not None:
        title = str(ssh_row.get("title") or "").removeprefix("ssh · ").strip() or (
            f"{ssh_row.get('target')}:{ssh_row.get('folder') or '~'}"
        )
        try:
            got = _ssh_call(ssh_row, "search", {"root": ssh_row.get("folder", "~"), "query": query, "limit": 40}, timeout=8.0)
        except Exception:
            return {"folder": title, "matches": [], "ssh": True}
        return {"folder": got.get("folder") or title, "matches": got.get("matches", []), "ssh": True}
    root = _place_folder(server, identity, chat, place_id=place_id)
    if root is None:
        return {"folder": None, "matches": []}
    base = root.resolve()
    matches, queue, visited = [], [base], 0
    while queue and visited < 2000 and len(matches) < 40:
        cur = queue.pop(0)
        try:
            def _is_dir_safe(p: Path) -> bool:
                try:
                    return p.is_dir()
                except OSError:
                    return False

            children = sorted(cur.iterdir(), key=lambda p: (not _is_dir_safe(p), p.name.lower()))
        except OSError:
            continue
        for item in children:
            if item.name in _SKIP_DIRS or item.name.startswith(".") or item.is_symlink():
                continue
            visited += 1
            rel = item.relative_to(base).as_posix()
            try:
                is_dir = item.is_dir()
            except OSError:
                continue
            if not query or query in rel.lower():
                matches.append({"path": rel, "name": item.name, "dir": is_dir})
                if len(matches) >= 40:
                    break
            if is_dir and visited < 1500:
                queue.append(item)
    return {"folder": root.name, "matches": matches}


def place_changes(server, body):
    """GET {identity, chat?, place?}: structured per-file git diff + worktree status (local or SSH).
    POST {action: revert, identity, chat?, place?, path}: revert one file in the project/worktree/SSH repo."""
    identity = _identity_row(server, _one(body, "identity"))["id"]
    chat = _one(body, "chat") or None
    place_id = _one(body, "place") or None
    ssh_row = _place_ssh(server, identity, chat, place_id=place_id)
    if ssh_row is not None:
        action = _one(body, "action")
        if action == "revert":
            rel = str(_one(body, "path") or "").strip().replace("\\", "/")
            if not rel:
                raise ValueError("path is required")
            got = _ssh_call(ssh_row, "git_revert", {"root": ssh_row.get("folder", "~"), "path": rel}, timeout=15.0)
        else:
            got = _ssh_call(ssh_row, "git_changes", {"root": ssh_row.get("folder", "~")}, timeout=15.0)
        return {**got, "ssh": True}
    root = _place_folder(server, identity, chat, place_id=place_id)
    if root is None:
        return {"folder": None, "branch": "", "files": [], "worktree": {"is_worktree": False}}
    action = _one(body, "action")
    if action == "revert":
        rel = str(_one(body, "path") or "").strip().replace("\\", "/")
        if not rel:
            raise ValueError("path is required")
        target = _safe_inside(root, rel)
        status = _git_status_map(root)
        if status.get(rel) == "??":
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        else:
            res = _git_run(root, "checkout", "HEAD", "--", rel)
            if res.returncode != 0:
                res2 = _git_run(root, "checkout", "--", rel)
                if res2.returncode != 0:
                    raise ValueError((res2.stderr or res.stderr or "git checkout failed").strip()[:300])
    branch = ""
    try:
        br = _git_run(root, "rev-parse", "--abbrev-ref", "HEAD")
        if br.returncode == 0:
            branch = br.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    status = _git_status_map(root)
    files = []
    for rel, code in sorted(status.items()):
        diff_text = ""
        added = removed = 0
        if code == "??":
            raw_target = root / rel
            if not raw_target.is_symlink():
                try:
                    target = _safe_inside(root, rel)
                except ValueError:
                    target = None
                if target is not None and target.is_file():
                    try:
                        with target.open("rb") as fh:
                            raw = fh.read(65536)
                        if b"\x00" not in raw[:2048]:
                            lines = raw.decode("utf-8", errors="replace").splitlines()
                            added = len(lines)
                            diff_text = f"diff --git a/{rel} b/{rel}\nnew file\n@@ -0,0 +1,{added} @@\n" + "\n".join("+" + l for l in lines)
                    except OSError:
                        pass
        else:
            try:
                d = _git_run(root, "diff", "HEAD", "--", rel)
                if d.returncode != 0:
                    d = _git_run(root, "diff", "--", rel)
                diff_text = (d.stdout or "")[:DIFF_LIMIT]
                for ln in diff_text.splitlines():
                    if ln.startswith("+") and not ln.startswith("+++"):
                        added += 1
                    elif ln.startswith("-") and not ln.startswith("---"):
                        removed += 1
            except (OSError, subprocess.SubprocessError):
                pass
        files.append({"path": rel, "status": code, "added": added, "removed": removed, "diff": diff_text})
    worktree = {"is_worktree": False}
    life = _life(server, identity)
    if life is not None and chat:
        try:
            from harness_agent.places import places as agent_places

            worktree = agent_places.worktree_status(life.chats.meta(chat))
        except Exception:
            pass
    return {"folder": root.name, "root": str(root), "branch": branch, "files": files, "worktree": worktree}


def terminal(server, body):
    """Interactive PTY terminal sessions: open, input, resize, close, list, read, stream."""
    action = str(_one(body, "action") or "list")
    if action == "list":
        return {"sessions": _terminal.list_sessions()}
    if action == "open":
        from harness.sdk import ssh as harness_ssh

        cwd = _one(body, "cwd")
        ssh_cmd = None
        label = ""
        ssh_auth = body.get("ssh_auth")
        if isinstance(ssh_auth, dict) and (ssh_auth.get("target") or ssh_auth.get("host")):
            spec = harness_ssh.normalize_spec(
                ssh_auth.get("host") or ssh_auth.get("target"),
                user=ssh_auth.get("user"),
                port=ssh_auth.get("port"),
                target=ssh_auth.get("target"),
            )
            ssh_cmd = harness_ssh.auth_terminal_cmd(spec["target"], spec.get("port"))
            label = f"ssh · {spec['target']}"
        elif not cwd:
            try:
                identity = _identity_row(server, _one(body, "identity"))["id"]
                chat = _one(body, "chat") or None
                place_id = _one(body, "place") or None
                ssh_row = _place_ssh(server, identity, chat, place_id=place_id)
                if ssh_row is not None:
                    ssh_cmd = harness_ssh.interactive_terminal_cmd(ssh_row)
                    label = f"ssh · {ssh_row.get('target')}"
                else:
                    folder = _place_folder(server, identity, chat, place_id=place_id)
                    cwd = str(folder) if folder else None
            except Exception:
                cwd = None
        sess = _terminal.open_session(cwd, cols=int(_one(body, "cols") or 100), rows=int(_one(body, "rows") or 28),
                                      cmd=ssh_cmd, label=label)
        return sess.describe()
    sid = str(_one(body, "id") or "")
    if action == "input":
        _terminal.get_session(sid).write(str(body.get("data") or ""))
        return {"ok": True}
    if action == "resize":
        _terminal.get_session(sid).resize(int(body.get("cols") or 100), int(body.get("rows") or 28))
        return {"ok": True}
    if action == "close":
        _terminal.close_session(sid)
        return {"ok": True}
    if action == "read":
        sess = _terminal.get_session(sid)
        chunks, alive, code = sess.read_after(int(_one(body, "after") or 0))
        return {"id": sid, "chunks": chunks, "alive": alive, "exit_code": code}
    if action == "stream":
        sess = _terminal.get_session(sid)
        after = int(_one(body, "after") or 0)
        return lambda handler: sess.stream(handler, after=after)
    raise ValueError("terminal action is open, input, resize, close, list, read or stream")


def _reveal_path(target: Path) -> None:
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   **hidden_window_kwargs())
    if os.name == "nt":
        explorer = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe")
        select = "" if target.is_dir() else "/select,"
        # Explorer uses commas as separators and requires the path itself to be quoted.
        subprocess.Popen(f'"{explorer}" {select}"{target}"', executable=explorer, **options)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(target)], **options)
    else:
        try:
            subprocess.run([
                "gdbus", "call", "--session", "--dest", "org.freedesktop.FileManager1",
                "--object-path", "/org/freedesktop/FileManager1", "--method",
                "org.freedesktop.FileManager1.ShowItems", f"['{target.as_uri()}']", "''",
            ], check=True, timeout=3, **options)
        except (OSError, subprocess.SubprocessError):
            folder = target if target.is_dir() else target.parent
            subprocess.Popen(["xdg-open", str(folder)], **options)


def open_path(server, body):
    """POST {path, reveal?, editor?, identity?, chat?, place?, base_dir?}: open or reveal a local path."""
    raw = str(_one(body, "path") or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("path is required")
    path = raw
    if raw.lower().startswith("file:"):
        uri = urlparse(raw)
        path = unquote(uri.path)
        if (uri.netloc.lower() not in ("", "localhost") or not path.startswith("/")
                or path.replace("\\", "/").startswith("//") or "\x00" in path):
            raise ValueError("file URI must name an absolute local path")
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
    else:
        if path.replace("\\", "/").startswith("//") or ("%" in path and unquote(path).replace("\\", "/").startswith("//")):
            raise ValueError("UNC network paths are not supported")
    reveal = bool(_one(body, "reveal"))
    identity = _one(body, "identity")
    chat = _one(body, "chat") or None
    place = _one(body, "place") or None
    base_dir = _one(body, "base_dir") or None
    target = Path(path).expanduser()
    # A relative link in a chat or preview belongs to that context, even if a name matches in cwd.
    scoped = reveal and identity and (chat or place or base_dir) and not target.is_absolute()
    if not scoped:
        target = target.resolve()
        if not target.exists():
            stripped = _strip_line_suffix(path)
            if stripped != path:
                alt = Path(stripped).expanduser().resolve()
                if alt.exists():
                    target = alt
    if identity and (scoped or (not target.exists() and not Path(path).is_absolute())):
        try:
            id_val = _identity_row(server, identity)["id"]
            _, target, _ = _resolve_place_file(server, id_val, chat, place, raw, base_dir=base_dir)
        except Exception:
            if scoped:
                raise
    if not target.exists():
        raise ValueError(f"not found: {raw}")
    if reveal:
        _reveal_path(target)
        return {"ok": True, "opened_with": "file_manager"}
    editor = str(_one(body, "editor") or "").strip().lower()
    flags = hidden_window_kwargs()
    if editor == "code":
        code_bin = shutil.which("code") or shutil.which("code.cmd")
        if code_bin:
            subprocess.Popen([code_bin, str(target)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **flags)
            return {"ok": True, "opened_with": "code"}
    if os.name == "nt":
        os.startfile(str(target))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **flags)
    else:
        subprocess.Popen(["xdg-open", str(target)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **flags)
    return {"ok": True, "opened_with": "system"}


def pick_folder(server, body):
    """POST {initial?, title?}: invoke modern native OS folder dialog; returns {path, cancelled, supported}."""
    from . import dialogs

    initial = str(_one(body, "initial") or "").strip()
    title = str(_one(body, "title") or "Open folder").strip() or "Open folder"
    return dialogs.pick_folder(initial=initial, title=title)


def pick_file(server, body):
    """POST {initial?, title?, extensions?}: invoke native OS file dialog; returns {path, cancelled, supported}."""
    from . import dialogs

    initial = str(_one(body, "initial") or "").strip()
    title = str(_one(body, "title") or "Select file").strip() or "Select file"
    raw_ext = body.get("extensions") if isinstance(body, dict) else None
    extensions = tuple(str(e) for e in raw_ext if isinstance(e, str)) if isinstance(raw_ext, (list, tuple)) else ()
    return dialogs.pick_file(initial=initial, title=title, extensions=extensions)


def rules(server, body):
    """GET/POST {identity, chat?, scope?, file?, text?, action?, mem_scope?, place?}:
    read or edit Global, Project, Persona, and Scoped Memory files."""
    from harness_agent.memory.state import Identity

    row = _identity_row(server, _one(body, "identity"))
    chat = _one(body, "chat") or None
    raw_place = _one(body, "place") or None
    identity_dir = Path(row["folder"])
    global_dir = sdk.home()
    life = _life(server, row["id"])
    places_map = getattr(life, "places", None) or {}
    if chat:
        meta = life.chats.meta(chat) if (life is not None and hasattr(life, "chats")) else {}
        place_id = meta.get("place") if isinstance(meta, dict) else None
        project_dir = _place_folder(server, row["id"], chat)
    else:
        place_id = raw_place if raw_place in places_map else None
        project_dir = _place_folder(server, row["id"], None, place_id=place_id)
    place_titles = {}
    for pid, pobj in places_map.items():
        prow = getattr(pobj, "row", None) or {}
        raw_title = str(prow.get("title") or pid)
        place_titles[pid] = raw_title.split("·", 1)[1].strip() if raw_title.lower().startswith("folder") and "·" in raw_title else raw_title
    place_title = place_titles.get(place_id) or (project_dir.name if project_dir else place_id)
    identity_obj = getattr(life, "identity", None) if life is not None else None
    if identity_obj is None:
        try:
            identity_obj = Identity(row["id"], root=identity_dir.parent, create=False)
        except Exception:
            identity_obj = None

    all_projects = []
    seen_proj_dirs = set()
    if project_dir is not None and project_dir.is_dir():
        seen_proj_dirs.add(str(project_dir.resolve()))
        all_projects.append({
            "place": place_id or "",
            "title": place_title or project_dir.name,
            "folder": project_dir,
            "active": True,
        })
    for pid, pobj in places_map.items():
        if getattr(pobj, "kind", None) != "folder":
            continue
        prow = getattr(pobj, "row", None) or {}
        raw_f = prow.get("folder")
        if not raw_f:
            continue
        pdir = Path(raw_f)
        if not pdir.is_dir():
            continue
        resolved = str(pdir.resolve())
        if resolved in seen_proj_dirs:
            continue
        seen_proj_dirs.add(resolved)
        all_projects.append({
            "place": pid,
            "title": place_titles.get(pid) or pdir.name,
            "folder": pdir,
            "active": False,
        })
    base_place_dir = _place_folder(server, row["id"], None, place_id=place_id) if place_id else None
    is_worktree_copy = bool(
        chat and place_id and project_dir is not None and base_place_dir is not None
        and project_dir.resolve() != base_place_dir.resolve()
    )
    active_place_id = f"{place_id}@worktree:{chat}" if is_worktree_copy else place_id
    active_place_title = f"{place_title} (worktree)" if (is_worktree_copy and place_title) else place_title
    if is_worktree_copy and all_projects and all_projects[0].get("active"):
        all_projects[0]["place"] = active_place_id
        all_projects[0]["title"] = active_place_title

    action = str(body.get("action") or "").strip().lower()
    if body.get("file") is not None and (body.get("text") is not None or action in ("delete", "archive", "restore")):
        scope = str(body.get("scope") or "")
        name = Path(str(body.get("file"))).name
        if scope == "global" and name == "AGENTS.md":
            global_dir.mkdir(parents=True, exist_ok=True)
            (global_dir / name).write_text(str(body["text"]), encoding="utf-8")
        elif scope == "persona" and name in PERSONA:
            (identity_dir / name).write_text(str(body["text"]), encoding="utf-8")
        elif scope in ("memory", "memory_archive") and name.endswith(".md") and not name.startswith("."):
            if identity_obj is None:
                raise ValueError(f"identity {row['id']!r} is not initialized")
            is_arch = (scope == "memory_archive") or bool(body.get("archived"))
            if action == "delete":
                identity_obj.delete_memory_file(name, archived=is_arch)
            elif action == "archive":
                identity_obj.archive_memory(file=name, expected=identity_obj.memory()["revision"], reason="owner")
            elif action == "restore":
                identity_obj.restore_memory(file=name, expected=identity_obj.memory()["revision"])
            else:
                mem_scope = body.get("mem_scope")
                mem_place = body.get("place") if mem_scope == "project" else None
                if mem_scope == "project" and not mem_place:
                    mem_place = place_id
                mem_vis = body.get("visibility")
                identity_obj.save_memory_file(
                    name, str(body["text"]), scope=mem_scope, place=mem_place, visibility=mem_vis,
                )
        elif scope == "project" and name in ("AGENTS.md", "CLAUDE.md"):
            if is_worktree_copy and raw_place == active_place_id:
                write_project_dir = project_dir
            elif raw_place is not None:
                if raw_place not in places_map:
                    raise ValueError(f"unknown project place {raw_place!r}")
                write_project_dir = _place_folder(server, row["id"], None, place_id=raw_place)
            else:
                write_project_dir = project_dir
            if write_project_dir is None or not write_project_dir.is_dir():
                raise ValueError("this chat has no project folder")
            target_file = write_project_dir / name
            if target_file.is_symlink() or write_project_dir.resolve() not in target_file.resolve().parents:
                raise ValueError(f"cannot write rule {name!r} outside project folder")
            target_file.write_text(str(body["text"]), encoding="utf-8")
        else:
            raise ValueError(f"cannot write rule {name!r} in scope {scope!r}")

    def _entry(scope, folder, name, *, title=None, readonly=False, extra=None):
        path = folder / name
        exists = path.is_file()
        return {"scope": scope, "name": name, "path": str(path), "exists": exists,
                **({"title": title} if title else {}),
                **({"readonly": True} if readonly else {}),
                **(extra or {}),
                "text": path.read_text(encoding="utf-8", errors="replace") if exists else ""}

    items = [_entry("global", global_dir, "AGENTS.md")]
    if project_dir is not None:
        for name in ("AGENTS.md", "CLAUDE.md"):
            items.append(_entry("project", project_dir, name, extra={
                **({"place": active_place_id} if active_place_id else {}),
                **({"place_title": active_place_title} if active_place_title else {}),
            }))
    projects_payload = [
        {
            "place": proj["place"],
            "title": proj["title"],
            "folder": str(proj["folder"]),
            "active": proj["active"],
            "files": [
                _entry("project", proj["folder"], name, extra={
                    "place": proj["place"],
                    "place_title": proj["title"],
                })
                for name in ("AGENTS.md", "CLAUDE.md")
            ],
        }
        for proj in all_projects
    ]
    for name in PERSONA:
        items.append(_entry("persona", identity_dir, name, readonly=(name == "MEMORY.md")))

    mem_dir = identity_dir / "memory"
    arch_dir = mem_dir / "archive"
    mount_index: dict[str, list[dict]] = {}
    try:
        from harness_agent.tree.reactions import Tree
        from harness_agent.memory.state import classify_memory_provenance

        live_life = _life(server, row["id"])
        live_tree = getattr(live_life, "tree", None) if live_life is not None else None
        tree_obj = live_tree if (live_tree is not None and hasattr(live_tree, "memory_mount_index")) else Tree(identity_obj)
        if hasattr(tree_obj, "memory_mount_index"):
            mount_index = tree_obj.memory_mount_index()
    except Exception:
        classify_memory_provenance = None

    for archived_flag, scope_name, folder in ((False, "memory", mem_dir), (True, "memory_archive", arch_dir)):
        if not folder.is_dir():
            continue
        parsed_rows = identity_obj._all_entries(archived=archived_flag) if hasattr(identity_obj, "_all_entries") else []
        by_file = {r["file"]: r for r in parsed_rows}
        mem_rows = []
        for path in sorted(folder.glob("*.md")):
            info = by_file.get(path.name) or {}
            title = info.get("key") or path.stem
            updated = float(info.get("updated") or path.stat().st_mtime)
            mscope = info.get("scope", "private")
            mvis = info.get("visibility", "shared")
            mplace = info.get("place")
            mchat = info.get("chat")
            prov = (
                classify_memory_provenance(
                    {
                        "key": title,
                        "scope": mscope,
                        "tier": "archive" if archived_flag else "core",
                    },
                    mount_index,
                )
                if callable(classify_memory_provenance)
                else {"why_loaded": "archived" if archived_flag else f"always_hot:{'global' if mscope == 'private' else mscope}", "mounted_by": []}
            )
            extra = {
                "mem_scope": mscope,
                "visibility": mvis,
                "tier": "archive" if archived_flag else "core",
                "why_loaded": prov["why_loaded"],
                "mounted_by": prov["mounted_by"],
                **({"place": mplace, "place_title": place_titles.get(mplace) or mplace} if mplace else {}),
                **({"chat": mchat} if mchat else {}),
                **({"archived": True} if archived_flag else {}),
                **({"archive_reason": info["archive_reason"]} if info.get("archive_reason") else {}),
                "updated": updated,
            }
            mem_rows.append((updated, _entry(scope_name, folder, path.name, title=title, readonly=archived_flag, extra=extra)))
        mem_rows.sort(key=lambda pair: -pair[0])
        items.extend(entry for _, entry in mem_rows)

    mem_stats = {}
    if hasattr(identity_obj, "memory_context"):
        try:
            mem_stats = identity_obj.memory_context(chat=chat or "main", place=place_id, private=True).get("stats") or {}
        except Exception:
            mem_stats = {}
    return {
        "identity": row["id"],
        "project": project_dir.name if project_dir else None,
        "place": place_id,
        "place_title": place_title,
        "projects": projects_payload,
        "memory_stats": mem_stats,
        "files": items,
    }


def _artifacts_dir_from_row(row: dict, chat: str) -> Path:
    chat_id = str(chat or "main").strip() or "main"
    if (
        chat_id in (".", "..")
        or "/" in chat_id
        or "\\" in chat_id
        or ".." in chat_id
        or ":" in chat_id
        or "\x00" in chat_id
    ):
        raise ValueError("invalid chat id")
    sessions_root = (Path(row["folder"]) / "sessions").resolve()
    target = (sessions_root / chat_id / "artifacts").resolve()
    if sessions_root not in target.parents:
        raise ValueError("invalid chat id")
    return target


def _artifacts_dir(server, identity_id: str, chat: str) -> Path:
    return _artifacts_dir_from_row(_identity_row(server, identity_id), chat)


def _list_artifacts(directory: Path) -> list[dict]:
    if not directory.is_dir():
        return []
    rows = []
    for path in directory.iterdir():
        if not path.is_file() or path.is_symlink() or not sdk.artifacts.is_valid_chat_artifact_name(path.name):
            continue
        try:
            st = path.stat()
            mime = sdk.artifacts.chat_artifact_mime(path.name)
            is_img = sdk.artifacts.is_image_artifact_mime(mime)
            is_vid = sdk.artifacts.is_video_artifact_mime(mime)
            text = "" if (is_img or is_vid) else path.read_text(encoding="utf-8", errors="replace")[:16384]
        except (OSError, ValueError):
            continue
        title = sdk.artifacts.extract_chat_artifact_title(text, mime, path.name)
        rows.append({
            "name": path.name,
            "title": title,
            "mime": mime,
            "is_image": is_img,
            "is_video": is_vid,
            "path": str(path),
            "size": st.st_size,
            "updated": st.st_mtime,
        })
    rows.sort(key=lambda r: -r["updated"])
    return rows


def artifacts(server, body):
    """GET {identity, chat}: list local Markdown/HTML/image/video artifacts for a chat, newest first."""
    directory = _artifacts_dir(server, _one(body, "identity"), _one(body, "chat") or "main")
    return {"artifacts": _list_artifacts(directory)}


def artifact(server, body):
    """GET {identity, chat, name, raw?}: read one local Markdown/HTML/image/video artifact as JSON,
    or serve its raw bytes with strict CSP and nosniff when `raw=1`. Markdown media may
    opt into an exact project-root lookup with `project_fallback=1`."""
    import hashlib
    from urllib.parse import urlencode

    identity = _one(body, "identity")
    chat = _one(body, "chat") or "main"
    directory = _artifacts_dir(server, identity, chat)
    name = str(_one(body, "name") or "").strip()
    if not sdk.artifacts.is_valid_chat_artifact_name(name):
        raise ValueError("artifact name must be a plain .md, .html, .png, .jpg, .jpeg, .webp, .svg, .mp4, .webm, .ogv, or .mov filename")
    raw_target = directory / name
    if raw_target.is_symlink():
        raise ValueError(f"artifact not found: {name}")
    target = raw_target.resolve()
    raw_requested = str(_one(body, "raw") or "").lower() in ("1", "true")
    mime = sdk.artifacts.chat_artifact_mime(name)
    is_img = sdk.artifacts.is_image_artifact_mime(mime)
    is_vid = sdk.artifacts.is_video_artifact_mime(mime)
    # Markdown embeds prefer siblings. Only try an exact local root match, never a suffix search.
    fallback = raw_requested and (is_img or is_vid) and _one(body, "project_fallback") == "1"
    if fallback and not raw_target.exists():
        root = _place_folder(server, identity, chat)
        if root is not None and not (root / name).is_symlink():
            hit = _try_file_in_root(root, name)
            if hit is not None:
                return file_response(hit[0].read_bytes(), mime, name, download=mime not in _INLINE_MEDIA_MIMES)
    if directory.resolve() not in target.parents or not target.is_file():
        raise ValueError(f"artifact not found: {name}")
    st = target.stat()
    raw_bytes = target.read_bytes()
    if raw_requested:
        headers = [
            ("X-Content-Type-Options", "nosniff"),
            ("Content-Security-Policy", "default-src 'none'; img-src 'self' data:; media-src 'self' data: blob:; style-src 'unsafe-inline'"),
        ]
        return (raw_bytes, mime, headers)
    text = "" if (is_vid or (is_img and mime != "image/svg+xml")) else raw_bytes.decode("utf-8", errors="replace")
    title = sdk.artifacts.extract_chat_artifact_title(text, mime, target.name)
    rev = hashlib.sha256(raw_bytes).hexdigest()[:12]
    qs = urlencode({"identity": identity, "chat": chat, "name": target.name, "raw": "1", "v": rev})
    return {
        "name": target.name,
        "title": title,
        "mime": mime,
        "is_image": is_img,
        "is_video": is_vid,
        "rev": rev,
        "path": str(target),
        "url": f"/api/app/artifact?{qs}",
        "text": text,
        "size": st.st_size,
        "updated": st.st_mtime,
    }


def _resolve_preview_target(server, identity: str, chat: str | None, place_id: str | None,
                            raw_path: str, *, require_dir: bool = False) -> tuple[Path, Path, str]:
    """Resolve a static preview target or service cwd strictly within authorized local roots.

    Returns `(authorized_root, target_path, canonical_rel_posix)` with zero symlink traversal.
    """
    norm, is_abs = _clean_local_ref(raw_path)
    primary, secondary = _authorized_local_roots(server, identity, chat, place_id=place_id)
    roots: list[tuple[str, Path]] = []
    if primary is not None:
        roots.append(("primary", primary))
    roots.extend(secondary)
    if not roots:
        raise ValueError("this chat has no local workspace or project folder")

    def _matches_kind(p: Path) -> bool:
        return p.is_dir() if require_dir else p.exists()

    if is_abs:
        cand = Path(norm).expanduser()
        for kind, root in roots:
            try:
                resolved = _preview._assert_inside_without_symlinks(root, cand, label="preview path")
            except PermissionError:
                continue
            if _matches_kind(resolved):
                rel_part = resolved.relative_to(root.resolve()).as_posix()
                if kind == "workspace":
                    canon = f"workspace/{rel_part}" if rel_part != "." else "workspace"
                elif kind == "artifacts":
                    canon = f"artifacts/{rel_part}" if rel_part != "." else "artifacts"
                elif kind == "primary":
                    canon = rel_part if rel_part != "." else "."
                else:
                    canon = f"{root.name}/{rel_part}" if rel_part != "." else root.name
                return root.resolve(), resolved, canon
        raise PermissionError(f"path is outside authorized local folders or uses symlinks: {raw_path}")

    rel_cand = norm.lstrip("/")
    if rel_cand.startswith("./"):
        rel_cand = rel_cand[2:]
    if not rel_cand:
        rel_cand = "."

    # 1. Explicit workspace/ or artifacts/ prefix (works whether workspace is primary on `main` or secondary on project chats)
    life = _life(server, identity)
    ws_root: Path | None = None
    if life is not None and getattr(life, "identity", None) is not None:
        try:
            cand_ws = life.identity.workspace_dir(create=False).resolve()
            if cand_ws.is_dir():
                ws_root = cand_ws
        except (OSError, ValueError):
            ws_root = None

    if ws_root is not None and (rel_cand == "workspace" or rel_cand.startswith("workspace/")):
        sub = rel_cand[len("workspace/"):] if rel_cand.startswith("workspace/") else "."
        resolved = _preview._assert_inside_without_symlinks(ws_root, Path(sub or "."), label="preview path")
        if _matches_kind(resolved):
            rel_part = resolved.relative_to(ws_root).as_posix()
            return ws_root, resolved, f"workspace/{rel_part}" if rel_part != "." else "workspace"
        raise ValueError(f"preview path not found: {raw_path}")

    for kind, root in secondary:
        if kind == "artifacts" and (rel_cand == "artifacts" or rel_cand.startswith("artifacts/")):
            sub = rel_cand[len("artifacts/"):] if rel_cand.startswith("artifacts/") else "."
            resolved = _preview._assert_inside_without_symlinks(root, Path(sub or "."), label="preview path")
            if _matches_kind(resolved):
                rel_part = resolved.relative_to(root.resolve()).as_posix()
                return root.resolve(), resolved, f"artifacts/{rel_part}" if rel_part != "." else "artifacts"
            raise ValueError(f"preview path not found: {raw_path}")

    # 2. Primary bound folder (worktree or project or personal workspace for main chat)
    if primary is not None:
        resolved = _preview._assert_inside_without_symlinks(primary, Path(rel_cand), label="preview path")
        if _matches_kind(resolved):
            rel_part = resolved.relative_to(primary.resolve()).as_posix()
            return primary.resolve(), resolved, rel_part

    # 3. Identity personal workspace fallback
    for kind, root in secondary:
        if kind == "workspace":
            resolved = _preview._assert_inside_without_symlinks(root, Path(rel_cand), label="preview path")
            if _matches_kind(resolved):
                rel_part = resolved.relative_to(root.resolve()).as_posix()
                return root.resolve(), resolved, f"workspace/{rel_part}" if rel_part != "." else "workspace"

    raise ValueError(f"preview path not found: {raw_path}")


def previews(server, body):
    """GET/POST /api/app/previews: manage host-owned persistent static mounts and local preview services."""
    identity = _identity_row(server, _one(body, "identity"))["id"]
    chat = _one(body, "chat") or "main"
    place_id = _one(body, "place") or None
    action = str(_one(body, "action") or "list").strip().lower()
    mgr = _preview.manager_for(server)

    try:
        if action == "list":
            chat_filter = _one(body, "chat") or None
            return mgr.list_previews(identity=identity, chat=chat_filter)

        if action == "logs":
            pid = str(_one(body, "id") or "").strip()
            lines = int(_one(body, "lines") or 80)
            return mgr.get_logs(pid, identity=identity, lines=lines)

        if action == "stop":
            pid = str(_one(body, "id") or "").strip()
            return mgr.stop_preview(pid, identity=identity)

        if action == "mount":
            raw_path = str(_one(body, "path") or "").strip()
            if not raw_path:
                raise ValueError("path is required to mount a static preview")
            auth_root, target, canon = _resolve_preview_target(server, identity, chat, place_id, raw_path)
            mount_root = None
            raw_root = str(_one(body, "root") or "").strip()
            if raw_root:
                r_auth, mount_root, _ = _resolve_preview_target(server, identity, chat, place_id, raw_root, require_dir=True)
                if r_auth != auth_root:
                    raise PermissionError("preview root and path must belong to the same authorized folder")
            row = mgr.mount_static(
                identity=identity,
                chat=chat,
                authorized_root=auth_root,
                target_path=target,
                mount_root=mount_root,
                source_path=canon,
                title=str(_one(body, "title") or "").strip(),
            )
            return {"ok": True, "preview": row}

        if action == "start":
            command = body.get("command")
            if not command:
                raise ValueError("command is required to start a managed preview service")
            raw_cwd = str(_one(body, "cwd") or ".").strip() or "."
            auth_root, cwd_dir, _ = _resolve_preview_target(server, identity, chat, place_id, raw_cwd, require_dir=True)
            port_raw = _one(body, "port")
            port_val = int(port_raw) if port_raw not in (None, "") else None
            timeout_raw = _one(body, "ready_timeout")
            timeout_val = float(timeout_raw) if timeout_raw not in (None, "") else _preview.DEFAULT_READY_TIMEOUT
            row = mgr.start_service(
                identity=identity,
                chat=chat,
                authorized_root=auth_root,
                cwd=cwd_dir,
                command=command,
                name=str(_one(body, "name") or "").strip(),
                port=port_val,
                url_path=str(_one(body, "url_path") or "/").strip() or "/",
                title=str(_one(body, "title") or "").strip(),
                ready_timeout=timeout_val,
            )
            return {"ok": True, "preview": row}
    except PermissionError as err:
        raise sdk.Problem(str(err), code="forbidden") from err

    raise ValueError(f"unknown preview action {action!r}")


class _AppBackgroundService:
    """Host-lifecycle service owning persistent preview mounts/services and terminal cleanup."""

    def __init__(self, server) -> None:
        addr = getattr(server, "server_address", None)
        host_port = int(addr[1]) if isinstance(addr, tuple) and len(addr) >= 2 and addr[1] else None
        self.previews = _preview.PreviewManager(host_port=host_port)

    def start(self) -> None:
        return None

    def keep_alive(self) -> bool:
        return False

    def close(self) -> None:
        self.previews.close()
        _terminal.close_all()


def background(server):
    return _AppBackgroundService(server)


api = {"elsewhere": elsewhere, "persona": persona, "avatar": avatar, "rules": rules, "skill": skill, "place": place,
       "place_tree": place_tree, "place_file": place_file, "place_search": place_search,
       "place_changes": place_changes, "terminal": terminal, "previews": previews,
       "open_path": open_path, "pick_folder": pick_folder,
       "pick_file": pick_file,
       "ssh_hosts": ssh_hosts, "ssh_probe": ssh_probe, "ssh_browse": ssh_browse,
       "artifacts": artifacts, "artifact": artifact, "attachments": attachments,
       "overview": overview, "folders": folders, "about": about, "update": update,
       "github_star": github_star}
