# Email

Connect an IMAP mailbox to Ghost Bot, save drafts and explicitly submit plain-text mail over SMTP. Use a dedicated account with password or app-password authentication. The package uses Python's standard library and the Agent Space Protocol SDK that ships with The Harness.

## Connect

```sh
the-harness install ./packages/email --link --yes
```

Set these variables in the environment of the process serving the space. In channel mode the host passes its environment to the space. Keep passwords out of command arguments and configuration files.

| Variable | Value |
| --- | --- |
| `EMAIL_IMAP_HOST` | IMAP hostname, implicit TLS on port 993 |
| `EMAIL_SMTP_HOST` | SMTP hostname, implicit TLS on port 465 |
| `EMAIL_USERNAME` | One full email address used for login and as the sender |
| `EMAIL_PASSWORD` | Account or app password shared by both servers |

Choose **Email** in the identity's channels. Specify the comma-separated IMAP folders to monitor and allow for actions (default `INBOX`) and an existing drafts folder (default `Drafts`). New mail is recorded by default. You can opt into waking the agent on each message.

For a standalone space, provide the owning identity's ASP public key and a private directory for the record.

```sh
python -m harness.space.serve email --owner 'ed25519:YOUR_IDENTITY' --data ./email-state --folders INBOX,Archive
```

## Delivery and access

Only the owning identity can join. After it joins, the first poll establishes a baseline at each folder's next UID. Subsequent polls run every minute, with backoff on errors. Each folder emits up to 20 new messages per poll in UID order. A SQLite transaction saves the events and their UID watermark together. A change of IMAP UIDVALIDITY invalidates old message handles and processes the new UID namespace from the start. Moving mail into another monitored folder can generate another event with its new UID.

The local ASP record contains private message previews, action arguments and results. Protect it like the mailbox. Its scope includes the identity, IMAP host, account and selected folders. When you change the folder selection, only the UID cursors carry over. Re-enabling a folder resumes at its previous cursor. The space treats all headers and bodies as outside content, even when the From address matches the owner. Chat answers stay local.

Use the account and folder objects from the ASP observation. Their IDs are scoped to the IMAP account. Each folder ID matches the `chat` field of its incoming events, so the host can check folder access before a search.

| Effect | Verb | Arguments |
| --- | --- | --- |
| Read | `email.list_folders` | Account object. Lists allowed folders and the draft destination |
| Read | `email.search_mailbox` | Folder object, optional `query`. Returns up to 20 newest matches |
| Read | `email.read_message` | Use the `message` handle from search or an event as the action object |
| Change | `email.mark_read` | Message object, optional `read=false` to mark unread |
| Change | `email.move_folder` | Message object and `destination`. Requires server support for UID MOVE |
| Change | `email.create_draft` | Account object and `to`, `subject`, `body`. Appends to the drafts folder with the draft flag |
| Send | `email.send_email` | `to`, `subject`, `body`. The agent applies its approval and place rules |

Reads use IMAP EXAMINE and BODY.PEEK. They fetch the first 256 KiB and return up to 16,000 text characters. Previews omit attachments and prefer plain text over HTML. Drafts and sends take one bare ASCII email address and plain-text content. Check the mailbox before retrying an uncertain delivery.

## Test offline

```sh
python -m unittest discover -s packages/email/tests -v
python tools/check.py email
```
