---
agent: patch
---
Harden `Chats` SQLite WAL writes against transient Windows `database is locked` errors with 30s `busy_timeout`, `BEGIN IMMEDIATE` transactions with rollback and jittered retry, safe `Life.start()`/`Life.close()` cleanup, guarded `Learning._quietly()` fallback logging, and zero leaked `Chats` handles.
<!-- zh -->
加固 `Chats` SQLite WAL 写入以抵御 Windows 瞬时 `database is locked` 错误：将 `busy_timeout` 提升至 30 秒，使用 `BEGIN IMMEDIATE` 事务配合回滚与抖动重试，确保 `Life.start()`/`Life.close()` 安全清理，保护 `Learning._quietly()` 兜底记录，并消除未关闭的 `Chats` 句柄泄漏。
