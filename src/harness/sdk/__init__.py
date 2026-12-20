"""harness.sdk: the one module a package imports.

A package's skills, benches, workers and services import the harness only from here
(tools/check.py refuses any other `harness` import), so the harness can change inside
without breaking them; a change here that breaks a package raises the harness's major
version. Its names, by what they are for:

    Skills         ClosedLoop, Result, Stop, wait_until,
                   span, spans, control, events, Escalation, Event, ExecutionTrace,
                   ProgramFinished, record_kind, ReactiveFault, call_reactive,
                   json_list (the JSON list in a model's reply),
                   Learner, candidate, entry_key, Library, Revision, stage_entries, SECTIONS, WorkingMemory,
                   MemoryKind, memory_entries, learning_libraries (the shared libraries under $HARNESS_HOME),
                   keep_probe, BUILTIN_ACTIONS, STOP, HOLD, Refused
    Sessions       EpisodeCore, create_session, session_class (an embodiment kind's kernel
                   session builds on the episode core), PhysicalInput, REMEMBER,
                   Admission (the host side of a managed kernel: its proposals admitted as units)
    Workers        WORKER_METHODS, create_server, BenchWorker (what a benchmark's worker
                   shares), Action, Observation, Transition, EpisodeCursor, OutcomeToken,
                   pid_alive, responsible_process_path, file_lock, hidden_window_kwargs, start_detached,
                   ProcessTree,
                   data_url, image_data_url, decode_data_url, encode_png, fit_into,
                   finite_bounds, validate_vector, validate_position,
                   ShieldResult, PASS, REJECTED, finite, in_screen, bounded, reject,
                   Lanes, free_port, free_ports, OwnPort, git_revision, now, stamp
    Services       service_environment
    Benches        BenchSpec, bench_spec (a bench's bench.toml); Bench, load_bench
                   (its hooks: the eval package's, imported only there); load_deploy,
                   load_embodiment, TaskConfig, scripted_models, apply_sets, load_layered,
                   DEFAULT_AGENT, resolve_agent, repo_modules, bench_environment, environments,
                   package_sources (registry names, git, archive URLs, folders: parse, fetch),
                   read_toml, parse_set, service_names
    Services       ensure, McpClient, McpError, McpSession, McpSessionGone, MCP_PROTOCOL_VERSION (an MCP
                   session over another transport), load_services, SERVICES_ROOT, ServiceSpec
    Paths          ROOT, CHECKOUT_ROOT, home, active_packages, import_roots, python_path, third_party, find,
                   atomic_write, atomic_read_bytes, atomic_read_text (atomic file I/O),
                   user_env, hydrate_user_env, refresh_user_path (login-shell/registry PATH SSOT)
    Packages       load_package_manifest, library_places, scrub_library_value, library_package_name,
                   send_library
    Spaces         served_spaces (what the enabled packages serve as spaces, with their declarations),
                   SpaceEnvironment (a space reached as an environment: connect, local, for_worker),
                   outcome_message (an outcome as the space gave it)
    Connectors     connectors (mcp_servers, mcp_add, mcp_update, mcp_remove, mcp_enable, mcp_tools,
                   mcp_test, mcp_from_json, mcp_name; agents,
                   agent_add, agent_remove, agent_test, registry_refresh: what harness mcp and
                   harness agents do), onboarding (found, tryout, choose: the model's sources)
    Session host   Host, HttpServer, sessions (LIVE, ENDED, live, word, ended_status), serve_files;
                   read_host_address, reachable_host, call_host;
                   hosts, chat_commands (installed package host extensions);
                   TaskHost, TaskServer (the server a package's API handlers are given, and its tests')
    Settings       data, Settings, check_setting (a value of section.key as kept, or ValueError),
                   access (per-identity capability access policy SSOT),
                   settings_schema ({section: {key: Setting}}, with each setting's scope),
                   describe_setting (a setting as a frontend draws it: title, description, choices),
                   SETTINGS_FILE (the user's configuration file),
                   read, change (a config.toml as a mapping),
                   Credentials (the API keys: the environment or [keys]),
                   toml_dumps (the one TOML writer)
    Version        version (the harness's), channel (the product name and its command tags),
                   bundled, cached, newer, latest (the pip install's release check)
    Spending       spending (Account: a spending account; cost, line, report), SpendingLimit
    Identities     Agent (the agent package's: an identity, harness agent in Python; the
                   package is installed on first use)
    Agents         Trace (an agent's trace: what another harness's agent run as a sub-agent
                   writes, runtime/task/delegation.py), read_records (an episode's trace as written)
    HTTP           open_url, post_json (a request to a worker, a service or a site);
                   RequestCancellation (cuts a model call off: ChatModel.complete's cancellation),
                   Preempted (what the cut-off call raises)
    Failures       Problem (a failure with its reason and its fix, as the API and every frontend say it),
                   problems (said: a failure as a command prints it; lines: as a frontend shows it)
    Files          digest, fetch_verified (a download kept only with the expected hash),
                   artifacts (chat artifact names, MIME types, and titles)
    Media          ffmpeg, probe, FRAMES (probe()'s start_from for a start read from the frames)
    Runs           run_name, episodes (summary, usage, ending), resolve_run
    Text           format (cost, duration, clock, timestamp), transcript, approval (the sensitive kinds,
                   request(), and the words of an approval: WORDS, say)
    Evaluation     ResolvedAgent, overridden_agent, task_config, bench_names, declares_channels,
                   TaskRun, saved_conversation (what a run kept to be continued), serve_worker,
                   DEFAULT_COMPACT_AT_SHARE, DEFAULT_COMPACT_AT_TOKENS,
                   UsageError (a command's usage error: exit status 2),
                   cli_output and cli_table (a command's JSON and text table, as the core's print them)
                   and the terminal chat's timeline (tui_timeline)

Everything here is imported when it is first used, so importing the sdk costs nothing
and needs nothing beyond the standard library.
"""

import importlib


# name -> "module:attribute" (or "module" for a module).
_NAMES = {
    "Evidence": "harness.core.artifacts:Evidence",
    "artifacts": "harness.core.artifacts",
    "WorkspaceProvider": "harness.host.workspaces:WorkspaceProvider",
    "WorkerPool": "harness.host.workers:WorkerPool",
    "Worker": "harness.host.workers:Worker",
    "WorkerCancelled": "harness.host.workers:Cancelled",
    # Skills: bounded executions, events, spans, learning, reactions.
    "ClosedLoop": "harness.runtime.execution.entries:ClosedLoop",
    "Result": "harness.runtime.execution.entries:Result",
    "Stop": "harness.runtime.execution.entries:Stop",
    "wait_until": "harness.core.wait:wait_until",
    "span": "harness.core.spans:span",
    "spans": "harness.core.spans",
    "control": "harness.runtime.execution.control",
    "events": "harness.runtime.events",
    "Escalation": "harness.runtime.events:Escalation",
    "Event": "harness.runtime.events:Event",
    "ExecutionTrace": "harness.runtime.events:ExecutionTrace",
    "EpisodeEnded": "harness.runtime.events:EpisodeEnded",
    "Tick": "harness.runtime.tick:Tick",
    "Admission": "harness.runtime.execution.managed:Admission",
    "WorkerPipe": "harness.core.worker_pipe:WorkerPipe",
    "WorkerRejected": "harness.core.worker_pipe:WorkerRejected",
    "linux_sandbox": "harness.core.linux_sandbox",
    "ProgramFinished": "harness.runtime.events:ProgramFinished",
    "record_kind": "harness.runtime.events:record_kind",
    "ReactiveFault": "harness.runtime.reactive.rules:ReactiveFault",
    "call_reactive": "harness.runtime.reactive.rules:call_reactive",
    "Reflexes": "harness.runtime.reactive.tree:Reflexes",
    "Learner": "harness.runtime.learning.learner:Learner",
    "candidate": "harness.runtime.learning.learner:candidate",
    "entry_key": "harness.runtime.learning.learner:entry_key",
    "Library": "harness.runtime.learning.library:Library",
    "Revision": "harness.runtime.learning.library:Revision",
    "stage_entries": "harness.runtime.learning.library:stage_entries",
    "learning_libraries": "harness.runtime.learning.learner:libraries",
    "WorkingMemory": "harness.runtime.task.context:WorkingMemory",
    "memory_entries": "harness.runtime.learning.views:library_entries",
    "MemoryKind": "harness.runtime.task.context:Kind",
    "SECTIONS": "harness.runtime.learning.library:SECTIONS",
    "BUILTIN_ACTIONS": "harness.runtime.reactive.rules:BUILTIN_ACTIONS",
    "STOP": "harness.runtime.reactive.rules:STOP",
    "HOLD": "harness.runtime.reactive.rules:HOLD",
    "Refused": "harness.runtime.tick:Refused",
    "keep_probe": "harness.runtime.learning.active:keep",
    # Sessions: what an embodiment kind's kernel session builds on.
    "EpisodeCore": "harness.runtime.execution.session:EpisodeCore",
    "create_session": "harness.runtime.execution.session:create_session",
    "session_class": "harness.runtime.execution.session:session_class",
    "PhysicalInput": "harness.runtime.safety.input:PhysicalInput",
    "input_sent": "harness.runtime.safety.input:input_sent",
    "REMEMBER": "harness.runtime.safety.input:REMEMBER",
    # Workers: the protocol, what crosses it, the shields.
    "WORKER_METHODS": "harness.core.worker:WORKER_METHODS",
    "create_server": "harness.core.worker:create_server",
    "Action": "harness.core.contracts:Action",
    "Observation": "harness.core.contracts:Observation",
    "RemoteEnvironment": "harness.core.remote:RemoteEnvironment",
    "Place": "harness.runtime.task.delegation:Place",
    "Transition": "harness.core.contracts:Transition",
    "EpisodeCursor": "harness.core.codec:EpisodeCursor",
    "OutcomeToken": "harness.core.codec:OutcomeToken",
    "pid_alive": "harness.core.procs:pid_alive",
    "responsible_process_path": "harness.core.procs:responsible_process_path",
    "file_lock": "harness.core.procs:file_lock",
    "SHARED_LOCK_DIR": "harness.core.procs:SHARED_LOCK_DIR",
    "hidden_window_kwargs": "harness.core.procs:hidden_window_kwargs",
    "start_detached": "harness.core.procs:start_detached",
    "ProcessTree": "harness.core.procs:ProcessTree",
    "service_environment": "harness.core.procs:service_environment",
    "NONINTERACTIVE_SUBPROCESS_ENV": "harness.core.procs:NONINTERACTIVE_SUBPROCESS_ENV",
    "noninteractive_environment": "harness.core.procs:noninteractive_environment",
    "data_url": "harness.core.codec:data_url",
    "image_data_url": "harness.core.codec:image_data_url",
    "decode_data_url": "harness.core.codec:decode_data_url",
    "encode_png": "harness.core.codec:encode_png",
    "fit_into": "harness.core.codec:fit_into",
    "finite_bounds": "harness.core.codec:finite_bounds",
    "validate_vector": "harness.core.codec:validate_vector",
    "ShieldResult": "harness.runtime.safety.shield:ShieldResult",
    "finite": "harness.runtime.safety.shield:finite",
    "in_screen": "harness.runtime.safety.shield:in_screen",
    "bounded": "harness.runtime.safety.shield:bounded",
    "reject": "harness.runtime.safety.shield:reject",
    "PASS": "harness.runtime.safety.shield:PASS",
    "REJECTED": "harness.runtime.safety.shield:REJECTED",
    "Lanes": "harness.core.lanes:Lanes",
    # Benches: the hooks, embodiments, configurations, environments.
    # A bench's hooks are the eval package's: a bench's bench.py subclasses Bench, and only
    # the eval package imports it (benches run over tasks and seeds there).
    "BenchWorker": "harness.core.worker:BenchWorker",
    "free_port": "harness.core.ports:free_port",
    "OwnPort": "harness.core.ports:OwnPort",
    "git_revision": "harness.core.trace:git_revision",
    "now": "harness.core.trace:now",
    "stamp": "harness.core.trace:stamp",
    "free_ports": "harness.core.ports:free_ports",
    "Bench": "harness_eval.bench:Bench",
    "load_bench": "harness_eval.bench:load_bench",
    "BenchSpec": "harness.bench:BenchSpec",
    "bench_spec": "harness.bench:bench_spec",
    "load_deploy": "harness.services.placement:load_deploy",
    "load_embodiment": "harness.embodiments:load_embodiment",
    "TaskConfig": "harness.config.agent:TaskConfig",
    "scripted_models": "harness.runtime.decision.model:scripted_models",
    "apply_sets": "harness.config:apply_sets",
    "load_layered": "harness.config:load_layered",
    "DEFAULT_AGENT": "harness.config.agent:DEFAULT_AGENT",
    "resolve_agent": "harness.config.agent:resolve_agent",
    "repo_modules": "harness.runtime.execution.kernel:repo_modules",
    "read_toml": "harness.config:read_toml",
    "toml_dumps": "harness.config:dumps",
    "parse_set": "harness.config:parse_set",
    "service_names": "harness.config.agent:_service_names",
    "bench_environment": "harness.packages.provision:bench_environment",
    "environments": "harness.packages.environments",
    "package_sources": "harness.packages.sources",
    "load_package_manifest": "harness.packages.manifest:load",
    "library_places": "harness.packages.libraries:_places",
    "scrub_library_value": "harness.packages.libraries:_scrub",
    "library_package_name": "harness.packages.libraries:package_name",
    "send_library": "harness.packages.libraries:send",
    # Services.
    "ensure": "harness.services.broker:ensure",
    "ensure_package": "harness.packages:ensure",
    "StdioServer": "harness.services.mcp_stdio:StdioServer",
    "McpClient": "harness.services.mcp:McpClient",
    "McpError": "harness.services.mcp:McpError",
    "McpSession": "harness.services.mcp:McpSession",
    "McpSessionGone": "harness.services.mcp:SessionGone",
    "McpToolAccess": "harness.services.mcp:ToolAccess",
    "MCP_PROTOCOL_VERSION": "harness.services.mcp:PROTOCOL_VERSION",
    "load_services": "harness.services.registry:load_services",
    "SERVICES_ROOT": "harness.services.registry:SERVICES_ROOT",
    "ServiceSpec": "harness.services.registry:ServiceSpec",
    "bench_environment_status": "harness.packages.provision:bench_environment_status",
    "install_bench_environment": "harness.packages.provision:install_bench_environment",
    "providers": "harness.providers",
    "model_list": "harness.model_list",
    "onboarding": "harness.onboarding",
    # What the user connects: MCP servers and external agents (list, add, remove, test).
    "connectors": "harness.host.connectors",
    # The environments of this computer as tools of an agent that works on its own.
    "environment_tools": "harness.host.environment_tools",
    "RemoteConversation": "harness.host.client:RemoteConversation",
    # Paths.
    "ROOT": "harness.paths:ROOT",
    "CHECKOUT_ROOT": "harness.paths:CHECKOUT_ROOT",
    "home": "harness.paths:home",
    "import_roots": "harness.paths:import_roots",
    "active_packages": "harness.paths:packages",
    "python_path": "harness.paths:python_path",
    "third_party": "harness.paths:third_party",
    "find": "harness.paths:find",
    # Settings: the user's configuration.
    "data": "harness.paths:data",
    "Settings": "harness.settings:Settings",
    "access": "harness.access",
    "read": "harness.settings:read",
    "change": "harness.settings:change",
    "check_setting": "harness.settings:check",
    "settings_schema": "harness.settings:SCHEMA",
    "describe_setting": "harness.settings:describe",
    "Credentials": "harness.settings:Credentials",
    "SETTINGS_FILE": "harness.settings:FILE",
    "ffmpeg": "harness.core.media:ffmpeg",
    # Spending: what model calls cost and the accounts they are charged to.
    "spending": "harness.spending",
    "SpendingLimit": "harness.spending:SpendingLimit",
    "digest": "harness.packages.fetch:digest",
    "fetch_verified": "harness.packages.fetch:fetch_verified",
    "open_url": "harness.core.http:open_url",
    "post_json": "harness.core.http:post_json",
    "RequestCancellation": "harness.core.http:RequestCancellation",
    "Preempted": "harness.core.http:Preempted",
    # Failures: a reason and what to do about it, said the same in every frontend.
    "Problem": "harness.problems:Problem",
    "problems": "harness.problems",
    "probe": "harness.core.media:probe",
    "FRAMES": "harness.core.media:FRAMES",
    # The session host: its client and its HTTP server.
    "Host": "harness.host:Host",
    "read_host_address": "harness.host:read_address",
    "reachable_host": "harness.host:_reachable",
    "call_host": "harness.host.client:_call",
    "index_file": "harness.host:index_file",
    "HttpServer": "harness.host.http:Server",
    "TaskHost": "harness.host.tasks:TaskHost",
    "TaskServer": "harness.host.tasks:TaskServer",
    "sessions": "harness.host.sessions",
    # The spaces the enabled packages serve ({name: (package, declaration)}: spaces/<name>.toml).
    "served_spaces": "harness.space.serve:provided",
    "SpaceEnvironment": "harness.space.environment:SpaceEnvironment",
    "outcome_message": "harness.space.environment:outcome_message",
    # Evaluation (the eval package): experiments, suites, their command line and pages.
    "ResolvedAgent": "harness.config.agent:ResolvedAgent",
    "overridden_agent": "harness.config.agent:overridden_agent",
    "task_config": "harness.config.agent:task_config",
    "sha256": "harness.core:sha256",
    "bench_names": "harness.bench:bench_names",
    "declares_channels": "harness.bench:declares_channels",
    "locate": "harness.paths:locate",
    "roots": "harness.paths:roots",
    "packages": "harness.paths:packages",
    "PACKAGE": "harness.paths:PACKAGE",
    "KERNEL_PYTHON_ENV": "harness.runtime.execution.kernel:KERNEL_PYTHON_ENV",
    "resolve_skills": "harness.config.agent:resolve_for",
    "LAYER_DEFAULTS": "harness.runtime.execution.skills:LAYER_DEFAULTS",
    "active": "harness.runtime.learning.active",
    "learning_settings": "harness.runtime.learning.learner:settings",
    "TaskRun": "harness.runtime.task.run:TaskRun",
    "NoEnvironment": "harness.runtime.execution.noenv:NoEnvironment",
    "saved_conversation": "harness.runtime.task.run:saved",
    "think": "harness.runtime.decision.thoughts:think",
    "DEFAULT_COMPACT_AT_SHARE": "harness.runtime.decision.loop:DEFAULT_COMPACT_AT_SHARE",
    "DEFAULT_COMPACT_AT_TOKENS": "harness.runtime.decision.loop:DEFAULT_COMPACT_AT_TOKENS",
    "ChatModel": "harness.runtime.decision.model:ChatModel",
    "chat_model": "harness.runtime.decision.model:chat_model",
    "USAGE": "harness.runtime.decision.model:USAGE",
    "add_usage": "harness.runtime.decision.model:add_usage",
    "BUILT_IN": "harness.runtime.decision.model:BUILT_IN",
    "effort_levels": "harness.runtime.decision.model:effort_levels",
    "is_context_overflow": "harness.runtime.decision.model:is_context_overflow",
    "parse_context_overflow_limit": "harness.runtime.decision.model:parse_context_overflow_limit",
    "json_list": "harness.runtime.decision.protocol:json_list",
    "stream_reply_text": "harness.runtime.decision.protocol:stream_reply_text",
    "looks_like_action": "harness.runtime.decision.protocol:looks_like_action",
    "parse_silent_done": "harness.runtime.decision.protocol:parse_silent_done",
    "may_be_silent_done_prefix": "harness.runtime.decision.protocol:may_be_silent_done_prefix",
    "chunk_messages_by_tokens": "harness.runtime.decision.messages:chunk_messages_by_tokens",
    "tokens": "harness.runtime.decision.messages:tokens",
    "strip_clock_header": "harness.runtime.decision.messages:strip_clock_header",
    "load_skills": "harness.runtime.execution.skills:load_skills",
    "write_json": "harness.core.trace:write_json",
    "atomic_write": "harness.core:atomic_write",
    "atomic_read_bytes": "harness.core:atomic_read_bytes",
    "atomic_read_text": "harness.core:atomic_read_text",
    "user_env": "harness.core.user_env",
    "hydrate_user_env": "harness.core.user_env:hydrate_user_env",
    "refresh_user_path": "harness.core.user_env:refresh_user_path",
    "ssh": "harness.core.ssh",
    "serve_worker": "harness.core.worker:main",
    "first": "harness.extensions:first",
    "hosts": "harness.extensions:hosts",
    "chat_commands": "harness.extensions:chat_commands",
    "episodes": "harness.core.episodes",
    "resolve_run": "harness.host:resolve_run",
    "UsageError": "harness.cli:UsageError",
    "cli_output": "harness.cli:output",
    "cli_table": "harness.cli:table",
    # The terminal chat's timeline (the app package's harness timeline).
    "tui_timeline": "harness.tui:timeline",
    "serve_files": "harness.host.http:serve_files",
    "version": "harness:__version__",
    # Update: the newest release on PyPI and whether this copy is the desktop app's own runtime.
    "bundled": "harness.update:bundled",
    "cached": "harness.update:cached",
    "newer": "harness.update:newer",
    "latest": "harness.update:latest",
    "channel": "harness.channel",
    "format": "harness.core.format",
    "transcript": "harness.transcript",
    "approval": "harness.runtime.safety.approval",
    "authority": "harness.runtime.safety.authority",
    "run_name": "harness.core.episodes:new_name",
    # Agents: the trace a sub-agent of another harness writes; any trace, read.
    "Trace": "harness.core.trace:Trace",
    "read_records": "harness.core.episodes:read_records",
    "resolve_acp_model_choice": "harness.model_list:resolve_acp_model_choice",
}

__all__ = sorted((*_NAMES, "validate_position", "Ghost", "Agent"))


def validate_position(arguments, bounds):
    """Compatibility for callers that supply a position mapping."""
    if set(arguments) != {"position"}:
        raise ValueError("Expected a single position field")
    from ..core.codec import validate_vector

    return validate_vector(arguments["position"], bounds)


# Names an installed package gives (its host module's), installed on first use:
# {name: (what the package provides, which)}. The core imports no package itself.
_PROVIDED = {"Ghost": ("commands", "ghost"), "Agent": ("commands", "agent")}


def __getattr__(name):
    if name in _PROVIDED:
        from harness.extensions import require

        return require(name, *_PROVIDED[name])
    if name not in _NAMES:
        raise AttributeError(f"harness.sdk has no {name!r}; its names are listed in its docstring")
    module, _, attribute = _NAMES[name].partition(":")
    value = importlib.import_module(module)
    if attribute:
        value = getattr(value, attribute)
    globals()[name] = value
    return value


def __dir__():
    return __all__
