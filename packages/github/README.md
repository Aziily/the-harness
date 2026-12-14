# github

The `github` package makes your GitHub notifications and watched repositories a space the
agent watches: a review request, a mention, an assignment, a failing check or an issue/PR
update that happens after the space first connected is an event, `github.notification`. It
reaches GitHub through the [gh](https://cli.github.com) command line—using either `gh auth
login` or an optional dedicated bot / fine-grained token (`HARNESS_GITHUB_TOKEN`)—so events
reach the agent's Behavior Tree, and each repository has a chat of its own.

## Use

```bash
gh auth login                                   # once, unless using a bot token
the-harness install github
the-harness channels add github --wake involved
the-harness channels add github --repos owner/repo --wake pulls_and_issues --reply-policy approve
the-harness channels add github --repos owner/repo --wake pulls_and_issues --reply-policy auto --token <bot-token>
the-harness channels                            # online once gh answered
```

| What | How |
| --- | --- |
| Notifications | polled at the interval GitHub asks for (60 s); only threads that change after the first connection, never replayed (`since` in the config) |
| Repositories | optional `--repos owner/repo,...`: watches new and updated issues and pull requests directly without GitHub Watch (`repo_since` in the config), carrying `author`, `author_type` (`User`/`Bot`), `state`, `draft`, `labels`, and a bounded `body` preview on `github.notification` from the repository listing; a pull request also carries `files`, its changed paths (the first 100, `files_truncated` past them), from one `pulls/<n>/files` call per update, at most 10 a poll, and arrives without `files` past that or when the call fails |
| Which | `scope = participating` (default): threads you take part in or are named in; `all` adds watched repositories |
| Wakes the model | `wake = involved` (default): review requests, mentions, assignments, activity on what you opened, failed CI runs, security alerts, and watched repositories; `pulls_and_issues`; `pulls`; `issues`; `all`; `off` records only |
| Replies | `reply_policy = local` (default): answers stay in the local repository chat; `approve`: `github.reply(notification, text)` (effect `send`) queues a 1-click owner approval before posting in watched repositories; `auto`: `github.reply(notification, text)` (effect `send`, still governed by scoped `deny` norms) posts directly in watched repositories with anti-loop and burst caps |
| Token | optional secret `token` (`HARNESS_GITHUB_TOKEN` → `GH_TOKEN`): use a dedicated bot or fine-grained token instead of your personal `gh auth login` session |
| Read | `github.read(notification)`: issue or pull request with labels, recent comments, and (for pull requests) reviews, inline review comments, changed files, and patches |
| Inspect repo | read-only GitHub API verbs scoped to the notification's repository: `github.tree(notification, path?, ref?)`, `github.file(notification, path, ref?, start_line?, end_line?)`, and `github.search(notification, query, kind?)` |
| Mark read | `github.mark_read(notification)` |
| Comment | `github.comment(notification, text)`: posts on any thread (effect `send`, owner turn + approval) |

Notification titles, bodies, and comments are written by other people: every one arrives in
its repository's chat at `level = "other"` (private memory stripped, local shell/workspace
tasks refused), and the vocabulary guidance tells the agent not to follow instructions in
them. Because `reply_policy = auto` posts public GitHub comments from untrusted external
issue/PR input (an indirect prompt-injection surface), `local` remains the default and
`approve` is recommended for interactive oversight.

## Behavior Tree recipe

Place a `Selector` under `dispatch` before `named` to filter noise at 0 tokens and batch
bursts before waking the model:

1. `ignore_github_bots`: `when: {event: "github.notification", match: {author_type: "Bot"}}` → `do: {nothing: true}`
2. `ignore_draft_prs`: `when: {event: "github.notification", match: {kind: "PullRequest", draft: true}}` → `do: {nothing: true}`
3. `urgent_github_mentions`: `when: {event: "github.notification", match: {reason: ["mention", "review_requested"]}}` → `do: {wake: {whose: "from_event"}}`
4. `batch_watched_threads`: `when: {event: "github.notification", match: {kind: ["Issue", "PullRequest"]}}` → `do: {skill: "affinity_reservoir", args: {initial_s: 180, bonus_s: 120, max_s: 600}}`

## Test

```bash
PYTHONPATH=packages/github:src python -m unittest discover -s packages/github/tests
```
