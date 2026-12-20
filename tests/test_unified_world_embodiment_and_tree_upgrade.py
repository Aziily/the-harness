"""Contract & regression tests for Phase 4 Ghost Bot upgrade:
1. Unified World resident embodiment: 0-LLM `body` Behavior Tree leaves sync directly
   to `CommonsSpace` member body state and `Life.state_snapshot()["body"]` without any
   LLM call or self-wake storm.
2. Unified raw-byte SHA-256 across Windows CRLF/LF shared files in `CommonsSpace`.
3. Atomic shared board CAS (`expected_version`, `claim_if_unclaimed`), unbounded board
   entries, and the per-update cascade bound (`max_cascade_events`) in `CommonsSpace` and `Place`.
4. Lossless `4plane-v1` -> `4plane-v2` Behavior Tree upgrade (`cognitive_branches`
   modulated selector, `body_idle_settle`, `evolution_blank_maintenance`) preserving
   100% of custom nodes, verified backups, Git cleanliness, and byte-exact rollback.
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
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
from harness_agent.memory.experience import ExperienceStream
from harness_agent.memory.state import Identity
from harness_agent.places.chats import MAIN
from harness_agent.places.commons import CommonsFileConflict, CommonsSpace
from harness_agent.places.places import Place
from harness_agent.runtime.life import Life
from harness_agent.tree import migration
from harness_agent.tree.reactions import SUCCESS, Tree
from harness_agent.tree.tree_git import T_MIN_HARD_NODES, write_node_file


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class _CountingStubModel:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.model = "stub-phase4"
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


class TestUnifiedWorldEmbodimentAndTreeUpgrade(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="harness_p4_world_")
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

    def _make_life(self, name: str = "neon-p4"):
        clock = _FakeClock()
        ident = Identity(name)
        ident.set_setting("daily_budget", 0.0)
        commons = CommonsSpace(self.root / f"commons-{name}", clock=clock)
        self._closables.append(commons)
        stub = _CountingStubModel()
        life = Life(
            ident,
            model=lambda *_a, **_k: stub,
            clock=clock,
            orient_on_start=False,
            commons_space=commons,
        )
        life.start()
        life.attach_commons(commons, connect_place=False)
        life.paused = True
        self._closables.append(life)
        return life, ident, commons, clock, stub

    # ── 1. 0-LLM Body Frame Embodiment Sync & Zero Self-Wake Storm ──

    def test_01_zero_llm_body_leaf_syncs_commons_and_snapshot_without_self_wake(self) -> None:
        life, ident, commons, clock, stub = self._make_life("body-sync")
        hook_calls: list[dict] = []
        life.hooks["body"] = lambda chat, frame, ev, taken: hook_calls.append(
            {"chat": chat, "frame": dict(frame), "node": taken.get("node")}
        )

        # An idle event can now select a resting posture at baseline drive.
        idle_ev = {"kind": "world.idle", "scope": "internal", "time": clock(), "data": {}}
        resting_view = life._view(idle_ev, chat=MAIN, now=clock())
        resting_res = life.tree.judge_tick(resting_view, record_use=False)
        resting_nodes = [t["node"] for t in resting_res.taken]
        self.assertIn("body_idle_settle", resting_nodes)

        # A higher drive still routes the posture through the same runtime hook.
        life.tree.dynamics.set_slow_weight("body_idle_settle", 1.35, now=clock())
        driven_view = life._view(idle_ev, chat=MAIN, now=clock())
        driven_res = life.tree.judge_tick(driven_view, record_use=True)
        self.assertEqual(driven_res.status, SUCCESS)
        self.assertIsNotNone(driven_res.primary)
        self.assertEqual(driven_res.primary["node"], "body_idle_settle")
        self.assertIn("body", driven_res.primary["answer"])

        # Execute through Life._answer (the exact 0-LLM runtime path)
        ok = life._answer(MAIN, driven_res.primary, idle_ev, view=driven_view)
        self.assertTrue(ok)
        self.assertEqual(len(stub.calls), 0, "0-LLM body leaf must never call the model")
        self.assertEqual(len(hook_calls), 1)
        self.assertEqual(hook_calls[0]["node"], "body_idle_settle")

        # Verify Life.state_snapshot()["body"] and CommonsSpace member embodiment stay aligned
        snap = life.state_snapshot(MAIN)
        self.assertIsInstance(snap["body"], dict)
        self.assertEqual(snap["body"]["mood"], "calm")
        self.assertEqual(snap["body"]["activity"], "idle")
        self.assertEqual(snap["body"]["gesture"], "rest")
        self.assertEqual(snap["body"]["note"], "")

        body_in_commons = commons.get_resident_body(ident.id)
        self.assertIsNotNone(body_in_commons)
        self.assertEqual(body_in_commons["mood"], "calm")
        self.assertEqual(body_in_commons["activity"], "idle")
        self.assertEqual(body_in_commons["gesture"], "rest")
        self.assertIn(ident.id, commons.list_resident_bodies())

        room_view = commons.read_room("lounge")
        me = next(m for m in room_view["members"] if m["id"] == ident.id)
        self.assertEqual(me["body"]["mood"], "calm")
        self.assertEqual(me["body"]["gesture"], "rest")

        # Repeated identical body update is a no-op (`changed=False`)
        repeat = commons.update_resident_body(ident.id, {"mood": "calm", "activity": "idle", "gesture": "rest"})
        self.assertFalse(repeat["changed"])

        # Delivering a `commons.body` event back into Life.tell must NEVER cause a self-wake loop!
        life.paused = False
        queued_before = sum(len(q) for q in life.queues.values())
        life.tell(
            "commons",
            {
                "type": "commons.body",
                "source": "outside",
                "data": {
                    "sender": ident.id,
                    "name": ident.name,
                    "body": body_in_commons,
                    "mediated": False,
                    "warrants_wake": False,
                    "others": True,
                },
            },
        )
        queued_after = sum(len(q) for q in life.queues.values())
        self.assertEqual(queued_after, queued_before)
        self.assertEqual(len(stub.calls), 0)

    # ── 2. Windows CRLF Raw-Byte SHA-256 Unification ──

    def test_02_commons_shared_file_raw_byte_sha256_consistent_under_crlf(self) -> None:
        commons = CommonsSpace(self.root / "commons-crlf")
        self._closables.append(commons)

        # Write raw CRLF bytes directly to disk (simulating Windows editor / git checkout)
        crlf_bytes = b"line one\r\nline two\r\n"
        rel = "notes/win-crlf.md"
        target = commons.files_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(crlf_bytes)

        expected_raw_sha = hashlib.sha256(crlf_bytes).hexdigest()
        lf_only_sha = hashlib.sha256(crlf_bytes.replace(b"\r\n", b"\n")).hexdigest()
        self.assertNotEqual(expected_raw_sha, lf_only_sha)

        read_res = commons.read_file(rel)
        self.assertEqual(read_res["sha256"], expected_raw_sha)
        self.assertEqual(read_res["size"], len(crlf_bytes))
        self.assertEqual(read_res["content"], "line one\r\nline two\r\n")

        # Stale LF-translated SHA must fail CAS without mutating disk bytes
        with self.assertRaises(CommonsFileConflict) as ctx:
            commons.write_file(
                rel,
                "should not overwrite\n",
                sender_id="neon",
                sender_name="Neon",
                expected_sha=lf_only_sha,
            )
        self.assertEqual(ctx.exception.current_sha, expected_raw_sha)
        self.assertEqual(target.read_bytes(), crlf_bytes)

        # Exact raw-byte SHA from read_file succeeds and preserves exact UTF-8 bytes written
        new_text = "line one\r\nline two updated\r\n"
        write_res = commons.write_file(
            rel,
            new_text,
            sender_id="neon",
            sender_name="Neon",
            expected_sha=read_res["sha256"],
        )
        new_disk_bytes = target.read_bytes()
        self.assertEqual(new_disk_bytes, new_text.encode("utf-8"))
        self.assertEqual(write_res["sha256"], hashlib.sha256(new_disk_bytes).hexdigest())
        self.assertEqual(commons.read_file(rel)["sha256"], write_res["sha256"])

    # ── 3. Atomic Shared Board CAS, Atomic Claim & Conservation Caps ──

    def test_03_shared_board_atomic_cas_claim_and_conservation_caps(self) -> None:
        clock = _FakeClock()
        commons = CommonsSpace(
            self.root / "commons-board",
            clock=clock,
            max_cascade_events=3,
        )
        self._closables.append(commons)

        # Initial empty board starts at version 0
        b0 = commons.read_board("sprint")
        self.assertEqual(b0["board_id"], "sprint")
        self.assertEqual(b0["version"], 0)
        self.assertEqual(b0["entries"], {})

        # Optimistic CAS write succeeds at expected_version=0 -> version=1
        u1 = commons.update_board(
            "sprint",
            actor_id="neon",
            updates={"task-1": {"status": "open", "note": "build phase 4"}},
            expected_version=0,
        )
        self.assertTrue(u1["ok"])
        self.assertEqual(u1["version"], 1)

        # Stale expected_version=0 returns structured conflict error without overwriting
        stale = commons.update_board(
            "sprint",
            actor_id="opus",
            updates={"task-1": {"status": "clobbered"}},
            expected_version=0,
        )
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["error"], "conflict")
        self.assertEqual(stale["reason"], "version_mismatch")
        self.assertEqual(stale["expected_version"], 0)
        self.assertEqual(stale["current_version"], 1)
        self.assertEqual(commons.read_board("sprint")["entries"]["task-1"]["status"], "open")

        # Atomic claim_if_unclaimed prevents concurrent double-claim
        c1 = commons.update_board(
            "sprint",
            actor_id="neon",
            updates={"task-1": {"status": "in_progress"}},
            expected_version=1,
            claim_key="task-1",
            claim_if_unclaimed=True,
        )
        self.assertTrue(c1["ok"])
        self.assertEqual(c1["version"], 2)
        self.assertEqual(c1["claimed_by"], "neon")

        c2 = commons.update_board(
            "sprint",
            actor_id="opus",
            updates={"task-1": {"status": "stolen"}},
            claim_key="task-1",
            claim_if_unclaimed=True,
        )
        self.assertFalse(c2["ok"])
        self.assertEqual(c2["error"], "conflict")
        self.assertEqual(c2["reason"], "already_claimed")
        self.assertEqual(c2["claimed_by"], "neon")
        self.assertEqual(commons.read_board("sprint")["version"], 2)
        self.assertEqual(commons.read_board("sprint")["entries"]["task-1"]["claimed_by"], "neon")

        # Board-level claim_if_unclaimed also rejects second claimant
        bc1 = commons.update_board("lockboard", actor_id="neon", claim_if_unclaimed=True)
        self.assertTrue(bc1["ok"])
        self.assertEqual(bc1["claimed_by"], "neon")
        bc2 = commons.update_board("lockboard", actor_id="opus", claim_if_unclaimed=True)
        self.assertFalse(bc2["ok"])
        self.assertEqual(bc2["reason"], "already_claimed")
        self.assertEqual(bc2["claimed_by"], "neon")

        # Unbounded world: a board takes any number of entries, never refused for size
        fill = commons.update_board(
            "sprint",
            actor_id="neon",
            updates={"task-2": {"s": 2}, "task-3": {"s": 3}, "task-4": {"s": 4}},
            expected_version=2,
        )
        self.assertTrue(fill["ok"])
        self.assertEqual(fill["entry_count"], 4)

        more = commons.update_board(
            "sprint",
            actor_id="neon",
            updates={f"task-{i}": {"s": i} for i in range(5, 300)},
            expected_version=fill["version"],
        )
        self.assertTrue(more["ok"])
        self.assertEqual(more["entry_count"], 299)
        self.assertNotIn("max_board_entries", more)
        self.assertFalse(hasattr(commons, "capacity_rejections"))
        self.assertEqual(commons.read_board("sprint")["entry_count"], 299)

        # Conservation cap: max_cascade_events=3 bounds single-wave broadcast
        emitted_log: list[tuple[str, dict]] = []
        commons._emit_asp = lambda ev_type, data, source=None: emitted_log.append((ev_type, dict(data)))
        truncations_before = commons.cascade_truncations  # the 295-entry update above is itself a capped wave
        casc = commons.update_board(
            "sprint",
            actor_id="neon",
            updates={"task-2": {"s": 22}},
            cascade_events=[{"type": "commons.board_updated", "seq": i} for i in range(7)],
        )
        self.assertTrue(casc["ok"])
        self.assertEqual(casc["emitted_events"], 3)
        self.assertTrue(casc["cascade_truncated"])
        self.assertEqual(casc["truncated_events"], 4)
        self.assertEqual(len(emitted_log), 3)
        self.assertEqual(commons.cascade_truncations, truncations_before + 1)

        # Place thin conservation boundary caps
        place = Place(
            {"id": "arena", "kind": "space", "max_cascade_events": 3},
            tell=lambda *_a, **_k: None,
        )
        bounded, trunc = place.bound_cascade_events(list(range(10)))
        self.assertEqual(bounded, [0, 1, 2])
        self.assertEqual(trunc, 7)
        self.assertEqual(place.cascade_truncations, 1)
        self.assertFalse(hasattr(place, "check_entity_capacity"))

    # ── 4. Lossless 4plane-v1 -> 4plane-v2 Tree Upgrade Preserving All Custom Nodes ──

    def test_04_lossless_4plane_v1_to_v2_upgrade_preserves_35_custom_nodes_and_git_clean(self) -> None:
        ident = Identity("neon-v1-upgrade")
        tree = Tree(ident)
        tree_dir = ident.directory / "tree"

        # Simulate an existing production 4plane-v1 identity (has all 4plane-v1 nodes, lacks the v2 nodes)
        for v2_name in ("cognitive_branches", "body_idle_settle", "cognitive_world_probe", "evolution_blank_maintenance"):
            p = tree_dir / "nodes" / f"{v2_name}.json"
            if p.exists():
                p.unlink()

        # Add 35 realistic custom nodes: 20 under context_assembly + 15 under dispatch
        for i in range(20):
            write_node_file(
                tree_dir,
                {
                    "name": f"custom_ctx_rule_{i:02d}",
                    "parent": "context_assembly",
                    "order": 300.0 + i,
                    "kind": "leaf",
                    "invariant": "soft",
                    "enabled": True,
                    "about": f"custom context rule {i}",
                    "when": {"all": [{"fact": "chat_others", "is": False}, {"action": "respond"}]},
                    "do": {"inject": {"text": f"custom situated rule {i}"}},
                },
            )
        for i in range(15):
            write_node_file(
                tree_dir,
                {
                    "name": f"custom_dispatch_rule_{i:02d}",
                    "parent": "dispatch",
                    "order": 310.0 + i * 2.0,
                    "kind": "leaf",
                    "invariant": "soft",
                    "enabled": True,
                    "about": f"custom dispatch rule {i}",
                    "when": {"all": [{"event": "custom.signal"}, {"fact": f"custom_k_{i}", "is": True}]},
                    "do": {"nothing": True},
                },
            )
        tree.git.commit_all("seed 4plane-v1 tree with 35 custom nodes", author="agent")

        # Seed real experience entries so render parity verifies live non-empty rendering
        stream = ExperienceStream(ident.directory)
        stream.append(
            chat="place-proj",
            place="project:proj",
            trust="private_owner",
            speaker="owner",
            speaker_role="owner",
            text="Private v1 context",
        )
        stream.append(
            chat="place-commons-room-lounge",
            place="#lounge",
            trust="local_commons",
            speaker="peer:opus",
            speaker_role="peer",
            text="Shared v1 room line",
        )

        pre_files = {
            p.relative_to(ident.directory).as_posix(): p.read_bytes()
            for p in sorted((tree_dir / "nodes").glob("*.json"))
        }

        # 1. doctor() detects 4plane-v2 upgrade available
        doc_before = migration.doctor(ident)
        self.assertTrue(doc_before["ok"])
        self.assertEqual(doc_before["schema_version"], "4plane-v2")
        self.assertEqual(doc_before["status"], "upgrade_available")
        self.assertEqual(doc_before["missing_planes"], [])
        self.assertEqual(
            doc_before["missing_nodes"],
            ["cognitive_branches", "body_idle_settle", "cognitive_world_probe", "evolution_blank_maintenance"],
        )
        self.assertEqual(doc_before["custom_node_count"], 35)
        self.assertTrue(doc_before["git_clean"])

        # 2. dry-run validates equivalence & parity with zero mutations
        dry = migration.upgrade(ident, dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["changed"])
        self.assertTrue(dry["selector_equivalent"])
        self.assertTrue(dry["render_parity_ok"])
        self.assertEqual(len(dry["preserved_custom_nodes"]), 35)
        self.assertEqual(migration.doctor(ident)["status"], "upgrade_available")

        # 3. apply upgrades losslessly with immutable verified backup + clean Git
        applied = migration.upgrade(ident, dry_run=False)
        self.assertTrue(applied["ok"])
        self.assertTrue(applied["changed"])
        self.assertEqual(applied["schema_version"], "4plane-v2")
        self.assertEqual(len(applied["preserved_custom_nodes"]), 35)
        backup_id = applied["backup_id"]
        self.assertTrue(backup_id)

        doc_after = migration.doctor(ident)
        self.assertTrue(doc_after["ok"])
        self.assertEqual(doc_after["status"], "current")
        self.assertTrue(doc_after["git_clean"])
        self.assertEqual(doc_after["missing_nodes"], [])
        self.assertEqual(doc_after["custom_node_count"], 35)
        self.assertIn(backup_id, doc_after["verified_backups"])

        # 4. Verify all 35 custom nodes, all T_MIN_HARD_NODES, and all 3 new 4plane-v2 nodes
        upgraded = Tree(ident)
        for hard_name in T_MIN_HARD_NODES:
            hn = upgraded.node(hard_name)
            self.assertIsNotNone(hn)
            self.assertEqual(hn["invariant"], "hard")

        for i in range(20):
            n = upgraded.node(f"custom_ctx_rule_{i:02d}")
            self.assertIsNotNone(n)
            self.assertEqual(n["parent"], "context_assembly")
            self.assertEqual(n["order"], 300.0 + i)
        for i in range(15):
            n = upgraded.node(f"custom_dispatch_rule_{i:02d}")
            self.assertIsNotNone(n)
            self.assertEqual(n["parent"], "dispatch")
            self.assertEqual(n["order"], 310.0 + i * 2.0)

        cb = upgraded.node("cognitive_branches")
        self.assertIsNotNone(cb)
        self.assertEqual(cb["kind"], "selector")
        self.assertEqual(cb["selection"], "modulated")
        self.assertEqual(cb["parent"], "dispatch")
        self.assertEqual(cb["invariant"], "soft")

        bis = upgraded.node("body_idle_settle")
        self.assertIsNotNone(bis)
        idle = upgraded.node("idle_fallback")
        self.assertEqual(idle["parent"], "dispatch")
        self.assertEqual(idle["selection"], "modulated")
        self.assertLess(cb["order"], upgraded.node("awake_own")["order"])
        self.assertGreater(idle["order"], upgraded.node("awake_own")["order"])
        self.assertEqual(bis["parent"], idle["name"])
        self.assertEqual(upgraded.node("cognitive_world_probe")["parent"], idle["name"])
        self.assertEqual(bis["invariant"], "soft")

        ebm = upgraded.node("evolution_blank_maintenance")
        self.assertIsNotNone(ebm)
        self.assertEqual(ebm["parent"], "self_maintenance")
        self.assertEqual(ebm["invariant"], "soft")

        # Verify evolution_blank_maintenance matches evolution.maintain_settled & split_counterexample
        for evo_kind in ("evolution.maintain_settled", "evolution.split_counterexample"):
            ev_res = upgraded.judge_tick(
                {"event": {"kind": evo_kind, "scope": "internal", "data": {}}, "facts": {"asleep": False}},
                record_use=False,
            )
            self.assertIn("evolution_blank_maintenance", [t["node"] for t in ev_res.taken])

        # Verify body_idle_settle fires under the modulated idle fallback when driven
        upgraded.dynamics.set_slow_weight("body_idle_settle", 1.35, now=1000.0)
        idle_res = upgraded.judge_tick(
            {"event": {"kind": "world.idle", "scope": "internal", "data": {}}, "facts": {"asleep": False}, "now": 1000.0},
            record_use=False,
        )
        self.assertEqual(idle_res.primary["node"], "body_idle_settle")
        self.assertEqual(idle_res.primary["answer"]["body"]["mood"], "calm")

        # 5. Byte-for-byte rollback restores exact pre-upgrade 4plane-v1 state
        rb = migration.rollback(ident, backup_id)
        self.assertTrue(rb["ok"])
        self.assertTrue(rb["verified_sha256"])
        post_rb_files = {
            p.relative_to(ident.directory).as_posix(): p.read_bytes()
            for p in sorted((tree_dir / "nodes").glob("*.json"))
        }
        self.assertEqual(pre_files, post_rb_files)
        self.assertEqual(migration.doctor(ident)["status"], "upgrade_available")


if __name__ == "__main__":
    unittest.main()
