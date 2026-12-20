"""Host bounded natural-language tasks for CLI, Python and package frontends.

The host owns execution configuration, workers, run records and resource cleanup.
Each task has its own budget and working state. Persistent identities, conversation
history and personal memory are supplied by the optional agent package through the
public task API; this module neither loads nor imports that package.

POST /api/tasks starts a task with an optional explicit library and budget. Existing
run/session routes expose its evidence, steering and approvals. Workspace providers
own target selection and environment-specific behavior. The generic package/model
settings routes retain their /api/app prefix for existing frontend clients.
"""

from http import HTTPStatus
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import time
import tomllib

from .. import access as access_mod, providers
from ..core import episodes as runs
from ..space.environment import SpaceEnvironment
from ..packages import MissingPackage, Packages, RegistryError, activate, addons, describe
from ..paths import ROOT, data
from ..problems import Problem
from harness.runtime.task.delegation import Agents, Place
from harness.runtime.task.environments import Place as Attaching
from ..settings import ChoiceRequired, Credentials, Settings
from .http import Handler, Server
from .sessions import title as session_title

CONVERSATION = ROOT / "configs" / "assistant.toml"
# What one conversation may set for itself (agent.runtime keys): harness run "task" --physical,
# --window-details, --think; and `learn`, a conversation that learns its environment for live
# minutes (true: learning.active_minutes) instead of doing a task (runtime/learning/active.py).
# `agents`: sub-agents on in this conversation whatever session.agents says.
# `identity`: the agent identity whose conversation it is (its id; the agent package's);
# `account`: the folder of the spending account its model calls are charged to (spending.py).
RUN_KEYS = ("physical", "privacy", "granted", "think_while_acting", "think_interval", "learn", "managed_workspace", "agents",
            "instructions", "identity", "account", "lazy_kernel")
# Those of them that apply to an agent that works on its own (start_agent).
AGENT_KEYS = ("physical", "privacy", "identity", "account", "lazy_kernel")
# The keys of a conversation profile's file (profiles()).
PROFILE_KEYS = {
    "description": "one line: what conversations of this profile are for",
    "skills": "optional skills these conversations have on top of the assistant's; conversations of other "
              "profiles (or none) do not have them",
    "prompt": "a file (relative to the profile's) whose text is added to the system prompt",
}
# What the agent is told when the user gives the computer back (the page shows it as a note).
HANDBACK = "I took over the computer for a moment and have handed it back. Look at the screen again before you go on."


class TaskHost:
    """The app's state: its data directory, the model key, this computer's worker and
    the conversations it started."""

    def __init__(self, directory: Path | None = None, *, chat=None, verifier=None):
        self.directory = Path(directory or data()).expanduser().resolve()
        # Models in place of the configured ones (tests).
        self._models = {"chat": chat, "verifier": verifier}
        self.conversations_dir = self.directory / "conversations"
        self.conversations_dir.mkdir(parents=True, exist_ok=True)
        self.credentials = Credentials(self.directory)
        self.credentials.load()
        self.settings = Settings(self.directory)
        # The skills of the user's packages load beside the built-in ones, here and in kernels;
        # first, as the settings a package adds are checked by its own code.
        self.packages = activate(Packages(self.directory))
        self.prune()
        # Where conversations run: a package's, made when first asked for.
        self._workspaces = None
        self.starting = {}
        # Brings the chat's browser window to the front (the app package's focus, set by run()).
        self.focus_chat = None
        self._threads = {}
        # The workspace kind of each conversation started here.
        self._kinds = {}
        # One reclaim at a time: conversations waiting for a workspace pick together.
        self._reclaiming = threading.Lock()
        self._resident_runs = {}
        self._resident_runs_lock = threading.Lock()
        self._external_start_lock = threading.Lock()
        from ..services.mcp import Resources
        self._mcp_resources = Resources()

    def llm(self) -> dict:
        """The model the user chose, and whether its provider's key is there."""
        from .. import model_list

        try:
            chosen = model_list.select(self.directory, native=True)
        except model_list.SelectionError as error:
            return {"provider": None, "model": None, "base_url": None, "key_env": None,
                    "key": {"set": False, "source": None}, "ready": False,
                    "detail": str(error), "selection_error": True}
        settings = chosen if chosen is not None else providers.load(self.directory)
        provider = providers.PROVIDERS.get(settings["provider"])
        key_env = provider.key_env if provider else None
        key = self.credentials.status(key_env) if key_env else {"set": True, "source": None}
        extras = {}
        if hasattr(self, "settings"):
            try:
                model_settings = self.settings.get().get("model") or {}
            except Exception:
                model_settings = {}
            effort = str(model_settings.get("reasoning_effort") or "default").strip() or "default"
            m_opts = model_list.filter_model_options(settings, model_settings.get("model_options"))
            extras = {"effort": effort, "model_options": m_opts or None}
        return {**self._named(settings), "key_env": key_env, "key": key, **extras,
                "ready": chosen is not None and (key["set"] or not providers.requires_key(settings["provider"]))}

    @staticmethod
    def _named(row: dict) -> dict:
        """A model of the list with what it is called: `source` (whose account it runs
        under: the agent's or the provider's name) and `model_name` (the model's own)."""
        from .. import onboarding

        return {**row, "source": onboarding.source_name(row["provider"]), "model_name": onboarding.model_name(row)}

    # Seconds the workspaces' availability (a scan of displays, browsers, folders) is kept;
    # an older one is given at once and refreshed in the background.
    STATUS_SECONDS = 30.0

    def status(self) -> dict:
        from .. import channel

        return {"llm": self.llm(), "providers": providers.described(), "product": channel.product(),
                "channel": channel.name(), **self._workspace_status()}

    def _workspace_status(self) -> dict:
        import threading

        def scan():
            workspaces = self.available_workspaces()
            found = {"workspaces": workspaces.status(), **workspaces.presentation()}
            self._status_cache = (time.monotonic(), found)
            return found

        cached = getattr(self, "_status_cache", None)
        if cached is None:
            return scan()
        if time.monotonic() - cached[0] > self.STATUS_SECONDS and not getattr(self, "_status_busy", False):
            self._status_busy = True

            def refresh():
                try:
                    scan()
                finally:
                    self._status_busy = False
            threading.Thread(target=refresh, name="workspace-status", daemon=True).start()
        return cached[1]

    def conversations(self, server) -> list[dict]:
        from .listing import conversations

        return conversations(server)

    def available_workspaces(self):
        """The workspaces a package of this process gives (harness/extensions.py), or None."""
        if self._workspaces is None:
            from .workspaces import Workspaces
            self._workspaces = Workspaces(self.directory, self.settings)
        return self._workspaces

    @property
    def workspaces(self):
        """Workspace providers from installed packages."""
        return self.available_workspaces()

    def kind(self, workspace: str | None = None, text: str | None = None) -> str:
        """The workspace kind a new conversation takes: `workspace` ("auto": the one its task
        in words asks for), else the kind a package preselects."""
        return self.workspaces.kind(workspace, text)

    def environments(self, model_entry: str | None = None) -> dict:
        """What a new conversation may work in, for a frontend's choice: {"options": each
        kind the core and the installed packages give ({"value", "label", "about"} and its
        "folder", "views" and "physical" flags), "selected": what the choice highlights (the
        last conversation's, else what a package preselects, else None),
        "folder": the last project folder, "setting": session.environment}. An environment
        with a screen carries a `note` when the model (`model_entry`, default the chosen
        one) reads no images: the user is told before they choose."""
        options = self.workspaces.environments()
        have = {row["value"] for row in options}
        options += [row for row in self.installable_environments() if row["value"] not in have]
        note = self.reads_no_images(model_entry)
        if note:
            options = [{**row, "note": note} if row.get("views") else row for row in options]
        kinds = [row["value"] for row in options]
        last = self.settings.remembered("session", "last_environment")
        if last not in kinds:
            # What a package preselects for its own kinds (a setting of the package's).
            last = self.workspaces.preselected()
        return {"options": options, "selected": last if last in kinds else None,
                "folder": self.settings.remembered("session", "last_folder") or None,
                "setting": self.settings.get()["session"]["environment"]}

    def installable_environments(self) -> list[dict]:
        """What a new installation can choose before any environment package is installed:
        the environments of the registry's packages, as rows of the choice ({"value",
        "label", "about", "package"}); choosing one installs its package as
        packages.auto_install says. None when that is off, when the registry cannot be read
        (asked again after ten minutes), or once a package gives an environment: from then
        on the choice lists what is installed, and naming another one still installs it."""
        if self.packages.auto_install() == "off" or self.workspaces.providers():
            return []
        if time.monotonic() < getattr(self, "_registry_unread_until", 0):
            return []
        try:
            rows = self.packages.registry.search()
        except (RegistryError, OSError, ValueError):
            self._registry_unread_until = time.monotonic() + 600
            return []
        installed = {row["name"] for row in self.packages.installed()}
        found = {}
        for row in rows:
            if row["name"] in installed:
                continue
            for kind in row.get("provides", {}).get("workspaces", []):
                found.setdefault(kind, {"value": kind, "label": kind.replace("-", " ").capitalize(),
                                        "about": f"{row['summary']} (installs the package {row['name']})",
                                        "package": row["name"]})
        # In the order the registry lists the packages and each package lists its workspaces.
        return list(found.values())

    def install_environment(self, workspace: str) -> bool:
        """Install the registry's package of an environment no installed package gives
        (packages.auto_install); False when there is none or it is not to be installed."""
        try:
            self.packages.ensure("workspaces", workspace, log=lambda message: None)
        except (MissingPackage, RegistryError, OSError):
            return False
        return workspace in self.workspaces.kinds()

    def reads_no_images(self, model_entry: str | None = None) -> str:
        """What to say beside an environment with a screen when the model reads no images
        (its entry of the model list); empty when it reads them."""
        from .. import model_list

        try:
            row = next((item for item in self.models() if item["id"] == model_entry), None) if model_entry else None
            choice = row or providers.load(self.directory)
            if (row.get("images") is not False) if row else model_list.reads_images(self.directory, choice):
                return ""
        except (ValueError, OSError):
            return ""
        vision = self.settings.get()["model"].get("vision")
        name = choice.get("model") or "the model"
        return (f"{name} reads no images: {vision} describes what it looks at" if vision else
                f"needs a model that reads images: {name} reads none, so no picture is sent and it works "
                "from text only")

    def environment(self, workspace=None, folder=None, *, last=False, model_entry=None) -> tuple:
        """Where a new conversation works, as (kind, folder): the `workspace` it names; a
        `folder` alone names a project; with neither, session.environment decides: a fixed
        kind, `last` (the last conversation's choice; `last=True` asks for that whatever the
        setting says: a frontend with no way to ask or to name one), or `ask`, which raises
        ChoiceRequired with the choice for the frontend to put to the user. Nothing is ever
        chosen for the user."""
        offered = self.environments(model_entry)
        by = {row["value"]: row for row in offered["options"]}
        if workspace in (None, "auto") and folder is not None:
            if any(provider.accepts({"folder": folder}) for provider in self.workspaces.providers()):
                workspace = self.workspaces.kind(None, None, binding={"folder": folder})
            else:
                # No installed package takes a folder: a folder alone names a project.
                workspace = "project"
        if workspace in (None, "auto"):
            setting = "last" if last else offered["setting"]
            if setting == "last" and offered["selected"]:
                workspace = offered["selected"]
            elif setting not in ("ask", "last"):
                if setting not in by:
                    raise ValueError(f"session.environment is {setting!r}, which no installed package provides; "
                                     f"it is ask, last or one of {', '.join(by)}")
                workspace = setting
            else:
                names = ", ".join(by)
                raise ChoiceRequired({
                    "section": "session", "key": "environment", "per_conversation": True,
                    "title": "Where should Harness work?", "selected": offered["selected"],
                    "folder": offered["folder"],
                    "options": [{**row, "label": (f"{row['label']} — {row['about']}" if row.get("about") else
                                                  row["label"]) + (f" ({row['note']})" if row.get("note") else ""),
                                 "name": row["label"]} for row in offered["options"]],
                    "message": "Choose where this conversation works: --workspace KIND (workspace=KIND in Python), "
                               f"one of {names}; or set session.environment to last or to one of them"})
            if by.get(workspace, {}).get("folder") and folder is None:
                folder = offered["folder"]
        # An environment of a package that is not installed yet: installed the first time.
        if (workspace not in by or by[workspace].get("package")) and self.install_environment(workspace):
            offered = self.environments(model_entry)
            by = {row["value"]: row for row in offered["options"]}
        if workspace not in by or by[workspace].get("package"):
            raise ValueError(f"no installed package provides workspace {workspace!r}; there are "
                             f"{', '.join(kind for kind, row in by.items() if not row.get('package'))}"
                             + "".join(f"; {problem}" for problem in self.workspaces.problems.values()))
        kind = self.workspaces.kind(workspace)
        if by[workspace].get("folder") and not folder:
            raise ValueError(f"a {kind} conversation works in one folder: name it with --folder PATH (folder=PATH)")
        return kind, folder

    def models(self, change=None):
        from .. import model_list

        return model_list.models(self.directory, change)

    def set_model(self, body: dict) -> dict:
        """Choose or add a model source: an agent signed in here, a provider with its key, or a
        model on this computer. It is asked for one word first (onboarding.tryout) and kept
        only when it answers; {"ok": False, "detail", "fix"} says why it did not. When
        `set_default` is False and a ready global default already exists, the source is saved
        without overwriting the global default. `default_updated` says whether this request
        wrote the global default; `is_default` only says the saved entry matches it."""
        from .. import model_list, onboarding
        from ..problems import explain

        raw_set_default = body.get("set_default", True)
        if raw_set_default is None:
            set_default = True
        elif isinstance(raw_set_default, bool):
            set_default = raw_set_default
        else:
            return {"ok": False, "detail": "Invalid set_default value", "fix": "Pass a boolean."}

        key = str(body.get("key") or "").strip() or None
        try:
            tried = onboarding.tryout(self.directory, body, key)
        except Exception as error:  # noqa: BLE001 - whatever the try raised is the answer
            problem = explain(error)
            return {"ok": False, "detail": problem.reason, "fix": problem.fix, "code": problem.code,
                    **onboarding.sign_in_offer(body.get("provider"), problem)}
        default_updated = onboarding.promotes_default(self.directory, set_default)
        entry = onboarding.choose(self.directory, body, key, set_default=set_default)
        self.credentials.load()
        try:
            current = providers.load(self.directory)
            is_default = model_list.entry(current)["id"] == entry["id"]
        except (ValueError, OSError):
            is_default = False
        return {"ok": True, "detail": f"answered in {tried['seconds']} s", "seconds": tried["seconds"],
                "is_default": is_default, "default_updated": default_updated, **self._named(entry)}

    def config(self, model=None, kind=None, profile=None, *, choice=None, effort=None, model_options=None,
               agents=None, environments: bool = True, resident: bool = False, include_mcp: bool = True,
               access_policy: dict | None = None):
        """The configuration (TaskConfig) of an assistant conversation with the user's model (or
        `model`, another id of the same provider) and settings, in a workspace of `kind`
        (default: the kind a package preselects), of a package's `profile` (profiles()); its endpoint is
        set when the workspace runs."""
        from ..bench import bench_specs, declares_channels
        from ..extensions import hosts
        from ..config.agent import overridden_agent, task_config
        from ..services.placement import load_deploy

        values = self.settings.get()
        kind = self.kind(kind)
        from .. import model_list

        try:
            current = providers.load(self.directory)
        except model_list.SelectionError:
            if choice is None:
                raise
            current = {}
        explicit_choice = choice is not None
        choice = choice if choice is not None else model_list.select(self.directory, native=True)
        if choice is None:
            raise ValueError("add an enabled Harness model in Settings")
        advanced = dict(values["model"])
        if explicit_choice:
            advanced["reasoning_effort"] = "default" if effort in ("", "default") else effort
        elif effort is not None:
            advanced["reasoning_effort"] = "default" if effort in ("", "default") else effort
        if model_options is not None:
            clean_opts = dict(model_options) if isinstance(model_options, dict) else {}
            if clean_opts:
                advanced["model_options"] = clean_opts
            else:
                advanced.pop("model_options", None)
        elif not explicit_choice:
            raw_opts = advanced.get("model_options")
            filtered = model_list.filter_model_options(choice, raw_opts) if raw_opts else {}
            if filtered:
                advanced["model_options"] = filtered
            else:
                advanced.pop("model_options", None)
        else:
            advanced.pop("model_options", None)
        if any(choice.get(key) != current.get(key) for key in ("provider", "base_url")):
            advanced = dict(advanced)
            advanced.pop("checker", None)
            advanced.pop("vision", None)
        if model:
            choice = {**choice, "model": str(model)}
        # A model the list says reads no images is sent none (its role's `images`).
        try:
            if not model_list.reads_images(self.directory, choice):
                advanced = {**advanced, "images": False}
        except (ValueError, OSError):
            pass
        path = providers.model_file(choice, self.directory, advanced)
        policy = access_mod.normalize_access(access_policy) if isinstance(access_policy, dict) else None
        tree = self.conversation_tree(values, kind)
        skills = self.skills_on(values, kind, profile, agents=agents, environments=environments,
                                access_policy=policy)
        embodiment = bench_specs()[tree["bench"]].kind
        embodiment_config = tree.setdefault("overrides", {}).setdefault("agent", {}).setdefault(embodiment, {})
        embodiment_config["skills"] = {**embodiment_config.get("skills", {}), "enable": skills["enable"]}
        if resident:
            disabled = list(embodiment_config["skills"].get("disable") or ())
            for legacy_skill in ("learning", "memory"):
                if legacy_skill not in disabled:
                    disabled.append(legacy_skill)
            embodiment_config["skills"]["disable"] = disabled
            embodiment_config["runtime"] = {**embodiment_config.get("runtime", {}), "resident": True}
        # What waits for the user in this conversation (its lock records it; the conversation's
        # confirmation follows it, confirmation_policy).
        # A conversation a user starts is not isolated: its programs run on the machine as the
        # user, under the user's approvals (runtime/safety/permissions.py).
        search_provider = str((values.get("search") or {}).get("provider") or "auto").strip().lower()
        if policy is not None and not access_mod.allows_capability(policy, "web_search"):
            search_provider = "off"
        search_runtime = ({"search": None} if search_provider == "off"
                          else {} if "search" in embodiment_config.get("runtime", {})
                          else {"search": {"provider": search_provider}})
        extra_policy_rt = {}
        if policy is not None:
            extra_policy_rt["access"] = policy
            if not access_mod.allows_capability(policy, "desktop"):
                extra_policy_rt["physical"] = {"level": "never"}
        embodiment_config["runtime"] = {**embodiment_config.get("runtime", {}), **search_runtime, **extra_policy_rt,
                                        "isolation": False,
                                        "approvals": {key: values["approvals"][key] for key in ("ask", "programs", "rules")}}
        # The skills the user installed: the prompt's installed section (runtime/decision/prompts.py).
        if skills["installed"]:
            embodiment_config["runtime"] = {**embodiment_config.get("runtime", {}), "installed_skills": skills["installed"]}
        if skills["agent"]:
            embodiment_config["runtime"] = {
                **embodiment_config.get("runtime", {}),
                "agent_skills": addons.agent_skill_options(self.packages, skills["agent"], data_dir=self.directory),
            }
        # No implicit cross-task knowledge. A caller can explicitly bind a learning library.
        embodiment_config["runtime"] = {**embodiment_config.get("runtime", {}), "library": None}
        # The user's and the project's instruction files (instructions.py): a conversation a user
        # starts reads them; an experiment or a benchmark, whose config has none of this, does not.
        embodiment_config["runtime"] = {**embodiment_config.get("runtime", {}),
                                        "instructions": dict(values["instructions"])}
        servers = self.mcp_servers() if include_mcp else {}
        if policy is not None and servers:
            servers = {
                name: info for name, info in servers.items()
                if access_mod.allows_item(policy, "mcp", name)
            }
        if servers:
            # The MCP servers a package connects (the app's connectors, through its gateway).
            embodiment_config["skills"]["enable"] = [*embodiment_config["skills"]["enable"], "mcp"]
            embodiment_config["runtime"] = {**embodiment_config.get("runtime", {}), "mcp": servers}
        spec = bench_specs()[tree["bench"]]
        agent = overridden_agent(tree.get("overrides", {}), model=str(path), deploy=load_deploy(None),
                                 embodiment=spec.kind, channels=declares_channels(spec),
                                 package_paths=[spec.path, *profile_paths().get(profile, ()),
                                                *(package.path for package, module in hosts()
                                                  if servers and hasattr(module, "mcp_servers"))])
        config = task_config(agent, "free", [0], budget=tree.get("budget"), endpoint="http://127.0.0.1:1",
                             path=CONVERSATION)
        viewer = providers.viewer_role(choice, advanced)
        if viewer:
            config.runtime = {**config.runtime, "viewer": viewer}
        additions = ""
        if servers:
            additions += "\nConnectors the user added:\n" + "".join(
                f"  {name}: {server['description']}\n" for name, server in servers.items())
        if profile and profiles()[profile]["prompt"]:
            additions += "\n" + profiles()[profile]["prompt"] + "\n"
        config.system_prompt += additions
        config.base_prompt += additions
        return config

    def learning(self, config, minutes):
        """`config` as a conversation that learns its environment for `minutes` of live time
        (true: the settings' learning.active_minutes), its entries' tests run again at its start
        (runtime/learning/active.py active_config). ValueError when learning is frozen."""
        from harness.runtime.learning import active

        library = config.runtime.get("library") or {}
        if library.get("learn") != "on":
            raise ValueError("learning is frozen in the settings (learning.mode): nothing would be kept")
        minutes = self.settings.get()["learning"]["active_minutes"] if minutes is True else minutes
        config.runtime = {**config.runtime, "library": {**library, "replay": True, "active_minutes": minutes}}
        return active.active_config(config)

    def progress(self, server, run: str) -> dict:
        """Where a conversation that learns its environment stands (runtime/learning/active.py
        progress()); {"active": False} for any other."""
        from harness.runtime.learning import active

        conversation = server.conversations.get(run)
        if conversation is None or not active.is_active(conversation.config.runtime):
            return {"active": False}
        return {"active": True, "status": conversation.status, "library": conversation._learner().directory.name,
                **conversation._learning_progress()}

    def skills_on(self, values: dict | None = None, kind: str | None = None, profile: str | None = None, *,
                  agents: bool | None = None, environments: bool = True,
                  access_policy: dict | None = None) -> dict:
        """The skills a new conversation enables: checklist unless the user turned it off, chat
        (stay_on_screen), screens (several monitors), the installed ones that are on;
        instructions when an Agent Skill is on; those the workspace's package names for its
        kind; environments
        (taking another environment, asking for sub-agents); agents (sub-agents) only when
        they are on (`agents`, default the setting session.agents) and the nesting depth
        allows one; entries (parts of the work that run beside the programs). An installed
        skill a profile names is on only in the conversations of that profile."""
        from harness.runtime.execution.skills import load_skills

        values = values or self.settings.get()
        off = set((values.get("skills") or {}).get("off", []))
        loaded = load_skills()
        given = profiles()
        if profile is not None and profile not in given:
            raise ValueError(f"no profile {profile}" + (f"; profiles: {', '.join(sorted(given))}" if given else ""))
        mine = set(given[profile]["skills"]) if profile else set()
        off |= {name for found in given.values() for name in found["skills"]} - mine
        pkg_rows = addons.skills(self.packages)
        seen_names = {row["name"] for row in pkg_rows}
        all_rows = [*pkg_rows, *(row for row in addons.user_skills(self.directory) if row["name"] not in seen_names)]
        rows = [
            row for row in all_rows
            if "problem" not in row
            and row["name"] not in off
            and (access_policy is None or access_mod.allows_item(access_policy, "skills", row["name"]))
        ]
        # The app's agent works on this computer: the packages' skills for it.
        from ..bench import bench_spec
        embodiment = bench_spec(self.workspaces.bench(kind)).kind
        installed = [row["name"] for row in rows if row["format"] == "harness" and row["name"] in loaded
                     and embodiment in row.get("embodiments", ())]
        agent = [row["name"] for row in rows if row["format"] == "agent"]
        checklist_on = (
            not {"checklist", "plan"} & off
            and (access_policy is None or access_mod.allows_item(access_policy, "skills", "checklist"))
        )
        enable = [*(["checklist"] if checklist_on else []), "entries", *installed,
                  *sorted(mine - set(installed)), *(["instructions"] if agent else [])]
        extra = list(self.workspaces.provider(kind).extra_skills(kind))
        if access_policy is not None:
            if not access_mod.allows_capability(access_policy, "browser"):
                extra = [s for s in extra if s not in access_mod.BROWSER_EXTRA_SKILLS]
            if not access_mod.allows_capability(access_policy, "desktop"):
                extra = [s for s in extra if s not in access_mod.DESKTOP_EXTRA_SKILLS]
        enable += extra
        if environments:
            enable.append("environments")
        enable.append("web")
        if agents is None:
            agents = values["session"]["agents"] == "on"
        if access_policy is not None and not access_mod.allows_capability(access_policy, "subagents"):
            agents = False
        if agents and values["limits"]["agent_depth"] > 0:
            enable.append("agents")
        return {"enable": enable, "installed": installed, "agent": agent}

    def _package_context(self):
        """Optional workspace context for package management, which also works before setup."""
        from ..bench import bench_spec

        available = self.workspaces.providers()
        matches = [provider for provider in available if provider.accepts({})]
        if len(matches) != 1 and len(available) != 1:
            # Installing the first environment or managing several needs no default.
            return None, None
        kind = self.kind()
        return kind, bench_spec(self.workspaces.bench(kind)).kind

    def skills(self) -> dict:
        """The skills as Settings lists them: the built-in ones of this computer and the
        installed ones, each on or off; why an installed one cannot load."""
        from harness.runtime.execution.skills import USER_PROBLEMS, load_skills

        off = set((self.settings.get().get("skills") or {}).get("off", []))
        loaded = load_skills()
        kind, embodiment = self._package_context()
        rows = ([{"name": embodiment, "format": "built-in", "summary": loaded[embodiment].summary,
                  "locked": True, "on": True}] if embodiment in loaded else [])
        rows.append({"name": "checklist", "format": "built-in", "summary": loaded["checklist"].summary,
                     "on": not {"checklist", "plan"} & off})
        builtin = self.workspaces.provider(kind).builtin_skills(kind) if kind is not None else ()
        for name in builtin:
            if name != embodiment and name in loaded:
                rows.append({"name": name, "format": "built-in", "summary": loaded[name].summary,
                             "locked": True, "on": True})
        seen_names = {row["name"] for row in rows}
        for row in addons.skills(self.packages):
            if (embodiment is not None and row["format"] == "harness" and "embodiments" in row
                    and embodiment not in row["embodiments"]):
                continue
            problem = row.get("problem") or USER_PROBLEMS.get(row["path"]) if row["format"] == "harness" else \
                row.get("problem")
            if row["format"] == "harness" and not problem and row["name"] not in loaded:
                problem = "did not load"
            seen_names.add(row["name"])
            rows.append({**row, "on": row["name"] not in off and not problem, **({"problem": problem} if problem else {})})
        for row in addons.user_skills(self.directory):
            if row["name"] in seen_names:
                continue
            seen_names.add(row["name"])
            problem = row.get("problem")
            rows.append({**row, "on": row["name"] not in off and not problem})
        shared = []
        try:
            from harness.runtime.learning.learner import libraries as learning_libraries

            shared = [
                {"name": item.get("name"), "path": str(item.get("directory")), "read_only": True}
                for item in learning_libraries()
            ]
        except Exception:
            shared = []
        return {"skills": rows, "shared_libraries": shared}

    def switch_skill(self, name: str, on: bool) -> dict:
        known = {row["name"]: row for row in self.skills()["skills"]}
        if name not in known or known[name].get("locked"):
            raise ValueError(f"no skill {name} to switch")
        section = dict(self.settings.get().get("skills") or {})
        names = {"checklist", "plan"} if name == "checklist" else {name}
        off = [item for item in section.get("off", []) if item not in names] + ([] if on else [name])
        self.settings.put("skills", {**section, "off": off})
        return self.skills()

    def packages_state(self) -> dict:
        """The Packages page: the installed packages (`shown`: describe()), the skills, the settings."""
        return {"packages": [{**row, "shown": describe(row)} for row in self.packages.installed()], **self.skills(),
                "auto_install": self.packages.auto_install(), "registry": self.packages.registry.base}

    def install_packages(self, body: dict) -> dict:
        """Install from a source (a registry name, a git or archive URL, a folder) or an
        uploaded archive. One from outside the registry runs code nobody reviewed: it is
        installed only with `trust`, after the page showed what it brings. A folder of
        skills becomes a package per skill, taken only when it runs on this computer."""
        import base64

        zip_bytes = base64.b64decode(body["zip"]) if body.get("zip") else None
        if not zip_bytes and not body.get("source"):
            raise ValueError("give a package name, a folder, an archive or a git URL")

        def kernel_python():
            # A skill's requirements are for the kernel: the environment of the kind a package preselects.
            kind = self.kind()
            return self.workspaces.provider(kind).python(kind, log=lambda message: None)

        _, embodiment = self._package_context()
        result = self.packages.install([body["source"]] if body.get("source") else [], zip_bytes=zip_bytes,
                                       consent=lambda found: bool(body.get("trust")), python=kernel_python,
                                       embodiment=embodiment,
                                       log=lambda message: None)
        if result.get("found"):
            result = {**result, "found": [{**found, "shown": describe(found)} for found in result["found"]]}
        return {**result, **self.packages_state()}

    def conversation_tree(self, values: dict, kind: str | None = None) -> dict:
        """The assistant's configuration (configs/assistant.toml) with the user's limits, in a
        workspace of `kind` (default: the kind a package preselects)."""
        from ..config import load_layered

        tree = load_layered(CONVERSATION)
        limits = values["limits"]
        # No cost limit: only OpenRouter reports a cost, so one would stop conversations
        # on that provider alone. Calls and minutes bound every conversation.
        budget = {key: value for key, value in tree.get("budget", {}).items() if key != "max_cost_usd"}
        tree["budget"] = {**budget, "max_model_calls": int(limits["max_steps"]),
                          "max_wall_seconds": int(limits["max_minutes"]) * 60}
        # The workspace's own (a background browser's prompt).
        tree = self.workspaces.tree(tree, kind)
        # When the model thinks while the agent acts (Settings, Model).
        model = values.get("model") or {}
        thinks = {**({"think_while_acting": model["think_while_acting"]}
                     if model.get("think_while_acting", "default") != "default" else {}),
                  **({"think_interval": int(model["think_interval"])} if model.get("think_interval") else {})}
        if thinks:
            from ..bench import bench_spec
            embodiment = bench_spec(tree["bench"]).kind
            embodiment_config = tree.setdefault("overrides", {}).setdefault("agent", {}).setdefault(embodiment, {})
            embodiment_config["runtime"] = {**embodiment_config.get("runtime", {}), **thinks}
        return tree

    def prune(self) -> list[str]:
        """Delete the conversations older than the user keeps them (data.keep_days)."""
        import shutil

        days = self.settings.get()["data"]["keep_days"]
        if not days:
            return []
        limit = time.time() - days * 86400
        gone = []
        for directory in sorted(self.conversations_dir.iterdir()):
            trace = directory / "events.jsonl"
            if directory.is_dir() and trace.is_file() and trace.stat().st_mtime < limit:
                shutil.rmtree(directory, ignore_errors=True)
                gone.append(directory.name)
        return gone

    def _meta(self, server, run) -> tuple[Path, dict]:
        directory = (server.root / str(run)).resolve()
        if self.conversations_dir.resolve() not in directory.parents or not directory.is_dir():
            raise ValueError(f"no conversation {run}")
        try:
            meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        return directory, meta

    def model_changed(self, server, run, changed: dict) -> None:
        """Keep a conversation's model and reasoning effort as they are now in its meta.json
        (the app's conversations only)."""
        try:
            directory, meta = self._meta(server, run)
        except ValueError:
            return
        meta.update(model=changed.get("model"), reasoning_effort=changed.get("reasoning_effort"))
        (directory / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")


    def start(self, server, text: str, model: str | None = None, confirmation: str | None = None,
              workspace: str | None = None, runtime: dict | None = None, files=(),
              reasoning_effort: str | None = None, profile: str | None = None, *,
              agent: str | None = None, folder: str | None = None, isolation: str | None = None,
              frontend: str | None = None, mcp_tools=(), execution: str | None = None,
              budget: dict | None = None, library: dict | None = None, title: str | None = None, model_entry: str | None = None,
              model_options: dict | None = None, resume: dict | None = None, space: str | None = None,
              ssh: dict | None = None) -> str:
        """Start a conversation with the user's first message (`resume`: go on with an ended
        one instead, see resume()): its directory and record
        now, its workspace (of kind `workspace`: "none" takes none; without one and without a
        `folder`, session.environment decides, environment(); installed on first use) and the
        episode on a thread of their own. `runtime`: this conversation's
        own physical-input policy, what the model learns of other windows and when it
        thinks while acting (RUN_KEYS, as harness run "task" --physical ... gives them).
        `files`: paths the first message attaches. `reasoning_effort`: the main model's provider option ID.
        `profile`: a package's (profiles()), its skills and prompt. Returns its run (a path under
        the conversations directory)."""
        from .. import model_list
        from harness.runtime.decision.model import valid_effort

        choice = None
        if reasoning_effort == "default":
            reasoning_effort = ""
        if reasoning_effort is not None and not valid_effort(reasoning_effort):
            raise ValueError("invalid reasoning effort ID")
        if not model_entry and not model and not agent and frontend == "taptab":
            default = model_list.select(self.directory, native=True)
            if default is None:
                raise ValueError("add an enabled Harness model in Settings")
            model_entry = default["id"]
        if model_entry:
            choice = next((row for row in self.models()
                           if row["id"] == model_entry and row["enabled"]), None)
            if choice is None:
                raise ValueError("the selected model is no longer enabled")
            model = choice["model"] or None
            if providers.is_agent(choice["provider"]) and agent in (None, "harness"):
                agent = None  # it works on its own, below
            elif choice["provider"] not in providers.PROVIDERS:
                if agent and agent != choice["provider"]:
                    raise ValueError("the selected model uses a different agent")
                agent = choice["provider"]
            elif agent and agent != "harness":
                raise ValueError("the selected model uses a different provider")
            if reasoning_effort and reasoning_effort not in choice["efforts"]:
                raise ValueError("this model does not offer that reasoning effort")
        clean_options = model_list.validate_model_options(choice, model_options) if model_options else {}
        if agent and agent != "harness":
            if execution is not None or budget is not None:
                raise ValueError("this adapter does not accept execution bounds")
            if runtime or profile or confirmation or workspace not in (None, "auto"):
                raise ValueError("native workspace, isolation and approval settings apply only to the Harness agent")
            if library is not None:
                raise ValueError("a learning library applies only to the Harness agent: choose the agent as the "
                                 "model (--model) instead of --agent")
            return self.start_external(server, agent, str(text or ""), files, folder, isolation,
                                       frontend, model, reasoning_effort or None, mcp_tools=mcp_tools)
        if isolation or mcp_tools:
            raise ValueError("isolation and mcp_tools are options for external agents")
        chosen = choice or model_list.resolve_entry(self.directory)
        if chosen is not None and providers.is_agent(chosen["provider"]):
            if resume:
                raise ValueError("this session was begun with another model, which is now an agent that works on its "
                                 "own: start a new session")
            refused = {"a learning library": library, "execution bounds": execution, "a budget": budget,
                       "a profile": profile, **{f"the option {key}": value for key, value in (runtime or {}).items()
                                                if key not in AGENT_KEYS}}
            if asked := [name for name, value in refused.items() if value]:
                raise ValueError(f"{chosen['name']} works on its own and takes no {' or '.join(asked)}: choose a model "
                                 "with an API key or a local one (--model)")
            return self.start_agent(server, chosen, str(text or "").strip(), files, model=model,
                                    effort=reasoning_effort, model_options=clean_options, confirmation=confirmation,
                                    workspace=workspace, folder=folder, space=space, ssh=ssh, runtime=runtime or {},
                                    frontend=frontend, title=title)
        from harness.runtime.learning import active
        from harness.runtime.task.run import TaskRun
        from harness.runtime.safety.approval import confirmation_policy

        text = str(text or "").strip()
        if not text:
            raise ValueError("say what to do")
        # What resume() starts the conversation with again (meta.json keeps it).
        given = {"model": model, "confirmation": confirmation, "runtime": runtime, "reasoning_effort": reasoning_effort,
                 "profile": profile, "execution": execution, "budget": budget, "library": library,
                 "model_entry": model_entry, **({"model_options": clean_options} if clean_options else {})}
        if choice:
            provider = providers.PROVIDERS[choice["provider"]]
            if provider.key_env:
                self.credentials.load()
                if providers.requires_key(choice["provider"]) and not os.environ.get(provider.key_env):
                    raise ValueError(f"configure credentials for {provider.name} in Settings")
        else:
            state = self.llm()
            if not state["ready"]:
                raise ValueError(state.get("detail") or "no model key yet")
        if space and workspace in (None, "auto"):
            workspace = "space"  # an address names a space
        if ssh and workspace in (None, "auto"):
            workspace = "ssh"
        kind, folder = self.environment(workspace, folder, last=frontend == "taptab", model_entry=model_entry)
        request = {**({"folder": folder} if folder is not None else {}),
                   **({"space": space} if space else {}),
                   **({"ssh": ssh} if ssh else {})}
        self.workspaces.require_choices(kind, runtime)
        # The package of the workspace's bench (computer, browser), installed the first
        # time as packages.auto_install says.
        if kind != "space" and self.workspaces.environment(kind) is None:
            self.packages.ensure("benches", self.workspaces.bench(kind), log=lambda message: None)
        switched = (runtime or {}).get("agents")
        if switched is not None and type(switched) is not bool:
            raise ValueError("agents must be a boolean")
        config = self.config(model, kind, profile, choice=choice, effort=reasoning_effort,
                             model_options=clean_options or None, agents=switched)
        if budget is not None:
            import math

            for key, limit in budget.items():
                if key not in ("max_wall_seconds", "max_model_calls", "max_cost_usd"):
                    raise ValueError(f"unknown execution budget {key!r}")
                if type(limit) not in (int, float) or not math.isfinite(limit) or limit <= 0:
                    raise ValueError(f"{key} must be a finite positive number")
                if key == "max_model_calls" and type(limit) is not int:
                    raise ValueError("max_model_calls must be an integer")
                current = getattr(config, key)
                setattr(config, key, min(limit, current) if current is not None else limit)
        unknown = set(runtime or {}) - set(RUN_KEYS)
        if unknown:
            raise ValueError(f"a conversation's own runtime keys are {', '.join(RUN_KEYS)}, not {sorted(unknown)}")
        runtime = dict(runtime or {})
        if "instructions" in runtime:
            # harness run --bare: {"load": "off"} over the settings' instructions.
            runtime["instructions"] = {**(config.runtime.get("instructions") or {}), **dict(runtime["instructions"])}
        learn = runtime.pop("learn", None)
        runtime.pop("agents", None)
        identity = runtime.pop("identity", None)
        if identity is not None and (not isinstance(identity, str) or not identity or len(identity) > 64):
            raise ValueError("identity is an identity id")
        account = runtime.pop("account", None)
        if account is not None:
            # Checked before each model call: at the limit its turn ends without one.
            account = self._account(account)
        managed = runtime.pop("managed_workspace", False)
        if type(managed) is not bool:
            raise ValueError("managed_workspace must be a boolean")
        if managed:
            self.workspaces.provider(kind).validate_managed(kind)
            profile_skills = profiles()[profile].get("skills") if profile and execution is not None else None
            if (runtime or learn
                    or profile is not None and (execution is None or profile_skills)):
                raise ValueError("A managed workspace requires a prompt-only profile without runtime overrides")
        config.runtime = {**config.runtime, **runtime}
        if library is not None:
            from harness.runtime.learning.learner import settings as library_settings
            if not isinstance(library, dict) or not library.get("path"):
                raise ValueError("library requires an explicit path and learning settings")
            library_settings(library)
            config.runtime = {**config.runtime, "library": dict(library)}
        name = runs.new_name()
        directory = Path(resume["directory"]) if resume else self.conversations_dir / name
        if learn is not None and learn is not False:
            if library is None:
                config.runtime = {**config.runtime, "library": {"path": str(directory / "library"),
                                  "learn": "on", "reflect": True}}
            config = self.learning(config, learn)
        if managed:
            config.runtime = {**config.runtime, "library": None, "agent_skills": []}
        if reasoning_effort and reasoning_effort != "default":
            config.main = {**config.main, "reasoning_effort": reasoning_effort}
        elif reasoning_effort in ("", "default"):
            config.main.pop("reasoning_effort", None)
        options, metadata = self.workspaces.bind(kind, directory, request)
        conversation = TaskRun(config, 0, directory, interactive=True,
                                    confirmation=confirmation_policy(confirmation), instruction=text,
                                    agents=None if managed else self.sub_agents(server, kind, assistant=True),
                                    restore=resume["kept"] if resume else None, **self._models)
        from ..extensions import hosts

        conversation.account = account
        conversation.workspace_kind = kind
        conversation.workspace_options = options
        conversation.secret_lookup = self.credentials.secret
        # How learned code is admitted is this computer's user's to say (learner.admission).
        conversation.library_admission = self.settings.get()["learning"]["admission"]
        if not managed:
            from harness.runtime.task.environments import Environments

            place = AttachPlace(self, server, run_name=name)
            place.kind = kind
            conversation.environments = Environments(conversation, place)
        conversation.session_metadata = {"workspace": metadata} if metadata else {}
        if execution is not None:
            conversation.session_metadata = {**getattr(conversation, "session_metadata", {}), "execution": execution}
        conversation.mcp_resources = self._mcp_resources
        conversation.mcp_authorize = self.authorize_mcp
        conversation.mcp_prepare = next((lambda *args, module=module: module.prepare_mcp(self, *args)
                                         for _, module in hosts() if hasattr(module, "prepare_mcp")), None)
        conversation.send_message("", files=files)
        meta = {"title": session_title(title or text, 60), "text": text, "created": time.time(), "model": config.main.get("model"),
                "reasoning_effort": config.main.get("reasoning_effort"), "workspace": kind,
                **metadata,
                **({"model_entry": model_entry} if model_entry else {}),
                **({"learning": config.max_wall_seconds / 60} if active.is_active(config.runtime) else {}),
                **({"profile": profile} if profile else {}),
                **({"identity": identity} if identity else {}),
                "start": {**{key: value for key, value in given.items() if value is not None},
                          "workspace": kind, **({"folder": str(folder)} if folder is not None else {})}}
        if resume is None:
            (directory / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        run = directory.relative_to(server.root).as_posix()
        self._kinds[run] = kind
        # What the next conversation's choice highlights (and session.environment = last takes).
        self.settings.remember("session", "last_environment", kind)
        if metadata.get("folder"):
            self.settings.remember("session", "last_folder", metadata["folder"])
        if resume is not None:
            if resume.get("id"):
                # The same session, by its id: its record takes the place of the ended one.
                server.conversations.reconnect(resume, conversation)
            else:
                server.conversations[run] = conversation
        elif frontend is None:
            server.conversations[run] = conversation
        else:
            server.conversations.add(run, conversation, title=meta["title"], frontend=frontend)
        self.starting[run] = "preparing the workspace"
        # Its trace begins now, so the page lists and follows it while the computer is
        # prepared (the first time installs its environment).
        conversation.trace.emit("state", status=conversation.status, reason="preparing the workspace")

        def begin():
            recording = None
            workspaces = self.workspaces

            def _finish_early(status: str, *, error: str | None = None) -> None:
                summary = {
                    "run": str(directory),
                    "task": conversation.config.task,
                    "seed": conversation.seed,
                    "status": status,
                    "success": False if status == "error" else None,
                    "reward": None,
                    "process_score": None,
                    "steps": 0,
                    "model_calls": 0,
                    "verifier_calls": 0,
                    "cells": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                    **({"error": error} if error else {}),
                }
                conversation.summary = summary
                try:
                    (directory / "summary.json").write_text(
                        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
                except OSError:
                    pass

            try:
                if conversation._closing:
                    raise workspaces.Cancelled()
                local = workspaces.environment(kind, conversation.workspace_options)
                if local is not None:
                    # No worker: the kind's environment lives in this process (none).
                    conversation.env = local
                elif managed:
                    lease = workspaces.provider(kind).acquire_managed(
                        run, kind, log=lambda message: self._note(run, message),
                        evict=lambda runs: self._evict(server, runs, run), cancelled=lambda: conversation._closing)
                    conversation._managed_workspace = lease
                    # The run's own calls reach the lease as a space; the programs' motions go
                    # through the lease's dispatcher, which validates each receipt.
                    conversation.env = SpaceEnvironment.local(lease)
                else:
                    worker = workspaces.acquire(run, kind, log=lambda message: self._note(run, message),
                                                evict=lambda runs: self._evict(server, runs, run),
                                                cancelled=lambda: conversation._closing,
                                                options=conversation.workspace_options)
                    conversation.config.environment = {**conversation.config.environment, "endpoint": worker.endpoint}
                    conversation.env = SpaceEnvironment.for_worker(
                        worker.endpoint, timeout=600, approval_key=getattr(worker, "approval_key", None),
                        python=worker.python)
                    recording = workspaces.record(directory, kind, conversation.trace)
                    if worker.python and worker.python != sys.executable:
                        conversation.config.runtime = {**conversation.config.runtime, "python": worker.python}
                thread = self._threads[run] = conversation.start()
            except workspaces.Cancelled:
                workspaces.release(run)
                _finish_early("cancelled")
                conversation._set_status("FINISHED", reason="ended before it began")
                return
            except Exception as error:
                if recording is not None:
                    recording.stop()
                workspaces.release(run)
                self.starting[run] = f"error: {error}"
                message = f"The workspace could not be prepared: {error}"
                conversation.trace.emit("error", message=message)
                _finish_early("error", error=message)
                conversation._set_status("ERROR", reason="error")
                return
            finally:
                if not str(self.starting.get(run, "")).startswith("error"):
                    self.starting.pop(run, None)
            # The workspace is given back when the episode ends.
            thread.join()
            workspaces.release(run)
            if recording is not None:
                # screen.json has the times; the trace has ended.
                recording.stop()

        threading.Thread(target=begin, name=f"start-{name}", daemon=True).start()
        return run

    @staticmethod
    def _account(path):
        """The spending account whose folder is `path`, under HARNESS_HOME."""
        from ..paths import home
        from ..spending import Account

        found = Path(str(path)).expanduser().resolve() if isinstance(path, str) and path else None
        if found is None or not found.is_relative_to(home()):
            raise ValueError("account is the folder of a spending account under HARNESS_HOME")
        return Account(found)

    def build_conversation(self, server, directory: Path, *, workspace: str = "none", folder=None, ssh=None,
                           space=None, model_entry=None, reasoning_effort=None, model_options=None,
                           runtime: dict | None = None, library: dict | None = None,
                           restore: dict | None = None, chat=None, account=None,
                           allow_environments: bool = True, allow_agents: bool = True,
                           authority: str = "owner", mode: str | None = None):
        """Construct an interactive conversation runner bound to `directory` and its workspace,
        returning (conversation, prepare_env, release_env) without starting a thread. Used by
        resident chats so one brain drives the workspace directly without spawning nested
        /api/tasks. An agent (ACP) that was chosen runs its own turns: the package's
        `conversation_runner`, with the workspace as tools (agent_tools)."""
        from .. import model_list
        from ..extensions import first, hosts
        from harness.runtime.task.run import TaskRun
        from harness.runtime.task.environments import Environments

        directory = Path(directory)
        choice = None
        if model_entry:
            choice = next((row for row in self.models() if row["id"] == model_entry and row["enabled"]), None)
        clean_options = model_list.validate_model_options(choice, model_options) if (choice and model_options) else {}
        if space and workspace in (None, "auto", "none"):
            workspace = "space"
        if ssh and workspace in (None, "auto", "none"):
            workspace = "ssh"
        kind, resolved_folder = self.environment(workspace, folder, model_entry=model_entry)
        request = {**({"folder": resolved_folder} if resolved_folder is not None else {}),
                   **({"space": space} if space else {}),
                   **({"ssh": ssh} if ssh else {})}
        resident = bool((runtime or {}).get("identity"))
        extra_rt = dict(runtime or {})
        raw_access = extra_rt.get("access")
        access_policy = access_mod.normalize_access(raw_access) if isinstance(raw_access, dict) else None
        if access_policy is not None:
            extra_rt["access"] = access_policy
            if not access_mod.allows_environment_kind(access_policy, kind):
                kind, resolved_folder, request = "none", None, {}
            if not access_mod.allows_capability(access_policy, "subagents"):
                allow_agents = False
        self.workspaces.require_choices(kind, runtime)
        if kind != "space" and self.workspaces.environment(kind) is None:
            self.packages.ensure("benches", self.workspaces.bench(kind), log=lambda message: None)
        is_shared_room = bool(extra_rt.get("shared_room"))
        restricted = bool(authority == "other" or is_shared_room)
        config = self.config(None, kind, None, choice=choice, effort=reasoning_effort,
                             model_options=clean_options or None,
                             agents=(None if allow_agents else False),
                             environments=allow_environments,
                             resident=resident,
                             include_mcp=not restricted,
                             access_policy=access_policy)
        extra_rt.setdefault("purpose", "optional")
        extra_rt.setdefault("lazy_kernel", True)
        extra_rt["chat_mode"] = str(mode or "auto")
        extra_rt["authority"] = str(authority or "owner")
        config.runtime = {**config.runtime, **extra_rt}
        if restricted:
            config.runtime["isolation"] = "auto"
            config.runtime.pop("mcp", None)
        if library is not None:
            from harness.runtime.learning.learner import settings as library_settings
            library_settings(library)
            config.runtime = {**config.runtime, "library": dict(library)}
        if reasoning_effort and reasoning_effort != "default":
            config.main = {**config.main, "reasoning_effort": reasoning_effort}
        elif reasoning_effort in ("", "default"):
            config.main.pop("reasoning_effort", None)
        options, metadata = self.workspaces.bind(kind, directory, request)
        lease_key = f"resident/{directory.parent.name}/{directory.name}-{secrets.token_hex(4)}"

        if config.main.get("backend") == "acp":
            factory = first("conversation_runner")
            if factory is None:
                raise ValueError("no installed package runs this agent: the-harness install external-agents")
            own_folder = kind == "project" and resolved_folder and authority != "other" and not is_shared_room
            run = factory(config, directory, cwd=Path(resolved_folder) if own_folder else directory / "workspace",
                          restore=restore, authority=authority, mode=mode)
            run.account = account
            run.chat_mode = str(mode or "auto")
            run.shared_room = is_shared_room
            run.workspace_kind = kind
            run.workspace_options = options
            run.session_metadata = {"workspace": metadata} if metadata else {}
            if authority == "other" or is_shared_room:
                return run, (lambda: None), (lambda: None)
            run.mcp_servers = dict(config.runtime.get("mcp") or {})
            run.mcp_resources = self._mcp_resources
            run.mcp_authorize = self.authorize_mcp
            run.mcp_prepare = next((lambda *args, module=module: module.prepare_mcp(self, *args)
                                    for _, module in hosts() if hasattr(module, "prepare_mcp")), None)
            if self._has_browser_provider() and (
                access_policy is None or access_mod.allows_capability(access_policy, "browser")
            ):
                browser_dir = Path(directory) / "environments" / "browser"
                run.browser_acquirer = lambda: self.acquire_environment(server, lease_key, "browser", browser_dir)
            tools, run.workspace_note = self.agent_tools(
                server, lease_key, kind, options, runtime=extra_rt, read_only=mode == "plan",
                approve=lambda request: run.approval_handler(request) if callable(run.approval_handler)
                else (False, "nobody is there to ask"))
            run._workspace_tools_handle = tools
            run.workspace_tools = {tools.namespace: tools.tools()} if tools is not None else {}
            return run, (lambda: None), (tools.close if tools is not None else lambda: None)

        models = {**self._models, **({"chat": chat} if chat is not None else {})}
        conversation = TaskRun(config, 0, directory, interactive=True, confirmation="never",
                               instruction="",
                               agents=self.sub_agents(server, kind, assistant=True) if allow_agents else None,
                               restore=restore, **models)

        conversation.account = account
        conversation.authority = str(authority or "owner")
        conversation.shared_room = is_shared_room
        conversation.allow_native_python = not (is_shared_room or authority == "other")
        conversation.chat_mode = str(mode or "auto")
        conversation.workspace_kind = kind
        conversation.workspace_options = options
        conversation.secret_lookup = self.credentials.secret
        conversation.library_admission = self.settings.get()["learning"]["admission"]
        if allow_environments:
            place = AttachPlace(self, server, run_name=lease_key)
            place.kind = kind
            conversation.environments = Environments(conversation, place)
        conversation.session_metadata = {"workspace": metadata} if metadata else {}
        if (authority != "other" and not is_shared_room and kind != "browser"
                and self._has_browser_provider()
                and (access_policy is None or access_mod.allows_capability(access_policy, "browser"))):
            browser_dir = Path(directory) / "environments" / "browser"
            conversation.browser_acquirer = (
                lambda srv=server, lk=lease_key, bdir=browser_dir:
                    self.acquire_environment(srv, lk, "browser", bdir)
            )
        if not restricted:
            conversation.mcp_resources = self._mcp_resources
            conversation.mcp_authorize = self.authorize_mcp
            conversation.mcp_prepare = next((lambda *args, module=module: module.prepare_mcp(self, *args)
                                             for _, module in hosts() if hasattr(module, "prepare_mcp")), None)

        def prepare_env():
            local = self.workspaces.environment(kind, conversation.workspace_options)
            if local is not None:
                conversation.env = local
                return
            with self._resident_runs_lock:
                self._resident_runs[lease_key] = conversation
            worker = self.workspaces.acquire(lease_key, kind, log=lambda message: None,
                                             evict=lambda runs: self._evict(server, runs, lease_key),
                                             cancelled=lambda: conversation._closing,
                                             options=conversation.workspace_options)
            conversation.config.environment = {**conversation.config.environment, "endpoint": worker.endpoint}
            conversation.env = SpaceEnvironment.for_worker(
                worker.endpoint, timeout=600, approval_key=getattr(worker, "approval_key", None),
                python=worker.python)
            if worker.python and worker.python != sys.executable:
                conversation.config.runtime = {**conversation.config.runtime, "python": worker.python}

        def release_env():
            with self._resident_runs_lock:
                self._resident_runs.pop(lease_key, None)
            self.workspaces.release(lease_key)

        return conversation, prepare_env, release_env

    def _has_browser_provider(self) -> bool:
        provider_fn = getattr(self.workspaces, "provider", None)
        if not callable(provider_fn):
            return False
        try:
            return provider_fn("browser") is not None
        except (KeyError, ValueError):
            return False

    def acquire_environment(self, server, run_name: str, kind: str, directory: Path | None = None, options=None):
        """Take an environment of `kind` from the host's pools, under the same settings and limits
        as a conversation of that kind: (env, release)."""
        key = f"{run_name}+{kind}"
        if options is None:
            options, _metadata = self.workspaces.bind(kind, directory, {})
        local = self.workspaces.environment(kind, options)
        if local is not None:
            return local, (lambda: None)
        self.packages.ensure("benches", self.workspaces.bench(kind), log=lambda message: None)
        worker = self.workspaces.acquire(
            key,
            kind,
            log=lambda message: self._note(key, message),
            evict=lambda runs: self._evict(server, runs, key),
            **({"options": options} if options else {}),
        )
        self.starting.pop(key, None)
        env = SpaceEnvironment.for_worker(
            worker.endpoint,
            timeout=600,
            python=worker.python,
            approval_key=getattr(worker, "approval_key", None),
        )
        return env, (lambda: self.workspaces.release(key))

    def agent_tools(self, server, run_name: str, kind: str, options, *, approve, runtime=None, read_only=False):
        """The workspace of an agent that works on its own, as its tools (environment_tools) and
        the line that tells it where it works: (tools or None, text). It works in a project
        folder with tools of its own, and every conversation may open a browser."""
        from ..bench import bench_specs
        from . import environment_tools as tools

        if kind in ("none", "project", "browser"):
            return None, ""
        if kind == "space":
            made, where = tools.SpaceTools, f"the space {options['space']}"
        elif kind == "ssh":
            spec = options["ssh"]
            made, where = tools.RemoteTools, f"{spec['folder']} on {spec['target']}"
        elif bench_specs()[self.workspaces.bench(kind)].kind == "desktop":
            made, where = tools.DesktopTools, "this computer's desktop" if kind == "desktop" else f"the {kind} workspace"
        else:
            raise ValueError(f"an agent that works on its own has no tools for {kind}: choose a model with an API key "
                             "or a local one")
        physical, privacy = dict((runtime or {}).get("physical") or {}), dict((runtime or {}).get("privacy") or {})
        identify = {"session": run_name, "agent": None, "level": physical.get("level"),
                    "rules": physical.get("rules") or [], "interactive": True, **({"privacy": privacy} if privacy else {})}
        given = made(lambda: self.acquire_environment(server, run_name, kind, options=options),
                     approve=approve, read_only=read_only, identify=identify if made is tools.DesktopTools else None)
        return given, f"This conversation works in {where}, through the {given.namespace}__ tools."

    def start_agent(self, server, choice, text, files, *, model=None, effort=None, model_options=None, confirmation=None,
                    workspace=None, folder=None, space=None, ssh=None, runtime=None, frontend=None, title=None) -> str:
        """A task for an agent that works on its own (start): its session, with the workspace
        as tools. Its run."""
        from ..runtime.safety import approval

        if not text:
            raise ValueError("say what to do")
        if space and workspace in (None, "auto"):
            workspace = "space"
        if ssh and workspace in (None, "auto"):
            workspace = "ssh"
        kind, folder = self.environment(workspace, folder, last=frontend == "taptab", model_entry=choice.get("id"))
        self.workspaces.require_choices(kind, runtime)
        request = {**({"folder": str(folder)} if folder is not None else {}), **({"space": space} if space else {}),
                   **({"ssh": ssh} if ssh else {})}
        asks = approval.confirmation_policy(confirmation) == "always"
        run = self.start_external(server, choice["provider"], text, files, folder if kind == "project" else None, None,
                                  frontend, {"default": None}.get(model or choice["model"], model or choice["model"]),
                                  effort or None, title=title,
                                  place={"kind": kind, "request": request, "asks": asks, "runtime": dict(runtime or {}),
                                         "options": dict(model_options or {})})
        self.settings.remember("session", "last_environment", kind)
        if kind == "project":
            self.settings.remember("session", "last_folder", str(folder))
        return run

    def _place_agent(self, server, adapter, run: str, place: dict) -> None:
        """Give an agent's session the workspace `place` of start_agent as its tools."""
        from ..runtime.safety import approval, authority
        from . import environment_tools

        runtime, kind = place.get("runtime") or {}, place["kind"]
        options, metadata = self.workspaces.bind(kind, adapter.directory, place.get("request") or {})

        def approve(request):
            # The rules of every agent (authority): this one does what its user asked for.
            presented = approval.present(request)
            effect, verb = presented["effect"], presented["verb"]
            verdict, reason = authority.check(level="owner", effect=effect, verb=verb,
                                              place_kind={"project": "folder"}.get(kind, kind))
            mode = "ask" if place.get("asks") else self.settings.get()["approvals"]["mode"]
            verdict, reason = authority.in_mode(verdict, reason, mode=mode, effect=effect, verb=verb)
            # A step its worker holds for the user is theirs to allow (the real mouse and keyboard).
            held = request.get("sensitive") or request.get("actions")
            if verdict == "allow" and not (held and mode != "full"):
                return True, reason
            return (False, reason) if verdict == "refuse" else adapter.ask(request)

        closing = []
        if self._has_browser_provider():
            browser = environment_tools.BrowserTools(
                lambda: self.acquire_environment(server, run, "browser", adapter.directory / "environments" / "browser"),
                approve=approve)
            adapter.host_tools[browser.namespace] = browser.tools()
            closing.append(browser)
        tools, adapter.workspace_note = self.agent_tools(server, run, kind, options, approve=approve, runtime=runtime)
        if tools is not None:
            adapter.host_tools[tools.namespace] = tools.tools()
            closing.append(tools)
        adapter.release_tools = lambda: [given.close() for given in closing]
        adapter.model_options = dict(place.get("options") or {})
        adapter.workspace_kind = kind
        adapter.session_metadata.update(place=place, **({"workspace": metadata} if metadata else {}))
        if runtime.get("account"):
            adapter.account = self._account(runtime["account"])

    def resume(self, server, identifier=None) -> str:
        """Continue a session of the Harness agent, or of an agent that works on its own, in its own id: `identifier` (a session id,
        the start of one, or a run; None: the most recent session). One that still runs is
        given as it is. One that ended (its host stopped, it was closed, its workspace was
        taken for another) starts again from what it kept (runtime/task/run.py saved()): the
        same directory and trace, the model, workspace and options it began with, and a
        new kernel; what died with the old process is a note to the model. Its run."""
        from harness.runtime.task.run import saved
        from .sessions import history

        active = server.conversations.sessions()
        index = server.conversations.index
        rows = [row for row in active + (history(index, skip={row["id"] for row in active}) if index else [])
                if row.get("kind", "harness") in ("harness", "acp") and row.get("directory")]
        if identifier is None:
            found = sorted(rows, key=lambda row: (row.get("last_interaction") or row["created"] or 0,
                                                   row["created"] or 0))[-1:]
        else:
            name = str(identifier)
            found = ([row for row in rows if name in (row["id"], row["run"])]
                     or [row for row in rows if len(name) >= 3 and row["id"].startswith(name)])
        if len(found) != 1 and identifier is not None:
            # Background agent tasks run with frontend=None and are not registered in sessions.jsonl,
            # so allow resuming directly by their conversations/<name> run path on disk.
            raw = str(identifier).strip()
            leaf = raw[len("conversations/"):] if raw.startswith("conversations/") else raw
            if leaf and "/" not in leaf and "\\" not in leaf and ".." not in leaf:
                candidate = (self.conversations_dir / leaf).resolve()
                if self.conversations_dir.resolve() in candidate.parents and candidate.is_dir():
                    rel_run = candidate.relative_to(server.root).as_posix()
                    live_conv = server.conversations.get(rel_run)
                    if live_conv is not None and live_conv.status not in ("FINISHED", "ERROR"):
                        return rel_run
                    found = [{"id": None, "run": rel_run, "directory": str(candidate), "live": False, "title": leaf}]
        if len(found) != 1:
            raise ValueError("no session to continue" if identifier is None else
                             f"no session {identifier} to continue (the-harness sessions ls --all lists them)")
        row = found[0]
        if row["live"]:
            server.conversations.interact(row["run"])
            return row["run"]
        directory = Path(row["directory"])
        if row.get("kind") == "acp":
            metadata = row["metadata"]
            if not metadata.get("external_id"):
                raise ValueError(f"session {row['id'] or row['run']} never reached its agent: start a new one")
            return self.start_external(server, metadata["adapter_id"], "", (), metadata.get("cwd"), None,
                                       row["frontend"], None, None, reconnect=row)
        kept = saved(directory)
        if kept is None:
            raise ValueError(f"session {row['id'] or row['run']} kept no conversation to continue")
        try:
            meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        # (A session from before meta.json kept how it was started: what it does say.)
        given = meta.get("start") or {key: meta[key] for key in ("workspace", "folder", "profile", "model_entry",
                                                                 "reasoning_effort") if meta.get(key)}
        return self.start(server, meta.get("text") or row["title"], **given, resume={**row, "kept": kept})

    def start_external(self, server, agent, text, files, folder, isolation, frontend, model, effort, *,
                       handoff=None, reconnect=None, observe=None, mcp_tools=(), place=None, title=None):
        from ..core import atomic_write
        from ..extensions import modules

        cwd = Path(folder).expanduser().resolve() if folder else None
        if cwd is not None and not cwd.is_dir():
            raise ValueError("the project directory does not exist")
        directory = Path(reconnect["directory"]) if reconnect else self.conversations_dir / runs.new_name()
        place = place or (reconnect or {}).get("metadata", {}).get("place")
        if cwd is None and place is not None:
            cwd = directory / "workspace"  # it works elsewhere, through its tools
        if mcp_tools and (not isinstance(mcp_tools, (list, tuple))
                          or not isinstance(agent, str) or not agent.startswith("acp:")
                          or any(name not in ("project_info", "project_diff") for name in mcp_tools)):
            raise ValueError("MCP grants for external sessions are explicit ACP project tool names")
        for module in modules():
            factory = getattr(module, "session_adapter", None)
            adapter = factory(agent, directory, cwd=cwd, isolation=isolation, model=model, effort=effort,
                              **({"restore": reconnect["metadata"]} if reconnect else {}),
                              **({"observe": observe} if observe else {})) if factory else None
            if adapter is not None:
                break
        else:
            raise ValueError(f"no enabled session adapter for {agent!r}")

        if observe:
            from .sessions import history

            index = server.conversations.index
            known = server.conversations.sessions()
            known += history(index, skip={row["id"] for row in known}) if index else []
            keys = ("adapter_id", "account_scope", "external_id")
            for row in known:
                if all(row["metadata"].get(key) == adapter.session_metadata.get(key) for key in keys):
                    (directory / "events.jsonl").unlink()
                    directory.rmdir()
                    return row["run"]
        run = directory.relative_to(server.root).as_posix()
        adapter.instruction = text
        if place is not None:
            cwd.mkdir(parents=True, exist_ok=True)
            self._place_agent(server, adapter, run, place)
        if mcp_tools:
            adapter.mcp_tools = tuple(mcp_tools)
        if handoff:
            adapter.session_metadata["handoff_from"] = handoff
        if reconnect:
            server.conversations.reconnect(reconnect, adapter)
        else:
            atomic_write(directory / "meta.json", json.dumps({"title": session_title(title or text or agent, 60),
                                                              "created": time.time(),
                                                              **({"identity": place["runtime"]["identity"]}
                                                                 if ((place or {}).get("runtime") or {}).get("identity")
                                                                 else {})}))
            server.conversations.add(run, adapter, title=session_title(title or text or agent, 60), frontend=frontend)
        adapter.identity_changed = lambda: server.conversations.save_metadata(run)
        adapter.start(text, files)
        return run

    def sub_agents(self, server, kind: str | None, assistant: bool = False) -> Agents:
        """The sub-agents of a session `server` runs, in workspaces of this pool: of any kind
        this machine serves for the assistant's conversations (each kind has its
        configuration), else (an experiment's session) of the session's own kind only."""
        workspaces = self.available_workspaces()
        # (A sub-agent works somewhere: never in the kind without an environment.)
        served = tuple(name for name in workspaces.kinds() if workspaces.environment(name) is None)             if workspaces is not None else ()
        kinds = tuple(served) if assistant else ((kind,) if kind in served else ())
        return Agents(PoolPlace(self, server, kinds, assistant), sessions=server.conversations,
                      windows=workspaces.windows() if workspaces is not None else None,
                      max_depth=self.settings.get()["limits"]["agent_depth"])

    def _evict(self, server, runs, run) -> bool:
        """Make room for `run`: park the conversation among `runs` that has waited longest
        for the user (IDLE after its turn). It ends in this process, which gives its
        workspace back, and goes on in its own id with its next message (resume()).
        Whether one was parked (none is while all of them work)."""
        with self._reclaiming:
            idle = []
            for other in runs:
                conversation = server.conversations.get(other)
                if conversation is None:
                    with self._resident_runs_lock:
                        conversation = self._resident_runs.get(other)
                if other == run or conversation is None or conversation.status != "IDLE" or conversation._closing:
                    continue
                # IDLE before its first turn too, while its workspace starts: only a turn
                # that ended waits for the user.
                since = getattr(conversation, "waiting_since", None)
                if since is None:
                    continue
                idle.append((since, other, conversation))
            if not idle:
                return False
            _, other, conversation = min(idle, key=lambda item: item[0])
            self._note(run, "parking the conversation that waited longest, for its workspace")
            conversation.trace.emit("workspace_reclaimed", by=run)
            conversation.parked = True
            conversation.close()
            return True

    def _note(self, run, message):
        self.starting[run] = str(message)

    def authorize_mcp(self, config, tool=None):
        from ..services.connectors import authorize_connector

        authorize_connector(self.settings.get(), self.credentials, config, tool)

    def mcp_servers(self, *, active_on_demand=(), include_on_demand: bool = False) -> dict:
        """{name: client config} of the MCP servers the packages' host modules connect for the
        conversations (`mcp_servers(app)`: the app's connectors). Servers marked `on_demand = true`
        are excluded from eager startup unless explicitly requested via `active_on_demand` or
        `include_on_demand=True`."""
        from ..extensions import hosts
        from ..packages import activate

        from ..services.connectors import configured_servers
        servers = configured_servers(
            self.settings.get(),
            self.credentials,
            include_on_demand=include_on_demand,
            active_on_demand=active_on_demand,
        )
        catalog_connectors = [row for row in self.settings.get().get("connectors", [])
                              if row.get("enabled", True) and row.get("catalog")]
        if catalog_connectors and not any(hasattr(module, "mcp_servers") for _, module in hosts()):
            self.packages.ensure("commands", "app")
            activate(self.packages)
        for _, module in hosts():
            connect = getattr(module, "mcp_servers", None)
            if connect is not None:
                servers.update(connect(self))
        return servers

    def on_demand_mcp_servers(self) -> list[dict]:
        """Lightweight catalog of enabled `on_demand` MCP connectors not eagerly loaded at startup."""
        rows: list[dict] = []
        for record in self.settings.get().get("connectors", []):
            if not isinstance(record, dict) or not record.get("enabled", True) or record.get("catalog"):
                continue
            if not record.get("on_demand", False):
                continue
            cid = str(record.get("id") or "").strip()
            if cid:
                rows.append({
                    "id": cid,
                    "name": str(record.get("name") or cid),
                    "description": str(record.get("description") or record.get("name") or cid),
                })
        return rows

    def close(self):
        if self._workspaces is not None:
            self._workspaces.close()
        from ..extensions import modules

        for module in modules():
            closing = getattr(module, "close_app", None)
            if closing is not None:
                closing(self)


class AttachPlace(Attaching):
    """What the session host gives a conversation that asks for another environment
    (runtime/task/environments.py): a workspace of the app's pools, under the user's
    settings environments.attach and its rules."""

    def __init__(self, app: TaskHost, server, run_name: str):
        self.app, self.server, self.run_name = app, server, run_name

    def kinds(self):
        workspaces = self.app.workspaces
        return {row["value"]: row for row in workspaces.environments()
                if workspaces.environment(row["value"]) is None}

    def level(self, kind, runtime):
        access_pol = runtime.get("access") if isinstance(runtime, dict) else None
        if isinstance(access_pol, dict) and not access_mod.allows_environment_kind(access_pol, kind):
            return "never", False
        settings = self.app.settings
        values = settings.get()["environments"]
        rule = next((row for row in values["rules"] if row.get("kind") == kind), None)
        # Skipping confirmations is the user's own switch for their real mouse and keyboard:
        # this run's level, else the one they saved (never the schema's default).
        physical = (runtime.get("physical") or {}).get("level") or settings.remembered("physical", "level")
        return (rule["level"] if rule else values["attach"]), physical == "allow"

    def begin(self, conversation, kind, folder, cancelled):
        from harness.runtime.decision.prompts import assemble_prompt, features_for
        from harness.runtime.task.environments import Refused
        from ..bench import bench_spec, declares_channels

        app, workspaces = self.app, self.app.workspaces
        try:
            workspaces.require_choices(kind, conversation.config.runtime)
        except ChoiceRequired as error:
            raise Refused(f"{kind} needs the user's own choice first ({error.choice['section']}."
                          f"{error.choice['key']}: {error.choice['title']}). Tell them to set it in the settings; "
                          "go on without it meanwhile.") from None
        key = f"{self.run_name}+{kind}"
        directory = Path(conversation.directory) / "environments" / kind
        options, metadata = workspaces.bind(kind, directory, {"folder": folder} if folder else {})
        values = app.settings.get()
        tree = app.conversation_tree(values, kind)
        spec = bench_spec(tree["bench"])
        provider = workspaces.provider(kind)
        skills = list(dict.fromkeys([*provider.builtin_skills(kind), *provider.extra_skills(kind)]))
        runtime = (tree["overrides"]["agent"].get(spec.kind) or {}).get("runtime") or {}
        prompt = assemble_prompt(tree["overrides"]["agent"]["prompt"][spec.kind], skills,
                                 features=features_for(runtime, declares_channels(spec), embodiment=spec.kind),
                                 embodiment=spec.kind, own=True)
        app.packages.ensure("benches", workspaces.bench(kind), log=lambda message: None)
        worker = workspaces.acquire(key, kind, log=lambda message: app._note(key, message),
                                    evict=lambda runs: app._evict(self.server, runs, key), cancelled=cancelled,
                                    **({"options": options} if options else {}))
        app.starting.pop(key, None)
        env = SpaceEnvironment.for_worker(worker.endpoint, timeout=600, python=worker.python,
                                          approval_key=getattr(worker, "approval_key", None))
        return {"env": env, "embodiment": spec.kind, "task": "free", "skills": skills, "prompt": prompt,
                "metadata": metadata, "release": lambda: workspaces.release(key)}

    def agents(self):
        from harness.runtime.decision.prompts import assemble_prompt, features_for
        from ..bench import bench_spec, declares_channels

        values = self.app.settings.get()
        return {"mode": values["session"]["agents"], "depth": values["limits"]["agent_depth"],
                "prompt": self._agents_prompt(values)}

    def _agents_prompt(self, values):
        from harness.runtime.decision.prompts import assemble_prompt, features_for
        from ..bench import bench_spec, declares_channels

        kind = getattr(self, "kind", None)
        try:
            tree = self.app.conversation_tree(values, kind) if kind else None
            if tree is None:
                return ""
            spec = bench_spec(tree["bench"])
            runtime = (tree["overrides"]["agent"].get(spec.kind) or {}).get("runtime") or {}
            return assemble_prompt(tree["overrides"]["agent"]["prompt"][spec.kind], ["agents", "environments"],
                                   features=features_for(runtime, declares_channels(spec), embodiment=spec.kind),
                                   embodiment=spec.kind, only=["agents"])
        except (ValueError, KeyError, OSError):
            return ""


class PoolPlace(Place):
    """Where the sub-agents of the app's sessions run (runtime/task/delegation.py): each takes a
    workspace of the app's pool, like a conversation, until it ends."""

    why_not = "this session has no package-provided workspace lease"

    def __init__(self, app: TaskHost, server, kinds, assistant: bool):
        self.app, self.server, self.kinds, self.assistant = app, server, tuple(kinds), assistant

    def config(self, parent, kind, model):
        parent_rt = getattr(getattr(parent, "config", None), "runtime", None) or {}
        parent_access = parent_rt.get("access") if isinstance(parent_rt.get("access"), dict) else None
        if parent_access is not None and not access_mod.allows_environment_kind(parent_access, kind):
            raise ValueError(f"workspace kind {kind!r} is disabled by this identity's access policy")
        # The assistant's configuration of another kind (or model) is the app's to build.
        if self.assistant and (kind != parent.workspace_kind or model):
            parent_restricted = bool(
                getattr(parent, "shared_room", False)
                or getattr(parent, "authority", "owner") == "other"
            )
            config = self.app.config(
                model,
                kind,
                include_mcp=not parent_restricted,
                access_policy=parent_access,
            )
            # A sub-agent can propose while working. Its parent reflects on the result.
            library = config.runtime.get("library")
            if library:
                config.runtime = {**config.runtime, "library": {**library, "reflect": False}}
            if parent_access is not None:
                config.runtime = {**config.runtime, "access": access_mod.normalize_access(parent_access)}
            return config
        return None

    def begin(self, child, kind, cancelled):
        child_rt = getattr(getattr(child, "config", None), "runtime", None) or {}
        child_access = child_rt.get("access") if isinstance(child_rt.get("access"), dict) else None
        if child_access is not None and not access_mod.allows_environment_kind(child_access, kind):
            raise ValueError(f"workspace kind {kind!r} is disabled by this identity's access policy")
        app = self.app
        app.workspaces.require_choices(kind, child.config.runtime)
        identity = child.identity or {}
        run = f"{identity.get('session')}/{identity.get('agent')}"
        options, metadata = app.workspaces.bind(kind, child.directory, {}, child.parent)
        child.workspace_kind, child.workspace_options = kind, options
        child.session_metadata = {"workspace": metadata} if metadata else {}
        worker = app.workspaces.acquire(run, kind, log=lambda message: app._note(run, message),
                                        evict=lambda runs: app._evict(self.server, runs, run), cancelled=cancelled,
                                        **({"options": options} if options else {}))
        app.starting.pop(run, None)
        app._kinds[run] = kind
        child.config.environment = {**child.config.environment, "endpoint": worker.endpoint}
        child.env = SpaceEnvironment.for_worker(worker.endpoint, timeout=600, python=worker.python,
                                                approval_key=getattr(worker, "approval_key", None))
        if worker.python and worker.python != sys.executable:
            child.config.runtime = {**child.config.runtime, "python": worker.python}
        return lambda: app.workspaces.release(run)


def profile_paths() -> dict:
    from ..extensions import modules

    found = {}
    for module in modules():
        for name, path in (getattr(module, "profiles", None) or {}).items():
            found.setdefault(name, (path,))
    return found


def profiles() -> dict:
    """The conversation profiles the packages give ({name: path} as `profiles` of their host
    modules, harness/extensions.py), read: {name: {"description", "skills", "prompt"}}
    (PROFILE_KEYS; the prompt as its text). The first package to give a name has it."""
    return {name: load_profile(paths[0]) for name, paths in profile_paths().items()}


def load_profile(path) -> dict:
    """A conversation profile's file (PROFILE_KEYS), its prompt read; ValueError says what is wrong."""
    path = Path(path)
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"profile {path}: {error}") from None
    unknown = set(data) - set(PROFILE_KEYS)
    if unknown:
        raise ValueError(f"profile {path}: unknown keys {sorted(unknown)} (it has {', '.join(PROFILE_KEYS)})")
    skills = data.get("skills", [])
    if not isinstance(skills, list) or not all(isinstance(name, str) for name in skills):
        raise ValueError(f"profile {path}: skills is a list of skill names")
    prompt = (path.parent / data["prompt"]).read_text(encoding="utf-8").strip() if data.get("prompt") else ""
    return {"description": str(data.get("description", "")), "skills": list(skills), "prompt": prompt}


class TaskHandler(Handler):
    # A skill's .zip comes in the body.
    body_limits = {"/api/app/packages/install": 40 * 1024 * 1024}

    def get_app(self, query):
        self._json(self.server.app.status())

    def get_app_found(self, query):
        """The first run, for a page (onboarding.py): the sources of a model on this computer,
        whether the first run is still to do, the agents of other products that can be
        brought over, and whether the host starts at login."""
        from .. import onboarding
        from ..extensions import first
        from . import login

        directory = self.server.app.directory
        find = first("elsewhere")
        try:
            elsewhere = [row["kind"] for row in find()] if find is not None else []
        except (OSError, ValueError):
            elsewhere = []
        try:
            background = bool(login.autostart())
        except (OSError, RuntimeError, ValueError):
            background = None
        self._json({**onboarding.found(directory, wait=False), "needed": onboarding.needed(directory), "elsewhere": elsewhere,
                    "background": background, "providers": providers.described(), "next": onboarding.next_steps()})

    def post_app_onboard(self, body):
        """Try the chosen source with one call and keep it when it answers (set_model)."""
        self._json(self.server.app.set_model(body))

    def post_app_onboarded(self, body):
        """The first run was gone through; {"background": bool} also sets whether the host
        starts at login (the system's login item is the one truth of it)."""
        from .. import onboarding
        from . import login

        if isinstance(body.get("background"), bool):
            login.autostart(body["background"])
        onboarding.done(self.server.app.directory)
        self._json({"ok": True})

    def get_app_agents(self, query):
        from ..extensions import modules

        self._json({"agents": [agent for module in modules()
                               for agent in getattr(module, "agents", lambda: [])()]})

    def get_app_mcp(self, query):
        """The MCP servers the user connected (host/connectors.py)."""
        from . import connectors

        self._json({"servers": connectors.mcp_servers(self.server.app.directory)})

    def get_app_mcp_directory(self, query):
        """The MCP servers to add in one step (host/mcp_directory.py): {categories, chosen},
        and with `q`, what matches it, of the chosen ones and of the official MCP Registry."""
        from . import mcp_directory

        directory = self.server.app.directory
        words = (query.get("q") or [""])[0]
        found = mcp_directory.search(words, directory=directory) if words.strip() else \
            {"chosen": mcp_directory.entries(directory), "registry": [], "problem": ""}
        self._json({"categories": [{"id": key, "en": en, "zh": zh} for key, en, zh in mcp_directory.CATEGORIES],
                    **found})

    def post_app_mcp(self, body):
        """{action: add | update | remove | enable | disable | tools | test | parse | signin |
        signout, name, ...}: the servers after it, and `result` (test: the server's tools;
        parse: the servers of `json`, not added; install: a server of the directory (`name`,
        or `entry` from its search) with its `values`, and `sign_in` when it asks for one;
        signin: the address to open in a browser, whose outcome the servers' `auth` says;
        with `open`, install and signin open it in this computer's browser themselves). add takes `command` (with `args`) or `url`,
        and `env`, `headers`, `tools`, `title`, `auth` (without `name` it is named after what
        it is); update takes what changes of these; tools takes `off`, the tools turned off."""
        from . import connectors

        directory = self.server.app.directory
        action, name = body.get("action"), body.get("name")
        if action == "add":
            result = connectors.mcp_add(name, command=body.get("command"), args=body.get("args") or (),
                                        url=body.get("url"), env=body.get("env"), headers=body.get("headers"),
                                        tools=body.get("tools"), title=body.get("title"),
                                        timeout=body.get("timeout_seconds"), auth=body.get("auth"),
                                        on_demand=bool(body.get("on_demand", False)),
                                        directory=directory)
        elif action == "update":
            result = connectors.mcp_update(name, title=body.get("title"), command=body.get("command"),
                                           args=body.get("args"), url=body.get("url"), env=body.get("env"),
                                           headers=body.get("headers"), timeout=body.get("timeout_seconds"),
                                           on_demand=body.get("on_demand"),
                                           directory=directory)
        elif action == "on_demand":
            result = connectors.mcp_on_demand(name, bool(body.get("on_demand", True)), directory)
        elif action == "tools":
            result = connectors.mcp_tools(name, body.get("off") or (), directory)
        elif action == "parse":
            result = connectors.mcp_from_json(body.get("json"), directory)
        elif action == "install":
            from . import mcp_directory

            result = mcp_directory.install(name, entry=body.get("entry"), values=body.get("values"),
                                           title=body.get("title"), open_browser=bool(body.get("open")),
                                           directory=directory)
        elif action == "signin":
            result = connectors.mcp_sign_in(name, directory, open_browser=bool(body.get("open")))
        elif action == "signout":
            result = connectors.mcp_sign_out(name, directory)
        elif action == "remove":
            result = connectors.mcp_remove(name, directory)
        elif action in ("enable", "disable"):
            result = connectors.mcp_enable(name, action == "enable", directory)
        elif action == "test":
            result = connectors.mcp_test(name, directory)
        else:
            raise Problem(f"no action {action!r} for MCP servers", "the actions are add, update, remove, enable, "
                          "disable, tools, test, parse, install, signin and signout", code="no_action")
        self._json({"servers": connectors.mcp_servers(directory), "result": result})

    def get_app_acp(self, query):
        """The agents that can be connected over ACP (host/connectors.py agents()): those
        found here and those connected; with registry=1 the ACP Registry's too."""
        from . import connectors

        registry = (query.get("registry") or [""])[0] in ("1", "true")
        self._json({"agents": connectors.agents(registry=registry, wait=False)})

    def post_app_acp(self, body):
        """{action: add | remove | test | refresh | sign_in, id | name, argv, env, method}: the
        agents after it and `result`. add: `name` of the ACP Registry, or `name` with `argv`
        for a command of the user's own; test: one word from it; refresh: read the ACP
        Registry again; sign_in: the ways the agent offers to sign in through it, or with
        `method` that one now (the agent opens a page; the answer comes when its user is
        through)."""
        from . import connectors

        action = body.get("action")
        name = body.get("id") or body.get("name")
        if action == "add":
            result = connectors.agent_add(name, body.get("argv"), env=body.get("env") or ())
        elif action == "remove":
            result = connectors.agent_remove(name)
        elif action == "test":
            result = connectors.agent_test(name, self.server.app.directory)
        elif action == "refresh":
            result = connectors.registry_refresh()
        elif action == "update":
            result = connectors.agent_update(name, force=bool(body.get("force")))
        elif action == "sign_in":
            result = connectors.agent_sign_in(name, body.get("method") or None)
        else:
            raise Problem(f"no action {action!r} for agents", "the actions are add, remove, test, refresh, update and "
                          "sign_in", code="no_action")
        self._json({"agents": connectors.agents(registry=bool(body.get("registry") or action in ("refresh", "update")),
                                                wait=False), "result": result})

    def get_app_agent_models(self, query):
        """What an ACP agent declares (onboarding.offered): its models, the model it is set
        to, and the effort levels of `model` (of that one without it). No prompt is sent."""
        from .. import onboarding

        identifier = (query.get("agent") or [""])[0]
        if not providers.is_agent(identifier):
            raise ValueError("choose an installed ACP adapter")
        refresh = (query.get("refresh") or [""])[0] in ("1", "true", "yes")
        self._json(onboarding.offered(self.server.app.directory, identifier,
                                      (query.get("model") or [""])[0] or None, refresh=refresh))

    def get_app_models(self, query):
        app = self.server.app
        self._json({"models": [app._named(row) for row in app.models()], "path": str(app.directory / "models.json")})

    def post_app_models(self, body):
        """{action: save | enable | remove, ...} as the model list takes them (model_list.models);
        {action: "use", provider, model, base_url}: the entry of that model of a source, kept
        first when it is not in the list yet, as its source describes it (its name, its effort
        levels); `entry` is it. {action: "describe", id}: an entry kept before its source was
        asked gets its effort levels (and its name) from the source now."""
        app = self.server.app
        if body.get("action") == "use":
            from .. import model_list, onboarding

            wanted = onboarding.entry_of(body)
            row = next((item for item in app.models() if all(item.get(key) == wanted[key] for key in wanted)), None)
            if row is None or not row.get("enabled", True):
                if row is not None:
                    kept = {**row, "enabled": True}
                elif body.get("fast") and providers.is_agent(wanted["provider"]):
                    # Instant switch: use cached ACP metadata if warm, otherwise save immediately
                    # and let the UI's background `describe` hydrate options via the warm probe session.
                    cached = onboarding.cached_described(wanted)
                    if cached is not None:
                        kept = cached
                    else:
                        given_name = str(body.get("name") or "").strip()
                        kept = {**wanted, **({"name": given_name} if given_name else {})}
                else:
                    kept = onboarding.described(app.directory, wanted)
                rows = app.models({"action": "save", **{key: value for key, value in kept.items() if key != "id"}})
                wanted = {name: kept[name] for name in ("provider", "model", "base_url")}
                row = next(item for item in rows if item["id"] == model_list.entry(wanted)["id"])
            return self._json({"models": [app._named(item) for item in app.models()], "entry": app._named(row)})
        if body.get("action") == "describe":
            from .. import model_list, onboarding

            row = next((item for item in app.models() if item["id"] == body.get("id")), None)
            migrated = None
            try:
                found = onboarding.offered(app.directory, row["provider"], row["model"]) if row else None
            except Exception:  # noqa: BLE001 - the entry stays as it is
                found = None
            if found and row:
                at = found.get("current") if row["model"] == "default" else row["model"]
                known = next((item for item in found["models"] if item["id"] == at), None)
                next_model = row["model"]
                if known is None and providers.is_agent(row["provider"]):
                    parsed = model_list.parse_legacy_cursor_model(row["model"])
                    if parsed:
                        hit = next((item for item in found["models"] if item["id"] == parsed[0]), None)
                        if hit is not None:
                            known = hit
                            next_model = parsed[0]
                known = known or {}
                is_ag = providers.is_agent(row["provider"])
                catalog_efforts = list(known.get("efforts") or ())
                efforts = found["efforts"] if is_ag else (catalog_efforts or list(row.get("efforts") or ()))
                options = list(found.get("options") or ()) if is_ag else list(row.get("options") or ())
                effort_labels = dict(found.get("effort_labels") or {}) if is_ag else dict(row.get("effort_labels") or {})
                if is_ag:
                    effort_default = found.get("effort_default")
                else:
                    raw_default = known.get("effort_default") if catalog_efforts else row.get("effort_default")
                    effort_default = (
                        raw_default
                        if isinstance(raw_default, str) and raw_default and raw_default != "default" and raw_default in efforts
                        else None
                    )
                raw_win = known.get("context_window") if not is_ag else None
                context_window = (
                    int(raw_win)
                    if isinstance(raw_win, (int, float)) and not isinstance(raw_win, bool) and int(raw_win) > 0
                    else row.get("context_window")
                )
                # its own name where it had none of its own (kept under its bare id)
                name = known.get("name") if known.get("name") and row["name"] in (row["model"], next_model) and row["model"] != "default" else row["name"]
                if (efforts != row.get("efforts") or name != row["name"]
                        or options != (row.get("options") or [])
                        or effort_labels != (row.get("effort_labels") or {})
                        or effort_default != row.get("effort_default")
                        or context_window != row.get("context_window")
                        or next_model != row["model"]):
                    updated = {
                        **row,
                        "model": next_model,
                        "efforts": efforts,
                        "name": name,
                        **({"options": options} if options else {}),
                        **({"effort_labels": effort_labels} if effort_labels else {}),
                        **({"effort_default": effort_default} if effort_default else {}),
                        **({"context_window": context_window} if context_window else {}),
                    }
                    if not options:
                        updated.pop("options", None)
                    if not effort_labels:
                        updated.pop("effort_labels", None)
                    if not effort_default:
                        updated.pop("effort_default", None)
                    try:
                        saved_rows = app.models({"action": "save", **updated})
                    except ValueError:
                        # If clean base model already exists separately, still refresh metadata on this row
                        updated["model"] = row["model"]
                        saved_rows = app.models({"action": "save", **updated})
                    if updated["model"] != row["model"]:
                        new_id = model_list.entry({k: updated[k] for k in ("provider", "model", "base_url")})["id"]
                        if any(item["id"] == new_id for item in saved_rows):
                            migrated = {"from": row["id"], "to": new_id}
                            try:
                                cfg_cur = providers.load(app.directory)
                                if cfg_cur.get("provider") == row["provider"] and cfg_cur.get("model") == row["model"]:
                                    providers.save(app.directory, {**cfg_cur, "model": updated["model"]})
                            except Exception:  # noqa: BLE001
                                pass
            return self._json({"models": [app._named(item) for item in app.models()],
                               **({"migrated": migrated} if migrated else {})})
        self._json({"models": [app._named(row) for row in app.models(body)]})

    def get_app_models_settings(self, query):
        self._file(Path(__file__).parents[1] / "builtin" / "model-settings.js", "text/javascript; charset=utf-8")

    def get_app_models_catalog(self, query):
        identifier = (query.get("provider") or [""])[0]
        if identifier.startswith("acp:"):
            return self.get_app_agent_models({**query, "agent": [identifier]})
        from .. import onboarding

        app = self.server.app
        app.credentials.load()
        refresh = (query.get("refresh") or [""])[0] in ("1", "true", "yes")
        self._json(onboarding.offered(app.directory, identifier,
                                      (query.get("model") or [""])[0] or None, refresh=refresh))

    def post_app_models_catalog(self, body):
        """List models offered by `provider`, optionally using transient `base_url` / `key`
        from an unsaved setup form without persisting credentials or polluting cache."""
        identifier = str(body.get("provider") or "").strip()
        model = str(body.get("model") or "").strip() or None
        from .. import onboarding

        app = self.server.app
        if identifier.startswith("acp:"):
            return self._json(onboarding.offered(app.directory, identifier, model))
        app.credentials.load()
        self._json(onboarding.offered(
            app.directory, identifier, model,
            base_url=str(body.get("base_url") or "").strip() or None,
            key=str(body.get("key") or "").strip() or None,
        ))

    def post_app_model(self, body):
        self._json(self.server.app.set_model(body))

    def post_app_model_test(self, body):
        """Try a source of the model with one real call and keep nothing: no model list
        entry, no default, no key ({provider, model, base_url, key}, as onboard takes them).
        {"ok": True, "seconds", "reply"}, or {"ok": False, "detail", "error", "fix", "code"}
        in the words of the first run (onboarding.refused)."""
        from .. import onboarding
        from ..problems import explain

        try:
            tried = onboarding.tryout(self.server.app.directory, body, str(body.get("key") or "").strip() or None)
        except Exception as error:  # noqa: BLE001 - whatever the try raised is the answer
            problem = explain(error)
            return self._json({"ok": False, "detail": problem.reason, "error": problem.reason, "fix": problem.fix,
                               "code": problem.code, **onboarding.sign_in_offer(body.get("provider"), problem)})
        self._json({"ok": True, "detail": f"answered in {tried['seconds']} s", **tried})

    def post_tasks(self, body):
        confirmation = {"always": "always", "never": "never"}.get(body.get("confirmation"))
        self._json({"run": self.server.app.start(self.server, body.get("text"), body.get("model"), confirmation,
                                                 body.get("workspace") or None, body.get("runtime") or None,
                                                 body.get("files") or (), body.get("reasoning_effort"),
                                                 body.get("profile") or None,
                                                 agent=body.get("agent"), folder=body.get("folder"),
                                                 isolation=body.get("isolation"), frontend=body.get("frontend"),
                                                 mcp_tools=body.get("mcp_tools") or (),
                                                 model_entry=body.get("model_entry"),
                                                 model_options=body.get("model_options") or None,
                                                 library=body.get("library"), budget=body.get("budget"),
                                                 space=body.get("space") or None, ssh=body.get("ssh") or None)})

    def post_conversations_message(self, body):
        """A message to a conversation the host parked for its workspace continues it first."""
        run = self.server.conversations.resolve(body.get("run"))
        conversation = self.server.conversations.get(run) if run else None
        if getattr(conversation, "parked", False) and conversation.status in ("FINISHED", "ERROR"):
            self.server.app.resume(self.server, run)
        super().post_conversations_message(body)

    def post_sessions_resume(self, body):
        run = self.server.app.resume(self.server, body.get("id") or None)
        found = self.server.conversations.session_of(run)
        self._json({"run": run, "id": found[0] if found else None})

    def post_conversations_handoff(self, body):
        source = self.server.conversations.resolve(body.get("run"))
        if source is None:
            self.server.directory(body.get("run"))
            source = body["run"]
        current = self.server.conversations.get(source)
        metadata = getattr(current, "session_metadata", {})
        agent, context = body.get("agent"), str(body.get("context") or "").strip()
        if not context or not isinstance(agent, str) or not agent:
            raise ValueError("handoff requires an agent and the context approved by the user")
        if getattr(current, "status", None) in ("RUNNING", "WAITING_FOR_CONFIRMATION", "WAITING_FOR_INPUT"):
            raise ValueError("stop the active turn before handing off")
        if agent == "harness":
            folder = metadata.get("project") or (metadata.get("workspace") or {}).get("folder")
            run = self.server.app.start(self.server, context, workspace=getattr(current, "workspace_kind", None),
                                        folder=folder if getattr(current, "workspace_kind", None) == "project" else None)
            conversation = self.server.conversations[run]
            conversation.session_metadata = {"handoff_from": source, "project": metadata.get("project")}
            self.server.conversations.save_metadata(run)
        else:
            run = self.server.app.start_external(
                self.server, agent, context, (), body.get("folder") or metadata.get("project"),
                body.get("isolation"), body.get("frontend"), None, None, handoff=source)
        self._json({"run": run})

    def get_sessions_import(self, query):
        from ..extensions import first
        from ..providers import transcript_provider_list

        self._json({
            "available": first("import_session") is not None,
            "providers": transcript_provider_list(),
        })

    def post_sessions_import(self, body):
        from ..core import atomic_write
        from ..extensions import first
        from .sessions import history

        importer = first("import_session")
        if importer is None or not isinstance(body.get("file"), str) or not body["file"]:
            raise ValueError("enable the external-agents package and choose one native transcript")
        app = self.server.app
        with app._external_start_lock:
            directory = app.conversations_dir / runs.new_name()
            adapter = importer(directory, body.get("provider"), body["file"], body.get("follow") is True)
            rows = self.server.conversations.sessions()
            index = self.server.conversations.index
            rows += history(index, skip={row["id"] for row in rows}) if index else []
            fields = ("kind", "adapter_id", "external_id", "cwd")
            duplicate = next((row for row in rows if all(
                row["metadata"].get(key) == adapter.session_metadata.get(key) for key in fields)), None)
            if duplicate is not None:
                # The new trace is still empty and belongs to this request.
                (directory / "events.jsonl").unlink()
                directory.rmdir()
                return self._json({"run": duplicate["run"], "id": duplicate["id"], "duplicate": True})
            name = session_title(f"{body['provider']} {adapter.session_metadata['external_id']}", 60)
            atomic_write(directory / "meta.json", json.dumps({"title": name, "created": time.time()}))
            run = directory.relative_to(self.server.root).as_posix()
            identifier = self.server.conversations.add(run, adapter, title=name, frontend="import")
            adapter.start("", ())
        self._json({"run": run, "id": identifier, "duplicate": False})

    def post_sessions_discover(self, body):
        from ..extensions import first

        discover = first("discover_sessions")
        agent = str(body.get("agent") or "")
        if discover is None or not agent or not (body.get("folder") or agent.startswith("cloud:")):
            raise ValueError("choose a configured agent and project directory")
        self._json(discover(agent, body.get("folder"), body.get("cursor")))

    def post_sessions_observe(self, body):
        agent, identifier = body.get("agent"), body.get("external_id")
        if (not isinstance(agent, str) or not agent.startswith(("cloud:", "acp:")) or not isinstance(identifier, str)
                or not identifier or len(identifier) > 256):
            raise ValueError("choose an ACP or cloud adapter and an external session ID")
        with self.server.app._external_start_lock:
            run = self.server.app.start_external(self.server, agent, "", (), body.get("folder"), None,
                                                 body.get("frontend"), None, None, observe=identifier)
        self._json({"run": run})

    def post_conversations_reconnect(self, body):
        from .sessions import history

        if body.get("released") is not True:
            raise ValueError("confirm the previous controller has stopped before reconnecting")
        app = self.server.app
        with app._external_start_lock:
            active = self.server.conversations.sessions()
            index = self.server.conversations.index
            rows = active + (history(index, skip={row["id"] for row in active}) if index else [])
            row = next((row for row in rows if body.get("run") in (row["run"], row["id"])), None)
            if row is None or row["live"]:
                raise ValueError("the original session must be known and disconnected")
            metadata = row["metadata"]
            name = body.get("agent") or metadata.get("adapter_id")
            if not isinstance(name, str) or not name.startswith("acp:") or not metadata.get("external_id"):
                raise ValueError("original session recovery needs an ACP adapter and native session ID")
            if metadata.get("kind") == "acp" and name != metadata.get("adapter_id"):
                raise ValueError("use the original adapter to reconnect an ACP session")
            if metadata.get("kind") not in ("acp", "observed"):
                raise ValueError("this source does not support ACP recovery")
            run = app.start_external(self.server, name, "", (), metadata.get("cwd"), None,
                                     row["frontend"], None, None, reconnect=row)
        self._json({"run": run, "id": row["id"]})

    def get_app_screen(self, query):
        run = (query.get("run") or [""])[0] or None
        try:
            image = self.server.app.workspaces.screen(run)
        except (OSError, ValueError, KeyError) as error:
            return self._error(HTTPStatus.SERVICE_UNAVAILABLE, f"no screen: {error}")
        if image is None:
            return self._error(HTTPStatus.SERVICE_UNAVAILABLE, "no workspace of this conversation is running")
        self._send(HTTPStatus.OK, image, "image/jpeg")

    def get_app_environments(self, query):
        self._json(self.server.app.environments((query.get("model_entry") or [""])[0] or None))

    def get_app_log(self, query):
        """The last lines of a log of the data folder's logs/ (default host.log; `name`: another
        one there, as a Problem's `log` names it): {path, lines}. A page shows it in its
        window, wherever the host is."""
        name = Path((query.get("name") or ["host.log"])[0] or "host.log").name
        try:
            count = max(1, min(int((query.get("lines") or ["200"])[0]), 5000))
        except ValueError:
            raise Problem("lines is a number", code="log_lines") from None
        folder = self.server.app.directory / "logs"
        path = folder / (name if name.endswith(".log") else f"{name}.log")
        if not path.is_file():
            raise Problem(f"no log {path.name} in {folder}", "the session host writes host.log when it starts",
                          code="no_log")
        with path.open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - count * 400))
            lines = stream.read().decode("utf-8", "replace").splitlines()[-count:]
        self._json({"path": str(path), "lines": lines})

    def get_app_settings(self, query):
        from ..extensions import public_chat_commands, ui_plugins
        from ..settings import catalog, described

        self._json({"values": self.server.app.settings.get(), "schema": described(), "catalog": catalog(),
                    "ui_plugins": ui_plugins(), "chat_commands": public_chat_commands(surface="app")})

    def post_app_settings(self, body):
        self._json({"values": self.server.app.settings.update(body)})

    def get_app_learning(self, query):
        self._json(self.server.app.progress(self.server, (query.get("run") or [""])[0]))

    def get_app_skills(self, query):
        self._json(self.server.app.skills())

    def post_app_skills_switch(self, body):
        self._json(self.server.app.switch_skill(str(body.get("name")), bool(body.get("on"))))

    def get_app_packages(self, query):
        self._json(self.server.app.packages_state())

    def get_app_packages_search(self, query):
        try:
            found = self.server.app.packages.search((query.get("q") or [""])[0])
            self._json({"results": [{**row, "shown": describe(row)} for row in found]})
        except RegistryError as error:
            self._json({"results": [], "error": str(error)})

    def get_app_packages_info(self, query):
        found = self.server.app.packages.info((query.get("name") or [""])[0])
        self._json({**found, "shown": describe(found)})

    def post_app_packages_install(self, body):
        self._json(self.server.app.install_packages(body))

    def post_app_packages_remove(self, body):
        self.server.app.packages.remove([str(body.get("name"))], log=lambda message: None)
        self._json(self.server.app.packages_state())

    def post_app_packages_update(self, body):
        self.server.app.packages.update(body.get("names") or [], log=lambda message: None)
        self._json(self.server.app.packages_state())

    def post_app_packages_enable(self, body):
        self.server.app.packages.enable(str(body.get("name")), bool(body.get("on")))
        self._json(self.server.app.packages_state())

    def post_conversations_agents(self, body):
        """Switch sub-agents on for a running conversation (the user's own switch)."""
        self._conversation(body).enable_agents()
        self._json({"ok": True})

    def post_app_takeover(self, body):
        self._conversation(body).pause()
        self._json({"ok": True})

    def post_app_handback(self, body):
        self._conversation(body).send_message(HANDBACK)
        self._json({"ok": True})


class TaskServer(Server):
    """The GUI's server with the app's routes, over the app's conversations."""

    page = "app.html"
    handler_class = TaskHandler

    def __init__(self, address, app: TaskHost, token: str | None = None):
        self.app = app
        super().__init__(address, app.directory, token=token)

    def sub_agents(self, kind):
        return self.app.sub_agents(self, kind)

    def workspace_kind(self, bench, worker=None):
        return self.app.workspaces.kind_of(bench, worker)

    def model_changed(self, run, changed):
        self.app.model_changed(self, run, changed)

    def info(self) -> dict:
        return {**super().info(), "app": True, "handback": HANDBACK}

    def workspace(self, request: dict, experiment):
        """A workspace of the kind the conversation asked for (POST /api/conversations {workspace}),
        from the app's pool, for an experiment of the bench that serves it."""
        kind = request.get("workspace")
        if not kind:
            return None
        workspaces = self.app.workspaces
        kind = workspaces.kind(kind)
        workspaces.require_choices(kind)
        if workspaces.bench(kind) != experiment.bench:
            raise ValueError(f"a {kind} workspace runs the {workspaces.bench(kind)} bench; this experiment runs "
                             f"{experiment.bench}")
        key = f"session-{secrets.token_hex(4)}"
        worker = workspaces.acquire(key, kind, log=lambda message: None)
        return {"kind": kind, "endpoint": worker.endpoint,
                "environment": SpaceEnvironment.for_worker(worker.endpoint, timeout=600, python=worker.python,
                                                           approval_key=getattr(worker, "approval_key", None)),
                "python": worker.python if worker.python != sys.executable else None,
                "release": lambda: workspaces.release(key)}
