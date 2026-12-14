"""The GitHub space against a fake gh: what arrives, what wakes, and one outcome for each act."""

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest import mock

from agent_space import End, Participant, generate_key

from harness_github import space as github


class FakeGh:
    """GitHub's notifications, repo issues/PRs, reviews, files, contents and search API as `gh api` gives it."""

    def __init__(self):
        self.rows, self.calls, self.comments, self.read = [], [], [], []
        self.repo_issues: dict[str, list[dict]] = {}
        self.pr_files: dict[tuple[str, int], Any] = {}         # a non-list stands for a body that is not JSON
        self.files_failing: dict[tuple[str, int], tuple[str, str]] = {}
        self.pr_reviews: dict[tuple[str, int], list[dict]] = {}
        self.pr_review_comments: dict[tuple[str, int], list[dict]] = {}
        self.issue_comments: dict[tuple[str, int], list[dict]] = {}
        self.repo_contents: dict[tuple[str, str, str], Any] = {}
        self.search_code_items: list[dict] = []
        self.search_issue_items: list[dict] = []
        self.subjects: dict[str, dict] = {}
        self.comment_timestamp: str | None = None
        self.failing = None
        self.poll = "60"

    def notify(self, number, *, reason="review_requested", kind="PullRequest", title="Fix the parser",
               updated="2026-12-01T10:00:00Z", repo="acme/app"):
        api = f"https://api.github.com/repos/{repo}/{'pulls' if kind == 'PullRequest' else 'issues'}/{number}"
        self.rows = [r for r in self.rows if r["id"] != str(number)] + [{
            "id": str(number), "reason": reason, "unread": True, "updated_at": updated,
            "subject": {"title": title, "type": kind, "url": api if kind in ("PullRequest", "Issue") else None,
                        "latest_comment_url": f"https://api.github.com/repos/{repo}/issues/comments/{number}9"},
            "repository": {"full_name": repo, "html_url": f"https://github.com/{repo}"}}]

    def open_item(self, repo, number, *, kind="PullRequest", title="Add tests",
                  updated="2026-12-01T10:00:00Z", created=None, author="dev", author_type="User",
                  body="Details.", state="open", draft=False, labels=(), base="main", head="feat/tests",
                  files=(), comments=(), reviews=(), review_comments=()):
        is_pr = kind == "PullRequest"
        api = f"https://api.github.com/repos/{repo}/{'pulls' if is_pr else 'issues'}/{number}"
        page = f"https://github.com/{repo}/{'pull' if is_pr else 'issues'}/{number}"
        label_rows = [{"name": lbl} for lbl in labels]
        user_obj = {"login": author, **({"type": author_type} if author_type else {})}
        item = {
            "number": number,
            "title": title,
            "state": state,
            "updated_at": updated,
            **({"created_at": created} if created else {}),
            "url": f"https://api.github.com/repos/{repo}/issues/{number}",
            "html_url": page,
            "user": user_obj,
            "body": body,
            "labels": label_rows,
        }
        if is_pr:
            item["draft"] = draft
            item["pull_request"] = {"url": api, "html_url": page}
        existing = [r for r in self.repo_issues.get(repo, []) if r["number"] != number]
        self.repo_issues[repo] = existing + [item]
        subj = {
            "number": number,
            "state": state,
            "user": user_obj,
            "body": body,
            "labels": label_rows,
        }
        if is_pr:
            subj.update({
                "draft": draft,
                "merged": False,
                "base": {"ref": base},
                "head": {"ref": head},
                "additions": sum(int(f.get("additions", 0)) for f in files),
                "deletions": sum(int(f.get("deletions", 0)) for f in files),
                "changed_files": len(files),
            })
        self.subjects[api] = subj
        if files:
            self.pr_files[(repo, number)] = list(files)
        if comments:
            self.issue_comments[(repo, number)] = list(comments)
        if reviews:
            self.pr_reviews[(repo, number)] = list(reviews)
        if review_comments:
            self.pr_review_comments[(repo, number)] = list(review_comments)

    def set_file(self, repo: str, path: str, text: str, *, ref: str = ""):
        encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
        self.repo_contents[(repo, path.strip("/"), ref)] = {
            "type": "file",
            "name": path.strip("/").rsplit("/", 1)[-1],
            "path": path.strip("/"),
            "encoding": "base64",
            "content": encoded,
            "size": len(text.encode("utf-8")),
        }

    def set_dir(self, repo: str, path: str, entries: list[dict], *, ref: str = ""):
        self.repo_contents[(repo, path.strip("/"), ref)] = list(entries)

    def __call__(self, args, body=None):
        import urllib.parse

        self.calls.append((list(args), body))
        if self.failing:
            raise github.GhError(*self.failing)
        first = args[0]
        if first == "user":
            return {}, {"login": "octo"}
        if first.startswith("notifications?"):
            query = dict(urllib.parse.parse_qsl(first.split("?", 1)[1]))
            since, page = query["since"], int(query.get("page", 1))
            assert query.get("participating") == "true"
            found = sorted((r for r in self.rows if r["updated_at"] >= since), key=lambda r: r["updated_at"], reverse=True)
            return {"x-poll-interval": self.poll}, found[(page - 1) * github.PAGE:page * github.PAGE]
        if first.startswith("repos/") and "/issues?" in first:
            path_part, qs = first.split("?", 1)
            repo = path_part[len("repos/"):-len("/issues")]
            query = dict(urllib.parse.parse_qsl(qs))
            since, page = query.get("since", ""), int(query.get("page", 1))
            found = sorted(
                (r for r in self.repo_issues.get(repo, ()) if r["updated_at"] >= since),
                key=lambda r: r["updated_at"],
                reverse=True,
            )
            return {}, found[(page - 1) * github.PAGE:page * github.PAGE]
        if first.startswith("repos/") and "/pulls/" in first and "/files" in first:
            path_part, _, qs = first.partition("?")
            query = dict(urllib.parse.parse_qsl(qs))
            rest = path_part[len("repos/"):]
            repo, tail = rest.split("/pulls/", 1)
            number = int(tail.split("/", 1)[0])
            if (repo, number) in self.files_failing:
                raise github.GhError(*self.files_failing[(repo, number)])
            found = self.pr_files.get((repo, number), [])
            if not isinstance(found, list):
                return {}, found
            per_page, page = int(query.get("per_page", 30)), int(query.get("page", 1))
            headers = {}
            if len(found) > page * per_page:
                headers["link"] = (f'<https://api.github.com/repositories/1/pulls/{number}/files?per_page={per_page}'
                                   f'&page={page + 1}>; rel="next"')
            return headers, list(found[(page - 1) * per_page:page * per_page])
        if first.startswith("repos/") and "/pulls/" in first and "/reviews" in first:
            path_part = first.split("?", 1)[0]
            rest = path_part[len("repos/"):]
            repo, tail = rest.split("/pulls/", 1)
            number = int(tail.split("/", 1)[0])
            return {}, list(self.pr_reviews.get((repo, number), ()))
        if first.startswith("repos/") and "/pulls/" in first and "/comments" in first:
            path_part = first.split("?", 1)[0]
            rest = path_part[len("repos/"):]
            repo, tail = rest.split("/pulls/", 1)
            number = int(tail.split("/", 1)[0])
            return {}, list(self.pr_review_comments.get((repo, number), ()))
        if first.startswith("repos/") and "/issues/" in first and "/comments" in first:
            path_part = first.split("?", 1)[0]
            rest = path_part[len("repos/"):]
            repo, tail = rest.split("/issues/", 1)
            number = int(tail.split("/", 1)[0])
            return {}, list(self.issue_comments.get((repo, number), ()))
        if first.startswith("repos/") and "/contents" in first:
            path_part, _, qs = first.partition("?")
            query = dict(urllib.parse.parse_qsl(qs))
            ref = query.get("ref", "")
            rest = path_part[len("repos/"):]
            repo, _, subpath = rest.partition("/contents")
            subpath = urllib.parse.unquote(subpath.lstrip("/"))
            if (repo, subpath, ref) in self.repo_contents:
                return {}, self.repo_contents[(repo, subpath, ref)]
            if (repo, subpath, "") in self.repo_contents:
                return {}, self.repo_contents[(repo, subpath, "")]
            raise github.GhError("gh.failed", f"HTTP 404: Not Found ({repo}/{subpath})")
        if first.startswith("search/code?"):
            return {}, {"items": list(self.search_code_items)}
        if first.startswith("search/issues?"):
            return {}, {"items": list(self.search_issue_items)}
        if first == "-X" and args[1] == "PATCH":
            self.read.append(args[2])
            return {}, None
        if first == "-X" and args[1] == "POST":
            self.comments.append((args[2], body))
            out = {"html_url": "https://github.com/acme/app/pull/7#issuecomment-1"}
            if self.comment_timestamp:
                out["created_at"] = self.comment_timestamp
                out["updated_at"] = self.comment_timestamp
            return {}, out
        if "/comments/" in first:
            return {}, {"user": {"login": "rev"}, "body": "Please also update the docs."}
        if first in self.subjects:
            return {}, dict(self.subjects[first])
        if "/pulls/" in first or "/issues/" in first:
            return {}, {"state": "open", "draft": False, "user": {"login": "dev"}, "body": "Fixes #3."}
        raise AssertionError(args)


class World:
    def __init__(self, wake="involved", repos=None, reply_policy="local", setup_gh=None):  # noqa: D107
        self.wake = wake
        self.repos = repos
        self.reply_policy = reply_policy
        self.setup_gh = setup_gh
        self.now_dt = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

    async def __aenter__(self):
        self.folder = tempfile.TemporaryDirectory()
        self.config = Path(self.folder.name) / "github.json"
        self.config.write_text(json.dumps({"identity": "default"}))
        self.gh = FakeGh()
        self.gh.notify(1, title="old", updated="2026-11-01T00:00:00Z")      # before it connects: never an event
        if self.setup_gh:
            self.setup_gh(self.gh)
        self.space = github.GitHubSpace(settings=github.Settings(self.config), wake=self.wake, repos=self.repos,
                                        reply_policy=self.reply_policy,
                                        poll=0.05, gh=self.gh, clock=lambda: self.now_dt)
        self.listening = asyncio.Event()
        self.task = asyncio.get_running_loop().create_task(self.space.serve("ws://127.0.0.1:0", self._ready))
        await asyncio.wait_for(self.listening.wait(), 10)
        self.agent = await Participant.connect(self.address, key=generate_key())
        await self.agent.join("member")
        self.events = []
        self.agent.on("event", self.events.append)
        await self.agent.subscribe()
        await self.until(lambda: self.space.online and self.space.settings.since)
        self.gh.poll = "0"
        return self

    def _ready(self, address):
        self.address = address
        self.listening.set()

    async def until(self, ready, seconds=10.0):
        for _ in range(int(seconds / 0.02)):
            if ready():
                return True
            await asyncio.sleep(0.02)
        raise AssertionError("it did not happen")

    def notifications(self):
        return [e for e in self.events if e["type"] == "github.notification"]

    async def arrived(self, count=1):
        await self.until(lambda: len(self.notifications()) >= count)
        return self.notifications()[count - 1]

    async def __aexit__(self, *exc):
        await self.agent.close()
        await self.space.space.close()
        await asyncio.wait_for(self.task, 10)
        self.folder.cleanup()


def run(coro):
    return asyncio.run(coro)


class Polls:
    """The space without a listener: `poll()` is one poll as run_notifications takes it, and
    gives the `github.notification` payloads it recorded."""

    def __init__(self, repos="acme/app", wake="pulls_and_issues"):
        self.gh = FakeGh()
        self.space = github.GitHubSpace(settings=github.Settings(None), wake=wake, repos=repos, gh=self.gh,
                                        clock=lambda: datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc))
        self.told = 0
        self.poll()  # the first poll only marks where it starts

    def poll(self) -> list[dict]:
        rows, _ = self.space._take()
        for row in rows:
            self.space._record(row)
        payloads = [e["data"] for e in self.space.space.store.read() if e["type"] == "github.notification"]
        new, self.told = payloads[self.told:], len(payloads)
        return new

    def files_calls(self) -> list[str]:
        return [args[0] for args, _ in self.gh.calls if "/files" in args[0]]


class Arriving(unittest.TestCase):
    def test_only_threads_changed_after_it_connected_arrive_once_each(self):
        async def go():
            async with World() as w:
                w.gh.notify(7, updated="2026-12-01T10:00:00Z")
                event = await w.arrived()
                data = event["data"]
                self.assertEqual((data["repo"], data["kind"], data["reason"], data["title"]),
                                 ("acme/app", "PullRequest", "review_requested", "Fix the parser"))
                self.assertEqual((data["chat"], data["url"]), ("repo:acme-app", "https://github.com/acme/app/pull/7"))
                self.assertTrue(data["message"].startswith("msg:"), "a turn started by others may act on it")
                self.assertEqual(event["source"], "outside")
                await asyncio.sleep(0.2)
                self.assertEqual(len(w.notifications()), 1, "the same update is told once")
                w.gh.notify(7, reason="mention", updated="2026-12-01T11:00:00Z")
                self.assertEqual((await w.arrived(2))["data"]["reason"], "mention")
                self.assertEqual(json.loads(w.config.read_text())["since"], "2026-12-01T11:00:00Z")
        run(go())

    def test_what_asks_the_owner_wakes_it_and_the_rest_is_recorded(self):
        async def go():
            async with World() as w:
                w.gh.notify(8, reason="subscribed", kind="Issue", updated="2026-12-01T10:00:00Z")
                w.gh.notify(9, reason="ci_activity", kind="CheckSuite", updated="2026-12-01T10:01:00Z",
                            title="CI workflow run failed for main branch")
                w.gh.notify(10, reason="ci_activity", kind="CheckSuite", updated="2026-12-01T10:02:00Z",
                            title="CI workflow run succeeded for main branch")
                first, second, third = await w.arrived(1), await w.arrived(2), await w.arrived(3)
                self.assertEqual([first["data"]["addressed"], second["data"]["addressed"], third["data"]["addressed"]],
                                 [False, True, False], "a failed run asks the owner; a passing one does not")
                self.assertEqual([second["data"]["failed"], third["data"]["failed"]], [True, False])
            for wake, addressed in (("all", True), ("off", False)):
                async with World(wake=wake) as w:
                    w.gh.notify(8, reason="subscribed", kind="Issue", updated="2026-12-01T10:00:00Z")
                    self.assertEqual((await w.arrived())["data"]["addressed"], addressed, wake)
        run(go())

    def test_gh_signed_out_says_so_and_it_comes_back(self):
        async def go():
            async with World() as w:
                w.gh.failing = ("gh.failed", "gh: Requires authentication (HTTP 401)")
                await w.until(lambda: not w.space.online)
                self.assertIn("gh auth login", w.space.reason)
                w.gh.failing = None
                w.gh.notify(7, updated="2026-12-01T10:00:00Z")
                await w.arrived()
                self.assertTrue(w.space.online)
        run(go())

    def test_wake_modes_filter_pulls_and_issues(self):
        async def go():
            expected = {
                "pulls": [True, False, False],
                "issues": [False, True, False],
                "pulls_and_issues": [True, True, False],
            }
            for wake, want in expected.items():
                async with World(wake=wake) as w:
                    w.gh.notify(11, reason="subscribed", kind="PullRequest", updated="2026-12-01T10:00:00Z")
                    w.gh.notify(12, reason="subscribed", kind="Issue", updated="2026-12-01T10:01:00Z")
                    w.gh.notify(13, reason="ci_activity", kind="CheckSuite", updated="2026-12-01T10:02:00Z",
                                title="CI failed")
                    got = [
                        (await w.arrived(1))["data"]["addressed"],
                        (await w.arrived(2))["data"]["addressed"],
                        (await w.arrived(3))["data"]["addressed"],
                    ]
                    self.assertEqual(got, want, wake)
        run(go())

    def test_watched_repositories_emit_new_issues_and_prs_without_replaying_past_or_duplicating_notifications(self):
        def seed_old(gh):
            gh.open_item("acme/app", 1, kind="Issue", title="Pre-existing bug", updated="2026-11-01T00:00:00Z")

        async def go():
            async with World(wake="involved", repos="acme/app, https://github.com/acme/lib.git",
                             setup_gh=seed_old) as w:
                self.assertEqual(w.space.repos, ("acme/app", "acme/lib"))
                await asyncio.sleep(0.15)
                self.assertEqual(w.notifications(), [], "pre-existing repo items must not replay on connect")

                # 1. Repo-watched PR and Issue arrive without any /notifications row.
                w.gh.open_item("acme/app", 42, kind="PullRequest", title="Stream parser",
                               updated="2026-12-01T10:00:00Z", author="alice", labels=("enhancement",), draft=True)
                w.gh.open_item("acme/lib", 9, kind="Issue", title="Crash on empty input",
                               updated="2026-12-01T10:01:00Z", author="bob", labels=("bug",))
                ev1, ev2 = await w.arrived(1), await w.arrived(2)
                by_kind = {e["data"]["kind"]: e["data"] for e in (ev1, ev2)}
                self.assertEqual(set(by_kind), {"PullRequest", "Issue"})
                pr = by_kind["PullRequest"]
                self.assertEqual((pr["repo"], pr["number"], pr["reason"], pr["author"], pr["draft"], pr["labels"]),
                                 ("acme/app", 42, "watched", "alice", True, ["enhancement"]))
                self.assertTrue(pr["addressed"])
                self.assertIn("#42", pr["text"])
                iss = by_kind["Issue"]
                self.assertEqual((iss["repo"], iss["number"], iss["reason"], iss["author"], iss["labels"]),
                                 ("acme/lib", 9, "watched", "bob", ["bug"]))
                self.assertTrue(iss["addressed"])

                # mark_read on a repo-only item (no notification thread) succeeds cleanly without PATCH.
                mr = await w.agent.act("github.mark_read", pr["message"])
                self.assertIs(mr.end, End.DONE)
                self.assertEqual(w.gh.read, [])

                # 2. Same PR update in BOTH /notifications and repos/{repo}/issues emits ONCE (deduped).
                w.gh.notify(77, reason="review_requested", kind="PullRequest", title="Refactor auth",
                            updated="2026-12-01T10:05:00Z", repo="acme/app")
                w.gh.open_item("acme/app", 77, kind="PullRequest", title="Refactor auth",
                               updated="2026-12-01T10:05:00Z", author="carol")
                ev3 = await w.arrived(3)
                await asyncio.sleep(0.2)
                self.assertEqual(len(w.notifications()), 3, "same update across notifications and repo watch emits once")
                self.assertEqual((ev3["data"]["reason"], ev3["data"]["number"]), ("review_requested", 77))
                # Notification-backed item marks the GitHub notification thread read.
                self.assertIs((await w.agent.act("github.mark_read", ev3["data"]["message"])).end, End.DONE)
                self.assertEqual(w.gh.read, ["notifications/threads/77"])

                # 3. Anti-self-echo: github.comment bumps updated_at on repo watch; own comment must not re-emit.
                w.gh.comment_timestamp = "2026-12-01T10:10:00Z"
                commented = await w.agent.act("github.comment", pr["message"], {"text": "Looks good!"})
                self.assertIs(commented.end, End.DONE)
                w.gh.open_item("acme/app", 42, kind="PullRequest", title="Stream parser",
                               updated="2026-12-01T10:10:00Z", author="alice")
                await asyncio.sleep(0.2)
                self.assertEqual(len(w.notifications()), 3, "own github.comment update must not echo back")
                # A later external update still arrives.
                w.gh.open_item("acme/app", 42, kind="PullRequest", title="Stream parser",
                               updated="2026-12-01T10:12:00Z", author="alice")
                ev4 = await w.arrived(4)
                self.assertEqual(ev4["data"]["number"], 42)
                saved = json.loads(w.config.read_text())
                self.assertEqual(saved["repo_since"]["acme/app"], "2026-12-01T10:12:00Z")
        run(go())

    def test_watched_repositories_include_bounded_body_and_enrich_matching_notifications(self):
        async def go():
            async with World(wake="involved", repos="acme/app") as w:
                long_body = "Fixes #40. " + ("x" * 2500)
                w.gh.open_item(
                    "acme/app", 81, kind="PullRequest", title="Long PR body",
                    updated="2026-12-01T10:00:00Z", author="alice", body=long_body, labels=("agent",),
                )
                w.gh.open_item(
                    "acme/app", 82, kind="Issue", title="Empty body issue",
                    updated="2026-12-01T10:01:00Z", author="bob", body="   \n  ",
                )
                ev1, ev2 = await w.arrived(1), await w.arrived(2)
                by_num = {e["data"]["number"]: e["data"] for e in (ev1, ev2)}
                self.assertEqual(set(by_num), {81, 82})

                pr_data = by_num[81]
                self.assertTrue(pr_data["body"].startswith("Fixes #40. "))
                self.assertEqual(len(pr_data["body"]), github.BODY_PREVIEW_CHARS)
                self.assertNotIn("Fixes #40.", pr_data["text"])
                self.assertNotIn("body", by_num[82])

                # github.read still returns up to full TEXT_CHARS (4000).
                read_out = await w.agent.act("github.read", pr_data["message"])
                self.assertIs(read_out.end, End.DONE)
                self.assertEqual(len(read_out.result["body"]), len(long_body))

                # Simultaneous /notifications + repos/{repo}/issues update in one poll emits once,
                # preserves notification reason/thread, and merges watched metadata from the listing
                # plus the pull request's one changed-files call.
                calls_before = len(w.gh.calls)
                w.gh.notify(
                    88, reason="review_requested", kind="PullRequest", title="Stacked follow-up",
                    updated="2026-12-01T10:05:00Z", repo="acme/app",
                )
                w.gh.open_item(
                    "acme/app", 88, kind="PullRequest", title="Stacked follow-up",
                    updated="2026-12-01T10:05:00Z", author="carol", draft=True,
                    labels=("ui",), body="Stacked on #87.",
                )
                ev3 = await w.arrived(3)
                await asyncio.sleep(0.2)
                self.assertEqual(len(w.notifications()), 3)
                d3 = ev3["data"]
                self.assertEqual(
                    (d3["number"], d3["reason"], d3["author"], d3["draft"], d3["labels"], d3["body"]),
                    (88, "review_requested", "carol", True, ["ui"], "Stacked on #87."),
                )
                new_calls = [c[0][0] for c in w.gh.calls[calls_before:]]
                self.assertEqual([q for q in new_calls if "/pulls/88" in q or "/issues/88" in q],
                                 [f"repos/acme/app/pulls/88/files?per_page={github.EVENT_FILES_MAX}"], new_calls)

                mr = await w.agent.act("github.mark_read", d3["message"])
                self.assertIs(mr.end, End.DONE)
                self.assertEqual(w.gh.read, ["notifications/threads/88"])
        run(go())

    def test_repos_read_from_config_json_when_omitted(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = Path(folder) / "github.json"
            cfg.write_text(json.dumps({"identity": "default", "repos": "acme/app"}), encoding="utf-8")
            space = github.GitHubSpace(settings=github.Settings(cfg), gh=FakeGh())
            self.assertEqual(space.repos, ("acme/app",))


class ChangedFiles(unittest.TestCase):
    FILES_CALL = f"files?per_page={github.EVENT_FILES_MAX}"

    def test_a_watched_pull_request_carries_its_changed_paths_and_an_issue_makes_no_files_call(self):
        async def go():
            async with World(wake="pulls_and_issues", repos="acme/app") as w:
                w.gh.open_item("acme/app", 42, kind="PullRequest", title="Stream parser",
                               updated="2026-12-01T10:00:00Z", author="alice",
                               files=[{"filename": "src/parser.py", "additions": 1200, "deletions": 300},
                                      {"filename": "tests/test_parser.py", "additions": 40, "deletions": 0}])
                w.gh.open_item("acme/app", 43, kind="Issue", title="Crash on empty input",
                               updated="2026-12-01T10:01:00Z", author="bob")
                by_num = {e["data"]["number"]: e["data"] for e in (await w.arrived(1), await w.arrived(2))}
                pr, issue = by_num[42], by_num[43]
                self.assertEqual(pr["files"], ["src/parser.py", "tests/test_parser.py"])
                self.assertNotIn("files_truncated", pr)
                for key in ("additions", "deletions"):
                    self.assertNotIn(key, pr, "line counts are not on the event")
                self.assertNotIn("files", issue)
                queried = [args[0] for args, _ in w.gh.calls]
                self.assertEqual([q for q in queried if "/files" in q], [f"repos/acme/app/pulls/42/{self.FILES_CALL}"])
                self.assertFalse(any("/issues/43" in q or "/pulls/43" in q for q in queried), queried)
        run(go())

    def test_a_failing_files_call_still_tells_the_update_without_files(self):
        p = Polls()
        p.gh.open_item("acme/app", 51, title="Not JSON", updated="2026-12-01T10:00:00Z", files=[{"filename": "a.py"}])
        p.gh.pr_files[("acme/app", 51)] = "<html>unicorn</html>"
        p.gh.open_item("acme/app", 52, title="Gone", updated="2026-12-01T10:01:00Z", files=[{"filename": "b.py"}])
        p.gh.files_failing[("acme/app", 52)] = ("gh.failed", "gh: Not Found (HTTP 404)")
        p.gh.open_item("acme/app", 53, title="After it", updated="2026-12-01T10:02:00Z", files=[{"filename": "c.py"}])
        told = p.poll()
        self.assertEqual([e["number"] for e in told], [51, 52, 53], "no update is dropped")
        self.assertEqual([e.get("files") for e in told], [None, None, None])
        self.assertEqual(p.files_calls(), [f"repos/acme/app/pulls/51/{self.FILES_CALL}",
                                           f"repos/acme/app/pulls/52/{self.FILES_CALL}"],
                         "a failed call ends this poll's files calls")
        p.gh.open_item("acme/app", 53, title="After it", updated="2026-12-01T10:05:00Z", files=[{"filename": "c.py"}])
        self.assertEqual([e.get("files") for e in p.poll()], [["c.py"]], "the next poll calls again")

    def test_changed_paths_are_bounded_and_files_calls_are_capped_per_poll(self):
        p = Polls()
        many = [{"filename": f"src/m{i:03d}.py"} for i in range(github.EVENT_FILES_MAX + 30)]
        p.gh.open_item("acme/app", 60, title="Wide rename", updated="2026-12-01T10:00:00Z", files=many)
        p.gh.open_item("acme/app", 61, title="Odd paths", updated="2026-12-01T10:01:00Z")
        p.gh.pr_files[("acme/app", 61)] = [{"filename": "docs/a\x00b\x1b\x7f.md\n"},
                                           {"filename": "src/" + "x" * 400 + ".py"},
                                           {"filename": "\t"}, {"path": "no-filename.py"}, "not-a-dict.py"]
        wide, odd = p.poll()
        self.assertEqual(wide["files"], [f["filename"] for f in many[:github.EVENT_FILES_MAX]])
        self.assertIs(wide["files_truncated"], True)
        self.assertEqual((odd["files"], odd["files_truncated"]), (["docs/ab.md"], True))

        burst = github.FILES_CALLS_PER_POLL + 3
        for n in range(burst):
            p.gh.open_item("acme/app", 100 + n, title=f"Change {n}", updated=f"2026-12-01T11:{n:02d}:00Z",
                           files=[{"filename": f"src/f{n}.py"}])
        calls_before = len(p.files_calls())
        told = p.poll()
        self.assertEqual([e["number"] for e in told], [100 + n for n in range(burst)], "past the cap they still arrive")
        self.assertEqual(len(p.files_calls()) - calls_before, github.FILES_CALLS_PER_POLL)
        self.assertEqual([e.get("files") for e in told],
                         [[f"src/f{n}.py"] for n in range(github.FILES_CALLS_PER_POLL)] + [None] * 3)
        p.gh.open_item("acme/app", 112, title="Change 12", updated="2026-12-01T12:00:00Z",
                       files=[{"filename": "src/f12.py"}])
        self.assertEqual([e.get("files") for e in p.poll()], [["src/f12.py"]], "each poll has its own budget")

    def test_a_watched_pull_request_notification_carries_files_from_one_shared_call(self):
        p = Polls()
        p.gh.notify(88, reason="review_requested", title="Stacked follow-up", updated="2026-12-01T10:05:00Z")
        p.gh.open_item("acme/app", 88, title="Stacked follow-up", updated="2026-12-01T10:05:00Z", author="carol",
                       files=[{"filename": "src/auth.py"}])
        p.gh.notify(90, reason="mention", title="Elsewhere", updated="2026-12-01T10:06:00Z", repo="other/lib")
        told = p.poll()
        self.assertEqual([(e["repo"], e["number"], e["reason"]) for e in told],
                         [("acme/app", 88, "review_requested"), ("other/lib", 90, "mention")])
        self.assertEqual((told[0]["author"], told[0]["files"]), ("carol", ["src/auth.py"]))
        self.assertNotIn("files", told[1], "a pull request outside watched repositories makes no files call")
        self.assertEqual(p.files_calls(), [f"repos/acme/app/pulls/88/{self.FILES_CALL}"])

        # A notification and a later repository update of the same pull request in one poll: both
        # are told, and both carry the paths of the one call.
        p.gh.notify(88, reason="mention", title="Stacked follow-up", updated="2026-12-01T10:10:00Z")
        p.gh.open_item("acme/app", 88, title="Stacked follow-up", updated="2026-12-01T10:12:00Z", author="carol",
                       files=[{"filename": "src/auth.py"}, {"filename": "src/session.py"}])
        told = p.poll()
        self.assertEqual([(e["reason"], e["files"]) for e in told],
                         [("mention", ["src/auth.py", "src/session.py"]),
                          ("watched", ["src/auth.py", "src/session.py"])])
        self.assertEqual(len(p.files_calls()), 2)


class Acting(unittest.TestCase):
    def test_read_mark_read_and_comment(self):
        async def go():
            async with World() as w:
                w.gh.notify(7, updated="2026-12-01T10:00:00Z")
                message = (await w.arrived())["data"]["message"]
                out = await w.agent.act("github.read", message)
                self.assertIs(out.end, End.DONE)
                self.assertEqual((out.result["state"], out.result["author"], out.result["body"]), ("open", "dev", "Fixes #3."))
                self.assertEqual(out.result["latest_comment"], {"author": "rev", "body": "Please also update the docs."})
                self.assertIs((await w.agent.act("github.mark_read", message)).end, End.DONE)
                self.assertEqual(w.gh.read, ["notifications/threads/7"])
                out = await w.agent.act("github.comment", message, {"text": "Updated the docs."})
                self.assertIs(out.end, End.DONE)
                self.assertEqual(w.gh.comments, [("repos/acme/app/issues/7/comments", {"body": "Updated the docs."})])
                await w.until(lambda: any(e["type"] == "github.commented" for e in w.events))
                own = next(e for e in w.events if e["type"] == "github.commented")
                self.assertTrue(own["source"].startswith("presence/"))
        run(go())

    def test_each_failure_is_one_outcome(self):
        async def go():
            async with World() as w:
                w.gh.notify(9, reason="ci_activity", kind="CheckSuite", updated="2026-12-01T10:00:00Z")
                check = (await w.arrived())["data"]["message"]
                out = await w.agent.act("github.comment", check, {"text": "?"})
                self.assertEqual((out.end, out.reason.code), (End.REFUSED, "github.not_commentable"))
                out = await w.agent.act("github.read", "msg:gh-404-x")
                self.assertEqual((out.end, out.reason.code), (End.REFUSED, "github.unknown_thread"))
                w.gh.notify(7, updated="2026-12-01T10:05:00Z")
                pull = (await w.arrived(2))["data"]["message"]
                w.gh.failing = ("gh.timeout", "gh did not answer within 30 s")
                out = await w.agent.act("github.comment", pull, {"text": "x"})
                self.assertEqual((out.end, out.reason.code), (End.UNKNOWN, "gh.timeout"))
                self.assertEqual(out.unconfirmed, ["posted"])
                w.gh.failing = ("gh.failed", "gh: Resource not accessible by integration (HTTP 403)")
                out = await w.agent.act("github.comment", pull, {"text": "x"})
                self.assertEqual((out.end, out.reason.code), (End.FAILED, "gh.failed"))
        run(go())

    def test_read_returns_pr_files_patches_and_recent_issue_comments(self):
        async def go():
            async with World(wake="pulls_and_issues", repos="acme/app") as w:
                long_patch = "@@ -1,2 +1,200 @@\n" + ("+line\n" * 600)
                w.gh.open_item(
                    "acme/app", 55, kind="PullRequest", title="Harden parser",
                    updated="2026-12-01T10:00:00Z", author="alice", body="Fixes edge cases.",
                    labels=("security", "parser"), base="main", head="fix/parser",
                    files=[
                        {"filename": "src/parser.py", "status": "modified", "additions": 10, "deletions": 2,
                         "patch": long_patch},
                        {"filename": "tests/test_parser.py", "status": "added", "additions": 20, "deletions": 0,
                         "patch": "@@ -0,0 +1,2 @@\n+def test_ok(): pass"},
                    ],
                    comments=[
                        {"user": {"login": "bob"}, "body": "First note", "created_at": "2026-12-01T09:50:00Z"},
                        {"user": {"login": "carol"}, "body": "Second note", "created_at": "2026-12-01T09:55:00Z"},
                    ],
                )
                w.gh.open_item(
                    "acme/app", 56, kind="Issue", title="Memory leak on idle",
                    updated="2026-12-01T10:01:00Z", author="dave", body="Repro steps.",
                    labels=("bug",),
                    comments=[
                        {"user": {"login": f"u{i}"}, "body": f"comment {i}", "created_at": f"2026-12-01T09:{i:02d}:00Z"}
                        for i in range(15)
                    ],
                )
                ev1, ev2 = await w.arrived(1), await w.arrived(2)
                msgs = {e["data"]["kind"]: e["data"]["message"] for e in (ev1, ev2)}

                pr_out = await w.agent.act("github.read", msgs["PullRequest"])
                self.assertIs(pr_out.end, End.DONE)
                res = pr_out.result
                self.assertEqual((res["number"], res["base"], res["head"], res["labels"]),
                                 (55, "main", "fix/parser", ["security", "parser"]))
                self.assertEqual(len(res["files"]), 2)
                self.assertEqual(res["files"][0]["filename"], "src/parser.py")
                self.assertTrue(res["files"][0].get("patch_truncated"))
                self.assertEqual(len(res["files"][0]["patch"]), github.PATCH_CHARS)
                self.assertEqual(res["files"][1]["filename"], "tests/test_parser.py")
                self.assertEqual(len(res["comments"]), 2)
                self.assertEqual(res["latest_comment"], {"author": "carol", "body": "Second note"})

                iss_out = await w.agent.act("github.read", msgs["Issue"])
                self.assertIs(iss_out.end, End.DONE)
                ires = iss_out.result
                self.assertEqual((ires["number"], ires["labels"]), (56, ["bug"]))
                self.assertNotIn("files", ires)
                self.assertEqual(len(ires["comments"]), github.COMMENTS_MAX)
                self.assertEqual(ires["comments"][0]["body"], "comment 5")
                self.assertEqual(ires["comments"][-1]["body"], "comment 14")
                self.assertEqual(ires["latest_comment"], {"author": "u14", "body": "comment 14"})
        run(go())


class Bursts(unittest.TestCase):
    def test_a_burst_beyond_one_page_arrives_whole(self):
        async def go():
            async with World(wake="off") as w:
                for i in range(github.PAGE * 2 + 5):
                    w.gh.notify(100 + i, reason="subscribed", updated=f"2026-12-01T10:{i // 60:02d}:{i % 60:02d}Z")
                await w.until(lambda: len(w.notifications()) == github.PAGE * 2 + 5)
                self.assertEqual(len({e["data"]["message"] for e in w.notifications()}), github.PAGE * 2 + 5)
        run(go())


class Names(unittest.TestCase):
    def test_a_repository_chat_is_a_valid_name_even_when_long(self):
        import re

        for repo in ("acme/app", "some-org/my.repo_name", "a-very-long-organization-name/an-even-longer-repository-name.js"):
            chat = github.chat_of(repo)
            name = f"place-github-{chat.replace(':', '-')}"
            self.assertRegex(name, r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$", repo)
        self.assertNotEqual(github.chat_of("a/" + "x" * 40), github.chat_of("b/" + "x" * 40))
        self.assertIsNotNone(re)


class Pages(unittest.TestCase):
    def test_api_addresses_become_pages(self):
        self.assertEqual(github.html_url("https://api.github.com/repos/a/b/pulls/3", "https://github.com/a/b"),
                         "https://github.com/a/b/pull/3")
        self.assertEqual(github.html_url("https://api.github.com/repos/a/b/issues/4", "https://github.com/a/b"),
                         "https://github.com/a/b/issues/4")
        self.assertEqual(github.html_url(None, "https://github.com/a/b"), "https://github.com/a/b")


class RepliesAndContext(unittest.TestCase):
    def test_run_gh_injects_harness_github_token_into_gh_token(self):
        captured = {}

        def fake_run(command, **kwargs):
            captured["env"] = kwargs.get("env") or {}
            return mock.Mock(returncode=0, stdout="HTTP/1.1 200 OK\r\n\r\n{\"login\": \"bot-acct\"}", stderr="")

        with mock.patch("shutil.which", return_value="/usr/bin/gh"), \
             mock.patch("subprocess.run", side_effect=fake_run), \
             mock.patch.dict(os.environ, {"HARNESS_GITHUB_TOKEN": "ghp_secret_bot"}, clear=False):
            _, data = github.run_gh(["user"])
        self.assertEqual(data, {"login": "bot-acct"})
        self.assertEqual(captured["env"].get("GH_TOKEN"), "ghp_secret_bot")

    def test_empty_reply_policy_normalizes_to_config_or_local(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = Path(folder) / "github.json"
            cfg.write_text(json.dumps({"identity": "default", "reply_policy": "approve"}), encoding="utf-8")
            space_cfg = github.GitHubSpace(settings=github.Settings(cfg), reply_policy="", gh=FakeGh())
            self.assertEqual(space_cfg.reply_policy, "approve")
            self.assertEqual(space_cfg.space.vocabulary["verbs"]["github.reply"]["effect"], "send")

            cfg2 = Path(folder) / "github2.json"
            cfg2.write_text(json.dumps({"identity": "default"}), encoding="utf-8")
            space_default = github.GitHubSpace(settings=github.Settings(cfg2), reply_policy="", gh=FakeGh())
            self.assertEqual(space_default.reply_policy, "local")

    def test_author_type_and_pr_reviews_and_inline_review_comments(self):
        async def go():
            async with World(wake="pulls_and_issues", repos="acme/app") as w:
                w.gh.open_item(
                    "acme/app", 60, kind="PullRequest", title="Automated dependency bump",
                    updated="2026-12-01T10:00:00Z", author="dependabot[bot]", author_type="",
                    reviews=[
                        {"user": {"login": "alice", "type": "User"}, "state": "CHANGES_REQUESTED",
                         "body": "Please pin minor version.", "submitted_at": "2026-12-01T10:01:00Z"},
                        {"user": {"login": "ci[bot]", "type": "Bot"}, "state": "COMMENTED", "body": ""},
                    ],
                    review_comments=[
                        {"user": {"login": "bob", "type": "User"}, "path": "pyproject.toml", "line": 42,
                         "body": "Keep >=3.11", "created_at": "2026-12-01T10:02:00Z"},
                    ],
                    comments=[
                        {"user": {"login": "codecov[bot]", "type": "Bot"}, "body": "Coverage 92%",
                         "created_at": "2026-12-01T10:03:00Z"},
                    ],
                )
                ev = await w.arrived(1)
                self.assertEqual((ev["data"]["author"], ev["data"]["author_type"]), ("dependabot[bot]", "Bot"))

                out = await w.agent.act("github.read", ev["data"]["message"])
                self.assertIs(out.end, End.DONE)
                res = out.result
                self.assertEqual(res["author_type"], "Bot")
                self.assertEqual(res["comments"][0]["author_type"], "Bot")
                self.assertEqual(len(res["reviews"]), 1)
                self.assertEqual((res["reviews"][0]["author"], res["reviews"][0]["state"]),
                                 ("alice", "CHANGES_REQUESTED"))
                self.assertEqual(len(res["review_comments"]), 1)
                self.assertEqual((res["review_comments"][0]["path"], res["review_comments"][0]["line"]),
                                 ("pyproject.toml", 42))
        run(go())

    def test_tree_file_and_scoped_search_verbs(self):
        async def go():
            async with World(wake="pulls_and_issues", repos="acme/app") as w:
                w.gh.set_dir("acme/app", "", [
                    {"name": "src", "path": "src", "type": "dir", "size": 0},
                    {"name": "README.md", "path": "README.md", "type": "file", "size": 120},
                ])
                w.gh.set_file("acme/app", "src/parser.py", "line1\nline2\nline3\nline4\n", ref="feat/tests")
                w.gh.set_dir("acme/app", "src", [
                    {"name": "parser.py", "path": "src/parser.py", "type": "file", "size": 24},
                ])
                w.gh.search_code_items = [
                    {"path": "src/parser.py", "html_url": "https://github.com/acme/app/blob/main/src/parser.py"},
                ]
                w.gh.search_issue_items = [
                    {"number": 12, "state": "open", "title": "Parser crash",
                     "html_url": "https://github.com/acme/app/issues/12"},
                ]
                w.gh.open_item("acme/app", 70, kind="Issue", title="How does parser work?",
                               updated="2026-12-01T10:00:00Z", author="alice")
                msg = (await w.arrived(1))["data"]["message"]

                tree = await w.agent.act("github.tree", msg, {})
                self.assertIs(tree.end, End.DONE)
                self.assertEqual([e["path"] for e in tree.result["entries"]], ["src", "README.md"])

                sliced = await w.agent.act("github.file", msg, {"path": "src/parser.py", "ref": "feat/tests",
                                                                "start_line": 2, "end_line": 3})
                self.assertIs(sliced.end, End.DONE)
                self.assertEqual(sliced.result["content"], "line2\nline3")
                self.assertEqual(sliced.result["total_lines"], 4)

                is_dir = await w.agent.act("github.file", msg, {"path": "src"})
                self.assertEqual((is_dir.end, is_dir.reason.code), (End.REFUSED, "github.is_directory"))

                trav = await w.agent.act("github.file", msg, {"path": "../secret.txt"})
                self.assertEqual((trav.end, trav.reason.code), (End.REFUSED, "github.invalid_path"))

                bad_range = await w.agent.act("github.file", msg, {"path": "src/parser.py", "start_line": 4, "end_line": 2})
                self.assertEqual((bad_range.end, bad_range.reason.code), (End.REFUSED, "github.invalid_range"))

                # Prompt-injected repo:/org: qualifiers are stripped and scoped strictly to thread['repo'].
                code_search = await w.agent.act("github.search", msg, {"query": "parse repo:evil/secret org:other"})
                self.assertIs(code_search.end, End.DONE)
                self.assertEqual(code_search.result["items"][0]["path"], "src/parser.py")
                last_search_q = [c[0][0] for c in w.gh.calls if c[0][0].startswith("search/code?")][-1]
                self.assertIn("repo%3Aacme%2Fapp", last_search_q)
                self.assertNotIn("evil", last_search_q)

                empty_q = await w.agent.act("github.search", msg, {"query": "repo:evil/secret"})
                self.assertEqual((empty_q.end, empty_q.reason.code), (End.REFUSED, "github.empty_query"))

                iss_search = await w.agent.act("github.search", msg, {"query": "crash", "kind": "issues"})
                self.assertIs(iss_search.end, End.DONE)
                self.assertEqual((iss_search.result["items"][0]["number"], iss_search.result["items"][0]["kind"]),
                                 (12, "Issue"))
        run(go())

    def test_reply_policy_modes_watched_scope_and_anti_loop_caps(self):
        async def go():
            # 1. local mode refuses github.reply with github.replies_disabled.
            async with World(wake="pulls_and_issues", repos="acme/app", reply_policy="local") as w:
                self.assertEqual(w.space.space.vocabulary["verbs"]["github.reply"]["effect"], "send")
                w.gh.open_item("acme/app", 10, kind="Issue", title="Bug", updated="2026-12-01T10:00:00Z")
                msg = (await w.arrived(1))["data"]["message"]
                out = await w.agent.act("github.reply", msg, {"text": "Fixed"})
                self.assertEqual((out.end, out.reason.code), (End.REFUSED, "github.replies_disabled"))

            # 2. approve and auto modes both keep effect="send"; auto scopes to watched repos and caps bursts.
            self.assertEqual(github.build_vocabulary("approve")["verbs"]["github.reply"]["effect"], "send")
            async with World(wake="pulls_and_issues", repos="acme/app", reply_policy="auto") as w:
                self.assertEqual(w.space.space.vocabulary["verbs"]["github.reply"]["effect"], "send")

                # Unwatched repo notification -> refused.
                w.gh.notify(99, reason="mention", kind="Issue", title="Other repo",
                            updated="2026-12-01T10:00:00Z", repo="other/repo")
                unwatched_msg = (await w.arrived(1))["data"]["message"]
                ref = await w.agent.act("github.reply", unwatched_msg, {"text": "Should not post"})
                self.assertEqual((ref.end, ref.reason.code), (End.REFUSED, "github.unwatched_repo"))

                # Watched repo issue -> succeeds, duplicate on same update refused, burst capped at 3/hour.
                w.gh.open_item("acme/app", 20, kind="Issue", title="Question", updated="2026-12-01T10:01:00Z")
                m1 = (await w.arrived(2))["data"]["message"]
                w.gh.comment_timestamp = "2026-12-01T10:01:30Z"
                r1 = await w.agent.act("github.reply", m1, {"text": "Answer 1"})
                self.assertIs(r1.end, End.DONE)

                # Same thread update cannot be replied to twice.
                dup = await w.agent.act("github.reply", m1, {"text": "Duplicate"})
                self.assertEqual((dup.end, dup.reason.code), (End.REFUSED, "github.already_replied"))

                # Own comment timestamp does not self-echo.
                w.gh.open_item("acme/app", 20, kind="Issue", title="Question", updated="2026-12-01T10:01:30Z")
                await asyncio.sleep(0.15)
                self.assertEqual(len(w.notifications()), 2)

                # Two more external updates succeed (total 3 within 1 hour), 4th hits rate limit.
                for idx, ts in enumerate(("2026-12-01T10:05:00Z", "2026-12-01T10:10:00Z", "2026-12-01T10:15:00Z"), start=2):
                    w.now_dt = w.now_dt + timedelta(minutes=5)
                    w.gh.open_item("acme/app", 20, kind="Issue", title="Question", updated=ts)
                    mi = (await w.arrived(idx + 1))["data"]["message"]
                    w.gh.comment_timestamp = ts
                    res = await w.agent.act("github.reply", mi, {"text": f"Answer {idx}"})
                    if idx <= github.REPLY_BURST_MAX:
                        self.assertIs(res.end, End.DONE)
                    else:
                        self.assertEqual((res.end, res.reason.code), (End.REFUSED, "github.rate_limited"))
        run(go())

    def test_restart_does_not_replay_boundary_notifications_or_watched_repo_items_and_persists_reply_guard(self):
        async def go():
            with tempfile.TemporaryDirectory() as folder:
                cfg = Path(folder) / "github.json"
                cfg.write_text(json.dumps({"identity": "default"}), encoding="utf-8")
                gh = FakeGh()
                gh.poll = "0"
                now_dt = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

                async def run_session(expect_initial: int = 0):
                    space = github.GitHubSpace(
                        settings=github.Settings(cfg),
                        wake="pulls_and_issues",
                        repos="acme/app",
                        reply_policy="auto",
                        poll=0.05,
                        gh=gh,
                        clock=lambda: now_dt,
                    )
                    ready = asyncio.Event()
                    holder: dict[str, str] = {}

                    def on_ready(addr: str) -> None:
                        holder["addr"] = addr
                        ready.set()

                    task = asyncio.get_running_loop().create_task(space.serve("ws://127.0.0.1:0", on_ready))
                    await asyncio.wait_for(ready.wait(), 10)
                    agent = await Participant.connect(holder["addr"], key=generate_key())
                    await agent.join("member")
                    events: list[dict] = []
                    agent.on("event", events.append)
                    await agent.subscribe()
                    for _ in range(200):
                        if space.online and space.settings.since:
                            break
                        await asyncio.sleep(0.02)
                    return space, agent, task, events

                # Session 1: emit one notification and one watched-repo PR, reply once, then stop.
                s1, a1, t1, e1 = await run_session()
                try:
                    gh.notify(5, reason="mention", kind="Issue", title="Ping", updated="2026-12-01T10:00:00Z", repo="other/lib")
                    gh.open_item("acme/app", 30, kind="PullRequest", title="Feat X", updated="2026-12-01T10:01:00Z", author="alice")
                    for _ in range(200):
                        if len([e for e in e1 if e["type"] == "github.notification"]) >= 2:
                            break
                        await asyncio.sleep(0.02)
                    notifs1 = [e for e in e1 if e["type"] == "github.notification"]
                    self.assertEqual(len(notifs1), 2)
                    pr_msg = next(e["data"]["message"] for e in notifs1 if e["data"]["repo"] == "acme/app")
                    gh.comment_timestamp = "2026-12-01T10:01:30Z"
                    replied = await a1.act("github.reply", pr_msg, {"text": "Looks good"})
                    self.assertIs(replied.end, End.DONE)
                finally:
                    await a1.close()
                    await s1.space.close()
                    await asyncio.wait_for(t1, 10)

                saved = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertIn("seen", saved)
                self.assertIn("seen_subjects", saved)
                self.assertIn("replied_updated", saved)

                # Session 2 (restart with same github.json): boundary items must NOT replay, new item arrives.
                s2, a2, t2, e2 = await run_session()
                try:
                    await asyncio.sleep(0.2)
                    self.assertEqual([e for e in e2 if e["type"] == "github.notification"], [],
                                     "restart must not replay items at saved boundary timestamps")
                    # Re-checking persisted reply guard directly on the restarted space.
                    api_30 = "https://api.github.com/repos/acme/app/pulls/30"
                    self.assertEqual(s2._replied_updated.get(api_30), "2026-12-01T10:01:00Z")

                    # A genuinely newer update after restart still arrives.
                    gh.open_item("acme/app", 31, kind="PullRequest", title="Feat Y", updated="2026-12-01T10:05:00Z", author="bob")
                    for _ in range(200):
                        if [e for e in e2 if e["type"] == "github.notification"]:
                            break
                        await asyncio.sleep(0.02)
                    notifs2 = [e for e in e2 if e["type"] == "github.notification"]
                    self.assertEqual(len(notifs2), 1)
                    self.assertEqual(notifs2[0]["data"]["number"], 31)
                finally:
                    await a2.close()
                    await s2.space.close()
                    await asyncio.wait_for(t2, 10)

                # Session 3 (legacy github.json upgrade without seen/seen_subjects): boundary item does not replay.
                cfg.write_text(json.dumps({
                    "identity": "default",
                    "repos": "acme/app",
                    "since": "2026-12-01T10:00:00Z",
                    "repo_since": {"acme/app": "2026-12-01T10:05:00Z"},
                }), encoding="utf-8")
                s3, a3, t3, e3 = await run_session()
                try:
                    await asyncio.sleep(0.2)
                    self.assertEqual([e for e in e3 if e["type"] == "github.notification"], [],
                                     "legacy upgrade must not replay items at <= since / repo_since")
                    gh.open_item("acme/app", 32, kind="PullRequest", title="Feat Z", updated="2026-12-01T10:06:00Z", author="carol")
                    for _ in range(200):
                        if [e for e in e3 if e["type"] == "github.notification"]:
                            break
                        await asyncio.sleep(0.02)
                    notifs3 = [e for e in e3 if e["type"] == "github.notification"]
                    self.assertEqual([e["data"]["number"] for e in notifs3], [32])
                finally:
                    await a3.close()
                    await s3.space.close()
                    await asyncio.wait_for(t3, 10)
        run(go())

    def test_self_authored_watched_items_skip_own_updates_and_emit_external_comments_or_reviews(self):
        async def go():
            async with World(wake="pulls_and_issues", repos="acme/app") as w:
                # 1. Self-authored PR at exact creation timestamp -> skipped.
                w.gh.open_item(
                    "acme/app", 70, kind="PullRequest", title="My own PR",
                    created="2026-12-01T10:00:00Z", updated="2026-12-01T10:00:00Z", author="octo",
                )
                # 2. Self-authored PR whose updated_at bumped (e.g. own push/edit/body update, 0 external comments/reviews) -> skipped.
                w.gh.open_item(
                    "acme/app", 71, kind="PullRequest", title="My pushed PR",
                    created="2026-12-01T10:00:00Z", updated="2026-12-01T10:00:05Z", author="octo",
                    comments=[{"user": {"login": "octo", "type": "User"}, "body": "self note", "created_at": "2026-12-01T10:00:04Z"}],
                )
                await asyncio.sleep(0.2)
                self.assertEqual(w.notifications(), [], "own PR create/push/self-comment must not emit")

                # 3. External human review on self-authored PR -> emits with reason='author' and actor metadata.
                w.gh.open_item(
                    "acme/app", 71, kind="PullRequest", title="My pushed PR",
                    created="2026-12-01T10:00:00Z", updated="2026-12-01T10:02:00Z", author="octo",
                    reviews=[{
                        "user": {"login": "alice", "type": "User"},
                        "state": "CHANGES_REQUESTED",
                        "body": "Please add a unit test.",
                        "submitted_at": "2026-12-01T10:02:00Z",
                    }],
                )
                ev1 = await w.arrived(1)
                d1 = ev1["data"]
                self.assertEqual(
                    (d1["number"], d1["reason"], d1["author"], d1["actor"], d1["actor_type"]),
                    (71, "author", "octo", "alice", "User"),
                )
                self.assertTrue(d1["addressed"])

                # 4. External bot comment on self-authored PR -> emits with actor_type='Bot' so BT can absorb it.
                w.gh.open_item(
                    "acme/app", 71, kind="PullRequest", title="My pushed PR",
                    created="2026-12-01T10:00:00Z", updated="2026-12-01T10:04:00Z", author="octo",
                    comments=[{
                        "user": {"login": "codecov[bot]", "type": "Bot"},
                        "body": "Coverage 95%",
                        "created_at": "2026-12-01T10:04:00Z",
                    }],
                    reviews=[{
                        "user": {"login": "alice", "type": "User"},
                        "state": "CHANGES_REQUESTED",
                        "body": "Please add a unit test.",
                        "submitted_at": "2026-12-01T10:02:00Z",
                    }],
                )
                ev2 = await w.arrived(2)
                d2 = ev2["data"]
                self.assertEqual(
                    (d2["number"], d2["reason"], d2["author"], d2["actor"], d2["actor_type"]),
                    (71, "author", "octo", "codecov[bot]", "Bot"),
                )
        run(go())


if __name__ == "__main__":
    unittest.main()
