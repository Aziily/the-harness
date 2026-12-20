"""Regression tests for identity-switch hot-path performance:
1. settings.SCHEMA caches package settings.toml discovery until packages_changed() or env change.
2. Identity.workspace_usage_bytes() caches for 30s and refreshes stale entries asynchronously."""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401
import harness  # noqa: F401
from harness import paths, settings


class SchemaCacheTests(unittest.TestCase):
    def test_schema_sections_cached_until_packages_changed(self):
        paths.packages_changed()
        self.addCleanup(paths.packages_changed)
        # Prime package discovery and schema cache once.
        _ = list(settings.SCHEMA)
        self.assertTrue(paths.packages_ready())

        with mock.patch.object(paths, "find", wraps=paths.find) as find_spy:
            for _ in range(10):
                _ = list(settings.SCHEMA)
                _ = settings.SCHEMA["agent"]
            self.assertEqual(find_spy.call_count, 0, "steady-state SCHEMA reads must not re-stat package roots")

            paths.packages_changed()
            _ = list(settings.SCHEMA)
            self.assertGreaterEqual(find_spy.call_count, 1, "packages_changed() must invalidate SCHEMA cache")


class WorkspaceUsageCacheTests(unittest.TestCase):
    def test_workspace_usage_stale_while_revalidate_and_force(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {"HARNESS_HOME": folder, "HARNESS_DATA": folder}):
            from harness_agent.memory.state import Identity

            ident = Identity("perf-ws")
            ws = ident.workspace_dir(create=True)
            (ws / "a.bin").write_bytes(b"x" * 100)

            self.assertEqual(ident.workspace_usage_bytes(), 100)

            # Write more bytes; within TTL cached value is returned without re-scanning.
            (ws / "b.bin").write_bytes(b"y" * 250)
            self.assertEqual(ident.workspace_usage_bytes(), 100)

            # Force scan returns exact updated bytes synchronously.
            self.assertEqual(ident.workspace_usage_bytes(force=True), 350)

            # Expire cache manually and write another file: non-forced call returns stale value
            # immediately and refreshes asynchronously in background.
            (ws / "c.bin").write_bytes(b"z" * 50)
            key, _, cached_val = ident._ws_usage_cache
            ident._ws_usage_cache = (key, time.monotonic() - 60.0, cached_val)

            gate = threading.Event()
            orig_scan = Identity._scan_workspace_bytes

            def slow_scan(path: Path) -> int:
                gate.wait(timeout=2.0)
                return orig_scan(path)

            with mock.patch.object(Identity, "_scan_workspace_bytes", staticmethod(slow_scan)):
                t0 = time.monotonic()
                stale = ident.workspace_usage_bytes()
                elapsed = time.monotonic() - t0
                self.assertEqual(stale, 350)
                self.assertLess(elapsed, 0.5, "stale cache hit must return immediately without blocking on scan")
                gate.set()

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and ident.workspace_usage_bytes() != 400:
                time.sleep(0.02)
            self.assertEqual(ident.workspace_usage_bytes(), 400)

            # Explicit invalidation forces synchronous recompute on next call.
            (ws / "d.bin").write_bytes(b"w" * 25)
            ident.invalidate_workspace_usage()
            self.assertEqual(ident.workspace_usage_bytes(), 425)


class ChatsSqlitePaginationAndSseTests(unittest.TestCase):
    def test_legacy_jsonl_migration_strips_model_request_messages_and_paginates(self):
        import json

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {"HARNESS_HOME": folder, "HARNESS_DATA": folder}):
            from harness_agent.places.chats import Chats, close_chats_under
            from harness_agent.memory.state import Identity

            ident = Identity("perf-sqlite")
            chats = Chats(ident)
            try:
                # Seed a legacy events.jsonl containing oversized model_request payloads + 550 records.
                ev_path = chats.folder("main") / "events.jsonl"
                huge_msg = [{"role": "user", "content": "X" * 50_000}]
                lines = []
                for i in range(1, 551):
                    if i % 5 == 0:
                        row = {"seq": i, "event": "model_request", "time": 1000.0 + i, "model": "test/m", "messages": huge_msg}
                    elif i % 2 == 1:
                        row = {"seq": i, "event": "user", "time": 1000.0 + i, "text": f"msg-{i}"}
                    else:
                        row = {"seq": i, "event": "reply", "time": 1000.0 + i, "text": f"reply-{i}"}
                    lines.append(json.dumps(row, ensure_ascii=False))
                ev_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

                # Initial page: latest 200 records, has_more=True, oldest_seq=351
                page1 = chats.read_page("main", limit=200, slim=True)
                self.assertEqual(len(page1["records"]), 200)
                self.assertTrue(page1["has_more"])
                self.assertEqual(page1["oldest_seq"], 351)
                self.assertEqual(page1["newest_seq"], 550)

                # SQLite DB must stay compact (oversized model_request.messages stripped during migration).
                db_bytes = chats.db_path.stat().st_size
                self.assertLess(db_bytes, 512_000, f"chats.db should not retain multi-MB model_request blobs (got {db_bytes})")

                # Walk backward via `before` cursor all the way to seq=1.
                page2 = chats.read_page("main", before=page1["oldest_seq"], limit=200, slim=True)
                self.assertEqual((len(page2["records"]), page2["has_more"], page2["oldest_seq"], page2["newest_seq"]),
                                 (200, True, 151, 350))
                page3 = chats.read_page("main", before=page2["oldest_seq"], limit=200, slim=True)
                self.assertEqual((len(page3["records"]), page3["has_more"], page3["oldest_seq"], page3["newest_seq"]),
                                 (150, False, 1, 150))

                # Forward incremental read at tail returns [] in O(1) without touching legacy events.jsonl again.
                ev_path_orig_open = Path.open
                open_calls = []

                def spy_open(p, *a, **kw):
                    if p.name == "events.jsonl":
                        open_calls.append(p)
                    return ev_path_orig_open(p, *a, **kw)

                with mock.patch.object(Path, "open", spy_open):
                    delta = chats.read_page("main", after=550, limit=0, slim=True)
                    self.assertEqual(delta["records"], [])
                    self.assertFalse(delta["has_more"])
                    self.assertEqual(open_calls, [], "migrated chats must never re-open legacy events.jsonl")

                # Cross-page reaction attached onto an older user message (seq=1) persists across `before` pagination.
                chats.react("main", "👍", target_seq=1, from_owner=True)
                old_page = chats.read_page("main", before=50, limit=50, slim=True)
                first_msg = next(r for r in old_page["records"] if r["seq"] == 1)
                self.assertEqual(len(first_msg.get("reactions") or []), 1)
                self.assertEqual(first_msg["reactions"][0]["reaction"], "👍")
            finally:
                chats.close()

    def test_event_driven_sse_timeout_does_not_read_disk_and_isolates_per_chat_notify(self):
        import io
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {"HARNESS_HOME": folder, "HARNESS_DATA": folder}):
            from harness_agent import host as agent_host
            from harness_agent.places.chats import Chats, close_chats_under
            from harness_agent.memory.state import Identity

            ident = Identity("perf-sse")
            chats = Chats(ident)
            try:
                other = chats.new("Other")
                chats.record("main", "user", text="hello")

                # Per-chat wait_chat_change ignores notifications from a different chat.
                seen = chats.chat_version("main")
                chats.notify(other)
                changed, after_other = chats.wait_chat_change("main", seen, timeout=0.05)
                self.assertFalse(changed, "notifying another chat must not wake main's event-driven SSE")
                self.assertEqual(after_other, seen)

                chats.notify("main")
                changed, after_main = chats.wait_chat_change("main", seen, timeout=0.2)
                self.assertTrue(changed)
                self.assertNotEqual(after_main, seen)

                # Simulate SSE handler: on timeout (`changed=False`), writes `: keepalive` without calling chats.read().
                read_calls = 0
                orig_read = chats.read

                def counting_read(*a, **kw):
                    nonlocal read_calls
                    read_calls += 1
                    return orig_read(*a, **kw)

                wait_calls = 0

                def fake_wait(chat_name, cur_seen, timeout=15.0):
                    nonlocal wait_calls
                    wait_calls += 1
                    if wait_calls == 1:
                        return False, cur_seen  # simulate idle timeout -> keepalive only
                    fake_life.alive = False
                    return False, cur_seen

                fake_life = SimpleNamespace(
                    alive=True,
                    chats=chats,
                    live={},
                    busy=set(),
                    stopping=lambda _c: None,
                    queue=lambda _c: {"chat": _c, "held": False, "running": None, "queued": []},
                    context_summary=lambda _c: {"context_tokens": 0, "window": 1000},
                    context=lambda _c: {"context_tokens": 0, "window": 1000},
                )
                fake_server = SimpleNamespace(background={"agent": SimpleNamespace(life=lambda _id: fake_life)})

                buf = io.BytesIO()
                fake_handler = SimpleNamespace(
                    answered=False,
                    wfile=buf,
                    send_response=lambda _code: None,
                    send_header=lambda _k, _v: None,
                    end_headers=lambda: None,
                )

                with mock.patch.object(agent_host, "_identity", lambda _b: ident), \
                        mock.patch.object(chats, "read", counting_read), \
                        mock.patch.object(chats, "wait_chat_change", fake_wait):
                    serve = agent_host.stream(fake_server, {"chat": "main", "after": str(chats.last_seq("main")), "slim": "1"})
                    serve(fake_handler)

                stream_out = buf.getvalue().decode("utf-8")
                self.assertIn("event: chat\n", stream_out)
                self.assertIn(": keepalive\n\n", stream_out)
                self.assertEqual(read_calls, 0, "SSE at tail cursor + idle timeout must make 0 chats.read() calls")
            finally:
                chats.close()

    def test_backup_and_restore_preserves_live_sqlite_wal_records(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {"HARNESS_HOME": folder, "HARNESS_DATA": folder}):
            from harness_agent.identity import take
            from harness_agent.places.chats import Chats, close_chats_under
            from harness_agent.memory.state import Identity

            self.addCleanup(lambda: close_chats_under(folder))
            ident = Identity("wal-bot")
            chats = Chats(ident)
            chats.record("main", "user", text="wal-persisted-hello", from_owner=True)
            chats.record("main", "reply", text="wal-persisted-reply")

            # Backup while `chats` WAL connection is still open and active.
            bak = Path(folder) / "wal-bot.hbak"
            take.backup(ident, bak, "secret-passphrase")
            chats.close()

            # Restore into a separate agents root and verify every record survived intact.
            restored_root = Path(folder) / "restored-agents"
            take.restore(bak, "secret-passphrase", root=restored_root)
            restored_ident = Identity("wal-bot", root=restored_root, create=False)
            restored_chats = Chats(restored_ident)
            try:
                recs = restored_chats.read("main", limit=None)
                self.assertEqual([(r["event"], r["text"]) for r in recs],
                                 [("user", "wal-persisted-hello"), ("reply", "wal-persisted-reply")])
            finally:
                restored_chats.close()

    def test_chats_meta_cache_avoids_rereads_and_invalidates_on_change(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {"HARNESS_HOME": folder, "HARNESS_DATA": folder}):
            from harness_agent.places import chats as chats_mod
            from harness_agent.places.chats import Chats
            from harness_agent.memory.state import Identity

            ident = Identity("perf-meta-cache")
            chats = Chats(ident)
            try:
                # Prime cache once.
                m1 = chats.meta("main")
                self.assertEqual(m1["kind"], "main")
                # Mutating returned dict must never poison the cache.
                m1["title"] = "MUTATED_BY_CALLER"

                read_calls = 0
                orig_read = chats_mod.read

                def counting_read(path, *a, **kw):
                    nonlocal read_calls
                    if Path(path).name == "meta.json":
                        read_calls += 1
                    return orig_read(path, *a, **kw)

                with mock.patch.object(chats_mod, "read", counting_read):
                    for _ in range(20):
                        got = chats.meta("main")
                        self.assertEqual(got["title"], "Main conversation")
                    self.assertEqual(read_calls, 0, "steady-state chats.meta() must hit stat-validated cache")

                    # Updating meta invalidates via (mtime_ns, size) change and serves updated title immediately.
                    chats.update("main", title="Renamed Main Conversation")
                    got2 = chats.meta("main")
                    self.assertEqual(got2["title"], "Renamed Main Conversation")
                    self.assertEqual(read_calls, 1)

                    # Subsequent reads hit cache again.
                    for _ in range(10):
                        self.assertEqual(chats.meta("main")["title"], "Renamed Main Conversation")
                    self.assertEqual(read_calls, 1)
            finally:
                chats.close()

    def test_context_summary_caches_state_and_conversation_disk_reads(self):
        import json
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {"HARNESS_HOME": folder, "HARNESS_DATA": folder}):
            from harness_agent.memory.state import Identity
            from harness_agent.runtime import life_context as lc_mod

            ident = Identity("perf-ctx-cache")
            sess_dir = ident.directory / "sessions" / "main"
            (sess_dir / "run").mkdir(parents=True, exist_ok=True)
            state_path = sess_dir / "state.json"
            conv_path = sess_dir / "run" / "conversation.json"
            state_path.write_text(
                json.dumps({"context": {"context_tokens": 1234, "window": 200000, "model": "m1"}, "messages": [{"role": "user", "content": "x" * 10000}]}),
                encoding="utf-8",
            )
            conv_path.write_text(json.dumps({"backend_session": {"agent": "antigravity"}}), encoding="utf-8")

            class DummyLife(lc_mod._LifeContextMixin):
                def __init__(self, identity):
                    self.identity = identity
                    self.sessions = {}

                def _chat(self, chat):
                    return str(chat)

            life = DummyLife(ident)
            s1 = life.context_summary("main")
            self.assertEqual(s1["context_tokens"], 1234)
            self.assertTrue(s1["external"])

            reads = []
            orig_read = lc_mod.read

            def spy_read(path, *a, **kw):
                reads.append(Path(path).name)
                return orig_read(path, *a, **kw)

            with mock.patch.object(lc_mod, "read", spy_read):
                for _ in range(25):
                    s = life.context_summary("main")
                    self.assertEqual(s["context_tokens"], 1234)
                    self.assertTrue(s["external"])
                self.assertEqual(reads, [], "unchanged state.json and conversation.json must not be re-read on context_summary()")

                # Updating state.json invalidates immediately.
                state_path.write_text(
                    json.dumps({"context": {"context_tokens": 56789, "window": 200000, "model": "m1"}}),
                    encoding="utf-8",
                )
                s2 = life.context_summary("main")
                self.assertEqual(s2["context_tokens"], 56789)
                self.assertEqual(reads, ["state.json"])

    def test_sse_stream_coalesces_high_frequency_live_deltas_and_flushes_urgent_immediately(self):
        import io
        import json
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {"HARNESS_HOME": folder, "HARNESS_DATA": folder}):
            from harness_agent import host as agent_host
            from harness_agent.places.chats import Chats
            from harness_agent.memory.state import Identity

            ident = Identity("perf-sse-coalesce")
            chats = Chats(ident)
            try:
                chats.record("main", "user", text="hi")
                fake_life = SimpleNamespace(
                    alive=True,
                    chats=chats,
                    live={"main": {"job": "j1", "text": "", "reasoning": "t0", "since": 1.0}},
                    busy={"main"},
                    stopping=lambda _c: None,
                    queue=lambda _c: {"chat": _c, "held": False, "running": {"id": "j1"}, "queued": []},
                    context_summary=lambda _c: {"context_tokens": 100, "window": 1000},
                    context=lambda _c: {"context_tokens": 100, "window": 1000},
                )
                fake_server = SimpleNamespace(background={"agent": SimpleNamespace(life=lambda _id: fake_life)})

                buf = io.BytesIO()
                first_text_written = threading.Event()
                orig_write = buf.write

                def spy_write(data):
                    res = orig_write(data)
                    if b'"text": "A"' in data:
                        first_text_written.set()
                    return res

                buf.write = spy_write
                fake_handler = SimpleNamespace(
                    answered=False,
                    wfile=buf,
                    send_response=lambda _code: None,
                    send_header=lambda _k, _v: None,
                    end_headers=lambda: None,
                )

                def producer():
                    time.sleep(0.02)
                    # Phase transition: first text token -> must flush immediately.
                    fake_life.live["main"] = {"job": "j1", "text": "A", "reasoning": "t0", "since": 1.0}
                    chats.notify("main")
                    first_text_written.wait(timeout=1.0)
                    # Burst of 20 rapid pure-live text deltas back-to-back -> must coalesce.
                    for i in range(1, 21):
                        fake_life.live["main"] = {"job": "j1", "text": "A" + "x" * i, "reasoning": "t0", "since": 1.0}
                        chats.notify("main")
                    # Wait past one coalesce window (50ms) so coalesced batch flushes.
                    time.sleep(0.09)
                    # Urgent turn completion: live cleared + busy cleared -> must flush immediately.
                    fake_life.live.pop("main", None)
                    fake_life.busy.clear()
                    chats.record("main", "reply", text="A" + "x" * 20)
                    time.sleep(0.03)
                    fake_life.alive = False
                    chats.notify("main")

                t = threading.Thread(target=producer, daemon=True)
                t.start()
                with mock.patch.object(agent_host, "_identity", lambda _b: ident):
                    serve = agent_host.stream(fake_server, {"chat": "main", "after": str(chats.last_seq("main")), "slim": "1"})
                    serve(fake_handler)
                t.join(timeout=2.0)

                raw = buf.getvalue().decode("utf-8")
                payloads = [
                    json.loads(line[len("data: "):])
                    for line in raw.splitlines()
                    if line.startswith("data: ")
                ]
                # Expected: initial frame + first-text frame + 1 coalesced burst frame + final reply frame (~4 frames, NOT 23).
                self.assertGreaterEqual(len(payloads), 3)
                self.assertLessEqual(len(payloads), 6, f"20 rapid live chunks must coalesce (got {len(payloads)} frames)")
                live_texts = [(p.get("live") or {}).get("text") for p in payloads if p.get("live")]
                self.assertIn("A", live_texts, "first text token transition must flush without delay")
                self.assertIn("A" + "x" * 20, live_texts, "coalesced frame must deliver latest accumulated live text")
                self.assertFalse(payloads[-1]["busy"], "final urgent completion frame must flush immediately")
                self.assertTrue(any(r.get("event") == "reply" for r in (payloads[-1].get("records") or [])))
            finally:
                chats.close()


if __name__ == "__main__":
    unittest.main()
