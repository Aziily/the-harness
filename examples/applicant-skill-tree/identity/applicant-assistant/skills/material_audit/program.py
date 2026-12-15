"""Application materials triage & completeness audit Behavior Tree skill.

Pure Python 3.11 stdlib, 100% read-only (zero module-level calls or disk writes).
"""

from __future__ import annotations

import math
from pathlib import Path, PurePosixPath
import re
import time

DEFAULT_REQUIRED = ("cv", "statement", "transcript")

CATEGORY_RULES = (
    ("cv", ("cv", "resume", "curriculum", "vitae", "简历")),
    ("statement", ("sop", "statement", "ps", "personal_statement", "research_statement", "motivation", "cover_letter", "文书", "陈述", "动机信")),
    ("transcript", ("transcript", "gpa", "grade", "grades", "成绩单")),
    ("recommendation", ("lor", "recommend", "reference", "referee", "推荐信")),
    ("scores", ("toefl", "ielts", "gre", "duolingo", "english_score", "语言成绩", "托福", "雅思")),
    ("slides", ("slide", "slides", "deck", "ppt", "presentation", "interview_talk", "talk", "汇报", "答辩")),
    ("paper", ("paper", "preprint", "arxiv", "manuscript", "publication", "writing_sample", "thesis", "论文", "代表作")),
    ("advisor_notes", ("advisor", "professor", "faculty", "mentor", "lab_list", "导师")),
)

SLIDE_SUFFIXES = (".pptx", ".ppt", ".key", ".odp")
EDITABLE_DOC_SUFFIXES = (".docx", ".doc", ".rtf", ".odt")
IGNORED_NAMES = (".ds_store", "thumbs.db", "desktop.ini")
DRAFT_TOKENS = ("draft", "wip", "tmp", "temp", "old", "backup", "copy", "final_final", "untitled", "草稿", "未命名", "旧版", "副本")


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


def _norm_path(raw: str) -> str:
    return str(raw or "").replace("\\", "/").strip()


def _is_ignored(path_str: str) -> bool:
    name = PurePosixPath(path_str).name.lower()
    if not name or name in IGNORED_NAMES:
        return True
    return name.startswith("~$") or name.startswith(".")


def classify_material(path_str: str) -> dict:
    """Classify a single file path into an application material category and check hygiene."""
    norm = _norm_path(path_str)
    pure = PurePosixPath(norm)
    name = pure.name
    stem = pure.stem.lower()
    suffix = pure.suffix.lower()
    lower_full = norm.lower()

    category = "other"
    if suffix in SLIDE_SUFFIXES:
        category = "slides"
    else:
        tokens = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", stem))
        for cat, keywords in CATEGORY_RULES:
            matched = False
            for kw in keywords:
                if "_" in kw:
                    if kw in stem or kw in lower_full:
                        matched = True
                        break
                elif len(kw) <= 3 and kw.isascii():
                    if kw in tokens:
                        matched = True
                        break
                else:
                    if kw in stem or kw in tokens:
                        matched = True
                        break
            if matched:
                category = cat
                break

    issues = []
    if any(tok in stem for tok in DRAFT_TOKENS) or re.search(r"(?:^|[_\-\s])v\d+(?:$|[_\-\s])", stem):
        issues.append("draft_or_versioned_name")
    if category in ("cv", "statement", "transcript") and suffix in EDITABLE_DOC_SUFFIXES:
        issues.append("needs_pdf_export")
    if " " in name:
        issues.append("spaces_in_filename")

    parts = [p for p in pure.parts if p not in ("", ".")]
    group = "general"
    if len(parts) >= 2:
        parent_name = parts[-2]
        if parent_name.lower() not in ("materials", "applications", "docs", "files", "out", "final"):
            group = parent_name

    return {
        "path": norm,
        "name": name,
        "stem": pure.stem,
        "suffix": suffix,
        "category": category,
        "group": group,
        "issues": issues,
    }


def _collect_source_paths(sources) -> list[str]:
    if not sources:
        return []
    raw_items = [sources] if isinstance(sources, (str, Path)) else list(sources)
    collected = []
    for item in raw_items:
        p = Path(str(item)).expanduser()
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file():
                    try:
                        rel = child.relative_to(p).as_posix()
                    except ValueError:
                        rel = child.as_posix()
                    if not _is_ignored(rel):
                        collected.append(rel)
        elif p.is_file():
            if not _is_ignored(p.name):
                collected.append(p.name)
        else:
            text = _norm_path(str(item))
            if text and not _is_ignored(text):
                collected.append(text)
    return collected


def audit_materials(paths: list[str], *, required_categories=DEFAULT_REQUIRED) -> dict:
    """Produce a deterministic audit summary across all provided material paths."""
    seen = set()
    items = []
    for raw in paths:
        norm = _norm_path(raw)
        if not norm or _is_ignored(norm) or norm in seen:
            continue
        seen.add(norm)
        items.append(classify_material(norm))

    pdf_stems = {
        (it["group"], it["category"], it["stem"].lower())
        for it in items
        if it["suffix"] == ".pdf"
    }
    for it in items:
        if "needs_pdf_export" in it["issues"]:
            if (it["group"], it["category"], it["stem"].lower()) in pdf_stems:
                it["issues"].remove("needs_pdf_export")

    by_category: dict[str, list[dict]] = {}
    by_group: dict[str, list[dict]] = {}
    for it in items:
        by_category.setdefault(it["category"], []).append(it)
        by_group.setdefault(it["group"], []).append(it)

    req = [str(c).strip().lower() for c in (required_categories or DEFAULT_REQUIRED) if str(c).strip()]
    missing_core = [c for c in req if c not in by_category]
    flagged = [it for it in items if it["issues"]]

    group_missing = {}
    for grp, grp_items in sorted(by_group.items()):
        if grp == "general":
            continue
        present = {it["category"] for it in grp_items}
        miss = [c for c in req if c not in present]
        if miss:
            group_missing[grp] = miss

    return {
        "total_files": len(items),
        "counts": {k: len(v) for k, v in sorted(by_category.items())},
        "missing_core": missing_core,
        "group_missing": group_missing,
        "flagged": flagged,
        "items": items,
    }


def format_audit_markdown(audit: dict, *, title: str = "Application Materials Audit") -> str:
    lines = [f"## {title}", ""]
    lines.append(f"- **Total files scanned:** {audit['total_files']}")
    if audit["counts"]:
        summary = ", ".join(f"`{k}`: {v}" for k, v in audit["counts"].items())
        lines.append(f"- **Breakdown:** {summary}")
    if audit["missing_core"]:
        lines.append(f"- **Missing core materials:** {', '.join(f'`{m}`' for m in audit['missing_core'])}")
    else:
        lines.append("- **Core materials:** All required categories present.")

    if audit["group_missing"]:
        lines.append("")
        lines.append("### Per-Program Gaps")
        for grp, miss in audit["group_missing"].items():
            lines.append(f"- **{grp}**: missing {', '.join(f'`{m}`' for m in miss)}")

    if audit["flagged"]:
        lines.append("")
        lines.append("### Action Items")
        issue_labels = {
            "draft_or_versioned_name": "draft/version tag in filename (finalize before submission)",
            "needs_pdf_export": "editable doc without matching PDF export",
            "spaces_in_filename": "spaces in filename (prefer underscores or hyphens)",
        }
        for it in audit["flagged"][:20]:
            notes = "; ".join(issue_labels.get(code, code) for code in it["issues"])
            lines.append(f"- `{it['path']}` (`{it['category']}`): {notes}")

    return "\n".join(lines)


def main(event=None, waiting=None, now=None, chat_busy=False, **args):
    """Behavior Tree entrypoint for application materials audit."""
    now_val = _finite_float(now, time.time())
    min_items = _pos_int(args.get("min_items"), 1, minimum=1)
    max_wait_s = max(0.0, _finite_float(args.get("max_wait_s"), 900.0))
    required = args.get("required_categories") or list(DEFAULT_REQUIRED)
    title = str(args.get("title") or "Application Materials Audit")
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

    folder_events = [r for r in raw_events if isinstance(r, dict) and r.get("kind") == "folder.changed"]

    if bool(chat_busy):
        return {"holding": True, "deferred_busy": True, "recheck_in": 5.0}

    paths = _collect_source_paths(sources)
    for ev in folder_events:
        data = ev.get("data")
        if isinstance(data, dict) and isinstance(data.get("files"), list):
            for f in data["files"]:
                if isinstance(f, str) and not _is_ignored(f):
                    paths.append(f)

    unique_paths = list(dict.fromkeys(_norm_path(p) for p in paths if p))
    if not unique_paths:
        return {"holding": True, "count": 0, "recheck_in": None}

    earliest_ts = min((_finite_float(r.get("time"), now_val) for r in folder_events), default=now_val)
    elapsed_s = max(0.0, now_val - earliest_ts)
    if len(unique_paths) < min_items and elapsed_s < max_wait_s:
        return {"holding": True, "count": len(unique_paths), "recheck_in": round(max(0.0, max_wait_s - elapsed_s), 3)}

    audit = audit_materials(unique_paths, required_categories=required)
    report = format_audit_markdown(audit, title=title)
    consume_seqs = [r["seq"] for r in folder_events if r.get("seq") is not None]

    if mode == "gate":
        return {
            "ready": True,
            "summary": report,
            "audit": audit,
            "consume_seqs": consume_seqs,
            "recheck_in": None,
        }
    return {
        "escalate": report,
        "audit": audit,
        "consume_seqs": consume_seqs,
        "recheck_in": None,
    }
