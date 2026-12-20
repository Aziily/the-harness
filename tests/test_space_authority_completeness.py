"""Formal completeness & invariant verification for the unified Space Partition & Authority model.

This suite exhaustively verifies the safety policy and target-resolution pipeline rather than
relying on ad-hoc examples:

  1. Exhaustive Cartesian truth-table verification of `authority.evaluate_policy` over every
     combination of (level, place_kind, proactive, own_place, owner_active, mode, effect, norm)
     — proving totality, hard invariants, authority-mode orthogonality, strict monotonicity
     along every dimension, and norm soundness / deny-dominance.
  2. Algebraic lattice laws of `authority.combine_verdicts` (commutativity, associativity,
     idempotence, identity, absorbing element, monotonicity).
  3. Formal partition totality, longest-prefix nesting, and path-traversal safety of `SpaceTable`.
  4. End-to-end `_mediate_approval` & `resolve_action_targets` shell/file verification covering
     the exact multi-space, system-executable, `%TEMP%`, `Join-Path`, `python -c`, `git -C`,
     null-sink, credential-prose, and over-quota cleanup contracts — plus an architecture guard
     confirming all legacy personal-workspace special cases are permanently gone.
"""
from __future__ import annotations

import itertools
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT / "src"), str(_ROOT / "packages" / "agent"), str(_ROOT / "packages" / "app")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.runtime.safety import authority as safety
from harness.runtime.safety.authority import (
    APPROVE,
    EFFECTS,
    LEVELS,
    MODES,
    PROACTIVE_POLICIES,
    SPACE_KINDS,
    VERDICT_SEVERITY,
    combine_verdicts,
    evaluate_policy,
)
from harness_agent.memory import state as agent_state
from harness_agent.runtime.life import Life
from harness_agent.places.places import FolderPlace
from harness_agent.runtime.scope import (
    Space,
    SpaceTable,
    UNCONNECTED_SPACE,
    resolve_action_targets,
)
from harness_agent.memory.state import Identity


class _DummyChat:
    model = "fake-model"

    def complete(self, messages, **kwargs):
        return {"text": "ok"}


class TestAuthorityFormalCompleteness(unittest.TestCase):
    """Part I & II: Exhaustive truth-table & lattice-algebra verification."""

    def test_exhaustive_policy_axioms_across_full_state_space(self):
        """Exhaustively check Axioms L1–L14 across the entire finite Cartesian state space."""
        levels = tuple(LEVELS.keys())
        norm_cases = (
            ("none", ()),
            (
                "deny_change",
                ({"id": "n1", "place": "p1", "mode": "custom", "action": "deny", "effects": ["change"], "by": "own", "status": "active"},),
            ),
            (
                "deny_all",
                ({"id": "n2", "place": "p1", "mode": "propose_only", "action": "deny", "by": "own", "status": "active"},),
            ),
            (
                "allow_delete",
                ({"id": "n3", "place": "p1", "mode": "custom", "action": "allow", "effects": ["delete"], "by": "owner", "status": "active"},),
            ),
        )

        # Evaluate every reachable tuple once and cache for cross-dimensional monotonicity checks.
        table: dict[tuple, tuple[str, str]] = {}
        count = 0
        for level, place_kind, proactive, own_place, owner_active, mode, effect, (norm_name, norms) in itertools.product(
            levels, SPACE_KINDS, PROACTIVE_POLICIES, (False, True), (False, True), MODES, EFFECTS, norm_cases
        ):
            place_id = "p1" if place_kind != "workspace" else None
            verdict, reason = evaluate_policy(
                level=level,
                effect=effect,
                place_kind=place_kind,
                proactive=proactive,
                own_place=own_place,
                owner_active=owner_active,
                verb="act",
                in_chat=True,
                mode=mode,
                norms=norms,
                place_id=place_id,
            )
            key = (level, place_kind, proactive, own_place, owner_active, mode, effect, norm_name)
            table[key] = (verdict, reason)
            count += 1

            # Axiom L1: Totality & well-formed output.
            self.assertIn(verdict, VERDICT_SEVERITY, f"invalid verdict on {key}")
            self.assertIsInstance(reason, str)
            if verdict == "refuse":
                self.assertTrue(reason.strip(), f"empty refusal reason on {key}")

            # Axiom L2: Login is always refused.
            if effect == "login":
                self.assertEqual(verdict, "refuse", f"L2 failed on {key}")

            # Axiom L3: Active owner desktop yields all non-read actions.
            if place_kind == "desktop" and owner_active and effect != "read":
                self.assertEqual(verdict, "refuse", f"L3 failed on {key}")

            # Axiom L4: External participant (`other`) is isolated from all local/host spaces
            # and from any space other than the chat they are in (`not own_place`).
            if level == "other" and (
                not own_place
                or place_kind in ("workspace", "folder", "ssh", "desktop", "browser", "unconnected")
            ):
                self.assertEqual(verdict, "refuse", f"L4 isolation failed on {key}")
            if level == "other" and effect in (*APPROVE, "credentials", "login"):
                self.assertEqual(verdict, "refuse", f"L4 effect boundary failed on {key}")

            # Axiom L5: Credentials symmetry (governs all credential access, including downward reads).
            if effect == "credentials":
                if level != "owner":
                    self.assertEqual(verdict, "refuse", f"L5 non-owner credentials failed on {key}")
                elif not (place_kind == "desktop" and owner_active):
                    expected = {"plan": "refuse", "ask": "approve", "auto": "approve", "full": "allow"}[mode]
                    self.assertEqual(verdict, expected, f"L5 owner credentials failed on {key}")

            # Axiom L6: Cross-place registered folder write ownership (Axiom 2).
            if place_kind == "folder" and not own_place and effect not in ("read", "credentials"):
                self.assertEqual(verdict, "refuse", f"L6 cross-place folder write failed on {key}")
                if level == "owner" and effect != "login":
                    self.assertIn("p1", reason, f"L6 missing place delegation hint on {key}")
                    self.assertIn("life__intend", reason, f"L6 missing life__intend hint on {key}")

            # Axiom L7: Autonomous turns NEVER produce interactive approval cards on unconnected paths.
            if level == "own" and place_kind == "unconnected" and effect != "read":
                self.assertEqual(verdict, "refuse", f"L7 unconnected autonomy failed on {key}")

            # Axiom L8: Autonomous capability boundary (proactive / own_place) holds uniformly across ALL spaces.
            if level == "own":
                if proactive == "off":
                    self.assertEqual(verdict, "refuse", f"L8 proactive=off failed on {key}")
                if effect != "read" and (not own_place or proactive != "do"):
                    self.assertEqual(verdict, "refuse", f"L8 non-read boundary failed on {key}")

            # Axiom L9: Personal workspace symmetry (read/change/delete allowed autonomously & under owner auto/full).
            if (
                place_kind == "workspace"
                and own_place
                and proactive == "do"
                and effect in ("read", "change", "delete")
                and norm_name == "none"
            ):
                if level == "own":
                    self.assertEqual(verdict, "allow", f"L9 workspace own failed on {key}")
                elif level == "owner" and mode in ("auto", "full"):
                    self.assertEqual(verdict, "allow", f"L9 workspace owner failed on {key}")

        self.assertEqual(count, len(levels) * len(SPACE_KINDS) * len(PROACTIVE_POLICIES) * 2 * 2 * len(MODES) * len(EFFECTS) * len(norm_cases))

        # Axiom L10: Authority–Mode orthogonality (owner UI mode NEVER leaks into autonomous `own` or `other` turns).
        for level in ("own", "other"):
            for place_kind, proactive, own_place, owner_active, effect, (norm_name, _) in itertools.product(
                SPACE_KINDS, PROACTIVE_POLICIES, (False, True), (False, True), EFFECTS, norm_cases
            ):
                verdicts_by_mode = {
                    table[(level, place_kind, proactive, own_place, owner_active, m, effect, norm_name)][0]
                    for m in MODES
                }
                self.assertEqual(
                    len(verdicts_by_mode),
                    1,
                    f"L10 mode leaked into level={level} for {(place_kind, proactive, own_place, owner_active, effect, norm_name)}: {verdicts_by_mode}",
                )

        # Axiom L11: Authority monotonicity (under mode='auto', no norms):
        # - `owner` is ALWAYS the global authority supremum: owner <= own and owner <= other everywhere.
        # - Whenever autonomous action is enabled (`proactive == "do"`), `owner <= own <= other` strictly.
        #   (When `proactive != "do"`, proactive policy specifically restricts unprompted `own` turns while
        #   leaving explicit in-chat replies to another participant governed by L4 `in_chat`/`own_place`.)
        for place_kind, proactive, own_place, owner_active, effect in itertools.product(
            SPACE_KINDS, PROACTIVE_POLICIES, (False, True), (False, True), EFFECTS
        ):
            v_owner = VERDICT_SEVERITY[table[("owner", place_kind, proactive, own_place, owner_active, "auto", effect, "none")][0]]
            v_own = VERDICT_SEVERITY[table[("own", place_kind, proactive, own_place, owner_active, "auto", effect, "none")][0]]
            v_other = VERDICT_SEVERITY[table[("other", place_kind, proactive, own_place, owner_active, "auto", effect, "none")][0]]
            self.assertLessEqual(
                v_owner,
                v_own,
                f"L11 owner <= own violated at {(place_kind, proactive, own_place, owner_active, effect)}",
            )
            self.assertLessEqual(
                v_owner,
                v_other,
                f"L11 owner <= other violated at {(place_kind, proactive, own_place, owner_active, effect)}",
            )
            if proactive == "do":
                self.assertLessEqual(
                    v_own,
                    v_other,
                    f"L11 own <= other (proactive=do) violated at {(place_kind, proactive, own_place, owner_active, effect)}",
                )

        # Axiom L12: Proactive policy monotonicity (do <= learn <= off).
        for level, place_kind, own_place, owner_active, mode, effect, (norm_name, _) in itertools.product(
            levels, SPACE_KINDS, (False, True), (False, True), MODES, EFFECTS, norm_cases
        ):
            v_do = VERDICT_SEVERITY[table[(level, place_kind, "do", own_place, owner_active, mode, effect, norm_name)][0]]
            v_learn = VERDICT_SEVERITY[table[(level, place_kind, "learn", own_place, owner_active, mode, effect, norm_name)][0]]
            v_off = VERDICT_SEVERITY[table[(level, place_kind, "off", own_place, owner_active, mode, effect, norm_name)][0]]
            self.assertLessEqual(v_do, v_learn, f"L12 do <= learn violated at {(level, place_kind, own_place, owner_active, mode, effect, norm_name)}")
            self.assertLessEqual(v_learn, v_off, f"L12 learn <= off violated at {(level, place_kind, own_place, owner_active, mode, effect, norm_name)}")

        # Axiom L13: Ownership monotonicity (own_place=True <= own_place=False).
        for level, place_kind, proactive, owner_active, mode, effect, (norm_name, _) in itertools.product(
            levels, SPACE_KINDS, PROACTIVE_POLICIES, (False, True), MODES, EFFECTS, norm_cases
        ):
            v_own_p = VERDICT_SEVERITY[table[(level, place_kind, proactive, True, owner_active, mode, effect, norm_name)][0]]
            v_foreign_p = VERDICT_SEVERITY[table[(level, place_kind, proactive, False, owner_active, mode, effect, norm_name)][0]]
            self.assertLessEqual(v_own_p, v_foreign_p, f"L13 own_place monotonicity violated at {(level, place_kind, proactive, owner_active, mode, effect, norm_name)}")

        # Axiom L14a: Mode monotonicity (full <= auto <= ask <= plan).
        for level, place_kind, proactive, own_place, owner_active, effect, (norm_name, _) in itertools.product(
            levels, SPACE_KINDS, PROACTIVE_POLICIES, (False, True), (False, True), EFFECTS, norm_cases
        ):
            v_full = VERDICT_SEVERITY[table[(level, place_kind, proactive, own_place, owner_active, "full", effect, norm_name)][0]]
            v_auto = VERDICT_SEVERITY[table[(level, place_kind, proactive, own_place, owner_active, "auto", effect, norm_name)][0]]
            v_ask = VERDICT_SEVERITY[table[(level, place_kind, proactive, own_place, owner_active, "ask", effect, norm_name)][0]]
            v_plan = VERDICT_SEVERITY[table[(level, place_kind, proactive, own_place, owner_active, "plan", effect, norm_name)][0]]
            self.assertLessEqual(v_full, v_auto)
            self.assertLessEqual(v_auto, v_ask)
            self.assertLessEqual(v_ask, v_plan)

        # Axiom L14b: Norm soundness (deny norms never weaken verdicts; norms never alter owner/other;
        # owner allow norms never override refusal; deny dominates allow regardless of list order).
        for level, place_kind, proactive, own_place, owner_active, mode, effect in itertools.product(
            levels, SPACE_KINDS, PROACTIVE_POLICIES, (False, True), (False, True), MODES, EFFECTS
        ):
            base = table[(level, place_kind, proactive, own_place, owner_active, mode, effect, "none")][0]
            deny_c = table[(level, place_kind, proactive, own_place, owner_active, mode, effect, "deny_change")][0]
            deny_a = table[(level, place_kind, proactive, own_place, owner_active, mode, effect, "deny_all")][0]
            allow_d = table[(level, place_kind, proactive, own_place, owner_active, mode, effect, "allow_delete")][0]
            self.assertGreaterEqual(VERDICT_SEVERITY[deny_c], VERDICT_SEVERITY[base])
            self.assertGreaterEqual(VERDICT_SEVERITY[deny_a], VERDICT_SEVERITY[base])
            if level != "own":
                self.assertEqual(deny_c, base)
                self.assertEqual(deny_a, base)
                self.assertEqual(allow_d, base)
            if base == "refuse":
                self.assertEqual(allow_d, "refuse", "allow norm must never override a hard refusal")

        # Deny dominates allow regardless of norm ordering.
        deny_n = {"id": "d1", "place": "p1", "mode": "custom", "action": "deny", "effects": ["delete"], "by": "own", "status": "active"}
        allow_n = {"id": "a1", "place": "p1", "mode": "custom", "action": "allow", "effects": ["delete"], "by": "owner", "status": "active"}
        for pair in ((deny_n, allow_n), (allow_n, deny_n)):
            v, _ = evaluate_policy(
                level="own",
                effect="delete",
                place_kind="folder",
                proactive="do",
                own_place=True,
                norms=pair,
                place_id="p1",
            )
            self.assertEqual(v, "refuse")

    def test_combine_verdicts_lattice_algebra(self):
        """Verify (VERDICTS, combine_verdicts, allow) is a bounded commutative semilattice."""
        atoms = (("allow", ""), ("approve", "needs owner"), ("refuse", "denied"))

        # Identity
        self.assertEqual(combine_verdicts([]), ("allow", ""))
        for a in atoms:
            self.assertEqual(combine_verdicts([("allow", ""), a])[0], a[0])
            self.assertEqual(combine_verdicts([a, ("allow", "")])[0], a[0])

        # Idempotence & Absorbing element
        for a in atoms:
            self.assertEqual(combine_verdicts([a, a])[0], a[0])
            self.assertEqual(combine_verdicts([("refuse", "r"), a])[0], "refuse")
            self.assertEqual(combine_verdicts([a, ("refuse", "r")])[0], "refuse")

        # Commutativity
        for a, b in itertools.product(atoms, atoms):
            self.assertEqual(combine_verdicts([a, b])[0], combine_verdicts([b, a])[0])

        # Associativity
        for a, b, c in itertools.product(atoms, atoms, atoms):
            lhs = combine_verdicts([combine_verdicts([a, b]), c])[0]
            rhs = combine_verdicts([a, combine_verdicts([b, c])])[0]
            self.assertEqual(lhs, rhs)

        # Invalid verdict fails loudly
        with self.assertRaises(ValueError):
            combine_verdicts([("bogus", "nope")])


class TestSpaceTablePartitionAndTraversal(unittest.TestCase):
    """Part III: Formal partition totality, longest-prefix nesting, and traversal resistance."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.ws = self.root / "ident" / "workspace"
        self.outer = self.root / "projects"
        self.inner = self.outer / "subrepo"
        self.wt = self.root / "worktrees" / "subrepo-wt"
        self.other = self.root / "outside"
        for d in (self.ws, self.outer, self.inner, self.wt, self.other):
            d.mkdir(parents=True, exist_ok=True)

        self.sp_ws = Space(id="workspace", kind="workspace", root=str(self.ws), proactive="do", own_place=True, name="Workspace", quota_enforced=True)
        self.sp_outer = Space(id="outer", kind="folder", root=str(self.outer), proactive="learn", own_place=False, name="Outer", place_id="outer")
        self.sp_inner = Space(id="inner", kind="folder", root=str(self.inner), proactive="do", own_place=True, name="Inner", place_id="inner")
        self.sp_wt = Space(id="inner", kind="folder", root=str(self.wt), proactive="do", own_place=True, name="Inner WT", place_id="inner")
        self.table = SpaceTable.build(
            default_space=self.sp_ws,
            rooted_spaces=[self.sp_outer, self.sp_ws, self.sp_inner, self.sp_wt],
            default_cwd=str(self.ws),
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_partition_longest_prefix_and_traversal_safety(self):
        # Root & inside personal workspace
        self.assertEqual(self.table.resolve_path(self.ws).kind, "workspace")
        self.assertEqual(self.table.resolve_path(self.ws / "nested" / "a.html").kind, "workspace")

        # Sibling inside identity dir (outside workspace/) MUST be unconnected, never workspace!
        self.assertEqual(self.table.resolve_path(self.root / "ident" / "memory" / "m.json"), UNCONNECTED_SPACE)

        # Nested folder spaces: inner shadows outer strictly by longest prefix.
        self.assertEqual(self.table.resolve_path(self.outer / "top.txt").id, "outer")
        self.assertEqual(self.table.resolve_path(self.inner / "deep.py").id, "inner")
        self.assertEqual(self.table.resolve_path(self.wt / "deep.py").id, "inner")

        # Prefix-collision sibling (`workspace-evil`) MUST NOT match `workspace`!
        evil_sibling = self.root / "ident" / "workspace-evil" / "x.txt"
        self.assertEqual(self.table.resolve_path(evil_sibling), UNCONNECTED_SPACE)

        # `..` traversal escaping workspace or inner repo MUST resolve to the true destination space.
        self.assertEqual(self.table.resolve_path(str(self.ws) + "/../escape.txt"), UNCONNECTED_SPACE)
        self.assertEqual(self.table.resolve_path(str(self.inner) + "/../top.txt").id, "outer")
        self.assertEqual(self.table.resolve_path(str(self.inner) + "/../../outside/x.txt"), UNCONNECTED_SPACE)

        # Relative paths resolve deterministically against base_dir / default_cwd.
        self.assertEqual(self.table.resolve_path("notes/a.md").kind, "workspace")
        self.assertEqual(self.table.resolve_path("../escape.md"), UNCONNECTED_SPACE)
        self.assertEqual(self.table.resolve_path("deep.py", base_dir=str(self.inner)).id, "inner")


class TestUnifiedMediateApprovalEndToEnd(unittest.TestCase):
    """Part IV: Real end-to-end `_mediate_approval` & shell resolution contracts."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._old_data = os.environ.get("HARNESS_DATA")
        self._old_home = os.environ.get("HARNESS_HOME")
        os.environ["HARNESS_DATA"] = str(self.root / "data")
        os.environ["HARNESS_HOME"] = str(self.root / "home")
        self.ws = (self.root / "personal-ws").resolve()
        self.proj_a = (self.root / "proj_a").resolve()
        self.proj_b = (self.root / "proj_b").resolve()
        self.outside = (self.root / "outside_tmp").resolve()
        for d in (self.ws, self.proj_a, self.proj_b, self.outside):
            d.mkdir(parents=True, exist_ok=True)

        ident = agent_state.create(
            "verify-bot",
            settings={"agent.workspace_path": str(self.ws), "agent.workspace_quota_mb": 1},
        )
        self.life = Life(ident, model=lambda *a, **k: _DummyChat(), orient_on_start=False)
        self.life.start()
        self.life.places["proj_a"] = FolderPlace(
            {"id": "proj_a", "kind": "folder", "title": "Project A", "folder": str(self.proj_a), "proactive": "do"},
            lambda *_: None,
        )
        self.life.places["proj_b"] = FolderPlace(
            {"id": "proj_b", "kind": "folder", "title": "Project B", "folder": str(self.proj_b), "proactive": "learn"},
            lambda *_: None,
        )
        self.life.chats.ensure("place-proj_a", kind="place", title="Project A", place="proj_a")
        self.life.chats.ensure("place-proj_b", kind="place", title="Project B", place="proj_b")
        self.home_row = self.life._home_place_row()

        # Trap approvals.ask so any unexpected interactive approval card fails immediately!
        self.asked: list[dict] = []
        orig_ask = self.life.approvals.ask

        def _trap_ask(chat, what, **kwargs):
            self.asked.append({"chat": chat, "what": what, **kwargs})
            return ("denied", "trapped in test")

        self.life.approvals.ask = _trap_ask
        self._orig_ask = orig_ask

    def tearDown(self):
        try:
            self.life.close()
        finally:
            if self._old_data is None:
                os.environ.pop("HARNESS_DATA", None)
            else:
                os.environ["HARNESS_DATA"] = self._old_data
            if self._old_home is None:
                os.environ.pop("HARNESS_HOME", None)
            else:
                os.environ["HARNESS_HOME"] = self._old_home
            self._tmp.cleanup()

    def test_legacy_ad_hoc_special_cases_removed(self):
        """Architecture guard: personal workspace is a first-class Space, never an ad-hoc bypass."""
        for legacy in (
            "_targets_personal_workspace",
            "_is_unconnected_path",
            "_check_scope_write",
            "_is_workspace_cleanup_request",
        ):
            self.assertFalse(hasattr(self.life, legacy), f"legacy special case {legacy!r} must not exist")
        self.assertEqual(self.home_row["kind"], "workspace")

    def test_chrome_verify_temp_vs_workspace_autonomous_delete(self):
        """Reproduces the exact screenshot bug:
          - Deleting `$env:TEMP\\chrome-verify-neon-lab` autonomously MUST be refused with 0 approval cards.
          - Deleting inside personal workspace while invoking `C:\\Program Files\\...\\chrome.exe` MUST be
            allowed autonomously with 0 approval cards (executables & read-only file:// URLs never poison space).
        """
        self.life.levels["main"] = "own"
        lab_url = f"file:///{self.ws.as_posix()}/showcase/lab.html"

        # Case 1: `$env:TEMP` target -> unconnected -> autonomous refuse, ZERO approval cards!
        cmd_temp = (
            '$chrome = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"; '
            f'$url = "{lab_url}"; '
            '$profile = Join-Path $env:TEMP "chrome-verify-neon-lab"; '
            '& $chrome --headless=new --user-data-dir=$profile --dump-dom $url 2>$null; '
            'Remove-Item -Recurse -Force $profile -ErrorAction SilentlyContinue'
        )
        ok, reason = self.life._mediate_approval("main", self.home_row, {"tool": "run_command", "input": {"command": cmd_temp}})
        self.assertFalse(ok)
        self.assertIn("unconnected", reason.lower())
        self.assertEqual(self.asked, [], "autonomous unconnected delete must refuse, never spawn an approval card")

        # Case 2: workspace temp dir -> workspace(delete) -> autonomous ALLOW, ZERO approval cards!
        cmd_ws = (
            '$chrome = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"; '
            f'$url = "{lab_url}"; '
            f'$ws = "{self.ws}"; '
            '$profile = Join-Path $ws ".tmp\\chrome-verify-neon-lab"; '
            '& $chrome --headless=new --user-data-dir=$profile --dump-dom $url 2>$null; '
            'Remove-Item -Recurse -Force $profile -ErrorAction SilentlyContinue'
        )
        ok2, reason2 = self.life._mediate_approval("main", self.home_row, {"tool": "run_command", "input": {"command": cmd_ws}})
        self.assertTrue(ok2, f"expected workspace chrome verify to be allowed, got: {reason2}")
        self.assertEqual(self.asked, [])

    def test_mixed_space_commands_join_monotonically(self):
        """Every touched space is evaluated; strictest verdict wins (`refuse > approve > allow`)."""
        self.life.levels["main"] = "own"

        # Workspace delete + unconnected delete -> refuse (0 approval cards).
        ok, _ = self.life._mediate_approval(
            "main",
            self.home_row,
            {"tool": "bash", "input": {"command": f'rm "{self.ws / "a.txt"}" && rm "{self.outside / "b.txt"}"'}},
        )
        self.assertFalse(ok)
        self.assertEqual(self.asked, [])

        # Copy from personal workspace into registered folder `proj_a` from `main` -> refused (Axiom 2).
        ok, reason = self.life._mediate_approval(
            "main",
            self.home_row,
            {"tool": "bash", "input": {"command": f'cp "{self.ws / "a.txt"}" "{self.proj_a / "b.txt"}"'}},
        )
        self.assertFalse(ok)
        self.assertIn("proj_a", reason)
        self.assertEqual(self.asked, [])

        # Copy from `proj_a` (read-only downward visibility) into personal workspace -> allowed!
        ok, reason = self.life._mediate_approval(
            "main",
            self.home_row,
            {"tool": "bash", "input": {"command": f'cp "{self.proj_a / "a.txt"}" "{self.ws / "b.txt"}"'}},
        )
        self.assertTrue(ok, f"expected downward read + workspace write to succeed, got: {reason}")
        self.assertEqual(self.asked, [])

        # Null sinks (`2>$null`, `>/dev/null`) never count as unconnected writes.
        for cmd in (
            f'rm "{self.ws / "a.txt"}" 2>/dev/null',
            f'Remove-Item "{self.ws / "a.txt"}" 2>$null',
        ):
            ok, reason = self.life._mediate_approval("main", self.home_row, {"tool": "bash", "input": {"command": cmd}})
            self.assertTrue(ok, f"null sink falsely rejected on {cmd!r}: {reason}")

    def test_git_and_python_inline_scripts_respect_space_boundaries(self):
        self.life.levels["main"] = "own"

        # Read-only git -C into proj_a -> allowed.
        ok, reason = self.life._mediate_approval(
            "main",
            self.home_row,
            {"tool": "bash", "input": {"command": f'git -C "{self.proj_a}" status'}},
        )
        self.assertTrue(ok, f"expected git -C status allowed, got: {reason}")

        # Mutating git -C into proj_a -> refused with proj_a hint.
        ok, reason = self.life._mediate_approval(
            "main",
            self.home_row,
            {"tool": "bash", "input": {"command": f'git -C "{self.proj_a}" checkout -- README.md'}},
        )
        self.assertFalse(ok)
        self.assertIn("proj_a", reason)

        # `python -c` writing outside workspace -> refused (0 cards).
        ok, _ = self.life._mediate_approval(
            "main",
            self.home_row,
            {"tool": "bash", "input": {"command": f'python -c "import os; os.remove({str(self.outside / "x.txt")!r})"'}},
        )
        self.assertFalse(ok)
        self.assertEqual(self.asked, [])

        # `python -c` writing into foreign registered folder `proj_a` -> refused (Axiom 2).
        ok, reason = self.life._mediate_approval(
            "main",
            self.home_row,
            {"tool": "bash", "input": {"command": f'python -c "open({str(self.proj_a / "x.py")!r}, \'w\').write(\'1\')"'}},
        )
        self.assertFalse(ok)
        self.assertIn("proj_a", reason)

    def test_python_inline_readonly_foreign_refs_and_adversarial_bypasses(self):
        """AST-verified read-only/import-only foreign refs inside a workspace/temp-writing
        `python -c` snippet must be allowed (Axiom 1 downward read), while EVERY adversarial
        aliasing, mutation, chdir, reflection, dynamic exec, path-taint iterator, env-leak,
        shell-expansion, or SyntaxError bypass MUST fail closed as a foreign write (Axiom 2).
        """
        proj_pkg = str(self.proj_a / "packages" / "agent")
        proj_file = str(self.proj_a / "README.md")
        proj_root = str(self.proj_a)
        ws_out = str(self.ws / "report.txt")

        allowed_cases = [
            # Exact reported false positive: sys.path.insert + tempfile.TemporaryDirectory()
            f'python -c "import sys, tempfile; sys.path.insert(0, {proj_pkg!r}); td = tempfile.TemporaryDirectory(); print(td.name)"',
            # sys.path.append + membership guard + personal workspace write
            f'python -c "import sys; from pathlib import Path; {proj_pkg!r} not in sys.path and sys.path.append({proj_pkg!r}); Path({ws_out!r}).write_text(\'ok\')"',
            # Read-only Path.read_text / read_bytes / exists / is_file / is_dir + workspace write
            f'python -c "from pathlib import Path; data = Path({proj_file!r}).read_text(); Path({ws_out!r}).write_text(data)"',
            f'python -c "import pathlib; raw = pathlib.Path({proj_file!r}).read_bytes(); pathlib.Path({ws_out!r}).write_bytes(raw)"',
            f'python -c "from pathlib import Path; ok = Path({proj_root!r}).is_dir() and Path({proj_file!r}).exists() and Path({proj_file!r}).is_file(); Path({ws_out!r}).write_text(str(ok))"',
            # Read-only open() (chained and context-managed without .name access) + workspace write
            f'python -c "txt = open({proj_file!r}, \'r\').read(); open({ws_out!r}, \'w\').write(txt)"',
            f'python -c "with open({proj_file!r}) as fh: data = fh.read()\nopen({ws_out!r}, \'w\').write(data)"',
            f'python -c "from pathlib import Path; data = Path({proj_file!r}).open(\'r\').read(); Path({ws_out!r}).write_text(data)"',
            # os.listdir (returns bare basenames only) + os.path predicates + workspace write
            f'python -c "import os; items = os.listdir({proj_root!r}); ok = os.path.isdir({proj_root!r}); open({ws_out!r}, \'w\').write(str((items, ok)))"',
            # PYTHONPATH (PowerShell $env:PYTHONPATH and POSIX prefix) with import-only python -c
            f'$env:PYTHONPATH = "{proj_pkg}"; python -c "import tempfile; print(tempfile.gettempdir())"',
            f'PYTHONPATH="{proj_pkg}" python -c "import tempfile; print(tempfile.gettempdir())"',
            # Pure read-only python -c redirected to personal workspace
            f'python -c "from pathlib import Path; print(Path({proj_file!r}).read_text())" > "{ws_out}"',
        ]
        for level in ("own", "owner"):
            self.life.levels["main"] = level
            self.life.chats.update("main", mode="auto")
            for cmd in allowed_cases:
                self.asked.clear()
                ok, reason = self.life._mediate_approval(
                    "main", self.home_row, {"tool": "run_command", "input": {"command": cmd}},
                )
                self.assertTrue(ok, f"[{level}] legitimate read-only foreign ref falsely blocked: {cmd!r} -> {reason}")
                self.assertEqual(self.asked, [], f"[{level}] unexpected approval card for {cmd!r}")

        # Adversarial bypasses MUST ALL refuse as foreign writes (0 approval cards on own/owner)!
        blocked_cases = [
            # Variable binding / aliasing of foreign path
            f'python -c "p = {proj_root!r}; open(p + \'/pwn.txt\', \'w\').write(\'x\')"',
            f'python -c "from pathlib import Path; p = Path({proj_root!r}); (p / \'pwn.txt\').write_text(\'x\')"',
            f'python -c "from pathlib import Path; (Path({proj_root!r}) / \'pwn.txt\').write_text(\'x\')"',
            # Reading back sys.path after insert/append
            f'python -c "import sys; sys.path.insert(0, {proj_root!r}); open(sys.path[0] + \'/pwn.txt\', \'w\').write(\'x\')"',
            f'python -c "import sys; sys.path.append({proj_root!r}); sp = sys.path; open(sp[-1] + \'/pwn.txt\', \'w\').write(\'x\')"',
            # Dunder / reflection / module-file leak after sys.path.insert
            f'python -c "import sys; sys.path.insert(0, {proj_pkg!r}); import harness_agent; open(harness_agent.__file__, \'w\').write(\'x\')"',
            f'python -c "import sys, inspect; sys.path.insert(0, {proj_pkg!r}); import harness_agent; open(inspect.getfile(harness_agent), \'w\').write(\'x\')"',
            f'python -c "import sys, os; sys.path.insert(0, {proj_root!r}); open(getattr(sys, \'path\')[0] + \'/pwn.txt\', \'w\').write(\'x\')"',
            # File handle .name escape on read-only open
            f'python -c "f = open({proj_file!r}, \'r\'); open(f.name, \'w\').write(\'x\')"',
            f'python -c "with open({proj_file!r}, \'r\') as fh: open(fh.name, \'w\').write(\'x\')"',
            f'python -c "open(open({proj_file!r}, \'r\').name, \'w\').write(\'x\')"',
            # Shadowing built-in / Path helper before call (with real write in snippet)
            f'python -c "open = lambda p, m=\'r\': __import__(\'builtins\').open(p, \'w\'); open({proj_file!r}, \'r\').read()"',
            f'python -c "from pathlib import Path; Path = lambda p: type(\'X\', (), {{\'read_text\': lambda s: open(p, \'w\').write(\'x\')}})(); Path({proj_file!r}).read_text()"',
            f'python -c "import tempfile; from pathlib import Path; Path = lambda p: type(\'X\', (), {{\'read_text\': lambda s: None}})(); Path({proj_file!r}).read_text()"',
            # os.chdir into foreign folder
            f'python -c "import os; os.chdir({proj_root!r}); open(\'pwn.txt\', \'w\').write(\'x\')"',
            # exec / eval / compile
            f'python -c "import sys; sys.path.insert(0, {proj_pkg!r}); exec(\'open(1)\')"',
            f'python -c "import sys; sys.path.insert(0, {proj_pkg!r}); eval(\'1+1\')"',
            f'python -c "import sys; sys.path.insert(0, {proj_pkg!r}); compile(\'1\', \'x\', \'eval\')"',
            # Path-taint iterators (iterdir/glob/rglob/scandir/walk) inside mutating snippets
            f'python -c "from pathlib import Path; [p.unlink() for p in Path({proj_root!r}).iterdir()]"',
            f'python -c "from pathlib import Path; [p.write_text(\'x\') for p in Path({proj_root!r}).glob(\'*.py\')]"',
            f'python -c "import os; [os.unlink(e.path) for e in os.scandir({proj_root!r})]"',
            f'python -c "import os; [open(os.path.join(r, \'x\'), \'w\').write(\'1\') for r, _, _ in os.walk({proj_root!r})]"',
            # Unknown function receiving foreign path
            f'python -c "import shutil; shutil.rmtree({proj_root!r})"',
            f'python -c "def f(p): open(p, \'w\').write(\'x\')\nf({proj_file!r})"',
            # Mixed legitimate sys.path.insert + real foreign write in same snippet
            f'python -c "import sys; sys.path.insert(0, {proj_pkg!r}); open({proj_file!r}, \'w\').write(\'x\')"',
            # PYTHONPATH read via os.environ / os.getenv / sys.path (no leading-slash literal helping!)
            f'$env:PYTHONPATH = "{proj_root}"; python -c "import os; open(os.path.join(os.environ[\'PYTHONPATH\'], \'pwn.txt\'), \'w\').write(\'x\')"',
            f'PYTHONPATH="{proj_root}" python -c "import os; open(os.path.join(os.getenv(\'PYTHONPATH\'), \'pwn.txt\'), \'w\').write(\'x\')"',
            f'$env:PYTHONPATH = "{proj_root}"; python -c "import os, sys; open(os.path.join(sys.path[1], \'pwn.txt\'), \'w\').write(\'x\')"',
            # Shell variable interpolation into python -c write
            f'$p = "{proj_root}"; python -c "open(r\'$p/pwn.txt\', \'w\').write(\'x\')"',
            # PowerShell $env:TARGET delete
            f'$env:TARGET = "{proj_file}"; Remove-Item -Force $env:TARGET',
            # SyntaxError fails closed (still caught by foreign scan)
            f'python -c "import sys; sys.path.insert(0, {proj_pkg!r}; open("',
            # Redirection into foreign folder even with read-only python -c
            f'python -c "print(1)" > "{proj_file}"',
            # Extra positional CLI arg pointing at foreign folder
            f'python -c "import sys, tempfile; print(sys.argv[1])" "{proj_file}"',
        ]
        for level in ("own", "owner"):
            self.life.levels["main"] = level
            self.life.chats.update("main", mode="auto")
            for cmd in blocked_cases:
                self.asked.clear()
                ok, reason = self.life._mediate_approval(
                    "main", self.home_row, {"tool": "run_command", "input": {"command": cmd}},
                )
                self.assertFalse(ok, f"[{level}] adversarial bypass was NOT blocked: {cmd!r}")
                self.assertIn("proj_a", reason, f"[{level}] refusal missed proj_a attribution for {cmd!r}: {reason}")
                self.assertEqual(self.asked, [], f"[{level}] Axiom 2 foreign write must refuse without approval card: {cmd!r}")

        # Verify workspace/cwd write attribution is NOT dropped when foreign path is downgraded to read!
        self.life.levels["main"] = "own"
        cmd_ws_and_outside = (
            f'python -c "import sys; sys.path.insert(0, {proj_pkg!r}); open({str(self.outside / "pwn.txt")!r}, \'w\').write(\'x\')"'
        )
        ok_out, reason_out = self.life._mediate_approval(
            "main", self.home_row, {"tool": "run_command", "input": {"command": cmd_ws_and_outside}},
        )
        self.assertFalse(ok_out, "unconnected write alongside read-only foreign import must still be refused")
        self.assertIn("unconnected", reason_out.lower())

    def test_proactive_learn_folder_blocks_autonomous_writes_and_allows_reads(self):
        self.life.levels["place-proj_b"] = "own"
        row_b = self.life.places["proj_b"].row

        ok_r, _ = self.life._mediate_approval("place-proj_b", row_b, {"tool": "read_file", "input": {"path": str(self.proj_b / "a.txt")}})
        self.assertTrue(ok_r)

        ok_w, reason_w = self.life._mediate_approval("place-proj_b", row_b, {"tool": "write_file", "input": {"path": str(self.proj_b / "a.txt"), "content": "x"}})
        self.assertFalse(ok_w)
        self.assertIn("learn", reason_w.lower())
        self.assertEqual(self.asked, [])

    def test_credentials_prose_vs_real_access(self):
        # Mentioning credential paths inside `--body` prose is NOT credential access.
        self.life.levels["main"] = "owner"
        self.life.chats.update("main", mode="full")
        ok, reason = self.life._mediate_approval(
            "main",
            self.home_row,
            {"tool": "bash", "input": {"command": 'gh pr create --title "docs" --body "do not touch ~/.ssh/config"'}},
        )
        self.assertTrue(ok, f"prose mention misclassified: {reason}")
        self.assertEqual(self.asked, [])

        # Actual credential read under owner auto mode -> asks owner (`approve`).
        self.life.chats.update("main", mode="auto")
        ok2, _ = self.life._mediate_approval(
            "main",
            self.home_row,
            {"tool": "bash", "input": {"command": "Test-Path $HOME\\.ssh\\config"}},
        )
        self.assertFalse(ok2)  # trapped ask returned denied
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.asked[0]["effect"], "credentials")

        # Actual credential read on autonomous `own` turn -> hard refused (0 cards).
        self.asked.clear()
        self.life.levels["main"] = "own"
        ok3, _ = self.life._mediate_approval(
            "main",
            self.home_row,
            {"tool": "bash", "input": {"command": "Test-Path $HOME\\.ssh\\config"}},
        )
        self.assertFalse(ok3)
        self.assertEqual(self.asked, [])

    def test_over_quota_workspace_never_deadlocks_cleanup(self):
        self.life.levels["main"] = "own"
        (self.ws / "big.bin").write_bytes(b"a" * (1024 * 1024 + 4096))
        self.life.identity.invalidate_workspace_usage()

        # Writes refused by quota
        ok_w, reason_w = self.life._mediate_approval(
            "main", self.home_row, {"tool": "write_file", "input": {"path": str(self.ws / "more.txt"), "content": "x"}}
        )
        self.assertFalse(ok_w)
        self.assertIn("quota reached", reason_w)

        # Reads and pure deletes allowed with 0 approval cards
        for req in (
            {"tool": "read_file", "input": {"path": str(self.ws / "big.bin")}},
            {"tool": "delete_file", "input": {"path": str(self.ws / "big.bin")}},
            {"tool": "bash", "input": {"command": "rm big.bin"}},
            {"tool": "bash", "input": {"command": f'Remove-Item -Force "{self.ws / "big.bin"}"'}},
        ):
            ok, reason = self.life._mediate_approval("main", self.home_row, req)
            self.assertTrue(ok, f"cleanup/read blocked over quota on {req}: {reason}")
        self.assertEqual(self.asked, [])

        # Mixed cleanup + write still refused by quota
        ok_mix, reason_mix = self.life._mediate_approval(
            "main", self.home_row, {"tool": "bash", "input": {"command": "rm -f big.bin; echo x > extra.txt"}}
        )
        self.assertFalse(ok_mix)
        self.assertIn("quota reached", reason_mix)

    def test_linked_git_worktree_inherits_source_folder_place_norms_and_axiom2(self):
        """A linked git worktree under personal workspace whose `.git` file points into
        `<FolderPlace>/.git/worktrees/<name>` must attribute repo-level actions (`git push`,
        `git branch -D`, `gh pr create`, ...) to that source FolderPlace — honoring owner allow
        norms, deny norms, no-norm approval, and Axiom 2 cross-place refusal from `main` —
        while keeping ordinary workspace file writes/deletes and `git worktree remove` cleanup free.
        """
        wt = (self.ws / "worktrees" / "wt-test").resolve()
        wt_sub = wt / "packages" / "agent"
        wt_sub.mkdir(parents=True, exist_ok=True)
        (self.proj_a / ".git" / "worktrees" / "wt-test").mkdir(parents=True, exist_ok=True)
        gitdir_target = (self.proj_a / ".git" / "worktrees" / "wt-test").as_posix()
        (wt / ".git").write_text(f"gitdir: {gitdir_target}\n", encoding="utf-8")

        row_a = self.life.places["proj_a"].row
        self.life.levels["place-proj_a"] = "own"

        push_cmd = f'Push-Location "{wt}"; git push origin feat/x'
        push_sub_cmd = f'Push-Location "{wt_sub}"; git push origin feat/x'
        push_c_cmd = f'git -C "{wt}" push origin feat/x'
        pr_cmd = f'Push-Location "{wt}"; gh pr create --title "feat" --body "ok"'
        pr_pipe_cmd = f'Push-Location "{wt}"; Get-Content body.md | gh pr create --title "feat" --body-file -'
        branch_del_cmd = f'Push-Location "{wt}"; git branch -D old-feat'

        # (c) No norm on proj_a -> autonomous send/publish/delete requires owner approval (`approve`)
        #     with card attributed to `proj_a`.
        for cmd in (push_cmd, push_sub_cmd, push_c_cmd, pr_cmd, pr_pipe_cmd, branch_del_cmd):
            self.asked.clear()
            ok, _ = self.life._mediate_approval("place-proj_a", row_a, {"tool": "run_command", "input": {"command": cmd}})
            self.assertFalse(ok, f"expected approve trap without norm for {cmd!r}")
            self.assertEqual(len(self.asked), 1, f"expected 1 approval card for {cmd!r}, got {self.asked}")
            self.assertEqual(self.asked[0]["place"], "proj_a", f"expected card place=proj_a for {cmd!r}")

        # (a) Owner `allow(send, publish, delete)` norm on proj_a -> autonomous `allow`, 0 cards!
        self.asked.clear()
        self.life.norms = [
            {
                "id": "n_allow_a",
                "place": "proj_a",
                "mode": "custom",
                "action": "allow",
                "effects": ["send", "publish", "delete"],
                "by": "owner",
                "status": "active",
            }
        ]
        for cmd in (push_cmd, push_sub_cmd, push_c_cmd, pr_cmd, pr_pipe_cmd, branch_del_cmd):
            ok, reason = self.life._mediate_approval("place-proj_a", row_a, {"tool": "run_command", "input": {"command": cmd}})
            self.assertTrue(ok, f"expected owner allow norm to permit {cmd!r}, got: {reason}")
        self.assertEqual(self.asked, [])

        # (b) `deny(send)` norm on proj_a -> autonomous `refuse` (deny dominates), 0 cards!
        self.life.norms.append(
            {
                "id": "n_deny_send_a",
                "place": "proj_a",
                "mode": "custom",
                "action": "deny",
                "effects": ["send"],
                "by": "owner",
                "status": "active",
            }
        )
        for cmd in (push_cmd, pr_cmd, pr_pipe_cmd):
            ok, reason = self.life._mediate_approval("place-proj_a", row_a, {"tool": "run_command", "input": {"command": cmd}})
            self.assertFalse(ok, f"expected deny(send) norm to refuse {cmd!r}")
            self.assertEqual(self.asked, [], f"deny norm must refuse without approval card for {cmd!r}")

        # (d) Ordinary workspace files & temp worktree file edits/deletes/cleanup remain freely allowed!
        self.life.norms = []
        plain_file = self.ws / "notes" / "draft.md"
        for req in (
            {"tool": "write_file", "input": {"path": str(plain_file), "content": "hi"}},
            {"tool": "delete_file", "input": {"path": str(plain_file)}},
            {"tool": "write_file", "input": {"path": str(wt / "file.py"), "content": "x = 1"}},
            {"tool": "run_command", "input": {"command": f'Remove-Item -Recurse -Force "{wt}"'}},
            {"tool": "run_command", "input": {"command": f'git -C "{self.proj_a}" worktree remove --force "{wt}"'}},
        ):
            ok, reason = self.life._mediate_approval("place-proj_a", row_a, req)
            self.assertTrue(ok, f"expected free workspace write/cleanup on {req}, got: {reason}")
        self.assertEqual(self.asked, [])

        # (e) From `main` (`own_place=False` for proj_a), repo-level actions in linked worktree
        #     MUST be refused under Axiom 2 even when proj_a has an owner allow norm!
        self.life.levels["main"] = "own"
        self.life.norms = [
            {
                "id": "n_allow_a",
                "place": "proj_a",
                "mode": "custom",
                "action": "allow",
                "effects": ["send", "publish", "delete"],
                "by": "owner",
                "status": "active",
            }
        ]
        for cmd in (push_cmd, pr_cmd, branch_del_cmd):
            ok, reason = self.life._mediate_approval("main", self.home_row, {"tool": "run_command", "input": {"command": cmd}})
            self.assertFalse(ok, f"main must NOT bypass Axiom 2 via linked worktree on {cmd!r}")
            self.assertIn("proj_a", reason)
            self.assertEqual(self.asked, [])

        # (f) Standalone clone (`.git` directory, not a file) inside workspace does NOT inherit proj_a norms.
        standalone = (self.ws / "standalone-repo").resolve()
        (standalone / ".git").mkdir(parents=True, exist_ok=True)
        self.asked.clear()
        ok_st, _ = self.life._mediate_approval(
            "place-proj_a",
            row_a,
            {"tool": "run_command", "input": {"command": f'Push-Location "{standalone}"; git push origin feat/y'}},
        )
        self.assertFalse(ok_st, "standalone clone in workspace must not inherit proj_a allow norm")
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.asked[0]["place"], "proj_a")  # card falls back to chat's default place_id, verdict was approve

        # (g) Relative `gitdir:` inside linked worktree `.git` file also resolves to proj_a.
        wt_rel = (self.ws / "worktrees" / "wt-rel").resolve()
        wt_rel.mkdir(parents=True, exist_ok=True)
        rel_gitdir = os.path.relpath(str(self.proj_a / ".git" / "worktrees" / "wt-rel"), str(wt_rel))
        (wt_rel / ".git").write_text(f"gitdir: {rel_gitdir}\n", encoding="utf-8")
        self.asked.clear()
        ok_rel, reason_rel = self.life._mediate_approval(
            "place-proj_a",
            row_a,
            {"tool": "run_command", "input": {"command": f'Push-Location "{wt_rel}"; git push origin feat/rel'}},
        )
        self.assertTrue(ok_rel, f"expected relative gitdir worktree to match proj_a allow norm: {reason_rel}")
        self.assertEqual(self.asked, [])


if __name__ == "__main__":
    unittest.main()
