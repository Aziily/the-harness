"""Offline SDK-worker contracts, including the SDK's stdout logging behavior."""

from __future__ import annotations

import asyncio
from contextlib import redirect_stderr, redirect_stdout
import errno
import io
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).resolve().parents[1])]

from harness_feishu import gateway
from harness_feishu.transport import WebSocketEvents


class FailingStdout(io.StringIO):
    """Stdout fixture that fails with a pipe error after a fixed number of writes."""

    def __init__(self, fail_after, error):
        super().__init__()
        self.fail_after = fail_after
        self.error = error
        self.writes = 0

    def write(self, text):
        if text == "\n":
            return super().write(text)
        self.writes += 1
        if self.writes > self.fail_after:
            raise self.error
        return super().write(text)


class Gateway(unittest.TestCase):
    def invoke(self, *, failure=None):
        """Model the pinned SDK's logger and client without importing its dependency."""
        output, errors = io.StringIO(), io.StringIO()
        logger = logging.getLogger("Lark")
        saved = (logger.handlers[:], logger.filters[:], logger.level, logger.propagate)
        logger.handlers = [logging.StreamHandler(output)]
        logger.filters = []
        logger.setLevel(logging.ERROR)
        logger.propagate = False
        secret = "fixture-app-secret"
        connection_url = "wss://events.example.invalid/ws?ticket=fixture-connection-token"
        event = {"schema": "2.0", "header": {"event_type": "im.message.receive_v1", "event_id": "ev_fixture"},
                 "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": "ou_person"}},
                           "message": {"message_id": "om_fixture", "chat_id": "oc_fixture", "chat_type": "group",
                                       "message_type": "text", "content": json.dumps({"text": "你好"})}}}
        calls = []

        class Builder:
            def register_p2_im_message_receive_v1(self, callback):
                self.callback = callback
                return self

            def build(self):
                return self.callback

        class SDKClient:
            def __init__(self, app_id, app_secret, *, domain, event_handler, log_level):
                calls.append(("init", app_id, app_secret, domain, log_level))
                self.callback = event_handler

            async def _connect(self):
                calls.append(("connect",))

            async def _disconnect(self):
                calls.append(("disconnect",))

            def start(self):
                if failure:
                    raise failure

                async def lifecycle():
                    await self._connect()
                    self.callback(event)
                    # The real SDK logs a transport error before reconnecting.
                    logger.error("connection lost: %s %s", secret, connection_url)
                    await self._disconnect()
                    await self._connect()

                asyncio.run(lifecycle())

        sdk = ModuleType("lark_oapi")
        sdk.EventDispatcherHandler = SimpleNamespace(builder=lambda *args: Builder())
        sdk.ws = SimpleNamespace(Client=SDKClient)
        sdk.LogLevel = SimpleNamespace(ERROR=logging.ERROR)
        sdk.JSON = SimpleNamespace(marshal=json.dumps)
        core = ModuleType("lark_oapi.core")
        log = ModuleType("lark_oapi.core.log")
        log.logger = logger
        core.log = log
        sdk.core = core
        modules = {"lark_oapi": sdk, "lark_oapi.core": core, "lark_oapi.core.log": log}
        try:
            with patch.dict(sys.modules, modules), patch.dict(os.environ, {"HARNESS_FEISHU_APP_SECRET": secret}), \
                    redirect_stdout(output), redirect_stderr(errors):
                status = gateway.main(["--app-id", "cli_fixture", "--domain", "lark"])
        finally:
            logger.handlers, logger.filters, logger.level, logger.propagate = saved
        return status, output.getvalue(), errors.getvalue(), calls, event, secret, connection_url

    def test_sdk_errors_keep_stdout_json_and_do_not_expose_credentials(self):
        status, output, errors, calls, event, secret, connection_url = self.invoke()
        self.assertEqual(status, 0)
        envelopes = [json.loads(line) for line in output.splitlines()]
        self.assertEqual(envelopes, [{"type": "online", "online": True}, {"type": "event", "data": event},
                                     {"type": "online", "online": False}, {"type": "online", "online": True}])
        self.assertEqual(calls[0][1:4], ("cli_fixture", secret, "https://open.larksuite.com"))
        self.assertEqual([item[0] for item in calls[1:]], ["connect", "disconnect", "connect"])
        self.assertIn("connection lost", errors)
        for sensitive in (secret, connection_url, "fixture-connection-token"):
            self.assertNotIn(sensitive, output + errors)

    def test_connection_failure_is_a_sanitized_protocol_error(self):
        status, output, errors, *_ = self.invoke(failure=ValueError("fixture-app-secret wss://private.invalid/token"))
        self.assertEqual(status, 1)
        envelope = json.loads(output)
        self.assertEqual(envelope["type"], "error")
        self.assertIn("ValueError", envelope["message"])
        self.assertNotIn("fixture-app-secret", output + errors)
        self.assertNotIn("wss://private.invalid", output + errors)

    def test_emit_returns_false_on_broken_pipe_and_windows_einval(self):
        for err in (OSError(errno.EINVAL, "Invalid argument"), BrokenPipeError(errno.EPIPE, "Broken pipe")):
            with self.subTest(error=err):
                stream = FailingStdout(fail_after=0, error=err)
                with redirect_stdout(stream):
                    self.assertFalse(gateway.emit({"type": "online", "online": False}))

    def _invoke_with_pipe_error(self, *, fail_on, error):
        """Run gateway.main against a run_forever SDK loop whose stdout fails mid-lifecycle."""
        fail_after = 1 if fail_on == "event" else 2
        output = FailingStdout(fail_after=fail_after, error=error)
        errors = io.StringIO()
        logger = logging.getLogger("Lark")
        saved = (logger.handlers[:], logger.filters[:], logger.level, logger.propagate)
        logger.handlers = [logging.StreamHandler(io.StringIO())]
        logger.filters = []
        logger.setLevel(logging.ERROR)
        logger.propagate = False
        event = {"schema": "2.0", "header": {"event_type": "im.message.receive_v1", "event_id": "ev_pipe"},
                 "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": "ou_person"}},
                           "message": {"message_id": "om_pipe", "chat_id": "oc_pipe", "chat_type": "group",
                                       "message_type": "text", "content": json.dumps({"text": "hi"})}}}
        calls = []
        sdk_swallowed = []
        created_clients = []

        class Builder:
            def register_p2_im_message_receive_v1(self, callback):
                self.callback = callback
                return self

            def build(self):
                return self.callback

        class SDKClient:
            def __init__(self, app_id, app_secret, *, domain, event_handler, log_level):
                self.callback = event_handler
                self._auto_reconnect = True
                created_clients.append(self)

            async def _connect(self):
                calls.append("connect")

            async def _disconnect(self):
                calls.append("disconnect")

            async def _reconnect(self):
                calls.append("reconnect")
                await self._connect()

            def start(self):
                loop = asyncio.new_event_loop()
                try:
                    async def receive_loop():
                        try:
                            raise ConnectionError("ws dropped")
                        except Exception as exc:
                            # Model lark-oapi==1.9.0 _receive_message_loop:
                            # when _auto_reconnect is False it re-raises into the background task.
                            await self._disconnect()
                            if self._auto_reconnect:
                                await self._reconnect()
                            else:
                                raise exc

                    async def drive():
                        await self._connect()
                        try:
                            self.callback(event)
                        except Exception as exc:  # Model lark-oapi swallowing handler errors
                            sdk_swallowed.append(exc)
                        if fail_on == "disconnect":
                            task = loop.create_task(receive_loop())
                            await task

                    loop.create_task(drive())
                    # Safety guard so a regression fails fast instead of hanging forever.
                    loop.call_later(2.0, loop.stop)
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.close()

        sdk = ModuleType("lark_oapi")
        sdk.EventDispatcherHandler = SimpleNamespace(builder=lambda *args: Builder())
        sdk.ws = SimpleNamespace(Client=SDKClient)
        sdk.LogLevel = SimpleNamespace(ERROR=logging.ERROR)
        sdk.JSON = SimpleNamespace(marshal=json.dumps)
        core = ModuleType("lark_oapi.core")
        log = ModuleType("lark_oapi.core.log")
        log.logger = logger
        core.log = log
        sdk.core = core
        modules = {"lark_oapi": sdk, "lark_oapi.core": core, "lark_oapi.core.log": log}
        try:
            with patch.dict(sys.modules, modules), patch.dict(os.environ, {"HARNESS_FEISHU_APP_SECRET": "sec"}), \
                    redirect_stdout(output), redirect_stderr(errors):
                status = gateway.main(["--app-id", "cli_fixture", "--domain", "feishu"])
        finally:
            logger.handlers, logger.filters, logger.level, logger.propagate = saved
        return status, output.getvalue(), errors.getvalue(), calls, sdk_swallowed, created_clients[0]

    def test_disconnect_pipe_error_stops_client_and_exits_nonzero(self):
        for err in (OSError(errno.EINVAL, "Invalid argument"), BrokenPipeError(errno.EPIPE, "Broken pipe")):
            with self.subTest(error=err):
                status, _, errors, calls, sdk_swallowed, _ = self._invoke_with_pipe_error(
                    fail_on="disconnect", error=err)
                self.assertEqual(status, 1)
                self.assertEqual(calls, ["connect", "disconnect"])
                self.assertEqual(sdk_swallowed, [])
                self.assertNotIn("Task exception was never retrieved", errors)

    def test_received_event_pipe_error_stops_client_and_exits_nonzero(self):
        for err in (OSError(errno.EINVAL, "Invalid argument"), BrokenPipeError(errno.EPIPE, "Broken pipe")):
            with self.subTest(error=err):
                status, _, errors, calls, sdk_swallowed, _ = self._invoke_with_pipe_error(
                    fail_on="event", error=err)
                self.assertEqual(status, 1)
                self.assertEqual(calls, ["connect"])
                self.assertEqual(sdk_swallowed, [])
                self.assertNotIn("Task exception was never retrieved", errors)


class WebSocketEventsSubprocess(unittest.IsolatedAsyncioTestCase):
    async def test_parent_detects_gateway_nonzero_exit_after_stdout_einval(self):
        """Parent WebSocketEvents.run() observes EOF + non-zero exit when worker stdout breaks."""
        fake_sdk = (
            "import asyncio, errno, json, logging, sys\n"
            "from types import SimpleNamespace\n"
            "class _BrokenStream:\n"
            "    def write(self, text):\n"
            "        raise OSError(errno.EINVAL, 'Invalid argument')\n"
            "    def flush(self):\n"
            "        raise OSError(errno.EINVAL, 'Invalid argument')\n"
            "class _Builder:\n"
            "    def register_p2_im_message_receive_v1(self, cb):\n"
            "        self.cb = cb\n"
            "        return self\n"
            "    def build(self):\n"
            "        return self.cb\n"
            "class _Client:\n"
            "    def __init__(self, *args, **kwargs):\n"
            "        self._auto_reconnect = True\n"
            "    async def _connect(self):\n"
            "        pass\n"
            "    async def _disconnect(self):\n"
            "        pass\n"
            "    def start(self):\n"
            "        loop = asyncio.new_event_loop()\n"
            "        async def drive():\n"
            "            await self._connect()\n"
            "            sys.stdout = _BrokenStream()\n"
            "            await self._disconnect()\n"
            "        loop.create_task(drive())\n"
            "        loop.call_later(5.0, loop.stop)\n"
            "        loop.run_forever()\n"
            "        loop.close()\n"
            "EventDispatcherHandler = SimpleNamespace(builder=lambda *a: _Builder())\n"
            "ws = SimpleNamespace(Client=_Client)\n"
            "LogLevel = SimpleNamespace(ERROR=logging.ERROR)\n"
            "JSON = SimpleNamespace(marshal=json.dumps)\n"
        )
        fake_log = "import logging\nlogger = logging.getLogger('Lark')\n"
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "lark_oapi"
            (pkg / "core").mkdir(parents=True)
            (pkg / "__init__.py").write_text(fake_sdk, encoding="utf-8")
            (pkg / "core" / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "core" / "log.py").write_text(fake_log, encoding="utf-8")

            events_seen = []
            online_states = []
            ws_events = WebSocketEvents("cli_fixture", "fixture-secret", domain="feishu")
            with patch.object(sys, "path", [tmp, *sys.path]):
                with self.assertRaisesRegex(RuntimeError, r"Feishu WebSocket worker exited \(1\)"):
                    await asyncio.wait_for(ws_events.run(events_seen.append, online_states.append), timeout=10)
            self.assertEqual(events_seen, [])
            self.assertEqual(online_states, [True, False])

    async def test_idle_gateway_subprocess_exits_when_stdin_closes_without_events(self):
        """An idle gateway worker exits promptly on stdin EOF without waiting for new events."""
        fake_sdk = (
            "import asyncio, json, logging\n"
            "from types import SimpleNamespace\n"
            "class _Builder:\n"
            "    def register_p2_im_message_receive_v1(self, cb):\n"
            "        self.cb = cb\n"
            "        return self\n"
            "    def build(self):\n"
            "        return self.cb\n"
            "class _Client:\n"
            "    def __init__(self, *args, **kwargs):\n"
            "        self._auto_reconnect = True\n"
            "    async def _connect(self):\n"
            "        pass\n"
            "    async def _disconnect(self):\n"
            "        pass\n"
            "    def start(self):\n"
            "        loop = asyncio.new_event_loop()\n"
            "        loop.run_until_complete(self._connect())\n"
            "        loop.call_later(15.0, loop.stop)\n"
            "        loop.run_forever()\n"
            "        loop.close()\n"
            "EventDispatcherHandler = SimpleNamespace(builder=lambda *a: _Builder())\n"
            "ws = SimpleNamespace(Client=_Client)\n"
            "LogLevel = SimpleNamespace(ERROR=logging.ERROR)\n"
            "JSON = SimpleNamespace(marshal=json.dumps)\n"
        )
        fake_log = "import logging\nlogger = logging.getLogger('Lark')\n"
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "lark_oapi"
            (pkg / "core").mkdir(parents=True)
            (pkg / "__init__.py").write_text(fake_sdk, encoding="utf-8")
            (pkg / "core" / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "core" / "log.py").write_text(fake_log, encoding="utf-8")

            env = {
                **os.environ,
                "HARNESS_FEISHU_APP_SECRET": "fixture-secret",
                "PYTHONPATH": os.pathsep.join([tmp, str(ROOT / "src"), str(Path(__file__).resolve().parents[1])]),
            }
            proc = subprocess.Popen(
                [sys.executable, "-m", "harness_feishu.gateway", "--app-id", "cli_fixture",
                 "--domain", "feishu", "--watch-stdin"],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                line = await asyncio.to_thread(proc.stdout.readline)
                if not line:
                    self.fail(f"gateway exited early: {proc.stderr.read().decode(errors='replace')}")
                self.assertEqual(json.loads(line), {"type": "online", "online": True})
                start = time.monotonic()
                proc.stdin.close()
                code = await asyncio.wait_for(asyncio.to_thread(proc.wait), timeout=5.0)
                elapsed = time.monotonic() - start
                self.assertEqual(code, 1)
                self.assertLess(elapsed, 4.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    async def test_websocket_events_close_sync_reaps_idle_child_and_uses_stdin_pipe(self):
        """WebSocketEvents opens a stdin sentinel pipe and close_sync() reaps the worker synchronously."""
        fake_sdk = (
            "import asyncio, json, logging\n"
            "from types import SimpleNamespace\n"
            "class _Builder:\n"
            "    def register_p2_im_message_receive_v1(self, cb):\n"
            "        self.cb = cb\n"
            "        return self\n"
            "    def build(self):\n"
            "        return self.cb\n"
            "class _Client:\n"
            "    def __init__(self, *args, **kwargs):\n"
            "        self._auto_reconnect = True\n"
            "    async def _connect(self):\n"
            "        pass\n"
            "    async def _disconnect(self):\n"
            "        pass\n"
            "    def start(self):\n"
            "        loop = asyncio.new_event_loop()\n"
            "        loop.run_until_complete(self._connect())\n"
            "        loop.call_later(15.0, loop.stop)\n"
            "        loop.run_forever()\n"
            "        loop.close()\n"
            "EventDispatcherHandler = SimpleNamespace(builder=lambda *a: _Builder())\n"
            "ws = SimpleNamespace(Client=_Client)\n"
            "LogLevel = SimpleNamespace(ERROR=logging.ERROR)\n"
            "JSON = SimpleNamespace(marshal=json.dumps)\n"
        )
        fake_log = "import logging\nlogger = logging.getLogger('Lark')\n"
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "lark_oapi"
            (pkg / "core").mkdir(parents=True)
            (pkg / "__init__.py").write_text(fake_sdk, encoding="utf-8")
            (pkg / "core" / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "core" / "log.py").write_text(fake_log, encoding="utf-8")

            online_ready = asyncio.Event()

            def on_online(flag):
                if flag:
                    online_ready.set()

            ws_events = WebSocketEvents("cli_fixture", "fixture-secret", domain="feishu")
            with patch.object(sys, "path", [tmp, *sys.path]):
                task = asyncio.create_task(ws_events.run(lambda _e: None, on_online))
                try:
                    await asyncio.wait_for(online_ready.wait(), timeout=5.0)
                    proc = ws_events.process
                    self.assertIsNotNone(proc)
                    self.assertIsNotNone(proc.stdin)
                    ws_events.close_sync(timeout=3.0)
                    code = await asyncio.wait_for(proc.wait(), timeout=2.0)
                    self.assertIsNotNone(code)
                finally:
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, RuntimeError):
                        pass

    def test_space_main_calls_events_close_sync_on_exit(self):
        """harness_feishu.space.main() synchronously reaps gateway child on exit."""
        from harness_feishu import space

        closed = threading.Event()

        class DummyEvents:
            def close_sync(self):
                closed.set()

        class DummySpace:
            def __init__(self, *args, **kwargs):
                self.events = DummyEvents()

            async def serve(self, listen, ready=None):
                raise SystemExit(0)

        with patch.object(space, "FeishuSpace", DummySpace), \
                patch.object(space.importlib.util, "find_spec", return_value=object()), \
                patch.dict(os.environ, {"HARNESS_FEISHU_APP_SECRET": "fixture-secret"}):
            with self.assertRaises(SystemExit):
                space.main(["--app-id", "cli_fixture", "--domain", "feishu"])
        self.assertTrue(closed.is_set())


if __name__ == "__main__":
    unittest.main()
