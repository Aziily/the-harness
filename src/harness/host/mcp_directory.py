"""The MCP servers a user adds in one step: the chosen ones of builtin/mcp/directory.toml
(each checked, with how it is reached and what it asks for) and, by search, the rest of the
official MCP Registry (registry.modelcontextprotocol.io), in the forms the harness connects
to: a streamable HTTP address, an npm package (npx) or a PyPI one (uvx).

What the app's directory, the terminal's /mcp and `the-harness mcp browse | install` show
and do. Standard library only; the registry is asked only when a search is made.
"""

import json
from pathlib import Path
import re
import shutil
import threading
import time
import tomllib
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..core import user_env
from ..problems import Problem

FILE = Path(__file__).resolve().parents[1] / "builtin" / "mcp" / "directory.toml"
REGISTRY = "https://registry.modelcontextprotocol.io/v0/servers"
# (id, English, Chinese), in the order the directory shows them.
CATEGORIES = (("work", "Work", "工作"), ("dev", "Development", "开发"), ("docs", "Docs and search", "资料与搜索"),
              ("business", "Payments and support", "支付与客服"), ("local", "On this computer", "本机"))
# What a command needs installed, by its program.
RUNTIMES = {"npx": "Node.js", "uvx": "uv", "docker": "Docker"}
_cache, _lock = {}, threading.Lock()


def _chosen() -> list:
    with _lock:
        if "chosen" not in _cache:
            _cache["chosen"] = tomllib.loads(FILE.read_text(encoding="utf-8")).get("server", [])
        return _cache["chosen"]


def _installed(directory=None) -> list:
    from .connectors import mcp_servers

    return mcp_servers(directory)


def _same(entry, row) -> bool:
    """Whether the connected server `row` is the directory's `entry`."""
    if entry.get("url"):
        return (row.get("url") or "").rstrip("/") == entry["url"].rstrip("/")
    if entry.get("builtin"):
        wanted = ["-m", f"harness.services.{entry['builtin']}", *entry.get("args", [])]
        return row.get("builtin") == entry["builtin"] and row.get("args", [])[:len(wanted)] == wanted
    return row.get("command") == entry.get("command") and row.get("args", [])[:len(entry.get("args", []))] == entry.get("args", [])


def _shown(entry, installed) -> dict:
    """An entry as a frontend lists it: what it is, whether it is connected (`installed`:
    the name it has), and for a command whether what runs it is here (`runs`, `missing`)."""
    row = {key: entry.get(key) for key in ("name", "title", "by", "category", "about", "about_zh", "site", "icon",
                                           "url", "command", "args", "auth", "featured", "source", "builtin")}
    row["inputs"] = [dict(item) for item in entry.get("input", entry.get("inputs", []))]
    # one given an argument (a folder, a mailbox) is added again for another
    row["installed"] = None if any(item.get("to") == "arg" for item in row["inputs"]) else \
        next((server["name"] for server in installed if _same(entry, server)), None)
    if entry.get("command"):
        row["runs"] = RUNTIMES.get(entry["command"], entry["command"])
        row["missing"] = user_env.which(entry["command"]) is None
    row["source"] = entry.get("source") or "chosen"
    return row


def entries(directory=None) -> list:
    """The chosen servers, in the file's order: [{name, title, by, category, about,
    about_zh, site, icon, url | command and args, auth, featured, inputs, installed, runs,
    missing, source}]."""
    installed = _installed(directory)
    return [_shown(entry, installed) for entry in _chosen()]


def _registry_entry(item) -> dict | None:
    """A server of the registry in the directory's form, None when the harness cannot
    connect to it in one step (only SSE, or a package of another kind)."""
    server = item.get("server", item) if isinstance(item, dict) else {}
    name = str(server.get("name") or "")
    remotes = [remote for remote in server.get("remotes") or [] if remote.get("type") == "streamable-http" and remote.get("url")]
    packages = [package for package in server.get("packages") or [] if package.get("registryType") in ("npm", "pypi")
                and (package.get("transport") or {}).get("type", "stdio") == "stdio"]
    entry = {"name": re.sub(r"[^a-z0-9-]+", "-", name.rsplit("/", 1)[-1].lower()).strip("-")[:40] or "server",
             "title": server.get("title") or name.rsplit("/", 1)[-1], "by": name.split("/", 1)[0],
             "about": " ".join(str(server.get("description") or "").split())[:200],
             "site": server.get("websiteUrl") or (server.get("repository") or {}).get("url"), "source": "registry",
             "category": None, "featured": False, "registry": name}
    inputs = []
    if remotes:
        remote = remotes[0]
        entry.update(url=remote["url"], auth=None)
        for header in remote.get("headers") or []:
            if header.get("isRequired") or header.get("isSecret"):
                inputs.append({"name": header.get("name"), "to": "header", "secret": bool(header.get("isSecret")),
                               "label": header.get("description") or header.get("name")})
    elif packages:
        package = packages[0]
        identifier, version = package.get("identifier"), package.get("version")
        if not identifier:
            return None
        if package["registryType"] == "npm":
            entry.update(command="npx", args=["-y", f"{identifier}@{version}" if version else identifier])
        else:
            entry.update(command="uvx", args=[f"{identifier}=={version}" if version else identifier])
        if any(argument.get("isRequired") and argument.get("value") is None and argument.get("default") is None
               for argument in package.get("packageArguments") or []):
            return None   # it needs arguments the directory cannot ask for: add it by hand
        for variable in package.get("environmentVariables") or []:
            if variable.get("isRequired") or variable.get("isSecret"):
                inputs.append({"name": variable.get("name"), "to": "env", "secret": bool(variable.get("isSecret")),
                               "label": variable.get("description") or variable.get("name"),
                               "optional": not variable.get("isRequired")})
    else:
        return None
    entry["input"] = [item for item in inputs if item.get("name")]
    return entry


def _registry(query, limit, timeout) -> list:
    key = ("registry", query.lower(), limit)
    with _lock:
        found = _cache.get(key)
        if found and found[0] > time.monotonic():
            return found[1]
    request = Request(f"{REGISTRY}?{urlencode({'search': query, 'version': 'latest', 'limit': limit})}",
                      headers={"Accept": "application/json", "user-agent": "the-harness"})
    with urlopen(request, timeout=timeout) as answer:
        servers = json.loads(answer.read()).get("servers") or []
    found = [entry for entry in map(_registry_entry, servers) if entry]
    with _lock:
        _cache[key] = (time.monotonic() + 600, found)
    return found


def search(query: str, limit=20, timeout=8.0, directory=None) -> dict:
    """{chosen: the chosen servers that match, registry: the registry's (others), problem:
    why the registry did not answer, else ""}."""
    words = [word for word in str(query or "").lower().split() if word]
    installed = _installed(directory)
    chosen = [_shown(entry, installed) for entry in _chosen()
              if all(word in " ".join(str(entry.get(key) or "") for key in ("name", "title", "by", "about", "about_zh")).lower()
                     for word in words)]
    if not words:
        return {"chosen": chosen, "registry": [], "problem": ""}
    try:
        others = _registry(" ".join(words), limit, timeout)
    except (URLError, OSError, ValueError) as error:
        return {"chosen": chosen, "registry": [], "problem": f"the MCP Registry did not answer: {error}"}
    known = {entry.get("url") or " ".join([entry.get("command") or "", *(entry.get("args") or [])]) for entry in chosen}
    registry = [_shown(entry, installed) for entry in others
                if (entry.get("url") or " ".join([entry.get("command") or "", *(entry.get("args") or [])])) not in known]
    return {"chosen": chosen, "registry": registry, "problem": ""}


def install(name=None, *, entry=None, values=None, title=None, open_browser=False, directory=None) -> dict:
    """Add a server of the directory: the chosen one called `name`, or `entry` (one that
    search gave, of the registry), its inputs filled from `values` ({input: value}). The
    server as listed, with `sign_in` (the address to open in a browser) when it asks for
    a sign-in: that sign-in has begun, in this computer's browser with `open_browser`."""
    from . import connectors

    if entry is None:
        entry = next((item for item in _chosen() if item.get("name") == name), None)
        if entry is None:
            raise Problem(f"there is no {name!r} in the directory", "the-harness mcp browse lists what there is",
                          code="mcp_directory")
    if entry.get("source") == "registry" and not (entry.get("url") or entry.get("command")):
        raise Problem("this server cannot be added in one step", "add it by hand", code="mcp_directory")
    if entry.get("provider"):   # the client registered for the harness there is set, before anything is added
        from ..services import mcp_oauth
        from ..services.mcp import McpError
        from .connectors import _settings

        try:
            mcp_oauth.provider_plan(entry["provider"], entry.get("scope"), _settings(directory)[1])
        except McpError as error:
            raise Problem(f"{entry.get('title') or entry.get('name')}: {error}",
                          "set them in the environment, or under [keys] in config.toml", code="mcp_client") from None
    values, env, headers, args = dict(values or {}), {}, {}, list(entry.get("args") or [])
    for item in entry.get("input", entry.get("inputs", [])):
        value = str(values.get(item["name"]) or "").strip()
        if not value:
            if item.get("optional"):
                continue
            raise Problem(f"{entry.get('title') or entry.get('name')} needs {item.get('label') or item['name']}",
                          "give it, then add it", code="mcp_value")
        if item.get("to") == "header":
            headers[item["name"]] = (item.get("prefix") or "") + value
        elif item.get("to") == "arg":
            args.append(str(Path(value).expanduser()) if value.startswith("~") else value)
        else:
            env[item["name"]] = value
    taken = {row["name"] for row in connectors.mcp_servers(directory)}
    name = entry.get("name") or connectors.mcp_name(entry.get("command"), args, entry.get("url"))
    if entry.get("builtin") and entry.get("input"):   # a mailbox of its own: named after what it is given
        name = connectors.mcp_name(url="https://" + args[-1].rpartition("@")[2]) if "@" in (args or [""])[-1] else name
    base = name
    for number in range(2, 100):
        if name not in taken:
            break
        name = f"{base[:37]}-{number}"
    auth = {"oauth": "oauth", "none": "none", "token": "none"}.get(entry.get("auth") or "", None)
    row = connectors.mcp_add(name, title=title or entry.get("title"), command=entry.get("command"), args=args,
                             url=entry.get("url"), env=env, headers=headers, auth=auth, builtin=entry.get("builtin"),
                             provider=entry.get("provider"), scope=entry.get("scope"), directory=directory)
    if row.get("auth"):
        row["sign_in"] = connectors.mcp_sign_in(row["name"], directory, open_browser=open_browser)["url"]
    return row
