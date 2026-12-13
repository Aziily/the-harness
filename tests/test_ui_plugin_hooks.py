"""Contract and regression tests for generic package UI/TUI extension hooks.

Covers:
- Package `settings.toml` `page`, `surfaces`, `title` (`section_title`), and dynamic `options = "mod:fn"`
- Dynamic option cache invalidation when another package without `settings.toml` is enabled/disabled
- `tui.settings.settings_rows` respecting `surfaces` filtering without hardcoding package keys
- `extensions.ui_plugins()` path-traversal rejection and live HTTP `/api/app/settings` `ui_plugins`
- `extensions.chat_commands()` + `terminal.find()` + `terminal.all_commands()` + `tui.chat` dispatch/completions
  + `harness_agent.identity.commands.discover()` unified slash catalog
- `extensions.tui_start(chat)` hook invocation
- `host.http.STATIC_TYPES` media MIME coverage
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "packages" / "agent"))

from harness import extensions, paths as harness_paths, settings as harness_settings, terminal
from harness.host import http as host_http
from harness.host.tasks import TaskHost, TaskServer
from harness.packages.manager import Packages, activate
from types import SimpleNamespace


def _make_demo_ui_plugin_package(root: Path, pkg_name: str = "demo-ui-ext", *, bad_entry: str | None = None) -> Path:
    folder = root / pkg_name
    py_pkg = pkg_name.replace("-", "_")
    (folder / py_pkg).mkdir(parents=True)
    (folder / "ui" / "static").mkdir(parents=True)
    (folder / "ui" / "static" / "plugin.mjs").write_text(
        "export function activate(host) {}\nexport function dispose() {}\n",
        encoding="utf-8",
    )
    (folder / "ui" / "static" / "cover.webp").write_bytes(b"RIFFdemo")
    (folder / py_pkg / "__init__.py").write_text("", encoding="utf-8")
    (folder / py_pkg / "options.py").write_text(
        "from pathlib import Path\n"
        "from harness import sdk\n\n"
        "def theme_options():\n"
        "    opts = [{'value': 'none', 'en': 'None', 'zh': '无'}]\n"
        "    for pkg in sdk.packages():\n"
        "        marker = Path(pkg.path) / 'themes' / 'theme.txt'\n"
        "        if marker.is_file():\n"
        "            val = marker.read_text(encoding='utf-8').strip()\n"
        "            opts.append({'value': val, 'en': val.title(), 'zh': f'主题 {val}'})\n"
        "    return opts\n",
        encoding="utf-8",
    )
    entry_value = bad_entry if bad_entry is not None else "plugin.mjs"
    (folder / py_pkg / "host.py").write_text(
        f"ui_plugin = {entry_value!r}\n"
        "STARTED = []\n"
        "INVOKED = []\n\n"
        "def tui_start(chat):\n"
        "    STARTED.append(getattr(chat, 'tag', 'chat'))\n\n"
        "def _run(chat, words):\n"
        "    INVOKED.append(words)\n"
        "    chat.note(f'ran:{words}')\n\n"
        "def _complete(chat):\n"
        "    return ['alpha', 'beta']\n\n"
        "chat_commands = (\n"
        "    {\n"
        "        'name': 'demoext',\n"
        "        'aliases': ('de', 'de', 'clear'),\n"
        "        'words': '[item]',\n"
        "        'note': 'Demo package command',\n"
        "        'title_en': 'Demo Ext',\n"
        "        'title_zh': '示例扩展',\n"
        "        'description_en': 'Run demo package action',\n"
        "        'description_zh': '运行示例扩展动作',\n"
        "        'tui': _run,\n"
        "        'completions': _complete,\n"
        "    },\n"
        "    {\n"
        "        'name': 'deskonly',\n"
        "        'aliases': ('do',),\n"
        "        'note': 'Desktop-only command without TUI handler',\n"
        "        'description_en': 'Desktop-only command',\n"
        "        'description_zh': '仅桌面命令',\n"
        "    },\n"
        "    {\n"
        "        'name': 'help',\n"
        "        'note': 'Must not shadow built-in help',\n"
        "    },\n"
        "    {\n"
        "        'name': 'stats',\n"
        "        'note': 'Must not shadow built-in alias stats',\n"
        "    },\n"
        ")\n",
        encoding="utf-8",
    )
    (folder / "settings.toml").write_text(
        "[demo_ext]\n"
        'applies = "now"\n'
        'page = "general"\n'
        'title = { en = "Demo extension", zh = "示例扩展" }\n\n'
        "[demo_ext.theme]\n"
        'default = "none"\n'
        'kind = "choice"\n'
        'choices = ["none"]\n'
        f'options = "{py_pkg}.options:theme_options"\n'
        'about = "Dynamic choice from installed theme packs"\n'
        'title = { en = "Theme", zh = "主题" }\n'
        'labels = { none = { en = "None", zh = "无" } }\n\n'
        "[demo_ext.audio]\n"
        "default = true\n"
        'kind = "bool"\n'
        'surfaces = ["app"]\n'
        'about = "Desktop-only audio toggle"\n'
        'title = { en = "Audio", zh = "音频" }\n',
        encoding="utf-8",
    )
    (folder / "package.toml").write_text(
        f'[package]\nname = "{pkg_name}"\nversion = "0.1.0"\nsummary = "Demo UI plugin"\nlicense = "MIT"\n\n'
        f'[provides]\nhost = "{py_pkg}.host"\nsettings = ["demo_ext"]\n',
        encoding="utf-8",
    )
    return folder


def _make_theme_data_package(root: Path, pkg_name: str, theme_id: str) -> Path:
    """Data-only package with NO settings.toml to verify dynamic option cache invalidation."""
    folder = root / pkg_name
    (folder / "themes").mkdir(parents=True)
    (folder / "themes" / "theme.txt").write_text(theme_id, encoding="utf-8")
    (folder / "package.toml").write_text(
        f'[package]\nname = "{pkg_name}"\nversion = "0.1.0"\nsummary = "Theme pack {theme_id}"\nlicense = "MIT"\n',
        encoding="utf-8",
    )
    return folder


class GenericUiPluginHooksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-ui-hooks-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.prev_roots = os.environ.get(harness_paths.PACKAGES_ENV)
        self.patcher = mock.patch.dict(
            os.environ,
            {
                "HARNESS_HOME": str(self.tmp / "home"),
                "HARNESS_DATA": str(self.tmp / "data"),
                "HARNESS_REGISTRY": str(self.tmp / "registry"),
            },
        )
        self.patcher.start()
        os.environ.pop(harness_paths.PACKAGES_ENV, None)
        harness_paths.packages_changed()
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        self.patcher.stop()
        if self.prev_roots is None:
            os.environ.pop(harness_paths.PACKAGES_ENV, None)
        else:
            os.environ[harness_paths.PACKAGES_ENV] = self.prev_roots
        harness_paths.packages_changed()

    def test_static_media_mime_types_are_registered(self):
        for ext in (".jpg", ".jpeg", ".webp", ".gif", ".mp3", ".wav", ".ogg", ".mjs", ".css", ".js"):
            self.assertIn(ext, host_http.STATIC_TYPES)

    def test_settings_dynamic_options_page_surfaces_and_cache_invalidation(self):
        pkg_ext = _make_demo_ui_plugin_package(self.tmp / "pkgs", "demo-ui-ext")
        pkg_theme = _make_theme_data_package(self.tmp / "pkgs", "demo-theme-nord", "nord")

        mgr = Packages(self.tmp / "data", cwd=self.tmp)
        res = mgr.install([str(pkg_ext)], consent=lambda _: True, link=True, log=lambda *_: None)
        self.assertEqual(res.get("problems"), [])
        activate(mgr)

        desc = harness_settings.described()
        self.assertIn("demo_ext", desc)
        self.assertNotIn("title", desc["demo_ext"])  # section-level title is metadata, not a setting key
        theme_spec = desc["demo_ext"]["theme"]
        audio_spec = desc["demo_ext"]["audio"]
        self.assertEqual(theme_spec["choices"], ["none"])
        self.assertEqual(theme_spec["page"], "general")
        self.assertNotIn("declared_page", theme_spec)
        self.assertEqual(theme_spec["section_title"], {"en": "Demo extension", "zh": "示例扩展"})
        self.assertEqual(audio_spec["surfaces"], ["app"])
        # catalog(surface=...) filters app-only settings out of TUI catalog while keeping them in app catalog.
        app_general = next(p for p in harness_settings.catalog(surface="app")["pages"] if p["id"] == "general")
        tui_general = next(p for p in harness_settings.catalog(surface="tui")["pages"] if p["id"] == "general")
        self.assertIn("demo_ext.audio", app_general["keys"])
        self.assertNotIn("demo_ext.audio", tui_general["keys"])
        self.assertIn("demo_ext.theme", tui_general["keys"])

        # Install a data-only theme package (no settings.toml of its own): dynamic options must refresh.
        res2 = mgr.install([str(pkg_theme)], consent=lambda _: True, link=True, log=lambda *_: None)
        self.assertEqual(res2.get("problems"), [])
        activate(mgr)

        desc2 = harness_settings.described()
        self.assertEqual(desc2["demo_ext"]["theme"]["choices"], ["none", "nord"])
        self.assertEqual(desc2["demo_ext"]["theme"]["labels"]["nord"]["zh"], "主题 nord")

        store = harness_settings.Settings(self.tmp / "data")
        saved = store.update({"demo_ext": {"theme": "nord"}})
        self.assertEqual(saved["demo_ext"]["theme"], "nord")

        # TUI settings rows include demo_ext.theme but filter out app-only demo_ext.audio.
        try:
            from harness.tui import settings as tui_settings
        except ModuleNotFoundError:
            tui_settings = None
        if tui_settings is not None:
            rows = tui_settings.settings_rows(desc2, saved, lang="en")
            names = {row["name"] for row in rows}
            self.assertIn("demo_ext.theme", names)
            self.assertNotIn("demo_ext.audio", names)

        # Disabling the data-only theme package invalidates dynamic options and falls back to 'none'.
        mgr.enable("demo-theme-nord", False)
        self.assertEqual(harness_settings.described()["demo_ext"]["theme"]["choices"], ["none"])
        self.assertEqual(store.get()["demo_ext"]["theme"], "none")

        # Re-enabling restores saved choice.
        mgr.enable("demo-theme-nord", True)
        self.assertEqual(store.get()["demo_ext"]["theme"], "nord")

    def test_ui_plugins_path_traversal_rejected_and_http_endpoint_serves_plugins(self):
        good_pkg = _make_demo_ui_plugin_package(self.tmp / "pkgs", "demo-ui-good")
        bad_pkg = _make_demo_ui_plugin_package(self.tmp / "pkgs", "demo-ui-bad", bad_entry="../../package.toml")
        non_js_pkg = _make_demo_ui_plugin_package(self.tmp / "pkgs", "demo-ui-nonjs", bad_entry="cover.webp")
        malformed_pkg = _make_demo_ui_plugin_package(self.tmp / "pkgs", "demo-ui-int", bad_entry=123)

        mgr = Packages(self.tmp / "data", cwd=self.tmp)
        mgr.install(
            [str(good_pkg), str(bad_pkg), str(non_js_pkg), str(malformed_pkg)],
            consent=lambda _: True,
            link=True,
            log=lambda *_: None,
        )
        activate(mgr)

        plugins = extensions.ui_plugins()
        self.assertEqual(plugins, [{"package": "demo-ui-good", "entry": "/static/demo-ui-good/plugin.mjs"}])

        server = TaskServer(("127.0.0.1", 0), TaskHost(self.tmp / "data"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        host, port = server.server_address[:2]
        base = f"http://{host}:{port}"
        with urlopen(f"{base}/api/app/settings?token={server.token}") as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(payload["ui_plugins"], [{"package": "demo-ui-good", "entry": "/static/demo-ui-good/plugin.mjs"}])
        cmd_by_name = {c["name"]: c for c in payload["chat_commands"]}
        self.assertIn("demoext", cmd_by_name)
        self.assertIn("deskonly", cmd_by_name)
        self.assertEqual(cmd_by_name["demoext"]["aliases"], ["de"])
        self.assertNotIn("tui", cmd_by_name["demoext"])
        self.assertNotIn("completions", cmd_by_name["demoext"])
        with urlopen(f"{base}/static/demo-ui-good/cover.webp") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/webp")

    def test_chat_commands_and_tui_start_hooks_across_terminal_tui_and_agent(self):
        pkg = _make_demo_ui_plugin_package(self.tmp / "pkgs", "demo-cmd-ext")
        mgr = Packages(self.tmp / "data", cwd=self.tmp)
        mgr.install([str(pkg)], consent=lambda _: True, link=True, log=lambda *_: None)
        activate(mgr)

        # Built-in /help cannot be shadowed; desktop-only commands without TUI handlers stay out of TUI.
        found_cmd = terminal.find("demoext")
        found_alias = terminal.find("de")
        self.assertIsNotNone(found_cmd)
        self.assertEqual(found_cmd[0], "demoext")
        self.assertEqual(found_alias, found_cmd)
        self.assertIn("demoext", terminal.all_commands())
        self.assertNotIn("deskonly", terminal.all_commands())
        self.assertIsNone(terminal.find("deskonly"))
        self.assertEqual(terminal.find("help")[1].note, terminal.COMMANDS["help"].note)

        # Agent unified slash catalog includes app-visible commands cleanly and blocks built-in alias collisions.
        from harness_agent.identity import commands as agent_commands

        catalog = agent_commands.discover(identity=SimpleNamespace(directory=self.tmp / "identity"))
        by_name = {row["name"]: row for row in catalog}
        self.assertIn("demoext", by_name)
        self.assertIn("deskonly", by_name)
        self.assertNotIn("stats", by_name)
        self.assertEqual(by_name["demoext"]["aliases"], ["de"])
        self.assertEqual(by_name["demoext"]["source"], "package")

        # tui_start hook fires cleanly.
        import demo_cmd_ext.host as ext_host

        ext_host.STARTED.clear()
        ext_host.INVOKED.clear()
        fake_chat = type("FakeChat", (), {"tag": "real-tty", "notes": [], "note": lambda self, msg, *_: self.notes.append(msg)})()
        extensions.tui_start(fake_chat)
        self.assertEqual(ext_host.STARTED, ["real-tty"])

        # Completions, command handler, settings_values(), and language() work when prompt_toolkit is installed.
        try:
            from harness.tui.chat import Chat, Completions
        except ModuleNotFoundError:
            Chat = Completions = None
        if Completions is not None:
            comp = Completions(chat=fake_chat)
            self.assertEqual(comp.words("demoext"), ["alpha", "beta"])
            self.assertEqual(comp.words("deskonly"), [])
            self.assertTrue(any(name == "demoext" for name, _, _ in comp.commands("demo")))
            self.assertFalse(any(name == "deskonly" for name, _, _ in comp.commands("desk")))

            fake_host = SimpleNamespace(get=lambda path: {"values": {"general": {"language": "zh"}, "demo_ext": {"theme": "nord"}}})
            stub_chat = SimpleNamespace(conversation=None, host=fake_host)
            vals = Chat.settings_values(stub_chat)
            self.assertEqual(vals["demo_ext"]["theme"], "nord")
            stub_chat.settings_values = lambda: vals
            self.assertEqual(Chat.language(stub_chat), "zh")

            # Synchronous exceptions inside a package TUI command are reported via chat.problem() cleanly
            reported = []
            cmd_chat = SimpleNamespace(
                skills=(),
                conversation=None,
                available=lambda _name: None,
                problem=lambda err: reported.append(str(err)),
                note=lambda msg, *_: None,
            )
            with mock.patch.object(
                extensions,
                "chat_commands",
                return_value=[{"name": "demoext", "aliases": (), "words": "", "note": "boom", "tui": lambda _c, _r: (_ for _ in ()).throw(RuntimeError("plugin boom"))}],
            ):
                self.assertTrue(Chat.run_command(cmd_chat, "demoext", "arg"))
            self.assertEqual(reported, ["plugin boom"])

    def test_settings_ssot_validation_aliases_unfit_guard_and_option_label_fallback(self):
        # 1. Alias resolution ("packages" -> "integrations") + plain-string dynamic options preserving static labels & default
        alias_pkg = self.tmp / "pkgs" / "demo-alias-ext"
        (alias_pkg / "demo_alias_ext").mkdir(parents=True)
        (alias_pkg / "demo_alias_ext" / "__init__.py").write_text("", encoding="utf-8")
        (alias_pkg / "demo_alias_ext" / "opts.py").write_text(
            "def list_modes():\n"
            "    return ['alpha', 'beta']\n",
            encoding="utf-8",
        )
        (alias_pkg / "settings.toml").write_text(
            "[alias_ext]\n"
            'page = "packages"\n'
            "[alias_ext.mode]\n"
            'default = "auto"\n'
            'kind = "choice"\n'
            'choices = ["auto"]\n'
            'options = "demo_alias_ext.opts:list_modes"\n'
            'about = "Mode"\n'
            'labels = { auto = { en = "Automatic", zh = "自动" }, alpha = { en = "Alpha", zh = "甲" } }\n',
            encoding="utf-8",
        )
        (alias_pkg / "package.toml").write_text(
            '[package]\nname = "demo-alias-ext"\nversion = "0.1.0"\nsummary = "Alias test"\nlicense = "MIT"\n'
            '[provides]\nsettings = ["alias_ext"]\n',
            encoding="utf-8",
        )

        # 2. Unfit package (harness >= 99.0) must be skipped without importing its options module
        unfit_pkg = self.tmp / "pkgs" / "demo-unfit-ext"
        (unfit_pkg / "demo_unfit_ext").mkdir(parents=True)
        (unfit_pkg / "demo_unfit_ext" / "__init__.py").write_text("raise AssertionError('must not import unfit package')\n", encoding="utf-8")
        (unfit_pkg / "settings.toml").write_text(
            "[unfit_ext.flag]\n"
            'default = "a"\n'
            'kind = "choice"\n'
            'choices = ["a"]\n'
            'options = "demo_unfit_ext:boom"\n'
            'about = "Should be skipped"\n',
            encoding="utf-8",
        )
        (unfit_pkg / "package.toml").write_text(
            '[package]\nname = "demo-unfit-ext"\nversion = "0.1.0"\nsummary = "Unfit"\nharness = ">=99.0"\nlicense = "MIT"\n'
            '[provides]\nsettings = ["unfit_ext"]\n',
            encoding="utf-8",
        )

        os.environ[harness_paths.PACKAGES_ENV] = os.pathsep.join([str(alias_pkg), str(unfit_pkg)])
        harness_paths.packages_changed()

        desc = harness_settings.described()
        self.assertNotIn("unfit_ext", desc)
        mode_spec = desc["alias_ext"]["mode"]
        self.assertEqual(mode_spec["page"], "integrations")
        # Default 'auto' retained and static bilingual labels preserved for both 'auto' and 'alpha'
        self.assertEqual(mode_spec["choices"], ["auto", "alpha", "beta"])
        self.assertEqual(mode_spec["labels"]["auto"], {"en": "Automatic", "zh": "自动"})
        self.assertEqual(mode_spec["labels"]["alpha"], {"en": "Alpha", "zh": "甲"})

        # 3. Invalid surface raises ValueError fast
        bad_surf = self.tmp / "pkgs" / "demo-bad-surf"
        bad_surf.mkdir(parents=True)
        (bad_surf / "settings.toml").write_text(
            "[bad_surf.flag]\n"
            "default = true\n"
            'kind = "bool"\n'
            'surfaces = ["gui"]\n'
            'about = "Typo surface"\n',
            encoding="utf-8",
        )
        (bad_surf / "package.toml").write_text(
            '[package]\nname = "demo-bad-surf"\nversion = "0.1.0"\nsummary = "Bad surf"\nlicense = "MIT"\n'
            '[provides]\nsettings = ["bad_surf"]\n',
            encoding="utf-8",
        )
        os.environ[harness_paths.PACKAGES_ENV] = str(bad_surf)
        harness_paths.packages_changed()
        with self.assertRaisesRegex(ValueError, "unknown surfaces"):
            harness_settings.described()

        # 4. Scope vs page mismatch raises ValueError fast
        bad_scope = self.tmp / "pkgs" / "demo-bad-scope"
        bad_scope.mkdir(parents=True)
        (bad_scope / "settings.toml").write_text(
            "[bad_scope.pref]\n"
            "default = true\n"
            'kind = "bool"\n'
            'scope = "identity"\n'
            'page = "general"\n'
            'about = "Identity setting on global page"\n',
            encoding="utf-8",
        )
        (bad_scope / "package.toml").write_text(
            '[package]\nname = "demo-bad-scope"\nversion = "0.1.0"\nsummary = "Bad scope"\nlicense = "MIT"\n'
            '[provides]\nsettings = ["bad_scope"]\n',
            encoding="utf-8",
        )
        os.environ[harness_paths.PACKAGES_ENV] = str(bad_scope)
        harness_paths.packages_changed()
        with self.assertRaisesRegex(ValueError, "scope='identity'.*page='general'"):
            harness_settings.described()


if __name__ == "__main__":
    unittest.main()
