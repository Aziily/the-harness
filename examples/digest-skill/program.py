"""World-agnostic daily digest Behavior Tree skill.

Pure Python 3.11 stdlib, 100% read-only (passes L4 `check_read_only_python_source`
and the `stage_entries` loader gate with zero module-level calls or disk writes).
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import time
import xml.etree.ElementTree as ET

SUPPORTED_SUFFIXES = (".md", ".markdown", ".json", ".jsonl", ".xml", ".rss", ".atom")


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


def _clean_text(value, limit: int = 180) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _format_ts(raw_ts) -> str:
    if raw_ts is None or raw_ts == "":
        return ""
    if isinstance(raw_ts, (int, float)) and math.isfinite(float(raw_ts)):
        dt = datetime.fromtimestamp(float(raw_ts), tz=timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    return _clean_text(raw_ts, limit=40)


def parse_markdown_log(text: str, *, source: str = "log.md") -> list[dict]:
    """Extract section headings and bullet/timestamped entries from a Markdown log."""
    items: list[dict] = []
    current_section = ""
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        heading = re.match(r"^#{1,6}\s+(.+)$", line)
        if heading:
            current_section = _clean_text(heading.group(1), limit=80)
            continue
        bullet = re.match(r"^[-*+]\s+(?:\[(?P<ts>[^\]]+)\]\s+)?(?P<body>.+)$", line)
        if bullet:
            items.append({
                "source": source,
                "title": _clean_text(bullet.group("body"), limit=180),
                "timestamp": _clean_text(bullet.group("ts") or "", limit=40),
                "summary": "",
                "tags": [current_section] if current_section else [],
            })
            continue
        dated = re.match(
            r"^(?P<ts>\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?)[:\s-]+(?P<body>.+)$",
            line,
        )
        if dated:
            items.append({
                "source": source,
                "title": _clean_text(dated.group("body"), limit=180),
                "timestamp": dated.group("ts"),
                "summary": "",
                "tags": [current_section] if current_section else [],
            })
    return items


def _record_to_item(record: dict, *, source: str) -> dict | None:
    title = _clean_text(
        record.get("title")
        or record.get("message")
        or record.get("event")
        or record.get("name")
        or record.get("summary")
        or "",
        limit=140,
    )
    if not title:
        return None
    timestamp = _format_ts(
        record.get("timestamp") or record.get("ts") or record.get("date") or record.get("created_at") or ""
    )
    summary = _clean_text(record.get("summary") or record.get("detail") or record.get("body") or "", limit=180)
    if summary == title:
        summary = ""
    tags: list[str] = []
    raw_tags = record.get("tags")
    if isinstance(raw_tags, list):
        tags.extend(_clean_text(t, limit=40) for t in raw_tags if str(t).strip())
    elif isinstance(raw_tags, str) and raw_tags.strip():
        tags.append(_clean_text(raw_tags, limit=40))
    level = record.get("level")
    if isinstance(level, str) and level.strip():
        tags.append(level.strip().lower())
    return {
        "source": source,
        "title": title,
        "timestamp": timestamp,
        "summary": summary,
        "tags": list(dict.fromkeys(tags)),
    }


def parse_json_log(text: str, *, source: str = "events.json") -> list[dict]:
    """Parse a JSON array, {items|entries|events|records} object, or JSONL stream."""
    stripped = str(text or "").strip()
    if not stripped:
        return []
    records: list[dict] = []
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        for line in stripped.splitlines():
            chunk = line.strip()
            if not chunk:
                continue
            try:
                obj = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    else:
        if isinstance(parsed, list):
            records = [item for item in parsed if isinstance(item, dict)]
        elif isinstance(parsed, dict):
            for key in ("items", "entries", "events", "records"):
                nested = parsed.get(key)
                if isinstance(nested, list):
                    records = [item for item in nested if isinstance(item, dict)]
                    break
            else:
                records = [parsed]
    items: list[dict] = []
    for record in records:
        item = _record_to_item(record, source=source)
        if item is not None:
            items.append(item)
    return items


def _local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _child_text(element: ET.Element, *names: str) -> str:
    wanted = {name.lower() for name in names}
    for child in element:
        if _local_tag(child.tag) in wanted:
            text = "".join(child.itertext()).strip()
            if text:
                return text
            href = child.attrib.get("href")
            if href:
                return href.strip()
    return ""


def parse_rss_items(text: str, *, source: str = "feed.xml") -> list[dict]:
    """Parse RSS 2.0 (<item>) or Atom (<entry>) XML text into normalized items."""
    stripped = str(text or "").strip()
    if not stripped:
        return []
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError:
        return []
    items: list[dict] = []
    for elem in root.iter():
        if _local_tag(elem.tag) not in ("item", "entry"):
            continue
        title = _clean_text(_child_text(elem, "title"), limit=140)
        if not title:
            continue
        timestamp = _clean_text(_child_text(elem, "pubDate", "published", "updated", "date"), limit=40)
        link = _clean_text(_child_text(elem, "link"), limit=160)
        desc = _clean_text(_child_text(elem, "description", "summary", "content"), limit=160)
        summary = f"{desc} ({link})".strip() if desc and link else (desc or link)
        items.append({
            "source": source,
            "title": title,
            "timestamp": timestamp,
            "summary": summary,
            "tags": ["rss"],
        })
    return items


def _expand_sources(sources) -> list[Path]:
    if not sources:
        return []
    raw_list = [sources] if isinstance(sources, (str, Path)) else list(sources)
    files: list[Path] = []
    seen: set[Path] = set()
    for entry in raw_list:
        path = Path(entry)
        if path.is_file():
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(path)
        elif path.is_dir():
            for child in sorted(path.iterdir()):
                if child.is_file() and child.suffix.lower() in SUPPORTED_SUFFIXES:
                    resolved = child.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        files.append(child)
    return files


def collect_file_items(sources, *, max_items_per_source: int = 20) -> list[dict]:
    """Read supported Markdown, JSON/JSONL, and RSS/Atom files into normalized item dicts."""
    collected: list[dict] = []
    for path in _expand_sources(sources):
        text = path.read_text(encoding="utf-8", errors="replace")
        suffix = path.suffix.lower()
        name = path.name
        if suffix in (".md", ".markdown"):
            parsed = parse_markdown_log(text, source=name)
        elif suffix in (".json", ".jsonl"):
            parsed = parse_json_log(text, source=name)
        elif suffix in (".xml", ".rss", ".atom"):
            parsed = parse_rss_items(text, source=name)
        else:
            parsed = []
        collected.extend(parsed[: max(0, max_items_per_source)])
    return collected


def event_to_item(event: dict) -> dict | None:
    """Normalize a runtime observation event (`feed.new_item`, `calendar.due`, `folder.changed`, etc.)."""
    if not isinstance(event, dict):
        return None
    kind = str(event.get("kind") or "").strip()
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    ts = _format_ts(data.get("published") or data.get("due_at") or event.get("time"))

    if kind == "feed.new_item":
        source = _clean_text(data.get("feed_title") or data.get("feed_url") or event.get("place") or "feeds", limit=60)
        title = _clean_text(data.get("title") or data.get("link") or "New feed item", limit=140)
        desc = _clean_text(data.get("summary") or data.get("description") or "", limit=140)
        link = _clean_text(data.get("link") or data.get("url") or "", limit=140)
        summary = f"{desc} ({link})".strip() if desc and link else (desc or link)
        return {"source": source, "title": title, "timestamp": ts, "summary": summary, "tags": ["feed.new_item"]}

    if kind == "calendar.due":
        title = _clean_text(data.get("title") or data.get("summary") or "Calendar reminder", limit=140)
        summary = _clean_text(data.get("note") or data.get("description") or "", limit=160)
        return {"source": "calendar", "title": title, "timestamp": ts, "summary": summary, "tags": ["calendar.due"]}

    if kind == "folder.changed":
        raw_files = data.get("files") if isinstance(data.get("files"), list) else []
        names = []
        for entry in raw_files:
            val = entry.get("filename") or entry.get("path") if isinstance(entry, dict) else entry
            if isinstance(val, str) and val.strip():
                names.append(val.strip())
        place = _clean_text(event.get("place") or "workspace", limit=60)
        if names:
            preview = ", ".join(names[:4]) + (f" (+{len(names) - 4} more)" if len(names) > 4 else "")
            title = _clean_text(f"{len(names)} file(s) changed: {preview}", limit=140)
        else:
            title = "Folder changed"
        return {"source": place, "title": title, "timestamp": ts, "summary": "", "tags": ["folder.changed"]}

    title = _clean_text(
        data.get("title") or data.get("text") or data.get("message") or kind or "Event",
        limit=140,
    )
    source = _clean_text(event.get("place") or kind or "events", limit=60)
    summary = _clean_text(data.get("summary") or "", limit=160)
    tags = [kind] if kind else []
    return {"source": source, "title": title, "timestamp": ts, "summary": summary, "tags": tags}


def format_digest(
    items: list[dict],
    *,
    title: str = "Daily Digest",
    date_label: str | None = None,
    max_items: int = 25,
) -> str:
    """Render normalized digest items as a deterministic Markdown summary."""
    label = date_label or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    header = f"# {title} ({label})"
    selected = items[: max(0, max_items)]
    if not selected:
        return f"{header}\n\nNo items found."

    grouped: dict[str, list[dict]] = {}
    for item in selected:
        src = str(item.get("source") or "other")
        grouped.setdefault(src, []).append(item)

    lines = [header, "", f"Total items: {len(selected)} across {len(grouped)} source(s)."]
    for src, group in grouped.items():
        lines.extend(["", f"## {src} ({len(group)})"])
        for entry in group:
            ts = f"[{entry['timestamp']}] " if entry.get("timestamp") else ""
            tags = entry.get("tags") or []
            tag_str = f" `{'` `'.join(str(t) for t in tags)}`" if tags else ""
            lines.append(f"- {ts}{entry.get('title', '')}{tag_str}")
            if entry.get("summary"):
                lines.append(f"  - {entry['summary']}")
    return "\n".join(lines) + "\n"


def build_digest(
    sources=None,
    *,
    events: list[dict] | None = None,
    title: str = "Daily Digest",
    date_label: str | None = None,
    max_items: int = 25,
    max_items_per_source: int = 20,
) -> str:
    """Build a deterministic Markdown digest from runtime events and/or local files."""
    items: list[dict] = []
    for ev in events or ():
        item = event_to_item(ev)
        if item is not None:
            items.append(item)
    if sources:
        items.extend(collect_file_items(sources, max_items_per_source=max_items_per_source))
    return format_digest(items, title=title, date_label=date_label, max_items=max_items)


def _matches_filter(cand: dict, event: dict | None, match_cfg) -> bool:
    if not isinstance(cand, dict):
        return False
    if cand.get("scope") == "muted":
        return False
    if cand.get("own") and cand.get("kind") not in ("room.handoff", "folder.changed"):
        return False
    cand_data = cand.get("data") if isinstance(cand.get("data"), dict) else {}

    if isinstance(match_cfg, dict) and match_cfg:
        for key, expected in match_cfg.items():
            if key == "kinds" and isinstance(expected, (list, tuple, set)):
                if cand.get("kind") not in expected:
                    return False
            elif key == "data" and isinstance(expected, dict):
                for dk, dv in expected.items():
                    if cand_data.get(dk) != dv:
                        return False
            elif isinstance(key, str) and key.startswith("data."):
                if cand_data.get(key[5:]) != expected:
                    return False
            else:
                if cand.get(key) != expected:
                    return False
        return True

    if isinstance(event, dict) and event.get("kind"):
        if cand.get("kind") != event.get("kind"):
            return False
    return True


def main(event=None, waiting=None, now=None, chat_busy=False, **args) -> dict:
    """Behavior Tree program skill entrypoint for daily digest batching and summarization."""
    now_val = _finite_float(now, time.time())
    title = str(args.get("digest_title") or "Daily Digest")
    date_label = args.get("date_label") or datetime.fromtimestamp(now_val, tz=timezone.utc).strftime("%Y-%m-%d")
    min_items = _pos_int(args.get("min_items"), 1, minimum=1)
    max_wait_s = max(0.0, _finite_float(args.get("max_wait_s"), 3600.0))
    max_items = _pos_int(args.get("max_items"), 25, minimum=1)
    sources = args.get("sources")
    match_cfg = args.get("match")
    mode = "gate" if args.get("mode") == "gate" else "escalate"

    raw_list = list(waiting) if isinstance(waiting, list) else []
    if isinstance(event, dict) and event.get("kind"):
        ev_seq = event.get("seq")
        if ev_seq is not None:
            if not any(isinstance(r, dict) and r.get("seq") == ev_seq for r in raw_list):
                raw_list.append(event)
        elif event not in raw_list:
            raw_list.append(event)

    filtered = [r for r in raw_list if _matches_filter(r, event, match_cfg)]
    filtered.sort(key=lambda r: (_finite_float(r.get("time"), now_val), str(r.get("seq") or "")))

    if bool(chat_busy):
        return {
            "holding": True,
            "deferred_busy": True,
            "count": len(filtered),
            "recheck_in": 5.0,
        }

    file_items = collect_file_items(sources) if sources else []
    total_count = len(filtered) + len(file_items)
    if total_count == 0:
        return {"holding": True, "count": 0, "recheck_in": None}

    earliest_ts = min((_finite_float(r.get("time"), now_val) for r in filtered), default=now_val)
    elapsed_s = max(0.0, now_val - earliest_ts)
    if total_count < min_items and elapsed_s < max_wait_s:
        remaining = round(max(0.0, max_wait_s - elapsed_s), 3)
        return {
            "holding": True,
            "count": total_count,
            "recheck_in": remaining,
        }

    consume_seqs = [r["seq"] for r in filtered if r.get("seq") is not None]
    digest = build_digest(
        sources=sources,
        events=filtered,
        title=title,
        date_label=date_label,
        max_items=max_items,
    )

    if mode == "gate":
        return {
            "ready": True,
            "summary": digest,
            "consume_seqs": consume_seqs,
            "recheck_in": None,
        }
    return {
        "escalate": digest,
        "consume_seqs": consume_seqs,
        "recheck_in": None,
    }
