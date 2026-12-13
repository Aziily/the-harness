"""The session host's command search path and environment hydration on startup."""

import os
import unittest
from unittest.mock import patch

import helpers  # noqa: F401  (puts the checkout on the path)
from harness.core import user_env
from harness.host import server


class HostPathTests(unittest.TestCase):
    def tearDown(self):
        user_env.reset_refresh_throttle()

    def start(self, platform, path, *, login_env=None, win_reg=()):
        env = {} if path is None else {"PATH": path}
        with (
            patch.object(server.sys, "platform", platform),
            patch.dict(os.environ, env, clear=True),
            patch.object(user_env, "_probe_posix_login_env", return_value=login_env),
            patch.object(user_env, "macos_etc_paths", return_value=[]),
            patch.object(user_env, "_posix_user_bin_dirs", return_value=[]),
            patch.object(user_env, "windows_registry_path", return_value=list(win_reg)),
            patch.object(user_env, "_windows_user_bin_dirs", return_value=[]),
            patch.object(server, "serve", side_effect=lambda **_: dict(os.environ)),
        ):
            user_env.reset_refresh_throttle()
            return server.main([])

    def test_macos_gui_path_puts_login_shell_and_homebrew_ahead_of_usr_bin(self):
        sep = user_env._path_sep("darwin")
        system = sep.join(("/usr/bin", "/bin", "/usr/sbin", "/sbin"))
        login_path = sep.join(
            ("/Users/test/.nvm/versions/node/v22/bin", "/Users/test/.local/bin",
             "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")
        )
        result = self.start("darwin", system, login_env={"PATH": login_path, "NVM_DIR": "/Users/test/.nvm"})
        parts = result["PATH"].split(sep)
        self.assertLess(parts.index("/Users/test/.nvm/versions/node/v22/bin"), parts.index("/usr/bin"))
        self.assertLess(parts.index("/opt/homebrew/bin"), parts.index("/usr/bin"))
        self.assertEqual(result["NVM_DIR"], "/Users/test/.nvm")

    def test_macos_static_fallback_still_places_homebrew_ahead_of_usr_bin(self):
        sep = user_env._path_sep("darwin")
        system = sep.join(("/usr/bin", "/bin", "/usr/sbin", "/sbin"))
        result = self.start("darwin", system, login_env=None)
        parts = result["PATH"].split(sep)
        self.assertLess(parts.index("/opt/homebrew/bin"), parts.index("/usr/bin"))
        self.assertLess(parts.index("/usr/local/bin"), parts.index("/usr/bin"))

    def test_macos_preserves_leading_custom_prefix_and_does_not_repeat_entries(self):
        sep = user_env._path_sep("darwin")
        path = sep.join(("/custom/venv/bin", "/usr/bin", "/bin"))
        login_path = sep.join(("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"))
        result = self.start("darwin", path, login_env={"PATH": login_path})
        parts = result["PATH"].split(sep)
        self.assertEqual(parts[0], "/custom/venv/bin")
        self.assertLess(parts.index("/opt/homebrew/bin"), parts.index("/usr/bin"))
        self.assertEqual(len(parts), len(set(parts)))

    def test_macos_without_path_keeps_system_commands_available(self):
        sep = user_env._path_sep("darwin")
        result = self.start("darwin", None, login_env=None)
        parts = result["PATH"].split(sep)
        self.assertIn("/opt/homebrew/bin", parts)
        self.assertIn("/usr/local/bin", parts)
        for entry in [p for p in os.defpath.split(sep) if p]:
            self.assertIn(entry, parts)

    def test_linux_systemd_path_hydrates_user_toolchains_ahead_of_system_dirs(self):
        sep = user_env._path_sep("linux")
        systemd_path = sep.join(("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"))
        login_path = sep.join(("/home/test/.local/bin", "/home/test/.cargo/bin", systemd_path))
        result = self.start("linux", systemd_path, login_env={"PATH": login_path, "CARGO_HOME": "/home/test/.cargo"})
        parts = result["PATH"].split(sep)
        self.assertEqual(parts[:2], ["/home/test/.local/bin", "/home/test/.cargo/bin"])
        self.assertLess(parts.index("/home/test/.local/bin"), parts.index("/usr/bin"))
        self.assertEqual(result["CARGO_HOME"], "/home/test/.cargo")

    def test_windows_merges_registry_path_and_preserves_existing_prefix(self):
        result = self.start(
            "win32",
            r"C:\ActiveVenv\Scripts;C:\Windows\System32",
            win_reg=[r"C:\Windows\System32", r"C:\Users\alice\AppData\Roaming\npm"],
        )
        self.assertEqual(
            result["PATH"],
            r"C:\ActiveVenv\Scripts;C:\Windows\System32;C:\Users\alice\AppData\Roaming\npm",
        )


if __name__ == "__main__":
    unittest.main()
