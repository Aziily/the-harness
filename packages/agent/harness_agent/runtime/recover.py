"""Self-healing and agent-assisted recovery for the resident agent background service.

Layer 1 (deterministic, zero-LLM):
  - Quarantines corrupt JSON runtime state files to `<file>.corrupt.<ts>` (preserving
    data for inspection) and removes stale `tree/.git/index.lock` files left behind by
    crashes or interrupted updates.
  - Re-attempts starting the agent background service in-process via
    `server.restart_background("agent")`.

Layer 3 (agent-assisted, Life-free):
  - When deterministic recovery still leaves the agent's life down and a model is
    configured, runs a bounded standalone diagnosis/repair turn using `TaskHost` (or
    `ChatModel`) with the live `problems` and `host.log` tail, then retries starting
    the background service to verify whether the fix succeeded.
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import time

from harness.sdk import atomic_read_text, data
from harness_agent.memory import state

# Recoverable runtime state files whose corruption can safely be quarantined and rebuilt.
# Persistent user content (SOUL.md, USER.md, memory/, sessions/, identity.json) is never touched here.
RECOVERABLE_JSON_FILES = (
    "life-state.json",
    "life.json",
    "intentions.json",
    "norms.json",
    "tree-stats.json",
    "tree-dynamics.json",
    "novelty-state.json",
    "world-state.json",
    "places.json",
    "calendar.json",
    "approvals.json",
    "notifications.json",
)


def _quarantine(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    target = path.with_name(f"{path.name}.corrupt.{stamp}")
    n = 1
    while target.exists():
        n += 1
        target = path.with_name(f"{path.name}.corrupt.{stamp}.{n}")
    shutil.move(str(path), str(target))
    return target


def heal_identity(directory: Path) -> list[str]:
    """Deterministically quarantine corrupt runtime state files or stale git locks in
    one identity folder. Returns human-readable descriptions of actions taken."""
    actions: list[str] = []
    if not directory.is_dir():
        return actions

    for name in RECOVERABLE_JSON_FILES:
        path = directory / name
        if not path.is_file():
            continue
        try:
            json.loads(atomic_read_text(path))
        except (OSError, ValueError):
            try:
                moved = _quarantine(path)
                actions.append(f"quarantined corrupt {name} -> {moved.name}")
            except OSError:
                continue

    index_lock = directory / "tree" / ".git" / "index.lock"
    if index_lock.is_file():
        try:
            index_lock.unlink()
            actions.append("removed stale tree/.git/index.lock")
        except OSError:
            pass

    manifest = directory / "tree" / "manifest.json"
    if manifest.is_file():
        try:
            json.loads(atomic_read_text(manifest))
        except (OSError, ValueError):
            try:
                moved = _quarantine(directory / "tree")
                actions.append(f"quarantined corrupt tree/ -> {moved.name}")
            except OSError:
                pass

    return actions


def log_tail(max_lines: int = 80, log_dir: Path | None = None) -> str:
    """Return the last `max_lines` of `DATA/logs/host.log` (empty string if absent)."""
    folder = log_dir if log_dir is not None else data() / "logs"
    path = folder / "host.log"
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-max(1, int(max_lines)):])


def _target_identity_id(requested: str | None) -> str | None:
    if requested:
        return str(requested)
    found = state.current()
    if found:
        return found
    all_ids = state.identities()
    return all_ids[0] if all_ids else None


def _is_recovered(server, target_id: str | None) -> tuple[bool, dict[str, str]]:
    service = (getattr(server, "background", None) or {}).get("agent")
    if service is None:
        return False, {}
    errors = dict(getattr(service, "errors", None) or {})
    if target_id is None:
        return True, errors
    try:
        life = service.life(target_id)
        return bool(life and life.alive), dict(getattr(service, "errors", None) or {})
    except Exception as error:
        errors[target_id] = f"{type(error).__name__}: {error}"
        return False, errors


def _recovery_prompt(identity_id: str | None, problems: dict, identity_errors: dict,
                     healed: list[str], tail: str, agents_dir: Path) -> str:
    parts = [
        "The Harness session host failed to start the resident agent's background life.",
        f"Agents directory: {agents_dir}",
        f"Target identity: {identity_id or '(none)'}",
        f"Host problems: {json.dumps(problems, ensure_ascii=False)}",
        f"Identity startup errors: {json.dumps(identity_errors, ensure_ascii=False)}",
    ]
    if healed:
        parts.append(f"Deterministic repairs already attempted: {json.dumps(healed, ensure_ascii=False)}")
    if tail:
        parts.append(f"Recent host.log tail:\n```\n{tail}\n```")
    parts.append(
        "Diagnose the root cause concisely. If you have workspace tools and can apply a safe, "
        "non-destructive fix inside the agents directory (always back up any file before modifying; "
        "never delete memory/ or sessions/ or credentials), apply it now. Then state the root cause "
        "and what was fixed or what the user needs to do, in 2-4 plain sentences."
    )
    return "\n\n".join(parts)


def _agent_diagnose(server, *, identity_id: str | None, problems: dict, identity_errors: dict,
                    healed: list[str], tail: str) -> str:
    """Run a single bounded Life-free diagnosis/repair turn using the configured model."""
    from harness_agent.cli import model_config

    agents_dir = state.agents_root()
    model_entry = None
    if identity_id:
        try:
            model_entry = state.Identity(identity_id, create=False).model_entry()
        except Exception:
            model_entry = None
    try:
        cfg = model_config(model_entry)
    except Exception as error:
        return f"No language model is configured for self-diagnosis ({error})."

    prompt = _recovery_prompt(identity_id, problems, identity_errors, healed, tail, agents_dir)
    app = getattr(server, "app", None)
    if app is not None and hasattr(app, "build_conversation"):
        run_dir = data() / "sessions" / f"recover-{int(time.time())}"
        run_dir.mkdir(parents=True, exist_ok=True)
        conversation, prepare_env, release_env = app.build_conversation(
            server,
            run_dir,
            workspace="project",
            folder=str(agents_dir),
            model_entry=model_entry,
            allow_environments=False,
            allow_agents=False,
            authority="owner",
            mode="auto",
        )
        try:
            if prepare_env is not None:
                prepare_env()
            answer = conversation.turn(prompt) if hasattr(conversation, "turn") else ""
            if isinstance(answer, dict):
                answer = answer.get("answer") or answer.get("text") or ""
            return str(answer or "").strip()
        finally:
            try:
                if hasattr(conversation, "close"):
                    conversation.close()
            finally:
                if release_env is not None:
                    release_env()

    from harness.sdk import ChatModel

    chat_model = ChatModel(cfg)
    try:
        reply = chat_model.ask([{"role": "user", "content": prompt}])
        return str(reply or "").strip()
    finally:
        if hasattr(chat_model, "close"):
            chat_model.close()


def recover_host(server, *, identity: str | None = None, diagnose: bool = False,
                 diagnose_fn=None) -> dict:
    """Attempt deterministic self-healing and in-process background restart first; if
    still unrecovered and `diagnose=True`, invoke an agent-assisted Life-free diagnosis
    and repair turn followed by a verification restart."""
    healed: list[str] = []
    target_id = _target_identity_id(identity)
    base = state.agents_root()
    if base.is_dir():
        for name in state.identities():
            for action in heal_identity(base / name):
                healed.append(f"{name}: {action}")

    if hasattr(server, "restart_background"):
        server.restart_background("agent")

    recovered, identity_errors = _is_recovered(server, target_id)
    problems = server.problems() if hasattr(server, "problems") else {}
    if recovered:
        return {
            "ok": True,
            "recovered": True,
            "mode": "deterministic",
            "healed": healed,
            "problems": problems,
            "identity_errors": identity_errors,
            "diagnosis": "",
            "log_tail": "",
        }

    tail = log_tail(80)
    diagnosis = ""
    mode = "deterministic"
    if diagnose:
        mode = "agent"
        runner = diagnose_fn if diagnose_fn is not None else _agent_diagnose
        try:
            diagnosis = str(
                runner(
                    server,
                    identity_id=target_id,
                    problems=problems,
                    identity_errors=identity_errors,
                    healed=healed,
                    tail=tail,
                )
                or ""
            ).strip()
        except Exception as error:
            diagnosis = f"Self-diagnosis failed ({type(error).__name__}: {error})."
        if hasattr(server, "restart_background"):
            server.restart_background("agent")
        recovered, identity_errors = _is_recovered(server, target_id)
        problems = server.problems() if hasattr(server, "problems") else {}

    return {
        "ok": bool(recovered),
        "recovered": bool(recovered),
        "mode": mode,
        "healed": healed,
        "problems": problems,
        "identity_errors": identity_errors,
        "diagnosis": diagnosis,
        "log_tail": tail,
    }
