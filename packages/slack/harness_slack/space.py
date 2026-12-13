"""One Slack installation, owned by one ASP identity, on a single asyncio loop."""

import argparse
import asyncio
from collections import deque
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from uuid import uuid4

from agent_space.space import Failed, Refused, Space, SqliteStore, Uncertain

from .transport import SlackAPI, SlackError

RECENT = 256
TEXT = {"type": "object", "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 4000}},
        "required": ["text"], "additionalProperties": False}
REACTION = {"type": "object", "properties": {"emoji": {"type": "string", "minLength": 1, "maxLength": 100}},
            "required": ["emoji"], "additionalProperties": False}
HISTORY = {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 15}},
           "additionalProperties": False}
VOCABULARY = {
    "namespaces": {"slack": {"version": "0.1.0", "line": "One Slack bot installation"}},
    "types": {
        "slack.account": {"line": "The bot user and connection status."},
        "slack.chat": {"line": "An allowed channel or direct conversation."},
        "slack.message": {"line": "An incoming message in a selected chat."},
    },
    "verbs": {
        verb: {
            "line": line, "object": target, "params": params, "effect": effect, "stale": "allow",
            "default": {"end": "refused", "reason": {"code": "slack.unavailable"}},
            "outcomes": ["done", "refused", "failed", "unknown"],
            "reasons": ["slack.unavailable", "slack.api_error", "slack.delivery_unknown"],
        }
        for verb, line, target, params, effect in (
            ("slack.send", "Post a message in this chat.", "slack.chat", TEXT, "send"),
            ("slack.reply", "Reply in the original thread or DM.", "slack.message", TEXT, "send"),
            ("slack.react", "Add an emoji by name, without colons.", "slack.message", REACTION, "send"),
            ("slack.read_history", "Read recent channel or DM messages.", "slack.chat", HISTORY, "read"),
        )
    },
    "forms": {"text": {"media": "text/plain", "line": "Available Slack chat IDs."}},
    "events": {
        "slack.online": {"line": "The Socket Mode connection changed."},
        "slack.message": {"line": "An external DM, channel mention or thread reply."},
        "slack.sent": {"line": "Slack confirmed a message."},
        "slack.reacted": {"line": "Slack confirmed a reaction."},
    },
}


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


class SlackChannel:
    def __init__(self, api, team, bot, allowed, owner, data):
        if not owner:
            raise ValueError("Specify the owning ASP identity")
        self.api, self.team, self.bot, self.owner = api, team, bot, owner
        self.joined = asyncio.Event()
        self.online = False
        self.allowed = frozenset(allowed)
        self.chats = {f"group:{c}": c for c in self.allowed if c.startswith(("C", "G"))}
        self.recent = deque(maxlen=RECENT)
        self.threads = deque(maxlen=RECENT)
        # Never expose another identity's record or restore a DM after its user was removed.
        scope = json.dumps([team, bot, owner, sorted(self.allowed)])
        store = SqliteStore(data / (sha256(scope.encode()).hexdigest() + ".db"))
        if not store.get_meta("space_id"):
            store.set_meta("space_id", "slack:" + uuid4().hex)
        self.space = Space(
            id=store.get_meta("space_id"),
            capabilities={
                "state": "external", "lifetime": "lasting", "forms": ["text"],
                "participants": {
                    "roles": {"owner": {"line": "The identity that owns this account.",
                                        "verbs": list(VOCABULARY["verbs"]), "consent": True}},
                    "default_role": "owner", "outside": True,
                },
            },
            vocabulary=VOCABULARY, store=store, keep_seconds=90 * 86400,
        )
        self.space.handlers.admit = self.admit
        self.space.handlers.observe = self.observe
        self.space.handlers.verbs.update({
            "slack.send": self.send, "slack.reply": self.reply,
            "slack.react": self.react, "slack.read_history": self.history,
        })
        for entry in store.read(start=max(1, store.head() - RECENT * 4)):
            if entry["type"] in ("slack.message", "slack.sent"):
                self.remember(entry["type"], entry["data"])

    def admit(self, request):
        if request.get("participant") != self.owner:
            raise Refused("forbidden", "Only the identity that owns this Slack account may join")
        self.joined.set()
        return "owner"

    def observe(self, ctx):
        account = {"id": "account", "type": "slack.account", "team": self.team,
                   "user": self.bot, "online": self.online}
        # Text is delivered on its own chat's event or via a chat-scoped read.
        result = {"structure": {"things": [
            account, *({"id": chat, "type": "slack.chat"} for chat in sorted(self.chats)),
            *({"id": m["message"], "type": "slack.message", "chat": m["chat"]} for m in self.recent),
        ]}}
        if "text" in ctx.forms:
            result["forms"] = {"text": {"media": "text/plain", "data": "\n".join(sorted(self.chats))}}
        return result

    def remember(self, kind, data):
        if kind == "slack.message":
            self.recent.append(data)
            self.chats[data["chat"]] = data["channel"]
        self.threads.append((data["channel"], data.get("thread_ts") or data["ts"]))

    def receive(self, payload):
        if (not isinstance(payload, dict) or payload.get("type") != "event_callback"
                or payload.get("team_id") != self.team):
            return
        auth = payload.get("authorizations")
        if not isinstance(auth, list) or not any(
            isinstance(a, dict) and a.get("is_bot") is True and a.get("user_id") == self.bot
            and a.get("team_id") == self.team for a in auth
        ):
            return
        event = payload.get("event")
        if (not isinstance(event, dict) or event.get("type") not in ("message", "app_mention")
                or event.get("bot_id") or event.get("subtype") or event.get("hidden")):
            return
        user, channel, text = event.get("user"), event.get("channel"), event.get("text")
        ts, root = event.get("ts"), event.get("thread_ts")
        if (not matches(r"[UW][A-Z0-9]+", user) or user == self.bot or not matches(r"[CGD][A-Z0-9]+", channel)
                or not matches(r"[0-9]+\.[0-9]+", ts) or (root is not None and not matches(r"[0-9]+\.[0-9]+", root))
                or not isinstance(text, str) or not text.strip()):
            return
        if channel.startswith("D"):
            if event.get("channel_type") != "im" or event["type"] != "message" or user not in self.allowed:
                return
            # A Slack DM is still external. The host reserves private: for private context.
            chat, kind = f"dm:{user}", "dm"
        elif channel in self.allowed and event.get("channel_type") not in ("im", "mpim"):
            chat = f"group:{channel}"
            if event["type"] == "app_mention" or f"<@{self.bot}>" in text:
                kind = "mention"
            elif root and (channel, root) in self.threads:
                kind = "thread"
            else:
                return
        else:
            return
        # Slack can deliver both app_mention and message with different envelope IDs.
        message = f"slack:{channel}:{ts}"
        if any(m["message"] == message for m in self.recent):
            return
        data = {"message": message, "chat": chat, "channel": channel, "kind": kind,
                "ts": ts, "from": user, "name": user, "text": text, "owner": False,
                "others": True, "addressed": True, **({"thread_ts": root} if root else {})}
        self.space.emit("slack.message", data, things=[chat, message], source="outside")
        self.remember("slack.message", data)

    def destination(self, chat):
        if not self.online or chat not in self.chats:
            raise Refused("slack.unavailable", "Choose an allowed chat while Slack is online")
        return self.chats[chat]

    def lookup(self, target):
        for message in reversed(self.recent):
            if message["message"] == target and self.destination(message["chat"]) == message["channel"]:
                return message
        raise Refused("slack.unavailable", "Choose a recent message in an allowed chat")

    async def call(self, method, **fields):
        try:
            return await self.api.call(method, **fields)
        except SlackError as error:
            if error.uncertain and method != "conversations.history":
                raise Uncertain("slack.delivery_unknown", str(error)) from None
            raise Failed("slack.api_error", str(error)) from None

    async def send(self, ctx):
        return await self.post(ctx, ctx.object)

    async def reply(self, ctx):
        message = self.lookup(ctx.object)
        root = message.get("thread_ts") or (message["ts"] if message["kind"] != "dm" else None)
        return await self.post(ctx, message["chat"], root)

    async def post(self, ctx, chat, root=None):
        channel = self.destination(chat)
        thread = {"thread_ts": root} if root else {}
        response = await self.call("chat.postMessage", channel=channel, text=ctx.args["text"],
                                   unfurl_links=False, unfurl_media=False, **thread)
        if response.get("channel") != channel or not matches(r"[0-9]+\.[0-9]+", response.get("ts")):
            raise Uncertain("slack.delivery_unknown", "Slack did not confirm a message ID in this chat")
        result = {"chat": chat, "channel": channel, "ts": response["ts"], **thread}
        ctx.emit("slack.sent", result, things=[chat])
        self.remember("slack.sent", result)
        return {"result": result}

    async def react(self, ctx):
        message = self.lookup(ctx.object)
        emoji = ctx.args["emoji"]
        await self.call("reactions.add", channel=message["channel"], timestamp=message["ts"], name=emoji)
        result = {"chat": message["chat"], "message": ctx.object, "emoji": emoji}
        ctx.emit("slack.reacted", result, things=[message["chat"], ctx.object])
        return {"result": result}

    async def history(self, ctx):
        channel = self.destination(ctx.object)
        response = await self.call("conversations.history", channel=channel, limit=ctx.args.get("limit", 15))
        if not isinstance(response.get("messages"), list):
            raise Failed("slack.api_error", "Slack returned no message list")
        return {"result": {"chat": ctx.object, "messages": response["messages"]}}

    def status(self, online):
        if self.online != online:
            self.online = online
            self.space.emit("slack.online", {"online": online}, things=["account"], source="outside")

    async def session(self, socket):
        closed = asyncio.Event()

        def receive_frame(raw):
            nonlocal timeout
            if closed.is_set():
                return
            try:
                frame = json.loads(raw)
            except (ValueError, RecursionError):
                return
            if not isinstance(frame, dict):
                return
            kind = frame.get("type")
            if kind == "hello":
                timeout.cancel()
                # A dead network after laptop sleep may never produce a close frame.
                info = frame.get("debug_info")
                lifetime = info.get("approximate_connection_time") if isinstance(info, dict) else None
                duration = lifetime if isinstance(lifetime, int) and 0 < lifetime <= 86400 else 3600
                timeout = asyncio.get_running_loop().call_later(duration + 60, closed.set)
                self.status(True)
            elif kind == "disconnect":
                closed.set()
            elif isinstance(frame.get("envelope_id"), str):
                if kind == "events_api":
                    if not self.online:
                        return
                    self.receive(frame.get("payload"))
                # Confirm only after recording the event, or intentionally ignoring it.
                socket.send({"envelope_id": frame["envelope_id"]})

        # The SDK callbacks and all ASP handlers run on this event loop. Finish
        # closing the previous connection before requesting another socket URL.
        timeout = asyncio.get_running_loop().call_later(15, closed.set)
        try:
            socket.on_close = closed.set
            socket.on_message = receive_frame
            await closed.wait()
        finally:
            timeout.cancel()
            closed.set()
            self.status(False)
            await socket.aclose()

    async def gateway(self, sleep=asyncio.sleep):
        await self.joined.wait()
        delay = 1
        while True:
            started = asyncio.get_running_loop().time()
            retry_after = 0
            try:
                await self.session(await self.api.open_socket())
            except SlackError as error:
                print(f"Slack Socket Mode: {error}", file=sys.stderr, flush=True)
                retry_after = error.retry_after
            if asyncio.get_running_loop().time() - started >= 30:
                delay = 1
            await sleep(max(delay, retry_after))
            delay = min(60, delay * 2)

    async def serve(self, listen, ready):
        gateway = asyncio.create_task(self.gateway())
        closing = asyncio.create_task(self.space.wait_closed())
        try:
            listener = await self.space.listen(listen)
            ready(listener.address)
            done, _ = await asyncio.wait((gateway, closing), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.online = False
            gateway.cancel()
            await asyncio.gather(gateway, return_exceptions=True)
            await self.space.close()
            await closing


async def start(api, args, data):
    auth = await api.call("auth.test")
    team, bot = auth.get("team_id"), auth.get("user_id")
    if not matches(r"T[A-Z0-9]+", team) or not matches(r"[UW][A-Z0-9]+", bot) or not auth.get("bot_id"):
        raise ValueError("SLACK_BOT_TOKEN must identify a workspace bot")
    channel = SlackChannel(api, team, bot, args.allow, args.owner, data)
    await channel.serve(args.listen, lambda address: print(json.dumps({"space": address}), flush=True))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Serve a Slack Socket Mode channel")
    parser.add_argument("--owner", required=True, help="ASP identity allowed to enter")
    parser.add_argument("--allow", required=True, help="comma-separated channel IDs and DM user IDs")
    parser.add_argument("--config", type=Path, help="host account path for locating the local record")
    parser.add_argument("--data", type=Path, help="directory for the local record")
    parser.add_argument("--listen", default="ws://127.0.0.1:0")
    args = parser.parse_args(argv)
    args.allow = [value.strip() for value in args.allow.split(",")]
    if not all(matches(r"[CGUW][A-Z0-9]+", value) for value in args.allow):
        parser.error("--allow requires channel (C/G) or DM user (U/W) IDs")
    data = args.data or (args.config.with_suffix(".state") if args.config else None)
    if not data:
        parser.error("Specify --config or --data")
    bot, app = os.environ.get("SLACK_BOT_TOKEN", "").strip(), os.environ.get("SLACK_APP_TOKEN", "").strip()
    if not bot or not app:
        parser.error("Set SLACK_BOT_TOKEN and SLACK_APP_TOKEN")
    try:
        asyncio.run(start(SlackAPI(bot, app), args, data))
    except (SlackError, OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        pass
    return 0
