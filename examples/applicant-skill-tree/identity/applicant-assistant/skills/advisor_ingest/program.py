"""Advisor & lab dossier importer, CV-calibrated positioning estimator & reputation ranker.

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
PROFILE_FILENAMES = ("applicant_profile.json", "cv_profile.json", "cv_context.json")
INTEL_FILENAMES = ("research_intel.json", "lab_intel.json", "advisor_reputation.json")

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

TIER_LABELS = {
    "reach": "冲刺 (Reach)",
    "target": "主申 (Target)",
    "safe": "保底 (Safe)",
    "needs_intel": "待联网调研",
}

CONFIDENCE_WEIGHT = {"high": 1.0, "medium": 0.75, "low": 0.45}


def _finite_float(value, default: float | None = 0.0) -> float | None:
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


def _advisor_key(name: str, institution: str = "", email: str = "") -> str:
    clean_email = _extract_email(email) or str(email or "").strip().lower()
    if clean_email:
        return clean_email
    return f"{str(name or '').strip().lower()}::{str(institution or '').strip().lower()}"


def _normalize_profile(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    gpa = _finite_float(raw.get("gpa"), None)
    gpa_scale = _finite_float(raw.get("gpa_scale"), 4.0) or 4.0
    if gpa is not None and gpa_scale > 0 and gpa_scale != 4.0:
        gpa_4 = round(gpa * 4.0 / gpa_scale, 2)
    else:
        gpa_4 = round(gpa, 2) if gpa is not None else None
    return {
        "name": str(raw.get("name") or raw.get("applicant_name") or "").strip(),
        "background": str(raw.get("background") or raw.get("degree") or "").strip(),
        "gpa_4": gpa_4,
        "first_author_top_pubs": _finite_float(raw.get("first_author_top_pubs"), None),
        "total_pubs": _finite_float(raw.get("total_pubs"), None),
        "research_years": _finite_float(raw.get("research_years"), None),
        "strong_letters": bool(raw.get("strong_letters", False)),
        "interests": _split_list(raw.get("interests") or raw.get("research_interests")),
    }


def _normalize_intel_entry(raw: dict) -> dict:
    if not isinstance(raw, dict):
        return {}
    past = raw.get("past_students_avg") if isinstance(raw.get("past_students_avg"), dict) else {}
    rep = raw.get("reputation") if isinstance(raw.get("reputation"), dict) else {}
    return {
        "name": str(raw.get("name") or raw.get("advisor") or "").strip(),
        "institution": str(raw.get("institution") or raw.get("university") or "").strip(),
        "email": (_extract_email(raw.get("email") or "") or str(raw.get("email") or "").strip().lower()),
        "past_students_avg": {
            "avg_first_author_top_pubs": _finite_float(past.get("avg_first_author_top_pubs"), None),
            "avg_total_pubs": _finite_float(past.get("avg_total_pubs"), None),
            "avg_gpa": _finite_float(past.get("avg_gpa"), None),
            "sample_size": int(past["sample_size"]) if isinstance(past.get("sample_size"), (int, float)) else 0,
            "typical_background": str(past.get("typical_background") or "").strip(),
            "placement_notes": str(past.get("placement_notes") or "").strip(),
            "sources": _split_list(past.get("sources")),
        } if past else {},
        "reputation": {
            "rating_5": _finite_float(rep.get("rating_5"), None),
            "mentoring_style": str(rep.get("mentoring_style") or "").strip(),
            "work_life_balance": str(rep.get("work_life_balance") or "").strip(),
            "funding": str(rep.get("funding") or "").strip(),
            "graduation_rate": str(rep.get("graduation_rate") or "").strip(),
            "green_flags": _split_list(rep.get("green_flags")),
            "red_flags": _split_list(rep.get("red_flags")),
            "summary": str(rep.get("summary") or "").strip(),
            "sources": _split_list(rep.get("sources")),
            "confidence": str(rep.get("confidence") or "medium").strip().lower(),
        } if rep else {},
    }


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
    if isinstance(raw.get("past_students_avg"), dict) or isinstance(raw.get("reputation"), dict):
        intel = _normalize_intel_entry(raw)
        if intel.get("past_students_avg"):
            record["past_students_avg"] = intel["past_students_avg"]
        if intel.get("reputation"):
            record["reputation"] = intel["reputation"]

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
            elif "gpa" in parsed or "first_author_top_pubs" in parsed or "research_intel" in parsed:
                return []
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
            current[kv.group(1).strip().lower()] = kv.group(2).strip()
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


def _parse_file(path: Path) -> tuple[list[dict], dict, list[dict]]:
    """Return `(advisors, applicant_profile, intel_entries)` discovered in a file."""
    name_low = path.name.lower()
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        return [], {}, []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], {}, []

    if name_low in PROFILE_FILENAMES:
        try:
            return [], _normalize_profile(json.loads(text)), []
        except json.JSONDecodeError:
            return [], {}, []

    if name_low in INTEL_FILENAMES:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return [], {}, []
        entries = []
        if isinstance(parsed, list):
            entries = [_normalize_intel_entry(x) for x in parsed if isinstance(x, dict)]
        elif isinstance(parsed, dict):
            raw_list = parsed.get("advisors") or parsed.get("research_intel") or []
            if isinstance(raw_list, list):
                entries = [_normalize_intel_entry(x) for x in raw_list if isinstance(x, dict)]
            elif isinstance(raw_list, dict):
                entries = [_normalize_intel_entry({**v, "name": v.get("name") or k}) for k, v in raw_list.items() if isinstance(v, dict)]
        return [], {}, [e for e in entries if e]

    if suffix == ".csv":
        return parse_delimited_advisors(text, delimiter=",", source=path.name), {}, []
    if suffix == ".tsv":
        return parse_delimited_advisors(text, delimiter="\t", source=path.name), {}, []
    if suffix in (".json", ".jsonl"):
        return parse_json_advisors(text, source=path.name), {}, []
    return parse_markdown_advisors(text, source=path.name), {}, []


def _merge_advisors(records: list[dict], intel_entries: list[dict] | None = None) -> list[dict]:
    by_key: dict[str, dict] = {}
    name_index: dict[str, str] = {}
    order: list[str] = []

    for rec in records:
        key = _advisor_key(rec["name"], rec.get("institution", ""), rec.get("email", ""))
        if key not in by_key:
            by_key[key] = dict(rec)
            order.append(key)
        else:
            existing = by_key[key]
            for fld in ("institution", "lab", "email", "homepage", "scholar", "deadline", "notes"):
                if not existing.get(fld) and rec.get(fld):
                    existing[fld] = rec[fld]
            for list_fld in ("areas", "recent_papers"):
                existing[list_fld] = list(dict.fromkeys([*(existing.get(list_fld) or []), *(rec.get(list_fld) or [])]))
            if rec.get("past_students_avg") and not existing.get("past_students_avg"):
                existing["past_students_avg"] = rec["past_students_avg"]
            if rec.get("reputation") and not existing.get("reputation"):
                existing["reputation"] = rec["reputation"]
            missing = []
            if not existing["email"]:
                missing.append("email")
            if not existing["homepage"] and not existing["scholar"]:
                missing.append("homepage")
            if not existing["areas"]:
                missing.append("areas")
            existing["missing_fields"] = missing
        name_index[rec["name"].strip().lower()] = key

    for entry in (intel_entries or []):
        if not isinstance(entry, dict):
            continue
        k_exact = _advisor_key(entry.get("name", ""), entry.get("institution", ""), entry.get("email", ""))
        target_key = k_exact if k_exact in by_key else name_index.get(str(entry.get("name") or "").strip().lower())
        if not target_key or target_key not in by_key:
            continue
        target = by_key[target_key]
        if entry.get("past_students_avg"):
            target["past_students_avg"] = entry["past_students_avg"]
        if entry.get("reputation"):
            target["reputation"] = entry["reputation"]

    return [by_key[k] for k in order]


def estimate_positioning(advisor: dict, profile: dict, fit_score: float) -> dict:
    """Compare applicant CV metrics against a lab's past admitted students' average bar."""
    past = advisor.get("past_students_avg") if isinstance(advisor.get("past_students_avg"), dict) else {}
    has_profile = bool(profile and (profile.get("first_author_top_pubs") is not None or profile.get("total_pubs") is not None or profile.get("gpa_4") is not None))
    has_past = bool(past and (past.get("avg_first_author_top_pubs") is not None or past.get("avg_total_pubs") is not None or past.get("avg_gpa") is not None))

    if not has_profile or not has_past:
        return {
            "tier": "needs_intel",
            "tier_label": TIER_LABELS["needs_intel"],
            "bar_delta": None,
            "admission_score": 0.5,
            "rationale": "缺少申请者 CV 量化指标或该组往届学生均线，建议先联网检索并补全。",
        }

    deltas = []
    reasons = []
    app_top = profile.get("first_author_top_pubs")
    lab_top = past.get("avg_first_author_top_pubs")
    if app_top is not None and lab_top is not None:
        diff_top = app_top - lab_top
        deltas.append(max(-1.5, min(1.5, diff_top * 0.55)))
        reasons.append(f"一作顶会 {app_top:g} vs 组均线 {lab_top:g}")

    app_tot = profile.get("total_pubs")
    lab_tot = past.get("avg_total_pubs")
    if app_tot is not None and lab_tot is not None:
        diff_tot = app_tot - lab_tot
        deltas.append(max(-1.0, min(1.0, diff_tot * 0.22)))
        reasons.append(f"总论文 {app_tot:g} vs {lab_tot:g}")

    app_gpa = profile.get("gpa_4")
    lab_gpa = past.get("avg_gpa")
    if app_gpa is not None and lab_gpa is not None:
        diff_gpa = app_gpa - lab_gpa
        deltas.append(max(-0.8, min(0.8, diff_gpa * 1.4)))
        reasons.append(f"GPA {app_gpa:.2f} vs {lab_gpa:.2f}")

    # Research fit and strong letters nudge competitiveness modestly
    fit_bonus = (fit_score - 0.5) * 0.45
    letter_bonus = 0.15 if profile.get("strong_letters") else 0.0
    bar_delta = round((sum(deltas) / len(deltas) if deltas else 0.0) + fit_bonus + letter_bonus, 2)

    if bar_delta >= 0.55:
        tier = "safe"
        admission_score = 0.90
    elif bar_delta >= -0.35:
        tier = "target"
        admission_score = 0.85
    else:
        tier = "reach"
        admission_score = max(0.30, round(0.65 + bar_delta * 0.25, 2))

    return {
        "tier": tier,
        "tier_label": TIER_LABELS[tier],
        "bar_delta": bar_delta,
        "admission_score": admission_score,
        "rationale": "；".join(reasons) if reasons else "按方向匹配度与背景综合估算",
    }


def evaluate_reputation(advisor: dict) -> dict:
    """Compute a source-aware reputation summary and surface any red flags."""
    rep = advisor.get("reputation") if isinstance(advisor.get("reputation"), dict) else {}
    if not rep:
        return {
            "has_intel": False,
            "score": 0.5,
            "rating_5": None,
            "confidence": "none",
            "red_flags": [],
            "green_flags": [],
            "badge": "待查风评",
            "summary": "",
            "sources": [],
        }

    rating = rep.get("rating_5")
    base = ((rating - 1.0) / 4.0) if isinstance(rating, (int, float)) else 0.6
    base = max(0.0, min(1.0, base))
    greens = list(rep.get("green_flags") or [])
    reds = list(rep.get("red_flags") or [])
    conf = rep.get("confidence") if rep.get("confidence") in CONFIDENCE_WEIGHT else "medium"
    w = CONFIDENCE_WEIGHT[conf]

    raw_score = max(0.0, min(1.0, base + 0.05 * min(3, len(greens)) - 0.16 * min(3, len(reds))))
    # Pull low-confidence scores closer to neutral 0.5 so unverified chatter doesn't dominate
    score = round(0.5 + (raw_score - 0.5) * w, 2)

    if reds:
        badge = f"注意风险 ({len(reds)} 项)"
    elif isinstance(rating, (int, float)) and rating >= 4.2:
        badge = f"口碑较好 ({rating:.1f}/5)"
    elif isinstance(rating, (int, float)):
        badge = f"评价中性 ({rating:.1f}/5)"
    else:
        badge = "已有公开参考"

    return {
        "has_intel": True,
        "score": score,
        "rating_5": rating,
        "confidence": conf,
        "red_flags": reds,
        "green_flags": greens,
        "badge": badge,
        "summary": rep.get("summary") or rep.get("mentoring_style") or "",
        "sources": list(rep.get("sources") or []),
    }


def build_web_research_tasks(advisors: list[dict]) -> list[dict]:
    """Generate concrete web-search queries for advisors missing past-student bar or reputation."""
    tasks = []
    for adv in advisors:
        need_bar = not bool(adv.get("past_students_avg"))
        need_rep = not bool(adv.get("reputation"))
        if not need_bar and not need_rep:
            continue
        who = " ".join(p for p in (adv.get("name"), adv.get("institution"), adv.get("lab")) if p)
        queries = []
        if need_bar:
            queries.append(f'{who} PhD students alumni homepage Google Scholar')
        if need_rep:
            queries.append(f'{adv["name"]} {adv.get("institution", "")} advisor review mentoring RateMyProfessors 导师评价')
        tasks.append({
            "advisor": adv["name"],
            "institution": adv.get("institution", ""),
            "needs": [k for k, flag in (("past_students_avg", need_bar), ("reputation", need_rep)) if flag],
            "queries": queries,
        })
    return tasks


def rank_advisors(records: list[dict], *, interests=None, applicant_profile: dict | None = None) -> list[dict]:
    profile = _normalize_profile(applicant_profile) if applicant_profile else {}
    combined_interests = list(dict.fromkeys([*(_split_list(interests)), *(profile.get("interests") or [])]))
    interest_terms = [t.lower() for t in combined_interests]

    ranked = []
    for rec in records:
        haystack = " ".join([
            rec.get("lab", ""),
            " ".join(rec.get("areas") or []),
            " ".join(rec.get("recent_papers") or []),
            rec.get("notes", ""),
        ]).lower()
        matched = [term for term in interest_terms if term in haystack]
        fit_score = round(len(matched) / len(interest_terms), 2) if interest_terms else 0.0

        pos = estimate_positioning(rec, profile, fit_score)
        rep = evaluate_reputation(rec)

        # Composite score (0–100): Research fit (45) + Positioning realism (35) + Reputation (20) - red-flag penalty
        red_penalty = min(20.0, len(rep["red_flags"]) * 10.0)
        composite = round(
            max(0.0, min(100.0, fit_score * 45.0 + pos["admission_score"] * 35.0 + rep["score"] * 20.0 - red_penalty)),
            1,
        )

        enriched = dict(rec)
        enriched["matched_interests"] = matched
        enriched["fit_score"] = fit_score
        enriched["positioning"] = pos
        enriched["reputation_eval"] = rep
        enriched["composite_score"] = composite
        ranked.append(enriched)

    ranked.sort(key=lambda r: (-r["composite_score"], -r["fit_score"], len(r.get("missing_fields") or []), r["name"].lower()))
    return ranked


def format_advisors_markdown(
    advisors: list[dict],
    *,
    title: str = "School & Advisor Positioning + Reputation Ranking",
    max_items: int = 40,
    research_tasks: list[dict] | None = None,
) -> str:
    lines = [f"## {title}", ""]
    tier_counts = {"reach": 0, "target": 0, "safe": 0, "needs_intel": 0}
    for a in advisors:
        tier_counts[a["positioning"]["tier"]] += 1

    lines.append(f"- **Advisors ranked (deduplicated):** {len(advisors)}")
    lines.append(
        f"- **选校定位预估分布:** 冲刺 `{tier_counts['reach']}` · 主申 `{tier_counts['target']}` · "
        f"保底 `{tier_counts['safe']}` · 待联网调研 `{tier_counts['needs_intel']}`"
    )
    flagged_rep = [a for a in advisors if a["reputation_eval"]["red_flags"]]
    if flagged_rep:
        lines.append(f"- **风评风险提示:** {len(flagged_rep)} 位导师有公开避坑提醒，建议联系在读学生二次核实。")
    lines.append("")
    lines.append("| Rank | Advisor | School / Lab | 综合分 | 选校预估 | 方向匹配 | 导师风评参考 | 缺失字段 |")
    lines.append("|---:|---|---|---:|---|---:|---|---|")
    for idx, adv in enumerate(advisors[:max_items], start=1):
        org = " · ".join(p for p in (adv.get("institution"), adv.get("lab")) if p) or "—"
        fit = f"{int(adv['fit_score'] * 100)}%" if adv.get("matched_interests") else "—"
        tier = adv["positioning"]["tier_label"]
        rep_badge = adv["reputation_eval"]["badge"]
        miss = ", ".join(adv.get("missing_fields") or []) or "OK"
        lines.append(
            f"| {idx} | **{adv['name']}** | {org} | {adv['composite_score']:.1f} | {tier} | {fit} | {rep_badge} | {miss} |"
        )

    # Detailed rationale & reputation notes
    detailed = [a for a in advisors[:max_items] if a["positioning"]["bar_delta"] is not None or a["reputation_eval"]["has_intel"]]
    if detailed:
        lines.append("")
        lines.append("### 定位依据与导师风评摘要")
        for adv in detailed:
            pos = adv["positioning"]
            rep = adv["reputation_eval"]
            parts = [f"定位 `{pos['tier_label']}`（{pos['rationale']}）"]
            if rep["has_intel"]:
                rep_str = f"风评 `{rep['badge']}`（置信度: {rep['confidence']}）"
                if rep["summary"]:
                    rep_str += f" — {rep['summary']}"
                if rep["red_flags"]:
                    rep_str += f"；风险点: {', '.join(rep['red_flags'])}"
                if rep["sources"]:
                    rep_str += f"（参考来源: {', '.join(rep['sources'][:3])}）"
                parts.append(rep_str)
            lines.append(f"- **{adv['name']}**: {' | '.join(parts)}")

    if research_tasks:
        lines.append("")
        lines.append("### 待联网补全情报（请执行网页搜索并写入 `advisors/research_intel.json`）")
        for task in research_tasks[:15]:
            need_str = ", ".join(task["needs"])
            q_str = " / ".join(f"`{q}`" for q in task["queries"])
            lines.append(f"- **{task['advisor']}** ({task['institution']}) 缺 `{need_str}` → 建议检索: {q_str}")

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
                    raw_sources.append(Path(base_dir) / f if base_dir else Path(f))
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
    """Behavior Tree entrypoint for advisor import, CV positioning, and reputation ranking."""
    _ = _finite_float(now, time.time())
    if bool(chat_busy):
        return {"holding": True, "deferred_busy": True, "recheck_in": 5.0}

    title = str(args.get("title") or "School & Advisor Positioning + Reputation Ranking")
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
    discovered_profile: dict = {}
    intel_entries: list[dict] = []

    for path in _resolve_paths(sources, raw_events):
        recs, prof, intel = _parse_file(path)
        records.extend(recs)
        if prof:
            discovered_profile.update({k: v for k, v in prof.items() if v not in (None, "", [])})
        intel_entries.extend(intel)

    if isinstance(args.get("applicant_profile"), dict):
        discovered_profile.update(_normalize_profile(args["applicant_profile"]))

    raw_intel = args.get("research_intel")
    if isinstance(raw_intel, list):
        intel_entries.extend(_normalize_intel_entry(x) for x in raw_intel if isinstance(x, dict))
    elif isinstance(raw_intel, dict):
        for k, v in raw_intel.items():
            if isinstance(v, dict):
                intel_entries.append(_normalize_intel_entry({**v, "name": v.get("name") or k}))

    for ev in raw_events:
        data = ev.get("data") if isinstance(ev, dict) else None
        if isinstance(data, dict) and isinstance(data.get("advisors"), list):
            for row in data["advisors"]:
                rec = _normalize_record(row, source=str(ev.get("kind") or "event"))
                if rec:
                    records.append(rec)

    if not records:
        return {"holding": True, "count": 0, "recheck_in": None}

    merged = _merge_advisors(records, intel_entries)
    ranked = rank_advisors(merged, interests=interests, applicant_profile=discovered_profile)
    research_tasks = build_web_research_tasks(ranked)
    report = format_advisors_markdown(ranked, title=title, max_items=max_items, research_tasks=research_tasks)
    consume_seqs = [r["seq"] for r in raw_events if isinstance(r, dict) and r.get("seq") is not None]

    if mode == "gate":
        return {
            "ready": True,
            "summary": report,
            "advisors": ranked,
            "web_research_tasks": research_tasks,
            "consume_seqs": consume_seqs,
            "recheck_in": None,
        }
    return {
        "escalate": report,
        "advisors": ranked,
        "web_research_tasks": research_tasks,
        "consume_seqs": consume_seqs,
        "recheck_in": None,
    }
