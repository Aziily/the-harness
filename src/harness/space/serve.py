"""Serve a space a package provides: `python -m harness.space.serve NAME [ARGUMENTS]`.

A package declares a space it serves in `spaces/<NAME>.toml`: `line` (what it is) and `entry`
("module:function", called with the remaining arguments). The function runs the space (on the
Agent Space Protocol SDK's space skeleton) until it closes; the address it prints is where a
conversation enters it (`--workspace space --space ADDRESS`).
"""

import _thread
import contextlib
import errno
import importlib
import os
import sys
import threading
import tomllib

# Internal opt-in environment flag set by SpacePlace so served spaces exit cleanly when
# their parent closes stdin or dies, without modifying individual channel CLI flags.
WATCH_STDIN_ENV = "HARNESS_SPACE_WATCH_STDIN"
_WATCH_STDIN_FALLBACK_SECONDS = 2.0


def _uses_stdio_transport(args: list[str]) -> bool:
    """Return True when `--listen stdio` / `--listen=stdio` is active in space arguments."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break
        if arg == "--listen" and i + 1 < len(args):
            if args[i + 1].strip().lower() == "stdio":
                return True
            i += 2
            continue
        if arg.startswith("--listen="):
            if arg.split("=", 1)[1].strip().lower() == "stdio":
                return True
        i += 1
    return False


def _is_broken_pipe(error: BaseException) -> bool:
    """Return True for BrokenPipeError or Windows/POSIX broken-pipe OSError."""
    if isinstance(error, BrokenPipeError):
        return True
    if isinstance(error, OSError):
        if error.errno == errno.EPIPE:
            return True
        if os.name == "nt" and error.errno == errno.EINVAL and getattr(error, "filename", None) is None:
            return True
    return False


def _silence_broken_stdout() -> None:
    """Redirect a broken stdout to os.devnull so CPython shutdown does not emit
    'Exception ignored' or override the exit code with 120."""
    stdout = sys.stdout
    if stdout is None or getattr(stdout, "closed", False):
        return
    try:
        stdout.flush()
    except (BrokenPipeError, OSError):
        with contextlib.suppress(OSError):
            sys.stdout = open(os.devnull, "w", encoding="utf-8")


def provided() -> dict:
    """{name: (package, declaration)} of the spaces the enabled packages serve."""
    from harness.paths import packages

    found = {}
    for package in packages():   # a checkout's packages and the installed, enabled ones
        for name in package.provides.get("spaces", ()):
            path = package.path / "spaces" / f"{name}.toml"
            with path.open("rb") as handle:
                found[name] = (package, tomllib.load(handle))
    return found


def _start_stdin_watcher(
    *,
    stdin_eof: threading.Event,
    exiting: threading.Event,
    stop_lock: threading.Lock,
    set_timer,
    hard_exit: bool,
) -> threading.Thread | None:
    """Watch raw stdin fd for EOF and wake the main thread when the parent disappears."""
    stdin_fd = None
    if sys.stdin is not None:
        try:
            stdin_fd = sys.stdin.fileno()
        except (AttributeError, OSError, ValueError):
            stdin_fd = None
    stdin_stream = None if stdin_fd is not None else getattr(sys.stdin, "buffer", sys.stdin)
    if stdin_fd is None and stdin_stream is None:
        return None

    def watch_stdin() -> None:
        # Read the raw OS fd instead of BufferedReader so a blocked daemon thread
        # never holds BufferedReader's lock during interpreter shutdown.
        if stdin_fd is not None:
            try:
                while os.read(stdin_fd, 4096):
                    pass
            except OSError:
                pass
        elif stdin_stream is not None:
            try:
                while stdin_stream.read(4096):
                    pass
            except (OSError, ValueError):
                pass
        with stop_lock:
            if exiting.is_set():
                return
            stdin_eof.set()
            with contextlib.suppress(Exception):
                _thread.interrupt_main()
            if hard_exit:
                timer = threading.Timer(_WATCH_STDIN_FALLBACK_SECONDS, os._exit, args=(0,))
                timer.daemon = True
                timer.start()
                set_timer(timer)

    thread = threading.Thread(target=watch_stdin, name="space-stdin-watch", daemon=True)
    thread.start()
    return thread


def main(argv=None, *, _hard_exit: bool = False) -> int:
    # Always pop at entry so grandchildren never inherit the watcher opt-in flag.
    raw_watch = os.environ.pop(WATCH_STDIN_ENV, "")
    watch_stdin = raw_watch.strip().lower() in ("1", "true", "yes", "on")

    argv = list(sys.argv[1:] if argv is None else argv)
    from harness.packages import activate

    activate()
    spaces = {name: d for name, (_, d) in provided().items() if d.get("entry")}
    if not argv or argv[0] in ("-h", "--help"):
        print("python -m harness.space.serve NAME [ARGUMENTS]: the spaces installed packages serve:")
        for name, declaration in sorted(spaces.items()):
            print(f"  {name:<12} {declaration.get('line', '')}")
        return 0 if argv else 2
    name, rest = argv[0], argv[1:]
    if name not in spaces:
        print(f"no installed package serves a space {name!r}; there are {', '.join(sorted(spaces)) or 'none'}",
              file=sys.stderr)
        return 2

    module, function = spaces[name]["entry"].split(":", 1)
    entry = getattr(importlib.import_module(module), function)

    stdin_eof = threading.Event()
    exiting = threading.Event()
    stop_lock = threading.Lock()
    force_timer: list[threading.Timer | None] = [None]

    if watch_stdin and not _uses_stdio_transport(rest):
        _start_stdin_watcher(
            stdin_eof=stdin_eof,
            exiting=exiting,
            stop_lock=stop_lock,
            set_timer=lambda timer: force_timer.__setitem__(0, timer),
            hard_exit=_hard_exit,
        )

    try:
        return int(entry(rest) or 0)
    except KeyboardInterrupt:
        if stdin_eof.is_set():
            return 0
        raise
    except (BrokenPipeError, OSError) as error:
        if _is_broken_pipe(error):
            _silence_broken_stdout()
            return 1
        raise
    except SystemExit:
        _silence_broken_stdout()
        raise
    finally:
        with stop_lock:
            exiting.set()
            if force_timer[0] is not None:
                force_timer[0].cancel()


if __name__ == "__main__":
    code = main(_hard_exit=True)
    _silence_broken_stdout()
    raise SystemExit(code)
