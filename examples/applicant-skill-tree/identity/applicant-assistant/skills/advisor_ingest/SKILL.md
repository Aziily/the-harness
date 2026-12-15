---
name: advisor_ingest
description: Import and normalize professor/advisor lists from CSV, TSV, JSON, JSONL, or Markdown, deduplicate entries, flag missing contact info, and rank by research fit.
---

Read-only `program.py` Behavior Tree skill that ingests professor and lab records dropped into the `advisors/` folder (or passed via `sources`) into a canonical, fit-ranked Advisor Dossier.

## Inputs

Receives `(event, waiting, now, chat_busy, **args)`:

- `sources` (str | list[str], optional): `.csv`, `.tsv`, `.json`, `.jsonl`, or `.md` files/directories containing advisor lists.
- `applicant_interests` (list[str] | str, optional): research keywords used to score and rank lab fit (e.g., `["multimodal", "world model", "robotics", "agent"]`).
- `max_items` (int, default `40`): maximum advisor rows shown in the summary table.
- `mode` (`"escalate"` | `"gate"`, default `"escalate"`).

## Model Workflow (when escalated)

When this skill wakes you with imported advisor dossiers:
1. Save the normalized roster to `advisors/index.json` and per-advisor briefs to `advisors/<slug>.md` (and optionally store top targets in Ghost Bot memory so they surface during interview prep and PPT drafting).
2. Highlight missing fields (e.g., missing email, homepage, or deadline) and ask whether the applicant wants to look up recent papers or draft outreach emails.
3. Never send outreach emails automatically—always draft and wait for owner approval.
