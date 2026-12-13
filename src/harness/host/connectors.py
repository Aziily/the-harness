"""What the user connects the harness to, managed the same way from every frontend: each
class can be listed, added, removed and tested.

    MCP servers        [[connectors]] of config.toml (services/connectors.py reads them for a
                       conversation): a name with a command or a URL. Tested by connecting
                       once and listing its tools.
    external agents    agents that speak the Agent Client Protocol: the command lines found on
                       this computer, the ACP Registry's, and a command of the user's own (the
                       package that connects them is installed on first use). Tested by asking
                       one for one word, as the first run does (onboarding.tryout).

The other two classes belong to an agent identity and are the agent package's: chat channels
(/api/agent/channels) and skill sources (/api/agent/skill_sources).

These functions are the Python API (harness.sdk.connectors), what harness mcp and harness
agents call, and what the host's routes /api/app/mcp and /api/app/agents answer with.
A secret (the value of an environment variable or of a header) is kept with the credentials
and never listed.

Standard library only.
"""

import re
import time
from pathlib import Path

from ..problems import Problem

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


def _settings(directory=None):
    from ..paths import data
    from ..settings import Credentials, Settings

    directory = Path(directory) if directory else data()
    return Settings(directory), Credentials(directory)


# -- MCP servers ---------------------------------------------------------------------------

def _secret_name(name: str, key: str) -> str:
    # The name services/connectors.py reads a record's secret under.
    return f"HARNESS_MCP_{name.upper().replace('-', '_')}_{key}"


def _field(key: str) -> str:
    """The placeholder name of a secret: its key in capitals, digits and _."""
    return re.sub(r"[^A-Z0-9]", "_", key.upper())


def _checked_file(directory=None) -> Path:
    from ..paths import data

    return Path(directory or data()) / "mcp" / "checked.json"


def _checked(directory=None) -> dict:
    """The last test of each server: {name: {at, ok, seconds, tools} or {at, ok, error, fix}}."""
    import json

    from ..core import atomic_read_text

    try:
        found = json.loads(atomic_read_text(_checked_file(directory)))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _keep_checked(name: str, entry, directory=None) -> None:
    """Keep `entry` as the last test of server `name` (None forgets it)."""
    import json

    from ..core import atomic_write
    from ..core.procs import file_lock

    path = _checked_file(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_name("checked.lock"), timeout=10):
        found = _checked(directory)
        if entry is None and name not in found:
            return
        if entry is None:
            found.pop(name)
        else:
            found[name] = entry
        atomic_write(path, json.dumps(found, ensure_ascii=False, indent=1))


# Sign-ins under way, by (data folder, server): the loopback that waits for the browser.
_SIGNING = {}


def _auth(record: dict, credentials=None, directory=None):
    """How a server signs in, as a frontend shows it: None (it does not), or {kind: oauth,
    signed_in, waiting, error} (no token in it)."""
    if record.get("auth") != "oauth":
        return None
    from ..services import mcp_oauth

    if credentials is None:
        credentials = _settings(directory)[1]
    found = {"kind": "oauth", **mcp_oauth.state(record.get("id"), credentials), "waiting": False, "error": ""}
    pending = _SIGNING.get((str(credentials.directory), record.get("id")))
    if pending is not None:
        found.update(waiting=not pending.finished, error=pending.error if pending.finished else "")
    return found


def mcp_row(record: dict, checked: dict | None = None, auth: dict | None = None) -> dict:
    """An MCP server as a frontend lists it (no secret is in it). `checked`: its last test,
    None before one; `auth`: how it signs in (_auth). `state`, the one every frontend words:
    off, waiting (for the browser's sign-in), sign_in (to do), untested, failed or ready,
    with `tools_on` of `tools_all` when its last test listed them."""
    stdio = record.get("transport") == "stdio"
    off = set(record.get("tools_off") or ())
    listed = [tool.get("name") for tool in (checked or {}).get("tools") or ()] if (checked or {}).get("ok") else None
    if not record.get("enabled", True):
        state = "off"
    elif auth and not auth.get("signed_in"):
        state = "waiting" if auth.get("waiting") else "sign_in"
    else:
        state = "untested" if not checked else "ready" if checked.get("ok") else "failed"
    if record.get("builtin"):   # python -m harness.services.<builtin> ARGS: who signed in, else its ARGS
        target = (auth or {}).get("account") or " ".join(map(str, (record.get("args") or [])[2:]))
    elif stdio:
        target = " ".join([str(record.get("command") or ""), *map(str, record.get("args") or ())]).strip()
    else:
        target = str(record.get("url") or "")
    return {"name": record.get("id"), "title": record.get("name") or record.get("id"),
            "transport": record.get("transport"), "target": target, "builtin": record.get("builtin"),
            "command": str(record.get("command") or "") if stdio else None,
            "args": [str(arg) for arg in record.get("args") or ()] if stdio else [],
            "url": None if stdio else str(record.get("url") or ""),
            "enabled": bool(record.get("enabled", True)),
            "on_demand": bool(record.get("on_demand", False)),
            "env": sorted(record.get("env") or {}),
            "headers": sorted(record.get("headers") or {}), "tools": list(record.get("allowed_tools") or ()),
            "tools_off": list(record.get("tools_off") or ()), "from": "catalog" if record.get("catalog") else "added",
            "checked": checked, "auth": auth, "state": state,
            "tools_all": None if listed is None else len(listed),
            "tools_on": None if listed is None else len([name for name in listed if name not in off])}


def mcp_servers(directory=None) -> list:
    """The MCP servers the user connected: [{name, title, transport, target, command, args,
    url, enabled, env, headers, tools, tools_off, from, checked}]."""
    settings, credentials = _settings(directory)
    checked = _checked(directory)
    return [mcp_row(record, checked.get(record.get("id")), _auth(record, credentials))
            for record in settings.get().get("connectors", []) if isinstance(record, dict)]


def _record(settings, name: str) -> dict:
    record = next((row for row in settings.get().get("connectors", []) if row.get("id") == name), None)
    if record is None:
        raise Problem(f"no MCP server called {name!r}", "the-harness mcp list shows the ones there are",
                      code="no_mcp_server")
    return record


# What runs another program's package: its name is the server's, not the launcher's.
_LAUNCHERS = frozenset(("npx", "bunx", "pnpx", "uvx", "pipx", "node", "deno", "bun", "python", "python3", "uv", "docker"))
_HOST_WORDS = frozenset(("mcp", "api", "www", "server"))


def mcp_name(command=None, args=(), url=None) -> str:
    """A name for a server, from where it is (https://mcp.linear.app/mcp → linear) or what
    starts it: the package a launcher runs (npx -y @modelcontextprotocol/server-github →
    github), else the program."""
    from urllib.parse import urlparse

    if url:
        host = urlparse(str(url)).hostname or ""
        labels = [label for label in host.split(".")[:-1] if label not in _HOST_WORDS] if "." in host else [host]
        word = labels[0] if labels and not host.replace(".", "").isdigit() else "server"
    else:
        words = [str(command or ""), *map(str, args or ())]
        program = Path(words[0]).name.lower().removesuffix(".exe")
        rest = [word for word in words[1:] if not word.startswith("-") and word not in ("run", "x", "exec", "tool")]
        word = (rest[-1] if program == "docker" else rest[0]) if program in _LAUNCHERS and rest else words[0]
        word = Path(word.lstrip("@").split("@")[0]).name  # @scope/name@1.2 → name
        word = re.sub(r"\.(js|mjs|cjs|ts|py)$", "", word.split(":")[0])
        word = re.sub(r"^(mcp[-_]server[-_]|server[-_]|mcp[-_])|([-_]mcp[-_]server|[-_]mcp|[-_]server)$", "", word.lower())
    word = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", word.lower())).strip("-")[:40].strip("-")
    return word or "server"


def _secrets(record: dict, name: str, env, headers, credentials) -> None:
    """Give `record` its environment (a command's) and headers (an address's) as secrets: a
    key with a value keeps that value, a key with None or "" keeps the value kept for it
    before, a key left out is dropped with its secret. None for `env` or `headers` keeps the
    record's as they are (dropped when it moved to the other transport)."""
    stdio = record.get("transport") == "stdio"
    before = set(record.get("secrets") or ())
    wanted, values = {}, {}
    for kind, given in (("env", env), ("headers", headers)):
        fits = (kind == "env") == stdio
        old = dict(record.get(kind) or {})
        if given is None:
            given = {key: None for key in old} if fits else {}
        elif given and not fits:
            raise Problem(f"an MCP server {'started by a command' if stdio else 'at an address'} takes "
                          f"{'environment variables' if stdio else 'headers'}, not {kind}",
                          "give environment variables to a command and headers to an address", code="mcp_target")
        wanted[kind] = {}
        for key, value in dict(given).items():
            key, field = str(key).strip(), _field(str(key).strip())
            if not key:
                continue
            if value in (None, ""):
                if key not in old:
                    raise Problem(f"{key} has no value", f"give it as {key}=value" if kind == "env"
                                  else f"give it as \"{key}: value\"", code="mcp_value")
            else:
                values[field] = str(value)
            wanted[kind][key] = "{" + field + "}"
    for kind in ("env", "headers"):
        record.pop(kind, None)
        if wanted[kind]:
            record[kind] = wanted[kind]
    after = {_field(key) for kind in wanted for key in wanted[kind]}
    record.pop("secrets", None)
    if after:
        record["secrets"] = sorted(after)
    for field in before - after:
        credentials.keep(_secret_name(name, field), None)
    for field, value in values.items():
        credentials.keep(_secret_name(name, field), value)


def _target(record: dict, command, args, url) -> None:
    """Point `record` at `command` (and `args`) on this computer or at the address `url`."""
    if command and url:
        raise Problem("an MCP server is either a command or a URL", "give its command (after --) for one that runs "
                      "here, or its http(s) address", code="mcp_target")
    if url:
        if not str(url).startswith(("http://", "https://")):
            raise Problem(f"{url!r} is not an http(s) address", "an MCP server's address starts with http:// or "
                          "https://", code="mcp_target")
        for key in ("command", "args"):
            record.pop(key, None)
        record.update(transport="http", url=str(url))
    elif command:
        record.pop("url", None)
        record.update(transport="stdio", command=str(command), args=[str(arg) for arg in args or ()])


def _wants_sign_in(url) -> bool:
    """Whether the server at `url` answers a client without a token with a sign-in to do."""
    from urllib.error import URLError

    from ..services import mcp_oauth
    from ..services.mcp import McpError

    try:
        return mcp_oauth.discover(url, timeout=10.0) is not None
    except (McpError, URLError, OSError, ValueError):
        return False


def mcp_add(name=None, *, command=None, args=(), url=None, env=None, headers=None, tools=None, title=None,
            timeout=None, auth=None, builtin=None, provider=None, scope=None, on_demand: bool = False,
            directory=None) -> dict:
    """Connect an MCP server: `command` (and `args`) for one started on this computer over
    stdio, or `url` for one over streamable HTTP. `env` and `headers` are kept as secrets.
    `tools`: the tools conversations may call (default: all of it; a list names them).
    Without a name it is named after what it is (mcp_name). `auth`: "oauth" for an address
    the user signs in to (mcp_sign_in); not given, an address without headers is asked
    whether it wants one. `builtin`: a server of the harness's own (services/<builtin>.py,
    `args` its arguments) instead of a command. `provider`: where it signs in with the client
    registered there for the harness (mcp_oauth.PROVIDERS), asking for `scope`. The server as
    listed. Nothing is started until it is tested, a sign-in begins or a conversation uses it."""
    if builtin:
        if not re.fullmatch(r"[a-z_]+", str(builtin)) or command or url:
            raise Problem(f"{builtin!r} is not a server of The Harness", "add it from the directory", code="mcp_target")
        command, args = "python", ["-m", f"harness.services.{builtin}", *map(str, args or ())]
    if bool(command) == bool(url):
        raise Problem("an MCP server is either a command or a URL", "give its command (after --) for one that runs "
                      "here, or its http(s) address", code="mcp_target")
    settings, credentials = _settings(directory)
    records = [row for row in settings.get().get("connectors", []) if isinstance(row, dict)]
    taken = {row.get("id") for row in records}
    name = str(name or "").strip()
    if not name:
        base = name = mcp_name(command, args, url)
        for number in range(2, 100):
            if name not in taken:
                break
            name = f"{base[:37]}-{number}"
    if not NAME.fullmatch(name):
        raise Problem(f"{name!r} cannot name an MCP server", "use lowercase letters, digits and hyphens, at most 40",
                      code="mcp_name")
    if name in taken:
        raise Problem(f"an MCP server called {name!r} is there already", f"remove it first (the-harness mcp remove "
                      f"{name}), or pick another name", code="mcp_exists")
    record = {"id": name, "name": str(title or name), "enabled": True,
              "allowed_tools": ["*"] if tools is None else [str(tool) for tool in tools]}
    if on_demand:
        record["on_demand"] = True
    if timeout is not None:
        record["timeout_seconds"] = float(timeout)
    _target(record, command, args, url)
    if builtin:
        record["builtin"] = str(builtin)
    _secrets(record, name, env or {}, headers or {}, credentials)
    if provider:
        record.update(auth="oauth", provider=str(provider), scope=str(scope or ""))
    elif url and (auth == "oauth" or (auth is None and not headers and _wants_sign_in(url))):
        record["auth"] = "oauth"
    settings.put("connectors", [*records, record])
    return mcp_row(record, None, _auth(record, credentials))


def mcp_update(name: str, *, title=None, command=None, args=None, url=None, env=None, headers=None, timeout=None,
               on_demand=None, directory=None) -> dict:
    """Change an MCP server in place; its name stays and what is not given stays as it is.
    `command` (with `args`) or `url` points it elsewhere, also from a command to an address
    or back; `args` alone changes a command's arguments. `env` and `headers` are its whole
    set, as for _secrets: a key with None or "" keeps its secret. Its last test is forgotten
    when what it connects to changes. The server as listed."""
    settings, credentials = _settings(directory)
    record = dict(_record(settings, name))
    reached = {key: record.get(key) for key in ("transport", "command", "args", "url", "env", "headers", "secrets")}
    if title is not None:
        record["name"] = str(title).strip() or name
    if timeout is not None:
        record["timeout_seconds"] = float(timeout)
    if on_demand is not None:
        if bool(on_demand):
            record["on_demand"] = True
        else:
            record.pop("on_demand", None)
    if command or url:
        _target(record, command, args, url)
    elif args is not None and record.get("transport") == "stdio":
        record["args"] = [str(arg) for arg in args]
    _secrets(record, name, env, headers, credentials)
    if not record.get("provider") and (record.get("url") != reached["url"] or record.get("transport") != "http"):
        from ..services import mcp_oauth

        mcp_oauth.sign_out(name, credentials, everything=True)
        record.pop("auth", None)
        if record.get("transport") == "http" and not record.get("headers") and _wants_sign_in(record["url"]):
            record["auth"] = "oauth"
    settings.put("connectors", [record if row.get("id") == name else row
                                for row in settings.get().get("connectors", [])])
    if env is not None or headers is not None or reached != {key: record.get(key) for key in reached}:
        _keep_checked(name, None, directory)
    return mcp_row(record, _checked(directory).get(name), _auth(record, credentials))


def mcp_remove(name: str, directory=None) -> dict:
    """Disconnect an MCP server and forget its secrets and its last test."""
    settings, credentials = _settings(directory)
    record = _record(settings, name)
    for key in record.get("secrets") or ():
        credentials.keep(_secret_name(name, key), None)
    from ..services import mcp_oauth

    mcp_oauth.sign_out(name, credentials, everything=True)
    pending = _SIGNING.pop((str(credentials.directory), name), None)
    if pending is not None:
        pending.cancel()
    settings.put("connectors", [row for row in settings.get().get("connectors", []) if row.get("id") != name])
    _keep_checked(name, None, directory)
    return {"removed": name}


def mcp_enable(name: str, on: bool = True, directory=None) -> dict:
    """Switch an MCP server on or off without removing it."""
    settings, _ = _settings(directory)
    _record(settings, name)
    records = [{**row, "enabled": bool(on)} if row.get("id") == name else row
               for row in settings.get().get("connectors", [])]
    settings.put("connectors", records)
    record = next(row for row in records if row.get("id") == name)
    return mcp_row(record, _checked(directory).get(name), _auth(record, directory=directory))


def mcp_on_demand(name: str, on_demand: bool = True, directory=None) -> dict:
    """Toggle lazy on-demand loading for an MCP server so heavy tool schemas stay unloaded until needed."""
    return mcp_update(name, on_demand=bool(on_demand), directory=directory)


def mcp_tools(name: str, off=(), directory=None) -> dict:
    """Turn some of a server's tools off: conversations neither see nor call the tools `off`
    names; the others are as its allowed tools say. The server as listed."""
    settings, _ = _settings(directory)
    _record(settings, name)
    off = sorted({str(tool).strip() for tool in off or () if str(tool).strip()})
    records = []
    for row in settings.get().get("connectors", []):
        if row.get("id") == name:
            row = {key: value for key, value in row.items() if key != "tools_off"}
            if off:
                row["tools_off"] = off
        records.append(row)
    settings.put("connectors", records)
    record = next(row for row in records if row.get("id") == name)
    return mcp_row(record, _checked(directory).get(name), _auth(record, directory=directory))


def mcp_sign_in(name: str, directory=None, open_browser=False) -> dict:
    """Begin signing in to a server that asks for it: {name, url}, the address to open in a
    browser (opened in this computer's browser too with `open_browser`). A loopback address
    waits for the browser to come back with the code; the server's rows then say whether it
    signed in (auth). One that was under way is dropped."""
    from urllib.error import URLError

    from ..services import mcp_oauth
    from ..services.mcp import McpError

    settings, credentials = _settings(directory)
    record = _record(settings, name)
    if record.get("transport") != "http" and not record.get("provider"):
        raise Problem(f"{name} runs on this computer: there is nothing to sign in to", "only an address signs in",
                      code="mcp_signin")
    where = (str(credentials.directory), name)
    pending = _SIGNING.pop(where, None)
    if pending is not None:
        pending.cancel()
    if record.get("provider"):
        try:
            plan = mcp_oauth.provider_plan(record["provider"], record.get("scope"), credentials)
        except McpError as error:
            raise Problem(f"{name}: {error}", "set them in the environment, or under [keys] in config.toml",
                          code="mcp_client") from None
    try:
        if not record.get("provider"):
            plan = mcp_oauth.discover(record["url"])
            if plan is None:
                raise Problem(f"{name} lets a client in without signing in", "test it: it needs no sign-in",
                              code="mcp_signin")
        sign_in = mcp_oauth.SignIn(name, record.get("url"), credentials, plan=plan)
    except (McpError, URLError, OSError, ValueError) as error:
        raise Problem(f"{name}: the sign-in could not begin: {' '.join(str(error).split())[:300]}",
                      "check the address, or give it a token as a header instead", code="mcp_signin") from None
    if record.get("auth") != "oauth":
        settings.put("connectors", [{**row, "auth": "oauth"} if row.get("id") == name else row
                                    for row in settings.get().get("connectors", [])])
    _SIGNING[where] = sign_in
    if open_browser:
        import threading
        import webbrowser

        threading.Thread(target=webbrowser.open, args=(sign_in.url,), daemon=True).start()
    return {"name": name, "url": sign_in.url}


def mcp_signed_in(name: str, timeout=None, directory=None) -> bool:
    """Wait for the sign-in begun with mcp_sign_in (at most `timeout` seconds): whether it
    signed in. A Problem says why it did not."""
    settings, credentials = _settings(directory)
    pending = _SIGNING.get((str(credentials.directory), name))
    if pending is None:
        raise Problem(f"no sign-in to {name} is under way", f"begin one: the-harness mcp login {name}",
                      code="mcp_signin")
    if pending.wait(timeout):
        return True
    if pending.finished:
        raise Problem(f"{name}: the sign-in failed: {pending.error}", f"sign in again: the-harness mcp login {name}",
                      code="mcp_signin")
    return False


def mcp_sign_out(name: str, directory=None) -> dict:
    """Forget the sign-in of a server (its tokens, and the client registered for it)."""
    from ..services import mcp_oauth

    settings, credentials = _settings(directory)
    record = _record(settings, name)
    mcp_oauth.sign_out(name, credentials)
    _keep_checked(name, None, directory)
    return mcp_row(record, None, _auth(record, credentials))


def mcp_test(name: str, directory=None) -> dict:
    """Connect to the server once and list its tools: {name, tools: [{name, description}],
    seconds}. A Problem says why it did not answer and what to do. Either is kept as the
    server's last test."""
    started = time.monotonic()
    try:
        tools = _probe(name, directory)
    except Problem as problem:
        if problem.code != "no_mcp_server":
            _keep_checked(name, {"at": time.time(), "ok": False, "error": problem.reason, "fix": problem.fix}, directory)
        raise
    found = {"name": name, "seconds": round(time.monotonic() - started, 1),
             "tools": [{"name": tool.get("name"), "description": " ".join(str(tool.get("description") or "").split())[:200]}
                       for tool in tools]}
    _keep_checked(name, {"at": time.time(), "ok": True, "seconds": found["seconds"], "tools": found["tools"]}, directory)
    return found


def _probe(name: str, directory=None) -> list:
    """The tools the server lists when connected to once."""
    from ..services.connectors import configured_servers
    from ..services.mcp import McpClient, McpError

    settings, credentials = _settings(directory)
    record = _record(settings, name)
    client = None
    try:
        config = configured_servers(
            {"connectors": [{**record, "enabled": True}]},
            credentials,
            include_on_demand=True,
        )[name]
        seconds = min(float(config.get("timeout_seconds", 60)), 60.0)
        from ..services import mcp_oauth

        if record.get("auth") == "oauth" and not mcp_oauth.state(name, credentials)["signed_in"]:
            raise Problem(f"{name} is not signed in", f"sign in to it: Sign in in the app, or the-harness mcp "
                          f"login {name}", code="mcp_signin")
        if config.get("command"):
            import shutil
            import tempfile

            from ..core import user_env
            from ..services.mcp_stdio import StdioServer

            if user_env.which(config["command"]) is None and not Path(config["command"]).is_file():
                raise Problem(f"{name}: the command {config['command']!r} is not on this computer",
                              "install it, or give its full path", code="mcp_command")
            log = Path(tempfile.mkdtemp(prefix="harness-mcp-test-")) / "server.log"
            client = StdioServer([config["command"], *config.get("args", [])], config.get("env", {}), log,
                                 cwd=config.get("cwd"), timeout=seconds)
        else:
            client = McpClient(config["url"], timeout=seconds, headers=config.get("headers"),
                               auth=mcp_oauth.Bearer(name, credentials) if record.get("auth") == "oauth" else None)
        return client.tools()
    except Problem:
        raise
    except (McpError, OSError, ValueError, RuntimeError, TimeoutError) as error:
        text = " ".join(str(error).split())[:300]
        low = text.lower()
        if "credential" in low or "is not set" in low:
            fix = "its secret is missing: give it a value again"
        elif ("401" in low or "unauthorized" in low) and record.get("transport") == "http" and not record.get("headers") \
                and record.get("auth") != "oauth" and _wants_sign_in(record["url"]):
            settings.put("connectors", [{**row, "auth": "oauth"} if row.get("id") == name else row
                                        for row in settings.get().get("connectors", [])])
            raise Problem(f"{name} asks for a sign-in", f"sign in to it: Sign in in the app, or the-harness mcp "
                          f"login {name}", code="mcp_signin") from None
        elif "401" in low or "403" in low or "unauthorized" in low:
            fix = ("its sign-in was refused: sign in to it again" if record.get("auth") == "oauth"
                   else "it wants a token: give it a header \"Authorization: Bearer ...\"")
        elif record.get("builtin"):
            fix = "do what it says: edit it, or sign in to it again"
        elif record.get("transport") == "stdio":
            fix = "run its command by itself to see what it prints"
        else:
            fix = "check the address and that the server is running"
        raise Problem(f"{name} did not answer as an MCP server: {text}", fix, code="mcp_failed") from None
    finally:
        if client is not None:
            try:
                client.stop()
            except Exception:  # noqa: BLE001 - the answer, or its failure, is what counts
                pass


# A value still to be given: ${input:token} and ${env:TOKEN} of VS Code, <YOUR_TOKEN> of a README.
_PLACEHOLDER = re.compile(r"\$\{[^}]*\}|^<[^<>]*>$")


def mcp_from_json(text, directory=None) -> list:
    """The MCP servers of a configuration as other tools write it, each as mcp_add takes it:
    [{name, title, command, args, env} or {name, title, url, headers}], with `needs` (the keys
    whose value is a placeholder, given as "" to be filled in) and `exists` (a server of that
    name is connected already). It takes {"mcpServers": {...}} (Claude Desktop, Cursor,
    Windsurf, Claude Code), {"servers": {...}} (VS Code), {"context_servers": {...}} (Zed),
    the map of servers alone, one server ({"command": ...} or {"url": ...}), any of these
    without its outer braces, with comments on lines of their own and trailing commas."""
    import json

    text = re.sub(r"(?m)^\s*//.*$", "", str(text or "")).strip()
    found = None
    for attempt in (text, "{" + text + "}"):
        try:
            found = json.loads(re.sub(r",(\s*[}\]])", r"\1", attempt))
            break
        except ValueError:
            continue
    if not isinstance(found, dict) or not found:
        raise Problem("this is not the JSON of an MCP server", "paste what its page gives for Claude Desktop, Cursor or "
                      "VS Code, such as {\"mcpServers\": {\"name\": {\"command\": ...}}}", code="mcp_json")
    mcp = found.get("mcp") if isinstance(found.get("mcp"), dict) else {}
    servers = next((value for value in (found.get("mcpServers"), found.get("servers"), found.get("context_servers"),
                                        mcp.get("servers"), mcp.get("mcpServers")) if isinstance(value, dict)), None)
    if servers is None:
        one = any(key in found for key in ("command", "url", "serverUrl", "httpUrl"))
        servers = {str(found.get("name") or ""): found} if one else found
    settings, _ = _settings(directory)
    taken = {row.get("id") for row in settings.get().get("connectors", []) if isinstance(row, dict)}
    rows, names = [], set()
    for key, spec in servers.items():
        if not isinstance(spec, dict):
            raise Problem(f"{key!r} is not an MCP server", "each server is an object with a command or a url",
                          code="mcp_json")
        command, args, env = spec.get("command"), spec.get("args") or [], spec.get("env") or {}
        if isinstance(command, dict):  # Zed's earlier form: command: {path, args, env}
            command, args, env = command.get("path"), command.get("args") or [], command.get("env") or {}
        url = spec.get("url") or spec.get("serverUrl") or spec.get("httpUrl")
        if not (command or url) or not isinstance(args, list) or not isinstance(env, dict):
            raise Problem(f"{key or 'the server'} has neither a command nor a url", "a server is "
                          "{\"command\": ..., \"args\": [...]} or {\"url\": ...}", code="mcp_json")
        given = dict(spec.get("headers") or {}) if url else dict(env)
        values = {str(k): ("" if _PLACEHOLDER.search(str(v)) else str(v)) for k, v in given.items()}
        name = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", str(key).lower())).strip("-")[:40].strip("-") \
            or mcp_name(command, args, url)
        base = name
        for number in range(2, 100):
            if name not in names:
                break
            name = f"{base[:37]}-{number}"
        names.add(name)
        row = {"name": name, "title": str(key or name)}
        if url:
            row.update(url=str(url), headers=values)
        else:
            row.update(command=str(command), args=[str(arg) for arg in args], env=values)
        row.update(needs=sorted(k for k, v in values.items() if not v), exists=name in taken)
        rows.append(row)
    return rows


# -- External agents (ACP) -----------------------------------------------------------------

def _hook(name: str, install: bool = True):
    """What the package that connects agents gives under `name`, the package installed first
    when it is not there (as the settings allow)."""
    from ..extensions import first, require
    from ..packages import activate

    activate()
    found = first(name)
    if found is None and install:
        found = require(name, "commands", "agents")
    return found


def agents(*, registry: bool = False, directory=None, wait: bool = True) -> list:
    """The agents that can be connected over ACP: [{id, name, kind, source, state, version,
    signed_in, sign_in, plan}]. `source`: found (its command line is on this computer),
    custom (a command of the user's own), registry (the ACP Registry's). `state`:
    connected (ready to be started), found (here, its adapter installs on first use),
    available (in the registry, not installed). Without `registry`, only those that are
    here or connected. Without `wait` (a page's request), `signed_in` is what was found last
    (None the first time) and is found again behind the request."""
    from .. import onboarding

    rows = {}
    listing = _hook("agents", install=registry)
    listed = [row for row in (listing() if listing is not None else ()) if row.get("kind") == "acp"]
    if registry and not any(row.get("source") == "registry" for row in listed):
        # The ACP Registry was never read here: read it now.
        registry_refresh()
        listed = [row for row in listing() if row.get("kind") == "acp"]
    for row in listed:
        rows[row["id"]] = {"id": row["id"], "name": (row.get("name") or row["id"]).removeprefix("custom/"), "kind": "acp",
                           "source": "custom" if row.get("source") == "custom" else "registry",
                           "state": "connected" if row.get("installed") else "available",
                           "version": row.get("version"),
                           **({"installed_version": row.get("installed_version")} if row.get("installed_version") else {}),
                           **({"update_available": True} if row.get("update_available") else {}),
                           "signed_in": None, "sign_in": "", "plan": "",
                           "runs_here": row.get("platform_available", True)}
    for row in onboarding.agent_sources(wait=wait):
        if not row["installed"]:
            continue
        known = rows.get(row["provider"], {})
        rows[row["provider"]] = {"id": row["provider"], "name": row["name"].removeprefix("custom/"), "kind": "acp",
                                 "source": known.get("source") if known.get("source") == "custom" else "found",
                                 "state": "connected" if known.get("state") == "connected" else "found",
                                 "version": known.get("version"),
                                 **({"installed_version": known.get("installed_version")} if known.get("installed_version") else {}),
                                 **({"update_available": True} if known.get("update_available") else {}),
                                 "signed_in": row.get("signed_in"),
                                 "sign_in": row.get("sign_in") or "", "plan": row.get("plan") or "", "runs_here": True}
    found = [row for row in rows.values() if registry or row["state"] != "available"]
    return sorted(found, key=lambda row: (row["state"] == "available", row["name"].lower()))


def agent_add(name: str, argv=None, *, env=()) -> dict:
    """Connect an agent: with `argv`, a command of your own that speaks ACP (named `name`:
    it becomes acp:custom/<name>); without, the ACP Registry's agent `name`, whose pinned
    adapter is installed. {id}."""
    name = str(name or "").strip().removeprefix("acp:")
    try:
        if argv:
            return {"id": _hook("agent_add")(name, list(argv), list(env or ()))}
        _hook("agent_ready")(f"acp:{name}", None)
        return {"id": f"acp:{name}"}
    except Problem:
        raise
    except (ValueError, OSError, RuntimeError) as error:
        raise Problem(f"the agent {name} could not be connected: {error}",
                      "the-harness agents list --registry lists the registry's agents; the-harness agents add NAME -- "
                      "COMMAND adds one of your own", code="agent_unavailable") from None


def agent_remove(identifier: str) -> dict:
    """Disconnect an agent: a command of your own is forgotten, a registry agent's adapter removed."""
    identifier = _agent_id(identifier)
    try:
        _hook("agent_remove")(identifier)
    except (ValueError, OSError) as error:
        raise Problem(f"{identifier} is not connected: {error}", "the-harness agents list shows the ones that are",
                      code="no_agent") from None
    return {"removed": identifier}


def agent_update(identifier: str, *, force: bool = False) -> dict:
    """Refresh the ACP Registry and upgrade an installed registry adapter when newer."""
    identifier = _agent_id(identifier)
    try:
        return _hook("agent_update")(identifier, refresh=True, force=force)
    except Problem:
        raise
    except (ValueError, OSError, RuntimeError) as error:
        raise Problem(f"the agent {identifier} could not be updated: {error}",
                      "check the network or inspect `the-harness agents list --registry`",
                      code="agent_unavailable") from None


def agent_test(identifier: str, directory=None, log=None) -> dict:
    """Start the agent and connect to it, as the first run does: {id, seconds, reply}.
    A Problem says why it did not answer (not installed, not signed in, its plan's limit)."""
    from .. import onboarding
    from ..paths import data

    identifier = _agent_id(identifier)
    answer = onboarding.tryout(Path(directory) if directory else data(), {"provider": identifier, "model": "default"},
                               log=log)
    return {"id": identifier, **answer}


def agent_sign_in(identifier: str, method=None, log=None):
    """Sign in to an agent through the agent itself (onboarding.sign_in): without `method`
    the ways it offers, [{id, name, description}]; with one, that way now ({signed_in})."""
    from .. import onboarding

    return onboarding.sign_in(_agent_id(identifier), method, log)


def _agent_id(identifier: str) -> str:
    """The id of the agent a person named: acp:<name>, or their own command acp:custom/<name>."""
    identifier = str(identifier or "").strip()
    if not identifier:
        raise Problem("name the agent", "the-harness agents list shows them", code="no_agent")
    if identifier.startswith("acp:"):
        return identifier
    known = {row["id"] for row in agents()}
    own = f"acp:custom/{identifier}"
    return own if own in known and f"acp:{identifier}" not in known else f"acp:{identifier}"


def registry_refresh() -> dict:
    """Read the ACP Registry again: {entries}."""
    try:
        return {"entries": int(_hook("agents_refresh")())}
    except (ValueError, OSError, RuntimeError) as error:
        raise Problem(f"the ACP Registry could not be read: {error}", "check the network, then try again",
                      code="network") from None
