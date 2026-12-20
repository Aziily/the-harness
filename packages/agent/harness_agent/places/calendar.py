"""An identity's calendar: an ordinary calendar, mainly for seeing when it did what.

Two kinds of entries, shown together on a week:

    planned   what the owner or it put on it (calendar.json): goals, tasks, reminders, what
              it arranged for itself; `at` (and `until`), `repeat` "daily" or "weekly" or
              none, `by` owner or agent. An entry can be changed (update: its title, times,
              kind) and removed; a removed one is kept for a while and can be put back.
              An entry put at a time that has passed already (added there, or moved there)
              never came due: it is on the calendar as missed (`missed`), and nothing is
              woken for it; of a repeating one, the times before it was put there are missed
              and the next one comes due as usual. When one comes due, the model is woken for it (the
              owner's on the reserve); one missed while the computer was off is taken up once
              after startup, for its latest time only.
    done      what happened (calendar-log.jsonl, one line each): every turn of a chat (who
              started it: the owner, the tree, or it on its own; what came of it: the last
              outcome; whether the safety layer refused something), each reaction of the tree,
              and when it was asleep.

When the owner changes or removes something it put there, it is remembered as a private
memory that shapes later decisions; so is "don't do this kind of thing" (said in a chat).
The first thing in the morning (after MORNING o'clock, once a day) is a summary of the
stretch: what it did, what it learned, what it spent and what waits for approval, recorded in
the main conversation and in DREAMS.md, the summary written for people to read."""
import json
import threading
import time
import uuid
from datetime import datetime, timedelta

from harness.sdk import Problem, atomic_write
from harness_agent.places.chats import MAIN
from harness_agent.memory.state import read, save

KINDS = ("goal", "task", "reminder", "plan")
_REPEAT_SECONDS = {"daily": 86400, "weekly": 7 * 86400}
# A repeat keeps its local wall-clock time: it steps in calendar days, not elapsed seconds,
# so a daily 09:00 stays at 09:00 across a daylight-saving change.
_REPEAT_DAYS = {"daily": 1, "weekly": 7}
REPEATS = (None, *_REPEAT_SECONDS)
MORNING = 6
# How many removed entries are kept to be put back.
REMOVED_KEPT = 50


def _time(value, now=None) -> float:
    """Seconds from a number, an ISO time, or HH:MM (today, or tomorrow when it has passed)."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        return value.timestamp()
    text = str(value).strip()
    if len(text) <= 5 and ":" in text:
        hour, minute = map(int, text.split(":"))
        now = now or time.time()
        moment = datetime.fromtimestamp(now).replace(hour=hour, minute=minute, second=0, microsecond=0)
        # Tomorrow is the next local date at that time, which is not always 24 hours later.
        return moment.timestamp() if moment.timestamp() > now else (moment + timedelta(days=1)).timestamp()
    return datetime.fromisoformat(text).timestamp()


def iso(seconds) -> str:
    return datetime.fromtimestamp(seconds).isoformat(timespec="minutes")


def _nth_occurrence(row, k):
    """Start of the k-th occurrence (0 is the first): the first's local date and time moved by
    whole days. A local time that does not exist that day (skipped by a daylight-saving change)
    lands just after the gap; one that exists twice is the first of the two."""
    if k == 0:
        return row["at"]   # exactly as given: adding days would drop which of two 01:30s it was
    days = _REPEAT_DAYS[row["repeat"]]
    return (datetime.fromtimestamp(row["at"]) + timedelta(days=days * k)).timestamp()


def _occurrences(row, low, high):
    """(k, start) of each occurrence of a repeating entry starting in [low, high)."""
    step = _REPEAT_SECONDS[row["repeat"]]
    # One step of slack: a local day is 23 to 25 hours, so the estimate can be off by one.
    k = max(0, int((low - row["at"]) // step) - 1)
    found = []
    while True:
        at = _nth_occurrence(row, k)
        if at >= high:
            return found
        if at >= low:
            found.append((k, at))
        k += 1


def _occurrence_at(row, when):
    """Scheduled start of the latest occurrence at a time, or the first if still upcoming."""
    step = _REPEAT_SECONDS.get(row.get("repeat"))
    start = row["at"]
    if not step or when <= start:
        return start
    k = int((when - start) // step)
    while k > 0 and _nth_occurrence(row, k) > when:
        k -= 1
    while _nth_occurrence(row, k + 1) <= when:
        k += 1
    return _nth_occurrence(row, k)


def _handled_through(row):
    """Start of the latest occurrence that `done` (the time it was last taken up) covers.
    Newer files record it (`done_through`); in older ones `done` was measured against
    elapsed-second occurrences, so it is read that way: an occurrence the old scheduler ran
    an hour off its local time is not run again after an upgrade."""
    done = row.get("done")
    if done is None:
        return None
    if row.get("done_through") is not None:
        return row["done_through"]
    step = _REPEAT_SECONDS.get(row.get("repeat"))
    if not step:
        return _occurrence_at(row, done)
    if done < row["at"]:
        return done   # before its first time: no occurrence taken up yet
    return _nth_occurrence(row, int((done - row["at"]) // step))


def _mark_done(row, now):
    row["done"] = now
    row["done_through"] = _occurrence_at(row, now) if now >= row["at"] else now


def _legacy_at(row, k):
    """Where the k-th occurrence was before repeats kept local time: k whole steps of
    elapsed seconds. Results recorded then are keyed by it."""
    return row["at"] + k * _REPEAT_SECONDS[row["repeat"]]


def _canonical_at(row, at):
    """An occurrence start given the old way (elapsed seconds, e.g. by a due event from
    before an upgrade) as the start it has now; any other time unchanged."""
    step = _REPEAT_SECONDS.get(row.get("repeat"))
    if not step or at < row["at"] or _occurrence_at(row, at) == at:
        return at
    k, rest = divmod(at - row["at"], step)
    return _nth_occurrence(row, int(k)) if rest == 0 else at


def _result_of(row, results, at):
    """The recorded result of the occurrence starting at `at`, also when it was keyed the old way."""
    found = results.get(str(float(at)))
    if found is None and row.get("repeat") and at >= row["at"]:
        k = next((k for k, start in _occurrences(row, at, at + 1) if start == at), None)
        if k is not None:
            found = results.get(str(float(_legacy_at(row, k))))
    return found or {}


def _occurrence_results(row):
    """Old calendar files only have the last outcome and its completion time."""
    if "occurrence_results" in row:
        return row["occurrence_results"]
    timestamp = row.get("completed_at") or row.get("done")
    if timestamp is None or not row.get("outcome"):
        return {}
    key = str(float(_occurrence_at(row, timestamp)))
    return {key: {k: row[k] for k in ("outcome", "completed_at") if k in row}}


def _set_result(row, at, result):
    if row.get("repeat"):
        results = _occurrence_results(row)
        key = str(float(at))
        results[key] = result
        row["occurrence_results"] = results
        # A late write for an older occurrence must not replace the latest summary.
        result = results[max(results, key=float)]
    row.pop("outcome", None)
    row.pop("completed_at", None)
    row.update(result)


class Calendar:
    def __init__(self, life):
        self.life = life
        self.identity = life.identity
        self.path = self.identity.directory / "calendar.json"
        self.log_path = self.identity.directory / "calendar-log.jsonl"
        self.removed_path = self.identity.directory / "calendar-removed.json"
        self.entries = read(self.path, [])
        self._lock = threading.RLock()
        self.state = read(self.identity.directory / "calendar-state.json", {})
        if "morning" not in self.state:
            # The first summary is the next morning's.
            now = life.clock()
            self.state.update(morning=datetime.fromtimestamp(now).date().isoformat(), summarized=now)
            self._save_state()

    def _save(self) -> None:
        save(self.path, self.entries)

    def _save_state(self) -> None:
        save(self.identity.directory / "calendar-state.json", self.state)

    # Planned entries.

    def add(self, title, at, *, until=None, kind="task", repeat=None, by="owner", chat=None, place=None, note="") -> dict:
        if kind not in KINDS:
            raise ValueError(f"an entry's kind is one of {', '.join(KINDS)}")
        if repeat not in REPEATS:
            raise ValueError("repeat is daily, weekly or nothing")
        if not str(title or "").strip():
            raise ValueError("an entry needs a title")
        now = self.life.clock()
        start = _time(at, now)
        end = None
        if until not in (None, ""):
            end = _time(until, start)
            if end <= start:
                raise ValueError("an entry ends after it starts")
        target_place = str(place or "").strip() or None
        row = {"id": "c" + uuid.uuid4().hex[:8], "title": str(title).strip()[:200], "at": start,
               "until": end, "kind": kind, "repeat": repeat, "by": by,
               "chat": chat or MAIN, **({"place": target_place} if target_place else {}),
               "note": str(note or "")[:500], "created": now, "done": None}
        self._placed(row)
        with self._lock:
            self.entries.append(row)
            self._save()
        self.life.chats.record(chat or MAIN, "calendar", action="added", entry=row)
        return row

    def _placed(self, row) -> None:
        """An entry was put at its time (added, or moved there). A time that has passed
        already did not come due: it is marked missed, and nothing is woken for it. Of a
        repeating entry the times up to now are missed; its next one comes due as usual."""
        now = self.life.clock()
        row.pop("missed", None)
        if row["at"] <= now:
            row["missed"] = now
            _mark_done(row, now)   # due() takes it for handled up to now

    def update(self, entry, *, by="owner", due_at=None, **changes) -> dict:
        """Change a planned entry: any of title, at, until (None: no end), kind, repeat, note,
        outcome. A new time makes it due again. When the owner moves something it planned itself,
        it remembers that."""
        unknown = set(changes) - {"title", "at", "until", "kind", "repeat", "note", "outcome", "place"}
        if unknown:
            raise Problem(f"an entry has no {sorted(unknown)[0]}", "what can change is title, at, until, kind, repeat, "
                          "note, outcome and place", code="calendar_field")
        with self._lock:
            kept = self._find(entry)
            before = kept["at"]
            row = dict(kept)   # nothing changes unless all of it checks
            if "title" in changes:
                if not str(changes["title"] or "").strip():
                    raise Problem("an entry needs a title", "give the new title", code="calendar_title")
                row["title"] = str(changes["title"]).strip()[:200]
            if "kind" in changes:
                if changes["kind"] not in KINDS:
                    raise Problem(f"an entry's kind is one of {', '.join(KINDS)}", f"not {changes['kind']!r}",
                                  code="calendar_kind")
                row["kind"] = changes["kind"]
            if "repeat" in changes:
                if changes["repeat"] not in REPEATS:
                    raise Problem("repeat is daily, weekly or nothing", f"not {changes['repeat']!r}", code="calendar_repeat")
                changed = changes["repeat"] != row.get("repeat")
                if changed:
                    row.pop("occurrence_results", None)
                row["repeat"] = changes["repeat"]
                if changed and row.get("done") is not None:
                    _mark_done(row, row["done"])   # taken up to that time, under the new repeat
            try:
                now = self.life.clock()
                if changes.get("at") not in (None, ""):
                    row["at"], row["done"] = _time(changes["at"], now), None
                    row.pop("done_through", None)
                    row.pop("completed_at", None)
                    row.pop("outcome", None)
                    row.pop("occurrence_results", None)
                    self._placed(row)
                if "until" in changes:
                    row["until"] = _time(changes["until"], row["at"]) if changes["until"] not in (None, "") else None
            except (ValueError, TypeError):
                raise Problem("a time is an ISO time (2026-11-26T15:00), HH:MM, or seconds",
                              f"not {changes.get('at') or changes.get('until')!r}", code="calendar_time") from None
            if row.get("until") is not None and row["until"] <= row["at"]:
                raise Problem("an entry ends after it starts", "give an end later than its start, or none",
                              code="calendar_time")
            if "note" in changes:
                row["note"] = str(changes["note"] or "")[:500]
            if "place" in changes:
                p_val = str(changes["place"] or "").strip() or None
                if p_val:
                    row["place"] = p_val
                else:
                    row.pop("place", None)
            if "outcome" in changes:
                out_text = str(changes["outcome"] or "").strip()[:500]
                result = {"outcome": out_text} if out_text else {}
                if out_text and out_text.lower() != "in_progress":
                    result["completed_at"] = now
                at = _occurrence_at(row, now) if due_at is None or "at" in changes else _canonical_at(row, due_at)
                if _occurrence_at(row, at) != at:
                    raise ValueError("the calendar occurrence was rescheduled")
                _set_result(row, at, result)
            kept.clear()
            kept.update(row)
            row = kept
            self._save()
        if by == "owner" and row["by"] == "agent" and row["at"] != before:
            self._remember(f"calendar: {row['title']}", f"My owner moved \"{row['title']}\", which I had planned for "
                           f"{iso(before)}, to {iso(row['at'])}. Plan such things for times like that.")
        self.life.chats.record(row.get("chat") or MAIN, "calendar", action="changed", entry=row)
        return row

    def record_outcome(self, entry_id: str, outcome: str, *, completed_at: float | None = None,
                       note: str | None = None, due_at: float | None = None) -> dict | None:
        """Record execution outcome and completion timestamp on a planned calendar block
        without overwriting a richer outcome already written by the agent during the turn."""
        out_text = str(outcome or "").strip()[:500]
        if not out_text:
            return None
        ts = self.life.clock() if completed_at is None else float(completed_at)
        with self._lock:
            row = next((r for r in self.entries if r["id"] == entry_id), None)
            if row is None:
                return None
            # Pending events from older versions only have the dispatch watermark.
            if due_at is not None:
                at = _canonical_at(row, due_at)
            else:
                at = _handled_through(row) if row.get("done") else _occurrence_at(row, ts)
            if _occurrence_at(row, at) != at:  # The entry was rescheduled during the turn.
                return None
            existing = _result_of(row, _occurrence_results(row), at) if row.get("repeat") else row
            if existing.get("completed_at") is not None:
                return dict(row)
            _set_result(row, at, {"outcome": out_text, "completed_at": ts})
            if note is not None and not (row.get("note") or "").strip():
                row["note"] = str(note).strip()[:500]
            self._save()
            if hasattr(self.life, "_mark_active"):
                self.life._mark_active(ts)
            return dict(row)

    def slot_snapshot(self, now: float | None = None) -> dict:
        """Pure objective calendar occupancy snapshot at `now` for Blackboard & context:
        - `calendar_active_block`: True if a non-missed, non-completed planned block covers `now`.
        - `upcoming_blocks_today`: count of non-missed planned blocks starting later today.
        - `free_slot_minutes`: minutes from `now` until next block (or end of today); 0 while active.
        """
        t = self.life.clock() if now is None else float(now)
        midnight = datetime.fromtimestamp(t).replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = (midnight + timedelta(days=1)).timestamp()
        window_start = midnight.timestamp() - 86400.0
        window_end = day_end + 86400.0
        active_block = None
        upcoming_today = 0
        next_block = None
        with self._lock:
            entries = [dict(r) for r in self.entries]
        for row in entries:
            step = _REPEAT_SECONDS.get(row.get("repeat"))
            has_end = bool(row.get("until") and row["until"] > row["at"])
            lasts = (row["until"] - row["at"]) if has_end else 0.0
            times = [row["at"]]
            if step:
                times = [at for _k, at in _occurrences(row, window_start - lasts, window_end)]
            results = _occurrence_results(row) if step else {}
            completed_at = row.get("completed_at")
            missed_at = row.get("missed")
            for at in times:
                end = at + lasts
                if (end <= t if has_end else at <= t) or at >= window_end:
                    continue
                if missed_at and at <= missed_at:
                    continue
                if step:
                    completed_at = _result_of(row, results, at).get("completed_at")
                if completed_at is not None and at <= float(completed_at) <= t:
                    continue
                occ = {
                    "id": row["id"],
                    "title": row["title"],
                    "start": at,
                    "end": end,
                    "has_end": has_end,
                    "kind": row["kind"],
                    "by": row["by"],
                    "note": row.get("note") or "",
                }
                if has_end and at <= t < end:
                    if active_block is None or at < active_block["start"]:
                        active_block = occ
                elif at > t:
                    if at < day_end:
                        upcoming_today += 1
                    if next_block is None or at < next_block["start"]:
                        next_block = occ
        if active_block is not None:
            free_minutes = 0
        elif next_block is not None and next_block["start"] < day_end:
            free_minutes = max(0, int((next_block["start"] - t) // 60))
        else:
            free_minutes = max(1, int((day_end - t) // 60)) if day_end > t else 0
        return {
            "active_block": active_block,
            "calendar_active_block": active_block is not None,
            "upcoming_blocks_today": upcoming_today,
            "next_block": next_block,
            "free_slot_minutes": free_minutes,
        }

    def move(self, entry, at, *, until=None, by="owner") -> dict:
        return self.update(entry, by=by, at=at, **({"until": until} if until else {}))

    def remove(self, entry, *, by="owner") -> dict:
        """Take a planned entry off the calendar. It can be put back (restore)."""
        with self._lock:
            row = self._find(entry)
            self.entries.remove(row)
            self._save()
            removed = [*read(self.removed_path, []), {**row, "removed": self.life.clock(), "removed_by": by}]
            save(self.removed_path, removed[-REMOVED_KEPT:])
        if by == "owner" and row["by"] == "agent":
            self._remember(f"calendar: {row['title']}", f"My owner removed \"{row['title']}\", which I had put on my "
                           f"calendar for {iso(row['at'])}. Do not plan this kind of thing on my own again unless asked.")
        self.life.chats.record(row.get("chat") or MAIN, "calendar", action="removed", entry=row)
        return row

    def restore(self, entry=None) -> dict:
        """Put back an entry that was removed (`entry`: its id; None: the one removed last),
        as it was; what was remembered of its removal is forgotten."""
        with self._lock:
            removed = read(self.removed_path, [])
            row = next((r for r in reversed(removed) if entry in (None, r["id"])), None)
            if row is None:
                raise Problem("nothing was removed that can be put back" if entry is None else
                              f"no removed entry {entry!r}", "only the entries removed lately are kept", code="calendar_gone")
            save(self.removed_path, [r for r in removed if r is not row])
            by = row.pop("removed_by", None)
            row.pop("removed", None)
            self.entries.append(row)
            self._save()
        if by == "owner" and row["by"] == "agent":
            self._forget(f"calendar: {row['title']}")
        self.life.chats.record(row.get("chat") or MAIN, "calendar", action="restored", entry=row)
        return row

    def _find(self, entry) -> dict:
        row = next((r for r in self.entries if r["id"] == entry), None)
        if row is None:
            raise ValueError(f"no calendar entry {entry!r}")
        return row

    def _remember(self, key, text) -> None:
        identity = self.identity
        for _ in range(3):
            try:
                identity.remember(key[:160], text[:1200], source="calendar", expected=identity.memory()["revision"])
                return
            except ValueError:
                continue

    def _forget(self, key) -> None:
        identity = self.identity
        for _ in range(3):
            try:
                if key[:160] in identity.memory()["entries"]:
                    identity.remember(key[:160], None, source="calendar", expected=identity.memory()["revision"])
                return
            except ValueError:
                continue

    def peek_due(self, now) -> list:
        """The planned entries due now without marking them done yet (marked via mark_due once
        the behaviour tree actually selects them, so entries blocked by sleep/pace are never lost)."""
        found = []
        with self._lock:
            for row in self.entries:
                if row["at"] > now or (row.get("done") and not row.get("repeat")):
                    continue
                latest = _occurrence_at(row, now)
                if row.get("done") and _handled_through(row) >= latest:
                    continue
                found.append({**row, "due_at": latest})
        return found

    def mark_due(self, entry_id, now) -> None:
        """Mark planned entry `entry_id` as handled at `now`."""
        with self._lock:
            row = next((r for r in self.entries if r["id"] == entry_id), None)
            if row is not None:
                _mark_done(row, now)
                self._save()

    def due(self, now) -> list:
        """The planned entries due now: each once; a repeating one at its latest time."""
        found = self.peek_due(now)
        if found:
            with self._lock:
                for item in found:
                    row = next((r for r in self.entries if r["id"] == item["id"]), None)
                    if row is not None:
                        _mark_done(row, now)
                self._save()
        return found

    # What happened.

    def log(self, **row) -> None:
        row = {"time": self.life.clock(), **row}
        with self._lock:
            with self.log_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    def happened(self, start, end) -> list:
        rows = []
        if self.log_path.exists():
            for line in self.log_path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if start <= row.get("end", row["time"]) and row.get("start", row["time"]) <= end:
                    rows.append(row)
        return rows

    def _running(self, start, end, now, holds, done) -> list:
        """Turns currently running on the life, projected onto the calendar until they finish."""
        current = getattr(self.life, "current", None)
        if not current:
            return []
        ready = getattr(self.life, "_ready", None)
        if ready is not None:
            with ready:
                active = list(current.items())
                raw_busy = getattr(self.life, "busy", None)
                busy = set(raw_busy) if raw_busy is not None else None
        else:
            active = list(current.items())
            raw_busy = getattr(self.life, "busy", None)
            busy = set(raw_busy) if raw_busy is not None else None
        chats = getattr(self.life, "chats", None)
        rows = []
        for chat, job in active:
            if job is None or (busy is not None and chat not in busy):
                continue
            if getattr(job, "kind", None) == "compact":
                continue
            data = getattr(job, "data", None) or {}
            if data.get("review_only"):
                continue
            done_event = getattr(job, "done", None)
            if done_event is not None and done_event.is_set():
                continue
            job_start = float(getattr(job, "started", None) or now)
            job_end = max(now, job_start)
            if job_start > end or job_end < start:
                continue
            if any(
                row.get("chat") == chat and row.get("kind") == "turn" and abs(row["start"] - job_start) < 1.0
                for row in done
            ):
                continue
            who = "owner" if job.kind == "owner" else "own"
            meta = chats.meta(chat) if chats is not None else {}
            place = meta.get("place")
            raw_title = data.get("text") if job.kind == "owner" else "; ".join(data.get("why") or [])
            title = " ".join(str(raw_title or "").split())[:160] or str(place or meta.get("title") or chat or "turn")
            if not holds(title, place):
                continue
            rows.append({
                "id": f"live-{job.id}",
                "title": title,
                "start": job_start,
                "end": job_end,
                "has_end": True,
                "kind": "turn",
                "by": "owner" if who == "owner" else "agent",
                "who": who,
                "outcome": "pending",
                "live": True,
                "chat": chat,
                "place": place,
                "refused": False,
                "note": None,
            })
        return rows

    def week(self, start=None, end=None, q=None) -> dict:
        """Planned, done, and currently running entries between start and end (default: this week, Monday first).
        `q`: only those whose title or note holds that text (then the default stretch is a
        year back to a year ahead, and a repeating entry is one row: its next time, or its
        last in the stretch)."""
        now = self.life.clock()
        wanted = str(q or "").strip().casefold()
        if start is None and wanted:
            start, end = now - 366 * 86400, (end if end is not None else now + 366 * 86400)
        if start is None:
            day = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
            monday = day - timedelta(days=day.weekday())
            start = monday.timestamp()
            if end is None:
                # A local week can be shorter or longer than 168 hours.
                end = (monday + timedelta(days=7)).timestamp()
        start = _time(start)
        end = _time(end) if end is not None else start + 7 * 86400

        def holds(*texts):
            return not wanted or any(wanted in str(text or "").casefold() for text in texts)

        planned = []
        for row in self.entries:
            if not holds(row["title"], row.get("note")):
                continue
            step = _REPEAT_SECONDS.get(row.get("repeat"))
            # How long it lasts: to its end when it has one, else shown as half an hour.
            lasts = row["until"] - row["at"] if row.get("until") and row["until"] > row["at"] else 1800
            times = [row["at"]]
            if step:
                times = [at for _k, at in _occurrences(row, start - lasts, end)]
            times = [at for at in times if at < end and at + lasts > start]   # any part of it is in the stretch
            if wanted and step and times:
                times = [next((at for at in times if at >= now), times[-1])]
            results = _occurrence_results(row) if step else {}
            last_due = _handled_through(row)
            for at in times:
                result = _result_of(row, results, at) if step else row
                handled = last_due == at
                outcome = result.get("outcome") if result.get("completed_at") is not None or handled else None
                missed = bool(row.get("missed")) and at <= row["missed"]
                planned.append({"id": row["id"], "title": row["title"], "start": at, "end": at + lasts,
                                "has_end": bool(row.get("until")), "repeat": row.get("repeat"),
                                "note": row.get("note") or "",
                                "kind": row["kind"], "by": row["by"], "who": row["by"], "chat": row["chat"],
                                **({"place": row["place"]} if row.get("place") else {}),
                                "planned": True, "missed": missed,
                                **({"completed_at": result["completed_at"]} if "completed_at" in result else {}),
                                "outcome": "missed" if missed else (outcome or ("done" if handled else None))})
        done = [{"id": f"log-{i}", "title": row.get("title") or row.get("what") or row.get("kind"),
                 "start": row.get("start", row["time"]), "end": row.get("end", row["time"] + 300),
                 "kind": row.get("kind", "record"), "by": "owner" if row.get("who") == "owner" else "agent",
                 "who": row.get("who"), "outcome": row.get("outcome"), "chat": row.get("chat"),
                 "place": row.get("place"), "refused": bool(row.get("refused")), "note": row.get("note"),
                 **({"learning": True} if row.get("learning") else {})}
                for i, row in enumerate(self.happened(start, end))
                if row.get("kind") != "reaction"
                and not (row.get("who") == "tree" and row.get("kind") not in ("asleep", "paused"))
                and holds(row.get("title") or row.get("what"), row.get("note"))]
        live = []
        live_specs = []
        if getattr(self.life, "asleep_since", None) is not None:
            live_specs.append(("live-asleep", "asleep", "asleep", "agent", float(self.life.asleep_since)))
        if getattr(self.life, "paused", False) and getattr(self.life, "paused_since", None) is not None:
            live_specs.append(("live-paused", "paused", "paused", "owner", float(self.life.paused_since)))
        elif getattr(self.life, "paused_own", False) and getattr(self.life, "paused_own_since", None) is not None:
            live_specs.append(("live-paused-own", "paused", "autonomous paused", "owner", float(self.life.paused_own_since)))
        for lid, lkind, ltitle, lwho, lsince in live_specs:
            lend = max(lsince + 60.0, now)
            if start <= lend and lsince <= end and holds(ltitle):
                live.append({"id": lid, "title": ltitle, "start": lsince, "end": lend,
                             "kind": lkind, "by": "owner" if lwho == "owner" else "agent",
                             "who": lwho, "outcome": None, "chat": None, "place": None,
                             "refused": False, "note": None, "live": True})
        live.extend(self._running(start, end, now, holds, done))
        return {"start": start, "end": end, "entries": sorted(planned + done + live, key=lambda r: r["start"]),
                "paused_own": self.life.paused_own, "paused": bool(getattr(self.life, "paused", False)),
                "asleep": bool(getattr(self.life, "asleep_since", None))}

    # The morning summary.

    def summary(self, since=None) -> dict:
        now = self.life.clock()
        since = since or self.state.get("summarized") or now - 86400
        rows = self.happened(since, now)
        did = [r for r in rows if r.get("kind") == "turn" and r.get("who") in ("own", "tree")]
        asked = [r for r in rows if r.get("kind") == "turn" and r.get("who") == "owner"]
        tree = [r for r in rows if r.get("kind") == "reaction"]
        refused = [r for r in rows if r.get("refused")]
        asleep = [r for r in rows if r.get("kind") == "asleep"]
        learned = []
        for chat in self.life.chats.ids():
            learned += [r for r in self.life.chats.read(chat) if r["event"] == "learned" and r["time"] >= since]
        spent = self.identity.account()
        first_day = datetime.fromtimestamp(min(since, now)).date()
        last_day = datetime.fromtimestamp(max(since, now)).date()
        days = [(first_day + timedelta(days=i)).isoformat() for i in range((last_day - first_day).days + 1)]
        cost = sum(spent.day(day)["cost_usd"] for day in days)
        waiting = self.life.approvals.pending()
        lines = [f"Since {iso(since)}:"]
        lines.append(f"- On its own: {len(did)} " + ("thing" if len(did) == 1 else "things")
                     + (": " + "; ".join(f"{r.get('title')} ({r.get('outcome') or 'no outcome'})" for r in did[:8])
                        if did else ""))
        if asked:
            lines.append(f"- For you: {len(asked)} " + ("turn" if len(asked) == 1 else "turns"))
        if tree:
            lines.append(f"- The tree answered {len(tree)} " + ("time" if len(tree) == 1 else "times") + " without the model")
        if refused:
            lines.append(f"- Refused by the safety layer: {len(refused)}")
        if asleep:
            lines.append(f"- Asleep: " + ", ".join(f"{iso(r['start'])}–{iso(r['end'])}" for r in asleep))
        lines.append(f"- Learned: " + (", ".join(str(r.get("name")) for r in learned) if learned else "nothing new"))
        lines.append(f"- Spent: ${cost:.2f}")
        lines.append(
            "- Waiting for your approval: "
            + (
                ", ".join(
                    f"{r.get('channel_code') or r.get('code') or r.get('id', '?')} {r.get('what', '')}".strip()
                    for r in waiting
                )
                if waiting
                else "nothing"
            )
        )
        unfinished = [r for r in did if r.get("outcome") in ("failed", "unknown", "cancelled", None)]
        if unfinished:
            lines.append("- Left unfinished: " + "; ".join(str(r.get("title")) for r in unfinished[:5]))
        return {"since": since, "text": "\n".join(lines), "did": did, "learned": [r.get("name") for r in learned],
                "spent": round(cost, 4), "waiting_approval": waiting}

    def morning_due(self, now) -> bool:
        """Whether today's morning summary (after MORNING o'clock) has not been written yet."""
        today = datetime.fromtimestamp(now).date().isoformat()
        return datetime.fromtimestamp(now).hour >= MORNING and self.state.get("morning") != today

    def record_summary(self, now=None) -> dict:
        """Write an on-demand or calendar-scheduled digest into the main conversation and
        DREAMS.md at zero LLM cost."""
        now = self.life.clock() if now is None else now
        today = datetime.fromtimestamp(now).date().isoformat()
        summary = self.summary()
        self.state.update(morning=today, summarized=now)
        self._save_state()
        self.life.chats.record(MAIN, "summary", text=summary["text"], since=summary["since"])
        dreams = self.identity.directory / "DREAMS.md"
        old = dreams.read_text(encoding="utf-8") if dreams.exists() else "# Dreams\n\n<!-- What it did and learned, " \
            "day by day, written for people to read. -->\n"
        atomic_write(dreams, old.rstrip("\n") + f"\n\n## {today}\n\n{summary['text']}\n")
        return summary

    def run_morning_brief(self, now=None) -> dict:
        """Backward-compatible alias for record_summary."""
        return self.record_summary(now)

    def morning(self, now) -> None:
        """Deprecated helper retained for direct callers; no longer auto-run on a hardcoded 06:00 cron."""
        if not self.morning_due(now):
            return
        self.record_summary(now)
