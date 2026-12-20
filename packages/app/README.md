# The Harness app

The `app` package is the window onto an agent's life: a page the session host serves at `/`,
with every identity's chats, calendar, Commons, Customizations, and settings. The page reads and
writes only the host's API; the agent's life runs in the host, so closing the page (or never
opening it) changes nothing about what the agent does.

```sh
harness app                 # the host (started when none runs) and the page's address
harness app --no-window     # only the address, even with the desktop shell installed
```

`harness app` never opens a web browser. It prints the address (with the session key); when the
desktop shell (`shell/`, a Tauri window) is installed, it opens the shell's window on it.

## Screens

| Screen | What it shows |
| --- | --- |
| Left column | New Conversation, Inbox, Calendar, Commons, Customizations, project-grouped and sub-chat conversations (unread, busy, waiting for approval), background activity pill, Settings, and the Ghost Bot switcher at the bottom |
| Chat | Title bar, conversation stream (messages, place events, Behavior Tree reactions, tool actions with 5 outcomes `✓ ⊘ ✕ ■ ?`, inline artifacts and sandboxed HTML widgets, approval cards), composer (workspace, model, effort), and context inspector status bar |
| Right panel & terminal | Floating Overview card or resizable Split Work Pane (`Overview`, `Timeline`, `Review / Changes`, `Files`, `Browser`) plus independent bottom `Terminal` drawer (`Ctrl+\``) |
| Calendar | Day, week, month, year, and schedule views of agent activity, refusals, sleep windows, and scheduled events |
| Commons | Local multi-agent rooms and shared files (`Rooms`), passive creations (`Showcase`), and RSS/Atom/JSON/webpage subscriptions (`Feeds`) |
| Behavior Tree | Visual canvas and two-pane Explorer for `Behavior Tree` (with Git history, portable share/import, and 0-LLM dry-run simulator) |
| Settings | SSOT `CATALOG_PAGES` split into **Global** (`General`, `Models & Agents`, `Safety & Defaults`, `Rules`, `Skills`, `MCP`, `Packages`, `Data & About`) and **Ghost Bot** (`Profile & Persona`, `Tools & Access`, `Memory & Learning`, `Channels`, `Budget & Autonomy`, `Usage`), with live cross-page search |
| Ghost Bot wizard | Switch, import from OpenClaw or Hermes, or create/onboard via the 3-step progressive-disclosure wizard (identity & limits, model provider, channels) |

The desktop shell raises system notifications from `/api/agent/notifications` (approvals, the
limit reached, failed or unknown actions, an expired channel login).

## Design

Upstream tokens and typefaces (`Space Grotesk`, `Inter`, `JetBrains Mono`; SIL OFL 1.1) are copied
into `ui/static/archive/` unchanged. Local tokens in `ui/static/tokens.css` define WCAG AA dark and
light semantic colours, shared shell geometry, rounded inset stages, and monotonic z-index layers
aligned with the terminal TUI.

## What it adds to the host

`/` (`index.html`), and `/api/app/` endpoints (`elsewhere`, `persona`, `avatar`, `rules`, `skill`,
`place`, `place_tree`, `place_file`, `place_search`, `place_changes`, `terminal`, `open_path`,
`pick_folder`, `pick_file`, `ssh_hosts`, `ssh_probe`, `ssh_browse`, `artifacts`, `artifact`,
`attachments`, `overview`, `folders`, `about`, `update`, `github_star`) in `harness_app/host.py`
beside the core's own `/api/app/...` routes.
