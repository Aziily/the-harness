"""Offline regression tests for ExternalAgent process-tree lifecycle (#829 Phase 2)."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from harness.core.procs import pid_alive
from harness_external_agents.agents import ExternalAgent


def _wait_for_pid_file(path: Path, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
            if text.isdigit():
                return int(text)
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for PID file {path}")


def _wait_pid_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)


class _DummyExternalAgent(ExternalAgent):
    kind = "dummy-ext"
    program = "dummy-ext"
    install = "n/a"

    def __init__(self, task: str, directory: Path, argv_cmd: list[str], *, ready_event: threading.Event | None = None):
        super().__init__(task, directory, budget={"calls": 5, "seconds": 30})
        self._argv_cmd = list(argv_cmd)
        self._ready_event = ready_event

    def command(self) -> list[str]:
        return list(self._argv_cmd)

    def argv(self, executable: list[str]) -> list[str]:
        return list(executable)

    def read(self, event: dict) -> None:
        if event.get("ready") and self._ready_event is not None:
            self._ready_event.set()
        if "result" in event:
            self.result = str(event["result"])


class TestExternalAgentProcessTree(unittest.TestCase):
    def test_close_terminates_descendant_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pid_file = root / "grandchild.pid"
            child_script = root / "wrapper.py"
            child_script.write_text(
                "import json, subprocess, sys, time\n"
                f"pid_file = {str(pid_file)!r}\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                "open(pid_file, 'w', encoding='utf-8').write(str(gc.pid))\n"
                "print(json.dumps({'ready': True}), flush=True)\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            ready = threading.Event()
            agent = _DummyExternalAgent("test", root / "run", [sys.executable, str(child_script)], ready_event=ready)
            thread = agent.start()
            self.assertTrue(ready.wait(timeout=10.0), "dummy agent did not become ready")
            gc_pid = _wait_for_pid_file(pid_file)
            self.assertTrue(pid_alive(gc_pid), "grandchild should be alive before close()")

            agent.close()
            thread.join(timeout=10.0)
            self.assertFalse(thread.is_alive(), "agent thread did not exit after close()")
            self.assertEqual(agent.summary["status"], "closed")
            self.assertTrue(_wait_pid_dead(gc_pid), f"grandchild {gc_pid} leaked after ExternalAgent.close()")

    def test_normal_exit_sweeps_orphan_descendant(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pid_file = root / "orphan.pid"
            child_script = root / "exiting_wrapper.py"
            child_script.write_text(
                "import json, subprocess, sys\n"
                f"pid_file = {str(pid_file)!r}\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "open(pid_file, 'w', encoding='utf-8').write(str(gc.pid))\n"
                "print(json.dumps({'result': 'done'}), flush=True)\n",
                encoding="utf-8",
            )
            agent = _DummyExternalAgent("test", root / "run", [sys.executable, str(child_script)])
            thread = agent.start()
            thread.join(timeout=10.0)
            self.assertFalse(thread.is_alive())
            self.assertEqual(agent.summary["status"], "finished")
            self.assertEqual(agent.result, "done")
            gc_pid = _wait_for_pid_file(pid_file)
            self.assertTrue(_wait_pid_dead(gc_pid), f"orphan grandchild {gc_pid} survived wrapper exit")

    def test_close_race_during_spawn_reaps_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child_script = root / "sleeper.py"
            child_script.write_text("import time; time.sleep(60)\n", encoding="utf-8")
            agent = _DummyExternalAgent("test", root / "run", [sys.executable, str(child_script)])

            real_popen = subprocess.Popen
            spawned: list[subprocess.Popen] = []

            def racing_popen(*args, **kwargs):
                proc = real_popen(*args, **kwargs)
                spawned.append(proc)
                # Simulate close() racing right after Popen returns and before _process_tree is published.
                agent.close()
                return proc

            with mock.patch("harness_external_agents.agents.subprocess.Popen", side_effect=racing_popen):
                thread = agent.start()
                thread.join(timeout=10.0)

            self.assertFalse(thread.is_alive())
            self.assertEqual(len(spawned), 1)
            self.assertEqual(agent.summary["status"], "closed")
            self.assertTrue(_wait_pid_dead(spawned[0].pid), "child leaked during _run/close race")

    @unittest.skipUnless(os.name == "nt", "Windows .cmd wrapper orphan cleanup test")
    def test_windows_cmd_wrapper_close_kills_child_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pid_file = root / "cmd_child.pid"
            py_child = root / "cmd_child.py"
            py_child.write_text(
                "import json, os, time\n"
                f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(os.getpid()))\n"
                "print(json.dumps({'ready': True}), flush=True)\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            cmd_wrapper = root / "fake_cli.cmd"
            cmd_wrapper.write_text(
                f'@echo off\r\n"{sys.executable}" "{py_child}"\r\n',
                encoding="utf-8",
            )
            ready = threading.Event()
            agent = _DummyExternalAgent(
                "test",
                root / "run",
                ["cmd.exe", "/d", "/c", str(cmd_wrapper)],
                ready_event=ready,
            )
            thread = agent.start()
            self.assertTrue(ready.wait(timeout=10.0), ".cmd wrapper child did not become ready")
            child_pid = _wait_for_pid_file(pid_file)
            self.assertTrue(pid_alive(child_pid), ".cmd child process should be alive before close()")

            agent.close()
            thread.join(timeout=10.0)
            self.assertFalse(thread.is_alive())
            self.assertEqual(agent.summary["status"], "closed")
            self.assertTrue(_wait_pid_dead(child_pid), f".cmd child {child_pid} leaked as orphan on Windows")

    def test_posix_spawns_with_start_new_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agent = _DummyExternalAgent("test", root / "run", ["dummy-cli"])
            captured_kwargs: dict = {}

            def fake_popen(*args, **kwargs):
                captured_kwargs.update(kwargs)
                raise OSError("stop after capturing kwargs")

            with (
                mock.patch("harness_external_agents.agents.os.name", "posix"),
                mock.patch("harness_external_agents.agents.hidden_window_kwargs", return_value={}),
                mock.patch("harness_external_agents.agents.subprocess.Popen", side_effect=fake_popen),
            ):
                agent._run()

            self.assertTrue(captured_kwargs.get("start_new_session"), "POSIX ExternalAgent must isolate process group")


if __name__ == "__main__":
    unittest.main()
