---
title: "Applicant Skill Tree"
description: "Adopt a ready-made Ghost Bot Skill Tree for graduate and research applications: materials audit, advisor import, timezone-aware interview booking, and tailored PPT planning."
---

The repository includes an adoptable **Applicant Copilot** Skill Tree at
[`examples/applicant-skill-tree`](https://github.com/EvolvingLMMs-Lab/the-harness/tree/main/examples/applicant-skill-tree).
It packages a persona (`SOUL.md`), four pure-stdlib read-only Behavior Tree skills,
a 4-branch Format 8 Growing Behavior Tree (`reactions.json`), and a sample workspace
you can try immediately.

## What the four branches cover

| Branch | Skill | Trigger | What it automates |
|---|---|---|---|
| Materials | `material_audit` | `folder.changed` (`place: materials`) | Classifies CV, SOP, transcripts, papers, LORs, scores, and slides; flags missing core items, draft filenames, and unexported `.docx` files. |
| Advisors & Positioning | `advisor_ingest` | `folder.changed` (`place: advisors`) | Parses faculty rosters, compares applicant CV context against web-researched past admitted students' averages for Reach/Target/Safe school positioning, incorporates cited advisor reputation signals, and outputs a composite ranking. |
| Scheduling | `schedule_booking` | `email.received`, `calendar.due` | Tracks deadlines, converts interview slots across timezones (dual-TZ output), checks conflicts against booked events, and schedules T-48h / T-24h prep blocks. |
| Presentations | `slide_deck_planner` | `Sequence` after `schedule_booking` (`interview_prep`) | Plans a time-budgeted, advisor-tailored interview or research-talk PPT storyboard with pacing checks and backup Q&A slides before generating `.pptx` or a side-panel preview. |

## Adopt in two commands

```bash
the-harness agent adopt github:EvolvingLMMs-Lab/the-harness#examples/applicant-skill-tree --id applicant
the-harness agent adopt --test --identity applicant
```

Adopted skills stay in **proposed** state until their own self-tests pass locally (`adopt --test`),
and adopted Behavior Tree nodes start **disabled** for safety. Open **Settings → Skill Tree**
in the desktop app (or `/library` in the terminal) to inspect the four branches, enable the
ones you want, or export the tree as SVG/PNG.

## Connect your local workspace

1. Add your local folders as **Places** (for example `materials` for application documents and `advisors` for professor lists).
2. Optionally connect your email space (IMAP/SMTP) so interview invitations route automatically into `interview_email_booking`.
3. External actions—such as emailing a professor or confirming an interview slot—always pass through Ghost Bot's approval card first.

## Try with the bundled sample workspace

The example ships with `examples/applicant-skill-tree/sample-workspace/` (sample draft CV,
MIT CSAIL SOP, target advisor CSV, conflicting interview slots, and a research profile JSON)
and an end-to-end offline test:

```bash
python3 -m unittest discover -s examples/applicant-skill-tree/tests -v
```
