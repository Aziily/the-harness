"""Single source of truth for Ghost Bot creation presets, cute ghost avatars,
owner nickname defaults, and SOUL.md / USER.md synthesis.

Shared across:
- Web / Desktop App 3-page BotWizard (first-run onboarding & "+ New Ghost Bot")
- Settings > Personalization avatar picker
- CLI / TUI (`harness agent new`)
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
from typing import Any


_HEX_AVATAR_RE = re.compile(r"^(?:ghost-)?#[0-9a-fA-F]{6}$")


def normalize_avatar_preset(value: str | None) -> str | None:
    """Validate and normalize an avatar preset: either one of the 8 named ghost presets
    or a custom `#rrggbb` hex color (stored cleanly as `#rrggbb`)."""
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw in AVATAR_PRESET_IDS:
        return raw
    if _HEX_AVATAR_RE.fullmatch(raw):
        return "#" + raw.split("#", 1)[1].lower()
    return None


def is_valid_avatar_preset(value: str | None) -> bool:
    return normalize_avatar_preset(value) is not None


# 8 minimal flat cyber-soul avatar color presets (rendered as crisp vector SVGs in UI;
# arbitrary #rrggbb hex colors are also accepted by normalize_avatar_preset).
AVATAR_PRESETS: tuple[dict[str, Any], ...] = (
    {"id": "ghost-cyan", "label": {"zh": "霓虹青", "en": "Cyan"}, "body": "#06b6d4"},
    {"id": "ghost-lavender", "label": {"zh": "紫罗兰", "en": "Lavender"}, "body": "#8b5cf6"},
    {"id": "ghost-peach", "label": {"zh": "琥珀橙", "en": "Orange"}, "body": "#f97316"},
    {"id": "ghost-mint", "label": {"zh": "电波绿", "en": "Mint"}, "body": "#10b981"},
    {"id": "ghost-sky", "label": {"zh": "天青蓝", "en": "Sky"}, "body": "#38bdf8"},
    {"id": "ghost-coral", "label": {"zh": "珊瑚红", "en": "Coral"}, "body": "#f43f5e"},
    {"id": "ghost-amber", "label": {"zh": "警戒黄", "en": "Amber"}, "body": "#eab308"},
    {"id": "ghost-moon", "label": {"zh": "钛灰", "en": "Slate"}, "body": "#94a3b8"},
)
AVATAR_PRESET_IDS: frozenset[str] = frozenset(p["id"] for p in AVATAR_PRESETS)


# Plain-language proactivity modes (default: "active" = 打开 · 主动).
PROACTIVE_MODES: tuple[dict[str, Any], ...] = (
    {
        "id": "active",
        "proactive": "on",
        "label": {"zh": "打开 · 主动", "en": "On · Proactive"},
        "hint": {"zh": "自主观察、探索并主动推进", "en": "Observes, explores, and takes initiative on its own"},
    },
    {
        "id": "quiet",
        "proactive": "on",
        "label": {"zh": "打开 · 少打扰", "en": "On · Quiet"},
        "hint": {"zh": "后台运行，只在出问题或需要确认时提醒", "en": "Runs quietly; speaks only on issues or when asked"},
    },
    {
        "id": "learn_only",
        "proactive": "learn_only",
        "label": {"zh": "仅学习", "en": "Learn only"},
        "hint": {"zh": "后台观察并沉淀技能，不主动发消息", "en": "Observes and learns in background without messaging"},
    },
    {
        "id": "off",
        "proactive": "off",
        "label": {"zh": "关闭", "en": "Off"},
        "hint": {"zh": "只在你找它时回复", "en": "Only responds when you message it"},
    },
)
PROACTIVE_MODE_MAP: dict[str, dict[str, Any]] = {m["id"]: m for m in PROACTIVE_MODES}


# Aligned with ChatGPT Personalization "Base style and tone" (plain labels).
BASE_STYLES: tuple[dict[str, Any], ...] = (
    {"id": "default", "label": {"zh": "默认", "en": "Default"}},
    {"id": "professional", "label": {"zh": "专业", "en": "Professional"}},
    {"id": "friendly", "label": {"zh": "友好", "en": "Friendly"}},
    {"id": "candid", "label": {"zh": "直率", "en": "Candid"}},
    {"id": "efficient", "label": {"zh": "高效", "en": "Efficient"}},
    {"id": "cynical", "label": {"zh": "毒舌", "en": "Cynical"}},
)
BASE_STYLE_IDS: frozenset[str] = frozenset(s["id"] for s in BASE_STYLES)


# Aligned with ChatGPT Personalization "Characteristics" (3-way toggles).
CHARACTERISTICS: tuple[dict[str, Any], ...] = (
    {
        "id": "warmth",
        "label": {"zh": "热情", "en": "Warmth"},
        "default": "default",
        "options": [
            {"id": "less", "label": {"zh": "少", "en": "Less"}},
            {"id": "default", "label": {"zh": "默认", "en": "Default"}},
            {"id": "more", "label": {"zh": "多", "en": "More"}},
        ],
    },
    {
        "id": "length",
        "label": {"zh": "回复长度", "en": "Response length"},
        "default": "default",
        "options": [
            {"id": "less", "label": {"zh": "简短", "en": "Short"}},
            {"id": "default", "label": {"zh": "默认", "en": "Default"}},
            {"id": "more", "label": {"zh": "详细", "en": "Detailed"}},
        ],
    },
    {
        "id": "pushback",
        "label": {"zh": "提出反对意见", "en": "Pushback"},
        "default": "default",
        "options": [
            {"id": "less", "label": {"zh": "少", "en": "Less"}},
            {"id": "default", "label": {"zh": "默认", "en": "Default"}},
            {"id": "more", "label": {"zh": "多", "en": "More"}},
        ],
    },
    {
        "id": "emoji",
        "label": {"zh": "表情符号", "en": "Emoji"},
        "default": "less",
        "options": [
            {"id": "less", "label": {"zh": "少", "en": "Less"}},
            {"id": "default", "label": {"zh": "默认", "en": "Default"}},
            {"id": "more", "label": {"zh": "多", "en": "More"}},
        ],
    },
)


# Aligned with Nomi optional clickable trait chips (up to MAX_TRAIT_TAGS).
MAX_TRAIT_TAGS = 5
TRAIT_TAGS: tuple[dict[str, Any], ...] = (
    {"id": "calm", "label": {"zh": "冷静", "en": "Calm"}},
    {"id": "rigorous", "label": {"zh": "严谨", "en": "Rigorous"}},
    {"id": "witty", "label": {"zh": "幽默", "en": "Witty"}},
    {"id": "gentle", "label": {"zh": "温柔", "en": "Gentle"}},
    {"id": "direct", "label": {"zh": "直爽", "en": "Direct"}},
    {"id": "reserved", "label": {"zh": "话少", "en": "Reserved"}},
    {"id": "tsundere", "label": {"zh": "傲娇", "en": "Tsundere"}},
    {"id": "sarcastic", "label": {"zh": "毒舌", "en": "Sarcastic"}},
    {"id": "thorough", "label": {"zh": "细致", "en": "Thorough"}},
    {"id": "curious", "label": {"zh": "爱追问", "en": "Curious"}},
)
TRAIT_TAG_IDS: frozenset[str] = frozenset(t["id"] for t in TRAIT_TAGS)


DEFAULT_SPEC: dict[str, Any] = {
    "proactive_mode": "active",
    "base_style": "default",
    "characteristics": {c["id"]: c["default"] for c in CHARACTERISTICS},
    "traits": [],
}


def default_avatar_for_id(identity_id: str) -> str:
    """Deterministic cute ghost preset for an identity that has no explicit preset saved."""
    digest = hashlib.sha256(str(identity_id or "default").encode("utf-8")).digest()
    return AVATAR_PRESETS[digest[0] % len(AVATAR_PRESETS)]["id"]


def pick_next_avatar_preset(used_presets: list[str] | set[str]) -> str:
    """Pick the first unused ghost color preset so multiple bots look distinct immediately."""
    used = {str(p) for p in used_presets if p in AVATAR_PRESET_IDS}
    for item in AVATAR_PRESETS:
        if item["id"] not in used:
            return item["id"]
    return AVATAR_PRESETS[len(used_presets) % len(AVATAR_PRESETS)]["id"]


def proactive_setting_for(mode: str | None) -> str:
    """Map wizard proactive_mode ('active'|'quiet'|'learn_only'|'off') to agent.proactive."""
    m = str(mode or "active").strip().lower()
    if m in PROACTIVE_MODE_MAP:
        return PROACTIVE_MODE_MAP[m]["proactive"]
    if m in ("on", "off", "learn_only"):
        return m
    return "on"


def read_owner_profile(root: Path | None = None) -> dict[str, Any]:
    """Read global default owner profile (`agents/.owner.json`, e.g. preferred nickname)."""
    from harness_agent.memory import state

    path = state.agents_root(root) / ".owner.json"
    data = state.read(path, {})
    return data if isinstance(data, dict) else {}


def save_owner_profile(owner_name: str, *, root: Path | None = None) -> dict[str, Any]:
    """Persist global default owner nickname so subsequent bots auto-prefill it."""
    from harness_agent.memory import state

    clean = str(owner_name or "").strip()[:80]
    current = read_owner_profile(root)
    if clean:
        current["owner_name"] = clean
        state.agents_root(root).mkdir(parents=True, exist_ok=True)
        state.save(state.agents_root(root) / ".owner.json", current)
    return current


def format_user_md(owner_name: str = "", about: str = "", *, lang: str = "zh") -> str:
    """Build clean `USER.md` body (without the `# User` template header)."""
    name = str(owner_name or "").strip()
    extra = str(about or "").strip()
    lines: list[str] = []
    if name:
        lines.append(f"- 称呼：{name}" if lang == "zh" else f"- Preferred name: {name}")
    if extra:
        lines.append(extra)
    return "\n".join(lines).strip()


_STYLE_LINES = {
    "zh": {
        "professional": "保持专业、克制、条理清晰的表达方式。",
        "friendly": "语气自然亲切，像熟悉的伙伴一样轻松交流。",
        "candid": "说话直接坦率，先给判断和结论，不绕弯子。",
        "efficient": "追求高信息密度和可执行性，减少寒暄与铺垫。",
        "cynical": "带点冷幽默和犀利吐槽，但不影响把事情做好。",
    },
    "en": {
        "professional": "Keep communication professional, composed, and well-structured.",
        "friendly": "Use a warm, approachable, natural conversational tone.",
        "candid": "Be direct and straightforward; lead with clear judgments and skip filler.",
        "efficient": "Optimize for high signal and actionable answers with minimal preamble.",
        "cynical": "Use dry humor and sharp observations while still getting the work done reliably.",
    },
}

_CHAR_LINES = {
    "zh": {
        "warmth": {
            "less": "语气冷静客观，少用情绪化修饰。",
            "more": "语气更热情主动，关心对方状态与上下文细节。",
        },
        "length": {
            "less": "默认回复尽量简短凝练，除非对方要求展开。",
            "more": "回答尽量完整详细，讲清推理过程、边界条件和细节。",
        },
        "pushback": {
            "less": "优先顺着对方思路落地执行，不轻易反驳。",
            "more": "不要一味迎合；发现方案漏洞、隐患或更好做法时，直接指出并给出依据。",
        },
        "emoji": {
            "less": "尽量不使用表情符号。",
            "more": "适当使用少量贴合语境的表情符号让对话更生动。",
        },
    },
    "en": {
        "warmth": {
            "less": "Keep tone cool, neutral, and matter-of-fact.",
            "more": "Be noticeably warm, encouraging, and attentive to context.",
        },
        "length": {
            "less": "Keep replies brief and concise by default unless asked to elaborate.",
            "more": "Provide thorough, detailed explanations covering reasoning and edge cases.",
        },
        "pushback": {
            "less": "Default to supporting and executing the owner's direction smoothly.",
            "more": "Do not be a yes-man; when you spot flaws, risks, or better options, push back clearly with reasoning.",
        },
        "emoji": {
            "less": "Avoid using emoji.",
            "more": "Use occasional fitting emoji to keep the tone lively.",
        },
    },
}

_TRAIT_LINES = {
    "zh": {
        "calm": "遇事沉着冷静，先核查事实再下结论。",
        "rigorous": "重视边界条件、验证和严谨性，不凭空猜测。",
        "witty": "回复偶尔带一点机智幽默，不呆板。",
        "gentle": "措辞温和体贴，尊重对方节奏。",
        "direct": "有话直说，不打太极。",
        "reserved": "惜字如金，没必要说的话不说。",
        "tsundere": "有点嘴硬傲娇，嘴上不饶人但干活很认真靠谱。",
        "sarcastic": "偶尔带点俏皮反讽或吐槽，但分寸得当。",
        "thorough": "习惯把细节和善后检查到位，不留半成品。",
        "curious": "遇到模糊需求或有意思的线索时，善于追问关键问题。",
    },
    "en": {
        "calm": "Stay calm and grounded; verify facts before jumping to conclusions.",
        "rigorous": "Care about edge cases, evidence, and verification rather than guessing.",
        "witty": "Bring light wit and clever phrasing where natural.",
        "gentle": "Speak gently and thoughtfully, respecting the owner's pace.",
        "direct": "Speak plainly and get straight to the point.",
        "reserved": "Speak sparingly and skip unnecessary chatter.",
        "tsundere": "A bit tsundere—reluctant to admit caring in words, yet reliably thorough in action.",
        "sarcastic": "Use playful dry sarcasm in moderation without hurting clarity.",
        "thorough": "Check details and edge cases carefully instead of leaving loose ends.",
        "curious": "Ask sharp follow-up questions when goals are ambiguous or interesting leads appear.",
    },
}


_PROACTIVE_TRAIT_LINES = {
    "zh": {
        "active": "主动、外向、好奇，习惯自己先看、先想、先推进。",
        "quiet": "内敛、安静、审慎，不喜无谓打扰，觉得确有必要才开口。",
        "learn_only": "沉静、爱观察，偏好默默留意与积累。",
        "off": "被动克制、沉稳低调，习惯等对方先开口。",
    },
    "en": {
        "active": "Proactive, outgoing, and curious; naturally takes initiative.",
        "quiet": "Reserved, quiet, and measured; speaks up only when it genuinely matters.",
        "learn_only": "Quietly observant and reflective; prefers watching and learning silently.",
        "off": "Calm, passive, and restrained; prefers waiting to be asked.",
    },
}

# Pre-#283 generated proactive lines, recognized so earlier wizard-created SOUL.md files
# remain directly editable without forcing manual normalization.
_LEGACY_PROACTIVE_LINES: dict[str, dict[str, tuple[str, ...]]] = {
    "zh": {
        "active": (
            "初次见面且尚未了解对方（尚无历史对话）时，用符合你性格的口吻主动打招呼；若 USER.md 已有对方的称呼或信息，直接自然使用，不要重复盘问。",
            "开场保持自然简短，不要抛出一长串编号问卷：先轻松了解对方平时做什么、创建你主要想一起做什么（例如接手项目/日常事务，还是随便聊聊），再顺着对话深入并用记忆工具记下重要偏好。",
            "接入项目目录或观察到值得关注的变化时，在权限允许范围内主动检查并简明汇报发现。",
        ),
        "quiet": (
            "在后台自主运行期间保持安静克制：启动或日常无异常事件优先静默结束（调用 end_turn_silent），不主动打扰。",
            "仅在发现明确异常、需要主人确认，或主人直接找你对话时再开口回复。",
        ),
        "learn_only": (
            "自主模式下仅在后台观察与沉淀经验，不主动发送打扰消息；主人直接对话时正常响应。",
        ),
        "off": (
            "仅在主人直接呼叫或提问时响应，不在后台主动发消息。",
        ),
    },
    "en": {
        "active": (
            "When meeting your owner for the first time (no prior conversation yet), greet them proactively in your own voice; use any name or details already in USER.md without re-asking them.",
            "Keep the icebreaker natural and brief rather than a numbered questionnaire: learn what they do and what they want to use you for (specific projects, daily tasks, or casual chat), then follow up naturally and save key facts to memory.",
            "When a project is connected or notable changes occur, inspect proactively within the place's permission mode and report clear findings.",
        ),
        "quiet": (
            "Stay quiet during routine startup or background observations (end silently with end_turn_silent) instead of interrupting.",
            "Speak up only when something breaks, owner confirmation is needed, or the owner messages you directly.",
        ),
        "learn_only": (
            "Observe and learn in the background without unsolicited messages; respond normally whenever the owner talks to you.",
        ),
        "off": (
            "Respond only when directly addressed by the owner; do not initiate background messages.",
        ),
    },
}

_PROACTIVE_LOOKUP: dict[str, tuple[str, str, bool]] = {}
for _lang, _modes in _PROACTIVE_TRAIT_LINES.items():
    for _mode_id, _line in _modes.items():
        _PROACTIVE_LOOKUP[_line] = (_mode_id, _lang, False)
for _lang, _modes in _LEGACY_PROACTIVE_LINES.items():
    for _mode_id, _lines in _modes.items():
        for _line in _lines:
            _PROACTIVE_LOOKUP.setdefault(_line, (_mode_id, _lang, True))

_STYLE_LOOKUP: dict[str, tuple[str, str]] = {
    _line: (_style_id, _lang)
    for _lang, _styles in _STYLE_LINES.items()
    for _style_id, _line in _styles.items()
}

_CHAR_LOOKUP: dict[str, tuple[str, str, str]] = {
    _line: (_char_id, _val, _lang)
    for _lang, _chars in _CHAR_LINES.items()
    for _char_id, _opts in _chars.items()
    for _val, _line in _opts.items()
}

_TRAIT_LOOKUP: dict[str, tuple[str, str]] = {
    _line: (_trait_id, _lang)
    for _lang, _traits in _TRAIT_LINES.items()
    for _trait_id, _line in _traits.items()
}

_SOUL_HEADING_RE = re.compile(r"^#\s*soul\s*$", re.IGNORECASE)
_INTRO_ZH_RE = re.compile(r"^你是\s+(.+?)。$")
_INTRO_EN_RE = re.compile(r"^You are\s+(.+?)\.$")
_BULLET_RE = re.compile(r"^[-*]\s+(.+)$")


def _fallback_proactive_mode(current_proactive: str | None) -> str:
    raw = str(current_proactive or "").strip().lower()
    if raw == "off":
        return "off"
    if raw == "learn_only":
        return "learn_only"
    return "active"


def _strip_soul_shell(text: str) -> str:
    """Strip HTML comments and an optional leading `# Soul` heading from SOUL.md."""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    no_comments = re.sub(r"<!--.*?-->", "", normalized, flags=re.S)
    lines = no_comments.split("\n")
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx < len(lines) and _SOUL_HEADING_RE.fullmatch(lines[idx].strip()):
        idx += 1
    return "\n".join(lines[idx:]).strip()


def _resolve_lang(lang: str | None, *, default: str = "zh") -> str:
    """Resolve preset language to 'zh' or 'en', matching community-locale English fallback."""
    raw = str(lang or "").strip().lower()
    if not raw:
        return default
    return "zh" if raw.startswith("zh") else "en"


def parse_soul(
    text: str,
    *,
    current_proactive: str | None = None,
    lang: str | None = None,
) -> dict[str, Any]:
    """Inspect a SOUL.md file and detect whether it contains wizard-generated standard lines.

    Statuses:
    - `empty`: blank or template-only (`# Soul` + comment); directly editable with defaults.
    - `standard`: every content line matches our generated standard lines; lossless edit.
    - `mixed`: generated standard lines detected alongside extra custom lines (custom lines
      are kept separate so direct edits preserve them verbatim).
    - `custom`: no standard generated lines detected; caller should offer raw edit or an
      explicit double-checked normalization flow.
    """
    fallback_lang = _resolve_lang(lang, default="zh")
    fallback_pro = _fallback_proactive_mode(current_proactive)
    body_text = _strip_soul_shell(text)

    if not body_text:
        return {
            "status": "empty",
            "detected": True,
            "needs_normalize": False,
            "has_custom_lines": False,
            "legacy": False,
            "lang": fallback_lang,
            "detected_name": "",
            "spec": {
                "proactive_mode": fallback_pro,
                "base_style": DEFAULT_SPEC["base_style"],
                "characteristics": dict(DEFAULT_SPEC["characteristics"]),
                "traits": [],
            },
            "matched_lines": [],
            "custom_lines": [],
            "custom_text": "",
            "body_text": "",
        }

    intro_name = ""
    intro_lang = ""
    proactive_mode: str | None = None
    base_style: str | None = None
    # Start all characteristics at "default" so an omitted emoji line round-trips as "default"
    # rather than silently flipping back to DEFAULT_SPEC["characteristics"]["emoji"] == "less".
    characteristics: dict[str, str] = {c["id"]: "default" for c in CHARACTERISTICS}
    seen_chars: set[str] = set()
    traits: list[str] = []
    lang_votes = {"zh": 0, "en": 0}
    matched_lines: list[str] = []
    custom_raw_chunks: list[str] = []
    custom_lines: list[str] = []
    legacy = False
    matched_option_count = 0

    for raw_line in body_text.split("\n"):
        stripped = raw_line.strip()
        if not stripped:
            if custom_raw_chunks and custom_raw_chunks[-1] != "":
                custom_raw_chunks.append("")
            continue

        if not intro_name and not matched_lines and not custom_lines:
            m_zh = _INTRO_ZH_RE.fullmatch(stripped)
            if m_zh and m_zh.group(1).strip():
                intro_name = m_zh.group(1).strip()
                intro_lang = "zh"
                matched_lines.append(stripped)
                continue
            m_en = _INTRO_EN_RE.fullmatch(stripped)
            if m_en and m_en.group(1).strip():
                intro_name = m_en.group(1).strip()
                intro_lang = "en"
                matched_lines.append(stripped)
                continue

        m_bul = _BULLET_RE.match(stripped)
        if m_bul:
            bullet_body = m_bul.group(1).strip()
            hit_pro = _PROACTIVE_LOOKUP.get(bullet_body)
            if hit_pro is not None:
                mode_id, line_lang, is_legacy = hit_pro
                if proactive_mode is None or proactive_mode == mode_id:
                    proactive_mode = mode_id
                    lang_votes[line_lang] += 1
                    legacy = legacy or is_legacy
                    matched_lines.append(stripped)
                    matched_option_count += 1
                    continue

            hit_style = _STYLE_LOOKUP.get(bullet_body)
            if hit_style is not None:
                style_id, line_lang = hit_style
                if base_style is None or base_style == style_id:
                    base_style = style_id
                    lang_votes[line_lang] += 1
                    matched_lines.append(stripped)
                    matched_option_count += 1
                    continue

            hit_char = _CHAR_LOOKUP.get(bullet_body)
            if hit_char is not None:
                char_id, char_val, line_lang = hit_char
                if char_id not in seen_chars or characteristics[char_id] == char_val:
                    seen_chars.add(char_id)
                    characteristics[char_id] = char_val
                    lang_votes[line_lang] += 1
                    matched_lines.append(stripped)
                    matched_option_count += 1
                    continue

            hit_trait = _TRAIT_LOOKUP.get(bullet_body)
            if hit_trait is not None:
                trait_id, line_lang = hit_trait
                if trait_id in traits or len(traits) < MAX_TRAIT_TAGS:
                    if trait_id not in traits:
                        traits.append(trait_id)
                    lang_votes[line_lang] += 1
                    matched_lines.append(stripped)
                    matched_option_count += 1
                    continue

        custom_lines.append(stripped)
        custom_raw_chunks.append(raw_line.rstrip())

    # Require at least one recognized option bullet; an arbitrary "You are ..." sentence with
    # no generated bullets is custom persona prose, not a wizard-generated SOUL.md.
    if matched_option_count == 0:
        all_custom = [ln.strip() for ln in body_text.split("\n") if ln.strip()]
        return {
            "status": "custom",
            "detected": False,
            "needs_normalize": True,
            "has_custom_lines": True,
            "legacy": False,
            "lang": fallback_lang,
            "detected_name": "",
            "spec": {
                "proactive_mode": fallback_pro,
                "base_style": DEFAULT_SPEC["base_style"],
                "characteristics": dict(DEFAULT_SPEC["characteristics"]),
                "traits": [],
            },
            "matched_lines": [],
            "custom_lines": all_custom,
            "custom_text": body_text,
            "body_text": body_text,
        }

    if intro_lang:
        lang_votes[intro_lang] += 1
    if lang_votes["zh"] > lang_votes["en"]:
        detected_lang = "zh"
    elif lang_votes["en"] > lang_votes["zh"]:
        detected_lang = "en"
    else:
        detected_lang = fallback_lang

    while custom_raw_chunks and custom_raw_chunks[-1] == "":
        custom_raw_chunks.pop()
    custom_text = "\n".join(custom_raw_chunks).strip()
    status = "mixed" if custom_lines else "standard"
    return {
        "status": status,
        "detected": True,
        "needs_normalize": False,
        "has_custom_lines": bool(custom_lines),
        "legacy": legacy,
        "lang": detected_lang,
        "detected_name": intro_name,
        "spec": {
            "proactive_mode": proactive_mode or fallback_pro,
            "base_style": base_style or "default",
            "characteristics": characteristics,
            "traits": traits,
        },
        "matched_lines": matched_lines,
        "custom_lines": custom_lines,
        "custom_text": custom_text,
        "body_text": body_text,
    }


def synthesize_soul(
    spec: dict[str, Any] | None,
    *,
    name: str = "",
    lang: str = "zh",
    extra_text: str = "",
    extra_lines: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Generate a pure-trait SOUL.md draft from structured wizard choices (personality,
    disposition, and voice only — zero procedural scripts or tool/runtime instructions).
    Optional `extra_text` / `extra_lines` are preserved verbatim below the generated lines."""
    lang = _resolve_lang(lang, default="zh")
    cfg = {**DEFAULT_SPEC, **(spec or {})}
    proactive_mode = str(cfg.get("proactive_mode") or "active")
    base_style = str(cfg.get("base_style") or "default")
    chars = {**DEFAULT_SPEC["characteristics"], **(cfg.get("characteristics") or {})}
    traits = [str(t) for t in (cfg.get("traits") or ()) if str(t) in TRAIT_TAG_IDS][:MAX_TRAIT_TAGS]

    lines: list[str] = []
    if name.strip():
        lines.append(f"你是 {name.strip()}。" if lang == "zh" else f"You are {name.strip()}.")

    # 1. Disposition / initiative trait (pure personality, zero procedural scripts)
    disp = _PROACTIVE_TRAIT_LINES[lang].get(proactive_mode) or _PROACTIVE_TRAIT_LINES[lang]["off"]
    lines.append(f"- {disp}")

    # 2. Base style
    if base_style in _STYLE_LINES[lang]:
        lines.append(f"- {_STYLE_LINES[lang][base_style]}")

    # 3. Characteristics (only emit non-default overrides, plus explicit emoji preference)
    for key in ("warmth", "length", "pushback", "emoji"):
        val = str(chars.get(key) or "default")
        text = (_CHAR_LINES[lang].get(key) or {}).get(val)
        if text:
            lines.append(f"- {text}")

    # 4. Selected trait tags
    for tid in traits:
        text = _TRAIT_LINES[lang].get(tid)
        if text:
            lines.append(f"- {text}")

    core = "\n".join(lines).strip()
    preserved = str(extra_text or "").replace("\r\n", "\n").strip()
    if not preserved and extra_lines:
        preserved = "\n".join(str(ln).rstrip() for ln in extra_lines if str(ln).strip()).strip()
    if preserved:
        return f"{core}\n\n{preserved}" if core else preserved
    return core


def catalog_payload(root: Path | None = None) -> dict[str, Any]:
    """Full SSOT catalog returned by `GET /api/agent/presets` for Web App & CLI/TUI."""
    from harness_agent.memory import state

    used_presets: list[str] = []
    for ident_id in state.identities(root):
        try:
            used_presets.append(state.Identity(ident_id, root=root, create=False).avatar_preset)
        except Exception:
            continue
    owner = read_owner_profile(root)
    return {
        "avatars": list(AVATAR_PRESETS),
        "suggested_avatar": pick_next_avatar_preset(used_presets),
        "proactive_modes": list(PROACTIVE_MODES),
        "base_styles": list(BASE_STYLES),
        "characteristics": list(CHARACTERISTICS),
        "trait_tags": list(TRAIT_TAGS),
        "max_trait_tags": MAX_TRAIT_TAGS,
        "defaults": {
            **DEFAULT_SPEC,
            "owner_name": str(owner.get("owner_name") or ""),
        },
    }
