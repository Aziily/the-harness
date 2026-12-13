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

    def test_optimize_view_handles_rename_move_and_pick_project_with_undo_parity(self):
        posts: list[tuple[str, dict]] = []
        state = {
            "name": "default",
            "ws": "/Users/alex/.harness/agents/default/workspace",
            "folder_connected": False,
        }

        class _RichHost:
            def get(self, path: str):
                if path.startswith("/api/agent/optimize"):
                    recs = []
                    if state["name"] != "Nova":
                        recs.append({
                            "key": "identity.name",
                            "action_kind": "rename",
                            "icon": "edit",
                            "title": "Display name",
                            "current_value": state["name"],
                            "recommended_value": "Nova",
                            "from_label": state["name"],
                            "to_label": "Nova",
                        })
                    target_ws = f"/Users/alex/.harness/workspaces/{state['name']}"
                    if state["ws"] != target_ws:
                        recs.append({
                            "key": "agent.workspace_path",
                            "action_kind": "move",
                            "icon": "folder",
                            "title": "Personal space folder",
                            "current_value": state["ws"],
                            "recommended_value": target_ws,
                            "from_label": "~/.harness/agents/default/workspace",
                            "to_label": f"~/.harness/workspaces/{state['name']}",
                        })
                    if not state["folder_connected"]:
                        recs.append({
                            "key": "places.folder",
                            "action_kind": "pick_project",
                            "icon": "folderPlus",
                            "title": "Project folder",
                            "current_value": "",
                            "recommended_value": "__pick_folder__",
                            "from_label": "Not connected",
                            "to_label": "",
                        })
                    return {
                        "identity": "default",
                        "name": state["name"],
                        "eligible": True,
                        "lang": "en",
                        "home_dir": "/Users/alex",
                        "values": {"agent.workspace_path": state["ws"]},
                        "own": {},
                        "recommendations": recs,
                    }
                return {}

            def post(self, path: str, body: dict):
                posts.append((path, dict(body)))
                if path == "/api/agent/identity" and body.get("action") == "rename":
                    state["name"] = body["name"]
                    return {"ok": True}
                if path == "/api/agent/settings" and body.get("key") == "agent.workspace_path":
                    state["ws"] = body["value"] or "/Users/alex/.harness/agents/default/workspace"
                    return {"values": {"agent.workspace_path": state["ws"]}}
                if path == "/api/agent/places":
                    if body.get("action") == "project":
                        state["folder_connected"] = True
                        return {"place": "folder-1"}
                    if body.get("action") == "disconnect":
                        state["folder_connected"] = False
                        return {"places": []}
                return {"ok": True}

        # 1. Accept rename (0) -> pending move row updates target from default -> Nova
        # 2. Accept move (1) -> posts move=True with /Users/alex/.harness/workspaces/Nova
        # 3. Accept pick_project (2) -> asks folder path -> posts action=project
        # 4. Undo pick_project (2) -> posts action=disconnect
        # 5. Undo move (1) -> posts move=True with value=None
        # 6. Undo rename (0) -> posts rename back to default
        actions = iter([("enter", 0), ("enter", 1), ("enter", 2), ("u", 2), ("u", 1), ("u", 0), None])
        seen_rows: list[list[str]] = []

        async def fake_browse(_title, rows, **_kwargs):
            seen_rows.append(list(rows))
            return next(actions)

        async def fake_ask(_title, _default="", **_kwargs):
            return "/Users/alex/code/app"

        with mock.patch.object(tui_settings.views, "browse", side_effect=fake_browse), \
             mock.patch.object(tui_settings.views, "ask", side_effect=fake_ask):
            applied = asyncio.run(tui_settings.optimize_view(_RichHost(), "default", lang="en"))

        self.assertEqual(len(applied), 3)
        # Before rename, move row displays [Move] tag targeting default; after rename, targets Nova
        self.assertIn("[Move]", seen_rows[0][1])
        self.assertIn("~/.harness/workspaces/default", seen_rows[0][1])
        self.assertIn("~/.harness/workspaces/Nova", seen_rows[1][1])
        self.assertIn("[Connect]", seen_rows[0][2])
        self.assertEqual(posts, [
            ("/api/agent/identity", {"action": "rename", "id": "default", "name": "Nova"}),
            ("/api/agent/settings", {"identity": "default", "key": "agent.workspace_path", "value": "/Users/alex/.harness/workspaces/Nova", "move": True}),
            ("/api/agent/places", {"identity": "default", "action": "project", "folder": "/Users/alex/code/app"}),
            ("/api/agent/places", {"identity": "default", "action": "disconnect", "place": "folder-1"}),
            ("/api/agent/settings", {"identity": "default", "key": "agent.workspace_path", "value": None, "move": True}),
            ("/api/agent/identity", {"action": "rename", "id": "default", "name": "default"}),
        ])


if __name__ == "__main__":
    unittest.main()
