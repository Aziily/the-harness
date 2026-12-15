"""Advisor & lab dossier importer and research-fit ranker Behavior Tree skill.

Pure Python 3.11 stdlib, 100% read-only (zero module-level calls or disk writes).
"""

from __future__ import annotations

import csv
import io
import json
import math
from pathlib import Path
import re
import time

SUPPORTED_SUFFIXES = (".csv", ".tsv", ".json", ".jsonl", ".md", ".markdown")

FIELD_ALIASES = {
    "name": ("name", "professor", "advisor", "faculty", "mentor", "导师", "姓名", "教授"),
    "institution": ("institution", "university", "school", "affiliation", "org", "学校", "院校", "机构"),
    "lab": ("lab", "group", "department", "center", "实验室", "课题组"),
    "email": ("email", "mail", "contact", "邮箱"),
    "homepage": ("homepage", "website", "url", "web", "page", "主页", "网站"),
    "scholar": ("scholar", "google_scholar", "openreview", "学术主页"),
    "areas": ("areas", "interests", "research", "topics", "keywords", "研究方向", "方向"),
    "recent_papers": ("recent_papers", "papers", "publications", "代表作", "论文"),
    "deadline": ("deadline", "due", "application_deadline", "截止日期", "截止"),
    "status": ("status", "stage", "状态"),
    "notes": ("notes", "note", "comment", "remarks", "备注"),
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


def _split_list(value) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value or "").strip()
    if not text:
        return []
    parts = re.split(r"[,;；、|/]+", text)
    return [p.strip() for p in parts if p.strip()]


def _extract_email(text: str) -> str:
    m = re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", str(text or ""))
    return m.group(0).lower() if m else ""


def _extract_url(text: str) -> str:
    m = re.search(r"https?://[^\s)\]>\"']+", str(text or ""))
    return m.group(0).rstrip(".,;") if m else ""


def _normalize_record(raw: dict, *, source: str = "") -> dict | None:
    if not isinstance(raw, dict):
        return None
    lower_map = {str(k).strip().lower(): v for k, v in raw.items() if k is not None}

    def pick(field: str):
        for alias in FIELD_ALIASES[field]:
            if alias in lower_map and str(lower_map[alias] or "").strip():
                return lower_map[alias]
        return ""

    name = str(pick("name") or "").strip()
    if not name:
        return None

    email_raw = str(pick("email") or "").strip()
    email = _extract_email(email_raw) or email_raw.lower()
    homepage_raw = str(pick("homepage") or "").strip()
    homepage = _extract_url(homepage_raw) or homepage_raw
    scholar_raw = str(pick("scholar") or "").strip()
    scholar = _extract_url(scholar_raw) or scholar_raw

    record = {
        "name": name,
        "institution": str(pick("institution") or "").strip(),
        "lab": str(pick("lab") or "").strip(),
        "email": email,
        "homepage": homepage,
        "scholar": scholar,
        "areas": _split_list(pick("areas")),
        "recent_papers": _split_list(pick("recent_papers")),
        "deadline": str(pick("deadline") or "").strip(),
        "status": str(pick("status") or "to_contact").strip(),
        "notes": str(pick("notes") or "").strip(),
        "source": source,
    }
    missing = []
    if not record["email"]:
        missing.append("email")
    if not record["homepage"] and not record["scholar"]:
        missing.append("homepage")
    if not record["areas"]:
        missing.append("areas")
    record["missing_fields"] = missing
    return record


def parse_delimited_advisors(text: str, *, delimiter: str = ",", source: str = "") -> list[dict]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")), delimiter=delimiter)
    out = []
    for row in reader:
        rec = _normalize_record(row, source=source)
        if rec:
            out.append(rec)
    return out


def parse_json_advisors(text: str, *, source: str = "") -> list[dict]:
    stripped = text.strip()
    if not stripped:
        return []
    raw_rows = []
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, list):
            raw_rows = parsed
        elif isinstance(parsed, dict):
            if isinstance(parsed.get("advisors"), list):
                raw_rows = parsed["advisors"]
            else:
                raw_rows = [parsed]
    except json.JSONDecodeError:
        for line in stripped.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    raw_rows.append(obj)
            except json.JSONDecodeError:
                continue
    out = []
    for row in raw_rows:
        rec = _normalize_record(row, source=source)
        if rec:
            out.append(rec)
    return out


def parse_markdown_advisors(text: str, *, source: str = "") -> list[dict]:
    """Parse advisor sections headed by `## Name (Institution)` or bulleted key-value blocks."""
    records = []
    current: dict | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        heading = re.match(r"^#{2,3}\s+(.+)$", line)
        if heading:
            if current:
                rec = _normalize_record(current, source=source)
                if rec:
                    records.append(rec)
            title = heading.group(1).strip()
            inst = ""
            m_paren = re.match(r"^(.+?)\s*[\(（—\-]\s*([^\)）]+?)[\)）]?$", title)
            if m_paren:
                title = m_paren.group(1).strip()
                inst = m_paren.group(2).strip()
            current = {"name": title, "institution": inst}
            continue
        kv = re.match(r"^[-*]\s*(?:\*\*)?([^:*：]+?)(?:\*\*)?\s*[:：]\s*(.+)$", line)
        if kv and current is not None:
            k = kv.group(1).strip().lower()
            v = kv.group(2).strip()
            current[k] = v
            continue
        if current is not None:
            email = _extract_email(line)
            if email and not current.get("email"):
                current["email"] = email
            url = _extract_url(line)
            if url and not current.get("homepage"):
                current["homepage"] = url
    if current:
        rec = _normalize_record(current, source=source)
        if rec:
            records.append(rec)
    return records


def _parse_file(path: Path) -> list[dict]:
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if suffix == ".csv":
        return parse_delimited_advisors(text, delimiter=",", source=path.name)
    if suffix == ".tsv":
        return parse_delimited_advisors(text, delimiter="\t", source=path.name)
    if suffix in (".json", ".jsonl"):
        return parse_json_advisors(text, source=path.name)
    return parse_markdown_advisors(text, source=path.name)


def _merge_advisors(records: list[dict]) -> list[dict]:
    by_key: dict[str, dict] = {}
    order: list[str] = []
    for rec in records:
        key = rec["email"] or f"{rec['name'].lower()}::{rec['institution'].lower()}"
        if key not in by_key:
            by_key[key] = dict(rec)
            order.append(key)
        else:
            existing = by_key[key]
            for fld in ("institution", "lab", "email", "homepage", "scholar", "deadline", "notes"):
                if not existing.get(fld) and rec.get(fld):
                    existing[fld] = rec[fld]
            for list_fld in ("areas", "recent_papers"):
                merged = list(dict.fromkeys([*(existing.get(list_fld) or []), *(rec.get(list_fld) or [])]))
                existing[list_fld] = merged
            missing = []
            if not existing["email"]:
                missing.append("email")
            if not existing["homepage"] and not existing["scholar"]:
                missing.append("homepage")
            if not existing["areas"]:
                missing.append("areas")
            existing["missing_fields"] = missing
    return [by_key[k] for k in order]


def rank_advisors(records: list[dict], interests=None) -> list[dict]:
    interest_terms = [t.lower() for t in _split_list(interests)]
    ranked = []
    for rec in records:
        haystack = " ".join([
            rec.get("lab", ""),
            " ".join(rec.get("areas") or []),
            " ".join(rec.get("recent_papers") or []),
            rec.get("notes", ""),
        ]).lower()
        matched = [term for term in interest_terms if term in haystack]
        score = round(len(matched) / len(interest_terms), 2) if interest_terms else 0.0
        enriched = dict(rec)
        enriched["matched_interests"] = matched
        enriched["fit_score"] = score
        ranked.append(enriched)
    ranked.sort(key=lambda r: (-r["fit_score"], len(r.get("missing_fields") or []), r["name"].lower()))
    return ranked


def format_advisors_markdown(advisors: list[dict], *, title: str = "Imported Advisor Dossier", max_items: int = 40) -> str:
    lines = [f"## {title}", ""]
    lines.append(f"- **Advisors imported (deduplicated):** {len(advisors)}")
    incomplete = [a for a in advisors if a.get("missing_fields")]
    if incomplete:
        lines.append(f"- **Entries with missing info:** {len(incomplete)}")
    lines.append("")
    lines.append("| Advisor | Institution / Lab | Fit | Areas | Deadline | Missing |")
    lines.append("|---|---|---:|---|---|---|")
    for adv in advisors[:max_items]:
        org = " · ".join(p for p in (adv.get("institution"), adv.get("lab")) if p) or "—"
        fit = f"{int(adv['fit_score'] * 100)}%" if adv.get("matched_interests") else "—"
        areas = ", ".join((adv.get("areas") or [])[:4]) or "—"
        ddl = adv.get("deadline") or "—"
        miss = ", ".join(adv.get("missing_fields") or []) or "OK"
        lines.append(f"| **{adv['name']}** | {org} | {fit} | {areas} | {ddl} | {miss} |")
    return "\n".join(lines)


def _resolve_paths(sources, events) -> list[Path]:
    paths = []
    raw_sources = []
    if sources:
        raw_sources.extend([sources] if isinstance(sources, (str, Path)) else list(sources))
    for ev in events:
        data = ev.get("data")
        if isinstance(data, dict) and isinstance(data.get("files"), list):
            base_dir = data.get("root") or data.get("dir") or ""
            for f in data["files"]:
                if isinstance(f, str):
                    p = Path(base_dir) / f if base_dir else Path(f)
                    raw_sources.append(p)
    for item in raw_sources:
        p = Path(str(item)).expanduser()
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in SUPPORTED_SUFFIXES:
                    paths.append(child)
        elif p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES:
            paths.append(p)
    return list(dict.fromkeys(paths))


def main(event=None, waiting=None, now=None, chat_busy=False, **args):
    """Behavior Tree entrypoint for importing and ranking advisor rosters."""
    _ = _finite_float(now, time.time())
    if bool(chat_busy):
        return {"holding": True, "deferred_busy": True, "recheck_in": 5.0}

    title = str(args.get("title") or "Imported Advisor Dossier")
    max_items = _pos_int(args.get("max_items"), 40, minimum=1)
    interests = args.get("applicant_interests")
    sources = args.get("sources")
    mode = "gate" if args.get("mode") == "gate" else "escalate"

    raw_events = list(waiting) if isinstance(waiting, list) else []
    if isinstance(event, dict) and event.get("kind"):
        ev_seq = event.get("seq")
        if ev_seq is not None:
            if not any(isinstance(r, dict) and r.get("seq") == ev_seq for r in raw_events):
                raw_events.append(event)
        elif event not in raw_events:
            raw_events.append(event)

    records = []
    for path in _resolve_paths(sources, raw_events):
        records.extend(_parse_file(path))

    for ev in raw_events:
        data = ev.get("data") if isinstance(ev, dict) else None
        if isinstance(data, dict) and isinstance(data.get("advisors"), list):
            for row in data["advisors"]:
                rec = _normalize_record(row, source=str(ev.get("kind") or "event"))
                if rec:
                    records.append(rec)

    if not records:
        return {"holding": True, "count": 0, "recheck_in": None}

    merged = _merge_advisors(records)
    ranked = rank_advisors(merged, interests=interests)
    report = format_advisors_markdown(ranked, title=title, max_items=max_items)
    consume_seqs = [r["seq"] for r in raw_events if isinstance(r, dict) and r.get("seq") is not None]

    if mode == "gate":
        return {
            "ready": True,
            "summary": report,
            "advisors": ranked,
            "consume_seqs": consume_seqs,
            "recheck_in": None,
        }
    return {
        "escalate": report,
        "advisors": ranked,
        "consume_seqs": consume_seqs,
        "recheck_in": None,
    }
