"""The user's configuration: one file, config.toml in the data directory
(~/.harness/config.toml), with

    [model]        the model chosen (providers.py) and its advanced settings (SCHEMA)
    [keys]         the keys given to the harness (Credentials), readable by the user only
    [packages]     packages.auto_install and packages.registry, the installed packages
                   ([packages.installed.<name>], packages/state.py) and the trusted projects
    [general] ...  the settings the user changes in Settings (SCHEMA), and the sections
                   other modules keep (connectors, skills)

A project adds a harness.toml of its own (its [packages] and harness.lock). The files of
earlier versions (settings.json, model.json, credentials.env, packages.toml) are merged
into config.toml the first time it is read, and no longer read after that.

Each value has a default, a kind and its bounds (SCHEMA); update() takes a section's
changes, checks them and keeps the file. The settings reach a conversation when it
starts (App.config): its budget, its skills (sub-agents while limits.agent_depth allows
them), the model's advanced settings, the user's instructions; a package's settings reach a workspace's worker when it starts, and
its limits (workspaces, chromes, displays) the workspace pool at once; the physical-input
policy and what the model learns of the user's windows are read by the workers each time
they change (a package's sections: its settings.toml).
Settings are changed from the app's page and the terminal chat's /settings.
"""

from collections import namedtuple
from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import threading
import tomllib

from . import access as access_mod
from .config import dumps
from .core import atomic_read_bytes, atomic_write


# One setting: `applies` is now, next_conversation or app_start; a list of rules has the fields a
# rule names besides its level ({name: "text", "id", "float" or its choices}), the rule a page
# adds, and any additional fields keyed by level; `system` names what keeps a value that lives in
# the system rather than in config.toml ("module:function", read with no argument, changed with
# the value), such as agent.autostart, which is whether the login item exists. `scope` says
# whose a value is: global (one for this computer), or identity (an agent identity may have its
# own, kept in its folder, over the global one). What a person reads of it is in two languages:
# `title` and optional `hint` and input `placeholder` ({en, zh}), the full reference `about` (English)
# with `about_zh`, and for a choice `labels`
# ({value: {en, zh}}), what each value is called. `shown` false: a key that is read and kept but
# not for a person to see (it has no effect any more, or it only carries what an earlier version
# kept); `advanced`: tuning few people need, which a frontend may fold away.
Setting = namedtuple("Setting", "default kind bounds about applies fields example fields_when system scope title "
                                "about_zh labels shown advanced hint placeholder",
                     defaults=("next_conversation", None, None, None, None, "global", None, None, None, True, False, None, None))
# (default, kind, choices or (min, max), what it is[, applies]). Kinds: choice, bool, int,
# float, text, rules (a list of the section's rules, at most max of them, checked by the row's check).
_CORE_SCHEMA = {section: {key: Setting(*row) for key, row in rows.items()} for section, rows in {
    "general": {
        "language": ("system", "choice", ("system", "zh", "en", "ja"),
                     "the page's language (system: the browser's)", "now"),
        "theme": ("system", "choice", ("system", "light", "dark"), "light or dark (system: the computer's)", "now"),
        "thinking": ("collapsed", "choice", ("collapsed", "expanded", "hidden"),
                     "how model thinking is shown in chats: collapsed (single-line header, click or Ctrl+O to inspect), "
                     "expanded (streamed while thinking), or hidden", "now"),
        "background_activity": ("hidden", "choice", ("hidden", "collapsed"),
                                "how silent background wakes and checks appear in chats: hidden (dialogue only) "
                                "or collapsed (folded summary rows)", "now"),
        "open_browser": (True, "bool", None, "open the page in the browser when the app starts", "app_start"),
        "notifications": (True, "bool", None, "a notification when the agent asks or finishes, while the page "
                                              "is in the background", "now"),
    },
    "terminal": {
        "editor_mode": ("normal", "choice", ("normal", "vim"),
                        "how the terminal chat's input box is edited: normal (the readline keys) or vim (its "
                        "modes, motions and operators)", "now"),
    },
    "model": {
        "reasoning_effort": ("default", "choice", ("default", "none", "minimal", "low", "medium", "high", "xhigh", "max"),
                             "how much the model reasons before it answers (default: the model's own); a model "
                             "has some of these levels or none, and one it does not have counts as default"),
        "model_options": ({}, "map", (0, 32),
                          "default model options for the default model (e.g. context window, fast mode, thinking); "
                          "unsupported options are ignored", "now"),
        "max_output_tokens": (0, "int", (0, 200000), "tokens per reply (0: the harness's default)"),
        "checker": ("", "text", (0, 200), "a model of the same provider that checks the result (empty: the "
                                          "model itself)"),
        "vision": ("", "text", (0, 200), "a model of the same provider that reads images, asked to describe a "
                                         "view when the main model reads none (empty: such a model is told the "
                                         "view was not sent and works from text)"),
        "stream": (True, "bool", None, "stream replies over SSE so text arrives live and stalled connections "
                                       "fail within the read timeout (disable for endpoints that do not support SSE)"),
        "think_while_acting": ("default", "choice", ("default", "off", "on", "on_events", "periodic"),
                               "accepted for older configurations; it has no effect"),
        "think_interval": (0, "int", (0, 600), "accepted for older configurations"),
    },
    "session": {
        "environment": ("ask", "text", (0, 40),
                        "where a new conversation works when none is named: ask (ask every new conversation, the last "
                        "choice highlighted), last (the last choice again, without asking), or one kind (none, or one "
                        "the installed packages give)", "next_conversation"),
        "agents": ("off", "choice", ("off", "on"),
                   "sub-agents in new conversations: off (their calls and prompt are not loaded; you can switch "
                   "them on in a conversation, and the agent may ask you to), on (loaded from the start, as deep "
                   "as limits.agent_depth allows)"),
    },
    "search": {
        "provider": ("auto", "choice", ("auto", "exa", "tavily", "brave", "off"),
                     "web search for search(): auto (use TAVILY_API_KEY, BRAVE_API_KEY or EXA_API_KEY if set, "
                     "otherwise Exa's public MCP endpoint), exa, tavily, brave, or off (omit search())"),
    },
    "environments": {
        "attach": ("ask_once_session", "choice", ("never", "ask_each", "ask_once_session", "allow"),
                   "when an agent may take another environment into its conversation (a task that needs "
                   "something only another kind has), where no rule says otherwise: never, ask "
                   "each time, ask once per conversation and kind, allow. Each attachment and its reason is shown "
                   "and recorded whether or not it asked. When you skip confirmations (physical.level allow) it "
                   "does not ask; never still refuses", "now"),
        "rules": ([], "rules", (0, 10000),
                  "a level for one environment kind; it wins over "
                  "environments.attach", "now", {"kind": "text"}, {"level": "never", "kind": "KIND"}),
    },
    "approvals": {
        "mode": ("auto", "choice", ("plan", "ask", "auto", "full"),
                 "default execution permission mode for new conversations: plan (read-only planning), "
                 "ask (approve every edit/command), auto (workspace actions run automatically; high-risk steps ask), "
                 "full (full access without prompts on owner turns; hard desktop yield, login, and non-owner guards still apply)", "now"),
        "ask": ("sensitive", "choice", ("sensitive", "programs"),
                "what waits for your approval: sensitive (steps the environment recognizes as touching credentials, "
                "a payment, sending, deleting or what cannot be undone; they always wait; Permissions lists which "
                "environments check) or programs (every program as well)"),
        "programs": ("allow", "choice", ("never", "ask_each", "ask_once_session", "allow"),
                     "what a program of the agent may do on this computer beyond its own folder (run a command, "
                     "reach the network, write a file elsewhere), where no rule says otherwise: never, ask each "
                     "time, ask once per conversation and kind (a command's program, a host, a folder), allow. "
                     "Reading is not asked about; a file of credentials and deleting always are. When you skip "
                     "confirmations (physical.level allow) it does not ask; never still refuses", "now"),
        "rules": ([], "rules", (0, 10000),
                  "a level for one kind of step: action is command, network or write, match a glob on the "
                  "command's program, the host or the folder; it wins over approvals.programs", "now",
                  {"action": "text", "match": "text"}, {"level": "allow", "action": "network", "match": "*.github.com"}),
        "timeout_minutes": (0, "int", (0, 10080),
                            "minutes before an unanswered approval request is cancelled (0: wait indefinitely)", "now"),
    },
    "instructions": {
        "load": ("all", "choice", ("all", "user", "off"),
                 "the instruction files a new conversation reads (instructions.py): all (yours, "
                 "~/.harness/AGENTS.md, and the project's AGENTS.md from its root down to the folder), user (yours "
                 "only), off (none)"),
        "files": ("AGENTS.override.md, AGENTS.md, CLAUDE.md", "text", (0, 300),
                  "the file names tried in each directory, in order; the first with text is read (a directory's "
                  "CLAUDE.local.md is read after it)"),
        "root_markers": (".git", "text", (0, 300),
                         "what marks a project's root: the nearest folder above holding one of these (comma-separated; "
                         "empty: only the conversation's folder is read)"),
        "max_bytes": (65536, "int", (0, 4194304),
                      "bytes of instructions read at a conversation's start (yours and the project's each); "
                      "what is over it is cut and the model is told how to read the rest (0: yours and the "
                      "project's are not read)"),
        "exclude": ("", "text", (0, 2000), "files never read, as path patterns (comma-separated, e.g. "
                                           "*/vendor/*/AGENTS.md)"),
    },
    "limits": {
        "max_steps": (0, "int", (0, 10000), "model calls a task may take (0: unlimited)"),
        "max_minutes": (0, "int", (0, 10080), "minutes a conversation may run (0: unlimited)"),
        "agent_depth": (2, "int", (0, 16), "how deep agents start sub-agents (their budgets come out of the "
                                           "conversation's): 0 none, 1 top-level only, 2+ nested"),
    },
    "learning": {
        "mode": ("on", "choice", ("on", "review_first", "frozen", "off", "replay_always"),
                 "how an agent identity learns (each identity may set its own): on (new learning takes effect "
                 "at once and can be undone), review_first (it waits for your review), frozen (use what it "
                 "learned without learning), off (nothing learned, and nothing learned loaded); replay_always "
                 "(an advanced option: also recheck eligible entries at the start of ordinary conversations)"),
        "active_minutes": (30, "int", (1, 240), "minutes of live time a \"learn this environment\" conversation "
                                                "takes (the app's Learn, /learn, the-harness run --learn)"),
        "admission": ("fixture", "choice", ("off", "fixture", "own_test"),
                      "how a skill or reactive rule the agent wrote itself is admitted to a library that learns: "
                      "fixture (only a fixture this computer provides for that entry verifies it; without one "
                      "the proposal waits), own_test (where the environment reports that it is not physical, "
                      "the host also runs the entry's own test between programs; a pass admits it as "
                      "provisional, marked as admitted by its own test, and it goes back to waiting when it "
                      "keeps failing in use; every other environment stays at fixture), off (no learned code "
                      "is admitted or loaded). $HARNESS_LEARNING_ADMISSION wins over it"),
        "review_model": ("", "text", (0, 200),
                         "the model an agent identity's background review and dreaming use: an entry of the model "
                         "list (its ID, or provider/model); empty: the identity's own model", "now"),
    },
    "packages": {
        "auto_install": ("official", "choice", ("official", "ask", "off"),
                         "when a task needs an embodiment, bench, skill or service no installed package provides: "
                         "official (install the registry's package that provides it), ask (ask first), off (stop "
                         "and say which package to install)", "now"),
        "registry": ("", "text", (0, 300), "where packages come from: an https address or a folder of a registry "
                                           "(empty: harness.lmms-lab.com; $HARNESS_REGISTRY wins over it)", "now"),
    },
    "data": {
        "keep_days": (0, "int", (0, 3650), "conversations older than this are deleted when the app starts (0: "
                                           "kept)", "app_start"),
    },
    "access": {
        "mode": ("all", "choice", access_mod.MODES,
                 "per identity: default access to newly added global MCP servers and skills: all (inherit global) "
                 "or selected (allowlist only)", "now"),
        "mcp": ({"allow": [], "deny": []}, "map", (0, 200),
                "per identity: allow/deny lists for global MCP servers", "now"),
        "skills": ({"allow": [], "deny": []}, "map", (0, 200),
                   "per identity: allow/deny lists for global skills", "now"),
        "capabilities": ({"web_search": True, "browser": True, "desktop": True, "subagents": True}, "map", (0, 16),
                         "per identity: host capability switches (web_search, browser, desktop, subagents)", "now"),
    },
}.items()}

# The core settings an agent identity may have its own value of (the others are one for this computer).
_IDENTITY = (
    ("learning", "mode"), ("learning", "admission"), ("learning", "review_model"),
    ("access", "mode"), ("access", "mcp"), ("access", "skills"), ("access", "capabilities"),
)


def _t(en, zh):
    return {"en": en, "zh": zh}


def _labels(*rows):
    return {value: _t(en, zh) for value, en, zh in rows}


_LEVELS = _labels(("never", "Never", "从不"), ("ask_each", "Ask every time", "每次询问"),
                  ("ask_once_session", "Ask once per conversation", "每个对话问一次"), ("allow", "Auto", "自动"))
# Title, Chinese reference (English is in the schema), choice labels, then optional
# input placeholder or short hint when the title alone leaves the effect unclear.
_WORDS = {
    "general.language": (_t("Language", "语言"), "界面的语言（system：跟随浏览器）。",
                         _labels(("system", "Same as the system", "跟随系统"), ("zh", "中文", "中文"),
                                 ("en", "English", "English"), ("ja", "日本語", "日本語"))),
    "general.theme": (_t("Appearance", "外观"), "界面的亮暗（system：跟随电脑）。",
                      _labels(("system", "Same as the system", "跟随系统"), ("light", "Light", "亮色"), ("dark", "Dark", "暗色"))),
    "general.thinking": (_t("Thinking display", "思考过程"), "对话中思考过程的显示方式：默认折叠（单行状态，点击或 Ctrl+O 查看）、展开（思考时实时展开）或隐藏。",
                         _labels(("collapsed", "Collapsed", "默认折叠"), ("expanded", "Expanded", "展开"),
                                 ("hidden", "Hidden", "隐藏"))),
    "general.background_activity": (_t("Background checks", "后台观察"),
                                    "对话中后台唤醒与静默观察的显示方式：隐藏（仅显示对话）或折叠（单行摘要）。",
                                    _labels(("hidden", "Hidden", "隐藏"), ("collapsed", "Collapsed", "折叠"))),
    "general.open_browser": (_t("Open the page at start", "启动时打开页面"), "app 启动时在浏览器里打开页面。", None),
    "general.notifications": (_t("System notifications", "系统通知"),
                              "只在要你决定或知道的事上发系统通知：等你批准、额度用完、失败或结果不确定、渠道登录过期。", None),
    "terminal.editor_mode": (_t("Editor mode", "编辑模式"), "终端聊天的输入框怎么编辑：普通（readline 的按键），或 vim（它的模式、移动和操作）。",
                             _labels(("normal", "Normal", "普通"), ("vim", "Vim", "Vim"))),
    "model.reasoning_effort": (_t("Reasoning effort", "思考强度"), "模型每次回答前想得多深：越深越慢、越贵。档位是模型自己有的那几档，"
                               "模型没有的档位按它自己的默认算（default：模型自己的默认）。",
                               _labels(("default", "The model's default", "模型默认"), ("none", "None", "不思考"),
                                       ("minimal", "Minimal", "最少"), ("low", "Low", "低"), ("medium", "Medium", "中"),
                                       ("high", "High", "高"), ("xhigh", "Extra high", "很高"), ("max", "Max", "最高"))),
    "model.model_options": (_t("Model options", "模型选项"),
                            "全局默认模型的额外选项（如上下文窗口、快速模式、深度思考）；当前模型不支持的选项会被自动忽略。", None),
    "model.max_output_tokens": (_t("Tokens per reply", "每次回复的 token 上限"), "每次回复最多多少 token（0：用默认值）。", None,
                                _t("0 uses the default", "0 表示使用默认值")),
    "model.checker": (_t("Checking model", "校验模型"), "同一提供商里用来检查结果的模型（空：用主模型自己）。", None),
    "model.vision": (_t("Vision model", "视觉模型"), "主模型不能看图时，由同一提供商的这个模型描述画面（空：告诉主模型没有画面）。", None),
    "model.stream": (_t("Stream replies", "流式输出"), "通过 SSE 实时流式接收回复，防止模型长思考时连接静默超时（不支持 SSE 的接口可关闭）。", None),
    "model.think_while_acting": (_t("Think while acting (no longer used)", "边做边想（已不使用）"), "为旧配置保留，没有作用。",
                                 _labels(("default", "Default", "默认"), ("off", "Off", "关"), ("on", "On", "开"),
                                         ("on_events", "On events", "有事件时"), ("periodic", "Periodic", "定时"))),
    "model.think_interval": (_t("Think interval (no longer used)", "思考间隔（已不使用）"), "为旧配置保留，没有作用。", None),
    "session.environment": (_t("Default environment", "新对话默认环境"),
                            "新对话没有指定环境时：ask（每次都问，上次的选择高亮）、last（沿用上次的，不问），或一种环境（none，或已安装的扩展包提供的一种）。", None),
    "session.agents": (_t("Sub-agents", "子 agent"), "新对话里的子 agent：off（不加载，对话里可以再打开）、on（一开始就加载）。",
                       _labels(("off", "Off until switched on", "默认关，需要时打开"), ("on", "On from the start", "一开始就打开"))),
    "search.provider": (_t("Web search", "联网搜索"),
                        "search() 的搜索引擎：auto（优先用已配的 TAVILY/BRAVE/EXA key，否则默认 Exa 免费端点）、exa、tavily、brave 或 off（关闭且不向模型暴露）。",
                        _labels(("auto", "Automatic", "自动"), ("exa", "Exa", "Exa"),
                                ("tavily", "Tavily", "Tavily"), ("brave", "Brave", "Brave"),
                                ("off", "Off", "关闭"))),
    "environments.attach": (_t("Attach additional environments", "允许接入其他环境"),
                            "agent 可不可以把另一种环境接进当前对话（任务需要别的环境才有的东西时）。", _LEVELS),
    "environments.rules": (_t("Rules for single environments", "单个环境的规则"), "给某一种环境单独定的档位，优先于上面的默认。", None),
    "approvals.mode": (_t("Execution mode", "默认权限模式"),
                       "新对话的默认权限：plan（只读计划）、ask（操作前询问）、auto（自动执行工作区操作，高风险项询问）、full（完整权限，除硬安全底线外直接放行）。",
                       _labels(("plan", "Plan", "计划"), ("ask", "Ask", "询问"),
                               ("auto", "Auto", "自动"), ("full", "Full Access", "完整权限"))),
    "approvals.ask": (_t("Actions requiring approval", "需要批准的操作"),
                      "sensitive：环境认出的敏感步骤（凭据、付款、发送、删除、不可撤回）；programs：再加上每一个程序。",
                      _labels(("sensitive", "Sensitive steps", "敏感步骤"), ("programs", "Every program too", "每个程序也要"))),
    "approvals.programs": (_t("What a program may do outside its folder", "程序在自己文件夹之外能做什么"),
                           "运行命令、联网、写别处的文件。读取不问；凭据文件和删除始终要问。", _LEVELS, None,
                           _t("Commands, network access and file writes", "运行命令、联网和写入文件")),
    "approvals.rules": (_t("Rules for single steps", "单种步骤的规则"),
                        "给一种步骤单独定的档位（command、network、write，加上匹配的程序、主机或文件夹），优先于上面的默认。", None),
    "approvals.timeout_minutes": (_t("Approval timeout (minutes)", "审批超时时间（分钟）"), "无人回答时自动取消的等待分钟数（0：一直等待）。", None,
                                  _t("0 means no timeout", "0 表示一直等待")),
    "instructions.load": (_t("Instruction files scope", "指令文件加载范围"), "新对话开始时读的指令文件：all（你的和项目的）、user（只读你的）、off（都不读）。",
                          _labels(("all", "Yours and the project's", "你的和项目的"), ("user", "Yours only", "只读你的"), ("off", "None", "都不读"))),
    "instructions.files": (_t("Instruction file names", "指令文件名"), "每个目录里按顺序尝试的文件名，用第一个有内容的。", None,
                           _t("Comma-separated names", "按优先级排列，用逗号分隔")),
    "instructions.root_markers": (_t("Project root markers", "项目根目录的标志"), "往上找到带这些名字之一的文件夹，就是项目的根（逗号分隔）。", None,
                                  _t("Comma-separated names", "用逗号分隔多个名称")),
    "instructions.max_bytes": (_t("Bytes of instructions read", "读入指令的字节上限"), "对话开始时读入的指令上限（你的和项目的各算）；超过的截掉，并告诉模型怎么读其余的。", None),
    "instructions.exclude": (_t("Excluded instruction files", "排除的指令文件"), "永远不读的文件，写成路径模式（逗号分隔）。", None,
                             _t("Comma-separated patterns", "用逗号分隔多个路径模式")),
    "limits.max_steps": (_t("Max model calls per task", "单任务模型调用上限"), "0 表示不限。", None,
                         _t("0 means no limit", "0 表示不限")),
    "limits.max_minutes": (_t("Max conversation minutes", "单对话时长上限（分钟）"), "0 表示不限。", None,
                           _t("0 means no limit", "0 表示不限")),
    "limits.agent_depth": (_t("Depth of sub-agents", "子 agent 的层数"), "agent 可以往下开几层子 agent：0 不开，1 只有对话的 agent 能开，2 它开的也能再开。", None,
                           _t("0 disables sub-agents", "0 表示禁用子 agent")),
    "learning.mode": (_t("Learning", "学习"), "怎么学：on（马上生效，可以撤销）、review_first（先等你看过）、frozen（只用不学）、off（不学也不加载学到的）。",
                      _labels(("on", "On: takes effect at once", "打开：学了就生效"), ("review_first", "Review first", "先审再用"),
                              ("frozen", "Use, do not learn", "只用不学"), ("off", "Off", "关掉"),
                              ("replay_always", "On, rechecking at every start (advanced)", "打开，并且每次开始都重查（高级）"))),
    "learning.active_minutes": (_t("Minutes of a learning session", "一次练习的分钟数"), "“学这个环境”的对话占用多少分钟。", None),
    "learning.admission": (_t("Self-authored skill admission", "自生成技能准入策略"),
                           "fixture：只有这台电脑提供的夹具验证过才准入；own_test：在非物理的环境里，自测通过就先准入；off：不准入也不加载。",
                           _labels(("off", "Nothing is admitted", "都不准入"), ("fixture", "Verified by a fixture here", "由这里的夹具验证"),
                                   ("own_test", "By its own test where nothing is physical", "非物理环境里自测通过"))),
    "learning.review_model": (_t("Model for review and dreaming", "回看和 dreaming 用的模型"), "后台回看和 dreaming 用的模型（模型列表里的一项；空：用这个身份的模型）。", None),
    "packages.auto_install": (_t("Missing package handling", "缺少扩展包时的处理方式"),
                              "official：自动装 registry 里提供它的包；ask：先问你；off：停下并说该装哪个。",
                              _labels(("official", "Install the official package", "装官方的包"), ("ask", "Ask first", "先问我"),
                                      ("off", "Stop and say which", "停下并说该装哪个"))),
    "packages.registry": (_t("Package registry", "扩展包来源"), "扩展包从哪里来：一个 https 地址或一个文件夹（空：官方 registry）。", None),
    "data.keep_days": (_t("Days conversations are kept", "对话保留天数"), "比这更早的对话在 app 启动时删除（0：一直保留）。", None,
                       _t("0 means no expiry", "0 表示永久保留")),
    "access.mode": (_t("New global tools & skills", "新增全局工具与技能"),
                    "每个身份对新增全局 MCP 服务与技能的默认策略：all（默认继承全局）或 selected（仅允许显式勾选）。",
                    {k: dict(v) for k, v in access_mod.MODE_LABELS.items()}),
    "access.mcp": (_t("MCP server access", "MCP 服务权限"), "每个身份对全局 MCP 服务的允许/拒绝列表。", None),
    "access.skills": (_t("Skill access", "技能权限"), "每个身份对全局技能的允许/拒绝列表。", None),
    "access.capabilities": (_t("System capabilities", "系统能力"), "每个身份对联网搜索、后台浏览器、桌面控制与子代理的权限开关。", None),
}


# Core settings that are read and kept but no longer do anything (or rendered via structured matrices): not shown as raw rows.
_NOT_SHOWN = ("model.think_while_acting", "model.think_interval",
              "access.mcp", "access.skills", "access.capabilities")
# Core settings few people need: a frontend may fold them away.
_ADVANCED = ("model.max_output_tokens", "model.checker", "model.vision", "model.stream", "instructions.files",
             "instructions.root_markers", "instructions.max_bytes", "instructions.exclude", "packages.registry",
             "learning.admission", "learning.active_minutes")


def _worded(section, key, spec, title=None, about_zh=None, labels=None, placeholder=None, hint=None):
    name = f"{section}.{key}"
    return spec._replace(title=title, about_zh=about_zh, labels=labels, placeholder=placeholder, hint=hint,
                         shown=name not in _NOT_SHOWN,
                         advanced=name in _ADVANCED, scope="identity" if (section, key) in _IDENTITY else "global")


_CORE_SCHEMA = {section: {key: _worded(section, key, spec, *_WORDS.get(f"{section}.{key}", ()))
                          for key, spec in keys.items()}
                for section, keys in _CORE_SCHEMA.items()}


class _Schema(Mapping):
    """The core's sections and those packages add in their settings.toml, one table per
    setting with its default, kind, bounds (choices for a choice) and what it is:

        [kit.speed]
        default = 1.0
        kind = "float"
        bounds = [0.1, 10.0]
        about = "how fast the kit moves"

    with applies, fields, example, fields_when and system as in Setting (a section's applies: its
    rows' default). `scope = "identity"` says that an agent identity may have its own value.
    What a person reads: title = { en = "...", zh = "..." }, an optional one-line
    hint = { en = "...", zh = "..." }, an optional placeholder in the same form for input
    formats, the full reference about and about_zh, and for a
    choice labels = { fast = { en = "Fast", zh = "快" }, ... }. shown = false keeps a key out
    of every frontend; advanced = true marks tuning few people need.
    A package's settings.toml may also declare:
    - section-level `title = { en = "...", zh = "..." }`: heading for the package's group;
    - `page = "<page_id>"` (section or row): canonical CATALOG_PAGES id (or alias) whose scope
      must match the setting's `scope` ("global" vs "identity");
    - `surfaces = ["app"]` or `["tui"]` (section or row): subset of SURFACES ("app", "tui")
      where the setting is shown;
    - `options = "module:function"` on a `choice` row: callable returning dynamic choices
      (`[{"value", "en", "zh"}, ...]` or `["val", ...]`), falling back to static `labels`
      and retaining `default`.
    A row may name what checks its value (check = "module:function", returning the value as
    kept or raising ValueError): a list of rules, a text of a form of its own. A package's
    section of a name the core has is left out."""

    def __init__(self, core):
        self._core = core
        self._cache = (None, core)
        self._root_key = None
        self._checks = {}
        self._pages = {}
        self._surfaces = {}
        self._section_titles = {}

    @staticmethod
    def _row(row: dict, applies: str) -> Setting:
        bounds = row.get("choices", row.get("bounds"))
        return Setting(row.get("default"), row.get("kind", "text"), tuple(bounds) if bounds is not None else None,
                       row.get("about", ""), row.get("applies", applies), row.get("fields"), row.get("example"),
                       row.get("fields_when"), row.get("system"),
                       "identity" if row.get("scope") == "identity" else "global",
                       row.get("title") if isinstance(row.get("title"), dict) else None,
                       row.get("about_zh"), row.get("labels") if isinstance(row.get("labels"), dict) else None,
                       row.get("shown", True) is not False, row.get("advanced") is True,
                       row.get("hint") if isinstance(row.get("hint"), dict) else None,
                       row.get("placeholder") if isinstance(row.get("placeholder"), dict) else None)

    @staticmethod
    def _resolve_options(reference: str, spec: Setting) -> Setting:
        import importlib

        mod_name, sep, attr_name = reference.partition(":")
        if not sep or not mod_name or not attr_name:
            return spec
        try:
            fn = getattr(importlib.import_module(mod_name), attr_name)
            items = fn() if callable(fn) else fn
        except Exception:
            return spec
        if not isinstance(items, (list, tuple)) or not items:
            return spec
        static_labels = spec.labels if isinstance(spec.labels, dict) else {}
        bounds = []
        labels = {}
        for item in items:
            if isinstance(item, dict):
                val = str(item.get("value") or "").strip()
                if not val or val in labels:
                    continue
                fallback = static_labels.get(val) if isinstance(static_labels.get(val), dict) else {}
                en = str(item.get("en") or fallback.get("en") or item.get("zh") or fallback.get("zh") or val)
                zh = str(item.get("zh") or fallback.get("zh") or item.get("en") or fallback.get("en") or val)
                bounds.append(val)
                labels[val] = {"en": en, "zh": zh}
            elif isinstance(item, str) and item.strip() and item.strip() not in labels:
                val = item.strip()
                fallback = static_labels.get(val) if isinstance(static_labels.get(val), dict) else {}
                en = str(fallback.get("en") or fallback.get("zh") or val)
                zh = str(fallback.get("zh") or fallback.get("en") or val)
                bounds.append(val)
                labels[val] = {"en": en, "zh": zh}
        if not bounds:
            return spec
        if isinstance(spec.default, str) and spec.default not in labels:
            def_val = spec.default
            fallback = static_labels.get(def_val) if isinstance(static_labels.get(def_val), dict) else {}
            en = str(fallback.get("en") or fallback.get("zh") or def_val)
            zh = str(fallback.get("zh") or fallback.get("en") or def_val)
            bounds.insert(0, def_val)
            labels = {def_val: {"en": en, "zh": zh}, **labels}
        return spec._replace(bounds=tuple(bounds), labels=labels)

    def _sections(self) -> dict:
        import sys
        from . import paths
        from .extensions import _unfit

        cache_key = paths.packages_cache_key()
        if self._root_key is not None and cache_key == self._root_key:
            return self._cache[1]
        files = tuple(paths.find("settings.toml"))
        stamp = (cache_key, files)
        if stamp != self._cache[0]:
            sections = dict(self._core)
            checks = {}
            pages = {}
            surfaces = {}
            section_titles = {}
            active_by_root = {pkg.path.resolve(): pkg for pkg in paths.packages()}
            for path in files:
                pkg_root = path.parent.resolve()
                pkg = active_by_root.get(pkg_root)
                if pkg is not None and _unfit(pkg):
                    continue
                if (pkg_root / "package.toml").is_file() and str(pkg_root) not in sys.path:
                    sys.path.append(str(pkg_root))
                with path.open("rb") as handle:
                    for section, keys in tomllib.load(handle).items():
                        if section in self._core or not isinstance(keys, dict):
                            continue
                        section_page = keys.get("page")
                        section_surfaces = keys.get("surfaces")
                        raw_title = keys.get("title")
                        if isinstance(raw_title, dict) and "default" not in raw_title and "kind" not in raw_title:
                            en = str(raw_title.get("en") or raw_title.get("zh") or section)
                            zh = str(raw_title.get("zh") or raw_title.get("en") or section)
                            section_titles[section] = {"en": en, "zh": zh}
                        sec_rows = {}
                        for key, row in keys.items():
                            if not isinstance(row, dict):
                                continue
                            if key == "title" and "default" not in row and "kind" not in row:
                                continue
                            spec = self._row(row, keys.get("applies", "next_conversation"))
                            if spec.kind == "choice" and isinstance(row.get("options"), str):
                                spec = self._resolve_options(row["options"], spec)
                            raw_page = row.get("page", section_page)
                            if raw_page is not None:
                                resolved_page = resolve_page(str(raw_page))
                                if resolved_page is None:
                                    raise ValueError(f"{path}: {section}.{key} names unknown settings page {raw_page!r}")
                                expected_scope = _PAGE_BY_ID[resolved_page]["scope"]
                                if expected_scope != spec.scope:
                                    raise ValueError(
                                        f"{path}: {section}.{key} has scope={spec.scope!r} but page={resolved_page!r} "
                                        f"is {expected_scope!r}"
                                    )
                                pages[(section, key)] = resolved_page
                            raw_surfaces = row.get("surfaces", section_surfaces)
                            if raw_surfaces is not None:
                                if not isinstance(raw_surfaces, (list, tuple)) or not raw_surfaces:
                                    raise ValueError(
                                        f"{path}: {section}.{key} surfaces must be a non-empty list of {SURFACES}"
                                    )
                                cleaned = tuple(
                                    dict.fromkeys(str(s).strip().lower() for s in raw_surfaces if str(s).strip())
                                )
                                invalid = [s for s in cleaned if s not in SURFACES]
                                if not cleaned or invalid:
                                    raise ValueError(
                                        f"{path}: {section}.{key} has unknown surfaces {invalid}; expected {SURFACES}"
                                    )
                                surfaces[(section, key)] = cleaned
                            sec_rows[key] = spec
                            if row.get("check"):
                                checks[(section, key)] = row["check"]
                        sections[section] = sec_rows
            self._cache = (stamp, sections)
            self._checks = checks
            self._pages = pages
            self._surfaces = surfaces
            self._section_titles = section_titles
        self._root_key = cache_key if paths.packages_ready() else None
        return self._cache[1]

    def page(self, section: str, key: str) -> str | None:
        """Optional settings page id declared by a package's settings.toml."""
        self._sections()
        return self._pages.get((section, key))

    def surfaces(self, section: str, key: str) -> tuple[str, ...] | None:
        """Optional surface filter (e.g. ('app',), ('tui',)) declared in a package's settings.toml."""
        self._sections()
        return self._surfaces.get((section, key))

    def section_title(self, section: str) -> dict | None:
        """Optional localized section title ({en, zh}) declared in a package's settings.toml."""
        self._sections()
        title = self._section_titles.get(section)
        return dict(title) if title else None

    def __getitem__(self, section):
        return self._sections()[section]

    def checker(self, section: str, key: str):
        """The function that checks section.key's value, when its row names one."""
        import importlib

        self._sections()
        reference = self._checks.get((section, key))
        if reference is None:
            return None
        module, _, attribute = reference.partition(":")
        return getattr(importlib.import_module(module), attribute)

    def __iter__(self):
        return iter(self._sections())

    def __len__(self):
        return len(self._sections())


SCHEMA = _Schema(_CORE_SCHEMA)


# The configuration file, and the files of earlier versions merged into it once.
FILE = "config.toml"
OLD_FILES = ("settings.json", "model.json", "credentials.env", "packages.toml")
# The app's provider key.
KEY = "OPENROUTER_API_KEY"
COMMENT = "The Harness: your configuration (/settings in harness, the app's Settings)."
# Not settings: never in get(), never written by put() ([model] is a SCHEMA section too).
PRIVATE = ("model", "keys")


def defaults() -> dict:
    import copy

    return {section: {key: copy.deepcopy(spec[0]) for key, spec in keys.items()}
            for section, keys in SCHEMA.items()}


# Equivalent section aliases (canonical table name stays on disk for backward compatibility).
SECTION_ALIASES = {"ghost": "agent"}


def canonical_section(section: str) -> str:
    """Resolve user-facing section aliases (e.g. `ghost` -> `agent`) to their canonical table name."""
    return SECTION_ALIASES.get(str(section or ""), str(section or ""))


def check(section: str, key: str, value):
    """`value` for section.key as its kind takes it, or ValueError."""
    section = canonical_section(section)
    if section not in SCHEMA or key not in SCHEMA[section]:
        raise ValueError(f"no setting {section}.{key}")
    kind, bounds = SCHEMA[section][key].kind, SCHEMA[section][key].bounds
    checker = SCHEMA.checker(section, key) or _CORE_CHECKS.get((section, key))
    if checker is not None and kind != "rules":
        try:
            return checker(value)
        except ValueError as error:
            raise ValueError(f"{section}.{key}: {error}") from None
    if kind == "choice":
        if value not in bounds:
            raise ValueError(f"{section}.{key} is one of {', '.join(bounds)}")
        return value
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{section}.{key} is true or false")
        return value
    if kind == "map":
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError(f"{section}.{key} is a key-value map")
        max_entries = bounds[1] if bounds is not None else 32
        cleaned = {}
        for raw_k, raw_v in value.items():
            if raw_v is None:
                continue
            k = str(raw_k).strip()
            v = str(raw_v).strip()
            if v in ("", "default"):
                continue
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", k):
                raise ValueError(f"{section}.{key}: invalid key {raw_k!r}")
            if len(v) > 128:
                raise ValueError(f"{section}.{key}.{k} has at most 128 characters")
            cleaned[k] = v
        if len(cleaned) > max_entries:
            raise ValueError(f"{section}.{key} has at most {max_entries} entries")
        return cleaned
    if kind == "rules":
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{section}.{key} is a list of rules")
        if len(value) > bounds[1]:
            raise ValueError(f"{section}.{key} has at most {bounds[1]} rules")
        if checker is None:
            raise ValueError(f"{section}.{key}: nothing checks its rules here")
        try:
            return checker(value)
        except ValueError as error:
            raise ValueError(f"{section}.{key}: {error}") from None
    if kind in ("int", "float"):
        if isinstance(value, bool):
            raise ValueError(f"{section}.{key} is a number")
        try:
            number = int(value) if kind == "int" else float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{section}.{key} is a number") from None
        if kind == "int" and float(value) != number:
            raise ValueError(f"{section}.{key} is a whole number")
        low, high = bounds
        if not low <= number <= high:
            raise ValueError(f"{section}.{key} is between {low} and {high}")
        return number
    text = str(value if value is not None else "").strip()
    if len(text) > bounds[1]:
        raise ValueError(f"{section}.{key} has at most {bounds[1]} characters")
    return text


def _environment(value):
    """session.environment: ask, last, or the name of a workspace kind (checked against the
    installed packages when a conversation starts)."""
    import re

    text = str(value if value is not None else "").strip()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", text):
        raise ValueError("ask, last, or a workspace kind (none, or one the installed packages give)")
    return text


def _attach_rules(value):
    """environments.rules: each {"level": one of environments.attach's, "kind": a workspace kind},
    one rule per kind."""
    levels = _CORE_SCHEMA["environments"]["attach"].bounds
    rules, seen = [], set()
    for row in value:
        if not isinstance(row, dict) or set(row) != {"level", "kind"}:
            raise ValueError("a rule is {level, kind}")
        kind = _environment(row["kind"])
        if row["level"] not in levels:
            raise ValueError(f"a rule's level is one of {', '.join(levels)}")
        if kind in ("ask", "last", "none") or kind in seen:
            raise ValueError(f"one rule for each workspace kind; {kind!r} cannot have one here")
        seen.add(kind)
        rules.append({"level": row["level"], "kind": kind})
    return rules


# What checks a core setting whose kind's own check is not enough.
def _program_rules(value):
    from harness.runtime.safety.permissions import rules

    return rules(value)


def _language(value):
    """general.language: the choices the dropdown offers, or any other BCP 47 code set by the
    command line or config.toml (its catalog is ui/static/locales/<code>.json; a code without
    one reads English)."""
    import re

    text = str(value if value is not None else "").strip()
    if text in ("system", "zh", "en") or re.fullmatch(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})*", text):
        return text
    raise ValueError("system, zh, en, or a language code such as ja or pt-BR")


def _reasoning_effort(value):
    """model.reasoning_effort: 'default', a standard ladder level, or any valid provider effort ID."""
    from harness.runtime.decision.model import valid_effort

    if not isinstance(value, str):
        raise ValueError("default or a provider reasoning effort ID")
    text = value.strip()
    if not text:
        raise ValueError("default or a provider reasoning effort ID")
    if text == "default" or valid_effort(text):
        return text
    raise ValueError("default or a provider reasoning effort ID")


_CORE_CHECKS = {
      ("general", "language"): _language,  ("session", "environment"): _environment,
    ("model", "reasoning_effort"): _reasoning_effort,
    ("environments", "rules"): _attach_rules,
    ("approvals", "rules"): _program_rules,
    ("access", "mcp"): access_mod.check_domain_bucket,
    ("access", "skills"): access_mod.check_domain_bucket,
    ("access", "capabilities"): access_mod.check_capabilities,
}



# One change at a time in this process (the page's requests come on threads of their own).
_WRITING = threading.RLock()


def path(directory) -> Path:
    return Path(directory) / FILE


def read(directory) -> dict:
    """The whole configuration file ({} when there is none), the files of earlier
    versions merged into it first."""
    file = path(directory)
    if not file.is_file() and any((Path(directory) / name).is_file() for name in OLD_FILES):
        with _WRITING:
            if not file.is_file():
                write(directory, _merged_old(Path(directory)))
    try:
        data = tomllib.loads(atomic_read_bytes(file).decode("utf-8"))
    except FileNotFoundError:
        return {}
    except UnicodeError:
        raise ValueError(f"{file}: invalid UTF-8; correct the configuration before saving changes") from None
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"{file}: {error}; correct the configuration before saving changes") from None
    return data


def write(directory, data: dict) -> None:
    """Keep the whole configuration file (readable by the user only: it holds keys)."""
    atomic_write(path(directory), dumps(data, COMMENT), private=True)


def change(directory, function) -> dict:
    """Read the file, let `function` change the data in place, keep it; returns the data."""
    with _WRITING:
        data = read(directory)
        function(data)
        write(directory, data)
        return data


def env_file(path) -> dict:
    """NAME=value (or `export NAME=value`) lines of an env file ({} when there is none)."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return {}
    values = {}
    for line in text.splitlines():
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and name.strip().isidentifier():
            values[name.strip()] = value.strip().strip("\"'")
    return values


class Credentials:
    """The providers' keys (providers.KEY_NAMES), loaded here only: from the environment or
    [keys] of the user's config.toml (put into this process's environment on load); a key
    given in a frontend goes to [keys] (the file is readable by the user only)."""

    def __init__(self, directory: Path, names=None):
        from .providers import KEY_NAMES

        self.directory = Path(directory)
        self.file = path(directory)
        self.names = list(names or KEY_NAMES)
        self.sources = {}

    @property
    def source(self):
        return self.sources.get(KEY)

    def _kept(self) -> dict:
        return {str(name): str(value) for name, value in (read(self.directory).get("keys") or {}).items()}

    def load(self) -> None:
        kept = self._kept()
        for name in self.names:
            if os.environ.get(name):
                self.sources[name] = "environment"
                continue
            if kept.get(name):
                os.environ[name] = kept[name]
                self.sources[name] = str(self.file)

    def status(self, name: str = KEY) -> dict:
        return {"set": bool(os.environ.get(name)), "source": self.sources.get(name), "name": name}

    def save(self, value: str, name: str = KEY) -> None:
        value = value.strip()
        self.keep(name, value)
        os.environ[name] = value
        self.sources[name] = str(self.file)

    def secret(self, name: str) -> str | None:
        """A secret kept for a connector (only in [keys]: never put into the
        environment, so no process the app starts inherits it)."""
        return self._kept().get(name) or None

    def keep(self, name: str, value: str | None) -> None:
        """Persist a key in [keys] of config.toml (None removes it), leaving the process
        environment and provider source tracking unchanged."""
        def apply(data):
            keys = data.setdefault("keys", {})
            if value is None:
                keys.pop(name, None)
            else:
                keys[name] = str(value).strip()

        change(self.directory, apply)


def _merged_old(directory: Path) -> dict:
    """settings.json, model.json, credentials.env and packages.toml as one configuration."""
    data = {}
    try:
        old = json.loads((directory / "settings.json").read_text(encoding="utf-8"))
        data.update({key: value for key, value in old.items() if key != "keys"})
    except (OSError, ValueError, AttributeError):
        pass
    try:
        model = json.loads((directory / "model.json").read_text(encoding="utf-8"))
        if isinstance(model, dict):
            data.setdefault("model", {}).update({key: value for key, value in model.items() if value is not None})
    except (OSError, ValueError):
        pass
    keys = env_file(directory / "credentials.env")
    if keys:
        data["keys"] = keys
    try:
        with (directory / "packages.toml").open("rb") as handle:
            packages = tomllib.load(handle)
        section = data.setdefault("packages", {})
        section["installed"] = packages.get("packages", {})
        section["trusted_projects"] = packages.get("trusted_projects", [])
        section["addons_migrated"] = bool(packages.get("migrated", False))
    except (OSError, tomllib.TOMLDecodeError):
        pass
    return data


class ChoiceRequired(ValueError):
    """A user preference is unset; no task has started and no value was selected."""

    def __init__(self, choice):
        self.choice = choice
        super().__init__(choice.get("message")
                         or f"Choose {choice['section']}.{choice['key']} before using this capability")


class Settings:
    """The settings in config.toml (FILE) of a data directory, over the defaults.
    Sections other modules keep (connectors, skills) are stored as they give them."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.file = path(directory)

    def _read(self) -> dict:
        return read(self.directory)

    def require_choice(self, section, key, *, title, options, override=None):
        """Use an explicit valid value, never a schema default, for a user decision."""
        section = canonical_section(section)
        value = override if override is not None else self._read().get(section, {}).get(key)
        if value is not None:
            try:
                value = check(section, key, value)
                if any(option['value'] == value for option in options):
                    return value
            except ValueError:
                pass
        raise ChoiceRequired({"section": section, "key": key, "title": title, "options": options})

    def remembered(self, section, key):
        """What the harness itself kept under section.key (remember), or None: state beside
        the settings (the last environment a conversation chose), never a setting."""
        section = canonical_section(section)
        return (self._read().get(section) or {}).get(key)

    def remember(self, section, key, value) -> None:
        """Keep `value` under section.key for remembered() (None forgets it)."""
        section = canonical_section(section)
        if key in SCHEMA.get(section, {}):
            raise ValueError(f"{section}.{key} is a setting; use update()")

        def apply(saved):
            if value is None:
                saved.get(section, {}).pop(key, None)
            else:
                saved.setdefault(section, {})[key] = value

        change(self.directory, apply)

    def get(self) -> dict:
        """Every setting: the saved ones, the defaults for the rest (a saved value that no
        longer checks falls back to its default)."""
        saved = self._read()
        # limits.ask_before_acting (before 1.0) is approvals.ask = "programs".
        if (saved.get("limits") or {}).get("ask_before_acting") is True and "ask" not in (saved.get("approvals") or {}):
            saved.setdefault("approvals", {})["ask"] = "programs"
        values = defaults()
        for section, keys in SCHEMA.items():
            for key in keys:
                if key in (saved.get(section) or {}):
                    try:
                        values[section][key] = check(section, key, saved[section][key])
                    except ValueError:
                        pass
        for section, value in saved.items():
            if section not in SCHEMA and section not in PRIVATE:
                values[section] = value
        for section, keys in SCHEMA.items():
            for key, spec in keys.items():
                if spec.system:
                    # A value the system keeps (the login item): when the system cannot be
                    # asked, the setting's default, never an error for every other setting.
                    try:
                        values[section][key] = _system(spec.system)()
                    except Exception:
                        values[section][key] = spec.default
        return values

    def update(self, changes: dict) -> dict:
        """Apply {section: {key: value}} (every value checked first) and keep the file."""
        if not isinstance(changes, dict):
            raise ValueError("send {section: {key: value}}")
        checked = {}
        for raw_section, values in changes.items():
            if not isinstance(values, dict):
                raise ValueError(f"{raw_section}: send {{key: value}}")
            section = canonical_section(raw_section)
            bucket = checked.setdefault(section, {})
            for key, value in values.items():
                bucket[key] = check(section, key, value)
        for section, values in checked.items():
            for key in [key for key in values if SCHEMA[section][key].system]:
                _system(SCHEMA[section][key].system)(values.pop(key))

        def apply(saved):
            for section, values in checked.items():
                saved.setdefault(section, {}).update(values)

        change(self.directory, apply)
        return self.get()

    def reset(self, section: str, key: str) -> dict:
        """Forget the saved value of section.key: its default holds again. Every setting after it."""
        section = canonical_section(section)
        if section not in SCHEMA or key not in SCHEMA[section]:
            raise ValueError(f"no setting {section}.{key}")
        if SCHEMA[section][key].system:
            raise ValueError(f"{section}.{key} is kept by the system, not in the configuration: set it instead")

        def apply(saved):
            (saved.get(section) or {}).pop(key, None)
            if section in saved and not saved[section]:
                del saved[section]

        change(self.directory, apply)
        return self.get()

    def put(self, section: str, value) -> None:
        """Keep a section another module owns (connectors, skills) as it is."""
        if section in SCHEMA or section in PRIVATE:
            raise ValueError(f"{section} is not kept by put()")
        change(self.directory, lambda saved: saved.__setitem__(section, value))


def _system(reference: str):
    """The function a setting's `system` names."""
    import importlib

    module, _, attribute = reference.partition(":")
    return getattr(importlib.import_module(module), attribute)


def describe(section: str, key: str, spec: Setting) -> dict:
    """One setting as a frontend draws it: the Setting's own fields, and

        name         section.key, the name it has everywhere (config, the API, the command line)
        title        {en, zh}: what it is called
        hint         {en, zh}: short text below the title, or None
        placeholder  {en, zh}: format or special values shown in an empty field, or None
        about        {en, zh}: full reference for search and documentation (`description` is the same)
        type         its kind: choice, bool, int, float, text or rules
        choices      for a choice, its values in order (as `bounds`); else None
        labels       for a choice, {value: {en, zh}}: what each value is called
        options      for a choice, [{value, en, zh}]: the two together
        scope        global, or identity (an agent identity may have its own value)
        page         canonical settings page id (shared by GUI and TUI)
        widget       control hint (toggle, select, model, number, currency, text, rules)
        shown        false for a key no frontend shows a person (it does nothing any more, or
                     only carries what an earlier version kept)
        advanced     true for tuning few people need: a frontend may fold it away

    A setting whose package gives no title is called by its key's words; a choice without a
    label, by its value."""
    words = key.replace("_", " ")
    plain = {"en": words[:1].upper() + words[1:], "zh": words[:1].upper() + words[1:]}
    title = {**plain, **{lang: str(text) for lang, text in (spec.title or {}).items() if text}}
    if "zh" not in (spec.title or {}):
        title["zh"] = title["en"]
    choices = options = labels = None
    if spec.kind == "choice":
        given = spec.labels or {}
        choices, options, labels = list(spec.bounds or ()), [], {}
        for value in choices:
            label = given.get(value) if isinstance(given.get(value), dict) else {}
            en = str(label.get("en") or str(value).replace("_", " "))
            labels[value] = {"en": en, "zh": str(label.get("zh") or en)}
            options.append({"value": value, **labels[value]})
    about = {"en": spec.about, "zh": spec.about_zh or spec.about}
    surfs = SCHEMA.surfaces(section, key)
    sec_title = SCHEMA.section_title(section)
    return {**spec._asdict(), "name": f"{section}.{key}", "title": title, "about": about, "description": about,
            "type": spec.kind, "choices": choices, "labels": labels, "options": options,
            "page": page_of(section, key, spec), "widget": widget_of(section, key, spec),
            **({"surfaces": list(surfs)} if surfs else {}),
            **({"section_title": sec_title} if sec_title else {})}


# Canonical settings surfaces and navigation shared by GUI, TUI, and CLI (SSOT).
# Global pages configure this computer; identity pages configure the selected agent identity.
SURFACES = ("app", "tui")

CATALOG_PAGES = (
    {"id": "general", "scope": "global", "title": {"en": "General", "zh": "通用"}, "aliases": ()},
    {"id": "model", "scope": "global", "title": {"en": "Models & Agents", "zh": "模型与代理"}, "aliases": ("models", "models & providers")},
    {"id": "safety", "scope": "global", "title": {"en": "Safety & Defaults", "zh": "权限与安全"}, "aliases": ("permissions", "computer")},
    {"id": "rules", "scope": "global", "title": {"en": "Rules", "zh": "规则"}, "aliases": ("instructions",)},
    {"id": "skills", "scope": "global", "title": {"en": "Skills", "zh": "技能"}, "aliases": ()},
    {"id": "mcp", "scope": "global", "title": {"en": "MCP", "zh": "MCP 服务"}, "aliases": ("connectors", "integrations")},
    {"id": "packages", "scope": "global", "title": {"en": "Packages", "zh": "扩展包"}, "aliases": ()},
    {"id": "about", "scope": "global", "title": {"en": "Data & About", "zh": "数据与关于"}, "aliases": ()},
    {"id": "profile", "scope": "identity", "title": {"en": "Profile & Persona", "zh": "概览与人设"}, "aliases": ("personalization", "data")},
    {"id": "access", "scope": "identity", "title": {"en": "Tools & Access", "zh": "工具与权限"}, "aliases": ("capabilities", "tools")},
    {"id": "learned", "scope": "identity", "title": {"en": "Memory & Learning", "zh": "记忆与学习"}, "aliases": ("memory", "learning & memory")},
    {"id": "channels", "scope": "identity", "title": {"en": "Channels", "zh": "渠道"}, "aliases": ("channels & sources",)},
    {"id": "budget", "scope": "identity", "title": {"en": "Budget & Autonomy", "zh": "额度与自主"}, "aliases": ()},
    {"id": "usage", "scope": "identity", "title": {"en": "Usage", "zh": "用量"}, "aliases": ()},
)

_PAGE_BY_ID = {row["id"]: row for row in CATALOG_PAGES}
_PAGE_ALIASES = {
    alias: row["id"]
    for row in CATALOG_PAGES
    for alias in (row["id"], *row["aliases"], row["title"]["en"].lower(), row["title"]["zh"].lower())
}


def resolve_page(name: str) -> str | None:
    """Resolve a canonical settings page id, alias, or localized title to its CATALOG_PAGES id."""
    return _PAGE_ALIASES.get(str(name or "").strip().lower())


def visible_on(section: str, key: str, surface: str | None) -> bool:
    """Whether section.key is visible on `surface` ('app' or 'tui'; None means any)."""
    if surface is None:
        return True
    section = canonical_section(section)
    surfs = SCHEMA.surfaces(section, key)
    return not surfs or surface in surfs

_SECTION_PAGE = {
    "general": "general",
    "terminal": "general",
    "search": "general",
    "instructions": "rules",
    "model": "model",
    "approvals": "safety",
    "limits": "safety",
    "session": "safety",
    "environments": "safety",
    "physical": "safety",
    "privacy": "safety",
    "computer": "safety",
    "workspace": "safety",
    "packages": "packages",
    "data": "about",
    "app": "about",
    "learning": "learned",
    "spaces": "budget",
    "access": "access",
}

_KEY_PAGE = {
    "agent.autostart": "general",
    "agent.auto_resume": "general",
    "agent.model": "profile",
    "agent.reasoning_effort": "profile",
    "agent.model_options": "profile",
    "agent.workspace_path": "profile",
    "agent.workspace_quota_mb": "profile",
    "agent.improvement_program": "profile",
    "agent.daily_budget": "budget",
    "agent.reserve": "budget",
    "agent.daily_calls": "budget",
    "agent.proactive": "budget",
    "agent.stale_hours": "budget",
    "agent.keep_days": "learned",
}

_MODEL_KEYS = frozenset({"agent.model", "learning.review_model", "model.checker", "model.vision"})
_EFFORT_KEYS = frozenset({"model.reasoning_effort", "agent.reasoning_effort"})
_MODEL_OPTIONS_KEYS = frozenset({"model.model_options", "agent.model_options"})
_CURRENCY_KEYS = frozenset({"agent.daily_budget", "agent.reserve"})


def page_of(section: str, key: str, spec: Setting | None = None) -> str:
    """Canonical settings page id for section.key (shared by GUI and TUI)."""
    section = canonical_section(section)
    name = f"{section}.{key}"
    if name in _KEY_PAGE:
        return _KEY_PAGE[name]
    declared = SCHEMA.page(section, key)
    if declared:
        return declared
    if section in _SECTION_PAGE:
        return _SECTION_PAGE[section]
    if spec is not None and spec.scope == "identity":
        return "profile"
    return "safety"


def widget_of(section: str, key: str, spec: Setting) -> str:
    """Control hint for section.key so GUI and TUI render consistent editors."""
    section = canonical_section(section)
    name = f"{section}.{key}"
    if name in _MODEL_KEYS:
        return "model"
    if name in _EFFORT_KEYS:
        return "effort"
    if name in _MODEL_OPTIONS_KEYS:
        return "model_options"
    if name in _CURRENCY_KEYS:
        return "currency"
    return {"bool": "toggle", "choice": "select", "int": "number", "float": "number",
            "rules": "rules", "map": "map"}.get(spec.kind, "text")


def catalog(surface: str | None = None) -> dict:
    """Canonical settings navigation and section metadata for GUI and TUI."""
    if surface is not None and surface not in SURFACES:
        raise ValueError(f"unknown settings surface {surface!r}; expected one of {SURFACES}")
    pages = []
    by_page = {row["id"]: [] for row in CATALOG_PAGES}
    for section, keys in SCHEMA.items():
        for key, spec in keys.items():
            if not spec.shown or not visible_on(section, key, surface):
                continue
            target = page_of(section, key, spec)
            by_page.setdefault(target, []).append(f"{section}.{key}")
    for row in CATALOG_PAGES:
        pages.append({
            "id": row["id"],
            "scope": row["scope"],
            "title": dict(row["title"]),
            "aliases": list(row["aliases"]),
            "keys": by_page.get(row["id"], []),
        })
    return {"pages": pages}


def described() -> dict:
    """The schema as the pages read it: {section: {key: describe()}}."""
    return {section: {key: describe(section, key, spec) for key, spec in keys.items()}
            for section, keys in SCHEMA.items()}


def split(name: str) -> tuple:
    """(section, key) of a setting's name section.key; a ValueError says that there is none."""
    raw_section, dot, key = str(name or "").partition(".")
    section = canonical_section(raw_section)
    if not dot or section not in SCHEMA or key not in SCHEMA[section]:
        import difflib

        known = [f"{s}.{k}" for s, keys in SCHEMA.items() for k in keys]
        near = difflib.get_close_matches(str(name), known, n=1)
        raise ValueError(f"no setting {name}" + (f" (did you mean {near[0]}?)" if near else ""))
    return section, key


def rows(values: dict) -> list[dict]:
    """Every setting as a row of a list (the terminal chat's /settings, the app's Settings)."""
    return [{"setting": f"{section}.{key}", "section": section, "key": key, "kind": spec.kind,
             "value": values.get(section, {}).get(key, spec.default), "applies": spec.applies, "about": spec.about,
             "scope": spec.scope, "shown": spec.shown, "advanced": spec.advanced}
            for section, keys in SCHEMA.items() for key, spec in keys.items()]


def rule_fields(section: str) -> dict:
    """The fields a rule of `section` names besides its level; {} when it has no rules."""
    return next((dict(spec.fields or {}) for spec in SCHEMA.get(section, {}).values() if spec.kind == "rules"), {})

