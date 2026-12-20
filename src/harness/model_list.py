"""The editable model list shared by the assistant's frontends.

An entry may say whether its model reads images (`images`: true or false). The provider's
catalog gives it where it says (providers.catalog); the user may change it in the list.
Without it the model is taken to read them. A model that reads none is sent none
(runtime/task/run.py): it works from the state and what the environment's calls return as
text, and a view it looks at is described by the vision model when one is set
(the setting model.vision)."""

import json
import os
import re

from . import providers, settings
from .core import atomic_read_text, atomic_write, sha256
from .core.procs import file_lock
from harness.runtime.decision.model import valid_effort

_LEGACY_PARAM_MODEL = re.compile(r"^([^\[\]]+)\[([^\[\]]*=[^\[\]]*)\]$")
_CONTEXT_BRACKET_SUFFIX = re.compile(r"\[\d+(?:\.\d+)?[km]\]$", re.IGNORECASE)
_CONTEXT_WINDOW_TOKEN = re.compile(r"(?:\[|\bcontext=)(\d+(?:\.\d+)?)([km])(?:\]|,|\b)", re.IGNORECASE)
_CONTEXT_LABEL_SUFFIX = re.compile(
    r"\s*(?:\(\s*\d+(?:\.\d+)?\s*[km](?:\s+context)?\s*\)|\[\d+(?:\.\d+)?[km]\]|\b\d+(?:\.\d+)?[km]\s+context\b)\s*$",
    re.IGNORECASE,
)


def infer_context_window(model: str) -> int | None:
    """Parse an explicit context-window suffix from a model ID (e.g. ``[1m]``, ``[256k]``,
    ``context=256k``). Returns None when no explicit size is encoded."""
    match = _CONTEXT_WINDOW_TOKEN.search(str(model or "").strip())
    if not match:
        return None
    amount = float(match.group(1))
    unit = match.group(2).lower()
    size = int(round(amount * (1_000_000 if unit == "m" else 1_000)))
    return size if size >= 1000 else None
_GATEWAY_PREFIX = re.compile(r"^(?:[^/]+/)+")
_DATE_TOKEN = re.compile(r"^20\d{6}$")


def _canonical_model_tokens(text: str) -> tuple[str, ...]:
    """Canonical lowercase alphanumeric tokens for matching an ACP model ID against an
    option's value or display name across session/new vs session/resume aliases (e.g.
    ``claude-fable-5-2[1m]`` <-> ``{"value": "fable", "name": "Fable 5.2"}``)."""
    cleaned = _GATEWAY_PREFIX.sub("", str(text or "").strip())
    while True:
        updated = _CONTEXT_LABEL_SUFFIX.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    tokens = [tok for tok in re.findall(r"[a-z0-9]+", cleaned.lower()) if tok]
    if len(tokens) > 1 and tokens[0] == "claude":
        tokens = tokens[1:]
    if len(tokens) > 1 and _DATE_TOKEN.fullmatch(tokens[-1]):
        tokens = tokens[:-1]
    return tuple(tokens)


def resolve_acp_model_choice(wanted: str, choices: list[dict] | None) -> str | None:
    """Resolve a requested ACP model ID against the currently offered model rows.

    Handles exact matches, context-window bracket suffix variations (e.g. ``[1m]``), and
    unique alias/display-name matches when an ACP adapter exposes a concrete versioned ID
    on ``session/new`` (e.g. ``claude-fable-5-2[1m]``) but a family alias with the same
    display name on ``session/resume`` (e.g. ``{"value": "fable", "name": "Fable 5.2"}``).
    Returns the offered option value/id when unambiguous, or None if no unique match exists.
    """
    target = str(wanted or "").strip()
    if not target or not choices:
        return None
    rows: list[tuple[str, str]] = []
    for row in choices:
        if not isinstance(row, dict):
            continue
        val = row.get("value") if isinstance(row.get("value"), str) else row.get("id")
        if not isinstance(val, str) or not val:
            continue
        rows.append((val, str(row.get("name") or "")))
    if not rows:
        return None

    for val, _ in rows:
        if val == target:
            return val

    target_bare = _CONTEXT_BRACKET_SUFFIX.sub("", target).strip()
    if target_bare:
        bare_matches = [val for val, _ in rows if _CONTEXT_BRACKET_SUFFIX.sub("", val).strip() == target_bare]
        if len(bare_matches) == 1:
            return bare_matches[0]

    target_tokens = _canonical_model_tokens(target)
    if target_tokens:
        token_matches = [
            val
            for val, name in rows
            if val != "default"
            and (
                _canonical_model_tokens(val) == target_tokens
                or (name and _canonical_model_tokens(name) == target_tokens)
            )
        ]
        if len(token_matches) == 1:
            return token_matches[0]

    return None


def parse_legacy_cursor_model(model: str) -> tuple[str, str | None, dict[str, str]] | None:
    """Split a legacy bracket-encoded Cursor variant ID such as
    ``grok-4.7[context=256k,reasoning_effort=high,fast=true]`` into
    ``(base_model, effort, model_options)``. Returns None for ordinary IDs
    (including non-key/value suffixes such as ``claude-fable-5-2[1m]``)."""
    match = _LEGACY_PARAM_MODEL.fullmatch(str(model or "").strip())
    if not match:
        return None
    base = match.group(1).strip()
    if not base:
        return None
    effort = None
    opts: dict[str, str] = {}
    for part in match.group(2).split(","):
        if "=" not in part:
            continue
        k, v = (seg.strip() for seg in part.split("=", 1))
        if not k or not v:
            continue
        if k in ("reasoning_effort", "effort", "thought_level"):
            effort = v
        else:
            opts[k] = v
    return base, effort, opts


def normalize_options(raw) -> list[dict]:
    """Validate and normalize ACP model configuration option descriptors (non-mode/model/thought_level)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("options must be a list of option descriptors")
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("each option descriptor must be an object")
        oid = str(item.get("id") or "").strip()
        if not oid or oid in seen:
            continue
        choices_raw = item.get("options") or []
        if not isinstance(choices_raw, list):
            raise ValueError(f"option {oid!r} choices must be a list")
        choices = []
        seen_vals: set[str] = set()
        for ch in choices_raw:
            if not isinstance(ch, dict):
                continue
            val = ch.get("value")
            if not isinstance(val, str) or not val or val in seen_vals:
                continue
            seen_vals.add(val)
            entry_ch = {"value": val, "name": str(ch.get("name") or val).strip() or val}
            if ch.get("description"):
                entry_ch["description"] = str(ch["description"])
            choices.append(entry_ch)
        if not choices:
            continue
        seen.add(oid)
        default = item.get("default")
        if default is not None and not isinstance(default, str):
            default = str(default)
        row = {
            "id": oid,
            "name": str(item.get("name") or oid).strip() or oid,
            "category": str(item.get("category") or "model_config"),
            "type": str(item.get("type") or "select"),
            "options": choices,
            **({"default": default} if default else {}),
            **({"description": str(item["description"])} if item.get("description") else {}),
        }
        out.append(row)
    return out


def validate_model_options(model_entry: dict | None, given) -> dict[str, str]:
    """Validate chat/request ``model_options`` ({config_id: value}) against ``model_entry['options']``.
    Empty/None/default values are omitted; returns a clean string dict."""
    if not given:
        return {}
    if not isinstance(given, dict):
        raise ValueError("model_options must be an object of option id -> value")
    declared = {opt["id"]: opt for opt in ((model_entry or {}).get("options") or ()) if isinstance(opt, dict) and opt.get("id")}
    clean: dict[str, str] = {}
    for raw_k, raw_v in given.items():
        if raw_v is None or raw_v == "" or raw_v == "default":
            continue
        k = str(raw_k).strip()
        v = str(raw_v).strip()
        if not k or not v:
            continue
        if declared:
            opt = declared.get(k)
            if opt is None:
                raise ValueError(f"{(model_entry or {}).get('name') or 'this model'} has no option {k!r}")
            allowed = [ch["value"] for ch in opt.get("options") or () if isinstance(ch, dict) and ch.get("value")]
            if allowed and v not in allowed:
                raise ValueError(f"{opt.get('name') or k} does not accept {v!r}; choices are {', '.join(allowed)}")
        clean[k] = v
    return clean


def filter_model_options(model_entry: dict | None, given) -> dict[str, str]:
    """Filter ``given`` ({config_id: value}) against ``model_entry['options']``.
    Unlike ``validate_model_options``, unknown or unsupported option keys/values are
    silently dropped so inherited defaults never break when switching models."""
    if not given or not isinstance(given, dict):
        return {}
    declared = {
        opt["id"]: opt
        for opt in ((model_entry or {}).get("options") or ())
        if isinstance(opt, dict) and opt.get("id")
    }
    if not declared:
        return {}
    clean: dict[str, str] = {}
    for raw_k, raw_v in given.items():
        if raw_v is None or raw_v == "" or raw_v == "default":
            continue
        k = str(raw_k).strip()
        v = str(raw_v).strip()
        if not k or not v:
            continue
        opt = declared.get(k)
        if opt is None:
            continue
        allowed = [ch["value"] for ch in opt.get("options") or () if isinstance(ch, dict) and ch.get("value")]
        if allowed and v not in allowed:
            continue
        clean[k] = v
    return clean


class SelectionError(ValueError):
    """The selected route is unavailable; management can open without starting a new task."""


def entry(raw):
    provider = raw.get("provider")
    model = str(raw.get("model") or "").strip()
    if isinstance(provider, str) and provider in providers.PROVIDERS:
        route = providers.check(raw)
    elif isinstance(provider, str) and provider.startswith(("acp:", "terminal:", "cloud:")):
        if provider.startswith("cloud:") and (model or raw.get("efforts")):
            raise ValueError("choose the cloud adapter's configured model")
        if provider.startswith("acp:") and not model:
            raise ValueError("choose the adapter's model")
        route = {"provider": provider, "model": model, "base_url": None}
    else:
        raise ValueError("choose a model provider")
    efforts = raw.get("efforts", [])
    enabled = raw.get("enabled", True)
    if not isinstance(efforts, list) or any(not level or not valid_effort(level) for level in efforts):
        raise ValueError("efforts must be a list of provider option IDs")
    if type(enabled) is not bool:
        raise ValueError("enabled must be true or false")
    images = raw.get("images")
    if images is not None and type(images) is not bool:
        raise ValueError("images must be true or false (whether the model reads images)")
    stream = raw.get("stream")
    if stream is not None and type(stream) is not bool:
        raise ValueError("stream must be true or false (whether the model streams replies over SSE)")
    prices = raw.get("prices")
    if prices is not None:
        from .spending import check_prices

        prices = check_prices(prices)
    context_window = raw.get("context_window")
    if context_window is not None:
        if isinstance(context_window, bool) or not isinstance(context_window, (int, float)) or int(context_window) <= 0:
            raise ValueError("context_window must be a positive integer")
        context_window = int(context_window)
    options = normalize_options(raw.get("options"))
    raw_labels = raw.get("effort_labels")
    effort_labels = (
        {str(k): str(v) for k, v in raw_labels.items() if isinstance(k, str) and isinstance(v, str) and k and v}
        if isinstance(raw_labels, dict) else {}
    )
    efforts = list(dict.fromkeys(efforts))
    effort_default = raw.get("effort_default")
    if effort_default is not None and (
        not isinstance(effort_default, str)
        or not valid_effort(effort_default)
        or (efforts and effort_default not in efforts)
    ):
        effort_default = None
    return {**route, "id": sha256(route), "name": str(raw.get("name") or model or provider),
            "enabled": enabled, "efforts": efforts,
            **({"effort_default": effort_default} if effort_default else {}),
            **({"effort_labels": effort_labels} if effort_labels else {}),
            **({"options": options} if options else {}),
            **({"images": images} if images is not None else {}),
            **({"stream": stream} if stream is not None else {}),
            **({"prices": prices} if prices is not None else {}),
            **({"context_window": context_window} if context_window is not None else {})}


def reads_images(directory, choice: dict) -> bool:
    """Whether the model of `choice` ({provider, model, base_url}) reads images, as its
    entry of the list says; True without an entry or without the flag."""
    for row in models(directory):
        if all(row.get(key) == choice.get(key) for key in ("provider", "model", "base_url")):
            return row.get("images") is not False
    return True


def _read(path):
    if path.exists():
        try:
            raw = json.loads(atomic_read_text(path, encoding="utf-8-sig"))
            if not isinstance(raw, list) or any(not isinstance(row, dict) for row in raw):
                raise ValueError("expected an array of model entries")
            rows = [entry(row) for row in raw]
            if len({row["id"] for row in rows}) != len(rows):
                raise ValueError("duplicate model entries")
            return rows
        except (ValueError, TypeError) as error:
            raise SelectionError(f"{path}: {error}") from error
    config = settings.read(path.parent)
    chosen = providers.load(path.parent)
    provider = providers.PROVIDERS.get(chosen["provider"])
    if provider is None:  # an agent: it is in the list once it was chosen
        return []
    if provider.key_env:
        settings.Credentials(path.parent, [provider.key_env]).load()
    configured = (config.get("model") or {}).get("provider") or not providers.requires_key(provider.id) or \
        bool(os.environ.get(provider.key_env))
    legacy = str((config.get("taptab") or {}).get("models") or "").split(",")
    return [entry({**chosen, "model": model}) for model in dict.fromkeys(
        [chosen["model"]] * bool(configured) + [value.strip() for value in legacy if value.strip()]) if model]


def models(directory, change=None):
    path = directory / "models.json"
    if change is None:
        rows = _read(path)
        # An unsuccessful first-run readiness check is not an explicitly empty list.
        # Leave it absent so exporting a key can still initialize the default later.
        if path.exists() or not rows:
            return rows
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_suffix(".lock")):
        rows = _read(path)
        if change is not None:
            action = change.get("action")
            if action == "save":
                row = entry(change)
                previous = change.get("id")
                if previous and previous != row["id"] and any(item["id"] == row["id"] for item in rows):
                    raise ValueError("this model is already saved")
                existing = next((index for index, item in enumerate(rows)
                                 if item["id"] == (previous or row["id"])), len(rows))
                rows[existing:existing + 1] = [row]
            else:
                index = next((i for i, row in enumerate(rows) if row["id"] == change.get("id")), None)
                if index is None:
                    raise ValueError("model entry no longer exists")
                if action == "enable" and type(change.get("enabled")) is bool:
                    rows[index]["enabled"] = change["enabled"]
                elif action == "remove":
                    del rows[index]
                else:
                    raise ValueError("unknown model list operation")
        atomic_write(path, json.dumps([{key: value for key, value in row.items() if key != "id"} for row in rows],
                                      indent=2, ensure_ascii=False) + "\n")
    return rows


def is_entry_id(value: str | None) -> bool:
    """Whether `value` looks like a 64-character hex SHA-256 model entry ID."""
    text = str(value or "").strip()
    return len(text) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in text)


def resolve_entry(directory, identifier: str | None = None) -> dict | None:
    """Read-only lookup of a model entry by entry ID, model name, or provider/model.
    When `identifier` is empty/None, resolves the configured global default model.
    Never writes `models.json`."""
    ident = str(identifier or "").strip()
    try:
        rows = _read(directory / "models.json")
    except (SelectionError, OSError):
        rows = []
    if ident:
        for row in rows:
            if ident in (row.get("id"), row.get("model"), f"{row.get('provider')}/{row.get('model')}"):
                return dict(row)
        if providers.is_agent(ident):
            return {"provider": ident, "model": "default"}
        if "/" in ident:
            head, tail = ident.split("/", 1)
            if providers.is_agent(head):
                return {"provider": head, "model": tail or "default"}
        return None
    try:
        chosen = providers.load(directory)
    except (SelectionError, OSError):
        chosen = None
    enabled = [row for row in rows if row.get("enabled", True)]
    if isinstance(chosen, dict) and chosen.get("provider"):
        matched = next((row for row in enabled if all(row.get(k) == chosen.get(k) for k in chosen)), None)
        if matched is None:
            matched = next((row for row in rows if all(row.get(k) == chosen.get(k) for k in chosen)), None)
        if matched is not None:
            return dict(matched)
        if (settings.read(directory).get("model") or {}).get("provider"):
            return dict(chosen)
    if enabled:
        return dict(enabled[0])
    return dict(chosen) if isinstance(chosen, dict) and chosen.get("provider") else None


def provider_of(directory, identifier: str | None = None) -> str:
    """Resolve the provider ID (e.g. 'openrouter', 'acp:antigravity') for `identifier`,
    or for the global default model when `identifier` is empty/None."""
    found = resolve_entry(directory, identifier)
    return str((found or {}).get("provider") or "").strip()


def display_name(directory, identifier: str | None) -> str:
    """Resolve a model list entry ID (or model identifier) to a human-readable name.
    Read-only: never writes `models.json`. Returns '' for empty values or unresolved
    SHA-256 entry IDs so raw hashes are never displayed to users."""
    ident = str(identifier or "").strip()
    if not ident:
        return ""
    try:
        rows = _read(directory / "models.json")
    except (SelectionError, OSError):
        rows = []
    for row in rows:
        if ident in (row.get("id"), row.get("model"), f"{row.get('provider')}/{row.get('model')}"):
            name = str(row.get("name") or "").strip()
            model = str(row.get("model") or "").strip()
            provider = str(row.get("provider") or "").strip()
            if provider.startswith(("acp:", "terminal:", "cloud:")) and model in ("", "default") and name in (
                "", "its own default", "Default", "default",
            ):
                return provider.split(":", 1)[1] if ":" in provider else provider
            return name or model or provider
    return "" if is_entry_id(ident) else ident


def select(directory, identifier=None, *, native=False):
    """Resolve a model for a new run. An ambiguous name must be qualified with the provider or entry ID."""
    rows = [row for row in models(directory) if row["enabled"]
            and (not native or row["provider"] in providers.PROVIDERS or providers.is_agent(row["provider"]))]
    if identifier is None:
        chosen = providers.load(directory)
        matched = next((row for row in rows if all(row[key] == chosen[key] for key in chosen)), None)
        if matched is not None or not rows:
            return matched
        if (settings.read(directory).get("model") or {}).get("provider"):
            raise SelectionError(f"{directory / 'config.toml'} selects {chosen['provider']}/{chosen['model']}, "
                             f"which is not enabled in {directory / 'models.json'}; correct the configuration "
                             "or model list, or select an enabled model with --model")
        return rows[0]
    matches = [row for row in rows if identifier in (row["id"], row["model"], row["provider"] + "/" + row["model"])]
    if len(matches) != 1:
        raise ValueError(f"choose one enabled model from {directory / 'models.json'}; "
                         "use provider/model if the name is ambiguous, or the entry ID for multiple endpoints")
    return matches[0]
