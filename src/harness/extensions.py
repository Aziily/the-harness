"""What packages add to the session host and its frontends. A package names a module of its
own in package.toml ([provides] host = "module"); the core calls what that module defines
by name and imports no package itself. A host module may define:

    Workspaces(directory, settings)   a WorkspaceProvider (harness.sdk). All installed
                                      providers participate: kinds, selection, binding,
                                      configuration, provisioning and release belong to
                                      the package. Duplicate kind names are rejected;
                                      the core never falls back to a built-in backend.
    note(values) -> str               a line about this computer over the terminal chat's /settings
    run_arguments(command)            the package's own flags of `harness run`, added to its parser
    run_sets(args) -> list            what those flags stand for: experiment overrides "key=value"
    waiting(owner) -> str | None      what an agent of a session waits for (the input lock)
    recording(directory) -> dict      a run's screen recording ({"path", "start", "stop",
                                      "area"}), or None
    areas(text) -> tuple              a screen area "x,y,width,height" as numbers
    Chromes(directory, limit)         the headless Chromes a suite's background browsers share
    overlay                           the timeline overlay (the app package's: a window on top of
                                      the screen; launch, for_session, for_runs, close, Options)
    focus() -> bool                   bring the package's window to the front (the app's, taptab's);
                                      False when it is not open (focus() tries each in turn)
    session_adapter(name, directory, *, cwd, isolation, model, effort)
                                      a host-managed external conversation, or None for a name
                                      this package does not provide. Its trace lives in directory.
    conversation_runner(config, directory, *, cwd, restore, authority, mode)
                                      the conversation of an agent that runs its own turns, for a
                                      role whose `backend` is acp (runtime/decision/model.py)
    blank_complete(config, *, system_prompt, prompt, timeout) -> str
                                      zero-context, zero-tool single-turn completion on an ACP
                                      agent for isolated blank-model maintenance (backend parity)
    agents() -> list                  the external agents it knows ({id, name, kind, installed, ...})
    agent_ready(name, log)            have the ACP agent "acp:<id>" installed (onboarding.py); a
                                      ValueError says what is missing
    pages                             the package's pages: {"/taptab": "taptab.html"}, files of its
                                      ui/static/ served at those paths (host/http.py); its other
                                      files are at /static/<package>/<file>
    api                               the package's API: {"inbox": handler}, served at
                                      /api/<package>/inbox with the session key; handler(server,
                                      data) -> JSON, or (body, content type, headers) as it is
                                      (data: a GET's query, a POST's JSON body; a ValueError or
                                      KeyError answers 400 with its text)
    mcp_servers(app) -> dict          MCP servers for the conversations of the session host's
                                      assistant (the app's connectors), {name: client config};
                                      close_app(app) when the assistant closes
    export_video(directory, ...)      a run as a video, used by a frontend command
    profiles                          {name: path}: conversation profiles a frontend starts the
                                      assistant's conversations with (POST /api/app/conversations
                                      {profile}); each file names skills only its conversations
                                      have and prompt text (host/assistant.py PROFILE_KEYS)
    identity(name, ask) -> dict       the agent identity the terminal chat runs as ({id, name,
                                      runtime, account, release}): `name` from --identity, `ask(ids)`
                                      picks one when several are left to choose (None: an error);
                                      the runtime keys go with each conversation it starts; release()
                                      when the chat closes (the agent package's)
    Agent                             harness.sdk.Agent: an identity in Python (the agent package's)
    elsewhere() -> list               agents of other products on this computer ([{kind, folder}])
    bring_over(kind) -> dict          a new identity from one of them (the first run offers it)
    background(server)               a service with start(), close(), and keep_alive().
                                     Optionally registered(run, conversation) is called
                                     after session registration, before execution.
    ui_plugin / ui_plugins           relative ES module path(s) under ui/static/ loaded by
                                     the desktop app (e.g. "plugin.mjs"), served at
                                     /static/<package>/<file>
    chat_commands                    interactive /slash commands contributed to the terminal
                                     chat and agent slash catalog (iterable or callable)
    tui_start(chat)                  hook called before the terminal chat banner on real TTYs

Standard library only.
"""

import importlib
from pathlib import Path
import sys

_CACHE = {}
_PROBLEMS = {}


def hosts() -> list:
    """(package, host module) of the packages this process uses that give one, in their
    order (paths.packages)."""
    from .paths import packages

    found = packages()
    roots = tuple(package.path for package in found)
    if roots not in _CACHE:
        _CACHE.clear()
        _PROBLEMS.clear()
        loaded = []
        for package in found:
            if "host" not in package.provides:
                continue
            unfit = _unfit(package)
            if unfit:  # made for another harness: not imported at all
                report(package, unfit)
                continue
            # A host started by a client knows its packages from HARNESS_PACKAGE_ROOTS
            # (paths.packages) but not their folders on the import path: only a checkout's
            # packages are put there at import (paths.py) and activate() runs in the client.
            if str(package.path) not in sys.path:
                sys.path.append(str(package.path))
            try:
                loaded.append((package, importlib.import_module(package.provides["host"][0])))
            except Exception as error:  # a package made for another harness: it alone is left out
                report(package, f"its host module did not import ({type(error).__name__}: {error})")
        _CACHE[roots] = loaded
    return _CACHE[roots]


def _unfit(package) -> str:
    """Why this harness does not load the package (its `harness` range, its platforms), or ""."""
    from . import __version__
    from .packages.registry import harness_fits

    try:
        if package.harness and not harness_fits({"harness": package.harness}, __version__):
            return f"it works with harness {package.harness}, this is {__version__}"
        if not package.runs_here():
            return f"it runs on {', '.join(package.platforms)}, not here"
    except (ValueError, AttributeError):
        return ""
    return ""


def report(package, why: str) -> None:
    """Note that `package` is left out of this process and why (host_problems)."""
    _PROBLEMS[package.name] = f"{package.name} {package.version} was skipped: {why}: the-harness install --update"


def clear_problem(package_name: str) -> None:
    """Clear a previously recorded host problem once the package recovers."""
    _PROBLEMS.pop(package_name, None)


def host_problems() -> dict:
    """{package: why its host module was left out} of the last hosts()."""
    return dict(_PROBLEMS)


def modules() -> list:
    """The host modules of the packages this process uses, in their order (paths.packages)."""
    return [module for _, module in hosts()]


def first(name: str):
    """What the first host module that defines `name` has under it, or None."""
    for module in modules():
        value = getattr(module, name, None)
        if value is not None:
            return value
    return None


def run_arguments(command) -> None:
    """Let each package add its own flags to `harness run` (a host module's
    run_arguments(command), given the command's argument parser)."""
    for module in modules():
        add = getattr(module, "run_arguments", None)
        if add is not None:
            add(command)


def run_sets(args) -> list:
    """What the packages' own flags stand for, as experiment overrides ["key=value", ...]
    (a host module's run_sets(args)); a ValueError says why a flag does not fit."""
    found = []
    for module in modules():
        sets = getattr(module, "run_sets", None)
        if sets is not None:
            found += list(sets(args) or ())
    return found


def require(name: str, what: str, provider: str):
    """What `name` is in a host module, installing the package that provides `provider` among
    its `what` first (as packages.auto_install says) when none has it: the app package's
    overlay for the frontends that open one."""
    value = first(name)
    if value is None:
        from .packages import Packages, activate

        packages = Packages()
        packages.ensure(what, provider, log=lambda message: None)
        activate(packages)  # its folder on the import path, its host module found
        value = first(name)
    if value is None:
        raise ValueError(f"no package gives {name} (the-harness install {provider})")
    return value


def focus() -> bool:
    """Bring a frontend's window to the front when a conversation needs the user: each host
    module's focus() in turn, until one finds its window open (the app's, then another
    package's page). Whether one did."""
    for module in modules():
        function = getattr(module, "focus", None)
        if function is not None and function():
            return True
    return False


def overlay():
    """The timeline overlay (the app package's harness_app/overlay.py), provided by an installed frontend."""
    window = first("overlay")
    if window is None:
        raise ValueError("No installed frontend provides an overlay")
    return window


def ui_plugins() -> list[dict]:
    """Client-side ES module UI plugins declared by enabled packages (`ui_plugin` / `ui_plugins`)."""
    found: list[dict] = []
    seen: set[str] = set()
    for package, module in hosts():
        raw = getattr(module, "ui_plugins", None)
        if raw is None:
            raw = getattr(module, "ui_plugin", None)
        if not raw:
            continue
        if isinstance(raw, str):
            entries = (raw,)
        elif isinstance(raw, (list, tuple, set)):
            entries = tuple(raw)
        else:
            continue
        static_root = (Path(package.path) / "ui" / "static").resolve()
        if not static_root.is_dir():
            continue
        for item in entries:
            rel = str(item or "").strip().replace("\\", "/")
            if not rel or rel.startswith("/") or ":" in rel.split("/")[0]:
                continue
            target = (static_root / rel).resolve()
            if static_root not in target.parents or not target.is_file() or target.suffix not in (".js", ".mjs"):
                continue
            url = f"/static/{package.name}/{target.relative_to(static_root).as_posix()}"
            if url in seen:
                continue
            seen.add(url)
            found.append({"package": package.name, "entry": url})
    return found


_COMMAND_SURFACES = ("app", "tui")
_PUBLIC_COMMAND_KEYS = (
    "package", "name", "aliases", "surfaces", "words", "note", "group", "icon",
    "title_en", "title_zh", "description_en", "description_zh",
    "arg_hint_en", "arg_hint_zh", "needs_arg", "keywords",
)


def chat_commands(*, surface: str | None = None) -> list[dict]:
    """Interactive /slash commands contributed by enabled packages (`chat_commands`)."""
    from .terminal import ALIASES, COMMANDS

    if surface is not None and surface not in _COMMAND_SURFACES:
        raise ValueError(f"unknown command surface {surface!r}; expected one of {_COMMAND_SURFACES}")
    reserved = set(COMMANDS) | set(ALIASES)
    found: list[dict] = []
    seen: set[str] = set()
    for package, module in hosts():
        raw = getattr(module, "chat_commands", None)
        if raw is None:
            continue
        try:
            items = raw() if callable(raw) else raw
        except Exception:
            continue
        for row in items or ():
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip().lstrip("/").lower()
            if not name or name in reserved or name in seen:
                continue
            tui_fn = row.get("tui") if callable(row.get("tui")) else None
            raw_surfaces = row.get("surfaces")
            if raw_surfaces is not None:
                if not isinstance(raw_surfaces, (list, tuple)):
                    continue
                surfaces = tuple(
                    dict.fromkeys(
                        s for s in (str(x or "").strip().lower() for x in raw_surfaces) if s in _COMMAND_SURFACES
                    )
                )
                if not surfaces:
                    continue
            else:
                surfaces = ("app", "tui") if tui_fn is not None else ("app",)
            aliases = tuple(
                dict.fromkeys(
                    a for a in (str(x or "").strip().lstrip("/").lower() for x in (row.get("aliases") or ()))
                    if a and a != name and a not in reserved and a not in seen
                )
            )
            seen.add(name)
            seen.update(aliases)
            if surface is not None:
                if surface not in surfaces:
                    continue
                if surface == "tui" and tui_fn is None:
                    continue
            found.append({
                "package": package.name,
                "name": name,
                "aliases": aliases,
                "surfaces": surfaces,
                "words": str(row.get("words") or ""),
                "note": str(row.get("note") or row.get("description_en") or ""),
                "group": str(row.get("group") or "action"),
                "icon": str(row.get("icon") or "command"),
                "title_en": str(row.get("title_en") or name),
                "title_zh": str(row.get("title_zh") or row.get("title_en") or name),
                "description_en": str(row.get("description_en") or row.get("note") or ""),
                "description_zh": str(row.get("description_zh") or row.get("description_en") or row.get("note") or ""),
                "arg_hint_en": str(row.get("arg_hint_en") or row.get("words") or ""),
                "arg_hint_zh": str(row.get("arg_hint_zh") or row.get("arg_hint_en") or row.get("words") or ""),
                "needs_arg": bool(row.get("needs_arg", False)),
                "keywords": str(row.get("keywords") or name),
                "tui": tui_fn,
                "completions": row.get("completions") if callable(row.get("completions")) else None,
            })
    return found


def public_chat_commands(*, surface: str | None = "app") -> list[dict]:
    """JSON-serializable package /slash command metadata (SSOT for frontends without Python callables)."""
    out: list[dict] = []
    for row in chat_commands(surface=surface):
        clean = {key: row[key] for key in _PUBLIC_COMMAND_KEYS if key in row}
        clean["aliases"] = list(clean.get("aliases") or ())
        clean["surfaces"] = list(clean.get("surfaces") or ())
        out.append(clean)
    return out


def tui_start(chat) -> None:
    """Invoke each package host module's optional `tui_start(chat)` hook before the TUI banner."""
    for module in modules():
        hook = getattr(module, "tui_start", None)
        if not callable(hook):
            continue
        try:
            hook(chat)
        except Exception:
            continue
