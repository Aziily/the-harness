"""Contract and regression tests for per-bot access policy & L4 enforcement.

Covers:
1. `[access]` schema declaration and `check_setting` validation.
2. Sub-agent inheritance in `PoolPlace.config`, `PoolPlace.begin`, and `Agents.delegate`
   (including cross-kind, model-override, same-kind, and denied workspace/subagent refusal).
3. Complete computer/desktop gating across `desktop`, `computer`, `apps`, `display`, and
   `physical` / `screens` / `windowtools` skills.
4. Busy-chat deferred invalidation under `Life._ready` (no stale `TaskRun` kept forever).
5. ACP enforcement via `disallowedTools` and L4 `_resolve_permission` fail-closed guard
   for `web_search` (`WebSearch`, `WebFetch`) and `subagents` (`Agent`, `Task`).
6. Cross-language Python (`harness.access`) <-> JS (`bot_access.js`) policy parity.
7. `/api/agent/access` and `/api/agent/settings` (`access.*`) roundtrips & catalog SSOT.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import helpers  # noqa: F401
from harness import access as core_access, settings as core_settings


class _DummyChat:
    model = "dummy-model"
    plan = False
    prices = None
    base_url = None


class AccessSchemaAndParityTests(unittest.TestCase):
    def test_access_section_declared_and_validated_by_check_setting(self):
        from harness.sdk import check_setting

        desc = core_settings.described()
        self.assertIn("access", desc)
        for key in ("mode", "mcp", "skills", "capabilities"):
            self.assertIn(key, desc["access"])
            self.assertEqual(desc["access"][key]["page"], "access")
            self.assertEqual(desc["access"][key]["scope"], "identity")

        # Valid values pass check_setting
        self.assertEqual(check_setting("access", "mode", "selected"), "selected")
        self.assertEqual(
            check_setting("access", "mcp", {"allow": [" linear ", "linear", "gh"], "deny": []}),
            {"allow": ["gh", "linear"], "deny": []},
        )
        self.assertEqual(
            check_setting("access", "capabilities", {"desktop": False, "web_search": True}),
            {"web_search": True, "browser": True, "desktop": False, "subagents": True},
        )

        # Invalid values raise ValueError
        with self.assertRaises(ValueError):
            check_setting("access", "mode", "admin")
        with self.assertRaises(ValueError):
            check_setting("access", "mcp", {"allow": ["ok"], "extra": []})
        with self.assertRaises(ValueError):
            check_setting("access", "mcp", {"allow": "not-a-list"})
        with self.assertRaises(ValueError):
            check_setting("access", "skills", {"deny": [""]})
        with self.assertRaises(ValueError):
            check_setting("access", "capabilities", {"teleport": False})
        with self.assertRaises(ValueError):
            check_setting("access", "capabilities", {"desktop": "no"})

        # SSOT catalog exposes bilingual labels for all modes & capabilities
        cat = core_access.describe_catalog()
        self.assertEqual([m["value"] for m in cat["modes"]], ["all", "selected"])
        self.assertEqual([c["id"] for c in cat["capabilities"]], list(core_access.CAPABILITIES))
        for item in cat["capabilities"]:
            self.assertIn("en", item["title"])
            self.assertIn("zh", item["title"])
            self.assertTrue(item["key"].startswith("access.capability."))

    def test_python_js_policy_parity_vectors(self):
        repo_root = Path(__file__).resolve().parent.parent
        bot_access_js = repo_root / "packages" / "app" / "ui" / "static" / "js" / "bot_access.js"
        self.assertTrue(bot_access_js.is_file())

        vectors = [
            {"policy": None, "domain": "mcp", "name": "linear", "cap": "desktop"},
            {"policy": {}, "domain": "mcp", "name": "linear", "cap": "web_search"},
            {"policy": {"mode": "all", "mcp": {"deny": ["private-db"]}}, "domain": "mcp", "name": "private-db", "cap": "browser"},
            {"policy": {"mode": "all", "mcp": {"deny": ["private-db"]}}, "domain": "mcp", "name": "linear", "cap": "browser"},
            {"policy": {"mode": "SELECTED", "mcp": {"allow": [" linear "]}}, "domain": "mcp", "name": "linear", "cap": "subagents"},
            {"policy": {"mode": "selected", "mcp": {"allow": ["linear"]}}, "domain": "mcp", "name": "private-db", "cap": "subagents"},
            {"policy": {"mode": "selected", "skills": {"allow": ["deploy"]}}, "domain": "skills", "name": "deploy", "cap": "desktop"},
            {"policy": {"mode": "selected", "skills": {"allow": ["deploy"]}}, "domain": "skills", "name": "   ", "cap": "desktop"},
            {"policy": {"mode": "all", "capabilities": {"desktop": False, "web_search": True}}, "domain": "skills", "name": "x", "cap": "desktop"},
            {"policy": {"mode": "all", "capabilities": {"web_search": False}}, "domain": "skills", "name": "x", "cap": "web_search"},
            {"policy": {"mode": "all", "capabilities": {"browser": None}}, "domain": "skills", "name": "x", "cap": "browser"},
        ]

        py_results = [
            {
                "item": core_access.allows_item(v["policy"], v["domain"], v["name"]),
                "cap": core_access.allows_capability(v["policy"], v["cap"]),
            }
            for v in vectors
        ]

        node_script = (
            "Object.defineProperty(globalThis, 'navigator', { value: { language: 'en' }, configurable: true });"
            "globalThis.location = { search: '', href: 'http://localhost/' };"
            "globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };"
            "globalThis.document = { documentElement: {}, body: {}, createElement: () => ({}), querySelector: () => null, querySelectorAll: () => [], addEventListener() {} };"
            f"const mod = await import({json.dumps(bot_access_js.as_uri())});"
            f"const vectors = {json.dumps(vectors)};"
            "const out = vectors.map((v) => ({ item: mod.allowsAccessItem(v.policy, v.domain, v.name), cap: mod.allowsAccessCapability(v.policy, v.cap) }));"
            "console.log(JSON.stringify(out));"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"node failed: {proc.stderr}")
        js_results = json.loads(proc.stdout.strip())
        self.assertEqual(js_results, py_results)


class L4EnforcementRegressionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._prev_env = {
            "HARNESS_DATA": os.environ.get("HARNESS_DATA"),
            "HARNESS_HOME": os.environ.get("HARNESS_HOME"),
        }
        os.environ["HARNESS_DATA"] = str(self.data_dir)
        os.environ["HARNESS_HOME"] = str(self.data_dir)

    def tearDown(self):
        for k, v in self._prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _make_fake_host(self):
        from harness.host.tasks import TaskHost
        from harness.settings import Settings

        class _FakeHost(TaskHost):
            @property
            def workspaces(self):
                return self._fake_workspaces

        host = _FakeHost.__new__(_FakeHost)
        host.directory = self.data_dir
        host.settings = Settings(self.data_dir)
        host.packages = SimpleNamespace(installed=lambda: [], ensure=lambda *a, **k: None)

        class _FakeProvider:
            def extra_skills(self, kind):
                if kind == "browser":
                    return ("screens", "browser", "windowtools")
                return ("screens", "physical", "windowtools")

        class _FakeWorkspaces:
            def bench(self, kind):
                return "none"

            def provider(self, kind):
                return _FakeProvider()

            def environments(self):
                return [
                    {"value": "desktop"},
                    {"value": "apps"},
                    {"value": "display"},
                    {"value": "browser"},
                ]

            def environment(self, kind):
                return None

        host._fake_workspaces = _FakeWorkspaces()
        host.mcp_servers = lambda: {
            "linear": {"description": "Linear"},
            "private-db": {"description": "Private DB"},
        }
        host.kind = lambda kind=None: kind or "none"
        return host

    def test_desktop_denied_blocks_all_computer_kinds_and_physical_skill(self):
        from harness.host.tasks import AttachPlace

        host = self._make_fake_host()
        pol_no_desktop = core_access.normalize_access({
            "mode": "all",
            "capabilities": {"desktop": False, "browser": True, "web_search": True, "subagents": True},
        })
        pol_no_browser = core_access.normalize_access({
            "mode": "all",
            "capabilities": {"desktop": True, "browser": False, "web_search": True, "subagents": False},
        })

        attach = AttachPlace(host, server=None, run_name="run-1")
        for kind in ("desktop", "computer", "apps", "display"):
            self.assertEqual(
                attach.level(kind, {"access": pol_no_desktop}),
                ("never", False),
                f"expected desktop=False to deny AttachPlace.level({kind!r})",
            )
        # Browser remains governed by normal settings when browser=True
        self.assertNotEqual(attach.level("browser", {"access": pol_no_desktop})[0], "never")
        # Browser denied blocks browser
        self.assertEqual(attach.level("browser", {"access": pol_no_browser}), ("never", False))

        # skills_on strips physical, screens, windowtools, desktop when desktop=False
        with mock.patch("harness.bench.bench_spec", return_value=SimpleNamespace(kind="text")), \
             mock.patch("harness.packages.addons.skills", return_value=[]):
            sk_no_desktop = host.skills_on(kind="apps", agents=True, access_policy=pol_no_desktop)
            for forbidden in ("physical", "screens", "windowtools", "desktop"):
                self.assertNotIn(forbidden, sk_no_desktop["enable"])
            self.assertIn("agents", sk_no_desktop["enable"])

            sk_no_browser_sub = host.skills_on(kind="browser", agents=True, access_policy=pol_no_browser)
            self.assertNotIn("browser", sk_no_browser_sub["enable"])
            self.assertNotIn("agents", sk_no_browser_sub["enable"])

    def test_subagents_inherit_parent_access_policy_and_reject_forbidden_kinds(self):
        from harness.host.tasks import PoolPlace
        from harness.runtime.task.delegation import Agents

        host = self._make_fake_host()
        captured_calls: list[dict] = []

        def _fake_config(model=None, kind=None, profile=None, **kwargs):
            captured_calls.append({"model": model, "kind": kind, **kwargs})
            pol = kwargs.get("access_policy")
            mcps = host.mcp_servers() if kwargs.get("include_mcp", True) else {}
            if isinstance(pol, dict):
                mcps = {k: v for k, v in mcps.items() if core_access.allows_item(pol, "mcp", k)}
            rt = {
                "mcp": mcps,
                "search": None if (isinstance(pol, dict) and not core_access.allows_capability(pol, "web_search")) else {"provider": "auto"},
            }
            if isinstance(pol, dict):
                rt["access"] = pol
                if not core_access.allows_capability(pol, "desktop"):
                    rt["physical"] = {"level": "never"}
            return SimpleNamespace(runtime=rt, main={"model": model or "m1"}, environment={})

        host.config = _fake_config
        pool = PoolPlace(host, server=None, kinds=("project", "apps", "display", "desktop", "browser"), assistant=True)

        parent_pol = core_access.normalize_access({
            "mode": "selected",
            "mcp": {"allow": ["linear"], "deny": []},
            "capabilities": {"web_search": False, "browser": False, "desktop": False, "subagents": True},
        })
        parent = SimpleNamespace(
            workspace_kind="project",
            authority="owner",
            shared_room=False,
            depth=0,
            config=SimpleNamespace(runtime={"access": parent_pol}, mcp={"linear": {}}, main={}),
            base_config=SimpleNamespace(runtime={"access": parent_pol}, main={}, environment={}),
            identity={"session": "s1", "agent": "main"},
            directory=self.root / "run",
        )

        # Model override on allowed kind inherits parent's access policy cleanly
        child_cfg = pool.config(parent, "project", "other-model")
        self.assertIsNotNone(child_cfg)
        self.assertEqual(list(child_cfg.runtime["mcp"].keys()), ["linear"])
        self.assertIsNone(child_cfg.runtime["search"])
        self.assertEqual(child_cfg.runtime["access"], parent_pol)
        self.assertEqual(child_cfg.runtime["physical"], {"level": "never"})
        self.assertEqual(captured_calls[-1]["access_policy"], parent_pol)

        # Cross-kind forbidden environments are rejected by BOTH PoolPlace.config and PoolPlace.begin
        for forbidden_kind in ("browser", "desktop", "apps", "display"):
            with self.assertRaisesRegex(ValueError, "disabled by this identity's access policy"):
                pool.config(parent, forbidden_kind, None)
            child_stub = SimpleNamespace(config=SimpleNamespace(runtime={"access": parent_pol}))
            with self.assertRaisesRegex(ValueError, "disabled by this identity's access policy"):
                pool.begin(child_stub, forbidden_kind, lambda: False)

        # Agents.delegate refuses when subagents=False or when requesting forbidden kind
        agents_mgr = Agents(pool, max_depth=2)
        with self.assertRaisesRegex(ValueError, "disabled by this identity's access policy"):
            agents_mgr.delegate(parent, "open apps", workspace="apps")

        pol_no_sub = core_access.set_capability(parent_pol, "subagents", False)
        parent_no_sub = SimpleNamespace(**{**parent.__dict__, "config": SimpleNamespace(runtime={"access": pol_no_sub})})
        with self.assertRaisesRegex(ValueError, "sub-agents are disabled"):
            agents_mgr.delegate(parent_no_sub, "do task", workspace="new")

    def test_busy_chat_deferred_invalidation_under_ready_lock(self):
        from harness_agent.memory.state import Identity
        from harness_agent.runtime.life import Life

        ident = Identity("default", root=self.data_dir / "agents", create=True)
        life = Life(ident, model=lambda *a, **k: _DummyChat(), orient_on_start=False)

        closed: list[str] = []

        class _FakeSession:
            def __init__(self, label):
                self.label = label

            def close(self):
                closed.append(self.label)

        life.sessions["main"] = _FakeSession("busy-main")
        life.sessions["idle-chat"] = _FakeSession("idle-chat")
        life.busy.add("main")

        # Invalidate while "main" is busy: idle closes immediately, busy is marked stale
        life.invalidate_sessions_for_access()
        self.assertEqual(closed, ["idle-chat"])
        self.assertNotIn("idle-chat", life.sessions)
        self.assertIn("main", life.sessions)
        self.assertIn("main", life._stale_access_sessions)

        # Once the busy turn finishes (busy cleared), _session("main") closes old session and rebuilds
        with life._ready:
            life.busy.discard("main")
        rebuilt = life._session("main")
        self.assertIn("busy-main", closed)
        self.assertNotIn("main", life._stale_access_sessions)
        self.assertIsNot(rebuilt, None)
        self.assertFalse(isinstance(rebuilt, _FakeSession))

    def test_acp_enforces_web_search_and_subagents_disallowed_tools_and_permission_guard(self):
        from harness_external_agents.conversation import AcpConversationRun
        from harness_external_agents.tool_bridge import access_disallowed_builtin_tools, session_meta

        pol = core_access.normalize_access({
            "mode": "all",
            "capabilities": {"web_search": False, "subagents": False, "browser": True, "desktop": True},
        })
        disallowed = access_disallowed_builtin_tools(pol)
        self.assertEqual(set(disallowed), {"WebSearch", "WebFetch", "Agent", "Task"})

        meta_claude = session_meta("claude-code", ("*",), disallowed_tools=disallowed)
        self.assertEqual(set(meta_claude["claudeCode"]["options"]["disallowedTools"]), {"WebSearch", "WebFetch", "Agent", "Task"})
        self.assertEqual(set(meta_claude["disallowedTools"]), {"WebSearch", "WebFetch", "Agent", "Task"})

        meta_generic = session_meta("codex", ("*",), disallowed_tools=disallowed)
        self.assertEqual(set(meta_generic["disallowedTools"]), {"WebSearch", "WebFetch", "Agent", "Task"})

        # Verify AcpConversationRun._session_meta and _resolve_permission fail closed
        run = AcpConversationRun.__new__(AcpConversationRun)
        run.agent = "claude-code"
        run.config = SimpleNamespace(runtime={"access": pol})
        run.authority = "owner"
        run.shared_room = False
        run.is_worker = False
        run._tool_server = None
        run._bt_hook_session = None
        run._host_tools = {}
        run.workspace_tools = {}
        run.mcp_servers = {}
        run.environment = {}
        run.directory = self.root / "acp-run"
        run.directory.mkdir(parents=True, exist_ok=True)
        run._lock = __import__("threading").RLock()
        run._turn_refusals = []
        run._tool_calls = {}
        run._seen_tool_calls = {}
        run._pending_permissions = set()
        run._closing = False
        run._cancelling = False
        approval_called = []
        run.approval_handler = lambda req: (approval_called.append(req) or (True, "ok"))
        run.trace = SimpleNamespace(emit=lambda *a, **k: None)
        replies = []
        run._reply_permission = lambda ident, opt: replies.append((ident, opt))

        smeta = run._session_meta()
        self.assertEqual(set(smeta["claudeCode"]["options"]["disallowedTools"]), {"WebSearch", "WebFetch", "Agent", "Task"})
        self.assertTrue(run._is_dedicated_peer())

        # Permission requests for web search / fetch and sub-agent tools must be hard-rejected
        # without calling approval_handler, including underscored names & ACP fetch kind.
        blocked_calls = [
            {"toolCallId": "tc-1", "title": "WebSearch", "kind": "tool"},
            {"toolCallId": "tc-2", "title": "WebFetch", "kind": "tool"},
            {"toolCallId": "tc-3", "title": "Task", "kind": "tool"},
            {"toolCallId": "tc-4", "title": "Agent", "kind": "tool"},
            {"toolCallId": "tc-5", "name": "search_web", "title": "Search docs", "kind": "tool"},
            {"toolCallId": "tc-6", "title": "Read page", "kind": "tool", "rawInput": {"toolName": "read_url_content"}},
            {"toolCallId": "tc-7", "title": "Query", "kind": "tool", "rawInput": {"ToolName": "google_web_search"}},
            {"toolCallId": "tc-8", "name": "invoke_subagent", "title": "Helper", "kind": "tool"},
            {"toolCallId": "tc-9", "title": "https://example.com", "kind": "fetch"},
            {"toolCallId": "tc-10", "title": "Task: explore repo", "kind": "tool"},
        ]
        for idx, tc in enumerate(blocked_calls, start=1):
            run._resolve_permission(
                idx,
                {
                    "toolCall": tc,
                    "options": [
                        {"optionId": "allow", "kind": "allow_once"},
                        {"optionId": "deny", "kind": "reject_once"},
                    ],
                },
            )
        self.assertEqual(approval_called, [])
        self.assertEqual(replies, [(i, "deny") for i in range(1, len(blocked_calls) + 1)])
        self.assertEqual(len(run._turn_refusals), len(blocked_calls))

        # Unrelated local file/shell tools mentioning "agent", "task", "fetch", or "subagent" in
        # paths or commands must NOT be falsely refused by the access-policy guard.
        allowed_calls = [
            {"toolCallId": "ok-1", "title": "Edit packages/agent/harness_agent/host.py", "kind": "edit"},
            {"toolCallId": "ok-2", "title": "Read src/harness/runtime/task/delegation.py", "kind": "read"},
            {"toolCallId": "ok-3", "title": "Run git fetch origin", "kind": "execute"},
            {"toolCallId": "ok-4", "title": "Bash: git fetch --all", "kind": "tool"},
            {"toolCallId": "ok-5", "title": "Read tests/test_subagent_delegation.py", "kind": "read"},
            {"toolCallId": "ok-6", "title": "Edit packages/agent/README.md", "kind": "tool"},
        ]
        base_idx = len(blocked_calls) + 1
        for offset, tc in enumerate(allowed_calls):
            run._resolve_permission(
                base_idx + offset,
                {
                    "toolCall": tc,
                    "options": [
                        {"optionId": "allow", "kind": "allow_once"},
                        {"optionId": "deny", "kind": "reject_once"},
                    ],
                },
            )
        self.assertEqual(len(approval_called), len(allowed_calls))
        self.assertEqual(
            replies[len(blocked_calls):],
            [(base_idx + i, "allow") for i in range(len(allowed_calls))],
        )
        self.assertEqual(len(run._turn_refusals), len(blocked_calls))

    def test_access_api_and_settings_roundtrip(self):
        from harness_agent import host as agent_host
        from harness_agent.memory import state as agent_state
        from harness_agent.runtime.life import Life

        bot_a = agent_state.Identity("default", root=self.data_dir / "agents", create=True)
        bot_b = agent_state.create("public-helper", display="Public Helper", root=self.data_dir / "agents", access_mode="selected")

        life_a = Life(bot_a, model=lambda *a, **k: _DummyChat(), orient_on_start=False)
        life_b = Life(bot_b, model=lambda *a, **k: _DummyChat(), orient_on_start=False)

        agent_svc = SimpleNamespace(
            lives={"default": life_a, "public-helper": life_b},
            life=lambda ident=None: {"default": life_a, "public-helper": life_b}[ident or "default"],
        )
        app_obj = SimpleNamespace(
            directory=self.data_dir,
            skills=lambda: {"skills": [{"name": "checklist", "on": True}]},
            workspaces=SimpleNamespace(environments=lambda: [{"value": "apps"}]),
            _has_browser_provider=lambda: True,
        )
        srv = SimpleNamespace(app=app_obj, background={"agent": agent_svc})

        snap = agent_host.access(srv, {"identity": "public-helper"})
        self.assertEqual(snap["access"]["mode"], "selected")
        self.assertTrue(snap["capabilities"]["desktop"]["global_on"])
        self.assertEqual([c["id"] for c in snap["catalog"]["capabilities"]], list(core_access.CAPABILITIES))

        agent_host.access(srv, {"identity": "public-helper", "action": "set_item", "domain": "mcp", "name": "linear", "allowed": True})
        self.assertTrue(core_access.allows_item(bot_b.access_policy(), "mcp", "linear"))

        agent_host.access(srv, {"identity": "public-helper", "action": "set_capability", "capability": "desktop", "allowed": False})
        self.assertFalse(core_access.allows_capability(bot_b.access_policy(), "desktop"))

        # TUI /api/agent/settings parity path
        agent_host.settings(srv, {"identity": "public-helper", "key": "access.capability.web_search", "value": False})
        self.assertFalse(core_access.allows_capability(bot_b.access_policy(), "web_search"))

    def test_concurrent_capability_writes_and_strict_boolean_validation(self):
        import threading
        from harness.sdk import Problem
        from harness_agent import host as agent_host
        from harness_agent.memory import state as agent_state

        ident = agent_state.Identity("race_bot", root=self.data_dir / "agents", create=True)
        app_obj = SimpleNamespace(
            directory=self.data_dir,
            skills=lambda: {"skills": [{"name": "checklist", "on": True}]},
            workspaces=SimpleNamespace(environments=lambda: [{"value": "apps"}]),
            _has_browser_provider=lambda: True,
        )
        live = SimpleNamespace(identity=ident, invalidate_sessions_for_access=lambda: None)
        agent_svc = SimpleNamespace(
            lives={ident.id: live},
            life=lambda ident_id=None: live,
        )
        srv = SimpleNamespace(app=app_obj, background={"agent": agent_svc})

        # 1. Reject non-boolean values (e.g. "false", 0, 1) across both endpoints
        agent_host.access(srv, {
            "identity": ident.id, "action": "set_capability",
            "capability": "desktop", "allowed": False,
        })
        for bad in ("false", "true", 0, 1, "0"):
            with self.assertRaises(Problem):
                agent_host.access(srv, {
                    "identity": ident.id, "action": "set_capability",
                    "capability": "desktop", "allowed": bad,
                })
            with self.assertRaises(Problem):
                agent_host.access(srv, {
                    "identity": ident.id, "action": "set_item",
                    "domain": "mcp", "name": "linear", "allowed": bad,
                })
            with self.assertRaises(Problem):
                agent_host.settings(srv, {
                    "identity": ident.id, "key": "access.capability.web_search", "value": bad,
                })
        self.assertFalse(ident.access_policy()["capabilities"]["desktop"])

        # 2. 10/10 synchronized concurrent capability disables preserve both writes
        for _ in range(10):
            agent_host.access(srv, {
                "identity": ident.id, "action": "set_capability",
                "capability": "desktop", "allowed": True,
            })
            agent_host.access(srv, {
                "identity": ident.id, "action": "set_capability",
                "capability": "browser", "allowed": True,
            })
            barrier = threading.Barrier(2)
            errors = []

            def toggle(cap_name):
                try:
                    barrier.wait(timeout=5)
                    agent_host.access(srv, {
                        "identity": ident.id, "action": "set_capability",
                        "capability": cap_name, "allowed": False,
                    })
                except BaseException as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=toggle, args=("desktop",))
            t2 = threading.Thread(target=toggle, args=("browser",))
            t1.start(); t2.start()
            t1.join(timeout=5); t2.join(timeout=5)
            self.assertEqual(errors, [])
            caps = ident.access_policy()["capabilities"]
            self.assertFalse(caps["desktop"])
            self.assertFalse(caps["browser"])

        # 3. Shared access_policy_lock is safely re-entrant on the same thread
        with agent_state.access_policy_lock(ident):
            with agent_state.access_policy_lock(ident):
                agent_host.access(srv, {
                    "identity": ident.id, "action": "set_capability",
                    "capability": "desktop", "allowed": True,
                })
        self.assertTrue(ident.access_policy()["capabilities"]["desktop"])


if __name__ == "__main__":
    unittest.main()
