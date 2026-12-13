---
github: minor
agent: minor
core: minor
---
Add watched-repository reply policies (`local`, `approve`, `auto`), optional dedicated bot token support (`HARNESS_GITHUB_TOKEN`), `author_type` bot metadata, PR review/inline-comment reading, and remote read-only repository inspection (`github.tree`, `github.file`, `github.search`) to the `github` channel, along with channel-agnostic L4 reply approval (`reply_approval` in `evaluate_policy`) and out-of-the-box read-only Behavior Tree skill execution on unmuted channels.
<!-- zh -->
为 `github` 渠道新增关注仓库回复策略（`local`、`approve`、`auto`）、可选独立机器人 Token（`HARNESS_GITHUB_TOKEN`）、`author_type` 机器人标识、PR 评审与行内评论读取，以及远端只读仓库检查能力（`github.tree`、`github.file`、`github.search`）；同时在核心安全层与 Agent 运行时补齐渠道无关的回复审批策略（`evaluate_policy` 的 `reply_approval`）及未静音渠道的只读行为树技能默认运行支持。
