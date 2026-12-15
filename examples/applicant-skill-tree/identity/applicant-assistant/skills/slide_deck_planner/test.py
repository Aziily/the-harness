"""Offline self-test for `slide_deck_planner`."""

from pathlib import Path
import runpy

if "main" not in globals():
    _ns = runpy.run_path(str(Path(__file__).resolve().with_name("program.py")))
    main = _ns["main"]
    build_deck_blueprint = _ns["build_deck_blueprint"]

profile = {
    "applicant_name": "Alex Lin",
    "research_theme": "Multimodal World Models for Embodied Agents",
    "projects": [
        {
            "title": "EchoWorld",
            "venue": "CVPR 2026",
            "problem": "Long-horizon video world models drift under sparse actions.",
            "method": "Action-conditioned KV-cache memory with closed-loop rollouts.",
            "result": "+14.2% task success rate on RoboCasa with 2.3x faster inference.",
        },
        {
            "title": "HarnessAgent",
            "venue": "NeurIPS 2026",
            "problem": "Resident desktop agents lack deterministic safety & interruptibility.",
            "method": "Git-backed Growing Behavior Tree + L4 approval gates.",
            "result": "0 unsafe external sends across 500 adversarial trials.",
        },
    ],
    "future_plan": "Build grounded world-model planning loops for real-world manipulation.",
}

advisor = {
    "name": "Prof. Alice Chen",
    "institution": "MIT",
    "lab": "CSAIL",
    "areas": ["world models", "robotics", "multimodal agents"],
    "recent_papers": ["WorldModel-Bench 2026"],
}

res = main(
    event={"seq": 41, "kind": "calendar.due", "data": {"kind": "interview_prep", "advisor": "Prof. Alice Chen"}},
    waiting=[],
    now=1_800_000_000.0,
    profile=profile,
    target_advisor=advisor,
    duration_min=15,
    deck_type="phd_interview",
    language="zh",
)
assert "escalate" in res
bp = res["blueprint"]
assert bp["core_slide_count"] >= 6
assert bp["backup_slide_count"] == 2
assert bp["estimated_spoken_min"] <= 15.0
assert bp["warnings"] == []
assert any(s["section"] == "advisor_fit" for s in bp["slides"])
assert res["consume_seqs"] == [41]
