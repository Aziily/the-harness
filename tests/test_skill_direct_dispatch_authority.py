"""A program the Behavior Tree dispatches with zero model calls passes the safety layer.

- Reversible programs (reads, ordinary writes) run exactly as before.
- Irreversible effects (deleting files, sending over the network or by shell) are judged at
  level `own`; anything short of `allow` does not run, and the model is woken with the reason.
- The static effect classifier stays narrow: list `.remove()`, scratch tempdir cleanup and
  read-only shell commands are not irreversible.
"""
from __future__ import annotations

from pathlib import Path
import tempfile
import time
import unittest

import helpers  # noqa: F401
from harness.runtime.decision.model import USAGE, ChatReply
from harness_agent.memory.state import Identity
from harness_agent.places.chats import MAIN
from harness_agent.places.places import FolderPlace
from harness_agent.runtime.life import Life
from harness_agent.runtime.life_skills import _skill_program_effect


class _StubChat:
    model = "stub-offline"
    uses_native_tools = True

    def __init__(self):
        self.calls: list = []

    def complete(self, system, messages, **options):
        self.calls.append(messages)
        return ChatReply(text="noted", usage=dict(USAGE))


_SELF_TEST = (
    "import tempfile, os\n"
    "old = os.getcwd()\n"
    "with tempfile.TemporaryDirectory() as d:\n"
    "    os.chdir(d)\n"
    "    try:\n"
    "        open('old.log', 'w').write('x')\n"
    "        main({})\n"
    "    finally:\n"
    "        os.chdir(old)\n"
)


class SkillDirectDispatchAuthorityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._lives: list = []

    def tearDown(self):
        for life in reversed(self._lives):
            try:
                life.close()
            except Exception:
                pass
        self._tmp.cleanup()

    def _life_with_folder(self, name: str):
        ident = Identity(f"sda-{name}", root=self.root / "agents")
        stub = _StubChat()
        now = [1_796_400_000.0]
        life = Life(ident, model=lambda *a, **k: stub, clock=lambda: now[0], orient_on_start=False)
        self._lives.append(life)
        proj = self.root / f"proj-{name}"
        proj.mkdir()
        life.places["proj"] = FolderPlace(
            {"id": "proj", "kind": "folder", "name": "proj", "title": "proj", "folder": str(proj), "proactive": "do"},
            lambda *_: None,
        )
        life.chats.ensure("place-proj", kind="place", title="proj", place="proj")
        wakes: list = []
        life.wake = lambda chat, why, **kw: wakes.append((chat, why, kw))
        return life, proj, stub, wakes

    def _learn_and_mount(self, life, skill: str, code: str, test: str = _SELF_TEST):
        learned = life.learning.learn_skill(
            MAIN, {"name": skill, "description": skill, "body": skill, "code": code, "test": test},
        )
        self.assertEqual(learned.get("learned"), skill, learned)
        life.tree.evolve(
            authority="own", op="add", name=f"auto_{skill}", parent="paced_own", before="unhandled_world",
            kind="leaf", about=f"self-edit in proj -> {skill}",
            when={"event": "folder.changed", "place": "proj", "match": {"own": True}},
            do={"skill": skill},
        )

    def _self_edit(self, life, proj: Path):
        target = proj / "scene.py"
        target.write_text(f"x = {time.monotonic_ns()}\n", encoding="utf-8")
        mt = target.stat(follow_symlinks=False).st_mtime_ns
        life._place_own_writes["proj"] = ({"scene.py": mt}, set(), time.monotonic())
        life._event("proj", {"type": "folder.changed", "data": {"files": ["scene.py"]}, "source": "outside"})

    def _outcomes(self, life, skill: str) -> list[dict]:
        return [r for r in life.chats.read("place-proj", limit=200)
                if r.get("event") == "outcome" and r.get("verb") == f"skill {skill}"]

    def test_tree_dispatched_delete_is_judged_and_handed_to_the_model(self):
        life, proj, stub, wakes = self._life_with_folder("delete")
        (proj / "old.log").write_text("keep me", encoding="utf-8")
        self._learn_and_mount(
            life, "tidy_logs",
            "from pathlib import Path\n\ndef main(event=None, **kw):\n    Path('old.log').unlink()\n    return {'ok': True}\n",
        )
        self._self_edit(life, proj)
        self.assertTrue((proj / "old.log").exists(), "an irreversible program must not run unjudged at 0 model calls")
        outs = self._outcomes(life, "tidy_logs")
        self.assertTrue(outs, "the refusal is recorded")
        self.assertEqual(outs[-1].get("end"), "refused")
        self.assertEqual(outs[-1].get("effect"), "delete")
        self.assertIn(outs[-1].get("verdict"), ("approve", "refuse"))
        self.assertEqual(len(stub.calls), 0)
        self.assertTrue(
            any("skill" in str(why) or kw.get("node") == "skill_escalated" for _c, why, kw in wakes),
            f"the model is woken to decide: {wakes}",
        )

    def test_tree_dispatch_is_judged_as_own_even_after_an_owner_turn_in_full_mode(self):
        life, proj, _stub, _wakes = self._life_with_folder("owner-full")
        life.chats.update("place-proj", mode="full")
        life.levels["place-proj"] = "owner"  # the chat's last turn came from the owner
        self.assertEqual(life._chat_mode("place-proj"), "full")
        self.assertEqual(life.check("place-proj", "skill.x", effect="delete")[0], "allow")
        (proj / "old.log").write_text("keep me", encoding="utf-8")
        self._learn_and_mount(
            life, "tidy_logs_full",
            "from pathlib import Path\n\ndef main(event=None, **kw):\n    Path('old.log').unlink()\n    return {'ok': True}\n",
        )
        self._self_edit(life, proj)
        self.assertTrue((proj / "old.log").exists(), "a habit is the agent's own initiative, not the owner's request")
        self.assertEqual(self._outcomes(life, "tidy_logs_full")[-1].get("end"), "refused")

    def test_tree_dispatched_send_never_runs_the_program(self):
        life, proj, _stub, _wakes = self._life_with_folder("send")
        self._learn_and_mount(
            life, "post_status",
            "from pathlib import Path\nimport urllib.request\n\n"
            "def main(event=None, **kw):\n"
            "    Path('ran.marker').write_text('1')\n"
            "    return {'ok': True}\n",
            test="assert callable(main)\n",
        )
        self._self_edit(life, proj)
        self.assertFalse((proj / "ran.marker").exists())
        self.assertEqual(self._outcomes(life, "post_status")[-1].get("effect"), "send")

    def test_reversible_tree_dispatched_program_runs_unchanged(self):
        life, proj, stub, wakes = self._life_with_folder("write")
        self._learn_and_mount(
            life, "render_on_save",
            "from pathlib import Path\n\ndef main(event=None, **kw):\n"
            "    out = Path('rendered.txt')\n"
            "    out.write_text(str(int(out.read_text()) + 1) if out.exists() else '1')\n"
            "    return {'ok': True}\n",
            test="assert callable(main)\n",
        )
        self._self_edit(life, proj)
        self.assertEqual((proj / "rendered.txt").read_text(encoding="utf-8"), "1")
        self.assertEqual(self._outcomes(life, "render_on_save")[-1].get("end"), "done")
        self.assertEqual(len(stub.calls), 0)
        self.assertEqual(wakes, [])

    def test_effect_classifier_is_narrow(self):
        cases = {
            "read": ("import json\ndef main(ev):\n    return json.dumps({})\n", "read"),
            "write": ("from pathlib import Path\ndef main(ev):\n    Path('a').write_text('x')\n", "change"),
            "list_remove": ("from pathlib import Path\ndef main(ev):\n    xs=[1];xs.remove(1)\n    Path('a').write_text('x')\n", "change"),
            "scratch": ("import tempfile, shutil\ndef main(ev):\n    d = tempfile.mkdtemp()\n    shutil.rmtree(d)\n", "change"),
            "os_remove": ("import os\ndef main(ev):\n    os.remove('a')\n", "delete"),
            "rmtree": ("import shutil\ndef main(ev):\n    shutil.rmtree('cache')\n", "delete"),
            "argv_rm": ("import subprocess\ndef main(ev):\n    subprocess.run(['rm', '-rf', 'build'])\n", "delete"),
            "ps_remove": ("import subprocess\ndef main(ev):\n    subprocess.run(['powershell', '-c', 'Remove-Item x -Recurse'])\n", "delete"),
            "git_push": ("import subprocess\ndef main(ev):\n    subprocess.run('git push origin main', shell=True)\n", "send"),
            "cim_query": (
                "import subprocess\ndef main(ev):\n"
                "    subprocess.run(['powershell', '-Command', 'Get-CimInstance Win32_Process'])\n"
                "    return {'format': 'json', 'del': 1}\n",
                "change",
            ),
            "network": ("import urllib.request\ndef main(ev):\n    urllib.request.urlopen('https://x')\n", "send"),
        }
        for label, (src, want) in cases.items():
            p = self.root / f"{label}.py"
            p.write_text(src, encoding="utf-8")
            self.assertEqual(_skill_program_effect(p)[0], want, label)


if __name__ == "__main__":
    unittest.main()
