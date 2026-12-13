"""SSOT contract & regression tests for Ghost Bot Optimize recommendations across
the Python engine (`harness_agent.identity.optimize`), agent host API (`GET /api/agent/optimize`),
Desktop GUI (`packages/app/ui/static/js/optimize.js`), and Terminal TUI (`src/harness/tui/settings.py`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT / "src"), str(_ROOT / "packages" / "agent")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness import onboarding as core_onboarding, settings as core_settings
from harness_agent import host as agent_host
from harness_agent.identity import optimize as opt
from harness_agent.memory import state as agent_state
from harness_agent.memory.state import Identity
from harness_agent.runtime.life import Life


class _DummyChat:
    model = "fake-model"

    def complete(self, messages, **kwargs):
        return {"text": "ok"}


class _DummyServer:
    def __init__(self, life: Life, data_dir: Path):
        self._life = life
        self.background = {"agent": self}
        self.app = type("App", (), {"directory": data_dir})()

    def life(self, name: str) -> Life:
        if name == self._life.identity.id:
            return self._life
        raise KeyError(name)


class TestOptimizeEngineSSOT(unittest.TestCase):
    def test_is_identity_optimizable(self):
        self.assertFalse(opt.is_identity_optimizable(None))
        self.assertFalse(opt.is_identity_optimizable({"id": "default", "moved": True}, onboarded=True))
        self.assertFalse(opt.is_identity_optimizable({"id": "default"}, onboarded=False))
        self.assertTrue(opt.is_identity_optimizable({"id": "default"}, onboarded=True))
        self.assertTrue(opt.is_identity_optimizable({"id": "coder"}, onboarded=False))
        self.assertFalse(opt.is_identity_optimizable({"id": "coder", "moved": True}, onboarded=True))

    def test_pick_lightweight_review_model(self):
        models_list = [
            {"id": "m-opus", "provider": "anthropic", "model": "claude-opus-4-6", "model_name": "Claude Opus 4.6", "enabled": True},
            {"id": "m-haiku-off", "provider": "anthropic", "model": "claude-haiku-4-5", "model_name": "Claude Haiku 4.5", "enabled": False},
            {"id": "m-haiku", "provider": "anthropic", "model": "claude-haiku-4-5", "model_name": "Claude Haiku 4.5", "enabled": True},
            {"id": "m-flash", "provider": "gemini", "model": "gemini-2.5-flash", "model_name": "Gemini 2.5 Flash", "enabled": True},
        ]
        picked = opt.pick_lightweight_review_model(models_list, models_list[0])
        self.assertIsNotNone(picked)
        self.assertEqual(picked["id"], "m-haiku")
        # Already lightweight -> None
        self.assertIsNone(opt.pick_lightweight_review_model(models_list, models_list[2]))
        # Cross-provider ignored
        self.assertIsNone(opt.pick_lightweight_review_model([models_list[0], models_list[3]], models_list[0]))
        # Price-based detection when names carry no tier keyword
        priced = [
            {"id": "p-big", "provider": "custom", "model": "model-alpha", "prices": {"input": 10}},
            {"id": "p-cheap", "provider": "custom", "model": "model-beta", "prices": {"input": 2}},
        ]
        self.assertEqual(opt.pick_lightweight_review_model(priced, priced[0])["id"], "p-cheap")

    def test_build_recommendations_covers_all_six_rules_and_ssot_schema_labels(self):
        schema = opt.identity_settings_schema()
        models_list = [
            {"id": "m-opus", "provider": "anthropic", "model": "claude-opus-4-6", "model_name": "Claude Opus 4.6"},
            {"id": "m-haiku", "provider": "anthropic", "model": "claude-haiku-4-5", "model_name": "Claude Haiku 4.5"},
        ]
        # 1. Fresh onboarded bot: review_model + daily_budget + proactive -> learn_only (zh labels from settings SSOT)
        fresh = opt.build_recommendations(
            values={
                "agent.model": "m-opus",
                "agent.proactive": "on",
                "agent.daily_budget": 0,
                "agent.reserve": 0,
                "agent.stale_hours": 0,
                "learning.mode": "on",
                "learning.review_model": "",
                "learning.admission": "fixture",
            },
            schema=schema,
            models_list=models_list,
            budget_available=True,
            places_count=0,
            channels_count=0,
            waiting_skills_count=0,
            has_desktop_place=False,
            lang="zh",
        )
        self.assertEqual([r["key"] for r in fresh], ["learning.review_model", "agent.daily_budget", "agent.proactive"])
        self.assertEqual(fresh[0]["recommended_value"], "m-haiku")
        self.assertEqual(fresh[0]["from_label"], "Claude Opus 4.6")
        self.assertEqual(fresh[0]["to_label"], "Claude Haiku 4.5")
        self.assertEqual(fresh[1]["recommended_value"], 2)
        self.assertEqual(fresh[1]["from_label"], "不限")
        self.assertEqual(fresh[1]["to_label"], "$2.00")
        self.assertEqual(fresh[2]["recommended_value"], "learn_only")
        self.assertEqual(fresh[2]["from_label"], "打开")
        self.assertEqual(fresh[2]["to_label"], "只为学习")

        # 2. Active bot with workspace, $4 budget, no reserve, stale_hours=0, waiting skills, no desktop
        active = opt.build_recommendations(
            values={
                "agent.model": "m-opus",
                "agent.proactive": "on",
                "agent.daily_budget": 4,
                "agent.reserve": 0,
                "agent.stale_hours": 0,
                "learning.mode": "on",
                "learning.review_model": "m-haiku",
                "learning.admission": "fixture",
            },
            schema=schema,
            models_list=models_list,
            budget_available=True,
            places_count=1,
            channels_count=0,
            waiting_skills_count=2,
            has_desktop_place=False,
            lang="en",
        )
        self.assertEqual([r["key"] for r in active], ["agent.reserve", "agent.stale_hours", "learning.admission"])
        self.assertEqual(active[0]["recommended_value"], 1.0)
        self.assertEqual(active[0]["to_label"], "$1.00")
        self.assertEqual(active[1]["recommended_value"], 6)
        self.assertEqual(active[2]["recommended_value"], "own_test")

        # 3. ACP bot suppresses budget and reserve recommendations
        acp = opt.build_recommendations(
            values={"agent.proactive": "on", "agent.daily_budget": 0, "agent.reserve": 0, "learning.mode": "off"},
            schema=schema,
            budget_available=False,
            places_count=1,
            channels_count=0,
            lang="en",
        )
        self.assertEqual([r["key"] for r in acp], ["agent.stale_hours"])

        # 4. Physical desktop suppresses learning.admission -> own_test
        desktop = opt.build_recommendations(
            values={"agent.proactive": "off", "learning.mode": "on", "learning.admission": "fixture"},
            schema=schema,
            budget_available=False,
            places_count=1,
            waiting_skills_count=3,
            has_desktop_place=True,
            lang="en",
        )
        self.assertEqual(desktop, [])

    def test_derive_recommended_bot_name_handles_chinese_and_english_punctuation(self):
        # Chinese punctuation after name (comma, period, colon, parens, semicolon, enumeration comma, dash, ellipsis)
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="你是 Nova，一位冷静的助手。", avatar_preset="ghost-sky"), "Nova")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="# Soul\n你是 小林。\n- 冷静", avatar_preset="ghost-sky"), "小林")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="你是 Nova：负责代码审查。", avatar_preset="ghost-sky"), "Nova")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="你是 Nova（代码助手）。", avatar_preset="ghost-sky"), "Nova")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="你是 Nova；安静且严谨。", avatar_preset="ghost-sky"), "Nova")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="你是 Nova、开发者。", avatar_preset="ghost-sky"), "Nova")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="你是 Nova——专注工程。", avatar_preset="ghost-sky"), "Nova")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="你是 Nova…", avatar_preset="ghost-sky"), "Nova")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="- 你是 Nova，一个助手。", avatar_preset="ghost-sky"), "Nova")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="你是 **Nova**，冷静。", avatar_preset="ghost-sky"), "Nova")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="你是「Nova」，冷静。", avatar_preset="ghost-sky"), "Nova")
        # English & mixed Chinese punctuation + metadata lines
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="# Soul\nYou are Atlas.\n- Calm", avatar_preset="ghost-sky"), "Atlas")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="You are Nova，一个冷静的助手。", avatar_preset="ghost-sky"), "Nova")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="- **Name**: Jarvis\n- Direct", avatar_preset="ghost-sky"), "Jarvis")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="名字：小林，负责文档", avatar_preset="ghost-sky"), "小林")
        # Generic self-descriptions fall back deterministically to avatar preset palette
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="你是一个有耐心的助手。", avatar_preset="ghost-lavender"), "Iris")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="You are a helpful assistant.", avatar_preset="ghost-mint"), "Sage")
        self.assertEqual(opt.derive_recommended_bot_name(soul_text="", avatar_preset="ghost-sky"), "Aero")

    def test_sanitize_shorten_and_zero_token_name_workspace_folder_recommendations(self):
        self.assertEqual(opt.sanitize_workspace_bot_name("小林 / Code Bot"), "小林-Code-Bot")
        self.assertEqual(opt.sanitize_workspace_bot_name("  ..Nova..  "), "Nova")
        self.assertEqual(opt.sanitize_workspace_bot_name("///", "fallback-id"), "fallback-id")
        self.assertEqual(opt.shorten_home_path("/Users/alex/.harness/workspaces/Nova", "/Users/alex"), "~/.harness/workspaces/Nova")
        self.assertEqual(opt.shorten_home_path("/tmp/custom/workspaces/Nova", "/Users/alex"), "/tmp/custom/workspaces/Nova")

        schema = opt.identity_settings_schema()
        recs = opt.build_recommendations(
            values={"agent.proactive": "on", "agent.daily_budget": 2, "agent.reserve": 0.5, "learning.mode": "off"},
            schema=schema,
            budget_available=True,
            places_count=0,
            channels_count=0,
            identity_id="default",
            identity_name="default",
            soul_text="# Soul\n你是 Nova，冷静直接。",
            avatar_preset="ghost-sky",
            workspaces_root="/Users/alex/.harness/workspaces",
            current_workspace_path="/Users/alex/.harness/agents/default/workspace",
            home_dir="/Users/alex",
            folder_places_count=0,
            lang="zh",
        )
        self.assertEqual([(r["key"], r["action_kind"]) for r in recs], [
            ("identity.name", "rename"),
            ("agent.workspace_path", "move"),
            ("places.folder", "pick_project"),
            ("agent.proactive", "accept"),
        ])
        self.assertEqual(recs[0]["from_label"], "default")
        self.assertEqual(recs[0]["to_label"], "Nova")
        self.assertEqual(recs[1]["from_label"], "~/.harness/agents/default/workspace")
        self.assertEqual(recs[1]["to_label"], "~/.harness/workspaces/default")
        self.assertEqual(recs[2]["from_label"], "未连接")
        self.assertEqual(recs[2]["to_label"], "")

        # Collision with another bot's workspace path disambiguates with identity_id suffix
        disamb = opt.build_recommendations(
            values={"agent.proactive": "off", "learning.mode": "off"},
            schema=schema,
            identity_id="work",
            identity_name="Nova",
            soul_text="你是 Nova，工作助手。",
            workspaces_root="/Users/alex/.harness/workspaces",
            current_workspace_path="/Users/alex/.harness/agents/work/workspace",
            used_workspace_paths=["/Users/alex/.harness/workspaces/Nova"],
            home_dir="/Users/alex",
            folder_places_count=1,
            lang="en",
        )
        self.assertEqual(len(disamb), 1)
        self.assertEqual(disamb[0]["key"], "agent.workspace_path")
        self.assertEqual(disamb[0]["recommended_value"], "/Users/alex/.harness/workspaces/Nova-work")


class TestOptimizeHostAndParityContract(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.home_dir = self.root / "home"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self._old_data = os.environ.get("HARNESS_DATA")
        self._old_home = os.environ.get("HARNESS_HOME")
        os.environ["HARNESS_DATA"] = str(self.data_dir)
        os.environ["HARNESS_HOME"] = str(self.home_dir)
        if hasattr(core_settings, "reload"):
            core_settings.reload()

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

    def test_host_optimize_endpoint_respects_onboarding_and_live_settings(self):
        ident = Identity("default")
        (ident.directory / "SOUL.md").write_text("# Soul\n你是 Nova，一位冷静可靠的助手。\n", encoding="utf-8")
        # Write two Anthropic models so review_model recommendation triggers
        (self.data_dir / "models.json").write_text(
            json.dumps([
                {"provider": "anthropic", "model": "claude-opus-4-6", "name": "Claude Opus 4.6", "enabled": True},
                {"provider": "anthropic", "model": "claude-haiku-4-5", "name": "Claude Haiku 4.5", "enabled": True},
            ]),
            encoding="utf-8",
        )
        life = Life(ident, model=lambda *a, **k: _DummyChat(), orient_on_start=False)
        life.start()
        try:
            srv = _DummyServer(life, self.data_dir)
            # Before onboarding completes (and no API key stored), default is not eligible
            before = agent_host.optimize(srv, {"identity": "default", "lang": "en"})
            self.assertFalse(before["eligible"])
            self.assertEqual(before["recommendations"], [])

            # Mark onboarding done -> eligible with SSOT recommendations
            core_onboarding.done(self.data_dir)
            res = agent_host.optimize(srv, {"identity": "default", "lang": "en"})
            self.assertTrue(res["eligible"])
            self.assertEqual(res["identity"], "default")
            by_key = {r["key"]: r for r in res["recommendations"]}
            self.assertIn("identity.name", by_key)
            self.assertEqual(by_key["identity.name"]["recommended_value"], "Nova")
            self.assertIn("agent.workspace_path", by_key)
            self.assertEqual(by_key["agent.workspace_path"]["action_kind"], "move")
            self.assertIn("places.folder", by_key)
            self.assertEqual(by_key["places.folder"]["action_kind"], "pick_project")
            self.assertIn("agent.daily_budget", by_key)
            self.assertIn("agent.proactive", by_key)
            self.assertIn("learning.review_model", by_key)

            # Apply agent.daily_budget via /api/agent/settings -> daily_budget disappears, reserve appears
            agent_host.settings(srv, {"identity": "default", "key": "agent.daily_budget", "value": 2})
            after = agent_host.optimize(srv, {"identity": "default", "lang": "en"})
            after_keys = [r["key"] for r in after["recommendations"]]
            self.assertNotIn("agent.daily_budget", after_keys)
            self.assertIn("agent.reserve", after_keys)

            # Retired identity returns eligible=False cleanly
            (ident.directory / agent_state.RETIRED).write_text("{}", encoding="utf-8")
            retired = agent_host.optimize(srv, {"identity": "default", "lang": "en"})
            self.assertFalse(retired["eligible"])
            self.assertEqual(retired["recommendations"], [])
        finally:
            life.close()

    def test_cross_frontend_ssot_parity_contract(self):
        """Lock that Desktop GUI, Terminal TUI, and agent host all share `/api/agent/optimize`
        with zero client-side recommendation rule duplication."""
        host_src = (_ROOT / "packages" / "agent" / "harness_agent" / "host.py").read_text(encoding="utf-8")
        tui_src = (_ROOT / "src" / "harness" / "tui" / "settings.py").read_text(encoding="utf-8")
        gui_opt = (_ROOT / "packages" / "app" / "ui" / "static" / "js" / "optimize.js").read_text(encoding="utf-8")
        gui_logic = (_ROOT / "packages" / "app" / "ui" / "static" / "js" / "settings_logic.js").read_text(encoding="utf-8")

        self.assertIn('"optimize": optimize', host_src)
        self.assertIn("/api/agent/optimize", tui_src)
        self.assertIn('"_action": "optimize"', tui_src)
        self.assertIn('elif key == "o":', tui_src)
        self.assertIn("/api/agent/optimize", gui_opt)
        self.assertNotIn("buildOptimizeRecommendations", gui_opt)
        self.assertNotIn("buildOptimizeRecommendations", gui_logic)
        self.assertNotIn("pickLightweightReviewModel", gui_logic)


if __name__ == "__main__":
    unittest.main()
