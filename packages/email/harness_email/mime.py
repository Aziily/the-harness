"""Bounded previews of untrusted MIME and plain-text outbound messages."""

from email import policy
from email.errors import MessageError
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, make_msgid
from html.parser import HTMLParser
import re

# MIME parsing is lazy. A broken header, part or HTML fragment must not stall polling.
_PARSE_ERRORS = (MessageError, ValueError, LookupError, TypeError, AttributeError,
                 AssertionError, RecursionError, OverflowError)


def _safe_text(text: str) -> str:
    # Some legacy charsets decode to unpaired surrogates, which ASP cannot encode as UTF-8.
    return re.sub(r"[\ud800-\udfff]", "�", text)


class _HTMLText(HTMLParser):
    hidden = {"head", "script", "style", "title"}

    def __init__(self):
        super().__init__()
        self.depth = 0
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.depth += 1
        elif tag in {"br", "p", "div", "li", "tr", "hr"}:
            self.text.append("\n")

    def handle_endtag(self, tag):
        if tag in self.hidden:
            self.depth = max(0, self.depth - 1)

    def handle_data(self, data):
        if not self.depth:
            self.text.append(data)


def _body(message: EmailMessage) -> str:
    part = message.get_body(("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, ValueError):
        text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if part.get_content_type() == "text/html":
        parser = _HTMLText()
        parser.feed(text)
        parser.close()
        text = "".join(parser.text)
    return _safe_text(text.strip()[:16000])


def parse_message(raw: bytes) -> dict:
    """Decode a possibly truncated IMAP fetch without following links or opening attachments."""
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
    except _PARSE_ERRORS:
        message = EmailMessage()

    def header(name):
        try:
            return _safe_text(" ".join(str(message.get(name, "")).split())[:1024])
        except _PARSE_ERRORS:
            return ""

    try:
        body = _body(message)
    except _PARSE_ERRORS:
        body = ""
    return {
        "message_id": header("Message-ID"), "from": header("From"), "to": header("To"),
        "subject": header("Subject"), "date": header("Date"),
        "thread_headers": {"in_reply_to": header("In-Reply-To"), "references": header("References")},
        "snippet": " ".join(body.split())[:320], "body": body,
    }


def _address(value: str) -> Address:
    try:
        address = Address(addr_spec=value)
    except _PARSE_ERRORS:
        raise ValueError("Expected one email address") from None
    if not value.isascii() or not address.username or not address.domain or address.addr_spec != value:
        raise ValueError("Expected one bare ASCII email address")
    return address


def compose(sender: str, to: str, subject: str, body: str) -> EmailMessage:
    """Build the same message for IMAP APPEND and explicit SMTP submission."""
    origin = _address(sender)
    message = EmailMessage(policy=policy.SMTP.clone(cte_type="7bit"))
    message["From"] = origin
    message["To"] = _address(to)
    message["Subject"] = subject
    # Reject encoded words that would change the subject shown during approval.
    if message["Subject"] != subject or "\x00" in subject or "".join(subject.splitlines()) != subject:
        raise ValueError("Subject must be a single line of plain text")
    message["Date"] = formatdate()
    message["Message-ID"] = make_msgid(domain=origin.domain)
    message.set_content(body)
    return message
