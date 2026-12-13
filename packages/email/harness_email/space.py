"""An owner-bound ASP space for selected IMAP folders and explicit SMTP submission."""

import argparse
import asyncio
from collections import deque
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from agent_space.space import Failed, Refused, Space, SqliteStore
from harness.sdk import atomic_write

from .mailbox import Mailbox


def _verb(line, effect, *, target=None, required=(), **properties):
    return {
        "line": line, "effect": effect, "default": {"end": "refused"}, "stale": "allow",
        "outcomes": ["done", "refused", "failed", "unknown"],
        **({"object": target} if target else {}),
        "params": {"type": "object", "properties": properties, "required": list(required),
                   "additionalProperties": False},
    }


FOLDER = {"type": "string", "minLength": 1}
COMPOSE = {
    "required": ("to", "subject", "body"),
    "to": {"type": "string", "minLength": 1, "maxLength": 254},
    "subject": {"type": "string", "maxLength": 500},
    "body": {"type": "string", "minLength": 1, "maxLength": 50000},
}
VOCABULARY = {
    "namespaces": {"email": {"version": "0.1.0", "line": "A mailbox over IMAP and SMTP"}},
    "types": {
        "email.account": {"line": "IMAP connection status and selected folders."},
        "email.folder": {"line": "A selected IMAP folder and its chat ID."},
        "email.message": {"line": "Untrusted mail. Use its message handle for reading or changing it."},
    },
    "verbs": {
        "email.list_folders": _verb("List configured IMAP folders and the drafts destination.", "read",
                                    target="email.account"),
        "email.search_mailbox": _verb("Search a folder for text, newest first.", "read",
                                      target="email.folder", query={"type": "string", "maxLength": 500}),
        "email.read_message": _verb("Read message text without changing the seen flag.", "read", target="email.message"),
        "email.mark_read": _verb("Mark a message read, or unread with read=false.", "change", target="email.message",
                                 read={"type": "boolean"}),
        "email.move_folder": _verb("Move a message to another configured folder.", "change", target="email.message",
                                   required=("destination",), destination=FOLDER),
        "email.create_draft": _verb("Save a plain-text draft for one address.", "change", target="email.account", **COMPOSE),
        "email.send_email": _verb("Send plain text to one address over SMTP.", "send", **COMPOSE),
    },
    "events": {
        "email.online": {"line": "IMAP connection status changed.", "perceived": "all"},
        "email.message": {"line": "New mail from outside the space.", "perceived": "all"},
    },
    "forms": {"text": {"line": "Recent mail.", "media": "text/plain"}},
}


def _record(data, owner, mailbox):
    """Keep separate ASP records for different folder permissions. Only carry over UID cursors."""
    root = data / sha256(f"{owner}:{mailbox.account}".encode()).hexdigest()
    current = root / "current"
    scope = json.dumps(sorted(mailbox.chats))
    previous = current.read_text(encoding="utf-8") if current.exists() else None

    def database(selection):
        return SqliteStore(root / (sha256(selection.encode()).hexdigest() + ".db"))

    store = database(scope)
    try:
        if previous != scope:
            if previous is not None:
                with closing(database(previous)) as prior:
                    store.set_meta("uids", prior.get_meta("uids") or "{}")
            atomic_write(current, scope, private=True)
        return store
    except BaseException:
        store.close()
        raise


class EmailSpace:
    def __init__(self, mailbox, owner, data, *, wake="off"):
        if not owner:
            raise ValueError("Specify the owning identity")
        self.mailbox, self.owner, self.wake = mailbox, owner, wake
        self.online = None
        self.joined = asyncio.Event()
        store = _record(data, owner, mailbox)
        # Keep the record identity stable so reconnecting clients resume at the right sequence.
        if not store.get_meta("space_id"):
            store.set_meta("space_id", "email:" + uuid4().hex)
        self.space = Space(
            id=store.get_meta("space_id"), store=store, keep_seconds=30 * 86400, vocabulary=VOCABULARY,
            capabilities={
                "state": "external", "lifetime": "lasting", "forms": ["text"],
                "participants": {
                    "roles": {"owner": {"line": "The owning identity.", "verbs": list(VOCABULARY["verbs"]),
                                        "consent": True}},
                    "default_role": "owner", "outside": True,
                },
            },
        )
        self.recent = deque(maxlen=30)
        for event in store.read(start=max(1, store.head() - 100)):
            if event["type"] == "email.message":
                self.recent.append(event["data"])
        self.space.handlers.admit = self.admit
        self.space.handlers.observe = self.observe
        self.space.handlers.verbs.update(dict.fromkeys(VOCABULARY["verbs"], self.act))

    def admit(self, request):
        if request.get("participant") != self.owner:
            raise Refused("forbidden", "Only the identity that owns this mailbox may join")
        self.joined.set()
        return "owner"

    def observe(self, ctx):
        things = [{"id": self.mailbox.account, "type": "email.account", "online": bool(self.online)},
                  *self.mailbox.list_folders()["folders"]]
        things.extend({"id": msg["message"], "type": "email.message", **msg} for msg in self.recent)
        out = {"structure": {"things": things}}
        if "text" in ctx.forms:
            lines = [f"[{msg['folder']}] {msg['text']}" for msg in self.recent]
            out["forms"] = {"text": {"media": "text/plain", "data": "\n".join(lines) or "(no messages)"}}
        return out

    async def act(self, ctx):
        verb = VOCABULARY["verbs"][ctx.verb]
        action = getattr(self.mailbox, ctx.verb.split(".")[1])
        if "object" not in verb and ctx.object is not None:
            raise Refused("email.invalid", "Address the recipient with the to argument only")
        if verb.get("object") == "email.account" and ctx.object != self.mailbox.account:
            raise Refused("email.account", "Select this mailbox's account object")
        args = (ctx.object,) if verb.get("object") in ("email.folder", "email.message") else ()
        result = await asyncio.to_thread(action, *args, **ctx.args)
        return {"result": result}

    async def poll_once(self):
        store = self.space.store
        online = True
        cursors = json.loads(store.get_meta("uids") or "{}")
        for chat, folder in self.mailbox.chats.items():
            previous = cursors.get(chat)
            try:
                cursor, messages = await asyncio.to_thread(self.mailbox.poll, chat, previous)
            except (Failed, Refused):
                online = False
                continue
            if cursor == previous:
                continue
            # Append the record and advance its UID watermark in the same SQLite transaction.
            with store.transaction():
                cursors[chat] = cursor
                store.set_meta("uids", json.dumps(cursors))
                for msg in messages:
                    msg.update(group_name=folder, owner=False, others=True, named=False, addressed=self.wake == "all",
                               text=f"{msg['from']} — {msg['subject']}\n{msg['snippet']}")
                    self.space.emit("email.message", msg, things=[msg["message"]], source="outside")
            self.recent.extend(messages)
        if self.online != online:
            self.online = online
            self.space.emit("email.online", {"online": online}, things=[self.mailbox.account], source="outside")

    async def poll(self):
        await self.joined.wait()
        delay = 60
        while True:
            await self.poll_once()
            delay = 60 if self.online else min(300, delay * 2)
            await asyncio.sleep(delay)

    async def serve(self, listen):
        listener = await self.space.listen(listen)
        print(json.dumps({"space": listener.address}), flush=True)
        polling = asyncio.create_task(self.poll())
        closing = asyncio.create_task(self.space.wait_closed())
        try:
            done, _ = await asyncio.wait((polling, closing), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            polling.cancel()
            await asyncio.gather(polling, return_exceptions=True)
            await self.space.close()
            await closing


def main(argv=None):
    parser = argparse.ArgumentParser(description="Serve an email account")
    parser.add_argument("--folders", default="INBOX", help="comma-separated IMAP folders")
    parser.add_argument("--drafts", default="Drafts", help="IMAP draft destination")
    parser.add_argument("--wake", choices=("off", "all"), default="off")
    parser.add_argument("--config", type=Path, help="host account path")
    parser.add_argument("--data", type=Path, help="directory for the local record and UID cursors")
    parser.add_argument("--owner", required=True, help="ASP identity allowed to enter the mailbox")
    parser.add_argument("--listen", default="ws://127.0.0.1:0")
    args = parser.parse_args(argv)
    data = args.data or (args.config.with_suffix(".state") if args.config else None)
    if data is None:
        parser.error("Specify --data or --config for the local mail record")
    folders = [item.strip() for item in args.folders.split(",") if item.strip()]
    try:
        mailbox = Mailbox(folders, args.drafts)
        space = EmailSpace(mailbox, args.owner, data, wake=args.wake)
    except ValueError as error:
        parser.error(str(error))
    asyncio.run(space.serve(args.listen))
    return 0
