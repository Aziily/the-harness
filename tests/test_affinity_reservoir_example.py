"""Contract tests for the standalone L4-read-only `examples/affinity-reservoir/` skill."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
import tempfile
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
from harness.runtime.learning.learner import candidate
from harness_agent.identity import take
from harness_agent.memory import sources
from harness_agent.memory.learning import check_loader_gate, check_read_only_python_source
from harness_agent.memory.state import Identity
from harness_agent.places.chats import MAIN
from harness_agent.runtime.life import Life

EXAMPLE_DIR = _ROOT / "examples" / "affinity-reservoir"
PROGRAM_PATH = EXAMPLE_DIR / "program.py"
TEST_PATH = EXAMPLE_DIR / "test.py"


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

    def __init__(self, replies=()):
        self._replies = list(replies)
        self.calls: list[tuple[str, list]] = []

    def complete(self, system, messages, **_kw):
        self.calls.append((system, messages))
        text = self._replies.pop(0) if self._replies else "<done>reviewed</done>"
        return ChatReply(text=text, usage=dict(USAGE))


class _StubGitHubPlace:
    def __init__(self, place_id: str = "github", *, proactive: str = "learn", folder: Path | None = None):
        self.id = place_id
        self.kind = "channel"
        self.title = "GitHub"
        self.folder = folder
        self.row = {"id": place_id, "kind": "channel", "title": "GitHub", "proactive": proactive}
        self.presence = None

    def close(self) -> None:
        pass


def _gh_entry(
    number: int,
    title: str,
    *,
    author: str = "SihanXU",
    reason: str = "subscribed",
    addressed: bool = True,
    draft: bool = False,
    files: list[str] | None = None,
    body: str = "",
    additions: int | None = None,
    deletions: int | None = None,
    repo: str = "org/the-harness",
    kind: str = "PullRequest",
) -> dict:
    data: dict = {
        "kind": kind,
        "repo": repo,
        "number": number,
        "title": title,
        "author": author,
        "reason": reason,
        "addressed": addressed,
        "draft": draft,
    }
    if files is not None:
        data["files"] = files
    if body:
        data["body"] = body
    if additions is not None:
        data["additions"] = additions
    if deletions is not None:
        data["deletions"] = deletions
    return {"type": "github.notification", "data": data}


def _pr_event(
    seq: int,
    number: int,
    title: str,
    ts: float,
    *,
    author: str = "SihanXU",
    files: list[str] | None = None,
    body: str = "",
    additions: int | None = None,
    deletions: int | None = None,
    facets: dict | None = None,
) -> dict:
    entry = _gh_entry(
        number,
        title,
        author=author,
        files=files,
        body=body,
        additions=additions,
        deletions=deletions,
    )
    if facets is not None:
        entry["data"]["facets"] = facets
    return {
        "seq": seq,
        "time": float(ts),
        "kind": "github.notification",
        "scope": "world",
        "place": "github",
        "addressed": True,
        "data": entry["data"],
    }


def _call_text(call: tuple[str, list]) -> str:
    system, messages = call
    parts = [str(system)]
    for m in messages:
        parts.append(str(m.get("content") or "") if isinstance(m, dict) else str(m))
    return "\n".join(parts)


class AffinityReservoirExampleTests(unittest.TestCase):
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
        life.places["github"] = _StubGitHubPlace("github", proactive=proactive, folder=place_folder)
        chat = "place-github"
        life.chats.ensure(chat, kind="place", title="GitHub", place="github")
        return life, chat

    def _install_affinity_reservoir(self, life: Life) -> dict:
        res = life.learning.learn_skill(
            MAIN,
            {
                "name": "affinity_reservoir",
                "description": "Group waiting events into affinity clusters with patience budgets.",
                "code": PROGRAM_PATH.read_text(encoding="utf-8"),
                "test": TEST_PATH.read_text(encoding="utf-8"),
            },
        )
        self.assertEqual(res.get("learned"), "affinity_reservoir", res)
        return res

    def test_01_read_only_ast_loader_gate_self_test_and_skill_source_adoption(self):
        code = PROGRAM_PATH.read_text(encoding="utf-8")
        test_code = TEST_PATH.read_text(encoding="utf-8")

        self.assertEqual(
            check_read_only_python_source(code, filename=str(PROGRAM_PATH)),
            (True, "read-only"),
        )
        item = candidate("skill", "affinity_reservoir", code, test_code, summary="affinity reservoir")
        gate = check_loader_gate(item)
        self.assertTrue(gate["ok"], gate)

        proc = subprocess.run([sys.executable, str(TEST_PATH)], cwd=_ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"standalone test.py failed:\n{proc.stdout}\n{proc.stderr}")

        clock = _Clock()
        model = _StubModel()
        life, _chat = self._make_life(Identity("ex-adopt"), model, clock, proactive="learn")

        added = sources.add(life, str(EXAMPLE_DIR))
        self.assertEqual(added["added"], ["affinity_reservoir"])
        skill_dir = sources.global_skills_root() / "affinity_reservoir"
        self.assertTrue((skill_dir / "program.proposed.py").is_file())
        self.assertFalse((skill_dir / "program.py").exists())

        # Documented `the-harness agent adopt --test` records per-identity SHA-256 approval
        # without replacing program.proposed.py globally for other identities.
        adopted = take.test_adopted(life.identity, names=["affinity_reservoir"])
        self.assertEqual(len(adopted), 1, adopted)
        self.assertTrue(adopted[0]["ok"], adopted)
        self.assertEqual(adopted[0]["evidence"], "own_test")
        self.assertFalse((skill_dir / "program.py").exists())
        self.assertEqual(
            sources.global_skill_approved_program(life.identity, "affinity_reservoir", skill_dir),
            skill_dir / "program.proposed.py",
        )
        out = life.run_skill(
            _chat,
            "affinity_reservoir",
            {"initial_s": 60.0},
            _pr_event(1, 101, "feat(app): test", clock.now),
            None,
        )
        self.assertEqual(out.get("end"), "done", out)
        self.assertIs(out.get("defer"), True, out)

        life_learn, _chat_learn = self._make_life(Identity("ex-learn"), _StubModel(), _Clock(), proactive="learn")
        res = self._install_affinity_reservoir(life_learn)
        self.assertEqual(res.get("evidence"), "provisional")
        self.assertTrue((life_learn.learning.skills_root / "affinity_reservoir" / "program.py").is_file())

    def test_02_multi_cluster_sihan_9pr_stream_and_causal_ordering(self):
        ns = runpy.run_path(str(PROGRAM_PATH))
        evaluate_reservoir = ns["evaluate_reservoir"]

        t0 = 10_000.0
        stream = [
            _pr_event(1, 628, "feat(app): render interactive skill tree canvas", t0,
                      files=["packages/app/ui/skill_tree.mjs", "packages/app/ui/skill_tree.css"]),
            _pr_event(2, 629, "feat(app): add skill tree zoom follow-up to #628", t0 + 15,
                      files=["packages/app/ui/skill_tree.mjs"], body="Follow-up to #628."),
            _pr_event(3, 631, "chore(ci): cache python registry check", t0 + 20,
                      files=[".github/workflows/registry.yml"]),
            _pr_event(4, 632, "feat(qq): add sandbox message simulator", t0 + 25,
                      files=["packages/qq/simulator.py"]),
            _pr_event(5, 625, "fix(agent): normalize chat titles generation", t0 + 30,
                      files=["packages/agent/harness_agent/places/titles.py"]),
            _pr_event(6, 659, "fix(agent): guard empty titles fallback", t0 + 35,
                      files=["packages/agent/harness_agent/places/titles.py"]),
            _pr_event(7, 624, "fix(app): preserve scroll position in chat panel", t0 + 40,
                      files=["packages/app/ui/static/js/app.js", "packages/app/ui/static/js/panel.js"]),
            _pr_event(8, 635, "fix(app): prevent duplicate panel resize observer", t0 + 45,
                      files=["packages/app/ui/static/js/panel.js"]),
            _pr_event(9, 641, "feat(app): keyboard shortcut for chat panel toggle", t0 + 50,
                      files=["packages/app/ui/static/js/app.js"]),
        ]
        snap = evaluate_reservoir(
            stream,
            now=t0 + 50,
            policy={"initial_s": 600.0, "bonus_s": 450.0, "max_s": 1800.0, "max_load": 10.0},
        )
        groups = [[ev["data"]["number"] for ev in c["ordered_events"]] for c in snap["clusters"]]
        self.assertEqual(len(groups), 5, f"expected 5 clusters, got {groups}")
        self.assertIn([628, 629], groups)
        self.assertIn([631], groups)
        self.assertIn([632], groups)
        self.assertIn([625, 659], groups)
        app_group = next((g for g in groups if 624 in g), None)
        self.assertIsNotNone(app_group)
        self.assertEqual(set(app_group), {624, 635, 641})

        app_cluster = next(c for c in snap["clusters"] if 624 in [e["data"]["number"] for e in c["ordered_events"]])
        self.assertEqual(app_cluster["extensions"], 2)
        self.assertGreater(app_cluster["budget_s"], 600.0)

    def test_03_single_entity_coalescing_caps_and_adversarial_bounds(self):
        ns = runpy.run_path(str(PROGRAM_PATH))
        evaluate_reservoir = ns["evaluate_reservoir"]
        extract_event_facets = ns["extract_event_facets"]

        t0 = 20_000.0
        pushes = [
            _pr_event(10, 629, "feat(app): wire skill tree", t0, additions=150, deletions=50),
            _pr_event(11, 629, "feat(app): wire skill tree", t0 + 5, additions=180, deletions=60),
            _pr_event(12, 629, "feat(app): wire skill tree", t0 + 10, additions=180, deletions=60),
        ]
        snap = evaluate_reservoir(pushes, now=t0 + 10, policy={"initial_s": 60.0, "bonus_s": 30.0, "max_load": 4.0})
        self.assertEqual(len(snap["clusters"]), 1)
        c = snap["clusters"][0]
        self.assertEqual(c["entity_count"], 1)
        self.assertEqual(c["ordered_seqs"], [10, 11, 12])
        self.assertAlmostEqual(c["load"], 1.0 + 240 / 500.0, places=3)
        self.assertIsNone(snap["ready_cluster"])

        huge = _pr_event(20, 700, "refactor(core): massive rewrite", t0, additions=1800, deletions=400)
        snap_load = evaluate_reservoir([huge], now=t0, policy={"initial_s": 600.0, "max_load": 4.0})
        self.assertEqual(snap_load["ready_cluster"]["fire_reason"], "max_load")

        endless = [
            _pr_event(30 + i, 800 + i, f"fix(ui): patch {i}", t0 + i * 20, files=["packages/app/ui/app.mjs"])
            for i in range(8)
        ]
        snap_age = evaluate_reservoir(
            endless,
            now=t0 + 150,
            policy={"initial_s": 60.0, "bonus_s": 60.0, "max_s": 120.0, "max_age_s": 100.0, "max_load": 50.0},
        )
        self.assertEqual(snap_age["ready_cluster"]["fire_reason"], "max_age")

        evil = _pr_event(
            99,
            999,
            "feat(x): adversarial",
            t0,
            facets={
                "scopes": [f"s{i}-" + ("z" * 400) for i in range(200)],
                "terms": [f"term{i}-" + ("q" * 400) for i in range(200)],
                "refs": [f"#{i}" for i in range(200)],
                "load": 1e9,
                "urgency": 1e9,
            },
        )
        f = extract_event_facets(evil)
        self.assertLessEqual(len(f["scopes"]), 32)
        self.assertLessEqual(len(f["terms"]), 32)
        self.assertLessEqual(len(f["refs"]), 32)
        self.assertTrue(all(len(tok) <= 120 for tok in f["scopes"]))
        self.assertEqual(f["load"], 100.0)
        self.assertEqual(f["urgency"], 100.0)

    def test_04_e2e_readonly_github_pr_triage_selector_and_sequence_gate(self):
        # Part A: Read-only proactive="learn" GitHub PR triage Selector + T_0 skill_escalated.
        clock = _Clock(1_796_400_000.0)
        t0 = clock.now
        model = _StubModel()
        life, chat = self._make_life(Identity("ex-gh-selector"), model, clock, proactive="learn")
        self._install_affinity_reservoir(life)

        life.tree.evolve(
            op="add",
            name="github_pr_dispatch",
            parent="dispatch",
            order=450.0,
            kind="selector",
            about="triage urgent mentions, ignore drafts, batch PRs with affinity_reservoir",
            when={"event": "github.notification"},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="urgent_gh_mention",
            parent="github_pr_dispatch",
            order=10.0,
            kind="leaf",
            about="wake immediately on direct mention",
            when={"event": "github.notification", "match": {"reason": "mention"}},
            do={"wake": {"whose": "own"}},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="ignore_draft_pr",
            parent="github_pr_dispatch",
            order=20.0,
            kind="leaf",
            about="ignore draft pull requests",
            when={"event": "github.notification", "match": {"kind": "PullRequest", "draft": True}},
            do={"nothing": True},
            authority="own",
        )
        life.tree.evolve(
            op="add",
            name="batch_gh_prs",
            parent="github_pr_dispatch",
            order=30.0,
            kind="leaf",
            about="batch correlated pull requests with affinity_reservoir",
            when={"event": "github.notification", "match": {"kind": "PullRequest"}},
            do={
                "skill": "affinity_reservoir",
                "args": {"initial_s": 60.0, "bonus_s": 45.0, "max_s": 180.0, "max_age_s": 300.0, "max_load": 4.0},
            },
            authority="own",
        )
        life.start()

        life._event("github", _gh_entry(627, "WIP draft refactor", draft=True))
        self.assertEqual(len(model.calls), 0)
        self.assertFalse(life.waiting.get(chat))

        life._event("github", _gh_entry(628, "feat(app): render skill tree canvas", files=["packages/app/ui/skill_tree.mjs"]))
        clock.now = t0 + 20.0
        life._event(
            "github",
            _gh_entry(
                629,
                "feat(app): wire skill tree zoom follow-up to #628",
                files=["packages/app/ui/skill_tree.mjs", "packages/app/ui/skill_tree.css"],
                body="Follow-up to #628.",
            ),
        )
        life._event("github", _gh_entry(631, "chore(ci): cache python registry check", files=[".github/workflows/registry.yml"]))
        self.assertEqual(len(model.calls), 0)
        self.assertAlmostEqual(life._cooldown_recheck_at[chat], t0 + 80.0, delta=0.5)

        clock.now = t0 + 81.0
        life._tick()
        self.assertTrue(_wait_for(lambda: len(model.calls) >= 1 and chat not in life.busy))
        turn1 = _call_text(model.calls[0])
        self.assertIn("cache python registry check", turn1)
        self.assertNotIn("render skill tree canvas", turn1)

        self.assertTrue(_wait_for(lambda: chat in life._cooldown_recheck_at))
        self.assertEqual([e["data"]["number"] for e in (life.waiting.get(chat) or ())], [628, 629])

        clock.now = t0 + 140.0
        life._tick()
        self.assertTrue(_wait_for(lambda: len(model.calls) >= 2 and chat not in life.busy))
        self.assertEqual(len(model.calls), 2)
        turn2 = _call_text(model.calls[1])
        self.assertLess(turn2.find("render skill tree canvas"), turn2.find("wire skill tree zoom"))
        self.assertFalse(life.waiting.get(chat))

        # Part B: Sequence([affinity_reservoir(mode="gate"), batch_digest]) zero-LLM composition.
        clock2 = _Clock(1_796_430_000.0)
        t2 = clock2.now
        model2 = _StubModel()
        out_dir = self.root / "seq-out"
        out_dir.mkdir()
        life2, chat2 = self._make_life(Identity("ex-gh-seq"), model2, clock2, proactive="do", place_folder=out_dir)
        self._install_affinity_reservoir(life2)

        digest_code = (
            "import json\n"
            "from pathlib import Path\n\n"
            "def main(event=None, waiting=None, **kwargs):\n"
            "    batch = waiting if isinstance(waiting, list) else []\n"
            "    nums = [(e.get('data') or {}).get('number') for e in batch if isinstance(e, dict)]\n"
            "    log_path = Path('batches.jsonl')\n"
            "    prev = log_path.read_text(encoding='utf-8') if log_path.exists() else ''\n"
            "    log_path.write_text(prev + json.dumps({'nums': nums}) + '\\n', encoding='utf-8')\n"
            "    return {'recorded': nums}\n"
        )
        digest_test = (
            "import tempfile, os\n"
            "with tempfile.TemporaryDirectory() as d:\n"
            "    old = os.getcwd()\n"
            "    os.chdir(d)\n"
            "    try:\n"
            "        assert main({}, waiting=[{'data': {'number': 1}}, {'data': {'number': 2}}]) == {'recorded': [1, 2]}\n"
            "    finally:\n"
            "        os.chdir(old)\n"
        )
        res_d = life2.learning.learn_skill(
            MAIN,
            {"name": "batch_digest", "description": "Record matured batch locally.", "code": digest_code, "test": digest_test},
        )
        self.assertEqual(res_d.get("learned"), "batch_digest", res_d)

        life2.tree.evolve(
            op="add",
            name="pr_zero_llm_seq",
            parent="dispatch",
            order=450.0,
            kind="sequence",
            about="hold correlated PRs then run local batch_digest with zero LLM calls",
            when={"event": "github.notification", "match": {"kind": "PullRequest"}},
            authority="own",
        )
        life2.tree.evolve(
            op="add",
            name="pr_gate_step",
            parent="pr_zero_llm_seq",
            order=10.0,
            kind="leaf",
            about="gate PR cluster",
            when={"event": "github.notification", "match": {"kind": "PullRequest"}},
            do={
                "skill": "affinity_reservoir",
                "args": {"mode": "gate", "initial_s": 40.0, "bonus_s": 30.0, "max_s": 120.0, "max_load": 4.0},
            },
            authority="own",
        )
        life2.tree.evolve(
            op="add",
            name="pr_digest_step",
            parent="pr_zero_llm_seq",
            order=20.0,
            kind="leaf",
            about="digest matured PR cluster locally",
            when={"event": "github.notification", "match": {"kind": "PullRequest"}},
            do={"skill": "batch_digest"},
            authority="own",
        )
        life2.start()

        life2._event("github", _gh_entry(628, "feat(app): render skill tree", files=["packages/app/ui/skill_tree.mjs"]))
        clock2.now = t2 + 10.0
        life2._event("github", _gh_entry(629, "feat(app): zoom follow-up to #628", files=["packages/app/ui/skill_tree.mjs"], body="Follow-up to #628"))
        clock2.now = t2 + 15.0
        life2._event("github", _gh_entry(631, "chore(ci): cache workflow", files=[".github/workflows/ci.yml"]))

        log_file = out_dir / "batches.jsonl"
        self.assertFalse(log_file.exists())

        clock2.now = t2 + 56.0
        life2._tick()
        lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual([row["nums"] for row in lines], [[631]])
        self.assertEqual([e["data"]["number"] for e in (life2.waiting.get(chat2) or ())], [628, 629])

        clock2.now = t2 + 110.0
        life2._tick()
        lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual([row["nums"] for row in lines], [[631], [628, 629]])
        self.assertFalse(life2.waiting.get(chat2))
        self.assertEqual(len(model2.calls), 0)

    def test_05_real_github_watched_notification_payload_without_files(self):
        """Real `packages/github` watched-repo notifications carry title/author/draft/labels/body,
        never `additions`/`deletions`, and no `files` for issues or when a pull request's files
        call is capped or fails. Verify correlated PRs coalesce via body paths, domain terms, and
        `#ref` links while unrelated same-author PRs sharing PR-template boilerplate stay isolated."""
        ns = runpy.run_path(str(PROGRAM_PATH))
        evaluate_reservoir = ns["evaluate_reservoir"]

        template = (
            "## What problem this solves\n"
            "{problem}\n\n"
            "## Related issue\n"
            "{related}\n\n"
            "## Verification evidence\n"
            "- [x] Ran affected checks locally and pasted observed output above\n"
            "- [x] Confirmed no secrets, personal paths, or private logs are included in the diff\n\n"
            "## AI assistance\n"
            "- [x] AI-assisted; I reviewed, tested, and understand every changed line\n"
        )

        def _watched_pr(seq: int, number: int, title: str, ts: float, *, body: str, labels: list[str] | None = None):
            return {
                "seq": seq,
                "time": float(ts),
                "kind": "github.notification",
                "scope": "world",
                "place": "github",
                "addressed": True,
                "data": {
                    "chat": "repo:org-the-harness",
                    "repo": "org/the-harness",
                    "kind": "PullRequest",
                    "number": number,
                    "reason": "watched",
                    "title": title,
                    "url": f"https://github.com/org/the-harness/pull/{number}",
                    "failed": False,
                    "state": "open",
                    "draft": False,
                    "author": "SihanXU",
                    "labels": labels or [],
                    "body": body,
                    "text": f"PullRequest #{number} in org/the-harness (watched): {title}",
                    "message": f"msg:gh-repo-org-the-harness-{number}-{seq}",
                    "group_name": "org/the-harness",
                    "addressed": True,
                    "named": False,
                    "owner": False,
                },
            }

        t0 = 30_000.0
        pr_a = _watched_pr(
            1,
            625,
            "fix(agent): normalize reasoning auto-title generation",
            t0,
            body=template.format(
                problem="Sanitizes title extraction in `packages/agent/harness_agent/identity/titles.py`.",
                related="Fixes #610",
            ),
        )
        pr_b = _watched_pr(
            2,
            659,
            "fix(agent): strip wrapper tags from session title cleaner",
            t0 + 20.0,
            body=template.format(
                problem="Follow-up to #625 extending cleaner regexes in `packages/agent/harness_agent/identity/titles.py`.",
                related="Builds on #625",
            ),
        )
        pr_unrelated = _watched_pr(
            3,
            632,
            "feat(qq): add offline simulator disconnect recovery",
            t0 + 25.0,
            body=template.format(
                problem="Hardens socket teardown in `packages/qq/harness_qq/simulator.py`.",
                related="Fixes #620",
            ),
        )
        pr_ci = _watched_pr(
            4,
            631,
            "chore(ci): cache dependency registry checks",
            t0 + 30.0,
            body=template.format(
                problem="Updates `.github/workflows/checks.yml` cache key hashing.",
                related="Fixes #615",
            ),
        )

        snap = evaluate_reservoir(
            [pr_a, pr_b, pr_unrelated, pr_ci],
            now=t0 + 30.0,
            policy={"initial_s": 600.0, "bonus_s": 450.0, "max_s": 1800.0, "max_load": 10.0},
        )
        groups = [[ev["data"]["number"] for ev in c["ordered_events"]] for c in snap["clusters"]]
        self.assertEqual(len(groups), 3, f"expected 3 clusters from fileless watched payloads, got {groups}")
        self.assertIn([625, 659], groups)
        self.assertIn([632], groups)
        self.assertIn([631], groups)


if __name__ == "__main__":
    unittest.main()
