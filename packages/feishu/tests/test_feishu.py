"""Offline channel contracts over a real Agent Space Protocol connection."""

from __future__ import annotations

import asyncio
from collections import deque
import copy
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).resolve().parents[1])]

from agent_space import End, OutcomeError, Participant, generate_key
from agent_space.space import Failed, Refused, Uncertain

from harness_feishu import space as feishu
from harness_feishu import transport
from harness_feishu.transport import FeishuAPI


def event(mid="om_1", *, user="ou_person", chat="oc_group", kind="group", text="hello",
          mentions=None, message_type="text", content=None, event_id=None, **message_fields):
    """A platform envelope, including the SDK's JSON-encoded message content."""
    message = {"message_id": mid, "chat_id": chat, "chat_type": kind, "message_type": message_type,
               "content": json.dumps(content if content is not None else {"text": text}),
               "mentions": mentions or [], **message_fields}
    return {"schema": "2.0", "header": {"event_type": "im.message.receive_v1", "event_id": event_id or f"ev_{mid}"},
            "event": {"sender": {"sender_id": {"open_id": user}, "sender_type": "user"}, "message": message}}


def mention(user="ou_bot", key="@_user_1"):
    return {"key": key, "id": {"open_id": user}, "name": "Bot"}


class Platform:
    def __init__(self):
        self.sent = []
        self.cards_sent = []
        self.reactions = []
        self.deleted_reactions = []
        self.created_cards = []
        self.card_updates = []
        self.card_settings = []
        self.failure = None

    async def bot_info(self):
        return {"open_id": "ou_bot", "app_name": "Test bot"}

    async def send_text(self, chat, text, *, reply_to=None, in_thread=False):
        if self.failure:
            raise self.failure
        message_id = f"om_sent_{len(self.sent)}"
        self.sent.append({"chat": chat, "text": text, "reply_to": reply_to,
                          "in_thread": in_thread, "message_id": message_id})
        return {"message_id": message_id}

    async def send_card(self, chat, card, *, reply_to=None, in_thread=False):
        if self.failure:
            raise self.failure
        message_id = f"om_card_{len(self.cards_sent)}"
        self.cards_sent.append({"chat": chat, "card": card, "reply_to": reply_to,
                                "in_thread": in_thread, "message_id": message_id})
        return {"message_id": message_id}

    async def add_reaction(self, message_id, emoji):
        if self.failure:
            raise self.failure
        reaction_id = f"rx_{len(self.reactions)}"
        self.reactions.append({"message_id": message_id, "emoji": emoji, "reaction_id": reaction_id})
        return {"reaction_id": reaction_id}

    async def delete_reaction(self, message_id, reaction_id):
        if self.failure:
            raise self.failure
        self.deleted_reactions.append({"message_id": message_id, "reaction_id": reaction_id})
        return {"reaction_id": reaction_id}

    async def create_card(self, card):
        if self.failure:
            raise self.failure
        card_id = f"card_{len(self.created_cards)}"
        self.created_cards.append({"card_id": card_id, "card": card})
        return {"card_id": card_id}

    async def update_card_content(self, card_id, element_id, content, *, sequence, uuid_str=None):
        if self.failure:
            raise self.failure
        self.card_updates.append({"card_id": card_id, "element_id": element_id,
                                  "content": content, "sequence": sequence})
        return {}

    async def update_card_settings(self, card_id, settings, *, sequence, uuid_str=None):
        if self.failure:
            raise self.failure
        self.card_settings.append({"card_id": card_id, "settings": settings, "sequence": sequence})
        return {}

    async def groups(self):
        return [{"group": "oc_group", "name": "Research"}, {"group": "oc_other", "name": "Other"}]


class Events:
    def __init__(self):
        self.done = asyncio.Event()

    async def run(self, on_event, on_online):
        self.on_event, self.on_online = on_event, on_online
        on_online(True)
        try:
            await self.done.wait()
        finally:
            on_online(False)

    def push(self, envelope):
        self.on_event(envelope)

    async def close(self):
        self.done.set()


class World:
    def __init__(self, *, dm="pairing", groups=None, owner=None, paired=None, ack_emoji="", api=None):
        self.initial = {"identity": "default", "app_id": "cli_test", "domain": "feishu", "dm": dm,
                        "groups": groups or {}, "owner": owner, "paired": paired or [], "ack_emoji": ack_emoji}
        self._custom_api = api

    async def __aenter__(self):
        self.folder = tempfile.TemporaryDirectory()
        self.config = Path(self.folder.name) / "feishu.json"
        self.config.write_text(json.dumps(self.initial), encoding="utf-8")
        self.settings = feishu.Settings(self.config)
        self.api = self._custom_api if self._custom_api is not None else Platform()
        self.events = Events()
        self.owner_key = generate_key()
        self.channel = feishu.FeishuSpace("cli_test", app_secret="fixture-secret", settings=self.settings,
                                         api=self.api, events=self.events, owner_identity=self.owner_key.identity)
        self.ready = asyncio.Event()
        self.task = asyncio.create_task(self.channel.serve("ws://127.0.0.1:0", self._ready))
        await asyncio.wait_for(self.ready.wait(), 5)
        await self.until(lambda: self.channel.online)
        self.member = await Participant.connect(self.address, key=generate_key())
        await self.member.join("member")
        self.received = []
        self.member.on("event", self.received.append)
        await self.member.subscribe()
        self.owners = []
        return self

    def _ready(self, address):
        self.address = address
        self.ready.set()

    async def owner(self):
        participant = await Participant.connect(self.address, key=self.owner_key)
        await participant.join("owner")
        self.owners.append(participant)
        return participant

    async def until(self, predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.005)

    async def flush(self):
        await self.member.observe()
        await asyncio.sleep(0)

    def messages(self):
        return [e["data"] for e in self.received if e["type"] == "feishu.message"]

    def of_type(self, name):
        return [e["data"] for e in self.received if e["type"] == name]

    async def __aexit__(self, *exc):
        for owner in self.owners:
            await owner.close()
        await self.member.close()
        await self.channel.space.close()
        await asyncio.wait_for(self.task, 5)
        self.folder.cleanup()


class Chats(unittest.IsolatedAsyncioTestCase):
    async def test_only_entered_groups_are_recorded_and_mentions_address_the_bot(self):
        async with World(groups={"oc_group": "mention"}) as w:
            w.events.push(event("om_outside", chat="oc_other", mentions=[mention()]))
            w.events.push(event("om_plain"))
            w.events.push(event("om_other_mention", text="@_user_1 hi", mentions=[mention("ou_other")]))
            w.events.push(event("om_bot_mention", text="@_user_1 hi", mentions=[mention()]))
            await w.until(lambda: len(w.messages()) == 3)
            self.assertEqual([m["chat"] for m in w.messages()], ["group:oc_group"] * 3)
            self.assertEqual([m["addressed"] for m in w.messages()], [False, False, True])
            self.assertNotIn("@_user_1", w.messages()[-1]["text"])

    async def test_all_mode_addresses_unmentioned_messages(self):
        async with World(groups={"oc_group": "all"}) as w:
            w.events.push(event())
            await w.until(lambda: len(w.messages()) == 1)
            self.assertTrue(w.messages()[0]["addressed"])
            self.assertFalse(w.messages()[0]["named"])

    async def test_event_and_message_ids_both_deduplicate_after_reconnect(self):
        async with World(groups={"oc_group": "all"}) as w:
            original = event("om_first", event_id="ev_first")
            w.events.push(original)
            w.events.on_online(False)
            w.events.on_online(True)
            w.events.push(copy.deepcopy(original))
            w.events.push(event("om_first", event_id="ev_redelivery"))
            w.events.push(event("om_different", event_id="ev_first"))
            w.events.push(event("om_next"))
            await w.until(lambda: len(w.messages()) == 2)
            self.assertEqual([m["message_id"] for m in w.messages()], ["om_first", "om_next"])

    async def test_post_payloads_preserve_readable_text_and_mentions(self):
        async with World(groups={"oc_group": "mention"}) as w:
            nodes = [[{"tag": "at", "user_id": []}, {"tag": "at", "user_id": "ou_bot"},
                      {"tag": "text", "text": " summary "},
                      {"tag": "a", "text": "paper", "href": "https://example.com/paper"}]]
            w.events.push(event("om_post", message_type="post", mentions=[mention()],
                                content={"title": "Review", "content": nodes}))
            w.events.push(event("om_localized", message_type="post", mentions=[mention()],
                                content={"en_us": {"title": "Review", "content": nodes}}))
            await w.until(lambda: len(w.messages()) == 2)
            for message in w.messages():
                self.assertTrue(message["addressed"])
                self.assertIn("Review", message["text"])
                self.assertIn("summary", message["text"])
                self.assertIn("paper", message["text"])
                self.assertIn("https://example.com/paper", message["text"])

    async def test_malformed_and_self_events_do_not_interrupt_receiving(self):
        async with World(groups={"oc_group": "all"}) as w:
            for payload in ({}, {"header": []}, {"event": []}, event("om_bad", content=[]),
                            event("om_self", user="ou_bot"), event("om_image", message_type="image")):
                w.events.push(payload)
            invalid_json = event("om_bad_json")
            invalid_json["event"]["message"]["content"] = "{"
            w.events.push(invalid_json)
            w.events.push(event("om_valid"))
            await w.until(lambda: len(w.messages()) == 1)
            self.assertEqual(w.messages()[0]["message_id"], "om_valid")

    async def test_reply_to_bot_addresses_it_and_preserves_topic_thread(self):
        async with World(groups={"oc_group": "mention"}) as w:
            w.events.push(event("om_topic", mentions=[mention()], thread_id="omt_thread", root_id="om_root"))
            await w.until(lambda: len(w.messages()) == 1)
            first = await w.member.act("feishu.reply", w.messages()[0]["message"], {"text": "hello"})
            self.assertIs(first.end, End.DONE)
            self.assertEqual(w.api.sent[-1]["reply_to"], "om_topic")
            self.assertTrue(w.api.sent[-1]["in_thread"])
            w.events.push(event("om_reply", parent_id=first.result["message_id"], root_id="om_topic"))
            await w.until(lambda: len(w.messages()) == 2)
            self.assertTrue(w.messages()[-1]["addressed"])
            second = await w.member.act("feishu.reply", w.messages()[-1]["message"], {"text": "regular reply"})
            self.assertIs(second.end, End.DONE)
            self.assertFalse(w.api.sent[-1]["in_thread"])


class People(unittest.IsolatedAsyncioTestCase):
    async def test_only_configured_host_identity_can_take_owner_role(self):
        async with World() as w:
            outsider = await Participant.connect(w.address, key=generate_key())
            try:
                with self.assertRaises(OutcomeError) as caught:
                    await outsider.join("owner")
                self.assertEqual(caught.exception.outcome.reason.code, "forbidden")
            finally:
                await outsider.close()

    async def test_owner_code_is_private_one_use_and_invalidates_other_codes(self):
        async with World() as w:
            refused = await w.member.act("feishu.owner_code")
            self.assertEqual(refused.reason.code, "forbidden")
            owner = await w.owner()
            code = (await owner.act("feishu.owner_code")).result["code"]
            other_code = (await owner.act("feishu.owner_code")).result["code"]
            w.events.push(event("om_group_code", text=code))
            self.assertIsNone(w.settings.owner)
            w.events.push(event("om_superseded", kind="p2p", user="ou_attacker", text=code))
            self.assertIsNone(w.settings.owner)
            w.events.push(event("om_bind", kind="p2p", user="ou_owner", text=other_code))
            await w.until(lambda: len(w.of_type("feishu.owner_bound")) == 1)
            w.events.push(event("om_replay", kind="p2p", user="ou_attacker", text=other_code))
            w.events.push(event("om_owner_message", kind="p2p", user="ou_owner", text="hello"))
            await w.until(lambda: len(w.messages()) == 1)
            self.assertEqual(w.settings.owner, "ou_owner")
            self.assertEqual(w.messages()[0]["chat"], "private:ou_owner")
            self.assertTrue(w.messages()[0]["owner"])
            saved = w.config.read_text(encoding="utf-8")
            self.assertNotIn("fixture-secret", saved)
            self.assertNotIn("tenant_access_token", saved)
            self.assertEqual(feishu.Settings(w.config).app_id, "cli_test")
            self.assertEqual(feishu.Settings(w.config).domain, "feishu")

    async def test_expired_owner_codes_cannot_bind(self):
        async with World(dm="allowlist") as w:
            w.settings.owner_codes["EXPIRED"] = time.time() - 1
            w.events.push(event("om_expired", kind="p2p", text="EXPIRED"))
            await w.flush()
            self.assertIsNone(w.settings.owner)
            self.assertEqual(w.of_type("feishu.owner_bound"), [])

    async def test_stranger_pairing_requests_deduplicate_and_owner_can_approve_revoke(self):
        async with World() as w:
            incoming = event("om_stranger", kind="p2p", text="who are you?")
            w.events.push(incoming)
            w.events.push(copy.deepcopy(incoming))
            await w.until(lambda: len(w.of_type("feishu.pairing_requested")) == 1 and len(w.api.sent) == 1)
            request = w.of_type("feishu.pairing_requested")[0]
            self.assertIn(request["code"], w.api.sent[-1]["text"])
            self.assertEqual(w.messages(), [])
            owner = await w.owner()
            paired = await owner.act("feishu.pair", args={"code": request["code"]})
            self.assertIs(paired.end, End.DONE)
            self.assertEqual(paired.result["user"], "ou_person")
            w.events.push(event("om_allowed", kind="p2p", text="now?"))
            await w.until(lambda: len(w.messages()) == 1)
            revoked = await owner.act("feishu.unpair", args={"user": "ou_person"})
            self.assertIs(revoked.end, End.DONE)
            w.events.push(event("om_revoked", kind="p2p"))
            await w.flush()
            self.assertEqual(len(w.messages()), 1)

    async def test_dm_policies_keep_owner_and_paired_people_and_filter_strangers(self):
        for policy in ("allowlist", "off", "open"):
            with self.subTest(policy=policy):
                async with World(dm=policy, owner="ou_owner", paired=["ou_paired"]) as w:
                    w.events.push(event("om_owner", kind="p2p", user="ou_owner"))
                    w.events.push(event("om_paired", kind="p2p", user="ou_paired"))
                    w.events.push(event("om_stranger", kind="p2p", user="ou_stranger"))
                    count = 3 if policy == "open" else 2
                    await w.until(lambda: len(w.messages()) == count)
                    self.assertEqual(w.of_type("feishu.pairing_requested"), [])
                    self.assertTrue(all(m["addressed"] for m in w.messages()))


class Sending(unittest.IsolatedAsyncioTestCase):
    async def test_send_receipts_and_unknown_chats_have_typed_outcomes(self):
        async with World(groups={"oc_group": "mention"}) as w:
            sent = await w.member.act("feishu.send", "group:oc_group", {"text": "hello"})
            self.assertIs(sent.end, End.DONE)
            self.assertEqual(w.api.sent[-1]["chat"], "group:oc_group")
            unknown = await w.member.act("feishu.send", "group:oc_other", {"text": "hello"})
            self.assertEqual((unknown.end, unknown.reason.code), (End.REFUSED, "feishu.unknown_chat"))
            for failure, end in ((Failed("feishu.api", "platform rejected message"), End.FAILED),
                                 (Uncertain("feishu.timeout", "no response", known={"submitted": True},
                                            unconfirmed=["delivered"]), End.UNKNOWN)):
                w.api.failure = failure
                result = await w.member.act("feishu.send", "group:oc_group", {"text": "hello"})
                self.assertIs(result.end, end)
                self.assertEqual(result.reason.code, failure.code)

    async def test_groups_are_listed_with_owner_selected_modes(self):
        async with World(groups={"oc_group": "mention"}) as w:
            owner = await w.owner()
            groups = (await owner.act("feishu.groups")).result["groups"]
            self.assertEqual(groups, [{"group": "oc_group", "name": "Research", "entered": "mention"},
                                      {"group": "oc_other", "name": "Other", "entered": None}])
            self.assertIs((await owner.act("feishu.enter_group", args={"group": "oc_other", "mode": "all"})).end,
                          End.DONE)
            w.events.push(event("om_entered", chat="oc_other"))
            await w.until(lambda: len(w.messages()) == 1)
            self.assertTrue(w.messages()[0]["addressed"])
            self.assertIs((await owner.act("feishu.leave_group", args={"group": "oc_other"})).end, End.DONE)
            w.events.push(event("om_left", chat="oc_other"))
            await w.flush()
            self.assertEqual(len(w.messages()), 1)


class TokensAndAPI(unittest.IsolatedAsyncioTestCase):
    async def test_tokens_refresh_before_expiry_and_concurrent_calls_share_refresh(self):
        clock = [0.0]
        issued, used = [], []

        async def request(method, path, *, body=None, headers=None, query=None):
            if path.endswith("tenant_access_token/internal"):
                await asyncio.sleep(0)
                token = f"fixture-token-{len(issued)}"
                issued.append(token)
                return {"code": 0, "tenant_access_token": token, "expire": 100}
            used.append(headers["Authorization"])
            return {"code": 0, "data": {}}

        api = FeishuAPI("cli_test", "fixture-secret", request_json=request, clock=lambda: clock[0])
        await asyncio.gather(*(api.request("GET", "/open-apis/example") for _ in range(4)))
        self.assertEqual(len(issued), 1)
        self.assertEqual(used, ["Bearer fixture-token-0"] * 4)
        clock[0] = 80
        await api.request("GET", "/open-apis/example")
        self.assertEqual(len(issued), 1)
        clock[0] = 91
        await asyncio.gather(*(api.request("GET", "/open-apis/example") for _ in range(3)))
        self.assertEqual(len(issued), 2)
        self.assertEqual(used[-3:], ["Bearer fixture-token-1"] * 3)

    async def test_expired_platform_token_refreshes_once_and_retries(self):
        for code in (99991661, 99991663, 99991664, 99991665, 99991668):
            with self.subTest(code=code):
                tokens, requests = [], []

                async def request(method, path, *, body=None, headers=None, query=None):
                    if path.endswith("tenant_access_token/internal"):
                        token = f"fixture-token-{len(tokens)}"
                        tokens.append(token)
                        return {"code": 0, "tenant_access_token": token, "expire": 3600}
                    requests.append(headers["Authorization"])
                    return {"code": code, "msg": "expired"} if len(requests) == 1 else {"code": 0, "data": {"ok": True}}

                api = FeishuAPI("cli_test", "fixture-secret", request_json=request)
                receipt = await api.request("GET", "/open-apis/example")
                self.assertTrue(receipt["data"]["ok"])
                self.assertEqual(len(tokens), 2)
                self.assertEqual(requests, ["Bearer fixture-token-0", "Bearer fixture-token-1"])

    async def test_unconfirmed_delivery_is_unknown_and_never_retried(self):
        for failure in (TimeoutError("receipt lost"), IncompleteRead(b'{"code":', 100)):
            with self.subTest(failure=type(failure).__name__):
                deliveries = []

                async def request(method, path, *, body=None, headers=None, query=None):
                    if path.endswith("tenant_access_token/internal"):
                        return {"code": 0, "tenant_access_token": "fixture-token", "expire": 3600}
                    deliveries.append((method, path, body))
                    raise failure

                api = FeishuAPI("cli_test", "fixture-secret", request_json=request)
                with self.assertRaises(Uncertain) as caught:
                    await api.send_text("group:oc_group", "hello")
                self.assertEqual(caught.exception.code, "feishu.delivery_unknown")
                self.assertEqual(len(deliveries), 1)
                self.assertEqual(json.loads(deliveries[0][2]["content"]), {"text": "hello"})

    async def test_auth_transport_failure_refuses_before_dispatching_message(self):
        paths = []

        async def request(method, path, *, body=None, headers=None, query=None):
            paths.append(path)
            raise TimeoutError("authentication unavailable")

        api = FeishuAPI("cli_test", "fixture-secret", request_json=request)
        with self.assertRaises(Refused) as caught:
            await api.send_text("group:oc_group", "hello")
        self.assertEqual(caught.exception.code, "feishu.auth_failed")
        self.assertEqual(len(paths), 1)
        self.assertTrue(paths[0].endswith("tenant_access_token/internal"))

    async def test_platform_rejections_preserve_error_code_and_are_not_retried(self):
        calls = []

        async def request(method, path, *, body=None, headers=None, query=None):
            if path.endswith("tenant_access_token/internal"):
                return {"code": 0, "tenant_access_token": "fixture-token", "expire": 3600}
            calls.append(path)
            return {"code": 230002, "msg": "bot is not in this chat"}

        api = FeishuAPI("cli_test", "fixture-secret", request_json=request)
        with self.assertRaises(Failed) as caught:
            await api.send_text("group:oc_group", "hello")
        self.assertEqual(caught.exception.code, "feishu.api_error")
        self.assertEqual(caught.exception.data["code"], 230002)
        self.assertEqual(len(calls), 1)

    async def test_bot_identity_uses_top_level_bot_and_thread_reply_uses_reply_endpoint(self):
        requests = []

        async def request(method, path, *, body=None, headers=None, query=None):
            if path.endswith("tenant_access_token/internal"):
                return {"code": 0, "tenant_access_token": "fixture-token", "expire": 3600}
            requests.append((method, path, body))
            if path.endswith("bot/v3/info"):
                return {"code": 0, "bot": {"open_id": "ou_bot", "app_name": "Test"}}
            return {"code": 0, "data": {"message_id": "om_reply"}}

        api = FeishuAPI("cli_test", "fixture-secret", request_json=request)
        self.assertEqual((await api.bot_info())["open_id"], "ou_bot")
        result = await api.send_text("group:oc_group", "hello", reply_to="om_original", in_thread=True)
        self.assertEqual(result["message_id"], "om_reply")
        self.assertEqual(requests[-1][0:2], ("POST", "/open-apis/im/v1/messages/om_original/reply"))
        self.assertTrue(requests[-1][2]["reply_in_thread"])
        self.assertTrue(requests[-1][2]["uuid"])


class HTTPFixture:
    """A loopback platform that records the actual urllib wire requests."""

    def __init__(self, *responses):
        self.responses = deque(responses)
        self.requests = []
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_request(self):
                url = urlsplit(self.path)
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                fixture.requests.append({"method": self.command, "path": url.path,
                                         "query": parse_qs(url.query),
                                         "authorization": self.headers.get("Authorization"),
                                         "content_type": self.headers.get("Content-Type"),
                                         "body": json.loads(raw) if raw else None})
                status, payload = fixture.responses.popleft() if fixture.responses else (500, "unexpected request")
                encoded = json.dumps(payload).encode("utf-8") if isinstance(payload, dict) else payload.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json" if isinstance(payload, dict) else "text/plain")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            do_GET = handle_request
            do_POST = handle_request
            do_PUT = handle_request
            do_PATCH = handle_request
            do_DELETE = handle_request

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.01), daemon=True)

    def __enter__(self):
        self.thread.start()
        address, port = self.server.server_address
        self.patch = mock.patch.dict(transport.DOMAINS, {"feishu": f"http://{address}:{port}"})
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


TOKEN_RECEIPT = {"code": 0, "tenant_access_token": "loopback-token", "expire": 3600}


class HTTPTransport(unittest.IsolatedAsyncioTestCase):
    async def test_real_http_authentication_create_private_and_thread_reply_requests(self):
        receipts = [(200, TOKEN_RECEIPT)] + [
            (200, {"code": 0, "data": {"message_id": mid}}) for mid in ("om_group", "om_private", "om_reply")]
        with HTTPFixture(*receipts) as platform:
            api = FeishuAPI("cli_test", "fixture-secret")
            group = await api.send_text("group:oc_group", "你好 research")
            private = await api.send_text("private:ou_person", "hello")
            reply = await api.send_text("group:oc_group", "answer", reply_to="om_original", in_thread=True)
        auth, create, dm, threaded = platform.requests
        self.assertEqual([group["message_id"], private["message_id"], reply["message_id"]],
                         ["om_group", "om_private", "om_reply"])
        self.assertEqual((auth["method"], auth["path"], auth["body"]),
                         ("POST", "/open-apis/auth/v3/tenant_access_token/internal",
                          {"app_id": "cli_test", "app_secret": "fixture-secret"}))
        self.assertIsNone(auth["authorization"])
        for request in (create, dm, threaded):
            self.assertEqual(request["authorization"], "Bearer loopback-token")
            self.assertEqual(request["content_type"], "application/json")
            self.assertEqual(request["method"], "POST")
            self.assertEqual(request["body"]["msg_type"], "text")
        self.assertEqual((create["path"], create["query"], create["body"]["receive_id"]),
                         ("/open-apis/im/v1/messages", {"receive_id_type": ["chat_id"]}, "oc_group"))
        self.assertEqual(json.loads(create["body"]["content"]), {"text": "你好 research"})
        self.assertEqual((dm["query"], dm["body"]["receive_id"]),
                         ({"receive_id_type": ["open_id"]}, "ou_person"))
        self.assertEqual(threaded["path"], "/open-apis/im/v1/messages/om_original/reply")
        self.assertEqual(threaded["query"], {})
        self.assertNotIn("receive_id", threaded["body"])
        self.assertTrue(threaded["body"]["reply_in_thread"])
        self.assertEqual(json.loads(threaded["body"]["content"]), {"text": "answer"})
        self.assertEqual(len({r["body"]["uuid"] for r in (create, dm, threaded)}), 3)
        self.assertFalse(platform.responses)

    async def test_real_http_groups_follow_pagination_and_encode_page_tokens(self):
        with HTTPFixture(
            (200, TOKEN_RECEIPT),
            (200, {"code": 0, "data": {"items": [{"chat_id": "oc_first", "name": "Research"}],
                                       "has_more": True, "page_token": "next page/+?"}}),
            (200, {"code": 0, "data": {"items": [{"chat_id": "oc_second"}], "has_more": False}}),
        ) as platform:
            groups = await FeishuAPI("cli_test", "fixture-secret").groups()
        self.assertEqual(groups, [{"group": "oc_first", "name": "Research"},
                                  {"group": "oc_second", "name": "oc_second"}])
        first, second = platform.requests[1:]
        self.assertEqual((first["method"], first["path"], first["query"]),
                         ("GET", "/open-apis/im/v1/chats", {"page_size": ["100"], "user_id_type": ["open_id"]}))
        self.assertEqual(second["query"], {**first["query"], "page_token": ["next page/+?"]})
        self.assertEqual(second["authorization"], "Bearer loopback-token")
        self.assertFalse(platform.responses)

    async def test_http_error_receipts_keep_platform_failure_and_uncertain_delivery_distinct(self):
        with HTTPFixture((200, TOKEN_RECEIPT),
                         (403, {"code": 230002, "msg": "bot is not in this chat"}),
                         (502, "upstream receipt unavailable")) as platform:
            api = FeishuAPI("cli_test", "fixture-secret")
            with self.assertRaises(Failed) as rejected:
                await api.send_text("group:oc_group", "rejected")
            with self.assertRaises(Uncertain) as uncertain:
                await api.send_text("group:oc_group", "possibly delivered")
        self.assertEqual(rejected.exception.code, "feishu.api_error")
        self.assertEqual(rejected.exception.data, {"code": 230002})
        self.assertIn("bot is not in this chat", rejected.exception.text)
        self.assertEqual(uncertain.exception.code, "feishu.delivery_unknown")
        self.assertEqual(uncertain.exception.known, {"handed_to_http": True})
        self.assertEqual(uncertain.exception.unconfirmed, ["delivered"])
        self.assertEqual(len(platform.requests), 3)
        self.assertFalse(platform.responses)

    async def test_real_http_reactions_card_json_2_and_cardkit_streaming_requests(self):
        with HTTPFixture(
            (200, TOKEN_RECEIPT),
            (200, {"code": 0, "data": {"reaction_id": "rx_live"}}),
            (200, {"code": 0, "data": {"reaction_id": "rx_live"}}),
            (200, {"code": 0, "data": {"card_id": "7371713483664506900"}}),
            (200, {"code": 0, "data": {"message_id": "om_card_live"}}),
            (200, {"code": 0, "data": {}}),
            (200, {"code": 0, "data": {}}),
        ) as platform:
            api = FeishuAPI("cli_test", "fixture-secret")
            added = await api.add_reaction("om_1", "Typing")
            await api.delete_reaction("om_1", added["reaction_id"])
            card_json = transport.build_markdown_card("Hello", title="Live", streaming=True, summary="Generating")
            created = await api.create_card(card_json)
            sent = await api.send_card("group:oc_group", {"type": "card", "data": {"card_id": created["card_id"]}})
            await api.update_card_content(created["card_id"], "md_body", "Hello world", sequence=1)
            await api.update_card_settings(created["card_id"], {"config": {"streaming_mode": False}}, sequence=2)
        _, add_rx, del_rx, create_req, send_req, put_req, patch_req = platform.requests
        self.assertEqual((add_rx["method"], add_rx["path"], add_rx["body"]),
                         ("POST", "/open-apis/im/v1/messages/om_1/reactions",
                          {"reaction_type": {"emoji_type": "Typing"}}))
        self.assertEqual((del_rx["method"], del_rx["path"]),
                         ("DELETE", "/open-apis/im/v1/messages/om_1/reactions/rx_live"))
        self.assertEqual((create_req["method"], create_req["path"]), ("POST", "/open-apis/cardkit/v1/cards"))
        self.assertEqual(create_req["body"]["type"], "card_json")
        self.assertEqual(json.loads(create_req["body"]["data"])["schema"], "2.0")
        self.assertEqual((send_req["method"], send_req["path"], send_req["body"]["msg_type"]),
                         ("POST", "/open-apis/im/v1/messages", "interactive"))
        self.assertEqual(sent["message_id"], "om_card_live")
        self.assertEqual(json.loads(send_req["body"]["content"]),
                         {"type": "card", "data": {"card_id": "7371713483664506900"}})
        self.assertEqual((put_req["method"], put_req["path"]),
                         ("PUT", "/open-apis/cardkit/v1/cards/7371713483664506900/elements/md_body/content"))
        self.assertEqual((put_req["body"]["content"], put_req["body"]["sequence"]), ("Hello world", 1))
        self.assertEqual((patch_req["method"], patch_req["path"]),
                         ("PATCH", "/open-apis/cardkit/v1/cards/7371713483664506900/settings"))
        self.assertEqual(json.loads(patch_req["body"]["settings"]), {"config": {"streaming_mode": False}})
        self.assertEqual(patch_req["body"]["sequence"], 2)
        self.assertFalse(platform.responses)


class ReactionsCardsAndStreaming(unittest.IsolatedAsyncioTestCase):
    async def test_react_and_unreact_verbs_validate_messages_and_call_platform(self):
        async with World(groups={"oc_group": "all"}) as w:
            w.events.push(event("om_react", text="ping"))
            await w.until(lambda: len(w.messages()) == 1)
            msg_id = w.messages()[0]["message"]
            added = await w.member.act("feishu.react", msg_id, {"emoji": "Typing"})
            self.assertIs(added.end, End.DONE)
            self.assertEqual(added.result["reaction_id"], "rx_0")
            self.assertEqual(w.api.reactions, [{"message_id": "om_react", "emoji": "Typing", "reaction_id": "rx_0"}])
            removed = await w.member.act("feishu.unreact", msg_id, {"reaction_id": "rx_0"})
            self.assertIs(removed.end, End.DONE)
            self.assertEqual(w.api.deleted_reactions, [{"message_id": "om_react", "reaction_id": "rx_0"}])
            missing = await w.member.act("feishu.react", "msg:om_missing", {"emoji": "DONE"})
            self.assertEqual((missing.end, missing.reason.code), (End.REFUSED, "feishu.unknown_message"))

    async def test_auto_ack_reacts_on_addressed_messages_and_clears_on_reply(self):
        async with World(groups={"oc_group": "mention"}, ack_emoji="Typing") as w:
            w.events.push(event("om_unaddressed", text="chatter"))
            w.events.push(event("om_addressed", text="@_user_1 help", mentions=[mention()]))
            await w.until(lambda: len(w.messages()) == 2 and len(w.api.reactions) == 1)
            self.assertEqual(w.api.reactions, [{"message_id": "om_addressed", "emoji": "Typing", "reaction_id": "rx_0"}])
            replied = await w.member.act("feishu.reply", "msg:om_addressed", {"text": "done"})
            self.assertIs(replied.end, End.DONE)
            await w.until(lambda: len(w.api.deleted_reactions) == 1)
            self.assertEqual(w.api.deleted_reactions, [{"message_id": "om_addressed", "reaction_id": "rx_0"}])

    async def test_send_card_and_reply_card_support_markdown_and_raw_card_and_preserve_thread(self):
        async with World(groups={"oc_group": "mention"}) as w:
            w.events.push(event("om_card_topic", mentions=[mention()], thread_id="omt_1", root_id="om_root"))
            await w.until(lambda: len(w.messages()) == 1)

            sent = await w.member.act("feishu.send_card", "group:oc_group",
                                      {"markdown": "**Status**: ok", "title": "Report", "template": "green"})
            self.assertIs(sent.end, End.DONE)
            card = w.api.cards_sent[-1]["card"]
            self.assertEqual(card["schema"], "2.0")
            self.assertEqual(card["header"]["title"]["content"], "Report")
            self.assertEqual(card["header"]["template"], "green")
            self.assertEqual(card["body"]["elements"][0]["content"], "**Status**: ok")

            raw_card = {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "custom"}]}}
            replied = await w.member.act("feishu.reply_card", "msg:om_card_topic", {"card": raw_card})
            self.assertIs(replied.end, End.DONE)
            self.assertEqual(w.api.cards_sent[-1]["reply_to"], "om_card_topic")
            self.assertTrue(w.api.cards_sent[-1]["in_thread"])
            self.assertEqual(w.api.cards_sent[-1]["card"], raw_card)

            for bad_args in ({}, {"markdown": "hi", "card": raw_card}):
                rejected = await w.member.act("feishu.send_card", "group:oc_group", bad_args)
                self.assertEqual((rejected.end, rejected.reason.code), (End.REFUSED, "feishu.invalid_card"))

    async def test_stream_lifecycle_increments_sequence_exposes_card_in_observe_and_blocks_after_finish(self):
        async with World(groups={"oc_group": "mention"}, ack_emoji="OnIt") as w:
            w.events.push(event("om_stream_src", mentions=[mention()], thread_id="omt_s"))
            await w.until(lambda: len(w.messages()) == 1 and len(w.api.reactions) == 1)

            started = await w.member.act("feishu.stream_start", "group:oc_group",
                                         {"text": "Thinking...", "title": "Assistant", "reply_to": "msg:om_stream_src",
                                          "summary": "Generating"})
            self.assertIs(started.end, End.DONE)
            card_ref = started.result["card"]
            self.assertEqual(card_ref, "card:card_0")
            self.assertTrue(w.api.created_cards[0]["card"]["config"]["streaming_mode"])
            self.assertEqual(w.api.cards_sent[0]["card"], {"type": "card", "data": {"card_id": "card_0"}})
            self.assertEqual(w.api.cards_sent[0]["reply_to"], "om_stream_src")
            self.assertTrue(w.api.cards_sent[0]["in_thread"])
            await w.until(lambda: len(w.api.deleted_reactions) == 1)

            obs = await w.member.observe()
            cards = [t for t in obs["structure"]["things"] if t["type"] == "feishu.card"]
            self.assertEqual(len(cards), 1)
            self.assertTrue(cards[0]["streaming"])
            self.assertNotIn("sequence", cards[0])

            up1 = await w.member.act("feishu.stream_update", card_ref, {"text": "Step 1"})
            up2 = await w.member.act("feishu.stream_update", card_ref, {"text": "Step 1\nStep 2"})
            self.assertEqual((up1.end, up1.result["sequence"]), (End.DONE, 1))
            self.assertEqual((up2.end, up2.result["sequence"]), (End.DONE, 2))

            done = await w.member.act("feishu.stream_finish", card_ref,
                                      {"text": "Final answer", "summary": "Final answer"})
            self.assertEqual((done.end, done.result["sequence"], done.result["streaming"]), (End.DONE, 4, False))
            self.assertEqual([u["sequence"] for u in w.api.card_updates], [1, 2, 3])
            self.assertEqual(w.api.card_updates[-1]["content"], "Final answer")
            self.assertEqual(w.api.card_settings[-1], {
                "card_id": "card_0",
                "settings": {"config": {"streaming_mode": False, "summary": {"content": "Final answer"}}},
                "sequence": 4,
            })

            after = await w.member.act("feishu.stream_update", card_ref, {"text": "late"})
            self.assertEqual((after.end, after.reason.code), (End.REFUSED, "feishu.stream_closed"))
            unknown = await w.member.act("feishu.stream_finish", "card:missing", {})
            self.assertEqual((unknown.end, unknown.reason.code), (End.REFUSED, "feishu.unknown_card"))

    async def test_stream_cache_evicts_finished_cards_before_active_streams(self):
        async with World(groups={"oc_group": "all"}) as w:
            active = await w.member.act("feishu.stream_start", "group:oc_group", {"text": "initial"})
            self.assertIs(active.end, End.DONE)
            active_ref = active.result["card"]
            for i in range(feishu.STREAM_CARD_LIMIT):
                started = await w.member.act("feishu.stream_start", "group:oc_group", {"text": f"tmp {i}"})
                self.assertIs(started.end, End.DONE)
                finished = await w.member.act("feishu.stream_finish", started.result["card"], {})
                self.assertIs(finished.end, End.DONE)
            updated = await w.member.act("feishu.stream_update", active_ref, {"text": "still alive"})
            self.assertEqual((updated.end, updated.result["sequence"]), (End.DONE, 1))
            finished = await w.member.act("feishu.stream_finish", active_ref, {"text": "done"})
            self.assertEqual((finished.end, finished.result["sequence"], finished.result["streaming"]),
                             (End.DONE, 3, False))

    async def test_stream_finish_records_content_update_when_settings_patch_fails_or_is_uncertain(self):
        cases = (
            ("forbidden", (403, {"code": 230002, "msg": "forbidden"}), End.FAILED, "feishu.api_error"),
            ("lost_receipt", (502, "bad gateway"), End.UNKNOWN, "feishu.delivery_unknown"),
        )
        for name, patch_response, expected_end, expected_code in cases:
            with (
                self.subTest(case=name),
                HTTPFixture(
                    (200, TOKEN_RECEIPT),
                    (200, {"code": 0, "bot": {"open_id": "ou_bot", "app_name": "Test"}}),
                    (200, {"code": 0, "data": {"card_id": f"card_{name}"}}),
                    (200, {"code": 0, "data": {"message_id": f"om_{name}"}}),
                    (200, {"code": 0, "data": {}}),
                    patch_response,
                ) as platform,
            ):
                api = FeishuAPI("cli_test", "fixture-secret")
                async with World(groups={"oc_group": "all"}, api=api) as w:
                    started = await w.member.act("feishu.stream_start", "group:oc_group", {"text": "start"})
                    self.assertIs(started.end, End.DONE)
                    card_ref = started.result["card"]
                    outcome = await w.member.act("feishu.stream_finish", card_ref, {"text": "final text"})
                    self.assertIs(outcome.end, expected_end)
                    self.assertEqual(outcome.reason.code, expected_code)
                    self.assertEqual(len(outcome.effects), 1)
                    self.assertEqual(outcome.effects[0]["kind"], "content_updated")
                    self.assertEqual(outcome.effects[0]["card"], card_ref)
                    self.assertEqual(outcome.effects[0]["sequence"], 1)
                    if expected_end is End.UNKNOWN:
                        self.assertEqual(outcome.unconfirmed, ["streaming_stopped"])
                        self.assertIn("feishu.delivery_unknown",
                                      feishu.VOCABULARY["verbs"]["feishu.stream_finish"]["reasons"])
                        self.assertIn("unknown",
                                      feishu.VOCABULARY["verbs"]["feishu.stream_finish"]["outcomes"])
                    self.assertFalse(platform.responses)

    async def test_add_reaction_without_reaction_id_is_unknown(self):
        with HTTPFixture(
            (200, TOKEN_RECEIPT),
            (200, {"code": 0, "bot": {"open_id": "ou_bot", "app_name": "Test"}}),
            (200, {"code": 0, "data": {}}),
        ) as platform:
            api = FeishuAPI("cli_test", "fixture-secret")
            async with World(groups={"oc_group": "all"}, api=api) as w:
                w.events.push(event("om_no_rx_id", text="ping"))
                await w.until(lambda: len(w.messages()) == 1)
                outcome = await w.member.act("feishu.react", w.messages()[0]["message"], {"emoji": "Typing"})
                self.assertIs(outcome.end, End.UNKNOWN)
                self.assertEqual(outcome.reason.code, "feishu.delivery_unknown")
                self.assertEqual(outcome.known, {"accepted": True})
                self.assertEqual(outcome.unconfirmed, ["reaction_id"])
                self.assertFalse(platform.responses)

    async def test_invalid_emoji_and_reaction_codes_are_in_vocabulary_and_refused(self):
        self.assertIn("feishu.invalid_emoji", feishu.VOCABULARY["verbs"]["feishu.react"]["reasons"])
        self.assertIn("feishu.invalid_reaction", feishu.VOCABULARY["verbs"]["feishu.unreact"]["reasons"])
        async with World(groups={"oc_group": "all"}) as w:
            w.events.push(event("om_bad_rx", text="ping"))
            await w.until(lambda: len(w.messages()) == 1)
            msg_id = w.messages()[0]["message"]
            bad_emoji = await w.member.act("feishu.react", msg_id, {"emoji": " "})
            self.assertEqual((bad_emoji.end, bad_emoji.reason.code), (End.REFUSED, "feishu.invalid_emoji"))
            bad_rx = await w.member.act("feishu.unreact", msg_id, {"reaction_id": " "})
            self.assertEqual((bad_rx.end, bad_rx.reason.code), (End.REFUSED, "feishu.invalid_reaction"))


class ChannelDeclaration(unittest.TestCase):
    def test_frontend_contract_fields_and_operations_match_runtime_vocabulary(self):
        path = Path(__file__).resolve().parents[1] / "spaces" / "feishu.toml"
        with path.open("rb") as source:
            declaration = tomllib.load(source)
        channel = declaration["channel"]
        fields = {field["id"]: field for field in channel["fields"]}
        self.assertEqual(len(fields), len(channel["fields"]))
        self.assertEqual((fields["app_id"]["kind"], fields["app_id"]["required"]), ("text", True))
        self.assertEqual((fields["app_secret"]["kind"], fields["app_secret"]["required"], fields["app_secret"]["env"]),
                         ("secret", True, "HARNESS_FEISHU_APP_SECRET"))
        self.assertEqual(fields["domain"]["kind"], "choice")
        self.assertEqual({c["value"] for c in fields["domain"]["choices"]}, {"feishu", "lark"})
        self.assertEqual(fields["domain"]["default"], "feishu")
        self.assertEqual(fields["dm"]["kind"], "choice")
        self.assertEqual({c["value"] for c in fields["dm"]["choices"]}, {"pairing", "allowlist", "open", "off"})
        self.assertEqual(fields["dm"]["default"], "pairing")
        self.assertEqual({c["value"] for c in channel["groups"]["modes"]}, {"mention", "all"})
        for text in [channel["name"], channel["about"], *[f["label"] for f in fields.values()]]:
            self.assertTrue(text["en"])
            self.assertTrue(text["zh"])
        verb_keys = {"groups": ("list", "enter", "leave"), "owner": ("code",),
                     "pairing": ("approve", "revoke"), "messages": ("reply", "send")}
        event_keys = {"login": ("online",), "owner": ("bound",), "pairing": ("requested",), "messages": ("event",)}
        for section, keys in verb_keys.items():
            for key in keys:
                self.assertIn(channel[section][key], feishu.VOCABULARY["verbs"], f"{section}.{key}")
        for section, keys in event_keys.items():
            for key in keys:
                self.assertIn(channel[section][key], feishu.VOCABULARY["events"], f"{section}.{key}")


if __name__ == "__main__":
    unittest.main()
