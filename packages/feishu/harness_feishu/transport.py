"""In-memory tenant authentication, HTTP receipts, and an isolated SDK event worker."""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import subprocess
import sys
import time
import uuid
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from agent_space.space import Failed, Refused, Uncertain

DOMAINS = {"feishu": "https://open.feishu.cn", "lark": "https://open.larksuite.com"}
TOKEN_ERRORS = {99991661, 99991663, 99991664, 99991665, 99991668}
TIMEOUT = 20
DEFAULT_STREAM_ELEMENT_ID = "md_body"
CARD_HEADER_TEMPLATES = (
    "blue", "wathet", "turquoise", "green", "yellow", "orange", "red",
    "carmine", "violet", "purple", "indigo", "grey", "default",
)


def build_markdown_card(
    markdown: str,
    *,
    title: str | None = None,
    template: str = "blue",
    streaming: bool = False,
    element_id: str = DEFAULT_STREAM_ELEMENT_ID,
    summary: str | None = None,
) -> dict:
    """Build a Feishu Card JSON 2.0 payload with a markdown body element."""
    config: dict[str, object] = {"update_multi": True, "wide_screen_mode": True}
    if streaming:
        config["streaming_mode"] = True
        config["streaming_config"] = {
            "print_frequency_ms": {"default": 50},
            "print_step": {"default": 2},
            "print_strategy": "fast",
        }
    if summary is not None:
        config["summary"] = {"content": summary}
    element: dict[str, object] = {"tag": "markdown", "content": markdown}
    if element_id:
        element["element_id"] = element_id
    card: dict[str, object] = {
        "schema": "2.0",
        "config": config,
        "body": {"elements": [element]},
    }
    if title:
        card["header"] = {
            "title": {"tag": "plain_text", "content": title},
            "template": template or "blue",
        }
    return card


class FeishuAPI:
    """Credentials and tenant tokens live only in this process's memory.

    ``request_json`` and ``clock`` allow offline platform fixtures without real credentials.
    There is no automatic retry of a send whose delivery cannot be confirmed.
    """

    def __init__(self, app_id, app_secret, domain="feishu", *, request_json=None, clock=time.monotonic):
        if domain not in DOMAINS:
            raise ValueError("domain must be feishu or lark")
        self.app_id, self.app_secret, self.domain = app_id, app_secret, domain
        self._request_json = request_json or self._http
        self._clock = clock
        self._token = ""
        self._expires = 0.0
        self._lock = asyncio.Lock()

    async def _http(self, method, path, *, body=None, headers=None, query=None):
        def fetch():
            url = DOMAINS[self.domain] + path
            if query:
                url += "?" + urlencode(query)
            request = Request(url, method=method, headers={"Content-Type": "application/json", **(headers or {})},
                              data=json.dumps(body).encode("utf-8") if body is not None else None)
            try:
                response = urlopen(request, timeout=TIMEOUT)
            except HTTPError as error:
                # Platform failures, including expired tokens, also arrive as HTTP errors.
                with error:
                    try:
                        payload = json.load(error)
                    except (ValueError, UnicodeError):
                        raise OSError(f"Feishu HTTP {error.code} without a JSON receipt") from None
                if isinstance(payload, dict) and payload.get("code"):
                    return payload
                raise OSError(f"Feishu HTTP {error.code} without an error receipt")
            with response:
                return json.load(response)

        return await asyncio.to_thread(fetch)

    def _error(self, payload):
        message = str(payload.get("msg") or "Feishu API rejected the request")
        for secret in (self.app_secret, self._token):
            if secret:
                message = message.replace(secret, "[redacted]")
        return Failed("feishu.api_error", message, data={"code": payload.get("code")})

    async def token(self, force=False):
        async with self._lock:
            if not force and self._token and self._clock() < self._expires:
                return self._token
            if not self.app_id or not self.app_secret:
                raise Refused("feishu.auth_failed", "set app_id and HARNESS_FEISHU_APP_SECRET")
            try:
                payload = await self._request_json("POST", "/open-apis/auth/v3/tenant_access_token/internal",
                                                   body={"app_id": self.app_id, "app_secret": self.app_secret})
            except (OSError, ValueError, HTTPException):
                raise Refused("feishu.auth_failed", "could not obtain a tenant access token; nothing was sent") from None
            if not isinstance(payload, dict):
                raise Refused("feishu.auth_failed", "Feishu returned an invalid tenant token receipt")
            if payload.get("code") != 0:
                raise self._error(payload)
            token, expires = payload.get("tenant_access_token"), payload.get("expire")
            if not isinstance(token, str) or not token or not isinstance(expires, (int, float)) or expires <= 0:
                raise Refused("feishu.auth_failed", "Feishu returned an invalid tenant token receipt")
            self._token = token
            self._expires = self._clock() + expires - min(60, expires * 0.1)
            return self._token

    async def request(self, method, path, body=None, query=None):
        for attempt in range(2):
            token = await self.token()
            try:
                payload = await self._request_json(method, path, body=body,
                                                   headers={"Authorization": f"Bearer {token}"}, query=query)
                if not isinstance(payload, dict) or "code" not in payload:
                    raise ValueError("invalid API receipt")
            except (OSError, ValueError, HTTPException):
                if method == "POST" and path.startswith("/open-apis/im/v1/messages"):
                    raise Uncertain("feishu.delivery_unknown", "no valid receipt from Feishu",
                                    known={"handed_to_http": True}, unconfirmed=["delivered"]) from None
                if method == "PATCH" and path.startswith("/open-apis/cardkit/v1/cards/") and path.endswith("/settings"):
                    raise Uncertain("feishu.delivery_unknown", "no valid receipt from Feishu",
                                    known={"handed_to_http": True}, unconfirmed=["streaming_stopped"]) from None
                raise Failed("feishu.transport", "no valid receipt from Feishu") from None
            if payload["code"] == 0:
                return payload
            if payload["code"] in TOKEN_ERRORS and attempt == 0:
                # Only an explicit rejection is safe to retry. Concurrent requests may
                # already have refreshed the token; do not invalidate their new token.
                if self._token == token:
                    self._token, self._expires = "", 0
                continue
            raise self._error(payload)
        raise AssertionError("unreachable")

    async def bot_info(self):
        payload = await self.request("GET", "/open-apis/bot/v3/info")
        bot = payload.get("bot") or {}
        if not bot.get("open_id"):
            raise Failed("feishu.api_error", "bot info receipt has no open_id")
        return bot

    async def _send_message(self, chat, msg_type, content, *, reply_to=None, in_thread=False):
        body = {"msg_type": msg_type, "content": json.dumps(content, ensure_ascii=False), "uuid": str(uuid.uuid4())}
        if reply_to:
            path = f"/open-apis/im/v1/messages/{quote(reply_to, safe='')}/reply"
            body["reply_in_thread"] = bool(in_thread)
            payload = await self.request("POST", path, body)
        else:
            kind, target = chat.split(":", 1)
            body["receive_id"] = target
            payload = await self.request("POST", "/open-apis/im/v1/messages", body,
                                         query={"receive_id_type": "open_id" if kind == "private" else "chat_id"})
        data = payload.get("data") or {}
        if not data.get("message_id"):
            raise Uncertain("feishu.delivery_unknown", "Feishu accepted the request without a message ID",
                            known={"accepted": True}, unconfirmed=["delivered"])
        return data

    async def send_text(self, chat, text, *, reply_to=None, in_thread=False):
        return await self._send_message(chat, "text", {"text": text}, reply_to=reply_to, in_thread=in_thread)

    async def send_card(self, chat, card, *, reply_to=None, in_thread=False):
        return await self._send_message(chat, "interactive", card, reply_to=reply_to, in_thread=in_thread)

    async def add_reaction(self, message_id, emoji):
        path = f"/open-apis/im/v1/messages/{quote(message_id, safe='')}/reactions"
        payload = await self.request("POST", path, {"reaction_type": {"emoji_type": emoji}})
        data = payload.get("data") or {}
        reaction_id = data.get("reaction_id")
        if not isinstance(reaction_id, str) or not reaction_id:
            raise Uncertain("feishu.delivery_unknown", "Feishu accepted the reaction without a reaction_id",
                            known={"accepted": True}, unconfirmed=["reaction_id"])
        return data

    async def delete_reaction(self, message_id, reaction_id):
        path = f"/open-apis/im/v1/messages/{quote(message_id, safe='')}/reactions/{quote(reaction_id, safe='')}"
        payload = await self.request("DELETE", path)
        return payload.get("data") or {}

    async def create_card(self, card):
        payload = await self.request("POST", "/open-apis/cardkit/v1/cards",
                                     {"type": "card_json", "data": json.dumps(card, ensure_ascii=False)})
        data = payload.get("data") or {}
        if not data.get("card_id"):
            raise Failed("feishu.api_error", "card creation receipt has no card_id")
        return data

    async def update_card_content(self, card_id, element_id, content, *, sequence, uuid_str=None):
        path = f"/open-apis/cardkit/v1/cards/{quote(card_id, safe='')}/elements/{quote(element_id, safe='')}/content"
        body = {"content": content, "sequence": int(sequence), "uuid": uuid_str or str(uuid.uuid4())}
        payload = await self.request("PUT", path, body)
        return payload.get("data") or {}

    async def update_card_settings(self, card_id, settings, *, sequence, uuid_str=None):
        path = f"/open-apis/cardkit/v1/cards/{quote(card_id, safe='')}/settings"
        body = {"settings": json.dumps(settings, ensure_ascii=False),
                "sequence": int(sequence), "uuid": uuid_str or str(uuid.uuid4())}
        payload = await self.request("PATCH", path, body)
        return payload.get("data") or {}

    async def groups(self):
        groups, page_token = [], ""
        while True:
            query = {"page_size": 100, "user_id_type": "open_id"}
            if page_token:
                query["page_token"] = page_token
            data = (await self.request("GET", "/open-apis/im/v1/chats", query=query)).get("data") or {}
            groups.extend({"group": item["chat_id"], "name": item.get("name", item["chat_id"])}
                          for item in data.get("items") or [] if item.get("chat_id"))
            if not data.get("has_more"):
                return groups
            next_token = data.get("page_token")
            if not next_token or next_token == page_token:
                raise Failed("feishu.api_error", "invalid group pagination receipt")
            page_token = next_token


class WebSocketEvents:
    """Run the SDK, which owns its asyncio loop, in a child process.

    Only event envelopes and online transitions cross stdout. The secret is inherited
    through the environment, never put in argv or an account file.
    """

    def __init__(self, app_id, app_secret, domain="feishu"):
        if domain not in DOMAINS:
            raise ValueError("domain must be feishu or lark")
        self.app_id, self.app_secret, self.domain = app_id, app_secret, domain
        self.process = None
        self._atexit_registered = False

    def _register_atexit(self):
        if not self._atexit_registered:
            atexit.register(self.close_sync)
            self._atexit_registered = True

    def _unregister_atexit(self):
        if self._atexit_registered:
            atexit.unregister(self.close_sync)
            self._atexit_registered = False

    async def run(self, on_event, on_online):
        env = {**os.environ, "HARNESS_FEISHU_APP_SECRET": self.app_secret}
        # Installed Harness packages are activated on sys.path, not necessarily
        # PYTHONPATH. Carry that activation into the SDK child process.
        env["PYTHONPATH"] = os.pathsep.join(str(p) for p in sys.path if p)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "harness_feishu.gateway", "--app-id", self.app_id,
            "--domain", self.domain, "--watch-stdin",
            env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=4 * 1024 * 1024)
        self.process = process
        self._register_atexit()
        try:
            while line := await process.stdout.readline():
                item = json.loads(line)
                if item.get("type") == "event":
                    on_event(item["data"])
                elif item.get("type") == "online":
                    on_online(bool(item["online"]))
                elif item.get("type") == "error":
                    raise RuntimeError(item["message"])
            code = await process.wait()
            raise RuntimeError(f"Feishu WebSocket worker exited ({code})")
        finally:
            on_online(False)
            await self.close()

    async def close(self):
        process = self.process
        if process is None:
            self._unregister_atexit()
            return
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            else:
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except asyncio.TimeoutError:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
        self.process = None
        self._unregister_atexit()

    def close_sync(self, timeout=2.0):
        """Synchronously terminate and reap the gateway worker during process exit."""
        process = self.process
        self.process = None
        self._unregister_atexit()
        if process is None:
            return
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        if process.returncode is not None:
            return
        transport = getattr(process, "_transport", None)
        popen = transport.get_extra_info("subprocess") if transport is not None else None
        if popen is not None and hasattr(popen, "poll") and hasattr(popen, "wait"):
            if popen.poll() is None:
                try:
                    popen.terminate()
                except OSError:
                    pass
                try:
                    popen.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    try:
                        popen.kill()
                    except OSError:
                        pass
                    try:
                        popen.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        pass
            return
        try:
            process.terminate()
        except (ProcessLookupError, OSError):
            pass
