"""Offline Matrix HTTP and ASP integration checks."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_space import End, OutcomeError, Participant, generate_key
from harness_matrix.space import MatrixChannel
from harness_matrix.transport import MatrixAPI, MatrixError

USER = "@bot:example.org"
ROOM = "!inbox:example.org"
PRIVATE = "!other:example.org"
ENCRYPTED = "!encrypted:example.org"


def message(event_id, sender="@person:example.org"):
    return {"event_id": event_id, "type": "m.room.message", "sender": sender,
            "content": {"msgtype": "m.text", "body": "Hello"}}


class MatrixTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.responses = []
        self.owner = generate_key()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.handle_call()

            def do_PUT(self):
                self.handle_call()

            def handle_call(self):
                url = urlsplit(self.path)
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length)) if length else None
                parent.requests.append((self.command, url, body, self.headers.get("Authorization")))
                status, payload = parent.responses.pop(0)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.api = MatrixAPI(f"http://127.0.0.1:{server.server_port}", "fixture-token")

    def channel(self):
        return MatrixChannel(self.api, USER, {ROOM, ENCRYPTED}, self.owner.identity, self.data)

    async def test_sync_baseline_restart_filtering_and_leave(self):
        stream = self.channel()
        self.responses.append((200, {"next_batch": "first", "rooms": {"join": {
            ROOM: {"timeline": {"events": [message("$old")]}},
            ENCRYPTED: {"state": {"events": [{"type": "m.room.encryption"}]}},
        }}}))
        await stream.sync_once(poll_ms=0)
        self.assertFalse(stream.recent)
        self.assertEqual(stream.rooms(), {ROOM})
        await stream.space.close()

        stream = self.channel()
        self.addAsyncCleanup(stream.space.close)
        self.responses.append((200, {"next_batch": "second", "rooms": {"join": {
            ROOM: {"timeline": {"events": [message("$new"), message("$self", USER), message("$new")]}},
            PRIVATE: {"timeline": {"events": [message("$private")]}},
            ENCRYPTED: {"timeline": {"events": [message("$encrypted")]}},
        }}}))
        await stream.sync_once(poll_ms=0)
        self.assertEqual([item["message"] for item in stream.recent], ["$new"])
        query = parse_qs(self.requests[-1][1].query)
        self.assertEqual(query["since"], ["first"])
        self.assertEqual(json.loads(query["filter"][0])["room"]["rooms"], sorted({ROOM, ENCRYPTED}))
        self.assertEqual(self.requests[-1][3], "Bearer fixture-token")
        self.responses.append((200, {"next_batch": "third", "rooms": {"leave": {ROOM: {}}}}))
        await stream.sync_once(poll_ms=0)
        self.assertEqual(stream.rooms(), set())

    async def test_asp_reply_retries_same_transaction_and_requires_owner(self):
        stream = self.channel()
        self.addAsyncCleanup(stream.space.close)
        stream.joined.add(ROOM)
        stream.online = True
        stream.receive(ROOM, message("$quoted"), set())
        listener = await stream.space.listen("ws://127.0.0.1:0")
        async with await Participant.connect(listener.address, key=generate_key()) as outsider:
            with self.assertRaises(OutcomeError) as denied:
                await outsider.join("owner")
            self.assertIn("forbidden", str(denied.exception))
        async with await Participant.connect(listener.address, key=self.owner) as owner:
            await owner.join("owner")
            refused = await owner.act("matrix.send", PRIVATE, {"text": "Outside allowlist"})
            self.assertEqual(refused.end, End.REFUSED)
            self.assertEqual(self.requests, [])
            self.responses.extend([(503, {}), (200, {"event_id": "$sent"})])
            receipt = await owner.act("matrix.reply", "$quoted", {"text": "Reply"})
            self.assertEqual(receipt.end, End.DONE, receipt)
            self.assertEqual(receipt.result["message"], "$sent")
            first, second = self.requests
            self.assertEqual(first, second)
            self.assertEqual(first[0], "PUT")
            self.assertIn(f"/rooms/{ROOM}/send/m.room.message/", unquote(first[1].path))
            self.assertEqual(first[2]["m.relates_to"]["m.in_reply_to"]["event_id"], "$quoted")

    async def test_send_reports_unknown_after_ambiguous_delivery(self):
        self.responses.extend([(503, {}), (403, {})])
        with self.assertRaises(MatrixError) as raised:
            await self.api.send(ROOM, "same-transaction", {"msgtype": "m.text", "body": "Hi"})
        self.assertTrue(raised.exception.uncertain)
        self.assertEqual(self.requests[0], self.requests[1])

    async def test_start_refuses_a_token_for_another_user(self):
        stream = self.channel()
        self.responses.append((200, {"user_id": "@someone:example.org"}))
        with self.assertRaisesRegex(ValueError, "does not match"):
            await stream.serve("ws://127.0.0.1:0", lambda _: self.fail("unexpected listener"))
        self.assertEqual(self.requests[0][1].path, "/_matrix/client/v3/account/whoami")
