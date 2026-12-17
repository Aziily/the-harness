"""Host-owned persistent preview support for Ghost Bot.

Provides two host-lifecycle-bound preview primitives that survive transient model / ACP
session idle restarts and clean up deterministically when the Ghost Bot host exits:

1. **Static directory preview (`StaticMount` + `_StaticPreviewServer`)**:
   Serves static web directories (HTML, CSS, JS/ESM, images, fonts, audio/video with HTTP
   Range/206) on a dedicated loopback origin (`http://127.0.0.1:<preview_port>/s/<slug>/...`)
   strictly isolated from the main Ghost Bot control-plane origin (`127.0.0.1:<host_port>`).
   Enforces strict root containment, rejects symlinks along every path segment, disables
   directory listings, and sets `X-Content-Type-Options: nosniff`, `Referrer-Policy`,
   `Cross-Origin-Resource-Policy`, and `Content-Security-Policy: frame-ancestors ...`.

2. **Managed local preview services (`ManagedPreviewService`)**:
   Spawns loopback dev servers (e.g., Vite, Astro, Flask, custom HTTP servers) bound to the
   Ghost Bot host process lifecycle instead of a transient model/ACP turn. Uses a dedicated
   Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) on Windows and a dedicated
   process group (`start_new_session=True` + `os.killpg`) on POSIX so child process trees are
   always terminated cleanly with zero orphan processes.
"""
from __future__ import annotations

import atexit
from collections import deque
import ctypes
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import quote, unquote, urlsplit
import uuid
import weakref

from harness.sdk import hidden_window_kwargs

MAX_SERVICES = 8
MAX_LOG_LINES = 200
MAX_LOG_LINE_CHARS = 1000
DEFAULT_READY_TIMEOUT = 15.0
MAX_READY_TIMEOUT = 30.0
MIN_READY_TIMEOUT = 1.0
_STREAM_CHUNK = 64 * 1024

_CLIENT_DISCONNECT = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError)

_SECRET_ENV_KEYS = frozenset({
    "HARNESS_HOST_TOKEN",
    "HARNESS_SESSION_TOKEN",
    "HARNESS_API_TOKEN",
    "HARNESS_SESSION_API_KEY",
})

_STATIC_MIMES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".cjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".eot": "application/vnd.ms-fontobject",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".ogv": "video/ogg",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".flac": "audio/flac",
    ".pdf": "application/pdf",
    ".wasm": "application/wasm",
}

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_LIVE_MANAGERS: "weakref.WeakSet[PreviewManager]" = weakref.WeakSet()
_LIVE_MANAGERS_LOCK = threading.Lock()


def _guess_static_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _STATIC_MIMES:
        return _STATIC_MIMES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    if not guessed:
        return "application/octet-stream"
    if guessed.startswith("text/") or guessed in ("application/javascript", "application/json", "application/xml"):
        return f"{guessed}; charset=utf-8"
    return guessed


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _is_loopback_port_in_use(port: int, *, replacing: bool = False) -> bool:
    """Check for a listener or a port that cannot be bound for this start."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            elif os.name == "posix" and replacing:
                # A stopped HTTP server can leave accepted connections in TIME_WAIT.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", int(port)))
    except OSError:
        return True
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.15):
            return True
    except OSError:
        return False


def _fresh_env_path(current: str) -> str:
    if os.name != "nt":
        return current
    try:
        from harness.sdk import user_env

        return user_env.merge_windows_path(current)
    except Exception:
        return current


def _split_command(command: str | list[str] | tuple[str, ...]) -> list[str]:
    if isinstance(command, (list, tuple)):
        argv = [str(part) for part in command if str(part) != ""]
        if not argv:
            raise ValueError("command must be a non-empty argument list or string")
        return argv
    raw = str(command or "").strip()
    if not raw:
        raise ValueError("command must be a non-empty argument list or string")
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError("command cannot contain NUL or newline characters")
    try:
        if os.name == "nt":
            # Preserve Windows backslashes while still stripping surrounding quotes cleanly.
            tokens = shlex.split(raw, posix=False)
            cleaned: list[str] = []
            for tok in tokens:
                if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                    cleaned.append(tok[1:-1])
                else:
                    cleaned.append(tok)
            argv = [t for t in cleaned if t != ""]
        else:
            argv = [t for t in shlex.split(raw, posix=True) if t != ""]
    except ValueError as exc:
        raise ValueError(f"invalid command syntax: {exc}") from exc
    if not argv:
        raise ValueError("command must be a non-empty argument list or string")
    return argv


def _assert_inside_without_symlinks(base_root: Path, candidate: Path, *, label: str = "path") -> Path:
    """Verify `candidate` stays strictly inside `base_root` with zero symlink components below
    `base_root`. `base_root` itself is resolved first so OS temp symlinks (e.g. macOS `/var -> /private/var`)
    do not cause false positives while every path segment inside `base_root` is strictly checked."""
    base_resolved = base_root.resolve()
    if not base_resolved.is_dir():
        raise PermissionError(f"{label} base directory does not exist")

    cand_path = Path(candidate)
    if cand_path.is_absolute():
        # Match candidate against both raw and resolved base_root to extract relative segments
        # without collapsing intermediate symlinks inside base_root.
        rel: Path | None = None
        for anchor in (base_root, base_resolved):
            try:
                rel = cand_path.relative_to(anchor)
                break
            except ValueError:
                continue
        if rel is None:
            # Handle case-insensitive Windows drive letters / mixed separators
            try:
                rel = Path(os.path.relpath(str(cand_path), str(base_resolved)))
            except ValueError as exc:
                raise PermissionError(f"{label} escapes authorized directory") from exc
    else:
        rel = cand_path

    if any(part == ".." for part in rel.parts):
        raise PermissionError(f"{label} cannot traverse outside authorized directory")

    cur = base_resolved
    for part in rel.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            raise PermissionError(f"{label} contains a symlink, which is not allowed")

    resolved = cur.resolve()
    if resolved != base_resolved and base_resolved not in resolved.parents:
        raise PermissionError(f"{label} escapes authorized directory")
    return resolved


def _safe_subpath_under(root_dir: Path, raw_subpath: str) -> tuple[Path, bool]:
    """Validate an HTTP request subpath under `root_dir`, rejecting traversal and symlinks.

    Returns `(resolved_target_path, ended_with_slash)`.
    Raises `PermissionError` for traversal / symlink / invalid path attempts (HTTP 403)
    or `FileNotFoundError` when target does not exist (HTTP 404).
    """
    if "\x00" in raw_subpath or "\\" in raw_subpath:
        raise PermissionError("invalid path characters")
    low = raw_subpath.lower()
    if "%5c" in low or "%00" in low:
        raise PermissionError("encoded invalid path characters")
    ended_with_slash = raw_subpath == "" or raw_subpath.endswith("/")
    raw_segments = [seg for seg in raw_subpath.split("/") if seg != ""]
    decoded_segments: list[str] = []
    for seg in raw_segments:
        dec = unquote(seg)
        if (
            not dec
            or dec in (".", "..")
            or "/" in dec
            or "\\" in dec
            or "\x00" in dec
            or _WIN_DRIVE_RE.match(dec)
        ):
            raise PermissionError("path traversal is not allowed")
        decoded_segments.append(dec)

    base = root_dir.resolve()
    cur = base
    for seg in decoded_segments:
        cur = cur / seg
        if cur.is_symlink():
            raise PermissionError("symlinks are not allowed in static preview")
    if not cur.exists():
        raise FileNotFoundError("not found")
    resolved = cur.resolve()
    if resolved != base and base not in resolved.parents:
        raise PermissionError("path escapes preview root")
    return resolved, ended_with_slash


# -- Windows Job Object helper for leak-free process-tree cleanup --------------------------

class _WinJobObject:
    """Dedicated Win32 Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`.

    Guarantees that the managed preview server AND every descendant process it spawns are
    terminated atomically on `terminate()` or even if the Ghost Bot host process crashes.
    """

    def __init__(self) -> None:
        self._handle = None
        self._k32 = None
        if os.name != "nt":
            return
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        hjob = k32.CreateJobObjectW(None, None)
        if not hjob:
            return
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = k32.SetInformationJobObject(hjob, 9, ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            k32.CloseHandle(hjob)
            return
        self._k32 = k32
        self._handle = hjob

    def assign(self, proc: subprocess.Popen) -> bool:
        if self._handle is None or self._k32 is None:
            return False
        raw_handle = getattr(proc, "_handle", None)
        if not raw_handle:
            return False
        try:
            return bool(self._k32.AssignProcessToJobObject(self._handle, int(raw_handle)))
        except Exception:
            return False

    def terminate(self) -> None:
        handle = self._handle
        k32 = self._k32
        self._handle = None
        if handle and k32 is not None:
            try:
                k32.TerminateJobObject(handle, 1)
            except Exception:
                pass
            try:
                k32.CloseHandle(handle)
            except Exception:
                pass


def _terminate_process_tree(proc: subprocess.Popen | None, job: _WinJobObject | None = None) -> None:
    """Terminate a spawned subprocess and its entire descendant tree across Windows/macOS/Linux."""
    if job is not None:
        job.terminate()
    if proc is None:
        return
    if os.name == "nt":
        if proc.poll() is not None:
            return
        try:
            proc.wait(timeout=1.5)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                **hidden_window_kwargs(),
            )
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=2.0)
        except Exception:
            pass
        return

    # POSIX: always signal the dedicated process group started with start_new_session=True,
    # even when the wrapper parent process has already exited while a child keeps running.
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
        return
    except Exception:
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
            except PermissionError:
                pass
            except Exception:
                return
        time.sleep(0.05)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except Exception:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    reap_deadline = time.monotonic() + 2.0
    while time.monotonic() < reap_deadline:
        if proc.poll() is not None:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
            except PermissionError:
                pass
            except Exception:
                return
        time.sleep(0.05)


# -- Data models ---------------------------------------------------------------------------

@dataclass
class StaticMount:
    id: str
    slug: str
    identity: str
    chat: str
    root_dir: Path
    entry_rel: str
    source_path: str
    title: str
    created_at: float = field(default_factory=time.time)

    def url(self, port: int) -> str:
        rel = self.entry_rel.strip("/")
        if not rel or rel == "index.html":
            return f"http://127.0.0.1:{port}/s/{self.slug}/"
        encoded = "/".join(quote(seg, safe="") for seg in rel.split("/") if seg)
        return f"http://127.0.0.1:{port}/s/{self.slug}/{encoded}"

    def describe(self, port: int) -> dict:
        return {
            "id": self.id,
            "kind": "static",
            "identity": self.identity,
            "chat": self.chat,
            "title": self.title,
            "url": self.url(port),
            "root": str(self.root_dir),
            "entry": self.entry_rel or "index.html",
            "path": self.source_path,
            "alive": True,
            "created_at": self.created_at,
        }


class ManagedPreviewService:
    """One host-owned local dev server process with rolling log buffer and process-tree cleanup."""

    def __init__(
        self,
        *,
        identity: str,
        chat: str,
        key: str,
        cwd: Path,
        command: list[str],
        resolved_argv: list[str],
        port: int,
        url_path: str,
        title: str,
        env: dict[str, str],
    ) -> None:
        self.id = "prev-svc-" + uuid.uuid4().hex[:10]
        self.identity = identity
        self.chat = chat
        self.key = key
        self.cwd = cwd
        self.command = list(command)
        self.resolved_argv = list(resolved_argv)
        self.port = int(port)
        self.url_path = url_path
        self.title = title or f"127.0.0.1:{self.port}"
        self.started_at = time.time()
        self._logs: deque[str] = deque(maxlen=MAX_LOG_LINES)
        self._logs_lock = threading.Lock()
        self._closed = False
        self._job: _WinJobObject | None = None
        self._proc: subprocess.Popen | None = None
        self._exit_code: int | None = None
        self._spawn(env)

    def _spawn(self, env: dict[str, str]) -> None:
        kwargs: dict = {
            "cwd": str(self.cwd),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "bufsize": 0,
        }
        if os.name == "nt":
            kwargs.update(hidden_window_kwargs())
        else:
            kwargs["start_new_session"] = True
        job = _WinJobObject() if os.name == "nt" else None
        try:
            self._proc = subprocess.Popen(self.resolved_argv, **kwargs)
        except Exception:
            if job is not None:
                job.terminate()
            raise
        if job is not None:
            if job.assign(self._proc):
                self._job = job
            else:
                job.terminate()
        threading.Thread(target=self._drain_output, name=f"preview-log-{self.id}", daemon=True).start()

    def _drain_output(self) -> None:
        proc = self._proc
        stream = getattr(proc, "stdout", None)
        if stream is None:
            return
        try:
            for raw_line in iter(stream.readline, b""):
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if len(text) > MAX_LOG_LINE_CHARS:
                    text = text[:MAX_LOG_LINE_CHARS] + "..."
                with self._logs_lock:
                    self._logs.append(text)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}{self.url_path}"

    @property
    def alive(self) -> bool:
        proc = self._proc
        if proc is None:
            return False
        code = proc.poll()
        if code is not None:
            self._exit_code = int(code)
            return False
        return True

    @property
    def exit_code(self) -> int | None:
        self.alive
        return self._exit_code

    def logs(self, limit: int = 80) -> list[str]:
        n = max(1, min(MAX_LOG_LINES, int(limit or 80)))
        with self._logs_lock:
            return list(self._logs)[-n:]

    def wait_ready(self, timeout: float = DEFAULT_READY_TIMEOUT) -> None:
        deadline = time.monotonic() + max(MIN_READY_TIMEOUT, min(MAX_READY_TIMEOUT, float(timeout)))
        while time.monotonic() < deadline:
            if not self.alive:
                tail = "\n".join(self.logs(20))
                suffix = f"\n{tail}" if tail else ""
                raise ValueError(f"preview service exited early (exit code {self.exit_code}){suffix}")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.25):
                    return
            except OSError:
                time.sleep(0.05)
        tail = "\n".join(self.logs(20))
        self.stop()
        suffix = f"\n{tail}" if tail else ""
        raise ValueError(f"preview service did not listen on 127.0.0.1:{self.port} within {timeout:g}s{suffix}")

    def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc, self._proc = self._proc, None
        job, self._job = self._job, None
        _terminate_process_tree(proc, job)
        if proc is not None and proc.returncode is not None:
            self._exit_code = int(proc.returncode)

    def describe(self, *, include_logs: bool = False) -> dict:
        alive = self.alive
        row = {
            "id": self.id,
            "kind": "service",
            "identity": self.identity,
            "chat": self.chat,
            "title": self.title,
            "url": self.url,
            "port": self.port,
            "cwd": str(self.cwd),
            "command": list(self.command),
            "pid": self._proc.pid if (self._proc is not None and alive) else None,
            "alive": alive,
            "exit_code": None if alive else self._exit_code,
            "started_at": self.started_at,
        }
        if include_logs:
            row["logs"] = self.logs(80)
        return row


# -- Dedicated loopback static preview HTTP server ----------------------------------------

class _StaticPreviewHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        return

    def _frame_ancestors(self) -> str:
        host_port = getattr(self.server, "host_port", None)
        if host_port:
            return f"frame-ancestors 'self' http://127.0.0.1:{host_port} http://localhost:{host_port}"
        return "frame-ancestors 'self' http://127.0.0.1:* http://localhost:*"

    def _security_headers(self) -> list[tuple[str, str]]:
        return [
            ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "no-referrer"),
            ("Cross-Origin-Resource-Policy", "same-origin"),
            ("Content-Security-Policy", self._frame_ancestors()),
            ("Cache-Control", "no-cache"),
        ]

    def _send_simple(self, status: HTTPStatus, body: bytes, content_type: str,
                     extra_headers: list[tuple[str, str]] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in self._security_headers():
            self.send_header(k, v)
        for k, v in (extra_headers or ()):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except _CLIENT_DISCONNECT:
                pass

    def _send_file(self, path: Path) -> None:
        try:
            st = path.stat()
        except OSError:
            return self._send_simple(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")
        size = int(st.st_size)
        mime = _guess_static_mime(path)
        range_header = (self.headers.get("Range") or "").strip()
        asked = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header) if range_header else None
        if asked:
            first, last = asked.groups()
            if first or last:
                if size == 0:
                    return self._send_simple(
                        HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                        b"",
                        mime,
                        [("Accept-Ranges", "bytes"), ("Content-Range", "bytes */0")],
                    )
                start, end = (
                    (int(first), min(int(last or size - 1), size - 1))
                    if first
                    else (max(size - int(last), 0), size - 1)
                )
                if start > end or start >= size:
                    return self._send_simple(
                        HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                        b"",
                        mime,
                        [("Accept-Ranges", "bytes"), ("Content-Range", f"bytes */{size}")],
                    )
                length = end - start + 1
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                for k, v in self._security_headers():
                    self.send_header(k, v)
                self.end_headers()
                if self.command == "HEAD":
                    return
                try:
                    with path.open("rb") as fh:
                        fh.seek(start)
                        remaining = length
                        while remaining > 0:
                            chunk = fh.read(min(_STREAM_CHUNK, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                except _CLIENT_DISCONNECT:
                    pass
                return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "bytes")
        for k, v in self._security_headers():
            self.send_header(k, v)
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(_STREAM_CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except _CLIENT_DISCONNECT:
            pass

    def _handle_read(self) -> None:
        parsed = urlsplit(self.path)
        raw_path = parsed.path or "/"
        if not raw_path.startswith("/s/"):
            return self._send_simple(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")
        rest = raw_path[3:]
        slug, sep, subpath = rest.partition("/")
        if not slug:
            return self._send_simple(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")
        mount = self.server.get_mount(slug)
        if mount is None:
            return self._send_simple(HTTPStatus.NOT_FOUND, b"Preview mount not found\n", "text/plain; charset=utf-8")
        if not sep:
            location = f"/s/{quote(mount.slug, safe='')}/"
            return self._send_simple(HTTPStatus.FOUND, b"", "text/plain; charset=utf-8", [("Location", location)])
        try:
            target, ended_with_slash = _safe_subpath_under(mount.root_dir, subpath)
        except PermissionError:
            return self._send_simple(HTTPStatus.FORBIDDEN, b"Forbidden\n", "text/plain; charset=utf-8")
        except FileNotFoundError:
            return self._send_simple(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")

        if target.is_dir():
            if not ended_with_slash:
                rel_dir = target.relative_to(mount.root_dir.resolve()).as_posix()
                encoded_parts = "/".join(quote(seg, safe="") for seg in rel_dir.split("/") if seg and seg != ".")
                location = f"/s/{quote(mount.slug, safe='')}/{encoded_parts}/" if encoded_parts else f"/s/{quote(mount.slug, safe='')}/"
                return self._send_simple(HTTPStatus.FOUND, b"", "text/plain; charset=utf-8", [("Location", location)])
            index_path = target / "index.html"
            if index_path.is_symlink():
                return self._send_simple(HTTPStatus.FORBIDDEN, b"Forbidden\n", "text/plain; charset=utf-8")
            if not index_path.is_file():
                return self._send_simple(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")
            target = index_path.resolve()
            base = mount.root_dir.resolve()
            if target != base and base not in target.parents:
                return self._send_simple(HTTPStatus.FORBIDDEN, b"Forbidden\n", "text/plain; charset=utf-8")
        elif not target.is_file():
            return self._send_simple(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")

        self._send_file(target)

    def do_GET(self) -> None:
        self._handle_read()

    def do_HEAD(self) -> None:
        self._handle_read()

    def do_POST(self) -> None:
        self._send_simple(HTTPStatus.METHOD_NOT_ALLOWED, b"Method not allowed\n", "text/plain; charset=utf-8",
                          [("Allow", "GET, HEAD")])


class _StaticPreviewHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, manager: "PreviewManager", host_port: int | None = None):
        self._manager = manager
        self.host_port = host_port
        super().__init__(("127.0.0.1", 0), _StaticPreviewHandler)

    def get_mount(self, slug: str) -> StaticMount | None:
        return self._manager.get_static_mount_by_slug(slug)

    def handle_error(self, request, client_address) -> None:
        if isinstance(sys.exc_info()[1], _CLIENT_DISCONNECT):
            return
        super().handle_error(request, client_address)


# -- Unified PreviewManager ---------------------------------------------------------------

class PreviewManager:
    """Host-owned manager for persistent static mounts and managed preview services."""

    def __init__(self, *, host_port: int | None = None) -> None:
        self._host_port = host_port
        self._lock = threading.RLock()
        self._key_locks: dict[tuple[str, str, str], threading.Lock] = {}
        self._starting_ports: set[int] = set()
        self._starting_count: int = 0
        self._static_server: _StaticPreviewHTTPServer | None = None
        self._static_thread: threading.Thread | None = None
        self._mounts_by_slug: dict[str, StaticMount] = {}
        self._mounts_by_id: dict[str, StaticMount] = {}
        self._slug_by_root: dict[tuple[str, str], str] = {}
        self._services: dict[str, ManagedPreviewService] = {}
        self._closed = False
        with _LIVE_MANAGERS_LOCK:
            _LIVE_MANAGERS.add(self)

    def _key_lock_for(self, key: tuple[str, str, str]) -> threading.Lock:
        with self._lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    @property
    def static_port(self) -> int | None:
        with self._lock:
            if self._static_server is None:
                return None
            return int(self._static_server.server_address[1])

    def _ensure_static_server(self) -> int:
        with self._lock:
            if self._closed:
                raise RuntimeError("preview manager is closed")
            if self._static_server is None:
                srv = _StaticPreviewHTTPServer(self, host_port=self._host_port)
                thread = threading.Thread(target=srv.serve_forever, name="harness-static-preview", daemon=True)
                thread.start()
                self._static_server = srv
                self._static_thread = thread
            return int(self._static_server.server_address[1])

    def get_static_mount_by_slug(self, slug: str) -> StaticMount | None:
        with self._lock:
            return self._mounts_by_slug.get(slug)

    def mount_static(
        self,
        *,
        identity: str,
        chat: str,
        authorized_root: Path,
        target_path: Path,
        mount_root: Path | None = None,
        source_path: str = "",
        title: str = "",
    ) -> dict:
        """Mount a static file or directory inside `authorized_root` on the host static server."""
        resolved_target = _assert_inside_without_symlinks(authorized_root, target_path, label="preview path")
        if not resolved_target.exists():
            raise ValueError(f"preview path not found: {source_path or target_path}")

        if mount_root is not None:
            resolved_mount = _assert_inside_without_symlinks(authorized_root, mount_root, label="preview root")
            if not resolved_mount.is_dir():
                raise ValueError("preview root must be an existing directory")
        elif resolved_target.is_dir():
            resolved_mount = resolved_target
        else:
            resolved_mount = resolved_target.parent

        if resolved_target != resolved_mount and resolved_mount not in resolved_target.parents:
            raise PermissionError("preview path must be inside preview root")

        if resolved_target.is_dir():
            idx = resolved_target / "index.html"
            if idx.is_symlink():
                raise PermissionError("preview index.html cannot be a symlink")
            if not idx.is_file():
                raise ValueError(f"directory has no index.html: {source_path or resolved_target.name}")
            entry_rel = "index.html" if resolved_target == resolved_mount else (
                f"{resolved_target.relative_to(resolved_mount).as_posix()}/index.html"
            )
            default_title = resolved_target.name
        else:
            if not resolved_target.is_file():
                raise ValueError(f"preview path is not a regular file: {source_path or target_path}")
            entry_rel = resolved_target.relative_to(resolved_mount).as_posix()
            default_title = resolved_mount.name if resolved_target.name.lower() == "index.html" else resolved_target.name

        port = self._ensure_static_server()
        clean_title = str(title or "").strip()[:120] or default_title or "Preview"
        root_key = (str(identity), str(resolved_mount))

        with self._lock:
            existing_slug = self._slug_by_root.get(root_key)
            if existing_slug and existing_slug in self._mounts_by_slug:
                mount = self._mounts_by_slug[existing_slug]
                mount.entry_rel = entry_rel
                mount.chat = str(chat or mount.chat)
                mount.source_path = source_path or mount.source_path
                if str(title or "").strip():
                    mount.title = clean_title
                return mount.describe(port)

            slug = secrets.token_urlsafe(18)
            mount_id = "prev-static-" + uuid.uuid4().hex[:10]
            mount = StaticMount(
                id=mount_id,
                slug=slug,
                identity=str(identity),
                chat=str(chat or "main"),
                root_dir=resolved_mount,
                entry_rel=entry_rel,
                source_path=source_path or str(resolved_target),
                title=clean_title,
            )
            self._mounts_by_slug[slug] = mount
            self._mounts_by_id[mount_id] = mount
            self._slug_by_root[root_key] = slug
            return mount.describe(port)

    def start_service(
        self,
        *,
        identity: str,
        chat: str,
        authorized_root: Path,
        cwd: Path,
        command: str | list[str] | tuple[str, ...],
        name: str = "",
        port: int | None = None,
        url_path: str = "/",
        title: str = "",
        ready_timeout: float = DEFAULT_READY_TIMEOUT,
    ) -> dict:
        """Start a host-managed local preview service whose process tree is bound to HostServer."""
        resolved_cwd = _assert_inside_without_symlinks(authorized_root, cwd, label="cwd")
        if not resolved_cwd.is_dir():
            raise ValueError(f"cwd is not an existing directory: {cwd}")

        argv_template = _split_command(command)

        clean_url_path = str(url_path or "/").strip() or "/"
        if not clean_url_path.startswith("/"):
            clean_url_path = "/" + clean_url_path
        if "://" in clean_url_path or "\x00" in clean_url_path or any(ch.isspace() for ch in clean_url_path):
            raise ValueError("url_path must be a clean relative path starting with '/'")

        requested_port: int | None = None
        if port is not None and int(port) != 0:
            requested_port = int(port)
            if requested_port < 1024 or requested_port > 65535:
                raise ValueError("port must be between 1024 and 65535 (or omitted for auto-assign)")
            if self._host_port and requested_port == int(self._host_port):
                raise ValueError("preview service cannot bind the Ghost Bot host port")

        base_env = {k: v for k, v in os.environ.items() if k.upper() not in _SECRET_ENV_KEYS}
        base_env["HOST"] = "127.0.0.1"
        base_env["PYTHONUTF8"] = "1"
        base_env["PYTHONIOENCODING"] = "utf-8"
        if os.name == "nt":
            path_key = next((k for k in base_env if k.upper() == "PATH"), "PATH")
            base_env[path_key] = _fresh_env_path(base_env.get(path_key, ""))
            env_path = base_env[path_key]
        else:
            env_path = base_env.get("PATH", "")

        raw_exe = argv_template[0]
        pre_resolved_exe: str | None = None
        if "{port}" not in raw_exe:
            if raw_exe in ("python", "python3") and sys.executable:
                pre_resolved_exe = sys.executable
            else:
                found_exe = shutil.which(raw_exe, path=env_path)
                if found_exe is not None:
                    pre_resolved_exe = found_exe
                elif Path(raw_exe).is_file():
                    pre_resolved_exe = raw_exe
                else:
                    raise ValueError(f"executable not found on PATH: {raw_exe!r}")

        ident_id = str(identity)
        chat_id = str(chat or "main")
        clean_name = str(name or "").strip()[:80]
        svc_key = clean_name or f"{resolved_cwd}|{json.dumps(argv_template)}"
        key_lock = self._key_lock_for((ident_id, chat_id, svc_key))

        # Lock order invariant: per-key `key_lock` (outer) -> `self._lock` (inner).
        with key_lock:
            replaced_services: list[ManagedPreviewService] = []
            with self._lock:
                if self._closed:
                    raise RuntimeError("preview manager is closed")
                for existing_id, existing in list(self._services.items()):
                    if existing.identity == ident_id and existing.chat == chat_id and existing.key == svc_key:
                        self._services.pop(existing_id, None)
                        replaced_services.append(existing)

            for existing in replaced_services:
                existing.stop()

            replacing_port = requested_port is not None and any(s.port == requested_port for s in replaced_services)
            if replacing_port:
                release_deadline = time.monotonic() + 2.0
                while time.monotonic() < release_deadline and _is_loopback_port_in_use(requested_port, replacing=True):
                    time.sleep(0.05)

            reserved_port: int | None = None
            slot_reserved = False
            try:
                with self._lock:
                    if self._closed:
                        raise RuntimeError("preview manager is closed")
                    alive_count = sum(1 for s in self._services.values() if s.alive)
                    if alive_count + self._starting_count >= MAX_SERVICES:
                        raise ValueError(
                            f"maximum concurrent managed preview services ({MAX_SERVICES}) reached; stop an existing one first"
                        )
                    live_ports = {s.port for s in self._services.values() if s.alive}
                    if self._static_server is not None:
                        live_ports.add(int(self._static_server.server_address[1]))

                    if requested_port is not None:
                        chosen_port = requested_port
                        if (
                            chosen_port in live_ports
                            or chosen_port in self._starting_ports
                            or _is_loopback_port_in_use(chosen_port, replacing=replacing_port)
                        ):
                            raise ValueError(f"port 127.0.0.1:{chosen_port} is already in use")
                    else:
                        chosen_port = None
                        for _ in range(16):
                            cand = _free_loopback_port()
                            if (
                                cand not in live_ports
                                and cand not in self._starting_ports
                                and (self._host_port is None or cand != int(self._host_port))
                            ):
                                chosen_port = cand
                                break
                        if chosen_port is None:
                            raise ValueError("could not allocate a free loopback port for preview service")

                    self._starting_ports.add(chosen_port)
                    self._starting_count += 1
                    reserved_port = chosen_port
                    slot_reserved = True

                rendered_argv = [tok.replace("{port}", str(chosen_port)) for tok in argv_template]
                env = dict(base_env)
                env["PORT"] = str(chosen_port)
                exe = rendered_argv[0]
                if pre_resolved_exe is not None:
                    resolved_exe = pre_resolved_exe
                elif exe in ("python", "python3") and sys.executable:
                    resolved_exe = sys.executable
                else:
                    resolved_exe = shutil.which(exe, path=env_path)
                    if resolved_exe is None:
                        if Path(exe).is_file():
                            resolved_exe = exe
                        else:
                            raise ValueError(f"executable not found on PATH: {exe!r}")
                resolved_argv = [resolved_exe, *rendered_argv[1:]]
                clean_title = str(title or clean_name or "").strip()[:120] or f"{Path(exe).name} :{chosen_port}"

                svc = ManagedPreviewService(
                    identity=ident_id,
                    chat=chat_id,
                    key=svc_key,
                    cwd=resolved_cwd,
                    command=rendered_argv,
                    resolved_argv=resolved_argv,
                    port=chosen_port,
                    url_path=clean_url_path,
                    title=clean_title,
                    env=env,
                )
                try:
                    svc.wait_ready(timeout=ready_timeout)
                except Exception:
                    svc.stop()
                    raise

                closed_during_start = False
                with self._lock:
                    if self._closed:
                        closed_during_start = True
                    else:
                        self._services[svc.id] = svc
                        result = svc.describe()
                if closed_during_start:
                    svc.stop()
                    raise RuntimeError("preview manager closed during startup")
                return result
            finally:
                if slot_reserved:
                    with self._lock:
                        self._starting_count = max(0, self._starting_count - 1)
                        if reserved_port is not None:
                            self._starting_ports.discard(reserved_port)

    def list_previews(self, *, identity: str | None = None, chat: str | None = None) -> dict:
        with self._lock:
            port = self.static_port
            static_rows = []
            if port is not None:
                for m in self._mounts_by_id.values():
                    if identity and m.identity != identity:
                        continue
                    if chat and m.chat != chat:
                        continue
                    static_rows.append(m.describe(port))
            service_rows = []
            for s in self._services.values():
                if identity and s.identity != identity:
                    continue
                if chat and s.chat != chat:
                    continue
                service_rows.append(s.describe())
        static_rows.sort(key=lambda r: -float(r.get("created_at") or 0))
        service_rows.sort(key=lambda r: -float(r.get("started_at") or 0))
        return {"static": static_rows, "services": service_rows}

    def get_logs(self, preview_id: str, *, identity: str | None = None, lines: int = 80) -> dict:
        pid = str(preview_id or "").strip()
        if not pid:
            raise ValueError("id is required")
        with self._lock:
            svc = self._services.get(pid)
        if svc is None or (identity and svc.identity != identity):
            raise ValueError(f"preview service not found: {pid!r}")
        return {
            "ok": True,
            "id": svc.id,
            "title": svc.title,
            "url": svc.url,
            "alive": svc.alive,
            "exit_code": svc.exit_code,
            "logs": svc.logs(lines),
        }

    def stop_preview(self, preview_id: str, *, identity: str | None = None) -> dict:
        pid = str(preview_id or "").strip()
        if not pid:
            raise ValueError("id is required")
        with self._lock:
            svc = self._services.get(pid)
            if svc is not None:
                if identity and svc.identity != identity:
                    raise ValueError(f"preview not found: {pid!r}")
                self._services.pop(pid, None)
                kind = "service"
            else:
                mount = self._mounts_by_id.get(pid)
                if mount is None or (identity and mount.identity != identity):
                    raise ValueError(f"preview not found: {pid!r}")
                self._mounts_by_id.pop(pid, None)
                self._mounts_by_slug.pop(mount.slug, None)
                self._slug_by_root.pop((mount.identity, str(mount.root_dir)), None)
                kind = "static"
        if svc is not None:
            svc.stop()
        return {"ok": True, "stopped": True, "id": pid, "kind": kind}

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            services = list(self._services.values())
            self._services.clear()
            self._mounts_by_slug.clear()
            self._mounts_by_id.clear()
            self._slug_by_root.clear()
            srv, self._static_server = self._static_server, None
            thread, self._static_thread = self._static_thread, None

        for svc in services:
            try:
                svc.stop()
            except Exception:
                pass
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)


def _close_all_live_managers() -> None:
    with _LIVE_MANAGERS_LOCK:
        managers = list(_LIVE_MANAGERS)
    for mgr in managers:
        try:
            mgr.close()
        except Exception:
            pass


atexit.register(_close_all_live_managers)


def manager_for(server) -> PreviewManager:
    """Return (or lazily attach) the host-owned PreviewManager for `server`."""
    bg = (getattr(server, "background", None) or {}).get("app")
    if bg is not None and getattr(bg, "previews", None) is not None:
        return bg.previews
    mgr = getattr(server, "_preview_manager", None)
    if mgr is None:
        addr = getattr(server, "server_address", None)
        host_port = int(addr[1]) if isinstance(addr, tuple) and len(addr) >= 2 and addr[1] else None
        mgr = PreviewManager(host_port=host_port)
        setattr(server, "_preview_manager", mgr)
    return mgr


def agent_preview(
    server,
    *,
    op: str = "list",
    identity: str | None = None,
    chat: str | None = None,
    authorized_root: Path | str | None = None,
    target_path: Path | str | None = None,
    mount_root: Path | str | None = None,
    source_path: str = "",
    cwd: Path | str | None = None,
    command=None,
    name: str = "",
    port: int | None = None,
    url_path: str = "/",
    title: str = "",
    ready_timeout: float = DEFAULT_READY_TIMEOUT,
    preview_id: str = "",
    lines: int = 80,
) -> dict:
    """Bridge called by `Life.open_preview` (after L4 space/mode authorization)."""
    mgr = manager_for(server)
    action = str(op or "list").strip().lower()
    ident = str(identity or "default")
    cid = str(chat or "main")

    if action == "mount":
        if authorized_root is None or target_path is None:
            raise ValueError("mount requires authorized_root and target_path")
        preview = mgr.mount_static(
            identity=ident,
            chat=cid,
            authorized_root=Path(authorized_root),
            target_path=Path(target_path),
            mount_root=Path(mount_root) if mount_root is not None else None,
            source_path=source_path,
            title=title,
        )
        return {"ok": True, "preview": preview}

    if action == "start":
        if authorized_root is None or cwd is None or not command:
            raise ValueError("start requires authorized_root, cwd, and command")
        preview = mgr.start_service(
            identity=ident,
            chat=cid,
            authorized_root=Path(authorized_root),
            cwd=Path(cwd),
            command=command,
            name=name,
            port=port,
            url_path=url_path,
            title=title,
            ready_timeout=ready_timeout,
        )
        return {"ok": True, "preview": preview}

    if action == "list":
        data = mgr.list_previews(identity=ident)
        return {"ok": True, **data}

    if action == "stop":
        return mgr.stop_preview(preview_id, identity=ident)

    if action == "logs":
        return mgr.get_logs(preview_id, identity=ident, lines=lines)

    raise ValueError(f"unknown preview op {action!r}; expected mount, start, list, stop, or logs")
