"""Contracts for the agent personal workspace bound to MAIN chat, L4 disk quota
enforcement, and zero-prior main-chat / native_agent system prompt framing."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT / "src"), str(_ROOT / "packages" / "agent"), str(_ROOT / "packages" / "app")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness import settings as harness_settings
from harness_agent import host as agent_host
from harness_agent.memory import state as agent_state
from harness_agent.runtime.life import Life
from harness_agent.memory.state import Identity
from harness_app import host as app_host


class _DummyServer:
    def __init__(self, life: Life):
        self._life = life
        self.background = {"agent": self}

    def life(self, name: str) -> Life:
        if name == self._life.identity.id:
            return self._life
        raise KeyError(name)


class _DummyChat:
    model = "fake-model"

    def complete(self, messages, **kwargs):
        return {"text": "ok"}


class TestMainWorkspaceAndPrompt(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._old_data = os.environ.get("HARNESS_DATA")
        self._old_home = os.environ.get("HARNESS_HOME")
        os.environ["HARNESS_DATA"] = str(self.root / "data")
        os.environ["HARNESS_HOME"] = str(self.root / "home")
        harness_settings.reload() if hasattr(harness_settings, "reload") else None

    def tearDown(self):
        if self._old_data is None:
            os.environ.pop("HARNESS_DATA", None)
        else:
            os.environ["HARNESS_DATA"] = self._old_data
        if self._old_home is None:
            os.environ.pop("HARNESS_HOME", None)
        else:
            os.environ["HARNESS_HOME"] = self._old_home
        self._tmp.cleanup()

    def test_default_workspace_isolated_bound_to_main_and_not_in_places(self):
        ident = Identity("default")
        ws = ident.workspace_dir(create=True)
        self.assertEqual(ws, (ident.directory / "workspace").resolve())
        self.assertTrue(ws.is_dir())
        self.assertEqual(ident.workspace_quota_mb(), 1024)

        captured_rows = []

        def fake_runner_factory(chat_id, row, meta, run_dir, **kwargs):
            captured_rows.append((chat_id, row))
            return None

        life = Life(ident, model=lambda *a, **k: _DummyChat(), runner_factory=fake_runner_factory, orient_on_start=False)
        life.start()
        try:
            # Default workspace MUST NOT pollute the sidebar Projects / places list.
            self.assertEqual(life.places, {})
            self.assertEqual(life._chat_folder("main"), ws)
            self.assertEqual(life.status()["workspace"]["path"], str(ws))
            self.assertEqual(life.state_snapshot("main")["workspace"]["quota_mb"], 1024)

            # Desktop app Files/Overview/Terminal helper resolves MAIN to personal workspace.
            srv = _DummyServer(life)
            self.assertEqual(app_host._place_folder(srv, "default", "main"), ws)

            # MAIN session binds home folder row so TaskRun / ACP runner receives cwd=ws.
            sess = life._session("main")
            self.assertIsNotNone(sess.runner_factory)
            sess.runner_factory(self.root / "run")
            self.assertEqual(len(captured_rows), 1)
            self.assertEqual(captured_rows[0][0], "main")
            self.assertTrue(captured_rows[0][1]["home"])
            self.assertEqual(captured_rows[0][1]["kind"], "workspace")
            self.assertEqual(captured_rows[0][1]["folder"], str(ws))
        finally:
            life.close()

    def test_custom_workspace_path_creation_and_isolation_validation(self):
        custom_ws = (self.root / "custom-home-space").resolve()
        created = agent_state.create(
            "custom-bot",
            display="Custom Bot",
            settings={"agent.workspace_path": str(custom_ws), "agent.workspace_quota_mb": 256},
        )
        self.assertEqual(created.workspace_dir(create=False), custom_ws)
        self.assertTrue(custom_ws.is_dir())
        self.assertEqual(created.workspace_quota_mb(), 256)

        # Reject relative path, identity runtime directory, ancestor containing identity dir, and internal subdirs.
        for bad in (
            "relative/path",
            str(created.directory),
            str(created.directory.parent),
            str(created.directory / "tree"),
            str(created.directory / "memory"),
        ):
            with self.assertRaises(ValueError, msg=f"expected rejection for {bad!r}"):
                created.set_setting("workspace_path", bad)

        # Host init settings extraction supports workspace_path and workspace_quota_mb.
        extracted = agent_host._extract_init_settings({
            "workspace_path": str(custom_ws),
            "workspace_quota_mb": 0,
        })
        self.assertEqual(extracted["agent.workspace_path"], str(custom_ws))
        self.assertEqual(extracted["agent.workspace_quota_mb"], 0)

    def test_l4_workspace_quota_enforcement_and_blackboard_facts(self):
        custom_ws = (self.root / "quota-space").resolve()
        ident = agent_state.create(
            "quota-bot",
            settings={"agent.workspace_path": str(custom_ws), "agent.workspace_quota_mb": 1},
        )
        life = Life(ident, model=lambda *a, **k: _DummyChat(), orient_on_start=False)
        life.start()
        try:
            home_row = life._home_place_row()
            life.levels["main"] = "own"

            # Custom workspace outside identity.directory is partitioned as the first-class workspace space
            # and is writable on autonomous (`own`) turns.
            self.assertEqual(
                life._space_table("main", home_row).resolve_path(custom_ws / "a.txt").kind,
                "workspace",
            )

            # Under quota write is allowed.
            ok, _ = life._mediate_approval(
                "main",
                home_row,
                {"tool": "write_file", "input": {"path": str(custom_ws / "small.txt"), "content": "hello"}},
            )
            self.assertTrue(ok)

            # Single write exceeding 1 MB quota is refused before disk overflow.
            ok, reason = life._mediate_approval(
                "main",
                home_row,
                {"tool": "write_file", "input": {"path": str(custom_ws / "big.bin"), "content": "x" * (1200 * 1024)}},
            )
            self.assertFalse(ok)
            self.assertIn("quota reached", reason)
            self.assertIn("agent.workspace_quota_mb", reason)

            # Fill disk to >= 1 MB and verify live Blackboard facts.
            (custom_ws / "filled.bin").write_bytes(b"a" * (1024 * 1024 + 4096))
            ident.invalidate_workspace_usage()
            facts = life._view(chat="main")["facts"]
            self.assertGreaterEqual(facts["workspace_used_mb"], 1.0)
            self.assertEqual(facts["workspace_quota_mb"], 1)
            self.assertGreaterEqual(facts["workspace_usage_ratio"], 1.0)

            # While full: writes are refused...
            ok, reason = life._mediate_approval(
                "main",
                home_row,
                {"tool": "write_file", "input": {"path": str(custom_ws / "more.txt"), "content": "nope"}},
            )
            self.assertFalse(ok)
            self.assertIn("quota reached", reason)

            # ...reads stay allowed...
            ok, _ = life._mediate_approval(
                "main",
                home_row,
                {"tool": "read_file", "input": {"path": str(custom_ws / "filled.bin")}},
            )
            self.assertTrue(ok)

            # ...and explicit deletes/cleanups pass the L4 quota guard (zero deadlock)...
            ok, _ = life._mediate_approval(
                "main",
                home_row,
                {"tool": "delete_file", "input": {"path": str(custom_ws / "filled.bin")}},
            )
            self.assertTrue(ok)
            rm_req = {"tool": "bash", "input": {"command": "rm filled.bin"}}
            rm_ok, _ = life._mediate_approval("main", home_row, rm_req)
            self.assertTrue(rm_ok)

            # ...but sneaky shell writes disguised as cleanup are still refused!
            ok, reason = life._mediate_approval(
                "main",
                home_row,
                {"tool": "bash", "input": {"command": "rm -f tmp; echo data > extra.txt"}},
            )
            self.assertFalse(ok)
            self.assertIn("quota reached", reason)

            # Quota = 0 means unlimited.
            ident.set_setting("workspace_quota_mb", 0)
            ok, _ = life._mediate_approval(
                "main",
                home_row,
                {"tool": "write_file", "input": {"path": str(custom_ws / "unlimited.txt"), "content": "ok"}},
            )
            self.assertTrue(ok)
            self.assertEqual(life._view(chat="main")["facts"]["workspace_quota_mb"], 0)
            self.assertEqual(life._view(chat="main")["facts"]["workspace_usage_ratio"], 0.0)
        finally:
            life.close()

    def test_zero_prior_main_chat_and_native_agent_system_prompt(self):
        ident = Identity("default")
        life = Life(ident, model=lambda *a, **k: _DummyChat(), orient_on_start=False)
        life.start()
        try:
            sess = life._session("main")
            ws = str(ident.workspace_dir(create=False))

            # 1. Non-native (TaskRun) main chat static system prompt
            static_builtin = sess._static_system()
            self.assertIn("main private conversation with your owner", static_builtin)
            self.assertIn("plain-text replies answer them directly", static_builtin)

            # 2. Native tools (OpenAI tools=[...]) main chat static system prompt
            sess._task_run = type("FakeNativeToolsRun", (), {"native_agent": False, "uses_native_tools": True})()
            static_native_tools = sess._static_system()
            self.assertIn("main private conversation with your owner", static_native_tools)

            # 3. Native ACP agent (Codex / Claude Code) static system prompt
            sess._task_run = type("FakeAcpRun", (), {"native_agent": True, "uses_native_tools": False})()
            static_acp = sess._static_system()
            self.assertIn("main private conversation with your owner", static_acp)
            self.assertIn("Your persona above", static_acp)
            self.assertNotIn("SOUL.md", static_acp)
            self.assertIn("life__*", static_acp)
            self.assertIn("end_turn_silent", static_acp)
            self.assertNotIn("<python>", static_acp)
            self.assertNotIn("<done>", static_acp)

            # 4. Objective personal workspace fact is included on main chat notes
            notes_acp = life.notes("main", job_kind="wake", native_agent=True)
            notes_builtin = life.notes("main", job_kind="wake", native_agent=False)
            self.assertIn(f"Personal workspace: {ws}", notes_acp)
            self.assertIn(f"Personal workspace: {ws}", notes_builtin)
            self.assertIn("1024 MB", notes_acp)

            # 5. ZERO domain priors anywhere in static system prompt or main-chat notes
            forbidden_priors = ("research", "experiment", "anime", "organizing ideas", "organize ideas")
            for label, blob in (
                ("static_builtin", static_builtin),
                ("static_native_tools", static_native_tools),
                ("static_acp", static_acp),
                ("notes_acp", notes_acp),
                ("notes_builtin", notes_builtin),
            ):
                low = blob.lower()
                for word in forbidden_priors:
                    self.assertNotIn(word, low, f"domain prior {word!r} leaked into {label}")
        finally:
            life.close()

    def test_world_ready_wake_does_not_attach_reflex_miss(self):
        ident = Identity("default")
        life = Life(ident, model=lambda *a, **k: _DummyChat(), orient_on_start=False)
        life.start()
        try:
            seen_extra = []
            sess = life._session("main")

            def fake_wake(why, events, *, summary=None, silent_only=False, extra_context=None):
                seen_extra.append(extra_context)
                return None

            sess.wake = fake_wake

            # world.ready routed through unhandled_world should NOT receive reflex_miss=True.
            life.waiting["main"] = [{"kind": "world.ready", "scope": "world", "time": life.clock(), "data": {"first_start": True}}]
            from harness_agent.runtime.life import Job
            life._run("main", Job("wake", "main", why=["unhandled_world"], whose="own", node="unhandled_world"))
            self.assertEqual(seen_extra[-1], None)

            # A genuine recurring world event (folder.changed) still attaches reflex_miss=True.
            life.waiting["main"] = [{"kind": "folder.changed", "scope": "world", "place": "p1", "time": life.clock(), "data": {}}]
            life._run("main", Job("wake", "main", why=["unhandled_world"], whose="own", node="unhandled_world"))
            self.assertIsInstance(seen_extra[-1], dict)
            self.assertTrue(seen_extra[-1].get("reflex_miss"))
        finally:
            life.close()

    def test_move_workspace_physically_moves_and_reverses_files_safely(self):
        from harness.sdk import Problem

        ident = Identity("default")
        orig_ws = ident.workspace_dir(create=True)
        (orig_ws / "note.txt").write_text("hello ghost", encoding="utf-8")
        (orig_ws / "sub").mkdir()
        (orig_ws / "sub" / "a.md").write_text("nested", encoding="utf-8")

        target_ws = (ident.root.parent / "workspaces" / "Nova").resolve()
        moved = ident.move_workspace(str(target_ws))
        self.assertEqual(moved["path"], str(target_ws))
        self.assertEqual(ident.workspace_dir(create=False), target_ws)
        self.assertEqual((target_ws / "note.txt").read_text(encoding="utf-8"), "hello ghost")
        self.assertEqual((target_ws / "sub" / "a.md").read_text(encoding="utf-8"), "nested")
        self.assertFalse(orig_ws.exists(), "old workspace directory must be moved rather than copied")

        # Undo move back to default (None) even when an empty agents/<id>/workspace exists
        orig_ws.mkdir(parents=True, exist_ok=True)
        reverted = ident.move_workspace(None)
        self.assertEqual(reverted["path"], str(orig_ws))
        self.assertEqual(ident.workspace_dir(create=False), orig_ws)
        self.assertNotIn("agent.workspace_path", ident.own())
        self.assertEqual((orig_ws / "note.txt").read_text(encoding="utf-8"), "hello ghost")
        self.assertFalse(target_ws.exists(), "moved-back directory must no longer remain at target")

        # Non-empty target folder must be refused without losing files in either folder
        non_empty = (ident.root.parent / "workspaces" / "Occupied").resolve()
        non_empty.mkdir(parents=True, exist_ok=True)
        (non_empty / "keep.txt").write_text("existing", encoding="utf-8")
        with self.assertRaises(ValueError):
            ident.move_workspace(str(non_empty))
        self.assertEqual((orig_ws / "note.txt").read_text(encoding="utf-8"), "hello ghost")
        self.assertEqual((non_empty / "keep.txt").read_text(encoding="utf-8"), "existing")

        # Cross-bot workspace path collision must be refused
        other = Identity("other")
        other_ws = (ident.root.parent / "workspaces" / "OtherBot").resolve()
        other.move_workspace(str(other_ws))
        with self.assertRaises(ValueError):
            ident.move_workspace(str(other_ws))

        # Direct busy_chats guard on Identity.move_workspace refuses without touching disk
        with self.assertRaises(ValueError):
            ident.move_workspace(str(target_ws), busy_chats=["sub-1"])
        self.assertEqual((orig_ws / "note.txt").read_text(encoding="utf-8"), "hello ghost")

        # Host API move=True refuses while ANY chat (main, sub-chat, or background task) is busy,
        # closes all open idle sessions on this identity before moving, and succeeds when fully idle.
        life = Life(ident, model=lambda *a, **k: _DummyChat(), orient_on_start=False)
        life.start()
        try:
            srv = _DummyServer(life)
            for busy_chat in ("main", "sub-chat-1", "__maintenance__"):
                life.busy.add(busy_chat)
                with self.assertRaises(Problem) as ctx:
                    agent_host.settings(srv, {"identity": "default", "key": "agent.workspace_path", "value": str(target_ws), "move": True})
                self.assertEqual(ctx.exception.code, "workspace_busy")
                self.assertEqual((orig_ws / "note.txt").read_text(encoding="utf-8"), "hello ghost")
                life.busy.discard(busy_chat)

            # Active background learning task (even when life.busy is empty) also blocks move
            orig_bg = life._background_status
            life._background_status = lambda: {"busy": True, "stopping": False, "tasks": [{"id": "dream-1", "kind": "dream"}]}
            try:
                with self.assertRaises(Problem) as ctx:
                    agent_host.settings(srv, {"identity": "default", "key": "agent.workspace_path", "value": str(target_ws), "move": True})
                self.assertEqual(ctx.exception.code, "workspace_busy")
            finally:
                life._background_status = orig_bg

            # Idle sessions across main and sub-chats are all closed before moving on disk
            closed_sessions = []

            class _TrackedSession:
                def __init__(self, cid):
                    self.cid = cid

                def close(self):
                    closed_sessions.append(self.cid)

            life.sessions["main"] = _TrackedSession("main")
            life.sessions["sub-chat-1"] = _TrackedSession("sub-chat-1")

            res = agent_host.settings(srv, {"identity": "default", "key": "agent.workspace_path", "value": str(target_ws), "move": True})
            self.assertEqual(set(closed_sessions), {"main", "sub-chat-1"})
            self.assertEqual(life.sessions, {})
            self.assertEqual(res["values"]["agent.workspace_path"], str(target_ws))
            self.assertEqual((target_ws / "note.txt").read_text(encoding="utf-8"), "hello ghost")
            self.assertFalse(orig_ws.exists())
        finally:
            life.close()


if __name__ == "__main__":
    unittest.main()
