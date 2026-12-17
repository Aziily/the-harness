"""Aggregate Overview snapshot endpoint (`GET /api/app/overview`).

Combines real existing backend state for a chat into a single collapsible Overview panel:
- workspace (project, folder, git branch/dirty count; zero errors in non-git workspaces)
- tools (Review/Changes, Files, Terminal, Plugins/Customizations, plus Browser when active)
- background_tasks (running/queued turns, active session pending task, and active host sessions)
- goals (pending intentions from `life.intentions` (`what`), and plan artifact checklist items)
- artifacts (local Markdown artifacts from `host.artifacts`)
- pull_requests (optional non-blocking cached local `gh` PR list; empty on non-git workspaces)
- context (`input_tokens` -> `used`, `window` -> `limit`, mode, model)
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

from harness.sdk import hidden_window_kwargs

_PR_CACHE_TTL = 60.0
_PR_CACHE: dict[str, tuple[float, list[dict]]] = {}
_PR_INFLIGHT: set[str] = set()
_PR_LOCK = threading.Lock()
_GIT_LOCAL_TTL = 4.0
_GIT_SSH_TTL = 12.0
_GIT_CACHE: dict[str, tuple[float, dict]] = {}
_GIT_INFLIGHT: set[str] = set()
_GIT_LOCK = threading.Lock()
_EMPTY_GIT = {"is_git": False, "branch": "", "dirty_count": 0, "diff_added": 0, "diff_removed": 0}
_CHECKLIST_RE = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+(.+?)\s*$")
_ENDED_STATUSES = {"ENDED", "DONE", "CLOSED", "FAILED", "CANCELLED", "STOPPED"}


def _one(body, key, default=None):
    val = body.get(key, default)
    return val[0] if isinstance(val, list) else val


def _truthy(val) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _git_quick(folder: Path, *args: str, timeout: float = 2.5) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", "-C", str(folder), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            **hidden_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _parse_branch_header(header: str) -> str:
    """Parse the `## ...` header line from `git status --porcelain -b`."""
    if not header.startswith("## "):
        return ""
    body = header[3:].strip()
    if not body or body.startswith("HEAD ("):
        return ""
    for prefix in ("No commits yet on ", "Initial commit on "):
        if body.startswith(prefix):
            return body[len(prefix):].strip()
    if "..." in body:
        return body.split("...", 1)[0].strip()
    return body.split(" ", 1)[0].strip()


def _git_info(folder: Path | None) -> dict:
    if folder is None or not folder.is_dir():
        return dict(_EMPTY_GIT)
    st = _git_quick(folder, "status", "--porcelain", "-b", "-uall")
    if st is None or st.returncode != 0:
        return dict(_EMPTY_GIT)
    raw_lines = st.stdout.splitlines()
    branch = ""
    status_lines = raw_lines
    if raw_lines and raw_lines[0].startswith("## "):
        branch = _parse_branch_header(raw_lines[0])
        status_lines = raw_lines[1:]
    st_lines = [
        ln for ln in status_lines
        if len(ln) >= 4 and not ln[3:].strip().strip('"').endswith("/")
    ]
    dirty = len(st_lines)
    added = removed = 0
    if dirty:
        if any(not ln.startswith("?? ") for ln in st_lines):
            ns = _git_quick(folder, "diff", "HEAD", "--numstat")
            if ns is None or ns.returncode != 0:
                ns = _git_quick(folder, "diff", "--numstat")
            if ns and ns.returncode == 0:
                for ln in ns.stdout.splitlines():
                    parts = ln.split("\t")
                    if len(parts) >= 2:
                        if parts[0].isdigit():
                            added += int(parts[0])
                        if parts[1].isdigit():
                            removed += int(parts[1])
        # Count lines of untracked text files (capped for speed)
        untracked = [ln[3:].strip().strip('"') for ln in st_lines if ln.startswith("?? ")][:20]
        for rel in untracked:
            p = folder / rel
            if p.is_file() and not p.is_symlink():
                try:
                    raw = p.read_bytes()[:65536]
                    if b"\x00" not in raw[:2048]:
                        added += len(raw.splitlines())
                except OSError:
                    pass
    return {"is_git": True, "branch": branch, "dirty_count": dirty, "diff_added": added, "diff_removed": removed}


def _cached_git_info(folder: Path | None, *, force: bool = False) -> tuple[dict, bool]:
    """Cached local git status with stale-while-revalidate; cold miss runs synchronously."""
    if folder is None:
        return dict(_EMPTY_GIT), False
    try:
        key = f"local:{folder.resolve()}"
    except OSError:
        key = f"local:{folder}"
    now = time.monotonic()
    with _GIT_LOCK:
        cached = _GIT_CACHE.get(key)
        if cached and not force and (now - cached[0]) < _GIT_LOCAL_TTL:
            return dict(cached[1]), False
        if cached is not None:
            if key not in _GIT_INFLIGHT:
                _GIT_INFLIGHT.add(key)

                def _refresh():
                    try:
                        data = _git_info(folder)
                    except Exception:
                        data = dict(cached[1])
                    with _GIT_LOCK:
                        _GIT_CACHE[key] = (time.monotonic(), dict(data))
                        _GIT_INFLIGHT.discard(key)

                threading.Thread(target=_refresh, name="overview-git-refresh", daemon=True).start()
            return dict(cached[1]), True
    data = _git_info(folder)
    with _GIT_LOCK:
        _GIT_CACHE[key] = (time.monotonic(), dict(data))
    return dict(data), False


def _fetch_prs_sync(folder: Path) -> list[dict]:
    if not shutil.which("gh"):
        return []
    try:
        res = subprocess.run(
            ["gh", "pr", "list", "--limit", "20", "--json", "number,title,state,isDraft,url,headRefName"],
            cwd=str(folder),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4.0,
            stdin=subprocess.DEVNULL,
            **hidden_window_kwargs(),
        )
        if res.returncode != 0 or not res.stdout.strip():
            return []
        rows = json.loads(res.stdout)
        if not isinstance(rows, list):
            return []
        return [
            {
                "number": r.get("number"),
                "title": str(r.get("title") or ""),
                "state": str(r.get("state") or "OPEN"),
                "draft": bool(r.get("isDraft")),
                "url": str(r.get("url") or ""),
                "branch": str(r.get("headRefName") or ""),
            }
            for r in rows
            if isinstance(r, dict)
        ]
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def _cached_prs_with_state(
    folder: Path | None, *, is_git: bool, fetcher=None, force: bool = False
) -> tuple[list[dict], bool]:
    """Non-blocking cached PR lookup returning `(rows, pending)`."""
    if not is_git or folder is None:
        return [], False
    key = str(folder.resolve())
    now = time.monotonic()
    with _PR_LOCK:
        cached = _PR_CACHE.get(key)
        if cached and not force and (now - cached[0]) < _PR_CACHE_TTL:
            return list(cached[1]), False
        if key not in _PR_INFLIGHT:
            _PR_INFLIGHT.add(key)

            def _refresh():
                try:
                    rows = (fetcher or _fetch_prs_sync)(folder)
                except (OSError, ValueError, subprocess.SubprocessError):
                    rows = []
                with _PR_LOCK:
                    _PR_CACHE[key] = (time.monotonic(), rows)
                    _PR_INFLIGHT.discard(key)

            threading.Thread(target=_refresh, name="overview-pr-refresh", daemon=True).start()
        return (list(cached[1]) if cached else []), True


def _cached_prs(folder: Path | None, *, is_git: bool, fetcher=None) -> list[dict]:
    """Non-blocking cached PR lookup: returns cached rows immediately, refreshes in background."""
    rows, _ = _cached_prs_with_state(folder, is_git=is_git, fetcher=fetcher)
    return rows


def _collect_background_tasks(server, life, chat_id: str) -> list[dict]:
    tasks: list[dict] = []
    seen: set[str] = set()
    if life is not None:
        # 1. Running/queued jobs in this chat
        if callable(getattr(life, "queue", None)):
            try:
                q = life.queue(chat_id)
            except ValueError:
                q = None
            if isinstance(q, dict):
                running = q.get("running")
                if isinstance(running, dict):
                    tid = str(running.get("id") or f"run-{chat_id}")
                    seen.add(tid)
                    tasks.append({
                        "id": tid,
                        "title": str(running.get("text") or "Running turn")[:100],
                        "status": "running",
                        "kind": "turn",
                    })
                for item in q.get("queued") or ():
                    if isinstance(item, dict):
                        tid = str(item.get("id") or "")
                        if tid and tid not in seen:
                            seen.add(tid)
                            tasks.append({
                                "id": tid,
                                "title": str(item.get("text") or "Queued message")[:100],
                                "status": "queued",
                                "kind": "queue",
                            })
        # 2. Active task in this chat's real session pending state (`life.sessions[chat_id].state["pending"]`)
        sessions_map = getattr(life, "sessions", None)
        if isinstance(sessions_map, dict):
            session = sessions_map.get(chat_id)
            state = getattr(session, "state", None) if session is not None else None
            pending = state.get("pending") if isinstance(state, dict) else None
            if isinstance(pending, dict) and pending.get("run"):
                tid = str(pending["run"])
                if tid not in seen:
                    seen.add(tid)
                    title = str(pending.get("goal") or pending.get("send") or pending.get("title") or tid)[:100]
                    tasks.append({
                        "id": tid,
                        "title": title,
                        "status": "running",
                        "kind": "task",
                    })
    # 3. Active host conversations/sessions (`server.conversations.sessions()`)
    convs = getattr(server, "conversations", None)
    if convs is not None and callable(getattr(convs, "sessions", None)):
        for sess in convs.sessions() or ():
            if not isinstance(sess, dict):
                continue
            status = str(sess.get("status") or "")
            if status.upper() in _ENDED_STATUSES:
                continue
            tid = str(sess.get("id") or sess.get("run") or "")
            if tid and tid not in seen:
                seen.add(tid)
                tasks.append({
                    "id": tid,
                    "title": str(sess.get("title") or tid)[:100],
                    "status": status.lower() or "running",
                    "kind": "session",
                })
    return tasks


def _collect_goals(life, chat_id: str, artifacts_dir: Path | None) -> list[dict]:
    goals: list[dict] = []
    if life is not None:
        for item in getattr(life, "intentions", None) or ():
            if not isinstance(item, dict):
                continue
            if item.get("chat") not in (None, chat_id):
                continue
            if item.get("done") or item.get("cancelled"):
                continue
            text = str(item.get("what") or "").strip()
            if text:
                goals.append({"text": text[:140], "done": False, "source": "intention"})
    # Parse markdown checklists from plan artifacts if present
    if artifacts_dir is not None and artifacts_dir.is_dir():
        for name in ("task.md", "implementation_plan.md"):
            art = artifacts_dir / name
            if not art.is_file() or art.is_symlink():
                continue
            try:
                for line in art.read_text(encoding="utf-8", errors="replace").splitlines()[:200]:
                    m = _CHECKLIST_RE.match(line)
                    if m:
                        goals.append({
                            "text": m.group(2).strip()[:140],
                            "done": m.group(1).lower() == "x",
                            "source": name,
                        })
            except OSError:
                continue
            if any(g["source"] == name for g in goals):
                break
    return goals[:20]


def _browser_is_active(life, chat_id: str, meta: dict) -> bool:
    if life is None:
        return False
    place_id = meta.get("place")
    places = getattr(life, "places", None) or {}
    if place_id and place_id in places:
        if getattr(places[place_id], "kind", None) == "browser":
            return True
    if any(getattr(pl, "kind", None) == "browser" for pl in places.values()):
        return True
    chats = getattr(life, "chats", None)
    if chats is not None:
        if callable(getattr(chats, "has_browser_activity", None)):
            try:
                if chats.has_browser_activity(chat_id, limit=50):
                    return True
            except (OSError, ValueError):
                pass
        elif callable(getattr(chats, "read", None)):
            try:
                recent = chats.read(chat_id, after=0, limit=50, slim=True)
            except (OSError, ValueError):
                recent = ()
            if any(str(r.get("verb") or "").startswith("browser.") for r in recent):
                return True
    return False


def _cached_ssh_prs_with_state(ssh_row: dict, *, is_git: bool, force: bool = False) -> tuple[list[dict], bool]:
    """Non-blocking cached PR lookup on a remote SSH repository."""
    if not is_git or not ssh_row:
        return [], False
    from harness.sdk import ssh as harness_ssh

    key = f"ssh://{ssh_row.get('target')}:{ssh_row.get('port') or ''}:{ssh_row.get('folder') or '~'}"
    now = time.monotonic()
    with _PR_LOCK:
        cached = _PR_CACHE.get(key)
        if cached and not force and (now - cached[0]) < _PR_CACHE_TTL:
            return list(cached[1]), False
        if key not in _PR_INFLIGHT:
            _PR_INFLIGHT.add(key)

            def _refresh():
                try:
                    got = harness_ssh.POOL.get(ssh_row).call("prs", {"root": ssh_row.get("folder", "~")}, timeout=8.0)
                    rows = list(got.get("prs") or [])
                except Exception:
                    rows = []
                with _PR_LOCK:
                    _PR_CACHE[key] = (time.monotonic(), rows)
                    _PR_INFLIGHT.discard(key)

            threading.Thread(target=_refresh, name="overview-ssh-pr-refresh", daemon=True).start()
        return (list(cached[1]) if cached else []), True


def _ssh_git_info(ssh_row: dict) -> tuple[dict, str]:
    try:
        from harness.sdk import ssh as harness_ssh

        got = harness_ssh.POOL.get(ssh_row).call("git_info", {"root": ssh_row.get("folder", "~")}, timeout=6.0)
        return {
            "is_git": bool(got.get("is_git")),
            "branch": str(got.get("branch") or ""),
            "dirty_count": int(got.get("dirty_count") or 0),
            "diff_added": int(got.get("diff_added") or 0),
            "diff_removed": int(got.get("diff_removed") or 0),
        }, ""
    except Exception as err:
        return dict(_EMPTY_GIT), str(err)


def _cached_ssh_git_info(ssh_row: dict, *, force: bool = False) -> tuple[dict, bool]:
    """Non-blocking cached SSH git status: cold miss or stale refresh returns `git_pending=True`."""
    if not ssh_row:
        return dict(_EMPTY_GIT), False
    key = f"ssh://{ssh_row.get('target')}:{ssh_row.get('port') or ''}:{ssh_row.get('folder') or '~'}"
    now = time.monotonic()
    with _GIT_LOCK:
        cached = _GIT_CACHE.get(key)
        if cached and not force and (now - cached[0]) < _GIT_SSH_TTL:
            return dict(cached[1]), False
        if key not in _GIT_INFLIGHT:
            _GIT_INFLIGHT.add(key)

            def _refresh():
                try:
                    data, _err = _ssh_git_info(ssh_row)
                except Exception:
                    data = dict(_EMPTY_GIT)
                with _GIT_LOCK:
                    _GIT_CACHE[key] = (time.monotonic(), dict(data))
                    _GIT_INFLIGHT.discard(key)

            threading.Thread(target=_refresh, name="overview-ssh-git-refresh", daemon=True).start()
        if cached is not None:
            return dict(cached[1]), True
        return dict(_EMPTY_GIT), True


def _read_context_summary(life, chat_id: str) -> dict:
    if life is None:
        return {}
    if callable(getattr(life, "context_summary", None)):
        try:
            return life.context_summary(chat_id) or {}
        except ValueError:
            return {}
    sessions = getattr(life, "sessions", None)
    if isinstance(sessions, dict):
        sess = sessions.get(chat_id)
        state = getattr(sess, "state", None) if sess is not None else None
        last = state.get("context") if isinstance(state, dict) else None
        if isinstance(last, dict):
            ctx_tokens = last.get("context_tokens") if "context_tokens" in last else last.get("input_tokens")
            return {
                "context_tokens": ctx_tokens,
                "input_tokens": ctx_tokens,
                "window": last.get("window"),
                "model": last.get("model"),
                "source": last.get("source"),
                "external": bool(last.get("external")),
            }
    return {}


def overview(server, body):
    """GET /api/app/overview?identity=<id>&chat=<chat>."""
    from . import host as app_host

    identity_arg = _one(body, "identity")
    chat_id = str(_one(body, "chat") or "main").strip() or "main"
    force_refresh = _truthy(_one(body, "refresh")) or _truthy(_one(body, "force"))
    row = app_host._identity_row(server, identity_arg)
    identity_id = row["id"]
    life = app_host._life(server, identity_id)

    meta = {}
    if life is not None:
        try:
            meta = life.chats.meta(chat_id)
        except (OSError, ValueError):
            meta = {}

    ssh_row = app_host._place_ssh(server, identity_id, chat_id)
    folder = None if ssh_row is not None else app_host._place_folder(server, identity_id, chat_id)
    git_pending = False
    if ssh_row is not None:
        if _ssh_git_info is _ORIGINAL_SSH_GIT_INFO:
            git, git_pending = _cached_ssh_git_info(ssh_row, force=force_refresh)
        else:
            git, _ssh_error = _ssh_git_info(ssh_row)
    elif _git_info is _ORIGINAL_GIT_INFO:
        git, git_pending = _cached_git_info(folder, force=force_refresh)
    else:
        git = _git_info(folder)
    place = (getattr(life, "places", None) or {}).get(meta.get("place")) if life is not None and meta.get("place") else None
    project_name = ""
    if place is not None:
        prow = getattr(place, "row", None) or {}
        project_name = str(prow.get("title") or prow.get("id") or "")
        for prefix in ("folder · ", "ssh · "):
            project_name = project_name.removeprefix(prefix)
        project_name = project_name.strip()
    if not project_name and ssh_row is not None:
        project_name = str(ssh_row.get("title") or "").removeprefix("ssh · ").strip() or (
            f"{ssh_row.get('target')}:{ssh_row.get('folder') or '~'}"
        )
    if not project_name and folder is not None:
        project_name = folder.name
    folder_display = (
        f"ssh://{ssh_row.get('target')}:{ssh_row.get('folder') or '~'}"
        if ssh_row is not None
        else (str(folder) if folder else "")
    )

    try:
        artifacts_dir = app_host._artifacts_dir_from_row(row, chat_id)
    except ValueError:
        artifacts_dir = None

    try:
        artifacts_list = app_host._list_artifacts(artifacts_dir) if artifacts_dir is not None else []
    except (OSError, ValueError):
        artifacts_list = []

    browser_active = _browser_is_active(life, chat_id, meta)
    tools = [
        {"id": "changes", "label": "Review / Changes", "available": bool((folder or ssh_row) and git["is_git"]), "badge": git["dirty_count"]},
        {"id": "files", "label": "Files", "available": bool(folder or ssh_row)},
        {"id": "terminal", "label": "Terminal", "available": True},
        {"id": "plugins", "label": "Plugins", "available": True},
    ]
    if browser_active:
        tools.append({"id": "browser", "label": "Browser", "available": True, "active": True})

    ctx = _read_context_summary(life, chat_id)

    # Preserve `_cached_prs` patch point for tests while exposing cold-cache/stale-refresh pending state
    if ssh_row is not None:
        if _cached_prs is _ORIGINAL_CACHED_PRS:
            prs, prs_pending = _cached_ssh_prs_with_state(ssh_row, is_git=git["is_git"], force=force_refresh)
        else:
            prs, prs_pending = _cached_prs(None, is_git=git["is_git"]), False
    elif _cached_prs is _ORIGINAL_CACHED_PRS:
        prs, prs_pending = _cached_prs_with_state(folder, is_git=git["is_git"], force=force_refresh)
    else:
        prs, prs_pending = _cached_prs(folder, is_git=git["is_git"]), False

    try:
        from . import preview as _preview

        preview_services = _preview.manager_for(server).list_previews(identity=identity_id)["services"]
    except Exception:
        preview_services = []

    branch = (meta.get("copy") or {}).get("branch") or git["branch"]
    return {
        "identity": identity_id,
        "chat": chat_id,
        "workspace": {
            "project": project_name,
            "folder": folder_display,
            "branch": branch,
            "isolation": meta.get("isolation"),
            "is_git": git["is_git"],
            "dirty_count": git["dirty_count"],
            "diff_added": git["diff_added"],
            "diff_removed": git["diff_removed"],
            "ssh": bool(ssh_row),
            "ssh_target": str(ssh_row.get("target") or "") if ssh_row is not None else "",
        },
        "tools": tools,
        "background_tasks": _collect_background_tasks(server, life, chat_id),
        "previews": preview_services,
        "goals": _collect_goals(life, chat_id, artifacts_dir),
        "artifacts": artifacts_list,
        "pull_requests": prs,
        "pull_requests_pending": prs_pending,
        "git_pending": git_pending,
        "context": {
            "used": int((ctx.get("context_tokens") if "context_tokens" in ctx else ctx.get("input_tokens")) or 0),
            "limit": int(ctx.get("window") or 0),
            "mode": meta.get("mode"),
            "model": ctx.get("model") or meta.get("model"),
        },
    }


_ORIGINAL_CACHED_PRS = _cached_prs
_ORIGINAL_GIT_INFO = _git_info
_ORIGINAL_SSH_GIT_INFO = _ssh_git_info
