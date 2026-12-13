"""Slack Web API requests and one Socket Mode connection, without delivery retries."""

import asyncio
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
import json
import re
from urllib.parse import parse_qs, urlencode

from agent_space.transport import Connection, connect

TIMEOUT = 10
MAX_RESPONSE = 8 * 1024 * 1024
METHODS = {"apps.connections.open", "auth.test", "chat.postMessage", "reactions.add", "conversations.history"}
# ASP connect also accepts process commands and HTTP streams. Accept only Slack's
# WSS endpoints, including the regional wss-*.slack.com hosts.
SOCKET_URL = re.compile(r"wss://wss(?:-[a-z0-9]+)*\.slack\.com(?::443)?/link/?\?([A-Za-z0-9._~%+&=:/?,-]+)")


class SlackError(Exception):
    def __init__(self, code, *, uncertain=False, retry_after=0):
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain
        self.retry_after = retry_after


class SlackAPI:
    def __init__(self, bot_token: str, app_token: str):
        self._bot = bot_token
        self._app = app_token

    async def call(self, method: str, **fields) -> dict:
        if method not in METHODS:
            raise ValueError("Unsupported Slack API method")
        return await asyncio.to_thread(self._request, method, fields)

    def _request(self, method, fields):
        token = self._app if method == "apps.connections.open" else self._bot
        path = "/api/" + method
        headers = {"Authorization": "Bearer " + token}
        if method == "conversations.history":
            verb, body = "GET", None
            path += "?" + urlencode(fields)
        else:
            verb, body = "POST", json.dumps(fields).encode()
            headers["Content-Type"] = "application/json; charset=utf-8"

        # No automatic redirects: the Authorization header must stay on slack.com.
        try:
            with closing(HTTPSConnection("slack.com", timeout=TIMEOUT)) as conn:
                conn.request(verb, path, body=body, headers=headers)
                with conn.getresponse() as response:
                    status = response.status
                    if status == 429:
                        delay = response.getheader("Retry-After") or ""
                        seconds = int(delay) if re.fullmatch(r"[0-9]{1,9}", delay) else 1
                        raise SlackError("ratelimited", retry_after=seconds)
                    if status != 200:
                        raise SlackError(f"http_{status}", uncertain=status == 408 or status >= 500)
                    raw = response.read(MAX_RESPONSE + 1)
        except (OSError, HTTPException, ValueError):
            raise SlackError("transport_error", uncertain=True) from None

        try:
            if len(raw) > MAX_RESPONSE:
                raise ValueError
            result = json.loads(raw)
        except (ValueError, RecursionError):
            raise SlackError("invalid_response", uncertain=True) from None
        if isinstance(result, dict) and result.get("ok") is True:
            return result
        if isinstance(result, dict) and result.get("ok") is False:
            code = result.get("error")
            if (isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code)
                    and self._bot not in code and self._app not in code):
                raise SlackError(code, uncertain=code in {"internal_error", "fatal_error", "request_timeout"})
        raise SlackError("invalid_response", uncertain=True)

    async def open_socket(self) -> Connection:
        url = (await self.call("apps.connections.open")).get("url")
        match = SOCKET_URL.fullmatch(url) if isinstance(url, str) else None
        if not match or "ticket" not in parse_qs(match[1]):
            raise SlackError("invalid_socket_url")
        try:
            return await asyncio.wait_for(connect(url), TIMEOUT)
        except Exception:
            # Transport backends can include the one-use ticket in their exception.
            raise SlackError("socket_connection_failed") from None
