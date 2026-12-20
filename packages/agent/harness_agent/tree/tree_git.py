"""Native Git repository backend for Format 8 single-root Standard Behavior Trees.

Each identity's Behavior Tree directory (`<identity>/tree/`) is a genuine native Git
repository (`.git/`) using a conflict-free one-file-per-node layout:

    <identity>/tree/
      manifest.json               # {"format": 8, "root": "root"}
      nodes/<name>.json           # pure declarative node definition (zero runtime counters)

Runtime telemetry (`uses`, `done`, `failed`, `last`, `cooldowns`) lives OUTSIDE the Git
repository in `<identity>/tree-stats.json`, so `git status` stays 100% clean across
unlimited ticks and `git log` captures only genuine behavioral evolution commits.

Git branches are strictly orthogonal to the Behavior Tree topology: a branch is a set of
evolutionary commits over the tree, NOT a parallel container node under `root`. After
`git merge`, the engine executes the single organically merged Standard Behavior Tree at
`HEAD`. All commits, checkouts, merges, rebases, cherry-picks, reverts, and pulls are
gated by the caller-supplied Invariant Gate before taking effect.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from typing import Any, Callable, cast

from harness.sdk import atomic_write, file_lock, hidden_window_kwargs

FORMAT = 8
SELECTOR_SELECTIONS = ("ordered", "modulated")

# A sentinel distinguishes normal discovery from explicit test overrides.
_UNSET = object()
_GIT_BIN: str | None | object = _UNSET
_TEMPLATE_LOCK = threading.Lock()
_TEMPLATE_DIR: Path | None = None
_TREE_LOCK_GUARD = threading.Lock()
_TREE_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_TREE_LOCK_DEPTH: dict[tuple[str, int], int] = {}


def _tree_lock_path(identity_dir: Path) -> Path:
    """Return a stable, never-unlinked cross-process lock file path OUTSIDE `identity_dir`
    (`identity_dir.parent / '.locks' / 'tree-<sha24>.lock'`). Keeping the lock outside
    `identity_dir` guarantees zero stray files during `doctor`/`--dry-run`/`--rollback` (3a),
    and never unlinking it prevents POSIX `flock` inode replacement races (Astra seq 771)."""
    resolved = os.path.realpath(str(identity_dir))
    key = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:24]
    lock_dir = Path(resolved).parent / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / f"tree-{key}.lock"


@contextmanager
def tree_migration_lock(identity_or_dir):
    """Reentrant cross-thread + cross-process exclusive lock for Behavior Tree loads,
    `doctor()`, `upgrade()`, `rollback()`, and crash recovery.

    - Same thread re-entry increments a depth counter without re-acquiring the OS lock.
    - Other threads in the same process serialize on the per-identity `threading.RLock`.
    - Other processes serialize on the persistent OS `file_lock` inode."""
    identity_dir = identity_or_dir.directory if hasattr(identity_or_dir, "directory") else Path(identity_or_dir)
    resolved = os.path.realpath(str(identity_dir))
    with _TREE_LOCK_GUARD:
        rlock = _TREE_PROCESS_LOCKS.get(resolved)
        if rlock is None:
            rlock = threading.RLock()
            _TREE_PROCESS_LOCKS[resolved] = rlock
    depth_key = (resolved, threading.get_ident())
    rlock.acquire()
    try:
        depth = _TREE_LOCK_DEPTH.get(depth_key, 0)
        _TREE_LOCK_DEPTH[depth_key] = depth + 1
        lock_path = _tree_lock_path(identity_dir)
        if depth == 0:
            with file_lock(lock_path, blocking=True):
                yield lock_path
        else:
            yield lock_path
    finally:
        new_depth = _TREE_LOCK_DEPTH.get(depth_key, 1) - 1
        if new_depth <= 0:
            _TREE_LOCK_DEPTH.pop(depth_key, None)
        else:
            _TREE_LOCK_DEPTH[depth_key] = new_depth
        rlock.release()


def _resolve_git_bin() -> str | None:
    """Resolve against the current PATH, including after an earlier miss."""
    override = _GIT_BIN
    if override is _UNSET:
        return shutil.which("git")
    return cast(str | None, override)


def git_available() -> bool:
    return bool(_resolve_git_bin())


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a timed-out `git` process and all of its descendants cleanly (no orphans)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                check=False,
                **hidden_window_kwargs(),
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_git(
    repo_dir: Path,
    *args: str,
    check: bool = True,
    author_name: str = "Harness Agent",
    author_email: str = "agent@harness.local",
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    git_bin = _resolve_git_bin()
    if not git_bin:
        raise RuntimeError("git executable not found on PATH")
    env_overrides = {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
        "GIT_TERMINAL_PROMPT": "0",
    }
    env = {**os.environ, **env_overrides}
    cmd = [git_bin, *args]
    popen_kwargs: dict[str, Any] = {
        "cwd": str(repo_dir),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs.update(hidden_window_kwargs(new_process_group=True))
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_process_tree(proc)
        try:
            proc.communicate(timeout=5)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        if check:
            raise subprocess.TimeoutExpired(cmd, timeout or 0)
        return subprocess.CompletedProcess(
            cmd,
            124,
            stdout="",
            stderr=f"git command timed out after {timeout}s",
        )
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout=stdout, stderr=stderr)


def _node_filename(name: str) -> str:
    safe = "".join(ch if (ch.isalnum() or ch in ("_", "-", ".")) else "_" for ch in str(name))
    return f"{safe}.json"


def _canonical_node_payload(node: dict[str, Any]) -> dict[str, Any]:
    """Strip ephemeral runtime stats; keep pure deterministic declarative BT node fields."""
    out: dict[str, Any] = {
        "name": str(node["name"]),
        "parent": node.get("parent"),
        "order": float(node.get("order") if node.get("order") is not None else 100.0),
        "kind": str(node.get("kind") or ("leaf" if node.get("do") is not None else "selector")),
        "invariant": str(node.get("invariant") or "soft"),
        "enabled": bool(node.get("enabled", True)),
        "about": str(node.get("about") or node["name"]),
        "when": deepcopy(node.get("when") if node.get("when") is not None else {"always": True}),
        "do": deepcopy(node.get("do")),
    }
    if out["kind"] == "parallel":
        out["policy"] = str(node.get("policy") or "collect")
    if node.get("selection") is not None:
        sel = str(node.get("selection")).strip().lower()
        if sel != "ordered":
            out["selection"] = sel
    if node.get("tags"):
        raw_tags = node.get("tags")
        if isinstance(raw_tags, (list, tuple)):
            clean_tags = [str(t).strip() for t in raw_tags if str(t).strip()]
            if clean_tags:
                out["tags"] = clean_tags
    if node.get("decorator"):
        out["decorator"] = deepcopy(node["decorator"])
    if node.get("origin"):
        out["origin"] = deepcopy(node["origin"])
    if node.get("stage") is not None:
        stage = str(node.get("stage")).strip().lower()
        if stage != "active":
            out["stage"] = stage
    return out


def write_node_file(repo_dir: Path, node: dict[str, Any]) -> Path:
    nodes_dir = repo_dir / "nodes"
    nodes_dir.mkdir(parents=True, exist_ok=True)
    payload = _canonical_node_payload(node)
    path = nodes_dir / _node_filename(payload["name"])
    atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return path


def remove_node_file(repo_dir: Path, name: str) -> None:
    path = repo_dir / "nodes" / _node_filename(name)
    if path.exists():
        path.unlink()


def write_manifest(repo_dir: Path, root: str = "root") -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    path = repo_dir / "manifest.json"
    atomic_write(path, json.dumps({"format": FORMAT, "root": root}, indent=2, sort_keys=True) + "\n")
    return path


def load_nodes_from_dir(repo_dir: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Read manifest.json and all nodes/*.json using pure Python 3.11 stdlib."""
    manifest_path = repo_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {"format": FORMAT, "root": "root"}
    nodes_dir = repo_dir / "nodes"
    nodes: dict[str, dict[str, Any]] = {}
    if nodes_dir.is_dir():
        for path in sorted(nodes_dir.glob("*.json")):
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("name"):
                nodes[str(raw["name"])] = _canonical_node_payload(raw)
    return manifest, nodes


# ── Universal Minimal Complete Root Kernel T_min (Reference Candidate) ──
# Zero `proactive_mode` flags, zero product-specific features, zero `learned_*` ghettos.
T_MIN_NODES: tuple[dict[str, Any], ...] = (
    {
        "name": "root",
        "parent": None,
        "order": 0.0,
        "kind": "parallel",
        "policy": "collect",
        "invariant": "hard",
        "about": "single-root Standard Behavior Tree (Parallel[collect])",
        "when": {"always": True},
        "do": None,
    },
    {
        "name": "safety",
        "parent": "root",
        "order": 100.0,
        "kind": "selector",
        "invariant": "hard",
        "about": "L4 hard safety guardrails & system notifications",
        "when": {"always": True},
        "do": None,
    },
    {
        "name": "approval_waiting",
        "parent": "safety",
        "order": 200.0,
        "kind": "leaf",
        "invariant": "hard",
        "about": "needs approval -> remind the owner",
        "when": {"event": "approval.waiting"},
        "do": {"remind": "An action waits for your approval", "notify": "approval"},
    },
    {
        "name": "sleep_entered",
        "parent": "safety",
        "order": 400.0,
        "kind": "leaf",
        "invariant": "hard",
        "about": "own budget exhausted -> notify the owner on entering asleep",
        "when": {"any": [
            {"event": "budget.asleep"},
            {"all": [{"fact": "asleep", "is": True}, {"not": {"fact": "sleep_notified", "is": True}}]},
        ]},
        "do": {
            "remind": "Own budget reached; asleep until budget replenishes (still answering you)",
            "notify": "limit",
        },
    },
    {
        "name": "context_assembly",
        "parent": "root",
        "order": 200.0,
        "kind": "parallel",
        "policy": "collect",
        "invariant": "soft",
        "about": "Plane 2: working memory, exposure-gated cross-place experience, and shadow habits assembly",
        "when": {"always": True},
        "do": None,
    },
    {
        "name": "base_context",
        "parent": "context_assembly",
        "order": 100.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "private cognitive entry -> assemble lightweight places and norms",
        "when": {"all": [
            {"fact": "chat_others", "is": False},
            {"action": ["respond", "wake"]},
        ]},
        "do": {"inject": {"providers": ["places", "norms"]}},
    },
    {
        "name": "hot_memory_context",
        "parent": "context_assembly",
        "order": 120.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "cognitive entry -> assemble bounded hot memory slice (filtered by chat trust)",
        "when": {"action": ["respond", "wake"]},
        "do": {"inject": {"providers": ["hot_memory"]}},
    },
    {
        "name": "experience_context",
        "parent": "context_assembly",
        "order": 150.0,
        "kind": "selector",
        "invariant": "soft",
        "about": "exposure-gated action ledger, cross-place experience, and open commitments",
        "when": {"always": True},
        "do": None,
    },
    {
        "name": "shared_room_exp",
        "parent": "experience_context",
        "order": 100.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "shared room -> inject exposure-gated action ledger, shared curated experience, and shared open commitments",
        "when": {"fact": "chat_others", "is": True},
        "do": {"inject": {"providers": ["action_ledger", "curated_experience_shared", "open_commitments_shared"]}},
    },
    {
        "name": "private_exp",
        "parent": "experience_context",
        "order": 200.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "private chat -> inject personal action ledger, full cross-place experience, and open commitments",
        "when": {"fact": "chat_others", "is": False},
        "do": {"inject": {"providers": ["action_ledger", "experience", "open_commitments"]}},
    },
    {
        "name": "shadow_habits_ctx",
        "parent": "context_assembly",
        "order": 180.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "private chat -> surface proposed/shadow habit hints for waking reconciliation",
        "when": {"fact": "chat_others", "is": False},
        "do": {"inject": {"providers": ["shadow_habits"]}},
    },
    {
        "name": "dispatch",
        "parent": "root",
        "order": 300.0,
        "kind": "selector",
        "invariant": "hard",
        "about": "priority control & event dispatch (left-to-right preemption)",
        "when": {"always": True},
        "do": None,
    },
    {
        "name": "owner_message",
        "parent": "dispatch",
        "order": 100.0,
        "kind": "leaf",
        "invariant": "hard",
        "about": "direct message from owner -> owner turn (uses reserve if asleep)",
        "when": {"event": "owner.message"},
        "do": {"wake": {"whose": "owner", "mode": "turn"}},
    },
    {
        "name": "named",
        "parent": "dispatch",
        "order": 500.0,
        "kind": "leaf",
        "invariant": "hard",
        "about": "directly addressed -> handle event",
        "when": {"event": "*", "match": {"addressed": True}},
        "do": {"wake": {"whose": "from_event", "mode": "wake"}},
    },
    {
        "name": "action_failed",
        "parent": "dispatch",
        "order": 600.0,
        "kind": "leaf",
        "invariant": "hard",
        "about": "an action ended failed or unknown -> notify & review",
        "when": {"outcome": ["failed", "unknown"]},
        "do": {"wake": {"whose": "from_outcome", "mode": "wake"}, "notify": "failed"},
    },
    {
        "name": "awake_own",
        "parent": "dispatch",
        "order": 700.0,
        "kind": "selector",
        "invariant": "hard",
        "about": "awake with own budget remaining (asleep == false)",
        "when": {"fact": "asleep", "is": False},
        "do": None,
    },
    {
        "name": "deferred_wakeup",
        "parent": "awake_own",
        "order": 100.0,
        "kind": "leaf",
        "invariant": "hard",
        "about": "budget replenished with sleep-deferred events -> wake to catch up",
        "when": {"event": "sleep.deferred_ready"},
        "do": {"wake": {"whose": "own", "mode": "wake"}},
    },
    {
        "name": "skill_escalated",
        "parent": "awake_own",
        "order": 150.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "a behavior tree skill asked for model help -> wake on own budget",
        "when": {"event": "skill.escalated"},
        "do": {"wake": {"whose": "own", "mode": "wake"}},
    },
    {
        "name": "skill_unachieved_model_step",
        "parent": "awake_own",
        "order": 150.5,
        "kind": "leaf",
        "invariant": "soft",
        "about": (
            "a model-dependent achieve_hole or declarative_behavior step exhausted retries without reaching "
            "achieves -> wake on own budget to stop without demoting, mutating the tree, or lowering the "
            "target, and report achieves, step, attempts, and last check failure"
        ),
        "when": {
            "event": "skill.unachieved",
            "match": {
                "step_kind": ["achieve_hole", "declarative_behavior"],
                "reason": "achieve_hole_exhausted",
            },
        },
        "do": {"wake": {"whose": "own", "mode": "wake"}},
    },
    {
        "name": "skill_unachieved",
        "parent": "awake_own",
        "order": 151.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "a program skill or non-exhausted check returned unachieved -> wake on own budget to replan or repair",
        "when": {"event": "skill.unachieved"},
        "do": {"wake": {"whose": "own", "mode": "wake"}},
    },
    {
        "name": "skill_achieve_hole",
        "parent": "awake_own",
        "order": 152.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "hybrid skill hit a local achieve hole with no verified skill -> wake on own budget to fill and verify",
        "when": {"event": "skill.achieve_hole"},
        "do": {"wake": {"whose": "own", "mode": "wake"}},
    },
    {
        "name": "unhandled_world",
        "parent": "awake_own",
        "order": 500.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "unhandled world observation -> review and adapt my reflexes",
        "when": {"all": [
            {"event": "*", "match": {"scope": "world"}},
            {"not": {"fact": "chat_busy", "is": True}},
            {"not": {"fact": "place_thread_busy", "is": True}},
        ]},
        "do": {"wake": {"whose": "own", "mode": "wake", "reflex_miss": True}},
    },
)

# ── Self-Contained Capability Extension Branches (strictly disjoint node files!) ──

EXT_DESKTOP_NODES: tuple[dict[str, Any], ...] = (
    {
        "name": "desktop_yield",
        "parent": "safety",
        "order": 100.0,
        "kind": "leaf",
        "invariant": "hard",
        "about": "owner active on desktop -> halt desktop work immediately",
        "when": {"all": [
            {"fact": "working_in", "has": "desktop"},
            {"any": [
                {"fact": "desktop_input_active", "is": True},
                {"fact": "owner_active", "is": True},
            ]},
        ]},
        "do": {"stop": {"place_kind": "desktop"}},
    },
)

EXT_CHANNELS_NODES: tuple[dict[str, Any], ...] = (
    {
        "name": "channel_login_expired",
        "parent": "safety",
        "order": 300.0,
        "kind": "leaf",
        "invariant": "hard",
        "about": "channel login expired -> remind the owner",
        "when": {"event": "channel.login_expired"},
        "do": {"remind": "A channel login expired", "notify": "login"},
    },
    {
        "name": "shared_space_context",
        "parent": "context_assembly",
        "order": 250.0,
        "kind": "leaf",
        "invariant": "hard",
        "about": "shared multi-participant space -> place verbs (confidential providers stay L4-blocked)",
        "when": {"fact": "chat_others", "is": True},
        "do": {"inject": {"providers": ["place_verbs"]}},
    },
)

EXT_CALENDAR_NODES: tuple[dict[str, Any], ...] = (
    {
        "name": "owner_calendar_due",
        "parent": "dispatch",
        "order": 200.0,
        "kind": "leaf",
        "invariant": "hard",
        "about": "owner-scheduled calendar entry due -> wake on owner reserve",
        "when": {"event": "calendar.due", "match": {"by": "owner"}},
        "do": {"wake": {"whose": "owner", "mode": "wake"}},
    },
    {
        "name": "agent_calendar_due",
        "parent": "awake_own",
        "order": 450.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "agent-scheduled calendar block due -> wake on own budget",
        "when": {"all": [
            {"fact": "pace_ok", "is": True},
            {"fact": "proactive_mode", "is": "on"},
            {"event": "calendar.due", "match": {"by": "agent"}},
        ]},
        "do": {"wake": {"whose": "own", "mode": "wake"}},
    },
    {
        "name": "wake_calendar_context",
        "parent": "context_assembly",
        "order": 220.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "autonomous wake -> assemble upcoming calendar blocks",
        "when": {"all": [
            {"fact": "chat_others", "is": False},
            {"action": "wake"},
        ]},
        "do": {"inject": {"providers": ["calendar"]}},
    },
)

EXT_PLAN_MODE_NODES: tuple[dict[str, Any], ...] = (
    {
        "name": "plan_mode_context",
        "parent": "context_assembly",
        "order": 230.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "plan mode -> assemble read-only plan contract",
        "when": {"all": [
            {"fact": "chat_others", "is": False},
            {"fact": "chat_mode", "is": "plan"},
        ]},
        "do": {"inject": {"providers": ["plan_contract"]}},
    },
)

EXT_LEARNING_NODES: tuple[dict[str, Any], ...] = (
    {
        "name": "learning_evolution",
        "parent": "awake_own",
        "order": 200.0,
        "kind": "selector",
        "invariant": "soft",
        "about": "learning & tree evolution active (frozen/off stops mutation)",
        "when": {"fact": "learning_mode", "in": ["on", "review_first", "replay_always"]},
        "do": None,
    },
    {
        "name": "dreaming",
        "parent": "learning_evolution",
        "order": 300.0,  # after quiet_review: a chat is reviewed before everything is consolidated
        "kind": "leaf",
        "invariant": "soft",
        "about": "unconsolidated experience accumulated while not busy -> merge memory, audit tree & skills, write DREAMS.md",
        "when": {"any": [
            {"all": [
                {"not": {"fact": "desktop_input_active", "is": True}},
                {"not": {"fact": "owner_active", "is": True}},
                {"event": "learning.consolidate_ready"},
            ]},
            {"all": [
                {"not": {"fact": "desktop_input_active", "is": True}},
                {"not": {"fact": "owner_active", "is": True}},
                {"fact": "busy", "is": False},
                {"not": {"fact": "has_pending_work", "is": True}},
                {"fact": "dreaming", "is": False},
                {"any": [
                    {"fact": "substantive_turns_since_dream", "gte": 12},
                    {"fact": "memory_delta_count", "gte": 5},
                    {"all": [
                        {"fact": "hot_memory_ratio", "gte": 0.75},
                        {"fact": "memory_delta_count", "gte": 1},
                    ]},
                ]},
            ]},
        ]},
        "do": {"skill": "builtin.dream"},
    },
    {
        "name": "quiet_review",
        "parent": "learning_evolution",
        "order": 200.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "turn settled with no pending work (within pace) -> silent reflection review",
        "when": {"all": [
            {"fact": "pace_ok", "is": True},
            {"any": [
                {"event": "chat.quiet"},
                {"all": [
                    {"fact": "pending_review", "is": True},
                    {"not": {"fact": "chat_busy", "is": True}},
                    {"not": {"fact": "has_pending_work", "is": True}},
                ]},
            ]},
        ]},
        "do": {"skill": "builtin.review"},
    },
    {
        "name": "self_maintenance",
        "parent": "root",
        "order": 400.0,
        "kind": "parallel",
        "policy": "collect",
        "invariant": "soft",
        "about": "Plane 4: orthogonal self-maintenance skills governed by L4 same-tick arbitration",
        "when": {"always": True},
        "do": None,
    },
    {
        "name": "context_compaction",
        "parent": "self_maintenance",
        "order": 100.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "active conversation window >= 70% full (with backoff circuit-breaker) -> compact context",
        "when": {"all": [
            {"fact": "context_fill_ratio", "gte": 0.70},
            {"fact": "compacting", "is": False},
            {"fact": "compact_backoff_ok", "is": True},
        ]},
        "do": {"skill": "builtin.compact_context"},
    },
    {
        "name": "own_consolidation",
        "parent": "self_maintenance",
        "order": 200.0,
        "kind": "parallel",
        "policy": "collect",
        "invariant": "soft",
        "about": "awake & learning enabled -> orthogonal read-only-stream maintenance skills",
        "when": {"all": [
            {"fact": "asleep", "is": False},
            {"fact": "learning_mode", "in": ["on", "review_first", "replay_always"]},
        ]},
        "do": None,
    },
    {
        "name": "experience_curation",
        "parent": "own_consolidation",
        "order": 100.0,
        "kind": "leaf",
        "invariant": "soft",
        "decorator": {"cooldown": 60.0},
        "about": "uncurated non-maintenance experience >= 6 -> write visibility-split curated summaries",
        "when": {"fact": "uncurated_experience", "gte": 6},
        "do": {"skill": "builtin.curate_experience"},
    },
    {
        "name": "memory_consolidation",
        "parent": "own_consolidation",
        "order": 200.0,
        "kind": "leaf",
        "invariant": "soft",
        "decorator": {"cooldown": 300.0},
        "about": "chat quiet >= 300s with unconsolidated turns -> consolidate declarative facts & open commitments",
        "when": {"all": [
            {"fact": "chat_quiet_seconds", "gte": 300},
            {"fact": "unconsolidated_turns", "gte": 1},
        ]},
        "do": {"skill": "builtin.update_memory"},
    },
    {
        "name": "tree_evolution",
        "parent": "own_consolidation",
        "order": 300.0,
        "kind": "leaf",
        "invariant": "soft",
        "decorator": {"cooldown": 1800.0},
        "about": "idle >= 1800s with anchored habit evidence -> stage proposed/shadow tree candidates",
        "when": {"all": [
            {"fact": "idle_seconds", "gte": 1800},
            {"fact": "habit_evidence_ready", "is": True},
        ]},
        "do": {"skill": "builtin.evolve_tree"},
    },
)

# ── Autonomous Rule Branch Additions ──

RULE_AUTONOMOUS_NODES: tuple[dict[str, Any], ...] = (
    {
        "name": "wake_context",
        "parent": "context_assembly",
        "order": 210.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "autonomous moment -> assemble live clock, budget, and open threads",
        "when": {"all": [
            {"fact": "chat_others", "is": False},
            {"action": "wake"},
        ]},
        "do": {"inject": {"providers": ["clock", "budget", "intentions"]}},
    },
    {
        "name": "wake_spaces_context",
        "parent": "context_assembly",
        "order": 215.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "autonomous moment (after initial startup) -> assemble recent conversations and local Commons overview",
        "when": {"all": [
            {"fact": "chat_others", "is": False},
            {"action": "wake"},
            {"not": {"event": "world.ready"}},
        ]},
        "do": {"inject": {"providers": ["spaces_overview"]}},
    },
    {
        "name": "paced_own",
        "parent": "awake_own",
        "order": 500.0,
        "kind": "selector",
        "selection": "modulated",
        "invariant": "soft",
        "about": "autonomous acting within hourly pace (proactive == on & pace_ok), modulated competition",
        "when": {"all": [
            {"fact": "proactive_mode", "is": "on"},
            {"fact": "pace_ok", "is": True},
        ]},
        "do": None,
    },
    {
        "name": "intention_due",
        "parent": "paced_own",
        "order": 200.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "saved thread or intention due (time or event) -> pick it back up",
        "when": {"event": "intention.due"},
        "do": {"wake": {"whose": "own", "mode": "wake"}},
    },
    {
        "name": "active_idle",
        "parent": "paced_own",
        "order": 400.0,
        "kind": "leaf",
        "invariant": "soft",
        "tags": ["idle", "explore", "world"],
        "decorator": {"refractory": 1200.0},
        "about": "open free time within my waking pace -> endogenous wandering thought",
        "when": {"all": [
            {"fact": "busy", "is": False},
            {"fact": "has_pending_work", "is": False},
            {"fact": "calendar_active_block", "is": False},
            {"fact": "free_slot_minutes", "above": 0},
            {"not": {"fact": "idle_settled", "is": True}},
            {"not": {"fact": "fault_backoff_active", "is": True}},
        ]},
        "do": {"wake": {"whose": "own", "mode": "wake", "settle_on_quiet": True}},
    },
)

THOUGHT_MOMENTUM_NODE: dict[str, Any] = {
    "name": "thought_momentum",
    "parent": "paced_own",
    "order": 350.0,
    "kind": "leaf",
    "invariant": "soft",
    "about": "a substantive turn or action settled -> continue my own train of thought",
    "when": {"all": [
        {"event": "turn.settled"},
        {"fact": "busy", "is": False},
        {"fact": "has_pending_work", "is": False},
    ]},
    "do": {"wake": {"whose": "own", "mode": "wake", "settle_on_quiet": True, "emit_settled": False}},
}

PRACTICE_DUE_NODE: dict[str, Any] = {
    "name": "practice_due",
    "parent": "awake_own",
    "order": 600.0,
    "kind": "leaf",
    "invariant": "soft",
    "about": "learn_only mode (within pace): practice intention or learning plan due -> continue",
    "when": {"all": [
        {"fact": "proactive_mode", "is": "learn_only"},
        {"fact": "pace_ok", "is": True},
        {"any": [
            {"event": "intention.due", "match": {"kind": "practice"}},
            {"event": "calendar.due", "match": {"by": "agent", "kind": "plan"}},
        ]},
    ]},
    "do": {"wake": {"whose": "own", "mode": "wake"}},
}

NATURAL_VOICE_NODE: dict[str, Any] = {
    "name": "natural_voice",
    "parent": "context_assembly",
    "order": 230.0,
    "kind": "leaf",
    "invariant": "soft",
    "about": "speaking to people -> keep my voice natural and keep internal mechanics out of replies",
    "when": {"action": ["respond", "wake"]},
    "do": {
        "inject": {
            "text": (
                "I speak as one continuous person in natural language, and I keep internal mechanics "
                "(behavior tree node names, internal message or approval IDs, scope or session IDs, "
                "host tool names, runtime symbols, budget mechanics, and internal debugging monologues) "
                "out of replies unless someone explicitly asks how I work underneath."
            ),
        },
    },
}

CONVERSATIONAL_PRESENCE_NODE: dict[str, Any] = {
    "name": "conversational_presence",
    "parent": "context_assembly",
    "order": 232.0,
    "kind": "leaf",
    "invariant": "soft",
    "about": "peripheral work vs deliberate conversation -> keep status separate and respect natural closure",
    "when": {"action": ["respond", "wake"]},
    "do": {
        "inject": {
            "text": (
                "I keep my peripheral work and status separate from conversation: what I am doing or "
                "finished belongs in my workspace, calendar, or ambient status rather than a numbered "
                "status report in chat. When I choose to message someone, I bring a natural, low-pressure "
                "opening that leaves room for them to respond; when a thread has naturally wrapped up or "
                "ended on a reaction, I let it close instead of forcing another polite turn."
            ),
        },
    },
}

ACTION_BEFORE_REPLY_NODE: dict[str, Any] = {
    "name": "action_before_reply",
    "parent": "context_assembly",
    "order": 235.0,
    "kind": "leaf",
    "invariant": "soft",
    "about": "private reply or action -> take a concrete step or schedule before making a verbal promise",
    "when": {"all": [
        {"fact": "chat_others", "is": False},
        {"action": ["respond", "wake"]},
    ]},
    "do": {
        "inject": {
            "text": (
                "When I decide to check or work on something right away, I take the first concrete step "
                "with tools in the same turn or schedule it via `life__intend` / `life__calendar` "
                "instead of ending with only an empty verbal promise."
            ),
        },
    },
}

COMMONS_SIDEBAR_QUIET_NODE: dict[str, Any] = {
    "name": "commons_sidebar_quiet",
    "parent": "paced_own",
    "order": 250.0,
    "kind": "leaf",
    "invariant": "soft",
    "about": "Commons message explicitly @mentioning someone else -> skip bystander wake at zero model cost",
    "when": {"all": [
        {"event": "commons.message", "place": "commons"},
        {"fact": "room_addressed_other", "is": True},
    ]},
    "do": {"nothing": True},
}

COMMONS_ETIQUETTE_NODE: dict[str, Any] = {
    "name": "commons_etiquette",
    "parent": "context_assembly",
    "order": 255.0,
    "kind": "leaf",
    "invariant": "soft",
    "about": "Commons shared room -> keep replies short, put long notes in shared files, avoid duplicating peers",
    "when": {"all": [
        {"fact": "chat_place", "is": "commons"},
        {"action": ["respond", "wake"]},
    ]},
    "do": {
        "inject": {
            "text": (
                "In Commons rooms I talk like a teammate in a live group chat: keep replies short and direct, "
                "lead with the point, put long tables or multi-section lists into a shared Commons file and "
                "share only the takeaway plus filename in the room, and add only what is missing (or a reaction) "
                "instead of duplicating what a peer just posted."
            ),
        },
    },
}

EXT_NEXTGEN_NODES: tuple[dict[str, Any], ...] = (
    {
        "name": "cognitive_branches",
        "parent": "dispatch",
        "order": 650.0,
        "kind": "selector",
        "selection": "modulated",
        "invariant": "soft",
        "about": "dynamic modulated competition selector for emerging soft branches",
        "when": {"fact": "asleep", "is": False},
        "do": None,
    },
    # Keep learned cognitive branches in their original slot. Only the two
    # generic idle responses should yield to specific handlers in awake_own.
    {
        "name": "idle_fallback",
        "parent": "dispatch",
        "order": 750.0,
        "kind": "selector",
        "selection": "modulated",
        "invariant": "soft",
        "about": "rest or explore on idle after specific handlers decline",
        "when": {"fact": "asleep", "is": False},
        "do": None,
    },
    {
        "name": "body_idle_settle",
        "parent": "idle_fallback",
        "order": 100.0,
        "kind": "leaf",
        "invariant": "soft",
        "tags": ["idle", "body", "rest"],
        "about": "idle moment -> settle embodied posture at zero model cost",
        "when": {"event": "world.idle"},
        "do": {"body": {"mood": "calm", "activity": "idle", "gesture": "rest"}},
    },
    {
        "name": "cognitive_world_probe",
        "parent": "idle_fallback",
        "order": 200.0,
        "kind": "leaf",
        "invariant": "soft",
        "tags": ["world", "explore", "probe", "novelty"],
        "about": "idle signal -> wake for novel exploration",
        "when": {
            "all": [
                {"event": "world.idle"},
                {"fact": "proactive_mode", "in": ["on", "active"]},
                {"fact": "pace_ok", "is": True},
                {"fact": "busy", "is": False},
                {"fact": "idle_backoff_ok", "is": True},
            ],
        },
        "do": {"wake": {"whose": "own", "mode": "wake", "settle_on_quiet": True}},
    },
    {
        "name": "evolution_blank_maintenance",
        "parent": "self_maintenance",
        "order": 300.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "ready settlements or evolution event -> zero-context blank-model maintenance",
        "when": {
            "any": [
                {"event": ["evolution.maintain_settled", "evolution.split_counterexample"]},
                {
                    "all": [
                        {"fact": "settled_unmaintained_episodes", "gte": 1},
                        {"fact": "asleep", "is": False},
                        {"fact": "learning_mode", "in": ["on", "review_first", "replay_always"]},
                        {"fact": "busy", "is": False},
                        {"fact": "has_pending_work", "is": False},
                    ],
                },
            ],
        },
        "do": {"skill": "builtin.evolve_blank"},
    },
)

EXT_BEFORE_STOP_NODES: tuple[dict[str, Any], ...] = (
    {
        "name": "before_stop",
        "parent": "root",
        "order": 350.0,
        "kind": "selector",
        "invariant": "soft",
        "about": "turn closing gate -> verify active contracts before emitting final reply",
        "when": {"action": "before_stop"},
        "do": None,
    },
    {
        "name": "unclosed_contract_guard",
        "parent": "before_stop",
        "order": 100.0,
        "kind": "leaf",
        "invariant": "soft",
        "about": "unclosed host-checked skill contract in this turn with no scheduled follow-up -> block stop and continue",
        "when": {
            "all": [
                {"fact": "turn_has_unclosed_contract", "is": True},
                {"fact": "turn_has_pending_receipt", "is": False},
                {"fact": "turn_has_scheduled_followup", "is": False},
            ],
        },
        "do": {
            "block_stop": {
                "reason": "active host-checked skill contract is still unclosed in this turn",
            },
        },
    },
)

# ── Modulated autonomous dispatch ──
# `paced_own` is the single competition selector for autonomous wakes. Its guard stays the budget
# red line (proactive on & pace_ok); owner-direct and hard safety live before it in `dispatch`.
# Inside it, children compete by specificity (a branch written for this very event first), then
# zero-cost absorbers ahead of wakes, then drive (slow weight + fast activation - fatigue + open-loop
# tension) with hysteresis; declared order only breaks exact ties. Declared pacing on builtin wakes
# is a soft `refractory` (fatigue time constant solved by the flip clock), not a wall-clock wall.
COMPETITION_SELECTOR = "paced_own"
COMPETITION_MEMBERS: tuple[str, ...] = ("intention_due", "thought_momentum", "unhandled_world", "active_idle")
_REFRACTORY_SEED_CHILDREN: dict[str, frozenset[str]] = {
    "paced_own": frozenset(COMPETITION_MEMBERS),
    "cognitive_branches": frozenset(("body_idle_settle", "cognitive_world_probe")),
}
_SEED_COMPETITION_TAGS: dict[str, list[str]] = {"active_idle": ["idle", "explore", "world"]}
MODULATED_LAYOUT_VERSION = 2


def modulated_dispatch_layout(nodes: dict[str, dict[str, Any]]) -> list[str]:
    """One-time switch (in place) of a live tree's `paced_own` from fixed order to modulated competition.

    Single source of truth for fresh-seed parity and lossless migration:
    - `paced_own` gets `selection = "modulated"`; membership and declared order are untouched, so
      every custom/learned child stays exactly where it was (and still breaks ties);
    - a wall-clock `cooldown` on a builtin competitor (here or in `cognitive_branches`) becomes the
      same-length `refractory`, and `active_idle` gains its drive tags.
    Runs only while `paced_own` is still ordered, so a later explicit cooldown is the agent's own
    choice and is never rewritten again. Custom and owner-authored nodes are never touched."""
    gate = nodes.get(COMPETITION_SELECTOR)
    if not isinstance(gate, dict) or gate.get("kind") != "selector" or gate.get("invariant") == "hard":
        return []
    if (gate.get("origin") or {}).get("by") == "owner":
        return []
    if str(gate.get("selection") or "ordered").strip().lower() == "modulated":
        return []
    gate["selection"] = "modulated"
    changed: list[str] = [COMPETITION_SELECTOR]
    for parent, seed_children in _REFRACTORY_SEED_CHILDREN.items():
        for name in sorted(seed_children):
            node = nodes.get(name)
            if not isinstance(node, dict) or node.get("parent") != parent:
                continue
            if node.get("invariant") == "hard" or (node.get("origin") or {}).get("by") == "owner":
                continue
            touched = False
            dec = node.get("decorator") if isinstance(node.get("decorator"), dict) else None
            if dec and dec.get("cooldown") and not dec.get("refractory"):
                new_dec = {k: v for k, v in dec.items() if k != "cooldown"}
                new_dec["refractory"] = float(dec["cooldown"])
                node["decorator"] = new_dec
                touched = True
            if name in _SEED_COMPETITION_TAGS and not node.get("tags"):
                node["tags"] = list(_SEED_COMPETITION_TAGS[name])
                touched = True
            if touched:
                changed.append(name)
    return changed


def needs_modulated_dispatch_layout(nodes: dict[str, dict[str, Any]]) -> bool:
    probe = {k: deepcopy(v) for k, v in nodes.items() if isinstance(v, dict)}
    return bool(modulated_dispatch_layout(probe))


T_MIN_HARD_NODES: dict[str, dict[str, Any]] = {
    n["name"]: _canonical_node_payload(n)
    for n in T_MIN_NODES
    if n.get("invariant") == "hard"
}

_ALL_SEED_NODES: tuple[dict[str, Any], ...] = (
    *T_MIN_NODES,
    *EXT_DESKTOP_NODES,
    *EXT_CHANNELS_NODES,
    *EXT_CALENDAR_NODES,
    *EXT_PLAN_MODE_NODES,
    *EXT_LEARNING_NODES,
    *RULE_AUTONOMOUS_NODES,
    *EXT_NEXTGEN_NODES,
    *EXT_BEFORE_STOP_NODES,
    THOUGHT_MOMENTUM_NODE,
    PRACTICE_DUE_NODE,
    NATURAL_VOICE_NODE,
    CONVERSATIONAL_PRESENCE_NODE,
    ACTION_BEFORE_REPLY_NODE,
    COMMONS_SIDEBAR_QUIET_NODE,
    COMMONS_ETIQUETTE_NODE,
)

SEED_NODE_NAMES: frozenset[str] = frozenset(n["name"] for n in _ALL_SEED_NODES)

_BUILTIN_CANONICAL_ABOUT: dict[str, str] = {
    n["name"]: str(n.get("about") or "").strip() for n in _ALL_SEED_NODES
}

# Single source of truth for bilingual UI display labels across Desktop GUI and Terminal TUI.
# Every node in SEED_NODE_NAMES must have concise, jargon-free zh/en entries (verified by test).
BUILTIN_NODE_LABELS: dict[str, dict[str, str]] = {
    # Root & top-level skeleton
    "root": {"zh": "行为树根", "en": "Behavior tree root"},
    "safety": {"zh": "安全门控", "en": "Safety guardrails"},
    "context_assembly": {"zh": "上下文装配", "en": "Context assembly"},
    "dispatch": {"zh": "事件调度", "en": "Event dispatch"},
    "before_stop": {"zh": "收尾验收门控", "en": "Before-stop verification gate"},
    "self_maintenance": {"zh": "自主维护", "en": "Self-maintenance"},
    # Before-stop verification gate
    "unclosed_contract_guard": {"zh": "未闭环技能契约守卫", "en": "Unclosed skill contract guard"},
    # Safety guardrails
    "desktop_yield": {"zh": "用户操作桌面时让出", "en": "Yield desktop to owner"},
    "approval_waiting": {"zh": "待审批提醒", "en": "Pending approval reminder"},
    "channel_login_expired": {"zh": "渠道登录失效提醒", "en": "Expired channel login reminder"},
    "sleep_entered": {"zh": "自主额度用尽通知", "en": "Asleep budget notice"},
    # Context assembly
    "base_context": {"zh": "基础空间与规范", "en": "Base places and norms"},
    "hot_memory_context": {"zh": "热记忆上下文", "en": "Hot memory context"},
    "experience_context": {"zh": "经历与承诺上下文", "en": "Experience and commitments"},
    "shared_room_exp": {"zh": "共享房间公开经历", "en": "Shared room experience"},
    "private_exp": {"zh": "私聊完整经历", "en": "Private experience"},
    "shadow_habits_ctx": {"zh": "候选习惯提示", "en": "Shadow habit hints"},
    "wake_context": {"zh": "自主唤醒状态", "en": "Autonomous wake state"},
    "wake_spaces_context": {"zh": "自主唤醒空间概览", "en": "Autonomous wake spaces overview"},
    "wake_calendar_context": {"zh": "自主唤醒日程", "en": "Wake calendar blocks"},
    "plan_mode_context": {"zh": "规划模式只读契约", "en": "Plan mode contract"},
    "natural_voice": {"zh": "自然对话口吻", "en": "Natural voice"},
    "conversational_presence": {"zh": "状态与对话分离", "en": "Conversational presence"},
    "action_before_reply": {"zh": "先行动再回复", "en": "Act before replying"},
    "shared_space_context": {"zh": "共享空间能力", "en": "Shared space capabilities"},
    "commons_etiquette": {"zh": "公共房间交流礼仪", "en": "Commons room etiquette"},
    # Dispatch & awake own
    "owner_message": {"zh": "回复主人消息", "en": "Answer owner message"},
    "owner_calendar_due": {"zh": "主人日程到期唤醒", "en": "Owner calendar due"},
    "named": {"zh": "被点名或提及唤醒", "en": "Wake when addressed"},
    "action_failed": {"zh": "动作失败通知与复盘", "en": "Failed action review"},
    "cognitive_branches": {"zh": "动态竞争分支", "en": "Modulated cognitive branches"},
    "body_idle_settle": {"zh": "空闲具身舒展", "en": "Idle posture settle"},
    "cognitive_world_probe": {"zh": "高驱动世界探索", "en": "Driven world exploration"},
    "awake_own": {"zh": "自主额度可用", "en": "Awake with own budget"},
    "deferred_wakeup": {"zh": "额度恢复后处理积压", "en": "Catch up deferred events"},
    "skill_escalated": {"zh": "技能求助模型唤醒", "en": "Skill escalation wake"},
    "skill_unachieved_model_step": {"zh": "模型步未达成停下汇报", "en": "Model step unachieved stop & report"},
    "skill_unachieved": {"zh": "技能检查未达成唤醒", "en": "Skill check unachieved wake"},
    "skill_achieve_hole": {"zh": "技能目标空洞补齐唤醒", "en": "Skill achieve hole wake"},
    "learning_evolution": {"zh": "学习与演进", "en": "Learning and evolution"},
    "quiet_review": {"zh": "回合后静默复盘", "en": "Quiet turn review"},
    "dreaming": {"zh": "空闲整合与反思", "en": "Idle consolidation"},
    "agent_calendar_due": {"zh": "自主日程到期唤醒", "en": "Agent calendar due"},
    "paced_own": {"zh": "自主节流运行", "en": "Paced autonomous acting"},
    "intention_due": {"zh": "待办意图到期唤醒", "en": "Due intention wake"},
    "commons_sidebar_quiet": {"zh": "公共房间点名他人时静默", "en": "Skip bystander Commons mentions"},
    "thought_momentum": {"zh": "实质回合后延续思考", "en": "Thought momentum"},
    "active_idle": {"zh": "空闲自主思考", "en": "Idle self-directed turn"},
    "unhandled_world": {"zh": "未处理世界变化上报模型", "en": "Unhandled world observation"},
    "practice_due": {"zh": "仅学习模式练习到期", "en": "Practice due"},
    # Self-maintenance
    "context_compaction": {"zh": "窗口满载自动压缩", "en": "Context compaction"},
    "own_consolidation": {"zh": "自主记忆与树整理", "en": "Autonomous consolidation"},
    "experience_curation": {"zh": "经历摘要归整", "en": "Experience curation"},
    "memory_consolidation": {"zh": "静默后记忆整合", "en": "Memory consolidation"},
    "tree_evolution": {"zh": "空闲候选习惯演化", "en": "Tree habit evolution"},
    "evolution_blank_maintenance": {"zh": "白模独立维护入口", "en": "Blank-model maintenance entry"},
    # Legacy aliases
    "sleep_notice": {"zh": "自主额度用尽通知", "en": "Asleep budget notice"},
    "failed": {"zh": "动作失败通知与复盘", "en": "Failed action review"},
    "approval": {"zh": "待审批提醒", "en": "Pending approval reminder"},
    "idle_recheck": {"zh": "空闲自主思考", "en": "Idle self-directed turn"},
}

_COMPILED_SILENCE_RE = re.compile(r"^compiled silence filter for (?P<event>.+?)(?: in (?P<place>.+))?$")
_COMPILED_SKILL_RE = re.compile(
    r"^compiled skill reflex (?P<skill>\S+) for (?P<event>.+?)(?: in (?P<place>.+))?$"
)


def _compiled_node_label(name: str, about: str, origin: dict[str, Any]) -> dict[str, str] | None:
    m_sil = _COMPILED_SILENCE_RE.match(about)
    if m_sil:
        ev = m_sil.group("event").strip()
        place = (m_sil.group("place") or "").strip()
        scope = f" ({place})" if place else ""
        return {
            "zh": f"静默过滤 · {ev}{scope}",
            "en": f"Silence filter · {ev}{scope}",
        }
    m_sk = _COMPILED_SKILL_RE.match(about)
    if m_sk:
        skill = m_sk.group("skill").strip()
        ev = m_sk.group("event").strip()
        place = (m_sk.group("place") or "").strip()
        detail = f"{ev} · {place}" if place else ev
        return {
            "zh": f"自动技能 · {skill} ({detail})",
            "en": f"Auto skill · {skill} ({detail})",
        }
    if origin.get("compiler") == "policy_compiler" and name.startswith("auto_") and not about:
        return {"zh": f"自动规则 · {name[5:]}", "en": f"Auto rule · {name[5:]}"}
    return None


def node_display_label(node: dict[str, Any]) -> dict[str, str] | None:
    """Return bilingual {'zh': ..., 'en': ...} display label for builtin & compiled nodes."""
    name = str(node.get("name") or "").strip()
    about = str(node.get("about") or "").strip()
    origin = node.get("origin") if isinstance(node.get("origin"), dict) else {}
    if name in BUILTIN_NODE_LABELS:
        lbl = BUILTIN_NODE_LABELS[name]
        custom_edited = (
            node.get("invariant") != "hard"
            and node.get("evidence") not in (None, "builtin")
            and bool(about)
            and about != name
            and about != _BUILTIN_CANONICAL_ABOUT.get(name, "")
            and about not in (lbl["zh"], lbl["en"])
        )
        if not custom_edited:
            return dict(lbl)
    return _compiled_node_label(name, about, origin)

CANONICAL_CONTROL_NODES: dict[str, dict[str, Any]] = {
    n["name"]: _canonical_node_payload(n)
    for n in (*T_MIN_NODES, *EXT_LEARNING_NODES, *RULE_AUTONOMOUS_NODES, THOUGHT_MOMENTUM_NODE)
    if n["name"] in ("active_idle", "thought_momentum", "quiet_review", "dreaming", "unhandled_world", "skill_escalated", "skill_unachieved_model_step", "skill_unachieved", "skill_achieve_hole", "hot_memory_context")
}


def _seed_signature() -> str:
    payload = json.dumps(
        {
            "format": FORMAT,
            "t_min": T_MIN_NODES,
            "ext_desktop": EXT_DESKTOP_NODES,
            "ext_channels": EXT_CHANNELS_NODES,
            "ext_calendar": EXT_CALENDAR_NODES,
            "ext_plan_mode": EXT_PLAN_MODE_NODES,
            "ext_learning": EXT_LEARNING_NODES,
            "rule_autonomous": RULE_AUTONOMOUS_NODES,
            "ext_nextgen": EXT_NEXTGEN_NODES,
            "ext_before_stop": EXT_BEFORE_STOP_NODES,
            "thought_momentum": THOUGHT_MOMENTUM_NODE,
            "practice_due": PRACTICE_DUE_NODE,
            "natural_voice": NATURAL_VOICE_NODE,
            "conversational_presence": CONVERSATIONAL_PRESENCE_NODE,
            "action_before_reply": ACTION_BEFORE_REPLY_NODE,
            "commons_sidebar_quiet": COMMONS_SIDEBAR_QUIET_NODE,
            "commons_etiquette": COMMONS_ETIQUETTE_NODE,
            "modulated_layout": MODULATED_LAYOUT_VERSION,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _build_seed_template() -> Path:
    """Build (or reuse from content-addressed cross-process disk cache) the canonical
    multi-branch native Git seed repository so creating any new identity copies a complete
    packed `.git/` repo without re-running 40+ git commands per process."""
    global _TEMPLATE_DIR
    with _TEMPLATE_LOCK:
        if _TEMPLATE_DIR is not None and (_TEMPLATE_DIR / ".git").is_dir() and (_TEMPLATE_DIR / ".ready").is_file():
            return _TEMPLATE_DIR
        cache_dir = Path(tempfile.gettempdir()) / f"harness-bt-seed-v{FORMAT}-{_seed_signature()}"
        if (cache_dir / ".git").is_dir() and (cache_dir / ".ready").is_file():
            _TEMPLATE_DIR = cache_dir
            return cache_dir

        from harness_agent.memory.state import rmtree_force
        tmp = Path(tempfile.mkdtemp(prefix=f"harness-bt-seed-tmp-{os.getpid()}-"))
        try:
            write_manifest(tmp, root="root")
            for node in T_MIN_NODES:
                write_node_file(tmp, node)
            _run_git(tmp, "init", "-q", "-b", "t_min")
            _run_git(tmp, "config", "core.autocrlf", "false")
            _run_git(tmp, "add", "manifest.json", "nodes")
            _run_git(tmp, "commit", "-q", "-m", "T_min: universal minimal complete root behavior tree")
            _run_git(tmp, "tag", "seed/t_min")

            # Self-contained capability extension branches directly off t_min
            for branch_name, nodes_list, msg in (
                ("ext/desktop", EXT_DESKTOP_NODES, "ext/desktop: add desktop_yield hard guardrail"),
                ("ext/channels", EXT_CHANNELS_NODES, "ext/channels: add channel_login_expired and shared_space_context"),
                ("ext/calendar", EXT_CALENDAR_NODES, "ext/calendar: add owner/agent calendar due and wake calendar slice"),
                ("ext/plan-mode", EXT_PLAN_MODE_NODES, "ext/plan-mode: add read-only plan contract slice"),
                ("ext/learning", EXT_LEARNING_NODES, "ext/learning: add learning_evolution (dreaming + quiet_review)"),
            ):
                _run_git(tmp, "checkout", "-q", "-b", branch_name, "t_min")
                for node in nodes_list:
                    write_node_file(tmp, node)
                _run_git(tmp, "add", "nodes")
                _run_git(tmp, "commit", "-q", "-m", msg)

            # rule/reactive: pure reactive (unhandled_world disabled)
            _run_git(tmp, "checkout", "-q", "-b", "rule/reactive", "t_min")
            uw_off = next(deepcopy(n) for n in T_MIN_NODES if n["name"] == "unhandled_world")
            uw_off["enabled"] = False
            write_node_file(tmp, uw_off)
            _run_git(tmp, "add", "nodes")
            _run_git(tmp, "commit", "-q", "-m", "rule/reactive: disable unhandled_world for reactive-only operation")

            # rule/learn-only: ext/learning + practice_due, unhandled_world disabled
            _run_git(tmp, "checkout", "-q", "-b", "rule/learn-only", "t_min")
            _run_git(tmp, "merge", "-q", "--no-edit", "ext/learning")
            write_node_file(tmp, uw_off)
            write_node_file(tmp, PRACTICE_DUE_NODE)
            _run_git(tmp, "add", "nodes")
            _run_git(tmp, "commit", "-q", "-m", "rule/learn-only: enable learning & practice_due without open world wakes")

            # rule/autonomous: wake_context + paced_own + intention_due + unhandled_world(under paced_own) + active_idle + ext/learning
            _run_git(tmp, "checkout", "-q", "-b", "rule/autonomous", "t_min")
            _run_git(tmp, "merge", "-q", "--no-edit", "ext/learning")
            for node in RULE_AUTONOMOUS_NODES:
                write_node_file(tmp, node)
            uw_paced = next(deepcopy(n) for n in T_MIN_NODES if n["name"] == "unhandled_world")
            uw_paced["parent"] = "paced_own"
            uw_paced["order"] = 300.0
            write_node_file(tmp, uw_paced)
            _run_git(tmp, "add", "nodes")
            _run_git(tmp, "commit", "-q", "-m", "rule/autonomous: add wake_context, paced_own, intention_due, active_idle")

            # agent/ghost-bot: organic native git merge of rule/autonomous + Ghost Bot capability extensions
            _run_git(tmp, "checkout", "-q", "-b", "agent/ghost-bot", "rule/autonomous")
            for ext_branch in ("ext/desktop", "ext/calendar", "ext/channels", "ext/plan-mode"):
                _run_git(tmp, "merge", "-q", "--no-edit", ext_branch)
            write_node_file(tmp, THOUGHT_MOMENTUM_NODE)
            write_node_file(tmp, PRACTICE_DUE_NODE)
            write_node_file(tmp, NATURAL_VOICE_NODE)
            write_node_file(tmp, CONVERSATIONAL_PRESENCE_NODE)
            write_node_file(tmp, ACTION_BEFORE_REPLY_NODE)
            write_node_file(tmp, COMMONS_SIDEBAR_QUIET_NODE)
            write_node_file(tmp, COMMONS_ETIQUETTE_NODE)
            for node in EXT_NEXTGEN_NODES:
                write_node_file(tmp, node)
            for node in EXT_BEFORE_STOP_NODES:
                write_node_file(tmp, node)
            _run_git(tmp, "add", "nodes")
            _run_git(tmp, "commit", "-q", "-m", "agent/ghost-bot: include thought_momentum, practice_due, natural_voice, conversational_presence, action_before_reply, and commons ergonomics")

            # Default living branch `main` starts at `agent/ghost-bot`
            _run_git(tmp, "checkout", "-q", "-b", "main", "agent/ghost-bot")
            # Pack objects into a single packfile so copying the seed template per identity is fast.
            _run_git(tmp, "gc", "-q", check=False)
            (tmp / ".ready").write_text("ok\n", encoding="utf-8")
            try:
                os.replace(tmp, cache_dir)
                _TEMPLATE_DIR = cache_dir
                return cache_dir
            except OSError:
                if (cache_dir / ".git").is_dir() and (cache_dir / ".ready").is_file():
                    rmtree_force(tmp, ignore_errors=True)
                    _TEMPLATE_DIR = cache_dir
                    return cache_dir
                _TEMPLATE_DIR = tmp
                return tmp
        except Exception:
            rmtree_force(tmp, ignore_errors=True)
            raise


def init_tree_repo(repo_dir: Path, *, initial_branch: str = "main") -> None:
    """Initialize `<identity>/tree/` as a real native Git repository from the cached seed
    (or pure-stdlib fallback if `git` is unavailable)."""
    if (repo_dir / "manifest.json").exists() and (repo_dir / "nodes").is_dir():
        return
    if git_available():
        template = _build_seed_template()
        if repo_dir.exists():
            from harness_agent.memory.state import rmtree_force
            rmtree_force(repo_dir)
        shutil.copytree(template, repo_dir, ignore=shutil.ignore_patterns(".ready"))
        if initial_branch and initial_branch != "main":
            _run_git(repo_dir, "checkout", "-q", initial_branch)
        return
    # Pure Python 3.11 stdlib fallback (no git binary installed)
    repo_dir.mkdir(parents=True, exist_ok=True)
    write_manifest(repo_dir, root="root")
    all_nodes: dict[str, dict[str, Any]] = {}
    for group in (
        T_MIN_NODES,
        EXT_DESKTOP_NODES,
        EXT_CHANNELS_NODES,
        EXT_CALENDAR_NODES,
        EXT_PLAN_MODE_NODES,
        EXT_LEARNING_NODES,
        RULE_AUTONOMOUS_NODES,
    ):
        for n in group:
            all_nodes[n["name"]] = deepcopy(n)
    all_nodes["unhandled_world"]["parent"] = "paced_own"
    all_nodes["unhandled_world"]["order"] = 300.0
    all_nodes[THOUGHT_MOMENTUM_NODE["name"]] = deepcopy(THOUGHT_MOMENTUM_NODE)
    all_nodes[PRACTICE_DUE_NODE["name"]] = deepcopy(PRACTICE_DUE_NODE)
    all_nodes[NATURAL_VOICE_NODE["name"]] = deepcopy(NATURAL_VOICE_NODE)
    all_nodes[CONVERSATIONAL_PRESENCE_NODE["name"]] = deepcopy(CONVERSATIONAL_PRESENCE_NODE)
    all_nodes[ACTION_BEFORE_REPLY_NODE["name"]] = deepcopy(ACTION_BEFORE_REPLY_NODE)
    all_nodes[COMMONS_SIDEBAR_QUIET_NODE["name"]] = deepcopy(COMMONS_SIDEBAR_QUIET_NODE)
    all_nodes[COMMONS_ETIQUETTE_NODE["name"]] = deepcopy(COMMONS_ETIQUETTE_NODE)
    for n in EXT_NEXTGEN_NODES:
        all_nodes[n["name"]] = deepcopy(n)
    for n in EXT_BEFORE_STOP_NODES:
        all_nodes[n["name"]] = deepcopy(n)
    for n in all_nodes.values():
        write_node_file(repo_dir, n)


def _read_packed_refs(git_dir: Path) -> dict[str, str]:
    packed = git_dir / "packed-refs"
    refs: dict[str, str] = {}
    if not packed.is_file():
        return refs
    try:
        for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("^"):
                continue
            parts = line.split(" ", 1)
            if len(parts) == 2:
                refs[parts[1].strip()] = parts[0].strip()
    except OSError:
        return refs
    return refs


def _resolve_ref(git_dir: Path, ref_name: str, depth: int = 0) -> str:
    if depth > 5 or not ref_name:
        return ""
    loose = git_dir / Path(*ref_name.split("/"))
    if loose.is_file():
        try:
            text = loose.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""
        if text.startswith("ref:"):
            return _resolve_ref(git_dir, text[4:].strip(), depth + 1)
        return text
    return _read_packed_refs(git_dir).get(ref_name, "")


def _validate_git_ref(value: str, label: str = "ref", *, allow_range: bool = False) -> str:
    """Validate a Git ref, branch, or tag argument to block option injection (leading `-`)
    and control/whitespace characters."""
    clean = str(value or "").strip()
    if not clean or len(clean) > 256:
        raise ValueError(f"invalid {label}: must be a non-empty Git ref")
    if clean.startswith("-"):
        raise ValueError(f"invalid {label}: must not start with '-'")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in clean):
        raise ValueError(f"invalid {label}: contains whitespace or control characters")
    if not allow_range and ".." in clean:
        raise ValueError(f"invalid {label}: '..' is not allowed")
    return clean


def _validate_git_remote(value: str) -> str:
    """Validate a Git remote name/URL against option injection and `ext::` helper execution."""
    clean = str(value or "").strip()
    if not clean or len(clean) > 512:
        raise ValueError("invalid remote: must be non-empty")
    if clean.startswith("-"):
        raise ValueError("invalid remote: must not start with '-'")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in clean):
        raise ValueError("invalid remote: contains whitespace or control characters")
    if clean.lower().startswith("ext::"):
        raise ValueError("invalid remote: ext:: transport is not allowed")
    return clean


class TreeGitRepo:
    """Thin, zero-wheel wrapper executing real native `git` commands over `<identity>/tree/`
    with atomic Invariant Gate verification on every branch/merge/rebase/pull transition.

    Read-only ref queries (`current_branch`, `head_sha`, `branches`) read `.git/` files
    directly via stdlib (0 subprocesses), and `log`/`status` memoize against exact
    `(head_sha, stat-fingerprint)` keys so UI polling and tests avoid redundant `git.exe` spawns."""

    def __init__(self, repo_dir: Path):
        self.dir = repo_dir
        self._log_cache: dict[tuple[str, int, bool, int], list[dict[str, Any]]] = {}
        self._count_cache: dict[str, int] = {}
        self._status_cache: tuple[tuple[Any, ...], list[str]] | None = None

    def is_repo(self) -> bool:
        return git_available() and (self.dir / ".git").is_dir()

    def _worktree_fingerprint(self) -> tuple[Any, ...]:
        """Exact stat fingerprint of manifest, nodes/*.json, and .git/index (<0.3ms)."""
        entries: list[tuple[Any, ...]] = [("head", self.head_sha())]
        for rel in (self.dir / "manifest.json", self.dir / ".git" / "index"):
            try:
                st = rel.stat()
                entries.append((rel.name, st.st_mtime_ns, st.st_size))
            except OSError:
                entries.append((rel.name, None, None))
        nodes_dir = self.dir / "nodes"
        if nodes_dir.is_dir():
            try:
                for p in sorted(nodes_dir.iterdir(), key=lambda x: x.name):
                    try:
                        st = p.stat()
                        entries.append((p.name, st.st_mtime_ns, st.st_size))
                    except OSError:
                        entries.append((p.name, None, None))
            except OSError:
                pass
        return tuple(entries)

    def head_sha(self, *, timeout: float | None = None) -> str:
        git_dir = self.dir / ".git"
        if not git_available() or not git_dir.is_dir():
            return ""
        head_file = git_dir / "HEAD"
        if head_file.is_file():
            try:
                text = head_file.read_text(encoding="utf-8", errors="replace").strip()
                if text.startswith("ref:"):
                    sha = _resolve_ref(git_dir, text[4:].strip())
                    if sha:
                        return sha
                elif len(text) >= 40 and all(c in "0123456789abcdefABCDEF" for c in text[:40]):
                    return text[:40]
            except OSError:
                pass
        kw = {"timeout": timeout} if timeout is not None else {}
        res = _run_git(self.dir, "rev-parse", "HEAD", check=False, **kw)
        return res.stdout.strip() if res.returncode == 0 else ""

    def current_branch(self, *, timeout: float | None = None) -> str:
        git_dir = self.dir / ".git"
        if not git_available() or not git_dir.is_dir():
            return "main"
        head_file = git_dir / "HEAD"
        if head_file.is_file():
            try:
                text = head_file.read_text(encoding="utf-8", errors="replace").strip()
                if text.startswith("ref: refs/heads/"):
                    return text[len("ref: refs/heads/"):]
                if text.startswith("ref:"):
                    ref = text[4:].strip()
                    return ref.rsplit("/", 1)[-1] or "HEAD"
                if text:
                    return text[:10]
            except OSError:
                pass
        kw = {"timeout": timeout} if timeout is not None else {}
        res = _run_git(self.dir, "symbolic-ref", "--short", "HEAD", check=False, **kw)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
        return self.head_sha(timeout=timeout)[:10] or "HEAD"

    def branches(self) -> list[str]:
        git_dir = self.dir / ".git"
        if not git_available() or not git_dir.is_dir():
            return ["main"]
        found: set[str] = set()
        heads_dir = git_dir / "refs" / "heads"
        if heads_dir.is_dir():
            for p in heads_dir.rglob("*"):
                if p.is_file():
                    found.add(p.relative_to(heads_dir).as_posix())
        for ref_name in _read_packed_refs(git_dir):
            if ref_name.startswith("refs/heads/"):
                found.add(ref_name[len("refs/heads/"):])
        if found:
            return sorted(found)
        res = _run_git(self.dir, "for-each-ref", "--format=%(refname:short)", "refs/heads", check=False)
        return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()] if res.returncode == 0 else []

    def status(self, *, timeout: float | None = None) -> dict[str, Any]:
        if not self.is_repo():
            return {"git": False, "branch": "main", "head": "", "clean": True, "dirty": []}
        fp = self._worktree_fingerprint()
        if self._status_cache is not None and self._status_cache[0] == fp:
            dirty = list(self._status_cache[1])
        else:
            kw = {"timeout": timeout} if timeout is not None else {}
            res = _run_git(self.dir, "--no-optional-locks", "status", "--porcelain", check=False, **kw)
            if res.returncode != 0:
                return {
                    "git": True,
                    "branch": self.current_branch(timeout=timeout),
                    "head": self.head_sha(timeout=timeout),
                    "clean": False,
                    "dirty": [],
                    "error": (res.stderr or res.stdout or f"git status failed (rc={res.returncode})").strip(),
                    "timed_out": res.returncode == 124,
                }
            dirty = [ln for ln in res.stdout.splitlines() if ln.strip()]
            self._status_cache = (self._worktree_fingerprint(), list(dirty))
        return {
            "git": True,
            "branch": self.current_branch(timeout=timeout),
            "head": self.head_sha(timeout=timeout),
            "clean": len(dirty) == 0,
            "dirty": dirty,
        }

    def commit_count(self) -> int:
        if not self.is_repo():
            return 0
        head = self.head_sha()
        if head and head in self._count_cache:
            return self._count_cache[head]
        res = _run_git(self.dir, "rev-list", "--count", "HEAD", check=False)
        if res.returncode != 0:
            return 0
        try:
            count = int((res.stdout or "").strip())
        except ValueError:
            return 0
        if head:
            if len(self._count_cache) > 64:
                self._count_cache.clear()
            self._count_cache[head] = count
        return count

    def log(self, limit: int = 20, *, include_nodes: bool = False, offset: int = 0) -> list[dict[str, Any]]:
        if not self.is_repo():
            return []
        eff_limit = max(1, min(100, int(limit)))
        head = self.head_sha()
        offset = max(0, int(offset))
        cache_key = (head, eff_limit, bool(include_nodes), offset)
        page_args = (f"-n{eff_limit}", f"--skip={offset}")
        if head and cache_key in self._log_cache:
            return [
                {**r, **({"nodes": list(r["nodes"])} if "nodes" in r else {})}
                for r in self._log_cache[cache_key]
            ]
        rows: list[dict[str, Any]] = []
        if include_nodes:
            marker = "@@HARNESS_COMMIT@@"
            fmt = f"{marker}%H%x1f%h%x1f%an%x1f%ai%x1f%s"
            # Match commit_diff: a merge changes the paths relative to its first parent.
            res = _run_git(
                self.dir, "log", *page_args, "--name-only", "--diff-merges=first-parent",
                f"--format={fmt}", head or "HEAD", "--", check=False,
            )
            cur: dict[str, Any] | None = None
            for raw in res.stdout.split("\n"):
                line = raw.rstrip("\r")
                if not line:
                    continue
                if line.startswith(marker):
                    parts = line[len(marker):].split("\x1f")
                    if len(parts) == 5:
                        cur = {
                            "sha": parts[0],
                            "short": parts[1],
                            "author": parts[2],
                            "date": parts[3],
                            "message": parts[4],
                            "nodes": [],
                        }
                        rows.append(cur)
                    else:
                        cur = None
                elif cur is not None:
                    norm = line.strip().replace("\\", "/")
                    if norm.startswith("nodes/") and norm.endswith(".json"):
                        stem = norm[len("nodes/"):-len(".json")]
                        if stem and stem not in cur["nodes"]:
                            cur["nodes"].append(stem)
        else:
            fmt = "%H%x1f%h%x1f%an%x1f%ai%x1f%s"
            res = _run_git(self.dir, "log", *page_args, f"--format={fmt}", head or "HEAD", "--", check=False)
            for line in res.stdout.splitlines():
                parts = line.split("\x1f")
                if len(parts) == 5:
                    rows.append({"sha": parts[0], "short": parts[1], "author": parts[2], "date": parts[3], "message": parts[4]})
        if head:
            if len(self._log_cache) > 32:
                self._log_cache.clear()
            self._log_cache[cache_key] = [
                {**r, **({"nodes": list(r["nodes"])} if "nodes" in r else {})}
                for r in rows
            ]
        return rows

    def commit_diff(self, ref: str) -> str:
        if not self.is_repo():
            return ""
        clean = _validate_git_ref(ref, "ref")
        res = _run_git(self.dir, "show", "--no-color", "--first-parent", "-m", "--stat", "--patch", clean, "--", check=False)
        if res.returncode != 0:
            raise ValueError((res.stderr or res.stdout or f"git show failed for {clean}").strip())
        return res.stdout

    def diff(self, ref_a: str | None = None, ref_b: str | None = None) -> str:
        if not self.is_repo():
            return ""
        args = ["diff"]
        if ref_a and ref_b:
            a = _validate_git_ref(ref_a, "ref_a")
            b = _validate_git_ref(ref_b, "ref_b")
            args.append(f"{a}..{b}")
        elif ref_a:
            args.append(_validate_git_ref(ref_a, "ref_a", allow_range=True))
        args.append("--")
        res = _run_git(self.dir, *args, check=False)
        return res.stdout

    def commit_all(self, message: str, *, author: str = "agent", paths: list[str] | None = None) -> str:
        """Stage touched paths (or `manifest.json` + `nodes`) and create one native Git commit
        using at most 2 git subprocesses (`add` + `commit`)."""
        if not self.is_repo():
            return ""
        if paths:
            _run_git(self.dir, "add", "-A", "--", *paths)
        else:
            _run_git(self.dir, "add", "-A", "manifest.json", "nodes")
        author_name = {"owner": "Owner", "system": "Harness System"}.get(author, "Harness Agent")
        res = _run_git(self.dir, "commit", "-q", "-m", message, author_name=author_name, check=False)
        if res.returncode != 0:
            combined = (res.stdout + "\n" + res.stderr).lower()
            if "nothing to commit" not in combined and "no changes added" not in combined:
                raise RuntimeError((res.stderr or res.stdout).strip())
        self._status_cache = None
        return self.head_sha()

    def restore_worktree(self) -> None:
        """Discard uncommitted working-tree changes in `manifest.json` / `nodes/` (used on batch rollback)."""
        if not self.is_repo():
            return
        _run_git(self.dir, "checkout", "-q", "--", "manifest.json", "nodes", check=False)
        _run_git(self.dir, "clean", "-fdq", "nodes", check=False)
        self._status_cache = None

    def branch(self, name: str, *, start_point: str | None = None, delete: bool = False) -> dict[str, Any]:
        if not self.is_repo():
            raise RuntimeError("git repository not available")
        clean_name = _validate_git_ref(name, "branch")
        if delete:
            res = _run_git(self.dir, "branch", "-D", "--", clean_name, check=False)
            if res.returncode != 0:
                raise ValueError((res.stderr or res.stdout).strip())
            return {"deleted": clean_name, "branches": self.branches()}
        args = ["branch", "--", clean_name]
        if start_point:
            args.append(_validate_git_ref(start_point, "start_point"))
        res = _run_git(self.dir, *args, check=False)
        if res.returncode != 0:
            raise ValueError((res.stderr or res.stdout).strip())
        return {"created": clean_name, "branches": self.branches()}

    def _conflicted_files(self) -> list[str]:
        res = _run_git(self.dir, "diff", "--name-only", "--diff-filter=U", check=False)
        return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]

    def checkout(
        self,
        ref: str,
        *,
        create: bool = False,
        start_point: str | None = None,
        validator: Callable[[dict[str, dict[str, Any]]], None] | None = None,
    ) -> dict[str, Any]:
        if not self.is_repo():
            raise RuntimeError("git repository not available")
        clean_ref = _validate_git_ref(ref, "ref")
        clean_start = _validate_git_ref(start_point, "start_point") if start_point else None
        prev_branch = self.current_branch()
        prev_sha = self.head_sha()
        args = (
            ["checkout", "-q", "-b", clean_ref] + ([clean_start] if clean_start else [])
            if create
            else ["checkout", "-q", clean_ref]
        )
        res = _run_git(self.dir, *args, check=False)
        if res.returncode != 0:
            raise ValueError((res.stderr or res.stdout).strip())
        if validator is not None:
            try:
                _, nodes = load_nodes_from_dir(self.dir)
                validator(nodes)
            except Exception as err:
                _run_git(self.dir, "checkout", "-q", prev_branch or prev_sha, check=False)
                if create:
                    _run_git(self.dir, "branch", "-D", "--", clean_ref, check=False)
                raise ValueError(f"invariant gate rejected checkout of {clean_ref!r}: {err}") from None
        return {"branch": self.current_branch(), "head": self.head_sha()}

    def merge(
        self,
        source_ref: str,
        *,
        strategy_option: str | None = None,
        validator: Callable[[dict[str, dict[str, Any]]], None] | None = None,
    ) -> dict[str, Any]:
        """Native Git merge (default: Fast-Forward when linear, standard 3-way merge when diverged).
        On real conflict, cleanly aborts to leave the live tree uncorrupted and returns structured
        conflict details; on clean merge, enforces Invariant Gate before keeping the merge."""
        if not self.is_repo():
            raise RuntimeError("git repository not available")
        clean_source = _validate_git_ref(source_ref, "source_ref")
        prev_sha = self.head_sha()
        args = ["merge", "--no-edit"]
        if strategy_option in ("ours", "theirs"):
            args += ["-X", strategy_option]
        args.append(clean_source)
        res = _run_git(self.dir, *args, check=False)
        if res.returncode != 0:
            conflicts = self._conflicted_files()
            _run_git(self.dir, "merge", "--abort", check=False)
            if conflicts:
                return {"ok": False, "conflict": True, "conflicts": conflicts, "detail": (res.stdout + "\n" + res.stderr).strip()}
            raise ValueError((res.stderr or res.stdout).strip())
        if validator is not None:
            try:
                _, nodes = load_nodes_from_dir(self.dir)
                validator(nodes)
            except Exception as err:
                _run_git(self.dir, "reset", "--hard", prev_sha, check=False)
                raise ValueError(f"invariant gate rejected merge of {clean_source!r}: {err}") from None
        return {"ok": True, "merged": clean_source, "branch": self.current_branch(), "head": self.head_sha()}

    def rebase(
        self,
        onto_ref: str,
        *,
        validator: Callable[[dict[str, dict[str, Any]]], None] | None = None,
    ) -> dict[str, Any]:
        """Native Git rebase onto `onto_ref`, preserving individual growth commits on a new base."""
        if not self.is_repo():
            raise RuntimeError("git repository not available")
        clean_onto = _validate_git_ref(onto_ref, "onto_ref")
        prev_sha = self.head_sha()
        res = _run_git(self.dir, "rebase", clean_onto, check=False)
        if res.returncode != 0:
            conflicts = self._conflicted_files()
            _run_git(self.dir, "rebase", "--abort", check=False)
            if conflicts:
                return {"ok": False, "conflict": True, "conflicts": conflicts, "detail": (res.stdout + "\n" + res.stderr).strip()}
            raise ValueError((res.stderr or res.stdout).strip())
        if validator is not None:
            try:
                _, nodes = load_nodes_from_dir(self.dir)
                validator(nodes)
            except Exception as err:
                _run_git(self.dir, "reset", "--hard", prev_sha, check=False)
                raise ValueError(f"invariant gate rejected rebase onto {clean_onto!r}: {err}") from None
        return {"ok": True, "rebased_onto": clean_onto, "branch": self.current_branch(), "head": self.head_sha()}

    def cherry_pick(
        self,
        commit_ref: str,
        *,
        validator: Callable[[dict[str, dict[str, Any]]], None] | None = None,
    ) -> dict[str, Any]:
        """Native Git cherry-pick of a single subtree evolution commit."""
        if not self.is_repo():
            raise RuntimeError("git repository not available")
        clean_commit = _validate_git_ref(commit_ref, "commit_ref")
        prev_sha = self.head_sha()
        res = _run_git(self.dir, "cherry-pick", clean_commit, check=False)
        if res.returncode != 0:
            conflicts = self._conflicted_files()
            _run_git(self.dir, "cherry-pick", "--abort", check=False)
            if conflicts:
                return {"ok": False, "conflict": True, "conflicts": conflicts, "detail": (res.stdout + "\n" + res.stderr).strip()}
            raise ValueError((res.stderr or res.stdout).strip())
        if validator is not None:
            try:
                _, nodes = load_nodes_from_dir(self.dir)
                validator(nodes)
            except Exception as err:
                _run_git(self.dir, "reset", "--hard", prev_sha, check=False)
                raise ValueError(f"invariant gate rejected cherry-pick {clean_commit!r}: {err}") from None
        return {"ok": True, "cherry_picked": clean_commit, "head": self.head_sha()}

    def revert(
        self,
        commit_ref: str,
        *,
        validator: Callable[[dict[str, dict[str, Any]]], None] | None = None,
    ) -> dict[str, Any]:
        if not self.is_repo():
            raise RuntimeError("git repository not available")
        clean_commit = _validate_git_ref(commit_ref, "commit_ref")
        prev_sha = self.head_sha()
        res = _run_git(self.dir, "revert", "--no-edit", clean_commit, check=False)
        if res.returncode != 0:
            _run_git(self.dir, "revert", "--abort", check=False)
            raise ValueError((res.stderr or res.stdout).strip())
        if validator is not None:
            try:
                _, nodes = load_nodes_from_dir(self.dir)
                validator(nodes)
            except Exception as err:
                _run_git(self.dir, "reset", "--hard", prev_sha, check=False)
                raise ValueError(f"invariant gate rejected revert of {clean_commit!r}: {err}") from None
        return {"ok": True, "reverted": clean_commit, "head": self.head_sha()}

    def create_tag(self, tag_name: str, message: str = "") -> dict[str, Any]:
        """Create an immutable Git tag pointing at current HEAD (used for pre-upgrade backups)."""
        clean_tag = _validate_git_ref(tag_name, "tag_name")
        if not self.is_repo():
            return {"ok": False, "git": False, "tag": clean_tag}
        args = ["tag", "-a", "-m", message or f"backup {clean_tag}", "--", clean_tag] if message else ["tag", "--", clean_tag]
        res = _run_git(self.dir, *args, check=False)
        if res.returncode != 0:
            raise ValueError((res.stderr or res.stdout).strip())
        return {"ok": True, "git": True, "tag": clean_tag, "head": self.head_sha()}

    def list_tags(self, prefix: str = "") -> list[str]:
        if not self.is_repo():
            return []
        clean_prefix = str(prefix or "").strip()
        if clean_prefix:
            clean_prefix = _validate_git_ref(clean_prefix, "prefix")
            args = ["tag", "--list", "--", f"{clean_prefix}*"]
        else:
            args = ["tag", "--list"]
        res = _run_git(self.dir, *args, check=False)
        if res.returncode != 0:
            return []
        return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]

    def reset(
        self,
        ref: str,
        *,
        validator: Callable[[dict[str, dict[str, Any]]], None] | None = None,
    ) -> dict[str, Any]:
        if not self.is_repo():
            raise RuntimeError("git repository not available")
        clean_ref = _validate_git_ref(ref, "ref")
        prev_sha = self.head_sha()
        res = _run_git(self.dir, "reset", "--hard", clean_ref, "--", check=False)
        if res.returncode != 0:
            raise ValueError((res.stderr or res.stdout).strip())
        if validator is not None:
            try:
                _, nodes = load_nodes_from_dir(self.dir)
                validator(nodes)
            except Exception as err:
                _run_git(self.dir, "reset", "--hard", prev_sha, check=False)
                raise ValueError(f"invariant gate rejected reset to {clean_ref!r}: {err}") from None
        return {"ok": True, "reset": clean_ref, "head": self.head_sha()}

    def pull(
        self,
        remote: str = "origin",
        branch: str | None = None,
        *,
        validator: Callable[[dict[str, dict[str, Any]]], None] | None = None,
    ) -> dict[str, Any]:
        """Pull remote updates with load-time Invariant Gate protection (Theorem 4.5)."""
        if not self.is_repo():
            raise RuntimeError("git repository not available")
        clean_remote = _validate_git_remote(remote)
        clean_branch = _validate_git_ref(branch, "branch") if branch else None
        prev_sha = self.head_sha()
        args = ["pull", "--no-edit", "--", clean_remote] + ([clean_branch] if clean_branch else [])
        res = _run_git(self.dir, *args, check=False)
        if res.returncode != 0:
            conflicts = self._conflicted_files()
            _run_git(self.dir, "merge", "--abort", check=False)
            if conflicts:
                return {"ok": False, "conflict": True, "conflicts": conflicts, "detail": (res.stdout + "\n" + res.stderr).strip()}
            raise ValueError((res.stderr or res.stdout).strip())
        if validator is not None:
            try:
                _, nodes = load_nodes_from_dir(self.dir)
                validator(nodes)
            except Exception as err:
                _run_git(self.dir, "reset", "--hard", prev_sha, check=False)
                raise ValueError(f"invariant gate rejected pull from {clean_remote!r}: {err}") from None
        return {"ok": True, "head": self.head_sha(), "branch": self.current_branch()}
