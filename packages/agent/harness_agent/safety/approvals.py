"""Approval requests must reach the owner, and only the owner answers them.

Each request carries an opaque machine ID (`apr_<hex>`) shared across the host, desktop
app, and TUI. A human-typable short code (e.g. `A7`) is allocated ONLY on demand by the
external plain-text channel adapter (`_to_channel`) when notifying a bound text-only chat
channel (where "A7 approve" / "A7 reject" is parsed directly by `parse()`, never by the
model). The first answer wins; later ones see "handled elsewhere". A request left
unanswered for approvals.timeout_minutes (30) ends as cancelled, never as done.

System notifications are only for what the owner must decide or know: approval requests,
the spending limit reached, an action that failed or ended unknown, an expired channel
login. Everything else is only marked in the list; general.notifications switches them."""
import re
import secrets
import threading
import time

from harness_agent.places.chats import MAIN, outcome_fields
from harness_agent.memory.experience import scrub_secrets
from harness_agent.memory.state import read, save

NOTIFY = ("approval", "limit", "failed", "login")
KEEP = 200
CODE = re.compile(r"^\s*([A-Za-z]\d{1,3})\s+(approve|approved|yes|ok|reject|rejected|no|同意|批准|拒绝|不同意)\b",
                  re.I)
ACCEPT = ("approve", "approved", "yes", "ok", "同意", "批准")
_UNSAFE_BOARD_LABEL_RE = re.compile(r"[/\\=?@`'\"]|--|://|:\s*[A-Za-z]:")
_SAFE_VERB_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{0,47}$")
_GENERIC_BOARD_VERBS = frozenset({"", "other", "tool", "action", "task step", "acp tool", "mcp"})


def _sanitize_approval_board_label(structured_title, canonical_verb: str, eff: str, effect_label=None) -> str:
    """Return a strictly sanitized category/verb label for TaskBoard mirroring.

    L4 Hard Invariant: NEVER leak raw file paths, URLs, tokens, secrets, or command arguments
    into shared-visible `TaskBoard.last_progress`."""
    candidates: list[str] = []
    if isinstance(structured_title, dict):
        en = " ".join(str(structured_title.get("en") or "").split()).strip()
        if en:
            candidates.append(en)
    verb = " ".join(str(canonical_verb or "").split()).strip()
    if verb and verb.lower() not in _GENERIC_BOARD_VERBS and _SAFE_VERB_RE.fullmatch(verb):
        candidates.append(verb)
    if isinstance(effect_label, dict):
        eff_en = " ".join(str(effect_label.get("en") or "").split()).strip()
        if eff_en:
            candidates.append(eff_en)
    clean_eff = " ".join(str(eff or "").split()).strip()
    if clean_eff and _SAFE_VERB_RE.fullmatch(clean_eff):
        candidates.append(clean_eff)
    for cand in candidates:
        if len(cand) > 64:
            continue
        if _UNSAFE_BOARD_LABEL_RE.search(cand):
            continue
        if scrub_secrets(cand) != cand:
            continue
        return cand
    return "action"


def parse(text):
    """("A7", True | False) for "A7 approve" / "A7 reject" (and 同意 / 拒绝), else None."""
    found = CODE.match(str(text or ""))
    if not found:
        return None
    return found.group(1).upper(), found.group(2).lower() in ACCEPT


class Approvals:
    """One identity's approval requests and notifications (its life's)."""

    def __init__(self, life):
        self.life = life
        self.path = life.identity.directory / "approvals.json"
        saved = read(self.path, {})
        self.rows = saved.get("requests") or []
        self.notes = saved.get("notifications") or []
        self._waits = {}
        raw_session = saved.get("session_allowed") or []
        self._session_allowed = {
            (str(pair[0]), str(pair[1]))
            for pair in raw_session
            if isinstance(pair, (list, tuple))
            and len(pair) == 2
            and str(pair[1]).strip()
            and str(pair[1]).strip().lower() not in ("login", "credentials")
        }
        self._lock = threading.RLock()
        self._next = int(saved.get("next") or 1)
        # Requests still waiting from before a restart cannot be answered by the turn that
        # asked (it ended with the process): they end as cancelled.
        restart_reason = "the host restarted while it waited"
        for row in self.rows:
            if not row.get("id") and row.get("code"):
                row["id"] = str(row["code"])
            if row["state"] == "waiting":
                row.update(state="cancelled", reason=restart_reason, answered=self.life.clock())
            if (row["state"] == "cancelled" and row.get("reason") == restart_reason
                    and row.get("id") and not row.get("restart_card_synced")):
                for chat in dict.fromkeys((MAIN, row.get("chat") or MAIN)):
                    self.life.chats.cancel_waiting_approval(chat, row["id"], row.get("what") or "", restart_reason)
                row["restart_card_synced"] = True
        self._save()

    def _save(self) -> None:
        with self._lock:
            save(self.path, {
                "requests": self.rows[-KEEP:],
                "notifications": self.notes[-KEEP:],
                "next": self._next,
                "session_allowed": [[chat, key] for chat, key in sorted(self._session_allowed)],
            })

    def timeout(self) -> float:
        from harness.sdk import Settings, data

        try:
            minutes = float(Settings(data()).get().get("approvals", {}).get("timeout_minutes", 0))
            return max(0.0, minutes) * 60.0
        except Exception:
            return 0.0

    def pending(self) -> list:
        return [row for row in self.rows if row["state"] == "waiting"]

    def _new_id(self) -> str:
        used = {str(row.get("id") or "") for row in self.rows}
        while True:
            req_id = f"apr_{secrets.token_hex(6)}"
            if req_id not in used:
                return req_id

    def _channel_code(self) -> str:
        """Allocate a short human-typable code ONLY for plain-text external chat channels."""
        used = {str(row.get("channel_code") or row.get("code") or "") for row in self.pending()}
        while True:
            code = f"A{self._next % 100 or 1}"
            self._next += 1
            if code not in used:
                return code

    def _find_row(self, key: str) -> dict | None:
        raw = str(key or "").strip()
        if not raw:
            return None
        upper = raw.upper()
        for r in reversed(self.rows):
            if str(r.get("id") or "") == raw:
                return r
        for r in reversed(self.rows):
            if str(r.get("channel_code") or "").upper() == upper or str(r.get("code") or "").upper() == upper:
                return r
        return None

    def ask(self, chat, what, *, verb=None, place=None, effect=None, timeout=None, authority=None,
            title=None, target=None, effect_label=None, detail=None) -> tuple:
        """Put a structured human-readable request to the owner and wait:
        ("approved" | "rejected" | "cancelled", reason)."""
        from harness.sdk import approval as approval_ssot

        if authority is None:
            levels = getattr(self.life, "levels", None)
            if isinstance(levels, dict):
                authority = levels.get(chat)
        presented = approval_ssot.present({
            "what": what,
            **({"verb": verb} if verb else {}),
            **({"effect": effect} if effect else {}),
            **({"title": title} if title else {}),
            **({"target": target} if target else {}),
            **({"detail": detail} if detail else {}),
        })
        eff = str(effect or presented["effect"])
        canonical_verb = str(presented["verb"] if (not verb or str(verb).strip().lower() in ("other", "tool", "action", "task step")) else verb)
        structured_title = title if isinstance(title, dict) else presented["title"]
        structured_target = target if target is not None else presented["target"]
        structured_effect_label = effect_label if isinstance(effect_label, dict) else presented["effect_label"]
        structured_detail = detail if isinstance(detail, dict) and detail else presented.get("detail")
        clean_what = presented["what"] if (not what or approval_ssot.is_host_bridge_tool(str(what)) or "— {" in str(what)) else str(what)

        # Keep the requesting turn: the worker may already be on its successor by the next poll.
        job = getattr(self.life, "current", {}).get(chat)
        scope_key = (str(chat), str(canonical_verb or eff or ""))
        with self._lock:
            if job is not None and job.stopped:
                return "cancelled", job.stopped
            if scope_key[1] and eff not in ("login", "credentials") and scope_key in self._session_allowed:
                return "approved", "allowed for this session"
            req_id = self._new_id()
            now = self.life.clock()
            dur = float(timeout) if timeout is not None else self.timeout()
            expires = (now + dur) if dur > 0 else None
            row = {
                "id": req_id,
                "chat": chat,
                "what": clean_what,
                "title": structured_title,
                "target": structured_target,
                "verb": canonical_verb,
                "place": place,
                "effect": eff,
                "effect_label": structured_effect_label,
                **({"detail": structured_detail} if structured_detail else {}),
                **({"authority": authority} if authority else {}),
                "created": now,
                "expires": expires,
                "state": "waiting",
            }
            self.rows.append(row)
            # Kept here: an answer may come (and take it from _waits) before the card is out.
            waited = threading.Event()
            self._waits[req_id] = (waited, job)
            self._save()
        sync_cb = getattr(self.life, "_on_approval_board_sync", None)
        if callable(sync_cb):
            try:
                sanitized_label = _sanitize_approval_board_label(
                    structured_title,
                    canonical_verb,
                    eff,
                    structured_effect_label,
                )
                sync_cb(chat=chat, req_id=req_id, state="waiting", label=sanitized_label)
            except Exception:
                pass
        card = {
            "id": req_id,
            "what": clean_what,
            "title": structured_title,
            "target": structured_target,
            "verb": canonical_verb,
            "effect": eff,
            "effect_label": structured_effect_label,
            **({"place": place} if place else {}),
            **({"detail": structured_detail} if structured_detail else {}),
            **({"authority": authority} if authority else {}),
            "state": "waiting",
            "expires": row["expires"],
        }
        self.life.chats.record(MAIN, "approval", **card, **({"in_chat": chat} if chat != MAIN else {}))
        if chat != MAIN:
            self.life.chats.record(chat, "approval", **card)
        summary = f"{structured_title.get('en') or clean_what}" + (
            f": {structured_target}" if structured_target and structured_target.lower() != str(structured_title.get("en") or "").lower() else ""
        )
        self.notify("approval", f"{self.life.identity.name} needs approval", summary, chat=chat)
        self._to_channel(row, summary)
        # The tree hears it too: the built-in node reminds the owner (notified=True avoids duplicate notification).
        self.life.tell(None, {"type": "approval.waiting",
                              "data": {"id": req_id, "what": clean_what, "chat": chat, "notified": True},
                              "source": "agent"})
        while not waited.wait(1.0):
            stopped = job.stopped if job is not None else None
            if not stopped and (job is None or self.life.current.get(chat) is job):
                stopped = self.life.stopping(chat)
            expired = row["expires"] is not None and self.life.clock() >= row["expires"]
            if stopped or expired or self.life.closing.is_set():
                self._end(req_id, "cancelled", stopped or ("nobody answered in time" if not self.life.closing.is_set()
                                                            else "the host quit"))
                break
        with self._lock:
            return row["state"], row.get("reason") or ""

    def _grant_place_norm(self, place_id: str, eff: str, *, chat: str | None = None) -> dict | None:
        """Persist an owner-signed allow norm for `(place_id, eff)` through the canonical
        `Life.grant_owner_place_norm` helper (or fallback to `norms.json` on stub lifes)."""
        from harness.sdk import authority as safety

        clean_place = str(place_id or "").strip()
        clean_eff = str(eff or "").strip().lower()
        if not clean_place or clean_eff not in safety.APPROVE:
            return None
        helper = getattr(self.life, "grant_owner_place_norm", None)
        if callable(helper):
            return helper(clean_place, clean_eff, chat=chat)
        norms_path = self.life.identity.directory / "norms.json"
        norms = getattr(self.life, "norms", None)
        if not isinstance(norms, list):
            norms = read(norms_path, [])
            if not isinstance(norms, list):
                norms = []
        for existing in norms:
            if (
                isinstance(existing, dict)
                and existing.get("status", "active") == "active"
                and existing.get("place") == clean_place
                and str(existing.get("action") or "deny").lower() == "allow"
                and existing.get("by") == "owner"
                and clean_eff in {str(e).strip().lower() for e in (existing.get("effects") or []) if e}
            ):
                self.life.norms = norms
                return existing
        used_ids = {str(r.get("id") or "") for r in norms if isinstance(r, dict)}
        norm_id = f"n{time.time_ns() % 10**10}"
        while norm_id in used_ids:
            norm_id = f"n{(time.time_ns() + secrets.randbelow(10000) + 1) % 10**10}"
        row = {
            "id": norm_id,
            "place": clean_place,
            "rule": f"Allow {clean_eff} in {clean_place}"[:300],
            "mode": "custom",
            "action": "allow",
            "effects": [clean_eff],
            "by": "owner",
            "status": "active",
            "updated": self.life.clock(),
        }
        norms = [*norms, row][-50:]
        self.life.norms = norms
        save(norms_path, norms)
        return row

    def _request_stopped(self, req_id):
        _, job = self._waits.get(req_id, (None, None))
        return job.stopped if job is not None else None

    def answer(self, request_id, accept, reason="", by="app", scope="once") -> dict:
        """The owner's answer (accepting opaque `id`, external `channel_code`, or legacy `code`).
        The first one wins: {id, state, handled_elsewhere}.
        `scope`: "once" (default), "session" (auto-allow the same verb in this chat), or
        "place" (persist an owner-signed allow norm for (place, effect) across this place)."""
        from harness.sdk import authority as safety

        raw_scope = str(scope or "once").strip().lower()
        requested_scope = raw_scope if raw_scope in ("once", "session", "place") else "once"
        effective_scope = "once"
        sibling_ids: list[str] = []
        norm_id: str | None = None
        with self._lock:
            row = self._find_row(request_id)
            if row is None:
                raise ValueError(f"no approval request {request_id}")
            req_id = str(row.get("id") or row.get("code") or request_id)
            if row["state"] != "waiting":
                return {"id": req_id, "state": row["state"], "handled_elsewhere": True}
            eff = str(row.get("effect") or "").strip().lower()
            # A late answer can wake the waiter before its next stop poll.
            stopped = self._request_stopped(req_id)
            if not stopped and accept and requested_scope == "session":
                key = str(row.get("verb") or eff or "")
                chat_id = str(row.get("chat") or "")
                if key and eff not in ("login", "credentials"):
                    effective_scope = "session"
                    self._session_allowed.add((chat_id, key))
                    for other in self.rows:
                        other_id = str(other.get("id") or other.get("code") or "")
                        other_eff = str(other.get("effect") or "").strip().lower()
                        if (
                            other.get("state") == "waiting"
                            and other_id
                            and other_id != req_id
                            and str(other.get("chat") or "") == chat_id
                            and str(other.get("verb") or other_eff or "") == key
                            and other_eff not in ("login", "credentials")
                        ):
                            sibling_ids.append(other_id)
            elif not stopped and accept and requested_scope == "place":
                place_id = str(row.get("place") or "").strip()
                if place_id and eff in safety.APPROVE:
                    norm_row = self._grant_place_norm(place_id, eff, chat=row.get("chat"))
                    if norm_row is not None:
                        effective_scope = "place"
                        norm_id = str(norm_row.get("id") or "") or None
                        canon_place = str(norm_row.get("place") or place_id).strip()
                        for other in self.rows:
                            other_id = str(other.get("id") or other.get("code") or "")
                            other_eff = str(other.get("effect") or "").strip().lower()
                            other_place = str(other.get("place") or "").strip()
                            if (
                                other.get("state") == "waiting"
                                and other_id
                                and other_id != req_id
                                and other_eff == eff
                                and other_place in (place_id, canon_place)
                            ):
                                sibling_ids.append(other_id)
        if stopped:
            self._end(req_id, "cancelled", stopped)
            return {"id": req_id, "state": row["state"], "handled_elsewhere": True}
        if accept:
            if effective_scope == "place":
                default_reason = "allowed for this place"
            elif effective_scope == "session":
                default_reason = "allowed for this session"
            else:
                default_reason = "approved"
        else:
            default_reason = "rejected"
        self._end(req_id, "approved" if accept else "rejected", reason or default_reason, by=by)
        for other_id in sibling_ids:
            self._end(other_id, "approved", reason or default_reason, by=by)
        result = {"id": req_id, "state": row["state"], "handled_elsewhere": False, "scope": effective_scope}
        if norm_id:
            result["norm_id"] = norm_id
        return result

    def _end(self, req_id, state, reason, by=None) -> None:
        with self._lock:
            row = self._find_row(req_id)
            if row is None or row["state"] != "waiting":
                return
            canonical_id = str(row.get("id") or row.get("code") or req_id)
            # A session or place grant can also resolve sibling requests.
            stopped = self._request_stopped(canonical_id)
            if stopped:
                state, reason, by = "cancelled", stopped, None
            row.update(state=state, reason=reason, answered=self.life.clock(), **({"by": by} if by else {}))
            self._save()
            waited, _ = self._waits.pop(canonical_id, (None, None))
        card = {"id": canonical_id, "what": row["what"], "state": state, "reason": reason}
        self.life.chats.record(MAIN, "approval", **card)
        if row["chat"] != MAIN:
            self.life.chats.record(row["chat"], "approval", **card)
        sync_cb = getattr(self.life, "_on_approval_board_sync", None)
        if callable(sync_cb):
            try:
                sync_cb(chat=row["chat"], req_id=canonical_id, state=state, label="")
            except Exception:
                pass
        if waited is not None:
            waited.set()

    def _to_channel(self, row: dict, summary: str) -> None:
        """To the owner's private chat in each channel with a bound owner; allocates a
        short channel reply code ONLY when at least one external plain-text channel is online."""
        targets = []
        for place in list(self.life.places.values()):
            owner = (getattr(place, "row", {}) or {}).get("owner")
            send = ((self.life.channel_kinds.get(place.id) or {}).get("messages") or {}).get("send")
            if owner and send and hasattr(place, "act") and getattr(place, "online", False):
                targets.append((place, send, owner))
        if not targets:
            return
        with self._lock:
            ch_code = row.get("channel_code") or self._channel_code()
            row["channel_code"] = ch_code
            self._save()
        text = f"{ch_code} — {summary}\nReply \"{ch_code} approve\" or \"{ch_code} reject\"."
        for place, send, owner in targets:
            try:
                outcome = place.act(send, {"text": text}, f"private:{owner}")
            except Exception as error:
                outcome = {"end": "failed", "reason": {"code": "harness.error",
                                                       "text": f"{type(error).__name__}: {error}"}}
            if outcome.get("end") != "done":
                self.life.chats.record(MAIN, "outcome", verb=send, channel=place.id, **outcome_fields(outcome))

    # System notifications: four kinds only.

    def notify(self, kind, title, body, *, chat=None) -> dict | None:
        if kind not in NOTIFY:
            return None
        from harness.sdk import Settings, data

        try:
            on = Settings(data()).get().get("general", {}).get("notifications", True)
        except Exception:
            on = True
        if not on:
            return None
        with self._lock:
            row = {"id": (self.notes[-1]["id"] + 1) if self.notes else 1, "kind": kind, "title": title, "body": body,
                   "chat": chat, "identity": self.life.identity.id, "time": self.life.clock()}
            self.notes.append(row)
            self._save()
        return row

    def notifications(self, after=0) -> list:
        return [row for row in self.notes if row["id"] > int(after or 0)]
