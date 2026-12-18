"""Per-identity capability access policy SSOT (stdlib-only).

Shared by core runtime (`TaskHost`, `AttachPlace`, `PoolPlace`, `delegation`),
external-agent ACP bridge (`tool_bridge`, `conversation`), agent runtime
(`Identity`, `Life`, `Session`, `/api/agent/access`), and Desktop/TUI Settings.

Policy shape stored under `[access]` of `<identity>/settings.toml` and validated via
`harness.settings.check("access", ...)`:

    [access]
    mode = "all" | "selected"

    [access.mcp]
    allow = [...]
    deny = [...]

    [access.skills]
    allow = [...]
    deny = [...]

    [access.capabilities]
    web_search = true
    browser = true
    desktop = true
    subagents = true

Semantics:
- `mode == "all"` (Inherit global): every globally enabled item is allowed unless in `deny`.
- `mode == "selected"` (Selected only): only items explicitly listed in `allow` are allowed.
- Global settings and L4 safety rules always remain the outer ceiling; an identity policy
  can restrict what global capabilities it receives, never escalate past a global block.
"""

from __future__ import annotations

MODES: tuple[str, ...] = ("all", "selected")
DOMAINS: tuple[str, ...] = ("mcp", "skills")
CAPABILITIES: tuple[str, ...] = ("web_search", "browser", "desktop", "subagents")

# Canonical environment kinds & package skills gated by host capabilities.
DESKTOP_ENVIRONMENT_KINDS: frozenset[str] = frozenset({"desktop", "computer", "apps", "display"})
BROWSER_ENVIRONMENT_KINDS: frozenset[str] = frozenset({"browser"})
DESKTOP_EXTRA_SKILLS: frozenset[str] = frozenset({"desktop", "screens", "windowtools", "physical"})
BROWSER_EXTRA_SKILLS: frozenset[str] = frozenset({"browser"})

# Single source of truth for bilingual UI/TUI labels & setting keys.
MODE_LABELS: dict[str, dict[str, str]] = {
    "all": {"en": "Inherit global", "zh": "默认继承全局"},
    "selected": {"en": "Selected only", "zh": "仅允许勾选"},
}

CAPABILITY_SPECS: tuple[dict, ...] = (
    {
        "id": "web_search",
        "key": "access.capability.web_search",
        "title": {"en": "Web search", "zh": "联网搜索"},
        "tag": "search()",
        "global_off_note": {"en": "off in General", "zh": "全局已关闭"},
    },
    {
        "id": "browser",
        "key": "access.capability.browser",
        "title": {"en": "Background browser", "zh": "后台浏览器"},
        "tag": "browser",
        "global_off_note": {"en": "package not installed", "zh": "未安装扩展包"},
    },
    {
        "id": "desktop",
        "key": "access.capability.desktop",
        "title": {"en": "Computer control", "zh": "桌面控制"},
        "tag": "computer",
        "global_off_note": {"en": "package not installed", "zh": "未安装扩展包"},
    },
    {
        "id": "subagents",
        "key": "access.capability.subagents",
        "title": {"en": "Sub-agents", "zh": "子代理"},
        "tag": "agents",
        "global_off_note": {"en": "depth 0 in Safety", "zh": "全局层数为 0"},
    },
)


def _clean_names(raw) -> list[str]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        name = str(item or "").strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    out.sort()
    return out


def check_domain_bucket(value) -> dict[str, list[str]]:
    """Strict validator for `access.mcp` / `access.skills` (`check_setting`)."""
    if value is None:
        return {"allow": [], "deny": []}
    if not isinstance(value, dict):
        raise ValueError("expected a mapping with optional 'allow' and 'deny' lists")
    unknown = set(value) - {"allow", "deny"}
    if unknown:
        raise ValueError(f"unknown keys {sorted(unknown)}; expected 'allow' and 'deny'")
    out: dict[str, list[str]] = {}
    for field in ("allow", "deny"):
        raw_list = value.get(field, [])
        if raw_list is None:
            raw_list = []
        if not isinstance(raw_list, (list, tuple)):
            raise ValueError(f"{field} must be a list of strings")
        for entry in raw_list:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError(f"{field} entries must be non-empty strings")
        out[field] = _clean_names(raw_list)
    return out


def check_capabilities(value) -> dict[str, bool]:
    """Strict validator for `access.capabilities` (`check_setting`)."""
    if value is None:
        return {cap: True for cap in CAPABILITIES}
    if not isinstance(value, dict):
        raise ValueError("expected a mapping of capability flags")
    unknown = set(value) - set(CAPABILITIES)
    if unknown:
        raise ValueError(f"unknown capabilities {sorted(unknown)}; expected {list(CAPABILITIES)}")
    out: dict[str, bool] = {}
    for cap in CAPABILITIES:
        raw = value.get(cap, True)
        if not isinstance(raw, bool):
            raise ValueError(f"{cap} must be true or false")
        out[cap] = raw
    return out


def normalize_access(raw: dict | None) -> dict:
    """Return a canonical normalized access policy dictionary."""
    data = raw if isinstance(raw, dict) else {}
    mode = "selected" if str(data.get("mode") or "").strip().lower() == "selected" else "all"
    result: dict = {"mode": mode}
    for domain in DOMAINS:
        bucket = data.get(domain) if isinstance(data.get(domain), dict) else {}
        result[domain] = {
            "allow": _clean_names(bucket.get("allow")),
            "deny": _clean_names(bucket.get("deny")),
        }
    raw_caps = data.get("capabilities") if isinstance(data.get("capabilities"), dict) else {}
    result["capabilities"] = {
        cap: bool(raw_caps.get(cap, True))
        for cap in CAPABILITIES
    }
    return result


def allows_item(policy: dict | None, domain: str, name: str) -> bool:
    """Whether `policy` grants access to item `name` in `domain` ('mcp' or 'skills')."""
    if domain not in DOMAINS:
        raise ValueError(f"unknown access domain {domain!r}; expected one of {DOMAINS}")
    clean = str(name or "").strip()
    if not clean:
        return False
    norm = normalize_access(policy)
    bucket = norm[domain]
    if norm["mode"] == "selected":
        return clean in bucket["allow"]
    return clean not in bucket["deny"]


def allows_capability(policy: dict | None, capability: str) -> bool:
    """Whether `policy` enables host capability `capability`."""
    if capability not in CAPABILITIES:
        raise ValueError(f"unknown capability {capability!r}; expected one of {CAPABILITIES}")
    return bool(normalize_access(policy)["capabilities"].get(capability, True))


def is_desktop_kind(kind: str | None) -> bool:
    return str(kind or "").strip().lower() in DESKTOP_ENVIRONMENT_KINDS


def is_browser_kind(kind: str | None) -> bool:
    return str(kind or "").strip().lower() in BROWSER_ENVIRONMENT_KINDS


def allows_environment_kind(policy: dict | None, kind: str | None) -> bool:
    """Whether `policy` allows acquiring or attaching workspace/environment `kind`."""
    if policy is None:
        return True
    if is_browser_kind(kind):
        return allows_capability(policy, "browser")
    if is_desktop_kind(kind):
        return allows_capability(policy, "desktop")
    return True


def set_item_access(policy: dict | None, domain: str, name: str, allowed: bool) -> dict:
    """Return an updated policy with `domain`/`name` toggled to `allowed`."""
    if domain not in DOMAINS:
        raise ValueError(f"unknown access domain {domain!r}; expected one of {DOMAINS}")
    clean = str(name or "").strip()
    if not clean:
        raise ValueError("item name is required")
    norm = normalize_access(policy)
    allow = set(norm[domain]["allow"])
    deny = set(norm[domain]["deny"])
    if norm["mode"] == "selected":
        deny.discard(clean)
        if allowed:
            allow.add(clean)
        else:
            allow.discard(clean)
    else:
        allow.discard(clean)
        if allowed:
            deny.discard(clean)
        else:
            deny.add(clean)
    norm[domain] = {"allow": sorted(allow), "deny": sorted(deny)}
    return norm


def set_mode(
    policy: dict | None,
    next_mode: str,
    *,
    known_mcp=(),
    known_skills=(),
) -> dict:
    """Switch access mode ('all' <-> 'selected'), preserving effective grants for known items."""
    target = str(next_mode or "").strip().lower()
    if target not in MODES:
        raise ValueError(f"access mode must be one of {', '.join(MODES)}; got {next_mode!r}")
    cur = normalize_access(policy)
    if target == cur["mode"]:
        return cur
    updated = {**cur, "mode": target}
    for domain, known in (("mcp", known_mcp), ("skills", known_skills)):
        names = _clean_names(known)
        if not names:
            updated[domain] = {"allow": [], "deny": []}
            continue
        effective = {n for n in names if allows_item(cur, domain, n)}
        if target == "selected":
            updated[domain] = {"allow": sorted(effective), "deny": []}
        else:
            updated[domain] = {"allow": [], "deny": sorted(n for n in names if n not in effective)}
    return normalize_access(updated)


def set_capability(policy: dict | None, capability: str, allowed: bool) -> dict:
    """Return an updated policy with `capability` set to `allowed`."""
    if capability not in CAPABILITIES:
        raise ValueError(f"unknown capability {capability!r}; expected one of {CAPABILITIES}")
    norm = normalize_access(policy)
    norm["capabilities"][capability] = bool(allowed)
    return norm


def describe_catalog() -> dict:
    """Canonical UI/TUI metadata for Tools & Access (single source of truth)."""
    return {
        "modes": [
            {"value": value, **dict(MODE_LABELS[value])}
            for value in MODES
        ],
        "capabilities": [
            {
                "id": spec["id"],
                "key": spec["key"],
                "title": dict(spec["title"]),
                "tag": spec["tag"],
                "global_off_note": dict(spec["global_off_note"]),
            }
            for spec in CAPABILITY_SPECS
        ],
    }
