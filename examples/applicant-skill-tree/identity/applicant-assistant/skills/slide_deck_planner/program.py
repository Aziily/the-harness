"""Tailored interview / research-talk PPT blueprint & pacing linter skill.

Pure Python 3.11 stdlib, 100% read-only (zero module-level calls or disk writes).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import time

MINUTES_PER_SLIDE = {
    "phd_interview": 1.4,
    "lab_talk": 1.25,
    "defense": 1.3,
    "portfolio": 1.5,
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


def _load_json_sources(sources) -> dict:
    merged: dict = {}
    if not sources:
        return merged
    raw_items = [sources] if isinstance(sources, (str, Path)) else list(sources)
    for item in raw_items:
        p = Path(str(item)).expanduser()
        files = sorted(p.rglob("*.json")) if p.is_dir() else ([p] if p.is_file() else [])
        for f in files:
            try:
                obj = json.loads(f.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(obj, dict):
                merged.update(obj)
    return merged


def _normalize_advisor(target_advisor) -> dict:
    if isinstance(target_advisor, dict):
        return {
            "name": str(target_advisor.get("name") or "").strip(),
            "institution": str(target_advisor.get("institution") or "").strip(),
            "lab": str(target_advisor.get("lab") or "").strip(),
            "areas": list(target_advisor.get("areas") or []),
            "recent_papers": list(target_advisor.get("recent_papers") or []),
        }
    name = str(target_advisor or "").strip()
    return {"name": name, "institution": "", "lab": "", "areas": [], "recent_papers": []}


def _normalize_projects(raw_projects) -> list[dict]:
    if not isinstance(raw_projects, list):
        return []
    out = []
    for p in raw_projects:
        if isinstance(p, dict) and str(p.get("title") or "").strip():
            out.append({
                "title": str(p["title"]).strip(),
                "venue": str(p.get("venue") or "").strip(),
                "problem": str(p.get("problem") or "").strip(),
                "method": str(p.get("method") or "").strip(),
                "result": str(p.get("result") or "").strip(),
                "visual": str(p.get("visual") or "Architecture + main benchmark chart").strip(),
            })
    return out


def build_deck_blueprint(
    *,
    profile: dict,
    advisor: dict,
    duration_min: int = 15,
    deck_type: str = "phd_interview",
    language: str = "zh",
) -> dict:
    """Build a deterministic, time-budgeted slide-by-slide PPT storyboard."""
    zh = str(language or "zh").lower().startswith("zh")
    dtype = deck_type if deck_type in MINUTES_PER_SLIDE else "phd_interview"
    dur = max(5, min(60, int(duration_min)))
    pace = MINUTES_PER_SLIDE[dtype]

    applicant_name = str(profile.get("applicant_name") or ("申请人" if zh else "Applicant")).strip()
    theme = str(profile.get("research_theme") or ("核心研究方向概述" if zh else "Core Research Direction")).strip()
    projects = _normalize_projects(profile.get("projects"))
    future_plan = str(profile.get("future_plan") or "").strip()

    adv_name = advisor.get("name") or ("目标导师" if zh else "Target Advisor")
    adv_org = " · ".join(p for p in (advisor.get("institution"), advisor.get("lab")) if p)
    adv_areas = [str(a) for a in (advisor.get("areas") or []) if str(a).strip()]
    adv_papers = [str(p) for p in (advisor.get("recent_papers") or []) if str(p).strip()]

    target_core_slides = max(6, min(18, round(dur / pace)))
    max_projects = 1 if dur <= 10 else (2 if dur <= 20 else 3)
    chosen_projects = projects[:max_projects]

    slides: list[dict] = []

    def add_slide(section: str, title: str, minutes: float, bullets: list[str], visual: str, *, backup: bool = False):
        slides.append({
            "index": len(slides) + 1,
            "section": section,
            "title": title,
            "minutes": round(minutes, 1),
            "bullets": bullets,
            "visual": visual,
            "backup": backup,
        })

    # 1. Title
    add_slide(
        "opening",
        f"{applicant_name} — {theme}",
        0.5,
        [
            f"{'面向' if zh else 'Prepared for'}: {adv_name}" + (f" ({adv_org})" if adv_org else ""),
            f"{'场景与时长' if zh else 'Format'}: {dtype} · {dur} min",
        ],
        "Clean cover slide with 1-sentence research identity and affiliation badge",
    )

    # 2. Research Identity & Map
    add_slide(
        "overview",
        "研究主线与代表性成果" if zh else "Research Identity & Key Contributions",
        1.5,
        [
            f"{'核心问题' if zh else 'Core question'}: {theme}",
            *(
                [f"{p['title']}" + (f" ({p['venue']})" if p["venue"] else "") for p in projects[:3]]
                or (["待补充 1–3 项代表作及个人一作贡献"] if zh else ["Add 1–3 flagship projects and your first-author role"])
            ),
        ],
        "2-column timeline / research map connecting past work to one coherent theme",
    )

    # 3. Core project deep dives
    if chosen_projects:
        per_proj_budget = max(2.5, (dur - 5.5) / len(chosen_projects))
        for idx, proj in enumerate(chosen_projects, start=1):
            label = f"{'代表项目' if zh else 'Project'} {idx}: {proj['title']}"
            if per_proj_budget >= 4.0:
                add_slide(
                    f"project_{idx}_method",
                    f"{label} — {'问题与方法' if zh else 'Problem & Method'}",
                    per_proj_budget * 0.55,
                    [
                        f"{'痛点' if zh else 'Gap'}: {proj['problem'] or ('待补充核心痛点与瓶颈' if zh else 'State the core bottleneck')}",
                        f"{'核心思路' if zh else 'Key insight'}: {proj['method'] or ('待补充方法创新点' if zh else 'Highlight the key technical insight')}",
                    ],
                    proj["visual"],
                )
                add_slide(
                    f"project_{idx}_results",
                    f"{label} — {'实验结果与启示' if zh else 'Results & Takeaways'}",
                    per_proj_budget * 0.45,
                    [
                        f"{'关键指标' if zh else 'Main result'}: {proj['result'] or ('待补充定量指标对比与消融结果' if zh else 'Add quantitative gains & ablations')}",
                        "个人主导模块与开源/复现产出" if zh else "Your exact technical ownership & open-source artifacts",
                    ],
                    "Main comparison table / chart + 1 qualitative failure-to-success example",
                )
            else:
                add_slide(
                    f"project_{idx}",
                    label,
                    per_proj_budget,
                    [
                        f"{'问题' if zh else 'Gap'}: {proj['problem'] or ('待补充' if zh else 'TBD')}",
                        f"{'方法' if zh else 'Method'}: {proj['method'] or ('待补充' if zh else 'TBD')}",
                        f"{'结果' if zh else 'Result'}: {proj['result'] or ('待补充定量结果' if zh else 'Add quantitative result')}",
                    ],
                    proj["visual"],
                )
    else:
        add_slide(
            "project_1",
            "核心代表项目（待填入）" if zh else "Flagship Project Deep Dive (Placeholder)",
            max(3.0, dur - 6.0),
            [
                "背景与关键技术瓶颈" if zh else "Problem & bottleneck",
                "方法设计图与你的核心贡献" if zh else "Method overview & your direct contribution",
                "定量提升与消融结论" if zh else "Quantitative gains & key ablation takeaway",
            ],
            "System diagram on left + main benchmark plot on right",
        )

    # 4. Advisor & Lab Fit Bridge
    fit_bullets = []
    if adv_areas:
        fit_bullets.append(
            f"{'匹配方向' if zh else 'Shared areas'}: {', '.join(adv_areas[:4])}"
        )
    if adv_papers:
        fit_bullets.append(
            f"{'呼应课题组近期工作' if zh else 'Connection to lab work'}: {', '.join(adv_papers[:2])}"
        )
    if not fit_bullets:
        fit_bullets.append(
            "补充与目标导师近期 1–2 篇论文的直接衔接点" if zh else "Link your skills to 1–2 recent papers from the target lab"
        )
    add_slide(
        "advisor_fit",
        f"{'为何契合' if zh else 'Why Fit with'} {adv_name}" + (f" ({adv_org})" if adv_org else ""),
        2.0,
        fit_bullets,
        "2-column bridge diagram: Your strengths -> Lab's active research thrusts",
    )

    # 5. Future Research Plan & Closing
    add_slide(
        "future_plan",
        "未来 1–2 年研究设想与 Q&A" if zh else "Proposed 1–2 Year Research Plan & Q&A",
        1.5,
        [
            future_plan or ("明确入组后前 6 个月可落地的具体课题与验证基线" if zh else "Concrete 6-month milestone + measurable validation plan"),
            "留出 2–3 个高质量反问导师的问题" if zh else "Prepare 2–3 sharp questions for the advisor",
        ],
        "3-stage roadmap (Month 1–3 / Month 4–9 / Year 2) + contact QR/email",
    )

    # Backup slides (excluded from main speaking time)
    add_slide(
        "backup_ablations",
        "Backup 1: 完整消融实验与失败案例分析" if zh else "Backup 1: Full Ablations & Failure Cases",
        0.0,
        ["核心超参敏感性 / 延迟开销 / 边界失效分析" if zh else "Ablation table, latency/cost overhead, and failure modes"],
        "Compact ablation table + error taxonomy",
        backup=True,
    )
    add_slide(
        "backup_publications",
        "Backup 2: 论文列表、开源仓库与工程经历" if zh else "Backup 2: Full Publications & Open-Source Track Record",
        0.0,
        ["全部论文、GitHub 项目星标/PR 链接与推荐人信息" if zh else "Full publication list, GitHub repositories, and engineering impact"],
        "Clean scannable 2-column summary",
        backup=True,
    )

    core_slides = [s for s in slides if not s["backup"]]
    total_spoken_min = round(sum(s["minutes"] for s in core_slides), 1)

    warnings = []
    if not projects:
        warnings.append("no_projects_supplied")
    if any(not p["result"] for p in chosen_projects):
        warnings.append("missing_quantitative_results")
    if not advisor.get("name") or not (adv_areas or adv_papers):
        warnings.append("incomplete_advisor_fit_context")
    if total_spoken_min > dur:
        warnings.append("pacing_exceeds_duration")

    return {
        "deck_type": dtype,
        "language": "zh" if zh else "en",
        "duration_min": dur,
        "target_core_slides": target_core_slides,
        "core_slide_count": len(core_slides),
        "backup_slide_count": len(slides) - len(core_slides),
        "estimated_spoken_min": total_spoken_min,
        "advisor": advisor,
        "warnings": warnings,
        "slides": slides,
    }


def format_deck_markdown(blueprint: dict, *, title: str = "Tailored Presentation PPT Blueprint") -> str:
    adv = blueprint["advisor"]
    adv_label = adv.get("name") or "Target Advisor"
    lines = [f"## {title}", ""]
    lines.append(
        f"- **Format:** `{blueprint['deck_type']}` · **{blueprint['duration_min']} min** "
        f"(estimated speaking time: {blueprint['estimated_spoken_min']} min)"
    )
    lines.append(
        f"- **Slide budget:** {blueprint['core_slide_count']} core slides + {blueprint['backup_slide_count']} backup slides "
        f"(target for {adv_label})"
    )
    if blueprint["warnings"]:
        lines.append(f"- **Checklist warnings:** {', '.join(f'`{w}`' for w in blueprint['warnings'])}")
    lines.append("")
    for s in blueprint["slides"]:
        tag = " [BACKUP]" if s["backup"] else f" ({s['minutes']} min)"
        lines.append(f"### Slide {s['index']}{tag}: {s['title']}")
        for b in s["bullets"]:
            lines.append(f"- {b}")
        lines.append(f"- *Visual:* {s['visual']}")
        lines.append("")
    return "\n".join(lines).rstrip()


def main(event=None, waiting=None, now=None, chat_busy=False, **args):
    """Behavior Tree entrypoint for generating a tailored PPT storyboard."""
    _ = _finite_float(now, time.time())
    if bool(chat_busy):
        return {"holding": True, "deferred_busy": True, "recheck_in": 5.0}

    duration_min = _pos_int(args.get("duration_min"), 15, minimum=5)
    deck_type = str(args.get("deck_type") or "phd_interview")
    language = str(args.get("language") or "zh")
    title = str(args.get("title") or "Tailored Presentation PPT Blueprint")
    mode = "gate" if args.get("mode") == "gate" else "escalate"

    raw_events = list(waiting) if isinstance(waiting, list) else []
    if isinstance(event, dict) and event.get("kind"):
        ev_seq = event.get("seq")
        if ev_seq is not None:
            if not any(isinstance(r, dict) and r.get("seq") == ev_seq for r in raw_events):
                raw_events.append(event)
        elif event not in raw_events:
            raw_events.append(event)

    loaded = _load_json_sources(args.get("sources"))
    profile = dict(loaded.get("profile") or {}) if isinstance(loaded.get("profile"), dict) else {}
    if isinstance(args.get("profile"), dict):
        profile.update(args["profile"])

    advisor_raw = args.get("target_advisor") or loaded.get("target_advisor")
    for ev in raw_events:
        data = ev.get("data") if isinstance(ev, dict) else None
        if isinstance(data, dict):
            if not advisor_raw and data.get("advisor"):
                advisor_raw = data["advisor"]
            if data.get("duration_min") and "duration_min" not in args:
                duration_min = _pos_int(data["duration_min"], duration_min, minimum=5)

    advisor = _normalize_advisor(advisor_raw)
    blueprint = build_deck_blueprint(
        profile=profile,
        advisor=advisor,
        duration_min=duration_min,
        deck_type=deck_type,
        language=language,
    )
    markdown = format_deck_markdown(blueprint, title=title)
    consume_seqs = [r["seq"] for r in raw_events if isinstance(r, dict) and r.get("seq") is not None]

    if mode == "gate":
        return {
            "ready": True,
            "summary": markdown,
            "blueprint": blueprint,
            "consume_seqs": consume_seqs,
            "recheck_in": None,
        }
    return {
        "escalate": markdown,
        "blueprint": blueprint,
        "consume_seqs": consume_seqs,
        "recheck_in": None,
    }
