---
external-agents: minor
core: patch
app: patch
---

- Prefer a newer locally installed `codex` CLI via `CODEX_PATH` when launching `codex-acp` so newly released Codex models appear without waiting on `codex-acp`'s bundled `@openai/codex` dependency (while keeping explicit `CODEX_PATH`, standalone installs, and newer bundled copies untouched).
- Add ACP Registry adapter updates across CLI (`the-harness agents update <id>`), API (`POST /api/app/acp` `action="update"`), Desktop Connectors UI, and TUI, exposing `installed_version` and `update_available`.
- Auto-invalidate cached ACP model catalogs and warm probe sessions when an adapter or local Codex binary changes, and add a `Refresh` button in the model catalog dialog.
<!-- zh -->
- 启动 `codex-acp` 时，优先通过 `CODEX_PATH` 使用本机安装的较新 `codex` CLI，新发布的 Codex 模型不必等 `codex-acp` 自带的 `@openai/codex` 依赖更新就能出现（显式设置的 `CODEX_PATH`、独立安装和更新的自带版本不受影响）。
- 命令行（`the-harness agents update <id>`）、API（`POST /api/app/acp`，`action="update"`）、桌面端连接器页面和终端都可以更新 ACP Registry 适配器，并提供 `installed_version` 和 `update_available`。
- 适配器或本机 Codex 程序变化时，缓存的 ACP 模型目录和预热的探测会话自动失效；模型目录对话框新增“刷新”按钮。
