"""Session-isolated 0-LLM Behavior Tree pre-tool hooks for external ACP vendors.

Enforces three hard invariants across Claude Code, Codex CLI, Gemini CLI,
Antigravity (`agy`), and Cursor CLI:
1. Pure 0-LLM allow / deny / audit-log ONLY — never rewrites tool inputs
   (`updatedInput`), never injects prompt or context text (`additionalContext`),
   and never modifies vendor binaries or auth flows.
2. Strict session isolation — never reads or modifies `~/.agents`, `~/.claude`,
   `~/.codex`, `~/.gemini`, or `~/.cursor`; never clobbers existing user repo
   configs; keeps `git status --porcelain` clean (including git worktrees via
   `$GIT_COMMON_DIR/info/exclude`).
3. Fail-open with non-silent audit telemetry — timeouts, unreachable host servers,
   bad payloads, or guard exceptions ALWAYS allow rather than deadlocking the
   session (overriding Antigravity's default fail-closed and setting Cursor's
   `failClosed: false`), while emitting `bt_hook.fail_open` or appending to the
   per-session fallback JSONL log.

Standard library only. CLI entrypoint:
    python -m harness_external_agents.bt_hook --vendor <claude|codex|gemini|agy|cursor>
"""

from __future__ import annotations

import atexit
from contextlib import contextmanager
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request
import weakref

_log = logging.getLogger(__name__)

MAX_HOOK_REQUEST_BYTES = 256 * 1024
DEFAULT_INNER_TIMEOUT_SECONDS = 2.0
DEFAULT_OUTER_TIMEOUT_SECONDS = 5
SUPPORTED_VENDORS = frozenset({"claude", "codex", "gemini", "agy", "cursor"})
HARNESS_BT_HOOK_ID_KEY = "_harness_bt_hook_id"
AGY_HOOK_KEY_PREFIX = "harness-bt-hook-"
_HOME_VENDOR_DIRS = frozenset({".agents", ".claude", ".codex", ".gemini", ".cursor"})

_HOST_BRIDGE_TOOL_RE = re.compile(
    r"^(?:default_api:)?(?:mcp[_.:/]+)?harness[-_]host(?:_[0-9a-f]{4,16})?[_.:/]+",
    re.I,
)
_HOST_BRIDGE_SERVER_ID_RE = re.compile(r"^harness[-_]host(?:_[0-9a-f]{4,16})?$", re.I)
_HOST_CONTROL_TOOLS = frozenset({"end_turn_silent"})

_PROCESS_LOCK_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.RLock] = {}


def detect_hook_vendor(agent: str | None, argv: list[str] | tuple[str, ...] | None = None) -> str | None:
    """Map an ACP adapter identifier / argv to a canonical Tier 2B hook vendor."""
    agent_low = str(agent or "").strip().lower()
    head = [str(part or "").strip().lower() for part in (argv or ())[:3]]
    stems = [Path(part).stem.lower() for part in head if part]
    names = [Path(part).name.lower() for part in head if part]

    if "claude" in agent_low or any("claude" in p for p in names):
        return "claude"
    if "codex" in agent_low or any("codex" in p for p in names):
        return "codex"
    if "agy" in agent_low or "antigravity" in agent_low or any(s == "agy" for s in stems):
        return "agy"
    if "gemini" in agent_low or any("gemini" in p for p in names):
        return "gemini"
    if "cursor" in agent_low or any("cursor" in p for p in names):
        return "cursor"
    return None


def is_harness_host_tool(tool_name: str | None, tool_input: Any = None) -> bool:
    """True when `tool_name` targets Harness's own `harness-host` MCP bridge
    (already guarded by Tier 1 host BT guardrails and exempt from Tier 2B hooks)."""
    clean = str(tool_name or "").strip()
    if not clean:
        return False
    low = clean.lower()
    if low in _HOST_CONTROL_TOOLS or (
        low.startswith("default_api:") and low.split(":", 1)[1] in _HOST_CONTROL_TOOLS
    ):
        return True
    if _HOST_BRIDGE_TOOL_RE.match(clean):
        return True
    if isinstance(tool_input, dict):
        srv = str(
            tool_input.get("serverName")
            or tool_input.get("ServerName")
            or tool_input.get("server")
            or ""
        ).strip().lower()
        if srv:
            return bool(_HOST_BRIDGE_SERVER_ID_RE.fullmatch(srv))
    return False


def extract_hook_call(payload: Any, *, vendor: str = "") -> tuple[str, dict[str, Any], str]:
    """Normalize tool name, input dict, and cwd across Claude, Codex, Gemini, AGY, and Cursor."""
    if not isinstance(payload, dict):
        return "", {}, ""
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else None
    raw_tool = (
        payload.get("tool_name")
        or payload.get("toolName")
        or payload.get("ToolName")
        or payload.get("tool")
        or payload.get("name")
        or (
            (
                tool_call.get("name")
                or tool_call.get("toolName")
                or tool_call.get("ToolName")
                or tool_call.get("tool_name")
            )
            if tool_call is not None
            else ""
        )
        or ""
    )
    tool_name = str(raw_tool).strip()

    raw_input: Any = None
    for key in ("tool_input", "toolInput", "input", "args", "arguments", "Arguments", "parameters"):
        if key in payload:
            raw_input = payload.get(key)
            break
    if raw_input is None and tool_call is not None:
        for key in ("args", "input", "tool_input", "toolInput", "arguments", "Arguments", "parameters"):
            if key in tool_call:
                raw_input = tool_call.get(key)
                break
    if isinstance(raw_input, dict):
        tool_input: dict[str, Any] = dict(raw_input)
    elif raw_input is not None:
        tool_input = {"raw": raw_input}
    else:
        tool_input = {}

    # Cursor `beforeShellExecution` sends top-level `command` without `tool_name`.
    if "command" in payload and "command" not in tool_input and payload.get("command") is not None:
        tool_input["command"] = payload["command"]
    if not tool_name and "command" in tool_input:
        tool_name = "shell"

    cwd = str(payload.get("cwd") or "").strip()
    if not cwd:
        roots = payload.get("workspace_roots") or payload.get("workspacePaths")
        if isinstance(roots, list) and roots:
            cwd = str(roots[0] or "").strip()

    return tool_name, tool_input, cwd


def _atomic_write_bytes(path: Path, data: bytes, *, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_bytes(data)
        if private:
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_write_text(path: Path, text: str, *, private: bool = False) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"), private=private)


def _process_lock_for(key: str) -> threading.RLock:
    with _PROCESS_LOCK_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


@contextmanager
def _workspace_config_lock(cwd: Path):
    """Serialize read-modify-write on workspace-local hook files without creating any file in `cwd`."""
    resolved = str(cwd.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8", errors="replace")).hexdigest()[:16]
    lock_path = Path(tempfile.gettempdir()) / f"harness-bt-hook-{digest}.lock"
    plock = _process_lock_for(digest)
    with plock:
        try:
            from harness.sdk import file_lock

            with file_lock(lock_path):
                yield
        except Exception:
            yield


def _candidate_home_dirs(env: dict[str, str] | None = None) -> list[Path]:
    homes: list[Path] = []
    seen: set[str] = set()
    sources: list[Any] = [Path.home()]
    for mapping in (os.environ, env or {}):
        for var in ("HOME", "USERPROFILE"):
            val = mapping.get(var)
            if isinstance(val, str) and val.strip():
                sources.append(Path(val.strip()))
    for candidate in sources:
        try:
            resolved = Path(candidate).expanduser().resolve()
        except OSError:
            continue
        key = str(resolved).lower() if os.name == "nt" else str(resolved)
        if key not in seen:
            seen.add(key)
            homes.append(resolved)
    return homes


def is_user_home_vendor_config(path: Path, *, env: dict[str, str] | None = None) -> bool:
    """True when `path` resolves inside any user-global vendor directory
    (`~/.agents`, `~/.claude`, `~/.codex`, `~/.gemini`, `~/.cursor`)."""
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return True
    for home_dir in _candidate_home_dirs(env):
        for vendor_dir in _HOME_VENDOR_DIRS:
            forbidden = home_dir / vendor_dir
            try:
                if resolved == forbidden or resolved.is_relative_to(forbidden):
                    return True
            except OSError:
                continue
    return False


def resolve_git_common_dir(start_dir: Path) -> tuple[Path, Path] | None:
    """Return `(repo_root, git_common_dir)` when `start_dir` is inside a Git repository
    or Git worktree (following `.git` gitdir + `commondir` so `info/exclude` is exact)."""
    try:
        cur = start_dir.resolve()
    except OSError:
        return None
    for candidate in (cur, *cur.parents):
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            return candidate, dot_git
        if dot_git.is_file():
            try:
                first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            except (OSError, IndexError):
                return None
            if not first_line.lower().startswith("gitdir:"):
                return None
            raw_gitdir = first_line.split(":", 1)[1].strip()
            if not raw_gitdir:
                return None
            gitdir = Path(raw_gitdir)
            if not gitdir.is_absolute():
                gitdir = (candidate / gitdir).resolve()
            else:
                gitdir = gitdir.resolve()
            commondir_file = gitdir / "commondir"
            if commondir_file.is_file():
                try:
                    raw_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    raw_common = ""
                if raw_common:
                    common_path = Path(raw_common)
                    if not common_path.is_absolute():
                        common_path = (gitdir / common_path).resolve()
                    else:
                        common_path = common_path.resolve()
                    return candidate, common_path
            return candidate, gitdir
    return None


def _add_git_exclude(git_common_dir: Path, rel_posix_path: str, hook_id: str) -> bool:
    exclude_path = git_common_dir / "info" / "exclude"
    marker = f"# harness-bt-hook:{hook_id}"
    pattern = "/" + rel_posix_path.lstrip("/")
    try:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
        if marker in existing:
            return True
        prefix = existing
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        updated = f"{prefix}{marker}\n{pattern}\n"
        _atomic_write_text(exclude_path, updated)
        return True
    except OSError:
        return False


def _remove_git_exclude(git_common_dir: Path, hook_id: str) -> None:
    exclude_path = git_common_dir / "info" / "exclude"
    if not exclude_path.is_file():
        return
    marker = f"# harness-bt-hook:{hook_id}"
    try:
        lines = exclude_path.read_text(encoding="utf-8").splitlines(keepends=True)
    except OSError:
        return
    out: list[str] = []
    changed = False
    i = 0
    while i < len(lines):
        if lines[i].strip() == marker:
            changed = True
            i += 2  # drop marker line and its immediately following pattern line
            continue
        out.append(lines[i])
        i += 1
    if changed:
        try:
            _atomic_write_text(exclude_path, "".join(out))
        except OSError:
            pass


def build_hook_command(vendor: str) -> dict[str, Any]:
    """Return command descriptor for invoking `harness_external_agents.bt_hook` for `vendor`."""
    if vendor == "claude" and os.name == "nt":
        escaped = sys.executable.replace("'", "''")
        return {
            "command": f"& '{escaped}' -m harness_external_agents.bt_hook --vendor claude",
            "shell": "powershell",
        }
    argv = [sys.executable, "-m", "harness_external_agents.bt_hook", "--vendor", vendor]
    if os.name == "nt":
        return {"command": subprocess.list2cmdline(argv)}
    return {"command": shlex.join(argv)}


class BTHookServer:
    """Per-session loopback authenticated HTTP server evaluating 0-LLM BT `stop` guardrails.

    Endpoints:
    - `GET /health` -> `200 {"ok": true, "mode": "bt_0llm"}`
    - `POST /check` -> `200 {"allow": true|false, "reason": "..."}` (strictly no input/prompt mutation)
    """

    def __init__(
        self,
        action_guard: Callable[[str, dict[str, Any]], dict | None],
        *,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._action_guard = action_guard
        self._on_event = on_event
        self.token = secrets.token_urlsafe(24)
        self._closed = False
        self._lock = threading.Lock()

        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def _authorized(self) -> bool:
                header = self.headers.get("Authorization", "")
                return hmac.compare_digest(header, f"Bearer {server_ref.token}")

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if not self._authorized():
                    self.send_error(403)
                    return
                if self.path.split("?", 1)[0] == "/health":
                    self._send_json(200, {"ok": True, "mode": "bt_0llm"})
                    return
                self.send_error(404)

            def do_POST(self) -> None:  # noqa: N802
                if not self._authorized():
                    try:
                        raw_len = int(self.headers.get("Content-Length") or "0")
                        if 0 < raw_len <= 4096:
                            self.rfile.read(raw_len)
                    except (OSError, ValueError):
                        pass
                    self._send_json(403, {"error": "forbidden"})
                    return
                if self.path.split("?", 1)[0] not in ("/check", "/"):
                    self.send_error(404)
                    return
                try:
                    raw_len = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"allow": True, "fail_open": True, "reason": "invalid content-length"})
                    return
                if raw_len < 0 or raw_len > MAX_HOOK_REQUEST_BYTES:
                    self._send_json(413, {"allow": True, "fail_open": True, "reason": "request too large"})
                    return
                try:
                    raw_body = self.rfile.read(raw_len)
                    body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                except Exception as exc:
                    server_ref._emit(
                        "bt_hook.fail_open",
                        {"stage": "server_parse", "error": f"{type(exc).__name__}: {exc}"},
                    )
                    self._send_json(
                        200,
                        {"allow": True, "fail_open": True, "reason": f"fail-open parse error: {exc}"},
                    )
                    return

                vendor = str(body.get("vendor") or "").strip() if isinstance(body, dict) else ""
                tool_name, tool_input, cwd = extract_hook_call(body, vendor=vendor)
                if is_harness_host_tool(tool_name, tool_input):
                    self._send_json(200, {"allow": True, "reason": "host bridge tool"})
                    return

                guard_args = dict(tool_input)
                if cwd:
                    guard_args.setdefault("cwd", cwd)
                if vendor:
                    guard_args.setdefault("vendor", vendor)

                try:
                    blocked = server_ref._action_guard(tool_name or "tool", guard_args)
                except Exception as exc:
                    _log.warning("BT hook action_guard error (fail-open): %s", exc)
                    server_ref._emit(
                        "bt_hook.fail_open",
                        {
                            "vendor": vendor,
                            "tool": tool_name,
                            "cwd": cwd,
                            "stage": "server",
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                    )
                    self._send_json(
                        200,
                        {
                            "allow": True,
                            "fail_open": True,
                            "reason": f"fail-open: {type(exc).__name__}: {exc}",
                        },
                    )
                    return

                if isinstance(blocked, dict) and blocked.get("end") == "refused":
                    reason = str(blocked.get("reason") or "blocked by Behavior Tree").strip()
                    node = str(blocked.get("node") or "").strip()
                    server_ref._emit(
                        "bt_hook.refused",
                        {
                            "vendor": vendor,
                            "tool": tool_name,
                            "node": node,
                            "reason": reason,
                            "cwd": cwd,
                        },
                    )
                    self._send_json(200, {"allow": False, "reason": reason})
                    return

                server_ref._emit(
                    "bt_hook.allowed",
                    {
                        "vendor": vendor,
                        "tool": tool_name,
                        "cwd": cwd,
                    },
                )
                self._send_json(200, {"allow": True, "reason": ""})

            def log_message(self, *args: Any) -> None:
                pass

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._http.daemon_threads = True
        self.port = int(self._http.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.health_url = f"{self.base_url}/health"
        self.check_url = f"{self.base_url}/check"
        self._thread = threading.Thread(
            target=self._http.serve_forever,
            name="bt-hook-server",
            daemon=True,
        )
        self._thread.start()

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        cb = self._on_event
        if not callable(cb):
            return
        try:
            cb(kind, payload)
        except Exception:
            pass

    def self_check(self, timeout: float = 1.5) -> dict[str, Any]:
        """Verify live loopback reachability and auth on `GET /health` (bypassing proxies)."""
        req = urllib.request.Request(
            self.health_url,
            method="GET",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=max(0.1, float(timeout))) as resp:
                status = getattr(resp, "status", 200)
                data = json.loads(resp.read(4096).decode("utf-8"))
            if status == 200 and isinstance(data, dict) and data.get("ok") is True and data.get("mode") == "bt_0llm":
                return {"ok": True, "url": self.check_url, "mode": "bt_0llm"}
            return {"ok": False, "url": self.check_url, "error": f"unexpected health payload: {data!r}"}
        except Exception as exc:
            return {"ok": False, "url": self.check_url, "error": f"{type(exc).__name__}: {exc}"}

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._http.shutdown()
        except Exception:
            pass
        try:
            self._http.server_close()
        except Exception:
            pass


class BTHookSessionConfig:
    """Managed per-session lifecycle for Tier 2B 0-LLM pre-tool hooks.

    - Starts a per-session `BTHookServer` and runs a startup `self_check()`.
    - For Claude Code: writes `session_dir/bt-hook-claude-settings.json` (zero repo files)
      and exposes `claude_settings_path` for `_meta.claudeCode.options.settings`.
    - For Codex / Gemini / AGY / Cursor: non-destructively merges uniquely tagged hook
      entries into workspace-local config, hides newly created files via
      `$GIT_COMMON_DIR/info/exclude`, and atomically removes ONLY our entries on teardown.
    - Never touches `~/.agents`, `~/.claude`, `~/.codex`, `~/.gemini`, or `~/.cursor`.
    """

    def __init__(
        self,
        *,
        vendor: str | None,
        cwd: Path,
        session_dir: Path,
        action_guard: Callable[[str, dict[str, Any]], dict | None],
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        base_env: dict[str, str] | None = None,
        self_check_timeout: float = 1.5,
        inner_timeout: float = DEFAULT_INNER_TIMEOUT_SECONDS,
    ) -> None:
        self.vendor = str(vendor or "").strip().lower() or None
        self.cwd = Path(cwd)
        self.session_dir = Path(session_dir)
        self._action_guard = action_guard
        self._on_event = on_event
        self._base_env = dict(base_env) if isinstance(base_env, dict) else None
        self._self_check_timeout = float(self_check_timeout)
        self._inner_timeout = float(inner_timeout)

        self.hook_id = f"bt-{secrets.token_hex(6)}"
        self.server: BTHookServer | None = None
        self.claude_settings_path: str | None = None
        self.fallback_log_path: Path = self.session_dir / "bt-hook-fallback.jsonl"
        self.active: bool = False

        # Workspace-local install tracking for lossless teardown.
        self._workspace_file: Path | None = None
        self._workspace_existed: bool = False
        self._workspace_parent_existed: bool = False
        self._workspace_original_bytes: bytes | None = None
        self._workspace_original_data: dict[str, Any] | None = None
        self._workspace_added_version: bool = False
        self._git_common_dir: Path | None = None
        self._git_exclude_added: bool = False
        self._closed: bool = False
        self._atexit_cb: Callable[[], None] | None = None

    def _package_pythonpath_dir(self) -> str:
        return str(Path(__file__).resolve().parents[1])

    def env_vars(self, existing_env: dict[str, str] | None = None) -> dict[str, str]:
        """Return hook environment variables to inject into the ACP peer process."""
        if self.server is None:
            return {}
        pkg_dir = self._package_pythonpath_dir()
        existing_pp = ""
        if isinstance(existing_env, dict) and existing_env.get("PYTHONPATH"):
            existing_pp = str(existing_env["PYTHONPATH"])
        elif os.environ.get("PYTHONPATH"):
            existing_pp = str(os.environ["PYTHONPATH"])
        parts = [p for p in existing_pp.split(os.pathsep) if p] if existing_pp else []
        if pkg_dir not in parts:
            parts.insert(0, pkg_dir)
        return {
            "HARNESS_BT_HOOK_URL": self.server.check_url,
            "HARNESS_BT_HOOK_TOKEN": self.server.token,
            "HARNESS_BT_HOOK_TIMEOUT": str(self._inner_timeout),
            "HARNESS_BT_HOOK_FALLBACK_LOG": str(self.fallback_log_path),
            "PYTHONPATH": os.pathsep.join(parts),
        }

    def start(self) -> dict[str, Any]:
        """Start loopback server, run health self-check, and install session-isolated hook config."""
        if not self.vendor or self.vendor not in SUPPORTED_VENDORS:
            return {
                "status": "skipped",
                "vendor": self.vendor or "",
                "self_check_ok": False,
                "mode": "fail_open",
                "reason": "unsupported vendor for Tier 2B pre-tool hooks",
            }
        try:
            self.server = BTHookServer(self._action_guard, on_event=self._on_event)
        except Exception as exc:
            return {
                "status": "failed",
                "vendor": self.vendor,
                "self_check_ok": False,
                "mode": "fail_open",
                "reason": f"hook server start failed: {type(exc).__name__}: {exc}",
            }

        check = self.server.self_check(timeout=self._self_check_timeout)
        if not check.get("ok"):
            self.close()
            return {
                "status": "failed",
                "vendor": self.vendor,
                "self_check_ok": False,
                "mode": "fail_open",
                "reason": f"startup self-check failed: {check.get('error') or 'unknown'}",
            }

        if self.vendor == "claude":
            ok, err = self._install_claude_settings()
            if not ok:
                self.close()
                return {
                    "status": "skipped",
                    "vendor": self.vendor,
                    "self_check_ok": True,
                    "mode": "fail_open",
                    "reason": err,
                }
            self.active = True
            self._register_atexit()
            return {
                "status": "active",
                "vendor": self.vendor,
                "self_check_ok": True,
                "mode": "fail_open",
                "hook_id": self.hook_id,
                "config_scope": "session_meta",
            }

        ok, err = self._install_workspace_config()
        if not ok:
            self.close()
            return {
                "status": "skipped",
                "vendor": self.vendor,
                "self_check_ok": True,
                "mode": "fail_open",
                "reason": err,
            }

        self.active = True
        self._register_atexit()
        return {
            "status": "active",
            "vendor": self.vendor,
            "self_check_ok": True,
            "mode": "fail_open",
            "hook_id": self.hook_id,
            "config_scope": "workspace_local",
        }

    def _register_atexit(self) -> None:
        if self._atexit_cb is not None:
            return
        ref = weakref.ref(self)

        def _cleanup() -> None:
            inst = ref()
            if inst is not None:
                try:
                    inst.close()
                except Exception:
                    pass

        self._atexit_cb = _cleanup
        atexit.register(_cleanup)

    def _install_claude_settings(self) -> tuple[bool, str]:
        cmd = build_hook_command("claude")
        payload = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {
                                "type": "command",
                                **cmd,
                                "timeout": DEFAULT_OUTER_TIMEOUT_SECONDS,
                            }
                        ],
                    }
                ]
            }
        }
        settings_path = self.session_dir / "bt-hook-claude-settings.json"
        try:
            _atomic_write_text(settings_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n", private=True)
            self.claude_settings_path = str(settings_path.resolve())
            return True, ""
        except OSError as exc:
            return False, f"could not write Claude session settings: {exc}"

    def _workspace_target_relpath(self) -> Path:
        if self.vendor == "codex":
            return Path(".codex") / "hooks.json"
        if self.vendor == "gemini":
            return Path(".gemini") / "settings.json"
        if self.vendor == "agy":
            return Path(".agents") / "hooks.json"
        if self.vendor == "cursor":
            return Path(".cursor") / "hooks.json"
        raise ValueError(f"no workspace config path for vendor {self.vendor!r}")

    def _agy_hook_key(self) -> str:
        return f"{AGY_HOOK_KEY_PREFIX}{self.hook_id}"

    def _build_agy_named_hook(self) -> dict[str, Any]:
        cmd = build_hook_command("agy")
        return {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            **cmd,
                            "timeout": DEFAULT_OUTER_TIMEOUT_SECONDS,
                        }
                    ],
                }
            ]
        }

    def _build_workspace_entries(self) -> dict[str, dict[str, Any]]:
        assert self.vendor is not None
        cmd = build_hook_command(self.vendor)
        if self.vendor == "codex":
            return {
                "PreToolUse": {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            **cmd,
                            "timeout": DEFAULT_OUTER_TIMEOUT_SECONDS,
                        }
                    ],
                    HARNESS_BT_HOOK_ID_KEY: self.hook_id,
                }
            }
        if self.vendor == "gemini":
            return {
                "BeforeTool": {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            **cmd,
                            "timeout": DEFAULT_OUTER_TIMEOUT_SECONDS * 1000,
                        }
                    ],
                    HARNESS_BT_HOOK_ID_KEY: self.hook_id,
                }
            }
        if self.vendor == "cursor":
            entry = {
                **cmd,
                "timeout": DEFAULT_OUTER_TIMEOUT_SECONDS,
                "failClosed": False,
                HARNESS_BT_HOOK_ID_KEY: self.hook_id,
            }
            return {
                "preToolUse": dict(entry),
                "beforeShellExecution": dict(entry),
            }
        return {}

    def _install_workspace_config(self) -> tuple[bool, str]:
        rel = self._workspace_target_relpath()
        target = self.cwd / rel
        if is_user_home_vendor_config(target, env=self._base_env):
            return False, "refused to modify user home vendor config directory"

        try:
            with _workspace_config_lock(self.cwd):
                existed = target.exists()
                parent_existed = target.parent.exists()
                original_bytes: bytes | None = None
                data: dict[str, Any] = {}
                if existed:
                    original_bytes = target.read_bytes()
                    try:
                        parsed = json.loads(original_bytes.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        return False, f"existing {rel.as_posix()} is not valid JSON ({exc}); skipped"
                    if not isinstance(parsed, dict):
                        return False, f"existing {rel.as_posix()} root is not a JSON object; skipped"
                    data = json.loads(json.dumps(parsed))  # deep copy
                    self._workspace_original_data = parsed

                if self.vendor == "agy":
                    data[self._agy_hook_key()] = self._build_agy_named_hook()
                else:
                    if self.vendor == "cursor" and "version" not in data:
                        data["version"] = 1
                        self._workspace_added_version = True

                    raw_hooks = data.get("hooks")
                    if raw_hooks is None:
                        hooks_obj: dict[str, Any] = {}
                    elif isinstance(raw_hooks, dict):
                        hooks_obj = dict(raw_hooks)
                    else:
                        return False, f"existing {rel.as_posix()} has non-object hooks field; skipped"

                    for event_name, entry in self._build_workspace_entries().items():
                        existing_list = hooks_obj.get(event_name)
                        if existing_list is None:
                            items: list[Any] = []
                        elif isinstance(existing_list, list):
                            items = [
                                item
                                for item in existing_list
                                if not (isinstance(item, dict) and item.get(HARNESS_BT_HOOK_ID_KEY) == self.hook_id)
                            ]
                        else:
                            return False, f"existing {rel.as_posix()} hooks.{event_name} is not a list; skipped"
                        items.append(entry)
                        hooks_obj[event_name] = items

                    data["hooks"] = hooks_obj
                _atomic_write_text(target, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

                self._workspace_file = target
                self._workspace_existed = existed
                self._workspace_parent_existed = parent_existed
                self._workspace_original_bytes = original_bytes

                if not existed:
                    git_info = resolve_git_common_dir(self.cwd)
                    if git_info is not None:
                        repo_root, git_common_dir = git_info
                        try:
                            rel_to_repo = target.resolve().relative_to(repo_root.resolve()).as_posix()
                        except ValueError:
                            rel_to_repo = ""
                        if rel_to_repo and _add_git_exclude(git_common_dir, rel_to_repo, self.hook_id):
                            self._git_common_dir = git_common_dir
                            self._git_exclude_added = True
                return True, ""
        except OSError as exc:
            return False, f"workspace hook install error: {exc}"

    def _teardown_workspace_config(self) -> None:
        target = self._workspace_file
        self._workspace_file = None
        if target is None:
            return
        try:
            with _workspace_config_lock(self.cwd):
                if target.is_file():
                    try:
                        parsed = json.loads(target.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        parsed = None
                    if isinstance(parsed, dict):
                        if self.vendor == "agy":
                            parsed.pop(self._agy_hook_key(), None)
                        else:
                            hooks_obj = parsed.get("hooks")
                            if isinstance(hooks_obj, dict):
                                cleaned_hooks: dict[str, Any] = {}
                                for event_name, val in hooks_obj.items():
                                    if isinstance(val, list):
                                        remaining = [
                                            item
                                            for item in val
                                            if not (
                                                isinstance(item, dict)
                                                and item.get(HARNESS_BT_HOOK_ID_KEY) == self.hook_id
                                            )
                                        ]
                                        if remaining:
                                            cleaned_hooks[event_name] = remaining
                                    else:
                                        cleaned_hooks[event_name] = val
                                if cleaned_hooks:
                                    parsed["hooks"] = cleaned_hooks
                                else:
                                    parsed.pop("hooks", None)

                            if self._workspace_added_version and set(parsed.keys()) == {"version"}:
                                parsed.pop("version", None)

                        if not self._workspace_existed and not parsed:
                            try:
                                target.unlink(missing_ok=True)
                            except OSError:
                                pass
                            if not self._workspace_parent_existed:
                                try:
                                    target.parent.rmdir()
                                except OSError:
                                    pass
                        elif (
                            self._workspace_existed
                            and self._workspace_original_bytes is not None
                            and self._workspace_original_data is not None
                            and parsed == self._workspace_original_data
                        ):
                            _atomic_write_bytes(target, self._workspace_original_bytes)
                        else:
                            _atomic_write_text(target, json.dumps(parsed, indent=2, ensure_ascii=False) + "\n")

                if self._git_exclude_added and self._git_common_dir is not None:
                    _remove_git_exclude(self._git_common_dir, self.hook_id)
                    self._git_exclude_added = False
                    self._git_common_dir = None
        except OSError:
            pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.active = False

        if self._atexit_cb is not None:
            try:
                atexit.unregister(self._atexit_cb)
            except Exception:
                pass
            self._atexit_cb = None

        if self.claude_settings_path:
            try:
                Path(self.claude_settings_path).unlink(missing_ok=True)
            except OSError:
                pass
            self.claude_settings_path = None

        self._teardown_workspace_config()

        if self.server is not None:
            self.server.close()
            self.server = None


# ── CLI Hook Client (`python -m harness_external_agents.bt_hook --vendor <v>`) ──


def _append_fallback_log(vendor: str, tool_name: str, error: str) -> None:
    log_path = str(os.environ.get("HARNESS_BT_HOOK_FALLBACK_LOG") or "").strip()
    if not log_path:
        return
    record = {
        "ts": time.time(),
        "event": "bt_hook.fail_open",
        "stage": "client",
        "vendor": vendor,
        "tool": tool_name,
        "error": str(error)[:400],
    }
    try:
        path = Path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _emit_allow(vendor: str) -> int:
    if vendor in ("gemini", "agy"):
        sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
        sys.stdout.flush()
    elif vendor == "cursor":
        sys.stdout.write(json.dumps({"permission": "allow"}) + "\n")
        sys.stdout.flush()
    # claude / codex: silent exit 0 (strictly zero updatedInput / additionalContext injection)
    return 0


def _emit_deny(vendor: str, reason: str) -> int:
    clean = str(reason or "blocked by Behavior Tree").strip() or "blocked by Behavior Tree"
    if vendor in ("gemini", "agy"):
        sys.stdout.write(json.dumps({"decision": "deny", "reason": clean}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 0
    if vendor == "cursor":
        sys.stdout.write(
            json.dumps(
                {"permission": "deny", "userMessage": clean, "agentMessage": clean},
                ensure_ascii=False,
            )
            + "\n"
        )
        sys.stdout.flush()
        return 0
    # claude / codex: reason on stderr + exit code 2
    sys.stderr.write(clean + "\n")
    sys.stderr.flush()
    return 2


def _parse_vendor_arg(argv: list[str] | None) -> str:
    args = list(sys.argv[1:] if argv is None else argv)
    for i, part in enumerate(args):
        if part == "--vendor" and i + 1 < len(args):
            return str(args[i + 1]).strip().lower()
        if part.startswith("--vendor="):
            return part.split("=", 1)[1].strip().lower()
    return "claude"


def main(argv: list[str] | None = None) -> int:
    vendor = "claude"
    tool_name = ""
    try:
        vendor = _parse_vendor_arg(argv)
        raw = sys.stdin.buffer.read(MAX_HOOK_REQUEST_BYTES + 1)
        if not raw:
            _append_fallback_log(vendor, "", "empty stdin payload")
            return _emit_allow(vendor)
        if len(raw) > MAX_HOOK_REQUEST_BYTES:
            _append_fallback_log(vendor, "", "stdin payload exceeds 256 KB limit")
            return _emit_allow(vendor)
        payload = json.loads(raw.decode("utf-8"))
        tool_name, tool_input, cwd = extract_hook_call(payload, vendor=vendor)

        if is_harness_host_tool(tool_name, tool_input):
            return _emit_allow(vendor)

        url = str(os.environ.get("HARNESS_BT_HOOK_URL") or "").strip()
        token = str(os.environ.get("HARNESS_BT_HOOK_TOKEN") or "").strip()
        if not url or not token:
            _append_fallback_log(vendor, tool_name, "missing HARNESS_BT_HOOK_URL or HARNESS_BT_HOOK_TOKEN")
            return _emit_allow(vendor)

        try:
            timeout = float(os.environ.get("HARNESS_BT_HOOK_TIMEOUT", str(DEFAULT_INNER_TIMEOUT_SECONDS)))
        except ValueError:
            timeout = DEFAULT_INNER_TIMEOUT_SECONDS
        timeout = max(0.05, min(timeout, 4.5))

        req_body = json.dumps(
            {
                "vendor": vendor,
                "tool_name": tool_name,
                "tool_input": tool_input,
                "cwd": cwd,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            url,
            method="POST",
            data=req_body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=timeout) as response:
            verdict = json.loads(response.read(MAX_HOOK_REQUEST_BYTES).decode("utf-8"))

        if isinstance(verdict, dict) and verdict.get("allow") is False:
            return _emit_deny(vendor, str(verdict.get("reason") or "blocked by Behavior Tree"))
        return _emit_allow(vendor)
    except Exception as exc:
        _append_fallback_log(vendor, tool_name, f"{type(exc).__name__}: {exc}")
        return _emit_allow(vendor)


if __name__ == "__main__":
    raise SystemExit(main())
