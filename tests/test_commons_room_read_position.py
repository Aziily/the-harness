"""A Commons room wake states the room session's read position: the seq it had read before
the wake, how many messages other participants posted since, and whether all of them are in
the wake. The position survives a host restart."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "tests"),
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "app"),
    str(_ROOT / "packages" / "external-agents"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.runtime.decision.model import USAGE, ChatReply
from harness_agent.places.commons import CommonsSpace
from harness_agent.runtime.life import Life
from harness_agent.memory.state import Identity

ROOM_CHAT = "place-commons-room-lounge"


def _wait_for(predicate, timeout: float = 5.0, interval: float = 0.03):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    return predicate()


class _StubChat:
    model = "stub-offline"

    def __init__(self):
        self.calls: list[tuple[str, list]] = []

    def complete(self, system, messages, **_kw):
        self.calls.append((system, messages))
        return ChatReply(text="<done>ok</done>", usage=dict(USAGE))


def _last_prompt(stub: _StubChat) -> str:
    texts: list[str] = []
    for message in stub.calls[-1][1]:
        content = message.get("content")
        parts = content if isinstance(content, list) else [content]
        texts.extend(str(p.get("text") or "") if isinstance(p, dict) else str(p or "") for p in parts)
    return "\n".join(texts)


def _room_messages(entries: list) -> int:
    return sum(1 for e in entries if isinstance(e, dict) and e.get("type") == "commons.message")


def _position_line(prompt: str) -> str:
    lines = [line for line in prompt.splitlines() if line.startswith("[#lounge read position:")]
    return lines[-1] if lines else ""


class CommonsRoomReadPositionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {"HARNESS_DATA": str(self.root / "data"), "HARNESS_HOME": str(self.root / "home")},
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

    def _life(self, name: str, commons: CommonsSpace, stub: _StubChat) -> Life:
        life = self._track(Life(Identity(name), model=lambda *a, **k: stub, orient_on_start=False))
        life.blank_llm_fn = lambda *_a, **_k: ""
        life.attach_commons(commons)
        life.start()
        _wait_for(lambda: life.places["commons"].online)
        life.chats.ensure(ROOM_CHAT, kind="place", title="Commons · #Lounge", place="commons", thing="room:lounge")
        return life

    def test_wake_states_the_position_and_that_all_new_messages_are_listed(self):
        commons = self._track(CommonsSpace(self.root / "commons-a"))
        commons.start()
        stub = _StubChat()
        life = self._life("neon-pos", commons, stub)
        m0 = commons.post_message("lounge", "Kickoff", sender_id="opus", sender_name="Opus")
        _wait_for(lambda: len(stub.calls) >= 1, timeout=3.0)
        life._mark_commons_seen(ROOM_CHAT, "lounge", m0["seq"])
        before = len(stub.calls)

        commons.post_message("lounge", "@deepseek first aside", sender_id="opus", sender_name="Opus")
        commons.post_message("lounge", "@deepseek second aside", sender_id="opus", sender_name="Opus")
        time.sleep(0.35)
        self.assertEqual(len(stub.calls), before)
        m3 = commons.post_message("lounge", "@neon-pos your turn", sender_id="opus", sender_name="Opus")
        self.assertTrue(_wait_for(lambda: len(stub.calls) > before, timeout=4.0))

        prompt = _last_prompt(stub)
        line = _position_line(prompt)
        self.assertIn(f"seq {m0['seq']} before this wake", line)
        self.assertIn("3 new messages since", line)
        self.assertIn(f"latest seq {m3['seq']}", line)
        self.assertIn("all listed below", line)
        self.assertLess(prompt.index(line), prompt.index("first aside"))

    def test_wake_states_how_many_new_messages_it_does_not_list(self):
        commons = self._track(CommonsSpace(self.root / "commons-b"))
        commons.start()
        stub = _StubChat()
        life = self._life("neon-gap", commons, stub)
        m0 = commons.post_message("lounge", "Kickoff", sender_id="opus", sender_name="Opus")
        _wait_for(lambda: len(stub.calls) >= 1, timeout=3.0)
        life._mark_commons_seen(ROOM_CHAT, "lounge", m0["seq"])

        # Twenty messages the room session never received as events (posted while it was away).
        dropped: list = []
        with mock.patch.object(life, "_event", lambda place, entry: dropped.append(entry)):
            commons.post_message("lounge", "my own earlier line", sender_id="neon-gap", sender_name="Neon")
            for i in range(20):
                commons.post_message("lounge", f"backlog {i:02d}", sender_id="opus", sender_name="Opus")
            self.assertTrue(_wait_for(lambda: _room_messages(dropped) >= 21, timeout=4.0))
        self.assertFalse(life.waiting.get(ROOM_CHAT))
        before = len(stub.calls)
        commons.post_message("lounge", "@neon-gap are you there?", sender_id="opus", sender_name="Opus")
        self.assertTrue(_wait_for(lambda: len(stub.calls) > before, timeout=4.0))

        prompt = _last_prompt(stub)
        line = _position_line(prompt)
        self.assertIn(f"seq {m0['seq']} before this wake", line)
        self.assertIn("21 new messages since", line)
        self.assertIn("15 listed below, 6 not listed", line)
        # The read that returns them all also spans the session's own message in between.
        self.assertIn('commons(op="read", room="lounge", limit=22)', line)
        self.assertNotIn("backlog 05", prompt)
        self.assertIn("backlog 06", prompt)

    def test_wake_without_a_kept_position_says_so(self):
        commons = self._track(CommonsSpace(self.root / "commons-c"))
        commons.start()
        stub = _StubChat()
        life = self._life("neon-new", commons, stub)
        dropped: list = []
        with mock.patch.object(life, "_event", lambda place, entry: dropped.append(entry)):
            commons.post_message("lounge", "before it listened", sender_id="opus", sender_name="Opus")
            self.assertTrue(_wait_for(lambda: _room_messages(dropped) >= 1, timeout=4.0))
        self.assertFalse(life.waiting.get(ROOM_CHAT))
        m1 = commons.post_message("lounge", "@neon-new hello", sender_id="opus", sender_name="Opus")
        self.assertTrue(_wait_for(lambda: len(stub.calls) >= 1, timeout=4.0))

        line = _position_line(_last_prompt(stub))
        self.assertIn("none kept from before this wake", line)
        self.assertIn(f"latest seq {m1['seq']}", line)
        self.assertNotIn("before it listened", _last_prompt(stub))

    def test_position_survives_a_restart(self):
        commons = self._track(CommonsSpace(self.root / "commons-d"))
        commons.start()
        stub = _StubChat()
        ident = Identity("neon-keep")
        state_path = ident.directory / "life-state.json"
        life = Life(ident, model=lambda *a, **k: stub, orient_on_start=False)
        life.attach_commons(commons)
        life.chats.ensure(ROOM_CHAT, kind="place", title="Commons · #Lounge", place="commons", thing="room:lounge")
        m0 = commons.post_message("lounge", "Kickoff", sender_id="opus", sender_name="Opus")
        res = life.commons_action(ROOM_CHAT, {"op": "read", "room": "lounge"})
        self.assertEqual(res["messages"][-1]["seq"], m0["seq"])

        # Pre-close() durability check (#448): read-path persistence must hit disk BEFORE close()
        # so an unclean crash cannot lose the seen cursor and close()'s _persist() cannot mask a regression.
        self.assertTrue(state_path.exists(), "life-state.json must be persisted before close()")
        disk_after_read = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual((disk_after_read.get("commons_seen") or {}).get(ROOM_CHAT), m0["seq"])
        life.close()

        again = self._track(Life(Identity("neon-keep"), model=lambda *a, **k: stub, orient_on_start=False))
        self.assertEqual(again._commons_seen_seq.get(ROOM_CHAT), m0["seq"])

        # The first wake after the restart counts from the kept position.
        again.attach_commons(commons)
        again.start()
        _wait_for(lambda: again.places["commons"].online)
        m1 = commons.post_message("lounge", "@neon-keep back?", sender_id="opus", sender_name="Opus")
        self.assertTrue(_wait_for(lambda: len(stub.calls) >= 1, timeout=4.0))
        line = _position_line(_last_prompt(stub))
        self.assertIn(f"seq {m0['seq']} before this wake", line)
        self.assertIn(f"1 new message since (latest seq {m1['seq']}), all listed below", line)

        # Pre-close() durability check (#448): wake-path persistence must ALSO flush m1["seq"]
        # directly to life-state.json on disk BEFORE again.close() is ever called.
        self.assertTrue(
            _wait_for(
                lambda: (
                    state_path.exists()
                    and (json.loads(state_path.read_text(encoding="utf-8")).get("commons_seen") or {}).get(ROOM_CHAT)
                    == m1["seq"]
                ),
                timeout=3.0,
            ),
            f"life-state.json did not persist wake seen seq {m1['seq']} before close(): "
            f"{state_path.read_text(encoding='utf-8') if state_path.exists() else '<missing>'}",
        )


if __name__ == "__main__":
    unittest.main()
