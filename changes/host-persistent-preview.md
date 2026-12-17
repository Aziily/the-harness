---
app: minor
agent: minor
---
Host-owned persistent previews: serve static workspace or project web directories directly from an isolated loopback origin on the Ghost Bot host (with strict path/symlink containment, HTTP Range support, and no 512 KB artifact limit) and run host-managed local preview services (`life__open_preview` with `path` or `command`, `/api/app/previews`, and Overview stop controls) that survive model session idle restarts and clean up their process trees automatically when the host exits.
<!-- zh -->
新增宿主级持久预览支持：Ghost Bot 宿主可在独立回环源直接托管工作区或项目内的静态网页目录（严格路径与符号链接隔离、支持 HTTP Range 拖动、无 512 KB 单文件限制），并支持绑定宿主生命周期的受控本地预览服务（`life__open_preview` 支持 `path` 与 `command`、`/api/app/previews` 接口及概览面板状态/停止控制），模型会话空闲重启不掉线，应用退出时自动清理完整进程树。
