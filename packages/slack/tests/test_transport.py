"""Offline Slack Web API and Socket Mode transport contracts."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness_slack.transport import SlackAPI, SlackError


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = SlackAPI("bot_secret", "app_secret")
        self.https = self.enterContext(patch("harness_slack.transport.HTTPSConnection"))
        self.conn = self.https.return_value
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.connect = self.enterContext(patch("harness_slack.transport.connect", new_callable=AsyncMock))

    async def test_bot_requests_use_fixed_origin_and_json_or_query(self):
        for method, fields in [
            ("auth.test", {}),
            ("chat.postMessage", {"channel": "C1", "text": "Hi 👋", "thread_ts": "1.0"}),
            ("reactions.add", {"channel": "C1", "timestamp": "1.0", "name": "+1"}),
            ("conversations.history", {"channel": "C1", "limit": 10, "cursor": "a+b="}),
        ]:
            with self.subTest(method=method):
                data = {"ok": True, "channel": "C1", "ts": "2.0", "messages": []}
                self.response.read.return_value = json.dumps(data).encode()
                self.assertEqual(await self.api.call(method, **fields), data)
                self.assertEqual(self.https.call_args.args, ("slack.com",))
                self.assertGreater(self.https.call_args.kwargs["timeout"], 0)
                request = self.conn.request.call_args
                verb, path = request.args
                body, headers = request.kwargs["body"], request.kwargs["headers"]
                self.assertEqual(headers["Authorization"], "Bearer bot_secret")
                self.assertEqual(urlsplit(path).path, "/api/" + method)
                if method == "conversations.history":
                    self.assertEqual(verb, "GET")
                    self.assertIsNone(body)
                    self.assertEqual(parse_qs(urlsplit(path).query), {k: [str(v)] for k, v in fields.items()})
                else:
                    self.assertEqual(verb, "POST")
                    self.assertEqual(json.loads(body), fields)
                    self.assertIn("application/json", headers["Content-Type"])
        self.assertEqual(self.conn.close.call_count, 4)

    async def test_unsupported_method_never_sends_credentials(self):
        with self.assertRaises(ValueError):
            await self.api.call("users.list")
        self.https.assert_not_called()

    async def test_errors_keep_safe_codes_and_mark_ambiguous_deliveries(self):
        for raw, code, uncertain in [
            (b'{"ok":false,"error":"not_in_channel"}', "not_in_channel", False),
            (b'{"ok":false,"error":"internal_error"}', "internal_error", True),
            (b'{"ok":false,"error":"fatal_error"}', "fatal_error", True),
            (b'{"ok":false,"error":"bot_secret"}', "invalid_response", True),
            (b'{"ok":false,"error":"url?ticket=app_secret"}', "invalid_response", True),
            (b'{"ok":1}', "invalid_response", True),
            (b'[]', "invalid_response", True),
            (b'incomplete app_secret', "invalid_response", True),
        ]:
            with self.subTest(raw=raw):
                self.response.read.return_value = raw
                with self.assertRaises(SlackError) as caught:
                    await self.api.call("chat.postMessage", channel="C1", text="Hi")
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.uncertain, uncertain)
                self.assertNotIn("secret", str(caught.exception))

    async def test_does_not_redirect_or_retry(self):
        self.response.getheader.return_value = "31"
        for status in (302, 429, 503):
            self.response.status = status
            with self.assertRaises(SlackError) as caught:
                await self.api.call("chat.postMessage", channel="C1", text="Hello")
            self.assertEqual(caught.exception.uncertain, status == 503)
            self.assertEqual(caught.exception.retry_after, 31 if status == 429 else 0)
        self.conn.getresponse.side_effect = TimeoutError("bot_secret")
        with self.assertRaises(SlackError) as caught:
            await self.api.call("reactions.add", channel="C1", name="+1", timestamp="1.0")
        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn("bot_secret", str(caught.exception))
        self.assertEqual(self.conn.request.call_count, 4)

    async def test_socket_uses_app_token_and_keeps_ticket_private(self):
        for host in ("wss.slack.com", "wss-primary.slack.com", "wss-123.slack.com"):
            url = f"wss://{host}/link/?ticket=secret&app_id=A1"
            self.response.read.return_value = json.dumps({"ok": True, "url": url}).encode()
            self.assertIs(await self.api.open_socket(), self.connect.return_value)
            self.assertEqual(self.conn.request.call_args.args, ("POST", "/api/apps.connections.open"))
            self.assertEqual(self.conn.request.call_args.kwargs["headers"]["Authorization"], "Bearer app_secret")
            self.connect.assert_awaited_with(url)
        self.connect.side_effect = ConnectionError(url)
        with self.assertRaises(SlackError) as caught:
            await self.api.open_socket()
        self.assertNotIn("ticket", str(caught.exception))

    async def test_non_slack_or_malformed_socket_urls_never_reach_transport(self):
        for prefix in ("command", "http://wss.slack.com", "ws://wss.slack.com", "wss://evilslack.com",
                       "wss://wss.slack.com.example.org", "wss://wss.slack.com@evil.org",
                       "wss://user@wss.slack.com", "wss://wss.slack.com:80", "wss://[",
                       "wss://wss.slack.com/\r\nX", "wss://wss.slack.com/#"):
            with self.subTest(prefix=prefix):
                self.response.read.return_value = json.dumps({"ok": True, "url": prefix + "/link/?ticket=secret"}).encode()
                with self.assertRaises(SlackError) as caught:
                    await self.api.open_socket()
                self.assertNotIn("ticket", str(caught.exception))
        for url in (None, [], "wss://wss.slack.com/link/?ticket=", "wss://wss.slack.com/link/?other=1"):
            self.response.read.return_value = json.dumps({"ok": True, "url": url}).encode()
            with self.assertRaises(SlackError):
                await self.api.open_socket()
        self.connect.assert_not_awaited()
