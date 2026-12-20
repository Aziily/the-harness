---
app: patch
agent: patch
---
Fix severe desktop UI and host lag during model streaming output (especially in long or math-heavy chats) by caching rendered Markdown and KaTeX for settled replies, coalescing SSE live deltas on both backend and frontend, patching live reply blocks in place, and caching unchanged chat metadata and context summaries.
<!-- zh -->
修复模型流式输出时（尤其是长对话或含大量数学公式的对话）桌面端与后台卡顿问题：为已落盘回复增加 Markdown 与 KaTeX 渲染缓存、在前后端对流式增量合批合帧、原地补丁更新流式回复 DOM 块，并缓存未变化的会话元数据与上下文摘要。
