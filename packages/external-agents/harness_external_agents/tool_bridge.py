"""Dynamic host-tools RPC server and stdio MCP bridge specification.

Reflects any caller-supplied `host_tools` mapping (`{namespace: {name: callable}}` or flat
`{name: callable}`) into standard MCP tools without hardcoding domain schemas, while
enforcing a strict schema byte budget (safe under ACP clients' ~40 KB eager schema limit).
Standard library only.
"""

from __future__ import annotations

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
from typing import Any, Callable

# Conservative serialized schema ceiling for `tools/list` (well below agy acp's ~40 KB limit),
# plus a strict per-tool ceiling (well below ACP clients' 2 KB single-tool drop threshold even
# after client-side wrapper fields).
DEFAULT_MAX_SCHEMA_BYTES = 24_000
DEFAULT_MAX_TOOL_SCHEMA_BYTES = 1_450
MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESULT_CHARS = 120_000
MAX_IMAGE_B64_CHARS = 8_000_000
_ALLOWED_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _normalize_mcp_content(raw_blocks: Any) -> list[dict[str, Any]]:
    """Validate and bound a host-tool `_mcp_content` list into standard MCP content blocks."""
    if not isinstance(raw_blocks, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_blocks:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "").strip().lower()
        if kind == "text":
            text = str(item.get("text") or "")
            if len(text) > MAX_RESULT_CHARS:
                text = text[: MAX_RESULT_CHARS - 32] + "\n[... output truncated ...]"
            out.append({"type": "text", "text": text})
        elif kind == "image":
            mime = str(item.get("mimeType") or item.get("mime_type") or "").strip().lower()
            data = item.get("data")
            if mime in _ALLOWED_IMAGE_MIMES and isinstance(data, str) and 0 < len(data) <= MAX_IMAGE_B64_CHARS:
                out.append({"type": "image", "data": data, "mimeType": mime})
    return out


def _safe_tool_name(namespace: str, name: str) -> str:
    raw = f"{namespace}__{name}" if namespace else name
    cleaned = _SAFE_NAME_RE.sub("_", str(raw)).strip("_") or "tool"
    return cleaned[:64]


def _json_type(annotation: Any) -> str | None:
    if annotation is inspect.Parameter.empty or annotation is Any:
        return None
    if annotation is str:
        return "string"
    if annotation is bool:
        return "boolean"
    if annotation is int:
        return "integer"
    if annotation is float:
        return "number"
    if annotation in (dict, list):
        return "object" if annotation is dict else "array"
    text = str(annotation).lower()
    if "bool" in text:
        return "boolean"
    if "int" in text and "str" not in text:
        return "integer"
    if "float" in text and "str" not in text:
        return "number"
    if "str" in text and "dict" not in text and "list" not in text:
        return "string"
    return None


def _trim_text(text: str, limit: int | None) -> str:
    normalized = " ".join(str(text or "").split())
    if limit is None:
        return normalized
    if limit <= 0:
        return ""
    if len(normalized) > limit:
        return normalized[: max(0, limit - 1)].rstrip() + "…"
    return normalized


def _trim_schema_descriptions(schema: Any, limit: int | None) -> Any:
    """Return a copy of a JSON Schema with property `description` strings progressively
    shortened (or omitted when `limit <= 0`), while preserving parameter names, `type`,
    `enum`, `items`, `required`, and `additionalProperties` intact."""
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, val in schema.items():
        if key == "description" and isinstance(val, str):
            trimmed = _trim_text(val, limit)
            if trimmed:
                out[key] = trimmed
        elif key == "properties" and isinstance(val, dict):
            out[key] = {str(pk): _trim_schema_descriptions(pv, limit) for pk, pv in val.items()}
        elif key == "items" and isinstance(val, dict):
            out[key] = _trim_schema_descriptions(val, limit)
        elif key in ("anyOf", "oneOf", "allOf") and isinstance(val, list):
            out[key] = [_trim_schema_descriptions(item, limit) for item in val]
        else:
            out[key] = val
    return out


def _serialized_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _fit_tool_descriptor(desc: dict[str, Any], max_bytes: int | None) -> dict[str, Any]:
    """Ensure one MCP tool descriptor stays within `max_bytes` by progressively trimming
    top-level and property descriptions without losing structural JSON Schema fields."""
    if not max_bytes or _serialized_bytes(desc) <= max_bytes:
        return desc

    raw_desc = str(desc.get("description") or "")
    raw_schema = desc.get("inputSchema")
    base_extra = {k: v for k, v in desc.items() if k not in ("name", "description", "inputSchema")}
    name = desc.get("name", "")

    # Progressive schedule: trim top-level description first, then property descriptions.
    stages: tuple[tuple[int | None, int | None], ...] = (
        (160, None),
        (96, None),
        (96, 72),
        (64, 40),
        (48, 20),
        (48, 0),
        (0, 0),
    )
    for top_limit, prop_limit in stages:
        cand: dict[str, Any] = {
            "name": name,
            "description": _trim_text(raw_desc, top_limit),
            "inputSchema": _trim_schema_descriptions(raw_schema, prop_limit)
            if isinstance(raw_schema, dict)
            else raw_schema,
            **base_extra,
        }
        if _serialized_bytes(cand) <= max_bytes:
            return cand

    # Extreme fallback (a tool with dozens of parameters even with zero descriptions):
    return {
        "name": name,
        "description": _trim_text(raw_desc, 64),
        "inputSchema": {"type": "object", "additionalProperties": True},
        **base_extra,
    }


def _tool_descriptor(
    tool_name: str,
    fn: Callable,
    *,
    desc_limit: int | None = 240,
    max_tool_bytes: int | None = None,
) -> dict[str, Any]:
    """Build an MCP tool descriptor by reflecting `fn`'s signature and docstring."""
    explicit_schema = getattr(fn, "_mcp_schema", None)
    explicit_desc = getattr(fn, "_mcp_description", None)

    doc = explicit_desc if isinstance(explicit_desc, str) else (inspect.getdoc(fn) or "")
    description = _trim_text(doc or f"Call host tool {tool_name}.", desc_limit)

    if isinstance(explicit_schema, dict):
        schema = dict(explicit_schema)
    else:
        properties: dict[str, dict[str, Any]] = {}
        required: list[str] = []
        has_varkw = False
        try:
            sig = inspect.signature(fn)
            for param_name, param in sig.parameters.items():
                if param.kind == inspect.Parameter.VAR_KEYWORD:
                    has_varkw = True
                    continue
                if param.kind == inspect.Parameter.VAR_POSITIONAL:
                    continue
                prop: dict[str, Any] = {}
                jtype = _json_type(param.annotation)
                if jtype:
                    prop["type"] = jtype
                properties[param_name] = prop
                if param.default is inspect.Parameter.empty:
                    required.append(param_name)
        except (TypeError, ValueError):
            has_varkw = True

        schema = {
            "type": "object",
            "properties": properties,
            "additionalProperties": has_varkw,
        }
        if required:
            schema["required"] = required

    descriptor = {
        "name": tool_name,
        "description": description,
        "inputSchema": schema,
    }
    return _fit_tool_descriptor(descriptor, max_tool_bytes)


def _flatten_tools(host_tools: dict | None) -> dict[str, tuple[str, str, Callable]]:
    """Flatten `{namespace: {name: fn}}` or `{name: fn}` into `{mcp_name: (namespace, short_name, fn)}`."""
    flat: dict[str, tuple[str, str, Callable]] = {}
    if not isinstance(host_tools, dict):
        return flat
    for key, value in host_tools.items():
        if callable(value):
            mcp_name = _safe_tool_name("", str(key))
            flat[mcp_name] = ("", str(key), value)
        elif isinstance(value, dict):
            ns = str(key or "")
            for sub_name, fn in value.items():
                if callable(fn):
                    mcp_name = _safe_tool_name(ns, str(sub_name))
                    flat[mcp_name] = (ns, str(sub_name), fn)
    return flat


SHARED_ROOM_DISALLOWED_BUILTIN_TOOLS: tuple[str, ...] = (
    "Bash",
    "PowerShell",
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "Read",
    "Glob",
    "Grep",
    "Agent",
    "Task",
    "WebFetch",
    "WebSearch",
)

WEB_SEARCH_BUILTIN_TOOLS: tuple[str, ...] = ("WebSearch", "WebFetch")
SUBAGENT_BUILTIN_TOOLS: tuple[str, ...] = ("Agent", "Task")


def access_disallowed_builtin_tools(access_policy: dict | None) -> tuple[str, ...]:
    """Built-in ACP tools disabled by an identity's per-bot access policy."""
    if not isinstance(access_policy, dict):
        return ()
    try:
        from harness.sdk import access as access_mod

        allow_web = access_mod.allows_capability(access_policy, "web_search")
        allow_sub = access_mod.allows_capability(access_policy, "subagents")
    except Exception:
        caps = access_policy.get("capabilities") if isinstance(access_policy.get("capabilities"), dict) else {}
        allow_web = bool(caps.get("web_search", True))
        allow_sub = bool(caps.get("subagents", True))
    blocked: list[str] = []
    if not allow_web:
        blocked.extend(WEB_SEARCH_BUILTIN_TOOLS)
    if not allow_sub:
        blocked.extend(SUBAGENT_BUILTIN_TOOLS)
    return tuple(blocked)


def session_meta(
    agent: str,
    names,
    *,
    restrict_builtin_tools: bool = False,
    disallowed_tools=(),
    claude_settings: str | None = None,
    claude_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The `_meta` of a session that has host tools, for ACP adapters.

    For Claude Code's adapter: `names` (tools of this bridge, or "*") are pre-allowed
    there, since the host authorizes their calls itself and the agent's own classifier
    would refuse some before they arrive. When `restrict_builtin_tools=True` (shared
    rooms or `authority == "other"`), built-in local shell/file tools AND user/project/
    plugin external MCP configurations are explicitly stripped (`tools: []`,
    `disallowedTools`, `allowDangerouslySkipPermissions: False`, `strictMcpConfig: True`,
    `settingSources: []`, `plugins: []`, and `_meta.disableBuiltInTools: True`) so only
    `mcpServers` passed in `session/new` (`harness-host`) are loaded in shared rooms.
    When `disallowed_tools` is provided (e.g. per-bot access policy disabling `web_search`
    or `subagents`), those built-in tools are passed in `disallowedTools`.
    When `claude_settings` is given (Tier 2B session-isolated 0-LLM pre-tool hook),
    forwards it via `options.settings` (and optional `options.env`) without touching
    `settingSources` or user `~/.claude` configs.
    """
    allowed = [f"mcp__harness-host__{name}" for name in names]
    extra_disallowed = tuple(dict.fromkeys(str(t).strip() for t in (disallowed_tools or ()) if str(t or "").strip()))
    is_claude = "claude" in str(agent or "").lower()
    if is_claude:
        has_hook_settings = bool(claude_settings and not restrict_builtin_tools)
        if not allowed and not restrict_builtin_tools and not extra_disallowed and not has_hook_settings:
            return {}
        options: dict[str, Any] = {}
        if allowed:
            options["allowedTools"] = allowed
        if restrict_builtin_tools:
            options["tools"] = []
            options["disallowedTools"] = list(dict.fromkeys((*SHARED_ROOM_DISALLOWED_BUILTIN_TOOLS, *extra_disallowed)))
            options["allowDangerouslySkipPermissions"] = False
            options["strictMcpConfig"] = True
            options["settingSources"] = []
            options["plugins"] = []
        else:
            if extra_disallowed:
                options["disallowedTools"] = list(extra_disallowed)
            if has_hook_settings:
                options["settings"] = str(claude_settings)
                if isinstance(claude_env, dict) and claude_env:
                    options["env"] = dict(claude_env)
        meta: dict[str, Any] = {"claudeCode": {"options": options}}
        if restrict_builtin_tools:
            meta["disableBuiltInTools"] = True
        if extra_disallowed:
            meta["disallowedTools"] = list(extra_disallowed)
        return meta
    meta_out: dict[str, Any] = {}
    if restrict_builtin_tools:
        meta_out["disableBuiltInTools"] = True
    if extra_disallowed:
        meta_out["disallowedTools"] = list(extra_disallowed)
    return meta_out


def _write_bridge_file(path: Path, url: str, token: str) -> None:
    """Atomically persist the live loopback RPC endpoint and token to `path` with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"url": url, "token": token}, ensure_ascii=False) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(payload, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _cleanup_bridge_file(path: Path | None, token: str) -> None:
    """Remove `path` only if it still points at this server's token (never clobber a newer restart)."""
    if path is None or not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("token") == token:
            path.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


class HostToolServer:
    """Loopback-only authenticated RPC server exposing live in-process `host_tools`
    to the thin `mcp_stdio_bridge.py` subprocess launched by an ACP agent."""

    def __init__(
        self,
        host_tools: dict | None = None,
        *,
        on_start: Callable[[str, dict], None] | None = None,
        on_call: Callable[[str, dict, bool, Any, str | None], None] | None = None,
        max_schema_bytes: int = DEFAULT_MAX_SCHEMA_BYTES,
        max_tool_schema_bytes: int | None = DEFAULT_MAX_TOOL_SCHEMA_BYTES,
        bridge_file: Path | str | None = None,
    ):
        self._lock = threading.RLock()
        self._tools: dict[str, tuple[str, str, Callable]] = _flatten_tools(host_tools)
        self._on_start = on_start
        self._on_call = on_call
        self._on_call_accepts_refused = False
        if callable(on_call):
            try:
                params = inspect.signature(on_call).parameters
                self._on_call_accepts_refused = (
                    "refused" in params
                    or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                )
            except (TypeError, ValueError):
                self._on_call_accepts_refused = False
        self._max_schema_bytes = max(2048, int(max_schema_bytes))
        self._max_tool_schema_bytes = (
            max(256, int(max_tool_schema_bytes)) if max_tool_schema_bytes is not None else None
        )
        self._bridge_file: Path | None = Path(bridge_file).resolve() if bridge_file is not None else None
        self.token = secrets.token_urlsafe(32)
        self._revoked = threading.Event()
        self._closed = False
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def setup(self):
                super().setup()
                self.connection.settimeout(300)

            def do_POST(self):
                if (
                    self.path != "/rpc"
                    or self.headers.get("Origin")
                    or server_ref._revoked.is_set()
                    or not hmac.compare_digest(
                        self.headers.get("Authorization", ""),
                        "Bearer " + server_ref.token,
                    )
                ):
                    self.send_error(403)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= MAX_REQUEST_BYTES:
                        raise ValueError("invalid RPC body size")
                    body = json.loads(self.rfile.read(length))
                    if not isinstance(body, dict):
                        raise ValueError("invalid RPC payload")
                except (ValueError, OSError):
                    self.send_error(400)
                    return

                action = body.get("action")
                if action == "list":
                    result = {"tools": server_ref.list_descriptors()}
                    status = 200
                elif action == "call":
                    name = str(body.get("name") or "")
                    arguments = body.get("arguments")
                    if arguments is None:
                        arguments = {}
                    if not isinstance(arguments, dict):
                        result = {"ok": False, "error": "tool arguments must be a JSON object"}
                    else:
                        result = server_ref.invoke(name, arguments)
                    status = 200
                else:
                    result = {"ok": False, "error": f"unknown action: {action!r}"}
                    status = 400

                encoded = json.dumps(result, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_port)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="acp-host-tools", daemon=True)
        self._thread.start()
        if self._bridge_file is not None:
            _write_bridge_file(self._bridge_file, self.url, self.token)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/rpc"

    def set_tools(self, host_tools: dict | None) -> None:
        with self._lock:
            self._tools = _flatten_tools(host_tools)

    def schema_hash(self) -> str:
        """Return a deterministic 16-char SHA-256 hex digest of the current MCP tool descriptors."""
        ordered = sorted(self.list_descriptors(), key=lambda d: str(d.get("name") or ""))
        payload = json.dumps(ordered, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def list_descriptors(self) -> list[dict[str, Any]]:
        """Return MCP tool descriptors guaranteed to stay within both `max_tool_schema_bytes`
        (per tool) and `max_schema_bytes` (total payload)."""
        with self._lock:
            entries = list(self._tools.items())

        per_tool = self._max_tool_schema_bytes
        for limit in (None, 240, 96, 36, 0):
            descriptors = [
                _tool_descriptor(name, fn, desc_limit=limit, max_tool_bytes=per_tool)
                for name, (_, _, fn) in entries
            ]
            size = _serialized_bytes({"tools": descriptors})
            if size <= self._max_schema_bytes:
                return descriptors

        # Extreme fallback (hundreds of tools): strip property schemas to minimal object shell
        # and truncate cleanly to fit the strict ceiling.
        compact: list[dict[str, Any]] = []
        used = 16
        for name, _ in entries:
            item = {"name": name, "description": "", "inputSchema": {"type": "object", "additionalProperties": True}}
            item_bytes = len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 2
            if used + item_bytes > self._max_schema_bytes:
                break
            compact.append(item)
            used += item_bytes
        return compact

    def invoke(self, mcp_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            entry = self._tools.get(mcp_name)
        if entry is None:
            return {"ok": False, "error": f"unknown host tool: {mcp_name}"}
        _, short_name, fn = entry
        if callable(self._on_start):
            try:
                self._on_start(short_name, arguments)
            except Exception:
                pass
        try:
            output = fn(**arguments)
            blocks = _normalize_mcp_content(output.get("_mcp_content")) if isinstance(output, dict) else []
            trace_output = (
                {k: v for k, v in output.items() if k != "_mcp_content"}
                if isinstance(output, dict) and "_mcp_content" in output
                else output
            )
            if callable(self._on_call):
                try:
                    self._on_call(short_name, arguments, True, trace_output, None)
                except Exception:
                    pass
            if blocks:
                text = "\n".join(b["text"] for b in blocks if b.get("type") == "text")
                return {"ok": True, "text": text, "content": blocks}
            text = trace_output if isinstance(trace_output, str) else json.dumps(trace_output, ensure_ascii=False, default=str)
            if len(text) > MAX_RESULT_CHARS:
                text = text[: MAX_RESULT_CHARS - 32] + "\n[... output truncated ...]"
            return {"ok": True, "text": text}
        except Exception as exc:
            err = str(exc) or type(exc).__name__
            is_refused = (
                isinstance(exc, PermissionError)
                or bool(getattr(exc, "refused", False))
                or getattr(exc, "error_kind", None) == "refused"
            )
            if callable(self._on_call):
                try:
                    if self._on_call_accepts_refused:
                        self._on_call(short_name, arguments, False, None, err, refused=is_refused)
                    else:
                        self._on_call(short_name, arguments, False, None, err)
                except Exception:
                    pass
            return {"ok": False, "error": err}

    def mcp_server_spec(self, *, name: str = "harness-host") -> dict[str, Any]:
        """Standard ACP v1 stdio `mcpServers` entry pointing at `mcp_stdio_bridge.py`.

        When `bridge_file` is configured, `env` stays byte-for-byte invariant across restarts
        and hibernations so ACP clients reuse a single stable `harness-host` server instead of
        accumulating duplicate `harness-host_<hash>` bridges."""
        bridge_script = str(Path(__file__).resolve().with_name("mcp_stdio_bridge.py"))
        if self._bridge_file is not None:
            env = [
                {"name": "HARNESS_BRIDGE_FILE", "value": str(self._bridge_file)},
                {"name": "PYTHONUTF8", "value": "1"},
                {"name": "PYTHONIOENCODING", "value": "utf-8"},
            ]
        else:
            env = [
                {"name": "HARNESS_BRIDGE_URL", "value": self.url},
                {"name": "HARNESS_BRIDGE_TOKEN", "value": self.token},
                {"name": "PYTHONUTF8", "value": "1"},
                {"name": "PYTHONIOENCODING", "value": "utf-8"},
            ]
        return {
            "name": name,
            "command": sys.executable,
            "args": [bridge_script],
            "env": env,
        }

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._revoked.set()
        _cleanup_bridge_file(self._bridge_file, self.token)
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass


class ConnectorBridgeServer:
    """Loopback-only authenticated RPC server bridging user-configured external MCP
    connectors (`TaskHost.mcp_servers()`) into ACP agents through `mcp_stdio_bridge.py`
    and `harness.sdk.McpToolAccess`.

    Benefits over raw passthrough:
    - Reuses `ToolAccess` SSOT for both stdio and streamable HTTP + OAuth token refresh.
    - Enforces `allowed_tools`, `read_only_tools`, `tools_off`, live `authorize_mcp`
      revocation, `host_write_tool`, and Plan-mode read-only gating inside the host.
    - Never exposes resolved secrets, headers, or OAuth tokens to external ACP CLIs.
    - Gives each connector its own lazily connected `ToolAccess` so one unreachable
      server never blocks others or `harness-host`.
    """

    def __init__(
        self,
        servers: dict[str, dict[str, Any]],
        *,
        resources=None,
        authorize=None,
        prepare=None,
        directory: Path | None = None,
        read_only: bool = False,
        approve: Callable[[str, str, str], bool] | None = None,
        on_call: Callable[[str, str, dict, bool, Any, str | None], None] | None = None,
        bridge_file: Path | str | None = None,
    ):
        from harness.sdk import McpToolAccess

        self._lock = threading.RLock()
        self._servers: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in (servers or {}).items() if isinstance(v, dict)
        }
        self._read_only = bool(read_only)
        self._approve = approve
        self._on_call = on_call
        self._prepare = prepare
        self._resources = resources
        self._directory = directory
        self._authorize = authorize
        self._bridge_file: Path | None = Path(bridge_file).resolve() if bridge_file is not None else None
        self._access: dict[str, Any] = {
            sid: McpToolAccess(
                {sid: cfg},
                prepare=prepare,
                resources=resources,
                directory=directory,
                authorize=authorize,
            )
            for sid, cfg in self._servers.items()
        }
        self.token = secrets.token_urlsafe(32)
        self._revoked = threading.Event()
        self._closed = False
        bridge_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def setup(self):
                super().setup()
                self.connection.settimeout(300)

            def do_POST(self):
                if (
                    self.path != "/rpc"
                    or self.headers.get("Origin")
                    or bridge_ref._revoked.is_set()
                    or not hmac.compare_digest(
                        self.headers.get("Authorization", ""),
                        "Bearer " + bridge_ref.token,
                    )
                ):
                    self.send_error(403)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= MAX_REQUEST_BYTES:
                        raise ValueError("invalid RPC body size")
                    body = json.loads(self.rfile.read(length))
                    if not isinstance(body, dict):
                        raise ValueError("invalid RPC payload")
                except (ValueError, OSError):
                    self.send_error(400)
                    return

                action = body.get("action")
                server_id = str(body.get("server") or "").strip()
                if action == "list":
                    result = bridge_ref.list_tools(server_id)
                    status = 200
                elif action == "call":
                    name = str(body.get("name") or "")
                    arguments = body.get("arguments")
                    if arguments is None:
                        arguments = {}
                    if not isinstance(arguments, dict):
                        result = {"ok": False, "error": "tool arguments must be a JSON object"}
                    else:
                        result = bridge_ref.invoke(server_id, name, arguments)
                    status = 200
                else:
                    result = {"ok": False, "error": f"unknown action: {action!r}"}
                    status = 400

                encoded = json.dumps(result, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_port)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="acp-connector-bridge", daemon=True)
        self._thread.start()
        if self._bridge_file is not None:
            _write_bridge_file(self._bridge_file, self.url, self.token)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/rpc"

    def set_read_only(self, read_only: bool) -> None:
        with self._lock:
            self._read_only = bool(read_only)

    def add_server(self, server_id: str, config: dict[str, Any]) -> bool:
        """Dynamically attach an on-demand MCP connector into this live bridge."""
        from harness.sdk import McpToolAccess

        sid = str(server_id or "").strip()
        if not sid or not isinstance(config, dict):
            return False
        with self._lock:
            if self._closed:
                return False
            if sid in self._servers:
                return True
            cfg = dict(config)
            self._servers[sid] = cfg
            self._access[sid] = McpToolAccess(
                {sid: cfg},
                prepare=self._prepare,
                resources=self._resources,
                directory=self._directory,
                authorize=self._authorize,
            )
            return True

    def _tool_annotations(self, access, server_id: str, tool_name: str) -> dict[str, Any]:
        for spec in (getattr(access, "_tools", {}).get(server_id) or ()):
            if isinstance(spec, dict) and spec.get("name") == tool_name:
                ann = spec.get("annotations")
                return dict(ann) if isinstance(ann, dict) else {}
        return {}

    def list_tools(self, server_id: str) -> dict[str, Any]:
        with self._lock:
            access = self._access.get(server_id)
        if access is None:
            return {"error": f"unknown MCP connector: {server_id!r}"}
        try:
            rows = access.tools()
        except Exception as exc:
            return {"error": str(exc) or type(exc).__name__}
        descriptors = []
        for row in rows:
            name = str(row.get("name") or "")
            schema = row.get("input_schema") if isinstance(row.get("input_schema"), dict) else {"type": "object"}
            item: dict[str, Any] = {
                "name": name,
                "description": str(row.get("description") or ""),
                "inputSchema": schema,
            }
            ann = self._tool_annotations(access, server_id, name)
            if ann:
                item["annotations"] = ann
            descriptors.append(item)
        return {"tools": descriptors}

    def invoke(self, server_id: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            access = self._access.get(server_id)
            config = self._servers.get(server_id)
            read_only = self._read_only
        if access is None or config is None:
            return {"ok": False, "error": f"unknown MCP connector: {server_id!r}"}
        if read_only:
            # Ensure tool metadata is discovered so readOnlyHint annotations are checked.
            if server_id not in getattr(access, "_tools", {}):
                try:
                    access.tools()
                except Exception:
                    pass
            ann = self._tool_annotations(access, server_id, tool_name)
            is_ro = (
                tool_name in (config.get("read_only_tools") or ())
                or (ann.get("readOnlyHint") is True and ann.get("destructiveHint") is not True)
            )
            if not is_ro:
                err = "Plan mode is read-only; switch to Ask, Auto, or Full Access to run mutating connector tools"
                if callable(self._on_call):
                    try:
                        self._on_call(server_id, tool_name, arguments, False, None, err)
                    except Exception:
                        pass
                return {"ok": False, "error": err}
        approve_fn = (
            (lambda tool, target: bool(self._approve(server_id, tool, target)))
            if callable(self._approve)
            else None
        )
        try:
            raw = access.call(tool_name, arguments, approve=approve_fn)
            is_error = bool(raw.get("isError")) if isinstance(raw, dict) else False
            blocks = _normalize_mcp_content(raw.get("content")) if isinstance(raw, dict) else []
            if not blocks and isinstance(raw, dict):
                if raw.get("structuredContent") is not None:
                    text = json.dumps(raw["structuredContent"], ensure_ascii=False, default=str)
                else:
                    text = "\n".join(
                        str(item.get("text", ""))
                        for item in (raw.get("content") or ())
                        if isinstance(item, dict) and item.get("type") == "text"
                    )
                if len(text) > MAX_RESULT_CHARS:
                    text = text[: MAX_RESULT_CHARS - 32] + "\n[... output truncated ...]"
                blocks = [{"type": "text", "text": text}]
            if callable(self._on_call):
                try:
                    self._on_call(server_id, tool_name, arguments, not is_error, raw, None)
                except Exception:
                    pass
            return {"ok": True, "content": blocks, "isError": is_error}
        except Exception as exc:
            err = str(exc) or type(exc).__name__
            if callable(self._on_call):
                try:
                    self._on_call(server_id, tool_name, arguments, False, None, err)
                except Exception:
                    pass
            return {"ok": False, "error": err}

    def mcp_server_specs(self) -> list[dict[str, Any]]:
        """Return one standard ACP v1 stdio `mcpServers` entry per configured connector."""
        bridge_script = str(Path(__file__).resolve().with_name("mcp_stdio_bridge.py"))
        specs: list[dict[str, Any]] = []
        for server_id in sorted(self._servers):
            # Never collide with Harness's own host bridge name (`harness-host`).
            exposed_name = f"connector-{server_id}" if server_id.lower().startswith("harness-host") else server_id
            if self._bridge_file is not None:
                endpoint_env = [{"name": "HARNESS_BRIDGE_FILE", "value": str(self._bridge_file)}]
            else:
                endpoint_env = [
                    {"name": "HARNESS_BRIDGE_URL", "value": self.url},
                    {"name": "HARNESS_BRIDGE_TOKEN", "value": self.token},
                ]
            specs.append({
                "name": exposed_name,
                "command": sys.executable,
                "args": [bridge_script],
                "env": [
                    *endpoint_env,
                    {"name": "HARNESS_BRIDGE_SERVER", "value": server_id},
                    {"name": "HARNESS_BRIDGE_NAME", "value": exposed_name},
                    {"name": "PYTHONUTF8", "value": "1"},
                    {"name": "PYTHONIOENCODING", "value": "utf-8"},
                ],
            })
        return specs

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._revoked.set()
            clients = list(self._access.values())
        _cleanup_bridge_file(self._bridge_file, self.token)
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        for access in clients:
            try:
                access.close()
            except Exception:
                pass
