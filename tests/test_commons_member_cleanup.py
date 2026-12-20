"""Regression tests for removing deleted/retired/closed identities from local Commons."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import helpers  # noqa: F401

from harness_agent import host
from harness_agent.memory import state
from harness_agent.places.commons import CommonsSpace
from harness_agent.runtime.life import Life


class _StubModel:
    def complete(self, *args, **kwargs):
        return SimpleNamespace(text="", tool_calls=[], usage=None)


class _StubService:
    def __init__(self, commons: CommonsSpace | None):
        self.lives = {}
        self._commons = commons
        self.closed: list[str] = []

    def close_life(self, name: str) -> None:
        self.closed.append(name)
        live = self.lives.pop(name, None)
        if live is not None and live.alive:
            live.close()

    def get_commons(self) -> CommonsSpace:
        raise AssertionError("get_commons() must not be invoked to lazily start Commons during delete/retire")


class CommonsMemberCleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(
            mock.patch.dict(os.environ, {"HARNESS_HOME": tmp.name, "HARNESS_DATA": tmp.name})
        )
        self.space = CommonsSpace(self.root / "commons")
        self.addCleanup(self.space.close)

    def test_unregister_member_clears_member_presence_and_bindings_only(self):
        self.space.ensure_room("design", "Design")
        self.space.register_member("ghost-a", "GhostA", presence="drafting", online=True)
        self.space.register_member("ghost-b", "GhostB", presence="reviewing", online=True)
        self.space.set_room_presence("design", "ghost-a", "GhostA", "in design")
        self.space.set_room_presence("lounge", "ghost-a", "GhostA", "afk")
        self.space.set_room_presence("lounge", "ghost-b", "GhostB", "listening")
        self.space.bind_presence("p-a-1", "ghost-a", "GhostA")
        self.space.bind_presence("p-a-2", "ghost-a", "GhostA")
        self.space.bind_presence("p-b-1", "ghost-b", "GhostB")
        self.space.post_message("lounge", "Hello from GhostA", sender_id="ghost-a", sender_name="GhostA")
        self.space.write_file("notes.md", "shared note", sender_id="ghost-a", sender_name="GhostA")

        self.assertTrue(self.space.unregister_member("ghost-a"))
        self.assertFalse(self.space.unregister_member("ghost-a"))
        self.assertFalse(self.space.unregister_member("   "))

        member_ids = [m["id"] for m in self.space.members()]
        self.assertEqual(member_ids, ["ghost-b"])
        self.assertEqual([m["id"] for m in self.space.read_room("lounge")["members"]], ["ghost-b"])
        self.assertEqual(self.space.parse_mentions("@GhostA hi"), ["GhostA"])
        self.assertEqual(self.space.parse_mentions("@GhostB hi"), ["ghost-b"])
        self.assertNotIn("design", self.space._room_presence)
        self.assertEqual(self.space._room_presence.get("lounge"), {"ghost-b": "listening"})
        self.assertEqual(self.space._presence_map, {"p-b-1": ("ghost-b", "GhostB")})
        observed_ids = {t["id"] for t in self.space._observe(SimpleNamespace(forms=()))["structure"]["things"]}
        self.assertNotIn("ghost-a", observed_ids)
        self.assertNotIn("member:ghost-a", observed_ids)
        self.assertIn("ghost-b", observed_ids)

        # Persisted shared history and files stay intact.
        msgs = self.space.read_room("lounge")["messages"]
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["sender"], "ghost-a")
        self.assertEqual(self.space.read_file("notes.md")["content"], "shared note")

    def test_life_close_and_reattach_unregister_commons_member(self):
        id_a = state.create("alpha")
        id_a.rename("Alpha")
        id_b = state.create("beta")
        id_b.rename("Beta")

        life_a = Life(id_a, model=lambda *a, **k: _StubModel())
        life_b = Life(id_b, model=lambda *a, **k: _StubModel())
        self.addCleanup(life_a.close)
        self.addCleanup(life_b.close)

        life_a.attach_commons(self.space, connect_place=False)
        life_b.attach_commons(self.space, connect_place=False)
        self.space.bind_presence("p-alpha", "alpha", "Alpha")
        self.space.bind_presence("p-beta", "beta", "Beta")
        self.space.set_room_presence("lounge", "alpha", "Alpha", "busy")

        self.assertEqual({m["id"] for m in self.space.members()}, {"alpha", "beta"})
        self.assertIn("alpha", self.space._feed_listeners)

        life_a.close()
        self.assertEqual([m["id"] for m in self.space.members()], ["beta"])
        self.assertNotIn("alpha", self.space._feed_listeners)
        self.assertNotIn("p-alpha", self.space._presence_map)
        self.assertNotIn("alpha", self.space._room_presence.get("lounge", {}))
        self.assertIn("p-beta", self.space._presence_map)

        other_space = CommonsSpace(self.root / "commons-other")
        self.addCleanup(other_space.close)
        life_b.attach_commons(other_space, connect_place=False)
        self.assertEqual(self.space.members(), [])
        self.assertNotIn("beta", self.space._feed_listeners)
        self.assertNotIn("p-beta", self.space._presence_map)
        self.assertEqual([m["id"] for m in other_space.members()], ["beta"])

    def test_host_delete_retire_and_setup_detach_commons_even_without_live_entry(self):
        # 1) delete
        state.create("tempbot")
        self.space.register_member("tempbot", "TempBot", presence="here", online=True)
        self.space.register_feed_listener("tempbot", lambda _deltas: None)
        self.space.bind_presence("p-temp", "tempbot", "TempBot")
        self.space.set_room_presence("lounge", "tempbot", "TempBot", "idle")
        service = _StubService(self.space)
        server = SimpleNamespace(background={"agent": service})

        host.identity_change(server, {"action": "delete", "id": "tempbot"})
        self.assertNotIn("tempbot", state.identities())
        self.assertEqual(self.space.members(), [])
        self.assertNotIn("tempbot", self.space._feed_listeners)
        self.assertNotIn("p-temp", self.space._presence_map)
        self.assertNotIn("lounge", self.space._room_presence)

        # 2) retire
        state.create("retiredbot")
        self.space.register_member("retiredbot", "RetiredBot", presence="away", online=True)
        self.space.register_feed_listener("retiredbot", lambda _deltas: None)
        self.space.bind_presence("p-ret", "retiredbot", "RetiredBot")
        host.take(server, {"action": "retire", "identity": "retiredbot"})
        self.assertEqual(self.space.members(), [])
        self.assertNotIn("retiredbot", self.space._feed_listeners)
        self.assertNotIn("p-ret", self.space._presence_map)

        # 3) setup replacing untouched default
        state.create("default")
        self.space.register_member("default", "default", online=True)
        self.space.register_feed_listener("default", lambda _deltas: None)
        host.identity_change(server, {"action": "setup", "id": "default", "new_id": "nova", "name": "Nova"})
        self.assertNotIn("default", state.identities())
        self.assertEqual([m["id"] for m in self.space.members()], [])
        self.assertNotIn("default", self.space._feed_listeners)

        # 4) delete does not lazily start Commons when _commons is None
        state.create("lazybot")
        lazy_server = SimpleNamespace(background={"agent": _StubService(None)})
        host.identity_change(lazy_server, {"action": "delete", "id": "lazybot"})
        self.assertNotIn("lazybot", state.identities())
