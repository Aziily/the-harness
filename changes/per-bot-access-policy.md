---
core: minor
agent: minor
app: minor
external-agents: minor
---
Add per-bot capability access policies (`[access]` in identity settings, validated via `check_setting`) covering MCP servers, skills, and host capabilities (`web_search`, `browser`, `desktop`, `subagents`), enforced at the L4 boundary across conversations, sub-agents, all computer environment kinds (`desktop`, `computer`, `apps`, `display`, `physical`), ACP backends (`disallowedTools` + permission guards), and busy-chat transitions, with Desktop `Tools & Access` and Terminal TUI `/access` parity.
<!-- zh -->
新增单 Bot 能力访问权限策略（身份配置中的 `[access]`，经 `check_setting` 校验），支持按 Bot 控制 MCP 服务、技能与系统能力（联网搜索、后台浏览器、桌面控制、子代理），并在 L4 宿主边界对主对话、子代理、全部桌面环境类型（`desktop`、`computer`、`apps`、`display`、`physical`）、ACP 后端（`disallowedTools` 与权限拦截）以及繁忙会话切换强制生效，同时提供桌面端「工具与权限」页与终端 TUI `/access` 入口。
