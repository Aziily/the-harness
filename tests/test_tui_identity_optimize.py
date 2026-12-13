"""TUI contract tests for Ghost Bot Optimize view (`/settings` and `/agent`)
consuming the shared Python SSOT (`GET /api/agent/optimize`)."""
from __future__ import annotations

import asyncio
from pathlib import Path
import unittest
from unittest import mock

import helpers  # noqa: F401
from harness.tui import settings as tui_settings


class _FakeOptimizeHost:
    def __init__(self, *, eligible: bool = True):
        self.eligible = eligible
        self.state = {
            "values": {"agent.daily_budget": 0, "agent.proactive": "on"},
            "own": {},
        }
        self.posts: list[tuple[str, dict]] = []
        self.gets: list[str] = []

    def get(self, path: str):
        self.gets.append(path)
        if path.startswith("/api/agent/optimize"):
            if not self.eligible:
                return {"identity": "default", "name": "Nova", "eligible": False, "lang": "en", "values": {}, "own": {}, "recommendations": []}
            recs = []
            if self.state["values"]["agent.daily_budget"] == 0:
                recs.append({
                    "key": "agent.daily_budget",
                    "action_kind": "accept",
                    "icon": "shield",
                    "title": "Daily limit (US$)",
                    "current_value": 0,
                    "recommended_value": 2,
                    "from_label": "Unlimited",
                    "to_label": "$2.00",
                })
            if self.state["values"]["agent.proactive"] == "on":
                recs.append({
                    "key": "agent.proactive",
                    "action_kind": "accept",
                    "icon": "bolt",
                    "title": "Autonomous mode",
                    "current_value": "on",
                    "recommended_value": "learn_only",
                    "from_label": "On",
                    "to_label": "Only to learn",
                })
            return {
                "identity": "default",
                "name": "Nova",
                "eligible": True,
                "lang": "en",
                "values": dict(self.state["values"]),
                "own": dict(self.state["own"]),
                "recommendations": recs,
            }
        if path == "/api/app/settings":
            return {"values": {"general": {"language": "en"}}, "schema": tui_settings.described()}
        if path == "/api/agent/identities":
            return {"identities": [{"id": "default", "name": "Nova", "current": True, "places_count": 0}]}
        if path.startswith("/api/agent/settings"):
            return {"values": dict(self.state["values"]), "own": dict(self.state["own"]), "schema": {}, "spaces": {}}
        return {}

    def post(self, path: str, body: dict):
        self.posts.append((path, dict(body)))
        if path == "/api/agent/settings":
            k, v = body["key"], body["value"]
            if v is None:
                self.state["own"].pop(k, None)
                self.state["values"][k] = 0 if k == "agent.daily_budget" else "on"
            else:
                self.state["own"][k] = v
                self.state["values"][k] = v
        return {"ok": True}


class TuiIdentityOptimizeTests(unittest.TestCase):
    def test_optimize_view_accept_dismiss_restore_undo(self):
        host = _FakeOptimizeHost()
        # Accept row 0 (daily_budget), Dismiss row 1 (proactive), Restore ('r' -> [proactive, ✓ daily_budget]), Undo row 1 ('u'), Esc (None)
        actions = iter([("enter", 0), ("d", 1), ("r", 0), ("u", 1), None])
        seen_rows: list[list[str]] = []

        async def fake_browse(title, rows, **_kwargs):
            seen_rows.append(list(rows))
            return next(actions)

        with mock.patch.object(tui_settings.views, "browse", side_effect=fake_browse):
            applied = asyncio.run(tui_settings.optimize_view(host, "default", lang="en"))

        self.assertEqual(len(applied), 1)
        self.assertIn("agent.daily_budget", applied[0])
        self.assertEqual(host.posts[0], ("/api/agent/settings", {"identity": "default", "key": "agent.daily_budget", "value": 2}))
        self.assertEqual(host.posts[1], ("/api/agent/settings", {"identity": "default", "key": "agent.daily_budget", "value": None}))
        self.assertTrue(seen_rows[1][0].startswith("✓ "))
        self.assertEqual(len(seen_rows[2]), 1)
        self.assertEqual(len(seen_rows[3]), 2)
        self.assertTrue(seen_rows[3][0].startswith("  "))
        self.assertTrue(seen_rows[3][1].startswith("✓ "))
        self.assertTrue(seen_rows[4][1].startswith("  "))

    def test_config_view_and_identities_view_surface_optimize_entry(self):
        host = _FakeOptimizeHost()
        client = type("Client", (), {"host": host, "identity": "default"})()

        # 1. /settings (config_view) includes [Optimize] entry and opens optimize_view when selected
        seen_lines: list[list[str]] = []
        choose_calls = 0

        async def fake_choose(_title, lines, **_kwargs):
            nonlocal choose_calls
            choose_calls += 1
            seen_lines.append(list(lines))
            if choose_calls == 1:
                return next(i for i, ln in enumerate(lines) if ln.startswith("[Optimize]"))
            return None

        browse_calls = 0

        async def fake_browse(_title, rows, **_kwargs):
            nonlocal browse_calls
            browse_calls += 1
            return ("enter", 0) if browse_calls == 1 else None

        with mock.patch.object(tui_settings.views, "choose", side_effect=fake_choose), \
             mock.patch.object(tui_settings.views, "browse", side_effect=fake_browse):
            changed = asyncio.run(tui_settings.config_view(Path("."), client, host=host))

        self.assertTrue(any(ln.startswith("[Optimize] 2 recommendations") for ln in seen_lines[0]))
        self.assertEqual(len(changed), 1)
        self.assertIn("agent.daily_budget", changed[0])

        # 2. /agent (identities_view) wires 'o' shortcut to optimize_view
        host2 = _FakeOptimizeHost()
        id_actions = iter([("o", 0), None])
        opt_called: list[str] = []

        async def fake_id_browse(_title, _rows, **kwargs):
            self.assertIn("o", kwargs.get("keys") or ())
            return next(id_actions)

        async def fake_opt_view(_host, ident_id, **_kwargs):
            opt_called.append(ident_id)
            return []

        with mock.patch.object(tui_settings.views, "browse", side_effect=fake_id_browse), \
             mock.patch.object(tui_settings, "optimize_view", side_effect=fake_opt_view):
            asyncio.run(tui_settings.identities_view(host2, "default"))

        self.assertEqual(opt_called, ["default"])


if __name__ == "__main__":
    unittest.main()
