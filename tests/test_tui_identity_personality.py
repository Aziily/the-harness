"""TUI contract tests for Ghost Bot Personality view (`/settings` and `/agent`)
consuming the shared Python SSOT (`/api/agent/presets` inspect/synthesize/apply)."""
from __future__ import annotations

import asyncio
from pathlib import Path
import unittest
from unittest import mock

import helpers  # noqa: F401
from harness.tui import settings as tui_settings


_CATALOG = {
    "proactive_modes": [
        {"id": "active", "proactive": "on", "label": {"en": "On · Proactive", "zh": "打开 · 主动"}, "hint": {"en": "Takes initiative", "zh": "主动推进"}},
        {"id": "quiet", "proactive": "on", "label": {"en": "On · Quiet", "zh": "打开 · 少打扰"}, "hint": {"en": "Runs quietly", "zh": "少打扰"}},
        {"id": "off", "proactive": "off", "label": {"en": "Off", "zh": "关闭"}, "hint": {"en": "Only when asked", "zh": "仅回应"}},
    ],
    "base_styles": [
        {"id": "default", "label": {"en": "Default", "zh": "默认"}},
        {"id": "candid", "label": {"en": "Candid", "zh": "直率"}},
    ],
    "characteristics": [
        {
            "id": "warmth",
            "label": {"en": "Warmth", "zh": "热情"},
            "default": "default",
            "options": [
                {"id": "less", "label": {"en": "Less", "zh": "少"}},
                {"id": "default", "label": {"en": "Default", "zh": "默认"}},
                {"id": "more", "label": {"en": "More", "zh": "多"}},
            ],
        },
    ],
    "trait_tags": [
        {"id": "calm", "label": {"en": "Calm", "zh": "冷静"}},
        {"id": "rigorous", "label": {"en": "Rigorous", "zh": "严谨"}},
    ],
    "max_trait_tags": 5,
}


class _FakePresetsHost:
    def __init__(self, *, status: str = "standard"):
        self.status = status
        self.posts: list[tuple[str, dict]] = []

    def get(self, path: str):
        if path == "/api/agent/presets":
            return dict(_CATALOG)
        if path == "/api/app/settings":
            return {"values": {"general": {"language": "en"}}, "schema": tui_settings.described()}
        if path == "/api/agent/identities":
            return {"identities": [{"id": "default", "name": "Nova", "current": True, "places_count": 0}]}
        if path.startswith("/api/agent/settings"):
            return {"values": {}, "own": {}, "schema": {}, "spaces": {}}
        if path.startswith("/api/agent/optimize"):
            return {"eligible": False, "recommendations": []}
        return {}

    def post(self, path: str, body: dict):
        self.posts.append((path, dict(body)))
        if path == "/api/agent/presets":
            act = body.get("action")
            if act == "inspect":
                if self.status == "custom":
                    return {
                        "identity": body.get("identity") or "default",
                        "name": "Nova",
                        "status": "custom",
                        "detected": False,
                        "needs_normalize": True,
                        "has_custom_lines": True,
                        "lang": "en",
                        "detected_name": "",
                        "spec": {
                            "proactive_mode": "off",
                            "base_style": "default",
                            "characteristics": {"warmth": "default"},
                            "traits": [],
                        },
                        "custom_lines": ["You are a custom pirate."],
                        "custom_text": "You are a custom pirate.",
                        "body_text": "You are a custom pirate.",
                    }
                return {
                    "identity": body.get("identity") or "default",
                    "name": "Nova",
                    "status": self.status,
                    "detected": True,
                    "needs_normalize": False,
                    "has_custom_lines": self.status == "mixed",
                    "lang": "en",
                    "detected_name": "Nova",
                    "spec": {
                        "proactive_mode": "quiet",
                        "base_style": "default",
                        "characteristics": {"warmth": "default"},
                        "traits": ["calm"],
                    },
                    "custom_lines": ["Extra note."] if self.status == "mixed" else [],
                    "custom_text": "Extra note." if self.status == "mixed" else "",
                    "body_text": "You are Nova.\n- Reserved...",
                }
            if act == "synthesize":
                return {"soul": f"You are Nova.\n- {(body.get('spec') or {}).get('base_style', 'default')}"}
            if act == "apply":
                return {"ok": True}
        return {"ok": True}


class TuiIdentityPersonalityTests(unittest.TestCase):
    def test_personality_view_direct_edit_for_standard_soul(self):
        host = _FakePresetsHost(status="standard")
        # Menu rows: 0=Autonomous mode, 1=Base style, 2=Warmth, 3=Traits, 4=Save
        # Pick Base style (1) -> pick Candid (1) -> pick Save (4)
        picks = iter([1, 1, 4])

        async def fake_choose(_title, _rows, **_kwargs):
            return next(picks)

        with mock.patch.object(tui_settings.views, "choose", side_effect=fake_choose):
            changed = asyncio.run(tui_settings.personality_view(host, "default", lang="en"))

        self.assertEqual(changed, ["SOUL.md (default)"])
        apply_posts = [b for p, b in host.posts if p == "/api/agent/presets" and b.get("action") == "apply"]
        self.assertEqual(len(apply_posts), 1)
        self.assertEqual(apply_posts[0]["spec"]["base_style"], "candid")
        self.assertEqual(apply_posts[0]["normalize"], False)
        self.assertEqual(apply_posts[0]["keep_custom"], True)

    def test_personality_view_custom_soul_requires_double_check_confirmation(self):
        # 1. Cancel on Gate -> zero apply posts
        host_cancel = _FakePresetsHost(status="custom")

        async def cancel_gate(_title, _rows, **_kwargs):
            return 1  # Cancel

        with mock.patch.object(tui_settings.views, "choose", side_effect=cancel_gate):
            changed = asyncio.run(tui_settings.personality_view(host_cancel, "default", lang="en"))
        self.assertEqual(changed, [])
        self.assertFalse(any(b.get("action") == "apply" for _, b in host_cancel.posts))

        # 2. Gate -> Normalize (0) -> Review & replace (4) -> confirm=False -> Esc -> zero apply posts
        host_decline = _FakePresetsHost(status="custom")
        picks_decline = iter([0, 4, None])

        async def choose_decline(_title, _rows, **_kwargs):
            return next(picks_decline)

        async def confirm_false(*_args, **_kwargs):
            return False

        with mock.patch.object(tui_settings.views, "choose", side_effect=choose_decline), \
             mock.patch.object(tui_settings.views, "confirm", side_effect=confirm_false):
            changed = asyncio.run(tui_settings.personality_view(host_decline, "default", lang="en"))
        self.assertEqual(changed, [])
        self.assertFalse(any(b.get("action") == "apply" for _, b in host_decline.posts))

        # 3. Gate -> Normalize (0) -> Base style (1) -> Candid (1) -> Review & replace (4) -> confirm=True -> apply!
        host_ok = _FakePresetsHost(status="custom")
        picks_ok = iter([0, 1, 1, 4])
        confirm_details: list[str] = []

        async def choose_ok(_title, _rows, **_kwargs):
            return next(picks_ok)

        async def confirm_true(_title, detail="", **_kwargs):
            confirm_details.append(detail)
            return True

        with mock.patch.object(tui_settings.views, "choose", side_effect=choose_ok), \
             mock.patch.object(tui_settings.views, "confirm", side_effect=confirm_true):
            changed = asyncio.run(tui_settings.personality_view(host_ok, "default", lang="en"))

        self.assertEqual(changed, ["SOUL.md (default, normalized)"])
        self.assertIn("You are a custom pirate.", confirm_details[0])
        apply_posts = [b for p, b in host_ok.posts if p == "/api/agent/presets" and b.get("action") == "apply"]
        self.assertEqual(len(apply_posts), 1)
        self.assertEqual(apply_posts[0]["normalize"], True)
        self.assertEqual(apply_posts[0]["confirm_overwrite"], True)
        self.assertEqual(apply_posts[0]["keep_custom"], False)

    def test_config_view_and_identities_view_surface_personality_entry(self):
        host = _FakePresetsHost(status="standard")
        client = type("Client", (), {"host": host, "identity": "default"})()
        seen_lines: list[list[str]] = []
        calls = 0

        async def fake_choose(_title, lines, **_kwargs):
            nonlocal calls
            calls += 1
            seen_lines.append(list(lines))
            if calls == 1:
                return next(i for i, ln in enumerate(lines) if ln.startswith("[Personality]"))
            return None

        async def fake_pers_view(_host, ident_id, **_kwargs):
            return [f"SOUL.md ({ident_id})"]

        with mock.patch.object(tui_settings.views, "choose", side_effect=fake_choose), \
             mock.patch.object(tui_settings, "personality_view", side_effect=fake_pers_view):
            changed = asyncio.run(tui_settings.config_view(Path("."), client, host=host))

        self.assertTrue(any(ln.startswith("[Personality] Standard options") for ln in seen_lines[0]))
        self.assertEqual(changed, ["SOUL.md (default)"])

        # /agent (identities_view) wires 'p' shortcut to personality_view
        host2 = _FakePresetsHost(status="custom")
        id_actions = iter([("p", 0), None])
        pers_called: list[str] = []

        async def fake_browse(_title, _rows, **kwargs):
            self.assertIn("p", kwargs.get("keys") or ())
            return next(id_actions)

        async def fake_pers(_host, ident_id, **_kwargs):
            pers_called.append(ident_id)
            return []

        with mock.patch.object(tui_settings.views, "browse", side_effect=fake_browse), \
             mock.patch.object(tui_settings, "personality_view", side_effect=fake_pers):
            asyncio.run(tui_settings.identities_view(host2, "default"))

        self.assertEqual(pers_called, ["default"])


if __name__ == "__main__":
    unittest.main()
