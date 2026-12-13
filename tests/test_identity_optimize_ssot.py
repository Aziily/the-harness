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
            keys = [r["key"] for r in res["recommendations"]]
            self.assertIn("agent.daily_budget", keys)
            self.assertIn("agent.proactive", keys)
            self.assertIn("learning.review_model", keys)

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
