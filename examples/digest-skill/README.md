# Digest Skill

Install into an identity and run its self-test to promote `program.proposed.py` to `program.py`:

```bash
the-harness skills add examples/digest-skill
the-harness agent adopt --test
```

Pure-stdlib, read-only Behavior Tree `program.py` skill that summarizes pending runtime events (`feed.new_item`, `calendar.due`, `folder.changed`) and optional local Markdown, JSON/JSONL, or RSS/Atom files into a deterministic daily Markdown digest.

## Parameters

Pass any subset in the Behavior Tree leaf's `do.args`:

- `digest_title` (str, default `"Daily Digest"`): heading title for the generated Markdown digest.
- `date_label` (str, optional): explicit date label (defaults to UTC `YYYY-MM-DD` derived from `now`).
- `min_items` (int, default `1`): minimum number of matching events before firing; holds with `recheck_in` until `min_items` arrives or `max_wait_s` elapses.
- `max_wait_s` (float, default `3600.0`): anti-starvation cap from the earliest pending event's `time`.
- `max_items` (int, default `25`): maximum number of digest entries to include.
- `sources` (str | list[str], optional): local `.md`, `.markdown`, `.json`, `.jsonl`, `.xml`, `.rss`, or `.atom` file or directory paths to include alongside `waiting` events.
- `match` (dict, optional): explicit event filter (`{"kind": ...}`, `{"kinds": [...]}`, or `{"data": {...}}`). Defaults to matching the triggering event's `kind`.
- `mode` (`"escalate"` | `"gate"`, default `"escalate"`):
  - `"escalate"` returns `{"escalate": digest, "consume_seqs": [...], "recheck_in": null}` so a single BT leaf routes through `T_0`'s `skill_escalated` node to wake the model.
  - `"gate"` returns `{"ready": true, "summary": digest, "consume_seqs": [...], "recheck_in": null}` for `Sequence([digest_skill, downstream_action])` composition.

## Behavior Tree recipe

Place a `Selector` under `dispatch` before `named` (e.g. `order: 450`):

1. `batch_feed_digest`: `when: {event: "feed.new_item"}` -> `do: {skill: "digest_skill", args: {min_items: 3, max_wait_s: 3600, digest_title: "Feed Digest"}}`
2. `daily_calendar_digest`: `when: {event: "calendar.due"}` -> `do: {skill: "digest_skill", args: {min_items: 1, digest_title: "Daily Agenda Digest"}}`
3. `folder_activity_digest`: `when: {event: "folder.changed"}` -> `do: {skill: "digest_skill", args: {min_items: 2, max_wait_s: 900, digest_title: "Workspace Digest"}}`

For zero-LLM `Sequence` composition, pass `mode: "gate"` on Step 1 (`digest_skill`) and attach any downstream `program.py` skill or `wake`/`remind`/`nothing` leaf as Step 2; a downstream `program.py` skill that declares `waiting` receives the consumed events in order directly in `waiting`.
