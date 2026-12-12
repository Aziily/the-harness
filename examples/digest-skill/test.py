"""Offline self-test for the standalone `digest_skill` skill."""

from pathlib import Path
import runpy
import tempfile

if "main" not in globals():
    _ns = runpy.run_path(str(Path(__file__).resolve().with_name("program.py")))
    main = _ns["main"]
    build_digest = _ns["build_digest"]
    parse_markdown_log = _ns["parse_markdown_log"]
    parse_json_log = _ns["parse_json_log"]
    parse_rss_items = _ns["parse_rss_items"]


t0 = 1_796_400_000.0

# 1. Local Markdown, JSONL, and RSS/Atom parsing
md_items = parse_markdown_log("# Work\n- [09:30] Shipped digest skill\n", source="notes.md")
assert len(md_items) == 1 and md_items[0]["timestamp"] == "09:30" and md_items[0]["tags"] == ["Work"]

json_items = parse_json_log('{"title": "Build passed", "level": "info"}\n', source="ci.jsonl")
assert len(json_items) == 1 and json_items[0]["tags"] == ["info"]

rss_items = parse_rss_items(
    "<rss><channel><item><title>Release 1.0</title><pubDate>Mon, 01 Jan 2026</pubDate></item></channel></rss>",
    source="feed.xml",
)
assert len(rss_items) == 1 and rss_items[0]["title"] == "Release 1.0"

# 2. Real runtime events (`feed.new_item`, `calendar.due`, `folder.changed`) + holding/escalate/gate modes
ev_feed = {
    "seq": 1,
    "time": t0,
    "kind": "feed.new_item",
    "scope": "world",
    "place": "feeds",
    "data": {
        "feed_title": "Python Insider",
        "title": "Python 3.13.2 released",
        "link": "https://example.org/py313",
        "summary": "Security and bugfix release.",
    },
}
ev_cal = {
    "seq": 2,
    "time": t0 + 10.0,
    "kind": "calendar.due",
    "scope": "internal",
    "data": {"id": "standup", "title": "Weekly triage", "due_at": t0 + 10.0},
}
ev_folder = {
    "seq": 3,
    "time": t0 + 20.0,
    "kind": "folder.changed",
    "scope": "world",
    "place": "workspace",
    "data": {"files": ["notes.md", "events.jsonl"]},
}

# Holds when min_items=2 and only 1 event has arrived before max_wait_s
hold_res = main(event=ev_feed, waiting=[ev_feed], now=t0 + 5.0, min_items=2, max_wait_s=60.0)
assert hold_res.get("holding") is True
assert hold_res.get("recheck_in") == 55.0

# Busy chat defers without consuming
busy_res = main(event=ev_feed, waiting=[ev_feed], now=t0 + 5.0, chat_busy=True, min_items=1)
assert busy_res.get("holding") is True and busy_res.get("deferred_busy") is True

# Escalates once min_items is met across multiple event kinds
esc_res = main(
    event=ev_feed,
    waiting=[ev_feed, ev_cal, ev_folder],
    now=t0 + 20.0,
    min_items=2,
    match={"kinds": ["feed.new_item", "calendar.due", "folder.changed"]},
    date_label="2026-12-12",
)
assert esc_res.get("escalate")
assert esc_res["consume_seqs"] == [1, 2, 3]
assert "Python 3.13.2 released" in esc_res["escalate"]
assert "Weekly triage" in esc_res["escalate"]
assert "notes.md, events.jsonl" in esc_res["escalate"]

# Gate mode for Sequence composition
gate_res = main(event=ev_feed, waiting=[ev_feed], now=t0 + 60.0, min_items=2, max_wait_s=60.0, mode="gate")
assert gate_res.get("ready") is True
assert gate_res["consume_seqs"] == [1]

with tempfile.TemporaryDirectory() as tmp:
    p = Path(tmp) / "daily.md"
    p.write_text("- [10:00] Checked logs\n", encoding="utf-8")
    digest = build_digest(sources=p, events=[ev_feed], date_label="2026-12-12")
    assert "# Daily Digest (2026-12-12)" in digest
    assert "Checked logs" in digest
    assert "Python 3.13.2 released" in digest
