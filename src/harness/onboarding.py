"""The first run, the same in every frontend: what on this computer can be the agent's
model (found), one real call with the chosen one (tryout), and keeping it (choose).

Three things are told apart everywhere, as Claude Code's /model and Zed's model selector
tell them apart: the source (whose account pays: an agent's command line signed in here, a
provider's API key, this computer), the model (one of those the source offers), and the
reasoning effort (one of the levels that model has). A source is never shown as a model.

A source is one of three kinds, and any of them alone is enough:

- an agent's command line that is signed in here (Claude Code, Codex, Gemini CLI, Grok,
  any agent that speaks the Agent Client Protocol): it runs under the user's own plan,
  through ACP; its sign-in stays its own, nothing of it is read or kept here;
- a provider's API key (found in the environment or in the credentials, or typed);
- a model that runs on this computer.

What a source offers (offered) is asked of the source itself: an agent declares its models
and each model's effort levels through ACP, a provider lists them in its catalog. Choosing
a source keeps one of its models, by name, with that model's effort levels; any other of
its models is one choice away in every model list.

The agents people use most are always listed, one that is not on this computer with how to
get it, and the rest of the ACP Registry is one row further; nothing is chosen for the user
and no other vendor's command line is installed. A key that works is kept in the credentials
file even when it came from the environment: a session host started at login does not see
the variables of the user's shell.

Standard library only.
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.request import urlopen

from . import providers
from .problems import Problem

MARK = "onboarded.json"
TRY_SYSTEM = "You are being tried out. Reply with the single word: ok"
TRY_MESSAGE = [{"role": "user", "content": "Reply with the single word: ok"}]


def marker(directory: Path) -> Path:
    return Path(directory) / MARK


def done(directory: Path) -> None:
    """Remember that the first run was gone through here."""
    from . import __version__
    from .core import atomic_write

    atomic_write(marker(directory), json.dumps({"at": time.time(), "version": __version__}))


def needed(directory: Path) -> bool:
    """Whether the first run is still to do: it was not gone through here, and either no
    model was ever chosen, or the one chosen has its key in the shell's environment only (a
    session host started at login could not use it). A model list that does not read, or one
    emptied on purpose, is repaired where it is edited, not set up again."""
    directory = Path(directory)
    if marker(directory).is_file():
        return False
    try:
        selected = _selected(directory)
    except ValueError:
        return False
    if selected is None:
        return not (directory / "models.json").exists()
    return not _key_kept(directory, selected)


def kept_ready(directory: Path) -> bool:
    """Whether the chosen model works for a process that has only the files of `directory`."""
    try:
        selected = _selected(Path(directory))
    except ValueError:
        return False
    return selected is not None and _key_kept(Path(directory), selected)


def promotes_default(directory: Path, set_default: bool = True) -> bool:
    """Whether saving a source now writes the global default: when asked to (`set_default`), or
    when no ready default exists yet."""
    return bool(set_default) or not kept_ready(Path(directory))


def _selected(directory: Path) -> dict | None:
    from . import model_list

    return model_list.select(directory, native=True)


def _key_kept(directory: Path, selected: dict) -> bool:
    from .settings import Credentials

    provider = providers.PROVIDERS.get(selected["provider"])
    if provider is None or not providers.requires_key(provider.id):
        return True
    return bool(Credentials(directory, [provider.key_env]).secret(provider.key_env))


# What is here.

def found(directory: Path, wait: bool = True) -> dict:
    """The sources on this computer: {"agents", "keys", "local", "chosen"}. Keys themselves
    are never in it: only which are set, and where from. Without `wait` (a page's request),
    whether each agent is signed in is what was found last (None the first time), and it is
    found again behind the request."""
    from .settings import Credentials

    credentials = Credentials(Path(directory))
    credentials.load()
    keys = []
    for provider in providers.PROVIDERS.values():
        if provider.key_env and provider.id != "custom" and os.environ.get(provider.key_env):
            kept = bool(credentials.secret(provider.key_env))
            keys.append({"kind": "key", "provider": provider.id, "name": provider.name, "key_env": provider.key_env,
                         "kept": kept, "from": "the credentials file" if kept else "the environment",
                         "model": providers.DEFAULT["model"] if provider.id == providers.DEFAULT["provider"] else ""})
    return {"agents": agent_sources(wait=wait), "keys": keys, "local": _kept("local", local_models, wait, []),
            "chosen": chosen(Path(directory))}


def chosen(directory: Path) -> dict | None:
    """The model in use: {provider, model, name: its source's name, model_name: the model's
    own, efforts: the effort levels it has}, or None."""
    from . import model_list

    try:
        entry = model_list.select(directory, native=True)
    except ValueError:
        return None
    if entry is None:
        return None
    return {"provider": entry["provider"], "model": entry["model"], "name": source_name(entry["provider"]),
            "model_name": model_name(entry), "efforts": list(entry.get("efforts") or ())}


def source_name(provider: str, given=None) -> str:
    """What a source is called: the agent's or the provider's own name; an agent of the ACP
    Registry by the name the registry gives it (`given` where the caller has it)."""
    if providers.is_agent(provider):
        known = providers.AGENTS.get(provider.removeprefix("acp:"))
        if known:
            return known.name
        return str(given or "").strip() or _agent_names().get(provider) or provider.removeprefix("acp:")
    known = providers.PROVIDERS.get(provider)
    return known.name if known else str(provider)


def _agent_names() -> dict:
    """{provider: name} of the ACP agents connected here, as their package lists them."""
    names = {}
    try:
        from .extensions import modules

        for module in modules():
            for row in getattr(module, "agents", lambda: [])():
                if row.get("kind") == "acp" and row.get("name"):
                    names[row["id"]] = str(row["name"]).removeprefix("custom/")
    except (OSError, ValueError):
        pass
    return names


def model_name(entry: dict) -> str:
    """What a model of the list is called by itself, without its source. An agent's "default"
    is the model the agent itself is set to (it was kept before its models were asked for);
    an entry once named after its source says so instead of repeating the source."""
    name, model = str(entry.get("name") or ""), str(entry.get("model") or "")
    if providers.is_agent(entry.get("provider")) and model == "default" and \
            name in ("", "default", source_name(entry["provider"]), entry["provider"]):
        return "Default"
    return name or model


# What takes a second or two to find on this computer (an agent's own status command, a model
# server that does not answer), as it was found last: {key: (when, answer)}. A page's request
# is answered from it, and it is found again behind the request once it is old.
_FOUND = {}
_FINDING = set()
FOUND_SECONDS = 60.0


def _kept(key, find, wait: bool, default=None):
    """find(), kept for FOUND_SECONDS. Without `wait`: what was found last (`default` the
    first time), found again in the background when that is old."""
    import threading

    when, answer = _FOUND.get(key, (0.0, default))
    if time.time() - when <= FOUND_SECONDS:
        return answer

    def ask():
        try:
            _FOUND[key] = (time.time(), find())
        finally:
            _FINDING.discard(key)

    if wait:
        ask()
        return _FOUND[key][1]
    if key not in _FINDING:
        _FINDING.add(key)
        threading.Thread(target=ask, name="found-here", daemon=True).start()
    return answer


def _signed_in(path: str, agent, wait: bool) -> bool | None:
    return _kept(("signed", path), lambda: signed_in(path, agent), wait)


def agent_sources(wait: bool = True) -> list[dict]:
    """The agents that can be the model: the ones people use most (providers.AGENTS), each
    with whether its command line is on this computer (`installed`; `install` is how to get
    it) and whether it is signed in, then the ACP agents the user connected (a package's
    agents()). `standalone`: it needs no command line here: choosing it installs its adapter,
    and its user signs in through it (sign_in). What can be chosen as it is comes first."""
    rows = []
    for agent in providers.AGENTS.values():
        path = providers.which_agent(agent.executable)
        rows.append({"kind": "agent", "provider": f"acp:{agent.id}", "name": agent.name, "plan": agent.plan,
                     "installed": path is not None, "install": agent.install, "standalone": agent.standalone,
                     "signed_in": _signed_in(path, agent, wait) if path else None, "sign_in": agent.sign_in,
                     "model": "default"})
    listed = {row["provider"] for row in rows}
    try:
        from .extensions import modules

        for module in modules():
            for row in getattr(module, "agents", lambda: [])():
                if row.get("kind") == "acp" and row.get("installed") and row["id"] not in listed:
                    listed.add(row["id"])
                    rows.append({"kind": "agent", "provider": row["id"], "name": row.get("name") or row["id"],
                                 "plan": "", "installed": True, "install": "", "standalone": True,
                                 "signed_in": None, "sign_in": "", "model": "default"})
    except (OSError, ValueError):
        pass
    return sorted(rows, key=lambda row: (not usable(row), not row["installed"]))


def usable(source: dict) -> bool:
    """Whether a source of found() can be chosen as it is: an agent whose command line is
    here and not known to be signed out, or one that needs none (its adapter installs when
    it is chosen, and it is signed in to through it); a key or a local model always."""
    if source.get("kind") != "agent":
        return True
    if source.get("installed", True):
        return source.get("signed_in") is not False
    return bool(source.get("standalone"))


def more_agents() -> list[dict]:
    """The other agents of the ACP Registry that run on this computer, as sources: choosing
    one installs its pinned adapter (prepare_agent), and it answers under its own sign-in.
    The registry is read when it never was (that takes the network)."""
    from .host import connectors

    return [{"kind": "agent", "provider": row["id"], "name": row["name"], "plan": "", "installed": True, "install": "",
             "standalone": True, "signed_in": None, "sign_in": "", "model": "default"}
            for row in connectors.agents(registry=True)
            if row["state"] == "available" and row.get("runs_here", True)
            and row["id"].removeprefix("acp:") not in providers.AGENTS]


def signed_in(path: str, agent) -> bool | None:
    """Whether the agent's own command says it is signed in (its status command ends 0);
    None when it has no such command or does not answer: trying it tells."""
    if not agent.status:
        return None
    try:
        from harness.core.procs import hidden_window_kwargs

        ran = subprocess.run([path, *agent.status], capture_output=True, timeout=20, stdin=subprocess.DEVNULL,
                             **hidden_window_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    return ran.returncode == 0


def local_models() -> list[dict]:
    """The models an Ollama on this computer has pulled."""
    try:
        with urlopen("http://127.0.0.1:11434/api/tags", timeout=0.6) as answer:
            names = [row.get("name") for row in json.load(answer).get("models") or [] if row.get("name")]
    except (OSError, ValueError):
        return []
    return [{"kind": "local", "provider": "ollama", "name": "Ollama", "model": name} for name in names]


# What a source offers.

# {(provider, model): (when, answer)}: asking an agent takes a few seconds (it is started), a
# provider's catalog a request; an answer stands this long.
_OFFERED: dict = {}
OFFERED_SECONDS = 600.0
PROBE_IDLE_SECONDS = 180.0

import atexit
import threading


class _ProbeSlot:
    """One reusable warm ACP probe session per provider (serialized by lock, evicted on idle)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.adapter = None
        self.tmpdir = None
        self.factory = None
        self.fingerprint = None
        self.timer: threading.Timer | None = None

    def close(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        adapter, self.adapter = self.adapter, None
        tmpdir, self.tmpdir = self.tmpdir, None
        self.factory = None
        self.fingerprint = None
        if adapter is not None:
            try:
                adapter.close()
            except Exception:  # noqa: BLE001
                pass
        if tmpdir is not None:
            try:
                tmpdir.cleanup()
            except Exception:  # noqa: BLE001
                pass

    def alive(self, factory, fingerprint=None) -> bool:
        if self.adapter is None or self.factory is not factory:
            return False
        if fingerprint is not None and self.fingerprint != fingerprint:
            return False
        if getattr(self.adapter, "ended", False):
            return False
        peer = getattr(self.adapter, "peer", None)
        if peer is not None:
            if getattr(peer, "closed", False):
                return False
            proc = getattr(peer, "process", None)
            if proc is not None and proc.poll() is not None:
                return False
        return True

    def touch(self, provider: str) -> None:
        if self.timer is not None:
            self.timer.cancel()
        if PROBE_IDLE_SECONDS <= 0:
            return
        timer = threading.Timer(PROBE_IDLE_SECONDS, _evict_probe, args=(provider, self))
        timer.daemon = True
        timer.start()
        self.timer = timer


_PROBES: dict[str, _ProbeSlot] = {}
_PROBES_LOCK = threading.Lock()


def _probe_slot(provider: str) -> _ProbeSlot:
    with _PROBES_LOCK:
        slot = _PROBES.get(provider)
        if slot is None:
            slot = _ProbeSlot()
            _PROBES[provider] = slot
        return slot


def _evict_probe(provider: str, slot: _ProbeSlot) -> None:
    if not slot.lock.acquire(blocking=False):
        return
    try:
        slot.close()
    finally:
        slot.lock.release()


def close_probes(provider: str | None = None) -> None:
    """Close warm ACP probe session(s) cleanly (called at process exit and in tests)."""
    with _PROBES_LOCK:
        targets = [_PROBES[provider]] if (provider and provider in _PROBES) else list(_PROBES.values())
    for slot in targets:
        with slot.lock:
            slot.close()


atexit.register(close_probes)


_OFFERED_FINGERPRINTS: dict[str, object] = {}


def invalidate_offered(provider: str | None = None) -> None:
    """Clear cached model-catalog answers and close warm probe sessions for `provider`
    (or all providers when `provider` is None)."""
    if provider is None:
        _OFFERED.clear()
        _OFFERED_FINGERPRINTS.clear()
        close_probes(None)
        return
    for key in [k for k in list(_OFFERED) if k[0] == provider]:
        _OFFERED.pop(key, None)
    _OFFERED_FINGERPRINTS.pop(provider, None)
    close_probes(provider)


def _acp_adapter_fingerprint(provider: str):
    """Best-effort O(1) adapter fingerprint (installed manifest + resolved CLI binary)."""
    try:
        from .extensions import modules

        for module in modules():
            fn = getattr(module, "adapter_fingerprint", None)
            if callable(fn):
                return fn(provider)
    except Exception:  # noqa: BLE001
        pass
    return None


def _strip_zw(text: str) -> str:
    return text.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").replace("\ufeff", "").strip()


def _cache_offered(provider: str, model: str | None, answer: dict, *, fingerprint=None) -> None:
    now = time.time()
    _OFFERED[(provider, model or "")] = (now, answer)
    cur = answer.get("current")
    if (not model or model == "default") and isinstance(cur, str) and cur:
        _OFFERED[(provider, cur)] = (now, answer)
    if fingerprint is not None:
        _OFFERED_FINGERPRINTS[provider] = fingerprint


def offered(directory: Path, provider: str, model: str | None = None, log=None, *,
            base_url: str | None = None, key: str | None = None, refresh: bool = False) -> dict:
    """What the source `provider` offers: {"models": [{id, name, description?, efforts?,
    images?}], "current": the model it uses unless told (an agent's own setting; None for a
    provider), "efforts": the effort levels of `model` (of `current` without one)}.

    An agent is asked through ACP what it declares (it is made ready and started; no prompt
    is sent), its effort levels for the one model asked about, since they differ by model.
    A provider's catalog says each model's levels. Transient `base_url` / `key` bypass the
    in-memory cache so unsaved credentials never leak across requests. A ValueError or a
    Problem says why the source could not be asked."""
    transient_base = str(base_url or "").strip() or None
    transient_key = str(key or "").strip() or None
    transient = bool(transient_base or transient_key)
    cache_key = (provider, model or "")
    fingerprint = _acp_adapter_fingerprint(provider) if providers.is_agent(provider) else None
    stale_fp = (
        fingerprint is not None
        and provider in _OFFERED_FINGERPRINTS
        and _OFFERED_FINGERPRINTS[provider] != fingerprint
    )
    if not transient and not refresh and not stale_fp:
        kept = _OFFERED.get(cache_key)
        if kept and time.time() - kept[0] < OFFERED_SECONDS:
            return kept[1]
    if providers.is_agent(provider):
        prepare_agent(provider, log or (lambda message: None))
        fingerprint = _acp_adapter_fingerprint(provider)
        slot = _probe_slot(provider)
        with slot.lock:
            stale_fp = (
                fingerprint is not None
                and provider in _OFFERED_FINGERPRINTS
                and _OFFERED_FINGERPRINTS[provider] != fingerprint
            )
            if refresh or stale_fp:
                for k in [k for k in list(_OFFERED) if k[0] == provider]:
                    _OFFERED.pop(k, None)
                slot.close()
            else:
                kept = _OFFERED.get(cache_key)
                if kept and time.time() - kept[0] < OFFERED_SECONDS:
                    return kept[1]
            answer = _declared(provider, model, _slot=slot, _fingerprint=fingerprint)
            _cache_offered(provider, model, answer, fingerprint=fingerprint)
            return answer
    else:
        from .settings import Credentials

        known = providers.PROVIDERS.get(provider)
        if not transient_key and known is not None and known.key_env:
            Credentials(Path(directory), [known.key_env]).load()
        rows = providers.catalog(Path(directory), provider, base_url=transient_base, key=transient_key)
        row = next((item for item in rows if item["id"] == model), None)
        answer = {"models": rows, "current": None, "efforts": list((row or {}).get("efforts") or ())}
    if not transient:
        _cache_offered(provider, model, answer)
    return answer


def _acp_adapter_factory(provider: str):
    """Return the installed ACP `session_adapter` factory for `provider`, or None."""
    from .extensions import modules

    for module in modules():
        if getattr(module, "session_adapter", None) and any(
                agent["id"] == provider and agent["kind"] == "acp" and agent["installed"]
                for agent in getattr(module, "agents", lambda: [])()):
            return module.session_adapter
    return None


def _declared(provider: str, model: str | None, *, _slot: _ProbeSlot | None = None, _fingerprint=None) -> dict:
    """What an ACP agent declares in a session opened for the question (its config options:
    the models, and the thought levels of the model it is on). Reuses one warm probe session
    per provider so switching models only sends `session/set_config_option` (~100ms) instead of
    cold-spawning a new agent process every time (~5s)."""
    from tempfile import TemporaryDirectory

    factory = _acp_adapter_factory(provider)
    if factory is None:
        raise ValueError(f"{source_name(provider)} is not connected (the-harness agents add)")

    def flatten(option):
        rows = [choice for item in (option or {}).get("options", []) for choice in item.get("options", [item])]
        return [row for row in rows if isinstance(row, dict) and isinstance(row.get("value"), str) and row["value"]]

    def values(config, category):
        option = next((item for item in config if item.get("category") == category), {})
        return option, flatten(option)

    def is_bool_option(rows):
        vals = {r["value"].lower() for r in rows}
        return len(vals) == 2 and bool(vals & {"false", "off", "0", "disabled", "none"})

    def select_thought_option(config):
        candidates = [item for item in config if isinstance(item, dict) and item.get("category") == "thought_level"]
        if not candidates:
            return {}, []
        non_bool = [(item, flatten(item)) for item in candidates if not is_bool_option(flatten(item))]
        if non_bool:
            return non_bool[0]
        return {}, []

    def extract_model_options(config, primary_thought_id=None):
        out = []
        for item in config:
            if not isinstance(item, dict):
                continue
            cat = item.get("category")
            oid = str(item.get("id") or "").strip()
            if not oid or cat in ("mode", "model"):
                continue
            if cat == "thought_level" and oid == primary_thought_id:
                continue
            choices = [
                {"value": row["value"], "name": _strip_zw(str(row.get("name") or row["value"])) or row["value"],
                 **({"description": _strip_zw(str(row["description"]))} if row.get("description") else {})}
                for row in flatten(item)
            ]
            if not choices:
                continue
            cur = item.get("currentValue")
            out.append({
                "id": oid,
                "name": _strip_zw(str(item.get("name") or oid)) or oid,
                "category": str(cat or "model_config"),
                "type": str(item.get("type") or "select"),
                **({"default": str(cur)} if isinstance(cur, str) and cur else {}),
                **({"description": _strip_zw(str(item["description"]))} if item.get("description") else {}),
                "options": choices,
            })
        return out

    from . import model_list

    def _query_on_slot(slot: _ProbeSlot) -> dict:
        for attempt in range(2):
            reused = slot.alive(factory, _fingerprint)
            if not reused:
                slot.close()
                tmpdir = TemporaryDirectory(ignore_cleanup_errors=True)
                folder = Path(tmpdir.name)
                adapter = factory(provider, folder / "probe", cwd=folder, isolation=None, model=None, effort=None)
                try:
                    adapter.open("", ())
                except BaseException:
                    try:
                        adapter.close()
                    except Exception:  # noqa: BLE001
                        pass
                    tmpdir.cleanup()
                    raise
                slot.adapter = adapter
                slot.tmpdir = tmpdir
                slot.factory = factory
                slot.fingerprint = _fingerprint
            adapter = slot.adapter
            try:
                cfg = adapter.capabilities.get("config_options") or []
                option, rows = values(cfg, "model")
                current = option.get("currentValue") if isinstance(option.get("currentValue"), str) else None
                # "default" is how a model entry says "what the agent is set to" (nothing is set
                # then): an agent's own option of that value is one of its other models
                # under another name, and is left out.
                models = [{"id": row["value"], "name": _strip_zw(str(row.get("name") or row["value"])) or row["value"],
                           **({"description": _strip_zw(str(row["description"]))} if row.get("description") else {})}
                          for row in rows if row["value"] != "default"]
                wanted = model if model and model != "default" else None
                if wanted and not any(m["id"] == wanted for m in models):
                    parsed = model_list.parse_legacy_cursor_model(wanted)
                    if parsed and any(m["id"] == parsed[0] for m in models):
                        wanted = parsed[0]
                if wanted and wanted != current:
                    adapter.set_model(model=wanted)
                    cfg = adapter.capabilities.get("config_options") or []
                thought_opt, levels = select_thought_option(cfg)
                extra_options = extract_model_options(cfg, primary_thought_id=thought_opt.get("id"))
                slot.touch(provider)
                efforts = [row["value"] for row in levels if row["value"] != "default"]
                effort_labels = {
                    row["value"]: _strip_zw(str(row.get("name") or row["value"]))
                    for row in levels if row["value"] != "default" and row.get("name")
                }
                effort_default = thought_opt.get("currentValue") if isinstance(thought_opt.get("currentValue"), str) else None
                return {
                    "models": models,
                    "current": current,
                    "efforts": efforts,
                    **({"effort_default": effort_default} if effort_default and effort_default != "default" else {}),
                    **({"effort_labels": effort_labels} if effort_labels else {}),
                    "options": extra_options,
                }
            except (RuntimeError, OSError) as error:
                slot.close()
                if reused and attempt == 0:
                    continue
                raise ValueError(str(error)) from error
        raise ValueError(f"{source_name(provider)} probe failed")

    if _slot is not None:
        return _query_on_slot(_slot)
    slot = _probe_slot(provider)
    with slot.lock:
        return _query_on_slot(slot)


def _describe_from_found(entry: dict, found: dict) -> dict:
    model = entry["model"]
    if providers.is_agent(entry["provider"]) and model == "default" and found.get("current"):
        model = found["current"]
    row = next((item for item in found["models"] if item["id"] == model), None)
    if row is None and providers.is_agent(entry["provider"]):
        from . import model_list
        parsed = model_list.parse_legacy_cursor_model(model)
        if parsed:
            row = next((item for item in found["models"] if item["id"] == parsed[0]), None)
            if row is not None:
                model = parsed[0]
    if row is None:
        return dict(entry)
    is_ag = providers.is_agent(entry["provider"])
    efforts = found["efforts"] if is_ag else list(row.get("efforts") or ())
    options = list(found.get("options") or ()) if is_ag else []
    effort_labels = dict(found.get("effort_labels") or {}) if is_ag else {}
    raw_default = found.get("effort_default") if is_ag else row.get("effort_default")
    effort_default = raw_default if (
        is_ag or (isinstance(raw_default, str) and raw_default and raw_default != "default" and raw_default in efforts)
    ) else None
    # a gateway names a model with its maker in front ("DeepSeek: DeepSeek V4.1 Flash"): the model's own name
    maker, _, name = str(row["name"]).partition(": ")
    name = name if name and len(maker) <= 24 and "/" not in maker else str(row["name"])
    return {**entry, "model": model, "name": name, "efforts": efforts,
            **({"effort_default": effort_default} if effort_default else {}),
            **({"effort_labels": effort_labels} if effort_labels else {}),
            **({"options": options} if options else {}),
            **({"images": row["images"]} if isinstance(row.get("images"), bool) else {}),
            **({"context_window": int(row["context_window"])}
               if isinstance(row.get("context_window"), (int, float))
               and not isinstance(row.get("context_window"), bool)
               and int(row["context_window"]) > 0 else {})}


def cached_described(entry: dict) -> dict | None:
    """Return a described entry immediately from the in-memory `_OFFERED` cache if fresh,
    without spawning or waiting on any external agent."""
    key = (entry["provider"], entry.get("model") or "")
    kept = _OFFERED.get(key)
    if kept and time.time() - kept[0] < OFFERED_SECONDS:
        return _describe_from_found(entry, kept[1])
    return None


def described(directory: Path, entry: dict, log=None) -> dict:
    """`entry` ({provider, model, base_url}) as its source describes it: the model by its
    own name with its effort levels (and whether it reads images, where the source says).
    An agent's "default" becomes the model the agent is set to, so that the list names a
    model and not the agent. Unchanged when the source cannot be asked now."""
    try:
        found = offered(directory, entry["provider"], entry["model"], log)
    except Exception:  # noqa: BLE001 - the entry works without its description
        known = providers.PROVIDERS.get(entry["provider"])
        if known is None:
            return dict(entry)
        # the provider could not be asked now: the levels its API tells apart, at least
        from .runtime.decision.model import effort_levels

        levels = effort_levels(known.backend, entry.get("base_url") or known.base_url, entry["model"])
        return {**entry, **({"efforts": levels} if levels else {})}
    return _describe_from_found(entry, found)


# One real call.

def entry_of(choice: dict) -> dict:
    """{provider, model, base_url} of a choice, checked; the adapter's own default model
    for an agent that names none."""
    provider = str(choice.get("provider") or "")
    if providers.is_agent(provider):
        return {"provider": provider, "model": str(choice.get("model") or "default"), "base_url": None}
    return providers.check({"provider": provider, "model": choice.get("model"), "base_url": choice.get("base_url")})


def tryout(directory: Path, choice: dict, key: str | None = None, log=None) -> dict:
    """Ask the chosen model for one word, as a conversation would, or connect to the chosen
    agent: {"seconds", "reply"}.
    A Problem says why it did not answer and what to do. `key` is one just typed; else
    the one found for the provider is used. Nothing is kept (choose keeps)."""
    from . import settings as app_settings
    from .runtime.decision.model import ChatModel
    from .settings import Credentials

    log = log or (lambda message: None)
    entry = entry_of(choice)
    name = source_name(entry["provider"], choice.get("name"))
    provider = providers.PROVIDERS.get(entry["provider"])
    previous = None
    if providers.is_agent(entry["provider"]):
        # An agent is connected to, not asked: a session of its own says it is ready.
        prepare_agent(entry["provider"], log)
        log(f"connecting to {name}")
        started = time.monotonic()
        try:
            found = _declared(entry["provider"], entry["model"])
            wanted = entry["model"]
            if wanted and wanted != "default" and found.get("models"):
                from . import model_list

                ids = {row["id"] for row in found["models"]}
                parsed = model_list.parse_legacy_cursor_model(wanted)
                base = parsed[0] if parsed else wanted
                if base not in ids and model_list.resolve_acp_model_choice(base, found["models"]) is None:
                    raise ValueError(f"{name} offers no model {wanted!r}: choose one of {', '.join(sorted(ids))}")
            _cache_offered(entry["provider"], wanted, found)
        except Problem:
            raise
        except Exception as error:  # noqa: BLE001 - whatever the probe raised is explained
            raise refused(entry, name, error) from None
        return {"seconds": round(time.monotonic() - started, 1), "reply": "ok"}
    if provider is not None and provider.key_env:
        Credentials(Path(directory), [provider.key_env]).load()
        key = (key or "").strip() or os.environ.get(provider.key_env) or ""
        if providers.requires_key(provider.id) and not key:
            raise Problem(f"{name} needs a key", "paste the key, or pick another source", code="no_key")
        previous = os.environ.get(provider.key_env)
        if key:
            os.environ[provider.key_env] = key
    try:
        model_cfg = app_settings.Settings(Path(directory)).get().get("model") or {}
    except (OSError, ValueError):
        model_cfg = {}
    probe_advanced = {"stream": model_cfg["stream"]} if type(model_cfg.get("stream")) is bool else None
    probe_entry = {**entry, **({"stream": choice["stream"]} if type(choice.get("stream")) is bool else {})}
    role = {**providers.model_role(probe_entry, probe_advanced), "max_output_tokens": 256, "retries": 0, "timeout_seconds": 90.0}
    log(f"asking {name} for one word")
    started = time.monotonic()
    model = None
    try:
        model = ChatModel(role)
        reply = model.complete(TRY_SYSTEM, TRY_MESSAGE)
    except Problem:
        raise
    except Exception as error:  # noqa: BLE001 - whatever the transport raised is explained
        raise refused(entry, name, error) from None
    finally:
        if model is not None:
            try:
                model.close()
            except Exception:  # noqa: BLE001 - the answer, or its failure, is what counts
                pass
        if provider is not None and provider.key_env:
            # As it was: a key that was only tried stays nowhere (choose keeps one that works).
            if previous is None:
                os.environ.pop(provider.key_env, None)
            else:
                os.environ[provider.key_env] = previous
    return {"seconds": round(time.monotonic() - started, 1), "reply": (reply.text or "").strip()[:80]}


def prepare_agent(provider: str, log) -> None:
    """Have what an ACP agent needs: the package that speaks ACP (installed on
    first use, as packages.auto_install says) and the agent's adapter from the ACP Registry."""
    from .extensions import first, require

    identifier = provider.removeprefix("acp:")
    known = providers.AGENTS.get(identifier)
    if known is not None and not known.standalone and providers.which_agent(known.executable) is None:
        # its adapter goes through the agent's own command line and sign-in on this computer
        raise Problem(f"{known.name} is not installed on this computer", known.setup, code="agent_missing")
    if first("conversation_runner") is None:
        log("installing the package that connects agents (external-agents)")
    try:
        require("conversation_runner", "commands", "agents")
        ready = first("agent_ready")
        if ready is None:
            # The package is one from before agents were installed on first use: it would be
            # started without its adapter, and say something of its own that helps nobody.
            raise Problem("the package that connects agents (external-agents) is older than this version of "
                          "The Harness", "the-harness install --update external-agents, then start The Harness again",
                          code="package_old")
        ready(provider, log)
    except Problem:
        raise
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        raise Problem(f"{source_name(provider)} could not be connected: {error}",
                      "the-harness agents list shows the agents here, the-harness agents list --registry the ones that can be added", code="agent_unavailable") from None


def refused(entry: dict, name: str, error: Exception) -> Problem:
    """Why the try did not answer, with what to do: told apart by what the provider or the
    agent said."""
    text = " ".join(str(error).split())
    low = text.lower()
    if providers.is_agent(entry["provider"]):
        known = providers.AGENTS.get(entry["provider"].removeprefix("acp:"))
        if any(word in low for word in ("auth", "log in", "login", "sign in", "signed in", "credential", "401")):
            # one whose command line is here is signed in to with that; any other through the agent itself
            here = known is not None and providers.which_agent(known.executable) is not None
            return Problem(f"{name} is not signed in",
                           (known.sign_in if here else
                            f"sign in to it (the-harness agents login {entry['provider'].removeprefix('acp:')})") + ", then try again",
                           code="not_signed_in")
        if any(word in low for word in ("limit", "quota", "429", "usage")):
            return Problem(f"{name} has reached its plan's limit ({text[:200]})",
                           "wait until it resets, or pick another source", code="plan_limit")
        return Problem(f"{name} did not answer: {text[:300]}",
                       "run it once by itself to see that it works, then try again", code="agent_failed")
    from .runtime.decision.model import is_context_overflow

    if is_context_overflow(text):
        return Problem(
            f"{name} rejected the request: context window exceeded ({text[:220]})",
            "run /compact to summarize earlier history, or start a new chat",
            code="context_too_long",
        )
    if "http 401" in low or "http 403" in low or "unauthorized" in low or "invalid api key" in low:
        return Problem(f"{name} refused the key", "check that the key is complete and belongs to this provider",
                       code="key_refused")
    if "http 402" in low or "insufficient" in low or "credit" in low or "balance" in low:
        return Problem(f"{name} says the account has no credit left", "add credit, or pick another source",
                       code="no_credit")
    if "http 404" in low or "not a valid model" in low or "no endpoints" in low or "model_not_found" in low:
        return Problem(f"{name} has no model called {entry['model']}", "pick a model from its list", code="no_model")
    if "http 429" in low:
        return Problem(f"{name} is limiting requests right now", "try again in a minute", code="rate_limited")
    if "request failed" in low or "timed out" in low or "connection" in low or "getaddrinfo" in low:
        where = entry.get("base_url") or (providers.PROVIDERS[entry["provider"]].base_url
                                         if entry["provider"] in providers.PROVIDERS else "") or name
        return Problem(f"no connection to {where}", "check the network (and the address, for an endpoint of your own)",
                       code="network")
    return Problem(f"{name} did not answer: {text[:300]}", "check the model name and the key", code="model_failed")


# Signing in to an agent through the agent itself.

def sign_in(provider: str, method: str | None = None, log=None):
    """Sign in to the agent `provider` through the ways it offers over ACP, as Zed shows an
    agent's authentication methods: no command line of it is needed here, and nothing of the
    sign-in is read or kept (the agent keeps its own). Without `method`: the ways,
    [{id, name, description}] ([] when it offers none: it is signed in to with its own
    command). With `method`: that one now; the agent opens what it needs (a page in the
    browser) and this returns when its user is through: {"signed_in": True, "method"}.
    A Problem says why it could not be done."""
    from .extensions import first

    name = source_name(provider)
    prepare_agent(provider, log or (lambda message: None))
    hook = first("agent_sign_in")
    if hook is None:
        if method is None:
            return []
        raise Problem("the package that connects agents (external-agents) is older than this version of The Harness",
                      "the-harness install --update external-agents, then start The Harness again", code="package_old")
    try:
        return hook(provider, method)
    except Problem:
        raise
    except (ValueError, RuntimeError, OSError, TimeoutError) as error:
        raise Problem(f"{name} was not signed in to: {error}",
                      "start the sign-in again and go through the page it opens, or sign in with the agent's own command",
                      code="sign_in_failed") from None
    finally:
        if method is not None:  # what it offers is asked again once it is signed in to
            for key in [key for key in _OFFERED if key[0] == provider]:
                _OFFERED.pop(key, None)


def sign_in_offer(provider, problem) -> dict:
    """{"sign_in": the ways an agent that answered "not signed in" offers to sign in through
    it}, for a frontend to offer in place; {} for any other failure, or when it offers none."""
    if getattr(problem, "code", None) != "not_signed_in" or not providers.is_agent(provider):
        return {}
    try:
        ways = sign_in(provider)
    except Exception:  # noqa: BLE001 - the failure is told without the offer
        return {}
    return {"sign_in": ways} if ways else {}


# Keeping it.

def choose(directory: Path, choice: dict, key: str | None = None, log=None, *, set_default: bool = True) -> dict:
    """Save the chosen model: its entry in the model list (enabled), its key in the credentials
    file (a key typed now, or the one found in the environment), and — when `set_default` is True
    or no ready global default exists yet — `[model]` of config.toml. The entry is kept as its
    source describes the model (described): by the model's name, with its effort levels; an agent
    chosen without a model keeps the one it is set to. Returns the entry."""
    from . import model_list
    from .settings import Credentials

    directory = Path(directory)
    should_set_default = promotes_default(directory, set_default)
    entry = entry_of(choice)
    provider = providers.PROVIDERS.get(entry["provider"])
    if provider is not None and provider.key_env:
        credentials = Credentials(directory, [provider.key_env])
        credentials.load()
        value = (key or "").strip() or os.environ.get(provider.key_env) or ""
        if value and credentials.secret(provider.key_env) != value:
            credentials.save(value, provider.key_env)
    kept = described(directory, entry, log)
    saved = model_list.models(directory, {"action": "save", **kept})
    entry = {name: kept[name] for name in ("provider", "model", "base_url")}
    wanted = model_list.entry(entry)["id"]
    if any(row["id"] == wanted and not row.get("enabled", True) for row in saved):
        saved = model_list.models(directory, {"action": "enable", "id": wanted, "enabled": True})
    if should_set_default:
        providers.save(directory, entry)
    return next(row for row in saved if row["id"] == wanted)


def next_steps() -> list[str]:
    """What is shown right after the first run: where the commands are, as Claude Code's
    first screen does, and nothing that explains the product."""
    return ["/help for commands · /model to change the model"]
