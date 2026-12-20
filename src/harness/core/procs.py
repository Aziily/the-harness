"""Processes and locks on this computer, one way for every package: whether a process runs
(pid_alive), a lock on a file across processes and threads (file_lock), a detached process (start_detached).

Standard library only.
"""

import contextlib
import functools
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time

# Linux kernels have private temporary directories and share this directory for file locks.
SHARED_LOCK_DIR = os.path.join("/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir(),
                               "harness-locks")


# GetExitCodeProcess's code of a process that has not exited (Windows).
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_WIN32_CREATE_NO_WINDOW = 0x08000000
_WIN32_CREATE_NEW_PROCESS_GROUP = 0x00000200
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_LIBRARY_INJECTION = ("LD_PRELOAD", "LD_AUDIT", "DYLD_INSERT_LIBRARIES")

# Non-interactive fail-fast defaults for headless agent and tool subprocesses so Git,
# Git Credential Manager, pagers, and SSH abort immediately instead of hanging forever
# on an invisible TTY or GUI prompt. Already-cached credentials (Credential Manager
# tokens, `gh auth setup-git`, loaded `ssh-agent` keys) continue to work normally.
NONINTERACTIVE_SUBPROCESS_ENV: dict[str, str] = {
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "never",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "GH_PAGER": "cat",
    "SSH_ASKPASS_REQUIRE": "never",
}


def noninteractive_environment(environment=None, *, force: bool = True, overrides=None) -> dict[str, str]:
    """Return a child-process environment with non-interactive fail-fast defaults.

    Starts from `os.environ` when `environment` is None (or a copy of `environment`).
    When `force` is True (the default), `NONINTERACTIVE_SUBPROCESS_ENV` overrides ambient
    interactive defaults such as `PAGER=less` or `GCM_INTERACTIVE=auto`; when `force` is
    False, existing keys in `environment` are preserved. Explicit `overrides` always win.
    """
    result = dict(os.environ if environment is None else environment)
    if force:
        if os.name == "nt":
            targets = {k.upper() for k in NONINTERACTIVE_SUBPROCESS_ENV}
            for existing in [k for k in result if k.upper() in targets]:
                del result[existing]
        result.update(NONINTERACTIVE_SUBPROCESS_ENV)
    else:
        present = {k.upper() for k in result} if os.name == "nt" else set(result)
        for key, value in NONINTERACTIVE_SUBPROCESS_ENV.items():
            probe = key.upper() if os.name == "nt" else key
            if probe not in present:
                result[key] = value
                present.add(probe)
    if overrides:
        if os.name == "nt":
            ov_targets = {k.upper() for k in overrides}
            for existing in [k for k in result if k.upper() in ov_targets]:
                del result[existing]
        result.update(overrides)
    return result


def service_environment(environment=None, log=None) -> dict:
    """Copy the environment for a service or installer, dropping inherited library injection.

    Keep library search paths and let the caller apply explicit service settings on top.
    Report only the removed names. Worker launchers keep their run environment.
    """
    result = dict(os.environ if environment is None else environment)
    removed = [name for name in _LIBRARY_INJECTION if name in result]
    for name in removed:
        del result[name]
    if removed and log is not None:
        log("Removed inherited library injection: " + ", ".join(removed))
    return result


def responsible_process_path(pid: int) -> str | None:
    """The executable macOS holds responsible for process `pid`, when it can be identified."""
    if sys.platform != "darwin" or type(pid) is not int or not 0 < pid < 2**31:
        return None
    try:
        import ctypes

        system = ctypes.CDLL(None)
        responsible_for = system.responsibility_get_pid_responsible_for_pid
        responsible_for.argtypes, responsible_for.restype = [ctypes.c_int], ctypes.c_int
        owner = responsible_for(pid)
        if owner <= 0:
            return None
        proc_pidpath = system.proc_pidpath
        proc_pidpath.argtypes, proc_pidpath.restype = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32], ctypes.c_int
        path = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
        if proc_pidpath(owner, path, len(path)) > 0:
            return os.fsdecode(path.value)
    except (AttributeError, ImportError, OSError):
        pass  # The responsibility API is private and may be unavailable.
    return None


def pid_alive(pid, *, reap: bool = False) -> bool:
    """Whether process `pid` runs on this computer. A process we may not query runs (access
    denied means it exists); this process runs; a zombie (exited, not yet reaped) does not,
    and with `reap` an exited child of this process is reaped. It never signals the process
    (os.kill(pid, 0) would send CTRL_C_EVENT on Windows)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.GetLastError() == _ERROR_ACCESS_DENIED
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    if reap:
        try:
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                return False
        except ChildProcessError:
            pass  # not our child
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if sys.platform == "darwin":
        state = _mac_state(pid)
        return state is None or state not in (0, _MAC_ZOMBIE)
    try:
        return Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split(") ", 1)[1][:1] != "Z"
    except (OSError, IndexError):
        return True  # no /proc: it answered the signal check


# macOS has no /proc: sysctl's kinfo_proc of one process (CTL_KERN, KERN_PROC, KERN_PROC_PID)
# holds its state, kp_proc.p_stat, at byte 36 of 648 (sys/sysctl.h, sys/proc.h: 5 a zombie).
_MAC_PROCESS = (1, 14, 1)
_MAC_INFO_SIZE = 648
_MAC_STATE_AT = 36
_MAC_ZOMBIE = 5


@functools.cache
def _mac_sysctl():
    """libc's sysctl, or None where it cannot be loaded (a program kernel refuses ctypes)."""
    try:
        import ctypes

        function = ctypes.CDLL(None, use_errno=True).sysctl
        function.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                             ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
        function.restype = ctypes.c_int
        return function
    except Exception:
        return None


def _mac_state(pid: int) -> int | None:
    """The state macOS keeps for process `pid` (kp_proc.p_stat: 2 runs, 5 a zombie), 0 when
    it has no such process, None when it does not say."""
    import ctypes

    sysctl = _mac_sysctl()
    if sysctl is None:
        return None
    names = (ctypes.c_int * 4)(*_MAC_PROCESS, pid)
    info = ctypes.create_string_buffer(_MAC_INFO_SIZE)
    size = ctypes.c_size_t(_MAC_INFO_SIZE)
    if sysctl(names, 4, info, ctypes.byref(size), None, 0) != 0:
        return None
    if size.value == 0:
        return 0
    return info.raw[_MAC_STATE_AT] if size.value == _MAC_INFO_SIZE else None


def _open(path: Path, mode):
    """A descriptor of the lock file, created when missing (with `mode`'s permission bits,
    whatever the umask); read-only when another account's file cannot be opened for writing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = getattr(os, "O_BINARY", 0)
    if path.parent == Path(SHARED_LOCK_DIR):
        flags |= getattr(os, "O_NOFOLLOW", 0)
    for _ in range(10):
        # An existing file is opened without O_CREAT: in a sticky directory the kernel refuses
        # O_CREAT on another account's file (fs.protected_regular), even one that exists.
        try:
            return os.open(path, os.O_RDWR | flags)
        except PermissionError:
            return os.open(path, os.O_RDONLY | flags)
        except FileNotFoundError:
            pass
        try:
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | flags, 0o666 if mode is None else mode)
        except FileExistsError:
            continue  # another process created it in between (or a dangling symlink)
        if mode is not None and hasattr(os, "fchmod"):
            with contextlib.suppress(OSError):
                os.fchmod(descriptor, mode)
        return descriptor
    raise OSError(f"cannot open or create the lock file {path}")


def _try(descriptor) -> bool:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(descriptor) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        with contextlib.suppress(OSError):
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(descriptor, fcntl.LOCK_UN)


@contextlib.contextmanager
def file_lock(path, *, blocking: bool = True, timeout: float | None = None, mode: int | None = None):
    """Hold an exclusive lock on the file at `path` while the block runs, across the
    processes and threads of this computer: fcntl.flock on POSIX, a lock on the file's first
    byte on Windows. The file is created when missing (`mode`: its permission bits). It waits
    for the lock, at most `timeout` seconds (then TimeoutError); without `blocking` it raises
    BlockingIOError at once when another holds it. The system releases the lock when its
    process ends, so a holder that died never leaves it behind."""
    descriptor = _open(Path(path), mode)
    try:
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        if blocking and deadline is None and sys.platform != "win32":
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX)
        else:
            while not _try(descriptor):
                if not blocking:
                    raise BlockingIOError(f"{path} is locked by another process")
                if deadline is not None and time.monotonic() > deadline:
                    raise TimeoutError(f"{path} stayed locked for {timeout} s")
                time.sleep(0.05)
        try:
            yield
        finally:
            _unlock(descriptor)
    finally:
        os.close(descriptor)


def hidden_window_kwargs(*, new_process_group: bool = False) -> dict[str, int]:
    """Return subprocess keyword arguments that suppress console windows on Windows.

    On Windows (`os.name == "nt"`), returns `{"creationflags": CREATE_NO_WINDOW}` (OR'd
    with `CREATE_NEW_PROCESS_GROUP` when `new_process_group=True`). On POSIX, returns `{}`
    so callers keep full control over `start_new_session` and process groups.
    """
    if os.name != "nt":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", _WIN32_CREATE_NO_WINDOW)
    if new_process_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", _WIN32_CREATE_NEW_PROCESS_GROUP)
    return {"creationflags": flags}


def start_detached(command, *, log: Path | None = None, popen=None, **options) -> subprocess.Popen:
    """`command` in a session (Windows: a process group, no window) of its own, its output appended to `log`."""
    detached = (hidden_window_kwargs(new_process_group=True)
                if os.name == "nt" else {"start_new_session": True})
    with open(log, "ab") if log is not None else contextlib.nullcontext(subprocess.DEVNULL) as out:
        return (popen or subprocess.Popen)(command, **{"stdin": subprocess.DEVNULL, "close_fds": True, "stdout": out,
                                                       "stderr": subprocess.DEVNULL if log is None else subprocess.STDOUT,
                                                       **detached, **options})


@functools.cache
def _win32_kernel32():
    """Private kernel32 WinDLL binding with explicit 64-bit-safe HANDLE prototypes."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, wintypes.INT, wintypes.LPVOID, wintypes.DWORD]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _attach_windows_job(process: subprocess.Popen) -> int | None:
    """Assign `process` to a new Win32 Job Object configured with KILL_ON_JOB_CLOSE.

    Returns the job HANDLE as an int, or None if job creation/assignment fails so the caller
    can fall back to `taskkill /F /T`.
    """
    handle = getattr(process, "_handle", None)
    if not handle:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _BasicLimitInfo(ctypes.Structure):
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

        class _ExtendedLimitInfo(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimitInfo),
                ("IoInfo", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = _win32_kernel32()
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        try:
            limits = _ExtendedLimitInfo()
            limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(
                wintypes.HANDLE(job),
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
            ):
                kernel32.CloseHandle(wintypes.HANDLE(job))
                return None
            if not kernel32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(int(handle))):
                kernel32.CloseHandle(wintypes.HANDLE(job))
                return None
            return int(job)
        except Exception:
            kernel32.CloseHandle(wintypes.HANDLE(job))
            return None
    except Exception:
        return None


def _terminate_windows_job(job: int, *, terminate: bool = True) -> None:
    """Terminate (optional) and close a Win32 Job Object handle safely."""
    try:
        from ctypes import wintypes

        kernel32 = _win32_kernel32()
        handle = wintypes.HANDLE(job)
        try:
            if terminate:
                kernel32.TerminateJobObject(handle, 1)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        pass


class ProcessTree:
    """Track a child process and all of its descendants for reliable cleanup on kill or close.

    - POSIX: assumes the child was spawned with `start_new_session=True` (`pgid == process.pid`)
      and reaps the whole process group via `os.killpg` even after the leader exits or crashes.
    - Windows: assigns the child to a Win32 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`)
      so `terminate()` kills the child and every surviving descendant (including orphans after
      a clean or crashed exit), falling back to `taskkill /F /T` if job assignment failed.

    Lifecycle invariants:
    - Callers must retain the `ProcessTree` instance for the full lifetime of the child process.
      Closing or garbage-collecting it closes the Win32 Job handle, which terminates all
      processes in the job via `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`.
    - On Windows, graceful shutdown is initiated at the application layer first (for example,
      closing a `stdin` sentinel pipe or sending an HTTP stop request and waiting with a bounded
      timeout) before calling `terminate()`.
    """

    def __init__(self, process: subprocess.Popen, *, own_process_group: bool = True):
        self._process = process
        self._pid = int(process.pid)
        self._own_process_group = bool(own_process_group)
        self._lock = threading.Lock()
        self._job = _attach_windows_job(process) if os.name == "nt" else None

    def terminate(self, *, force: bool = True, grace: float = 0.5) -> None:
        """Terminate the tracked process tree.

        When `force=True` (kill), terminates immediately (`SIGKILL` on POSIX, `TerminateJobObject`
        or `taskkill /F /T` on Windows). When `force=False` (post-close orphan sweep), sends
        `SIGTERM` then escalates to `SIGKILL` after `grace` on POSIX (instant no-op when no
        survivors exist), and terminates/closes the Win32 Job Object on Windows without an
        implicit sleep (callers should perform any application-level graceful wait beforehand).
        """
        if os.name == "nt":
            with self._lock:
                job = self._job
                self._job = None
            if job is not None:
                _terminate_windows_job(job, terminate=True)
                if self._process.poll() is None:
                    try:
                        self._process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(OSError):
                            self._process.kill()
                        with contextlib.suppress(OSError):
                            self._process.wait()
                return
            if self._process.poll() is None:
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(self._pid)],
                        capture_output=True,
                        timeout=5,
                        check=False,
                        **hidden_window_kwargs(),
                    )
                if self._process.poll() is None:
                    with contextlib.suppress(OSError):
                        self._process.kill()
                    with contextlib.suppress(OSError):
                        self._process.wait()
            return

        with self._lock:
            can_killpg = (
                self._own_process_group
                and self._pid > 0
                and hasattr(os, "killpg")
                and (not hasattr(os, "getpgrp") or self._pid != os.getpgrp())
            )
            if force:
                if can_killpg:
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(self._pid, signal.SIGKILL)
                if self._process.poll() is None:
                    with contextlib.suppress(OSError):
                        self._process.kill()
                    with contextlib.suppress(OSError):
                        self._process.wait()
                return

            if can_killpg:
                try:
                    os.killpg(self._pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    if self._process.poll() is None:
                        with contextlib.suppress(OSError):
                            self._process.terminate()
                        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                            self._process.wait(timeout=max(0.0, float(grace)))
                    return
                deadline = time.monotonic() + max(0.0, float(grace))
                while time.monotonic() < deadline:
                    self._process.poll()
                    try:
                        os.killpg(self._pid, 0)
                    except (ProcessLookupError, PermissionError, OSError):
                        return
                    time.sleep(min(0.025, max(0.0, deadline - time.monotonic())))
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(self._pid, signal.SIGKILL)
                if self._process.poll() is None:
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        self._process.wait(timeout=2.0)

    def close(self) -> None:
        """Release any held OS handle (closing the Win32 Job Object also kills any survivors)."""
        with self._lock:
            job = self._job
            self._job = None
        if job is not None:
            _terminate_windows_job(job, terminate=False)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
