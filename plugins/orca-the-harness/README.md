# The Harness for Orca

Orca Manifest v2 (`trusted-worker`) plugin for [The Harness](https://github.com/EvolvingLMMs-Lab/the-harness) and Ghost Bot.

## Prerequisites

Install The Harness and its MCP server package once:

```bash
npm install -g @lmmslab/harness   # or: pip install the-harness
harness install mcp-server
harness                            # configure a model or coding agent once
```

## Install in Orca

### Local development folder

1. Open **Settings → Plugins → Development folders…** in Orca.
2. Select `plugins/orca-the-harness` inside your local `the-harness` checkout directory (or run `orca plugin dev load plugins/orca-the-harness` from the `the-harness` repository root).
3. Approve the plugin capabilities (`workspace:read`, `terminal:send`, `notifications:show`, `storage:own`).

### Install & Community catalog publishing

This plugin lives at `plugins/orca-the-harness` inside `EvolvingLMMs-Lab/the-harness`, keeping `orca-plugin.json` at the plugin directory root with zero runtime `node_modules` dependencies:

1. Install directly from GitHub:
   ```bash
   orca plugin install https://github.com/EvolvingLMMs-Lab/the-harness/tree/main/plugins/orca-the-harness
   ```
2. For `stablyai/orca-community-plugins`, generate the catalog release entry (including `source.path`) from the `the-harness` repository root:
   ```bash
   orca plugin release-entry plugins/orca-the-harness
   ```

## Contributed Surfaces

| Surface | Details |
| --- | --- |
| **Sidebar panel** (`panel.html`) | Host status, human-only L4 approvals queue (`Approve once` / `Reject`), new task launcher (`auto`, `workspace`, `browser`, `desktop`, `display`), worktree-scoped session list, live screen preview, and follow-up messages |
| **MCP server** (`harness`) | Registers `harness mcp` under **Settings → MCP servers** so worktree coding agents can call `run_task`, `get_session`, `observe_screen`, `read_events`, and `list_library` |
| **Commands** | `The Harness: Start Session Host`, `The Harness: Open Terminal Chat in Worktree` (opens a new terminal via `terminal.create`), `The Harness: Open Desktop App`, `The Harness: Refresh Sessions` |

## Safety & L4 Approval Boundary

- `harness mcp` exposes **no** approval tool; coding agents running inside Orca worktrees cannot approve their own sensitive actions.
- L4 approvals (`Approve once` / `Reject`) execute only from explicit human clicks in **The Harness** sidebar panel via the trusted worker (`POST /api/sessions/approve` and `POST /api/agent/approvals`).
- `src/host-client.mjs` reads the ephemeral session key from `~/.harness/host/host.json` (`$HARNESS_DATA/host/host.json`) and refuses any non-loopback host URL before sending `X-Session-API-Key`.

## Development & Testing

Run from `plugins/orca-the-harness` (and also executed via `python tools/dev_check.py --only js` from the repository root):

```bash
npm run build      # regenerate self-contained panel.html from src/panel-model.mjs
npm run validate   # validate orca-plugin.json v2 schema & strict-CSP panel constraints
npm test           # build check + manifest validation + unit/contract/live-host tests
```
