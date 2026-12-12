"""First-turn automatic conversation title generation with clean fallback.

Rules:
- Generates a concise title in the conversation's own language (3-7 words / <= 48 chars).
- For built-in HTTP providers (`BUILT_IN`: openrouter, openai_chat, openai_responses), runs a dedicated one-shot
  lightweight non-thinking `ChatModel` call and charges token usage to the identity's spending
  account. Never borrows the shared chat model instance and never spawns external-agent/ACP
  sessions for titling.
- Falls back deterministically to cleaned truncation stripping quotes, markdown syntax, and
  conversational filler prefixes. Never raises on model or parsing failures.
"""
from __future__ import annotations

import re

MAX_TITLE_LEN = 48
TITLE_MAX_OUTPUT_TOKENS = 256
TITLE_REASONING_RETRY_MAX_OUTPUT_TOKENS = 1024

INLINE_TITLE_OPEN = "<chat_title>"
INLINE_TITLE_CLOSE = "</chat_title>"
_INLINE_TITLE_MAX_UNCLOSED = 160
_INLINE_TITLE_RE = re.compile(
    r"^\s*<chat_title>(.*?)</chat_title>(?:[ \t]*\r?\n+|[ \t]+)?",
    re.IGNORECASE | re.DOTALL,
)
_INLINE_TITLE_REFUSAL_RE = re.compile(
    r"^(?:i\s+(?:cannot|can't|am unable to|only)\b|sorry\b|抱歉|无法生成)",
    re.IGNORECASE,
)
_CHAT_TITLE_OPEN_RE = re.compile(r"^\s*<chat_title(?:\s[^>]*)?>", re.IGNORECASE)
_CHAT_TITLE_TAG_RE = re.compile(r"</?chat_title(?:\s[^>]*)?>", re.IGNORECASE)
_CHAT_TITLE_TRUNCATED_CLOSE_RE = re.compile(
    r"</(?:c(?:h(?:a(?:t(?:_(?:t(?:i(?:t(?:l(?:e)?)?)?)?)?)?)?)?)?)?(?:\s*(?:\.{2,}|…))?\s*$",
    re.IGNORECASE,
)
_CHAT_TITLE_TRUNCATED_OPEN_RE = re.compile(
    r"^\s*<(?:c(?:h(?:a(?:t(?:_(?:t(?:i(?:t(?:l(?:e)?)?)?)?)?)?)?)?)?)?(?:\s*(?:\.{2,}|…))?\s*$",
    re.IGNORECASE,
)

INLINE_TITLE_PROMPT = (
    "This chat does not have a summary title yet. Start this response with a single leading "
    "<chat_title>concise 3-7 word title in the user's language</chat_title> tag "
    "(max 48 characters, plain text, no quotes or trailing punctuation; stripped before display), "
    "immediately followed on the next line by your normal plain-text reply or <python> block."
)

INLINE_TITLE_PROMPT_NATIVE = (
    "This chat does not have a summary title yet. Start this response with a single leading "
    "<chat_title>concise 3-7 word title in the user's language</chat_title> tag "
    "(max 48 characters, plain text, no quotes or trailing punctuation; stripped before display), "
    "immediately followed on the next line by your normal reply."
)

_QUOTE_CHARS = "\"'\u201c\u201d\u2018\u2019\u300c\u300d\u300e\u300f`*"
_TITLE_PREFIX_RE = re.compile(r"^(?:title|标题|主题|conversation title)\s*[:：-]\s*", re.IGNORECASE)
_MD_PREFIX_RE = re.compile(r"^(?:#+\s*|[-*+>]\s+|\d+[.)]\s+)+")
_EN_FILLER_RE = re.compile(
    r"^(?:(?:hi|hello|hey)[,!.\s]+)?(?:(?:please|can you|could you|would you|will you|"
    r"help me(?: to)?|i want(?: to)?|i need(?: to)?|i'd like(?: to)?|let's)\s+)+",
    re.IGNORECASE,
)
_ZH_FILLER_RE = re.compile(r"^(?:你好[，,！!。\s]*|嗨[，,！!\s]*)?(?:请帮我|请你帮我|麻烦帮我|帮我|请问|请你|请|麻烦)+")

_TITLE_SYSTEM = (
    "Generate a concise conversation title (3 to 7 words, max 48 characters) in the EXACT "
    "same language as the user's message. Output ONLY the plain title text with no quotes, "
    "no markdown, no prefix, and no trailing period."
)


def _strip_quotes(text: str) -> str:
    s = text.strip()
    while len(s) >= 2 and ((s[0] in _QUOTE_CHARS and s[-1] in _QUOTE_CHARS) or (s[0] == "《" and s[-1] == "》")):
        s = s[1:-1].strip()
    return s.strip(_QUOTE_CHARS).strip()


def is_title_refusal(text: str) -> bool:
    """Return True when cleaned title text looks like a model refusal rather than a title."""
    return bool(text and _INLINE_TITLE_REFUSAL_RE.match(text.strip()))


def _strip_chat_title_tags(raw: str) -> str:
    """Unwrap/strip `<chat_title>` markup, including nested, unclosed, stray, and truncated tags."""
    s = str(raw or "").strip()
    if not s:
        return ""
    open_m = _CHAT_TITLE_OPEN_RE.match(s)
    if open_m:
        depth = 1
        for tok in _CHAT_TITLE_TAG_RE.finditer(s, open_m.end()):
            if tok.group(0).startswith("</"):
                depth -= 1
                if depth == 0:
                    s = s[open_m.end() : tok.start()]
                    break
            else:
                depth += 1
    s = _CHAT_TITLE_TAG_RE.sub("", s)
    s = _CHAT_TITLE_TRUNCATED_CLOSE_RE.sub("", s)
    if _CHAT_TITLE_TRUNCATED_OPEN_RE.match(s):
        return ""
    return s.strip()


def _strip_leading_chat_title_wrapper(text: str) -> str:
    """Strip a leading `<chat_title>` wrapper from raw assistant text without altering mid-text mentions."""
    s = text.strip()
    if not s:
        return ""
    open_m = _CHAT_TITLE_OPEN_RE.match(s)
    if open_m:
        depth = 1
        for tok in _CHAT_TITLE_TAG_RE.finditer(s, open_m.end()):
            if tok.group(0).startswith("</"):
                depth -= 1
                if depth == 0:
                    inner = _strip_chat_title_tags(s[open_m.end() : tok.start()])
                    if inner and not is_title_refusal(inner):
                        return inner
                    return s[tok.end() :].strip()
            else:
                depth += 1
        return _strip_chat_title_tags(s[open_m.end() :])
    if _CHAT_TITLE_TRUNCATED_OPEN_RE.match(s):
        return ""
    return s


def clean_title(raw: str, max_len: int = MAX_TITLE_LEN) -> str:
    """Clean a raw model-generated title into a single crisp line."""
    text = _strip_chat_title_tags(raw)
    if not text:
        return ""
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    first_line = _CHAT_TITLE_TRUNCATED_CLOSE_RE.sub("", first_line).strip()
    first_line = _TITLE_PREFIX_RE.sub("", first_line)
    first_line = _MD_PREFIX_RE.sub("", first_line)
    first_line = " ".join(first_line.split()).rstrip(".。:：;；")
    first_line = _strip_quotes(first_line).rstrip(".。:：;；")
    if not first_line or is_title_refusal(first_line):
        return ""
    if len(first_line) > max_len:
        cut = first_line[: max_len - 1].rstrip()
        if " " in cut and cut.rfind(" ") >= max_len // 2:
            cut = cut[: cut.rfind(" ")].rstrip()
        first_line = cut + "…"
    return first_line


def fallback_title(seed_text: str, max_len: int = MAX_TITLE_LEN) -> str:
    """Deterministic fallback title: strip quotes, markdown, and filler prefixes, then truncate cleanly."""
    text = _strip_leading_chat_title_wrapper(str(seed_text or ""))
    if not text:
        return ""
    line = ""
    for raw_line in text.splitlines():
        cand = raw_line.strip()
        if not cand or cand.startswith("```"):
            continue
        line = cand
        break
    if not line:
        return ""
    line = _MD_PREFIX_RE.sub("", line)
    line = _strip_quotes(line)
    for pattern in (_ZH_FILLER_RE, _EN_FILLER_RE):
        stripped = pattern.sub("", line).strip(" ,，:：-—")
        if len(stripped) >= 3:
            line = stripped
    line = _strip_quotes(line)
    line = " ".join(line.split())
    if not line:
        return ""
    if len(line) > max_len:
        cut = line[: max_len - 1].rstrip()
        if " " in cut and cut.rfind(" ") >= max_len // 2:
            cut = cut[: cut.rfind(" ")].rstrip()
        line = cut + "…"
    return line


def build_title_model_config(config: dict | None) -> dict | None:
    """Return a lightweight one-shot `ChatModel` config for built-in HTTP providers.

    Disables reasoning via `reasoning_effort='none'` when the backend/endpoint supports it
    (OpenRouter and thinking-switch providers) and keeps a safe output token budget so
    reasoning-by-default models never burn all tokens on hidden thinking.
    Returns `None` for non-HTTP / external-agent / ACP backends so titling never spawns an
    extra external agent session.
    """
    from harness.sdk import BUILT_IN, effort_levels

    if not isinstance(config, dict) or not config.get("model"):
        return None
    backend = config.get("backend", "openrouter")
    if backend not in BUILT_IN:
        return None
    levels = effort_levels(backend, config.get("base_url"), str(config.get("model") or ""))
    effort = "none" if (backend == "openrouter" or "none" in levels) else None
    return {
        **config,
        "max_output_tokens": TITLE_MAX_OUTPUT_TOKENS,
        "reasoning_effort": effort,
        "stream": False,
        "retries": 0,
        "retry_seconds": None,
        "timeout_seconds": 15.0,
    }


def complete_title_from_config(
    config: dict | None,
    seed_text: str,
    *,
    account=None,
    chat: str = "main",
    transport=None,
) -> str | None:
    """Run a dedicated one-shot `ChatModel` call and charge token usage.

    If a reasoning-mandatory model rejects disabling reasoning or spends the initial token
    budget solely on reasoning (yielding empty content), retries once with provider-default
    reasoning and a larger output budget.
    """
    from harness.sdk import ChatModel

    title_cfg = build_title_model_config(config)
    if title_cfg is None:
        return None
    snippet = str(seed_text or "").strip()[:600]
    if not snippet:
        return None

    def _run_once(cfg: dict) -> tuple[str | None, bool]:
        try:
            one_shot = ChatModel(cfg, transport=transport)
        except Exception:
            return None, False
        try:
            reply = one_shot.complete(_TITLE_SYSTEM, [{"role": "user", "content": snippet}])
            if account is not None and callable(getattr(account, "charge", None)):
                account.charge(
                    one_shot,
                    {**(reply.usage or {}), "seconds": getattr(reply, "seconds", None)},
                    {"kind": "chat", "id": chat, "whose": "owner"},
                )
            text = getattr(reply, "text", None)
            if isinstance(text, str) and text.strip():
                return text, False
            return None, True
        except Exception:
            return None, True
        finally:
            one_shot.close()

    text, should_retry = _run_once(title_cfg)
    if text is not None:
        return text
    if should_retry:
        retry_cfg = {
            **title_cfg,
            "reasoning_effort": None,
            "max_output_tokens": TITLE_REASONING_RETRY_MAX_OUTPUT_TOKENS,
        }
        retry_text, _ = _run_once(retry_cfg)
        return retry_text
    return None


def generate_title_with_source(
    seed_text: str, *, model_complete=None, max_len: int = MAX_TITLE_LEN
) -> tuple[str, bool]:
    """Generate a concise title and return `(title, is_fallback)`."""
    snippet = str(seed_text or "").strip()
    if not snippet:
        return "", False
    if callable(model_complete):
        try:
            raw = model_complete(snippet)
            cleaned = clean_title(raw or "", max_len=max_len)
            if cleaned:
                return cleaned, False
        except Exception:
            pass
    return fallback_title(snippet, max_len=max_len), True


def generate_title(seed_text: str, *, model_complete=None, max_len: int = MAX_TITLE_LEN) -> str:
    """Generate a concise title via `model_complete(seed_text)` when given, falling back cleanly."""
    title, _ = generate_title_with_source(seed_text, model_complete=model_complete, max_len=max_len)
    return title


def extract_inline_title(text: str, *, max_len: int = MAX_TITLE_LEN) -> tuple[str | None, str]:
    """Extract and strip a leading `<chat_title>...</chat_title>` tag from model output.

    Returns `(cleaned_title_or_none, remaining_text)`. Never mutates text that does not begin
    with `<chat_title>`.
    """
    raw = str(text or "")
    if not raw:
        return None, ""
    match = _INLINE_TITLE_RE.match(raw)
    if not match:
        return None, raw
    cleaned = clean_title(match.group(1), max_len=max_len)
    return (cleaned or None), raw[match.end():]


def strip_inline_title_stream(raw: str, *, max_len: int = MAX_TITLE_LEN) -> tuple[str | None, str, bool]:
    """Incremental streaming filter for an optional leading `<chat_title>...</chat_title>`.

    Returns `(extracted_title, visible_body, holding)`:
    - Non-tag replies pass through immediately with zero buffering (`holding=False`).
    - Partial `<chat_title...` prefixes or open tags hold briefly until `</chat_title>` arrives.
    - Once closed, returns the cleaned title and stripped body immediately.
    - Unclosed malformed tags exceeding `_INLINE_TITLE_MAX_UNCLOSED` chars or containing a blank
      line release immediately so streaming never stalls.
    """
    text = str(raw or "")
    if not text:
        return None, "", False
    if _INLINE_TITLE_RE.match(text):
        title, rest = extract_inline_title(text, max_len=max_len)
        return title, rest, False
    stripped = text.lstrip()
    if not stripped:
        return None, "", True
    low = stripped.lower()
    if INLINE_TITLE_OPEN.startswith(low):
        return None, "", True
    if low.startswith(INLINE_TITLE_OPEN):
        if len(stripped) > _INLINE_TITLE_MAX_UNCLOSED or "\n\n" in stripped:
            return None, text, False
        return None, "", True
    return None, text, False
