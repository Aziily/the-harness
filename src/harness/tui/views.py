"""The full-screen views of the terminal chat, each opened over it and closed back to it:
a picker (sessions, conversations, models), the settings (settings.SCHEMA, whatever the
packages add), the packages (packages/describe.py, as the-harness install / remove / list),
the libraries of what the agent learned (runtime/learning/learner.py) and the timeline
(core/lanes.py: the GUI's lanes, as bars under an axis).

Every list moves with one set of keys, the keymap's Select context (keymap.py: Up, Down,
Ctrl+P, Ctrl+N, PgUp, PgDn, Home, End, Enter, Esc, as Claude Code's lists), typing filters a
picker, ? shows the keys of the view, and a view with nothing in it says so."""

import asyncio
import threading
import time

from prompt_toolkit.application import Application, in_terminal
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.processors import AfterInput, PasswordProcessor
from prompt_toolkit.styles import Style
from rich.console import Console
from rich.text import Text

from ..core import format as formats
from ..core import lanes as timeline_lanes
from . import keymap as keymaps, keys as keyboard, timeline_rows

STYLE = Style.from_dict({"title": "bold", "selected": "reverse", "dim": "#888888", "error": "#ff5f5f",
                         "lane.model": "#d787ff", "lane.verifier": "#5fd7d7", "lane.program": "#5f87ff",
                         "lane.agent": "#5fd7d7", "lane.env": "#d7d75f", "lane.other": "#5fd787"})
# Characters of a lane's name on the timeline.
LABEL = 24


def use(keymap) -> None:
    """The keymap the views take their keys from (the chat's, with the user's own keys)."""
    global _keymap
    _keymap = keymap


_keymap = None


def _map():
    return _keymap or keymaps.Keymap(keymaps.defaults())


def _bound(context: str, handlers: dict, close=None) -> KeyBindings:
    """The keys of a view: the keymap's of `context` (the same keys in every list: Select),
    Escape taken at once, Ctrl+C closing as Escape does, and a carrier typing nothing."""
    bound = KeyBindings()
    for carrier in keyboard.carriers().values():
        bound.add(carrier)(lambda event: None)
    _map().bind(bound, context, handlers, eager={("escape",)})
    if close is not None:
        bound.add("c-c")(close)
    return bound


def _keys_of(context: str, actions) -> str:
    """The lines ? shows in a view: each action's keys and what it does."""
    found = _map()
    return "\n".join(f"  {' / '.join(found.of(action)) or '(unbound)':<22} {keymaps.ACTIONS[action][1]}"
                     for action in actions if keymaps.ACTIONS[action][0] == context)


SELECT = ("select:previous", "select:next", "select:pageUp", "select:pageDown", "select:first", "select:last",
          "select:accept", "select:cancel")


async def choose(title: str, rows: list[str], *, hint: str = "", current: int = 0, typed: bool = False,
                 text: str = "", settle: float = 0.0, empty: str = "Nothing here yet.", about=None,
                 keywords: list[str] | None = None):
    """A full-screen list to pick from, under `text` (lines about it), filtered as the user
    types: the index picked (in `rows`), None when closed; with `typed`, Enter on a text that
    matches nothing returns it. `settle`: seconds after it opens in which Enter is not
    taken: a view that opens because the user pressed Enter (a message was sent) must not
    be answered by that same key press. `empty`: what it says when there are no rows.
    `about`: what is said of each row under the list while it is the one chosen (else the
    whole row). `keywords`: extra text per row to match without displaying it.
    Its keys are the keymap's Select keys, as in every list; ? on an empty filter shows them."""
    query = Buffer(multiline=False)
    state = {"at": max(0, min(current, len(rows) - 1)), "help": False}
    opened = time.monotonic()
    searchable = rows if keywords is None else [f"{row} {extra}" for row, extra in zip(rows, keywords, strict=True)]

    def shown():
        words = query.text.lower().split()
        return [index for index, row in enumerate(searchable) if all(word in row.lower() for word in words)]

    def listing():
        found = shown()
        state["at"] = min(state["at"], max(len(found) - 1, 0))
        out = []
        for place, index in enumerate(found):
            out += [("class:selected" if place == state["at"] else "", f"{'❯' if place == state['at'] else ' '} {rows[index]}"),
                    ("", "\n")]
        if out:
            return out
        if not rows:
            return [("class:dim", f"  {empty}")]
        return [("class:dim", "  Nothing matches" + (": Enter takes what you typed" if typed else ""))]

    def move(step):
        state["at"] = max(0, min(state["at"] + step, max(len(shown()) - 1, 0)))

    def accept(event):
        if time.monotonic() - opened < settle:
            return
        found = shown()
        event.app.exit(result=found[state["at"]] if found else (query.text.strip() or None) if typed else None)

    def close(event):
        event.app.exit(result=None)

    page = lambda event: max(1, event.app.output.get_size().rows - 8)  # noqa: E731
    bound = _bound("Select", {
        "select:previous": lambda event: move(-1), "select:next": lambda event: move(1),
        "select:pageUp": lambda event: move(-page(event)), "select:pageDown": lambda event: move(page(event)),
        "select:first": lambda event: move(-len(rows)), "select:last": lambda event: move(len(rows)),
        "select:accept": accept, "select:cancel": close}, close)

    @bound.add("?", filter=Condition(lambda: not query.text))
    def _(event):
        state["help"] = not state["help"]

    @bound.add("f2")
    async def _(event):
        found = shown()
        if found:
            state["at"] = min(state["at"], len(found) - 1)
            async with in_terminal(render_cli_done=False):
                await read("Selected row", rows[found[state["at"]]])

    def selected():
        found = shown()
        state["at"] = min(state["at"], max(0, len(found) - 1))
        return (about or rows)[found[state["at"]]] if found else ""

    lines = [Window(FormattedTextControl([("class:title", title)]), height=1),
             Window(BufferControl(query), height=1, get_line_prefix=lambda *_: [("class:dim", "filter: ")]),
             Window(height=1, char="─", style="class:dim"),
             Window(FormattedTextControl(listing, focusable=False, get_cursor_position=lambda: Point(0, state["at"])),
                    wrap_lines=False),
             Window(FormattedTextControl(selected), height=3, wrap_lines=True),
             ConditionalContainer(Window(FormattedTextControl(lambda: [("class:dim", _keys_of("Select", SELECT)
                                                                        + "\n  F2                     the whole row")]),
                                         dont_extend_height=True), Condition(lambda: state["help"])),
             Window(FormattedTextControl([("class:dim", (hint or "↑↓ move · Enter pick · type to filter · Esc close")
                                           + " · ? keys")]), height=1)]
    if text:
        lines.insert(1, Window(FormattedTextControl(text), wrap_lines=True, dont_extend_height=True))
    app = Application(Layout(HSplit(lines), focused_element=lines[2 if text else 1]), key_bindings=bound, style=STYLE,
                      full_screen=True)
    return await app.run_async()


async def browse(title: str, rows: list[str], *, top: str = "", hint: str = "", current: int = 0,
                 keys: str = "", headers=(), back: bool = False, empty: str = "Nothing here yet."):
    """A full-screen list that is browsed rather than filtered, as a file manager is: `top`
    (a line under the title: where it is, a path), the rows in order (`headers`: indices of rows
    that name a group and are not picked), `hint` at the foot, `empty` when there are no
    rows. Returns (key, index): "enter" on a row, one of `keys` pressed on a row (index None
    when there are no rows), "left" with `back` (← or Backspace: up a level); None when closed.
    It moves with the keymap's Select keys, as every list; ? shows them."""
    headers = set(headers)
    picks = [index for index in range(len(rows)) if index not in headers]
    state = {"at": picks.index(current) if current in picks else 0, "help": False}

    def listing():
        out = []
        chosen = picks[state["at"]] if picks else None
        for index, row in enumerate(rows):
            if index in headers:
                out += [("class:dim", f"  {row}"), ("", "\n")]
            else:
                out += [("class:selected" if index == chosen else "", f"{'❯' if index == chosen else ' '} {row}"),
                        ("", "\n")]
        return out or [("class:dim", f"  {empty}")]

    def move(step):
        state["at"] = max(0, min(state["at"] + step, len(picks) - 1))

    def chosen():
        return picks[state["at"]] if picks else None

    def accept(event):
        if picks:
            event.app.exit(result=("enter", chosen()))

    def close(event):
        event.app.exit(result=None)

    page = lambda event: max(1, event.app.output.get_size().rows - 6)  # noqa: E731
    bound = _bound("Select", {
        "select:previous": lambda event: move(-1), "select:next": lambda event: move(1),
        "select:pageUp": lambda event: move(-page(event)), "select:pageDown": lambda event: move(page(event)),
        "select:first": lambda event: move(-len(rows)), "select:last": lambda event: move(len(rows)),
        "select:accept": accept, "select:cancel": close}, close)
    for key in keys:
        bound.add(key)(lambda event, key=key: event.app.exit(result=(key, chosen())))
    if back:
        @bound.add("left")
        @bound.add("backspace")
        def _(event):
            event.app.exit(result=("left", None))

    @bound.add("?")
    def _(event):
        state["help"] = not state["help"]

    def cursor():
        found = chosen()
        return Point(0, found if found is not None else 0)

    parts = [Window(FormattedTextControl([("class:title", title)]), height=1)]
    if top:
        parts.append(Window(FormattedTextControl(top), height=1))
    parts += [Window(height=1, char="─", style="class:dim"),
              Window(FormattedTextControl(listing, focusable=True, get_cursor_position=cursor), wrap_lines=False),
              ConditionalContainer(Window(FormattedTextControl(lambda: [("class:dim", _keys_of("Select", SELECT))]),
                                          dont_extend_height=True), Condition(lambda: state["help"])),
              Window(FormattedTextControl([("class:dim", (hint or "↑ ↓ move · Enter open · Esc back") + " · ? keys")]),
                     height=1)]
    app = Application(Layout(HSplit(parts), focused_element=parts[-3]), key_bindings=bound, style=STYLE,
                      full_screen=True)
    return await app.run_async()


async def failed(title: str, error) -> None:
    """A failure inside a view, as every frontend says one: the reason, then what to do and
    where the log is (problems.lines)."""
    from ..problems import Problem, lines as problem_lines

    await read(title, "\n".join(problem_lines(error if isinstance(error, BaseException) else Problem(str(error)))))


async def confirm(title: str, text: str = "", yes: str = "Yes", no: str = "No") -> bool:
    """A question answered yes or no (no is the one chosen when it opens; Esc is no)."""
    return await choose(title, [no, yes], text=text, hint="↑↓ move · Enter choose · Esc cancel") == 1


async def ask(title: str, default: str = "", hint: str = "Enter keep · Esc cancel", secret: bool = False,
              *, placeholder: str = "") -> str | None:
    """One line typed full screen (a setting's value): the text, None when cancelled.
    `secret`: what is typed is not shown."""
    field = Buffer(multiline=False)
    field.text = default
    field.cursor_position = len(default)  # typing goes on from the end of what is there

    def close(event):
        event.app.exit(result=None)

    bound = _bound("Select", {"select:accept": lambda event: event.app.exit(result=field.text),
                              "select:cancel": close}, close)
    processors = [PasswordProcessor()] if secret else []
    if placeholder:
        processors.append(AfterInput(lambda: "" if field.text else placeholder, style="class:dim"))
    body = Window(BufferControl(field, input_processors=processors), height=1,
                  get_line_prefix=lambda *_: "› ")
    app = Application(Layout(HSplit([Window(FormattedTextControl([("class:title", title)]), height=1), body,
                                     Window(FormattedTextControl([("class:dim", hint)]), height=1)]),
                             focused_element=body), key_bindings=bound, style=STYLE, full_screen=True)
    return await app.run_async()


async def read(title: str, text, *, live=None, end=False, toggle=None, close=(), keymap=None) -> None:
    """Read text (or a live text callback) on an alternate screen, then restore chat: the
    transcript viewer and every page of text. It scrolls with the arrows, PgUp, PgDn, Home and
    End and closes with the keymap's transcript:exit keys (q, Esc, Ctrl+C) and the keys of
    the `close` actions (the key that opened it); `toggle` is called by
    transcript:toggleShowAll; `end`: open at the end of the text, and stay there while it
    grows; ? shows the keys."""
    found = keymap or _map()
    cache = {"key": None, "lines": [""], "text": ""}
    state = {"at": 0, "end": end, "help": False}

    def lines():
        value = str(text() if callable(text) else text)
        width = max(1, app.output.get_size().columns)
        if cache["key"] != (value, width):
            console = Console(width=width, color_system=None)
            cache["lines"] = [line.plain for line in Text(value).wrap(console, width, overflow="fold")] or [""]
            cache["text"] = "\n".join(cache["lines"])
            cache["key"] = (value, width)
        state["at"] = len(cache["lines"]) - 1 if state["end"] else min(state["at"], len(cache["lines"]) - 1)
        return cache["lines"]

    def move(step):
        last = len(lines()) - 1
        state["at"] = max(0, min(state["at"] + step, last))
        state["end"] = end and state["at"] >= last

    def leave(event):
        event.app.exit()

    def toggled(event):
        if toggle is not None:
            toggle()
            cache["key"] = None

    bound = _bound("Transcript", {"transcript:exit": leave, "transcript:toggleShowAll": toggled}, leave)
    for action in close:
        for chord in found.bindings["Global"]:
            if found.bindings["Global"][chord] == action:
                bound.add(*[key for stroke in chord for key in keyboard.keys(stroke)])(leave)
    page = lambda event: max(1, event.app.output.get_size().rows - 3)  # noqa: E731
    bound.add("up")(lambda event: move(-1))
    bound.add("down")(lambda event: move(1))
    bound.add("pageup")(lambda event: move(-page(event)))
    bound.add("pagedown")(lambda event: move(page(event)))
    bound.add("home")(lambda event: move(-len(lines())))
    bound.add("end")(lambda event: (move(len(lines())), state.update(end=end)))
    bound.add("?")(lambda event: state.update(help=not state["help"]))

    buffer = Buffer(read_only=True)

    def update(app):
        lines()
        if buffer.text != cache["text"]:
            buffer.set_document(Document(cache["text"]), bypass_readonly=True)
        buffer.cursor_position = buffer.document.translate_row_col_to_index(state["at"], 0)

    def foot():
        exits = " ".join(found.of("transcript:exit")) or "ctrl+c"
        more = f" · {found.key('transcript:toggleShowAll')} show all" if toggle is not None and \
            found.key("transcript:toggleShowAll") else ""
        return [("class:dim", f"↑↓ PgUp PgDn Home End scroll{more} · {exits} close · ? keys")]

    body = Window(BufferControl(buffer), wrap_lines=False)
    app = Application(Layout(HSplit([
        Window(FormattedTextControl([("class:title", title)]), height=1), body,
        ConditionalContainer(Window(FormattedTextControl(lambda: [("class:dim", _keys_of(
            "Transcript", ("transcript:exit", *(("transcript:toggleShowAll",) if toggle is not None else ()))))]),
            dont_extend_height=True), Condition(lambda: state["help"])),
        Window(FormattedTextControl(foot), height=1)])), key_bindings=bound, style=STYLE, full_screen=True,
        refresh_interval=0.25 if (callable(text) if live is None else live) else None, before_render=update)
    await app.run_async()


async def tabs(title: str, pages: list) -> None:
    """Pages of text under one title, as Claude Code's help has its tabs: `pages` is
    [(name, lines)]; ← → or Tab changes the page, the arrows scroll it, Esc closes."""
    state = {"page": 0, "at": 0}

    def head():
        out = [("class:title", title + "  ")]
        for index, (name, _) in enumerate(pages):
            out += [("class:selected" if index == state["page"] else "class:dim", f" {name} "), ("", " ")]
        return out

    def body():
        return "\n".join(pages[state["page"]][1])

    def turn(step):
        state.update(page=(state["page"] + step) % len(pages), at=0)

    def move(step):
        state["at"] = max(0, min(state["at"] + step, len(pages[state["page"]][1]) - 1))

    def close(event):
        event.app.exit()

    page = lambda event: max(1, event.app.output.get_size().rows - 4)  # noqa: E731
    bound = _bound("Select", {
        "select:previous": lambda event: move(-1), "select:next": lambda event: move(1),
        "select:pageUp": lambda event: move(-page(event)), "select:pageDown": lambda event: move(page(event)),
        "select:first": lambda event: move(-10 ** 6), "select:last": lambda event: move(10 ** 6),
        "select:cancel": close, "select:accept": close}, close)
    bound.add("left")(lambda event: turn(-1))
    bound.add("s-tab")(lambda event: turn(-1))
    bound.add("right")(lambda event: turn(1))
    bound.add("tab")(lambda event: turn(1))
    bound.add("q")(close)
    app = Application(Layout(HSplit([
        Window(FormattedTextControl(head), height=1), Window(height=1, char="─", style="class:dim"),
        Window(FormattedTextControl(body, focusable=True, get_cursor_position=lambda: Point(0, state["at"])),
               wrap_lines=True),
        Window(FormattedTextControl([("class:dim", "← → or Tab change the page · ↑↓ scroll · Esc close")]), height=1)])),
        key_bindings=bound, style=STYLE, full_screen=True)
    await app.run_async()


# A dismissed mutation still runs in its host/thread; it has no UI owner afterward.
_DISMISSED = object()


async def working(title: str, function, *, cancellable=False, dismissible=False):
    """Run off the UI loop. Read waits can be cancelled; mutation waits can be left.

    Returns (result, error), or (_DISMISSED, None) when the operation keeps running.
    """
    said, done = [], {}
    closed, lock = threading.Event(), threading.Lock()

    def log(message):
        with lock:
            if not closed.is_set():
                said.append(str(message))

    def finish():
        if not closed.is_set() and app.is_running:
            app.exit()

    def run():
        try:
            result, error = function(log), None
        except Exception as problem:
            result, error = None, problem
        with lock:
            if closed.is_set():
                return
            done.update(result=result, error=error)
        if app.is_running:
            app.loop.call_soon_threadsafe(finish)

    keys = KeyBindings()

    if cancellable or dismissible:
        @keys.add("escape", eager=True)
        @keys.add("c-c")
        def _(event):
            with lock:
                closed.set()
                if dismissible:
                    done["dismissed"] = True
                else:
                    done["error"] = InterruptedError("Stopped waiting; the host request may still finish.")
            event.app.exit()

    hint = " · Esc return; operation keeps running" if dismissible else " · Esc cancel" if cancellable else ""
    app = Application(Layout(HSplit([Window(FormattedTextControl([("class:title", f"{title} ...{hint}")]), height=1),
                                     Window(FormattedTextControl(lambda: "\n".join(said[-40:])), wrap_lines=True)])),
                      style=STYLE, key_bindings=keys, full_screen=True, refresh_interval=0.3)
    app.pre_run_callables.append(lambda: threading.Thread(target=run, daemon=True).start())
    try:
        await app.run_async()
    finally:
        closed.set()
    if done.get("dismissed"):
        return _DISMISSED, None
    return done.get("result"), done.get("error")


async def _load(title, function):
    value, error = await working(title, lambda log: function(), cancellable=True)
    if error:
        raise error
    return value


async def packages_view(host) -> list[str]:
    """The installed packages and the registry's, each with what it provides; Enter on one
    shows all of it and what can be done: install, update, turn on or off, remove (asked
    first). Returns what changed."""
    from urllib.parse import quote

    from ..packages import activate
    from ..packages.describe import COLUMNS, describe, rows

    # A previous dismissed host mutation may have completed since this view closed.
    await asyncio.to_thread(activate)
    changed, registry = [], False
    while True:
        # The registry may be read over the network: on a thread, as installing is.
        payload = await _load("Reading the packages", lambda: host.get("/api/app/packages/search?q=") if registry
                              else host.get("/api/app/packages"))
        problem = payload.get("error")
        found, which = payload.get("results" if registry else "packages", []), "available" if registry else "installed"
        table, columns = rows(found, which, 40), COLUMNS[which]
        widths = {column: min(max([len(column)] + [len(str(row[column])) for row in table]), 40) for column in columns}
        lines = ["↔ " + ("the installed packages" if registry else "the registry's packages")] + [
            "  ".join(formats.clip(row[column], widths[column]).ljust(widths[column]) for column in columns)
            for row in table]
        heading = "  " + "  ".join(column.ljust(widths[column]) for column in columns)
        picked = await choose(f"Packages: {'the registry' if registry else 'installed'}", lines, text=(
            f"{problem}" if problem else heading if found else "Nothing installed yet." if not registry else ""))
        if picked is None:
            return changed
        if picked == 0:
            registry = not registry
            continue
        row = found[picked - 1]
        try:
            info = await _load("Reading package details", lambda: host.get("/api/app/packages/info?name=" + quote(row["name"])))
            about = "\n".join((info.get("shown") or describe(info))["lines"])
        except Exception as error:
            about = f"{row['name']}: {error}"
        if registry:
            actions = ["update", "remove"] if row.get("installed") else ["install"]
        else:
            actions = ["update", "turn " + ("off" if row.get("enabled") else "on"), "remove"]
        action = await choose(row["name"], actions + ["back"], text=about)
        if action is None or action == len(actions):
            continue
        action = actions[action]
        name = row["name"]
        if action in ("install", "remove") and await choose(
                f"{action.capitalize()} {name}?" + (" Its skills, embodiments and services go with it."
                                                    if action == "remove" else ""), ["no", "yes"]) != 1:
            continue
        if action.startswith("turn"):
            calls = lambda log: host.post("/api/app/packages/enable", {"name": name, "on": action.endswith("on")}, timeout=3600)  # noqa: E731
        else:
            body = {"source": name} if action == "install" else {"names": [name]} if action == "update" else {"name": name}
            calls = lambda log: host.post("/api/app/packages/" + action, body, timeout=3600)  # noqa: E731
        result, error = await working(f"{action.capitalize()} {name}", calls, dismissible=True)
        if result is _DISMISSED:
            return [*changed, "Stopped waiting; check /packages for outcome"]
        if not error and result and result.get("needs_trust"):
            # Non-registry sources require a separate explicit trust decision.
            if await choose("Trust and install this package?", ["no", "yes"],
                            text="\n".join(str(row) for row in result["found"])) == 1:
                result, error = await working(f"Install {name}", lambda log: host.post(
                    "/api/app/packages/install", {"source": name, "trust": True}, timeout=3600), dismissible=True)
                if result is _DISMISSED:
                    return [*changed, "Stopped waiting; check /packages for outcome"]
            else:
                continue
        if not error:
            await asyncio.to_thread(activate)
        changed.append(f"{action} {name}: " + (f"failed: {error}" if error else "done"))
        if error:
            await read(f"{action} {name} failed", str(error))


async def library_view(memory=None) -> None:
    """What the agent remembers: this conversation's memory (`memory`: a call that gives its
    rows, runtime/task/context.py) and the libraries; Enter on one lists its entries as every
    frontend shows them, Enter on an entry shows it."""
    from pathlib import Path

    from harness.runtime.learning import learner
    from harness.core.memory import COLUMNS, rows as memory_rows

    while True:
        found = await _load("Reading libraries", learner.libraries)
        lines = [f"{row['name']:<28} {row['entries']:>4} entries   version {row['version'][:12]}" for row in found]
        picked = await choose("Memory: this conversation's and the libraries'",
                              (["this conversation: what it saw and where, and its library"] if memory else []) + lines,
                              text="" if found or memory else "No library entries.")
        if picked is None:
            return
        if memory and picked == 0:
            title, load = "this conversation", memory
        else:
            row = found[picked - (1 if memory else 0)]
            title, load = f"{row['name']}: version {row['version'][:12]}", \
                (lambda directory=Path(row["directory"]): memory_rows(library=directory))
        while True:
            entries = await _load("Reading memory", load)
            at = await choose(title, ["  ".join(f"{cell:<12}" for cell in row["cells"][:7]) for row in entries],
                              hint="Enter read · type to filter · Esc back")
            if at is None:
                break
            row = entries[at]
            from json import dumps

            details = [f"{column}: {cell}" for column, cell in zip(COLUMNS, row["cells"][:-1])]
            if row.get("summary"):
                details.append(f"summary: {row['summary']}")
            if row.get("history"):
                details.append("history: " + dumps(row["history"], ensure_ascii=False, indent=2))
            await read(f"{row['scope']} {row['kind']} {row['name'] or row['id']}",
                       "\n".join([row["text"] or "", "", *details]))


async def _rules(row, spec) -> list | None:
    """Remove a rule or add one with all of the scopes that must match."""
    from ..settings import SCHEMA

    rules = list(row["value"] or [])
    section_schema = SCHEMA.get(row["section"]) or {}
    levels = list(getattr(section_schema.get("level"), "bounds", None) or ())
    picked = await choose(row["title"], [_rule(rule) for rule in rules] + ["+ add a rule"], text=row["hint"],
                          hint="Enter on a rule removes it · Esc back")
    if picked is None:
        return None
    if picked < len(rules):
        return rules[:picked] + rules[picked + 1:]
    level = await choose("Its level", levels) if levels else None
    if level is None:
        return None
    rule = {"level": levels[level]}
    fields = {**(getattr(spec, "fields", None) or {}), **(getattr(spec, "fields_when", None) or {}).get(rule["level"], {})}
    while True:
        names = list(fields)
        labels = [f"{name}: {rule[name]}" if name in rule else name for name in names]
        field = await choose("What it is for", [*labels, "Save rule"], current=len(names) if len(rule) > 1 else 0)
        if field is None:
            return None
        if field == len(names):
            return rules + [rule]
        name = names[field]
        kind = fields[name]
        if isinstance(kind, (list, tuple)):
            chosen = await choose(name, list(kind))
            if chosen is not None:
                rule[name] = kind[chosen]
        else:
            value = await ask(name, str(rule.get(name, "")))
            if value:
                rule[name] = float(value) if kind == "float" else value
            elif value == "":
                rule.pop(name, None)


def _rule(rule: dict) -> str:
    return f"{rule.get('level', '?'):<18} " + ", ".join(f"{key} {value}" for key, value in rule.items() if key != "level")


def timeline_lines(lanes, width: int, seconds: float | None = None) -> list:
    """The timeline as formatted lines: an axis with the times at its ends, then each lane's
    name and its bars (core/lanes.rows), no other text."""
    if lanes.t0 is None:
        return [("class:dim", "no records yet")]
    now = lanes.now(time.time())
    start = lanes.t0 if seconds is None else max(lanes.t0, now - seconds)
    start = min(start, now - 1.0)
    cells = max(width - LABEL - 1, 10)
    left, right = formats.clock(start - lanes.t0), formats.clock(now - lanes.t0)
    axis = "├" + "─" * (cells - 2) + "┤"
    out = [("", " " * (LABEL + 1)), ("class:dim", left + right.rjust(cells - len(left))), ("", "\n"),
           ("", " " * (LABEL + 1)), ("class:dim", axis), ("", "\n")]
    for row in timeline_rows.rows(lanes, start, now, cells, now):
        lane = row["lane"]
        style = "class:error" if lane.get("status") == "failed" else "class:dim" if lane.get("end") is not None else ""
        out += [(style, f"{formats.clip(row['label'], LABEL):<{LABEL}} "),
                (f"class:lane.{lane['kind'] if lane['kind'] in LANE_KINDS else 'other'}", row["cells"]), ("", "\n")]
    return out


LANE_KINDS = ("model", "verifier", "program", "agent", "env")


async def timeline_view(lanes, feed=None) -> None:
    """`lanes` full screen, drawn again twice a second (`feed()` first adds what came);
    + and - zoom, 0 shows the whole run, Esc, q or Ctrl+T close."""
    window = {"seconds": None, "at": 0, "count": 1}

    def close(event):
        event.app.exit()

    def move(step):
        window["at"] = max(0, min(window["at"] + step, window["count"] - 1))

    page = lambda event: max(1, event.app.output.get_size().rows - 3)  # noqa: E731
    bound = _bound("Select", {
        "select:previous": lambda event: move(-1), "select:next": lambda event: move(1),
        "select:pageUp": lambda event: move(-page(event)), "select:pageDown": lambda event: move(page(event)),
        "select:first": lambda event: move(-window["count"]), "select:last": lambda event: move(window["count"]),
        "select:cancel": close}, close)
    bound.add("q")(close)
    for chord, action in _map().bindings["Global"].items():
        if action == "app:toggleTimeline":
            bound.add(*[key for stroke in chord for key in keyboard.keys(stroke)])(close)

    @bound.add("+")
    @bound.add("=")
    def _(event):
        whole = lanes.now(time.time()) - (lanes.t0 or 0)
        window["seconds"] = max(5.0, (window["seconds"] or whole) / 2)

    @bound.add("-")
    def _(event):
        window["seconds"] = window["seconds"] and window["seconds"] * 2

    @bound.add("0")
    def _(event):
        window["seconds"] = None

    def draw():
        if feed is not None:
            feed()
        lines = timeline_lines(lanes, app.output.get_size().columns, window["seconds"])
        window["count"] = 1 + sum(text.count("\n") for _, text in lines)
        return lines

    app = Application(Layout(HSplit([
        Window(FormattedTextControl([("class:title", "Timeline")]), height=1),
        Window(FormattedTextControl(draw, get_cursor_position=lambda: Point(0, window["at"])), wrap_lines=False),
        Window(FormattedTextControl([("class:dim", "↑↓ PgUp PgDn scroll · + - zoom · 0 whole run · Esc close")]), height=1)])),
        key_bindings=bound, style=STYLE, full_screen=True, refresh_interval=0.5)
    await app.run_async()


def follow_timeline(directory) -> int:
    """harness timeline RUN in a terminal: the episode in `directory` followed while it is written."""
    import asyncio

    from ..core.episodes import Follow

    lanes, follow = timeline_lanes.Lanes(), Follow(directory)

    def feed():
        for record in follow.next():
            lanes.add(record)

    asyncio.run(timeline_view(lanes, feed))
    return 0
