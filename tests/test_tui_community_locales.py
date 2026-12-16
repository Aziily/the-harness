"""Terminal fallback for community languages runs with the terminal dependencies."""

import os
import unittest

import helpers  # noqa: F401  (puts the checkout on the path)


class TerminalFallbackTests(unittest.TestCase):
    def test_the_terminal_reads_english_for_a_community_language_instead_of_the_os_locale(self):
        from harness.tui import settings as tui

        previous = (os.environ.get("LC_ALL"), os.environ.get("LANG"))
        os.environ["LC_ALL"] = "zh_CN.UTF-8"
        try:
            self.assertEqual(tui.lang_of({"general": {"language": "ja"}}), "en")
            self.assertEqual(tui.lang_of({"general": {"language": "system"}}), "zh")
            self.assertEqual(tui.lang_of({"general": {"language": "zh"}}), "zh")
        finally:
            for name, value in zip(("LC_ALL", "LANG"), previous):
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


if __name__ == "__main__":
    unittest.main()
