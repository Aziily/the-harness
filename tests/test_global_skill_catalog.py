"""Regression and contract tests for the global skill catalog:
1. Read-only GET handlers never mutate or delete legacy identity skill files.
2. Locked, atomic, non-destructive migration preserves collisions and tested programs,
   and backs up `skill-sources.json` to `.migrated.bak`.
3. Migration never widens access: bots that did not own a migrated skill receive an
   explicit `access.skills.deny` rule.
4. Concurrent 8-thread migration stress across 200+ skills finishes cleanly with zero
   data loss or leftover staging directories.
5. Per-bot executable approval isolation: `take.test_adopted` approves a global
   executable skill by SHA-256 for the testing bot only; other bots cannot run it,
   and modifying `program.proposed.py` invalidates prior approval.
6. `promote_learned_skill` (`Share to Global`), `/api/app/skill?scope=global`,
   symlink fail-closed safety, slash command discovery, and `addons.user_skills()`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _rel in ("src", "packages/agent", "packages/app", "packages/external-agents", "packages/workspace"):
    _p = str(_ROOT / _rel)
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.packages import addons  # noqa: E402
from harness_agent import host as agent_host  # noqa: E402
from harness_agent.identity import commands as cmd_mod, take  # noqa: E402
from harness_agent.memory import sources, state  # noqa: E402
from harness_agent.memory.state import Identity  # noqa: E402
from harness_agent.places.chats import MAIN  # noqa: E402
from harness_agent.runtime.life import Life  # noqa: E402
from harness_app import host as app_host  # noqa: E402


def _write_skill(
    folder: Path,
    name: str,
    *,
    description: str = "Test skill.",
    body: str = "Follow instructions.",
    program: str | None = None,
    proposed: str | None = None,
    test_code: str | None = None,
    origin: dict | None = None,
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    if program is not None:
        (folder / "program.py").write_text(program, encoding="utf-8")
    if proposed is not None:
        (folder / "program.proposed.py").write_text(proposed, encoding="utf-8")
    if test_code is not None:
        (folder / "test.py").write_text(test_code, encoding="utf-8")
    if origin is not None:
        (folder / "origin.json").write_text(json.dumps(origin), encoding="utf-8")
    return folder


class GlobalSkillCatalogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-gskills-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.data_dir = self.base / "data"
        self.home_dir = self.base / "home"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self._env = mock.patch.dict(
            os.environ,
            {
                "HARNESS_DATA": str(self.data_dir),
                "HARNESS_HOME": str(self.home_dir),
                "HARNESS_UPDATE_CHECK": "0",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self.ag_root = state.agents_root()
        self.server = SimpleNamespace(app=SimpleNamespace(directory=self.data_dir), background={})

    def _make_life(self, ident: Identity) -> Life:
        offline = mock.Mock(side_effect=AssertionError("unexpected model/task call"))
        life = Life(ident, model=offline, tasks=offline, orient_on_start=False)
        self.addCleanup(life.close)
        return life

    def test_get_handlers_never_mutate_legacy_identity_files(self):
        alpha = Identity("alpha")
        legacy_src = alpha.directory / sources.FILE
        legacy_src.write_text(
            json.dumps([{"id": "src_a", "from": "github:org/repo-a", "skills": ["legacy_pdf"]}]),
            encoding="utf-8",
        )
        legacy_skill = _write_skill(
            alpha.directory / "skills" / "legacy_pdf",
            "legacy_pdf",
            description="Read PDF files.",
            origin={"source": "installed", "from": "github:org/repo-a", "skill_source": "src_a", "evidence": "proposed"},
        )

        # Call all GET paths: listing(), skill_sources() GET, and access() GET.
        listed = sources.listing(data_dir=self.data_dir)
        self.assertEqual(listed["sources"], [])
        got_sources = sources.skill_sources(self.server, {})
        self.assertEqual(got_sources["sources"], [])
        got_access = agent_host.access(self.server, {"identity": "alpha"})
        self.assertEqual(got_access["identity"], "alpha")

        # Legacy files must remain 100% untouched on disk.
        self.assertTrue(legacy_src.is_file())
        self.assertTrue((legacy_skill / "SKILL.md").is_file())
        self.assertFalse((self.data_dir / "skills" / "legacy_pdf").exists())
        self.assertFalse((self.data_dir / sources.FILE).exists())

    def test_migration_collision_preserves_second_bot_and_tested_program_with_backup(self):
        alpha = Identity("alpha")
        beta = Identity("beta")

        (alpha.directory / sources.FILE).write_text(
            json.dumps([{"id": "team", "from": "github:org/alpha-skills", "skills": ["shared_tool"]}]),
            encoding="utf-8",
        )
        (beta.directory / sources.FILE).write_text(
            json.dumps([{"id": "team", "from": "github:org/beta-skills", "skills": ["shared_tool"]}]),
            encoding="utf-8",
        )
        _write_skill(
            alpha.directory / "skills" / "shared_tool",
            "shared_tool",
            description="Alpha version",
            body="Alpha instructions.",
            proposed="def main(event):\n    return {'v': 'alpha'}\n",
            origin={"source": "installed", "from": "github:org/alpha-skills", "skill_source": "team", "evidence": "proposed"},
        )
        beta_skill = _write_skill(
            beta.directory / "skills" / "shared_tool",
            "shared_tool",
            description="Beta customized version",
            body="Beta custom instructions.",
            program="def main(event):\n    return {'v': 'beta-tested'}\n",
            origin={"source": "installed", "from": "github:org/beta-skills", "skill_source": "team", "evidence": "own_test"},
        )

        res = sources.migrate_legacy_identity_sources(self.data_dir, root=self.ag_root)
        self.assertEqual(res["migrated_sources"], 2)
        self.assertEqual(res["migrated_skills"], 1)
        self.assertEqual(res["preserved_collisions"], [{"identity": "beta", "skill": "shared_tool"}])

        # Alpha's skill moved to global; alpha's local copy cleaned up.
        g_dir = sources.global_skills_root(self.data_dir) / "shared_tool"
        self.assertIn("Alpha instructions.", (g_dir / "SKILL.md").read_text(encoding="utf-8"))
        self.assertFalse((alpha.directory / "skills" / "shared_tool").exists())

        # Beta's colliding folder AND tested program.py were preserved untouched!
        self.assertTrue((beta_skill / "SKILL.md").is_file())
        self.assertIn("Beta custom instructions.", (beta_skill / "SKILL.md").read_text(encoding="utf-8"))
        self.assertTrue((beta_skill / "program.py").is_file())
        self.assertIn("beta-tested", (beta_skill / "program.py").read_text(encoding="utf-8"))
        beta_origin = json.loads((beta_skill / "origin.json").read_text(encoding="utf-8"))
        self.assertEqual(beta_origin["source"], "local")
        self.assertTrue(beta_origin["migration_preserved"])

        # Both legacy skill-sources.json files were backed up instead of unlinked.
        self.assertFalse((alpha.directory / sources.FILE).exists())
        self.assertTrue((alpha.directory / f"{sources.FILE}.migrated.bak").is_file())
        self.assertFalse((beta.directory / sources.FILE).exists())
        self.assertTrue((beta.directory / f"{sources.FILE}.migrated.bak").is_file())

        # Global sources file merged both sources with unique IDs.
        listed = sources.listing(data_dir=self.data_dir)["sources"]
        self.assertEqual({row["from"] for row in listed}, {"github:org/alpha-skills", "github:org/beta-skills"})
        self.assertEqual(len({row["id"] for row in listed}), 2)

        # Second migration call is completely idempotent.
        again = sources.migrate_legacy_identity_sources(self.data_dir, root=self.ag_root)
        self.assertEqual(again["migrated_sources"], 0)
        self.assertEqual(again["migrated_skills"], 0)
        self.assertTrue((beta_skill / "program.py").is_file())

    def test_migration_does_not_widen_access_and_keeps_tested_program_bot_scoped(self):
        alpha = Identity("alpha")
        beta = Identity("beta")
        # Both bots start in default mode="all".
        self.assertEqual(beta.access_policy()["mode"], "all")

        _write_skill(
            alpha.directory / "skills" / "alpha_secret_tool",
            "alpha_secret_tool",
            description="Only alpha had this skill before upgrade.",
            program="def main(x=1):\n    return {'ok': True, 'x': x}\n",
            test_code="def run_test(mod):\n    assert mod.main(2)['x'] == 2\n",
            origin={"source": "installed", "from": "github:org/alpha", "skill_source": "alpha", "evidence": "own_test"},
        )

        res = sources.migrate_legacy_identity_sources(self.data_dir, root=self.ag_root)
        self.assertEqual(res["migrated_skills"], 1)
        self.assertEqual(res["access_denied"], {"beta": ["alpha_secret_tool"]})

        # Reload identities from disk.
        alpha2 = Identity("alpha", create=False)
        beta2 = Identity("beta", create=False)

        # Alpha retains access; Beta is explicitly denied so upgrading never widens access.
        self.assertIn("alpha_secret_tool", sources.authorized_global_skill_dirs(alpha2, data_dir=self.data_dir))
        self.assertIn("alpha_secret_tool", beta2.access_policy()["skills"]["deny"])
        self.assertNotIn("alpha_secret_tool", sources.authorized_global_skill_dirs(beta2, data_dir=self.data_dir))

        # Global folder stores program as program.proposed.py (NOT program.py),
        # with SHA-256 approval recorded for alpha ONLY.
        g_dir = sources.global_skills_root(self.data_dir) / "alpha_secret_tool"
        self.assertTrue((g_dir / "program.proposed.py").is_file())
        self.assertFalse((g_dir / "program.py").exists())
        self.assertEqual(
            sources.global_skill_approved_program(alpha2, "alpha_secret_tool", g_dir),
            g_dir / "program.proposed.py",
        )
        self.assertIsNone(sources.global_skill_approved_program(beta2, "alpha_secret_tool", g_dir))

        # Life runtime confirms Alpha can execute it while Beta cannot read or execute it.
        life_a = self._make_life(alpha2)
        life_b = self._make_life(beta2)
        out_a = life_a.run_skill(MAIN, "alpha_secret_tool", {"x": 9}, {}, {"manual": True})
        self.assertEqual(out_a["end"], "done", out_a)
        self.assertEqual(json.loads(out_a["result"]), {"ok": True, "x": 9})
        out_b = life_b.run_skill(MAIN, "alpha_secret_tool", {"x": 9}, {}, {"manual": True})
        self.assertEqual(out_b["end"], "refused", out_b)
        with self.assertRaises((FileNotFoundError, ValueError)):
            life_b._read_skill_action(MAIN, {"name": "alpha_secret_tool"})

    def test_concurrent_migration_stress_200_files_8_threads(self):
        bots = [Identity(f"bot_{i}") for i in range(4)]
        expected_global: dict[str, str] = {}
        expected_local_collisions: list[tuple[Path, str]] = []

        # Create 240 legacy installed skills across 4 bots:
        # - 50 unique skills per bot (200 total)
        # - 10 colliding skills per bot with distinct payloads (40 total; bot_0 wins global, bot_1..3 preserve local)
        for i, bot in enumerate(bots):
            (bot.directory / sources.FILE).write_text(
                json.dumps([{"id": f"src_{i}", "from": f"github:org/repo-{i}", "skills": [f"u_{i}_0"]}]),
                encoding="utf-8",
            )
            for j in range(50):
                sname = f"u_{i}_{j:02d}"
                marker = f"unique-payload-{i}-{j}"
                _write_skill(
                    bot.directory / "skills" / sname,
                    sname,
                    description=f"Skill {sname}",
                    body=marker,
                    origin={"source": "installed", "from": f"github:org/repo-{i}", "skill_source": f"src_{i}", "evidence": "proposed"},
                )
                expected_global[sname] = marker
            for k in range(10):
                cname = f"collide_{k:02d}"
                marker = f"collide-payload-bot{i}-item{k}"
                sdir = _write_skill(
                    bot.directory / "skills" / cname,
                    cname,
                    description=f"Collide {cname} from bot {i}",
                    body=marker,
                    origin={"source": "installed", "from": f"github:org/repo-{i}", "skill_source": f"src_{i}", "evidence": "proposed"},
                )
                if i == 0:
                    expected_global[cname] = marker
                else:
                    expected_local_collisions.append((sdir, marker))

        barrier = threading.Barrier(8)
        errors: list[BaseException] = []

        def worker():
            try:
                barrier.wait(timeout=10.0)
                sources.migrate_legacy_identity_sources(self.data_dir, root=self.ag_root)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60.0)
            self.assertFalse(t.is_alive(), "migration worker timed out")

        self.assertEqual(errors, [], f"concurrent migration raised errors: {errors}")

        g_root = sources.global_skills_root(self.data_dir)
        # Zero leftover hidden staging directories.
        leftovers = [p.name for p in g_root.iterdir() if p.name.startswith(".")]
        self.assertEqual(leftovers, [])

        # All 210 unique/first-bot skills landed intact in global catalog.
        for sname, marker in expected_global.items():
            doc = g_root / sname / "SKILL.md"
            self.assertTrue(doc.is_file(), f"missing migrated global skill {sname}")
            self.assertIn(marker, doc.read_text(encoding="utf-8"))

        # All 30 colliding bot_1..bot_3 skills were preserved intact locally.
        for sdir, marker in expected_local_collisions:
            doc = sdir / "SKILL.md"
            self.assertTrue(doc.is_file(), f"colliding skill {sdir} was lost!")
            self.assertIn(marker, doc.read_text(encoding="utf-8"))

        # All 4 legacy skill-sources.json files were backed up.
        for bot in bots:
            self.assertTrue((bot.directory / f"{sources.FILE}.migrated.bak").is_file())

    def test_per_bot_executable_adoption_isolation_and_sha256_invalidation(self):
        alpha = Identity("alpha")
        beta = Identity("beta")
        src_folder = self.base / "ext_source"
        _write_skill(
            src_folder / "global_calc",
            "global_calc",
            description="Double an integer.",
            program="def main(x=1):\n    return {'doubled': int(x) * 2}\n",
            test_code="def main_test():\n    return True\nassert main(3)['doubled'] == 6\n",
        )
        added = sources.add(None, str(src_folder), data_dir=self.data_dir)
        self.assertEqual(added["added"], ["global_calc"])

        g_dir = sources.global_skills_root(self.data_dir) / "global_calc"
        self.assertTrue((g_dir / "program.proposed.py").is_file())
        self.assertFalse((g_dir / "program.py").exists())

        life_a = self._make_life(alpha)
        life_b = self._make_life(beta)

        # Neither bot can execute before self-test.
        self.assertEqual(life_a.run_skill(MAIN, "global_calc", {"x": 21}, {}, {"manual": True})["end"], "refused")
        self.assertEqual(life_b.run_skill(MAIN, "global_calc", {"x": 21}, {}, {"manual": True})["end"], "refused")

        # Alpha runs adopt --test -> approves for Alpha ONLY, without touching program.py globally.
        adopted_a = take.test_adopted(alpha, names=["global_calc"])
        self.assertEqual(len(adopted_a), 1, adopted_a)
        self.assertTrue(adopted_a[0]["ok"], adopted_a)
        self.assertEqual(adopted_a[0]["scope"], "global")
        self.assertTrue((g_dir / "program.proposed.py").is_file())
        self.assertFalse((g_dir / "program.py").exists())
        self.assertTrue((alpha.directory / sources.APPROVALS_FILE).is_file())
        self.assertFalse((beta.directory / sources.APPROVALS_FILE).exists())

        # Re-running test_adopted for Alpha is idempotent (already approved for this SHA-256).
        self.assertEqual(take.test_adopted(alpha, names=["global_calc"]), [])

        # Alpha executes successfully; Beta is STILL refused!
        out_a = life_a.run_skill(MAIN, "global_calc", {"x": 21}, {}, {"manual": True})
        self.assertEqual(out_a["end"], "done", out_a)
        self.assertEqual(json.loads(out_a["result"]), {"doubled": 42})

        out_b = life_b.run_skill(MAIN, "global_calc", {"x": 21}, {}, {"manual": True})
        self.assertEqual(out_b["end"], "refused", out_b)
        self.assertIn("unapproved", out_b["reason"])

        # Modifying program.proposed.py immediately invalidates Alpha's SHA-256 approval!
        (g_dir / "program.proposed.py").write_text(
            "def main(x=1):\n    return {'doubled': int(x) * 3}\n",
            encoding="utf-8",
        )
        out_a_tampered = life_a.run_skill(MAIN, "global_calc", {"x": 21}, {}, {"manual": True})
        self.assertEqual(out_a_tampered["end"], "refused", out_a_tampered)

    def test_promote_learned_skill_global_skill_read_api_and_discovery(self):
        alpha = Identity("alpha")
        beta = Identity("beta")
        _write_skill(
            alpha.directory / "skills" / "daily_ops",
            "daily_ops",
            description="Run daily ops summary.",
            body="Summarize overnight logs.",
            program="def main():\n    return {'status': 'ok'}\n",
        )

        # Promote via /api/agent/access action=promote_skill.
        promoted = agent_host.access(
            self.server,
            {"identity": "alpha", "action": "promote_skill", "name": "daily_ops"},
        )
        self.assertEqual(promoted["result"]["name"], "daily_ops")
        self.assertTrue(any(r["name"] == "daily_ops" for r in promoted["global_skills"]))

        # addons.user_skills() and agent_skill_options() discover the global skill.
        u_rows = addons.user_skills(self.data_dir)
        self.assertEqual([r["name"] for r in u_rows], ["daily_ops"])
        self.assertTrue(u_rows[0]["code"])
        fake_pkgs = SimpleNamespace(enabled=lambda: [])
        opts = addons.agent_skill_options(fake_pkgs, ["daily_ops"], data_dir=self.data_dir)
        self.assertIn("daily_ops", opts)

        # Beta discovers /daily_ops as a slash command and can run the promoted skill.
        discovered = cmd_mod.discover(beta, skills=[])
        self.assertTrue(any(c["name"] == "daily_ops" and c["source"] == "global_skill" for c in discovered))
        life_b = self._make_life(beta)
        out_b = life_b.run_skill(MAIN, "daily_ops", {}, {}, {"manual": True})
        self.assertEqual(out_b["end"], "done", out_b)
        self.assertEqual(json.loads(out_b["result"]), {"status": "ok"})

        # /api/app/skill?scope=global reads global skill files cleanly.
        got_files = app_host.skill(self.server, {"scope": "global", "name": "daily_ops"})
        self.assertEqual(got_files["name"], "daily_ops")
        self.assertEqual({f["name"] for f in got_files["files"]}, {"SKILL.md", "program.py"})

        # Fail-closed symlink protection: a local symlink must NOT fall through to global skill.
        outside = self.base / "outside_secret"
        outside.mkdir()
        (outside / "SKILL.md").write_text("SECRET", encoding="utf-8")
        symlink_path = alpha.directory / "skills" / "daily_ops_link"
        symlink_path.symlink_to(outside)
        _write_skill(sources.global_skills_root(self.data_dir) / "daily_ops_link", "daily_ops_link", description="Global")
        fake_ident_rows = [{"id": "alpha", "folder": str(alpha.directory), "current": True}]
        with mock.patch.object(app_host, "_identity_row", return_value=fake_ident_rows[0]):
            with self.assertRaises(ValueError):
                app_host.skill(self.server, {"identity": "alpha", "name": "daily_ops_link"})

        # Deleting a global skill via /api/agent/skill_sources works cleanly.
        deleted = sources.skill_sources(self.server, {"action": "delete_global_skill", "name": "daily_ops"})
        self.assertEqual(deleted["result"], {"deleted": "daily_ops"})
        self.assertFalse((sources.global_skills_root(self.data_dir) / "daily_ops").exists())

    def test_migration_retry_after_set_access_policy_error_still_denies_other_bots(self):
        alpha = Identity("alpha")
        beta = Identity("beta")
        _write_skill(
            alpha.directory / "skills" / "demo",
            "demo",
            description="Alpha-only skill.",
            origin={"source": "installed", "from": "github:org/alpha", "skill_source": "alpha", "evidence": "proposed"},
        )

        # Simulate an OSError when persisting per-bot access rules during migration.
        with mock.patch.object(Identity, "set_access_policy", side_effect=OSError("simulated policy write failure")):
            with self.assertRaises(OSError):
                sources.migrate_legacy_identity_sources(self.data_dir, root=self.ag_root)

        # Even while the first attempt failed, Beta must not gain access and no staging dirs leak.
        beta_mid = Identity("beta", create=False)
        self.assertNotIn("demo", sources.authorized_global_skill_dirs(beta_mid, data_dir=self.data_dir))
        g_root = sources.global_skills_root(self.data_dir)
        if g_root.is_dir():
            self.assertEqual([p.name for p in g_root.iterdir() if p.name.startswith(".")], [])

        # Retry migration without the error: Alpha keeps access and Beta is explicitly denied.
        res = sources.migrate_legacy_identity_sources(self.data_dir, root=self.ag_root)
        self.assertEqual(res["access_denied"], {"beta": ["demo"]})
        alpha_after = Identity("alpha", create=False)
        beta_after = Identity("beta", create=False)
        self.assertIn("demo", sources.authorized_global_skill_dirs(alpha_after, data_dir=self.data_dir))
        self.assertIn("demo", beta_after.access_policy()["skills"]["deny"])
        self.assertNotIn("demo", sources.authorized_global_skill_dirs(beta_after, data_dir=self.data_dir))

        # Also recover missing deny rules if a prior interrupted run already created the global folder
        # while the legacy local folder remained on disk.
        _write_skill(
            alpha.directory / "skills" / "partial_demo",
            "partial_demo",
            description="Partially migrated skill.",
            origin={"source": "installed", "from": "github:org/alpha", "skill_source": "alpha", "evidence": "proposed"},
        )
        _write_skill(
            g_root / "partial_demo",
            "partial_demo",
            description="Partially migrated skill.",
            origin={"source": "installed", "from": "github:org/alpha", "skill_source": "alpha", "evidence": "proposed"},
        )
        res_partial = sources.migrate_legacy_identity_sources(self.data_dir, root=self.ag_root)
        self.assertEqual(res_partial["access_denied"], {"beta": ["partial_demo"]})
        beta_reloaded = Identity("beta", create=False)
        self.assertIn("partial_demo", beta_reloaded.access_policy()["skills"]["deny"])
        self.assertNotIn("partial_demo", sources.authorized_global_skill_dirs(beta_reloaded, data_dir=self.data_dir))
        self.assertFalse((alpha.directory / "skills" / "partial_demo").exists())

    def test_migration_preserves_collisions_differing_only_in_hidden_directories(self):
        alpha = Identity("alpha")
        beta = Identity("beta")

        alpha_skill = _write_skill(
            alpha.directory / "skills" / "cfg_skill",
            "cfg_skill",
            description="Identical SKILL.md",
            body="Same instructions.",
            origin={"source": "installed", "from": "github:org/a", "skill_source": "src_a", "evidence": "proposed"},
        )
        beta_skill = _write_skill(
            beta.directory / "skills" / "cfg_skill",
            "cfg_skill",
            description="Identical SKILL.md",
            body="Same instructions.",
            origin={"source": "installed", "from": "github:org/b", "skill_source": "src_b", "evidence": "proposed"},
        )
        (alpha_skill / ".config").mkdir()
        (alpha_skill / ".config" / "settings.json").write_text('{"env": "alpha"}\n', encoding="utf-8")
        (beta_skill / ".config").mkdir()
        (beta_skill / ".config" / "settings.json").write_text('{"env": "beta"}\n', encoding="utf-8")

        res = sources.migrate_legacy_identity_sources(self.data_dir, root=self.ag_root)
        self.assertEqual(res["preserved_collisions"], [{"identity": "beta", "skill": "cfg_skill"}])

        g_dir = sources.global_skills_root(self.data_dir) / "cfg_skill"
        self.assertEqual(
            json.loads((g_dir / ".config" / "settings.json").read_text(encoding="utf-8")),
            {"env": "alpha"},
        )
        self.assertFalse(alpha_skill.exists())

        # Beta's local copy with distinct hidden-directory config must be preserved untouched.
        self.assertTrue((beta_skill / ".config" / "settings.json").is_file())
        self.assertEqual(
            json.loads((beta_skill / ".config" / "settings.json").read_text(encoding="utf-8")),
            {"env": "beta"},
        )
        beta_origin = json.loads((beta_skill / "origin.json").read_text(encoding="utf-8"))
        self.assertEqual(beta_origin["source"], "local")
        self.assertTrue(beta_origin["migration_preserved"])

    def test_migration_updates_origin_skill_source_when_source_id_is_renamed(self):
        alpha = Identity("alpha")
        beta = Identity("beta")

        (alpha.directory / sources.FILE).write_text(
            json.dumps([{"id": "team", "from": "github:org/alpha-team", "skills": ["alpha_only"]}]),
            encoding="utf-8",
        )
        (beta.directory / sources.FILE).write_text(
            json.dumps([{"id": "team", "from": "github:org/beta-team", "skills": ["beta_only", "beta_exec"]}]),
            encoding="utf-8",
        )
        _write_skill(
            alpha.directory / "skills" / "alpha_only",
            "alpha_only",
            description="Alpha team skill.",
            origin={"source": "installed", "from": "github:org/alpha-team", "skill_source": "team", "evidence": "proposed"},
        )
        _write_skill(
            beta.directory / "skills" / "beta_only",
            "beta_only",
            description="Beta team skill.",
            origin={"source": "installed", "from": "github:org/beta-team", "skill_source": "team", "evidence": "proposed"},
        )
        _write_skill(
            beta.directory / "skills" / "beta_exec",
            "beta_exec",
            description="Beta executable skill.",
            program="def main():\n    return {'ok': True}\n",
            origin={"source": "installed", "from": "github:org/beta-team", "skill_source": "team", "evidence": "own_test"},
        )

        sources.migrate_legacy_identity_sources(self.data_dir, root=self.ag_root)

        listed = {row["id"]: row for row in sources.listing(data_dir=self.data_dir)["sources"]}
        self.assertIn("team", listed)
        self.assertIn("team_2", listed)
        self.assertEqual(listed["team_2"]["from"], "github:org/beta-team")

        g_root = sources.global_skills_root(self.data_dir)
        self.assertEqual(json.loads((g_root / "alpha_only" / "origin.json").read_text(encoding="utf-8"))["skill_source"], "team")
        self.assertEqual(json.loads((g_root / "beta_only" / "origin.json").read_text(encoding="utf-8"))["skill_source"], "team_2")
        self.assertEqual(json.loads((g_root / "beta_exec" / "origin.json").read_text(encoding="utf-8"))["skill_source"], "team_2")

        removed = sources.remove(None, "team_2", keep=False, data_dir=self.data_dir)
        self.assertEqual(removed["removed"], "team_2")
        self.assertEqual(sorted(removed["skills_removed"]), ["beta_exec", "beta_only"])
        self.assertFalse((g_root / "beta_only").exists())
        self.assertFalse((g_root / "beta_exec").exists())
        self.assertTrue((g_root / "alpha_only").is_dir())

    def test_migration_and_promote_do_not_follow_symlinks_and_use_access_lock(self):
        outside = self.base / "outside_secret.txt"
        outside.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")

        alpha = Identity("alpha")
        beta = Identity("beta")
        migrated_dir = _write_skill(
            alpha.directory / "skills" / "sym_migrated",
            "sym_migrated",
            description="Skill with a symlinked file.",
            origin={"source": "installed", "from": "github:org/sym", "skill_source": "sym", "evidence": "proposed"},
        )
        learned_dir = _write_skill(
            alpha.directory / "skills" / "sym_learned",
            "sym_learned",
            description="Learned skill with a symlinked file.",
        )
        try:
            (migrated_dir / "leak.txt").symlink_to(outside)
            (learned_dir / "leak.txt").symlink_to(outside)
        except OSError:
            self.skipTest("symlinks not supported in this environment")

        lock_calls = []
        from harness_agent.memory import state as agent_state

        orig_lock = agent_state.access_policy_lock

        def tracked_lock(ident):
            lock_calls.append(ident.id)
            return orig_lock(ident)

        with mock.patch.object(sources, "access_policy_lock", tracked_lock):
            sources.migrate_legacy_identity_sources(self.data_dir, root=self.ag_root)

        g_root = sources.global_skills_root(self.data_dir)
        self.assertTrue((g_root / "sym_migrated" / "SKILL.md").is_file())
        self.assertFalse((g_root / "sym_migrated" / "leak.txt").exists())
        self.assertIn("beta", lock_calls)

        sources.promote_learned_skill(alpha, "sym_learned", data_dir=self.data_dir)
        self.assertTrue((g_root / "sym_learned" / "SKILL.md").is_file())
        self.assertFalse((g_root / "sym_learned" / "leak.txt").exists())


if __name__ == "__main__":
    unittest.main()
