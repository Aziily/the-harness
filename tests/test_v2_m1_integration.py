"""Independent non-author zero-stub E2E integration tests for Ghost Bot v2 Milestone 1.

Binds REAL ``WorldKernel`` (M1A) directly to REAL ``OpenObjectRegistry`` (M1B) with
zero fakes or kernel stubs, verifying all 5 minimal pure-attribute rules colliding
with DIY ``create / test / mount / compose / invoke / unmount``, visibility lattice
parity (``"*"`` top element), derived ``exposed`` non-version-bumping/non-cascading
invariants, unbounded >600-wave companion JSONL trajectory replay across restarts,
and clean static purity against ``ANCHOR.md``.
"""

from __future__ import annotations

import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT / "src"), str(_ROOT / "packages" / "agent")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from harness_agent.places import open_objects, world_kernel
from harness_agent.places.open_objects import (
    ActionSpec,
    OpenObjectRegistry,
    OpenObjectSpec,
    WorldKernelPort,
)
from harness_agent.places.world_kernel import CAP_TOKENS, PUBLIC_VIS, Entity, WorldKernel


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now


def _register_actor(
    kernel: WorldKernel,
    actor_id: str,
    *,
    vis: tuple[str, ...] = (PUBLIC_VIS,),
    budget: float = 50.0,
    load_tau: float = 20.0,
    busy_threshold: float = 2.0,
) -> None:
    res = kernel.create_entity(
        Entity(
            id=actor_id,
            kind=f"individual_{actor_id}",
            owner=actor_id,
            vis=vis,
            cap=frozenset({"read", "reversible"}),
            payload={
                "budget": budget,
                "load_tau": load_tau,
                "fatigue_tau": load_tau,
                "busy_threshold": busy_threshold,
            },
        ),
        actor_id=actor_id,
        allowed_cap=CAP_TOKENS,
        allowed_vis=(PUBLIC_VIS,),
    )
    assert res["ok"], f"failed to register actor {actor_id}: {res}"


def _make_counter_spec(
    obj_id: str,
    *,
    owner: str = "alice",
    vis: tuple[str, ...] = ("alice", "bob"),
    cap: frozenset[str] = frozenset({"read", "reversible"}),
    refs: tuple[str, ...] = (),
    kind: str = "opaque_kind_counter",
    expires_at: float | None = None,
    with_irreversible: bool = False,
) -> OpenObjectSpec:
    actions = {
        "inc": ActionSpec(
            name="inc",
            effect="reversible",
            cost=0.75,
            code=(
                "def run(state, args, ctx):\n"
                "    delta = int(args.get('delta', 1))\n"
                "    if delta < 0:\n"
                "        raise ValueError('delta must be >= 0')\n"
                "    nxt = int(state.get('count', 0)) + delta\n"
                "    out = {'payload_patch': {'count': nxt, 'last_by': ctx['actor_id']}, 'result': {'count': nxt}}\n"
                "    if 'set_refs' in args:\n"
                "        out['refs'] = list(args['set_refs'])\n"
                "    if 'next_state' in args:\n"
                "        out['state'] = str(args['next_state'])\n"
                "    return out\n"
            ),
        ),
        "peek": ActionSpec(
            name="peek",
            effect="read",
            cost=0.25,
            code=(
                "def run(state, args, ctx):\n"
                "    return {'result': {'count': int(state.get('count', 0)), 'sources': sorted(ctx['sources'].keys())}}\n"
            ),
        ),
    }
    if with_irreversible:
        actions["seal"] = ActionSpec(
            name="seal",
            effect="irreversible",
            cost=1.0,
            code=(
                "def run(state, args, ctx):\n"
                "    return {'payload_patch': {'sealed': True}, 'state': 'ok', 'result': {'sealed': True}}\n"
            ),
        )
    return OpenObjectSpec(
        id=obj_id,
        kind=kind,
        owner=owner,
        vis=vis,
        cap=cap,
        refs=refs,
        payload={"count": 0},
        expires_at=expires_at,
        actions=actions,
        view={
            "template": "card",
            "fields": [{"key": "count", "label": "Count"}],
            "actions": ["inc", "peek"],
        },
    )


class TestV2M1ZeroStubIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.world_path = Path(self.tmp.name) / "world-v2.json"
        self.reg_path = Path(self.tmp.name) / "open-objects.json"
        self.clock = _Clock(1000.0)
        self.kernel = WorldKernel(self.world_path, clock=self.clock)
        self.reg = OpenObjectRegistry(self.kernel, state_path=self.reg_path)
        self.assertIsInstance(self.kernel, WorldKernelPort)
        _register_actor(self.kernel, "alice", budget=10.0, load_tau=10.0, busy_threshold=1.5)
        _register_actor(self.kernel, "bob", budget=10.0, load_tau=10.0, busy_threshold=1.5)
        _register_actor(self.kernel, "eve", budget=10.0, load_tau=10.0, busy_threshold=1.5)

    def _create_test_mount(
        self,
        actor: str,
        spec: OpenObjectSpec,
        *,
        allowed_cap: frozenset[str] = frozenset({"read", "reversible"}),
        allowed_vis: tuple[str, ...] | None = None,
    ) -> dict:
        c = self.reg.create(actor, spec, allowed_cap=allowed_cap, allowed_vis=allowed_vis)
        self.assertTrue(c["ok"], f"create failed: {c}")
        t = self.reg.test(
            actor,
            spec.id,
            [
                {"action": "inc", "args": {"delta": 2}, "expect_ok": True, "expect_payload_subset": {"count": 2}},
                {"action": "inc", "args": {"delta": -1}, "expect_ok": False, "expect_payload_subset": {"count": 2}},
                {"action": "peek", "args": {}, "expect_ok": True},
            ],
        )
        self.assertTrue(t["ok"], f"test failed: {t}")
        m = self.reg.mount(actor, spec.id, allowed_cap=allowed_cap, allowed_vis=allowed_vis)
        self.assertTrue(m["ok"], f"mount failed: {m}")
        return m

    def test_all_five_rules_collide_with_real_diy_lifecycle(self) -> None:
        # 1. Create -> test -> mount base object A (shared alice+bob, expires at t=1050).
        spec_a = _make_counter_spec(
            "obj_a",
            owner="alice",
            vis=("alice", "bob"),
            expires_at=1050.0,
        )
        self._create_test_mount("alice", spec_a, allowed_vis=("alice", "bob"))
        ent_a = self.kernel.get_entity("obj_a")
        self.assertIsInstance(ent_a, Entity)
        self.assertEqual(ent_a.version, 1)

        # Rule 1 (exposure): mount exposed obj_a to alice and bob, NOT eve.
        self.assertIn("obj_a", self.kernel.get_entity("alice").payload["exposed"])
        self.assertIn("obj_a", self.kernel.get_entity("bob").payload["exposed"])
        self.assertNotIn("obj_a", self.kernel.get_entity("eve").payload.get("exposed", {}))

        # Private secret object owned by alice only (invisible to bob & eve).
        spec_secret = _make_counter_spec("obj_secret", owner="alice", vis=("alice",))
        self._create_test_mount("alice", spec_secret, allowed_vis=("alice",))

        # 2. Compose downstream object B referencing obj_a; also compose diamond C referencing (obj_a, obj_b).
        spec_b = _make_counter_spec("obj_b", owner="bob", vis=("alice", "bob"))
        comp_b = self.reg.compose(
            "bob",
            spec_b,
            ("obj_a",),
            allowed_cap=frozenset({"read", "reversible"}),
            allowed_vis=("alice", "bob"),
        )
        self.assertTrue(comp_b["ok"], comp_b)
        self.assertIn("obj_a", comp_b["refs"])
        self.assertTrue(
            self.reg.test("bob", "obj_b", [{"action": "peek", "args": {}, "expect_ok": True}])["ok"]
        )
        self.assertTrue(
            self.reg.mount(
                "bob",
                "obj_b",
                allowed_cap=frozenset({"read", "reversible"}),
                allowed_vis=("alice", "bob"),
            )["ok"]
        )

        # Create an invisible dependent owned by eve that points to obj_a via pre-existing ref
        # (simulated by creating an entity referencing an id before creation or testing cross-vis ref guard).
        # First verify cross-vis ref write via DIY invoke is 100% blocked by Rule 5.
        refusals_before = self.kernel.boundary_refusals
        bad_ref = self.reg.invoke(
            "bob",
            "obj_b",
            "inc",
            {"delta": 1, "set_refs": ["obj_a", "obj_secret"]},
            allowed_cap=frozenset({"read", "reversible"}),
            branch_id="branch_bad_ref",
        )
        self.assertFalse(bad_ref["ok"])
        self.assertEqual(bad_ref["kernel"]["reason"], "cross_vis_ref")
        self.assertEqual(self.kernel.boundary_refusals, refusals_before + 1)

        # Also verify Rule 2 (ref_invalidation) respects vis: an entity owned by eve referencing obj_secret
        # (e.g. if created before obj_secret existed) does NOT get marked stale when obj_secret mutates.
        self.kernel.create_entity(
            Entity(id="eve_dangling_ref", kind="opaque_dep", owner="eve", vis=("eve",), refs=("obj_late_secret",)),
            actor_id="eve",
            allowed_cap=frozenset({"read", "reversible"}),
        )
        spec_late = _make_counter_spec("obj_late_secret", owner="alice", vis=("alice",))
        self._create_test_mount("alice", spec_late, allowed_vis=("alice",))
        self.assertTrue(
            self.reg.invoke(
                "alice",
                "obj_late_secret",
                "inc",
                {"delta": 1},
                allowed_cap=frozenset({"read", "reversible"}),
            )["ok"]
        )
        self.assertEqual(self.kernel.get_entity("eve_dangling_ref").state, "fresh")

        # Rule 2 (ref_invalidation along visible edge) + Rule 4 (physical cost & fatigue).
        self.clock.now = 1010.0
        inv1 = self.reg.invoke(
            "alice",
            "obj_a",
            "inc",
            {"delta": 3},
            expected_version=1,
            allowed_cap=frozenset({"read", "reversible"}),
            branch_id="branch_work",
        )
        self.assertTrue(inv1["ok"], inv1)
        self.assertEqual(inv1["version"], 2)
        self.assertEqual(inv1["payload"]["count"], 3)
        # Visible dependent obj_b became stale referencing obj_a.
        ent_b = self.kernel.get_entity("obj_b")
        self.assertEqual(ent_b.state, "stale")
        self.assertIn("obj_a", ent_b.payload.get("stale_refs", []))
        # Actor alice physical load, fatigue, and budget recorded on real actor entity.
        alice_ent = self.kernel.get_entity("alice")
        self.assertGreater(alice_ent.payload["load"], 0.0)
        self.assertAlmostEqual(alice_ent.payload["fatigue"]["branch_work"], 0.75, places=6)
        self.assertLess(alice_ent.payload["budget"], 10.0)

        # Read-effect action also meters actor via record_action without bumping object version.
        v_before_read = self.kernel.get_entity("obj_b").version
        rd = self.reg.invoke(
            "bob",
            "obj_b",
            "peek",
            {},
            allowed_cap=frozenset({"read"}),
            branch_id="branch_peek",
        )
        self.assertTrue(rd["ok"], rd)
        self.assertEqual(rd["result"]["sources"], ["obj_a"])
        self.assertEqual(self.kernel.get_entity("obj_b").version, v_before_read)
        self.assertAlmostEqual(self.kernel.get_entity("bob").payload["fatigue"]["branch_peek"], 0.25, places=6)

        # Rule 3 (version_conflict): stale expected_version=1 refuses overwrite & marks BOTH target and actor.
        conflict = self.reg.invoke(
            "bob",
            "obj_a",
            "inc",
            {"delta": 99},
            expected_version=1,
            allowed_cap=frozenset({"read", "reversible"}),
        )
        self.assertFalse(conflict["ok"])
        self.assertTrue(conflict["conflict"])
        self.assertEqual(self.kernel.get_entity("obj_a").payload["count"], 3)
        self.assertEqual(self.kernel.get_entity("obj_a").state, "conflict")
        self.assertEqual(self.kernel.get_entity("bob").state, "conflict")

        # Rule 1 (clock expiry) + Rule 4 (exponential decay & busy recovery).
        # Push alice into busy first via repeated invocations.
        inv2 = self.reg.invoke(
            "alice",
            "obj_a",
            "inc",
            {"delta": 1, "next_state": "fresh"},
            expected_version=2,
            allowed_cap=frozenset({"read", "reversible"}),
            branch_id="branch_work",
        )
        self.assertTrue(inv2["ok"], inv2)
        self.assertTrue(self.kernel.get_entity("alice").payload["busy"])
        self.assertEqual(self.kernel.get_entity("alice").state, "busy")

        # Advance clock past obj_a.expires_at (1050.0) and several load_tau periods.
        self.clock.now = 1080.0
        tick_events = self.kernel.advance_clock(1080.0)
        self.assertTrue(any(e["type"] == "expired" and e["entity_id"] == "obj_a" for e in tick_events))
        self.assertEqual(self.kernel.get_entity("obj_a").state, "stale")
        self.assertEqual(self.kernel.get_entity("alice").state, "ok")
        self.assertFalse(self.kernel.get_entity("alice").payload["busy"])
        self.assertLess(self.kernel.get_entity("alice").payload["fatigue"]["branch_work"], 0.1)

        # Rule 5 (egress_boundary_guard): 100% refusal on cross-vis, over-cap, and unauthorized irreversible.
        # (a) Cross-vis invoke & unmount by eve on obj_a.
        r0 = self.kernel.boundary_refusals
        self.assertFalse(
            self.reg.invoke("eve", "obj_a", "peek", {}, allowed_cap=CAP_TOKENS)["ok"]
        )
        self.assertFalse(
            self.reg.unmount("eve", "obj_a", allowed_cap=CAP_TOKENS)["ok"]
        )
        self.assertGreaterEqual(self.kernel.boundary_refusals, r0 + 2)

        # (b) Over-cap Cap(o_new) > allowed_cap refused at create.
        r1 = self.kernel.boundary_refusals
        spec_over = _make_counter_spec(
            "obj_over",
            owner="alice",
            vis=("alice",),
            cap=frozenset({"read", "reversible", "irreversible"}),
            with_irreversible=True,
        )
        over_res = self.reg.create("alice", spec_over, allowed_cap=frozenset({"read", "reversible"}))
        self.assertFalse(over_res["ok"])
        self.assertEqual(over_res["error"], "capability_escalation")
        self.assertEqual(self.kernel.boundary_refusals, r1 + 1)

        # (c) Irreversible object created & mounted with explicit CAP_TOKENS ceiling,
        # then unauthorized irreversible invoke (omitting "irreversible") is 100% refused,
        # while explicitly authorized irreversible invoke succeeds.
        self._create_test_mount("alice", spec_over, allowed_cap=CAP_TOKENS, allowed_vis=("alice",))
        r2 = self.kernel.boundary_refusals
        denied_irr = self.reg.invoke(
            "alice",
            "obj_over",
            "seal",
            {},
            allowed_cap=frozenset({"read", "reversible"}),
        )
        self.assertFalse(denied_irr["ok"])
        self.assertEqual(denied_irr["error"], "boundary_denied")
        self.assertEqual(self.kernel.boundary_refusals, r2 + 1)
        self.assertNotIn("sealed", self.kernel.get_entity("obj_over").payload)

        ok_irr = self.reg.invoke("alice", "obj_over", "seal", {}, allowed_cap=CAP_TOKENS)
        self.assertTrue(ok_irr["ok"], ok_irr)
        self.assertTrue(self.kernel.get_entity("obj_over").payload["sealed"])

        # Unmount obj_a triggers ref_invalidation on visible dependent obj_b (after refreshing obj_b first).
        self.assertTrue(
            self.reg.invoke(
                "bob",
                "obj_b",
                "inc",
                {"delta": 1, "next_state": "fresh"},
                allowed_cap=frozenset({"read", "reversible"}),
            )["ok"]
        )
        self.assertEqual(self.kernel.get_entity("obj_b").state, "fresh")
        unm = self.reg.unmount("alice", "obj_a", allowed_cap=frozenset({"read", "reversible"}))
        self.assertTrue(unm["ok"], unm)
        self.assertIsNone(self.kernel.get_entity("obj_a"))
        self.assertEqual(self.kernel.get_entity("obj_b").state, "stale")
        self.assertIn("obj_a", self.kernel.get_entity("obj_b").payload.get("stale_refs", []))

        # Budget exhaustion blocks further actions cleanly.
        self.kernel.write_entity("eve", actor_id="eve", payload_patch={"budget": 0.5})
        spec_eve = _make_counter_spec("obj_eve", owner="eve", vis=("eve",))
        self._create_test_mount("eve", spec_eve, allowed_vis=("eve",))
        first_spend = self.reg.invoke(
            "eve", "obj_eve", "inc", {"delta": 1}, allowed_cap=frozenset({"read", "reversible"})
        )
        self.assertTrue(first_spend["ok"], first_spend)
        self.assertEqual(self.kernel.get_entity("eve").payload["budget"], 0.0)
        self.assertTrue(self.kernel.get_entity("eve").payload["asleep"])
        blocked_spend = self.reg.invoke(
            "eve", "obj_eve", "inc", {"delta": 1}, allowed_cap=frozenset({"read", "reversible"})
        )
        self.assertFalse(blocked_spend["ok"])
        self.assertEqual(blocked_spend["kernel"]["reason"], "budget_exhausted")

    def test_vis_wildcard_lattice_parity_and_compose_non_escalation(self) -> None:
        # Public source ("*") + scoped source ("alice", "bob")
        pub_spec = _make_counter_spec("src_pub", owner="alice", vis=(PUBLIC_VIS,))
        scoped_spec = _make_counter_spec("src_scoped", owner="alice", vis=("alice", "bob"))
        priv_spec = _make_counter_spec("src_priv", owner="alice", vis=("alice",))
        self._create_test_mount("alice", pub_spec, allowed_vis=(PUBLIC_VIS,))
        self._create_test_mount("alice", scoped_spec, allowed_vis=("alice", "bob"))
        self._create_test_mount("alice", priv_spec, allowed_vis=("alice",))

        # Composing src_pub ("*") & src_scoped ("alice", "bob") has intersection {"alice", "bob"}.
        # Escalating to ("*",) or ("alice", "bob", "eve") MUST fail closed with kernel refusal.
        for bad_vis in ((PUBLIC_VIS,), ("alice", "bob", "eve")):
            r0 = self.kernel.boundary_refusals
            bad = self.reg.compose(
                "alice",
                _make_counter_spec("bad_comp", owner="alice", vis=bad_vis),
                ("src_pub", "src_scoped"),
                allowed_cap=frozenset({"read", "reversible"}),
                allowed_vis=(PUBLIC_VIS,),
            )
            self.assertFalse(bad["ok"], f"expected escalation denial for vis={bad_vis}")
            self.assertEqual(bad["error"], "visibility_escalation")
            self.assertEqual(self.kernel.boundary_refusals, r0 + 1)

        # Composing within the intersection ("alice", "bob") succeeds and mounts cleanly.
        good_spec = _make_counter_spec("good_comp", owner="alice", vis=("alice", "bob"))
        ok_comp = self.reg.compose(
            "alice",
            good_spec,
            ("src_pub", "src_scoped"),
            allowed_cap=frozenset({"read", "reversible"}),
            allowed_vis=(PUBLIC_VIS,),
        )
        self.assertTrue(ok_comp["ok"], ok_comp)
        self.assertTrue(
            self.reg.test("alice", "good_comp", [{"action": "peek", "args": {}, "expect_ok": True}])["ok"]
        )
        self.assertTrue(
            self.reg.mount(
                "alice",
                "good_comp",
                allowed_cap=frozenset({"read", "reversible"}),
                allowed_vis=("alice", "bob"),
            )["ok"]
        )

        # Parity between kernel.observe(actor) and open_objects.list_objects(actor_id=actor).
        for actor, expected_objects, forbidden_objects in (
            ("alice", {"src_pub", "src_scoped", "src_priv", "good_comp"}, set()),
            ("bob", {"src_pub", "src_scoped", "good_comp"}, {"src_priv"}),
            ("eve", {"src_pub"}, {"src_scoped", "src_priv", "good_comp"}),
        ):
            obs = self.kernel.observe(actor)
            obs_ids = set(obs["ids"])
            listed_ids = {row["id"] for row in self.reg.list_objects(mounted_only=True, actor_id=actor)}
            self.assertEqual(listed_ids, expected_objects)
            self.assertTrue(expected_objects <= obs_ids)
            self.assertTrue(obs_ids.isdisjoint(forbidden_objects))
            # Zero leaked private ids anywhere in serialized observe(actor) (including exposed maps on alice!).
            blob = json.dumps(obs)
            for secret_id in forbidden_objects:
                self.assertNotIn(secret_id, blob)

    def test_derived_exposed_writes_never_bump_bystander_version_or_cascade(self) -> None:
        pub_spec = _make_counter_spec("pub_board", owner="alice", vis=(PUBLIC_VIS,))
        self._create_test_mount("alice", pub_spec, allowed_vis=(PUBLIC_VIS,))

        # Bystander bob & eve entities have their own versions; also add a non-individual named observer.
        self.kernel.create_entity(
            Entity(id="bystander_widget", kind="opaque_bystander", owner="bob", vis=("bob",)),
            actor_id="bob",
            allowed_cap=frozenset({"read", "reversible"}),
        )
        bob_v0 = self.kernel.get_entity("bob").version
        eve_v0 = self.kernel.get_entity("eve").version
        widget_v0 = self.kernel.get_entity("bystander_widget").version

        # Alice invokes pub_board 5 times -> bob & eve receive derived payload["exposed"]["pub_board"],
        # but neither bob's nor eve's entity version advances, nor do they trigger secondary exposure
        # cascades onto other entities (e.g. bob's bystander_widget or eve's exposed map for bob).
        for step in range(1, 6):
            res = self.reg.invoke(
                "alice",
                "pub_board",
                "inc",
                {"delta": 1},
                allowed_cap=frozenset({"read", "reversible"}),
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(self.kernel.get_entity("bob").version, bob_v0)
            self.assertEqual(self.kernel.get_entity("eve").version, eve_v0)
            self.assertEqual(self.kernel.get_entity("bystander_widget").version, widget_v0)
            self.assertEqual(self.kernel.get_entity("bob").payload["exposed"]["pub_board"]["version"], step + 1)
            self.assertEqual(self.kernel.get_entity("eve").payload["exposed"]["pub_board"]["version"], step + 1)
            # Bob's CAS token is still bob_v0!
            # And bystander_widget was NOT exposed to bob's derived exposure write.
            self.assertNotIn("bob", self.kernel.get_entity("bystander_widget").payload.get("exposed", {}))

        # Verify bob's CAS write using original bob_v0 still succeeds cleanly.
        cas_ok = self.kernel.write_entity(
            "bob",
            actor_id="bob",
            expected_version=bob_v0,
            payload_patch={"note": "cas_still_valid"},
        )
        self.assertTrue(cas_ok["ok"], cas_ok)

    def test_persistence_restart_and_over_600_wave_watermark_replay(self) -> None:
        pub_spec = _make_counter_spec("stream_pub", owner="alice", vis=(PUBLIC_VIS,))
        priv_spec = _make_counter_spec("stream_priv", owner="alice", vis=("alice",))
        self._create_test_mount("alice", pub_spec, allowed_vis=(PUBLIC_VIS,))
        self._create_test_mount("alice", priv_spec, allowed_vis=(PUBLIC_VIS,))

        # Give alice ample budget so 620 real DIY invokes run cleanly without artificial bypass.
        self.kernel.write_entity("alice", actor_id="alice", payload_patch={"budget": 10_000.0})

        for i in range(1, 621):
            self.clock.now += 1.0
            target = "stream_pub" if i % 2 == 1 else "stream_priv"
            res = self.reg.invoke(
                "alice",
                target,
                "inc",
                {"delta": 1},
                allowed_cap=frozenset({"read", "reversible"}),
                branch_id="branch_loop",
            )
            self.assertTrue(res["ok"], f"wave {i} failed: {res}")

        final_v = self.kernel.version
        self.assertGreater(final_v, 600)

        # Main state file stays light (no embedded history array); companion JSONL exists.
        raw_state = json.loads(self.world_path.read_text(encoding="utf-8"))
        self.assertNotIn("history", raw_state)
        self.assertTrue(self.kernel.trajectory_path.is_file())

        # Full restart reload of BOTH WorldKernel and OpenObjectRegistry.
        reloaded_kernel = WorldKernel(self.world_path, clock=self.clock)
        reloaded_reg = OpenObjectRegistry(reloaded_kernel, state_path=self.reg_path)

        self.assertEqual(reloaded_kernel.version, final_v)
        self.assertEqual(reloaded_kernel.get_entity("stream_pub").payload["count"], 310)
        self.assertEqual(reloaded_kernel.get_entity("stream_priv").payload["count"], 310)
        self.assertTrue(reloaded_reg.get_object("stream_pub")["mounted"])
        self.assertTrue(reloaded_reg.get_object("stream_priv")["mounted"])

        # Un-truncated >600-wave replay across restart.
        full_replay = reloaded_kernel.trajectory_since(0)
        self.assertFalse(full_replay["truncated"])
        self.assertEqual(full_replay["to_version"], final_v)
        self.assertEqual(sorted({e["seq"] for e in full_replay["events"]}), list(range(1, final_v + 1)))

        # Bob watermark replay across restart: zero truncation, zero private leaks, zero gaps/repeats.
        split = 320
        all_bob = reloaded_kernel.trajectory_since(0, actor_id="bob")
        self.assertFalse(all_bob["truncated"])
        self.assertTrue(all(e["entity_id"] != "stream_priv" for e in all_bob["events"]))
        reloaded_kernel.advance_watermark("bob", split)
        tail_bob = reloaded_kernel.trajectory_since(split, actor_id="bob")
        self.assertFalse(tail_bob["truncated"])
        self.assertEqual(tail_bob["to_version"], final_v)
        head_bob = [e for e in all_bob["events"] if e["seq"] <= split]
        self.assertEqual(head_bob + tail_bob["events"], all_bob["events"])

        # Mounted DIY objects continue executing at 0-LLM after restart.
        post_restart = reloaded_reg.invoke(
            "bob",
            "stream_pub",
            "inc",
            {"delta": 5},
            allowed_cap=frozenset({"read", "reversible"}),
        )
        self.assertTrue(post_restart["ok"], post_restart)
        self.assertEqual(post_restart["payload"]["count"], 315)
        self.assertEqual(reloaded_kernel.version, final_v + 1)

    def test_static_anchor_purity_across_both_m1_modules(self) -> None:
        for mod in (world_kernel, open_objects):
            path = Path(mod.__file__)
            raw = path.read_bytes()
            self.assertEqual(raw.count(b"\r\n"), 0, f"{path.name} must use LF-only line endings")
            src = raw.decode("utf-8")
            self.assertNotIn("MAX_HISTORY_WAVES", src)
            tree = ast.parse(src, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    if isinstance(node, ast.Import):
                        names = [a.name for a in node.names]
                    else:
                        names = [node.module or ""]
                    for name in names:
                        self.assertFalse(
                            name.startswith("harness.") and name != "harness.sdk",
                            f"{path.name} must only import harness via harness.sdk, found {name!r}",
                        )
                        self.assertNotIn("world_engine", name)
                        self.assertNotIn("commons", name)


if __name__ == "__main__":
    unittest.main()
