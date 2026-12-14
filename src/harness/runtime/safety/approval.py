"""Approvals: which steps wait for the user, and the words every frontend asks with.

Every command reaches the world through a shield (a worker's, the gate of another
harness's agent run as a sub-agent, an MCP tool's call), and some wait for the user first.
The core holds the mechanism only; what a step is, the side that performs it says, from
what it really acts on (the element under the pointer, a page's fields, a tool's
annotations, a command line):

- A sensitive step (one of SENSITIVE) always waits for the user, whatever the settings; the
  answer covers that one step only and is never remembered.
- The rest follows the settings: approvals.ask is sensitive (the default: only those wait)
  or programs (every program waits as well). The physical-input policy of a package that
  uses the user's real mouse and keyboard grades that input on top, per app and window.
- A sensitive step is refused when nobody can answer.

A request goes to the user as a `physical_request` record (its `sensitive` kind and
`target` in words, or the app and window of physical input); the conversation answers it
(confirm), in every frontend.

WORDS is one key table for every frontend: English with {placeholders}; the terminals
say() them, the pages get them in GET /api/info and translate by key."""

import hmac
import json
import os
import re
import secrets


WORKER_APPROVAL_KEY = "HARNESS_WORKER_APPROVAL_KEY"
WORKER_APPROVAL_HEADER = "X-Harness-Worker-Approval"
APPROVAL_PIPE_FLAG = "--_approval-from-stdin"
APPROVAL_PIPE_FRAME = b"harness-worker-approval-v1 "
_HOST_PIPE_FRAME = b"harness-worker-host-pipe-v1 "
_PIPE_FRAME = APPROVAL_PIPE_FRAME


def worker_approval_proof(key: str, request: dict) -> str:
    """Authenticate one host approval RPC, including its operation and all arguments."""
    body = json.dumps(request, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hmac.digest(key.encode(), b"harness worker approval v1\0" + body, "sha256").hex()


def write_approval_key(pipe, key: str, *, host_pipe=False) -> None:
    """Send the key over the managed worker's private startup pipe."""
    prefix = _HOST_PIPE_FRAME if host_pipe else _PIPE_FRAME
    pipe.write(prefix + key.encode("ascii") + b"\n")
    pipe.flush()


def read_worker_startup(pipe) -> tuple[str, bool]:
    """Read one startup frame and leave the pipe positioned at its first request."""
    frame = pipe.readline(max(len(_PIPE_FRAME), len(_HOST_PIPE_FRAME)) + 65)
    for prefix in (_PIPE_FRAME, _HOST_PIPE_FRAME):
        if re.fullmatch(re.escape(prefix) + rb"[0-9a-f]{64}\n", frame):
            return frame[len(prefix):-1].decode("ascii"), prefix == _HOST_PIPE_FRAME
    raise ValueError("Invalid managed worker startup frame")


def read_approval_key(pipe) -> str:
    """Read the legacy approval startup key."""
    key, host_pipe = read_worker_startup(pipe)
    if host_pipe:
        raise ValueError("Expected an approval startup frame")
    return key


# The kinds of sensitive steps.
WORKER_APPROVAL_SECONDS = 300.0
SENSITIVE = ("credentials", "payment", "sending", "deleting", "irreversible")
# What the host itself asks the user through the same request: another environment for the
# conversation, sub-agents switched on (runtime/task/environments.py), a step of a program
# on the machine (runtime/safety/permissions.py). Never a worker's offer.
HOST_ASKS = ("environment", "agents", "program")
# The levels of what the host asks about, strictest first: never; ask every time; ask once
# per conversation and kind; allow (settings: environments.attach, approvals.programs).
LEVELS = ("never", "ask_each", "ask_once_session", "allow")
# The setting approvals.ask (settings.py).
ASK = ("sensitive", "programs")


def request(kind: str, target: str, actions=(), **detail) -> dict:
    """A sensitive step's request to the user: its kind (SENSITIVE), what it acts on in words."""
    if kind not in SENSITIVE + HOST_ASKS:
        raise ValueError(f"a sensitive step is one of {', '.join(SENSITIVE)}, not {kind!r}")
    return {**detail, "id": f"sensitive-{secrets.token_hex(8)}", "sensitive": kind,
            "target": str(target)[:300], "actions": [str(action) for action in actions]}


# doing.*: what a step does (a rule's actions); answer.* and allowed.*: one per REMEMBER value
# (runtime/safety/input.py), then the others; label.*: an app and a window as rules and requests name them.
WORDS = {
    "doing.pointer": "click", "doing.drag": "drag", "doing.keyboard": "press keys", "doing.clipboard": "type",
    "doing.foreground": "switch windows", "doing.other": "act",
    "request": "it wants to {doing} in {app}{window} with your mouse and keyboard",
    "asks": "agent {agent} of session {session} wants to use your mouse and keyboard: {what}",
    "sensitive": "it wants to do something that waits for you ({kind}): {target}",
    "sensitive.credentials": "credentials", "sensitive.payment": "a payment", "sensitive.sending": "sending",
    "sensitive.deleting": "deleting", "sensitive.irreversible": "a step that cannot be undone",
    "sensitive.environment": "another environment", "sensitive.agents": "sub-agents",
    "sensitive.program": "a step of its program on this computer",
    "answer.once": "allow this time", "answer.app": "{app} is fine for this chat",
    "answer.session": "anything is fine for this chat", "answer.always": "always allow {app}",
    "answer.no": "don't allow", "answer.later": "not now", "answer.why": "reason (optional, it will see this)",
    "allowed.once": "allowed this time", "allowed.app": "{app} is allowed for this chat",
    "allowed.session": "anything is allowed for this chat",
    "allowed.always": "{app} is always allowed now: a rule in your settings", "refused": "not allowed{reason}",
    "label.app": "app (e.g. wechat)", "label.window": "words in the window title", "label.that_app": "that app",
    "label.this_window": "this window", "label.the_window": "the window {title}",
}


def say(key: str, **values) -> str:
    """WORDS[key] with its placeholders filled in (one not given: nothing)."""
    return re.sub(r"\{(\w+)\}", lambda match: str(values.get(match.group(1), "") or ""), WORDS[key])


# The confirmation policies: never ask (evaluation), or ask before every program.
CONFIRMATION_POLICIES = ("never", "always")


def confirmation_policy(given: str | None = None) -> str:
    """The confirmation policy of a conversation a user starts, the same for every frontend
    (the app, terminal chat and RPC). Use the frontend's explicit choice `given`
    for this conversation, otherwise the settings' `approvals.ask`."""
    if given is not None:
        if given not in CONFIRMATION_POLICIES:
            raise ValueError(f"confirmation must be one of {CONFIRMATION_POLICIES}")
        return given
    from harness.paths import data
    from harness.settings import Settings

    try:
        asks = Settings(data()).get()["approvals"]["ask"] == "programs"
    except Exception:
        asks = False
    return "always" if asks else "never"


# ---------------------------------------------------------------------------
# Single source of truth for approval classification & human-readable cards.
# Consumed by ACP runner, agent Life/Approvals, desktop/web UI, TUI, and channels.
# ---------------------------------------------------------------------------

EFFECT_LABELS: dict[str, dict[str, str]] = {
    "read": {"en": "Read", "zh": "读取"},
    "change": {"en": "Change", "zh": "修改"},
    "send": {"en": "Send / Push", "zh": "发送 / 推送"},
    "delete": {"en": "Delete", "zh": "删除"},
    "publish": {"en": "Publish", "zh": "发布"},
    "pay": {"en": "Payment", "zh": "支付"},
    "irreversible": {"en": "Irreversible", "zh": "不可逆操作"},
    "login": {"en": "Sign in", "zh": "登录"},
    "credentials": {"en": "Credentials", "zh": "凭证"},
    "policy": {"en": "Autonomy policy", "zh": "自主权限"},
}

HARNESS_EPHEMERAL_ACP_HOOK_PATHS: frozenset[str] = frozenset({
    ".agents/hooks.json",
    ".codex/hooks.json",
    ".gemini/settings.json",
    ".cursor/hooks.json",
})
_HARNESS_EPHEMERAL_ACP_HOOK_TMP_PREFIXES: tuple[str, ...] = tuple(
    f"{p.rsplit('/', 1)[0]}/.{p.rsplit('/', 1)[1]}."
    for p in sorted(HARNESS_EPHEMERAL_ACP_HOOK_PATHS)
)


def is_ephemeral_acp_hook_path(rel_path: str) -> bool:
    """True when `rel_path` matches a Harness-managed workspace-local Tier 2B ACP
    pre-tool hook config (or its atomic-write `.tmp` sibling)."""
    norm = str(rel_path or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm:
        return False
    if norm in HARNESS_EPHEMERAL_ACP_HOOK_PATHS:
        return True
    if norm.endswith(".tmp"):
        for prefix in _HARNESS_EPHEMERAL_ACP_HOOK_TMP_PREFIXES:
            if norm.startswith(prefix) and "/" not in norm[len(prefix):]:
                return True
    return False


_HOST_BRIDGE_RE = re.compile(
    r"^(?:run\s+)?(?:default_api:)?(?:mcp[._/:]+)?harness[-_]host(?:_[0-9a-f]{4,16})?(?:[._/:]+\s*([a-z0-9_.:-]+))?$",
    re.I,
)
_HOST_CONTROL_TOOLS = frozenset({"end_turn_silent"})


def _strip_default_api_prefix(text: str) -> str:
    low = text.strip().lower()
    if low.startswith("default_api:"):
        return low[len("default_api:"):]
    return low


def _is_host_control_tool(text: str) -> bool:
    return _strip_default_api_prefix(text) in _HOST_CONTROL_TOOLS
BUILTIN_LOCAL_TOOL_NAMES = frozenset({
    "exec_command",
    "apply_patch",
    "run_command",
    "edit_file",
    "write_file",
    "read_file",
    "replace_file_content",
    "multi_replace_file_content",
    "delete_file",
    "bash",
    "powershell",
    "shell",
    "edit",
    "write",
    "read",
    "multiedit",
    "notebookedit",
    "glob",
    "grep",
    "webfetch",
    "websearch",
    "list_dir",
    "find_by_name",
    "grep_search",
})
_LOCAL_PAYLOAD_KEYS = frozenset({
    "command",
    "cmd",
    "commandline",
    "command_line",
    "cmd_line",
    "script",
    "shell_command",
    "bash",
    "patch",
    "diff",
    "targetfile",
    "absolutepath",
    "replacement",
    "old_string",
    "new_string",
    "codecontent",
    "replacementcontent",
})
_LOCAL_FILE_TOOL_KINDS = frozenset({"edit", "write", "write_file", "edit_file", "delete", "read", "read_file"})
_JSON_TAIL_RE = re.compile(r"\s*[—–-]\s*\{.*$", re.S)
_GENERIC_VERBS = frozenset({"", "other", "tool", "action", "task step", "acp tool", "mcp", "call_mcp_tool", "mcp_tool"})

_GIT_GLOBAL_OPTS = (
    r"(?:\s+(?:"
    r"(?:-[cC]|--git-dir|--work-tree|--namespace|--super-prefix|--config-env)(?:=|\s+)(?:\"[^\"]*\"|'[^']*'|[^\s\"'])+"
    r"|--(?:no-pager|paginate|bare|no-replace-objects|literal-pathspecs|glob-pathspecs|noglob-pathspecs|icase-pathspecs|no-optional-locks)"
    r"|-p"
    r"))*"
)
_GIT_PUSH_RE = re.compile(rf"\bgit{_GIT_GLOBAL_OPTS}\s+push\b", re.I)
_SHELL_PUBLISH_RE = re.compile(
    r"\b(?:npm\s+publish|pnpm\s+publish|yarn\s+publish|twine\s+upload|cargo\s+publish|"
    r"gh\s+release\s+create|docker\s+push|pip\s+upload)\b",
    re.I,
)
_SHELL_SEND_RE = re.compile(
    rf"\b(?:git{_GIT_GLOBAL_OPTS}\s+push|gh\s+pr\s+(?:create|merge)|gh\s+issue\s+create|scp\s|rsync\s|"
    r"curl\b[^\n]*(?:-X\s*(?:POST|PUT|PATCH|DELETE)|--data|-d\s|-F\s))\b",
    re.I,
)
_SHELL_DELETE_RE = re.compile(
    rf"(?:\brm\s+(?:-[^\s]*[rf][^\s]*\s+|\S)|\brmdir\b|\bdel\s+|\berase\s+|\bRemove-Item\b|"
    rf"\bfind\b[^\n]*\s-delete\b|"
    rf"\bgit{_GIT_GLOBAL_OPTS}\s+reset\s+--hard\b|\bgit{_GIT_GLOBAL_OPTS}\s+clean\s+-[^\s]*f|\bgit{_GIT_GLOBAL_OPTS}\s+branch\s+-D\b|"
    r"\bDROP\s+(?:TABLE|DATABASE)\b|\bTRUNCATE\s+TABLE\b)",
    re.I,
)
_SHELL_READ_HEAD_RE = re.compile(
    rf"^\s*(?:git{_GIT_GLOBAL_OPTS}\s+(?:status|diff|log|show|branch|rev-parse|describe|ls-files|remote\s+-v)\b|"
    r"ls\b|dir\b|pwd\b|cat\b|head\b|tail\b|rg\b|grep\b|find\b|wc\b|stat\b|file\b|which\b|where\b|"
    r"echo\b|Get-ChildItem\b|Get-Content\b|Select-String\b|Test-Path\b)",
    re.I,
)
_SHELL_MUTATION_OP_RE = re.compile(r"(?:>>?|\||;|&&|\|\||&|[\r\n]|\$\(|`|<\(|>\()")
_SHELL_READ_UNSAFE_FLAGS_RE = re.compile(
    r"(?:\bfind\b[^\n]*\s-(?:delete|exec|execdir|ok|okdir|fprint0?|fprintf|fls)\b|"
    r"\bgit\b[^\n]*\s(?:-c|--config-env)(?:=|\s)|"
    r"\bgit\b[^\n]*\sdiff\b[^\n]*\s--output(?:=|\s)|"
    r"\bgit\b[^\n]*\sbranch\b[^\n]*\s-(?:[dDmMcC]\b|-delete\b|-move\b|-copy\b))",
    re.I,
)
_SHELL_INTERPRETER_RE = re.compile(
    r"\b(?:sh|bash|zsh|dash|ksh|fish|python(?:\d+(?:\.\d+)*)?|py|node|ruby|perl|php|pwsh|powershell(?:\.exe)?|cmd(?:\.exe)?|eval|exec|iex|invoke-expression)\b",
    re.I,
)
_PS_HEREDOC_SINGLE_PAT = r"@'[ \t]*\r?\n.*?\r?\n'@"
_PS_HEREDOC_DOUBLE_PAT = r'@"[ \t]*\r?\n(?P<ps_dq>.*?)\r?\n"@'
_POSIX_HEREDOC_PAT = (
    r"<<-?\s*(?P<quote>['\"]?)(?P<delim>[A-Za-z_][A-Za-z0-9_]*)(?P=quote)"
    r"(?P<tail>[^\n]*)\r?\n(?P<body>.*?)\r?\n[ \t]*(?P=delim)(?=[ \t]*(?:\r?\n|$))"
)
_PS_HEREDOC_SINGLE_RE = re.compile(_PS_HEREDOC_SINGLE_PAT, re.S)
_PS_HEREDOC_DOUBLE_RE = re.compile(_PS_HEREDOC_DOUBLE_PAT, re.S)
_POSIX_HEREDOC_RE = re.compile(_POSIX_HEREDOC_PAT, re.S)
_HEREDOC_RE = re.compile(
    rf"(?P<ps_sq>{_PS_HEREDOC_SINGLE_PAT})|{_PS_HEREDOC_DOUBLE_PAT}|{_POSIX_HEREDOC_PAT}",
    re.S,
)
_PROSE_FLAG_VALUE_RE = re.compile(
    r"""(?:\s|^)(?:--(?:body|title|message|notes)|-m)(?:=|\s+)(?:"(?P<dq>(?:\\.|[^"\\])*)"|'(?P<sq>(?:[^']|'')*)')""",
    re.S,
)
_SHELL_CRED_TOKEN_SPLIT_RE = re.compile(r"""[\s="'`,;()\[\]{}<>|&]+""")


def _strip_shell_prose_payloads(cmd: str) -> str:
    """Remove literal heredoc bodies and quoted commit/PR prose flag values before scanning
    shell tokens for credential file paths, while preserving executable interpreter heredocs,
    chained commands after `<<EOF`, and command substitutions."""
    def _strip_prose_flag(m: re.Match[str]) -> str:
        dq = m.group("dq")
        if dq is not None and ("$(" in dq or "`" in dq):
            return m.group(0)
        return " "

    def _strip_non_heredoc(text: str) -> str:
        return _PROSE_FLAG_VALUE_RE.sub(_strip_prose_flag, text)

    matches = list(_HEREDOC_RE.finditer(cmd))
    if not matches:
        return _strip_non_heredoc(cmd)

    outer_parts: list[str] = []
    kept_parts: list[str] = []
    pos = 0
    for m in matches:
        prefix = _strip_non_heredoc(cmd[pos:m.start()])
        outer_parts.append(prefix)
        kept_parts.append(prefix)
        kept_parts.append(m.group(0))

        if m.group("ps_sq") is not None:
            outer_parts.append(" ")
        elif (ps_dq := m.group("ps_dq")) is not None:
            outer_parts.append(m.group(0) if ("$(" in ps_dq or "`" in ps_dq) else " ")
        else:
            quote, tail, body = m.group("quote"), m.group("tail"), m.group("body")
            # Keep unquoted heredocs that perform shell command substitution intact
            if not quote and ("$(" in body or "`" in body):
                outer_parts.append(m.group(0))
            elif tail.strip():
                # Preserve any chained commands appearing on the opening line after <<EOF
                outer_parts.append(f" {_strip_non_heredoc(tail)} ")
            else:
                outer_parts.append(" ")
        pos = m.end()

    suffix = _strip_non_heredoc(cmd[pos:])
    outer_parts.append(suffix)
    kept_parts.append(suffix)

    outer_cmd = "".join(outer_parts)
    if not _SHELL_INTERPRETER_RE.search(outer_cmd):
        return outer_cmd
    return "".join(kept_parts)


_HOST_BRIDGE_SERVER_RE = re.compile(r"^harness[-_]host(?:_[0-9a-f]{4,16})?$", re.I)
_MCP_PREFIXED_SERVER_RE = re.compile(
    r"^\s*mcp(?:"
    r"__((?:(?!__)[a-z0-9_.-]){1,64})__"
    r"|\.([a-z0-9_-]{1,64})\."
    r"|:([a-z0-9_.-]{1,64}):"
    r"|/([a-z0-9_.-]{1,64})/"
    r")",
    re.I,
)


_MCP_COLON_TOOL_RE = re.compile(
    r"^\s*([a-z0-9][a-z0-9_.-]{0,63}):\s+([a-z0-9_.:-]+)\s*$",
    re.I,
)
_NON_MCP_COLON_PREFIXES = frozenset({
    "mcp",
    "tool",
    "action",
    "read",
    "edit",
    "write",
    "delete",
    "run",
    "call",
    "execute",
    "exec",
    "search",
    "fetch",
    "shell",
    "bash",
    "command",
    "cmd",
    "terminal",
    "web",
    "file",
    "dir",
    "folder",
    "glob",
    "grep",
    "think",
})
_MCP_SERVER_KEYS = ("server", "serverName", "ServerName", "providerIdentifier", "serverIdentifier")


def _match_mcp_prefixed_server(text: str) -> str | None:
    match = _MCP_PREFIXED_SERVER_RE.match(text)
    if not match:
        return None
    for group in match.groups():
        if group:
            return group.strip().lower()
    return None


def _match_mcp_colon_server(text: str) -> str | None:
    """Match Cursor-style `<server>: <tool>` titles (including qualified
    `mcp_<server>_<tool>: <tool>`), while ignoring generic prefixes (`MCP: tool`,
    `Read: ...`) and Cursor's duplicate-name fallback (`life__send: life__send`)."""
    match = _MCP_COLON_TOOL_RE.match(text)
    if not match:
        return None
    left = match.group(1).strip().lower()
    right = match.group(2).strip().lower()
    if not left or left in _NON_MCP_COLON_PREFIXES or left == right:
        return None
    if left.startswith(("mcp_", "mcp.", "mcp:", "mcp/")):
        if left.startswith("mcp_") and right and left.endswith(f"_{right}"):
            inner = left[4 : -(len(right) + 1)].strip("_")
            if inner:
                return inner
        return None
    return left


def _raw_input_mcp_server(raw_in: dict, *, has_external_tool_name: bool) -> str | None:
    """Extract an ACP wrapper server identifier from `rawInput` (Cursor `providerIdentifier` /
    Codex `server`/`serverName` / Antigravity `ServerName`/`ToolName`/`Arguments` envelopes)
    without trusting arbitrary tool arguments."""
    if not isinstance(raw_in, dict) or raw_in.get("command") or raw_in.get("CommandLine"):
        return None
    for key in ("providerIdentifier", "serverIdentifier"):
        val = raw_in.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    if has_external_tool_name:
        return None
    # Codex ACP (`server`/`serverName` + `tool`/`toolName`/`arguments`) and Antigravity ACP
    # (`ServerName` + `ToolName`/`Arguments`) put MCP wrapper fields in `rawInput`.
    is_mcp_wrapper_envelope = any(
        k in raw_in for k in ("tool", "toolName", "ToolName", "arguments", "Arguments", "description")
    )
    if not is_mcp_wrapper_envelope:
        return None
    for key in ("server", "serverName", "ServerName"):
        val = raw_in.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return None


def _is_non_bridge_explicit_tool_name(text: str) -> bool:
    """True when an explicit `tool`/`name` field names a concrete tool that is neither a
    generic placeholder (`mcp`, `tool`, `other`) nor a `harness-host` bridge tool."""
    clean = str(text or "").strip()
    if not clean:
        return False
    low = _strip_default_api_prefix(clean)
    if low in _GENERIC_VERBS or _is_host_control_tool(clean):
        return False
    prefixed = _match_mcp_prefixed_server(clean) or _match_mcp_colon_server(clean)
    if prefixed is not None:
        return not is_host_bridge_server(prefixed)
    if _HOST_BRIDGE_RE.fullmatch(clean):
        return False
    return True


def explicit_mcp_server(tool_or_request) -> str | None:
    """Return the normalized MCP server identifier when a tool payload or name explicitly
    names one (via `server`/`serverName`/`providerIdentifier`/`serverIdentifier`, an
    `mcp__<server>__` / `mcp.<server>.` prefix, or a `<server>: <tool>` title), else `None`.

    Fail-closed when multiple sources disagree: if any authoritative field names a non-host
    MCP server, return that server so spoofed nested inputs can never promote an external
    tool to `harness-host`."""
    if isinstance(tool_or_request, str):
        return _match_mcp_prefixed_server(tool_or_request) or _match_mcp_colon_server(tool_or_request)
    if not isinstance(tool_or_request, dict):
        return None

    found_servers: list[str] = []
    for key in _MCP_SERVER_KEYS:
        val = tool_or_request.get(key)
        if isinstance(val, str) and val.strip():
            found_servers.append(val.strip().lower())

    nested = tool_or_request.get("toolCall")
    if isinstance(nested, dict):
        nested_server = explicit_mcp_server(nested)
        if nested_server:
            found_servers.append(nested_server)

    kind = str(tool_or_request.get("kind") or "").strip().lower()
    allow_colon_title = kind not in _LOCAL_FILE_TOOL_KINDS
    has_external_tool_name = False
    for key in ("tool", "name"):
        val = tool_or_request.get(key)
        if isinstance(val, str) and val.strip():
            if _is_non_bridge_explicit_tool_name(val):
                has_external_tool_name = True
            matched = _match_mcp_prefixed_server(val) or (
                _match_mcp_colon_server(val) if allow_colon_title else None
            )
            if matched:
                found_servers.append(matched)

    raw_in = tool_or_request.get("rawInput")
    if isinstance(raw_in, dict):
        raw_server = _raw_input_mcp_server(raw_in, has_external_tool_name=has_external_tool_name)
        if raw_server:
            found_servers.append(raw_server)

    for key in ("title", "target"):
        val = tool_or_request.get(key)
        if isinstance(val, str) and val.strip():
            matched = _match_mcp_prefixed_server(val) or (
                _match_mcp_colon_server(val) if allow_colon_title else None
            )
            if matched:
                found_servers.append(matched)

    if not found_servers:
        return None
    for srv in found_servers:
        if not is_host_bridge_server(srv):
            return srv
    return found_servers[0]


def is_host_bridge_server(server: str | None) -> bool:
    """True when `server` identifies Harness's own `harness-host` MCP bridge."""
    return bool(server and _HOST_BRIDGE_SERVER_RE.fullmatch(server.strip()))


def is_builtin_local_tool(tool_or_request) -> bool:
    """True when a structured tool request carries local shell/file-edit/patch payloads,
    workspace `locations`, or a built-in local tool name (never a `harness-host` MCP tool)."""
    if not isinstance(tool_or_request, dict):
        return False
    nested = tool_or_request.get("toolCall")
    if isinstance(nested, dict) and is_builtin_local_tool(nested):
        return True
    for key in ("tool", "name"):
        val = tool_or_request.get(key)
        if isinstance(val, str) and _strip_default_api_prefix(val) in BUILTIN_LOCAL_TOOL_NAMES:
            return True
    if explicit_mcp_server(tool_or_request) is None:
        title_val = tool_or_request.get("title")
        if isinstance(title_val, str) and _strip_default_api_prefix(title_val) in BUILTIN_LOCAL_TOOL_NAMES:
            return True
    for nested_key in ("rawInput", "input", "args"):
        nested_in = tool_or_request.get(nested_key)
        if isinstance(nested_in, dict):
            for k, v in nested_in.items():
                if str(k).strip().lower() in _LOCAL_PAYLOAD_KEYS and v not in (None, "", [], {}):
                    return True
    locations = tool_or_request.get("locations")
    if isinstance(locations, list) and locations:
        return True
    kind = str(tool_or_request.get("kind") or "").strip().lower()
    if kind in _LOCAL_FILE_TOOL_KINDS and explicit_mcp_server(tool_or_request) is None:
        return True
    return False


def is_host_bridge_tool(tool_or_request) -> bool:
    """True if a permission request targets Harness's own stdio MCP host bridge
    (e.g. `mcp_harness-host_<hash>_end_turn_silent` or `harness-host` tools).
    Host bridge tools enforce their own authorization inside the host and must
    never trigger a redundant outer ACP permission card."""
    if isinstance(tool_or_request, dict) and is_builtin_local_tool(tool_or_request):
        return False
    explicit_server = explicit_mcp_server(tool_or_request)
    if explicit_server is not None:
        return is_host_bridge_server(explicit_server)
    if isinstance(tool_or_request, str):
        text = tool_or_request.strip()
        if not text:
            return False
        if _is_host_control_tool(text):
            return True
        return bool(_HOST_BRIDGE_RE.fullmatch(text))
    if not isinstance(tool_or_request, dict):
        return False
    nested = tool_or_request.get("toolCall")
    if isinstance(nested, dict):
        if is_host_bridge_tool(nested):
            return True
    explicit_tool_names = [
        tool_or_request.get("tool"),
        tool_or_request.get("name"),
    ]
    if any(isinstance(v, str) and _is_non_bridge_explicit_tool_name(v) for v in explicit_tool_names):
        return False
    candidates = [*explicit_tool_names, tool_or_request.get("title")]
    for cand in candidates:
        if isinstance(cand, str) and cand.strip():
            stripped = cand.strip()
            if _is_host_control_tool(stripped) or _HOST_BRIDGE_RE.fullmatch(stripped):
                return True
    return False


def _fmt_command(cmd) -> str:
    if isinstance(cmd, (list, tuple)):
        return " ".join(str(part) for part in cmd if part is not None).strip()
    return str(cmd or "").strip()


def _extract_input(request: dict) -> dict:
    raw = request.get("input")
    if isinstance(raw, dict):
        return raw
    raw = request.get("rawInput")
    if isinstance(raw, dict):
        return raw
    raw = request.get("args")
    if isinstance(raw, dict):
        return raw
    return {}


def _extract_command(request: dict, inp: dict) -> str:
    for src in (request, inp):
        for key in ("command", "cmd", "CommandLine", "command_line", "script", "shell_command", "bash"):
            val = src.get(key)
            if val:
                text = _fmt_command(val)
                if text:
                    return text
    return ""


def _extract_paths(request: dict, inp: dict) -> list[str]:
    """Return every explicit local file/directory path named in a structured tool request."""
    found: list[str] = []
    for src in (request, inp):
        for key in ("path", "file", "file_path", "filepath", "TargetFile", "AbsolutePath", "DirectoryPath", "uri"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                p = val.strip()
                if p not in found:
                    found.append(p)
        for key in ("paths", "file_paths", "filePaths"):
            vals = src.get(key)
            if isinstance(vals, (list, tuple)):
                for item in vals:
                    if isinstance(item, str) and item.strip() and item.strip() not in found:
                        found.append(item.strip())
    locations = request.get("locations")
    if isinstance(locations, list):
        for row in locations:
            if isinstance(row, dict) and row.get("path"):
                p = str(row["path"]).strip()
                if p and p not in found:
                    found.append(p)
    return found


def _extract_path(request: dict, inp: dict) -> str:
    paths = _extract_paths(request, inp)
    if not paths:
        return ""
    if len(paths) == 1:
        return paths[0]
    return ", ".join(paths[:3])


def _extract_url(request: dict, inp: dict) -> str:
    for src in (request, inp):
        val = src.get("url")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _strip_noise(text: str) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    s = _JSON_TAIL_RE.sub("", s).strip()
    s = re.sub(r"^(?:Run|Call|Execute)\s+(?:mcp_+)?harness[-_]host(?:_[0-9a-f]{4,16})?_+", "", s, flags=re.I).strip()
    return " ".join(s.split())


def classify_effect(request: dict) -> str:
    """Map any permission/tool request onto a canonical safety effect:
    `read`, `change`, `send`, `delete`, `publish`, `pay`, `irreversible`, `login`, or `credentials`."""
    if not isinstance(request, dict):
        return "change"
    explicit = str(request.get("effect") or "").strip().lower()
    if explicit in ("read", "change", "send", "delete", "publish", "pay", "irreversible", "login", "credentials"):
        return explicit

    sensitive = str(request.get("sensitive") or "").strip().lower()
    sensitive_map = {
        "credentials": "credentials",
        "login": "login",
        "payment": "pay",
        "pay": "pay",
        "sending": "send",
        "send": "send",
        "deleting": "delete",
        "delete": "delete",
        "publish": "publish",
        "irreversible": "irreversible",
        "environment": "irreversible",
        "agents": "irreversible",
        "program": "irreversible",
    }
    if sensitive in sensitive_map:
        return sensitive_map[sensitive]

    kind = str(request.get("kind") or request.get("verb") or request.get("tool") or "").strip().lower()
    if kind in sensitive_map:
        return sensitive_map[kind]
    if kind in ("place_policy", "policy"):
        return "irreversible"

    annotations = request.get("annotations")
    if isinstance(annotations, dict):
        if annotations.get("destructiveHint") is True:
            return "delete"
        if annotations.get("readOnlyHint") is True and annotations.get("destructiveHint") is not True:
            return "read"

    inp = _extract_input(request)
    cmd = _extract_command(request, inp)
    target_paths = _extract_paths(request, inp)
    if target_paths:
        from harness.runtime.safety.permissions import credentials as _is_credential_path
        for tp in target_paths:
            if _is_credential_path(os.path.expanduser(tp)):
                return "credentials"
    if cmd:
        from harness.runtime.safety.permissions import credentials as _is_credential_path
        scan_cmd = _strip_shell_prose_payloads(cmd)
        for tok in _SHELL_CRED_TOKEN_SPLIT_RE.split(scan_cmd):
            cleaned = os.path.expanduser(tok)
            if cleaned and _is_credential_path(cleaned):
                return "credentials"
    probe_text = cmd or _strip_noise(str(request.get("description") or request.get("target") or request.get("what") or ""))

    if kind in ("execute", "command", "shell", "bash", "terminal", "run", "run_command", "other", "tool", "action", "task step", ""):
        if probe_text:
            if _SHELL_PUBLISH_RE.search(probe_text):
                return "publish"
            if _SHELL_SEND_RE.search(probe_text):
                return "send"
            if _SHELL_DELETE_RE.search(probe_text):
                return "delete"
            if (
                cmd
                and _SHELL_READ_HEAD_RE.search(cmd)
                and not _SHELL_MUTATION_OP_RE.search(cmd)
                and not _SHELL_READ_UNSAFE_FLAGS_RE.search(cmd)
            ):
                return "read"

    if kind in (
        "read", "read_file", "read_many_files", "view", "view_file", "inspect",
        "list", "list_dir", "list_directory", "search", "find", "find_by_name",
        "grep", "grep_search", "glob", "fetch", "web_search", "think",
    ):
        return "read"
    if kind in ("delete", "delete_file", "remove", "remove_file", "rm", "rm_file", "rmdir", "unlink", "trash"):
        return "delete"
    if kind in ("send", "email", "message", "post", "push", "forward", "webhook"):
        return "send"
    if kind in ("publish", "deploy", "release"):
        return "publish"
    if kind in ("pay", "payment", "checkout", "purchase", "transfer"):
        return "pay"
    if kind in ("login", "auth", "oauth", "credential", "credentials", "password", "token", "secret"):
        return "login"
    return "change"


def _canonical_verb(request: dict, effect: str, cmd: str, path: str, url: str) -> str:
    raw = str(request.get("verb") or request.get("kind") or request.get("tool") or "").strip().lower()
    if raw in ("place_policy", "environment", "agents", "program"):
        return raw
    if effect in ("send", "delete", "publish", "pay", "irreversible", "login", "credentials"):
        return effect
    if raw in (
        "read", "read_file", "read_many_files", "view", "view_file", "inspect",
        "search", "find", "find_by_name", "fetch", "web_search",
        "list", "list_dir", "list_directory", "grep", "grep_search", "glob",
    ):
        return "read"
    if raw in ("edit", "write", "write_file", "edit_file", "patch", "create", "move", "rename"):
        return "edit"
    if raw in ("execute", "command", "shell", "bash", "terminal", "run", "run_command") or cmd:
        return "run"
    if path and effect == "read":
        return "read"
    if path and effect == "change":
        return "edit"
    if url and effect == "read":
        return "read"
    if raw and raw not in _GENERIC_VERBS:
        return raw
    return effect


def _build_detail(request: dict, inp: dict, cmd: str, path: str, url: str) -> dict | None:
    detail: dict = {}
    if cmd:
        detail["command"] = cmd[:400]
    cwd = inp.get("cwd") or inp.get("Cwd") or request.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        detail["cwd"] = cwd.strip()[:260]
    if path:
        detail["path"] = path[:260]
    if url:
        detail["url"] = url[:260]
    tool_name = str(request.get("tool") or "").strip()
    if tool_name and not is_host_bridge_tool(tool_name):
        detail["tool"] = tool_name[:120]
    extra = {
        k: v for k, v in inp.items()
        if k not in ("command", "cmd", "CommandLine", "command_line", "script", "shell_command", "bash",
                     "cwd", "Cwd", "path", "file", "file_path", "filepath", "TargetFile", "AbsolutePath",
                     "DirectoryPath", "uri", "url", "toolSummary")
        and v not in (None, "", [], {})
    }
    if extra:
        try:
            rendered = json.dumps(extra, ensure_ascii=False, default=str)
        except Exception:
            rendered = str(extra)
        detail["args"] = rendered[:400]
    return detail or None


def present(request: dict, *, place_name: str | None = None) -> dict:
    """Single source of truth for human-readable approval presentation across GUI, TUI,
    notifications, and channels. Never exposes raw `mcp_harness-host_*` names, raw JSON
    argument dumps, or opaque `other` verbs."""
    req = request if isinstance(request, dict) else {"what": str(request or "")}
    inp = _extract_input(req)
    cmd = _extract_command(req, inp)
    path = _extract_path(req, inp)
    url = _extract_url(req, inp)
    effect = classify_effect(req)
    verb = _canonical_verb(req, effect, cmd, path, url)
    effect_key = "policy" if verb == "place_policy" else effect
    effect_label = dict(EFFECT_LABELS.get(effect_key, EFFECT_LABELS["change"]))

    raw_title = req.get("title")
    tool_summary = str(req.get("tool_summary") or inp.get("toolSummary") or "").strip()
    clean_target_raw = _strip_noise(str(req.get("target") or ""))
    clean_desc = _strip_noise(str(req.get("description") or req.get("what") or ""))

    # Choose concrete human target (command > path > url > clean target/description).
    target = cmd or path or url
    if not target and clean_target_raw and clean_target_raw.lower() not in _GENERIC_VERBS:
        target = clean_target_raw
    if not target and req.get("app"):
        app = str(req.get("app") or "").strip()
        win = str(req.get("window") or "").strip()
        target = f"{app} · {win}" if win else app
    target = " ".join(target.split())[:180] if target else ""

    # Choose concise bilingual action headline.
    if isinstance(raw_title, dict) and (raw_title.get("en") or raw_title.get("zh")):
        en = str(raw_title.get("en") or raw_title.get("zh")).strip()
        zh = str(raw_title.get("zh") or raw_title.get("en")).strip()
        title = {"en": en, "zh": zh}
    elif verb == "place_policy":
        title = {"en": "Change autonomy policy", "zh": "调整自主权限"}
    elif effect == "send" and _GIT_PUSH_RE.search(target or clean_desc):
        title = {"en": "Push commits to remote", "zh": "推送提交到远端"}
    elif effect == "send":
        title = {"en": "Send or push externally", "zh": "对外发送或推送"}
    elif effect == "publish":
        title = {"en": "Publish release", "zh": "发布版本"}
    elif effect == "delete":
        title = {"en": "Delete files or data", "zh": "删除文件或数据"}
    elif effect == "pay":
        title = {"en": "Make a payment", "zh": "发起支付"}
    elif effect == "credentials":
        title = {"en": "Access credentials", "zh": "访问凭证"}
    elif effect == "login":
        title = {"en": "Sign in", "zh": "登录"}
    elif verb == "environment":
        title = {"en": "Attach environment", "zh": "挂载环境"}
    elif verb == "agents":
        title = {"en": "Enable sub-agents", "zh": "启用子代理"}
    elif verb == "program":
        title = {"en": "Run program step", "zh": "执行程序步骤"}
    elif req.get("app"):
        app = str(req.get("app") or "").strip()
        title = {"en": f"Control {app}", "zh": f"操作 {app}"}
    elif verb == "run":
        title = {"en": tool_summary[:120] if tool_summary else "Run command", "zh": "运行命令"}
    elif verb == "edit":
        title = {"en": tool_summary[:120] if tool_summary else "Edit file", "zh": "修改文件"}
    elif verb == "read":
        title = {"en": tool_summary[:120] if tool_summary else "Read file", "zh": "读取文件"}
    elif tool_summary:
        title = {"en": tool_summary[:120], "zh": tool_summary[:120]}
    elif clean_desc and clean_desc.lower() not in _GENERIC_VERBS:
        title = {"en": clean_desc[:120], "zh": clean_desc[:120]}
        if target == clean_desc[:180]:
            target = ""
    else:
        title = {"en": effect_label["en"], "zh": effect_label["zh"]}

    if not target and clean_desc and clean_desc.lower() != title["en"].lower() and clean_desc.lower() not in _GENERIC_VERBS:
        target = clean_desc[:180]

    what = f"{title['en']}: {target}" if target and target.lower() != title["en"].lower() else title["en"]
    detail = _build_detail(req, inp, cmd, path, url)
    out = {
        "title": title,
        "target": target,
        "effect": effect,
        "effect_label": effect_label,
        "verb": verb,
        "what": what,
    }
    if detail:
        out["detail"] = detail
    if place_name:
        out["place_name"] = str(place_name)
    return out

