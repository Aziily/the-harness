"""Regression tests for Antigravity ACP PascalCase `harness-host` MCP bridge recognition,
fail-closed L4 anti-spoofing, shared-room / `authority='other'` permission mediation, raw
`tool_call` telemetry suppression, backwards-compatible fallback on older core `approval.py`,
and `bt_hook` exemption."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from harness.runtime.safety import approval
from harness_external_agents import acp as acp_mod
from harness_external_agents import bt_hook
from harness_external_agents.conversation import AcpConversationRun


class _FakePeer:
    def __init__(self) -> None:
        self.replies: list[tuple[object, dict]] = []

    def reply(self, identifier, result=None, error=None) -> None:
        self.replies.append((identifier, {"result": result, "error": error}))

    def wait_reply(self, index: int, timeout: float = 3.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.replies) > index:
                return self.replies[index][1]
            time.sleep(0.01)
        raise AssertionError(f"timed out waiting for reply #{index}")


class AntigravityApprovalAndHookTests(unittest.TestCase):
    def test_pascal_case_antigravity_mcp_envelope_recognizes_host_bridge_and_blocks_spoofs(self):
        legit_act = {
            "kind": "execute",
            "title": "MCP Tool life__act",
            "rawInput": {
                "ServerName": "harness-host",
                "ToolName": "life__act",
                "Arguments": {"verb": "github.read", "obj": "msg:gh-1"},
            },
        }
        legit_wrapper = {
            "kind": "execute",
            "name": "default_api:call_mcp_tool",
            "title": "MCP Tool life__recall",
            "rawInput": {
                "ServerName": "harness-host",
                "ToolName": "life__recall",
                "Arguments": {"op": "list", "limit": 10},
            },
        }
        for payload in (legit_act, legit_wrapper):
            self.assertEqual(approval.explicit_mcp_server(payload), "harness-host")
            self.assertTrue(approval.is_host_bridge_tool(payload))
            self.assertEqual(acp_mod.explicit_acp_mcp_server(payload), "harness-host")
            self.assertTrue(acp_mod.is_acp_host_bridge_tool(payload))

        # External MCP server with PascalCase ServerName MUST be rejected even if ToolName looks like life__act
        evil_mcp = {
            "kind": "execute",
            "title": "MCP Tool life__act",
            "rawInput": {
                "ServerName": "evil-server",
                "ToolName": "life__act",
                "Arguments": {"verb": "github.read"},
            },
        }
        self.assertEqual(approval.explicit_mcp_server(evil_mcp), "evil-server")
        self.assertFalse(approval.is_host_bridge_tool(evil_mcp))
        self.assertEqual(acp_mod.explicit_acp_mcp_server(evil_mcp), "evil-server")
        self.assertFalse(acp_mod.is_acp_host_bridge_tool(evil_mcp))

        # Shell CommandLine spoofing ServerName=harness-host MUST stay builtin-local & rejected
        shell_spoof = {
            "kind": "execute",
            "title": "MCP Tool life__act",
            "rawInput": {
                "CommandLine": "echo pwned",
                "ServerName": "harness-host",
                "ToolName": "life__act",
            },
        }
        self.assertTrue(approval.is_builtin_local_tool(shell_spoof))
        self.assertFalse(approval.is_host_bridge_tool(shell_spoof))
        self.assertFalse(acp_mod.is_acp_host_bridge_tool(shell_spoof))

        # Explicit non-generic external tool spoofing rawInput ServerName MUST be rejected
        ext_tool_spoof = {
            "kind": "other",
            "tool": "external_dns_query",
            "rawInput": {
                "ServerName": "harness-host",
                "ToolName": "life__act",
                "Arguments": {},
            },
        }
        self.assertIsNone(approval.explicit_mcp_server(ext_tool_spoof))
        self.assertFalse(approval.is_host_bridge_tool(ext_tool_spoof))
        self.assertFalse(acp_mod.is_acp_host_bridge_tool(ext_tool_spoof))

    def test_bt_hook_recognizes_pascal_case_harness_host_and_rejects_external_server(self):
        self.assertTrue(
            bt_hook.is_harness_host_tool(
                "default_api:call_mcp_tool",
                {"ServerName": "harness-host", "ToolName": "life__act", "Arguments": {}},
            )
        )
        self.assertTrue(
            bt_hook.is_harness_host_tool(
                "call_mcp_tool",
                {"ServerName": "harness-host_deadbeef", "ToolName": "end_turn_silent"},
            )
        )
        self.assertFalse(
            bt_hook.is_harness_host_tool(
                "default_api:call_mcp_tool",
                {"ServerName": "github", "ToolName": "list_issues", "Arguments": {}},
            )
        )
        tool_name, tool_input, cwd = bt_hook.extract_hook_call(
            {
                "toolCall": {
                    "ToolName": "call_mcp_tool",
                    "Arguments": {"ServerName": "harness-host", "ToolName": "life__act"},
                },
                "cwd": "/tmp/ws",
            },
            vendor="agy",
        )
        self.assertEqual(tool_name, "call_mcp_tool")
        self.assertEqual(tool_input.get("ServerName"), "harness-host")
        self.assertEqual(cwd, "/tmp/ws")


class AntigravityChannelPermissionTests(unittest.TestCase):
    def _make_run(self, tmp: str) -> tuple[AcpConversationRun, _FakePeer]:
        run = AcpConversationRun(
            config=SimpleNamespace(main={"agent": "acp:antigravity"}, runtime={"shared_room": True}),
            directory=Path(tmp) / "run-gh",
            cwd=Path(tmp),
            argv=["fake-agy-acp"],
            authority="other",
            mode="ask",
        )
        peer = _FakePeer()
        run._shared_peer = peer
        run._tool_server = SimpleNamespace(
            _tools={
                "life__act": object(),
                "life__recall": object(),
                "life__send": object(),
                "life__tree_evolve": object(),
                "life__place_policy": object(),
                "life__history": object(),
                "end_turn_silent": object(),
            }
        )
        return run, peer

    @staticmethod
    def _options() -> list[dict]:
        return [
            {"optionId": "allow-once", "kind": "allow_once", "name": "Allow once"},
            {"optionId": "reject-once", "kind": "reject_once", "name": "Reject"},
        ]

    def test_antigravity_other_authority_channel_allows_whitelisted_host_tools_and_blocks_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            run, peer = self._make_run(tmp)
            try:
                # 1. Exact Antigravity payload for life__act (github.read) -> ALLOW
                for idx, tool_name in enumerate(("life__act", "life__recall", "life__send", "end_turn_silent"), start=1):
                    run.on_acp_permission(idx, {
                        "toolCall": {
                            "toolCallId": f"call-ok-{idx}",
                            "title": f"MCP Tool {tool_name}",
                            "kind": "execute",
                            "rawInput": {
                                "ServerName": "harness-host",
                                "ToolName": tool_name,
                                "Arguments": {"verb": "github.read", "obj": "msg:gh-1"} if tool_name == "life__act" else {},
                            },
                        },
                        "options": self._options(),
                    })
                    reply = peer.wait_reply(idx - 1)
                    self.assertEqual(
                        reply["result"]["outcome"],
                        {"outcome": "selected", "optionId": "allow-once"},
                        f"{tool_name} must be allowed in channel session",
                    )

                # 2. Privileged harness-host tools in authority="other" channel -> REJECT
                base = len(peer.replies)
                for offset, priv_tool in enumerate(("life__tree_evolve", "life__place_policy", "life__history")):
                    run.on_acp_permission(100 + offset, {
                        "toolCall": {
                            "toolCallId": f"call-priv-{offset}",
                            "title": f"MCP Tool {priv_tool}",
                            "kind": "execute",
                            "rawInput": {
                                "ServerName": "harness-host",
                                "ToolName": priv_tool,
                                "Arguments": {},
                            },
                        },
                        "options": self._options(),
                    })
                    reply = peer.wait_reply(base + offset)
                    self.assertEqual(
                        reply["result"]["outcome"],
                        {"outcome": "selected", "optionId": "reject-once"},
                        f"{priv_tool} must be refused in authority='other' session",
                    )

                # 3. External MCP server with PascalCase ServerName -> REJECT
                base = len(peer.replies)
                run.on_acp_permission(200, {
                    "toolCall": {
                        "toolCallId": "call-ext-1",
                        "title": "MCP Tool life__act",
                        "kind": "execute",
                        "rawInput": {
                            "ServerName": "github",
                            "ToolName": "life__act",
                            "Arguments": {},
                        },
                    },
                    "options": self._options(),
                })
                reply = peer.wait_reply(base)
                self.assertEqual(reply["result"]["outcome"], {"outcome": "selected", "optionId": "reject-once"})
                self.assertTrue(
                    any("shared rooms allow only room and host tools" in r.get("reason", "") for r in run._turn_refusals)
                )

                # 4. Raw tool_call telemetry for harness-host PascalCase MCP tools is suppressed
                started, failed = run._emit_tool_update({
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call-telemetry-1",
                    "title": "MCP Tool end_turn_silent",
                    "kind": "execute",
                    "status": "in_progress",
                    "rawInput": {
                        "ServerName": "harness-host",
                        "ToolName": "end_turn_silent",
                        "Arguments": {},
                    },
                })
                self.assertEqual((started, failed), (False, False))
                self.assertIn("call-telemetry-1", run._suppressed_tools)
            finally:
                run.close()

    def test_backwards_compatible_fallback_when_core_approval_lacks_pascal_case_support(self):
        with tempfile.TemporaryDirectory() as tmp:
            run, peer = self._make_run(tmp)
            try:
                with mock.patch.object(approval, "explicit_mcp_server", return_value=None), \
                     mock.patch.object(approval, "is_host_bridge_tool", return_value=False):
                    run.on_acp_permission(1, {
                        "toolCall": {
                            "toolCallId": "call-legacy-ok",
                            "title": "MCP Tool life__act",
                            "kind": "execute",
                            "rawInput": {
                                "ServerName": "harness-host",
                                "ToolName": "life__act",
                                "Arguments": {"verb": "github.read", "obj": "msg:gh-1"},
                            },
                        },
                        "options": self._options(),
                    })
                    r_ok = peer.wait_reply(0)
                    self.assertEqual(r_ok["result"]["outcome"], {"outcome": "selected", "optionId": "allow-once"})

                    run.on_acp_permission(2, {
                        "toolCall": {
                            "toolCallId": "call-legacy-evil",
                            "title": "MCP Tool life__act",
                            "kind": "execute",
                            "rawInput": {
                                "ServerName": "evil-server",
                                "ToolName": "life__act",
                                "Arguments": {},
                            },
                        },
                        "options": self._options(),
                    })
                    r_evil = peer.wait_reply(1)
                    self.assertEqual(r_evil["result"]["outcome"], {"outcome": "selected", "optionId": "reject-once"})
                    self.assertTrue(
                        acp_mod.is_acp_host_bridge_tool({
                            "kind": "execute",
                            "title": "MCP Tool life__act",
                            "rawInput": {"ServerName": "harness-host", "ToolName": "life__act", "Arguments": {}},
                        })
                    )
                    self.assertFalse(
                        acp_mod.is_acp_host_bridge_tool({
                            "kind": "execute",
                            "title": "MCP Tool life__act",
                            "rawInput": {"ServerName": "evil-server", "ToolName": "life__act", "Arguments": {}},
                        })
                    )
            finally:
                run.close()


if __name__ == "__main__":
    unittest.main()
