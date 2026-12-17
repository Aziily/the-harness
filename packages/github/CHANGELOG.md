# Changelog

## 0.5.0

- Fix Antigravity ACP PascalCase `harness-host` MCP bridge tool recognition (`ServerName` / `ToolName` / `Arguments`, `"MCP Tool ..."` titles, and `call_mcp_tool` wrappers) so channel and shared-room turns can call whitelisted host tools such as `life__act` (`github.read`/`github.reply`) while keeping fail-closed anti-spoofing; persist `GitHubSpace` deduplication and reply watermarks across restarts and distinguish self-only updates from external comments/reviews on self-authored watched PRs.
- `github.notification` events for pull requests in watched repositories now carry `files`, the changed paths (the first 100, with `files_truncated` when there are more), so Behavior Tree conditions and the `affinity_reservoir` skill can relate pull requests that touch the same code. Each pull request update it reports costs one `pulls/<n>/files` call, at most 10 a poll; past that, or when the call fails, the event arrives without `files`.

## 0.4.0

- Add watched-repository reply policies (`local`, `approve`, `auto`), optional dedicated bot token support (`HARNESS_GITHUB_TOKEN`), `author_type` bot metadata, PR review/inline-comment reading, and remote read-only repository inspection (`github.tree`, `github.file`, `github.search`) to the `github` channel, along with channel-agnostic L4 reply approval (`reply_approval` in `evaluate_policy`) and out-of-the-box read-only Behavior Tree skill execution on unmuted channels.
- Watched-repository `github.notification` events now include a bounded `body` preview and enrich matching `/notifications` updates in the same poll with `author`, `state`, `draft`, `labels`, and `body` without extra GitHub API calls.

## 0.3.0

- `github` can now watch specific repositories (`repos` channel field or `--repos owner/repo,...`) directly for new and updated issues and pull requests without GitHub Watch, adds `pulls_and_issues`, `pulls` and `issues` wake policies, and includes pull request file diffs and recent issue/PR comments in `github.read`.

## 0.2.0

- New `github` package: your GitHub notifications, through the `gh` command line you are signed in with, are a channel of an agent identity. A review request, a mention, an assignment, a failed CI run or a security alert wakes the agent (`wake = involved`, or `all`, `off`); it can read the thread with its latest comment, mark it read, or comment after approval.
- Background subprocesses on Windows now consistently pass `CREATE_NO_WINDOW` through a shared helper so the desktop app no longer flashes black console windows.
