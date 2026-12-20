"""Scope hierarchy SSOT for multi-chat / multi-workspace identities.

One identity owns a single scope tree:

    private domain:
        ("identity",)                                    # main chat (root, autonomous)
        ("identity", "place:<place_id>")                 # canonical resident place chat (autonomous)
        ("identity", "place:<place_id>", "thread:<id>")  # user-started thread under a place (reactive-only)
        ("identity", "thread:<id>")                      # standalone user-started thread (reactive-only)

    external domain (strict L4 isolation; disjoint from private):
        ("external", "place:<place_id>", "thing:<t>")    # shared multi-participant channel/group

Two unified axioms (zero `if chat == "main"` special cases):
1. One-way downward read visibility:
   `viewer` may read `target` iff both share the same domain AND `viewer.path` is a prefix of `target.path`.
2. Local write ownership:
   Each scope writes only inside its own workspace (`actor_folder`). Writing into another
   registered FolderPlace outside `actor.place` is refused at L4 — delegate to the owning
   `place:<id>` scope via shared memory, intentions, or calendar instead.
"""
from __future__ import annotations

import ast
import os
import re
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from harness_agent.places.chats import MAIN

# Shell command prefixes that are strictly read-only inspection (allowed downward via Axiom 1).
_READONLY_CMD_HEADS = frozenset({
    "ls", "dir", "cat", "type", "head", "tail", "less", "more", "wc", "stat", "file",
    "pwd", "rg", "grep", "egrep", "fgrep", "fd", "tree", "which", "where", "readlink",
    "realpath", "du", "df", "echo", "printf", "sort", "uniq", "cut", "tr", "basename",
    "dirname", "printenv", "true", "false", "test", "[",
    "nl", "tac", "rev", "comm", "diff", "cmp", "md5sum", "sha256sum", "cksum",
    "uname", "whoami", "id", "hostname", "date",
    "get-childitem", "get-content", "select-string", "get-item", "get-itemproperty", "test-path",
    "resolve-path", "rvpa", "split-path", "join-path", "get-location", "gl", "get-filehash",
    "get-command", "gcm", "get-date", "get-process", "gps", "get-member", "gm", "compare-object",
    "gci", "gc", "sls", "select-object", "select", "sort-object",
    "measure-object", "measure", "format-table", "ft", "format-list", "fl", "out-string",
    "write-output", "write-host",
})
_FIND_UNSAFE_FLAGS = frozenset({
    "-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls",
})
_READONLY_GIT_ALWAYS = frozenset({
    "status", "log", "diff", "show", "rev-parse", "ls-files", "ls-tree",
    "describe", "shortlog", "blame", "grep", "cat-file", "for-each-ref",
    "name-rev", "merge-base", "rev-list", "count-objects",
})
_READONLY_GIT_SUBS = _READONLY_GIT_ALWAYS | frozenset({"branch", "tag", "remote", "config", "worktree"})
_WRITE_SHELL_RE = re.compile(
    r"(?:^|[\s;|&({])(?:"
    r"tee|rm|rmdir|del|erase|mv|cp|mkdir|touch|chmod|chown|"
    r"set-content|add-content|out-file|new-item|remove-item|move-item|"
    r"copy-item|rename-item|clear-content|ri|ni|mi|cpi|rni|sc|ac|clc"
    r")(?=$|[\s;|&)}])"
    r"|\b(?:sed|perl)\s+-[^\s]*i"
    r"|\b(?:sed|perl)\b[^\n]*--in-place\b"
    r"|\.(?:delete|move|copy|create|writealltext|writeallbytes|appendalltext)\s*\("
    r"|::(?:delete|move|copy|create|writealltext|writeallbytes|appendalltext)\s*\(",
    re.I,
)
_NULL_REDIR_RE = re.compile(
    r"(?:^|(?<=\s))(?:\d+|&|\*)?>>?\s*(?:/dev/null|nul:?|\$null|null|&\d+)(?=$|[\s;|&)}])",
    re.I,
)
_PS_IF_WRAPPER_RE = re.compile(
    r"^if\s*\((?P<cond>.+?)\)\s*\{(?P<then>.+?)\}(?:\s*else\s*\{(?P<else>.+?)\})?$",
    re.I | re.S,
)
_PS_SUBEXPR_WRAPPER_RE = re.compile(
    r"^[@$]?\((?P<inner>.+)\)(?P<prop>(?:\.[A-Za-z_][A-Za-z0-9_]*)*)$",
    re.S,
)
_PY_WRITE_MODULES = frozenset({
    "subprocess", "shutil", "ctypes", "urllib", "http", "socket",
    "sqlite3", "zipfile", "tarfile", "importlib", "tempfile", "pty",
    "fcntl", "mmap", "signal", "webbrowser", "ftplib", "smtplib", "xmlrpc",
})
_PY_WRITE_ATTRS = frozenset({
    "write", "writelines", "write_text", "write_bytes", "touch",
    "unlink", "rmdir", "removedirs", "remove", "rename", "renames", "replace",
    "mkdir", "makedirs", "link", "symlink", "symlink_to", "hardlink_to",
    "system", "popen", "startfile", "fork", "kill", "killpg",
    "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
    "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
    "posix_spawn", "posix_spawnp",
    "chmod", "lchmod", "chown", "lchown", "truncate", "ftruncate", "utime", "mkfifo", "mknod",
})
_PY_WRITE_BUILTINS = frozenset({
    "exec", "eval", "compile", "__import__", "getattr", "setattr", "delattr",
    "globals", "locals", "vars", "breakpoint",
})
_PY_READONLY_OPEN_MODES = frozenset({"r", "rt", "rb", "tr", "br"})
_PY_PATH_READONLY_METHODS = frozenset({
    "read_text", "read_bytes", "exists", "is_file", "is_dir", "is_symlink", "stat", "lstat",
})
_PY_OS_PATH_READONLY_FUNCS = frozenset({
    "exists", "isfile", "isdir", "islink", "getsize", "getmtime",
})
_PY_DISALLOWED_DOWNGRADE_MODULES = frozenset({
    "inspect", "importlib", "pkgutil", "runpy", "ctypes", "gc", "linecache",
})
_PY_SAFE_FILE_HANDLE_METHODS = frozenset({"read", "readline", "readlines", "close"})
_PY_ENV_READ_NAMES = frozenset({"environ", "environb", "getenv", "getenvb"})


@dataclass(frozen=True)
class Scope:
    chat_id: str
    domain: str               # "private" | "external"
    path: tuple[str, ...]
    kind: str                 # "main" | "place" | "new" | "earlier"
    place: str | None
    autonomous: bool          # False for user-created `new` / `earlier` threads
    shared: bool = False

    @property
    def label(self) -> str:
        return "/".join(self.path)


def scope_of(
    chat_id: str,
    meta: dict | None,
    *,
    lookup: Callable[[str], dict | None] | None = None,
    _seen: frozenset[str] = frozenset(),
) -> Scope:
    """Derive the canonical Scope for `chat_id` from its persisted chat metadata.

    When `lookup` is supplied and `meta["parent_chat"]` names a private parent chat, the
    scope path extends the parent's path (`parent.path + ("thread:<chat_id>",)`), preserving
    Axiom 1 downward read visibility and direct parent reporting for nested sub-windows.
    """
    info = meta if isinstance(meta, dict) else {}
    kind = str(info.get("kind") or ("main" if chat_id == MAIN else "new"))
    place = str(info.get("place") or "").strip() or None
    thing = str(info.get("thing") or "").strip() or None
    is_shared = bool(thing and not thing.startswith("private:"))
    if is_shared:
        return Scope(
            chat_id=chat_id,
            domain="external",
            path=("external", f"place:{place or 'unknown'}", f"thing:{thing}"),
            kind=kind,
            place=place,
            autonomous=(kind == "place"),
            shared=True,
        )
    if chat_id == MAIN or kind == "main":
        return Scope(
            chat_id=chat_id,
            domain="private",
            path=("identity",),
            kind="main",
            place=place,
            autonomous=True,
            shared=False,
        )
    if kind == "place" and place:
        return Scope(
            chat_id=chat_id,
            domain="private",
            path=("identity", f"place:{place}"),
            kind="place",
            place=place,
            autonomous=True,
            shared=False,
        )
    parent_chat = str(info.get("parent_chat") or "").strip() or None
    if parent_chat and lookup is not None and parent_chat not in _seen and len(_seen) < 8:
        parent_meta = lookup(parent_chat)
        if isinstance(parent_meta, dict):
            parent_scope = scope_of(
                parent_chat,
                parent_meta,
                lookup=lookup,
                _seen=_seen | {chat_id},
            )
            if parent_scope.domain == "private":
                return Scope(
                    chat_id=chat_id,
                    domain="private",
                    path=parent_scope.path + (f"thread:{chat_id}",),
                    kind=kind,
                    place=place,
                    autonomous=False,
                    shared=False,
                )
    # User-started `new` (or read-only `earlier`) thread: strictly reactive-only.
    path = ("identity", f"place:{place}", f"thread:{chat_id}") if place else ("identity", f"thread:{chat_id}")
    return Scope(
        chat_id=chat_id,
        domain="private",
        path=path,
        kind=kind,
        place=place,
        autonomous=False,
        shared=False,
    )


def nesting_depth(chat_id: str, lookup: Callable[[str], dict | None]) -> int:
    """Count explicit `parent_chat` nesting hops above `chat_id` (0 for top-level chats)."""
    depth = 0
    seen = {chat_id}
    cur = chat_id
    while depth < 8:
        meta = lookup(cur)
        if not isinstance(meta, dict):
            break
        parent = str(meta.get("parent_chat") or "").strip()
        if not parent or parent in seen:
            break
        seen.add(parent)
        depth += 1
        cur = parent
    return depth


def place_scope(place_id: str) -> Scope:
    """Canonical scope node for a registered private place."""
    return Scope(
        chat_id=f"place-{place_id}",
        domain="private",
        path=("identity", f"place:{place_id}"),
        kind="place",
        place=place_id,
        autonomous=True,
        shared=False,
    )


def can_read_scope(viewer: Scope, target: Scope) -> bool:
    """Axiom 1: strict one-way downward read visibility along the scope tree."""
    if viewer.domain != target.domain:
        return False
    if len(viewer.path) > len(target.path):
        return False
    return target.path[:len(viewer.path)] == viewer.path


def can_read_place(viewer: Scope, place_id: str) -> bool:
    """Whether `viewer` has downward read visibility into registered place `place_id`."""
    return can_read_scope(viewer, place_scope(place_id))


def parent_scope_chat(scope: Scope, find_place_chat: Callable[[str], str | None]) -> str | None:
    """Resolve the immediate parent chat ID in the private scope tree, or None for root/external."""
    if scope.domain != "private" or len(scope.path) <= 1:
        return None
    parent_path = scope.path[:-1]
    if parent_path == ("identity",):
        return MAIN
    if parent_path[-1].startswith("thread:"):
        return parent_path[-1].split(":", 1)[1]
    if len(parent_path) == 2 and parent_path[1].startswith("place:"):
        pid = parent_path[1].split(":", 1)[1]
        return find_place_chat(pid) or MAIN
    return MAIN


def _norm_dir(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(str(path)))).rstrip(os.sep)


def _is_within(resolved: str, root: str) -> bool:
    return bool(root) and (resolved == root or resolved.startswith(root + os.sep))


def can_write_folder(
    actor: Scope,
    target_path: str | Path,
    *,
    actor_folder: str | Path | None,
    registered_places: dict[str, str | Path],
) -> tuple[bool, str | None]:
    """Axiom 2: write ownership is local to `actor`'s own workspace.

    Returns `(True, None)` when allowed, or `(False, owner_place_id)` when `target_path`
    falls inside a registered FolderPlace owned by a different scope.
    """
    if not target_path:
        return True, None
    raw = os.path.expanduser(str(target_path))
    if not os.path.isabs(raw):
        if not actor_folder:
            return True, None
        raw = os.path.join(str(actor_folder), raw)
    resolved = _norm_dir(raw)
    if actor_folder and _is_within(resolved, _norm_dir(actor_folder)):
        return True, None
    # Match longest registered place root first (handles nested folders cleanly).
    ranked = sorted(
        ((pid, _norm_dir(folder)) for pid, folder in registered_places.items() if folder),
        key=lambda item: len(item[1]),
        reverse=True,
    )
    for pid, norm_root in ranked:
        if _is_within(resolved, norm_root):
            if actor.place == pid:
                return True, None
            return False, pid
    return True, None


def _open_call_is_readonly(node: ast.Call, *, mode_pos: int) -> bool:
    """True iff an `open(...)` / `Path.open(...)` call uses an explicit read-only literal mode (or default)."""
    if any(isinstance(arg, ast.Starred) for arg in node.args):
        return False
    if any(kw.arg is None for kw in node.keywords):
        return False
    mode_node = None
    if len(node.args) > mode_pos:
        mode_node = node.args[mode_pos]
    for kw in node.keywords:
        if kw.arg == "mode":
            mode_node = kw.value
    if mode_node is None:
        return True
    if not isinstance(mode_node, ast.Constant) or not isinstance(mode_node.value, str):
        return False
    return mode_node.value in _PY_READONLY_OPEN_MODES


def _python_snippet_is_readonly(code: str) -> bool:
    """AST-based check: True iff an inline `python -c` snippet performs no writes or subprocesses."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    os_aliases: set[str] = {"os"}
    io_aliases: set[str] = {"io"}
    direct_unsafe_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".", 1)[0]
                if root_mod in _PY_WRITE_MODULES:
                    return False
                if alias.name == "os":
                    os_aliases.add(alias.asname or "os")
                elif alias.name == "io":
                    io_aliases.add(alias.asname or "io")
        elif isinstance(node, ast.ImportFrom):
            root_mod = (node.module or "").split(".", 1)[0]
            if root_mod in _PY_WRITE_MODULES:
                return False
            for alias in node.names:
                if alias.name == "*":
                    return False
                bound = alias.asname or alias.name
                if root_mod == "os" and (alias.name == "open" or alias.name in _PY_WRITE_ATTRS):
                    direct_unsafe_names.add(bound)
                elif alias.name in _PY_WRITE_ATTRS:
                    direct_unsafe_names.add(bound)
        elif isinstance(node, ast.Attribute):
            if node.attr in _PY_WRITE_ATTRS or node.attr.startswith("__"):
                return False
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name):
                if fn.id in _PY_WRITE_BUILTINS or fn.id in direct_unsafe_names:
                    return False
                if fn.id == "open" and not _open_call_is_readonly(node, mode_pos=1):
                    return False
            elif isinstance(fn, ast.Attribute) and fn.attr == "open":
                # `os.open(path, flags)` takes numeric flags and can create/write files: always reject.
                if isinstance(fn.value, ast.Name) and fn.value.id in os_aliases:
                    return False
                if isinstance(fn.value, ast.Name) and fn.value.id in io_aliases:
                    if not _open_call_is_readonly(node, mode_pos=1):
                        return False
                else:
                    if not _open_call_is_readonly(node, mode_pos=0):
                        return False
    return True


def _has_active_shell_expansion(text: str) -> bool:
    """True when `text` contains command/process substitution (`$(...)`, backticks, `<(...)`,
    `>(...)`) outside single quotes, or an unquoted single `&` background separator."""
    quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
                i += 1
                continue
            if ch == "`" or (ch == "$" and i + 1 < n and text[i + 1] == "("):
                return True
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "`":
            return True
        if ch in ("$", "<", ">") and i + 1 < n and text[i + 1] == "(":
            return True
        if ch == "&":
            prev_ch = text[i - 1] if i > 0 else ""
            next_ch = text[i + 1] if i + 1 < n else ""
            # Allow `&&` (handled by segment splitter) and `>&2` / `2>&1` / `&>` fd redirects.
            if next_ch == "&":
                i += 2
                continue
            if prev_ch != ">" and next_ch != ">":
                return True
        i += 1
    return False


def _split_shell_tokens(seg: str) -> list[str]:
    try:
        tokens = shlex.split(seg, posix=not bool(re.search(r"[A-Za-z]:\\", seg)))
        return [t.strip("\"'") if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t for t in tokens]
    except ValueError:
        return seg.split()


def _unwrap_shell_wrapper(text: str) -> str:
    """Unwrap outer `powershell -Command "..."`, `bash -lc "..."`, `cmd /c "..."` wrappers
    only when the command is a single unchained shell invocation (never discarding trailing
    `&&` / `;` / `|` segments)."""
    cur = text.strip()
    for _ in range(3):
        if len(_split_shell_segments(cur)) != 1:
            break
        parts = _split_shell_tokens(cur)
        if len(parts) < 3:
            break
        head = os.path.basename(parts[0].strip("\"'")).lower()
        if head in ("powershell", "powershell.exe", "pwsh", "pwsh.exe"):
            for i, tok in enumerate(parts[1:], start=1):
                if tok.lower() in ("-c", "-command") and i + 1 < len(parts):
                    cur = " ".join(parts[i + 1:]).strip()
                    break
            else:
                break
        elif head in ("bash", "sh", "zsh"):
            for i, tok in enumerate(parts[1:], start=1):
                if tok in ("-c", "-lc") and i + 1 < len(parts):
                    if i + 2 != len(parts):
                        return cur
                    cur = parts[i + 1].strip()
                    break
            else:
                break
        elif head in ("cmd", "cmd.exe"):
            for i, tok in enumerate(parts[1:], start=1):
                if tok.lower() == "/c" and i + 1 < len(parts):
                    cur = " ".join(parts[i + 1:]).strip()
                    break
            else:
                break
        else:
            break
    return cur


def _mask_quoted(text: str) -> str:
    """Replace characters inside single/double quotes with spaces while preserving string offsets."""
    masked_chars: list[str] = []
    quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            if ch == "\\" and quote == '"' and i + 1 < n and text[i + 1] == '"':
                masked_chars.append(" ")
                masked_chars.append(" ")
                i += 2
                continue
            if ch == quote:
                masked_chars.append(ch)
                quote = None
            else:
                masked_chars.append(" ")
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            masked_chars.append(ch)
            i += 1
            continue
        masked_chars.append(ch)
        i += 1
    return "".join(masked_chars)


def _is_readonly_git_command(parts: list[str]) -> bool:
    """Return True iff tokenized `git` command `parts` (starting with git/git.exe) is strictly read-only."""
    if not parts:
        return False
    head = os.path.basename(parts[0].strip("\"'")).lower()
    if head not in ("git", "git.exe"):
        return False
    sub = ""
    sub_args: list[str] = []
    idx = 1
    while idx < len(parts):
        tok = parts[idx]
        if tok in ("-c", "--config-env") or tok.startswith(("-c", "--config-env=")):
            return False
        if tok in ("-C", "--git-dir", "--work-tree", "--namespace"):
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        sub = tok.lower()
        sub_args = parts[idx + 1:]
        break
    if not sub:
        return True
    if sub == "diff" and any(a == "--output" or a.startswith("--output=") for a in sub_args):
        return False
    if sub in _READONLY_GIT_ALWAYS:
        return True
    if sub == "worktree":
        return bool(sub_args) and sub_args[0].lower() == "list"
    if sub == "branch":
        mut_flags = {
            "-d", "-D", "-m", "-M", "-c", "-C", "-u",
            "--delete", "--move", "--copy", "--set-upstream-to", "--unset-upstream",
            "--edit-description", "--track", "--no-track",
        }
        if any(a in mut_flags or a.startswith("--set-upstream-to=") for a in sub_args):
            return False
        list_flags = {
            "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "-l", "--list",
            "--show-current", "--contains", "--no-contains", "--merged", "--no-merged",
            "--format", "--sort", "--color", "--no-color",
        }
        has_list_flag = any(
            a in list_flags or a.startswith(("--format=", "--sort=", "--contains=", "--merged="))
            for a in sub_args
        )
        pos = [a for a in sub_args if not a.startswith("-")]
        return (not pos) or has_list_flag
    if sub == "tag":
        mut_flags = {"-d", "-a", "-s", "-u", "-f", "-m", "--delete", "--annotate", "--sign", "--force"}
        if any(a in mut_flags for a in sub_args):
            return False
        pos = [a for a in sub_args if not a.startswith("-")]
        has_list = any(a in ("-l", "--list", "-v", "--verify", "--contains", "--merged") for a in sub_args)
        return (not pos) or has_list
    if sub == "remote":
        if not sub_args:
            return True
        if all(a in ("-v", "--verbose") for a in sub_args):
            return True
        return sub_args[0].lower() in ("show", "get-url")
    if sub == "config":
        mut_flags = {"--unset", "--unset-all", "--add", "--replace-all", "--rename-section", "--remove-section", "-e", "--edit"}
        if any(a in mut_flags for a in sub_args):
            return False
        ro_flags = {"-l", "--list", "--get", "--get-all", "--get-regexp", "--get-urlmatch", "--show-origin", "--show-scope"}
        return any(a in ro_flags for a in sub_args)
    return False


def is_readonly_shell_command(command: str, *, _depth: int = 0) -> bool:
    """Conservative check: True when every command segment is strictly read-only inspection."""
    if _depth > 4:
        return False
    text = _unwrap_shell_wrapper(str(command or "").strip())
    if not text:
        return False
    if _has_active_shell_expansion(text):
        return False
    masked = _NULL_REDIR_RE.sub(" ", _mask_quoted(text))
    if ">" in masked or _WRITE_SHELL_RE.search(masked):
        return False
    segments = _split_shell_segments(text)
    if not segments:
        return False
    for seg in segments:
        seg_clean = _NULL_REDIR_RE.sub(" ", seg).strip()
        if not seg_clean or seg_clean.startswith("#"):
            continue
        # PowerShell `if (<cond>) { <body> } [else { <else> }]` when every branch is read-only.
        m_if = _PS_IF_WRAPPER_RE.match(seg_clean)
        if m_if:
            branches = [m_if.group("cond"), m_if.group("then")]
            if m_if.group("else"):
                branches.append(m_if.group("else"))
            if all(is_readonly_shell_command(b, _depth=_depth + 1) for b in branches):
                continue
            return False
        # PowerShell subexpression `(Get-ChildItem ...).Count` or `@(Test-Path ...)`.
        m_sub = _PS_SUBEXPR_WRAPPER_RE.match(seg_clean)
        if m_sub:
            if is_readonly_shell_command(m_sub.group("inner"), _depth=_depth + 1):
                continue
            return False
        parts = _split_shell_tokens(seg_clean)
        if not parts:
            continue
        head = os.path.basename(parts[0].strip("\"'"))
        head_low = head.lower()
        if head_low in ("cd", "set-location", "sl", "pushd", "popd"):
            continue
        if head_low in _READONLY_CMD_HEADS:
            continue
        if head_low == "find":
            if any(p.lower() in _FIND_UNSAFE_FLAGS for p in parts[1:]):
                return False
            continue
        if head_low == "env":
            if len(parts) == 1:
                continue
            return False
        if head_low == "sed":
            if any(p == "-i" or p.startswith("-i") or p == "--in-place" for p in parts[1:]):
                return False
            continue
        if head_low in ("python", "python3", "python.exe", "py", "py.exe"):
            code_arg = None
            for i, tok in enumerate(parts[1:], start=1):
                if tok == "-c" and i + 1 < len(parts):
                    code_arg = parts[i + 1]
                    break
            if code_arg is not None and _python_snippet_is_readonly(code_arg):
                continue
            return False
        if head_low in ("git", "git.exe"):
            if _is_readonly_git_command(parts):
                continue
            return False
        return False
    return True


def find_command_foreign_place(
    actor: Scope,
    command: str,
    *,
    actor_folder: str | Path | None,
    registered_places: dict[str, str | Path],
) -> str | None:
    """Detect whether a mutating shell command targets another registered FolderPlace's path.

    Returns the owning `place_id` if a foreign place directory is referenced by a non-read-only
    command, else None.
    """
    text = str(command or "").strip()
    if not text or is_readonly_shell_command(text):
        return None
    norm_cmd = re.sub(r"/+", "/", text.replace("\\", "/")).lower()
    actor_norm = re.sub(r"/+", "/", _norm_dir(actor_folder).replace("\\", "/")).lower() if actor_folder else ""
    ranked = sorted(
        ((pid, _norm_dir(folder)) for pid, folder in registered_places.items() if folder),
        key=lambda item: len(item[1]),
        reverse=True,
    )
    for pid, norm_root in ranked:
        if actor.place == pid:
            continue
        needle = re.sub(r"/+", "/", norm_root.replace("\\", "/")).lower()
        if not needle or (actor_norm and needle == actor_norm):
            continue
        if needle in norm_cmd:
            return pid
    return None


# ---------------------------------------------------------------------------
# Unified First-Principles Space Partition & Target-Space Resolution SSOT
#
# Every local filesystem path maps deterministically (longest-prefix match) to
# exactly one Space in `SpaceTable`:
#   - workspace   : identity personal workspace (`kind="workspace"`, quota-bounded)
#   - folder      : registered FolderPlace or chat worktree copy (`kind="folder"`)
#   - unconnected : any other local path (`kind="unconnected"`, `proactive="learn"`)
#
# Non-folder places (`ssh`, `desktop`, `browser`, `space`) occupy the same `Space`
# type with `root=None`. One unified resolver (`resolve_action_targets`) serves
# structured file tools and shell commands alike, distinguishing command executables
# and read-only inputs from mutated/deleted target paths.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Space:
    id: str | None
    kind: str                    # "workspace" | "folder" | "ssh" | "desktop" | "browser" | "space" | "unconnected"
    root: str | None             # normalized local directory root (None for non-folder/unconnected)
    proactive: str               # "off" | "learn" | "do"
    own_place: bool              # True iff actor's scope owns writes in this space
    name: str
    quota_enforced: bool = False
    place_id: str | None = None  # registered place id for norms/delegation hints (None for workspace/unconnected)


UNCONNECTED_SPACE = Space(
    id=None,
    kind="unconnected",
    root=None,
    proactive="learn",
    own_place=False,
    name="Unconnected",
    quota_enforced=False,
    place_id=None,
)


@dataclass(frozen=True)
class ActionTarget:
    space: Space
    effect: str
    path: str | None = None
    is_cleanup: bool = False


@dataclass(frozen=True)
class SpaceTable:
    """Total, deterministic longest-prefix partition of local paths into Spaces."""

    default_space: Space
    roots: tuple[Space, ...]
    default_cwd: str | None = None

    @classmethod
    def build(
        cls,
        *,
        default_space: Space,
        rooted_spaces: list[Space] | tuple[Space, ...],
        default_cwd: str | Path | None = None,
    ) -> "SpaceTable":
        seen: dict[tuple[str, str], Space] = {}
        for sp in rooted_spaces:
            if not sp.root:
                continue
            norm = _norm_dir(sp.root)
            normalized = Space(
                id=sp.id,
                kind=sp.kind,
                root=norm,
                proactive=sp.proactive,
                own_place=sp.own_place,
                name=sp.name,
                quota_enforced=sp.quota_enforced,
                place_id=sp.place_id,
            )
            key = (norm, normalized.kind)
            # Prefer own_place=True or workspace if identical root appears twice.
            prev = seen.get(key)
            if prev is None or (normalized.own_place and not prev.own_place):
                seen[key] = normalized
        ranked = tuple(
            sorted(
                seen.values(),
                key=lambda s: (-len(s.root or ""), 0 if s.kind == "workspace" else 1, 0 if s.own_place else 1),
            )
        )
        cwd_norm = _norm_dir(default_cwd) if default_cwd else default_space.root
        return cls(default_space=default_space, roots=ranked, default_cwd=cwd_norm)

    def resolve_path(self, path: str | Path | None, *, base_dir: str | Path | None = None) -> Space:
        """Map any local path (relative or absolute) to its unique owning Space."""
        if not path:
            return self.default_space
        raw = str(path).strip()
        if not raw:
            return self.default_space
        expanded = os.path.expanduser(raw)
        if not os.path.isabs(expanded):
            anchor = str(base_dir or self.default_cwd or self.default_space.root or "")
            if not anchor:
                return self.default_space
            expanded = os.path.join(anchor, expanded)
        resolved = _norm_dir(expanded)
        for sp in self.roots:
            if sp.root and _is_within(resolved, sp.root):
                return sp
        return UNCONNECTED_SPACE


def _resolve_linked_git_worktree_owner(
    path: str | Path | None,
    table: SpaceTable,
    *,
    base_dir: str | Path | None = None,
) -> Space | None:
    """If `path` lies inside a linked git worktree under a personal `workspace` space whose
    `.git` file points to `<FolderPlace>/.git/worktrees/<name>`, return that owning registered
    FolderPlace `Space`.

    Walks upward strictly within the `workspace` root so repository-scoped actions (`git`
    mutations/pushes/branch deletes, `gh pr ...`, publishes) obey the source FolderPlace's
    Axiom 2 write ownership and scoped norms, while ordinary workspace file edits and temp
    directory cleanups remain governed by `workspace`.
    """
    raw = str(path or base_dir or table.default_cwd or "").strip()
    if not raw:
        return None
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        anchor = str(base_dir or table.default_cwd or table.default_space.root or "")
        if not anchor:
            return None
        expanded = os.path.join(anchor, expanded)
    resolved = _norm_dir(expanded)
    base_space = table.resolve_path(resolved)
    if base_space.kind != "workspace" or not base_space.root:
        return None
    ws_root = base_space.root

    cur = Path(resolved)
    for _ in range(64):
        cur_norm = _norm_dir(cur)
        if not _is_within(cur_norm, ws_root):
            break
        dot_git = cur / ".git"
        try:
            is_dir = dot_git.is_dir()
            is_file = (not is_dir) and dot_git.is_file()
        except OSError:
            is_dir = False
            is_file = False
        if is_dir:
            # Independent git clone inside workspace (not a linked worktree).
            return None
        if is_file:
            try:
                with dot_git.open("r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read(4096)
            except OSError:
                return None
            raw_gitdir = ""
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("gitdir:"):
                    raw_gitdir = stripped.split(":", 1)[1].strip()
                    break
            if not raw_gitdir:
                return None
            gitdir_exp = os.path.expanduser(raw_gitdir)
            if not os.path.isabs(gitdir_exp):
                gitdir_exp = os.path.join(str(cur), gitdir_exp)
            norm_gitdir = _norm_dir(gitdir_exp)
            for sp in table.roots:
                if sp.kind != "folder" or not sp.place_id or not sp.root:
                    continue
                wt_root = _norm_dir(os.path.join(sp.root, ".git", "worktrees"))
                if norm_gitdir.startswith(wt_root + os.sep):
                    return sp
            return None
        if cur_norm == ws_root or cur.parent == cur:
            break
        cur = cur.parent
    return None


_NULL_SINKS = frozenset({"/dev/null", "nul", "nul:", "$null", "null"})
_CMD_PREFIX_WRAPPERS = frozenset({"&", "call", "nohup", "command", "time", "env", "sudo", "exec"})
_DELETE_CMD_HEADS = frozenset({"rm", "rmdir", "rd", "del", "erase", "remove-item", "ri", "unlink"})
_DELETE_VALUE_FLAGS = frozenset({"-erroraction", "-ea", "-include", "-exclude", "-filter", "-warningaction"})
_DELETE_PATH_FLAGS = frozenset({"-path", "-literalpath"})
_MUTATE_COPY_HEADS = frozenset({"cp", "copy", "copy-item", "cpi"})
_MUTATE_MOVE_HEADS = frozenset({"mv", "move", "move-item", "mi", "ren", "rename", "rename-item", "rni"})
_MUTATE_CREATE_HEADS = frozenset({
    "mkdir", "md", "touch", "new-item", "ni", "chmod", "chown",
    "clear-content", "clc", "set-content", "sc", "add-content", "ac", "out-file", "tee",
})
_NAV_PUSH_HEADS = frozenset({"cd", "chdir", "set-location", "sl", "pushd", "push-location"})
_NAV_POP_HEADS = frozenset({"popd", "pop-location"})
_PATH_VALUE_FLAGS = frozenset({
    "--user-data-dir", "--output", "-o", "--out", "--outdir", "--output-dir",
    "--dest", "--destination", "--target", "--target-dir", "--dir", "--workdir",
    "--cwd", "--prefix", "--data-dir", "--cache-dir", "--file", "--path",
    "-path", "-literalpath", "-destination", "-filepath",
})
_PS_ENV_ASSIGN_RE = re.compile(r"^\$env:([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$", re.I | re.S)
_PS_ASSIGN_RE = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$", re.S)
_POSIX_ASSIGN_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=([^\s;|&]+)$")
_JOIN_PATH_RE = re.compile(r"^join-path\s+(.+)$", re.I)
_REDIR_RE = re.compile(r"""(?:^|(?<=\s))(?:\d+|&|\*)?>>?\s*(?:"([^"]*)"|'([^']*)'|([^\s;|&)\]]+))""")
_EFFECT_RANK = {
    "read": 0,
    "change": 1,
    "delete": 2,
    "send": 3,
    "publish": 4,
    "pay": 5,
    "irreversible": 6,
    "credentials": 7,
    "login": 8,
}


def _is_null_sink(raw: str) -> bool:
    s = str(raw or "").strip().strip("\"'").lower()
    return not s or s in _NULL_SINKS or s.startswith("&")


def _looks_like_url(raw: str) -> bool:
    s = str(raw or "").strip().strip("\"'").lower()
    return bool(re.match(r"^(?:https?|file|ftp|ssh|ws|wss|mailto|data)://", s))


def _looks_like_abs_path(raw: str) -> bool:
    s = str(raw or "").strip().strip("\"'")
    if not s or _looks_like_url(s):
        return False
    return s.startswith("~") or os.path.isabs(s) or (len(s) >= 3 and s[1] == ":" and s[2] in ("/", "\\"))


def _expand_vars_inline(expr: str, vars_map: dict[str, str]) -> str:
    """Substitute tracked `$var` / `$env:var` / `${var}` entries without stripping outer quotes."""
    s = str(expr or "")
    if not s:
        return ""
    temp_dir = tempfile.gettempdir()
    home_dir = os.path.expanduser("~")
    env_keys = sorted((k[4:] for k in vars_map if k.startswith("env:")), key=len, reverse=True)
    for ek in env_keys:
        val = vars_map[f"env:{ek}"]
        s = re.sub(rf"\$env:{re.escape(ek)}(?![A-Za-z0-9_])", lambda _, v=val: v, s, flags=re.I)
    s = re.sub(r"\$env:(?:TEMP|TMP)\b", lambda _: temp_dir, s, flags=re.I)
    s = re.sub(r"%(?:TEMP|TMP)%", lambda _: temp_dir, s, flags=re.I)
    s = re.sub(r"\$\{?TMPDIR\}?\b", lambda _: temp_dir, s)
    s = re.sub(r"\$env:USERPROFILE\b", lambda _: home_dir, s, flags=re.I)
    s = re.sub(r"%USERPROFILE%", lambda _: home_dir, s, flags=re.I)
    s = re.sub(r"\$\{?HOME\}?\b", lambda _: home_dir, s)
    plain_keys = sorted((k for k in vars_map if not k.startswith("env:")), key=len, reverse=True)
    for k in plain_keys:
        val = vars_map[k]
        s = re.sub(rf"\$\{{?{re.escape(k)}\}}?(?![A-Za-z0-9_])", lambda _, v=val: v, s, flags=re.I)
    return s


def _expand_env_and_vars(expr: str, vars_map: dict[str, str]) -> str:
    s = str(expr or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1]
    if not s:
        return ""
    return _expand_vars_inline(s, vars_map).strip().strip("\"'")


def _split_pythonpath_entries(raw: str) -> list[str]:
    """Split a `PYTHONPATH` string into entries while preserving Windows drive letters (`C:\\...`)."""
    val = str(raw or "").strip().strip("\"'")
    if not val:
        return []
    if ";" in val:
        return [p.strip().strip("\"'") for p in val.split(";") if p.strip()]
    if ":" in val and not re.match(r"^[A-Za-z]:[/\\][^:]*$", val):
        return [p.strip().strip("\"'") for p in val.split(":") if p.strip()]
    return [val]


def _eval_shell_value(expr: str, vars_map: dict[str, str]) -> str:
    """Evaluate a simple shell value expression (literals, env vars, $var, PowerShell Join-Path)."""
    s = str(expr or "").strip()
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        s = s[1:-1].strip()
    m = _JOIN_PATH_RE.match(s)
    if m:
        parts = _split_shell_tokens(m.group(1))
        segs: list[str] = []
        i = 0
        while i < len(parts):
            tok = parts[i]
            if tok.lower() in ("-path", "-childpath", "-additionalchildpath"):
                i += 1
                continue
            if tok.startswith("-"):
                i += 1
                continue
            val = _expand_env_and_vars(tok, vars_map)
            if val:
                segs.append(val)
            i += 1
        if segs:
            return os.path.join(*segs)
    return _expand_env_and_vars(s, vars_map)


def _split_shell_segments(text: str, *, include_pipes: bool = True) -> list[str]:
    """Split a shell script on top-level newlines, `;`, `&&`, `||` (and optionally `|`) while
    respecting single/double quotes, parenthesized sub-expressions, and curly-braced scriptblocks."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    paren = 0
    brace = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n and text[i + 1] == '"':
                i += 1
                buf.append(text[i])
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            paren += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")" and paren > 0:
            paren -= 1
            buf.append(ch)
            i += 1
            continue
        if ch == "{":
            brace += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "}" and brace > 0:
            brace -= 1
            buf.append(ch)
            i += 1
            continue
        if paren == 0 and brace == 0:
            if ch in ("\n", "\r", ";"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
            if ch in ("&", "|") and i + 1 < n and text[i + 1] == ch:
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 2
                continue
            if include_pipes and ch == "|":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _extract_paren_subcommands(rhs: str) -> list[str]:
    """Extract top-level parenthesized subcommands from an RHS like `(& $chrome ...) -join ...`
    or `$(rm -rf ...)`."""
    out: list[str] = []
    quote: str | None = None
    depth = 0
    start = -1
    i = 0
    n = len(rhs)
    while i < n:
        ch = rhs[i]
        if quote is not None:
            if ch == "\\" and quote == '"' and i + 1 < n and rhs[i + 1] == '"':
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "(":
            if depth == 0:
                start = i + 1
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
            if depth == 0 and start >= 0:
                inner = rhs[start:i].strip()
                if inner:
                    out.append(inner)
                start = -1
        i += 1
    return out


def _extract_redirections(seg: str, vars_map: dict[str, str]) -> tuple[list[str], str]:
    """Extract non-null output redirection target paths from `seg` outside quotes."""
    targets: list[str] = []
    masked = _mask_quoted(seg)

    spans_to_blank: list[tuple[int, int]] = []
    for m in _REDIR_RE.finditer(masked):
        raw_slice = seg[m.start():m.end()]
        # Pull the actual target token from the unmasked original segment.
        op_m = re.search(r">>?\s*(.+)$", raw_slice)
        raw_target = op_m.group(1).strip() if op_m else ""
        if not _is_null_sink(raw_target):
            expanded = _eval_shell_value(raw_target, vars_map)
            if expanded and not _is_null_sink(expanded):
                targets.append(expanded)
        spans_to_blank.append((m.start(), m.end()))

    if not spans_to_blank:
        return targets, seg
    pieces: list[str] = []
    last = 0
    for s, e in spans_to_blank:
        pieces.append(seg[last:s])
        pieces.append(" ")
        last = e
    pieces.append(seg[last:])
    return targets, "".join(pieces).strip()


@dataclass(frozen=True)
class _PythonSnippetAnalysis:
    is_readonly: bool
    ast_verified: bool
    mutating_paths: list[str]
    readonly_paths: list[str]
    has_delete: bool
    reads_env: bool
    sys_path_is_import_only: bool


def _is_int_constant(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return _is_int_constant(node.operand)
    return False


def _is_safe_ro_handle_usage(
    open_call: ast.Call,
    parent_of: dict[ast.AST, ast.AST],
    tree: ast.AST,
    shadowed: set[str],
) -> bool:
    """True iff the file handle returned by a read-only `open(...)` call is consumed strictly
    through read-only operations and can never leak its `.name` path into a subsequent write."""
    parent = parent_of.get(open_call)
    # Pattern A: direct chained `open(lit, 'r').read()` / `.readline()` / `.readlines()`
    if (
        isinstance(parent, ast.Attribute)
        and parent.value is open_call
        and parent.attr in _PY_SAFE_FILE_HANDLE_METHODS
    ):
        grand = parent_of.get(parent)
        return isinstance(grand, ast.Call) and grand.func is parent

    # Pattern B: `with open(lit, 'r') as fh:` where `fh` is uniquely bound and read-only used.
    if isinstance(parent, ast.withitem) and parent.context_expr is open_call:
        opt = parent.optional_vars
        if opt is None:
            return True
        if not isinstance(opt, ast.Name):
            return False
        fh_name = opt.id
        # Require `fh_name` to be bound ONLY at this single `with ... as fh:` site.
        store_sites = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Name) and n.id == fh_name and isinstance(n.ctx, (ast.Store, ast.Del))
        ]
        if len(store_sites) != 1 or store_sites[0] is not opt:
            return False
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Name) and n.id == fh_name and isinstance(n.ctx, ast.Load)):
                continue
            p = parent_of.get(n)
            # `fh.read(...)` / `fh.readline(...)` / `fh.readlines(...)` / `fh.close()`
            if isinstance(p, ast.Attribute) and p.value is n and p.attr in _PY_SAFE_FILE_HANDLE_METHODS:
                gp = parent_of.get(p)
                if isinstance(gp, ast.Call) and gp.func is p:
                    continue
                return False
            # `for line in fh:` or `[line for line in fh]`
            if isinstance(p, (ast.For, ast.comprehension)) and p.iter is n:
                continue
            # `list(fh)`
            if (
                isinstance(p, ast.Call)
                and isinstance(p.func, ast.Name)
                and p.func.id == "list"
                and "list" not in shadowed
                and len(p.args) == 1
                and p.args[0] is n
                and not p.keywords
            ):
                continue
            return False
        return True

    return False


def _inspect_python_snippet_paths(code: str) -> _PythonSnippetAnalysis:
    """AST-classify string literal paths in a `python -c` snippet into read-only/import-only
    vs mutating paths under strict Axiom 2 fail-closed rules."""
    if _python_snippet_is_readonly(code):
        return _PythonSnippetAnalysis(
            is_readonly=True,
            ast_verified=True,
            mutating_paths=[],
            readonly_paths=[],
            has_delete=False,
            reads_env=False,
            sys_path_is_import_only=True,
        )
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return _PythonSnippetAnalysis(
            is_readonly=False,
            ast_verified=False,
            mutating_paths=[],
            readonly_paths=[],
            has_delete=False,
            reads_env=True,
            sys_path_is_import_only=False,
        )

    parent_of: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parent_of[child] = parent

    # Collect every name bound/rebound by assignment, def, class, loop, except, or walrus so
    # shadowing built-ins or imported helpers (`open = ...`, `Path = ...`, `sys = ...`) always
    # disqualifies them from read-only allowlisting.
    shadowed: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            shadowed.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            shadowed.add(node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for arg in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                ):
                    shadowed.add(arg.arg)
                if node.args.vararg:
                    shadowed.add(node.args.vararg.arg)
                if node.args.kwarg:
                    shadowed.add(node.args.kwarg.arg)
        elif isinstance(node, ast.ExceptHandler) and isinstance(node.name, str):
            shadowed.add(node.name)

    sys_aliases: set[str] = set()
    os_aliases: set[str] = set()
    os_path_aliases: set[str] = set()
    io_aliases: set[str] = set()
    pathlib_aliases: set[str] = set()
    path_cls_aliases: set[str] = set()
    listdir_aliases: set[str] = set()
    os_path_ro_aliases: set[str] = set()
    imported_bindings: dict[str, int] = {}

    def _record_import(bound: str) -> None:
        imported_bindings[bound] = imported_bindings.get(bound, 0) + 1

    has_delete = False
    allow_downgrade = True
    reads_env = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".", 1)[0]
                if root_mod in _PY_DISALLOWED_DOWNGRADE_MODULES:
                    allow_downgrade = False
                bound = alias.asname or root_mod
                _record_import(bound)
                if alias.name == "sys":
                    sys_aliases.add(alias.asname or "sys")
                elif alias.name == "os":
                    os_aliases.add(alias.asname or "os")
                elif alias.name == "os.path":
                    if alias.asname:
                        os_path_aliases.add(alias.asname)
                    else:
                        os_aliases.add("os")
                elif alias.name == "io":
                    io_aliases.add(alias.asname or "io")
                elif alias.name == "pathlib":
                    pathlib_aliases.add(alias.asname or "pathlib")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root_mod = mod.split(".", 1)[0]
            if root_mod in _PY_DISALLOWED_DOWNGRADE_MODULES:
                allow_downgrade = False
            for alias in node.names:
                if alias.name == "*":
                    allow_downgrade = False
                    continue
                bound = alias.asname or alias.name
                _record_import(bound)
                if mod == "pathlib" and alias.name == "Path":
                    path_cls_aliases.add(bound)
                elif mod == "os" and alias.name == "listdir":
                    listdir_aliases.add(bound)
                elif mod == "os" and alias.name == "path":
                    os_path_aliases.add(bound)
                elif mod == "os.path" and alias.name in _PY_OS_PATH_READONLY_FUNCS:
                    os_path_ro_aliases.add(bound)
                elif mod == "os" and alias.name in ("chdir", "fchdir"):
                    allow_downgrade = False
                elif mod == "os" and alias.name in _PY_ENV_READ_NAMES:
                    reads_env = True
        elif isinstance(node, ast.Attribute):
            if node.attr in ("unlink", "rmdir", "remove", "rmtree"):
                has_delete = True
            if node.attr.startswith("__") or node.attr in ("chdir", "fchdir"):
                allow_downgrade = False
            if node.attr in _PY_ENV_READ_NAMES:
                reads_env = True
        elif isinstance(node, ast.Name):
            if node.id in _PY_WRITE_BUILTINS or node.id in ("chdir", "fchdir"):
                allow_downgrade = False
            if node.id in _PY_ENV_READ_NAMES:
                reads_env = True

    # Remove any alias that was shadowed/rebound or imported twice under the same name.
    ambiguous = shadowed | {k for k, cnt in imported_bindings.items() if cnt > 1}
    sys_aliases -= ambiguous
    os_aliases -= ambiguous
    os_path_aliases -= ambiguous
    io_aliases -= ambiguous
    pathlib_aliases -= ambiguous
    path_cls_aliases -= ambiguous
    listdir_aliases -= ambiguous
    os_path_ro_aliases -= ambiguous
    open_unshadowed = "open" not in ambiguous

    def _is_sys_path_expr(expr: ast.AST) -> bool:
        return (
            isinstance(expr, ast.Attribute)
            and expr.attr == "path"
            and isinstance(expr.value, ast.Name)
            and expr.value.id in sys_aliases
        )

    def _is_path_ctor_func(fn: ast.AST) -> bool:
        if isinstance(fn, ast.Name) and fn.id in path_cls_aliases:
            return True
        if isinstance(fn, ast.Attribute) and fn.attr == "Path" and isinstance(fn.value, ast.Name) and fn.value.id in pathlib_aliases:
            return True
        return False

    def _is_os_listdir_func(fn: ast.AST) -> bool:
        if isinstance(fn, ast.Name) and fn.id in listdir_aliases:
            return True
        if isinstance(fn, ast.Attribute) and fn.attr == "listdir" and isinstance(fn.value, ast.Name) and fn.value.id in os_aliases:
            return True
        return False

    def _is_os_path_ro_func(fn: ast.AST) -> bool:
        if isinstance(fn, ast.Name) and fn.id in os_path_ro_aliases:
            return True
        if isinstance(fn, ast.Attribute) and fn.attr in _PY_OS_PATH_READONLY_FUNCS:
            val = fn.value
            if isinstance(val, ast.Name) and val.id in os_path_aliases:
                return True
            if (
                isinstance(val, ast.Attribute)
                and val.attr == "path"
                and isinstance(val.value, ast.Name)
                and val.value.id in os_aliases
            ):
                return True
        return False

    # Verify every occurrence of `sys.path` in the AST is strictly import-only (`.insert`/`.append`
    # or right-hand membership check `x [not] in sys.path`), NEVER subscripted/iterated/aliased.
    sys_path_is_import_only = allow_downgrade
    if sys_path_is_import_only:
        for node in ast.walk(tree):
            if not _is_sys_path_expr(node):
                continue
            p = parent_of.get(node)
            if isinstance(p, ast.Attribute) and p.value is node and p.attr in ("insert", "append"):
                gp = parent_of.get(p)
                if isinstance(gp, ast.Call) and gp.func is p and not gp.keywords:
                    if p.attr == "append" and len(gp.args) == 1:
                        continue
                    if p.attr == "insert" and len(gp.args) == 2 and _is_int_constant(gp.args[0]):
                        continue
            if (
                isinstance(p, ast.Compare)
                and len(p.ops) == 1
                and isinstance(p.ops[0], (ast.In, ast.NotIn))
                and len(p.comparators) == 1
                and p.comparators[0] is node
            ):
                continue
            sys_path_is_import_only = False
            break

    def _literal_is_readonly_position(lit: ast.Constant) -> bool:
        if not allow_downgrade:
            return False
        parent = parent_of.get(lit)
        if parent is None:
            return False

        # Position 1: `sys.path.insert(<int>, lit)` / `sys.path.append(lit)` / `lit [not] in sys.path`
        if sys_path_is_import_only:
            if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Attribute) and _is_sys_path_expr(parent.func.value):
                if parent.func.attr == "insert" and len(parent.args) == 2 and parent.args[1] is lit and _is_int_constant(parent.args[0]) and not parent.keywords:
                    return True
                if parent.func.attr == "append" and len(parent.args) == 1 and parent.args[0] is lit and not parent.keywords:
                    return True
            if (
                isinstance(parent, ast.Compare)
                and parent.left is lit
                and len(parent.ops) == 1
                and isinstance(parent.ops[0], (ast.In, ast.NotIn))
                and len(parent.comparators) == 1
                and _is_sys_path_expr(parent.comparators[0])
            ):
                return True

        # Position 2: `Path(lit).<ro_method>(...)` or `Path(lit).open('r'...)`
        if (
            isinstance(parent, ast.Call)
            and _is_path_ctor_func(parent.func)
            and len(parent.args) == 1
            and parent.args[0] is lit
            and not parent.keywords
        ):
            gp = parent_of.get(parent)
            if isinstance(gp, ast.Attribute) and gp.value is parent:
                ggp = parent_of.get(gp)
                if isinstance(ggp, ast.Call) and ggp.func is gp:
                    if gp.attr in _PY_PATH_READONLY_METHODS:
                        return True
                    if gp.attr == "open" and _open_call_is_readonly(ggp, mode_pos=0):
                        return _is_safe_ro_handle_usage(ggp, parent_of, tree, ambiguous)

        # Position 3: Read-only `open(lit, ...)` or `io.open(lit, ...)`
        if isinstance(parent, ast.Call):
            is_builtin_open = isinstance(parent.func, ast.Name) and parent.func.id == "open" and open_unshadowed
            is_io_open = (
                isinstance(parent.func, ast.Attribute)
                and parent.func.attr == "open"
                and isinstance(parent.func.value, ast.Name)
                and parent.func.value.id in io_aliases
            )
            if (is_builtin_open or is_io_open) and len(parent.args) >= 1 and parent.args[0] is lit:
                if _open_call_is_readonly(parent, mode_pos=1):
                    return _is_safe_ro_handle_usage(parent, parent_of, tree, ambiguous)
        elif isinstance(parent, ast.keyword) and parent.arg == "file" and parent.value is lit:
            call = parent_of.get(parent)
            if isinstance(call, ast.Call):
                is_builtin_open = isinstance(call.func, ast.Name) and call.func.id == "open" and open_unshadowed
                is_io_open = (
                    isinstance(call.func, ast.Attribute)
                    and call.func.attr == "open"
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id in io_aliases
                )
                if (is_builtin_open or is_io_open) and _open_call_is_readonly(call, mode_pos=1):
                    return _is_safe_ro_handle_usage(call, parent_of, tree, ambiguous)

        # Position 4: `os.listdir(lit)` or `os.path.(exists|isfile|isdir|islink|getsize|getmtime)(lit)`
        if (
            isinstance(parent, ast.Call)
            and (_is_os_listdir_func(parent.func) or _is_os_path_ro_func(parent.func))
            and len(parent.args) == 1
            and parent.args[0] is lit
            and not parent.keywords
        ):
            return True

        return False

    mutating_paths: list[str] = []
    readonly_paths: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value.strip()
            if not _looks_like_abs_path(val):
                continue
            if _literal_is_readonly_position(node):
                if val not in readonly_paths:
                    readonly_paths.append(val)
            else:
                if val not in mutating_paths:
                    mutating_paths.append(val)

    return _PythonSnippetAnalysis(
        is_readonly=False,
        ast_verified=True,
        mutating_paths=mutating_paths,
        readonly_paths=readonly_paths,
        has_delete=has_delete,
        reads_env=reads_env or (not allow_downgrade),
        sys_path_is_import_only=sys_path_is_import_only,
    )


def _python_snippet_literal_paths(code: str) -> tuple[bool, list[str], bool]:
    """Inspect a `python -c` snippet via AST: returns `(is_readonly, mutating_abs_paths, has_delete)`."""
    res = _inspect_python_snippet_paths(code)
    return res.is_readonly, res.mutating_paths, res.has_delete


def _classify_segment_effect(seg: str) -> str:
    from harness.sdk import approval as _approval_mod

    if _approval_mod._SHELL_PUBLISH_RE.search(seg):
        return "publish"
    if _approval_mod._SHELL_SEND_RE.search(seg):
        return "send"
    if _approval_mod._SHELL_DELETE_RE.search(seg):
        return "delete"
    if is_readonly_shell_command(seg):
        return "read"
    return "change"


def _analyze_shell_segments(
    table: SpaceTable,
    segments: list[str],
    vars_map: dict[str, str],
    cwd_state: list[str],
    cwd_stack: list[str],
    targets: list[ActionTarget],
) -> None:
    for seg in segments:
        seg = seg.strip()
        if not seg or seg.startswith("#"):
            continue
        cur_cwd = cwd_state[0]

        # 1. Handle variable assignments (`$env:VAR = ...`, `$x = ...`, or `VAR=...`).
        m_ps_env = _PS_ENV_ASSIGN_RE.match(seg)
        if m_ps_env:
            var_name, rhs = m_ps_env.group(1).lower(), m_ps_env.group(2).strip()
            subcmds = _extract_paren_subcommands(rhs)
            if subcmds:
                for sub in subcmds:
                    _analyze_shell_segments(table, _split_shell_segments(sub), vars_map, cwd_state, cwd_stack, targets)
            else:
                vars_map[f"env:{var_name}"] = _eval_shell_value(rhs, vars_map)
            continue
        m_ps = _PS_ASSIGN_RE.match(seg)
        if m_ps:
            var_name, rhs = m_ps.group(1).lower(), m_ps.group(2).strip()
            subcmds = _extract_paren_subcommands(rhs)
            if subcmds:
                # RHS invokes subcommand(s) like `$raw = (& $chrome ... 2>$null) -join ...`.
                for sub in subcmds:
                    _analyze_shell_segments(table, _split_shell_segments(sub), vars_map, cwd_state, cwd_stack, targets)
            else:
                vars_map[var_name] = _eval_shell_value(rhs, vars_map)
            continue
        m_posix = _POSIX_ASSIGN_RE.match(seg)
        if m_posix:
            var_name, rhs = m_posix.group(1).lower(), m_posix.group(2).strip()
            subcmds = _extract_paren_subcommands(rhs)
            if subcmds:
                for sub in subcmds:
                    _analyze_shell_segments(table, _split_shell_segments(sub), vars_map, cwd_state, cwd_stack, targets)
            else:
                vars_map[var_name] = _eval_shell_value(rhs, vars_map)
            continue

        # 2. Extract non-null output redirections before parsing command tokens.
        redir_targets, clean_seg = _extract_redirections(seg, vars_map)
        for rt in redir_targets:
            targets.append(ActionTarget(space=table.resolve_path(rt, base_dir=cur_cwd), effect="change", path=rt, is_cleanup=False))

        if not clean_seg:
            continue
        parts = _split_shell_tokens(clean_seg)
        if not parts:
            continue

        # Strip invocation wrappers (`&`, `call`, `env K=V`, `nohup`, ...). Position 0 is the
        # command executable and is NEVER itself a write/delete target.
        seg_env: dict[str, str] = {}
        idx = 0
        while idx < len(parts):
            tok_low = parts[idx].strip("\"'").lower()
            if tok_low in _CMD_PREFIX_WRAPPERS:
                idx += 1
                continue
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", parts[idx]):
                env_k, env_v = parts[idx].split("=", 1)
                seg_env[env_k.lower()] = _eval_shell_value(env_v, vars_map)
                idx += 1
                continue
            break
        if idx >= len(parts):
            continue

        head_expanded = _eval_shell_value(parts[idx], vars_map)
        head_low = os.path.basename(head_expanded).lower()
        args = parts[idx + 1:]

        # 3. Directory navigation updates working directory state for subsequent segments.
        if head_low in _NAV_PUSH_HEADS:
            dest = ""
            j = 0
            while j < len(args):
                al = args[j].lower()
                if al in ("-path", "-literalpath") and j + 1 < len(args):
                    dest = _eval_shell_value(args[j + 1], vars_map)
                    break
                if al in ("/d", "-l", "-p") or al.startswith("-"):
                    j += 1
                    continue
                dest = _eval_shell_value(args[j], vars_map)
                break
            if dest:
                if head_low in ("pushd", "push-location"):
                    cwd_stack.append(cur_cwd)
                expanded = os.path.expanduser(dest)
                if not os.path.isabs(expanded) and cur_cwd:
                    expanded = os.path.join(cur_cwd, expanded)
                cwd_state[0] = _norm_dir(expanded)
            continue
        if head_low in _NAV_POP_HEADS:
            if cwd_stack:
                cwd_state[0] = cwd_stack.pop()
            continue

        # 4. Purely read-only commands (with no write redirections) emit read targets only.
        if not redir_targets and is_readonly_shell_command(clean_seg):
            saw_path = False
            for a in _split_shell_tokens(clean_seg)[1:]:
                tok = a.strip("(){}[],")
                if not tok or tok.startswith("-"):
                    continue
                val = _eval_shell_value(tok, vars_map)
                if _looks_like_abs_path(val):
                    saw_path = True
                    targets.append(ActionTarget(space=table.resolve_path(val, base_dir=cur_cwd), effect="read", path=val))
            if not saw_path:
                targets.append(ActionTarget(space=table.resolve_path(cur_cwd) if cur_cwd else table.default_space, effect="read"))
            continue

        # 5. Explicit delete commands (`rm`, `Remove-Item`, `del`, `rmdir`, `unlink`, ...).
        if head_low in _DELETE_CMD_HEADS:
            del_paths: list[str] = []
            j = 0
            while j < len(args):
                a = args[j]
                al = a.lower()
                if al in _DELETE_PATH_FLAGS and j + 1 < len(args):
                    val = _eval_shell_value(args[j + 1], vars_map)
                    if val:
                        del_paths.append(val)
                    j += 2
                    continue
                if al in _DELETE_VALUE_FLAGS and j + 1 < len(args):
                    j += 2
                    continue
                if a.startswith("-") or (head_low in ("del", "rd", "rmdir", "erase") and a.startswith("/")):
                    j += 1
                    continue
                val = _eval_shell_value(a, vars_map)
                if val:
                    del_paths.append(val)
                j += 1
            if del_paths:
                for dp in del_paths:
                    targets.append(ActionTarget(space=table.resolve_path(dp, base_dir=cur_cwd), effect="delete", path=dp, is_cleanup=True))
            else:
                targets.append(ActionTarget(space=table.resolve_path(cur_cwd) if cur_cwd else table.default_space, effect="delete", is_cleanup=True))
            continue

        # 6. Explicit file-mutation commands (`cp`, `mv`, `mkdir`, `touch`, `New-Item`, `Set-Content`, ...).
        if head_low in _MUTATE_COPY_HEADS or head_low in _MUTATE_MOVE_HEADS or head_low in _MUTATE_CREATE_HEADS:
            pos_args: list[str] = []
            named_targets: list[str] = []
            j = 0
            while j < len(args):
                a = args[j]
                al = a.lower()
                if al in ("-path", "-literalpath", "-destination", "-filepath", "-newname") and j + 1 < len(args):
                    val = _eval_shell_value(args[j + 1], vars_map)
                    if val:
                        named_targets.append(val)
                    j += 2
                    continue
                if al in ("-value", "-encoding", "-itemtype", "-type", "-erroraction", "-ea") and j + 1 < len(args):
                    j += 2
                    continue
                if a.startswith("-"):
                    j += 1
                    continue
                val = _eval_shell_value(a, vars_map)
                if val:
                    pos_args.append(val)
                j += 1
            mut_paths: list[str] = list(named_targets)
            if head_low in _MUTATE_COPY_HEADS and pos_args:
                mut_paths.append(pos_args[-1])
            elif head_low in _MUTATE_MOVE_HEADS and pos_args:
                mut_paths.extend(pos_args)
            elif pos_args:
                mut_paths.extend(pos_args)
            if mut_paths:
                for mp in mut_paths:
                    targets.append(ActionTarget(space=table.resolve_path(mp, base_dir=cur_cwd), effect="change", path=mp, is_cleanup=False))
            else:
                targets.append(ActionTarget(space=table.resolve_path(cur_cwd) if cur_cwd else table.default_space, effect="change", is_cleanup=False))
            continue

        # 7. Git commands: honor `-C <dir>`, subcommand effect, and `worktree` target paths.
        if head_low in ("git", "git.exe"):
            git_cwd = cur_cwd
            sub = ""
            sub_args: list[str] = []
            j = 0
            while j < len(args):
                a = args[j]
                if a == "-C" and j + 1 < len(args):
                    d = _eval_shell_value(args[j + 1], vars_map)
                    if d:
                        exp = os.path.expanduser(d)
                        if not os.path.isabs(exp) and cur_cwd:
                            exp = os.path.join(cur_cwd, exp)
                        git_cwd = _norm_dir(exp)
                    j += 2
                    continue
                if a in ("-c", "--git-dir", "--work-tree", "--namespace") and j + 1 < len(args):
                    j += 2
                    continue
                if a.startswith("-"):
                    j += 1
                    continue
                sub = a.lower()
                sub_args = args[j + 1:]
                break
            git_space = table.resolve_path(git_cwd) if git_cwd else table.default_space
            if _is_readonly_git_command(parts[idx:]):
                targets.append(ActionTarget(space=git_space, effect="read", path=git_cwd))
            else:
                linked_owner = _resolve_linked_git_worktree_owner(git_cwd, table)
                if linked_owner is not None:
                    git_space = linked_owner
                if sub == "push":
                    targets.append(ActionTarget(space=git_space, effect="send", path=git_cwd))
                elif (
                    (sub == "clean" and any(x.startswith("-") and "f" in x for x in sub_args))
                    or (sub == "reset" and "--hard" in sub_args)
                    or (sub == "branch" and "-D" in sub_args)
                ):
                    targets.append(ActionTarget(space=git_space, effect="delete", path=git_cwd, is_cleanup=(sub == "clean")))
                elif sub == "worktree" and sub_args:
                    wt_op = sub_args[0].lower()
                    if wt_op == "list":
                        targets.append(ActionTarget(space=git_space, effect="read", path=git_cwd))
                    else:
                        targets.append(ActionTarget(space=git_space, effect="change", path=git_cwd))
                        wt_pos = [_eval_shell_value(x, vars_map) for x in sub_args[1:] if not x.startswith("-")]
                        if wt_op == "add" and wt_pos:
                            targets.append(ActionTarget(space=table.resolve_path(wt_pos[0], base_dir=git_cwd), effect="change", path=wt_pos[0]))
                        elif wt_op == "remove" and wt_pos:
                            targets.append(ActionTarget(space=table.resolve_path(wt_pos[0], base_dir=git_cwd), effect="delete", path=wt_pos[0], is_cleanup=True))
                else:
                    targets.append(ActionTarget(space=git_space, effect="change", path=git_cwd))
            continue

        # 8. General / opaque commands (`python`, `node`, `chrome.exe`, `gh`, `npm`, `curl`, ...).
        #    Position 0 (the executable) is NEVER treated as a write target; only arguments are inspected.
        seg_effect = _classify_segment_effect(clean_seg)
        explicit_targets: list[ActionTarget] = []

        # 8a. Python inline `-c` AST inspection (detects read-only vs external path writes/deletes).
        py_code_idx: int | None = None
        py_analysis: _PythonSnippetAnalysis | None = None
        if head_low in ("python", "python3", "python.exe", "py", "py.exe"):
            for j, a in enumerate(args):
                if a == "-c" and j + 1 < len(args):
                    py_code_idx = j + 1
                    raw_code = args[py_code_idx]
                    if _has_active_shell_expansion(clean_seg):
                        py_analysis = _PythonSnippetAnalysis(
                            is_readonly=False,
                            ast_verified=False,
                            mutating_paths=[],
                            readonly_paths=[],
                            has_delete=False,
                            reads_env=True,
                            sys_path_is_import_only=False,
                        )
                    else:
                        py_analysis = _inspect_python_snippet_paths(_expand_vars_inline(raw_code, vars_map))
                    if py_analysis.is_readonly:
                        seg_effect = "read"
                    else:
                        eff = "delete" if py_analysis.has_delete else seg_effect
                        for rp in py_analysis.readonly_paths:
                            targets.append(
                                ActionTarget(space=table.resolve_path(rp, base_dir=cur_cwd), effect="read", path=rp)
                            )
                        for mp in py_analysis.mutating_paths:
                            explicit_targets.append(
                                ActionTarget(
                                    space=table.resolve_path(mp, base_dir=cur_cwd),
                                    effect=eff,
                                    path=mp,
                                    is_cleanup=py_analysis.has_delete,
                                )
                            )
                        if py_analysis.has_delete:
                            seg_effect = "delete"
                    break

            pypath_raw = seg_env.get("pythonpath") or vars_map.get("env:pythonpath") or vars_map.get("pythonpath") or ""
            if pypath_raw and seg_effect != "read":
                import_only_pypath = bool(
                    py_analysis is not None
                    and py_analysis.ast_verified
                    and not py_analysis.reads_env
                    and py_analysis.sys_path_is_import_only
                )
                for pp in _split_pythonpath_entries(pypath_raw):
                    if not _looks_like_abs_path(pp):
                        continue
                    if import_only_pypath:
                        targets.append(
                            ActionTarget(space=table.resolve_path(pp, base_dir=cur_cwd), effect="read", path=pp)
                        )
                    else:
                        explicit_targets.append(
                            ActionTarget(space=table.resolve_path(pp, base_dir=cur_cwd), effect=seg_effect, path=pp)
                        )

        # 8b. Explicit write/output/profile flags in arguments (e.g. `--user-data-dir="$ud"`, `-o out.bin`).
        j = 0
        while j < len(args):
            a = args[j]
            if "=" in a and a.startswith("-"):
                flag, raw_val = a.split("=", 1)
                if flag.lower() in _PATH_VALUE_FLAGS:
                    val = _eval_shell_value(raw_val, vars_map)
                    if val and not _is_null_sink(val) and not _looks_like_url(val):
                        explicit_targets.append(
                            ActionTarget(space=table.resolve_path(val, base_dir=cur_cwd), effect=seg_effect, path=val)
                        )
                j += 1
                continue
            if a.lower() in _PATH_VALUE_FLAGS and j + 1 < len(args):
                val = _eval_shell_value(args[j + 1], vars_map)
                if val and not _is_null_sink(val) and not _looks_like_url(val):
                    explicit_targets.append(
                        ActionTarget(space=table.resolve_path(val, base_dir=cur_cwd), effect=seg_effect, path=val)
                    )
                j += 2
                continue
            j += 1

        # 8c. Axiom 2 foreign-folder scan across non-URL argument text (catches mutating scripts
        #     referencing another registered FolderPlace root directly). When `python -c <code>`
        #     was AST-verified above, `<code>` itself has already been exhaustively classified by
        #     AST into read-only vs mutating paths, so only non-`-c` arguments need raw text scanning.
        if seg_effect != "read" and args:
            skip_py_code = bool(py_code_idx is not None and py_analysis is not None and py_analysis.ast_verified)
            args_text_parts = []
            for idx_a, a in enumerate(args):
                if skip_py_code and idx_a == py_code_idx:
                    continue
                val = _eval_shell_value(a, vars_map)
                if not _looks_like_url(val):
                    args_text_parts.append(val)
            args_norm = re.sub(r"/+", "/", " ".join(args_text_parts).replace("\\", "/")).lower()
            for sp in table.roots:
                if sp.kind != "folder" or sp.own_place or not sp.root:
                    continue
                needle = re.sub(r"/+", "/", sp.root.replace("\\", "/")).lower()
                if needle and needle in args_norm:
                    explicit_targets.append(ActionTarget(space=sp, effect=seg_effect, path=sp.root))

        if explicit_targets:
            if seg_effect in ("send", "publish"):
                cwd_linked = _resolve_linked_git_worktree_owner(cur_cwd, table)
                for et in explicit_targets:
                    if et.space.kind == "workspace" and et.effect in ("send", "publish"):
                        owner = _resolve_linked_git_worktree_owner(et.path, table, base_dir=cur_cwd) or cwd_linked
                        if owner is not None:
                            targets.append(ActionTarget(space=owner, effect=et.effect, path=et.path, is_cleanup=et.is_cleanup))
                            continue
                    targets.append(et)
            else:
                targets.extend(explicit_targets)
        else:
            target_space = table.resolve_path(cur_cwd) if cur_cwd else table.default_space
            if seg_effect in ("send", "publish"):
                linked_owner = _resolve_linked_git_worktree_owner(cur_cwd, table)
                if linked_owner is not None:
                    target_space = linked_owner
            targets.append(
                ActionTarget(
                    space=target_space,
                    effect=seg_effect,
                    path=cur_cwd or None,
                    is_cleanup=(seg_effect == "delete"),
                )
            )


def resolve_action_targets(
    table: SpaceTable,
    request: dict | None,
    presented: dict,
) -> list[ActionTarget]:
    """Single canonical resolver mapping any structured tool or shell request to the exact
    list of `(Space, effect)` targets it touches."""
    from harness.sdk import approval as _approval_mod

    req = request if isinstance(request, dict) else {}
    inp = _approval_mod._extract_input(req)
    presented_effect = str(presented.get("effect") or "change").strip().lower()

    # Global non-filesystem effects (credentials, login) always bind directly to default_space.
    if presented_effect in ("credentials", "login"):
        return [ActionTarget(space=table.default_space, effect=presented_effect)]

    raw_cwd = inp.get("cwd") or inp.get("Cwd") or req.get("cwd")
    base_cwd = _norm_dir(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd.strip() else (table.default_cwd or "")

    cmd = _approval_mod._extract_command(req, inp)
    if cmd:
        unwrapped = _unwrap_shell_wrapper(_approval_mod._strip_shell_prose_payloads(cmd))
        pipelines = _split_shell_segments(unwrapped, include_pipes=False)
        targets: list[ActionTarget] = []
        vars_map: dict[str, str] = {}
        cwd_state = [base_cwd]
        cwd_stack: list[str] = []
        for pipeline in pipelines:
            stages = _split_shell_segments(pipeline, include_pipes=True)
            if len(stages) <= 1:
                _analyze_shell_segments(table, stages, vars_map, cwd_state, cwd_stack, targets)
                continue
            piped_spaces: list[Space] = []
            for stage in stages:
                stage_targets: list[ActionTarget] = []
                _analyze_shell_segments(table, [stage], vars_map, cwd_state, cwd_stack, stage_targets)
                # If a downstream piped stage mutates/deletes without explicit path targets (e.g.
                # `Get-ChildItem <proj> | ForEach-Object { Remove-Item $_.FullName }` or
                # `find <proj> | xargs rm`), propagate that effect onto upstream piped spaces.
                mut_without_explicit = [
                    t for t in stage_targets
                    if t.effect != "read" and (t.path is None or t.path == cwd_state[0])
                ]
                if piped_spaces and mut_without_explicit:
                    eff = max((t.effect for t in mut_without_explicit), key=lambda e: _EFFECT_RANK.get(e, 1))
                    is_clean = any(t.is_cleanup for t in mut_without_explicit)
                    cwd_linked = (
                        _resolve_linked_git_worktree_owner(cwd_state[0], table)
                        if eff in ("send", "publish")
                        else None
                    )
                    for sp in piped_spaces:
                        prop_space = cwd_linked if (cwd_linked is not None and sp.kind == "workspace") else sp
                        stage_targets.append(ActionTarget(space=prop_space, effect=eff, path=prop_space.root, is_cleanup=is_clean))
                for t in stage_targets:
                    if t.space not in piped_spaces and t.space.root:
                        piped_spaces.append(t.space)
                targets.extend(stage_targets)
        if not targets:
            base_space = table.resolve_path(base_cwd) if base_cwd else table.default_space
            if presented_effect in ("send", "publish"):
                linked_owner = _resolve_linked_git_worktree_owner(base_cwd, table)
                if linked_owner is not None:
                    base_space = linked_owner
            targets.append(ActionTarget(space=base_space, effect=presented_effect, is_cleanup=(presented_effect == "delete")))
        # Preserve explicit request-level strictness (`effect` outside coarse read/change,
        # `sensitive`, `destructiveHint`, or shell-level send/publish/pay/irreversible) without
        # letting approval.py's coarse default `"change"` override a verified read-only shell command.
        req_effect = str(req.get("effect") or "").strip().lower()
        explicit_strict = bool(
            (req_effect and req_effect not in ("read", "change"))
            or req.get("sensitive")
            or (isinstance(req.get("annotations"), dict) and req["annotations"].get("destructiveHint") is True)
            or presented_effect in ("send", "publish", "pay", "irreversible")
        )
        max_rank = max(_EFFECT_RANK.get(t.effect, 1) for t in targets)
        if explicit_strict and _EFFECT_RANK.get(presented_effect, 1) > max_rank:
            # Promote the primary mutating target's space (or default_space) to presented_effect.
            anchor_target = next((t for t in targets if t.effect != "read"), targets[0])
            anchor_space = anchor_target.space
            if presented_effect in ("send", "publish") and anchor_space.kind == "workspace":
                linked_owner = _resolve_linked_git_worktree_owner(anchor_target.path or base_cwd, table)
                if linked_owner is not None:
                    anchor_space = linked_owner
            targets.append(ActionTarget(space=anchor_space, effect=presented_effect, is_cleanup=(presented_effect == "delete")))
        return targets

    paths = _approval_mod._extract_paths(req, inp)
    if paths:
        out: list[ActionTarget] = []
        for p in paths:
            if _looks_like_url(p):
                out.append(ActionTarget(space=table.default_space, effect=presented_effect, path=p))
            else:
                out.append(
                    ActionTarget(
                        space=table.resolve_path(p, base_dir=base_cwd or None),
                        effect=presented_effect,
                        path=p,
                        is_cleanup=(presented_effect == "delete"),
                    )
                )
        return out

    base_space = table.resolve_path(base_cwd) if base_cwd else table.default_space
    return [ActionTarget(space=base_space, effect=presented_effect, is_cleanup=(presented_effect == "delete"))]
