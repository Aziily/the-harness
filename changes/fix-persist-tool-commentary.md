---
core: patch
agent: patch
---
Persist visible assistant text emitted alongside native `tool_calls` as chronological `commentary` records (after flushing any preceding reasoning step) so clearing live streaming state on tool execution no longer erases already-rendered text from the UI.
<!-- zh -->
将原生模型在 `tool_calls` 同轮中输出的可见伴随文字按时间线持久化为 `commentary` 记录（并先落盘前置思考步骤），避免工具执行清空实时流式状态时导致前端已渲染文字消失。
