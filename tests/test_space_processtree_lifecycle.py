"""Regression and contract tests for ProcessTree SDK export, SpacePlace lifecycle,
and harness.space.serve stdin-EOF / broken-pipe teardown (Issue #829 Phase 1)."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for rel in ("src", "packages/agent", "tests"):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

from harness.core import procs
from harness.core.procs import ProcessTree, pid_alive
import harness.sdk as sdk
from harness.space import serve as serve_mod
from harness_agent.places.places import SpacePlace


def _force_kill_pid(pid: int) -> None:
    if not pid or pid <= 0 or not pid_alive(pid):
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            timeout=5,
            check=False,
            **procs.hidden_window_kwargs(),
        )
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _wait_until(predicate, timeout: float = 8.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _wait_for_pid_file(path: Path, timeout: float = 8.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            raw = path.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                return int(raw)
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for PID in {path}")


def _run_serve_with_dummy(
    tmp: str,
    entry_code: str,
    *,
    extra_args: list[str] | None = None,
    env_overrides: dict[str, str] | None = None,
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    fallback_seconds: float | None = None,
) -> subprocess.Popen:
    """Spawn a real Python child invoking harness.space.serve.main(_hard_exit=True)
    with a patched local dummy space entry."""
    mod_path = Path(tmp) / "dummy_space_entry.py"
    mod_path.write_text(entry_code, encoding="utf-8")
    runner = Path(tmp) / "run_serve.py"
    fallback_patch = (
        f"serve._WATCH_STDIN_FALLBACK_SECONDS = {fallback_seconds!r}\n"
        if fallback_seconds is not None
        else ""
    )
    runner.write_text(
        (
            "import sys\n"
            "from harness.space import serve\n"
            f"{fallback_patch}"
            "serve.provided = lambda: {'dummy': (None, {'entry': 'dummy_space_entry:main', 'line': 'dummy'})}\n"
            "code = serve.main(sys.argv[1:], _hard_exit=True)\n"
            "serve._silence_broken_stdout()\n"
            "raise SystemExit(code)\n"
        ),
        encoding="utf-8",
    )
    env = dict(os.environ)
    pp = [str(ROOT / "src"), tmp]
    if env.get("PYTHONPATH"):
        pp.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pp)
    if env_overrides:
        env.update(env_overrides)
    cmd = [sys.executable, str(runner), "dummy", *(extra_args or [])]
    return subprocess.Popen(
        cmd,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        env=env,
        **procs.hidden_window_kwargs(),
    )


class SdkProcessTreeExportTests(unittest.TestCase):
    def test_sdk_exports_process_tree_ssot(self):
        self.assertIs(sdk.ProcessTree, ProcessTree)
        self.assertIn("ProcessTree", sdk.__all__)
        self.assertIn("ProcessTree", sdk.__doc__ or "")


class SpaceServeContractTests(unittest.TestCase):
    def test_uses_stdio_transport_parsing(self):
        self.assertTrue(serve_mod._uses_stdio_transport(["--listen", "stdio"]))
        self.assertTrue(serve_mod._uses_stdio_transport(["--listen=stdio"]))
        self.assertTrue(serve_mod._uses_stdio_transport(["--owner", "me", "--listen=STDIO"]))
        self.assertFalse(serve_mod._uses_stdio_transport(["--listen", "ws://127.0.0.1:0"]))
        self.assertFalse(serve_mod._uses_stdio_transport(["--listen=ws://127.0.0.1:0"]))
        self.assertFalse(serve_mod._uses_stdio_transport(["--", "--listen", "stdio"]))

    def test_env_flag_is_popped_before_invoking_entry(self):
        seen_env: list[str | None] = []

        def fake_entry(rest):
            seen_env.append(os.environ.get(serve_mod.WATCH_STDIN_ENV))
            return 0

        fake_mod = type("M", (), {"entry": staticmethod(fake_entry)})()
        with mock.patch.dict(os.environ, {serve_mod.WATCH_STDIN_ENV: "1"}), \
             mock.patch.object(serve_mod, "provided", return_value={"demo": (None, {"entry": "fake:entry"})}), \
             mock.patch.object(serve_mod, "_start_stdin_watcher") as start_watcher, \
             mock.patch("harness.packages.activate"), \
             mock.patch("importlib.import_module", return_value=fake_mod):
            rc = serve_mod.main(["demo"])
        self.assertEqual(rc, 0)
        self.assertEqual(seen_env, [None])
        self.assertNotIn(serve_mod.WATCH_STDIN_ENV, os.environ)
        start_watcher.assert_called_once()

    def test_stdio_listen_does_not_start_stdin_watcher(self):
        fake_mod = type("M", (), {"entry": staticmethod(lambda rest: 0)})()
        for args in (["demo", "--listen", "stdio"], ["demo", "--listen=stdio"]):
            with self.subTest(args=args):
                with mock.patch.dict(os.environ, {serve_mod.WATCH_STDIN_ENV: "1"}), \
                     mock.patch.object(serve_mod, "provided", return_value={"demo": (None, {"entry": "fake:entry"})}), \
                     mock.patch.object(serve_mod, "_start_stdin_watcher") as start_watcher, \
                     mock.patch("harness.packages.activate"), \
                     mock.patch("importlib.import_module", return_value=fake_mod):
                    rc = serve_mod.main(args)
                self.assertEqual(rc, 0)
                start_watcher.assert_not_called()

    def test_windows_einval_broken_pipe_returns_1_cleanly(self):
        def raising_entry(_rest):
            raise OSError(errno.EINVAL, "Invalid argument")

        fake_mod = type("M", (), {"entry": staticmethod(raising_entry)})()
        with mock.patch.object(serve_mod.os, "name", "nt"), \
             mock.patch.object(serve_mod, "provided", return_value={"demo": (None, {"entry": "fake:entry"})}), \
             mock.patch.object(serve_mod, "_silence_broken_stdout") as silence_mock, \
             mock.patch("harness.packages.activate"), \
             mock.patch("importlib.import_module", return_value=fake_mod):
            rc = serve_mod.main(["demo"])
        self.assertEqual(rc, 1)
        silence_mock.assert_called_once()

    def test_windows_file_einval_is_not_swallowed_as_broken_pipe(self):
        def raising_entry(_rest):
            raise OSError(errno.EINVAL, "Invalid argument", "bad<>path")

        fake_mod = type("M", (), {"entry": staticmethod(raising_entry)})()
        with mock.patch.object(serve_mod.os, "name", "nt"), \
             mock.patch.object(serve_mod, "provided", return_value={"demo": (None, {"entry": "fake:entry"})}), \
             mock.patch("harness.packages.activate"), \
             mock.patch("importlib.import_module", return_value=fake_mod):
            with self.assertRaises(OSError) as ctx:
                serve_mod.main(["demo"])
        self.assertEqual(ctx.exception.filename, "bad<>path")

    def test_stdin_eof_exits_cleanly_for_non_catching_and_catching_spaces(self):
        cases = [
            (
                "non_catching",
                (
                    "import json, os, time\n"
                    "def main(argv):\n"
                    "    print(json.dumps({'space': 'ws://127.0.0.1:0', 'env': os.environ.get('HARNESS_SPACE_WATCH_STDIN')}), flush=True)\n"
                    "    while True:\n"
                    "        time.sleep(0.05)\n"
                ),
            ),
            (
                "catching_keyboard_interrupt",
                (
                    "import json, os, time\n"
                    "def main(argv):\n"
                    "    print(json.dumps({'space': 'ws://127.0.0.1:0', 'env': os.environ.get('HARNESS_SPACE_WATCH_STDIN')}), flush=True)\n"
                    "    try:\n"
                    "        while True:\n"
                    "            time.sleep(0.05)\n"
                    "    except KeyboardInterrupt:\n"
                    "        return 0\n"
                ),
            ),
        ]
        for label, code in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                proc = _run_serve_with_dummy(
                    tmp,
                    code,
                    env_overrides={serve_mod.WATCH_STDIN_ENV: "1"},
                )
                try:
                    line = proc.stdout.readline()
                    payload = json.loads(line.decode("utf-8"))
                    self.assertIsNone(payload["env"])
                    proc.stdin.close()
                    rc = proc.wait(timeout=5)
                    stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
                    self.assertEqual(rc, 0, f"stderr={stderr_text!r}")
                    self.assertNotIn("Traceback", stderr_text)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None:
                            pipe.close()

    def test_stdin_eof_fallback_timer_exits_when_main_thread_ignores_interrupt(self):
        code = (
            "import json, time\n"
            "def main(argv):\n"
            "    print(json.dumps({'space': 'ws://127.0.0.1:0'}), flush=True)\n"
            "    while True:\n"
            "        try:\n"
            "            time.sleep(0.2)\n"
            "        except KeyboardInterrupt:\n"
            "            pass\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run_serve_with_dummy(
                tmp,
                code,
                env_overrides={serve_mod.WATCH_STDIN_ENV: "1"},
                fallback_seconds=0.25,
            )
            try:
                line = proc.stdout.readline()
                self.assertTrue(line)
                proc.stdin.close()
                rc = proc.wait(timeout=5)
                self.assertEqual(rc, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()

    def test_broken_stdout_pipe_exits_1_without_traceback_or_code_120(self):
        cases = [
            (
                "bubbling_broken_pipe",
                (
                    "import json, sys, time\n"
                    "def main(argv):\n"
                    "    time.sleep(0.2)\n"
                    "    for _ in range(50):\n"
                    "        print(json.dumps({'space': 'ws://127.0.0.1:0'}), flush=True)\n"
                    "        time.sleep(0.02)\n"
                    "    return 0\n"
                ),
            ),
            (
                "system_exit_after_broken_pipe",
                (
                    "import json, sys, time\n"
                    "def main(argv):\n"
                    "    time.sleep(0.2)\n"
                    "    try:\n"
                    "        for _ in range(50):\n"
                    "            print(json.dumps({'space': 'ws://127.0.0.1:0'}), flush=True)\n"
                    "            time.sleep(0.02)\n"
                    "    except OSError:\n"
                    "        raise SystemExit(1)\n"
                    "    return 0\n"
                ),
            ),
        ]
        for label, code in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                proc = _run_serve_with_dummy(tmp, code)
                try:
                    # Close read-end immediately so child hits broken pipe on ready() flush.
                    proc.stdout.close()
                    rc = proc.wait(timeout=5)
                    stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
                    self.assertEqual(rc, 1, f"stderr={stderr_text!r}")
                    self.assertNotEqual(rc, 120)
                    self.assertNotIn("Traceback", stderr_text)
                    self.assertNotIn("Exception ignored", stderr_text)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                    for pipe in (proc.stdin, proc.stderr):
                        if pipe is not None:
                            pipe.close()


class SpacePlaceLifecycleTests(unittest.TestCase):
    def _dummy_serve_cmd(self, tmp: str, *, spawn_grandchild: bool = False, pid_file: Path | None = None) -> list[str]:
        script = Path(tmp) / "fake_space_server.py"
        gc_snippet = ""
        if spawn_grandchild and pid_file is not None:
            gc_snippet = (
                "    gc = subprocess.Popen(\n"
                "        [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
                "        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                "    )\n"
                f"    Path({str(pid_file)!r}).write_text(str(gc.pid), encoding='utf-8')\n"
            )
        script.write_text(
            (
                "import json, os, subprocess, sys, time\n"
                "from pathlib import Path\n"
                "def main(argv):\n"
                f"{gc_snippet}"
                "    print(json.dumps({'space': 'ws://127.0.0.1:0'}), flush=True)\n"
                "    while True:\n"
                "        time.sleep(0.05)\n"
                "if __name__ == '__main__':\n"
                "    from harness.space import serve\n"
                "    serve.provided = lambda: {'fake': (None, {'entry': 'fake_space_server:main', 'line': 'fake'})}\n"
                "    raise SystemExit(serve.main(['fake'], _hard_exit=True))\n"
            ),
            encoding="utf-8",
        )
        return [sys.executable, str(script)]

    def test_serve_closes_parent_stderr_handle_keeps_stdout_open_and_reaps_descendants(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "grandchild.pid"
            cmd = self._dummy_serve_cmd(tmp, spawn_grandchild=True, pid_file=pid_file)
            place = SpacePlace(
                {"id": "demo", "kind": "space", "serve": ["fake"]},
                lambda *_args: None,
                folder=tmp,
            )
            place._child_grace = 1.0

            opened_logs = []
            real_open = Path.open
            real_popen = subprocess.Popen

            def tracking_open(self_path, *args, **kwargs):
                handle = real_open(self_path, *args, **kwargs)
                if self_path.name == "place-demo.log":
                    opened_logs.append(handle)
                return handle

            def redirecting_popen(popen_args, *args, **kwargs):
                env = dict(kwargs.get("env") or os.environ)
                pp = [str(ROOT / "src"), tmp]
                if env.get("PYTHONPATH"):
                    pp.append(env["PYTHONPATH"])
                env["PYTHONPATH"] = os.pathsep.join(pp)
                kwargs["env"] = env
                return real_popen(cmd, *args, **kwargs)

            gc_pid = 0
            try:
                with mock.patch.object(Path, "open", tracking_open), \
                     mock.patch.object(subprocess, "Popen", side_effect=redirecting_popen):
                    address = place._serve()
                self.assertEqual(address, "ws://127.0.0.1:0")
                self.assertEqual(len(opened_logs), 1)
                self.assertTrue(opened_logs[0].closed, "Parent stderr log handle must be closed immediately after spawn")
                self.assertIsNotNone(place.child)
                self.assertIsNotNone(place.child.stdin)
                self.assertIsNotNone(place.child.stdout)
                self.assertFalse(place.child.stdout.closed, "child.stdout must remain open after ready handshake")
                self.assertIsInstance(place._child_tree, ProcessTree)

                child_pid = place.child.pid
                gc_pid = _wait_for_pid_file(pid_file)
                self.assertTrue(pid_alive(child_pid))
                self.assertTrue(pid_alive(gc_pid))

                place.close()
                self.assertTrue(_wait_until(lambda: not pid_alive(child_pid), timeout=5.0))
                self.assertTrue(_wait_until(lambda: not pid_alive(gc_pid), timeout=5.0))
            finally:
                place.close()
                _force_kill_pid(gc_pid)

    def test_serve_cleans_up_child_when_process_tree_init_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            cmd = self._dummy_serve_cmd(tmp)
            place = SpacePlace(
                {"id": "ptfail", "kind": "space", "serve": ["fake"]},
                lambda *_args: None,
                folder=tmp,
            )
            place._child_grace = 0.5
            real_popen = subprocess.Popen
            spawned: list[subprocess.Popen] = []

            def redirecting_popen(_popen_args, *args, **kwargs):
                env = dict(kwargs.get("env") or os.environ)
                pp = [str(ROOT / "src"), tmp]
                if env.get("PYTHONPATH"):
                    pp.append(env["PYTHONPATH"])
                env["PYTHONPATH"] = os.pathsep.join(pp)
                kwargs["env"] = env
                proc = real_popen(cmd, *args, **kwargs)
                spawned.append(proc)
                return proc

            try:
                with mock.patch.object(subprocess, "Popen", side_effect=redirecting_popen), \
                     mock.patch.object(sdk, "ProcessTree", side_effect=RuntimeError("job init failed")):
                    with self.assertRaisesRegex(RuntimeError, "job init failed"):
                        place._serve()
                self.assertEqual(len(spawned), 1)
                self.assertTrue(_wait_until(lambda: not pid_alive(spawned[0].pid), timeout=5.0))
                self.assertTrue(spawned[0].stdout.closed)
                self.assertIsNone(place.child)
            finally:
                for proc in spawned:
                    _force_kill_pid(proc.pid)

    def test_close_during_enter_stops_and_reaps_spawned_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            cmd = self._dummy_serve_cmd(tmp)
            place = SpacePlace(
                {"id": "race", "kind": "space", "serve": ["fake"]},
                lambda *_args: None,
                folder=tmp,
                retry=0.2,
            )
            place._child_grace = 1.0
            real_popen = subprocess.Popen
            connect_started = threading.Event()
            allow_connect_return = threading.Event()
            closed_env = threading.Event()

            class FakeEnv:
                presence = "p1"
                connected = True

                def on_connection(self, _cb):
                    pass

                def listen(self, _cb, after=None):
                    pass

                def on_outcome(self, _cb):
                    pass

                def close(self):
                    closed_env.set()

            def redirecting_popen(_popen_args, *args, **kwargs):
                env = dict(kwargs.get("env") or os.environ)
                pp = [str(ROOT / "src"), tmp]
                if env.get("PYTHONPATH"):
                    pp.append(env["PYTHONPATH"])
                env["PYTHONPATH"] = os.pathsep.join(pp)
                kwargs["env"] = env
                return real_popen(cmd, *args, **kwargs)

            def blocking_connect(*_args, **_kwargs):
                connect_started.set()
                allow_connect_return.wait(timeout=5.0)
                return FakeEnv()

            child_pid = 0
            try:
                with mock.patch.object(subprocess, "Popen", side_effect=redirecting_popen), \
                     mock.patch.object(sdk.SpaceEnvironment, "connect", side_effect=blocking_connect):
                    place.start()
                    self.assertTrue(connect_started.wait(timeout=8.0))
                    self.assertIsNotNone(place.child)
                    child_pid = place.child.pid
                    self.assertTrue(pid_alive(child_pid))

                    # Simulate close() racing before self.environment is published.
                    with place._lock:
                        place._stop.set()
                    allow_connect_return.set()

                    self.assertTrue(closed_env.wait(timeout=5.0))
                    self.assertTrue(
                        _wait_until(lambda: not pid_alive(child_pid), timeout=5.0),
                        f"Child PID {child_pid} leaked when close() raced with _enter()",
                    )
            finally:
                allow_connect_return.set()
                place.close()
                _force_kill_pid(child_pid)

    def test_parent_crash_leaves_no_orphan_space_or_grandchild(self):
        """When the parent host crashes abruptly (os._exit), ProcessTree + stdin EOF
        reap both the served space child and its descendant."""
        with tempfile.TemporaryDirectory() as tmp:
            child_pid_file = Path(tmp) / "space_child.pid"
            gc_pid_file = Path(tmp) / "space_gc.pid"
            parent_script = Path(tmp) / "crashing_parent.py"
            space_script = Path(tmp) / "space_with_gc.py"

            space_script.write_text(
                (
                    "import json, os, subprocess, sys, time\n"
                    "from pathlib import Path\n"
                    "def main(argv):\n"
                    f"    Path({str(child_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                    "    gc = subprocess.Popen(\n"
                    "        [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
                    "        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                    "    )\n"
                    f"    Path({str(gc_pid_file)!r}).write_text(str(gc.pid), encoding='utf-8')\n"
                    "    print(json.dumps({'space': 'ws://127.0.0.1:0'}), flush=True)\n"
                    "    while True:\n"
                    "        time.sleep(0.05)\n"
                    "if __name__ == '__main__':\n"
                    "    from harness.space import serve\n"
                    "    serve.provided = lambda: {'crashdemo': (None, {'entry': 'space_with_gc:main', 'line': 'crash'})}\n"
                    "    raise SystemExit(serve.main(['crashdemo'], _hard_exit=True))\n"
                ),
                encoding="utf-8",
            )
            parent_script.write_text(
                (
                    "import os, subprocess, sys, time\n"
                    "from pathlib import Path\n"
                    "from harness.sdk import ProcessTree, hidden_window_kwargs\n"
                    "spawn_kwargs = hidden_window_kwargs() if os.name == 'nt' else {'start_new_session': True}\n"
                    "env = {**os.environ, 'HARNESS_SPACE_WATCH_STDIN': '1'}\n"
                    f"child = subprocess.Popen([sys.executable, {str(space_script)!r}], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, **spawn_kwargs)\n"
                    "tree = ProcessTree(child)\n"
                    "line = child.stdout.readline()\n"
                    "assert line\n"
                    "# Wait until grandchild PID file exists, then crash abruptly.\n"
                    "deadline = time.monotonic() + 8.0\n"
                    f"while not Path({str(gc_pid_file)!r}).is_file() and time.monotonic() < deadline:\n"
                    "    time.sleep(0.05)\n"
                    "os._exit(9)\n"
                ),
                encoding="utf-8",
            )

            env = dict(os.environ)
            pp = [str(ROOT / "src"), tmp]
            if env.get("PYTHONPATH"):
                pp.append(env["PYTHONPATH"])
            env["PYTHONPATH"] = os.pathsep.join(pp)

            parent = subprocess.Popen(
                [sys.executable, str(parent_script)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=env,
                **procs.hidden_window_kwargs(),
            )
            child_pid = 0
            gc_pid = 0
            try:
                rc = parent.wait(timeout=12)
                self.assertEqual(rc, 9)
                child_pid = _wait_for_pid_file(child_pid_file)
                gc_pid = _wait_for_pid_file(gc_pid_file)
                self.assertTrue(
                    _wait_until(lambda: not pid_alive(child_pid), timeout=5.0),
                    f"Space child PID {child_pid} survived parent crash",
                )
                if os.name == "nt":
                    # On Windows, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE reaps the entire tree when parent dies.
                    self.assertTrue(
                        _wait_until(lambda: not pid_alive(gc_pid), timeout=5.0),
                        f"Grandchild PID {gc_pid} survived parent crash on Windows",
                    )
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)
                if parent.stderr is not None:
                    parent.stderr.close()
                _force_kill_pid(child_pid)
                _force_kill_pid(gc_pid)


if __name__ == "__main__":
    unittest.main()
