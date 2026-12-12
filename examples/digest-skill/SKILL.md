---
name: digest_skill
description: Summarize pending runtime events (feed.new_item, calendar.due, folder.changed) and optional local Markdown/JSON/RSS logs into a daily digest.
---

Read-only `program.py` skill that compiles pending runtime events and optional local log/feed files into a deterministic daily Markdown digest.

## Inputs

Receives `(event, waiting, now, chat_busy, **args)` from the runtime skill protocol. Works directly on `feed.new_item`, `calendar.due`, `folder.changed`, or any event dict, and optionally reads local `.md`, `.json`, `.jsonl`, `.xml`, `.rss`, and `.atom` files passed via `sources`.

## Outputs

- While waiting for `min_items` or when `chat_busy` is true: `{"holding": true, "recheck_in": <seconds>}` (defers without popping `waiting` or failing the node).
- When ready in default `mode="escalate"`: `{"escalate": "<markdown_digest>", "consume_seqs": [...], "recheck_in": null}` (wakes via `T_0`'s `skill_escalated` leaf).
- When ready in `mode="gate"`: `{"ready": true, "summary": "<markdown_digest>", "consume_seqs": [...], "recheck_in": null}` (scopes `waiting` / `consume_seqs` for downstream steps in a `Sequence`).
