"""Offline self-test for `schedule_booking`."""

from datetime import datetime, timezone
from pathlib import Path
import runpy

if "main" not in globals():
    _ns = runpy.run_path(str(Path(__file__).resolve().with_name("program.py")))
    main = _ns["main"]
    evaluate_schedule = _ns["evaluate_schedule"]

now_ts = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc).timestamp()

# 1. Email interview invite with 2 slots (1 conflicts with booked class, 1 free)
email_ev = {
    "seq": 31,
    "time": now_ts,
    "kind": "email.received",
    "data": {
        "subject": "MIT CSAIL PhD Interview Slots",
        "body": "Are you free on 2026-12-18 09:00 EST or 2026-12-18 11:00 EST?",
        "tz": "America/New_York",
    },
}
booked = [
    {"title": "Existing Lab Meeting", "start": "2026-12-18T22:00:00", "duration_min": 60, "tz": "Asia/Shanghai"},
]
res = main(event=email_ev, waiting=[email_ev], now=now_ts, booked_slots=booked, local_tz="Asia/Shanghai")
assert "escalate" in res
assert res["consume_seqs"] == [31]
cands = res["schedule"]["candidates"]
assert len(cands) == 2
assert res["schedule"]["recommended_slot"] is not None
assert "11:00 EST" in res["schedule"]["recommended_slot"]["display"]
assert "2026-12-19 00:00 CST" in res["schedule"]["recommended_slot"]["display"]

# 2. Calendar deadline countdown + gate mode for downstream slide_deck_planner
cal_ev = {
    "seq": 32,
    "time": now_ts,
    "kind": "calendar.due",
    "data": {
        "kind": "interview_prep",
        "title": "MIT CSAIL PhD Interview",
        "advisor": "Prof. Alice Chen",
        "due_at": "2026-12-16T14:00:00-05:00",
        "tz": "America/New_York",
    },
}
gated = main(event=cal_ev, waiting=[cal_ev], now=now_ts, mode="gate", local_tz="Asia/Shanghai")
assert gated["ready"] is True
assert gated["schedule"]["deadlines"][0]["urgency"] == "critical"
assert len(gated["schedule"]["deadlines"][0]["prep_blocks"]) == 2
