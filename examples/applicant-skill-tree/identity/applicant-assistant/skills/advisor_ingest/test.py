"""Offline self-test for `advisor_ingest`."""

from pathlib import Path
import runpy
import tempfile

if "main" not in globals():
    _ns = runpy.run_path(str(Path(__file__).resolve().with_name("program.py")))
    main = _ns["main"]
    parse_delimited_advisors = _ns["parse_delimited_advisors"]
    parse_markdown_advisors = _ns["parse_markdown_advisors"]
    rank_advisors = _ns["rank_advisors"]

# 1. CSV parsing + Chinese/English column aliases
csv_text = (
    "name,university,lab,email,homepage,areas,deadline\n"
    "Prof. Alice Chen,MIT,CSAIL,achen@mit.edu,https://csail.mit.edu/~achen,\"multimodal, world model\",2026-12-15\n"
    "Prof. Bob Lee,Stanford,NLP Group,,https://nlp.stanford.edu/~blee,\"llm, reasoning\",2026-12-01\n"
)
rows = parse_delimited_advisors(csv_text, source="target.csv")
assert len(rows) == 2
assert rows[1]["missing_fields"] == ["email"]

# 2. Markdown parsing
md_text = (
    "## Prof. Alice Chen (MIT)\n"
    "- Email: achen@mit.edu\n"
    "- Research: robotics, embodied ai\n"
    "- Papers: WorldModel-Bench 2026\n"
)
md_rows = parse_markdown_advisors(md_text, source="notes.md")
assert len(md_rows) == 1 and md_rows[0]["email"] == "achen@mit.edu"

# 3. End-to-end file scan + deduplication + fit ranking
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    (root / "target.csv").write_text(csv_text, encoding="utf-8")
    (root / "notes.md").write_text(md_text, encoding="utf-8")
    res = main(
        event={"seq": 21, "kind": "folder.changed", "place": "advisors", "data": {"files": ["target.csv", "notes.md"], "root": str(root)}},
        waiting=[],
        now=1_800_000_000.0,
        applicant_interests=["multimodal", "world model", "robotics"],
    )
    assert "escalate" in res
    assert len(res["advisors"]) == 2
    top = res["advisors"][0]
    assert top["name"] == "Prof. Alice Chen"
    assert top["fit_score"] == 1.0
    assert "robotics" in top["areas"]
    assert res["consume_seqs"] == [21]
