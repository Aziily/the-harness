# Changelog

## 0.3.0

- Add emoji reaction ACK verbs (`feishu.react`, `feishu.unreact`, plus optional `ack_emoji` auto-ACK), Card JSON 2.0 sending (`feishu.send_card`, `feishu.reply_card`), and CardKit v1 streaming card updates (`feishu.stream_start`, `feishu.stream_update`, `feishu.stream_finish`) to the Feishu/Lark channel.
- Ensure idle Feishu WebSocket gateway workers exit promptly when their parent space process exits (via a stdin EOF sentinel pipe) and synchronously reap the worker on space shutdown, preventing orphaned workers from stealing messages under Feishu's multi-connection round-robin delivery.

## 0.2.1

- Handle broken stdout pipes cleanly in the Feishu WebSocket gateway worker so it exits non-zero instead of leaving unhandled disconnect or event errors, allowing the parent space to reconnect automatically.

## 0.2.0

- Add a Feishu / Lark bot channel using WebSocket event delivery, with owner binding, private-message pairing, group mention policies, threaded replies and in-memory tenant token refresh.
