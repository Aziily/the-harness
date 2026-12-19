"""Contract & regression tests for Phase 5A: Unified World Engine & Space Emergence.

Covers:
1. First-class Agent embodiment (`agent:<id>`) reflecting real presence, body, busy,
   asleep, and place transitions, shared across co-inhabiting `Life` instances on the
   same `CommonsSpace` + `WorldEngine`.
2. Personal-space raw-byte SHA-256 (Windows CRLF vs LF fidelity without text re-encoding)
   -> `file_to_quality` rule (`world.rule.quality_stale`) -> real check receipt
   (`world.rule.quality_changed`) -> `quality_to_board` CAS collision onto `CommonsSpace`
   board (`world.rule.board_collided`, objective `verification` updated, version bumped).
3. Observation watermarks (`advance_watermark`, `pending_for`, `coalesce_superseded`)
   skipping superseded events, cascade cap (`max_cascade`) preventing infinite rule loops,
   entity cap (`max_entities`) conservation, and fail-closed `boundary_guard` refusal
   (`world.boundary_refused`) for escaping paths or unauthorized external writes.
4. SSOT parity across `Life.state_snapshot()["world"]`, `host.agent_state(...)["world"]`,
   and `host.world(...)` (`/api/agent/world`), plus atomic cross-restart persistence of
   monotonic `version` and per-agent `watermarks` in `world-state.json`.
5. Multi-`Life` co-inhabitation on one `CommonsSpace` + `WorldEngine`: Agent A edits a
   real file, records a real check, and collides with the shared board; local rules push
   real `world.peer_observed` events into Agent B's live event stream and advance B's
   observation state with zero fake rooms and zero fake logs.
"""

from __future__ import annotations

import gc
import hashlib
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "app"),
    str(_ROOT / "packages" / "external-agents"),
    str(_ROOT / "packages" / "workspace"),
    str(_ROOT / "tests"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.runtime.decision.model import USAGE, ChatReply
from harness_agent import host as agent_host
from harness_agent.memory.state import Identity
from harness_agent.places.chats import MAIN
from harness_agent.places.commons import CommonsSpace
from harness_agent.places.world_engine import (
    DEFAULT_MAX_CASCADE_EVENTS,
    LocalRule,
    MAX_ENTITIES,
    WORLD_SCHEMA,
    WORLD_STATE_FILENAME,
    WorldEngine,
)
from harness_agent.runtime.life import Job, Life
from harness_agent.runtime.recover import RECOVERABLE_JSON_FILES


def _wait_for(pred, *, timeout: float = 4.0, step: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


class _FakeClock:
    def __init__(self, start: float = 1_750_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class _StubModel:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.model = "stub-world"
        self.provider = "stub"

    def ask(self, messages, **kwargs):
        self.calls.append(("ask", messages, kwargs))
        return "ok"

    def chat(self, messages, **kwargs):
        self.calls.append(("chat", messages, kwargs))
        return "ok"

    def complete(self, *args, **kwargs):
        self.calls.append(("complete", args, kwargs))
        return ChatReply(text="ok", usage=dict(USAGE))

    def __call__(self, *args, **kwargs):
        self.calls.append(("call", args, kwargs))
        return "ok"

    def close(self) -> None:
        return None


class TestWorldEngineAndSpaceEmergence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="harness_p5a_world_")
        self.root = Path(self._tmp)
        self._old_env = {k: os.environ.get(k) for k in ("HARNESS_HOME", "HARNESS_DATA", "HARNESS_CACHE")}
        os.environ["HARNESS_HOME"] = str(self.root / "home")
        os.environ["HARNESS_DATA"] = str(self.root / "data")
        os.environ["HARNESS_CACHE"] = str(self.root / "cache")
        self._closables: list = []

    def tearDown(self) -> None:
        for obj in reversed(self._closables):
            try:
                obj.close()
            except Exception:
                pass
        self._closables.clear()
        gc.collect()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

        def _onerror(fn, p, _exc):
            try:
                os.chmod(p, stat.S_IWRITE)
                fn(p)
            except OSError:
                pass

        for _ in range(6):
            try:
                shutil.rmtree(self._tmp, onerror=_onerror)
                break
            except OSError:
                gc.collect()
                time.sleep(0.05)

    def _make_life(
        self,
        name: str,
        *,
        commons: CommonsSpace | None = None,
        clock: _FakeClock | None = None,
        paused: bool = True,
        connect_place: bool = False,
    ):
        clk = clock or _FakeClock()
        ident = Identity(name)
        ident.set_setting("daily_budget", 0.0)
        stub = _StubModel()
        life = Life(
            ident,
            model=lambda *_a, **_k: stub,
            clock=clk,
            orient_on_start=False,
            commons_space=commons,
        )
        life.start()
        if commons is not None:
            life.attach_commons(commons, connect_place=connect_place)
        life.paused = paused
        self._closables.append(life)
        return life, ident, clk, stub

    # ── 1. Agent Embodiment & Shared Multi-Life Visibility ──

    def test_01_agent_entities_sync_presence_body_busy_place_across_shared_lives(self) -> None:
        clock = _FakeClock()
        commons = CommonsSpace(self.root / "shared-commons", clock=clock)
        self._closables.append(commons)

        life_a, ident_a, _, _ = self._make_life("alice", commons=commons, clock=clock)
        life_b, ident_b, _, _ = self._make_life("bob", commons=commons, clock=clock)

        # Both Life instances share the exact same unified WorldEngine instance.
        self.assertIs(life_a.world, life_b.world)
        self.assertIs(life_a.world, commons.world_engine)

        # Update Alice's presence, body, busy, and place via real Life APIs.
        pres_res = life_a.set_presence(MAIN, {"text": "reviewing world engine"})
        self.assertTrue(pres_res.get("ok"))
        life_a._apply_body_frame(MAIN, {"mood": "focused", "activity": "coding", "gesture": "type", "note": "phase5a"})
        life_a.busy.add(MAIN)
        life_a._sync_world_agent(chat=MAIN, place="proj-alpha", busy=True, emit_rules=False)

        # Bob sees Alice's exact first-class entity in his SSOT world snapshot.
        snap_b = life_b.state_snapshot(MAIN)["world"]
        self.assertEqual(snap_b["schema"], WORLD_SCHEMA)
        agents_by_id = {row["id"]: row for row in snap_b["agents"]}
        self.assertIn(ident_a.id, agents_by_id)
        self.assertIn(ident_b.id, agents_by_id)

        alice_ent = agents_by_id[ident_a.id]
        self.assertEqual(alice_ent["entity_id"], f"agent:{ident_a.id}")
        self.assertEqual(alice_ent["presence"], "reviewing world engine")
        self.assertEqual(alice_ent["place"], "proj-alpha")
        self.assertTrue(alice_ent["busy"])
        self.assertFalse(alice_ent["asleep"])
        self.assertEqual(alice_ent["body"]["mood"], "focused")
        self.assertEqual(alice_ent["body"]["activity"], "coding")
        self.assertEqual(alice_ent["body"]["gesture"], "type")

        # Mark busy cleared & asleep toggled -> reflected immediately in entity state.
        life_a.busy.discard(MAIN)
        life_a._sync_world_agent(chat=MAIN, busy=False, asleep=True, emit_rules=False)
        snap_after = life_b.world.snapshot(agent_id=ident_b.id)
        alice_after = next(a for a in snap_after["agents"] if a["id"] == ident_a.id)
        self.assertFalse(alice_after["busy"])
        self.assertTrue(alice_after["asleep"])

    # ── 2. Raw-Byte SHA-256 (CRLF vs LF) -> file_to_quality -> quality_to_board CAS ──

    def test_02_personal_file_raw_sha256_quality_and_board_cas_collision(self) -> None:
        clock = _FakeClock()
        commons = CommonsSpace(self.root / "commons-collision", clock=clock)
        self._closables.append(commons)
        world = commons.world_engine

        # Seed a real Commons board entry linked to personal place `repo-a`.
        init_board = commons.update_board(
            "default",
            actor_id="alice",
            updates={"task-repo-a": {"title": "Ship engine", "place": "repo-a", "status": "open"}},
        )
        self.assertTrue(init_board["ok"])
        v1 = init_board["version"]
        self.assertEqual(v1, 1)

        # Create a real folder with a Windows CRLF file on disk.
        proj_dir = self.root / "repo-a"
        proj_dir.mkdir(parents=True, exist_ok=True)
        crlf_bytes = b"def run():\r\n    return 1\r\n"
        lf_bytes = crlf_bytes.replace(b"\r\n", b"\n")
        target = proj_dir / "app.py"
        target.write_bytes(crlf_bytes)

        expected_crlf_sha = hashlib.sha256(crlf_bytes).hexdigest()
        expected_lf_sha = hashlib.sha256(lf_bytes).hexdigest()
        self.assertNotEqual(expected_crlf_sha, expected_lf_sha)

        # Ingest personal file -> raw bytes SHA-256 must match exact CRLF bytes, NOT LF-normalized bytes.
        rec = world.record_folder_files("repo-a", proj_dir, ["app.py"], actor="alice")
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["file_hashes"]["app.py"], expected_crlf_sha)
        file_ent = world.get_entity("file:repo-a:app.py")
        self.assertIsNotNone(file_ent)
        self.assertEqual(file_ent.content_hash, expected_crlf_sha)
        self.assertEqual(file_ent.data["sha256"], expected_crlf_sha)

        # Local rules collided: file_to_quality -> quality_stale -> quality_to_board -> board verification=stale.
        ev_kinds = [ev["kind"] for ev in rec["events"]]
        self.assertIn("world.rule.quality_stale", ev_kinds)
        self.assertIn("world.rule.board_collided", ev_kinds)
        q_ent = world.get_entity("quality:repo-a")
        self.assertEqual(q_ent.data["status"], "stale")
        board_after_stale = commons.read_board("default")
        self.assertGreater(board_after_stale["version"], v1)
        self.assertEqual(board_after_stale["entries"]["task-repo-a"]["verification"], "stale")

        # Rewrite file with LF-only bytes -> distinct raw-byte SHA-256 detected!
        target.write_bytes(lf_bytes)
        rec_lf = world.record_folder_files("repo-a", proj_dir, ["app.py"], actor="alice")
        self.assertEqual(rec_lf["file_hashes"]["app.py"], expected_lf_sha)
        self.assertEqual(world.get_entity("file:repo-a:app.py").content_hash, expected_lf_sha)

        # Record real passing check -> quality_changed -> quality_to_board CAS bumps version & sets verification=pass.
        ver_before_pass = commons.read_board("default")["version"]
        chk_pass = world.record_quality_check(
            "repo-a",
            status="pass",
            summary="12 passed in 0.4s",
            command="python -m unittest",
            exit_code=0,
            actor="alice",
        )
        self.assertTrue(chk_pass["ok"])
        pass_kinds = [ev["kind"] for ev in chk_pass["events"]]
        self.assertIn("world.rule.quality_changed", pass_kinds)
        self.assertIn("world.rule.board_collided", pass_kinds)

        board_after_pass = commons.read_board("default")
        self.assertEqual(board_after_pass["version"], ver_before_pass + 1)
        self.assertEqual(board_after_pass["entries"]["task-repo-a"]["verification"], "pass")
        self.assertEqual(board_after_pass["entries"]["task-repo-a"]["status"], "open")

        # Record failing check -> verification flips cleanly to fail with bumped CAS version.
        chk_fail = world.record_quality_check(
            "repo-a",
            status="fail",
            summary="AssertionError in test_core",
            exit_code=1,
            actor="alice",
        )
        self.assertTrue(chk_fail["ok"])
        board_after_fail = commons.read_board("default")
        self.assertEqual(board_after_fail["version"], board_after_pass["version"] + 1)
        self.assertEqual(board_after_fail["entries"]["task-repo-a"]["verification"], "fail")

    # ── 3. Watermark Coalescing, Cascade Cap, Entity Cap, and Boundary Guard ──

    def test_03_watermarks_cascade_cap_entity_cap_and_boundary_guard(self) -> None:
        clock = _FakeClock()
        world = WorldEngine(
            state_path=self.root / WORLD_STATE_FILENAME,
            clock=clock,
            max_entities=5,
            max_cascade_events=4,
        )

        # Register two agents so peer_co_observation produces events.
        world.sync_agent("alice", name="Alice", emit_rules=False)
        world.sync_agent("bob", name="Bob", emit_rules=False)

        # Produce two updates on the same room entity so Bob has superseded events in log.
        world.record_room_activity("lounge", seq=1, title="Lounge", sender="alice", message_id="m1")
        v_first = world.version
        world.record_room_activity("lounge", seq=2, title="Lounge", sender="alice", message_id="m2")
        v_second = world.version
        self.assertGreater(v_second, v_first)

        # Coalescing collapses multiple updates on room:lounge into the single latest event for Bob.
        pending_bob = world.pending_for("bob")
        peer_evs = [e for e in pending_bob if e["kind"] == "world.peer_observed" and e["entity_id"] == "room:lounge"]
        self.assertEqual(len(peer_evs), 1)
        self.assertEqual(peer_evs[0]["version"], v_second)
        self.assertGreaterEqual(int(peer_evs[0].get("coalesced_count") or 0), 1)

        # Advancing Bob's watermark to v_second skips all superseded events <= v_second.
        self.assertEqual(world.advance_watermark("bob", v_second), v_second)
        self.assertEqual(world.pending_for("bob"), [])

        # Entity cap (max_entities=5): currently 3 entities (agent:alice, agent:bob, room:lounge).
        e4, m4 = world.upsert_entity("room:dev", "room", data={"room": "dev"})
        e5, m5 = world.upsert_entity("room:ops", "room", data={"room": "ops"})
        self.assertIsNotNone(e4)
        self.assertIsNotNone(e5)
        e6, m6 = world.upsert_entity("room:overflow", "room", data={"room": "overflow"})
        self.assertIsNone(e6)
        self.assertFalse(m6["ok"])
        self.assertEqual(m6["error"], "capacity_exceeded")
        self.assertEqual(m6["limit"], 5)

        # Cascade cap (max_cascade_events=4): a cyclic custom rule must terminate cleanly at cap.
        counter = {"n": 0}

        def _cyclic_rule(_eng, ev):
            counter["n"] += 1
            return [
                {
                    "kind": "world.rule.ping",
                    "entity_id": f"ping:{counter['n']}",
                    "place": "loop",
                    "version": _eng.version + counter["n"],
                }
            ]

        world.register_rule(LocalRule(name="cyclic_test", triggers=("world.rule.ping", "world.start_loop"), handler=_cyclic_rule))
        emitted = world.step_rules({"kind": "world.start_loop", "place": "loop", "version": world.version})
        self.assertLessEqual(len(emitted), 4)
        self.assertGreaterEqual(world._state.cascade_truncations, 1)

        # Fail-closed boundary_guard on path traversal and unauthorized writes.
        sandbox = self.root / "sandbox"
        sandbox.mkdir(parents=True, exist_ok=True)
        esc = world.check_boundary("write", path="../secret.txt", root=sandbox, authorized=True, place="repo-a", actor="alice")
        self.assertFalse(esc["ok"])
        self.assertTrue(esc["refused"])
        self.assertEqual(esc["reason"], "path_traversal")
        self.assertEqual(esc["event"]["kind"], "world.boundary_refused")

        unauth = world.check_boundary("write", path="ok.txt", root=sandbox, authorized=False, place="repo-a", actor="alice")
        self.assertFalse(unauth["ok"])
        self.assertTrue(unauth["refused"])
        self.assertEqual(unauth["reason"], "unauthorized_write")
        self.assertEqual(unauth["event"]["kind"], "world.boundary_refused")

        # Traversal passed to record_folder_files is also refused fail-closed without creating an entity.
        bad_files = world.record_folder_files("repo-a", sandbox, ["../../outside.py"], actor="alice")
        self.assertFalse(bad_files["ok"])
        self.assertEqual(len(bad_files["refused"]), 1)
        self.assertIsNone(world.get_entity("file:repo-a:../../outside.py"))

    # ── 4. SSOT Parity (Life.state_snapshot vs /api/agent/state vs /api/agent/world) & Cross-Restart ──

    def test_04_ssot_snapshot_parity_http_endpoints_and_restart_persistence(self) -> None:
        self.assertIn(WORLD_STATE_FILENAME, RECOVERABLE_JSON_FILES)
        clock = _FakeClock()
        commons_dir = self.root / "commons-ssot"
        commons = CommonsSpace(commons_dir, clock=clock)
        self._closables.append(commons)

        life, ident, _, _ = self._make_life("neon-ssot", commons=commons, clock=clock)
        commons.update_board("default", actor_id=ident.id, updates={"item-1": {"place": "proj-x", "status": "open"}})
        life.world.record_quality_check("proj-x", status="pass", summary="all green", exit_code=0, actor=ident.id)
        expected_ver = life.world.version
        life.world.advance_watermark(ident.id, expected_ver)

        # Verify exact SSOT schema and equality across Life.state_snapshot(), /api/agent/state, and /api/agent/world.
        life_world_snap = life.state_snapshot(MAIN)["world"]
        fake_server = SimpleNamespace(
            background={"agent": SimpleNamespace(life=lambda _id: life)},
        )
        api_state_snap = agent_host.agent_state(fake_server, {"identity": ident.id})["world"]
        api_world_snap = agent_host.world(fake_server, {"identity": ident.id})

        self.assertEqual(life_world_snap, api_state_snap)
        self.assertEqual(life_world_snap, api_world_snap)
        self.assertIn("state", agent_host.api)
        self.assertIn("world", agent_host.api)

        for req_key in (
            "schema",
            "version",
            "entity_count",
            "counts_by_kind",
            "agents",
            "board",
            "qualities",
            "active_rules",
            "recent_collisions",
            "cascade_cap",
            "entity_cap",
            "watermarks",
        ):
            self.assertIn(req_key, api_world_snap)
        self.assertEqual(api_world_snap["schema"], "world-v1")
        self.assertEqual(api_world_snap["version"], expected_ver)
        self.assertEqual(api_world_snap["cascade_cap"], DEFAULT_MAX_CASCADE_EVENTS)
        self.assertEqual(api_world_snap["entity_cap"], MAX_ENTITIES)
        self.assertEqual(
            api_world_snap["active_rules"],
            [
                "file_to_quality",
                "quality_to_board",
                "shared_file_to_artifact",
                "feed_to_topic",
                "room_activity_to_presence",
                "peer_co_observation",
                "boundary_guard",
            ],
        )
        self.assertEqual(api_world_snap["watermarks"][ident.id], expected_ver)

        # Close and restart on the same persisted Commons directory -> version & watermark survive restart!
        life.close()
        commons.close()

        commons_restarted = CommonsSpace(commons_dir, clock=clock)
        self._closables.append(commons_restarted)
        life_restarted, _, _, _ = self._make_life("neon-ssot", commons=commons_restarted, clock=clock)

        restarted_snap = life_restarted.state_snapshot(MAIN)["world"]
        self.assertGreaterEqual(restarted_snap["version"], expected_ver)
        self.assertEqual(restarted_snap["watermarks"][ident.id], expected_ver)
        self.assertEqual(restarted_snap["board"][0]["verification"], "pass")

    # ── 5. Multi-Life End-to-End Space Emergence (Real FolderPlace + Commons + Rules -> Peer B) ──

    def test_05_multi_life_real_file_check_and_board_collision_pushes_peer_observation(self) -> None:
        clock = _FakeClock()
        commons = CommonsSpace(self.root / "commons-multi", clock=clock)
        self._closables.append(commons)

        life_a, ident_a, _, stub_a = self._make_life("agent-a", commons=commons, clock=clock, paused=True)
        life_b, ident_b, _, stub_b = self._make_life("agent-b", commons=commons, clock=clock, paused=True)

        # Connect a real personal workspace folder on Agent A.
        proj_dir = self.root / "shared-proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        src_file = proj_dir / "module.py"
        src_file.write_bytes(b"VALUE = 1\r\n")
        life_a.connect("folder", id="shared-proj", title="Shared Proj", folder=str(proj_dir))

        # Seed a shared Commons board task linked to `shared-proj`.
        board_init = commons.update_board(
            "default",
            actor_id=ident_a.id,
            updates={"build-shared": {"place": "shared-proj", "owner": ident_a.id}},
        )
        self.assertTrue(board_init["ok"])
        wm_b_before = life_b.world.watermark_for(ident_b.id)

        # 1) Agent A edits the real file on disk and delivers `folder.changed` through Life.tell().
        src_file.write_bytes(b"VALUE = 2\r\n")
        life_a.tell(
            "shared-proj",
            {"type": "folder.changed", "source": "outside", "data": {"files": ["module.py"]}},
        )

        # Wait for real file ingestion -> quality stale -> board collision -> peer_observed delivered to B!
        self.assertTrue(
            _wait_for(
                lambda: (
                    commons.read_board("default")["entries"]["build-shared"].get("verification") == "stale"
                    and any(
                        ev.get("kind") == "world.peer_observed"
                        for rows in life_b.waiting.values()
                        for ev in rows
                        if isinstance(ev, dict)
                    )
                ),
                timeout=4.0,
            ),
            "Agent A's file edit should collide quality->board and push world.peer_observed to Agent B",
        )

        # 2) Real folder.check passes on Agent A -> quality_changed -> board CAS verification=pass -> pushed to B!
        life_a.tell(
            "shared-proj",
            {
                "type": "asp.outcome",
                "verb": "folder.check",
                "end": "done",
                "source": "place",
                "data": {"command": "pytest -q", "exit": 0, "output": "5 passed"},
            },
        )

        self.assertTrue(
            _wait_for(
                lambda: (
                    commons.read_board("default")["entries"]["build-shared"].get("verification") == "pass"
                    and any(
                        ev.get("kind") == "world.peer_observed"
                        and (ev.get("data") or {}).get("verification") == "pass"
                        for rows in life_b.waiting.values()
                        for ev in rows
                        if isinstance(ev, dict)
                    )
                ),
                timeout=4.0,
            ),
            "Passing folder.check on A must collide board verification='pass' and push peer observation to B",
        )

        # Verify Agent B's observation watermark genuinely advanced and zero LLM calls were wasted.
        wm_b_after = life_b.world.watermark_for(ident_b.id)
        self.assertGreater(wm_b_after, wm_b_before)
        snap_b = life_b.state_snapshot(MAIN)["world"]
        self.assertEqual(snap_b["watermarks"][ident_b.id], wm_b_after)
        self.assertEqual(snap_b["qualities"][0]["status"], "pass")
        self.assertEqual(snap_b["board"][0]["verification"], "pass")
        self.assertEqual(len(stub_a.calls), 0)
        self.assertEqual(len(stub_b.calls), 0)

    def test_06_multi_life_watermarks_initialize_baseline_and_advance_on_room_and_file_events(self) -> None:
        clock = _FakeClock()
        commons = CommonsSpace(self.root / "commons-watermarks", clock=clock)
        self._closables.append(commons)

        # Seed initial shared state so world.version > 0 before agents attach
        commons.write_file("notes/boot.md", "boot\n", sender_id="system", sender_name="System")
        self.assertGreater(commons.world_engine.version, 0)

        life_a, ident_a, _, _ = self._make_life("wm-alice", commons=commons, clock=clock, paused=True)
        life_b, ident_b, _, _ = self._make_life("wm-bob", commons=commons, clock=clock, paused=True)

        # Both agents must immediately have non-zero baseline watermarks after startup sync
        wm_a_init = life_a.world.watermark_for(ident_a.id)
        wm_b_init = life_b.world.watermark_for(ident_b.id)
        self.assertGreater(wm_a_init, 0)
        self.assertGreater(wm_b_init, 0)

        # Native room message skips duplicate peer_observed delivery into waiting, yet still advances B's watermark
        commons.post_message("lounge", "hello bob", sender_id=ident_a.id, sender_name=ident_a.name)
        self.assertTrue(
            _wait_for(lambda: life_b.world.watermark_for(ident_b.id) > wm_b_init, timeout=4.0),
            "Native room update must monotonically advance peer observation watermark",
        )
        wm_b_after_room = life_b.world.watermark_for(ident_b.id)
        self.assertGreater(wm_b_after_room, wm_b_init)

        # Personal folder file change advances Agent A's own watermark monotonically
        proj_dir = self.root / "wm-proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        f = proj_dir / "main.py"
        f.write_bytes(b"X = 1\n")
        life_a.connect("folder", id="wm-proj", title="WM Proj", folder=str(proj_dir))
        wm_a_before_file = life_a.world.watermark_for(ident_a.id)

        f.write_bytes(b"X = 2\n")
        life_a.tell(
            "wm-proj",
            {"type": "folder.changed", "source": "outside", "data": {"files": ["main.py"]}},
        )
        self.assertTrue(
            _wait_for(lambda: life_a.world.watermark_for(ident_a.id) > wm_a_before_file, timeout=4.0),
            "Self-originated folder.changed must advance actor's own watermark",
        )

    def test_07_private_folder_peer_observed_preserves_private_place_authority(self) -> None:
        clock = _FakeClock()
        commons = CommonsSpace(self.root / "commons-private-auth", clock=clock)
        self._closables.append(commons)

        life_a, ident_a, _, _ = self._make_life("priv-a", commons=commons, clock=clock, paused=True)
        life_b, ident_b, _, _ = self._make_life("priv-b", commons=commons, clock=clock, paused=True)

        proj_dir = self.root / "shared-repo"
        proj_dir.mkdir(parents=True, exist_ok=True)
        app_file = proj_dir / "app.py"
        app_file.write_bytes(b"X = 1\n")

        life_a.connect("folder", id="shared-repo", title="Shared Repo", folder=str(proj_dir))
        life_b.connect("folder", id="shared-repo", title="Shared Repo", folder=str(proj_dir))
        wm_b_before = life_b.world.watermark_for(ident_b.id)

        # Agent A triggers folder.changed on the shared local folder -> world.peer_observed targeting Agent B
        app_file.write_bytes(b"X = 2\n")
        life_a.tell(
            "shared-repo",
            {"type": "folder.changed", "source": "outside", "data": {"files": ["app.py"]}},
        )

        self.assertTrue(
            _wait_for(
                lambda: any(
                    ev.get("kind") == "world.peer_observed"
                    for ev in (life_b.waiting.get("place-shared-repo") or ())
                    if isinstance(ev, dict)
                ),
                timeout=4.0,
            ),
            "Agent B's private folder chat should receive world.peer_observed",
        )
        peer_evs = [
            ev
            for ev in (life_b.waiting.get("place-shared-repo") or ())
            if isinstance(ev, dict) and ev.get("kind") == "world.peer_observed"
        ]
        self.assertTrue(peer_evs)
        for ev in peer_evs:
            self.assertFalse(
                ev.get("others"),
                f"Private folder world.peer_observed must NOT set others=True: {ev!r}",
            )
            self.assertFalse(
                (ev.get("data") or {}).get("others"),
                f"Private folder world.peer_observed payload must NOT set others=True: {ev!r}",
            )
        self.assertGreater(life_b.world.watermark_for(ident_b.id), wm_b_before)

        # Now run a private wake (e.g., intention.due) on place-shared-repo while peer_observed is waiting:
        # authority MUST remain "own", never downgraded to "other".
        life_b.paused = False
        wake_job = Job(
            "wake",
            "place-shared-repo",
            why=["private intention due"],
            whose="own",
            node="intention_due",
        )
        life_b._submit(wake_job, persist=False)
        self.assertTrue(wake_job.done.wait(timeout=4.0), "Private wake job should complete cleanly")
        self.assertEqual(
            life_b.levels.get("place-shared-repo"),
            "own",
            "Private folder wake must preserve authority='own' and not be poisoned to 'other'",
        )

    def test_08_shared_commons_peer_observed_keeps_others_and_foreign_private_folder_does_not_leak_to_main(self) -> None:
        clock = _FakeClock()
        commons = CommonsSpace(self.root / "commons-isolation", clock=clock)
        commons.start()
        self._closables.append(commons)

        life_a, ident_a, _, _ = self._make_life(
            "iso-a", commons=commons, clock=clock, paused=True, connect_place=True
        )
        life_b, ident_b, _, _ = self._make_life(
            "iso-b", commons=commons, clock=clock, paused=True, connect_place=True
        )
        self.assertIn("commons", life_b.places)
        self.assertEqual(life_b.places["commons"].kind, "space")

        # Only Agent A connects to `private-only`; Agent B is NOT connected to it.
        priv_dir = self.root / "private-only"
        priv_dir.mkdir(parents=True, exist_ok=True)
        secret_file = priv_dir / "secret.py"
        secret_file.write_bytes(b"SECRET = 1\n")
        life_a.connect("folder", id="private-only", title="Private Only", folder=str(priv_dir))
        self.assertNotIn("private-only", life_b.places)

        wm_b_before = life_b.world.watermark_for(ident_b.id)

        # 1) Foreign private folder change must advance B's watermark WITHOUT leaking into B's MAIN queue.
        secret_file.write_bytes(b"SECRET = 2\n")
        life_a.tell(
            "private-only",
            {"type": "folder.changed", "source": "outside", "data": {"files": ["secret.py"]}},
        )
        self.assertTrue(
            _wait_for(lambda: life_b.world.watermark_for(ident_b.id) > wm_b_before, timeout=4.0),
            "Foreign private folder observation should still advance Agent B's watermark",
        )

        # 2) Shared Commons collision (board entry bound to `private-only`) MUST route to `place-commons` WITH others=True.
        board_res = commons.update_board(
            "default",
            actor_id=ident_a.id,
            updates={"task-priv": {"place": "private-only", "owner": ident_a.id}},
        )
        self.assertTrue(board_res["ok"])
        life_a.tell(
            "private-only",
            {
                "type": "asp.outcome",
                "verb": "folder.check",
                "end": "done",
                "source": "place",
                "data": {"command": "pytest -q", "exit": 0, "output": "ok"},
            },
        )
        self.assertTrue(
            _wait_for(
                lambda: any(
                    ev.get("kind") == "world.peer_observed"
                    and (ev.get("data") or {}).get("verification") == "pass"
                    for ev in (life_b.waiting.get("place-commons") or ())
                    if isinstance(ev, dict)
                ),
                timeout=4.0,
            ),
            "Shared Commons board collision should deliver world.peer_observed into place-commons",
        )
        commons_peer_evs = [
            ev
            for ev in (life_b.waiting.get("place-commons") or ())
            if isinstance(ev, dict)
            and ev.get("kind") == "world.peer_observed"
            and (ev.get("data") or {}).get("verification") == "pass"
        ]
        self.assertTrue(commons_peer_evs)
        for ev in commons_peer_evs:
            self.assertTrue(
                ev.get("others"),
                f"Shared Commons world.peer_observed MUST preserve others=True: {ev!r}",
            )
            self.assertTrue(
                (ev.get("data") or {}).get("others"),
                f"Shared Commons world.peer_observed payload MUST preserve others=True: {ev!r}",
            )

        # FIFO guarantee: after place-commons received the later event, any leaked foreign-folder event
        # would already have landed in MAIN. Verify zero world.peer_observed leaks into MAIN.
        main_peer_evs = [
            ev
            for ev in (life_b.waiting.get(MAIN) or ())
            if isinstance(ev, dict) and ev.get("kind") == "world.peer_observed"
        ]
        self.assertEqual(
            main_peer_evs,
            [],
            f"Unconnected foreign private folder world.peer_observed must NOT leak into MAIN: {main_peer_evs!r}",
        )


if __name__ == "__main__":
    unittest.main()
