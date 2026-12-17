"""The command line's own flags."""

import contextlib
import io
import unittest
from unittest.mock import patch

import helpers  # noqa: F401  (the repository on sys.path)

from types import SimpleNamespace

from harness import __version__  # noqa: E402
from harness.cli import UsageError, _identity, _the_chat, main  # noqa: E402


class VersionTest(unittest.TestCase):
    def test_version_prints_the_core_version_and_exits_cleanly(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            main(["--version"])
        self.assertEqual(stop.exception.code, 0)
        self.assertEqual(out.getvalue(), f"the-harness {__version__}\n")


class ChatIdentityTest(unittest.TestCase):
    def test_external_agents_alone_provides_no_chat_identity(self):
        from harness_external_agents import host

        with patch("harness.extensions.modules", return_value=[host]):
            self.assertIsNone(_identity(SimpleNamespace()))


class _Host:
    def __init__(self, chats):
        self._chats = chats

    def get(self, path):
        return {"chats": self._chats}


class ContinueLastTest(unittest.TestCase):
    def test_continue_with_no_chats_is_a_clean_usage_error(self):
        args = SimpleNamespace(continue_last=True, session=None)
        with self.assertRaises(UsageError):
            _the_chat(_Host([]), "default", args, ask=False)

    def test_continue_returns_the_most_recently_updated_chat(self):
        chats = [{"chat": "old", "title": "a", "updated": 1},
                 {"chat": "new", "title": "b", "updated": 5}]
        args = SimpleNamespace(continue_last=True, session=None)
        self.assertEqual(_the_chat(_Host(chats), "default", args, ask=False), "new")


if __name__ == "__main__":
    unittest.main()
