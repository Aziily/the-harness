"""A Feishu/Lark bot as an Agent Space Protocol channel.

The official SDK receives WebSocket events in a separate process; the space and its
policy state stay on the host event loop. App secrets and tenant access tokens are
never part of the account file.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import secrets
import signal
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any

from agent_space.space import Failed, Refused, Space, SqliteStore, Uncertain
from agent_space.util import now

from .transport import (
    CARD_HEADER_TEMPLATES,
    DEFAULT_STREAM_ELEMENT_ID,
    DOMAINS,
    FeishuAPI,
    WebSocketEvents,
    build_markdown_card,
)

PAIRING_SECONDS = 3600
OWNER_CODE_SECONDS = 600
RECENT = 30
DEDUP_LIMIT = 4096
STREAM_CARD_LIMIT = 100
CARD_TEXT_MAX = 30000
DM_POLICIES = ("pairing", "allowlist", "open", "off")
GROUP_MODES = ("mention", "all")

TEXT = {"type": "object", "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 4500}},
        "required": ["text"], "additionalProperties": False}
REACT = {"type": "object", "properties": {"emoji": {"type": "string", "minLength": 1, "maxLength": 64}},
         "required": ["emoji"], "additionalProperties": False}
UNREACT = {"type": "object", "properties": {"reaction_id": {"type": "string", "minLength": 1, "maxLength": 128}},
           "required": ["reaction_id"], "additionalProperties": False}
CARD = {"type": "object",
        "properties": {
            "markdown": {"type": "string", "minLength": 1, "maxLength": CARD_TEXT_MAX},
            "title": {"type": "string", "maxLength": 200},
            "template": {"type": "string", "enum": list(CARD_HEADER_TEMPLATES)},
            "card": {"type": "object"},
        },
        "additionalProperties": False}
STREAM_START = {"type": "object",
                "properties": {
                    "text": {"type": "string", "maxLength": CARD_TEXT_MAX},
                    "title": {"type": "string", "maxLength": 200},
                    "template": {"type": "string", "enum": list(CARD_HEADER_TEMPLATES)},
                    "summary": {"type": "string", "maxLength": 200},
                    "reply_to": {"type": "string", "minLength": 1},
                },
                "additionalProperties": False}
STREAM_UPDATE = {"type": "object",
                 "properties": {"text": {"type": "string", "maxLength": CARD_TEXT_MAX}},
                 "required": ["text"], "additionalProperties": False}
STREAM_FINISH = {"type": "object",
                 "properties": {
                     "text": {"type": "string", "maxLength": CARD_TEXT_MAX},
                     "summary": {"type": "string", "maxLength": 200},
                 },
                 "additionalProperties": False}

VOCABULARY = {
    "namespaces": {"feishu": {"version": "0.1.0", "line": "A Feishu/Lark account: its groups and private chats (WebSocket)"}},
    "types": {
        "feishu.account": {"line": "The Feishu/Lark account the agent speaks as: its open ID, name and whether it is online."},
        "feishu.chat": {"line": "A group the account was let into, or a private chat: `kind` group or private, `mode` "
                            "mention or all for a group."},
        "feishu.message": {"line": "A message in a chat: `from`, `name`, `text`, `addressed` (it names the account, or "
                               "is meant for it), `reply_to`."},
        "feishu.card": {"line": "A CardKit streaming card in a chat: `card_id`, `message_id`, `chat`, `element_id`, "
                            "`streaming`."},
    },
    "verbs": {
        "feishu.reply": {"line": "Reply to a message, in its chat, quoting it.", "object": "feishu.message", "params": TEXT,
                     "effect": "change", "default": {"end": "refused", "reason": {"code": "feishu.unknown_message"}},
                     "stale": "allow", "outcomes": ["done", "refused", "failed", "unknown"],
                     "reasons": ["feishu.unknown_message", "feishu.auth_failed", "feishu.api_error",
                                 "feishu.delivery_unknown"]},
        "feishu.send": {"line": "Send a message to a chat (a group it is in, or a private chat).", "object": "feishu.chat",
                    "params": TEXT, "effect": "send", "default": {"end": "refused", "reason": {"code": "feishu.unknown_chat"}},
                    "stale": "allow", "outcomes": ["done", "refused", "failed", "unknown"],
                    "reasons": ["feishu.unknown_chat", "feishu.auth_failed", "feishu.api_error",
                                "feishu.delivery_unknown"]},
        "feishu.react": {"line": "Add a Feishu emoji reaction to a message (e.g. Typing, OnIt, DONE, THUMBSUP).",
                         "object": "feishu.message", "params": REACT, "effect": "change",
                         "default": {"end": "refused", "reason": {"code": "feishu.unknown_message"}},
                         "stale": "allow", "outcomes": ["done", "refused", "failed", "unknown"],
                         "reasons": ["feishu.unknown_message", "feishu.invalid_emoji", "feishu.auth_failed",
                                     "feishu.api_error", "feishu.delivery_unknown"]},
        "feishu.unreact": {"line": "Remove an emoji reaction from a message by its reaction_id.",
                           "object": "feishu.message", "params": UNREACT, "effect": "change",
                           "default": {"end": "refused", "reason": {"code": "feishu.unknown_message"}},
                           "stale": "allow", "outcomes": ["done", "refused", "failed"],
                           "reasons": ["feishu.unknown_message", "feishu.invalid_reaction", "feishu.auth_failed",
                                       "feishu.api_error", "feishu.transport"]},
        "feishu.send_card": {"line": "Send an interactive Card JSON 2.0 message to a chat (pass `markdown` or raw `card`).",
                             "object": "feishu.chat", "params": CARD, "effect": "send",
                             "default": {"end": "refused", "reason": {"code": "feishu.unknown_chat"}},
                             "stale": "allow", "outcomes": ["done", "refused", "failed", "unknown"],
                             "reasons": ["feishu.unknown_chat", "feishu.invalid_card", "feishu.auth_failed",
                                         "feishu.api_error", "feishu.delivery_unknown"]},
        "feishu.reply_card": {"line": "Reply to a message with an interactive Card JSON 2.0 message (pass `markdown` or raw `card`).",
                              "object": "feishu.message", "params": CARD, "effect": "change",
                              "default": {"end": "refused", "reason": {"code": "feishu.unknown_message"}},
                              "stale": "allow", "outcomes": ["done", "refused", "failed", "unknown"],
                              "reasons": ["feishu.unknown_message", "feishu.invalid_card", "feishu.auth_failed",
                                          "feishu.api_error", "feishu.delivery_unknown"]},
        "feishu.stream_start": {"line": "Create and send a CardKit streaming card to a chat (optionally replying to a message).",
                                "object": "feishu.chat", "params": STREAM_START, "effect": "send",
                                "default": {"end": "refused", "reason": {"code": "feishu.unknown_chat"}},
                                "stale": "allow", "outcomes": ["done", "refused", "failed", "unknown"],
                                "reasons": ["feishu.unknown_chat", "feishu.unknown_message", "feishu.auth_failed",
                                            "feishu.api_error", "feishu.transport", "feishu.delivery_unknown"]},
        "feishu.stream_update": {"line": "Push the cumulative markdown text to an open CardKit streaming card.",
                                 "object": "feishu.card", "params": STREAM_UPDATE, "effect": "change",
                                 "default": {"end": "refused", "reason": {"code": "feishu.unknown_card"}},
                                 "stale": "allow", "outcomes": ["done", "refused", "failed"],
                                 "reasons": ["feishu.unknown_card", "feishu.stream_closed", "feishu.auth_failed",
                                             "feishu.api_error", "feishu.transport"]},
        "feishu.stream_finish": {"line": "Finalize a CardKit streaming card, optionally writing final text and disabling streaming mode.",
                                 "object": "feishu.card", "params": STREAM_FINISH, "effect": "change",
                                 "default": {"end": "refused", "reason": {"code": "feishu.unknown_card"}},
                                 "stale": "allow", "outcomes": ["done", "refused", "failed", "unknown"],
                                 "reasons": ["feishu.unknown_card", "feishu.stream_closed", "feishu.auth_failed",
                                             "feishu.api_error", "feishu.transport", "feishu.delivery_unknown"]},
        "feishu.owner_code": {"line": "A one-time code that binds the owner's Feishu/Lark: the owner sends it to the account in "
                                  "a private message within ten minutes.", "effect": "change",
                          "default": {"end": "done"}, "stale": "allow"},
        "feishu.pair": {"line": "Approve a stranger's pairing request by its code.",
                    "params": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
                    "effect": "change", "default": {"end": "refused"}, "stale": "allow"},
        "feishu.unpair": {"line": "Revoke a person's pairing.",
                      "params": {"type": "object", "properties": {"user": {"type": "string"}}, "required": ["user"]},
                      "effect": "change", "default": {"end": "refused"}, "stale": "allow"},
        "feishu.groups": {"line": "The groups the account is in, entered or not.", "effect": "read",
                      "default": {"end": "done"}, "stale": "allow"},
        "feishu.enter_group": {"line": "Let the account into a group: mode mention (woken when named) or all.",
                           "params": {"type": "object", "properties": {"group": {"type": "string"},
                                                                     "mode": {"enum": list(GROUP_MODES)}},
                                      "required": ["group"]},
                           "effect": "change", "default": {"end": "refused"}, "stale": "allow"},
        "feishu.leave_group": {"line": "Take the account out of a group (it stays a member on Feishu/Lark).",
                           "params": {"type": "object", "properties": {"group": {"type": "string"}},
                                      "required": ["group"]},
                           "effect": "change", "default": {"end": "refused"}, "stale": "allow"},
    },
    "events": {
        "feishu.message": {"line": "A message arrived in a chat the account is in (not its own).", "perceived": "all"},
        "feishu.sent": {"line": "The account sent a message.", "perceived": "all"},
        "feishu.pairing_requested": {"line": "A stranger asked to talk to the account: `user`, `code`, `expires`.",
                                 "perceived": "all"},
        "feishu.paired": {"line": "A person was paired, or unpaired.", "perceived": "all"},
        "feishu.owner_bound": {"line": "The owner's Feishu/Lark was bound.", "perceived": "all"},
        "feishu.online": {"line": "The account is online, or went offline (`online`).", "perceived": "all"},
        "feishu.connection_failed": {"line": "Connecting to Feishu/Lark failed; the error is preserved.",
                                     "perceived": "all"},
        "feishu.notification_failed": {"line": "Sending an owner or pairing notification failed.",
                                       "perceived": "all"},
    },
    "forms": {"text": {"media": "text/plain", "line": "The recent messages, one per line."}},
    "pages": {"feishu": {"line": "How to talk in Feishu/Lark",
                     "text": "Reply to the message that named you with feishu.reply(message, text), in its chat. "
                             "feishu.send(chat, text) starts a message in a chat; it counts as sending to someone and "
                             "may need the owner's approval. Use feishu.react / feishu.unreact for emoji acknowledgements, "
                             "feishu.send_card / feishu.reply_card for Card JSON 2.0 messages, and "
                             "feishu.stream_start / feishu.stream_update / feishu.stream_finish for progressive CardKit "
                             "streaming updates. A message whose outcome is unknown may have arrived: "
                             "look at the chat before sending it again."}},
}

OWNER_VERBS = ["feishu.owner_code", "feishu.pair", "feishu.unpair", "feishu.groups", "feishu.enter_group", "feishu.leave_group"]
MEMBER_VERBS = [
    "feishu.reply",
    "feishu.send",
    "feishu.react",
    "feishu.unreact",
    "feishu.send_card",
    "feishu.reply_card",
    "feishu.stream_start",
    "feishu.stream_update",
    "feishu.stream_finish",
]

# Account JSON keys, beside the validator and serializer. Credentials belong only in
# HARNESS_FEISHU_APP_SECRET; bearer tokens belong only in the API client's memory.
CONFIG = {
    "identity": "The agent identity this account belongs to.",
    "app_id": "The Feishu/Lark application ID.",
    "domain": "feishu or lark (default feishu).",
    "dm": "Stranger policy: pairing, allowlist, open or off (default pairing).",
    "groups": "Allowed group chat IDs mapped to mention or all.",
    "owner": "The bound owner's open ID, or null.",
    "paired": "Open IDs allowed to send private messages.",
    "pending": "Pairing codes mapped to user, name and expiry in Unix seconds.",
    "owner_codes": "One-time owner binding codes mapped to Unix expiry seconds.",
    "ack_emoji": "Optional Feishu emoji type automatically reacted on addressed incoming messages (empty disables).",
}


class Settings:
    """Non-secret account fields and channel policy state."""

    def __init__(self, path: Path | None):
        self.path = path
        data = json.loads(path.read_text(encoding="utf-8")) if path and path.is_file() else {}
        if not isinstance(data, dict):
            raise ValueError("the account configuration must be a JSON object")
        self.identity = data.get("identity")
        self.app_id = data.get("app_id", "")
        self.domain = data.get("domain", "feishu")
        self.dm = data.get("dm", "pairing")
        if self.domain not in DOMAINS:
            raise ValueError(f"domain is one of {DOMAINS}, not {self.domain!r}")
        if self.dm not in DM_POLICIES:
            raise ValueError(f"dm is one of {DM_POLICIES}, not {self.dm!r}")
        self.groups = dict(data.get("groups") or {})
        if any(not isinstance(k, str) or v not in GROUP_MODES for k, v in self.groups.items()):
            raise ValueError("groups maps chat IDs to mention or all")
        self.owner = data.get("owner")
        self.paired = list(data.get("paired") or [])
        self.pending = dict(data.get("pending") or {})
        self.owner_codes = dict(data.get("owner_codes") or {})
        ack_emoji = data.get("ack_emoji", "")
        if ack_emoji is None:
            ack_emoji = ""
        if not isinstance(ack_emoji, str):
            raise ValueError("ack_emoji must be a string")
        self.ack_emoji = ack_emoji.strip()

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # An explicit allowlist prevents app_secret or tenant_access_token copied into
        # an old configuration from being propagated by owner/group/pairing changes.
        data = {key: getattr(self, key) for key in CONFIG}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def prune(self) -> None:
        t = time.time()
        self.pending = {c: p for c, p in self.pending.items() if p["expires"] > t}
        self.owner_codes = {c: e for c, e in self.owner_codes.items() if e > t}


def _dictionary(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _text(message: dict, self_id: str | None) -> tuple[str | None, bool]:
    """Render supported text/post content; mentions use platform IDs, never text alone."""
    content = message.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (ValueError, TypeError):
            return None, False
    if not isinstance(content, dict):
        return None, False
    mentions = message.get("mentions")
    mentions = [m for m in mentions if isinstance(m, dict)] if isinstance(mentions, list) else []
    mentioned = bool(self_id) and any(_dictionary(m.get("id")).get("open_id") == self_id for m in mentions)
    replacements = {m["key"]: "@" + str(m.get("name") or "user") for m in mentions
                    if isinstance(m.get("key"), str) and m["key"]}

    def replace(text: str) -> str:
        # Longest first avoids @_user_1 corrupting @_user_10.
        for key in sorted(replacements, key=len, reverse=True):
            text = text.replace(key, replacements[key])
        return text

    kind = message.get("message_type")
    if kind == "text":
        value = content.get("text")
        return (replace(value).strip(), mentioned) if isinstance(value, str) else (None, False)
    if kind != "post":
        return None, False
    # Received posts may be flattened; localized send-shaped fixtures are also valid.
    if "content" not in content:
        content = next((v for v in content.values() if isinstance(v, dict) and "content" in v), {})
    title, rows = content.get("title"), content.get("content")
    if not isinstance(rows, list):
        return None, False
    lines = [title] if isinstance(title, str) and title else []
    for row in rows:
        if not isinstance(row, list):
            continue
        parts = []
        for node in row:
            if not isinstance(node, dict):
                continue
            if node.get("tag") in ("text", "a", "code_block", "md"):
                text = node.get("text", "")
                if isinstance(text, str):
                    href = node.get("href")
                    if node.get("tag") == "a" and isinstance(href, str) and href and href != text:
                        text = f"{text} ({href})" if text else href
                    parts.append(text)
            elif node.get("tag") == "at":
                user = node.get("user_id")
                if not isinstance(user, str):
                    continue
                if self_id and user == self_id:
                    mentioned = True
                parts.append(replacements.get(user, "@" + str(node.get("user_name") or user or "user")))
        lines.append("".join(parts))
    return replace("\n".join(lines)).strip(), mentioned


class FeishuSpace:
    """Feishu account, policy gate and ASP verbs/events."""

    def __init__(self, app_id: str, *, app_secret: str, settings: Settings, domain: str = "feishu",
                 data: Path | None = None, owner_identity: str | None = None, api=None, events=None):
        self.settings, self.owner_identity = settings, owner_identity
        self.api = api if api is not None else FeishuAPI(app_id, app_secret, domain)
        self.events = events if events is not None else WebSocketEvents(app_id, app_secret, domain)
        self.online = False
        self.self_id: str | None = None
        self.nickname = ""
        self.error: str | None = None
        self.sent_ids: deque[str] = deque(maxlen=500)
        self.sent_count: dict[str, int] = {}
        self.messages: dict[str, dict] = {}
        self.order: deque[str] = deque(maxlen=RECENT * 10)
        self._seen_order: deque[str] = deque()
        self._seen: set[str] = set()
        self._private: set[str] = set()
        self._group_names: dict[str, str] = {}
        self._cards: dict[str, dict[str, Any]] = {}
        self._card_locks: dict[str, asyncio.Lock] = {}
        self._ack_reactions: dict[str, str | None] = {}
        self._background: set[asyncio.Task] = set()
        self._closing = False
        store = SqliteStore(str(data / "record.db")) if data else None
        self.space = Space(
            capabilities={
                "state": "external", "lifetime": "lasting",
                "participants": {
                    "roles": {
                        "owner": {"line": "The account's owner, through the host: every verb.",
                                  "verbs": ["*"], "consent": True},
                        "member": {"line": "The agent in the chats: reply, send, react, cards and streaming.",
                                   "verbs": MEMBER_VERBS},
                        "guest": {"line": "Reads only.", "verbs": []},
                    },
                    "default_role": "member", "outside": True, "grace_seconds": 300,
                },
                "forms": ["text"],
            },
            vocabulary=VOCABULARY, store=store, keep_seconds=90 * 86400 if store else None,
            hello={"inspector.profile": {"role": "member", "owner": "owner",
                                           "forbidden": {"verb": "feishu.owner_code", "role": "member"}}},
        )
        h = self.space.handlers
        h.observe, h.admit = self._observe, self._admit
        h.verbs.update({"feishu.reply": self._reply, "feishu.send": self._send,
                        "feishu.react": self._react, "feishu.unreact": self._unreact,
                        "feishu.send_card": self._send_card, "feishu.reply_card": self._reply_card,
                        "feishu.stream_start": self._stream_start, "feishu.stream_update": self._stream_update,
                        "feishu.stream_finish": self._stream_finish,
                        "feishu.owner_code": self._owner_code, "feishu.pair": self._pair,
                        "feishu.unpair": self._unpair, "feishu.groups": self._groups,
                        "feishu.enter_group": self._enter_group, "feishu.leave_group": self._leave_group})

    def _admit(self, request):
        if request["role"] == "owner" and self.owner_identity and request.get("participant") != self.owner_identity:
            raise Refused("forbidden", "only the identity this account belongs to may take the owner role")
        return request["role"]

    def _allowed(self, chat: str) -> bool:
        kind, _, target = chat.partition(":")
        if kind == "group":
            return target in self.settings.groups
        return kind == "private" and (target == self.settings.owner or target in self.settings.paired
                                      or self.settings.dm == "open" and target in self._private)

    def _chats(self) -> list[dict]:
        chats = [{"id": f"group:{g}", "type": "feishu.chat", "kind": "group", "group": g,
                  "mode": m, "name": self._group_names.get(g, g), "sent": self.sent_count.get(f"group:{g}", 0)}
                 for g, m in sorted(self.settings.groups.items())]
        people = set(self.settings.paired) | self._private
        if self.settings.owner:
            people.add(self.settings.owner)
        chats += [{"id": f"private:{u}", "type": "feishu.chat", "kind": "private", "user": u,
                   "owner": u == self.settings.owner, "sent": self.sent_count.get(f"private:{u}", 0)}
                  for u in sorted(people) if self._allowed(f"private:{u}")]
        return chats

    def _observe(self, ctx):
        account = {"id": "account", "type": "feishu.account", "user": self.self_id,
                   "nickname": self.nickname, "online": self.online, "confirmed": now()}
        if self.error:
            account["error"] = self.error
        recent = [self.messages[m] for m in list(self.order)[-RECENT:]
                  if m in self.messages and self._allowed(self.messages[m]["chat"])]
        cards = [{k: v for k, v in card.items() if k != "sequence"}
                 for card in self._cards.values() if self._allowed(card["chat"])]
        out = {"structure": {"things": [account, *self._chats(), *cards, *recent]}, "confirmed": account["confirmed"]}
        if "text" in ctx.forms:
            lines = [f"[{m['chat']}] {m['name']}: {m['text']}" for m in recent]
            out["forms"] = {"text": {"media": "text/plain", "data": "\n".join(lines) or "(no messages)"}}
        return out

    async def _reply(self, ctx):
        message = self.messages.get(ctx.object or "")
        if message is None or not self._allowed(message["chat"]):
            raise Refused("feishu.unknown_message", f"no message {ctx.object} in the chats it is in")
        return await self._deliver(ctx, message["chat"], ctx.args["text"], reply_to=message["message_id"],
                                   in_thread=bool(message.get("thread_id")))

    async def _send(self, ctx):
        chat = ctx.object or ""
        if not self._allowed(chat):
            raise Refused("feishu.unknown_chat", f"{chat} is not a chat the account is in")
        return await self._deliver(ctx, chat, ctx.args["text"])

    async def _deliver(self, ctx, chat: str, text: str, *, reply_to=None, in_thread=False):
        receipt = await self.api.send_text(chat, text, reply_to=reply_to, in_thread=in_thread)
        mid = receipt["message_id"]
        self.sent_ids.append(mid)
        self.sent_count[chat] = self.sent_count.get(chat, 0) + 1
        if reply_to:
            self._clear_ack(reply_to)
        ctx.emit("feishu.sent", {"chat": chat, "message_id": mid, "text": text}, things=[chat])
        return {"result": {"message_id": mid, "chat": chat}}

    async def _react(self, ctx):
        message = self.messages.get(ctx.object or "")
        if message is None or not self._allowed(message["chat"]):
            raise Refused("feishu.unknown_message", f"no message {ctx.object} in the chats it is in")
        emoji = ctx.args["emoji"].strip()
        if not emoji:
            raise Refused("feishu.invalid_emoji", "emoji must not be empty")
        data = await self.api.add_reaction(message["message_id"], emoji)
        reaction_id = data.get("reaction_id") if isinstance(data, dict) else None
        if not isinstance(reaction_id, str) or not reaction_id:
            raise Uncertain("feishu.delivery_unknown", "Feishu accepted the reaction without a reaction_id",
                            known={"accepted": True}, unconfirmed=["reaction_id"])
        return {"result": {"message_id": message["message_id"], "emoji": emoji, "reaction_id": reaction_id}}

    async def _unreact(self, ctx):
        message = self.messages.get(ctx.object or "")
        if message is None or not self._allowed(message["chat"]):
            raise Refused("feishu.unknown_message", f"no message {ctx.object} in the chats it is in")
        reaction_id = ctx.args["reaction_id"].strip()
        if not reaction_id:
            raise Refused("feishu.invalid_reaction", "reaction_id must not be empty")
        await self.api.delete_reaction(message["message_id"], reaction_id)
        if self._ack_reactions.get(message["message_id"]) == reaction_id:
            self._ack_reactions.pop(message["message_id"], None)
        return {"result": {"message_id": message["message_id"], "reaction_id": reaction_id}}

    def _resolve_card(self, args: dict[str, Any]) -> tuple[dict[str, Any], str]:
        has_card = "card" in args
        has_markdown = "markdown" in args
        if has_card == has_markdown:
            raise Refused("feishu.invalid_card", "pass either markdown or card, not both")
        if has_card:
            card = args["card"]
            if not isinstance(card, dict) or not card:
                raise Refused("feishu.invalid_card", "card must be a non-empty JSON object")
            return card, str(args.get("title") or "[card]")
        card = build_markdown_card(
            args["markdown"],
            title=args.get("title"),
            template=args.get("template", "blue"),
        )
        return card, args["markdown"]

    async def _deliver_card(self, ctx, chat: str, card: dict[str, Any], summary_text: str, *,
                            reply_to=None, in_thread=False):
        receipt = await self.api.send_card(chat, card, reply_to=reply_to, in_thread=in_thread)
        mid = receipt["message_id"]
        self.sent_ids.append(mid)
        self.sent_count[chat] = self.sent_count.get(chat, 0) + 1
        if reply_to:
            self._clear_ack(reply_to)
        ctx.emit("feishu.sent", {"chat": chat, "message_id": mid, "text": summary_text, "msg_type": "interactive"},
                 things=[chat])
        return {"result": {"message_id": mid, "chat": chat}}

    async def _send_card(self, ctx):
        chat = ctx.object or ""
        if not self._allowed(chat):
            raise Refused("feishu.unknown_chat", f"{chat} is not a chat the account is in")
        card, summary_text = self._resolve_card(ctx.args)
        return await self._deliver_card(ctx, chat, card, summary_text)

    async def _reply_card(self, ctx):
        message = self.messages.get(ctx.object or "")
        if message is None or not self._allowed(message["chat"]):
            raise Refused("feishu.unknown_message", f"no message {ctx.object} in the chats it is in")
        card, summary_text = self._resolve_card(ctx.args)
        return await self._deliver_card(ctx, message["chat"], card, summary_text,
                                        reply_to=message["message_id"], in_thread=bool(message.get("thread_id")))

    def _register_card(self, card_id: str, message_id: str, chat: str, element_id: str) -> str:
        key = f"card:{card_id}"
        self._cards[key] = {
            "id": key,
            "type": "feishu.card",
            "card_id": card_id,
            "message_id": message_id,
            "chat": chat,
            "element_id": element_id,
            "streaming": True,
            "sequence": 0,
        }
        self._card_locks[key] = asyncio.Lock()
        while len(self._cards) > STREAM_CARD_LIMIT:
            evict = next((k for k, v in self._cards.items() if not v["streaming"]), None)
            if evict is None:
                break
            self._cards.pop(evict, None)
            self._card_locks.pop(evict, None)
        return key

    async def _stream_start(self, ctx):
        chat = ctx.object or ""
        if not self._allowed(chat):
            raise Refused("feishu.unknown_chat", f"{chat} is not a chat the account is in")
        reply_mid = None
        in_thread = False
        reply_to = ctx.args.get("reply_to")
        if reply_to:
            msg_key = reply_to if reply_to.startswith("msg:") else f"msg:{reply_to}"
            message = self.messages.get(msg_key)
            if message is None or message["chat"] != chat:
                raise Refused("feishu.unknown_message", f"no message {reply_to} in {chat}")
            reply_mid = message["message_id"]
            in_thread = bool(message.get("thread_id"))
        initial_text = ctx.args.get("text", "")
        card = build_markdown_card(
            initial_text,
            title=ctx.args.get("title"),
            template=ctx.args.get("template", "blue"),
            streaming=True,
            element_id=DEFAULT_STREAM_ELEMENT_ID,
            summary=ctx.args.get("summary"),
        )
        created = await self.api.create_card(card)
        card_id = created["card_id"]
        receipt = await self.api.send_card(
            chat,
            {"type": "card", "data": {"card_id": card_id}},
            reply_to=reply_mid,
            in_thread=in_thread,
        )
        mid = receipt["message_id"]
        self.sent_ids.append(mid)
        self.sent_count[chat] = self.sent_count.get(chat, 0) + 1
        if reply_mid:
            self._clear_ack(reply_mid)
        card_key = self._register_card(card_id, mid, chat, DEFAULT_STREAM_ELEMENT_ID)
        ctx.emit("feishu.sent", {"chat": chat, "message_id": mid, "card_id": card_id,
                                 "text": initial_text, "msg_type": "interactive"},
                 things=[chat, card_key])
        return {"result": {"card": card_key, "card_id": card_id, "message_id": mid,
                           "chat": chat, "element_id": DEFAULT_STREAM_ELEMENT_ID}}

    async def _stream_update(self, ctx):
        card_key = ctx.object or ""
        state = self._cards.get(card_key)
        if state is None or not self._allowed(state["chat"]):
            raise Refused("feishu.unknown_card", f"no streaming card {card_key} in the chats it is in")
        async with self._card_locks[card_key]:
            if not state["streaming"]:
                raise Refused("feishu.stream_closed", f"streaming card {card_key} is already finished")
            state["sequence"] += 1
            seq = state["sequence"]
            await self.api.update_card_content(state["card_id"], state["element_id"], ctx.args["text"], sequence=seq)
            return {"result": {"card": card_key, "card_id": state["card_id"], "sequence": seq}}

    async def _stream_finish(self, ctx):
        card_key = ctx.object or ""
        state = self._cards.get(card_key)
        if state is None or not self._allowed(state["chat"]):
            raise Refused("feishu.unknown_card", f"no streaming card {card_key} in the chats it is in")
        async with self._card_locks[card_key]:
            if not state["streaming"]:
                raise Refused("feishu.stream_closed", f"streaming card {card_key} is already finished")
            effects: list[dict[str, Any]] = []
            if "text" in ctx.args:
                state["sequence"] += 1
                content_seq = state["sequence"]
                await self.api.update_card_content(state["card_id"], state["element_id"],
                                                   ctx.args["text"], sequence=content_seq)
                effects.append({
                    "kind": "content_updated",
                    "card": card_key,
                    "card_id": state["card_id"],
                    "element_id": state["element_id"],
                    "sequence": content_seq,
                })
            config: dict[str, Any] = {"streaming_mode": False}
            if "summary" in ctx.args:
                config["summary"] = {"content": ctx.args["summary"]}
            state["sequence"] += 1
            seq = state["sequence"]
            try:
                await self.api.update_card_settings(state["card_id"], {"config": config}, sequence=seq)
            except Failed as error:
                if effects:
                    raise Failed(error.code, error.text, effects=[*effects, *error.effects], data=error.data) from None
                raise
            except Uncertain as error:
                if effects:
                    raise Uncertain(error.code, error.text, known=error.known,
                                    unconfirmed=error.unconfirmed, effects=[*effects, *error.effects]) from None
                raise
            state["streaming"] = False
            return {"result": {"card": card_key, "card_id": state["card_id"], "sequence": seq, "streaming": False}}

    def _owner_code(self, ctx):
        code = f"{secrets.randbelow(10 ** 6):06d}"
        self.settings.prune()
        self.settings.owner_codes = {code: time.time() + OWNER_CODE_SECONDS}
        self.settings.save()
        return {"result": {"code": code, "expires": int(self.settings.owner_codes[code]),
                           "how": "send this code to the bot in a private Feishu/Lark message"}}

    def _pair(self, ctx):
        self.settings.prune()
        request = self.settings.pending.pop(ctx.args["code"].strip().upper(), None)
        if request is None:
            raise Refused("feishu.no_request", "no pairing request has that code (it may have expired)")
        if request["user"] not in self.settings.paired:
            self.settings.paired.append(request["user"])
        self.settings.save()
        ctx.emit("feishu.paired", {"user": request["user"], "paired": True}, things=[f"private:{request['user']}"])
        return {"result": {"user": request["user"]}}

    def _unpair(self, ctx):
        user = ctx.args["user"]
        if user not in self.settings.paired:
            raise Refused("feishu.not_paired", f"{user} is not paired")
        self.settings.paired.remove(user)
        self.settings.save()
        ctx.emit("feishu.paired", {"user": user, "paired": False})
        return {"result": {"user": user}}

    async def _groups(self, ctx):
        groups = await self.api.groups()
        self._group_names.update({g["group"]: g["name"] for g in groups})
        return {"result": {"groups": [{**g, "entered": self.settings.groups.get(g["group"])} for g in groups]}}

    def _enter_group(self, ctx):
        group, mode = ctx.args["group"], ctx.args.get("mode", "mention")
        if mode not in GROUP_MODES:
            raise Refused("feishu.group_mode", "group mode is mention or all")
        self.settings.groups[group] = mode
        self.settings.save()
        return {"result": {"group": group, "mode": mode}}

    def _leave_group(self, ctx):
        group = ctx.args["group"]
        if self.settings.groups.pop(group, None) is None:
            raise Refused("feishu.not_entered", "the account is not in that group here")
        self.settings.save()
        return {"result": {"group": group}}

    def _set_online(self, online: bool) -> None:
        if online:
            self.error = None
        if online != self.online:
            self.online = online
            self.space.emit("feishu.online", {"online": online, "user": self.self_id},
                            things=["account"], source="outside")

    def _on_event(self, envelope: dict) -> None:
        envelope = _dictionary(envelope)
        header, event = _dictionary(envelope.get("header")), _dictionary(envelope.get("event"))
        if header.get("event_type") != "im.message.receive_v1":
            return
        sender, message = _dictionary(event.get("sender")), _dictionary(event.get("message"))
        user = _dictionary(sender.get("sender_id")).get("open_id")
        mid, group = message.get("message_id"), message.get("chat_id")
        if (not isinstance(user, str) or not user or user == self.self_id
                or sender.get("sender_type") != "user" or not isinstance(mid, str) or not mid
                or not isinstance(group, str) or not group):
            return
        if message.get("chat_type") not in ("p2p", "group"):
            return
        text, mentioned = _text(message, self.self_id)
        if text is None:
            return
        keys = [f"message:{mid}"]
        eid = header.get("event_id")
        if isinstance(eid, str) and eid:
            keys.append(f"event:{eid}")
        if any(key in self._seen for key in keys):
            return
        for key in keys:
            self._seen.add(key)
            self._seen_order.append(key)
        while len(self._seen_order) > DEDUP_LIMIT:
            self._seen.discard(self._seen_order.popleft())
        reply_to = message.get("parent_id")
        named = mentioned or bool(reply_to and reply_to in self.sent_ids)
        name = sender.get("name") if isinstance(sender.get("name"), str) else user
        if message["chat_type"] == "group":
            mode = self.settings.groups.get(group)
            if mode is not None:
                self._record(f"group:{group}", message, user, name, text, named, named or mode == "all")
            return
        self.settings.prune()
        if text in self.settings.owner_codes:
            self.settings.owner_codes.clear()
            self.settings.owner = user
            self.settings.pending = {c: p for c, p in self.settings.pending.items() if p["user"] != user}
            self.settings.save()
            self.space.emit("feishu.owner_bound", {"user": user}, things=["account"], source="outside")
            self._spawn(self.api.send_text(f"private:{user}", "You are bound as the owner."))
            return
        if user == self.settings.owner or user in self.settings.paired or self.settings.dm == "open":
            self._private.add(user)
            self._record(f"private:{user}", message, user, name, text, named, True)
            return
        if self.settings.dm == "pairing":
            code = next((c for c, p in self.settings.pending.items() if p["user"] == user), None)
            if code is None:
                code = secrets.token_hex(3).upper()
                expires = int(time.time() + PAIRING_SECONDS)
                self.settings.pending[code] = {"user": user, "name": name, "expires": expires}
                self.settings.save()
                self.space.emit("feishu.pairing_requested", {"user": user, "name": name, "code": code,
                                                            "expires": expires}, source="outside")
                self._spawn(self.api.send_text(f"private:{user}", f"Pairing code {code}: the owner approves it "
                                               "within an hour; until then messages are not kept."))

    def _record(self, chat, message, user, name, text, named, addressed) -> None:
        mid = message["message_id"]
        thing = {"id": f"msg:{mid}", "type": "feishu.message", "chat": chat, "message_id": mid,
                 "from": f"feishu:{user}", "name": name, "text": text, "time": now()}
        for key in ("parent_id", "root_id", "thread_id"):
            value = message.get(key)
            if isinstance(value, str) and value:
                thing[key] = value
        if "parent_id" in thing:
            thing["reply_to"] = f"msg:{thing['parent_id']}"
        if chat.startswith("group:"):
            thing["group_name"] = self._group_names.get(chat[6:], chat[6:])
        self.messages[thing["id"]] = thing
        self.order.append(thing["id"])
        while len(self.messages) > self.order.maxlen:
            self.messages.pop(next(iter(self.messages)))
        self.space.emit("feishu.message", {**{k: v for k, v in thing.items() if k not in ("id", "type")},
                                           "message": thing["id"], "named": named, "addressed": addressed,
                                           "owner": user == self.settings.owner},
                        things=[thing["id"], chat], source="outside")
        if addressed and self.settings.ack_emoji:
            self._ack_reactions[mid] = None
            while len(self._ack_reactions) > self.order.maxlen:
                self._ack_reactions.pop(next(iter(self._ack_reactions)))
            self._spawn(self._auto_ack(mid, self.settings.ack_emoji))

    async def _auto_ack(self, message_id: str, emoji: str) -> None:
        try:
            data = await self.api.add_reaction(message_id, emoji)
        except Exception:
            if self._ack_reactions.get(message_id) is None:
                self._ack_reactions.pop(message_id, None)
            raise
        reaction_id = data.get("reaction_id")
        if not isinstance(reaction_id, str) or not reaction_id:
            self._ack_reactions.pop(message_id, None)
            return
        if message_id not in self._ack_reactions:
            await self.api.delete_reaction(message_id, reaction_id)
            return
        self._ack_reactions[message_id] = reaction_id

    def _clear_ack(self, message_id: str) -> None:
        reaction_id = self._ack_reactions.pop(message_id, None)
        if isinstance(reaction_id, str) and reaction_id:
            self._spawn(self.api.delete_reaction(message_id, reaction_id))

    def _spawn(self, coro) -> None:
        async def notify():
            try:
                await coro
            except Exception as error:
                # Preserve failed delivery evidence; a pairing/owner notification is
                # never blindly retried after an uncertain send.
                self.space.emit("feishu.notification_failed", {"error": str(error)}, source="outside")

        task = asyncio.get_running_loop().create_task(notify())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def run_events(self) -> None:
        wait = 0.5
        while not self._closing:
            try:
                info = await self.api.bot_info()
                self.self_id = info["open_id"]
                self.nickname = info.get("app_name", "")
                await self.events.run(self._on_event, self._set_online)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.error = str(error)
                print(f"Feishu/Lark connection failed: {self.error}", file=sys.stderr, flush=True)
                self.space.emit("feishu.connection_failed", {"error": self.error}, source="outside")
            finally:
                self._set_online(False)
            if not self._closing:
                await asyncio.sleep(wait)
                wait = min(wait * 2, 30)

    async def serve(self, listen: str, ready=None) -> None:
        listener = await self.space.listen(listen)
        task = asyncio.create_task(self.run_events())
        if ready:
            ready(listener.address)
        try:
            await self.space.wait_closed()
        finally:
            self._closing = True
            task.cancel()
            await self.events.close()
            await asyncio.gather(task, return_exceptions=True)
            for pending in list(self._background):
                pending.cancel()
            await asyncio.gather(*self._background, return_exceptions=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="the-harness space feishu", description="A Feishu/Lark bot channel")
    parser.add_argument("--app-id", help="the Feishu/Lark application ID")
    parser.add_argument("--domain", choices=DOMAINS, help="feishu or lark")
    parser.add_argument("--config", help="the account's non-secret settings and pairings (JSON)")
    parser.add_argument("--data", help="a folder for the record (in memory without)")
    parser.add_argument("--listen", default="ws://127.0.0.1:0")
    parser.add_argument("--owner", help="the identity (ed25519:...) that may take the owner role")
    parser.add_argument("--init", action="store_true", help="write --config with --identity and --dm and exit")
    parser.add_argument("--identity", help="the identity this account belongs to (with --init)")
    parser.add_argument("--dm", choices=DM_POLICIES, default="pairing", help="the private-chat policy (with --init)")
    parser.add_argument("--ack-emoji", help="optional Feishu emoji type for automatic ACK reactions on addressed messages")
    args = parser.parse_args(argv)
    try:
        settings = Settings(Path(args.config) if args.config else None)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    settings.app_id = args.app_id or settings.app_id
    settings.domain = args.domain or settings.domain
    if args.ack_emoji is not None:
        settings.ack_emoji = args.ack_emoji.strip()
    if args.init:
        if not args.config:
            parser.error("--init needs --config")
        settings.identity, settings.dm = args.identity or settings.identity, args.dm
        settings.save()
        print(json.dumps({"config": args.config, "identity": settings.identity, "dm": settings.dm}))
        return 0
    secret = os.environ.get("HARNESS_FEISHU_APP_SECRET", "")
    if not settings.app_id or not secret:
        parser.error("app_id and HARNESS_FEISHU_APP_SECRET are required")
    if importlib.util.find_spec("lark_oapi") is None:
        parser.error("install the Feishu channel dependencies: python -m pip install -r packages/feishu/requirements.txt")
    data = Path(args.data) if args.data else None
    if data:
        data.mkdir(parents=True, exist_ok=True)
    channel = FeishuSpace(settings.app_id, app_secret=secret, settings=settings, domain=settings.domain,
                          data=data, owner_identity=args.owner)

    def ready(address):
        if address != "stdio":
            print(json.dumps({"space": address}), flush=True)

    previous_sigterm = None
    if hasattr(signal, "SIGTERM"):
        def _handle_sigterm(_signum, _frame):
            raise SystemExit(0)

        try:
            previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        except ValueError:
            previous_sigterm = None

    try:
        asyncio.run(channel.serve(args.listen, ready))
    except KeyboardInterrupt:
        return 0
    finally:
        if previous_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, previous_sigterm)
            except ValueError:
                pass
        close_sync = getattr(channel.events, "close_sync", None)
        if callable(close_sync):
            close_sync()
    return 0


if __name__ == "__main__":
    sys.exit(main())
