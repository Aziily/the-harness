"""The host explains why an installed frontend cannot be served."""

from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from urllib.request import urlopen

from harness.host.http import Server
from harness.packages import Packages, activate
from harness.packages.state import Record, UserList


class FrontendRecoveryTests(unittest.TestCase):
    def page(self, *, installed=True, enabled=True, requirement=">=0.91.2,<2", bundled=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = root / "app"
            static = app / "ui" / "static"
            static.mkdir(parents=True)
            (app / "package.toml").write_text(
                f'[package]\nname = "app"\nversion = "0.5.1"\nharness = "{requirement}"\n',
                encoding="utf-8",
            )
            (static / "index.html").write_text("Working frontend", encoding="utf-8")
            records = {"app": Record("app", "0.5.1", path=str(app), enabled=enabled)} if installed else {}
            with mock.patch.dict("os.environ", {"HARNESS_DATA": str(root)}), \
                    mock.patch("harness.paths.CHECKOUT", False), \
                    mock.patch("harness.host.http.__version__", "0.90.0"), \
                    mock.patch("harness.update.bundled", return_value=bundled), \
                    mock.patch("harness.__version__", "0.90.0"):
                UserList(root, records).write()
                activate(Packages(root, cwd=root))
                with Server(("127.0.0.1", 0), root) as server:
                    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
                    thread.start()
                    try:
                        with urlopen(server.url(), timeout=3) as response:
                            return response.read().decode()
                    finally:
                        server.shutdown()
                        thread.join()

    def test_installed_app_requiring_newer_host_has_recovery_link(self):
        body = self.page()
        self.assertIn("app 0.5.1", body)
        self.assertIn("0.90.0", body)
        self.assertIn("&gt;=0.91.2,&lt;2", body)
        self.assertIn("https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest", body)
        self.assertIn("the-harness update", body)

    def test_bundled_runtime_points_to_desktop_download(self):
        body = self.page(bundled=True)
        self.assertIn("Download a compatible desktop release", body)
        self.assertNotIn("the-harness update", body)

    def test_disabled_or_absent_app_keeps_missing_frontend_message(self):
        for options in ({"installed": False}, {"enabled": False}):
            with self.subTest(options=options):
                self.assertIn("No web frontend is installed", self.page(**options))

    def test_compatible_app_still_serves_its_page(self):
        self.assertEqual(self.page(requirement=">=0.90,<2"), "Working frontend")
