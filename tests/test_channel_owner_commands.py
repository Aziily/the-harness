"""Zero-LLM owner slash commands (/status, /model, /effort) over IM private chats."""

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import helpers  # noqa: F401  (source paths)
import harness  # noqa: F401  (a checkout's packages on the import path)


class ChannelOwnerCommandsTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.env = mock.patch.dict(
            os.environ,
            {"HARNESS_HOME": self.folder.name, "HARNESS_DATA": self.folder.name},
        )
        self.env.start()
        from harness.sdk import model_list
        from harness_agent.memory.state import Identity
        from harness_agent.runtime.life import Life

        self.data_dir = Path(self.folder.name)
        model_list.models(
            self.data_dir,
            {
                "action": "save",
                "provider": "openai",
                "model": "gpt-5",
                "name": "GPT 5",
                "efforts": ["low", "medium", "high"],
                "enabled": True,
            },
        )
        model_list.models(
            self.data_dir,
            {
                "action": "save",
                "provider": "anthropic",
                "model": "claude-sonnet",
                "name": "Claude Sonnet",
                "efforts": [],
                "enabled": True,
            },
        )

        self.life = Life(Identity("default"), model=lambda *a, **k: None, orient_on_start=False)
        self.jobs = []
        self.replies = []
        self.life._submit = self.jobs.append
        self.life.channel_kinds["feishu"] = {
            "login": {"online": "feishu.online", "verb": None, "text": {}},
            "owner": None,
            "pairing": None,
            "groups": None,
            "messages": {"event": "feishu.message", "reply": "feishu.reply", "send": "feishu.send"},
        }
        self.life.logged_in["feishu"] = True
        self.life.places["feishu"] = SimpleNamespace(
            id="feishu",
            kind="space",
            presence=None,
            row={"id": "feishu", "kind": "space", "channel": "feishu"},
            online=True,
            act=lambda verb, args, target: (
                self.replies.append((verb, args["text"], target)),
                {"end": "done"},
            )[1],
        )

    def tearDown(self):
        self.life.closing.set()
        self.env.stop()
        self.folder.cleanup()

    def _emit_msg(self, text: str, *, owner: bool = True, chat: str = "private:u1",
                  message: str = "msg:1", place: str = "feishu", event: str = "feishu.message"):
        self.life._event(
            place,
            {
                "type": event,
                "source": "outside",
                "data": {
                    "text": text,
                    "message": message,
                    "owner": owner,
                    "chat": chat,
                    "addressed": True,
                },
            },
        )

    def test_status_owner_private_zero_llm(self):
        self._emit_msg("/status")
        self.assertEqual(self.jobs, [])
        self.assertEqual(len(self.replies), 1)
        verb, text, target = self.replies[0]
        self.assertEqual(verb, "feishu.reply")
        self.assertEqual(target, "msg:1")
        self.assertIn("default", text)
        self.assertIn("State: idle", text)
        self.assertIn("Model: GPT 5 (default)", text)
        self.assertIn("Effort: default", text)
        self.assertIn("Channels: 1/1 online", text)

    def test_model_list_marks_inherited_global_default(self):
        self._emit_msg("/model", message="msg:gd1")
        self.assertEqual(self.jobs, [])
        self.assertIn("* GPT 5 (openai/gpt-5)", self.replies[-1][1])
        self.assertIn("- Claude Sonnet (anthropic/claude-sonnet)", self.replies[-1][1])

    def test_status_with_bot_suffix(self):
        self._emit_msg("/status@mybot", message="msg:2")
        self.assertEqual(self.jobs, [])
        self.assertEqual(len(self.replies), 1)
        self.assertIn("State: idle", self.replies[0][1])

    def test_non_owner_and_group_chat_are_not_intercepted(self):
        # Non-owner private message must not trigger owner commands.
        self._emit_msg("/status", owner=False, chat="private:stranger", message="msg:s1")
        # Owner in a group chat must not trigger private-chat commands.
        self._emit_msg("/status", owner=True, chat="group:oc_123", message="msg:g1")
        self.assertEqual(self.replies, [])

    def test_non_command_and_other_slash_workflows_pass_through(self):
        self._emit_msg("hello there", message="msg:10")
        self._emit_msg("/plan build feature", message="msg:11")
        self.assertEqual(self.replies, [])
        self.assertEqual(len(self.jobs), 2)
        self.assertEqual(self.jobs[0].data.get("text"), "hello there")
        self.assertEqual(self.jobs[1].data.get("text"), "/plan build feature")

    def test_model_list_switch_prune_effort_and_reset(self):
        notified = []
        orig_notify = self.life.notify_model_changed

        def _spy(*args, **kwargs):
            notified.append(kwargs)
            return orig_notify(*args, **kwargs)

        self.life.notify_model_changed = _spy

        # List models
        self._emit_msg("/model", message="msg:m0")
        self.assertEqual(self.jobs, [])
        self.assertIn("openai/gpt-5", self.replies[-1][1])
        self.assertIn("anthropic/claude-sonnet", self.replies[-1][1])

        # Alias /models
        self._emit_msg("/models", message="msg:m1")
        self.assertIn("Models:", self.replies[-1][1])

        # Switch to gpt-5 and set effort high
        self._emit_msg("/model openai/gpt-5", message="msg:m2")
        self.assertIn("Model set to", self.replies[-1][1])
        self._emit_msg("/effort high", message="msg:m3")
        self.assertEqual(self.replies[-1][1], "Effort set to high.")
        self.assertEqual(self.life.identity.model_effort(), "high")

        # Switch by case-insensitive display name to model without efforts -> prunes effort
        self._emit_msg("/model claude sonnet", message="msg:m4")
        self.assertIn("Model set to", self.replies[-1][1])
        self.assertIn("effort reset to default", self.replies[-1][1])
        self.assertIsNone(self.life.identity.model_effort())
        self.assertTrue(len(notified) >= 2)

        # Unknown model fails cleanly without mutating setting
        before = self.life.identity.model_entry()
        self._emit_msg("/model does-not-exist", message="msg:m5")
        self.assertIn("Model not found", self.replies[-1][1])
        self.assertEqual(self.life.identity.model_entry(), before)

        # Reset to default
        self._emit_msg("/model default", message="msg:m6")
        self.assertIn("Model reset to default", self.replies[-1][1])
        self.assertIsNone(self.life.identity.model_entry())

    def test_disabled_model_cannot_be_selected_by_id_or_spec(self):
        from harness.sdk import model_list

        model_list.models(
            self.data_dir,
            {
                "action": "save",
                "provider": "openai",
                "model": "gpt-disabled",
                "name": "Disabled GPT",
                "efforts": ["low", "high"],
                "enabled": False,
            },
        )
        disabled_row = next(
            r for r in model_list.models(self.data_dir) if r.get("model") == "gpt-disabled"
        )
        before = self.life.identity.model_entry()

        for idx, query in enumerate(
            (disabled_row["id"], "openai/gpt-disabled", "gpt-disabled", "Disabled GPT"),
            start=1,
        ):
            self._emit_msg(f"/model {query}", message=f"msg:dis{idx}")
            self.assertIn("Model not found", self.replies[-1][1])
            self.assertEqual(self.life.identity.model_entry(), before)

    def test_model_default_prunes_incompatible_effort_and_options(self):
        from harness.sdk import model_list

        model_list.models(
            self.data_dir,
            {
                "action": "save",
                "provider": "openai",
                "model": "gpt-5-pro",
                "name": "GPT 5 Pro",
                "efforts": ["low", "medium", "high", "xhigh"],
                "options": [
                    {
                        "id": "verbosity",
                        "options": [{"value": "concise"}, {"value": "detailed"}],
                    }
                ],
                "enabled": True,
            },
        )
        notified = []
        orig_notify = self.life.notify_model_changed

        def _spy(*args, **kwargs):
            notified.append(kwargs)
            return orig_notify(*args, **kwargs)

        self.life.notify_model_changed = _spy

        self._emit_msg("/model openai/gpt-5-pro", message="msg:dp1")
        self._emit_msg("/effort xhigh", message="msg:dp2")
        self.life.identity.set_setting("model_options", {"verbosity": "detailed"}, "agent")
        self.assertEqual(self.life.identity.model_effort(), "xhigh")
        self.assertEqual(self.life.identity.model_options(), {"verbosity": "detailed"})

        # Resetting to default (openai/gpt-5, which lacks xhigh and verbosity option)
        # must prune both incompatible effort and model_options.
        self._emit_msg("/model default", message="msg:dp3")
        self.assertIn("Model reset to default", self.replies[-1][1])
        self.assertIn("effort reset to default", self.replies[-1][1])
        self.assertIsNone(self.life.identity.model_entry())
        self.assertIsNone(self.life.identity.model_effort())
        self.assertEqual(self.life.identity.model_options(), {})
        self.assertIsNone(notified[-1]["new_effort"])

    def test_effort_show_validate_and_reset(self):
        self._emit_msg("/model openai/gpt-5", message="msg:e0")
        self._emit_msg("/effort", message="msg:e1")
        self.assertIn("Current effort: default", self.replies[-1][1])
        self.assertIn("low, medium, high", self.replies[-1][1])

        # Invalid effort value rejected
        self._emit_msg("/effort turbo", message="msg:e2")
        self.assertIsNone(self.life.identity.model_effort())

        # Valid effort accepted
        self._emit_msg("/effort medium", message="msg:e3")
        self.assertEqual(self.replies[-1][1], "Effort set to medium.")
        self.assertEqual(self.life.identity.model_effort(), "medium")

        # Reset effort
        self._emit_msg("/effort default", message="msg:e4")
        self.assertEqual(self.replies[-1][1], "Effort reset to default.")
        self.assertIsNone(self.life.identity.model_effort())

        # Model without efforts rejects effort setting
        self._emit_msg("/model anthropic/claude-sonnet", message="msg:e5")
        self._emit_msg("/effort low", message="msg:e6")
        self.assertIn("does not support reasoning effort", self.replies[-1][1])
        self.assertIsNone(self.life.identity.model_effort())

    def test_send_fallback_when_channel_has_no_reply_verb(self):
        send_calls = []
        self.life.channel_kinds["sendonly"] = {
            "login": {"online": None, "verb": None, "text": {}},
            "owner": None,
            "pairing": None,
            "groups": None,
            "messages": {"event": "sendonly.message", "reply": None, "send": "sendonly.send"},
        }
        self.life.places["sendonly"] = SimpleNamespace(
            id="sendonly",
            kind="space",
            presence=None,
            row={"id": "sendonly", "kind": "space", "channel": "sendonly"},
            online=True,
            act=lambda verb, args, target: (
                send_calls.append((verb, args["text"], target)),
                {"end": "done"},
            )[1],
        )

        self._emit_msg(
            "/status",
            place="sendonly",
            event="sendonly.message",
            chat="private:u99",
            message="msg:s99",
        )
        self.assertEqual(self.jobs, [])
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(send_calls[0][0], "sendonly.send")
        self.assertEqual(send_calls[0][2], "private:u99")
        self.assertIn("State: idle", send_calls[0][1])


if __name__ == "__main__":
    unittest.main()
