"""A reply-only DingTalk channel backed by Agent Space Protocol."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from collections import OrderedDict
from pathlib import Path

from agent_space.space import Failed, Refused, Space, Uncertain
from agent_space.util import now

from .transport import DeliveryUnknown, Rejected, Stream, valid_reply_url

RECENT = 100
SEEN = 2048
TEXT_LIMIT = 4000

CONFIG = {
    "allowed_senders": "Comma-separated private sender IDs; empty denies all and * enables all.",
    "allowed_groups": "Comma-separated group conversation IDs; empty denies all and * enables all.",
}

VOCABULARY = {
    "namespaces": {"dingtalk": {"version": "0.1.0", "line": "A DingTalk Stream Mode account"}},
    "types": {
        "dingtalk.account": {"line": "DingTalk channel connection status."},
        "dingtalk.chat": {"line": "A private or group conversation with a received message."},
        "dingtalk.message": {"line": "An incoming DingTalk text message."},
    },
    "verbs": {
        "dingtalk.reply": {
            "line": "Send a text reply to the DingTalk conversation of a received message.",
            "object": "dingtalk.message",
            "params": {
                "type": "object",
                "properties": {"text": {"type": "string", "minLength": 1, "maxLength": TEXT_LIMIT}},
                "required": ["text"],
                "additionalProperties": False,
            },
            "effect": "send",
            "default": {"end": "refused"},
            "stale": "allow",
            "outcomes": ["done", "refused", "failed", "unknown"],
            "reasons": ["dingtalk.unavailable", "dingtalk.reply_rejected", "dingtalk.delivery_unknown"],
        },
    },
    "events": {
        "dingtalk.online": {"line": "The Stream connection went online or offline.", "perceived": "all"},
        "dingtalk.connection_failed": {"line": "The Stream connection failed and will retry.", "perceived": "all"},
        "dingtalk.message": {"line": "A private text message or group mention arrived.", "perceived": "all"},
        "dingtalk.sent": {"line": "A reply was sent.", "perceived": "all"},
    },
    "forms": {"text": {"media": "text/plain", "line": "Recent received messages, one per line."}},
}


def _ident(value):
    return isinstance(value, str) and 0 < len(value) <= 512 and not any(c.isspace() for c in value)


def _one_line(value):
    return " ".join(value.splitlines())


def _read_policy(path):
    data = json.loads(path.read_text(encoding="utf-8")) if path and path.is_file() else {}
    if not isinstance(data, dict):
        raise ValueError("configuration must be a JSON object")
    result = {}
    for key in CONFIG:
        value = data.get(key)
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a comma-separated string")
        ids = frozenset(item.strip() for item in value.split(",") if item.strip())
        if not all(_ident(item) for item in ids) or "*" in ids and len(ids) != 1:
            raise ValueError(f"{key} needs valid IDs or a single *")
        result[key] = ids
    return result


class DingTalkSpace:
    def __init__(self, stream, *, allowed_senders=(), allowed_groups=(), clock=time.time):
        self.stream = stream
        self._clock = clock
        self._senders, self._groups = frozenset(allowed_senders), frozenset(allowed_groups)
        self.online = False
        self._messages = OrderedDict()
        self._replies = {}
        self._seen = OrderedDict()
        self.space = Space(
            capabilities={
                "state": "external", "lifetime": "lasting",
                "participants": {
                    "roles": {
                        "member": {"line": "Reply to messages.", "verbs": ["dingtalk.reply"]},
                        "guest": {"line": "Read-only observer.", "verbs": []},
                    },
                    "default_role": "member", "outside": True,
                },
                "forms": ["text"],
            },
            vocabulary=VOCABULARY,
        )
        handlers = self.space.handlers
        handlers.observe = self._observe
        handlers.verbs["dingtalk.reply"] = self._reply

    def _observe(self, ctx):
        confirmed = now()
        account = {"id": "account", "type": "dingtalk.account", "online": self.online, "confirmed": confirmed}
        messages = list(self._messages.values())
        chats = {
            m["chat"]: {
                "id": m["chat"], "type": "dingtalk.chat",
                "kind": m["chat"].split(":", 1)[0],
            }
            for m in messages
        }
        value = {"structure": {"things": [account, *chats.values(), *messages]}, "confirmed": confirmed}
        if "text" in ctx.forms:
            lines = [f"[{m['chat']}] {_one_line(m['name'])}: {_one_line(m['text'])}" for m in messages]
            value["forms"] = {"text": {"media": "text/plain", "data": "\n".join(lines)}}
        return value

    def _set_online(self, online):
        if self.online != online:
            self.online = online
            self.space.emit("dingtalk.online", {"online": online}, things=["account"], source="outside")

    def _connection_failed(self):
        self.space.emit("dingtalk.connection_failed", {}, things=["account"], source="outside")

    def receive(self, delivery, data):
        if data.get("msgtype") != "text":
            return
        user, group, mid = (data.get(k) for k in ("senderId", "conversationId", "msgId"))
        if not all(_ident(v) for v in (user, group, mid)) or user == data.get("chatbotUserId"):
            return
        text_obj = data.get("text")
        text = text_obj.get("content") if isinstance(text_obj, dict) else None
        if not isinstance(text, str) or not text.strip():
            return
        kind = data.get("conversationType")
        if kind == "1" and ("*" in self._senders or user in self._senders):
            chat = f"private:{group}"
        elif kind == "2" and data.get("isInAtList") is True and ("*" in self._groups or group in self._groups):
            chat = f"group:{group}"
        else:
            return
        key = f"msg:{mid}"
        dedup = (("message", mid), ("delivery", delivery))
        if key in self._messages or any(k in self._seen for k in dedup):
            return
        for item in dedup:
            self._seen[item] = None
            if len(self._seen) > SEEN:
                self._seen.popitem(last=False)
        nick = data.get("senderNick")
        name = nick.strip()[:200] if isinstance(nick, str) and nick.strip() else user
        named = kind == "2"
        content = {"chat": chat, "message_id": mid, "from": f"dingtalk:{user}", "name": name,
                   "text": text.strip()[:TEXT_LIMIT], "named": named, "addressed": True, "time": now()}
        self._messages[key] = {"id": key, "type": "dingtalk.message", **content}
        # Reply credentials are never part of messages, events, receipts, or disk state.
        url, expires = data.get("sessionWebhook"), data.get("sessionWebhookExpiredTime")
        if type(expires) is int and expires > self._clock() * 1000 and valid_reply_url(url):
            self._replies[key] = (url, expires)
        if len(self._messages) > RECENT:
            oldest, _ = self._messages.popitem(last=False)
            self._replies.pop(oldest, None)
        self.space.emit("dingtalk.message", {**content, "message": key, "owner": False},
                        things=[key, chat], source="outside")

    async def _reply(self, ctx):
        key = ctx.object or ""
        target = self._replies.get(key)
        if target is None or target[1] <= self._clock() * 1000:
            self._replies.pop(key, None)
            raise Refused("dingtalk.unavailable", "No active reply session. Ask for a new DingTalk message.")
        url, _ = target
        chat = self._messages[key]["chat"]
        try:
            await self.stream.reply(url, ctx.args["text"])
        except Rejected:
            raise Failed("dingtalk.reply_rejected", "DingTalk rejected the reply.") from None
        except DeliveryUnknown:
            raise Uncertain("dingtalk.delivery_unknown", "Check DingTalk before retrying the reply.") from None
        ctx.emit("dingtalk.sent", {"chat": chat, "reply_to": key}, things=[key, chat])
        return {"result": {"chat": chat, "reply_to": key}}

    async def serve(self, listen, ready):
        listener = await self.space.listen(listen)
        connection = asyncio.create_task(self.stream.run(self.receive, self._set_online, self._connection_failed))
        close = asyncio.create_task(self.space.wait_closed())
        try:
            ready(listener.address)
            await asyncio.wait((connection, close), return_when=asyncio.FIRST_COMPLETED)
            if connection.done():
                connection.result()
        finally:
            connection.cancel()
            await self.space.close()
            await asyncio.gather(connection, close, return_exceptions=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m harness.space.serve dingtalk")
    parser.add_argument("--config", type=Path, help="Non-secret channel policy JSON")
    parser.add_argument("--listen", default="ws://127.0.0.1:0")
    args = parser.parse_args(argv)
    try:
        policy = _read_policy(args.config)
    except (OSError, ValueError):
        parser.error("Cannot read the non-secret DingTalk channel policy.")
    client_id, secret = os.getenv("DINGTALK_CLIENT_ID"), os.getenv("DINGTALK_CLIENT_SECRET")
    if not client_id or not secret:
        parser.error("DINGTALK_CLIENT_ID and DINGTALK_CLIENT_SECRET are required")
    channel = DingTalkSpace(Stream(client_id, secret), **policy)

    def ready(address):
        if address != "stdio":
            print(json.dumps({"space": address}), flush=True)

    try:
        asyncio.run(channel.serve(args.listen, ready))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
