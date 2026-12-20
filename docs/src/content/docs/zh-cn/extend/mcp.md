---
title: "接入 MCP 服务器和 Agent Skills"
description: "把 MCP 服务器的工具，以及写成 Agent Skills 的操作知识，交给 agent。"
---

有两种标准格式可以扩展 agent，而无需编写 skill：

- **MCP 服务器**（Model Context Protocol）给它工具：以文本形式获取网页、一个文件夹中的文件、GitHub、搜索引擎、你自己的服务。
- **Agent Skill** 是一个包含 `SKILL.md` 的文件夹，给它操作知识：任务需要时它读取的说明和文件。

## 从命令行连接

```bash
the-harness mcp add --transport http notes https://mcp.example.com/mcp
the-harness mcp add --header "Authorization: Bearer TOKEN" search https://search.example.com/mcp
the-harness mcp add --env API_KEY=... files -- npx -y @example/files-server /data
the-harness mcp list
the-harness mcp test files          # connects once and lists its tools
the-harness mcp get files
the-harness mcp disable files       # off without removing it; enable switches it on again
the-harness mcp remove files
the-harness mcp browse              # 目录；带上关键词时，也列出 MCP Registry 里匹配的
the-harness mcp install linear      # 从目录添加；需要登录的会打开你的浏览器
the-harness mcp install --value BRAVE_API_KEY=... brave-search
the-harness mcp import claude_desktop_config.json   # 导入别的工具保存的 JSON 里的服务器
the-harness mcp edit --env API_KEY=new files        # 修改一个；没给的保持不变
the-harness mcp tools --off delete_note notes       # 关掉工具；--on 重新打开
the-harness mcp login notes         # 在浏览器里重新登录；logout 忘掉登录
```

一个服务器就是一个名字加一个 URL（streamable HTTP），或者在 `--` 之后给出一条在这台电脑上启动的命令（stdio）。`--env` 和 `--header` 的值和你的凭据存在一起，任何地方都不会列出。你添加的服务器，agent 可以调用它的全部工具；`--tools a,b` 只授权这几个。`the-harness mcp test NAME` 会说明服务器为什么没有应答、该怎么办。

按地址连接、需要登录的服务器（OAuth，大多数托管服务器都是这样）在你的浏览器里登录：The Harness 向服务器的授权服务器注册自己，打开它的授权页，把 token 和你的凭据存在一起，过期前自动续期。授权服务器不允许客户端自行注册的服务器（比如 GitHub 的）改用请求头里的 token。

app 的 **自定义 → MCP 与连接器** 和终端的 `/mcp` 做同样的事，Python 也一样：

```python
from harness.sdk import connectors

connectors.mcp_add("notes", url="https://mcp.example.com/mcp")
print(connectors.mcp_test("notes")["tools"])
```

`the-harness mcp serve` 是反过来的方向：把 The Harness 自己作为 MCP 服务器给别的客户端用（[在编辑器里使用](/docs/zh-cn/extend/editors/)）。

说 Agent Client Protocol 的外部 agent 用同样的方式管理：`the-harness agents list`（`--registry`：连 ACP Registry 里的一起列出）、`the-harness agents add NAME`、`the-harness agents add NAME -- COMMAND ARGS`（你自己的命令）、`the-harness agents test NAME`（启动它并让它回答一个词）、`the-harness agents remove NAME`。

## 不安装 app 也能连接

安装 core 不预选外部 app、agent 或 MCP 服务器；任务需要的 Harness 包仍默认自动安装。`the-harness mcp add` 写下的就是
`~/.harness/config.toml` 里的一个连接，你也可以手写：

```toml
[[connectors]]
id = "my-tools"
transport = "stdio"
command = "/absolute/path/to/server"
args = []
allowed_tools = ["inspect", "act"]
resource = "shared-target"
timeout_seconds = 60
```

HTTP 使用 `transport = "http"` 和 `url`，替代 `command`、`args`。可选的 `env`、`headers`、
`fields`、`secrets` 与 app 自定义连接配置相同，密钥占位符只在 host 解析。
`allowed_tools` 授权确切工具名；`["*"]` 是显式授权整个服务器；`tools_off` 优先拒绝。
服务器注解不授予权限，`read_only_tools` 继续支持已审查的只读操作。

同一 host 中，共用 `resource` 的调用跨任务串行，独立资源可并行；未指定时以连接 id 为资源。
每个任务最多同时持有 16 个 MCP host 请求。这是 host 内协调，不是跨进程的应用锁。

`mcp_call()` 返回完整 MCP 结果，包括 `content`、`structuredContent`、`isError` 和元数据。
content 中的图像自动附加到下一次模型观察。检查原生错误和回执；派发后的传输错误表示结果未知，
不会自动重放。trace 保存原始结果和迟到回执。取消调用方阻止排队中的派发，不宣称撤销已派发的远端副作用。
任务结束时回收自身启动的 stdio 进程。

对于自定义连接，host 在派发前重新读取当前授权，共享资源排队结束后也会复核。
关闭或删除连接、禁用工具、移除授权对已运行任务同样生效。连接或凭据变更会拒绝旧
客户端继续调用，需要新任务；新增授权不会扩大旧任务的权限。撤权不撤销此前已授权
并派发的操作。

## 在 app 中添加 MCP 服务器

**自定义 → MCP 与连接器** 分两部分：

- **目录**：一键添加的服务器，比如 Linear、Notion、Atlassian、Figma、GitHub、Sentry、Playwright 和 Context7，按类别排列。点 **+** 添加：不需要登录的当场连上；需要登录的打开你的浏览器到它的授权页，你同意后就连上；需要密钥的（GitHub 的 token、Brave Search 的 API key）只问这一项，并附上获取的链接。在本机运行的服务器缺少它依赖的程序（Node.js、[uv](https://docs.astral.sh/uv/)）时会标出来。搜索时还会列出官方 [MCP Registry](https://registry.modelcontextprotocol.io) 里匹配的服务器，它们由其他人发布；要在这台电脑上运行的，你确认它运行的命令后才会添加。
- **已安装**：每个服务器显示它的状态（工具数、需要登录、连接失败、已关闭）、一个开关，以及测试、编辑、登录或退出登录、移除的菜单。它的每个工具都有开关：关掉的工具，agent 既看不到也调不了。

**添加** 也能手动添加：在这台电脑上启动它的命令（stdio）、它的 URL（HTTP），或别的工具保存的 JSON（Claude Desktop、Cursor 和 Claude Code 的 `mcpServers`，VS Code 的 `servers`）。**设置 → 连接与扩展** 里是同一份列表和目录，在设置里直接浏览。

密钥和 token 保存在 `~/.harness/config.toml` 的 `[keys]` 下。agent 的程序通过 The Harness 访问服务器，由 The Harness 附上密钥，程序本身永远看不到密钥。

### 邮件

目录里的 **Gmail** 在你的浏览器里用 Google 账号登录，你同意后就连上。**Email (IMAP)** 连接其他邮箱（QQ 邮箱、163、iCloud、Yahoo 等），需要填邮箱地址和它给邮件客户端用的专用密码：QQ 邮箱和 163 叫“授权码”，并且要先在邮箱设置里开启 IMAP。每个邮箱单独添加。

两者都是 The Harness 自带的服务器，走 IMAP。agent 可以搜索邮箱（在 Gmail 上可以用 Gmail 的搜索语法，比如 `from:`、`newer_than:7d`）、阅读邮件、列出文件夹，以及往草稿箱里写草稿。没有发送邮件的工具：草稿由你在自己的邮件应用里发送。阅读邮件不会把它标为已读。

Gmail 以为 The Harness 注册的 Google OAuth 客户端登录，客户端从环境变量或 `~/.harness/config.toml` 的 `[keys]` 里的 `HARNESS_GOOGLE_CLIENT_ID` 和 `HARNESS_GOOGLE_CLIENT_SECRET` 读取。注册步骤都在 [Google Cloud 控制台](https://console.cloud.google.com/) 里：启用 Gmail API；设置 Google Auth Platform，受众选 External，测试期间把要登录的账号加为测试用户（最多 100 个）；添加权限范围 `https://mail.google.com/`；创建类型为 **Desktop app** 的客户端。客户端处于测试状态时，Google 每 7 天会要求重新登录一次。

App 允许调用目录中 Fetch、Filesystem 和 Brave Search 连接器经过审查的只读工具。Brave Search 支持网页搜索和本地搜索。
自定义连接器和目录中的其他工具仍可列出，但列出的工具也可能在弹出审批提示前被拒绝。服务器提供的 `readOnlyHint` 等注解不能授予调用权限。 添加自定义连接器时，可信操作者可以通过 `read_only_tools` 指定已审查的工具名。

在 Linux 上，App 目录中的 Filesystem 连接器可以通过 `write_file` 创建新文件。宿主先绑定配置目录内的实际目标，显示完整路径并隐藏内容。批准后由宿主创建一次，已存在的文件、符号链接和变化的父目录会被拒绝。其他写入保持关闭。丢失回执时不会自动重发。

:::caution
服务器的工具以服务器拥有的权限运行。文件系统或 shell 服务器会把 agent 的程序原本接触不到的文件和进程交给它们，所以只接入那些你愿意让
agent 在任何任务中使用其工具的服务器。
:::

## 在一次运行中使用 MCP 服务器

实验通过 `mcp` skill 和一个以 HTTP 方式运行该服务器的服务，为它的 agent 提供 MCP 工具：

```toml
[overrides.agent.services]
mcp = ["mcp-units"]

[overrides.agent.skills]
enable = ["mcp"]
```

之后程序可以这样调用：

```python
tools = mcp_tools()
mcp_call("convert", value=3, from_unit="m", to_unit="cm")
```

服务器和其他服务一样是一个服务（[服务](/docs/zh-cn/configure/services/)）：一份种类为 `mcp` 的清单写明如何启动它以及它的端口，deploy
文件可以把它放到另一台电脑上。`mcp-example` 包里有一个小服务器及其清单，可以从它开始。只支持 stdio 的服务器也可以使用上面的显式 host 连接，程序本身不启动服务器。

要接入只读扩展，请在可信服务清单的 `client.read_only_tools` 列表中填写经过审查的 MCP 工具的确切名称。
内置的 `mcp-units` 清单以这种方式声明了 `convert`。该策略适用于部署实际运行或连接的服务器。服务清单可以包含以下配置。

```toml
[client]
url = "{url}/mcp"
read_only_tools = ["convert"]
```

列表中的工具即使没有服务器注解也可以调用。实验中的其他 MCP 工具会在审批前被拒绝，即使它们出现在 `mcp_tools()` 的结果中。

## Agent Skills

Agent Skill 是一个包含 `SKILL.md` 的文件夹，也就是 Claude 和 OpenAI 的 skill 所用的格式：

```markdown
---
name: expense-report
description: Fill in the company's expense report form from receipts.
---

Open the form at https://example.com/expenses ...
```

agent 在它的 prompt 中看到每个 skill 的名字和描述，并在任务需要时用 `read_skill(name)` 读取它的说明和文件。它不需要代码。

要在 app 中添加一个，选择 **Settings → Packages → Add**，然后给出一个文件夹、一个 `.zip`、一个 `.zip` 的 URL 或一个 git
URL；GitHub 文件夹的 URL 只取那一个文件夹，例如 `https://github.com/anthropics/skills/tree/main/skills/pdf`。在终端中：

```bash
the-harness install ./expense-report
```

包在它的 `agent-skills/<name>/SKILL.md` 文件夹中附带 Agent Skills（[编写包](/docs/zh-cn/extend/packages/)）。

### 全局技能来源

每个 agent 身份保留自己习得的技能，并共享安装在全局目录（`$HARNESS_DATA/skills` 与 `$HARNESS_DATA/skill-sources.json`）中的外部**技能来源**：这台电脑上的一个文件夹或一个 `SKILL.md`、一个仓库（`github:OWNER/REPO[#FOLDER]`、`git:URL`），或者一个压缩包、一个 `SKILL.md` 的地址。一个来源可以带一个技能，也可以带多个（里面每个带 `SKILL.md` 的文件夹）。

```bash
the-harness skills test github:anthropics/skills      # what it holds, without taking anything
the-harness skills add github:anthropics/skills#skills/pdf
the-harness skills sources                            # the global sources and the skills each brought
the-harness skills update                             # read them again; new skills are taken in
the-harness skills remove pdf                         # the source, and the skills it brought (--keep keeps them)
the-harness skills                                    # the identity's skills, with their evidence
```

从来源拿进来的东西是别人写的：每个技能以**提议**（proposed）的证据等级进入，作为已授权身份可以读的说明；它带的可执行程序会保留为 `program.proposed.py`，只有某个身份在这里自测通过（`the-harness agent adopt --test`）后，才会在该身份的 `<identity>/global-skill-approvals.json` 中记录对应 SHA-256 批准，不会为其他身份放行代码。每个身份能访问哪些全局技能由其独立的 `[access]` 策略控制（**设置 → 工具与权限** 或 `/access`）。旧版按身份存放的 `skill-sources.json` 与 `installed` 技能会在启动时自动迁移并保留 `.migrated.bak` 备份、同名冲突原地保留，且自动为原本未持有该技能的身份添加拒绝项，不扩大既有权限。共享库（`$HARNESS_HOME/libraries`，`the-harness install` 作为 library 装来的）和来源列在一起，只读。在 Python 里：`Agent.skill_sources()`、`skill_source_add(source)`、`skill_source_test(source)`、`skill_source_remove(id)`。
