"""One conversation with one model: turns in it, model decisions and Automatic Control.

A conversation starts with one model. Every program the model writes runs as a unit of its
own in the kernel (runtime/execution/kernel.py): the model's call comes back at once, with
the program's result when it was over within a short grace, else with its handle, and the
result reaches the model when the unit ends. What reaches the model by itself (a message,
an event, a unit's end, a note of the host) is a notice in one queue with a priority
(runtime/decision/notices.py): `now` sets a reply made before it aside, `next` is told with
the next call, `later` after the model's next wait. One place tells the model with each
call (_deliver): what its last reply came to, the notices, and how things stand now.

A turn is the model's work from what started it (the instruction, a message, a unit's end,
an event) to its answer: a reply that is text, with no program and no wait (<finish> and a
program's finish() are that same answer). A limit (model calls and wall time, both of the
turn; cost, of the conversation), an error, an interrupt and the environment's end end a
turn too. Every turn ends with a result record (decisions.TURN_ENDS); then the conversation
is IDLE and keeps its messages, the kernel's namespace, rules, facts and the environment.
The units still running after an answer go on, and what reaches the model starts the next
turn. Only the user or the host ends the conversation (close()), or a kernel that died.
Without a user (interactive False: a benchmark's run) the turns are the same, and nobody
is there to start one: the run ends with a turn that ended for anything but an answer, and
with an answer when no program of the model still runs (while one runs the run waits, and
what reaches the model starts the next turn). Its limits (the model's calls, the wall
time) are the run's, kept over all its turns.

A conversation with a user writes what continues it in another process as it goes
(conversation.json beside its trace: its messages, what the user said, its facts): a
TaskRun given that (`restore`: saved()) goes on in the same directory and trace with a new
kernel, and tells the model what died with the old process.
"""

import base64
from graphlib import TopologicalSorter
import hashlib
import json
import logging
from contextlib import contextmanager
from pathlib import Path
import threading
import time
import traceback
from types import SimpleNamespace
import uuid

from harness.runtime.decision import loop as decisions
from harness.runtime.decision.messages import (_inbox_parts, content_parts, reflex_text, report_parts, taken_text,
                                               without_pictures)
from harness.runtime.decision.notices import LATER, NEXT, NOW, PRIORITIES, Notice, Notices
from harness.runtime.execution.results import _taken_over, _cell_usage, _wrap_up
from harness.runtime.safety.approval import CONFIRMATION_POLICIES
from harness.runtime.status import Closed, Interrupted

from harness.bench import bench_names, bench_spec
from harness.space import PROTOCOL_VERSION as SPACE_PROTOCOL
from harness.space.environment import SpaceEnvironment
from harness.core.media import write_episode_videos
from harness.core import atomic_write, sha256
from harness.core.http import Preempted
from harness.core.trace import Trace, context_summary, provenance, write_json
from harness.core.wait import cap_timeout, time_expired
from harness.embodiments import KINDS as EMBODIMENT_KINDS, embodiment_kind
from harness.runtime.decision.thoughts import Thought, ThoughtCancelled, ThoughtQueue, complete_options
from harness.runtime.execution.kernel import DEFAULT_BOOTSTRAP, Kernel, KernelDied, kernel_python
from harness.runtime.learning.library import SECTIONS, admitted_by, eligible, executable, library_for
from harness.runtime.task import context as memory_view
from harness.runtime.task.context import WorkingMemory
from harness.runtime.learning.usage import fold_uses
from harness.runtime.decision.messages import (EMBODIMENT_TEXT, attachment_parts, cell_feedback, image_parts,
                                               prune_images, prune_views, state_text, steps_text, text_only,
                                               unit_feedback, unit_text, view_parts)
from harness.runtime.events import EVENTS
from harness.runtime.status import ERROR, FINISHED, IDLE, PAUSED, RUNNING, STATUSES, WAITING_FOR_CONFIRMATION
from harness.runtime.learning.active import sandbox_of
from harness.runtime.reactive.tree import told as tree_told
from harness.runtime.decision.messages import (chunk_messages_by_tokens, clear_results, latest, recent_start,
                                               strip_clock_header, strip_prior_turn_reasoning, tokens as message_tokens,
                                               wake_context_update)
from harness.runtime.decision.model import is_context_overflow, parse_context_overflow_limit
from harness.runtime.decision.protocol import (DIRECT_KINDS, KINDS, ProtocolError, looks_like_action,
                                               parse_reply, stream_reply_text, wait_check, wait_seconds)
from harness.runtime.decision.tools import build_native_tools, validate_tool_arguments

import harness.runtime.learning.views as library_view


# What continues a conversation in another process, in its directory.
CONVERSATION_FILE = "conversation.json"
# Everything the model was told and everything it replied, in order, one JSON line each
# ({"time", "role", "text", "images"}): compaction never rewrites it, and the summary that
# stands in for the earlier part of the conversation names it (decisions.COMPACTED), as
# Claude Code names its transcript.
RECORD_FILE = "record.jsonl"
# What changes in the instructions while the conversation runs, told with the model's next call.
PROMPT_ADDED = "From now on, in addition to your instructions:\n{text}"
PROMPT_REMOVED = "This part of your instructions no longer holds:\n{text}"
LIBRARY_CHANGED = ("The entries of your library in force changed. This list replaces the one in your instructions:\n"
                   "{text}")
# Maximum consecutive unexpected Python kernel crashes before failing closed (Axiom F6).
MAX_CONSECUTIVE_KERNEL_CRASHES = 3


def _guide_page(file) -> str:
    """A page of instructions the model read on demand (Session.guide), from its file."""
    return Path(file).read_text(encoding="utf-8")


def _models(unit) -> bool:
    """Whether a unit that runs is the model's own program: a program, and not the program
    of a node of the tree of reflexes (those are told as the reflexes they are)."""
    return unit.get("kind") == "program" and not unit.get("rule")


def saved(directory) -> dict | None:
    """What the conversation in `directory` kept to be continued (TaskRun's `restore`):
    {"messages", "said", "facts", "units", "turns", "summary"}; None when it kept nothing."""
    try:
        kept = json.loads((Path(directory) / CONVERSATION_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return kept if isinstance(kept, dict) and isinstance(kept.get("messages"), list) and kept["messages"] else None


class TaskRun:
    """One episode of `config.task` with `seed`, its trace and files under `directory`.
    `chat`, `verifier` and `environment` replace the configured models and worker.
    `interactive`: a user takes part (see the module docstring); `confirmation`: one of
    CONFIRMATION_POLICIES; `instruction`: the user's own instruction in place of the
    task's (the evaluator's outcome still scores the task). `agents` (runtime/task/delegation.py)
    starts the sub-agents its programs ask for; `parent`: the agent that started this one.
    `restore`: what an earlier process kept of this conversation (saved(directory)): it goes
    on from there, in the same directory and trace.
    Managed workspaces are acquired by the host before the conversation starts."""

    def __init__(self, config, seed: int, directory, *, chat=None, verifier=None, environment=None,
                 interactive: bool = False, confirmation: str = "never", instruction: str | None = None,
                 agents=None, parent=None, memory=None, restore: dict | None = None):
        from copy import copy

        from harness.config.agent import resolve_for
        from harness.runtime.task.delegation import NO_DEEPER, SUB_AGENT_PROMPT

        if confirmation not in CONFIRMATION_POLICIES:
            raise ValueError(f"confirmation must be one of {CONFIRMATION_POLICIES}")
        # The configuration as given: a sub-agent's is a copy of it.
        self.base_config = config
        self.parent = parent
        self.depth = parent.depth + 1 if parent is not None else 0
        self.agents = agents
        roles = {"main": config.main, "verifier": config.verifier}
        self._skills = resolve_for(config.runtime, roles, config.embodiment).enabled
        # Working state belongs to this task; sharing requires an explicit argument.
        self.working_memory = memory if memory is not None else WorkingMemory()
        self._active_library = {}
        self._skipped_startup_library = []
        self._library_prompt = ""
        from harness.runtime.safety.permissions import Programs

        self.programs = Programs(self)
        # The tokens of context the model's last call read and wrote (what compaction goes
        # by), the summaries in a row the model did not give, and the learning report as
        # the model was last told it.
        self._context_tokens, self._compact_failures, self._learning_told = 0, 0, None
        # When the model last replied (what clearing old results goes by).
        self._replied_at = None
        # The pace of the model's replies against its programs: the seconds no program of
        # the model ran (in all, and since when none runs), that count when its call was
        # made, and of its last reply how long it took and how long nothing ran meanwhile.
        self._still_total, self._still_since, self._still_at_call, self._reply_pace = 0.0, None, 0.0, None
        # The waits of the model while a program of its own ran, since its last program: how
        # many, and their seconds in all (told with the pace).
        self._waits = (0, 0.0)
        # The questions programs asked with decide() and the model has not answered, oldest first.
        self._asked = []
        self._captured_library = None
        self._activation_queue = {}
        self._activation_interrupt = 0
        self._fixture_attempts = set()
        # What the host allows for admitting learned code (learner.ADMISSION): set by the host
        # that starts the conversation from the user's setting learning.admission; None is
        # $HARNESS_LEARNING_ADMISSION, else "fixture". Never part of the run's configuration.
        self.library_admission = None
        self._admission_level = None
        self._trial_interrupted = set()
        self._fixture_status = "unchecked"
        self._fixture_descriptions = []
        self._fixture_feedback = {}
        self._reflected_cells = 0
        self._recall_library = []
        self._recall_since = None
        self._admissions = parent._admissions if parent is not None else {}
        self._admission_lock = parent._admission_lock if parent is not None else threading.Lock()
        table = config.runtime.get("library") or {}
        config = copy(config)
        if table and table.get("learn") == "on":
            config.system_prompt = config.base_prompt
        grace = config.runtime.get("turn_grace_seconds", decisions.TURN_GRACE_SECONDS)
        if isinstance(grace, bool) or not isinstance(grace, (int, float)) or grace < 0:
            raise ValueError(f"runtime.turn_grace_seconds must be a number of seconds >= 0, got {grace!r}")
        told = config.runtime.get("tell_budget", "never")
        if told not in decisions.TELL_BUDGET:
            raise ValueError(f"runtime.tell_budget must be one of {decisions.TELL_BUDGET}, got {told!r}")
        # Whether the model is told what the run has left (its calls, its steps, its time).
        self._budget_told = told == "always"
        purpose = config.runtime.get("purpose", "required")
        if purpose not in decisions.PURPOSES:
            raise ValueError(f"runtime.purpose must be one of {decisions.PURPOSES}, got {purpose!r}")
        # Whether a program that does not say what it is for is started.
        self._purpose_required = purpose == "required"
        rt_ctrl = config.runtime.get("realtime_control")
        if rt_ctrl is not None and not isinstance(rt_ctrl, bool):
            raise ValueError(f"runtime.realtime_control must be a boolean, got {rt_ctrl!r}")
        # Whether running programs trigger continuous-control after("e1") pipelining and
        # reply-pace coaching (true for embodied continuous control; false for interactive
        # chat/workspace runs where background work stays opt-in and neutral).
        self._realtime_control = self._purpose_required if rt_ctrl is None else rt_ctrl
        trials = config.runtime.get("reflex_method", "required")
        if trials not in decisions.REFLEX_METHOD:
            raise ValueError(f"runtime.reflex_method must be one of {decisions.REFLEX_METHOD}, got {trials!r}")
        # The pages of instructions the model read (guide(name); name -> the page's file), in
        # the order it first read them: named after a summary, and kept with the
        # conversation, so that a process that continues it starts with them read.
        self._guides_read = {str(name): str(file) for name, file in ((restore or {}).get("guides") or {}).items()}
        longest = config.runtime.get("longest_wait_seconds", decisions.LONGEST_WAIT_SECONDS)
        if isinstance(longest, bool) or not isinstance(longest, (int, float)) or longest <= 0:
            raise ValueError(f"runtime.longest_wait_seconds must be a number of seconds > 0, got {longest!r}")
        thinking = self.thinking_level = str(config.runtime.get("thinking") or "model")
        if thinking not in decisions.THINKING:
            raise ValueError(f"runtime.thinking must be one of {tuple(decisions.THINKING)}, got {thinking!r}")
        if thinking != "model":
            config = copy(config)
            config.main = decisions._thinking(config.main, thinking)
            if thinking in ("none", "low"):
                config.system_prompt += decisions.THINK_BRIEFLY
                config.base_prompt += decisions.THINK_BRIEFLY
        if interactive:
            config = copy(config)
            if parent is None:
                role_prompt = decisions.INTERACTIVE_PROMPT
            else:
                deepest = agents is None or self.depth >= agents.max_depth
                role_prompt = SUB_AGENT_PROMPT + (
                    NO_DEEPER if deepest and "agents" in (config.runtime.get("skills") or []) else "")
            config.system_prompt += role_prompt
            config.base_prompt += role_prompt
        self.config = config
        self.seed = seed
        self.directory = directory
        self.program_directory: Path | None = None
        self.interactive = interactive
        self.confirmation = confirmation
        self.instruction = instruction
        self.chat, self.verifier, self.env = chat, verifier, environment
        raw_window = (config.main or {}).get("context_window") or getattr(chat, "context_window", None)
        self._context_window = (
            int(raw_window)
            if isinstance(raw_window, (int, float)) and not isinstance(raw_window, bool) and int(raw_window) > 0
            else None
        )
        self._turn_replies = 0
        self.trace = Trace(directory, EVENTS, append=restore is not None)
        self._restore = restore
        if restore is not None:
            # Its last summary said it had ended: it is open again, so nothing takes it for ended.
            write_json(directory / "summary.json", {**(restore.get("summary") or {}), "open": True})
        # The facts of its programs as the kernel reports their changes: kept to be restored.
        self._facts = dict((restore or {}).get("facts") or {})
        self.status = IDLE
        self.messages = []
        # The instruction files read (instructions.Loaded, one per folder) and the directories
        # below the folder whose files a program's touch brought in (_instructions_touched).
        self.instructions, self._instructions_told = [], set()
        self.kernel = None
        self._lazy_kernel = bool(config.runtime.get("lazy_kernel", False))
        self._kernel_factory = None
        self._kernel_lock = threading.Lock()
        self._consecutive_kernel_crashes = 0
        self.host_tools = None
        self.system_extra = None
        self.turn_context = None
        self._frozen_system_extra: str | None = None
        self._last_turn_context: str = ""
        self._last_turn_context_body: str = ""
        self._last_turn_clock: str = ""
        self._pre_turn_context: tuple[str, str, str] | None = None
        self.on_live = None
        self.on_turn_done = None
        self.turn_whose = "owner"
        self.authority = str(config.runtime.get("authority") or "owner")
        self.shared_room = bool(config.runtime.get("shared_room"))
        self.allow_native_python = not (self.shared_room or self.authority == "other")
        self.allow_silent_turn: bool = True
        if self.shared_room or self.authority == "other":
            if "mcp" in self.config.runtime:
                self.config.runtime = {k: v for k, v in self.config.runtime.items() if k != "mcp"}
        self.chat_mode = str(config.runtime.get("chat_mode") or "auto")
        self.spending_source = None
        self.approval_handler = None
        self.action_guard = None
        self._silent_done_note: str | None = None
        self._turn_msg_start: int = 0
        self._native_host_map: dict[str, tuple[str, str]] = {}
        self._active_kinds: tuple[str, ...] = KINDS
        self.idle_hibernate_seconds = None
        self.episode = None
        self.summary = None
        self._condition = threading.Condition()
        # What reaches the model by itself: one queue (runtime/decision/notices.py). With it:
        # what the model's last output came to (told first with its next call), the
        # priority down to which that call is told the queue, the kinds of notices told
        # that no reply has answered yet with the events among them, how many notices
        # set a call aside, and the state as the kernel last reported it.
        self._notices = Notices()
        self._outcome = []
        self._upto = LATER
        self._unanswered = set()
        self._told_events = []
        # The events told and not answered yet, by (kind, source): one that comes again
        # meanwhile tells nothing new.
        self._told_sources = set()
        # Whether the call in flight answers an event told at once (priority `now`): another
        # such event does not set it aside, it comes with the next call.
        self._told_urgent = False
        self._urgent = 0
        self._state_now = None
        self._pause = False
        self._closing = False
        # The user asked to end the turn that runs (cancel()).
        self._interrupt = False
        # The user ended the turn a message they sent waits to start (cancel() while IDLE).
        self._queued_interrupt = False
        self._decision = None
        # Of the turn that runs: when it began, the time it waited for the user, the
        # model's calls before it, and how many turns began.
        self._turn_began = None
        # (Whether the turn's result record is written already: a run without a user that
        # waited after an answer for its programs, and ended with nothing more.)
        self._turn_told = False
        self._waited = 0.0
        self._calls_before = 0
        self._turns = 0
        self._program_span = None
        # The model's units that run ({unit id: {"name", "kind", "cell", "started"}}), its
        # programs whose result has not come ({the kernel's cell: {"number", "code", "action",
        # "span", "unit"}}), and how long a program may hold the model's turn before the
        # turn comes back with its handle.
        self._units = {}
        self._programs = {}
        self._grace = float(grace)
        # What a <wait> of the model without a time lasts.
        self._longest_wait = float(longest)
        # A unit ended the turn: "episode_ended", or ("finished", the summary its finish() gave).
        self._run_end = None
        # The model's call count when the learned policy first ran (runtime.post_policy_calls).
        self._post_from = None
        self._request = None
        self._revision = 0
        self._inbound = None     # the listener its worker tells through (runtime/task/inbound.py)
        self._seen_events = set()
        self._thoughts = ThoughtQueue(self._condition, on_exit=self._came_back, trace=self.trace)
        self._cancelled_origins = set()
        self._logged = 0
        self._replaces = 0
        # How much of the history the record file has: the messages written, and of the last
        # of them, when it is one the model is told, how many parts.
        self._recorded, self._recorded_last = 0, None
        # When each kind of event (its kind and source) was told to the model in this run.
        self._event_times = {}
        # The model's plan as it last stood (the checklist skill's `plan` note), and the model
        # call at which it last touched it or was last shown it.
        self._plan_steps, self._plan_call = [], 0
        # The values the state's situation (the profile's "situation") has had in this run, the
        # last of them last.
        self._situation_values = []
        # What the user said, in order: the instruction, then every message.
        self._said = []
        # The physical-input request waiting for the user's answer.
        self._physical = None
        self._program_approval_id = None
        self._host_tool = None
        self._worker_approvals = {}
        self._worker_slot = threading.BoundedSemaphore(1)
        self.mcp_prepare = None
        self.mcp_authorize = parent.mcp_authorize if parent is not None else None
        self._mcp_slot = threading.BoundedSemaphore(16)
        self._mcp_cancelled = set()
        self._mcp_entries = set()
        self.mcp_resources = parent.mcp_resources if parent is not None else None
        self._managed_workspace = self._managed_dispatcher = None
        # Other environments this conversation may take, and its sub-agents on request
        # (runtime/task/environments.py): the session host's, None where there is none.
        self.environments = None
        # Skills the user switched on while it runs: loaded between programs.
        self._skills_due = []
        # How views reach the model. A configuration that declares runtime.cameras has a
        # standing watch from the opening message on (an evaluation's observation contract:
        # every turn carries those cameras, keep_images of them stay). Any other looks on
        # the model's demand: text every turn, a view only when a program looked (look,
        # watch), kept for `_view_keep` replies or while pinned (the model says).
        self._standing = "cameras" in config.runtime
        self._view_keep, self._view_pins = 1, set()
        # A main model that reads no images gets none (its role's `images` is false).
        self._images = config.main.get("images") is not False
        # {session, agent} in a sessions registry (host/sessions.py).
        self.identity = None
        # Sub-agents: their models, this agent's workspace kind, what its sub-agents spent and
        # it charged its parent, and its result and question for its parent.
        self.agent_chat, self.agent_verifier = chat, verifier
        self.workspace_kind = None
        place = EMBODIMENT_KINDS[config.embodiment].place if config.embodiment in EMBODIMENT_KINDS else ""
        if self.agents is None and parent is None and place and "agents" in (config.runtime.get("skills") or []):
            # Its kind gives the sub-agents a place (a kind with one body: its sub-agents
            # only look, at a view of this episode, and never act).
            import importlib

            from harness.runtime.task.delegation import Agents

            module, _, name = place.partition(":")
            self.agents = Agents(place=getattr(importlib.import_module(module), name)())
            self.workspace_kind = self.agents.place.kinds[0] if self.agents.place.kinds else None
        self.agents_usage = {"started": 0, "model_calls": 0, "cost_usd": 0.0}
        self._charged = (0, 0.0)
        self._iterations = 0
        self.result = None
        self.waiting_since = None
        self.trace.context = self._who

    def _local_exec_disabled(self) -> bool:
        """True when local shell/python execution must not be exposed or invoked
        (shared multi-participant rooms or non-owner `authority == 'other'` turns)."""
        return bool(
            not getattr(self, "allow_native_python", True)
            or getattr(self, "shared_room", False)
            or getattr(self, "authority", "owner") == "other"
        )

    def _who(self) -> dict:
        """What every record of the trace says of whose it is, once it is in a session."""
        identity = self.identity
        if not identity:
            return {}
        parent = (self.parent.identity or {}).get("agent") if self.parent is not None else None
        return {"who": {"session": identity.get("session"), "agent": identity.get("agent"),
                        "parent": identity.get("parent") or parent}}

    # What others call, from any thread.

    def send_message(self, text: str, sender: str = "user", files=(), *, prefill: str | None = None) -> None:
        """A message from the user (or `sender="parent"` from a parent agent, or `sender="internal"`
        for an autonomous internal thought continuation without `"Message from the user:"` wrapping):
        recorded now, told with the model's next call (a notice of priority `next`: the call in
        flight goes on; cancel() is what ends a turn)."""
        text, files = str(text).strip(), [str(path) for path in files or ()]
        if not text and not files and not prefill:
            return
        parts = attachment_parts(files)
        with self._condition:
            if self.status in (FINISHED, ERROR):
                raise RuntimeError("The episode has ended")
            said = " ".join([text] + [f"@{path}" for path in files]).strip()
            if sender != "internal":
                self._said.append(said if sender == "user" else f"(from the agent that started you) {said}")
            self.trace.emit("user_message", text=text, **({"files": files} if files else {}),
                            **({"sender": sender} if sender != "user" else {}))
            self._revision += 1
            if sender != "internal":
                if self._managed_dispatcher is not None:
                    # (The message stops no program; an approval asked before it is void.)
                    self._cancel_managed_worker_approvals("a new user message arrived")
                if self._physical is not None and self._physical["id"] in self._worker_approvals:
                    request = self._physical
                    self._worker_approvals.pop(request["id"])
                    self._physical = None
                    self._answer_physical(request, False, "once", "superseded by a user message")
                # (The roles' calls that judged without it are stale.)
                self._thoughts.cancel_where(
                    lambda item: item.role in ("verifier", "observer", "vlm", "pointer", "reflection"), "user message")
            # A new user/wake turn resets the per-turn system freeze and emits dynamic
            # turn context chronologically as a mid-conversation `role: "system"` message
            # right before the turn input (never mutating message #0).
            self._frozen_system_extra = None
            self._pending_prefill = str(prefill) if prefill else None
            tctx_block = ""
            if callable(self.turn_context):
                try:
                    tctx = str(self.turn_context() or "").strip()
                except Exception:
                    tctx = ""
                if tctx:
                    clock_line, body = strip_clock_header(tctx)
                    body_changed = (
                        body != self._last_turn_context_body
                        or (not body and tctx != self._last_turn_context)
                    )
                    force_full = sender != "internal" and getattr(self, "turn_whose", "owner") != "owner"
                    has_experience_delta = bool(
                        getattr(getattr(self.turn_context, "__self__", None), "_pending_experience_has_delta", False)
                    )
                    self._pre_turn_context = (
                        self._last_turn_context,
                        self._last_turn_context_body,
                        self._last_turn_clock,
                    )
                    if body_changed or force_full or has_experience_delta:
                        tctx_block = tctx
                        if (sender == "internal" and clock_line and body and self._last_turn_context_body
                                and not has_experience_delta):
                            update = wake_context_update(self._last_turn_context_body, body)
                            if update != body:
                                tctx_block = f"{clock_line}\n\n{update}"
                        self._last_turn_context = tctx
                        self._last_turn_context_body = body
                        self._last_turn_clock = clock_line
                    elif clock_line and clock_line != self._last_turn_clock:
                        self._last_turn_clock = clock_line
                        tctx_block = clock_line
            if tctx_block:
                self._put("turn_context", NEXT, tctx_block)
            self._put("message", NEXT, (sender, text, parts))

    def pause(self) -> None:
        """Pause: every unit of the model stops at its next execution step or wait, and
        nothing of it acts; the model is not called again until resume() or a message."""
        with self._condition:
            if self.status in (FINISHED, ERROR):
                return
            self._pause = True
            self._activation_interrupt += 1
            self._thoughts.cancel_where(lambda item: item.role == "reflection", "paused")
            if self._managed_dispatcher is not None:
                self._managed_dispatcher.stop()
            self._cancel_managed_worker_approvals("paused")
            kernel = self.kernel
            self._condition.notify_all()
        if self.agents is not None:
            self.agents.wake()
        self._drop_physical("paused")
        if kernel is not None:
            kernel.pause()

    def resume(self) -> None:
        """Go on after a pause."""
        with self._condition:
            self._pause = False
            kernel = self.kernel
            self._condition.notify_all()
        if kernel is not None:
            kernel.resume()

    def set_mode(self, mode: str) -> None:
        """Live-update the conversation execution mode (`plan | ask | auto | full`) on a
        running TaskRun without restarting the conversation or kernel."""
        normalized = str(mode or "auto").strip().lower() or "auto"
        with self._condition:
            self.chat_mode = normalized
            runtime = dict(self.config.runtime)
            runtime["chat_mode"] = normalized
            granted = [g for g in (runtime.get("granted") or ()) if g != "*"]
            if normalized == "full" and getattr(self, "authority", "owner") == "owner":
                granted.append("*")
            if granted:
                runtime["granted"] = granted
            else:
                runtime.pop("granted", None)
            self.config.runtime = runtime
            self._frozen_system_extra = None
        programs = getattr(self, "programs", None)
        if programs is not None and hasattr(programs, "granted"):
            with programs._lock:
                programs.granted.clear()

    def set_model(self, model: str | None = None, reasoning_effort: str | None = None) -> dict:
        """Change the main model (another id of its provider) or its reasoning effort (EFFORTS,
        "" for the provider's default; runtime.thinking still bounds it) from its next call on:
        a model_changed record. Returns the model and effort now."""
        from harness.runtime.decision.model import ChatModel

        main = dict(self.config.main)
        if model:
            main["model"] = str(model).strip()
        if reasoning_effort is not None:
            from harness.runtime.decision.model import valid_effort

            if not valid_effort(reasoning_effort):
                raise ValueError("invalid reasoning effort ID")
            main.pop("reasoning_effort", None)
            if reasoning_effort:
                main["reasoning_effort"] = reasoning_effort
        if self.thinking_level != "model":
            main = decisions._thinking(main, self.thinking_level)
        with self._condition:
            if self.status in (FINISHED, ERROR):
                raise RuntimeError("The episode has ended")
            chat = self.chat
            if chat is not None:
                if not isinstance(chat, ChatModel):
                    raise ValueError("this conversation's model is not one a model id names")
                # Its connection as it is (a provider's transport), with the new role.
                chat = ChatModel(main, transport=chat.transport)
            self.config.main = main
            if chat is not None:
                self.chat = chat
        changed = {"model": main["model"], "reasoning_effort": main.get("reasoning_effort")}
        self.trace.emit("model_changed", **changed)
        return changed

    @property
    def waiting_for(self) -> str | None:
        """What the conversation waits for the user to approve, when it is physical input."""
        request = self._physical
        if request is None:
            return None
        where = request.get("app") or request.get("window") or "a window"
        return f"approval: physical input in {where} ({'/'.join(request.get('actions') or [])})"

    @property
    def approval_id(self):
        with self._condition:
            return self._physical.get("id") if self._physical is not None else self._program_approval_id

    def confirm(self, accept: bool, reason: str = "", remember: str | None = None, *, request_id=None) -> None:
        """Answer a pending approval. A sensitive step requires its exact request ID."""
        from harness.runtime.safety.input import REMEMBER

        with self._condition:
            request = self._physical
            if request_id is not None and request_id != self.approval_id:
                raise RuntimeError("The approval request is no longer pending")
            if request is None:
                if self.status != WAITING_FOR_CONFIRMATION or self._program_approval_id is None or self._decision is not None:
                    raise RuntimeError("No program is waiting for confirmation")
                self._decision = (bool(accept), str(reason or ""))
                self._condition.notify_all()
                return
            if request.get("sensitive") and request_id != request["id"]:
                raise RuntimeError("The sensitive approval requires its exact request id")
            if (remember or "once") not in REMEMBER:
                raise ValueError(f"remember is one of {', '.join(REMEMBER)}")
            host_tool = self._host_tool is not None and request is self._host_tool["request"]
            if host_tool and time.monotonic() >= self._host_tool["deadline"]:
                raise RuntimeError("The approval request expired")
            pending = self._worker_approvals.get(request["id"])
            if pending is not None:
                if not self._worker_approval_current(pending):
                    raise RuntimeError("The worker approval is no longer pending")
                pending["answer"] = (bool(accept), "once" if request.get("sensitive") else remember or "once")
            self._physical = None
            if host_tool:
                self._host_tool["decision"] = bool(accept)
                self._host_tool["reason"] = str(reason or "")
                self._answer_physical(request, accept, "once", reason, host_only=True)
                self._condition.notify_all()
                return
            if pending is not None and pending["workspace"] is not None:
                self._answer_physical(request, accept, "once", reason, host_only=True)
                if not accept:
                    self.cancel_worker_approval(pending, reason=reason or "the approval was refused")
                return
        self._answer_physical(request, accept, remember or "once", reason)

    # What a frontend may ask of it besides messages (the host's /api/conversations/cancel).
    capabilities = {"cancel_turn": True}

    def cancel(self, *, force: bool = False) -> None:
        """End the turn that runs: the call in flight is set aside, the model's units are
        cancelled immediately, and the conversation waits for the next message (nothing between
        turns). A message that waits to start a turn is that turn: it ends interrupted before the
        model is called, and the message stays in the history. With `force=True`, kills a wedged
        kernel process so a stuck tool cannot hold the turn."""
        with self._condition:
            if self.status == IDLE and not self._closing and self._message_waits():
                self._queued_interrupt = True
                self._condition.notify_all()
                return
            if self.status in (FINISHED, ERROR, IDLE):
                return
            if self._interrupt and not force:
                return
            self._interrupt = True
            self._revision += 1
            self._preempt("interrupted")
            self._cancel_precomputed("interrupted")
            self._cancel_managed_worker_approvals("interrupted")
            if self._host_tool is not None:
                self._host_tool["decision"] = False
                self._host_tool["reason"] = "interrupted"
            kernel = self.kernel
            self._condition.notify_all()
        self._drop_physical("interrupted")
        if kernel is not None:
            if force:
                kernel.kill()
            else:
                kernel.cancel()

    def close(self) -> None:
        """End the conversation: at once while it waits, else at the next step boundary."""
        with self._condition:
            self._closing = True
            if self._request is not None:
                self._preempt("conversation closed")
            self._cancel_precomputed("conversation closed")
            if self._managed_dispatcher is not None:
                self._managed_dispatcher.stop()
            self._cancel_managed_worker_approvals("closed")
            kernel = self.kernel
            self._condition.notify_all()
        if self.agents is not None:
            self.agents.wake()
        self._drop_physical("closed")
        if kernel is not None:
            # The run ends: so do its units.
            kernel.cancel()

    # Physical input the policy asks the user for (runtime/safety/input.py).

    def _register_worker_approval(self, request, tick, *, workspace=None):
        """Record a refusal from a host-authenticated worker call under the condition."""
        from harness.runtime.safety.approval import WORKER_APPROVAL_SECONDS

        now = time.monotonic()
        self._worker_approvals = {key: row for key, row in self._worker_approvals.items()
                                  if row["deadline"] > now and row["revision"] == self._revision}
        pending = {"request": request, "tick": tick, "workspace": workspace, "revision": self._revision,
                   "answer": None, "deadline": now + WORKER_APPROVAL_SECONDS}
        self._worker_approvals[request["id"]] = pending
        return pending

    def _worker_approval_current(self, pending):
        return (self._worker_approvals.get(pending["request"]["id"]) is pending
                and pending["revision"] == self._revision and time.monotonic() < pending["deadline"])

    def _claim_worker_retry(self, pending, action_id, step):
        """Consume consent once and recover the original tick payload under the condition."""
        if not (self._worker_approval_current(pending) and pending["answer"] and pending["answer"][0]
                and pending["request"].get("retry") == "host_tick" and action_id == pending["tick"]["action_id"]):
            return None
        identifier = pending["request"]["id"]
        del self._worker_approvals[identifier]
        return {**pending["tick"], "step": step, "request_id": identifier}

    def offer_managed_worker_approval(self, workspace, reply, tick):
        """Publish the private worker's attributed refusal through the normal host prompt."""
        from harness.runtime.safety.approval import SENSITIVE

        request = reply.get("approval")
        if (reply["executed"] or not isinstance(request, dict) or request.get("retry") != "host_tick"
                or request.get("sensitive") not in SENSITIVE or not isinstance(request.get("id"), str)
                or not request["id"] or not isinstance(request.get("target"), str)
                or not isinstance(request.get("actions"), list)
                or any(request.get(key) != tick[key] for key in ("episode_id", "execution_id", "action_id", "step"))
                or reply["state"]["step"] != tick["step"]):
            return None
        with self._condition:
            if (not self.interactive or self._managed_workspace is not workspace
                    or tick["episode_id"] != self.episode or self._closing or self._pause
                    or self.status != RUNNING or self._physical is not None or self._host_tool is not None
                    or self._managed_dispatcher.stopped()):
                return None
            pending = self._register_worker_approval(request, tick, workspace=workspace)
            self._physical_request(request)
            return pending

    def worker_approval_ready(self, pending):
        with self._condition:
            return not self._worker_approval_current(pending) or pending["answer"] is not None

    def claim_managed_worker_retry(self, pending, episode_id, step):
        with self._condition:
            if (self._managed_workspace is pending["workspace"] and not self._closing and not self._pause
                    and self.status not in (FINISHED, ERROR) and episode_id == self.episode == pending["tick"]["episode_id"]
                    and not self._managed_dispatcher.stopped()):
                if arguments := self._claim_worker_retry(pending, pending["tick"]["action_id"], step):
                    return arguments
            self.cancel_worker_approval(pending, reason="the approval expired or the action was interrupted")

    def _cancel_managed_worker_approvals(self, reason):
        for pending in tuple(self._worker_approvals.values()):
            if pending["workspace"] is not None:
                self.cancel_worker_approval(pending, reason=reason)

    def cancel_worker_approval(self, pending, *, reason):
        with self._condition:
            request = pending["request"]
            if self._worker_approvals.get(request["id"]) is not pending:
                return
            del self._worker_approvals[request["id"]]
            if self._physical is request:
                self._drop_physical(reason)
            threading.Thread(target=pending["workspace"].cancel_approval,
                             args=(request["id"], pending["tick"]), daemon=True).start()

    def _physical_request(self, request: dict) -> None:
        """A running program waits for the user's answer to a physical-input request: in
        an interactive conversation the user is asked; nobody is in an evaluation."""
        if not isinstance(request.get("id"), str):
            return
        with self._condition:
            managed = bool(getattr(self.env, "approval_key", None)) or (
                self.environments is not None and self.environments.any_managed())
            pending = None
            if managed or request.get("retry") in ("tick", "host_tick"):
                pending = self._worker_approvals.get(request["id"])
                if (pending is None or not self._worker_approval_current(pending) or pending["answer"] is not None
                        or self._pause or self._closing):
                    self._answer_physical(request, False, "once", "worker approval requires a trusted due receipt",
                                          update_status=False)
                    return
                offered = pending["request"]
                request = ({**offered, "scope": request["scope"], "why": str(request.get("why", ""))[:500]}
                           if request.get("scope") and not offered.get("sensitive") else offered)
            detail = ({"action_step": pending["tick"]["step"]}
                      if pending is not None and pending["workspace"] is not None else {})
            self.trace.emit("physical_request", **request, **detail)
            if not self.interactive:
                self._worker_approvals.pop(request["id"], None)
                self._answer_physical(request, False, "once", "nobody is there to ask in this run")
                return
            if self._physical is not None or self._host_tool is not None:
                self._answer_physical(request, False, "once", "another approval is pending", update_status=False)
                return
            self._physical = request
            self._set_status(WAITING_FOR_CONFIRMATION, reason="physical", request=request)
            handler = self.approval_handler
        if callable(handler):
            def _ask_physical():
                try:
                    accepted, reason = handler(request)
                except Exception as error:
                    accepted, reason = False, str(error)
                try:
                    self.confirm(bool(accepted), str(reason or ""), request_id=request.get("id"))
                except RuntimeError:
                    pass
            threading.Thread(target=_ask_physical, name="approval-delegate", daemon=True).start()

    def _answer_physical(self, request: dict, accept: bool, remember: str, reason: str = "",
                         *, update_status=True, host_only=False) -> None:
        if request.get("sensitive"):
            remember = "once"
        self.trace.emit("physical_answer", id=request.get("id"), accepted=bool(accept), remember=remember,
                        reason=str(reason or ""))
        if self.kernel is not None and not host_only:
            self.kernel.answer(request.get("id"), {"accept": bool(accept), "remember": remember,
                                                   "reason": str(reason or ""), "physical": True})
        with self._condition:
            waiting = update_status and self.status == WAITING_FOR_CONFIRMATION and self._decision is None
        if waiting and self.status not in (FINISHED, ERROR):
            self._set_status(RUNNING)

    def _drop_physical(self, why: str) -> None:
        """Pausing or closing answers no physical-input request: the program stops waiting."""
        with self._condition:
            request, self._physical = self._physical, None
            if self._pause or self._closing:
                self._worker_approvals.clear()
        if request is not None:
            self.trace.emit("physical_answer", id=request.get("id"), accepted=False, remember="once", reason=why)
            if self.status == WAITING_FOR_CONFIRMATION:
                self._set_status(RUNNING)

    def start(self) -> threading.Thread:
        """Run the episode on a thread of its own and return the thread."""
        self._set_status(RUNNING)
        thread = threading.Thread(target=self.run, name=f"conversation-{self.directory.name}", daemon=True)
        thread.start()
        return thread

    # The episode.

    @contextmanager
    def _span(self, lane: str, name: str, **detail):
        """Record the code inside as a span of the timeline (core/spans.py); yields a
        dict whose items go into its end record."""
        identifier = uuid.uuid4().hex[:12]
        self.trace.emit("span_start", id=identifier, lane=lane, name=name, parent=None, **detail)
        if lane == "program":
            self._program_span = identifier
        end = {}
        try:
            yield end
        except BaseException as error:
            end.setdefault("error", f"{type(error).__name__}: {error}"[:300])
            raise
        finally:
            if lane == "program":
                self._program_span = None
            self.trace.emit("span_end", id=identifier, **end)

    def _steps_shown(self) -> bool:
        """Whether the model is told the step count and what is left of the step budget: not
        when the worker keeps them to itself (profile steps_shown false: a practice segment,
        whose time limit the model must not play against)."""
        return (getattr(self, "profile", None) or {}).get("steps_shown", True) is not False

    def _kernel_span(self, record: dict) -> None:
        """A record from the kernel: a span (a skill's execution, a service call) under the
        program whose unit made it, a note, a unit's start or end."""
        record = dict(record)
        kind = record.pop("op")
        if kind == "worker_request":
            self._queue_host_request(record, worker=True)
            return
        if kind == "unit_end":
            self._unit_arrived(record)
            return
        if kind == "note":
            note = record.pop("kind", None)
            if note == "physical_request" and isinstance(record.get("request"), dict):
                self._physical_request(record["request"])
            elif note == "physical_cancel":
                with self._condition:
                    self._worker_approvals.pop(record.get("id"), None)
                    if self._physical is not None and self._physical["id"] == record.get("id"):
                        self._drop_physical(str(record.get("reason") or "execution ended"))
            elif note == "agents":
                self._agents_request(record)
            elif note == "environment":
                threading.Thread(target=self._environment_request, args=(record,), name="environment",
                                 daemon=True).start()
            elif note == "web":
                threading.Thread(target=self._web_request, args=(record,), name="web", daemon=True).start()
            elif note == "host_tool":
                threading.Thread(target=self._host_tool_request, args=(record,), name="host-tool", daemon=True).start()
            elif note == "program":
                # A step of a program on the machine (runtime/safety/permissions.py): answered
                # through the kernel, on a thread of its own (the user may be asked).
                threading.Thread(target=lambda: self.kernel is not None and self.kernel.answer(
                    record.get("id"), self.programs.handle(record)), name="program-step", daemon=True).start()
            elif note == "views":
                self._views_changed(record)
            elif note == "mcp_request":
                self._queue_host_request(record)
            elif note == "mcp_cancel":
                with self._condition:
                    self._mcp_cancelled.add(record["id"])
            elif note == "thought_cancel":
                with self._condition:
                    self._cancelled_origins.add(record["id"])
                    self._thoughts.cancel_where(lambda thought: thought.origin == record["id"], "caller stopped")
            elif note in ("library", "thought") and record.get("action") != "test":
                if note == "thought":
                    with self._condition:
                        record["revision"] = self._revision
                handle = self._library_request if note == "library" else self._thought_request
                threading.Thread(target=handle, args=(record,), name=note, daemon=True).start()
            elif note == "library_use":
                record.pop("time", None)
                self.trace.emit("library_use", **record)
            elif note == "decide":
                self._decide_request(record)
            elif note == "escalation":
                event = record.get("event") or {}
                told = event.get("detail") or {}
                if event.get("source") == "space" and told.get("told"):
                    # What the environment tells, no reflex answering it: to the model, as a message.
                    data = told.get("data") or {}
                    try:
                        self.tell(data.get("content"), data.get("source"))
                    except RuntimeError:
                        pass
                else:
                    self._escalation(record)
            elif note == "memory":
                self._memory_request(record)
            elif note == "reflexes":
                # How the tree of reflexes stands (runtime/reactive/tree.py tell): told with every turn.
                with self._condition:
                    self._reflex_nodes = dict(record.get("nodes") or {})
            elif note == "state":
                # The state as the kernel last had it (runtime/execution/session.py): told with every call.
                with self._condition:
                    self._state_now = record.get("state")
                    # What the units that run say of themselves (until(report=)).
                    for identifier, says in (record.get("says") or {}).items():
                        if identifier in self._units:
                            self._units[identifier]["says"] = says
                self._situation_seen(record.get("state"))
            elif note == "preempted":
                self._taken(record)
            elif note == "held_back":
                self._held_back(record)
            elif note == "waiting":
                # A program of the model waits in after() for another unit to end (on), or no longer does.
                with self._condition:
                    unit = self._units.get(record.get("unit"))
                    if unit is not None:
                        if record.get("on"):
                            unit["waits_for"] = record["on"]
                        else:
                            unit.pop("waits_for", None)
            elif note == "priority":
                # A program said with what priority it holds the environment (at_priority).
                with self._condition:
                    if record.get("unit") in self._units:
                        self._units[record["unit"]]["priority"] = record.get("priority")
            elif note == "fact":
                record.pop("time", None)
                data = record.pop("data", None)
                with self._condition:
                    if record.get("dropped"):
                        self._facts.pop(record.get("name"), None)
                    elif data is not None:
                        self._facts[record["name"]] = json.loads(data)
                self.trace.emit("fact", **record)
            elif note in EVENTS:
                if note == "plan":
                    with self._condition:
                        self._plan_steps = [dict(step) for step in record.get("steps") or ()]
                        self._plan_call = self.summary["model_calls"] if self.summary is not None else 0
                if note == "call_paused":
                    # A reflex took the environment from this unit, which goes on afterwards.
                    with self._condition:
                        unit = self._units.get(record.get("unit"))
                        if unit is not None:
                            by = str(record.get("rule") or record.get("by_name") or record.get("by"))
                            paused = unit.setdefault("paused_by", {})
                            paused[by] = paused.get(by, 0) + 1
                if note == "program_output":
                    with self._condition:
                        unit = self._units.get(record.get("unit"))
                        if unit is not None and "printed" in unit:
                            unit["printed"] = time.time()
                record.pop("time", None)
                self.trace.emit(note, **record)
                if note == "guard" and self.summary is not None:
                    self.summary["guard_triggers"] += 1
            return
        if kind in ("entry_start", "entry_end"):
            with self._condition:
                if kind == "entry_start":
                    self._mcp_entries.add(record["id"])
                    if record.get("kind") in ("program", "agent"):
                        self._units[record["id"]] = {"name": record.get("name"), "kind": record["kind"],
                                                     "cell": record.get("cell"), "started": time.time(),
                                                     **({"rule": record["rule"]} if record.get("rule") else {})}
                        if record["kind"] == "program" and self._managed_dispatcher is None:
                            # What it prints reaches the host while it runs (program_output).
                            self._units[record["id"]]["printed"] = None
                        program = self._programs.get(record.get("cell"))
                        if program is not None:
                            program["unit"] = record["id"]
                else:
                    self._mcp_entries.discard(record["id"])
                    self._units.pop(record["id"], None)
                self._condition.notify_all()
        if kind == "span_start" and record.get("lane") == "skill":
            self._instructions_touched(record)
        if kind == "span_start" and record.get("parent") is None:
            # Under the program whose unit made it, else under the host's own program span.
            cell = (self._units.get(record.get("entry")) or {}).get("cell")
            record["parent"] = (self._programs.get(cell) or {}).get("span") or self._program_span
        self.trace.emit(kind, **record)

    def _queue_host_request(self, request, *, worker=False):
        identifier = request.get("id")
        owner = request.get("entry") if not worker else None
        if not isinstance(identifier, str) or len(identifier) != 32:
            return
        with self._condition:
            kernel = self.kernel
            if kernel is None or (not worker and owner not in self._mcp_entries) or self._closing or self._pause:
                if worker and kernel is not None:
                    kernel.answer(identifier, {"worker": True, "error": "The calling program has stopped"})
                return
            slot = self._worker_slot if worker else self._mcp_slot
            if worker and request.get("environment"):
                # An attached environment's call (runtime/execution/attached.py): its own slots.
                try:
                    slot = self.environments.of(request["environment"])["slot"]
                except Exception as error:
                    kernel.answer(identifier, {"worker": True, "error": str(error)})
                    return
            if not slot.acquire(blocking=False):
                kernel.answer(identifier, {"worker": worker, "error": "Another request is still running"})
                return

        def still_current():
            return (self.kernel is kernel and (worker or owner in self._mcp_entries)
                    and not self._pause and not self._closing
                    and (worker or identifier not in self._mcp_cancelled))

        threading.Thread(target=self._host_request, args=(kernel, request, still_current, slot),
                         kwargs={"worker": worker}, name="host-request", daemon=True).start()

    def _host_request(self, kernel, request, still_current, slot, *, worker=False):
        """Make a host-owned worker or MCP call without blocking the kernel reader."""
        from harness.services.mcp import ToolAccess

        started = time.monotonic()
        action = None
        dispatched = False
        dispatched_server = None
        def mark_dispatched(server):
            nonlocal dispatched, dispatched_server
            dispatched = True
            dispatched_server = server
            self.trace.emit("mcp_dispatched", id=request["id"], server=server, tool=request.get("tool"))
        if not worker:
            self.trace.emit("mcp_submitted", **request)
        try:
            with self._condition:
                if not still_current():
                    raise PermissionError("The calling program has stopped")
                if not worker and (self.shared_room or self.authority == "other"):
                    raise PermissionError(
                        "shared rooms allow only room and host tools"
                        if self.shared_room
                        else "beyond its authority"
                    )
                if not worker and not hasattr(self, "_mcp_access"):
                    self._mcp_access = ToolAccess(self.config.runtime.get("mcp") or {}, prepare=self.mcp_prepare,
                                                  resources=self.mcp_resources, directory=self.directory / "services",
                                                  authorize=self.mcp_authorize)
                plain = None
                if worker:
                    name, args = request.get("name"), dict(request.get("arguments") or {})
                    env, episode = self.env, self.episode
                    if request.get("environment"):
                        attached = self.environments.of(request["environment"])
                        env, episode = attached["env"], attached["episode"]
                        if not getattr(env, "approval_key", None) or name not in env.host_controls:
                            # What the worker serves to anyone: sent as the kernel would send it.
                            if args.get("episode_id", episode) != episode:
                                raise PermissionError("The call belongs to another episode")
                            plain = attached["plain"]
                if worker and plain is None:
                    if not getattr(env, "approval_key", None) or name not in env.host_controls:
                        raise PermissionError("The host does not own this worker control")
                    if args.setdefault("episode_id", episode) != episode:
                        raise PermissionError("The control belongs to another episode")
                    op = args.get("op")
                    if name == "tick":
                        action = args.get("action_id")
                        args.pop("execution_id", None)
                        if isinstance(action, str) and 0 < len(action) <= 128:
                            args["execution_id"] = action
                    elif name == "sensitive_approval" or (name == "physical" and op == "answer"):
                        identifier = args.get("id")
                        pending = self._worker_approvals.get(identifier)
                        if (pending is None or not self._worker_approval_current(pending) or pending["answer"] is None
                                or pending["workspace"] is not None):
                            raise PermissionError("No current user approval for this worker request")
                        accept, remember = pending["answer"]
                        sensitive = pending["request"].get("retry") == "host_tick"
                        if name == "sensitive_approval":
                            if op != "retry" or not (retry := self._claim_worker_retry(
                                    pending, args.get("action_id"), args["step"])):
                                raise PermissionError("Approval does not match the refused action")
                            args, action = retry, retry["action_id"]
                        elif sensitive:
                            raise PermissionError("A sensitive action requires the original worker retry")
                        else:
                            args = {"op": "answer", "episode_id": episode, "id": identifier,
                                    "accept": accept, "remember": remember}
                            del self._worker_approvals[identifier]
                    elif (name not in getattr(env, "program_controls", ()) and name != "use_screen"
                          and not (name == "physical" and op in ("check", "status"))):
                        raise PermissionError("This worker control is reserved to the host")
            if worker and plain is not None:
                reply = {"value": plain.call(name, **args)}
            elif worker:
                if name == "sensitive_approval":
                    value = env.sensitive_approval("retry", approval_key=env.approval_key, **args)
                else:
                    value = env.managed_call(name, approval_key=env.approval_key, **args)
                reply = {"value": value}
                offered = (value.get("approval") if name == "tick" else
                           value.get("request") if name == "physical" and op == "check" else None)
                if isinstance(offered, dict) and (offered.get("retry") != "host_tick" or
                        name == "tick" and "execution_id" in args and
                        (offered.get("episode_id"), offered.get("execution_id"), offered.get("action_id")) ==
                        (episode, args["execution_id"], action)):
                    with self._condition:
                        if still_current():
                            self._register_worker_approval(offered, args)
            elif request.get("method") == "list":
                reply = {"value": self._mcp_access.tools()}
            elif request.get("method") == "call":
                reply = {"value": self._mcp_access.call(request.get("tool"), request.get("arguments"),
                             approve=lambda tool, target: self._approve_host_tool(tool, target, still_current),
                             current=still_current, dispatched=mark_dispatched)}
            else:
                raise ValueError("Unknown MCP operation")
        except Exception as error:
            reply = {"error": f"{type(error).__name__}: {error}"}
        finally:
            slot.release()
        with self._condition:
            if not worker:
                from harness.runtime.events import sanitize_skill_args
                req_args = sanitize_skill_args("mcp", request.get("arguments")) if isinstance(request.get("arguments"), dict) else {}
                self.trace.emit("mcp_receipt", id=request["id"], tool=request.get("tool"),
                                method=request.get("method"),
                                **({"server": dispatched_server} if dispatched_server else {}),
                                **({"arguments": req_args} if req_args else {}),
                                seconds=round(time.monotonic() - started, 3),
                                late=not still_current(), dispatched=dispatched,
                                outcome="unknown" if dispatched and "error" in reply else
                                        "not_dispatched" if "error" in reply else "returned", **reply)
            if worker and action and self.kernel is not kernel:
                result = reply.get("value") or {}
                self.trace.emit("late_receipt", action_id=action, executed=result.get("executed"),
                                step=(result.get("state") or {}).get("step"), error=reply.get("error"))
            if still_current() or worker and self.kernel is kernel:
                kernel.answer(request["id"], {"worker" if worker else "mcp": True, **reply})

    @staticmethod
    def _is_host_tool_refusal(exc: BaseException) -> bool:
        """True when a host-tool exception represents a policy/authority/approval refusal
        rather than a transient concurrency, capacity, or validation error."""
        return (
            isinstance(exc, PermissionError)
            or bool(getattr(exc, "refused", False))
            or getattr(exc, "error_kind", None) == "refused"
        )

    @staticmethod
    def _truncate_host_tool_output(serialized: str, limit: int = 48000) -> str:
        """Bound host-tool output to `limit` chars while appending an explicit visible
        truncation notice whenever content is clipped (never silently drops a tail)."""
        total = len(serialized)
        if total <= limit:
            return serialized
        suffix_tpl = "\n... [truncated: showing {shown} of {total} chars; narrow query or paginate]"
        max_notice_len = len(suffix_tpl.format(shown=limit, total=total))
        head_len = max(0, limit - max_notice_len)
        notice = suffix_tpl.format(shown=head_len, total=total)
        if head_len + len(notice) > limit:
            head_len = max(0, limit - len(notice))
            notice = suffix_tpl.format(shown=head_len, total=total)
        out = serialized[:head_len] + notice
        return out[:limit] if len(out) > limit else out

    def _host_tool_request(self, request: dict) -> None:
        """Execute a host-owned tool call requested from the kernel namespace via ask_host."""
        identifier = request.get("id")
        namespace = str(request.get("namespace") or "")
        name = str(request.get("name") or "")
        args = list(request.get("args") or ())
        kwargs = dict(request.get("kwargs") or {})
        if namespace == "_harness" and name == "approve":
            req = dict(args[0]) if args and isinstance(args[0], dict) else dict(kwargs)
            with self._condition:
                kernel_now, rev = self.kernel, self._revision
            try:
                accepted, reason = self._await_host_decision(
                    req,
                    lambda: (self.kernel is kernel_now and self._revision == rev
                             and not self._closing and not self._interrupt),
                )
                reply = {"value": {"accepted": bool(accepted), "reason": str(reason or "")}}
            except Exception as error:
                reply = {"value": {"accepted": False, "reason": str(error) or type(error).__name__}}
            kernel = self.kernel
            if kernel is not None and identifier is not None:
                kernel.answer(identifier, reply)
            return
        tools = (self.host_tools or {}).get(namespace) or {}
        fn = tools.get(name) if isinstance(tools, dict) else None
        if not callable(fn):
            reply = {"error": f"unknown host tool {namespace}.{name}"}
            self.trace.emit("host_tool", namespace=namespace, name=name, ok=False, error=reply["error"],
                            refused=False, error_kind="failed")
        else:
            schema = getattr(fn, "_mcp_schema", None)
            validation = (
                validate_tool_arguments(f"{namespace}__{name}", kwargs, schema)
                if (not args and isinstance(kwargs, dict))
                else None
            )
            if validation is not None:
                reply = validation
                self.trace.emit("host_tool", namespace=namespace, name=name, args=args, kwargs=kwargs, ok=False,
                                error=validation["error"], refused=False, error_kind="invalid_arguments")
            else:
                try:
                    value = fn(*args, **kwargs)
                    if (namespace == "life" and name == "end_turn_silent"
                            and isinstance(value, dict) and value.get("silent")):
                        with self._condition:
                            self._silent_done_note = str(value.get("note") or "no reply needed")
                    reply = {"value": value}
                    self.trace.emit("host_tool", namespace=namespace, name=name, args=args, kwargs=kwargs, ok=True,
                                    result=value)
                except Exception as error:
                    is_refused = self._is_host_tool_refusal(error)
                    reply = {"error": str(error) or type(error).__name__}
                    self.trace.emit("host_tool", namespace=namespace, name=name, args=args, kwargs=kwargs, ok=False,
                                    error=reply["error"], refused=is_refused,
                                    error_kind="refused" if is_refused else "failed")
        kernel = self.kernel
        if kernel is not None and identifier is not None:
            kernel.answer(identifier, reply)

    def _approve_host_tool(self, tool, target, still_current):
        """Await and claim a decision for one operation already bound by the host."""
        from harness.runtime.safety import approval

        request = approval.request("irreversible", target, [tool])
        return self._await_host_decision(request, still_current, approval.WORKER_APPROVAL_SECONDS)[0]

    def _await_host_decision(self, request, still_current, seconds=None):
        """Put a request of the host's own to the user as every frontend shows an approval,
        and wait for their answer: (accepted, their reason). Refused without asking when
        nobody is there, another approval is pending or the asking program has stopped."""
        if callable(self.approval_handler):
            if not still_current():
                return False, "the question was interrupted"
            self.trace.emit("physical_request", **request)
            accepted, reason = self.approval_handler(request)
            self.trace.emit("physical_answer", id=request.get("id"), accepted=bool(accepted),
                            remember="once", reason=str(reason or ""))
            return bool(accepted) and still_current(), str(reason or "")
        with self._condition:
            if (not self.interactive or not still_current() or self._physical is not None
                    or self._host_tool is not None):
                return False, "another approval is pending" if self._physical is not None else ""
            deadline = time.monotonic() + seconds if seconds else float("inf")
            pending = self._host_tool = {"request": request, "decision": None, "deadline": deadline, "reason": ""}
            self._physical = request
            self.trace.emit("physical_request", **request)
            self._set_status(WAITING_FOR_CONFIRMATION, reason="physical", request=request)

            ready = self._condition.wait_for(lambda: pending["decision"] is not None or not still_current(),
                                             timeout=seconds)
            self._host_tool = None
            if self._physical is request:
                self._drop_physical("the approval expired or was interrupted")
            accepted = ready and still_current() and time.monotonic() < deadline and pending["decision"] is True
            return accepted, pending["reason"] or ("" if ready else "the question was interrupted")

    def _ask_user(self, kind, target, *, why="", **detail):
        """Ask the user one of the host's own questions (another environment, sub-agents) from
        a running program: (accepted, their reason). It waits as long as the user takes; a
        pause, a new message or the conversation's end leaves it unanswered."""
        from harness.runtime.safety import approval

        with self._condition:
            kernel, revision = self.kernel, self._revision

        def still_current():
            return (self.kernel is kernel and self._revision == revision and not self._pause
                    and not self._closing)

        request = approval.request(kind, target, [kind], why=str(why)[:500], **detail)
        return self._await_host_decision(request, still_current)

    def _views_changed(self, record):
        """What a program said of its views (runtime/execution/session.py): how many programs'
        views stay in sight, a watch begun or ended, a pin let go."""
        action = record.get("action")
        with self._condition:
            if action == "keep":
                self._view_keep = max(1, min(20, int(record.get("keep") or 1)))
            elif action == "unpin":
                if record.get("pin") is None:
                    self._view_pins.clear()
                else:
                    self._view_pins.discard(str(record["pin"]))
        self.trace.emit("views", **{key: value for key, value in record.items() if key not in ("time", "id")})

    def _described(self, looks) -> list[dict]:
        """Views for a main model that reads no images: what the vision role says of each
        (runtime.viewer), or that it was not sent."""
        from harness.runtime.decision.model import ChatModel

        viewer = self.config.runtime.get("viewer")
        parts = []
        for item in list(looks)[-4:]:
            name = f"View: {item['camera']}" + (f" region {item['region']}" if item.get("region") else "")
            if not isinstance(viewer, dict) or not viewer.get("model"):
                parts.append({"type": "input_text", "text": f"{name}: not sent. This model reads no images and no "
                              "vision model is configured (model.vision); use the state and what the "
                              "environment's calls return as text."})
                continue
            try:
                chat = self.__dict__.setdefault("_viewer_chat", None) or ChatModel(
                    {"max_output_tokens": 1024, **{key: value for key, value in viewer.items() if key != "images"}})
                self._viewer_chat = chat
                reply = self._ask_role("vlm", chat, VIEWER, [{"role": "user", "content": [
                    {"type": "input_image", "image_url": item["image_url"], "detail": "auto"},
                    {"type": "input_text", "text": "Describe this view."}]}])
                parts.append({"type": "input_text", "text": f"{name}, as the vision model describes it:\n"
                                                            + reply.text.strip()})
            except Exception as error:
                parts.append({"type": "input_text", "text": f"{name}: not described ({type(error).__name__}: {error})"})
        return parts

    def _web_request(self, request):
        """A program searches the web (skills/web_search): via the configured search provider
        in runtime.search (runtime/task/search.py), answered through the kernel."""
        from harness.runtime.task.search import web_search

        config, query = self.config.runtime.get("search"), str(request.get("query") or "")
        count = max(1, min(10, int(request.get("results") or 5)))
        started = time.monotonic()
        with self._span("skill", "web_search", parameters={"query": query[:200]}):
            try:
                provider, sliced = web_search(
                    config, query, count,
                    ask_role=self._ask_role,
                    secret=getattr(self, "secret_lookup", None),
                )
                answer = {"value": sliced}
                items = [{"title": str(item.get("title") or "")[:200], "url": str(item.get("url") or "")[:500]}
                         for item in sliced if item.get("title") or item.get("url")]
                self.trace.emit("web_search", query=query, provider=provider, results=len(sliced), items=items,
                                seconds=round(time.monotonic() - started, 3))
            except Exception as error:
                answer = {"error": str(error) if isinstance(error, ValueError) else f"{type(error).__name__}: {error}"}
                self.trace.emit("web_search", query=query, error=answer["error"][:300],
                                seconds=round(time.monotonic() - started, 3))
        if self.kernel is not None:
            self.kernel.answer(request.get("id"), answer)

    def _environment_request(self, request):
        """A program asks for another environment, to give one back, or for sub-agents
        (skills/environments): answered through the kernel."""
        if getattr(self, "authority", "owner") == "other":
            answer = {"error": "beyond its authority: non-owner chats cannot attach environments"}
        elif getattr(self, "chat_mode", "auto") == "plan":
            answer = {"error": "Plan mode is read-only; switch to Ask, Auto, or Full Access to attach environments"}
        elif self.environments is None:
            answer = {"error": "this conversation cannot take another environment"}
        else:
            answer = self.environments.handle(request)
        if self.kernel is not None:
            self.kernel.answer(request.get("id"), answer)

    # What changes in the instructions while the conversation runs is told as a note with the
    # model's next call; the system prompt stays as the conversation began, so that what the
    # model read so far stays the prefix its provider has cached (as Claude Code tells of
    # instruction files that changed).
    def _prompt_added(self, text):
        self._note(PROMPT_ADDED.format(text=str(text).strip()))

    def _prompt_removed(self, text):
        self._note(PROMPT_REMOVED.format(text=str(text).strip()))

    def _skill_added(self, name) -> bool:
        """A skill switched on while the conversation runs: part of its skills and prompt now."""
        with self._condition:
            if name in self._skills:
                return False
            self._skills = [*self._skills, name]
        if self.environments is not None and name == "agents":
            self._prompt_added("\n\nSub-agents are on for this conversation now.\n"
                               + (self.environments.place.agents().get("prompt") or ""))
        return True

    def enable_agents(self) -> bool:
        """The user switches sub-agents on for this conversation (any frontend): their calls
        load before its next program."""
        if self.environments is None:
            raise RuntimeError("this conversation cannot start sub-agents")
        with self._condition:
            if self.status in (FINISHED, ERROR):
                raise RuntimeError("The episode has ended")
        given = self.environments.enable_agents(asked_by="user")
        with self._condition:
            self._skills_due += given["skills"]
            self._condition.notify_all()
        return True

    def _load_due_skills(self) -> None:
        with self._condition:
            due, self._skills_due = self._skills_due, []
            kernel = self.kernel
        if due and kernel is not None:
            result = kernel.run(f"__load_skills__({due!r})", timeout=60)
            if result["status"] != "ok":
                self.trace.emit("cleanup_error", message=f"skills {due}: {result.get('error')}")

    def tell(self, content, source: str | None = None) -> None:
        """The environment tells the model something that happened by itself: a message, in
        the form conversations give content (a string, or a list of text and image parts:
        decision/messages.py content_parts). It reaches the model at once (a notice of
        priority `now`): a wait ends, a call in flight is set aside and asked again; the model reads it as
        "Message from the environment". Called by whoever knows of it: the run's worker
        through its listener (runtime/task/inbound.py), or the code that owns this run."""
        parts = content_parts(content)
        if not parts:
            return
        sender = "environment" + (f" ({source})" if source and source != "environment" else "")
        text = "\n".join(part["text"] for part in parts if part["type"] == "input_text")
        with self._condition:
            if self.status in (FINISHED, ERROR):
                raise RuntimeError("The episode has ended")
            self.trace.emit("user_message", text=text, sender=sender,
                            **({"images": sum(part["type"] == "input_image" for part in parts)}
                               if any(part["type"] == "input_image" for part in parts) else {}))
            self._put("message", NOW, (sender, text, parts), reason="environment message")

    def _space_entry(self, entry) -> None:
        """A record entry the space pushed (harness.space): its events and the outcomes that
        were not done go into the trace, with the protocol's version and the space's sequence
        number; an action that waits for consent reminds the owner (a factory reaction,
        runtime.reactions["approval"])."""
        kind = entry.get("type") or ""
        data = entry.get("data")
        where = {"asp": SPACE_PROTOCOL, "space_seq": entry.get("seq"), "by": entry.get("source"),
                 **({"cause": entry["cause"]} if entry.get("cause") is not None else {})}
        if kind == "asp.outcome":
            if isinstance(data, dict) and data.get("end") != "done":
                self.trace.emit("space_outcome", **where, id=data.get("id"), end=data.get("end"),
                                reason=data.get("reason"))
            return
        if kind == "asp.waiting":
            if (self.config.runtime.get("reactions") or {}).get("approval", "on") == "on":
                self.trace.emit("owner_reminded", **where, waiting=data,
                                text="An action waits for the owner's consent")
            return
        if kind.startswith("asp."):
            return
        text = json.dumps(data, ensure_ascii=False, default=str)
        self.trace.emit("space_event", **where, kind=kind, things=entry.get("things") or [],
                        data=data if len(text) <= 4000 else {"truncated": text[:4000]})

    def _put(self, kind, priority, data, *, wakes=True, reason=None) -> None:
        """Put a notice into the queue (runtime/decision/notices.py; the caller holds the
        condition). A message of priority `now` sets the model's call in flight aside; any
        other notice of that priority ends a wait and is told first with the next call, and
        the reply being written is used: the program in it checks with expect what it
        relies on, so it is not thrown away for what came while it was written."""
        self._notices.put(Notice(kind, priority, data, wakes))
        if priority == NOW and kind == "message":
            self._revision += 1
            self._urgent += 1
            self._preempt(reason or kind)
        self._condition.notify_all()

    def _note(self, text, priority=NEXT) -> None:
        """A note of the host for the model."""
        with self._condition:
            self._put("note", priority, str(text))

    def _message_waits(self) -> bool:
        """Whether a message waits to be told (the caller holds the condition)."""
        return bool(self._notices.pending(kinds=("message",)))

    @staticmethod
    def _event_key(record) -> tuple:
        event = record.get("event") or {}
        return event.get("kind"), event.get("source")

    def _escalation(self, record, priority=NOW):
        """An event for the model: a notice, at once unless its source says otherwise. One
        that repeats an event the model has not answered yet (the same kind from the same
        source) tells nothing new: where that one still waits in the queue it is counted
        with it (`times`), and where the model is being told it, the new one is told with
        the next call and sets none aside. Nor does an event of the same urgency set aside a
        call that answers one told at once: events of one priority do not interrupt each
        other's answer, the later comes with the next call."""
        with self._condition:
            identifier = record["id"]
            if identifier in self._seen_events:
                return
            self._seen_events.add(identifier)
            self.trace.emit("escalation", **{key: value for key, value in record.items() if key != "event"},
                            reported={**record["event"], "detail": without_pictures(record["event"].get("detail"))})
            key = self._event_key(record)
            waiting = next((notice for notice in self._notices.pending(kinds=("event",))
                            if self._event_key(notice.data) == key), None)
            if waiting is not None:
                waiting.data = {**record, "times": int(waiting.data.get("times", 1)) + 1}
                self._condition.notify_all()
                return
            # What a node of the tree tells has the place in the queue the node gave it when it was
            # set (Reflex.tell, Reflex.tell_failed; an event a node tells carries it under "guard").
            detail = (record.get("event") or {}).get("detail") or {}
            said = detail.get("tell") or (detail.get("guard") or {}).get("tell")
            if said in PRIORITIES:
                priority = said
            # (After the node's own place: a node that tells `now` each time it fails set aside,
            # again and again, the call that was answering its last failure.)
            if priority == NOW and (key in self._told_sources or getattr(self, "_told_urgent", False)):
                priority = NEXT
            self._put("event", priority, record, reason="unhandled escalation")

    def _held_back(self, record: dict) -> None:
        """A reflex's condition came to hold while a program of higher priority had the
        environment (at_priority; the kernel's `held_back` note, once per reflex and unit):
        the reflex did not act and is judged again when that unit has ended. An event to the
        model of priority `later`: the program said itself that it stands above the reflex,
        so nothing the model thinks is out of date; it may still let the reflex act by
        cancelling the unit."""
        record.pop("time", None)
        self.trace.emit("held_back", **record)
        self._escalation({"id": uuid.uuid4().hex, "entry": record.get("by"), "event": {
            "kind": "HELD_BACK", "source": record.get("rule"),
            "detail": {key: record[key] for key in ("rule", "priority", "by", "by_name") if record.get(key) is not None}}},
            LATER)

    def _taken(self, record: dict) -> None:
        """A unit of higher priority (a rule's program) took the environment from an
        execution that ran (the tick's `preempted` note): an event to the model, told at
        once as every event that reaches it is: a wait ends, a call in flight is set
        aside and asked again. It says which unit and rule took the environment, from
        which unit and execution, whether that execution is started again, and the state."""
        record.pop("time", None)
        state = record.pop("state", None) or {}
        self.trace.emit("preempted", **without_pictures(record))
        if record.get("of_reflex"):
            # The call of a reflex's program: its node begins again by itself when its turn comes.
            return
        told = {key: record[key] for key in ("rule", "by", "by_name", "unit", "name", "execution", "restart",
                                             "about", "says", "shows", "files", "done", "asked")
                if record.get(key) is not None}
        self._escalation({"id": uuid.uuid4().hex, "entry": record.get("unit"), "event": {
            "kind": "PREEMPTED", "source": record.get("rule") or record.get("by_name") or record.get("by"),
            "detail": {**told, **({"state": state_text(state, self.config.embodiment, self._steps_shown())}
                                  if state else {})}}})

    def _preempt(self, reason):
        """Something reached the model while its call is in flight: the call is set aside
        (its reply would not know), and so are the role calls that reason makes stale."""
        thought = self._request
        if thought is not None and thought.outcome is None:
            self._settle(thought, "discarded", reason)
        if reason == "unhandled escalation":
            self._thoughts.cancel_where(lambda item: item.role == "observer", reason)

    def _busy(self) -> bool:
        """Whether a program of the model runs (code it spawned to go on beside does not count)."""
        return bool(self._programs)

    def _learner(self):
        """The run's library ([runtime.library]) and what its settings allow, opened once per
        conversation (runtime/learning/learner.py)."""
        if self.__dict__.get("_opened") is None:
            from harness.runtime.learning.learner import Learner

            runtime = self.base_config.runtime
            self._opened = Learner(library_for(runtime, Path("/")).directory, runtime["library"])
        return self._opened

    def _learning(self) -> dict | None:
        """The run's learning settings (runtime/learning/learner.py) when its library learns, else None."""
        table = self.config.runtime.get("library") or {}
        if not table:
            return None
        from harness.runtime.learning.learner import settings

        chosen = settings(table)
        return chosen if chosen["learn"] == "on" else None

    def _admission(self) -> str:
        """How learned code is admitted in this conversation (learner.admission): what the
        host allows (the conversation that started this one decides for its sub-agents),
        for this worker's profile. Read once, when the profile is known."""
        if self._admission_level is None:
            import os

            from harness.runtime.learning.learner import ADMISSION_VARIABLE, admission

            root = self
            while root.parent is not None:
                root = root.parent
            allowed = os.environ.get(ADMISSION_VARIABLE) or root.library_admission
            profile = getattr(self, "profile", None)
            if profile is None:
                return admission(None, allowed)     # before the worker answered: asked again later
            self._admission_level = admission(profile, allowed)
            if self.config.runtime.get("library"):
                self.trace.emit("library", action="admission", level=self._admission_level,
                                allowed=allowed or "fixture", physical=self.profile.get("physical"))
        return self._admission_level

    def _learning_rows(self, snapshot=None):
        rows = self._learner().entries(snapshot=snapshot)
        with self._condition:
            active = self._active_library.copy()
        shown = set()
        for row in rows:
            item = active.get(row["file"])
            if executable(row["file"]):
                row["loaded"] = bool(item and not row["waiting"] and item[0].revision == row["revision"])
                if row["loaded"]:
                    shown.add(row["file"])
        for key, (item, row) in active.items():
            if key in shown:
                continue
            info = self._active_row(item, row)
            rows.append({**info, "section": key.split("/", 1)[0], "file": key, "loaded": True,
                         "verified": bool(row.get("proof")), "admitted_by": admitted_by(row),
                         "uses": info["seen"], "success_rate": info["rate"]})
        return rows

    def _learning_progress(self):
        from harness.runtime.learning.active import progress

        return {**progress(self._learning_rows(), self.seconds_left(), self.config.max_wall_seconds or 0.0,
                           self._situations()), "fixture_status": self._fixture_status,
                "fixture_feedback": dict(self._fixture_feedback), "admission": self._admission()}

    def _learning_report(self) -> str:
        from harness.runtime.learning import active

        if not active.is_active(self.config.runtime):
            return ""
        level = self._admission()
        report = active.report(self._learning_rows(), self.seconds_left() if self._budget_told else None,
                               self._situations(), level)
        if self._fixture_descriptions:
            report += "\n" + "\n".join(self._fixture_descriptions)
        if level == "off":
            report += "\nThe host admits no code here. Keep what you learn as notes and memory entries."
        elif level == "own_test":
            report += ("\nThe host runs a pending proposal's own test between programs: end the program after "
                       "proposing. A proposal whose test passes is active in your next program.")
        elif not self._fixture_descriptions and self._fixture_status == "unavailable":
            report += "\nNo trusted fixture is configured here. Keep observations and leave executable proposals pending."
        if self._fixture_feedback:
            report += "\n" + "\n".join(f"{key}: {why}" for key, why in self._fixture_feedback.items())
        return "\n" + report

    def _trial_at_boundary(self, *, replay=False):
        """Run at most one trial between programs, or recheck pinned entries at startup. What
        verifies a pending proposal is the admission level in force (_admission): a fixture
        the host has for it; where the level is own_test and it has none, its own test
        (_own_test_trial); nothing where the level is off."""
        from harness.runtime.learning import fixtures
        from harness.runtime.learning.learner import CANDIDATES, OWN_TEST

        learning = self._learning()
        if not learning or self.parent is not None or (replay and not learning["replay"]):
            return
        level = self._admission()
        if level == "off":
            self._fixture_status = "off"
            return
        with self._condition:
            if self._closing or self._pause or self._busy() or (self._message_waits() and not replay):
                return
            generation = self._activation_interrupt, self._revision

        def cancelled():
            with self._condition:
                return (self._closing or self._pause or self._busy()
                        or generation != (self._activation_interrupt, self._revision))

        own_test = level == OWN_TEST and not replay
        try:
            inventory = fixtures.configured(self.profile)
        except (OSError, TypeError, ValueError) as error:
            inventory = ()
            if self._fixture_status != "unavailable":
                self.trace.emit("library", action="fixture_unavailable", reason=str(error))
        self._fixture_descriptions = fixtures.describe(inventory)
        self._fixture_status = "configured" if self._fixture_descriptions else "unavailable"
        if not self._fixture_descriptions and not own_test:
            return
        learner = self._learner()
        trials = {fixture.get("skill"): fixture for fixture in inventory} if self._fixture_descriptions else {}
        for index_key, row in learner.index().items():
            pending = index_key.startswith(f"{CANDIDATES}/")
            if pending and (replay or row.get("evidence") != "proposed"):
                continue
            if not pending and (not replay or row.get("evidence") != "provisional" or not row.get("proof")):
                continue
            key = index_key.removeprefix(f"{CANDIDATES}/")
            if not executable(key):
                continue
            fixture = trials.get(Path(key).stem)
            expected = row.get("revision")
            if not fixture and own_test and pending and (row.get("demoted") or {}).get("revision") == expected:
                uses = row["demoted"]
                self._fixture_feedback[key] = (f"Sent back to pending after failing in use ({uses.get('ok', 0)} of "
                                               f"{uses.get('ok', 0) + uses.get('failed', 0)} uses succeeded): rewrite it "
                                               "and propose it again.")
                continue
            if ((not fixture and not (own_test and pending)) or not expected or expected in self._fixture_attempts
                    or cancelled() or time_expired(self.seconds_left())):
                continue
            self._fixture_attempts.add(expected)
            if not fixture:
                # A fixture, where the host has one for the entry, wins: this is the rest.
                self._own_test_trial(learner, key, expected, cancelled)
                return
            budget = fixtures.Budget(self.seconds_left(), cancelled)
            try:
                entry = learner.candidate_from(key, pending=pending)
                if entry is None or pending and entry.revision().revision != expected:
                    continue
                self.trace.emit("library", action="trial_started", key=key, revision=expected)
                began = time.monotonic()
                item, receipt = fixtures.verify(entry, fixture, budget, str(self.directory))
                receipt["seconds"] = round(time.monotonic() - began, 3)
                self.trace.emit("library", action="trial_observed", key=key, **receipt)
                if not pending:
                    proof = row["proof"]
                    if (item.revision != expected or proof["conditions"].get("fixture_sha256") != receipt["fixture_sha256"]
                            or proof["conditions"].get("profile_sha256") != sha256(self.profile)
                            or proof.get("receipt", {}).get("run") == receipt["run"]
                            or proof.get("receipt", {}).get("episode_id") == receipt["episode_id"]):
                        raise ValueError("the replay conditions differ from the verified revision")
                if not receipt["ok"] or not pending:
                    with self._admission_lock, self._condition:
                        budget.remaining()
                        learner.record_trial(key, expected, item, pending=pending,
                                             evidence="replayed" if receipt["ok"] else "failed",
                                             receipt=receipt, check=budget.remaining)
                    if not receipt["ok"]:
                        self._fixture_feedback[key] = "Trusted verification failed: the expected input effect was absent."
                else:
                    proof = {"revision": item.revision, "conditions": {"method": "fixture",
                             "fixture_sha256": receipt["fixture_sha256"], "profile_sha256": sha256(self.profile)},
                             "receipt": receipt}
                    admitted = {**row, "revision": item.revision, "proof": proof, "evidence": "provisional"}

                    def publish():
                        budget.remaining()
                        value = learner.admit(entry, "provisional", proof=proof, test_run=receipt,
                                              bindings=item.bindings, expected=expected, check=budget.remaining)
                        self._library_admitted(learner, value, entry.text, entry.kind, entry.source, entry.origin)
                        self._fixture_feedback.pop(key, None)
                        return value["row"]

                    if learner.wanted(entry, "provisional") and self._library_eligible(
                            item, admitted, learner.layers, learner.settings["load"]):
                        self._activate_library([(item, admitted)], publish=publish, budget=budget)
                    else:
                        with self._admission_lock, self._condition:
                            publish()
            except (OSError, ValueError, RuntimeError, ImportError, SyntaxError, TypeError, KeyError, StopIteration) as error:
                if isinstance(error, KernelDied):
                    raise
                if isinstance(error, (ValueError, SyntaxError)):
                    self._fixture_feedback[key] = f"Still pending: {str(error)[:300]}."
                self.trace.emit("library", action="trial_pending", key=key, revision=expected, reason=str(error))
            if not replay:
                return

    def _own_test_trial(self, learner, key, expected, cancelled):
        """Verify one pending proposal by its own test, where the admission level is own_test
        (a tree of reflexes: by the trials its nodes had when they were set, see below):
        the kernel stages the exact revision, the host runs its test on the staged revision
        as a cell of its own (Kernel.run_staged: bounded, counted as testing, the entry not
        yet in the programs' namespace) and reads the cell's result. The kernel never grades:
        a pass makes the host write the proof (method "own_test", this worker's profile, the
        receipt) and admit the revision as provisional, then commit it; anything else leaves
        nothing loaded, and a test that ran and did not pass marks the proposal failed.
        A reactive entry has no test of its own and nothing of it is run: the kernel says
        whether the nodes it sets are the nodes in the tree and what their trials showed
        (Kernel.load_library "match"), and those trials are its receipt."""
        from harness.runtime.learning import fixtures
        from harness.runtime.learning.learner import OWN_TEST, OWN_TEST_SECONDS, STAGED_TEST

        def pending(reason, tell=True):
            if tell:
                self._fixture_feedback[key] = f"Still pending: {reason[:300]}."
            self.trace.emit("library", action="trial_pending", key=key, revision=expected, reason=reason)

        try:
            entry = learner.candidate_from(key, pending=True)
        except (OSError, ValueError) as error:
            return pending(str(error))
        tree = entry is not None and entry.kind == "reactive"
        if entry is None or not (entry.test or tree) or entry.revision().revision != expected:
            return
        if entry.test and entry.test.startswith(STAGED_TEST) and not sandbox_of(self.config.runtime):
            return pending("its test stages a scene in the practice sandbox, and this run has none")
        item = entry.revision()
        budget = fixtures.Budget(self.seconds_left(), cancelled, limit=OWN_TEST_SECONDS + 60.0)
        observed = {}

        def test(kernel):
            """Why the staged revision's own test did not pass; None when it passed."""
            limit = max(0.01, cap_timeout(OWN_TEST_SECONDS, self.seconds_left()))
            self.trace.emit("library", action="trial_started", key=key, revision=expected, method=OWN_TEST)
            began = time.perf_counter()
            if tree:
                found = kernel.load_library("match")
                why = ("; ".join(found.get("problems") or ()) or None) if found["status"] == "ok" else str(found.get("error"))
                receipt = {"ok": why is None, "method": OWN_TEST, "run": str(self.directory), "episode_id": self.episode,
                           "revision": expected, "seconds": round(time.perf_counter() - began, 3),
                           "trials": found.get("trials") or {}, **({"error": why[-600:]} if why else {})}
                observed["receipt"] = receipt
                self.trace.emit("library", action="trial_observed", key=key, **receipt)
                return why
            try:
                with self._span("program", f"test of {key}") as end:
                    # The test runs as a unit with `limit` as its time: the kernel ends it then.
                    result = kernel.run_staged(entry.test, timeout=limit)
                    end.update(status=result["status"])
            finally:
                self.summary["kernel_seconds"] += time.perf_counter() - began
            _cell_usage(self.summary, result)
            self.charge_up()
            why = None
            if result["status"] != "ok" and "deadline exceeded" in str(result.get("error") or "").lower():
                why = f"its test did not end within {limit:.0f} s"
            elif result["status"] != "ok":
                why = str(result.get("error") or f"its test ended the program with {result['status']}")
            elif (result.get("state") or {}).get("ended"):
                why = "its test ended the episode"
            receipt = {"ok": why is None, "method": OWN_TEST, "run": str(self.directory), "episode_id": self.episode,
                       "revision": expected, "seconds": round(time.perf_counter() - began, 3),
                       **({"error": why[-600:]} if why else {})}
            observed["receipt"] = receipt
            self.trace.emit("library", action="trial_observed", key=key, **receipt,
                            stdout=str(result.get("stdout") or "")[-2000:])
            return why

        def publish():
            budget.remaining()
            receipt = observed["receipt"]
            proof = {"revision": item.revision, "receipt": receipt,
                     "conditions": {"method": OWN_TEST, "profile_sha256": sha256(self.profile)}}
            value = learner.admit(entry, "provisional", proof=proof, test_run=receipt, expected=expected,
                                  check=budget.remaining)
            self._library_admitted(learner, value, entry.text, entry.kind, entry.source, entry.origin)
            self._fixture_feedback.pop(key, None)
            observed["admitted"] = value
            return value["row"]

        proof = {"revision": item.revision, "conditions": {"method": OWN_TEST, "profile_sha256": sha256(self.profile)}}
        row = {**(learner.index().get(f"candidates/{key}") or {}), "revision": item.revision, "proof": proof,
               "evidence": "provisional"}
        loads = learner.wanted(entry, "provisional") and self._library_eligible(
            item, row, learner.layers, learner.settings["load"])
        try:
            outcome = self._activate_library([(item, row)], publish=publish, budget=budget, test=test, commit=loads)
        except (OSError, ValueError, RuntimeError, TimeoutError) as error:
            if isinstance(error, KernelDied):
                raise
            outcome = {"status": "error", "error": str(error)}
        receipt = observed.get("receipt")
        active = (self.config.runtime.get("library") or {}).get("trigger") == "active"
        if "admitted" in observed:
            if not active:
                self._note((f"Your proposal {key} is kept on the trials its nodes had in the tree" if tree else
                            f"The host ran the test of your proposal {key} and it passed")
                           + (": it is active from your next program." if outcome.get("status") == "activated"
                              else "; it waits for validation before it is loaded."))
            return
        if receipt is not None and not receipt["ok"]:
            try:
                with self._admission_lock, self._condition:
                    learner.record_trial(key, expected, item, pending=True, evidence="failed", receipt=receipt,
                                         check=lambda: None)
            except (OSError, ValueError) as error:
                self.trace.emit("library", action="trial_pending", key=key, revision=expected, reason=str(error))
            self._fixture_feedback[key] = (f"Not kept: {receipt['error'][-300:]}" if tree else
                                           f"Its own test failed when the host ran it: {receipt['error'][-300:]}")
            if tree:
                # (The same lines are looked at again when they are proposed again.)
                self._fixture_attempts.discard(expected)
            if not active and tree:
                self._note(f"Your proposal {key} is not kept: {receipt['error'][-300:]}\n"
                           "A tree is kept on the trials its nodes had when they were set: nothing of it is run again.")
            elif not active:
                self._note(f"The host ran the test of your proposal {key} and it failed: {receipt['error'][-300:]}\n"
                           "It stays out of your library; rewrite it and propose it again if you still need it.")
            return
        # No verdict: the revision could not be staged, or the boundary was taken (a pause, a
        # message, an event). One more try at a later boundary, then it waits.
        if outcome.get("status") == "cancelled" or receipt is not None:
            if expected not in self._trial_interrupted:
                self._trial_interrupted.add(expected)
                self._fixture_attempts.discard(expected)
            pending("its test was interrupted", tell=False)
        else:
            pending(f"it could not be loaded for its test: {outcome.get('error') or 'unknown'}")

    def _startup_library(self, learning):
        library = self._learner().library
        with self._admission_lock:
            if learning:
                self._learner().migrate_experience()
            captured = library.capture()
            if not learning:
                expected = self.config.runtime["library"].get("manifest", {}).get("version")
                if expected and captured.version != expected:
                    raise RuntimeError(f"Library {library.directory} changed after the configuration was loaded "
                                       f"(expected version {expected[:12]}). Evaluation needs a frozen library.")
            if learning and "notes" in library.layers:
                self._recall_since = len(self._admissions.get(library.directory, ()))
        self._captured_library = captured
        self._recall_library = library_view.library_entries(captured)
        return captured

    def queue_library_revision(self, item, proof):
        """A trusted host verifier has admitted this exact revision."""
        if not executable(item.key) or proof.get("revision") != item.revision or not proof.get("conditions"):
            raise ValueError("activation requires proof for the exact executable revision")
        learner = self._learner()
        row = learner.index().get(item.key) or {}
        if row.get("revision") != item.revision or row.get("proof") != proof:
            raise ValueError("the revision and proof must be published together")
        if self._library_eligible(item, row, learner.layers, learner.settings["load"]):
            with self._condition:
                self._activation_queue[item.key] = (item, row)

    def _library_eligible(self, item, row, layers, load):
        if executable(item.key) and row and row.get("origin") != "hand" and self._admission() == "off":
            return False    # the host admits no learned code: it is not loaded either
        conditions = (row.get("proof") or {}).get("conditions") or {}
        if isinstance(conditions, dict) and conditions.get("profile_sha256") not in (None, sha256(self.profile)):
            return False
        return eligible(item, row, layers, load)

    @staticmethod
    def _order_library_entries(selected):
        by_key = {item.key: (item, row) for item, row in selected}
        try:
            ordered_keys = list(TopologicalSorter({
                item.key: [dep for dep, _ in item.dependencies if dep in by_key]
                for item, _ in selected
            }).static_order())
            return [by_key[key] for key in ordered_keys if key in by_key]
        except Exception:
            return list(selected)

    def _activate_library(self, selected, *, startup=False, publish=None, budget=None, test=None, commit=True,
                          _isolating=False):
        """Stage `selected` in the kernel, publish (the admission, when given) and commit.
        `test(kernel)` runs after staging and says why the staged revision must not be
        published (None: go on); without `commit` the staged revision is admitted and not
        loaded. {"status": "activated", "admitted", "cancelled" or "error"[, "error"]}."""
        if not selected:
            return {"status": "cancelled"}
        def can_switch():
            return startup or (not (self._busy() or self._message_waits())
                               and (publish is not None or all(
                                   self._activation_queue.get(item.key, (None,))[0] == item for item, _ in selected)))

        with self._condition:
            if self._pause or self._closing or not can_switch():
                return {"status": "cancelled"}
            interrupt = self._activation_interrupt
        kernel = self._ensure_kernel()
        if kernel is None:
            return {"status": "cancelled"}
        for item, _ in selected:
            item.save(self.directory)
        entries = [(item, startup and row.get("origin", "hand") == "hand") for item, row in selected]
        with self._span("program", "library"):
            prepared = kernel.load_library("prepare", entries, **({"timeout": budget.remaining()} if budget else {}))
        rejected = None
        if prepared["status"] == "ok" and test is not None:
            try:
                rejected = test(kernel)
            except KernelDied:
                raise
            except (OSError, ValueError, RuntimeError) as error:
                rejected = str(error)
        with self._admission_lock, self._condition:
            cancelled = (self._closing or self._pause or self.kernel is not kernel
                         or self._activation_interrupt != interrupt or not can_switch())
            if not cancelled and prepared["status"] == "ok" and rejected is None and publish is not None:
                try:
                    selected = [(selected[0][0], publish())]
                except (OSError, ValueError, RuntimeError) as error:
                    rejected = str(error)
        if prepared["status"] != "ok" or cancelled or rejected or not commit:
            if prepared["status"] == "ok" and self.kernel is kernel:
                kernel.load_library("discard")
            if prepared["status"] == "ok" and not cancelled and not rejected:
                return {"status": "admitted"}
            self.trace.emit("library", action="load_failed", status="cancelled" if cancelled else "error",
                            error=rejected or prepared.get("error"), revisions={item.key: item.revision for item, _ in selected})
            if cancelled or rejected:
                return {"status": "cancelled" if cancelled else "error", "error": rejected}
            if startup and not _isolating and any(not hand for _, hand in entries):
                hand_entries = [(item, row) for item, row in selected if row.get("origin", "hand") == "hand"]
                learned_entries = [(item, row) for item, row in selected if row.get("origin", "hand") != "hand"]
                if hand_entries:
                    self._activate_library(hand_entries, startup=True, _isolating=True)
                skipped = []
                if not hand_entries and len(learned_entries) == 1:
                    item, _ = learned_entries[0]
                    err = str(prepared.get("error") or "unknown")
                    skipped.append({"key": item.key, "revision": item.revision, "error": err})
                    logging.getLogger(__name__).warning(
                        "Skipping failing learned library entry %s (%s): %s",
                        item.key, item.revision[:12], err,
                    )
                    self.trace.emit(
                        "library",
                        action="startup_entry_skipped",
                        key=item.key,
                        revision=item.revision,
                        error=err,
                        reason=f"Skipped failing learned library entry {item.key}: {err}",
                    )
                else:
                    for item, row in self._order_library_entries(learned_entries):
                        outcome = self._activate_library([(item, row)], startup=True, _isolating=True)
                        if outcome.get("status") != "activated":
                            err = str(outcome.get("error") or prepared.get("error") or "unknown")
                            skipped.append({"key": item.key, "revision": item.revision, "error": err})
                            logging.getLogger(__name__).warning(
                                "Skipping failing learned library entry %s (%s): %s",
                                item.key, item.revision[:12], err,
                            )
                            self.trace.emit(
                                "library",
                                action="startup_entry_skipped",
                                key=item.key,
                                revision=item.revision,
                                error=err,
                                reason=f"Skipped failing learned library entry {item.key}: {err}",
                            )
                if skipped:
                    with self._condition:
                        self._skipped_startup_library.extend(skipped)
                    self.trace.emit(
                        "library",
                        action="startup_isolated",
                        loaded=sorted(self._active_library),
                        skipped=list(skipped),
                    )
                return {
                    "status": "activated" if self._active_library else "error",
                    "skipped": skipped,
                    "error": prepared.get("error"),
                }
            elif startup and not any(not hand for _, hand in entries):
                raise RuntimeError(f"Library code failed in the kernel: {prepared.get('error')}")
            elif startup:
                return {"status": "error", "error": prepared.get("error")}
            elif not _isolating and publish is None and test is None and len(selected) > 1:
                for item, row in self._order_library_entries(selected):
                    self._activate_library([(item, row)], budget=budget, commit=commit, _isolating=True)
            else:
                with self._condition:
                    for item, _ in selected:
                        if self._activation_queue.get(item.key, (None,))[0] == item:
                            del self._activation_queue[item.key]
            return {"status": "error", "error": prepared.get("error")}
        # The boundary check reserved the switch. The kernel reader can drain notes while
        # the commit is acknowledged and the decision loop still owns program scheduling.
        result = kernel.load_library("commit")
        if result["status"] != "ok":
            raise KernelDied(f"Library commit failed: {result.get('error')}")
        with self._condition:
            for item, row in selected:
                self._active_library[item.key] = (item, row)
                queued = self._activation_queue.get(item.key)
                if queued and queued[0].revision == item.revision:
                    del self._activation_queue[item.key]
            self._library_version = sha256(result["active"])
            self.trace.emit("library", action="activated", version=self._library_version,
                            revisions=result["active"],
                            entries=[self._active_row(item, row) for item, row in self._active_library.values()])
            if not startup:
                from harness.runtime.learning.library import active_summary

                updated = active_summary(item for item, _ in self._active_library.values())
                if updated != self._library_prompt:
                    self._note(LIBRARY_CHANGED.format(text=updated.strip()))
                self._library_prompt = updated
        return {"status": "activated"}

    @staticmethod
    def _active_row(item, row):
        uses = (row.get("uses_by_revision") or {}).get(item.revision) or {}
        row_data = memory_view.entry({"id": item.key, "kind": item.key.split("/", 1)[0],
                                      "name": Path(item.key).stem, "evidence": row.get("evidence", "validated"),
                                      "seen": uses.get("ok", 0) + uses.get("failed", 0), "rate": uses.get("rate")},
                                     "library")
        return {**row_data, "key": item.key, "revision": item.revision, "sha256": item.source_sha256,
                "source": row.get("origin", "hand"), "summary": row.get("summary", ""),
                "text": item.source.decode("utf-8")[:400], "active": True,
                **({"verification": row["proof"], "admitted_by": admitted_by(row)} if row.get("proof") else {})}

    def _startup_holdings(self):
        from harness.runtime.learning import active

        situations = self._situations()
        rows = [{"section": item.key.split("/", 1)[0], "name": Path(item.key).stem,
                 "summary": row.get("summary"), "passed": bool(row.get("proof")), "admitted_by": admitted_by(row)}
                for item, row in self._active_library.values()]
        holdings = active.holdings(rows, situations)
        return f"\n{holdings}\n" if holdings else ""

    def _visible_memory(self):
        if self._recall_since is None:
            return self._recall_library
        reader = self._learner().library
        admitted = self._admissions.get(reader.directory, ())[self._recall_since:]
        return library_view.overlay(self._recall_library, admitted, reader.layers, reader.load)

    def _situations(self):
        with self._admission_lock:
            return next((item["text"] for item in reversed(self._visible_memory())
                         if item["name"] == "situations" and item["where"] is None), None)

    def _library_request(self, request: dict) -> None:
        """Handle program proposals and reads. Only the host can verify or admit code."""
        with self._admission_lock:
            answer = self._handle_library_request(request)
        if request.get("wait", True) and self.kernel is not None:
            self.kernel.answer(request.get("id"), answer)

    def _handle_library_request(self, request: dict) -> dict:
        try:
            learning = self._learning()
            if request.get("action") == "entries":
                return {"value": self._learning_rows(self._captured_library if learning is None else None)}
            if request.get("action") == "read":
                # (The same entries as the listing: a run that does not learn reads the library it started with.)
                return {"value": self._learner().read(request.get("entry") or request.get("kind"), request["name"],
                                                      snapshot=self._captured_library if learning is None else None)}
            if request.get("action") == "attachment":
                pinned = [item for item, _ in self._active_library.values()]
                if self._captured_library is not None:
                    pinned.extend(item for item in self._captured_library.entries if not executable(item.key))
                for item in pinned:
                    for _, data in item.attachments:
                        if hashlib.sha256(data).hexdigest() == request["sha256"]:
                            return {"value": base64.b64encode(data).decode("ascii")}
                raise KeyError("no attachment with that digest in the active snapshot")
            if request.get("action") == "record":
                # Old learned programs may still call this. The traced result is the only tally.
                return {"value": None}
            if learning is None and request.get("action") in ("admit", "grade", "retire"):
                if (isinstance(self.host_tools, dict) and "life" in self.host_tools) or self.config.runtime.get("resident"):
                    raise ValueError(
                        "this resident agent learns through life__learn_skill(...) / life.learn_skill(...), "
                        "not library.propose(...): call life__learn_skill (or life.learn_skill) instead"
                    )
                raise ValueError("learning is off in this run: the library is frozen")
            learner = self._learner()
            value = learner.handle(request, source=learner.settings["trigger"],
                                   run=str(self.directory) if getattr(self, "directory", None) else None)
            answer = {"value": value}
        except Exception as error:
            answer, value = {"error": f"{type(error).__name__}: {error}"}, None
        action = request.get("action")
        if action == "admit":
            if value is not None:
                self._library_admitted(learner, value, request.get("text", ""), request.get("entry"),
                                       learner.settings["trigger"], "model")
                if value["admitted"] and request.get("entry") == "note":
                    from copy import copy

                    with self._condition:
                        self.config = copy(self.config)
                        self.config.system_prompt += f"\nLearned in this run: {str(request.get('text', '')).strip()}\n"
            else:
                self.trace.emit("library", action="rejected", kind=request.get("entry"), name=request.get("name"),
                                reason=answer["error"])
        elif action == "retire":
            if value is not None:
                self.trace.emit("library", action="retired", key=value["key"], why=request.get("why"))
            else:
                self.trace.emit("library", action="rejected", kind=request.get("entry"), name=request.get("name"),
                                reason=answer["error"])
        elif action == "grade":
            revision = {"sha256": request["sha256"]} if request.get("sha256") else {}
            if value is not None:
                self.trace.emit("library", action="promoted", key=request.get("key"), evidence=value["evidence"],
                                why=request.get("why"), history=value.get("history"), **revision)
            else:
                self.trace.emit("library", action="rejected", key=request.get("key"), reason=answer["error"], **revision)
        return answer

    def _library_admitted(self, learner, value, text, kind, source, origin) -> None:
        holding = library_view.admitted_entry(value, text)
        self.trace.emit("library", action="admitted", **learner.record_of(value), kind=kind,
                        learned=source, origin=origin, holding=holding)
        if value["admitted"] and holding["kind"] == "memory":
            # Keep revisions in order so readers with different floors can keep the last one they selected.
            self._admissions[learner.directory] = (*self._admissions.get(learner.directory, ()), holding)

    def _memory_request(self, request: dict) -> None:
        """A program's request to the run's working memory (skills/memory), answered at once;
        one nobody waits for that fails is a `world` record (refused) with why. A sub-agent in
        a world of its own (not a view of its parent's, not on its worker) keeps its places in
        a space of its own."""
        agent = (getattr(self, "identity", None) or {}).get("agent") or "main"
        try:
            if request.get("action") == "observe":
                request = {**request, "stream": self.episode}
            with self._admission_lock:
                library = self._visible_memory()
                if request.get("kind") == "skill_use":
                    library = library_view.use_entries(self._active_library)

                def persist(item, *, forgotten=False):
                    learner = self._learner()
                    changed = learner.store_memory(item, forgotten=forgotten)
                    self._admissions[learner.directory] = (*self._admissions.get(learner.directory, ()), changed)
                    self.trace.emit("library", action="memory", holding=changed)
                    return changed

                persist_memory = persist if self._recall_since is not None else None
                answer = {"value": self.working_memory.handle(request, record=self._memory_record, source=agent,
                                                              space=self._memory_space(), library=library,
                                                              persist=persist_memory)}
        except Exception as error:
            answer = {"error": f"{type(error).__name__}: {error}"}
            if not request.get("wait", True):
                self.trace.emit("world", action="refused", request=request.get("action"), reason=answer["error"][:300])
        if request.get("wait", True) and self.kernel is not None:
            self.kernel.answer(request.get("id"), answer)

    def _memory_space(self):
        parent = self.parent
        if parent is not None and (self.workspace_kind == "view" or
                                   self.config.environment.get("endpoint") == parent.config.environment.get("endpoint")):
            return parent._memory_space()
        return (self.identity or {}).get("agent") or "main"

    def _memory_record(self, **change) -> None:
        """A change of the working memory, or what a recall found: a `world` record of this
        agent's trace."""
        self.trace.emit("world", **change)

    def _agents_request(self, request: dict) -> None:
        """A program asks for sub-agents (skills/agents): done on a thread of its own (a wait
        takes long; the kernel's notes must go on), answered through the kernel."""

        def answer():
            if getattr(self, "authority", "owner") == "other":
                value = {"error": "beyond its authority: non-owner chats cannot start sub-agents"}
            elif getattr(self, "chat_mode", "auto") == "plan":
                value = {"error": "Plan mode is read-only; switch to Ask, Auto, or Full Access to delegate sub-agents"}
            elif self.agents is None:
                value = {"error": "this conversation cannot start sub-agents"}
            else:
                value = self.agents.handle(self, request)
            if self.kernel is not None:
                self.kernel.answer(request.get("id"), value)

        threading.Thread(target=answer, name=f"agents-{request.get('action')}", daemon=True).start()

    def charge_up(self) -> None:
        """Charge what this sub-agent spent since the last time to its parent (and up)."""
        if self.parent is None or self.summary is None:
            return
        calls, cost = self.summary["model_calls"], self.summary["cost_usd"]
        with self._condition:
            before, self._charged = self._charged, (calls, cost)
        self.parent._charge(calls - before[0], cost - before[1])

    def _charge(self, calls: int, cost: float) -> None:
        """What a sub-agent (of any depth below) spent: counted against this agent's budget,
        its calls as this turn's."""
        if not calls and not cost:
            return
        with self._condition:
            self.agents_usage["model_calls"] += calls
            self.agents_usage["cost_usd"] += cost
            self._iterations += calls
            self._condition.notify_all()
        if self.parent is not None:
            self.parent._charge(calls, cost)

    def _set_status(self, status: str, **detail) -> None:
        if status not in STATUSES:
            raise ValueError(f"unknown conversation status {status!r}")
        with self._condition:
            if status == self.status and not detail:
                return
            self.status = status
            self._condition.notify_all()
        self.trace.emit("state", status=status, **detail)

    def _wait(self, status: str, ready, **detail):
        """Wait in `status` until `ready()` holds (under the lock); Closed when the user
        closes the conversation meanwhile, Interrupted when they end the turn."""
        self._set_status(status, **detail)
        began = time.perf_counter()
        with self._condition:
            while not self._closing and not self._interrupt and not ready():
                self._condition.wait()
            closing, interrupted = self._closing, self._interrupt
        self._waited += time.perf_counter() - began
        if closing:
            raise Closed()
        if interrupted:
            raise Interrupted()
        self._set_status(RUNNING)

    def _checkpoint(self) -> None:
        """Between steps: stop when closing, wait while paused."""
        with self._condition:
            closing, interrupted, paused = self._closing, self._interrupt, self._pause
        if closing:
            raise Closed()
        if interrupted:
            raise Interrupted()
        if paused:
            self._wait(PAUSED, lambda: not self._pause or self._message_waits())
            with self._condition:
                self._pause = False
                kernel = self.kernel
            if kernel is not None:
                # (A message ends the pause as Continue does: the units may act again.)
                kernel.resume()
            self._handed_back()

    def _handed_back(self) -> None:
        """After a pause the computer is the agent's again as it is now: what the user did
        meanwhile is not their using it under the agent's hand (the worker's hand_back,
        where its profile says it has one)."""
        episode, profile = getattr(self, "episode", None), getattr(self, "profile", None) or {}
        if self.env is None or episode is None or not profile.get("hand_back"):
            return
        try:
            self.env.call("hand_back", episode_id=episode)
        except (ValueError, RuntimeError, OSError):
            pass

    def _woken(self) -> bool:
        """Whether something reached the model that starts a turn: a notice that wakes (the
        end of a unit that was cancelled is told with the next turn, it starts none)."""
        return bool(self._notices.pending(waking=True)) or self._run_end is not None

    def _idle(self, reason: str) -> None:
        """Between turns: the conversation waits, IDLE with the reason its last turn ended
        for, with everything it has (messages, the kernel and its units, rules, facts, the
        environment) until something reaches the model. Closed when the user or the host
        ends the conversation meanwhile, or hibernated after idle_hibernate_seconds."""
        self.waiting_since = None if reason in ("ready", "resumed") else time.time()
        # No turn runs: the next one has its whole time.
        self._turn_began = None
        try:
            self._set_status(IDLE, reason=reason)
            idle_since = time.monotonic()
            with self._condition:
                while not self._closing and not self._woken():
                    hib = self.idle_hibernate_seconds
                    if hib is not None:
                        left = (idle_since + float(hib)) - time.monotonic()
                        if left <= 0 and not self._busy():
                            self._save()
                            raise Closed()
                        self._condition.wait(timeout=max(0.05, min(left, 1.0)) if left > 0 else 0.5)
                    else:
                        self._condition.wait()
                # (An interrupt asked for when the turn was over ends nothing.)
                closing, self._interrupt = self._closing, False
            if closing:
                raise Closed()
            self._set_status(RUNNING)
            with self._condition:
                # (Unless the user ended the turn their waiting message starts.)
                self._interrupt, self._queued_interrupt = self._queued_interrupt, False
        finally:
            self.waiting_since = None

    def _await_programs(self) -> str | None:
        """Without a user, after an answer: wait while a program of the model runs. None when
        something reached the model (its next turn starts); how the run ends otherwise:
        "answer" when no program of it runs any more and nothing woke it, "wall_time" when
        the run's time is over. The run's time goes on meanwhile."""
        with self._condition:
            while True:
                if self._closing:
                    raise Closed()
                if self._woken():
                    return None
                if not self._busy():
                    return "answer"
                left = self.seconds_left()
                if time_expired(left):
                    return "wall_time"
                self._condition.wait(timeout=cap_timeout(1.0, left))

    def _situation_seen(self, state) -> None:
        """Tell the model when the part of the state the environment calls the agent's
        situation takes a value it has not had in this run (decisions.SITUATION_NEW): told
        with its next call, nothing is set aside for it."""
        key = (getattr(self, "profile", None) or {}).get("situation")
        if not key or not isinstance(state, dict) or state.get(key) is None:
            return
        now = state[key]
        with self._condition:
            seen = self._situation_values
            if now in seen:
                if seen[-1] != now:
                    seen.remove(now)
                    seen.append(now)
                return
            before = seen[-1] if seen else None
            seen.append(now)
            count = len(getattr(self, "_reflex_nodes", {}) or {})
        if before is None:
            return
        hint = str((getattr(self, "profile", None) or {}).get("situations_hint") or "").strip()
        self._note(decisions.SITUATION_NEW.format(
            key=key, now=json.dumps(now), before=json.dumps(before),
            nodes="no nodes" if not count else f"{count} node" + ("" if count == 1 else "s"),
            hint=" " + hint if hint else ""))

    def _tell(self, content) -> None:
        """Add a user message to the history."""
        self.messages.append({"role": "user", "content": content})

    def _tell_system(self, content: str) -> None:
        """Add a chronological mid-conversation system context message (never mutating message #0)."""
        text = str(content or "").strip()
        if text:
            self.messages.append({"role": "system", "content": text})

    @property
    def uses_native_tools(self) -> bool:
        """Whether this TaskRun dispatches Layer 1 tool invocations via standard OpenAI
        `tools=[...]` JSON schemas instead of XML `<python>`/`<done>` text blocks."""
        return (self.config.runtime.get("mode", "program") != "direct"
                and bool(getattr(self.chat, "uses_native_tools", False)))

    def _record(self) -> None:
        """Write to the record file (RECORD_FILE) what the history has that it has not: each
        message once, and what a message the model is told was given later (a notice that
        came while it was thinking) as a line of its own."""
        messages = self.messages
        start = min(self._recorded, len(messages))
        lines = []

        def line(role, parts):
            text = "\n".join(part.get("text", "") for part in parts if part.get("type") in ("input_text", "text"))
            images = sum(part.get("type") == "input_image" for part in parts)
            if text or images:
                lines.append(json.dumps({"time": round(time.time(), 3), "role": role, "text": text,
                                         **({"images": images} if images else {})}, ensure_ascii=False))

        if start and self._recorded_last is not None and self._recorded_last[0] == start - 1:
            parts = content_parts(messages[start - 1].get("content"))
            line("user", parts[self._recorded_last[1]:])
        for message in messages[start:]:
            parts = content_parts(message.get("content"))
            if not parts and message.get("tool_calls"):
                calls = [
                    f"{(c.get('function') or {}).get('name')}(...)"
                    for c in (message.get("tool_calls") or ())
                    if isinstance(c, dict)
                ]
                parts = [{"type": "input_text", "text": " ".join(calls)}]
            line(message["role"], parts)
        self._recorded = len(messages)
        last = messages[-1] if messages else None
        self._recorded_last = ((len(messages) - 1, len(content_parts(last.get("content"))))
                               if last is not None and last["role"] == "user" else None)
        if lines:
            try:
                with open(self.directory / RECORD_FILE, "a", encoding="utf-8") as file:
                    file.write("\n".join(lines) + "\n")
            except OSError:
                pass

    def _came_to(self, content) -> None:
        """What the model's last output came to (its program's handle, the end of its wait,
        why nothing ran): the first thing its next call is told (_deliver)."""
        self._outcome += content_parts(content)

    def _say(self, parts) -> None:
        """Tell the model `parts` with its next call: in the user message that ends the
        history, or as a new one after a reply."""
        if self.messages and self.messages[-1]["role"] == "user":
            self._extend_request(parts)
        else:
            self._tell(parts)

    def _tree_told(self) -> str:
        """What this turn is told of the tree of reflexes: what changed in it since the
        model was last told (runtime/reactive/tree.py told). Resident Ghost Bot sessions
        own their Behavior Tree at the host Life layer (`life.state()` / `turn_context`),
        so never emit the empty episode-kernel reflex placeholder there."""
        if isinstance(self.host_tools, dict) and "life" in self.host_tools:
            return ""
        nodes = getattr(self, "_reflex_nodes", {})
        text = tree_told(nodes, getattr(self, "_reflex_told", {}))
        self._reflex_told = dict(nodes)
        return text

    def _instruction_files(self) -> str:
        """The opening's instruction files: those a conversation working in the environment's
        folder (its profile's root) reads at its start, recorded in the trace (instructions)."""
        settings = self.config.runtime.get("instructions")
        if not settings:
            return ""
        from harness import instructions

        try:
            loaded = instructions.load((self.profile or {}).get("root"), settings)
        except (OSError, ValueError) as error:
            self.trace.emit("instructions", files=[], warnings=[f"instruction files not read: {error}"])
            return ""
        self.instructions = [loaded]
        self.trace.emit("instructions", **loaded.record())
        return instructions.block(loaded)

    def _instructions_touched(self, record) -> None:
        """A program read, wrote or ran something in the folder (a skill's span): the
        instruction files of the directories below the folder down to it, not told yet, reach
        the model with its next call (Claude Code's files in subdirectories, read on demand)."""
        settings = self.config.runtime.get("instructions")
        parameters = record.get("parameters")
        if (not settings or not self.instructions or self.instructions[0].folder is None
                or record.get("name") not in ("read", "write", "run", "start") or not isinstance(parameters, dict)):
            return
        touched = parameters.get("path") if record.get("name") in ("read", "write") else parameters.get("cwd")
        if not isinstance(touched, str) or not touched or touched == ".":
            return
        from harness import instructions

        try:
            with self._condition:
                found = instructions.nested(self.instructions[0].folder, touched, settings, self._instructions_told)
        except (OSError, ValueError):
            return
        if found:
            self.trace.emit("instructions", folder=str(self.instructions[0].folder), nested=True,
                            files=[{"path": str(item.path), "label": item.label,
                                    "bytes": len(item.text.encode("utf-8")), "size": item.size,
                                    **({"cut": True} if item.cut else {})} for item in found])
            self._note(instructions.told(found))

    def instructions_attached(self, root) -> None:
        """An environment with a folder of its own joined the conversation: the model is told
        that folder's project instruction files (not the user's again) with its next call."""
        settings = self.config.runtime.get("instructions")
        if not settings or not root:
            return
        from harness import instructions

        loaded = instructions.load(root, settings, user=False)
        self.instructions = [*getattr(self, "instructions", []), loaded]
        self.trace.emit("instructions", **loaded.record())
        if loaded.files:
            self._note(instructions.block(loaded).strip())

    def _compact_if_due(self, loop) -> None:
        """Compaction: when the context the model's last call read has reached
        its limit (_compact_limit), a summary of the conversation (decisions.COMPACT) stands
        in the first message in place of every message before the recent ones
        (messages.recent_start). Interactive: the summary is followed by everything the user
        said (they hold the task). The system prompt, the kernel, the library, the tree of
        reflexes and the running units are as they were; what a turn is told of the tree and
        of what was learned is told anew.

        The summary is written ahead, as Claude Code precomputes its compaction: once the
        context reaches runtime.compact_arm_tokens, it is asked for in the background, of the
        conversation as it is then, while the model, its programs and the reflexes go on. At
        the limit it is put in, and what came after the point it was asked at stays as it is.
        Only a summary not back by then is waited for (what it has left), and only where none
        was asked for, or it failed, is one written then, as the conversation waits."""
        limit, messages = self._compact_limit(), self.messages
        if not limit or len(messages) <= 3 or loop.malformed_from is not None:
            return
        if not self._context_tokens and len(messages) > 3:
            self._context_tokens = self._estimate_context_tokens()
        if self._context_tokens < int(limit):
            self._precompute_if_due(int(limit))
            return
        ahead, began = self.__dict__.get("_precomputed"), time.monotonic()
        if ahead is not None:
            deadline = ahead["thought"].deadline
            wait_for = max(0.0, deadline - time.monotonic()) if deadline is not None else None
            ahead["thought"].back(wait_for)
            if getattr(self, "_closing", False) or getattr(self, "_interrupt", False):
                self._cancel_precomputed("conversation closed" if getattr(self, "_closing", False) else "interrupted")
                self._checkpoint()
                return
            if self._put_precomputed(loop, waited=time.monotonic() - began):
                return
        self._compact_now(loop)

    def _cancel_precomputed(self, reason: str) -> None:
        ahead = self.__dict__.get("_precomputed")
        self._precomputed = None
        if ahead is not None:
            ahead["thought"].cancel(reason)

    def _estimate_context_tokens(self) -> int:
        """Approximate token occupancy of current system prompt + message history."""
        extra = getattr(self, "_frozen_system_extra", None) or ""
        sys_chars = len(getattr(self.config, "system_prompt", "") or "") + len(extra)
        return (sys_chars // 4) + sum(message_tokens(msg) for msg in self.messages)

    def _compact_limit(self):
        """The tokens of context at which the conversation is compacted: runtime.compact_at_share
        of the model's window where known (default 0.80); else runtime.compact_at_tokens
        (default 150000). Explicit compact_at_tokens = 0 disables automatic compaction."""
        configured_tokens = self.config.runtime.get("compact_at_tokens")
        if configured_tokens is not None and int(configured_tokens) == 0:
            return 0
        share = self.config.runtime.get("compact_at_share", decisions.DEFAULT_COMPACT_AT_SHARE)
        window = self.__dict__.get("_context_window")
        if share and window:
            return int(float(share) * int(window))
        if configured_tokens is not None:
            return int(configured_tokens)
        return decisions.DEFAULT_COMPACT_AT_TOKENS

    def _resolved_system_prompt(self) -> str:
        """The exact system prompt sent to the main model (freezing `system_extra` per turn so
        main calls and compaction share an identical KV-cache prefix)."""
        if getattr(self, "_frozen_system_extra", None) is None:
            extra_src = getattr(self, "system_extra", None)
            if callable(extra_src):
                self._frozen_system_extra = str(extra_src() or "")
            elif isinstance(extra_src, str):
                self._frozen_system_extra = extra_src
            else:
                self._frozen_system_extra = ""
        extra_sys = self._frozen_system_extra
        base_sys = self.config.system_prompt
        if extra_sys and base_sys:
            return extra_sys + "\n\n" + base_sys
        return extra_sys or base_sys

    def _current_native_tools(self) -> tuple[list[dict] | None, dict]:
        """The active OpenAI-format `tools` schema and host-tool map for this turn."""
        if not self.uses_native_tools:
            return None, {}
        active_kinds = getattr(self, "_active_kinds", KINDS)
        if self._local_exec_disabled():
            active_kinds = tuple(k for k in active_kinds if k not in ("python", "wait", "answer", "verify"))
        return build_native_tools(
            kinds=active_kinds,
            host_tools=getattr(self, "host_tools", None),
        )

    def _summary_request(self, messages) -> list:
        """The conversation `messages` with the request for its summary after its last message,
        preserving the main call's prior-turn reasoning stripping so KV-cache prefixes align."""
        from copy import deepcopy

        request = deepcopy(messages) if self._images else text_only(deepcopy(messages))
        request = strip_prior_turn_reasoning(request, getattr(self, "_turn_msg_start", 0))
        ask = {"type": "input_text", "text": decisions.COMPACT}
        if request and request[-1].get("role") == "user":
            content = request[-1].get("content")
            base_parts = (
                [{"type": "input_text", "text": content}]
                if isinstance(content, str)
                else (list(content) if isinstance(content, list) else [])
            )
            request[-1]["content"] = [*base_parts, ask]
        else:
            request.append({"role": "user", "content": [ask]})
        return request

    @staticmethod
    def _summary_of(reply) -> str:
        import re

        found = re.search(r"<summary>(.*?)(?:</summary>|$)", reply.text, re.S) if reply is not None else None
        return (found.group(1) if found else "").strip()

    def _precompute_if_due(self, limit) -> None:
        """Ask for the summary in the background once the context reaches
        runtime.compact_arm_tokens (default: 70% of the limit): of the conversation as it is
        now, kept from the recent messages on (messages.recent_start)."""
        if self.__dict__.get("_precomputed") is not None:
            return
        arm = int(self.config.runtime.get("compact_arm_tokens") or int(limit * decisions.COMPACT_ARM_SHARE))
        messages = self.messages
        if not arm or arm >= limit or self._context_tokens < arm:
            return
        start = recent_start(messages, decisions.KEEP_MIN_TOKENS, decisions.KEEP_MIN_MESSAGES,
                             decisions.KEEP_MAX_TOKENS)
        if start <= 1:
            return
        native_tools, _ = self._current_native_tools()
        system = self._resolved_system_prompt()
        with self._condition:
            thought = Thought("compaction", decisions.REQUESTS["compaction"], self.chat, system,
                              self._summary_request(messages), timeout=cap_timeout(None, self.seconds_left()),
                              revision=self._revision, origin=None, owner=self._who().get("who", {}),
                              tools=native_tools, **self._spending())
            # What the summary covers, by identity: the first message as it is now, and the
            # first one it keeps; a conversation where either changed has not this summary's past.
            self._precomputed = {"thought": thought, "first": messages[0], "kept": messages[start],
                                 "tokens": self._context_tokens, "asked": time.monotonic(), "messages": len(messages)}
        # Beside the model's own calls, not in their queue (one call at a time there): a request
        # of its own, counted as every call of the model is when it is back.
        threading.Thread(target=self._ask_ahead, args=(thought,), name="compaction-ahead", daemon=True).start()
        self.trace.emit("compaction", action="asked_ahead", tokens=self._context_tokens, arm=arm, limit=limit,
                        messages=len(messages), keeps_from=start)

    def _ask_ahead(self, thought) -> None:
        began = time.monotonic()
        try:
            thought.reply = thought.complete()
        except Exception as error:
            thought.error = error
        thought.seconds, thought.exited = time.monotonic() - began, True
        with self._condition:
            try:
                self._came_back(thought)
            finally:
                thought.ready.set()
                self._condition.notify_all()

    def _put_precomputed(self, loop, waited=0.0) -> bool:
        """Put the summary asked for ahead into the conversation, when it is back and the
        conversation still has the past it summarizes. Whether it was put in (else it is
        dropped, and a summary is written now)."""
        ahead = self.__dict__.get("_precomputed")
        self._precomputed = None
        if ahead is None:
            return False
        thought, messages = ahead["thought"], self.messages
        reply = thought.reply if thought.ready.is_set() and thought.error is None and not thought.cancelled else None
        text = self._summary_of(reply)
        kept = next((index for index, message in enumerate(messages) if message is ahead["kept"]), None)
        why = ("it failed" if reply is None else "it gave no summary" if not text
               else "the conversation changed before the messages it keeps" if kept is None or messages[0] is not ahead["first"]
               else None)
        if why is not None:
            self.trace.emit("compaction", action="ahead_dropped", why=why, waited_seconds=round(waited, 2))
            return False
        self._put_summary(loop, text, kept, tokens=self._context_tokens, how="ahead",
                          lead_seconds=round(time.monotonic() - ahead["asked"] - waited, 2),
                          waited_seconds=round(waited, 2), asked_at_tokens=ahead["tokens"])
        return True

    def _compact_now(self, loop) -> None:
        """Write the summary now, as the conversation waits for it."""
        messages = self.messages
        window = self.__dict__.get("_context_window")
        if window and self._estimate_context_tokens() >= int(int(window) * 0.85):
            self._emergency_compact(loop, window=int(window))
            return
        start = recent_start(messages, decisions.KEEP_MIN_TOKENS, decisions.KEEP_MIN_MESSAGES,
                             decisions.KEEP_MAX_TOKENS)
        kept, tokens, began = messages[start], self._context_tokens, time.monotonic()
        native_tools, _ = self._current_native_tools()
        system = self._resolved_system_prompt()
        try:
            reply = self._ask_role("compaction", self.chat, system, self._summary_request(messages),
                                   tools=native_tools)
        except Exception as error:
            if is_context_overflow(error):
                reported = parse_context_overflow_limit(error)
                if reported:
                    existing = self.__dict__.get("_context_window")
                    self._context_window = min(int(existing), reported) if existing else reported
                self._emergency_compact(loop, window=reported or self.__dict__.get("_context_window"))
                return
            raise
        text = self._summary_of(reply)
        if not text:
            self._compact_failures += 1
            self.trace.emit("compaction", action="failed", tokens=tokens, attempts=self._compact_failures)
            if self._compact_failures >= 3:
                raise RuntimeError("The conversation could not be compacted: the model gave no summary")
            return
        index = next((index for index, message in enumerate(messages) if message is kept), start)
        self._put_summary(loop, text, index, tokens=tokens, how="waited",
                          waited_seconds=round(time.monotonic() - began, 2))

    def _summarize_bounded(self, middle: list[dict], chunk_budget: int) -> str:
        """Summarize `middle` in bounded chunks that each fit comfortably inside `chunk_budget`
        tokens, falling back gracefully to an archive-backed summary if the model cannot reply."""
        chunks = chunk_messages_by_tokens(middle, chunk_budget)
        max_chunks = 6
        skipped = 0
        if len(chunks) > max_chunks:
            skipped = sum(len(ch) for ch in chunks[:-max_chunks])
            chunks = chunks[-max_chunks:]
        running = (
            f"({skipped} earliest messages omitted from inline summarization; full verbatim record is in "
            f"{self.directory / RECORD_FILE}.)"
            if skipped else ""
        )
        for idx, chunk in enumerate(chunks, 1):
            lines = []
            if running:
                lines.append(f"Earlier summary so far:\n{running}\n")
            lines.append(f"Transcript segment {idx}/{len(chunks)} ({len(chunk)} messages):")
            for msg in chunk:
                lines.append(f"[{msg.get('role', 'user')}] {msg.get('content') or ''}")
            lines.append("\n" + decisions.COMPACT)
            req = [{"role": "user", "content": [{"type": "input_text", "text": "\n".join(lines)}]}]
            try:
                reply = self._ask_role("compaction", self.chat, self.config.system_prompt, req)
            except Exception:
                break
            text = self._summary_of(reply) or (str(getattr(reply, "text", "") or "").strip())
            if text:
                running = text
        if running.strip():
            return running.strip()
        recent_user = [f"- {said[:240]}" for said in (self._said or ())[-5:] if said]
        fallback = [
            f"Emergency compaction archived {len(middle)} earlier messages after hitting the model's context limit.",
        ]
        if recent_user:
            fallback.append("Recent user messages:\n" + "\n".join(recent_user))
        return "\n\n".join(fallback)

    def _trim_oversized_last_user(self, max_chars: int) -> bool:
        """Trim bloated non-ambient parts of the trailing user message after archiving to
        record.jsonl so emergency recovery can always fit within the model window."""
        if not self.messages or self.messages[-1].get("role") != "user":
            return False
        last = self.messages[-1]
        content = last.get("content")
        if isinstance(content, str):
            if len(content) <= max_chars:
                return False
            omitted = len(content) - max_chars
            last["content"] = f"[Earlier {omitted} characters archived to {self.directory / RECORD_FILE}]\n{content[-max_chars:]}"
            return True
        if not isinstance(content, list):
            return False
        total_chars = sum(len(part.get("text") or "") for part in content if isinstance(part, dict))
        if total_chars <= max_chars:
            return False
        ambient = [part for part in content if isinstance(part, dict) and part.get("ambient")]
        body = [part for part in content if isinstance(part, dict) and not part.get("ambient")]
        kept_body: list[dict] = []
        used = sum(len(part.get("text") or "") for part in ambient)
        for part in reversed(body):
            txt = part.get("text") or ""
            if part.get("type") == "input_image":
                continue
            if used + len(txt) <= max_chars:
                kept_body.append(part)
                used += len(txt)
            elif not kept_body and max_chars > 400:
                take = max(200, max_chars - used)
                clipped = dict(part)
                clipped["text"] = f"[Earlier {len(txt) - take} characters archived to {self.directory / RECORD_FILE}]\n{txt[-take:]}"
                kept_body.append(clipped)
                break
            else:
                break
        kept_body.reverse()
        note = {"type": "input_text", "text": f"[Older parts of this message were archived to {self.directory / RECORD_FILE} during emergency compaction]"}
        last["content"] = [note, *kept_body, *ambient]
        return True

    def _emergency_compact(self, loop, *, window: int | None = None) -> None:
        """Tier-3 overflow recovery: archive verbatim history, micro-prune old tool outputs and
        images, summarize earlier history in bounded chunks that fit safely inside `window`, and
        preserve valid recent exchanges."""
        began = time.monotonic()
        messages = self.messages
        tokens_before = max(self._context_tokens, self._estimate_context_tokens())
        effective_win = int(window or self.__dict__.get("_context_window") or decisions.DEFAULT_COMPACT_AT_TOKENS)
        chunk_budget = max(6_000, min(60_000, int(effective_win * 0.40)))
        tail_budget = max(3_000, min(decisions.KEEP_MAX_TOKENS, int(effective_win * 0.20)))
        with self._condition:
            self._precomputed = None
            self._record()
            cleared = clear_results(messages, 2, decisions.CLEARED)
            if self._standing:
                prune_images(messages, 0)
            else:
                prune_views(messages, 0, ())
            trimmed_last = self._trim_oversized_last_user(max_chars=max(8_000, tail_budget * 3))
        if len(messages) <= 2:
            with self._condition:
                self._replaces, self._logged = self._replaces + self._logged, 0
                self._context_tokens, self._compact_failures = 0, 0
            self._turn_compacted = True
            self.trace.emit(
                "compaction",
                action="done",
                how="overflow_recovery",
                tokens=tokens_before,
                messages_before=len(messages),
                messages=len(messages),
                cleared_results=cleared,
                trimmed_last=trimmed_last,
                waited_seconds=round(time.monotonic() - began, 2),
            )
            self._save()
            return
        start = recent_start(
            messages,
            min(decisions.KEEP_MIN_TOKENS, max(1_000, tail_budget // 2)),
            min(decisions.KEEP_MIN_MESSAGES, 3),
            tail_budget,
        )
        # Ensure kept tail fits well inside the target window without splitting tool-call pairs.
        tail_cap = max(4_000, int(effective_win * 0.40))
        while start < len(messages) - 1 and sum(message_tokens(m) for m in messages[start:]) > tail_cap:
            nxt = start + 1
            while nxt < len(messages) - 1 and messages[nxt].get("role") != "assistant":
                nxt += 1
            if nxt >= len(messages) - 1:
                if messages[-1].get("role") == "user":
                    start = len(messages) - 1
                break
            start = nxt
        kept_ref = messages[start]
        middle = list(messages[1:start])
        summary_text = self._summarize_bounded(middle, chunk_budget) if middle else (
            f"Emergency compaction trimmed oversized outputs (archived to {self.directory / RECORD_FILE})."
        )
        index = next((idx for idx, msg in enumerate(messages) if msg is kept_ref), start)
        self._put_summary(
            loop,
            summary_text,
            index,
            tokens=tokens_before,
            how="overflow_recovery",
            cleared_results=cleared,
            waited_seconds=round(time.monotonic() - began, 2),
        )

    def _put_summary(self, loop, text, kept, *, tokens, how, **detail) -> None:
        """The summary `text` stands in the first message in place of the messages before
        `kept`; those from `kept` on stay as they are."""
        messages = self.messages
        if self.interactive and self._said:
            text += "\n\nThe user's messages so far, oldest first:\n" + "\n".join(
                f"{number}. {said}" for number, said in enumerate(self._said, 1))
        before = len(messages)
        with self._condition:
            summary_parts = [
                {"type": "input_text", "text": decisions.COMPACTED.format(
                    summary=text, record=self.directory / RECORD_FILE), "summary": True},
                *([{"type": "input_text", "text": decisions.GUIDES_READ.format(
                    names=", ".join(f'"{name}"' for name in self._guides_read)), "summary": True}]
                  if self._guides_read else []),
            ]
            if messages and isinstance(messages[0], dict) and messages[0].get("role") == "user":
                first = dict(messages[0])
                content = first.get("content")
                first_parts = (
                    [{"type": "input_text", "text": content}]
                    if isinstance(content, str)
                    else (
                        [part for part in content if not (isinstance(part, dict) and part.get("summary"))]
                        if isinstance(content, list)
                        else []
                    )
                )
                first["content"] = [*first_parts, *summary_parts]
            else:
                first = {"role": "user", "content": summary_parts}
            self._record()
            tail_start = max(kept, 1)
            while (
                tail_start < len(messages)
                and isinstance(messages[tail_start], dict)
                and messages[tail_start].get("role") == "tool"
            ):
                tail_start += 1
            messages[:] = [first, *messages[tail_start:]]
            # (Everything that is left has been written: the summary itself is not a message.)
            self._recorded, self._recorded_last = len(messages), None
            # The next request's record replaces every message the trace has (rebuild_messages).
            self._replaces, self._logged = self._replaces + self._logged, 0
            self._context_tokens, self._compact_failures = 0, 0
            self._turn_compacted = True
            self._reflex_told, self._learning_told = {}, None
            self._last_turn_context = ""
            self._last_turn_context_body = ""
            self._last_turn_clock = ""
            self._pre_turn_context = None
            # Files below the folder are told again when a program touches them (the summary
            # does not carry them), as Claude Code reloads them on demand.
            self._instructions_told = set()
        # The summary took its time, and the world went on meanwhile: how things stand, told last in the
        # message the next call ends with, is told as it is now, not as it was before the summary.
        with self._condition:
            last = messages[-1]
            last_content = last.get("content")
            stale = (last.get("role") == "user" and isinstance(last_content, list)
                     and any(isinstance(part, dict) and part.get("ambient") for part in last_content))
        if stale:
            fresh = self._ambient(loop)
            with self._condition:
                last_content = last.get("content")
                if isinstance(last_content, list):
                    last["content"] = [part for part in last_content if not (isinstance(part, dict) and part.get("ambient"))] + [fresh]
        self.trace.emit("compaction", action="done", how=how, tokens=tokens, messages_before=before,
                        messages=len(messages), summary=text, **detail)
        self._save()

    def seconds_left(self) -> float | None:
        """What the turn has left of its wall time (`max_wall_seconds`): None when unlimited (<= 0 or None)."""
        limit = self.config.max_wall_seconds
        if limit is None or float(limit) <= 0:
            return None
        began = self._turn_began
        ran = time.perf_counter() - began - self._waited if began is not None else 0.0
        return float(limit) - ran

    def _cell_timeout(self, *, policy=False) -> float:
        """The program's declared deadline, bounded by the turn."""
        configured = self.config.runtime.get("cell_timeout_seconds")
        cap = float(configured) if (configured is not None and not policy) else None
        seconds = cap_timeout(cap, self.seconds_left())
        if seconds is None:
            return float(configured) if configured is not None else 3600.0
        return max(0.01, seconds)

    def _stuck(self, program: str, result: dict) -> None:
        """Interactive: note the same program, or the same unhandled event, three times
        in a row (after OpenHands' stuck detector). Only noted; nothing changes."""
        escalation = result.get("escalation") or {}
        key = (program.strip(), None) if not escalation else (None, (escalation.get("skill"),
                                                                     escalation.get("event", {}).get("kind")))
        self._recent = (getattr(self, "_recent", []) + [key])[-3:]
        if len(self._recent) == 3 and len(set(self._recent)) == 1:
            self.trace.emit("stuck", repeated="program" if key[0] else "event",
                            what=key[0][:200] if key[0] else list(key[1]))
            self._recent = []

    def _ensure_kernel(self):
        """Start the kernel on first need (idempotent). When lazy_kernel is False the kernel is
        already started during run() setup."""
        if self.kernel is not None:
            return self.kernel
        with self._kernel_lock:
            if self.kernel is not None:
                return self.kernel
            factory = self._kernel_factory
            if factory is None:
                return None
            self.kernel = factory()
            if self.profile.get("private_paths"):
                self.trace.emit("private_paths", paths=list(self.profile["private_paths"]),
                                guarded=self.kernel.private)
            return self.kernel

    def _recover_dead_kernel(self, dead_kernel) -> None:
        """Close a crashed kernel, detach it, drop dangling program/unit state, and re-enqueue
        previously active library entries so they re-activate on the respawned kernel."""
        if dead_kernel is not None:
            try:
                dead_kernel.close()
            except Exception:
                pass
        with self._kernel_lock:
            if dead_kernel is None or self.kernel is dead_kernel:
                self.kernel = None
        with self._condition:
            self._programs.clear()
            self._units.clear()
            self._asked.clear()
            if self._still_since is None:
                self._still_since = time.time()
            for key, entry in self._active_library.items():
                self._activation_queue.setdefault(key, entry)
            self._active_library.clear()

    @staticmethod
    def _kernel_recovery_feedback(error: KernelDied) -> str:
        return (
            f"KernelDied: {error}\n"
            "The Python kernel process exited unexpectedly (for example, due to OOM/SIGKILL, "
            "a native crash, or a cell timeout). In-memory variables and definitions from the "
            "previous kernel were lost. A fresh Python kernel will start automatically on your "
            "next python call."
        )

    def run(self) -> dict:
        """Run the conversation to its end and return its summary (the status of its last
        turn, evaluator outcome, model calls, tokens, cost, times), also written with the
        trace and manifest under the directory at every turn's end. An error ends the turn
        (before the first one: the conversation) with status "error" instead of raising."""
        from harness.runtime.decision.model import USAGE, ChatModel
        from harness.config.agent import image_roles, model_services

        config, seed, directory, trace = self.config, self.seed, self.directory, self.trace
        snapshot = config.snapshot()
        extra = ({"interactive": {"confirmation": self.confirmation, "instruction": self.instruction}}
                 if self.interactive else {})
        if self.parent is not None:
            extra["agent"] = {**(self.identity or {}), "depth": self.depth, "workspace": self.workspace_kind,
                              "budget": {"calls": config.max_model_calls, "cost": config.max_cost_usd,
                                         "seconds": config.max_wall_seconds}}
        write_json(directory / "manifest.json", {
            "schema_version": 1, "kind": "program", "config": snapshot,
            "config_sha256": sha256(snapshot), "seed": seed, "provenance": provenance(), **extra,
        })
        runtime = config.runtime
        embodiment = config.embodiment
        told = EMBODIMENT_TEXT[embodiment]
        roles = {"main": config.main, "verifier": config.verifier}
        skills = self._skills
        summary = self.summary = {
            "run": str(directory), "task": config.task, "seed": seed, "status": "error",
            "success": False, "reward": None, "process_score": None, "steps": 0,
            "model_calls": 0, "verifier_calls": 0, "cells": 0, **USAGE, "agent_seconds": 0.0,
            "kernel_seconds": 0.0,
            # Why the high level was called (Sec. 3.2: at the start and when an event
            # reaches it), and what the lower layers resolved without it.
            "decisions": {}, "events_handled": 0, "events_escalated": 0,
            "vision_calls": 0, "vision_cost_usd": 0.0, "guard_triggers": 0}
        self.started = time.perf_counter()
        self._set_status(RUNNING)
        token = None
        try:
            self.chat = self.chat or ChatModel(config.main)
            if runtime.get("verifier", True):
                self.verifier = self.verifier or ChatModel({**config.main, **config.verifier})
            if self.env is None and config.environment.get("space"):
                # A space entered by its address (workspace "space").
                self.env = SpaceEnvironment.connect(config.environment["space"], role=config.environment.get("role"),
                                                    timeout=float(config.environment.get("timeout_seconds", 600)))
            env = self.env = self.env or SpaceEnvironment.for_worker(
                config.environment["endpoint"], timeout=float(config.environment.get("timeout_seconds", 600)),
                python=runtime.get("python"))
            env.tools()
            with self._span("env", "reset", task=config.task, seed=seed):
                observation = env.reset(config.task, seed)
            self.episode = observation.episode_id
            token = env.call("claim_outcome", episode_id=self.episode)["token"]
            # The embodiment profile is part of the frozen configuration (App. A).
            self.profile = {key: value for key, value in env.call("profile").items()
                            if key not in ("task", "step_limit", "fk_check_error_m")}
            if isinstance(env, SpaceEnvironment) and not env.worker:
                # A space with no skills of its own: the model acts from its vocabulary, as with
                # an MCP server's tools (harness/space/vocabulary.py).
                from harness.space.vocabulary import describe as describe_vocabulary

                about = describe_vocabulary(env.vocabulary(), env.space)
                config.system_prompt += about
                config.base_prompt += about
            if isinstance(env, SpaceEnvironment):
                # The agent's side of the space's record: what the space pushes, and how
                # this run entered it (harness.space).
                trace.emit("space_entered", asp=SPACE_PROTOCOL, space=env.space, kind=env.kind,
                           presence=env.presence, role=env.joined.get("role"), head=env.joined.get("head"))
                env.listen(self._space_entry)
            elif self.profile.get("tells"):
                # The worker tells what happens by itself: it is given where (inbound.py).
                from harness.runtime.task.inbound import Inbound

                self._inbound = Inbound(self)
                env.call("tell_to", episode_id=self.episode, url=self._inbound.url, token=self._inbound.token)
            # The skills, prompt and session were chosen for one embodiment kind; the worker
            # says which it drives.
            if embodiment_kind(self.profile) != embodiment:
                raise RuntimeError(f"The worker drives a {embodiment_kind(self.profile)} embodiment; this "
                                   f"configuration was resolved for a {embodiment} one")
            if (expected := runtime.get("knowledge")) is not None:
                benchmark = self.profile.get("benchmark")
                # A bench that exposes this worker setting requires it in the profile,
                # including when an older external worker omits it.
                reports_knowledge = ("knowledge" in self.profile or
                                     (benchmark in bench_names() and "knowledge" in bench_spec(benchmark).worker))
                if reports_knowledge and self.profile.get("knowledge") != expected:
                    raise RuntimeError(f"The worker must report knowledge={expected!r}; got "
                                       f"{self.profile.get('knowledge')!r}. Start a matching worker.")
            if self.parent is None:
                self.working_memory.declare(self.profile.get("world"), self._memory_record)
            frame = observation.state.get("memory_frame")
            if frame is not None:
                self._memory_request({"action": "observe", "wait": False, **frame})
            library = self._learner().library if runtime.get("library") else None
            learning = self._learning()
            self._trial_at_boundary(replay=True)
            self._checkpoint()
            startup = self._startup_library(learning) if library is not None else None
            if startup is not None:
                for item in startup.entries:
                    item.save(directory)
                manifest = startup.manifest()
                manifest["revisions"] = {item.key: item.revision for item in startup.entries}
                config.runtime = runtime = {**runtime, "library": {**runtime["library"],
                    "manifest": {**manifest, **({"learns": True} if learning else {})}}}
                trace.emit("library", action="opened", version=startup.version, revision_schema=1, revisions=manifest["revisions"],
                           entries=[item for item in library_view.library_entries(startup, sections=SECTIONS)
                                    if not executable(item["id"])])
            run_manifest = {"schema_version": 1, "kind": "program", "config": snapshot,
                            "config_sha256": sha256(snapshot), "embodiment_profile": self.profile,
                            "embodiment_sha256": sha256(self.profile), "seed": seed,
                            "provenance": provenance(), **extra}
            write_json(directory / "manifest.json", run_manifest)
            # The instruction it was given in place of the task's, for the frontends to show.
            trace.emit("reset", observation=observation.to_dict(),
                       **({"instruction": self.instruction} if self.instruction else {}))
            if self.profile.get("physical"):
                # Whose steps these are, and the run's physical-input policy, for the worker.
                identity, policy = self.identity or {}, dict(runtime.get("physical") or {})
                seen = dict(runtime.get("privacy") or {})
                env.call("physical", op="identify", episode_id=self.episode, session=identity.get("session"),
                         agent=identity.get("agent"), level=policy.get("level"), rules=policy.get("rules") or [],
                         interactive=self.interactive,
                         **({"privacy": {key: seen[key] for key in ("level", "rules") if seen.get(key)}}
                            if seen else {}))
            if self._managed_workspace is not None:
                self._managed_dispatcher = self._managed_workspace.dispatcher(self, self.workspace_kind)
                operations = ", ".join(self._managed_dispatcher.options()["operations"])
                scope = f"\nThis isolated workspace exposes only these operations: {operations}.\n"
                config.system_prompt += scope
                config.base_prompt += scope
                self._kernel_factory = lambda: Kernel(
                    DEFAULT_BOOTSTRAP, {}, managed=self._managed_dispatcher,
                    managed_launcher=self._managed_workspace.program_command,
                    log_path=directory / "kernel.log", start_timeout=30,
                    on_span=self._kernel_span)
            else:
                # (The verifier is asked through the conversation, a thought: control.think.)
                services = model_services(runtime, roles)
                image_clients = {role: {key: value for key, value in client.items() if key in ("class", "point_format")}
                                 if client else None for role, client in image_roles(services).items()}
                kernel_services = {key: value for key, value in services.items()
                                   if key not in ("vlm", "pointer", "verifier", "mcp")}
                host_tool_specs = ({ns: sorted(funcs) for ns, funcs in self.host_tools.items() if funcs}
                                   if isinstance(self.host_tools, dict) else {})
                kernel_opts = {
                    # Programs enter the same space as members (harness.space).
                    "endpoint": getattr(env, "address", None) or config.environment["endpoint"],
                    **({"space": True, "space_presences": [env.presence],
                        **({"space_token": env.kernel_token} if env.kernel_token else {})}
                       if isinstance(env, SpaceEnvironment) else {}),
                    **({"reactions": dict(runtime["reactions"])} if runtime.get("reactions") else {}),
                    "episode_id": self.episode, "embodiment": embodiment,
                    "reactive_budget_ms": runtime.get("reactive_budget_ms", 5.0),
                    "reaction_delay_ms": float(runtime.get("reaction_delay_ms") or 0.0),
                    "observer": dict(runtime.get("observer") or {}),
                    "default_max_seconds": runtime.get("default_max_seconds", 30.0),
                    "reflex_method": runtime.get("reflex_method", "required"),
                    "purpose": runtime.get("purpose", "required"),
                    "host_thoughts": True,
                    # The model looks itself (look, watch) unless the configuration declares
                    # a standing watch (runtime.cameras).
                    **({} if self._standing else {"views": {"mode": "demand", "cameras": list(told["cameras"])}}),
                    **({"host_controls": sorted(env.host_controls), "timeout_seconds": env.timeout}
                       if getattr(env, "approval_key", None) and env.host_controls else {}),
                    "skills": skills,
                    **({"host_tools": host_tool_specs} if host_tool_specs else {}),
                    **kernel_services, **image_clients,
                    "memory": self._recall_library,
                    # The facts an earlier process of this conversation kept.
                    **({"facts": self._facts} if self._facts else {}),
                    # The pages it was given: in its messages, so read in this process too.
                    **({"guides_read": sorted(self._guides_read)} if self._guides_read else {}),
                    # App. A: programs see only the Python installation and the harness source,
                    # and reach only the services named here (runtime/safety/isolation.py).
                    "isolation": runtime.get("isolation", True),
                    "strategy_first": bool(runtime.get("strategy_first", False)),
                    "policy_progress_seconds": float(runtime.get("policy_progress_seconds") or 0.0),
                    # Skills the user installed in the app, for read_skill (skills/instructions).
                    **({"agent_skills": runtime["agent_skills"]} if runtime.get("agent_skills") else {}),
                    # An environment the agent learns itself: none of its handwritten skills is loaded.
                    **({"knowledge": runtime["knowledge"]} if runtime.get("knowledge") else {}),
                    # The library and whether this run learns (skills/learning, runtime/learning/learner.py).
                    **({"library": {"directory": str(library.directory), "settings": learning or {"learn": "off"}}}
                       if library is not None else {}),
                    # The practice sandbox: an active run's only (runtime/learning/active.py, the bench's [sandbox]).
                    **({"sandbox": sandbox_of(runtime)} if sandbox_of(runtime) else {}),
                    # The worker's private files: never a program's.
                    **({"private_paths": self.profile["private_paths"]} if self.profile.get("private_paths") else {}),
                    # What the environment gives to act with, where programs can read it (core/worker.py).
                    **({"references": list(self.profile["references"])} if self.profile.get("references") else {}),
                    # What the environment declares as sending (space declarations' [sending]).
                    **({"sending": _sending(self.config.embodiment)} if _sending(self.config.embodiment) else {}),
                    # Sending commands the owner approved for this conversation (exact lines).
                    **({"granted": list(runtime["granted"])} if runtime.get("granted") else {}),
                    # Route sensitive workspace actions (sending, writes) through the host's
                    # canonical safety & approval mediator when one is attached.
                    **({"host_approval": True} if callable(self.approval_handler) else {}),
                }
                self._kernel_factory = lambda: Kernel(
                    runtime.get("bootstrap", DEFAULT_BOOTSTRAP), kernel_opts,
                    python=kernel_python(runtime),
                    cwd=str(self.program_directory) if self.program_directory else None,
                    log_path=directory / "kernel.log", on_span=self._kernel_span)
            if not self._lazy_kernel:
                self._ensure_kernel()
            holdings = ""
            if startup is not None:
                self._library_version = startup.version
                index = startup.index
                selected = [(item, index.get(item.key) or {}) for item in startup.entries
                            if executable(item.key) and self._library_eligible(
                                item, index.get(item.key) or {}, startup.layers, startup.load)]
                self._activate_library(selected, startup=True)
                self._library_prompt = startup.api_summary(self._active_library)
                config.system_prompt = config.base_prompt + self._library_prompt + startup.notes()
                holdings = self._startup_holdings()
                snapshot = config.snapshot()
                snapshot["startup_holdings"] = holdings
                snapshot["active_library"] = {key: item.revision for key, (item, _) in self._active_library.items()}
                if self._skipped_startup_library:
                    snapshot["skipped_library"] = list(self._skipped_startup_library)
                write_json(directory / "manifest.json", {**run_manifest, "config": snapshot,
                                                         "config_sha256": sha256(snapshot)})
            self.cameras = runtime.get("cameras", list(told["cameras"]))
            if self._managed_workspace is not None:
                # A managed workspace's programs reach only its listed operations: its views
                # come with every turn, as before.
                self._standing = True
            instruction = "" if (self.interactive and self.instruction == "") else (self.instruction or observation.instruction)
            from harness.runtime.learning import active

            if active.is_active(runtime):
                # The active trigger: this run learns the environment for the task (runtime/learning/active.py).
                instruction = active.goal(instruction, runtime.get("skills") or (), sandbox_of(runtime),
                                          legacy_memory="legacy_memory" in EMBODIMENT_KINDS[embodiment].prompt_features)
            self._said.insert(0, instruction)
            # The user's and the project's instruction files (AGENTS.md, instructions.py), before
            # the task, as Codex gives them; compaction keeps this first message.
            opening = self._instruction_files() + (f"Instruction: {instruction}\n" if instruction else "")
            if config.task_description:
                opening += f"\nTask description:\n{config.task_description}\n\n"
            # What the library holds, from the first call on.
            opening += holdings
            if self._standing:
                first = image_parts(observation.images, self.cameras)
            else:
                # Text only: the views are named, and the model looks when it needs one.
                first = []
                if self.cameras:
                    opening += (f"Views of this environment: {', '.join(self.cameras)}. None is shown until a "
                                "program looks: look().\n")
            if self.profile.get("references"):
                opening += ("What this environment gives you to act with, its documentation and source, is in these "
                            "folders, which a program can read: " + ", ".join(map(str, self.profile["references"])) + "\n")
            self.messages = [{"role": "user", "content": [
                {"type": "input_text",
                 "text": opening + f"{told['state_label']}: "
                         f"{state_text(observation.state, embodiment, self._steps_shown())}"},
                *first]}]
            if self._restore is not None:
                self._continue(self._restore, f"{told['state_label']}: "
                               f"{state_text(observation.state, embodiment, self._steps_shown())}")
                self._idle("resumed")
            elif self.interactive and (self.instruction == "" or (self.instruction is None and not observation.instruction)):
                self._idle("ready")
            while True:
                reason = self._turn(skills, told)
                if self.kernel is not None and self.kernel.process.poll() is not None:
                    # The kernel died with what it held.
                    break
                if self.interactive:
                    self._turn_result(reason, open=True)
                    self._idle(reason)
                    continue
                # Nobody is there to start another turn: what the model's programs bring does.
                if reason not in ("answer", "done") or not self._busy():
                    break
                self._turn_result(reason, open=True)
                self._turn_told = True
                reason = self._await_programs()
                if reason is not None:
                    summary["status"] = decisions.TURN_ENDS[reason]
                    if reason not in ("answer", "done") and self.kernel is not None:
                        self.kernel.cancel()
                    break
            if reason in ("answer", "done") and self.kernel is not None:
                # The benchmark's convention at the end of an episode that was answered.
                self.kernel.cancel()
                _wrap_up(self.kernel, trace)
        except Closed:
            # Closed by the user or the host: the benchmark's convention ends it. Between
            # turns the summary keeps how the last turn ended; a turn that was cut short
            # (or a conversation that had none) is "closed".
            if self._turn_began is not None or not self._turns:
                summary["status"] = "closed"
            if self.kernel is not None:
                _wrap_up(self.kernel, trace)
        except KeyboardInterrupt:
            summary["status"] = "interrupted"
            trace.emit("interrupted")
            raise
        except Exception as error:
            tb = _format_bounded_traceback()
            summary["status"] = "error"
            summary["error"] = f"{type(error).__name__}: {error}"
            if tb:
                summary["error_traceback"] = tb
            trace.emit("error", message=summary["error"], **({"traceback": tb} if tb else {}))
        finally:
            self._close_episode(token)
        return summary

    def _continue(self, kept: dict, state: str) -> None:
        """Go on with what an earlier process kept of this conversation (saved()): its
        messages, what the user said, its turns and the model's spending so far (its facts
        are in the new kernel already). What died with that process (the namespace, the
        rules, the units that ran) is a note the model reads with its next prompt, with
        the state as it is now; it starts no turn."""
        summary = self.summary
        self.messages = list(kept["messages"])
        self._said = [str(said) for said in kept.get("said") or self._said]
        self._turns = int(kept.get("turns") or 0)
        self._replied_at = kept.get("replied")
        spent = kept.get("summary") or {}
        for key, value in spent.items():
            if key in summary and type(value) in (int, float):
                summary[key] = value
        summary["decisions"] = dict(spent.get("decisions") or {})
        if isinstance(spent.get("status"), str):
            # (How its last turn ended, until its next one ends.)
            summary["status"] = spent["status"]
        self._logged = len(self.messages)
        self._recorded, self._recorded_last = len(self.messages), None
        units = [str(unit) for unit in kept.get("units") or ()]
        self._say([{"type": "input_text", "text": decisions.CONTINUED.format(
            units=": " + "; ".join(units) if units else "") + "\n" + state}])
        self._context_tokens = self._estimate_context_tokens()
        self.trace.emit("resumed", messages=len(kept["messages"]), facts=sorted(self._facts), units=units)

    def _save(self) -> None:
        """Write what continues this conversation in another process (CONVERSATION_FILE), at
        every call of the model and every turn's end: with a user or without one (a run
        nobody talks to is continued with a message as well). A sub-agent lives and ends
        with the process of the agent that started it."""
        if self.parent is not None:
            return
        with self._condition:
            kept = json.dumps({
                "schema_version": 1, "messages": self.messages, "said": self._said, "facts": self._facts,
                "units": [unit_text(identifier, unit, printed=False) for identifier, unit in self._units.items()],
                "turns": self._turns, "replied": self._replied_at, "summary": self.summary,
                "guides": self._guides_read,
            }, ensure_ascii=False)
        atomic_write(self.directory / CONVERSATION_FILE, kept)

    def _turn(self, skills, told) -> str:
        """One turn, from what started it to how it ended (a key of decisions.TURN_ENDS,
        whose status the summary takes). Its limits are its own: the model's calls and the
        wall time begin anew (without a user they are the run's, and go on from the turn
        before). An error ends the turn; so does cancel(). An answer leaves the model's units
        running, and so does the end of the day's spending (the model is not called, what
        runs goes on); after any other end they are cancelled, so that nothing starts a turn
        until the user says how to go on."""
        summary, trace = self.summary, self.trace
        summary.pop("error", None)
        summary.pop("error_traceback", None)
        from copy import deepcopy
        with self._condition:
            self._turns += 1
            self._turn_told = False
            # This turn's answer: none until it gives one.
            self.result = None
            self._silent_done_note = None
            self._turn_msg_start = len(self.messages)
            self._turn_replies = 0
            self._turn_compacted = False
            pre_len = len(self.messages)
            pre_last_content = (
                deepcopy(self.messages[-1].get("content"))
                if self.messages and self.messages[-1].get("role") == "user"
                else None
            )
            pre_logged = self._logged
            pre_replaces = self._replaces
            pre_recorded = self._recorded
            pre_recorded_last = self._recorded_last
            if self._turn_began is None:
                self._turn_began, self._waited = time.perf_counter(), 0.0
                self._calls_before = summary["model_calls"] + self.agents_usage["model_calls"]
                self._iterations = 0
        try:
            reason = self._loop(skills, told)
        except Interrupted:
            trace.emit("interrupted")
            reason = "interrupted"
        except Closed:
            raise
        except KernelDied as error:
            if self._interrupt:
                self.kernel = None
                trace.emit("interrupted")
                reason = "interrupted"
            else:
                tb = _format_bounded_traceback()
                summary["error"] = f"{type(error).__name__}: {error}"
                if tb:
                    summary["error_traceback"] = tb
                trace.emit("error", message=summary["error"], **({"traceback": tb} if tb else {}))
                reason = "error"
        except Exception as error:
            tb = _format_bounded_traceback()
            summary["error"] = f"{type(error).__name__}: {error}"
            if tb:
                summary["error_traceback"] = tb
            trace.emit("error", message=summary["error"], **({"traceback": tb} if tb else {}))
            reason = "error"
        with self._condition:
            self._interrupt = False
            if reason == "error" and self._turn_replies == 0 and not self._turn_compacted:
                # Roll back unsent user/wake content appended for a failed first call so
                # repeated provider errors (e.g. HTTP 400 / 5xx) never snowball messages[-1]
                # or poison turn_context dedupe (dropping unseen experience/ledger deltas).
                if pre_len < len(self.messages):
                    del self.messages[pre_len:]
                if pre_len > 0 and pre_last_content is not None and self.messages:
                    self.messages[pre_len - 1]["content"] = pre_last_content
                self._logged = min(pre_logged, len(self.messages))
                self._replaces = pre_replaces
                self._recorded = min(pre_recorded, len(self.messages))
                self._recorded_last = pre_recorded_last
                self._unanswered.clear()
                self._told_events = []
                self._told_sources.clear()
                self._told_urgent = False
                if self._pre_turn_context is not None:
                    self._last_turn_context, self._last_turn_context_body, self._last_turn_clock = self._pre_turn_context
                self._pre_turn_context = None
            else:
                if reason in ("interrupted", "spending") and self._turn_replies == 0 and not self._turn_compacted:
                    if self._pre_turn_context is not None:
                        self._last_turn_context, self._last_turn_context_body, self._last_turn_clock = self._pre_turn_context
                self._pre_turn_context = None
                if reason in decisions.TURN_STOPS:
                    # What reached the model in this turn and met no call of it is in its
                    # history: it starts no turn by itself, the user's next message does.
                    parts = [part for notice in self._notices.take(kinds=("message", "event", "note"))
                             for part in self._notice_parts(notice)]
                    if parts:
                        self._say(parts)
        summary["status"] = decisions.TURN_ENDS[reason]
        if reason not in ("answer", "done", "spending") and self.kernel is not None:
            self.kernel.cancel()
        return reason

    def _turn_result(self, reason: str, open: bool = False) -> None:
        """The end of a turn: learning reflects on it, the summary is written (`open`: the
        conversation goes on, which the file says, so that nothing takes it for ended),
        and the turn's result record says why it ended, in which session, the model's
        calls in it (its sub-agents' counted), the conversation's cost so far and the
        turn's seconds."""
        summary = self.summary
        began = self._turn_began
        if self.kernel is not None and began is not None:
            self._reflect_learning()
        self._write_summary(open)
        self.trace.emit(
            "turn_result", reason=reason, turn=self._turns, session=(self.identity or {}).get("session"),
            model_calls=summary["model_calls"] + self.agents_usage["model_calls"] - self._calls_before,
            cost_usd=round(summary["cost_usd"] + self.agents_usage["cost_usd"], 6),
            seconds=round(time.perf_counter() - began - self._waited, 3) if began is not None else 0.0,
            **({"result": self.result} if reason == "answer" and self.result is not None else {}),
            **({"error": summary["error"]} if summary.get("error") else {}))
        if callable(self.on_turn_done):
            try:
                self.on_turn_done(reason, self.result)
            except Exception:
                pass

    def _write_summary(self, open: bool = False) -> None:
        """Write the summary as it stands, and what continues the conversation; its
        spending is charged to the agent that started it."""
        summary = self.summary
        summary["wall_seconds"] = time.perf_counter() - self.started
        if self.agents_usage["started"] or self.agents_usage["model_calls"]:
            summary["agents"] = {**self.agents_usage, "cost_usd": round(self.agents_usage["cost_usd"], 6)}
        write_json(self.directory / "summary.json", {**summary, "open": True} if open else summary)
        self._save()
        self.charge_up()

    def _loop(self, skills, told) -> str:
        try:
            return self._steps(skills, told)
        finally:
            with self._condition:
                if self._request is not None:
                    self._settle(self._request, "unused", "the turn ended first")
                self._request = None

    def _steps(self, skills, told) -> str:
        """The loop of one turn: the model is told what its units ended with, asked on the
        trigger of what happened last (self.reason), and its reply's output is done
        (OUTPUTS), until an output, a unit, a limit or the environment ends the turn: how
        it ended (decisions.TURN_ENDS). No program holds the loop."""
        config, summary, runtime = self.config, self.summary, self.config.runtime
        direct = runtime.get("mode", "program") == "direct"
        post_calls = runtime.get("post_policy_calls")
        # What the outputs share in this loop. Direct control: the agent's action vocabulary
        # turns each <action> into a program (runtime.actions, "module:function").
        # malformed_from: the first reply without a valid block since the last valid one (such
        # exchanges leave the history once a valid reply comes). empties: empty replies in a row asked
        # again (EMPTY_RETRIES). post_calls: the model's calls after the learned policy's first
        # run are bounded (finishing with its own tools cost half the spend for no score), from
        # self._post_from on; then the policy runs on.
        loop = SimpleNamespace(skills=skills, told=told, direct=direct, kinds=DIRECT_KINDS if direct else KINDS,
                               actions=_object(runtime["actions"]) if direct else None,
                               malformed_from=None, empties=0,
                               post_calls=None if post_calls is None else int(post_calls))
        self._active_kinds = loop.kinds
        # What the first call of the turn is made for: the instruction, else what started
        # the turn (a message or an event it was told comes first: _think).
        self.reason = "start" if self._turns == 1 else "unit_end"
        overflow_recoveries = 0
        with self._condition:
            self._upto = LATER
        while True:
            self._checkpoint()
            self._load_due_skills()
            with self._condition:
                selected = tuple(self._activation_queue.values())
            self._activate_library(selected)
            self._trial_at_boundary()
            self._checkpoint()
            if ended := self._ended_by_unit(loop):
                return ended
            self._deliver(loop)
            with self._condition:
                silent_note = self._silent_done_note
                self._silent_done_note = None
            if silent_note is not None:
                self.result = None
                self.trace.emit("done", note=silent_note)
                return "done"
            if ended := self._ended_by_unit(loop):
                return ended
            self._compact_if_due(loop)
            overflow_error = None
            with self._condition:
                if config.max_model_calls and config.max_model_calls > 0 and self._iterations >= config.max_model_calls:
                    return "budget"
                policy = (self._post_from is not None and loop.post_calls is not None
                          and summary["model_calls"] - self._post_from >= loop.post_calls and not self._message_waits())
                if time_expired(self.seconds_left()):
                    return "wall_time"
                if not self._within_budget():
                    return "cost"
                if self._spending_refused():
                    return "spending"
                if not policy:
                    if self._notices.pending(self._upto):
                        continue        # (It came meanwhile: told first.)
                    asked = self._urgent
                    current = self._think()
                    self._condition.wait_for(lambda: current.back(0) or self._closing or self._interrupt)
                    if self._closing:
                        raise Closed()
                    if self._interrupt:
                        raise Interrupted()
                    self._request = None
                    if current.cancelled:
                        # Set aside (a message, an event, a unit's end came first), or out of time.
                        if isinstance(current.error, ThoughtCancelled) and "deadline" in str(current.error):
                            raise current.error
                        continue
                    try:
                        reply = current.wait()
                    except Exception as error:
                        if is_context_overflow(error) and overflow_recoveries < 2:
                            overflow_error = error
                            self._settle(current, "unused", "context window exceeded; compacting")
                        else:
                            raise
                    if overflow_error is None:
                        self._turn_replies += 1
                        self._replied_at = time.time()
                        self._reply_pace = (float(getattr(reply, "seconds", 0.0) or 0.0), max(0.0, self._still() - self._still_at_call))
                        if reply.usage.get("context_window"):
                            self._context_window = int(reply.usage["context_window"])
                        self._context_tokens = (
                            int(reply.usage.get("input_tokens") or 0) + int(reply.usage.get("output_tokens") or 0)
                            or (sum(row["chars"] for row in context_summary(current.messages, current.system))
                                + len(reply.text)) // 4)
                        self._settle(current, "used")
                        self._unanswered.clear()
                        self._told_events = []
                        self._told_sources.clear()
                        self._told_urgent = False
                        loop.revision, loop.urgent = current.revision, asked
                        loop.call, loop.thought = current.call, current.id
            if overflow_error is not None:
                overflow_recoveries += 1
                reported = parse_context_overflow_limit(overflow_error)
                if reported:
                    existing = self.__dict__.get("_context_window")
                    self._context_window = min(int(existing), reported) if existing else reported
                self.trace.emit(
                    "compaction",
                    action="overflow_detected",
                    attempt=overflow_recoveries,
                    reported_window=reported,
                    error=str(overflow_error)[:300],
                )
                self._emergency_compact(loop, window=reported or self.__dict__.get("_context_window"))
                continue
            if policy:
                return self._policy_to_end()
            output, parsed = self._output(reply, loop)
            if ended := getattr(self, decisions.OUTPUTS[output])(reply, parsed, loop):
                return ended

    def _ended_by_unit(self, loop) -> str | None:
        """How a unit ended the turn, if one did: the episode ended in it, or it called
        finish() (which a message or an unresolved event for the model overrides)."""
        with self._condition:
            end, self._run_end = self._run_end, None
            if end is None:
                return None
            if end == "episode_ended":
                return "episode_ended"
            if self._unanswered or self._notices.pending(kinds=("message", "event")):
                return None
        return self._out_answer(None, SimpleNamespace(body=end[1], source="program"), loop)

    def _output(self, reply, loop) -> tuple[str, object]:
        """What a reply does (a key of OUTPUTS) and its parsed block (or the error that kept
        it from parsing); the reply joins the trace and the history."""
        trace, messages = self.trace, self.messages
        tool_calls = list(getattr(reply, "tool_calls", None) or ())
        if tool_calls:
            loop.empties = 0
            call_names = ", ".join((tc.get("function") or {}).get("name") or "?" for tc in tool_calls)
            presentation = {"kind": "tool_calls", "thought": (reply.text or "").strip(), "body": call_names}
            self._record_reply(reply, loop.call + 1, thought=loop.thought, presentation=presentation,
                               tool_calls=tool_calls)
            asst_msg: dict = {"role": "assistant", "content": reply.text or None, "tool_calls": tool_calls}
            if getattr(reply, "reasoning_details", None):
                asst_msg["reasoning_details"] = reply.reasoning_details
            elif getattr(reply, "reasoning", ""):
                asst_msg["reasoning_content"] = reply.reasoning
            messages.append(asst_msg)
            self._record()
            if loop.malformed_from is not None:
                dropped = len(messages) - 1 - loop.malformed_from
                del messages[loop.malformed_from:-1]
                self._logged -= dropped
                trace.emit("malformed_dropped", messages=dropped)
                loop.malformed_from = None
            all_silent = all(
                (str(((tc.get("function") or {}).get("name") or "")).strip() == "end_turn_silent")
                or (
                    self._native_host_map.get(str(((tc.get("function") or {}).get("name") or "")).strip())
                    == ("life", "end_turn_silent")
                )
                for tc in tool_calls
            )
            if not (all_silent and getattr(self, "allow_silent_turn", True)):
                commentary = (stream_reply_text(reply.text) or "").strip()
                if commentary:
                    trace.emit("commentary", text=commentary)
            return "tool_calls", tool_calls
        finish_reason = str(reply.usage.get("finish_reason") or "")
        is_incomplete = finish_reason == "length" or finish_reason.startswith("incomplete")
        if (not reply.text.strip() and not is_incomplete
                and loop.empties < decisions.EMPTY_RETRIES):
            return "empty", None
        loop.empties = 0
        # An empty reply is a format error after EMPTY_RETRIES, never an answer.
        plain = (not is_incomplete
                 and bool(reply.text.strip()) and not looks_like_action(reply.text))
        if self.uses_native_tools and plain:
            parsed = ProtocolError("plain prose reply")
            output = "message"
            presentation = {"kind": "message", "body": reply.text.strip()}
        else:
            try:
                if finish_reason == "length":
                    raise ProtocolError("The reply was truncated; nothing ran")
                if finish_reason.startswith("incomplete"):
                    raise ProtocolError(f"The reply was incomplete ({finish_reason}); nothing ran")
                parsed = parse_reply(reply.text, loop.kinds)
                parsed.program = (loop.actions(parsed.body, skills=frozenset(loop.skills),
                                               allow_skills=bool(self.config.runtime.get("fixed_skills", False)))
                                  if parsed.kind == "action" else parsed.body)
                presentation = {"kind": parsed.kind, "thought": (parsed.thought or "").strip(), "body": parsed.body}
                output = {"python": "program", "action": "program"}.get(parsed.kind, parsed.kind)
            except (ProtocolError, ValueError) as failed:
                parsed, output = failed, "message" if plain else "invalid"
                presentation = {"kind": "message" if plain else "invalid", "body": reply.text.strip() if plain else ""}
        self._record_reply(reply, loop.call + 1, thought=loop.thought, presentation=presentation)
        messages.append({"role": "assistant", "content": reply.text})
        self._record()
        if output == "invalid":
            if loop.malformed_from is None:
                loop.malformed_from = len(messages) - 1
        elif loop.malformed_from is not None:
            dropped = len(messages) - 1 - loop.malformed_from
            del messages[loop.malformed_from:-1]
            self._logged -= dropped
            trace.emit("malformed_dropped", messages=dropped)
            loop.malformed_from = None
        return output, parsed

    # The outputs of a reply (OUTPUTS): what one returns is how the turn ended (None: it goes on).

    def _out_empty(self, reply, parsed, loop):
        """Reasoning only: asked again at once, with no format error to show."""
        loop.empties += 1
        self.summary["empty_replies"] = self.summary.get("empty_replies", 0) + 1
        self.trace.emit("empty_reply", call=self.summary["model_calls"], usage=reply.usage, seconds=reply.seconds,
                        **({"reasoning": reply.reasoning} if reply.reasoning else {}))
        self.reason = "empty"

    def _current_output(self, loop):
        """Whether the reply being done knew of everything that set a call aside: no notice
        of priority `now` came since its call was made."""
        return loop.urgent == self._urgent

    def _out_invalid(self, reply, parsed, loop):
        """A reply nothing came of: told why, and asked again."""
        if reply.usage.get("finish_reason") == "length":
            if self.uses_native_tools:
                text = (f"Your reply was cut off after {reply.usage.get('output_tokens')} tokens, so nothing ran. "
                        "Continue with a shorter, focused tool call or answer.")
            else:
                # The reply hit the output limit before its closing tag.
                text = (f"Your reply was cut off after {reply.usage.get('output_tokens')} tokens, before the "
                        f"closing tag, so nothing ran. Write the program again more compactly: short "
                        f"comments, helper functions for repeated steps.")
        else:
            blocks = "<action> or <wait>" if loop.direct else "<python>, <verify>, <wait> or <answer>"
            text = (f"Format error: {parsed}. Nothing ran. Reply with the {blocks} block itself, starting with its "
                    "opening tag, or with your answer in plain text.")
        self._came_to(text)
        self.trace.emit("protocol_error", message=str(parsed), truncated=reply.usage.get("finish_reason") == "length")
        self.reason = "format"

    def _out_answer(self, reply, parsed, loop):
        """The model's answer: a reply that is text, the reply's <finish>, or a program's
        finish() (source "program"), all the same. The turn ends with it; the conversation
        and the units that run go on."""
        source = getattr(parsed, "source", None)
        if source is None:
            with self._condition:
                if not self._current_output(loop):
                    return None
        # (A reply without a block parsed to no block: its text is the answer.)
        text = reply.text if isinstance(parsed, Exception) else parsed.body
        from harness.runtime.learning.active import is_active

        if is_active(self.config.runtime) and self._within_budget():
            before = getattr(self, "_library_version", None)
            self._trial_at_boundary()
            if getattr(self, "_library_version", None) != before:
                self._came_to("The host activated your proposal. Use the new revision in a brief practice program, "
                              "check what it does, then answer with the result.")
                self.reason = "program_end"
                return None
        self.result = text.strip()
        if isinstance(parsed, Exception):
            # (The reply is already recorded by _output: reply_call names it, so that
            # transcript consumers do not show it twice.)
            self.trace.emit("agent_message", text=self.result, reply_call=loop.call + 1)
        else:
            self.trace.emit("finish", text=text, **({"source": source} if source else {}))
        return "answer"

    def _out_done(self, reply, parsed, loop):
        """Silent turn completion (<done>note</done>): the model decided nothing needs to be
        said to the user (e.g. a proactive wake with nothing worth reporting)."""
        with self._condition:
            if not self._current_output(loop):
                return None
        self.result = None
        note = str(getattr(parsed, "body", "") or "").strip()[:500]
        self.trace.emit("done", note=note)
        return "done"

    def _decide_request(self, record):
        """A program asks the model with decide(): the question is told at once, and the
        program waits for the <answer> (_out_decision)."""
        with self._condition:
            self._asked.append(record)
            self.trace.emit("decide", unit=record.get("unit"), question=record.get("question"))
            shown = record.get("show") or ""
            tpl = decisions.DECIDE_ASKED_NATIVE if self.uses_native_tools else decisions.DECIDE_ASKED
            self._put("note", NOW, tpl.format(
                unit=record.get("unit") or "?", question=record.get("question") or "",
                shown=f"\n{shown}" if shown else ""))

    def _out_decision(self, reply, parsed, loop):
        """The model's <answer> goes to the program that asked first and still waits."""
        with self._condition:
            asked = self._asked.pop(0) if self._asked else None
        if asked is None:
            self._came_to(decisions.NO_QUESTION)
            self.reason = "rejected"
            return None
        self.trace.emit("decide_answer", unit=asked.get("unit"), answer=parsed.body)
        if self.kernel is not None:
            self.kernel.answer(asked["id"], {"value": parsed.body})
        self._came_to(decisions.ANSWERED.format(unit=asked.get("unit") or "?"))
        self.reason = "answered"
        return None

    def _out_wait(self, reply, parsed, loop):
        """The model waits by choice: no call is made until a notice reaches it (the end of
        a unit it started, a message, an event, a note), or its time is over (the block's
        seconds: as long as it asks for; a wait without a time gets
        runtime.longest_wait_seconds). It is told which. A wait carries the check the model
        looks at when it ends (<check>): a program that only reads, which runs then and
        whose output the model is told with the end of the wait."""
        # (An agent of direct actions writes no programs: its wait carries no check.)
        check = None if loop.direct else wait_check(parsed.body)
        if check is None and not loop.direct:
            self.trace.emit("wait_refused", reason="no_check")
            self._came_to(decisions.NO_CHECK)
            self.reason = "rejected"
            return None
        asked = wait_seconds(parsed.body)
        limit = cap_timeout(asked if asked is not None else self._longest_wait, self.seconds_left())
        began = time.monotonic()
        mine = bool(self._programs)

        def reached():
            waking = self._notices.pending(waking=True)
            return "unit" if self._run_end is not None else waking[0].kind if waking else None

        with self._condition:
            self.trace.emit("wait", seconds=round(limit, 3), **({"asked": asked} if asked is not None else {}))
            self._condition.wait_for(lambda: reached() or self._closing or self._pause or self._interrupt,
                                     timeout=limit)
            why = reached() or ("time" if time.monotonic() - began >= limit else "pause")
            waited = time.monotonic() - began
            if mine:
                self._waits = (self._waits[0] + 1, self._waits[1] + waited)
            self.trace.emit("wait_end", why=why, seconds=round(waited, 3))
            self._came_to(decisions.WAIT_ENDED.format(seconds=waited,
                                                      why=decisions.WAIT_ENDS.get(why, "the user paused")))
            # (After a wait the queue is told whole.)
            self._upto = LATER
            self.reason = "wait_end"
            closing = self._closing
        if check is not None and why != "pause" and not closing:
            self._came_to(decisions.CHECK_RAN.format(output=self._run_check(check)))

    def _run_check(self, check) -> str:
        """Run a wait's check as a program that only reads (nothing in it acts) and return
        what it printed, or its error."""
        kernel = self.kernel
        if kernel is None:
            return "(no kernel: the check did not run)"
        try:
            result = kernel.run("__only_reads__()\n" + check, timeout=30)
        except Exception as error:
            return f"(the check did not run: {type(error).__name__}: {error})"
        output = (result.get("stdout") or "").strip()
        error = result.get("error")
        if error:
            output += ("\n" if output else "") + f"Error: {str(error).strip()}"
        self.trace.emit("wait_check", status=result.get("status"), output=output[:4000])
        return output or "(it printed nothing)"

    def _out_verify(self, reply, parsed, loop):
        """The verifier's answer on the reply's claim, with the views it judged."""
        with self._condition:
            if not self._current_output(loop):
                return None
        try:
            answer, view = self._verify(parsed.body)
        except ThoughtCancelled:
            with self._condition:
                if self._notices.pending() or self._closing:
                    return None
            raise
        with self._condition:
            self._state_now = view["state"]
        self._came_to([{"type": "input_text", "text": f"Verifier: {answer}"},
                       *(image_parts(view["images"], self.cameras) if self._standing else [])])
        self.reason = "verify"

    def _verify(self, claim, cameras=None, request=None):
        cameras = cameras if cameras is not None else self.cameras
        with self._span("env", "observe"):
            view = self.env.call("observe", episode_id=self.episode, cameras=cameras)
        if self.verifier is None:
            answer = "Verifier disabled in this configuration."
        elif self._standing:
            content = [{"type": "input_text", "text": f"Claim: {claim}"},
                       *image_parts(view["images"], cameras)]
            reply = self._ask_role("verifier", self.verifier,
                                   EMBODIMENT_TEXT[self.config.embodiment]["verifier"],
                                   [{"role": "user", "content": content}], request)
            answer = reply.text.strip()
        else:
            # The verifier judges on what the model itself can get: the state, the structure
            # the environment reports as text, and its views (a verifier that reads images).
            told = EMBODIMENT_TEXT[self.config.embodiment]
            structure = (request or {}).get("evidence")
            if structure is None and request is None:
                structure = self._evidence()
            text = (f"Claim: {claim}\n{told['state_label']}: "
                    f"{state_text(view['state'], self.config.embodiment, self._steps_shown())}"
                    + (f"\nWhat the environment reports as text:\n{str(structure)[:12000]}" if structure else ""))
            images = image_parts(view["images"], cameras) if {**self.config.main, **self.config.verifier}.get(
                "images") is not False else []
            reply = self._ask_role("verifier", self.verifier, told["verifier"] + VERIFIER_EVIDENCE,
                                   [{"role": "user", "content": [{"type": "input_text", "text": text}, *images]}],
                                   request)
            answer = reply.text.strip()
        self.trace.emit("verify", claim=claim, answer=answer)
        return answer, view

    def _evidence(self) -> str:
        """What the environment reports as text for a claim (its session's __evidence__: a
        window's elements, a page's text), read between programs; empty when it has none."""
        kernel = self.kernel
        if kernel is None:
            return ""
        try:
            result = kernel.run("__evidence__()", timeout=30)
        except Exception:
            return ""
        return (result.get("stdout") or "").strip() if result.get("status") == "ok" else ""

    def _ask_role(self, role, chat, system, messages, request=None, *, tools=None):
        request = request or {}
        origin = request.get("id")
        with self._condition:
            if origin in self._cancelled_origins or request.get("revision", self._revision) != self._revision:
                raise ThoughtCancelled("The calling entry stopped")
            if self.config.max_cost_usd is not None and (
                    self.summary["cost_usd"] + self.agents_usage["cost_usd"] >= self.config.max_cost_usd):
                raise RuntimeError("The session model cost budget is exhausted")
            thought = Thought(role, decisions.REQUESTS[role], chat, system, messages,
                              timeout=cap_timeout(None, self.seconds_left()), revision=self._revision, origin=origin,
                              owner={**self._who().get("who", {}), "entry": request.get("entry"),
                                     "frame": request.get("frame")}, tools=tools, **self._spending())
            self._thoughts.submit(thought)
        return thought.wait()

    def _thought_request(self, request):
        """Answer the calling entry without holding the kernel reader or worker tick."""
        role = request.get("role")
        try:
            if role == "verifier":
                if self.verifier is None:
                    value = None
                else:
                    text, _ = self._verify(str(request.get("claim") or request.get("text")),
                                           request.get("cameras"), request)
                    value = {"text": text}
            elif role in ("observer", "vlm", "pointer"):
                content = [*({"type": "input_image", "image_url": image, "detail": "auto"}
                             for image in request.get("images") or ()),
                           {"type": "input_text", "text": str(request.get("text") or "")}]
                reply = self._ask_role(role, self._role_chat(role), str(request.get("system") or ""),
                                       [{"role": "user", "content": content}], request)
                value = {"text": reply.text, "usage": reply.usage, "seconds": reply.seconds}
            else:
                raise ValueError(f"Unknown program model role: {role!r}")
            answer = {"value": value}
        except Exception as error:
            answer = {"error": f"{type(error).__name__}: {error}"}
        if self.kernel is not None:
            self.kernel.answer(request["id"], {"thought": True, **answer})

    def _role_chat(self, role):
        from harness.runtime.decision.model import ChatModel

        if role == "verifier":
            return self.verifier
        field = "vlm" if role == "observer" else role
        config = self.config.runtime.get(field)
        if not isinstance(config, dict) or not config.get("model"):
            raise RuntimeError(f"No model is configured for {role}")
        config = {key: value for key, value in config.items() if key not in ("point_format", "class")}
        extra = {"max_image_side": 0} if config.get("backend") == "openai_chat" else {}
        if role == "observer":
            observer = self.config.runtime.get("observer") or {}
            config.update(reasoning_effort=observer.get("reasoning_effort", "none"),
                          max_output_tokens=int(observer.get("max_output_tokens", 1200)))
        return ChatModel({"max_output_tokens": 1024, "temperature": 0.0, "extra_body": extra, **config})

    def _policy_to_end(self) -> str:
        """The model's calls after the learned policy's run are used up: it runs on to the
        end, which ends the turn (how: decisions.TURN_ENDS)."""
        trace, summary, kernel = self.trace, self.summary, self.kernel
        with self._span("program", "policy to the end"):
            result = kernel.run("__policy_to_end__()", timeout=self._cell_timeout(policy=True))
        trace.emit("policy_to_end", status=result["status"], error=result.get("error"))
        _cell_usage(summary, result)
        if result.get("strategy"):
            summary["strategy"] = result["strategy"]
        if result["status"] == "episode_ended":
            return "episode_ended"
        trace.emit("finish", text="the model's calls after the policy's run were used up", source="harness")
        return "answer"

    def _out_tool_calls(self, reply, tool_calls, loop):
        """Dispatch structured OpenAI `tool_calls` while preserving 100% of Layer 2/3
        Think-While-Act semantics:
        - `end_turn_silent`: closes paired tool receipt & ends turn silently (0 extra LLM calls).
        - `life__*` host tools: run directly in the host process (0ms kernel cold start).
        - `python`: runs via `kernel.start(code, self._grace)`; fast cells return output in
          `role: "tool"`, long-running cells return an immediate running-unit receipt so
          the background unit continues in parallel while the model keeps thinking.
        - `wait` / `answer_program` / `verify`: map 1:1 onto TaskRun's non-blocking primitives.
        Every `tool_call_id` ALWAYS receives a paired `role: "tool"` message."""
        trace, summary, messages = self.trace, self.summary, self.messages
        silent_done_note: str | None = None
        turn_end: str | None = None
        batch_errors: list[str] = []
        interrupted_in_batch = False
        deferred_silent: list[tuple[int, str, str, str, tuple[str, str] | None]] = []

        def _append_tool_result(call_id: str, name: str, content: str, *, record: bool = True) -> int:
            messages.append({
                "role": "tool",
                "tool_call_id": call_id,
                "name": name,
                "content": content,
            })
            if record:
                self._record()
            return len(messages) - 1

        for tc in tool_calls:
            call_id = str(tc.get("id") or "call_0")
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "").strip()
            with self._condition:
                interrupted_now = self._interrupt
            if interrupted_now:
                interrupted_in_batch = True
                dropped_name = name or "tool"
                summary.setdefault("dropped_tools", []).append(dropped_name)
                if name in self._native_host_map:
                    ns, sub = self._native_host_map[name]
                    trace.emit(
                        "host_tool",
                        namespace=ns,
                        name=sub,
                        args=[],
                        kwargs={},
                        ok=False,
                        dropped=True,
                        error="tool call dropped because turn was interrupted",
                        error_kind="dropped",
                    )
                _append_tool_result(
                    call_id,
                    dropped_name,
                    json.dumps({"interrupted": True, "dropped": True}),
                )
                continue
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
                if not isinstance(args, dict):
                    raise ValueError("tool arguments must be a JSON object")
            except Exception as err:
                _append_tool_result(call_id, name or "unknown", json.dumps({"error": f"invalid JSON arguments: {err}"}))
                batch_errors.append(f"{name or 'unknown'}: invalid JSON arguments")
                self.reason = "error"
                continue

            # 1. Silent turn completion (`end_turn_silent`) — deferred until sibling calls in the
            #    same batch finish so a failing sibling (in either order) is never swallowed silently.
            if name == "end_turn_silent" or self._native_host_map.get(name) == ("life", "end_turn_silent"):
                reason = str(args.get("reason") or "").strip() or "no reply needed"
                host_target = self._native_host_map.get(name) or self._native_host_map.get("end_turn_silent")
                msg_idx = _append_tool_result(call_id, name, "", record=False)
                deferred_silent.append((msg_idx, call_id, name, reason, host_target))
                continue

            # 2. Host-owned tools (`life__*`, etc.) — direct host execution, 0ms kernel startup!
            if name in self._native_host_map:
                ns, sub = self._native_host_map[name]
                host_fn = ((self.host_tools or {}).get(ns) or {}).get(sub)
                if not callable(host_fn):
                    _append_tool_result(call_id, name, json.dumps({"error": f"unknown host tool {name}"}))
                    batch_errors.append(f"{name}: unknown host tool")
                    self.reason = "error"
                    continue
                schema = getattr(host_fn, "_mcp_schema", None)
                validation = validate_tool_arguments(name, args, schema)
                if validation is not None:
                    err_text = validation["error"]
                    trace.emit("host_tool", namespace=ns, name=sub, args=[], kwargs=args, ok=False, error=err_text,
                               refused=False, error_kind="invalid_arguments")
                    _append_tool_result(call_id, name, json.dumps(validation, ensure_ascii=False))
                    batch_errors.append(f"{name}: {err_text[:120]}")
                    self.reason = "error"
                    continue
                try:
                    value = host_fn(**args)
                    trace.emit("host_tool", namespace=ns, name=sub, args=[], kwargs=args, ok=True, result=value)
                    if isinstance(value, dict) and value.get("error") and value.get("ok") is not True:
                        batch_errors.append(f"{name}: {str(value.get('error'))[:120]}")
                    serialized = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
                    _append_tool_result(call_id, name, self._truncate_host_tool_output(serialized, 48000))
                    self.reason = "program_end"
                except Exception as err:
                    err_text = str(err) or type(err).__name__
                    is_refused = self._is_host_tool_refusal(err)
                    trace.emit("host_tool", namespace=ns, name=sub, args=[], kwargs=args, ok=False, error=err_text,
                               refused=is_refused, error_kind="refused" if is_refused else "failed")
                    _append_tool_result(call_id, name, json.dumps({"error": err_text}, ensure_ascii=False))
                    batch_errors.append(f"{name}: {err_text[:120]}")
                    self.reason = "error"
                continue

            # 3. Persistent Python kernel (`python`) — non-blocking past `grace` (Think-While-Act!)
            if name == "python":
                if self._local_exec_disabled():
                    _append_tool_result(
                        call_id,
                        name,
                        json.dumps({"error": "Python execution is disabled in shared or non-owner conversations."}),
                    )
                    batch_errors.append("python: disabled in shared or non-owner conversations")
                    self.reason = "rejected"
                    continue
                code = str(args.get("code") or "")
                if not code.strip():
                    _append_tool_result(call_id, name, json.dumps({"error": "python tool requires non-empty 'code'"}))
                    batch_errors.append("python: empty code")
                    self.reason = "rejected"
                    continue
                if self._purpose_required and not loop.direct and not decisions.says_purpose(code):
                    trace.emit("program_refused", reason="no_purpose")
                    _append_tool_result(call_id, name, decisions.NO_PURPOSE)
                    batch_errors.append("python: refused (no_purpose)")
                    self.reason = "rejected"
                    continue
                guard = getattr(self, "action_guard", None)
                if callable(guard):
                    blocked = guard("python", {"code": code[:400]})
                    if isinstance(blocked, dict) and blocked.get("end") == "refused":
                        note = str(blocked.get("reason") or "blocked by Behavior Tree")
                        trace.emit("program_refused", reason="behavior_tree_stop", detail=note)
                        _append_tool_result(
                            call_id,
                            name,
                            json.dumps({"error": note, "reason": "behavior_tree_stop"}, ensure_ascii=False),
                        )
                        batch_errors.append(f"python: {note[:120]}")
                        self.reason = "rejected"
                        continue
                if not self._approved(code):
                    _append_tool_result(call_id, name, "Program was not approved by the user; nothing ran.")
                    batch_errors.append("python: not approved")
                    self.reason = "rejected"
                    continue
                kernel = self._ensure_kernel()
                self._load_due_skills()
                with self._condition:
                    waiting = self._pause or self._closing
                if waiting:
                    trace.emit("program_held")
                    self._checkpoint()
                with self._condition:
                    replaced = waiting and self._message_waits()
                    if replaced or not self._current_output(loop):
                        trace.emit("program_dropped", reason="user_message" if replaced else "inputs_changed")
                        note = ("The user paused before this program ran, so nothing ran." if waiting
                                else "Something reached you before this program ran, so nothing ran.")
                        _append_tool_result(call_id, name, note)
                        self.reason = "user"
                        continue
                    summary["cells"] += 1
                    number, span = summary["cells"], uuid.uuid4().hex[:12]
                    started = {"number": number, "code": code, "action": None, "span": span, "unit": None}
                    trace.emit("span_start", id=span, lane="program", name=f"program {number}", parent=None)

                def announce(cell, _started=started):
                    with self._condition:
                        if self._still_since is not None:
                            self._still_total, self._still_since = self._still(), None
                        self._programs[cell] = _started
                        self._waits = (0, 0.0)

                background = bool(args.get("background"))
                cell_grace = 0.0 if background else self._grace
                try:
                    result = kernel.start(code, cell_grace, timeout=self._cell_timeout(),
                                          name=f"program {number}", announce=announce)
                except KernelDied as error:
                    trace.emit("span_end", id=span, error=f"KernelDied: {error}"[:300])
                    trace.emit("kernel_died", message=str(error))
                    batch_errors.append(f"python: KernelDied: {error}")
                    if self._interrupt:
                        _append_tool_result(call_id, name, f"KernelDied: {error}")
                        self.kernel = None
                        continue
                    if time_expired(self.seconds_left()):
                        _append_tool_result(call_id, name, f"KernelDied: {error}")
                        turn_end = "wall_time"
                        continue
                    if self._closing or ("code -15" in str(error) and getattr(self.env, "closed", False)):
                        _append_tool_result(call_id, name, f"KernelDied: {error}")
                        raise
                    self._consecutive_kernel_crashes = getattr(self, "_consecutive_kernel_crashes", 0) + 1
                    self._recover_dead_kernel(kernel)
                    if self._consecutive_kernel_crashes >= MAX_CONSECUTIVE_KERNEL_CRASHES:
                        _append_tool_result(call_id, name, f"KernelDied: {error}")
                        raise
                    trace.emit(
                        "kernel_recovered",
                        crashes=self._consecutive_kernel_crashes,
                        error=str(error)[:300],
                    )
                    _append_tool_result(call_id, name, self._kernel_recovery_feedback(error))
                    self.reason = "error"
                    continue
                self._consecutive_kernel_crashes = 0

                if result["status"] != "running":
                    self._unit_arrived(result, post_notice=False)
                    feedback = cell_feedback(result, number)
                    with self._condition:
                        others = any(_models(u) for u in self._units.values())
                    status = result["status"]
                    if status == "ok" and not others:
                        feedback += decisions.PROGRAM_ENDED
                    _append_tool_result(call_id, name, feedback)
                    # Attach any visual/guide outputs from the completed cell for the next call
                    extra_parts: list[dict] = []
                    for page in result.get("pages") or ():
                        if page.get("file"):
                            extra_parts.append({"type": "input_text", "text": decisions.GUIDE_PAGE.format(
                                name=page["name"], page=_guide_page(page["file"]))})
                            with self._condition:
                                self._guides_read.setdefault(page["name"], page["file"])
                    extra_parts.extend(report_parts(f"Program {number}", result))
                    for item in result.get("attachments", [])[:6]:
                        extra_parts.append({"type": "input_text", "text": f"show(): {item['caption']}"})
                        extra_parts.append({"type": "input_image", "image_url": item["image_url"], "detail": "auto"})
                    if result.get("looks"):
                        extra_parts += view_parts(result["looks"]) if self._images else self._described(result["looks"])
                    if extra_parts:
                        self._outcome.extend(extra_parts)
                    if status == "error":
                        batch_errors.append(f"python: {str(result.get('error') or 'execution error')[:120]}")
                    self.reason = {"escalated": "escalation", "error": "error"}.get(status, "program_end")
                    if status == "episode_ended":
                        turn_end = "episode_ended"
                else:
                    # Still running past `grace` -> Immediate Receipt! Unit stays live in background.
                    with self._condition:
                        still_running = started in self._programs.values()
                    if still_running:
                        receipt = (decisions.RUNNING.format(number=number, unit=result["unit"])
                                   if self._realtime_control
                                   else decisions.RUNNING_INTERACTIVE.format(unit=result["unit"]))
                    else:
                        receipt = f"Program {number} (unit {result['unit']}) completed; see the notice below."
                    _append_tool_result(call_id, name, receipt)
                    self.reason = "program_running"
                continue

            # 4. Non-blocking wait (`wait`)
            if name == "wait":
                raw_sec = args.get("seconds")
                asked = float(raw_sec) if isinstance(raw_sec, (int, float)) else None
                check = str(args.get("check") or "").strip() or None
                limit = cap_timeout(asked if asked is not None else self._longest_wait, self.seconds_left())
                began = time.monotonic()
                mine = bool(self._programs)

                def _reached():
                    waking = self._notices.pending(waking=True)
                    return "unit" if self._run_end is not None else waking[0].kind if waking else None

                with self._condition:
                    trace.emit("wait", seconds=round(limit, 3), **({"asked": asked} if asked is not None else {}))
                    self._condition.wait_for(lambda: _reached() or self._closing or self._pause or self._interrupt,
                                             timeout=limit)
                    why = _reached() or ("time" if time.monotonic() - began >= limit else "pause")
                    waited = time.monotonic() - began
                    if mine:
                        self._waits = (self._waits[0] + 1, self._waits[1] + waited)
                    trace.emit("wait_end", why=why, seconds=round(waited, 3))
                    msg = decisions.WAIT_ENDED.format(
                        seconds=waited, why=decisions.WAIT_ENDS.get(why, "the user paused"),
                    )
                    self._upto = LATER
                    self.reason = "wait_end"
                    closing = self._closing
                if check is not None and why != "pause" and not closing:
                    msg += "\n" + decisions.CHECK_RAN.format(output=self._run_check(check))
                _append_tool_result(call_id, name, msg)
                continue

            # 5. Mid-flight decision answer (`answer_program`)
            if name == "answer_program":
                answer_text = str(args.get("answer") or "")
                with self._condition:
                    asked_req = self._asked.pop(0) if self._asked else None
                if asked_req is None:
                    _append_tool_result(call_id, name, decisions.NO_QUESTION)
                    batch_errors.append("answer_program: no pending question")
                    self.reason = "rejected"
                else:
                    trace.emit("decide_answer", unit=asked_req.get("unit"), answer=answer_text)
                    if self.kernel is not None:
                        self.kernel.answer(asked_req["id"], {"value": answer_text})
                    _append_tool_result(call_id, name, decisions.ANSWERED.format(unit=asked_req.get("unit") or "?"))
                    self.reason = "answered"
                continue

            # 6. Verifier (`verify`)
            if name == "verify":
                claim = str(args.get("claim") or args.get("code") or "")
                try:
                    answer_v, view = self._verify(claim)
                    with self._condition:
                        self._state_now = view["state"]
                    _append_tool_result(call_id, name, f"Verifier: {answer_v}")
                    if self._standing:
                        img = image_parts(view["images"], self.cameras)
                        if img:
                            self._outcome.extend(img)
                    self.reason = "verify"
                except ThoughtCancelled:
                    _append_tool_result(call_id, name, "Verification was cancelled because a newer notice arrived.")
                    self.reason = "verify"
                continue

            # 7. Unknown tool -> return clear error so the model can self-correct without 400
            _append_tool_result(call_id, name or "unknown", json.dumps({"error": f"unknown tool {name!r}"}))
            batch_errors.append(f"unknown tool {name!r}")
            self.reason = "rejected"

        if deferred_silent:
            if not getattr(self, "allow_silent_turn", True):
                payload = json.dumps(
                    {
                        "ok": False,
                        "silent": False,
                        "error": (
                            "end_turn_silent is only available on autonomous wakes and shared rooms; "
                            "reply in plain text to the owner instead (do not use it to wait for background tasks)."
                        ),
                    },
                    ensure_ascii=False,
                )
                for msg_idx, _call_id, _name, _reason, _host_target in deferred_silent:
                    messages[msg_idx]["content"] = payload
                with self._condition:
                    self._silent_done_note = None
                silent_done_note = None
                self.reason = "rejected"
            elif batch_errors or interrupted_in_batch:
                err_summary = "; ".join(batch_errors)[:300]
                payload = json.dumps(
                    {
                        "ok": False,
                        "silent": False,
                        "error": (
                            f"end_turn_silent was ignored because another tool call in the same batch failed "
                            f"({err_summary}). Inspect the error above and decide whether to retry or stop."
                            if batch_errors
                            else "end_turn_silent was ignored because the turn was interrupted."
                        ),
                    },
                    ensure_ascii=False,
                )
                for msg_idx, _call_id, _name, _reason, _host_target in deferred_silent:
                    messages[msg_idx]["content"] = payload
                with self._condition:
                    self._silent_done_note = None
                silent_done_note = None
                if batch_errors:
                    self.reason = "error"
            else:
                for msg_idx, _call_id, _name, reason, host_target in deferred_silent:
                    rejected_val = None
                    if host_target is not None:
                        ns, sub = host_target
                        host_fn = ((self.host_tools or {}).get(ns) or {}).get(sub)
                        if callable(host_fn):
                            try:
                                val = host_fn(reason=reason)
                                trace.emit("host_tool", namespace=ns, name=sub, args=[], kwargs={"reason": reason},
                                           ok=True, result=val)
                                if isinstance(val, dict) and (val.get("ok") is False or val.get("silent") is False):
                                    rejected_val = val
                            except Exception as err:
                                is_refused = self._is_host_tool_refusal(err)
                                trace.emit("host_tool", namespace=ns, name=sub, args=[], kwargs={"reason": reason},
                                           ok=False, error=str(err), refused=is_refused,
                                           error_kind="refused" if is_refused else "failed")
                                rejected_val = {"ok": False, "silent": False, "error": str(err)}
                    if rejected_val is not None:
                        messages[msg_idx]["content"] = json.dumps(rejected_val, ensure_ascii=False, default=str)
                        self.reason = "rejected"
                    else:
                        messages[msg_idx]["content"] = json.dumps(
                            {"ok": True, "silent": True, "note": reason},
                            ensure_ascii=False,
                        )
                        silent_done_note = reason
            self._record()

        if silent_done_note is not None:
            with self._condition:
                self._silent_done_note = None
            self.result = None
            trace.emit("done", note=silent_done_note)
            return "done"
        with self._condition:
            if self._interrupt:
                raise Interrupted()
        return turn_end

    def _out_program(self, reply, parsed, loop):
        """Start the reply's program as a unit of the model. The turn comes back at once:
        with the program's result when it was over within the grace, else with its handle;
        the result then reaches the model when the unit ends (_unit_arrived)."""
        trace, summary = self.trace, self.summary
        if self.uses_native_tools and self._local_exec_disabled():
            trace.emit("program_refused", reason="authority_restricted")
            self._came_to("Python execution is disabled in shared or non-owner conversations; use the available host tools or reply directly.")
            self.reason = "rejected"
            return None
        program = parsed.program
        if self._purpose_required and not loop.direct and not decisions.says_purpose(program):
            trace.emit("program_refused", reason="no_purpose")
            self._came_to(decisions.NO_PURPOSE)
            self.reason = "rejected"
            return None
        guard = getattr(self, "action_guard", None)
        if callable(guard):
            blocked = guard("python", {"code": program[:400]})
            if isinstance(blocked, dict) and blocked.get("end") == "refused":
                note = str(blocked.get("reason") or "blocked by Behavior Tree")
                trace.emit("program_refused", reason="behavior_tree_stop", detail=note)
                self._came_to(note)
                self.reason = "rejected"
                return None
        if not self._approved(program):
            return None
        kernel = self._ensure_kernel()
        self._load_due_skills()
        with self._condition:
            waiting = self._pause or self._closing
        if waiting:
            # Paused (or closed) while the model was answering: the program waits. It
            # runs after a plain resume; a message from the user replaces it.
            trace.emit("program_held")
            self._checkpoint()
        with self._condition:
            # (After a pause a message of the user replaces the program.)
            replaced = waiting and self._message_waits()
            if replaced or not self._current_output(loop):
                trace.emit("program_dropped", reason="user_message" if replaced else "inputs_changed")
                self._came_to("The user paused before this program ran, so nothing ran." if waiting
                              else "Something reached you before this program ran, so nothing ran.")
                self.reason = "user"
                return None
            summary["cells"] += 1
            number, span = summary["cells"], uuid.uuid4().hex[:12]
            started = {"number": number, "code": program, "action": parsed.body if loop.direct else None,
                       "span": span, "unit": None}
            trace.emit("span_start", id=span, lane="program", name=f"program {number}", parent=None)

        def announce(cell):
            with self._condition:
                if self._still_since is not None:
                    self._still_total, self._still_since = self._still(), None
                self._programs[cell] = started
                self._waits = (0, 0.0)

        try:
            result = kernel.start(program, self._grace, timeout=self._cell_timeout(), name=f"program {number}",
                                  announce=announce)
        except KernelDied as error:
            trace.emit("span_end", id=span, error=f"KernelDied: {error}"[:300])
            trace.emit("kernel_died", message=str(error))
            if self._interrupt:
                self.kernel = None
                raise Interrupted()
            if time_expired(self.seconds_left()):
                return "wall_time"
            if self._closing or ("code -15" in str(error) and getattr(self.env, "closed", False)):
                raise
            self._consecutive_kernel_crashes = getattr(self, "_consecutive_kernel_crashes", 0) + 1
            self._recover_dead_kernel(kernel)
            if self._consecutive_kernel_crashes >= MAX_CONSECUTIVE_KERNEL_CRASHES:
                raise
            trace.emit(
                "kernel_recovered",
                crashes=self._consecutive_kernel_crashes,
                error=str(error)[:300],
            )
            self._came_to(self._kernel_recovery_feedback(error))
            self.reason = "error"
            return None
        self._consecutive_kernel_crashes = 0
        if result["status"] != "running":
            self._unit_arrived(result)
            return None
        with self._condition:
            if started in self._programs.values():
                # (Else it ended meanwhile: its result is what the model is told.)
                msg = (decisions.RUNNING.format(number=number, unit=result["unit"])
                       if self._realtime_control
                       else decisions.RUNNING_INTERACTIVE.format(unit=result["unit"]))
                self._came_to(msg)
                self.reason = "program_running"
        return None

    def _unit_arrived(self, result: dict, *, post_notice: bool = True) -> None:
        """A unit of the model ended: its result came as the reply to its program, or as the
        kernel's unit_end message (any thread). It is recorded now and is a notice for the
        model: told with its next call, or at once (a call in flight is set aside) when the
        end is an event (an error, an unhandled event, the episode's end, finish()). The
        end of a unit that was cancelled wakes nobody."""
        trace, summary = self.trace, self.summary
        result = {key: value for key, value in result.items() if key not in ("op", "time")}
        number = result.get("cell")
        with self._condition:
            program = self._programs.pop(number, None) if number is not None else None
            if not self._programs and self._still_since is None:
                self._still_since = time.time()
            recorded = {key: value for key, value in result.items()
                        if key not in ("attachments", "report", "looks", "shows", "files", "pages")}
            if program is not None:
                if result.get("report"):
                    recorded["report"] = {"text": result["report"].get("text", ""),
                                          "images": sorted(result["report"].get("images") or {})}
                if result.get("looks"):
                    recorded["looks"] = result["looks"]
                trace.emit("cell", number=program["number"], code=program["code"], action=program["action"],
                           result=recorded, attachments=len(result.get("attachments", [])))
                trace.emit("span_end", id=program["span"], status=result["status"])
                summary["kernel_seconds"] += float(result.get("seconds") or 0.0)
                result["program"] = program
            elif number is None:
                trace.emit("unit_end", **recorded, attachments=len(result.get("attachments", [])))
                if result.get("quiet"):
                    # The tree of reflexes started it and answers its end itself
                    # (runtime/reactive/tree.py): recorded, and nothing for the model.
                    _cell_usage(summary, result)
                    return
            else:
                # A program the host ran itself (wrap-up, a library load): nothing for the model.
                return
            _cell_usage(summary, result)
            if result.get("strategy"):
                summary["strategy"] = result["strategy"]
                if self._post_from is None and result["strategy"].get("policy_ran"):
                    self._post_from = summary["model_calls"]
            status = result["status"]
            if status == "episode_ended":
                self._run_end = "episode_ended"
            elif status == "finished" and self._run_end is None:
                self._run_end = ("finished", str(result.get("finish") or ""))
            if result.get("state"):
                self._state_now = result["state"]
            if post_notice:
                urgent = status not in ("ok", "cancelled") and not result.get("handled")
                self._put("unit", NOW if urgent else NEXT, result, wakes=status != "cancelled",
                          reason="a unit ended with an event")
        self.charge_up()

    def _notice_parts(self, notice) -> list:
        """A message, an event or a note of the queue as the model reads it."""
        if notice.kind == "message":
            return _inbox_parts([notice.data])
        if notice.kind == "event":
            record = notice.data
            event = record.get("event") or {}
            more = {key: value for key, value in record.items() if key not in ("id", "event", "time")}
            if event.get("detail") not in (None, {}, ""):
                more["detail"] = event["detail"]
            # The how-manieth of its kind in this run it is, and how long ago the earlier ones were.
            times = self._event_times.setdefault(self._event_key(record), [])
            now = time.time()
            count = len(times) + int(record.get("times") or 1)
            again = ""
            if times:
                earlier = ", ".join(f"{now - at:.0f} s" for at in times[-decisions.EARLIER_TOLD:])
                again = decisions.EVENT_AGAIN.format(count=decisions.ordinal(count), earlier=earlier)
            times.extend([now] * int(record.get("times") or 1))
            head = decisions.EVENT.format(kind=event.get("kind"), source=event.get("source")) + again
            detail = event.get("detail")
            if event.get("kind") in ("REFLEX_ACTED", "REFLEX_FAILED") and isinstance(detail, dict) and detail.get("reflex"):
                # A node of the tree: said in words, with what the node and the units it took the
                # environment from say of themselves.
                return [{"type": "input_text", "text": head + ":\n" + reflex_text(event["kind"], detail)},
                        *report_parts(detail["reflex"], detail),
                        *[part for row in detail.get("interrupted") or () for part in report_parts(row["name"], row)]]
            if event.get("kind") == "PREEMPTED" and isinstance(detail, dict) and detail.get("unit"):
                return [{"type": "input_text", "text": head + ":\n" + taken_text(detail)},
                        *report_parts(str(detail.get("name") or detail["unit"]), detail)]
            return [{"type": "input_text", "text": head + (": " + json.dumps(more) if more else "")}]
        return [{"type": "input_text", "text": str(notice.data)}]

    def _deliver(self, loop) -> None:
        """Tell the model what there is to tell, with its next call: the one place that
        does. First what its last output came to (_came_to), then the notices of the queue
        down to the priority that is due (runtime/decision/notices.py), each as its kind
        reads (a program's feedback with what it showed and looked at, another unit's end,
        a message, an event, a note), then how things stand now (_ambient). Nothing when
        there is neither."""
        with self._condition:
            upto, self._upto = self._upto, NEXT
            notices = self._notices.take(upto)
            outcome, self._outcome = self._outcome, []
        if not notices and not outcome:
            return
        trace, cameras = self.trace, self.cameras
        order = ("unit_end", "program_end", "escalation", "error")
        content, looks, outlines, reason, taken, state, programs = list(outcome), [], {}, None, None, None, 0
        turn_ctx_blocks: list[str] = []
        for notice in notices:
            if notice.kind == "turn_context":
                if isinstance(notice.data, str) and notice.data.strip():
                    turn_ctx_blocks.append(notice.data.strip())
                continue
            if notice.kind != "unit":
                content += self._notice_parts(notice)
                continue
            result = notice.data
            program, status = result.get("program"), result["status"]
            if program is not None:
                programs += 1
                if self.interactive:
                    self._stuck(program["code"], result)
                    taken = taken or _taken_over(result)
                why = {"escalated": "escalation", "error": "error"}.get(status, "program_end")
                text = cell_feedback(result, program["number"])
                with self._condition:
                    others = any(_models(unit) for unit in self._units.values())
                if why == "program_end" and not others:
                    text += decisions.PROGRAM_ENDED
                state = result.get("state") or state
            else:
                why = "escalation" if status in ("error", "escalated") and not result.get("handled") else "unit_end"
                text = unit_feedback(result)
            reason = why if reason is None else max(reason, why, key=order.index)
            content.append({"type": "input_text", "text": text, "result": True})
            # The pages it asked for (guide(name)), whole: read from this message on.
            for page in result.get("pages") or ():
                content.append({"type": "input_text", "text": decisions.GUIDE_PAGE.format(
                    name=page["name"], page=_guide_page(page["file"]))})
                with self._condition:
                    self._guides_read.setdefault(page["name"], page["file"])
            # What the unit says of itself with pictures and files (its until(report=)).
            content.extend(report_parts((f"Program {program['number']}" if program else str(result.get("name") or "It")), result))
            for item in result.get("attachments", [])[:6]:
                content.append({"type": "input_text", "text": f"show(): {item['caption']}"})
                content.append({"type": "input_image", "image_url": item["image_url"], "detail": "auto"})
            # A skill's report (the tracked scene) may outline objects in the same views.
            outlined = (result.get("report") or {}).get("images") or {}
            outlines.update(outlined)
            seen = [{**item, "image_url": outlined[item["camera"]]}
                    if item["camera"] in outlined and not item.get("region") else item
                    for item in result.get("looks") or ()]
            if seen and not self._standing:
                trace.emit("views", action="looked", program=(program or {}).get("number"), unit=result.get("unit"),
                           views=[{key: item[key] for key in ("camera", "region", "pin") if key in item}
                                  for item in seen])
            looks += seen
        if reason is not None:
            self.reason = reason
        with self._condition:
            for notice in notices:
                if notice.kind in ("message", "event"):
                    self._unanswered.add(notice.kind)
                if notice.kind == "event":
                    self._told_events.append(notice.data.get("id"))
                    self._told_sources.add(self._event_key(notice.data))
                    if notice.priority == NOW:
                        self._told_urgent = True
        if not taken and reason in ("error", "escalation"):
            self._reflect_learning()
        if taken is not None:
            # The user brought a window of theirs to the front: the computer is theirs
            # until they hand it back, as after Take over.
            trace.emit("user_took_over", window=taken.get("front"))
            self.pause()
            self._checkpoint()
        if self._standing:
            if programs:
                with self._span("env", "observe"):
                    view = self.env.call("observe", episode_id=self.episode, cameras=cameras)
                content.extend(image_parts({**view["images"], **outlines}, cameras))
                state = view["state"]
                with self._condition:
                    self._state_now = state
        else:
            # Only what the units looked at (look, a standing watch of the model's own).
            with self._condition:
                self._view_pins |= {item["pin"] for item in looks if item.get("pin")}
            content.extend(view_parts(looks) if self._images else self._described(looks))
        with self._condition:
            # How things stand is told once, last: where the message this call ends with
            # already says it (a call that was set aside), that part gives way to this one,
            # which tells again what that one told as changed.
            last = self.messages[-1] if self.messages else None
            last_content = last.get("content") if isinstance(last, dict) else None
            if last is not None and last.get("role") == "user" and isinstance(last_content, list) and any(
                    isinstance(part, dict) and part.get("ambient") for part in last_content):
                last["content"] = [part for part in last_content if not (isinstance(part, dict) and part.get("ambient"))]
                self._reflex_told, self._learning_told = getattr(self, "_ambient_before", ({}, None))
            self._ambient_before = dict(getattr(self, "_reflex_told", {})), self._learning_told
        content.append(self._ambient(loop))
        with self._condition:
            if turn_ctx_blocks:
                self._tell_system("\n\n".join(turn_ctx_blocks))
            self._say(content)
            if (state or {}).get("ended"):
                self._run_end = "episode_ended"

    def _ambient(self, loop) -> dict:
        """How things stand now, told last with every call that tells the model anything,
        whatever it is told: the state, the units that run, what changed in the tree of
        reflexes, what was learned. What the run has left (its steps, its calls, its time)
        is told only where the run asks for it (runtime.tell_budget): the limits are the
        host's to keep, and a countdown with every call weighs on every judgement."""
        config, embodiment = self.config, self.config.embodiment
        with self._condition:
            calls_left = (config.max_model_calls - self._iterations) if (config.max_model_calls and config.max_model_calls > 0) else None
            running = [unit_text(identifier, unit) for identifier, unit in self._units.items()]
            mine = [identifier for identifier, unit in self._units.items() if _models(unit)]
            tree = self._tree_told()
            state = self._state_now
        lines = []
        if state:
            lines.append(f"{EMBODIMENT_TEXT[embodiment]['state_label']}: "
                         + state_text(state, embodiment, self._steps_shown()))
            if self._budget_told and self._steps_shown() and state.get("step") is not None:
                lines.append(steps_text(state, self.profile.get("control_hz")))
        if running and self._realtime_control:
            lines.append("Units running: " + latest(running))
        if mine:
            if self._realtime_control:
                # While a program of the model runs: send the next one behind it; once one waits
                # behind it, nothing more behind that (one waits, not a chain).
                with self._condition:
                    waiting = [(identifier, self._units[identifier].get("waits_for")) for identifier in mine
                               if identifier in self._units and self._units[identifier].get("waits_for")]
                acting = [identifier for identifier in mine if identifier not in dict(waiting)]
                if waiting:
                    lines.append(decisions.WHILE_WAITING.format(units=", ".join(mine), waiting=waiting[0][0],
                                                                on=waiting[0][1]))
                else:
                    lines.append(decisions.WHILE_RUNNING.format(units=", ".join(mine), unit=(acting or mine)[0]))
            else:
                lines.append(decisions.WHILE_RUNNING_INTERACTIVE.format(units=", ".join(mine)))
        pace = decisions.reply_pace(self._reply_pace, state, self._waits) if self._realtime_control else None
        if pace:
            lines.append(pace)
        if tree:
            lines.append(tree)
        # What was learned so far, where this run learns: whole when it changed, else its first line.
        head, _, body = self._learning_report().strip().partition("\n")
        if head:
            lines.append(head + ("\n" + body if body != self._learning_told else " as you were last told"))
        self._learning_told = body
        with self._condition:
            steps, calls = list(self._plan_steps), self.summary["model_calls"] - self._plan_call
            stale = bool(steps) and calls >= decisions.PLAN_STALE_CALLS and not all(step.get("done") for step in steps)
            if stale:
                self._plan_call = self.summary["model_calls"]
        if stale:
            on = next(index for index, step in enumerate(steps) if not step.get("done"))
            lines.append(decisions.PLAN_STALE.format(calls=calls, steps="\n".join(
                f"  [{'x' if step.get('done') else ' '}] {index + 1}. {step.get('step')}"
                + (" (the one you are on)" if index == on else "") for index, step in enumerate(steps))))
        if self._budget_told:
            if self._post_from is not None and loop.post_calls:
                post_left = loop.post_calls - (self.summary["model_calls"] - self._post_from)
                calls_left = post_left if calls_left is None else min(calls_left, post_left)
                if calls_left > 0:
                    lines.append("After these calls the learned policy runs on by itself to the end of the episode.")
            if calls_left is not None:
                lines.append(f"Model calls left: {calls_left}")
        return {"type": "input_text", "text": "\n".join(lines), "ambient": True}

    def _still(self) -> float:
        """The seconds, so far, in which no program of the model ran (the caller holds the
        condition, or reads a figure that may be a moment old)."""
        since = self._still_since
        return self._still_total + (time.time() - since if since is not None else 0.0)

    def _think(self):
        """Queue the model's next call with its immutable input, on the trigger of what it
        was told and has not answered (a message, then an event), else of what happened
        last (self.reason)."""
        trigger = ("user" if "message" in self._unanswered else "escalation" if "event" in self._unanswered
                   else self.reason)
        if trigger not in decisions.REASONS:
            raise ValueError(f"No model trigger for {trigger!r}")
        config, summary, messages = self.config, self.summary, self.messages
        if self._standing:
            prune_images(messages, int(config.runtime.get("keep_images", 2)))
        else:
            prune_views(messages, self._view_keep, self._view_pins)
        idle = time.time() - self._replied_at if self._replied_at else 0.0
        after = float(config.runtime.get("clear_results_after_minutes") or 0) * 60
        if after and idle >= after:
            # The provider's cache of the conversation is cold: this call reads all of it anew.
            cleared = clear_results(messages, decisions.KEPT_RESULTS, decisions.CLEARED)
            if cleared:
                self._replaces, self._logged = self._replaces + self._logged, 0
                self.trace.emit("results_cleared", results=cleared, idle_seconds=round(idle))
        request = messages if self._images else text_only(messages)
        request = strip_prior_turn_reasoning(request, self._turn_msg_start)
        native_tools, self._native_host_map = self._current_native_tools()
        call = summary["model_calls"]
        with self._condition:
            if self._still_since is None and not self._programs:
                self._still_since = time.time()
            self._still_at_call = self._still()
        from copy import deepcopy
        history = deepcopy(messages)
        system = self._resolved_system_prompt()
        thought = Thought("main", trigger, self.chat, system, request,
                          timeout=cap_timeout(None, self.seconds_left()), owner=self._who().get("who"),
                          revision=self._revision, call=call, invoke=self._complete,
                          tools=native_tools, **self._spending())
        self.trace.emit("model_request", call=call, thought=thought.id, **decisions._model_of(thought.chat), reason=trigger,
                        total_messages=len(messages), sent_messages=len(request),
                        new_messages=history[self._logged:], context=context_summary(request, system),
                        library_version=getattr(self, "_library_version", None), revision=thought.revision,
                        events=list(self._told_events), **self._replaced())
        self._logged = len(messages)
        self._record()
        summary["model_calls"] += 1
        summary["decisions"][trigger] = summary["decisions"].get(trigger, 0) + 1
        self._iterations += 1
        self._save()
        self._request = thought
        self._thoughts.submit(thought)
        return thought

    def _spending(self) -> dict:
        """The spending account this conversation's model calls are charged to (spending.py):
        its own (`account`, set by whoever started it) or, for a sub-agent, its parent's;
        {account, source} for a Thought, {} without one."""
        root = self
        while getattr(root, "account", None) is None and root.parent is not None:
            root = root.parent
        account = getattr(root, "account", None)
        if account is None:
            return {}
        whose = getattr(root, "turn_whose", "owner") or "owner"
        custom = getattr(root, "spending_source", None)
        if isinstance(custom, dict):
            source = {**custom, "whose": whose}
        else:
            source = {"kind": "task", "id": Path(root.directory).name, "whose": whose,
                      **({"title": root.instruction[:60]} if getattr(root, "instruction", None) else {})}
        return {"account": account, "source": source}

    def _spending_refused(self) -> bool:
        """Whether the account allows no model call now: said once in the trace, and the turn
        ends; the units that run go on (the model is not called until the day turns, or the
        budget is raised for today)."""
        account = self._spending().get("account")
        whose = getattr(self, "turn_whose", "owner") or "owner"
        if account is None:
            return False
        try:
            why = account.refusal(self.chat, whose=whose)
        except TypeError:
            why = account.refusal(self.chat)
        if why is not None:
            self.trace.emit("spending_limit", reason=why, whose=whose)
        return why is not None

    def _within_budget(self):
        """Whether the model may be called again: calls and cost left (0 calls = unlimited)."""
        calls_ok = not self.config.max_model_calls or self.config.max_model_calls <= 0 or self._iterations < self.config.max_model_calls
        return (calls_ok
                and (self.config.max_cost_usd is None
                     or self.summary["cost_usd"] + self.agents_usage["cost_usd"] < self.config.max_cost_usd))

    def _extend_request(self, parts):
        last = self.messages[-1]
        content = last.get("content")
        if isinstance(content, str):
            content = [{"type": "input_text", "text": content}]
        elif not isinstance(content, list):
            content = []
        last["content"] = [*content, *parts]
        if self._logged == len(self.messages):
            self._logged -= 1
            self._replaces = 1

    def _came_back(self, thought):
        from harness.runtime.decision.model import add_usage

        summary = self.summary
        key = decisions.COUNTS.get(thought.role)
        if key is not None:
            summary[key] = summary.get(key, 0) + 1
        summary["agent_seconds"] += thought.seconds
        if thought.reply is not None:
            usage = thought.reply.usage
            add_usage(summary, usage)
            if key == "vision_calls":
                summary["vision_cost_usd"] += float(usage.get("cost_usd") or 0.0)
        self.charge_up()
        if key is None and thought.outcome is not None:
            self._record_settlement(thought)

    def _replaced(self) -> dict:
        """What the next request record says of the history messages it replaces."""
        replaces, self._replaces = self._replaces, 0
        return {"replaces": replaces} if replaces else {}

    def _settle(self, thought, outcome, why=""):
        """What became of a call of the model: used, or set aside (discarded: something
        reached the model first; unused: the run ended first)."""
        if thought.outcome is not None:
            return
        thought.outcome = outcome, why
        if outcome != "used":
            if thought.exited:
                thought.cancel(why)
                self.trace.emit("thought_cancelled", thought=thought.id, role=thought.role,
                                trigger=thought.trigger, reason=why)
            else:
                self._thoughts.cancel_where(lambda item: item is thought, why)
        if thought.exited:
            self._record_settlement(thought)

    def _record_settlement(self, thought):
        outcome, why = thought.outcome
        reply = thought.reply
        if outcome != "used":
            self.trace.emit("model_preempted", thought=thought.id, call=thought.call + 1, reason=why,
                            back=reply is not None, **({"text": reply.text, "usage": reply.usage} if reply else {}))

    def _record_reply(self, reply, call, **detail):
        self.trace.emit("model_reply", call=call, text=reply.text, usage=reply.usage, response_id=reply.response_id,
                        seconds=reply.seconds, **detail, **({"reasoning": reply.reasoning} if reply.reasoning else {}))

    def _complete(self, thought):
        """The main transport."""
        chat = thought.chat
        options = {"on_text": self._streamed(thought.call + 1, stop=lambda: thought.cancelled)} if getattr(
            chat, "streams_text", False) else {}
        options.update(complete_options(chat, thought.cancellation, thought.tools))
        name = decisions._model_of(chat).get("model") or str(self.config.main.get("model", "model"))
        with self._span("model", name, call=thought.call + 1,
                        thought=thought.id, role="main", reason=thought.trigger) as end:
            thought.cancellation.check()
            msgs_for_call = thought.messages
            active_prefill = None
            with self._condition:
                pf = getattr(self, "_pending_prefill", None)
                if pf:
                    self._pending_prefill = None
                    if getattr(chat, "supports_prefill", False) or getattr(getattr(chat, "_inner", None), "supports_prefill", False):
                        active_prefill = pf
                        msgs_for_call = [*list(thought.messages), {"role": "assistant", "content": active_prefill}]
            reply = chat.complete(thought.system, msgs_for_call, **options)
            if active_prefill and getattr(reply, "text", None) and not str(reply.text).startswith(active_prefill):
                reply.text = active_prefill + str(reply.text)
            end.update(output_tokens=reply.usage.get("output_tokens"))
            return reply

    def _streamed(self, call, every=decisions.STREAMED_SECONDS, stop=None):
        """What gets the pieces of a streamed reply of call `call`: model_text records of
        what came, at most one per kind every `every` seconds (the timeline shows the text
        so far); it cuts the reply off once `stop()` holds, at a piece or a keep-alive
        (an empty piece)."""
        pending, sent = {}, {}

        def on_text(kind, text):
            if stop is not None and stop():
                raise Preempted()
            if not text:
                return
            if callable(self.on_live):
                try:
                    self.on_live(kind, text)
                except Exception:
                    pass
            pending[kind] = pending.get(kind, "") + text
            now = time.monotonic()
            if kind not in sent or now - sent[kind] >= every:
                sent[kind] = now
                self.trace.emit("model_text", call=call, kind=kind, text=pending.pop(kind))
        return on_text

    def _approved(self, program: str) -> bool:
        """Under the confirmation policy always: wait for the user's verdict on the
        program; a rejection goes to the model as the user's answer and nothing runs."""
        if self.confirmation != "always":
            return True
        with self._condition:
            self._decision = None
            identifier = self._program_approval_id = uuid.uuid4().hex
            self.trace.emit("confirmation_request", id=identifier, code=program)
        try:
            self._wait(WAITING_FOR_CONFIRMATION, lambda: self._decision is not None or self._message_waits(),
                       reason="program", request={"id": identifier, "code": program})
        finally:
            with self._condition:
                self._program_approval_id = None
        with self._condition:
            if self._decision is None:
                return False
            accepted, reason = self._decision
            self._decision = None
        self.trace.emit("confirmation", id=identifier, accepted=accepted, reason=reason)
        if accepted:
            return True
        self._came_to("The user rejected this program, so nothing ran." + (f" Their reason: {reason}" if reason else ""))
        self.reason = "rejected"
        return False

    def _reflected(self, system, messages):
        reply = self._ask_role("reflection", self.chat, system, messages)
        with self._condition:
            decisions = self.summary["decisions"]
            decisions["reflect"] = decisions.get("reflect", 0) + 1
        return reply

    def _reflect_learning(self):
        from harness.runtime.learning.learner import executable

        learning = self._learning()
        cells = self.summary["cells"]
        if (not learning or not learning["reflect"] or self.parent is not None
                or cells <= self._reflected_cells or time_expired(self.seconds_left())):
            return
        with self._condition:
            if self._pause or self._closing or self._message_waits() or self._busy():
                return
            revision = self._revision
        since = self._reflected_cells
        self._reflected_cells = cells
        try:
            learner = self._learner()
            names = (self.config.embodiment, self.profile.get("execution") or self.workspace_kind, *self._skills)
            names = tuple(name for name in names if name)
            found, _ = learner.reflect(SimpleNamespace(complete=self._reflected, thinks=True),
                                       self.directory, names, since=since,
                                       holdings=self._active_library)
            if found is not None:
                with self._admission_lock, self._condition:
                    if revision != self._revision or self._pause or self._closing:
                        return
                    value = learner.admit(found, "proposed", pending=executable(found.key),
                                          why="reflection on observed program results")
                    self._library_admitted(learner, value, found.text, found.kind, found.source, "reflection")
                    if value["admitted"] and found.kind == "note":
                        from copy import copy

                        self.config = copy(self.config)
                        self.config.system_prompt += f"\nObservation from this run: {found.text.strip()}\n"
        except ThoughtCancelled:
            pass
        except Exception as error:
            self.trace.emit("cleanup_error", message=f"reflection: {type(error).__name__}: {error}")

    def _shutdown_ends_the_episode(self, outcome) -> bool:
        """The eval client stops the policy server with SIGTERM after scoring. The kernel
        then exits -15 and the bridge is already closed: the episode ended, it did not fail."""
        summary = self.summary
        return (summary.get("status") == "error" and bool(outcome.get("closed"))
                and str(summary.get("error", "")).startswith("KernelDied:")
                and "code -15" in summary["error"])

    def _close_episode(self, token) -> None:
        """The conversation ends: end its sub-agents, close the kernel, read the evaluator's
        outcome with the token (a worker evaluates once: at the end), and give the result
        of the turn that ran (none ran when it ends between turns)."""
        trace, summary, directory, env = self.trace, self.summary, self.directory, self.env
        with self._condition:
            self._cancel_managed_worker_approvals("the episode ended")
        if self.agents is not None:
            try:
                self.agents.end_all(self)
            except Exception as error:
                trace.emit("cleanup_error", message=f"sub-agents: {type(error).__name__}: {error}")
        if self.kernel is not None:
            try:
                self.kernel.close()
            except Exception as error:
                trace.emit("cleanup_error", message=f"kernel: {type(error).__name__}: {error}")
        if self.environments is not None:
            self.environments.close()
        if self._inbound is not None:
            try:
                self._inbound.close()
            except Exception as error:
                trace.emit("cleanup_error", message=f"listener: {type(error).__name__}: {error}")
        if hasattr(self, "_mcp_access"):
            try:
                self._mcp_access.close()
            except Exception as error:
                trace.emit("cleanup_error", message=f"MCP: {type(error).__name__}: {error}")
        if self._managed_dispatcher is not None:
            try:
                self._managed_dispatcher.close()
            except Exception as error:
                trace.emit("cleanup_error", message=f"managed scheduler: {type(error).__name__}: {error}")
        if token is not None:
            try:
                with self._span("env", "outcome"):
                    outcome = env.call("outcome", token=token)
                videos = outcome.pop("videos", None)
                video_error = outcome.pop("video_error", None)
                trace.emit("outcome", outcome=outcome)
                if video_error:
                    trace.emit("cleanup_error", message=f"video: {video_error}")
                if videos:
                    try:
                        trace.emit("episode_video", files=write_episode_videos(directory, videos))
                    except Exception as error:
                        trace.emit("cleanup_error", message=f"video: {type(error).__name__}: {error}")
                summary.update(success=outcome["success"], reward=outcome["reward"],
                               process_score=outcome["process_score"], steps=outcome["steps"])
                # The eval client's SIGTERM after scoring ends the episode; no agent error.
                if self._shutdown_ends_the_episode(outcome):
                    summary["status"] = "episode_ended"
                    summary.pop("error", None)
                    summary.pop("error_traceback", None)
                if outcome.get("unscorable") and summary["status"] != "interrupted":
                    # The environment dropped this episode (e.g. it marked it unstable
                    # mid-way): neither a success nor a failure of the policy.
                    summary["status"] = "error"
                    summary["error"] = f"Unscorable: {outcome['unscorable']}"
                    trace.emit("error", message=summary["error"])
            except Exception as error:
                trace.emit("cleanup_error", message=f"outcome: {type(error).__name__}: {error}")
        if isinstance(self.env, SpaceEnvironment):
            # The conversation leaves the space; a translation layer it started ends with it.
            try:
                self.env.close()
            except Exception as error:
                trace.emit("cleanup_error", message=f"space: {type(error).__name__}: {error}")
        learning = self._learning()
        table = self.config.runtime.get("library") or {}
        if (self._turn_began is not None and not self._turn_told) or not self._turns:
            # The turn that ran (or a conversation that had none) ends with the conversation.
            ending = summary["status"]
            self._turn_result(next((reason for reason, status in decisions.TURN_ENDS.items() if status == ending),
                                   ending))
        else:
            # Ended between turns: the last turn gave its result; the summary is closed.
            self._write_summary()
        uses = table.get("uses", {"learn": "on", "off": "off"}.get(table.get("experience"), "learn"))
        self._thoughts.close()
        with self._condition:
            if not self._condition.wait_for(lambda: self._thoughts.active is None, timeout=2):
                summary["model_transport_pending"] = self._thoughts.active.id
        if self.kernel is not None and table and (
                uses == "on" or uses == "learn" and learning is not None):
            # What this episode's closed loops of library skills did, as their uses in the
            # library's index (runtime/learning/usage.py fold_uses).
            try:
                learner = self._learner()
                trace.emit("library", action="used", uses=fold_uses(learner, directory))
                for entry in learner.demoted:
                    # Admitted by its own test, it kept failing in use (learner.record_uses).
                    trace.emit("library", action="demoted", **entry)
                learner.demoted.clear()
            except Exception as error:
                trace.emit("cleanup_error", message=f"library uses: {type(error).__name__}: {error}")
        if "model_transport_pending" in summary:
            write_json(directory / "summary.json", summary)
        self._set_status(ERROR if summary["status"] == "error" else FINISHED, reason=summary["status"])


# Added to a kind's verifier instructions when the model looks on demand.
VERIFIER_EVIDENCE = (" Besides any pictures, the message gives the state and what the environment reports as text "
                     "(a window's elements, a page's text): judge on all of it, and answer NO when together it "
                     "does not show enough to confirm the claim.")
# What the vision role is asked of a view, for a main model that reads no images.
SEARCHER = "Search the web for what the user names and list what you found, one line for each page."
VIEWER = ("You describe a view for an agent that cannot see it. Say what is shown: the windows or objects, the "
          "text and numbers exactly as written, the controls and where each is (pixel coordinates from the top "
          "left). Facts only, no advice.")


_TRACEBACK_MAX_CHARS = 8000


def _format_bounded_traceback(limit: int = _TRACEBACK_MAX_CHARS) -> str:
    """Return the active exception traceback bounded to `limit` characters, preserving the
    innermost frames and final exception line when truncated."""
    tb = traceback.format_exc().strip()
    if not tb or tb == "NoneType: None":
        return ""
    if len(tb) <= limit:
        return tb
    head = "... (traceback truncated) ...\n"
    return head + tb[-(limit - len(head)):]


def _object(reference: str):
    """The object a "module:attribute" reference names."""
    import importlib

    module, _, attribute = reference.partition(":")
    return getattr(importlib.import_module(module), attribute)


def _sending(kind) -> list:
    """The command lines a worker kind's space declares as sending ([sending] commands)."""
    try:
        from harness.space.declarations import declared

        return list((declared(kind).get("sending") or {}).get("commands") or ())
    except Exception:
        return []
