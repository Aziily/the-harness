"""What an identity learns, by default and without a switch.

Skills are SKILL.md-compatible folders (agentskills.io: a name, a one-line description and a
body) that also hold our program and its test: `skills/<name>/SKILL.md`, `program.py`,
`test.py` in the identity folder. A skill it learns lives in its learning library
(library/skills/<name>.py with tests/<name>.py: the core's learning library, its evidence
and its versions) and its folder is written beside it; someone else's SKILL.md installs as a
skill with instructions and no program, at evidence "proposed". Context holds only names and
descriptions; the full text is read when used.

Evidence levels: proposed, own test passed, replay passed, effective. Per Axiom F7, an
objectively self-tested skill (`own_test` / `replayed`) may be mounted and executed directly
without artificial trial-count gates; real-world execution tracks outcomes and auto-demotes
failing skills (after 3 uses, under 25% success goes back to proposed). Skills and memories
are never silently auto-archived by calendar age.

Learning is governed purely by the Behavior Tree (`quiet_review` and `dreaming` under
`learning_evolution`) over objective Blackboard measurements — zero hidden timer constants or
node-name peeking in Python. Both may use learning.review_model and count toward the daily limit.

learning.mode (per identity): on (new learning takes effect at once and can be undone),
review_first (it waits for the owner), frozen (use without learning), off (nothing learned
and nothing learned loaded); replay_always stays as an advanced option."""
import ast
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from harness.sdk import SpendingLimit, atomic_write, hidden_window_kwargs
from harness_agent.memory import state as state_mod
from harness_agent.places.chats import MAIN
from harness_agent.memory.state import (
    ENTRY_CHARS,
    MemoryFullError,
    classify_memory_provenance,
    least_recently_used_first,
    memory_use_view,
    read,
    save,
)

MAX_MEMORY_ENTRY_CHARS = ENTRY_CHARS

# SSOT L4 read-only Python AST guard rules (shared by authoring-time `learn_skill` check.py
# validation and runtime `life._is_read_only_skill` enforcement).
_WRITE_MODULES = frozenset({"subprocess", "shutil", "urllib", "http", "socket", "ftplib", "smtplib", "ctypes"})
_WRITE_ATTRS = frozenset({
    "write_text", "write_bytes", "unlink", "rmdir", "remove", "rename", "replace",
    "mkdir", "makedirs", "system", "popen", "chmod", "chown", "truncate",
})
_WRITE_BUILTINS = frozenset({"exec", "eval", "compile", "__import__"})


def check_read_only_python_source(source: str, *, filename: str = "<skill>") -> tuple[bool, str]:
    """Static AST check verifying Python source performs no file writes, network I/O, or
    subprocess execution (SSOT for authoring-time `check.py` validation and runtime
    `_is_read_only_skill` L4 enforcement)."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as error:
        return False, f"cannot parse skill: {error}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _WRITE_MODULES:
                    return False, f"disallowed import {root!r} in read-only place"
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".", 1)[0]
            if root in _WRITE_MODULES:
                return False, f"disallowed import {root!r} in read-only place"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id in _WRITE_BUILTINS:
                    return False, f"disallowed call {node.func.id!r} in read-only place"
                if node.func.id == "open":
                    mode_node = node.args[1] if len(node.args) >= 2 else next(
                        (kw.value for kw in node.keywords if kw.arg == "mode"), None
                    )
                    if isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str):
                        if any(ch in mode_node.value for ch in ("w", "a", "x", "+")):
                            return False, f"disallowed open(..., {mode_node.value!r}) in read-only place"
                    elif mode_node is not None:
                        return False, "dynamic open() mode disallowed in read-only place"
            elif isinstance(node.func, ast.Attribute):
                if node.func.attr in _WRITE_ATTRS:
                    return False, f"disallowed method .{node.func.attr}() in read-only place"
                if node.func.attr == "open":
                    mode_node = node.args[0] if node.args else next(
                        (kw.value for kw in node.keywords if kw.arg == "mode"), None
                    )
                    if isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str):
                        if any(ch in mode_node.value for ch in ("w", "a", "x", "+")):
                            return False, f"disallowed .open({mode_node.value!r}) in read-only place"
                    elif mode_node is not None:
                        return False, "dynamic .open() mode disallowed in read-only place"
    return True, "read-only"


_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)


def _extract_json_object(text: str) -> dict:
    """Decode the first valid JSON object from a model reply without failing on
    trailing prose, code fences, or multiple JSON blocks (`Extra data`)."""
    raw = str(text or "").strip()
    if not raw:
        return {"propose": "nothing"}
    decoder = json.JSONDecoder()
    candidates = [m.group(1).strip() for m in _CODE_FENCE_RE.finditer(raw)]
    candidates.append(raw)
    for chunk in candidates:
        pos = 0
        while True:
            idx = chunk.find("{", pos)
            if idx < 0:
                break
            try:
                obj, _ = decoder.raw_decode(chunk, idx)
            except json.JSONDecodeError:
                pos = idx + 1
                continue
            if isinstance(obj, dict):
                return obj
            pos = idx + 1
    return {"propose": "nothing"}

MODES = ("on", "review_first", "frozen", "off", "replay_always")
DREAM_SUBSTANTIVE_TURNS = 12
DREAM_MEMORY_DELTA = 5
DREAM_HOT_MEMORY_RATIO = 0.75
DREAM_STORE_MEMORY_RATIO = 0.85
MEMORY_CONSOLIDATE_MIN_COUNT = DREAM_MEMORY_DELTA
NEAR_LIMIT_SCOPED_CHARS = 1600
TEST_SECONDS = 120

REVIEW = """You review a stretch of your own work in the background, governed by your SOUL.md and the live
vocabulary in `you_know`. You may return EITHER a single-item legacy object (`{"propose": ...}`) OR a
multi-axis object combining independent axes worth keeping (any of `memory`, `skill`, or `tree_evolve`
may be a single object or a list of objects):
{
  "memory": {"key":"short_key","text":"concise declarative fact (global/project) or situated rules (scoped)","scope":"project|global|scoped"},
  "skill": {"name":"snake_case_name","description":"one line: when to use this general behavior or skill",
            "body":"general cross-project guidance for SKILL.md",
            "code":"optional Python defining main(event=None, **args) (omit for non-code behaviors)",
            "test":"optional stdlib Python test (required only when `code` is provided)"},
  "tree_evolve": {"op":"add|edit|move|wrap|enable|disable|remove","name":"short","about":"condition -> answer",
                  "kind":"leaf|selector|sequence|parallel","policy":"collect|all|any","decorator":null,
                  "when":CONDITION,"do":ANSWER,"parent":"root|dispatch|awake_own|paced_own|<composite>",
                  "before":null,"after":null,"target":null},
  "practice": {"what":"what you did badly and want to practise","minutes":20}
}
Omit any axis that has nothing genuinely reusable (or return {"propose":"nothing","why":"..."}).
One-off task results, single-problem worklogs, and transient sandbox, network, or timeout incidents are not reusable; return {"propose":"nothing"} when nothing genuinely generalizes.
Keep `memory` with `scope:"global"` or `scope:"project"` STRICTLY to concise declarative facts (who/where/what).
When you learned a reusable task/workflow, author a general cross-project behavior in `skill` (code optional). Do not create a new `skill` for a single-task procedure; keep skills to general cross-task behaviors or self-tested reusable programs.
Put situation-specific style rules, playbooks, or gotchas in `memory` with `scope:"scoped"` (0 tokens until
mounted) and attach them via `tree_evolve` `inject` leaves/subtrees (`do: {"inject": {"memory": ["<key>"]}}` or
`{"inject": {"text": "..."}}`), composing dimensions freely across `action` (learned behavior name), `chat_place`,
`hour`/`weekday`, and `chat_others` using `Parallel` (superposition) and `Selector` (specific overrides general).
Custom `inject` branches under `context_assembly` should carry a concrete guard (`action`, `chat_place`, `hour`/`weekday`, `chat_others`, etc.) rather than firing unconditionally (`when: {"always": true}`) on every unrelated turn.
Also use `tree_evolve` for objective recurring reactions using ONLY facts, places, event kinds, and skills from
`you_know`. Do not duplicate existing skills, tree nodes, or memories; reuse an existing memory key to update.
Keep every memory entry under the 2,000-character limit; if updating an entry would exceed 2,000 characters,
compress or split it into a focused new `scoped` key rather than dropping the update.
Check `you_know.memory_store` (`used`/`limit`/`ratio`) when present: when store occupancy is high (`ratio >= 0.85`),
avoid adding new memory keys unless compressing/updating an existing key or archiving an obsolete entry
(`{"op":"archive","key":"...","scope":"global|project|chat|scoped","reason":"..."}`).
`you_know.memory` lists existing hot memories, `you_know.scoped_memories` lists existing cold `scoped` memories,
and `you_know.custom_tree` shows your custom Behavior Tree context branches. NEVER recreate, duplicate, or replace
an existing `memory` or `scoped_memories` entry from truncated turn titles or log excerpts, and NEVER rewire an
existing `inject` leaf to a lossy summary when an exact entry in `scoped_memories` already covers that topic. If
nothing genuinely new and complete is missing, return {"propose":"nothing"}."""

MEMORY_CONSOLIDATE = """I am consolidating my active memory entries during quiet maintenance.
Given active entries grouped by scope/place/chat (and `you_know.memory_store` whole-store capacity), identify:
1. Exact/semantic duplicates to merge (`merge`);
2. Superseded, obsolete, or completed one-off task results and transient environment/network observations to archive (`archive`) so hot `global`/`project` memory stays strictly concise durable facts (prioritize freeing space when `memory_store.ratio >= 0.85`);
3. Hot entries (`private`/`project`/`chat`) that mix declarative facts with long situational rules, style guides,
   checklists, or gotchas (`extract_context`): split each into:
   - a concise declarative fact kept in hot memory (`fact_key`, `fact_text`),
   - an optional general reusable behavior (`skill`: `{name, description, body}`),
   - one or more cold `scoped` memory entries (`scoped_memories`: `[{key, text}]`, 0 tokens until mounted),
   - one or more Behavior Tree `tree_evolve` nodes (`tree_nodes`: `[{op:"add", name, about, kind, policy?, parent?, when, do}]`)
     that mount those `scoped` memories on the right dimension(s) (`action`, `chat_place`, `hour`/`weekday`, etc.).
Return one JSON object:
{"merge":[{"into":"surviving key","scope":"private|project|chat","place":null,"chat":null,"from":["old key"],"text":"concise merged fact (<= 1200 chars)"}],
 "archive":[{"key":"stale key","scope":"private|project|chat","place":null,"chat":null,"reason":"brief reason"}],
 "extract_context":[{"from_key":"mixed key","scope":"private|project|chat","place":null,"chat":null,"fact_key":"short_fact_key","fact_text":"concise declarative fact",
                     "skill":null,"scoped_memories":[{"key":"scoped_key","text":"situational rules"}],"tree_nodes":[...]}]}
Only merge entries within the SAME scope, place, and chat. Never invent facts or drop distinct useful information.
If nothing needs consolidation, return {"merge":[],"archive":[],"extract_context":[]}."""

TOPOLOGY_CONSOLIDATE = """I am auditing my learned behaviors, `scoped` memories, and custom Behavior Tree context branches
during quiet consolidation (`memory_store` shows whole-store capacity; `scoped_memories` lists `why_loaded`, `mounted_by`,
`idle_days`, and `uses`, coldest/unmounted first).
Check whether my context topology can be factored more cleanly WITHOUT inventing any new facts or rules:
1. **Unify or retire narrow behaviors**: If multiple learned behaviors are really project-specific variants of the same
   general task/intent, merge them into one stable project-agnostic behavior (`skills`: `[{name, description, body, supersedes:[...]}]`).
   For narrow, single-task, zero-use behaviors that do not generalize, retire them via `"retire_skills": ["skill_name", ...]`
   and remove any referencing tree nodes in `tree_ops` in the same batch.
2. **Factor orthogonal dimensions, near-limit entries & obsolete scoped memories**: If a `scoped` memory mixes universal
   cross-project rules with place-specific, time-specific, or audience-specific rules, OR approaches the 2,000-character
   cap (`chars >= 1600`), proactively split or tighten it into focused `scoped_memories` (`[{key, text}]`) so universal
   rules apply across all projects, place/time overrides stay isolated, and future updates do not hit the 2,000-char limit
   (`archive_scoped` lists replaced or obsolete/unmounted stale keys; pure `archive_scoped` cleanup is valid even with
   no `tree_ops` or `scoped_memories`, especially when `memory_store.ratio >= 0.85`).
3. **Refactor flat sibling leaves into nested Standard BT subtrees & align the two-phase Growing Behavior Tree protocol**:
   At birth, new exceptions wrap locally around the narrowest matched leaf (and fallback skill rules with `achieves` group with same-goal siblings); during dreaming/consolidation, inspect `topology_audit` and use `tree_ops` (applied atomically as one `tree_evolve` `op:"batch"` commit; each op is `add|wrap|edit|move|remove`) to:
   - inspect `topology_audit.unconditional_context_inject`: add a concrete `action`/`chat_place` guard or remove always-on custom `inject` nodes under `context_assembly`;
   - lift repeated sibling rules (`lift_candidates`) up their shared `lca` ancestor chain;
   - collapse degenerate `single_child_wrappers`, prune `shadowed_siblings`, and group `flat_sprawl`;
   - group `same_goal_scattered` leaves (skills sharing the same `achieves` across branches) into a shared `Selector` or consolidate them;
   - resolve static `effect_conflict` warnings inside `Sequence` nodes or sequential skill `steps` where an earlier step's `effects` contradicts a later step's `assert_pre`;
   - inspect `check_health_warnings` (`check_needs_repair`): repair the faulty `check` specification/script rather than demoting the underlying skill;
   - compose `Parallel` (`kind:"parallel", policy:"collect"`) for orthogonal dimensions that stack simultaneously
     (e.g. a general `action` subtree combining universal rules + place specialization + time/audience overlays);
   - compose `Selector` (`kind:"selector"`) for mutually exclusive specializations where specific (`chat_place == X`)
     overrides a fallback (`always: true`);
   - mount leaf nodes (`kind:"leaf"`) with `do: {"inject": {"memory": ["<scoped_key>"]}}` or `{"inject": {"text": "..."}}`.
   Remember: a parent node's `when` already gates its children, so children under a `when: {"action": "<behavior>"}`
   composite only need their own local dimension guard (`{"always": true}`, `{"fact": "chat_place", "is": "..."}`, etc.).
Return ONE JSON object:
{"noop": false,
 "skills": [{"name":"general_behavior","description":"...","body":"...","supersedes":["old_narrow_1","old_narrow_2"]}],
 "retire_skills": ["narrow_zero_use_behavior"],
 "scoped_memories": [{"key":"universal_rules","text":"..."},{"key":"place_a_rules","text":"..."}],
 "archive_scoped": ["old_mixed_key"],
 "tree_ops": [
   {"op":"remove","name":"old_flat_leaf_1"},
   {"op":"remove","name":"old_flat_leaf_2"},
   {"op":"add","name":"ctx_subtree","kind":"parallel","policy":"collect","parent":"root","when":{"action":"general_behavior"},"about":"..."},
   {"op":"add","name":"universal_leaf","kind":"leaf","parent":"ctx_subtree","when":{"always":true},"do":{"inject":{"memory":["universal_rules"]}},"about":"..."},
   {"op":"add","name":"place_overrides","kind":"selector","parent":"ctx_subtree","when":{"always":true},"about":"..."},
   {"op":"add","name":"place_a_leaf","kind":"leaf","parent":"place_overrides","when":{"fact":"chat_place","is":"place-a"},"do":{"inject":{"memory":["place_a_rules"]}},"about":"..."}
 ]}
If behaviors, scoped memories, and custom context branches are ALREADY cleanly factored with no flat duplication
or mixed dimensions, return {"noop": true}."""


CDL_FRONTMATTER_KEYS = ("achieves", "params", "assert_pre", "effects", "check", "commit_policy", "steps")
_SAFE_CHECK_SCRIPT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}\.py$")
_CDL_PRED_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)\s*\((.*)\)$")
CHECK_SECONDS = 60
DEFAULT_ACHIEVE_MAX_ATTEMPTS = 3
MAX_ACHIEVE_ATTEMPTS_CAP = 20


def _slug(name) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", str(name).lower()).strip("_")[:60] or "skill"


def _strip_yaml_comment(line: str) -> str:
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote:
            if ch == "\\" and in_quote == '"':
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "#" and (idx == 0 or line[idx - 1] in (" ", "\t")):
            return line[:idx].rstrip()
    return line.rstrip()


def _parse_yaml_scalar(raw: str):
    val = raw.strip()
    if not val:
        return ""
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        if val.startswith('"'):
            try:
                return json.loads(val)
            except ValueError:
                return val[1:-1]
        return val[1:-1].replace("''", "'")
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?(?:0|[1-9]\d*)", val):
        try:
            return int(val)
        except ValueError:
            pass
    if re.fullmatch(r"-?(?:0|[1-9]\d*)\.\d+", val):
        try:
            return float(val)
        except ValueError:
            pass
    return val


def _split_yaml_flow(text: str, sep: str = ",") -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote: str | None = None
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_quote:
            buf.append(ch)
            if ch == "\\" and in_quote == '"':
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
        elif ch in ("{", "["):
            depth += 1
            buf.append(ch)
        elif ch in ("}", "]"):
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == sep and depth == 0:
            part = "".join(buf).strip()
            if part:
                items.append(part)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _find_unquoted_colon(text: str) -> int:
    in_quote: str | None = None
    escaped = False
    depth = 0
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_quote:
            if ch == "\\" and in_quote == '"':
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch in ("{", "["):
            depth += 1
        elif ch in ("}", "]"):
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0:
            if idx + 1 == len(text) or text[idx + 1] in (" ", "\t"):
                return idx
    return -1


def _parse_yaml_flow(raw: str):
    val = raw.strip()
    if not val:
        return ""
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        if not inner:
            return {}
        out: dict = {}
        for item in _split_yaml_flow(inner, ","):
            colon = _find_unquoted_colon(item)
            if colon < 0:
                # Fallback for tight JSON-like `key:value` without space
                c2 = item.find(":")
                if c2 < 0:
                    raise ValueError(f"invalid YAML flow mapping entry: {item!r}")
                colon = c2
            k_raw = item[:colon].strip()
            v_raw = item[colon + 1:].strip()
            k = str(_parse_yaml_scalar(k_raw))
            out[k] = _parse_yaml_flow(v_raw)
        return out
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_flow(part) for part in _split_yaml_flow(inner, ",")]
    return _parse_yaml_scalar(val)


def _line_indent(line: str) -> int:
    expanded = line.replace("\t", "  ")
    return len(expanded) - len(expanded.lstrip(" "))


def _parse_yaml_block(lines: list[str], start: int, min_indent: int):
    idx = start
    n = len(lines)
    while idx < n:
        cleaned = _strip_yaml_comment(lines[idx])
        if cleaned.strip():
            break
        idx += 1
    if idx >= n:
        return None, idx
    first_indent = _line_indent(lines[idx])
    if first_indent < min_indent:
        return None, idx
    first_stripped = _strip_yaml_comment(lines[idx]).strip()
    # Block sequence
    if first_stripped == "-" or first_stripped.startswith("- "):
        seq: list = []
        while idx < n:
            cleaned = _strip_yaml_comment(lines[idx])
            if not cleaned.strip():
                idx += 1
                continue
            ind = _line_indent(lines[idx])
            if ind < first_indent:
                break
            if ind > first_indent:
                break
            stripped = cleaned.strip()
            if not (stripped == "-" or stripped.startswith("- ")):
                break
            rest = stripped[1:].strip()
            idx += 1
            if not rest:
                sub, idx = _parse_yaml_block(lines, idx, first_indent + 1)
                seq.append(sub)
                continue
            if rest.startswith("{") or rest.startswith("[") or rest.startswith('"') or rest.startswith("'"):
                seq.append(_parse_yaml_flow(rest))
                continue
            colon = _find_unquoted_colon(rest)
            if colon > 0:
                k = str(_parse_yaml_scalar(rest[:colon]))
                v_str = rest[colon + 1:].strip()
                item_map: dict = {}
                if v_str:
                    item_map[k] = _parse_yaml_flow(v_str)
                else:
                    sub, idx = _parse_yaml_block(lines, idx, first_indent + 2)
                    item_map[k] = sub
                # Absorb indented sibling keys belonging to this sequence item mapping
                while idx < n:
                    nxt = _strip_yaml_comment(lines[idx])
                    if not nxt.strip():
                        idx += 1
                        continue
                    nxt_ind = _line_indent(lines[idx])
                    if nxt_ind <= first_indent:
                        break
                    nxt_s = nxt.strip()
                    c2 = _find_unquoted_colon(nxt_s)
                    if c2 <= 0:
                        break
                    k2 = str(_parse_yaml_scalar(nxt_s[:c2]))
                    v2_str = nxt_s[c2 + 1:].strip()
                    idx += 1
                    if v2_str:
                        item_map[k2] = _parse_yaml_flow(v2_str)
                    else:
                        sub2, idx = _parse_yaml_block(lines, idx, nxt_ind + 1)
                        item_map[k2] = sub2
                seq.append(item_map)
            else:
                seq.append(_parse_yaml_flow(rest))
        return seq, idx

    # Block mapping
    mapping: dict = {}
    while idx < n:
        raw_line = lines[idx]
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            idx += 1
            continue
        ind = _line_indent(raw_line)
        if ind < first_indent:
            break
        if ind > first_indent:
            idx += 1
            continue
        stripped = cleaned.strip()
        colon = _find_unquoted_colon(stripped)
        if colon <= 0:
            # Allow `key:value` without space for simple top-level legacy keys
            c_fallback = stripped.find(":")
            if c_fallback <= 0:
                idx += 1
                continue
            colon = c_fallback
        key = str(_parse_yaml_scalar(stripped[:colon])).strip()
        rest = stripped[colon + 1:].strip()
        idx += 1
        if rest[:1] in (">", "|") and rest.strip(">|+-0123456789 ") == "":
            block_style = rest[:1]
            block_lines: list[str] = []
            while idx < n:
                bline = lines[idx]
                if not bline.strip():
                    if block_style == "|":
                        block_lines.append("")
                    idx += 1
                    continue
                if _line_indent(bline) <= first_indent:
                    break
                block_lines.append(bline.strip())
                idx += 1
            mapping[key] = ("\n" if block_style == "|" else " ").join(block_lines).strip()
            continue
        if not rest:
            sub, idx = _parse_yaml_block(lines, idx, first_indent + 1)
            mapping[key] = "" if sub is None else sub
            continue
        # Preserve legacy plain-string scalar fields (`name`, `description`, `achieves`) + multiline continuation
        if key in ("name", "description", "achieves"):
            val_str = str(_parse_yaml_scalar(rest))
            while idx < n:
                nxt_raw = lines[idx]
                if not nxt_raw.strip():
                    break
                if _line_indent(nxt_raw) <= first_indent:
                    break
                nxt_s = _strip_yaml_comment(nxt_raw).strip()
                if nxt_s.startswith("- ") or _find_unquoted_colon(nxt_s) > 0:
                    break
                val_str = f"{val_str} {nxt_s}".strip()
                idx += 1
            mapping[key] = val_str
        else:
            mapping[key] = _parse_yaml_flow(rest)
    return mapping, idx


def _normalize_cdl_check(raw, *, allow_receipt: bool = True) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("CDL check spec must be a mapping")
    spec = dict(raw)
    if "kind" not in spec:
        if "observe" in spec and isinstance(spec["observe"], dict):
            spec = {"kind": "observe", **spec["observe"]}
        elif "program" in spec:
            prog = spec["program"]
            if isinstance(prog, dict):
                spec = {"kind": "program", **prog}
            elif isinstance(prog, str) and prog.strip():
                spec = {"kind": "program", "script": prog.strip()}
        elif "receipt" in spec and isinstance(spec["receipt"], dict):
            spec = {"kind": "receipt", **spec["receipt"]}
    kind = str(spec.get("kind") or "").strip().lower()
    allowed = ("program", "observe", "receipt") if allow_receipt else ("program", "observe")
    if kind not in allowed:
        raise ValueError(f"CDL check.kind must be one of {list(allowed)}, not {kind!r}")
    if kind == "program":
        script = str(spec.get("script") or "check.py").strip()
        if not _SAFE_CHECK_SCRIPT_RE.fullmatch(script):
            raise ValueError(f"CDL program check script must be a safe .py filename, not {script!r}")
        return {"kind": "program", "script": script}
    if kind == "observe":
        verb = str(spec.get("verb") or "").strip()
        if not verb:
            raise ValueError("CDL observe check requires a non-empty 'verb'")
        out: dict = {"kind": "observe", "verb": verb}
        if spec.get("place") is not None and str(spec["place"]).strip():
            out["place"] = str(spec["place"]).strip()
        if spec.get("object") is not None and str(spec["object"]).strip():
            out["object"] = str(spec["object"]).strip()
        if spec.get("args") is not None:
            if not isinstance(spec["args"], dict):
                raise ValueError("CDL observe check 'args' must be a mapping")
            out["args"] = dict(spec["args"])
        if "expect" in spec and spec["expect"] is not None:
            out["expect"] = spec["expect"]
        return out
    # kind == "receipt"
    event_name = str(spec.get("event") or "").strip()
    if not event_name:
        raise ValueError("CDL receipt check requires a non-empty 'event'")
    out = {"kind": "receipt", "event": event_name}
    if spec.get("place") is not None and str(spec["place"]).strip():
        out["place"] = str(spec["place"]).strip()
    if spec.get("match") is not None:
        if not isinstance(spec["match"], dict):
            raise ValueError("CDL receipt check 'match' must be a mapping")
        out["match"] = dict(spec["match"])
    if spec.get("deadline_seconds") is not None:
        try:
            dl = float(spec["deadline_seconds"])
        except (TypeError, ValueError):
            raise ValueError("CDL receipt check 'deadline_seconds' must be a positive number") from None
        if dl <= 0:
            raise ValueError("CDL receipt check 'deadline_seconds' must be > 0")
        out["deadline_seconds"] = dl
    return out


def _normalize_cdl_step_item(raw, *, depth: int = 0) -> dict:
    if depth > 8:
        raise ValueError("CDL 'steps' nesting exceeds maximum depth (8)")
    if not isinstance(raw, dict):
        raise ValueError("each CDL step item must be a mapping")
    if "sequential" in raw:
        items = raw["sequential"]
        if not isinstance(items, list) or not items:
            raise ValueError("CDL 'sequential' step block must be a non-empty list")
        return {"sequential": [_normalize_cdl_step_item(x, depth=depth + 1) for x in items]}
    if "unordered" in raw:
        items = raw["unordered"]
        if not isinstance(items, list) or not items:
            raise ValueError("CDL 'unordered' step block must be a non-empty list")
        return {"unordered": [_normalize_cdl_step_item(x, depth=depth + 1) for x in items]}
    if "promotable" in raw:
        prom = raw["promotable"]
        if isinstance(prom, list):
            if not prom:
                raise ValueError("CDL 'promotable' list must be non-empty")
            return {
                "promotable": {
                    "left": [],
                    "middle": [_normalize_cdl_step_item(x, depth=depth + 1) for x in prom],
                    "right": [],
                }
            }
        if isinstance(prom, dict):
            left_raw = prom.get("left") if "left" in prom else prom.get("L")
            mid_raw = prom.get("middle") if "middle" in prom else prom.get("M")
            right_raw = prom.get("right") if "right" in prom else prom.get("R")
            left = [_normalize_cdl_step_item(x, depth=depth + 1) for x in (left_raw or [])] if left_raw is not None else []
            mid = [_normalize_cdl_step_item(x, depth=depth + 1) for x in (mid_raw or [])] if mid_raw is not None else []
            right = [_normalize_cdl_step_item(x, depth=depth + 1) for x in (right_raw or [])] if right_raw is not None else []
            for label, val in (("left", left_raw), ("middle", mid_raw), ("right", right_raw)):
                if val is not None and not isinstance(val, list):
                    raise ValueError(f"CDL 'promotable.{label}' must be a list")
            if not (left or mid or right):
                raise ValueError("CDL 'promotable' block must contain at least one step in left/middle/right")
            return {"promotable": {"left": left, "middle": mid, "right": right}}
        raise ValueError("CDL 'promotable' must be a list or {left, middle, right} (<L, M, R>) mapping")
    if "skill" in raw:
        sraw = raw["skill"]
        sargs = raw.get("args")
        sparams = raw.get("params")
        if isinstance(sraw, dict):
            sname = str(sraw.get("name") or sraw.get("skill") or "").strip()
            if sargs is None and sraw.get("args") is not None:
                sargs = sraw.get("args")
            if sparams is None and sraw.get("params") is not None:
                sparams = sraw.get("params")
        else:
            sname = str(sraw or "").strip()
        if not sname:
            raise ValueError("CDL 'skill' step requires a non-empty skill name")
        slug = _slug(sname)
        if slug.startswith("builtin"):
            raise ValueError(f"CDL 'skill' step cannot invoke builtin lifecycle skill {sname!r}")
        out: dict = {"skill": slug}
        if sargs is not None:
            if not isinstance(sargs, dict):
                raise ValueError("CDL 'skill' step 'args' must be a mapping")
            out["args"] = dict(sargs)
        if sparams is not None:
            if not isinstance(sparams, dict):
                raise ValueError("CDL 'skill' step 'params' must be a mapping")
            out["params"] = dict(sparams)
        return out
    if "achieve" in raw:
        araw = raw["achieve"]
        if isinstance(araw, str):
            goal = araw.strip()
            spec: dict = {"goal": goal}
        elif isinstance(araw, dict):
            spec = dict(araw)
            goal = str(spec.get("goal") or "").strip()
        else:
            raise ValueError("CDL 'achieve' step must be a goal string or mapping with 'goal'")
        if not goal:
            raise ValueError("CDL 'achieve' step requires a non-empty 'goal'")
        aout: dict = {"goal": goal[:300]}
        chk = spec.get("check") if spec.get("check") is not None else raw.get("check")
        if chk is not None:
            aout["check"] = _normalize_cdl_check(chk, allow_receipt=True)
        aargs = spec.get("args") if spec.get("args") is not None else raw.get("args")
        if aargs is not None:
            if not isinstance(aargs, dict):
                raise ValueError("CDL 'achieve' step 'args' must be a mapping")
            aout["args"] = dict(aargs)
        aparams = spec.get("params") if spec.get("params") is not None else raw.get("params")
        if aparams is not None:
            if not isinstance(aparams, dict):
                raise ValueError("CDL 'achieve' step 'params' must be a mapping")
            aout["params"] = dict(aparams)
        raw_max = spec.get("max_attempts") if spec.get("max_attempts") is not None else raw.get("max_attempts")
        if raw_max is not None:
            try:
                ma = int(raw_max)
            except (TypeError, ValueError):
                raise ValueError("CDL 'achieve' step 'max_attempts' must be a positive integer") from None
            if ma < 1 or ma > MAX_ACHIEVE_ATTEMPTS_CAP:
                raise ValueError(f"CDL 'achieve' step 'max_attempts' must be between 1 and {MAX_ACHIEVE_ATTEMPTS_CAP}")
            aout["max_attempts"] = ma
        return {"achieve": aout}
    raise ValueError(
        "CDL step item must specify one of 'skill', 'achieve', 'sequential', 'unordered', or 'promotable'"
    )


def _normalize_cdl_steps(raw) -> dict:
    """Validate and normalize CDL hybrid `steps` (`sequential` / `unordered` / `promotable` <L, M, R>)."""
    if isinstance(raw, list):
        if not raw:
            raise ValueError("CDL 'steps' list must be non-empty")
        return {"sequential": [_normalize_cdl_step_item(x, depth=1) for x in raw]}
    if not isinstance(raw, dict) or not raw:
        raise ValueError("CDL 'steps' must be a non-empty mapping ('sequential', 'unordered', or 'promotable') or list")
    block_keys = [k for k in ("sequential", "unordered", "promotable") if k in raw]
    if not block_keys:
        raise ValueError("CDL 'steps' must contain 'sequential', 'unordered', or 'promotable'")
    if len(block_keys) == 1:
        return _normalize_cdl_step_item({block_keys[0]: raw[block_keys[0]]}, depth=0)
    # Allow explicit multi-section mapping, normalized into a sequential list of blocks.
    blocks = [_normalize_cdl_step_item({k: raw[k]}, depth=1) for k in block_keys]
    return {"sequential": blocks}


def flatten_cdl_steps(steps_spec: dict | list | None) -> list[dict]:
    """Flatten a normalized CDL `steps` tree into an ordered list of executable leaf steps
    (`kind: 'skill'` or `kind: 'achieve'`) while preserving `group_mode` (`sequential`,
    `unordered`, `promotable_left`, `promotable_middle`, `promotable_right`) metadata."""
    if not steps_spec:
        return []
    out: list[dict] = []

    def _walk(node, mode: str) -> None:
        if isinstance(node, list):
            for child in node:
                _walk(child, mode)
            return
        if not isinstance(node, dict):
            return
        if "sequential" in node:
            for child in node["sequential"]:
                _walk(child, "sequential" if mode == "root" else mode)
            return
        if "unordered" in node:
            for child in node["unordered"]:
                _walk(child, "unordered")
            return
        if "promotable" in node:
            prom = node["promotable"]
            if isinstance(prom, dict):
                for child in prom.get("left") or ():
                    _walk(child, "promotable_left")
                for child in prom.get("middle") or ():
                    _walk(child, "promotable_middle")
                for child in prom.get("right") or ():
                    _walk(child, "promotable_right")
            elif isinstance(prom, list):
                for child in prom:
                    _walk(child, "promotable_middle")
            return
        if "skill" in node:
            out.append({
                "kind": "skill",
                "skill": str(node["skill"]),
                "args": dict(node.get("args") or {}),
                "params": dict(node.get("params") or {}),
                "group_mode": "sequential" if mode == "root" else mode,
            })
            return
        if "achieve" in node and isinstance(node["achieve"], dict):
            ach = node["achieve"]
            out.append({
                "kind": "achieve",
                "goal": str(ach["goal"]),
                "check": dict(ach["check"]) if isinstance(ach.get("check"), dict) else None,
                "args": dict(ach.get("args") or {}),
                "params": dict(ach.get("params") or {}),
                "max_attempts": int(ach.get("max_attempts") or DEFAULT_ACHIEVE_MAX_ATTEMPTS),
                "group_mode": "sequential" if mode == "root" else mode,
            })

    _walk(steps_spec, "root")
    return out


def cdl_goal_matches(declared_achieves: str | None, target_goal: str | None, *, params: dict | None = None) -> bool:
    """Canonical predicate / normalized-string goal matching between a skill's `achieves`
    declaration and an `achieve` hole's target `goal`. Predicate names and formal parameter
    names declared in `params` match case-insensitively; concrete literal arguments match
    case-sensitively."""
    decl = " ".join(str(declared_achieves or "").split())
    targ = " ".join(str(target_goal or "").split())
    if not decl or not targ:
        return False
    if decl == targ:
        return True
    m_decl = _CDL_PRED_RE.fullmatch(decl)
    m_targ = _CDL_PRED_RE.fullmatch(targ)
    if not (m_decl and m_targ):
        return (not m_decl and not m_targ) and (decl.casefold() == targ.casefold())
    if m_decl.group(1).casefold() != m_targ.group(1).casefold():
        return False
    decl_args = _split_yaml_flow(m_decl.group(2), ",") if m_decl.group(2).strip() else []
    targ_args = _split_yaml_flow(m_targ.group(2), ",") if m_targ.group(2).strip() else []
    if len(decl_args) != len(targ_args):
        return False
    param_names = {str(k).strip().casefold() for k in (params or {}).keys() if str(k).strip()}
    for d_arg, t_arg in zip(decl_args, targ_args):
        ds = d_arg.strip()
        ts = t_arg.strip()
        if ds == ts:
            continue
        if ds.casefold() in param_names:
            continue
        return False
    return True


def validate_cdl_metadata(raw: dict | None) -> dict:
    """Validate and normalize optional CDL declarative fields (`achieves`, `params`,
    `assert_pre`, `effects`, `check`, `commit_policy`). Returns only present fields."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    if raw.get("achieves") is not None:
        ach = str(raw["achieves"]).strip()
        if ach:
            out["achieves"] = ach[:300]
    if raw.get("params") is not None:
        params_raw = raw["params"]
        if not isinstance(params_raw, dict):
            raise ValueError("CDL 'params' must be a mapping of parameter names to types/descriptions")
        norm_params: dict = {}
        for k, v in params_raw.items():
            ks = str(k or "").strip()
            if not ks:
                raise ValueError("CDL 'params' keys must be non-empty strings")
            norm_params[ks] = str(v).strip() if not isinstance(v, (dict, list)) else v
        if norm_params:
            out["params"] = norm_params
    if raw.get("assert_pre") is not None:
        pre_raw = raw["assert_pre"]
        if not isinstance(pre_raw, list):
            raise ValueError("CDL 'assert_pre' must be a list of read-only check assertions")
        norm_pre = [_normalize_cdl_check(item, allow_receipt=False) for item in pre_raw]
        if norm_pre:
            out["assert_pre"] = norm_pre
    if raw.get("effects") is not None:
        eff_raw = raw["effects"]
        if not isinstance(eff_raw, list):
            raise ValueError("CDL 'effects' must be a list of declarative effect strings")
        norm_effs = [str(item).strip() for item in eff_raw if str(item or "").strip()]
        if norm_effs:
            out["effects"] = norm_effs
    if raw.get("check") is not None:
        out["check"] = _normalize_cdl_check(raw["check"], allow_receipt=True)
    if raw.get("commit_policy") is not None and str(raw["commit_policy"]).strip():
        cp = str(raw["commit_policy"]).strip().lower()
        if cp not in ("soft", "manual"):
            raise ValueError(f"CDL 'commit_policy' must be 'soft' or 'manual', not {cp!r}")
        out["commit_policy"] = cp
    if raw.get("steps") is not None:
        out["steps"] = _normalize_cdl_steps(raw["steps"])
    return out


def skill_md(
    name,
    description,
    body,
    *,
    achieves=None,
    params=None,
    assert_pre=None,
    effects=None,
    check=None,
    commit_policy=None,
    steps=None,
) -> str:
    cdl = validate_cdl_metadata({
        k: v
        for k, v in (
            ("achieves", achieves),
            ("params", params),
            ("assert_pre", assert_pre),
            ("effects", effects),
            ("check", check),
            ("commit_policy", commit_policy),
            ("steps", steps),
        )
        if v is not None
    })
    if not cdl:
        return f"---\nname: {name}\ndescription: {description}\n---\n\n{body.strip()}\n"
    lines = ["---", f"name: {name}", f"description: {description}"]
    if "achieves" in cdl:
        lines.append(f"achieves: {json.dumps(cdl['achieves'], ensure_ascii=False)}")
    if "params" in cdl:
        lines.append(f"params: {json.dumps(cdl['params'], ensure_ascii=False)}")
    if "assert_pre" in cdl:
        lines.append(f"assert_pre: {json.dumps(cdl['assert_pre'], ensure_ascii=False)}")
    if "effects" in cdl:
        lines.append(f"effects: {json.dumps(cdl['effects'], ensure_ascii=False)}")
    if "check" in cdl:
        lines.append(f"check: {json.dumps(cdl['check'], ensure_ascii=False)}")
    if "commit_policy" in cdl:
        lines.append(f"commit_policy: {cdl['commit_policy']}")
    if "steps" in cdl:
        lines.append(f"steps: {json.dumps(cdl['steps'], ensure_ascii=False)}")
    lines.append("---")
    return "\n".join(lines) + f"\n\n{body.strip()}\n"


def parse_skill_md(text) -> dict:
    """{name, description, body} plus optional validated CDL frontmatter fields (`achieves`,
    `params`, `assert_pre`, `effects`, `check`, `commit_policy`) when present."""
    head: dict = {}
    body = text
    if text.startswith("---"):
        _, _, rest = text.partition("---")
        front, _, body = rest.partition("\n---")
        parsed_head, _ = _parse_yaml_block(front.splitlines(), 0, 0)
        if isinstance(parsed_head, dict):
            head = parsed_head
    if not head.get("name"):
        raise ValueError("a SKILL.md names its skill (name: in its front matter)")
    result = {
        "name": str(head["name"]).strip(),
        "description": str(head.get("description") or ""),
        "body": body.strip(),
    }
    cdl_raw = {k: head[k] for k in CDL_FRONTMATTER_KEYS if k in head and head[k] not in (None, "")}
    if cdl_raw:
        result.update(validate_cdl_metadata(cdl_raw))
    return result


def run_check_program(check_path: Path, context: dict, *, cwd: Path, timeout: int = CHECK_SECONDS) -> dict:
    """Execute a skill's `check.py` in a clean stdlib subprocess (`-E -s`), passing structured
    JSON context on stdin and `HARNESS_CHECK_CONTEXT`. Exit code 0 => achieved, non-zero => unachieved."""
    import os as _os

    runner = (
        "import ast, inspect, io, json, os, runpy, sys\n"
        "script_path = sys.argv[1]\n"
        "raw_ctx = sys.stdin.read()\n"
        "os.environ['HARNESS_CHECK_CONTEXT'] = raw_ctx\n"
        "ctx = json.loads(raw_ctx) if raw_ctx.strip() else {}\n"
        "sys.stdin = io.StringIO(raw_ctx)\n"
        "src = open(script_path, 'r', encoding='utf-8').read()\n"
        "tree = ast.parse(src, filename=script_path)\n"
        "def_only = all(isinstance(n, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Assign, ast.AnnAssign)) or (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)) for n in tree.body)\n"
        "space = runpy.run_path(script_path, run_name='__main__')\n"
        "if def_only:\n"
        "    fn = space.get('check') or space.get('main')\n"
        "    if callable(fn):\n"
        "        sig = inspect.signature(fn)\n"
        "        params = list(sig.parameters.values())\n"
        "        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)\n"
        "        pos = [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]\n"
        "        args_map = ctx.get('args') if isinstance(ctx.get('args'), dict) else {}\n"
        "        res_sum = ctx.get('result_summary', '')\n"
        "        if not params:\n"
        "            val = fn()\n"
        "        elif has_var_kw:\n"
        "            val = fn(**ctx)\n"
        "        elif len(pos) == 1:\n"
        "            p0 = pos[0].name\n"
        "            val = fn(args_map) if p0 == 'args' else (fn(res_sum) if p0 in ('result_summary', 'result') else fn(ctx))\n"
        "        elif len(pos) == 2 and pos[0].name == 'args':\n"
        "            val = fn(args_map, res_sum)\n"
        "        else:\n"
        "            kw = {k: v for k, v in ctx.items() if k in sig.parameters}\n"
        "            val = fn(**kw)\n"
        "        if val is False:\n"
        "            sys.exit(1)\n"
    )
    payload = json.dumps(context, default=str, ensure_ascii=False)
    started = time.monotonic()
    env = dict(_os.environ)
    env["HARNESS_CHECK_CONTEXT"] = payload
    try:
        done = subprocess.run(
            [sys.executable, "-E", "-s", "-c", runner, str(check_path)],
            input=payload,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
            env=env,
            **hidden_window_kwargs(),
        )
        achieved = done.returncode == 0
        output = (done.stdout + done.stderr)[-2000:].strip()
    except subprocess.TimeoutExpired:
        achieved = False
        output = "check program timed out"
    return {
        "achieved": achieved,
        "output": output,
        "seconds": round(max(0.0, time.monotonic() - started), 3),
    }


def run_test(code, test, *, name=None, folder=None) -> dict:
    """The skill's own test, in a fresh interpreter: {ok, output, seconds}. The program is
    importable as `skill` and by the skill's own name."""
    with tempfile.TemporaryDirectory() as root:
        Path(root, "skill.py").write_text(code, encoding="utf-8")
        if name and name != "skill":
            Path(root, f"{name}.py").write_text(code, encoding="utf-8")
        Path(root, "check.py").write_text("from skill import *\n" + test, encoding="utf-8")
        started = time.time()
        try:
            done = subprocess.run([sys.executable, "-E", "-s", "check.py"], cwd=root, capture_output=True, text=True,
                                  timeout=TEST_SECONDS, encoding="utf-8", errors="replace", **hidden_window_kwargs())
            ok, output = done.returncode == 0, (done.stdout + done.stderr)[-2000:]
        except subprocess.TimeoutExpired:
            ok, output = False, "the test ran out of time"
    return {"ok": ok, "output": output, "seconds": round(time.time() - started, 2), "method": "own_test"}


def check_loader_gate(item) -> dict:
    """Validate an executable Candidate through the real kernel `stage_entries` loader gate
    before admission so a skill that passes `run_test` cannot break TaskRun startup."""
    from harness.sdk import stage_entries

    rev = item.revision()
    try:
        stage_entries([(rev, False)], {}, {}, None)
    except Exception as error:
        detail = str(error)
        why = (
            f"Loader gate rejected {rev.key}: {detail}. "
            "Move module-level calls (such as re.compile(...), os.path.join(...), Path(...)) "
            "and top-level control flow (such as if __name__ == '__main__') inside functions, "
            "then retry."
        )
        return {"ok": False, "key": rev.key, "error": detail, "why": why}
    return {"ok": True, "key": rev.key}


class _BackgroundStopped(Exception):
    """Raised internally when a background learning thread is stopped by the owner or host."""


class Learning:
    """One identity's learning (its life's)."""

    def __init__(self, life):
        self.life = life
        self.identity = life.identity
        self.skills_root = self.identity.directory / "skills"
        self.skills_root.mkdir(exist_ok=True)
        self.state_path = self.identity.directory / "learning-state.json"
        self.state = read(self.state_path, {})
        raw_pending = self.state.get("pending_reviews")
        self.reviews = {str(k): float(v) for k, v in raw_pending.items()} if isinstance(raw_pending, dict) else {}
        self._dreaming = False
        self._reviewing = 0
        self._bg_tasks: dict[str, dict] = {}
        self._bg_stopping = False
        self._tls = threading.local()
        self._lock = threading.RLock()
        if "last_consolidated" not in self.state:
            # Start at 0.0 so a fresh autonomous agent can consolidate and compile its behavior
            # tree as soon as real unconsolidated experience accumulates (no artificial Day-1 lockout).
            self.state["last_consolidated"] = 0.0
            self.state.setdefault("unconsolidated_turns", 0)
            self.state.setdefault("substantive_turns_since_dream", 0)
            self.state.setdefault("last_activity", 0.0)
            self.state.setdefault("pending_reviews", {})
            self._save()

    def _save(self) -> None:
        with self._lock:
            save(self.state_path, self.state)

    def _record_diagnostic(self, kind: str, name: str, reason: str) -> None:
        """Persist bounded rejection/validation diagnostics in learning-state.json instead of
        silently swallowing PolicyCompiler or Tree.evolve errors."""
        with self._lock:
            diags = list(self.state.get("recent_diagnostics") or ())
            diags.append({
                "time": self.life.clock(),
                "kind": str(kind),
                "name": str(name),
                "reason": str(reason)[:300],
            })
            self.state["recent_diagnostics"] = diags[-20:]
            self._save()

    def mode(self) -> str:
        own = (self.identity.settings_section("learning") or {}).get("mode")
        if own in MODES:
            return own
        try:
            from harness.sdk import Settings, data

            value = Settings(data()).get().get("learning", {}).get("mode", "on")
        except Exception:
            value = "on"
        return value if value in MODES else "on"

    def learner(self):
        from harness.sdk import Learner

        return Learner(self.identity.library, {"path": str(self.identity.library), "learn": "on"}, create=True)

    # Beats.

    def turn_ended(self, chat, *, substantive: bool = True) -> None:
        if self.mode() in ("on", "review_first", "replay_always"):
            now = self.life.clock()
            self.life._last_activity_at = now
            with self._lock:
                self.reviews[chat] = now
                self.state["pending_reviews"] = dict(self.reviews)
                self.state["unconsolidated_turns"] = int(self.state.get("unconsolidated_turns") or 0) + 1
                if substantive:
                    self.state["substantive_turns_since_dream"] = (
                        int(self.state.get("substantive_turns_since_dream") or 0) + 1
                    )
                self.state["last_activity"] = now
                self._save()

    def mark_turns_consolidated(self) -> None:
        with self._lock:
            if int(self.state.get("unconsolidated_turns") or 0) > 0:
                self.state["unconsolidated_turns"] = 0
                self._save()

    def _memory_revision(self) -> int:
        # Asked on idle ticks: the revision file alone, not every memory entry.
        if hasattr(self.identity, "memory_revision"):
            try:
                return self.identity.memory_revision()
            except Exception:
                return 0
        if hasattr(self.identity, "memory"):
            try:
                return int((self.identity.memory() or {}).get("revision") or 0)
            except Exception:
                return 0
        return 0

    def _memory_store_stats(self) -> dict:
        """Whole-store active memory occupancy (`used`, `limit`, `ratio`) matching `state.MEMORY_CHARS`."""
        limit = max(1, int(state_mod.MEMORY_CHARS))
        used = None
        if hasattr(self.identity, "memory_state_stats"):
            try:
                stats = self.identity.memory_state_stats()
                if isinstance(stats, dict) and isinstance(stats.get("store_chars"), (int, float)):
                    used = int(stats["store_chars"])
            except Exception:
                used = None
        if used is None and hasattr(self.identity, "_all_entries"):
            try:
                active = self.identity._all_entries(archived=False)
                used = len(json.dumps({r["file"]: r["text"] for r in active}, ensure_ascii=False))
            except Exception:
                used = 0
        used = int(used or 0)
        return {
            "used": used,
            "limit": limit,
            "ratio": round(float(used) / float(limit), 4),
        }

    def _memory_pressure(self, last_consolidated: float) -> tuple[int, float, float]:
        """Return `(memory_delta_count, hot_memory_ratio, store_memory_ratio)` without scanning
        individual entry files on idle ticks when cached stats are up to date.

        Phase 1a compatibility: `store_memory_ratio` is explicitly pinned to `hot_memory_ratio`
        (never `store_chars / 64000`) so legacy custom trees containing `store_memory_ratio >= 0.85`
        never loop on >64KB unbounded `scoped` blackboards."""
        from harness_agent.memory.state import HOT_GLOBAL_CHARS, compute_hot_view_pressure

        last_rev_raw = self.state.get("last_consolidated_memory_rev")
        last_rev = int(last_rev_raw) if last_rev_raw is not None else 0
        stats = None
        if hasattr(self.identity, "memory_state_stats"):
            try:
                stats = self.identity.memory_state_stats()
            except Exception:
                stats = None
        if isinstance(stats, dict):
            mem_rev = int(stats.get("revision") or 0)
            hot_chars = stats.get("hot_chars")
            hot_limit = max(1, int(stats.get("hot_limit") or HOT_GLOBAL_CHARS))
            hot_ratio = round(float(hot_chars) / float(hot_limit), 4) if isinstance(hot_chars, (int, float)) else None
            if hot_ratio is not None:
                if last_rev_raw is not None and mem_rev == last_rev:
                    return 0, float(hot_ratio), float(hot_ratio)
                key_revs = stats.get("key_revs")
                if isinstance(key_revs, dict):
                    maint_revs = self.state.get("maintenance_memory_revs") or {}
                    delta = sum(
                        1
                        for k, r in key_revs.items()
                        if int(r or 0) > last_rev and int(r or 0) != int(maint_revs.get(k) or -1)
                    )
                    return int(delta), float(hot_ratio), float(hot_ratio)
            elif last_rev_raw is not None and mem_rev == last_rev:
                if hasattr(self.identity, "_all_entries"):
                    try:
                        entries = self.identity._all_entries(archived=False)
                        hc, hl, _ = compute_hot_view_pressure(entries)
                        hot_ratio = round(float(hc) / float(max(1, hl)), 4)
                    except Exception:
                        hot_ratio = 0.0
                return 0, float(hot_ratio or 0.0), float(hot_ratio or 0.0)
        else:
            mem_rev = self._memory_revision()
            hot_ratio = None
            if last_rev_raw is not None and mem_rev == last_rev:
                return 0, 0.0, 0.0

        # Fallback for legacy `.state.json` lacking `key_revs` / `hot_chars`:
        if not hasattr(self.identity, "_all_entries"):
            return 0, float(hot_ratio or 0.0), float(hot_ratio or 0.0)
        try:
            entries = self.identity._all_entries(archived=False)
        except Exception:
            return 0, float(hot_ratio or 0.0), float(hot_ratio or 0.0)
        if last_consolidated > 0:
            delta_keys = {
                str(r.get("key") or "")
                for r in entries
                if r.get("key") and float(r.get("updated") or 0.0) > last_consolidated
            }
        else:
            delta_keys = {str(r.get("key") or "") for r in entries if r.get("key")}
        if hot_ratio is None:
            hc, hl, _ = compute_hot_view_pressure(entries)
            hot_ratio = round(float(hc) / float(max(1, hl)), 4)
        return len(delta_keys), float(hot_ratio), float(hot_ratio)

    def blackboard_facts(self, now: float, *, chat: str | None = None) -> dict:
        """Pure objective Blackboard measurements for the Behavior Tree (zero hidden thresholds).
        All quiet-review and consolidation thresholds live explicitly on the tree nodes themselves."""
        last_consolidated = float(self.state.get("last_consolidated") or 0.0)
        last_activity = float(self.state.get("last_activity") or 0.0)
        idle_s = max(0.0, now - last_activity) if last_activity > 0 else max(0.0, now - float(getattr(self.life, "_started_at", now)))
        since_cons = max(0.0, now - last_consolidated) if last_consolidated > 0 else 1e9
        memory_delta_count, hot_memory_ratio, store_memory_ratio = self._memory_pressure(last_consolidated)
        substantive_turns = int(self.state.get("substantive_turns_since_dream") or 0)
        out = {
            "dreaming": bool(self._dreaming),
            "idle_seconds": round(idle_s, 2),
            "since_consolidated": round(since_cons, 2),
            "unconsolidated_turns": int(self.state.get("unconsolidated_turns") or 0),
            "substantive_turns_since_dream": substantive_turns,
            "unconsolidated_memories": int(memory_delta_count),
            "memory_delta_count": int(memory_delta_count),
            "hot_memory_ratio": float(hot_memory_ratio),
            "store_memory_ratio": float(store_memory_ratio),
            "pending_reviews_count": len(self.reviews),
        }
        target_chat = chat
        if target_chat is None:
            target_chat = next((c for c in list(self.reviews) if c not in self.life.busy), None)
            out["pending_review_chat"] = target_chat
        if target_chat is not None:
            ended = self.reviews.get(target_chat)
            if ended is not None:
                last = max([r["time"] for r in self.life.chats.read(target_chat, limit=5)] or [ended])
                out["pending_review"] = True
                out["chat_busy"] = target_chat in self.life.busy
                out["chat_quiet_seconds"] = round(max(0.0, now - max(ended, last)), 2)
            else:
                out["pending_review"] = False
                out["chat_busy"] = target_chat in self.life.busy
                out["chat_quiet_seconds"] = 0.0
        else:
            out["pending_review"] = False
            out["chat_busy"] = bool(self.reviews)
            out["chat_quiet_seconds"] = 0.0
        return out

    def drain_ready_reviews(self) -> list[str]:
        """Atomically pop all non-busy chats currently queued for silent background review."""
        with self._lock:
            ready = [c for c in list(self.reviews) if c not in self.life.busy]
            for c in ready:
                self.reviews.pop(c, None)
            if ready:
                self.state["pending_reviews"] = dict(self.reviews)
                self._save()
            return ready

    def consolidate_ready(self, now) -> bool:
        """Evaluate consolidation readiness canonically via `Tree.tick(root, B)` (zero node-name peeking)."""
        tree = getattr(self.life, "tree", None)
        if tree is None:
            return False
        sit_view = {**self.life._view(now=now), "event": None}
        res = tree.tick(
            sit_view,
            accept=lambda n: isinstance(n.get("do"), dict) and n["do"].get("skill") == "builtin.dream",
            record_use=False,
        )
        return bool(res.taken)

    def _uses_acp_backend(self) -> bool:
        """True when the identity's model is an agent that runs its own turns: it is no model
        to call, so background learning waits for a configured one."""
        if getattr(self.life, "review_model", None):
            return False
        chosen = self.identity.effective().get("learning.review_model") or self.identity.model_entry()
        if isinstance(chosen, str) and chosen.startswith("acp:"):
            return True
        config_fn = getattr(self.life, "model_config_fn", None)
        if callable(config_fn):
            try:
                cfg = config_fn(chosen)
            except Exception:
                cfg = None
            if isinstance(cfg, dict) and cfg.get("backend") == "acp":
                return True
        return False

    def due_events(self, now) -> list[tuple[str, dict]]:
        """Evaluate due learning actions canonically via `Tree.tick(root, B)` — zero hidden
        timer thresholds and zero node-name peeking in Python."""
        events: list[tuple[str, dict]] = []
        if self.mode() not in ("on", "review_first", "replay_always"):
            with self._lock:
                if self.reviews:
                    self.reviews.clear()
                    self.state["pending_reviews"] = {}
                    self._save()
            return events
        tree = getattr(self.life, "tree", None)
        if tree is None:
            return events
        for chat in list(self.reviews):
            sit_view = {**self.life._view(chat=chat, now=now), "event": None}
            rev_res = tree.tick(
                sit_view,
                accept=lambda n: isinstance(n.get("do"), dict) and n["do"].get("skill") == "builtin.review",
                record_use=False,
            )
            if rev_res.taken:
                events.append((chat, {"kind": "chat.quiet", "scope": "internal", "data": {"chat": chat}}))
        if self.consolidate_ready(now):
            events.append((MAIN, {
                "kind": "learning.consolidate_ready",
                "scope": "internal",
                "data": {"turns": int(self.state.get("unconsolidated_turns") or 0)},
            }))
        return events

    def _is_bg_cancelled(self) -> bool:
        ev = getattr(self._tls, "cancel_event", None)
        return bool(ev is not None and ev.is_set())

    def _check_bg_cancelled(self) -> None:
        if self._is_bg_cancelled():
            raise _BackgroundStopped("background task stopped")

    def active_background_tasks(self) -> tuple[list[dict], bool]:
        """Thread-safe snapshot of active HTTP background learning tasks and stopping state."""
        with self._lock:
            tasks = [
                {
                    "id": str(row["id"]),
                    "kind": str(row["kind"]),
                    "target_chat": row.get("target_chat"),
                    "started": float(row["started"]),
                }
                for row in self._bg_tasks.values()
            ]
            return tasks, bool(self._bg_stopping and tasks)

    def stop_background(self) -> int:
        """Signal all active HTTP background learning threads to cancel cleanly."""
        with self._lock:
            count = len(self._bg_tasks)
            if count > 0:
                self._bg_stopping = True
                for row in self._bg_tasks.values():
                    ev = row.get("cancel")
                    if ev is not None:
                        ev.set()
            return count

    def run_review_async(self, chat) -> None:
        """Start the background quiet review for `chat` (called by T_0's builtin.review skill).
        Uses lightweight HTTP review when available, or a silent reflection wake on the dedicated
        internal maintenance lane for ACP backends."""
        with self._lock:
            popped = self.reviews.pop(chat, None)
            if popped is not None:
                self.state["pending_reviews"] = dict(self.reviews)
                self._save()
        if popped is None and self.mode() not in ("on", "review_first", "replay_always"):
            return
        if self._uses_acp_backend():
            if hasattr(self.life, "submit_quiet_review"):
                self.life.submit_quiet_review(chat)
            return
        task_id = f"bg-review-{uuid.uuid4().hex[:8]}"
        cancel_evt = threading.Event()
        with self._lock:
            self._reviewing += 1
            self._bg_tasks[task_id] = {
                "id": task_id,
                "kind": "review",
                "target_chat": str(chat),
                "started": float(self.life.clock()),
                "cancel": cancel_evt,
            }
        self.life.chats.notify()

        def _run_rev():
            self._tls.cancel_event = cancel_evt
            try:
                self._quietly(self.review, chat)
            finally:
                self._tls.cancel_event = None
                with self._lock:
                    self._bg_tasks.pop(task_id, None)
                    self._reviewing = max(0, self._reviewing - 1)
                    if not self._bg_tasks:
                        self._bg_stopping = False
                try:
                    self.life.chats.notify()
                except Exception:
                    pass

        threading.Thread(target=_run_rev, daemon=True).start()

    def run_dream_async(self) -> None:
        """Start idle consolidation in the background (called by T_0's builtin.dream skill)."""
        now = self.life.clock()
        task_id = f"bg-dream-{uuid.uuid4().hex[:8]}"
        cancel_evt = threading.Event()
        with self._lock:
            if self._dreaming:
                return
            self._dreaming = True
            self._bg_tasks[task_id] = {
                "id": task_id,
                "kind": "dream",
                "target_chat": None,
                "started": float(now),
                "cancel": cancel_evt,
            }
            self.state["last_consolidated"] = now
            self.state["unconsolidated_turns"] = 0
            self.state["substantive_turns_since_dream"] = 0
            # Chats still waiting for their own review keep it: consolidation sees turn titles only.
            self.state["dreamed"] = datetime.fromtimestamp(now).date().isoformat()
            self._save()
        self.life.chats.notify()

        def _run():
            self._tls.cancel_event = cancel_evt
            try:
                self._quietly(self.dream)
            finally:
                self._tls.cancel_event = None
                with self._lock:
                    self._bg_tasks.pop(task_id, None)
                    self.state["last_consolidated_memory_rev"] = self._memory_revision()
                    self._save()
                    self._dreaming = False
                    if not self._bg_tasks:
                        self._bg_stopping = False
                try:
                    self.life.chats.notify()
                except Exception:
                    pass

        threading.Thread(target=_run, daemon=True).start()

    def consolidated(self) -> None:
        """A consolidation turn ended: what it wrote itself is no new memory to consolidate."""
        with self._lock:
            self.state["unconsolidated_turns"] = 0
            self.state["substantive_turns_since_dream"] = 0
            self.state["last_consolidated_memory_rev"] = self._memory_revision()
            self._save()

    def tick(self, now) -> None:
        """Evaluate due learning situations via the single canonical Behavior Tree tick."""
        if self.mode() not in ("on", "review_first", "replay_always"):
            with self._lock:
                if self.reviews:
                    self.reviews.clear()
                    self.state["pending_reviews"] = {}
                    self._save()
            return
        sit_view = self.life._view(now=now)
        for taken in self.life.tree.judge_situations(sit_view, self.life.held):
            if (taken.get("answer") or {}).get("notify") == "limit":
                self.life._sleep_notified = True
            self.life._answer(MAIN, taken, view=sit_view)

    def _quietly(self, function, *args):
        try:
            function(*args)
        except _BackgroundStopped:
            return
        except SpendingLimit as error:
            try:
                self.life.chats.record(MAIN, "deferred", reason=f"learning waits: {error}")
            except Exception:
                pass
        except Exception as error:
            try:
                self.life.chats.record(MAIN, "error", quiet=True, error=f"learning: {type(error).__name__}: {error}")
            except Exception:
                pass

    def _model(self):
        from harness_agent.cli import model as chat_model

        chosen = self.identity.effective().get("learning.review_model") or self.identity.model_entry()
        return self.life.review_model() if hasattr(self.life, "review_model") and self.life.review_model else chat_model(chosen)

    def _ask(self, system, content, chat) -> dict:
        self._check_bg_cancelled()
        if self._uses_acp_backend():
            return {"propose": "nothing"}
        account = self.identity.account()
        model = self._model()
        refused = account.refusal(model, whose="own")
        if refused:
            raise SpendingLimit(refused)
        started = time.monotonic()
        reply = model.complete(system, [{"role": "user", "content": content}])
        elapsed = round(max(0.0, time.monotonic() - started), 2)
        raw_seconds = getattr(reply, "seconds", None)
        usage = {**(reply.usage or {}), "seconds": float(raw_seconds) if raw_seconds and float(raw_seconds) > 0 else elapsed}
        account.charge(model, usage, {"kind": "learning", "id": chat, "whose": "own"})
        self._check_bg_cancelled()
        return _extract_json_object(reply.text)

    def _memory_use_lookup(self):
        """A function (key, scope, row) -> age/idle/uses fields for review prompts, so a reviewer
        can tell a stale entry from a live one. Rows from `identity.memory()` carry no file, so the
        file is found by key, scope, chat and place (chat entries of different chats may share a key)."""

        def _use_index(key, scope, row):
            r = row or {}
            return (str(key), str(scope or "private"), str(r.get("chat") or ""), str(r.get("place") or ""))

        if not hasattr(self.identity, "memory_usage") or not hasattr(self.identity, "_all_entries"):
            return lambda key, scope, row: {}
        try:
            usage = self.identity.memory_usage()
            files = {_use_index(r.get("key"), r.get("scope"), r): r.get("file")
                     for r in self.identity._all_entries(archived=False)}
        except Exception:
            return lambda key, scope, row: {}
        now = self.life.clock() if hasattr(self.life, "clock") else None

        def _use_of(key, scope, row):
            full = dict(row or {})
            full.setdefault("file", files.get(_use_index(key, scope, full)))
            return memory_use_view(full, usage, now)

        return _use_of

    def _known_memories(self, *, chat: str | None = None, place: str | None = None, private: bool = True) -> tuple[list[dict], list[dict]]:
        """Single source of truth for hot `memory` and cold `scoped_memories` visible to background
        review/dreaming prompts, preserving strict L4 isolation for shared chats."""
        hot_known: list[dict] = []
        scoped_known: list[dict] = []
        use_of = self._memory_use_lookup()
        if not private:
            if chat and hasattr(self.identity, "memory"):
                visible = self.identity.memory(chat=chat, place=None, private=False).get("entries") or {}
                for k, v in list(visible.items())[:40]:
                    if v.get("scope") == "chat":
                        raw_text = str(v.get("text") or "")
                        hot_known.append({
                            "key": k,
                            "scope": "chat",
                            "chars": len(raw_text),
                            "limit": MAX_MEMORY_ENTRY_CHARS,
                            **use_of(k, "chat", v),
                            "text": " ".join(raw_text.split())[:300],
                        })
            return hot_known, scoped_known
        if chat is not None and hasattr(self.identity, "memory"):
            visible = self.identity.memory(chat=chat, place=place, private=True).get("entries") or {}
            for k, v in list(visible.items())[:60]:
                sc = "project" if v.get("scope") == "project" else ("chat" if v.get("scope") == "chat" else "global")
                raw_text = str(v.get("text") or "")
                row = {
                    "key": k,
                    "scope": sc,
                    "chars": len(raw_text),
                    "limit": MAX_MEMORY_ENTRY_CHARS,
                    **use_of(k, v.get("scope", "private"), v),
                    "text": " ".join(raw_text.split())[:300],
                }
                if v.get("place"):
                    row["place"] = v["place"]
                hot_known.append(row)
        elif hasattr(self.identity, "_all_entries"):
            for r in self.identity._all_entries(archived=False):
                sc_raw = r.get("scope", "private")
                if sc_raw in ("private", "project", "chat"):
                    raw_text = str(r.get("text") or "")
                    row = {
                        "key": r["key"],
                        "scope": "global" if sc_raw == "private" else sc_raw,
                        "chars": len(raw_text),
                        "limit": MAX_MEMORY_ENTRY_CHARS,
                        **use_of(r["key"], sc_raw, r),
                        "text": " ".join(raw_text.split())[:300],
                    }
                    if r.get("place"):
                        row["place"] = r["place"]
                    if r.get("chat"):
                        row["chat"] = r["chat"]
                    hot_known.append(row)
                    if len(hot_known) >= 60:
                        break
        if hasattr(self.identity, "_all_entries"):
            for r in self.identity._all_entries(archived=False):
                if r.get("scope") == "scoped":
                    raw_text = str(r.get("text") or "")
                    scoped_known.append({
                        "key": r["key"],
                        "chars": len(raw_text),
                        "limit": MAX_MEMORY_ENTRY_CHARS,
                        **use_of(r["key"], "scoped", r),
                        "text": " ".join(raw_text.split())[:600],
                    })
            scoped_known = least_recently_used_first(scoped_known)[:40]
        return hot_known, scoped_known

    def review(self, chat) -> dict:
        """Look back at a chat's last turn and propose at most one new thing."""
        raw_rows = self.life.chats.read(chat, limit=120)
        records = [r for r in raw_rows
                   if r["event"] not in ("model_request", "model_reply", "queued", "wake_queued", "turn_started")]
        if not records:
            return {"propose": "nothing"}
        # Include compact recent tool observations from brain/conversation.json when available
        # so background review sees domain specifications or rules read during exploration.
        recent_findings: list[str] = []
        try:
            conv_path = self.life.chats.folder(chat) / "brain" / "conversation.json"
            if conv_path.exists():
                conv = read(conv_path, {})
                msgs = conv.get("messages") if isinstance(conv, dict) else None
                if isinstance(msgs, list):
                    for m in msgs[-10:]:
                        if not isinstance(m, dict):
                            continue
                        role = m.get("role")
                        content_val = m.get("content")
                        if isinstance(content_val, str) and content_val.strip() and role in ("tool", "assistant"):
                            recent_findings.append(f"[{role}] " + content_val.strip()[:800])
        except Exception:
            pass
        meta = self.life.chats.meta(chat) if hasattr(self.life.chats, "meta") else {}
        bound_place = meta.get("place") if isinstance(meta, dict) else None
        is_private = not bool(isinstance(meta, dict) and meta.get("thing") and not str(meta["thing"]).startswith("private:"))
        mem_known, scoped_known = self._known_memories(chat=chat, place=bound_place, private=is_private)
        vocab = self.life.compiler.live_vocabulary() if hasattr(self.life, "compiler") else {}
        wake_summary = (
            self.life.compiler.recent_wake_summary(limit=15)
            if is_private and hasattr(self.life, "compiler")
            else None
        )
        last_leaf = str(getattr(self.life, "_last_matched_leaf", {}).get(chat) or "").strip() if is_private else ""
        last_path = list(getattr(self.life, "_last_matched_path", {}).get(chat) or ()) if is_private else []
        review_skills_list = self.skills()
        review_topo_audit = None
        if is_private and hasattr(self.life.tree, "topology_audit"):
            try:
                rev_traces = self.life.compiler.trace.read() if hasattr(self.life, "compiler") else None
                review_topo_audit = self.life.tree.topology_audit(
                    recent_traces=rev_traces,
                    skills={r["name"]: r for r in review_skills_list},
                )
            except Exception:
                review_topo_audit = None
        known = {
            **vocab,
            "skills": vocab.get("skills") or [row["name"] for row in review_skills_list],
            "tree": self.life.tree.describe(),
            "memory": mem_known,
            **({"memory_store": self._memory_store_stats()} if is_private else {}),
            **({"scoped_memories": scoped_known} if is_private else {}),
            **({"custom_tree": self.life.tree.describe_custom_context()}
               if is_private and hasattr(self.life.tree, "describe_custom_context") else {}),
            **({"topology_audit": review_topo_audit} if is_private and isinstance(review_topo_audit, dict) else {}),
            **({"last_matched_leaf": last_leaf} if is_private and last_leaf else {}),
            **({"last_matched_path": last_path} if is_private and last_path else {}),
            **({"recent_wakes": wake_summary["recent_wakes"],
                "repeat_patterns": wake_summary["repeat_patterns"],
                "silent_noop_count": wake_summary["silent_noop_count"],
                "error_count": wake_summary["error_count"],
                "error_patterns": wake_summary["error_patterns"],
                "longest_silent_streak": wake_summary["longest_silent_streak"],
                "longest_error_streak": wake_summary["longest_error_streak"]}
               if wake_summary is not None else {}),
            **({"place": bound_place} if bound_place else {}),
        }
        payload = {"what_happened": records[-80:], "you_know": known}
        if recent_findings:
            payload["recent_findings"] = recent_findings[-6:]
        content = json.dumps(payload, ensure_ascii=False)[-60000:]
        proposal = self._ask(REVIEW, content, chat)
        return self.take(chat, proposal, place=bound_place, private=is_private)

    def take(self, chat, proposal, *, place=None, private=True) -> dict:
        if not isinstance(proposal, dict):
            return {"propose": "nothing"}
        # Multi-axis decoupled output: evaluate each axis independently when `propose` is omitted.
        # Support either a single dict or a list of dicts per axis (e.g. fact + scoped memory, or
        # composite subtree + inject leaves) executed in order: memory -> skill -> tree_evolve -> practice.
        if "propose" not in proposal and any(k in proposal for k in ("memory", "skill", "tree_evolve", "reaction", "practice")):
            results = {}
            for axis, kind in (("memory", "memory"), ("skill", "skill"), ("tree_evolve", "tree_evolve"),
                               ("reaction", "reaction"), ("practice", "practice")):
                sub = proposal.get(axis)
                if isinstance(sub, dict) and sub:
                    results[axis] = self.take(chat, {"propose": kind, **sub}, place=place, private=private)
                elif isinstance(sub, list) and sub:
                    items = [
                        self.take(chat, {"propose": kind, **entry}, place=place, private=private)
                        for entry in sub[:12]
                        if isinstance(entry, dict) and entry
                    ]
                    if items:
                        results[axis] = items
            return results or {"propose": "nothing"}
        kind = proposal.get("propose")
        if kind == "skill":
            return self.learn_skill(chat, proposal)
        if kind in ("reaction", "tree_evolve"):
            op = str(proposal.get("op") or "add") if kind == "tree_evolve" else "add"
            if op == "add" and hasattr(self.life, "compiler"):
                admitted = self.life.compiler.admit_candidate(
                    name=str(proposal.get("name") or ""),
                    when=proposal.get("when"),
                    do=proposal.get("do"),
                    parent=proposal.get("parent"),
                    under=proposal.get("under"),
                    before=proposal.get("before"),
                    after=proposal.get("after"),
                    about=str(proposal.get("about") or ""),
                    kind=proposal.get("kind"),
                    policy=proposal.get("policy"),
                    decorator=proposal.get("decorator"),
                    origin_chat=chat,
                )
                if not admitted["ok"]:
                    self._record_diagnostic("reaction", str(proposal.get("name") or ""), admitted["reason"])
                    self.life.chats.record(chat, "learning_rejected", kind="reaction",
                                           name=str(proposal.get("name") or ""), reason=admitted["reason"])
                    return {"propose": "nothing", "why": admitted["reason"]}
                row = admitted["node"]
                return {"learned": row["name"], "op": op, "replay": admitted.get("replay")}
            skills_map = {r["name"]: r for r in self.skills()}
            places_map = {pid: {"kind": p.kind} for pid, p in self.life.places.items()}
            try:
                row = self.life.tree.evolve(
                    authority="own",
                    op=op,
                    name=str(proposal.get("name") or ""),
                    when=proposal.get("when"),
                    do=proposal.get("do"),
                    parent=proposal.get("parent"),
                    under=proposal.get("under"),
                    before=proposal.get("before"),
                    after=proposal.get("after"),
                    target=proposal.get("target"),
                    about=str(proposal.get("about") or "") if proposal.get("about") is not None else None,
                    kind=proposal.get("kind"),
                    policy=proposal.get("policy"),
                    decorator=proposal.get("decorator"),
                    skills=skills_map,
                    places=places_map,
                    origin={"chat": chat, "time": self.life.clock()},
                )
            except (ValueError, TypeError) as error:
                self._record_diagnostic("reaction", str(proposal.get("name") or ""), str(error))
                self.life.chats.record(chat, "learning_rejected", kind="reaction",
                                       name=str(proposal.get("name") or ""), reason=str(error))
                return {"propose": "nothing", "why": str(error)}
            if op == "add" and self.mode() == "review_first":
                self.life.tree.enable(row["name"], False)
            if isinstance(row, dict) and row.get("name"):
                self.life.chats.record(chat, "learned", kind="reaction", name=row["name"],
                                       evidence=row.get("evidence", "proposed"), under=row.get("under"), op=op)
                return {"learned": row["name"], "op": op}
            return {"evolved": proposal.get("name"), "op": op}
        if kind == "memory" and proposal.get("key"):
            raw_op = str(proposal.get("op") or "save").strip().lower()
            raw_scope = str(proposal.get("scope") or "").strip().lower()
            if not private:
                eff_scope, eff_place = "chat", None
            elif raw_scope == "scoped":
                eff_scope, eff_place = "scoped", None
            elif raw_scope in ("global", "private"):
                eff_scope, eff_place = "private", None
            elif raw_scope == "chat":
                eff_scope, eff_place = "chat", None
            elif place:
                eff_scope, eff_place = "project", place
            else:
                eff_scope, eff_place = "private", None
            key = str(proposal["key"]).strip()[:160]
            if not key:
                return {"propose": "nothing"}
            if raw_op in ("archive", "forget"):
                if not private:
                    return {"propose": "nothing", "why": "memory archival in review requires private scope"}
                if hasattr(self.identity, "archive_memory"):
                    try:
                        arch_scope = eff_scope if raw_scope else None
                        self.identity.archive_memory(
                            key,
                            expected=self.identity.memory()["revision"],
                            scope=arch_scope,
                            place=eff_place if arch_scope == "project" else place,
                            chat=chat if arch_scope == "chat" else None,
                            reason=str(proposal.get("reason") or "background review cleanup")[:120],
                        )
                        self.life.chats.record(
                            chat,
                            "learned",
                            kind="memory_archived",
                            name=key,
                            scope="global" if eff_scope == "private" else eff_scope,
                        )
                        return {"archived": key, "scope": eff_scope}
                    except ValueError as exc:
                        self._record_diagnostic("memory", key, str(exc))
                        self.life.chats.record(chat, "learning_rejected", kind="memory", name=key, reason=str(exc))
                        return {"propose": "nothing", "why": str(exc)}
                return {"propose": "nothing"}
            if not proposal.get("text"):
                return {"propose": "nothing"}
            try:
                self.identity.remember(
                    key,
                    str(proposal["text"])[:1200],
                    source=chat,
                    expected=self.identity.memory()["revision"],
                    scope=eff_scope,
                    place=eff_place,
                    chat=chat,
                )
            except MemoryFullError as exc:
                self._record_diagnostic("memory", key, str(exc))
                self.life.chats.record(chat, "learning_rejected", kind="memory", name=key, reason=str(exc))
                return {"propose": "nothing", "why": str(exc), "memory_full": True}
            except ValueError as exc:
                self._record_diagnostic("memory", key, str(exc))
                self.life.chats.record(chat, "learning_rejected", kind="memory", name=key, reason=str(exc))
                return {"propose": "nothing", "why": str(exc)}
            self.life.chats.record(
                chat,
                "learned",
                kind="memory",
                name=key,
                scope="global" if eff_scope == "private" else eff_scope,
                **({"place": eff_place} if eff_place else {}),
            )
            return {"learned": key, "scope": eff_scope, **({"place": eff_place} if eff_place else {})}
        if kind == "practice" and proposal.get("what") and self.life.proactive_allows("learn"):
            mins = proposal.get("minutes")
            self.life.intend(chat, {"what": f"practise: {proposal['what']}", "kind": "practice",
                                    "in_minutes": float(mins) if mins is not None else 60.0})
            return {"practice": proposal["what"]}
        return {"propose": "nothing"}

    def learn_skill(self, chat, proposal) -> dict:
        """Admit either:
        - an executable skill (`SKILL.md` + `program.py` + `test.py`, self-tested in a fresh stdlib interpreter), or
        - a reusable non-code behavior (`SKILL.md` only, e.g. `write_blog`, `review_pr`) that becomes a first-class
          action in the agent's growing repertoire and triggers Behavior Tree context branches when invoked."""
        from harness.sdk import candidate

        raw_name = str(proposal.get("name") or "").strip()
        if not raw_name:
            return {"propose": "nothing", "why": "a skill/behavior needs a name"}
        name = _slug(raw_name)
        desc = str(proposal.get("description") or "").strip()
        body = str(proposal.get("body") or "").strip()
        code, test = str(proposal.get("code") or ""), str(proposal.get("test") or "")
        script_path_raw = str(proposal.get("script_path") or "").strip()
        test_path_raw = str(proposal.get("test_path") or "").strip()
        check_code = str(proposal.get("check_code") or "")
        check_path_raw = str(proposal.get("check_path") or "").strip()
        resolved_script: str | None = None
        if script_path_raw and not code.strip():
            try:
                src_path = self.life._resolve_readable_file(
                    chat, script_path_raw, verb="learn_skill", max_bytes=256 * 1024
                )
                code = src_path.read_text(encoding="utf-8")
                resolved_script = str(src_path)
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                return {"propose": "nothing", "why": f"cannot read script_path: {exc}"}
        if test_path_raw and not test.strip():
            try:
                t_path = self.life._resolve_readable_file(
                    chat, test_path_raw, verb="learn_skill", max_bytes=256 * 1024
                )
                test = t_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                return {"propose": "nothing", "why": f"cannot read test_path: {exc}"}
        if check_path_raw and not check_code.strip():
            try:
                c_path = self.life._resolve_readable_file(
                    chat, check_path_raw, verb="learn_skill", max_bytes=256 * 1024
                )
                check_code = c_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                return {"propose": "nothing", "why": f"cannot read check_path: {exc}"}
        try:
            cdl_raw = {k: proposal[k] for k in CDL_FRONTMATTER_KEYS if k in proposal and proposal[k] is not None}
            if check_code.strip() and "check" not in cdl_raw:
                cdl_raw["check"] = {"kind": "program", "script": "check.py"}
            cdl = validate_cdl_metadata(cdl_raw)
        except ValueError as error:
            return {"propose": "nothing", "why": str(error)}
        if check_code.strip():
            try:
                ast.parse(check_code)
            except SyntaxError as error:
                return {"propose": "nothing", "why": f"check_code does not parse: {error}"}
            ro_ok, ro_reason = check_read_only_python_source(check_code, filename="check.py")
            if not ro_ok:
                return {
                    "propose": "nothing",
                    "why": f"L4 read-only guard rejected check_code: {ro_reason}",
                    "l4_rejected": True,
                }
        has_code, has_test = bool(code.strip()), bool(test.strip())
        if has_code != has_test:
            return {
                "propose": "nothing",
                "why": "an executable skill needs both its program (`code`/`script_path`) and its stdlib `test`/`test_path`",
            }
        raw_supersedes = proposal.get("supersedes") or []
        supersedes = [_slug(s) for s in raw_supersedes if str(s or "").strip()] if isinstance(raw_supersedes, list) else []

        def _retire_superseded(new_name: str) -> list[str]:
            retired: list[str] = []
            for old_name in supersedes:
                if old_name and old_name != new_name:
                    try:
                        self.delete(old_name)
                        retired.append(old_name)
                    except Exception:
                        pass
            return retired

        def _write_check_script(folder: Path) -> None:
            if not check_code.strip():
                return
            chk = cdl.get("check") if isinstance(cdl.get("check"), dict) else {}
            script_name = chk.get("script") if chk.get("kind") == "program" else "check.py"
            if not _SAFE_CHECK_SCRIPT_RE.fullmatch(str(script_name or "")):
                script_name = "check.py"
            atomic_write(folder / script_name, check_code.strip() + "\n")

        if not has_code:
            if not desc and not body:
                return {"propose": "nothing", "why": "a behavior skill needs a description or body"}
            evidence = "proposed" if self.mode() == "review_first" else "provisional"
            folder = self.skills_root / name
            folder.mkdir(parents=True, exist_ok=True)
            atomic_write(folder / "SKILL.md", skill_md(name, desc or name, body or desc, **cdl))
            _write_check_script(folder)
            existing_origin = read(folder / "origin.json", {}, recover=True)
            save(folder / "origin.json", {
                **existing_origin,
                "chat": chat,
                "time": self.life.clock(),
                "source": "learned",
                "kind": "behavior",
                "evidence": evidence,
                "uses": int(existing_origin.get("uses") or 0),
                "last_used": existing_origin.get("last_used"),
            })
            retired = _retire_superseded(name)
            level = "behavior" if evidence == "provisional" else "proposed (waits for review)"
            self.life.chats.record(chat, "learned", kind="skill", name=name, evidence=level,
                                   note=(desc or body)[:200])
            return {
                "learned": name,
                "kind": "behavior",
                "evidence": evidence,
                **({"achieves": cdl["achieves"]} if cdl.get("achieves") else {}),
                **({"superseded": retired} if retired else {}),
            }
        try:
            item = candidate("skill", name, code, test, summary=desc[:300],
                             source="passive", origin="model")
        except ValueError as error:
            return {"propose": "nothing", "why": str(error)}
        gate = check_loader_gate(item)
        if not gate["ok"]:
            self._record_diagnostic("skill", name, gate["why"])
            self.life.chats.record(chat, "learned", kind="skill", name=name, evidence="failed loader gate",
                                   note=gate["why"][:300])
            return {"failed": name, "loader_gate": gate, "error": gate["why"], "why": gate["why"]}
        result = run_test(code, test, name=name)
        learner = self.learner()
        if not result["ok"]:
            self.life.chats.record(chat, "learned", kind="skill", name=name, evidence="failed own test",
                                   note=result["output"][-300:])
            return {"failed": name, "test": result}
        evidence = "proposed" if self.mode() == "review_first" else "provisional"
        proof = {
            "revision": item.revision().revision,
            "conditions": {"method": "own_test", "ok": True, "seconds": result["seconds"]},
        }
        learner.admit(item, evidence, proof=proof,
                      test_run={"ok": True, "method": "own_test", "output": result["output"][-500:]},
                      why="its own test passed", pending=evidence == "proposed")
        folder = self.skills_root / name
        folder.mkdir(parents=True, exist_ok=True)
        atomic_write(folder / "SKILL.md", skill_md(name, desc or name, body, **cdl))
        atomic_write(folder / "program.py", code.strip() + "\n")
        atomic_write(folder / "test.py", test.strip() + "\n")
        _write_check_script(folder)
        origin_meta = {"chat": chat, "time": self.life.clock(), "source": "learned", "kind": "program"}
        if resolved_script:
            origin_meta["script_path"] = resolved_script
        save(folder / "origin.json", origin_meta)
        retired = _retire_superseded(name)
        level = "own test passed" if evidence == "provisional" else "proposed (waits for review)"
        self.life.chats.record(chat, "learned", kind="skill", name=name, evidence=level,
                               note=desc[:200])
        bt_mount_suggestion = {
            "op": "add",
            "name": f"auto_{name}",
            "kind": "leaf",
            "parent": "paced_own",
            "when": {"event": "<event.kind>"},
            "do": {"skill": name},
            "about": (desc or f"run {name}")[:120],
        }
        return {
            "learned": name,
            "kind": "program",
            "evidence": evidence,
            "bt_mount_suggestion": bt_mount_suggestion,
            **({"achieves": cdl["achieves"]} if cdl.get("achieves") else {}),
            **({"script_path": resolved_script} if resolved_script else {}),
            **({"superseded": retired} if retired else {}),
        }

    # Outside skills.

    def install(self, source) -> dict:
        """Someone else's SKILL.md (a file, or a folder holding one): a skill with instructions and
        no program, at evidence proposed."""
        path = Path(source)
        text_path = path / "SKILL.md" if path.is_dir() else path
        parsed = parse_skill_md(text_path.read_text(encoding="utf-8"))
        name = _slug(parsed["name"])
        folder = self.skills_root / name
        if path.is_dir():
            shutil.copytree(path, folder, dirs_exist_ok=True)
        else:
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, folder / "SKILL.md")
        save(folder / "origin.json", {"source": "installed", "from": str(source), "time": self.life.clock(),
                                      "evidence": "proposed"})
        self.life.chats.record(MAIN, "learned", kind="skill", name=name, evidence="proposed",
                               note="installed from a SKILL.md")
        return {"installed": name, "evidence": "proposed"}

    def read_skill(self, name) -> str:
        folder = self.skills_root / _slug(name)
        if not (folder / "SKILL.md").exists():
            raise ValueError(f"no skill {name!r}")
        return (folder / "SKILL.md").read_text(encoding="utf-8")

    def skill_cdl(self, name: str) -> dict:
        """Return validated CDL metadata declared in `skills/<name>/SKILL.md` (empty dict if none)."""
        folder = self.skills_root / _slug(name)
        md_path = folder / "SKILL.md"
        if not md_path.exists():
            return {}
        try:
            parsed = parse_skill_md(md_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: parsed[k] for k in CDL_FRONTMATTER_KEYS if k in parsed}

    # What it learned.

    def skills(self) -> list:
        """Every skill: learned ones from the library (with evidence, uses, success) and
        installed SKILL.md ones, with where each came from."""
        rows = {}
        if self.mode() != "off":
            for entry in self.learner().entries():
                if entry["section"] != "skills":
                    continue
                name = entry["name"]
                if not entry.get("waiting") and not (self.identity.library / entry["file"]).exists():
                    continue  # archived (listed below) or removed
                origin = read(self.skills_root / name / "origin.json", {}, recover=True)
                has_program = (self.skills_root / name / "program.py").exists()
                has_skill_md = (self.skills_root / name / "SKILL.md").exists()
                instructions_only = (not has_program) and has_skill_md
                kind = "program" if has_program else (origin.get("kind") or ("behavior" if has_skill_md else "program"))
                cdl = self.skill_cdl(name) if has_skill_md else {}
                check_extra = {}
                if cdl.get("check") or entry.get("checked") or entry.get("check_disputed") or entry.get("pending"):
                    check_extra = {
                        "checked": int(entry.get("checked") or 0),
                        "achieved": int(entry.get("achieved") or 0),
                        "unachieved": int(entry.get("unachieved") or 0),
                        "check_disputed": int(entry.get("check_disputed") or 0),
                        "pending": int(entry.get("pending") or 0),
                        "achieve_rate": entry.get("achieve_rate"),
                        "check_needs_repair": bool(entry.get("check_needs_repair", False)),
                    }
                rows[name] = {"name": name, "description": entry.get("summary"), "evidence": _level(entry),
                              "uses": entry.get("uses", 0), "success_rate": entry.get("success_rate"),
                              "loaded": entry.get("loaded"), "waiting": entry.get("waiting"), "file": entry["file"],
                              "instructions_only": instructions_only, "kind": kind,
                              "source": origin or {"source": entry.get("origin")}, "archived": False,
                              **cdl, **check_extra}
        for folder in sorted(self.skills_root.iterdir()) if self.skills_root.is_dir() else ():
            if folder.name in rows or not (folder / "SKILL.md").exists():
                continue
            try:
                parsed = parse_skill_md((folder / "SKILL.md").read_text(encoding="utf-8"))
            except ValueError:
                continue
            origin = read(folder / "origin.json", {}, recover=True)
            has_program = (folder / "program.py").exists()
            cdl = {k: parsed[k] for k in CDL_FRONTMATTER_KEYS if k in parsed}
            check_extra = {}
            if cdl.get("check") or any(k in origin for k in ("checked", "achieved", "unachieved", "check_disputed", "pending")):
                check_extra = {
                    "checked": int(origin.get("checked") or 0),
                    "achieved": int(origin.get("achieved") or 0),
                    "unachieved": int(origin.get("unachieved") or 0),
                    "check_disputed": int(origin.get("check_disputed") or 0),
                    "pending": int(origin.get("pending") or 0),
                    "achieve_rate": origin.get("achieve_rate"),
                    "check_needs_repair": bool(origin.get("check_needs_repair", False)),
                }
            rows[folder.name] = {
                "name": folder.name,
                "description": parsed["description"],
                "evidence": origin.get("evidence", "proposed"),
                "uses": int(origin.get("uses") or 0),
                "success_rate": origin.get("rate"),
                **({"last_used": origin["last_used"]} if origin.get("last_used") is not None else {}),
                "loaded": self.mode() != "off",
                "instructions_only": not has_program,
                "kind": "program" if has_program else (origin.get("kind") or "behavior"),
                "source": origin,
                "archived": False,
                **cdl,
                **check_extra,
            }
        for path in sorted((self.identity.library / "archive" / "skills").glob("*.py")) \
                if (self.identity.library / "archive" / "skills").is_dir() else ():
            rows.setdefault(path.stem, {"name": path.stem, "evidence": "archived", "archived": True, "uses": 0,
                                        "source": read(self.skills_root / path.stem / "origin.json", {}, recover=True)})
        return sorted(rows.values(), key=lambda row: row["name"])

    def notes(self, chat, *, native_agent=False) -> str:
        """Names and descriptions of learned behaviors & skills, plus any custom Behavior Tree
        context subtrees so the agent always sees its own live context topology (never flies blind)."""
        if self.mode() == "off":
            return ""
        parts: list[str] = []
        rows = [row for row in self.skills() if not row.get("archived") and row.get("loaded", True)]
        if rows:
            runner = "life__run_skill(name=..., args=...)" if native_agent else "life.run_skill(name, args)"
            skill_lines = []
            for row in rows[:60]:
                ach = " ".join(str(row.get("achieves") or "").split())[:100]
                ach_bit = f" | achieves: {ach}" if ach else ""
                skill_lines.append(
                    f"- {row['name']}: {row.get('description') or ''} [{row.get('kind') or row['evidence']}{ach_bit}]"
                )
            if len(rows) > 60:
                skill_lines.append(
                    f"... (+{len(rows) - 60} more skills omitted from summary; inspect via life__state or workspace library)"
                )
            parts.append(
                f"Your learned behaviors & skills (invoke with {runner} before doing a matching task "
                f"so its Behavior Tree context branches activate automatically):\n"
                + "\n".join(skill_lines)
            )
        tree = getattr(self.life, "tree", None)
        if tree is not None and hasattr(tree, "behaviors_for_place"):
            try:
                place_id = (self.life.chats.meta(chat) or {}).get("place")
            except Exception:
                place_id = None
            if place_id:
                place_behaviors = [
                    b for b in tree.behaviors_for_place(str(place_id))
                    if any(r.get("name") == b for r in rows)
                ]
                if place_behaviors:
                    runner = "life__run_skill(name=...)" if native_agent else "life.run_skill(name)"
                    parts.append(
                        f"Active place-specific behaviors for {place_id}: {', '.join(place_behaviors)} "
                        f"— invoke {runner} before matching work."
                    )
        if tree is not None and hasattr(tree, "describe_custom_context"):
            custom_ctx = tree.describe_custom_context()
            if custom_ctx:
                parts.append(
                    "Your custom Behavior Tree context branches (extend or wrap existing subtrees with "
                    "Parallel/Selector instead of duplicating flat sibling leaves):\n"
                    + custom_ctx
                )
        return "\n\n".join(parts)

    def undo(self, name) -> dict:
        """Back to the previous version, or, with none, no longer loaded."""
        learner = self.learner()
        key = f"skills/{_slug(name)}.py"
        row = learner.index().get(key) or {}
        previous = [h for h in row.get("history") or [] if h.get("revision") and h.get("revision") != row.get("revision")]
        if previous:
            from harness.sdk import Revision

            item = Revision.read(learner.directory, previous[-1]["revision"])
            atomic_write(learner.directory / "skills" / f"{_slug(name)}.py", item.source)
            learner.grade(key, row.get("evidence", "provisional"), why="undone to the previous version")
            result = {"undone": name, "to": previous[-1]["revision"]}
        else:
            learner.remove(key, why="undone by the owner")
            shutil.rmtree(self.skills_root / _slug(name), ignore_errors=True)
            result = {"undone": name, "removed": True}
        self.life.chats.record(MAIN, "learned", kind="skill", name=name, evidence="undone")
        return result

    def diff(self, name) -> dict:
        """What changed in a skill: its versions, newest first, and the text of the last change."""
        import difflib

        learner = self.learner()
        key = f"skills/{_slug(name)}.py"
        row = learner.index().get(key) or {}
        revisions = [h["revision"] for h in row.get("history") or [] if h.get("revision")]
        current = (self.identity.library / key).read_text(encoding="utf-8") if (self.identity.library / key).exists() else ""
        previous = ""
        older = [r for r in revisions if r != row.get("revision")]
        if older:
            from harness.sdk import Revision

            previous = Revision.read(learner.directory, older[-1]).source
        text = "".join(difflib.unified_diff(previous.splitlines(True), current.splitlines(True),
                                            "previous", "current"))
        return {"name": name, "history": row.get("history") or [], "diff": text}

    def delete(self, name) -> dict:
        """Remove a skill for good (its folder too)."""
        from harness_agent.memory.state import rmtree_force

        slug = _slug(name)
        self.learner().remove(f"skills/{slug}.py", why="deleted by the owner")
        (self.identity.library / "archive" / "skills" / f"{slug}.py").unlink(missing_ok=True)
        (self.identity.library / "archive" / "tests" / f"{slug}.py").unlink(missing_ok=True)
        rmtree_force(self.skills_root / slug, ignore_errors=True)
        self.life.chats.record(MAIN, "learned", kind="skill", name=slug, evidence="deleted")
        return {"deleted": slug}

    def forget_skill(self, chat, name) -> dict:
        """Cleanly delete/retire a learned behavior or executable skill from disk and catalog,
        disabling any dangling enabled soft Behavior Tree leaves that invoke it."""
        from harness_agent.memory.state import rmtree_force

        raw_name = str(name or "").strip()
        if not raw_name:
            return {"error": "forget_skill requires the skill name"}
        slug = _slug(raw_name)
        if slug.startswith("builtin"):
            return {"error": "builtin lifecycle skills cannot be deleted"}
        skill_dir = self.skills_root / slug
        lib_file = self.identity.library / "skills" / f"{slug}.py"
        cand_file = self.identity.library / "candidates" / "skills" / f"{slug}.py"
        arch_file = self.identity.library / "archive" / "skills" / f"{slug}.py"
        exists = skill_dir.exists() or lib_file.exists() or cand_file.exists() or arch_file.exists()
        if not exists:
            return {"error": f"no skill {raw_name!r} found"}
        self.learner().remove(f"skills/{slug}.py", why="retired by agent")
        arch_file.unlink(missing_ok=True)
        (self.identity.library / "archive" / "tests" / f"{slug}.py").unlink(missing_ok=True)
        rmtree_force(skill_dir, ignore_errors=True)
        disabled_nodes: list[str] = []
        tree = getattr(self.life, "tree", None)
        if tree is not None:
            for node in list(tree.data.get("nodes") or ()):
                if not isinstance(node, dict) or not node.get("enabled", True):
                    continue
                if node.get("invariant") == "hard":
                    continue
                do = node.get("do")
                if isinstance(do, dict) and str(do.get("skill") or "") == slug:
                    try:
                        tree.enable(node["name"], False, authority="own")
                        disabled_nodes.append(str(node["name"]))
                    except Exception:
                        pass
        self.life.chats.record(chat or MAIN, "learned", kind="skill", name=slug, evidence="deleted")
        return {
            "ok": True,
            "removed": slug,
            **({"disabled_nodes": disabled_nodes} if disabled_nodes else {}),
        }

    def approve(self, name) -> dict:
        """With review_first: the owner lets a waiting skill take effect."""
        learner = self.learner()
        key = f"skills/{_slug(name)}.py"
        item = learner.candidate_from(key, pending=True) or learner.candidate_from(key)
        if item is None:
            raise ValueError(f"no skill {name!r} waits")
        proof = None
        if item.test:
            gate = check_loader_gate(item)
            if not gate["ok"]:
                return {"approved": False, "loader_gate": gate, "error": gate["why"], "why": gate["why"]}
            result = run_test(item.text, item.test, name=_slug(name))
            if not result["ok"]:
                return {"approved": False, "test": result}
            proof = {
                "revision": item.revision().revision,
                "conditions": {"method": "own_test", "ok": True, "seconds": result["seconds"]},
            }
        learner.admit(item, "provisional", proof=proof, why="the owner approved it and its own test passed",
                      test_run={"ok": True, "method": "own_test"} if item.test else None)
        return {"approved": name}

    @staticmethod
    def _update_origin_check_stats(origin: dict, check_status: str | None) -> None:
        achieved = max(0, int(origin.get("achieved") or 0))
        unachieved = max(0, int(origin.get("unachieved") or 0))
        disputed = max(0, int(origin.get("check_disputed") or 0))
        pending = max(0, int(origin.get("pending") or 0))
        already_satisfied = max(0, int(origin.get("already_satisfied") or 0))
        cstatus = str(check_status or "").strip().lower()
        if cstatus == "achieved":
            achieved += 1
        elif cstatus == "unachieved":
            unachieved += 1
        elif cstatus == "check_disputed":
            disputed += 1
        elif cstatus == "pending":
            pending += 1
        elif cstatus == "already_satisfied":
            already_satisfied += 1
        checked = achieved + unachieved
        rate_denom = checked + disputed
        origin["achieved"] = achieved
        origin["unachieved"] = unachieved
        origin["check_disputed"] = disputed
        origin["pending"] = pending
        if already_satisfied or "already_satisfied" in origin:
            origin["already_satisfied"] = already_satisfied
        origin["checked"] = checked
        origin["achieve_rate"] = round(achieved / rate_denom, 3) if rate_denom else None
        origin["check_needs_repair"] = bool(
            disputed >= 2 or (rate_denom > 0 and (disputed / rate_denom) > 0.25)
        )

    def record_skill_use(
        self,
        name: str,
        ok: bool,
        reason: str = "",
        seconds: float = 0.0,
        *,
        check_status: str | None = None,
        has_check: bool | None = None,
        commit_policy: str | None = None,
        allow_demote: bool = True,
    ) -> int:
        """Record a real runtime skill or behavior activation and check promotion."""
        if self.mode() in ("frozen", "off"):
            return 0
        slug = _slug(name)
        cdl = self.skill_cdl(slug)
        eff_has_check = bool(cdl.get("check")) if has_check is None else bool(has_check)
        eff_policy = str(commit_policy or cdl.get("commit_policy") or "soft").strip().lower()
        key = f"skills/{slug}.py"
        learner = self.learner()
        row = learner.index().get(key)
        if row:
            result_item = (
                (bool(ok), str(reason or ""), float(seconds or 0.0), check_status)
                if check_status is not None
                else (bool(ok), str(reason or ""), float(seconds or 0.0))
            )
            count = learner.record_uses(
                key,
                [result_item],
                revision=row.get("revision"),
                has_check=eff_has_check,
                commit_policy=eff_policy,
                allow_demote=allow_demote,
            )
            if ok and check_status not in ("unachieved", "pending", "already_satisfied"):
                self.promote()
            return count
        folder = self.skills_root / slug
        if (folder / "SKILL.md").exists():
            origin = read(folder / "origin.json", {}, recover=True)
            uses = int(origin.get("uses") or 0) + 1
            origin["uses"] = uses
            origin["ok"] = int(origin.get("ok") or 0) + (1 if ok else 0)
            origin["failed"] = int(origin.get("failed") or 0) + (0 if ok else 1)
            tot = origin["ok"] + origin["failed"]
            origin["rate"] = round(origin["ok"] / tot, 3) if tot else None
            origin["last_used"] = self.life.clock()
            if eff_has_check or check_status in ("achieved", "unachieved", "pending", "check_disputed", "already_satisfied"):
                self._update_origin_check_stats(origin, check_status)
                checked = int(origin.get("checked") or 0)
                arate = origin.get("achieve_rate")
                needs_repair = bool(origin.get("check_needs_repair", False))
                if (
                    check_status != "already_satisfied"
                    and checked >= 1
                    and not needs_repair
                    and arate is not None
                    and arate >= 0.8
                    and origin.get("evidence") in ("provisional", "proposed", "own_test")
                ):
                    origin["evidence"] = "effective"
            elif ok and origin.get("evidence") in ("provisional", "proposed", "own_test"):
                origin["evidence"] = "effective"
            save(folder / "origin.json", origin)
            return uses
        return 0

    def record_check_dispute(self, name: str, *, reason: str = "") -> dict:
        """Convert one `unachieved` check outcome into `check_disputed` for `name` (exempting
        the skill from demotion while tracking `check_needs_repair`)."""
        if self.mode() in ("frozen", "off"):
            return {"ok": False, "error": f"learning mode is {self.mode()}"}
        slug = _slug(name)
        key = f"skills/{slug}.py"
        learner = self.learner()
        idx = learner.index()
        if key in idx or f"candidates/{key}" in idx:
            return learner.record_check_dispute(key, reason=reason)
        folder = self.skills_root / slug
        if not (folder / "SKILL.md").exists():
            return {"ok": False, "error": f"no skill {name!r}"}
        origin = read(folder / "origin.json", {}, recover=True)
        if int(origin.get("unachieved") or 0) < 1:
            return {"ok": False, "error": f"no unachieved check outcome to dispute for {slug!r}"}
        origin["unachieved"] = max(0, int(origin.get("unachieved") or 0) - 1)
        self._update_origin_check_stats(origin, "check_disputed")
        if reason:
            origin["last_dispute_reason"] = str(reason)[:200]
        save(folder / "origin.json", origin)
        return {
            "ok": True,
            "skill": slug,
            "checked": origin["checked"],
            "achieved": origin["achieved"],
            "unachieved": origin["unachieved"],
            "check_disputed": origin["check_disputed"],
            "pending": origin["pending"],
            "achieve_rate": origin["achieve_rate"],
            "check_needs_repair": origin["check_needs_repair"],
        }

    def settle_pending_check(
        self,
        name: str,
        outcome: str,
        *,
        reason: str = "",
        commit_policy: str | None = None,
        allow_demote: bool = True,
    ) -> dict:
        """Settle one `pending` receipt check for `name` into `achieved` or `unachieved`
        (decrementing `pending`, updating `checked`/`achieve_rate`, promoting on achievement,
        or triggering auto-demotion on repeated `unachieved`)."""
        if self.mode() in ("frozen", "off"):
            return {"ok": False, "error": f"learning mode is {self.mode()}"}
        clean_outcome = str(outcome or "").strip().lower()
        if clean_outcome not in ("achieved", "unachieved"):
            return {"ok": False, "error": f"invalid pending check outcome {outcome!r}"}
        slug = _slug(name)
        cdl = self.skill_cdl(slug)
        eff_policy = str(commit_policy or cdl.get("commit_policy") or "soft").strip().lower()
        key = f"skills/{slug}.py"
        learner = self.learner()
        idx = learner.index()
        if key in idx or f"candidates/{key}" in idx:
            res = learner.settle_pending_check(
                key,
                clean_outcome,
                reason=reason,
                commit_policy=eff_policy,
                allow_demote=allow_demote,
            )
            if res.get("ok") and clean_outcome == "achieved":
                self.promote()
            return res
        folder = self.skills_root / slug
        if not (folder / "SKILL.md").exists():
            return {"ok": False, "error": f"no skill {name!r}"}
        origin = read(folder / "origin.json", {}, recover=True)
        origin["pending"] = max(0, int(origin.get("pending") or 0) - 1)
        self._update_origin_check_stats(origin, clean_outcome)
        if reason:
            origin["last_check_reason"] = str(reason)[:200]
        if clean_outcome == "achieved":
            checked = int(origin.get("checked") or 0)
            arate = origin.get("achieve_rate")
            needs_repair = bool(origin.get("check_needs_repair", False))
            if (
                checked >= 1
                and not needs_repair
                and arate is not None
                and arate >= 0.8
                and origin.get("evidence") in ("provisional", "proposed", "own_test")
            ):
                origin["evidence"] = "effective"
        save(folder / "origin.json", origin)
        return {
            "ok": True,
            "skill": slug,
            "outcome": clean_outcome,
            "checked": origin["checked"],
            "achieved": origin["achieved"],
            "unachieved": origin["unachieved"],
            "check_disputed": origin["check_disputed"],
            "pending": origin["pending"],
            "achieve_rate": origin["achieve_rate"],
            "check_needs_repair": origin["check_needs_repair"],
            "demoted": False,
        }

    def find_skills_achieving(
        self,
        goal: str,
        *,
        exclude: str | None = None,
        promoted_only: bool = True,
        executable_only: bool = True,
    ) -> list[dict]:
        """Find active skills whose declared `achieves` matches `goal`
        (canonical predicate or normalized string match), ranked by verified achieve/success rate.
        When `executable_only=True` (default, used by 0-LLM hybrid hole auto-fill), only executable
        program or hybrid `steps` skills are included; when `executable_only=False`, declarative
        instructions-only skills are also included."""
        excl = _slug(exclude) if exclude else ""
        matches: list[dict] = []
        for row in self.skills():
            sname = str(row.get("name") or "")
            if not sname or sname == excl or row.get("archived") or row.get("waiting"):
                continue
            if promoted_only and row.get("evidence") not in ("effective", "validated"):
                continue
            if executable_only:
                has_exec = (not row.get("instructions_only")) or bool(row.get("steps"))
                if not has_exec:
                    continue
            if not cdl_goal_matches(row.get("achieves"), goal, params=row.get("params")):
                continue
            matches.append(row)

        def _rank(r: dict) -> tuple[float, int, str]:
            rate = r.get("achieve_rate")
            if rate is None:
                rate = r.get("success_rate")
            return (-(float(rate) if rate is not None else 0.0), -int(r.get("uses") or 0), str(r.get("name") or ""))

        matches.sort(key=_rank)
        return matches

    def restore(self, name) -> dict:
        archive = self.identity.library / "archive"
        for section in ("skills", "tests"):
            source = archive / section / f"{_slug(name)}.py"
            if source.exists():
                (self.identity.library / section).mkdir(exist_ok=True)
                shutil.move(str(source), str(self.identity.library / section / source.name))
        return {"restored": name}

    # Dreaming.

    def promote(self) -> list:
        """Promote objectively self-tested skills once verified in real execution (Axiom F7:
        zero artificial multi-trial waiting gates; failures auto-demote).
        Skills declaring a CDL `check` promote strictly on `checked >= 1 and achieve_rate >= 0.8`."""
        learner = self.learner()
        promoted = []
        for entry in learner.entries():
            if entry["section"] != "skills" or entry["evidence"] not in ("provisional", "replayed"):
                continue
            cdl = self.skill_cdl(entry["name"])
            if cdl.get("check"):
                checked = int(entry.get("checked") or 0)
                arate = entry.get("achieve_rate")
                needs_repair = bool(entry.get("check_needs_repair", False))
                if checked >= 1 and not needs_repair and arate is not None and arate >= 0.8:
                    learner.grade(entry["file"], "validated", why=f"{checked} checked uses, {arate:.0%} achieved")
                    promoted.append(entry["name"])
                    self.life.chats.record(MAIN, "learned", kind="skill", name=entry["name"], evidence="effective",
                                           note=f"{checked} checked uses, {arate:.0%} achieved")
                continue
            uses, rate = entry.get("uses") or 0, entry.get("success_rate")
            if uses >= 1 and rate is not None and rate >= 0.8:
                learner.grade(entry["file"], "validated", why=f"{uses} uses, {rate:.0%} done")
                promoted.append(entry["name"])
                self.life.chats.record(MAIN, "learned", kind="skill", name=entry["name"], evidence="effective",
                                       note=f"{uses} uses, {rate:.0%} done")
        return promoted

    def archive(self, now) -> list:
        """Skills are never silently auto-archived by calendar age (Invariant 8: zero fixed-duration
        expiration priors). Archival occurs only via explicit owner/agent decision."""
        return []

    def merge(self) -> list:
        """Skills with the same program: the later ones go."""
        seen, gone = {}, []
        learner = self.learner()
        for path in sorted((self.identity.library / "skills").glob("*.py"), key=lambda p: p.stat().st_mtime):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest in seen:
                learner.remove(f"skills/{path.name}", why=f"the same as {seen[digest]}")
                gone.append(path.stem)
            else:
                seen[digest] = path.stem
        return gone

    def consolidate_memory(self, now) -> dict:
        """Nightly memory hygiene inside T_0's builtin.dream:
        1) 0-LLM deterministic dedup (identical text within same scope/place/chat);
        2) Bounded 1-call LLM consolidation covering private/project/chat + cold scoped entries,
           returning a structured change receipt (`merged`, `moved`, `archived`, `summary`)."""
        from harness_agent.memory.state import ENTRY_CHARS, HOT_MEMORY_CHARS

        merged: list[str] = []
        moved: list[dict] = []
        archived: list[str] = []
        extracted: list[str] = []
        receipt_merged: list[dict] = []
        receipt_archived: list[dict] = []

        def _build_receipt() -> dict:
            parts = []
            if receipt_merged:
                parts.append(f"merged {len(receipt_merged)}")
            if moved:
                parts.append(f"moved {len(moved)}")
            if receipt_archived:
                parts.append(f"archived {len(receipt_archived)}")
            return {
                "merged": receipt_merged,
                "moved": moved,
                "archived": receipt_archived,
                "summary": ", ".join(parts) if parts else "no changes",
            }

        if not hasattr(self.identity, "_all_entries") or not hasattr(self.identity, "archive_memory"):
            return {"merged": merged, "moved": moved, "archived": archived, "extracted": extracted, "receipt": _build_receipt()}

        # 1a. Exact-text duplicate dedup within same (scope, place, chat): keep newest, archive older.
        active = self.identity._all_entries(archived=False)
        seen_body: dict[tuple[str, str, str], dict] = {}
        for row in sorted(active, key=lambda r: float(r.get("updated") or 0), reverse=True):
            norm_text = " ".join(str(row.get("text") or "").split()).casefold()
            bucket = (row.get("scope", "private"), str(row.get("place") or row.get("chat") or ""), norm_text)
            if not norm_text:
                continue
            if bucket in seen_body:
                reason = f"duplicate of {seen_body[bucket]['key']}"
                try:
                    self.identity.archive_memory(file=row["file"], expected=self.identity.memory()["revision"],
                                                 reason=reason)
                    archived.append(row["key"])
                    receipt_archived.append({"key": row["key"], "scope": row.get("scope", "private"), "reason": reason})
                except ValueError:
                    pass
            else:
                seen_body[bucket] = row

        # 1b. No calendar-age auto-archival (Invariant 8: never silently discard memories by fixed days).

        # 2. Bounded LLM consolidation covering private, project, AND chat scopes.
        from harness_agent.memory.state import compute_hot_view_pressure_detail

        active = self.identity._all_entries(archived=False)
        hot_active = [r for r in active if r.get("scope", "private") in ("private", "project", "chat")]
        hot_chars = sum(len(r["key"]) + len(r.get("text") or "") for r in hot_active)
        has_long_hot = any(len(r.get("text") or "") >= 500 for r in hot_active)
        store_stats = self._memory_store_stats()
        _, hot_ratio_now, _ = self._memory_pressure(0.0)
        hot_worst_view = compute_hot_view_pressure_detail(active)["worst_view"]
        hot_pressure = hot_ratio_now >= 0.75
        if (
            self.mode() in ("on", "review_first", "replay_always")
            and self.life.proactive_allows("learn")
            and not self._uses_acp_backend()
            and (
                len(hot_active) >= MEMORY_CONSOLIDATE_MIN_COUNT
                or hot_chars > HOT_MEMORY_CHARS
                or has_long_hot
                or (hot_pressure and bool(hot_active))
            )
        ):
            use_of = self._memory_use_lookup()
            payload = [
                {
                    "key": r["key"],
                    "scope": r.get("scope", "private"),
                    **({"place": r["place"]} if r.get("place") else {}),
                    **({"chat": r["chat"]} if r.get("chat") else {}),
                    "chars": len(r.get("text") or ""),
                    "updated": r.get("updated"),
                    **use_of(r["key"], r.get("scope", "private"), r),
                    "text": r.get("text") or "",
                }
                for r in hot_active
            ]
            if len(payload) >= 2 or has_long_hot or (hot_pressure and len(payload) >= 1):
                try:
                    vocab = self.life.compiler.live_vocabulary() if hasattr(self.life, "compiler") else {}
                    req = {
                        "entries": payload,
                        "you_know": {
                            "places": vocab.get("places") or [],
                            "skills": vocab.get("skills") or [row["name"] for row in self.skills()],
                            "tree": self.life.tree.describe(),
                            "memory_store": store_stats,
                            "hot_worst_view": hot_worst_view,
                        },
                    }
                    plan = self._ask(MEMORY_CONSOLIDATE, json.dumps(req, ensure_ascii=False)[-48000:], MAIN)
                except Exception:
                    plan = {}
                if isinstance(plan, dict):
                    # 2a. Archive obsolete entries FIRST so full stores immediately free capacity.
                    for item in (plan.get("archive") or [])[:12]:
                        if not isinstance(item, dict):
                            continue
                        akey = str(item.get("key") or "").strip()
                        raw_sc = str(item.get("scope") or "private").strip().lower()
                        sc = "private" if raw_sc == "global" else raw_sc
                        pl = item.get("place") if sc == "project" else None
                        ch = item.get("chat") if sc == "chat" else None
                        if (
                            not akey
                            or sc not in ("private", "project", "chat")
                            or (sc == "project" and not pl)
                            or (sc == "chat" and not ch)
                        ):
                            continue
                        reason = str(item.get("reason") or "superseded")[:120]
                        try:
                            self.identity.archive_memory(akey, expected=self.identity.memory()["revision"],
                                                         scope=sc, place=pl, chat=ch, reason=reason)
                            archived.append(akey)
                            receipt_archived.append({"key": akey, "scope": sc, "reason": reason})
                        except ValueError:
                            pass

                    # 2b. Merge duplicates (capacity-safe: on MemoryFullError, archive sources first,
                    #     retry `into`, and restore archived sources if `into` still overflows).
                    for item in (plan.get("merge") or [])[:8]:
                        if not isinstance(item, dict):
                            continue
                        into = str(item.get("into") or "").strip()[:160]
                        text = str(item.get("text") or "").strip()[:ENTRY_CHARS]
                        raw_sc = str(item.get("scope") or "private").strip().lower()
                        sc = "private" if raw_sc == "global" else raw_sc
                        pl = item.get("place") if sc == "project" else None
                        ch = item.get("chat") if sc == "chat" else None
                        sources = [str(k).strip() for k in (item.get("from") or []) if str(k).strip() and str(k).strip() != into]
                        if (
                            not into
                            or not text
                            or not sources
                            or sc not in ("private", "project", "chat")
                            or (sc == "project" and not pl)
                            or (sc == "chat" and not ch)
                        ):
                            continue
                        try:
                            self.identity.remember(into, text, source="dream", expected=self.identity.memory()["revision"],
                                                   scope=sc, place=pl, chat=ch)
                            merged_from: list[str] = []
                            for src_key in sources:
                                try:
                                    self.identity.archive_memory(src_key, expected=self.identity.memory()["revision"],
                                                                 scope=sc, place=pl, chat=ch, reason=f"merged into {into}")
                                    merged_from.append(src_key)
                                except ValueError:
                                    pass
                            merged.append(into)
                            receipt_merged.append({"into": into, "from": merged_from, "scope": sc})
                        except MemoryFullError:
                            pre_archived: list[tuple[str, str]] = []
                            for src_key in sources:
                                entry = self.identity.memory_entry(src_key, scope=sc, place=pl, chat=ch)
                                if entry is None or not entry.get("file"):
                                    continue
                                try:
                                    self.identity.archive_memory(
                                        file=entry["file"],
                                        expected=self.identity.memory()["revision"],
                                        reason=f"merged into {into}",
                                    )
                                    pre_archived.append((src_key, entry["file"]))
                                except ValueError:
                                    pass
                            if not pre_archived:
                                continue
                            try:
                                self.identity.remember(into, text, source="dream", expected=self.identity.memory()["revision"],
                                                       scope=sc, place=pl, chat=ch)
                                merged.append(into)
                                receipt_merged.append({"into": into, "from": [k for k, _ in pre_archived], "scope": sc})
                            except ValueError:
                                for _, fname in reversed(pre_archived):
                                    try:
                                        self.identity.restore_memory(file=fname, expected=self.identity.memory()["revision"])
                                    except ValueError:
                                        pass
                        except ValueError:
                            pass

                    # 2c. Extract mixed hot entries into declarative fact + scoped memories + BT nodes
                    #     (capacity-safe: pre-archive `from_key` on MemoryFullError with full LIFO rollback).
                    for item in (plan.get("extract_context") or [])[:6]:
                        if not isinstance(item, dict):
                            continue
                        from_key = str(item.get("from_key") or "").strip()[:160]
                        raw_sc = str(item.get("scope") or "private").strip().lower()
                        sc = "private" if raw_sc == "global" else raw_sc
                        pl = item.get("place") if sc == "project" else None
                        ch = item.get("chat") if sc == "chat" else None
                        fact_key = str(item.get("fact_key") or from_key).strip()[:160]
                        fact_text = str(item.get("fact_text") or "").strip()[:ENTRY_CHARS]
                        scoped_items = [s for s in (item.get("scoped_memories") or []) if isinstance(s, dict) and s.get("key") and s.get("text")]
                        tree_nodes = [n for n in (item.get("tree_nodes") or []) if isinstance(n, dict) and n.get("name")]
                        if (
                            not from_key
                            or sc not in ("private", "project", "chat")
                            or (sc == "project" and not pl)
                            or (sc == "chat" and not ch)
                            or not tree_nodes
                        ):
                            continue
                        if isinstance(item.get("skill"), dict) and item["skill"].get("name"):
                            try:
                                self.learn_skill(MAIN, item["skill"])
                            except Exception:
                                pass
                        from_entry = self.identity.memory_entry(from_key, scope=sc, place=pl, chat=ch)
                        before_scoped = {
                            str(sm["key"]).strip()[:160]: self.identity.memory_entry(str(sm["key"]).strip()[:160], scope="scoped")
                            for sm in scoped_items[:8]
                        }
                        written_scoped: list[str] = []
                        pre_archived_from: str | None = None
                        scoped_failed = False

                        def _rollback_extract() -> None:
                            for sk in reversed(written_scoped):
                                try:
                                    self.identity.restore_memory_entry(sk, before_scoped.get(sk), scope="scoped")
                                except Exception:
                                    pass
                            written_scoped.clear()
                            if pre_archived_from:
                                try:
                                    self.identity.restore_memory(file=pre_archived_from, expected=self.identity.memory()["revision"])
                                except ValueError:
                                    pass

                        for sm in scoped_items[:8]:
                            skey = str(sm["key"]).strip()[:160]
                            stext = str(sm["text"]).strip()[:ENTRY_CHARS]
                            try:
                                self.identity.remember(
                                    skey,
                                    stext,
                                    source="dream",
                                    expected=self.identity.memory()["revision"],
                                    scope="scoped",
                                )
                                written_scoped.append(skey)
                            except MemoryFullError:
                                if pre_archived_from is None and from_entry is not None and from_entry.get("file"):
                                    try:
                                        self.identity.archive_memory(
                                            file=from_entry["file"],
                                            expected=self.identity.memory()["revision"],
                                            reason="split into declarative fact + Behavior Tree context",
                                        )
                                        pre_archived_from = from_entry["file"]
                                    except ValueError:
                                        scoped_failed = True
                                        break
                                    try:
                                        self.identity.remember(
                                            skey,
                                            stext,
                                            source="dream",
                                            expected=self.identity.memory()["revision"],
                                            scope="scoped",
                                        )
                                        written_scoped.append(skey)
                                    except ValueError:
                                        scoped_failed = True
                                        break
                                else:
                                    scoped_failed = True
                                    break
                            except ValueError:
                                pass
                        if scoped_failed:
                            _rollback_extract()
                            continue
                        admitted_nodes: list[str] = []
                        for node_spec in tree_nodes[:8]:
                            res = self.take(MAIN, {"propose": "tree_evolve", **node_spec}, place=pl, private=True)
                            if res.get("learned") or res.get("evolved"):
                                admitted_nodes.append(str(node_spec.get("name") or ""))
                        if not admitted_nodes:
                            if pre_archived_from is not None or written_scoped:
                                _rollback_extract()
                            continue
                        if fact_key and fact_text:
                            try:
                                self.identity.remember(
                                    fact_key,
                                    fact_text,
                                    source="dream",
                                    expected=self.identity.memory()["revision"],
                                    scope=sc,
                                    place=pl,
                                    chat=ch,
                                )
                            except MemoryFullError:
                                if (
                                    pre_archived_from is None
                                    and fact_key != from_key
                                    and from_entry is not None
                                    and from_entry.get("file")
                                ):
                                    try:
                                        self.identity.archive_memory(
                                            file=from_entry["file"],
                                            expected=self.identity.memory()["revision"],
                                            reason="split into declarative fact + Behavior Tree context",
                                        )
                                        pre_archived_from = from_entry["file"]
                                        self.identity.remember(
                                            fact_key,
                                            fact_text,
                                            source="dream",
                                            expected=self.identity.memory()["revision"],
                                            scope=sc,
                                            place=pl,
                                            chat=ch,
                                        )
                                    except ValueError:
                                        pass
                            except ValueError:
                                pass
                        if fact_key != from_key and pre_archived_from is None:
                            try:
                                self.identity.archive_memory(
                                    from_key,
                                    expected=self.identity.memory()["revision"],
                                    scope=sc,
                                    place=pl,
                                    chat=ch,
                                    reason="split into declarative fact + Behavior Tree context",
                                )
                            except ValueError:
                                pass
                        extracted.append(from_key)
                        moved.append({
                            "from": from_key,
                            "to_scoped": written_scoped,
                            "nodes": admitted_nodes,
                            "scope": sc,
                        })
        return {
            "merged": merged,
            "moved": moved,
            "archived": archived,
            "extracted": extracted,
            "receipt": _build_receipt(),
        }

    def consolidate_topology(self, now) -> dict:
        """Refactor flat sibling `inject` leaves, overlapping narrow behaviors, and mixed `scoped`
        memories into clean nested Standard BT subtrees (`Parallel[collect]` + `Selector`) via
        one atomic `tree_evolve(op='batch')` commit. Zero domain priors."""
        empty = {"refactored": False, "skills": [], "skills_retired": [], "scoped_updated": [], "scoped_archived": [], "tree_ops": []}
        if self.mode() not in ("on", "review_first", "replay_always") or not self.life.proactive_allows("learn"):
            return empty
        if self._uses_acp_backend():
            return empty
        all_skills = self.skills()
        skills_map = {s["name"]: s for s in all_skills}
        has_context_of = hasattr(self.life.tree, "context_of")
        behaviors = [
            {
                "name": s["name"],
                "description": s.get("description") or "",
                "kind": s.get("kind") or ("behavior" if s.get("instructions_only") else "program"),
                "uses": int(s.get("uses") or 0),
                "context_nodes": len(self.life.tree.context_of(s["name"])) if has_context_of else 0,
                **({"achieves": str(s["achieves"]).strip()[:120]} if s.get("achieves") else {}),
                **({"check_needs_repair": True} if s.get("check_needs_repair") else {}),
            }
            for s in all_skills
            if not s.get("archived") and s.get("loaded", True)
        ]
        use_of = self._memory_use_lookup()
        mount_index = self.life.tree.memory_mount_index() if hasattr(self.life.tree, "memory_mount_index") else {}
        scoped_raw = (
            [
                {
                    "key": r["key"],
                    "chars": len(r.get("text") or ""),
                    "why_loaded": prov["why_loaded"],
                    "mounted_by": len(prov["mounted_by"]),
                    **use_of(r["key"], "scoped", r),
                    "text": r.get("text") or "",
                }
                for r in self.identity._all_entries(archived=False)
                if r.get("scope") == "scoped"
                for prov in (classify_memory_provenance(r, mount_index),)
            ]
            if hasattr(self.identity, "_all_entries")
            else []
        )
        scoped = (
            least_recently_used_first([s for s in scoped_raw if s["why_loaded"] == "unmounted_scoped"])
            + least_recently_used_first([s for s in scoped_raw if s["why_loaded"] != "unmounted_scoped"])
        )
        custom_tree = self.life.tree.describe_custom_context() if hasattr(self.life.tree, "describe_custom_context") else ""
        custom_lines = [ln for ln in custom_tree.splitlines() if ln.strip()]
        recent_traces = self.life.compiler.trace.read() if hasattr(self.life, "compiler") else []
        topo_audit = (
            self.life.tree.topology_audit(recent_traces=recent_traces, skills=skills_map)
            if hasattr(self.life.tree, "topology_audit")
            else {}
        )
        has_topo_findings = bool(topo_audit.get("has_findings"))
        has_near_limit_scoped = any(int(s.get("chars") or 0) >= NEAR_LIMIT_SCOPED_CHARS for s in scoped)
        store_stats = self._memory_store_stats()
        store_pressure = store_stats["ratio"] >= DREAM_STORE_MEMORY_RATIO
        if (
            len(behaviors) < 2
            and len(custom_lines) < 2
            and len(scoped) < 2
            and not has_near_limit_scoped
            and not (store_pressure and scoped)
            and not has_topo_findings
        ):
            return empty
        places = [
            {"id": p.id, "kind": p.kind, "title": p.row.get("title") or p.id}
            for p in self.life.places.values()
        ]
        if len(scoped) > 30:
            scoped_payload = [
                (
                    s
                    if idx < 30 or int(s.get("chars") or 0) >= NEAR_LIMIT_SCOPED_CHARS
                    else {**s, "text": " ".join(str(s.get("text") or "").split())[:400]}
                )
                for idx, s in enumerate(scoped[:60])
            ]
        else:
            scoped_payload = scoped
        payload = {
            "places": places,
            "behaviors": behaviors[:30],
            "scoped_memories": scoped_payload,
            "custom_tree": custom_tree,
            "topology_audit": topo_audit,
            "memory_store": store_stats,
        }
        try:
            plan = self._ask(TOPOLOGY_CONSOLIDATE, json.dumps(payload, ensure_ascii=False)[-48000:], MAIN)
        except Exception:
            return empty
        if not isinstance(plan, dict) or plan.get("noop"):
            return empty
        tree_ops = [op for op in (plan.get("tree_ops") or []) if isinstance(op, dict)]
        skill_specs = [s for s in (plan.get("skills") or []) if isinstance(s, dict) and s.get("name")]
        scoped_specs = [m for m in (plan.get("scoped_memories") or []) if isinstance(m, dict) and m.get("key") and m.get("text")]
        archive_scoped = [str(k).strip() for k in (plan.get("archive_scoped") or []) if str(k or "").strip()]
        retire_skills = [str(s).strip() for s in (plan.get("retire_skills") or []) if str(s or "").strip()]
        if not tree_ops and not skill_specs and not scoped_specs and not archive_scoped and not retire_skills:
            return empty

        learned_skills: list[str] = []
        retired_skills: list[str] = []
        updated_scoped: list[str] = []
        archived_scoped: list[str] = []
        applied_ops: list[str] = []

        # 1. Admit generalized behaviors first (retiring superseded narrow behaviors).
        for spec in skill_specs[:6]:
            try:
                res = self.learn_skill(MAIN, spec)
                if res.get("learned"):
                    learned_skills.append(str(res["learned"]))
            except Exception:
                pass

        # 2. Write split/factored `scoped` memories BEFORE tree ops reference them.
        #    Capacity-safe: if writing hits MemoryFullError and `archive_scoped` has entries not
        #    being updated in place, pre-archive them first and roll back (LIFO) on overflow or tree failure.
        planned_update_keys = {str(sm["key"]).strip()[:160] for sm in scoped_specs[:12]}
        before_scoped = {
            k: self.identity.memory_entry(k, scope="scoped")
            for k in planned_update_keys
        } if hasattr(self.identity, "memory_entry") else {}
        archive_candidates = [k for k in archive_scoped[:12] if k not in planned_update_keys]
        pre_archived: list[tuple[str, str]] = []
        scoped_overflow = False

        def _rollback_topology_memory() -> None:
            for k in reversed(updated_scoped):
                try:
                    self.identity.restore_memory_entry(k, before_scoped.get(k), scope="scoped")
                except Exception:
                    pass
            updated_scoped.clear()
            for _, fname in reversed(pre_archived):
                try:
                    self.identity.restore_memory(file=fname, expected=self.identity.memory()["revision"])
                except ValueError:
                    pass
            pre_archived.clear()

        for sm in scoped_specs[:12]:
            key = str(sm["key"]).strip()[:160]
            text = str(sm["text"]).strip()[:1200]
            try:
                self.identity.remember(
                    key,
                    text,
                    source="dream",
                    expected=self.identity.memory()["revision"],
                    scope="scoped",
                )
                updated_scoped.append(key)
            except MemoryFullError:
                if not pre_archived and archive_candidates and hasattr(self.identity, "memory_entry"):
                    for akey in archive_candidates:
                        entry = self.identity.memory_entry(akey, scope="scoped")
                        if entry is None or not entry.get("file"):
                            continue
                        try:
                            self.identity.archive_memory(
                                file=entry["file"],
                                expected=self.identity.memory()["revision"],
                                reason="refactored into factored scoped memories + nested BT subtree",
                            )
                            pre_archived.append((akey, entry["file"]))
                        except ValueError:
                            pass
                    if pre_archived:
                        try:
                            self.identity.remember(
                                key,
                                text,
                                source="dream",
                                expected=self.identity.memory()["revision"],
                                scope="scoped",
                            )
                            updated_scoped.append(key)
                            continue
                        except ValueError:
                            pass
                scoped_overflow = True
                break
            except ValueError:
                pass

        # 3. Atomically refactor the Behavior Tree in one Git commit.
        tree_ok = not scoped_overflow
        if scoped_overflow:
            _rollback_topology_memory()
            self._record_diagnostic("topology_consolidate", "scoped_memories", "MemoryFullError: rolled back split")
        elif tree_ops:
            skills_map = {r["name"]: r for r in self.skills()}
            places_map = {pid: {"kind": p.kind} for pid, p in self.life.places.items()}
            try:
                batch_res = self.life.tree.evolve(
                    authority="own",
                    op="batch",
                    ops=tree_ops,
                    skills=skills_map,
                    places=places_map,
                    origin={"chat": MAIN, "time": now, "by": "agent", "source": "dream_topology"},
                )
                applied_ops = list(batch_res.get("applied") or ())
            except (ValueError, TypeError) as error:
                tree_ok = False
                self._record_diagnostic("topology_consolidate", "batch", str(error))
                _rollback_topology_memory()

        # 4. Archive superseded/obsolete scoped memories and retire narrow obsolete skills
        #    only if tree refactoring succeeded cleanly.
        if tree_ok:
            keep_keys = set(updated_scoped)
            archived_scoped.extend(k for k, _ in pre_archived)
            already_archived = set(archived_scoped)
            for akey in archive_scoped[:12]:
                if akey in keep_keys or akey in already_archived:
                    continue
                try:
                    self.identity.archive_memory(
                        akey,
                        expected=self.identity.memory()["revision"],
                        scope="scoped",
                        reason="refactored into factored scoped memories + nested BT subtree",
                    )
                    archived_scoped.append(akey)
                    already_archived.add(akey)
                except ValueError:
                    pass
            # 4b. Retire narrow/obsolete learned skills (skip builtin* and newly admitted skills).
            keep_skills = {str(n) for n in learned_skills} | {_slug(n) for n in learned_skills}
            already_retired: set[str] = set()
            for sname in retire_skills[:12]:
                slug = _slug(sname)
                if (
                    sname.lower().startswith("builtin")
                    or slug.startswith("builtin")
                    or sname in keep_skills
                    or slug in keep_skills
                    or slug in already_retired
                ):
                    continue
                try:
                    res = self.forget_skill(MAIN, sname)
                    if isinstance(res, dict) and res.get("ok"):
                        retired_skills.append(str(res.get("removed") or slug))
                        already_retired.add(slug)
                except Exception:
                    pass

        return {
            "refactored": bool(learned_skills or retired_skills or updated_scoped or applied_ops or archived_scoped),
            "skills": learned_skills,
            "skills_retired": retired_skills,
            "scoped_updated": updated_scoped,
            "scoped_archived": archived_scoped,
            "tree_ops": applied_ops,
        }

    def dream(self) -> dict:
        if self.mode() in ("frozen", "off"):
            return {"frozen": True, "merged": [], "archived": [], "promoted": [],
                    "tree_audit": {"promoted": [], "demoted": []}, "memory": {"merged": [], "archived": []},
                    "topology": {"refactored": False, "skills": [], "skills_retired": [], "scoped_updated": [], "scoped_archived": [], "tree_ops": []}}
        now = self.life.clock()
        pending_reconciled = (
            self.life.reconcile_pending_checks(now=now)
            if hasattr(self.life, "reconcile_pending_checks")
            else {"settled": [], "expired": [], "pending_count": 0}
        )
        merged = self.merge()
        archived = self.archive(now)
        promoted = self.promote()
        compiled = self.life.compiler.distill() if hasattr(self.life, "compiler") else {"compiled": [], "rejected": []}
        proposal_result = None
        acp_dream_scheduled = False
        # Phase 1: Distill genuinely missing repeated manual work BEFORE memory & topology consolidation
        # so new items are seen by consolidation and daily REVIEW can never clobber consolidated topology.
        if self.mode() in ("on", "review_first", "replay_always") and self.life.proactive_allows("learn"):
            turns = [r for r in self.life.calendar.happened(now - 86400, now) if r.get("kind") == "turn"]
            if not self._uses_acp_backend() and len(turns) >= 2:
                vocab = self.life.compiler.live_vocabulary() if hasattr(self.life, "compiler") else {}
                wake_summary = (
                    self.life.compiler.recent_wake_summary(limit=15)
                    if hasattr(self.life, "compiler")
                    else {
                        "recent_wakes": [], "repeat_patterns": [],
                        "silent_noop_count": 0, "error_count": 0, "error_patterns": [],
                        "longest_silent_streak": 0, "longest_error_streak": 0,
                    }
                )
                mem_known, scoped_known = self._known_memories(private=True)
                dream_ledger = (
                    self.life.tree_memory_ledger(chat=MAIN, now=now)
                    if hasattr(self.life, "tree_memory_ledger")
                    else None
                )
                content = json.dumps({
                    "what_happened": turns[-60:],
                    "you_know": {
                        **vocab,
                        "skills": vocab.get("skills") or [row["name"] for row in self.skills()],
                        "tree": self.life.tree.describe(),
                        "custom_tree": (
                            self.life.tree.describe_custom_context()
                            if hasattr(self.life.tree, "describe_custom_context")
                            else ""
                        ),
                        "memory": mem_known,
                        "memory_store": self._memory_store_stats(),
                        "scoped_memories": scoped_known,
                        **({"tree_memory_ledger": dream_ledger} if dream_ledger is not None else {}),
                        "recent_wakes": wake_summary["recent_wakes"],
                        "repeat_patterns": wake_summary["repeat_patterns"],
                        "silent_noop_count": wake_summary["silent_noop_count"],
                        "error_count": wake_summary["error_count"],
                        "error_patterns": wake_summary["error_patterns"],
                        "longest_silent_streak": wake_summary["longest_silent_streak"],
                        "longest_error_streak": wake_summary["longest_error_streak"],
                    },
                }, ensure_ascii=False)
                proposal = self._ask(
                    REVIEW
                    + "\nLook for something genuinely missing that you did by hand several times today. "
                    + "Do not recreate or replace existing `memory`/`scoped_memories` or BT links from truncated turn titles.",
                    content,
                    MAIN,
                )
                proposal_result = self.take(MAIN, proposal)
        # Phase 2: Consolidate hot memories (dedup + extract mixed situational rules).
        self._check_bg_cancelled()
        mem_result = self.consolidate_memory(now)
        # Phase 3: Authoritative topology consolidation (unify behaviors + factor scoped memories + nested BT subtrees).
        self._check_bg_cancelled()
        topo_result = self.consolidate_topology(now)
        # ACP parity: schedule one silent consolidation wake on MAINTENANCE covering memory + topology + daily review.
        self._check_bg_cancelled()
        if (
            self._uses_acp_backend()
            and self.mode() in ("on", "review_first", "replay_always")
            and self.life.proactive_allows("learn")
        ):
            from harness_agent.memory.state import ENTRY_CHARS, HOT_MEMORY_CHARS, compute_hot_view_pressure_detail

            turns = [r for r in self.life.calendar.happened(now - 86400, now) if r.get("kind") == "turn"]
            active = self.identity._all_entries(archived=False) if hasattr(self.identity, "_all_entries") else []
            hot_active = [r for r in active if r.get("scope", "private") in ("private", "project", "chat")]
            scoped_active = [r for r in active if r.get("scope") == "scoped"]
            hot_chars = sum(len(r["key"]) + len(r.get("text") or "") for r in hot_active)
            has_long_hot = any(len(r.get("text") or "") >= 500 for r in hot_active)
            _, hot_ratio_acp, _ = self._memory_pressure(0.0)
            hot_worst_view = compute_hot_view_pressure_detail(active)["worst_view"]
            hot_pressure = hot_ratio_acp >= 0.75
            needs_mem = bool(
                len(hot_active) >= MEMORY_CONSOLIDATE_MIN_COUNT
                or hot_chars > HOT_MEMORY_CHARS
                or has_long_hot
                or hot_pressure
            )
            custom_tree = self.life.tree.describe_custom_context() if hasattr(self.life.tree, "describe_custom_context") else ""
            custom_lines = [ln for ln in custom_tree.splitlines() if ln.strip()]
            acp_all_skills = self.skills()
            acp_skills_map = {s["name"]: s for s in acp_all_skills}
            active_behaviors = [s for s in acp_all_skills if not s.get("archived") and s.get("loaded", True)]
            has_near_limit_scoped = any(len(r.get("text") or "") >= NEAR_LIMIT_SCOPED_CHARS for r in scoped_active)
            acp_recent_traces = self.life.compiler.trace.read() if hasattr(self.life, "compiler") else []
            acp_topo_audit = (
                self.life.tree.topology_audit(recent_traces=acp_recent_traces, skills=acp_skills_map)
                if hasattr(self.life.tree, "topology_audit")
                else None
            )
            needs_topology = bool(
                len(active_behaviors) >= 2
                or len(custom_lines) >= 2
                or len(scoped_active) >= 2
                or has_near_limit_scoped
                or hot_pressure
                or bool(acp_topo_audit and acp_topo_audit.get("has_findings"))
            )
            if (needs_mem or needs_topology or len(turns) >= 2) and hasattr(self.life, "submit_quiet_dream"):
                usage = self.identity.memory_usage() if hasattr(self.identity, "memory_usage") else None
                hot_total = len(hot_active)
                worst_chat = hot_worst_view.get("chat")
                worst_place = hot_worst_view.get("place")

                def _hot_priority(r: dict) -> tuple[int, int]:
                    sc = r.get("scope", "private")
                    in_worst = 0
                    if worst_chat and sc == "chat" and r.get("chat") == worst_chat:
                        in_worst = 2
                    elif worst_place and sc == "project" and r.get("place") == worst_place:
                        in_worst = 2
                    elif sc == "private":
                        in_worst = 1
                    return (-in_worst, -(len(r.get("key") or "") + len(r.get("text") or "")))

                ordered_hot = sorted(hot_active, key=_hot_priority)
                hot_payload = [
                    {
                        "key": r["key"],
                        "scope": r.get("scope", "private"),
                        **({"place": r["place"]} if r.get("place") else {}),
                        **({"chat": r["chat"]} if r.get("chat") else {}),
                        "chars": len(r.get("text") or ""),
                        "limit": ENTRY_CHARS,
                        **memory_use_view(r, usage, now),
                        "text": (r.get("text") or "")[:ENTRY_CHARS],
                    }
                    for r in ordered_hot[:40]
                ]
                hot_omitted = max(0, hot_total - len(hot_payload))
                scoped_total = len(scoped_active)
                scoped_payload = least_recently_used_first([
                    {
                        "key": r["key"],
                        "chars": len(r.get("text") or ""),
                        "limit": ENTRY_CHARS,
                        **memory_use_view(r, usage, now),
                        "text": (r.get("text") or "")[:ENTRY_CHARS],
                    }
                    for r in scoped_active
                ])[:30]
                scoped_omitted = max(0, scoped_total - len(scoped_payload))
                acp_ledger = (
                    self.life.tree_memory_ledger(chat=MAIN, now=now)
                    if hasattr(self.life, "tree_memory_ledger")
                    else None
                )
                if self.life.submit_quiet_dream(
                    hot_memories=hot_payload,
                    scoped_memories=scoped_payload,
                    recent_turns=turns[-40:],
                    hot_memories_total=hot_total,
                    hot_memories_omitted=hot_omitted,
                    scoped_memories_total=scoped_total,
                    scoped_memories_omitted=scoped_omitted,
                    hot_worst_view=hot_worst_view,
                    tree_memory_ledger=acp_ledger,
                    topology_audit=acp_topo_audit,
                ):
                    acp_dream_scheduled = True
        receipt = mem_result.get("receipt") or {"merged": [], "moved": [], "archived": [], "summary": "no changes"}
        skills_map = {r["name"]: r for r in self.skills()}
        tree_audit_res = (
            self.life.tree_audit(MAIN, skills=skills_map)
            if hasattr(self.life, "tree_audit")
            else self.life.tree.audit(skills=skills_map)
        )
        final_ledger = (
            tree_audit_res.get("memory_ledger")
            if isinstance(tree_audit_res, dict) and isinstance(tree_audit_res.get("memory_ledger"), dict)
            else (self.life.tree_memory_ledger(chat=MAIN, now=now) if hasattr(self.life, "tree_memory_ledger") else None)
        )
        result = {"merged": merged, "archived": archived, "promoted": promoted,
                  "tree_audit": tree_audit_res,
                  **({"tree_memory_ledger": final_ledger} if final_ledger is not None else {}),
                  "memory": mem_result,
                  "memory_receipt": receipt,
                  "topology": topo_result,
                  "compiled_nodes": compiled.get("compiled") or [],
                  "pending_checks_reconciled": pending_reconciled}
        if proposal_result is not None:
            result["proposal"] = proposal_result
        if acp_dream_scheduled:
            result["acp_dream_scheduled"] = True
        summary = self.life.calendar.summary(now - 86400)
        dreams = self.identity.directory / "DREAMS.md"
        old = dreams.read_text(encoding="utf-8") if dreams.exists() else "# Dreams\n"
        lines = [f"\n## Dreaming {datetime.fromtimestamp(now).date().isoformat()}\n", summary["text"]]
        for key, label in (("merged", "Merged"), ("archived", "Archived"), ("promoted", "Now effective"),
                           ("compiled_nodes", "Compiled reflexes")):
            if result[key]:
                lines.append(f"- {label}: {', '.join(result[key])}")
        mem_res = result.get("memory") or {}
        if mem_res.get("merged"):
            lines.append(f"- Memory merged: {', '.join(mem_res['merged'])}")
        if mem_res.get("moved"):
            moved_desc = ", ".join(
                f"{m.get('from')} -> {','.join(m.get('to_scoped') or ()) or 'BT'}"
                for m in mem_res["moved"]
                if isinstance(m, dict)
            )
            if moved_desc:
                lines.append(f"- Memory moved: {moved_desc}")
        if mem_res.get("archived"):
            lines.append(f"- Memory archived: {', '.join(mem_res['archived'])}")
        if mem_res.get("extracted"):
            lines.append(f"- Context extracted to Behavior Tree: {', '.join(mem_res['extracted'])}")
        if receipt.get("summary") and receipt["summary"] != "no changes":
            lines.append(f"- Memory receipt: {receipt['summary']}")
        if topo_result.get("refactored"):
            lines.append(
                f"- Topology consolidated: ops={', '.join(topo_result.get('tree_ops') or ()) or 'none'}"
                + (f"; skills={', '.join(topo_result['skills'])}" if topo_result.get("skills") else "")
                + (f"; skills_retired={', '.join(topo_result['skills_retired'])}" if topo_result.get("skills_retired") else "")
                + (f"; scoped_archived={', '.join(topo_result['scoped_archived'])}" if topo_result.get("scoped_archived") else "")
            )
        if result.get("acp_dream_scheduled"):
            lines.append("- Scheduled silent ACP dreaming consolidation wake on background maintenance lane")
        audit = result.get("tree_audit") or {}
        if audit.get("promoted"):
            lines.append(f"- Tree nodes promoted: {', '.join(audit['promoted'])}")
        if audit.get("demoted"):
            lines.append(f"- Tree nodes demoted: {', '.join(audit['demoted'])}")
        atomic_write(dreams, old.rstrip("\n") + "\n" + "\n".join(lines) + "\n")
        with self._lock:
            self.state["last_consolidated"] = now
            self.state["unconsolidated_turns"] = 0
            self.state["substantive_turns_since_dream"] = 0
            self.state["last_consolidated_memory_rev"] = self._memory_revision()
            self.state["last_dream_receipt"] = receipt
            self._save()
        self.life.chats.record(MAIN, "dreamed", **{k: v for k, v in result.items() if k != "proposal"})
        return result


def _level(entry) -> str:
    if entry.get("waiting"):
        return "proposed"
    return {"provisional": "own_test", "replayed": "replayed", "validated": "effective"}.get(entry["evidence"],
                                                                                         entry["evidence"])
