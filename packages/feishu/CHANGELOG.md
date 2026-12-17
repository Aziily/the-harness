# Changelog

## 0.2.1

- Handle broken stdout pipes cleanly in the Feishu WebSocket gateway worker so it exits non-zero instead of leaving unhandled disconnect or event errors, allowing the parent space to reconnect automatically.

## 0.2.0

- Add a Feishu / Lark bot channel using WebSocket event delivery, with owner binding, private-message pairing, group mention policies, threaded replies and in-memory tenant token refresh.
