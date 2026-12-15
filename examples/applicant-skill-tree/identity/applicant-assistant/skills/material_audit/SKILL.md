---
name: material_audit
description: Classify application materials (CV, SOP, transcript, papers, LOR, scores, slides), detect missing core documents, draft filenames, and unexported DOCX files.
---

Read-only `program.py` Behavior Tree skill for auditing an applicant's local materials folder (`folder.changed` events or explicit `sources` directories/paths).

## Inputs

Receives `(event, waiting, now, chat_busy, **args)`:

- `sources` (str | list[str], optional): local directory or file paths to scan in addition to `event.data.files`.
- `required_categories` (list[str], optional): core required buckets, default `["cv", "statement", "transcript"]`.
- `min_items` (int, default `1`): wait until at least `min_items` files are observed (or `max_wait_s` expires).
- `max_wait_s` (float, default `900.0`): anti-starvation hold cap.
- `mode` (`"escalate"` | `"gate"`, default `"escalate"`).

## Model Workflow (when escalated)

When this skill wakes you with a material audit checklist:
1. Present missing core items, draft-named files, and `.docx` files that still need PDF export in a concise table.
2. Never overwrite or delete the applicant's original files. Save tailored revisions or exported PDFs into a clean `out/` or `<Program>/final/` folder using standardized names such as `FirstName_LastName_CV_2026.pdf`.
3. Ask the applicant before submitting or emailing any package externally.
