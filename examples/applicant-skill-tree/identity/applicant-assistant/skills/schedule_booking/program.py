"""Deadline tracking, timezone conversion & interview slot booking guard skill.

Pure Python 3.11 stdlib, 100% read-only (zero module-level calls or disk writes).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import time

TZ_OFFSETS_MINUTES = {
    "utc": 0,
    "gmt": 0,
    "z": 0,
    "europe/london": 0,
    "europe/zurich": 60,
    "cet": 60,
    "cest": 120,
    "asia/shanghai": 480,
    "asia/beijing": 480,
    "asia/singapore": 480,
    "asia/hong_kong": 480,
    "cst_cn": 480,
    "beijing": 480,
    "asia/tokyo": 540,
    "jst": 540,
    "america/new_york": -300,
    "us/eastern": -300,
    "est": -300,
    "edt": -240,
    "america/chicago": -360,
    "us/central": -360,
    "cdt": -300,
    "america/los_angeles": -480,
    "us/pacific": -480,
    "pst": -480,
    "pdt": -420,
}

TZ_SHORT_LABELS = {
    "asia/shanghai": "CST (UTC+8)",
    "asia/beijing": "CST (UTC+8)",
    "asia/singapore": "SGT (UTC+8)",
    "asia/tokyo": "JST (UTC+9)",
    "america/new_york": "EST (UTC-5)",
    "america/los_angeles": "PST (UTC-8)",
    "europe/london": "UTC",
    "europe/zurich": "CET (UTC+1)",
    "utc": "UTC",
}


def _finite_float(value, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _pos_int(value, default: int, *, minimum: int = 1) -> int:
    try:
        out = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, out)


def resolve_tz(tz_name: str | None) -> tuple[timezone, str]:
    raw = str(tz_name or "UTC").strip()
    key = raw.lower()
    if key in TZ_OFFSETS_MINUTES:
        mins = TZ_OFFSETS_MINUTES[key]
        label = TZ_SHORT_LABELS.get(key, raw)
        return timezone(timedelta(minutes=mins)), label
    m = re.match(r"^(?:utc|gmt)?\s*([+\-])(\d{1,2})(?::?(\d{2}))?$", key)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hrs = int(m.group(2))
        mins = int(m.group(3) or 0)
        total = sign * (hrs * 60 + mins)
        return timezone(timedelta(minutes=total)), f"UTC{m.group(1)}{hrs:02d}:{mins:02d}"
    return timezone.utc, "UTC"


def parse_timestamp(value, *, default_tz: str = "UTC") -> datetime | None:
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    m_date_only = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", text)
    if m_date_only:
        tz_obj, _ = resolve_tz(default_tz)
        return datetime(
            int(m_date_only.group(1)),
            int(m_date_only.group(2)),
            int(m_date_only.group(3)),
            23,
            59,
            tzinfo=tz_obj,
        )
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        m_ics = re.match(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})?(Z)?$", text)
        if not m_ics:
            return None
        tz_obj = timezone.utc if m_ics.group(7) else resolve_tz(default_tz)[0]
        dt = datetime(
            int(m_ics.group(1)),
            int(m_ics.group(2)),
            int(m_ics.group(3)),
            int(m_ics.group(4)),
            int(m_ics.group(5)),
            int(m_ics.group(6) or 0),
            tzinfo=tz_obj,
        )
    if dt.tzinfo is None:
        tz_obj, _ = resolve_tz(default_tz)
        dt = dt.replace(tzinfo=tz_obj)
    return dt


def format_dual_tz(dt: datetime, *, source_tz: str | None = None, local_tz: str = "Asia/Shanghai") -> str:
    local_obj, local_label = resolve_tz(local_tz)
    local_str = dt.astimezone(local_obj).strftime("%Y-%m-%d %H:%M")
    if source_tz:
        src_obj, src_label = resolve_tz(source_tz)
        src_str = dt.astimezone(src_obj).strftime("%Y-%m-%d %H:%M")
        if src_obj.utcoffset(dt) != local_obj.utcoffset(dt):
            return f"{src_str} {src_label} / {local_str} {local_label}"
    return f"{local_str} {local_label}"


def _parse_ics_file(text: str) -> list[dict]:
    events = []
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT" and current is not None:
            if current.get("start"):
                events.append(current)
            current = None
        elif current is not None and ":" in line:
            head, val = line.split(":", 1)
            key = head.split(";", 1)[0].upper()
            if key == "SUMMARY":
                current["title"] = val.strip()
            elif key == "DTSTART":
                current["start"] = val.strip()
            elif key == "DTEND":
                current["end"] = val.strip()
    return events


def _load_schedule_sources(sources) -> tuple[list[dict], list[dict], list[dict]]:
    deadlines: list[dict] = []
    booked: list[dict] = []
    candidates: list[dict] = []
    if not sources:
        return deadlines, booked, candidates
    raw_items = [sources] if isinstance(sources, (str, Path)) else list(sources)
    files: list[Path] = []
    for item in raw_items:
        p = Path(str(item)).expanduser()
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in (".json", ".jsonl", ".ics"):
                    files.append(child)
        elif p.is_file():
            files.append(p)
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if path.suffix.lower() == ".ics":
            booked.extend(_parse_ics_file(text))
            continue
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            if isinstance(parsed.get("deadlines"), list):
                deadlines.extend(r for r in parsed["deadlines"] if isinstance(r, dict))
            if isinstance(parsed.get("booked_slots"), list):
                booked.extend(r for r in parsed["booked_slots"] if isinstance(r, dict))
            if isinstance(parsed.get("candidate_slots"), list):
                candidates.extend(r for r in parsed["candidate_slots"] if isinstance(r, dict))
        elif isinstance(parsed, list):
            for row in parsed:
                if isinstance(row, dict):
                    kind = str(row.get("kind") or "").lower()
                    if kind == "booked":
                        booked.append(row)
                    elif kind == "candidate":
                        candidates.append(row)
                    else:
                        deadlines.append(row)
    return deadlines, booked, candidates


def _extract_slots_from_email_text(body: str, *, default_tz: str = "America/New_York") -> list[dict]:
    found = []
    pattern = r"(\d{4}-\d{2}-\d{2})[ T](\d{1,2}:\d{2})(?:\s*(UTC[+\-]\d{1,2}(?::\d{2})?|EST|EDT|PST|PDT|UTC|GMT|CET|JST))?"
    for m in re.finditer(pattern, str(body or ""), flags=re.IGNORECASE):
        date_part, time_part, tz_tok = m.group(1), m.group(2), m.group(3)
        tz_name = tz_tok or default_tz
        found.append({
            "start": f"{date_part}T{time_part}:00",
            "tz": tz_name,
            "duration_min": 45,
        })
    return found


def evaluate_schedule(
    *,
    deadlines: list[dict],
    booked_slots: list[dict],
    candidate_slots: list[dict],
    now_ts: float,
    local_tz: str = "Asia/Shanghai",
    warn_days: int = 7,
) -> dict:
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)

    parsed_booked = []
    for row in booked_slots:
        tz_name = str(row.get("tz") or local_tz)
        start = parse_timestamp(row.get("start"), default_tz=tz_name)
        if not start:
            continue
        dur_min = _pos_int(row.get("duration_min"), 60, minimum=5)
        end = parse_timestamp(row.get("end"), default_tz=tz_name) or (start + timedelta(minutes=dur_min))
        parsed_booked.append({
            "title": str(row.get("title") or "Booked event"),
            "start": start,
            "end": end,
            "tz": tz_name,
        })

    scored_deadlines = []
    for row in deadlines:
        tz_name = str(row.get("tz") or local_tz)
        due = parse_timestamp(row.get("due_at") or row.get("deadline") or row.get("date"), default_tz=tz_name)
        if not due:
            continue
        delta_h = (due - now_dt).total_seconds() / 3600.0
        if delta_h < 0:
            urgency = "overdue"
        elif delta_h <= 48:
            urgency = "critical"
        elif delta_h <= warn_days * 24:
            urgency = "soon"
        else:
            urgency = "upcoming"
        scored_deadlines.append({
            "title": str(row.get("title") or row.get("program") or "Application deadline"),
            "advisor": str(row.get("advisor") or ""),
            "kind": str(row.get("kind") or "deadline"),
            "urgency": urgency,
            "hours_left": round(delta_h, 1),
            "due_display": format_dual_tz(due, source_tz=tz_name, local_tz=local_tz),
            "prep_blocks": [
                format_dual_tz(due - timedelta(hours=48), source_tz=local_tz, local_tz=local_tz) + " (T-48h final freeze)",
                format_dual_tz(due - timedelta(hours=24), source_tz=local_tz, local_tz=local_tz) + " (T-24h dry run)",
            ] if urgency in ("critical", "soon") else [],
        })
    scored_deadlines.sort(key=lambda d: d["hours_left"])

    evaluated_candidates = []
    for row in candidate_slots:
        tz_name = str(row.get("tz") or "UTC")
        start = parse_timestamp(row.get("start"), default_tz=tz_name)
        if not start:
            continue
        dur_min = _pos_int(row.get("duration_min"), 45, minimum=10)
        end = parse_timestamp(row.get("end"), default_tz=tz_name) or (start + timedelta(minutes=dur_min))
        conflicts = [
            b["title"]
            for b in parsed_booked
            if start < b["end"] and end > b["start"]
        ]
        local_obj, _ = resolve_tz(local_tz)
        local_hour = start.astimezone(local_obj).hour
        late_night = local_hour >= 23 or local_hour < 7
        evaluated_candidates.append({
            "label": str(row.get("label") or row.get("title") or "Proposed slot"),
            "display": format_dual_tz(start, source_tz=tz_name, local_tz=local_tz),
            "duration_min": dur_min,
            "available": len(conflicts) == 0,
            "conflicts": conflicts,
            "late_night_local": late_night,
            "start_ts": start.timestamp(),
        })
    evaluated_candidates.sort(key=lambda c: (not c["available"], c["late_night_local"], c["start_ts"]))

    recommended = next((c for c in evaluated_candidates if c["available"]), None)
    return {
        "deadlines": scored_deadlines,
        "candidates": evaluated_candidates,
        "recommended_slot": recommended,
        "booked_count": len(parsed_booked),
    }


def format_schedule_markdown(report: dict, *, title: str = "Application Schedule & Booking Check") -> str:
    lines = [f"## {title}", ""]
    if report["candidates"]:
        lines.append("### Interview / Meeting Candidate Slots")
        for c in report["candidates"]:
            status = "CONFLICT (" + ", ".join(c["conflicts"]) + ")" if not c["available"] else (
                "AVAILABLE (late local hour)" if c["late_night_local"] else "AVAILABLE (recommended)"
            )
            lines.append(f"- **{c['label']}** — {c['display']} ({c['duration_min']} min): `{status}`")
        if report["recommended_slot"]:
            rec = report["recommended_slot"]
            lines.append("")
            lines.append(f"- **Recommended slot:** {rec['display']} (draft reply only; confirm with owner before sending)")
        else:
            lines.append("")
            lines.append("- **No conflict-free slot found:** propose 2 alternative slots to the advisor.")

    if report["deadlines"]:
        if report["candidates"]:
            lines.append("")
        lines.append("### Upcoming Deadlines & Prep Milestones")
        for d in report["deadlines"]:
            who = f" ({d['advisor']})" if d["advisor"] else ""
            hrs = f"{d['hours_left']}h left" if d["hours_left"] >= 0 else f"{abs(d['hours_left'])}h overdue"
            lines.append(f"- **[{d['urgency'].upper()}]** {d['title']}{who} — {d['due_display']} ({hrs})")
            for pb in d["prep_blocks"]:
                lines.append(f"  - Prep block: {pb}")

    return "\n".join(lines)


def main(event=None, waiting=None, now=None, chat_busy=False, **args):
    """Behavior Tree entrypoint for deadline tracking and interview slot booking."""
    now_val = _finite_float(now, time.time())
    if bool(chat_busy):
        return {"holding": True, "deferred_busy": True, "recheck_in": 5.0}

    local_tz = str(args.get("local_tz") or "Asia/Shanghai")
    warn_days = _pos_int(args.get("warn_days"), 7, minimum=1)
    title = str(args.get("title") or "Application Schedule & Booking Check")
    mode = "gate" if args.get("mode") == "gate" else "escalate"

    raw_events = list(waiting) if isinstance(waiting, list) else []
    if isinstance(event, dict) and event.get("kind"):
        ev_seq = event.get("seq")
        if ev_seq is not None:
            if not any(isinstance(r, dict) and r.get("seq") == ev_seq for r in raw_events):
                raw_events.append(event)
        elif event not in raw_events:
            raw_events.append(event)

    deadlines, booked, candidates = _load_schedule_sources(args.get("sources"))
    if isinstance(args.get("booked_slots"), list):
        booked.extend(r for r in args["booked_slots"] if isinstance(r, dict))
    if isinstance(args.get("deadlines"), list):
        deadlines.extend(r for r in args["deadlines"] if isinstance(r, dict))
    if isinstance(args.get("candidate_slots"), list):
        candidates.extend(r for r in args["candidate_slots"] if isinstance(r, dict))

    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        if kind == "calendar.due":
            deadlines.append({
                "title": data.get("title") or "Scheduled milestone",
                "advisor": data.get("advisor") or "",
                "kind": data.get("kind") or "calendar",
                "due_at": data.get("due_at") or ev.get("time") or now_val,
                "tz": data.get("tz") or local_tz,
            })
        elif kind == "email.received":
            if isinstance(data.get("candidate_slots"), list):
                candidates.extend(r for r in data["candidate_slots"] if isinstance(r, dict))
            body_text = f"{data.get('subject') or ''}\n{data.get('body') or ''}"
            extracted = _extract_slots_from_email_text(body_text, default_tz=str(data.get("tz") or "America/New_York"))
            for idx, slot in enumerate(extracted, start=1):
                slot["label"] = data.get("subject") or f"Email slot #{idx}"
                candidates.append(slot)

    if not deadlines and not candidates:
        return {"holding": True, "count": 0, "recheck_in": None}

    report = evaluate_schedule(
        deadlines=deadlines,
        booked_slots=booked,
        candidate_slots=candidates,
        now_ts=now_val,
        local_tz=local_tz,
        warn_days=warn_days,
    )
    markdown = format_schedule_markdown(report, title=title)
    consume_seqs = [r["seq"] for r in raw_events if isinstance(r, dict) and r.get("seq") is not None]

    if mode == "gate":
        return {
            "ready": True,
            "summary": markdown,
            "schedule": report,
            "consume_seqs": consume_seqs,
            "recheck_in": None,
        }
    return {
        "escalate": markdown,
        "schedule": report,
        "consume_seqs": consume_seqs,
        "recheck_in": None,
    }
