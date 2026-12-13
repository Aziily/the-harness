"""Single source of truth for deterministic Ghost Bot settings recommendations.

Consumed by:
- Agent host API: `GET /api/agent/optimize` (and `/api/ghost/optimize`)
- Desktop GUI: `packages/app/ui/static/js/optimize.js`
- Terminal TUI: `src/harness/tui/settings.py` (`/settings` and `/agent`)

All recommendation rules and localized labels derive directly from `harness.sdk`
settings metadata (`settings_schema` / `describe_setting`) and live identity state so
every frontend renders the exact same recommendations with zero rule duplication.
"""
from __future__ import annotations

import locale
import math
import os
from pathlib import Path
import re
from typing import Any

PLACE_KINDS: frozenset[str] = frozenset({"folder", "browser", "desktop"})

LIGHT_MODEL_RE = re.compile(
    r"(?:^|[\s/_.-])(flash|haiku|mini|nano|lite|small|instant|8b|7b|4b|3b)(?:$|[\s/_.-])",
    re.IGNORECASE,
)
HEAVY_MODEL_RE = re.compile(
    r"(?:^|[\s/_.-])(opus|pro|ultra|max|large|r1|o1|o3|sonnet|gpt-5|gpt-4\.1|gpt-4o)(?:$|[\s/_.-])",
    re.IGNORECASE,
)
_BRACKET_RE = re.compile(r"\[([^\]]+)\]")
_BRACKET_STRIP_RE = re.compile(r"\[[^\]]*\]")
_EFFORT_ZH = {
    "minimal": "最少",
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "很高",
    "max": "最高",
    "ultra": "极高",
}


def resolve_lang(lang: str | None = None, global_values: dict[str, Any] | None = None) -> str:
    """Resolve UI language ('zh' or 'en') matching Desktop GUI and Terminal TUI."""
    raw = str(lang or "").strip().lower()
    if raw.startswith("zh"):
        return "zh"
    if raw.startswith("en"):
        return "en"
    choice = str(((global_values or {}).get("general") or {}).get("language") or "system").strip().lower()
    if choice in ("zh", "en"):
        return choice
    env_lang = os.environ.get("LC_ALL") or os.environ.get("LANG") or ""
    if not env_lang:
        try:
            env_lang = locale.getlocale()[0] or ""
        except Exception:
            env_lang = ""
    return "zh" if env_lang.lower().startswith("zh") else "en"


def format_usd(value: float | int | None) -> str:
    try:
        n = float(value or 0.0)
    except (TypeError, ValueError):
        n = 0.0
    if not math.isfinite(n):
        n = 0.0
    if 0.0 < n < 0.01:
        return f"${n:.4f}"
    return f"${n:.2f}"


def _finite_number(value: Any, default: float = 0.0) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return n if math.isfinite(n) else default


def model_input_price(entry: dict[str, Any] | None) -> float:
    prices = (entry or {}).get("prices")
    if not isinstance(prices, dict):
        return 0.0
    raw = prices.get("input")
    if raw is None:
        raw = prices.get("prompt")
    if raw is None:
        raw = prices.get("in")
    n = _finite_number(raw, 0.0)
    return n if n > 0 else 0.0


def model_tier(entry: dict[str, Any] | None) -> int:
    row = entry or {}
    hay = f"{row.get('model') or ''} {row.get('model_name') or row.get('name') or ''}".strip()
    if not hay:
        return 2
    if LIGHT_MODEL_RE.search(hay):
        return 1
    if HEAVY_MODEL_RE.search(hay):
        return 3
    return 2


def is_identity_optimizable(identity: dict[str, Any] | None, *, onboarded: bool = True) -> bool:
    """Whether an identity is eligible for Optimize recommendations."""
    if not isinstance(identity, dict) or not identity.get("id") or identity.get("moved"):
        return False
    if identity.get("id") == "default" and onboarded is False:
        return False
    return True


def pick_lightweight_review_model(
    models_list: list[dict[str, Any]] | None,
    main_entry: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Choose a lighter/cheaper enabled model from the same provider for review & dreaming."""
    if not isinstance(main_entry, dict):
        return None
    main_provider = str(main_entry.get("provider") or "").strip()
    main_model = str(main_entry.get("model") or "").strip()
    if not main_provider or not main_model:
        return None
    main_id = str(main_entry.get("id") or "").strip()
    main_tier = model_tier(main_entry)
    main_price = model_input_price(main_entry)

    candidates: list[tuple[int, int, float, int, dict[str, Any]]] = []
    for idx, row in enumerate(models_list or ()):
        if not isinstance(row, dict):
            continue
        if row.get("enabled") is False:
            continue
        if str(row.get("provider") or "").strip() != main_provider:
            continue
        row_id = str(row.get("id") or "").strip()
        row_model = str(row.get("model") or "").strip()
        if not row_id or row_id == main_id:
            continue
        if not row_model or row_model == "default" or row_model == main_model:
            continue
        tier = model_tier(row)
        price = model_input_price(row)
        qualifies = (main_price > 0 and price > 0 and price <= main_price * 0.5) or (main_tier >= 3 and tier == 1)
        if not qualifies:
            continue
        candidates.append((tier, 0 if price > 0 else 1, price if price > 0 else 0.0, idx, row))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return candidates[0][4]


def resolve_main_model_entry(
    values: dict[str, Any] | None,
    models_list: list[dict[str, Any]] | None,
    global_llm: dict[str, Any] | None,
) -> dict[str, Any] | None:
    rows = [m for m in (models_list or ()) if isinstance(m, dict)]
    own_id = str((values or {}).get("agent.model") or "").strip()
    if own_id:
        for row in rows:
            if own_id in (row.get("id"), row.get("model"), f"{row.get('provider')}/{row.get('model')}"):
                return row
    glob = global_llm if isinstance(global_llm, dict) else {}
    if glob.get("id"):
        for row in rows:
            if row.get("id") == glob.get("id"):
                return row
    if glob.get("provider") and glob.get("model"):
        return glob
    return None


def model_variant_tags(model_id: str | None, lang: str = "en") -> str:
    raw = str(model_id or "")
    match = _BRACKET_RE.search(raw)
    if not match:
        return ""
    tags: list[str] = []
    for part in match.group(1).split(","):
        if "=" not in part:
            continue
        k, v = (seg.strip() for seg in part.split("=", 1))
        k_low = k.lower()
        if not v or v.lower() in ("false", "off", "default", "none"):
            continue
        if k_low == "fast" and v.lower() in ("true", "1", "on"):
            tags.append("快速" if lang == "zh" else "Fast")
        elif k_low == "context":
            tags.append(v)
        elif k_low == "thinking" and v.lower() in ("true", "1", "on"):
            tags.append("思考" if lang == "zh" else "Thinking")
        elif "effort" in k_low:
            tags.append(f"{_EFFORT_ZH.get(v.lower(), v)}思考" if lang == "zh" else f"{v} effort")
        else:
            tags.append(f"{k}={v}")
    return " · ".join(tags)


def format_model_label(entry: dict[str, Any] | None, lang: str = "en") -> str:
    if not isinstance(entry, dict):
        return ""
    provider = str(entry.get("provider") or "").strip()
    model = str(entry.get("model") or "").strip()
    source = str(entry.get("source") or "").strip()
    name = str(entry.get("model_name") or entry.get("name") or "").strip()
    if provider.startswith(("acp:", "terminal:", "cloud:")) and model in ("", "default") and name in (
        "",
        "its own default",
        "Default",
        "default",
        source,
    ):
        return source or (provider.split(":", 1)[1] if ":" in provider else provider)
    base = name if (name and name != model) else (_BRACKET_STRIP_RE.sub("", model).strip() or name or str(entry.get("id") or "").strip())
    variant = model_variant_tags(model, lang)
    if variant and variant not in base:
        return f"{base} · {variant}"
    return base


def _setting_title(schema: dict[str, Any] | None, key: str, lang: str, fallback: str) -> str:
    spec = (schema or {}).get(key)
    title = spec.get("title") if isinstance(spec, dict) else None
    if isinstance(title, dict):
        picked = title.get("zh") or title.get("en") if lang == "zh" else title.get("en") or title.get("zh")
        if picked:
            return str(picked)
    return fallback or key


def _choice_label(schema: dict[str, Any] | None, key: str, val: Any, lang: str, fallback: str) -> str:
    spec = (schema or {}).get(key)
    target = str("" if val is None else val)
    if isinstance(spec, dict):
        options = spec.get("options")
        if isinstance(options, list):
            for opt in options:
                if isinstance(opt, dict) and str(opt.get("value")) == target:
                    picked = opt.get("zh") or opt.get("en") if lang == "zh" else opt.get("en") or opt.get("zh")
                    if picked:
                        return str(picked)
        labels = spec.get("labels")
        if isinstance(labels, dict) and target in labels:
            label = labels[target]
            if isinstance(label, dict):
                picked = label.get("zh") or label.get("en") if lang == "zh" else label.get("en") or label.get("zh")
                if picked:
                    return str(picked)
    return fallback or target


def identity_settings_schema() -> dict[str, dict[str, Any]]:
    """Canonical identity-scoped settings schema from `harness.sdk`."""
    from harness.sdk import describe_setting, settings_schema

    return {
        f"{section}.{key}": describe_setting(section, key, spec)
        for section, keys in settings_schema.items()
        for key, spec in keys.items()
        if spec.scope == "identity"
    }


def build_recommendations(
    *,
    values: dict[str, Any] | None = None,
    schema: dict[str, Any] | None = None,
    models_list: list[dict[str, Any]] | None = None,
    global_llm: dict[str, Any] | None = None,
    budget_available: bool = True,
    places_count: int = 0,
    channels_count: int = 0,
    waiting_skills_count: int = 0,
    has_desktop_place: bool = False,
    lang: str = "en",
) -> list[dict[str, Any]]:
    """Build deterministic, evidence-backed Ghost Bot recommendations (SSOT)."""
    vals = values if isinstance(values, dict) else {}
    sch = schema if isinstance(schema, dict) else {}
    use_lang = "zh" if str(lang or "en").lower().startswith("zh") else "en"
    zh = use_lang == "zh"
    out: list[dict[str, Any]] = []

    learning_mode = str(vals.get("learning.mode") or "on")
    review_model = str(vals.get("learning.review_model") or "").strip()
    if learning_mode not in ("off", "frozen") and not review_model:
        main_entry = resolve_main_model_entry(vals, models_list, global_llm)
        light = pick_lightweight_review_model(models_list, main_entry)
        if light is not None:
            out.append({
                "key": "learning.review_model",
                "action_kind": "accept",
                "icon": "model",
                "title": _setting_title(sch, "learning.review_model", use_lang, "回看和 dreaming 用的模型" if zh else "Model for review and dreaming"),
                "current_value": "",
                "recommended_value": light["id"],
                "from_label": format_model_label(main_entry, use_lang) or ("跟随身份模型" if zh else "Identity's model"),
                "to_label": format_model_label(light, use_lang) or str(light["id"]),
            })

    proactive = str("on" if vals.get("agent.proactive") is None else vals.get("agent.proactive"))
    daily_budget = _finite_number(vals.get("agent.daily_budget"), 0.0)
    reserve = _finite_number(vals.get("agent.reserve"), 0.0)
    places = int(places_count or 0)
    channels = int(channels_count or 0)
    stale_hours = _finite_number(vals.get("agent.stale_hours"), 0.0)
    admission = str(vals.get("learning.admission") or "fixture")
    waiting_skills = int(waiting_skills_count or 0)

    if budget_available is not False and proactive != "off" and daily_budget == 0.0:
        out.append({
            "key": "agent.daily_budget",
            "action_kind": "accept",
            "icon": "shield",
            "title": _setting_title(sch, "agent.daily_budget", use_lang, "每日额度（美元）" if zh else "Daily limit (US$)"),
            "current_value": 0,
            "recommended_value": 2,
            "from_label": "不限" if zh else "Unlimited",
            "to_label": format_usd(2),
        })

    if budget_available is not False and proactive != "off" and daily_budget >= 0.4 and reserve == 0.0:
        rec_reserve = round(daily_budget * 0.25, 2)
        if rec_reserve > 0:
            out.append({
                "key": "agent.reserve",
                "action_kind": "accept",
                "icon": "sliders",
                "title": _setting_title(sch, "agent.reserve", use_lang, "用户预留额度（美元）" if zh else "Reserved for you (US$)"),
                "current_value": 0,
                "recommended_value": rec_reserve,
                "from_label": format_usd(0),
                "to_label": format_usd(rec_reserve),
            })

    if proactive == "on" and places == 0 and channels == 0:
        out.append({
            "key": "agent.proactive",
            "action_kind": "accept",
            "icon": "bolt",
            "title": _setting_title(sch, "agent.proactive", use_lang, "自主运行模式" if zh else "Autonomous mode"),
            "current_value": "on",
            "recommended_value": "learn_only",
            "from_label": _choice_label(sch, "agent.proactive", "on", use_lang, "打开" if zh else "On"),
            "to_label": _choice_label(sch, "agent.proactive", "learn_only", use_lang, "只为学习" if zh else "Only to learn"),
        })

    if proactive == "on" and (places + channels) > 0 and stale_hours == 0.0:
        out.append({
            "key": "agent.stale_hours",
            "action_kind": "accept",
            "icon": "clock",
            "title": _setting_title(sch, "agent.stale_hours", use_lang, "多少小时前的事件合成摘要" if zh else "Hours after which events are summarized"),
            "current_value": 0,
            "recommended_value": 6,
            "from_label": "0h",
            "to_label": "6h",
        })

    if learning_mode == "on" and admission == "fixture" and waiting_skills > 0 and not has_desktop_place:
        out.append({
            "key": "learning.admission",
            "action_kind": "accept",
            "icon": "plan",
            "title": _setting_title(sch, "learning.admission", use_lang, "自生成技能准入策略" if zh else "Self-authored skill admission"),
            "current_value": "fixture",
            "recommended_value": "own_test",
            "from_label": _choice_label(sch, "learning.admission", "fixture", use_lang, "由这里的夹具验证" if zh else "Verified by a fixture here"),
            "to_label": _choice_label(sch, "learning.admission", "own_test", use_lang, "非物理环境里自测通过" if zh else "By its own test where nothing is physical"),
        })

    return out


def _named_model(row: dict[str, Any]) -> dict[str, Any]:
    from harness.sdk import onboarding

    if not isinstance(row, dict):
        return {}
    out = dict(row)
    provider = str(out.get("provider") or "")
    if provider and not out.get("source"):
        try:
            out["source"] = onboarding.source_name(provider)
        except Exception:
            pass
    if not out.get("model_name"):
        try:
            out["model_name"] = onboarding.model_name(out)
        except Exception:
            pass
    return out


def _read_models_and_llm(data_dir: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from harness.sdk import model_list

    rows: list[dict[str, Any]] = []
    try:
        rows = [_named_model(row) for row in model_list.models(data_dir)]
    except (model_list.SelectionError, ValueError, OSError):
        rows = []
    global_llm: dict[str, Any] = {}
    try:
        resolved = model_list.resolve_entry(data_dir, None)
        if isinstance(resolved, dict):
            global_llm = _named_model(resolved)
    except (model_list.SelectionError, ValueError, OSError):
        global_llm = {}
    return rows, global_llm


def evaluate_retired(identity, *, lang: str | None = None, data_dir: Path | None = None) -> dict[str, Any]:
    from harness.sdk import Settings, data as harness_data

    resolved_dir = Path(data_dir) if data_dir is not None else harness_data()
    try:
        global_values = Settings(resolved_dir).get()
    except Exception:
        global_values = {}
    use_lang = resolve_lang(lang, global_values)
    return {
        "identity": identity.id,
        "name": identity.name,
        "eligible": False,
        "lang": use_lang,
        "values": {},
        "own": {},
        "recommendations": [],
    }


def evaluate_life(
    found,
    *,
    lang: str | None = None,
    data_dir: Path | None = None,
    onboarded: bool | None = None,
    models_list: list[dict[str, Any]] | None = None,
    global_llm: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a live identity and return the canonical `/api/agent/optimize` payload."""
    from harness.sdk import Settings, data as harness_data, onboarding
    from harness_agent.places import channels as channels_module

    identity = found.identity
    resolved_dir = Path(data_dir) if data_dir is not None else harness_data()
    try:
        global_values = Settings(resolved_dir).get()
    except Exception:
        global_values = {}
    use_lang = resolve_lang(lang, global_values)

    if onboarded is None:
        try:
            is_onboarded = not onboarding.needed(resolved_dir)
        except Exception:
            is_onboarded = True
    else:
        is_onboarded = bool(onboarded)

    who = {"id": identity.id, "name": identity.name, "moved": False}
    if not is_identity_optimizable(who, onboarded=is_onboarded):
        return {
            "identity": identity.id,
            "name": identity.name,
            "eligible": False,
            "lang": use_lang,
            "values": {},
            "own": {},
            "recommendations": [],
        }

    values = identity.effective()
    values["learning.mode"] = found.learning.mode()
    own = identity.own()
    schema = identity_settings_schema()

    if models_list is None or global_llm is None:
        loaded_models, loaded_llm = _read_models_and_llm(resolved_dir)
        use_models = loaded_models if models_list is None else models_list
        use_llm = loaded_llm if global_llm is None else global_llm
    else:
        use_models = models_list
        use_llm = global_llm

    budget_ok = identity.budget_available()
    raw_places = [place.describe() for place in found.places.values()]
    workspaces = [p for p in raw_places if isinstance(p, dict) and p.get("kind") in PLACE_KINDS]
    places_count = len(workspaces)
    has_desktop_place = any(p.get("kind") == "desktop" for p in workspaces)
    channels_count = len(channels_module.accounts(found))
    skills = found.learning.skills()
    waiting_skills_count = sum(1 for s in skills if isinstance(s, dict) and s.get("waiting"))

    recommendations = build_recommendations(
        values=values,
        schema=schema,
        models_list=use_models,
        global_llm=use_llm,
        budget_available=budget_ok,
        places_count=places_count,
        channels_count=channels_count,
        waiting_skills_count=waiting_skills_count,
        has_desktop_place=has_desktop_place,
        lang=use_lang,
    )

    return {
        "identity": identity.id,
        "name": identity.name,
        "eligible": True,
        "lang": use_lang,
        "budget_available": budget_ok,
        "values": values,
        "own": own,
        "recommendations": recommendations,
    }
