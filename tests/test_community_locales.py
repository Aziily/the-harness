"""A community language is a code the settings accept and the page reads as a catalog."""

import json
from pathlib import Path
import unittest

import helpers  # noqa: F401  (puts the checkout on the path)
from harness import settings


LOCALES = Path(__file__).resolve().parent.parent / "packages" / "app" / "ui" / "static" / "locales"


class LanguageSettingTests(unittest.TestCase):
    def test_the_three_built_in_choices_are_kept(self):
        for value in ("system", "zh", "en"):
            self.assertEqual(settings.check("general", "language", value), value)

    def test_a_community_code_is_kept(self):
        for value in ("ja", "ko", "es", "pt-BR", "zh-Hant"):
            self.assertEqual(settings.check("general", "language", value), value)

    def test_a_code_that_is_not_one_is_refused(self):
        for value in ("ja/../en", "../ja", "JAPANESE", "it_IT", "", "ja;rm"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    settings.check("general", "language", value)

    def test_surrounding_spaces_are_trimmed_not_a_second_value(self):
        self.assertEqual(settings.check("general", "language", " ja "), "ja")

    def test_the_setting_stays_a_dropdown_that_lists_shipped_community_languages(self):
        row = settings.described()["general"]["language"]
        self.assertEqual(row["type"], "choice")
        self.assertEqual(row["choices"], ["system", "zh", "en", "ja"])
        self.assertEqual(row["labels"]["ja"], {"en": "日本語", "zh": "日本語"})
        # The validator is still what keeps a code typed into config.toml sane.
        self.assertEqual(settings.check("general", "language", "ko"), "ko")


class ShippedCatalogTests(unittest.TestCase):
    def test_every_shipped_catalog_is_offered_by_the_language_setting(self):
        choices = settings.described()["general"]["language"]["choices"]
        for file in sorted(LOCALES.glob("*.json")):
            self.assertIn(file.stem, choices, f"{file.name} is not in the Language dropdown")

    def test_every_catalog_is_keyed_by_an_english_string(self):
        files = sorted(LOCALES.glob("*.json"))
        self.assertTrue(files, "at least one community catalog ships with the page")
        for file in files:
            self.assertNotIn(file.stem, ("en", "zh"), f"{file.name} is a community language")
            entries = json.loads(file.read_text(encoding="utf-8"))
            self.assertIsInstance(entries, dict)
            for key, value in entries.items():
                self.assertTrue(key.strip(), f"{file.name}: an empty key")
                self.assertIsInstance(value, str)
                self.assertTrue(value.strip(), f"{file.name}: {key} is empty")


if __name__ == "__main__":
    unittest.main()
