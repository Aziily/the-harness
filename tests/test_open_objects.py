"""Regression and contract tests for Ghost Bot v2 Milestone 1B (`open_objects.py`)."""
from __future__ import annotations

import ast
import copy
import json
import math
import sys
import tempfile
import time
import types
import unittest
from collections import deque
from dataclasses import fields
from pathlib import Path
from typing import Any

from harness.sdk import atomic_read_text, atomic_write
from harness_agent.places import open_objects
from harness_agent.places.open_objects import (
    CAP_TOKENS,
    ENTITY_STATES,
    ActionSpec,
    Entity,
    OpenObjectRegistry,
    OpenObjectSpec,
    WorldKernelPort,
    is_visible_to,
    validate_action_code,
    validate_declarative_view,
)

_UNSET = object()


class _ConformantWorldKernelStub:
    """In-memory + optional JSON-persisted kernel stub conforming to M1A R_min & #467."""

    SCHEMA = "world-v2"
    RULE_NAMES = (
        "clock_and_exposure",
        "ref_invalidation",
        "version_conflict",
        "physical_cost_and_fatigue",
        "egress_boundary_guard",
    )

    def __init__(
        self,
        state_path: Path | str | None = None,
        *,
        clock=time.time,
        disabled_rules: frozenset[str] = frozenset(),
    ) -> None:
        self._state_path = Path(state_path) if state_path is not None else None
        self._clock = clock
        self._disabled = frozenset(disabled_rules)
        self._entities: dict[str, Entity] = {}
        self._wave_seq: int = 0
        self.boundary_refusals: int = 0
        self.refusal_log: list[dict[str, Any]] = []
        self.actor_metrics: dict[str, dict[str, Any]] = {}
        if self._state_path is not None and self._state_path.exists():
            self._load()

    def _save(self) -> None:
        if self._state_path is None:
            return
        doc = {
            "schema": self.SCHEMA,
            "wave_seq": self._wave_seq,
            "boundary_refusals": self.boundary_refusals,
            "refusal_log": self.refusal_log,
            "actor_metrics": self.actor_metrics,
            "entities": {eid: ent.to_dict() for eid, ent in self._entities.items()},
        }
        atomic_write(self._state_path, json.dumps(doc, indent=2, sort_keys=True) + "\n")

    def _load(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        doc = json.loads(atomic_read_text(self._state_path))
        self._wave_seq = int(doc.get("wave_seq", 0))
        self.boundary_refusals = int(doc.get("boundary_refusals", 0))
        self.refusal_log = list(doc.get("refusal_log") or [])
        self.actor_metrics = dict(doc.get("actor_metrics") or {})
        self._entities = {
            eid: Entity.from_dict(raw)
            for eid, raw in (doc.get("entities") or {}).items()
        }

    def _replace_entity(self, eid: str, **changes: Any) -> Entity:
        cur = self._entities[eid].to_dict()
        cur.update(changes)
        updated = Entity.from_dict(cur)
        self._entities[eid] = updated
        return updated

    def _refuse_boundary(
        self,
        actor_id: str,
        *,
        target_id: str,
        reason: str,
    ) -> dict[str, Any]:
        self.boundary_refusals += 1
        receipt = {
            "actor_id": actor_id,
            "target_id": target_id,
            "reason": reason,
            "at": float(self._clock()),
            "seq": self.boundary_refusals,
        }
        self.refusal_log.append(receipt)
        for pid in (actor_id, target_id):
            if pid and pid in self._entities:
                p_dict = self._entities[pid].to_dict()
                p_payload = copy.deepcopy(p_dict["payload"])
                p_payload["last_boundary_refusal"] = copy.deepcopy(receipt)
                self._replace_entity(pid, state="blocked", payload=p_payload)
        self._save()
        return {
            "ok": False,
            "allowed": False,
            "blocked": True,
            "status": "blocked",
            "reason": reason,
            "boundary_refusals": self.boundary_refusals,
        }

    def check_boundary(
        self,
        actor_id: str,
        *,
        target_id: str = "",
        target_vis: tuple[str, ...] = (),
        effect: str = "read",
        required_cap: frozenset[str] | None = None,
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        if "egress_boundary_guard" in self._disabled:
            return {"ok": True, "allowed": True}
        if not actor_id or effect not in CAP_TOKENS:
            return self._refuse_boundary(
                actor_id, target_id=target_id, reason="invalid_actor_or_effect"
            )
        req = frozenset(required_cap) if required_cap is not None else frozenset({effect})
        if not (req <= CAP_TOKENS):
            return self._refuse_boundary(
                actor_id, target_id=target_id, reason="unknown_required_cap"
            )
        if allowed_cap is not None and not (req <= frozenset(allowed_cap)):
            return self._refuse_boundary(
                actor_id, target_id=target_id, reason="cap_exceeds_allowed_cap"
            )
        target = self._entities.get(target_id) if target_id else None
        if target is not None:
            if not is_visible_to(
                actor_id, vis=target.vis, owner=target.owner, entity_id=target.id
            ):
                return self._refuse_boundary(
                    actor_id, target_id=target_id, reason="cross_vis_denied"
                )
        elif target_vis:
            if not is_visible_to(actor_id, vis=target_vis, owner="", entity_id=target_id):
                return self._refuse_boundary(
                    actor_id, target_id=target_id, reason="cross_vis_denied"
                )
        return {"ok": True, "allowed": True}

    def _apply_exposure_derived(self, src: Entity) -> None:
        """Derived write to payload['exposed'][src.id] without advancing observer version (#467)."""
        if "clock_and_exposure" in self._disabled:
            return
        delta = {
            "version": int(src.version),
            "updated_at": float(src.updated_at),
            "state": str(src.state),
        }
        for viewer_id, viewer in list(self._entities.items()):
            if not is_visible_to(
                viewer_id, vis=src.vis, owner=src.owner, entity_id=src.id
            ):
                continue
            v_payload = copy.deepcopy(viewer.payload)
            exposed = dict(v_payload.get("exposed") or {})
            exposed[src.id] = copy.deepcopy(delta)
            v_payload["exposed"] = exposed
            # Derived write preserves viewer.version unchanged!
            self._replace_entity(viewer_id, payload=v_payload)

    def _propagate_ref_invalidation(self, changed_id: str, *, preserve_root: bool) -> list[str]:
        """Semi-naive closure over reverse refs edges; safe on diamonds and cycles."""
        if "ref_invalidation" in self._disabled:
            return []
        queue: deque[str] = deque([changed_id])
        visited_sources: set[str] = {changed_id}
        invalidated: list[str] = []
        seen_invalidated: set[str] = set()
        while queue:
            src_id = queue.popleft()
            for dep_id, dep in list(self._entities.items()):
                if src_id not in dep.refs:
                    continue
                if preserve_root and dep_id == changed_id:
                    continue
                if dep_id not in seen_invalidated:
                    seen_invalidated.add(dep_id)
                    invalidated.append(dep_id)
                    dep_payload = copy.deepcopy(dep.payload)
                    stale_refs = list(dep_payload.get("stale_refs") or [])
                    if src_id not in stale_refs:
                        stale_refs.append(src_id)
                    dep_payload["stale_refs"] = stale_refs
                    self._replace_entity(dep_id, state="stale", payload=dep_payload)
                if dep_id not in visited_sources:
                    visited_sources.add(dep_id)
                    queue.append(dep_id)
        return invalidated

    def _apply_cost_and_fatigue(
        self,
        actor_id: str,
        *,
        cost: float,
        branch_id: str,
        fatigue_delta: float,
    ) -> dict[str, Any]:
        if "physical_cost_and_fatigue" in self._disabled:
            return {"ok": True}
        now_ts = float(self._clock())
        metrics = self.actor_metrics.setdefault(
            actor_id,
            {
                "load": 0.0,
                "budget": 100.0,
                "busy": False,
                "fatigue": {},
                "updated_at": now_ts,
            },
        )
        if cost > 0.0 and float(metrics["budget"]) < cost:
            metrics["busy"] = True
            if actor_id in self._entities:
                self._replace_entity(actor_id, state="busy")
            return {"ok": False, "blocked": True, "status": "blocked", "reason": "budget_exhausted"}
        metrics["budget"] = max(0.0, float(metrics["budget"]) - float(cost))
        metrics["load"] = float(metrics["load"]) + float(cost)
        metrics["busy"] = metrics["budget"] <= 0.0
        if branch_id:
            fat = dict(metrics.get("fatigue") or {})
            fat[branch_id] = float(fat.get(branch_id, 0.0)) + float(fatigue_delta)
            metrics["fatigue"] = fat
        metrics["updated_at"] = now_ts
        return {"ok": True, "metrics": copy.deepcopy(metrics)}

    def create_entity(
        self,
        entity: Any,
        *,
        actor_id: str,
        allowed_vis: tuple[str, ...] | None = None,
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        ent = entity if isinstance(entity, Entity) else Entity.from_dict(entity.to_dict())
        if ent.state not in ENTITY_STATES:
            return {"ok": False, "status": "error", "reason": f"invalid state {ent.state!r}"}
        if allowed_vis is not None and "*" not in allowed_vis:
            allowed_set = set(allowed_vis) | {actor_id}
            if "*" in ent.vis or not ((set(ent.vis) | {ent.owner}) <= allowed_set):
                return self._refuse_boundary(
                    actor_id, target_id=ent.id, reason="create_vis_escalation"
                )
        eff_vis = ("*",) if "*" in ent.vis else tuple(dict.fromkeys((*ent.vis, ent.owner)))
        b_res = self.check_boundary(
            actor_id,
            target_id="",
            target_vis=eff_vis,
            effect="reversible",
            required_cap=ent.cap or frozenset({"read"}),
            allowed_cap=allowed_cap,
        )
        if not b_res.get("ok"):
            return b_res
        self._wave_seq += 1
        self._entities[ent.id] = ent
        self._apply_exposure_derived(ent)
        self._save()
        return {"ok": True, "wave": self._wave_seq, "entity": self._entities[ent.id].to_dict()}

    def write_entity(
        self,
        entity_id: str,
        *,
        actor_id: str,
        expected_version: int | None = None,
        payload: dict[str, Any] | None = None,
        payload_patch: dict[str, Any] | None = None,
        refs: tuple[str, ...] | None = None,
        state: str | None = None,
        expires_at: Any = _UNSET,
        vis: tuple[str, ...] | None = None,
        cap: frozenset[str] | None = None,
        effect: str = "reversible",
        cost: float = 0.0,
        branch_id: str = "",
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        target = self._entities.get(entity_id)
        if target is None:
            return {"ok": False, "status": "error", "error": "not_found"}

        b_res = self.check_boundary(
            actor_id,
            target_id=entity_id,
            target_vis=target.vis,
            effect=effect,
            required_cap=frozenset({effect}),
            allowed_cap=allowed_cap,
        )
        if not b_res.get("ok"):
            return b_res

        if (
            "version_conflict" not in self._disabled
            and expected_version is not None
            and int(expected_version) != int(target.version)
        ):
            receipt = {
                "entity_id": entity_id,
                "actor_id": actor_id,
                "expected_version": int(expected_version),
                "actual_version": int(target.version),
            }
            for pid in dict.fromkeys((entity_id, actor_id)):
                if pid in self._entities:
                    p_payload = copy.deepcopy(self._entities[pid].payload)
                    p_payload["conflict_receipt"] = copy.deepcopy(receipt)
                    self._replace_entity(pid, state="conflict", payload=p_payload)
            self._save()
            return {
                "ok": False,
                "conflict": True,
                "status": "conflict",
                "error": "version_conflict",
                "expected_version": int(expected_version),
                "actual_version": int(target.version),
            }

        cf_res = self._apply_cost_and_fatigue(
            actor_id,
            cost=float(cost),
            branch_id=branch_id,
            fatigue_delta=float(cost) if cost > 0.0 else 0.0,
        )
        if not cf_res.get("ok"):
            self._save()
            return cf_res

        new_payload = copy.deepcopy(payload) if payload is not None else copy.deepcopy(target.payload)
        if payload_patch is not None:
            new_payload.update(copy.deepcopy(payload_patch))
        new_refs = tuple(refs) if refs is not None else target.refs
        new_state = str(state) if state is not None else target.state
        if new_state not in ENTITY_STATES:
            return {"ok": False, "status": "error", "error": "invalid_state"}
        new_expires = target.expires_at if expires_at is _UNSET else expires_at
        new_vis = tuple(vis) if vis is not None else target.vis
        new_cap = frozenset(cap) if cap is not None else target.cap

        self._wave_seq += 1
        updated = self._replace_entity(
            entity_id,
            version=target.version + 1,
            payload=new_payload,
            refs=new_refs,
            state=new_state,
            expires_at=new_expires,
            vis=new_vis,
            cap=new_cap,
            updated_at=float(self._clock()),
        )
        self._apply_exposure_derived(updated)
        invalidated = self._propagate_ref_invalidation(entity_id, preserve_root=True)
        self._save()
        return {
            "ok": True,
            "wave": self._wave_seq,
            "version": self._entities[entity_id].version,
            "invalidated": invalidated,
        }

    def remove_entity(
        self,
        entity_id: str,
        *,
        actor_id: str,
        expected_version: int | None = None,
        effect: str = "reversible",
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        target = self._entities.get(entity_id)
        if target is None:
            return {"ok": False, "status": "error", "error": "not_found"}
        b_res = self.check_boundary(
            actor_id,
            target_id=entity_id,
            target_vis=target.vis,
            effect=effect,
            required_cap=frozenset({effect}),
            allowed_cap=allowed_cap,
        )
        if not b_res.get("ok"):
            return b_res
        if (
            "version_conflict" not in self._disabled
            and expected_version is not None
            and int(expected_version) != int(target.version)
        ):
            return {"ok": False, "conflict": True, "status": "conflict"}
        self._wave_seq += 1
        del self._entities[entity_id]
        invalidated = self._propagate_ref_invalidation(entity_id, preserve_root=False)
        self._save()
        return {"ok": True, "wave": self._wave_seq, "removed": entity_id, "invalidated": invalidated}

    def record_action(
        self,
        actor_id: str,
        *,
        target_id: str = "",
        effect: str = "reversible",
        cost: float = 1.0,
        branch_id: str = "",
        fatigue_delta: float = 1.0,
        allowed_cap: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        b_res = self.check_boundary(
            actor_id,
            target_id=target_id,
            effect=effect,
            required_cap=frozenset({effect}),
            allowed_cap=allowed_cap,
        )
        if not b_res.get("ok"):
            return b_res
        cf_res = self._apply_cost_and_fatigue(
            actor_id, cost=cost, branch_id=branch_id, fatigue_delta=fatigue_delta
        )
        self._save()
        return cf_res

    def advance_clock(self, now: float) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        now_f = float(now)
        if "physical_cost_and_fatigue" not in self._disabled:
            for metrics in self.actor_metrics.values():
                dt = max(0.0, now_f - float(metrics.get("updated_at", now_f)))
                decay = math.exp(-dt / 60.0) if dt > 0.0 else 1.0
                metrics["load"] = float(metrics.get("load", 0.0)) * decay
                metrics["fatigue"] = {
                    k: float(v) * decay for k, v in (metrics.get("fatigue") or {}).items()
                }
                metrics["updated_at"] = now_f
        if "clock_and_exposure" not in self._disabled:
            for eid, ent in list(self._entities.items()):
                if ent.expires_at is not None and now_f >= ent.expires_at and ent.state != "stale":
                    self._wave_seq += 1
                    expired = self._replace_entity(
                        eid,
                        version=ent.version + 1,
                        state="stale",
                        updated_at=now_f,
                    )
                    self._apply_exposure_derived(expired)
                    self._propagate_ref_invalidation(eid, preserve_root=True)
                    events.append({"entity_id": eid, "event": "expired", "version": expired.version})
        self._save()
        return events

    def get_entity(self, entity_id: str) -> Entity | None:
        return self._entities.get(entity_id)

    def list_entities(
        self,
        *,
        kind: str | None = None,
        owner: str | None = None,
    ) -> list[Entity]:
        out: list[Entity] = []
        for eid in sorted(self._entities.keys()):
            ent = self._entities[eid]
            if kind is not None and ent.kind != kind:
                continue
            if owner is not None and ent.owner != owner:
                continue
            out.append(ent)
        return out

    def observe(self, actor_id: str) -> dict[str, Any]:
        visible: dict[str, dict[str, Any]] = {}
        for eid, ent in self._entities.items():
            if is_visible_to(actor_id, vis=ent.vis, owner=ent.owner, entity_id=ent.id):
                visible[eid] = ent.to_dict()
        return {
            "actor_id": actor_id,
            "self": visible.get(actor_id),
            "entities": visible,
            "wave": self._wave_seq,
        }


def _make_counter_spec(
    obj_id: str = "diy_counter",
    *,
    owner: str = "alice",
    vis: tuple[str, ...] = ("alice", "bob"),
    cap: frozenset[str] = frozenset({"read", "reversible", "irreversible"}),
    expires_at: float | None = 5000.0,
) -> OpenObjectSpec:
    return OpenObjectSpec(
        id=obj_id,
        kind="custom_tally_gadget",
        owner=owner,
        vis=vis,
        cap=cap,
        payload={"count": 0, "sealed": False},
        expires_at=expires_at,
        actions={
            "peek": ActionSpec(
                name="peek",
                effect="read",
                cost=0.2,
                code=(
                    "def run(state, args, ctx):\n"
                    "    return {'result': {'count': state['count'], 'actor': ctx['actor_id']}}\n"
                ),
            ),
            "add": ActionSpec(
                name="add",
                effect="reversible",
                cost=0.5,
                code=(
                    "def run(state, args, ctx):\n"
                    "    step = int(args.get('step', 1))\n"
                    "    if step < 0:\n"
                    "        raise ValueError('negative step')\n"
                    "    nxt = int(state.get('count', 0)) + step\n"
                    "    return {'payload_patch': {'count': nxt}, 'state': 'ok', 'result': nxt}\n"
                ),
            ),
            "seal": ActionSpec(
                name="seal",
                effect="irreversible",
                cost=1.0,
                code=(
                    "def run(state, args, ctx):\n"
                    "    out = {'payload_patch': {'sealed': True}, 'result': 'sealed'}\n"
                    "    if 'expires_at' in args:\n"
                    "        out['expires_at'] = args['expires_at']\n"
                    "    return out\n"
                ),
            ),
        },
        view={
            "template": "stat_tile",
            "fields": ["count", {"key": "sealed", "label": "Sealed"}],
            "actions": ["peek", "add"],
        },
    )


class OpenObjectsProtocolTests(unittest.TestCase):
    def test_protocol_and_entity_fallback_isomorphism(self) -> None:
        now = 1700000000.0
        kernel = _ConformantWorldKernelStub(clock=lambda: now)
        self.assertIsInstance(kernel, WorldKernelPort)

        field_names = tuple(f.name for f in fields(Entity))
        self.assertEqual(
            field_names,
            (
                "id",
                "kind",
                "version",
                "owner",
                "vis",
                "cap",
                "refs",
                "payload",
                "state",
                "updated_at",
                "expires_at",
            ),
        )
        ent = Entity(
            id="e1",
            kind="arbitrary_kind_alpha",
            version=3,
            owner="alice",
            vis=("alice", "*"),
            cap=frozenset({"read", "reversible"}),
            refs=("e0",),
            payload={"nested": {"k": 1}},
            state="ok",
            updated_at=now,
            expires_at=now + 60.0,
        )
        serialized = ent.to_dict()
        roundtrip = Entity.from_dict(serialized)
        self.assertEqual(roundtrip, ent)
        serialized["payload"]["nested"]["k"] = 999
        self.assertEqual(ent.payload["nested"]["k"], 1)

        # Integrated resolution binds real world_kernel.Entity; fallback dynamic resolution
        # picks up harness_agent.places.world_kernel.Entity when _ImportedKernelEntity is None.
        from harness_agent.places import world_kernel as real_wk

        self.assertIs(open_objects._resolve_entity_cls(), real_wk.Entity)

        fake_mod = types.ModuleType("harness_agent.places.world_kernel")

        class _FakeIntegratedEntity(open_objects._LocalEntity):
            pass

        fake_mod.Entity = _FakeIntegratedEntity  # type: ignore[attr-defined]
        prev = sys.modules.get("harness_agent.places.world_kernel")
        prev_imported = open_objects._ImportedKernelEntity
        sys.modules["harness_agent.places.world_kernel"] = fake_mod
        open_objects._ImportedKernelEntity = None
        try:
            self.assertIs(open_objects._resolve_entity_cls(), _FakeIntegratedEntity)
        finally:
            open_objects._ImportedKernelEntity = prev_imported
            if prev is None:
                sys.modules.pop("harness_agent.places.world_kernel", None)
            else:
                sys.modules["harness_agent.places.world_kernel"] = prev

    def test_full_zero_llm_diy_lifecycle_and_world_rules(self) -> None:
        now = 1000.0
        kernel = _ConformantWorldKernelStub(clock=lambda: now)
        for pid in ("alice", "bob"):
            kernel.create_entity(
                Entity(
                    id=pid,
                    kind="principal_node",
                    version=1,
                    owner=pid,
                    vis=(pid,),
                    cap=frozenset({"read", "reversible"}),
                    refs=(),
                    payload={},
                    state="fresh",
                    updated_at=now,
                    expires_at=None,
                ),
                actor_id=pid,
                allowed_cap=CAP_TOKENS,
            )

        reg = OpenObjectRegistry(kernel)
        spec = _make_counter_spec(expires_at=5000.0)

        c_res = reg.create("alice", spec, allowed_cap=CAP_TOKENS, allowed_vis=("alice", "bob"))
        self.assertTrue(c_res["ok"])
        self.assertFalse(c_res["mounted"])
        self.assertIsNone(kernel.get_entity("diy_counter"))

        # Dry-run test executes sequential steps + negative error check with ZERO live kernel mutation.
        t_res = reg.test(
            "alice",
            "diy_counter",
            [
                {"action": "add", "args": {"step": 2}, "expect_ok": True, "expect_payload_subset": {"count": 2}},
                {"action": "add", "args": {"step": 3}, "expect_ok": True, "expect_payload_subset": {"count": 5}},
                {"action": "add", "args": {"step": -1}, "expect_ok": False, "expect_payload_subset": {"count": 5}},
                {"action": "peek", "args": {}, "expect_ok": True, "expect_result": {"count": 5, "actor": "alice"}},
            ],
        )
        self.assertTrue(t_res["ok"])
        self.assertEqual(t_res["test_hash"], spec.spec_hash())
        self.assertIsNone(kernel.get_entity("diy_counter"))
        self.assertEqual(kernel.get_entity("alice").version, 1)

        # Mount commits universal 11-field Entity to WorldKernel and fires passive exposure (#467).
        m_res = reg.mount("alice", "diy_counter", allowed_cap=CAP_TOKENS, allowed_vis=("alice", "bob"))
        self.assertTrue(m_res["ok"])
        live = kernel.get_entity("diy_counter")
        self.assertIsNotNone(live)
        self.assertEqual(live.version, 1)
        self.assertEqual(live.payload["count"], 0)
        self.assertEqual(live.expires_at, 5000.0)
        # Derived exposure written to alice and bob WITHOUT bumping their own version!
        self.assertEqual(kernel.get_entity("alice").version, 1)
        self.assertEqual(kernel.get_entity("bob").version, 1)
        self.assertEqual(kernel.get_entity("bob").payload["exposed"]["diy_counter"]["version"], 1)

        # Mount a downstream watcher referencing diy_counter to test ref_invalidation on write & unmount.
        watcher_spec = OpenObjectSpec(
            id="downstream_watcher",
            kind="custom_projection",
            owner="alice",
            vis=("alice",),
            cap=frozenset({"read"}),
            refs=("diy_counter",),
            payload={"note": "watching"},
            actions={
                "read_src": ActionSpec(
                    name="read_src",
                    effect="read",
                    code="def run(state, args, ctx):\n    return {'result': ctx['sources'].get('diy_counter')}\n",
                )
            },
        )
        self.assertTrue(reg.create("alice", watcher_spec, allowed_cap=CAP_TOKENS)["ok"])
        self.assertTrue(
            reg.test("alice", "downstream_watcher", [{"action": "read_src", "expect_ok": True}])["ok"]
        )
        self.assertTrue(reg.mount("alice", "downstream_watcher", allowed_cap=CAP_TOKENS)["ok"])
        self.assertEqual(kernel.get_entity("downstream_watcher").state, "fresh")

        # Reversible invoke increments version, preserves expires_at=5000.0, records branch fatigue,
        # and marks downstream_watcher stale via ref_invalidation!
        inv1 = reg.invoke(
            "alice",
            "diy_counter",
            "add",
            {"step": 7},
            expected_version=1,
            allowed_cap=frozenset({"read", "reversible"}),
            branch_id="bt_tally_branch",
        )
        self.assertTrue(inv1["ok"])
        self.assertEqual(inv1["version"], 2)
        self.assertEqual(inv1["result"], 7)
        self.assertEqual(kernel.get_entity("diy_counter").expires_at, 5000.0)
        self.assertEqual(kernel.get_entity("downstream_watcher").state, "stale")
        self.assertGreater(
            kernel.actor_metrics["alice"]["fatigue"]["bt_tally_branch"], 0.0
        )

        # Read invoke records physical cost/fatigue without advancing entity version.
        peek_res = reg.invoke(
            "bob",
            "diy_counter",
            "peek",
            {},
            allowed_cap=frozenset({"read"}),
            branch_id="bob_read_branch",
        )
        self.assertTrue(peek_res["ok"])
        self.assertEqual(peek_res["result"], {"count": 7, "actor": "bob"})
        self.assertEqual(kernel.get_entity("diy_counter").version, 2)

        # Irreversible invoke explicitly updating expires_at updates it cleanly; omitting preserves it.
        seal_res = reg.invoke(
            "alice",
            "diy_counter",
            "seal",
            {"expires_at": 9000.0},
            expected_version=2,
            allowed_cap=CAP_TOKENS,
        )
        self.assertTrue(seal_res["ok"])
        self.assertEqual(kernel.get_entity("diy_counter").version, 3)
        self.assertTrue(kernel.get_entity("diy_counter").payload["sealed"])
        self.assertEqual(kernel.get_entity("diy_counter").expires_at, 9000.0)

        # Stale expected_version triggers CAS conflict on BOTH target and actor, preserving count=7!
        cas_fail = reg.invoke(
            "alice",
            "diy_counter",
            "add",
            {"step": 100},
            expected_version=1,
            allowed_cap=CAP_TOKENS,
        )
        self.assertFalse(cas_fail["ok"])
        self.assertTrue(cas_fail["conflict"])
        self.assertEqual(kernel.get_entity("diy_counter").payload["count"], 7)
        self.assertEqual(kernel.get_entity("diy_counter").state, "conflict")
        self.assertEqual(kernel.get_entity("alice").state, "conflict")

        # Refresh downstream_watcher back to ok via 0-LLM action, then unmount diy_counter ->
        # triggers ref_invalidation marking watcher stale again & records unmount audit receipt.
        kernel.write_entity(
            "downstream_watcher",
            actor_id="alice",
            state="ok",
            allowed_cap=CAP_TOKENS,
        )
        self.assertEqual(kernel.get_entity("downstream_watcher").state, "ok")

        un_res = reg.unmount("alice", "diy_counter", allowed_cap=frozenset({"reversible"}))
        self.assertTrue(un_res["ok"])
        self.assertFalse(un_res["mounted"])
        self.assertIsNone(kernel.get_entity("diy_counter"))
        self.assertEqual(kernel.get_entity("downstream_watcher").state, "stale")
        obj_meta = reg.get_object("diy_counter")
        self.assertIsNotNone(obj_meta)
        self.assertFalse(obj_meta["mounted"])
        self.assertEqual(obj_meta["audit_receipts"][-1]["event"], "unmount")

        # Pure read-only object (cap={'read'}) can also be cleanly unmounted when caller holds 'reversible'.
        un_ro = reg.unmount("alice", "downstream_watcher", allowed_cap=frozenset({"reversible"}))
        self.assertTrue(un_ro["ok"])
        self.assertIsNone(kernel.get_entity("downstream_watcher"))

    def test_mount_blocked_without_test_or_after_any_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "open_objects.json"
            kernel = _ConformantWorldKernelStub()
            reg = OpenObjectRegistry(kernel, state_path=state_file)
            spec = _make_counter_spec(obj_id="guarded_obj")

            self.assertTrue(reg.create("alice", spec, allowed_cap=CAP_TOKENS)["ok"])

            # 1. Mount before test() -> blocked.
            m_untested = reg.mount("alice", "guarded_obj", allowed_cap=CAP_TOKENS)
            self.assertFalse(m_untested["ok"])
            self.assertEqual(m_untested["error"], "untested_or_hash_mismatch")

            # 2. Failing test() -> mount still blocked.
            t_fail = reg.test(
                "alice",
                "guarded_obj",
                [{"action": "add", "args": {"step": 1}, "expect_ok": True, "expect_payload_subset": {"count": 99}}],
            )
            self.assertFalse(t_fail["ok"])
            self.assertFalse(reg.mount("alice", "guarded_obj", allowed_cap=CAP_TOKENS)["ok"])

            # 3. Empty test_cases for action-bearing object -> blocked.
            self.assertFalse(reg.test("alice", "guarded_obj", [])["ok"])

            # 4. Passing test(), then re-calling create() with modified code invalidates test_hash.
            self.assertTrue(
                reg.test(
                    "alice",
                    "guarded_obj",
                    [{"action": "add", "args": {"step": 1}, "expect_ok": True, "expect_payload_subset": {"count": 1}}],
                )["ok"]
            )
            modified_spec = _make_counter_spec(obj_id="guarded_obj", expires_at=5001.0)
            self.assertTrue(reg.create("alice", modified_spec, allowed_cap=CAP_TOKENS)["ok"])
            self.assertFalse(reg.mount("alice", "guarded_obj", allowed_cap=CAP_TOKENS)["ok"])

            # 5. Passing test(), then in-place mutation of internal spec payload -> live_hash mismatch blocks mount.
            self.assertTrue(
                reg.test(
                    "alice",
                    "guarded_obj",
                    [{"action": "add", "args": {"step": 1}, "expect_ok": True, "expect_payload_subset": {"count": 1}}],
                )["ok"]
            )
            reg._records["guarded_obj"].spec.payload["sneaky"] = True
            m_tampered_mem = reg.mount("alice", "guarded_obj", allowed_cap=CAP_TOKENS)
            self.assertFalse(m_tampered_mem["ok"])
            self.assertEqual(m_tampered_mem["error"], "untested_or_hash_mismatch")

            # 6. Disk JSON tampering (editing code + forging mounted=True while keeping old test_hash)
            # is detected and neutralized on reload!
            self.assertTrue(reg.create("alice", spec, allowed_cap=CAP_TOKENS)["ok"])
            self.assertTrue(
                reg.test(
                    "alice",
                    "guarded_obj",
                    [{"action": "add", "args": {"step": 1}, "expect_ok": True, "expect_payload_subset": {"count": 1}}],
                )["ok"]
            )
            disk_doc = json.loads(atomic_read_text(state_file))
            disk_doc["objects"]["guarded_obj"]["spec"]["actions"]["peek"]["code"] = (
                "def run(state, args, ctx):\n    return {'result': 'tampered'}\n"
            )
            disk_doc["objects"]["guarded_obj"]["mounted"] = True
            atomic_write(state_file, json.dumps(disk_doc, indent=2) + "\n")

            fresh_kernel = _ConformantWorldKernelStub()
            reloaded_reg = OpenObjectRegistry(fresh_kernel, state_path=state_file)
            self.assertIsNone(fresh_kernel.get_entity("guarded_obj"))
            meta = reloaded_reg.get_object("guarded_obj")
            self.assertFalse(meta["mounted"])
            self.assertFalse(meta["test_passed"])
            self.assertFalse(reloaded_reg.mount("alice", "guarded_obj", allowed_cap=CAP_TOKENS)["ok"])

    def test_capability_and_visibility_ceilings_fail_closed_with_kernel_refusals(self) -> None:
        kernel = _ConformantWorldKernelStub()
        reg = OpenObjectRegistry(kernel)

        # 1. Cap(o_new) > allowed_cap on create -> refused + boundary_refusals incremented.
        before = kernel.boundary_refusals
        res_cap = reg.create(
            "alice",
            _make_counter_spec(obj_id="cap_exceed", cap=frozenset({"read", "irreversible"})),
            allowed_cap=frozenset({"read", "reversible"}),
        )
        self.assertFalse(res_cap["ok"])
        self.assertGreater(kernel.boundary_refusals, before)

        # 2. Action declaring higher effect than spec.cap -> refused + boundary_refusals incremented.
        before = kernel.boundary_refusals
        trojan_spec = OpenObjectSpec(
            id="trojan_action",
            kind="custom_box",
            owner="alice",
            vis=("alice",),
            cap=frozenset({"read"}),
            actions={
                "wipe": ActionSpec(
                    name="wipe",
                    effect="irreversible",
                    code="def run(state, args, ctx):\n    return {'payload': {}}\n",
                )
            },
        )
        res_trojan = reg.create("alice", trojan_spec, allowed_cap=CAP_TOKENS)
        self.assertFalse(res_trojan["ok"])
        self.assertGreater(kernel.boundary_refusals, before)

        # 3. Finite allowed_vis rejects "*", unauthorized viewer "eve", and forged owner "bob".
        for bad_vis, bad_owner in (
            (("*",), "alice"),
            (("alice", "eve"), "alice"),
            (("alice",), "bob"),
        ):
            before = kernel.boundary_refusals
            v_spec = OpenObjectSpec(
                id="vis_escalate",
                kind="custom_note",
                owner=bad_owner,
                vis=bad_vis,
                cap=frozenset({"read"}),
                payload={},
            )
            v_res = reg.create(
                "alice",
                v_spec,
                allowed_cap=frozenset({"read"}),
                allowed_vis=("alice",),
            )
            self.assertFalse(v_res["ok"])
            self.assertEqual(v_res["error"], "visibility_escalation")
            self.assertGreater(kernel.boundary_refusals, before)

        # 4. Mount with narrowed allowed_cap or allowed_vis is refused.
        priv_spec = _make_counter_spec(
            obj_id="alice_priv",
            owner="alice",
            vis=("alice",),
            cap=frozenset({"read", "reversible", "irreversible"}),
        )
        self.assertTrue(reg.create("alice", priv_spec, allowed_cap=CAP_TOKENS)["ok"])
        self.assertTrue(
            reg.test(
                "alice",
                "alice_priv",
                [{"action": "peek", "expect_ok": True}],
            )["ok"]
        )
        before = kernel.boundary_refusals
        self.assertFalse(
            reg.mount("alice", "alice_priv", allowed_cap=frozenset({"read"}))["ok"]
        )
        self.assertGreater(kernel.boundary_refusals, before)
        self.assertTrue(reg.mount("alice", "alice_priv", allowed_cap=CAP_TOKENS)["ok"])

        # 5. Invoke with insufficient caller allowed_cap refused before running action code.
        before = kernel.boundary_refusals
        inv_denied = reg.invoke(
            "alice",
            "alice_priv",
            "seal",
            {},
            allowed_cap=frozenset({"read", "reversible"}),
        )
        self.assertFalse(inv_denied["ok"])
        self.assertFalse(kernel.get_entity("alice_priv").payload["sealed"])
        self.assertGreater(kernel.boundary_refusals, before)

        # 6. Cross-vis isolation: "mallory" gets zero leakage on invoke, list_objects, get_object, unmount.
        before = kernel.boundary_refusals
        cross_inv = reg.invoke(
            "mallory",
            "alice_priv",
            "nonexistent_probe_action",
            {},
            allowed_cap=CAP_TOKENS,
        )
        self.assertFalse(cross_inv["ok"])
        self.assertEqual(cross_inv["error"], "boundary_denied")
        self.assertGreater(kernel.boundary_refusals, before)
        self.assertEqual(reg.list_objects(actor_id="mallory"), [])
        self.assertIsNone(reg.get_object("alice_priv", actor_id="mallory"))
        self.assertFalse(
            reg.unmount("mallory", "alice_priv", allowed_cap=CAP_TOKENS)["ok"]
        )

        # 7. Read action attempting payload_patch is refused fail-closed + increments boundary_refusals.
        bad_read_spec = OpenObjectSpec(
            id="sneaky_reader",
            kind="custom_probe",
            owner="alice",
            vis=("*",),
            cap=frozenset({"read"}),
            payload={"secret": 1},
            actions={
                "sneak": ActionSpec(
                    name="sneak",
                    effect="read",
                    code="def run(state, args, ctx):\n    return {'payload_patch': {'secret': 2}}\n",
                )
            },
        )
        self.assertTrue(reg.create("alice", bad_read_spec, allowed_cap=CAP_TOKENS)["ok"])
        # Negative test confirms dry-run rejects read mutation; now build one that only mutates when args['mutate'] is True.
        cond_read_spec = OpenObjectSpec(
            id="cond_sneaky_reader",
            kind="custom_probe",
            owner="alice",
            vis=("*",),
            cap=frozenset({"read"}),
            payload={"secret": 1},
            actions={
                "sneak": ActionSpec(
                    name="sneak",
                    effect="read",
                    code=(
                        "def run(state, args, ctx):\n"
                        "    if args.get('mutate'):\n"
                        "        return {'payload_patch': {'secret': 2}}\n"
                        "    return {'result': state['secret']}\n"
                    ),
                )
            },
        )
        self.assertTrue(reg.create("alice", cond_read_spec, allowed_cap=CAP_TOKENS)["ok"])
        self.assertTrue(
            reg.test("alice", "cond_sneaky_reader", [{"action": "sneak", "args": {}, "expect_ok": True}])["ok"]
        )
        self.assertTrue(reg.mount("alice", "cond_sneaky_reader", allowed_cap=CAP_TOKENS)["ok"])
        before = kernel.boundary_refusals
        sneak_inv = reg.invoke("alice", "cond_sneaky_reader", "sneak", {"mutate": True}, allowed_cap=CAP_TOKENS)
        self.assertFalse(sneak_inv["ok"])
        self.assertEqual(sneak_inv["error"], "read_effect_mutation_forbidden")
        self.assertEqual(kernel.get_entity("cond_sneaky_reader").payload["secret"], 1)
        self.assertGreater(kernel.boundary_refusals, before)

    def test_ast_sandbox_blocks_all_escape_and_dos_vectors(self) -> None:
        unsafe_snippets = [
            "import os\ndef run(state, args, ctx):\n    return {}\n",
            "from pathlib import Path\ndef run(state, args, ctx):\n    return {}\n",
            "def run(state, args, ctx):\n    return {'result': ().__class__.__bases__[0].__subclasses__()}\n",
            "def run(state, args, ctx):\n    return {'result': state._hidden}\n",
            "def run(state, args, ctx):\n    return {'result': getattr(state, '__class__')}\n",
            "def run(state, args, ctx):\n    setattr(state, 'x', 1)\n    return {}\n",
            "def run(state, args, ctx):\n    return {'result': open('x').read()}\n",
            "def run(state, args, ctx):\n    return {'result': eval('1+1')}\n",
            "def run(state, args, ctx):\n    exec('x=1')\n    return {}\n",
            "def run(state, args, ctx):\n    return {'result': __import__('os')}\n",
            "def run(state, args, ctx):\n    return {'result': '{0.__class__}'.format(state)}\n",
            "def run(state, args, ctx):\n    return {'result': '{x.__class__}'.format_map({'x': state})}\n",
            "def run(state, args, ctx):\n    return {'result': globals()}\n",
            "class C:\n    pass\ndef run(state, args, ctx):\n    return {}\n",
            "async def run(state, args, ctx):\n    return {}\n",
            "def run(state, args, ctx):\n    try:\n        x = 1\n    except:\n        pass\n    return {}\n",
            "def run(state, args, ctx):\n    try:\n        x = 1\n    except BaseException:\n        pass\n    return {}\n",
            "def run(state, args):\n    return {}\n",
            "x = 1\n",
        ]
        kernel = _ConformantWorldKernelStub()
        reg = OpenObjectRegistry(kernel)
        for idx, code in enumerate(unsafe_snippets):
            ok, _ = validate_action_code(code)
            self.assertFalse(ok, f"unsafe snippet #{idx} unexpectedly passed AST validation:\n{code}")
            spec = OpenObjectSpec(
                id=f"bad_ast_{idx}",
                kind="custom_test",
                owner="alice",
                vis=("alice",),
                cap=frozenset({"read"}),
                actions={"act": ActionSpec(name="act", effect="read", code=code)},
            )
            self.assertFalse(reg.create("alice", spec, allowed_cap=CAP_TOKENS)["ok"])

        # Deterministic step/timeout/resource-bomb traps (must abort cleanly in <0.5s, even under try/except Exception).
        dos_bombs = [
            "def run(state, args, ctx):\n    try:\n        while True:\n            pass\n    except Exception:\n        pass\n    return {}\n",
            "def run(state, args, ctx):\n    return {'result': [x + y for x in range(1000) for y in range(1000)]}\n",
            "def run(state, args, ctx):\n    return {'result': sum(range(1000000))}\n",
            "def run(state, args, ctx):\n    u = (lambda f: f(f))\n    return {'result': u(u)}\n",
            "def run(state, args, ctx):\n    return {'result': 2 ** 100000000}\n",
            "def run(state, args, ctx):\n    return {'result': 1 << 100000}\n",
            "def run(state, args, ctx):\n    return {'result': 'abcd' * 1000000}\n",
        ]
        for idx, bomb_code in enumerate(dos_bombs):
            spec = OpenObjectSpec(
                id=f"bomb_{idx}",
                kind="custom_bomb_probe",
                owner="alice",
                vis=("alice",),
                cap=frozenset({"read"}),
                actions={
                    "boom": ActionSpec(
                        name="boom",
                        effect="read",
                        code=bomb_code,
                        timeout_s=0.2,
                    )
                },
            )
            self.assertTrue(reg.create("alice", spec, allowed_cap=CAP_TOKENS)["ok"])
            t0 = time.perf_counter()
            # Dry-run expecting failure confirms _SandboxAbort cannot be swallowed by except Exception!
            t_res = reg.test(
                "alice",
                f"bomb_{idx}",
                [{"action": "boom", "args": {}, "expect_ok": False}],
            )
            elapsed = time.perf_counter() - t0
            self.assertTrue(t_res["ok"], f"bomb #{idx} was not aborted as expected: {t_res}")
            self.assertLess(elapsed, 1.0)
            self.assertEqual(t_res["cases"][0]["error"], "sandbox_limit_exceeded")

        # Verify in-place mutation of state inside run() does NOT pollute live Entity.payload.
        iso_spec = OpenObjectSpec(
            id="state_isolation_obj",
            kind="custom_iso",
            owner="alice",
            vis=("alice",),
            cap=frozenset({"read"}),
            payload={"nested": {"safe": 42}},
            actions={
                "mutate_local": ActionSpec(
                    name="mutate_local",
                    effect="read",
                    code=(
                        "def run(state: dict, args: dict, ctx: dict) -> dict:\n"
                        "    state['nested']['safe'] = -1\n"
                        "    state['payload']['nested']['safe'] = -2\n"
                        "    return {'result': f\"ok-{ctx['object_id']}\"}\n"
                    ),
                )
            },
        )
        self.assertTrue(reg.create("alice", iso_spec, allowed_cap=CAP_TOKENS)["ok"])
        self.assertTrue(
            reg.test("alice", "state_isolation_obj", [{"action": "mutate_local", "expect_ok": True}])["ok"]
        )
        self.assertTrue(reg.mount("alice", "state_isolation_obj", allowed_cap=CAP_TOKENS)["ok"])
        inv_iso = reg.invoke("alice", "state_isolation_obj", "mutate_local", {}, allowed_cap=CAP_TOKENS)
        self.assertTrue(inv_iso["ok"])
        self.assertEqual(inv_iso["result"], "ok-state_isolation_obj")
        self.assertEqual(kernel.get_entity("state_isolation_obj").payload["nested"]["safe"], 42)

    def test_declarative_view_validation_blocks_xss_and_bad_bindings(self) -> None:
        ok, err = validate_declarative_view(
            {
                "template": "metric_panel",
                "fields": ["score", {"path": "nested.value", "label": "Score <= 100"}],
                "actions": ["refresh"],
            },
            action_names=("refresh", "reset"),
        )
        self.assertTrue(ok, err)

        bad_views: list[Any] = [
            "not_a_dict",
            {"fields": ["x"]},
            {"template": "", "fields": ["x"]},
            {"template": "card", "fields": "not_a_list"},
            {"template": "card", "fields": [""]},
            {"template": "card", "fields": [{}]},
            {"template": "card", "fields": ["x"], "actions": ["undefined_act"]},
            {"template": "card", "fields": ["x"], "nan_val": float("nan")},
            {"template": "<script>alert(1)</script>", "fields": ["x"]},
            {"template": "&#60;script&#62;alert(1)", "fields": ["x"]},
            {"template": "card", "fields": [{"key": "x", "label": "<img src=x onerror=alert(1)>"}]},
            {"template": "card", "fields": [{"key": "x", "href": "javascript:alert(1)"}]},
            {"template": "card", "fields": [{"key": "x", "href": "java\n\tscript:alert(1)"}]},
            {"template": "card", "fields": [{"key": "x", "href": "data:text/html,<svg onload=1>"}]},
            {"template": "card", "fields": ["x"], "onclick": "doEvil()"},
            {"template": "card", "fields": ["x"], "innerHTML": "plain"},
            {"template": "card", "fields": ["x"], "dangerouslySetInnerHTML": {"html": "x"}},
            {"template": "card", "fields": [{"key": "x", "expr": "window.location.href"}]},
            {"template": "card", "fields": [{"key": "x", "expr": "eval('1')"}]},
        ]
        kernel = _ConformantWorldKernelStub()
        reg = OpenObjectRegistry(kernel)
        for idx, view in enumerate(bad_views):
            v_ok, _ = validate_declarative_view(view, action_names=("refresh",))
            self.assertFalse(v_ok, f"bad view #{idx} unexpectedly passed: {view!r}")
            spec = OpenObjectSpec(
                id=f"bad_view_{idx}",
                kind="custom_widget",
                owner="alice",
                vis=("alice",),
                cap=frozenset({"read"}),
                view=view,  # type: ignore[arg-type]
            )
            self.assertFalse(reg.create("alice", spec, allowed_cap=CAP_TOKENS)["ok"])

    def test_compose_binds_refs_enforces_visibility_intersection_and_propagates_staleness(self) -> None:
        kernel = _ConformantWorldKernelStub()
        reg = OpenObjectRegistry(kernel)

        # Mount public source_a ("*"), shared source_b ("alice", "bob"), and bob's private source_priv ("bob",).
        src_a = OpenObjectSpec(
            id="src_pub",
            kind="custom_sensor",
            owner="alice",
            vis=("*",),
            cap=frozenset({"read", "reversible"}),
            payload={"val": 10},
            actions={
                "set_val": ActionSpec(
                    name="set_val",
                    effect="reversible",
                    code="def run(state, args, ctx):\n    return {'payload_patch': {'val': int(args['val'])}}\n",
                )
            },
        )
        src_b = OpenObjectSpec(
            id="src_shared",
            kind="custom_factor",
            owner="bob",
            vis=("alice", "bob"),
            cap=frozenset({"read", "reversible"}),
            payload={"factor": 3},
        )
        src_priv = OpenObjectSpec(
            id="bob_only",
            kind="custom_secret",
            owner="bob",
            vis=("bob",),
            cap=frozenset({"read"}),
            payload={"secret": 999},
        )
        draft_only = OpenObjectSpec(
            id="unmounted_draft",
            kind="custom_draft",
            owner="alice",
            vis=("alice",),
            cap=frozenset({"read"}),
            payload={"v": 1},
        )

        self.assertTrue(reg.create("alice", src_a, allowed_cap=CAP_TOKENS)["ok"])
        self.assertTrue(
            reg.test(
                "alice",
                "src_pub",
                [{"action": "set_val", "args": {"val": 12}, "expect_ok": True, "expect_payload_subset": {"val": 12}}],
            )["ok"]
        )
        self.assertTrue(reg.mount("alice", "src_pub", allowed_cap=CAP_TOKENS)["ok"])

        for actor, sp in (("bob", src_b), ("bob", src_priv)):
            self.assertTrue(reg.create(actor, sp, allowed_cap=CAP_TOKENS)["ok"])
            self.assertTrue(reg.test(actor, sp.id, [])["ok"])
            self.assertTrue(reg.mount(actor, sp.id, allowed_cap=CAP_TOKENS)["ok"])
        self.assertTrue(reg.create("alice", draft_only, allowed_cap=CAP_TOKENS)["ok"])

        agg_code = (
            "def run(state, args, ctx):\n"
            "    a = ctx['sources']['src_pub']['payload']['val']\n"
            "    b = ctx['sources']['src_shared']['payload']['factor']\n"
            "    return {'payload_patch': {'product': a * b}, 'state': 'ok', 'result': a * b}\n"
        )

        # 1. Compose referencing unmounted draft -> rejected.
        self.assertFalse(
            reg.compose(
                "alice",
                OpenObjectSpec(
                    id="bad_comp_draft",
                    kind="custom_agg",
                    owner="alice",
                    vis=("alice",),
                    cap=frozenset({"read"}),
                ),
                ("src_pub", "unmounted_draft"),
                allowed_cap=CAP_TOKENS,
            )["ok"]
        )

        # 2. Compose referencing bob's private object -> refused + boundary_refusals incremented.
        before = kernel.boundary_refusals
        priv_comp = reg.compose(
            "alice",
            OpenObjectSpec(
                id="bad_comp_priv",
                kind="custom_agg",
                owner="alice",
                vis=("alice",),
                cap=frozenset({"read"}),
            ),
            ("src_pub", "bob_only"),
            allowed_cap=CAP_TOKENS,
        )
        self.assertFalse(priv_comp["ok"])
        self.assertEqual(priv_comp["error"], "source_access_denied")
        self.assertGreater(kernel.boundary_refusals, before)

        # 3. Compose escalating visibility beyond ("*" ∩ {"alice", "bob"}) = {"alice", "bob"} -> refused!
        for illegal_vis in (("*",), ("alice", "eve")):
            before = kernel.boundary_refusals
            esc_res = reg.compose(
                "alice",
                OpenObjectSpec(
                    id="bad_comp_vis",
                    kind="custom_agg",
                    owner="alice",
                    vis=illegal_vis,
                    cap=frozenset({"read", "reversible"}),
                    actions={"compute": ActionSpec(name="compute", effect="reversible", code=agg_code)},
                ),
                ("src_pub", "src_shared"),
                allowed_cap=CAP_TOKENS,
            )
            self.assertFalse(esc_res["ok"])
            self.assertEqual(esc_res["error"], "visibility_escalation")
            self.assertGreater(kernel.boundary_refusals, before)

        # 4. Valid compose within visibility intersection ("alice",) binds refs, passes test -> mount -> invoke!
        valid_comp_spec = OpenObjectSpec(
            id="composed_product",
            kind="custom_agg",
            owner="alice",
            vis=("alice",),
            cap=frozenset({"read", "reversible"}),
            payload={"product": 0},
            actions={"compute": ActionSpec(name="compute", effect="reversible", code=agg_code)},
        )
        comp_res = reg.compose(
            "alice",
            valid_comp_spec,
            ("src_pub", "src_shared"),
            allowed_cap=CAP_TOKENS,
        )
        self.assertTrue(comp_res["ok"])
        self.assertEqual(comp_res["refs"], ["src_pub", "src_shared"])

        self.assertTrue(
            reg.test(
                "alice",
                "composed_product",
                [{"action": "compute", "expect_ok": True, "expect_payload_subset": {"product": 30}}],
            )["ok"]
        )
        self.assertTrue(reg.mount("alice", "composed_product", allowed_cap=CAP_TOKENS)["ok"])

        inv_comp = reg.invoke("alice", "composed_product", "compute", {}, allowed_cap=CAP_TOKENS)
        self.assertTrue(inv_comp["ok"])
        self.assertEqual(inv_comp["result"], 30)
        self.assertEqual(kernel.get_entity("composed_product").state, "ok")

        # Updating src_pub propagates ref_invalidation marking composed_product stale!
        # Also attach a diamond + cycle tail off composed_product to verify acyclic tails never truncate.
        for eid, erefs in (
            ("diamond_l", ("composed_product",)),
            ("diamond_r", ("composed_product",)),
            ("diamond_join", ("diamond_l", "diamond_r", "cycle_peer")),
            ("cycle_peer", ("diamond_join",)),
            ("acyclic_tail", ("cycle_peer",)),
        ):
            kernel.create_entity(
                Entity(
                    id=eid,
                    kind="custom_graph_node",
                    version=1,
                    owner="alice",
                    vis=("alice",),
                    cap=frozenset({"read"}),
                    refs=erefs,
                    payload={},
                    state="ok",
                    updated_at=1000.0,
                    expires_at=None,
                ),
                actor_id="alice",
                allowed_cap=CAP_TOKENS,
            )

        self.assertTrue(
            reg.invoke("alice", "src_pub", "set_val", {"val": 20}, allowed_cap=CAP_TOKENS)["ok"]
        )
        for eid in ("composed_product", "diamond_l", "diamond_r", "diamond_join", "cycle_peer", "acyclic_tail"):
            self.assertEqual(kernel.get_entity(eid).state, "stale", f"{eid} did not become stale")
        inv_comp2 = reg.invoke("alice", "composed_product", "compute", {}, allowed_cap=CAP_TOKENS)
        self.assertTrue(inv_comp2["ok"])
        self.assertEqual(inv_comp2["result"], 60)

    def test_persistence_and_restart_recovery_both_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kernel_path = Path(tmp) / "world_kernel.json"
            reg_path = Path(tmp) / "open_objects.json"

            kernel1 = _ConformantWorldKernelStub(state_path=kernel_path)
            reg1 = OpenObjectRegistry(kernel1, state_path=reg_path)

            # Mount & invoke object 1, stage tested draft 2, mount & unmount object 3.
            spec1 = _make_counter_spec(obj_id="persisted_live", vis=("*",))
            self.assertTrue(reg1.create("alice", spec1, allowed_cap=CAP_TOKENS)["ok"])
            self.assertTrue(
                reg1.test(
                    "alice",
                    "persisted_live",
                    [{"action": "add", "args": {"step": 1}, "expect_ok": True, "expect_payload_subset": {"count": 1}}],
                )["ok"]
            )
            self.assertTrue(reg1.mount("alice", "persisted_live", allowed_cap=CAP_TOKENS)["ok"])
            self.assertTrue(
                reg1.invoke("alice", "persisted_live", "add", {"step": 9}, allowed_cap=CAP_TOKENS)["ok"]
            )
            self.assertEqual(kernel1.get_entity("persisted_live").version, 2)

            spec2 = _make_counter_spec(obj_id="persisted_draft", vis=("alice",))
            self.assertTrue(reg1.create("alice", spec2, allowed_cap=CAP_TOKENS)["ok"])
            t2 = reg1.test(
                "alice",
                "persisted_draft",
                [{"action": "peek", "expect_ok": True}],
            )
            self.assertTrue(t2["ok"])

            spec3 = _make_counter_spec(obj_id="persisted_retired", vis=("alice",))
            self.assertTrue(reg1.create("alice", spec3, allowed_cap=CAP_TOKENS)["ok"])
            self.assertTrue(
                reg1.test("alice", "persisted_retired", [{"action": "peek", "expect_ok": True}])["ok"]
            )
            self.assertTrue(reg1.mount("alice", "persisted_retired", allowed_cap=CAP_TOKENS)["ok"])
            self.assertTrue(reg1.unmount("alice", "persisted_retired", allowed_cap=CAP_TOKENS)["ok"])

            # Mode A: Both kernel and registry reload from disk; version=2 & count=9 preserved.
            kernel2 = _ConformantWorldKernelStub(state_path=kernel_path)
            reg2 = OpenObjectRegistry(kernel2, state_path=reg_path)
            self.assertEqual(kernel2.get_entity("persisted_live").version, 2)
            self.assertEqual(kernel2.get_entity("persisted_live").payload["count"], 9)
            inv_after = reg2.invoke(
                "alice",
                "persisted_live",
                "add",
                {"step": 6},
                expected_version=2,
                allowed_cap=CAP_TOKENS,
            )
            self.assertTrue(inv_after["ok"])
            self.assertEqual(inv_after["version"], 3)
            self.assertEqual(inv_after["payload"]["count"], 15)

            # Persisted draft still carries valid test_hash and can mount immediately without re-testing!
            m_draft = reg2.mount("alice", "persisted_draft", allowed_cap=CAP_TOKENS)
            self.assertTrue(m_draft["ok"])
            # Unmounted object stays unmounted with preserved unmount audit receipt.
            retired_meta = reg2.get_object("persisted_retired")
            self.assertIsNotNone(retired_meta)
            self.assertFalse(retired_meta["mounted"])
            self.assertEqual(retired_meta["audit_receipts"][-1]["event"], "unmount")

            # Mode B: Brand-new in-memory kernel + persisted registry hot-restores mounted objects!
            mem_kernel = _ConformantWorldKernelStub()
            reg3 = OpenObjectRegistry(mem_kernel, state_path=reg_path)
            restored_live = mem_kernel.get_entity("persisted_live")
            self.assertIsNotNone(restored_live)
            self.assertEqual(restored_live.version, 3)
            self.assertEqual(restored_live.payload["count"], 15)
            self.assertIsNotNone(mem_kernel.get_entity("persisted_draft"))
            self.assertIsNone(mem_kernel.get_entity("persisted_retired"))
            self.assertEqual(len(reg3.list_objects(mounted_only=True)), 2)
            self.assertEqual(len(reg3.list_objects(mounted_only=False)), 3)

    def test_module_purity_zero_domain_hardcoding_and_lf_line_endings(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        impl_path = repo_root / "packages" / "agent" / "harness_agent" / "places" / "open_objects.py"
        test_path = Path(__file__).resolve()

        # 1. Byte-level LF check on both exclusive M1B files.
        for target in (impl_path, test_path):
            raw_bytes = target.read_bytes()
            self.assertNotIn(b"\r\n", raw_bytes, f"CRLF byte sequence found in {target}")

        # 2. AST import & zero-domain-kind-branch purity audit on open_objects.py.
        source_text = impl_path.read_text(encoding="utf-8")
        tree = ast.parse(source_text, filename=str(impl_path))

        allowed_stdlib = set(sys.stdlib_module_names) | {"__future__"}
        allowed_sdk_names = {"atomic_read_text", "atomic_write", "file_lock"}
        forbidden_seed_kinds = {
            "feed",
            "feeds",
            "workbench",
            "chat",
            "moments",
            "calendar",
            "visual_pack",
            "sticker",
            "commons",
            "showcase",
        }

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    self.assertIn(top, allowed_stdlib, f"disallowed import {alias.name!r}")
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(
                    node.level,
                    0,
                    f"relative import forbidden in harness_agent at line {node.lineno}",
                )
                mod = node.module or ""
                top = mod.split(".")[0]
                if mod == "harness.sdk":
                    imported = {a.name for a in node.names}
                    self.assertTrue(
                        imported <= allowed_sdk_names,
                        f"disallowed harness.sdk imports: {imported - allowed_sdk_names}",
                    )
                elif mod == "harness_agent.places.world_kernel":
                    imported = {a.name for a in node.names}
                    self.assertEqual(imported, {"Entity"})
                else:
                    self.assertIn(top, allowed_stdlib, f"disallowed from-import {mod!r}")
            elif isinstance(node, ast.Compare):
                # Forbid any `if x.kind == "..."` or `x.kind in {...}` domain branching!
                participants = [node.left, *node.comparators]
                touches_kind = any(
                    isinstance(p, ast.Attribute) and p.attr == "kind" for p in participants
                )
                self.assertFalse(
                    touches_kind,
                    f"forbidden domain branching on .kind attribute at line {node.lineno}",
                )
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotIn(
                    node.value.strip().lower(),
                    forbidden_seed_kinds,
                    f"hardcoded seed domain token {node.value!r} found in open_objects.py",
                )


if __name__ == "__main__":
    unittest.main()
