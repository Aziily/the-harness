"""Contract tests for the standalone L4-read-only `examples/digest-skill/` BT skill."""

from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "tests"),
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "external-agents"),
    str(_ROOT / "packages" / "workspace"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.cli import main as cli_main  # noqa: E402
from harness.runtime.decision.model import USAGE, ChatReply  # noqa: E402
from harness.runtime.learning.learner import candidate  # noqa: E402
from harness_agent.identity import take  # noqa: E402
from harness_agent.memory import sources  # noqa: E402
from harness_agent.memory.learning import check_loader_gate, check_read_only_python_source  # noqa: E402
from harness_agent.memory.state import Identity  # noqa: E402
from harness_agent.places.chats import MAIN  # noqa: E402
from harness_agent.runtime.life import Life  # noqa: E402

EXAMPLE_DIR = _ROOT / "examples" / "digest-skill"
PROGRAM_PATH = EXAMPLE_DIR / "program.py"
TEST_PATH = EXAMPLE_DIR / "test.py"


def _wait_for(predicate, timeout: float = 8.0, interval: float = 0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    return predicate()


class _Clock:
    def __init__(self, start: float = 1_796_400_000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now


class _NoTasks:
    def run(self, *_a, **_kw):
        raise AssertionError("no task execution expected in unit test")


class _StubModel:
    model = "stub-offline"

    def __init__(self, replies=()):
        self._replies = list(replies)
        self.calls: list[tuple[str, list]] = []

    def complete(self, system, messages, **_kw):
        self.calls.append((system, messages))
        text = self._replies.pop(0) if self._replies else "<done>digested</done>"
        return ChatReply(text=text, usage=dict(USAGE))


class _StubPlace:
    def __init__(self, place_id: str, *, kind: str = "channel", title: str = "Feeds", proactive: str = "learn"):
        self.id = place_id
        self.kind = kind
        self.title = title
        self.folder = None
        self.row = {"id": place_id, "kind": kind, "title": title, "proactive": proactive}
        self.presence = None

    def close(self) -> None:
        pass


def _feed_entry(feed_title: str, title: str, *, summary: str = "", link: str = "") -> dict:
    data: dict = {"feed_title": feed_title, "title": title, "addressed": True}
    if summary:
        data["summary"] = summary
    if link:
        data["link"] = link
    return {"type": "feed.new_item", "data": data}


def _call_text(call: tuple[str, list]) -> str:
    system, messages = call
    parts = [str(system)]
    for m in messages:
        parts.append(str(m.get("content") or "") if isinstance(m, dict) else str(m))
    return "\n".join(parts)


class DigestSkillExampleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {
                "HARNESS_DATA": str(self.root / "data"),
                "HARNESS_HOME": str(self.root / "home"),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        self._env.start()
        self._closables: list = []

    def tearDown(self):
        for obj in reversed(self._closables):
            try:
                obj.close()
            except Exception:
                pass
        self._closables.clear()
        self._env.stop()
        self._tmp.cleanup()

    def _track(self, obj):
        self._closables.append(obj)
        return obj

    def _make_life(
        self,
        ident: Identity,
        model: _StubModel,
        clock: _Clock,
        *,
        proactive: str = "learn",
    ) -> tuple[Life, str]:
        life = self._track(
            Life(
                ident,
                model=lambda *_a, **_kw: model,
                tasks=lambda _row: _NoTasks(),
                clock=clock,
                orient_on_start=False,
            )
        )
        life.places["feeds"] = _StubPlace("feeds", kind="channel", title="Feeds", proactive=proactive)
        chat = "place-feeds"
        life.chats.ensure(chat, kind="place", title="Feeds", place="feeds")
        return life, chat

    def _install_digest_skill(self, life: Life) -> dict:
        res = life.learning.learn_skill(
            MAIN,
            {
                "name": "digest_skill",
                "description": "Summarize runtime events and local logs into a daily Markdown digest.",
                "code": PROGRAM_PATH.read_text(encoding="utf-8"),
                "test": TEST_PATH.read_text(encoding="utf-8"),
            },
        )
        self.assertEqual(res.get("learned"), "digest_skill", res)
        return res

    def test_01_read_only_ast_loader_gate_self_test_and_skill_source_adoption(self):
        code = PROGRAM_PATH.read_text(encoding="utf-8")
        test_code = TEST_PATH.read_text(encoding="utf-8")

        self.assertEqual(
            check_read_only_python_source(code, filename=str(PROGRAM_PATH)),
            (True, "read-only"),
        )
        item = candidate("skill", "digest_skill", code, test_code, summary="daily digest skill")
        gate = check_loader_gate(item)
        self.assertTrue(gate["ok"], gate)

        proc = subprocess.run([sys.executable, str(TEST_PATH)], cwd=_ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"standalone test.py failed:\n{proc.stdout}\n{proc.stderr}")

        clock = _Clock(time.time())
        life, chat = self._make_life(Identity("ex-digest-adopt"), _StubModel(), clock, proactive="learn")

        added = sources.add(life, str(EXAMPLE_DIR))
        self.assertEqual(added["added"], ["digest_skill"])
        skill_dir = sources.global_skills_root() / "digest_skill"
        self.assertTrue((skill_dir / "program.proposed.py").is_file())
        self.assertFalse((skill_dir / "program.py").exists())

        adopted = take.test_adopted(life.identity, names=["digest_skill"])
        self.assertEqual(len(adopted), 1, adopted)
        self.assertTrue(adopted[0]["ok"], adopted)
        self.assertEqual(adopted[0]["evidence"], "own_test")
        self.assertFalse((skill_dir / "program.py").exists())
        self.assertEqual(
            sources.global_skill_approved_program(life.identity, "digest_skill", skill_dir),
            skill_dir / "program.proposed.py",
        )

        ev = {
            "seq": 1,
            "time": clock.now,
            "kind": "feed.new_item",
            "scope": "world",
            "place": "feeds",
            "data": {"feed_title": "Changelog", "title": "Release 1.0"},
        }
        out = life.run_skill(chat, "digest_skill", {"min_items": 2, "max_wait_s": 60.0}, ev, None)
        self.assertEqual(out.get("end"), "done", out)
        parsed_out = json.loads(out["result"])
        self.assertIs(parsed_out.get("holding"), True, parsed_out)

        life_learn, _ = self._make_life(Identity("ex-digest-learn"), _StubModel(), _Clock(), proactive="learn")
        res = self._install_digest_skill(life_learn)
        self.assertEqual(res.get("evidence"), "provisional")
        self.assertTrue((life_learn.learning.skills_root / "digest_skill" / "program.py").is_file())

    def test_02_summarizes_feed_calendar_folder_and_local_sources(self):
        ns = runpy.run_path(str(PROGRAM_PATH))
        main = ns["main"]
        build_digest = ns["build_digest"]
        parse_markdown_log = ns["parse_markdown_log"]
        parse_json_log = ns["parse_json_log"]
        parse_rss_items = ns["parse_rss_items"]

        md_items = parse_markdown_log("# Ops\n- [08:00] Rotated keys\n", source="ops.md")
        self.assertEqual(len(md_items), 1)
        self.assertEqual(md_items[0]["tags"], ["Ops"])

        json_items = parse_json_log('{"event": "Sync complete", "summary": "42 files"}\n', source="sync.jsonl")
        self.assertEqual(len(json_items), 1)
        self.assertEqual(json_items[0]["title"], "Sync complete")
        self.assertEqual(json_items[0]["summary"], "42 files")

        rss_items = parse_rss_items(
            "<rss><channel><item><title>Harness <b>Release</b></title></item></channel></rss>",
            source="rss.xml",
        )
        self.assertEqual(rss_items[0]["title"], "Harness Release")

        t0 = 1_796_400_000.0
        ev_feed = {
            "seq": 10,
            "time": t0,
            "kind": "feed.new_item",
            "scope": "world",
            "place": "feeds",
            "data": {"feed_title": "Python Insider", "title": "Python 3.13.2"},
        }
        ev_cal = {
            "seq": 11,
            "time": t0 + 15.0,
            "kind": "calendar.due",
            "scope": "internal",
            "data": {"id": "cal-1", "title": "Weekly triage", "due_at": t0 + 15.0},
        }
        ev_folder = {
            "seq": 12,
            "time": t0 + 30.0,
            "kind": "folder.changed",
            "scope": "world",
            "place": "workspace",
            "data": {"files": ["notes.md", "events.jsonl"]},
        }

        hold = main(event=ev_feed, waiting=[ev_feed], now=t0 + 10.0, min_items=2, max_wait_s=60.0)
        self.assertTrue(hold.get("holding"))
        self.assertEqual(hold.get("recheck_in"), 50.0)

        busy = main(event=ev_feed, waiting=[ev_feed], now=t0 + 10.0, chat_busy=True, min_items=1)
        self.assertTrue(busy.get("holding"))
        self.assertTrue(busy.get("deferred_busy"))

        gate = main(
            event=ev_folder,
            waiting=[ev_feed, ev_cal, ev_folder],
            now=t0 + 30.0,
            min_items=3,
            match={"kinds": ["feed.new_item", "calendar.due", "folder.changed"]},
            mode="gate",
            date_label="2026-12-12",
        )
        self.assertTrue(gate.get("ready"))
        self.assertEqual(gate["consume_seqs"], [10, 11, 12])
        self.assertIn("Python 3.13.2", gate["summary"])
        self.assertIn("Weekly triage", gate["summary"])
        self.assertIn("notes.md, events.jsonl", gate["summary"])

        log_dir = self.root / "logs"
        log_dir.mkdir()
        (log_dir / "notes.md").write_text("- [09:00] Checked build\n", encoding="utf-8")
        combined = build_digest(sources=log_dir, events=[ev_feed], date_label="2026-12-12")
        self.assertIn("# Daily Digest (2026-12-12)", combined)
        self.assertIn("Checked build", combined)
        self.assertIn("Python 3.13.2", combined)

    def test_03_e2e_life_bt_dispatch_on_real_runtime_events(self):
        clock = _Clock(time.time())
        t0 = clock.now
        model = _StubModel()
        life, chat = self._make_life(Identity("ex-digest-bt"), model, clock, proactive="learn")
        self._install_digest_skill(life)

        life.tree.evolve(
            op="add",
            name="digest_dispatch",
            parent="dispatch",
            order=450.0,
            kind="selector",
            about="batch feed.new_item and summarize calendar.due with digest_skill",
            when={"event": "feed.new_item"},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="hold_until_ready",
            parent="digest_dispatch",
            order=5.0,
            kind="leaf",
            about="hold single feed item when min_items=2",
            when={"event": "feed.new_item", "match": {"hold_demo": True}},
            do={
                "skill": "digest_skill",
                "args": {"min_items": 2, "max_wait_s": 60.0, "digest_title": "Feed Digest"},
            },
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="batch_feed_digest",
            parent="digest_dispatch",
            order=10.0,
            kind="leaf",
            about="summarize feed.new_item events into a digest",
            when={"event": "feed.new_item"},
            do={
                "skill": "digest_skill",
                "args": {"min_items": 1, "digest_title": "Feed Digest"},
            },
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="calendar_digest",
            parent="dispatch",
            order=460.0,
            kind="leaf",
            about="summarize calendar.due reminders with digest_skill",
            when={"event": "calendar.due"},
            do={
                "skill": "digest_skill",
                "args": {"min_items": 1, "digest_title": "Agenda Digest"},
            },
            authority="own",
        )
        life.start()

        # Holding item does not wake the model
        hold_entry = _feed_entry("Python Insider", "Queued item", summary="Waiting for batch")
        hold_entry["data"]["hold_demo"] = True
        life._event("feeds", hold_entry)
        self.assertEqual(len(model.calls), 0)

        # Ready feed.new_item escalates via T_0 skill_escalated and wakes model with digest
        clock.now = t0 + 10.0
        life._event("feeds", _feed_entry("The Harness", "v0.90.0 shipped", summary="New BT cookbook"))
        self.assertTrue(_wait_for(lambda: len(model.calls) >= 1 and chat not in life.busy))
        turn1 = _call_text(model.calls[0])
        self.assertIn("Feed Digest", turn1)
        self.assertIn("v0.90.0 shipped", turn1)

    def test_04_cli_skills_add_and_agent_adopt_test_in_isolated_env(self):
        # Ensure default identity exists before running CLI skills add & agent adopt --test
        ident = Identity("default")
        self.assertEqual(cli_main(["skills", "add", str(EXAMPLE_DIR)]), 0)
        self.assertEqual(cli_main(["agent", "adopt", "--test"]), 0)
        skill_dir = sources.global_skills_root() / "digest_skill"
        approved = sources.global_skill_approved_program(ident, "digest_skill", skill_dir)
        self.assertEqual(approved, skill_dir / "program.proposed.py", f"expected per-identity approval for {skill_dir}")


if __name__ == "__main__":
    unittest.main()
