# DingTalk / 钉钉

Receive text in private chats and group @mentions and reply in the same
conversation. The bot opens an outbound DingTalk Stream Mode connection; no
public callback server is needed.

## Setup

1. In [DingTalk Open Platform](https://open-dev.dingtalk.com/) create an
   enterprise internal application and add its bot capability. Select
   **Stream Mode** for receiving robot messages. Set the application's
   visibility to the people who should reach the bot, then publish it.
2. Install the dependency in the Python environment that runs The Harness:
   `python -m pip install -r packages/dingtalk/requirements.txt`. Then install
   the package. For a checkout, run
   `the-harness install ./packages/dingtalk --link --yes`.
3. In The Harness's channel settings, add a DingTalk account and enter the
   app's Client ID and Client Secret. The channel loader supplies them as
   environment variables; they aren't part of the account's JSON.
4. Enter the permitted private sender IDs and group conversation IDs. Add
   the bot to each group in DingTalk and @mention it there. The channel
   reads text only, and plain messages in a group don't wake it.

## Allowed conversations

Both lists start empty, which blocks all inbound messages. Set
`allowed_senders` to comma-separated DingTalk platform sender IDs (`senderId`); set `allowed_groups` to comma-separated group
`conversationId` values. A single `*` explicitly accepts every DM the
app can receive, or accepts mentions in every group the bot is in,
respectively. Only use these settings if everyone in that visibility
scope, including everyone in an allowed group, is allowed to contact
the agent. In a new setup, one option is to use a restricted test app
and send a test message to see a conversation ID in the local ASP
observation, then replace `*` with that ID (for a group) or the sender
ID after the `dingtalk:` prefix (for private messages).

When running the space manually, supply the credentials through
`DINGTALK_CLIENT_ID` and `DINGTALK_CLIENT_SECRET`, and give the space a
non-secret policy file:

```json
{"allowed_senders": "sender-id", "allowed_groups": "conversation-id"}
```

```sh
python -m harness.space.serve dingtalk --config ./dingtalk.json
```

The space publishes `dingtalk.message` events. `dingtalk.reply` sends
text using that message's DingTalk session. This works only while the
session is live and the message is in the recent in-memory window.
If the session expires, send a fresh message to the bot. There is no
proactive send, message-history import, reply quoting, or media in this
version. The reply uses ASP's send effect and honors the host's reply
and approval policy. Delivery is not retried automatically if the
receipt is uncertain.

The [DingTalk Stream protocol](https://open-dingtalk.github.io/developerpedia/docs/learn/stream/protocol/)
documents the callback, heartbeat and disconnect behavior. Tickets and
session URLs stay in process memory and are not written to the event
record or account file.

## 本地验证

初始化钉钉企业应用和机器人，设置 Stream 模式并发布应用。在 The
Harness 中添加钉钉账号并填写凭据，按发送者或群会话 ID 开放访问。
默认两类消息均不接收；群内必须 @ 机器人。回复仅在对应消息的会话
有效期内可用。

With the repository and the package's dependencies installed, run:

```sh
python -m unittest discover -s packages/dingtalk/tests -v
python tools/check.py dingtalk
```
