---
name: schedule_booking
description: Track application deadlines, convert interview slots across timezones, detect calendar conflicts, and propose prep reminders before booking.
---

Read-only `program.py` Behavior Tree skill for application deadline triage and timezone-aware interview/meeting booking (`email.received`, `calendar.due`, `folder.changed`, or local JSON/ICS schedule files).

## Inputs

Receives `(event, waiting, now, chat_busy, **args)`:

- `sources` (str | list[str], optional): `.json`, `.jsonl`, or `.ics` schedule/deadline files.
- `local_tz` (str, default `"Asia/Shanghai"`): applicant's local timezone for dual-timezone display.
- `warn_days` (int, default `7`): days ahead to classify upcoming deadlines as `"soon"`.
- `mode` (`"escalate"` | `"gate"`, default `"escalate"`).

## Model Workflow (when escalated)

When this skill wakes you with a booking or deadline brief:
1. Show every candidate interview slot in **both** the lab's timezone and the applicant's local timezone, clearly flagging any conflicts against already-booked events.
2. Add confirmed deadlines and prep blocks (e.g., T-48h slide freeze, T-24h mock interview) to Ghost Bot's Calendar (`life.calendar`).
3. Draft the interview slot reply email if appropriate, and **always wait for explicit owner approval** before sending any confirmation.
