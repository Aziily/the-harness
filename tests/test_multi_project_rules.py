"""Contract tests for multi-project /api/app/rules enumeration and explicit-place writes."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


class _FakeChats:
    def __init__(self, metas: dict[str, dict]):
        self._metas = metas

    def meta(self, chat_id: str) -> dict:
        return dict(self._metas.get(chat_id) or {})


class MultiProjectRulesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home_dir = self.root / "home"
        self.data_dir = self.root / "data"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._prev_env = {
            "HARNESS_DATA": os.environ.get("HARNESS_DATA"),
            "HARNESS_HOME": os.environ.get("HARNESS_HOME"),
        }
        os.environ["HARNESS_DATA"] = str(self.data_dir)
        os.environ["HARNESS_HOME"] = str(self.home_dir)

    def tearDown(self):
        for k, v in self._prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _make_server(self, *, proj_a: Path, proj_b: Path, active_chat: str | None = "chat-a", chat_metas=None):
        from harness_agent.memory.state import Identity

        ident = Identity("default", root=self.data_dir / "agents", create=True)
        places = {
            "place-a": SimpleNamespace(
                kind="folder",
                row={"id": "place-a", "kind": "folder", "folder": str(proj_a), "title": "folder · Alpha"},
            ),
            "place-b": SimpleNamespace(
                kind="folder",
                row={"id": "place-b", "kind": "folder", "folder": str(proj_b), "title": "folder · Beta"},
            ),
            "place-dup": SimpleNamespace(
                kind="folder",
                row={"id": "place-dup", "kind": "folder", "folder": str(proj_b), "title": "folder · Beta Dup"},
            ),
            "place-channel": SimpleNamespace(
                kind="telegram",
                row={"id": "place-channel", "kind": "telegram", "title": "Telegram"},
            ),
        }
        metas = {"chat-a": {"place": "place-a"}} if active_chat else {}
        if chat_metas:
            metas.update(chat_metas)
        life = SimpleNamespace(identity=ident, places=places, chats=_FakeChats(metas))
        agent_svc = SimpleNamespace(
            life=lambda _id=None: life if (_id in (None, "default")) else None,
            list=lambda: [{"id": "default", "folder": str(ident.directory), "name": "Ghost", "current": True}],
        )
        return SimpleNamespace(
            background={"agent": agent_svc},
            app=SimpleNamespace(directory=self.data_dir),
        )

    def test_lists_all_registered_projects_active_first_and_writes_by_place(self):
        from harness_app import host as app_host

        proj_a = self.root / "alpha"
        proj_b = self.root / "beta"
        proj_a.mkdir()
        proj_b.mkdir()
        (proj_a / "AGENTS.md").write_text("# Alpha rules\n", encoding="utf-8")
        (proj_b / "CLAUDE.md").write_text("# Beta claude\n", encoding="utf-8")

        srv = self._make_server(proj_a=proj_a, proj_b=proj_b)
        res = app_host.rules(srv, {"identity": "default", "chat": "chat-a"})
        projects = res.get("projects") or []
        self.assertEqual([p["place"] for p in projects], ["place-a", "place-b"])
        self.assertTrue(projects[0]["active"])
        self.assertFalse(projects[1]["active"])
        self.assertEqual(projects[0]["title"], "Alpha")
        self.assertEqual(projects[1]["title"], "Beta")

        # Save AGENTS.md into the non-active project (place-b) while chat-a (place-a) is open
        app_host.rules(srv, {
            "identity": "default",
            "chat": "chat-a",
            "place": "place-b",
            "scope": "project",
            "file": "AGENTS.md",
            "text": "# Updated Beta\n",
        })
        self.assertEqual((proj_b / "AGENTS.md").read_text(encoding="utf-8"), "# Updated Beta\n")
        self.assertEqual((proj_a / "AGENTS.md").read_text(encoding="utf-8"), "# Alpha rules\n")

    def test_rejects_unknown_place_and_symlink_escape_on_write(self):
        from harness_app import host as app_host

        proj_a = self.root / "alpha"
        proj_b = self.root / "beta"
        outside = self.root / "outside.md"
        proj_a.mkdir()
        proj_b.mkdir()
        outside.write_text("original\n", encoding="utf-8")
        (proj_a / "AGENTS.md").write_text("# Alpha\n", encoding="utf-8")
        (proj_b / "AGENTS.md").symlink_to(outside)

        srv = self._make_server(proj_a=proj_a, proj_b=proj_b)

        with self.assertRaisesRegex(ValueError, "unknown project place"):
            app_host.rules(srv, {
                "identity": "default",
                "chat": "chat-a",
                "place": "place-does-not-exist",
                "scope": "project",
                "file": "AGENTS.md",
                "text": "# Should not overwrite Alpha\n",
            })
        self.assertEqual((proj_a / "AGENTS.md").read_text(encoding="utf-8"), "# Alpha\n")

        with self.assertRaisesRegex(ValueError, "outside project folder"):
            app_host.rules(srv, {
                "identity": "default",
                "place": "place-b",
                "scope": "project",
                "file": "AGENTS.md",
                "text": "# Symlink escape\n",
            })
        self.assertEqual(outside.read_text(encoding="utf-8"), "original\n")

    def test_isolated_worktree_preserves_distinct_rule_keys_and_write_targets(self):
        from harness_app import host as app_host

        proj_a = self.root / "orig_repo"
        proj_b = self.root / "beta"
        wt_dir = self.root / "wt-copy"
        for folder in (proj_a, proj_b, wt_dir):
            folder.mkdir()
        (proj_a / "AGENTS.md").write_text("ORIGINAL\n", encoding="utf-8")
        (wt_dir / "AGENTS.md").write_text("COPY\n", encoding="utf-8")

        srv = self._make_server(
            proj_a=proj_a,
            proj_b=proj_b,
            active_chat=None,
            chat_metas={
                "wt-chat": {
                    "place": "place-a",
                    "isolation": "worktree",
                    "copy": {"folder": str(wt_dir)},
                }
            },
        )
        got = app_host.rules(srv, {"identity": "default", "chat": "wt-chat"})
        places = [p["place"] for p in got["projects"]]
        self.assertEqual(len(places), len(set(places)), f"duplicate project place keys: {places}")
        active_proj = next(p for p in got["projects"] if p["active"])
        self.assertEqual(Path(active_proj["folder"]).resolve(), wt_dir.resolve())
        self.assertEqual(active_proj["place"], "place-a@worktree:wt-chat")
        self.assertEqual(active_proj["title"], "Alpha (worktree)")

        # Saving via the active worktree's explicit place key writes ONLY to the worktree
        app_host.rules(srv, {
            "identity": "default",
            "chat": "wt-chat",
            "scope": "project",
            "place": active_proj["place"],
            "file": "AGENTS.md",
            "text": "EDITED",
        })
        self.assertEqual((proj_a / "AGENTS.md").read_text(encoding="utf-8"), "ORIGINAL\n")
        self.assertEqual((wt_dir / "AGENTS.md").read_text(encoding="utf-8"), "EDITED")


if __name__ == "__main__":
    unittest.main()
