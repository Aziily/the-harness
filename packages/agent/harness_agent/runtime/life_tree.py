"""Behavior Tree evolution/introspection, rollback, state snapshot, quiet review, and self-update hooks for Life."""

from __future__ import annotations

import copy
from datetime import date as Date, datetime, timezone
import fnmatch
import json
from pathlib import Path
import re
import threading
import traceback

from harness_agent.memory.state import read, save
from harness_agent.places import places as places_module
from harness_agent.places.chats import MAIN, MAINTENANCE
from harness_agent.tree.reactions import (
    FACTS,
    SEED_NODE_NAMES,
    ModulatedTreeDispatcher,
    TickResult,
    is_executable_skill_row,
)


def _dispatcher_of(obj_or_tree) -> ModulatedTreeDispatcher | None:
    """Resolve or bind the `ModulatedTreeDispatcher` for a `Life`, `_LifeTreeMixin`, or `Tree`."""
    tree = getattr(obj_or_tree, "tree", obj_or_tree)
    if tree is None:
        return None
    disp = getattr(tree, "dispatcher", None)
    if isinstance(disp, ModulatedTreeDispatcher):
        return disp
    if hasattr(tree, "next_flip_time") and hasattr(tree, "dynamics"):
        return ModulatedTreeDispatcher(tree)
    return None


def _node_source(node: dict) -> str:
    """Resolve snapshot labels without changing stored nodes or inferring authorship from chat."""
    source = node.get("source")
    if isinstance(source, str) and source.strip():
        return source
    if node.get("name") in SEED_NODE_NAMES:
        return "builtin"
    origin = node.get("origin")
    author = origin.get("by") if isinstance(origin, dict) else None
    if author == "owner":
        return "owner"
    return "learned" if author == "agent" else "custom"


class _LifeTreeMixin:
    """Behavior Tree evolution, memory echo, consolidation rollback, state snapshot, and quiet review."""

    def _auto_upgrade_tree_on_boot(self) -> None:
        """Automatically apply lossless tree migration at startup when eligible (zero manual CLI chore)."""
        try:
            from harness_agent.tree.migration import auto_upgrade_if_eligible

            self._boot_upgrade_report = auto_upgrade_if_eligible(self.identity)
        except Exception:
            self._boot_upgrade_report = None

    def _record_precursor(self, node_name: str, event_kind: str, chat: str, now: float) -> None:
        """Record a recent non-wake precursor node firing for causal credit propagation."""
        clean_node = str(node_name or "").strip()
        if not clean_node:
            return
        # Posture/silence leaves (`body` / `nothing`) change nothing outside: they cannot cause a
        # later wake, so they never enter the causal chain (no credit, no blame by association).
        dyn = getattr(getattr(self, "tree", None), "dynamics", None)
        if clean_node in (getattr(dyn, "passive_nodes", None) or ()):
            return
        buf = getattr(self, "_recent_precursors", None)
        if not isinstance(buf, list):
            buf = []
            self._recent_precursors = buf
        buf.append((clean_node, str(event_kind or ""), float(now), str(chat or MAIN)))
        if len(buf) > 24:
            del buf[:-24]

    def _recent_precursors_for(self, chat: str, now: float, *, window: float = 1800.0) -> list[str]:
        """Return recent causal precursor node names (most recent first) within `window` seconds."""
        buf = getattr(self, "_recent_precursors", None)
        if not isinstance(buf, list) or not buf:
            return []
        cutoff = float(now) - max(1.0, float(window))
        out: list[str] = []
        for nname, _ek, ts, c in reversed(buf):
            if ts < cutoff:
                continue
            if c not in (chat, MAIN) and chat != MAIN:
                continue
            if nname not in out:
                out.append(nname)
                if len(out) >= 6:
                    break
        return out

    def _build_drive_loops(
        self,
        *,
        now: float,
        last_act: float,
        has_pending_work: bool,
    ) -> tuple[int, list[dict]]:
        """Build objective open loops for continuous cognitive dynamics & analytic flip-clock crossings."""
        unread_world_changes = 0
        oldest_pending_ts: float | None = None
        world = getattr(self, "world", None)
        if world is not None:
            try:
                pending_world = world.pending_for(self.identity.id)
                unread_world_changes = len(pending_world)
                for pev in pending_world:
                    pts = pev.get("time") if isinstance(pev, dict) else None
                    if isinstance(pts, (int, float)) and pts > 0:
                        if oldest_pending_ts is None or float(pts) < oldest_pending_ts:
                            oldest_pending_ts = float(pts)
            except Exception:
                unread_world_changes = 0
        loops: list[dict] = []
        try:
            for item in self.intentions.all() if hasattr(self, "intentions") else ():
                if not isinstance(item, dict):
                    continue
                st = str(item.get("status") or "").strip().lower()
                if st not in ("active", "incubating"):
                    continue
                created = float(item.get("created") or item.get("touched_at") or last_act or now)
                itags = {"world", "explore", "probe"}
                for k in ("kind", "place"):
                    v = str(item.get(k) or "").strip().lower()
                    if v:
                        itags.add(v)
                loops.append({
                    "id": str(item.get("id") or ""),
                    "status": st,
                    "created_at": created,
                    "salience": 0.45 if st == "active" else 0.28,
                    "tau_seconds": 3600.0,
                    "tags": sorted(itags),
                })
        except Exception:
            pass
        if unread_world_changes > 0:
            loops.append({
                "id": "world_unread_changes",
                "status": "active",
                "created_at": oldest_pending_ts if oldest_pending_ts is not None else max(0.0, now - 60.0),
                "salience": round(min(0.65, 0.28 + 0.10 * unread_world_changes), 4),
                "tau_seconds": 240.0,
                "tags": ["world", "explore", "probe", "novelty"],
            })
        if not has_pending_work:
            loops.append({
                "id": "ambient_quiet_tension",
                "status": "incubating",
                "created_at": float(last_act),
                "salience": 0.42,
                "tau_seconds": 600.0,
                "tags": ["idle", "body", "rest", "world", "explore"],
            })
        return unread_world_changes, loops

    @property
    def modulated_dispatcher(self) -> ModulatedTreeDispatcher | None:
        """Return the `ModulatedTreeDispatcher` bound to `self.tree`."""
        return _dispatcher_of(getattr(self, "tree", None))

    def dispatch_modulated(
        self,
        chat: str = MAIN,
        event: dict | None = None,
        *,
        view: dict | None = None,
        now: float | None = None,
    ) -> TickResult:
        """Dispatch an event or situational Blackboard view through `ModulatedTreeDispatcher`
        and forward matched control leaves to `self._answer` once (zero double `record_wake`)."""
        disp = _dispatcher_of(getattr(self, "tree", None))
        if disp is None:
            return TickResult()
        if view is not None:
            eff_view = {**view, **({"event": event} if event is not None else {}), **({"now": float(now)} if now is not None else {})}
        elif callable(getattr(self, "_view", None)):
            eff_view = self._view(event, chat=chat, **({"now": float(now)} if now is not None else {}))
        else:
            ts = float(now) if now is not None else (float(self.clock()) if callable(getattr(self, "clock", None)) else 0.0)
            eff_view = {"event": event, "facts": {}, "now": ts}
        res = disp.dispatch(eff_view, judge_event=(eff_view.get("event") is not None), record_use=True)
        answer_fn = getattr(self, "_answer", None)
        if callable(answer_fn):
            for taken in res.taken:
                path = taken.get("path") or ()
                if len(path) >= 2 and path[1] == "self_maintenance":
                    continue
                answer_fn(chat, taken, eff_view.get("event"), view=eff_view)
                break
        return res

    def _tick_drive_flip(self, sit_view: dict, *, now: float) -> None:
        """Analytic flip-clock evaluation for every modulated competition selector (`paced_own`,
        `cognitive_branches`, or any grown one): zero polling timers — dispatches `world.idle` ONLY
        when an enabled competition child crosses all `(refractory, gamma(t), drive_gte)` gates
        or at `next_flip_time`."""
        if getattr(self, "busy", None) or getattr(self, "asleep_since", None) or getattr(self, "paused", False):
            return
        disp = _dispatcher_of(getattr(self, "tree", None))
        if disp is None:
            return
        disp.tick_drive_flip(self, sit_view, now=now, default_chat=MAIN)

    # ── Zero-polling loop wake clock ──
    #
    # `Life._loop()` sleeps until the earliest instant at which some piece of state can change
    # by the passage of time alone. Everything else (a new event, a settled turn, a tool call that
    # adds an intention or edits the tree) arrives through the inbox and makes the loop re-plan.

    # Probe offsets (seconds) for the situation-condition clock; a change between two adjacent
    # probes is bisected down to `_SITUATION_CLOCK_RESOLUTION`.
    _SITUATION_CLOCK_PROBES = (1.0, 10.0, 60.0, 600.0, 3600.0, 14400.0, 43200.0, 86400.0)
    # Asleep on budget, the loop re-reads the budget this often: a raise written by another
    # process (`the-harness usage --raise-today`) or a clock that slept with the machine has no
    # in-process write to hear. Awake, nothing is re-read on a timer.
    _BUDGET_SLEEP_RECHECK_SECONDS = 60.0
    _SITUATION_CLOCK_RESOLUTION = 0.05

    def _loop_look(self) -> None:
        """One look at time: settle wakes already answered or past deadline, then `_tick`."""
        self._loop_external_pending.clear()
        if self._has_due_settlement(self.clock()):
            self._settle_due_now()
        self._tick()

    def _watch_external_writes(self) -> None:
        """Hear this identity's settings writes and spending charges made elsewhere in the
        process (a settings page, a turn's model call): each one queues a single look."""
        if getattr(self, "_external_watchers", None):
            return
        import weakref

        from harness.sdk import spending
        from harness_agent.memory import state as state_module

        me = weakref.ref(self)
        home = Path(self.identity.directory).resolve()
        targets = {home, (home / "usage").resolve()}

        def heard(directory, unsubscribe):
            life = me()
            if life is None or life.closing.is_set():
                unsubscribe()
                return
            try:
                if Path(directory).resolve() in targets:
                    life._external_look()
            except Exception:
                pass

        def on_settings(directory):
            heard(directory, lambda: state_module.remove_settings_listener(on_settings))

        def on_charge(directory):
            heard(directory, lambda: spending.remove_charge_listener(on_charge))

        state_module.add_settings_listener(on_settings)
        spending.add_charge_listener(on_charge)
        self._external_watchers = (on_settings, on_charge)

    def _external_look(self) -> None:
        """One coalesced look after state changed outside the loop (budget, modes, spending)."""
        if self.closing.is_set() or self._loop_external_pending.is_set():
            return
        self._loop_external_pending.set()
        self.inbox.put(("tick",))

    def _plan_loop_wake(self) -> float | None:
        self._watch_external_writes()
        try:
            planned = self._next_loop_wake_time(self.clock())
        except Exception:
            traceback.print_exc()
            planned = None
        self._loop_planned_wake = planned
        return planned

    def _rearm_loop(self) -> None:
        """Re-plan the sleeping loop after state changed off the loop thread (a tool call that
        added an intention or a calendar block, edited the tree, a wake queued for settlement, a
        world event from another actor). One pending signal covers a burst."""
        if self.closing.is_set() or threading.get_ident() == self._loop_thread_ident:
            return
        if self._loop_rearm_pending.is_set():
            return
        self._loop_rearm_pending.set()
        self.inbox.put(("rearm",))

    def _rearming(self, fn):
        def call(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            finally:
                self._rearm_loop()
        return call

    def _settle_due_now(self) -> None:
        """Settle queued wakes whose consequence already arrived instead of waiting for their deadline.
        Paused or asleep on budget, nothing runs on its own (settling may ask the model)."""
        if getattr(self, "paused", False) or getattr(self, "asleep_since", None):
            return
        settle = getattr(getattr(self, "maintenance", None), "settle_due_wakes", None)
        if callable(settle):
            settle(now=self.clock())

    def _next_loop_wake_time(self, now: float) -> float | None:
        """Earliest strictly-future instant any time-driven clock comes due, or `None`."""
        due = [t for t in self._loop_wake_clocks(now).values() if t is not None and t > now]
        return min(due) if due else None

    @staticmethod
    def _extract_retry_after_seconds(error: BaseException | str | None) -> float | None:
        """Extract an explicit provider retry/reset interval (seconds) when present."""
        if isinstance(error, BaseException):
            raw_attr = getattr(error, "retry_after", None)
            if isinstance(raw_attr, (int, float)) and float(raw_attr) > 0.0:
                return float(raw_attr)
        text = str(error or "")
        if not text:
            return None
        m = re.search(r"retry[-_ ]?after\s*[:=]\s*(\d+(?:\.\d+)?)", text, re.IGNORECASE)
        if m:
            val = float(m.group(1))
            return val if val > 0.0 else None
        m = re.search(
            r"(?:try again|retry|wait|reset)\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*(s|sec|secs|seconds|m|min|mins|minutes|h|hr|hrs|hours)\b",
            text,
            re.IGNORECASE,
        )
        if m:
            val = float(m.group(1))
            unit = m.group(2).lower()
            mult = 3600.0 if unit.startswith("h") else (60.0 if unit.startswith("m") else 1.0)
            return val * mult if val > 0.0 else None
        return None

    def _budget_snapshot(
        self,
        now: float | None = None,
        *,
        settings: dict | None = None,
        read_only: bool = False,
    ) -> dict:
        """Compute pure objective budget & pacing telemetry in a single account read so the
        Behavior Tree can govern pacing directly from Blackboard measurements."""
        empty = {
            "pace_ok": True,
            "daily_budget": 0.0,
            "own_left_usd": None,
            "own_budget_ratio": None,
            "own_spent_1h_usd": 0.0,
            "own_hourly_allowance_usd": None,
            "own_calls_1h": 0,
            "own_hourly_calls_allowance": None,
        }
        budget_ok = self.identity.budget_available() if read_only else self._budget_available()
        try:
            if settings is not None or read_only:
                from harness.sdk import spending
                if settings is None:
                    settings = self.identity.settings()
                account = spending.Account(self.identity.directory / "usage")
                account.set_limits(
                    settings.get("daily_budget", spending.DAILY_BUDGET),
                    settings.get("daily_calls", spending.DAILY_CALLS),
                    settings.get("reserve", 0.0),
                    persist=not read_only,
                )
            else:
                account = self.identity.account()
            spent = account.day()
        except (ValueError, OSError):
            return empty
        t = self.clock() if now is None else float(now)
        midnight = datetime.combine(Date.fromtimestamp(t), datetime.min.time()).timestamp() + 86400
        hours_left = max(1.0, (midnight - t) / 3600.0)
        pace_ok = True
        daily_budget = float(spent.get("daily_budget") or 0.0) if budget_ok else 0.0
        own_left: float | None = None
        ratio: float | None = None
        own_hourly_allowance: float | None = None
        own_hourly_calls_allowance: float | None = None
        calls_cache = account.calls()
        cutoff_1h = t - 3600
        own_rows_1h = [
            row for row in calls_cache
            if row.get("time", 0) >= cutoff_1h and (row.get("source") or {}).get("whose") == "own"
        ]
        own_calls_1h = len(own_rows_1h)
        own_unpriced_calls_1h = sum(1 for row in own_rows_1h if not row.get("priced"))
        own_spent_1h = round(sum(float(row.get("cost_usd") or 0) for row in own_rows_1h), 6)
        if budget_ok and daily_budget > 0:
            left = daily_budget - float(spent.get("reserve") or 0.0) - float(spent.get("cost_usd") or 0.0)
            own_left = round(max(0.0, left), 6)
            ratio = round(own_left / daily_budget, 4)
            own_hourly_allowance = round(max(0.0, left) / hours_left, 6)
            if left <= 0 or own_spent_1h >= own_hourly_allowance:
                pace_ok = False
        daily_calls = int(spent.get("daily_calls") or 0)
        if daily_calls > 0:
            calls_left = daily_calls - int(spent.get("unpriced_calls") or 0)
            own_hourly_calls_allowance = round(max(0.0, calls_left / hours_left), 4)
            if calls_left <= 0:
                pace_ok = False
            else:
                calls_pace = max(1.0, calls_left / hours_left)
                if own_unpriced_calls_1h >= calls_pace:
                    pace_ok = False
        if not read_only:
            self._sync_dynamics_capacity(
                t,
                spent,
                calls_cache,
                daily_budget=daily_budget,
                daily_calls=daily_calls,
                seconds_left_today=max(3600.0, midnight - t),
            )
        return {
            "pace_ok": pace_ok,
            "daily_budget": daily_budget,
            "own_left_usd": own_left,
            "own_budget_ratio": ratio,
            "own_spent_1h_usd": own_spent_1h,
            "own_hourly_allowance_usd": own_hourly_allowance,
            "own_calls_1h": own_calls_1h,
            "own_hourly_calls_allowance": own_hourly_calls_allowance,
        }

    def _sync_dynamics_capacity(
        self,
        now: float,
        spent: dict,
        calls_cache: list,
        *,
        daily_budget: float,
        daily_calls: int,
        seconds_left_today: float,
    ) -> None:
        dynamics = getattr(getattr(self, "tree", None), "dynamics", None)
        sync_fn = getattr(dynamics, "sync_capacity", None)
        if not callable(sync_fn):
            return
        recent_costs = [
            float(row.get("cost_usd") or 0.0)
            for row in calls_cache
            if row.get("priced") and float(row.get("cost_usd") or 0.0) > 0.0
        ]
        recent_turns = [
            float(row.get("seconds") or 0.0)
            for row in calls_cache
            if float(row.get("seconds") or 0.0) > 0.0
        ]
        try:
            sync_fn(
                now,
                daily_budget=daily_budget,
                reserve=float(spent.get("reserve") or 0.0),
                spent_usd=float(spent.get("cost_usd") or 0.0),
                daily_calls=daily_calls,
                unpriced_calls=int(spent.get("unpriced_calls") or 0),
                seconds_left_today=seconds_left_today,
                recent_costs_usd=recent_costs,
                recent_turn_seconds=recent_turns,
                persist=False,
            )
        except Exception:
            pass

    def _record_capacity_turn_metrics(self, started: float, res_dict: dict) -> None:
        dynamics = getattr(getattr(self, "tree", None), "dynamics", None)
        fn = getattr(dynamics, "record_turn_metrics", None)
        if not callable(fn):
            return
        now_ts = float(self.clock())
        duration_s = max(1.0, now_ts - float(started))
        usage = res_dict.get("usage") if isinstance(res_dict.get("usage"), dict) else {}
        raw_cost = usage.get("cost_usd") if usage.get("cost_usd") is not None else res_dict.get("cost_usd")
        cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) and float(raw_cost) > 0.0 else None
        try:
            fn(now_ts, duration_seconds=duration_s, cost_usd=cost_usd, persist=True)
        except Exception:
            pass

    def _record_capacity_congestion(self, error: BaseException | str | None, *, now: float | None = None) -> None:
        dynamics = getattr(getattr(self, "tree", None), "dynamics", None)
        fn = getattr(dynamics, "record_congestion", None)
        if not callable(fn):
            return
        ts = float(self.clock()) if now is None else float(now)
        try:
            fn(ts, retry_after=self._extract_retry_after_seconds(error), persist=True)
        except Exception:
            pass

    def _loop_wake_clocks(self, now: float) -> dict[str, float | None]:
        """Every time-driven clock of the life loop at `now` (strictly-future instants only)."""
        now = float(now)
        clocks: dict[str, float | None] = {}
        view = None
        try:
            view = self._view(now=now, read_only=True, probe=True)
        except Exception:
            view = None
        sources = (
            ("flip", lambda: self._next_flip_due(now, view)),
            ("settlement", lambda: self._next_settlement_due(now)),
            ("intention", lambda: self._next_intention_due(now)),
            ("calendar", lambda: self._next_calendar_due(now)),
            ("cooldown", lambda: self._next_cooldown_due(now)),
            ("day_rollover", lambda: self._next_day_rollover(now)),
            ("feeds", lambda: self._next_feed_due(now)),
            ("situation", lambda: self._next_situation_change(now, view)),
            ("budget_sleep", lambda: self._next_budget_sleep_recheck(now)),
        )
        for name, fn in sources:
            try:
                t = fn()
            except Exception:
                t = None
            clocks[name] = float(t) if t is not None and float(t) > now else None
        return clocks

    def _next_budget_sleep_recheck(self, now: float) -> float | None:
        """While asleep on budget only: the next re-read of the budget."""
        if not getattr(self, "asleep_since", None):
            return None
        return float(now) + self._BUDGET_SLEEP_RECHECK_SECONDS

    def _next_flip_due(self, now: float, view: dict | None) -> float | None:
        """The analytic flip clock: cached world-idle crossing plus a fresh full scan."""
        found: list[float] = []
        cached = getattr(self, "_next_world_flip_at", None)
        if cached is not None:
            found.append(float(cached))
        disp = _dispatcher_of(getattr(self, "tree", None))
        if disp is not None:
            loops = tuple((view or {}).get("loops") or ())
            for for_world_idle in (True, False):
                t = disp.next_flip_time(now=now, loops=loops, view=view, for_world_idle=for_world_idle)
                if t is not None:
                    found.append(float(t))
        future = [t for t in found if t > now]
        return min(future) if future else None

    def _next_settlement_due(self, now: float) -> float | None:
        """Earliest settlement deadline (`maintenance.next_settlement_deadline`, when present)."""
        fn = getattr(getattr(self, "maintenance", None), "next_settlement_deadline", None)
        if not callable(fn):
            return None
        t = fn()
        return float(t) if t is not None else None

    def _has_due_settlement(self, now: float) -> bool:
        """Read-only: a queued wake already has its consequence or passed its deadline."""
        fn = getattr(getattr(self, "maintenance", None), "has_due_settlement", None)
        return bool(fn(float(now))) if callable(fn) else False

    def _next_intention_due(self, now: float) -> float | None:
        ats = []
        for row in list(getattr(self, "intentions", None) or ()):
            at = row.get("at") if isinstance(row, dict) else None
            if at is None:
                continue
            try:
                at = float(at)
            except (TypeError, ValueError):
                continue
            if at > now:
                ats.append(at)
        return min(ats) if ats else None

    def _next_calendar_due(self, now: float) -> float | None:
        """Next planned-entry start (repeats included) after `now`."""
        from harness_agent.places import calendar as calendar_module

        cal = getattr(self, "calendar", None)
        if cal is None:
            return None
        lock = getattr(cal, "_lock", None)
        if lock is not None:
            with lock:
                entries = [dict(r) for r in getattr(cal, "entries", ()) or ()]
        else:
            entries = [dict(r) for r in getattr(cal, "entries", ()) or ()]
        found: list[float] = []
        for row in entries:
            try:
                at = float(row["at"])
            except (KeyError, TypeError, ValueError):
                continue
            step = calendar_module._REPEAT_SECONDS.get(row.get("repeat"))
            if not step:
                if at > now and not row.get("done"):
                    found.append(at)
                continue
            for _k, occ in calendar_module._occurrences(row, now, now + 2 * step + 86400.0):
                if occ > now:
                    found.append(float(occ))
                    break
        return min(found) if found else None

    def _next_cooldown_due(self, now: float) -> float | None:
        """BT-cooldown releases of suppressed waiting events and tree decorator cooldown expiries."""
        found: list[float] = []
        for t in list((getattr(self, "_cooldown_recheck_at", None) or {}).values()):
            if t is not None and float(t) > now:
                found.append(float(t))
        tree = getattr(self, "tree", None)
        by_name = getattr(tree, "_by_name", None) or {}
        for (nname, _scope), last_at in list((getattr(tree, "_cooldowns", None) or {}).items()):
            node = by_name.get(nname)
            if not isinstance(node, dict) or not node.get("enabled", True):
                continue
            dec = node.get("decorator") if isinstance(node.get("decorator"), dict) else {}
            cd = dec.get("cooldown")
            if not cd:
                continue
            exp = float(last_at) + float(cd)
            if exp > now:
                found.append(exp)
        return min(found) if found else None

    @staticmethod
    def _next_day_rollover(now: float) -> float:
        """Next local midnight (the day-accounting reset in `_tick`)."""
        base = datetime.fromtimestamp(float(now)).replace(hour=0, minute=0, second=0, microsecond=0)
        from datetime import timedelta

        return (base + timedelta(days=1)).timestamp()

    def _next_feed_due(self, now: float) -> float | None:
        """Next subscription check of this life's feeds and of the shared Commons feeds."""
        found: list[float] = []
        stores = [getattr(self, "feeds", None)]
        space = getattr(self, "commons_space", None)
        if space is not None:
            stores.append(getattr(space, "feeds", None))
        for store in stores:
            data = getattr(store, "_data", None)
            if not isinstance(data, dict):
                continue
            lock = getattr(store, "_lock", None)
            if lock is not None:
                with lock:
                    feeds = [dict(f) for f in data.get("feeds") or ()]
            else:
                feeds = [dict(f) for f in data.get("feeds") or ()]
            from harness_agent.places.feeds import DEFAULT_INTERVAL_SECONDS

            for f in feeds:
                last = f.get("last_checked")
                if last is None:
                    continue   # due now: polled by the tick that follows; never a past instant
                iv = float(f.get("interval_seconds") or DEFAULT_INTERVAL_SECONDS)
                found.append(float(last) + iv)
        future = [t for t in found if t > now]
        return min(future) if future else None

    def _situation_conditions(self) -> list[tuple[str, dict]]:
        """(leaf, combined `when`) of every enabled event-free situation leaf.

        These are the leaves `judge_situations` evaluates on the bare Blackboard; their truth can
        change with time alone (an idle counter crossing a threshold, a backoff expiring)."""
        tree = getattr(self, "tree", None)
        by_name = getattr(tree, "_by_name", None)
        if not isinstance(by_name, dict):
            return []
        lock = getattr(tree, "_lock", None)

        def _has_trigger(cond) -> bool:
            if isinstance(cond, dict):
                if "event" in cond or "action" in cond:
                    return True
                return any(_has_trigger(v) for v in cond.values())
            if isinstance(cond, list):
                return any(_has_trigger(v) for v in cond)
            return False

        def _collect() -> list[tuple[str, dict]]:
            out: list[tuple[str, dict]] = []
            for name, node in list(by_name.items()):
                if not isinstance(node, dict) or node.get("kind") not in (None, "leaf"):
                    continue
                if node.get("kind") is None and node.get("do") is None:
                    continue
                do = node.get("do")
                if isinstance(do, dict) and "inject" in do:
                    continue
                parts: list[dict] = []
                usable = True
                for anc_name in tree.path_of(name) or (name,):
                    anc = by_name.get(anc_name)
                    if not isinstance(anc, dict):
                        continue
                    if not anc.get("enabled", True):
                        usable = False
                        break
                    if (
                        anc.get("invariant") != "hard"
                        and str(anc.get("stage") or "active").strip().lower() in ("proposed", "shadow")
                    ):
                        usable = False
                        break
                    when = anc.get("when")
                    if isinstance(when, dict) and when:
                        if _has_trigger(when):
                            usable = False
                            break
                        parts.append(when)
                if usable and parts:
                    out.append((str(name), {"all": parts}))
            return out

        if lock is not None:
            with lock:
                return _collect()
        return _collect()

    def _situation_truths(self, conds: list[tuple[str, dict]], at: float) -> tuple[bool, ...]:
        from harness_agent.tree.reactions import holds

        view = self._view(now=float(at), read_only=True, probe=True)
        view = {**view, "event": None}
        out = []
        for _name, cond in conds:
            try:
                out.append(bool(holds(cond, view)))
            except Exception:
                out.append(False)
        return tuple(out)

    def _next_situation_change(self, now: float, view: dict | None = None) -> float | None:
        """First instant after `now` at which some event-free situation condition changes truth
        by time alone (either edge: a rising edge fires, a falling edge re-arms a held leaf).

        Generic over facts: the Blackboard itself is evaluated at probe offsets and a change is
        bisected, so no fact name or threshold is known here."""
        conds = self._situation_conditions()
        if not conds:
            return None
        base = self._situation_truths(conds, now)
        prev_t, prev = float(now), base
        for off in self._SITUATION_CLOCK_PROBES:
            t = float(now) + off
            cur = self._situation_truths(conds, t)
            if cur != prev:
                lo, hi = prev_t, t
                while hi - lo > self._SITUATION_CLOCK_RESOLUTION:
                    mid = (lo + hi) / 2.0
                    if self._situation_truths(conds, mid) != prev:
                        hi = mid
                    else:
                        lo = mid
                return hi
            prev_t, prev = t, cur
        return None

    def _record_settled_turn_episode(
        self,
        chat: str,
        job,
        events: list,
        turn_rows: list,
        *,
        has_substantive_work: bool,
        ended_silently: bool,
        status: str = "completed",
    ) -> None:
        """Record an objective settled non-maintenance episode for zero-context blank evaluation.
        `status="failed"` registers a wake whose turn raised; a job is registered at most once."""
        if chat == MAINTENANCE or not hasattr(self, "maintenance"):
            return
        if isinstance(getattr(job, "data", None), dict) and (
            job.data.get("review_only") or job.data.get("dream_only")
        ):
            return
        is_wake = getattr(job, "kind", "wake") == "wake"
        try:
            primary_ev = next(
                (e for e in reversed(events or ()) if isinstance(e, dict) and e.get("kind")),
                None,
            )
            branch = ""
            if isinstance(getattr(job, "data", None), dict):
                branch = str(job.data.get("node") or "").strip()
            if not branch:
                branch = str((getattr(self, "_last_matched_leaf", None) or {}).get(chat) or "").strip()
            verbs: list[str] = []
            for row in turn_rows or ():
                if not isinstance(row, dict):
                    continue
                if row.get("event") == "action":
                    v = str(row.get("verb") or row.get("tool") or "").strip()
                    if v and v not in verbs:
                        verbs.append(v)
                elif row.get("event") in ("calendar", "intention", "norm", "memory", "artifact", "msg_reaction", "showcase"):
                    ev_k = str(row.get("event"))
                    if ev_k not in verbs:
                        verbs.append(ev_k)
            ctx_nodes = list((getattr(self, "_last_assembled_context_nodes", None) or {}).get(chat) or ())
            now_ts = float(self.clock())
            started = getattr(job, "started", None)
            wake_ts = float(started) if isinstance(started, (int, float)) and started <= now_ts else now_ts
            jdata = job.data if isinstance(getattr(job, "data", None), dict) else {}
            wake_version = jdata.get("world_version") if is_wake else None
            if is_wake and not isinstance(wake_version, int):
                # Stamp lost (turn resumed after a restart): the version committed at the start
                # time. A tie on a frozen clock can only make this later, never earlier.
                wake_version = self._world_version_at(wake_ts)
            wake_tree = getattr(job, "wake_tree_snapshot", None)
            precursors = [p for p in self._recent_precursors_for(chat, now_ts) if p != branch]
            competing_waiting = sum(
                len(evs or ())
                for c, evs in (getattr(self, "waiting", None) or {}).items()
                if c != chat
            )
            budget_ratio = self._world_budget_ratio() if hasattr(self, "_world_budget_ratio") else 1.0
            crowding_cost = min(0.4, 0.1 * competing_waiting) + (0.2 if budget_ratio < 0.25 else 0.0)
            self.maintenance.record_settled_episode(
                chat=chat,
                branch=branch,
                trigger_event=primary_ev,
                verbs=verbs,
                was_silent=bool(ended_silently and not has_substantive_work),
                has_substantive_work=bool(has_substantive_work),
                context_nodes=ctx_nodes,
                precursor_nodes=precursors,
                crowding_cost=crowding_cost,
                status=status,
                now=now_ts,
                world_version=wake_version,
                wake_ts=wake_ts,
                wake_tree=wake_tree,
            )
            job._settlement_registered = True
        except Exception:
            pass
        if is_wake:
            # A settlement deadline may now exist (from any chat, not only MAIN): re-plan the loop.
            rearm = getattr(self, "_rearm_loop", None)
            if callable(rearm):
                rearm()

    def _stamp_wake_dispatch(self, job) -> None:
        """Called the instant a job is taken to run: record the world version and the tree as
        they are now. Settlement reads this wake's consequences with
        `trajectory_since(world_version)` (each wake from its own version, never a shared cursor
        that one settlement could advance past events another has not read) and judges
        coverability against the tree the wake actually faced, not one grown or pruned later."""
        data = getattr(job, "data", None)
        if getattr(job, "kind", None) != "wake" or not isinstance(data, dict) or "world_version" in data:
            return
        world = getattr(self, "world", None)
        try:
            data["world_version"] = int(world.version) if world is not None else None
        except Exception:
            data["world_version"] = None
        try:
            # Kept off `job.data` so persisted queues stay small; the settled episode keeps it.
            job.wake_tree_snapshot = copy.deepcopy(list(self.tree.data.get("nodes") or ()))
        except Exception:
            job.wake_tree_snapshot = None

    def _world_version_at(self, ts: float) -> int | None:
        """Fallback for a wake whose dispatch stamp was lost: the world version committed at
        `ts`. The place filter matches no event, so the scan copies nothing."""
        world = getattr(self, "world", None)
        reader = getattr(world, "trajectory_since", None)
        if not callable(reader):
            return None
        try:
            return int(reader(0, place=chr(0), until_ts=float(ts))["to_version"])
        except Exception:
            return None

    def _handle_soft_leaf_execution(
        self,
        chat: str,
        taken: dict | None,
        event: dict | None,
        ok: bool,
    ) -> None:
        """Track positive soft-leaf executions and auto-split misfiring solidified leaves on counterexample."""
        if not isinstance(taken, dict) or not isinstance(event, dict) or not hasattr(self, "maintenance"):
            return
        node_name = str(taken.get("node") or "").strip()
        if not node_name or node_name in SEED_NODE_NAMES:
            return
        try:
            if ok:
                self.maintenance.record_leaf_positive(node_name, event)
            else:
                self.maintenance.maybe_auto_split_on_counterexample(
                    leaf_name=node_name,
                    counterexample_event=event,
                    chat=chat,
                )
        except Exception:
            pass

    def state_snapshot(self, chat: str = MAIN) -> dict:
        """Single source of truth read-only snapshot of live resident Life state,
        consumed identically by API (`life.state`, `facts`, `reflexes()`) and ACP (`life_state`)."""
        if hasattr(self.tree, "reload_if_changed"):
            try:
                self.tree.reload_if_changed()
            except Exception:
                pass
        if self._pending_checks:
            try:
                self.reconcile_pending_checks()
            except Exception:
                pass
        view_facts = dict(self._view(chat=chat).get("facts") or {})
        nodes = [dict(n, source=_node_source(n)) for n in self.tree.data.get("nodes") or ()]
        try:
            budget = self.identity.account().day()
        except Exception:
            budget = {}
        try:
            has_mem = bool((self.identity.memory(private=True) or {}).get("entries"))
        except Exception:
            has_mem = False
        try:
            workspace = self.identity.workspace_snapshot()
        except (OSError, ValueError):
            workspace = None
        is_private_owner = self._is_verified_private_owner_audience(chat)
        try:
            from harness_agent.tree.migration import doctor as _doctor_identity
            schema_health = _doctor_identity(self.identity)
            if not is_private_owner and isinstance(schema_health, dict):
                schema_health = {k: v for k, v in schema_health.items() if k != "topology_audit"}
        except Exception:
            schema_health = None
        try:
            maint_summary = self.maintenance.snapshot() if hasattr(self, "maintenance") else None
        except Exception:
            maint_summary = None
        proposed_memories_out = None
        if is_private_owner and hasattr(self.identity, "list_proposed_memories"):
            try:
                raw_prop = self.identity.list_proposed_memories()
                proposed_memories_out = [
                    {
                        "key": str(p.get("key") or ""),
                        "scope": str(p.get("scope") or "global"),
                        "provenance": str(p.get("provenance") or "peer"),
                        "recorded_at": p.get("recorded_at"),
                        **({"source_place": p["source_place"]} if p.get("source_place") else {}),
                        "text": " ".join(str(p.get("text") or "").split())[:160],
                    }
                    for p in raw_prop[:20]
                ]
            except Exception:
                proposed_memories_out = []
        tree_memory_ledger_out = None
        topology_audit_out = None
        pending_checks_out = None
        active_holes_out = None
        with self._lock:
            pending_count = len(self._pending_checks)
            if is_private_owner:
                pending_checks_out = [
                    {
                        "check_id": p.get("check_id"),
                        "skill": p.get("skill"),
                        **({"achieves": p["achieves"]} if p.get("achieves") else {}),
                        "event": p.get("event"),
                        **({"match": p["match"]} if p.get("match") else {}),
                        **({"place": p["place"]} if p.get("place") else {}),
                        "created_at": p.get("created_at"),
                        **({"deadline_at": p["deadline_at"]} if p.get("deadline_at") is not None else {}),
                        **({"hole_id": p["hole_id"]} if p.get("hole_id") else {}),
                    }
                    for p in self._pending_checks[:30]
                ]
                active_holes_out = [
                    {
                        "hole_id": h.get("hole_id"),
                        "parent_skill": h.get("parent_skill"),
                        "step_kind": h.get("step_kind") or "achieve_hole",
                        "step_index": h.get("step_index"),
                        "goal": h.get("goal"),
                        "status": h.get("status"),
                        "attempts": h.get("attempts", 0),
                        "max_attempts": h.get("max_attempts", 3),
                        **({"pending_check_id": h["pending_check_id"]} if h.get("pending_check_id") else {}),
                    }
                    for h in list(self._active_holes.values())[:20]
                    if h.get("status") in ("open", "pending_receipt")
                ]
        all_skills_state = self.learning.skills()
        if is_private_owner:
            try:
                tree_memory_ledger_out = self.tree_memory_ledger(chat=chat)
            except Exception:
                tree_memory_ledger_out = None
            try:
                recent_traces = self.compiler.trace.read() if hasattr(self, "compiler") else None
                topology_audit_out = self.tree.topology_audit(
                    recent_traces=recent_traces,
                    skills={s["name"]: s for s in all_skills_state},
                )
            except Exception:
                topology_audit_out = None
        return {
            "identity": self.identity.id,
            "name": self.identity.name,
            "chat": chat,
            "scope": self.scope(chat).label,
            "visible_scopes": self._visible_scopes(chat),
            "chat_mode": self._chat_mode(chat),
            "authority": self.levels.get(chat, "own"),
            "proactive_mode": view_facts.get("proactive_mode"),
            "learning_mode": view_facts.get("learning_mode"),
            "paused": bool(self.paused),
            "paused_own": bool(self.paused_own),
            "asleep": bool(view_facts.get("asleep")),
            "pace_ok": bool(view_facts.get("pace_ok")),
            "has_user_profile": self._user_profile_populated(),
            "has_memory": has_mem,
            **(
                {
                    "proposed_memories": proposed_memories_out,
                    "proposed_memories_count": len(proposed_memories_out),
                }
                if proposed_memories_out is not None
                else {}
            ),
            "workspace": workspace,
            **({"schema_health": schema_health} if schema_health is not None else {}),
            **({"maintenance": maint_summary} if maint_summary is not None else {}),
            **({"tree_memory_ledger": tree_memory_ledger_out} if tree_memory_ledger_out is not None else {}),
            **({"topology_audit": topology_audit_out} if topology_audit_out is not None else {}),
            "pending_checks_count": pending_count,
            **({"pending_checks": pending_checks_out} if pending_checks_out is not None else {}),
            **(
                {
                    "active_achieve_holes": active_holes_out,
                    "active_achieve_holes_count": len(active_holes_out),
                }
                if active_holes_out is not None
                else {}
            ),
            "presence": self.identity.presence(),
            "body": (
                dict(self._last_body_frame)
                if isinstance(getattr(self, "_last_body_frame", None), dict)
                else None
            ),
            "facts": view_facts,
            "places": [
                {
                    "id": p.id,
                    "kind": p.kind,
                    "title": p.row.get("title") or p.id,
                    **({"folder": p.row.get("folder")} if p.row.get("folder") else {}),
                    "online": bool(p.online),
                    "proactive": places_module.proactive(self.identity, p.row),
                }
                for p in self.places.values()
            ],
            "intentions": [row for row in self.intentions if row.get("chat") == chat],
            "tree": {
                "total": len(nodes),
                "enabled": sum(1 for n in nodes if n.get("enabled", True)),
                "learned": sum(1 for n in nodes if n["source"] == "learned"),
                "summary": self.tree.describe(),
            },
            "tree_nodes": [
                {
                    "name": n.get("name"),
                    "under": n.get("under"),
                    "enabled": bool(n.get("enabled", True)),
                    "source": n["source"],
                    "about": n.get("about", ""),
                    "when": n.get("when"),
                    "do": n.get("do"),
                    **({"decorator": n["decorator"]} if n.get("decorator") else {}),
                }
                for n in nodes
            ],
            "skills": [
                {
                    "name": s["name"],
                    "evidence": s.get("evidence"),
                    "description": (s.get("description") or "")[:120],
                    **({"achieves": str(s["achieves"]).strip()[:120]} if s.get("achieves") else {}),
                    **({"check_needs_repair": True} if is_private_owner and s.get("check_needs_repair") else {}),
                }
                for s in all_skills_state
                if not s.get("archived")
            ],
            "budget": budget,
            **(
                {
                    "health": {
                        **self.contagion.snapshot(now=float(self.clock())),
                        **(
                            {
                                k: maint_summary[k]
                                for k in (
                                    "valuable_wakes",
                                    "wasted_wakes",
                                    "context_gap_wakes",
                                    "wake_value_ratio",
                                    "blank_maintenance_runs",
                                    "oneshot_solidified",
                                    "counterexample_splits",
                                )
                                if k in maint_summary
                            }
                            if isinstance(maint_summary, dict)
                            else {}
                        ),
                    }
                }
                if hasattr(self, "contagion")
                else {}
            ),
            **(
                {"world": self.world.snapshot(agent_id=self.identity.id)}
                if hasattr(self, "world") and self.world is not None
                else {}
            ),
        }

    def _is_self_origin_event(self, event: dict) -> bool:
        if not isinstance(event, dict):
            return False
        if bool(event.get("own")):
            return True
        prov = str(event.get("provenance") or "").strip().lower()
        if prov in ("self", "own"):
            return True
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if str(data.get("provenance") or "").strip().lower() in ("self", "own"):
            return True
        origin_actor = str(data.get("origin_actor") or "").strip()
        if origin_actor and origin_actor in (self.identity.id, f"resident:{self.identity.id}"):
            return True
        return False

    def _event_is_mediated(self, event_or_data: dict) -> bool:
        if not isinstance(event_or_data, dict):
            return False
        data = event_or_data.get("data") if isinstance(event_or_data.get("data"), dict) else event_or_data
        try:
            depth = int(data.get("mediation_depth") or event_or_data.get("mediation_depth") or 0)
        except (TypeError, ValueError):
            depth = 0
        if depth >= 1:
            return True
        return bool(
            data.get("rule_cascade")
            or data.get("mediated")
            or event_or_data.get("rule_cascade")
            or event_or_data.get("mediated")
        )

    def _check_and_record_self_wake_novelty(
        self,
        chat: str,
        event: dict,
        *,
        record_on_allow: bool = True,
    ) -> tuple[bool, bool]:
        """Enforce mediated canonical-motif novelty for self-triggered events.

        Returns `(allowed, is_mediated_self)`. Suppressed self-echoes are absorbed
        at 0-LLM and recorded in `self.contagion`.
        """
        if not isinstance(event, dict) or not hasattr(self, "novelty"):
            return True, False
        if event.get("_novelty_checked"):
            return True, bool(event.get("_novelty_mediated"))
        if not self._is_self_origin_event(event):
            return True, False
        kind = str(event.get("kind") or "")
        is_mediated = self._event_is_mediated(event)
        # Preserve legacy unmediated `folder.changed` own-echo handling for explicit `own: true` skills.
        if kind == "folder.changed" and not is_mediated:
            return True, False
        decision = self.novelty.check_self_wake_novelty(event)
        if not decision.allowed:
            if hasattr(self, "contagion"):
                self.contagion.record_self_wake_suppressed(1)
            return False, False
        mediated_novel = decision.reason_code == "novel_mediated"
        if record_on_allow:
            event["_novelty_checked"] = True
            event["_novelty_mediated"] = mediated_novel
            if mediated_novel:
                data = event.get("data") if isinstance(event.get("data"), dict) else {}
                state_hash = str(
                    data.get("world_state_hash")
                    or data.get("state_hash")
                    or event.get("world_state_hash")
                    or ""
                ).strip()
                self.novelty.record_self_state(
                    str(event.get("place") or ""),
                    state_hash,
                    structural_motif=decision.motif,
                )
        return True, mediated_novel

    def _local_commons_reflex_introspection(
        self,
        chat: str,
        *,
        assembled_nodes: tuple[str, ...] | list[str] = (),
        current_job=None,
    ) -> str:
        """Compact read-only 2-3 line reflex introspection for local Commons rooms ONLY.
        Shows which own reflexes fired for this turn and relevant Commons-only reflexes
        without granting `tree_evolve` or exposing any private workspace/project details."""
        if self._commons_room_of(chat) is None:
            return ""
        fired_branch = ""
        fired_why = ""
        if current_job is not None and isinstance(getattr(current_job, "data", None), dict):
            fired_branch = str(current_job.data.get("node") or "").strip()
            whys = [str(w).strip() for w in (current_job.data.get("why") or ()) if str(w).strip()]
            if whys:
                fired_why = whys[-1][:100]
        ctx_nodes = [str(n).strip() for n in (assembled_nodes or ()) if str(n).strip()]
        room_reflexes: list[str] = []
        try:
            for node in self.tree._in_order():
                if not node.get("enabled", True) or not node.get("do"):
                    continue
                nname = str(node.get("name") or "").strip()
                if not nname or nname in ctx_nodes:
                    continue
                when_txt = json.dumps(node.get("when") or {}, ensure_ascii=False)
                # Strictly include ONLY Commons-scoped reflexes (never private places/folders/memories).
                if (
                    '"commons"' in when_txt
                    or '"commons.' in when_txt
                    or '"room_addressed' in when_txt
                ):
                    room_reflexes.append(nname)
        except Exception:
            pass
        lines = ["Your active reflexes in this room (read-only):"]
        turn_bits: list[str] = []
        if fired_branch:
            turn_bits.append(f"triggered={fired_branch}" + (f" ({fired_why})" if fired_why else ""))
        if ctx_nodes:
            turn_bits.append("context=" + ", ".join(ctx_nodes[:6]))
        if turn_bits:
            lines.append("- " + " | ".join(turn_bits))
        if room_reflexes:
            shown = ", ".join(room_reflexes[:6])
            more = f" (+{len(room_reflexes) - 6})" if len(room_reflexes) > 6 else ""
            lines.append(f"- Room reflexes: {shown}{more} (read-only here; full tree editable in private space)")
        else:
            lines.append("- Tree edits stay in private space (read-only here).")
        return "\n".join(lines)

    def app_update(self, chat, request) -> dict:
        """L4-guarded desktop self-update control (`life__app_update`, private chats only)."""
        denied = self._deny_if_worker(chat, "app_update") or self._deny_if_maintenance(chat, "app_update")
        if denied is not None:
            return denied
        if self.levels.get(chat) == "other" or self._is_shared_chat(chat):
            return {"error": "app_update is only available in private owner-scoped chats"}
        if self.app_update_handler is None:
            return {"error": "desktop app updater is not connected in this host"}
        req = request if isinstance(request, dict) else {}
        op = str(req.get("op") or "status").strip().lower()
        reason = str(req.get("reason") or "").strip()[:300]
        res = self.app_update_handler(op=op, identity=self.identity.id, chat=chat, reason=reason)
        if isinstance(res, dict) and res.get("ok") and op == "restart":
            self.chats.record(
                chat,
                "life",
                state="self_update_queued",
                target_version=res.get("target_version"),
                reason=reason,
            )
        return res

    def contribute(self, chat, request) -> dict:
        """L4-guarded opt-in Agent Experience Improvement Program (`life__contribute`, private chats only)."""
        denied = self._deny_if_worker(chat, "contribute") or self._deny_if_maintenance(chat, "contribute")
        if denied is not None:
            return denied
        if self.levels.get(chat) == "other" or self._is_shared_chat(chat):
            return {"error": "contribute is only available in private owner-scoped chats"}
        from harness_agent.safety.contribute import handle_contribute

        res = handle_contribute(self.identity, request)
        if isinstance(res, dict) and res.get("ok") and res.get("kind") in ("issue", "pr"):
            self.chats.record(
                chat,
                "life",
                state="upstream_contributed",
                kind=res.get("kind"),
                url=res.get("url") or "",
                repo=res.get("repo") or "",
            )
        return res

    def notify_self_update_resumed(self, chat: str, info: dict) -> bool:
        """Wake the initiating chat after a verified agent-initiated self-update restart."""
        target = str(chat or MAIN)
        version = str((info or {}).get("version") or "")
        from_version = str((info or {}).get("from_version") or "")
        reason = str((info or {}).get("reason") or "agent self-update")
        dedup_key = (target, version, from_version)
        with self._lock:
            if dedup_key in self._self_update_resumed_keys:
                return False
            self._self_update_resumed_keys.add(dedup_key)
        self.chats.record(
            target,
            "life",
            state="self_updated",
            version=version,
            from_version=from_version,
            reason=reason,
        )
        if not self.alive or self.closing.is_set() or self.paused or self.paused_own:
            return False
        resume_event = {
            "kind": "resumed_after_restart",
            "scope": "life",
            "time": self.clock(),
            "self_update": True,
            "version": version,
            "from_version": from_version,
            "reason": reason,
        }
        from harness_agent.runtime.life import Job

        self._submit(
            Job(
                "wake",
                target,
                why=["resumed_after_restart"],
                whose="own",
                resume_events=[resume_event],
            ),
            persist=True,
        )
        return True

    def notify_self_update_tripped(self, info: dict) -> None:
        """Record an owner-visible alert in `main` when the L4 self-update circuit breaker trips."""
        target = str((info or {}).get("target_version") or "the target version")
        running = str((info or {}).get("running_version") or "unknown")
        attempts = int((info or {}).get("attempts") or 0)
        chat = (info or {}).get("chat")
        self.chats.record(
            MAIN,
            "life",
            state="self_update_circuit_breaker",
            target_version=target,
            running_version=running,
            attempts=attempts,
        )
        self.remind(
            f"Agent self-update was automatically turned off after {attempts} failed restart(s) "
            f"attempting to reach {target} (still running {running}). "
            "Re-enable 'Agent self-update' in Settings > Data & About once resolved.",
            chat=chat,
            kind="reminder",
        )

    def persona(self, chat, request) -> dict:
        """What the owner said it should be called and be like: into IDENTITY.md and SOUL.md.
        Supports mode='append' (default) or mode='replace' for clean SOUL.md revision."""
        from harness.sdk import atomic_write

        denied = self._deny_if_worker(chat, "persona") or self._deny_if_maintenance(chat, "persona")
        if denied is not None:
            return denied
        if chat != MAIN or self.levels.get(chat) != "owner":
            return {"error": "only your owner, in the main conversation, decides your name and persona"}
        mode = str(request.get("mode") or "append").strip().lower()
        if mode not in ("append", "replace"):
            return {"error": "persona mode must be 'append' or 'replace'"}
        done = {}
        if str(request.get("name") or "").strip():
            self.identity.rename(str(request["name"]).strip())
            done["name"] = self.identity.name
        if str(request.get("soul") or "").strip():
            path = self.identity.directory / "SOUL.md"
            body = str(request["soul"]).strip()[:4000]
            if mode == "replace":
                content = body if body.startswith("#") else f"# Soul\n\n{body}"
                atomic_write(path, content.rstrip("\n") + "\n")
            else:
                text = path.read_text(encoding="utf-8") if path.exists() else "# Soul\n"
                atomic_write(path, text.rstrip("\n") + "\n\n" + body + "\n")
            done["soul"] = mode
        save(self.identity.directory / "named.json", {"time": self.clock(), **done})
        return {"persona": done}

    def place_policy(self, chat, request) -> dict:
        """Asymmetric place autonomy policy (`off` | `learn` | `do`):
        - Downgrades (`do -> learn -> off`) or no-ops apply immediately.
        - Upward escalations (`off -> learn`, `learn -> do`, `off -> do`) ALWAYS require
          explicit owner approval via `approvals.ask`, preventing silent privilege escalation."""
        denied = self._deny_if_worker(chat, "place_policy") or self._deny_if_maintenance(chat, "place_policy")
        if denied is not None:
            return denied
        authority = self.levels.get(chat, "own")
        if authority == "other":
            return {"error": "other participants cannot change place autonomy policies"}
        place_id = str(request.get("place") or "").strip()
        wanted = str(request.get("proactive") or "").strip().lower()
        if not place_id or place_id not in self.places:
            return {"error": f"no connected place {place_id!r}"}
        if wanted not in places_module.PROACTIVE:
            return {"error": f"proactive policy must be one of {', '.join(places_module.PROACTIVE)}"}
        place_obj = self.places[place_id]
        current = places_module.proactive(self.identity, place_obj.row)
        rank = {"off": 0, "learn": 1, "do": 2}
        if rank[wanted] > rank[current]:
            from harness.sdk import approval as approval_ssot

            place_label = place_obj.row.get("name") or place_id
            state, why = self.approvals.ask(
                chat,
                f"Upgrade place {place_id!r} autonomy from {current!r} to {wanted!r}",
                verb="place_policy",
                place=place_id,
                effect="irreversible",
                title={"en": f"Change autonomy for {place_label}", "zh": f"提升 {place_label} 的自主权限"},
                target=f"{current} → {wanted}",
                effect_label=approval_ssot.EFFECT_LABELS["policy"],
            )
            if state != "approved":
                return {"approved": False, "state": state, "reason": why, "place": place_id, "proactive": current}
        if place_id == "commons":
            self.sync_commons_proactive(wanted)
        else:
            spaces = self.identity.settings_section("spaces")
            spaces.setdefault(place_id, {})["proactive"] = wanted
            self.identity.set_section("spaces", spaces)
            if isinstance(getattr(place_obj, "row", None), dict):
                place_obj.row["proactive"] = wanted
        self.chats.record(chat, "policy", place=place_id, before=current, after=wanted)
        return {"ok": True, "place": place_id, "before": current, "proactive": wanted}

    def owner_reaction(self, chat, request) -> dict:
        """What the owner explicitly asked to add as a protected reaction rule."""
        denied = self._deny_if_maintenance(chat, "reaction")
        if denied is not None:
            return denied
        return self.tree_evolve(chat, {**request, "op": "add", "_owner_authored": True})

    def _tree_error_hints(self) -> dict:
        """Compact live vocabulary attached to `tree_evolve` validation errors so bad fields
        or typos can be corrected in one shot without guessing."""
        traces = self.compiler.trace.read() if hasattr(self, "compiler") else []
        observed_events = sorted({str(r.get("event_kind")) for r in traces if r.get("event_kind")})[-30:]
        return {
            "valid_places": sorted(self.places.keys()),
            "observed_events": observed_events,
            "valid_skills": sorted(
                str(s["name"]) for s in self.learning.skills()
                if is_executable_skill_row(s) and s.get("name")
            ),
            "valid_facts": list(FACTS),
            "parent_nodes": self.tree.parent_nodes(),
        }

    def _event_inject_warnings(self, row: dict) -> list[str]:
        """Return non-blocking warnings when an enabled pure `inject` leaf gates on an explicit
        event (other than `*`) that no enabled wake/dispatch leaf in the active tree matches."""
        if not isinstance(row, dict) or not row.get("enabled", True) or row.get("kind") != "leaf":
            return []
        do = row.get("do")
        if not isinstance(do, dict) or "inject" not in do:
            return []
        if any(k in do for k in ("wake", "skill", "stop", "remind", "nothing")):
            return []

        def _extract_event_clauses(expr) -> list[dict]:
            if not isinstance(expr, dict) or "not" in expr:
                return []
            found: list[dict] = []
            if "event" in expr:
                found.append(expr)
            for branch_key in ("all", "any"):
                sub = expr.get(branch_key)
                if isinstance(sub, list):
                    for child in sub:
                        found.extend(_extract_event_clauses(child))
            return found

        explicit_events: list[str] = []
        seen_ev: set[str] = set()
        for clause in _extract_event_clauses(row.get("when")):
            raw = clause.get("event")
            items = raw if isinstance(raw, list) else [raw]
            for item in items:
                s = str(item or "").strip()
                if s and s != "*" and s not in seen_ev:
                    seen_ev.add(s)
                    explicit_events.append(s)
        if not explicit_events:
            return []

        nodes = [n for n in (self.tree.data.get("nodes") or ()) if isinstance(n, dict) and n.get("name")]
        by_name = {str(n["name"]): n for n in nodes}

        def _chain_enabled(node: dict) -> bool:
            cur: dict | None = node
            visited: set[str] = set()
            while cur is not None:
                cname = str(cur.get("name") or "")
                if cname in visited:
                    break
                visited.add(cname)
                if cur.get("enabled", True) is False:
                    return False
                pname = cur.get("parent")
                cur = by_name.get(str(pname)) if pname else None
            return True

        def _infer_scope(ev_name: str) -> str:
            if (
                ev_name.startswith((
                    "session.", "turn.", "chat.", "intention.", "calendar.",
                    "learning.", "room.", "skill.", "sleep.", "life.",
                ))
                or ev_name in ("world.ready", "resumed_after_restart")
            ):
                return "internal"
            if ev_name.startswith("owner."):
                return "owner"
            return "world"

        def _has_dispatcher(ev_name: str, ev_scope: str) -> bool:
            for cand in nodes:
                if cand.get("kind") != "leaf" or not _chain_enabled(cand):
                    continue
                cdo = cand.get("do")
                if not isinstance(cdo, dict) or not any(k in cdo for k in ("wake", "skill", "remind", "stop")):
                    continue
                # Collect positive event clauses on this leaf and its ancestors.
                clauses: list[dict] = []
                cur: dict | None = cand
                visited: set[str] = set()
                while cur is not None:
                    cname = str(cur.get("name") or "")
                    if cname in visited:
                        break
                    visited.add(cname)
                    clauses.extend(_extract_event_clauses(cur.get("when")))
                    pname = cur.get("parent")
                    cur = by_name.get(str(pname)) if pname else None
                for cl in clauses:
                    m = cl.get("match") if isinstance(cl.get("match"), dict) else {}
                    req_scope = m.get("scope")
                    if req_scope is not None and str(req_scope) != ev_scope:
                        continue
                    raw = cl.get("event")
                    pats = raw if isinstance(raw, list) else [raw]
                    for pat in pats:
                        ps = str(pat or "").strip()
                        if not ps:
                            continue
                        if ps == "*":
                            # A wildcard event catcher (e.g. `unhandled_world`) only covers arbitrary
                            # events when its match filter adds no extra required predicates beyond
                            # `scope` (so `named` with `match={'addressed': True}` never masks unaddressed
                            # internal events like `session.compacted`).
                            if set(m.keys()) <= {"scope"}:
                                return True
                        elif fnmatch.fnmatchcase(ev_name, ps):
                            return True
            return False

        warnings: list[str] = []
        for ev_name in explicit_events:
            ev_scope = _infer_scope(ev_name)
            if not _has_dispatcher(ev_name, ev_scope):
                warnings.append(
                    f"Event {ev_name!r} (scope={ev_scope}) has no enabled wake/dispatch node in the active tree; "
                    f"pure inject leaf {row['name']!r} will not wake on its own unless another branch handles {ev_name!r}."
                )
        return warnings

    def _resolve_mem_ref_status_for_echo(
        self,
        mem_ref: str,
        *,
        idx: dict | None,
        chat: str,
        place_id: str | None,
        is_shared: bool,
    ) -> tuple[dict, str | None]:
        """Resolve one `do.inject.memory` ref for `tree_evolve` write-time echo & L4 redaction.
        Returns `(summary_dict, active_canonical_address_or_None)`."""
        from harness_agent.memory import state as _state_mod
        from harness_agent.memory.state import (
            MEMORY_RESOLUTION_PRIORITY,
            _norm_memory_scope,
            canonical_address_for_row,
            parse_memory_address,
            resolve_memory_ref,
        )

        _, _, _, ref_key = parse_memory_address(mem_ref)
        if not ref_key:
            return (
                {"ref": "[redacted]" if is_shared else mem_ref, "status": "private_or_unavailable" if is_shared else "missing"},
                None,
            )
        if idx is not None and hasattr(self.identity, "_index_metas_for_ref"):
            active_metas = self.identity._index_metas_for_ref(idx, mem_ref, archived=False)
            arch_metas = self.identity._index_metas_for_ref(idx, mem_ref, archived=True)
            if not active_metas and not arch_metas and hasattr(self.identity, "_disk_fallback_for_ref"):
                healed, _ = self.identity._disk_fallback_for_ref(
                    mem_ref, place=place_id, chat=chat, include_archive=True
                )
                if healed is not None:
                    active_metas = self.identity._index_metas_for_ref(healed, mem_ref, archived=False)
                    arch_metas = self.identity._index_metas_for_ref(healed, mem_ref, archived=True)
        else:
            active_metas = [
                r for r in self.identity._all_entries(archived=False) if str(r.get("key") or "") == ref_key
            ]
            arch_metas = [
                r for r in self.identity._all_entries(archived=True) if str(r.get("key") or "") == ref_key
            ]

        vis_active = [
            m for m in active_metas
            if _state_mod._entry_visible(
                m, chat=chat, place=place_id, private=not is_shared, allow_cross_project=True, allow_cross_chat=not is_shared
            )
        ]
        vis_arch = [
            m for m in arch_metas
            if _state_mod._entry_visible(
                m, chat=chat, place=place_id, private=not is_shared, allow_cross_project=True, allow_cross_chat=not is_shared
            )
        ]
        target_active = resolve_memory_ref(mem_ref, vis_active, place=place_id, chat=chat)
        target_arch = resolve_memory_ref(mem_ref, vis_arch, place=place_id, chat=chat)
        arch_prio = (
            MEMORY_RESOLUTION_PRIORITY.get(_norm_memory_scope(target_arch.get("scope", "private")), 0)
            if target_arch is not None
            else -1
        )
        active_prio = (
            MEMORY_RESOLUTION_PRIORITY.get(_norm_memory_scope(target_active.get("scope", "private")), 0)
            if target_active is not None
            else -1
        )

        if is_shared:
            # Strict L4 shared-room gate: NEVER leak private key names, paths, or private existence.
            if target_arch is not None and (target_active is None or arch_prio > active_prio):
                return {"ref": mem_ref, "status": "archived"}, None
            if target_active is not None:
                return {"ref": mem_ref, "status": "active"}, canonical_address_for_row(target_active)
            return {"ref": "[redacted]", "status": "private_or_unavailable"}, None

        if target_arch is not None and (target_active is None or arch_prio > active_prio):
            return {
                "ref": mem_ref,
                "status": "archived",
                "address": canonical_address_for_row(target_arch),
            }, None
        if target_active is not None:
            addr = canonical_address_for_row(target_active)
            sc = _norm_memory_scope(target_active.get("scope", "private"))
            rec: dict = {
                "ref": mem_ref,
                "status": "active",
                "address": addr,
                "scope": "global" if sc == "private" else sc,
            }
            upd = target_active.get("updated")
            if isinstance(upd, (int, float)) and not isinstance(upd, bool) and float(upd) > 0:
                try:
                    rec["updated"] = datetime.fromtimestamp(float(upd), tz=timezone.utc).strftime("%Y-%m-%d")
                except (OverflowError, OSError, ValueError):
                    pass
            return rec, addr
        return {"ref": mem_ref, "status": "missing"}, None

    def _tree_evolve_memory_echo(
        self,
        chat: str,
        op: str,
        row,
        *,
        before_enabled_refs: dict[str, list[str]],
    ) -> dict:
        """Build write-time same-node & sibling `inject.memory` echo + `detached_memory_keys`
        receipt for `tree_evolve`, strictly enforcing L4 redaction in shared rooms."""
        is_shared = self._is_shared_chat(chat)
        place_id = self.chats.meta(chat).get("place")
        idx = self.identity.load_memory_index() if hasattr(self.identity, "load_memory_index") else None
        extra: dict = {}

        # 1. Detached memory keys (fan-in safe across identical refs AND active canonical addresses).
        after_enabled_refs = self.tree.enabled_memory_refs()
        dropped_candidates = sorted(ref for ref in before_enabled_refs if ref not in after_enabled_refs)
        if dropped_candidates:
            remaining_active_addrs: set[str] = set()
            for rem_ref in after_enabled_refs:
                _, rem_addr = self._resolve_mem_ref_status_for_echo(
                    rem_ref, idx=idx, chat=chat, place_id=place_id, is_shared=False
                )
                if rem_addr:
                    remaining_active_addrs.add(rem_addr)
            detached: list[str] = []
            for cand_ref in dropped_candidates:
                _, cand_addr = self._resolve_mem_ref_status_for_echo(
                    cand_ref, idx=idx, chat=chat, place_id=place_id, is_shared=False
                )
                if cand_addr and cand_addr in remaining_active_addrs:
                    continue
                if is_shared:
                    pub_info, _ = self._resolve_mem_ref_status_for_echo(
                        cand_ref, idx=idx, chat=chat, place_id=place_id, is_shared=True
                    )
                    if pub_info.get("status") != "private_or_unavailable":
                        detached.append(cand_ref)
                else:
                    detached.append(cand_ref)
            if detached:
                extra["detached_memory_keys"] = detached

        # 2. Write-time mounted_memory_summary & sibling_inject_summary on add/edit/wrap/move/batch/enable.
        if op not in ("add", "edit", "wrap", "move", "batch", "enable"):
            return extra

        modified_nodes: list[dict] = []
        if op == "batch" and isinstance(row, dict) and isinstance(row.get("nodes"), list):
            modified_nodes = [n for n in row["nodes"] if isinstance(n, dict) and n.get("name")]
        elif isinstance(row, dict) and row.get("name"):
            modified_nodes = [row]
            if op == "wrap":
                # Also inspect direct children of the newly created wrapper so wrapped inject nodes echo cleanly.
                for child in self.tree.sibling_inject_nodes(str(row["name"])):
                    cnode = self.tree.node(child["node"])
                    if isinstance(cnode, dict):
                        modified_nodes.append(cnode)

        if not modified_nodes:
            return extra

        mounted_summary: list[dict] = []
        mounted_omitted = 0
        seen_mounted: set[tuple[str, str]] = set()
        for node in modified_nodes:
            nname = str(node.get("name") or "")
            do = node.get("do")
            inj = do.get("inject") if isinstance(do, dict) else None
            mem_refs = inj.get("memory") if isinstance(inj, dict) else None
            if not isinstance(mem_refs, list) or not mem_refs:
                continue
            for raw_ref in mem_refs:
                mref = str(raw_ref or "").strip()
                if not mref or (nname, mref) in seen_mounted:
                    continue
                seen_mounted.add((nname, mref))
                if len(mounted_summary) >= 32:
                    mounted_omitted += 1
                    continue
                info, _ = self._resolve_mem_ref_status_for_echo(
                    mref, idx=idx, chat=chat, place_id=place_id, is_shared=is_shared
                )
                mounted_summary.append({"node": nname, **info})

        if mounted_summary:
            extra["mounted_memory_summary"] = mounted_summary
            if mounted_omitted > 0:
                extra["mounted_memory_omitted"] = mounted_omitted

        modified_names = {str(n.get("name") or "") for n in modified_nodes if n.get("name")}
        parent_names: list[str] = []
        for node in modified_nodes:
            p = str(node.get("parent") or "").strip()
            if p and p not in parent_names:
                parent_names.append(p)

        siblings_out: list[dict] = []
        siblings_omitted = 0
        seen_sib: set[str] = set()
        for pname in parent_names:
            for sib in self.tree.sibling_inject_nodes(pname, exclude=modified_names):
                sname = str(sib.get("node") or "")
                if not sname or sname in seen_sib:
                    continue
                seen_sib.add(sname)
                if len(siblings_out) >= 12:
                    siblings_omitted += 1
                    continue
                raw_mems = list(sib.get("memory") or ())
                if is_shared:
                    safe_mems: list[str] = []
                    for mref in raw_mems[:12]:
                        pub_info, _ = self._resolve_mem_ref_status_for_echo(
                            mref, idx=idx, chat=chat, place_id=place_id, is_shared=True
                        )
                        safe_mems.append(str(pub_info.get("ref") or "[redacted]"))
                    sib_entry = {
                        "node": sname,
                        "parent": pname,
                        "enabled": bool(sib.get("enabled", True)),
                        "when": str(sib.get("when") or "always")[:100],
                        "memory": safe_mems,
                        **({"memory_omitted": len(raw_mems) - 12} if len(raw_mems) > 12 else {}),
                    }
                else:
                    sib_entry = {
                        "node": sname,
                        "parent": pname,
                        "enabled": bool(sib.get("enabled", True)),
                        "when": str(sib.get("when") or "always")[:100],
                        "memory": raw_mems[:12],
                        **({"memory_omitted": len(raw_mems) - 12} if len(raw_mems) > 12 else {}),
                    }
                siblings_out.append(sib_entry)

        if siblings_out:
            extra["sibling_inject_summary"] = siblings_out
            if siblings_omitted > 0:
                extra["sibling_inject_omitted"] = siblings_omitted

        return extra

    def _resolve_default_anchor_leaf(self, chat: str, request: dict) -> str | None:
        """Resolve the narrowest matched anchor leaf for default Growing Behavior Tree `add`
        growth (explicit `anchor_leaf`, else current non-review job's tick-time matched leaf,
        else the chat's last matched leaf; returns None when explicit placement is specified)."""
        if not isinstance(request, dict):
            return None
        explicit = str(request.get("anchor_leaf") or "").strip()
        if explicit:
            return explicit
        if any(request.get(k) is not None for k in ("parent", "under", "before", "after", "order")):
            return None
        if request.get("_owner_authored"):
            return None
        anchor_chat = chat
        cur_job = self.current.get(chat)
        if cur_job is not None and isinstance(getattr(cur_job, "data", None), dict):
            if cur_job.data.get("review_only"):
                src = str(cur_job.data.get("source_chat") or "").strip()
                if src:
                    anchor_chat = src
            else:
                mpath = cur_job.data.get("matched_path")
                if isinstance(mpath, (list, tuple)) and mpath:
                    leaf = str(mpath[-1] or "").strip()
                    if leaf and leaf not in ("quiet_review", "dreaming"):
                        return leaf
                jnode = str(cur_job.data.get("node") or "").strip()
                if jnode and jnode not in ("quiet_review", "dreaming"):
                    return jnode
        last_leaf = str(self._last_matched_leaf.get(anchor_chat) or "").strip()
        return last_leaf or None

    def tree_evolve(self, chat, request) -> dict:
        """Governed evolution of the single-root Standard Behavior Tree (add | edit | move |
        wrap | enable | disable | remove | batch | preview | git_*), backed by native Git with
        Invariant Gate."""
        denied = self._deny_if_worker(chat, "tree_evolve")
        if denied is not None:
            return denied
        authority = self.levels.get(chat, "own")
        op = str(request.get("op") or "add").lower()
        if op.startswith("git_"):
            if authority not in ("owner", "own"):
                return {"error": "only the owner or the agent's own initiative may inspect or branch the behavior tree"}
            try:
                if op == "git_status":
                    return self.tree.git_status()
                if op == "git_branches":
                    return {"branches": self.tree.git_branches(), "branch": self.tree.git.current_branch()}
                if op == "git_log":
                    return {"log": self.tree.git_log(int(request.get("limit") or 12))}
                if op == "git_diff":
                    return {"diff": self.tree.git_diff(request.get("ref_a"), request.get("ref_b"))}
                if op == "git_branch":
                    return self.tree.git_branch(
                        str(request.get("name") or ""),
                        start_point=request.get("start_point"),
                        delete=bool(request.get("delete")),
                    )
                if op == "git_checkout":
                    return self.tree.git_checkout(
                        str(request.get("ref") or request.get("name") or ""),
                        create=bool(request.get("create")),
                        start_point=request.get("start_point"),
                    )
                if op == "git_merge":
                    return self.tree.git_merge(
                        str(request.get("ref") or request.get("name") or ""),
                        strategy_option=request.get("strategy_option"),
                    )
                if op == "git_rebase":
                    return self.tree.git_rebase(str(request.get("ref") or request.get("name") or ""))
                if op == "git_cherry_pick":
                    return self.tree.git_cherry_pick(str(request.get("ref") or request.get("name") or ""))
                if op == "git_revert":
                    return self.tree.git_revert(str(request.get("ref") or request.get("name") or ""))
                return {"error": f"unknown git tree op {op!r}"}
            except (ValueError, TypeError, RuntimeError) as error:
                return {"error": str(error)}

        origin_by = "owner" if (authority == "owner" and request.get("_owner_authored")) else "agent"
        skills_map = {r["name"]: r for r in self.learning.skills()}
        places_map = {pid: {"kind": p.kind} for pid, p in self.places.items()}
        if op == "preview":
            if authority not in ("owner", "own"):
                return {
                    "preview": True,
                    "valid": False,
                    "invariant_ok": False,
                    "error": "only the owner or the agent's own initiative may preview or evolve the behavior tree",
                }
            try:
                return self.compiler.preview_evolve(
                    authority=authority,
                    request=request,
                    chat=chat,
                    skills=skills_map,
                    places=places_map,
                    origin={"chat": chat, "time": self.clock(), "by": origin_by},
                )
            except (ValueError, TypeError) as error:
                return {
                    "preview": True,
                    "valid": False,
                    "invariant_ok": False,
                    "error": str(error),
                    **self._tree_error_hints(),
                }
        if op == "promote":
            target_cand = str(request.get("target") or request.get("name") or "").strip()
            return self.maintenance.promote_shadow_candidate(
                target_cand,
                authority=authority,
                confirm=(authority == "owner"),
                chat=chat,
            )
        before_enabled_refs = self.tree.enabled_memory_refs()
        eff_anchor = self._resolve_default_anchor_leaf(chat, request) if op == "add" else None
        try:
            row = self.tree.evolve(
                authority=authority,
                op=op,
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
                stage=request.get("stage"),
                ops=request.get("ops"),
                skills=skills_map,
                places=places_map,
                origin={"chat": chat, "time": self.clock(), "by": origin_by},
            )
        except (ValueError, TypeError, RuntimeError) as error:
            if authority not in ("owner", "own"):
                return {"error": str(error)}
            return {"error": str(error), **self._tree_error_hints()}
        ctx_tree = self.tree.describe_custom_context()
        ctx_extra = {"custom_context_tree": ctx_tree} if ctx_tree else {}
        mem_echo = self._tree_evolve_memory_echo(chat, op, row, before_enabled_refs=before_enabled_refs)
        if isinstance(row, dict) and row.get("name"):
            self.chats.record(chat, "learned", kind="reaction", name=row["name"],
                              evidence=row.get("evidence", authority), under=row.get("parent"), op=op)
            warnings = self._event_inject_warnings(row) if op in ("add", "edit") else []
            return ({
                **({"added": row} if op == "add" else {"evolved": row, "op": op}),
                **ctx_extra,
                **mem_echo,
                **({"warnings": warnings} if warnings else {}),
            })
        rec_name = str(
            (row.get("removed") if isinstance(row, dict) else None)
            or request.get("name")
            or request.get("target")
            or op
        )
        self.chats.record(chat, "learned", kind="reaction", name=rec_name,
                          evidence=authority, op=op)
        return {"evolved": row, "op": op, **ctx_extra, **mem_echo}

    def _check_action_stop(self, chat: str, act_desc: dict) -> dict | None:
        """Run canonical 0-LLM Behavior Tree action-scoped `stop` guardrails.

        Returns `{"end": "refused", "node": ..., "reason": ...}` and emits an internal
        `action.refused` event (`own=True`, never causing unsolicited `unhandled_world`
        wakes) when a matching `stop` node refuses the action; otherwise returns `None`."""
        def _is_action_stop(node: dict) -> bool:
            if not (isinstance(node.get("do"), dict) and "stop" in node["do"]):
                return False
            if hasattr(self.tree, "is_action_scoped"):
                return self.tree.is_action_scoped(node["name"])
            return '"action"' in json.dumps(node.get("when"))

        guard_res = self.tree.tick(
            self._view(chat=chat, action=act_desc),
            accept=_is_action_stop,
            record_use=False,
        )
        if guard_res.primary and "stop" in (guard_res.primary.get("answer") or {}):
            node_name = guard_res.primary["node"]
            note = (
                (guard_res.primary.get("answer") or {}).get("remind")
                or guard_res.primary.get("about")
                or node_name
            )
            reason = f"blocked by Behavior Tree node {node_name}: {note}"
            try:
                self._emit_internal_event(
                    chat,
                    "action.refused",
                    {
                        "action": act_desc.get("name") or act_desc.get("verb"),
                        "verb": act_desc.get("verb"),
                        "tool": act_desc.get("tool"),
                        "node": node_name,
                        "reason": reason,
                        "chat": chat,
                        **({"source": act_desc["source"]} if act_desc.get("source") else {}),
                    },
                    place=act_desc.get("place"),
                    own=True,
                )
            except Exception:
                pass
            return {"end": "refused", "node": node_name, "reason": reason}
        return None

    def _assemble_action_reflex(self, chat: str, act_desc: dict) -> tuple[dict | None, dict]:
        """Run canonical 0-LLM Behavior Tree action-scoped `stop` guardrails and incremental
        `inject` context assembly (deduplicated per active turn on `Session._turn_injected_nodes`)."""
        blocked = self._check_action_stop(chat, act_desc)
        if blocked is not None:
            return blocked, {}
        sess = self.sessions.get(chat)
        excluded = set(getattr(sess, "_turn_injected_nodes", ()) or ()) if sess is not None else None
        assembled = self.assemble_context(
            chat,
            act_desc,
            record_use=True,
            exclude_nodes=excluded,
        )
        if sess is not None and hasattr(sess, "_turn_injected_nodes"):
            sess._turn_injected_nodes.update(assembled.get("nodes") or ())
        return None, assembled

    def _begin_turn_contract_tracking(self, chat: str) -> None:
        """Reset per-turn host-checked contract & follow-up tracking for `chat`."""
        now_ts = float(self.clock()) if callable(getattr(self, "clock", None)) else time.time()
        with self._lock:
            store = getattr(self, "_turn_contract_state", None)
            if not isinstance(store, dict):
                store = {}
                self._turn_contract_state = store
            store[chat] = {
                "started_ts": now_ts,
                "invoked_skills": [],
                "unachieved": {},
                "holes_touched": set(),
                "pending_receipts": [],
                "followup_scheduled": False,
            }

    def _record_turn_followup_scheduled(self, chat: str) -> None:
        """Mark that the current turn in `chat` scheduled an async follow-up (intention or calendar)."""
        with self._lock:
            store = getattr(self, "_turn_contract_state", None)
            if isinstance(store, dict) and chat in store:
                store[chat]["followup_scheduled"] = True

    def _record_turn_skill_outcome(self, chat: str, skill: str, op: str, outcome: Any) -> None:
        """Record host-verified skill/CDL contract status changes within the active turn of `chat`."""
        if not isinstance(outcome, dict):
            return
        with self._lock:
            store = getattr(self, "_turn_contract_state", None)
            if not isinstance(store, dict) or chat not in store:
                return
            tstate = store[chat]
            sname = str(skill or "").strip()
            if sname and sname not in tstate["invoked_skills"]:
                tstate["invoked_skills"].append(sname)
            hole_id = str(outcome.get("hole_id") or "").strip()
            if hole_id:
                tstate["holes_touched"].add(hole_id)
            end = str(outcome.get("end") or "").strip().lower()
            chk = str(outcome.get("check_status") or outcome.get("status") or "").strip().lower()
            if end == "done" and chk in ("achieved", "ok", "disputed", ""):
                tstate["unachieved"].pop(sname, None)
            elif op == "dispute_check" and outcome.get("ok"):
                tstate["unachieved"].pop(sname, None)
            elif chk == "pending" or end == "pending":
                tstate["unachieved"].pop(sname, None)
                tstate["pending_receipts"].append({
                    "skill": sname,
                    "check_id": outcome.get("check_id"),
                    "hole_id": hole_id or None,
                })
            elif end == "unachieved" or chk in ("unachieved", "failed"):
                # Do not treat an already-exhausted hole as an open unclosed contract (avoid retry loop).
                if outcome.get("status") == "exhausted" or outcome.get("reason") == "achieve_hole_exhausted":
                    tstate["unachieved"].pop(sname, None)
                else:
                    tstate["unachieved"][sname] = {
                        "kind": "skill_check",
                        "skill": sname,
                        "achieves": outcome.get("achieves"),
                        "check_status": chk or end,
                        "check_output": str(outcome.get("check_output") or outcome.get("reason") or "")[:500],
                        **({"hole_id": hole_id} if hole_id else {}),
                    }

    def _check_before_stop(self, chat: str, stop_ctx: dict[str, Any]) -> dict[str, Any] | None:
        """Evaluate the Behavior Tree `before_stop` subtree right before a turn emits its final reply.

        Zero-noise guarantee: returns `None` immediately (zero LLM calls, zero interruption) when
        no guard leaf under `before_stop` blocks the close. Returns
        `{"blocked": True, "node": ..., "reason": ..., "max_blocks": ...}` when a `block_stop`
        leaf or deterministic verifier `skill` leaf blocks turn close."""
        from harness_agent.tree.reactions import (
            DEFAULT_BEFORE_STOP_MAX_BLOCKS,
            FAILURE,
            MAX_BEFORE_STOP_BLOCKS,
            SUCCESS,
        )

        if self.tree.node("before_stop") is None:
            return None

        ctx = stop_ctx if isinstance(stop_ctx, dict) else {}
        with self._lock:
            store = getattr(self, "_turn_contract_state", None)
            raw_tstate = store.get(chat) if isinstance(store, dict) else None
            tstate = {
                "started_ts": float((raw_tstate or {}).get("started_ts") or ctx.get("turn_started_ts") or 0.0),
                "invoked_skills": list((raw_tstate or {}).get("invoked_skills") or ()),
                "unachieved": dict((raw_tstate or {}).get("unachieved") or {}),
                "holes_touched": set((raw_tstate or {}).get("holes_touched") or ()),
                "pending_receipts": list((raw_tstate or {}).get("pending_receipts") or ()),
                "followup_scheduled": bool((raw_tstate or {}).get("followup_scheduled")),
            }
            active_holes_snap = [
                dict(h) for h in (getattr(self, "_active_holes", None) or {}).values()
                if isinstance(h, dict) and h.get("chat") == chat
            ]
            pending_checks_snap = [
                dict(p) for p in (getattr(self, "_pending_checks", None) or ())
                if isinstance(p, dict) and p.get("chat") == chat
            ]

        started_ts = tstate["started_ts"]
        touched_holes = tstate["holes_touched"]
        open_holes: list[dict[str, Any]] = []
        unclosed: list[dict[str, Any]] = []
        pending_receipts: list[dict[str, Any]] = list(tstate["pending_receipts"])
        seen_unclosed_keys: set[tuple[str, str]] = set()

        for h in active_holes_snap:
            hid = str(h.get("hole_id") or "")
            created = float(h.get("created_at") or 0.0)
            in_turn = (hid in touched_holes) or (started_ts > 0.0 and created >= started_ts - 0.5)
            if not in_turn:
                continue
            status = str(h.get("status") or "open").strip().lower()
            if status == "open":
                rec = {
                    "kind": "achieve_hole",
                    "hole_id": hid,
                    "skill": str(h.get("parent_skill") or ""),
                    "goal": str(h.get("goal") or ""),
                    "achieves": h.get("parent_achieves"),
                    "attempts": int(h.get("attempts") or 0),
                    "max_attempts": int(h.get("max_attempts") or 3),
                    "last_check_output": str(h.get("last_check_output") or "")[:500],
                }
                open_holes.append(rec)
                key = (rec["skill"], hid)
                if key not in seen_unclosed_keys:
                    seen_unclosed_keys.add(key)
                    unclosed.append(rec)
            elif status == "pending_receipt":
                pending_receipts.append({
                    "skill": str(h.get("parent_skill") or ""),
                    "hole_id": hid,
                    "check_id": h.get("pending_check_id"),
                })

        for rec in tstate["unachieved"].values():
            key = (str(rec.get("skill") or ""), str(rec.get("hole_id") or ""))
            if key not in seen_unclosed_keys:
                seen_unclosed_keys.add(key)
                unclosed.append(dict(rec))

        for p in pending_checks_snap:
            created = float(p.get("created_at") or 0.0)
            if started_ts > 0.0 and created >= started_ts - 0.5:
                cid = p.get("check_id")
                if not any(pr.get("check_id") == cid for pr in pending_receipts):
                    pending_receipts.append({
                        "skill": str(p.get("skill") or ""),
                        "check_id": cid,
                        "hole_id": p.get("hole_id"),
                    })

        stop_block_count = int(ctx.get("stop_block_count") or 0)
        tool_calls = list(ctx.get("tool_calls_in_turn") or ())
        skills_invoked = list(dict.fromkeys([*tstate["invoked_skills"], *(ctx.get("skills_invoked_in_turn") or ())]))
        followup_scheduled = bool(tstate["followup_scheduled"] or ctx.get("followup_scheduled_in_turn"))
        last_msg = str(ctx.get("last_assistant_message") or "")
        turn_level = str(ctx.get("turn_level") or self.levels.get(chat, "own"))
        turn_whose = str(ctx.get("turn_whose") or turn_level)
        job_kind = str(ctx.get("job_kind") or "owner")

        meta = self.chats.meta(chat) if hasattr(self, "chats") else {}
        bound_place = meta.get("place") if isinstance(meta, dict) else None
        action_desc = {
            "name": "before_stop",
            "verb": "before_stop",
            "chat": chat,
            "place": bound_place,
            "others": self._is_shared_chat(chat),
            "args": {
                "stop_block_count": stop_block_count,
                "turn_level": turn_level,
                "job_kind": job_kind,
            },
        }
        base_view = self._view(chat=chat, action=action_desc)
        facts = dict(base_view.get("facts") or {})
        facts.update({
            "last_assistant_message": last_msg,
            "stop_block_count": stop_block_count,
            "stop_hook_active": stop_block_count > 0,
            "turn_level": turn_level,
            "turn_whose": turn_whose,
            "job_kind": job_kind,
            "tool_calls_in_turn": tool_calls,
            "tool_calls_count": len(tool_calls),
            "skills_invoked_in_turn": skills_invoked,
            "unclosed_contracts": unclosed,
            "unclosed_contract_count": len(unclosed),
            "turn_has_unclosed_contract": len(unclosed) > 0,
            "open_active_holes": open_holes,
            "open_active_holes_count": len(open_holes),
            "pending_receipts_in_turn": pending_receipts,
            "turn_has_pending_receipt": len(pending_receipts) > 0,
            "turn_has_scheduled_followup": followup_scheduled,
        })
        view = {**base_view, "facts": facts, "action": action_desc}

        block_hit: dict[str, Any] = {}

        def _accept_guard(node: dict[str, Any]) -> bool:
            do = node.get("do")
            return isinstance(do, dict) and any(k in do for k in ("block_stop", "skill", "nothing"))

        def _format_unclosed_details() -> str:
            lines: list[str] = []
            for item in unclosed[:5]:
                sk = str(item.get("skill") or "skill")
                goal = str(item.get("goal") or item.get("achieves") or "").strip()
                hid = str(item.get("hole_id") or "").strip()
                out = str(item.get("last_check_output") or item.get("check_output") or "").strip()
                head = f"- {sk}" + (f" ({goal})" if goal else "") + (f" [hole_id={hid}]" if hid else "")
                if out:
                    head += f": {out[:240]}"
                lines.append(head)
            return "\n".join(lines)

        def _exec_guard(node: dict[str, Any], tick_view: dict[str, Any]) -> str:
            do = node.get("do") if isinstance(node.get("do"), dict) else {}
            if "nothing" in do:
                return SUCCESS
            if "block_stop" in do:
                bs = do["block_stop"]
                raw_reason = ""
                raw_detail = ""
                max_b = DEFAULT_BEFORE_STOP_MAX_BLOCKS
                if isinstance(bs, dict):
                    raw_reason = str(bs.get("reason") or "").strip()
                    raw_detail = str(bs.get("detail") or "").strip()
                    if bs.get("max_blocks") is not None:
                        try:
                            max_b = min(MAX_BEFORE_STOP_BLOCKS, max(1, int(bs["max_blocks"])))
                        except (TypeError, ValueError):
                            max_b = DEFAULT_BEFORE_STOP_MAX_BLOCKS
                elif isinstance(bs, str):
                    raw_reason = bs.strip()
                reason_text = raw_reason or str(node.get("about") or node.get("name") or "turn closing check failed")
                if raw_detail:
                    reason_text = f"{reason_text}\n{raw_detail}"
                if unclosed and (node.get("name") == "unclosed_contract_guard" or "unclosed" in reason_text.lower()):
                    details = _format_unclosed_details()
                    if details:
                        reason_text = f"{reason_text}\n{details}"
                block_hit.clear()
                block_hit.update({
                    "blocked": True,
                    "node": str(node.get("name") or "before_stop"),
                    "reason": reason_text,
                    "max_blocks": max_b,
                })
                return SUCCESS
            if "skill" in do:
                skill_name = str(do.get("skill") or "").strip()
                if not skill_name:
                    return FAILURE
                leaf_args = dict(do.get("args") or {}) if isinstance(do.get("args"), dict) else {}
                skill_args = {
                    **leaf_args,
                    "last_assistant_message": last_msg,
                    "stop_block_count": stop_block_count,
                    "turn_level": turn_level,
                    "job_kind": job_kind,
                    "tool_calls_in_turn": tool_calls,
                    "unclosed_contracts": unclosed,
                    "turn_has_scheduled_followup": followup_scheduled,
                }
                skill_event = {
                    "kind": "turn.before_stop",
                    "scope": "internal",
                    "chat": chat,
                    "place": bound_place,
                    "own": True,
                    "data": {
                        "stop_block_count": stop_block_count,
                        "turn_level": turn_level,
                        "last_assistant_message": last_msg[:2000],
                    },
                }
                res = self.run_skill(
                    chat,
                    skill_name,
                    skill_args,
                    skill_event,
                    {"node": node["name"], "manual": False, "_suppress_fail_wake": True, "_before_stop": True},
                )
                if not isinstance(res, dict):
                    return FAILURE
                parsed: dict[str, Any] | None = None
                raw_res = res.get("result")
                if isinstance(raw_res, dict):
                    parsed = raw_res
                elif isinstance(raw_res, str) and raw_res.strip().startswith("{"):
                    try:
                        cand = json.loads(raw_res.strip())
                        if isinstance(cand, dict):
                            parsed = cand
                    except Exception:
                        parsed = None
                should_block = bool(
                    res.get("block_stop") is True
                    or (parsed is not None and parsed.get("block_stop") is True)
                    or res.get("end") in ("unachieved", "failed")
                    or res.get("check_status") in ("unachieved", "failed")
                )
                if not should_block:
                    return FAILURE
                diag = (
                    str((parsed or {}).get("reason") or "").strip()
                    or str(res.get("reason") or "").strip()
                    or str(res.get("check_output") or "").strip()
                    or str(node.get("about") or f"before_stop skill {skill_name} blocked turn close")
                )
                max_b = DEFAULT_BEFORE_STOP_MAX_BLOCKS
                raw_mb = (parsed or {}).get("max_blocks") if parsed is not None else res.get("max_blocks")
                if raw_mb is not None:
                    try:
                        max_b = min(MAX_BEFORE_STOP_BLOCKS, max(1, int(raw_mb)))
                    except (TypeError, ValueError):
                        max_b = DEFAULT_BEFORE_STOP_MAX_BLOCKS
                block_hit.clear()
                block_hit.update({
                    "blocked": True,
                    "node": str(node.get("name") or skill_name),
                    "skill": skill_name,
                    "reason": diag,
                    "max_blocks": max_b,
                })
                return SUCCESS
            return FAILURE

        self.tree.tick(
            view,
            root_name="before_stop",
            executor=_exec_guard,
            accept=_accept_guard,
            record_use=True,
        )
        return dict(block_hit) if block_hit.get("blocked") else None

    def rollback_consolidation_batch(
        self,
        batch_id: str,
        *,
        authority: str = "owner",
        force: bool = False,
        chat: str = MAIN,
    ) -> dict:
        """Owner-gated dual-mode rollback for a persisted ConsolidationBatch (I6 / G4a + G4b):
        journal-level atomic commit + surgical inverse patches (not cross-store 2PC; store writes
        occur before batch journal commit)."""
        return self.maintenance.rollback_consolidation_batch(
            batch_id,
            authority=authority,
            force=force,
            chat=chat,
        )

    def list_consolidation_batches(self, *, limit: int = 20) -> list[dict]:
        """Read-only list of persisted ConsolidationBatch records (newest first)."""
        return self.maintenance.list_consolidation_batches(limit=limit)

    def get_consolidation_batch(self, batch_id: str) -> dict | None:
        """Read-only lookup of a single ConsolidationBatch record with integrity check."""
        return self.maintenance.get_consolidation_batch(batch_id)

    def _ensure_maintenance_chat(self) -> str:
        """Ensure the internal background maintenance lane exists (invisible to user listings)."""
        self.chats.ensure(MAINTENANCE, kind="maintenance", title="Background maintenance")
        return MAINTENANCE

    def _build_review_transcript_snapshot(
        self,
        source_chat: str,
        *,
        max_records: int = 32,
        max_chars: int = 8000,
    ) -> dict:
        """Build a bounded, read-only excerpt of recent turns from `source_chat` without
        acquiring its `.turn.lock`, changing its `busy` state, or mutating its prompt cache."""
        meta = self.chats.meta(source_chat) if hasattr(self.chats, "meta") else {}
        bound_place = meta.get("place") if isinstance(meta, dict) else None
        raw_rows = self.chats.read(source_chat, limit=120)
        skip_events = frozenset({
            "model_request", "model_reply", "model_cancelled",
            "queued", "wake_queued", "turn_started", "opened", "checkpoint",
            "span_start", "span_end", "msg_reaction",
        })
        filtered = [r for r in raw_rows if isinstance(r, dict) and r.get("event") not in skip_events]
        compact: list[dict] = []
        used_chars = 0
        for row in reversed(filtered[-max_records:]):
            ev = str(row.get("event") or "")
            entry: dict = {"event": ev}
            if row.get("seq") is not None:
                entry["seq"] = row["seq"]
            if ev in ("user", "reply", "commentary"):
                txt = str(row.get("text") or "").strip()
                if not txt:
                    continue
                cap = 1200 if ev == "user" else 1500
                entry["text"] = txt[:cap]
            elif ev == "action":
                entry["verb"] = str(row.get("verb") or "")[:80]
                args = row.get("args")
                if isinstance(args, dict) and args:
                    entry["args"] = json.dumps(args, ensure_ascii=False)[:300]
            elif ev == "outcome":
                entry["verb"] = str(row.get("verb") or "")[:80]
                if row.get("end"):
                    entry["end"] = str(row["end"])[:40]
                if row.get("reason"):
                    entry["reason"] = str(row["reason"])[:300]
                elif row.get("result") is not None:
                    res_txt = (
                        json.dumps(row["result"], ensure_ascii=False)
                        if isinstance(row["result"], (dict, list))
                        else str(row["result"])
                    )
                    entry["result"] = res_txt[:300]
            elif ev == "error":
                entry["error"] = str(row.get("error") or "")[:400]
            elif ev == "event":
                data = row.get("data") if isinstance(row.get("data"), dict) else {}
                txt = str(data.get("text") or "").strip()
                if not txt and not row.get("kind"):
                    continue
                entry["kind"] = str(row.get("kind") or "")[:60]
                if data.get("name") or data.get("from") or data.get("sender"):
                    entry["sender"] = str(data.get("name") or data.get("from") or data.get("sender"))[:60]
                if txt:
                    entry["text"] = txt[:800]
            elif ev == "done":
                note = str(row.get("note") or "").strip()
                if not note:
                    continue
                entry["note"] = note[:300]
            elif ev == "learned":
                entry["kind"] = str(row.get("kind") or "")[:40]
                entry["name"] = str(row.get("name") or "")[:80]
            else:
                continue
            cost = len(json.dumps(entry, ensure_ascii=False))
            if used_chars + cost > max_chars and compact:
                break
            compact.append(entry)
            used_chars += cost
        compact.reverse()

        recent_findings: list[str] = []
        try:
            conv_path = self.chats.folder(source_chat) / "brain" / "conversation.json"
            if conv_path.exists():
                conv = read(conv_path, {})
                msgs = conv.get("messages") if isinstance(conv, dict) else None
                if isinstance(msgs, list):
                    for m in msgs[-8:]:
                        if not isinstance(m, dict):
                            continue
                        role = m.get("role")
                        content_val = m.get("content")
                        if isinstance(content_val, str) and content_val.strip() and role in ("tool", "assistant"):
                            recent_findings.append(f"[{role}] " + content_val.strip()[:500])
        except Exception:
            pass

        return {
            "source_chat": source_chat,
            "source_title": str(meta.get("title") or source_chat) if isinstance(meta, dict) else source_chat,
            **({"source_place": bound_place} if bound_place else {}),
            "records": compact,
            **({"recent_findings": recent_findings[-4:]} if recent_findings else {}),
        }

    def submit_quiet_review(self, source_chat: str) -> None:
        """Schedule a silent, bounded reflection wake on the dedicated internal maintenance
        lane (`MAINTENANCE`), completely decoupled from `source_chat` and `MAIN`."""
        if self.closing.is_set() or self.paused or self.asleep_since:
            return
        if not source_chat or source_chat == MAINTENANCE:
            return
        src_meta = self.chats.meta(source_chat)
        if src_meta.get("archived"):
            self._clear_pending_review(source_chat)
            return
        if self.learning.mode() not in ("on", "review_first", "replay_always"):
            return
        self._ensure_maintenance_chat()
        with self._ready:
            # Avoid duplicate queued review jobs for the same source_chat.
            if any(
                j.data.get("review_only")
                and not j.data.get("dream_only")
                and (j.data.get("source_chat") or j.chat) == source_chat
                for j in self.queues.get(MAINTENANCE, ())
            ):
                return
        snapshot = self._build_review_transcript_snapshot(source_chat)
        bound_place_id = src_meta.get("place") if isinstance(src_meta, dict) else None
        with self.learning._lock:
            self.learning._reviewing += 1
        from harness_agent.runtime.life import Job
        job = Job(
            "wake",
            MAINTENANCE,
            why=["quiet learning review"],
            whose="own",
            node="quiet_review",
            review_only=True,
            source_chat=source_chat,
            source_place=bound_place_id,
            transcript_snapshot=snapshot,
        )
        self._submit(job, persist=False)

    def submit_quiet_dream(
        self,
        *,
        hot_memories=(),
        scoped_memories=(),
        recent_turns=(),
        hot_memories_total: int | None = None,
        hot_memories_omitted: int = 0,
        scoped_memories_total: int | None = None,
        scoped_memories_omitted: int = 0,
        hot_worst_view: dict | None = None,
        tree_memory_ledger: dict | None = None,
        topology_audit: dict | None = None,
    ) -> bool:
        """Schedule a silent dreaming consolidation wake on the dedicated internal maintenance
        lane (`MAINTENANCE`), completely decoupled from `MAIN`."""
        if self.closing.is_set() or self.paused or self.asleep_since:
            return False
        if self.learning.mode() not in ("on", "review_first", "replay_always"):
            return False
        self._ensure_maintenance_chat()
        with self._ready:
            cur = self.current.get(MAINTENANCE)
            if cur is not None and cur.data.get("dream_only"):
                return False
            if any(j.data.get("dream_only") for j in self.queues.get(MAINTENANCE, ())):
                return False
        with self.learning._lock:
            self.learning._reviewing += 1
        hot_list = list(hot_memories or ())
        scoped_list = list(scoped_memories or ())
        eff_hot_total = len(hot_list) if hot_memories_total is None else max(len(hot_list), int(hot_memories_total))
        eff_hot_omitted = max(int(hot_memories_omitted or 0), max(0, eff_hot_total - len(hot_list)))
        eff_scoped_total = len(scoped_list) if scoped_memories_total is None else max(len(scoped_list), int(scoped_memories_total))
        eff_scoped_omitted = max(int(scoped_memories_omitted or 0), max(0, eff_scoped_total - len(scoped_list)))
        from harness_agent.runtime.life import Job
        job = Job(
            "wake",
            MAINTENANCE,
            why=["quiet dreaming consolidation"],
            whose="own",
            node="dreaming",
            review_only=True,
            dream_only=True,
            hot_memories=hot_list,
            scoped_memories=scoped_list,
            recent_turns=list(recent_turns or ()),
            hot_memories_total=eff_hot_total,
            hot_memories_omitted=eff_hot_omitted,
            scoped_memories_total=eff_scoped_total,
            scoped_memories_omitted=eff_scoped_omitted,
            hot_worst_view=dict(hot_worst_view) if isinstance(hot_worst_view, dict) else None,
            tree_memory_ledger=dict(tree_memory_ledger) if isinstance(tree_memory_ledger, dict) else None,
            topology_audit=dict(topology_audit) if isinstance(topology_audit, dict) else None,
        )
        self._submit(job, persist=False)
        return True

    # -- Unified WorldEngine lifecycle, embodiment sync, and collision ingestion ----------

    def _init_world_engine(self) -> None:
        """Mount unified `WorldEngine` (shared across residents when attached to `commons_space`)."""
        from harness_agent.places.world_engine import WORLD_STATE_FILENAME, WorldEngine

        if self.commons_space is not None:
            self.world = self.commons_space.world_engine
        else:
            self.world = WorldEngine(
                state_path=self.identity.directory / WORLD_STATE_FILENAME,
                clock=self.clock,
            )
        self.world.subscribe(self.identity.id, self._on_world_rule_event)
        self._sync_world_agent(emit_rules=False)

    def _bind_shared_world_engine(self, commons_space) -> None:
        """Switch or bind this `Life` onto `commons_space.world_engine` so co-located agents share one world."""
        shared = commons_space.world_engine
        prev = getattr(self, "world", None)
        if prev is not None and prev is not shared:
            try:
                prev.unsubscribe(self.identity.id)
            except Exception:
                pass
            try:
                shared.merge_from(prev)
            except Exception:
                pass
        self.world = shared
        self.world.subscribe(self.identity.id, self._on_world_rule_event)
        for place_obj in list(self.places.values()):
            if hasattr(place_obj, "bind_world"):
                place_obj.bind_world(self.world)
        self._sync_world_agent(emit_rules=False)

    def _world_budget_ratio(self) -> float:
        try:
            day = self.identity.account().day()
            limit = float(day.get("daily_budget") or 0.0)
            spent = float(day.get("cost_usd") or 0.0)
            if limit > 0.0:
                return max(0.0, min(1.0, (limit - spent) / limit))
        except Exception:
            pass
        return 1.0

    def _world_active_place(self, chat: str | None = None) -> str | None:
        if chat:
            room = self._commons_room_of(chat)
            if room:
                return f"room:{room}"
            meta = self.chats.meta(chat)
            if meta.get("place"):
                return str(meta["place"])
        return None

    def _sync_world_agent(
        self,
        *,
        chat: str | None = None,
        place: str | None = None,
        presence: str | None = None,
        body: dict | None = None,
        busy: bool | None = None,
        asleep: bool | None = None,
        emit_rules: bool = True,
    ) -> None:
        world = getattr(self, "world", None)
        if world is None:
            return
        try:
            pres_text = presence
            if pres_text is None:
                raw_pres = self.identity.presence() or {}
                pres_text = str(raw_pres.get("text") or "")
            eff_place = place if place is not None else self._world_active_place(chat)
            eff_body = body if body is not None else (
                dict(self._last_body_frame)
                if isinstance(getattr(self, "_last_body_frame", None), dict)
                else None
            )
            eff_busy = bool(busy) if busy is not None else bool(any(c != MAINTENANCE for c in self.busy))
            eff_asleep = bool(asleep) if asleep is not None else bool(self.asleep_since)
            world.sync_agent(
                self.identity.id,
                name=self.identity.name,
                place=eff_place,
                presence=pres_text,
                body=eff_body,
                busy=eff_busy,
                asleep=eff_asleep,
                budget_ratio=self._world_budget_ratio(),
                emit_rules=emit_rules,
            )
            if world.watermark_for(self.identity.id) == 0 and world.version > 0:
                world.advance_watermark(self.identity.id, world.version)
        except Exception:
            pass

    def _on_world_rule_event(self, ev: dict) -> None:
        """Deliver objective world-rule collisions and peer co-observations into this Life's event stream."""
        if not isinstance(ev, dict) or self.closing.is_set() or not self.alive:
            return
        other_actor = str(ev.get("actor") or "").strip()
        if other_actor and other_actor != self.identity.id:
            # Possibly a queued wake's consequence, even when filtered out below: the loop only
            # re-checks settlement readiness and deadlines (no turn is dispatched from here).
            rearm = getattr(self, "_rearm_loop", None)
            if callable(rearm):
                rearm()
        kind = str(ev.get("kind") or "")
        if not (kind.startswith("world.rule.") or kind in ("world.peer_observed", "world.boundary_refused")):
            return
        aid = self.identity.id
        actor = str(ev.get("actor") or "").strip()
        place = str(ev.get("place") or "").strip() or None
        ev_ver = int(ev.get("version") or ev.get("world_seq") or 0)
        if kind == "world.rule.room_active":
            # Room messages already have native etiquette-aware delivery (`commons.message`,
            # including sidebar bystander suppression). Keep `room_active` in WorldEngine state
            # and `unread_world_changes` without bypassing room etiquette with a duplicate wake.
            return
        if kind == "world.rule.artifact_collided" and actor == aid and not ev.get("multi_author"):
            return
        if kind == "world.peer_observed":
            # Room messages & ambient member updates already have native ASP delivery
            # (`commons.message`, `commons.presence`, `commons.body`); avoid duplicating them
            # into room waiting queues while still keeping them in `WorldEngine.pending_for()`.
            targets = {str(t) for t in (ev.get("target_agents") or ())}
            if aid not in targets:
                return
            src_kind = str(ev.get("source_event_kind") or "")
            if src_kind in ("world.room_updated", "world.agent_updated", "world.rule.room_active"):
                if ev_ver > 0:
                    self.world.advance_watermark(aid, ev_ver)
                return
            if place and place != "commons" and place not in self.places and not ev.get("room"):
                if ev_ver > 0:
                    self.world.advance_watermark(aid, ev_ver)
                return
        else:
            if actor and actor != aid and (place is None or place not in self.places):
                return
        if ev_ver > 0 and self.world.watermark_for(aid) > ev_ver:
            return
        if ev.get("room") and "commons" in self.places:
            target_place = "commons"
        else:
            target_place = (
                place
                if (place and place in self.places)
                else ("commons" if "commons" in self.places and place == "commons" else None)
            )
        target_place_obj = self.places.get(target_place) if target_place else None
        is_shared_target = bool(
            ev.get("room")
            or target_place == "commons"
            or (
                target_place_obj is not None
                and str(getattr(target_place_obj, "kind", "") or "").strip().lower() in ("commons", "space")
            )
        )
        payload = {k: v for k, v in ev.items() if k != "kind"}
        payload["mediated"] = True
        payload["rule_cascade"] = True
        if actor:
            payload.setdefault("origin_actor", actor)
        if kind == "world.peer_observed":
            if is_shared_target:
                payload["others"] = True
            if ev.get("room"):
                payload.setdefault("chat", f"room:{ev['room']}")
        self.tell(
            target_place,
            {
                "type": kind,
                "source": "world_engine",
                "data": payload,
            },
        )

    def _ingest_world_event(self, place, kind: str, entry: dict, data: dict, *, own: bool) -> None:
        """Feed real personal-space file/check events into `self.world` and run local collision rules."""
        world = getattr(self, "world", None)
        if world is None:
            return
        if kind.startswith("world.rule.") or kind in ("world.peer_observed", "world.boundary_refused"):
            ev_ver = int(data.get("version") or data.get("world_seq") or 0)
            if ev_ver > 0:
                world.advance_watermark(self.identity.id, ev_ver)
            return
        actor = self.identity.id if own else str(data.get("sender") or data.get("origin_actor") or "")
        try:
            if kind == "folder.changed" and place:
                place_obj = self.places.get(place)
                folder = getattr(place_obj, "folder", None)
                files = data.get("files") if isinstance(data.get("files"), list) else []
                if folder is not None and files:
                    res = world.record_folder_files(
                        place,
                        folder,
                        [str(f) for f in files],
                        git_info=data.get("git") if isinstance(data.get("git"), dict) else None,
                        actor=actor or self.identity.id,
                    )
                    if isinstance(res, dict) and res.get("ok"):
                        ver = int(res.get("world_version") or res.get("version") or world.version or 0)
                        if ver > 0:
                            world.advance_watermark(self.identity.id, ver)
            elif kind == "asp.outcome" and entry.get("verb") == "folder.check" and place:
                end = str(entry.get("end") or "")
                res = world.record_quality_check(
                    place,
                    status="pass" if end == "done" else "fail",
                    summary=str(data.get("output") or end or "")[-240:],
                    command=str(data.get("command") or ""),
                    exit_code=data.get("exit"),
                    actor=actor or self.identity.id,
                    board_id=data.get("board_id"),
                    target_item=data.get("target_item"),
                )
                if isinstance(res, dict) and res.get("ok"):
                    ver = int(res.get("world_version") or res.get("version") or world.version or 0)
                    if ver > 0:
                        world.advance_watermark(self.identity.id, ver)
            elif kind in ("action.done", "action.failed") and place:
                is_check_like = bool(
                    data.get("check")
                    or data.get("status")
                    or data.get("verb") == "folder.check"
                    or data.get("exit") is not None
                    or data.get("exit_code") is not None
                )
                if is_check_like:
                    res = world.record_quality_check(
                        place,
                        status=str(data.get("status") or ("pass" if kind == "action.done" else "fail")),
                        summary=str(data.get("summary") or data.get("output") or "")[-240:],
                        command=str(data.get("command") or ""),
                        exit_code=data.get("exit") if data.get("exit") is not None else data.get("exit_code"),
                        actor=actor or self.identity.id,
                        board_id=data.get("board_id"),
                        target_item=data.get("target_item"),
                    )
                    if isinstance(res, dict) and res.get("ok"):
                        ver = int(res.get("world_version") or res.get("version") or world.version or 0)
                        if ver > 0:
                            world.advance_watermark(self.identity.id, ver)
            elif kind == "place.connected" and place and data.get("kind") == "folder":
                git_info = data.get("git") if isinstance(data.get("git"), dict) else None
                world.upsert_entity(
                    f"quality:{place}",
                    "quality",
                    source=str(data.get("folder") or place),
                    place=place,
                    data={
                        "place": place,
                        "status": "unknown",
                        "summary": "",
                        **({"git": dict(git_info)} if git_info else {}),
                    },
                )
        except Exception:
            pass
