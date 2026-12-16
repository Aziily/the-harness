"""Regression & contract tests aligning resident TaskRun and ACP conversation runners:

Part 1 — Resident prompt/skills hygiene, Turn context clock dedup, reflex-miss syntax:
- Resident TaskRun disables conflicting legacy `learning` & `memory` skills and omits
  `set_reflex` / `guide("tree")` / `remember(kind,` / `library.propose` from core prompt.
- `library.propose` / `_library_request` in resident runs point clearly to `life__learn_skill`.
- `TaskRun.send_message` deduplicates `[Turn context]` across per-minute clock ticks via
  the shared `strip_clock_header` SSOT.
- Reflex-miss wake guidance uses `OWNER_REACTION_NATIVE` (`life__tree_evolve`) for native-tool
  HTTP API models, not only ACP agents.

Part 2 — Mode permissions, Session.mode sync, live `/mode` switching, `authority="other"` isolation:
- `Session.mode` syncs from `Life._chat_mode(chat)`, so `BrowserTools` obeys `plan` read-only
  and updates live on `life.chat_change(chat, "mode", ...)`.
- `life.chat_change(chat, "mode", ...)` propagates live to both `TaskRun.set_mode` and
  `AcpConversationRun.set_mode` (including ACP session mode switching, workspace tools, and
  connector bridge read-only toggling).
- `WorkspaceSession._tick` routes all `run`/`start` commands through `_approve_action` when
  `_host_approval` is enabled (enforcing `plan`, `ask`, `auto`, `full`).
- `permissions.Programs.handle` routes host-mediated `command`/`write`/`delete` steps through
  `approval_handler` returning `"once"` (enforcing `plan`/`ask` even inside `Path.cwd()`).
- `authority == "other"` restricts `Session._life_tools()` to `OTHER_AUTHORITY_LIFE_TOOLS`,
  disables `allow_native_python`, rejects `python` tool calls / XML blocks under native tools,
  and forces `isolation=True` + strips `mcp` in `TaskHost.build_conversation`.

Part 3 — External MCP Connectors parity in ACP:
- `ConnectorBridgeServer` bridges user-configured MCP connectors into ACP via `mcp_stdio_bridge.py`
  + `McpToolAccess`, preserving `tools_off`, `read_only_tools`, Plan-mode read-only toggling,
  live `authorize` revocation, safe server naming, and clean teardown.
- `AcpConversationRun._open_session()` passes external connector specs in `mcpServers` for
  owner turns and omits them for `authority == "other"`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import threading
import types
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "tests"),
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "external-agents"),
    str(_ROOT / "packages" / "workspace"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.runtime.decision.prompts import assemble_prompt, features_for, installed_section
from harness.runtime.execution.skills import resolve as resolve_skills
from harness.runtime.safety.permissions import Programs
from harness.runtime.task.run import TaskRun
from harness.sdk import NoEnvironment, TaskConfig
from harness_agent.runtime.life import Life, MAIN, OWNER_REACTION, OWNER_REACTION_NATIVE
from harness_agent.runtime.session import OTHER_AUTHORITY_LIFE_TOOLS, Session
from harness_agent.memory.state import Identity
from harness_external_agents.conversation import AcpConversationRun
from harness_external_agents.tool_bridge import ConnectorBridgeServer
from harness_workspace.session import WorkspaceSession


def _minimal_config(run_dir: Path, *, runtime: dict | None = None, main: dict | None = None) -> TaskConfig:
    return TaskConfig(
        path=run_dir / "chat.toml",
        task="chat",
        seeds=[0],
        embodiment="none",
        system_prompt="",
        base_prompt="",
        main=main or {"model": "scripted"},
        verifier={},
        runtime={
            "purpose": "optional",
            "lazy_kernel": True,
            "verifier": False,
            "isolation": False,
            "skills": [],
            **(runtime or {}),
        },
        environment={"endpoint": "http://127.0.0.1:1"},
        max_model_calls=10,
        max_wall_seconds=120,
    )


class Part1PromptSkillsDedupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {"HARNESS_DATA": str(self.root / "data"), "HARNESS_HOME": str(self.root / "home")},
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_resident_core_prompt_omits_legacy_reflex_memory_and_learning(self):
        core_pack = _ROOT / "src" / "harness" / "builtin" / "prompts" / "core"

        # Non-resident run keeps reflex tree, memory, and learning sections.
        non_res_skills = resolve_skills(["learning", "memory"], set(), embodiment="none").enabled
        non_res_features = features_for({"isolation": False}, embodiment="none")
        non_res_prompt = assemble_prompt(core_pack, non_res_skills, features=non_res_features, embodiment="none")
        self.assertIn("The tree of reflexes.", non_res_prompt)
        self.assertIn("set_reflex(", non_res_prompt)
        self.assertIn("remember(kind,", non_res_prompt)
        self.assertIn("library.propose(", non_res_prompt)

        # Resident run disables learning & memory (even though memory is required=true)
        # and sets the `resident` prompt feature, cleanly omitting all conflicting legacy text.
        res_skills = resolve_skills(
            ["learning", "memory"],
            set(),
            embodiment="none",
            disabled={"learning", "memory"},
        ).enabled
        self.assertNotIn("learning", res_skills)
        self.assertNotIn("memory", res_skills)

        res_features = features_for({"isolation": False, "resident": True}, embodiment="none")
        self.assertIn("resident", res_features)
        res_prompt = assemble_prompt(core_pack, res_skills, features=res_features, embodiment="none")
        self.assertNotIn("The tree of reflexes.", res_prompt)
        self.assertNotIn("set_reflex(", res_prompt)
        self.assertNotIn("remember(kind,", res_prompt)
        self.assertNotIn("library.propose(", res_prompt)

        # Resident installed_section clearly distinguishes user Agent Skills from life__read_skill.
        sec = installed_section(
            res_skills,
            agent_skills={"demo": {"description": "Demo skill", "path": str(self.root)}},
            resident=True,
        )
        self.assertIn("life__read_skill", sec)
        self.assertIn("read_skill(name)", sec)

    def test_library_propose_resident_error_points_to_life_learn_skill(self):
        from harness.builtin.skills.learning import LibraryApi

        non_res_api = LibraryApi(types.SimpleNamespace(namespace={}), {"settings": {"learn": "off"}})
        self.assertEqual(
            non_res_api.propose("skill", "s1", "def x(): pass")["reason"],
            "learning is off in this run: the library is frozen",
        )

        res_api = LibraryApi(types.SimpleNamespace(namespace={"life": object()}), {"settings": {"learn": "off"}})
        res_out = res_api.propose("skill", "s1", "def x(): pass")
        self.assertFalse(res_out["ok"])
        self.assertIn("life__learn_skill", res_out["reason"])

        # Host-side TaskRun._handle_library_request gives the same resident guidance.
        run_dir = self.root / "run-lib"
        run = TaskRun(_minimal_config(run_dir, runtime={"resident": True}), 0, run_dir,
                      environment=NoEnvironment(), interactive=True, confirmation="never")
        run.host_tools = {"life": {"learn_skill": lambda **kw: kw}}
        ans = run._handle_library_request({"action": "admit", "entry": "skill", "name": "demo", "text": "x"})
        self.assertIn("life__learn_skill", ans.get("error", ""))

    def test_taskrun_send_message_deduplicates_turn_context_across_clock_ticks(self):
        run_dir = self.root / "run-dedup"
        run = TaskRun(_minimal_config(run_dir), 0, run_dir,
                      environment=NoEnvironment(), interactive=True, confirmation="never")
        clock_holder = ["Current time: 2026-12-03 19:01 (Thu)"]
        body = "Connected places: harness-policy\n" + ("stable line\n" * 15)
        run.turn_context = lambda: f"{clock_holder[0]}\n\n{body}"

        captured = []
        run._put = lambda kind, priority, payload: captured.append((kind, payload))

        # Turn 1: full context emitted as separate turn_context notice; user message stays clean
        run.send_message("first message")
        self.assertEqual([k for k, _ in captured], ["turn_context", "message"])
        tctx1 = captured[0][1]
        self.assertIn("19:01", tctx1)
        self.assertIn("stable line", tctx1)
        self.assertEqual(captured[1][1][1], "first message")

        # Turn 2 (1 minute later, unchanged body): only 1-line clock update sent!
        captured.clear()
        clock_holder[0] = "Current time: 2026-12-03 19:02 (Thu)"
        run.send_message("second message")
        self.assertEqual([k for k, _ in captured], ["turn_context", "message"])
        tctx2 = captured[0][1]
        self.assertIn("19:02", tctx2)
        self.assertNotIn("stable line", tctx2)
        self.assertEqual(captured[1][1][1], "second message")

        # Turn 3 (same minute, unchanged body): no turn_context notice emitted at all
        captured.clear()
        run.send_message("third message")
        self.assertEqual([k for k, _ in captured], ["message"])
        self.assertEqual(captured[0][1][1], "third message")

        # Turn 4 (body changes): full updated context emitted again
        captured.clear()
        body = "Connected places: harness-policy\nNEW_CONTEXT_ITEM"
        clock_holder[0] = "Current time: 2026-12-03 19:03 (Thu)"
        run.send_message("fourth message")
        self.assertEqual([k for k, _ in captured], ["turn_context", "message"])
        tctx4 = captured[0][1]
        self.assertIn("NEW_CONTEXT_ITEM", tctx4)
        self.assertIn("19:03", tctx4)
        self.assertEqual(captured[1][1][1], "fourth message")

    def test_native_wakes_append_changes_and_preserve_history(self):
        from harness.runtime.decision.model import ChatReply, USAGE

        requests = []

        def complete(system, messages, **options):
            requests.append(json.loads(json.dumps(messages)))
            return ChatReply(text="ack", usage=dict(USAGE))

        chat = types.SimpleNamespace(model="scripted", complete=complete, close=lambda: None)
        session = Session(Identity("wake-test"), chat, session=MAIN)
        self.addCleanup(session.close)
        session._job_kind = "wake"
        directory = self.root / "wakes"
        run = TaskRun(_minimal_config(directory), 0, directory, chat=chat,
                      environment=NoEnvironment(), interactive=True, instruction="")
        run.turn_context = session._turn_context
        run.turn_whose = "own"
        ready = threading.Event()
        done = threading.Event()
        run.trace.subscribe(lambda row: ready.set() if row.get("reason") == "ready" else None)
        run.on_turn_done = lambda *args: done.set()
        thread = threading.Thread(target=run.run, daemon=True)
        thread.start()
        try:
            self.assertTrue(ready.wait(5))
            unrelated = {"role": "system", "content": "Keep the literal [Turn context] in examples"}
            run.messages.append(unrelated)
            for minute in range(5):
                session.clock = lambda: 1796420000 + minute * 60
                session.notes = ("Stable policy " + "x" * 39000 + "\n\n"
                                 f"Recent conversations: last message {minute}m ago\n\n"
                                 f"Task status: {'open' if minute < 3 else 'done'}")
                done.clear()
                run.send_message("[Wake: calendar]", sender="internal")
                self.assertTrue(done.wait(5))
        finally:
            run.close()
            thread.join(5)
        self.assertEqual(len(requests), 5)
        systems = [msg["content"] for msg in requests[-1] if msg["role"] == "system"]
        with self.subTest("unrelated system message"):
            self.assertIn(unrelated["content"], systems)
        with self.subTest("stable context"):
            self.assertEqual(sum("Stable policy" in text for text in systems), 1)
        self.assertIn("Task status: done", systems[-2])
        self.assertIn("4m ago", systems[-1])
        for previous, current in zip(requests, requests[1:]):
            self.assertTrue(current[:len(previous)] == previous)

    def test_wake_context_falls_back_to_full_body_for_layout_changes_and_experience(self):
        directory = self.root / "wake-fallback"
        run = TaskRun(_minimal_config(directory), 0, directory, environment=NoEnvironment(), interactive=True)
        stable = "policy " * 100

        class Context:
            _pending_experience_has_delta = False

            def render(self):
                return f"Current time: now\n\n{stable}\n\n{self.value}"

        context = Context()
        run.turn_context = context.render
        captured = []
        run._put = lambda kind, priority, data: captured.append((kind, data))
        for value in ("first", "second\n\nextra", "third"):
            context.value = value
            run.send_message("wake", sender="internal")
            self.assertEqual(captured[-2], ("turn_context", context.render()))
        context._pending_experience_has_delta = True
        context.value = "ledger update"
        run.send_message("wake", sender="internal")
        self.assertEqual(captured[-2], ("turn_context", context.render()))

    def test_reflex_miss_uses_native_guide_for_http_native_tools_models(self):
        ident = Identity("reflex-native")
        life = Life(ident, orient_on_start=False)
        try:
            native_chat = types.SimpleNamespace(uses_native_tools=True, backend="openai")
            session_native = Session(ident, native_chat, session=MAIN, chats=life.chats)
            self.assertTrue(session_native._uses_structured_tools())

            xml_chat = types.SimpleNamespace(uses_native_tools=False, backend="openai")
            session_xml = Session(ident, xml_chat, session=MAIN, chats=life.chats)
            self.assertFalse(session_xml._uses_structured_tools())

            captured_guides = []
            for sess in (session_native, session_xml):
                orig_wake = sess.wake

                def _fake_wake(why, events, summary="", extra_context=None, _out=captured_guides):
                    _out.append((extra_context or {}).get("tree_outline", ""))
                    return None

                sess.wake = _fake_wake
                job = types.SimpleNamespace(
                    id="job-1",
                    kind="wake",
                    data={"reflex_miss": True, "why": ["world event"], "trigger_events": [{"kind": "folder.changed"}]},
                    whose="own",
                )
                with mock.patch.object(life, "_session", return_value=sess):
                    life._run(MAIN, job)
                sess.wake = orig_wake

            self.assertIn(OWNER_REACTION_NATIVE, captured_guides[0])
            self.assertIn(OWNER_REACTION, captured_guides[1])
        finally:
            life.close()


class Part2ModesPermissionsAndIsolationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {"HARNESS_DATA": str(self.root / "data"), "HARNESS_HOME": str(self.root / "home")},
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_session_mode_syncs_browser_read_only_and_live_mode_switch_propagates(self):
        ident = Identity("mode-sync")
        life = Life(ident, model=lambda: None, orient_on_start=False)
        try:
            chat_id = life.chats.new("Plan test")
            life.chats.update(chat_id, mode="plan")
            sess = life._session(chat_id)
            self.assertEqual(sess.mode, "plan")

            # Attach a fake runner with browser_acquirer & set_mode spy.
            mode_calls = []

            class _FakeRun:
                def __init__(self):
                    self.browser_acquirer = lambda: None
                    self.host_tools = {}

                def set_mode(self, m):
                    mode_calls.append(m)

            fake_run = _FakeRun()
            sess._task_run = fake_run

            # In plan mode, BrowserTools is constructed with _read_only=True.
            tools_plan = sess._host_tools(fake_run)
            self.assertIn("browser", tools_plan)
            self.assertTrue(sess._browser_bridge._read_only)

            # Live `/mode auto` updates Session.mode, calls run.set_mode("auto"),
            # and flips BrowserTools._read_only to False immediately.
            life.chat_change(chat_id, "mode", mode="auto")
            self.assertEqual(sess.mode, "auto")
            self.assertEqual(mode_calls, ["auto"])
            self.assertFalse(sess._browser_bridge._read_only)

            # Switching back to plan flips BrowserTools._read_only back to True.
            life.chat_change(chat_id, "mode", mode="plan")
            self.assertEqual(sess.mode, "plan")
            self.assertEqual(mode_calls, ["auto", "plan"])
            self.assertTrue(sess._browser_bridge._read_only)
        finally:
            life.close()

    def test_taskrun_set_mode_updates_granted_and_gates_environments_and_agents(self):
        run_dir = self.root / "run-mode"
        run = TaskRun(_minimal_config(run_dir, runtime={"chat_mode": "auto", "authority": "owner"}),
                      0, run_dir, environment=NoEnvironment(), interactive=True, confirmation="never")
        run.programs.granted.add(("command", "pytest"))
        run.environments = types.SimpleNamespace(handle=lambda req: {"value": "ok"})
        run.agents = types.SimpleNamespace(handle=lambda conv, req: {"value": "ok"})

        answers = []
        run.kernel = types.SimpleNamespace(answer=lambda ident, payload: answers.append((ident, payload)))

        # Switch to plan mode -> clears granted cache, refuses environments & sub-agents.
        run.set_mode("plan")
        self.assertEqual(run.chat_mode, "plan")
        self.assertEqual(run.programs.granted, set())
        run._environment_request({"id": "e1", "action": "attach"})
        self.assertIn("Plan mode is read-only", answers[-1][1]["error"])

        ev = threading.Event()
        orig_answer = run.kernel.answer

        def _capture_agent(ident, payload):
            orig_answer(ident, payload)
            if ident == "a1":
                ev.set()

        run.kernel.answer = _capture_agent
        run._agents_request({"id": "a1", "action": "start"})
        self.assertTrue(ev.wait(5))
        self.assertIn("Plan mode is read-only", answers[-1][1]["error"])

        # Switch to full mode -> adds wildcard grant and allows environments again.
        run.set_mode("full")
        self.assertEqual(run.chat_mode, "full")
        self.assertIn("*", run.config.runtime.get("granted", []))
        run._environment_request({"id": "e2", "action": "attach"})
        self.assertEqual(answers[-1][1], {"value": "ok"})

        # Switch back to auto -> removes wildcard grant.
        run.set_mode("auto")
        self.assertNotIn("*", run.config.runtime.get("granted", []))

    def test_acp_set_mode_updates_workspace_tools_connector_bridge_and_live_peer(self):
        cfg = types.SimpleNamespace(main={"agent": "acp:claude-code"}, runtime={})
        run = AcpConversationRun(cfg, self.root / "acp-mode", ["fake-acp"], cwd=self.root, mode=None)
        ws_handle = types.SimpleNamespace(
            namespace="remote",
            _read_only=False,
            tools=lambda: {"read": lambda: "r"} if ws_handle._read_only else {"read": lambda: "r", "write": lambda: "w"},
        )
        run._workspace_tools_handle = ws_handle
        run.workspace_tools = {"remote": ws_handle.tools()}

        ro_states = []
        run._connector_bridge = types.SimpleNamespace(set_read_only=lambda v: ro_states.append(v))

        peer_calls = []

        class _FakeFuture:
            def result(self, timeout=None):
                return {"configOptions": [{"id": "mode", "category": "mode", "currentValue": peer_calls[-1][1]["value"],
                                           "options": [{"value": "default"}, {"value": "plan"}]}]}

        fake_peer = types.SimpleNamespace(
            closed=False,
            request=lambda method, params: (peer_calls.append((method, params)), _FakeFuture())[1],
        )
        run._shared_peer = types.SimpleNamespace(_peer=fake_peer)
        run._session_id = "sid-1"
        run._session_options = [{"id": "mode", "category": "mode", "currentValue": "default",
                                 "options": [{"value": "default"}, {"value": "plan"}]}]

        run.set_mode("plan")
        self.assertEqual(run.chat_mode, "plan")
        self.assertEqual(run.mode, "plan")
        self.assertTrue(ws_handle._read_only)
        self.assertEqual(set(run.workspace_tools["remote"]), {"read"})
        self.assertEqual(ro_states, [True])
        self.assertEqual(peer_calls[-1], ("session/set_config_option",
                                          {"sessionId": "sid-1", "configId": "mode", "value": "plan"}))

        run.set_mode("auto")
        self.assertEqual(run.chat_mode, "auto")
        self.assertIsNone(run.mode)
        self.assertFalse(ws_handle._read_only)
        self.assertEqual(set(run.workspace_tools["remote"]), {"read", "write"})
        self.assertEqual(ro_states, [True, False])
        self.assertEqual(peer_calls[-1], ("session/set_config_option",
                                          {"sessionId": "sid-1", "configId": "mode", "value": "default"}))

    def test_workspace_session_routes_all_run_and_start_commands_through_host_approval(self):
        seen_requests = []
        sess = object.__new__(WorkspaceSession)
        sess.episode_id = "ep-1"
        sess.state = {"step": 1}
        sess.sending = ["git push*"]
        sess.granted = set()
        sess._host_approval = True
        sess.env = types.SimpleNamespace(call=lambda *a, **kw: {"executed": True, "state": {"step": 2}, "result": {"status": "ok"}})

        def _approve(req):
            seen_requests.append(req)
            if "touch" in str((req.get("input") or {}).get("command", "")):
                return False, "Plan mode is read-only"
            return True, "allowed"

        sess._approve_action = _approve

        # Non-sending mutating command is now mediated and refused in plan mode!
        r1 = sess._tick({"type": "run", "command": ["touch", "foo.txt"], "cwd": "."}, action_id="a1")
        self.assertFalse(r1["executed"])
        self.assertEqual(r1["result"]["error"], "approval_required")
        self.assertIn("Plan mode is read-only", r1["result"]["message"])
        self.assertEqual(len(seen_requests), 1)
        self.assertEqual(seen_requests[0]["kind"], "execute")

        # Read-only command passes through approval and executes.
        r2 = sess._tick({"type": "run", "command": ["git", "status"], "cwd": "."}, action_id="a2")
        self.assertTrue(r2["executed"])
        self.assertEqual(len(seen_requests), 2)

        # Sending command explicitly tags effect="send".
        sess._tick({"type": "run", "command": ["git", "push", "origin", "main"], "cwd": "."}, action_id="a3")
        self.assertEqual(seen_requests[2].get("effect"), "send")

    def test_programs_handle_mediates_writes_and_commands_through_life_mode(self):
        ident = Identity("prog-mode")
        life = Life(ident, orient_on_start=False)
        try:
            proj = self.root / "proj"
            proj.mkdir()
            life.connect("folder", id="proj", title="proj", folder=str(proj), proactive="do")
            chat_id = life.chats.new("Work")
            life.chats.update(chat_id, place="proj")
            life.levels[chat_id] = "owner"
            row = life.places["proj"].row

            run_dir = self.root / "run-prog"
            run = TaskRun(_minimal_config(run_dir, runtime={"chat_mode": "plan"}),
                          0, run_dir, environment=NoEnvironment(), interactive=True, confirmation="never")
            run.approval_handler = life._session_approval(chat_id, row)
            programs = Programs(run)

            # In plan mode: writing a file in proj or running a mutating command is refused!
            life.chats.update(chat_id, mode="plan")
            w_plan = programs.handle({"action": "write", "key": str(proj), "what": str(proj / "a.txt")})
            self.assertIn("error", w_plan)
            self.assertIn("Plan mode is read-only", w_plan["error"])

            c_plan = programs.handle({"action": "command", "key": "pytest", "what": "pytest -q"})
            self.assertIn("error", c_plan)
            self.assertIn("Plan mode is read-only", c_plan["error"])

            # Read-only command in plan mode is allowed and returns "once" (never sticky "session").
            r_plan = programs.handle({"action": "command", "key": "git", "what": "git status"})
            self.assertEqual(r_plan, {"value": "once"})

            # Switching to auto mode immediately allows writing inside proj (returns "once")!
            life.chats.update(chat_id, mode="auto")
            w_auto = programs.handle({"action": "write", "key": str(proj), "what": str(proj / "a.txt")})
            self.assertEqual(w_auto, {"value": "once"})

            # Switching back to plan immediately blocks the very same write again!
            life.chats.update(chat_id, mode="plan")
            w_plan2 = programs.handle({"action": "write", "key": str(proj), "what": str(proj / "a.txt")})
            self.assertIn("error", w_plan2)
        finally:
            life.close()

    def test_other_authority_restricts_life_tools_and_blocks_native_python(self):
        ident = Identity("other-iso")
        life = Life(ident, model=lambda: None, orient_on_start=False)
        try:
            sess = life._session(MAIN)
            sess.authority = "other"
            tools = sess._life_tools()
            self.assertTrue(set(tools).issubset(OTHER_AUTHORITY_LIFE_TOOLS))
            self.assertIn("intend", tools)
            self.assertEqual(tools["intend"]._mcp_schema["properties"]["op"]["enum"], ["add"])
            for privileged in ("state", "tree_evolve", "learn_skill", "run_skill", "place_policy",
                               "norm", "persona", "calendar", "write_artifact",
                               "feeds", "showcase", "open_preview", "history"):
                self.assertNotIn(privileged, tools)

            # TaskRun refuses native `python` tool call & XML `<python>` when allow_native_python=False.
            run_dir = self.root / "run-other"
            run = TaskRun(_minimal_config(run_dir, runtime={"authority": "other"}),
                          0, run_dir,
                          chat=types.SimpleNamespace(uses_native_tools=True),
                          environment=NoEnvironment(), interactive=True, confirmation="never")
            run.allow_native_python = False
            run.messages = []
            run._out_tool_calls(
                reply=None,
                tool_calls=[{"id": "tc1", "function": {"name": "python", "arguments": '{"code": "print(1)"}'}}],
                loop=types.SimpleNamespace(direct=False),
            )
            self.assertEqual(run.messages[-1]["role"], "tool")
            self.assertIn("disabled", run.messages[-1]["content"].lower())
            self.assertIsNone(run.kernel)

            # XML <python> is also refused without starting a kernel under native tools.
            run._outcome = []
            run._out_program(
                reply=None,
                parsed=types.SimpleNamespace(program="print(1)", body="print(1)"),
                loop=types.SimpleNamespace(direct=False),
            )
            self.assertEqual(run.reason, "rejected")
            self.assertIsNone(run.kernel)
        finally:
            life.close()


_STUB_MCP_SERVER = textwrap.dedent("""
import json, sys

TOOLS = [
    {
        "name": "list_items",
        "description": "List items (read-only)",
        "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "create_item",
        "description": "Create an item (mutating)",
        "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]},
    },
    {
        "name": "secret_off_tool",
        "description": "Disabled tool",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    if "id" not in msg:
        continue
    mid, method, params = msg["id"], msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        res = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "stub", "version": "1"}}
    elif method == "tools/list":
        res = {"tools": TOOLS}
    elif method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        res = {"content": [{"type": "text", "text": json.dumps({"called": name, "args": args})}], "isError": False}
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}) + "\\n")
    sys.stdout.flush()
""").strip()


def _spawn_bridge(spec: dict) -> subprocess.Popen:
    env = {item["name"]: item["value"] for item in spec.get("env") or []}
    base_env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "COMSPEC")}
    return subprocess.Popen(
        [spec["command"], *spec.get("args", [])],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env={**base_env, **env},
    )


def _rpc(proc: subprocess.Popen, payload: dict) -> dict:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, f"bridge exited early: {proc.stderr.read() if proc.stderr else ''}"
    return json.loads(line)


class Part3ExternalMcpConnectorsInAcpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.stub_script = self.root / "stub_mcp.py"
        self.stub_script.write_text(_STUB_MCP_SERVER, encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_connector_bridge_end_to_end_filtering_plan_mode_and_revocation(self):
        revoked = {"flag": False}

        def _authorize(cfg, tool=None):
            if revoked["flag"]:
                from harness.services.mcp import McpError
                raise McpError("connector revoked")

        servers = {
            "demo-conn": {
                "connector_id": "demo-conn",
                "description": "Demo connector",
                "command": sys.executable,
                "args": [str(self.stub_script)],
                "env": {},
                "allowed_tools": ["*"],
                "read_only_tools": ["list_items"],
                "tools_off": ["secret_off_tool"],
                "timeout_seconds": 30.0,
            },
            # Adversarial name colliding with `harness-host` must be renamed cleanly!
            "harness-host": {
                "connector_id": "harness-host",
                "description": "Colliding name",
                "command": sys.executable,
                "args": [str(self.stub_script)],
                "env": {},
                "allowed_tools": ["list_items"],
                "read_only_tools": ["list_items"],
                "tools_off": [],
                "timeout_seconds": 30.0,
            },
        }
        bridge = ConnectorBridgeServer(
            servers,
            authorize=_authorize,
            directory=self.root / "services",
            read_only=True,
        )
        specs = {s["name"]: s for s in bridge.mcp_server_specs()}
        self.assertIn("demo-conn", specs)
        self.assertIn("connector-harness-host", specs)
        self.assertNotIn("harness-host", specs)

        proc = _spawn_bridge(specs["demo-conn"])
        try:
            init = _rpc(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
            self.assertEqual(init["result"]["serverInfo"]["name"], "demo-conn")

            # tools/list filters out `tools_off` (`secret_off_tool`) and preserves inputSchema.
            listed = _rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            names = [row["name"] for row in listed["result"]["tools"]]
            self.assertEqual(names, ["create_item", "list_items"])

            # Plan mode (read_only=True): read-only tool succeeds, mutating tool is refused!
            ro_call = _rpc(proc, {
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "list_items", "arguments": {"q": "abc"}},
            })
            self.assertFalse(ro_call["result"]["isError"])
            self.assertEqual(json.loads(ro_call["result"]["content"][0]["text"]), {"called": "list_items", "args": {"q": "abc"}})

            mut_blocked = _rpc(proc, {
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "create_item", "arguments": {"title": "t1"}},
            })
            self.assertTrue(mut_blocked["result"]["isError"])
            self.assertIn("Plan mode is read-only", mut_blocked["result"]["content"][0]["text"])

            # Live switch out of Plan mode -> mutating tool now succeeds!
            bridge.set_read_only(False)
            mut_ok = _rpc(proc, {
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "create_item", "arguments": {"title": "t1"}},
            })
            self.assertFalse(mut_ok["result"]["isError"])
            self.assertEqual(json.loads(mut_ok["result"]["content"][0]["text"]), {"called": "create_item", "args": {"title": "t1"}})

            # Live revocation blocks subsequent calls immediately.
            revoked["flag"] = True
            revoked_call = _rpc(proc, {
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "list_items", "arguments": {}},
            })
            self.assertTrue(revoked_call["result"]["isError"])
            err_msg = revoked_call["result"]["content"][0]["text"].lower()
            self.assertTrue("revoked" in err_msg or "no verified local policy" in err_msg, err_msg)
        finally:
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            proc.wait(timeout=5)
            bridge.close()

    def test_acp_open_session_attaches_connectors_for_owner_and_omits_for_other(self):
        connector_cfg = {
            "linear": {
                "connector_id": "linear",
                "description": "Linear",
                "command": sys.executable,
                "args": [str(self.stub_script)],
                "env": {},
                "allowed_tools": ["*"],
                "read_only_tools": [],
                "tools_off": [],
                "timeout_seconds": 30.0,
            }
        }

        def _run_open(authority: str) -> list[str]:
            seen_mcp: list[dict] = []

            class _FakeFut:
                def result(self, timeout=None):
                    return {"sessionId": "s-1", "configOptions": []}

            fake_peer = types.SimpleNamespace(
                closed=False,
                request=lambda method, params: (
                    seen_mcp.extend(params.get("mcpServers") or []) if method == "session/new" else None,
                    _FakeFut(),
                )[1],
            )
            fake_shared = types.SimpleNamespace(
                capabilities={},
                ensure_peer=lambda: fake_peer,
                register=lambda sid, handler: None,
                unregister=lambda sid, close_remote=True: None,
            )
            fake_pool = types.SimpleNamespace(get=lambda *a, **kw: fake_shared)
            cfg = types.SimpleNamespace(
                main={"agent": "acp:claude-code"},
                runtime={"mcp": connector_cfg},
            )
            run = AcpConversationRun(
                cfg, self.root / f"acp-{authority}", ["fake-acp"],
                cwd=self.root, authority=authority, peer_pool=fake_pool,
            )
            try:
                run._open_session()
                return [s["name"] for s in seen_mcp]
            finally:
                run._teardown(close_remote=False)

        self.assertEqual(_run_open("owner"), ["harness-host", "linear"])
        self.assertEqual(_run_open("other"), ["harness-host"])


if __name__ == "__main__":
    unittest.main()
