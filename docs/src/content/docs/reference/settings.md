---
title: "Settings"
description: "The keys of ~/.harness/config.toml: every section and key, its values and default, and what it does."
---

Your settings are kept in one file, `~/.harness/config.toml` (or `config.toml` in
`$HARNESS_DATA` when it is set), with your model and keys. `harness` writes it on its
first run; the app's **Settings** page and the terminal interface change it, and you can
edit it by hand. A file holds only the values that were changed; every other key has its
default. A value that no longer passes its check falls back to the default.

```toml
[model]
provider = "openrouter"
model = "deepseek/deepseek-v4.1-flash"
reasoning_effort = "low"

[keys]
OPENROUTER_API_KEY = "sk-or-..."

[limits]
max_steps = 30

[[physical.rules]]
level = "allow"
app = "code"
```

Each key below is written `section.key`: `limits.max_steps` is `max_steps` under
`[limits]`. The rules of the two graded policies are lists of tables
(`[[physical.rules]]`, `[[privacy.rules]]`).

`/settings` in `harness` lists every key, those packages add too, and changes one;
it refuses a value outside its bounds with the reason.

## model and keys

| Key | Values (default) | What it does |
|---|---|---|
| `model.provider` | a provider of [Models and providers](/docs/configure/models/) (default `openrouter`) | who serves the model |
| `model.model` | the provider's model id (default `deepseek/deepseek-v4.1-flash`) | the model the agent uses |
| `model.base_url` | an address (default none) | another endpoint for the provider, such as a proxy; required for `custom` |
| `keys.<VARIABLE>` | the key | a provider's or a connector's key, by the name of its variable (`OPENROUTER_API_KEY`); a key in the environment wins |

The other `model` keys, its advanced settings, are listed under [model](#model) below.

## packages

| Key | Values (default) | What it does |
|---|---|---|
| `packages.auto_install` | `official`, `ask`, `off` (default `official`) | what happens when a task needs something no installed package provides: install it from the official registry, ask first, or stop and say which package to install |
| `packages.registry` | an https address or a folder (default empty: the official registry) | where packages come from; `HARNESS_REGISTRY` wins |

The packages you installed and the projects you trusted are kept under `[packages]` too;
`the-harness install` and `the-harness remove` change them ([Packages](/docs/configure/packages/)).

### When a change takes effect

| Settings | Take effect |
|---|---|
| `model`, `approvals`, `limits`, `personal`, `search`, and `computer` keys that shape a conversation (`mode`, `monitor`, `max_side`, `step_limit`, the browser and virtual machine keys) | when the next conversation starts; a conversation that runs keeps the values it started with |
| `computer.workspaces`, `computer.chromes`, `computer.displays`, `workspace.workers` | at once: the pool of workspaces follows them |
| `physical`, `privacy` | at once: the workers read them each time they change |
| `general` | on the app's page at once; `open_browser` the next time the app starts |
| `data.keep_days` | the next time the app starts |
| `app.update` | at once |

See [Permissions](/docs/configure/permissions/) for how the physical-input and window-details
levels and their rules work, and [CLI workspaces](/docs/use/cli/) for the Settings page.

## general

| Key | Values (default) | What it does |
|---|---|---|
| `general.language` | `system`, `zh`, `en`, or a shipped community language such as `ja` (default `system`) | the language of the app's page; `system` follows the browser, and a community language reads `packages/app/ui/static/locales/<code>.json`, falling back to English for strings it lacks. A code typed into `config.toml` or set with `harness config set` works too |
| `general.theme` | `system`, `light`, `dark` (default `system`) | light or dark page; `system` follows the computer |
| `general.open_browser` | `true`, `false` (default `true`) | open the app's page in the browser when the app starts |
| `general.notifications` | `true`, `false` (default `true`) | a notification when the agent asks something or finishes, while the page is in the background |
| `general.thinking` | `collapsed`, `expanded`, `hidden` (default `collapsed`) | how the model's thinking shows in a chat: folded into one line (click it or press Ctrl+O to read it), open while it streams, or not at all |

## terminal

| Key | Values (default) | What it does |
|---|---|---|
| `terminal.editor_mode` | `normal`, `vim` (default `normal`) | how the terminal chat's input box is edited: `normal` (the readline keys) or `vim` (its modes, motions and operators); applies at once ([Use the terminal](/docs/use/terminal/#customize-the-keys)) |

## model

| Key | Values (default) | What it does |
|---|---|---|
| `model.reasoning_effort` | `default`, `low`, `medium`, `high` (default `default`) | how much the model reasons before it answers; `default` keeps the provider's. More is slower and costs more |
| `model.max_output_tokens` | 0 to 200000 (default 0) | the longest reply, in tokens; 0 keeps the harness's default |
| `model.checker` | text, at most 200 characters (default empty) | a model of the same provider that checks the result; empty uses the model itself |
| `model.vision` | text, at most 200 characters (default empty) | a model of the same provider that reads images, asked to describe a view when the main model reads none; empty: such a model is told the view was not sent and works from text |
| `model.think_while_acting` | `default`, `on`, or `off` | Accepted for older configurations; it has no effect. Every program runs as a unit and the model's turn is its own while one runs. |
| `model.think_interval` | 0 to 600 seconds | Retained for older configurations. |

## session

| Key | Values (default) | What it does |
|---|---|---|
| `session.environment` | `ask`, `last` or a workspace kind (default `ask`) | where a new conversation works when none is named: `ask` asks at the start of every conversation, with the last choice highlighted; `last` takes the last choice without asking; a kind (`none`, `project`, `browser`, `apps`, `desktop`, `display`) always takes that one. Where nobody can be asked, `ask` is an error that names the option |
| `session.agents` | `off`, `on` (default `off`) | sub-agents in new conversations: `off` does not load their calls and prompt (you can switch them on in a conversation, and the agent may ask you to); `on` loads them from the start, as deep as `limits.agent_depth` allows |

## environments

| Key | Values (default) | What it does |
|---|---|---|
| `environments.attach` | `never`, `ask_each`, `ask_once_session`, `allow` (default `ask_once_session`) | when an agent may take another environment into its conversation, where no rule says otherwise. Each attachment and its reason is shown and recorded whether or not it asked. With `physical.level = "allow"` it does not ask; `never` still refuses. Applies at once |
| `environments.rules` | a list of `{level, kind}` (default empty) | a level for one environment kind (`desktop`, `apps`, `display`, `browser`, `project`); it wins over `environments.attach`. Applies at once |

## approvals

| Key | Values (default) | What it does |
|---|---|---|
| `approvals.mode` | `plan`, `ask`, `auto`, `full` (default `auto`) | the permission mode a new conversation starts in (applies to owner-directed turns): `plan` reads and plans only; `ask` asks before every edit and command; `auto` runs reversible workspace actions and asks for out-of-bounds or credential steps; `full` runs owner turns without approval prompts while keeping desktop yield, interactive login, autonomous, and non-owner guards |
| `approvals.ask` | `sensitive`, `programs` (default `sensitive`) | Sensitive operations, those the environment performing them recognizes ([Permissions](/docs/configure/permissions/#approvals) lists which check), require one approval per request. `programs` also requires approval before each program. **Ask before acting** overrides the setting for one conversation. A saved `limits.ask_before_acting = true` is read as `programs` |
| `approvals.programs` | `never`, `ask_each`, `ask_once_session`, `allow` (default `allow`) | what a program of the agent may do on this computer beyond its own folder (run a command, reach the network, write a file elsewhere), where no rule says otherwise: never, ask each time, ask once per conversation and kind (a command's program, a host, a folder), allow. Reading is not asked about; a file of credentials and deleting always are. When you skip confirmations (`physical.level allow`) it does not ask; `never` still refuses |
| `approvals.rules` | a list of at most 200 rules (default none) | each rule `{level, action, match}` sets a level for one kind of step: `action` is `command`, `network` or `write`, `match` a glob on the command's program, the host or the folder; it wins over `approvals.programs` |
| `approvals.timeout_minutes` | 0 to 10080 (default 0) | minutes an approval request waits for an answer before it is cancelled; 0: it waits as long as it takes |

## instructions

| Key | Values (default) | What it does |
|---|---|---|
| `instructions.load` | `all`, `user`, `off` (default `all`) | the [instruction files](/docs/configure/instructions/) a new conversation reads: yours (`~/.harness/AGENTS.md`) and the project's (`AGENTS.md` from its root down to the folder), yours only, or none |
| `instructions.files` | names, comma-separated (default `AGENTS.override.md, AGENTS.md, CLAUDE.md`) | the names tried in each directory, in order; the first with text is read, then that directory's `CLAUDE.local.md` |
| `instructions.root_markers` | names, comma-separated (default `.git`) | what marks a project's root (the nearest folder above holding one); empty: only the conversation's folder is read |
| `instructions.max_bytes` | 0 to 4194304 (default 65536) | bytes read at a conversation's start, for yours and for the project's; what is over it is cut and the model is told how to read the rest; 0: neither is read |
| `instructions.exclude` | path patterns, comma-separated (default none) | files never read, e.g. `*/vendor/*/AGENTS.md` |

## limits

| Key | Values (default) | What it does |
|---|---|---|
| `limits.max_steps` | 0 to 10000 (default 0) | model calls one task may take; 0: no limit |
| `limits.max_minutes` | 0 to 10080 (default 0) | minutes a conversation may run; 0: no limit |
| `limits.agent_depth` | 0 to 16 (default 2) | once sub-agents are on (`session.agents`), how deep agents may start them; their steps and minutes come out of the conversation's: 0 none; 1 the conversation's agent may and its sub-agents may not; 2 theirs may too; and so on |

## learning

| Key | Values (default) | What it does |
|---|---|---|
| `learning.mode` | `on`, `review_first`, `frozen`, `off`, `replay_always` (default `on`) | how an agent identity learns (each may set its own): new learning takes effect at once and can be undone (`on`), waits for your review (`review_first`), is not made while what it learned is still used (`frozen`), or nothing is learned or loaded (`off`); `replay_always` also rechecks eligible entries at the start of ordinary conversations |
| `learning.active_minutes` | 1 to 240 (default 30) | minutes of live time a "learn this environment" conversation takes |
| `learning.admission` | `off`, `fixture`, `own_test` (default `fixture`) | how a skill or reactive rule the agent wrote itself is admitted: only by a fixture this computer provides (`fixture`), also by the entry's own test run by the host where the environment is not physical (`own_test`), or never (`off`). `HARNESS_LEARNING_ADMISSION` wins over it. See [How code is admitted](/docs/learn/while-working/#how-code-is-admitted) |
| `learning.review_model` | an entry of the model list (default: empty) | the model an identity's background review and dreaming use; empty: the identity's own model |

## computer

| Key | Values (default) | What it does |
|---|---|---|
| `computer.mode` | `desktop`, `browser`, `apps`, `display` (default `browser`) | the computer kind a new conversation's environment choice highlights before you have made one (`session.environment` asks for each conversation): `desktop` controls this computer's screen, mouse and keyboard; `browser` searches and browses in an isolated headless Chrome without your logins; `apps` works in this computer's applications in the background, off your screen and without your mouse and keyboard (Windows, macOS, Linux on X11); `display` runs applications on a display of the conversation's own that you never see (Linux: a display server; Windows and macOS: a virtual machine) |
| `computer.monitor` | 1 to 16 (default 1) | desktop mode: the monitor the agent starts on, 1 being the primary; it follows the active window to the others |
| `computer.max_side` | 640 to 3840 (default 1920) | screenshots are scaled to at most this many pixels on the long side; smaller is cheaper and faster, larger shows small text better |
| `computer.step_limit` | 10 to 5000 (default 300) | mouse and keyboard steps a conversation may take |
| `computer.workspaces` | 0 to 64 (default 0) | workspaces (a background browser, the desktop) that may run at once, each conversation in one of its own; a conversation beyond it waits for one to end; 0: no limit |
| `computer.chromes` | 0 to 32 (default 0) | headless Chromes the background browsers share, each conversation in a context of its own (no shared logins or cookies); 0: as many as needed |
| `computer.browser_windows` | `off`, `tiled` (default `off`) | `off`: background browsers are headless; `tiled`: each conversation's or agent's browser is a window, tiled on a screen, to watch or record them |
| `computer.browser_display` | text, at most 40 characters (default empty) | `tiled`: the X display the windows open on, such as `:99`; empty is this computer's own screen |
| `computer.browser_area` | `x,y,width,height` (default `0,0,1920,1080`) | `tiled`: the part of the screen the windows are tiled in; width and height above 0 |
| `computer.record_screen` | `off`, `on` (default `off`) | `tiled`: record the screen the windows are on for each conversation (`screen.mkv` beside its trace, each frame with its time), for [`the-harness replay`](/docs/use/replay/) |
| `computer.browser_locale` | a language tag such as `en-US`, or `system` (default `system`) | the language a background browser asks websites for (its pages' `navigator.language`, `Accept-Language`, dates and numbers); `system` uses this computer's |
| `computer.displays` | 0 to 16 (default 2) | display workspaces (a display server or a virtual machine each) that may run at once; a new one beyond it waits |
| `computer.display_backend` | `auto`, `local`, `vm` (default `auto`) | what a display workspace runs on: `auto` is a display server on Linux and a virtual machine on Windows and macOS; `local` a display server (Linux); `vm` a virtual machine |
| `computer.vm_image` | text, at most 200 characters (default empty) | the disk image a display workspace's virtual machine starts from: an x86-64 desktop as qcow2, vmdk, vhdx, vdi, raw or a live ISO, a VMware folder, or on macOS a Tart VM folder. Each workspace runs over a layer of its own, deleted when it ends; the image is never changed |
| `computer.vm_hypervisor` | `auto`, `qemu`, `vz` (default `auto`) | `auto`: QEMU, and on macOS Virtualization.framework for a Tart folder or a raw disk; `qemu`; `vz`: macOS's Virtualization.framework |
| `computer.vm_memory` | 512 to 65536 MiB (default 2048) | memory of each display workspace's virtual machine |
| `computer.vm_cpus` | 1 to 64 (default 2) | processors of each display workspace's virtual machine |
| `computer.vm_accel` | `hardware`, `any` (default `hardware`) | `hardware`: only with the system's hypervisor (Windows Hypervisor Platform, macOS, KVM); `any`: software emulation where it is missing, much slower |
| `computer.vm_user` | text, at most 100 characters (default `admin`) | the guest's user for its screen sharing (a Virtualization.framework machine); its password is `$HARNESS_VM_PASSWORD`, default `admin` |

## physical

When an agent may use your real mouse and keyboard. Input sent to a window in the
background never needs it; this policy decides only the steps that would.

| Key | Values (default) | What it does |
|---|---|---|
| `physical.level` | levels, strictest first: `never`, `ask_each`, `ask_once_app`, `ask_once_session`, `when_idle`, `allow` (default `ask_once_app`) | the level where no rule says otherwise: never; ask before every step; ask the first time in each app; ask once per session; only while you leave the computer alone, stopping the moment you touch it; allow (still taking turns for the input and yielding to you) |
| `physical.rules` | a list of at most 200 rules (default none) | each rule `{level, session, agent, app, window, action, idle_seconds}` sets a level where its scopes match: a session, an agent, an app (its process name, or a glob such as `chrome*`), a window (part of its title, or a glob), a kind of action (`pointer`, `drag`, `keyboard`, `clipboard`, `foreground`). The most specific matching rule wins: more scopes first, then the narrower scope (window, app, agent, session, action), then the later rule. A step of several kinds takes the strictest |
| `physical.idle_seconds` | 0.0 to 600.0 (default 2.0) | `when_idle`: seconds you leave the computer alone before an agent may act; a rule may carry its own |
| `physical.max_hold_seconds` | 0.5 to 60.0 (default 3.0) | when agents take turns, each keeps the input at most this long, then hands it to the next one waiting |
| `physical.yield_on_user_input` | `true`, `false` (default `true`) | refuse an agent's step while you use the mouse or keyboard |
| `physical.corner_stop` | `true`, `false` (default `true`) | moving the pointer into a corner of the screen stops the agent |

When a level asks, your answer keeps for this step, this app, the whole session, or
always (a rule added to `physical.rules`).

## privacy

What the model learns of the windows the agent does not own. It owns the windows it
launched or works in, and every window of a display workspace; of those it learns
everything.

| Key | Values (default) | What it does |
|---|---|---|
| `privacy.level` | levels, strictest first: `none`, `presence`, `apps`, `titles` (default `presence`) | the level where no rule says otherwise: `none` nothing, not even that another window is in front; `presence` only that another window is in front; `apps` the app of each other window too; `titles` their titles too. In the desktop workspace its screenshots still show your screen |
| `privacy.rules` | a list of at most 200 rules (default none) | each rule `{level, session, agent, workspace, app, window}` sets a level where its scopes match: a session, an agent, a workspace kind (`desktop`, `apps`, `display`), an app (its process name, or a glob), a window (part of its title, or a glob). The most specific matching rule wins: more scopes first, then the narrower scope (window, app, workspace, agent, session), then the later rule |

## personal

| Key | Values (default) | What it does |
|---|---|---|
| `personal.about` | text, at most 4000 characters (default empty) | what the agent should know about you; added to every new conversation |
| `personal.instructions` | text, at most 4000 characters (default empty) | how you want the agent to work; added to every new conversation, in your words |

## agent

The `agent` package's settings. They apply per agent identity: the value in `config.toml`
is every identity's, and an identity's own value, kept in its folder, wins over it:
`the-harness config set agent.daily_budget 3 --identity work` sets one, `the-harness config unset
... --identity work` goes back to the global value, `the-harness config show --identity work`
lists what holds for it. `learning.mode`, `learning.admission` and `learning.review_model`
may be an identity's own in the same way.

| Key | Values (default) | What it does |
|---|---|---|
| `agent.daily_budget` | US dollars, 0 to 10000 (default `0.0`: no limit) | what an identity's model calls may cost a day, reset at 0:00 local time (0: no limit); checked before every call; a call already made finishes. `the-harness usage --raise-today DOLLARS` raises it for today only ([Limit what an identity spends](/docs/use/spending/)) |
| `agent.daily_calls` | 0 to 1000000 (default `0`: no limit) | an identity's model calls a day that have no price (0: no limit): a model on this computer or this network, or a provider that reports no cost and has no `prices` in the model list |
| `agent.reserve` | US dollars (default `0.0`: none) | the part of the daily budget kept for what you ask; its own work cannot use it |
| `agent.proactive` | `on`, `learn_only`, `off` (default `on`) | whether it acts on its own when the world changes, an intention or calendar entry is due, or practice is ready: on (`on`), only to learn (`learn_only`), or only when invoked (`off`) |
| `agent.stale_hours` | 0 to 720 (default `0`: keep real timestamps) | on waking, events older than this reach the model as one summary (`0`: keep all events with their real timestamps) |
| `agent.keep_days` | 0 to 3650 (default `0`: for good) | days the raw record of its conversations is kept (0: for good); what it learned and its summaries stay, and an item whose record is gone shows it as expired |
| `agent.model` | an entry of the model list (default: empty) | the identity's model; empty: the default model. One chat may use another for itself |
| `agent.autostart` | `true`, `false` (default `true`) | start the session host at login; the value is whether the login item exists, and changing it installs or removes the item |
| `agent.auto_resume` | `true`, `false` (default `true`) | automatically resume work interrupted by an app restart or reboot when the host starts |

Read and change any setting from the command line by its name, `section.key`:

```bash
the-harness config show                    # every setting; the changed ones are marked
the-harness config get approvals.ask
the-harness config set approvals.ask programs
the-harness config unset approvals.ask     # back to its default
the-harness config edit                    # the file, in your editor
the-harness config path
```

## search

| Key | Values (default) | What it does |
|---|---|---|
| `search.provider` | `auto`, `exa`, `tavily`, `brave`, `off` (default `auto`) | the web search behind `search()`: `auto` uses `TAVILY_API_KEY`, `BRAVE_API_KEY` or `EXA_API_KEY` when one is set, else Exa's public endpoint; `off` leaves `search()` out |

## workspace

| Key | Values (default) | What it does |
|---|---|---|
| `workspace.workers` | 0 to 64 (default 0) | project or SSH workspaces that may run at once; 0: no limit |

## app

| Key | Values (default) | What it does |
|---|---|---|
| `app.update` | `default`, `start`, `manual`, `none` (default `default`) | the desktop app's own updates: `default` checks at start and every hour and downloads in the background, `start` checks only when it starts, `manual` only when you click Check for updates (Settings → About), `none` never; nothing installs until you click Restart to update. A pip install is updated with `the-harness update` |

## data

| Key | Values (default) | What it does |
|---|---|---|
| `data.keep_days` | 0 to 3650 (default 0) | conversations older than this many days are deleted when the app starts; 0 keeps them all |
