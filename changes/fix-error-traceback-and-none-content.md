---
core: patch
agent: patch
app: patch
---
Persist bounded Python tracebacks on failed TaskRun turns and chat error records (included when copying an error) while keeping one-line error messages, and guard `content: None` and null streaming fields in compaction, message pruning, and SSE parsers.
<!-- zh -->
在 TaskRun 失败摘要、trace 与对话错误记录中持久化有界 Python 堆栈（复制错误时一并附上），同时保持简洁的单行错误提示，并在上下文压缩、消息裁剪与 SSE 流解析路径中安全处理 `content: None` 及空字段。
