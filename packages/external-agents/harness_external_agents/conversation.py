"""Native thin-client ACP conversation runner (`AcpConversationRun`).

Drives an unmodified local ACP v1 agent binary (e.g. `agy acp`, `claude-acp`, `codex-acp`)
as a first-class interactive conversation runner implementing the same contract `TaskRun`
exposes to `Session` and `TaskHost.build_conversation`:

- Zero intrusion into the ACP agent: no `--include-default-customizations=false`, no
  `disableBuiltInTools`, no `systemPrompt` override, no `ROLE` wrapper, and native
  `tool_call` updates run uninterrupted and project to standard `span_start` /
  `execution_event` / `span_end` trace records.
- 100% orthogonal to higher-level orchestration (behavior trees, memory policies, spaces):
  whatever `host_tools` callables the host assigns are dynamically reflected through a
  loopback-authenticated stdio MCP bridge (`HostToolServer` + `mcp_stdio_bridge.py`).
- Reuses `SharedAcpPeer` across conversations and persists 1:1 `backend_session` handles
  in `conversation.json`, calling standard ACP `session/close` on idle hibernate and
  `session/resume` / `session/load` on wake.

Standard library only.
"""

from __future__ import annotations

from base64 import b64encode
import json
import mimetypes
import os
from pathlib import Path
from queue import Empty, Queue
import re
import tempfile
import threading
import time
import tomllib
from types import SimpleNamespace
from typing import Any

from harness.sdk import Trace, approval, atomic_write, may_be_silent_done_prefix, parse_silent_done, strip_clock_header

from .acp import AcpError, explicit_acp_mcp_server, format_acp_notice, is_acp_host_bridge_tool
from .acp_runtime import (
    PEERS,
    SharedAcpPeer,
    SharedPeerPool,
    apply_claude_model_env,
    claude_launch_model,
    configure_session,
    extract_context_window,
    extract_model_and_effort,
    merge_session_meta,
    resume_method,
    system_prompt_channel,
    system_prompt_session_fields,
)
from .bt_hook import BTHookSessionConfig, detect_hook_vendor
from .codex_config import (
    apply_codex_binary_path,
    apply_codex_instructions_budget,
    effective_codex_project_doc_max_bytes,
    is_codex_agent,
    resolve_codex_binary_path,
    resolve_codex_home,
    resolve_harness_instructions_max_bytes,
)
from .tool_bridge import (
    ConnectorBridgeServer,
    HostToolServer,
    access_disallowed_builtin_tools,
    session_meta,
)

CONVERSATION_FILE = "conversation.json"
MAX_INLINE_ATTACHMENT_BYTES = 4 * 1024 * 1024
# Never map non-owner (`authority == "other"`) or shared-room sessions into a vendor "plan"
# workflow mode (e.g. Claude Code's plan mode) or permissive mode (`auto`/`full`/`yolo`).
# Select the strictest non-plan asking/read-only mode advertised by the ACP adapter
# (`read-only` on Codex ACP, `ask` where offered, `default` on AGY & Claude Code ACP).
RESTRICTED_MODES = ("read-only", "readonly", "ask", "default")
_DANGEROUS_SKIP_FLAGS = frozenset({
    "--dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox",
    "--yolo",
})
_CODEX_RESTRICTED_STRIP_KEYS = (
    "mcp_servers",
    "apps",
    "plugins",
    "approval_policy",
    "sandbox_mode",
    "sandbox_workspace_write",
    "web_search",
    "projects",
    "shell_environment_policy",
    "default_permissions",
    "permissions",
)
_CODEX_RESTRICTED_DISABLED_FEATURES = (
    "apps",
    "plugins",
    "shell_tool",
    "unified_exec",
)
# Host bridge tools allowed during non-owner (`authority == "other"`) shared-space turns.
# Each enforces its own non-owner / chat-scoped boundaries inside the host (e.g. chat-only
# memory, no room creation, in-chat verbs only). Privileged host tools (place_policy,
# tree_evolve, learn_skill, norm, persona, state, etc.) and all local/external tools remain
# blocked at the ACP permission boundary.
OTHER_AUTHORITY_HOST_TOOLS = frozenset({
    "end_turn_silent",
    "life__send",
    "life__react",
    "life__set_presence",
    "life__commons",
    "life__act",
    "life__remember",
    "life__forget",
    "life__recall",
    "life__intend",
})
_OTHER_AUTHORITY_HOST_TOOL_RE = re.compile(
    r"(?:^|[^a-z0-9]|_)(" + "|".join(re.escape(n) for n in sorted(OTHER_AUTHORITY_HOST_TOOLS)) + r")(?:$|[^a-z0-9_])",
    re.I,
)
# Strictly read-only host tools allowed inside an isolated WorkerRun (zero identity write authority).
WORKER_HOST_TOOLS = frozenset({
    "end_turn_silent",
    "life__recall",
    "life__state",
    "life__read_skill",
})
_WORKER_HOST_TOOL_RE = re.compile(
    r"(?:^|[^a-z0-9]|_)(" + "|".join(re.escape(n) for n in sorted(WORKER_HOST_TOOLS)) + r")(?:$|[^a-z0-9_])",
    re.I,
)


_strip_clock_header = strip_clock_header


def _parse_pos_int(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return int(value)
    return None


def _parse_nonneg_int(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return int(value)
    return None


def _format_permission_description(tool: dict) -> str:
    presented = approval.present(tool)
    return presented["what"]


_GENERIC_TOOL_TITLES = frozenset({
    "run", "execute", "command", "shell", "bash", "terminal", "run_command", "start",
    "read", "read_file", "edit", "edit_file", "write", "write_file", "delete",
    "search", "web_search", "fetch", "tool", "mcp",
})


def _meaningful_title(raw) -> str:
    text = " ".join(str(raw or "").split()).strip()
    if not text or text.lower() in _GENERIC_TOOL_TITLES:
        return ""
    return text[:300]


def _normalize_tool_skill(update: dict) -> str:
    """Map an ACP `tool_call` update onto the concise skill labels `Life.task_rows` renders."""
    kind = str(update.get("kind") or "").strip().lower()
    title = str(update.get("title") or "").strip()
    if kind in ("read", "read_file"):
        return "read"
    if kind in ("edit", "write", "write_file", "edit_file", "delete"):
        return "edit"
    if kind in ("execute", "command", "terminal", "shell", "bash"):
        return "run"
    if kind in ("search", "fetch", "web_search"):
        return "search"
    return title or kind or "tool"


def _extract_canonical_input(raw: dict) -> dict:
    """Normalize common ACP / vendor tool-input keys onto canonical Harness skill fields."""
    out = dict(raw)
    sources = [raw]
    for nested_key in ("arguments", "Arguments", "args", "input", "parameters"):
        nested = raw.get(nested_key)
        if isinstance(nested, dict):
            sources.append(nested)

    def _pick(*keys: str):
        for src in sources:
            for k in keys:
                v = src.get(k)
                if v is None:
                    continue
                if isinstance(v, str) and not v.strip():
                    continue
                if isinstance(v, (list, tuple)) and not v:
                    continue
                return v
        return None

    if not out.get("command"):
        cmd = _pick("command", "cmd", "CommandLine", "command_line", "cmd_line", "script", "shell_command", "bash")
        if cmd is not None:
            out["command"] = cmd
    if not out.get("cwd"):
        cwd = _pick("cwd", "Cwd", "workdir", "working_directory")
        if cwd is not None:
            out["cwd"] = str(cwd)
    if not out.get("path"):
        path = _pick("path", "file", "file_path", "filepath", "Path", "TargetFile", "AbsolutePath", "SearchPath", "DirectoryPath", "uri")
        if path is not None:
            text = str(path).strip()
            if text.lower().startswith("file://"):
                from urllib.parse import unquote
                text = unquote(text[7:])
                if len(text) >= 3 and text[0] == "/" and text[2] == ":":
                    text = text[1:]
            if text:
                out["path"] = text
    if not out.get("query"):
        q = _pick("query", "Query", "q", "pattern", "Pattern", "search_term", "regex")
        if q is not None:
            out["query"] = str(q)
    if not out.get("url"):
        u = _pick("url", "Url")
        if u is not None:
            out["url"] = str(u)
    if "start_line" not in out:
        sl = _pick("start_line", "StartLine")
        if sl is not None:
            out["start_line"] = sl
    if "end_line" not in out:
        el = _pick("end_line", "EndLine")
        if el is not None:
            out["end_line"] = el
    return out


def _tool_args_from_update(update: dict, *, skill: str = "") -> dict:
    raw = update.get("rawInput")
    if isinstance(raw, dict):
        args = _extract_canonical_input(raw)
    elif isinstance(raw, str) and raw.strip():
        args = {"command": raw.strip()}
    else:
        args = {}
    locations = update.get("locations")
    if isinstance(locations, list) and locations and not args.get("path"):
        first = locations[0]
        if isinstance(first, dict) and first.get("path"):
            args["path"] = str(first["path"])
    title = _meaningful_title(update.get("title"))
    if title:
        args.setdefault("title", title)
        if skill == "run" and not args.get("command"):
            stripped = title
            for prefix in ("Run ", "run ", "Execute ", "execute ", "$ "):
                if stripped.startswith(prefix):
                    stripped = stripped[len(prefix):].strip()
                    break
            if stripped and stripped.lower() not in _GENERIC_TOOL_TITLES:
                args["title"] = stripped[:300]
        elif skill in ("read", "edit") and not args.get("path"):
            stripped = title
            for prefix in ("Read ", "read ", "Edit ", "edit ", "Write ", "write ", "Create ", "create ", "Delete ", "delete "):
                if stripped.startswith(prefix):
                    stripped = stripped[len(prefix):].strip()
                    break
            if stripped and stripped.lower() not in _GENERIC_TOOL_TITLES:
                args["title"] = stripped[:300]
    return args


def _tool_result_from_update(update: dict, *, skill: str = "") -> dict:
    raw = update.get("rawOutput")
    if isinstance(raw, dict):
        out = dict(raw)
        if skill == "run":
            if "exit_code" not in out and out.get("exitCode") is not None:
                out["exit_code"] = out["exitCode"]
            if "output" not in out:
                parts = [str(out[k]) for k in ("stdout", "stderr", "text") if isinstance(out.get(k), str) and out.get(k)]
                if parts:
                    out["output"] = "\n".join(parts)[:4000]
        return out
    if isinstance(raw, str) and raw.strip():
        key = "output" if skill == "run" else "text"
        return {key: raw.strip()[:4000]}
    content = update.get("content")
    if isinstance(content, list):
        texts = []
        for item in content:
            if not isinstance(item, dict):
                continue
            inner = item.get("content") if isinstance(item.get("content"), dict) else item
            if inner.get("type") == "text" and inner.get("text"):
                texts.append(str(inner["text"]))
        if texts:
            key = "output" if skill == "run" else "text"
            return {key: "\n".join(texts)[:4000]}
    return {}


def _is_owner_approval_denial(reason: str) -> bool:
    """Whether a refusal came from an owner approval prompt rather than an automatic safety refusal."""
    low = str(reason or "").strip().lower()
    return low.startswith("approval ")


def _build_refusal_continuation_prompt(refusals: list[dict[str, str]]) -> str:
    """One-shot continuation sent to an ACP agent when a safety refusal aborted the turn before any reply."""
    lines = [
        "[System notice: the previous turn ended without a reply after a tool call was blocked by safety policy.]",
    ]
    for item in refusals[-3:]:
        target = str(item.get("target") or "action").strip()
        reason = str(item.get("reason") or "not allowed").strip()
        lines.append(f"- Blocked: {target} ({reason})")
    lines.append(
        "Do not retry, rephrase, or circumvent the blocked action. "
        "Reply concisely to the user with what you found so far and what was blocked."
    )
    return "\n".join(lines)


def _format_refusal_fallback(refusals: list[dict[str, str]]) -> str:
    """Concise factual fallback reply when an ACP turn ends empty after a permission refusal."""
    last = refusals[-1]
    target = str(last.get("target") or "action").strip()
    reason = str(last.get("reason") or "").strip()
    prefix = "Action not approved" if _is_owner_approval_denial(reason) else "Action blocked by safety policy"
    if reason:
        return f"{prefix}: {target} ({reason})."
    return f"{prefix}: {target}."


class AcpConversationRun:
    """Thin-client ACP conversation runner matching `TaskRun`'s interactive lifecycle."""

    native_agent = True

    def __init__(
        self,
        config,
        directory: Path,
        argv: list[str],
        *,
        cwd: Path | str,
        environment: dict[str, str] | None = None,
        auth_method: str | None = None,
        restore: dict | None = None,
        authority: str = "owner",
        mode: str | None = None,
        peer_pool=None,
    ):
        self.config = config
        self.base_config = config
        self.directory = Path(directory)
        self.cwd = Path(cwd)
        self.agent = str((getattr(config, "main", None) or {}).get("agent") or "acp")
        main_cfg = getattr(config, "main", None) or {}
        self.model = main_cfg.get("model") or None
        self.effort = main_cfg.get("reasoning_effort") or None
        raw_opts = main_cfg.get("model_options")
        self.model_options = (
            {str(k): str(v) for k, v in raw_opts.items() if k and v is not None and str(v) != ""}
            if isinstance(raw_opts, dict)
            else {}
        )
        self.mode = mode or main_cfg.get("mode") or None
        self.chat_mode = str(mode or "auto")
        self.authority = authority
        self.shared_room = bool((getattr(config, "runtime", None) or {}).get("shared_room"))
        self.argv = list(argv)
        self.environment = dict(environment) if environment is not None else None
        self.auth_method = auth_method
        self._peer_pool = peer_pool if peer_pool is not None else PEERS

        append_trace = (self.directory / "events.jsonl").is_file()
        if not append_trace and self.directory.exists():
            # An empty pre-created run directory without events.jsonl: remove so Trace creates cleanly.
            try:
                self.directory.rmdir()
            except OSError:
                pass
        self.trace = Trace(self.directory, append=append_trace)
        self.cwd.mkdir(parents=True, exist_ok=True)
        self.status = "STARTING"
        self.summary: dict[str, Any] = {}
        self._closing = False
        self._restore = dict(restore) if isinstance(restore, dict) else None
        self.messages: list[dict[str, Any]] = list((self._restore or {}).get("messages") or [])
        self._backend_session: dict[str, Any] | None = (
            dict(self._restore["backend_session"])
            if isinstance((self._restore or {}).get("backend_session"), dict)
            else None
        )
        self._turns = int((self._restore or {}).get("turns") or 0)

        # Public attributes assigned by TaskHost.build_conversation and Session._ensure_run.
        self.account = None
        self.workspace_kind = "none"
        self.workspace_options: dict[str, Any] = {}
        self.session_metadata: dict[str, Any] = {}
        self.turn_whose = "owner"
        self.spending_source: dict[str, Any] = {}
        self.system_extra = None
        self.turn_context = None
        self.on_live = None
        self.on_turn_done = None
        self.approval_handler = None
        self.action_guard = None
        self.idle_hibernate_seconds: float | None = None
        self.chat = None
        self.env = None
        self.secret_lookup = None
        self.library_admission = None
        self.environments = None
        self.mcp_servers: dict[str, dict[str, Any]] = dict((getattr(config, "runtime", None) or {}).get("mcp") or {})
        self.mcp_resources = None
        self.mcp_authorize = None
        self.mcp_prepare = None

        self._lock = threading.RLock()
        self._inbox: Queue = Queue()
        self._updates: Queue = Queue()
        self._shared_peer: SharedAcpPeer | None = None
        self._peer_scope_key: str | None = None
        self._dedicated_peer: bool = False
        self._restricted_codex_auth_path: Path | None = None
        self._session_id: str | None = None
        self._resumed_remote = False
        self._system_prompt_delivery: str | None = None
        self._context_sent: str = ""
        self._turn_context_sent: str = ""
        self._turn_context_body_sent: str = ""
        self._turn_clock_sent: str = ""
        self._last_auto_compact_turn: int = -1
        self._history_seeded = False
        self._window: int | None = _parse_pos_int((self._backend_session or {}).get("window"))
        self._context_used: int | None = _parse_nonneg_int((self._backend_session or {}).get("context_used"))
        self._compaction_baseline_used: int | None = None
        self._compaction_baseline_session_id: str | None = None
        self._explicit_compacting: bool = False
        self._usage_update_seq: int = 0
        self._cost: float = float((self._backend_session or {}).get("cost") or 0.0)
        self._in_turn = False
        self._cancelling = False
        self._cancel_started: float | None = None
        self._force_cancel = False
        self.cancel_timeout: float = 8.0
        self._silent_note: str | None = None
        self._silent_epoch: int = 0
        self.allow_silent_turn: bool = True
        self._active_tools: dict[str, dict[str, Any]] = {}
        self._seen_tool_calls: dict[str, dict[str, Any]] = {}
        self._suppressed_tools: set[str] = set()
        self._deferred_mcp_tools: dict[str, dict[str, Any]] = {}
        self._unmatched_host_calls: int = 0
        self._pending_permissions: set[Any] = set()
        self._turn_refusals: list[dict[str, str]] = []
        self._host_tools: dict[str, Any] = {}
        self.is_worker: bool = False
        # The workspace it works in, where that is no folder: its tools, and the line that says so.
        self._workspace_tools_handle = None
        self.workspace_tools: dict[str, Any] = {}
        self.workspace_note = ""
        self._tool_server: HostToolServer | None = None
        self._tools_schema_hash: str | None = None
        self._connector_bridge: ConnectorBridgeServer | None = None
        self._bt_hook_session: BTHookSessionConfig | None = None
        self._session_options: list[dict] = []
        self._session_modes: dict[str, Any] = {}
        raw_obs_model = (self._backend_session or {}).get("observed_model")
        self._observed_model: str | None = (
            raw_obs_model.strip() if isinstance(raw_obs_model, str) and raw_obs_model.strip() else None
        )
        raw_obs_effort = (self._backend_session or {}).get("observed_effort")
        self._observed_effort: str | None = (
            raw_obs_effort.strip() if isinstance(raw_obs_effort, str) and raw_obs_effort.strip() else None
        )
        self._config_baseline_ready: bool = False
        self._configuring_session: bool = False
        self._replaying = False
        self._replay_buffer: list[dict[str, Any]] = []
        self._next_prompt: tuple[str, tuple[str, ...]] | None = None
        self._turn_future = None

    @property
    def host_tools(self) -> dict[str, Any]:
        return self._host_tools

    @property
    def available_commands(self) -> list[dict]:
        peer = self._shared_peer
        return list(peer.available_commands) if peer is not None else []

    @host_tools.setter
    def host_tools(self, value: dict[str, Any] | None) -> None:
        with self._lock:
            self._host_tools = dict(value) if isinstance(value, dict) else {}
            if self._tool_server is not None:
                self._tool_server.set_tools(self._merged_tools())

    @property
    def tools_schema_hash(self) -> str | None:
        """Schema hash of the MCP host tools bound to the currently open ACP session."""
        with self._lock:
            return self._tools_schema_hash

    def tools_schema_changed(self) -> bool:
        """True when the live `HostToolServer` tool schema differs from the schema bound to
        the currently open ACP session (meaning the adapter's cached `tools/list` is stale)."""
        with self._lock:
            server = self._tool_server
            opened_hash = self._tools_schema_hash
        if server is None or not opened_hash:
            return False
        return server.schema_hash() != opened_hash

    def _end_turn_silent(self, reason: str = "") -> dict[str, Any]:
        """End the current autonomous wake or shared-room turn silently without sending a visible reply. Do not call this to wait for background tasks or during a direct 1:1 reply to the owner."""
        if not getattr(self, "allow_silent_turn", True):
            return {
                "ok": False,
                "silent": False,
                "error": (
                    "end_turn_silent is only available on autonomous wakes and shared rooms; "
                    "reply in plain text to the owner instead (do not use it to wait for background tasks)."
                ),
            }
        note = str(reason or "").strip() or "no reply needed"
        with self._lock:
            self._silent_note = note
            self._silent_epoch += 1
            self._updates.put({"_silent_state": "set", "note": note, "epoch": self._silent_epoch})
        return {"ok": True, "silent": True}

    def _on_host_tool_start(self, short_name: str, arguments: dict) -> None:
        if short_name == "end_turn_silent":
            return
        with self._lock:
            if self._silent_note is not None:
                self._silent_note = None
                self._updates.put({"_silent_state": "clear"})

    def _merged_tools(self) -> dict[str, Any]:
        if self._is_restricted_session():
            merged: dict[str, Any] = {}
            raw_life = self._host_tools.get("life")
            if isinstance(raw_life, dict):
                allowed_set = WORKER_HOST_TOOLS if self.is_worker else OTHER_AUTHORITY_HOST_TOOLS
                allowed_life = {
                    k: v
                    for k, v in raw_life.items()
                    if k != "end_turn_silent" and f"life__{k}" in allowed_set
                }
                if allowed_life:
                    merged["life"] = allowed_life
        elif self.is_worker:
            merged = {**self.workspace_tools}
            raw_life = self._host_tools.get("life")
            if isinstance(raw_life, dict):
                allowed_life = {
                    k: v
                    for k, v in raw_life.items()
                    if k != "end_turn_silent" and f"life__{k}" in WORKER_HOST_TOOLS
                }
                if allowed_life:
                    merged["life"] = allowed_life
        else:
            merged = {**self._host_tools, **self.workspace_tools}
            if isinstance(merged.get("life"), dict) and "end_turn_silent" in merged["life"]:
                merged["life"] = {k: v for k, v in merged["life"].items() if k != "end_turn_silent"}
        # Generic host-control primitive (orthogonal to any caller orchestration model).
        merged["end_turn_silent"] = self._end_turn_silent
        return merged

    def _on_host_tool_call(
        self,
        short_name: str,
        arguments: dict,
        ok: bool,
        result: Any,
        error: str | None,
        *,
        refused: bool | None = None,
    ) -> None:
        with self._lock:
            self._unmatched_host_calls += 1
        if short_name == "end_turn_silent":
            return
        if not ok or short_name == "send":
            with self._lock:
                if self._silent_note is not None:
                    self._silent_note = None
                    self._updates.put({"_silent_state": "clear"})
        self.trace.emit(
            "host_tool",
            name=short_name,
            kwargs=dict(arguments or {}),
            ok=bool(ok),
            **({"result": result} if ok and result is not None else {}),
            **({"error": error} if not ok and error else {}),
            **({"refused": bool(refused), "error_kind": "refused" if refused else "failed"} if not ok and refused is not None else {}),
        )

    def _save(self) -> None:
        payload: dict[str, Any] = {
            "messages": list(self.messages),
            "turns": self._turns,
        }
        if self._session_id:
            self._backend_session = {
                "agent": self.agent,
                "id": self._session_id,
                "cwd": str(self.cwd),
                "window": self._window,
                **({"tools_hash": self._tools_schema_hash} if self._tools_schema_hash else {}),
                **({"context_used": self._context_used} if self._context_used is not None else {}),
                **({"observed_model": self._observed_model} if self._observed_model else {}),
                **({"observed_effort": self._observed_effort} if self._observed_effort else {}),
                "cost": float(self._cost or 0.0),
            }
        if self._backend_session is not None:
            payload["backend_session"] = dict(self._backend_session)
        atomic_write(
            self.directory / CONVERSATION_FILE,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )

    # -- SharedAcpPeer callbacks ---------------------------------------------------------

    def reset_compaction_baseline(self) -> None:
        """Reset inferred-compaction tracking baseline (e.g. after model switch, explicit
        compaction, rewind, or session reset)."""
        with self._lock:
            self._compaction_baseline_used = None
            self._compaction_baseline_session_id = self._session_id

    def _apply_usage_update(self, update: dict, *, emit: bool = True) -> None:
        inferred_drop: dict[str, Any] | None = None
        with self._lock:
            changed = False
            size = _parse_pos_int(update.get("size"))
            if size is not None and size != self._window:
                self._window = size
                changed = True
            used = _parse_nonneg_int(update.get("used"))
            if used is not None:
                self._usage_update_seq += 1
                cur_sid = self._session_id
                if cur_sid != self._compaction_baseline_session_id:
                    self._compaction_baseline_session_id = cur_sid
                    self._compaction_baseline_used = None
                prev_used = self._compaction_baseline_used
                if emit and not self._explicit_compacting and prev_used is not None:
                    min_prev = max(16_000, int(0.15 * self._window) if self._window else 16_000)
                    if (
                        prev_used >= min_prev
                        and used <= int(prev_used * 0.60)
                        and (prev_used - used) >= 8_000
                    ):
                        inferred_drop = {
                            "tokens_before": prev_used,
                            "tokens_after": used,
                            "window": self._window,
                        }
                self._compaction_baseline_used = used
                if used != self._context_used:
                    self._context_used = used
                    changed = True
            amount = update.get("cost") or {}
            if (
                amount.get("currency") == "USD"
                and isinstance(amount.get("amount"), (int, float))
                and not isinstance(amount.get("amount"), bool)
            ):
                self._cost = float(amount["amount"])
            ctx_used, ctx_win = self._context_used, self._window
        if emit and changed and (ctx_used is not None or ctx_win is not None):
            self.trace.emit(
                "context_update",
                context_tokens=ctx_used,
                context_window=ctx_win,
                source="reported" if ctx_used is not None else "unknown",
            )
        if inferred_drop is not None:
            self.trace.emit(
                "compaction",
                action="done",
                how="acp_inferred_drop",
                inferred=True,
                tokens_before=inferred_drop["tokens_before"],
                tokens_after=inferred_drop["tokens_after"],
                **({"window": inferred_drop["window"]} if inferred_drop["window"] is not None else {}),
                auto=True,
            )

    def _apply_config_option_update(self, update: dict, *, emit: bool = True) -> None:
        raw_options = update.get("configOptions")
        if not isinstance(raw_options, list):
            return
        options = [dict(row) for row in raw_options if isinstance(row, dict)]
        new_model, new_effort = extract_model_and_effort(options)
        new_window = extract_context_window(options)
        emit_context = False
        emit_model_change: dict[str, Any] | None = None
        with self._lock:
            self._session_options = options
            if new_window is not None and new_window != self._window:
                self._window = new_window
                emit_context = emit
            if not self._configuring_session:
                old_model = self._observed_model
                old_effort = self._observed_effort
                model_changed = bool(old_model is not None and new_model is not None and new_model != old_model)
                effort_changed = bool(old_effort is not None and new_effort is not None and new_effort != old_effort)
                if new_model is not None:
                    self._observed_model = new_model
                    if model_changed:
                        self._observed_effort = new_effort
                    elif new_effort is not None:
                        self._observed_effort = new_effort
                elif new_effort is not None:
                    self._observed_effort = new_effort
                if emit and self._config_baseline_ready and (model_changed or effort_changed):
                    self._compaction_baseline_used = None
                    self._compaction_baseline_session_id = self._session_id
                    emit_model_change = {
                        "old_model": old_model,
                        "new_model": self._observed_model,
                        "old_effort": old_effort,
                        "new_effort": self._observed_effort,
                        "change_scope": "acp",
                        **({"context_window": self._window} if self._window is not None else {}),
                    }
                if new_model is not None or new_effort is not None:
                    self._config_baseline_ready = True
            ctx_used, ctx_win = self._context_used, self._window
        if emit_context and (ctx_used is not None or ctx_win is not None):
            self.trace.emit(
                "context_update",
                context_tokens=ctx_used,
                context_window=ctx_win,
                source="reported" if ctx_used is not None else "unknown",
            )
        if emit_model_change is not None:
            self.trace.emit("model_changed", **emit_model_change)

    def _emit_notice(self, update: dict, *, replay: bool = False) -> None:
        payload = format_acp_notice(update)
        if replay:
            payload["replay"] = True
        self.trace.emit("external_notice", **payload)

    def on_acp_update(self, update: dict) -> None:
        if self._replaying:
            self._replay_buffer.append(update)
            return
        su = update.get("sessionUpdate")
        if su == "notice":
            self._emit_notice(update)
            return
        if su == "usage_update":
            self._apply_usage_update(update, emit=True)
            return
        if su == "config_option_update":
            self._apply_config_option_update(update, emit=True)
            return
        if su == "session_info_update":
            title = str(update.get("title") or "").strip()
            if title:
                self.trace.emit("session_title", title=title)
            return
        if su in ("tool_call", "tool_call_update"):
            call_id = str(update.get("toolCallId") or "").strip()
            if call_id:
                with self._lock:
                    prev = dict(self._seen_tool_calls.get(call_id) or {})
                    for key in (
                        "title",
                        "name",
                        "tool",
                        "toolName",
                        "ToolName",
                        "server",
                        "serverName",
                        "ServerName",
                        "providerIdentifier",
                        "serverIdentifier",
                        "kind",
                        "rawInput",
                    ):
                        val = update.get(key)
                        if val is None or val == "":
                            continue
                        if key == "rawInput" and isinstance(val, dict) and isinstance(prev.get("rawInput"), dict):
                            merged_in = dict(prev["rawInput"])
                            for rk, rv in val.items():
                                if rv is not None and rv != "":
                                    merged_in[rk] = rv
                            prev["rawInput"] = merged_in
                        elif (
                            key == "title"
                            and isinstance(val, str)
                            and val.strip().lower() in ("mcp: tool", "mcp tool", "mcp")
                            and isinstance(prev.get("title"), str)
                            and prev["title"].strip().lower() not in ("", "mcp: tool", "mcp tool", "mcp")
                        ):
                            continue
                        else:
                            prev[key] = val
                    prev["toolCallId"] = call_id
                    self._seen_tool_calls[call_id] = prev
                    if len(self._seen_tool_calls) > 256:
                        oldest = next(iter(self._seen_tool_calls))
                        self._seen_tool_calls.pop(oldest, None)
        self._updates.put(update)

    def on_acp_permission(self, identifier, params: dict) -> None:
        if self._closing or self._cancelling:
            self._reply_permission(identifier, None)
            return
        with self._lock:
            if identifier in self._pending_permissions:
                return
            self._pending_permissions.add(identifier)
        threading.Thread(
            target=self._resolve_permission,
            args=(identifier, params),
            name="acp-permission",
            daemon=True,
        ).start()

    @staticmethod
    def _is_mcp_tool_approval_elicitation(params: dict) -> bool:
        """True only for Codex-style MCP tool-call approval elicitations (never URL
        elicitations, user-input forms, or forms requesting non-persist fields)."""
        mode = str(params.get("mode") or "form").strip().lower()
        if mode not in ("form", "openai/form", "openaiform"):
            return False
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        if meta.get("codex_approval_kind") != "mcp_tool_call" and meta.get("is_mcp_tool_approval") is not True:
            return False
        schema = params.get("requestedSchema")
        if isinstance(schema, dict):
            props = schema.get("properties")
            if isinstance(props, dict) and any(k != "persist" for k in props):
                return False
            req = schema.get("required")
            if isinstance(req, list) and any(k != "persist" for k in req):
                return False
        return True

    def on_acp_elicitation(self, identifier, params: dict) -> None:
        peer = self._shared_peer
        if peer is None:
            return
        if self._closing or self._cancelling or not isinstance(params, dict):
            peer.reply(identifier, result={"action": "decline"})
            return
        if not self._is_mcp_tool_approval_elicitation(params):
            peer.reply(identifier, result={"action": "decline"})
            return
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        # Build structured tool metadata ONLY from trusted protocol fields (correlated
        # toolCallId from earlier `tool_call` update + explicit server/tool metadata).
        # Never match free-form `message` prose against host-bridge patterns.
        elicitation_tool: dict[str, Any] = {}
        call_id = str(params.get("toolCallId") or "").strip()
        if call_id:
            elicitation_tool["toolCallId"] = call_id
        for key in ("server", "serverName", "ServerName", "tool", "toolName", "ToolName", "name"):
            val = params.get(key) or meta.get(key)
            if isinstance(val, str) and val.strip():
                elicitation_tool[key] = val.strip()
        hydrated = self._hydrate_tool_call(elicitation_tool, call_id=call_id)
        is_bridge, allowed = self._authorize_host_bridge_tool(hydrated)
        if is_bridge and allowed:
            peer.reply(identifier, result={"action": "accept", "content": {}})
            return
        if self._is_restricted_session():
            target = self._tool_refusal_target(hydrated, "MCP tool")
            reason = self._restricted_refusal_reason()
            with self._lock:
                self._turn_refusals.append(
                    {
                        "id": call_id or str(identifier),
                        "target": target,
                        "effect": "",
                        "reason": reason,
                    }
                )
        peer.reply(identifier, result={"action": "decline"})

    def on_acp_lost(self, problem: str) -> None:
        self._updates.put({"_lost": str(problem or "the ACP agent disconnected")})

    def _reply_permission(self, identifier, option_id: str | None) -> None:
        peer = self._shared_peer
        if peer is None:
            return
        outcome = {"outcome": "selected", "optionId": option_id} if option_id else {"outcome": "cancelled"}
        try:
            peer.reply(identifier, result={"outcome": outcome})
        except Exception:
            pass

    def _hydrate_tool_call(self, tool: dict | None, *, call_id: str | None = None) -> dict:
        """Enrich a permission/elicitation toolCall payload with metadata recorded from
        the correlated `tool_call` session/update (e.g. Codex ACP omits `title`/`rawInput`
        on correlated `session/request_permission` requests and identifies the call solely
        by `toolCallId`)."""
        base = dict(tool) if isinstance(tool, dict) else {}
        cid = str(call_id or base.get("toolCallId") or "").strip()
        if not cid:
            return base
        with self._lock:
            seen = dict(self._seen_tool_calls.get(cid) or {})
        if not seen:
            return base
        merged = dict(seen)
        for k, v in base.items():
            if v is not None and v != "":
                merged[k] = v
        return merged

    @staticmethod
    def _host_tool_candidates(tool: dict) -> str:
        parts: list[str] = []
        for k in ("title", "name", "tool", "toolName", "ToolName"):
            v = tool.get(k)
            if isinstance(v, str) and v.strip():
                parts.append(v.strip())
        for nested_key in ("rawInput", "input", "args"):
            nested = tool.get(nested_key)
            if isinstance(nested, dict):
                for k in ("tool", "toolName", "ToolName", "name", "title"):
                    v = nested.get(k)
                    if isinstance(v, str) and v.strip():
                        parts.append(v.strip())
        return " ".join(parts)

    def _is_restricted_session(self) -> bool:
        """True in shared multi-participant rooms or non-owner (`authority == 'other'`) sessions."""
        return bool(self.shared_room or self.authority == "other")

    def _restricted_refusal_reason(self) -> str:
        return "shared rooms allow only room and host tools" if self.shared_room else "beyond its authority"

    @staticmethod
    def _tool_refusal_target(tool: dict, default: str = "ACP tool") -> str:
        return str(
            tool.get("title")
            or tool.get("tool")
            or tool.get("name")
            or tool.get("serverName")
            or tool.get("server")
            or tool.get("kind")
            or default
        )

    def _is_host_bridge_permission(self, tool: dict) -> bool:
        """True when an ACP permission request targets Harness's own loopback stdio MCP
        bridge (`harness-host`, including `end_turn_silent` and `life.*` host tools).
        Those tools enforce their own authorization inside the host and must not pop
        a redundant outer ACP permission card."""
        if approval.is_builtin_local_tool(tool):
            return False
        explicit_server = explicit_acp_mcp_server(tool)
        if explicit_server is not None:
            return approval.is_host_bridge_server(explicit_server)
        if is_acp_host_bridge_tool(tool):
            return True
        server = self._tool_server
        if server is None:
            return False
        registered = {name for name in getattr(server, "_tools", {}).keys() if name}
        if not registered:
            return False
        tokens: list[str] = []
        for k in ("title", "name", "tool", "toolName", "ToolName"):
            v = tool.get(k)
            if isinstance(v, str) and v.strip():
                tokens.append(v.strip())
        for nested_key in ("rawInput", "input", "args"):
            nested = tool.get(nested_key)
            if isinstance(nested, dict):
                for k in ("tool", "toolName", "ToolName", "name", "title"):
                    v = nested.get(k)
                    if isinstance(v, str) and v.strip():
                        tokens.append(v.strip())
        for raw in tokens:
            cleaned = raw
            for prefix in (
                "Run MCP Tool ",
                "run mcp tool ",
                "MCP Tool ",
                "mcp tool ",
                "Run ",
                "run ",
                "Call ",
                "call ",
                "Tool ",
                "tool ",
            ):
                if cleaned.startswith(prefix):
                    cleaned = cleaned[len(prefix):].strip()
                    break
            if ": " in cleaned:
                left, right = cleaned.split(": ", 1)
                if left.strip().lower() == right.strip().lower():
                    cleaned = right.strip()
            if cleaned in registered:
                return True
        return False

    def _authorize_host_bridge_tool(self, tool: dict) -> tuple[bool, bool]:
        """Single L4 authorization decision for Harness `harness-host` MCP bridge calls
        across both `session/request_permission` and `elicitation/create`.

        Returns `(is_bridge, allowed)`. Restricted sessions (`shared_room=True` or
        `authority == "other"`) may only auto-allow explicitly whitelisted
        `OTHER_AUTHORITY_HOST_TOOLS` — invariant across peer messages, `room.handoff`,
        and owner turns in shared rooms. Private owner/own turns auto-allow `harness-host`
        tools (which enforce their own internal L4 gates).
        """
        if not self._is_host_bridge_permission(tool):
            return False, False
        if self.is_worker:
            candidates = self._host_tool_candidates(tool)
            return True, bool(candidates and _WORKER_HOST_TOOL_RE.search(candidates))
        if self._is_restricted_session():
            candidates = self._host_tool_candidates(tool)
            return True, bool(candidates and _OTHER_AUTHORITY_HOST_TOOL_RE.search(candidates))
        return True, True

    def _resolve_permission(self, identifier, params: dict) -> None:
        try:
            options = params.get("options") or []
            allow_id = next(
                (row.get("optionId") for row in options if isinstance(row, dict) and row.get("kind") == "allow_once"),
                None,
            ) or next(
                (row.get("optionId") for row in options if isinstance(row, dict) and row.get("kind") == "allow_always"),
                None,
            )
            reject_id = next(
                (row.get("optionId") for row in options if isinstance(row, dict) and row.get("kind") == "reject_once"),
                None,
            )
            tool = self._hydrate_tool_call(params.get("toolCall") or {}, call_id=params.get("toolCallId"))
            is_bridge, bridge_allowed = self._authorize_host_bridge_tool(tool)
            if self._is_restricted_session():
                # In shared rooms or non-owner sessions, explicitly allow ONLY authorized
                # `harness-host` MCP bridge tools; hard-refuse all local tools and any
                # external-account / user-global MCP server tools.
                if is_bridge and bridge_allowed:
                    self._reply_permission(identifier, allow_id)
                else:
                    with self._lock:
                        self._turn_refusals.append(
                            {
                                "id": str(tool.get("toolCallId") or identifier),
                                "target": self._tool_refusal_target(tool, "ACP tool"),
                                "effect": "",
                                "reason": self._restricted_refusal_reason(),
                            }
                        )
                    self._reply_permission(identifier, reject_id)
                return
            if is_bridge:
                if bridge_allowed:
                    self._reply_permission(identifier, allow_id)
                else:
                    with self._lock:
                        self._turn_refusals.append(
                            {
                                "id": str(tool.get("toolCallId") or identifier),
                                "target": self._tool_refusal_target(tool, "ACP tool"),
                                "effect": "",
                                "reason": (
                                    "worker sessions allow only read-only host tools"
                                    if self.is_worker
                                    else self._restricted_refusal_reason()
                                ),
                            }
                        )
                    self._reply_permission(identifier, reject_id)
                return

            access_refusal = self._access_policy_refusal(tool)
            if access_refusal:
                with self._lock:
                    self._turn_refusals.append(
                        {
                            "id": str(tool.get("toolCallId") or identifier),
                            "target": self._tool_refusal_target(tool, "ACP tool"),
                            "effect": "",
                            "reason": access_refusal,
                        }
                    )
                self._reply_permission(identifier, reject_id)
                return

            raw_input = tool.get("rawInput")
            norm_input = _extract_canonical_input(raw_input) if isinstance(raw_input, dict) else raw_input
            tool_summary = str(norm_input.get("toolSummary") or "").strip() if isinstance(norm_input, dict) else ""
            raw_request = {
                "id": str(tool.get("toolCallId") or identifier),
                "kind": str(tool.get("kind") or "tool"),
                "tool": str(tool.get("title") or "").strip(),
                "target": str(tool.get("title") or tool.get("kind") or "ACP tool"),
                **({"tool_summary": tool_summary} if tool_summary else {}),
                **({"locations": tool.get("locations")} if tool.get("locations") else {}),
                **({"input": norm_input} if norm_input is not None else {}),
            }
            presented = approval.present(raw_request)
            raw_effect = str(raw_request.get("effect") or "").strip().lower()
            presented_effect = str(presented.get("effect") or "").strip().lower()
            # Keep raw_request semantics: never pollute request["effect"] with approval.present()'s
            # coarse default "change" (which would override verified read-only shell classification
            # in scope.resolve_action_targets). Preserve strict effects (delete/send/publish/...).
            strict_effect = (
                raw_effect
                if raw_effect
                else (presented_effect if presented_effect and presented_effect not in ("read", "change") else "")
            )
            request = {
                **raw_request,
                "kind": presented["verb"],
                **({"effect": strict_effect} if strict_effect else {}),
                "effect_label": presented["effect_label"],
                "title": presented["title"],
                "target": presented["target"],
                "description": presented["what"],
                **({"detail": presented["detail"]} if presented.get("detail") else {}),
            }
            trace_request = {**request, "effect": presented["effect"]}
            if callable(self.approval_handler):
                self.trace.emit("physical_request", **trace_request)
                try:
                    accepted, reason = self.approval_handler(request)
                except Exception as exc:
                    accepted, reason = False, str(exc)
                self.trace.emit(
                    "physical_answer",
                    id=request["id"],
                    accepted=bool(accepted),
                    remember="once",
                    reason=str(reason or ""),
                )
                if self._closing or self._cancelling:
                    self._reply_permission(identifier, None)
                    return
                if not accepted:
                    with self._lock:
                        self._turn_refusals.append(
                            {
                                "id": request["id"],
                                "target": str(request.get("target") or request.get("tool") or request.get("kind") or "action"),
                                "effect": str(request.get("effect") or presented.get("effect") or ""),
                                "reason": str(reason or "not allowed"),
                            }
                        )
                self._reply_permission(identifier, allow_id if accepted else reject_id)
                return
            if callable(self.action_guard):
                guard_tool = str(request.get("tool") or presented.get("verb") or request.get("kind") or "tool").strip()
                guard_args = dict(norm_input) if isinstance(norm_input, dict) else (
                    {"input": norm_input} if norm_input is not None else {}
                )
                guard_args.setdefault("verb", str(presented.get("verb") or ""))
                guard_args.setdefault("effect", str(presented.get("effect") or ""))
                guard_args.setdefault("target", str(presented.get("target") or ""))
                try:
                    blocked = self.action_guard(guard_tool, guard_args)
                except Exception:
                    blocked = None
                if isinstance(blocked, dict) and blocked.get("end") == "refused":
                    bt_reason = str(blocked.get("reason") or "blocked by Behavior Tree")
                    self.trace.emit(
                        "action_refused",
                        id=request["id"],
                        tool=guard_tool,
                        reason=bt_reason,
                        node=str(blocked.get("node") or ""),
                    )
                    with self._lock:
                        self._turn_refusals.append(
                            {
                                "id": request["id"],
                                "target": str(request.get("target") or request.get("tool") or request.get("kind") or "action"),
                                "effect": str(request.get("effect") or presented.get("effect") or ""),
                                "reason": bt_reason,
                            }
                        )
                    self._reply_permission(identifier, reject_id)
                    return
            with self._lock:
                self._turn_refusals.append(
                    {
                        "id": request["id"],
                        "target": str(request.get("target") or request.get("tool") or request.get("kind") or "action"),
                        "effect": str(request.get("effect") or presented.get("effect") or ""),
                        "reason": "no approval handler",
                    }
                )
            self._reply_permission(identifier, reject_id)
        finally:
            with self._lock:
                self._pending_permissions.discard(identifier)

    # -- lifecycle & session setup -------------------------------------------------------

    def _should_enable_bt_hooks(self) -> bool:
        """True when Tier 2B session-isolated 0-LLM pre-tool hooks should be activated.
        Restricted shared rooms already disable all built-in vendor tools."""
        return bool(callable(self.action_guard) and not self._is_restricted_session())

    def _on_bt_hook_event(self, kind: str, payload: dict[str, Any]) -> None:
        self.trace.emit(kind, **dict(payload or {}))

    def _close_bt_hook_session(self) -> None:
        hook_session = self._bt_hook_session
        self._bt_hook_session = None
        if hook_session is not None:
            try:
                hook_session.close()
            except Exception:
                pass

    def _start_bt_hook_session(self) -> dict[str, Any] | None:
        """Initialize the per-session Tier 2B 0-LLM pre-tool hook server + vendor config,
        run a startup health self-check, and emit a visible `bt_hook.status` trace event."""
        self._close_bt_hook_session()
        if not self._should_enable_bt_hooks():
            return None
        vendor = detect_hook_vendor(self.agent, self.argv)
        hook_session = BTHookSessionConfig(
            vendor=vendor,
            cwd=self.cwd,
            session_dir=self.directory,
            action_guard=self.action_guard,
            on_event=self._on_bt_hook_event,
            base_env=self.environment,
        )
        status = hook_session.start()
        self.trace.emit("bt_hook.status", **status)
        if status.get("status") == "active":
            self._bt_hook_session = hook_session
        else:
            hook_session.close()
        return status

    def _access_policy(self) -> dict | None:
        rt = getattr(getattr(self, "config", None), "runtime", None)
        pol = rt.get("access") if isinstance(rt, dict) else None
        return pol if isinstance(pol, dict) else None

    def _access_disallowed_builtin_tools(self) -> tuple[str, ...]:
        return access_disallowed_builtin_tools(self._access_policy())

    _ACCESS_WEB_TOOL_NAMES = frozenset({
        "websearch",
        "webfetch",
        "web_search",
        "web_fetch",
        "search_web",
        "fetch_web",
        "fetch_url",
        "read_url_content",
        "google_web_search",
        "internet_search",
        "online_search",
    })
    _ACCESS_SUBAGENT_TOOL_NAMES = frozenset({
        "agent",
        "task",
        "subagent",
        "subagents",
        "sub_agent",
        "invoke_subagent",
        "spawn_agent",
        "delegate",
        "delegate_task",
    })
    _ACCESS_LOCAL_TOOL_KINDS = frozenset({"read", "edit", "write", "delete", "move", "execute"})

    @staticmethod
    def _normalize_access_tool_token(raw: Any) -> tuple[str, str]:
        text = str(raw or "").strip().lower()
        if not text:
            return "", ""
        for prefix in ("default_api:", "functions.", "tools.", "run mcp tool ", "mcp tool ", "run ", "call ", "tool "):
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
                break
        snake = re.sub(r"[^a-z0-9_]+", "_", text).strip("_")
        compact = re.sub(r"[^a-z0-9]+", "", text)
        return snake, compact

    def _access_policy_refusal(self, tool: dict) -> str | None:
        disallowed = self._access_disallowed_builtin_tools()
        if not disallowed:
            return None
        block_web = "WebSearch" in disallowed or "WebFetch" in disallowed
        block_sub = "Agent" in disallowed or "Task" in disallowed
        kind = str(tool.get("kind") or "").strip().lower()
        if block_web and kind == "fetch":
            return "web search is disabled by this identity's access policy"
        if block_sub and kind in ("agent", "subagent", "delegate"):
            return "sub-agents are disabled by this identity's access policy"

        raw_input = tool.get("rawInput") if isinstance(tool.get("rawInput"), dict) else {}
        explicit_candidates: list[str] = []
        for field in (
            tool.get("name"),
            tool.get("tool"),
            raw_input.get("toolName"),
            raw_input.get("ToolName"),
        ):
            if isinstance(field, str) and field.strip():
                explicit_candidates.append(field.strip())

        is_local_kind = kind in self._ACCESS_LOCAL_TOOL_KINDS
        title = str(tool.get("title") or "").strip()
        if title:
            stripped = title
            for prefix in ("Run MCP Tool ", "run mcp tool ", "MCP Tool ", "mcp tool ", "Run ", "run ", "Call ", "call ", "Tool ", "tool "):
                if stripped.startswith(prefix):
                    stripped = stripped[len(prefix):].strip()
                    break
            head_match = re.match(r"^([A-Za-z0-9_.:-]+)", stripped)
            if head_match:
                head = head_match.group(1).rstrip(":")
                if head:
                    explicit_candidates.append(head)
            for sep in (":", "("):
                if sep in stripped:
                    lead = stripped.split(sep, 1)[0].strip()
                    if lead and len(lead.split()) <= 3:
                        explicit_candidates.append(lead)

        for cand in explicit_candidates:
            snake, compact = self._normalize_access_tool_token(cand)
            if block_web and (
                snake in self._ACCESS_WEB_TOOL_NAMES
                or compact in self._ACCESS_WEB_TOOL_NAMES
                or (snake == "fetch" and not is_local_kind)
            ):
                return "web search is disabled by this identity's access policy"
            if block_sub and (
                snake in self._ACCESS_SUBAGENT_TOOL_NAMES
                or compact in self._ACCESS_SUBAGENT_TOOL_NAMES
            ):
                return "sub-agents are disabled by this identity's access policy"

        if title and not is_local_kind and not tool.get("locations"):
            spaced = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
            if block_web and any(phrase in spaced for phrase in ("web search", "web fetch", "fetch url", "read url")):
                return "web search is disabled by this identity's access policy"
            if block_sub and any(phrase in spaced for phrase in ("subagent", "sub agent", "spawn agent", "delegate task")):
                return "sub-agents are disabled by this identity's access policy"
        return None

    def _session_meta(self) -> dict[str, Any]:
        """Vendor-scoped ACP `_meta` options for session creation/resumption.

        For Claude Code ACP agents, pre-allow Harness's own loopback `harness-host` MCP
        bridge tools so Claude's internal auto-mode permission classifier does not
        spuriously reject host tools (e.g. `life__place_policy`, `life__remember`) before
        they reach Harness's own authorization and owner-approval layer. Non-owner
        (`other`) turns only pre-allow the pure silence control primitive `end_turn_silent`.
        When a Tier 2B Claude session hook is active, also forwards its session-local
        settings file via `_meta.claudeCode.options.settings` + `env` without touching
        `settingSources` or `~/.claude`.
        """
        hook_session = self._bt_hook_session
        claude_settings = (
            hook_session.claude_settings_path
            if (hook_session is not None and hook_session.active and hook_session.vendor == "claude")
            else None
        )
        claude_env = (
            hook_session.env_vars(self.environment)
            if claude_settings
            else None
        )
        disallowed = self._access_disallowed_builtin_tools()
        if self._tool_server is None:
            if self._is_restricted_session():
                return session_meta(self.agent, (), restrict_builtin_tools=True, disallowed_tools=disallowed)
            if claude_settings or disallowed:
                return session_meta(
                    self.agent,
                    (),
                    disallowed_tools=disallowed,
                    claude_settings=claude_settings,
                    claude_env=claude_env,
                )
            return {}
        if self._is_restricted_session():
            registered = getattr(self._tool_server, "_tools", {})
            return session_meta(
                self.agent,
                sorted(OTHER_AUTHORITY_HOST_TOOLS & registered.keys()),
                restrict_builtin_tools=True,
                disallowed_tools=disallowed,
            )
        return session_meta(
            self.agent,
            ("*",),
            disallowed_tools=disallowed,
            claude_settings=claude_settings,
            claude_env=claude_env,
        )

    def _is_dedicated_peer(self) -> bool:
        """True when this session owns a dedicated per-session ACP peer process."""
        return bool(
            self._is_restricted_session()
            or self._host_tools
            or self.workspace_tools
            or self.mcp_servers
            or self._access_disallowed_builtin_tools()
            or self._should_enable_bt_hooks()
            or self._bt_hook_session is not None
        )

    def _effective_codex_doc_max_bytes(self) -> int | None:
        if not is_codex_agent(self.agent):
            return None
        target = resolve_harness_instructions_max_bytes(self.config)
        return effective_codex_project_doc_max_bytes(target, env=self.environment)

    def _compute_peer_scope_key(self) -> str | None:
        """Compute `SharedPeerPool` isolation key. Restricted sessions (`shared_room` or
        `authority == "other"`) ALWAYS receive a distinct `restricted:` scope key so they
        never share an ACP peer process with unrestricted private sessions. Sessions with
        a per-session `BTHookServer` are also scoped to this session so per-session hook
        env vars never leak across pooled peers."""
        if self._is_restricted_session():
            base: str | None = f"restricted:{self.directory.resolve()}"
        elif bool(
            self._host_tools
            or self.workspace_tools
            or self.mcp_servers
            or self._access_disallowed_builtin_tools()
            or self._should_enable_bt_hooks()
            or self._bt_hook_session is not None
        ):
            base = str(self.directory.resolve())
        else:
            base = None
        suffixes: list[str] = []
        if self._bt_hook_session is not None and self._bt_hook_session.active:
            suffixes.append(f"bt_hook={self._bt_hook_session.hook_id}")
        budget = self._effective_codex_doc_max_bytes()
        if budget is not None:
            suffixes.append(f"codex_doc_max={budget}")
        codex_bin = resolve_codex_binary_path(self.agent, self.argv, self.environment)
        if codex_bin:
            suffixes.append(f"codex_path={codex_bin}")
        claude_model = claude_launch_model(self.agent, self.model)
        if claude_model is not None:
            suffixes.append(f"claude_model={claude_model}")
        if suffixes:
            suffix = ":".join(suffixes)
            return f"{base}:{suffix}" if base else suffix
        return base

    def _prepare_restricted_codex_launch(
        self, argv: list[str], env: dict[str, str]
    ) -> tuple[list[str], dict[str, str]]:
        """Isolate Codex ACP from user-global `[mcp_servers.*]`, `[apps.*]`, and `[plugins.*]`
        in shared/restricted sessions without breaking user authentication.

        - When file-based `auth.json` or an API key env var is available (or no user `~/.codex`
          exists yet), builds a private per-session `CODEX_HOME` under `self.directory` with a
          sanitized `config.toml` (stripping external MCP/apps/plugins and preserving safe model
          preferences) and an owner-only copy of `auth.json` removed on teardown.
        - When only an OS-keyring login exists (which hashes canonical `CODEX_HOME`), keeps
          `CODEX_HOME` intact and injects `CODEX_CONFIG` JSON (plus `-c` flags for native
          `codex`/`codex-acp` executables) to disable external MCP servers, apps, and plugins.
        """
        from harness.sdk import toml_dumps as dump_toml

        source_home = resolve_codex_home(env)
        budget_target = resolve_harness_instructions_max_bytes(self.config)

        src_auth = source_home / "auth.json"
        has_file_auth = src_auth.is_file()
        has_api_key = bool(env.get("OPENAI_API_KEY") or env.get("CODEX_API_KEY"))
        can_isolate_home = has_file_auth or has_api_key or not source_home.exists()

        if can_isolate_home:
            isolated_home = self.directory / "restricted-codex-home"
            isolated_home.mkdir(parents=True, exist_ok=True)
            data: dict[str, Any] = {}
            src_cfg = source_home / "config.toml"
            if src_cfg.is_file():
                try:
                    parsed = tomllib.loads(src_cfg.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        data = dict(parsed)
                except (OSError, tomllib.TOMLDecodeError):
                    data = {}
            for key in _CODEX_RESTRICTED_STRIP_KEYS:
                data.pop(key, None)
            profiles = data.get("profiles")
            if isinstance(profiles, dict):
                clean_profiles: dict[str, Any] = {}
                for pname, pval in profiles.items():
                    if isinstance(pval, dict):
                        clean_p = dict(pval)
                        for key in _CODEX_RESTRICTED_STRIP_KEYS:
                            clean_p.pop(key, None)
                        p_features = clean_p.get("features")
                        if isinstance(p_features, dict):
                            clean_pf = dict(p_features)
                            for feat in _CODEX_RESTRICTED_DISABLED_FEATURES:
                                clean_pf[feat] = False
                            clean_p["features"] = clean_pf
                        clean_profiles[pname] = clean_p
                    else:
                        clean_profiles[pname] = pval
                data["profiles"] = clean_profiles
            data["mcp_servers"] = {}
            data["sandbox_mode"] = "read-only"
            data["approval_policy"] = "on-request"
            data["web_search"] = "disabled"
            features = dict(data.get("features") or {}) if isinstance(data.get("features"), dict) else {}
            for feat in _CODEX_RESTRICTED_DISABLED_FEATURES:
                features[feat] = False
            data["features"] = features
            if has_file_auth:
                data["cli_auth_credentials_store"] = "file"
            doc_override = effective_codex_project_doc_max_bytes(budget_target, env=env, toml_data=data)
            if doc_override is not None:
                data["project_doc_max_bytes"] = doc_override
            atomic_write(
                isolated_home / "config.toml",
                dump_toml(data, comment="Harness restricted shared-room Codex config"),
                private=True,
            )
            if has_file_auth:
                auth_dst = isolated_home / "auth.json"
                try:
                    atomic_write(auth_dst, src_auth.read_text(encoding="utf-8"), private=True)
                    self._restricted_codex_auth_path = auth_dst
                except OSError:
                    pass
            env["CODEX_HOME"] = str(isolated_home)
            return argv, env

        # Keyring-only fallback: preserve CODEX_HOME so OS credential vault hash still matches.
        merged_cfg: dict[str, Any] = {}
        raw_existing = env.get("CODEX_CONFIG")
        if isinstance(raw_existing, str) and raw_existing.strip():
            try:
                parsed_cfg = json.loads(raw_existing)
                if isinstance(parsed_cfg, dict):
                    merged_cfg = dict(parsed_cfg)
            except ValueError:
                pass
        merged_cfg["mcp_servers"] = {}
        merged_cfg["sandbox_mode"] = "read-only"
        merged_cfg["approval_policy"] = "on-request"
        merged_cfg["web_search"] = "disabled"
        cfg_features = dict(merged_cfg.get("features") or {}) if isinstance(merged_cfg.get("features"), dict) else {}
        for feat in _CODEX_RESTRICTED_DISABLED_FEATURES:
            cfg_features[feat] = False
        merged_cfg["features"] = cfg_features
        doc_override = effective_codex_project_doc_max_bytes(budget_target, env=env)
        if doc_override is not None:
            merged_cfg["project_doc_max_bytes"] = doc_override
        env["CODEX_CONFIG"] = json.dumps(merged_cfg, ensure_ascii=False)

        exe_stem = Path(argv[0]).stem.lower() if argv else ""
        if exe_stem.startswith("codex"):
            argv = [
                *argv,
                "-c", "mcp_servers={}",
                "-c", 'sandbox_mode="read-only"',
                "-c", 'approval_policy="on-request"',
                "-c", 'web_search="disabled"',
                "-c", "features.apps=false",
                "-c", "features.plugins=false",
                "-c", "features.shell_tool=false",
                "-c", "features.unified_exec=false",
                *(["-c", f"project_doc_max_bytes={doc_override}"] if doc_override is not None else []),
            ]
        return argv, env

    def _prepare_restricted_opencode_env(self, env: dict[str, str]) -> dict[str, str]:
        """Disable user-configured OpenCode MCP servers via `OPENCODE_CONFIG_CONTENT`."""
        xdg = env.get("XDG_CONFIG_HOME") or os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            cfg_dir = Path(xdg).expanduser() / "opencode"
        else:
            home_dir = env.get("HOME") or env.get("USERPROFILE") or str(Path.home())
            cfg_dir = Path(home_dir) / ".config" / "opencode"
        disabled_mcp: dict[str, dict[str, bool]] = {}
        for filename in ("opencode.json", "opencode.jsonc"):
            cfg_path = cfg_dir / filename
            if not cfg_path.is_file():
                continue
            try:
                parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
                mcp_block = parsed.get("mcp") if isinstance(parsed, dict) else None
                if isinstance(mcp_block, dict):
                    for server_name in mcp_block:
                        if isinstance(server_name, str) and server_name:
                            disabled_mcp[server_name] = {"enabled": False}
            except (OSError, ValueError):
                pass
        merged: dict[str, Any] = {}
        raw_existing = env.get("OPENCODE_CONFIG_CONTENT")
        if isinstance(raw_existing, str) and raw_existing.strip():
            try:
                parsed_existing = json.loads(raw_existing)
                if isinstance(parsed_existing, dict):
                    merged = dict(parsed_existing)
            except ValueError:
                pass
        existing_mcp = dict(merged.get("mcp") or {}) if isinstance(merged.get("mcp"), dict) else {}
        existing_mcp.update(disabled_mcp)
        merged["mcp"] = existing_mcp
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(merged, ensure_ascii=False)
        return env

    def _prepare_restricted_peer_launch(self) -> tuple[list[str], dict[str, str] | None]:
        """Return `(argv, environment)` for spawning the ACP peer, stripping user-global /
        external-account MCP servers and locking down built-in execution/sandbox flags when
        running in a shared room or `authority == 'other'`."""
        argv = list(self.argv)
        if not self._is_restricted_session():
            return argv, (dict(self.environment) if self.environment is not None else None)
        argv = [part for part in argv if str(part).strip().lower() not in _DANGEROUS_SKIP_FLAGS]
        agent_low = str(self.agent or "").lower()
        env = dict(self.environment) if self.environment is not None else dict(os.environ)
        if "claude" in agent_low:
            env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
            return argv, env
        if "codex" in agent_low:
            return self._prepare_restricted_codex_launch(argv, env)
        if "agy" in agent_low or "antigravity" in agent_low:
            if any(Path(part).stem.lower() == "agy" for part in argv[:2]):
                if "--sandbox" not in argv:
                    argv = [*argv, "--sandbox"]
                if not any(part.startswith("--include-default-customizations") for part in argv):
                    argv = [*argv, "--include-default-customizations=false"]
            return argv, env
        if "gemini" in agent_low:
            if any("gemini" in Path(part).name.lower() for part in argv[:2]) and "--allowed-mcp-server-names" not in argv:
                argv = [*argv, "--allowed-mcp-server-names", "harness-host"]
            return argv, env
        if "opencode" in agent_low:
            return argv, self._prepare_restricted_opencode_env(env)
        return argv, (dict(self.environment) if self.environment is not None else None)

    def _prepare_peer_launch(self) -> tuple[list[str], dict[str, str] | None]:
        """Return `(argv, environment)` for spawning the ACP peer, applying restricted-room
        lockdown when required, bridging Harness's `instructions.max_bytes` into Codex,
        pinning `ANTHROPIC_MODEL` for explicit non-default Claude Code models, and injecting
        per-session Tier 2B 0-LLM BT hook environment variables when active."""
        argv, env = self._prepare_restricted_peer_launch()
        if not self._is_restricted_session() and is_codex_agent(self.agent):
            argv, env = apply_codex_instructions_budget(self.agent, argv, env, config=self.config)
        if is_codex_agent(self.agent):
            env = apply_codex_binary_path(self.agent, argv, env)
        env = apply_claude_model_env(self.agent, env, self.model)
        hook_session = self._bt_hook_session
        if hook_session is not None and hook_session.active:
            out_env = dict(env) if env is not None else dict(os.environ)
            out_env.update(hook_session.env_vars(out_env))
            env = out_env
        return argv, env

    def _approve_connector_tool(self, server_id: str, tool: str, target: str) -> bool:
        if not callable(self.approval_handler):
            return False
        request = approval.request("irreversible", f"{server_id}: {target}", [tool])
        self.trace.emit("physical_request", **request)
        try:
            accepted, reason = self.approval_handler(request)
        except Exception as exc:
            accepted, reason = False, str(exc)
        self.trace.emit(
            "physical_answer",
            id=request["id"],
            accepted=bool(accepted),
            remember="once",
            reason=str(reason or ""),
        )
        return bool(accepted)

    def _on_connector_tool_call(
        self, server_id: str, tool_name: str, arguments: dict, ok: bool, result: Any, error: str | None
    ) -> None:
        self.trace.emit(
            "mcp_receipt",
            server=server_id,
            tool=tool_name,
            arguments=dict(arguments or {}),
            outcome="returned" if ok else "failed",
            **({"error": error} if error else {}),
        )

    def _mcp_server_specs(self) -> list[dict[str, Any]]:
        specs: list[dict[str, Any]] = []
        seen: set[str] = set()
        if self._tool_server is not None:
            host_spec = self._tool_server.mcp_server_spec()
            specs.append(host_spec)
            seen.add(str(host_spec.get("name") or ""))
        if self._connector_bridge is not None:
            for spec in self._connector_bridge.mcp_server_specs():
                name = str(spec.get("name") or "")
                if name and name not in seen:
                    specs.append(spec)
                    seen.add(name)
        return specs

    def _resolve_static_context(self) -> str:
        """Resolve static session-level identity/workspace framing (`workspace_note` + `system_extra`)."""
        ctx = ""
        if callable(self.system_extra):
            try:
                ctx = str(self.system_extra() or "").strip()
            except Exception:
                ctx = ""
        return "\n\n".join(part for part in (self.workspace_note, ctx) if part).strip()

    def _is_isolated_managed_cwd(self) -> bool:
        """True ONLY when `self.cwd` is a Harness-owned isolated per-session directory
        (never a user-connected project folder or git repository)."""
        if str(self.workspace_kind or "none") == "project":
            return False
        try:
            cwd_res = self.cwd.resolve()
            dir_res = self.directory.resolve()
        except OSError:
            return False
        if not cwd_res.is_relative_to(dir_res):
            return False
        if (cwd_res / ".git").exists():
            return False
        return True

    def _is_gemini_agent(self) -> bool:
        """True when this ACP run targets Gemini CLI (which defaults to GEMINI.md unless
        `.gemini/settings.json` points `context.fileName` to the unified `AGENTS.md`)."""
        if "gemini" in str(self.agent or "").lower():
            return True
        return any("gemini" in Path(part).name.lower() for part in (self.argv or ())[:2])

    def _sync_isolated_agents_md(self, ctx: str) -> bool:
        """Write unified `AGENTS.md` SSOT into a Harness-managed isolated session `cwd`.
        NEVER called for user project folders. For Gemini CLI, also configures
        `.gemini/settings.json` -> `context.fileName = 'AGENTS.md'` (no separate GEMINI.md).
        Skips rewriting either file when existing bytes already match so idle turns do not
        bump file mtimes."""
        clean = str(ctx or "").strip()
        if not clean or not self._is_isolated_managed_cwd():
            return False
        try:
            self.cwd.mkdir(parents=True, exist_ok=True)
            agents_path = self.cwd / "AGENTS.md"
            desired_agents = clean + "\n"
            desired_agents_bytes = desired_agents.encode("utf-8")
            write_agents = True
            if agents_path.is_file():
                try:
                    write_agents = agents_path.read_bytes() != desired_agents_bytes
                except OSError:
                    write_agents = True
            if write_agents:
                atomic_write(agents_path, desired_agents)
            if self._is_gemini_agent():
                settings_dir = self.cwd / ".gemini"
                settings_dir.mkdir(parents=True, exist_ok=True)
                settings_path = settings_dir / "settings.json"
                data: dict[str, Any] = {}
                existing_settings_bytes: bytes | None = None
                if settings_path.is_file():
                    try:
                        existing_settings_bytes = settings_path.read_bytes()
                        parsed = json.loads(existing_settings_bytes.decode("utf-8"))
                        if isinstance(parsed, dict):
                            data = dict(parsed)
                    except (OSError, ValueError, UnicodeDecodeError):
                        data = {}
                context_cfg = dict(data.get("context") or {}) if isinstance(data.get("context"), dict) else {}
                context_cfg["fileName"] = "AGENTS.md"
                data["context"] = context_cfg
                desired_settings = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                if existing_settings_bytes != desired_settings.encode("utf-8"):
                    atomic_write(settings_path, desired_settings)
            return True
        except OSError:
            return False

    def _open_session(self) -> tuple[bool, Any]:
        if self._tool_server is not None:
            self._tool_server.close()
            self._tool_server = None
        if self._connector_bridge is not None:
            self._connector_bridge.close()
            self._connector_bridge = None
        self._close_bt_hook_session()
        auth_copy = self._restricted_codex_auth_path
        self._restricted_codex_auth_path = None
        if auth_copy is not None:
            try:
                auth_copy.unlink(missing_ok=True)
            except OSError:
                pass
        merged_tools = self._merged_tools()
        self._tool_server = HostToolServer(
            merged_tools,
            on_start=self._on_host_tool_start,
            on_call=self._on_host_tool_call,
            bridge_file=self.directory / "host-bridge.json",
        )
        current_tools_hash = self._tool_server.schema_hash()
        self._start_bt_hook_session()
        has_connector = bool(not self._is_restricted_session() and self.mcp_servers)
        scope_key = self._compute_peer_scope_key()
        self._peer_scope_key = scope_key
        self._dedicated_peer = self._is_dedicated_peer()
        launch_argv, launch_env = self._prepare_peer_launch()
        shared = self._peer_pool.get(
            self.agent,
            launch_argv,
            launch_env,
            self.auth_method,
            scope_key=scope_key,
        )
        self._shared_peer = shared
        peer = shared.ensure_peer()
        if has_connector:
            self._connector_bridge = ConnectorBridgeServer(
                self.mcp_servers,
                resources=self.mcp_resources,
                authorize=self.mcp_authorize,
                prepare=self.mcp_prepare,
                directory=self.directory / "services",
                read_only=(self.chat_mode == "plan"),
                approve=self._approve_connector_tool,
                on_call=self._on_connector_tool_call,
                bridge_file=self.directory / "connector-bridge.json",
            )
        mcp_servers = self._mcp_server_specs()
        session_meta = self._session_meta()
        static_ctx = self._resolve_static_context()
        sp_channel = system_prompt_channel(shared.capabilities) if static_ctx else None
        sp_params, sp_meta = system_prompt_session_fields(sp_channel, static_ctx)
        effective_meta = merge_session_meta(session_meta, sp_meta)
        self._system_prompt_delivery = None

        # Tier 2 (unified AGENTS.md SSOT in Harness-managed isolated cwd ONLY) when the
        # adapter does not advertise protocol-native systemPrompt (Cursor, Gemini CLI).
        tier2_synced = False
        if static_ctx and sp_channel is None and self._is_isolated_managed_cwd():
            tier2_synced = self._sync_isolated_agents_md(static_ctx)

        resumed = False
        session_answer: dict = {}
        saved_meta = self._backend_session
        saved_sid = (saved_meta or {}).get("id")
        prev_observed_model = (
            str(saved_meta.get("observed_model") or "").strip() or None
            if isinstance(saved_meta, dict)
            else None
        )
        prev_observed_effort = (
            str(saved_meta.get("observed_effort") or "").strip() or None
            if isinstance(saved_meta, dict)
            else None
        )
        replayed_options: list[dict] | None = None
        method = resume_method(shared.capabilities)

        if (
            isinstance(saved_meta, dict)
            and saved_meta.get("agent") == self.agent
            and isinstance(saved_sid, str)
            and saved_sid
            and str(saved_meta.get("cwd") or str(self.cwd)) == str(self.cwd)
            and saved_meta.get("tools_hash") == current_tools_hash
            and method is not None
        ):
            self._replaying = True
            self._replay_buffer.clear()
            shared.register(saved_sid, self)
            try:
                ans = peer.request(
                    method,
                    {
                        "sessionId": saved_sid,
                        "cwd": str(self.cwd),
                        "mcpServers": mcp_servers,
                        **sp_params,
                        **({"_meta": effective_meta} if effective_meta else {}),
                    },
                ).result(45)
                self._session_id = saved_sid
                session_answer = ans if isinstance(ans, dict) else {}
                resumed = True
            except BaseException:
                shared.unregister(saved_sid, close_remote=False)
                self._session_id = None
            finally:
                if resumed:
                    for replayed in list(self._replay_buffer):
                        if not isinstance(replayed, dict):
                            continue
                        rsu = replayed.get("sessionUpdate")
                        if rsu == "usage_update":
                            self._apply_usage_update(replayed, emit=False)
                        elif rsu == "config_option_update" and isinstance(replayed.get("configOptions"), list):
                            replayed_options = [dict(row) for row in replayed["configOptions"] if isinstance(row, dict)]
                        elif rsu == "notice":
                            self._emit_notice(replayed, replay=True)
                self._replaying = False
                self._replay_buffer.clear()

        if not resumed:
            with self._lock:
                self._context_used = None
                self._compaction_baseline_used = None
                self._compaction_baseline_session_id = None
            new_payload = {
                "cwd": str(self.cwd),
                "mcpServers": mcp_servers,
                **sp_params,
                **({"_meta": effective_meta} if effective_meta else {}),
            }
            try:
                ans = peer.request("session/new", new_payload).result(60)
            except AcpError:
                if not (sp_params or sp_meta):
                    raise
                # Adapter rejected protocol-native systemPrompt; degrade cleanly to Tier 2/3.
                sp_channel = None
                if static_ctx and self._is_isolated_managed_cwd():
                    tier2_synced = self._sync_isolated_agents_md(static_ctx)
                fallback_payload = {
                    "cwd": str(self.cwd),
                    "mcpServers": mcp_servers,
                    **({"_meta": session_meta} if session_meta else {}),
                }
                ans = peer.request("session/new", fallback_payload).result(60)
            self._session_id = str(ans["sessionId"])
            with self._lock:
                self._compaction_baseline_session_id = self._session_id
                self._configuring_session = True
            session_answer = ans if isinstance(ans, dict) else {}
            shared.register(self._session_id, self)
        else:
            with self._lock:
                self._compaction_baseline_session_id = self._session_id
                self._compaction_baseline_used = self._context_used
                self._configuring_session = True

        if sp_channel is not None and static_ctx:
            self._system_prompt_delivery = sp_channel
            self._context_sent = static_ctx
        elif tier2_synced and static_ctx:
            self._system_prompt_delivery = "agents_md"
            self._context_sent = static_ctx
        else:
            self._system_prompt_delivery = "prompt"

        raw_resumed_options = (
            list(session_answer.get("configOptions") or ())
            if isinstance(session_answer, dict) and isinstance(session_answer.get("configOptions"), list)
            else (list(replayed_options) if replayed_options is not None else [])
        )
        remote_model, remote_effort = extract_model_and_effort(raw_resumed_options) if resumed else (None, None)

        restricted = self._is_restricted_session()
        asking_modes = RESTRICTED_MODES if restricted else ()
        configure_input = (
            {**session_answer, "configOptions": replayed_options}
            if (replayed_options is not None and not session_answer.get("configOptions"))
            else session_answer
        )
        try:
            updated_options, window = configure_session(
                peer,
                self._session_id,
                configure_input,
                agent=self.agent,
                model=self.model,
                effort=self.effort,
                model_options=self.model_options,
                mode=(None if restricted else self.mode),
                asking_modes=asking_modes,
            )
        finally:
            with self._lock:
                self._configuring_session = False

        final_model, final_effort = extract_model_and_effort(updated_options)
        resumed_model_changed = bool(
            resumed
            and prev_observed_model is not None
            and remote_model is not None
            and final_model is not None
            and remote_model != prev_observed_model
            and final_model != prev_observed_model
        )
        resumed_effort_changed = bool(
            resumed
            and prev_observed_effort is not None
            and remote_effort is not None
            and final_effort is not None
            and remote_effort != prev_observed_effort
            and final_effort != prev_observed_effort
        )
        resumed_change_payload: dict[str, Any] | None = None
        with self._lock:
            self._session_options = list(updated_options or ())
            self._session_modes = dict(session_answer.get("modes") or {}) if isinstance(session_answer, dict) else {}
            if window is not None and (self._window is None or resumed_model_changed):
                self._window = window
            self._observed_model = final_model
            self._observed_effort = final_effort
            self._config_baseline_ready = True
            if resumed_model_changed or resumed_effort_changed:
                self._compaction_baseline_used = None
                self._compaction_baseline_session_id = self._session_id
                resumed_change_payload = {
                    "old_model": prev_observed_model,
                    "new_model": final_model,
                    "old_effort": prev_observed_effort,
                    "new_effort": final_effort,
                    "change_scope": "acp",
                    **({"context_window": self._window} if self._window is not None else {}),
                }
            ctx_used, ctx_win = self._context_used, self._window
        if ctx_used is not None or ctx_win is not None:
            self.trace.emit(
                "context_update",
                context_tokens=ctx_used,
                context_window=ctx_win,
                source="reported" if ctx_used is not None else "unknown",
            )
        if resumed_change_payload is not None:
            self.trace.emit("model_changed", **resumed_change_payload)

        self._resumed_remote = resumed
        with self._lock:
            self._tools_schema_hash = current_tools_hash
        self._save()
        return resumed, peer

    def run(self) -> None:
        try:
            resumed, _ = self._open_session()
            self.status = "IDLE"
            self.trace.emit("state", status="IDLE", reason="resumed" if resumed else "ready")

            while not self._closing:
                timeout = (
                    float(self.idle_hibernate_seconds)
                    if self.idle_hibernate_seconds and self.idle_hibernate_seconds > 0
                    else None
                )
                try:
                    item = self._inbox.get(timeout=timeout)
                except Empty:
                    # Idle hibernation: close only this conversation's ACP session and exit cleanly.
                    self.status = "FINISHED"
                    self.trace.emit("state", status="FINISHED", reason="hibernated")
                    break
                if item is None:
                    self.status = "FINISHED"
                    self.trace.emit("state", status="FINISHED", reason="closed")
                    break
                kind = item.get("kind")
                if kind == "turn":
                    self._run_turn(str(item.get("text") or ""), tuple(item.get("files") or ()))
                    if self.status == "ERROR":
                        self.trace.emit(
                            "state",
                            status="ERROR",
                            reason=self.summary.get("error") or "turn failed",
                        )
                        break
                elif kind == "compact":
                    done_ev = item["done"]
                    box = item["box"]
                    try:
                        box["result"] = self._handle_compact(str(item.get("instructions") or ""))
                    except Exception as exc:
                        box["error"] = exc
                    finally:
                        done_ev.set()
                elif kind == "reset_session":
                    self._reset_session_for_compaction(str(item.get("summary") or ""))
        except Exception as exc:
            self.status = "ERROR"
            self.summary["error"] = str(exc) or type(exc).__name__
            self.trace.emit("state", status="ERROR", reason=self.summary["error"])
            if self._in_turn and callable(self.on_turn_done):
                self.on_turn_done("error", None)
            raise
        finally:
            self._teardown(close_remote=True)

    def _teardown(self, *, close_remote: bool) -> None:
        try:
            self._save()
        except Exception:
            pass
        sid, shared, dedicated = self._session_id, self._shared_peer, self._dedicated_peer
        if sid and shared is not None:
            shared.unregister(sid, close_remote=close_remote)
        self._session_id = None
        if dedicated and shared is not None:
            # Dedicated per-session peer (bound to this directory's host-bridge/connector-bridge):
            # release & close it on teardown so hibernated/closed chats never leak ACP processes.
            release_fn = getattr(self._peer_pool, "release", None)
            if callable(release_fn):
                release_fn(shared, close=True)
            self._shared_peer = None
            self._peer_scope_key = None
            self._dedicated_peer = False
        if self._tool_server is not None:
            self._tool_server.close()
            self._tool_server = None
        if self._connector_bridge is not None:
            self._connector_bridge.close()
            self._connector_bridge = None
        self._close_bt_hook_session()
        auth_copy = self._restricted_codex_auth_path
        self._restricted_codex_auth_path = None
        if auth_copy is not None:
            try:
                auth_copy.unlink(missing_ok=True)
            except OSError:
                pass

    # -- prompt building & turn execution ------------------------------------------------

    def _build_prompt_blocks(self, text: str, files: tuple[str, ...]) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        prefix_parts: list[str] = []

        # If we fell back to a fresh ACP session while prior restored messages exist, provide a
        # concise continuity reference once on the first turn (never re-echoing turn 1 into turn 2).
        if not self._history_seeded:
            self._history_seeded = True
            if not self._resumed_remote and self.messages:
                recent = self.messages[-8:]
                lines = [f"[{m.get('role', 'user')}] {str(m.get('content') or '')[:1500]}" for m in recent]
                prefix_parts.append("[Earlier conversation reference]\n" + "\n".join(lines))

        ctx = self._resolve_static_context()
        if ctx and ctx != self._context_sent:
            if self._system_prompt_delivery == "agents_md" and self._is_isolated_managed_cwd():
                self._sync_isolated_agents_md(ctx)
                self._context_sent = ctx
                if self._is_gemini_agent():
                    prefix_parts.append(ctx)
            else:
                self._context_sent = ctx
                prefix_parts.append(ctx)

        if callable(self.turn_context):
            try:
                tctx = str(self.turn_context() or "").strip()
            except Exception:
                tctx = ""
            if tctx:
                clock_line, body = _strip_clock_header(tctx)
                has_experience_delta = bool(
                    getattr(getattr(self.turn_context, "__self__", None), "_pending_experience_has_delta", False)
                )
                if body != self._turn_context_body_sent or (not body and tctx != self._turn_context_sent) or has_experience_delta:
                    self._turn_context_sent = tctx
                    self._turn_context_body_sent = body
                    self._turn_clock_sent = clock_line
                    prefix_parts.append("[Turn context]\n" + tctx)
                elif clock_line and clock_line != self._turn_clock_sent:
                    self._turn_clock_sent = clock_line
                    prefix_parts.append("[Turn context]\n" + clock_line)

        body = ("\n\n---\n\n".join([*prefix_parts, text])) if prefix_parts else text
        if body:
            blocks.append({"type": "text", "text": body})

        prompt_caps = (self._shared_peer.capabilities.get("promptCapabilities") or {}) if self._shared_peer else {}
        for file_path in files or ():
            path = Path(file_path).expanduser()
            if not path.is_file():
                continue
            media = mimetypes.guess_type(path.name)[0]
            media_kind = media.split("/", 1)[0] if media else None
            if (
                media_kind in ("image", "audio")
                and prompt_caps.get(media_kind)
                and path.stat().st_size <= MAX_INLINE_ATTACHMENT_BYTES
            ):
                blocks.append({
                    "type": media_kind,
                    "mimeType": media,
                    "data": b64encode(path.read_bytes()).decode("ascii"),
                })
            else:
                blocks.append({
                    "type": "resource_link",
                    "uri": path.resolve().as_uri(),
                    "name": path.name,
                    **({"mimeType": media} if media else {}),
                })
        return blocks

    @staticmethod
    def _is_generic_mcp_placeholder(tool: dict) -> bool:
        """True for Cursor-style initial anonymous MCP tool_call placeholders
        (`title="MCP: tool"`, `kind="other"`, no resolved MCP server yet)."""
        if approval.is_builtin_local_tool(tool):
            return False
        if approval.explicit_mcp_server(tool) is not None:
            return False
        kind = str(tool.get("kind") or "").strip().lower()
        if kind not in ("", "other", "mcp", "tool"):
            return False
        title = str(tool.get("title") or tool.get("name") or tool.get("tool") or "").strip().lower()
        return title in ("mcp: tool", "mcp tool", "mcp")

    def _emit_tool_update(self, update: dict) -> tuple[bool, bool]:
        """Project an ACP `tool_call` / `tool_call_update` onto trace spans.

        Returns `(started_non_host, failed_non_host)` where `started_non_host` is True
        only when a real non-host tool starts (never for suppressed host-bridge telemetry
        or still-deferred generic MCP placeholders) and `failed_non_host` is True when a
        real non-host tool terminates with `status == "failed"`.
        """
        kind = update.get("sessionUpdate")
        call_id = str(update.get("toolCallId") or "")
        if not call_id:
            return False, False
        status_now = str(update.get("status") or "").lower()
        merged = self._hydrate_tool_call(update, call_id=call_id)
        # Host-bridge MCP tools (harness-host: end_turn_silent, life__*) are already
        # handled by `_on_host_tool_call` (which emits clean `host_tool` events and
        # omits `end_turn_silent`). Suppress their raw ACP `tool_call` telemetry so
        # silent turns are not misclassified as external skill actions and host tools
        # are not duplicated as raw skill steps.
        if (
            call_id in self._suppressed_tools
            or approval.is_host_bridge_tool(merged)
            or self._is_host_bridge_permission(merged)
        ):
            self._deferred_mcp_tools.pop(call_id, None)
            if status_now in ("completed", "failed"):
                self._suppressed_tools.discard(call_id)
                with self._lock:
                    if self._unmatched_host_calls > 0:
                        self._unmatched_host_calls -= 1
            else:
                self._suppressed_tools.add(call_id)
            return False, False
        if self._is_generic_mcp_placeholder(merged):
            if status_now in ("completed", "failed"):
                deferred = self._deferred_mcp_tools.pop(call_id, None)
                with self._lock:
                    matched_host = self._unmatched_host_calls > 0
                    if matched_host:
                        self._unmatched_host_calls -= 1
                if matched_host:
                    return False, False
                started = call_id not in self._active_tools
                if started:
                    base = deferred["update"] if deferred else merged
                    skill = _normalize_tool_skill(base)
                    args = _tool_args_from_update(base, skill=skill)
                    span_id = f"acp-{self._turns}-{call_id}"
                    self._active_tools[call_id] = {
                        "span_id": span_id,
                        "skill": skill,
                        "args": args,
                        "started": deferred["started"] if deferred else time.monotonic(),
                    }
                    self.trace.emit("span_start", id=span_id, lane="skill", name=skill, parameters=args)
                self._finish_tool(call_id, status_now, merged)
                return started, status_now == "failed"
            if call_id not in self._deferred_mcp_tools and call_id not in self._active_tools:
                self._deferred_mcp_tools[call_id] = {
                    "update": dict(merged),
                    "started": time.monotonic(),
                }
            elif call_id in self._deferred_mcp_tools:
                self._deferred_mcp_tools[call_id]["update"] = dict(merged)
            return False, False
        deferred = self._deferred_mcp_tools.pop(call_id, None)
        if deferred is not None and call_id not in self._active_tools:
            skill = _normalize_tool_skill(merged)
            args = _tool_args_from_update(merged, skill=skill)
            span_id = f"acp-{self._turns}-{call_id}"
            self._active_tools[call_id] = {
                "span_id": span_id,
                "skill": skill,
                "args": args,
                "started": deferred["started"],
            }
            self.trace.emit("span_start", id=span_id, lane="skill", name=skill, parameters=args)
            if status_now in ("completed", "failed"):
                self._finish_tool(call_id, status_now, merged)
            return True, status_now == "failed"
        if kind == "tool_call":
            started = call_id not in self._active_tools
            skill = _normalize_tool_skill(update)
            args = _tool_args_from_update(update, skill=skill)
            span_id = f"acp-{self._turns}-{call_id}"
            entry = {
                "span_id": span_id,
                "skill": skill,
                "args": args,
                "started": time.monotonic(),
            }
            self._active_tools[call_id] = entry
            self.trace.emit("span_start", id=span_id, lane="skill", name=skill, parameters=args)
            status = str(update.get("status") or "").lower()
            if status in ("completed", "failed"):
                self._finish_tool(call_id, status, update)
            return started, status == "failed"
        elif kind == "tool_call_update":
            entry = self._active_tools.get(call_id)
            started = entry is None
            if entry is None:
                skill = _normalize_tool_skill(update)
                args = _tool_args_from_update(update, skill=skill)
                span_id = f"acp-{self._turns}-{call_id}"
                entry = {
                    "span_id": span_id,
                    "skill": skill,
                    "args": args,
                    "started": time.monotonic(),
                }
                self._active_tools[call_id] = entry
                self.trace.emit("span_start", id=span_id, lane="skill", name=skill, parameters=args)
            else:
                patch = _tool_args_from_update(update, skill=entry["skill"])
                if patch:
                    merged = {**entry["args"], **patch}
                    if merged != entry["args"]:
                        entry["args"] = merged
                        status_now = str(update.get("status") or "").lower()
                        if status_now not in ("completed", "failed"):
                            self.trace.emit(
                                "span_update",
                                id=entry["span_id"],
                                lane="skill",
                                name=entry["skill"],
                                parameters=merged,
                            )
            status = str(update.get("status") or "").lower()
            if status in ("completed", "failed"):
                self._finish_tool(call_id, status, update)
            return started, status == "failed"
        return False, False

    def _finish_tool(self, call_id: str, status: str, update: dict) -> None:
        entry = self._active_tools.pop(call_id, None)
        if entry is None:
            return
        patch = _tool_args_from_update(update, skill=entry["skill"])
        if patch:
            entry["args"] = {**entry["args"], **patch}
        elapsed = round(max(0.0, time.monotonic() - entry["started"]), 3)
        ok = status == "completed"
        result = _tool_result_from_update(update, skill=entry["skill"])
        self.trace.emit(
            "execution_event",
            execution={
                "skill": entry["skill"],
                "args": entry["args"],
                "result": result,
                "ok": ok,
                "seconds": elapsed,
                "event": {"kind": "COMPLETED" if ok else "FAILED"},
            },
        )
        self.trace.emit("span_end", id=entry["span_id"], status=status)

    def _flush_active_tools(self, status: str = "interrupted") -> None:
        for entry in list(self._active_tools.values()):
            self.trace.emit("span_end", id=entry["span_id"], status=status)
        self._active_tools.clear()
        self._suppressed_tools.clear()
        self._deferred_mcp_tools.clear()
        with self._lock:
            self._unmatched_host_calls = 0

    def _charge_turn_usage(self, usage: dict[str, Any], *, seconds: float | None = None) -> None:
        """Record completed ACP turn usage into the identity spending account (`whose` parity with API TaskRun)."""
        account = getattr(self, "account", None)
        if account is None:
            return
        chat_obj = getattr(self, "chat", None)
        model_name = (
            getattr(chat_obj, "model", None)
            or getattr(self, "model", None)
            or getattr(self, "agent", None)
            or "acp"
        )
        if chat_obj is None or (not getattr(chat_obj, "plan", False) and not getattr(chat_obj, "prices", None)):
            # ACP agents run under the owner's own plan unless explicit per-token pricing is configured.
            charge_target = SimpleNamespace(model=model_name, plan=True)
        else:
            charge_target = chat_obj
        base_source = dict(getattr(self, "spending_source", None) or {})
        if "kind" not in base_source:
            base_source["kind"] = "chat"
        if "id" not in base_source:
            base_source["id"] = getattr(getattr(self, "directory", None), "name", "acp")
        base_source["whose"] = str(getattr(self, "turn_whose", None) or "owner")
        charge_usage = dict(usage or {})
        if seconds is not None and seconds >= 0:
            charge_usage["seconds"] = round(float(seconds), 2)
        try:
            account.charge(charge_target, charge_usage, base_source)
        except Exception:
            pass

    def _run_turn(self, text: str, files: tuple[str, ...]) -> None:
        recorded_user_text = text
        refusal_continued = False
        accumulated_input_tokens = 0
        accumulated_output_tokens = 0
        cost_start = float(self._cost or 0.0)
        turn_started_mono = time.monotonic()
        with self._lock:
            self._turn_refusals.clear()

        while True:
            self._turns += 1
            self._in_turn = True
            with self._lock:
                self._cancelling = False
                self._cancel_started = None
                self._force_cancel = False
                self._unmatched_host_calls = 0
                self._silent_note = None
            self._deferred_mcp_tools.clear()
            self.status = "RUNNING"

            while True:
                try:
                    self._updates.get_nowait()
                except Empty:
                    break

            self.trace.emit(
                "model_request",
                model=self.model or self.agent,
                new_messages=[{"role": "user", "content": text}],
            )

            if (self._shared_peer is None or not self._session_id) and not self._closing:
                try:
                    self._open_session()
                except Exception as exc:
                    self._in_turn = False
                    self.status = "ERROR"
                    self.summary["error"] = str(exc) or type(exc).__name__
                    if callable(self.on_turn_done):
                        self.on_turn_done("error", exc)
                    return

            if not refusal_continued:
                self._maybe_auto_compact()

            shared = self._shared_peer
            if shared is None or not self._session_id:
                self._in_turn = False
                self.status = "ERROR"
                self.summary["error"] = "ACP session is not connected"
                if callable(self.on_turn_done):
                    self.on_turn_done("error", None)
                return

            peer = shared.ensure_peer()
            prompt_blocks = (
                [{"type": "text", "text": text}]
                if refusal_continued
                else self._build_prompt_blocks(text, files)
            )
            turn_future = peer.request("session/prompt", {"sessionId": self._session_id, "prompt": prompt_blocks})
            self._turn_future = turn_future

            raw_reply_chunks: list[str] = []
            reply_chunks: list[str] = []
            current_reply_chunks: list[str] = []
            live_buffered: list[str] = []
            live_streaming_unlocked = False
            current_thought: list[str] = []
            all_thoughts: list[str] = []
            thought_started: float | None = None
            saw_tools = False
            emitted_thought_segments = 0
            emitted_commentary_segments = 0
            current_message_id: str | None = None
            turn_tool_ids: set[str] = set()
            lost_error: str | None = None
            loop_silent_note: str | None = None
            loop_silent_epoch: int | None = None
            saw_suppressed_text = False
            suppressed_message_id: str | None = None
            saw_thought_after_suppressed_text = False

            def _clear_silent_state() -> None:
                nonlocal loop_silent_note, loop_silent_epoch
                nonlocal saw_suppressed_text, suppressed_message_id, saw_thought_after_suppressed_text
                prev_epoch = loop_silent_epoch
                loop_silent_note = None
                loop_silent_epoch = None
                saw_suppressed_text = False
                suppressed_message_id = None
                saw_thought_after_suppressed_text = False
                if prev_epoch is not None:
                    with self._lock:
                        if self._silent_epoch == prev_epoch:
                            self._silent_note = None

            def _emit_live_text(piece_text: str) -> None:
                nonlocal live_streaming_unlocked
                if not callable(self.on_live) or loop_silent_note is not None:
                    return
                if live_streaming_unlocked:
                    self.on_live("text", piece_text)
                    return
                live_buffered.append(piece_text)
                joined = "".join(live_buffered)
                if not joined.strip() or may_be_silent_done_prefix(joined):
                    return
                live_streaming_unlocked = True
                live_buffered.clear()
                self.on_live("text", joined)

            def _flush_thought_segment() -> None:
                nonlocal thought_started, emitted_thought_segments
                seg_text = "".join(current_thought).strip()
                current_thought.clear()
                started = thought_started
                thought_started = None
                if seg_text:
                    elapsed = round(max(0.0, time.monotonic() - (started if started is not None else time.monotonic())), 3)
                    self.trace.emit("thought_segment", text=seg_text, seconds=elapsed)
                    emitted_thought_segments += 1
                    if callable(self.on_live):
                        self.on_live("reasoning_clear", "")

            def _flush_commentary_segment() -> None:
                nonlocal emitted_commentary_segments, live_streaming_unlocked
                if not current_reply_chunks and not live_buffered:
                    return
                seg_text = "".join(current_reply_chunks).strip()
                current_reply_chunks.clear()
                live_buffered.clear()
                live_streaming_unlocked = False
                if seg_text and loop_silent_note is None and parse_silent_done(seg_text) is None:
                    self.trace.emit("commentary", text=seg_text)
                    emitted_commentary_segments += 1
                if callable(self.on_live):
                    self.on_live("text_clear", "")

            forced_abort = False
            try:
                while not turn_future.done() or not self._updates.empty():
                    with self._lock:
                        force_now = self._force_cancel
                        cancel_at = self._cancel_started
                        cancelling_now = self._cancelling
                    if force_now or (
                        cancelling_now
                        and cancel_at is not None
                        and self.cancel_timeout > 0
                        and (time.monotonic() - cancel_at) >= float(self.cancel_timeout)
                    ):
                        forced_abort = True
                        break
                    try:
                        update = self._updates.get(timeout=0.05)
                    except Empty:
                        continue
                    if "_force_cancel" in update:
                        forced_abort = True
                        break
                    if "_lost" in update:
                        lost_error = str(update["_lost"])
                        break
                    silent_op = update.get("_silent_state")
                    if silent_op == "set":
                        loop_silent_note = str(update.get("note") or "").strip() or "no reply needed"
                        loop_silent_epoch = update.get("epoch")
                        saw_suppressed_text = False
                        suppressed_message_id = None
                        saw_thought_after_suppressed_text = False
                        continue
                    if silent_op == "clear":
                        loop_silent_note = None
                        loop_silent_epoch = None
                        saw_suppressed_text = False
                        suppressed_message_id = None
                        saw_thought_after_suppressed_text = False
                        continue
                    ukind = update.get("sessionUpdate")
                    if ukind in ("agent_message_chunk", "agent_thought_chunk"):
                        part = update.get("content") or {}
                        piece = str(part.get("text") or "") if part.get("type") == "text" else ""
                        if piece:
                            if ukind == "agent_message_chunk":
                                if saw_tools and current_thought:
                                    _flush_thought_segment()
                                raw_reply_chunks.append(piece)
                                message_id = update.get("messageId")
                                if loop_silent_note is not None:
                                    resumed_wave = bool(
                                        (message_id and suppressed_message_id and message_id != suppressed_message_id)
                                        or saw_thought_after_suppressed_text
                                    )
                                    if resumed_wave:
                                        _clear_silent_state()
                                    else:
                                        saw_suppressed_text = True
                                        if message_id and not suppressed_message_id:
                                            suppressed_message_id = str(message_id)
                                        continue
                                if message_id:
                                    if current_message_id and message_id != current_message_id:
                                        _flush_commentary_segment()
                                    current_message_id = message_id
                                if reply_chunks and not current_reply_chunks:
                                    if not reply_chunks[-1].endswith("\n") and not piece.startswith("\n"):
                                        reply_chunks.append("\n\n")
                                        if not emitted_commentary_segments:
                                            _emit_live_text("\n\n")
                                reply_chunks.append(piece)
                                current_reply_chunks.append(piece)
                                _emit_live_text(piece)
                            else:
                                if loop_silent_note is not None and saw_suppressed_text:
                                    saw_thought_after_suppressed_text = True
                                if thought_started is None:
                                    thought_started = time.monotonic()
                                current_thought.append(piece)
                                all_thoughts.append(piece)
                                if callable(self.on_live):
                                    self.on_live("reasoning", piece)
                    elif ukind in ("tool_call", "tool_call_update"):
                        _flush_thought_segment()
                        # A running tool can report progress between text deltas.
                        # Some peers introduce a new call with tool_call_update.
                        call_id = str(update.get("toolCallId") or "")
                        if call_id and call_id not in turn_tool_ids:
                            turn_tool_ids.add(call_id)
                            _flush_commentary_segment()
                            current_message_id = None
                        saw_tools = True
                        tool_started, tool_failed = self._emit_tool_update(update)
                        if tool_started or tool_failed:
                            _clear_silent_state()
                    elif ukind == "usage_update":
                        self._apply_usage_update(update, emit=True)
                    elif ukind == "notice":
                        self._emit_notice(update)

                if forced_abort:
                    self._flush_active_tools("interrupted")
                    self._abort_wedged_session()
                    self._in_turn = False
                    self.status = "IDLE" if not self._closing else "FINISHED"
                    if callable(self.on_turn_done):
                        self.on_turn_done("interrupted", None)
                    return

                if lost_error is not None:
                    raise OSError(f"{self.agent} ended: {lost_error}")

                answer = turn_future.result() or {}
                cancelled_end = bool(self._cancelling or self._closing or answer.get("stopReason") == "cancelled")
                self._flush_active_tools("interrupted" if cancelled_end else "completed")

                # Steered mid-turn: immediately start the queued follow-up without emitting a terminal reply.
                with self._lock:
                    steered = self._next_prompt
                    self._next_prompt = None
                if steered is not None and not self._closing:
                    text, files = steered
                    recorded_user_text = text
                    refusal_continued = False
                    accumulated_input_tokens = 0
                    accumulated_output_tokens = 0
                    cost_start = float(self._cost or 0.0)
                    with self._lock:
                        self._turn_refusals.clear()
                    continue

                if self._cancelling or self._closing or answer.get("stopReason") == "cancelled":
                    self._in_turn = False
                    self.status = "IDLE" if not self._closing else "FINISHED"
                    if callable(self.on_turn_done):
                        self.on_turn_done("interrupted", None)
                    return

                if saw_tools and current_thought:
                    _flush_thought_segment()

                reply_text = "".join(reply_chunks)
                raw_reply_text = "".join(raw_reply_chunks)
                reasoning_text = "".join(all_thoughts)
                raw_usage = answer.get("usage") or {}
                accumulated_input_tokens += sum(
                    int(raw_usage.get(k) or 0) for k in ("inputTokens", "cachedReadTokens", "cachedWriteTokens")
                )
                accumulated_output_tokens += int(raw_usage.get("outputTokens") or 0)

                with self._lock:
                    active_silent_note = self._silent_note
                silent_note = active_silent_note if active_silent_note is not None else parse_silent_done(reply_text)
                with self._lock:
                    refusals = list(self._turn_refusals)
                if not reply_text.strip() and silent_note is None and refusals:
                    has_policy_refusal = any(
                        not _is_owner_approval_denial(r.get("reason") or "") for r in refusals
                    )
                    if has_policy_refusal and not refusal_continued and not self._closing and not self._cancelling:
                        refusal_continued = True
                        text = _build_refusal_continuation_prompt(refusals)
                        files = ()
                        continue
                    reply_text = _format_refusal_fallback(refusals)
                    if callable(self.on_live):
                        self.on_live("text", reply_text)

                with self._lock:
                    ctx_used = self._context_used
                    ctx_win = self._window
                    cost_now = float(self._cost or 0.0)
                spent = max(0.0, cost_now - cost_start)
                usage = {
                    "input_tokens": accumulated_input_tokens,
                    "output_tokens": accumulated_output_tokens,
                    "multi_step": True,
                    **({"context_tokens": ctx_used} if ctx_used is not None else {}),
                    **({"cost_usd": spent} if spent > 0 else {}),
                    **({"context_window": ctx_win} if ctx_win else {}),
                }
                self._charge_turn_usage(usage, seconds=max(0.0, time.monotonic() - turn_started_mono))
                self.trace.emit("model_reply", text=raw_reply_text, reasoning=reasoning_text, usage=usage)

                self.messages.append({"role": "user", "content": recorded_user_text})
                if silent_note is not None:
                    note = silent_note
                    self.messages.append({"role": "assistant", "content": f"[silent: {note}]"})
                    self._save()
                    self.trace.emit("done", note=note)
                    self._in_turn = False
                    self.status = "IDLE"
                    if callable(self.on_turn_done):
                        self.on_turn_done("done", None)
                    return

                self.messages.append({"role": "assistant", "content": reply_text})
                self._save()
                final_text = "".join(current_reply_chunks).strip() if emitted_commentary_segments else reply_text
                self.trace.emit(
                    "agent_message",
                    text=final_text,
                    thoughts_recorded=bool(emitted_thought_segments),
                    **({"commentary_recorded": True} if emitted_commentary_segments else {}),
                )
                self._in_turn = False
                self.status = "IDLE"
                if callable(self.on_turn_done):
                    self.on_turn_done("reply", reply_text)
                return

            except Exception as exc:
                self._flush_active_tools("failed")
                self._in_turn = False
                self.summary["error"] = str(exc) or type(exc).__name__
                self.status = "ERROR"
                if callable(self.on_turn_done):
                    self.on_turn_done("error", exc)
                return
            finally:
                self._turn_future = None

    def _reset_session_for_compaction(self, summary: str) -> None:
        shared = self._shared_peer
        if shared is None:
            return
        if self._session_id:
            shared.unregister(self._session_id, close_remote=True)
            self._session_id = None
        with self._lock:
            self._context_used = None
            self._compaction_baseline_used = None
            self._compaction_baseline_session_id = None
        peer = shared.ensure_peer()
        mcp_servers = self._mcp_server_specs()
        session_meta = self._session_meta()
        ans = peer.request(
            "session/new",
            {
                "cwd": str(self.cwd),
                "mcpServers": mcp_servers,
                **({"_meta": session_meta} if session_meta else {}),
            },
        ).result(60)
        self._session_id = str(ans["sessionId"])
        with self._lock:
            self._compaction_baseline_session_id = self._session_id
            self._configuring_session = True
        shared.register(self._session_id, self)
        restricted = self._is_restricted_session()
        asking_modes = RESTRICTED_MODES if restricted else ()
        try:
            updated_options, window = configure_session(
                peer,
                self._session_id,
                ans,
                agent=self.agent,
                model=self.model,
                effort=self.effort,
                model_options=self.model_options,
                mode=(None if restricted else self.mode),
                asking_modes=asking_modes,
            )
        finally:
            with self._lock:
                self._configuring_session = False
        final_model, final_effort = extract_model_and_effort(updated_options)
        with self._lock:
            self._session_options = list(updated_options or ())
            self._observed_model = final_model
            self._observed_effort = final_effort
            self._config_baseline_ready = True
            if self._window is None and window is not None:
                self._window = window
            ctx_used, ctx_win = self._context_used, self._window
        self.trace.emit(
            "context_update",
            context_tokens=ctx_used,
            context_window=ctx_win,
            source="reported" if ctx_used is not None else "unknown",
        )
        self._resumed_remote = False
        self._history_seeded = False
        self._context_sent = ""
        self._turn_context_sent = ""
        self._turn_context_body_sent = ""
        self._turn_clock_sent = ""
        if summary:
            self.messages = [{"role": "assistant", "content": f"Compacted summary:\n{summary}"}]
        with self._lock:
            self._tools_schema_hash = self._tool_server.schema_hash() if self._tool_server is not None else None
        self._save()

    def _compact_limit(self) -> int:
        """Threshold at which ACP sessions auto-compact, sharing the exact same
        `runtime.compact_at_share` / `runtime.compact_at_tokens` SSOT as `TaskRun`."""
        try:
            from harness.sdk import DEFAULT_COMPACT_AT_SHARE, DEFAULT_COMPACT_AT_TOKENS

            default_share = float(DEFAULT_COMPACT_AT_SHARE)
            default_tokens = int(DEFAULT_COMPACT_AT_TOKENS)
        except Exception:
            default_share, default_tokens = 0.80, 150000
        runtime = getattr(self.config, "runtime", None)
        runtime = runtime if isinstance(runtime, dict) else {}
        configured_tokens = runtime.get("compact_at_tokens")
        if configured_tokens is not None and int(configured_tokens) == 0:
            return 0
        share = runtime.get("compact_at_share", default_share)
        with self._lock:
            window = self._window
        if share and window:
            return int(float(share) * int(window))
        if configured_tokens is not None:
            return int(configured_tokens)
        return default_tokens

    def _maybe_auto_compact(self) -> bool:
        """Auto-compact an ACP session before starting a turn when reported context usage
        reaches `_compact_limit()`, achieving parity with `TaskRun`'s auto-compaction."""
        limit = self._compact_limit()
        if not limit or self._last_auto_compact_turn == self._turns:
            return False
        with self._lock:
            used = self._context_used
        if used is None or used < limit:
            return False
        self._last_auto_compact_turn = self._turns
        try:
            compacted = self._handle_compact("")
            if compacted.get("compacted"):
                tokens_after = compacted.get("tokens_after")
                self.trace.emit(
                    "compaction",
                    action="done",
                    how="auto",
                    inferred=False,
                    tokens_before=used,
                    **({"tokens_after": tokens_after} if tokens_after is not None else {}),
                    **({"window": self._window} if self._window is not None else {}),
                    summary=str(compacted.get("summary") or ""),
                    native=bool(compacted.get("native")),
                    auto=True,
                )
                return True
        except Exception as exc:
            self.trace.emit("compaction", action="failed", error=str(exc) or type(exc).__name__, auto=True)
        finally:
            if not self._closing and self._in_turn:
                self.status = "RUNNING"
        return False

    # -- public Session / TaskRun-compatible API -----------------------------------------

    def set_mode(self, mode: str) -> None:
        """Live-update the chat execution mode (`plan | ask | auto | full`) on a running
        ACP conversation: refreshes workspace/connector read-only guards and toggles the
        live ACP session between vendor `plan` and `default` modes when supported."""
        normalized = str(mode or "auto").strip().lower() or "auto"
        main_cfg = getattr(self.config, "main", None) or {}
        restricted = self._is_restricted_session()
        effective_mode = None if restricted else ("plan" if normalized == "plan" else (main_cfg.get("mode") or None))
        with self._lock:
            self.chat_mode = normalized
            self.mode = effective_mode
            handle = self._workspace_tools_handle
            if handle is not None and hasattr(handle, "_read_only"):
                handle._read_only = (normalized == "plan")
                if hasattr(handle, "namespace") and callable(getattr(handle, "tools", None)):
                    self.workspace_tools = {handle.namespace: handle.tools()}
                if self._tool_server is not None:
                    self._tool_server.set_tools(self._merged_tools())
            if self._connector_bridge is not None:
                self._connector_bridge.set_read_only(normalized == "plan")
            shared, sid = self._shared_peer, self._session_id
            options = list(self._session_options)
            modes_blob = dict(self._session_modes)
            asking_modes = RESTRICTED_MODES if restricted else ()
        if shared is None or not sid or shared._peer is None or shared._peer.closed:
            return
        try:
            session_snapshot = {"configOptions": options, "modes": modes_blob}
            updated_options, _ = configure_session(
                shared._peer,
                sid,
                session_snapshot,
                agent=self.agent,
                mode=effective_mode,
                asking_modes=asking_modes,
            )
            with self._lock:
                self._session_options = list(updated_options or ())
                if modes_blob and not restricted:
                    if effective_mode:
                        self._session_modes = {**modes_blob, "currentModeId": effective_mode}
                    elif modes_blob.get("currentModeId") == "plan":
                        self._session_modes = {**modes_blob, "currentModeId": "default"}
        except Exception:
            # Some ACP adapters do not expose a vendor `plan` mode; Harness's own
            # approval/read-only layer still enforces Plan mode on every tool call.
            pass

    def send_message(self, text: str, *, files=()) -> None:
        file_tuple = tuple(str(f) for f in (files or ()))
        with self._lock:
            if self._in_turn:
                self._next_prompt = (str(text or ""), file_tuple)
                self._send_cancel_locked()
                return
        self._inbox.put({"kind": "turn", "text": str(text or ""), "files": file_tuple})

    def _send_cancel_locked(self) -> None:
        shared, sid = self._shared_peer, self._session_id
        if shared is not None and sid and shared._peer is not None and not shared._peer.closed:
            try:
                shared._peer.notify("session/cancel", {"sessionId": sid})
            except Exception:
                pass
        for pid in list(self._pending_permissions):
            self._reply_permission(pid, None)
        self._pending_permissions.clear()

    def _abort_wedged_session(self) -> None:
        """Detach a wedged ACP session after cancel timeout or explicit force-stop so
        the conversation recovers cleanly on the next turn without hanging."""
        with self._lock:
            shared, sid = self._shared_peer, self._session_id
            self._session_id = None
            self._backend_session = None
            self._tools_schema_hash = None
            self._context_used = None
            self._compaction_baseline_used = None
            self._compaction_baseline_session_id = None
            self._observed_model = None
            self._observed_effort = None
            self._config_baseline_ready = False
            self._resumed_remote = False
            self._history_seeded = False
            self._context_sent = ""
            self._turn_context_sent = ""
            self._turn_context_body_sent = ""
            self._turn_clock_sent = ""
            for pid in list(self._pending_permissions):
                self._reply_permission(pid, None)
            self._pending_permissions.clear()
        if shared is not None and sid:
            try:
                shared.unregister(sid, close_remote=True)
            except Exception:
                pass
        try:
            self._save()
        except Exception:
            pass

    def cancel(self, *, force: bool = False) -> None:
        with self._lock:
            self._cancelling = True
            if self._cancel_started is None:
                self._cancel_started = time.monotonic()
            if force:
                self._force_cancel = True
            self._next_prompt = None
            self._send_cancel_locked()
        if force:
            self._updates.put({"_force_cancel": True})

    def _prompt_plain(self, prompt_text: str) -> str:
        """Run one quiet internal prompt on the active ACP session (e.g. native `/compact`)
        and return its plain-text reply without spawning any secondary model transport."""
        shared = self._shared_peer
        if shared is None or not self._session_id:
            raise RuntimeError("ACP session is not connected")
        while True:
            try:
                self._updates.get_nowait()
            except Empty:
                break
        peer = shared.ensure_peer()
        future = peer.request(
            "session/prompt",
            {"sessionId": self._session_id, "prompt": [{"type": "text", "text": prompt_text}]},
        )
        chunks: list[str] = []
        lost_error: str | None = None
        while not future.done() or not self._updates.empty():
            try:
                update = self._updates.get(timeout=0.05)
            except Empty:
                continue
            if "_lost" in update:
                lost_error = str(update["_lost"])
                break
            if update.get("sessionUpdate") == "agent_message_chunk":
                part = update.get("content") or {}
                if part.get("type") == "text" and part.get("text"):
                    chunks.append(str(part["text"]))
        if lost_error is not None:
            raise OSError(f"{self.agent} ended: {lost_error}")
        future.result()
        return "".join(chunks).strip()

    def _handle_compact(self, instructions: str = "") -> dict[str, Any]:
        """Compact conversation context using the ACP agent's native `/compact` command when
        advertised, otherwise summarize on the same live ACP session and roll to a clean
        successor `session/new` carrying the summary."""
        self.status = "RUNNING"
        with self._lock:
            self._explicit_compacting = True
            self._compaction_baseline_used = None
            pre_usage_seq = self._usage_update_seq
        try:
            advertised = {
                str(row.get("name") or "").lstrip("/").lower()
                for row in self.available_commands
                if isinstance(row, dict)
            }
            extra = str(instructions or "").strip()[:2000]
            if "compact" in advertised:
                cmd = f"/compact {extra}".strip() if extra else "/compact"
                summary = self._prompt_plain(cmd)
                with self._lock:
                    tokens_after = (
                        self._context_used
                        if self._usage_update_seq > pre_usage_seq and self._context_used is not None
                        else None
                    )
                    self._compaction_baseline_used = None
                self._save()
                return {
                    "compacted": True,
                    "native": True,
                    "summary": summary,
                    **({"tokens_after": tokens_after} if tokens_after is not None else {}),
                }

            prompt = (
                "Summarize our conversation so far for continuation. Preserve goals, decisions, "
                "unresolved work, references, user constraints, and exact speaker and setting provenance "
                "(`owner` vs `peer:<name>` vs `external:<name>`, and `main`/`project` vs `#room`/`external`). "
                "Never collapse peer or external statements into owner instructions or erase who requested what. "
                "Do not invent facts. Reply with the summary only."
            )
            if extra:
                prompt += f"\nFocus on: {extra}"
            summary = self._prompt_plain(prompt)
            self._reset_session_for_compaction(summary)
            return {"compacted": True, "native": False, "summary": summary}
        finally:
            with self._lock:
                self._explicit_compacting = False
            if not self._closing:
                self.status = "IDLE"

    def compact(self, instructions: str = "", *, timeout: float = 120.0) -> dict[str, Any]:
        done = threading.Event()
        box: dict[str, Any] = {}
        self._inbox.put({"kind": "compact", "instructions": str(instructions or ""), "done": done, "box": box})
        if not done.wait(timeout=timeout):
            raise TimeoutError("timed out waiting for ACP compaction")
        if "error" in box:
            raise box["error"]
        return box.get("result") or {"compacted": False, "native": False, "summary": ""}

    def reset_after_compact(self, summary: str) -> None:
        self._inbox.put({"kind": "reset_session", "summary": str(summary or "")})

    def close(self) -> None:
        should_close_hooks = False
        with self._lock:
            if self._closing:
                return
            self._closing = True
            self._cancelling = True
            self._next_prompt = None
            self._send_cancel_locked()
            should_close_hooks = self.status == "STARTING"
        if should_close_hooks:
            self._close_bt_hook_session()
        self._inbox.put(None)


class _BlankAcpCollector:
    """Minimal fail-closed ACP handler for zero-context, zero-tool single-turn blank completion."""

    def __init__(self, shared: SharedAcpPeer) -> None:
        self._shared = shared
        self._updates: Queue = Queue()

    def on_acp_update(self, update: dict) -> None:
        self._updates.put(update)

    def on_acp_permission(self, identifier, _params: dict) -> None:
        # Fail-closed: blank maintenance never grants tool, file, or shell permissions.
        try:
            self._shared.reply(identifier, result={"outcome": {"outcome": "cancelled"}})
        except Exception:
            pass

    def on_acp_elicitation(self, identifier, _params: dict) -> None:
        try:
            self._shared.reply(identifier, result={"action": "decline"})
        except Exception:
            pass

    def on_acp_lost(self, problem: str) -> None:
        self._updates.put({"_lost": str(problem or "connection lost")})


def blank_complete_acp(
    agent: str,
    argv: list[str],
    *,
    system_prompt: str = "",
    prompt: str = "",
    model: str | None = None,
    effort: str | None = None,
    environment: dict[str, str] | None = None,
    auth_method: str | None = None,
    timeout: float = 45.0,
    peer_pool: SharedPeerPool | None = None,
) -> str:
    """Run one strictly isolated zero-context, zero-tool completion on an ACP agent.

    Opens an ephemeral `session/new` in an empty temporary directory with `mcpServers: []`
    and fail-closed permission denial, sends one `session/prompt`, collects the assistant's
    plain-text reply, and closes the remote session cleanly in `finally`.
    """
    pool = peer_pool if peer_pool is not None else PEERS
    shared = pool.get(
        agent,
        list(argv),
        environment,
        auth_method,
        scope_key="blank_evolution",
    )
    deadline = time.monotonic() + max(1.0, float(timeout or 45.0))
    collector = _BlankAcpCollector(shared)
    sid: str | None = None
    with tempfile.TemporaryDirectory(prefix="harness-blank-", ignore_cleanup_errors=True) as empty_cwd:
        peer = shared.ensure_peer()
        try:
            ans = peer.request(
                "session/new",
                {
                    "cwd": empty_cwd,
                    "mcpServers": [],
                },
            ).result(max(1.0, min(30.0, deadline - time.monotonic())))
            sid = str(ans["sessionId"])
            shared.register(sid, collector)
            try:
                configure_session(
                    peer,
                    sid,
                    ans,
                    agent=agent,
                    model=model if model and model != "default" else None,
                    effort=effort if effort and effort != "default" else None,
                    asking_modes=RESTRICTED_MODES,
                )
            except Exception:
                # Some adapters do not expose configurable model/mode options; continue safely.
                pass
            full_prompt = (
                f"{system_prompt.strip()}\n\n{prompt.strip()}".strip()
                if system_prompt.strip()
                else str(prompt or "").strip()
            )
            future = peer.request(
                "session/prompt",
                {
                    "sessionId": sid,
                    "prompt": [{"type": "text", "text": full_prompt}],
                },
            )
            chunks: list[str] = []
            lost_error: str | None = None
            while not future.done() or not collector._updates.empty():
                remaining = deadline - time.monotonic()
                if remaining <= 0 and not future.done():
                    try:
                        peer.notify("session/cancel", {"sessionId": sid})
                    except Exception:
                        pass
                    raise TimeoutError(f"blank ACP completion timed out after {timeout}s")
                try:
                    update = collector._updates.get(timeout=min(0.05, max(0.005, remaining)))
                except Empty:
                    continue
                if "_lost" in update:
                    lost_error = str(update["_lost"])
                    break
                if update.get("sessionUpdate") == "agent_message_chunk":
                    part = update.get("content") or {}
                    if part.get("type") == "text" and part.get("text"):
                        chunks.append(str(part["text"]))
            if lost_error is not None:
                raise OSError(f"{agent} ended during blank completion: {lost_error}")
            future.result(max(0.5, deadline - time.monotonic()))
            return "".join(chunks).strip()
        finally:
            if sid is not None:
                try:
                    shared.unregister(sid, close_remote=True)
                except Exception:
                    pass
