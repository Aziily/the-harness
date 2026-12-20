"""Contract and regression tests for `harness.core.user_env` (Issue #534 SSOT)."""

from __future__ import annotations

import ast
import contextlib
import ntpath
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import helpers  # noqa: F401
from harness import providers, sdk
from harness.core import ssh as core_ssh, user_env


class SdkExportTests(unittest.TestCase):
    def test_sdk_exports_user_env_symbols(self):
        for name in ("user_env", "hydrate_user_env", "refresh_user_path"):
            with self.subTest(name=name):
                self.assertIn(name, dir(sdk))
                self.assertIsNotNone(getattr(sdk, name))
        self.assertIs(sdk.user_env, user_env)
        self.assertIs(sdk.hydrate_user_env, user_env.hydrate_user_env)
        self.assertIs(sdk.refresh_user_path, user_env.refresh_user_path)


class PosixPathMergeTests(unittest.TestCase):
    def test_macos_launchd_path_places_login_shell_homebrew_and_shims_before_usr_bin(self):
        sep = user_env._path_sep("darwin")
        merged = user_env.merge_posix_path(
            sep.join(("/usr/bin", "/bin", "/usr/sbin", "/sbin")),
            sep.join(("/Users/u/.nvm/versions/node/v22/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")),
            platform="darwin",
            home=Path("/Users/u"),
            isdir=lambda _p: False,
            etc_paths_fn=lambda: [],
        )
        parts = merged.split(sep)
        self.assertEqual(
            parts[:5],
            ["/Users/u/.nvm/versions/node/v22/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"],
        )

    def test_active_venv_prefix_stays_at_front_ahead_of_login_shell_path(self):
        sep = user_env._path_sep("darwin")
        merged = user_env.merge_posix_path(
            sep.join(("/proj/.venv/bin", "/usr/bin", "/bin")),
            sep.join(("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")),
            platform="darwin",
            home=Path("/Users/u"),
            isdir=lambda _p: False,
            etc_paths_fn=lambda: [],
        )
        parts = merged.split(sep)
        self.assertEqual(parts[:4], ["/proj/.venv/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"])

    def test_linux_systemd_default_path_places_login_toolchains_first(self):
        sep = user_env._path_sep("linux")
        systemd = sep.join(("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"))
        merged = user_env.merge_posix_path(
            systemd,
            sep.join(("/home/u/.cargo/bin", "/home/u/.local/bin", "/usr/local/bin", "/usr/bin", "/bin")),
            platform="linux",
            home=Path("/home/u"),
            isdir=lambda _p: False,
            etc_paths_fn=lambda: [],
        )
        parts = merged.split(sep)
        self.assertEqual(parts[:2], ["/home/u/.cargo/bin", "/home/u/.local/bin"])
        self.assertLess(parts.index("/home/u/.local/bin"), parts.index("/usr/local/bin"))

    def test_tilde_entries_in_etc_paths_d_expand_to_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            etc_paths = root / "paths"
            etc_paths.write_text("/usr/local/bin\n/usr/bin\n", encoding="utf-8")
            paths_d = root / "paths.d"
            paths_d.mkdir()
            (paths_d / "dotnet-cli-tools").write_text("~/.dotnet/tools\n", encoding="utf-8")
            entries = user_env.macos_etc_paths(etc_paths, paths_d, home=fake_home)
            self.assertEqual(entries, ["/usr/local/bin", "/usr/bin", str(fake_home / ".dotnet" / "tools")])

    def test_static_fallback_when_login_probe_fails_preserves_homebrew_and_user_bins_precedence(self):
        sep = user_env._path_sep("darwin")
        fake_home = Path("/Users/u")
        existing = {str(fake_home / ".local" / "bin"), "/opt/homebrew/sbin"}
        merged = user_env.merge_posix_path(
            sep.join(("/usr/bin", "/bin")),
            None,
            platform="darwin",
            home=fake_home,
            isdir=lambda p: p in existing,
            etc_paths_fn=lambda: ["/usr/local/bin", "/usr/bin", "/Library/TeX/texbin"],
        )
        parts = merged.split(sep)
        self.assertLess(parts.index(str(fake_home / ".local" / "bin")), parts.index("/usr/bin"))
        self.assertLess(parts.index("/opt/homebrew/bin"), parts.index("/usr/bin"))
        self.assertLess(parts.index("/opt/homebrew/sbin"), parts.index("/usr/bin"))
        self.assertIn("/Library/TeX/texbin", parts)
        self.assertEqual(len(parts), len(set(parts)))


class EnvAllowlistTests(unittest.TestCase):
    def tearDown(self):
        user_env.reset_refresh_throttle()

    def test_hydrate_user_env_strict_allowlist_and_setdefault_semantics(self):
        probed = {
            "PATH": "/opt/homebrew/bin:/usr/bin:/bin",
            # Allowed safe variables:
            "HTTP_PROXY": "http://proxy.corp:8080",
            "https_proxy": "http://proxy.corp:8443",
            "SSL_CERT_FILE": "/etc/ssl/corp.pem",
            "NODE_EXTRA_CA_CERTS": "/etc/ssl/node-ca.pem",
            "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
            "NVM_DIR": "/Users/alice/.nvm",
            "CARGO_HOME": "/Users/alice/.cargo",
            "HOMEBREW_PREFIX": "/opt/homebrew",
            "LANG": "en_US.UTF-8",
            "LC_CTYPE": "UTF-8",
            "XDG_CONFIG_HOME": "/Users/alice/.config",
            # Explicitly excluded runtime / L4 / credential variables:
            "PYTHONPATH": "/evil/site-packages",
            "PYTHONHOME": "/evil/python",
            "PYTHONSTARTUP": "/evil/startup.py",
            "VIRTUAL_ENV": "/other/.venv",
            "CONDA_PREFIX": "/opt/conda/envs/base",
            "CONDA_DEFAULT_ENV": "base",
            "DYLD_INSERT_LIBRARIES": "/evil/hook.dylib",
            "DYLD_LIBRARY_PATH": "/evil/lib",
            "LD_PRELOAD": "/evil/hook.so",
            "LD_LIBRARY_PATH": "/evil/lib",
            "HARNESS_DATA": "/evil/data",
            "HARNESS_HOME": "/evil/home",
            "OPENAI_API_KEY": "sk-shell-transient",
            "ANTHROPIC_API_KEY": "sk-ant-shell-transient",
            "OPENROUTER_API_KEY": "sk-or-shell-transient",
            "GITHUB_TOKEN": "ghp_transient",
        }
        initial = {"PATH": "/usr/bin:/bin", "HTTP_PROXY": "http://explicit.local:3128"}
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.dict(os.environ, initial, clear=True),
            mock.patch.object(user_env, "_probe_posix_login_env", return_value=probed),
            mock.patch.object(user_env, "macos_etc_paths", return_value=[]),
            mock.patch.object(user_env, "_posix_user_bin_dirs", return_value=[]),
        ):
            user_env.reset_refresh_throttle()
            user_env.hydrate_user_env()
            # Existing explicit value is preserved (setdefault semantics).
            self.assertEqual(os.environ["HTTP_PROXY"], "http://explicit.local:3128")
            # Missing allowlisted keys are hydrated.
            for key in (
                "https_proxy", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "SSH_AUTH_SOCK",
                "NVM_DIR", "CARGO_HOME", "HOMEBREW_PREFIX", "LANG", "LC_CTYPE", "XDG_CONFIG_HOME",
            ):
                self.assertEqual(os.environ.get(key), probed[key], f"missing allowlisted {key}")
            # Forbidden keys are never hydrated.
            for forbidden in (
                "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "VIRTUAL_ENV",
                "CONDA_PREFIX", "CONDA_DEFAULT_ENV", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH",
                "LD_PRELOAD", "LD_LIBRARY_PATH", "HARNESS_DATA", "HARNESS_HOME",
                "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GITHUB_TOKEN",
            ):
                self.assertNotIn(forbidden, os.environ, f"forbidden var leaked: {forbidden}")


class ShellDispatchTests(unittest.TestCase):
    def test_shell_probe_argv_covers_posix_and_non_posix_shells_with_spaces_in_exe(self):
        exe = "/Applications/The Harness.app/Contents/Resources/runtime/python/bin/python3"
        marker = "__HARNESS_ENV_abc123__"
        for shell in ("/bin/zsh", "/bin/bash", "/usr/local/bin/fish", "/bin/ksh"):
            argv = user_env._shell_probe_argv(shell, exe, marker)
            self.assertEqual(argv[:2], [shell, "-ilc"])
            self.assertIn("'/Applications/The Harness.app/Contents/Resources/runtime/python/bin/python3'", argv[2])
            self.assertIn("-E", argv[2])
            self.assertIn(marker, argv[2])
        for shell in ("/bin/sh", "/bin/dash"):
            argv = user_env._shell_probe_argv(shell, exe, marker)
            self.assertEqual(argv[:2], [shell, "-lc"])
        for shell in ("/bin/tcsh", "/bin/csh"):
            argv = user_env._shell_probe_argv(shell, exe, marker)
            self.assertEqual(argv[:2], [shell, "-c"])
        nu_argv = user_env._shell_probe_argv("/usr/local/bin/nu", exe, marker)
        self.assertEqual(nu_argv[:4], ["/usr/local/bin/nu", "-l", "-i", "-c"])
        self.assertIn("run-external", nu_argv[4])
        self.assertIn(exe, nu_argv[4])


@unittest.skipUnless(os.name == "posix", "requires a real POSIX shell")
class RealPosixLoginShellIntegrationTests(unittest.TestCase):
    def tearDown(self):
        user_env.reset_refresh_throttle()

    def test_real_bash_interactive_guard_banners_and_allowlist(self):
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash not installed")
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            custom_bin = fake_home / ".custom-nvm" / "bin"
            custom_bin.mkdir(parents=True)
            # Mimic Ubuntu/Debian default ~/.bashrc interactive guard + noisy MOTD & EXIT banner.
            rc = (
                'case $- in *i*) ;; *) return;; esac\n'
                'echo "Welcome to noisy MOTD banner"\n'
                'trap \'echo "Goodbye banner"\' EXIT\n'
                f'export PATH="{custom_bin}:$PATH"\n'
                f'export NVM_DIR="{fake_home / ".custom-nvm"}"\n'
                'export OPENAI_API_KEY="sk-should-not-leak"\n'
                'export PYTHONPATH="/should/not/leak"\n'
            )
            (fake_home / ".bashrc").write_text(rc, encoding="utf-8")
            (fake_home / ".bash_profile").write_text('[ -f "$HOME/.bashrc" ] && . "$HOME/.bashrc"\n', encoding="utf-8")

            minimal_env = {
                "HOME": str(fake_home),
                "SHELL": bash,
                "PATH": "/usr/bin:/bin",
            }
            with mock.patch.dict(os.environ, minimal_env, clear=True):
                user_env.reset_refresh_throttle()
                user_env.hydrate_user_env(timeout=5.0)
                parts = os.environ["PATH"].split(":")
                self.assertIn(str(custom_bin), parts)
                self.assertLess(parts.index(str(custom_bin)), parts.index("/usr/bin"))
                self.assertEqual(os.environ.get("NVM_DIR"), str(fake_home / ".custom-nvm"))
                self.assertNotIn("OPENAI_API_KEY", os.environ)
                self.assertNotIn("PYTHONPATH", os.environ)

    def test_hanging_dotfiles_with_background_child_times_out_and_kills_process_group(self):
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash not installed")
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            pid_file = fake_home / "bg.pid"
            # Spawn a background child inheriting stdout + block foreground so plain kill() would leak child.
            rc = (
                f'sleep 30 &\n'
                f'echo $! > "{pid_file}"\n'
                f'sleep 30\n'
            )
            (fake_home / ".bashrc").write_text(rc, encoding="utf-8")
            (fake_home / ".bash_profile").write_text('[ -f "$HOME/.bashrc" ] && . "$HOME/.bashrc"\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "SHELL": bash, "PATH": "/usr/bin:/bin"}, clear=True):
                started = time.monotonic()
                loaded = user_env._probe_posix_login_env(timeout=0.4)
                elapsed = time.monotonic() - started
            self.assertIsNone(loaded)
            self.assertLess(elapsed, 2.5)
            if pid_file.is_file():
                text = pid_file.read_text(encoding="utf-8").strip()
                if text.isdigit():
                    bg_pid = int(text)
                    time.sleep(0.05)
                    alive = True
                    try:
                        os.kill(bg_pid, 0)
                    except ProcessLookupError:
                        alive = False
                    except PermissionError:
                        alive = True
                    self.assertFalse(alive, f"background dotfile child {bg_pid} survived killpg")


class RefreshOnMissAndIsolationTests(unittest.TestCase):
    def tearDown(self):
        user_env.reset_refresh_throttle()

    def test_which_refreshes_path_on_miss_and_finds_hot_installed_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            initial_bin = fake_home / "initial-empty"
            initial_bin.mkdir()
            tool_name = "harness-hot-cli-test" + (".cmd" if os.name == "nt" else "")
            local_bin = fake_home / ".local" / "bin"

            env_patch = {"PATH": str(initial_bin), "HOME": str(fake_home)}
            if os.name == "nt":
                env_patch["USERPROFILE"] = str(fake_home)
                env_patch["PATHEXT"] = ".COM;.EXE;.BAT;.CMD"

            with (
                mock.patch.dict(os.environ, env_patch, clear=False),
                mock.patch.object(user_env, "_safe_home", return_value=fake_home),
                mock.patch.object(user_env, "_probe_posix_login_env", return_value=None),
                mock.patch.object(user_env, "windows_registry_path", return_value=[]),
                mock.patch.object(user_env, "macos_etc_paths", return_value=[]),
            ):
                user_env.reset_refresh_throttle()
                # Before install: misses cleanly.
                self.assertIsNone(user_env.which(tool_name))
                # Now simulate hot-installing the CLI into ~/.local/bin while host is running.
                local_bin.mkdir(parents=True)
                exe = local_bin / tool_name
                exe.write_text("@echo ok\n" if os.name == "nt" else "#!/bin/sh\necho ok\n", encoding="utf-8")
                if os.name != "nt":
                    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
                # Advance past throttle window.
                user_env.reset_refresh_throttle()
                found = providers.which_agent(tool_name)
                self.assertIsNotNone(found)
                self.assertEqual(Path(found).resolve(), exe.resolve())
                # Host os.environ["PATH"] itself was updated in-place.
                self.assertIn(str(local_bin), os.environ["PATH"])

    def test_refresh_user_path_is_throttled_within_min_interval(self):
        probe_calls = []

        def fake_probe(timeout=3.0):
            probe_calls.append(timeout)
            return None

        with (
            mock.patch.object(sys, "platform", "linux"),
            mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False),
            mock.patch.object(user_env, "_probe_posix_login_env", side_effect=fake_probe),
            mock.patch.object(user_env, "_posix_user_bin_dirs", return_value=[]),
        ):
            user_env.reset_refresh_throttle()
            user_env.refresh_user_path(min_interval=3.0)
            user_env.refresh_user_path(min_interval=3.0)
            user_env.refresh_user_path(min_interval=3.0)
            self.assertEqual(len(probe_calls), 1)
            user_env.refresh_user_path(min_interval=3.0, force=True)
            self.assertEqual(len(probe_calls), 2)

    def test_monkeypatched_shutil_which_skips_refresh_and_preserves_test_isolation(self):
        with (
            mock.patch("shutil.which", return_value=None) as patched_which,
            mock.patch.object(user_env, "refresh_user_path", side_effect=AssertionError("must not refresh")) as refresh,
        ):
            self.assertIsNone(user_env.which("claude"))
            self.assertIsNone(providers.which_agent("claude"))
            self.assertEqual(patched_which.call_count, 2)
            refresh.assert_not_called()


class WindowsRegistryUnificationTests(unittest.TestCase):
    def _fake_winreg(self, machine_path: str, user_path: str):
        HKLM, HKCU = object(), object()

        class _Key:
            def __init__(self, value: str):
                self._value = value

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        def open_key(root, subkey):
            if root is HKLM and subkey == user_env._WINDOWS_MACHINE_ENV:
                return _Key(machine_path)
            if root is HKCU and subkey == user_env._WINDOWS_USER_ENV:
                return _Key(user_path)
            raise OSError("missing key")

        def query_value(key, name):
            if name != "Path":
                raise OSError("missing value")
            return key._value, 2

        return SimpleNamespace(
            HKEY_LOCAL_MACHINE=HKLM,
            HKEY_CURRENT_USER=HKCU,
            OpenKey=open_key,
            QueryValueEx=query_value,
            ExpandEnvironmentStrings=ntpath.expandvars,
        )

    def test_windows_registry_expansion_dedup_and_merge_across_os(self):
        fake_reg = self._fake_winreg(
            r"C:\Windows\System32;C:\Program Files\Git\cmd",
            r"%USERPROFILE%\.local\bin;%APPDATA%\npm;c:\windows\system32\\",
        )
        with mock.patch.dict(
            os.environ,
            {"USERPROFILE": r"C:\Users\alice", "APPDATA": r"C:\Users\alice\AppData\Roaming"},
            clear=False,
        ):
            reg_entries = user_env.windows_registry_path(winreg_mod=fake_reg)
            self.assertEqual(
                reg_entries,
                [
                    r"C:\Windows\System32",
                    r"C:\Program Files\Git\cmd",
                    r"C:\Users\alice\.local\bin",
                    r"C:\Users\alice\AppData\Roaming\npm",
                ],
            )
            merged = user_env.merge_windows_path(
                r"C:\Proj\.venv\Scripts;C:\Windows\System32",
                winreg_mod=fake_reg,
                isdir=lambda _p: False,
            )
            self.assertEqual(
                merged,
                r"C:\Proj\.venv\Scripts;C:\Windows\System32;C:\Program Files\Git\cmd;"
                r"C:\Users\alice\.local\bin;C:\Users\alice\AppData\Roaming\npm",
            )

    def test_windows_path_strips_quotes_without_leaving_unclosed_quote(self):
        fake_reg = self._fake_winreg(
            r'C:\Tools;"%JAVA_HOME%\bin;%JAVA_HOME%\jre\bin;";'
            r'"C:\Program Files\Git\cmd";C:\WINDOWS\System32\WindowsPowerShell\v1.0\\',
            r' "C:\Users\alice\.local\bin" ;";"',
        )
        with mock.patch.dict(
            os.environ,
            {"JAVA_HOME": r"C:\Java\jdk"},
            clear=False,
        ):
            reg_entries = user_env.windows_registry_path(winreg_mod=fake_reg)
            self.assertEqual(
                reg_entries,
                [
                    r"C:\Tools",
                    r"C:\Java\jdk\bin",
                    r"C:\Java\jdk\jre\bin",
                    r"C:\Program Files\Git\cmd",
                    r"C:\WINDOWS\System32\WindowsPowerShell\v1.0\\",
                    r"C:\Users\alice\.local\bin",
                ],
            )
            current = (
                r'C:\Tools;"C:\Java\jdk\bin;'
                r'C:\Java\jdk\jre\bin;";'
                r"C:\WINDOWS\System32\WindowsPowerShell\v1.0\\"
            )
            merged = user_env.merge_windows_path(
                current,
                winreg_mod=fake_reg,
                isdir=lambda _p: False,
            )
            self.assertNotIn('"', merged)
            self.assertEqual(
                merged.split(";"),
                [
                    r"C:\Tools",
                    r"C:\Java\jdk\bin",
                    r"C:\Java\jdk\jre\bin",
                    r"C:\WINDOWS\System32\WindowsPowerShell\v1.0\\",
                    r"C:\Program Files\Git\cmd",
                    r"C:\Users\alice\.local\bin",
                ],
            )

    def test_app_terminal_and_shell_delegate_to_user_env_ssot(self):
        from harness_app import shell, terminal

        with (
            mock.patch.object(terminal.os, "name", "nt"),
            mock.patch.object(user_env, "merge_windows_path", return_value=r"C:\Fresh;C:\Tools") as merge_fn,
        ):
            self.assertEqual(terminal._fresh_windows_path(r"C:\Old"), r"C:\Fresh;C:\Tools")
            merge_fn.assert_called_once_with(r"C:\Old")

        with mock.patch.object(user_env, "terminal_path", return_value=["/a", "/b"]) as tp_fn:
            self.assertEqual(shell.terminal_path(new=True), ["/a", "/b"])
            tp_fn.assert_called_once_with(new=True)


class SshRemoteLoginEnvParityTests(unittest.TestCase):
    def _compile_remote_load_login_env(self):
        tree = ast.parse(core_ssh._REMOTE_AGENT_SCRIPT, filename="<remote-agent>")
        keep_names = {"_POSIX_DEFAULT_DIRS", "_DENIED_ENV_VARS", "_DENIED_ENV_PREFIXES", "_load_login_env"}
        selected = []
        for node in tree.body:
            if isinstance(node, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id in keep_names for t in node.targets):
                    selected.append(node)
            elif isinstance(node, ast.FunctionDef) and node.name == "_load_login_env":
                selected.append(node)
        mod = ast.Module(body=selected, type_ignores=[])
        ast.fix_missing_locations(mod)
        ns = {
            "contextlib": contextlib,
            "json": __import__("json"),
            "os": os,
            "pwd": user_env.pwd,
            "secrets": __import__("secrets"),
            "shlex": __import__("shlex"),
            "shutil": shutil,
            "signal": __import__("signal"),
            "subprocess": __import__("subprocess"),
            "sys": sys,
        }
        exec(compile(mod, "<remote-agent>", "exec"), ns)
        return ns["_load_login_env"]

    @unittest.skipUnless(os.name == "posix", "requires a real POSIX shell")
    def test_remote_ssh_load_login_env_uses_interactive_login_and_excludes_python_vars(self):
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash not installed")
        load_login_env = self._compile_remote_load_login_env()
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            tool_bin = fake_home / ".remote-tools" / "bin"
            tool_bin.mkdir(parents=True)
            rc = (
                'case $- in *i*) ;; *) return;; esac\n'
                'echo "SSH banner noise"\n'
                f'export PATH="{tool_bin}:$PATH"\n'
                'export PYTHONPATH="/remote/poison"\n'
                'export HARNESS_DATA="/remote/poison"\n'
                'export REMOTE_CUSTOM_VAR="visible"\n'
            )
            (fake_home / ".bashrc").write_text(rc, encoding="utf-8")
            (fake_home / ".bash_profile").write_text('[ -f "$HOME/.bashrc" ] && . "$HOME/.bashrc"\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "SHELL": bash, "PATH": "/usr/bin:/bin"}, clear=True):
                env, shell = load_login_env(timeout=5.0)
            self.assertEqual(shell, bash)
            parts = env["PATH"].split(":")
            self.assertIn(str(tool_bin), parts)
            self.assertLess(parts.index(str(tool_bin)), parts.index("/usr/bin"))
            self.assertEqual(env.get("REMOTE_CUSTOM_VAR"), "visible")
            self.assertNotIn("PYTHONPATH", env)
            self.assertNotIn("HARNESS_DATA", env)


if __name__ == "__main__":
    unittest.main()
