"""An Agent Space Protocol channel backed by Matrix local account sync."""

import argparse
import asyncio
from collections import deque
from hashlib import sha256
import json
import os
from pathlib import Path

from agent_space.space import Failed, Refused, Space, SqliteStore, Uncertain

from .transport import MatrixAPI, MatrixError

RECENT = 100
RETENTION = 90 * 86400
POLL_MS = 25_000
VERBS = ["matrix.send", "matrix.reply"]
TEXT = {
    "type": "object", "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 4096}},
    "required": ["text"], "additionalProperties": False,
}
VOCABULARY = {
    "namespaces": {"matrix": {"version": "0.1.0", "line": "A Matrix account in selected rooms"}},
    "types": {
        "matrix.account": {"line": "The configured Matrix user and its connection state."},
        "matrix.room": {"line": "An allowed, joined, unencrypted Matrix room."},
        "matrix.message": {"line": "A plain-text message received in an allowed room."},
    },
    "verbs": {
        verb: {
            "line": line, "object": object_type, "params": TEXT, "effect": "send", "stale": "allow",
            "default": {"end": "refused", "reason": {"code": "matrix.room_unavailable"}},
            "outcomes": ["done", "refused", "failed", "unknown"],
            "reasons": ["matrix.room_unavailable", "matrix.api_error", "matrix.delivery_unknown"],
        }
        for verb, line, object_type in (
            ("matrix.send", "Send plain text to a room.", "matrix.room"),
            ("matrix.reply", "Reply to a message in its room.", "matrix.message"),
        )
    },
    "events": {
        "matrix.online": {"line": "The verified Matrix account is online."},
        "matrix.message": {"line": "A plain-text message arrived from another user."},
        "matrix.sent": {"line": "Matrix confirmed a sent message."},
    },
}


class MatrixChannel:
    def __init__(self, api, user_id, rooms, owner, data):
        self.api = api
        self.user_id = user_id
        self.allowed = frozenset(rooms)
        self.owner = owner
        self.online = False
        self.recent = deque(maxlen=RECENT)
        data.mkdir(parents=True, exist_ok=True)
        scope = json.dumps([api.base, user_id, sorted(self.allowed), owner])
        store = SqliteStore(str(data / (sha256(scope.encode()).hexdigest() + ".db")))
        state = json.loads(store.get_meta("matrix_sync") or "{}")
        self.since = state.get("since")
        self.joined = set(state.get("joined", []))
        self.encrypted = set(state.get("encrypted", []))
        self.space = Space(
            capabilities={
                "state": "external", "lifetime": "lasting", "forms": ["text"],
                "participants": {
                    "roles": {"owner": {"line": "The identity that owns the account.",
                                        "verbs": VERBS, "consent": True}},
                    "default_role": "owner", "outside": True,
                },
            },
            vocabulary=VOCABULARY, store=store, keep_seconds=RETENTION,
        )
        for event in store.read():
            if event["type"] == "matrix.message":
                self.recent.append(event["data"])
        self.space.handlers.admit = self.admit
        self.space.handlers.observe = self.observe
        self.space.handlers.verbs.update({"matrix.send": self.send, "matrix.reply": self.reply})

    def admit(self, request):
        if request.get("participant") != self.owner:
            raise Refused("forbidden", "Only the identity that owns this Matrix account may join")
        return "owner"

    def rooms(self):
        return (self.allowed & self.joined) - self.encrypted

    def observe(self, ctx):
        rooms = self.rooms()
        messages = [message for message in self.recent if message["chat"] in rooms]
        response = {"structure": {"things": [
            {"id": "account", "type": "matrix.account", "user": self.user_id, "online": self.online},
            *({"id": room, "type": "matrix.room"} for room in sorted(rooms)),
            *({"id": message["message"], "type": "matrix.message", **message} for message in messages),
        ]}}
        if "text" in ctx.forms:
            response["forms"] = {"text": {"media": "text/plain", "data": "\n".join(
                f"[{message['chat']}] {message['from']}: {message['text']}" for message in messages
            ) or "(no messages)"}}
        return response

    async def send(self, ctx):
        return await self.deliver(ctx, ctx.object)

    async def reply(self, ctx):
        message = next((item for item in self.recent if item["message"] == ctx.object), None)
        if message is None:
            raise Refused("matrix.room_unavailable", "That message is no longer available")
        return await self.deliver(ctx, message["chat"], reply_to=message["message"])

    async def deliver(self, ctx, room, reply_to=None):
        if not self.online or room not in self.rooms():
            raise Refused("matrix.room_unavailable", "Choose an online, allowed, unencrypted room")
        body = {"msgtype": "m.text", "body": ctx.args["text"]}
        if reply_to:
            body["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
        transaction = sha256(json.dumps([ctx.presence.participant, ctx.id]).encode()).hexdigest()
        try:
            event_id = await self.api.send(room, transaction, body)
        except MatrixError as error:
            if error.uncertain:
                raise Uncertain("matrix.delivery_unknown", str(error)) from None
            raise Failed("matrix.api_error", str(error)) from None
        result = {"chat": room, "message": event_id}
        ctx.emit("matrix.sent", result, things=[room])
        return {"result": result}

    async def sync_once(self, *, poll_ms=POLL_MS):
        batch = await self.api.sync(self.since, self.allowed, poll_ms=poll_ms)
        next_batch = batch.get("next_batch")
        if not isinstance(next_batch, str) or not next_batch:
            raise MatrixError(None)
        rooms = batch.get("rooms", {})
        joined = rooms.get("join", {})
        self.joined.difference_update(rooms.get("leave", {}))
        seen = {message["message"] for message in self.recent}
        for room, contents in joined.items():
            if room not in self.allowed:
                continue
            self.joined.add(room)
            timeline = contents.get("timeline", {}).get("events", [])
            state = [*contents.get("state", {}).get("events", []), *timeline,
                     *contents.get("state_after", {}).get("events", [])]
            if any(event.get("type") == "m.room.encryption" for event in state):
                self.encrypted.add(room)
            if room in self.encrypted or not self.since:
                continue
            for event in timeline:
                self.receive(room, event, seen)
        self.space.store.set_meta("matrix_sync", json.dumps({
            "since": next_batch, "joined": sorted(self.joined), "encrypted": sorted(self.encrypted),
        }))
        self.since = next_batch

    def receive(self, room, event, seen):
        if event.get("type") != "m.room.message" or event.get("sender") == self.user_id:
            return
        event_id, sender = event.get("event_id"), event.get("sender")
        content = event.get("content", {})
        body = content.get("body")
        if (content.get("msgtype") != "m.text" or not isinstance(body, str) or not body.strip()
                or not isinstance(sender, str) or not isinstance(event_id, str) or not event_id or event_id in seen):
            return
        message = {"chat": room, "message": event_id, "from": sender, "name": sender,
                   "text": body, "owner": False, "addressed": True}
        self.space.emit("matrix.message", message, things=[room, event_id], source="outside")
        self.recent.append(message)
        seen.add(event_id)

    async def poll(self, *, verified=False):
        delay = 1
        while True:
            try:
                if not verified:
                    if await self.api.whoami() != self.user_id:
                        raise ValueError("MATRIX_USER_ID does not match the access token")
                    verified = True
                await self.sync_once()
            except MatrixError as error:
                self.online = False
                verified = verified and error.status not in (401, 403)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
            else:
                if not self.online:
                    self.online = True
                    self.space.emit("matrix.online", {"user": self.user_id})
                delay = 1

    async def serve(self, listen, ready):
        try:
            if await self.api.whoami() != self.user_id:
                raise ValueError("MATRIX_USER_ID does not match the access token")
            listener = await self.space.listen(listen)
            ready(listener.address)
            polling = asyncio.create_task(self.poll(verified=True))
            closing = asyncio.create_task(self.space.wait_closed())
            try:
                await asyncio.wait((polling, closing), return_when=asyncio.FIRST_COMPLETED)
                if polling.done():
                    polling.result()
            finally:
                polling.cancel()
                closing.cancel()
                await asyncio.gather(polling, closing, return_exceptions=True)
        finally:
            await self.space.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Serve a Matrix chat account")
    parser.add_argument("--homeserver", default=os.environ.get("MATRIX_HOMESERVER"))
    parser.add_argument("--user-id", default=os.environ.get("MATRIX_USER_ID"))
    parser.add_argument("--rooms", required=True, help="comma-separated Matrix room IDs")
    parser.add_argument("--owner", required=True, help="the ASP identity allowed to enter the space")
    parser.add_argument("--config", type=Path, help="the host account configuration path")
    parser.add_argument("--data", type=Path, help="directory for the local record and sync state")
    parser.add_argument("--listen", default="ws://127.0.0.1:0")
    args = parser.parse_args(argv)
    token = os.environ.get("MATRIX_ACCESS_TOKEN", "").strip()
    rooms = {room.strip() for room in args.rooms.split(",") if room.strip()}
    if not args.homeserver or not args.user_id or not token:
        parser.error("Set the homeserver, Matrix user ID, and MATRIX_ACCESS_TOKEN")
    if not rooms or any(not room.startswith("!") or len(room) == 1 for room in rooms):
        parser.error("--rooms needs one or more Matrix room IDs beginning with !")
    data = args.data or (args.config.with_suffix(".state") if args.config else None)
    if data is None:
        parser.error("Specify --data or --config for the sync state")
    try:
        channel = MatrixChannel(MatrixAPI(args.homeserver, token), args.user_id, rooms, args.owner, data)
        asyncio.run(channel.serve(args.listen, lambda address: print(json.dumps({"space": address}), flush=True)))
    except (ValueError, OSError, MatrixError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        pass
    return 0
