---
core: minor
app: patch
external-agents: patch
computer: patch
---

Consolidate user environment and `PATH` resolution into `harness.core.user_env` (exported via `harness.sdk`): hydrate `PATH` and an allowlist of toolchain/proxy/certificate variables from a bounded interactive login-shell probe at session-host startup (preserving native precedence ahead of `/usr/bin` with static fallback), and refresh `PATH` on executable lookup misses and built-in terminal launches so newly installed CLIs resolve without restarting the host.

<!-- zh -->

将用户环境与 `PATH` 解析统一收敛至 `harness.core.user_env`（通过 `harness.sdk` 导出）：在会话宿主启动时通过带超时与进程组清理的交互式登录 Shell 探测注入 `PATH` 及白名单工具链/代理/证书变量（保留 `/usr/bin` 之前的原生优先级并提供静态回退），并在可执行文件查找未命中及打开内置终端时按需刷新 `PATH`，无需重启宿主即可识别新安装的 CLI。
