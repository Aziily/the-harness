"""DingTalk Stream wire protocol and session replies, separate from ASP."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

OPEN_URL = "https://api.dingtalk.com/v1.0/gateway/connections/open"
BOT_TOPIC = "/v1.0/im/bot/messages/get"
STREAM_HOST = "wss-open-connection.dingtalk.com"
REPLY_HOST = "oapi.dingtalk.com"
MAX_FRAME = 256 * 1024
HTTP_TIMEOUT = 15

_WIRE_LOG = logging.Logger("dingtalk.wire", logging.CRITICAL + 1)


class _NoHttpRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _NoWebSocketRedirect(connect):
    def process_redirect(self, exc):
        return exc


class Rejected(Exception):
    """The service explicitly declined an operation."""


class DeliveryUnknown(Exception):
    """No reliable receipt for a reply; don't resend it automatically."""


def object_json(value):
    if not isinstance(value, (str, bytes)):
        return {}
    try:
        payload = json.loads(value)
    except (ValueError, RecursionError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _is_endpoint(url, scheme, host, path):
    if not isinstance(url, str) or len(url) > 8192 or any(ord(c) <= 32 for c in url):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == scheme
            and parsed.netloc in {host, f"{host}:443"}
            and parsed.path == path
            and not parsed.fragment
        )
    except ValueError:
        return False


def valid_reply_url(url):
    return _is_endpoint(url, "https", REPLY_HOST, "/robot/sendBySession") and bool(urlsplit(url).query)


def _stream_uri(payload):
    endpoint, ticket = payload.get("endpoint"), payload.get("ticket")
    if (
        not _is_endpoint(endpoint, "wss", STREAM_HOST, "/connect")
        or urlsplit(endpoint).query
        or not isinstance(ticket, str)
        or not 0 < len(ticket) <= 4096
    ):
        raise Rejected("invalid_stream_endpoint")
    return endpoint + "?" + urlencode({"ticket": ticket})


def _post(url, payload):
    request = Request(
        url,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        data=json.dumps(payload, ensure_ascii=False).encode(),
    )
    try:
        with build_opener(_NoHttpRedirect()).open(request, timeout=HTTP_TIMEOUT) as response:
            raw = response.read(MAX_FRAME + 1)
    except HTTPError as exc:
        status = exc.code
        exc.close()
        if 400 <= status < 500 and status != 408:
            raise Rejected("request_rejected") from None
        raise DeliveryUnknown("no_receipt") from None
    except (OSError, HTTPException):
        raise DeliveryUnknown("no_receipt") from None
    result = object_json(raw) if len(raw) <= MAX_FRAME else {}
    if not result:
        raise DeliveryUnknown("no_receipt")
    return result


def _ack(delivery, data, code=200):
    return json.dumps(
        {
            "code": code,
            "headers": {"contentType": "application/json", "messageId": delivery},
            "message": "OK" if code == 200 else "Not Found",
            "data": json.dumps(data),
        }
    )


async def read_connection(socket, receive):
    """Handle each delivery without waiting on an agent turn."""
    async for raw in socket:
        packet = object_json(raw)
        headers = packet.get("headers")
        if not isinstance(headers, dict):
            continue
        kind, topic = packet.get("type"), headers.get("topic")
        if kind == "SYSTEM" and topic == "disconnect":
            return
        delivery = headers.get("messageId")
        if not isinstance(delivery, str) or not delivery or len(delivery) > 512:
            continue
        data = object_json(packet.get("data"))
        if kind == "SYSTEM" and topic == "ping":
            if isinstance(data.get("opaque"), str):
                await socket.send(_ack(delivery, {"opaque": data["opaque"]}))
        elif kind == "CALLBACK":
            if topic == BOT_TOPIC:
                # Routing only validates and publishes to the local space.
                # It never runs an agent turn or performs HTTP.
                if data:
                    receive(delivery, data)
                await socket.send(_ack(delivery, {"response": None}))
            else:
                await socket.send(_ack(delivery, {}, code=404))


class Stream:
    def __init__(self, client_id, client_secret, *, post=_post, socket=_NoWebSocketRedirect,
                 sleep=asyncio.sleep, clock=time.monotonic):
        self._client_id = client_id
        self._client_secret = client_secret
        self._post = post
        self._socket = socket
        self._sleep = sleep
        self._clock = clock

    async def run(self, receive, online, connection_failed):
        delay = 1
        while True:
            connected = None
            try:
                credentials = {
                    "clientId": self._client_id,
                    "clientSecret": self._client_secret,
                    "subscriptions": [{"type": "CALLBACK", "topic": BOT_TOPIC}],
                    "ua": "the-harness-sdk-python/0.1.0",
                }
                result = await asyncio.to_thread(self._post, OPEN_URL, credentials)
                async with self._socket(_stream_uri(result), max_size=MAX_FRAME, open_timeout=HTTP_TIMEOUT,
                                        proxy=None, logger=_WIRE_LOG) as socket:
                    connected = self._clock()
                    online(True)
                    await read_connection(socket, receive)
            except (Rejected, DeliveryUnknown, OSError, WebSocketException, TimeoutError):
                # Exceptions from network libraries can include a ticket or signed URL.
                connection_failed()
            finally:
                online(False)
            if connected is not None and self._clock() - connected >= 30:
                delay = 1
            await self._sleep(delay)
            delay = min(30, delay * 2)

    async def reply(self, url, text):
        if not valid_reply_url(url):
            raise Rejected("invalid_reply_url")
        result = await asyncio.to_thread(self._post, url, {"msgtype": "text", "text": {"content": text}})
        code = result.get("errcode")
        if type(code) is not int:
            raise DeliveryUnknown("no_receipt")
        if code != 0:
            raise Rejected("reply_rejected")
