"""Fail-before / pass-after regression tests for Windows SQLite lock resilience (Issue #726)."""

from __future__ import annotations

import gc
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for rel in ("src", "packages/agent", "packages/external-agents", "packages/workspace", "tests"):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

import helpers  # noqa: F401

from harness.sdk import SpendingLimit
from harness_agent.memory import state as agent_state
from harness_agent.places import chats as chats_module
from harness_agent.places.chats import MAIN, Chats
from harness_agent.runtime.life import Life, Service


class ChatsSqliteLockResilienceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home_dir = self.root / "home"
        self.data_dir = self.root / "data"
        self.home_dir.mkdir(parents=True)
        self.data_dir.mkdir(parents=True)
        patch = mock.patch.dict(os.environ, {
            "HARNESS_HOME": str(self.home_dir),
            "HARNESS_DATA": str(self.data_dir),
        })
        patch.start()
        self.addCleanup(patch.stop)

    def _make_identity(self, name: str = "lock-test") -> agent_state.Identity:
        ident = agent_state.Identity(name, root=self.root / "agents")
        self.addCleanup(lambda: chats_module.close_chats_under(ident.directory))
        return ident

    def test_db_busy_timeout_is_at_least_30s_and_wal_mode(self):
        ident = self._make_identity("busy-timeout")
        chats = Chats(ident)
        self.addCleanup(chats.close)
        conn = chats._db()
        busy_ms = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        self.assertGreaterEqual(busy_ms, 30000)
        self.assertEqual(journal_mode, "wal")

    def test_record_recovers_from_transient_write_lock_and_preserves_seq_and_tx_state(self):
        ident = self._make_identity("lock-recover")
        chats = Chats(ident)
        self.addCleanup(chats.close)
        chats._sqlite_busy_timeout_ms = 50
        chats._lock_retry_attempts = 8
        chats._lock_retry_base_sec = 0.04
        chats._lock_retry_max_sec = 0.08

        first = chats.record(MAIN, "user", text="before lock")
        self.assertEqual(first["seq"], 1)

        # Hold a real SQLite BEGIN IMMEDIATE write lock on a second connection and release mid-retry.
        locked = threading.Event()
        locker_errors: list[BaseException] = []

        def hold_and_release():
            conn = sqlite3.connect(str(chats.db_path), timeout=0.05, isolation_level=None)
            try:
                conn.execute("BEGIN IMMEDIATE")
                locked.set()
                time.sleep(0.18)
                conn.execute("ROLLBACK")
            except BaseException as exc:
                locker_errors.append(exc)
                locked.set()
            finally:
                conn.close()

        releaser = threading.Thread(target=hold_and_release, daemon=True)
        releaser.start()
        self.assertTrue(locked.wait(timeout=2.0))
        second = chats.record(MAIN, "reply", text="after transient lock")
        releaser.join(timeout=2.0)

        self.assertEqual(locker_errors, [])
        self.assertEqual(second["seq"], 2)
        self.assertFalse(chats._db().in_transaction)

        # Now hold a lock past retry exhaustion and verify no seq drift and clean transaction state.
        chats._lock_retry_attempts = 2
        chats._lock_retry_base_sec = 0.01
        chats._lock_retry_max_sec = 0.02
        locker = sqlite3.connect(str(chats.db_path), timeout=0.05, isolation_level=None)
        self.addCleanup(locker.close)
        locker.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(sqlite3.OperationalError):
                chats.record(MAIN, "reply", text="should fail while locked")
            self.assertFalse(chats._db().in_transaction)
            self.assertEqual(chats._seq.get(MAIN), 2)
        finally:
            locker.execute("ROLLBACK")

        third = chats.record(MAIN, "reply", text="contiguous after failed write")
        self.assertEqual(third["seq"], 3)
        self.assertFalse(chats._db().in_transaction)

    def test_concurrent_chats_instances_record_unique_contiguous_seqs(self):
        ident = self._make_identity("concurrent-chats")
        chats_a = Chats(ident)
        chats_b = Chats(ident)
        self.addCleanup(chats_a.close)
        self.addCleanup(chats_b.close)
        for inst in (chats_a, chats_b):
            inst._sqlite_busy_timeout_ms = 200
            inst._lock_retry_attempts = 12
            inst._lock_retry_base_sec = 0.01
            inst._lock_retry_max_sec = 0.05

        # Prime both instances so their cached _seq values start at the same number.
        seed = chats_a.record(MAIN, "user", text="seed")
        self.assertEqual(seed["seq"], 1)
        self.assertEqual(chats_b.last_seq(MAIN), 1)

        barrier = threading.Barrier(2)
        errors: list[BaseException] = []
        seqs: list[int] = []
        seqs_lock = threading.Lock()

        def worker(inst: Chats, tag: str, count: int):
            try:
                barrier.wait(timeout=5.0)
                for idx in range(count):
                    row = inst.record(MAIN, "reply", text=f"{tag}-{idx}")
                    with seqs_lock:
                        seqs.append(int(row["seq"]))
            except BaseException as exc:
                with seqs_lock:
                    errors.append(exc)

        t1 = threading.Thread(target=worker, args=(chats_a, "a", 15))
        t2 = threading.Thread(target=worker, args=(chats_b, "b", 15))
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)

        self.assertEqual(errors, [])
        self.assertEqual(sorted(seqs), list(range(2, 32)))

    def test_chats_context_manager_closes_connection(self):
        ident = self._make_identity("ctx-manager")
        with Chats(ident) as chats:
            chats.record(MAIN, "user", text="hello")
            self.assertIsNotNone(chats._conn)
        self.assertIsNone(chats._conn)

    def test_life_close_cleans_up_state_connection_and_lock_when_record_locked(self):
        ident = self._make_identity("life-close-locked")
        life = Life(ident)
        life.start()
        life.chats.record(MAIN, "user", text="prime db")
        self.assertIsNotNone(life.chats._conn)
        self.assertTrue(life.alive)

        with mock.patch.object(
            life.chats,
            "record",
            side_effect=sqlite3.OperationalError("database is locked"),
        ), mock.patch("harness_agent.runtime.life.release", wraps=agent_state.release) as release_mock:
            life.close()

        self.assertFalse(life.alive)
        self.assertIsNone(life.chats._conn)
        release_mock.assert_called_once_with(ident)
        # Identity lock was truly released so re-acquiring live() succeeds.
        ident.live()
        agent_state.release(ident)

    def test_life_start_survives_locked_timeline_record(self):
        ident = self._make_identity("life-start-locked")
        life = Life(ident)
        self.addCleanup(lambda: life.close() if life.alive else life.chats.close())

        buf = io.StringIO()
        with mock.patch.object(
            life.chats,
            "record",
            side_effect=sqlite3.OperationalError("database is locked"),
        ), mock.patch("sys.stdout", buf):
            life.start()

        self.assertTrue(life.alive)
        lines = [line for line in buf.getvalue().splitlines() if line.strip()]
        self.assertTrue(lines, "expected warning JSON line on stdout")
        payload = json.loads(lines[-1])
        self.assertEqual(payload.get("agent"), ident.id)
        self.assertIn("warn", payload)
        self.assertIn("database is locked", payload["warn"])

    def test_service_make_does_not_leak_duplicate_chats_handle(self):
        ident = self._make_identity("service-make-no-leak")
        server = SimpleNamespace(server_address=("127.0.0.1", 0), token="test-token")
        service = Service(server)
        self.addCleanup(service.close)

        gc.collect()
        life = service.make(ident)
        self.addCleanup(life.chats.close)
        gc.collect()

        target_root = (ident.directory / "sessions").resolve()
        with chats_module._OPEN_LOCK:
            matching = [
                inst for inst in chats_module._OPEN_CHATS
                if inst.root.resolve() == target_root
            ]
        self.assertEqual(len(matching), 1)
        self.assertIs(matching[0], life.chats)

    def test_learning_quietly_absorbs_locked_error_even_when_fallback_record_fails(self):
        ident = self._make_identity("learning-quietly-locked")
        life = Life(ident)
        self.addCleanup(life.chats.close)

        def boom():
            raise sqlite3.OperationalError("database is locked")

        def budget_boom():
            raise SpendingLimit("daily limit reached")

        with mock.patch.object(
            life.chats,
            "record",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            # Neither generic OperationalError nor SpendingLimit may escape _quietly.
            life.learning._quietly(boom)
            life.learning._quietly(budget_boom)


if __name__ == "__main__":
    unittest.main()
