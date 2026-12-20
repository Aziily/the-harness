"""Offline contract tests for multi-dialect /v1/models reasoning effort discovery (Issue #826 Phase 1)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from harness import onboarding, providers, settings
from harness.host.tasks import TaskHandler, TaskHost
from harness.runtime.decision.model import effort_fields


def _fake_response(payload: dict):
    raw = io.BytesIO(json.dumps(payload).encode("utf-8"))
    raw.__enter__ = lambda self=raw: self
    raw.__exit__ = lambda *_args: False
    return raw


class CatalogDialectDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.directory = Path(self._tmp.name)
        onboarding._OFFERED.clear()

    def tearDown(self):
        onboarding._OFFERED.clear()
        self._tmp.cleanup()

    def test_multi_dialect_effort_default_and_modalities_extraction(self):
        cases = [
            (
                "openrouter_explicit_and_default",
                "openrouter",
                None,
                {
                    "id": "openai/o3",
                    "reasoning": {"supported_efforts": ["low", "medium", "high"], "default_effort": "medium"},
                    "architecture": {"input_modalities": ["text", "image"]},
                },
                ["low", "medium", "high"],
                "medium",
                True,
            ),
            (
                "openrouter_null_and_mandatory",
                "openrouter",
                None,
                {
                    "id": "anthropic/claude-opus-4",
                    "reasoning": {"supported_efforts": None, "mandatory": True, "default_effort": "high"},
                    "architecture": {"input_modalities": ["text"]},
                },
                ["max", "xhigh", "high", "medium", "low", "minimal"],
                "high",
                False,
            ),
            (
                "magpie_reasoning_levels_and_top_modalities",
                "custom",
                "http://127.0.0.1:8080/v1",
                {
                    "id": "gpt-5.2",
                    "reasoning_levels": ["low", "thinking_high", "low", "", "bad level!", 123],
                    "default_reasoning_effort": "thinking_high",
                    "modalities": ["text", "image"],
                },
                ["low", "thinking_high"],
                "thinking_high",
                True,
            ),
            (
                "magpie_supported_reasoning_levels_objects",
                "custom",
                "http://127.0.0.1:8080/v1",
                {
                    "id": "claude-sonnet-4.6",
                    "supported_reasoning_levels": [
                        {"effort": "minimal"},
                        {"effort": "high"},
                        {"effort": "bad!"},
                        {"effort": "minimal"},
                        "not-a-dict",
                    ],
                    "modalities": {"input": ["text"], "output": ["text"]},
                },
                ["minimal", "high"],
                None,
                False,
            ),
            (
                "litellm_model_info_and_invalid_default_ignored",
                "custom",
                "https://gw.example/v1",
                {
                    "id": "deepseek-r1",
                    "model_info": {"reasoning_effort_levels": ["low", "high"]},
                    "default_reasoning_effort": "xhigh",
                },
                ["low", "high"],
                None,
                None,
            ),
            (
                "generic_reasoning_efforts_dialect",
                "custom",
                "https://gw.example/v1",
                {
                    "id": "qwen3-think",
                    "reasoning_efforts": ["low", "medium"],
                    "default_reasoning_effort": "default",
                },
                ["low", "medium"],
                None,
                None,
            ),
            (
                "silent_custom_gateway_yields_empty",
                "custom",
                "http://127.0.0.1:11434/v1",
                {"id": "llama3.3"},
                [],
                None,
                None,
            ),
            (
                "non_openrouter_null_supported_efforts_does_not_expand",
                "custom",
                "http://127.0.0.1:8080/v1",
                {"id": "custom-null", "reasoning": {"supported_efforts": None}, "modalities": []},
                [],
                None,
                None,
            ),
        ]

        for label, provider_id, base_url, item, exp_efforts, exp_default, exp_images in cases:
            with self.subTest(label):
                with mock.patch("harness.providers.open_url", return_value=_fake_response({"data": [item]})):
                    rows = providers.catalog(self.directory, provider_id, base_url=base_url, key="sk-test")
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(row["efforts"], exp_efforts)
                self.assertEqual(row.get("effort_default"), exp_default)
                if exp_images is None:
                    self.assertNotIn("images", row)
                else:
                    self.assertIs(row["images"], exp_images)

    def test_builtin_provider_falls_back_to_effort_levels_when_catalog_omits_metadata(self):
        payload = {"data": [{"id": "o3"}]}
        with mock.patch("harness.providers.open_url", return_value=_fake_response(payload)):
            rows = providers.catalog(self.directory, "openai", key="sk-test")
        self.assertEqual(rows[0]["efforts"], ["low", "medium", "high"])

    def test_onboarding_describe_propagates_valid_http_effort_default(self):
        entry = {"provider": "custom", "model": "gpt-5.2", "base_url": "http://127.0.0.1:8080/v1"}
        found = {
            "models": [
                {
                    "id": "gpt-5.2",
                    "name": "GPT 5.2",
                    "efforts": ["low", "thinking_high"],
                    "effort_default": "thinking_high",
                    "images": True,
                }
            ],
            "efforts": [],
        }
        described = onboarding._describe_from_found(entry, found)
        self.assertEqual(described["efforts"], ["low", "thinking_high"])
        self.assertEqual(described["effort_default"], "thinking_high")
        self.assertIs(described["images"], True)

        # Invalid effort_default not in efforts must be dropped
        found_bad = {
            "models": [{"id": "gpt-5.2", "name": "GPT 5.2", "efforts": ["low"], "effort_default": "high"}],
            "efforts": [],
        }
        self.assertNotIn("effort_default", onboarding._describe_from_found(entry, found_bad))


class RefreshPreservationAndSettingsContractTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.directory = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {"HARNESS_DATA": str(self.directory), "HARNESS_LLM_API_KEY": "sk-local"},
        )
        self._env.start()
        self.app = TaskHost(self.directory)

    def tearDown(self):
        self.app.close()
        self._env.stop()
        self._tmp.cleanup()

    def test_describe_preserves_manual_efforts_on_silent_gateway_and_updates_when_advertised(self):
        saved = self.app.models({
            "action": "save",
            "provider": "custom",
            "model": "local-think",
            "base_url": "http://127.0.0.1:8080/v1",
            "name": "Local Think",
            "efforts": ["low", "thinking_high"],
            "effort_default": "low",
        })
        entry_id = next(row["id"] for row in saved if row["model"] == "local-think")
        said = []
        handler = SimpleNamespace(server=SimpleNamespace(app=self.app), _json=said.append)

        # Silent gateway returns [] -> existing manual efforts & effort_default stay intact.
        silent_found = {"models": [{"id": "local-think", "name": "Local Think", "efforts": []}], "efforts": []}
        with mock.patch("harness.onboarding.offered", return_value=silent_found):
            TaskHandler.post_app_models(handler, {"action": "describe", "id": entry_id})
        row_after_silent = next(r for r in self.app.models() if r["id"] == entry_id)
        self.assertEqual(row_after_silent["efforts"], ["low", "thinking_high"])
        self.assertEqual(row_after_silent.get("effort_default"), "low")

        # Gateway later advertises non-empty efforts with a new default -> updates cleanly.
        updated_found = {
            "models": [
                {
                    "id": "local-think",
                    "name": "Local Think",
                    "efforts": ["minimal", "high"],
                    "effort_default": "high",
                }
            ],
            "efforts": [],
        }
        with mock.patch("harness.onboarding.offered", return_value=updated_found):
            TaskHandler.post_app_models(handler, {"action": "describe", "id": entry_id})
        row_after_update = next(r for r in self.app.models() if r["id"] == entry_id)
        self.assertEqual(row_after_update["efforts"], ["minimal", "high"])
        self.assertEqual(row_after_update.get("effort_default"), "high")

        # Gateway advertises non-empty efforts without effort_default -> clears stale default.
        cleared_default_found = {
            "models": [{"id": "local-think", "name": "Local Think", "efforts": ["medium", "xhigh"]}],
            "efforts": [],
        }
        with mock.patch("harness.onboarding.offered", return_value=cleared_default_found):
            TaskHandler.post_app_models(handler, {"action": "describe", "id": entry_id})
        row_after_clear = next(r for r in self.app.models() if r["id"] == entry_id)
        self.assertEqual(row_after_clear["efforts"], ["medium", "xhigh"])
        self.assertNotIn("effort_default", row_after_clear)

    def test_custom_model_effort_wire_format_and_global_settings_nonstandard_id(self):
        # Save a custom model with a non-standard effort ID and verify TaskHost config + validation.
        saved = self.app.models({
            "action": "save",
            "provider": "custom",
            "model": "gpt-5.2",
            "base_url": "http://127.0.0.1:8080/v1",
            "name": "GPT 5.2",
            "efforts": ["low", "thinking_high"],
        })
        choice = next(row for row in saved if row["model"] == "gpt-5.2")
        cfg = self.app.config(None, "none", choice=choice, effort="thinking_high")
        self.assertEqual(cfg.main.get("reasoning_effort"), "thinking_high")
        with self.assertRaisesRegex(ValueError, "does not offer that reasoning effort"):
            self.app.start(None, "hi", model_entry=choice["id"], reasoning_effort="unsupported")

        # Generic openai_chat forwards reasoning_effort verbatim.
        self.assertEqual(
            effort_fields("openai_chat", "http://127.0.0.1:8080/v1", "gpt-5.2", "thinking_high", 4096),
            {"reasoning_effort": "thinking_high"},
        )

        # Global settings accepts non-standard valid_effort() IDs without breaking schema choices.
        store = settings.Settings(self.directory)
        store.update({"model": {"reasoning_effort": "thinking_high"}})
        self.assertEqual(store.get()["model"]["reasoning_effort"], "thinking_high")
        self.assertEqual(
            settings.described()["model"]["reasoning_effort"]["choices"],
            ["default", "none", "minimal", "low", "medium", "high", "xhigh", "max"],
        )
        for bad in ("", "   ", "bad effort!", 123, "a" * 65):
            with self.assertRaises(ValueError):
                settings.check("model", "reasoning_effort", bad)

    def test_save_action_updates_custom_efforts_and_prunes_stale_effort_default(self):
        saved = self.app.models({
            "action": "save",
            "provider": "custom",
            "model": "gateway-think",
            "base_url": "http://127.0.0.1:8080/v1",
            "name": "Gateway Think",
            "images": False,
            "context_window": 131072,
            "efforts": ["low", "high"],
            "effort_default": "high",
        })
        row = next(r for r in saved if r["model"] == "gateway-think")
        self.assertEqual(row["efforts"], ["low", "high"])
        self.assertEqual(row.get("effort_default"), "high")

        # Updating efforts without "high" preserves unrelated metadata and prunes stale effort_default.
        updated = self.app.models({**row, "action": "save", "efforts": ["low", "deep_think"]})
        row2 = next(r for r in updated if r["id"] == row["id"])
        self.assertEqual(row2["efforts"], ["low", "deep_think"])
        self.assertNotIn("effort_default", row2)
        self.assertEqual(row2["base_url"], "http://127.0.0.1:8080/v1")
        self.assertIs(row2["images"], False)
        self.assertEqual(row2["context_window"], 131072)

        # Clearing efforts to [] works cleanly.
        cleared = self.app.models({**row2, "action": "save", "efforts": []})
        row3 = next(r for r in cleared if r["id"] == row["id"])
        self.assertEqual(row3["efforts"], [])


if __name__ == "__main__":
    unittest.main()
