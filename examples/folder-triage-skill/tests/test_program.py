"""Offline classification tests for the watched-folder example."""

from pathlib import Path
import runpy
import unittest


class FolderTriageTests(unittest.TestCase):
    def setUp(self):
        self.classify = runpy.run_path(str(Path(__file__).resolve().parents[1] / "program.py"))["main"]

    def test_classifies_paths_by_final_suffix(self):
        files = ["notes.MD", "incoming\\report.CSV", "photos/cover.JPEG", "archive.tar.gz", "notes.MD"]
        self.assertEqual(self.classify({"kind": "folder.changed", "data": {"files": files}}),
                         {"documents": 1, "data": 1, "images": 1, "other": 1})

    def test_ignores_events_without_file_lists(self):
        for event in (None, {"kind": "folder.changed"}, {"kind": "folder.changed", "data": {"files": "file.md"}},
                      {"kind": "feed.new_item", "data": {"files": ["file.md"]}}):
            with self.subTest(event=event):
                self.assertEqual(sum(self.classify(event).values()), 0)
