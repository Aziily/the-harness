"""User environment and PATH single source of truth across macOS, Linux, and Windows.

Resolves two distinct lifecycle problems for the resident session host and its child tools:

1. Cold-start environment poverty (macOS & Linux GUI / launchd / systemd --user):
   `hydrate_user_env()` runs a bounded interactive login-shell probe once at session-host
   startup, merging the user's native login-shell PATH ahead of system defaults (fixing
   reversed Homebrew/version-manager precedence) and hydrating a strict allowlist of safe
   toolchain, proxy, TLS, SSH, locale, and XDG variables without importing transient shell
   API keys or Python/dynamic-linker variables.
2. Hot-install stale PATH in a long-lived process (Windows, macOS, Linux):
   `refresh_user_path()` (throttled) and `which()` refresh `os.environ["PATH"]` on lookup
   miss and built-in terminal launch, re-reading Windows Registry System + User Path or
   re-probing the POSIX login shell and standard user bin directories.

Standard library only.
"""

from __future__ import annotations

import contextlib
import json
import ntpath
import os
from pathlib import Path
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

try:
    import pwd
except ImportError:  # Windows
    pwd = None

from .procs import hidden_window_kwargs

# Snapshot the real shutil.which at import time so unit tests that monkeypatch
# `shutil.which` stay isolated and never trigger shell probes or PATH mutation.
_SHUTIL_WHICH = shutil.which

_LOCK = threading.Lock()
_last_refresh: float | None = None

DEFAULT_PROBE_TIMEOUT = 3.0
DEFAULT_REFRESH_INTERVAL = 3.0

_WINDOWS_MACHINE_ENV = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
_WINDOWS_USER_ENV = "Environment"

# Default OS/system PATH directories on POSIX. Any entries appearing BEFORE the first
# entry in this set (such as an active .venv/bin, bundled runtime bin, or test fixture
# directory) are treated as an explicit prefix and kept ahead of the login-shell PATH.
_POSIX_DEFAULT_DIRS: frozenset[str] = frozenset({
    "/usr/local/sbin",
    "/usr/local/bin",
    "/System/Cryptexes/App/usr/bin",
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
    "/usr/games",
    "/usr/local/games",
    "/snap/bin",
})

# Explicit denylist checked before the allowlist so runtime isolation and L4 boundaries
# cannot be weakened even if allowlist prefixes change.
_DENIED_ENV_VARS: frozenset[str] = frozenset({
    "VIRTUAL_ENV",
    "PATH",
    "PWD",
    "OLDPWD",
    "SHLVL",
    "_",
})
_DENIED_ENV_PREFIXES: tuple[str, ...] = (
    "PYTHON",
    "CONDA_",
    "DYLD_",
    "LD_",
    "HARNESS_",
)

# Strict allowlist of safe toolchain/network/certificate/locale variables hydrated via
# setdefault from the user's login shell. Transient shell API keys (OPENAI_API_KEY,
# ANTHROPIC_API_KEY, OPENROUTER_API_KEY, etc.) are intentionally excluded to preserve
# onboarding.kept_ready and `the-harness doctor` semantics.
_ALLOWED_ENV_VARS: frozenset[str] = frozenset({
    # Proxy settings
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    # TLS / CA bundles
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    # SSH / Git auth socket
    "SSH_AUTH_SOCK",
    "GIT_SSH",
    "GIT_SSH_COMMAND",
    # Version managers & user toolchains
    "NVM_DIR",
    "FNM_DIR",
    "VOLTA_HOME",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "GOPATH",
    "GOROOT",
    "PYENV_ROOT",
    "BUN_INSTALL",
    "PNPM_HOME",
    "HOMEBREW_PREFIX",
    "HOMEBREW_CELLAR",
    "HOMEBREW_REPOSITORY",
    "MISE_DATA_DIR",
    "ASDF_DIR",
    "ASDF_DATA_DIR",
    # Locale
    "LANG",
})
_ALLOWED_ENV_PREFIXES: tuple[str, ...] = ("LC_", "XDG_")

_PROBE_PY_CODE = "import json,os,sys;m=sys.argv[1];print(m+json.dumps(dict(os.environ))+m)"


def reset_refresh_throttle() -> None:
    """Reset the refresh throttle timestamp (primarily for deterministic unit tests)."""
    global _last_refresh
    with _LOCK:
        _last_refresh = None


def _is_windows(platform: str | None = None) -> bool:
    return (platform or sys.platform).startswith("win")


def _path_sep(platform: str | None = None) -> str:
    if _is_windows(platform):
        return ";"
    return ":" if os.name == "posix" else os.pathsep


def _is_allowed_env_var(name: str) -> bool:
    """Whether `name` may be hydrated from the user's login shell via setdefault."""
    if not name or name in _DENIED_ENV_VARS:
        return False
    upper = name.upper()
    if upper.startswith(_DENIED_ENV_PREFIXES):
        return False
    return name in _ALLOWED_ENV_VARS or name.startswith(_ALLOWED_ENV_PREFIXES)


def _safe_home() -> Path | None:
    """Return the user's home directory, or None when unavailable (e.g. cleared env on Windows)."""
    try:
        return Path.home()
    except (RuntimeError, KeyError, OSError):
        return None


def _expand_posix_entry(raw: str, home: Path | None = None) -> str:
    """Strip a POSIX PATH entry and expand a leading `~` or `~/` (e.g. `/etc/paths.d/dotnet-cli-tools`)."""
    entry = raw.strip()
    if not entry:
        return ""
    if entry == "~" or entry.startswith("~/"):
        base = home if home is not None else _safe_home()
        if base is not None:
            return str(base) if entry == "~" else str(base / entry[2:])
    return entry


def _clean_windows_path_entry(folder: str) -> str:
    """Strip whitespace and surrounding/unpaired quotes so `;`-splitting never leaves an unclosed `"`."""
    return str(folder or "").strip().strip('"').strip()


def _win_norm(folder: str) -> str:
    """Normalize a Windows PATH entry for case- and slash-insensitive deduplication on any OS."""
    cleaned = _clean_windows_path_entry(folder)
    return ntpath.normpath(cleaned).lower() if cleaned else ""


def _env_path_key(environ=None) -> str:
    env = os.environ if environ is None else environ
    for key in env:
        if key.upper() == "PATH":
            return key
    return "PATH"


def _resolve_posix_shell(environ=None) -> str:
    """Resolve the user's login shell from $SHELL, falling back to pwd.pw_shell and /bin/sh."""
    env = os.environ if environ is None else environ
    shell = str(env.get("SHELL") or "").strip()
    if shell and (os.path.isfile(shell) or _SHUTIL_WHICH(shell)):
        return shell
    if pwd is not None and hasattr(os, "getuid"):
        try:
            pw_shell = str(pwd.getpwuid(os.getuid()).pw_shell or "").strip()
            if pw_shell and (os.path.isfile(pw_shell) or _SHUTIL_WHICH(pw_shell)):
                return pw_shell
        except (KeyError, OSError):
            pass
    return "/bin/sh"


def _shell_probe_argv(shell: str, executable: str, marker: str) -> list[str]:
    """Build the interactive/login-shell probe command for POSIX and non-POSIX shells."""
    base = os.path.basename(shell).lower()
    if base in ("nu", "nushell"):
        cmd = (
            f"run-external {json.dumps(executable)} '-E' '-S' '-c' "
            f"{json.dumps(_PROBE_PY_CODE)} {json.dumps(marker)}"
        )
        return [shell, "-l", "-i", "-c", cmd]
    cmd = " ".join(shlex.quote(part) for part in (executable, "-E", "-S", "-c", _PROBE_PY_CODE, marker))
    if base in ("sh", "dash", "ash"):
        return [shell, "-lc", cmd]
    if base in ("tcsh", "csh"):
        # tcsh/csh reject `-l` combined with `-c`; `-c` sources /etc/csh.cshrc and ~/.tcshrc|~/.cshrc.
        return [shell, "-c", cmd]
    # zsh, bash, ksh, fish, and other shells supporting interactive + login flags.
    return [shell, "-ilc", cmd]


def _kill_process_group(proc: subprocess.Popen, *, only_group: bool = False) -> None:
    """Terminate the probe shell's process group so background jobs from dotfiles never leak."""
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0 and hasattr(os, "killpg"):
        if not hasattr(os, "getpgrp") or pid != os.getpgrp():
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pid, signal.SIGKILL)
    if not only_group:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=1.0)


def _probe_posix_login_env(timeout: float = DEFAULT_PROBE_TIMEOUT) -> dict[str, str] | None:
    """Run a bounded interactive login-shell probe and return its environment dict, or None."""
    if os.name != "posix" or _is_windows():
        return None
    executable = sys.executable
    if not executable:
        return None
    shell = _resolve_posix_shell()
    marker = f"__HARNESS_ENV_{secrets.token_hex(8)}__"
    argv = _shell_probe_argv(shell, executable, marker)
    probe_env = {
        **os.environ,
        "TERM": "dumb",
        "DISABLE_AUTO_UPDATE": "true",
        "ZSH_TMUX_AUTOSTART": "false",
        "BASH_SILENCE_DEPRECATION_WARNING": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "SSH_ASKPASS_REQUIRE": "never",
    }
    proc = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=probe_env,
            start_new_session=True,
            close_fds=True,
            **hidden_window_kwargs(),
        )
        stdout, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if proc is not None:
            _kill_process_group(proc)
        return None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    finally:
        if proc is not None:
            _kill_process_group(proc, only_group=True)
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
    if proc.returncode != 0 or not stdout or marker not in stdout:
        return None
    parts = stdout.split(marker)
    if len(parts) < 3:
        return None
    try:
        loaded = json.loads(parts[1])
    except (ValueError, TypeError):
        return None
    if not isinstance(loaded, dict) or not isinstance(loaded.get("PATH"), str) or not loaded["PATH"].strip():
        return None
    return {str(k): str(v) for k, v in loaded.items() if isinstance(k, str) and isinstance(v, str)}


def macos_etc_paths(
    etc_paths: Path = Path("/etc/paths"),
    paths_d: Path = Path("/etc/paths.d"),
    *,
    home: Path | None = None,
) -> list[str]:
    """Read macOS `/etc/paths` and sorted `/etc/paths.d/*` entries, deduplicated in order."""
    files = [etc_paths]
    try:
        if paths_d.is_dir():
            files.extend(sorted(p for p in paths_d.iterdir() if p.is_file()))
    except OSError:
        pass
    entries: list[str] = []
    seen: set[str] = set()
    for file in files:
        try:
            rows = file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for row in rows:
            expanded = _expand_posix_entry(row, home=home)
            if expanded and expanded not in seen:
                seen.add(expanded)
                entries.append(expanded)
    return entries


def _posix_user_bin_dirs(home: Path | None = None, *, isdir=os.path.isdir) -> list[str]:
    """Existing standard per-user bin folders on POSIX, in precedence order."""
    base = home if home is not None else _safe_home()
    if base is None:
        return []
    candidates = (
        base / ".local" / "bin",
        base / ".cargo" / "bin",
        base / ".bun" / "bin",
        base / "bin",
    )
    out: list[str] = []
    for folder in candidates:
        text = str(folder)
        try:
            if isdir(text):
                out.append(text)
        except OSError:
            continue
    return out


def merge_posix_path(
    current: str | None,
    login_path: str | None = None,
    *,
    platform: str | None = None,
    home: Path | None = None,
    isdir=os.path.isdir,
    etc_paths_fn=macos_etc_paths,
) -> str:
    """Merge inherited `current` PATH with `login_path` (or static fallback) preserving precedence.

    - Leading non-default entries in `current` (e.g. an active `.venv/bin`, bundled runtime bin,
      or test fixture path) stay at the front.
    - When `login_path` is present, its native order comes next (keeping Homebrew and version
      managers ahead of `/usr/bin`), with newly created standard user bin folders inserted
      before default OS dirs if absent.
    - When `login_path` is missing (probe failed/timed out), static fallback places existing
      user bin folders and macOS Homebrew (`/opt/homebrew/bin`, `/opt/homebrew/sbin`,
      `/usr/local/bin`) ahead of `/usr/bin`, followed by remaining `current` entries and
      `/etc/paths` + `/etc/paths.d/*`.
    """
    plat = platform or sys.platform
    sep = _path_sep(plat)
    home_dir = home if home is not None else _safe_home()

    raw_current = current if current else os.defpath
    current_entries = [
        expanded
        for part in raw_current.split(sep)
        if (expanded := _expand_posix_entry(part, home=home_dir))
    ]

    split_idx = next((idx for idx, item in enumerate(current_entries) if item in _POSIX_DEFAULT_DIRS), len(current_entries))
    prefix = current_entries[:split_idx]
    tail = current_entries[split_idx:]

    user_bins = _posix_user_bin_dirs(home_dir, isdir=isdir)
    if plat == "darwin":
        mac_bins = ["/opt/homebrew/bin"]
        try:
            if isdir("/opt/homebrew/sbin"):
                mac_bins.append("/opt/homebrew/sbin")
        except OSError:
            pass
        mac_bins.append("/usr/local/bin")
        etc_entries = etc_paths_fn()
    else:
        mac_bins = []
        etc_entries = []

    merged: list[str] = []
    seen: set[str] = set()

    def add_all(items) -> None:
        for item in items:
            if item and item not in seen:
                seen.add(item)
                merged.append(item)

    if login_path and login_path.strip():
        login_entries = [
            expanded
            for part in login_path.split(sep)
            if (expanded := _expand_posix_entry(part, home=home_dir))
        ]
        known = set(prefix) | set(login_entries)
        missing_user = [d for d in user_bins if d not in known]
        if missing_user:
            insert_at = next(
                (idx for idx, item in enumerate(login_entries) if item in _POSIX_DEFAULT_DIRS),
                len(login_entries),
            )
            login_entries = [*login_entries[:insert_at], *missing_user, *login_entries[insert_at:]]
        add_all(prefix)
        add_all(login_entries)
        add_all(tail)
        add_all(mac_bins)
        add_all(etc_entries)
    else:
        add_all(prefix)
        add_all(user_bins)
        add_all(mac_bins)
        add_all(tail)
        add_all(etc_entries)

    return sep.join(merged)


def windows_registry_path(winreg_mod=None) -> list[str]:
    """Read expanded Windows Registry System (`HKLM`) + User (`HKCU`) Path entries in order."""
    if winreg_mod is None:
        try:
            import winreg as winreg_mod
        except ImportError:
            return []
    expand = getattr(winreg_mod, "ExpandEnvironmentStrings", ntpath.expandvars)
    entries: list[str] = []
    seen: set[str] = set()
    for root, subkey in (
        (winreg_mod.HKEY_LOCAL_MACHINE, _WINDOWS_MACHINE_ENV),
        (winreg_mod.HKEY_CURRENT_USER, _WINDOWS_USER_ENV),
    ):
        try:
            with winreg_mod.OpenKey(root, subkey) as key:
                value, _ = winreg_mod.QueryValueEx(key, "Path")
        except OSError:
            continue
        for raw in str(value or "").split(";"):
            part = _clean_windows_path_entry(raw)
            if not part:
                continue
            try:
                expanded = _clean_windows_path_entry(str(expand(part)))
            except OSError:
                expanded = _clean_windows_path_entry(ntpath.expandvars(part))
            if not expanded:
                continue
            norm = _win_norm(expanded)
            if norm and norm not in seen:
                seen.add(norm)
                entries.append(expanded)
    return entries


def _windows_user_bin_dirs(
    home: Path | None = None,
    *,
    environ=None,
    isdir=os.path.isdir,
) -> list[str]:
    """Existing standard per-user bin folders on Windows."""
    env = os.environ if environ is None else environ
    if home is not None:
        base: Path | None = home
    elif os.name == "nt":
        base = _safe_home()
    elif env.get("USERPROFILE"):
        base = Path(env["USERPROFILE"])
    else:
        base = None

    candidates: list[str] = []
    if base is not None:
        candidates.append(str(base / ".local" / "bin"))
    appdata = str(env.get("APPDATA") or "").strip()
    if appdata:
        candidates.append(ntpath.join(appdata, "npm") if os.name != "nt" else str(Path(appdata) / "npm"))
    elif base is not None:
        candidates.append(str(base / "AppData" / "Roaming" / "npm"))
    if base is not None:
        candidates.append(str(base / ".cargo" / "bin"))
        candidates.append(str(base / ".bun" / "bin"))

    out: list[str] = []
    for text in candidates:
        try:
            if isdir(text):
                out.append(text)
        except OSError:
            continue
    return out


def merge_windows_path(
    current: str | None,
    *,
    winreg_mod=None,
    home: Path | None = None,
    environ=None,
    isdir=os.path.isdir,
) -> str:
    """Merge `current` Windows PATH with fresh Registry HKLM+HKCU Path and user bin dirs."""
    parts: list[str] = []
    seen: set[str] = set()

    def add_all(items) -> None:
        for raw in items:
            text = _clean_windows_path_entry(raw)
            if not text:
                continue
            norm = _win_norm(text)
            if norm and norm not in seen:
                seen.add(norm)
                parts.append(text)

    add_all(str(current or "").split(";"))
    add_all(windows_registry_path(winreg_mod=winreg_mod))
    add_all(_windows_user_bin_dirs(home=home, environ=environ, isdir=isdir))
    return ";".join(parts)


def hydrate_user_env(*, timeout: float = DEFAULT_PROBE_TIMEOUT) -> dict[str, str]:
    """Hydrate `os.environ` once at session-host startup.

    Updates `os.environ["PATH"]` with native precedence and sets allowlisted safe
    toolchain/network/certificate/locale variables via setdefault. Returns the dict
    of applied keys and values.
    """
    global _last_refresh
    with _LOCK:
        applied: dict[str, str] = {}
        path_key = _env_path_key()
        if _is_windows():
            merged = merge_windows_path(os.environ.get(path_key, ""))
            if merged:
                os.environ[path_key] = merged
                applied[path_key] = merged
            _last_refresh = time.monotonic()
            return applied

        loaded = _probe_posix_login_env(timeout=timeout)
        merged = merge_posix_path(os.environ.get(path_key), (loaded or {}).get("PATH"))
        if merged:
            os.environ[path_key] = merged
            applied[path_key] = merged
        if loaded:
            for key, value in loaded.items():
                if value and _is_allowed_env_var(key) and key not in os.environ:
                    os.environ[key] = value
                    applied[key] = value
        _last_refresh = time.monotonic()
        return applied


def refresh_user_path(
    min_interval: float = DEFAULT_REFRESH_INTERVAL,
    *,
    force: bool = False,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
) -> str:
    """Refresh `os.environ["PATH"]` in-place from the OS registry or POSIX login shell.

    Throttled to at most once every `min_interval` seconds unless `force=True`, so
    burst lookup misses incur zero steady-state overhead.
    """
    global _last_refresh
    with _LOCK:
        path_key = _env_path_key()
        now = time.monotonic()
        if not force and _last_refresh is not None and (now - _last_refresh) < min_interval:
            return os.environ.get(path_key, "")
        if _is_windows():
            merged = merge_windows_path(os.environ.get(path_key, ""))
        else:
            loaded = _probe_posix_login_env(timeout=timeout)
            merged = merge_posix_path(os.environ.get(path_key), (loaded or {}).get("PATH"))
        if merged:
            os.environ[path_key] = merged
        _last_refresh = time.monotonic()
        return os.environ.get(path_key, "")


def which(executable: str, *, path: str | None = None, refresh: bool = True) -> str | None:
    """Locate `executable` via `shutil.which`, refreshing `PATH` once on miss.

    Skips shell/registry probing whenever `path` is explicitly given, `refresh=False`,
    or `shutil.which` has been monkeypatched (preserving unit-test isolation).
    """
    if not executable:
        return None
    found = shutil.which(executable, path=path) if path is not None else shutil.which(executable)
    if found is not None:
        return found
    if not refresh or path is not None or shutil.which is not _SHUTIL_WHICH:
        return None
    refresh_user_path()
    return shutil.which(executable)


def terminal_path(new: bool = True) -> list[str]:
    """The PATH folders a terminal searches in order.

    When `new=False`, returns this process's current PATH entries. When `new=True`,
    returns what a newly opened terminal sees: Windows System + User registry Path on
    Windows, or the refreshed POSIX login-shell / system PATH on macOS and Linux.
    """
    sep = _path_sep()
    path_key = _env_path_key()
    current = [part for part in os.environ.get(path_key, "").split(sep) if part.strip()]
    if not new:
        return current
    if _is_windows():
        reg = windows_registry_path()
        return reg or current
    refreshed = refresh_user_path()
    return [part for part in refreshed.split(sep) if part.strip()] or current
