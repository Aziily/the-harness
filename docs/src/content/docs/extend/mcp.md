---
title: "Connect MCP servers and Agent Skills"
description: "Give the agent the tools of an MCP server, and know-how written as Agent Skills."
---

Two standard formats extend the agent without writing a skill:

- An **MCP server** (Model Context Protocol) gives it tools: web pages as text, a
  folder's files, GitHub, a search engine, your own service.
- An **Agent Skill**, a folder with a `SKILL.md`, gives it know-how: instructions and
  files it reads when a task needs them.

## Connect from the command line

```bash
the-harness mcp add --transport http notes https://mcp.example.com/mcp
the-harness mcp add --header "Authorization: Bearer TOKEN" search https://search.example.com/mcp
the-harness mcp add --env API_KEY=... files -- npx -y @example/files-server /data
the-harness mcp list
the-harness mcp test files          # connects once and lists its tools
the-harness mcp get files
the-harness mcp disable files       # off without removing it; enable switches it on again
the-harness mcp remove files
the-harness mcp browse              # the directory; with words, the MCP Registry's that match too
the-harness mcp install linear      # one of it; one that signs in opens your browser
the-harness mcp install --value BRAVE_API_KEY=... brave-search
the-harness mcp import claude_desktop_config.json   # the servers of the JSON other tools keep
the-harness mcp edit --env API_KEY=new files        # change one; what is not given stays
the-harness mcp tools --off delete_note notes       # turn tools off; --on turns them on
the-harness mcp login notes         # sign in again, in your browser; logout forgets it
```

A server is a name with a URL (streamable HTTP) or, after `--`, a command started on this
computer (stdio). The values of `--env` and `--header` are kept with your credentials and
never listed. A server you add may be called by the agent with all its tools; `--tools a,b`
grants only those. `the-harness mcp test NAME` says why a server does not answer and what to do.

A server at an address that asks for a sign-in (OAuth, as most hosted servers do) is signed
in to in your browser: The Harness registers itself with the server's authorization server,
opens its consent page, and keeps the tokens with your credentials, renewing them as they
expire. A server whose authorization server does not register clients itself, such as
GitHub's, takes a token as a header instead.

The app's **Customizations → MCP & Connectors** and the terminal's `/mcp` do the same, and so
does Python:

```python
from harness.sdk import connectors

connectors.mcp_add("notes", url="https://mcp.example.com/mcp")
print(connectors.mcp_test("notes")["tools"])
```

`the-harness mcp serve` is the other direction: The Harness itself as an MCP server for other
clients ([Use it from an editor](/docs/extend/editors/)).

External agents that speak the Agent Client Protocol are managed the same way:
`the-harness agents list` (`--registry`: the ACP Registry's too), `the-harness agents add NAME`,
`the-harness agents add NAME -- COMMAND ARGS` for one of your own, `the-harness agents test NAME`
(it is started and asked for one word), `the-harness agents remove NAME`.

## Connect without an app

Installing core does not preselect an external app, agent or MCP server. Task-required Harness packages still install automatically by default. What `the-harness mcp add` writes is a
connection in `~/.harness/config.toml`, which you can also write by hand:

```toml
[[connectors]]
id = "my-tools"
transport = "stdio"
command = "/absolute/path/to/server"
args = []
allowed_tools = ["inspect", "act"]
resource = "shared-target"
timeout_seconds = 60
```

For HTTP use `transport = "http"` and `url` instead of `command` and `args`. Optional
`env`, `headers`, `fields` and `secrets` use the same connection settings as custom app
connectors. Secret placeholders resolve in the host. `allowed_tools` grants exact names;
`["*"]` explicitly grants the whole server. `tools_off` overrides grants. Server annotations
do not grant access. `read_only_tools` remains supported for reviewed read operations.

For custom connections, the host rechecks current settings before dispatch, including
after a shared-resource wait. Disabling or removing a connection, disabling a tool, or
removing a grant applies to existing tasks. Connection/credential changes reject the old
client and require a new task; new grants do not expand an existing task's authority.
An operation already authorized and dispatched is not rolled back by a later revocation.

Calls sharing a `resource` serialize across tasks in the same host; independent resources
can advance concurrently. Without an explicit resource, the connection id is the resource.
There are at most 16 pending MCP host requests per task. This is host-local coordination,
not a cross-process lock on the external application.

`mcp_call()` returns the complete MCP result, including `content`, `structuredContent`,
`isError` and metadata. Images in content are attached to the next model observation.
Inspect native errors and receipts. A transport failure after dispatch means the outcome
is unknown; it is never automatically replayed. Task traces retain original results and
late receipts. Cancelling a caller prevents queued dispatch; it does not claim to undo an
already dispatched remote effect. Owned stdio processes close with the task.

## MCP servers in the app

**Customizations → MCP & Connectors** has two halves:

- **Directory**: servers added in one click, such as Linear, Notion, Atlassian, Figma,
  GitHub, Sentry, Playwright and Context7, by kind. **+** adds one. A server that needs
  nothing is connected there and then. One that signs in opens your browser at its consent
  page and is connected once you agree. One that needs a key (GitHub's token, Brave Search's
  API key) asks for that, with a link to get one. A local one says when the program it runs
  with (Node.js, [uv](https://docs.astral.sh/uv/)) is missing. A search also lists the
  servers of the official [MCP Registry](https://registry.modelcontextprotocol.io) that
  match; those are published by others, and one that runs on this computer is added only once
  you confirm the command it runs.
- **Installed**: each server with its state (its tools, sign-in needed, failed, off), a
  switch, and a menu to test, edit, sign in or out, and remove. Each of its tools has a
  switch: the agent neither sees nor calls a tool switched off.

**Add** also takes a server by hand: the command that starts it on this computer (stdio),
its URL (HTTP), or the JSON other tools keep (`mcpServers` of Claude Desktop, Cursor and
Claude Code, `servers` of VS Code). **Settings → Integrations** has the same list and directory, and browses it in place.

Keys and tokens stay under `[keys]` in `~/.harness/config.toml`. The agent's programs reach
the servers through The Harness, which adds the keys, and never see them.

### Mail

**Gmail** in the directory signs in with your Google account in your browser and is connected
once you agree. **Email (IMAP)** connects another mailbox (QQ Mail, 163, iCloud, Yahoo and the
like) with its address and the app password it makes for mail apps: QQ Mail and 163 call it an
authorization code, and IMAP has to be switched on in the mailbox's settings. Each mailbox is
added on its own.

Both are a server of The Harness's own, over IMAP. The agent can search the mailbox (on Gmail
with Gmail's search operators, such as `from:` and `newer_than:7d`), read a message, list the
folders and write a draft into the drafts folder. No tool sends mail: you send a draft from
your mail app. Reading a message leaves it unread.

Gmail signs in as the Google OAuth client registered for The Harness, read from
`HARNESS_GOOGLE_CLIENT_ID` and `HARNESS_GOOGLE_CLIENT_SECRET` in the environment or under
`[keys]` in `~/.harness/config.toml`. To register one, in the
[Google Cloud console](https://console.cloud.google.com/): enable the Gmail API; set up the
Google Auth Platform with the audience External, and while it is in testing add the accounts
that will sign in as test users (up to 100); add the scope `https://mail.google.com/`; and
create a client of the type **Desktop app**. While the client is in testing, Google asks for
the sign-in again every 7 days.

The app allows reviewed read tools from the Fetch, Filesystem and Brave Search catalog
connectors. For Brave Search, this covers web and local search. Custom connectors and
other catalog tools can still be listed, but a listed tool can be refused before any
approval prompt. Server annotations such as `readOnlyHint` do not grant permission. When adding a custom connector through the API, the operator may set `read_only_tools` to the names they reviewed.

On Linux the catalog Filesystem connector can create a new file through `write_file`. The host binds the actual target under the configured folder and shows its full path with the content hidden. After approval it creates the file once. Existing files, symbolic links and changed parent directories are refused. Other writes stay disabled. A lost result is never resent automatically.

:::caution
A server's tools run with whatever access the server has. A filesystem or shell server
hands the agent's programs the files and processes they cannot otherwise reach, so
connect only servers whose tools you would let the agent use on any task.
:::

## MCP servers in a run

An experiment gives its agent MCP tools through the `mcp` skill and a service that runs
the server over HTTP:

```toml
[overrides.agent.services]
mcp = ["mcp-units"]

[overrides.agent.skills]
enable = ["mcp"]
```

Programs then call:

```python
tools = mcp_tools()
mcp_call("convert", value=3, from_unit="m", to_unit="cm")
```

A server is a service like any other ([Services](/docs/configure/services/)): a manifest
of kind `mcp` names how to start it and its port, and a deploy can place it on another
computer. The `mcp-example` package contains a small server and its manifest to start
from. A stdio server can instead use the explicit host connection above; programs do not launch it themselves.

For a read-only extension, declare the exact MCP tool names you have reviewed in the
trusted service manifest's `client.read_only_tools` list. The bundled `mcp-units`
manifest declares `convert` this way. This policy applies to the server your deploy
actually runs or connects to. For example, the manifest can contain the following table.

```toml
[client]
url = "{url}/mcp"
read_only_tools = ["convert"]
```

An unannotated tool on that list can run. Every other experiment MCP tool is refused
before approval, even if it appears in `mcp_tools()`.

## Agent Skills

An Agent Skill is a folder with a `SKILL.md`, the format Claude's and OpenAI's skills
use:

```markdown
---
name: expense-report
description: Fill in the company's expense report form from receipts.
---

Open the form at https://example.com/expenses ...
```

The agent sees each skill's name and description in its prompt, and reads its
instructions and files with `read_skill(name)` when a task needs them. It needs no code.

To add one in the app, choose **Settings → Packages → Add** and give a folder, a `.zip`,
the URL of a `.zip`, or a git URL; a GitHub folder URL takes that folder only, for
example `https://github.com/anthropics/skills/tree/main/skills/pdf`. From the terminal:

```bash
the-harness install ./expense-report
```

A package ships Agent Skills in its `agent-skills/<name>/SKILL.md` folders
([Write a package](/docs/extend/packages/)).

### Global skill sources

Each agent identity keeps its own self-learned skills, and shares externally installed skills from
global **skill sources** stored once on this computer (`$HARNESS_DATA/skills` and
`$HARNESS_DATA/skill-sources.json`): a folder or a `SKILL.md` on this computer, a repository
(`github:OWNER/REPO[#FOLDER]`, `git:URL`), or the address of an archive or of a `SKILL.md`.
A source holds one skill or several (every folder in it with a `SKILL.md`).

```bash
the-harness skills test github:anthropics/skills      # what it holds, without taking anything
the-harness skills add github:anthropics/skills#skills/pdf
the-harness skills sources                            # the global sources and the skills each brought
the-harness skills update                             # read them again; new skills are taken in
the-harness skills remove pdf                         # the source, and the skills it brought (--keep keeps them)
the-harness skills                                    # the identity's skills, with their evidence
```

What comes from a source is someone else's: each skill enters at the evidence level
**proposed**, as instructions authorized identities may read, and any executable program it
brings stays as `program.proposed.py` until an identity passes its own self-test
(`the-harness agent adopt --test`), which records a per-identity SHA-256 approval in
`<identity>/global-skill-approvals.json` without activating the program for other identities.
Which global skills each identity may see or run is controlled by its per-identity `[access]`
policy (**Settings → Tools & Access** or `/access`). Legacy per-identity `skill-sources.json`
entries and `installed` skills migrate on startup with a `.migrated.bak` backup, local collision
preservation, and deny entries for identities that did not originally have them. The shared
libraries (`$HARNESS_HOME/libraries`, what `harness install` brought as a library) are listed
with the sources, read only. In Python: `Agent.skill_sources()`, `skill_source_add(source)`,
`skill_source_test(source)`, `skill_source_remove(id)`.
