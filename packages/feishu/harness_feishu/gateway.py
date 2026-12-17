"""Official Feishu SDK event worker; the parent serves the Agent Space Protocol."""

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import threading

from .transport import DOMAINS


def emit(value):
    try:
        print(json.dumps(value, ensure_ascii=False), flush=True)
    except (BrokenPipeError, OSError):
        return False
    return True


def main(argv=None, *, hard_exit=False):
    parser = argparse.ArgumentParser(description="Feishu SDK WebSocket event worker")
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--domain", choices=DOMAINS, default="feishu")
    parser.add_argument("--watch-stdin", action="store_true",
                        help="Exit promptly when stdin reaches EOF (parent exited)")
    args = parser.parse_args(argv)
    try:
        import lark_oapi as lark
    except ImportError:
        emit({"type": "error", "message": "Install the Feishu channel dependency: pip install lark-oapi==1.9.0"})
        return 1
    class SafeLog(logging.Filter):
        def filter(self, record):
            message = record.getMessage()
            secret = os.environ.get("HARNESS_FEISHU_APP_SECRET", "")
            if secret:
                message = message.replace(secret, "[redacted]")
            record.msg = re.sub(r"(?:https?|wss?)://\S+", "[connection URL]", message)
            record.args = ()
            return True

    # The SDK's default logger writes to stdout, which is our event protocol.
    # Keep diagnostic receipts on stderr through connection loss and reconnect.
    from lark_oapi.core.log import logger
    logger.handlers.clear()
    logger.propagate = False
    handler_log = logging.StreamHandler(sys.stderr)
    handler_log.addFilter(SafeLog())
    logger.addHandler(handler_log)

    pipe_closed = False
    client_loop = None
    force_timer = None
    stop_lock = threading.Lock()
    exiting = threading.Event()

    def capture_loop():
        nonlocal client_loop
        try:
            client_loop = asyncio.get_running_loop()
        except RuntimeError:
            pass

    def stop_on_pipe_closed():
        nonlocal pipe_closed, force_timer
        with stop_lock:
            if pipe_closed:
                return
            pipe_closed = True
            loop = client_loop
            if loop is None:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    ws_client = getattr(getattr(lark, "ws", None), "client", None)
                    loop = getattr(ws_client, "loop", None)
            if loop is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except RuntimeError:
                    pass
            if hard_exit and not exiting.is_set():
                # Fallback if the SDK is blocked in a synchronous call after
                # the parent exits and does not return to the event loop.
                force_timer = threading.Timer(2.0, os._exit, args=(1,))
                force_timer.daemon = True
                force_timer.start()

    if args.watch_stdin:
        stdin_fd = None
        if sys.stdin is not None:
            try:
                stdin_fd = sys.stdin.fileno()
            except (AttributeError, OSError, ValueError):
                stdin_fd = None
        stdin_stream = None if stdin_fd is not None else getattr(sys.stdin, "buffer", sys.stdin)

        def watch_stdin():
            # Read the raw OS fd instead of BufferedReader so a blocked daemon
            # thread never holds BufferedReader's lock during interpreter shutdown.
            if stdin_fd is not None:
                try:
                    while os.read(stdin_fd, 1):
                        pass
                except OSError:
                    pass
            elif stdin_stream is not None:
                try:
                    while stdin_stream.read(1):
                        pass
                except (OSError, ValueError):
                    pass
            stop_on_pipe_closed()

        threading.Thread(target=watch_stdin, name="feishu-stdin-watch", daemon=True).start()

    def send(value):
        if pipe_closed:
            return False
        if emit(value):
            return True
        stop_on_pipe_closed()
        return False

    def received(event):
        capture_loop()
        if pipe_closed:
            return
        send({"type": "event", "data": json.loads(lark.JSON.marshal(event))})

    handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(received).build()

    class Client(lark.ws.Client):
        # The pinned SDK has no initial-connect observer. These two lifecycle
        # hooks report established/lost connections, including reconnects.
        async def _connect(self):
            capture_loop()
            if pipe_closed:
                if client_loop is not None:
                    client_loop.call_soon(client_loop.stop)
                return
            await super()._connect()
            if pipe_closed:
                if client_loop is not None:
                    client_loop.call_soon(client_loop.stop)
                return
            send({"type": "online", "online": True})

        async def _disconnect(self):
            capture_loop()
            send({"type": "online", "online": False})
            await super()._disconnect()

        async def _reconnect(self):
            capture_loop()
            if pipe_closed:
                return
            await super()._reconnect()

    client = Client(args.app_id, os.environ.get("HARNESS_FEISHU_APP_SECRET", ""),
                    domain=DOMAINS[args.domain], event_handler=handler, log_level=lark.LogLevel.ERROR)
    try:
        if pipe_closed:
            return 1
        client.start()
    except Exception as error:
        if pipe_closed:
            return 1
        # SDK errors may contain connection URLs. Keep credentials and those URLs
        # out of the parent's structured output.
        send({"type": "error", "message": f"Feishu WebSocket connection failed ({type(error).__name__})"})
        return 1
    finally:
        exiting.set()
        with stop_lock:
            if force_timer is not None:
                force_timer.cancel()
    return 1 if pipe_closed else 0


if __name__ == "__main__":
    code = main(hard_exit=True)
    try:
        sys.stdout.flush()
    except (BrokenPipeError, OSError):
        # Avoid CPython's shutdown flush printing "Exception ignored" and
        # replacing the exit code with 120 when stdout is already broken.
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    sys.exit(code)
