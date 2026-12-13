"""Self-test run by the skill adopter."""

assert main({"kind": "folder.changed", "data": {"files": [
    "inbox/notes.MD", "reports/usage.csv", "photos\\cover.JPG", "README", "README",
]}}) == {"documents": 1, "data": 1, "images": 1, "other": 1}
assert sum(main({"kind": "feed.new_item", "data": {"files": ["note.md"]}}).values()) == 0
assert sum(main({"kind": "folder.changed", "data": {"files": [None, " ", 5]}}).values()) == 0
