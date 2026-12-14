---
core: patch
external-agents: patch
github: patch
---
Fix Antigravity ACP PascalCase `harness-host` MCP bridge tool recognition (`ServerName` / `ToolName` / `Arguments`, `"MCP Tool ..."` titles, and `call_mcp_tool` wrappers) so channel and shared-room turns can call whitelisted host tools such as `life__act` (`github.read`/`github.reply`) while keeping fail-closed anti-spoofing; persist `GitHubSpace` deduplication and reply watermarks across restarts and distinguish self-only updates from external comments/reviews on self-authored watched PRs.
<!-- zh -->
修复 Antigravity ACP 下 PascalCase 风格 `harness-host` MCP 桥接工具（`ServerName` / `ToolName` / `Arguments`、`"MCP Tool ..."` 标题及 `call_mcp_tool` 包装）的权限识别问题，使渠道与共享房间回合可正常调用 `life__act`（如 `github.read` / `github.reply`）等白名单宿主工具并保持严格防伪造隔离；同时为 `GitHubSpace` 持久化去重与回复水位以消除重启边界重放，并在关注仓库中区分本人 PR 自更新与他人的评论/评审活动。
