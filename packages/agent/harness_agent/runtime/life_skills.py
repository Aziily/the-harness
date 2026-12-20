"""CDL verification, hybrid steps, achieve holes, and skill execution engine for Life."""

from __future__ import annotations

import ast
import copy
import fnmatch
import json
import math
from pathlib import Path
import re
import secrets
import time

from harness_agent.memory.learning import CDL_FRONTMATTER_KEYS, check_read_only_python_source, parse_skill_md
from harness_agent.memory.state import read, save
from harness_agent.places import places as places_module
from harness_agent.places.chats import MAIN
from harness_agent.runtime.maintenance import MAINTENANCE_SKILLS


def _is_read_only_skill(path: Path) -> tuple[bool, str]:
    """Static AST check verifying a skill program performs no file writes, network I/O, or
    subprocess execution so it can run safely in a read-only (`proactive='learn'`) place."""
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        return False, f"cannot parse skill: {error}"
    return check_read_only_python_source(source, filename=str(path))


_DELETE_CALLS = frozenset({"unlink", "rmdir", "removedirs", "rmtree"})
_SEND_MODULES = frozenset({
    "urllib", "http", "socket", "smtplib", "ftplib", "requests", "httpx", "aiohttp",
    "websocket", "websockets", "paramiko", "telnetlib", "imaplib", "poplib",
})
_OPAQUE_CALLS = frozenset({"system", "popen", "run", "call", "check_call", "check_output", "Popen", "spawnv", "spawnl"})
_DELETE_COMMANDS = frozenset({"rm", "del", "erase", "rmdir", "rd", "shred", "remove-item", "clear-content"})
_SEND_COMMANDS = frozenset({
    "curl", "wget", "scp", "rsync", "ssh", "invoke-webrequest", "invoke-restmethod", "send-mailmessage",
})
# A destructive / outbound command followed by an argument, anywhere in a shell string.
_SHELL_DELETE = re.compile(
    r"(?:^|[\s;&|(\"'`])(?:rm|del|erase|rmdir|rd|shred|Remove-Item|Clear-Content)\s+[-/\w.\\$~\"'*]",
    re.IGNORECASE,
)
_SHELL_SEND = re.compile(
    r"(?:^|[\s;&|(\"'`])(?:curl|wget|scp|rsync|ssh|Invoke-WebRequest|Invoke-RestMethod|Send-MailMessage)\s+\S"
    r"|\bgit\s+push\b",
    re.IGNORECASE,
)


def _command_effect(text: str) -> str:
    if _SHELL_DELETE.search(text):
        return "delete"
    if _SHELL_SEND.search(text):
        return "send"
    return ""


def _skill_program_effect(path: Path) -> tuple[str, str]:
    """Static effect class of a learned `program.py` in the safety layer's vocabulary:
    `read` (no writes), `change` (reversible writes), or the irreversible `delete` / `send`.

    Conservative only where it is cheap to be: direct deletion calls, network modules, and
    destructive or outbound commands spelled as literals for a shell/subprocess call. Anything
    else that writes is `change`; this classifier never invents a refusal by itself."""
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        return "change", f"cannot read program: {error}"
    ro_ok, _ = check_read_only_python_source(source, filename=str(path))
    if ro_ok:
        return "read", ""
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return "change", "unparsable program"
    found: dict[str, str] = {}
    opaque = False
    # Names bound to the program's own scratch space (tempfile.*): cleaning those is not deletion.
    scratch: set[str] = set()
    for node in ast.walk(tree):
        value = None
        targets: list = []
        if isinstance(node, ast.Assign):
            value, targets = node.value, list(node.targets)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            value, targets = node.context_expr, [node.optional_vars]
        if isinstance(value, ast.Call):
            vf = value.func
            if isinstance(vf, ast.Attribute) and isinstance(vf.value, ast.Name) and vf.value.id == "tempfile":
                for t in targets:
                    for leaf in ast.walk(t):
                        if isinstance(leaf, ast.Name):
                            scratch.add(leaf.id)

    def _on_scratch(call: ast.Call) -> bool:
        subjects = list(call.args[:1])
        if isinstance(call.func, ast.Attribute):
            subjects.append(call.func.value)
        for subj in subjects:
            for leaf in ast.walk(subj):
                if isinstance(leaf, ast.Name) and leaf.id in scratch:
                    return True
        return False

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            roots = (
                [a.name.split(".", 1)[0] for a in node.names]
                if isinstance(node, ast.Import)
                else [(node.module or "").split(".", 1)[0]]
            )
            for root in roots:
                if root in _SEND_MODULES:
                    found.setdefault("send", f"imports {root!r}")
        elif isinstance(node, ast.Call):
            fn = node.func
            fname = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
            receiver = fn.value.id if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) else ""
            deleting = fname in _DELETE_CALLS or (fname == "remove" and receiver == "os")
            if deleting and not _on_scratch(node):
                found.setdefault("delete", f"calls {receiver + '.' if receiver else ''}{fname}()")
            elif fname in _OPAQUE_CALLS:
                opaque = True
    if opaque:
        for node in ast.walk(tree):
            # list-form argv: subprocess.run(["rm", "-rf", p]) / ["powershell", "-c", "Remove-Item x"]
            if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
                parts = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                if parts:
                    head = Path(parts[0]).name.lower().removesuffix(".exe")
                    joined = " ".join(parts)
                    if head in _DELETE_COMMANDS:
                        found.setdefault("delete", f"command {joined[:60]!r}")
                    elif head in _SEND_COMMANDS:
                        found.setdefault("send", f"command {joined[:60]!r}")
                    elif _command_effect(joined):
                        found.setdefault(_command_effect(joined), f"command {joined[:60]!r}")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                eff = _command_effect(node.value)
                if eff:
                    found.setdefault(eff, f"shell command {node.value[:60]!r}")
    for effect in ("delete", "send"):
        if effect in found:
            return effect, found[effect]
    return "change", ""


class _LifeSkillsMixin:
    """CDL checks, pending receipt reconciliation, achieve holes, and skill execution."""

    _OBSERVE_FORBIDDEN_EFFECTS = frozenset({"change", "send", "delete", "publish", "pay", "irreversible"})

    _OBSERVE_ALLOWED_EFFECTS = frozenset({"read", "observe", "inspect", "none"})

    def _resolve_skill_entry(self, name: str) -> tuple[dict | None, Path, bool]:
        """Resolve `(row, skill_dir, is_global)` for a bot-owned or authorized global skill."""
        row = next((r for r in self.learning.skills() if r["name"] == name), None)
        own_dir = self.learning.skills_root / name
        if row is not None or (own_dir / "SKILL.md").is_file() or (own_dir / "program.py").is_file():
            return row, own_dir, False
        try:
            from harness_agent.memory.sources import authorized_global_skill_dirs, global_skill_approval

            gdir = authorized_global_skill_dirs(self.identity).get(name)
        except Exception:
            gdir = None
            global_skill_approval = None
        if gdir is not None and (gdir / "SKILL.md").is_file():
            try:
                parsed = parse_skill_md((gdir / "SKILL.md").read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                parsed = {"name": name, "description": ""}
            origin = read(gdir / "origin.json", {}, recover=True)
            if not isinstance(origin, dict):
                origin = {}
            approval = global_skill_approval(self.identity, name, gdir) if callable(global_skill_approval) else None
            if approval is not None:
                evidence = str(approval.get("evidence") or "own_test")
            elif origin.get("source") == "promoted":
                evidence = str(origin.get("evidence") or "owner")
            else:
                evidence = str(origin.get("evidence") or "proposed")
            cdl_keys = {k: parsed[k] for k in CDL_FRONTMATTER_KEYS if k in parsed}
            g_row = {
                "name": name,
                "description": parsed.get("description") or "",
                "evidence": evidence,
                "archived": False,
                "source": origin or {"source": "global"},
                **cdl_keys,
            }
            return g_row, gdir, True
        return None, own_dir, False

    def _resolve_skill_program(self, name: str, skill_dir: Path, is_global: bool) -> Path | None:
        """Return the executable program path for a skill, enforcing per-bot approval for global skills."""
        if not is_global:
            prog = skill_dir / "program.py"
            return prog if prog.is_file() and not prog.is_symlink() else None
        try:
            from harness_agent.memory.sources import global_skill_approved_program

            return global_skill_approved_program(self.identity, name, skill_dir)
        except Exception:
            return None

    @staticmethod
    def _substitute_cdl_args(val, call_args: dict):
        if not call_args:
            return val
        if isinstance(val, str):
            if val.startswith("$") and len(val) > 1 and val[1:] in call_args:
                return call_args[val[1:]]
            if val.startswith("{") and val.endswith("}") and val[1:-1] in call_args:
                return call_args[val[1:-1]]
            out = val
            for k, v in call_args.items():
                if isinstance(v, (str, int, float, bool)):
                    out = out.replace(f"${k}", str(v)).replace(f"{{{k}}}", str(v))
            return out
        if isinstance(val, dict):
            return {k: _LifeSkillsMixin._substitute_cdl_args(v, call_args) for k, v in val.items()}
        if isinstance(val, list):
            return [_LifeSkillsMixin._substitute_cdl_args(v, call_args) for v in val]
        return val

    @staticmethod
    def _match_cdl_expect(actual, expect) -> tuple[bool, str]:
        if expect is None:
            if actual is False:
                return False, "observed result was False"
            return True, "matched"
        if isinstance(expect, dict):
            matcher_keys = {"contains", "not_contains", "in", "gte", "lte", "non_empty", "equals"}
            if expect and set(expect.keys()).issubset(matcher_keys) and (
                not isinstance(actual, dict) or not any(k in actual for k in expect)
            ):
                for op_k, exp_v in expect.items():
                    if op_k == "equals":
                        if actual != exp_v:
                            return False, f"expected {exp_v!r}, got {actual!r}"
                    elif op_k == "contains":
                        if isinstance(actual, (list, tuple, dict, set)):
                            if exp_v not in actual:
                                return False, f"expected {actual!r} to contain {exp_v!r}"
                        elif str(exp_v) not in str(actual or ""):
                            return False, f"expected {actual!r} to contain {exp_v!r}"
                    elif op_k == "not_contains":
                        if isinstance(actual, (list, tuple, dict, set)):
                            if exp_v in actual:
                                return False, f"expected {actual!r} not to contain {exp_v!r}"
                        elif str(exp_v) in str(actual or ""):
                            return False, f"expected {actual!r} not to contain {exp_v!r}"
                    elif op_k == "in":
                        if not isinstance(exp_v, (list, tuple, set)) or actual not in exp_v:
                            return False, f"expected {actual!r} in {exp_v!r}"
                    elif op_k == "gte":
                        try:
                            if float(actual) < float(exp_v):
                                return False, f"expected {actual!r} >= {exp_v!r}"
                        except (TypeError, ValueError):
                            return False, f"non-numeric value {actual!r} for gte {exp_v!r}"
                    elif op_k == "lte":
                        try:
                            if float(actual) > float(exp_v):
                                return False, f"expected {actual!r} <= {exp_v!r}"
                        except (TypeError, ValueError):
                            return False, f"non-numeric value {actual!r} for lte {exp_v!r}"
                    elif op_k == "non_empty":
                        if bool(actual) != bool(exp_v):
                            return False, f"expected non_empty={bool(exp_v)}, got {actual!r}"
                return True, "matched"
            if not isinstance(actual, dict):
                return False, f"expected mapping matching {expect!r}, got {type(actual).__name__}"
            for k, exp_v in expect.items():
                if k in actual:
                    val = actual[k]
                elif "." in k:
                    cur = actual
                    found = True
                    for part in k.split("."):
                        if isinstance(cur, dict) and part in cur:
                            cur = cur[part]
                        else:
                            found = False
                            break
                    if not found:
                        return False, f"missing key {k!r} in observed result"
                    val = cur
                else:
                    return False, f"missing key {k!r} in observed result"
                ok, why = _LifeSkillsMixin._match_cdl_expect(val, exp_v)
                if not ok:
                    return False, f"{k}: {why}"
            return True, "matched"
        if actual != expect:
            return False, f"expected {expect!r}, got {actual!r}"
        return True, "matched"

    def _verify_observe_verb_readonly(self, chat: str, place, verb: str, *, obj=None) -> tuple[bool, str]:
        """L4 Security Invariant: `kind: observe` checks MUST invoke only place verbs explicitly
        declared read-only (zero mutating/side-effect tags; fail-closed on undeclared verbs/effects)."""
        if place is None or not hasattr(place, "act"):
            return False, f"L4 read-only guard: no connected place with verbs for observe check {verb!r}"
        if not hasattr(place, "vocabulary"):
            return False, f"L4 read-only guard: place {getattr(place, 'id', None)!r} exposes no vocabulary"
        try:
            vocab = place.vocabulary() or {}
        except Exception as exc:
            return False, f"L4 read-only guard: failed to read place vocabulary: {exc}"
        verbs = vocab.get("verbs") if isinstance(vocab, dict) else None
        if not isinstance(verbs, dict) or verb not in verbs or not isinstance(verbs[verb], dict):
            return False, f"L4 read-only guard rejected undeclared observe verb {verb!r}"
        spec = verbs[verb]
        effs: set[str] = set()
        raw_eff = spec.get("effect")
        if isinstance(raw_eff, str) and raw_eff.strip():
            effs.add(raw_eff.strip().lower())
        raw_effs = spec.get("effects")
        if isinstance(raw_effs, (list, tuple, set)):
            for item in raw_effs:
                if isinstance(item, str) and item.strip():
                    effs.add(item.strip().lower())
        elif isinstance(raw_effs, str) and raw_effs.strip():
            effs.add(raw_effs.strip().lower())
        if not effs:
            return False, f"L4 read-only guard rejected observe verb {verb!r} with undeclared effect"
        forbidden = sorted(
            e for e in effs
            if e in self._OBSERVE_FORBIDDEN_EFFECTS or e not in self._OBSERVE_ALLOWED_EFFECTS
        )
        if forbidden:
            return False, f"L4 read-only guard rejected non-read-only observe verb {verb!r} (effects={forbidden})"
        verdict, reason = self.check(chat, verb, place=place, obj=obj, effect="read")
        if verdict == "refuse":
            return False, f"L4 safety policy refused observe verb {verb!r}: {reason}"
        return True, "read-only"

    def _evaluate_cdl_check(
        self,
        chat: str,
        name: str,
        check_spec: dict,
        *,
        args: dict,
        event: dict,
        result_summary: str,
        parsed_result,
        place,
        skill_dir: Path,
        is_precheck: bool = False,
    ) -> dict:
        """Evaluate a CDL `check` or `assert_pre` specification against real host/place state."""
        from harness_agent.memory.learning import _SAFE_CHECK_SCRIPT_RE, run_check_program

        kind = str(check_spec.get("kind") or "").strip().lower()
        if kind == "program":
            script = str(check_spec.get("script") or "check.py").strip()
            if not _SAFE_CHECK_SCRIPT_RE.fullmatch(script):
                return {"status": "unachieved", "output": f"invalid check script name {script!r}", "l4_rejected": True}
            check_path = (skill_dir / script).resolve()
            try:
                check_path.relative_to(skill_dir.resolve())
            except ValueError:
                return {"status": "unachieved", "output": f"check script escapes skill directory: {script!r}", "l4_rejected": True}
            if not check_path.is_file():
                return {"status": "unachieved", "output": f"missing check script: {script}", "l4_rejected": False}
            ro_ok, ro_reason = _is_read_only_skill(check_path)
            if not ro_ok:
                return {"status": "unachieved", "output": f"L4 read-only guard rejected check {script!r}: {ro_reason}", "l4_rejected": True}
            folder = getattr(place, "folder", None) or self.identity.directory
            ctx = {
                "skill": name,
                "args": args if isinstance(args, dict) else {},
                "event": event if isinstance(event, dict) else {},
                "result_summary": result_summary,
                "result": parsed_result,
                "place": getattr(place, "id", None),
                "folder": str(folder),
            }
            res = run_check_program(check_path, ctx, cwd=Path(folder))
            return {
                "status": "achieved" if res.get("achieved") else "unachieved",
                "output": str(res.get("output") or ""),
                "l4_rejected": False,
            }
        if kind == "observe":
            verb = str(check_spec.get("verb") or "").strip()
            explicit_place = check_spec.get("place")
            target_place = self.places.get(explicit_place) if explicit_place else place
            call_args = args if isinstance(args, dict) else {}
            obs_obj = self._substitute_cdl_args(check_spec.get("object"), call_args) if check_spec.get("object") is not None else None
            obs_args = self._substitute_cdl_args(check_spec.get("args") or {}, call_args)
            if not isinstance(obs_args, dict):
                obs_args = {}
            ro_ok, ro_reason = self._verify_observe_verb_readonly(chat, target_place, verb, obj=obs_obj)
            if not ro_ok:
                return {"status": "unachieved", "output": ro_reason, "l4_rejected": True}
            try:
                obs_outcome = target_place.act(verb, obs_args, obs_obj)
            except Exception as exc:
                return {"status": "unachieved", "output": f"observe {verb} error: {exc}", "l4_rejected": False}
            if not isinstance(obs_outcome, dict) or obs_outcome.get("end") != "done":
                end_s = obs_outcome.get("end") if isinstance(obs_outcome, dict) else "error"
                rsn = obs_outcome.get("reason") if isinstance(obs_outcome, dict) else obs_outcome
                return {"status": "unachieved", "output": f"observe {verb} ended {end_s}: {rsn}", "l4_rejected": False}
            actual = obs_outcome.get("result")
            expect = self._substitute_cdl_args(check_spec.get("expect"), call_args) if "expect" in check_spec else None
            ok, why = self._match_cdl_expect(actual, expect)
            return {
                "status": "achieved" if ok else "unachieved",
                "output": f"observe {verb}: {why}" if not ok else f"observe {verb}: matched",
                "l4_rejected": False,
                "observed": actual,
            }
        if kind == "receipt":
            return {
                "status": "pending",
                "output": f"awaiting receipt event {check_spec.get('event')!r}",
                "l4_rejected": False,
            }
        return {"status": "unachieved", "output": f"unsupported check kind {kind!r}", "l4_rejected": True}

    def _save_pending_checks(self) -> None:
        with self._lock:
            save(self.pending_checks_path, self._pending_checks)

    def _save_active_holes(self) -> None:
        with self._lock:
            save(self.active_holes_path, self._active_holes)

    def _register_pending_check(
        self,
        chat: str,
        skill: str,
        check_spec: dict,
        *,
        achieves: str | None = None,
        args: dict | None = None,
        place=None,
        taken: dict | None = None,
        commit_policy: str = "soft",
        hole_id: str | None = None,
        counts_in_skill_stats: bool = True,
    ) -> dict:
        """Persist a zero-hidden-timer `kind: receipt` check entry in `pending-checks.json`."""
        call_args = args if isinstance(args, dict) else {}
        ev_pattern = str(self._substitute_cdl_args(check_spec.get("event") or "", call_args)).strip()
        raw_match = check_spec.get("match")
        match_spec = self._substitute_cdl_args(raw_match, call_args) if isinstance(raw_match, dict) else {}
        if not isinstance(match_spec, dict):
            match_spec = {}
        check_place = (
            str(self._substitute_cdl_args(check_spec.get("place"), call_args)).strip()
            if check_spec.get("place") is not None and str(check_spec.get("place")).strip()
            else None
        )
        now_ts = float(self.clock())
        dl_sec = check_spec.get("deadline_seconds")
        deadline_seconds = float(dl_sec) if dl_sec is not None else None
        deadline_at = (now_ts + deadline_seconds) if deadline_seconds is not None else None
        raw_path = (taken or {}).get("path") if isinstance(taken, dict) else None
        matched_path = [str(p) for p in raw_path if str(p)] if isinstance(raw_path, (list, tuple)) else []
        entry = {
            "check_id": f"pchk-{secrets.token_hex(6)}",
            "skill": str(skill),
            "achieves": str(achieves) if achieves else None,
            "chat": str(chat or MAIN),
            "place": getattr(place, "id", None) if place is not None else (str(place) if isinstance(place, str) else None),
            "check_place": check_place,
            "event": ev_pattern,
            "match": match_spec,
            "created_at": now_ts,
            "deadline_seconds": deadline_seconds,
            "deadline_at": deadline_at,
            "matched_path": matched_path,
            "node": str((taken or {}).get("node") or "") or None,
            "manual": bool((taken or {}).get("manual")),
            "commit_policy": str(commit_policy or "soft").strip().lower(),
            "status": "pending",
            "hole_id": str(hole_id) if hole_id else None,
            "counts_in_skill_stats": bool(counts_in_skill_stats),
        }
        with self._lock:
            self._pending_checks.append(entry)
            save(self.pending_checks_path, self._pending_checks)
        return dict(entry)

    def _match_pending_receipt(self, pending: dict, event: dict) -> bool:
        """Pure event-driven matcher for a persisted `kind: receipt` entry against an incoming event."""
        if not isinstance(event, dict):
            return False
        ev_kind = str(event.get("kind") or event.get("type") or "").strip()
        pat = str(pending.get("event") or "").strip()
        if not ev_kind or not pat:
            return False
        if pat != ev_kind and not fnmatch.fnmatchcase(ev_kind, pat):
            return False
        ev_place = event.get("place")
        req_place = pending.get("check_place")
        if req_place and str(ev_place or "") != str(req_place):
            return False
        match_spec = pending.get("match")
        if not isinstance(match_spec, dict) or not match_spec:
            return True
        raw_data = event.get("data")
        candidate = dict(raw_data) if isinstance(raw_data, dict) else {}
        if "place" not in candidate and ev_place is not None:
            candidate["place"] = ev_place
        if "kind" not in candidate:
            candidate["kind"] = ev_kind
        for k in ("verb", "end", "scope", "chat"):
            if k not in candidate and event.get(k) is not None:
                candidate[k] = event.get(k)
        ok, _why = self._match_cdl_expect(candidate, match_spec)
        return bool(ok)

    def _emit_skill_unachieved_event(
        self,
        chat: str,
        *,
        skill: str,
        node: str | None = None,
        achieves: str | None = None,
        check_output: str = "",
        matched_path: list[str] | None = None,
        manual: bool = False,
        place_id: str | None = None,
        check_id: str | None = None,
        reason: str | None = None,
        step_kind: str | None = None,
        step_index: int | None = None,
        attempts: int | None = None,
        max_attempts: int | None = None,
        hole_id: str | None = None,
    ) -> None:
        mpath = [str(p) for p in (matched_path or ()) if str(p)]
        unach_ev = {
            "kind": "skill.unachieved",
            "scope": "internal",
            "place": place_id,
            "time": self.clock(),
            "addressed": False,
            "data": {
                "skill": skill,
                "node": node,
                "achieves": achieves,
                "check_output": str(check_output or "")[:500],
                **({"matched_path": mpath} if mpath else {}),
                **({"check_id": check_id} if check_id else {}),
                **({"reason": reason} if reason else {}),
                **({"step_kind": str(step_kind)} if step_kind else {}),
                **({"step_index": int(step_index)} if step_index is not None else {}),
                **({"attempts": int(attempts)} if attempts is not None else {}),
                **({"max_attempts": int(max_attempts)} if max_attempts is not None else {}),
                **({"hole_id": str(hole_id)} if hole_id else {}),
                "manual": bool(manual),
                "chat": chat,
            },
        }
        unach_view = self._view(unach_ev, chat=chat)
        unach_taken = self.tree.judge(unach_view)
        if unach_taken is not None:
            self._answer(chat, unach_taken, unach_ev, view=unach_view)
        elif self.asleep_since or chat in self.busy:
            self.waiting.setdefault(chat, []).append(
                {**unach_ev, **({"deferred": True} if self.asleep_since else {})}
            )
            self._persist()

    def _emit_skill_achieve_hole_event(self, chat: str, place_id: str | None, hole: dict) -> None:
        mpath = [str(p) for p in (hole.get("matched_path") or ()) if str(p)]
        hole_ev = {
            "kind": "skill.achieve_hole",
            "scope": "internal",
            "place": place_id,
            "time": self.clock(),
            "addressed": False,
            "data": {
                "skill": hole.get("parent_skill"),
                "hole_id": hole.get("hole_id"),
                "step_kind": hole.get("step_kind") or "achieve_hole",
                "step_index": hole.get("step_index"),
                "goal": hole.get("goal"),
                "check": hole.get("check"),
                "attempts": hole.get("attempts", 0),
                "max_attempts": hole.get("max_attempts", 3),
                **({"matched_path": mpath} if mpath else {}),
                "manual": bool(hole.get("manual")),
                "chat": chat,
            },
        }
        hole_view = self._view(hole_ev, chat=chat)
        hole_taken = self.tree.judge(hole_view)
        if hole_taken is not None:
            self._answer(chat, hole_taken, hole_ev, view=hole_view)
        elif self.asleep_since or chat in self.busy:
            self.waiting.setdefault(chat, []).append(
                {**hole_ev, **({"deferred": True} if self.asleep_since else {})}
            )
            self._persist()

    def reconcile_pending_checks(self, *, event: dict | None = None, now: float | None = None) -> dict:
        """Zero-hidden-timer reconciliation of persisted `kind: receipt` checks.

        1. Any check with `deadline_at is not None and now >= deadline_at` settles lazily as
           `unachieved` (`reason='receipt_deadline_expired'`), updates Learner/origin.json
           (`pending--`, `unachieved++`, `checked++`, auto-demote if triggered), logs to
           `ExperienceStream` and `decision-trace.jsonl`, and emits `skill.unachieved`.
        2. When `event` is provided, any remaining non-expired check matching `event` settles
           immediately as `achieved`, updates Learner/origin.json (`pending--`, `achieved++`,
           `checked++`, auto-promote if eligible), records `host_check` `goal_completion`
           (`goal_verified=True`), logs closure to `decision-trace.jsonl`, and automatically
           resumes any suspended achieve hole awaiting that receipt.
        """
        now_ts = float(self.clock() if now is None else now)
        expired_items: list[dict] = []
        matched_items: list[dict] = []
        remaining: list[dict] = []
        with self._lock:
            if not self._pending_checks:
                return {"settled": [], "expired": [], "pending_count": 0}
            for entry in self._pending_checks:
                dl = entry.get("deadline_at")
                if dl is not None and now_ts >= float(dl):
                    expired_items.append(dict(entry))
                elif event is not None and self._match_pending_receipt(entry, event):
                    matched_items.append(dict(entry))
                else:
                    remaining.append(entry)
            if expired_items or matched_items:
                self._pending_checks = remaining
                save(self.pending_checks_path, self._pending_checks)

        settled_out: list[dict] = []
        expired_out: list[dict] = []
        ev_kind = str((event or {}).get("kind") or (event or {}).get("type") or "").strip() if isinstance(event, dict) else ""

        for item in matched_items:
            skill = str(item.get("skill") or "")
            chat = str(item.get("chat") or MAIN)
            place_id = item.get("place")
            achieves = item.get("achieves")
            check_id = str(item.get("check_id") or "")
            mpath = list(item.get("matched_path") or ())
            stats_res = None
            if item.get("counts_in_skill_stats", True) and skill:
                try:
                    stats_res = self.learning.settle_pending_check(
                        skill,
                        "achieved",
                        reason=f"receipt {ev_kind} matched ({check_id})",
                        commit_policy=item.get("commit_policy"),
                    )
                except Exception:
                    stats_res = None
            try:
                exp_place, exp_trust = self._experience_place_and_trust(chat)
                self.experience.record_self_action(
                    chat=chat,
                    place=exp_place,
                    trust=exp_trust,
                    origin="deliberate" if item.get("manual") else "habit",
                    trigger=f"receipt:{ev_kind or item.get('event')}",
                    trigger_event={"kind": ev_kind or str(item.get("event") or ""), "place": (event or {}).get("place")},
                    branch=item.get("node") or None,
                    skill=skill or None,
                    status="completed",
                    outcome=f"receipt {ev_kind or item.get('event')} matched ({check_id})",
                    signal_source="host_check",
                    signal_kind="goal_completion",
                    goal_verified=True,
                    check_status="achieved",
                    achieves=achieves,
                )
            except Exception:
                pass
            try:
                place_obj = self.places.get(place_id) if place_id else None
                self.compiler.trace.append({
                    "time": now_ts,
                    "chat": chat,
                    "place": place_id,
                    "place_kind": place_obj.kind if place_obj is not None else None,
                    "trigger_node": item.get("node") or None,
                    **({"matched_path": mpath} if mpath else {}),
                    "event_kind": ev_kind or str(item.get("event") or "receipt"),
                    "scope": (event or {}).get("scope") or "world",
                    "addressed": bool((event or {}).get("addressed", False)),
                    "decision": "skill_achieved",
                    "skills_used": [skill] if skill else [],
                    "verbs_used": [],
                    **({"achieves": achieves} if achieves else {}),
                    "check_status": "achieved",
                    "check_id": check_id,
                })
            except Exception:
                pass
            resumed_hole = None
            hole_id = item.get("hole_id")
            if hole_id:
                resumed_hole = self._complete_hole_from_receipt(str(hole_id), receipt_event=event, check_id=check_id)
            settled_out.append({
                "check_id": check_id,
                "skill": skill,
                "achieves": achieves,
                "check_status": "achieved",
                "event": ev_kind or item.get("event"),
                **({"stats": stats_res} if stats_res else {}),
                **({"resumed_hole": resumed_hole} if resumed_hole else {}),
            })

        for item in expired_items:
            skill = str(item.get("skill") or "")
            chat = str(item.get("chat") or MAIN)
            place_id = item.get("place")
            achieves = item.get("achieves")
            check_id = str(item.get("check_id") or "")
            mpath = list(item.get("matched_path") or ())
            ev_pat = str(item.get("event") or "")
            chk_out = f"receipt deadline expired awaiting {ev_pat!r} ({check_id})"
            stats_res = None
            if item.get("counts_in_skill_stats", True) and skill:
                try:
                    stats_res = self.learning.settle_pending_check(
                        skill,
                        "unachieved",
                        reason="receipt_deadline_expired",
                        commit_policy=item.get("commit_policy"),
                    )
                except Exception:
                    stats_res = None
            try:
                exp_place, exp_trust = self._experience_place_and_trust(chat)
                self.experience.record_self_action(
                    chat=chat,
                    place=exp_place,
                    trust=exp_trust,
                    origin="deliberate" if item.get("manual") else "habit",
                    trigger=f"receipt_expired:{ev_pat}",
                    trigger_event={"kind": "receipt.expired", "event": ev_pat, "check_id": check_id},
                    branch=item.get("node") or None,
                    skill=skill or None,
                    status="unachieved",
                    outcome=chk_out,
                    signal_source="host_check",
                    signal_kind="transport_receipt",
                    goal_verified=False,
                    check_status="unachieved",
                    achieves=achieves,
                )
            except Exception:
                pass
            try:
                place_obj = self.places.get(place_id) if place_id else None
                self.compiler.trace.append({
                    "time": now_ts,
                    "chat": chat,
                    "place": place_id,
                    "place_kind": place_obj.kind if place_obj is not None else None,
                    "trigger_node": item.get("node") or None,
                    **({"matched_path": mpath} if mpath else {}),
                    "event_kind": f"receipt.expired:{ev_pat}",
                    "scope": "internal",
                    "addressed": False,
                    "decision": "skill_unachieved",
                    "skills_used": [skill] if skill else [],
                    "verbs_used": [],
                    **({"achieves": achieves} if achieves else {}),
                    "check_status": "unachieved",
                    "check_id": check_id,
                    "reason": "receipt_deadline_expired",
                })
            except Exception:
                pass
            hole_id = item.get("hole_id")
            unach_step_kind = "program"
            unach_step_index: int | None = None
            unach_attempts: int | None = 1
            unach_max_attempts: int | None = None
            hole_exhausted_declarative = False
            if hole_id:
                with self._lock:
                    hole = self._active_holes.get(str(hole_id))
                    if isinstance(hole, dict):
                        unach_step_kind = str(hole.get("step_kind") or "achieve_hole")
                        if hole.get("step_index") is not None:
                            unach_step_index = int(hole.get("step_index") or 0)
                        unach_attempts = int(hole.get("attempts") or 0)
                        unach_max_attempts = int(hole.get("max_attempts") or 3)
                        if hole.get("status") == "pending_receipt":
                            if unach_attempts >= unach_max_attempts:
                                hole["status"] = "exhausted"
                                if unach_step_kind == "declarative_behavior":
                                    hole_exhausted_declarative = True
                            else:
                                hole["status"] = "open"
                            hole["last_check_output"] = "receipt_deadline_expired"
                            hole.pop("pending_check_id", None)
                            save(self.active_holes_path, self._active_holes)
                    else:
                        unach_step_kind = "achieve_hole"
            if hole_exhausted_declarative and skill:
                try:
                    self.learning.record_skill_use(
                        skill,
                        False,
                        reason="receipt_deadline_expired",
                        check_status="unachieved",
                        has_check=True,
                        commit_policy=item.get("commit_policy"),
                        allow_demote=False,
                    )
                except Exception:
                    pass
            self._emit_skill_unachieved_event(
                chat,
                skill=skill,
                node=item.get("node"),
                achieves=achieves,
                check_output=chk_out,
                matched_path=mpath,
                manual=bool(item.get("manual")),
                place_id=place_id,
                check_id=check_id,
                reason="receipt_deadline_expired",
                step_kind=unach_step_kind,
                step_index=unach_step_index,
                attempts=unach_attempts,
                max_attempts=unach_max_attempts,
                hole_id=str(hole_id) if hole_id else None,
            )
            expired_out.append({
                "check_id": check_id,
                "skill": skill,
                "achieves": achieves,
                "check_status": "unachieved",
                "reason": "receipt_deadline_expired",
                **({"stats": stats_res} if stats_res else {}),
            })

        return {
            "settled": settled_out,
            "expired": expired_out,
            "pending_count": len(remaining),
        }

    def _complete_hole_from_receipt(
        self,
        hole_id: str,
        *,
        receipt_event: dict | None = None,
        check_id: str = "",
    ) -> dict | None:
        """Automatically resume remaining deterministic steps of a hybrid skill after its
        suspended achieve-hole `kind: receipt` check settles as `achieved`."""
        with self._lock:
            hole = self._active_holes.get(hole_id)
            if not isinstance(hole, dict) or hole.get("status") != "pending_receipt":
                return None
            hole = copy.deepcopy(hole)
            self._active_holes.pop(hole_id, None)
            save(self.active_holes_path, self._active_holes)

        chat = str(hole.get("chat") or MAIN)
        parent_skill = str(hole.get("parent_skill") or "")
        step_kind = str(hole.get("step_kind") or "achieve_hole")
        if step_kind == "declarative_behavior":
            step_index = int(hole.get("step_index") or 0)
            skill_dir = self.learning.skills_root / parent_skill
            cdl = self.learning.skill_cdl(parent_skill) if (skill_dir / "SKILL.md").exists() else {}
            if parent_skill:
                try:
                    self.learning.record_skill_use(
                        parent_skill,
                        True,
                        reason=f"receipt matched ({check_id})",
                        check_status="achieved",
                        has_check=True,
                        commit_policy=str(cdl.get("commit_policy") or "soft"),
                        allow_demote=False,
                    )
                except Exception:
                    pass
            outcome = {
                "end": "done",
                "status": "completed",
                "behavior": parent_skill,
                "skill": parent_skill,
                "step_kind": "declarative_behavior",
                "step_index": step_index,
                "hole_id": hole_id,
                "achieves": hole.get("goal"),
                "check_status": "achieved",
                "check_id": check_id,
                "attempts": int(hole.get("attempts") or 0),
                "max_attempts": int(hole.get("max_attempts") or 3),
            }
            self.chats.record(
                chat,
                "outcome",
                verb=f"skill {parent_skill}",
                node=hole.get("node"),
                **outcome,
            )
            return {
                "hole_id": hole_id,
                "parent_skill": parent_skill,
                "outcome": outcome,
            }
        meta = self.chats.meta(chat)
        place = self.places.get(hole.get("place") or meta.get("place"))
        skill_dir = self.learning.skills_root / parent_skill
        cdl = self.learning.skill_cdl(parent_skill) if (skill_dir / "SKILL.md").exists() else {}
        completed = list(hole.get("completed_steps") or ())
        completed.append({
            "step_index": hole.get("step_index"),
            "kind": "achieve",
            "goal": hole.get("goal"),
            "resolved_by": "receipt_verified",
            "check_status": "achieved",
            "check_id": check_id,
        })
        taken = {
            "manual": bool(hole.get("manual")),
            **({"node": hole["node"]} if hole.get("node") else {}),
            **({"path": hole["matched_path"]} if hole.get("matched_path") else {}),
        }
        outcome = self._execute_hybrid_steps_from(
            chat,
            parent_skill,
            flat_steps=list(hole.get("steps") or ()),
            start_index=int(hole.get("step_index") or 0) + 1,
            completed_steps=completed,
            call_args=dict(hole.get("call_args") or {}),
            event=receipt_event if isinstance(receipt_event, dict) else dict(hole.get("event") or {}),
            taken=taken,
            place=place,
            skill_dir=skill_dir,
            cdl=cdl,
            assembled={},
        )
        return {
            "hole_id": hole_id,
            "parent_skill": parent_skill,
            "outcome": outcome,
        }

    def _finalize_hybrid_steps_completion(
        self,
        chat: str,
        name: str,
        *,
        completed_steps: list[dict],
        call_args: dict,
        event: dict,
        taken: dict | None,
        place,
        skill_dir: Path,
        cdl: dict,
        assembled: dict,
    ) -> dict:
        cdl_achieves = cdl.get("achieves")
        cdl_check = cdl.get("check") if isinstance(cdl.get("check"), dict) else None
        cdl_commit_policy = str(cdl.get("commit_policy") or "soft").strip().lower()
        is_manual = bool((taken or {}).get("manual"))
        outcome: dict = {
            "end": "done",
            "status": "completed",
            "skill": name,
            "steps_completed": len(completed_steps),
            "step_results": completed_steps,
        }
        if cdl_achieves:
            outcome["achieves"] = cdl_achieves
        check_status = "none"
        check_output = ""
        pending_entry = None
        if cdl_check is not None:
            chk_res = self._evaluate_cdl_check(
                chat,
                name,
                cdl_check,
                args=call_args,
                event=event,
                result_summary=json.dumps({"steps_completed": len(completed_steps)}, ensure_ascii=False),
                parsed_result={"steps_completed": len(completed_steps), "step_results": completed_steps},
                place=place,
                skill_dir=skill_dir,
                is_precheck=False,
            )
            check_status = str(chk_res.get("status") or "unachieved")
            check_output = str(chk_res.get("output") or "")[:2000]
            outcome["check_status"] = check_status
            if check_output:
                outcome["check_output"] = check_output
            if chk_res.get("l4_rejected"):
                outcome["l4_rejected"] = True
            if check_status == "pending":
                pending_entry = self._register_pending_check(
                    chat,
                    name,
                    cdl_check,
                    achieves=cdl_achieves,
                    args=call_args,
                    place=place,
                    taken=taken,
                    commit_policy=cdl_commit_policy,
                    counts_in_skill_stats=True,
                )
                outcome["check_id"] = pending_entry["check_id"]
                if pending_entry.get("deadline_at") is not None:
                    outcome["deadline_at"] = pending_entry["deadline_at"]
            elif check_status == "unachieved":
                outcome["end"] = "unachieved"
                outcome["status"] = "unachieved"
        try:
            self.learning.record_skill_use(
                name,
                True,
                reason=check_output,
                check_status=check_status if cdl_check is not None else None,
                has_check=cdl_check is not None,
                commit_policy=cdl_commit_policy,
            )
        except Exception:
            pass
        should_record_exp = (not is_manual) or (cdl_check is not None and check_status in ("achieved", "unachieved", "pending"))
        if should_record_exp:
            try:
                exp_place, exp_trust = self._experience_place_and_trust(chat)
                exp_kwargs: dict = {}
                if cdl_check is not None and check_status == "achieved":
                    exp_status = "completed"
                    exp_kwargs.update(signal_source="host_check", signal_kind="goal_completion", goal_verified=True, check_status="achieved")
                elif cdl_check is not None and check_status == "pending":
                    exp_status = "pending"
                    exp_kwargs.update(signal_source="host_check", signal_kind="transport_receipt", goal_verified=False, check_status="pending")
                elif cdl_check is not None and check_status == "unachieved":
                    exp_status = "unachieved"
                    exp_kwargs.update(signal_source="host_check", signal_kind="transport_receipt", goal_verified=False, check_status="unachieved")
                else:
                    exp_status = "completed"
                if cdl_achieves:
                    exp_kwargs["achieves"] = cdl_achieves
                self.experience.record_self_action(
                    chat=chat,
                    place=exp_place,
                    trust=exp_trust,
                    origin="deliberate" if is_manual else "habit",
                    trigger=f"run_skill({name})" if is_manual else self._format_trigger_label(event, taken),
                    trigger_event=self._compact_trigger_event(event, taken=taken, summary=f"run_skill({name})"),
                    branch=str((taken or {}).get("node") or "") or None,
                    skill=name,
                    tool_args=call_args or None,
                    status=exp_status,
                    outcome=check_output or f"completed {len(completed_steps)} hybrid steps",
                    **exp_kwargs,
                )
            except Exception:
                pass
        if not is_manual or chat not in self.busy:
            try:
                raw_path = (taken or {}).get("path") if isinstance(taken, dict) else None
                t_path = [str(p) for p in raw_path if str(p)] if isinstance(raw_path, (list, tuple)) else []
                self.compiler.trace.append({
                    "time": self.clock(),
                    "chat": chat,
                    "place": getattr(place, "id", None),
                    "place_kind": place.kind if place is not None else None,
                    "trigger_node": str((taken or {}).get("node") or "") or None,
                    **({"matched_path": t_path} if t_path else {}),
                    "event_kind": (event.get("kind") if isinstance(event, dict) else None) or f"skill.{name}",
                    "scope": (event.get("scope") if isinstance(event, dict) else None) or "internal",
                    "addressed": bool((event or {}).get("addressed", False)) if isinstance(event, dict) else False,
                    "decision": f"skill_{check_status}" if check_status != "none" else "acted",
                    "skills_used": [name],
                    "verbs_used": [],
                    **({"achieves": cdl_achieves} if cdl_achieves else {}),
                    "check_status": check_status,
                    **({"check_id": pending_entry["check_id"]} if pending_entry else {}),
                })
            except Exception:
                pass
        self.chats.record(chat, "outcome", verb=f"skill {name}", node=(taken or {}).get("node"), **outcome)
        if outcome.get("end") == "unachieved":
            raw_mpath = (taken or {}).get("path") if isinstance(taken, dict) else None
            self._emit_skill_unachieved_event(
                chat,
                skill=name,
                node=str((taken or {}).get("node") or "") or None,
                achieves=cdl_achieves,
                check_output=check_output,
                matched_path=raw_mpath,
                manual=is_manual,
                place_id=getattr(place, "id", None),
                step_kind="program",
                attempts=1,
            )
        if is_manual and assembled.get("rendered"):
            outcome = {
                **outcome,
                "situated_context": assembled["rendered"],
                **({"context_nodes": assembled["nodes"]} if assembled.get("nodes") else {}),
            }
        return outcome

    def _execute_hybrid_steps_from(
        self,
        chat: str,
        name: str,
        *,
        flat_steps: list[dict],
        start_index: int,
        completed_steps: list[dict],
        call_args: dict,
        event: dict,
        taken: dict | None,
        place,
        skill_dir: Path,
        cdl: dict,
        assembled: dict,
    ) -> dict:
        """Execute CDL hybrid `steps` (`sequential`/`unordered`/`promotable`) from `start_index`:
        deterministic `skill` steps run at 0-LLM; local `achieve` holes first try promoted
        skills matching `achieves == goal` + host `check`, else persist a resumable cursor and
        emit `skill.achieve_hole` for L1."""
        is_manual = bool((taken or {}).get("manual"))
        depth = int((taken or {}).get("_step_depth") or 0)
        if depth > 8:
            return {"end": "failed", "reason": "hybrid skill step nesting depth exceeded (8)"}
        raw_path = (taken or {}).get("path") if isinstance(taken, dict) else None
        matched_path = [str(p) for p in raw_path if str(p)] if isinstance(raw_path, (list, tuple)) else []
        promotable_goals = [
            str(self._substitute_cdl_args(st["goal"], call_args))
            for st in flat_steps
            if st.get("kind") == "achieve" and st.get("group_mode") == "promotable_middle"
        ]

        for idx in range(start_index, len(flat_steps)):
            step = flat_steps[idx]
            skind = step.get("kind")
            step_args = self._substitute_cdl_args(step.get("args") or {}, call_args)
            if not isinstance(step_args, dict):
                step_args = {}
            merged_args = {**call_args, **step_args}

            if skind == "skill":
                child_name = str(step["skill"])
                child_taken = {
                    **(taken or {}),
                    "_step_depth": depth + 1,
                    "_in_hybrid_step": True,
                }
                child_res = self.run_skill(chat, child_name, merged_args, event, child_taken)
                c_end = str(child_res.get("end") or "failed")
                c_chk = str(child_res.get("check_status") or "none")
                if c_end != "done":
                    fail_out = {
                        "end": c_end,
                        "status": c_end,
                        "skill": name,
                        "failed_step_index": idx,
                        "failed_step": child_name,
                        "step_outcome": child_res,
                        "completed_steps": completed_steps,
                        **({"reason": child_res.get("reason")} if child_res.get("reason") else {}),
                        **({"check_output": child_res.get("check_output")} if child_res.get("check_output") else {}),
                    }
                    self.chats.record(chat, "outcome", verb=f"skill {name}", node=(taken or {}).get("node"), **fail_out)
                    return fail_out
                if c_chk == "pending" and child_res.get("check_id"):
                    # Suspend remaining steps until the child skill's pending receipt settles.
                    hole_id = f"hole-{secrets.token_hex(6)}"
                    hole_rec = {
                        "hole_id": hole_id,
                        "parent_skill": name,
                        "parent_achieves": cdl.get("achieves"),
                        "chat": chat,
                        "place": getattr(place, "id", None),
                        "step_index": idx,
                        "goal": child_res.get("achieves") or f"skill:{child_name}",
                        "check": None,
                        "step_args": merged_args,
                        "call_args": call_args,
                        "event": event,
                        "steps": flat_steps,
                        "completed_steps": completed_steps,
                        "attempts": 1,
                        "max_attempts": 1,
                        "status": "pending_receipt",
                        "pending_check_id": child_res["check_id"],
                        "created_at": self.clock(),
                        "node": str((taken or {}).get("node") or "") or None,
                        "matched_path": matched_path,
                        "manual": is_manual,
                        "promotable_goals": promotable_goals,
                    }
                    with self._lock:
                        self._active_holes[hole_id] = hole_rec
                        save(self.active_holes_path, self._active_holes)
                        for p in self._pending_checks:
                            if p.get("check_id") == child_res["check_id"]:
                                p["hole_id"] = hole_id
                        save(self.pending_checks_path, self._pending_checks)
                    return {
                        "end": "done",
                        "status": "pending",
                        "check_status": "pending",
                        "check_id": child_res["check_id"],
                        "hole_id": hole_id,
                        "parent_skill": name,
                        "step_index": idx,
                        "completed_steps": completed_steps,
                        "remaining_steps_count": len(flat_steps) - idx - 1,
                    }
                completed_steps.append({
                    "step_index": idx,
                    "kind": "skill",
                    "skill": child_name,
                    "group_mode": step.get("group_mode", "sequential"),
                    "end": c_end,
                    **({"check_status": c_chk} if c_chk != "none" else {}),
                    **({"result": child_res.get("result")} if child_res.get("result") is not None else {}),
                })
                continue

            if skind == "achieve":
                resolved_goal = str(self._substitute_cdl_args(step["goal"], call_args)).strip()
                hole_check = (
                    self._substitute_cdl_args(step["check"], merged_args)
                    if isinstance(step.get("check"), dict)
                    else None
                )
                max_attempts = int(step.get("max_attempts") or 3)
                # 1. Try promoted/verified skills matching `achieves == goal` at 0-LLM first.
                matched_ok = False
                candidates = self.learning.find_skills_achieving(resolved_goal, exclude=name, promoted_only=True)
                for cand in candidates:
                    cand_name = str(cand["name"])
                    cand_taken = {
                        **(taken or {}),
                        "_step_depth": depth + 1,
                        "_in_hybrid_step": True,
                    }
                    cand_res = self.run_skill(chat, cand_name, merged_args, event, cand_taken)
                    if cand_res.get("end") != "done":
                        continue
                    if hole_check is not None:
                        chk_res = self._evaluate_cdl_check(
                            chat,
                            name,
                            hole_check,
                            args=merged_args,
                            event=event,
                            result_summary=str(cand_res.get("result") or ""),
                            parsed_result=cand_res,
                            place=place,
                            skill_dir=skill_dir,
                            is_precheck=False,
                        )
                        cstatus = str(chk_res.get("status") or "unachieved")
                        if cstatus == "achieved":
                            completed_steps.append({
                                "step_index": idx,
                                "kind": "achieve",
                                "goal": resolved_goal,
                                "group_mode": step.get("group_mode", "sequential"),
                                "resolved_by": f"skill:{cand_name}",
                                "check_status": "achieved",
                            })
                            matched_ok = True
                            break
                        if cstatus == "pending":
                            hole_id = f"hole-{secrets.token_hex(6)}"
                            p_entry = self._register_pending_check(
                                chat,
                                name,
                                hole_check,
                                achieves=resolved_goal,
                                args=merged_args,
                                place=place,
                                taken=taken,
                                commit_policy=str(cdl.get("commit_policy") or "soft"),
                                hole_id=hole_id,
                                counts_in_skill_stats=False,
                            )
                            hole_rec = {
                                "hole_id": hole_id,
                                "parent_skill": name,
                                "parent_achieves": cdl.get("achieves"),
                                "chat": chat,
                                "place": getattr(place, "id", None),
                                "step_kind": "achieve_hole",
                                "step_index": idx,
                                "goal": resolved_goal,
                                "check": hole_check,
                                "step_args": merged_args,
                                "call_args": call_args,
                                "event": event,
                                "steps": flat_steps,
                                "completed_steps": completed_steps,
                                "attempts": 1,
                                "max_attempts": max_attempts,
                                "status": "pending_receipt",
                                "pending_check_id": p_entry["check_id"],
                                "created_at": self.clock(),
                                "node": str((taken or {}).get("node") or "") or None,
                                "matched_path": matched_path,
                                "manual": is_manual,
                                "promotable_goals": promotable_goals,
                            }
                            with self._lock:
                                self._active_holes[hole_id] = hole_rec
                                save(self.active_holes_path, self._active_holes)
                            return {
                                "end": "done",
                                "status": "pending",
                                "check_status": "pending",
                                "check_id": p_entry["check_id"],
                                "hole_id": hole_id,
                                "parent_skill": name,
                                "step_index": idx,
                                "goal": resolved_goal,
                                "resolved_by": f"skill:{cand_name}",
                                "completed_steps": completed_steps,
                                "remaining_steps_count": len(flat_steps) - idx - 1,
                            }
                        # Unachieved -> try next candidate or open hole for L1
                        continue
                    # Hole has no separate check; matched promoted skill succeeded.
                    if cand_res.get("check_status") == "pending" and cand_res.get("check_id"):
                        hole_id = f"hole-{secrets.token_hex(6)}"
                        hole_rec = {
                            "hole_id": hole_id,
                            "parent_skill": name,
                            "parent_achieves": cdl.get("achieves"),
                            "chat": chat,
                            "place": getattr(place, "id", None),
                            "step_kind": "achieve_hole",
                            "step_index": idx,
                            "goal": resolved_goal,
                            "check": None,
                            "step_args": merged_args,
                            "call_args": call_args,
                            "event": event,
                            "steps": flat_steps,
                            "completed_steps": completed_steps,
                            "attempts": 1,
                            "max_attempts": max_attempts,
                            "status": "pending_receipt",
                            "pending_check_id": cand_res["check_id"],
                            "created_at": self.clock(),
                            "node": str((taken or {}).get("node") or "") or None,
                            "matched_path": matched_path,
                            "manual": is_manual,
                            "promotable_goals": promotable_goals,
                        }
                        with self._lock:
                            self._active_holes[hole_id] = hole_rec
                            save(self.active_holes_path, self._active_holes)
                            for p in self._pending_checks:
                                if p.get("check_id") == cand_res["check_id"]:
                                    p["hole_id"] = hole_id
                            save(self.pending_checks_path, self._pending_checks)
                        return {
                            "end": "done",
                            "status": "pending",
                            "check_status": "pending",
                            "check_id": cand_res["check_id"],
                            "hole_id": hole_id,
                            "parent_skill": name,
                            "step_index": idx,
                            "goal": resolved_goal,
                            "completed_steps": completed_steps,
                            "remaining_steps_count": len(flat_steps) - idx - 1,
                        }
                    completed_steps.append({
                        "step_index": idx,
                        "kind": "achieve",
                        "goal": resolved_goal,
                        "group_mode": step.get("group_mode", "sequential"),
                        "resolved_by": f"skill:{cand_name}",
                        "check_status": str(cand_res.get("check_status") or "achieved"),
                    })
                    matched_ok = True
                    break

                if matched_ok:
                    continue

                # 2. No verified skill satisfied the hole -> persist resumable cursor & emit `skill.achieve_hole`.
                hole_id = f"hole-{secrets.token_hex(6)}"
                hole_rec = {
                    "hole_id": hole_id,
                    "parent_skill": name,
                    "parent_achieves": cdl.get("achieves"),
                    "chat": chat,
                    "place": getattr(place, "id", None),
                    "step_kind": "achieve_hole",
                    "step_index": idx,
                    "goal": resolved_goal,
                    "check": hole_check,
                    "step_args": merged_args,
                    "call_args": call_args,
                    "event": event,
                    "steps": flat_steps,
                    "completed_steps": completed_steps,
                    "attempts": 0,
                    "max_attempts": max_attempts,
                    "status": "open",
                    "created_at": self.clock(),
                    "node": str((taken or {}).get("node") or "") or None,
                    "matched_path": matched_path,
                    "manual": is_manual,
                    "promotable_goals": promotable_goals,
                }
                with self._lock:
                    self._active_holes[hole_id] = hole_rec
                    save(self.active_holes_path, self._active_holes)
                self._emit_skill_achieve_hole_event(chat, getattr(place, "id", None), hole_rec)
                hole_payload = {
                    "end": "achieve_hole",
                    "status": "achieve_hole",
                    "hole_id": hole_id,
                    "parent_skill": name,
                    "step_kind": "achieve_hole",
                    "step_index": idx,
                    "goal": resolved_goal,
                    **({"check": hole_check} if hole_check is not None else {}),
                    "group_mode": step.get("group_mode", "sequential"),
                    "attempts": 0,
                    "max_attempts": max_attempts,
                    "completed_steps": completed_steps,
                    "remaining_steps_count": len(flat_steps) - idx - 1,
                    **({"promotable_goals": promotable_goals} if promotable_goals else {}),
                    "resume_hint": (
                        f"Achieve {resolved_goal!r} and call run_skill(name={name!r}, "
                        f"args={{'_resume_hole': {hole_id!r}}}) (or op='resume_hole') for host read-only verification."
                    ),
                    **({"achieves": cdl.get("achieves")} if cdl.get("achieves") else {}),
                }
                self.chats.record(chat, "outcome", verb=f"skill {name}", node=(taken or {}).get("node"), **hole_payload)
                if is_manual and assembled.get("rendered"):
                    hole_payload = {
                        **hole_payload,
                        "situated_context": assembled["rendered"],
                        **({"context_nodes": assembled["nodes"]} if assembled.get("nodes") else {}),
                    }
                return hole_payload

        return self._finalize_hybrid_steps_completion(
            chat,
            name,
            completed_steps=completed_steps,
            call_args=call_args,
            event=event,
            taken=taken,
            place=place,
            skill_dir=skill_dir,
            cdl=cdl,
            assembled=assembled,
        )

    def resume_achieve_hole(
        self,
        chat: str,
        name: str,
        hole_id: str,
        *,
        args: dict | None = None,
        evidence=None,
        taken: dict | None = None,
    ) -> dict:
        """Host-verified resume path for a suspended CDL local `achieve` hole.
        Runs the hole's host read-only `check` (`program` | `observe` | `receipt`) — NEVER
        trusting `model_self_report` — enforces bounded `max_attempts`, and on `achieved`
        automatically resumes the remaining deterministic `steps` to completion."""
        from harness_agent.memory.learning import _normalize_cdl_check, _slug

        slug = _slug(name)
        hid = str(hole_id or "").strip()
        if not hid:
            return {"end": "refused", "error": "resume_hole requires a non-empty hole_id"}
        with self._lock:
            raw_hole = self._active_holes.get(hid)
            if not isinstance(raw_hole, dict):
                return {"end": "refused", "error": f"no active achieve hole {hid!r}"}
            hole = copy.deepcopy(raw_hole)
        if str(hole.get("parent_skill") or "") != slug:
            return {"end": "refused", "error": f"achieve hole {hid!r} belongs to {hole.get('parent_skill')!r}, not {slug!r}"}
        h_status = str(hole.get("status") or "open")
        step_kind = str(hole.get("step_kind") or "achieve_hole")
        step_index = int(hole.get("step_index") or 0)
        if h_status == "exhausted":
            return {
                "end": "unachieved",
                "status": "hole_exhausted",
                "hole_id": hid,
                "step_kind": step_kind,
                "step_index": step_index,
                "goal": hole.get("goal"),
                "attempts": hole.get("attempts", 0),
                "max_attempts": hole.get("max_attempts", 3),
                "reason": "achieve hole already exhausted max_attempts",
            }
        if h_status == "pending_receipt":
            return {
                "end": "done",
                "status": "pending",
                "check_status": "pending",
                "hole_id": hid,
                "step_kind": step_kind,
                "step_index": step_index,
                "check_id": hole.get("pending_check_id"),
                "goal": hole.get("goal"),
            }
        max_attempts = int(hole.get("max_attempts") or 3)
        attempts = int(hole.get("attempts") or 0) + 1
        if attempts > max_attempts:
            with self._lock:
                if hid in self._active_holes:
                    self._active_holes[hid]["status"] = "exhausted"
                    save(self.active_holes_path, self._active_holes)
            return {
                "end": "unachieved",
                "status": "hole_exhausted",
                "hole_id": hid,
                "step_kind": step_kind,
                "step_index": step_index,
                "goal": hole.get("goal"),
                "attempts": attempts - 1,
                "max_attempts": max_attempts,
                "reason": "achieve hole exceeded max_attempts",
            }

        extra_args = {
            k: v
            for k, v in (args or {}).items()
            if k not in ("_resume_hole", "hole_id", "achieved", "signal_source", "goal_verified")
        }
        merged_args = {**dict(hole.get("step_args") or {}), **extra_args}
        meta = self.chats.meta(chat)
        place = self.places.get(hole.get("place") or meta.get("place"))
        skill_dir = self.learning.skills_root / slug
        cdl = self.learning.skill_cdl(slug) if (skill_dir / "SKILL.md").exists() else {}
        hole_check = hole.get("check") if isinstance(hole.get("check"), dict) else None

        # Explicitly reject bare `model_self_report` attempts when no host check exists.
        if hole_check is None:
            obs_raw = None
            if isinstance(evidence, dict):
                if str(evidence.get("signal_source") or "").strip().lower() == "model_self_report":
                    obs_raw = None
                elif isinstance(evidence.get("observe"), dict):
                    obs_raw = dict(evidence["observe"])
                elif evidence.get("verb"):
                    obs_raw = {k: v for k, v in evidence.items() if k in ("verb", "place", "object", "args", "expect")}
            if obs_raw is not None:
                try:
                    hole_check = _normalize_cdl_check({"kind": "observe", **obs_raw}, allow_receipt=False)
                except ValueError as exc:
                    exhausted = attempts >= max_attempts
                    with self._lock:
                        if hid in self._active_holes:
                            self._active_holes[hid]["attempts"] = attempts
                            self._active_holes[hid]["last_check_output"] = f"invalid observe evidence: {exc}"[:500]
                            if exhausted:
                                self._active_holes[hid]["status"] = "exhausted"
                            save(self.active_holes_path, self._active_holes)
                    if exhausted:
                        if step_kind == "declarative_behavior":
                            try:
                                self.learning.record_skill_use(
                                    slug,
                                    False,
                                    reason=f"invalid observe evidence: {exc}",
                                    check_status="unachieved",
                                    has_check=True,
                                    commit_policy=str(cdl.get("commit_policy") or "soft"),
                                    allow_demote=False,
                                )
                            except Exception:
                                pass
                        self._emit_skill_unachieved_event(
                            chat,
                            skill=slug,
                            node=hole.get("node"),
                            achieves=hole.get("goal"),
                            check_output=f"invalid observe evidence: {exc}",
                            matched_path=hole.get("matched_path"),
                            manual=bool(hole.get("manual")),
                            place_id=hole.get("place"),
                            reason="achieve_hole_exhausted",
                            step_kind=step_kind,
                            step_index=step_index,
                            attempts=attempts,
                            max_attempts=max_attempts,
                            hole_id=hid,
                        )
                    return {
                        "end": "unachieved",
                        "status": "hole_exhausted" if exhausted else "achieve_hole",
                        "hole_id": hid,
                        "step_kind": step_kind,
                        "step_index": step_index,
                        "goal": hole.get("goal"),
                        "attempts": attempts,
                        "max_attempts": max_attempts,
                        "reason": f"invalid observe evidence: {exc}",
                    }
            else:
                # Check if a promoted/verified skill now matches `goal`.
                cands = self.learning.find_skills_achieving(str(hole.get("goal") or ""), exclude=slug, promoted_only=True)
                for cand in cands:
                    cand_res = self.run_skill(chat, str(cand["name"]), merged_args, dict(hole.get("event") or {}), {"manual": True, "_step_depth": 1})
                    if cand_res.get("end") == "done" and cand_res.get("check_status") != "pending":
                        with self._lock:
                            self._active_holes.pop(hid, None)
                            save(self.active_holes_path, self._active_holes)
                        completed = list(hole.get("completed_steps") or ())
                        completed.append({
                            "step_index": hole.get("step_index"),
                            "kind": "achieve",
                            "goal": hole.get("goal"),
                            "resolved_by": f"skill:{cand['name']}",
                            "check_status": str(cand_res.get("check_status") or "achieved"),
                        })
                        return self._execute_hybrid_steps_from(
                            chat,
                            slug,
                            flat_steps=list(hole.get("steps") or ()),
                            start_index=step_index + 1,
                            completed_steps=completed,
                            call_args=dict(hole.get("call_args") or {}),
                            event=dict(hole.get("event") or {}),
                            taken=taken or {"manual": bool(hole.get("manual"))},
                            place=place,
                            skill_dir=skill_dir,
                            cdl=cdl,
                            assembled={},
                        )
                # Fail-closed: NEVER trust `model_self_report` or unverified claim.
                exhausted = attempts >= max_attempts
                fail_reason = "achieve hole requires a host read-only check, read-only observe evidence, or a verified skill achieving the goal; model_self_report is never trusted"
                with self._lock:
                    if hid in self._active_holes:
                        self._active_holes[hid]["attempts"] = attempts
                        self._active_holes[hid]["last_check_output"] = fail_reason[:500]
                        if exhausted:
                            self._active_holes[hid]["status"] = "exhausted"
                        save(self.active_holes_path, self._active_holes)
                if exhausted:
                    if step_kind == "declarative_behavior":
                        try:
                            self.learning.record_skill_use(
                                slug,
                                False,
                                reason=fail_reason,
                                check_status="unachieved",
                                has_check=True,
                                commit_policy=str(cdl.get("commit_policy") or "soft"),
                                allow_demote=False,
                            )
                        except Exception:
                            pass
                    self._emit_skill_unachieved_event(
                        chat,
                        skill=slug,
                        node=hole.get("node"),
                        achieves=hole.get("goal"),
                        check_output=fail_reason,
                        matched_path=hole.get("matched_path"),
                        manual=bool(hole.get("manual")),
                        place_id=hole.get("place"),
                        reason="achieve_hole_exhausted",
                        step_kind=step_kind,
                        step_index=step_index,
                        attempts=attempts,
                        max_attempts=max_attempts,
                        hole_id=hid,
                    )
                return {
                    "end": "unachieved",
                    "status": "hole_exhausted" if exhausted else "achieve_hole",
                    "hole_id": hid,
                    "step_kind": step_kind,
                    "step_index": step_index,
                    "goal": hole.get("goal"),
                    "check_status": "unachieved",
                    "attempts": attempts,
                    "max_attempts": max_attempts,
                    "attempts_remaining": max(0, max_attempts - attempts),
                    "reason": fail_reason,
                }

        # Evaluate host read-only `check` (`program` | `observe` | `receipt`).
        chk_res = self._evaluate_cdl_check(
            chat,
            slug,
            hole_check,
            args=merged_args,
            event=dict(hole.get("event") or {}),
            result_summary="",
            parsed_result=None,
            place=place,
            skill_dir=skill_dir,
            is_precheck=False,
        )
        cstatus = str(chk_res.get("status") or "unachieved")
        coutput = str(chk_res.get("output") or "")[:2000]

        if cstatus == "pending":
            p_entry = self._register_pending_check(
                chat,
                slug,
                hole_check,
                achieves=str(hole.get("goal") or ""),
                args=merged_args,
                place=place,
                taken=taken or {"manual": bool(hole.get("manual")), "node": hole.get("node"), "path": hole.get("matched_path")},
                commit_policy=str(cdl.get("commit_policy") or "soft"),
                hole_id=hid,
                counts_in_skill_stats=False,
            )
            with self._lock:
                if hid in self._active_holes:
                    self._active_holes[hid]["attempts"] = attempts
                    self._active_holes[hid]["status"] = "pending_receipt"
                    self._active_holes[hid]["pending_check_id"] = p_entry["check_id"]
                    save(self.active_holes_path, self._active_holes)
            return {
                "end": "done",
                "status": "pending",
                "check_status": "pending",
                "check_id": p_entry["check_id"],
                **({"deadline_at": p_entry["deadline_at"]} if p_entry.get("deadline_at") is not None else {}),
                "hole_id": hid,
                "step_kind": step_kind,
                "step_index": step_index,
                "goal": hole.get("goal"),
                "attempts": attempts,
                "max_attempts": max_attempts,
                "remaining_steps_count": max(0, len(hole.get("steps") or ()) - step_index - 1),
            }

        if cstatus != "achieved":
            exhausted = attempts >= max_attempts
            with self._lock:
                if hid in self._active_holes:
                    self._active_holes[hid]["attempts"] = attempts
                    self._active_holes[hid]["last_check_output"] = coutput[:500]
                    if exhausted:
                        self._active_holes[hid]["status"] = "exhausted"
                    save(self.active_holes_path, self._active_holes)
            if exhausted:
                if step_kind == "declarative_behavior":
                    try:
                        self.learning.record_skill_use(
                            slug,
                            False,
                            reason=coutput or "achieve hole exhausted max_attempts",
                            check_status="unachieved",
                            has_check=True,
                            commit_policy=str(cdl.get("commit_policy") or "soft"),
                            allow_demote=False,
                        )
                    except Exception:
                        pass
                self._emit_skill_unachieved_event(
                    chat,
                    skill=slug,
                    node=hole.get("node"),
                    achieves=hole.get("goal"),
                    check_output=coutput or "achieve hole exhausted max_attempts",
                    matched_path=hole.get("matched_path"),
                    manual=bool(hole.get("manual")),
                    place_id=hole.get("place"),
                    reason="achieve_hole_exhausted",
                    step_kind=step_kind,
                    step_index=step_index,
                    attempts=attempts,
                    max_attempts=max_attempts,
                    hole_id=hid,
                )
            return {
                "end": "unachieved",
                "status": "hole_exhausted" if exhausted else "achieve_hole",
                "hole_id": hid,
                "step_kind": step_kind,
                "step_index": step_index,
                "goal": hole.get("goal"),
                "check_status": "unachieved",
                "check_output": coutput,
                **({"l4_rejected": True} if chk_res.get("l4_rejected") else {}),
                "attempts": attempts,
                "max_attempts": max_attempts,
                "attempts_remaining": max(0, max_attempts - attempts),
            }

        # Host check passed (`achieved`): record goal verification, remove hole cursor, and resume remaining steps!
        with self._lock:
            self._active_holes.pop(hid, None)
            save(self.active_holes_path, self._active_holes)
        try:
            exp_place, exp_trust = self._experience_place_and_trust(chat)
            self.experience.record_self_action(
                chat=chat,
                place=exp_place,
                trust=exp_trust,
                origin="deliberate",
                trigger=f"resume_hole({slug}:{hid})",
                trigger_event={"kind": "skill.achieve_hole_verified", "hole_id": hid, "goal": hole.get("goal")},
                branch=hole.get("node") or None,
                skill=slug,
                status="completed",
                outcome=coutput or f"achieve hole {hid} verified",
                signal_source="host_check",
                signal_kind="goal_completion",
                goal_verified=True,
                check_status="achieved",
                achieves=hole.get("goal"),
            )
        except Exception:
            pass
        if step_kind == "declarative_behavior":
            try:
                self.learning.record_skill_use(
                    slug,
                    True,
                    reason=coutput or f"declarative behavior {slug} achieved",
                    check_status="achieved",
                    has_check=True,
                    commit_policy=str(cdl.get("commit_policy") or "soft"),
                    allow_demote=False,
                )
            except Exception:
                pass
            outcome = {
                "end": "done",
                "status": "completed",
                "behavior": slug,
                "skill": slug,
                "step_kind": "declarative_behavior",
                "step_index": step_index,
                "hole_id": hid,
                "achieves": hole.get("goal"),
                "check_status": "achieved",
                "check_output": coutput,
                "attempts": attempts,
                "max_attempts": max_attempts,
            }
            self.chats.record(
                chat,
                "outcome",
                verb=f"skill {slug}",
                node=hole.get("node") or (taken or {}).get("node"),
                **outcome,
            )
            return outcome
        completed = list(hole.get("completed_steps") or ())
        completed.append({
            "step_index": hole.get("step_index"),
            "kind": "achieve",
            "goal": hole.get("goal"),
            "resolved_by": "l1_verified",
            "check_status": "achieved",
            "check_output": coutput,
        })
        return self._execute_hybrid_steps_from(
            chat,
            slug,
            flat_steps=list(hole.get("steps") or ()),
            start_index=step_index + 1,
            completed_steps=completed,
            call_args=dict(hole.get("call_args") or {}),
            event=dict(hole.get("event") or {}),
            taken=taken or {"manual": bool(hole.get("manual")), "node": hole.get("node"), "path": hole.get("matched_path")},
            place=place,
            skill_dir=skill_dir,
            cdl=cdl,
            assembled={},
        )

    def _direct_dispatch_gate(self, chat, name, program_path: Path, place) -> dict | None:
        """Safety verdict for a tree-dispatched (0-model) program run; None means it may run."""
        effect, why = _skill_program_effect(program_path)
        if effect in ("read", "change"):
            return None
        try:
            verdict, reason = self.check(chat, f"skill.{name}", place=place, effect=effect, level="own")
        except Exception as error:  # fail closed: an irreversible effect never runs unjudged
            verdict, reason = "refuse", f"safety check failed: {error}"
        if verdict == "allow":
            return None
        return {
            "end": "refused",
            "reason": (
                f"skill {name!r} would {effect} ({why}); tree dispatch is {verdict}: "
                f"{reason or 'not allowed on its own'}"
            ),
            "effect": effect,
            "verdict": verdict,
            "l4_rejected": True,
        }

    def run_skill(self, chat, name, args, event, taken) -> dict:
        """Execute a builtin lifecycle skill, a verified learned program skill, or activate a
        learned non-code behavior (`SKILL.md`). Always runs 0-LLM Behavior Tree reflection on
        `action == name` so multidimensional context branches (Action / Place / Time / Selector
        overrides) inject incrementally with per-turn deduplication."""
        if name in ("builtin.summary", "builtin.morning_brief"):
            self.calendar.record_summary(self.clock())
            return {"end": "done"}
        if name == "builtin.review":
            explicit_chat = (event.get("data") or {}).get("chat") if isinstance(event, dict) else None
            if explicit_chat:
                self.learning.run_review_async(explicit_chat)
            else:
                targets = self.learning.drain_ready_reviews()
                for target_chat in targets or [chat]:
                    self.learning.run_review_async(target_chat)
            self.held.discard("quiet_review")
            return {"end": "done"}
        if name == "builtin.dream":
            self.learning.run_dream_async()
            return {"end": "done"}
        if name in MAINTENANCE_SKILLS or name == "builtin.evolve_blank":
            return self.maintenance.run_skill(
                chat,
                name,
                args=args if isinstance(args, dict) else None,
                branch=(taken or {}).get("node"),
            )
        meta = self.chats.meta(chat)
        place = self.places.get(meta.get("place"))
        kind = place.kind if place is not None else None
        place_policy = places_module.proactive(self.identity, place.row) if place is not None else "do"
        if (
            place is not None
            and place_policy == "off"
            and (place.row.get("channel") or (place.id and place.id in self.channel_kinds))
            and not places_module.is_explicit_off(self.identity, {"id": str(place.id or ""), **(place.row or {})})
        ):
            place_policy = "learn"
        row, skill_dir, is_global_skill = self._resolve_skill_entry(name)
        program_path = self._resolve_skill_program(name, skill_dir, is_global_skill)
        has_unapproved_program = (
            program_path is None
            and (
                (skill_dir / "program.proposed.py").is_file()
                or (is_global_skill and (skill_dir / "program.py").is_file())
            )
        )
        skill_md_path = skill_dir / "SKILL.md"
        cdl = (
            {k: row[k] for k in CDL_FRONTMATTER_KEYS if k in row}
            if (is_global_skill and isinstance(row, dict))
            else (self.learning.skill_cdl(name) if skill_md_path.exists() else {})
        )
        cdl_achieves = cdl.get("achieves")
        cdl_check = cdl.get("check") if isinstance(cdl.get("check"), dict) else None
        cdl_assert_pre = cdl.get("assert_pre") if isinstance(cdl.get("assert_pre"), list) else []
        cdl_commit_policy = str(cdl.get("commit_policy") or "soft").strip().lower()
        cdl_steps = cdl.get("steps") if isinstance(cdl.get("steps"), (dict, list)) else None
        is_manual = bool((taken or {}).get("manual"))
        act_desc = {
            "name": name,
            "verb": name,
            "place": place.id if place is not None else None,
            "args": args if isinstance(args, dict) else {},
        }
        blocked, assembled = self._assemble_action_reflex(chat, act_desc) if is_manual else (None, {})
        if blocked is not None:
            self.chats.record(chat, "outcome", verb=f"skill {name}", node=(taken or {}).get("node"), **blocked)
            return blocked
        # Host-verified resume path for a suspended CDL achieve hole via `args={'_resume_hole': hole_id}`.
        if isinstance(args, dict) and args.get("_resume_hole"):
            return self.resume_achieve_hole(
                chat,
                name,
                str(args["_resume_hole"]),
                args=args,
                taken=taken,
            )
        # CDL hybrid `steps` execution (`sequential` / `unordered` / `promotable` + local `achieve` holes).
        if row is not None and not row.get("archived") and cdl_steps:
            from harness_agent.memory.learning import flatten_cdl_steps

            if place is not None and place_policy == "off":
                outcome = {"end": "refused", "reason": f"place {place.id!r} proactive policy is 'off'"}
                self.chats.record(chat, "outcome", verb=f"skill {name}", node=(taken or {}).get("node"), **outcome)
                return outcome
            if cdl_assert_pre:
                for pre_spec in cdl_assert_pre:
                    pre_res = self._evaluate_cdl_check(
                        chat,
                        name,
                        pre_spec,
                        args=args if isinstance(args, dict) else {},
                        event=event if isinstance(event, dict) else {},
                        result_summary="",
                        parsed_result=None,
                        place=place,
                        skill_dir=skill_dir,
                        is_precheck=True,
                    )
                    if pre_res.get("status") != "achieved":
                        outcome = {
                            "end": "refused",
                            "reason": f"assert_pre failed: {pre_res.get('output') or 'precondition not met'}",
                            "check_output": str(pre_res.get("output") or ""),
                            **({"l4_rejected": True} if pre_res.get("l4_rejected") else {}),
                            **({"achieves": cdl_achieves} if cdl_achieves else {}),
                        }
                        self.chats.record(chat, "outcome", verb=f"skill {name}", node=(taken or {}).get("node"), **outcome)
                        return outcome
            flat_steps = flatten_cdl_steps(cdl_steps)
            if flat_steps:
                return self._execute_hybrid_steps_from(
                    chat,
                    name,
                    flat_steps=flat_steps,
                    start_index=0,
                    completed_steps=[],
                    call_args=dict(args) if isinstance(args, dict) else {},
                    event=dict(event) if isinstance(event, dict) else {},
                    taken=taken,
                    place=place,
                    skill_dir=skill_dir,
                    cdl=cdl,
                    assembled=assembled,
                )
        # Learned non-code behavior (`SKILL.md` without `program.py`): activating it loads its
        # universal instructions, records real usage, and returns Behavior Tree situated context.
        # When both `achieves` and `check` are declared, wire into a single-step host-verified
        # `achieve_hole` (`step_kind='declarative_behavior'`) rather than returning `end='done'`
        # immediately.
        if is_manual and row is not None and not row.get("archived") and program_path is None and not has_unapproved_program and skill_md_path.exists():
            instructions = (
                skill_md_path.read_text(encoding="utf-8", errors="replace")
                if is_global_skill
                else self.learning.read_skill(name)
            )
            if cdl_achieves and cdl_check is not None:
                from harness_agent.memory.learning import DEFAULT_ACHIEVE_MAX_ATTEMPTS

                call_args = dict(args) if isinstance(args, dict) else {}
                resolved_goal = str(self._substitute_cdl_args(cdl_achieves, call_args)).strip() or str(cdl_achieves)
                raw_path = (taken or {}).get("path") if isinstance(taken, dict) else None
                matched_path = [str(p) for p in raw_path if str(p)] if isinstance(raw_path, (list, tuple)) else []
                hole_id = f"hole-{secrets.token_hex(6)}"
                max_attempts = DEFAULT_ACHIEVE_MAX_ATTEMPTS
                hole_rec = {
                    "hole_id": hole_id,
                    "parent_skill": name,
                    "parent_achieves": cdl_achieves,
                    "step_kind": "declarative_behavior",
                    "step_index": 0,
                    "goal": resolved_goal,
                    "check": copy.deepcopy(cdl_check),
                    "steps": [],
                    "completed_steps": [],
                    "attempts": 0,
                    "max_attempts": max_attempts,
                    "status": "open",
                    "created_at": self.clock(),
                    "manual": True,
                    "chat": chat,
                    "place": getattr(place, "id", None),
                    "call_args": call_args,
                    "step_args": dict(call_args),
                    "event": dict(event) if isinstance(event, dict) else {},
                    "node": str((taken or {}).get("node") or "") or None,
                    "matched_path": matched_path,
                }
                with self._lock:
                    self._active_holes[hole_id] = hole_rec
                    save(self.active_holes_path, self._active_holes)
                outcome = {
                    "end": "achieve_hole",
                    "status": "achieve_hole",
                    "behavior": name,
                    "instructions": instructions,
                    "achieves": cdl_achieves,
                    "hole_id": hole_id,
                    "step_kind": "declarative_behavior",
                    "step_index": 0,
                    "goal": resolved_goal,
                    "check": copy.deepcopy(cdl_check),
                    "attempts": 0,
                    "max_attempts": max_attempts,
                    "resume_hint": (
                        f"Achieve {resolved_goal!r} and call run_skill(name={name!r}, "
                        f"op='resume_hole', args={{'hole_id': {hole_id!r}}}) "
                        f"(or args={{'_resume_hole': {hole_id!r}}}) for host read-only verification."
                    ),
                    **({"situated_context": assembled["rendered"]} if assembled.get("rendered") else {}),
                    **({"context_nodes": assembled["nodes"]} if assembled.get("nodes") else {}),
                }
                self.chats.record(
                    chat,
                    "outcome",
                    verb=f"skill {name}",
                    node=(taken or {}).get("node"),
                    end="achieve_hole",
                    status="achieve_hole",
                    hole_id=hole_id,
                    step_kind="declarative_behavior",
                    step_index=0,
                    goal=resolved_goal,
                    achieves=cdl_achieves,
                )
                return outcome
            if not is_global_skill:
                try:
                    self.learning.record_skill_use(name, True)
                except Exception:
                    pass
            outcome = {
                "end": "done",
                "behavior": name,
                "instructions": instructions,
                **({"achieves": cdl_achieves} if cdl_achieves else {}),
                **({"situated_context": assembled["rendered"]} if assembled.get("rendered") else {}),
                **({"context_nodes": assembled["nodes"]} if assembled.get("nodes") else {}),
            }
            self.chats.record(chat, "outcome", verb=f"skill {name}", node=(taken or {}).get("node"), end="done")
            return outcome
        executed = False
        elapsed = 0.0
        escalate_reason = None
        permanent_missing_program = False
        parsed_result = None
        check_status = "none"
        check_output = ""
        l4_check_rejected = False
        if row is None or row.get("archived") or program_path is None:
            if has_unapproved_program:
                outcome = {"end": "refused", "reason": f"skill {name!r} has an unapproved program waiting for its own test"}
            else:
                outcome = {"end": "refused", "reason": f"no skill {name!r} with a program"}
            permanent_missing_program = not is_manual
        elif kind == "ssh":
            outcome = {"end": "refused", "reason": "local skill programs cannot execute directly inside a remote SSH workspace"}
        elif place is not None and place_policy == "off":
            outcome = {"end": "refused", "reason": f"place {place.id!r} proactive policy is 'off'"}
        elif place is not None and place_policy == "learn":
            ro_ok, ro_reason = _is_read_only_skill(program_path)
            if not ro_ok:
                outcome = {"end": "refused", "reason": f"place {place.id!r} is read-only ('learn'): {ro_reason}"}
            else:
                outcome = None
        elif kind not in ("folder", None) and row.get("evidence", "proposed") == "proposed" and not is_manual:
            outcome = {"end": "refused", "reason": f"the tree calls a skill here only once it passes self-test "
                                                   f"({name} is {row['evidence']}); the model may call it by hand"}
        else:
            outcome = None

        # A program the tree dispatches with zero model calls acts on the agent's own initiative.
        # Reversible work runs; an irreversible effect (delete, send/publish/pay, a write beyond
        # this place) goes through the same safety layer as any other action, at level `own`.
        # Anything short of `allow` does not run here: the model is woken with the reason and
        # can carry it out through the normal, approval-aware path.
        if outcome is None and not is_manual:
            gate = self._direct_dispatch_gate(chat, name, program_path, place)
            if gate is not None:
                outcome = gate
                escalate_reason = gate["reason"][:300]

        # Run CDL read-only `assert_pre` assertions before executing the skill body.
        if outcome is None and cdl_assert_pre:
            for pre_spec in cdl_assert_pre:
                pre_res = self._evaluate_cdl_check(
                    chat,
                    name,
                    pre_spec,
                    args=args if isinstance(args, dict) else {},
                    event=event if isinstance(event, dict) else {},
                    result_summary="",
                    parsed_result=None,
                    place=place,
                    skill_dir=skill_dir,
                    is_precheck=True,
                )
                if pre_res.get("status") != "achieved":
                    outcome = {
                        "end": "refused",
                        "reason": f"assert_pre failed: {pre_res.get('output') or 'precondition not met'}",
                        "check_output": str(pre_res.get("output") or ""),
                        **({"l4_rejected": True} if pre_res.get("l4_rejected") else {}),
                        **({"achieves": cdl_achieves} if cdl_achieves else {}),
                    }
                    break

        # Pre-execution baseline check for non-receipt (`program` / `observe`) checks:
        # enforces L4 read-only guard fail-closed BEFORE running program.py and detects
        # pre-existing already-satisfied state or vacuous checks so they do not grant credit.
        baseline_already_satisfied = False
        if (
            outcome is None
            and cdl_check is not None
            and str(cdl_check.get("kind") or "").strip().lower() in ("program", "observe")
        ):
            baseline_res = self._evaluate_cdl_check(
                chat,
                name,
                cdl_check,
                args=args if isinstance(args, dict) else {},
                event=event if isinstance(event, dict) else {},
                result_summary="",
                parsed_result=None,
                place=place,
                skill_dir=skill_dir,
                is_precheck=True,
            )
            if baseline_res.get("l4_rejected"):
                check_status = "unachieved"
                check_output = str(baseline_res.get("output") or "")[:2000]
                l4_check_rejected = True
                outcome = {
                    "end": "unachieved",
                    "check_status": "unachieved",
                    "check_output": check_output,
                    "l4_rejected": True,
                    **({"achieves": cdl_achieves} if cdl_achieves else {}),
                }
            else:
                baseline_already_satisfied = baseline_res.get("status") == "achieved"

        if outcome is None:
            import subprocess
            import sys as _sys

            folder = getattr(place, "folder", None) or self.identity.directory
            is_folder_place = bool(place is not None and place.kind == "folder" and hasattr(place, "_snapshot"))
            skill_before_snap = place._snapshot() if is_folder_place else None
            runner = (
                "import inspect, json, sys, runpy\n"
                "space = runpy.run_path(sys.argv[1])\n"
                "skill_name = sys.argv[2]\n"
                "fn = space.get('main') or space.get(skill_name)\n"
                "if not callable(fn):\n"
                "    pubs = [v for k, v in space.items() if not k.startswith('_') and callable(v) and getattr(v, '__module__', '') == '<run_path>']\n"
                "    fn = pubs[0] if len(pubs) == 1 else None\n"
                "if fn is None:\n"
                "    raise KeyError(f'no entrypoint main or {skill_name} in skill')\n"
                "data = json.load(sys.stdin)\n"
                "ev = data.get('event') or {}\n"
                "ev_data = ev.get('data') if isinstance(ev, dict) and isinstance(ev.get('data'), dict) else {}\n"
                "explicit_args = data.get('args') or {}\n"
                "kw = {**ev_data, **explicit_args}\n"
                "sig = inspect.signature(fn)\n"
                "for _ctx_k in ('waiting', 'now', 'chat_busy'):\n"
                "    if _ctx_k in sig.parameters and _ctx_k not in explicit_args:\n"
                "        kw[_ctx_k] = data.get(_ctx_k)\n"
                "params = list(sig.parameters.values())\n"
                "has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)\n"
                "pos_params = [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]\n"
                "if not params:\n"
                "    result = fn()\n"
                "elif has_var_kw and pos_params:\n"
                "    result = fn(ev, **kw) if pos_params[0].name not in kw else fn(**kw)\n"
                "elif has_var_kw:\n"
                "    result = fn(**kw)\n"
                "elif len(pos_params) == 1 and pos_params[0].name not in kw:\n"
                "    result = fn(ev)\n"
                "else:\n"
                "    call_kw = {k: v for k, v in kw.items() if k in sig.parameters}\n"
                "    result = fn(ev, **call_kw) if pos_params and pos_params[0].name not in call_kw else fn(**call_kw)\n"
                "print(json.dumps(result, default=str))\n"
            )
            now_ts = float(self.clock())
            claimed_seqs = self._claimed_consume_seqs(chat)
            with self._lock:
                raw_waiting = list(self.waiting.get(chat) or ())
            waiting_snapshot = [
                r for r in raw_waiting
                if isinstance(r, dict) and r.get("scope") != "muted" and r.get("seq") not in claimed_seqs
            ]
            if isinstance(event, dict) and event.get("kind") and event.get("scope") != "muted":
                ev_seq = event.get("seq")
                if ev_seq is not None:
                    if ev_seq not in claimed_seqs and not any(r.get("seq") == ev_seq for r in waiting_snapshot):
                        waiting_snapshot.append(event)
                elif event not in waiting_snapshot:
                    waiting_snapshot.append(event)
            scoped_seqs = self._valid_seqs((taken or {}).get("_scoped_seqs"))
            if scoped_seqs:
                by_seq = {r.get("seq"): r for r in waiting_snapshot if isinstance(r.get("seq"), int) and not isinstance(r.get("seq"), bool)}
                waiting_snapshot = [by_seq[s] for s in scoped_seqs if s in by_seq]
            chat_busy_flag = False if is_manual else self._chat_has_active_or_queued_work(chat)
            started = time.monotonic()
            executed = True
            try:
                from harness.sdk import hidden_window_kwargs

                done = subprocess.run(
                    [_sys.executable, "-c", runner, str(program_path), name],
                    input=json.dumps(
                        {
                            "event": event or {},
                            "args": args or {},
                            "waiting": waiting_snapshot,
                            "now": now_ts,
                            "chat_busy": chat_busy_flag,
                        },
                        default=str,
                    ),
                    text=True, capture_output=True, cwd=str(folder), timeout=600, encoding="utf-8",
                    **hidden_window_kwargs(),
                )
                elapsed = round(max(0.0, time.monotonic() - started), 3)
                raw_stdout = done.stdout or ""
                stdout = raw_stdout[-2000:]
                outcome = {"end": "done" if done.returncode == 0 else "failed",
                           "result": stdout[-1000:], **({"reason": done.stderr[-500:]} if done.returncode else {})}
                if done.returncode == 0 and raw_stdout.strip():
                    last_line = raw_stdout.rstrip().rsplit("\n", 1)[-1]
                    if len(last_line) <= 262144:
                        try:
                            parsed_result = json.loads(last_line)
                            if isinstance(parsed_result, dict):
                                if parsed_result.get("escalate"):
                                    escalate_reason = str(parsed_result["escalate"])[:300]
                                raw_rin = parsed_result.get("recheck_in")
                                recheck_in = (
                                    max(0.0, min(86400.0, float(raw_rin)))
                                    if (not isinstance(raw_rin, bool) and isinstance(raw_rin, (int, float)) and math.isfinite(float(raw_rin)))
                                    else None
                                )
                                allowed_seqs = {r.get("seq") for r in waiting_snapshot if isinstance(r.get("seq"), int) and not isinstance(r.get("seq"), bool)}
                                valid_cseqs = [s for s in self._valid_seqs(parsed_result.get("consume_seqs")) if s in allowed_seqs]
                                if bool(parsed_result.get("defer")) or (recheck_in is not None and not escalate_reason and not valid_cseqs):
                                    outcome["defer"] = True
                                    if recheck_in is not None:
                                        outcome["recheck_in"] = recheck_in
                                else:
                                    if "recheck_in" in parsed_result:
                                        outcome["recheck_in"] = recheck_in
                                    if valid_cseqs:
                                        outcome["consume_seqs"] = valid_cseqs
                                        if escalate_reason:
                                            outcome["keep_waiting"] = True
                        except ValueError:
                            pass
            except subprocess.TimeoutExpired:
                elapsed = round(max(0.0, time.monotonic() - started), 3)
                outcome = {"end": "unknown", "reason": "the skill ran out of time"}
            finally:
                if is_folder_place and skill_before_snap is not None:
                    skill_after_snap = place._snapshot()
                    wrote = {rel: mt for rel, mt in skill_after_snap.items() if skill_before_snap.get(rel) != mt}
                    deleted = {rel for rel in skill_before_snap if rel not in skill_after_snap}
                    if wrote or deleted:
                        target_map = self._place_own_writes if is_manual else self._place_skill_writes
                        prev = target_map.get(place.id)
                        if prev and (time.monotonic() - prev[2]) <= 15.0:
                            merged_wrote = {**prev[0], **wrote}
                            merged_deleted = (prev[1] | deleted) - set(wrote)
                        else:
                            merged_wrote, merged_deleted = wrote, deleted
                        target_map[place.id] = (merged_wrote, merged_deleted, time.monotonic())

        # Host real-state post-check for skills declaring CDL `check`.
        is_deferred = bool(isinstance(outcome, dict) and outcome.get("defer"))
        exec_ok = bool(executed and outcome.get("end") == "done")
        pending_entry = None
        if exec_ok and not is_deferred and cdl_check is not None:
            chk_res = self._evaluate_cdl_check(
                chat,
                name,
                cdl_check,
                args=args if isinstance(args, dict) else {},
                event=event if isinstance(event, dict) else {},
                result_summary=str(outcome.get("result") or ""),
                parsed_result=parsed_result,
                place=place,
                skill_dir=skill_dir,
                is_precheck=False,
            )
            check_status = str(chk_res.get("status") or "unachieved")
            check_output = str(chk_res.get("output") or "")[:2000]
            l4_check_rejected = bool(chk_res.get("l4_rejected"))
            if check_status == "achieved" and baseline_already_satisfied:
                check_status = "already_satisfied"
                note = "check was already satisfied before execution (pre-existing state or vacuous check); no achievement credit granted"
                check_output = f"{check_output}; {note}" if check_output else note
                outcome["already_satisfied"] = True
            outcome["check_status"] = check_status
            if check_output:
                outcome["check_output"] = check_output
            if cdl_achieves:
                outcome["achieves"] = cdl_achieves
            if l4_check_rejected:
                outcome["l4_rejected"] = True
            if check_status == "pending":
                pending_entry = self._register_pending_check(
                    chat,
                    name,
                    cdl_check,
                    achieves=cdl_achieves,
                    args=args if isinstance(args, dict) else {},
                    place=place,
                    taken=taken,
                    commit_policy=cdl_commit_policy,
                    counts_in_skill_stats=True,
                )
                outcome["check_id"] = pending_entry["check_id"]
                if pending_entry.get("deadline_at") is not None:
                    outcome["deadline_at"] = pending_entry["deadline_at"]
            elif check_status == "unachieved":
                outcome["end"] = "unachieved"
        elif executed and not is_deferred and cdl_achieves:
            outcome["achieves"] = cdl_achieves

        if executed and not is_deferred:
            if not is_global_skill:
                try:
                    self.learning.record_skill_use(
                        name,
                        exec_ok,
                        reason=str(outcome.get("reason") or check_output or ""),
                        seconds=elapsed,
                        check_status=check_status if cdl_check is not None else None,
                        has_check=cdl_check is not None,
                        commit_policy=cdl_commit_policy,
                    )
                except Exception:
                    pass
            should_record_exp = (not is_manual) or (cdl_check is not None and check_status in ("achieved", "unachieved", "pending", "already_satisfied"))
            if should_record_exp:
                try:
                    exp_place, exp_trust = self._experience_place_and_trust(chat)
                    end_state = str(outcome.get("end") or "failed")
                    raw_result = str(outcome.get("result") or "").strip()
                    raw_reason = str(outcome.get("reason") or "").strip()
                    if end_state == "done":
                        out_detail = (
                            check_output
                            if (cdl_check is not None and check_status in ("pending", "already_satisfied") and check_output)
                            else (f"skill output (unverified data): {raw_result}" if raw_result else end_state)
                        )
                    elif end_state == "unachieved":
                        out_detail = check_output or (f"skill output (unverified data): {raw_result}" if raw_result else "unachieved")
                    else:
                        out_detail = raw_reason or (f"skill output (unverified data): {raw_result}" if raw_result else end_state)
                    trigger_label = self._format_trigger_label(event, taken) if not is_manual else f"run_skill({name})"
                    fired_node = str((taken or {}).get("node") or "")
                    first_fire_prov = (
                        self._consume_authorized_first_fire_provenance(fired_node, chat)
                        if (fired_node and not is_manual)
                        else None
                    )
                    if first_fire_prov is not None and isinstance(outcome, dict):
                        outcome["first_fire_provenance"] = first_fire_prov
                    exp_kwargs: dict = {}
                    if cdl_check is not None and check_status == "achieved":
                        exp_status = "completed"
                        exp_kwargs.update(
                            signal_source="host_check",
                            signal_kind="goal_completion",
                            goal_verified=True,
                            check_status="achieved",
                        )
                    elif cdl_check is not None and check_status == "already_satisfied":
                        exp_status = "completed"
                        exp_kwargs.update(
                            signal_source="host_check",
                            signal_kind="transport_receipt",
                            goal_verified=False,
                            check_status="already_satisfied",
                        )
                    elif cdl_check is not None and check_status == "pending":
                        exp_status = "pending"
                        exp_kwargs.update(
                            signal_source="host_check",
                            signal_kind="transport_receipt",
                            goal_verified=False,
                            check_status="pending",
                        )
                    elif cdl_check is not None and check_status == "unachieved":
                        exp_status = "unachieved"
                        exp_kwargs.update(
                            signal_source="host_check",
                            signal_kind="transport_receipt",
                            goal_verified=False,
                            check_status="unachieved",
                        )
                    else:
                        exp_status = "completed" if end_state == "done" else "failed"
                        if cdl_check is not None and check_status != "none":
                            exp_kwargs["check_status"] = check_status
                    if cdl_achieves:
                        exp_kwargs["achieves"] = cdl_achieves
                    self.experience.record_self_action(
                        chat=chat,
                        place=exp_place,
                        trust=exp_trust,
                        origin="deliberate" if is_manual else "habit",
                        trigger=trigger_label,
                        trigger_event=self._compact_trigger_event(event, taken=taken, summary=trigger_label),
                        branch=fired_node or None,
                        skill=name,
                        tool_args=args if isinstance(args, dict) and args else None,
                        status=exp_status,
                        outcome=out_detail,
                        source_event_seqs=(first_fire_prov.get("source_event_seqs") if first_fire_prov else None),
                        first_fire_provenance=first_fire_prov,
                        **exp_kwargs,
                    )
                except Exception:
                    pass
            # Record CDL skill runs directly into `decision-trace.jsonl` when not inside an
            # active wake turn that will already record the turn's trace entry.
            if (cdl_achieves or cdl_check is not None) and (not is_manual or chat not in self.busy):
                try:
                    raw_path = (taken or {}).get("path") if isinstance(taken, dict) else None
                    t_path = [str(p) for p in raw_path if str(p)] if isinstance(raw_path, (list, tuple)) else []
                    t_decision = (
                        "error" if outcome.get("end") in ("failed", "unknown")
                        else (f"skill_{check_status}" if check_status != "none" else "acted")
                    )
                    self.compiler.trace.append({
                        "time": self.clock(),
                        "chat": chat,
                        "place": getattr(place, "id", None),
                        "place_kind": place.kind if place is not None else None,
                        "trigger_node": str((taken or {}).get("node") or "") or None,
                        **({"matched_path": t_path} if t_path else {}),
                        "event_kind": (event.get("kind") if isinstance(event, dict) else None) or f"skill.{name}",
                        "scope": (event.get("scope") if isinstance(event, dict) else None) or "internal",
                        "addressed": bool((event or {}).get("addressed", False)) if isinstance(event, dict) else False,
                        "decision": t_decision,
                        "skills_used": [name],
                        "verbs_used": [],
                        **({"achieves": cdl_achieves} if cdl_achieves else {}),
                        "check_status": check_status,
                        **({"check_id": pending_entry["check_id"]} if pending_entry else {}),
                    })
                except Exception:
                    pass

        if not is_deferred:
            self.chats.record(chat, "outcome", verb=f"skill {name}", node=(taken or {}).get("node"), **outcome)
        if escalate_reason:
            node_name = str((taken or {}).get("node") or name)
            esc_ev = {
                "kind": "skill.escalated",
                "scope": "internal",
                "place": getattr(place, "id", None),
                "time": self.clock(),
                "addressed": False,
                "data": {"skill": name, "node": node_name, "reason": escalate_reason},
                **({"consume_seqs": list(outcome["consume_seqs"])} if outcome.get("consume_seqs") else {}),
            }
            esc_view = self._view(esc_ev, chat=chat)
            esc_taken = self.tree.judge(esc_view)
            if esc_taken is not None:
                self._answer(chat, esc_taken, esc_ev, view=esc_view)
            elif self.asleep_since or chat in self.busy:
                self.waiting.setdefault(chat, []).append(
                    {**esc_ev, **({"deferred": True} if self.asleep_since else {})}
                )
                self._persist()
        elif executed and outcome.get("end") == "unachieved":
            node_name = str((taken or {}).get("node") or "") or None
            raw_mpath = (taken or {}).get("path") if isinstance(taken, dict) else None
            self._emit_skill_unachieved_event(
                chat,
                skill=name,
                node=node_name,
                achieves=cdl_achieves,
                check_output=check_output,
                matched_path=raw_mpath,
                manual=bool(is_manual),
                place_id=getattr(place, "id", None),
                step_kind="program",
                attempts=1,
            )
        elif executed and outcome.get("end") == "done" and not outcome.get("defer"):
            prev_depth = 0
            if isinstance(event, dict) and event.get("kind") == "skill.completed":
                try:
                    prev_depth = int((event.get("data") or {}).get("chain_depth") or 0)
                except (TypeError, ValueError):
                    prev_depth = 0
            next_depth = prev_depth + 1
            if next_depth <= 8:
                self._emit_internal_event(
                    chat,
                    "skill.completed",
                    {
                        "skill": name,
                        "end": "done",
                        "node": str((taken or {}).get("node") or "") or None,
                        "manual": bool(is_manual),
                        "result": str(outcome.get("result") or "")[:500],
                        "elapsed": elapsed,
                        "chat": chat,
                        "chain_depth": next_depth,
                        **({"achieves": cdl_achieves} if cdl_achieves else {}),
                        **({"check_status": check_status} if check_status != "none" else {}),
                    },
                    place=getattr(place, "id", None),
                    own=False,
                )
        if outcome.get("end") in ("failed", "unknown") and not (isinstance(taken, dict) and taken.get("_suppress_fail_wake")):
            fail_ev = {"kind": "asp.outcome", "scope": "internal", "end": outcome["end"], "verb": f"skill.{name}",
                       "place": getattr(place, "id", None), "origin_whose": "own",
                       "reason": outcome.get("reason"), "data": {"output": outcome.get("reason") or ""}}
            fail_taken = self.tree.judge(self._view(fail_ev))
            if fail_taken is not None:
                self._answer(chat, fail_taken, fail_ev)
        if is_manual and isinstance(outcome, dict) and assembled.get("rendered"):
            outcome = {
                **outcome,
                "situated_context": assembled["rendered"],
                **({"context_nodes": assembled["nodes"]} if assembled.get("nodes") else {}),
            }
        if permanent_missing_program and isinstance(outcome, dict):
            return {**outcome, "_permanent_skill_error": True}
        return outcome

    def dispute_skill_check(self, chat: str, name: str, *, evidence, reason: str = "") -> dict:
        """Dispute a false-negative CDL `check` for `name` ONLY when backed by host-verified
        read-only observation evidence (either an inline host-executed L4 read-only `observe`
        spec that matches live state, or a persisted host-verified read-only `ExperienceStream`
        observation row). Rejects empty or unverified verbal claims fail-closed."""
        from harness_agent.memory.learning import _normalize_cdl_check, _slug

        denied = self._deny_if_worker(chat, "run_skill")
        if denied is not None:
            return denied
        authority = self.levels.get(chat, "own")
        if authority == "other":
            return {"ok": False, "error": "other participants cannot dispute identity skill checks"}
        slug = _slug(name)
        if not slug:
            return {"ok": False, "error": "dispute_check requires a valid skill name"}
        if not evidence or not isinstance(evidence, (dict, str)):
            return {"ok": False, "error": "dispute_check requires host-verified read-only observation evidence"}

        meta = self.chats.meta(chat)
        place = self.places.get(meta.get("place"))
        skill_dir = self.learning.skills_root / slug
        cdl = self.learning.skill_cdl(slug)
        verified_summary = ""

        # Path 1: Inline host-executed L4 read-only `observe` verification.
        obs_raw = None
        if isinstance(evidence, dict):
            if isinstance(evidence.get("observe"), dict):
                obs_raw = dict(evidence["observe"])
            elif evidence.get("verb"):
                obs_raw = {k: v for k, v in evidence.items() if k in ("verb", "place", "object", "args", "expect")}
        if obs_raw is not None:
            try:
                norm_obs = _normalize_cdl_check({"kind": "observe", **obs_raw}, allow_receipt=False)
            except ValueError as exc:
                return {"ok": False, "error": f"invalid observe evidence: {exc}"}
            if "expect" not in norm_obs or norm_obs.get("expect") is None:
                return {
                    "ok": False,
                    "error": "dispute_check observe evidence requires an explicit non-null 'expect' assertion",
                }
            chk = self._evaluate_cdl_check(
                chat,
                slug,
                norm_obs,
                args={},
                event={},
                result_summary="",
                parsed_result=None,
                place=place,
                skill_dir=skill_dir,
                is_precheck=False,
            )
            if chk.get("l4_rejected") or chk.get("status") != "achieved":
                return {
                    "ok": False,
                    "error": f"dispute_check evidence rejected: {chk.get('output') or 'observation did not match'}",
                    **({"l4_rejected": True} if chk.get("l4_rejected") else {}),
                }
            verified_summary = f"host_observe:{norm_obs['verb']}"
        else:
            # Path 2: Persisted host-verified read-only observation row in ExperienceStream.
            exp_seq = None
            action_id = None
            if isinstance(evidence, str) and evidence.startswith("experience:"):
                ref_val = evidence.split(":", 1)[1].strip()
                if ref_val.isdigit():
                    exp_seq = int(ref_val)
                elif ref_val:
                    action_id = ref_val
            elif isinstance(evidence, dict):
                raw_ref = str(evidence.get("ref_id") or "").strip()
                if raw_ref.startswith("experience:"):
                    ref_val = raw_ref.split(":", 1)[1].strip()
                    if ref_val.isdigit():
                        exp_seq = int(ref_val)
                    elif ref_val:
                        action_id = ref_val
                if evidence.get("experience_seq") is not None:
                    try:
                        exp_seq = int(evidence["experience_seq"])
                    except (TypeError, ValueError):
                        return {"ok": False, "error": "invalid experience_seq in dispute_check evidence"}
                if evidence.get("action_id"):
                    action_id = str(evidence["action_id"]).strip()
            if exp_seq is None and not action_id:
                return {
                    "ok": False,
                    "error": "dispute_check requires host-verified read-only observation evidence; unverified verbal claims are rejected",
                }
            matched_row = None
            for erow in reversed(self.experience.entries()):
                if exp_seq is not None and erow.get("seq") == exp_seq:
                    matched_row = erow
                    break
                if action_id and erow.get("action_id") == action_id:
                    matched_row = erow
                    break
            if not isinstance(matched_row, dict):
                return {"ok": False, "error": "dispute_check evidence reference not found in host experience ledger"}
            row_skill = str(matched_row.get("skill") or "").strip()
            if row_skill and _slug(row_skill) != slug:
                return {
                    "ok": False,
                    "error": f"dispute_check evidence row belongs to a different skill ({row_skill!r} != {slug!r})",
                }
            sig_src = str(matched_row.get("signal_source") or "").strip().lower()
            if (
                matched_row.get("kind") != "self_action"
                or matched_row.get("status") != "completed"
                or sig_src == "model_self_report"
                or (
                    sig_src not in (*self._TRUSTED_GOAL_SIGNAL_SOURCES, "host_observe")
                    and matched_row.get("goal_verified") is not True
                    and matched_row.get("check_status") != "achieved"
                )
            ):
                return {
                    "ok": False,
                    "error": "dispute_check evidence row is not a host-verified read-only observation",
                }
            verified_summary = f"experience:{matched_row.get('action_id') or matched_row.get('seq')}"

        stats = self.learning.record_check_dispute(slug, reason=str(reason or verified_summary))
        if not stats.get("ok"):
            return stats
        updated_trace = self.compiler.trace.mark_check_disputed(slug, chat=chat)
        if not updated_trace:
            try:
                self.compiler.trace.append({
                    "time": self.clock(),
                    "chat": chat,
                    "place": getattr(place, "id", None),
                    "place_kind": place.kind if place is not None else None,
                    "event_kind": f"skill.{slug}",
                    "scope": "internal",
                    "decision": "check_disputed",
                    "skills_used": [slug],
                    "verbs_used": [],
                    **({"achieves": cdl["achieves"]} if cdl.get("achieves") else {}),
                    "check_status": "check_disputed",
                })
            except Exception:
                pass
        self.chats.record(
            chat,
            "outcome",
            verb=f"skill {slug}",
            end="check_disputed",
            check_status="check_disputed",
            reason=str(reason or verified_summary)[:300],
        )
        return {
            "ok": True,
            "skill": slug,
            "check_status": "check_disputed",
            "stats": stats,
            "check_needs_repair": bool(stats.get("check_needs_repair")),
            "evidence_verified": verified_summary,
        }

    def _read_skill_action(self, chat, request) -> dict:
        """Read a skill/behavior's SKILL.md AND trigger 0-LLM Behavior Tree reflection on
        `action == name` so reading or activating a learned behavior immediately mounts its
        matching situated context branches."""
        from harness_agent.memory.learning import _slug

        raw_name = request.get("name") if isinstance(request, dict) else request
        if not str(raw_name or "").strip():
            return {"error": "read_skill requires the skill name"}
        name = _slug(raw_name)
        is_global = False
        skill_dir = self.learning.skills_root / name
        doc = None
        if (skill_dir / "SKILL.md").is_file():
            doc = self.learning.read_skill(name)
        else:
            try:
                from harness_agent.memory.sources import authorized_global_skill_dirs

                gdir = authorized_global_skill_dirs(self.identity).get(name)
            except Exception:
                gdir = None
            if gdir is not None and (gdir / "SKILL.md").is_file():
                is_global = True
                skill_dir = gdir
                doc = (gdir / "SKILL.md").read_text(encoding="utf-8", errors="replace")
            else:
                doc = self.learning.read_skill(name)
        meta = self.chats.meta(chat)
        act_desc = {"name": name, "verb": name, "place": meta.get("place"), "args": {}}
        blocked, assembled = self._assemble_action_reflex(chat, act_desc)
        if blocked is not None:
            return blocked
        if not is_global and (skill_dir / "SKILL.md").exists() and not (skill_dir / "program.py").exists():
            try:
                self.learning.record_skill_use(name, True)
            except Exception:
                pass
        return {
            "skill": doc,
            **({"situated_context": assembled["rendered"]} if assembled.get("rendered") else {}),
            **({"context_nodes": assembled["nodes"]} if assembled.get("nodes") else {}),
        }

    def _learn_skill_action(self, chat, request) -> dict:
        """Agent-facing host tool `life__learn_skill` / `life.learn_skill`: author and admit a
        reusable behavior (`SKILL.md`, no code required) or self-tested executable skill
        (`SKILL.md`, `program.py`, `test.py`) into the identity's library."""
        denied = self._deny_if_worker(chat, "learn_skill")
        if denied is not None:
            return denied
        authority = self.levels.get(chat, "own")
        if authority == "other":
            return {"error": "other participants cannot create or modify identity skills"}
        mode = self.learning.mode()
        if mode in ("off", "frozen"):
            return {"error": f"learning mode is {mode}; cannot learn new skills"}
        if not isinstance(request, dict):
            return {"error": "learn_skill requires an object with name, description, and optional body/code/test"}
        return self.learning.learn_skill(chat, request)

    def _run_skill_action(self, chat, request) -> dict:
        """Agent-facing host tool `life__run_skill` / `life.run_skill`: execute a verified learned
        skill in the chat's bound place, recording real uses toward promotion and BT compilation."""
        denied = self._deny_if_worker(chat, "run_skill")
        if denied is not None:
            return denied
        authority = self.levels.get(chat, "own")
        if authority == "other":
            return {"error": "other participants cannot execute identity skills directly"}
        if not isinstance(request, dict) or not str(request.get("name") or "").strip():
            return {"error": "run_skill requires the skill name"}
        from harness_agent.memory.learning import _slug
        name = _slug(request.get("name"))
        if name.startswith("builtin"):
            return {"error": "builtin lifecycle skills are invoked by the behavior tree only"}
        op = str(request.get("op") or "run").strip().lower()
        if op == "dispute_check":
            res = self.dispute_skill_check(
                chat,
                name,
                evidence=request.get("evidence"),
                reason=str(request.get("reason") or ""),
            )
            self._record_turn_skill_outcome(chat, name, op, res)
            return res
        if op == "resume_hole":
            req_args = request.get("args") if isinstance(request.get("args"), dict) else {}
            hole_id = str(req_args.get("hole_id") or req_args.get("_resume_hole") or request.get("hole_id") or "").strip()
            res = self.resume_achieve_hole(
                chat,
                name,
                hole_id,
                args=req_args,
                evidence=request.get("evidence"),
                taken={"manual": True},
            )
            self._record_turn_skill_outcome(chat, name, op, res)
            return res
        if op != "run":
            return {"error": f"unsupported run_skill op {op!r}"}
        meta = self.chats.meta(chat)
        place = self.places.get(meta.get("place"))
        _, resolved_dir, is_global = self._resolve_skill_entry(name)
        program_path = self._resolve_skill_program(name, resolved_dir, is_global)
        if program_path is not None and place is not None:
            ro_ok, _ = _is_read_only_skill(program_path)
            if not ro_ok:
                verdict, reason = self.check(chat, f"skill.{name}", place=place, effect="change")
                if verdict == "refuse":
                    return {"end": "refused", "reason": reason or "not allowed in this place"}
        args = request.get("args") if isinstance(request.get("args"), dict) else {}
        event = request.get("event") if isinstance(request.get("event"), dict) else {}
        res = self.run_skill(chat, name, args, event, {"manual": True})
        self._record_turn_skill_outcome(chat, name, op, res)
        return res

    def _forget_skill_action(self, chat, request) -> dict:
        """Agent-facing host tool `life__forget_skill` / `life.forget_skill`: delete or retire
        an obsolete learned behavior or executable skill from this identity's library."""
        denied = self._deny_if_worker(chat, "forget_skill")
        if denied is not None:
            return denied
        authority = self.levels.get(chat, "own")
        if authority == "other":
            return {"error": "other participants cannot delete or modify identity skills"}
        mode = self.learning.mode()
        if mode in ("off", "frozen"):
            return {"error": f"learning mode is {mode}; cannot delete skills"}
        if not isinstance(request, dict) or not str(request.get("name") or "").strip():
            return {"error": "forget_skill requires the skill name"}
        return self.learning.forget_skill(chat, request.get("name"))
