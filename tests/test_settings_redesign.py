"""Tests for unified Settings SSOT catalog, TUI parity, spending seconds accounting,
and atomic New Identity creation with selective cloning and initial settings."""

import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

import helpers  # noqa: F401
from harness import settings as core_settings, spending
from harness.runtime.decision.model import ChatReply
from harness.runtime.decision.thoughts import Thought
from harness.tui import settings as tui_settings, usage as tui_usage
from harness_agent.memory import state


class SettingsCatalogSSOTTests(unittest.TestCase):
    def test_catalog_covers_all_shown_core_settings(self):
        cat = core_settings.catalog()
        pages = cat["pages"]
        page_ids = {p["id"] for p in pages}
        self.assertEqual([p["id"] for p in pages if p["scope"] == "global"],
                         ["general", "model", "safety", "rules", "skills", "mcp", "packages", "about"])
        self.assertEqual([p["id"] for p in pages if p["scope"] == "identity"],
                         ["profile", "access", "learned", "channels", "budget", "usage"])

        desc = core_settings.described()
        for section, keys in desc.items():
            for key, item in keys.items():
                self.assertIn(item["page"], page_ids, f"{section}.{key} mapped to unknown page {item['page']}")
                self.assertIn("en", item["title"])
                self.assertIn("zh", item["title"])
                self.assertTrue(item["widget"])

    def test_setting_hints_are_optional_bilingual_and_separate_from_the_reference(self):
        desc = core_settings.described()
        self.assertFalse(desc["general"]["language"].get("hint"))
        self.assertIn("the-harness usage", desc["agent"]["daily_budget"]["about"]["en"])
        self.assertIn("TAVILY_API_KEY", desc["search"]["provider"]["about"]["en"])
        for section, keys in desc.items():
            for key, spec in keys.items():
                name = f"{section}.{key}"
                self.assertEqual(spec["description"], spec["about"], name)
                for field in ("hint", "placeholder"):
                    words = spec.get(field)
                    if not words:
                        continue
                    with self.subTest(setting=name, field=field):
                        self.assertNotEqual(words["en"], words["zh"])
                        for lang, line in words.items():
                            self.assertTrue(line.strip(), lang)
                            self.assertLessEqual(len(line), 80)
                            self.assertNotRegex(line, r"[\r\n]|the-harness\b|--[a-z]|[A-Z]+_[A-Z_]+|[a-z_]\.[a-z_]")
        for lang in ("en", "zh"):
            rows = {row["name"]: row for row in tui_settings.settings_rows(desc, {}, lang=lang)}
            for section, key in (("approvals", "programs"), ("agent", "daily_budget")):
                self.assertEqual(rows[f"{section}.{key}"]["hint"], desc[section][key]["hint"][lang])
            for section, key in (("instructions", "root_markers"), ("computer", "browser_area"),
                                 ("agent", "workspace_quota_mb"), ("limits", "max_steps")):
                row = rows[f"{section}.{key}"]
                self.assertFalse(row["hint"])
                self.assertEqual(row["placeholder"], desc[section][key]["placeholder"][lang])
            self.assertFalse(rows["search.provider"]["hint"])

    def test_tui_settings_consumes_ssot_catalog_and_bilingual_labels(self):
        self.assertEqual(tui_settings.ORDER, tuple(p["id"] for p in core_settings.CATALOG_PAGES))
        desc = core_settings.described()
        vals = core_settings.defaults()
        zh_rows = tui_settings.settings_rows(desc, vals, lang="zh")
        en_rows = tui_settings.settings_rows(desc, vals, lang="en")
        self.assertTrue(zh_rows and len(zh_rows) == len(en_rows))
        zh_lang_row = next(r for r in zh_rows if r["name"] == "general.language")
        en_lang_row = next(r for r in en_rows if r["name"] == "general.language")
        self.assertEqual(zh_lang_row["page"], "通用")
        self.assertEqual(en_lang_row["page"], "General")
        # Legacy page name alias keeps /permissions working
        perm_rows = tui_settings.settings_rows(desc, vals, pages=("Permissions and limits",), lang="en")
        self.assertTrue(any(r["name"] == "approvals.mode" for r in perm_rows))
        self.assertTrue(all(r["page_id"] == "safety" for r in perm_rows))

    def test_tui_sort_identities_matches_gui_order(self):
        rows = [
            {"id": "grok", "name": "grok", "last_active": 10},
            {"id": "claude", "name": "claude", "last_active": 50},
            {"id": "gemini", "name": "gemini", "last_active": 20, "current": True},
        ]
        ordered = tui_settings.sort_identities(rows, current_id="gemini")
        self.assertEqual([r["id"] for r in ordered], ["gemini", "claude", "grok"])


class TuiUsageParityTests(unittest.TestCase):
    def test_usage_rows_tabbed_folded_bilingual_and_clean_unpriced(self):
        by_chat = [
            {"chat": f"c{i}", "title": f"Chat {i}", "calls": 20 - i, "cost_usd": 0.0,
             "plan_usd": 0.0, "seconds": 0.0, "there": i != 1}
            for i in range(13)
        ]
        answer = {
            "start": "2026-11-23",
            "end": "2026-11-29",
            "cost_usd": 0.0,
            "plan_usd": 0.0,
            "seconds": 0.0,
            "calls": {"total": 50, "priced": 0, "plan": 50, "unpriced": 0},
            "days": [{"date": "2026-11-29", "cost_usd": 0.0, "calls": 50}],
            "by_chat": by_chat,
            "by_model": [{"model": "gemini-4", "basis": "plan", "cost_usd": 0.0, "plan_usd": 1.2, "calls": 50}],
            "by_task": [],
            "today": {"cost_usd": 0.0, "daily_budget": 10.0, "left_usd": 10.0, "own_usd": 0.0, "reserve": 2.0},
        }
        lines = tui_usage.rows(answer, "近 7 天", lang="zh", tab="by_chat", hide_deleted=True, limit=10)
        text = "\n".join(lines)
        self.assertIn("今日额度", text)
        self.assertIn("按对话 (12)", text)
        self.assertIn("还有 2 项", text)
        self.assertNotIn("Chat 1（已删）", text)
        self.assertNotIn("没有价格", text)
        self.assertIn("—", text)


class SpendingSecondsBugFixTests(unittest.TestCase):
    def test_thought_complete_records_elapsed_seconds_when_reply_omits_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            account = spending.Account(Path(tmp))
            chat = SimpleNamespace(model="gemini-4-neon", plan=True, prices=None, base_url=None)

            def fake_invoke(_thought):
                return ChatReply("ok", usage={"input_tokens": 10, "output_tokens": 5}, seconds=0.0)

            thought = Thought(
                "dialogue", "user", chat, "sys", [{"role": "user", "content": "hi"}],
                timeout=10, invoke=fake_invoke, account=account,
                source={"kind": "chat", "id": "chat-1", "whose": "owner"},
            )
            thought.complete()
            calls = account.calls()
            self.assertEqual(len(calls), 1)
            self.assertIn("seconds", calls[0])
            self.assertIsInstance(calls[0]["seconds"], float)


class AtomicIdentityCreationTests(unittest.TestCase):
    def test_create_with_selective_clone_initial_settings_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "agents"
            prev_home = os.environ.get("HARNESS_DATA_DIR")
            os.environ["HARNESS_DATA_DIR"] = tmp
            try:
                src = state.Identity("base", root=root)
                (src.directory / "SOUL.md").write_text("# Soul\nBase persona\n", encoding="utf-8")
                src.remember("fav_lang", "Python", source="test", expected=src.memory()["revision"])

                # Clone with memory=True + initial settings
                created = state.create(
                    "coder",
                    display="Code Helper",
                    source="base",
                    root=root,
                    clone={"persona": True, "skills": True, "memory": True},
                    settings={"agent.model": "openai/gpt-5", "agent.daily_budget": 12.5,
                              "agent.daily_calls": 200, "agent.proactive": "learn_only"},
                )
                self.assertEqual(created.name, "Code Helper")
                self.assertIn("Base persona", (created.directory / "SOUL.md").read_text(encoding="utf-8"))
                self.assertIn("fav_lang", created.memory()["entries"])
                eff = created.own()
                self.assertEqual(eff["agent.model"], "openai/gpt-5")
                self.assertEqual(eff["agent.daily_budget"], 12.5)
                self.assertEqual(eff["agent.daily_calls"], 200)
                self.assertEqual(eff["agent.proactive"], "learn_only")
                info = created.to_dict()
                self.assertEqual(info["model"], "openai/gpt-5")
                self.assertEqual(info["daily_budget"], 12.5)
                self.assertGreater(info["last_active"], 0)

                # Clone with persona=False, memory=False + starter soul
                fresh = state.create(
                    "fresh",
                    display="Fresh",
                    source="base",
                    root=root,
                    clone={"persona": False, "skills": False, "memory": False},
                    soul="Focus strictly on code review.",
                )
                self.assertNotIn("Base persona", (fresh.directory / "SOUL.md").read_text(encoding="utf-8"))
                self.assertIn("Focus strictly on code review.", (fresh.directory / "SOUL.md").read_text(encoding="utf-8"))
                self.assertNotIn("fav_lang", fresh.memory()["entries"])

                # Invalid initial setting fails upfront and leaves no partial directory
                with self.assertRaises(state.IdentityError):
                    state.create("broken", root=root, settings={"agent.daily_budget": -5})
                self.assertFalse((root / "broken").exists())
                self.assertFalse((root / ".keys" / "broken.json").exists())
            finally:
                if prev_home is None:
                    os.environ.pop("HARNESS_DATA_DIR", None)
                else:
                    os.environ["HARNESS_DATA_DIR"] = prev_home

    def test_tui_pick_model_catalog_browsing_and_bilingual_goes_with(self) -> None:
        import asyncio
        from unittest import mock

        from harness.tui import settings as tui_settings

        raw_models = [
            {"id": "c-def", "provider": "acp:claude-acp", "source": "Claude Code", "model": "default", "name": "Claude Code"},
            {"id": "c-opus", "provider": "acp:claude-acp", "source": "Claude Code", "model": "opus", "model_name": "Opus 5.5"},
            {"id": "cur-def", "provider": "acp:cursor", "source": "Cursor", "model": "default", "name": "Cursor"},
            {"id": "cur-grok", "provider": "acp:cursor", "source": "Cursor", "model": "grok-4.7", "model_name": "Grok 4.7"},
        ]
        visible = tui_settings._visible_models(raw_models)
        self.assertEqual([m["id"] for m in visible], ["c-opus", "cur-grok"])

        class _FakeHost:
            def __init__(self):
                self.posted = []

            def get(self, path):
                if path == "/api/app/models":
                    return {"models": raw_models}
                if path == "/api/app/models/catalog?provider=acp:cursor":
                    return {"models": [{"id": "sonnet-4.5", "name": "Claude 4.5 Sonnet"}]}
                if path.startswith("/api/agent/chats"):
                    return {"chats": [{"title": "Main"}]}
                if path.startswith("/api/agent/channels"):
                    return {"channels": []}
                if path.startswith("/api/agent/usage"):
                    return {"cost_usd": 1.25, "calls": {"total": 7}}
                return {}

            def post(self, path, body):
                self.posted.append((path, body))
                return {"entry": {"id": "cur-sonnet", "provider": body["provider"], "model": body["model"]}}

        host = _FakeHost()
        # First choose picks "+ Browse more models (Cursor)…" (index 4: Follow default, c-opus, cur-grok, more claude, more cursor)
        # Second choose picks index 0 ("Claude 4.5 Sonnet")
        picks = iter([4, 0])

        async def fake_choose(_title, labels, **_kwargs):
            return next(picks)

        with mock.patch.object(tui_settings.views, "choose", side_effect=fake_choose):
            chosen = asyncio.run(tui_settings._pick_model(host, "Model", "", "zh", allow_default=True))
        self.assertEqual(chosen, "cur-sonnet")
        self.assertEqual(host.posted[0][0], "/api/app/models")
        self.assertEqual(host.posted[0][1]["action"], "use")
        self.assertEqual(host.posted[0][1]["provider"], "acp:cursor")
        self.assertEqual(host.posted[0][1]["model"], "sonnet-4.5")

        zh_summary = tui_settings._goes_with(host, "alpha", lang="zh")
        en_summary = tui_settings._goes_with(host, "alpha", lang="en")
        self.assertIn("以下内容将一并删除", zh_summary)
        self.assertIn("共 7 次调用", zh_summary)
        self.assertIn("With it go:", en_summary)
        self.assertIn("7 calls", en_summary)


class IdentitySummaryAndModelDisplayTests(unittest.TestCase):
    def test_identity_to_dict_reports_places_today_cost_and_resolved_model_name(self):
        import json
        from unittest import mock
        from harness import model_list

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            agents_root = Path(tmp) / "agents"
            api_saved = model_list.models(data_dir, {
                "action": "save",
                "provider": "anthropic",
                "model": "claude-opus-4-6",
                "name": "Claude Opus 4.6",
            })
            api_entry = next(r for r in api_saved if r["provider"] == "anthropic")
            default_saved = model_list.models(data_dir, {
                "action": "save",
                "provider": "acp:claude-code",
                "model": "default",
                "name": "its own default",
            })
            acp_default_entry = next(r for r in default_saved if r["provider"] == "acp:claude-code")
            orphan_hash = "f543bed437cadee0df864cd46273732d5d3689ab0123456789abcdef01234567"

            with mock.patch.dict(os.environ, {"HARNESS_HOME": tmp, "HARNESS_DATA": str(data_dir)}):
                ident = state.Identity("claude", root=agents_root)
                (ident.directory / "places.json").write_text(
                    json.dumps([{"id": "repo-a", "kind": "folder"}, {"id": "repo-b", "kind": "folder"}]),
                    encoding="utf-8",
                )
                usage_dir = ident.directory / "usage"
                usage_dir.mkdir(parents=True, exist_ok=True)
                (usage_dir / f"{spending.today()}.jsonl").write_text(
                    json.dumps({"cost_usd": 0.125, "priced": True}) + "\n"
                    + json.dumps({"cost_usd": 0.025, "priced": True}) + "\n",
                    encoding="utf-8",
                )
                ident.set_setting("model", api_entry["id"])

                row = ident.to_dict()
                self.assertEqual(row["places_count"], 2)
                self.assertTrue(row["budget_available"])
                self.assertEqual(row["model_provider"], "anthropic")
                self.assertAlmostEqual(row["today_cost_usd"], 0.15, places=6)
                self.assertEqual(row["model"], api_entry["id"])
                self.assertEqual(row["model_name"], "Claude Opus 4.6")

                # Unresolved ACP default resolves to adapter name and marks budget unavailable
                ident.set_setting("model", acp_default_entry["id"])
                acp_row = ident.to_dict()
                self.assertEqual(acp_row["model_name"], "claude-code")
                self.assertEqual(acp_row["model_provider"], "acp:claude-code")
                self.assertFalse(acp_row["budget_available"])
                self.assertIsNone(acp_row["today_cost_usd"])

                # Orphan 64-char SHA-256 entry ID must never leak as model_name
                ident.set_setting("model", orphan_hash)
                self.assertEqual(ident.to_dict()["model_name"], "")

                # Untouched identity inheriting global API default stays read-only with $0.00
                idle = state.Identity("grok", root=agents_root)
                idle_row = idle.to_dict()
                self.assertEqual(idle_row["places_count"], 0)
                self.assertTrue(idle_row["budget_available"])
                self.assertEqual(idle_row["today_cost_usd"], 0.0)
                self.assertEqual(idle_row["model_name"], "")
                self.assertFalse((idle.directory / "usage" / "limits.json").exists())

                # When global default switches to ACP, inheriting identities also become budget_available=False
                (data_dir / "config.toml").write_text(
                    '[model]\nprovider = "acp:claude-code"\nmodel = "default"\n',
                    encoding="utf-8",
                )
                inherited_acp = idle.to_dict()
                self.assertFalse(inherited_acp["budget_available"])
                self.assertEqual(inherited_acp["model_provider"], "acp:claude-code")
                self.assertIsNone(inherited_acp["today_cost_usd"])

    def test_acp_usage_endpoint_and_tui_cli_views_hide_or_mark_unavailable(self):
        from unittest import mock
        from harness import model_list
        from harness.problems import Problem
        from harness.tui import agent as tui_agent
        from harness_agent import frontends, host as agent_host

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            agents_root = Path(tmp) / "agents"
            saved = model_list.models(data_dir, {
                "action": "save",
                "provider": "acp:antigravity",
                "model": "default",
                "name": "Antigravity CLI",
            })
            acp_entry = saved[0]
            with mock.patch.dict(os.environ, {"HARNESS_HOME": tmp, "HARNESS_DATA": str(data_dir)}):
                ident = state.Identity("gemini", root=agents_root)
                ident.set_setting("model", acp_entry["id"])
                with mock.patch.object(agent_host, "_identity", return_value=ident):
                    resp = agent_host.usage(None, {"identity": "gemini", "range": "today"})
                    self.assertFalse(resp["budget_available"])
                    self.assertFalse(resp["today"]["budget_available"])
                    with self.assertRaises(Problem) as raised:
                        agent_host.usage(None, {"identity": "gemini", "raise_today": 10})
                    self.assertEqual(raised.exception.code, "budget_unavailable")

        # TUI /usage rows show "不可用" / "Unavailable" and never "$0.00"
        acp_usage = {
            "budget_available": False,
            "start": "2026-11-30",
            "end": "2026-11-30",
            "cost_usd": 0.0,
            "plan_usd": 0.0,
            "seconds": 12.0,
            "calls": {"total": 3, "priced": 0, "plan": 3, "unpriced": 0},
            "days": [{"date": "2026-11-30", "cost_usd": 0.0, "calls": 3}],
            "by_chat": [],
            "by_model": [],
            "by_task": [],
            "today": {"date": "2026-11-30", "cost_usd": 0.0, "daily_budget": 0.0, "budget_available": False},
        }
        zh_lines = "\n".join(tui_usage.rows(acp_usage, "今天", lang="zh"))
        en_lines = "\n".join(tui_usage.rows(acp_usage, "Today", lang="en"))
        self.assertIn("今日额度   不可用", zh_lines)
        self.assertIn("费用不可用", zh_lines)
        self.assertNotIn("$0.00", zh_lines)
        self.assertIn("Today's limit   Unavailable", en_lines)
        self.assertIn("Cost unavailable", en_lines)
        self.assertNotIn("$0.00", en_lines)

        # TUI chat status spend() omits spend for ACP
        self.assertEqual(tui_agent.spend({"budget_available": False, "spent_today": None, "budget": None}), "")
        self.assertEqual(tui_agent.spend({"budget_available": False, "spent_today": 0.0, "budget": 0.0}), "")

        # CLI calendar_lines omits budget header for ACP
        cal_text = "\n".join(frontends.calendar_lines({"entries": [], "paused_own": False}, usage=acp_usage, name="gemini"))
        self.assertNotIn("no daily limit", cal_text)
        self.assertNotIn("$0.00", cal_text)

    def test_tui_identity_summary_and_model_label_never_leak_hash(self):
        orphan_hash = "f543bed437cadee0df864cd46273732d5d3689ab0123456789abcdef01234567"
        row = {
            "id": "claude",
            "name": "claude",
            "model": orphan_hash,
            "model_name": "",
            "places_count": 1,
            "today_cost_usd": 0.0025,
        }
        self.assertEqual(tui_settings.identity_summary(row, "zh"), "1 个环境 · $0.0025 今天")
        self.assertEqual(tui_settings.identity_summary(row, "en"), "1 place · $0.0025 today")
        self.assertEqual(tui_settings.identity_model_label(row, "zh"), "全局默认")
        self.assertEqual(tui_settings.identity_model_label(row, "en"), "default")
        self.assertNotIn("f543bed", tui_settings.identity_model_label(row, "en"))

        named = {**row, "model_name": "Claude Opus 4.6", "places_count": 4, "today_cost_usd": 0.0}
        self.assertEqual(tui_settings.identity_summary(named, "zh"), "4 个环境 · $0.00 今天")
        self.assertEqual(tui_settings.identity_summary(named, "en"), "4 places · $0.00 today")
        self.assertEqual(tui_settings.identity_model_label(named, "en"), "Claude Opus 4.6")

        acp = {**named, "budget_available": False, "today_cost_usd": None}
        self.assertEqual(tui_settings.identity_summary(acp, "zh"), "4 个环境")
        self.assertEqual(tui_settings.identity_summary(acp, "en"), "4 places")


if __name__ == "__main__":
    unittest.main()
