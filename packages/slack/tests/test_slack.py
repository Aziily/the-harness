"""Offline Slack Socket Mode checks with a real local ASP participant."""

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agent_space import End, OutcomeError, Participant, generate_key, transport

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness_slack.space import SlackChannel, VOCABULARY, main
from harness_slack.transport import SlackError

ROOT = Path(__file__).resolve().parents[1]


def callback(**event):
    return {
        "type": "event_callback", "team_id": "T1",
        "authorizations": [{"is_bot": True, "user_id": "U1", "team_id": "T1"}],
        "event": {"type": "app_mention", "user": "U2", "channel": "C1",
                  "text": "<@U1> help", "ts": "100.00", **event},
    }


class SlackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.owner = generate_key()
        self.api = AsyncMock()
        self.channel = self.create()

    def create(self, allowed=("C1", "C2", "U2")):
        channel = SlackChannel(self.api, "T1", "U1", allowed, self.owner.identity, self.data)
        self.addAsyncCleanup(channel.space.close)
        return channel

    def test_manifest_and_environment_only_credentials(self):
        package = tomllib.loads((ROOT / "package.toml").read_text(encoding="utf-8"))["package"]
        self.assertRegex(package["harness"], r"^>=\d+\.\d+(?:\.\d+)?,<2$")
        channel = tomllib.loads((ROOT / "spaces/slack.toml").read_text(encoding="utf-8"))["channel"]
        self.assertEqual([f["id"] for f in channel["fields"]], ["allow"])
        self.assertIn(channel["messages"]["event"], VOCABULARY["events"])
        self.assertEqual({v: d["effect"] for v, d in VOCABULARY["verbs"].items()}, {
            "slack.send": "send", "slack.reply": "send", "slack.react": "send", "slack.read_history": "read",
        })
        args = ["--owner", self.owner.identity, "--config", str(self.data / "account.json"), "--allow"]
        with patch.dict("os.environ", {}, clear=True), patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                main(args + ["C1"])
        with patch.dict("os.environ", {"SLACK_APP_TOKEN": "a", "SLACK_BOT_TOKEN": "b"}), patch("sys.stderr"):
            for bad in ("", "*", "C1,*", "C1,wrong", "D1"):
                with self.subTest(bad=bad), self.assertRaises(SystemExit):
                    main(args + [bad])

    async def test_team_sender_and_thread_boundaries_survive_restart(self):
        channel = self.channel
        for rejected in (
            None, {}, callback() | {"team_id": "T2"}, callback() | {"authorizations": []},
            callback() | {"authorizations": [{"is_bot": True, "team_id": "T1", "user_id": "U3"}]},
            callback(channel="C3"), callback(user="U1"), callback(bot_id="B1"),
            callback(subtype="message_changed"), callback(text=None), callback(ts=[]),
            callback(type="message", text="not addressed"),
            callback(type="message", channel="D2", channel_type="im", user="U9"),
            callback(type="message", channel="D2", channel_type="mpim"),
            callback(type="message", text="unrelated", thread_ts="9.99"),
        ):
            channel.receive(rejected)
        self.assertFalse(channel.recent)
        channel.receive(callback())
        channel.receive(callback(type="message"))
        channel.receive(callback(channel="C2", type="message", text="another room",
                                 thread_ts="100.00", ts="101.00"))
        self.assertEqual(len(channel.recent), 1)
        space_id = channel.space.id
        await channel.space.close()
        channel = self.create()
        self.assertEqual(channel.space.id, space_id)
        channel.receive(callback())
        channel.receive(callback(type="message", text="reply", thread_ts="100.00", ts="101.00"))
        channel.receive(callback(type="message", channel="D2", channel_type="im", owner=True))
        self.assertEqual([m["kind"] for m in channel.recent], ["mention", "thread", "dm"])
        self.assertEqual([m["chat"] for m in channel.recent], ["group:C1", "group:C1", "dm:U2"])
        for msg in channel.recent:
            self.assertTrue(msg["others"] and msg["addressed"])
            self.assertFalse(msg["owner"])
        narrower = self.create(("C2",))
        self.assertFalse(narrower.recent)

    async def participant(self):
        listener = await self.channel.space.listen("ws://127.0.0.1:0")
        async with await Participant.connect(listener.address, key=generate_key()) as outsider:
            with self.assertRaises(OutcomeError) as denied:
                await outsider.join("owner")
            self.assertIn("forbidden", str(denied.exception))
        owner = await Participant.connect(listener.address, key=self.owner)
        self.addAsyncCleanup(owner.close)
        await owner.join("owner")
        return owner

    async def test_asp_effects_use_only_observed_destinations_and_thread_roots(self):
        owner = await self.participant()
        refused = await owner.act("slack.send", "group:C1", {"text": "offline"})
        self.assertEqual(refused.end, End.REFUSED)
        self.channel.online = True
        for verb, target, fields in (
            ("send", "group:C3", {"text": "outside"}),
            ("send", "dm:U2", {"text": "unknown DM"}),
            ("reply", "msg:C1:33.44", {"text": "forged"}),
            ("react", "msg:C3:100.00", {"emoji": "eyes"}),
            ("read_history", "group:C3", {}),
            ("read_history", "group:C1", {"channel": "C3"}),
        ):
            result = await owner.act(f"slack.{verb}", target, fields)
            self.assertEqual(result.end, End.REFUSED, result)
        self.api.call.assert_not_awaited()
        self.channel.receive(callback(thread_ts="99.00"))
        message = self.channel.recent[-1]["message"]
        self.api.call.return_value = {"ok": True, "channel": "C1", "ts": "110.00"}
        reply = await owner.act("slack.reply", message, {"text": "thread reply"})
        self.assertEqual(reply.end, End.DONE, reply)
        self.api.call.assert_awaited_with("chat.postMessage", channel="C1", text="thread reply",
                                          thread_ts="99.00", unfurl_links=False, unfurl_media=False)
        reaction = await owner.act("slack.react", message, {"emoji": "eyes"})
        self.assertEqual(reaction.end, End.DONE, reaction)
        self.api.call.assert_awaited_with("reactions.add", channel="C1", timestamp="100.00", name="eyes")
        sent = await owner.act("slack.send", "group:C1", {"text": "new"})
        self.assertEqual(sent.end, End.DONE, sent)
        self.assertNotIn("thread_ts", self.api.call.await_args.kwargs)
        self.channel.receive(callback(type="message", text="follow up", ts="111.00", thread_ts="110.00"))
        self.assertEqual(self.channel.recent[-1]["ts"], "111.00")
        self.channel.receive(callback(type="message", channel="D2", channel_type="im"))
        self.api.call.return_value = {"ok": True, "messages": [{"ts": "105.00", "user": "U2", "text": "你好"}]}
        history = await owner.act("slack.read_history", "dm:U2", {"limit": 5})
        self.assertEqual(history.end, End.DONE, history)
        self.assertEqual(history.result["messages"][0]["text"], "你好")
        self.api.call.assert_awaited_with("conversations.history", channel="D2", limit=5)

    async def test_ambiguous_send_is_never_retried(self):
        self.channel.online = True
        owner = await self.participant()
        self.api.call.side_effect = [SlackError("lost", uncertain=True), {"ok": True},
                                     {"ok": True, "channel": "C2", "ts": "1.00"}, SlackError("not_in_channel")]
        for expected in (End.UNKNOWN, End.UNKNOWN, End.UNKNOWN, End.FAILED):
            receipt = await owner.act("slack.send", "group:C1", {"text": "hi"})
            self.assertEqual(receipt.end, expected, receipt)
            if expected == End.UNKNOWN:
                self.assertEqual(receipt.reason.code, "slack.delivery_unknown")
        self.assertEqual(self.api.call.await_count, 4)
        self.assertFalse(self.channel.threads)
        self.api.call.side_effect = None
        self.api.call.return_value = {"ok": True}
        receipt = await owner.act("slack.read_history", "group:C1", {})
        self.assertEqual(receipt.end, End.FAILED, receipt)

    async def test_serve_waits_for_owner_and_routes_dm_without_leaking_text_to_observe(self):
        accepted = asyncio.Queue()
        listener = await transport.listen("ws://127.0.0.1:0", accepted.put_nowait)
        self.addAsyncCleanup(listener.close)

        async def connect():
            return await transport.connect(listener.address)

        self.api.open_socket.side_effect = connect
        ready = asyncio.get_running_loop().create_future()
        serving = asyncio.create_task(self.channel.serve("ws://127.0.0.1:0", ready.set_result))
        try:
            async with asyncio.timeout(5):
                async with await Participant.connect(await ready, key=self.owner) as owner:
                    self.api.open_socket.assert_not_awaited()
                    await owner.join("owner")
                    server = await accepted.get()
                    ack = asyncio.Event()
                    server.on_message = lambda text: ack.set()
                    server.send({"type": "hello"})
                    server.send({"type": "events_api", "envelope_id": "dm",
                                 "payload": callback(type="message", channel="D2", channel_type="im", text="private text")})
                    await ack.wait()
                    observed = await owner.observe(["text"])
                    self.assertNotIn("private text", str(observed))
                    self.assertIn("dm:U2", str(observed))
                    self.api.call.return_value = {"ok": True, "channel": "D2", "ts": "111.00"}
                    result = await owner.act("slack.reply", self.channel.recent[-1]["message"], {"text": "hello"})
                    self.assertEqual(result.end, End.DONE, result)
                    self.api.call.assert_awaited_with("chat.postMessage", channel="D2", text="hello",
                                                      unfurl_links=False, unfurl_media=False)
        finally:
            serving.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await serving
        self.assertFalse(self.channel.online)

    async def test_failed_record_is_not_acknowledged_and_can_be_retried(self):
        socket = Mock(aclose=AsyncMock())
        session = asyncio.create_task(self.channel.session(socket))
        try:
            await asyncio.sleep(0)
            socket.on_message(json.dumps({"type": "hello"}))
            frame = json.dumps({"type": "events_api", "envelope_id": "message", "payload": callback()})
            with patch.object(self.channel.space, "emit", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    socket.on_message(frame)
            socket.send.assert_not_called()
            socket.on_message(frame)
            socket.send.assert_called_once_with({"envelope_id": "message"})
            self.assertEqual(len(self.channel.recent), 1)
        finally:
            socket.on_close()
            await session

    async def test_socket_acks_retries_and_shuts_down_with_real_websockets(self):
        accepted, acks = asyncio.Queue(), asyncio.Queue()
        listener = await transport.listen("ws://127.0.0.1:0", accepted.put_nowait)
        self.addAsyncCleanup(listener.close)
        delays = []

        async def sleep(delay):
            delays.append(delay)

        async def connect():
            if self.api.open_socket.await_count < 3:
                raise SlackError("down")
            return await transport.connect(listener.address)

        self.api.open_socket.side_effect = connect
        self.channel.admit({"participant": self.owner.identity})
        task = asyncio.create_task(self.channel.gateway(sleep=sleep))
        try:
            async with asyncio.timeout(5):
                for attempt in range(2):
                    server = await accepted.get()
                    server.on_message = lambda text: acks.put_nowait(json.loads(text))
                    server.send({"type": "hello"})
                    server.send_raw("bad JSON")
                    server.send({"type": "events_api", "envelope_id": "one", "payload": callback()})
                    server.send({"type": "interactive", "envelope_id": "two"})
                    self.assertEqual(await acks.get(), {"envelope_id": "one"})
                    self.assertEqual(await acks.get(), {"envelope_id": "two"})
                    self.assertTrue(self.channel.online)
                    if not attempt:
                        server.send({"type": "disconnect", "reason": "refresh_requested"})
                self.assertEqual(delays[:2], [1, 2])
                self.assertEqual(len(self.channel.recent), 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertFalse(self.channel.online)
        self.assertEqual(self.api.open_socket.await_count, 4)
