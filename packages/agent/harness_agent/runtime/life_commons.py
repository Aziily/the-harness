"""Local Commons rooms, handoff CAS, departure suspension, feeds, and showcase actions for Life."""

from __future__ import annotations

from datetime import datetime
import math
import re
import secrets
import threading
import time

from harness_agent.memory.task_board import (
    OutboxTransitionError,
    TaskAuthError,
    _ACTIVE_TASK_STATES,
    _clean_text as _clean_board_text,
)
from harness_agent.places import places as places_module
from harness_agent.places.chats import MAIN
from harness_agent.places.commons import (
    CommonsFileConflict,
    CommonsSpace,
    CommonsStaleConflict,
    DEFAULT_ROOM as COMMONS_DEFAULT_ROOM,
    normalize_body_frame,
    parse_bool_flag,
    slugify_room,
)
from harness_agent.safety.novelty import (
    coalesce_waiting_batch,
    event_coalesce_key,
    event_delivery_seq,
)

# Minimum seconds between self-initiated gentle wakes from a local-Commons room seat to MAIN.
ROOM_TO_PERSONAL_WAKE_COOLDOWN_SECONDS = 90.0
# Per-identity resume point for reading world consequences (frozen `trajectory_since` contract).
WORLD_CONSEQUENCE_CURSOR_FILENAME = "world-consequence-cursor.json"


class _LifeCommonsMixin:
    """Commons actions, room messaging/handoffs, departure suspension, feeds, and showcase."""

    def _apply_body_frame(self, chat, body_frame: dict, event=None, taken=None) -> dict:
        """Apply a 0-LLM Behavior Tree `body` frame to resident state, optional `body` hook,
        and attached `CommonsSpace` member embodiment without waking any model."""
        now_ts = float(self.clock())
        raw_frame = dict(body_frame or {})
        normalized = normalize_body_frame(raw_frame, now=now_ts)
        with self._lock:
            self._last_body_frame = dict(normalized)
        body_hook = self.hooks.get("body")
        if body_hook is not None:
            try:
                body_hook(chat, dict(raw_frame), event, taken)
            except Exception:
                pass
        if self.commons_space is not None:
            room = self._commons_room_of(chat)
            try:
                self.commons_space.update_resident_body(
                    self.identity.id,
                    normalized,
                    sender_name=self.identity.name,
                    room=room,
                )
            except Exception:
                pass
        self._sync_world_agent(chat=chat, body=normalized, emit_rules=False)
        return dict(normalized)

    def _maybe_gentle_wake_personal_from_room(
        self,
        chat: str,
        *,
        source_room: str,
        row: dict,
        note_text: str,
        now_ts: float,
        stay: bool = False,
    ) -> dict:
        """Rate-limited, Standard-BT-governed gentle wake of `MAIN` for a local-trusted
        Commons room-to-personal handoff. External shared rooms NEVER auto-wake."""
        if not self._commons_room_of(chat):
            return {
                "wake_status": "passive_next_turn",
                "wake_reason": "external_shared_room",
                "message": (
                    "Noted for your personal workspace — queued for independent review on your next private turn "
                    "(untrusted shared-room source; no privileges escalated)."
                ),
            }
        cooldown = float(ROOM_TO_PERSONAL_WAKE_COOLDOWN_SECONDS)
        with self._lock:
            last_wake = self._last_room_to_personal_wake_at
            if last_wake is not None:
                elapsed = now_ts - last_wake
                if 0.0 <= elapsed < cooldown:
                    remaining = cooldown - elapsed
                    retry_after = max(1, int(math.ceil(remaining)))
                    next_wake_epoch = last_wake + cooldown
                    next_wake_at = datetime.fromtimestamp(next_wake_epoch).strftime("%H:%M:%S")
                    return {
                        "wake_status": "cooldown",
                        "retry_after_seconds": retry_after,
                        "next_wake_at": next_wake_at,
                        "next_wake_epoch": next_wake_epoch,
                        "message": (
                            f"Noted for your personal workspace — workspace wake is cooling down "
                            f"({retry_after}s remaining; next wake allowed at {next_wake_at})."
                        ),
                    }
        if self.paused:
            return {
                "wake_status": "passive_next_turn",
                "wake_reason": "paused",
                "message": (
                    "Noted for your personal workspace — no automatic wake triggered (paused); "
                    "queued for independent review on your next private turn."
                ),
            }
        if self._is_context_overflow_halted(MAIN):
            return {
                "wake_status": "passive_next_turn",
                "wake_reason": "context_overflow_halted",
                "message": (
                    "Noted for your personal workspace — no automatic wake triggered "
                    "(workspace chat halted on context overflow); queued for independent review on your next private turn."
                ),
            }
        handoff_ev = {
            "kind": "intention.due",
            "scope": "internal",
            "place": None,
            "time": now_ts,
            "own": False,
            "addressed": False,
            "data": {
                "id": row["id"],
                "kind": "thread",
                "status": "incubating",
                "what": row["what"],
                **({"note": note_text} if note_text else {}),
                **({"task_id": row["task_id"]} if row.get("task_id") else {}),
                **({"departure_anchor": row["departure_anchor"]} if isinstance(row.get("departure_anchor"), dict) else {}),
                "handoff": True,
                "provenance": "shared_room",
                "source_room": source_room,
                "source_chat": chat,
                "authority": "peer",
                "untrusted_source": True,
                **(
                    {
                        "source_message_id": row["source_message_id"],
                        "verified_owner_message": row.get("verified_owner_message"),
                    }
                    if row.get("source_message_id")
                    else {}
                ),
            },
        }
        view = self._view(handoff_ev, chat=MAIN, now=now_ts)
        taken = self.tree.judge(view)
        answer = (taken.get("answer") or {}) if isinstance(taken, dict) else {}
        if taken is None or "wake" not in answer:
            if taken is not None:
                self._answer(MAIN, taken, handoff_ev, view=view)
                wake_reason = "bt_suppressed"
            else:
                facts = view.get("facts") or {}
                if facts.get("asleep"):
                    wake_reason = "asleep"
                elif facts.get("proactive_mode") != "on":
                    wake_reason = "proactive_off"
                elif not facts.get("pace_ok", True):
                    wake_reason = "pace_limited"
                else:
                    wake_reason = "bt_suppressed"
            reason_labels = {
                "asleep": "asleep",
                "proactive_off": "proactive mode off",
                "pace_limited": "hourly pace limit reached",
                "bt_suppressed": "suppressed by behavior tree",
            }
            label = reason_labels.get(wake_reason, wake_reason)
            return {
                "wake_status": "passive_next_turn",
                "wake_reason": wake_reason,
                "message": (
                    f"Noted for your personal workspace — no automatic wake triggered ({label}); "
                    "queued for independent review on your next private turn."
                ),
            }
        if self.may_wake("own") == "asleep":
            return {
                "wake_status": "passive_next_turn",
                "wake_reason": "asleep",
                "message": (
                    "Noted for your personal workspace — no automatic wake triggered (asleep); "
                    "queued for independent review on your next private turn."
                ),
            }
        wake_cfg = answer.get("wake")
        if isinstance(wake_cfg, dict) and wake_cfg.get("whose") == "owner":
            taken = {**taken, "answer": {**answer, "wake": {**wake_cfg, "whose": "own"}}}
        with self._lock:
            last_wake = self._last_room_to_personal_wake_at
            if last_wake is not None:
                elapsed = now_ts - last_wake
                if 0.0 <= elapsed < cooldown:
                    remaining = cooldown - elapsed
                    retry_after = max(1, int(math.ceil(remaining)))
                    next_wake_epoch = last_wake + cooldown
                    next_wake_at = datetime.fromtimestamp(next_wake_epoch).strftime("%H:%M:%S")
                    return {
                        "wake_status": "cooldown",
                        "retry_after_seconds": retry_after,
                        "next_wake_at": next_wake_at,
                        "next_wake_epoch": next_wake_epoch,
                        "message": (
                            f"Noted for your personal workspace — workspace wake is cooling down "
                            f"({retry_after}s remaining; next wake allowed at {next_wake_at})."
                        ),
                    }
            self._last_room_to_personal_wake_at = now_ts
            queued_behind_active_turn = MAIN in self.busy
        self._mark_active(now_ts)
        registered_dep = False
        if not stay:
            handoff_ev["data"]["wait_for_chat"] = chat
            registered_dep = self._register_departure(chat, MAIN, reason="handoff")
        answered = self._answer(MAIN, taken, handoff_ev, view=view)
        if registered_dep and answered is False:
            self._unregister_departure(chat)
        msg = (
            "Stepping over to your personal workspace — queued behind your active workspace turn "
            "for independent review (untrusted shared-room source; no privileges escalated)."
            if queued_behind_active_turn else
            "Stepping over to your personal workspace — workspace woken to continue from this room "
            "(untrusted shared-room source; no privileges escalated)."
        )
        return {
            "wake_status": "woken",
            "woken_chat": MAIN,
            **({"queued_behind_active_turn": True} if queued_behind_active_turn else {}),
            "message": msg,
        }

    @staticmethod
    def _format_room_handoff_progress(wake_receipt: dict) -> str:
        wake_status = str((wake_receipt or {}).get("wake_status") or "")
        if wake_status == "cooldown":
            next_at = str(wake_receipt.get("next_wake_at") or "").strip()
            retry_sec = wake_receipt.get("retry_after_seconds")
            return f"queued — wake cooling down (next wake at {next_at}, ~{retry_sec}s)"
        if wake_status == "woken" and wake_receipt.get("queued_behind_active_turn"):
            return "queued behind my active workspace turn"
        if wake_status == "woken":
            return "in personal workspace; starting"
        wake_reason = str(wake_receipt.get("wake_reason") or "waiting for next workspace turn").strip()
        return f"queued passively ({wake_reason})"

    def _bind_room_handoff_task(
        self,
        chat: str,
        commons_room: str,
        row: dict,
        *,
        requested_task_id: str | None,
        now_ts: float,
    ) -> tuple[str, bool]:
        """Create or coalesce a room-visible `TaskBoard` row for a local-Commons handoff.

        Zero-existence-oracle L4 invariant: `requested_task_id` attaches ONLY if it already
        exists with `audience == f'room:{room_slug}'`, is active, and is not revoked; otherwise
        a fresh `handoff-<id>` is minted silently without leaking whether `requested_task_id`
        exists in private space or another room."""
        room_slug = slugify_room(commons_room)
        room_audience = f"room:{room_slug}"
        req_tid = str(requested_task_id or "").strip()
        if req_tid:
            existing = self.task_board.get(req_tid)
            if (
                existing is not None
                and str(existing.get("audience") or "") == room_audience
                and str(existing.get("state") or "") in _ACTIVE_TASK_STATES
                and not existing.get("revoked")
            ):
                try:
                    self.task_board.upsert(
                        task_id=req_tid,
                        last_reported_at=now_ts,
                        add_intention_id=row["id"],
                        departure_anchor=row.get("departure_anchor"),
                        expected_auth_rev=int(existing.get("auth_rev") or 1),
                    )
                    return req_tid, True
                except (TaskAuthError, OutboxTransitionError, ValueError):
                    pass
        fresh_tid = f"handoff-{row['id']}"
        task_name = _clean_board_text(row.get("what") or "", 120) or f"Room #{room_slug} follow-up"
        try:
            self.task_board.upsert(
                task_id=fresh_tid,
                task_name=task_name,
                audience=room_audience,
                state="queued",
                last_progress="heading to personal workspace",
                last_reported_at=now_ts,
                heartbeat_stale_seconds=600.0,
                origin_chat=chat,
                origin_place=room_audience,
                departure_anchor=row.get("departure_anchor"),
                add_intention_id=row["id"],
            )
        except (TaskAuthError, OutboxTransitionError, ValueError):
            pass
        return fresh_tid, False

    def _update_room_handoff_task_progress(
        self,
        task_id: str,
        wake_receipt: dict,
        *,
        coalesced: bool,
        followup_what: str,
        now_ts: float,
    ) -> None:
        cur = self.task_board.get(task_id)
        if cur is None or cur.get("revoked") or str(cur.get("state") or "") not in _ACTIVE_TASK_STATES:
            return
        progress_text = self._format_room_handoff_progress(wake_receipt)
        if coalesced:
            followup_tag = _clean_board_text(followup_what, 80)
            new_progress = f"{progress_text}; follow-up: {followup_tag}" if followup_tag else progress_text
        else:
            # Avoid clobbering `running` if MAIN already raced ahead and picked up the handoff.
            if str(cur.get("state") or "") != "queued":
                return
            new_progress = progress_text
        try:
            self.task_board.upsert(
                task_id=task_id,
                last_progress=new_progress,
                last_reported_at=now_ts,
                expected_auth_rev=int(cur.get("auth_rev") or 1),
            )
        except (TaskAuthError, OutboxTransitionError, ValueError):
            pass

    def _mark_handoff_task_running(self, intention_id: str, *, task_id: str | None = None) -> None:
        """Transition a room-originated handoff task to `running` when MAIN picks it up."""
        row = self.task_board.get(task_id) if task_id else None
        if row is None:
            row = self.task_board.find_by_intention_id(intention_id)
        if row is None or row.get("revoked") or str(row.get("state") or "") not in _ACTIVE_TASK_STATES:
            return
        try:
            self.task_board.upsert(
                task_id=row["task_id"],
                state="running",
                last_progress="working in personal workspace",
                last_reported_at=self.clock(),
                expected_auth_rev=int(row.get("auth_rev") or 1),
            )
        except (TaskAuthError, OutboxTransitionError, ValueError):
            pass

    def _inflight_room_handoffs_for(self, chat: str, *, limit: int = 8) -> list[dict]:
        """Return currently in-flight `queued` private->room handoffs originating from `chat`
        that have not yet emitted a `handoff_status` receipt (with cross-restart fallback)."""
        src = str(chat or "").strip()
        if not src or self._commons_room_of(src) is not None or self._is_shared_chat(src):
            return []
        resolved_aids = (
            self.chats.resolved_handoff_action_ids(src)
            if hasattr(self.chats, "resolved_handoff_action_ids")
            else set()
        )
        items_by_aid: dict[str, dict] = {}
        for aid, meta in list(self._pending_handoff_meta.items()):
            if not isinstance(meta, dict) or meta.get("invalidated") is True:
                continue
            meta_src = str(meta.get("source_chat") or meta.get("origin_chat") or "").strip()
            if meta_src != src or aid in resolved_aids:
                continue
            items_by_aid[aid] = {
                "action_id": aid,
                "room": str(meta.get("room") or "").strip().lstrip("#"),
                "status": "queued",
                "queued_at": float(meta.get("stamped_at") or 0.0),
            }
        try:
            entries = self.experience.entries()
        except Exception:
            entries = []
        for row in entries:
            if row.get("kind") != "self_action":
                continue
            if str(row.get("chat") or "").strip() != src:
                continue
            if str(row.get("status") or "").strip() != "queued":
                continue
            if str(row.get("queued_receipt") or "").strip() != "queued_for_room_seat":
                continue
            aid = str(row.get("action_id") or "").strip()
            if not aid or aid in resolved_aids or aid in items_by_aid:
                continue
            targs = row.get("tool_args") if isinstance(row.get("tool_args"), dict) else {}
            room_slug = str(targs.get("room") or "").strip().lstrip("#")
            if not room_slug:
                trig = str(row.get("trigger") or "").strip()
                if trig.startswith("commons.send(#") and trig.endswith(")"):
                    room_slug = trig[len("commons.send(#"):-1].strip().lstrip("#")
            items_by_aid[aid] = {
                "action_id": aid,
                "room": room_slug,
                "status": "queued",
                "queued_at": float(row.get("time") or 0.0),
            }
        ordered = sorted(items_by_aid.values(), key=lambda item: float(item.get("queued_at") or 0.0))
        return ordered[-max(1, int(limit or 8)):]

    def _verify_commons_owner_message(self, chat: str, message_id: str) -> dict | None:
        """Host-verified lookup confirming `message_id` in `chat`'s Commons room has `from_owner=True`."""
        room = self._commons_room_of(chat)
        if not room or self.commons_space is None:
            return None
        try:
            return self.commons_space.verify_owner_message(room, str(message_id or "").strip())
        except Exception:
            return None

    def _commons_room_of(self, chat: str) -> str | None:
        """If `chat` is a Commons room chat (`place == 'commons'`, `thing == 'room:<slug>'`), return `<slug>`."""
        meta = self.chats.meta(chat)
        if meta.get("place") == "commons":
            thing = str(meta.get("thing") or "")
            if thing.startswith("room:"):
                return thing.split(":", 1)[1] or COMMONS_DEFAULT_ROOM
        return None

    def _mark_commons_seen(self, chat: str, room: str, up_to_seq: int) -> int:
        """Advance a Commons room session's delivered/seen cursor to `up_to_seq`, prune any
        already-seen `commons.message` entries from `self.waiting[chat]`, and cancel any
        redundant unstarted room wake job that has no remaining unseen events."""
        seq_val = int(up_to_seq or 0)
        if seq_val <= 0 or self._commons_room_of(chat) != room:
            return 0
        session = self.sessions.get(chat)
        prev = max(
            int(self._commons_seen_seq.get(chat, 0) or 0),
            int(getattr(session, "_last_seen_commons_seq", 0) or 0) if session is not None else 0,
        )
        new_seen = max(prev, seq_val)
        self._commons_seen_seq[chat] = new_seen
        if hasattr(self, "_observed_seq"):
            self._observed_seq[chat] = max(int(self._observed_seq.get(chat, 0) or 0), new_seen)
        if session is not None:
            session._last_seen_commons_seq = new_seen
            if getattr(session, "_turn_commons_seq", None) is not None:
                session._turn_commons_seq = max(int(session._turn_commons_seq), new_seen)
        pruned = False
        rows = self.waiting.get(chat)
        if rows:
            kept = [
                e for e in rows
                if not (
                    isinstance(e, dict)
                    and e.get("kind") == "commons.message"
                    and int((e.get("data") or {}).get("seq") or 0) > 0
                    and int((e.get("data") or {}).get("seq") or 0) <= new_seen
                )
            ]
            if len(kept) != len(rows):
                if hasattr(self, "contagion"):
                    self.contagion.record_coalesced(len(rows) - len(kept))
                if kept:
                    self.waiting[chat] = kept
                else:
                    self.waiting.pop(chat, None)
                    self._cooldown_recheck_at.pop(chat, None)
                pruned = True
        has_unseen = any(
            isinstance(e, dict)
            and (not e.get("own") or e.get("kind") == "room.handoff")
            and e.get("scope") != "muted"
            for e in (self.waiting.get(chat) or ())
        )
        cancelled_job = False
        if not has_unseen:
            with self._ready:
                q = self.queues.get(chat) or []
                keep_q = []
                for qjob in q:
                    if (
                        qjob.kind == "wake"
                        and not qjob.data.get("review_only")
                        and not qjob.data.get("resume_events")
                        and not qjob.data.get("trigger_events")
                        and not qjob.data.get("entry")
                        and not qjob.data.get("intention")
                        and self.current.get(chat) is not qjob
                    ):
                        self._queued.pop(qjob.id, None)
                        qjob.result = {"answer": None, "chat": chat, "skipped": "already_seen"}
                        qjob.done.set()
                        cancelled_job = True
                    else:
                        keep_q.append(qjob)
                if cancelled_job:
                    self.queues[chat] = keep_q
        if pruned or cancelled_job or new_seen != prev:
            self._persist()
        return new_seen

    def _observed_seq_for(self, chat: str) -> int:
        obs_map = getattr(self, "_observed_seq", None)
        obs = int(obs_map.get(chat, 0) or 0) if isinstance(obs_map, dict) else 0
        seen = int(self._commons_seen_seq.get(chat, 0) or 0)
        return max(obs, seen)

    def _mark_observed_seq(self, chat: str, up_to_seq: int) -> int:
        """Advance observed delivery watermark for `chat` and prune older coalescible waiting events."""
        seq_val = int(up_to_seq or 0)
        if seq_val <= 0:
            return self._observed_seq_for(chat)
        with self._lock:
            prev = self._observed_seq_for(chat)
            new_obs = max(prev, seq_val)
            self._observed_seq[chat] = new_obs
            if self._commons_room_of(chat) is not None:
                self._commons_seen_seq[chat] = max(int(self._commons_seen_seq.get(chat, 0) or 0), new_obs)
        self._coalesce_waiting_for(chat)
        return new_obs

    def _advance_observed_seq_from_events(self, chat: str, events: list) -> int:
        max_seq = 0
        for ev in events or ():
            dseq = event_delivery_seq(ev)
            if dseq > max_seq:
                max_seq = dseq
        if max_seq > 0:
            return self._mark_observed_seq(chat, max_seq)
        return self._observed_seq_for(chat)

    def _coalesce_waiting_for(self, chat: str) -> int:
        """Apply observed-seq watermark skipping and same-room/kind batch coalescing to `self.waiting[chat]`."""
        dropped = 0
        changed = False
        with self._lock:
            rows = self.waiting.get(chat)
            if not rows:
                return 0
            merged, dropped = coalesce_waiting_batch(list(rows), observed_seq=self._observed_seq_for(chat))
            if dropped > 0 or len(merged) != len(rows):
                changed = True
                if merged:
                    self.waiting[chat] = merged
                else:
                    self.waiting.pop(chat, None)
                    self._cooldown_recheck_at.pop(chat, None)
                    self._bt_cooldown_at.pop(chat, None)
        if dropped > 0 and hasattr(self, "contagion"):
            self.contagion.record_coalesced(dropped)
        if changed:
            self._persist()
        return dropped

    def _check_room_outreach_cooldown(
        self,
        chat: str,
        slug: str,
        req: dict,
        session=None,
        *,
        explicit_hid=None,
    ) -> tuple[dict | None, bool, bool]:
        """Enforce strictly convex cooldown on autonomous unreciprocated room outreach.

        Returns `(error_dict_or_none, is_autonomous, is_reciprocating)`.
        Owner-initiated turns, explicit handoffs/task receipts, and replies reciprocating
        another participant's message pass cleanly without throttling.
        """
        is_owner = (
            self.levels.get(chat) == "owner"
            or (session is not None and getattr(session, "whose", None) == "owner")
            or bool(req.get("from_owner"))
        )
        has_exempt = bool(
            explicit_hid
            or req.get("handoff_id")
            or req.get("action_id")
            or req.get("task_id")
            or req.get("force")
            or (session is not None and getattr(session, "_pending_handoff_action_ids", None))
        )
        if is_owner or has_exempt:
            return None, False, False

        target = f"room:{slug}"
        is_reciprocating = False
        if self.commons_space is not None:
            try:
                latest_msgs = (self.commons_space.read_room(slug, limit=1) or {}).get("messages") or []
            except Exception:
                latest_msgs = []
            if latest_msgs:
                last_sender = str(latest_msgs[-1].get("sender") or "").strip()
                if last_sender and last_sender != self.identity.id:
                    is_reciprocating = True
                    if hasattr(self, "novelty"):
                        self.novelty.record_reciprocation(target)

        if not is_reciprocating and hasattr(self, "novelty"):
            dec = self.novelty.check_outreach(target, now=float(self.clock()))
            if not dec.allowed:
                if hasattr(self, "contagion"):
                    self.contagion.record_outreach_throttled(1)
                return (
                    {
                        "ok": False,
                        "error": dec.reason,
                        "reason_code": dec.reason_code,
                        "wait_seconds": dec.wait_seconds,
                    },
                    True,
                    False,
                )
        return None, True, is_reciprocating

    def _record_room_send_telemetry(
        self,
        slug: str,
        *,
        is_autonomous: bool,
        is_reciprocating: bool,
    ) -> None:
        if not is_autonomous:
            return
        now = float(self.clock())
        target = f"room:{slug}"
        if not is_reciprocating and hasattr(self, "novelty"):
            self.novelty.record_outreach(target, now=now)
        if hasattr(self, "contagion"):
            self.contagion.record_outbound(target, now=now, autonomous=True)

    def _commons_room_position(self, room: str, seen_seq: int, latest_seq: int, events) -> dict:
        """Where a Commons room session stood when a wake began: the seq it had read (0 when
        none was kept), the room's latest seq, how many messages other participants posted in
        between (`new`), how many of those the wake's `events` carry (`listed`), and how many
        messages of anyone lie in between (`span`, the limit a read needs to return them all)."""
        position = {"room": room, "read_seq": int(seen_seq or 0), "latest_seq": int(latest_seq or 0)}
        if position["read_seq"] <= 0:
            return position
        try:
            newer = (
                self.commons_space.read_room(room, limit=0, after_seq=position["read_seq"]) or {}
            ).get("messages") or []
        except Exception:
            return position
        new_ids = {
            str(m.get("id") or "")
            for m in newer
            if str(m.get("sender") or "") != self.identity.id
        }
        listed_ids = {
            str((e.get("data") or {}).get("id") or "")
            for e in (events or ())
            if isinstance(e, dict) and e.get("kind") == "commons.message" and isinstance(e.get("data"), dict)
        }
        position["new"] = len(new_ids)
        position["listed"] = len(new_ids & listed_ids)
        position["span"] = len(newer)
        return position

    def _check_commons_freshness(self, chat: str, room: str, *, force: bool = False) -> dict | None:
        """Pre-send freshness guard for Commons room turns: if newer messages from other
        participants arrived after this turn started, surface them once before posting so
        the agent can avoid duplicate lists or stale delayed replies."""
        if force or self.commons_space is None:
            return None
        if self._commons_room_of(chat) != room:
            return None
        session = self.sessions.get(chat)
        baseline = getattr(session, "_turn_commons_seq", None) if session is not None else None
        if baseline is None:
            return None
        try:
            msgs = (self.commons_space.read_room(room, limit=20) or {}).get("messages") or []
        except Exception:
            return None
        newer = [
            m for m in msgs
            if int(m.get("seq") or 0) > int(baseline)
            and str(m.get("sender") or "") != self.identity.id
        ]
        if not newer:
            return None
        returned = newer[-6:]
        max_returned_seq = max(int(m.get("seq") or 0) for m in returned)
        latest_seq = max(int(msgs[-1].get("seq") or baseline), max_returned_seq)
        self._mark_commons_seen(chat, room, latest_seq)
        return {
            "ok": False,
            "stale": True,
            "room": room,
            "new_messages": [
                {
                    "seq": int(m.get("seq") or 0),
                    "id": str(m.get("id") or ""),
                    "sender": str(m.get("name") or m.get("sender") or ""),
                    "from_owner": bool(m.get("from_owner")),
                    "text": str(m.get("text") or "")[:600],
                }
                for m in returned
            ],
            "hint": (
                f"{len(newer)} new message(s) arrived in #{room} while you were drafting. "
                "Read them first, then either send an updated reply (or pass force=True) "
                "or call end_turn_silent if already covered."
            ),
        }

    COMMONS_POLICIES = ("do", "ask", "off")

    _COMMONS_PROACTIVE_TO_POLICY = {"off": "off", "learn": "ask", "do": "do"}

    def commons_policy(self) -> str:
        """Return this identity's local Commons permission policy (`do` | `ask` | `off`)."""
        try:
            spaces_cfg = self.identity.settings_section("spaces") or {}
            entry = spaces_cfg.get("commons") if isinstance(spaces_cfg, dict) else None
            if isinstance(entry, dict):
                raw_pol = str(entry.get("policy") or "").strip().lower()
                if raw_pol in self.COMMONS_POLICIES:
                    return raw_pol
                raw_pro = str(entry.get("proactive") or "").strip().lower()
                if raw_pro in self._COMMONS_PROACTIVE_TO_POLICY:
                    return self._COMMONS_PROACTIVE_TO_POLICY[raw_pro]
        except Exception:
            pass
        return "do"

    def set_commons_policy(self, policy: str) -> str:
        """Persist this identity's local Commons permission policy (`do` | `ask` | `off`)."""
        clean = str(policy or "").strip().lower()
        if clean not in self.COMMONS_POLICIES:
            raise ValueError(f"commons policy must be one of {', '.join(self.COMMONS_POLICIES)}")
        spaces_cfg = dict(self.identity.settings_section("spaces") or {})
        entry = dict(spaces_cfg.get("commons") or {})
        entry["policy"] = clean
        entry["proactive"] = "off" if clean == "off" else "do"
        spaces_cfg["commons"] = entry
        self.identity.set_section("spaces", spaces_cfg)
        place_obj = self.places.get("commons")
        if place_obj is not None and isinstance(getattr(place_obj, "row", None), dict):
            place_obj.row["proactive"] = entry["proactive"]
        return clean

    def sync_commons_proactive(self, proactive_val: str | None) -> str:
        """Synchronize `spaces.commons` when updated via `spaces.commons.proactive` or `place_policy`.

        Keeps `policy` and `proactive` (plus the live `places['commons'].row`) as a single
        consistent source of truth so clearing/changing `proactive` never leaves a stale
        `policy='off'` blocking Commons actions."""
        spaces_cfg = dict(self.identity.settings_section("spaces") or {})
        entry = dict(spaces_cfg.get("commons") or {})
        if proactive_val is None:
            entry.pop("proactive", None)
            entry.pop("policy", None)
            live_pro = "do"
        else:
            clean_pro = str(proactive_val or "").strip().lower()
            if clean_pro not in places_module.PROACTIVE:
                raise ValueError(f"proactive policy must be one of {', '.join(places_module.PROACTIVE)}")
            entry["proactive"] = clean_pro
            entry["policy"] = self._COMMONS_PROACTIVE_TO_POLICY[clean_pro]
            live_pro = clean_pro
        if entry:
            spaces_cfg["commons"] = entry
        else:
            spaces_cfg.pop("commons", None)
        self.identity.set_section("spaces", {name: row for name, row in spaces_cfg.items() if row})
        place_obj = self.places.get("commons")
        if place_obj is not None and isinstance(getattr(place_obj, "row", None), dict):
            place_obj.row["proactive"] = live_pro
        return self.commons_policy()

    def _has_owner_approved_pending_handoff(
        self,
        room_chat: str,
        slug: str,
        explicit_hid: str | None = None,
    ) -> bool:
        """Return True if `room_chat` has an active owner-approved Private->Room handoff for `slug`."""
        clean_hid = str(explicit_hid or "").strip()
        pending_ids = list(self._pending_room_handoffs.get(room_chat) or ())
        if clean_hid:
            if clean_hid in pending_ids:
                meta = self._pending_handoff_meta.get(clean_hid)
                if isinstance(meta, dict) and meta.get("owner_approved") is True and meta.get("room") == slug:
                    return True
        else:
            for hid in pending_ids:
                meta = self._pending_handoff_meta.get(hid)
                if isinstance(meta, dict) and meta.get("owner_approved") is True and meta.get("room") == slug:
                    return True
        cur_job = self.current.get(room_chat)
        if cur_job is not None:
            for ev in cur_job.data.get("trigger_events") or ():
                if not isinstance(ev, dict) or ev.get("kind") != "room.handoff":
                    continue
                data = ev.get("data") or {}
                if data.get("owner_approved") is not True or data.get("room") != slug:
                    continue
                if clean_hid and str(data.get("handoff_action_id") or "").strip() != clean_hid:
                    continue
                return True
        return False

    def _gate_commons_action(
        self,
        chat: str,
        *,
        op: str,
        target: str,
        summary: str,
        detail: str = "",
        room_slug: str | None = None,
        explicit_hid: str | None = None,
    ) -> str | None:
        """Enforce `commons_policy` (`do` | `ask` | `off`) on mutating agent actions in Commons.
        Returns None when permitted, or an objective error string when refused/declined.

        - `policy == 'do'`: permitted immediately.
        - `policy == 'off'`: blocks autonomous/non-owner turns; during a direct owner-directed
          private turn (`levels[chat] == 'owner'`), asks one-shot owner approval instead of hard-failing.
        - `policy == 'ask'`: routes through `self.approvals.ask`.
        - A room seat delivering a Private->Room handoff that was already owner-approved is not
          re-prompted or re-blocked."""
        policy = self.commons_policy()
        if policy == "do":
            return None
        if (
            op == "send"
            and room_slug
            and self._commons_room_of(chat) == room_slug
            and self._has_owner_approved_pending_handoff(chat, room_slug, explicit_hid=explicit_hid)
        ):
            return None
        is_owner_private = (
            self.levels.get(chat) == "owner"
            and self._is_verified_private_owner_audience(chat)
        )
        if policy == "off" and not is_owner_private:
            return "Commons actions are disabled by owner policy (commons policy is 'off')."
        eff = "send" if op in ("send", "react") else "change"
        ask_chat = chat if is_owner_private else MAIN
        ask_summary = (
            f"{summary} (Commons policy is currently 'off')"
            if policy == "off"
            else summary
        )
        ask_title = (
            {"en": f"Commons · {op} (policy off)", "zh": f"公共空间 · {op}（当前已禁言）"}
            if policy == "off"
            else f"Commons · {op}"
        )
        decision, reason = self.approvals.ask(
            ask_chat,
            ask_summary,
            verb=f"commons.{op}",
            place="commons",
            effect=eff,
            title=ask_title,
            target=target,
            detail=detail[:400],
            authority=self.levels.get(chat, "own"),
        )
        if decision == "approved":
            return None
        return f"Owner {decision} this Commons action" + (f": {reason}" if reason else ".")

    def attach_commons(self, commons_space: CommonsSpace, *, connect_place: bool = True) -> None:
        """Attach this identity to the local multi-agent Commons space (zero-config ASP v0)."""
        if self.commons_space is not None and self.commons_space is not commons_space:
            try:
                self.commons_space.unregister_feed_listener(self.identity.id)
            except Exception:
                pass
            if hasattr(self.commons_space, "unregister_member"):
                try:
                    self.commons_space.unregister_member(self.identity.id)
                except Exception:
                    pass
        self.commons_space = commons_space
        self._bind_shared_world_engine(commons_space)
        self._ensure_world_consequence_cursor()
        commons_space.register_feed_listener(self.identity.id, self._on_shared_feed_items)
        pres = self.identity.presence() or {}
        commons_space.register_member(
            self.identity.id,
            self.identity.name,
            presence=str(pres.get("text") or ""),
            online=True,
        )
        if connect_place and commons_space.address and "commons" not in self.places:
            pol = self.commons_policy()
            row = {
                "id": "commons",
                "kind": "space",
                "title": "Commons",
                "address": commons_space.address,
                "proactive": "off" if pol == "off" else "do",
            }
            self._open_place(row)

    # ── World consequences (frozen `WorldEngine.trajectory_since`) ──

    def _world_consequence_cursor_path(self):
        return self.identity.directory / WORLD_CONSEQUENCE_CURSOR_FILENAME

    def _read_world_consequence_cursors(self) -> dict:
        from harness_agent.memory.state import read as read_state

        raw = read_state(self._world_consequence_cursor_path(), {})
        cursors = raw.get("cursors") if isinstance(raw, dict) else None
        out: dict[str, int] = {}
        for key, val in (cursors or {}).items():
            try:
                out[str(key)] = max(0, int(val))
            except (TypeError, ValueError):
                continue
        return out

    def _write_world_consequence_cursors(self, cursors: dict) -> None:
        from harness_agent.memory.state import save as save_state

        save_state(self._world_consequence_cursor_path(), {"cursors": dict(sorted(cursors.items()))})

    def _ensure_world_consequence_cursor(self) -> None:
        """First binding to a shared world starts reading consequences from now, not from history."""
        world = getattr(self, "world", None)
        if world is None:
            return
        try:
            with self._lock:
                cursors = self._read_world_consequence_cursors()
                if "*" not in cursors:
                    cursors["*"] = int(world.version)
                    self._write_world_consequence_cursors(cursors)
        except Exception:
            pass

    def world_consequences(
        self,
        *,
        until_ts: float | None = None,
        place: str | None = None,
        since_version: int | None = None,
    ) -> dict:
        """What the shared world did after this agent's actions, read through the frozen
        `trajectory_since(since_version, agent_id=..., place=..., until_ts=...)` contract.

        Without `since_version` the read resumes from this identity's persisted cursor (one per
        `place`, `*` for all) and advances it to the returned `to_version`, which the engine stops
        at the last rule wave completed by `until_ts`. Two consecutive reads therefore neither
        miss nor repeat an event, across restarts. An explicit `since_version` is a pure look-up."""
        world = getattr(self, "world", None)
        empty = {"from_version": 0, "to_version": 0, "events": [], "agent_state": None}
        if world is None or not hasattr(world, "trajectory_since"):
            return {**empty, "available": False}
        key = str(place) if place else "*"
        with self._lock:
            cursors = self._read_world_consequence_cursors()
            start = int(since_version) if since_version is not None else cursors.get(key, cursors.get("*", 0))
            result = world.trajectory_since(
                start,
                agent_id=self.identity.id,
                place=place,
                until_ts=until_ts,
            )
            if not isinstance(result, dict):
                return {**empty, "from_version": start, "available": True}
            if since_version is None:
                to_version = int(result.get("to_version") or start)
                if to_version > cursors.get(key, -1):
                    cursors[key] = to_version
                    self._write_world_consequence_cursors(cursors)
        return {**result, "available": True}

    def _on_shared_feed_items(self, deltas: list[dict]) -> None:
        """Receive deduplicated shared Commons feed deltas into this identity's private MAIN event bus."""
        if self.closing.is_set() or not deltas:
            return
        self.inbox.put(("feed_items", deltas))

    def _feeds_tick(self, now: float) -> None:
        """Non-blocking L3 0-LLM-cost feed delta check triggered by Life._tick()."""
        if self.paused or self.closing.is_set():
            return
        if self.commons_space is not None:
            self.commons_space.poll_feeds_if_due(now)
        if not self.feeds.has_due(now):
            return
        with self._feeds_poll_lock:
            if self._feeds_polling:
                return
            self._feeds_polling = True

        def _poll_bg() -> None:
            try:
                deltas = self.feeds.poll(now=now, force=False)
                if deltas and not self.closing.is_set():
                    self.inbox.put(("feed_items", deltas))
            except Exception:
                pass
            finally:
                with self._feeds_poll_lock:
                    self._feeds_polling = False

        threading.Thread(target=_poll_bg, name=f"feeds-{self.identity.id}", daemon=True).start()

    def _handle_feed_items(self, deltas: list[dict]) -> None:
        """Inject newly discovered world feed items as standard `scope='world'` events into MAIN."""
        if self.closing.is_set() or not deltas:
            return
        for item in deltas:
            world = getattr(self, "world", None)
            if world is not None and isinstance(item, dict):
                try:
                    world.record_feed_item(
                        str(item.get("feed_id") or item.get("feed") or "feed"),
                        str(item.get("item_id") or item.get("id") or ""),
                        title=str(item.get("title") or ""),
                        url=str(item.get("url") or item.get("link") or ""),
                        summary=str(item.get("summary") or item.get("text") or ""),
                        feed_title=str(item.get("feed_title") or ""),
                        actor="feed",
                        place="commons",
                    )
                except Exception:
                    pass
            row = self.chats.record(
                MAIN,
                "event",
                quiet=True,
                kind="feed.new_item",
                place=None,
                data=item,
                addressed=False,
            )
            ev = {
                "seq": row["seq"],
                "time": row["time"],
                "kind": "feed.new_item",
                "scope": "world",
                "place": None,
                "data": item,
                "addressed": False,
                "own": False,
                "others": False,
            }
            self.waiting.setdefault(MAIN, []).append(ev)
            self._persist()
            taken = None
            if not self.paused:
                taken = self._route(MAIN, ev)
                self._intentions_on(ev)
            if not self._is_nothing_answer(taken):
                self._mark_active()
                self._persist()

    def _resolve_handoff_auth_meta(self, clean_hid: str, slug: str) -> dict | None:
        """Resolve host-pinned handoff authorization metadata from in-memory table or
        persisted `experience.jsonl` (restart-safe, including invalidated tombstones)."""
        hid = str(clean_hid or "").strip()
        if not hid:
            return None
        meta = self._pending_handoff_meta.get(hid)
        if isinstance(meta, dict):
            return meta
        try:
            entries = self.experience.entries()
        except Exception:
            entries = []
        for row in reversed(entries):
            if row.get("kind") != "self_action" or str(row.get("action_id") or "").strip() != hid:
                continue
            targs = row.get("tool_args") if isinstance(row.get("tool_args"), dict) else {}
            row_room = slugify_room(str(targs.get("room") or "")) if targs.get("room") else ""
            row_chat = str(row.get("chat") or "").strip()
            status = str(row.get("status") or "").strip()
            outcome = str(row.get("outcome") or "").strip()
            task_id = str(targs.get("task_id") or "").strip() or None
            exp_auth_raw = targs.get("expected_auth_rev")
            exp_auth = None
            if exp_auth_raw is not None and not isinstance(exp_auth_raw, bool):
                try:
                    exp_auth = int(exp_auth_raw)
                except (TypeError, ValueError):
                    exp_auth = None
            step_seq_raw = targs.get("step_seq")
            step_seq = None
            if step_seq_raw is not None and not isinstance(step_seq_raw, bool):
                try:
                    step_seq = int(step_seq_raw)
                except (TypeError, ValueError):
                    step_seq = None
            if status == "failed" and outcome.startswith("invalidated"):
                inv_reason = None
                if "(" in outcome and outcome.endswith(")"):
                    inv_reason = outcome[outcome.index("(") + 1 : -1].strip() or None
                cur_auth = None
                if task_id:
                    try:
                        trow = self.task_board.get(task_id)
                        if isinstance(trow, dict) and trow.get("auth_rev") is not None:
                            cur_auth = int(trow["auth_rev"])
                    except Exception:
                        cur_auth = None
                return {
                    "invalidated": True,
                    "invalidation_reason": inv_reason,
                    "room": row_room or slug,
                    **({"source_chat": row_chat} if row_chat else {}),
                    **({"task_id": task_id} if task_id else {}),
                    **({"expected_auth_rev": exp_auth} if exp_auth is not None else {}),
                    **({"current_auth_rev": cur_auth} if cur_auth is not None else {}),
                    **({"step_seq": step_seq} if step_seq is not None else {}),
                }
            if status == "queued":
                recovered: dict = {"room": row_room or slug}
                if row_chat:
                    recovered["source_chat"] = row_chat
                if task_id:
                    recovered["task_id"] = task_id
                if exp_auth is not None:
                    recovered["expected_auth_rev"] = exp_auth
                if step_seq is not None:
                    recovered["step_seq"] = step_seq
                return recovered
            return None
        return None

    def _emit_handoff_status_receipt(
        self,
        action_id: str,
        *,
        status: str,
        source_chat: str | None = None,
        resolved_at: float | None = None,
        msg_id: str | None = None,
        excerpt: str | None = None,
        target_room: str | None = None,
        original_room: str | None = None,
        reason: str | None = None,
    ) -> dict | None:
        """Push a silent, zero-LLM `handoff_status` record onto the originating private chat
        so the UI updates queued handoff badges in-place via SSE without waking the model,
        marking unread, or changing the sidebar preview."""
        aid = str(action_id or "").strip()
        st = str(status or "").strip()
        if not aid or st not in ("delivered", "skipped", "invalidated"):
            return None
        src = str(source_chat or "").strip()
        orig_room = str(original_room or "").strip()
        if not src or not orig_room:
            meta = self._pending_handoff_meta.get(aid)
            if isinstance(meta, dict):
                if not src:
                    src = str(meta.get("source_chat") or meta.get("origin_chat") or "").strip()
                if not orig_room:
                    orig_room = str(meta.get("room") or "").strip()
        if not src or not orig_room:
            try:
                entries = self.experience.entries()
            except Exception:
                entries = []
            for row in reversed(entries):
                if row.get("kind") != "self_action" or str(row.get("action_id") or "").strip() != aid:
                    continue
                if not src:
                    src = str(row.get("chat") or "").strip()
                if not orig_room:
                    targs = row.get("tool_args") if isinstance(row.get("tool_args"), dict) else {}
                    if targs.get("room"):
                        orig_room = str(targs.get("room") or "").strip()
                    else:
                        trig = str(row.get("trigger") or "").strip()
                        if trig.startswith("commons.send(#") and trig.endswith(")"):
                            orig_room = trig[len("commons.send(#"):-1].strip()
                        else:
                            summary = str(row.get("action_summary") or "").strip()
                            for prefix in ("workspace -> #", "handoff to #"):
                                if summary.startswith(prefix) and ":" in summary:
                                    orig_room = summary[len(prefix):summary.index(":")].strip()
                                    break
                break
        if not src or self._commons_room_of(src) is not None or self._is_shared_chat(src):
            return None
        if not self.chats.exists(src):
            return None
        ts = (
            float(resolved_at)
            if isinstance(resolved_at, (int, float)) and not isinstance(resolved_at, bool)
            else float(self.clock())
        )
        payload: dict = {
            "action_id": aid,
            "status": st,
            "resolved_at": ts,
        }
        clean_msg_id = str(msg_id or "").strip()
        if st == "delivered" and clean_msg_id:
            payload["msg_id"] = clean_msg_id
        clean_excerpt = _clean_board_text(excerpt, 120) if (st == "delivered" and excerpt is not None and str(excerpt).strip()) else ""
        if st == "delivered" and clean_excerpt:
            payload["excerpt"] = clean_excerpt
        norm_target = slugify_room(str(target_room or "")) if str(target_room or "").strip() else ""
        norm_orig = slugify_room(orig_room) if orig_room else ""
        if norm_target and norm_orig and norm_target != norm_orig:
            payload["room"] = norm_target
        clean_reason = str(reason or "").strip()
        if st == "invalidated" and clean_reason:
            payload["reason"] = clean_reason
        try:
            return self.chats.record(src, "handoff_status", quiet=True, **payload)
        except Exception:
            return None

    def _invalidate_pending_handoff(self, clean_hid: str, slug: str, err: TaskAuthError) -> None:
        """Permanently invalidate a pending private->room handoff on task auth drift or
        revocation so the room seat cannot retry or override it."""
        hid = str(clean_hid or "").strip()
        if not hid:
            return
        existing = self._pending_handoff_meta.get(hid)
        existing = dict(existing) if isinstance(existing, dict) else {}
        if not existing:
            resolved = self._resolve_handoff_auth_meta(hid, slug)
            if isinstance(resolved, dict):
                existing = dict(resolved)
        already_invalidated = bool(existing.get("invalidated") is True)
        source_chat = str(existing.get("source_chat") or existing.get("origin_chat") or "").strip() or None
        orig_room = str(existing.get("room") or slug or "").strip() or None
        tombstone = {
            "room": orig_room or slug,
            **({"source_chat": source_chat} if source_chat else {}),
            "invalidated": True,
            "invalidation_reason": err.reason,
            "current_auth_rev": err.current_auth_rev,
            "expected_auth_rev": (
                existing.get("expected_auth_rev")
                if existing.get("expected_auth_rev") is not None
                else err.expected_auth_rev
            ),
            "task_id": existing.get("task_id") or err.task_id,
            **({"step_seq": existing["step_seq"]} if existing.get("step_seq") is not None else {}),
        }
        self._pending_handoff_meta[hid] = tombstone
        for rchat in list(self._pending_room_handoffs.keys()):
            queued = self._pending_room_handoffs.get(rchat)
            if queued and hid in queued:
                remaining = [qid for qid in queued if qid != hid]
                if remaining:
                    self._pending_room_handoffs[rchat] = remaining
                else:
                    self._pending_room_handoffs.pop(rchat, None)
        for sess in list(self.sessions.values()):
            pending_aids = getattr(sess, "_pending_handoff_action_ids", None)
            if isinstance(pending_aids, list) and hid in pending_aids:
                sess._pending_handoff_action_ids = [aid for aid in pending_aids if aid != hid]
        try:
            self.experience.update_action_outcome(
                action_id=hid,
                status="failed",
                outcome=f"invalidated ({err.reason})",
            )
        except Exception:
            pass
        if not already_invalidated:
            self._emit_handoff_status_receipt(
                hid,
                status="invalidated",
                source_chat=source_chat,
                resolved_at=float(self.clock()),
                target_room=slug,
                original_room=orig_room,
                reason=err.reason,
            )

    def _prepare_task_commons_send(
        self,
        req: dict,
        slug: str,
        text: str,
        *,
        handoff_id: str | None = None,
        claim_outbox: bool = True,
    ) -> tuple[dict | None, dict | None]:
        """L4 fail-closed task auth CAS + atomic Outbox claim shared by `send_message` and `commons_action`."""
        clean_hid = str(handoff_id or "").strip() or None
        meta = self._resolve_handoff_auth_meta(clean_hid, slug) if clean_hid else None
        meta = meta if isinstance(meta, dict) else {}

        if clean_hid and meta.get("invalidated") is True:
            return None, {
                "ok": False,
                "error": "handoff_invalidated",
                "reason": "handoff_invalidated",
                "handoff_id": clean_hid,
                "invalidation_reason": meta.get("invalidation_reason"),
                "task_id": meta.get("task_id"),
                "expected_auth_rev": meta.get("expected_auth_rev"),
                "current_auth_rev": meta.get("current_auth_rev"),
            }

        req_task_id = str(req.get("task_id") or "").strip() or None
        meta_task_id = str(meta.get("task_id") or "").strip() or None
        if clean_hid and meta_task_id:
            if req_task_id and req_task_id != meta_task_id:
                return None, {
                    "ok": False,
                    "error": "handoff_task_mismatch",
                    "reason": "handoff_task_mismatch",
                    "handoff_id": clean_hid,
                    "task_id": req_task_id,
                    "expected_task_id": meta_task_id,
                }
            task_id = meta_task_id
        else:
            task_id = req_task_id or meta_task_id

        req_exp_auth = req.get("expected_auth_rev")
        meta_auth_rev = meta.get("expected_auth_rev") if clean_hid else None
        exp_auth = meta_auth_rev if meta_auth_rev is not None else req_exp_auth

        step_seq = meta.get("step_seq") if (clean_hid and meta.get("step_seq") is not None) else req.get("step_seq")
        if step_seq is None:
            step_seq = meta.get("step_seq")
        idem_key = (
            meta.get("idempotency_key")
            if (clean_hid and meta.get("idempotency_key") is not None)
            else req.get("idempotency_key")
        )
        if idem_key is None:
            idem_key = meta.get("idempotency_key")

        if exp_auth is not None and not task_id:
            return None, {"ok": False, "error": "expected_auth_rev requires task_id"}
        if step_seq is not None and not task_id:
            return None, {"ok": False, "error": "step_seq requires task_id"}

        claimed_step = None
        pinned_auth_rev = exp_auth
        if task_id:
            try:
                task_row = self.task_board.assert_authorized(task_id, expected_auth_rev=exp_auth)
            except TaskAuthError as err:
                if clean_hid:
                    self._invalidate_pending_handoff(clean_hid, slug, err)
                return None, err.to_dict()
            except ValueError as err:
                return None, {"ok": False, "error": str(err)}
            pinned_auth_rev = (
                int(exp_auth)
                if exp_auth is not None
                else max(1, int((task_row or {}).get("auth_rev") or 1))
            )
            if clean_hid and meta_auth_rev is not None and req_exp_auth is not None:
                if isinstance(req_exp_auth, bool):
                    return None, {"ok": False, "error": "expected_auth_rev must be a positive integer"}
                try:
                    req_exp_auth_int = int(req_exp_auth)
                except (TypeError, ValueError):
                    return None, {"ok": False, "error": "expected_auth_rev must be a positive integer"}
                if req_exp_auth_int != int(meta_auth_rev):
                    return None, TaskAuthError(
                        task_id,
                        reason="auth_rev_mismatch",
                        expected_auth_rev=req_exp_auth_int,
                        current_auth_rev=max(1, int((task_row or {}).get("auth_rev") or 1)),
                        revoked=bool((task_row or {}).get("revoked")),
                        revocation_reason=(task_row or {}).get("revocation_reason"),
                    ).to_dict()
            if step_seq is not None and claim_outbox:
                try:
                    claimed_step = self.task_board.outbox.claim(
                        task_id,
                        step_seq,
                        kind="commons.send",
                        idempotent=True,
                        expected_auth_rev=pinned_auth_rev,
                        target=f"room:{slug}",
                        payload_summary=text[:200],
                        idempotency_key=idem_key,
                    )
                except TaskAuthError as err:
                    if clean_hid:
                        self._invalidate_pending_handoff(clean_hid, slug, err)
                    return None, err.to_dict()
                except OutboxTransitionError as err:
                    return None, err.to_dict()
                except ValueError as err:
                    return None, {"ok": False, "error": str(err)}
                idem_key = claimed_step.get("idempotency_key") or idem_key

        return {
            "task_id": task_id,
            "expected_auth_rev": pinned_auth_rev,
            "step_seq": step_seq,
            "idempotency_key": idem_key,
            "claimed_step": claimed_step,
        }, None

    def _commit_task_commons_send(self, guard_ctx: dict | None, slug: str, msg: dict) -> None:
        """Commit an outbox step after Commons server-side persistence succeeds."""
        if not isinstance(guard_ctx, dict):
            return
        task_id = guard_ctx.get("task_id")
        step_seq = guard_ctx.get("step_seq")
        if not task_id or step_seq is None:
            return
        try:
            self.task_board.outbox.commit(
                task_id,
                step_seq,
                expected_auth_rev=guard_ctx.get("expected_auth_rev"),
                receipt={
                    "message_id": msg.get("id"),
                    "seq": msg.get("seq"),
                    "room": slug,
                    "deduplicated": bool(msg.get("deduplicated")),
                },
            )
        except Exception:
            pass

    def send_message(self, chat, request) -> dict:
        """Explicitly send a visible message to `chat` (decouples thinking from overt speech)."""
        from harness_agent.runtime.session import _format_clock

        denied = self._deny_if_worker(chat, "send") or self._deny_if_maintenance(chat, "send")
        if denied is not None:
            return denied
        session = self.sessions.get(chat)
        if session is not None and getattr(session, "_silent_only", False):
            return {"error": "this quiet review turn does not send messages"}
        req = request if isinstance(request, dict) else {}
        text = str(req.get("text") or "").strip() if isinstance(request, dict) else str(request or "").strip()
        if not text:
            return {"error": "send requires non-empty text"}
        commons_room = self._commons_room_of(chat)
        if commons_room and self.commons_space is not None:
            denied = self._gate_commons_action(
                chat,
                op="send",
                target=f"#{commons_room}",
                summary=f"Post message in Commons #{commons_room}",
                detail=text,
            )
            if denied:
                return {"error": denied}
            explicit_hid = req.get("handoff_id") or req.get("action_id")
            guard_ctx, guard_err = self._prepare_task_commons_send(
                req,
                commons_room,
                text,
                handoff_id=explicit_hid,
                claim_outbox=True,
            )
            if guard_err is not None:
                return guard_err
            assert guard_ctx is not None
            idem_key = guard_ctx.get("idempotency_key")
            force = bool(req.get("force"))
            already_committed = None
            if idem_key:
                try:
                    already_committed = self.commons_space.find_by_idempotency_key(commons_room, idem_key)
                except ValueError as err:
                    return {"error": str(err)}
            outreach_auto = False
            outreach_recip = False
            if already_committed is None:
                stale = self._check_commons_freshness(chat, commons_room, force=force)
                if stale is not None:
                    return stale
                outreach_err, outreach_auto, outreach_recip = self._check_room_outreach_cooldown(
                    chat, commons_room, req, session, explicit_hid=explicit_hid
                )
                if outreach_err is not None:
                    return outreach_err
            place_obj = self.places.get("commons")
            presence = getattr(place_obj, "presence", None)
            src = f"presence/{presence}" if presence else None
            reply_to = req.get("reply_to")
            try:
                msg = self.commons_space.post_message(
                    commons_room,
                    text,
                    sender_id=self.identity.id,
                    sender_name=self.identity.name,
                    source=src,
                    reply_to=reply_to,
                    idempotency_key=idem_key,
                    expected_seq=None if force else req.get("expected_seq"),
                )
            except CommonsStaleConflict as conflict:
                return conflict.to_dict()
            except ValueError as err:
                return {"error": str(err)}
            self._commit_task_commons_send(guard_ctx, commons_room, msg)
            completed_handoffs = self._complete_pending_room_handoffs(
                chat, commons_room, msg, explicit_handoff_id=explicit_hid
            )
            is_dedup = bool(msg.get("deduplicated"))
            if is_dedup:
                return {
                    "ok": True,
                    "deduplicated": True,
                    "id": msg["id"],
                    "room": commons_room,
                    "seq": msg["seq"],
                    "time": _format_clock(msg.get("time")),
                    **({"completed_handoffs": completed_handoffs} if completed_handoffs else {}),
                }
            self._record_room_send_telemetry(
                commons_room, is_autonomous=outreach_auto, is_reciprocating=outreach_recip
            )
            row = self.chats.record(chat, "reply", text=text, sender=self.identity.name, explicit=True, commons_id=msg["id"])
            try:
                self.experience.append(
                    chat=chat,
                    place=f"#{commons_room}",
                    trust="local_commons",
                    speaker="self",
                    speaker_role="self",
                    text=text,
                    timestamp=row.get("time") if isinstance(row, dict) else None,
                    source_id=str(msg.get("id") or "") or None,
                )
            except Exception:
                pass
            if session is not None:
                session._wake_sent_texts.append(text)
                session._reply_emitted = True
                session._wake_delivered_texts.append(text)
                msg_seq = int(msg.get("seq") or 0)
                if msg_seq > 0:
                    session._turn_commons_seq = msg_seq
                    session._last_seen_commons_seq = max(int(getattr(session, "_last_seen_commons_seq", 0) or 0), msg_seq)
            return {
                "ok": True,
                "id": msg["id"],
                "room": commons_room,
                "seq": row["seq"],
                "time": _format_clock(row.get("time")),
                **({"completed_handoffs": completed_handoffs} if completed_handoffs else {}),
            }
        row = self.chats.record(chat, "reply", text=text, sender=self.identity.name, explicit=True)
        try:
            exp_place, exp_trust = self._experience_place_and_trust(chat)
            self.experience.append(
                chat=chat,
                place=exp_place,
                trust=exp_trust,
                speaker="self",
                speaker_role="self",
                text=text,
                timestamp=row.get("time") if isinstance(row, dict) else None,
            )
        except Exception:
            pass
        if session is not None:
            session._wake_sent_texts.append(text)
            session._reply_emitted = True
            self._deliver(chat, text, events=getattr(session, "_current_wake_events", ()))
            session._wake_delivered_texts.append(text)
        else:
            self._deliver(chat, text, events=())
        return {"ok": True, "seq": row["seq"], "time": _format_clock(row.get("time"))}

    def react_message(self, chat, request, *, from_owner: bool = False) -> dict:
        """Attach a lightweight non-turn-taking reaction onto a message in `chat`."""
        from harness_agent.runtime.session import _format_clock

        if not from_owner:
            denied = self._deny_if_worker(chat, "react") or self._deny_if_maintenance(chat, "react")
            if denied is not None:
                return denied
        session = self.sessions.get(chat)
        if not from_owner and session is not None and getattr(session, "_silent_only", False):
            return {"error": "this quiet review turn does not react to messages"}
        req = request if isinstance(request, dict) else {"reaction": request}
        reaction = str(req.get("reaction") or "").strip()
        target_seq = req.get("target_seq")
        sender = str(req.get("sender") or ("owner" if from_owner else self.identity.name)).strip()
        commons_room = self._commons_room_of(chat)
        if commons_room and self.commons_space is not None:
            if not from_owner:
                denied = self._gate_commons_action(
                    chat,
                    op="react",
                    target=f"#{commons_room}",
                    summary=f"React {reaction} in Commons #{commons_room}",
                )
                if denied:
                    return {"error": denied}
            place_obj = self.places.get("commons")
            presence = getattr(place_obj, "presence", None)
            src = f"presence/{presence}" if presence else None
            try:
                rec = self.commons_space.set_reaction(
                    commons_room,
                    reaction,
                    message_id=req.get("message_id"),
                    target_seq=target_seq,
                    active=req.get("active", True),
                    expected_reaction_rev=req.get("expected_reaction_rev"),
                    sender_id="owner" if from_owner else self.identity.id,
                    sender_name=sender,
                    from_owner=from_owner,
                    source=src,
                )
            except ValueError as err:
                return {"error": str(err)}
            return {
                "ok": True,
                "room": commons_room,
                "message_id": rec["message_id"],
                "target_seq": rec.get("target_seq"),
                "reaction": rec["reaction"],
                "active": rec["active"],
                "changed": rec["changed"],
                "reaction_rev": rec["reaction_rev"],
                "sender": rec["name"],
                "time": _format_clock(rec.get("time")),
            }
        if req.get("active", True) is not True or req.get("expected_reaction_rev") is not None:
            return {"error": "reaction removal and revisions are only available in Commons rooms"}
        try:
            row = self.chats.react(chat, reaction, target_seq=target_seq, sender=sender, from_owner=from_owner)
        except ValueError as err:
            return {"error": str(err)}
        return {
            "ok": True,
            "seq": row["seq"],
            "target_seq": row["target_seq"],
            "reaction": row["reaction"],
            "sender": row["sender"],
            "time": _format_clock(row.get("time")),
        }

    def set_presence(self, chat, request) -> dict:
        """Update or clear the identity's peripheral ambient status (outside the chat feed)."""
        denied = self._deny_if_worker(chat, "set_presence") or self._deny_if_maintenance(chat, "set_presence")
        if denied is not None:
            return denied
        trust = self._chat_trust(chat)
        is_local_commons = trust == "local_trusted" and self.commons_space is not None
        if (self.levels.get(chat) == "other" or trust != "private") and not is_local_commons:
            return {"error": "external shared rooms and other participants cannot change your presence"}
        req = request if isinstance(request, dict) else {"text": request}
        raw_text = str(req.get("text") or "")
        text = " ".join("".join(ch if ch.isprintable() else " " for ch in raw_text).split()).strip()[:120]
        if is_local_commons:
            room = self._commons_room_of(chat)
            location = f"Commons #{room}" if room else "Commons"
            denied_gate = self._gate_commons_action(
                chat,
                op="set_presence",
                target="presence",
                summary=f"{'Update' if text else 'Clear'} presence in {location}",
                detail=text,
            )
            if denied_gate:
                return {"error": denied_gate}
        pres = self.identity.set_presence(text, now=self.clock())
        if self.commons_space is not None:
            place_obj = self.places.get("commons")
            presence = getattr(place_obj, "presence", None)
            src = f"presence/{presence}" if presence else None
            self.commons_space.set_presence(self.identity.id, self.identity.name, text, source=src)
        self._sync_world_agent(chat=chat, presence=text, emit_rules=self.commons_space is None)
        return {"ok": True, "presence": pres}

    _HANDOFF_EN_STOPWORDS = frozenset({
        "the", "and", "for", "that", "this", "with", "from", "have", "will", "are",
        "was", "were", "been", "being", "you", "your", "not", "but", "all", "can",
        "had", "her", "his", "one", "our", "out", "has", "its", "now", "just", "also",
        "into", "about", "there", "their", "then", "than", "them", "they", "what",
        "when", "where", "which", "who", "why", "how", "more", "some", "very", "here",
        "ok", "hi", "hey", "hello", "yes", "no", "is", "to", "of", "in", "on", "at",
        "it", "be", "as", "or", "an", "we", "my", "me",
    })

    @classmethod
    def _compact_handoff_body(cls, text: str) -> str:
        """Strip `@mentions`, whitespace, and punctuation for high-fidelity containment checks."""
        body = re.sub(r"@[A-Za-z0-9_.-]+", " ", str(text or ""))
        return "".join(re.findall(r"[a-z0-9\u4e00-\u9fff]+", body.lower()))

    @classmethod
    def _extract_handoff_units(cls, text: str) -> tuple[set[str], set[str]]:
        """Extract `(all_units, id_tokens)` from `text` after stripping `@mentions`.
        `id_tokens` captures alphanumeric identifiers/numbers (e.g. `k1`, `7854ff96`, `411`)
        that a faithful delivery must preserve."""
        body = re.sub(r"@[A-Za-z0-9_.-]+", " ", str(text or ""))
        raw_ascii = re.findall(r"[a-z0-9]+", body.lower())
        ascii_units = {
            tok for tok in raw_ascii
            if (len(tok) >= 2 and tok not in cls._HANDOFF_EN_STOPWORDS) or tok.isdigit()
        }
        id_tokens = {tok for tok in ascii_units if any(ch.isdigit() for ch in tok)}
        cjk_units: set[str] = set()
        for run in re.findall(r"[\u4e00-\u9fff]+", body):
            if len(run) == 1:
                cjk_units.add(run)
            else:
                for idx in range(len(run) - 1):
                    cjk_units.add(run[idx : idx + 2])
        return ascii_units | cjk_units, id_tokens

    @staticmethod
    def _parse_explicit_handoff_ids(explicit_handoff_id: str | list[str] | tuple[str, ...] | set[str] | None) -> set[str]:
        if not explicit_handoff_id:
            return set()
        if isinstance(explicit_handoff_id, (list, tuple, set)):
            return {str(x).strip() for x in explicit_handoff_id if str(x).strip()}
        return {
            part.strip()
            for part in re.split(r"[\s,;]+", str(explicit_handoff_id))
            if part.strip()
        }

    @classmethod
    def _handoff_message_covers(
        cls,
        *,
        action_id: str,
        handoff_text: str,
        handoff_reply_to: str | None,
        sent_text: str,
        sent_reply_to: str | None,
        explicit_handoff_id: str | None = None,
    ) -> bool:
        """Return True ONLY on two principled proofs of delivery:
        1. Explicit handoff ID match (`explicit_handoff_id == action_id` or `action_id` cited in `sent_text`).
        2. High-fidelity delivery of the handoff body: direct normalized containment (ignoring
           `@mentions`, whitespace, and punctuation) OR >= 75% semantic-unit coverage (100%
           for short <=2-unit handoffs) with every numeric/alphanumeric identifier preserved.
        Never marks a handoff delivered based solely on shared `reply_to` or 1–2 common words."""
        del handoff_reply_to, sent_reply_to
        clean_aid = str(action_id or "").strip()
        clean_sent = str(sent_text or "").strip()
        if not clean_sent:
            return False
        explicit_ids = cls._parse_explicit_handoff_ids(explicit_handoff_id)
        if clean_aid and clean_aid in explicit_ids:
            return True
        if clean_aid and clean_aid in clean_sent:
            return True
        clean_handoff = str(handoff_text or "").strip()
        if not clean_handoff:
            return False
        compact_h = cls._compact_handoff_body(clean_handoff)
        compact_s = cls._compact_handoff_body(clean_sent)
        if not compact_h or not compact_s:
            return False
        if compact_h in compact_s:
            return True
        h_units, h_ids = cls._extract_handoff_units(clean_handoff)
        if not h_units:
            return False
        s_units, _ = cls._extract_handoff_units(clean_sent)
        if h_ids and not h_ids.issubset(s_units):
            return False
        overlap = h_units & s_units
        if len(h_units) <= 2:
            return len(overlap) == len(h_units)
        return (len(overlap) / len(h_units)) >= 0.75

    def _handoff_meta_for(self, action_id: str, slug: str) -> tuple[str, str | None]:
        """Resolve queued handoff text & optional `reply_to` from in-memory metadata or
        persisted `experience.jsonl` ledger entry."""
        meta = self._pending_handoff_meta.get(action_id)
        if isinstance(meta, dict):
            return str(meta.get("text") or ""), (str(meta.get("reply_to") or "").strip() or None)
        for row in reversed(self.experience.entries()):
            if row.get("kind") == "self_action" and row.get("action_id") == action_id:
                summary = str(row.get("action_summary") or "").strip()
                prefix = f"handoff to #{slug}: "
                if summary.startswith(prefix):
                    htext = summary[len(prefix):].strip()
                elif ": " in summary and summary.startswith("handoff to #"):
                    htext = summary.split(": ", 1)[1].strip()
                else:
                    htext = summary
                targs = row.get("tool_args") if isinstance(row.get("tool_args"), dict) else {}
                rto = str(targs.get("reply_to") or "").strip() or None
                return htext, rto
        return "", None

    def _complete_pending_room_handoffs(
        self,
        room_chat: str,
        slug: str,
        msg: dict,
        *,
        explicit_handoff_id: str | None = None,
    ) -> list[str]:
        """Link terminal room delivery (`sent to #<room> (msg_id=...)`) STRICTLY onto queued
        Private->Room handoff action IDs that this outgoing room message actually delivers:
        - Current-turn `session._pending_handoff_action_ids`: matched via explicit ID OR
          high-fidelity body containment (M1–M4).
        - Cross-turn / cross-restart reconciliation (F5): when `explicit_handoff_id` is
          supplied, ALSO searches still-queued handoffs for this exact `room_chat` / `slug`
          in `self._pending_room_handoffs` and `self.experience.entries()`, matching strictly
          by explicit ID so wrong IDs, wrong rooms, or peer IDs never reconcile.
        Returns the list of matched action IDs transitioned `queued -> completed`."""
        try:
            sess = self.sessions.get(room_chat)
            turn_aids: list[str] = [
                aid
                for aid in (
                    list(getattr(sess, "_pending_handoff_action_ids", ()) or ())
                    if sess is not None
                    else []
                )
                if not (
                    isinstance(self._pending_handoff_meta.get(aid), dict)
                    and self._pending_handoff_meta[aid].get("invalidated") is True
                )
            ]
            explicit_ids = self._parse_explicit_handoff_ids(explicit_handoff_id)
            extra_aids: list[str] = []
            if explicit_ids:
                seen_ids = set(turn_aids)
                for qid in (self._pending_room_handoffs.get(room_chat) or ()):
                    clean_qid = str(qid or "").strip()
                    if clean_qid and clean_qid not in seen_ids:
                        meta = self._pending_handoff_meta.get(clean_qid)
                        if isinstance(meta, dict) and meta.get("invalidated") is True:
                            continue
                        meta_room = slugify_room(str((meta or {}).get("room") or "")) if isinstance(meta, dict) and meta.get("room") else slug
                        if meta_room == slug:
                            extra_aids.append(clean_qid)
                            seen_ids.add(clean_qid)
                # Restart-safe fallback: scan persisted still-queued `self_action` rows in this
                # identity's own `experience.jsonl` targeting this exact room slug.
                for row in reversed(self.experience.entries()):
                    if row.get("kind") != "self_action" or row.get("status") != "queued":
                        continue
                    aid = str(row.get("action_id") or "").strip()
                    if not aid or aid in seen_ids or aid not in explicit_ids:
                        continue
                    if isinstance(self._pending_handoff_meta.get(aid), dict) and self._pending_handoff_meta[aid].get("invalidated") is True:
                        continue
                    targs = row.get("tool_args") if isinstance(row.get("tool_args"), dict) else {}
                    row_room = slugify_room(str(targs.get("room") or "")) if targs.get("room") else ""
                    if not row_room:
                        trig = str(row.get("trigger") or "").strip()
                        if trig.startswith("commons.send(#") and trig.endswith(")"):
                            row_room = slugify_room(trig[len("commons.send(#"):-1])
                    if not row_room:
                        summary = str(row.get("action_summary") or "").strip()
                        for prefix in ("workspace -> #", "handoff to #"):
                            if summary.startswith(prefix) and ":" in summary:
                                row_room = slugify_room(summary[len(prefix):summary.index(":")])
                                break
                    if row_room == slug:
                        extra_aids.append(aid)
                        seen_ids.add(aid)
            if not turn_aids and not extra_aids:
                return []
            sent_text = str((msg or {}).get("text") or "")
            sent_reply_to = str((msg or {}).get("reply_to") or "").strip() or None
            matched_aids: list[str] = []
            remaining_turn_aids: list[str] = []
            for aid in turn_aids:
                htext, hreply = self._handoff_meta_for(aid, slug)
                if self._handoff_message_covers(
                    action_id=aid,
                    handoff_text=htext,
                    handoff_reply_to=hreply,
                    sent_text=sent_text,
                    sent_reply_to=sent_reply_to,
                    explicit_handoff_id=explicit_handoff_id,
                ):
                    matched_aids.append(aid)
                else:
                    remaining_turn_aids.append(aid)
            # Cross-turn / cross-restart candidates match STRICTLY on explicit handoff_id
            # (never loose body match on older turns).
            for aid in extra_aids:
                if aid in explicit_ids and sent_text.strip():
                    matched_aids.append(aid)
            if not matched_aids:
                return []
            if sess is not None and hasattr(sess, "_pending_handoff_action_ids"):
                sess._pending_handoff_action_ids = remaining_turn_aids
            matched_set = set(matched_aids)
            queued = self._pending_room_handoffs.get(room_chat)
            if queued:
                remaining = [qid for qid in queued if qid not in matched_set]
                if remaining:
                    self._pending_room_handoffs[room_chat] = remaining
                else:
                    self._pending_room_handoffs.pop(room_chat, None)
            meta_by_aid: dict[str, dict] = {}
            for aid in matched_aids:
                meta = self._pending_handoff_meta.pop(aid, None)
                if isinstance(meta, dict):
                    meta_by_aid[aid] = meta
            msg_id = str((msg or {}).get("id") or "").strip()
            outcome = f"sent to #{slug} (msg_id={msg_id})" if msg_id else f"sent to #{slug}"
            ts = (msg or {}).get("time")
            resolved_ts = float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else float(self.clock())
            for aid in matched_aids:
                meta = meta_by_aid.get(aid) or {}
                sent_excerpt = str((msg or {}).get("text") or "").strip() or None
                clean_outline = (
                    _clean_board_text(meta.get("result_summary"), 200)
                    if meta.get("result_summary")
                    else (_clean_board_text(sent_excerpt, 200) if sent_excerpt else None)
                )
                self.experience.update_action_outcome(
                    action_id=aid,
                    status="completed",
                    outcome=outcome,
                    outline=clean_outline or None,
                    updated_by_chat=room_chat,
                    timestamp=float(ts) if isinstance(ts, (int, float)) else None,
                )
                self._emit_handoff_status_receipt(
                    aid,
                    status="delivered",
                    source_chat=meta.get("source_chat") or meta.get("origin_chat"),
                    resolved_at=resolved_ts,
                    msg_id=msg_id or None,
                    excerpt=sent_excerpt,
                    target_room=slug,
                    original_room=meta.get("room"),
                )
            return list(matched_aids)
        except Exception:
            return []

    def _find_departure_anchor_for_room(
        self,
        slug: str,
        *,
        task_id: str | None = None,
    ) -> tuple[dict | None, str]:
        """Look up a matching room-to-workspace departure anchor strictly for `slug`.

        Returns `(departure_anchor, fallback_result_summary)`.
        Zero cross-room contamination invariant: never returns an anchor belonging to a
        different room, so entering `#B` without a `#B` departure anchor never fabricates
        returning to `#B`."""
        target = slugify_room(slug) if slug else ""
        if not target:
            return None, ""

        def _extract_anchor(row: dict) -> dict | None:
            raw = row.get("departure_anchor")
            if isinstance(raw, dict):
                orig = slugify_room(str(raw.get("origin_room") or "")) if raw.get("origin_room") else ""
                if orig == target:
                    return dict(raw)
                return None
            origin_place = str(row.get("origin_place") or "").strip().lower()
            if origin_place == f"room:{target}":
                what = _clean_board_text(row.get("task_name") or row.get("what") or "", 160)
                if what:
                    return {
                        "origin_room": target,
                        "what": what,
                        "departed_at": float(row.get("created_at") or row.get("created") or 0.0),
                    }
            return None

        clean_tid = str(task_id or "").strip()
        if clean_tid:
            tb_row = self.task_board.get(clean_tid)
            if isinstance(tb_row, dict):
                origin_place = str(tb_row.get("origin_place") or "").strip().lower()
                raw_anchor = tb_row.get("departure_anchor")
                anchor_room = (
                    slugify_room(str(raw_anchor.get("origin_room") or ""))
                    if isinstance(raw_anchor, dict) and raw_anchor.get("origin_room")
                    else ""
                )
                if (anchor_room and anchor_room != target) or (
                    origin_place.startswith("room:") and origin_place != f"room:{target}"
                ):
                    return None, ""
                matched = _extract_anchor(tb_row)
                if matched is not None:
                    fb_summary = (
                        str(tb_row.get("result_summary") or "").strip()
                        if str(tb_row.get("audience") or "") in ("shared", f"room:{target}")
                        else ""
                    )
                    return matched, fb_summary

        best_anchor: dict | None = None
        best_ts = -1.0
        best_summary = ""
        for tb_row in self.task_board.list_rows(active_only=False):
            if tb_row.get("revoked"):
                continue
            if str(tb_row.get("audience") or "") != f"room:{target}":
                continue
            cand = _extract_anchor(tb_row)
            if cand is None:
                continue
            ts = float(cand.get("departed_at") or tb_row.get("updated_at") or tb_row.get("created_at") or 0.0)
            if ts >= best_ts:
                best_ts = ts
                best_anchor = cand
                best_summary = str(tb_row.get("result_summary") or "").strip()

        for row in (*self.intentions, *self._fired_intentions):
            if not isinstance(row, dict):
                continue
            raw_a = row.get("departure_anchor")
            cand = None
            if isinstance(raw_a, dict):
                orig = slugify_room(str(raw_a.get("origin_room") or "")) if raw_a.get("origin_room") else ""
                if orig == target:
                    cand = dict(raw_a)
            elif str(row.get("provenance") or "") == "shared_room":
                src_room = slugify_room(str(row.get("source_room") or "")) if row.get("source_room") else ""
                if src_room == target and str(row.get("what") or "").strip():
                    cand = {
                        "origin_room": target,
                        "what": _clean_board_text(row.get("what") or "", 160),
                        "departed_at": float(row.get("created") or 0.0),
                    }
            if cand is None:
                continue
            ts = float(cand.get("departed_at") or row.get("touched_at") or row.get("created") or 0.0)
            if ts >= best_ts:
                best_ts = ts
                best_anchor = cand

        return best_anchor, best_summary

    def commons_action(self, chat, request) -> dict:
        """Interact with the local multi-agent Commons space from any private or room chat:
        op='rooms' | 'read' | 'send' | 'react' | 'set_presence' | 'create_room' | 'files' | 'read_file' | 'write_file' | 'delete_file' | 'feeds' | 'feed_items' | 'feed_article'."""
        denied = self._deny_if_worker(chat, "commons")
        if denied is not None:
            return denied
        if self.commons_space is None:
            return {"error": "local Commons space is not attached"}
        session = self.sessions.get(chat)
        req = request if isinstance(request, dict) else {}
        op = str(req.get("op") or "rooms").strip().lower()
        denied_maint = self._deny_if_maintenance(chat, "commons", op=op)
        if denied_maint is not None:
            return denied_maint
        # The local Commons hub has no room. Room membership only scopes room actions.
        if self._chat_trust(chat) == "external":
            return {"error": "external shared rooms cannot access local Commons"}
        if op == "set_presence":
            return self.set_presence(chat, req)
        room = str(req.get("room") or self._commons_room_of(chat) or COMMONS_DEFAULT_ROOM).strip()
        place_obj = self.places.get("commons")
        presence = getattr(place_obj, "presence", None)
        src = f"presence/{presence}" if presence else None

        if op == "rooms":
            return {
                "rooms": self.commons_space.list_rooms(),
                "members": self.commons_space.members(),
                "files": self.commons_space.list_files(),
                "policy": self.commons_policy(),
            }
        if op == "read":
            try:
                res = self.commons_space.read_room(room, limit=int(req.get("limit") or 30))
            except ValueError as err:
                return {"error": str(err)}
            msgs = res.get("messages") or []
            if msgs and self._commons_room_of(chat) == room:
                max_seq = max(int(m.get("seq") or 0) for m in msgs)
                if max_seq > 0:
                    self._mark_commons_seen(chat, room, max_seq)
            return res
        if op == "files":
            return {"files": self.commons_space.list_files(str(req.get("prefix") or ""))}
        if op == "read_file":
            try:
                return {"ok": True, "file": self.commons_space.read_file(str(req.get("path") or ""))}
            except ValueError as err:
                return {"error": str(err)}
        if op == "feeds":
            feeds_list = self.commons_space.feeds.list()
            return {
                "feeds": feeds_list,
                "counts": {f["id"]: int(f.get("item_count") or 0) for f in feeds_list},
                "scope": "shared",
            }
        if op == "feed_items":
            fid = req.get("feed_id") or req.get("id")
            return {
                "items": self.commons_space.feeds.read_items(fid, limit=int(req.get("limit") or 20)),
                "scope": "shared",
            }
        if op == "feed_article":
            if req.get("url") is not None and str(req.get("url")).strip():
                return {
                    "ok": False,
                    "error": "arbitrary_url_forbidden",
                    "detail": "feed_article addresses persisted shared (feed_id, item_id) entries only; arbitrary url parameters are forbidden",
                }
            for forbidden_key in ("headers", "params", "query"):
                if req.get(forbidden_key) is not None:
                    return {
                        "ok": False,
                        "error": "custom_request_options_forbidden",
                        "detail": f"feed_article does not accept custom {forbidden_key!r}",
                    }
            raw_feed_scope = str(req.get("scope") or "").strip().lower()
            if raw_feed_scope and raw_feed_scope != "shared":
                return {
                    "ok": False,
                    "error": "invalid_feed_scope",
                    "detail": "commons feed_article strictly accesses shared Commons feeds only",
                }
            fid = str(req.get("feed_id") or req.get("id") or "").strip()
            iid = str(req.get("item_id") or "").strip()
            return self.commons_space.read_feed_article(
                fid,
                iid,
                max_chars=req.get("max_chars"),
                offset=req.get("offset"),
            )
        if op == "write_file":
            if session is not None and getattr(session, "_silent_only", False):
                return {"error": "this quiet review turn does not write shared files"}
            path_arg = str(req.get("path") or "").strip()
            if not path_arg:
                return {"error": "write_file requires a non-empty 'path'"}
            if "content" not in req or req.get("content") is None:
                if "text" in req and req.get("text") is not None:
                    return {
                        "error": (
                            "write_file requires 'content' (received 'text' instead); "
                            "pass content='...' to write a shared file"
                        )
                    }
                return {
                    "error": (
                        "write_file requires explicit 'content' parameter "
                        "(omitted content is refused to prevent accidental empty files)"
                    )
                }
            content = str(req["content"])
            try:
                append_flag = parse_bool_flag(req.get("append"), name="append", default=False)
            except ValueError as err:
                return {"error": str(err)}
            expected_sha = req.get("expected_sha")
            if expected_sha is not None and not isinstance(expected_sha, str):
                return {"error": "expected_sha must be a string"}
            denied = self._gate_commons_action(
                chat,
                op="write_file",
                target=path_arg,
                summary=f"Write shared file {path_arg} in Commons",
                detail=content[:300],
            )
            if denied:
                return {"error": denied}
            try:
                row = self.commons_space.write_file(
                    path_arg,
                    content,
                    sender_id=self.identity.id,
                    sender_name=self.identity.name,
                    append=append_flag,
                    expected_sha=expected_sha,
                    source=src,
                )
            except CommonsFileConflict as conflict:
                return conflict.to_dict()
            except ValueError as err:
                return {"error": str(err)}
            return {"ok": True, "file": row}
        if op == "delete_file":
            path_arg = str(req.get("path") or "").strip()
            if not path_arg:
                return {"error": "delete_file requires a non-empty 'path'"}
            if self.levels.get(chat) == "other" or self._is_shared_chat(chat):
                try:
                    existing = self.commons_space.read_file(path_arg)
                except ValueError as err:
                    return {"error": str(err)}
                author = str(existing.get("author") or "")
                if not author or author != self.identity.id:
                    owner_lbl = existing.get("author_name") or author or "someone else"
                    return {
                        "error": (
                            f"in a shared room you can only delete shared files you authored yourself "
                            f"({existing['path']!r} was authored by {owner_lbl})"
                        )
                    }
            denied = self._gate_commons_action(
                chat,
                op="delete_file",
                target=path_arg,
                summary=f"Delete shared file {path_arg} in Commons",
            )
            if denied:
                return {"error": denied}
            try:
                res = self.commons_space.delete_file(
                    path_arg,
                    sender_id=self.identity.id,
                    sender_name=self.identity.name,
                    source=src,
                )
            except ValueError as err:
                return {"error": str(err)}
            return {"ok": True, **res}
        if op == "create_room":
            if self.levels.get(chat) == "other":
                return {"error": "other participants cannot create rooms"}
            denied = self._gate_commons_action(
                chat,
                op="create_room",
                target=f"#{room}",
                summary=f"Create Commons room #{room}",
            )
            if denied:
                return {"error": denied}
            info = self.commons_space.ensure_room(room, str(req.get("title") or ""))
            return {"ok": True, "room": info}
        if op == "send":
            if session is not None and getattr(session, "_silent_only", False):
                return {"error": "this quiet review turn does not send messages"}
            text = str(req.get("text") or "").strip()
            if not text:
                return {"error": "commons send requires non-empty text"}
            slug = self.commons_space._resolve_room_slug(room)
            current_room = self._commons_room_of(chat)
            is_shared_caller = bool(
                current_room is not None
                or self._is_shared_chat(chat)
                or self.levels.get(chat) == "other"
            )
            if current_room is not None and current_room != slug:
                return {"error": f"a room window can only post in its own room (#{current_room}, not #{slug})"}
            if current_room is None and is_shared_caller:
                return {"error": "shared or non-owner conversations cannot send into a Commons room"}
            explicit_hid = req.get("handoff_id") or req.get("action_id")
            pre_gate_policy = self.commons_policy()
            denied = self._gate_commons_action(
                chat,
                op="send",
                target=f"#{slug}",
                summary=f"Post message in Commons #{slug}",
                detail=text,
                room_slug=slug,
                explicit_hid=explicit_hid,
            )
            if denied:
                return {"error": denied}
            owner_approved_handoff = pre_gate_policy in ("ask", "off")
            guard_ctx, guard_err = self._prepare_task_commons_send(
                req,
                slug,
                text,
                handoff_id=explicit_hid,
                claim_outbox=True,
            )
            if guard_err is not None:
                return guard_err
            assert guard_ctx is not None
            idem_key = guard_ctx.get("idempotency_key")
            if current_room == slug:
                force = bool(req.get("force"))
                already_committed = None
                if idem_key:
                    try:
                        already_committed = self.commons_space.find_by_idempotency_key(slug, idem_key)
                    except ValueError as err:
                        return {"error": str(err)}
                outreach_auto = False
                outreach_recip = False
                if already_committed is None:
                    stale = self._check_commons_freshness(chat, slug, force=force)
                    if stale is not None:
                        return stale
                    outreach_err, outreach_auto, outreach_recip = self._check_room_outreach_cooldown(
                        chat, slug, req, session, explicit_hid=explicit_hid
                    )
                    if outreach_err is not None:
                        return outreach_err
                try:
                    msg = self.commons_space.post_message(
                        slug,
                        text,
                        sender_id=self.identity.id,
                        sender_name=self.identity.name,
                        source=src,
                        reply_to=req.get("reply_to"),
                        idempotency_key=idem_key,
                        expected_seq=None if force else req.get("expected_seq"),
                    )
                except CommonsStaleConflict as conflict:
                    return conflict.to_dict()
                except ValueError as err:
                    return {"error": str(err)}
                self._commit_task_commons_send(guard_ctx, slug, msg)
                completed_handoffs = self._complete_pending_room_handoffs(
                    chat,
                    slug,
                    msg,
                    explicit_handoff_id=explicit_hid,
                )
                if msg.get("deduplicated"):
                    return {
                        "ok": True,
                        "deduplicated": True,
                        "message": msg,
                        **({"completed_handoffs": completed_handoffs} if completed_handoffs else {}),
                    }
                self._record_room_send_telemetry(
                    slug, is_autonomous=outreach_auto, is_reciprocating=outreach_recip
                )
                try:
                    self.experience.append(
                        chat=chat,
                        place=f"#{slug}",
                        trust="local_commons",
                        speaker="self",
                        speaker_role="self",
                        text=text,
                        source_id=str(msg.get("id") or "") or None,
                    )
                except Exception:
                    pass
                if session is not None:
                    msg_seq = int(msg.get("seq") or 0)
                    if msg_seq > 0:
                        session._turn_commons_seq = msg_seq
                        new_seen = max(int(getattr(session, "_last_seen_commons_seq", 0) or 0), msg_seq)
                        session._last_seen_commons_seq = new_seen
                        self._commons_seen_seq[chat] = max(int(self._commons_seen_seq.get(chat, 0) or 0), new_seen)
                return {
                    "ok": True,
                    "message": msg,
                    **({"completed_handoffs": completed_handoffs} if completed_handoffs else {}),
                }
            # Single-Voice Shared Room: workspace updates transition into the room so the agent
            # reads the latest room messages first and speaks in one continuous first-person voice.
            room_info = self.commons_space.ensure_room(slug)
            room_title = str(room_info.get("title") or slug.replace("-", " ").title())
            reply_to = str(req.get("reply_to") or "").strip() or None
            action_id = f"#handoff-{secrets.token_hex(3)}"
            stamped_at = float(self.clock())
            stamped_time = time.strftime("%H:%M:%S", time.localtime(stamped_at))
            departure_anchor, anchor_res_summary = self._find_departure_anchor_for_room(
                slug,
                task_id=guard_ctx.get("task_id"),
            )
            raw_res_summary = req.get("result_summary")
            if raw_res_summary is None and guard_ctx.get("task_id"):
                tb_for_handoff = self.task_board.get(guard_ctx["task_id"])
                if (
                    isinstance(tb_for_handoff, dict)
                    and str(tb_for_handoff.get("audience") or "") in ("shared", f"room:{slug}")
                    and tb_for_handoff.get("result_summary")
                ):
                    raw_res_summary = tb_for_handoff.get("result_summary")
            if raw_res_summary is None and anchor_res_summary:
                raw_res_summary = anchor_res_summary
            clean_res_summary = _clean_board_text(raw_res_summary, 240) if raw_res_summary is not None else ""
            handoff_data = {
                "room": slug,
                "chat": f"room:{slug}",
                "group_name": f"#{room_title}",
                "others": True,
                "addressed": True,
                "from_private_workspace": True,
                "origin_chat": chat,
                "source_chat": chat,
                "handoff_action_id": action_id,
                "text": text,
                "stamped_at": stamped_at,
                "stamped_time": stamped_time,
                **({"departure_anchor": departure_anchor} if departure_anchor else {}),
                **({"owner_approved": True} if owner_approved_handoff else {}),
                **({"result_summary": clean_res_summary} if clean_res_summary else {}),
                **({"reply_to": reply_to} if reply_to else {}),
                **({"idempotency_key": idem_key} if idem_key else {}),
                **({"task_id": guard_ctx["task_id"]} if guard_ctx.get("task_id") else {}),
                **({"expected_auth_rev": guard_ctx["expected_auth_rev"]} if guard_ctx.get("expected_auth_rev") is not None else {}),
                **({"step_seq": guard_ctx["step_seq"]} if guard_ctx.get("step_seq") is not None else {}),
            }
            room_chat, how = self._chat_of("commons", {"type": "room.handoff", "data": handoff_data})
            try:
                exp_place, exp_trust = self._experience_place_and_trust(chat)
                self.experience.record_self_action(
                    chat=chat,
                    place=exp_place,
                    trust=exp_trust,
                    origin="deliberate",
                    trigger=f"commons.send(#{slug})",
                    trigger_event={
                        "kind": "commons.send",
                        "place": exp_place,
                        "time": float(self.clock()),
                        "initiator": "own",
                        "channel_trust": "private_owner",
                        "provenance": "own",
                        "summary": f"commons.send(#{slug})",
                    },
                    trigger_initiator="own",
                    trigger_channel_trust="private_owner",
                    skill="commons",
                    tool_args={
                        "op": "send",
                        "room": slug,
                        **({"has_departure_anchor": True} if departure_anchor else {}),
                        **({"reply_to": reply_to} if reply_to else {}),
                        **({"task_id": guard_ctx["task_id"]} if guard_ctx.get("task_id") else {}),
                        **(
                            {"expected_auth_rev": guard_ctx["expected_auth_rev"]}
                            if guard_ctx.get("expected_auth_rev") is not None
                            else {}
                        ),
                        **({"step_seq": guard_ctx["step_seq"]} if guard_ctx.get("step_seq") is not None else {}),
                    },
                    action_summary=f"workspace -> #{slug}: {text[:120]}",
                    outline=clean_res_summary or _clean_board_text(text, 200),
                    status="queued",
                    queued_receipt="queued_for_room_seat",
                    outcome="",
                    action_id=action_id,
                )
                self._pending_room_handoffs.setdefault(room_chat, []).append(action_id)
                self._pending_handoff_meta[action_id] = {
                    "text": text,
                    "reply_to": reply_to,
                    "room": slug,
                    "source_chat": chat,
                    "stamped_at": stamped_at,
                    "stamped_time": stamped_time,
                    **({"departure_anchor": departure_anchor} if departure_anchor else {}),
                    **({"owner_approved": True} if owner_approved_handoff else {}),
                    **({"result_summary": clean_res_summary} if clean_res_summary else {}),
                    **({"idempotency_key": idem_key} if idem_key else {}),
                    **({"task_id": guard_ctx["task_id"]} if guard_ctx.get("task_id") else {}),
                    **({"expected_auth_rev": guard_ctx["expected_auth_rev"]} if guard_ctx.get("expected_auth_rev") is not None else {}),
                    **({"step_seq": guard_ctx["step_seq"]} if guard_ctx.get("step_seq") is not None else {}),
                }
            except Exception:
                pass
            rec_row = self.chats.record(
                room_chat,
                "event",
                quiet=True,
                kind="room.handoff",
                place="commons",
                data=handoff_data,
                addressed=True,
                own=True,
            )
            handoff_ev = {
                "seq": rec_row["seq"],
                "time": rec_row["time"],
                "kind": "room.handoff",
                "scope": "internal",
                "place": "commons",
                "data": handoff_data,
                "addressed": True,
                "own": True,
                "others": how.get("others"),
            }
            self.waiting.setdefault(room_chat, []).append(handoff_ev)
            self._persist()
            if not self.paused:
                self._route(room_chat, handoff_ev)
            return {
                "ok": True,
                "routed_to_room_seat": True,
                "action_id": action_id,
                "room": slug,
                "room_chat": room_chat,
                "status": "queued_for_room_seat",
                "delivery_status": "queued",
                "stamped_at": stamped_at,
                "stamped_time": stamped_time,
                **({"departure_anchor": departure_anchor} if departure_anchor else {}),
                **({"owner_approved": True} if owner_approved_handoff else {}),
                **({"result_summary": clean_res_summary} if clean_res_summary else {}),
                "message": (
                    f"Returning to #{slug} from personal workspace — your reply will be posted in #{slug} "
                    "after checking the latest room messages."
                    if departure_anchor
                    else f"Heading to #{slug} from personal workspace — your update will be shared in #{slug} "
                    "after checking the latest room messages."
                ),
            }
        if op == "react":
            if session is not None and getattr(session, "_silent_only", False):
                return {"error": "this quiet review turn does not react to messages"}
            slug = self.commons_space._resolve_room_slug(room)
            current_room = self._commons_room_of(chat)
            is_shared_caller = bool(
                current_room is not None
                or self._is_shared_chat(chat)
                or self.levels.get(chat) == "other"
            )
            if current_room is not None and current_room != slug:
                return {"error": f"a room window can only react in its own room (#{current_room}, not #{slug})"}
            if current_room is None:
                if is_shared_caller:
                    return {"error": "shared or non-owner conversations cannot react in a Commons room"}
                return {
                    "error": (
                        f"reactions in #{slug} can only be posted while inside #{slug}; "
                        f"use commons(op='send', room={slug!r}, text=...) to share an update in #{slug}"
                    )
                }
            tok = str(req.get("reaction") or "").strip()
            denied = self._gate_commons_action(
                chat,
                op="react",
                target=f"#{slug}",
                summary=f"React {tok} in Commons #{slug}",
            )
            if denied:
                return {"error": denied}
            try:
                rec = self.commons_space.set_reaction(
                    slug,
                    tok,
                    message_id=req.get("message_id"),
                    target_seq=req.get("target_seq"),
                    active=req.get("active", True),
                    expected_reaction_rev=req.get("expected_reaction_rev"),
                    sender_id=self.identity.id,
                    sender_name=self.identity.name,
                    source=src,
                )
            except ValueError as err:
                return {"error": str(err)}
            return {"ok": True, "reaction": rec}
        return {
            "error": (
                f"unknown commons op {op!r} (expected rooms, read, send, react, set_presence, create_room, "
                "files, read_file, write_file, delete_file, feeds, feed_items, feed_article)"
            )
        }

    def feeds_action(self, chat, request) -> dict:
        """Manage zero-domain-prior world subscriptions:
        op='list' | 'subscribe' | 'unsubscribe' | 'read' | 'read_article' | 'poll',
        scope='all' | 'shared' | 'personal'."""
        denied = self._deny_if_worker(chat, "feeds")
        if denied is not None:
            return denied
        req = request if isinstance(request, dict) else {}
        op = str(req.get("op") or "list").strip().lower()
        denied_maint = self._deny_if_maintenance(chat, "feeds", op=op)
        if denied_maint is not None:
            return denied_maint
        raw_scope = str(req.get("scope") or "").strip().lower()
        if raw_scope not in ("", "all", "shared", "personal"):
            return {"error": f"unknown feeds scope {raw_scope!r} (expected all, shared, or personal)"}
        shared_watch = self.commons_space.feeds if self.commons_space is not None else None

        if op == "list":
            scope = raw_scope or "all"
            shared_feeds = shared_watch.list() if shared_watch is not None else []
            personal_feeds = self.feeds.list()
            if scope == "shared":
                feeds_list = shared_feeds
            elif scope == "personal":
                feeds_list = personal_feeds
            else:
                feeds_list = shared_feeds + personal_feeds
            return {
                "scope": scope,
                "feeds": feeds_list,
                "counts": {f["id"]: int(f.get("item_count") or 0) for f in feeds_list},
                "scope_counts": {
                    "shared": len(shared_feeds),
                    "personal": len(personal_feeds),
                },
            }
        if op == "read":
            scope = raw_scope or "all"
            fid = req.get("id")
            lim = max(1, int(req.get("limit") or 20))
            if scope == "shared":
                items = shared_watch.read_items(fid, limit=lim) if shared_watch is not None else []
            elif scope == "personal":
                items = self.feeds.read_items(fid, limit=lim)
            else:
                items = (shared_watch.read_items(fid, limit=lim) if shared_watch is not None else []) + (
                    self.feeds.read_items(fid, limit=lim)
                )
                items.sort(key=lambda r: -float(r.get("seen_at") or 0.0))
                items = items[:lim]
            return {"scope": scope, "items": items}
        if self.levels.get(chat) == "other" or self._is_shared_chat(chat):
            return {"error": "other participants cannot modify your feed subscriptions"}
        if op == "read_article":
            if req.get("url") is not None and str(req.get("url")).strip():
                return {
                    "ok": False,
                    "error": "arbitrary_url_forbidden",
                    "detail": "read_article addresses persisted (feed_id, item_id) entries only; arbitrary url parameters are forbidden",
                }
            for forbidden_key in ("headers", "params", "query"):
                if req.get(forbidden_key) is not None:
                    return {
                        "ok": False,
                        "error": "custom_request_options_forbidden",
                        "detail": f"read_article does not accept custom {forbidden_key!r}",
                    }
            scope = raw_scope or "all"
            fid = str(req.get("feed_id") or req.get("id") or "").strip()
            iid = str(req.get("item_id") or "").strip()
            if not fid or not iid:
                return {
                    "ok": False,
                    "error": "missing_item_reference",
                    "detail": "feed_id (or id) and item_id are required",
                }
            if scope == "shared":
                if shared_watch is None:
                    return {"ok": False, "error": "local Commons space is not attached"}
                return shared_watch.read_article(
                    fid,
                    iid,
                    max_chars=req.get("max_chars"),
                    offset=req.get("offset"),
                )
            if scope == "personal":
                return self.feeds.read_article(
                    fid,
                    iid,
                    max_chars=req.get("max_chars"),
                    offset=req.get("offset"),
                )
            # scope == "all": search `self.feeds` first, then `self.commons_space.feeds`
            if self.feeds.has_item(fid, iid) or shared_watch is None:
                return self.feeds.read_article(
                    fid,
                    iid,
                    max_chars=req.get("max_chars"),
                    offset=req.get("offset"),
                )
            if shared_watch.has_item(fid, iid):
                return shared_watch.read_article(
                    fid,
                    iid,
                    max_chars=req.get("max_chars"),
                    offset=req.get("offset"),
                )
            return self.feeds.read_article(
                fid,
                iid,
                max_chars=req.get("max_chars"),
                offset=req.get("offset"),
            )
        if op == "subscribe":
            scope = raw_scope or "personal"
            if scope not in ("personal", "shared"):
                return {"error": "subscribe requires scope 'personal' or 'shared'"}
            if scope == "shared":
                if shared_watch is None:
                    return {"error": "local Commons space is not attached"}
                target_watch = shared_watch
            else:
                target_watch = self.feeds
            added_by = str(req.get("added_by") or self.identity.name or self.identity.id).strip()[:80]
            try:
                res = target_watch.subscribe(
                    str(req.get("url") or ""),
                    title=str(req.get("title") or ""),
                    interval_seconds=req.get("interval_seconds"),
                    seed_existing=bool(req.get("seed_existing", True)),
                    added_by=added_by,
                )
            except ValueError as err:
                return {"error": str(err)}
            return {**res, "scope": scope}
        if op == "unsubscribe":
            target_id = str(req.get("id") or req.get("url") or "")
            if raw_scope == "shared":
                if shared_watch is None:
                    return {"error": "local Commons space is not attached"}
                try:
                    return {**shared_watch.unsubscribe(target_id), "scope": "shared"}
                except ValueError as err:
                    return {"error": str(err)}
            if raw_scope == "personal":
                try:
                    return {**self.feeds.unsubscribe(target_id), "scope": "personal"}
                except ValueError as err:
                    return {"error": str(err)}
            try:
                return {**self.feeds.unsubscribe(target_id), "scope": "personal"}
            except ValueError as personal_err:
                if shared_watch is not None:
                    try:
                        return {**shared_watch.unsubscribe(target_id), "scope": "shared"}
                    except ValueError:
                        pass
                return {"error": str(personal_err)}
        if op == "poll":
            fid = req.get("id")
            emit = bool(req.get("emit", False))
            if raw_scope == "shared":
                if shared_watch is None or self.commons_space is None:
                    return {"error": "local Commons space is not attached"}
                deltas = shared_watch.poll(fid, force=True)
                if deltas and emit:
                    self.commons_space.emit_feed_deltas(deltas)
                return {"scope": "shared", "new_items": deltas, "count": len(deltas)}
            if raw_scope == "personal":
                deltas = self.feeds.poll(fid, force=True)
                if deltas and emit:
                    self.inbox.put(("feed_items", deltas))
                return {"scope": "personal", "new_items": deltas, "count": len(deltas)}
            personal_deltas = self.feeds.poll(fid, force=True)
            if personal_deltas and emit:
                self.inbox.put(("feed_items", personal_deltas))
            shared_deltas = shared_watch.poll(fid, force=True) if shared_watch is not None else []
            if shared_deltas and emit and self.commons_space is not None:
                self.commons_space.emit_feed_deltas(shared_deltas)
            deltas = shared_deltas + personal_deltas
            return {"scope": raw_scope or "all", "new_items": deltas, "count": len(deltas)}
        return {"error": f"unknown feeds op {op!r} (expected list, subscribe, unsubscribe, read, read_article, poll)"}

    def showcase_action(self, chat, request) -> dict:
        """Manage passive private-space Showcase works (never spams chat):
        op='list' | 'publish' | 'read' | 'remove'."""
        denied = self._deny_if_worker(chat, "showcase")
        if denied is not None:
            return denied
        req = request if isinstance(request, dict) else {}
        op = str(req.get("op") or "list").strip().lower()
        denied_maint = self._deny_if_maintenance(chat, "showcase", op=op)
        if denied_maint is not None:
            return denied_maint
        if op == "list":
            return {"items": self.showcase_store.list()}
        if op == "read":
            try:
                return {"item": self.showcase_store.read_item(str(req.get("id") or ""))}
            except ValueError as err:
                return {"error": str(err)}
        if self.levels.get(chat) == "other":
            return {"error": "other participants cannot publish to or modify your showcase"}
        if op == "publish":
            try:
                item = self.showcase_store.publish(
                    title=str(req.get("title") or ""),
                    summary=str(req.get("summary") or ""),
                    content=req.get("content"),
                    path=req.get("path"),
                    name=req.get("name"),
                    item_id=req.get("id"),
                    tags=req.get("tags") if isinstance(req.get("tags"), list) else None,
                )
            except ValueError as err:
                return {"error": str(err)}
            self.chats.record(chat, "showcase", quiet=True, op="publish", id=item["id"], title=item["title"], kind=item["kind"])
            return {"ok": True, "item": item}
        if op == "remove":
            try:
                res = self.showcase_store.remove(str(req.get("id") or ""))
            except ValueError as err:
                return {"error": str(err)}
            self.chats.record(chat, "showcase", quiet=True, op="remove", id=res["removed"])
            return {"ok": True, **res}
        return {"error": f"unknown showcase op {op!r} (expected list, publish, read, remove)"}

    _DEPARTURE_AWAY_PRESENCE = "外出中"

    def _is_departed(self, chat: str) -> bool:
        with self._lock:
            return chat in self._departures

    def _is_background_worker_chat(self, chat: str) -> bool:
        """True for isolated background workers (`worker=True`) and agent-spawned
        isolated worktree sub-windows that run independently in the background."""
        if self._is_worker_chat(chat):
            return True
        try:
            meta = self.chats.meta(chat)
        except Exception:
            return False
        if not isinstance(meta, dict):
            return False
        return bool(
            meta.get("created_by") == "agent"
            and (meta.get("isolation") == "worktree" or bool((meta.get("copy") or {}).get("folder")))
        )

    def _chat_has_active_or_queued_work(self, chat: str) -> bool:
        with self._ready:
            return bool(chat in self.busy or chat in self.current or self.queues.get(chat))

    @staticmethod
    def _normalize_wait_chats(raw) -> list[str]:
        if not raw:
            return []
        if isinstance(raw, str):
            val = raw.strip()
            return [val] if val else []
        if isinstance(raw, (list, tuple, set)):
            out: list[str] = []
            for item in raw:
                val = str(item or "").strip()
                if val and val not in out:
                    out.append(val)
            return out
        return []

    @classmethod
    def _merge_wait_for_chat(cls, existing, incoming):
        merged = cls._normalize_wait_chats(existing)
        for item in cls._normalize_wait_chats(incoming):
            if item not in merged:
                merged.append(item)
        if not merged:
            return None
        return merged[0] if len(merged) == 1 else merged

    def _set_commons_room_away_presence(self, origin_chat: str, *, away: bool) -> str | None:
        """Set or clear coarse L4-safe room-level '外出中' presence on `origin_chat`'s
        Commons room without ever leaking private destination, path, or task details."""
        slug = self._commons_room_of(origin_chat)
        if not slug or self.commons_space is None:
            return None
        place_obj = self.places.get("commons")
        pres_id = getattr(place_obj, "presence", None)
        src = f"presence/{pres_id}" if pres_id else None
        if away:
            prev_text: str | None = None
            try:
                cur_members = self.commons_space.members(room=slug)
                me = next((m for m in cur_members if str(m.get("id") or "") == self.identity.id), None)
                if me is not None:
                    prev_text = str(me.get("presence") or "")
            except Exception:
                prev_text = None
            try:
                self.commons_space.set_room_presence(
                    slug,
                    self.identity.id,
                    self.identity.name,
                    self._DEPARTURE_AWAY_PRESENCE,
                    source=src,
                )
            except Exception:
                pass
            return prev_text
        try:
            self.commons_space.set_room_presence(
                slug,
                self.identity.id,
                self.identity.name,
                None,
                source=src,
            )
        except Exception:
            pass
        return None

    def _register_departure(self, origin_chat: str, target_chat: str, *, reason: str = "step_over") -> bool:
        """Register an explicit cross-place departure `origin_chat -> target_chat`.

        Preserves direct hop chains (`A -> B` and `B -> C`; NEVER rewrites `A` to point to `C`).
        No global lock, no place-name hardcoding, strict L4 room-level '外出中' presence only.
        """
        origin = str(origin_chat or "").strip()
        target = str(target_chat or "").strip()
        if not origin or not target or origin == target:
            return False
        if origin not in self.chats.ids():
            return False
        if self._is_background_worker_chat(origin) or self._is_background_worker_chat(target):
            return False
        try:
            if self.chats.meta(origin).get("archived"):
                return False
        except Exception:
            pass
        with self._lock:
            existing = self._departures.get(origin)
            already_away = existing is not None
            prev_presence = existing.get("prev_presence") if existing is not None else None
            has_deferred = bool(existing.get("has_deferred_events")) if existing is not None else False
            self._departures[origin] = {
                "target_chat": target,
                "reason": str(reason or "step_over"),
                "departed_at": float(self.clock()),
                "has_deferred_events": has_deferred,
                "prev_presence": prev_presence,
            }
        if not already_away:
            saved_prev = self._set_commons_room_away_presence(origin, away=True)
            with self._lock:
                entry = self._departures.get(origin)
                if entry is not None and entry.get("prev_presence") is None:
                    entry["prev_presence"] = saved_prev
        return True

    def _unregister_departure(self, origin_chat: str) -> dict | None:
        """Clear any room-level '外出中' presence and remove `origin_chat` from `_departures`."""
        origin = str(origin_chat or "").strip()
        with self._lock:
            cur = self._departures.get(origin)
            if cur is None:
                return None
            dep_ts = cur.get("departed_at")
        self._set_commons_room_away_presence(origin, away=False)
        with self._lock:
            cur_after = self._departures.get(origin)
            if cur_after is not None and cur_after.get("departed_at") == dep_ts:
                return self._departures.pop(origin, None)
            return None

    def _settle_departures_for(self, finished_chat: str) -> None:
        """Unconditionally unwind departures targeting `finished_chat` step by step."""
        self._settle_departures_recursive(finished_chat, set())

    def _settle_departures_recursive(self, finished_chat: str, visited: set[str]) -> None:
        if not finished_chat or finished_chat in visited:
            return
        visited.add(finished_chat)
        with self._lock:
            if finished_chat in self._departures:
                # `finished_chat` just departed downstream (e.g. B -> C); keep upstream A suspended.
                return
            upstream = [
                (origin, dict(info))
                for origin, info in list(self._departures.items())
                if info.get("target_chat") == finished_chat
            ]
        for origin, info in upstream:
            self._unregister_departure(origin)
            if self._chat_has_active_or_queued_work(origin):
                # `origin` already has a queued/running return job; upstream grand_origin waits for it.
                continue
            waiting_rows = list(self.waiting.get(origin) or ())
            if info.get("has_deferred_events") and waiting_rows and not self.closing.is_set() and not self.paused:
                self.inbox.put(("route_waiting", origin))
                continue
            # Completely idle: cascade upstream so grand_origin never dangles.
            self._settle_departures_recursive(origin, visited)
