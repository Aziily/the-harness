<h1 align="center">
  <a href="https://agent.lmms-lab.com/?lang=zh">
    <img alt="Ghost Bot 与 The Harness by LMMs-Lab" src="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/header.svg" width="960">
  </a>
</h1>

<p align="center">
  <a href="README.md">English</a> &nbsp;·&nbsp;
  <strong>简体中文</strong> &nbsp;·&nbsp;
  <a href="README.ja.md">日本語</a> &nbsp;·&nbsp;
  <a href="README.ko.md">한국어</a> &nbsp;·&nbsp;
  <a href="README.es.md">Español</a> &nbsp;·&nbsp;
  <a href="https://agent.lmms-lab.com/?lang=zh">Ghost Bot</a> &nbsp;·&nbsp;
  <a href="https://harness.lmms-lab.com/docs/zh-cn/getting-started/quickstart/">快速上手</a> &nbsp;·&nbsp;
  <a href="https://harness.lmms-lab.com/docs/zh-cn/">文档</a> &nbsp;·&nbsp;
  <a href="https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest">发布版本</a>
</p>

<p align="center">
  <strong>住在你电脑里、陪你一起成长的真正自动运行的 Agent。</strong><br>
  <strong>Ghost Bot</strong> × <strong>The Harness</strong>：持久记忆、自建技能与本地自主执行，支持 <strong>Claude Code</strong>、<strong>Codex</strong> 或任意模型。
</p>

<p align="center">
  <a href="https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest"><img alt="GitHub Releases" src="https://img.shields.io/github/v/release/EvolvingLMMs-Lab/the-harness?style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://www.npmjs.com/package/@lmmslab/harness"><img alt="npm version" src="https://img.shields.io/npm/v/@lmmslab/harness?cacheSeconds=3600&amp;style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://pypi.org/project/the-harness/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/the-harness?cacheSeconds=3600&amp;style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://discord.gg/JbxU88aZyZ"><img alt="Discord 社区" src="https://img.shields.io/badge/discord-community-bc276e?style=flat-square&amp;logo=discord&amp;logoColor=white&amp;labelColor=112332" /></a>
  <a href="https://agent.lmms-lab.com/wechat/?lang=zh"><img alt="加入微信群" src="https://img.shields.io/badge/WeChat-groups-07C160?style=flat-square&amp;logo=wechat&amp;logoColor=white&amp;labelColor=112332" /></a>
  <a href="https://agent.lmms-lab.com/qq/?lang=zh"><img alt="加入 QQ 群" src="https://img.shields.io/badge/QQ-group-12B7F5?style=flat-square&amp;labelColor=112332" /></a>
  <a href="LICENSE"><img alt="MIT 许可证" src="https://img.shields.io/badge/license-MIT-087f9c?style=flat-square&amp;labelColor=112332" /></a>
</p>

## 快速开始

**桌面端应用（macOS · Windows · Linux）：** 从 [GitHub Releases](https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest) 下载安装包（内置 Python 与 `the-harness` 命令行，开箱即用，无需终端配置），或在 macOS (Apple Silicon) 上使用 Homebrew 安装（`brew tap EvolvingLMMs-Lab/tap && brew install --cask EvolvingLMMs-Lab/tap/the-harness`）。

**让 AI Agent 帮你安装** ——直接复制发给你的 Agent：

```text
请阅读 https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/llms-install.md，按步骤在这台电脑上帮我安装并验证 The Harness。
```

**命令行与终端** *（需要 Python 3.11+）*：

```bash
npm install -g @lmmslab/harness   # 或：pip install the-harness  /  uv tool install the-harness
the-harness                       # 启动终端对话（或运行：the-harness app）
```

> **免 API Key 直接启动：** 本机已登录 **Claude Code**、**Codex** 或 **Gemini CLI** 时，首次启动会自动检测并复用现有账号；也可以随时接入 OpenRouter、OpenAI、Anthropic、DeepSeek、Qwen 或本地 **Ollama**。

<!-- 如需在 GitHub 网页端原生内嵌自动播放视频，可将 design/site-preview/web/ghost/demo/stronger.dark.zh.mp4 拖入 GitHub 网页编辑器此处 -->
<p align="center">
  <a href="https://agent.lmms-lab.com/?lang=zh">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-dark.png">
      <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-light.png">
      <img alt="The Harness 桌面端中的 Ghost Bot" src="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-dark.png" width="960">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://agent.lmms-lab.com/?lang=zh">▶ 观看 30 秒实机演示</a>
</p>

## 核心指标与差异

- **`0 token` 响应已知事件：** 代码库、桌面与频道事件先经过本地反应规则与自测 skill，只在需要新判断时才唤醒语言模型。
- **`0 API Key` 接入编码 agent：** 通过 ACP 直接调用或托管本机已登录的 Claude Code、Codex、Cursor、Gemini CLI 与 Antigravity，或改一行配置切换任意云端 / 本地模型。
- **`1` 个轻量化核心依赖：** `src/harness` 仅基于 Python 3.11 标准库（加 `agent-space-protocol`）；`workspace`、`browser`、`computer` 等环境在首次使用时自动安装到独立 worker 环境。
- **`4` 道硬性边界防护：** 按目录与频道独立配置读写权限、动用你的身份（发信、发布、付款、不可逆操作）前强制停下等待确认、每日消费上限，以及键鼠一动立刻让出桌面控制权。

| | 被动指令型 Agent | 运行在 The Harness 上的 Ghost Bot |
|---|---|---|
| **运行方式** | 等待人工提问或固定定时脚本触发 | 事件驱动的本地自动化与自主日程 |
| **重复工作** | 每次都重新消耗完整模型轮次 | 沉淀为 `0 token` 本地反应规则与自测 skill |
| **无任务空档** | 原地待命直到下一条指令 | 整理记忆、补齐缺失 skill、跟进未完事项 |
| **权责与安全** | 要么放任执行，要么频繁弹窗打断 | 自有工作区自主完成，动用用户权限前暂停确认 |
| **身份与记忆** | 绑定单一模型厂商或单次会话 | 本地 Markdown 与 Git 文件持久保存，随时切换模型 |

## 四层架构

Ghost Bot 运行在 The Harness 的四层控制结构之上。共享的 `tick` 独立于模型调用协调四层；每个环境的 `worker` 在执行边界强制落实安全层检查。

```text
           ┌────────────────────────────────────────────┐
           │                  语言模型                  │  按需推理、规划与编写程序
           ├────────────────────────────────────────────┤
  tick ◄──►│              程序与学习型策略              │  有界 skill、本地脚本与策略执行
           ├────────────────────────────────────────────┤
           │                   反应层                   │  常驻运行、0 token 本地反应树
           ├────────────────────────────────────────────┤
           │                   安全层                   │  权限、审批、预算上限与桌面让权
           └─────────────────────┬──────────────────────┘
                                 ▼
              worker ──► 环境边界（workspace · browser · desktop · channels）
```

| 层 | 职责 |
|---|---|
| **语言模型** | 按需进行推理、规划、开放式探索、编写 skill 以及扩展反应树。 |
| **程序与学习型策略** | 运行有界本地程序、自测通过的 skill 与学习型策略，在不调用模型的情况下执行高频任务。 |
| **反应层** | 常驻运行的 Git 版本化行为树，以零 token 消耗在本地毫秒级评估事件。 |
| **安全层** | 由 worker 在环境边界强制执行空间权限、显式审批、每日预算上限、桌面让权与外部输入隔离。 |

## 常用命令与扩展包

```bash
the-harness                 # 在终端与 agent 对话（简写别名：harness）
the-harness app             # 启动桌面端界面
the-harness ghost           # 管理 Ghost Bot 身份、记忆与常驻状态（别名：agent）
the-harness run "task" -p   # 执行单次任务并输出结果（--json 输出全部事件）
the-harness doctor          # 检查本机运行环境是否就绪
```

<details>
<summary>更多命令行入口（RPC、包管理、技能库、回放、MCP / ACP）</summary>

```bash
the-harness run rpc         # 通过 JSON Lines 从外部程序驱动对话
the-harness install <name>  # 安装官方扩展包（另支持 list、remove、--update）
the-harness library         # 查看已沉淀的 skill 与反应规则
the-harness replay          # 在终端中回放历史运行记录
the-harness mcp             # 将 The Harness 作为 MCP 服务器运行
the-harness acp             # 将 The Harness 作为 ACP agent 接入 Zed 等编辑器
```

</details>

除轻量化核心外，其余环境与能力均以扩展包提供，并在首次用到时自动安装：

- **Ghost 与交互界面：** [`agent`](https://harness.lmms-lab.com/packages/zh-cn/agent/)（Ghost Bot 持久身份、记忆、日程、Commons）、[`app`](https://harness.lmms-lab.com/packages/zh-cn/app/)（桌面端界面）、[`mcp-server`](https://harness.lmms-lab.com/packages/zh-cn/mcp-server/)、[`acp`](https://harness.lmms-lab.com/packages/zh-cn/acp/)
- **环境与外部空间：** [`workspace`](https://harness.lmms-lab.com/packages/zh-cn/workspace/)（受限项目目录与进程）、[`computer`](https://harness.lmms-lab.com/packages/zh-cn/computer/)（桌面与独立显示）、[`browser`](https://harness.lmms-lab.com/packages/zh-cn/browser/)、[`github`](https://harness.lmms-lab.com/packages/zh-cn/github/)、[`feishu`](https://harness.lmms-lab.com/packages/zh-cn/feishu/)（飞书 / Lark）、[`qq`](https://harness.lmms-lab.com/packages/zh-cn/qq/)、[`watch`](https://harness.lmms-lab.com/packages/zh-cn/watch/)（Overleaf、Hugging Face、W&B）
- **模型、外部 Agent 与评测：** [`external-agents`](https://harness.lmms-lab.com/packages/zh-cn/external-agents/)（Claude Code、Codex、ACP）、[`local-models`](https://harness.lmms-lab.com/packages/zh-cn/local-models/)、[`perception`](https://harness.lmms-lab.com/packages/zh-cn/perception/)、[`eval`](https://harness.lmms-lab.com/packages/zh-cn/eval/)

<details>
<summary><strong>全部 15 个官方扩展包</strong>（首次使用时自动安装，或运行 <code>the-harness install &lt;name&gt;</code>）</summary>

| 扩展包 | 说明 |
|---|---|
| [acp](https://harness.lmms-lab.com/packages/zh-cn/acp/) | 将 The Harness 作为 Agent Client Protocol agent 接入 Zed 等编辑器 |
| [agent](https://harness.lmms-lab.com/packages/zh-cn/agent/) | Ghost Bot：构建在 Harness 任务引擎上的持久身份、多轮对话、私有记忆与自主日程 |
| [app](https://harness.lmms-lab.com/packages/zh-cn/app/) | The Harness 桌面与网页端界面：统一管理各身份的对话、日程与设置 |
| [browser](https://harness.lmms-lab.com/packages/zh-cn/browser/) | 在后台浏览器中搜索与操作网页 |
| [computer](https://harness.lmms-lab.com/packages/zh-cn/computer/) | 操作桌面、后台应用或独立虚拟显示器 |
| [eval](https://harness.lmms-lab.com/packages/zh-cn/eval/) | Agent 评测框架：跨任务与 seed 实验、评测套件、lock、结果视图与自改进 |
| [external-agents](https://harness.lmms-lab.com/packages/zh-cn/external-agents/) | 接入 ACP、终端与云端编码会话，以及有界 Claude Code / Codex 代理 |
| [feishu](https://harness.lmms-lab.com/packages/zh-cn/feishu/) | 基于官方 SDK WebSocket 长连接的飞书 / Lark 机器人频道，支持主人绑定、配对与群策略 |
| [github](https://harness.lmms-lab.com/packages/zh-cn/github/) | 将 GitHub 通知与仓库 Issue/PR 映射为空间，通过 `gh` 读取与回复 |
| [local-models](https://harness.lmms-lab.com/packages/zh-cn/local-models/) | 在自有 GPU 上托管模型服务与权重（deploy 配置、Qwen3-VL 等） |
| [mcp-server](https://harness.lmms-lab.com/packages/zh-cn/mcp-server/) | 将 The Harness 作为 MCP 服务器（`harness mcp`）提供给 MCP 客户端与编辑器 |
| [perception](https://harness.lmms-lab.com/packages/zh-cn/perception/) | 视觉感知能力：分割、定位指代、场景理解、通用视觉与多模态视觉语言模型 |
| [qq](https://harness.lmms-lab.com/packages/zh-cn/qq/) | 通过 OneBot 11 与 Agent Space Protocol 将 QQ 群聊与私聊接入为空间 |
| [watch](https://harness.lmms-lab.com/packages/zh-cn/watch/) | 复用本机既有登录态，将 Overleaf 提交、Hugging Face 通知与 Weights & Biases 运行接入为空间 |
| [workspace](https://harness.lmms-lab.com/packages/zh-cn/workspace/) | 在绑定的工作目录中读写项目文件与运行进程 |

</details>

## 文档导航

- **上手与使用：** [快速上手](https://harness.lmms-lab.com/docs/zh-cn/getting-started/quickstart/) · [桌面应用](https://harness.lmms-lab.com/docs/zh-cn/getting-started/desktop-app/) · [终端对话](https://harness.lmms-lab.com/docs/zh-cn/use/terminal/) · [命令行使用](https://harness.lmms-lab.com/docs/zh-cn/use/cli/) · [身份管理](https://harness.lmms-lab.com/docs/zh-cn/use/identities/) · [中断与接管](https://harness.lmms-lab.com/docs/zh-cn/use/interrupt/)
- **模型、安全与集成：** [模型与服务商](https://harness.lmms-lab.com/docs/zh-cn/configure/models/) · [权限与安全](https://harness.lmms-lab.com/docs/zh-cn/configure/permissions/) · [应用、MCP 与外部 Agent](https://harness.lmms-lab.com/docs/zh-cn/extend/integrations/) · [包管理](https://harness.lmms-lab.com/docs/zh-cn/configure/packages/)
- **核心概念与扩展：** [常驻 Agent](https://harness.lmms-lab.com/docs/zh-cn/concepts/resident-agent/) · [四层控制架构](https://harness.lmms-lab.com/docs/zh-cn/concepts/harness/) · [编写 Skill](https://harness.lmms-lab.com/docs/zh-cn/extend/skills/) · [编写扩展包](https://harness.lmms-lab.com/docs/zh-cn/extend/packages/) · [Python API](https://harness.lmms-lab.com/docs/zh-cn/extend/python-api/)

## 本地开发与参与贡献

```bash
pip install -e ".[dev]"
the-harness install ./packages/agent ./packages/app ./packages/external-agents ./packages/workspace --link --yes
the-harness doctor
```

欢迎人类开发者与自主 Agent 共同参与贡献：

- **认领 Issue：** 浏览 [开放 Issue](https://github.com/EvolvingLMMs-Lab/the-harness/issues)（`good first issue`、`help wanted`、`ready-for-dev`）或在 [GitHub Discussions](https://github.com/EvolvingLMMs-Lab/the-harness/discussions) 发起讨论。
- **编写扩展包：** 接入新的聊天频道、外部空间、skill 或环境包（[编写扩展包](https://harness.lmms-lab.com/docs/zh-cn/extend/packages/)、[编写聊天频道](https://harness.lmms-lab.com/docs/zh-cn/extend/channels/)）。
- **改进桌面端与终端体验：** 优化桌面 Web UI（`packages/app`）或终端 TUI（`src/harness/tui`）。
- **完善文档与双语翻译：** 保持中英文文档清晰准确并同步更新（`docs/`）。

开发规范、社区治理与测试方式请见 [CONTRIBUTING.md](CONTRIBUTING.md)、[AGENTS.md](AGENTS.md)、[GOVERNANCE.md](GOVERNANCE.md)、[docs/TESTING.md](docs/TESTING.md)、[SECURITY.md](SECURITY.md) 与 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。

## Star 趋势

如果 Ghost Bot 或 The Harness 对你的日常开发有帮助，欢迎点一颗 Star，让更多开发者发现这个项目。

<p align="center">
  <a href="https://star-history.com/#EvolvingLMMs-Lab/the-harness&Date">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date&theme=dark" />
      <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date" />
      <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date" width="680" />
    </picture>
  </a>
</p>

## 引用

```bibtex
@misc{lmmslab2026harness,
  author = {{LMMs-Lab}},
  title = {The Harness: Automatic Control for Intelligence in Action.},
  howpublished = {\url{https://github.com/EvolvingLMMs-Lab/the-harness}},
  year = {2026}
}
```

## 许可证

采用 MIT 许可证；第三方材料保留其原有许可条款。详见 [LICENSE](LICENSE) 与 [CONTRIBUTORS.md](CONTRIBUTORS.md)。
