"""System 2 -> System 1 Policy Compiler and 0-LLM Decision Trace Recorder.

Records every autonomous wake decision into a bounded rolling JSONL trace
(`decision-trace.jsonl`, 0 LLM overhead) and compiles repeated, consistent System 2
decisions into governed Behavior Tree nodes under `learned_reactive` / `learned_proactive`,
gated by a 0-LLM historical Replay Precision Gate (>= 80% agreement, 0 negative feedback)
and `Tree.evolve(authority="own")`.
"""
from __future__ import annotations

from datetime import datetime
import json
import re
import threading
import time
from pathlib import Path
from typing import Any

from harness.sdk import atomic_write
from harness_agent.places import places as places_module
from harness_agent.tree.reactions import EVIDENCE_RANK, FACTS, holds, holds_tri, is_executable_skill_row, is_fallback_leaf

DECISION_TRACE_MAX = 200
REPLAY_MIN_PRECISION = 0.80
SILENT_MIN_MATCHES = 3
SILENT_MIN_RATE = 0.80
SKILL_MIN_MATCHES = 2
STREAK_GAP_SECONDS = 1800.0

# Compact objective Blackboard facts captured on every new `decision-trace.jsonl` row.
TRACE_SNAPSHOT_FACTS = (
    "asleep",
    "paused",
    "pace_ok",
    "proactive_mode",
    "learning_mode",
    "owner_active",
    "desktop_input_active",
    "working_in",
    "hour",
    "weekday",
    "is_weekend",
    "busy",
    "chat_busy",
    "place_thread_busy",
    "has_pending_work",
    "idle_settled",
    "fault_backoff_active",
    "calendar_active_block",
    "free_slot_minutes",
    "chat_others",
    "chat_place",
    "chat_mode",
    "chat_kind",
    "chat_trust",
    "room_addressed",
    "room_addressed_other",
    "room_from_owner",
    "context_fill_ratio",
    "context_fill_source",
)

# Unchanged builtin dispatch containers whose gate facts are historically implied when replaying
# legacy trace rows that pre-date `facts` snapshots (never applied to candidate/touched nodes).
_LEGACY_DISPATCH_ROUTING_NODES = frozenset({
    "awake_own",
    "paced_own",
    "unhandled_world",
    "learning_evolution",
})


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", str(text or "").lower()).strip("_")[:48] or "rule"


def snapshot_trace_facts(raw_facts: dict[str, Any] | None) -> dict[str, Any]:
    """Extract a compact, privacy-safe objective facts snapshot for `decision-trace.jsonl`."""
    if not isinstance(raw_facts, dict):
        return {}
    out: dict[str, Any] = {}
    for key in TRACE_SNAPSHOT_FACTS:
        if key not in raw_facts:
            continue
        val = raw_facts[key]
        if val is None or isinstance(val, (bool, int, float)):
            out[key] = val
        elif isinstance(val, str):
            out[key] = val[:80]
        elif isinstance(val, (list, tuple)):
            out[key] = [
                item for item in list(val)[:8]
                if isinstance(item, (str, int, float, bool)) and len(str(item)) <= 40
            ]
    return out


NON_RECOVERABLE_ERROR_KINDS = frozenset({
    "context_overflow",
    "auth_error",
    "config_error",
})


def classify_error_kind(error: BaseException | str | None, *, code: str | None = None) -> str:
    """Return a concise, privacy-safe error category for `decision-trace.jsonl`."""
    exc_name = type(error).__name__ if isinstance(error, BaseException) else ""
    text = f"{code or ''} {exc_name} {error or ''}".lower()
    if re.search(r"\b(?:http\s*)?429\b", text) or any(tok in text for tok in (
        "rate limit", "too many requests", "quota",
    )):
        return "rate_limit"
    try:
        from harness.sdk import is_context_overflow

        if error is not None and is_context_overflow(error):
            return "context_overflow"
    except Exception:
        pass
    if (
        re.search(r"\bset\s+[a-z0-9_]*_?api_key\b", text)
        or re.search(r"\b[a-z0-9_]*_?api_key\s+is\s+not\s+set\b", text)
        or re.search(r"\bmissing\s+(?:api\s+key|[a-z0-9_]*_?api_key)\b", text)
        or any(tok in text for tok in (
            "no such model", "model not found", "unsupported model",
            "invalid_model", "not configured", "config_error",
            "before selecting the",
            "requires an enabled language model", "requires base_url",
        ))
    ):
        return "config_error"
    if re.search(r"\b(?:http\s*)?(?:401|403)\b", text) or any(tok in text for tok in (
        "unauthorized", "invalid api key", "invalid_api_key", "api key",
        "authentication", "forbidden", "auth_error",
    )):
        return "auth_error"
    if any(tok in text for tok in (
        "maximum context length",
        "context_length_exceeded",
        "context length",
        "context window",
        "too many tokens",
        "prompt is too long",
        "token limit",
        "context_overflow",
    )):
        return "context_overflow"
    if any(tok in text for tok in ("timeout", "timed out")):
        return "timeout"
    if any(tok in text for tok in (
        "provider http", "http 4", "http 5", "status 4", "status 5",
        "bad gateway", "service unavailable", "http_error",
    )):
        return "http_error"
    if any(tok in text for tok in (
        "acp connection ended",
        "acp agent disconnected",
        "acp session is not connected",
    )):
        return "acp_error"
    if any(tok in text for tok in ("connection", "network", "dns", "refused", "reset by peer")):
        return "network_error"
    if exc_name == "AcpError" or any(tok in text for tok in (
        "acperror",
        "acp request failed",
        "acp_error",
    )):
        return "acp_error"
    if code and isinstance(code, str) and code.strip():
        return _slug(code)[:32]
    return "exception"


def is_error_recoverable(error_kind: str | None) -> bool:
    """Return False for deterministic/non-recoverable errors where blind retry cannot succeed."""
    kind = str(error_kind or "").strip().lower()
    if not kind:
        return True
    return kind not in NON_RECOVERABLE_ERROR_KINDS


def classify_error(error: BaseException | str | None, *, code: str | None = None) -> tuple[str, bool]:
    """Return `(error_kind, recoverable)` for objective error handling and trace recording."""
    kind = classify_error_kind(error, code=code)
    return kind, is_error_recoverable(kind)


class DecisionTrace:
    """Bounded rolling JSONL log of autonomous wake decisions (0 LLM cost)."""

    def __init__(self, directory: Path, max_entries: int = DECISION_TRACE_MAX):
        self.path = Path(directory) / "decision-trace.jsonl"
        self.max_entries = int(max_entries)
        self._lock = threading.RLock()

    def read(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self.path.is_file():
                return []
            rows: list[dict[str, Any]] = []
            try:
                for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        rows.append(obj)
            except OSError:
                return []
            return rows

    def _write_all(self, rows: list[dict[str, Any]]) -> None:
        trimmed = rows[-self.max_entries:]
        payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in trimmed)
        atomic_write(self.path, payload)

    def append(self, record: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            rows = self.read()
            raw_data = record.get("data")
            safe_data = (
                {str(k): v for k, v in list(raw_data.items())[:20]
                 if isinstance(v, (str, int, float, bool)) and len(str(v)) <= 160}
                if isinstance(raw_data, dict) else {}
            )
            raw_facts = record.get("facts")
            safe_facts: dict[str, Any] = {}
            if isinstance(raw_facts, dict):
                for fk, fv in list(raw_facts.items())[:40]:
                    fks = str(fk)
                    if fv is None or isinstance(fv, (bool, int, float)):
                        safe_facts[fks] = fv
                    elif isinstance(fv, str) and len(fv) <= 80:
                        safe_facts[fks] = fv
                    elif isinstance(fv, (list, tuple)):
                        safe_facts[fks] = [
                            item for item in list(fv)[:8]
                            if isinstance(item, (str, int, float, bool)) and len(str(item)) <= 40
                        ]
            err_kind = str(record.get("error_kind") or "").strip()[:64]
            err_rec = (
                bool(record["error_recoverable"])
                if "error_recoverable" in record and record["error_recoverable"] is not None
                else (is_error_recoverable(err_kind) if err_kind else None)
            )
            raw_mpath = record.get("matched_path")
            matched_path = [
                str(p).strip()[:80]
                for p in raw_mpath[:16]
                if isinstance(p, str) and p.strip()
            ] if isinstance(raw_mpath, (list, tuple)) else []
            achieves_val = str(record.get("achieves") or "").strip()[:200]
            raw_check_status = str(record.get("check_status") or "none").strip().lower()
            check_status = raw_check_status if raw_check_status in (
                "achieved", "unachieved", "pending", "check_disputed", "already_satisfied", "none"
            ) else "none"
            check_id_val = str(record.get("check_id") or "").strip()[:80]
            reason_val = str(record.get("reason") or "").strip()[:200]
            row = {
                "time": float(record.get("time") or time.time()),
                "chat": str(record.get("chat") or "main"),
                "place": record.get("place"),
                "place_kind": record.get("place_kind"),
                "trigger_node": record.get("trigger_node"),
                **({"matched_path": matched_path} if matched_path else {}),
                **({"achieves": achieves_val} if achieves_val else {}),
                "check_status": check_status,
                **({"check_id": check_id_val} if check_id_val else {}),
                **({"reason": reason_val} if reason_val else {}),
                "event_kind": record.get("event_kind"),
                "scope": record.get("scope") or "world",
                "addressed": bool(record.get("addressed", False)),
                "decision": str(record.get("decision") or "silent_done"),
                "skills_used": list(record.get("skills_used") or ()),
                "verbs_used": list(record.get("verbs_used") or ()),
                "feedback": record.get("feedback"),
                **({"from_owner": True} if record.get("from_owner") else {}),
                **({"error_kind": err_kind} if err_kind else {}),
                **({"error_recoverable": err_rec} if err_rec is not None else {}),
                **({"facts": safe_facts} if safe_facts else {}),
                **({"data": safe_data} if safe_data else {}),
            }
            rows.append(row)
            self._write_all(rows)
            return row

    def mark_check_disputed(self, skill_name: str, *, chat: str | None = None) -> bool:
        """Mark the most recent `unachieved` trace entry for `skill_name` as `check_disputed`."""
        target = str(skill_name or "").strip()
        if not target:
            return False
        with self._lock:
            rows = self.read()
            for row in reversed(rows):
                if chat is not None and row.get("chat") != chat:
                    continue
                if row.get("check_status") == "unachieved" and target in (row.get("skills_used") or ()):
                    row["check_status"] = "check_disputed"
                    self._write_all(rows)
                    return True
            return False

    def record_feedback(self, chat: str, feedback: str) -> bool:
        """Attach owner feedback ('positive' | 'negative') to the most recent wake trace in `chat`."""
        if feedback not in ("positive", "negative"):
            raise ValueError("feedback must be 'positive' or 'negative'")
        with self._lock:
            rows = self.read()
            for row in reversed(rows):
                if row.get("chat") == chat:
                    row["feedback"] = feedback
                    self._write_all(rows)
                    return True
            return False


def _fmt_trace_time(ts: Any) -> str | None:
    try:
        val = float(ts)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    try:
        return datetime.fromtimestamp(val).isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return None


def _answer_action(answer: dict[str, Any] | None) -> str:
    if not isinstance(answer, dict) or not answer:
        return "none"
    if "nothing" in answer:
        return "nothing"
    if "skill" in answer:
        return f"skill:{answer['skill']}"
    if "wake" in answer:
        return "wake"
    if "stop" in answer:
        return "stop"
    if "remind" in answer:
        return "remind"
    if "notify" in answer:
        return f"notify:{answer['notify']}"
    if "inject" in answer:
        return "inject"
    return ",".join(sorted(str(k) for k in answer.keys()))


def is_owner_row(row: dict[str, Any] | None) -> bool:
    """True when a `decision-trace.jsonl` row represents an owner-authored event or turn:
    direct `owner.message`, owner-scheduled `calendar.due`, OR owner messages posted inside
    shared rooms/channels (`from_owner`, `data.owner`, `data.from_owner`, `facts.room_from_owner`)."""
    if not isinstance(row, dict):
        return False
    ev_kind = str(row.get("event_kind") or "")
    data = row.get("data") if isinstance(row.get("data"), dict) else {}
    facts = row.get("facts") if isinstance(row.get("facts"), dict) else {}
    return bool(
        ev_kind == "owner.message"
        or row.get("scope") == "owner"
        or row.get("from_owner") is True
        or data.get("owner") is True
        or data.get("from_owner") is True
        or facts.get("room_from_owner") is True
        or (ev_kind == "calendar.due" and data.get("by") == "owner")
    )


def _trace_to_view(row: dict[str, Any]) -> dict[str, Any]:
    """Build a truthful Blackboard view from a `decision-trace.jsonl` row.

    Loads recorded `row['facts']` when present and derives objective clock facts (`hour`,
    `weekday`, `is_weekend`) from `row['time']` (and `chat_place` from `row['place']`) for
    legacy rows. NEVER fabricates default values (`False`/`None`) for unrecorded facts so
    Kleene 3-valued evaluation (`holds_tri`) treats missing dimensions as `Unknown`.
    """
    ts = float(row.get("time") or 0.0)
    data = dict(row["data"]) if isinstance(row.get("data"), dict) else {}
    event: dict[str, Any] = {
        "kind": row.get("event_kind") or "",
        "scope": row.get("scope") or "world",
        "place": row.get("place"),
        "addressed": bool(row.get("addressed", False)),
        "data": data,
    }
    if "by" in data:
        event["by"] = data["by"]
    raw_facts = row.get("facts")
    facts: dict[str, Any] = dict(raw_facts) if isinstance(raw_facts, dict) else {}
    if row.get("place") is not None and "chat_place" not in facts:
        facts["chat_place"] = row.get("place")
    if (
        data.get("owner") is True
        or data.get("from_owner") is True
        or (event["kind"] == "commons.message" and row.get("from_owner") is True)
    ):
        facts["room_from_owner"] = True
    elif "room_from_owner" not in facts:
        if event["kind"] == "commons.message" and isinstance(data.get("owner"), bool):
            facts["room_from_owner"] = data["owner"]
        elif event["kind"] == "commons.message" and isinstance(data.get("from_owner"), bool):
            facts["room_from_owner"] = data["from_owner"]
    if ts > 0:
        try:
            dt = datetime.fromtimestamp(ts)
            facts.setdefault("hour", dt.hour)
            facts.setdefault("weekday", dt.weekday())
            facts.setdefault("is_weekend", dt.weekday() >= 5)
        except (OSError, OverflowError, ValueError):
            pass
    return {"event": event, "facts": facts, "now": ts}


def _compute_streaks(
    rows: list[dict[str, Any]],
    *,
    target_decision: str,
    gap_seconds: float = STREAK_GAP_SECONDS,
) -> tuple[list[dict[str, Any]], int]:
    """Compute contiguous runs of `target_decision` in `rows`, breaking streaks on any other
    decision OR any timestamp gap > `gap_seconds` (so isolated wakes hours later never merge
    into an earlier burst)."""
    streaks: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []
    prev_ts: float | None = None
    max_len = 0

    def _flush() -> None:
        nonlocal max_len
        if not cur:
            return
        length = len(cur)
        if length > max_len:
            max_len = length
        if length >= 2:
            item: dict[str, Any] = {
                "start": _fmt_trace_time(cur[0].get("time")),
                "end": _fmt_trace_time(cur[-1].get("time")),
                "length": length,
            }
            if target_decision == "error":
                item["error_kinds"] = sorted({
                    str(r.get("error_kind") or "exception") for r in cur
                })
            else:
                item["events"] = sorted({
                    str(r.get("event_kind")) for r in cur if r.get("event_kind")
                })
            streaks.append(item)
        cur.clear()

    for r in rows:
        dec = str(r.get("decision") or "silent_done")
        try:
            ts = float(r.get("time") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        if dec != target_decision:
            _flush()
            prev_ts = None
            continue
        if cur and prev_ts is not None and prev_ts > 0 and ts > 0 and (ts - prev_ts) > gap_seconds:
            _flush()
        cur.append(r)
        prev_ts = ts if ts > 0 else prev_ts
    _flush()
    return streaks[-10:], max_len


def replay_check(
    when: dict[str, Any],
    do: dict[str, Any] | None,
    traces: list[dict[str, Any]],
    *,
    min_precision: float = REPLAY_MIN_PRECISION,
    require_check_achieved: bool = False,
) -> dict[str, Any]:
    """0-LLM historical Replay Precision Gate for compiled Behavior Tree candidates.

    Evaluates `(when, do)` over `traces` with Kleene 3-valued logic (`holds_tri`) and verifies:
      1. Rows missing referenced facts evaluate to `None` (`Unknown`), counted in
         `undetermined_count` (never silently folded into `matched` or `not matched`).
      2. When `matched == 0` and `undetermined_count > 0`, fails cleanly (`no_silent_state_folding`)
         reporting the missing fact dimensions instead of claiming a clean pass.
      3. Zero negative owner feedback on matched historical observations.
      4. Agreement precision >= `min_precision` whenever historical matches exist.
      5. When `require_check_achieved=True` (skill declares a CDL `check`), pending receipt rows
         stay out of the denominator and only `check_status == "achieved"` counts as agreement.
    """
    if not isinstance(when, dict) or not isinstance(do, dict):
        return {
            "ok": False, "matched": 0, "agreed": 0, "precision": 0.0,
            "negative_feedback": 0, "owner_events_affected": 0,
            "undetermined_count": 0, "missing_facts": [],
            "reason": "when and do must be dicts",
        }
    matched = 0
    agreed = 0
    negatives = 0
    owner_matched = 0
    undetermined = 0
    missing_facts: set[str] = set()
    for row in traces:
        row_missing: set[str] = set()
        try:
            verdict = holds_tri(when, _trace_to_view(row), missing_out=row_missing)
        except Exception:
            continue
        if verdict is None:
            undetermined += 1
            missing_facts.update(row_missing)
            continue
        if not verdict:
            continue
        if require_check_achieved and "skill" in do and row.get("check_status") == "pending":
            continue
        matched += 1
        if is_owner_row(row):
            owner_matched += 1
        fb = row.get("feedback")
        if fb == "negative":
            negatives += 1
            continue
        decision = row.get("decision")
        if "nothing" in do:
            if decision == "silent_done":
                agreed += 1
        elif "skill" in do:
            sname = do["skill"]
            if require_check_achieved:
                if sname in (row.get("skills_used") or ()) and row.get("check_status") == "achieved":
                    agreed += 1
            elif sname in (row.get("skills_used") or ()) or decision == "acted":
                agreed += 1
        elif "wake" in do or "remind" in do:
            if decision in ("replied", "acted"):
                agreed += 1
        else:
            agreed += 1
    sorted_missing = sorted(missing_facts)
    if matched == 0:
        if undetermined > 0:
            dims = ", ".join(sorted_missing) if sorted_missing else "unrecorded facts"
            return {
                "ok": False, "matched": 0, "agreed": 0, "precision": 0.0,
                "negative_feedback": 0, "owner_events_affected": 0,
                "undetermined_count": undetermined,
                "missing_facts": sorted_missing,
                "reason": f"replay undetermined: {undetermined} historical trace(s) missing fact(s): {dims}",
            }
        return {
            "ok": True, "matched": 0, "agreed": 0, "precision": 1.0,
            "negative_feedback": 0, "owner_events_affected": 0,
            "undetermined_count": 0, "missing_facts": [],
            "reason": "no conflicting historical traces",
        }
    precision = round(agreed / matched, 4)
    if "nothing" in do and owner_matched > 0:
        return {
            "ok": False, "matched": matched, "agreed": agreed, "precision": precision,
            "negative_feedback": negatives, "owner_events_affected": owner_matched,
            "undetermined_count": undetermined, "missing_facts": sorted_missing,
            "reason": f"cannot mute owner-authored event(s): {owner_matched} matched historical trace(s) are from the owner",
        }
    if negatives > 0:
        return {
            "ok": False, "matched": matched, "agreed": agreed, "precision": precision,
            "negative_feedback": negatives, "owner_events_affected": owner_matched,
            "undetermined_count": undetermined,
            "missing_facts": sorted_missing,
            "reason": f"{negatives} matched historical trace(s) had negative owner feedback",
        }
    if precision < min_precision:
        return {
            "ok": False, "matched": matched, "agreed": agreed, "precision": precision,
            "negative_feedback": 0, "owner_events_affected": owner_matched,
            "undetermined_count": undetermined,
            "missing_facts": sorted_missing,
            "reason": f"replay precision {precision:.0%} below gate {min_precision:.0%} ({agreed}/{matched})",
        }
    extra = (
        f"; {undetermined} undetermined missing {', '.join(sorted_missing)}"
        if undetermined > 0
        else ""
    )
    return {
        "ok": True, "matched": matched, "agreed": agreed, "precision": precision,
        "negative_feedback": 0, "owner_events_affected": owner_matched,
        "undetermined_count": undetermined,
        "missing_facts": sorted_missing,
        "reason": f"replay gate passed ({agreed}/{matched}, {precision:.0%}{extra})",
    }


class PolicyCompiler:
    """Compiles repeated System 2 decisions into governed System 1 Behavior Tree nodes."""

    def __init__(self, life):
        self.life = life
        self.identity = life.identity
        self.trace = DecisionTrace(self.identity.directory)

    def live_vocabulary(self) -> dict[str, Any]:
        """Exact live schema injected into background review & dreaming prompts so the model
        never hallucinates unknown facts, places, event kinds, or skill names."""
        traces = self.trace.read()
        observed_events = sorted({str(r.get("event_kind")) for r in traces if r.get("event_kind")})[-30:]
        places_info = [
            {
                "id": p.id,
                "kind": p.kind,
                "proactive": places_module.proactive(self.identity, p.row),
            }
            for p in self.life.places.values()
        ]
        skills_info = [
            {
                "name": s["name"],
                "evidence": s.get("evidence"),
                "description": (s.get("description") or "")[:120],
            }
            for s in self.life.learning.skills()
            if not s.get("archived")
        ]
        soul_path = self.identity.directory / "SOUL.md"
        soul = ""
        if soul_path.is_file():
            try:
                soul = soul_path.read_text(encoding="utf-8", errors="replace").strip()[:2000]
            except OSError:
                soul = ""
        return {
            "facts": list(FACTS),
            "places": places_info,
            "observed_events": observed_events,
            "skills": skills_info,
            "soul": soul,
            "tree": self.life.tree.describe(),
        }

    def recent_wake_summary(
        self,
        limit: int = 15,
        *,
        window: int = 100,
        streak_gap_seconds: float = STREAK_GAP_SECONDS,
    ) -> dict[str, Any]:
        """Pure-data summary of recent wakes and repeated `(event, place, decision)` patterns
        from `decision-trace.jsonl` (0 LLM cost).

        Separates `error` turns from true `silent_done` idle no-ops and breaks consecutive
        streaks across large time gaps (> `streak_gap_seconds`).
        """
        eff_limit = max(1, int(limit))
        eff_window = max(eff_limit, int(window))
        traces = self.trace.read()
        window_rows = traces[-eff_window:]
        recent_wakes = [
            {
                "time": _fmt_trace_time(r.get("time")),
                "event": r.get("event_kind"),
                "place": r.get("place"),
                "node": r.get("trigger_node"),
                **({"matched_path": r["matched_path"]} if r.get("matched_path") else {}),
                "decision": r.get("decision"),
                **({"error_kind": r["error_kind"]} if r.get("error_kind") else {}),
                **({"error_recoverable": bool(r["error_recoverable"])}
                   if "error_recoverable" in r and r.get("error_recoverable") is not None else {}),
            }
            for r in traces[-eff_limit:]
        ]
        counts: dict[tuple[str, str | None, str], int] = {}
        err_counts: dict[tuple[str, str | None, str], int] = {}
        silent_noop_count = 0
        error_count = 0
        for r in window_rows:
            dec = str(r.get("decision") or "silent_done")
            if dec == "error":
                error_count += 1
                ev_err = str(r.get("event_kind") or "").strip() or "unknown"
                ekey = (ev_err, r.get("place"), str(r.get("error_kind") or "exception"))
                err_counts[ekey] = err_counts.get(ekey, 0) + 1
                continue
            if dec == "silent_done":
                silent_noop_count += 1
            ev = str(r.get("event_kind") or "").strip()
            if not ev:
                continue
            key = (ev, r.get("place"), dec)
            counts[key] = counts.get(key, 0) + 1
        repeat_patterns = [
            {"event": ev, "place": pl, "decision": dec, "count": cnt}
            for (ev, pl, dec), cnt in sorted(
                counts.items(),
                key=lambda kv: (-kv[1], kv[0][0], str(kv[0][1] or ""), kv[0][2]),
            )
            if cnt >= 2
        ][:15]
        error_patterns = [
            {"event": ev, "place": pl, "error_kind": ek, "count": cnt}
            for (ev, pl, ek), cnt in sorted(
                err_counts.items(),
                key=lambda kv: (-kv[1], kv[0][0], str(kv[0][1] or ""), kv[0][2]),
            )
        ][:15]
        silent_streaks, longest_silent_streak = _compute_streaks(
            window_rows, target_decision="silent_done", gap_seconds=float(streak_gap_seconds)
        )
        error_streaks, longest_error_streak = _compute_streaks(
            window_rows, target_decision="error", gap_seconds=float(streak_gap_seconds)
        )
        return {
            "recent_wakes": recent_wakes,
            "repeat_patterns": repeat_patterns,
            "silent_noop_count": silent_noop_count,
            "error_count": error_count,
            "error_patterns": error_patterns,
            "longest_silent_streak": longest_silent_streak,
            "longest_error_streak": longest_error_streak,
            "silent_streaks": silent_streaks,
            "error_streaks": error_streaks,
        }

    def preview_evolve(
        self,
        *,
        authority: str,
        request: dict[str, Any],
        chat: str,
        skills: dict[str, Any],
        places: dict[str, Any],
        origin: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Zero-side-effect dry-run of a Behavior Tree evolution candidate.

        Clones the live tree purely in memory, applies the candidate op(s) through the real
        `Tree.evolve` + Invariant Gate validator, then replays recent `decision-trace.jsonl`
        observations side-by-side through BEFORE vs AFTER using Kleene 3-valued `holds_tri`.
        """
        raw_preview_op = request.get("preview_op")
        if raw_preview_op is not None and str(raw_preview_op).strip():
            preview_op = str(raw_preview_op).strip().lower()
        else:
            preview_op = "batch" if request.get("ops") else "add"
        if preview_op == "preview":
            raise ValueError("preview_op cannot be 'preview'")

        raw_window = request.get("window_hours")
        if raw_window is None:
            window_hours: int | float = 72
        else:
            try:
                wf = float(raw_window)
            except (TypeError, ValueError) as exc:
                raise ValueError("window_hours must be a positive number") from exc
            if wf <= 0:
                raise ValueError("window_hours must be a positive number")
            window_hours = int(wf) if wf.is_integer() else wf

        before_tree = self.life.tree.clone_memory()
        after_tree = self.life.tree.clone_memory()
        before_raw = before_tree._raw_nodes_map()
        eff_anchor = None
        if preview_op == "add":
            if request.get("anchor_leaf"):
                eff_anchor = str(request.get("anchor_leaf") or "").strip() or None
            elif hasattr(self.life, "_resolve_default_anchor_leaf"):
                eff_anchor = self.life._resolve_default_anchor_leaf(chat, request)
        evolve_res = after_tree.evolve(
            authority=authority,
            op=preview_op,
            name=str(request.get("name") or ""),
            when=request.get("when"),
            do=request.get("do"),
            parent=request.get("parent"),
            under=request.get("under"),
            before=request.get("before"),
            after=request.get("after"),
            order=request.get("order"),
            target=request.get("target"),
            anchor_leaf=eff_anchor,
            about=str(request.get("about") or "") if request.get("about") is not None else None,
            kind=request.get("kind"),
            policy=request.get("policy"),
            selection=request.get("selection"),
            tags=request.get("tags"),
            decorator=request.get("decorator"),
            ops=request.get("ops"),
            skills=skills,
            places=places,
            origin=origin,
        )
        growth_meta: dict[str, Any] = {}
        if isinstance(evolve_res, dict):
            for gk in ("growth_mode", "ancestor_chain", "wrapped_leaf", "wrapper", "anchor_leaf", "goal_sibling", "achieves"):
                if evolve_res.get(gk) is not None:
                    growth_meta[gk] = evolve_res[gk]
        after_raw = after_tree._raw_nodes_map()
        touched_nodes = {
            name for name in (set(before_raw) | set(after_raw))
            if before_raw.get(name) != after_raw.get(name)
        }
        req_name = str(
            request.get("name")
            or (request.get("target") if preview_op in ("edit", "move", "enable", "disable", "remove") else "")
            or ""
        ).strip()
        if req_name:
            touched_nodes.add(req_name)

        now = float(self.life.clock())
        cutoff = now - float(window_hours) * 3600.0
        traces = [r for r in self.trace.read() if float(r.get("time") or 0.0) >= cutoff]

        changed_count = 0
        undetermined_count = 0
        missing_facts: set[str] = set()
        owner_events_in_sample = 0
        owner_events_affected = 0
        newly_absorbed_count = 0
        newly_woken_count = 0
        newly_skill_count = 0
        changes: list[dict[str, Any]] = []

        for row in traces:
            strict_view = _trace_to_view(row)
            row_has_facts = isinstance(row.get("facts"), dict) and bool(row.get("facts"))
            ev_kind = str(row.get("event_kind") or "")
            data = row.get("data") if isinstance(row.get("data"), dict) else {}
            owner_row = is_owner_row(row)
            if owner_row:
                owner_events_in_sample += 1
            is_direct_owner_event = bool(
                ev_kind == "owner.message"
                or row.get("scope") == "owner"
                or (ev_kind == "calendar.due" and data.get("by") == "owner")
            )
            legacy_routing_view = None
            if not row_has_facts and not is_direct_owner_event:
                legacy_facts = dict(strict_view["facts"])
                legacy_facts.setdefault("asleep", False)
                legacy_facts.setdefault("paused", False)
                legacy_facts.setdefault("pace_ok", True)
                legacy_facts.setdefault("proactive_mode", "on")
                legacy_facts.setdefault("learning_mode", "on")
                legacy_facts.setdefault("chat_busy", False)
                legacy_facts.setdefault("place_thread_busy", False)
                legacy_routing_view = {**strict_view, "facts": legacy_facts}

            row_undetermined = False
            row_missing: set[str] = set()
            visited_touched: set[str] = set()

            def _eval_when_preview(node: dict[str, Any], view: dict[str, Any]) -> bool:
                nonlocal row_undetermined
                nname = str(node.get("name") or "")
                if (
                    legacy_routing_view is not None
                    and nname in _LEGACY_DISPATCH_ROUTING_NODES
                    and nname not in touched_nodes
                ):
                    routed = {**view, "facts": legacy_routing_view["facts"]}
                    return holds_tri(node["when"], routed) is True
                node_missing: set[str] = set()
                verdict = holds_tri(node["when"], view, missing_out=node_missing)
                if nname in touched_nodes:
                    visited_touched.add(nname)
                    if verdict is None:
                        row_undetermined = True
                        row_missing.update(node_missing)
                return verdict is True

            before_res = before_tree.judge(strict_view, eval_when=_eval_when_preview, record_use=False)
            after_res = after_tree.judge(strict_view, eval_when=_eval_when_preview, record_use=False)

            # Also probe touched non-inject candidate rules that were shadowed or pure-situation
            # so missing fact dimensions are still surfaced truthfully on applicable rows.
            if not is_direct_owner_event:
                for tname in touched_nodes:
                    if tname in visited_touched:
                        continue
                    t_tree = after_tree if after_tree.node(tname) is not None else before_tree
                    tnode = t_tree.node(tname)
                    if tnode is None or not tnode.get("enabled", True):
                        continue
                    tdo = tnode.get("do")
                    if isinstance(tdo, dict) and "inject" in tdo:
                        continue
                    # In Kleene 3-valued logic, an unvisited child under an ancestor whose guard
                    # is definitively False (or disabled) cannot apply to this row (`False AND Unknown = False`).
                    anc_blocks = False
                    for anc_name in t_tree.path_of(tname)[:-1]:
                        anc = t_tree.node(anc_name)
                        if anc is None or not anc.get("enabled", True):
                            anc_blocks = True
                            break
                        if (
                            legacy_routing_view is not None
                            and anc_name in _LEGACY_DISPATCH_ROUTING_NODES
                            and anc_name not in touched_nodes
                        ):
                            anc_view = {**strict_view, "facts": legacy_routing_view["facts"]}
                        else:
                            anc_view = strict_view
                        if holds_tri(anc["when"], anc_view) is False:
                            anc_blocks = True
                            break
                    if anc_blocks:
                        continue
                    tmissing: set[str] = set()
                    tverdict = holds_tri(tnode["when"], strict_view, missing_out=tmissing)
                    if tverdict is None:
                        row_undetermined = True
                        row_missing.update(tmissing)

            if row_undetermined:
                undetermined_count += 1
                missing_facts.update(row_missing)

            before_node = before_res.get("node") if isinstance(before_res, dict) else None
            after_node = after_res.get("node") if isinstance(after_res, dict) else None
            before_ans = before_res.get("answer") if isinstance(before_res, dict) else None
            after_ans = after_res.get("answer") if isinstance(after_res, dict) else None
            before_action = _answer_action(before_ans)
            after_action = _answer_action(after_ans)
            if before_node == after_node and before_action == after_action:
                continue
            changed_count += 1
            if owner_row:
                owner_events_affected += 1
            before_dict = before_ans if isinstance(before_ans, dict) else {}
            after_dict = after_ans if isinstance(after_ans, dict) else {}
            if "nothing" in after_dict and "nothing" not in before_dict:
                newly_absorbed_count += 1
            if "wake" in after_dict and "wake" not in before_dict:
                newly_woken_count += 1
            if "skill" in after_dict and "skill" not in before_dict:
                newly_skill_count += 1
            changes.append({
                "time": _fmt_trace_time(row.get("time")),
                "event": row.get("event_kind"),
                "place": row.get("place"),
                **({"from_owner": True} if owner_row else {}),
                "before_node": before_node,
                "before_action": before_action,
                "after_node": after_node,
                "after_action": after_action,
            })

        canary_view = {
            "event": {
                "kind": "owner.message",
                "scope": "owner",
                "place": None,
                "addressed": True,
                "data": {},
            },
            "facts": {
                "asleep": False,
                "paused": False,
                "pace_ok": True,
                "proactive_mode": "on",
                "learning_mode": "on",
                "owner_active": False,
                "working_in": [],
                "chat_busy": False,
                "place_thread_busy": False,
                "busy": False,
                "has_pending_work": False,
            },
            "now": now,
        }
        after_canary = after_tree.judge(canary_view, record_use=False)
        after_canary_wake = (
            after_canary.get("answer", {}).get("wake")
            if isinstance(after_canary, dict) and isinstance(after_canary.get("answer"), dict)
            else None
        )
        direct_owner_message_protected = bool(
            isinstance(after_canary, dict)
            and after_canary.get("node") == "owner_message"
            and isinstance(after_canary_wake, dict)
            and after_canary_wake.get("whose") == "owner"
        )
        owner_message_protected = bool(
            direct_owner_message_protected and owner_events_affected == 0
        )
        owner_changes = [c for c in changes if c.get("from_owner")]
        non_owner_changes = [c for c in changes if not c.get("from_owner")]

        return {
            "preview": True,
            "valid": True,
            "invariant_ok": True,
            "preview_op": preview_op,
            "window_hours": window_hours,
            "replayed_events": len(traces),
            "changed_count": changed_count,
            "undetermined_count": undetermined_count,
            "missing_facts": sorted(missing_facts),
            "owner_events_in_sample": owner_events_in_sample,
            "owner_events_affected": owner_events_affected,
            "direct_owner_message_protected": direct_owner_message_protected,
            "owner_message_protected": owner_message_protected,
            "newly_absorbed_count": newly_absorbed_count,
            "newly_woken_count": newly_woken_count,
            "newly_skill_count": newly_skill_count,
            "changes": owner_changes + non_owner_changes[-10:],
            "non_owner_changes_truncated": len(non_owner_changes) > 10,
            "rollback_op": "git_revert",
            **growth_meta,
        }

    def admit_candidate(
        self,
        *,
        name: str,
        when: dict[str, Any] | None,
        do: dict[str, Any] | None,
        under: str | None = None,
        parent: str | None = None,
        before: str | None = None,
        after: str | None = None,
        anchor_leaf: str | None = None,
        about: str = "",
        kind: str | None = None,
        policy: str | None = None,
        decorator: dict[str, Any] | None = None,
        origin_chat: str = "main",
        require_matches: int = 0,
    ) -> dict[str, Any]:
        """Validate and admit a candidate via `Tree.evolve(authority='own')`, respecting
        learning.mode (off/frozen/review_first/on). Structural composites (`selector`/`sequence`/
        `parallel`), `inject` leaves, and open `action` nodes bypass historical event
        `replay_check` cleanly."""
        mode = self.life.learning.mode()
        if mode in ("frozen", "off"):
            return {"ok": False, "reason": f"learning mode is {mode}"}
        eff_parent = parent if parent is not None else under
        is_structural_or_context = (
            kind in ("selector", "sequence", "parallel")
            or eff_parent == "root"
            or (isinstance(do, dict) and "inject" in do)
            or (isinstance(when, dict) and "action" in when)
            or do is None
        )
        skills_map = {r["name"]: r for r in self.life.learning.skills()}
        gate: dict[str, Any] = {"ok": True, "matched": 0, "agreed": 0, "precision": 1.0, "reason": "structural/context node"}
        if not is_structural_or_context:
            traces = self.trace.read()
            req_achieved = bool(
                isinstance(do, dict)
                and isinstance(do.get("skill"), str)
                and (skills_map.get(do["skill"]) or {}).get("check")
            )
            gate = replay_check(when or {}, do or {}, traces, require_check_achieved=req_achieved)
            if not gate["ok"]:
                return {"ok": False, "reason": gate["reason"], "replay": gate}
            eff_min = max(require_matches, 1) if (isinstance(do, dict) and "nothing" in do and traces) else require_matches
            if eff_min > 0 and gate["matched"] < eff_min:
                return {"ok": False, "reason": f"insufficient replay matches ({gate['matched']} < {eff_min})",
                        "replay": gate}
        places_map = {pid: {"kind": p.kind} for pid, p in self.life.places.items()}
        try:
            row = self.life.tree.evolve(
                authority="own",
                op="add",
                name=name,
                when=when,
                do=do,
                parent=eff_parent,
                before=before,
                after=after,
                anchor_leaf=anchor_leaf,
                about=about,
                kind=kind,
                policy=policy,
                decorator=decorator,
                skills=skills_map,
                places=places_map,
                origin={"chat": origin_chat, "time": self.life.clock(), "compiler": "policy_compiler", "replay": gate},
            )
        except (ValueError, TypeError) as error:
            return {"ok": False, "reason": str(error), "replay": gate}
        if mode == "review_first":
            self.life.tree.enable(row["name"], False)
        self.life.chats.record(
            origin_chat,
            "learned",
            kind="reaction",
            name=row["name"],
            evidence=row.get("evidence", "proposed"),
            under=row.get("parent"),
            op="add",
            replay_precision=gate["precision"],
            replay_matched=gate["matched"],
        )
        return {"ok": True, "node": row, "replay": gate}

    def _internal(self, kind: str, rows=()) -> bool:
        return kind in self.life._INTERNAL_KINDS or any(r.get("scope") == "internal" for r in rows)

    def _drop_internal_mutes(self) -> None:
        """Remove silence filters compiled earlier for the agent's own internal events."""
        for node in list(self.life.tree.data.get("nodes", ())):
            if (
                (node.get("origin") or {}).get("compiler") == "policy_compiler"
                and (node.get("do") or {}).get("nothing")
                and self._internal(str((node.get("when") or {}).get("event") or ""))
            ):
                try:
                    self.life.tree.evolve(authority="own", op="remove", name=node["name"])
                except (ValueError, TypeError):
                    continue

    def distill(self) -> dict[str, Any]:
        """0-LLM deterministic distillation of `decision-trace.jsonl` during idle consolidation:
        1. Silent filter compilation: same (place, event_kind) woken >= 3 times with >= 80%
           `silent_done` and 0 negative feedback -> compile `{"nothing": True}` under `awake_own`
           before `paced_own`.
        2. Skill takeover compilation: eligible skill invoked & succeeded >= 2 times on the same
           (place, event_kind) -> compile `{"skill": s}` under `awake_own` before `paced_own`."""
        from harness_agent.tree.tree_git import SEED_NODE_NAMES

        mode = self.life.learning.mode()
        if mode in ("frozen", "off"):
            return {"frozen": True, "compiled": [], "rejected": []}
        self._drop_internal_mutes()
        traces = self.trace.read()
        if not traces:
            return {"compiled": [], "rejected": []}

        # Group non-addressed autonomous wake traces by (place, event_kind)
        groups: dict[tuple[str | None, str], list[dict[str, Any]]] = {}
        for row in traces:
            ev_kind = str(row.get("event_kind") or "").strip()
            if not ev_kind or row.get("addressed"):
                continue
            groups.setdefault((row.get("place"), ev_kind), []).append(row)

        existing_whens = [
            n.get("when")
            for n in self.life.tree.data.get("nodes", ())
            if n.get("invariant") == "soft" and n.get("name") not in SEED_NODE_NAMES
        ]
        skills_by_name = {
            r["name"]: r
            for r in self.life.learning.skills()
            if is_executable_skill_row(r)
        }
        compiled: list[str] = []
        rejected: list[dict[str, Any]] = []
        before_target = "paced_own" if self.life.tree.node("paced_own") is not None else None

        def _editable_anchor_for_rows(group_rows: list[dict[str, Any]]) -> str | None:
            """Resolve a consistent editable specific soft leaf from persisted tick-time
            `matched_path` (or `trigger_node`) so distilled rules refine in-place along the
            recorded ancestor chain; falls back to None for catch-all/protected anchors."""
            counts: dict[str, int] = {}
            for r in group_rows:
                mpath = r.get("matched_path")
                if isinstance(mpath, list) and mpath:
                    leaf = str(mpath[-1] or "").strip()
                else:
                    leaf = str(r.get("trigger_node") or "").strip()
                if leaf:
                    counts[leaf] = counts.get(leaf, 0) + 1
            if not counts:
                return None
            top_leaf, top_cnt = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
            if top_cnt * 2 < len(group_rows):
                return None
            anchor_node = self.life.tree.node(top_leaf)
            if not isinstance(anchor_node, dict):
                return None
            if (
                anchor_node.get("kind") == "leaf"
                and anchor_node.get("invariant") == "soft"
                and (anchor_node.get("origin") or {}).get("by") != "owner"
                and not is_fallback_leaf(anchor_node)
            ):
                return top_leaf
            return None

        for (place_id, ev_kind), rows in sorted(groups.items(), key=lambda kv: (str(kv[0][0] or ""), kv[0][1])):
            if self._internal(ev_kind, rows):
                continue
            when: dict[str, Any] = {"event": ev_kind}
            if place_id:
                when["place"] = place_id
            if when in existing_whens:
                continue
            row_anchor = _editable_anchor_for_rows(rows)
            place_kwargs: dict[str, Any] = (
                {"anchor_leaf": row_anchor}
                if row_anchor
                else {"parent": "awake_own", "before": before_target}
            )

            # Pattern 1: Repeated silence -> 0-LLM nothing filter. Only for the world: an own thread of
            # thought, a due intention or a calendar entry that ended quietly is no noise to mute, and
            # never auto-mute an event stream that contains any owner-authored room/channel trace.
            if len(rows) >= SILENT_MIN_MATCHES and not self._internal(ev_kind, rows):
                silent = sum(1 for r in rows if r.get("decision") == "silent_done")
                negatives = sum(1 for r in rows if r.get("feedback") == "negative")
                if negatives == 0 and silent / len(rows) >= SILENT_MIN_RATE:
                    base_name = _slug(f"mute_{place_id or 'world'}_{ev_kind}")
                    name = base_name
                    has_owner_trace = any(
                        is_owner_row(r)
                        and str(r.get("event_kind") or "").strip() == ev_kind
                        and (not place_id or r.get("place") == place_id)
                        for r in traces
                    )
                    if has_owner_trace:
                        rejected.append({
                            "name": name,
                            "reason": "cannot auto-mute event stream with owner-authored traces",
                        })
                    elif self.life.tree.node(name) is not None:
                        continue
                    elif hasattr(self.life.tree, "was_explicitly_removed") and self.life.tree.was_explicitly_removed(name):
                        rejected.append({
                            "name": name,
                            "reason": "node was previously removed by agent (tombstone)",
                        })
                    else:
                        res = self.admit_candidate(
                            name=name,
                            when=when,
                            do={"nothing": True},
                            **place_kwargs,
                            about=f"compiled silence filter for {ev_kind}" + (f" in {place_id}" if place_id else ""),
                            require_matches=SILENT_MIN_MATCHES,
                        )
                        if res["ok"]:
                            compiled.append(name)
                            existing_whens.append(when)
                        else:
                            rejected.append({"name": name, "reason": res["reason"]})
                        continue

            def _dominant_fallback_anchor(group_rows: list[dict[str, Any]]) -> str | None:
                counts: dict[str, int] = {}
                for r in group_rows:
                    mpath = r.get("matched_path")
                    if isinstance(mpath, list) and mpath:
                        leaf = str(mpath[-1] or "").strip()
                    else:
                        leaf = str(r.get("trigger_node") or "").strip()
                    if leaf:
                        counts[leaf] = counts.get(leaf, 0) + 1
                if counts:
                    top_leaf, top_cnt = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
                    if top_cnt * 2 >= len(group_rows):
                        anode = self.life.tree.node(top_leaf)
                        if isinstance(anode, dict) and is_fallback_leaf(anode):
                            return top_leaf
                if self.life.tree.node("unhandled_world") is not None:
                    return "unhandled_world"
                return None

            # Pattern 2: Repeated eligible skill execution -> 0-LLM skill reflex
            # For skills declaring a CDL `check`, ONLY `check_status == "achieved"` counts toward
            # distillation thresholds (bare `done`/`none`, `unachieved`, `pending`, `check_disputed`
            # never qualify). Skills without `check` stay 100% backward-compatible.
            skill_counts: dict[str, int] = {}
            for r in rows:
                if r.get("feedback") == "negative":
                    continue
                cstatus = str(r.get("check_status") or "none").strip().lower()
                for sname in r.get("skills_used") or ():
                    srow_chk = skills_by_name.get(sname)
                    if srow_chk is None:
                        continue
                    if srow_chk.get("check"):
                        if cstatus != "achieved":
                            continue
                    elif cstatus in ("unachieved", "pending"):
                        continue
                    skill_counts[sname] = skill_counts.get(sname, 0) + 1
            for sname, count in sorted(skill_counts.items(), key=lambda kv: -kv[1]):
                if count < SKILL_MIN_MATCHES:
                    continue
                srow = skills_by_name[sname]
                ev_level = srow.get("evidence", "proposed")
                if EVIDENCE_RANK.get(ev_level, 0) < EVIDENCE_RANK["own_test"]:
                    continue
                name = _slug(f"auto_{sname}_{place_id or 'world'}")
                if self.life.tree.node(name) is not None:
                    continue
                if hasattr(self.life.tree, "was_explicitly_removed") and self.life.tree.was_explicitly_removed(name):
                    rejected.append({
                        "name": name,
                        "reason": "node was previously removed by agent (tombstone)",
                    })
                    continue
                skill_place_kwargs = dict(place_kwargs)
                if not row_anchor and srow.get("achieves") and hasattr(self.life.tree, "find_same_achieves_leaf"):
                    same_goal_sib = self.life.tree.find_same_achieves_leaf(
                        srow.get("achieves"),
                        skills=skills_by_name,
                        params=srow.get("params") if isinstance(srow.get("params"), dict) else None,
                        authority="own",
                    )
                    if same_goal_sib is not None:
                        fb_anchor = _dominant_fallback_anchor(rows)
                        if fb_anchor:
                            skill_place_kwargs = {"anchor_leaf": fb_anchor}
                res = self.admit_candidate(
                    name=name,
                    when=when,
                    do={"skill": sname},
                    **skill_place_kwargs,
                    about=f"compiled skill reflex {sname} for {ev_kind}" + (f" in {place_id}" if place_id else ""),
                    require_matches=SKILL_MIN_MATCHES,
                )
                if res["ok"]:
                    compiled.append(name)
                    existing_whens.append(when)
                    break
                rejected.append({"name": name, "reason": res["reason"]})

        return {"compiled": compiled, "rejected": rejected}
