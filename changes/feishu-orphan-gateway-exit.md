---
feishu: patch
---
Ensure idle Feishu WebSocket gateway workers exit promptly when their parent space process exits (via a stdin EOF sentinel pipe) and synchronously reap the worker on space shutdown, preventing orphaned workers from stealing messages under Feishu's multi-connection round-robin delivery.
<!-- zh -->
修复飞书 WebSocket 网关子进程在父进程退出后空闲滞留的问题：通过 `stdin` 管道 EOF 哨兵让空闲网关子进程在父进程退出后主动退出，并在空间进程退出时同步回收子进程，避免孤儿进程在飞书多连接轮询分发下抢收消息。
