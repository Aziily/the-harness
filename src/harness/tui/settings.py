"""/config (/settings), /permissions and /agent in the terminal.

Consumes the canonical settings catalog from `harness.settings` (SSOT shared with the desktop
app): same Global vs Identity scope split, same page ordering, same bilingual (zh/en) labels,
real model picker for model-typed settings, full rules editor, in-view identity switching, and
parity with the desktop app's New Identity workflow (model, daily budget, unpriced call cap,
autonomous mode, and selectable clone options)."""

import asyncio
import locale
import math
import os
from types import SimpleNamespace
from urllib.parse import quote

from .. import access as access_mod, model_list
from ..core import format as formats
from ..settings import CATALOG_PAGES, page_of as _catalog_page_of, resolve_page as _catalog_resolve_page
from . import views

# Keep ORDER/PAGES/KEYS aliases for backward compatibility with callers and tests,
# derived directly from the backend SSOT catalog.
ORDER = tuple(page["id"] for page in CATALOG_PAGES)
PAGE_BY_ID = {page["id"]: page for page in CATALOG_PAGES}
LEGACY_PAGE_ALIASES = {
    "general": "general",
    "model": "model",
    "models": "model",
    "models & providers": "model",
    "models & agents": "model",
    "permissions and limits": "safety",
    "permissions": "safety",
    "safety": "safety",
    "safety & defaults": "safety",
    "computer": "safety",
    "rules": "rules",
    "instructions": "rules",
    "skills": "skills",
    "mcp": "mcp",
    "mcp & connectors": "mcp",
    "connectors": "mcp",
    "packages": "packages",
    "integrations": "mcp",
    "about": "about",
    "data & about": "about",
    "personalization": "profile",
    "profile": "profile",
    "profile & persona": "profile",
    "data": "profile",
    "access": "access",
    "tools & access": "access",
    "capabilities": "access",
    "tools": "access",
    "budget": "budget",
    "budget & autonomy": "budget",
    "usage": "usage",
    "channels": "channels",
    "channels & sources": "channels",
    "what it learned": "learned",
    "learned": "learned",
    "memory": "learned",
    "memory & learning": "learned",
    "learning & memory": "learned",
}
PROACTIVE_CHOICES = ("off", "learn", "do")
PROACTIVE_LABELS = {
    "off": {"en": "Off", "zh": "不主动"},
    "learn": {"en": "Learn only", "zh": "只学习"},
    "do": {"en": "Act", "zh": "学习也做事"},
}
# Browser-only chrome settings irrelevant to the terminal.
LEFT_OUT = ("general.theme", "general.open_browser")


def lang_of(values: dict | None = None) -> str:
    """Resolve UI language ('zh' or 'en') from general.language or system locale."""
    choice = str(((values or {}).get("general") or {}).get("language") or "system").strip().lower()
    if choice in ("zh", "en"):
        return choice
    if choice != "system":
        # A community language has no TUI translation: read English, as the desktop page does
        # for what its catalog lacks.
        return "en"
    env_lang = os.environ.get("LC_ALL") or os.environ.get("LANG") or ""
    if not env_lang:
        try:
            env_lang = locale.getlocale()[0] or ""
        except Exception:
            env_lang = ""
    return "zh" if env_lang.lower().startswith("zh") else "en"


def t(zh: str, en: str, lang: str = "en") -> str:
    return zh if lang == "zh" else en


def tr(words, lang: str = "en", fallback: str = "") -> str:
    if isinstance(words, dict):
        if lang == "zh":
            return str(words.get("zh") or words.get("en") or fallback)
        return str(words.get("en") or words.get("zh") or fallback)
    return str(words or fallback)


def en(words, fallback="") -> str:
    return tr(words, "en", fallback)


def resolve_page(name: str) -> str:
    raw = str(name or "").strip().lower()
    return _catalog_resolve_page(raw) or LEGACY_PAGE_ALIASES.get(raw, raw)


def sort_identities(rows: list, current_id: str | None = None) -> list:
    """Sort identities identically to the desktop app: current -> recently active -> name."""
    def key(row):
        is_cur = 1 if (row.get("id") == current_id or row.get("current")) else 0
        last = float(row.get("last_active") or 0.0)
        label = str(row.get("name") or row.get("id") or "").lower()
        return (-is_cur, -last, label)

    return sorted(list(rows or ()), key=key)


def identity_model_label(row: dict, lang: str = "en") -> str:
    """Human-readable model name for an identity row (never a raw SHA-256 entry ID)."""
    name = str(row.get("model_name") or "").strip()
    if name:
        return name
    raw = str(row.get("model") or "").strip()
    if raw and not model_list.is_entry_id(raw):
        return raw
    return t("全局默认", "default", lang)


def identity_summary(row: dict, lang: str = "en") -> str:
    """Unified identity summary matching the desktop switcher: places count · today's spend.
    Omits today's spend when dollar cost/budget tracking is unavailable (e.g. ACP agents)."""
    places = int(row.get("places_count") or 0)
    places_text = f"{places} 个环境" if lang == "zh" else f"{places} place{'' if places == 1 else 's'}"
    if row.get("budget_available") is False or row.get("today_cost_usd") is None:
        return places_text
    cost = float(row.get("today_cost_usd") or 0.0)
    cost_str = f"${cost:.4f}" if 0 < cost < 0.01 else f"${cost:.2f}"
    cost_text = f"{cost_str} 今天" if lang == "zh" else f"{cost_str} today"
    return f"{places_text} · {cost_text}"


def described() -> dict:
    """{section: {key: description}} from backend SSOT settings.described()."""
    from .. import settings

    return settings.described()


def page_of(name: str, description: dict | None = None) -> str:
    if isinstance(description, dict) and description.get("page"):
        return resolve_page(description["page"])
    section, _, key = str(name or "").partition(".")
    return _catalog_page_of(section, key)


def page_title(page_id: str, lang: str = "en") -> str:
    page = PAGE_BY_ID.get(page_id)
    if page:
        return tr(page["title"], lang, page_id)
    return page_id


def shown(description: dict, value, lang: str = "en") -> str:
    """A value in words: localized choice name, on/off, rule count, map summary, or clipped value."""
    kind = description.get("type") or description.get("kind")
    if kind == "rules":
        n = len(value or ())
        return t(f"{n} 条规则", f"{n} rule{'' if n == 1 else 's'}", lang)
    if kind == "map":
        if isinstance(value, dict):
            pairs = [f"{k}={v}" for k, v in value.items() if v not in (None, "", "default")]
            if pairs:
                return formats.clip(", ".join(pairs), 50)
        return t("默认", "Default", lang)
    if kind == "bool":
        return t("开", "on", lang) if value else t("关", "off", lang)
    if kind == "choice":
        if value is None and description.get("widget") == "effort":
            value = "" if description.get("scope") == "identity" else "default"
        return tr((description.get("labels") or {}).get(value), lang, str(value))
    if description.get("widget") == "model" and value in ("", None):
        return t("跟随全局默认", "Follow default", lang)
    if description.get("widget") == "currency" and (value in ("", None) or float(value or 0) == 0):
        return t("不限", "unlimited", lang)
    return formats.clip(str(value).replace("\n", " "), 50) if value not in ("", None) else t("（空）", "(empty)", lang)


def settings_rows(schema: dict, values: dict, own: dict | None = None, pages=None, *, lang: str | None = None) -> list:
    """Every shown setting in canonical SSOT catalog order (Global pages, then Identity pages),
    with advanced settings grouped at the end of each page."""
    use_lang = lang or lang_of(values)
    wanted = {resolve_page(p) for p in pages} if pages is not None else None
    out = []
    for section, keys in schema.items():
        for key, description in keys.items():
            name = f"{section}.{key}"
            page_id = page_of(name, description)
            surfaces = description.get("surfaces")
            if name in LEFT_OUT or description.get("shown") is False or (surfaces and "tui" not in surfaces):
                continue
            if wanted is not None and page_id not in wanted:
                continue
            is_identity = description.get("scope") == "identity" and own is not None
            value = own[name] if is_identity and name in own else (values.get(section) or {}).get(key, description.get("default"))
            out.append({
                "name": name,
                "section": section,
                "key": key,
                "page_id": page_id,
                "page": page_title(page_id, use_lang),
                "title": tr(description.get("title"), use_lang, key),
                "hint": tr(description.get("hint"), use_lang),
                "placeholder": tr(description.get("placeholder"), use_lang),
                "description": description,
                "value": value,
                "scope": "identity" if is_identity else "global",
                "widget": description.get("widget") or description.get("type") or description.get("kind"),
                "advanced": bool(description.get("advanced")),
            })
    rank = {page_id: index for index, page_id in enumerate(ORDER)}
    return sorted(out, key=lambda row: (rank.get(row["page_id"], len(ORDER)), row["page_id"], row["advanced"], row["name"]))


def _is_unresolved_default(entry: dict) -> bool:
    provider = str(entry.get("provider") or "")
    if not provider.startswith("acp:"):
        return False
    model = str(entry.get("model") or "")
    if model and model != "default":
        return False
    name = str(entry.get("model_name") or entry.get("name") or "").strip()
    source = str(entry.get("source") or "").strip()
    return not name or name in ("its own default", "Default", "default", source)


def _model_label(entry: dict, lang: str = "en") -> str:
    if _is_unresolved_default(entry):
        source = str(entry.get("source") or entry.get("provider") or "")
        return f"{t('默认模型', 'Default model', lang)} · {source}" if source else t("默认模型", "Default model", lang)
    name = str(entry.get("model_name") or entry.get("name") or entry.get("model") or entry.get("id") or "")
    source = str(entry.get("source") or entry.get("provider") or "")
    return f"{name} · {source}" if source and source.lower() not in name.lower() else name


def _visible_models(models_list: list, current_value: str = "") -> list:
    """Filter out redundant unresolved `default` entries when a provider has named models."""
    by_provider: dict[str, list] = {}
    for entry in models_list:
        by_provider.setdefault(str(entry.get("provider") or ""), []).append(entry)
    out = []
    for entries in by_provider.values():
        has_named = any(not _is_unresolved_default(m) for m in entries)
        for m in entries:
            if has_named and _is_unresolved_default(m) and str(m.get("id") or "") != current_value:
                continue
            out.append(m)
    return out


async def _pick_model(host, title: str, current_value: str, lang: str, *, allow_default: bool = True) -> str | None:
    """Interactive model picker using /api/app/models + /api/app/models/catalog (Browse more models),
    falling back to text input offline."""
    models_list = []
    if host is not None:
        try:
            got = await asyncio.to_thread(host.get, "/api/app/models")
            models_list = [m for m in ((got or {}).get("models") or ()) if m.get("enabled") is not False]
        except Exception:
            models_list = []
    if not models_list:
        return await views.ask(title, str(current_value or ""),
                               hint=t("Enter 保存 · Esc 取消", "Enter save · Esc cancel", lang))
    visible = _visible_models(models_list, current_value=str(current_value or ""))
    options: list[tuple[str, str, str]] = []
    labels: list[str] = []
    if allow_default:
        options.append(("id", "", ""))
        labels.append(t("跟随全局默认", "Follow global default", lang))
    seen_providers: list[tuple[str, str]] = []
    for entry in visible:
        options.append(("id", str(entry.get("id") or ""), ""))
        labels.append(_model_label(entry, lang))
        prov = str(entry.get("provider") or "")
        src = str(entry.get("source") or prov)
        if prov and all(p != prov for p, _ in seen_providers):
            seen_providers.append((prov, src))
    for prov, src in seen_providers:
        options.append(("more", prov, src))
        labels.append(t(f"+ 浏览更多模型（{src}）…", f"+ Browse more models ({src})…", lang))
    cur_index = next((i for i, (kind, val, _) in enumerate(options) if kind == "id" and val == current_value), 0)
    while True:
        picked = await views.choose(
            title, labels, current=cur_index,
            hint=t("↑↓ 选择 · 输入筛选 · Enter 确认 · Esc 取消", "↑↓ move · type to filter · Enter select · Esc cancel", lang),
        )
        if picked is None:
            return None
        kind, val, src = options[picked]
        if kind == "id":
            return val
        if kind == "more" and host is not None:
            try:
                catalog = await asyncio.to_thread(host.get, f"/api/app/models/catalog?provider={val}")
            except Exception as error:  # noqa: BLE001
                await views.failed(t(f"无法获取 {src} 模型列表", f"Failed to fetch models from {src}", lang), error)
                continue
            rows = (catalog or {}).get("models") or []
            if not rows:
                await views.failed(t(f"{src} 未返回可用模型", f"{src} returned no available models", lang), "")
                continue
            cat_labels = [str(m.get("name") or m.get("id") or "") + (f" · {m.get('id')}" if m.get("name") and m.get("name") != m.get("id") else "") for m in rows]
            cat_idx = await views.choose(
                t(f"{src} 的模型", f"Models of {src}", lang),
                cat_labels,
                current=0,
                hint=t("↑↓ 选择 · 输入筛选 · Enter 使用 · Esc 返回", "↑↓ move · type to filter · Enter use · Esc back", lang),
            )
            if cat_idx is None:
                continue
            chosen = rows[cat_idx]
            try:
                kept = await asyncio.to_thread(host.post, "/api/app/models", {
                    "action": "use",
                    "provider": val,
                    "model": chosen.get("id"),
                    **({"name": chosen.get("name")} if chosen.get("name") else {}),
                    **({"fast": True} if val.startswith("acp:") else {}),
                })
                entry = (kept or {}).get("entry") or {}
                if entry.get("id"):
                    return str(entry["id"])
            except Exception as error:  # noqa: BLE001
                await views.failed(t("保存模型失败", "Failed to save model", lang), error)
                continue


async def _resolve_model_entry(host, directory, *, is_identity: bool, own: dict | None) -> dict | None:
    """Resolve the active model entry (with `efforts` and `options`) for either global or identity scope."""
    target_id = str((own or {}).get("agent.model") or "").strip() if is_identity else ""
    if host is not None:
        try:
            got_models = await asyncio.to_thread(host.get, "/api/app/models")
            rows = [m for m in ((got_models or {}).get("models") or ()) if isinstance(m, dict)]
        except Exception:
            rows = []
        if target_id:
            hit = next((m for m in rows if target_id in (m.get("id"), m.get("model"), f"{m.get('provider')}/{m.get('model')}")), None)
            if hit is not None:
                return hit
        try:
            app_info = await asyncio.to_thread(host.get, "/api/app")
            llm = (app_info or {}).get("llm") or {}
        except Exception:
            llm = {}
        if llm.get("id"):
            hit = next((m for m in rows if m.get("id") == llm.get("id")), None)
            if hit is not None:
                return hit
        if llm.get("model"):
            return llm
        if rows:
            return next((m for m in rows if m.get("enabled") is not False), rows[0])
    try:
        return model_list.resolve_entry(directory, target_id or None)
    except Exception:
        return None


async def _pick_effort(host, directory, row: dict, *, own: dict | None, values: dict, lang: str) -> str | None:
    """Model-aware reasoning effort picker for both `model.reasoning_effort` and `agent.reasoning_effort`."""
    is_identity = row.get("scope") == "identity"
    description = row.get("description") or {}
    labels_map = description.get("labels") or {}
    entry = await _resolve_model_entry(host, directory, is_identity=is_identity, own=own)
    efforts = list((entry or {}).get("efforts") or ())
    if entry is not None and not efforts:
        await views.failed(
            row["title"],
            t("当前模型不支持调整思考强度", "The selected model does not support adjustable reasoning effort", lang),
        )
        return None
    if entry is not None:
        choices = (["", "default", *efforts] if is_identity else ["default", *efforts])
    else:
        choices = list(description.get("choices") or description.get("bounds") or (["", "default"] if is_identity else ["default"]))
    global_eff = str(((values or {}).get("model") or {}).get("reasoning_effort") or "default").strip() or "default"
    effort_labels = (entry or {}).get("effort_labels") or {}

    def label_for(choice: str) -> str:
        if choice == "" and is_identity:
            eff_g = global_eff if (not efforts or global_eff in efforts) else "default"
            g_label = tr(labels_map.get(eff_g), lang, effort_labels.get(eff_g, eff_g))
            if not str((own or {}).get("agent.model") or "").strip():
                return t(f"跟随全局默认（{g_label}）", f"Follow global default ({g_label})", lang)
            return tr(labels_map.get(""), lang, t("跟随全局默认", "Follow global default", lang))
        if choice in labels_map:
            return tr(labels_map.get(choice), lang, choice)
        return str(effort_labels.get(choice) or choice)

    cur = "" if (row.get("value") is None and is_identity) else str(row.get("value") or ("default" if not is_identity else ""))
    cur_idx = choices.index(cur) if cur in choices else 0
    picked_idx = await views.choose(
        row["title"],
        [label_for(ch) for ch in choices],
        text=row.get("hint") or "",
        current=cur_idx,
        hint=t("↑↓ 选择 · Enter 确认 · Esc 取消", "↑↓ move · Enter choose · Esc cancel", lang),
    )
    return None if picked_idx is None else choices[picked_idx]


async def _edit_model_options(host, directory, row: dict, *, own: dict | None, lang: str) -> dict | None:
    """Interactive editor for `model.model_options` and `agent.model_options` scoped to the active model."""
    is_identity = row.get("scope") == "identity"
    entry = await _resolve_model_entry(host, directory, is_identity=is_identity, own=own)
    declared = [o for o in ((entry or {}).get("options") or ()) if isinstance(o, dict) and o.get("id")]
    if not declared:
        await views.failed(
            row["title"],
            t("当前模型没有可配置的扩展选项", "The selected model has no configurable model options", lang),
        )
        return None
    working = dict(row.get("value") or {}) if isinstance(row.get("value"), dict) else {}
    initial = dict(working)
    at = 0
    while True:
        lines = []
        for opt in declared:
            oid = str(opt["id"])
            oname = str(opt.get("name") or oid)
            cur = working.get(oid)
            choices = [c for c in (opt.get("options") or ()) if isinstance(c, dict) and c.get("value")]
            if cur:
                hit = next((c for c in choices if c.get("value") == cur), None)
                shown_val = str((hit or {}).get("name") or cur)
            else:
                def_val = opt.get("default")
                hit = next((c for c in choices if c.get("value") == def_val), None) if def_val else None
                shown_val = (
                    t(f"默认（{hit.get('name') or def_val}）", f"Default ({hit.get('name') or def_val})", lang)
                    if hit else t("默认", "Default", lang)
                )
            lines.append(f"{formats.clip(oname, 36):<38} {shown_val}")
        lines.append(t("✓ 完成并保存", "✓ Done & save", lang))
        idx = await views.choose(
            row["title"],
            lines,
            current=min(at, len(lines) - 1),
            hint=t("↑↓ 移动 · Enter 修改 · Esc 完成", "↑↓ move · Enter edit · Esc done", lang),
        )
        if idx is None or idx == len(declared):
            return working if working != initial else None
        at = idx
        opt = declared[idx]
        oid = str(opt["id"])
        choices = [c for c in (opt.get("options") or ()) if isinstance(c, dict) and c.get("value")]
        val_keys = [""] + [str(c["value"]) for c in choices]
        val_labels = [t("默认（跟随继承）", "Default (inherit)", lang)] + [str(c.get("name") or c["value"]) for c in choices]
        cur_val = str(working.get(oid) or "")
        cur_v_idx = val_keys.index(cur_val) if cur_val in val_keys else 0
        picked = await views.choose(
            str(opt.get("name") or oid),
            val_labels,
            current=cur_v_idx,
            hint=t("↑↓ 选择 · Enter 确认 · Esc 返回", "↑↓ move · Enter select · Esc back", lang),
        )
        if picked is None:
            continue
        chosen_val = val_keys[picked]
        if not chosen_val:
            working.pop(oid, None)
        else:
            working[oid] = chosen_val


def _rules_spec(section: str, key: str, description: dict):
    """Return a Setting-compatible spec for views._rules, or None when an unknown rules key
    declares no schema fields."""
    from ..settings import SCHEMA

    spec = (SCHEMA.get(section) or {}).get(key)
    if spec is not None:
        return spec
    if not description.get("fields"):
        return None
    return SimpleNamespace(
        bounds=description.get("bounds") or (0, 200),
        fields=description.get("fields") or {},
        example=description.get("example"),
        fields_when=description.get("fields_when") or {},
        kind="rules",
    )


def _fetch_optimize(host, identity_id: str, lang: str) -> dict | None:
    if host is None or not identity_id:
        return None
    return host.get(f"/api/agent/optimize?identity={quote(str(identity_id), safe='')}&lang={quote(str(lang or 'en'), safe='')}")


def _fetch_personality_inspect(host, identity_id: str, lang: str) -> dict | None:
    if host is None or not identity_id:
        return None
    got = host.post("/api/agent/presets", {"action": "inspect", "identity": str(identity_id), "lang": str(lang or "en")})
    if isinstance(got, dict) and got.get("status") in ("empty", "standard", "mixed", "custom"):
        return got
    return None


def _preset_label(item: dict | str | None, lang: str) -> str:
    if isinstance(item, dict):
        return str(item.get(lang) or item.get("en") or item.get("zh") or "")
    return str(item or "")


async def personality_view(host, identity_id: str, *, lang: str = "en") -> list[str]:
    """Interactive Ghost Bot Personality view backed by `/api/agent/presets` SSOT.
    Detects wizard-generated standard lines for direct editing; when SOUL.md is custom,
    offers a double-checked Normalize flow (gate -> options -> Before/After confirm)."""
    if host is None or not identity_id:
        return []
    try:
        catalog = await asyncio.to_thread(host.get, "/api/agent/presets") or {}
        inspected = await asyncio.to_thread(
            host.post,
            "/api/agent/presets",
            {"action": "inspect", "identity": str(identity_id), "lang": lang},
        )
    except Exception as error:  # noqa: BLE001
        await views.failed(t("无法加载人设信息", "Could not inspect SOUL.md", lang), error)
        return []
    if not isinstance(inspected, dict) or inspected.get("status") not in ("empty", "standard", "mixed", "custom"):
        await views.failed(
            t("无法加载人设信息", "Could not inspect SOUL.md", lang),
            t("后端未返回人设解析状态。", "Host did not return SOUL.md inspection data.", lang),
        )
        return []

    status = str(inspected["status"])
    display_name = str(inspected.get("name") or identity_id)
    soul_lang = str(inspected.get("lang") or lang) if status in ("standard", "mixed") else lang
    synth_name = (
        str(inspected.get("detected_name") or "")
        if status in ("standard", "mixed")
        else ("" if display_name == "default" else display_name)
    )
    proactive_modes = list(catalog.get("proactive_modes") or ())
    base_styles = list(catalog.get("base_styles") or ())
    characteristics_cat = list(catalog.get("characteristics") or ())
    trait_tags = list(catalog.get("trait_tags") or ())
    max_traits = int(catalog.get("max_trait_tags") or 5)

    raw_spec = inspected.get("spec") if isinstance(inspected.get("spec"), dict) else {}
    spec: dict = {
        "proactive_mode": str(raw_spec.get("proactive_mode") or "active"),
        "base_style": str(raw_spec.get("base_style") or "default"),
        "characteristics": {
            "warmth": "default",
            "length": "default",
            "pushback": "default",
            "emoji": "default",
            **(raw_spec.get("characteristics") if isinstance(raw_spec.get("characteristics"), dict) else {}),
        },
        "traits": list(raw_spec.get("traits") or ()),
    }

    normalizing = False
    if status == "custom":
        current_body = str(inspected.get("body_text") or inspected.get("raw_text") or "").strip()
        preview = formats.clip(current_body.replace("\n", " / "), 240)
        picked = await views.choose(
            t(f"性格与主动性 · {display_name}", f"Personality · {display_name}", lang),
            [
                t("标准化为标准选项…", "Normalize to standard options…", lang),
                t("取消", "Cancel", lang),
            ],
            current=1,
            about=[
                t(
                    f"未检测到标准选项。\n当前 SOUL.md：{preview}",
                    f"Standard options not detected.\nCurrent SOUL.md: {preview}",
                    lang,
                ),
                t("保持当前自定义 SOUL.md 不变", "Keep current custom SOUL.md unchanged", lang),
            ],
            hint=t("↑↓ 移动 · Enter 选择 · Esc 返回", "↑↓ move · Enter select · Esc cancel", lang),
        )
        if picked != 0:
            return []
        normalizing = True

    def label_for(items: list[dict], item_id: str) -> str:
        hit = next((it for it in items if it.get("id") == item_id), None)
        return _preset_label((hit or {}).get("label"), lang) or item_id

    at = 0
    while True:
        rows: list[str] = []
        actions: list[tuple[str, str]] = []
        about_rows: list[str] = []

        rows.append(f"{t('自主运行', 'Autonomous mode', lang):<22} {label_for(proactive_modes, spec['proactive_mode'])}")
        actions.append(("proactive", ""))
        about_rows.append(t("控制自主唤醒与主动推进风格", "Autonomous wake and initiative style", lang))

        rows.append(f"{t('基础风格', 'Base style', lang):<22} {label_for(base_styles, spec['base_style'])}")
        actions.append(("style", ""))
        about_rows.append(t("整体表达语气与沟通风格", "Base voice and communication tone", lang))

        for ch in characteristics_cat:
            cid = str(ch.get("id") or "")
            cur_val = str(spec["characteristics"].get(cid) or ch.get("default") or "default")
            opts = list(ch.get("options") or ())
            val_lbl = label_for(opts, cur_val)
            rows.append(f"{_preset_label(ch.get('label'), lang):<22} {val_lbl}")
            actions.append(("char", cid))
            about_rows.append(t("三档风格微调", "3-way characteristic toggle", lang))

        trait_labels = ", ".join(label_for(trait_tags, tid) for tid in spec["traits"]) or t("无", "None", lang)
        rows.append(f"{t('性格标签', 'Traits', lang):<22} {trait_labels} ({len(spec['traits'])}/{max_traits})")
        actions.append(("traits", ""))
        about_rows.append(t("切换可选性格标签", "Toggle optional trait tags", lang))

        if normalizing:
            rows.append(t("▸ 预览并替换 SOUL.md…", "▸ Review & replace SOUL.md…", lang))
            actions.append(("confirm_normalize", ""))
            about_rows.append(t("核对替换前后内容并确认", "Review current vs normalized SOUL.md before replacing", lang))
        else:
            save_lbl = (
                t(
                    f"▸ 保存（保留 {len(inspected.get('custom_lines') or ())} 行自定义内容）",
                    f"▸ Save (keep {len(inspected.get('custom_lines') or ())} custom line(s))",
                    lang,
                )
                if status == "mixed"
                else t("▸ 保存", "▸ Save", lang)
            )
            rows.append(save_lbl)
            actions.append(("save", ""))
            about_rows.append(t("写入 SOUL.md 并同步自主运行模式", "Write SOUL.md and sync autonomous mode", lang))
            if status == "mixed":
                rows.append(t("▸ 标准化（替换自定义内容）…", "▸ Normalize (replace custom lines)…", lang))
                actions.append(("enter_normalize", ""))
                about_rows.append(t("清除自定义行并替换为纯标准选项（需二次确认）", "Replace custom lines with pure standard options (requires confirmation)", lang))

        title = (
            t(f"标准化 SOUL.md · {display_name}", f"Normalize SOUL.md · {display_name}", lang)
            if normalizing
            else t(f"性格与主动性 · {display_name}", f"Personality · {display_name}", lang)
        )
        picked = await views.choose(
            title,
            rows,
            current=min(at, len(rows) - 1),
            about=about_rows,
            hint=t("↑↓ 移动 · Enter 修改 · Esc 返回", "↑↓ move · Enter edit · Esc cancel", lang),
        )
        if picked is None:
            return []
        at = picked
        kind, arg = actions[picked]

        if kind == "proactive" and proactive_modes:
            cur_i = next((i for i, m in enumerate(proactive_modes) if m.get("id") == spec["proactive_mode"]), 0)
            chosen = await views.choose(
                t("自主运行", "Autonomous mode", lang),
                [f"{_preset_label(m.get('label'), lang)}\t{_preset_label(m.get('hint'), lang)}" for m in proactive_modes],
                current=cur_i,
            )
            if chosen is not None:
                spec["proactive_mode"] = str(proactive_modes[chosen]["id"])
        elif kind == "style" and base_styles:
            cur_i = next((i for i, s in enumerate(base_styles) if s.get("id") == spec["base_style"]), 0)
            chosen = await views.choose(
                t("基础风格", "Base style", lang),
                [_preset_label(s.get("label"), lang) for s in base_styles],
                current=cur_i,
            )
            if chosen is not None:
                spec["base_style"] = str(base_styles[chosen]["id"])
        elif kind == "char":
            ch = next((c for c in characteristics_cat if c.get("id") == arg), None)
            opts = list((ch or {}).get("options") or ())
            if opts:
                cur_val = str(spec["characteristics"].get(arg) or (ch or {}).get("default") or "default")
                cur_i = next((i for i, o in enumerate(opts) if o.get("id") == cur_val), 0)
                chosen = await views.choose(
                    _preset_label((ch or {}).get("label"), lang),
                    [_preset_label(o.get("label"), lang) for o in opts],
                    current=cur_i,
                )
                if chosen is not None:
                    spec["characteristics"][arg] = str(opts[chosen]["id"])
        elif kind == "traits" and trait_tags:
            while True:
                t_rows = [
                    f"{'✓' if tg.get('id') in spec['traits'] else ' '} {_preset_label(tg.get('label'), lang)}"
                    for tg in trait_tags
                ]
                t_rows.append(t("完成", "Done", lang))
                chosen = await views.choose(
                    t(f"性格标签 ({len(spec['traits'])}/{max_traits})", f"Traits ({len(spec['traits'])}/{max_traits})", lang),
                    t_rows,
                    current=0,
                )
                if chosen is None or chosen == len(trait_tags):
                    break
                tid = str(trait_tags[chosen]["id"])
                if tid in spec["traits"]:
                    spec["traits"].remove(tid)
                elif len(spec["traits"]) < max_traits:
                    spec["traits"].append(tid)
        elif kind == "enter_normalize":
            normalizing = True
            at = 0
        elif kind == "save":
            try:
                await asyncio.to_thread(
                    host.post,
                    "/api/agent/presets",
                    {
                        "action": "apply",
                        "identity": str(identity_id),
                        "spec": spec,
                        "lang": soul_lang,
                        "normalize": False,
                        "keep_custom": True,
                    },
                )
            except Exception as error:  # noqa: BLE001
                await views.failed(t("保存失败", "Failed to save", lang), error)
                continue
            return [f"SOUL.md ({identity_id})"]
        elif kind == "confirm_normalize":
            try:
                synth = await asyncio.to_thread(
                    host.post,
                    "/api/agent/presets",
                    {
                        "action": "synthesize",
                        "name": synth_name,
                        "lang": soul_lang,
                        "spec": spec,
                    },
                )
            except Exception as error:  # noqa: BLE001
                await views.failed(t("生成预览失败", "Could not synthesize preview", lang), error)
                continue
            new_soul = str((synth or {}).get("soul") or "")
            old_body = str(inspected.get("body_text") or inspected.get("raw_text") or "").strip()
            detail = (
                t("替换 SOUL.md 将覆盖下方自定义内容，且无法撤销。\n\n", "Replacing SOUL.md overwrites the custom lines below and cannot be undone.\n\n", lang)
                + t("当前 SOUL.md:\n", "Current SOUL.md:\n", lang)
                + f"{old_body}\n\n"
                + t("标准化后的 SOUL.md:\n", "Normalized SOUL.md:\n", lang)
                + new_soul
            )
            ok = await views.confirm(
                t(f"确认标准化 {display_name}？", f"Replace SOUL.md for {display_name}?", lang),
                detail,
                yes=t("替换 SOUL.md", "Replace SOUL.md", lang),
            )
            if not ok:
                continue
            try:
                await asyncio.to_thread(
                    host.post,
                    "/api/agent/presets",
                    {
                        "action": "apply",
                        "identity": str(identity_id),
                        "spec": spec,
                        "soul": new_soul,
                        "lang": soul_lang,
                        "normalize": True,
                        "keep_custom": False,
                        "confirm_overwrite": True,
                    },
                )
            except Exception as error:  # noqa: BLE001
                await views.failed(t("替换失败", "Failed to replace SOUL.md", lang), error)
                continue
            return [f"SOUL.md ({identity_id}, normalized)"]


def _optimize_values_equal(a, b) -> bool:
    if a == b:
        return True
    if a is None or b is None:
        return False
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        try:
            fa, fb = float(a), float(b)
            if math.isfinite(fa) and math.isfinite(fb):
                return abs(fa - fb) < 1e-9
        except (TypeError, ValueError):
            pass
    return str(a) == str(b)


def _shorten_home_path(full_path: str, home_dir: str = "") -> str:
    raw = str(full_path or "").strip()
    home = str(home_dir or "").strip().rstrip("/\\")
    if not raw or not home:
        return raw
    if raw == home:
        return "~"
    if raw.startswith(f"{home}/") or raw.startswith(f"{home}\\"):
        return f"~{raw[len(home):]}"
    return raw


def format_optimize_row(item: dict, lang: str = "en") -> str:
    accepted = item.get("state") == "accepted"
    kind = item.get("action_kind") or "accept"
    mark = "✓" if accepted else " "
    title = formats.clip(str(item.get("title") or item.get("key") or ""), 32)
    from_label = str(item.get("from_label") or "")
    to_label = str(item.get("to_label") or "")
    diff = f"{from_label} → {to_label}" if to_label else from_label
    tag = ""
    if not accepted:
        if kind == "move":
            tag = t(" [移动]", " [Move]", lang)
        elif kind == "pick_project":
            tag = t(" [连接]", " [Connect]", lang)
    return f"{mark} {title:<34} {diff}{tag}".rstrip()


def _reconcile_optimize_session(session_items: list[dict], fresh_recs: list[dict], dismissed: dict) -> list[dict]:
    fresh_by_key = {
        rec["key"]: rec
        for rec in (fresh_recs or ())
        if isinstance(rec, dict) and rec.get("key")
        and not (rec["key"] in dismissed and _optimize_values_equal(dismissed[rec["key"]], rec.get("recommended_value")))
    }
    out: list[dict] = []
    for item in session_items:
        key = item.get("key")
        if not key:
            continue
        if item.get("state") == "accepted":
            out.append(item)
            continue
        fresh = fresh_by_key.get(key)
        if fresh is not None:
            out.append({
                **item,
                "action_kind": fresh.get("action_kind") or item.get("action_kind") or "accept",
                "title": fresh.get("title") or item.get("title") or key,
                "recommended_value": fresh.get("recommended_value"),
                "from_label": fresh.get("from_label", ""),
                "to_label": fresh.get("to_label", ""),
            })
    return out


async def optimize_view(host, identity_id: str, *, lang: str = "en") -> list[str]:
    """Interactive Ghost Bot Optimize view consuming the shared Python SSOT
    (`GET /api/agent/optimize`) with Accept / Move / Connect / Undo / Dismiss / Restore parity."""
    if host is None or not identity_id:
        return []
    try:
        payload = await asyncio.to_thread(_fetch_optimize, host, identity_id, lang)
    except Exception as error:  # noqa: BLE001
        await views.failed(t("无法加载优化建议", "Could not load recommendations", lang), error)
        return []
    if not isinstance(payload, dict) or not payload.get("eligible"):
        await views.failed(
            t("无法优化", "Cannot optimize", lang),
            t("该 Ghost Bot 暂不可优化", "This Ghost Bot is not eligible for optimization", lang),
        )
        return []

    name = str(payload.get("name") or identity_id)
    home_dir = str(payload.get("home_dir") or os.path.expanduser("~"))
    own_map = dict(payload.get("own") or {})
    dismissed: dict = {}
    session_items = [
        {**rec, "action_kind": rec.get("action_kind") or "accept", "state": "pending"}
        for rec in (payload.get("recommendations") or ())
        if isinstance(rec, dict) and rec.get("key")
    ]
    applied_notes: list[str] = []
    at = 0

    async def refresh_after_change() -> None:
        nonlocal name, home_dir, own_map, session_items
        try:
            fresh = await asyncio.to_thread(_fetch_optimize, host, identity_id, lang)
        except Exception:  # noqa: BLE001
            return
        if not isinstance(fresh, dict):
            return
        name = str(fresh.get("name") or name)
        home_dir = str(fresh.get("home_dir") or home_dir)
        own_map = dict(fresh.get("own") or {})
        session_items = _reconcile_optimize_session(session_items, fresh.get("recommendations") or [], dismissed)

    while True:
        pending_count = sum(1 for it in session_items if it.get("state") == "pending")
        dismissed_count = len(dismissed)
        top_parts = [t(f"{pending_count} 项建议", f"{pending_count} pending", lang)]
        if dismissed_count:
            top_parts.append(t(f"{dismissed_count} 项已忽略", f"{dismissed_count} dismissed", lang))
        rows = [format_optimize_row(item, lang) for item in session_items]
        picked = await views.browse(
            t(f"智能优化 · {name}", f"Optimize · {name}", lang),
            rows,
            keys=["a", "u", "d", "r"],
            current=min(at, max(len(rows) - 1, 0)),
            top=" · ".join(top_parts),
            hint=t(
                "↑↓ 移动 · Enter/a 应用 · u 撤销 · d 忽略 · r 恢复 · Esc 返回",
                "↑↓ move · Enter/a apply · u undo · d dismiss · r restore · Esc back",
                lang,
            ),
            empty=t("暂无优化建议", "No recommendations", lang),
        )
        if picked is None:
            return applied_notes
        key, index = picked
        if index is not None:
            at = index

        if key == "r":
            if not dismissed:
                continue
            dismissed.clear()
            try:
                fresh = await asyncio.to_thread(_fetch_optimize, host, identity_id, lang)
            except Exception as error:  # noqa: BLE001
                await views.failed(t("无法刷新建议", "Could not refresh recommendations", lang), error)
                continue
            if isinstance(fresh, dict):
                name = str(fresh.get("name") or name)
                home_dir = str(fresh.get("home_dir") or home_dir)
                own_map = dict(fresh.get("own") or {})
                accepted_by_key = {it["key"]: it for it in session_items if it.get("state") == "accepted"}
                rebuilt: list[dict] = []
                seen_keys: set[str] = set()
                for rec in (fresh.get("recommendations") or ()):
                    if not isinstance(rec, dict) or not rec.get("key"):
                        continue
                    rk = rec["key"]
                    seen_keys.add(rk)
                    if rk in accepted_by_key:
                        rebuilt.append(accepted_by_key[rk])
                    else:
                        rebuilt.append({**rec, "action_kind": rec.get("action_kind") or "accept", "state": "pending"})
                for rk, it in accepted_by_key.items():
                    if rk not in seen_keys:
                        rebuilt.append(it)
                session_items = rebuilt
                at = 0
            continue

        if index is None or index >= len(session_items):
            continue
        item = session_items[index]
        kind = item.get("action_kind") or "accept"

        if key in ("enter", "a"):
            if item.get("state") != "pending":
                continue
            item_key = item["key"]
            if kind == "rename":
                prev_name = name
                new_name = str(item.get("recommended_value") or "").strip()
                try:
                    await asyncio.to_thread(
                        host.post,
                        "/api/agent/identity",
                        {"action": "rename", "id": identity_id, "name": new_name},
                    )
                except Exception as error:  # noqa: BLE001
                    await views.failed(t("重命名失败", "Failed to rename", lang), error)
                    continue
                item["state"] = "accepted"
                item["had_own"] = True
                item["prev_own"] = prev_name
                applied_notes.append(f"{item.get('title') or item_key} ({item_key}) = {new_name}")
                await refresh_after_change()
                continue

            if kind == "pick_project":
                folder = await views.ask(
                    t("项目文件夹路径", "Project folder path", lang),
                    "",
                    hint=t("Enter 连接 · Esc 取消", "Enter connect · Esc cancel", lang),
                )
                if not folder or not folder.strip():
                    continue
                clean_folder = folder.strip()
                try:
                    res = await asyncio.to_thread(
                        host.post,
                        "/api/agent/places",
                        {"identity": identity_id, "action": "project", "folder": clean_folder},
                    )
                except Exception as error:  # noqa: BLE001
                    await views.failed(t("连接失败", "Failed to connect", lang), error)
                    continue
                place_id = str((res or {}).get("place") or "")
                display_target = _shorten_home_path(clean_folder, home_dir)
                item["state"] = "accepted"
                item["recommended_value"] = place_id
                item["to_label"] = display_target
                item["had_own"] = True
                item["prev_own"] = None
                applied_notes.append(f"{item.get('title') or item_key} ({item_key}) = {display_target}")
                await refresh_after_change()
                continue

            had_own = item_key in own_map
            prev_own = own_map.get(item_key) if had_own else None
            body = {"identity": identity_id, "key": item_key, "value": item.get("recommended_value")}
            if kind == "move":
                body["move"] = True
            try:
                res = await asyncio.to_thread(host.post, "/api/agent/settings", body)
            except Exception as error:  # noqa: BLE001
                await views.failed(
                    t("移动失败", "Failed to move folder", lang) if kind == "move" else t("应用失败", "Failed to apply", lang),
                    error,
                )
                continue
            saved_val = ((res or {}).get("values") or {}).get(item_key)
            if saved_val not in (None, ""):
                item["recommended_value"] = saved_val
            item["state"] = "accepted"
            item["had_own"] = had_own
            item["prev_own"] = prev_own
            applied_notes.append(f"{item.get('title') or item_key} ({item_key}) = {item.get('to_label') or item.get('recommended_value')}")
            await refresh_after_change()
        elif key == "u":
            if item.get("state") != "accepted":
                continue
            item_key = item["key"]
            if kind == "rename":
                prev_name = str(item.get("prev_own") or identity_id).strip()
                try:
                    await asyncio.to_thread(
                        host.post,
                        "/api/agent/identity",
                        {"action": "rename", "id": identity_id, "name": prev_name},
                    )
                except Exception as error:  # noqa: BLE001
                    await views.failed(t("撤销失败", "Failed to undo", lang), error)
                    continue
                item["state"] = "pending"
                await refresh_after_change()
                continue

            if kind == "pick_project":
                try:
                    await asyncio.to_thread(
                        host.post,
                        "/api/agent/places",
                        {"identity": identity_id, "action": "disconnect", "place": item.get("recommended_value")},
                    )
                except Exception as error:  # noqa: BLE001
                    await views.failed(t("撤销失败", "Failed to undo", lang), error)
                    continue
                item["state"] = "pending"
                item["recommended_value"] = "__pick_folder__"
                item["to_label"] = ""
                await refresh_after_change()
                continue

            restore_val = item.get("prev_own") if item.get("had_own") else None
            body = {"identity": identity_id, "key": item_key, "value": restore_val}
            if kind == "move":
                body["move"] = True
            try:
                await asyncio.to_thread(host.post, "/api/agent/settings", body)
            except Exception as error:  # noqa: BLE001
                await views.failed(
                    t("撤销移动失败", "Failed to undo move", lang) if kind == "move" else t("撤销失败", "Failed to undo", lang),
                    error,
                )
                continue
            item["state"] = "pending"
            await refresh_after_change()
        elif key == "d":
            if item.get("state") != "pending":
                continue
            dismissed[item["key"]] = item.get("recommended_value")
            session_items.pop(index)
            at = min(index, max(len(session_items) - 1, 0))


async def config_view(directory, client=None, pages=None, title="Settings", host=None) -> list[str]:
    """Unified TUI /settings: SSOT catalog order, bilingual labels, live search, in-view
    identity switcher, real model picker, and full rules editor."""
    from ..settings import Settings

    resolved_host = host if host is not None else getattr(client, "host", None)
    store, changed, at = Settings(directory), [], 0
    active_identity = getattr(client, "identity", None)
    scope_filter = "all"  # all | global | identity

    while True:
        values, schema, own = None, None, None
        via_host = False
        if resolved_host is not None:
            try:
                remote = await asyncio.to_thread(resolved_host.get, "/api/app/settings")
                if isinstance(remote, dict) and isinstance(remote.get("values"), dict):
                    values = remote["values"]
                    raw_schema = remote.get("schema")
                    schema = {sec: dict(keys) for sec, keys in raw_schema.items()} if isinstance(raw_schema, dict) else described()
                    via_host = True
            except Exception:  # noqa: BLE001
                values = None
        if values is None:
            values, schema = store.get(), described()
        lang = lang_of(values)

        identities = []
        if resolved_host is not None and active_identity:
            try:
                raw_ids = await asyncio.to_thread(resolved_host.get, "/api/agent/identities")
                identities = sort_identities(raw_ids if isinstance(raw_ids, list) else (raw_ids or {}).get("identities") or [], active_identity)
            except Exception:
                identities = []

        if active_identity and resolved_host is not None:
            try:
                answer = await asyncio.to_thread(resolved_host.get, f"/api/agent/settings?identity={active_identity}")
                own = dict(answer.get("values") or {})
                for name, description in (answer.get("schema") or {}).items():
                    section, _, key = name.partition(".")
                    schema.setdefault(section, {})[key] = description
                for place_id, proactive in sorted((answer.get("spaces") or {}).items()):
                    key = f"{place_id}.proactive"
                    full_name = f"spaces.{key}"
                    own[full_name] = proactive
                    schema.setdefault("spaces", {})[key] = {
                        "name": full_name,
                        "title": {"en": f"{place_id} · proactive", "zh": f"{place_id} · 自主运行"},
                        "about": {"en": f"Autonomous behavior in {place_id}", "zh": f"在 {place_id} 中的自主运行模式"},
                        "type": "choice",
                        "choices": list(PROACTIVE_CHOICES),
                        "labels": PROACTIVE_LABELS,
                        "default": proactive,
                        "scope": "identity",
                        "page": "budget",
                        "shown": True,
                    }
                try:
                    access_snap = await asyncio.to_thread(
                        resolved_host.get,
                        f"/api/agent/access?identity={quote(str(active_identity), safe='')}",
                    )
                except Exception:  # noqa: BLE001
                    access_snap = None
                if isinstance(access_snap, dict) and isinstance(access_snap.get("access"), dict):
                    pol = access_mod.normalize_access(access_snap.get("access"))
                    own["access.mode"] = pol["mode"]
                    # `access.mode` schema already comes from settings.described() SSOT;
                    # per-capability and per-item toggles derive from `access_mod.CAPABILITY_SPECS`.
                    for spec in access_mod.CAPABILITY_SPECS:
                        cap_id = spec["id"]
                        cap_key = f"capability.{cap_id}"
                        cap_full = spec["key"]
                        own[cap_full] = access_mod.allows_capability(pol, cap_id)
                        schema.setdefault("access", {})[cap_key] = {
                            "name": cap_full,
                            "title": dict(spec["title"]),
                            "about": {"en": "", "zh": ""},
                            "type": "bool",
                            "default": True,
                            "scope": "identity",
                            "page": "access",
                            "shown": True,
                        }
                    for srv in access_snap.get("mcp_servers") or ():
                        sname = str(srv.get("name") or "").strip()
                        if not sname:
                            continue
                        label = str(srv.get("title") or sname)
                        mkey = f"mcp.{sname}"
                        mfull = f"access.{mkey}"
                        own[mfull] = bool(srv.get("enabled", True)) and access_mod.allows_item(pol, "mcp", sname)
                        schema.setdefault("access", {})[mkey] = {
                            "name": mfull,
                            "title": {"en": f"MCP · {label}", "zh": f"MCP · {label}"},
                            "about": {"en": "", "zh": ""},
                            "type": "bool",
                            "default": True,
                            "scope": "identity",
                            "page": "access",
                            "shown": True,
                        }
                    for sk in access_snap.get("global_skills") or ():
                        sname = str(sk.get("name") or "").strip()
                        if not sname or sk.get("locked"):
                            continue
                        skey = f"skill.{sname}"
                        sfull = f"access.{skey}"
                        own[sfull] = bool(sk.get("on", True)) and access_mod.allows_item(pol, "skills", sname)
                        schema.setdefault("access", {})[skey] = {
                            "name": sfull,
                            "title": {"en": f"Skill · {sname}", "zh": f"技能 · {sname}"},
                            "about": {"en": "", "zh": ""},
                            "type": "bool",
                            "default": True,
                            "scope": "identity",
                            "page": "access",
                            "shown": True,
                        }
            except Exception:
                own = None
        elif client is not None:
            try:
                answer = await asyncio.to_thread(client.get, "settings")
                own = dict(answer.get("values") or {})
                for name, description in (answer.get("schema") or {}).items():
                    section, _, key = name.partition(".")
                    schema.setdefault(section, {})[key] = description
            except Exception:
                own = None

        found = settings_rows(schema, values, own, pages, lang=lang)
        if scope_filter != "all":
            found = [r for r in found if r["scope"] == scope_filter]

        entries = []
        lines = []
        about = []
        if pages is None and active_identity and resolved_host is not None and len(identities) > 1:
            cur_meta = next((i for i in identities if i.get("id") == active_identity), {"id": active_identity, "name": active_identity})
            entries.append({"_action": "switch_identity"})
            lines.append(t(
                f"[身份切换] 当前编辑：{cur_meta.get('name') or active_identity} ({active_identity})  ▸ Enter 切换身份",
                f"[Identity] Editing: {cur_meta.get('name') or active_identity} ({active_identity})  ▸ Enter to switch",
                lang,
            ))
            about.append(t("切换要配置的身份（排序：当前 → 最近活跃 → 名称）", "Switch which identity to configure (current → recent → name)", lang))
        if pages is None and own is not None:
            scope_labels = {"all": t("全部", "All", lang), "global": t("仅本机", "Global only", lang), "identity": t("仅身份", "Identity only", lang)}
            entries.append({"_action": "toggle_scope"})
            lines.append(t(
                f"[范围筛选] 当前显示：{scope_labels[scope_filter]}  ▸ Enter 切换范围",
                f"[Scope] Showing: {scope_labels[scope_filter]}  ▸ Enter to cycle",
                lang,
            ))
            about.append(t("在 全部 / 仅本机 / 仅身份 之间切换", "Cycle between All / Global only / Identity only", lang))
        if pages is None and active_identity and resolved_host is not None:
            try:
                pers_snap = await asyncio.to_thread(_fetch_personality_inspect, resolved_host, active_identity, lang)
            except Exception:  # noqa: BLE001
                pers_snap = None
            if isinstance(pers_snap, dict):
                p_status = str(pers_snap.get("status") or "")
                p_badge = (
                    t("自定义 SOUL.md · 可标准化", "Custom SOUL.md · normalize", lang)
                    if p_status == "custom"
                    else t("已识别标准选项", "Standard options", lang)
                    if p_status in ("standard", "mixed")
                    else t("空", "Empty", lang)
                )
                entries.append({"_action": "personality"})
                lines.append(t(
                    f"[性格与风格] {p_badge}  ▸ Enter 编辑",
                    f"[Personality] {p_badge}  ▸ Enter to edit",
                    lang,
                ))
                about.append(t(f"身份 {active_identity} · SOUL.md", f"identity {active_identity} · SOUL.md", lang))
            try:
                opt_snap = await asyncio.to_thread(_fetch_optimize, resolved_host, active_identity, lang)
            except Exception:  # noqa: BLE001
                opt_snap = None
            if isinstance(opt_snap, dict) and opt_snap.get("eligible"):
                rec_cnt = len(opt_snap.get("recommendations") or ())
                opt_status = (
                    t(f"{rec_cnt} 项建议", f"{rec_cnt} recommendation{'' if rec_cnt == 1 else 's'}", lang)
                    if rec_cnt else t("暂无建议", "No recommendations", lang)
                )
                entries.append({"_action": "optimize"})
                lines.append(t(
                    f"[智能优化] {opt_status}  ▸ Enter 查看",
                    f"[Optimize] {opt_status}  ▸ Enter to review",
                    lang,
                ))
                about.append(t(f"身份 {active_identity}", f"identity {active_identity}", lang))

        cur_id_meta = next((i for i in identities if i.get("id") == active_identity), None)
        budget_ok = cur_id_meta.get("budget_available", True) if isinstance(cur_id_meta, dict) else True
        _BUDGET_KEYS = ("agent.daily_budget", "agent.reserve", "agent.daily_calls")

        keywords = [""] * len(entries)
        for row in found:
            unavailable = not budget_ok and row["name"] in _BUDGET_KEYS
            entries.append({**row, "_unavailable": unavailable} if unavailable else row)
            scope_badge = t("身份", "ID", lang) if row["scope"] == "identity" else t("本机", "GL", lang)
            adv = t(" › 高级 › ", " › Advanced › ", lang) if row["advanced"] else " › "
            prefix = f"[{scope_badge}] {row['page']}{adv}{row['title']}"
            val_text = t("不可用", "Unavailable", lang) if unavailable else shown(row["description"], row["value"], lang)
            lines.append(f"{formats.clip(prefix, 62):<64} {val_text}")
            detail = row["hint"]
            if row["scope"] == "identity" and active_identity:
                identity = t(f"身份 {active_identity}", f"identity {active_identity}", lang)
                detail = " · ".join(filter(None, (detail, identity)))
            about.append(detail)
            reference = tr(row["description"].get("about"), lang)
            keywords.append(f"{row['name']} {row['hint']} {row['placeholder']} {reference}")

        view_title = t("设置", "Settings", lang) if title == "Settings" else (t("权限与安全", "Permissions", lang) if title == "Permissions" else title)
        at = await views.choose(
            view_title, lines, current=min(at, max(len(lines) - 1, 0)), about=about, keywords=keywords,
            hint=t("↑↓ 移动 · Enter 修改 · 直接输入搜索 · Esc 关闭", "↑↓ move · Enter change · type to search · Esc close", lang),
        )
        if at is None:
            return changed
        picked = entries[at]
        if picked.get("_unavailable"):
            await views.failed(t("每日额度不可用", "Daily limits unavailable", lang),
                               t("ACP 模式下不支持美元额度配置", "Dollar limits are unavailable for ACP agents", lang))
            continue
        if picked.get("_action") == "switch_identity":
            id_lines = [
                f"{'●' if i.get('id') == active_identity else ' '} {i['id']:<18} {str(i.get('name') or i['id'])[:22]:<22} {identity_summary(i, lang)}"
                for i in identities
            ]
            idx = await views.choose(
                t("选择要配置的身份", "Select identity to configure", lang), id_lines,
                hint=t("↑↓ 移动 · 输入搜索 · Enter 选择 · Esc 取消", "↑↓ move · type to filter · Enter select · Esc cancel", lang),
            )
            if idx is not None:
                active_identity = identities[idx]["id"]
            continue
        if picked.get("_action") == "toggle_scope":
            order = ("all", "global", "identity")
            scope_filter = order[(order.index(scope_filter) + 1) % len(order)]
            at = 0
            continue
        if picked.get("_action") == "personality":
            applied = await personality_view(resolved_host, active_identity, lang=lang)
            changed.extend(applied)
            continue
        if picked.get("_action") == "optimize":
            applied = await optimize_view(resolved_host, active_identity, lang=lang)
            changed.extend(applied)
            continue

        row = picked
        description, kind = row["description"], row["description"].get("type") or row["description"].get("kind")
        widget = row.get("widget")
        try:
            if kind == "bool":
                value = not row["value"]
            elif widget == "model":
                value = await _pick_model(resolved_host, row["title"], str(row["value"] or ""), lang, allow_default=True)
            elif widget == "effort":
                value = await _pick_effort(resolved_host, directory, row, own=own, values=values, lang=lang)
            elif widget == "model_options":
                value = await _edit_model_options(resolved_host, directory, row, own=own, lang=lang)
            elif kind == "choice":
                choices = list(description.get("choices") or description.get("bounds") or ())
                picked_idx = await views.choose(
                    row["title"],
                    [tr((description.get("labels") or {}).get(choice), lang, str(choice)) for choice in choices],
                    text=row["hint"],
                    current=choices.index(row["value"]) if row["value"] in choices else 0,
                    hint=t("↑↓ 选择 · Enter 确认 · Esc 取消", "↑↓ move · Enter choose · Esc cancel", lang),
                )
                value = None if picked_idx is None else choices[picked_idx]
            elif kind == "rules":
                spec = _rules_spec(row["section"], row["key"], description)
                if spec is None:
                    await views.read(
                        row["title"],
                        t(f"{row['name']} 的规则无法在此视图中编辑。", f"{row['name']} rules cannot be edited in this view.", lang),
                    )
                    continue
                value = await views._rules(row, spec)
            else:
                typed = await views.ask(
                    " · ".join(filter(None, (row["title"], row["hint"]))),
                    "" if row["value"] is None else str(row["value"]),
                    placeholder=row["placeholder"],
                    hint=t("Enter 保存 · Esc 取消", "Enter save · Esc cancel", lang),
                )
                value = None if typed is None else int(typed) if kind == "int" else float(typed) if kind == "float" else typed
            if value is None or value == row["value"]:
                continue
            if row["scope"] == "identity":
                if resolved_host is not None and active_identity:
                    await asyncio.to_thread(resolved_host.post, "/api/agent/settings",
                                            {"identity": active_identity, "key": row["name"], "value": value})
                elif client is not None:
                    await asyncio.to_thread(client.post, "settings", {"key": row["name"], "value": value})
            elif via_host and resolved_host is not None:
                await asyncio.to_thread(resolved_host.post, "/api/app/settings", {row["section"]: {row["key"]: value}})
            else:
                store.update({row["section"]: {row["key"]: value}})
            changed.append(f"{row['title']} ({row['name']}) = {shown(description, value, lang)}")
        except Exception as error:  # noqa: BLE001
            await views.failed(t("未保存", "Not changed", lang), error)


def format_agent_state_summary(state_snap: dict | None, lang: str = "en") -> str:
    """Format compact SSOT runtime status (wake value, 0-LLM ratio, blank maintenance, body,
    optional world) identically across TUI `/agent`, desktop GUI, and CLI."""
    if not isinstance(state_snap, dict):
        return ""
    health = state_snap.get("health") if isinstance(state_snap.get("health"), dict) else {}
    maint = state_snap.get("maintenance") if isinstance(state_snap.get("maintenance"), dict) else {}
    body = state_snap.get("body") if isinstance(state_snap.get("body"), dict) else None
    world = state_snap.get("world") if isinstance(state_snap.get("world"), dict) else None
    parts: list[str] = []

    valuable = int(maint.get("valuable_wakes", health.get("valuable_wakes", 0)) or 0)
    wasted = int(maint.get("wasted_wakes", health.get("wasted_wakes", 0)) or 0)
    ctx_gap = int(maint.get("context_gap_wakes", health.get("context_gap_wakes", 0)) or 0)
    judged = valuable + wasted + ctx_gap
    wvr = health.get("wake_value_ratio", maint.get("wake_value_ratio"))
    if isinstance(wvr, (int, float)):
        pct = round(float(wvr) * 100)
        if judged > 0:
            parts.append(t(f"有效唤醒 {pct}% ({valuable}/{judged})", f"Valuable wakes {pct}% ({valuable}/{judged})", lang))
        else:
            parts.append(t(f"有效唤醒 {pct}%", f"Valuable wakes {pct}%", lang))

    zlr = health.get("zero_llm_ratio")
    if isinstance(zlr, (int, float)):
        parts.append(t(f"免模型 {round(float(zlr) * 100)}%", f"0-LLM {round(float(zlr) * 100)}%", lang))

    if maint and any(k in maint for k in ("blank_maintenance_runs", "oneshot_solidified", "counterexample_splits")):
        blank = int(maint.get("blank_maintenance_runs") or 0)
        solid = int(maint.get("oneshot_solidified") or 0)
        splits = int(maint.get("counterexample_splits") or 0)
        parts.append(t(
            f"白模 {blank} · 固化 {solid} · 拆细 {splits}",
            f"Blank {blank} · Solidified {solid} · Splits {splits}",
            lang,
        ))

    if body:
        b_bits = [str(body.get(k) or "").strip() for k in ("mood", "activity", "gesture") if str(body.get(k) or "").strip()]
        if b_bits:
            joined = " · ".join(b_bits[:2])
            parts.append(t(f"身体 {joined}", f"Body {joined}", lang))

    if world:
        ver = world.get("version")
        if ver is None:
            ver = world.get("tick")
        if ver is None:
            ver = world.get("seq")
        ent_count = world.get("entity_count")
        if ent_count is None:
            ent_count = world.get("entities_count")
        if ent_count is None:
            ents = world.get("entities")
            if isinstance(ents, (list, dict)):
                ent_count = len(ents)
        col_count = world.get("collisions_count")
        if col_count is None:
            cols = world.get("recent_collisions") if isinstance(world.get("recent_collisions"), list) else world.get("collisions")
            if isinstance(cols, list):
                col_count = len(cols)
        w_zh: list[str] = []
        w_en: list[str] = []
        if ver is not None:
            w_zh.append(f"v{ver}")
            w_en.append(f"v{ver}")
        if isinstance(ent_count, int):
            w_zh.append(f"{ent_count} 实体")
            w_en.append(f"{ent_count} entities")
        if isinstance(col_count, int):
            w_zh.append(f"{col_count} 碰撞")
            w_en.append(f"{col_count} collisions")
        if w_zh:
            parts.append(t(f"世界 {' · '.join(w_zh)}", f"World {' · '.join(w_en)}", lang))

    return " · ".join(parts)


async def identities_view(host, current: str | None):
    """/agent: list, switch, create (with model, budget, call cap, proactive mode & clone
    options), rename, and delete identities."""
    at = 0
    try:
        remote_settings = await asyncio.to_thread(host.get, "/api/app/settings")
        lang = lang_of((remote_settings or {}).get("values") if isinstance(remote_settings, dict) else None)
    except Exception:
        lang = lang_of(None)

    while True:
        try:
            raw = await asyncio.to_thread(host.get, "/api/agent/identities")
            found = sort_identities(raw if isinstance(raw, list) else (raw or {}).get("identities") or [], current)
        except Exception as error:  # noqa: BLE001
            await views.failed(t("无法读取身份列表", "Could not read identities", lang), error)
            return None
        rows = []
        for row in found:
            model_text = formats.clip(identity_model_label(row, lang), 18)
            summary_text = identity_summary(row, lang)
            mark = "●" if row.get("current") else " "
            here = t("（当前对话）", "(open here)", lang) if row["id"] == current else ""
            rows.append(f"{mark} {row['id'][:14]:<14} {str(row.get('name') or '')[:16]:<16} {model_text:<18} {summary_text} {here}".rstrip())
        active_id = current or next((r["id"] for r in found if r.get("current")), found[0]["id"] if found else None)
        state_line = ""
        if active_id:
            try:
                state_snap = await asyncio.to_thread(host.get, f"/api/agent/state?identity={active_id}")
                state_line = format_agent_state_summary(state_snap, lang)
            except Exception:
                state_line = ""
        top_text = t("● 当前 Ghost Bot · 排序：当前 → 最近活跃 → 名称", "● current Ghost Bot · sorted: active → recent → name", lang)
        if state_line:
            top_text = f"{top_text}\n{state_line}"
        picked = await views.browse(
            t("Ghost Bot 管理", "Ghost Bots", lang), rows, keys=["n", "r", "p", "o", "x"], current=min(at, max(len(rows) - 1, 0)),
            top=top_text,
            hint=t("↑↓ 移动 · Enter 切换 · n 新建 · r 重命名 · p 性格 · o 优化 · x 删除 · Esc 返回",
                   "↑↓ move · Enter use · n new · r rename · p personality · o optimize · x delete · esc back", lang),
            empty=t("暂无 Ghost Bot", "No Ghost Bots.", lang),
        )
        if picked is None:
            return None
        key, index = picked
        at = index or 0
        row = found[index] if index is not None and index < len(found) else None

        def change(body):
            return host.post("/api/agent/identity", body)

        try:
            if key == "n":
                new_id = await views.ask(
                    t("新身份 ID（字母/数字/连字符，创建后不可修改）", "New identity id (letters, digits, hyphens; fixed once made)", lang),
                    hint=t("Enter 下一步 · Esc 取消", "Enter next · Esc cancel", lang),
                )
                if not new_id or not new_id.strip():
                    continue
                display = await views.ask(
                    t("显示名（留空使用 ID）", "Display name (empty: use id)", lang),
                    hint=t("Enter 下一步 · Esc 取消", "Enter next · Esc cancel", lang),
                )
                if display is None:
                    continue
                model_val = await _pick_model(host, t("默认模型", "Default model", lang), "", lang, allow_default=True)
                if model_val is None:
                    continue
                is_acp_model = False
                try:
                    if model_val:
                        listed = await asyncio.to_thread(host.get, "/api/app/models")
                        hit = next((m for m in ((listed or {}).get("models") or ()) if m.get("id") == model_val), None)
                        is_acp_model = str((hit or {}).get("provider") or model_val).startswith("acp:")
                    else:
                        app_info = await asyncio.to_thread(host.get, "/api/app")
                        is_acp_model = str(((app_info or {}).get("llm") or {}).get("provider") or "").startswith("acp:")
                except Exception:
                    is_acp_model = str(model_val or "").startswith("acp:")
                budget_raw, calls_raw = "", ""
                if not is_acp_model:
                    budget_raw = await views.ask(
                        t("每日额度（美元，留空不限）", "Daily budget in US$ (empty: unlimited)", lang),
                        "", hint=t("Enter 下一步 · Esc 取消", "Enter next · Esc cancel", lang),
                    )
                    if budget_raw is None:
                        continue
                    calls_raw = await views.ask(
                        t("每日无计费调用上限（留空不限）", "Daily unpriced call cap (empty: unlimited)", lang),
                        "", hint=t("Enter 下一步 · Esc 取消", "Enter next · Esc cancel", lang),
                    )
                    if calls_raw is None:
                        continue
                proactive_choices = ("off", "learn_only", "on")
                proactive_idx = await views.choose(
                    t("自主运行模式", "Autonomous mode", lang),
                    [
                        t("关闭（仅在被调用时响应）", "Off (only when invoked)", lang),
                        t("只为学习", "Only to learn", lang),
                        t("打开", "On", lang),
                    ],
                    current=0,
                    hint=t("↑↓ 选择 · Enter 下一步 · Esc 取消", "↑↓ move · Enter next · Esc cancel", lang),
                )
                if proactive_idx is None:
                    continue
                source_idx = await views.choose(
                    t("初始化方式", "Start from", lang),
                    [t("空白创建", "Blank identity", lang), *[
                        f"{t('克隆', 'Clone', lang)}: {other.get('name') or other['id']} ({other['id']})" for other in found
                    ]],
                )
                if source_idx is None:
                    continue
                clone_opts = None
                if source_idx > 0:
                    preset = await views.choose(
                        t("选择要克隆的内容", "What to clone", lang),
                        [
                            t("人设 + 技能与行为树（默认，不含记忆）", "Persona + skills & reactions (default, no memory)", lang),
                            t("全部（人设 + 技能与行为树 + 记忆）", "Everything (persona + skills & reactions + memory)", lang),
                            t("仅人设", "Persona only", lang),
                            t("仅技能与行为树", "Skills & reactions only", lang),
                        ],
                        current=0,
                    )
                    if preset is None:
                        continue
                    clone_opts = [
                        {"persona": True, "skills": True, "memory": False},
                        {"persona": True, "skills": True, "memory": True},
                        {"persona": True, "skills": False, "memory": False},
                        {"persona": False, "skills": True, "memory": False},
                    ][preset]
                body = {
                    "action": "new",
                    "id": new_id.strip(),
                    **({"name": display.strip()} if display.strip() else {}),
                    **({"from": found[source_idx - 1]["id"], "clone": clone_opts} if source_idx > 0 else {}),
                    **({"model": model_val} if model_val else {}),
                    **({"daily_budget": float(budget_raw.strip())} if budget_raw.strip() else {}),
                    **({"daily_calls": int(calls_raw.strip())} if calls_raw.strip() else {}),
                    **({"proactive": proactive_choices[proactive_idx]} if proactive_choices[proactive_idx] != "off" else {}),
                }
                await asyncio.to_thread(change, body)
            elif row is None:
                continue
            elif key == "enter":
                await asyncio.to_thread(change, {"action": "use", "id": row["id"]})
                return {"id": row["id"], "name": row.get("name") or row["id"]}
            elif key == "r":
                name = await views.ask(t(f"重命名 {row['id']}", f"The name of {row['id']}", lang), str(row.get("name") or ""),
                                       hint=t("Enter 保存 · Esc 取消", "Enter save · Esc cancel", lang))
                if name and name.strip():
                    await asyncio.to_thread(change, {"action": "rename", "id": row["id"], "name": name.strip()})
            elif key == "p":
                await personality_view(host, row["id"], lang=lang)
            elif key == "o":
                await optimize_view(host, row["id"], lang=lang)
            elif key == "x":
                if await views.confirm(t(f"删除身份 {row['id']}？", f"Delete the identity {row['id']}?", lang),
                                       await asyncio.to_thread(_goes_with, host, row["id"], lang),
                                       yes=t("永久删除", "Yes, delete it and all of that", lang)):
                    await asyncio.to_thread(change, {"action": "delete", "id": row["id"]})
        except Exception as error:  # noqa: BLE001
            await views.failed(t("操作失败", "That did not work", lang), error)


def _goes_with(host, identity: str, lang: str = "en") -> str:
    """What deleting an identity takes with it: its conversations, its channel accounts and
    what it spent (each line said even when its route does not answer)."""
    def read(path):
        try:
            return host.get(f"/api/agent/{path}{'&' if '?' in path else '?'}identity={identity}")
        except Exception:  # noqa: BLE001
            return None

    chats, channels, usage = read("chats"), read("channels"), read("usage?range=month")
    unread = t("（无法读取）", "(could not be read)", lang)
    lines = [t("以下内容将一并删除：", "With it go:", lang)]
    if chats:
        titles = ", ".join(str(row.get("title")) for row in chats["chats"][:6])
        lines.append(t(f"  对话      {len(chats['chats'])} 个：{titles}",
                       f"  conversations   {len(chats['chats'])}: {titles}", lang))
    else:
        lines.append(t(f"  对话      {unread}", f"  conversations   {unread}", lang))
    if channels:
        accts = ", ".join(str(row.get("account")) for row in channels["channels"])
        lines.append(t(f"  频道账号  {len(channels['channels'])} 个：{accts}",
                       f"  channels        {len(channels['channels'])}: {accts}", lang))
    else:
        lines.append(t(f"  频道账号  {unread}", f"  channels        {unread}", lang))
    if usage and "calls" in usage:
        spent = float(usage.get("cost_usd") or 0)
        calls = int((usage.get("calls") or {}).get("total") or 0)
        budget_ok = usage.get("budget_available") is not False and (usage.get("today") or {}).get("budget_available") is not False
        if budget_ok or spent > 0:
            lines.append(t(f"  近30天    ${spent:.2f}，共 {calls} 次调用",
                           f"  spent           ${spent:.2f} in the last 30 days, {calls} calls", lang))
        elif calls > 0:
            lines.append(t(f"  近30天    共 {calls} 次调用",
                           f"  usage           {calls} calls in the last 30 days", lang))
    else:
        lines.append(t(f"  近30天    {unread}", f"  spent           {unread}", lang))
    lines.append(t(
        "  以及人设、记忆、技能和行为树。可先运行 the-harness agent backup 备份。",
        "  and its persona, memory, skills and tree of reactions. the-harness agent backup keeps a copy first.",
        lang,
    ))
    return "\n".join(lines)
