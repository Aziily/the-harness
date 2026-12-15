"""Offline self-test for `material_audit`."""

from pathlib import Path
import runpy
import tempfile

if "main" not in globals():
    _ns = runpy.run_path(str(Path(__file__).resolve().with_name("program.py")))
    main = _ns["main"]
    classify_material = _ns["classify_material"]
    audit_materials = _ns["audit_materials"]

# 1. File classification & hygiene flags
cv_docx = classify_material("MIT-CSAIL/Weiyang_CV_draft_v2.docx")
assert cv_docx["category"] == "cv"
assert cv_docx["group"] == "MIT-CSAIL"
assert "draft_or_versioned_name" in cv_docx["issues"]
assert "needs_pdf_export" in cv_docx["issues"]

sop_pdf = classify_material("MIT-CSAIL/SOP_MIT_CSAIL.pdf")
assert sop_pdf["category"] == "statement"
assert sop_pdf["issues"] == []

slides = classify_material("slides/Interview_Deck.pptx")
assert slides["category"] == "slides"

# 2. Completeness audit (detects missing transcript & exported PDF clearance)
audit = audit_materials([
    "Weiyang_CV_draft_v2.docx",
    "Weiyang_CV_draft_v2.pdf",
    "SOP_MIT_CSAIL.pdf",
    "MIT-CSAIL/SOP_MIT_CSAIL.pdf",
])
assert audit["missing_core"] == ["transcript"]
assert "MIT-CSAIL" in audit["group_missing"]
docx_entry = next(it for it in audit["items"] if it["name"] == "Weiyang_CV_draft_v2.docx")
assert "needs_pdf_export" not in docx_entry["issues"]

# 3. Runtime event + busy deferral + gate mode + local folder scan
ev = {
    "seq": 10,
    "time": 1_800_000_000.0,
    "kind": "folder.changed",
    "place": "materials",
    "data": {"files": ["CV_draft.docx", "Transcript_2026.pdf"]},
}
held = main(event=ev, waiting=[ev], now=1_800_000_005.0, chat_busy=True)
assert held["holding"] is True and held["deferred_busy"] is True

res = main(event=ev, waiting=[ev], now=1_800_000_005.0, chat_busy=False)
assert "escalate" in res and "statement" in res["escalate"]
assert res["consume_seqs"] == [10]

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    (root / "Weiyang_CV.pdf").write_text("cv", encoding="utf-8")
    (root / "Personal_Statement.pdf").write_text("sop", encoding="utf-8")
    (root / "Transcript.pdf").write_text("gpa", encoding="utf-8")
    gated = main(event={}, waiting=[], now=1_800_000_010.0, sources=str(root), mode="gate")
    assert gated["ready"] is True
    assert gated["audit"]["missing_core"] == []
