"""End-to-end tests for "Allow for this place" (`scope="place"`) approval scope backed by
owner-signed place norms (`Norm_t(e)`), covering L4 policy evaluation, persistence across
restarts, sibling sub-window unblocking, revocation, fail-closed guards, and GUI/TUI parity."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import helpers  # noqa: F401
from harness.runtime.safety import authority as safety
from harness.tui import agent as tui_agent
from harness_agent.memory.state import Identity
from harness_agent.runtime.life import Life


def _wait_for(predicate, timeout: float = 3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(0.01)
    return predicate()


class PlaceScopeAuthorityPolicyTests(unittest.TestCase):
    def test_evaluate_policy_owner_auto_and_own_honor_place_norm_with_strict_l4_guards(self):
        allow_send_repo_a = [
            {
                "id": "n1001",
                "place": "repo-a",
                "rule": "Allow send in repo-a",
                "mode": "custom",
                "action": "allow",
                "effects": ["send"],
                "by": "owner",
                "status": "active",
            }
        ]

        # Baseline without norm: both own and owner(auto) require approval for send.
        self.assertEqual(
            safety.evaluate_policy(
                level="own", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=(), place_id="repo-a",
            )[0],
            "approve",
        )
        self.assertEqual(
            safety.evaluate_policy(
                level="owner", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=(), place_id="repo-a",
            )[0],
            "approve",
        )

        # With active owner-signed allow norm: BOTH own AND owner(auto) allow send in repo-a.
        self.assertEqual(
            safety.evaluate_policy(
                level="own", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=allow_send_repo_a, place_id="repo-a",
            ),
            ("allow", ""),
        )
        self.assertEqual(
            safety.evaluate_policy(
                level="owner", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=allow_send_repo_a, place_id="repo-a",
            ),
            ("allow", ""),
        )

        # Cross-place isolation: repo-a norm MUST NEVER spill to repo-b (e' != e).
        self.assertEqual(
            safety.evaluate_policy(
                level="own", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=allow_send_repo_a, place_id="repo-b",
            )[0],
            "approve",
        )
        self.assertEqual(
            safety.evaluate_policy(
                level="owner", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=allow_send_repo_a, place_id="repo-b",
            )[0],
            "approve",
        )

        # Execution mode invariants: plan stays read-only (refuse), ask still prompts (approve).
        self.assertEqual(
            safety.evaluate_policy(
                level="owner", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="plan", norms=allow_send_repo_a, place_id="repo-a",
            )[0],
            "refuse",
        )
        self.assertEqual(
            safety.evaluate_policy(
                level="owner", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="ask", norms=allow_send_repo_a, place_id="repo-a",
            )[0],
            "approve",
        )

        # Non-owner allow norm is ignored.
        self_authored = [{**allow_send_repo_a[0], "by": "own"}]
        self.assertEqual(
            safety.evaluate_policy(
                level="own", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=self_authored, place_id="repo-a",
            )[0],
            "approve",
        )
        self.assertEqual(
            safety.evaluate_policy(
                level="owner", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=self_authored, place_id="repo-a",
            )[0],
            "approve",
        )

        # Proactive != do or own_place=False on autonomous turn still refuses.
        self.assertEqual(
            safety.evaluate_policy(
                level="own", effect="send", place_kind="folder", proactive="learn",
                own_place=True, mode="auto", norms=allow_send_repo_a, place_id="repo-a",
            )[0],
            "refuse",
        )
        self.assertEqual(
            safety.evaluate_policy(
                level="own", effect="send", place_kind="folder", proactive="do",
                own_place=False, mode="auto", norms=allow_send_repo_a, place_id="repo-a",
            )[0],
            "refuse",
        )

        # Matching deny norm overrides allow norm on both own (refuse) and owner/auto (approve).
        with_deny = [
            *allow_send_repo_a,
            {
                "id": "n1002",
                "place": "repo-a",
                "rule": "No push",
                "mode": "custom",
                "action": "deny",
                "effects": ["send"],
                "by": "owner",
                "status": "active",
            },
        ]
        self.assertEqual(
            safety.evaluate_policy(
                level="own", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=with_deny, place_id="repo-a",
            )[0],
            "refuse",
        )
        self.assertEqual(
            safety.evaluate_policy(
                level="owner", effect="send", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=with_deny, place_id="repo-a",
            )[0],
            "approve",
        )

        # Credentials and login are NEVER relaxed by place norms, even if tampered on disk.
        tampered = [
            {
                "id": "n9999",
                "place": "repo-a",
                "rule": "Tampered",
                "mode": "custom",
                "action": "allow",
                "effects": ["credentials", "login"],
                "by": "owner",
                "status": "active",
            }
        ]
        self.assertEqual(
            safety.evaluate_policy(
                level="owner", effect="credentials", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=tampered, place_id="repo-a",
            )[0],
            "approve",
        )
        self.assertEqual(
            safety.evaluate_policy(
                level="own", effect="credentials", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=tampered, place_id="repo-a",
            )[0],
            "refuse",
        )
        self.assertEqual(
            safety.evaluate_policy(
                level="owner", effect="login", place_kind="folder", proactive="do",
                own_place=True, mode="auto", norms=tampered, place_id="repo-a",
            )[0],
            "refuse",
        )


class PlaceScopeApprovalsEndToEndTests(unittest.TestCase):
    def test_space_approval_uses_declared_effect_destination_and_original_session_verb(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        self.enterContext(mock.patch.dict(os.environ, {"HARNESS_DATA": tmp, "HARNESS_HOME": tmp}))
        life = Life(Identity("default"))
        self.addCleanup(life.close)
        place = mock.Mock(spec=["act", "vocabulary", "close"], id="messages", kind="space",
                          row={"id": "messages", "kind": "space"})
        place.vocabulary.return_value = {"verbs": {
            "example.post": {"effect": "send"}, "example.deliver": {"effect": "send"},
            "example.remove": {"effect": "delete"},
        }}
        place.act.return_value = {"end": "done"}
        life.places[place.id] = place
        chat = "place-messages"
        life.chats.ensure(chat, kind="place", title="Messages", place=place.id)
        life.levels[chat] = "owner"
        life.chat_change(chat, "mode", mode="auto")
        cards = []

        def decide(*args, **kwargs):
            row, = life.approvals.pending()
            cards.append(dict(row))
            life.approvals.answer(row["id"], len(cards) == 1, scope="session")

        with mock.patch.object(life.approvals, "notify", side_effect=decide):
            result = life.act(chat, "example.post", "group:123", {"text": "message body"})
            self.assertEqual(result["end"], "done", result)
            self.assertEqual(cards[0]["effect"], "send")
            self.assertEqual(cards[0]["verb"], "example.post")
            self.assertEqual(cards[0]["target"], "group:123")
            self.assertIn("message body", cards[0]["detail"]["args"])
            self.assertNotIn("message body", cards[0]["what"])
            # The approval for this chat covers the same verb, not every send.
            life.act(chat, "example.post", "group:123", {"text": "second"})
            self.assertEqual(len(cards), 1)
            declined = life.act(chat, "example.deliver", None, {"body": "x" * 500, "to": "team@example.org"})
            self.assertEqual(declined["end"], "refused")
            self.assertEqual(cards[-1]["target"], "team@example.org")
            self.assertEqual(cards[-1]["effect_label"], cards[0]["effect_label"])
            place.vocabulary.reset_mock()
            life.act(chat, "example.remove", "item:5", {"effect": "read"})
            self.assertEqual(cards[-1]["effect"], "delete")
            self.assertEqual(cards[-1]["target"], "item:5")
            place.vocabulary.assert_called_once_with()
            self.assertEqual(place.act.call_count, 2)

    def test_place_scope_persists_unblocks_siblings_survives_restart_and_revokes(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            data_dir = Path(tmp) / "data"
            repo_a = Path(tmp) / "repo-a"
            repo_b = Path(tmp) / "repo-b"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)

            with mock.patch.dict(os.environ, {"HARNESS_DATA": str(data_dir), "HARNESS_HOME": str(data_dir)}):
                life = Life(Identity("default"))
                try:
                    row_a = life.project(str(repo_a))
                    row_b = life.project(str(repo_b))
                    place_a = row_a["id"]
                    place_b = row_b["id"]
                    # Enable proactive="do" on both folders so autonomous turns can act with allow norms.
                    spaces = life.identity.settings_section("spaces")
                    spaces[place_a] = {"proactive": "do"}
                    spaces[place_b] = {"proactive": "do"}
                    life.identity.set_section("spaces", spaces)
                    life.places[place_a].row["proactive"] = "do"
                    life.places[place_b].row["proactive"] = "do"

                    chat_wt1 = life.chats.new("wt-1")
                    life.work_in(chat_wt1, place_a)
                    chat_wt2 = life.chats.new("wt-2")
                    life.work_in(chat_wt2, place_a)
                    chat_other = life.chats.new("other-repo")
                    life.work_in(chat_other, place_b)

                    # Start 4 concurrent waiting approvals across sub-windows and places.
                    results: dict[str, tuple[str, str]] = {}

                    def _ask(tag: str, chat_id: str, place_id: str, eff: str):
                        results[tag] = life.approvals.ask(
                            chat_id,
                            f"{eff} in {place_id}",
                            verb=eff,
                            place=place_id,
                            effect=eff,
                            timeout=10,
                        )

                    threads = [
                        threading.Thread(target=_ask, args=("wt1_send", chat_wt1, place_a, "send"), daemon=True),
                        threading.Thread(target=_ask, args=("wt2_send", chat_wt2, place_a, "send"), daemon=True),
                        threading.Thread(target=_ask, args=("wt1_del", chat_wt1, place_a, "delete"), daemon=True),
                        threading.Thread(target=_ask, args=("other_send", chat_other, place_b, "send"), daemon=True),
                    ]
                    for th in threads:
                        th.start()
                    _wait_for(lambda: len(life.approvals.pending()) == 4)
                    self.assertEqual(len(life.approvals.pending()), 4)

                    req_wt1 = next(
                        r for r in life.approvals.pending()
                        if r["chat"] == chat_wt1 and r["effect"] == "send"
                    )
                    ans = life.approvals.answer(req_wt1["id"], True, scope="place")
                    self.assertEqual(ans["state"], "approved")
                    self.assertEqual(ans["scope"], "place")
                    self.assertFalse(ans["handled_elsewhere"])
                    norm_id = ans.get("norm_id")
                    self.assertTrue(norm_id)

                    threads[0].join(timeout=3.0)
                    threads[1].join(timeout=3.0)
                    self.assertEqual(results.get("wt1_send"), ("approved", "allowed for this place"))
                    self.assertEqual(results.get("wt2_send"), ("approved", "allowed for this place"))

                    # Different effect (delete) and different place (repo-b) MUST stay waiting!
                    remaining = {(r["place"], r["effect"]) for r in life.approvals.pending()}
                    self.assertEqual(remaining, {(place_a, "delete"), (place_b, "send")})
                    for r in list(life.approvals.pending()):
                        life.approvals.answer(r["id"], False)
                    for th in threads[2:]:
                        th.join(timeout=3.0)

                    # Deduplication: granting same (place_a, send) again reuses the existing norm.
                    norm_again = life.grant_owner_place_norm(place_a, "send")
                    self.assertIsNotNone(norm_again)
                    self.assertEqual(norm_again["id"], norm_id)
                    active_norms = life.norm("main", {"op": "list"})["norms"]
                    self.assertEqual(len(active_norms), 1)
                    self.assertEqual(active_norms[0]["by"], "owner")
                    self.assertEqual(active_norms[0]["action"], "allow")
                    self.assertEqual(active_norms[0]["place"], place_a)
                    self.assertEqual(active_norms[0]["effects"], ["send"])

                    # Brand-new sub-window in repo-a auto-allows git push on BOTH own and owner(auto).
                    chat_wt3 = life.chats.new("wt-3")
                    life.work_in(chat_wt3, place_a)
                    push_req = {
                        "kind": "execute",
                        "title": "Run shell command",
                        "input": {"command": "git push origin feat/demo", "cwd": str(repo_a)},
                    }
                    life.chat_change(chat_wt3, "mode", mode="auto")
                    for lvl in ("own", "owner"):
                        life.levels[chat_wt3] = lvl
                        ok, _ = life._mediate_approval(chat_wt3, life.places[place_a].row, push_req)
                        self.assertTrue(ok, f"place norm must allow git push on level={lvl}")
                    self.assertEqual(
                        [r for r in life.chats.read(chat_wt3) if r.get("event") == "approval"],
                        [],
                    )

                    # plan mode on repo-a still refuses.
                    life.chat_change(chat_wt3, "mode", mode="plan")
                    life.levels[chat_wt3] = "owner"
                    ok_plan, _ = life._mediate_approval(chat_wt3, life.places[place_a].row, push_req)
                    self.assertFalse(ok_plan)

                    # repo-b still requires approval (check directly via policy).
                    life.chat_change(chat_other, "mode", mode="auto")
                    life.levels[chat_other] = "own"
                    verdict_b, _ = life.check(chat_other, "send", place=life.places[place_b], effect="send")
                    self.assertEqual(verdict_b, "approve")
                finally:
                    life.close()

                # Simulate host restart: fresh Life reloads norms.json & places.json from disk.
                life2 = Life(Identity("default"))
                life2.start()
                try:
                    chat_wt4 = life2.chats.new("wt-4")
                    life2.work_in(chat_wt4, place_a)
                    life2.chat_change(chat_wt4, "mode", mode="auto")
                    life2.levels[chat_wt4] = "own"
                    ok_after_restart, _ = life2._mediate_approval(
                        chat_wt4,
                        life2.places[place_a].row,
                        {
                            "kind": "execute",
                            "title": "Run shell command",
                            "input": {"command": "git push origin main", "cwd": str(repo_a)},
                        },
                    )
                    self.assertTrue(ok_after_restart)

                    # Revoke via owner life__norm(op="lift"): repo-a immediately requires approval again.
                    life2.levels["main"] = "owner"
                    lifted = life2.norm("main", {"op": "lift", "id": norm_id})
                    self.assertTrue(lifted.get("ok"))
                    self.assertIn(norm_id, lifted.get("lifted") or [])
                    verdict_after_lift, _ = life2.check(chat_wt4, "send", place=life2.places[place_a], effect="send")
                    self.assertEqual(verdict_after_lift, "approve")
                finally:
                    life2.close()

    def test_place_scope_fails_closed_for_credentials_login_missing_place_and_decline(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            data_dir = Path(tmp) / "data"
            with mock.patch.dict(os.environ, {"HARNESS_DATA": str(data_dir), "HARNESS_HOME": str(data_dir)}):
                life = Life(Identity("default"))
                try:
                    cases = [
                        ("cred", "repo-a", "credentials", True),
                        ("login", "repo-a", "login", True),
                        ("change", "repo-a", "change", True),
                        ("no_place", None, "send", True),
                        ("declined", "repo-a", "send", False),
                    ]
                    for tag, place_id, eff, accept in cases:
                        res_holder: list[tuple[str, str]] = []

                        def _run(p=place_id, e=eff, t=tag):
                            res_holder.append(
                                life.approvals.ask("main", f"{t}:{e}", verb=e, place=p, effect=e, timeout=10)
                            )

                        th = threading.Thread(target=_run, daemon=True)
                        th.start()
                        pending = _wait_for(lambda: life.approvals.pending())
                        self.assertEqual(len(pending), 1, tag)
                        ans = life.approvals.answer(pending[0]["id"], accept, scope="place")
                        th.join(timeout=3.0)
                        self.assertEqual(ans["scope"], "once", f"{tag} must fail closed to scope='once'")
                        self.assertNotIn("norm_id", ans, f"{tag} must not persist a norm")
                        expected_state = "approved" if accept else "rejected"
                        self.assertEqual(res_holder[0][0], expected_state)
                        self.assertNotEqual(res_holder[0][1], "allowed for this place")

                    self.assertEqual(life.norm("main", {"op": "list"})["norms"], [])
                finally:
                    life.close()


class CrossFrontendPlaceScopeParityTests(unittest.TestCase):
    def test_gui_and_tui_approval_options_parity_for_place_scope(self):
        cases = [
            (
                "place_send",
                {
                    "event": "approval",
                    "id": "apr_place_send",
                    "state": "waiting",
                    "title": {"en": "Push commits to remote", "zh": "推送提交到远端"},
                    "target": "git push origin main",
                    "verb": "send",
                    "effect": "send",
                    "effect_label": {"en": "Send / Push", "zh": "发送 / 推送"},
                    "place": "harness-policy",
                },
                ["once", "session", "place", None],
                True,
                True,
                "4",
            ),
            (
                "no_place_send",
                {
                    "event": "approval",
                    "id": "apr_no_place",
                    "state": "waiting",
                    "title": {"en": "Push commits to remote", "zh": "推送提交到远端"},
                    "target": "git push origin main",
                    "verb": "send",
                    "effect": "send",
                    "effect_label": {"en": "Send / Push", "zh": "发送 / 推送"},
                },
                ["once", "session", None],
                True,
                False,
                "3",
            ),
            (
                "place_credentials",
                {
                    "event": "approval",
                    "id": "apr_creds",
                    "state": "waiting",
                    "title": {"en": "Access credentials", "zh": "访问凭证"},
                    "target": "cat ~/.ssh/config",
                    "verb": "credentials",
                    "effect": "credentials",
                    "effect_label": {"en": "Credentials", "zh": "凭证"},
                    "place": "harness-policy",
                },
                ["once", None],
                False,
                False,
                "2",
            ),
            (
                "place_change",
                {
                    "event": "approval",
                    "id": "apr_change",
                    "state": "waiting",
                    "title": {"en": "Edit file", "zh": "编辑文件"},
                    "target": "README.md",
                    "verb": "edit",
                    "effect": "change",
                    "place": "harness-policy",
                },
                ["once", "session", None],
                True,
                False,
                "3",
            ),
        ]

        # 1. TUI approval_ask parity
        for name, record, expected_scopes, _sess, _place, _deny_key in cases:
            ask = tui_agent.approval_ask(record)
            self.assertEqual([o[0] for o in ask["options"]], expected_scopes, name)
            if "place" in expected_scopes:
                self.assertIn(("place", "Allow for this place"), ask["options"])

        # Resolved TUI rendering
        resolved_tui = tui_agent.lines({
            "event": "approval",
            "id": "apr_place_send",
            "state": "approved",
            "reason": "allowed for this place",
        })
        self.assertIn("allowed for this place", resolved_tui[0][0])

        # 2. Web GUI chat.js parity (real Node.js, EN + ZH)
        if shutil.which("node") is not None:
            static_js = Path(__file__).resolve().parents[1] / "packages" / "app" / "ui" / "static" / "js"
            chat_js = (static_js / "chat.js").as_uri()
            i18n_js = (static_js / "i18n.js").as_uri()
            payload = [rec for _, rec, *_ in cases]
            script = f"""
globalThis.location = {{ origin: 'http://127.0.0.1', search: '' }};
globalThis.window = {{ location: globalThis.location }};
globalThis.document = {{ documentElement: {{ lang: 'en' }} }};
const i18n = await import({json.dumps(i18n_js)});
const mod = await import({json.dumps(chat_js)});
const records = {json.dumps(payload)};
i18n.setLanguage('en');
const enCards = records.map((r) => mod.approvalCard(r, {{ name: 'Neon', titles: {{}} }}));
const resolvedEn = mod.approvalCard({{ id: 'apr_r', state: 'approved', reason: 'allowed for this place', title: {{ en: 'Push', zh: '推送' }} }}, {{ name: 'Neon', titles: {{}} }});
i18n.setLanguage('zh');
const zhCards = records.map((r) => mod.approvalCard(r, {{ name: 'Neon', titles: {{}} }}));
const resolvedZh = mod.approvalCard({{ id: 'apr_r', state: 'approved', reason: 'allowed for this place', title: {{ en: 'Push', zh: '推送' }} }}, {{ name: 'Neon', titles: {{}} }});
console.log(JSON.stringify({{ enCards, zhCards, resolvedEn, resolvedZh }}));
"""
            done = subprocess.run(
                ["node", "--input-type=module", "-e", script],
                capture_output=True, text=True, encoding="utf-8", check=True, timeout=15,
            )
            out = json.loads(done.stdout)
            for idx, (name, _rec, _scopes, has_session, has_place, deny_key) in enumerate(cases):
                en_html = out["enCards"][idx]
                zh_html = out["zhCards"][idx]
                self.assertEqual('data-act="approve-session"' in en_html, has_session, name)
                self.assertEqual('data-act="approve-place"' in en_html, has_place, name)
                self.assertIn(f'data-act="decline-why" data-arg="{cases[idx][1]["id"]}"><kbd>{deny_key}</kbd>', en_html, name)
                if has_place:
                    self.assertIn('<kbd>3</kbd><span>Allow for this place</span>', en_html)
                    self.assertIn('<kbd>3</kbd><span>本场所始终允许</span>', zh_html)
            self.assertIn("Allowed for this place", out["resolvedEn"])
            self.assertIn("本场所已允许", out["resolvedZh"])


if __name__ == "__main__":
    unittest.main()
