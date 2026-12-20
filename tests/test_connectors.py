"""The connectors a user manages, each listed, added, removed and tested the same way: MCP
servers and external agents (harness mcp, harness agents, harness.sdk.connectors), and an
identity's skill sources (harness skills)."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest import TestCase, mock

import helpers  # noqa: F401  (source paths)

from harness import cli
from harness.host import connectors
from harness.problems import Problem


def run(*words):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = cli.main(list(words))
    return status, out.getvalue(), err.getvalue()


# An MCP server over stdio with one tool, for the tests that connect to one.
SERVER = '''import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    result = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "t", "version": "1"}}
    if message["method"] == "tools/list":
        result = {"tools": [{"name": "convert", "description": "Convert a value\\nbetween units", "inputSchema": {}}]}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
'''


class Base(TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.env = mock.patch.dict(os.environ, {"HARNESS_HOME": self.folder.name, "HARNESS_DATA": self.folder.name})
        self.env.start()
        # An address added without headers is asked whether it wants a sign-in: not on the
        # network here (test_mcp_oauth asks a server of its own).
        mock.patch.object(connectors, "_wants_sign_in", return_value=False).start()

    def tearDown(self):
        mock.patch.stopall()
        self.env.stop()
        self.folder.cleanup()


class McpTests(Base):
    def test_a_server_is_added_listed_switched_and_removed_and_its_secrets_are_never_listed(self):
        status, out, _ = run("mcp", "list")
        self.assertIn("no MCP servers yet", out)
        status, out, err = run("mcp", "add", "--env", "API_KEY=s3cret", "files", "--", "files-server", "--root", "/data")
        self.assertEqual(status, 0, err)
        self.assertIn("Added stdio MCP server files: files-server --root /data", out)
        status, out, err = run("mcp", "add", "--transport", "http", "--header", "Authorization: Bearer t0ken", "notes",
                               "https://mcp.example.com/mcp")
        self.assertEqual(status, 0, err)
        rows = {row["name"]: row for row in connectors.mcp_servers()}
        self.assertEqual((rows["files"]["transport"], rows["files"]["env"], rows["files"]["tools"]),
                         ("stdio", ["API_KEY"], ["*"]))
        self.assertEqual((rows["notes"]["transport"], rows["notes"]["target"], rows["notes"]["headers"]),
                         ("http", "https://mcp.example.com/mcp", ["Authorization"]))
        self.assertNotIn("s3cret", json.dumps(rows))
        self.assertNotIn("t0ken", json.dumps(rows))
        # What a conversation is given resolves the secrets from the credentials.
        from harness.paths import data
        from harness.services.connectors import configured_servers
        from harness.settings import Credentials, Settings

        servers = configured_servers(Settings(data()).get(), Credentials(data()))
        self.assertEqual(servers["files"]["env"], {"API_KEY": "s3cret"})
        self.assertEqual(servers["notes"]["headers"], {"Authorization": "Bearer t0ken"})
        status, out, _ = run("mcp", "disable", "notes")
        self.assertEqual(out.strip(), "notes is off")
        self.assertNotIn("notes", configured_servers(Settings(data()).get(), Credentials(data())))
        status, out, _ = run("mcp", "list")
        self.assertRegex(out, r"notes +http +https://mcp.example.com/mcp +\(off\)")
        status, out, _ = run("mcp", "remove", "files")
        self.assertEqual((status, out.strip()), (0, "Removed MCP server files"))
        self.assertEqual([row["name"] for row in connectors.mcp_servers()], ["notes"])
        self.assertIsNone(Credentials(data()).secret("HARNESS_MCP_FILES_API_KEY"))

    def test_what_cannot_be_added_says_why(self):
        for arguments, code in ((dict(name="Bad Name", url="https://x.example"), "mcp_name"),
                                (dict(name="both", url="https://x.example", command="y"), "mcp_target"),
                                (dict(name="none"), "mcp_target"),
                                (dict(name="ftp", url="ftp://x.example"), "mcp_target")):
            with self.assertRaises(Problem) as refused:
                connectors.mcp_add(**arguments)
            self.assertEqual(refused.exception.code, code)
        connectors.mcp_add("twice", url="https://x.example/mcp")
        with self.assertRaises(Problem) as refused:
            connectors.mcp_add("twice", url="https://y.example/mcp")
        self.assertEqual(refused.exception.code, "mcp_exists")
        status, _, err = run("mcp", "remove", "nothing")
        self.assertEqual(status, 1)
        self.assertIn("no MCP server called 'nothing'", err)

    def test_testing_connects_once_and_lists_the_tools_or_says_why_not(self):
        server = Path(self.folder.name) / "server.py"
        server.write_text(SERVER, encoding="utf-8")
        connectors.mcp_add("units", command=sys.executable, args=[str(server)])
        found = connectors.mcp_test("units")
        self.assertEqual(found["tools"], [{"name": "convert", "description": "Convert a value between units"}])
        status, out, _ = run("mcp", "test", "units")
        self.assertIn("answered", out)
        self.assertIn("convert", out)
        connectors.mcp_add("gone", command="no-such-command-anywhere")
        with self.assertRaises(Problem) as failed:
            connectors.mcp_test("gone")
        self.assertEqual(failed.exception.code, "mcp_command")
        connectors.mcp_add("closed", url="http://127.0.0.1:9/mcp")
        with self.assertRaises(Problem) as failed:
            connectors.mcp_test("closed")
        self.assertEqual((failed.exception.code, failed.exception.fix),
                         ("mcp_failed", "check the address and that the server is running"))


    def _servers(self):
        from harness.paths import data
        from harness.services.connectors import configured_servers
        from harness.settings import Credentials, Settings

        return configured_servers(Settings(data()).get(), Credentials(data())), Credentials(data())

    def test_a_server_is_changed_in_place_keeping_replacing_or_dropping_its_secrets(self):
        connectors.mcp_add("files", command="files-server", args=["--root", "/data"], env={"API_KEY": "one", "MODE": "a"})
        row = connectors.mcp_update("files", env={"API_KEY": None, "NEW": "x"})   # None: keep what is kept
        self.assertEqual(row["env"], ["API_KEY", "NEW"])
        servers, credentials = self._servers()
        self.assertEqual(servers["files"]["env"], {"API_KEY": "one", "NEW": "x"})
        self.assertIsNone(credentials.secret("HARNESS_MCP_FILES_MODE"))          # dropped with its key
        row = connectors.mcp_update("files", title="Files", args=["--root", "/srv"])
        self.assertEqual((row["title"], row["command"], row["args"], row["env"]),
                         ("Files", "files-server", ["--root", "/srv"], ["API_KEY", "NEW"]))
        self.assertEqual(self._servers()[0]["files"]["env"], {"API_KEY": "one", "NEW": "x"})
        for change, code in ((dict(env={"OTHER": ""}), "mcp_value"),               # a new key needs a value
                             (dict(headers={"Authorization": "Bearer t"}), "mcp_target"),  # a command takes env
                             (dict(url="ftp://x.example"), "mcp_target"),
                             (dict(command="x", url="https://x.example"), "mcp_target")):
            with self.assertRaises(Problem) as refused:
                connectors.mcp_update("files", **change)
            self.assertEqual(refused.exception.code, code)
        # Moved to an address: the command's environment and its secrets go.
        row = connectors.mcp_update("files", url="https://files.example/mcp", headers={"Authorization": "Bearer t"})
        self.assertEqual((row["transport"], row["url"], row["env"], row["headers"]),
                         ("http", "https://files.example/mcp", [], ["Authorization"]))
        servers, credentials = self._servers()
        self.assertEqual(servers["files"]["headers"], {"Authorization": "Bearer t"})
        self.assertIsNone(credentials.secret("HARNESS_MCP_FILES_API_KEY"))
        self.assertNotIn("Bearer t", json.dumps(connectors.mcp_servers()))
        with self.assertRaises(Problem) as refused:
            connectors.mcp_update("nothing", title="x")
        self.assertEqual(refused.exception.code, "no_mcp_server")

    def test_a_server_given_no_name_is_named_after_what_it_is(self):
        self.assertEqual(connectors.mcp_add(command="npx", args=["-y", "@modelcontextprotocol/server-github"])["name"],
                         "github")
        self.assertEqual(connectors.mcp_add(command="npx", args=["-y", "@modelcontextprotocol/server-github"])["name"],
                         "github-2")
        self.assertEqual(connectors.mcp_add(url="https://mcp.linear.app/mcp")["name"], "linear")
        for command, args, url, name in (("uvx", ["mcp-server-fetch"], None, "fetch"),
                                         ("npx", ["-y", "@upstash/context7-mcp@latest"], None, "context7"),
                                         ("docker", ["run", "-i", "--rm", "-e", "TOKEN", "ghcr.io/github/github-mcp-server"],
                                          None, "github"),
                                         (None, (), "http://127.0.0.1:8790/mcp", "server")):
            self.assertEqual(connectors.mcp_name(command, args, url), name)

    def test_tools_turned_off_are_kept_with_the_server_for_conversations(self):
        connectors.mcp_add("notes", url="https://mcp.example.com/mcp")
        row = connectors.mcp_tools("notes", off=["delete_note", " ", "delete_note", "archive"])
        self.assertEqual(row["tools_off"], ["archive", "delete_note"])
        self.assertEqual(self._servers()[0]["notes"]["tools_off"], ["archive", "delete_note"])
        self.assertEqual(connectors.mcp_tools("notes", off=[])["tools_off"], [])
        self.assertEqual(self._servers()[0]["notes"]["tools_off"], [])

    def test_the_last_test_is_kept_until_the_server_changes_or_goes(self):
        server = Path(self.folder.name) / "server.py"
        server.write_text(SERVER, encoding="utf-8")
        connectors.mcp_add("units", command=sys.executable, args=[str(server)])
        self.assertIsNone(connectors.mcp_servers()[0]["checked"])
        self.assertEqual(connectors.mcp_servers()[0]["state"], "untested")
        connectors.mcp_test("units")
        checked = connectors.mcp_servers()[0]["checked"]
        self.assertEqual((checked["ok"], checked["tools"]), (True, [{"name": "convert", "description": "Convert a value between units"}]))
        self.assertIsInstance(checked["at"], float)
        row = connectors.mcp_tools("units", off=["convert"])        # what it connects to is the same
        self.assertEqual((row["state"], row["tools_on"], row["tools_all"]), ("ready", 0, 1))
        connectors.mcp_enable("units", False)
        self.assertTrue(connectors.mcp_servers()[0]["checked"]["ok"])
        self.assertEqual(connectors.mcp_servers()[0]["state"], "off")
        connectors.mcp_update("units", args=[str(server), "--other"])
        self.assertIsNone(connectors.mcp_servers()[0]["checked"])
        connectors.mcp_add("gone", command="no-such-command-anywhere")
        with self.assertRaises(Problem):
            connectors.mcp_test("gone")
        checked = {row["name"]: row["checked"] for row in connectors.mcp_servers()}["gone"]
        self.assertEqual((checked["ok"], checked["fix"]), (False, "install it, or give its full path"))
        self.assertEqual({row["name"]: row["state"] for row in connectors.mcp_servers()}["gone"], "failed")
        self.assertIn("no-such-command-anywhere", checked["error"])
        connectors.mcp_remove("gone")
        connectors.mcp_add("gone", url="https://gone.example/mcp")
        self.assertIsNone({row["name"]: row["checked"] for row in connectors.mcp_servers()}["gone"])

    def test_the_json_other_tools_write_gives_its_servers(self):
        connectors.mcp_add("github", url="https://api.githubcopilot.com/mcp/")
        claude = """{"mcpServers": {
            "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
                       "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "<YOUR_TOKEN>"}},
            "Brave Search": {"command": "npx", "args": ["-y", "@brave/brave-search-mcp-server"], "env": {"BRAVE_API_KEY": "k"}},
            "linear": {"type": "http", "url": "https://mcp.linear.app/mcp", "headers": {"Authorization": "Bearer ${input:token}"}},
        }}"""
        rows = connectors.mcp_from_json(claude)
        self.assertEqual([(row["name"], row["title"], row["exists"], row["needs"]) for row in rows],
                         [("github", "github", True, ["GITHUB_PERSONAL_ACCESS_TOKEN"]),
                          ("brave-search", "Brave Search", False, []),
                          ("linear", "linear", False, ["Authorization"])])
        self.assertEqual((rows[0]["command"], rows[0]["args"], rows[0]["env"]),
                         ("npx", ["-y", "@modelcontextprotocol/server-github"], {"GITHUB_PERSONAL_ACCESS_TOKEN": ""}))
        self.assertEqual((rows[2]["url"], rows[2]["headers"]), ("https://mcp.linear.app/mcp", {"Authorization": ""}))
        vscode = """{
            // VS Code's mcp.json
            "servers": {"fetch": {"type": "stdio", "command": "uvx", "args": ["mcp-server-fetch"]}}
        }"""
        zed = """{"context_servers": {"files": {"command": {"path": "files-server", "args": ["/data"], "env": {}}}}}"""
        fragment = """"fetch": {"command": "uvx", "args": ["mcp-server-fetch"]},"""
        one = """{"url": "https://mcp.example.com/mcp"}"""
        for text, want in ((vscode, [("fetch", "uvx", ["mcp-server-fetch"])]), (zed, [("files", "files-server", ["/data"])]),
                           (fragment, [("fetch", "uvx", ["mcp-server-fetch"])])):
            self.assertEqual([(row["name"], row["command"], row["args"]) for row in connectors.mcp_from_json(text)], want)
        self.assertEqual([(row["name"], row["url"]) for row in connectors.mcp_from_json(one)],
                         [("example", "https://mcp.example.com/mcp")])
        for text in ("", "not json", "[1, 2]", '{"mcpServers": {"x": {"args": []}}}', '{"mcpServers": {"x": 1}}'):
            with self.assertRaises(Problem) as refused:
                connectors.mcp_from_json(text)
            self.assertEqual(refused.exception.code, "mcp_json")
        # What it gives is what mcp_add takes.
        brave = rows[1]
        self.assertEqual(connectors.mcp_add(brave["name"], title=brave["title"], command=brave["command"],
                                            args=brave["args"], env=brave["env"])["title"], "Brave Search")

    def test_the_command_line_imports_changes_and_turns_tools_off(self):
        connectors.mcp_add("files", command="files-server", env={"API_KEY": "one", "MODE": "a"})
        config = Path(self.folder.name) / "claude_desktop_config.json"
        config.write_text(json.dumps({"mcpServers": {
            "fetch": {"command": "uvx", "args": ["mcp-server-fetch"]},
            "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
                       "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "<YOUR_TOKEN>"}},
            "files": {"command": "files-server"}}}), encoding="utf-8")
        status, out, err = run("mcp", "import", str(config))
        self.assertEqual(status, 0, err)
        self.assertIn("Added 1 MCP server: fetch", out)
        self.assertIn("Skipped github: GITHUB_PERSONAL_ACCESS_TOKEN needs a value", err)
        self.assertIn("Skipped files: there is one called that already", err)
        with mock.patch("sys.stdin", io.StringIO('{"mcpServers": {"fetch": {"command": "uvx"}}}')):
            self.assertEqual(run("mcp", "import")[0], 1)              # nothing added: says why
        status, out, err = run("mcp", "edit", "--env", "API_KEY=two", "--unset", "MODE", "--title", "Files", "files")
        self.assertEqual(status, 0, err)
        servers, credentials = self._servers()
        self.assertEqual(servers["files"]["env"], {"API_KEY": "two"})
        self.assertEqual({row["name"]: row["title"] for row in connectors.mcp_servers()}["files"], "Files")
        status, out, err = run("mcp", "edit", "files", "--", "files-server", "--root", "/srv")
        self.assertEqual(status, 0, err)
        self.assertIn("Changed MCP server files: stdio files-server --root /srv", out)
        self.assertEqual(self._servers()[0]["files"]["env"], {"API_KEY": "two"})   # kept
        self.assertEqual(run("mcp", "edit", "--header", "A: b", "files")[0], 2)    # a command takes --env
        server = Path(self.folder.name) / "server.py"
        server.write_text(SERVER, encoding="utf-8")
        connectors.mcp_add("units", command=sys.executable, args=[str(server)])
        status, out, _ = run("mcp", "tools", "units")
        self.assertIn("the-harness mcp test units lists its tools", out)
        run("mcp", "test", "units")
        status, out, _ = run("mcp", "tools", "--off", "convert", "units")
        self.assertRegex(out, r"convert +off +Convert a value")
        self.assertEqual(self._servers()[0]["units"]["tools_off"], ["convert"])
        status, out, _ = run("mcp", "tools", "--on", "convert", "units")
        self.assertRegex(out, r"convert +on ")

class AgentTests(Base):
    def test_agents_found_here_and_ones_of_your_own_are_listed_together(self):
        sys.path.insert(0, str(helpers.ROOT / "packages" / "external-agents"))
        self.addCleanup(sys.path.remove, str(helpers.ROOT / "packages" / "external-agents"))
        found = [{"kind": "agent", "provider": "acp:claude-acp", "name": "Claude Code", "plan": "your Claude plan",
                  "installed": True, "signed_in": True, "sign_in": "run claude and sign in (/login)", "model": "default"},
                 # One that is not on this computer is not "found" here.
                 {"kind": "agent", "provider": "acp:codex-acp", "name": "Codex", "plan": "your ChatGPT plan",
                  "installed": False, "signed_in": None, "sign_in": "run codex login", "model": "default"}]
        with mock.patch("harness.onboarding.agent_sources", lambda wait=True: found):
            self.assertEqual([(row["id"], row["state"], row["source"], row["signed_in"]) for row in connectors.agents()],
                             [("acp:claude-acp", "found", "found", True)])
            added = connectors.agent_add("mine", [sys.executable, "-c", "pass"])
            self.assertEqual(added, {"id": "acp:custom/mine"})
            rows = {row["id"]: row for row in connectors.agents()}
            self.assertEqual((rows["acp:custom/mine"]["state"], rows["acp:custom/mine"]["source"],
                              rows["acp:custom/mine"]["name"]), ("connected", "custom", "mine"))
            # A short name means your own command when there is one.
            self.assertEqual(connectors._agent_id("mine"), "acp:custom/mine")
            self.assertEqual(connectors.agent_remove("mine"), {"removed": "acp:custom/mine"})
            self.assertNotIn("acp:custom/mine", {row["id"] for row in connectors.agents()})
            with self.assertRaises(Problem) as refused:
                connectors.agent_remove("mine")
            self.assertEqual(refused.exception.code, "no_agent")


class SkillSourceTests(Base):
    def source(self):
        folder = Path(self.folder.name) / "their-skills"
        (folder / "tidy").mkdir(parents=True)
        (folder / "tidy" / "SKILL.md").write_text("---\nname: tidy-notes\ndescription: >\n  Put loose notes\n  into dated "
                                                  "files.\n---\n\nMove each note.\n", encoding="utf-8")
        (folder / "deep" / "rename").mkdir(parents=True)
        (folder / "deep" / "rename" / "SKILL.md").write_text("---\nname: rename photos\ndescription: By date.\n---\nRead "
                                                             "the date.\n", encoding="utf-8")
        (folder / "deep" / "rename" / "program.py").write_text("def main(event):\n    return 1\n", encoding="utf-8")
        return folder

    def life(self):
        from harness_agent.runtime.life import Life
        from harness_agent.memory.state import Identity
        from test_agent_life import NoTasks, Recorder

        life = Life(Identity("default"), model=lambda: Recorder([]), tasks=lambda row: NoTasks())
        life.start()
        self.addCleanup(life.close)
        return life

    def test_a_source_brings_its_skills_as_proposed_and_takes_them_with_it_when_removed(self):
        sys.path.insert(0, str(helpers.ROOT / "packages" / "agent"))
        from harness_agent.memory import sources

        life, folder = self.life(), self.source()
        held = sources.test(life, str(folder))
        self.assertEqual([(row["name"], row["description"], row["program"]) for row in held["skills"]],
                         [("rename photos", "By date.", True), ("tidy-notes", "Put loose notes into dated files.", False)])
        self.assertEqual(sources.listing(life)["sources"], [])   # testing takes nothing in
        added = sources.add(life, str(folder))
        self.assertEqual((added["kind"], added["added"], added["skipped"]), ("path", ["rename_photos", "tidy_notes"], []))
        global_dirs = sources.authorized_global_skill_dirs(life.identity)
        self.assertEqual(sorted(global_dirs), ["rename_photos", "tidy_notes"])
        # Someone else's program waits; it is not a program the tree could run.
        taken = sources.global_skills_root() / "rename_photos"
        self.assertTrue((taken / "program.proposed.py").is_file())
        self.assertFalse((taken / "program.py").exists())
        listed = sources.listing(life)["sources"][0]
        self.assertEqual((listed["id"], [skill["name"] for skill in listed["skills"]]),
                         (added["id"], ["rename_photos", "tidy_notes"]))
        self.assertEqual({skill["name"]: skill["evidence"] for skill in listed["skills"]},
                         {"rename_photos": "proposed", "tidy_notes": "proposed"})
        with self.assertRaises(Problem) as again:
            sources.add(life, str(folder))
        self.assertEqual(again.exception.code, "source_exists")
        # A skill that appears in the source later is taken in by an update; the others stay.
        (folder / "new").mkdir()
        (folder / "new" / "SKILL.md").write_text("---\nname: new-one\ndescription: New.\n---\nx\n", encoding="utf-8")
        self.assertEqual(sources.update(life)["updated"], {added["id"]: ["new_one"]})
        removed = sources.remove(life, added["id"])
        self.assertEqual(sorted(removed["skills_removed"]), ["new_one", "rename_photos", "tidy_notes"])
        self.assertEqual((sources.authorized_global_skill_dirs(life.identity), sources.listing(life)["sources"]), ({}, []))
        with self.assertRaises(Problem) as nothing:
            sources.add(life, str(folder / "tidy" / "missing"))
        self.assertEqual(nothing.exception.code, "source_unreadable")
