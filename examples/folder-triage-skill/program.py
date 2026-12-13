"""Classify changed paths already supplied by a watched folder."""

from pathlib import PureWindowsPath

TYPES = {
    ".md": "documents", ".rst": "documents", ".txt": "documents", ".pdf": "documents",
    ".csv": "data", ".tsv": "data", ".json": "data", ".jsonl": "data",
    ".png": "images", ".jpg": "images", ".jpeg": "images", ".webp": "images",
}


def main(event):
    counts = dict.fromkeys(("documents", "data", "images", "other"), 0)
    if not isinstance(event, dict) or event.get("kind") != "folder.changed":
        return counts
    data = event.get("data")
    files = data.get("files") if isinstance(data, dict) else None
    if isinstance(files, list):
        paths = {path for path in files if isinstance(path, str) and path.strip()}
        for path in paths:
            suffix = PureWindowsPath(path).suffix.lower()
            counts[TYPES.get(suffix, "other")] += 1
    return counts
