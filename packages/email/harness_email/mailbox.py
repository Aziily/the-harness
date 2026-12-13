"""Blocking, TLS-only mail operations. Every call owns its connection."""

from base64 import b64encode
from contextlib import contextmanager, suppress
from email import policy
from hashlib import sha256
import imaplib
import os
import re
import smtplib
import ssl

from agent_space.space import Failed, Refused, Uncertain

from .mime import compose, parse_message

FETCH_BYTES = 256 * 1024
BATCH = 20
TIMEOUT = 30


def _quote(value):
    if not value or not value.isprintable():
        raise ValueError("Expected a nonempty value without control characters")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _folder(name):
    """IMAP4rev1 mailbox names use modified UTF-7 (RFC 3501 §5.1.3)."""
    def encode(match):
        return "&" + b64encode(match[0].encode("utf-16be"), b"+,").decode().rstrip("=") + "-"

    return re.sub(r"[^\x20-\x7e]+", encode, _quote(name).replace("&", "&-"))


def _ok(response):
    status, data = response
    if status != "OK":
        raise Failed("email.imap", "IMAP refused the request. Check the folder and permissions.")
    return data


def _number(client, field):
    _, values = client.response(field)
    if not values or not values[0] or not values[0].isdigit() or int(values[0]) < 1:
        raise Failed("email.imap", f"Missing or invalid {field} in the IMAP response")
    return int(values[0])


def _uids(client, *criteria):
    rows = _ok(client.uid("SEARCH", None, *criteria))
    return sorted({int(uid) for row in rows if row for uid in row.split()})


def _fetch(client, folder, chat, validity, uid, *, body=False):
    rows = _ok(client.uid("FETCH", str(uid), f"(UID BODY.PEEK[]<0.{FETCH_BYTES}>)"))
    raw = next((item[1] for item in rows if isinstance(item, tuple)), None)
    if raw is None:
        raise Refused("email.missing", "Message unavailable. Search the folder again.")
    message = parse_message(raw[:FETCH_BYTES])
    if not body:
        message.pop("body")
    return {**message, "message": f"{chat}:{validity}:{uid}", "chat": chat, "folder": folder, "uid": uid}


@contextmanager
def _writing():
    try:
        yield
    except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused):
        raise Failed("email.smtp", "SMTP rejected the message. Check the recipient and account.") from None
    except (OSError, imaplib.IMAP4.abort):
        raise Uncertain("email.unknown", "Connection lost. Check the mailbox before retrying.") from None


class Mailbox:
    def __init__(self, folders, drafts):
        self.folders = tuple(dict.fromkeys("INBOX" if f.upper() == "INBOX" else f for f in folders))
        self.drafts = drafts
        if not self.folders:
            raise ValueError("Specify at least one IMAP folder")
        for name in (*self.folders, drafts):
            _folder(name)
        for key in ("EMAIL_IMAP_HOST", "EMAIL_SMTP_HOST", "EMAIL_USERNAME", "EMAIL_PASSWORD"):
            if not os.environ.get(key) or not os.environ[key].isprintable():
                raise ValueError(f"Set {key} in the environment")
        self.imap_host = os.environ["EMAIL_IMAP_HOST"]
        self.smtp_host = os.environ["EMAIL_SMTP_HOST"]
        self.username = os.environ["EMAIL_USERNAME"]
        scope = f"{self.imap_host.lower()}\0{self.username}"
        self.account = "account:" + sha256(scope.encode()).hexdigest()[:24]
        self.chats = {"mail:" + sha256(f"{scope}\0{folder}".encode()).hexdigest()[:24]: folder
                      for folder in self.folders}
        self._password = os.environ["EMAIL_PASSWORD"]
        self._tls = ssl.create_default_context()

    @contextmanager
    def _session(self, folder=None, *, writable=False):
        if folder is not None and folder not in self.folders:
            raise Refused("email.folder", "Choose a folder from email.list_folders")
        try:
            client = imaplib.IMAP4_SSL(self.imap_host, 993, ssl_context=self._tls, timeout=TIMEOUT)
            try:
                _ok(client.login(_quote(self.username), self._password))
                if folder is not None:
                    _ok(client.select(_folder(folder), readonly=not writable))
                yield client
            finally:
                with suppress(OSError, imaplib.IMAP4.error):
                    client.logout()
        except (OSError, imaplib.IMAP4.error, ValueError):
            # Provider errors can contain credentials or message content.
            raise Failed("email.imap", "IMAP failed. Check the account, TLS and folder settings.") from None

    def _resolve(self, chat):
        if chat not in self.chats:
            raise Refused("email.folder", "Choose a folder from email.list_folders")
        return self.chats[chat]

    def poll(self, chat, previous):
        """Start at the live edge. A new UIDVALIDITY establishes a new UID namespace."""
        folder = self._resolve(chat)
        with self._session(folder) as client:
            validity = _number(client, "UIDVALIDITY")
            if previous is None:
                return [validity, _number(client, "UIDNEXT") - 1], []
            old_validity, watermark = previous
            if old_validity != validity:
                watermark = 0
            # A reversed range (n:*) includes the last UID even when it is below n.
            uids = _uids(client, "UID", f"{watermark + 1}:*")
            pending = [uid for uid in uids if uid > watermark][:BATCH]
            messages = [_fetch(client, folder, chat, validity, uid) for uid in pending]
            return [validity, pending[-1] if pending else watermark], messages

    def list_folders(self):
        folders = [{"id": chat, "type": "email.folder", "name": name} for chat, name in self.chats.items()]
        return {"folders": folders, "drafts": self.drafts}

    def search_mailbox(self, chat, query=""):
        if query and not query.isprintable():
            raise Refused("email.query", "Use a single line of text")
        folder = self._resolve(chat)
        with self._session(folder) as client:
            validity = _number(client, "UIDVALIDITY")
            if query:
                # A synchronizing literal carries UTF-8 text, never raw IMAP criteria.
                client.literal = query.encode("utf-8")
                uids = _uids(client, "CHARSET", "UTF-8", "TEXT")
            else:
                uids = _uids(client, "ALL")
            return {"messages": [_fetch(client, folder, chat, validity, uid) for uid in reversed(uids[-BATCH:])]}

    @contextmanager
    def _message(self, message, *, writable=False):
        match = re.fullmatch(r"(.+):([1-9][0-9]{0,9}):([1-9][0-9]{0,9})", message)
        if not match:
            raise Refused("email.missing", "Use a message ID from email.search_mailbox")
        chat, validity, uid = match.groups()
        folder = self._resolve(chat)
        with self._session(folder, writable=writable) as client:
            if _number(client, "UIDVALIDITY") != int(validity):
                raise Refused("email.stale", "Folder changed. Search it again.")
            if writable and int(uid) not in _uids(client, "UID", uid):
                raise Refused("email.missing", "Message no longer in this folder")
            yield client, folder, chat, int(validity), int(uid)

    def read_message(self, message):
        with self._message(message) as (client, folder, chat, validity, uid):
            return _fetch(client, folder, chat, validity, uid, body=True)

    def mark_read(self, message, read=True):
        with self._message(message, writable=True) as (client, _, _, _, uid), _writing():
            _ok(client.uid("STORE", str(uid), "+FLAGS" if read else "-FLAGS", r"(\Seen)"))
        return {"message": message, "read": read}

    def move_folder(self, message, destination):
        if destination not in self.folders:
            raise Refused("email.folder", "Choose a destination from email.list_folders")
        with self._message(message, writable=True) as (client, folder, _, _, uid):
            if destination == folder:
                raise Refused("email.folder", "Choose a different folder")
            # UID MOVE is atomic for a single message. Never issue mailbox-wide EXPUNGE.
            with _writing():
                _ok(client.uid("MOVE", str(uid), _folder(destination)))
        return {"message": message, "destination": destination}

    def _compose(self, to, subject, body):
        try:
            return compose(self.username, to, subject, body)
        except ValueError:
            raise Refused("email.invalid", "Check sender, recipient and subject. Use one plain address.") from None

    def create_draft(self, to, subject, body):
        mail = self._compose(to, subject, body)
        with self._session() as client, _writing():
            _ok(client.append(_folder(self.drafts), r"(\Draft)", None, mail.as_bytes(policy=policy.SMTP)))
        return {"folder": self.drafts, "message_id": str(mail["Message-ID"])}

    def send_email(self, to, subject, body):
        mail = self._compose(to, subject, body)
        try:
            client = smtplib.SMTP_SSL(self.smtp_host, 465, timeout=TIMEOUT, context=self._tls)
            try:
                client.login(self.username, self._password)
                with _writing():
                    client.send_message(mail, from_addr=self.username, to_addrs=[to])
            finally:
                with suppress(OSError):
                    client.close()
        except (OSError, ValueError):
            raise Failed("email.smtp", "SMTP failed. Check the account and TLS settings.") from None
        return {"to": to, "message_id": str(mail["Message-ID"])}
