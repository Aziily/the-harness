"""The Matrix client-server endpoints used by the channel."""

import asyncio
from http.client import HTTPException
import json
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

PREFIX = "/_matrix/client/v3"
MAX_RESPONSE = 8 * 1024 * 1024


class MatrixError(Exception):
    def __init__(self, status, *, uncertain=False):
        super().__init__(f"Matrix HTTP {status}" if status else "Matrix response unavailable")
        self.status = status
        self.uncertain = uncertain


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


class MatrixAPI:
    def __init__(self, homeserver, token):
        parsed = urlsplit(homeserver)
        if (not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment
                or (parsed.scheme != "https" and not (
                    parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "::1", "localhost")))):
            raise ValueError("Use an HTTPS Matrix homeserver URL")
        self.base = homeserver.rstrip("/")
        self._token = token
        self._opener = build_opener(NoRedirect())

    async def request(self, method, path, *, query=None, body=None, timeout=10):
        payload = json.dumps(body).encode() if body is not None else None
        request = Request(self.base + PREFIX + path + ("?" + urlencode(query) if query else ""),
                          data=payload, method=method, headers={
                              "Authorization": "Bearer " + self._token,
                              "Content-Type": "application/json",
                          })

        def fetch():
            try:
                with self._opener.open(request, timeout=timeout) as response:
                    raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise ValueError("response too large")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise ValueError("expected an object")
                return result
            except HTTPError as error:
                error.close()
                raise MatrixError(error.code, uncertain=error.code >= 500) from None
            except (OSError, HTTPException, ValueError):
                raise MatrixError(None, uncertain=True) from None

        return await asyncio.to_thread(fetch)

    async def whoami(self):
        return (await self.request("GET", "/account/whoami")).get("user_id")

    async def sync(self, since, rooms, *, poll_ms):
        selected = sorted(rooms)
        event_filter = {"rooms": selected, "types": ["m.room.encryption"]}
        timeline = {"rooms": selected, "types": ["m.room.message", "m.room.encryption"], "limit": 50}
        ignored = {"types": []}
        query = {"timeout": poll_ms, "set_presence": "offline", "filter": json.dumps({
            "presence": ignored, "account_data": ignored,
            "room": {"rooms": selected, "timeline": timeline, "state": event_filter,
                     "ephemeral": ignored, "account_data": ignored},
        })}
        if since:
            query["since"] = since
        return await self.request("GET", "/sync", query=query, timeout=poll_ms / 1000 + 10)

    async def send(self, room, transaction, body):
        endpoint = f"/rooms/{quote(room, safe='')}/send/m.room.message/{quote(transaction, safe='')}"
        for attempt in range(2):
            try:
                result = await self.request("PUT", endpoint, body=body, timeout=5)
                event_id = result.get("event_id")
                if not isinstance(event_id, str) or not event_id:
                    raise MatrixError(None, uncertain=True)
                return event_id
            except MatrixError as error:
                if attempt:
                    raise MatrixError(error.status, uncertain=True) from None
                if not error.uncertain:
                    raise
                await asyncio.sleep(0.25)
