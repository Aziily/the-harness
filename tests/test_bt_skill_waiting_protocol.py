"""Contract tests for the domain-agnostic BT program skill waiting-queue protocol:
- Opt-in `waiting`, `now`, `chat_busy` context injection (with legacy `**kw` compatibility).
- `defer` / `recheck_in` BT `RUNNING` semantics & BT `cooldown` coexistence.
- `consume_seqs` ordered partial pop across `escalate`, `Sequence`, and standalone leaves.
- L4 `safety.turn_level` scoping, urgent preemption, restart continuity, and concurrent tick safety.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (
    str(_ROOT / "tests"),
    str(_ROOT / "src"),
    str(_ROOT / "packages" / "agent"),
    str(_ROOT / "packages" / "external-agents"),
    str(_ROOT / "packages" / "workspace"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness.runtime.decision.model import USAGE, ChatReply
from harness_agent.memory.state import Identity
from harness_agent.places.chats import MAIN
from harness_agent.runtime.life import Life


def _wait_for(predicate, timeout: float = 8.0, interval: float = 0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    return predicate()


class _Clock:
    def __init__(self, start: float = 1_796_400_000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now


class _NoTasks:
    def run(self, *_a, **_kw):
        raise AssertionError("no task execution expected in unit test")


class _StubModel:
    model = "stub-offline"

    def __init__(self, *, on_complete=None):
        self.calls: list[tuple[str, list]] = []
        self._on_complete = on_complete

    def complete(self, system, messages, **_kw):
        self.calls.append((system, messages))
        if callable(self._on_complete):
            self._on_complete(system, messages)
        return ChatReply(text="<done>ok</done>", usage=dict(USAGE))


class _StubChannelPlace:
    def __init__(self, place_id: str = "chan", *, proactive: str = "learn", folder: Path | None = None):
        self.id = place_id
        self.kind = "channel"
        self.title = "Channel"
        self.folder = folder
        self.row = {"id": place_id, "kind": "channel", "title": "Channel", "proactive": proactive}
        self.presence = None

    def close(self) -> None:
        pass


def _ev_entry(
    label: str,
    *,
    tag: str = "default",
    reason: str = "update",
    addressed: bool = True,
    owner: bool = False,
    others: bool = False,
    extra: dict | None = None,
) -> dict:
    data: dict = {
        "label": label,
        "tag": tag,
        "reason": reason,
        "addressed": addressed,
        "owner": owner,
        "others": others,
    }
    if extra:
        data.update(extra)
    return {"type": "chan.item", "data": data}


def _call_text(call: tuple[str, list]) -> str:
    system, messages = call
    parts = [str(system)]
    for m in messages:
        parts.append(str(m.get("content") or "") if isinstance(m, dict) else str(m))
    return "\n".join(parts)


class BtSkillWaitingProtocolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {
                "HARNESS_DATA": str(self.root / "data"),
                "HARNESS_HOME": str(self.root / "home"),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        self._env.start()
        self._closables: list = []

    def tearDown(self):
        for obj in reversed(self._closables):
            try:
                obj.close()
            except Exception:
                pass
        self._closables.clear()
        self._env.stop()
        self._tmp.cleanup()

    def _track(self, obj):
        self._closables.append(obj)
        return obj

    def _make_life(
        self,
        ident: Identity,
        model: _StubModel,
        clock: _Clock,
        *,
        proactive: str = "learn",
        place_folder: Path | None = None,
    ) -> tuple[Life, str]:
        life = self._track(
            Life(
                ident,
                model=lambda *_a, **_kw: model,
                tasks=lambda _row: _NoTasks(),
                clock=clock,
                orient_on_start=False,
            )
        )
        life.blank_llm_fn = lambda *_a, **_kw: ""
        for _idle_node in ("active_idle", "idle_fallback"):
            if life.tree.node(_idle_node) is not None:
                life.tree.evolve(authority="owner", op="disable", name=_idle_node)
        life.places["chan"] = _StubChannelPlace("chan", proactive=proactive, folder=place_folder)
        chat = "place-chan"
        life.chats.ensure(chat, kind="place", title="Channel", place="chan")
        return life, chat

    def _learn(self, life: Life, name: str, code: str, test_code: str) -> None:
        res = life.learning.learn_skill(
            MAIN,
            {"name": name, "description": f"Synthetic skill {name}", "code": code, "test": test_code},
        )
        self.assertEqual(res.get("learned"), name, res)

    def test_01_legacy_var_kwargs_compat_and_opt_in_context_injection(self):
        clock = _Clock(1_796_400_000.0)
        model = _StubModel()
        life, chat = self._make_life(Identity("proto-compat"), model, clock, proactive="learn")

        self._learn(
            life,
            "legacy_kw",
            "def main(**kw):\n    return {'keys': sorted(kw.keys())}\n",
            "assert main(a=1) == {'keys': ['a']}\n",
        )
        out_legacy = life.run_skill(chat, "legacy_kw", {"custom_arg": 7}, {"kind": "chan.item", "data": {"foo": "bar"}}, None)
        self.assertEqual(out_legacy.get("end"), "done", out_legacy)
        payload = json.loads(out_legacy["result"].strip().splitlines()[-1])
        self.assertIn("custom_arg", payload["keys"])
        self.assertIn("foo", payload["keys"])
        self.assertNotIn("waiting", payload["keys"])
        self.assertNotIn("now", payload["keys"])
        self.assertNotIn("chat_busy", payload["keys"])

        self._learn(
            life,
            "opt_in_ctx",
            (
                "def main(event=None, waiting=None, now=None, chat_busy=False, **kw):\n"
                "    return {'n_waiting': len(waiting or []), 'now': now, 'chat_busy': chat_busy}\n"
            ),
            "assert main({}, waiting=[{'seq': 1}], now=12.5, chat_busy=True) == {'n_waiting': 1, 'now': 12.5, 'chat_busy': True}\n",
        )
        # Untrusted event.data keys named waiting/now/chat_busy must NOT spoof runtime context.
        spoof_ev = {
            "seq": 10,
            "kind": "chan.item",
            "scope": "world",
            "data": {"waiting": [], "now": 0.0, "chat_busy": True},
        }
        out_opt = life.run_skill(chat, "opt_in_ctx", {}, spoof_ev, None)
        self.assertEqual(out_opt.get("end"), "done", out_opt)
        opt_payload = json.loads(out_opt["result"].strip().splitlines()[-1])
        self.assertEqual(opt_payload["n_waiting"], 1)
        self.assertEqual(opt_payload["now"], clock.now)
        self.assertIs(opt_payload["chat_busy"], False)

    def test_02_defer_recheck_in_deadline_extension_and_bt_cooldown_coexistence(self):
        clock = _Clock(1_796_401_000.0)
        t0 = clock.now
        model = _StubModel()
        life, chat = self._make_life(Identity("proto-debounce"), model, clock, proactive="learn")

        debounce_code = (
            "def main(event=None, waiting=None, now=None, window_s=60.0, **kw):\n"
            "    rows = [r for r in (waiting or []) if isinstance(r, dict) and r.get('kind') == 'chan.item']\n"
            "    if not rows:\n"
            "        return {'recheck_in': None}\n"
            "    latest = max(float(r.get('time') or now) for r in rows)\n"
            "    rem = (latest + float(window_s)) - float(now)\n"
            "    if rem > 1e-6:\n"
            "        return {'recheck_in': round(rem, 3)}\n"
            "    return {'escalate': f'quiet batch of {len(rows)}', 'consume_seqs': [r['seq'] for r in rows if 'seq' in r], 'recheck_in': None}\n"
        )
        debounce_test = (
            "assert main(waiting=[{'kind': 'chan.item', 'seq': 1, 'time': 100.0}], now=110.0, window_s=60.0) == {'recheck_in': 50.0}\n"
            "assert main(waiting=[{'kind': 'chan.item', 'seq': 1, 'time': 100.0}], now=170.0, window_s=60.0)['consume_seqs'] == [1]\n"
        )
        self._learn(life, "sliding_debounce", debounce_code, debounce_test)
        life.tree.evolve(
            op="add",
            name="debounce_items",
            parent="dispatch",
            order=450.0,
            kind="leaf",
            about="hold items until 60s quiet window expires",
            when={"event": "chan.item"},
            do={"skill": "sliding_debounce", "args": {"window_s": 60.0}},
            authority="own",
        )
        life.start()

        # Arrival 1 at t0 -> held until t0 + 60; no model wake, no skill.completed emitted.
        life._event("chan", _ev_entry("item-1"))
        self.assertEqual(len(model.calls), 0)
        self.assertAlmostEqual(life._cooldown_recheck_at[chat], t0 + 60.0, delta=0.5)
        self.assertFalse(any(r.get("event") == "skill.completed" for r in life.chats.read(chat, limit=50)))

        # Arrival 2 at t0 + 20 -> sliding deadline extends from t0 + 60 to t0 + 80 (replaces stale deadline!).
        clock.now = t0 + 20.0
        life._event("chan", _ev_entry("item-2"))
        self.assertEqual(len(model.calls), 0)
        self.assertAlmostEqual(life._cooldown_recheck_at[chat], t0 + 80.0, delta=0.5)

        # BT decorator cooldown coexistence: an earlier active _bt_cooldown_at takes precedence via min().
        life._bt_cooldown_at[chat] = t0 + 50.0
        life._schedule_recheck_deadline(chat, t0 + 80.0, now=t0 + 20.0)
        self.assertAlmostEqual(life._cooldown_recheck_at[chat], t0 + 50.0, delta=0.1)
        life._bt_cooldown_at.pop(chat, None)
        life._schedule_recheck_deadline(chat, t0 + 80.0, now=t0 + 20.0)

        # Tick at t0 + 61 -> still holding (extended deadline is t0 + 80).
        clock.now = t0 + 61.0
        life._tick()
        self.assertEqual(len(model.calls), 0)

        # Tick at t0 + 81 -> matures and escalates both events.
        clock.now = t0 + 81.0
        life._tick()
        self.assertTrue(_wait_for(lambda: len(model.calls) >= 1 and chat not in life.busy))
        self.assertEqual(len(model.calls), 1)
        txt = _call_text(model.calls[0])
        self.assertIn("item-1", txt)
        self.assertIn("item-2", txt)
        self.assertFalse(life.waiting.get(chat))

    def test_03_partial_ordered_consume_seqs_escalation_and_concurrent_tick_safety(self):
        clock = _Clock(1_796_402_000.0)
        t0 = clock.now
        model = _StubModel()
        life, chat = self._make_life(Identity("proto-partial"), model, clock, proactive="learn")

        priority_code = (
            "def main(event=None, waiting=None, now=None, chat_busy=False, **kw):\n"
            "    rows = [r for r in (waiting or []) if isinstance(r, dict) and r.get('kind') == 'chan.item']\n"
            "    if not rows:\n"
            "        return {'recheck_in': None}\n"
            "    if chat_busy:\n"
            "        return {'defer': True, 'recheck_in': 10.0}\n"
            "    ts_of = lambda r: float(r['time']) if r.get('time') is not None else float(now)\n"
            "    fast = [r for r in rows if (r.get('data') or {}).get('tag') == 'fast']\n"
            "    slow = [r for r in rows if (r.get('data') or {}).get('tag') == 'slow']\n"
            "    if fast and float(now) >= ts_of(fast[0]) + 30.0:\n"
            "        ordered = [r['seq'] for r in reversed(fast) if 'seq' in r]\n"
            "        rem = max(0.0, (ts_of(slow[0]) + 70.0) - float(now)) if slow else None\n"
            "        return {'escalate': 'fast batch ready', 'consume_seqs': ordered, 'recheck_in': rem}\n"
            "    if slow and float(now) >= ts_of(slow[0]) + 70.0:\n"
            "        return {'escalate': 'slow batch ready', 'consume_seqs': [r['seq'] for r in slow if 'seq' in r], 'recheck_in': None}\n"
            "    deadlines = []\n"
            "    if fast:\n"
            "        deadlines.append(max(0.0, (ts_of(fast[0]) + 30.0) - float(now)))\n"
            "    if slow:\n"
            "        deadlines.append(max(0.0, (ts_of(slow[0]) + 70.0) - float(now)))\n"
            "    return {'recheck_in': min(deadlines)}\n"
        )
        priority_test = (
            "rows = [{'kind': 'chan.item', 'seq': 1, 'time': 0.0, 'data': {'tag': 'fast'}},"
            " {'kind': 'chan.item', 'seq': 2, 'time': 0.0, 'data': {'tag': 'slow'}},"
            " {'kind': 'chan.item', 'seq': 3, 'time': 5.0, 'data': {'tag': 'fast'}}]\n"
            "r = main(waiting=rows, now=35.0)\n"
            "assert r['consume_seqs'] == [3, 1] and r['recheck_in'] == 35.0\n"
        )
        self._learn(life, "priority_batcher", priority_code, priority_test)
        life.tree.evolve(
            op="add",
            name="priority_rule",
            parent="dispatch",
            order=450.0,
            kind="leaf",
            about="drain fast tag in reverse order before slow tag",
            when={"event": "chan.item"},
            do={"skill": "priority_batcher"},
            authority="own",
        )
        life.start()

        life._event("chan", _ev_entry("fast-first", tag="fast"))
        life._event("chan", _ev_entry("slow-item", tag="slow"))
        clock.now = t0 + 5.0
        life._event("chan", _ev_entry("fast-second", tag="fast"))
        self.assertEqual(len(model.calls), 0)

        # At t0 + 35: fast batch matures in exact reversed consume_seqs order [fast-second, fast-first]; slow stays waiting!
        clock.now = t0 + 35.0
        life._tick()
        self.assertTrue(_wait_for(lambda: len(model.calls) >= 1 and chat not in life.busy))
        turn1 = _call_text(model.calls[0])
        self.assertLess(turn1.find("fast-second"), turn1.find("fast-first"))
        self.assertNotIn("slow-item", turn1)

        self.assertTrue(_wait_for(lambda: chat in life._cooldown_recheck_at))
        self.assertEqual([e["data"]["label"] for e in (life.waiting.get(chat) or ())], ["slow-item"])

        # At t0 + 75: trigger two concurrent _tick() calls -> slow-item must wake EXACTLY ONCE!
        clock.now = t0 + 75.0
        t_a = threading.Thread(target=life._tick)
        t_b = threading.Thread(target=life._tick)
        t_a.start()
        t_b.start()
        t_a.join(timeout=5.0)
        t_b.join(timeout=5.0)
        self.assertTrue(_wait_for(lambda: len(model.calls) >= 2 and chat not in life.busy))
        time.sleep(0.15)
        self.assertEqual(len(model.calls), 2)
        self.assertIn("slow-item", _call_text(model.calls[1]))
        self.assertFalse(life.waiting.get(chat))

    def test_04_l4_turn_level_authority_scoped_to_consumed_seqs(self):
        clock = _Clock(1_796_403_000.0)
        t0 = clock.now
        observed_levels: list[str] = []
        holder: dict[str, Life] = {}

        def _capture(_sys, _msgs):
            lf = holder["life"]
            observed_levels.append(lf.levels.get("place-chan", ""))

        model = _StubModel(on_complete=_capture)
        life, chat = self._make_life(Identity("proto-l4-level"), model, clock, proactive="learn")
        holder["life"] = life

        splitter_code = (
            "def main(event=None, waiting=None, now=None, chat_busy=False, **kw):\n"
            "    rows = [r for r in (waiting or []) if isinstance(r, dict) and r.get('kind') == 'chan.item']\n"
            "    if not rows:\n"
            "        return {'recheck_in': None}\n"
            "    if chat_busy:\n"
            "        return {'defer': True, 'recheck_in': 10.0}\n"
            "    ts_of = lambda r: float(r['time']) if r.get('time') is not None else float(now)\n"
            "    owners = [r for r in rows if (r.get('data') or {}).get('owner')]\n"
            "    others = [r for r in rows if not (r.get('data') or {}).get('owner')]\n"
            "    if owners and float(now) >= ts_of(owners[0]) + 20.0:\n"
            "        rem = 20.0 if others else None\n"
            "        return {'escalate': 'owner batch', 'consume_seqs': [r['seq'] for r in owners], 'recheck_in': rem}\n"
            "    if others and float(now) >= ts_of(others[0]) + 40.0:\n"
            "        return {'escalate': 'other batch', 'consume_seqs': [r['seq'] for r in others], 'recheck_in': None}\n"
            "    return {'recheck_in': 20.0}\n"
        )
        splitter_test = (
            "r = main(waiting=[{'kind': 'chan.item', 'seq': 1, 'time': 0.0, 'data': {'owner': True}}], now=25.0)\n"
            "assert r['consume_seqs'] == [1]\n"
        )
        self._learn(life, "authority_splitter", splitter_code, splitter_test)
        life.tree.evolve(
            op="add",
            name="authority_split_rule",
            parent="dispatch",
            order=450.0,
            kind="leaf",
            about="release owner events separately from untrusted events",
            when={"event": "chan.item"},
            do={"skill": "authority_splitter"},
            authority="own",
        )
        life.start()

        # Both an untrusted external `others=True` event and an `owner=True` event sit in waiting[chat].
        life._event("chan", _ev_entry("external-msg", owner=False, others=True))
        life._event("chan", _ev_entry("owner-msg", owner=True, others=False))
        self.assertEqual(len(model.calls), 0)

        # Turn 1 pops ONLY owner-msg -> turn_level must be "owner" (NOT downgraded by waiting external-msg!).
        clock.now = t0 + 25.0
        life._tick()
        self.assertTrue(_wait_for(lambda: len(observed_levels) >= 1 and chat not in life.busy))
        self.assertEqual(observed_levels[0], "owner")

        # Turn 2 pops external-msg -> turn_level must be "other".
        self.assertTrue(_wait_for(lambda: chat in life._cooldown_recheck_at))
        clock.now = t0 + 50.0
        life._tick()
        self.assertTrue(_wait_for(lambda: len(observed_levels) >= 2 and chat not in life.busy))
        self.assertEqual(observed_levels[1], "other")

    def test_05_urgent_full_wake_preempts_without_stranding_waiting_events(self):
        clock = _Clock(1_796_404_000.0)
        t0 = clock.now
        model = _StubModel()
        life, chat = self._make_life(Identity("proto-urgent"), model, clock, proactive="learn")

        hold_code = "def main(event=None, waiting=None, now=None, **kw):\n    return {'recheck_in': 60.0}\n"
        self._learn(life, "hold_60", hold_code, "assert main() == {'recheck_in': 60.0}\n")

        life.tree.evolve(
            op="add",
            name="chan_selector",
            parent="dispatch",
            order=450.0,
            kind="selector",
            about="urgent preempts held batch",
            when={"event": "chan.item"},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="urgent_mention",
            parent="chan_selector",
            order=10.0,
            kind="leaf",
            about="wake immediately on mention",
            when={"event": "chan.item", "match": {"reason": "mention"}},
            do={"wake": {"whose": "own"}},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="hold_normal",
            parent="chan_selector",
            order=20.0,
            kind="leaf",
            about="defer normal updates",
            when={"event": "chan.item"},
            do={"skill": "hold_60"},
            authority="own",
        )
        life.start()

        life._event("chan", _ev_entry("held-item"))
        self.assertEqual(len(model.calls), 0)
        self.assertEqual(len(life.waiting.get(chat) or ()), 1)

        clock.now = t0 + 10.0
        life._event("chan", _ev_entry("urgent-ping", reason="mention"))
        self.assertTrue(_wait_for(lambda: len(model.calls) >= 1 and chat not in life.busy))
        txt = _call_text(model.calls[0])
        self.assertIn("urgent-ping", txt)
        self.assertIn("held-item", txt)
        self.assertFalse(life.waiting.get(chat))

    def test_06_restart_continuity_restores_recheck_deadline_from_persisted_waiting(self):
        clock = _Clock(1_796_405_000.0)
        t0 = clock.now
        model1 = _StubModel()
        ident = Identity("proto-restart")
        life1, chat = self._make_life(ident, model1, clock, proactive="learn")

        timer_code = (
            "def main(event=None, waiting=None, now=None, **kw):\n"
            "    rows = [r for r in (waiting or []) if isinstance(r, dict) and r.get('kind') == 'chan.item']\n"
            "    if not rows:\n"
            "        return {'recheck_in': None}\n"
            "    first_ts = min(float(r['time']) if r.get('time') is not None else float(now) for r in rows)\n"
            "    rem = (first_ts + 60.0) - float(now)\n"
            "    if rem > 1e-6:\n"
            "        return {'recheck_in': round(rem, 3)}\n"
            "    return {'escalate': 'timer elapsed', 'consume_seqs': [r['seq'] for r in rows if 'seq' in r], 'recheck_in': None}\n"
        )
        self._learn(life1, "fixed_60_gate", timer_code, "assert main(waiting=[{'kind': 'chan.item', 'seq': 1, 'time': 0.0}], now=25.0) == {'recheck_in': 35.0}\n")
        life1.tree.evolve(
            op="add",
            name="fixed_60_rule",
            parent="dispatch",
            order=450.0,
            kind="leaf",
            about="hold 60s from first arrival",
            when={"event": "chan.item"},
            do={"skill": "fixed_60_gate"},
            authority="own",
        )
        life1.start()

        life1._event("chan", _ev_entry("persisted-item"))
        self.assertEqual(len(model1.calls), 0)
        clock.now = t0 + 15.0
        life1.close()

        # Boot fresh Life at t0 + 25 -> automatically restores t0 + 60 deadline from persisted waiting!
        clock.now = t0 + 25.0
        model2 = _StubModel()
        life2, chat2 = self._make_life(ident, model2, clock, proactive="learn")
        life2.start()

        self.assertTrue(_wait_for(lambda: chat2 in life2._cooldown_recheck_at))
        self.assertAlmostEqual(life2._cooldown_recheck_at[chat2], t0 + 60.0, delta=0.5)
        self.assertEqual(len(model2.calls), 0)

        clock.now = t0 + 55.0
        life2._tick()
        self.assertEqual(len(model2.calls), 0)

        clock.now = t0 + 61.0
        life2._tick()
        self.assertTrue(_wait_for(lambda: len(model2.calls) >= 1 and chat2 not in life2.busy))
        self.assertIn("persisted-item", _call_text(model2.calls[0]))
        self.assertFalse(life2.waiting.get(chat2))

    def test_07_sequence_consume_seqs_scopes_waiting_for_downstream_zero_llm_skill(self):
        clock = _Clock(1_796_406_000.0)
        model = _StubModel()
        out_dir = self.root / "seq-out"
        out_dir.mkdir()
        life, chat = self._make_life(Identity("proto-seq"), model, clock, proactive="do", place_folder=out_dir)

        gate_code = (
            "def main(event=None, waiting=None, **kw):\n"
            "    batch = [r for r in (waiting or []) if isinstance(r, dict) and (r.get('data') or {}).get('tag') == 'batch']\n"
            "    if len(batch) < 2:\n"
            "        return {'recheck_in': 30.0}\n"
            "    ordered = [batch[1]['seq'], batch[0]['seq']]\n"
            "    return {'consume_seqs': ordered, 'recheck_in': 30.0}\n"
        )
        gate_test = (
            "assert main(waiting=[{'seq': 1, 'data': {'tag': 'batch'}}]) == {'recheck_in': 30.0}\n"
            "assert main(waiting=[{'seq': 1, 'data': {'tag': 'batch'}}, {'seq': 2, 'data': {'tag': 'batch'}}]) == {'consume_seqs': [2, 1], 'recheck_in': 30.0}\n"
        )
        digest_code = (
            "import json\n"
            "from pathlib import Path\n\n"
            "def main(event=None, waiting=None, **kw):\n"
            "    labels = [(r.get('data') or {}).get('label') for r in (waiting or []) if isinstance(r, dict)]\n"
            "    Path('digest.json').write_text(json.dumps(labels), encoding='utf-8')\n"
            "    return {'labels': labels}\n"
        )
        digest_test = (
            "import tempfile, os\n"
            "with tempfile.TemporaryDirectory() as d:\n"
            "    old = os.getcwd()\n"
            "    os.chdir(d)\n"
            "    try:\n"
            "        assert main({}, waiting=[{'data': {'label': 'b'}}, {'data': {'label': 'a'}}]) == {'labels': ['b', 'a']}\n"
            "    finally:\n"
            "        os.chdir(old)\n"
        )
        self._learn(life, "count2_gate", gate_code, gate_test)
        self._learn(life, "local_digest", digest_code, digest_test)

        life.tree.evolve(
            op="add",
            name="zero_llm_seq",
            parent="dispatch",
            order=450.0,
            kind="sequence",
            about="hold until 2 batch items then pass ordered waiting subset to local_digest",
            when={"event": "chan.item"},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="seq_step1_gate",
            parent="zero_llm_seq",
            order=10.0,
            kind="leaf",
            about="gate step",
            when={"event": "chan.item"},
            do={"skill": "count2_gate"},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="seq_step2_digest",
            parent="zero_llm_seq",
            order=20.0,
            kind="leaf",
            about="digest step",
            when={"event": "chan.item"},
            do={"skill": "local_digest"},
            authority="own",
        )

        # First batch item + unrelated "keep" item -> gate defers (RUNNING), digest does NOT run.
        life._event("chan", _ev_entry("b1", tag="batch"))
        life._event("chan", _ev_entry("other-keep", tag="other"))
        digest_file = out_dir / "digest.json"
        self.assertFalse(digest_file.exists())
        self.assertEqual(len(model.calls), 0)

        # Second batch item -> gate passes consume_seqs=[b2, b1]; local_digest sees ['b2', 'b1'] in waiting and pops only b1, b2!
        life._event("chan", _ev_entry("b2", tag="batch"))
        self.assertTrue(digest_file.is_file())
        self.assertEqual(json.loads(digest_file.read_text(encoding="utf-8")), ["b2", "b1"])
        self.assertEqual([e["data"]["label"] for e in (life.waiting.get(chat) or ())], ["other-keep"])
        self.assertEqual(len(model.calls), 0)

    def test_08_standalone_zero_llm_consume_seqs_with_recheck_in(self):
        clock = _Clock(1_796_407_000.0)
        t0 = clock.now
        model = _StubModel()
        life, chat = self._make_life(Identity("proto-standalone"), model, clock, proactive="learn")

        pop_one_code = (
            "def main(event=None, waiting=None, **kw):\n"
            "    rows = [r for r in (waiting or []) if isinstance(r, dict) and r.get('kind') == 'chan.item']\n"
            "    if len(rows) < 2:\n"
            "        return {'recheck_in': 30.0}\n"
            "    first_seq = rows[0].get('seq')\n"
            "    return {'handled': first_seq, 'consume_seqs': [first_seq], 'recheck_in': 30.0}\n"
        )
        pop_one_test = (
            "assert main(waiting=[{'kind': 'chan.item', 'seq': 1}]) == {'recheck_in': 30.0}\n"
            "assert main(waiting=[{'kind': 'chan.item', 'seq': 1}, {'kind': 'chan.item', 'seq': 2}]) == {'handled': 1, 'consume_seqs': [1], 'recheck_in': 30.0}\n"
        )
        self._learn(life, "pop_oldest", pop_one_code, pop_one_test)
        life.tree.evolve(
            op="add",
            name="pop_oldest_rule",
            parent="dispatch",
            order=450.0,
            kind="leaf",
            about="pop oldest when >=2 queued and recheck rest",
            when={"event": "chan.item"},
            do={"skill": "pop_oldest"},
            authority="own",
        )

        life._event("chan", _ev_entry("first"))
        self.assertEqual(len(life.waiting.get(chat) or ()), 1)
        self.assertAlmostEqual(life._cooldown_recheck_at[chat], t0 + 30.0, delta=0.5)

        clock.now = t0 + 5.0
        life._event("chan", _ev_entry("second"))
        self.assertEqual([e["data"]["label"] for e in (life.waiting.get(chat) or ())], ["second"])
        self.assertAlmostEqual(life._cooldown_recheck_at[chat], t0 + 35.0, delta=0.5)
        self.assertEqual(len(model.calls), 0)

    def test_09_defer_suppresses_premature_promotion_outcome_and_cdl_check_until_mature(self):
        clock = _Clock(1_796_408_000.0)
        t0 = clock.now
        model = _StubModel()
        out_dir = self.root / "defer-cdl-out"
        out_dir.mkdir()
        life, chat = self._make_life(Identity("proto-defer-clean"), model, clock, proactive="do", place_folder=out_dir)

        gate_code = (
            "from pathlib import Path\n\n"
            "def main(event=None, waiting=None, now=None, **kw):\n"
            "    rows = [r for r in (waiting or []) if isinstance(r, dict) and r.get('kind') == 'chan.item']\n"
            "    if not rows:\n"
            "        return {'recheck_in': None}\n"
            "    first_ts = min(float(r['time']) if r.get('time') is not None else float(now) for r in rows)\n"
            "    rem = (first_ts + 60.0) - float(now)\n"
            "    if rem > 1e-6:\n"
            "        return {'holding': True, 'recheck_in': round(rem, 3)}\n"
            "    Path('done.flag').write_text('ok', encoding='utf-8')\n"
            "    return {'flushed': len(rows), 'consume_seqs': [r['seq'] for r in rows if 'seq' in r], 'recheck_in': None}\n"
        )
        gate_test = (
            "import tempfile, os\n"
            "assert main(waiting=[{'kind': 'chan.item', 'seq': 1, 'time': 0.0}], now=10.0) == {'holding': True, 'recheck_in': 50.0}\n"
            "with tempfile.TemporaryDirectory() as d:\n"
            "    old = os.getcwd()\n"
            "    os.chdir(d)\n"
            "    try:\n"
            "        assert main(waiting=[{'kind': 'chan.item', 'seq': 1, 'time': 0.0}], now=70.0)['consume_seqs'] == [1]\n"
            "    finally:\n"
            "        os.chdir(old)\n"
        )
        res = life.learning.learn_skill(
            MAIN,
            {
                "name": "deferred_cdl_flush",
                "description": "Hold events for 60s then write done.flag.",
                "code": gate_code,
                "test": gate_test,
                "achieves": "file.exists(done.flag)",
                "check": {"kind": "program", "script": "check.py"},
                "check_code": (
                    "import pathlib, sys\n"
                    "if not pathlib.Path('done.flag').exists():\n"
                    "    print('done.flag missing', file=sys.stderr)\n"
                    "    sys.exit(1)\n"
                ),
            },
        )
        self.assertEqual(res.get("learned"), "deferred_cdl_flush", res)
        life.tree.evolve(
            op="add",
            name="deferred_cdl_rule",
            parent="dispatch",
            order=450.0,
            kind="leaf",
            about="hold for 60s then flush done.flag",
            when={"event": "chan.item"},
            do={"skill": "deferred_cdl_flush"},
            authority="own",
        )
        life.start()

        # Five arriving events during the hold window must NOT inflate uses, promote,
        # record chats.db outcome rows, record experience actions, or fail the CDL check.
        for i in range(5):
            clock.now = t0 + i * 5.0
            life._event("chan", _ev_entry(f"hold-{i}"))

        skill_row = next(s for s in life.learning.skills() if s["name"] == "deferred_cdl_flush")
        self.assertEqual(int(skill_row.get("uses") or 0), 0)
        self.assertNotEqual(skill_row.get("evidence"), "effective")
        learner_row = life.learning.learner().index().get("skills/deferred_cdl_flush.py") or {}
        self.assertEqual(learner_row.get("evidence"), "provisional")
        outcomes_during_hold = [
            r for r in life.chats.read(chat, limit=100)
            if r.get("event") == "outcome" and r.get("verb") == "skill deferred_cdl_flush"
        ]
        self.assertEqual(outcomes_during_hold, [])
        exp_during_hold = [
            r for r in life.experience.entries()
            if r.get("skill") == "deferred_cdl_flush"
        ]
        self.assertEqual(exp_during_hold, [])
        self.assertFalse((out_dir / "done.flag").exists())

        # Once 60s elapses, the batch flushes once, passes CDL check, and records exactly 1 use & 1 outcome.
        clock.now = t0 + 61.0
        life._tick()
        self.assertTrue((out_dir / "done.flag").is_file())
        self.assertFalse(life.waiting.get(chat))
        skill_row_after = next(s for s in life.learning.skills() if s["name"] == "deferred_cdl_flush")
        self.assertEqual(int(skill_row_after.get("uses") or 0), 1)
        outcomes_after = [
            r for r in life.chats.read(chat, limit=100)
            if r.get("event") == "outcome" and r.get("verb") == "skill deferred_cdl_flush"
        ]
        self.assertEqual(len(outcomes_after), 1)
        self.assertEqual(outcomes_after[0].get("end"), "done")
        self.assertEqual(outcomes_after[0].get("check_status"), "achieved")

    def test_10_large_stdout_json_and_multi_partial_wake_urgent_coalesce(self):
        # Part A: JSON line longer than 2000 chars must still parse recheck_in & consume_seqs.
        clock = _Clock(1_796_409_000.0)
        model = _StubModel()
        life, chat = self._make_life(Identity("proto-long-json"), model, clock, proactive="learn")

        big_code = (
            "def main(event=None, waiting=None, **kw):\n"
            "    rows = [r for r in (waiting or []) if isinstance(r, dict) and r.get('kind') == 'chan.item']\n"
            "    pad = 'x' * 3200\n"
            "    if len(rows) < 2:\n"
            "        return {'pad': pad, 'recheck_in': 45.0}\n"
            "    return {'pad': pad, 'consume_seqs': [rows[0]['seq']], 'recheck_in': 45.0}\n"
        )
        big_test = (
            "assert main(waiting=[{'kind': 'chan.item', 'seq': 1}])['recheck_in'] == 45.0\n"
            "assert main(waiting=[{'kind': 'chan.item', 'seq': 1}, {'kind': 'chan.item', 'seq': 2}])['consume_seqs'] == [1]\n"
        )
        self._learn(life, "big_json_skill", big_code, big_test)
        life.tree.evolve(
            op="add",
            name="big_json_rule",
            parent="dispatch",
            order=450.0,
            kind="leaf",
            about="test >2000 char stdout JSON protocol parsing",
            when={"event": "chan.item"},
            do={"skill": "big_json_skill"},
            authority="own",
        )
        life.start()

        life._event("chan", _ev_entry("big-1"))
        self.assertAlmostEqual(life._cooldown_recheck_at[chat], clock.now + 45.0, delta=0.5)
        self.assertEqual(len(life.waiting.get(chat) or ()), 1)
        life._event("chan", _ev_entry("big-2"))
        self.assertEqual([e["data"]["label"] for e in (life.waiting.get(chat) or ())], ["big-2"])

        # Part B: Two queued partial wakes + one incoming urgent full wake while chat is busy
        # coalesce into a single follow-up LLM turn (zero empty trailing turns).
        entered_turn0 = threading.Event()
        release_turn0 = threading.Event()
        call_idx = {"n": 0}

        def _on_complete(_sys, _msgs):
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                entered_turn0.set()
                release_turn0.wait(timeout=5.0)

        model2 = _StubModel(on_complete=_on_complete)
        life2, chat2 = self._make_life(Identity("proto-multi-coalesce"), model2, _Clock(1_796_410_000.0), proactive="learn")
        life2.start()

        life2.wake(chat2, "turn0-blocker")
        self.assertTrue(entered_turn0.wait(timeout=5.0))

        # Populate three waiting events and queue two separate partial wakes + one urgent full wake.
        with life2._lock:
            life2.waiting[chat2] = [
                {"seq": 101, "time": life2.clock(), "kind": "chan.item", "scope": "world", "place": "chan", "data": {"label": "batch-a"}},
                {"seq": 102, "time": life2.clock(), "kind": "chan.item", "scope": "world", "place": "chan", "data": {"label": "batch-b"}},
                {"seq": 103, "time": life2.clock(), "kind": "chan.item", "scope": "world", "place": "chan", "data": {"label": "urgent-c"}},
            ]
        life2.wake(chat2, "batch-1", consume_seqs=[101])
        life2.wake(chat2, "batch-2", consume_seqs=[102])
        self.assertEqual(len(life2.queues.get(chat2) or ()), 2)

        life2.wake(chat2, "urgent-mention")
        self.assertEqual(len(life2.queues.get(chat2) or ()), 1)

        release_turn0.set()
        self.assertTrue(_wait_for(lambda: len(model2.calls) >= 2 and chat2 not in life2.busy))
        time.sleep(0.15)
        self.assertEqual(len(model2.calls), 2)
        turn2_text = _call_text(model2.calls[1])
        self.assertIn("batch-a", turn2_text)
        self.assertIn("batch-b", turn2_text)
        self.assertIn("urgent-c", turn2_text)
        self.assertFalse(life2.waiting.get(chat2))


if __name__ == "__main__":
    unittest.main()
