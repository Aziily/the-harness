"""The conversation controls every frontend draws from: the reply while it is written, the
queue of the owner's messages (edit, remove, clear, send now, hold and resume), stopping the
turn in progress, and the list of chats (rename, pin, archive, delete, search). Through the
host's /api/agent routes, harness.sdk.Agent and harness agent, on one life."""
import json
import threading
import time
from unittest import mock

import helpers  # noqa: F401  (source paths)

from harness.core.http import Preempted
from harness.problems import Problem
from harness.runtime.decision.model import USAGE, ChatReply

from test_agent_frontends import Base, run
from test_agent_life import wait_for


class Streaming:
    """A model that writes each scripted answer a few characters at a time and can be cut
    off, as ChatModel does when it streams. `gate`: writing waits there until it is set."""

    model = "scripted"
    streams_text = True

    def __init__(self, replies, gate=None):
        self.replies = [reply if isinstance(reply, str) else json.dumps(reply) for reply in replies]
        self.calls, self.cut, self.gate = 0, 0, gate

    def complete(self, system, messages, on_text=None, *, cancellation=None):
        text = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        half = len(text) // 2
        for start in range(0, len(text), 5):
            if self.gate is not None and start >= half:
                while not self.gate.is_set():
                    if cancellation.event.wait(0.01):
                        self.cut += 1
                        raise Preempted()
            if on_text is not None:
                on_text("text", text[start:start + 5])
        return ChatReply(text=text, usage=dict(USAGE))


class Tasks:
    """A task that runs until it is cancelled."""

    def __init__(self):
        self.cancelled = threading.Event()
        self.submitted = threading.Event()

    def submit(self, goal, *, library=None):
        self.submitted.set()
        return "run-1"

    def observe(self, run, after=-1):
        self.cancelled.wait(20)
        return {"run": run, "after": 3, "status": "ended", "answer": "", "summary": {"status": "cancelled"}}

    def cancel(self, run):
        self.cancelled.set()


class ControlTests(Base):
    def life(self, model, tasks=None):
        from harness_agent.runtime.life import Life
        from harness_agent.memory.state import Identity
        from test_agent_frontends import FakeHost

        life = Life(Identity("default"), model=lambda: model, tasks=lambda row: tasks or Tasks())
        life.start()
        self.lives.append(life)
        self.host = FakeHost(life)
        mock.patch("harness_agent.frontends.connect", lambda: self.host).start()
        return life

    def events(self, life, *names):
        return [row for row in life.chats.read("main") if row["event"] in names]

    def test_the_reply_is_shown_while_it_is_written_and_then_is_the_record(self):
        from harness.sdk import Agent

        gate = threading.Event()
        life = self.life(Streaming(["The tide comes in at seven tonight."], gate))
        sent = Agent().say("when is the tide?", wait=False)
        live = wait_for(lambda: (Agent().chat()["live"] or {}).get("text") and Agent().chat()["live"])
        # Half written: the text so far, of the message that is running, and no reply record yet.
        self.assertEqual(live["job"], sent["queued"])
        self.assertTrue("The tide comes in at seven tonight.".startswith(live["text"]))
        self.assertLess(len(live["text"]), len("The tide comes in at seven tonight."))
        self.assertEqual(self.events(life, "reply"), [])
        gate.set()
        done = wait_for(lambda: Agent().chat()["live"] is None and Agent().chat())
        self.assertEqual([row["text"] for row in done["records"] if row["event"] == "reply"],
                         ["The tide comes in at seven tonight."])

    def test_an_action_that_is_no_reply_shows_no_text(self):
        from harness_agent.runtime.session import reply_so_far

        self.assertIsNone(reply_so_far("<py"))
        self.assertIsNone(reply_so_far("<python>\nprint(1)\n</python>"))
        self.assertIsNone(reply_so_far("<done>quiet</done>"))
        self.assertEqual(reply_so_far("Hello 你好 😀"), "Hello 你好 😀")

    def test_queued_messages_are_edited_removed_and_sent_now_and_a_stop_can_hold_them(self):
        from harness.sdk import Agent
        from harness_agent.runtime.life import Life
        from harness_agent.memory.state import Identity

        gate = threading.Event()
        model = Streaming(["a long enough answer to be stopped in"], gate)
        life = self.life(model)
        agent = Agent()
        ids = [agent.say(text, wait=False)["queued"] for text in ("one", "two", "three", "four")]
        wait_for(lambda: (agent.queue()["running"] or {}).get("text") == "one")
        queue = agent.queue()
        self.assertEqual((queue["running"]["id"], [row["text"] for row in queue["queued"]], queue["held"]),
                         (ids[0], ["two", "three", "four"], False))
        self.assertEqual([row["text"] for row in agent.queue_edit(ids[1], "two, corrected")["queued"]],
                         ["two, corrected", "three", "four"])
        self.assertEqual([row["id"] for row in agent.queue_remove(ids[2])["queued"]], [ids[1], ids[3]])
        # The one that runs is no longer changed.
        with self.assertRaises(Problem) as refused:
            agent.queue_edit(ids[0], "too late")
        self.assertEqual(refused.exception.code, "started")
        # Stop and hold, while the model writes: the turn ends as interrupted, the others stay.
        wait_for(lambda: (agent.chat()["live"] or {}).get("text"))
        self.assertEqual(agent.stop(hold=True), {"stopped": True, "queued": 2, "held": True})
        wait_for(lambda: agent.queue()["running"] is None)
        time.sleep(0.3)
        self.assertEqual(([row["text"] for row in agent.queue()["queued"]], agent.queue()["held"]),
                         (["two, corrected", "four"], True))
        self.assertEqual(model.cut, 1)
        stopped = self.events(life, "interrupted")
        self.assertEqual((len(stopped), stopped[0]["job"]), (1, ids[0]))
        # What it had written of the reply stays in the record.
        self.assertTrue(stopped[0]["text"] and "a long enough answer to be stopped in".startswith(stopped[0]["text"]))
        self.assertEqual(self.events(life, "reply"), [])
        # Held and in order after the host restarts.
        life.close()
        self.lives.remove(life)
        again = Life(Identity("default"), model=lambda: model, tasks=lambda row: Tasks())
        again.start()
        self.lives.append(again)
        self.host.life = again
        self.host.server.background["agent"].life = lambda name: again
        time.sleep(0.3)
        self.assertEqual(([row["text"] for row in agent.queue()["queued"]], agent.queue()["held"]),
                         (["two, corrected", "four"], True))
        # Send the last one now: it goes first, and the queue is no longer held.
        gate.set()
        agent.send_now(ids[3])
        wait_for(lambda: len(self.events(again, "reply")) == 2)
        self.assertEqual([row["text"] for row in self.events(again, "user")], ["one", "four", "two, corrected"])
        wait_for(lambda: agent.queue()["running"] is None)   # the turn's own bookkeeping is over
        self.assertEqual(agent.queue(), {"chat": "main", "held": False, "running": None, "queued": []})
        self.assertEqual(agent.stop(), {"stopped": False, "queued": 0, "held": False})

    def _pending_publish(self, next_reply="Stopped."):
        model = Streaming(["<python>\nprint(life.publish())\n</python>", next_reply])
        life = self.life(model)
        answers = []

        def publish(chat, req):
            result = life._session_approval(chat, None)({"kind": "sending", "description": "publish a report"})
            answers.append(result[0])
            return {"published": result[0]}
        life.hooks["action:publish"] = publish
        life.say("main", "publish the report")
        row = wait_for(lambda: life.approvals.pending())[0]
        return life, answers, row["id"]

    def test_stopping_a_turn_while_waiting_for_approval_cancels_the_approval(self):
        life, answers, _ = self._pending_publish()
        self.assertTrue(life.stop("main")["stopped"])
        wait_for(lambda: answers, seconds=8)
        self.assertEqual(answers, [False])
        self.assertEqual(life.approvals.pending(), [])
        self.assertTrue(any(row.get("state") == "cancelled" for row in self.events(life, "approval")))

    def test_late_session_approval_cannot_authorize_a_stopped_turn(self):
        life, answers, request_id = self._pending_publish()
        self.assertTrue(life.stop("main")["stopped"])
        result = life.approvals.answer(request_id, True, scope="session")
        self.assertEqual(result["state"], "cancelled")
        self.assertTrue(result["handled_elsewhere"])
        self.assertFalse(life.approvals._session_allowed)
        wait_for(lambda: answers, seconds=8)
        self.assertEqual(answers, [False])

    def test_send_now_while_waiting_for_approval_cancels_previous_turn_approval(self):
        life, answers, _ = self._pending_publish("Revised.")
        second = life.say("main", "revise only", client_id="revision-1")
        life.queue_change("main", "send_now", id=second["queued"])
        wait_for(lambda: any(row.get("client_id") == "revision-1" for row in self.events(life, "user")), seconds=8)
        wait_for(lambda: self.events(life, "reply"), seconds=8)
        wait_for(lambda: answers, seconds=8)
        self.assertEqual(answers, [False])
        self.assertEqual(life.approvals.pending(), [])
        self.assertTrue(any(row.get("state") == "cancelled" for row in self.events(life, "approval")))

    def test_stopping_cancels_the_running_program_and_the_next_message_starts(self):
        from pathlib import Path
        from harness.sdk import Agent

        started = Path(self.folder.name) / "started.flag"
        prog = (
            "<python>\n"
            f"from pathlib import Path; import time\n"
            f"Path({str(started)!r}).write_text('1')\n"
            "time.sleep(15)\n"
            "</python>"
        )
        life = self.life(Streaming([prog, "ok"]))
        agent = Agent()
        agent.say("sort my photos", wait=False)
        wait_for(lambda: started.exists(), seconds=15.0)
        agent.say("and then say ok", wait=False)
        self.assertEqual(agent.stop()["stopped"], True)
        wait_for(lambda: self.events(life, "reply"), seconds=15.0)
        order = [row["event"] for row in self.events(life, "user", "interrupted", "reply")]
        self.assertEqual(order, ["user", "interrupted", "user", "reply"])

    def test_a_file_goes_with_a_message_and_an_image_is_sent_as_an_image(self):
        import base64

        from harness.sdk import Agent

        seen = []

        class Reads(Streaming):
            def complete(self, system, messages, on_text=None, *, cancellation=None):
                seen.append(messages)
                return super().complete(system, messages, on_text, cancellation=cancellation)

        life = self.life(Reads(["a red square and some notes"]))
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n-not-a-real-picture").decode()
        picture = self.host.post("/api/agent/attach", {"identity": "default", "chat": "main", "name": "square.png",
                                                       "type": "image/png", "data": png})
        notes = self.host.post("/api/agent/attach", {"identity": "default", "chat": "main", "name": "notes.txt",
                                                     "type": "text/plain", "data": base64.b64encode(b"hello").decode()})
        self.assertEqual((picture["name"], picture["size"]), ("square.png", 27))
        self.assertTrue({"id", "name", "size", "type"}.issubset(set(picture)))
        self.host.post("/api/agent/say", {"identity": "default", "chat": "main", "text": "what is in these?",
                                          "files": [picture["id"], notes["id"]]})
        wait_for(lambda: self.events(life, "reply"))
        user = self.events(life, "user")[0]
        self.assertEqual([(row["name"], row["size"]) for row in user["files"]], [("square.png", 27), ("notes.txt", 5)])
        parts = [part for msg in seen[0] if isinstance(msg.get("content"), list) for part in msg["content"]]
        self.assertTrue(any(p.get("type") == "input_image" and p["image_url"].startswith("data:image/png;base64,") for p in parts))
        self.assertTrue(any(p.get("type") == "input_text" and "notes.txt" in p.get("text", "") for p in parts))
        # What is kept of the conversation names the files; it does not hold their bytes in chat storage.
        self.assertNotIn(png, json.dumps(life.chats.read("main", limit=None)))
        self.assertNotIn(png.encode("ascii"), life.chats.db_path.read_bytes())
        for body, code in (({"files": ["f-nothing"]}, "no_attachment"),):
            with self.assertRaises(Problem) as refused:
                self.host.post("/api/agent/say", {"identity": "default", "chat": "main", "text": "x", **body})
            self.assertEqual(refused.exception.code, code)
        with self.assertRaises(Problem) as broken:
            self.host.post("/api/agent/attach", {"identity": "default", "chat": "main", "name": "x", "data": "%%%"})
        self.assertEqual(broken.exception.code, "attachment_data")
        self.assertEqual(Agent().say("and this?", wait=False, files=[])["chat"], "main")

    def test_a_turn_that_fails_says_what_to_do_and_a_reply_keeps_what_was_thought(self):
        from harness.sdk import Agent

        class Thinks(Streaming):
            def complete(self, system, messages, on_text=None, *, cancellation=None):
                if self.calls == 0:
                    self.calls += 1
                    raise Problem("the provider refused the key", "check the key in Settings > Model", code="key_refused",
                                  log="logs/host.log")
                on_text("reasoning", "They want the time; ")
                on_text("reasoning", "it is noon.")
                return super().complete(system, messages, on_text, cancellation=cancellation)

        life = self.life(Thinks(["unused", "Noon."]))
        Agent().say("what time is it?", wait=False)
        failed = wait_for(lambda: self.events(life, "error"))[0]
        self.assertEqual({key: failed[key] for key in ("error", "fix", "code", "log")},
                         {"error": "the provider refused the key", "fix": "check the key in Settings > Model",
                          "code": "key_refused", "log": "logs/host.log"})
        self.assertEqual(Agent().say("and now?")["answer"], "Noon.")
        self.assertEqual(self.events(life, "reply")[0]["reasoning"], "They want the time; it is noon.")

    def test_a_failed_model_call_is_explained_as_the_first_run_explains_it(self):
        from harness.sdk import Agent

        class Refuses(Streaming):
            def complete(self, system, messages, on_text=None, *, cancellation=None):
                raise RuntimeError("Provider HTTP 401: invalid api key")

        life = self.life(Refuses([]))
        entry = {"id": "e1", "provider": "openrouter", "model": "some/model", "base_url": None}
        with mock.patch("harness.model_list.select", return_value=entry):
            Agent().say("hello", wait=False)
            failed = wait_for(lambda: self.events(life, "error"))[0]
        self.assertEqual((failed["error"], failed["code"]), ("OpenRouter refused the key", "key_refused"))
        self.assertIn("check that the key is complete", failed["fix"])

    def test_a_chat_is_compacted_on_request_and_says_how_full_it_is(self):
        from harness.runtime.decision.model import USAGE, ChatReply
        from harness.sdk import Agent
        from harness_agent.cli import main

        class Counts(Streaming):
            def complete(self, system, messages, on_text=None, *, cancellation=None):
                self.asked = (system, messages)
                reply = super().complete(system, messages, on_text, cancellation=cancellation)
                return ChatReply(text=reply.text, usage={**USAGE, "input_tokens": 1200, "output_tokens": 30,
                                                         "context_window": 200000})

        model = Counts(["one", "two", "three", "They talked about ferries; the owner prefers mornings."])
        life = self.life(model)
        agent = Agent()
        self.assertEqual(agent.compact()["compacted"], False)   # nothing said yet
        for text in ("the ferry", "the morning one", "and the price"):
            agent.say(text)
        context = agent.context()
        self.assertEqual((context["input_tokens"], context["output_tokens"], context["window"],
                          context["summarized"]), (1200, 30, 200000, False))
        self.assertGreaterEqual(context["messages"], 6)
        done = agent.compact(instructions="keep what the owner prefers")
        self.assertEqual((done["compacted"], done["summary"]),
                         (True, "They talked about ferries; the owner prefers mornings."))
        self.assertGreaterEqual(done["messages"], 4)
        self.assertIn("keep what the owner prefers", model.asked[0])
        after = agent.context()
        self.assertEqual((after["messages"], after["summarized"]), (2, True))
        compacted = self.events(life, "compacted")
        self.assertEqual(compacted[0]["instructions"], "keep what the owner prefers")
        self.assertEqual(self.host.get("/api/agent/chat?identity=default&chat=main")["context"]["summarized"], True)
        status, out, _ = run(main, "compact")
        self.assertEqual((status, out.strip()), (0, "nothing to compact yet"))

    def test_a_chat_is_opened_on_a_project_and_works_there_or_in_an_isolated_copy(self):
        import subprocess
        from pathlib import Path

        from harness.sdk import Agent
        from harness_agent.cli import main

        given = []
        life = self.life(Streaming(["ok"]))
        life.runner_factory = lambda chat_id, row, meta, run_dir, **kw: (given.append(row) or (None, None, None))
        project = Path(self.folder.name) / "work" / "my project"
        project.mkdir(parents=True)
        (project / "notes.txt").write_text("first\n", encoding="utf-8")
        agent = Agent()
        # opened on a folder, as a session of Claude Code is: the folder becomes a place once
        chat = agent.new_chat("fix the notes", folder=project)
        row = next(item for item in agent.chats() if item["chat"] == chat)
        place = row["place"]
        self.assertEqual((place, row["isolation"], row["folder"]), ("my-project", None, None))
        self.assertEqual(agent.new_chat("more", folder=project) != chat, True)
        self.assertEqual([p.id for p in life.places.values() if p.kind == "folder"], ["my-project"])
        described = next(p.describe() for p in life.places.values() if p.id == place)
        self.assertEqual((described["folder"], described["git"]), (str(project.resolve()), False))
        # its work is done there, and it is told so
        self.assertEqual(life._chat_folder(chat), project.resolve())
        self.assertIn("opened this chat on the place my-project", life.notes(chat))
        # an isolated copy needs a repository; with one, the chat works in a worktree on its own branch
        with self.assertRaises(Problem) as refused:
            agent.chat_place(chat, place=place, worktree=True)
        self.assertEqual(refused.exception.code, "no_repository")
        for words in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "first"]):
            subprocess.run(["git", "-C", str(project), *words], check=True, capture_output=True)
        rows = agent.chat_place(chat, place=place, worktree=True)
        row = next(item for item in rows if item["chat"] == chat)
        copy = Path(row["folder"])
        self.assertEqual((row["isolation"], row["branch"], (copy / "notes.txt").read_text(encoding="utf-8")),
                         ("worktree", f"harness/{chat}", "first\n"))
        self.assertNotEqual(copy.resolve(), project.resolve())
        self.assertEqual(life._chat_folder(chat), copy.resolve())
        self.assertIn("isolated copy", life.notes(chat))
        # nowhere in particular again; only a chat the owner started has a place of its own
        row = next(item for item in agent.chat_place(chat) if item["chat"] == chat)
        self.assertEqual((row["place"], row["isolation"], row["folder"]), (None, None, None))
        with self.assertRaises(Problem) as refused:
            agent.chat_place("main", place=place)
        self.assertEqual(refused.exception.code, "chat_kind")
        with self.assertRaises(Problem) as refused:
            agent.chat_place(chat, place="nowhere")
        self.assertEqual(refused.exception.code, "no_place")
        # the same from the command line
        status, out, _ = run(main, "chats", "new", "from a terminal", "--in", str(project), "--worktree")
        self.assertEqual(status, 0)
        self.assertIn("in my-project (an isolated copy)", out)
        made = out.split()[2]
        status, out, _ = run(main, "chats", "place", made)
        self.assertEqual((status, out.strip()), (0, f"{made} works nowhere in particular: it decides per task"))
        # deleting a chat takes its copy with it when nothing in it is uncommitted
        other = agent.new_chat("throwaway", place=place, worktree=True)
        folder = Path(next(item for item in agent.chats() if item["chat"] == other)["folder"])
        self.assertTrue(folder.is_dir())
        agent.delete_chat(other)
        self.assertFalse(folder.exists())

    def test_chats_are_renamed_pinned_archived_searched_and_deleted(self):
        from harness.sdk import Agent
        from harness_agent.cli import main

        life = self.life(Streaming(["The ferry leaves at nine."]))
        agent = Agent()
        agent.say("when does the ferry leave?")
        notes, trip = agent.new_chat("notes"), agent.new_chat("trip")
        agent.rename_chat(trip, "Trip to the island")
        rows = agent.pin_chat(notes)
        self.assertEqual([(row["chat"], row["pinned"]) for row in rows][:2], [("main", False), (notes, True)])
        self.assertEqual([row["chat"] for row in agent.chats(q="ISLAND")], [trip])
        found = agent.chats(q="ferry")
        self.assertEqual((found[0]["chat"], "ferry" in found[0]["match"]), ("main", True))
        agent.archive_chat(trip)
        self.assertNotIn(trip, [row["chat"] for row in agent.chats()])
        self.assertEqual([row["chat"] for row in agent.chats(archived=True)], [trip])
        for refused in (lambda: agent.archive_chat("main"), lambda: agent.delete_chat("main")):
            with self.assertRaises(Problem) as error:
                refused()
            self.assertEqual(error.exception.code, "main_chat")
        agent.delete_chat(trip)
        self.assertEqual(agent.chats(archived=True), [])
        # The same from the command line.
        status, out, _ = run(main, "chats", "rename", notes, "Field notes")
        self.assertEqual((status, out.strip()), (0, f"{notes} is now Field notes"))
        status, out, _ = run(main, "chats")
        self.assertIn("Field notes", out)
        self.assertIn("pinned", out)
        status, out, _ = run(main, "queue")
        self.assertIn("nothing waits and nothing runs", out)
        status, out, _ = run(main, "stop")
        self.assertEqual((status, out.strip()), (0, "nothing was running"))
        self.assertFalse(life.chats.folder(trip).exists())
