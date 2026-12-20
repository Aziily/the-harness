---
core: minor
agent: patch
---
Export `ProcessTree` through `harness.sdk`, unify `SpacePlace` subprocess lifecycle management (Win32 Job Object / POSIX process-group cleanup, `stdin` EOF graceful shutdown, `stderr` handle closure, and `_enter()`/`close()` cancel-race fix), and handle `stdin` EOF wakeup plus broken-pipe (`Errno 22` / `EPIPE`) teardown cleanly in `harness.space.serve`.
<!-- zh -->
通过 `harness.sdk` 导出 `ProcessTree`，统一 `SpacePlace` 子进程生命周期管理（Windows Job Object / POSIX 进程组清理、`stdin` EOF 优雅退出、修复 `stderr` 句柄泄漏与 `_enter()`/`close()` 取消竞态），并在 `harness.space.serve` 中统一处理 `stdin` EOF 唤醒与管道断开（`Errno 22` / `EPIPE`）干净退出。
