"""The full-screen views of the terminal chat on what the host's routes answer: the calendar by
day, week and month with who did what; the usage with plan calls as calls and an empty
stretch said; the connectors in four classes, a channel drawn from its package's declaration
alone; the library's groups; the settings by their titles, pages and choice names; what
deleting an identity takes with it. No channel is named anywhere in the terminal's code."""
import asyncio
from pathlib import Path
import re
import time
import unittest
from unittest import mock

import helpers  # noqa: F401

from harness.tui import agent as life_view
from harness.tui import calendar, connectors, library, settings as tui_settings, usage, views


class Client:
    """An identity's routes answered from a table; what was posted is kept."""

    identity = "default"

    def __init__(self, answers=None):
        self.answers, self.posted, self.asked = answers or {}, [], []

    def get(self, name, **query):
        self.asked.append(query)
        found = self.answers[name]
        return found(query) if callable(found) else found

    def post(self, name, body=None):
        self.posted.append((name, body))
        found = self.answers.get("post:" + name, {})
        return found(body) if callable(found) else found


def answered(*answers):
    """views.choose / ask / confirm that give these answers in turn (None once they run out)."""
    left = list(answers)

    async def answer(*args, **options):
        return left.pop(0) if left else None

    return answer


class CalendarTests(unittest.TestCase):
    NOW = time.mktime((2026, 11, 26, 12, 0, 0, 0, 0, -1))   # a Thursday

    def at(self, day, hour, minute=0):
        return time.mktime((2026, 11, day, hour, minute, 0, 0, 0, -1))

    def test_the_stretches_of_a_day_a_week_and_a_month(self):
        day = calendar.span("day", self.NOW)
        self.assertEqual((time.localtime(day[0])[:4], round((day[1] - day[0]) / 3600)), ((2026, 11, 26, 0), 24))
        week = calendar.span("week", self.NOW)
        self.assertEqual((time.localtime(week[0])[:3], time.localtime(week[1])[:3]), ((2026, 11, 23), (2026, 11, 30)))
        month = calendar.span("month", self.NOW)
        self.assertEqual((time.localtime(month[0])[:3], time.localtime(month[1])[:3]), ((2026, 11, 1), (2026, 12, 1)))
        self.assertEqual(time.localtime(calendar.span("month", calendar.moved("month", self.NOW, 1))[0])[:3], (2026, 12, 1))
        self.assertEqual(time.localtime(calendar.span("week", calendar.moved("week", self.NOW, -1))[0])[:3], (2026, 11, 16))

    def entries(self):
        return [{"id": "log-1", "title": "git push origin main", "start": self.at(26, 9), "end": self.at(26, 9, 5),
                 "kind": "task", "who": "own", "outcome": "refused", "refused": True},
                {"id": "log-2", "title": "battery low", "start": self.at(26, 10), "end": self.at(26, 10), "kind": "reaction",
                 "who": "tree", "outcome": "done", "note": "paused the download"},
                {"id": "log-2b", "title": "autonomous paused", "start": self.at(26, 11), "end": self.at(26, 12),
                 "kind": "paused", "who": "owner"},
                {"id": "log-3", "title": "asleep", "start": self.at(26, 13), "end": self.at(26, 15), "kind": "asleep"},
                {"id": "c1", "title": "weekly report", "start": self.at(27, 9), "end": self.at(27, 9, 30), "kind": "goal",
                 "planned": True, "by": "owner", "has_end": True, "repeat": "weekly"}]

    def test_a_week_has_each_days_name_over_who_did_what_and_how_it_ended(self):
        start, end = calendar.span("week", self.NOW)
        rows, headers, items = calendar.rows(self.entries(), "week", start, end, now=self.NOW)
        self.assertEqual([rows[index] for index in headers], ["Thu 11-26 · today", "Fri 11-27"])
        text = "\n".join(rows)
        self.assertRegex(text, r"09:00 +⊘ +its own +git push origin main +safety refused")
        self.assertNotIn("battery low", text)
        self.assertRegex(text, r"11:00–12:00 +⏸ +paused +autonomous paused +until 12:00")
        self.assertRegex(text, r"13:00–15:00 +☾ +asleep +asleep +until 15:00")
        self.assertRegex(text, r"09:00–09:30 +· +yours +weekly report +goal · weekly")
        self.assertEqual(items[-1]["id"], "c1")

    def test_a_month_has_a_row_for_every_day(self):
        start, end = calendar.span("month", self.NOW)
        rows, headers, items = calendar.rows(self.entries(), "month", start, end, now=self.NOW)
        self.assertEqual((len(rows), headers), (30, []))
        self.assertRegex(rows[25], r"Thu 11-26 · today +1 refused · paused/asleep")
        self.assertRegex(rows[26], r"Fri 11-27 +1 planned +weekly report")
        self.assertEqual(items[26][0], "day")

    def test_an_entry_put_in_the_past_is_missed_not_done_refused_or_failed(self):
        missed = {"id": "c9", "title": "call the bank", "start": self.at(25, 9), "end": self.at(25, 9, 30), "kind": "task",
                  "planned": True, "by": "owner", "missed": True, "outcome": "missed"}
        self.assertRegex(calendar.entry_row(missed), r"09:00 +◌ +yours +call the bank +missed: put at a time already past")
        start, end = calendar.span("month", self.NOW)
        rows, _, _ = calendar.rows([missed, *self.entries()], "month", start, end, now=self.NOW)
        self.assertRegex(rows[24], r"Wed 11-25 +1 missed")
        self.assertNotIn("planned", rows[24])
        self.assertIn("never due", calendar.details(missed))

    def test_live_running_turn_renders_as_in_progress_until_now(self):
        running = {"id": "live-j1", "title": "folder.changed in sihan-machine", "start": self.at(26, 11, 30),
                   "end": self.at(26, 12, 0), "has_end": True, "kind": "turn", "by": "agent", "who": "own",
                   "outcome": "pending", "live": True, "place": "sihan-machine"}
        self.assertRegex(calendar.entry_row(running), r"11:30–now +● +its own +folder\.changed in sihan-machine +in progress")
        start, end = calendar.span("month", self.NOW)
        rows, _, _ = calendar.rows([running, *self.entries()], "month", start, end, now=self.NOW)
        self.assertRegex(rows[25], r"Thu 11-26 · today +1 in progress · 1 refused · paused/asleep")
        detail = calendar.details(running)
        self.assertIn("– now", detail)
        self.assertIn("in progress", detail)

    def test_an_empty_stretch_has_no_rows(self):
        self.assertEqual(calendar.rows([], "week", *calendar.span("week", self.NOW)), ([], [], []))


class CalendarViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_edit_remove_and_undo_go_through_the_calendar_route(self):
        now = time.time()
        entry = {"id": "c1", "title": "weekly report", "start": now + 600, "end": now + 2400, "kind": "task", "planned": True,
                 "by": "owner", "has_end": True}
        client = Client({"calendar": {"entries": [entry], "paused_own": False}, "usage": {"today": {}},
                         "post:calendar": lambda body: {"result": {"id": "c2"}} if body["action"] == "add" else {"result": {}}})
        notes = []
        keys = iter([("c", 1), ("e", 1), ("x", 1), ("z", 1), ("o", 1), ("/", 1), None, None])

        async def browse(title, rows, **options):
            return next(keys)

        with mock.patch.object(views, "browse", side_effect=browse), \
                mock.patch.object(views, "ask", side_effect=answered("standup", "09:30", "new title", "report")), \
                mock.patch.object(views, "choose", side_effect=answered(1, 0)):
            await calendar.calendar_view(client, notes.append)
        bodies = [body for _, body in client.posted]
        self.assertEqual(bodies[0], {"action": "add", "title": "standup", "at": "09:30", "kind": "goal"})
        self.assertEqual(bodies[1], {"action": "update", "id": "c1", "title": "new title"})
        self.assertEqual(bodies[2], {"action": "remove", "id": "c1"})
        self.assertEqual(bodies[3], {"action": "restore", "id": "c1"})   # z puts back what was removed last
        self.assertEqual(bodies[4], {"action": "pause_own"})
        self.assertTrue(any("z in /calendar puts it back" in note for note in notes))
        self.assertIn({"q": "report"}, client.asked)   # / asks the host for the entries with the text


class UsageTests(unittest.TestCase):
    TODAY = {"date": "2026-11-26", "cost_usd": 0.5, "daily_budget": 2.0, "reserve": 0.4, "left_usd": 1.5, "own_usd": 0.1,
             "unpriced_calls": 3, "daily_calls": 200, "raised": False}

    def test_a_stretch_without_a_call_says_so(self):
        text = "\n".join(usage.rows({"today": self.TODAY, "days": [], "start": "2026-11-20", "end": "2026-11-26"}, "Last 7 days"))
        self.assertIn("Today's limit   $0.50 / $2.00", text)
        self.assertIn("$1.50 left", text)
        self.assertIn("No model calls in this stretch yet.", text)
        self.assertNotIn("By day", text)

    def test_the_numbers_of_the_route_by_day_chat_task_and_model(self):
        answer = {"today": self.TODAY, "start": "2026-11-20", "end": "2026-11-26", "cost_usd": 0.03, "plan_usd": 0.4,
                  "seconds": 12.5, "calls": {"total": 4, "priced": 2, "plan": 1, "unpriced": 1},
                  "days": [{"date": "2026-11-25", "cost_usd": 0.01, "calls": 1}, {"date": "2026-11-26", "cost_usd": 0.02, "calls": 3}],
                  "by_chat": [{"chat": "main", "title": "Main conversation", "there": True, "cost_usd": 0.02, "calls": 2},
                              {"chat": "gone", "title": "Old chat", "there": False, "cost_usd": 0.0, "calls": 1}],
                  "by_task": [{"kind": "learning", "id": "review", "title": "", "cost_usd": 0.01, "calls": 1}],
                  "by_model": [{"model": "a-model", "basis": "reported", "cost_usd": 0.03, "calls": 2},
                               {"model": "an agent's plan", "basis": "plan", "cost_usd": 0, "plan_usd": 0.4, "calls": 1}]}
        text = "\n".join(usage.rows(answer, "Last 7 days"))
        self.assertIn("$0.03 · 4 calls (2 priced · 1 plan · 1 unpriced)", text)
        self.assertIn("plan list price: $0.40", text)   # a call, never invented dollars
        self.assertRegex(text, r"2026-11-26 +█+ +\$0\.02 +3 calls")
        self.assertRegex(text, r"Old chat \(deleted\)")
        self.assertRegex(text, r"learning: review")
        self.assertRegex(text, r"an agent's plan +plan +1 call")


CHANNELS = {"identity": "default", "from": {"en": "Channels come from channel packages: harness install NAME."},
            "kinds": [{"kind": "example", "package": "example-chat", "name": {"en": "Example Chat"}, "about": {"en": "a test"},
                       "steps": ["policies", "owner"],
                       "fields": [{"id": "dm", "kind": "choice", "label": {"en": "Strangers' private messages"},
                                   "default": "pairing", "choices": [{"value": "pairing", "en": "Ask me first"},
                                                                     {"value": "open", "en": "Anyone"}]},
                                  {"id": "server", "kind": "text", "label": {"en": "Server address"}, "required": True},
                                  {"id": "quiet", "kind": "bool", "label": {"en": "Quiet at night"}, "default": False},
                                  {"id": "token", "kind": "secret", "label": {"en": "Token"}}],
                       "owner": {"text": {"en": "Send the code to it."}}, "groups": None}],
            "channels": [{"account": "example-1", "kind": "example", "title": "My account", "state": "waiting_login",
                          "values": {"dm": "pairing"}, "owner": None,
                          "pending": [{"code": "K7", "user": "u9", "name": "Sam", "expires": 0}]}]}


DIRECTORY = {"categories": [{"id": "work", "en": "Work", "zh": "工作"}], "chosen": [
    {"name": "linear", "title": "Linear", "about": "Issues", "url": "https://mcp.linear.app/mcp", "auth": "oauth",
     "inputs": [], "installed": None, "source": "chosen"},
    {"name": "brave-search", "title": "Brave Search", "about": "Search", "command": "npx", "auth": None,
     "inputs": [{"name": "BRAVE_API_KEY", "to": "env", "secret": True, "label": "API key", "get": "https://brave.com"}],
     "installed": None, "source": "chosen"}], "registry": [], "problem": ""}


class Host:
    """The host's /api/app/mcp and /api/app/mcp_directory as the terminal asks them."""

    def __init__(self):
        self.posted, self.parsed, self.signed_in_after, self.asked, self.registry = [], [], 0, 0, []

    def get(self, path, timeout=None):
        if path.startswith("/api/app/mcp_directory"):
            return {**DIRECTORY, "registry": self.registry if "q=" in path else []}
        self.asked += 1
        return {"servers": [{"name": "linear", "auth": {"signed_in": self.asked > self.signed_in_after, "error": ""}}]}

    def post(self, path, body, timeout=None):
        self.posted.append((path, body))
        action, name = body["action"], body.get("name") or "example"
        if action == "parse":
            return {"result": self.parsed}
        if action == "install":
            return {"result": {"name": name, "title": name, **({"sign_in": "https://auth.example/s"} if name == "linear" else {})}}
        if action == "add":
            return {"result": {"name": name, "title": body.get("title") or name, "auth": None}}
        if action == "test":
            return {"result": {"tools": [{"name": "a"}, {"name": "b"}]}}
        return {"result": {}}


class ConnectorTests(unittest.IsolatedAsyncioTestCase):
    def test_the_four_classes_each_with_its_rows_and_a_way_to_add(self):
        rows, headers, items = connectors.listing({
            "channels": CHANNELS, "mcp": {"servers": [{"name": "files", "transport": "stdio", "target": "node server.js",
                                                       "enabled": True, "state": "ready", "tools_on": 2, "tools_all": 3},
                                                      {"name": "linear", "title": "Linear", "transport": "http",
                                                       "target": "https://mcp.linear.app/mcp", "enabled": True,
                                                       "state": "sign_in"}]},
            "acp": {"agents": [{"id": "acp:one", "name": "One", "source": "found", "state": "connected", "signed_in": False,
                                "sign_in": "run one login"}]},
            "skills": {"sources": [{"id": "s1", "from": "github:someone/skills", "kind": "git", "skills": [{"name": "tidy"}]}],
                       "shared": [{"name": "common", "entries": 4}]}})
        self.assertEqual([rows[index] for index in headers], ["Channels", "MCP servers", "External agents", "Skill sources"])
        text = "\n".join(rows)
        self.assertRegex(text, r"My account +Example Chat +waits for its login +no owner bound · dm pairing")
        self.assertIn("asks to pair: Sam · code K7", text)
        self.assertRegex(text, r"files +2/3 tools +node server.js")
        self.assertRegex(text, r"Linear +sign-in needed +https://mcp.linear.app/mcp")
        self.assertIn(("directory", "mcp"), items)
        self.assertRegex(text, r"One +found +connected +not signed in: run one login")
        self.assertRegex(text, r"github:someone/skills +git +1 skills: tidy")
        self.assertRegex(text, r"common +shared library · 4 entries · read only")
        self.assertEqual([item for item in items if item[0] == "add"],
                         [("add", "channels"), ("add", "mcp"), ("add", "acp"), ("add", "skills")])

    def test_nothing_connected_and_a_route_that_fails_still_read(self):
        rows, headers, items = connectors.listing({"channels": {**CHANNELS, "kinds": [], "channels": []},
                                                   "mcp": {"servers": []}, "acp": ValueError("no registry"), "skills": None})
        text = "\n".join(rows)
        self.assertIn("＋ Add a channel (no channel package is installed yet)", text)
        self.assertIn("could not be read: no registry", text)
        self.assertIn("Skill sources · of an agent identity", text)

    async def test_adding_a_channel_asks_what_its_package_declares(self):
        client = Client({"post:channels": {"account": "example-2", "result": {"code": "Q4", "text": {"en": "Send the code to it."}}}})
        asked, read = [], []

        async def ask(title, default="", **options):
            asked.append((title, options.get("secret", False)))
            return {"Server address": "wss://chat.example", "Token": "s3cret"}[title]

        async def reader(title, text, **options):
            read.append((title, text))

        async def wait(title, call):
            return call()

        with mock.patch.object(views, "choose", side_effect=answered(1, 1)), mock.patch.object(views, "ask", side_effect=ask), \
                mock.patch.object(views, "read", side_effect=reader), mock.patch.object(views, "_load", side_effect=wait):
            await connectors._add_channel(None, client, CHANNELS, lambda text: None)
        self.assertEqual(client.posted[0], ("channels", {"action": "add", "kind": "example", "values": {
            "dm": "open", "server": "wss://chat.example", "quiet": True, "token": "s3cret"}}))
        self.assertEqual(asked, [("Server address", False), ("Token", True)])   # the secret is not shown as it is typed
        self.assertEqual(client.posted[1], ("channels", {"action": "owner_code", "account": "example-2"}))
        self.assertIn("Q4", read[-1][1])

    async def test_without_a_channel_package_adding_says_where_channels_come_from(self):
        read = []

        async def reader(title, text, **options):
            read.append(text)

        with mock.patch.object(views, "read", side_effect=reader):
            await connectors._add_channel(None, Client(), {"kinds": [], "from": CHANNELS["from"]}, lambda text: None)
        self.assertEqual(read, ["Channels come from channel packages: harness install NAME."])

    async def test_an_mcp_server_is_added_by_command_or_address_and_then_connected(self):
        host, notes = Host(), []
        with self.waits():
            with mock.patch.object(views, "ask", side_effect=answered("python -m server --root .", "files", "API_KEY=k1")):
                await connectors._add_server(host, None, {}, notes.append)
            with mock.patch.object(views, "ask", side_effect=answered("https://mcp.example/mcp", "", "")):
                await connectors._add_server(host, None, {}, notes.append)
        self.assertEqual(host.posted[0], ("/api/app/mcp", {"action": "add", "name": "files", "command": "python",
                                                           "args": ["-m", "server", "--root", "."], "env": {"API_KEY": "k1"}}))
        self.assertEqual(host.posted[1], ("/api/app/mcp", {"action": "test", "name": "files"}))
        self.assertEqual(host.posted[2], ("/api/app/mcp", {"action": "add", "name": "", "url": "https://mcp.example/mcp"}))
        self.assertEqual(notes, ["connected files · 2 tools", "connected example · 2 tools"])

    async def test_the_json_other_tools_keep_is_added_asking_what_it_leaves_to_fill_in(self):
        host, notes, asked = Host(), [], []
        host.parsed = [{"name": "gh", "title": "GitHub", "command": "npx", "args": ["-y", "gh-mcp"], "env": {"TOKEN": ""},
                        "needs": ["TOKEN"], "exists": False},
                       {"name": "files", "title": "files", "command": "files-server", "args": [], "env": {}, "needs": [],
                        "exists": True}]

        async def ask(title, default="", **options):
            asked.append((title, options.get("secret", False)))
            return {"Its address (https://…), the command that starts it, or its JSON (a line, or a .json file)":
                    '{"mcpServers": {}}', "GitHub: TOKEN": "t0k"}[title]

        with self.waits(), mock.patch.object(views, "ask", side_effect=ask):
            await connectors._add_server(host, None, {}, notes.append)
        self.assertEqual(host.posted[0], ("/api/app/mcp", {"action": "parse", "json": '{"mcpServers": {}}'}))
        self.assertEqual(host.posted[1], ("/api/app/mcp", {"action": "add", "name": "gh", "title": "GitHub", "command": "npx",
                                                           "args": ["-y", "gh-mcp"], "env": {"TOKEN": "t0k"}}))
        self.assertEqual(asked[-1], ("GitHub: TOKEN", True))
        self.assertEqual(notes, ["added gh · skipped files (there is one already) · t in /mcp tests one"])

    async def test_a_server_of_the_directory_is_added_with_its_key_or_its_sign_in(self):
        host, notes = Host(), []
        with self.waits(), mock.patch.object(views, "choose", side_effect=answered(1)), \
                mock.patch.object(views, "ask", side_effect=answered("k3y")) as asked:
            await connectors._add_from_directory(host, notes.append)
        self.assertEqual(asked.call_args.kwargs.get("secret"), True)            # a key is not shown as it is typed
        self.assertEqual(host.posted[0], ("/api/app/mcp", {"action": "install", "name": "brave-search",
                                                           "values": {"BRAVE_API_KEY": "k3y"}, "open": True}))
        self.assertEqual(notes, ["connected Brave Search · 2 tools"])
        # One that signs in: the host opens the browser, the terminal waits until it has signed in.
        host.posted.clear()
        notes.clear()
        host.signed_in_after = 1

        async def working(title, function, **options):
            return function(lambda text: None), None

        with self.waits(), mock.patch.object(views, "choose", side_effect=answered(0)), \
                mock.patch.object(views, "working", side_effect=working), mock.patch.object(connectors.time, "sleep"):
            await connectors._add_from_directory(host, notes.append)
        self.assertEqual(host.posted[0], ("/api/app/mcp", {"action": "install", "name": "linear", "values": {}, "open": True}))
        self.assertEqual(notes, ["connected Linear · 2 tools"])

    async def test_a_command_of_the_registry_is_added_only_once_it_is_confirmed(self):
        host, notes, questions = Host(), [], []
        host.registry = [{"name": "io.github.someone/weather", "title": "weather", "by": "io.github.someone",
                          "command": "npx", "args": ["-y", "weather-mcp"], "inputs": [], "installed": None,
                          "source": "registry"}]

        async def confirm(title, text="", **options):
            questions.append((title, text))
            return answers.pop(0)

        answers = [False, True]
        for _ in range(2):
            with self.waits(), mock.patch.object(views, "choose", side_effect=answered(2, 0)), \
                    mock.patch.object(views, "ask", side_effect=answered("weather")), \
                    mock.patch.object(views, "confirm", side_effect=confirm):
                await connectors._add_from_directory(host, notes.append)
            if not host.posted:
                self.assertEqual(notes, [])                                      # no: nothing is added
        self.assertEqual(questions[0], ("weather runs npx -y weather-mcp on this computer",
                                        "Published by io.github.someone. Add it?"))
        self.assertEqual(host.posted[0], ("/api/app/mcp", {"action": "install", "entry": host.registry[0], "values": {},
                                                           "open": True}))
        self.assertEqual(notes, ["connected weather · 2 tools"])

    async def test_a_servers_tools_are_turned_off_and_on_and_it_is_changed_keeping_its_secrets(self):
        host = Host()
        row = {"name": "files", "title": "files", "transport": "stdio", "command": "files-server", "args": ["/data"],
               "env": ["API_KEY", "OLD"], "headers": [], "tools_off": [],
               "checked": {"ok": True, "tools": [{"name": "convert", "description": "Convert"}, {"name": "drop"}]}}
        with self.waits(), mock.patch.object(views, "choose", side_effect=answered(1, 1, None)):
            await connectors._tools(host, row)
        self.assertEqual([body["off"] for _, body in host.posted], [["drop"], []])
        host.posted.clear()
        with self.waits(), mock.patch.object(views, "ask", side_effect=answered("Files", "files-server /data", "API_KEY NEW=x")):
            await connectors._edit(host, row, lambda text: None)
        self.assertEqual(host.posted, [("/api/app/mcp", {"action": "update", "name": "files", "title": "Files",
                                                         "env": {"API_KEY": None, "NEW": "x"}})])

    async def test_a_server_of_the_harness_changes_only_its_name_and_its_secrets(self):
        host = Host()
        mailbox = {"name": "qq", "title": "Email (IMAP)", "transport": "stdio", "builtin": "mail", "command": "python",
                   "args": ["-m", "harness.services.mail", "imap", "me@qq.com"], "env": ["MAIL_PASSWORD"], "headers": []}
        with self.waits(), mock.patch.object(views, "ask", side_effect=answered("QQ Mail", "MAIL_PASSWORD=n3w")) as asked:
            await connectors._edit(host, mailbox, lambda text: None)
        self.assertEqual(asked.call_count, 2)                         # its name and its secrets: no command
        self.assertEqual(host.posted, [("/api/app/mcp", {"action": "update", "name": "qq", "title": "QQ Mail",
                                                         "env": {"MAIL_PASSWORD": "n3w"}})])
        host.posted.clear()
        gmail = {**mailbox, "name": "gmail", "title": "Gmail", "args": ["-m", "harness.services.mail", "gmail"], "env": []}
        with self.waits(), mock.patch.object(views, "ask", side_effect=answered("Mail")) as asked:
            await connectors._edit(host, gmail, lambda text: None)
        self.assertEqual(asked.call_count, 1)
        self.assertEqual(host.posted, [("/api/app/mcp", {"action": "update", "name": "gmail", "title": "Mail", "env": {}})])

    def waits(self):
        async def wait(title, call):
            return call()

        return mock.patch.object(views, "_load", side_effect=wait)

    def test_the_terminal_names_no_channel(self):
        names = re.compile(r"\b(qq|onebot|wechat|weixin|telegram|discord|slack|whatsapp|feishu|lark|dingtalk)\b",
                           re.IGNORECASE)
        folder = Path(life_view.__file__).parent
        found = [f"{path.name}:{number}" for path in sorted(folder.glob("*.py"))
                 for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if names.search(line)]
        self.assertEqual(found, [])


class LibraryTests(unittest.TestCase):
    def test_skills_with_evidence_uses_and_origin_then_the_tree_and_memory(self):
        learned = {"skills": [{"name": "tidy-notes", "evidence": "own_test", "uses": 3,
                               "source": {"chat": "main", "time": 0, "expired": True}},
                              {"name": "old-way", "evidence": "effective", "uses": 9, "archived": True, "source": {}}],
                   "memory": {"prs": {"text": "pull requests in English", "scope": "private", "updated": "1"}}}
        rows, headers, items = library.listing(learned, {"nodes": [{"name": "safety", "children": 2}, {"name": "ping"}]})
        self.assertEqual([rows[index] for index in headers], ["skills", "tree of reactions", "memory",
                                                              "rules", "shared libraries (read only)"])
        text = "\n".join(rows)
        self.assertRegex(text, r"tidy-notes +own test +3 uses +main · .*\(record expired\)")
        self.assertRegex(text, r"old-way +archived +9 uses")
        self.assertRegex(text, r"▸ root +4 nodes")
        self.assertRegex(text, r"pull requests in English +private")

    def test_a_new_identity_reads_sensibly(self):
        rows, headers, items = library.listing({"skills": [], "memory": {}}, {"nodes": []})
        text = "\n".join(rows)
        self.assertIn("none yet: what it learns to do becomes a skill", text)
        self.assertIn('nothing yet: tell it "remember …"', text)

    def test_the_tree_level_shows_branches_as_folders_and_the_lit_path(self):
        rows = library.tree_rows({"nodes": [{"name": "safety", "about": "safety", "children": 2, "lit": True},
                                            {"name": "ping", "about": "ping -> pong", "evidence": "owner", "enabled": False}]})
        self.assertRegex(rows[0], r"^• 1\. ▸ safety +2 nodes$")
        self.assertRegex(rows[1], r"^  2\.   ping -> pong +added by owner \(disabled\)$")

    def test_empty_extension_slots_and_gates_render_as_folders_and_multi_level_count_matches_builtin(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from harness_agent.tree.reactions import Tree

        # Empty extension slot and empty gate both render as folders, never as leaf rules
        rows = library.tree_rows({"nodes": [
            {"name": "learned_reactive", "about": "Learned reactive", "do": None, "slot": True, "children": 0},
            {"name": "empty_gate", "about": "Empty gate", "do": None, "slot": False, "children": 0},
            {"name": "leaf", "about": "Leaf rule", "do": {"reply": "ok"}, "slot": False, "children": 0, "evidence": "builtin"},
        ]})
        self.assertRegex(rows[0], r"^  1\. ▸ Learned reactive +extension slot$")
        self.assertRegex(rows[1], r"^  2\. ▸ Empty gate +0 nodes$")
        self.assertRegex(rows[2], r"^  3\.   Leaf rule +built in$")

        # Multi-level nested tree count (depth 0 -> 1 -> 2 -> 3) AND real builtin T_0 tree (21 nodes)
        nested = {"nodes": [
            {"name": "root_gate", "do": None, "children": [
                {"name": "mid_gate", "do": None, "children": [
                    {"name": "deep_leaf_1", "do": {"x": 1}, "children": []},
                    {"name": "deep_leaf_2", "do": {"x": 2}, "children": []},
                ]},
            ]},
            {"name": "top_leaf", "do": {"y": 1}, "children": []},
        ]}
        listed, _, _ = library.listing({"skills": [], "memory": {}}, nested)
        self.assertRegex("\n".join(listed), r"▸ root +5 nodes")

        with tempfile.TemporaryDirectory() as tmp:
            tree = Tree(SimpleNamespace(directory=Path(tmp)))
            rows_full, _, _ = library.listing({"skills": [], "memory": {}}, tree.full())
            rows_lvl, _, _ = library.listing({"skills": [], "memory": {}}, tree.level())
            expected = len(tree.data["nodes"])
        self.assertRegex("\n".join(rows_full), rf"▸ root +{expected} nodes")
        self.assertRegex("\n".join(rows_lvl), rf"▸ root +{expected} nodes")

    def test_tree_view_opens_empty_slot_and_gate_folders_on_enter(self):
        visited = []
        levels = {
            "": {"path": [], "nodes": [
                {"name": "learned_reactive", "about": "Learned reactive", "do": None, "slot": True, "children": 0},
                {"name": "empty_gate", "about": "Empty gate", "do": None, "slot": False, "children": 0},
            ]},
            "learned_reactive": {"path": ["learned_reactive"], "nodes": []},
            "empty_gate": {"path": ["empty_gate"], "nodes": []},
        }

        class TreeClient:
            def get(self, name, **query):
                visited.append(query.get("path"))
                return levels[query.get("path", "")]

        picks = iter([("enter", 0), ("left", None), ("enter", 1), None])
        with mock.patch.object(views, "browse", side_effect=picks),                 mock.patch.object(views, "read", new=mock.AsyncMock()) as read_leaf:
            asyncio.run(library.tree_view(TreeClient()))
        self.assertEqual(visited, ["", "learned_reactive", "", "empty_gate"])
        read_leaf.assert_not_awaited()

    def test_what_a_stopped_reply_had_written_stays_and_a_failure_says_its_fix(self):
        stopped = life_view.lines({"event": "interrupted", "reason": "stopped", "text": "Half an answer"})
        self.assertEqual(stopped[0], ("answer", "Half an answer"))
        self.assertIn("Interrupted", stopped[1][0])
        failed = life_view.lines({"event": "error", "error": "the provider refused the key", "fix": "/login adds one",
                                  "code": "key_refused", "kind": "HTTPError"})
        self.assertEqual([text for text, _ in failed], ["the provider refused the key", "  /login adds one"])
        asleep = life_view.lines({"event": "asleep", "code": "spending_limit", "fix": "harness usage raise 5"})
        self.assertEqual(asleep[1][0], "  harness usage raise 5")

    def test_spending_in_the_status_line(self):
        self.assertEqual(life_view.spend({"spent_today": 0.4567, "budget": 2}), "$0.46 today / $2.00")

    def test_background_status_tag_in_chat_status_line(self):
        from types import SimpleNamespace
        from harness.tui.chat import Chat

        ac = life_view.AgentChat(SimpleNamespace(), {"id": "neon", "name": "Neon"}, "main")
        chat = Chat.__new__(Chat)
        chat.status = "IDLE"
        chat.ask = None
        chat.identity = {"id": "neon", "name": "Neon"}
        chat.model = "gpt-5"
        chat.model_effort = None
        chat.model_options = None
        chat.conversation = ac
        chat._columns = lambda: 160
        chat._hint = lambda: [("class:status.hint", " /help ")]

        # Idle -> completely hidden.
        ac.life = {"background": {"busy": False, "stopping": False, "tasks": []}}
        ac.background = ac.life["background"]
        joined_idle = "".join(text for _, text in chat._status())
        self.assertNotIn("learning", joined_idle)
        self.assertNotIn("consolidating", joined_idle)
        self.assertNotIn("stopping", joined_idle)

        # Active review -> dim learning tag; dream -> consolidating; stopping -> stopping.
        for bg, expected in (
            ({"busy": True, "stopping": False, "tasks": [{"id": "r1", "kind": "review"}]}, "learning"),
            ({"busy": True, "stopping": False, "tasks": [{"id": "d1", "kind": "dream"}]}, "consolidating"),
            ({"busy": True, "stopping": True, "tasks": [{"id": "r1", "kind": "review"}]}, "stopping"),
        ):
            ac.life = {"background": bg}
            ac.background = bg
            parts = chat._status()
            self.assertTrue(
                any(style == "class:status.hint" and expected in text for style, text in parts),
                f"expected dim {expected!r} tag in {parts}",
            )


class SettingsTests(unittest.IsolatedAsyncioTestCase):
    SCHEMA = {"approvals": {"programs": {"name": "approvals.programs", "title": {"en": "What programs may do"},
                                         "about": {"en": "beyond their own folder"}, "type": "choice",
                                         "choices": ["ask_each", "allow"],
                                         "labels": {"ask_each": {"en": "Ask each time"}, "allow": {"en": "Allow"}},
                                         "scope": "global", "default": "ask_each"}},
              "agent": {"daily_budget": {"name": "agent.daily_budget", "title": {"en": "Daily limit"}, "about": {"en": "dollars a day"},
                                         "type": "float", "scope": "identity", "default": 2.0},
                        "proactive": {"name": "agent.proactive", "title": {"en": "Acting on its own"}, "about": {"en": ""},
                                      "type": "bool", "scope": "identity", "default": True}},
              "general": {"theme": {"name": "general.theme", "title": {"en": "Theme"}, "about": {"en": ""}, "type": "choice",
                                    "choices": ["system"], "scope": "global", "default": "system"}}}

    def test_rows_have_titles_pages_and_values_in_words(self):
        rows = tui_settings.settings_rows(self.SCHEMA, {"approvals": {"programs": "allow"}}, {"agent.daily_budget": 5.0}, lang="en")
        self.assertEqual([(row["page"], row["title"], tui_settings.shown(row["description"], row["value"]), row["scope"])
                          for row in rows],
                         [("Safety & Defaults", "What programs may do", "Allow", "global"),
                          ("Budget & Autonomy", "Daily limit", "5.0", "identity"),
                          ("Budget & Autonomy", "Acting on its own", "on", "identity")])   # the page's looks are left out
        only = tui_settings.settings_rows(self.SCHEMA, {}, None, pages=("General",), lang="en")
        self.assertEqual(only, [])

    def test_a_setting_sits_on_the_page_the_app_has_it_on(self):
        for name, page in (("agent.autostart", "general"), ("agent.auto_resume", "general"), ("agent.proactive", "budget"),
                           ("agent.stale_hours", "budget"), ("limits.max_steps", "safety"),
                           ("physical.level", "safety"), ("privacy.level", "safety"), ("agent.model", "profile"),
                           ("model.reasoning_effort", "model"), ("learning.mode", "learned"),
                           ("packages.registry", "integrations"), ("agent.keep_days", "learned"), ("data.keep_days", "about"),
                           ("workspace.workers", "safety")):
            self.assertEqual(tui_settings.page_of(name), page, name)

    def test_what_is_not_shown_is_left_out_and_advanced_ones_come_last_on_their_page(self):
        schema = {"model": {"vision": {"title": {"en": "Vision model"}, "type": "text", "advanced": True, "shown": True},
                            "think_interval": {"title": {"en": "Think interval"}, "type": "int", "shown": False},
                            "reasoning_effort": {"title": {"en": "Reasoning effort"}, "type": "choice", "choices": ["default"],
                                                 "shown": True, "advanced": False}}}
        rows = tui_settings.settings_rows(schema, {})
        self.assertEqual([(row["name"], row["advanced"]) for row in rows],
                         [("model.reasoning_effort", False), ("model.vision", True)])

    def test_every_setting_of_the_core_has_a_title_and_a_page(self):
        rows = tui_settings.settings_rows(tui_settings.described(), {})
        self.assertTrue(rows)
        self.assertTrue(all(row["title"] and row["page"] for row in rows))
        self.assertIn("terminal.editor_mode", [row["name"] for row in rows])

    async def test_settings_show_only_the_hint_in_the_list_and_editor(self):
        spec = dict(self.SCHEMA["approvals"]["programs"], hint={"en": "Commands and network access"})
        schema = {"approvals": {"programs": spec}}
        store = mock.Mock()
        store.get.return_value = {"general": {"language": "en"}}
        with mock.patch("harness.settings.Settings", return_value=store), \
                mock.patch.object(tui_settings, "described", return_value=schema), \
                mock.patch.object(views, "choose", side_effect=[0, None, None]) as choose:
            await tui_settings.config_view("unused")
        listing, editor, _ = choose.call_args_list
        self.assertEqual(listing.kwargs["about"], [spec["hint"]["en"]])
        self.assertEqual(editor.kwargs["text"], spec["hint"]["en"])
        self.assertIn(spec["about"]["en"], listing.kwargs["keywords"][0])
        self.assertIn(spec["name"], listing.kwargs["keywords"][0])

    async def test_input_format_only_appears_as_an_editable_field_placeholder(self):
        spec = {"type": "int", "title": {"en": "Limit"}, "placeholder": {"en": "0 means no limit"}}
        store = mock.Mock()
        store.get.return_value = {"general": {"language": "en"}, "limits": {"max_steps": 4}}
        with mock.patch("harness.settings.Settings", return_value=store), \
                mock.patch.object(tui_settings, "described", return_value={"limits": {"max_steps": spec}}), \
                mock.patch.object(views, "choose", side_effect=[0, None]) as choose, \
                mock.patch.object(views, "ask", return_value=None) as ask:
            await tui_settings.config_view("unused")
        listing = choose.call_args_list[0]
        self.assertEqual(listing.kwargs["about"], [""])
        self.assertIn("0 means no limit", listing.kwargs["keywords"][0])
        self.assertEqual(ask.call_args.args, ("Limit", "4"))
        self.assertEqual(ask.call_args.kwargs["placeholder"], "0 means no limit")

    async def test_settings_can_filter_on_the_reference_without_displaying_it(self):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text("web TAVILY\r")
            result = await asyncio.wait_for(views.choose("Settings", ["Language", "Web search"],
                                                         keywords=["", "TAVILY_API_KEY"]), 3)
        self.assertEqual(result, 1)

    async def test_an_identitys_setting_is_written_for_the_identity_and_a_choice_by_its_name(self):
        client = Client({"settings": {"values": {"agent.daily_budget": 2.0, "agent.proactive": True},
                                      "schema": {name: description for section in ("agent",)
                                                 for name, description in ((f"{section}.{key}", value)
                                                                           for key, value in self.SCHEMA[section].items())}}})
        store = mock.Mock()
        store.get.return_value = {"general": {"language": "en"}, "approvals": {"programs": "ask_each"}}
        chosen = []

        async def choose(title, rows, **options):
            chosen.append((title, rows))
            # index 0 is [Scope], index 1 is approvals.programs, index 2 is agent.daily_budget
            return {0: 2, 1: None}.get(len(chosen) - 1) if title == "Settings" else 1

        with mock.patch("harness.settings.Settings", return_value=store), \
                mock.patch.object(tui_settings, "described", return_value={"approvals": self.SCHEMA["approvals"]}), \
                mock.patch.object(views, "choose", side_effect=choose), mock.patch.object(views, "ask", side_effect=answered("3.5")):
            changed = await tui_settings.config_view("unused", client)
        self.assertIn("Safety & Defaults › What programs may do", chosen[0][1][1])
        self.assertTrue(chosen[0][1][1].rstrip().endswith("Ask each time"))
        self.assertEqual(client.posted, [("settings", {"key": "agent.daily_budget", "value": 3.5})])
        store.update.assert_not_called()
        self.assertEqual(changed, ["Daily limit (agent.daily_budget) = 3.5"])

    def test_deleting_an_identity_lists_what_goes_with_it(self):
        host = mock.Mock()
        host.get.side_effect = lambda path: {"chats": [{"title": "Main conversation"}, {"title": "Trip"}]} if "chats" in path \
            else {"channels": [{"account": "example-1"}]} if "channels" in path else {"cost_usd": 1.25, "calls": {"total": 40}}
        text = tui_settings._goes_with(host, "work")
        self.assertIn("conversations   2: Main conversation, Trip", text)
        self.assertIn("channels        1: example-1", text)
        self.assertIn("spent           $1.25 in the last 30 days, 40 calls", text)
        self.assertTrue(all("identity=work" in call.args[0] for call in host.get.call_args_list))

    async def test_agent_view_renders_ssot_runtime_state_with_and_without_world(self):
        state_with_world = {
            "health": {"wake_value_ratio": 0.8, "zero_llm_ratio": 0.75},
            "maintenance": {
                "valuable_wakes": 4,
                "wasted_wakes": 1,
                "context_gap_wakes": 0,
                "blank_maintenance_runs": 5,
                "oneshot_solidified": 2,
                "counterexample_splits": 1,
            },
            "body": {"mood": "calm", "activity": "idle"},
            "world": {"version": 12, "entities_count": 4, "collisions_count": 2},
        }
        en_line = tui_settings.format_agent_state_summary(state_with_world, lang="en")
        self.assertIn("Valuable wakes 80% (4/5)", en_line)
        self.assertIn("0-LLM 75%", en_line)
        self.assertIn("Blank 5 · Solidified 2 · Splits 1", en_line)
        self.assertIn("Body calm · idle", en_line)
        self.assertIn("World v12 · 4 entities · 2 collisions", en_line)

        zh_line = tui_settings.format_agent_state_summary(state_with_world, lang="zh")
        self.assertIn("有效唤醒 80% (4/5)", zh_line)
        self.assertIn("免模型 75%", zh_line)
        self.assertIn("白模 5 · 固化 2 · 拆细 1", zh_line)
        self.assertIn("世界 v12 · 4 实体 · 2 碰撞", zh_line)

        no_world = {k: v for k, v in state_with_world.items() if k != "world"}
        en_no_world = tui_settings.format_agent_state_summary(no_world, lang="en")
        self.assertIn("Valuable wakes 80% (4/5)", en_no_world)
        self.assertNotIn("World", en_no_world)

        # Verify /agent identities_view consumes /api/agent/state into its top status strip
        captured_top = []

        async def fake_browse(title, rows, **opts):
            captured_top.append(opts.get("top", ""))
            return None

        host = mock.Mock()

        def host_get(path):
            if path == "/api/app/settings":
                return {"values": {"ui.language": "en"}}
            if path == "/api/agent/identities":
                return {"identities": [{"id": "neon", "name": "Neon", "current": True}]}
            if path.startswith("/api/agent/state"):
                return state_with_world
            return {}

        host.get.side_effect = host_get
        with mock.patch.object(views, "browse", side_effect=fake_browse):
            await tui_settings.identities_view(host, "neon")
        self.assertEqual(len(captured_top), 1)
        self.assertIn("Valuable wakes 80% (4/5)", captured_top[0])
        self.assertIn("World v12 · 4 entities · 2 collisions", captured_top[0])


class BrowseTests(unittest.IsolatedAsyncioTestCase):
    async def test_named_keys_come_back_with_the_row_and_an_empty_list_says_so(self):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            task = asyncio.ensure_future(views.browse("Calendar", ["Thu", "an entry"], headers=[0], keys=["x", "delete"]))
            await asyncio.sleep(0.1)
            pipe.send_text("\x1b[3~")   # Delete
            self.assertEqual(await asyncio.wait_for(task, 3), ("delete", 1))
            real, apps = views.Application, []
            with mock.patch.object(views, "Application", side_effect=lambda *a, **k: apps.append(real(*a, **k)) or apps[-1]):
                task = asyncio.ensure_future(views.browse("Calendar", [], keys=["c"], empty="Nothing on the calendar."))
                await asyncio.sleep(0.1)
                shown = "".join(text for _, text in apps[0].layout.container.children[2].content.text())
                pipe.send_text("c")
                self.assertEqual(await asyncio.wait_for(task, 3), ("c", None))
            self.assertIn("Nothing on the calendar.", shown)


if __name__ == "__main__":
    unittest.main()
