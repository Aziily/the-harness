"""End-to-end contract tests for GitHub watched-repository replies, remote read-only code
inspection, Behavior Tree filtering/batching on unmuted channels, and L4 safety boundaries."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest import TestCase, mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "github"),
    str(_ROOT / "packages" / "github" / "tests"),
    str(_ROOT / "tests"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import helpers  # noqa: F401
from harness.runtime.decision.model import ScriptedChat
from harness_github import space as github_space
import test_github as gh_tests

AFFINITY_DIR = _ROOT / "examples" / "affinity-reservoir"
AFFINITY_PROGRAM = AFFINITY_DIR / "program.py"
AFFINITY_TEST = AFFINITY_DIR / "test.py"


class _Clock:
    def __init__(self, start: float):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def dt(self) -> datetime:
        return datetime.fromtimestamp(self.now, tz=timezone.utc)


def _wait_for(check, seconds: float = 15.0):
    end = time.time() + seconds
    while time.time() < end:
        found = check()
        if found:
            return found
        time.sleep(0.03)
    raise AssertionError("timed out waiting for condition")


class _GitHubSpaceFixture:
    def __init__(
        self,
        *,
        repos: str = "acme/app",
        wake: str = "pulls_and_issues",
        reply_policy: str = "local",
        clock: _Clock | None = None,
    ):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.config = Path(self.folder.name) / "github.json"
        self.config.write_text(json.dumps({"identity": "default"}), encoding="utf-8")
        self.gh = gh_tests.FakeGh()
        self.gh.poll = "0"
        self.clock = clock or _Clock(1_796_115_600.0)  # 2026-12-01T09:00:00Z
        self.space = github_space.GitHubSpace(
            settings=github_space.Settings(self.config),
            wake=wake,
            repos=repos,
            reply_policy=reply_policy,
            poll=0.05,
            gh=self.gh,
            clock=self.clock.dt,
        )
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        ready = threading.Event()
        holder: dict = {}

        def _on_ready(addr: str) -> None:
            holder["address"] = addr
            ready.set()

        self._serve_future = asyncio.run_coroutine_threadsafe(
            self.space.serve("ws://127.0.0.1:0", _on_ready),
            self.loop,
        )
        if not ready.wait(10.0):
            raise RuntimeError("GitHubSpace failed to start listening")
        self.address: str = holder["address"]
        _wait_for(lambda: self.space.online and self.space.settings.since)

    def close(self) -> None:
        async def _shut() -> None:
            await self.space.space.close()
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(_shut(), self.loop).result(10)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()
        self.folder.cleanup()


class GitHubBtRepoResponderTests(TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.env = mock.patch.dict(
            os.environ,
            {"HARNESS_HOME": self.folder.name, "HARNESS_DATA": self.folder.name},
        )
        self.env.start()
        self.closables: list = []

    def tearDown(self):
        for obj in reversed(self.closables):
            try:
                obj.close()
            except Exception:
                pass
        self.env.stop()
        self.folder.cleanup()

    def _make_life(self, ident_name: str, chat, clock: _Clock):
        from harness_agent.memory.state import Identity
        from harness_agent.runtime.life import Life

        life = Life(
            Identity(ident_name),
            model=lambda *_a, **_k: chat,
            clock=clock,
            orient_on_start=False,
        )
        life.blank_llm_fn = lambda *_a, **_k: ""
        for node_name in ("active_idle", "idle_fallback"):
            try:
                life.tree.evolve(authority="owner", op="disable", name=node_name)
            except Exception:
                pass
        life.start()
        self.closables.append(life)
        return life

    def _connect_github(self, life, fixture: _GitHubSpaceFixture, *, values: dict):
        from harness_agent.places import channels as channels_module

        decl = channels_module.declared("github")
        self.assertIsNotNone(decl)
        field_ids = {f["id"] for f in decl["fields"]}
        self.assertIn("reply_policy", field_ids)
        self.assertIn("token", field_ids)

        channels_module.add(
            life,
            {"kind": "github", "values": values, "address": fixture.address},
        )
        _wait_for(lambda: "github" in life.places and life.places["github"].online)

    def test_01_default_unmuted_github_channel_bt_filters_batches_and_auto_replies_safely(self):
        from harness_agent.places import places as places_module
        from harness_agent.places.chats import MAIN

        clock = _Clock(1_796_115_600.0)  # 2026-12-01T09:00:00Z
        fixture = _GitHubSpaceFixture(repos="acme/app", wake="pulls_and_issues", reply_policy="auto", clock=clock)
        self.closables.append(fixture)
        fixture.gh.set_dir("acme/app", "", [
            {"name": "src", "path": "src", "type": "dir", "size": 0},
        ])
        fixture.gh.set_file("acme/app", "src/parser.py", "def parse(x):\n    return x\n")
        fixture.gh.search_code_items = [
            {"path": "src/parser.py", "html_url": "https://github.com/acme/app/blob/main/src/parser.py"},
        ]

        observed: dict = {"wakes": []}

        class _InspectingChat(ScriptedChat):
            def __init__(self):
                super().__init__(["<done>checked</done>"] * 4)

            def complete(self, system, messages, **options):
                for cid in list(life.busy):
                    meta = life.chats.meta(cid)
                    if meta.get("place") != "github":
                        continue
                    evs = [r for r in life.chats.read(cid) if r.get("kind") == "github.notification"]
                    latest = evs[-1]["data"] if evs else {}
                    mid = latest.get("message")
                    repo = latest.get("repo")
                    rec = {
                        "chat": cid,
                        "repo": repo,
                        "level": life.levels.get(cid),
                        "message": mid,
                        "task_verdict": life.check(cid, "task", effect="read")[0],
                        "comment_out": life.act(cid, "github.comment", mid, {"text": "unscoped send"}),
                    }
                    if repo == "other/lib":
                        rec["reply_unwatched"] = life.act(cid, "github.reply", mid, {"text": "nope"})
                    elif repo == "acme/app":
                        rec["read"] = life.act(cid, "github.read", mid, {})
                        rec["tree"] = life.act(cid, "github.tree", mid, {})
                        rec["file"] = life.act(cid, "github.file", mid, {"path": "src/parser.py"})
                        rec["search"] = life.act(cid, "github.search", mid, {"query": "parse repo:evil/secret"})
                        fixture.gh.comment_timestamp = "2026-12-01T10:02:00Z"
                        rec["reply"] = life.act(cid, "github.reply", mid, {"text": "See src/parser.py:1."})
                    observed["wakes"].append(rec)
                return super().complete(system, messages, **options)

        life = self._make_life("gh-bt-auto", _InspectingChat(), clock)
        self._connect_github(
            life,
            fixture,
            values={"repos": "acme/app", "wake": "pulls_and_issues", "reply_policy": "auto"},
        )
        # Default proactive policy remains "off" (unmuted channel allows read-only BT skills automatically).
        self.assertEqual(places_module.proactive(life.identity, life.places["github"].row), "off")
        self.assertFalse(places_module.is_explicit_off(life.identity, life.places["github"].row))

        learned = life.learning.learn_skill(
            MAIN,
            {
                "name": "affinity_reservoir",
                "description": "Group waiting events into affinity clusters.",
                "code": AFFINITY_PROGRAM.read_text(encoding="utf-8"),
                "test": AFFINITY_TEST.read_text(encoding="utf-8"),
            },
        )
        self.assertEqual(learned.get("learned"), "affinity_reservoir", learned)

        life.tree.evolve(
            op="add",
            name="github_repo_dispatch",
            parent="dispatch",
            order=450.0,
            kind="selector",
            about="filter bot/draft noise, fast-path mentions, batch watched issues/PRs",
            when={"event": "github.notification"},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="ignore_github_bots",
            parent="github_repo_dispatch",
            order=10.0,
            kind="leaf",
            about="drop bot-authored notifications at 0 tokens",
            when={"event": "github.notification", "match": {"author_type": "Bot"}},
            do={"nothing": True},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="ignore_draft_prs",
            parent="github_repo_dispatch",
            order=20.0,
            kind="leaf",
            about="drop draft PR updates at 0 tokens",
            when={"event": "github.notification", "match": {"kind": "PullRequest", "draft": True}},
            do={"nothing": True},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="fast_mentions",
            parent="github_repo_dispatch",
            order=30.0,
            kind="leaf",
            about="wake immediately on mentions or review requests",
            when={"event": "github.notification", "match": {"reason": ["mention", "review_requested"]}},
            do={"wake": {"whose": "from_event"}},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="batch_watched",
            parent="github_repo_dispatch",
            order=40.0,
            kind="leaf",
            about="coalesce watched issues and PRs with affinity_reservoir",
            when={"event": "github.notification", "match": {"kind": ["Issue", "PullRequest"]}},
            do={"skill": "affinity_reservoir", "args": {"initial_s": 30.0, "bonus_s": 15.0, "max_s": 60.0}},
            authority="own",
        )

        # 1. Bot-authored update and draft PR are consumed at 0 LLM calls.
        fixture.gh.open_item(
            "acme/app", 1, kind="Issue", title="Bot report",
            updated="2026-12-01T09:50:00Z", author="codecov[bot]", author_type="Bot",
        )
        fixture.gh.open_item(
            "acme/app", 2, kind="PullRequest", title="WIP draft",
            updated="2026-12-01T09:51:00Z", author="alice", draft=True,
        )
        acme_chat = "place-github-repo-acme-app"
        _wait_for(lambda: len([r for r in life.chats.read(acme_chat) if r.get("kind") == "github.notification"]) >= 2)
        time.sleep(0.25)
        self.assertEqual(observed["wakes"], [])
        self.assertEqual(life.waiting.get(acme_chat) or [], [])

        # 2. Direct mention on unwatched repo wakes immediately via fast_mentions, but github.reply is refused.
        fixture.gh.notify(
            99, reason="mention", kind="Issue", title="External question",
            updated="2026-12-01T09:55:00Z", repo="other/lib",
        )
        _wait_for(lambda: any(w["repo"] == "other/lib" for w in observed["wakes"]))
        unw = next(w for w in observed["wakes"] if w["repo"] == "other/lib")
        self.assertEqual(unw["level"], "other")
        self.assertEqual(unw["task_verdict"], "refuse")
        self.assertEqual(unw["comment_out"]["end"], "refused")
        self.assertEqual(unw["reply_unwatched"]["end"], "refused")
        self.assertEqual((unw["reply_unwatched"].get("reason") or {}).get("code"), "github.unwatched_repo")

        # 3. Watched Issue #10 + related #11 are held by affinity_reservoir (proving read-only skill runs on
        #    default unmuted channel), then mature and escalate to wake the model at level="other".
        fixture.gh.open_item(
            "acme/app", 10, kind="Issue", title="Parser question",
            updated="2026-12-01T10:00:00Z", author="alice", body="Where is `src/parser.py`?",
        )
        _wait_for(lambda: any(
            (r.get("data") or {}).get("number") == 10
            for r in life.chats.read(acme_chat)
            if r.get("kind") == "github.notification"
        ))
        time.sleep(0.2)
        self.assertFalse(any(w["repo"] == "acme/app" for w in observed["wakes"]),
                         "affinity_reservoir should hold the first watched issue until patience elapses")

        clock.now += 40.0
        life._tick()
        _wait_for(lambda: any(w["repo"] == "acme/app" for w in observed["wakes"]))
        acme = next(w for w in observed["wakes"] if w["repo"] == "acme/app")

        self.assertEqual(acme["level"], "other")
        self.assertEqual(acme["task_verdict"], "refuse")
        self.assertEqual(acme["comment_out"]["end"], "refused")
        self.assertEqual(acme["read"]["end"], "done")
        self.assertEqual(acme["tree"]["end"], "done")
        self.assertEqual(acme["file"]["end"], "done")
        self.assertIn("def parse(x):", acme["file"]["result"]["content"])
        self.assertEqual(acme["search"]["end"], "done")
        last_search_q = [c[0][0] for c in fixture.gh.calls if c[0][0].startswith("search/code?")][-1]
        self.assertIn("repo%3Aacme%2Fapp", last_search_q)
        self.assertNotIn("evil", last_search_q)
        self.assertEqual(acme["reply"]["end"], "done")
        self.assertEqual(
            fixture.gh.comments,
            [("repos/acme/app/issues/10/comments", {"body": "See src/parser.py:1."})],
        )

        # Own reply timestamp must not echo back on subsequent poll.
        fixture.gh.open_item(
            "acme/app", 10, kind="Issue", title="Parser question",
            updated="2026-12-01T10:02:00Z", author="alice", body="Where is `src/parser.py`?",
        )
        time.sleep(0.25)
        self.assertEqual(len([w for w in observed["wakes"] if w["repo"] == "acme/app"]), 1)

    def test_02_approve_policy_prompts_owner_and_honors_allow_for_place_norm(self):
        clock = _Clock(1_796_115_600.0)
        fixture = _GitHubSpaceFixture(repos="acme/app", wake="pulls_and_issues", reply_policy="approve", clock=clock)
        self.closables.append(fixture)

        observed: list[dict] = []

        class _ApproveInspectChat(ScriptedChat):
            def __init__(self):
                super().__init__(["<done>ok</done>"] * 3)

            def complete(self, system, messages, **options):
                cid = life.chats.find("github", "repo:acme-app")
                evs = [r for r in life.chats.read(cid) if r.get("kind") == "github.notification"]
                mid = evs[-1]["data"]["message"]
                num = evs[-1]["data"]["number"]
                comment_refused = life.act(cid, "github.comment", mid, {"text": "should stay refused"})
                reply_out = life.act(cid, "github.reply", mid, {"text": f"Approved reply for #{num}"})
                observed.append({
                    "number": num,
                    "level": life.levels.get(cid),
                    "comment": comment_refused,
                    "reply": reply_out,
                    "task_verdict": life.check(cid, "task", effect="read")[0],
                })
                return super().complete(system, messages, **options)

        life = self._make_life("gh-bt-approve", _ApproveInspectChat(), clock)
        self._connect_github(
            life,
            fixture,
            values={"repos": "acme/app", "wake": "pulls_and_issues", "reply_policy": "approve"},
        )

        answered_ids: list[str] = []

        def _approve_once_with_place_scope():
            req = _wait_for(lambda: (life.approvals.pending() or [None])[0], seconds=10.0)
            self.assertEqual(req["effect"], "send")
            self.assertEqual(req["place"], "github")
            answered_ids.append(req["id"])
            life.approvals.answer(req["id"], True, by="test", scope="place")

        approver = threading.Thread(target=_approve_once_with_place_scope, daemon=True)
        approver.start()

        fixture.gh.open_item(
            "acme/app", 55, kind="PullRequest", title="First PR",
            updated="2026-12-01T10:00:00Z", author="alice",
        )
        _wait_for(lambda: len(observed) == 1)
        approver.join(5.0)

        first = observed[0]
        self.assertEqual(first["level"], "other")
        self.assertEqual(first["task_verdict"], "refuse")
        self.assertEqual(first["comment"]["end"], "refused")
        self.assertEqual(first["reply"]["end"], "done")
        self.assertEqual(len(answered_ids), 1)
        self.assertTrue(
            any(
                n.get("place") == "github"
                and n.get("action") == "allow"
                and n.get("by") == "owner"
                and "send" in (n.get("effects") or [])
                for n in life.norms
            ),
            life.norms,
        )

        # Second watched PR now posts via github.reply without prompting again (place norm granted),
        # while unscoped github.comment and local task remain hard-refused.
        fixture.gh.open_item(
            "acme/app", 56, kind="PullRequest", title="Second PR",
            updated="2026-12-01T10:05:00Z", author="bob",
        )
        _wait_for(lambda: len(observed) == 2)
        second = observed[1]
        self.assertEqual(second["level"], "other")
        self.assertEqual(second["task_verdict"], "refuse")
        self.assertEqual(second["comment"]["end"], "refused")
        self.assertEqual(second["reply"]["end"], "done")
        self.assertEqual(len(life.approvals.rows), 1, "owner place norm should allow second reply without re-prompting")
        self.assertEqual(len(fixture.gh.comments), 2)

    def test_03_local_policy_default_refuses_github_reply_and_comment_on_other_turn(self):
        clock = _Clock(1_796_115_600.0)
        fixture = _GitHubSpaceFixture(repos="acme/app", wake="pulls_and_issues", reply_policy="local", clock=clock)
        self.closables.append(fixture)

        observed: dict = {}

        class _LocalInspectChat(ScriptedChat):
            def __init__(self):
                super().__init__(["<done>local only</done>"])

            def complete(self, system, messages, **options):
                cid = life.chats.find("github", "repo:acme-app")
                evs = [r for r in life.chats.read(cid) if r.get("kind") == "github.notification"]
                mid = evs[-1]["data"]["message"]
                observed["level"] = life.levels.get(cid)
                observed["reply"] = life.act(cid, "github.reply", mid, {"text": "blocked"})
                observed["comment"] = life.act(cid, "github.comment", mid, {"text": "blocked"})
                return super().complete(system, messages, **options)

        life = self._make_life("gh-bt-local", _LocalInspectChat(), clock)
        self._connect_github(
            life,
            fixture,
            values={"repos": "acme/app", "wake": "pulls_and_issues", "reply_policy": "local"},
        )
        fixture.gh.open_item(
            "acme/app", 77, kind="Issue", title="Local-only issue",
            updated="2026-12-01T10:00:00Z", author="alice",
        )
        _wait_for(lambda: "comment" in observed)
        self.assertEqual(observed["level"], "other")
        self.assertEqual(observed["reply"]["end"], "refused")
        self.assertEqual(observed["comment"]["end"], "refused")
        self.assertEqual(len(life.approvals.rows), 0)
        self.assertEqual(fixture.gh.comments, [])

    def test_04_deny_send_norm_blocks_github_reply_even_in_auto_mode(self):
        from harness_agent.places.chats import MAIN

        clock = _Clock(1_796_115_600.0)
        fixture = _GitHubSpaceFixture(repos="acme/app", wake="pulls_and_issues", reply_policy="auto", clock=clock)
        self.closables.append(fixture)

        observed: list[dict] = []

        class _AutoNormInspectChat(ScriptedChat):
            def __init__(self):
                super().__init__(["<done>checked</done>", "<done>replied</done>"])

            def complete(self, system, messages, **options):
                cid = life.chats.find("github", "repo:acme-app")
                evs = [r for r in life.chats.read(cid) if r.get("kind") == "github.notification"]
                mid = evs[-1]["data"]["message"]
                num = evs[-1]["data"].get("number")
                verdict, reason = life.check(cid, "github.reply", obj=mid)
                reply_out = life.act(cid, "github.reply", mid, {"text": f"Reply for #{num}"})
                observed.append({
                    "number": num,
                    "level": life.levels.get(cid),
                    "verdict": verdict,
                    "reason": reason,
                    "reply": reply_out,
                })
                return super().complete(system, messages, **options)

        life = self._make_life("gh-bt-auto-deny-norm", _AutoNormInspectChat(), clock)
        self._connect_github(
            life,
            fixture,
            values={"repos": "acme/app", "wake": "pulls_and_issues", "reply_policy": "auto"},
        )
        self.assertEqual(life.places["github"].vocabulary()["verbs"]["github.reply"]["effect"], "send")

        life.levels[MAIN] = "owner"
        life.grant_owner_place_norm("github", "send")
        res = life.norm(
            MAIN,
            {
                "op": "set",
                "place": "github",
                "mode": "custom",
                "action": "deny",
                "effects": ["send"],
                "rule": "pause public replies",
            },
        )
        self.assertTrue(res.get("ok"), res)

        fixture.gh.open_item(
            "acme/app", 88, kind="Issue", title="Blocked by norm",
            updated="2026-12-01T10:00:00Z", author="alice",
        )
        _wait_for(lambda: len(observed) == 1)
        blocked = observed[0]
        self.assertEqual(blocked["level"], "other")
        self.assertEqual(blocked["verdict"], "refuse")
        self.assertEqual(blocked["reply"]["end"], "refused")
        self.assertEqual(fixture.gh.comments, [])

        lifted = life.norm(MAIN, {"op": "lift", "place": "github"})
        self.assertTrue(lifted.get("ok"), lifted)

        fixture.gh.comment_timestamp = "2026-12-01T10:06:00Z"
        fixture.gh.open_item(
            "acme/app", 89, kind="Issue", title="Allowed after norm lift",
            updated="2026-12-01T10:05:00Z", author="bob",
        )
        _wait_for(lambda: len(observed) == 2)
        allowed = observed[1]
        self.assertEqual(allowed["level"], "other")
        self.assertEqual(allowed["verdict"], "allow")
        self.assertEqual(allowed["reply"]["end"], "done")
        self.assertEqual(len(fixture.gh.comments), 1)

    def test_05_emitted_pull_request_files_feed_affinity_reservoir_scopes(self):
        """The payload the space emits for watched pull requests is what `affinity_reservoir`
        reads: changed paths become fine scopes, so two PRs touching the same file relate while
        an unrelated PR by the same author does not."""
        import runpy

        skill = runpy.run_path(str(AFFINITY_PROGRAM))
        extract_event_facets, event_affinity = skill["extract_event_facets"], skill["event_affinity"]

        polls = gh_tests.Polls(repos="acme/app")
        titles = "packages/agent/harness_agent/places/titles.py"
        polls.gh.open_item("acme/app", 101, title="Normalize reasoning headings", author="alice",
                           updated="2026-12-01T10:00:00Z", body="Cleans generated headings.",
                           files=[{"filename": titles, "additions": 900, "deletions": 200},
                                  {"filename": "tests/test_titles.py", "additions": 50, "deletions": 0}])
        polls.gh.open_item("acme/app", 102, title="Strip wrapper tags", author="alice",
                           updated="2026-12-01T10:01:00Z", body="Drops stray markup.",
                           files=[{"filename": titles, "additions": 30, "deletions": 4}])
        polls.gh.open_item("acme/app", 103, title="Simulator disconnect recovery", author="alice",
                           updated="2026-12-01T10:02:00Z", body="Hardens socket teardown.",
                           files=[{"filename": "packages/qq/harness_qq/simulator.py", "additions": 80, "deletions": 9}])
        payloads = {p["number"]: p for p in polls.poll()}
        self.assertEqual(set(payloads), {101, 102, 103})
        for payload in payloads.values():
            self.assertNotIn("additions", payload)
            self.assertNotIn("deletions", payload)

        facets = {n: extract_event_facets({"kind": "github.notification", "data": p}) for n, p in payloads.items()}
        self.assertLessEqual({f"path:{titles}", "dir:packages/agent/harness_agent/places", "path:tests/test_titles.py"},
                             facets[101]["scopes"])
        self.assertIn("path:packages/qq/harness_qq/simulator.py", facets[103]["scopes"])
        self.assertGreaterEqual(event_affinity(facets[101], facets[102]), 0.25)
        self.assertLess(event_affinity(facets[101], facets[103]), 0.25)
        self.assertLess(event_affinity(facets[102], facets[103]), 0.25)


if __name__ == "__main__":
    import unittest

    unittest.main()
