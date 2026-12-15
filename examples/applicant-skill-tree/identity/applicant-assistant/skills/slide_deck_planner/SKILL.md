---
name: slide_deck_planner
description: Generate a time-budgeted, advisor-tailored interview or research-talk PPT storyboard with pacing checks and backup Q&A slides.
---

Read-only `program.py` Behavior Tree skill that compiles applicant research highlights and target advisor/lab dossiers into a deterministic, time-budgeted slide-by-slide PPT blueprint (`phd_interview`, `lab_talk`, `defense`, or `portfolio`).

## Inputs

Receives `(event, waiting, now, chat_busy, **args)`:

- `duration_min` (int, default `15`): talk duration in minutes (controls slide budget and per-slide pacing).
- `deck_type` (`"phd_interview"` | `"lab_talk"` | `"defense"` | `"portfolio"`, default `"phd_interview"`).
- `language` (`"zh"` | `"en"`, default `"zh"`).
- `target_advisor` (dict | str, optional): advisor dossier (`name`, `institution`, `lab`, `areas`, `recent_papers`).
- `profile` (dict, optional): applicant summary (`applicant_name`, `research_theme`, `projects`, `future_plan`).
- `sources` (str | list[str], optional): local JSON file(s) containing `profile` and/or `target_advisor`.
- `mode` (`"escalate"` | `"gate"`, default `"escalate"`).

## Model Workflow (when escalated)

When this skill wakes you with a PPT storyboard:
1. Review any lint warnings (missing quantitative metrics, missing advisor-fit bridge, tight pacing).
2. Render the storyboard into a clean `.pptx` deck in `slides/out/<advisor_or_program>_deck.pptx` (using `python-pptx` if installed, or a clean printable HTML/PDF slide deck as fallback) and publish an interactive HTML preview artifact via `life.write_artifact` so the applicant can inspect every slide right inside Ghost Bot's side panel.
3. Keep each slide visual-first (1 core takeaway headline, 3–4 short bullets max, figure/diagram placeholder clearly noted) and put speaker cues in slide notes.
