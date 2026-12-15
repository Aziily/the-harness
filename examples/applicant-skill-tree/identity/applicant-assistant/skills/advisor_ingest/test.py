"""Offline self-test for `advisor_ingest` (roster import + CV positioning + reputation ranking)."""

import json
from pathlib import Path
import runpy
import tempfile

if "main" not in globals():
    _ns = runpy.run_path(str(Path(__file__).resolve().with_name("program.py")))
    main = _ns["main"]
    parse_delimited_advisors = _ns["parse_delimited_advisors"]
    parse_markdown_advisors = _ns["parse_markdown_advisors"]

csv_text = (
    "name,university,lab,email,homepage,areas,deadline\n"
    "Prof. Alice Chen,MIT,CSAIL,achen@mit.edu,https://csail.mit.edu/~achen,\"multimodal, world model, robotics\",2026-12-20\n"
    "Prof. Bob Lee,Stanford,SVL,,https://svl.stanford.edu/~blee,\"robotics, manipulation\",2026-12-18\n"
    "Prof. Carol Wu,ETH Zurich,CVG,cwu@ethz.ch,https://cvg.ethz.ch/~cwu,\"world model, 3d vision\",2026-12-28\n"
)
rows = parse_delimited_advisors(csv_text, source="target.csv")
assert len(rows) == 3
assert rows[1]["missing_fields"] == ["email"]

md_text = (
    "## Prof. Alice Chen (MIT)\n"
    "- Email: achen@mit.edu\n"
    "- Papers: WorldModel-Bench 2026\n"
)
md_rows = parse_markdown_advisors(md_text, source="notes.md")
assert len(md_rows) == 1 and md_rows[0]["email"] == "achen@mit.edu"

profile = {
    "applicant_name": "Alex Lin",
    "gpa": 3.88,
    "gpa_scale": 4.0,
    "first_author_top_pubs": 2,
    "total_pubs": 4,
    "strong_letters": True,
    "interests": ["multimodal", "world model", "robotics"],
}

intel = {
    "advisors": [
        {
            "name": "Prof. Alice Chen",
            "email": "achen@mit.edu",
            "past_students_avg": {
                "avg_first_author_top_pubs": 2.0,
                "avg_total_pubs": 4.0,
                "avg_gpa": 3.85,
                "sample_size": 5,
                "sources": ["https://csail.mit.edu/~achen/people"],
            },
            "reputation": {
                "rating_5": 4.7,
                "mentoring_style": "hands-on, supportive, respects student authorship",
                "green_flags": ["on-time graduation", "strong industry & faculty placement"],
                "red_flags": [],
                "confidence": "high",
                "sources": ["lab alumni page", "1point3acres"],
            },
        },
        {
            "name": "Prof. Bob Lee",
            "institution": "Stanford",
            "past_students_avg": {
                "avg_first_author_top_pubs": 4.5,
                "avg_total_pubs": 8.0,
                "avg_gpa": 3.95,
                "sample_size": 4,
                "sources": ["https://svl.stanford.edu/~blee/members"],
            },
            "reputation": {
                "rating_5": 2.3,
                "mentoring_style": "high pressure micromanagement",
                "green_flags": [],
                "red_flags": ["high PhD attrition", "delayed graduation reports"],
                "confidence": "medium",
                "sources": ["RateMyProfessors", "Reddit r/gradadmissions"],
            },
        },
    ]
}

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    (root / "target.csv").write_text(csv_text, encoding="utf-8")
    (root / "notes.md").write_text(md_text, encoding="utf-8")
    (root / "applicant_profile.json").write_text(json.dumps(profile), encoding="utf-8")
    (root / "research_intel.json").write_text(json.dumps(intel), encoding="utf-8")

    res = main(
        event={"seq": 21, "kind": "folder.changed", "place": "advisors", "data": {"files": ["target.csv", "notes.md", "applicant_profile.json", "research_intel.json"], "root": str(root)}},
        waiting=[],
        now=1_800_000_000.0,
    )
    assert "escalate" in res and res["consume_seqs"] == [21]
    ranked = res["advisors"]
    assert ranked[0]["name"] == "Prof. Alice Chen"
    assert ranked[0]["positioning"]["tier"] == "target"
    assert ranked[0]["reputation_eval"]["rating_5"] == 4.7

    bob = next(a for a in ranked if a["name"] == "Prof. Bob Lee")
    assert bob["positioning"]["tier"] == "reach"
    assert len(bob["reputation_eval"]["red_flags"]) == 2
    assert bob["composite_score"] < ranked[0]["composite_score"]

    carol = next(a for a in ranked if a["name"] == "Prof. Carol Wu")
    assert carol["positioning"]["tier"] == "needs_intel"
    assert any(t["advisor"] == "Prof. Carol Wu" for t in res["web_research_tasks"])
