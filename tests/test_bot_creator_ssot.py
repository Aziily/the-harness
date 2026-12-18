"""Contract & regression tests for the Unified Ghost Bot Creator & Onboarding SSOT:

1. `presets.py`: 4 proactivity modes (default `active` = 打开 · 主动), base styles,
   3-way characteristics, trait tags (<= 5), bilingual SOUL.md/USER.md synthesis,
   8 cute ghost avatar presets + arbitrary `#rrggbb` custom hex colors.
2. Global owner nickname (`.owner.json`) auto-prefill + per-bot `USER.md` override.
3. Multi-line `SOUL.md` verbatim preservation without duplicating `# Soul`.
4. Avatar PNG upload validation, `GET/POST /api/agent/avatar`, Character Card V3 `.png`
   export compatibility, and clone preservation.
5. Atomic write-before-wake ordering & idempotent `Life.trigger_initial_orientation()`.
"""
from __future__ import annotations

import base64
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
import zlib


def _make_tiny_png(rgb=(120, 200, 255)) -> bytes:
    """Create a valid 2x2 RGB PNG purely with stdlib zlib/struct."""
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * 2
    idat = zlib.compress(row * 2)
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


class BotCreatorSsotTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_home = os.environ.get("HARNESS_HOME")
        os.environ["HARNESS_HOME"] = self._tmp.name

    def tearDown(self):
        if self._prev_home is None:
            os.environ.pop("HARNESS_HOME", None)
        else:
            os.environ["HARNESS_HOME"] = self._prev_home
        self._tmp.cleanup()

    def test_presets_catalog_defaults_custom_hex_and_synthesis(self):
        from harness_agent.identity import presets

        cat = presets.catalog_payload()
        self.assertEqual(cat["defaults"]["proactive_mode"], "active")
        self.assertEqual(cat["defaults"]["base_style"], "default")
        self.assertEqual(cat["defaults"]["characteristics"]["emoji"], "less")
        self.assertEqual(len(cat["avatars"]), 8)
        self.assertEqual(presets.proactive_setting_for("active"), "on")
        self.assertEqual(presets.proactive_setting_for("quiet"), "on")
        self.assertEqual(presets.proactive_setting_for("learn_only"), "learn_only")
        self.assertEqual(presets.proactive_setting_for("off"), "off")

        # Custom hex colors accepted alongside the 8 named presets
        self.assertEqual(presets.normalize_avatar_preset("#FF6B9D"), "#ff6b9d")
        self.assertEqual(presets.normalize_avatar_preset("ghost-#12ab34"), "#12ab34")
        self.assertEqual(presets.normalize_avatar_preset("ghost-lavender"), "ghost-lavender")
        self.assertIsNone(presets.normalize_avatar_preset("not-a-color"))

        # Bilingual synthesis emits pure personality/disposition traits ONLY (zero procedural scripts or tool names)
        soul_zh = presets.synthesize_soul(
            {
                "proactive_mode": "active",
                "base_style": "friendly",
                "characteristics": {"warmth": "more", "length": "less", "pushback": "more", "emoji": "less"},
                "traits": ["calm", "rigorous", "witty", "direct", "curious", "sarcastic"],
            },
            name="Nova",
            lang="zh",
        )
        self.assertIn("Nova", soul_zh)
        self.assertIn("主动、外向、好奇", soul_zh)
        self.assertIn("不要一味迎合", soul_zh)
        for forbidden in ("初次见面", "编号问卷", "USER.md", "end_turn_silent", "接入项目目录"):
            self.assertNotIn(forbidden, soul_zh)
        # 6th trait (`sarcastic`) is capped out at MAX_TRAIT_TAGS=5
        self.assertNotIn("俏皮反讽", soul_zh)

        soul_quiet_en = presets.synthesize_soul({"proactive_mode": "quiet", "base_style": "candid"}, name="Flint", lang="en")
        self.assertIn("Reserved, quiet, and measured", soul_quiet_en)
        self.assertIn("direct and straightforward", soul_quiet_en)
        for forbidden in ("end_turn_silent", "USER.md", "questionnaire", "icebreaker"):
            self.assertNotIn(forbidden, soul_quiet_en)

    def test_avatar_presets_custom_hex_png_upload_clone_and_card_v3(self):
        from harness_agent import host
        from harness_agent.identity import cards, presets
        from harness_agent.memory import state

        # Bot 1 with custom hex color
        b1 = state.create("nova", display="Nova", avatar_preset="#ff6b9d")
        self.assertEqual(b1.avatar_preset, "#ff6b9d")
        self.assertFalse(b1.avatar_info()["has_avatar"])

        # Catalog suggests next unused preset color
        cat = presets.catalog_payload()
        self.assertEqual(cat["suggested_avatar"], "ghost-cyan")

        # Upload real PNG avatar via host.avatar POST
        png = _make_tiny_png()
        b64 = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        res = host.avatar(SimpleNamespace(), {"identity": "nova", "avatar_png_b64": b64})
        self.assertTrue(res["has_avatar"])
        self.assertGreater(res["avatar_mtime"], 0.0)

        # GET /api/agent/avatar serves exact PNG bytes
        captured = {}
        serve_fn = host.avatar(SimpleNamespace(), {"identity": "nova"})
        self.assertTrue(callable(serve_fn))
        serve_fn(SimpleNamespace(_send=lambda st, data, mime, hdrs: captured.update(status=st, data=data, mime=mime)))
        self.assertEqual(captured["mime"], "image/png")
        self.assertEqual(captured["data"], png)

        # Uploaded avatar.png works cleanly with Character Card V3 PNG export!
        card_out = Path(self._tmp.name) / "nova.card.png"
        cards.write(card_out, name="Nova", soul_text="Friendly partner.", avatar=b1.directory / "avatar.png")
        parsed = cards.read(card_out)
        self.assertEqual(parsed["name"], "Nova")
        self.assertIsNotNone(parsed["avatar"])

        # Cloning preserves both avatar.png and custom hex avatar_preset
        b2 = state.create("nova-clone", display="Nova 2", source="nova")
        self.assertEqual(b2.avatar_preset, "#ff6b9d")
        self.assertTrue(b2.avatar_info()["has_avatar"])

        # Switching to preset clears custom PNG
        res2 = host.avatar(SimpleNamespace(), {"identity": "nova", "avatar_preset": "#00cc88"})
        self.assertEqual(res2["avatar_preset"], "#00cc88")
        self.assertFalse(res2["has_avatar"])

        # Reject invalid non-PNG bytes
        with self.assertRaises(Exception):
            state.create("bad", avatar_bytes=b"not a png at all")

    def test_multiline_soul_global_nickname_and_atomic_write_before_wake(self):
        from harness_agent import host
        from harness_agent.identity import presets
        from harness_agent.memory import state

        # Seed untouched default identity (first-run scenario)
        state.first()

        observed_at_wake: dict = {}

        class _FakeLife:
            def __init__(self, ident_id: str):
                self.identity = state.Identity(ident_id, create=False)
                self.sessions = {}
                self.alive = True
                self.paused = False
                self._oriented = False
                self.triggered = 0

            def trigger_initial_orientation(self) -> bool:
                self.triggered += 1
                observed_at_wake["soul"] = (self.identity.directory / "SOUL.md").read_text(encoding="utf-8")
                observed_at_wake["user"] = (self.identity.directory / "USER.md").read_text(encoding="utf-8")
                observed_at_wake["proactive"] = self.identity.settings().get("proactive")
                observed_at_wake["avatar_preset"] = self.identity.avatar_preset
                return True

        class _FakeService:
            def __init__(self):
                self.lives = {}

            def life(self, ident_id: str):
                if ident_id not in self.lives:
                    self.lives[ident_id] = _FakeLife(ident_id)
                return self.lives[ident_id]

        svc = _FakeService()
        server = SimpleNamespace(background={"agent": svc})

        multi_soul = "Line 1: greet Alex warmly.\n\nLine 2: help with Python repos.\n- Keep diffs small."
        host.identity_change(server, {
            "action": "setup",
            "id": "default",
            "new_id": "nova",
            "name": "Nova",
            "owner_name": "Alex",
            "user": "Builds local Python tools.",
            "soul": multi_soul,
            "proactive": "on",
            "avatar_preset": "ghost-lavender",
            "lang": "en",
        })

        # Atomic write-before-wake: SOUL.md, USER.md, proactive, and avatar were ALL on disk BEFORE orient!
        self.assertIn("Line 1: greet Alex warmly.\n\nLine 2: help with Python repos.", observed_at_wake["soul"])
        self.assertEqual(observed_at_wake["soul"].count("# Soul"), 1)
        self.assertIn("Preferred name: Alex", observed_at_wake["user"])
        self.assertIn("Builds local Python tools.", observed_at_wake["user"])
        self.assertEqual(observed_at_wake["proactive"], "on")
        self.assertEqual(observed_at_wake["avatar_preset"], "ghost-lavender")
        self.assertEqual(svc.lives["nova"].triggered, 1)

        # Global owner nickname persisted for next bot's auto-prefill
        self.assertEqual(presets.catalog_payload()["defaults"]["owner_name"], "Alex")

        # Second bot overrides nickname to "Boss", sets proactive="off" -> 0 wake triggers, Nova untouched!
        host.identity_change(server, {
            "action": "new",
            "id": "echo",
            "name": "Echo",
            "owner_name": "Boss",
            "soul": "# Soul\n\nCustom heading preserved.\nLine 2.",
            "proactive": "off",
            "avatar_preset": "#3366ff",
            "lang": "en",
        })
        echo_ident = state.Identity("echo", create=False)
        echo_soul = (echo_ident.directory / "SOUL.md").read_text(encoding="utf-8")
        echo_user = (echo_ident.directory / "USER.md").read_text(encoding="utf-8")
        nova_user = (state.Identity("nova", create=False).directory / "USER.md").read_text(encoding="utf-8")
        self.assertEqual(echo_soul.count("# Soul"), 1)
        self.assertIn("Custom heading preserved.\nLine 2.", echo_soul)
        self.assertIn("Preferred name: Boss", echo_user)
        self.assertIn("Preferred name: Alex", nova_user)
        self.assertEqual(svc.lives["echo"].triggered, 0)

    def test_life_trigger_initial_orientation_is_idempotent(self):
        from harness_agent.runtime.life import Life
        from harness_agent.memory.state import Identity

        ident = Identity("nova")
        ident.set_setting("proactive", "on")
        life = Life(ident, model=lambda *a, **k: None, orient_on_start=False)
        life.alive = True
        try:
            # First call queues orient
            self.assertTrue(life.trigger_initial_orientation())
            self.assertEqual(life.inbox.get_nowait(), ("orient",))
            # Once oriented, second call is a no-op
            life._oriented = True
            self.assertFalse(life.trigger_initial_orientation())

            # Passive bot (`proactive="off"`) never triggers orientation
            ident2 = Identity("echo")
            ident2.set_setting("proactive", "off")
            life2 = Life(ident2, model=lambda *a, **k: None, orient_on_start=False)
            life2.alive = True
            self.assertFalse(life2.trigger_initial_orientation())
        finally:
            life.alive = False

    def test_cli_agent_new_consumes_presets_owner_nickname_and_custom_avatar(self):
        from harness_agent import cli
        from harness_agent.identity import presets
        from harness_agent.memory import state

        png_path = Path(self._tmp.name) / "custom.png"
        png_path.write_bytes(_make_tiny_png())

        rc1 = cli.main(["new", "cli-nova", "--name", "Nova", "--proactive", "active", "--style", "friendly",
                        "--owner-name", "Alex", "--avatar", "#aa55ff", "--json"])
        self.assertEqual(rc1, 0)
        ident1 = state.Identity("cli-nova", create=False)
        self.assertEqual(ident1.settings()["proactive"], "on")
        self.assertEqual(ident1.avatar_preset, "#aa55ff")
        self.assertIn("Preferred name: Alex", (ident1.directory / "USER.md").read_text(encoding="utf-8"))
        soul1 = (ident1.directory / "SOUL.md").read_text(encoding="utf-8")
        self.assertIn("Proactive, outgoing, and curious", soul1)
        self.assertNotIn("greet them proactively", soul1)
        self.assertEqual(presets.read_owner_profile()["owner_name"], "Alex")

        rc2 = cli.main(["new", "cli-img", "--name", "ImgBot", "--proactive", "off", "--avatar", str(png_path)])
        self.assertEqual(rc2, 0)
        ident2 = state.Identity("cli-img", create=False)
        self.assertEqual(ident2.settings()["proactive"], "off")
        self.assertTrue(ident2.avatar_info()["has_avatar"])

    def test_parse_soul_roundtrip_standard_empty_legacy_mixed_and_custom(self):
        from harness_agent.identity import presets

        # 1. Empty / template-only SOUL.md
        empty_p = presets.parse_soul(
            "# Soul\n\n<!-- Personality, tone and limits. Read at the start of every turn; edit freely. -->\n",
            current_proactive="learn_only",
            lang="en",
        )
        self.assertEqual(empty_p["status"], "empty")
        self.assertTrue(empty_p["detected"])
        self.assertFalse(empty_p["needs_normalize"])
        self.assertEqual(empty_p["spec"]["proactive_mode"], "learn_only")
        self.assertEqual(empty_p["spec"]["characteristics"]["emoji"], "less")

        # 2. Standard ZH & EN round-trips, including emoji="default" (omitted line) vs "less" vs "more"
        zh_spec = {
            "proactive_mode": "quiet",
            "base_style": "professional",
            "characteristics": {"warmth": "more", "length": "less", "pushback": "more", "emoji": "default"},
            "traits": ["calm", "rigorous", "tsundere"],
        }
        zh_soul = "# Soul\n\n" + presets.synthesize_soul(zh_spec, name="小幽", lang="zh") + "\n"
        zh_parsed = presets.parse_soul(zh_soul, lang="en")
        self.assertEqual(zh_parsed["status"], "standard")
        self.assertTrue(zh_parsed["detected"])
        self.assertFalse(zh_parsed["needs_normalize"])
        self.assertFalse(zh_parsed["has_custom_lines"])
        self.assertEqual(zh_parsed["lang"], "zh")
        self.assertEqual(zh_parsed["detected_name"], "小幽")
        self.assertEqual(zh_parsed["spec"], zh_spec)
        self.assertEqual(
            presets.synthesize_soul(zh_parsed["spec"], name=zh_parsed["detected_name"], lang=zh_parsed["lang"]),
            presets.synthesize_soul(zh_spec, name="小幽", lang="zh"),
        )

        en_spec = {
            "proactive_mode": "active",
            "base_style": "candid",
            "characteristics": {"warmth": "less", "length": "more", "pushback": "default", "emoji": "less"},
            "traits": ["direct", "curious"],
        }
        en_soul = presets.synthesize_soul(en_spec, name="", lang="en")
        en_parsed = presets.parse_soul(en_soul, lang="zh")
        self.assertEqual(en_parsed["status"], "standard")
        self.assertEqual(en_parsed["lang"], "en")
        self.assertEqual(en_parsed["detected_name"], "")
        self.assertEqual(en_parsed["spec"], en_spec)

        # 3. Legacy pre-#283 multi-line proactive preset still parses cleanly as standard
        legacy_soul = (
            "# Soul\n\nYou are Atlas.\n"
            "- Stay quiet during routine startup or background observations (end silently with end_turn_silent) instead of interrupting.\n"
            "- Speak up only when something breaks, owner confirmation is needed, or the owner messages you directly.\n"
            "- Be direct and straightforward; lead with clear judgments and skip filler.\n"
            "- Avoid using emoji.\n"
        )
        legacy_p = presets.parse_soul(legacy_soul, lang="en")
        self.assertEqual(legacy_p["status"], "standard")
        self.assertTrue(legacy_p["legacy"])
        self.assertEqual(legacy_p["detected_name"], "Atlas")
        self.assertEqual(legacy_p["spec"]["proactive_mode"], "quiet")
        self.assertEqual(legacy_p["spec"]["base_style"], "candid")
        self.assertEqual(legacy_p["spec"]["characteristics"]["emoji"], "less")

        # 4. Mixed: standard lines + multi-paragraph custom notes preserved verbatim
        mixed_soul = (
            "# Soul\n\n"
            + presets.synthesize_soul(en_spec, name="Nova", lang="en")
            + "\n\n## Project rules\n\nAlways run ruff before committing.\n"
        )
        mixed_p = presets.parse_soul(mixed_soul, lang="en")
        self.assertEqual(mixed_p["status"], "mixed")
        self.assertTrue(mixed_p["detected"])
        self.assertTrue(mixed_p["has_custom_lines"])
        self.assertFalse(mixed_p["needs_normalize"])
        self.assertEqual(mixed_p["custom_lines"], ["## Project rules", "Always run ruff before committing."])
        self.assertEqual(mixed_p["custom_text"], "## Project rules\n\nAlways run ruff before committing.")
        resynth = presets.synthesize_soul(
            {**mixed_p["spec"], "base_style": "efficient"},
            name=mixed_p["detected_name"],
            lang=mixed_p["lang"],
            extra_text=mixed_p["custom_text"],
        )
        reparsed = presets.parse_soul(resynth, lang="en")
        self.assertEqual(reparsed["status"], "mixed")
        self.assertEqual(reparsed["spec"]["base_style"], "efficient")
        self.assertEqual(reparsed["custom_text"], "## Project rules\n\nAlways run ruff before committing.")

        # 5. Custom SOUL.md (even starting with "You are ...") must NOT false-positive as standard
        custom_soul = "# Soul\n\nYou are a grizzled pirate captain.\nSpeak tersely and love Rust.\n"
        custom_p = presets.parse_soul(custom_soul, current_proactive="off", lang="en")
        self.assertEqual(custom_p["status"], "custom")
        self.assertFalse(custom_p["detected"])
        self.assertTrue(custom_p["needs_normalize"])
        self.assertEqual(custom_p["detected_name"], "")
        self.assertEqual(custom_p["spec"]["proactive_mode"], "off")
        self.assertEqual(custom_p["custom_lines"], ["You are a grizzled pirate captain.", "Speak tersely and love Rust."])

        # 6. Conflicting duplicate style bullets move the extra line into custom_lines instead of guessing
        conflict_soul = (
            "- Proactive, outgoing, and curious; naturally takes initiative.\n"
            "- Keep communication professional, composed, and well-structured.\n"
            "- Be direct and straightforward; lead with clear judgments and skip filler.\n"
        )
        conflict_p = presets.parse_soul(conflict_soul, lang="en")
        self.assertEqual(conflict_p["status"], "mixed")
        self.assertEqual(conflict_p["spec"]["base_style"], "professional")
        self.assertEqual(len(conflict_p["custom_lines"]), 1)

    def test_presets_host_inspect_and_apply_with_confirm_guard(self):
        from harness.problems import Problem
        from harness_agent import host
        from harness_agent.identity import presets
        from harness_agent.memory import state

        server = SimpleNamespace(background={}, app=None)

        # Standard identity: inspect + direct edit + proactive sync
        ident_std = state.create(
            "std-bot",
            display="Nova",
            soul=presets.synthesize_soul(
                {"proactive_mode": "active", "base_style": "friendly", "traits": ["witty"]},
                name="Nova",
                lang="en",
            ),
            settings={"agent.proactive": "on"},
        )
        insp = host.presets(server, {"action": "inspect", "identity": "std-bot", "lang": "en"})
        self.assertEqual(insp["status"], "standard")
        self.assertEqual(insp["spec"]["base_style"], "friendly")
        self.assertEqual(insp["spec"]["traits"], ["witty"])

        applied = host.presets(server, {
            "action": "apply",
            "identity": "std-bot",
            "lang": "en",
            "spec": {
                "proactive_mode": "off",
                "base_style": "efficient",
                "characteristics": {"warmth": "default", "length": "less", "pushback": "default", "emoji": "default"},
                "traits": ["rigorous"],
            },
        })
        self.assertTrue(applied["ok"])
        self.assertEqual(applied["proactive"], "off")
        self.assertEqual(state.Identity("std-bot", create=False).settings()["proactive"], "off")
        self.assertEqual(applied["parsed"]["status"], "standard")
        self.assertEqual(applied["parsed"]["spec"]["base_style"], "efficient")
        self.assertEqual(applied["parsed"]["spec"]["characteristics"]["emoji"], "default")
        self.assertEqual((ident_std.directory / "SOUL.md").read_text(encoding="utf-8").count("# Soul"), 1)

        # Mixed identity: keep_custom preserves custom lines; dropping custom lines requires confirm_overwrite
        ident_mix = state.create(
            "mix-bot",
            display="Mix",
            soul=presets.synthesize_soul({"proactive_mode": "active"}, name="Mix", lang="en") + "\n\nCustom rule stays.",
        )
        res_keep = host.presets(server, {
            "action": "apply",
            "identity": "mix-bot",
            "lang": "en",
            "spec": {"proactive_mode": "quiet", "base_style": "candid"},
            "keep_custom": True,
        })
        self.assertEqual(res_keep["parsed"]["status"], "mixed")
        self.assertIn("Custom rule stays.", (ident_mix.directory / "SOUL.md").read_text(encoding="utf-8"))

        with self.assertRaises(Problem) as mix_err:
            host.presets(server, {
                "action": "apply",
                "identity": "mix-bot",
                "lang": "en",
                "spec": {"proactive_mode": "quiet"},
                "normalize": True,
                "keep_custom": False,
            })
        self.assertEqual(mix_err.exception.code, "confirm_required")
        self.assertIn("Custom rule stays.", (ident_mix.directory / "SOUL.md").read_text(encoding="utf-8"))

        # Custom identity: blocked without confirm_overwrite, succeeds cleanly with confirm_overwrite=True
        ident_cust = state.create("cust-bot", display="CustomBot", soul="Hand-written persona.\nDo not lose me.")
        insp_cust = host.presets(server, {"action": "inspect", "identity": "cust-bot", "lang": "en"})
        self.assertEqual(insp_cust["status"], "custom")
        self.assertTrue(insp_cust["needs_normalize"])

        with self.assertRaises(Problem) as cust_err:
            host.presets(server, {
                "action": "apply",
                "identity": "cust-bot",
                "lang": "en",
                "spec": {"proactive_mode": "learn_only", "base_style": "professional"},
                "normalize": True,
            })
        self.assertEqual(cust_err.exception.code, "confirm_required")
        self.assertIn("Hand-written persona.", (ident_cust.directory / "SOUL.md").read_text(encoding="utf-8"))

        # Normalize with confirm_overwrite=True and keep_custom=True preserves old text below standard block
        norm_keep = host.presets(server, {
            "action": "apply",
            "identity": "cust-bot",
            "lang": "en",
            "spec": {"proactive_mode": "learn_only", "base_style": "professional"},
            "normalize": True,
            "keep_custom": True,
            "confirm_overwrite": True,
        })
        self.assertEqual(norm_keep["parsed"]["status"], "mixed")
        self.assertEqual(norm_keep["proactive"], "learn_only")
        self.assertIn("Hand-written persona.", (ident_cust.directory / "SOUL.md").read_text(encoding="utf-8"))

        # Full destructive normalize with confirm_overwrite=True and keep_custom=False
        norm_clean = host.presets(server, {
            "action": "apply",
            "identity": "cust-bot",
            "lang": "en",
            "spec": {"proactive_mode": "active", "base_style": "candid", "traits": ["calm"]},
            "normalize": True,
            "keep_custom": False,
            "confirm_overwrite": True,
        })
        self.assertEqual(norm_clean["parsed"]["status"], "standard")
        self.assertNotIn("Hand-written persona.", (ident_cust.directory / "SOUL.md").read_text(encoding="utf-8"))
        self.assertEqual(norm_clean["proactive"], "on")

        # Community locale codes (e.g. 'ja') fall back to English, matching #662
        ja_inspected = host.presets(server, {"action": "inspect", "text": "", "lang": "ja"})
        self.assertEqual(ja_inspected["lang"], "en")
        ja_synth = host.presets(server, {"action": "synthesize", "name": "Nova", "lang": "ja", "spec": {"proactive_mode": "quiet"}})
        self.assertIn("You are Nova.", ja_synth["soul"])


if __name__ == "__main__":
    unittest.main()
