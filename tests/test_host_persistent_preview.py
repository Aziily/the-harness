"""Regression and contract tests for host-owned persistent previews:
1. Isolated loopback static directory preview server (MIME, relative paths, >512KB files,
   Range/206, security headers, strict traversal/symlink blocking, unmount cleanup).
2. Host-managed live preview services (lifecycle bound to Host, {port}/PORT, logs,
   name replacement, early-crash diagnostics, cross-platform process-tree cleanup with
   zero orphan processes on stop or host shutdown).
3. End-to-end `Life.open_preview` + L4 space/mode/authority guards + `/api/app/previews`
   and `/api/app/overview` integration.
"""
from __future__ import annotations

import http.client
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error
from urllib.parse import urljoin
import urllib.request

from harness_agent.memory.state import Identity
from harness_agent.places.chats import Chats
from harness_agent.runtime.life import Life
from harness_agent.runtime.life_chats import MAINTENANCE
from harness_app import host as app_host
from harness_app import overview as app_overview
from harness_app import preview as app_preview


def _raw_http_get(port: int, raw_target: str, *, method: str = "GET", headers: dict | None = None):
    """Send a raw HTTP request preserving unnormalized path segments (`..`, `%2e%2e`, `\\`)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, raw_target, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, dict(resp.getheaders()), body
    finally:
        conn.close()


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def _can_create_symlinks(root: Path) -> bool:
    probe_target = root / "_sym_target.txt"
    probe_link = root / "_sym_link.txt"
    probe_target.write_text("ok", encoding="utf-8")
    try:
        probe_link.symlink_to(probe_target)
        return True
    except (OSError, NotImplementedError):
        return False
    finally:
        for p in (probe_link, probe_target):
            try:
                p.unlink()
            except OSError:
                pass


class TestStaticPreviewServer(unittest.TestCase):
    def test_static_mount_serves_relative_assets_large_files_range_and_security_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            site = root / "handbook"
            (site / "assets").mkdir(parents=True)
            (site / "sub").mkdir()
            (site / "empty_dir").mkdir()
            (site / "index.html").write_text(
                '<!doctype html><script type="module" src="./app.mjs"></script><img src="./assets/big.bin">',
                encoding="utf-8",
            )
            (site / "app.mjs").write_bytes(b"export const ok = true;\n")
            (site / "sub" / "index.html").write_text("<p>subpage</p>", encoding="utf-8")
            # > 600 KB file proves no 512 KB single-artifact cap.
            big_payload = b"0123456789ABCDEF" * (40 * 1024)
            (site / "assets" / "big.bin").write_bytes(big_payload)

            mgr = app_preview.PreviewManager(host_port=45123)
            try:
                mounted = mgr.mount_static(
                    identity="neon",
                    chat="main",
                    authorized_root=root,
                    target_path=site / "index.html",
                    source_path="workspace/handbook/index.html",
                    title="V2 Handbook",
                )
                self.assertEqual(mounted["kind"], "static")
                self.assertEqual(mounted["title"], "V2 Handbook")
                self.assertTrue(mounted["url"].startswith("http://127.0.0.1:"))
                self.assertNotIn(":45123/", mounted["url"])  # strict separate origin from host

                port = mgr.static_port
                self.assertIsNotNone(port)
                slug = mounted["url"].split("/s/")[1].split("/")[0]

                # Root HTML with strict headers and zero wildcard CORS
                status, hdrs, body = _raw_http_get(port, f"/s/{slug}/")
                self.assertEqual(status, 200)
                self.assertIn("text/html", hdrs.get("Content-Type", ""))
                self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(hdrs.get("Referrer-Policy"), "no-referrer")
                self.assertEqual(hdrs.get("Cross-Origin-Resource-Policy"), "same-origin")
                self.assertIn("frame-ancestors 'self' http://127.0.0.1:45123", hdrs.get("Content-Security-Policy", ""))
                self.assertNotIn("Access-Control-Allow-Origin", hdrs)
                self.assertIn(b"./app.mjs", body)

                # ES module MIME type
                status, hdrs, body = _raw_http_get(port, f"/s/{slug}/app.mjs")
                self.assertEqual(status, 200)
                self.assertIn("text/javascript", hdrs.get("Content-Type", ""))
                self.assertEqual(body, b"export const ok = true;\n")

                # Directory without trailing slash redirects so relative paths resolve cleanly
                status, hdrs, _ = _raw_http_get(port, f"/s/{slug}/sub")
                self.assertEqual(status, 302)
                self.assertEqual(hdrs.get("Location"), f"/s/{slug}/sub/")
                status, _, body = _raw_http_get(port, f"/s/{slug}/sub/")
                self.assertEqual(status, 200)
                self.assertEqual(body, b"<p>subpage</p>")

                # Directory without index.html returns 404 (never directory listing)
                status, _, _ = _raw_http_get(port, f"/s/{slug}/empty_dir/")
                self.assertEqual(status, 404)

                # Large >512KB file + HTTP Range (206) + HEAD + out-of-range (416)
                status, hdrs, body = _raw_http_get(port, f"/s/{slug}/assets/big.bin")
                self.assertEqual(status, 200)
                self.assertEqual(len(body), len(big_payload))

                status, hdrs, body = _raw_http_get(
                    port,
                    f"/s/{slug}/assets/big.bin",
                    headers={"Range": "bytes=0-15"},
                )
                self.assertEqual(status, 206)
                self.assertEqual(body, b"0123456789ABCDEF")
                self.assertEqual(hdrs.get("Content-Range"), f"bytes 0-15/{len(big_payload)}")

                status, _, body = _raw_http_get(port, f"/s/{slug}/assets/big.bin", method="HEAD")
                self.assertEqual(status, 200)
                self.assertEqual(body, b"")

                status, _, _ = _raw_http_get(
                    port,
                    f"/s/{slug}/assets/big.bin",
                    headers={"Range": f"bytes={len(big_payload) + 10}-"},
                )
                self.assertEqual(status, 416)

                # POST is rejected
                status, _, _ = _raw_http_get(port, f"/s/{slug}/", method="POST")
                self.assertEqual(status, 405)

                # Re-mounting same root deduplicates cleanly
                again = mgr.mount_static(
                    identity="neon",
                    chat="main",
                    authorized_root=root,
                    target_path=site / "sub" / "index.html",
                    mount_root=site,
                    source_path="workspace/handbook/sub/index.html",
                )
                self.assertEqual(again["id"], mounted["id"])
                self.assertTrue(again["url"].endswith(f"/s/{slug}/sub/index.html"))

                # Unmount removes route immediately
                mgr.stop_preview(mounted["id"], identity="neon")
                status, _, _ = _raw_http_get(port, f"/s/{slug}/")
                self.assertEqual(status, 404)
            finally:
                mgr.close()

    def test_static_server_blocks_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            secret = base / "secret.txt"
            secret.write_text("TOP_SECRET", encoding="utf-8")
            auth_root = base / "workspace"
            site = auth_root / "site"
            site.mkdir(parents=True)
            (site / "index.html").write_text("<h1>Safe</h1>", encoding="utf-8")
            (site / "real.txt").write_text("ok", encoding="utf-8")

            mgr = app_preview.PreviewManager(host_port=45123)
            try:
                # Reject mounting outside authorized_root
                with self.assertRaises(PermissionError):
                    mgr.mount_static(
                        identity="neon",
                        chat="main",
                        authorized_root=auth_root,
                        target_path=secret,
                    )

                mounted = mgr.mount_static(
                    identity="neon",
                    chat="main",
                    authorized_root=auth_root,
                    target_path=site,
                )
                port = mgr.static_port
                slug = mounted["url"].split("/s/")[1].split("/")[0]

                # Raw & percent-encoded traversal and backslash escapes all return 403
                for bad_path in (
                    f"/s/{slug}/../secret.txt",
                    f"/s/{slug}/%2e%2e/secret.txt",
                    f"/s/{slug}/%2e%2e/%2e%2e/secret.txt",
                    f"/s/{slug}/..\\secret.txt",
                    f"/s/{slug}/%5csecret.txt",
                    f"/s/{slug}/real.txt%00.png",
                    f"/s/{slug}/C:/Windows/win.ini",
                ):
                    status, _, body = _raw_http_get(port, bad_path)
                    self.assertEqual(status, 403, f"expected 403 for {bad_path!r}, got {status}")
                    self.assertNotIn(b"TOP_SECRET", body)

                # Symlink escape defense (real OS symlink when permitted, plus simulated symlink check)
                if _can_create_symlinks(base):
                    escape_file = site / "leak.txt"
                    escape_file.symlink_to(secret)
                    status, _, body = _raw_http_get(port, f"/s/{slug}/leak.txt")
                    self.assertEqual(status, 403)
                    self.assertNotIn(b"TOP_SECRET", body)

                    escape_dir = auth_root / "linkdir"
                    escape_dir.symlink_to(base)
                    with self.assertRaises(PermissionError):
                        mgr.mount_static(
                            identity="neon",
                            chat="main",
                            authorized_root=auth_root,
                            target_path=escape_dir / "secret.txt",
                        )
                else:
                    orig_is_symlink = Path.is_symlink

                    def fake_is_symlink(self_path: Path) -> bool:
                        if self_path.name == "real.txt":
                            return True
                        return orig_is_symlink(self_path)

                    with patch.object(Path, "is_symlink", fake_is_symlink):
                        status, _, _ = _raw_http_get(port, f"/s/{slug}/real.txt")
                        self.assertEqual(status, 403)
                        with self.assertRaises(PermissionError):
                            mgr.mount_static(
                                identity="neon",
                                chat="main",
                                authorized_root=auth_root,
                                target_path=site / "real.txt",
                            )
            finally:
                mgr.close()


class TestManagedPreviewServiceLifecycle(unittest.TestCase):
    def test_managed_service_start_replace_logs_and_process_tree_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            site = root / "app"
            site.mkdir()
            (site / "index.html").write_text("<h1>Live Server</h1>", encoding="utf-8")

            # Parent script spawns a real child HTTP server on {port}, proving descendant tree kill!
            parent_script = site / "spawn_child_server.py"
            parent_script.write_text(
                "import os, subprocess, sys, time\n"
                "port = sys.argv[1]\n"
                "child = subprocess.Popen([sys.executable, '-m', 'http.server', port, '--bind', '127.0.0.1'])\n"
                "print(f'CHILD_PID={child.pid}', flush=True)\n"
                "try:\n"
                "    child.wait()\n"
                "finally:\n"
                "    child.terminate()\n",
                encoding="utf-8",
            )

            mgr = app_preview.PreviewManager(host_port=45123)
            try:
                svc = mgr.start_service(
                    identity="neon",
                    chat="main",
                    authorized_root=root,
                    cwd=site,
                    command=[sys.executable, str(parent_script), "{port}"],
                    name="demo-dev",
                    title="Demo Dev",
                    ready_timeout=10.0,
                )
                self.assertEqual(svc["kind"], "service")
                self.assertTrue(svc["alive"])
                port1 = svc["port"]
                self.assertTrue(_port_open(port1))

                with urllib.request.urlopen(svc["url"], timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"Live Server", resp.read())

                # Wait briefly for CHILD_PID line to flush into rolling logs
                deadline = time.monotonic() + 3.0
                logs_res = {"logs": []}
                while time.monotonic() < deadline:
                    logs_res = mgr.get_logs(svc["id"], identity="neon")
                    if any("CHILD_PID=" in line for line in logs_res["logs"]):
                        break
                    time.sleep(0.05)
                self.assertTrue(any("CHILD_PID=" in line for line in logs_res["logs"]))

                # Cross-identity stop/logs are denied
                with self.assertRaises(ValueError):
                    mgr.stop_preview(svc["id"], identity="other-bot")
                with self.assertRaises(ValueError):
                    mgr.get_logs(svc["id"], identity="other-bot")

                # Replacing same name cleanly terminates the prior process tree and frees its port
                svc2 = mgr.start_service(
                    identity="neon",
                    chat="main",
                    authorized_root=root,
                    cwd=site,
                    command=[sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
                    name="demo-dev",
                    title="Demo Dev v2",
                    ready_timeout=10.0,
                )
                self.assertNotEqual(svc2["id"], svc["id"])
                port2 = svc2["port"]
                self.assertTrue(_port_open(port2))

                # Old child server on port1 MUST be dead (zero orphan child process!)
                wait_until = time.monotonic() + 3.0
                while time.monotonic() < wait_until and _port_open(port1):
                    time.sleep(0.05)
                self.assertFalse(_port_open(port1), "replaced service leaked orphan child process on port1")

                # Early-crashing command fails fast with diagnostic output and leaks no entry
                with self.assertRaises(ValueError) as ctx:
                    mgr.start_service(
                        identity="neon",
                        chat="main",
                        authorized_root=root,
                        cwd=site,
                        command=[sys.executable, "-c", "import sys; print('boom_stderr', flush=True); sys.exit(3)"],
                        name="bad-cmd",
                        ready_timeout=5.0,
                    )
                self.assertIn("boom_stderr", str(ctx.exception))
                self.assertEqual(len(mgr.list_previews(identity="neon")["services"]), 1)

                # Closing manager (simulating HostServer exit) terminates all remaining services
                mgr.close()
                wait_until = time.monotonic() + 3.0
                while time.monotonic() < wait_until and _port_open(port2):
                    time.sleep(0.05)
                self.assertFalse(_port_open(port2), "mgr.close() left managed preview server listening")
            finally:
                mgr.close()

    def test_stop_kills_child_server_after_wrapper_parent_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            site = root / "wrap_app"
            site.mkdir()
            (site / "index.html").write_text("<h1>Wrapped Child</h1>", encoding="utf-8")

            # Wrapper launches child HTTP server, waits briefly so start_service() completes,
            # then exits cleanly with code 0 while child keeps serving.
            wrapper = site / "wrapper_exit.py"
            wrapper.write_text(
                "import socket, subprocess, sys, time\n"
                "port = int(sys.argv[1])\n"
                "child = subprocess.Popen(\n"
                "    [sys.executable, '-m', 'http.server', str(port), '--bind', '127.0.0.1'],\n"
                "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                ")\n"
                "deadline = time.monotonic() + 5.0\n"
                "while time.monotonic() < deadline:\n"
                "    try:\n"
                "        with socket.create_connection(('127.0.0.1', port), timeout=0.1):\n"
                "            break\n"
                "    except OSError:\n"
                "        time.sleep(0.05)\n"
                "time.sleep(0.35)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )

            mgr = app_preview.PreviewManager(host_port=45123)
            try:
                svc = mgr.start_service(
                    identity="neon",
                    chat="main",
                    authorized_root=root,
                    cwd=site,
                    command=[sys.executable, str(wrapper), "{port}"],
                    name="wrapped-dev",
                    ready_timeout=10.0,
                )
                port = svc["port"]
                # Wait until wrapper parent has exited cleanly while child keeps serving.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    rows = mgr.list_previews(identity="neon")["services"]
                    if rows and not rows[0]["alive"]:
                        break
                    time.sleep(0.05)
                rows = mgr.list_previews(identity="neon")["services"]
                self.assertEqual(len(rows), 1)
                self.assertFalse(rows[0]["alive"], "wrapper parent should have exited before stop")
                self.assertEqual(rows[0]["exit_code"], 0)
                with urllib.request.urlopen(svc["url"], timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"Wrapped Child", resp.read())

                # Stopping preview MUST kill the detached child server as well.
                stopped = mgr.stop_preview(svc["id"], identity="neon")
                self.assertTrue(stopped["stopped"])
                wait_until = time.monotonic() + 4.0
                while time.monotonic() < wait_until and _port_open(port):
                    time.sleep(0.05)
                self.assertFalse(_port_open(port), "child HTTP server stayed alive after stop_preview()")
            finally:
                mgr.close()

    def test_managed_service_stop_posix_signals_pgroup_even_when_parent_exited(self):
        from harness.core import procs as core_procs

        calls: list[tuple[int, int]] = []
        probe_count = {"n": 0}

        def fake_killpg(pgid: int, sig: int) -> None:
            calls.append((pgid, sig))
            if sig == 0:
                probe_count["n"] += 1
                if probe_count["n"] >= 2:
                    raise ProcessLookupError()

        fake_proc = SimpleNamespace(pid=42424, poll=lambda: 0, returncode=0)
        with (
            patch.object(core_procs.os, "name", "posix"),
            patch.object(core_procs.os, "killpg", fake_killpg, create=True),
            patch.object(core_procs.signal, "SIGTERM", 15, create=True),
            patch.object(core_procs.signal, "SIGKILL", 9, create=True),
            patch.object(core_procs.time, "sleep", lambda _s: None),
        ):
            svc = object.__new__(app_preview.ManagedPreviewService)
            svc._closed = False
            svc._proc = fake_proc
            svc._tree = app_preview.ProcessTree(fake_proc)
            svc._exit_code = None
            svc.stop()

        self.assertIn((42424, 15), calls, "POSIX cleanup must send SIGTERM to pgid even after parent exited")
        self.assertGreaterEqual(probe_count["n"], 2)
        self.assertEqual(svc._exit_code, 0)

        # Escalate to SIGKILL if a child in the process group ignores SIGTERM.
        kill_calls: list[tuple[int, int]] = []
        clock = {"t": 0.0}

        def fake_monotonic() -> float:
            clock["t"] += 0.6
            return clock["t"]

        def stubborn_killpg(pgid: int, sig: int) -> None:
            kill_calls.append((pgid, sig))
            if sig == 9:
                return
            if sig == 0 and any(s == 9 for _, s in kill_calls):
                raise ProcessLookupError()

        with (
            patch.object(core_procs.os, "name", "posix"),
            patch.object(core_procs.os, "killpg", stubborn_killpg, create=True),
            patch.object(core_procs.signal, "SIGTERM", 15, create=True),
            patch.object(core_procs.signal, "SIGKILL", 9, create=True),
            patch.object(core_procs.time, "monotonic", fake_monotonic),
            patch.object(core_procs.time, "sleep", lambda _s: None),
        ):
            svc = object.__new__(app_preview.ManagedPreviewService)
            svc._closed = False
            svc._proc = fake_proc
            svc._tree = app_preview.ProcessTree(fake_proc)
            svc._exit_code = None
            svc.stop()

        self.assertIn((42424, 15), kill_calls)
        self.assertIn((42424, 9), kill_calls)

    def test_start_service_rejects_occupied_port_without_affecting_existing_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dir_a = root / "site_a"
            dir_b = root / "site_b"
            dir_a.mkdir()
            dir_b.mkdir()
            (dir_a / "index.html").write_text("<h1>ORIGINAL</h1>", encoding="utf-8")
            (dir_b / "index.html").write_text("<h1>SECOND</h1>", encoding="utf-8")

            mgr = app_preview.PreviewManager(host_port=45123)
            ext_proc = None
            try:
                svc_a = mgr.start_service(
                    identity="neon",
                    chat="main",
                    authorized_root=root,
                    cwd=dir_a,
                    command=[sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
                    name="svc-a",
                    ready_timeout=10.0,
                )
                port_a = svc_a["port"]
                with urllib.request.urlopen(svc_a["url"], timeout=5) as resp:
                    self.assertIn(b"ORIGINAL", resp.read())

                # Starting a different preview on port_a MUST fail cleanly instead of returning alive=True.
                with self.assertRaises(ValueError) as ctx:
                    mgr.start_service(
                        identity="neon",
                        chat="main",
                        authorized_root=root,
                        cwd=dir_b,
                        command=[sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
                        name="svc-b",
                        port=port_a,
                        ready_timeout=5.0,
                    )
                self.assertIn("already in use", str(ctx.exception).lower())

                # Preview A must remain the sole registered service and keep serving ORIGINAL.
                services = mgr.list_previews(identity="neon")["services"]
                self.assertEqual(len(services), 1)
                self.assertEqual(services[0]["id"], svc_a["id"])
                with urllib.request.urlopen(svc_a["url"], timeout=5) as resp:
                    self.assertIn(b"ORIGINAL", resp.read())

                # Also reject ports held by an external process outside PreviewManager.
                ext_port = app_preview._free_loopback_port()
                ext_proc = subprocess.Popen(
                    [sys.executable, "-m", "http.server", str(ext_port), "--bind", "127.0.0.1"],
                    cwd=str(dir_a),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                wait_ext = time.monotonic() + 5.0
                while time.monotonic() < wait_ext and not _port_open(ext_port):
                    time.sleep(0.05)
                self.assertTrue(_port_open(ext_port))
                with self.assertRaises(ValueError) as ext_ctx:
                    mgr.start_service(
                        identity="neon",
                        chat="main",
                        authorized_root=root,
                        cwd=dir_b,
                        command=[sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
                        name="svc-ext",
                        port=ext_port,
                        ready_timeout=5.0,
                    )
                self.assertIn("already in use", str(ext_ctx.exception).lower())

                # Replacing the SAME service name on the SAME explicit port still works cleanly.
                svc_a2 = mgr.start_service(
                    identity="neon",
                    chat="main",
                    authorized_root=root,
                    cwd=dir_b,
                    command=[sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
                    name="svc-a",
                    port=port_a,
                    ready_timeout=10.0,
                )
                self.assertEqual(svc_a2["port"], port_a)
                with urllib.request.urlopen(svc_a2["url"], timeout=5) as resp:
                    self.assertIn(b"SECOND", resp.read())
            finally:
                mgr.close()
                if ext_proc is not None:
                    ext_proc.terminate()
                    try:
                        ext_proc.wait(timeout=3)
                    except Exception:
                        ext_proc.kill()

    def test_concurrent_start_service_same_name_leaves_single_active_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            site = root / "race_app"
            site.mkdir()
            (site / "index.html").write_text("<h1>Race Safe</h1>", encoding="utf-8")

            delayed = site / "delayed_server.py"
            delayed.write_text(
                "import http.server, socketserver, sys, time\n"
                "port = int(sys.argv[1])\n"
                "time.sleep(0.35)\n"
                "class H(http.server.SimpleHTTPRequestHandler):\n"
                "    def log_message(self, *a): pass\n"
                "with socketserver.TCPServer(('127.0.0.1', port), H) as srv:\n"
                "    srv.serve_forever()\n",
                encoding="utf-8",
            )

            mgr = app_preview.PreviewManager(host_port=45123)
            try:
                barrier = threading.Barrier(2)
                results: list[dict] = []
                errors: list[BaseException] = []
                res_lock = threading.Lock()

                def worker():
                    try:
                        barrier.wait(timeout=5.0)
                        row = mgr.start_service(
                            identity="neon",
                            chat="main",
                            authorized_root=root,
                            cwd=site,
                            command=[sys.executable, str(delayed), "{port}"],
                            name="same-name-race",
                            ready_timeout=10.0,
                        )
                        with res_lock:
                            results.append(row)
                    except BaseException as exc:  # noqa: BLE001
                        with res_lock:
                            errors.append(exc)

                t1 = threading.Thread(target=worker)
                t2 = threading.Thread(target=worker)
                t1.start()
                t2.start()
                t1.join(timeout=20.0)
                t2.join(timeout=20.0)

                self.assertEqual(errors, [], f"unexpected errors during concurrent start: {errors!r}")
                self.assertEqual(len(results), 2)

                services = mgr.list_previews(identity="neon")["services"]
                self.assertEqual(len(services), 1, f"expected 1 active service, got {services!r}")
                active = services[0]
                self.assertTrue(active["alive"])
                self.assertTrue(_port_open(active["port"]))

                replaced = [r for r in results if r["id"] != active["id"]]
                self.assertEqual(len(replaced), 1)
                old_port = replaced[0]["port"]
                wait_until = time.monotonic() + 3.0
                while time.monotonic() < wait_until and _port_open(old_port):
                    time.sleep(0.05)
                self.assertFalse(_port_open(old_port), "replaced concurrent service leaked open port")
            finally:
                mgr.close()


class TestLifeOpenPreviewAndAppHostApi(unittest.TestCase):
    def test_life_open_preview_static_and_service_survive_session_close_and_enforce_l4(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside_secret"
            outside.mkdir()
            (outside / "index.html").write_text("<h1>Outside</h1>", encoding="utf-8")

            identity = Identity("neon", root=root / "agents")
            ws = identity.workspace_dir(create=True)
            site = ws / "v2-handbook"
            site.mkdir(parents=True)
            (site / "index.html").write_text("<h1>Handbook</h1>", encoding="utf-8")

            fake_server = SimpleNamespace(server_address=("127.0.0.1", 45999), background={})
            bg_service = app_host.background(fake_server)
            fake_server.background["app"] = bg_service

            def preview_handler(*, op="list", identity=None, chat=None, **kwargs):
                return app_preview.agent_preview(fake_server, op=op, identity=identity, chat=chat, **kwargs)

            life = Life(identity, model=lambda: SimpleNamespace(), preview_handler=preview_handler)
            try:
                # 1. Host-direct static preview via `path`
                res = life.open_preview("main", {"path": "workspace/v2-handbook/index.html", "title": "V2 Handbook"})
                self.assertTrue(res["ok"])
                self.assertEqual(res["preview_kind"], "static")
                self.assertEqual(res["path"], "workspace/v2-handbook/index.html")
                static_url = res["url"]

                # Simulate model/ACP session teardown & recreation — static preview stays 100% live!
                sess = life._session("main")
                sess.close()
                with urllib.request.urlopen(static_url, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"Handbook", resp.read())

                # Preview card persisted with path for post-restart re-mounting
                recs = [r for r in Chats(identity).read("main") if r.get("event") == "preview"]
                self.assertEqual(len(recs), 1)
                self.assertEqual(recs[0]["preview_kind"], "static")
                self.assertEqual(recs[0]["path"], "workspace/v2-handbook/index.html")

                # 2. Host-managed live service via `command`
                svc_res = life.open_preview(
                    "main",
                    {
                        "command": [sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
                        "cwd": "workspace/v2-handbook",
                        "name": "handbook-dev",
                        "title": "Handbook Dev",
                    },
                )
                self.assertTrue(svc_res["ok"])
                self.assertEqual(svc_res["preview_kind"], "service")
                svc_port = svc_res["port"]
                self.assertTrue(_port_open(svc_port))

                # Survives session recycle
                life._session("main").close()
                with urllib.request.urlopen(svc_res["url"], timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"Handbook", resp.read())

                # List & logs work via `op`
                listed = life.open_preview("main", {"op": "list"})
                self.assertTrue(listed["ok"])
                self.assertEqual(len(listed["static"]), 1)
                self.assertEqual(len(listed["services"]), 1)

                # 3. L4 safety boundaries
                # 3a. Outside authorized spaces blocked for BOTH static and service
                with self.assertRaises(ValueError):
                    life.open_preview("main", {"path": str(outside / "index.html")})
                with self.assertRaises(ValueError):
                    life.open_preview(
                        "main",
                        {
                            "command": [sys.executable, "-m", "http.server", "{port}"],
                            "cwd": str(outside),
                        },
                    )

                # 3b. `plan` mode blocks starting managed service, while allowing read-only static preview
                life.chats.update("main", mode="plan")
                with self.assertRaises(ValueError):
                    life.open_preview(
                        "main",
                        {
                            "command": [sys.executable, "-m", "http.server", "{port}"],
                            "cwd": "workspace/v2-handbook",
                        },
                    )
                plan_static = life.open_preview("main", {"path": "workspace/v2-handbook"})
                self.assertTrue(plan_static["ok"])

                # 3c. `ask` mode blocks unapproved managed service start
                life.chats.update("main", mode="ask")
                with self.assertRaises(ValueError):
                    life.open_preview(
                        "main",
                        {
                            "command": [sys.executable, "-m", "http.server", "{port}"],
                            "cwd": "workspace/v2-handbook",
                        },
                    )
                life.chats.update("main", mode="auto")

                # 3d. Maintenance lane and non-owner authority denied
                self.assertIn("error", life.open_preview(MAINTENANCE, {"op": "list"}))
                life.levels["other-chat"] = "other"
                self.assertIn("error", life.open_preview("other-chat", {"path": "workspace/v2-handbook"}))

                # 4. `/api/app/previews` and `/api/app/overview` integration
                fake_agent_bg = SimpleNamespace(life=lambda name: life if name == "neon" else None)
                fake_server.background["agent"] = fake_agent_bg
                id_row = {"id": "neon", "folder": str(identity.directory), "current": True}
                with patch.object(app_host, "_identity_row", return_value=id_row):
                    api_list = app_host.previews(fake_server, {"identity": "neon", "action": "list"})
                    self.assertEqual(len(api_list["services"]), 1)
                    self.assertEqual(len(api_list["static"]), 1)

                    snap = app_overview.overview(fake_server, {"identity": "neon", "chat": "main"})
                    self.assertEqual(len(snap["previews"]), 1)
                    self.assertEqual(snap["previews"][0]["id"], svc_res["id"])

                    # Mount via HTTP API (e.g. post-restart preview card click)
                    remount = app_host.previews(
                        fake_server,
                        {"identity": "neon", "chat": "main", "action": "mount", "path": "workspace/v2-handbook/index.html"},
                    )
                    self.assertTrue(remount["ok"])
                    self.assertEqual(remount["preview"]["id"], res["id"])

                    # Stop via HTTP API kills service immediately
                    stopped = app_host.previews(
                        fake_server,
                        {"identity": "neon", "action": "stop", "id": svc_res["id"]},
                    )
                    self.assertTrue(stopped["stopped"])
                    wait_until = time.monotonic() + 3.0
                    while time.monotonic() < wait_until and _port_open(svc_port):
                        time.sleep(0.05)
                    self.assertFalse(_port_open(svc_port))
            finally:
                bg_service.close()
                life.close()

    def test_static_preview_root_persists_across_host_restart_for_relative_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            identity = Identity("neon", root=root / "agents")
            ws = identity.workspace_dir(create=True)
            demo = ws / "demo"
            (demo / "pages").mkdir(parents=True)
            (demo / "style.css").write_text("body { color: teal; }\n", encoding="utf-8")
            (demo / "pages" / "intro.html").write_text(
                '<!doctype html><link rel="stylesheet" href="../style.css"><h1>Intro</h1>',
                encoding="utf-8",
            )

            fake_server1 = SimpleNamespace(server_address=("127.0.0.1", 45991), background={})
            bg1 = app_host.background(fake_server1)
            fake_server1.background["app"] = bg1

            def handler1(*, op="list", identity=None, chat=None, **kwargs):
                return app_preview.agent_preview(fake_server1, op=op, identity=identity, chat=chat, **kwargs)

            life = Life(identity, model=lambda: SimpleNamespace(), preview_handler=handler1)
            bg2 = None
            try:
                res = life.open_preview(
                    "main",
                    {
                        "path": "workspace/demo/pages/intro.html",
                        "root": "workspace/demo",
                        "title": "Demo Intro",
                    },
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["path"], "workspace/demo/pages/intro.html")
                self.assertEqual(res.get("root"), "workspace/demo")

                # Before host restart: both intro.html and ../style.css load with HTTP 200.
                with urllib.request.urlopen(res["url"], timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"Intro", resp.read())
                css_url1 = urljoin(res["url"], "../style.css")
                with urllib.request.urlopen(css_url1, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"color: teal", resp.read())

                # Saved chat preview record persists canonical root alongside path.
                recs = [r for r in Chats(identity).read("main") if r.get("event") == "preview"]
                self.assertEqual(len(recs), 1)
                saved = recs[0]
                self.assertEqual(saved["path"], "workspace/demo/pages/intro.html")
                self.assertEqual(saved.get("root"), "workspace/demo")

                # Simulate host restart: shut down bg1 and spin up a fresh PreviewManager on fake_server2.
                bg1.close()
                bg1 = None

                fake_server2 = SimpleNamespace(server_address=("127.0.0.1", 45992), background={})
                bg2 = app_host.background(fake_server2)
                fake_server2.background["app"] = bg2
                fake_server2.background["agent"] = SimpleNamespace(life=lambda name: life if name == "neon" else None)
                id_row = {"id": "neon", "folder": str(identity.directory), "current": True}
                with patch.object(app_host, "_identity_row", return_value=id_row):
                    remount_body = {
                        "identity": "neon",
                        "chat": "main",
                        "action": "mount",
                        "path": saved["path"],
                        "title": saved["title"],
                    }
                    if saved.get("root"):
                        remount_body["root"] = saved["root"]
                    remount = app_host.previews(fake_server2, remount_body)

                self.assertTrue(remount["ok"])
                remount_url = remount["preview"]["url"]
                with urllib.request.urlopen(remount_url, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"Intro", resp.read())
                css_url2 = urljoin(remount_url, "../style.css")
                with urllib.request.urlopen(css_url2, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"color: teal", resp.read())
            finally:
                if bg1 is not None:
                    bg1.close()
                if bg2 is not None:
                    bg2.close()
                life.close()


if __name__ == "__main__":
    unittest.main()
