---
feishu: patch
---
Handle broken stdout pipes cleanly in the Feishu WebSocket gateway worker so it exits non-zero instead of leaving unhandled disconnect or event errors, allowing the parent space to reconnect automatically.
<!-- zh -->
修复飞书 WebSocket 网关子进程在 stdout 管道失效（如 Windows `Errno 22` 或 `BrokenPipeError`）时抛出未捕获异常的问题，改为安全停止并以非 0 退出码退出，确保父进程能及时感知并按退避策略重连。
