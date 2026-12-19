"""harness agent: identities and persistent dialogue, independent of the core task CLI.

    harness agent                      chat with the identity in this terminal
    harness agent say "TEXT"           say it in the main conversation (--chat CHAT) and print the
                                       answer; --no-wait: only queue it
    harness agent chats [-q TEXT] [--archived]      its chats; chats new | rename | pin | unpin |
                                       archive | unarchive | delete CHAT
    harness agent queue [--chat CHAT]  what waits there; queue edit | remove | send-now ID, clear, resume
    harness agent stop [--chat CHAT] [--hold]       stop the turn in progress (as Esc does)
    harness agent compact ["WHAT TO KEEP"] [--chat CHAT]   compact a chat's context now
    harness agent new ID [--name NAME] [--from ID] [--card FILE]
    harness agent use ID               the current identity
    harness agent list [-v]            the identities (-v: key fingerprints)
    harness agent about [-v]           this identity
    harness agent rename NAME          its display name (the id stays)
    harness agent delete ID            after listing what goes, and asking
    harness agent memory               its memory entries
    harness agent share ID --to PLACE  as a package (after showing what becomes public); --card
    harness agent adopt SOURCE         a new identity from a shared one or a character card
    harness agent backup ID            encrypted with a passphrase; restore FILE on another computer
    harness agent retire ID            stop it here after it moved
    harness agent unretire ID          re-enable a retired identity on this computer
    harness agent import openclaw|hermes   bring one over: persona, memory, skills
    harness usage [--week]             what an identity spent today (and this week)

Each acts on --identity, else the current identity, else the only one; with several and
none chosen a terminal asks and a script fails. `harness agent "TEXT"` is the earlier form
of say and keeps working for one release."""
import argparse
import json
import os
from pathlib import Path
import sys
from harness.sdk import providers, model_list
from harness.sdk import data
from harness.sdk import chat_model
from harness.sdk import Credentials, Settings
from harness.sdk import SpendingLimit, spending
from harness_agent.memory import state
from harness_agent.memory.state import Identity, IdentityError
from harness_agent.runtime.session import Session

COMMANDS = ("say", "new", "use", "list", "about", "rename", "delete", "memory", "chats", "queue", "stop", "compact", "doctor", "upgrade", "status")
# Taking it with you (take.py).
TAKE = ("share", "adopt", "backup", "restore", "retire", "unretire", "import")
COMMANDS += TAKE


def _role_from_chosen(directory, chosen: dict, *, effort=None, model_options=None) -> dict:
    # A provider's model, or an agent signed in here that runs its own turns (acp:<id>).
    if chosen.get("provider") not in providers.PROVIDERS and not providers.is_agent(chosen.get("provider")):
        raise ValueError("the persistent agent requires an enabled language model")
    advanced = dict(Settings(directory).get()["model"])
    if effort is not None:
        advanced["reasoning_effort"] = "default" if effort in ("", "default") else effort
    # The default effort is a level of the default model: a model that does not have it (an
    # agent's model with other levels or none; a provider's whose levels are known) reasons
    # at its own default instead of being asked for a level it would refuse.
    resolved_effort, levels = advanced.get("reasoning_effort"), list(chosen.get("efforts") or ())
    if resolved_effort and resolved_effort != "default" and resolved_effort not in levels and (
        levels or providers.is_agent(chosen.get("provider"))
    ):
        advanced["reasoning_effort"] = "default"
    raw_opts = model_options if model_options is not None else advanced.get("model_options")
    filtered_opts = model_list.filter_model_options(chosen, raw_opts) if raw_opts else {}
    if filtered_opts:
        advanced["model_options"] = filtered_opts
    else:
        advanced.pop("model_options", None)
    return providers.model_role(chosen, advanced)


def model_config(identifier=None, *, effort=None, model_options=None) -> dict:
    """The model role (chat_model's configuration) of the model list's entry `identifier`
    (None: the default model), as the settings stand now."""
    directory = data()
    Credentials(directory).load()
    chosen = model_list.select(directory, identifier, native=True) or providers.load(directory)
    return _role_from_chosen(directory, chosen, effort=effort, model_options=model_options)


def model_ready(identifier=None) -> bool:
    """Whether `identifier` (None: the global default model) resolves to an enabled native
    provider or ACP agent whose required credentials are present right now."""
    directory = data()
    try:
        Credentials(directory).load()
        chosen = model_list.select(directory, identifier, native=True)
    except (model_list.SelectionError, ValueError, OSError):
        return False
    if chosen is None:
        return False
    provider_id = chosen.get("provider")
    if provider_id in providers.PROVIDERS:
        if providers.requires_key(provider_id):
            key_env = providers.PROVIDERS[provider_id].key_env
            if key_env and not str(os.environ.get(key_env) or "").strip():
                return False
    elif not providers.is_agent(provider_id):
        return False
    try:
        _role_from_chosen(directory, chosen)
    except (model_list.SelectionError, ValueError, OSError):
        return False
    return True


def model(identifier=None):
    return chat_model(model_config(identifier))


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stderr.isatty()


def open_identity(name=None) -> Identity:
    """The identity a command acts on (state.resolve): a terminal is asked, a script fails."""
    return Identity(state.resolve(name, ask=state.terminal_choice if interactive() else None), create=False)


def _parser(prog: str = "the-harness ghost"):
    def options(default):
        given = argparse.ArgumentParser(add_help=False)
        given.add_argument("--identity", default=default,
                           help=f"the Ghost Bot identity (default: the current one, {prog} use)")
        given.add_argument("--json", action="store_true", default=default or False, help="print JSON")
        return given
    # Given before the command or after it: the command's parser keeps what came before.
    top, common = options(None), options(argparse.SUPPRESS)
    parser = argparse.ArgumentParser(prog=prog, parents=[top],
                                     description="Ghost Bots (persistent identities) that live on and talk with you, over Harness tasks")
    commands = parser.add_subparsers(dest="command")
    dialogue = argparse.ArgumentParser(add_help=False)
    dialogue.add_argument("--session", help="continue a session of this identity")
    dialogue.add_argument("--model")
    dialogue.add_argument("--workspace", default="auto")
    dialogue.add_argument("--folder", type=Path)
    say = commands.add_parser("say", parents=[common, dialogue], help="say it in a chat of the identity and "
                              "print the answer",
                              description="Say TEXT to the identity: it joins the queue of its life in the session "
                                          "host, behind what the app and the terminal chat said, and the answer is "
                                          "printed when its turn is over. With --session, --model, --workspace or "
                                          "--folder: one turn of a dialogue of its own in this process instead.")
    say.add_argument("text")
    say.add_argument("--chat", default="main", help="the chat (default: the main conversation)")
    say.add_argument("--no-wait", action="store_true", help="queue it and return at once")
    chats = commands.add_parser("chats", parents=[common], help="its chats: list, new, rename, pin, archive, delete, "
                                                               "place (where a chat works)")
    chats.add_argument("action", nargs="?", default="list",
                       choices=["list", "new", "rename", "pin", "unpin", "archive", "unarchive", "delete", "place"])
    chats.add_argument("chat", nargs="?", help="the chat's id (new: its title)")
    chats.add_argument("title", nargs="?", help="rename: the new title")
    chats.add_argument("--in", dest="folder", metavar="FOLDER",
                       help="new, place: the project folder the chat works in (connected when it was not), as a "
                            "session of Claude Code is opened on a project; place without it: nowhere in particular")
    chats.add_argument("--place", help="new, place: a connected place's id instead of a folder (a browser, the desktop)")
    chats.add_argument("--worktree", action="store_true",
                       help="new, place: work in an isolated copy of the project (a git worktree on the chat's own "
                            "branch) instead of the folder itself")
    chats.add_argument("--parent", dest="parent_chat", metavar="CHAT",
                       help="new: nest this conversation as a sub-window under an existing chat")
    chats.add_argument("--fork", action="store_true",
                       help="new: seed the new chat with a bounded context summary forked from --parent")
    chats.add_argument("--archived", action="store_true", help="list the archived chats instead")
    chats.add_argument("-q", "--query", help="list the chats whose title or words hold this text")
    chats.add_argument("--yes", action="store_true", help="delete without asking")
    queue = commands.add_parser("queue", parents=[common], help="the messages that wait in a chat: list, edit, "
                                "remove, clear, send-now, resume")
    queue.add_argument("action", nargs="?", default="list",
                       choices=["list", "edit", "remove", "clear", "send-now", "resume"])
    queue.add_argument("id", nargs="?", help="the message: its id, or its number in the list")
    queue.add_argument("text", nargs="?", help="edit: the new text")
    queue.add_argument("--chat", default="main", help="the chat (default: the main conversation)")
    compact = commands.add_parser("compact", parents=[common], help="compact a chat's context into a summary now")
    compact.add_argument("instructions", nargs="?", default="", help="what the summary should keep")
    compact.add_argument("--chat", default="main", help="the chat (default: the main conversation)")
    stop = commands.add_parser("stop", parents=[common], help="stop the turn in progress in a chat")
    stop.add_argument("--chat", default="main", help="the chat (default: the main conversation)")
    stop.add_argument("--hold", action="store_true", help="also hold the messages that wait there until "
                                                          "the-harness agent queue resume")
    new = commands.add_parser("new", parents=[common], help="a new identity")
    new.add_argument("id", help="its id: letters, digits, _ and -; it never changes")
    new.add_argument("--name", help="its display name, in any language (default: the id)")
    new.add_argument("--from", dest="source", help="clone persona, skills and reactions of this identity (no memory)")
    new.add_argument("--card", type=Path, help="a character card (.png or .json): name, persona, avatar")
    new.add_argument("--proactive", choices=("active", "quiet", "learn_only", "off"),
                     help="autonomous mode (active, quiet, learn_only, off)")
    new.add_argument("--style", choices=("default", "professional", "friendly", "candid", "efficient", "cynical"),
                     help="base style preset for SOUL.md synthesis")
    new.add_argument("--owner-name", help="what the agent should call you (saved to USER.md and global default)")
    new.add_argument("--soul", help="explicit SOUL.md text (overrides synthesized preset text)")
    new.add_argument("--avatar", help="ghost preset id, custom #rrggbb hex color, or path to a .png avatar")
    use = commands.add_parser("use", parents=[common], help="choose the current identity")
    use.add_argument("id")
    listed = commands.add_parser("list", parents=[common], help="the identities")
    listed.add_argument("-v", "--verbose", action="store_true", help="also key fingerprints")
    about = commands.add_parser("about", parents=[common], help="this identity")
    about.add_argument("-v", "--verbose", action="store_true", help="also its key fingerprint")
    rename = commands.add_parser("rename", parents=[common], help="change the display name (the id stays)")
    rename.add_argument("name")
    delete = commands.add_parser("delete", parents=[common], help="delete an identity")
    delete.add_argument("id")
    delete.add_argument("--yes", action="store_true", help="do not ask")
    commands.add_parser("memory", parents=[common], help="its memory entries")
    doc_p = commands.add_parser("doctor", parents=[common], help="check Behavior Tree and state schema health")
    doc_p.add_argument("--all", action="store_true", help="check all non-retired identities in $HARNESS_HOME")
    st_p = commands.add_parser("status", parents=[common], help="show SSOT tree, wake-value, and world status")
    st_p.add_argument("--all", action="store_true", help="show status for all non-retired identities in $HARNESS_HOME")
    up = commands.add_parser("upgrade", parents=[common], help="upgrade or roll back Behavior Tree schema")
    up.add_argument("--all", action="store_true", help="upgrade all non-retired identities in $HARNESS_HOME")
    up_mode = up.add_mutually_exclusive_group()
    up_mode.add_argument("--dry-run", action="store_true", help="preview changes without writing")
    up_mode.add_argument("--apply", action="store_true", help="apply lossless upgrade with immutable backup")
    up_mode.add_argument("--rollback", metavar="BACKUP_ID", help="restore byte-for-byte from a pre-upgrade backup")
    up.add_argument("--force", action="store_true", help="with --rollback: discard post-upgrade edits after saving a pre-rollback snapshot")
    _take_parsers(commands, common)
    chat = argparse.ArgumentParser(prog=prog, parents=[top, dialogue])
    chat.add_argument("--show-memory", action="store_true", help=argparse.SUPPRESS)
    return parser, chat


def main(arguments=None, *, prog: str = "the-harness ghost"):
    words = list(sys.argv[1:] if arguments is None else arguments)
    parser, chat = _parser(prog=prog)
    at = _first_positional(words)
    if at is not None and words[at] not in COMMANDS:
        # the-harness ghost "TEXT": the form before say.
        print(f'{prog} "TEXT" is now {prog} say "TEXT"; the earlier form goes away in the next '
              "release", file=sys.stderr)
        words.insert(at, "say")
    try:
        if at is not None or any(word in ("-h", "--help") for word in words):
            args = parser.parse_args(words)
        else:
            args = chat.parse_args(words)
            args.command = None
        return _run(args)
    except IdentityError as error:
        print(f"{prog}: {error}", file=sys.stderr)
        return 2
    except SpendingLimit as error:
        print(f"{prog}: {error} ({_raise_hint(error)})", file=sys.stderr)
        return 3


def agent_main(arguments=None):
    """Equivalent `the-harness agent` entry point (identical to `the-harness ghost`)."""
    return main(arguments, prog="the-harness agent")


def _first_positional(words):
    """The index of the first word that is no option or option value, or None."""
    takes = {"--identity", "--session", "--model", "--workspace", "--folder"}
    skip = False
    for index, word in enumerate(words):
        if skip:
            skip = False
            continue
        if word in takes:
            skip = True
            continue
        if not word.startswith("-"):
            return index
    return None


def _raise_hint(error) -> str:
    return ("the-harness usage --raise-today DOLLARS" if "budget" in str(error)
            else "the-harness usage --calls N")


def _print(args, value, text):
    print(json.dumps(value, ensure_ascii=False, indent=2) if args.json else text)


def _active_identities() -> list[Identity]:
    """Return all non-retired identities under `$HARNESS_HOME` in sorted order."""
    out: list[Identity] = []
    root = state.agents_root()
    for ident_id in state.identities():
        if (root / ident_id / state.RETIRED).exists():
            continue
        out.append(Identity(ident_id, create=False))
    return out


def _read_ssot_telemetry(identity: Identity) -> dict:
    """Read-only SSOT health/maintenance/body/world summary for CLI `doctor` and `status`."""
    maint_raw = state.read(identity.directory / "maintenance-state.json", {})
    evo = maint_raw.get("evolution_stats") if isinstance(maint_raw, dict) and isinstance(maint_raw.get("evolution_stats"), dict) else {}
    valuable = int(evo.get("valuable_wakes") or 0)
    wasted = int(evo.get("wasted_wakes") or 0)
    ctx_gap = int(evo.get("context_gap_wakes") or 0)
    judged = valuable + wasted + ctx_gap
    wake_ratio = round(float(valuable) / float(judged), 4) if judged > 0 else 1.0
    out = {
        "maintenance": {
            "valuable_wakes": valuable,
            "wasted_wakes": wasted,
            "context_gap_wakes": ctx_gap,
            "wake_value_ratio": wake_ratio,
            "blank_maintenance_runs": int(evo.get("blank_maintenance_runs") or 0),
            "oneshot_solidified": int(evo.get("oneshot_solidified") or 0),
            "counterexample_splits": int(evo.get("counterexample_splits") or 0),
        },
        "health": {
            "wake_value_ratio": wake_ratio,
            "zero_llm_ratio": None,
        },
    }
    world_raw = state.read(identity.directory / "world-state.json", None)
    if isinstance(world_raw, dict):
        out["world"] = world_raw
    return out


def _format_ssot_line(report: dict, telem: dict) -> str:
    maint = telem.get("maintenance") if isinstance(telem.get("maintenance"), dict) else {}
    health = telem.get("health") if isinstance(telem.get("health"), dict) else {}
    parts = [
        f"tree=fmt{report.get('tree_format', 0)}/{report.get('schema_version', '')}",
        f"nodes={report.get('node_count', 0)}",
    ]
    wvr = health.get("wake_value_ratio", maint.get("wake_value_ratio"))
    if isinstance(wvr, (int, float)):
        val_n = int(maint.get("valuable_wakes") or 0)
        tot_n = val_n + int(maint.get("wasted_wakes") or 0) + int(maint.get("context_gap_wakes") or 0)
        parts.append(f"wake_value={wvr:.0%}" + (f"({val_n}/{tot_n})" if tot_n else ""))
    zlr = health.get("zero_llm_ratio")
    if isinstance(zlr, (int, float)):
        parts.append(f"zero_llm={zlr:.0%}")
    parts.append(
        f"blank={int(maint.get('blank_maintenance_runs') or 0)}"
        f" solidified={int(maint.get('oneshot_solidified') or 0)}"
        f" splits={int(maint.get('counterexample_splits') or 0)}"
    )
    world = telem.get("world") if isinstance(telem.get("world"), dict) else None
    if world is not None:
        wver = world.get("version", world.get("tick", world.get("seq")))
        ents = world.get("entity_count")
        if ents is None:
            ents = world.get("entities_count")
        if ents is None and isinstance(world.get("entities"), (list, dict)):
            ents = len(world["entities"])
        cols = world.get("collisions_count")
        if cols is None and isinstance(world.get("recent_collisions"), list):
            cols = len(world["recent_collisions"])
        wbits = []
        if wver is not None:
            wbits.append(f"v{wver}")
        if ents is not None:
            wbits.append(f"{ents}ent")
        if isinstance(cols, int) and cols > 0:
            wbits.append(f"{cols}col")
        if wbits:
            parts.append("world=" + "/".join(wbits))
    return "  ".join(parts)


def _format_doctor_lines(report: dict, telem: dict) -> list[str]:
    lines = [
        f"{report['identity']}  status={report['status']}  schema={report['schema_version']}  custom={report['custom_node_count']}",
        "  " + _format_ssot_line(report, telem),
    ]
    if report.get("pending_upgrade_error"):
        lines.append("pending upgrade error: " + str(report["pending_upgrade_error"]))
    if report["missing_planes"]:
        lines.append("missing planes: " + ", ".join(report["missing_planes"]))
    if report["missing_nodes"]:
        lines.append("missing nodes: " + ", ".join(report["missing_nodes"]))
    if report.get("outdated_nodes"):
        lines.append("outdated nodes: " + ", ".join(report["outdated_nodes"]))
    if report["misplaced_context_nodes"]:
        lines.append("misplaced context nodes: " + ", ".join(report["misplaced_context_nodes"]))
    if report["ambiguous_selector_nodes"]:
        lines.append("pending review selector nodes: " + ", ".join(x["node"] for x in report["ambiguous_selector_nodes"]))
    topo = report.get("topology_audit") if isinstance(report.get("topology_audit"), dict) else {}
    if topo.get("same_goal_scattered"):
        lines.append("same_goal_scattered: " + str(len(topo["same_goal_scattered"])))
    if topo.get("effect_conflict"):
        lines.append("effect_conflict: " + str(len(topo["effect_conflict"])))
    if topo.get("check_health_warnings"):
        lines.append(
            "check_needs_repair: " + ", ".join(str(w.get("skill") or "") for w in topo["check_health_warnings"])
        )
    if report["backups"]:
        lines.append("backups: " + ", ".join(b["backup_id"] for b in report["backups"]))
    for step in report.get("remediation") or ():
        lines.append("remediation: " + str(step))
    return lines


def _run(args):
    command = args.command
    if command == "doctor":
        from harness_agent.tree import migration

        if getattr(args, "all", False):
            targets = _active_identities()
            reports: list[dict] = []
            lines: list[str] = []
            all_ok = True
            counts = {"current": 0, "upgrade_available": 0, "needs_attention": 0, "upgrade_interrupted": 0}
            for ident in targets:
                rep = migration.doctor(ident)
                telem = _read_ssot_telemetry(ident)
                rep = {**rep, **telem}
                reports.append(rep)
                st_key = str(rep.get("status") or "")
                if st_key in counts:
                    counts[st_key] += 1
                if not rep.get("ok", True) or st_key == "upgrade_interrupted":
                    all_ok = False
                lines.append(
                    f"{rep['identity']:<18} status={rep['status']:<18} {_format_ssot_line(rep, telem)}"
                )
            summary = (
                f"checked {len(reports)} identities: "
                f"{counts['current']} current, {counts['upgrade_available']} upgrade_available, "
                f"{counts['needs_attention'] + counts['upgrade_interrupted']} attention"
            )
            lines.append(summary)
            payload = {"ok": all_ok, "count": len(reports), "summary": counts, "identities": reports}
            _print(args, payload, "\n".join(lines))
            return 0 if all_ok else 1

        identity = open_identity(args.identity)
        report = migration.doctor(identity)
        telem = _read_ssot_telemetry(identity)
        enriched = {**report, **telem}
        _print(args, enriched, "\n".join(_format_doctor_lines(report, telem)))
        return 1 if (not report.get("ok", True) or report.get("status") == "upgrade_interrupted") else 0
    if command == "status":
        from harness_agent.tree import migration

        targets = _active_identities() if getattr(args, "all", False) else [open_identity(args.identity)]
        rows: list[dict] = []
        lines: list[str] = []
        for ident in targets:
            rep = migration.doctor(ident)
            telem = _read_ssot_telemetry(ident)
            row = {
                "identity": ident.id,
                "name": ident.name,
                "status": rep["status"],
                "schema_version": rep["schema_version"],
                "tree_format": rep["tree_format"],
                "node_count": rep.get("node_count", 0),
                **telem,
            }
            rows.append(row)
            lines.append(f"{ident.id:<18} {rep['status']:<18} {_format_ssot_line(rep, telem)}")
        payload = {"count": len(rows), "identities": rows} if getattr(args, "all", False) else rows[0]
        _print(args, payload, "\n".join(lines) or "no identities")
        return 0
    if command == "upgrade":
        from harness_agent.tree import migration

        if getattr(args, "all", False):
            if args.rollback:
                msg = "cannot combine --all with --rollback; pass --identity ID --rollback BACKUP_ID"
                if args.json:
                    print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False, indent=2))
                else:
                    print(f"the-harness agent upgrade: {msg}", file=sys.stderr)
                return 2
            dry = not bool(args.apply)
            targets = _active_identities()
            results: list[dict] = []
            lines: list[str] = []
            changed_n = unchanged_n = failed_n = 0
            for ident in targets:
                try:
                    res = migration.upgrade(ident, dry_run=dry)
                    results.append(res)
                    if res.get("changed"):
                        changed_n += 1
                    else:
                        unchanged_n += 1
                    upd_n = len(res.get("updated_nodes") or ())
                    if dry:
                        lines.append(
                            f"dry-run {res['identity']}: changed={res['changed']} added={len(res['added_nodes'])} "
                            f"moved={len(res['moved_nodes'])} updated={upd_n} custom={len(res['preserved_custom_nodes'])}"
                        )
                    else:
                        lines.append(
                            f"✓ {res['identity']}: changed={res['changed']} added={len(res['added_nodes'])} "
                            f"moved={len(res['moved_nodes'])} updated={upd_n} backup={res.get('backup_id', 'none')}"
                        )
                except (ValueError, RuntimeError) as error:
                    failed_n += 1
                    results.append({"ok": False, "identity": ident.id, "error": str(error)})
                    lines.append(f"✗ {ident.id}: {error}")
            lines.append(
                f"{len(results)} identities: {changed_n} {'would upgrade' if dry else 'upgraded'}, "
                f"{unchanged_n} unchanged, {failed_n} failed"
            )
            payload = {
                "ok": failed_n == 0,
                "dry_run": dry,
                "count": len(results),
                "changed": changed_n,
                "unchanged": unchanged_n,
                "failed": failed_n,
                "identities": results,
            }
            _print(args, payload, "\n".join(lines))
            return 0 if failed_n == 0 else 2

        identity = open_identity(args.identity)
        try:
            if args.rollback:
                res = migration.rollback(identity, args.rollback, force=bool(getattr(args, "force", False)))
                _print(args, res, f"✓ rolled back {res['identity']} to {res['backup_id']} ({len(res['restored_files'])} files, sha256 verified)")
                return 0
            dry = not bool(args.apply)
            res = migration.upgrade(identity, dry_run=dry)
            upd_n = len(res.get("updated_nodes") or ())
            if dry:
                _print(
                    args,
                    res,
                    f"dry-run {res['identity']}: changed={res['changed']} added={len(res['added_nodes'])} "
                    f"moved={len(res['moved_nodes'])} updated={upd_n} custom={len(res['preserved_custom_nodes'])} "
                    f"selector_ok={res['selector_equivalent']} parity_ok={res['render_parity_ok']}",
                )
            else:
                _print(
                    args,
                    res,
                    f"✓ upgraded {res['identity']} ({res['schema_version']}) added={len(res['added_nodes'])} "
                    f"moved={len(res['moved_nodes'])} updated={upd_n} backup={res.get('backup_id', 'none')}",
                )
            return 0
        except (ValueError, RuntimeError) as error:
            pending_marker = identity.directory / ".upgrade-pending.json"
            interrupted = isinstance(error, RuntimeError) and pending_marker.is_file()
            remediation = (
                migration.pending_upgrade_remediation(identity.directory, identity_id=identity.id)
                if interrupted
                else []
            )
            if args.json:
                payload = {
                    "ok": False,
                    "identity": identity.id,
                    "status": "upgrade_interrupted" if interrupted else "error",
                    "error": str(error),
                    **({"pending_marker": str(pending_marker)} if interrupted else {}),
                    **({"remediation": remediation} if remediation else {}),
                }
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"the-harness agent upgrade: {error}", file=sys.stderr)
                for step in remediation:
                    print(f"  remediation: {step}", file=sys.stderr)
            return 2
    if command == "new":
        from harness_agent.identity import presets

        init_settings = {}
        soul_text = args.soul
        if args.proactive:
            init_settings["agent.proactive"] = presets.proactive_setting_for(args.proactive)
        if not soul_text and not args.source and not args.card and (args.proactive or args.style):
            soul_text = presets.synthesize_soul(
                {"proactive_mode": args.proactive or "active", "base_style": args.style or "default"},
                name=args.name or args.id,
                lang="en",
            )
        owner_name = (args.owner_name or "").strip()
        user_text = None
        if owner_name:
            presets.save_owner_profile(owner_name)
            user_text = presets.format_user_md(owner_name, lang="en")
        avatar_preset = None
        avatar_bytes = None
        if args.avatar:
            raw_av = str(args.avatar).strip()
            if presets.is_valid_avatar_preset(raw_av):
                avatar_preset = raw_av
            else:
                av_path = Path(raw_av)
                if not av_path.is_file():
                    raise IdentityError(f"avatar preset/color or PNG file not found: {raw_av}")
                avatar_bytes = av_path.read_bytes()
        identity = state.create(
            args.id,
            display=args.name,
            source=args.source,
            card=args.card,
            settings=init_settings or None,
            soul=soul_text,
            user=user_text,
            avatar_preset=avatar_preset,
            avatar_bytes=avatar_bytes,
        )
        _print(args, identity.to_dict(), f"new identity {identity.id} ({identity.name}): {identity.directory}"
               + ("" if state.current() else f"\nthe-harness agent use {identity.id} makes it the current one"))
        return 0
    if command == "use":
        state.use(args.id)
        identity = Identity(args.id, create=False)
        _print(args, identity.to_dict(), f"current identity: {identity.id} ({identity.name})")
        return 0
    if command == "list":
        state.first()   # a new user has the identity `default`, here as everywhere
        chosen = state.current()
        rows = [{**Identity(name, create=False).to_dict(verbose=args.verbose), "current": name == chosen}
                for name in state.identities()]
        lines = []
        for row in rows:
            mark = "*" if row["current"] else " "
            lines.append(f"{mark} {row['id']:<20} {row['name']}" + (f"  {row['fingerprint']}" if args.verbose else ""))
        _print(args, rows, "\n".join(lines) or "no identities yet")
        return 0
    if command == "delete":
        return _delete(args)
    if command in TAKE:
        return _take(args)
    if command in ("chats", "queue", "stop", "compact") or (command == "say" and _through_host(args)):
        return _life_command(args)
    identity = open_identity(args.identity)
    if command == "about":
        row = {**identity.to_dict(verbose=args.verbose), "current": identity.id == state.current(),
               "sessions": len(identity.sessions()), "memory_entries": len(identity.memory()["entries"])}
        _print(args, row, "\n".join(f"{key}: {value}" for key, value in row.items()))
        return 0
    if command == "rename":
        identity.rename(args.name)
        _print(args, identity.to_dict(), f"{identity.id} is now called {identity.name}")
        return 0
    if command == "memory" or getattr(args, "show_memory", False):
        print(json.dumps(identity.memory(), ensure_ascii=False, indent=2))
        return 0
    return _dialogue(args, identity)


def _through_host(args) -> bool:
    """Whether say goes into the identity's life (no option of the earlier in-process form)."""
    return args.session is None and args.model is None and args.folder is None and args.workspace == "auto"


def _life_command(args):
    """say, chats, queue and stop: what the terminal chat and the app do too, over the session host."""
    from harness_agent.frontends import Client, clock

    client = Client(open_identity(args.identity).id)
    if args.command == "say":
        answer = client.say(args.text, args.chat, wait=not args.no_wait)
        if args.json:
            print(json.dumps(answer, ensure_ascii=False))
        elif args.no_wait:
            print(f"queued in {answer['chat']} ({client.identity}): the-harness agent queue shows what waits")
        else:
            print(f"[{client.identity}]", file=sys.stderr)
            if answer.get("interrupted"):
                print(f"(stopped: {answer['interrupted']})", file=sys.stderr)
            print(answer.get("answer") or "")
        return 0
    if args.command == "compact":
        answer = client.compact(args.chat, args.instructions)
        _print(args, answer, f"compacted {answer['messages']} messages of {answer['chat']} into a summary"
               if answer.get("compacted") else "nothing to compact yet")
        return 0
    if args.command == "stop":
        answer = client.stop(args.chat, args.hold)
        text = "stopped" if answer["stopped"] else "nothing was running"
        if answer["queued"]:
            text += f"; {answer['queued']} waiting" + (", held (the-harness agent queue resume)" if answer["held"] else
                                                       ", the next one starts")
        _print(args, answer, text)
        return 0
    if args.command == "queue":
        return _queue(args, client, clock)
    action = args.action
    where = None
    if action in ("new", "place"):
        where = client.project(args.folder) if args.folder else args.place
    if action == "new":
        chat = client.new_chat(
            args.chat,
            where,
            "worktree" if args.worktree else None,
            parent_chat=getattr(args, "parent_chat", None),
            fork=bool(getattr(args, "fork", False)),
        )
        _print(args, {"chat": chat, "place": where, **({"parent_chat": args.parent_chat} if getattr(args, "parent_chat", None) else {})},
               f"new chat {chat}"
               + (f" under {args.parent_chat}" if getattr(args, "parent_chat", None) else "")
               + (f" in {where}" if where else "")
               + (" (forked)" if getattr(args, "fork", False) else "")
               + (" (an isolated copy)" if args.worktree else ""))
        return 0
    if action == "place":
        if not args.chat:
            raise ValueError("the-harness agent chats place CHAT [--in FOLDER | --place ID] [--worktree]")
        rows = client.chat_change("place", args.chat, place=where, isolation="worktree" if args.worktree else None)
        row = next((item for item in rows if item["chat"] == args.chat), {})
        _print(args, rows, f"{args.chat} works in {where}" + (f", in an isolated copy at {row.get('folder')} (branch "
                                                             f"{row.get('branch')})" if row.get("folder") else "")
               if where else f"{args.chat} works nowhere in particular: it decides per task")
        return 0
    if action != "list":
        if not args.chat or (action == "rename" and not args.title):
            raise ValueError(f"the-harness agent chats {action} CHAT" + (" TITLE" if action == "rename" else ""))
        if action == "delete" and not args.yes:
            if not interactive():
                print("the-harness agent: give --yes to delete without a terminal to ask", file=sys.stderr)
                return 2
            print(f"Delete the chat {args.chat} and its record? [y/N] ", end="", file=sys.stderr, flush=True)
            if input().strip().lower() not in ("y", "yes"):
                print("not deleted", file=sys.stderr)
                return 1
        rows = client.chat_change(action, args.chat, args.title)
        _print(args, rows, {"rename": f"{args.chat} is now {args.title}", "pin": f"pinned {args.chat}",
                            "unpin": f"unpinned {args.chat}", "archive": f"archived {args.chat}",
                            "unarchive": f"{args.chat} is back in the list",
                            "delete": f"deleted {args.chat}"}[action])
        return 0
    rows = client.chats(args.archived, args.query)
    # Nest sub-windows immediately under their visible parent chat (matching GUI sidebar and TUI /sessions).
    ids = {r["chat"] for r in rows}
    by_parent: dict[str, list[dict]] = {}
    roots: list[dict] = []
    for r in rows:
        pid = r.get("parent_chat")
        if pid and pid != r["chat"] and pid in ids:
            by_parent.setdefault(pid, []).append(r)
        else:
            roots.append(r)
    ordered_rows: list[tuple[dict, int]] = []
    seen_ids: set[str] = set()
    for root in roots:
        cid = root["chat"]
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        ordered_rows.append((root, 0))
        for child in by_parent.get(cid, ()):
            if child["chat"] not in seen_ids:
                seen_ids.add(child["chat"])
                ordered_rows.append((child, 1))
    for r in rows:
        if r["chat"] not in seen_ids:
            ordered_rows.append((r, 0))
    lines = []
    for row, depth in ordered_rows:
        wait_label = None
        if row.get("waiting") == "approval":
            cnt = int(row.get("approval_count") or 0)
            wait_label = f"waits for approval ({cnt})" if cnt > 1 else "waits for approval"
        elif row.get("waiting"):
            wait_label = f"waits for {row.get('waiting')}"
        marks = [word for word, on in ((wait_label, wait_label),
                                       ("plan awaiting approval", row.get("needs_plan_approval")),
                                       ("working", row.get("busy") and not wait_label),
                                       (f"branch:{row.get('branch')}", row.get("branch")),
                                       ("pinned", row.get("pinned")),
                                       ("archived", row.get("archived")),
                                       (f"{row.get('unread')} new", row.get("unread"))) if on]
        prefix = "  └ " if depth else ""
        title_col = f"{prefix}{str(row['title'])}"[:44]
        lines.append(f"  {row['chat']:<20} {title_col:<44} {' · '.join(marks)}".rstrip())
        if row.get("match") and row["match"] != row["title"]:
            lines.append(f"  {'':<20} {row['match'][:100]}")
    empty = "no archived chats" if args.archived else "no chats match" if args.query else "no chats yet"
    _print(args, rows, "\n".join(lines) or empty)
    return 0


def _queue(args, client, clock):
    action = args.action.replace("-", "_")
    if action == "list":
        queue = client.queue(args.chat)
    else:
        given = args.id
        if action in ("edit", "remove", "send_now"):
            if not given or (action == "edit" and args.text is None):
                raise ValueError(f"the-harness agent queue {args.action} ID" + (" TEXT" if action == "edit" else ""))
            waiting = client.queue(args.chat)["queued"]
            if given.isdigit() and 1 <= int(given) <= len(waiting):
                given = waiting[int(given) - 1]["id"]  # its number in the list
        queue = client.queue_change(action, args.chat, given if action in ("edit", "remove", "send_now") else None,
                                    args.text if action == "edit" else None)
    lines = [f"{queue['chat']}" + (" · held (the-harness agent queue resume)" if queue["held"] else "")]
    running = queue.get("running")
    if running:
        lines.append(f"  now  {str(running.get('text') or '')[:70]}  (since {clock(running['since'])})")
    for number, row in enumerate(queue["queued"], 1):
        lines.append(f"  {number:>2}.  {str(row['text'])[:70]}  [{row['id']}]")
    if not running and not queue["queued"]:
        lines.append("  nothing waits and nothing runs")
    _print(args, queue, "\n".join(lines))
    return 0


def _delete(args):
    identity = Identity(args.id, create=False)
    sessions = identity.sessions()
    spent = identity.account().day()
    print(f"Delete identity {identity.id} ({identity.name}): {len(sessions)} conversations, "
          f"{len(identity.memory()['entries'])} memory entries, its learning library, its key pair and its "
          f"spending record (today {spending.usd(spent['cost_usd'])}, {spent['calls']} calls). "
          "Its channels: none bound. This cannot be undone.", file=sys.stderr)
    if not args.yes:
        if not interactive():
            print("the-harness agent: give --yes to delete without a terminal to ask", file=sys.stderr)
            return 2
        print(f"Type the id ({identity.id}) to delete it: ", end="", file=sys.stderr, flush=True)
        try:
            if input().strip() != identity.id:
                print("not deleted", file=sys.stderr)
                return 1
        except EOFError:
            return 1
    state.delete(identity.id)
    _print(args, {"deleted": identity.id}, f"deleted {identity.id}")
    return 0


def format_cli_approval(request: dict) -> str:
    """Format an approval request for CLI prompts using the core SSOT `approval.present`."""
    from harness.sdk import approval as approval_ssot

    presented = approval_ssot.present(request)
    title = (presented.get("title") or {}).get("en") or presented.get("what") or "Approval required"
    target = str(presented.get("target") or "").strip()
    eff = (presented.get("effect_label") or {}).get("en") or ""
    lines = [f"{title}" + (f" [{eff}]" if eff else "")]
    if target and target.lower() != title.lower():
        lines.append(f"  {target}")
    return "\n".join(lines)


def _dialogue(args, identity):
    def approval(request):
        from harness.sdk import approval as approval_ssot

        if approval_ssot.is_host_bridge_tool(request):
            return True, "host bridge tool"
        print(format_cli_approval(request))
        try:
            accepted = input("Allow? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            accepted = False
        return accepted, "user approved" if accepted else "user declined"
    identity.live()
    session = Session(identity, model(args.model), session=args.session)
    session.approval_handler = approval
    try:
        if args.command == "say":
            answer = session.turn(args.text)
            if args.json:
                print(json.dumps({"identity": identity.id, "session": session.id, "answer": answer}, ensure_ascii=False))
            else:
                print(f"[{identity.id} · {identity.name}]", file=sys.stderr)
                print(answer)
            return 0
        print(f"Agent {identity.id} ({identity.name}); session {session.id}. /exit ends chat.")
        while True:
            text = input("You: ").strip()
            if text == "/exit":
                return 0
            if text:
                try:
                    print(session.turn(text))
                except SpendingLimit as error:
                    print(f"({error}; {_raise_hint(error)})")
    except EOFError:
        return 0
    except KeyboardInterrupt:
        session.interrupt("interrupted")
        return 130
    finally:
        session.close()


def _take_parsers(commands, common):
    """harness agent share, adopt, backup, restore, retire and import (take.py)."""
    share = commands.add_parser("share", parents=[common], help="share it as a package: persona, avatar, skills, "
                                "reactions; never its key or credentials",
                                epilog="the-harness agent share default --to github:you/yu-agent; the-harness agent share "
                                       "default --to ./shared; the-harness agent share default --card --to yu.png")
    share.add_argument("id", help="the identity to share")
    share.add_argument("--to", required=True, help="github:OWNER/REPO[#FOLDER], git:URL[#FOLDER], USER@HOST:FOLDER, "
                       "a folder or .tar.gz file here; with --card a .png or .json file")
    share.add_argument("--with-memory", action="store_true", help="also its memory and USER.md")
    share.add_argument("--public", action="store_true", help="a GitHub repository it creates is public "
                       "(default: private)")
    share.add_argument("--card", action="store_true", help="a Character Card V3 with only its name, persona and avatar")
    share.add_argument("--name", help="the package's name (default: the id)")
    share.add_argument("--version", dest="package_version", metavar="VERSION", help="the package's version")
    share.add_argument("--url", help="the web address of the folder an archive goes to")
    share.add_argument("--yes", "-y", action="store_true", help="publish without asking (after printing what goes)")
    adopt = commands.add_parser("adopt", parents=[common], help="a new identity from a shared one or a character card")
    adopt.add_argument("source", nargs="?", help="its link (github:OWNER/REPO, a git or archive URL), folder, "
                       "archive, or character card (.png, .json)")
    adopt.add_argument("--id", dest="new_id", help="the new identity's id (default: from its name)")
    adopt.add_argument("--test", action="store_true", help="run the own test of each adopted skill that waits for it "
                       "(of the adopted identity, or of --identity without a source)")
    backup = commands.add_parser("backup", parents=[common], help="a full backup encrypted with a passphrase")
    backup.add_argument("id", help="the identity to back up")
    backup.add_argument("-o", "--output", type=Path, help="the file (default: ID.harness-backup)")
    backup.add_argument("--with-keys", action="store_true", help="also the model keys (they are global)")
    restore = commands.add_parser("restore", parents=[common], help="restore a backup on this computer")
    restore.add_argument("file", type=Path)
    restore.add_argument("--replace", action="store_true", help="restore over an identity of that id here (the one "
                         "here is kept aside)")
    retire = commands.add_parser("retire", parents=[common], help="stop it on this computer after it moved")
    retire.add_argument("id")
    retire.add_argument("--yes", action="store_true", help="do not ask")
    unretire = commands.add_parser("unretire", parents=[common], help="re-enable a retired identity on this computer")
    unretire.add_argument("id")
    bring = commands.add_parser("import", parents=[common], help="bring an OpenClaw or Hermes agent over: persona, "
                                "memory and skills, never its channel tokens")
    bring.add_argument("kind", choices=("openclaw", "hermes"))
    bring.add_argument("folder", nargs="?", type=Path, help="its workspace or profile (default: where it keeps it)")
    bring.add_argument("--id", dest="new_id", help="the new identity's id")


def _passphrase(prompt, *, twice=False):
    import getpass
    import os

    given = os.environ.get("HARNESS_BACKUP_PASSPHRASE")
    if given:
        return given
    if not interactive():
        raise ValueError("a passphrase is asked in a terminal; a script sets HARNESS_BACKUP_PASSPHRASE")
    first = getpass.getpass(prompt)
    if twice and getpass.getpass("again: ") != first:
        raise ValueError("the two passphrases differ")
    return first


def _show_preview(preview, *, destination, private=None):
    """Everything that becomes public, before the owner says yes."""
    print(f"  to {destination}" + (f" ({preview['creates']} repository, created)" if preview.get("creates") else "")
          + ("" if private is None else f" · {'private' if private else 'public'} if created"), file=sys.stderr)
    print("  public:", file=sys.stderr)
    for row in preview["texts"]:
        print(f"  ── {row['file']}", file=sys.stderr)
        for line in row["text"].rstrip("\n").splitlines() or [""]:
            print(f"     {line}", file=sys.stderr)
    for name in preview.get("other_files") or ():
        print(f"  ── {name}", file=sys.stderr)
    if preview.get("replaced"):
        print(f"  replaced: {', '.join(f'{k} for {v}' for k, v in preview['replaced'].items())}", file=sys.stderr)
    print(f"  not included: {' · '.join(preview['left_out'])}", file=sys.stderr)


def _take(args):
    from harness_agent.identity import take

    try:
        return _take_run(args, take)
    except ValueError as error:
        print(f"the-harness agent {args.command}: {error}", file=sys.stderr)
        return 2


def _take_run(args, take):
    command = args.command

    def confirm(preview):
        _show_preview(preview, destination=args.to, private=None if args.card else not args.public)
        if args.yes:
            return True
        if not interactive():
            print("the-harness agent share --yes publishes it", file=sys.stderr)
            return False
        return input("Publish? [y/N] ").strip().lower() in ("y", "yes")

    if command == "share":
        identity = Identity(state.resolve(args.id), create=False)
        if args.card:
            result = take.share_card(identity, args.to, confirm=confirm)
        else:
            result = take.share(identity, args.to, name=args.name, version=args.package_version,
                                with_memory=args.with_memory, public=args.public, url=args.url or "", confirm=confirm,
                                log=lambda text: print(text, file=sys.stderr))
        if result.get("needs_consent"):
            return 1
        _print(args, result, f"✓ {result['sent']}" + (f"\nOthers adopt it with:\n  {result['install']}"
                                                       if result.get("install") else ""))
        return 0
    if command == "adopt":
        if not args.source:
            if not args.test:
                raise ValueError("give what to adopt: a link, a folder, an archive or a character card")
            results = take.test_adopted(open_identity(args.identity))
            _print(args, results, "\n".join(f"{'✓' if r['ok'] else '✗'} {r['skill']}: {r['evidence']}" for r in results)
                   or "no adopted skill waits for its test")
            return 0
        result = take.adopt(args.source, id=args.new_id, log=lambda text: print(text, file=sys.stderr))
        if args.test:
            result["tested"] = take.test_adopted(Identity(result["identity"], create=False))
        _print(args, result, f"✓ new identity {result['identity']} ({result['name']}) · new key · "
               f"{len(result['skills'])} skills → proposed · {len(result['reactions'])} reactions off until you "
               "enable them" + ("" if args.test or not result["skills"] else
                                f"\n  each skill runs after its own test passes here: the-harness agent adopt --test "
                                f"--identity {result['identity']}"))
        return 0
    if command == "backup":
        identity = Identity(state.resolve(args.id), create=False)
        output = args.output or Path(f"{identity.id}.harness-backup")
        print("The backup holds the private key, memory and this identity's channel credentials"
              + (" and the model keys" if args.with_keys else "") + "; keep it private.", file=sys.stderr)
        result = take.backup(identity, output, _passphrase("passphrase: ", twice=True), with_keys=args.with_keys)
        _print(args, result, f"✓ {output} · encrypted · model keys "
               + ("included" if args.with_keys else "not included (--with-keys)"))
        return 0
    if command == "restore":
        result = take.restore(args.file, _passphrase("passphrase: "), replace=args.replace)
        _print(args, result, f"✓ {result['identity']} {result['name']}"
               + (f" · log in to channels again: {', '.join(result['channels'])}" if result["channels"] else "")
               + (f" · model keys: {', '.join(result['model_keys'])}" if result["model_keys"] else ""))
        return 0
    if command == "retire":
        identity = Identity(args.id, create=False)
        state.check_here(identity.directory)
        if not args.yes and interactive():
            print(f"Retire {identity.id} ({identity.name}) on this computer? It stops here, and opening it here "
                  "says it has moved. [y/N] ", end="", file=sys.stderr, flush=True)
            if input().strip().lower() not in ("y", "yes"):
                return 1
        result = take.retire(identity)
        _print(args, result, "✓ stopped · opening it here says it has moved")
        return 0
    if command == "unretire":
        identity = Identity(state.resolve(args.id, allow_retired=True), create=False)
        result = take.unretire(identity)
        label = (f"✓ {identity.id} ({identity.name}) re-enabled on this computer"
                 if result["was_retired"]
                 else f"✓ {identity.id} ({identity.name}) is already active")
        _print(args, result, label)
        return 0
    result = take.import_from(args.kind, args.folder, id=args.new_id)
    _print(args, result, f"✓ new identity {result['identity']} ({result['name']}) from {args.kind}: "
           f"{result['memory_entries']} memory entries, {len(result['skills'])} skills (proposed); "
           f"no channel tokens or keys\n  {result['suggest']}")
    return 0


def usage(arguments=None):
    """harness usage: what an identity's model calls cost today and this week, and its limits."""
    parser = argparse.ArgumentParser(prog="the-harness usage", description="What an agent identity spent on model calls "
                                     "today (reset at 0:00), by conversation and task, and its daily limits")
    parser.add_argument("--identity", help="the identity (default: the current one, the-harness agent use)")
    parser.add_argument("--range", choices=["today", "week", "month"], help="the stretch: today (default), week "
                        "(the last 7 days) or month (the last 30)")
    parser.add_argument("--from", dest="start", metavar="DAY", help="from this day (YYYY-MM-DD) instead of a range")
    parser.add_argument("--to", dest="end", metavar="DAY", help="to this day (default: today)")
    parser.add_argument("--week", action="store_true", help="the same as --range week")
    parser.add_argument("--raise-today", type=float, metavar="DOLLARS", help="today's budget becomes DOLLARS; "
                        "tomorrow it is the setting again")
    parser.add_argument("--budget", type=float, metavar="DOLLARS", help="this identity's daily budget from now on "
                        "(agent.daily_budget for this identity)")
    parser.add_argument("--calls", type=int, metavar="N", help="this identity's daily calls without a price "
                        "(agent.daily_calls for this identity)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(arguments)
    try:
        identity = open_identity(args.identity)
        budget_ok = identity.budget_available()
        if args.budget is not None:
            identity.set_setting("daily_budget", args.budget)
        if args.calls is not None:
            identity.set_setting("daily_calls", args.calls)
        account = identity.account()
        if args.raise_today is not None:
            if not budget_ok:
                raise ValueError("daily dollar budget is unavailable for ACP agents")
            account.raise_today(args.raise_today)
    except IdentityError as error:
        print(f"the-harness usage: {error}", file=sys.stderr)
        return 2
    except ValueError as error:
        print(f"the-harness usage: {error}", file=sys.stderr)
        return 2
    stretch = args.range or ("week" if args.week else "today")
    try:
        span = account.span(stretch, start=args.start, end=args.end)
    except ValueError as error:
        print(f"the-harness usage: {error}", file=sys.stderr)
        return 2
    today_data = {**account.day(), "budget_available": budget_ok}
    if args.json:
        print(json.dumps({"identity": identity.id, "budget_available": budget_ok, **span, "today": today_data,
                          **({"week": account.week()} if args.week else {})}, ensure_ascii=False, indent=2))
        return 0
    print(f"{identity.id} ({identity.name})")
    if not budget_ok:
        print(f"Today ({today_data['date']}): daily limit unavailable (ACP); {today_data['calls']} calls")
    else:
        print("\n".join(spending.report(account)))
    if span["range"] != "today":
        from harness_agent.places.chats import Chats

        with Chats(identity) as chats:
            titles = {chat: chats.meta(chat).get("title") for chat in chats.ids()}
        print("\n".join(spending.span_lines(span, titles)))
    return 0


def _parse_cdl_bindings(pairs: list[str] | None) -> dict[str, object]:
    out: dict[str, object] = {}
    for raw in pairs or ():
        if "=" not in raw:
            raise ValueError(f"--bind expects KEY=VALUE, got {raw!r}")
        k, v = raw.split("=", 1)
        k = k.strip()
        v_s = v.strip()
        if not k:
            raise ValueError(f"empty binding key in {raw!r}")
        low = v_s.lower()
        if low == "true":
            out[k] = True
        elif low == "false":
            out[k] = False
        elif v_s.isdigit() or (v_s.startswith("-") and v_s[1:].isdigit()):
            out[k] = int(v_s)
        else:
            out[k] = v_s
    return out


def cdl_main(arguments=None, *, prog: str = "the-harness cdl") -> int:
    """harness cdl: validate, import, or export CDL-Core (.cdl) behavior specifications."""
    from harness_agent.tree import cdl_codec

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="output JSON")

    parser = argparse.ArgumentParser(prog=prog, description="CDL protocol codec: validate, import, export")
    sub = parser.add_subparsers(dest="subcommand")

    p_val = sub.add_parser("validate", parents=[common], help="validate a .cdl file (and optionally run bounded closed-world check)")
    p_val.add_argument("file", type=Path, help="path to .cdl file")
    p_val.add_argument("--closed-world", action="store_true", help="run optional bounded closed-world symbolic pre-verifier")
    p_val.add_argument("--goal", help="override goal expression for --closed-world")
    p_val.add_argument("--behavior", help="verify a specific behavior in --closed-world mode")
    p_val.add_argument("--bind", action="append", default=[], metavar="KEY=VAL", help="parameter binding for --behavior (repeatable)")
    p_val.add_argument("--max-width", type=int, default=2, help="max Iterative Widening width (default: 2)")
    p_val.add_argument("--max-depth", type=int, default=8, help="max search depth (default: 8)")

    p_imp = sub.add_parser("import", parents=[common], help="import a .cdl file into Harness skills and Behavior Tree")
    p_imp.add_argument("file", type=Path, help="path to .cdl file")
    p_imp.add_argument("--identity", "--agent", dest="identity", help="target identity id")
    p_imp.add_argument("--dir", dest="output_dir", type=Path, help="standalone output directory instead of an identity")
    p_imp.add_argument("--dry-run", action="store_true", help="validate and compile without writing files")
    p_imp.add_argument("--no-bt", action="store_true", help="skip mounting the compiled Behavior Tree subtree")
    p_imp.add_argument("--no-programs", action="store_true", help="emit SKILL.md without program.py/test.py skeletons")
    p_imp.add_argument("--parent", default="awake_own", help="Behavior Tree parent node (default: awake_own)")
    p_imp.add_argument("--domain", help="override domain name")

    p_exp = sub.add_parser("export", parents=[common], help="export Harness skills and custom Behavior Tree subtrees to .cdl")
    p_exp.add_argument("--identity", "--agent", dest="identity", help="source identity id")
    p_exp.add_argument("--dir", dest="source_dir", type=Path, help="standalone directory holding skills/ instead of an identity")
    p_exp.add_argument("-o", "--output", type=Path, help="write exported .cdl to this file")
    p_exp.add_argument("--domain", help="domain name in exported .cdl")
    p_exp.add_argument("--no-bt", action="store_true", help="export skills only, without custom BT subtrees")

    args = parser.parse_args(arguments)
    if not args.subcommand:
        parser.print_help()
        return 2

    if args.subcommand == "validate":
        path: Path = args.file
        if not path.is_file():
            err_msg = f"file not found: {path}"
            if args.json:
                print(json.dumps({"ok": False, "error": err_msg}, ensure_ascii=False, indent=2))
            else:
                print(f"{prog}: {err_msg}", file=sys.stderr)
            return 1
        source = path.read_text(encoding="utf-8")
        res = cdl_codec.validate_cdl(source)
        payload = res.to_dict()
        payload["file"] = str(path)
        if not res.ok:
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                for diag in res.errors:
                    print(diag.format(str(path)), file=sys.stderr)
            return 1
        cw_result = None
        if args.closed_world:
            try:
                binds = _parse_cdl_bindings(args.bind)
            except ValueError as exc:
                print(f"{prog}: {exc}", file=sys.stderr)
                return 2
            cw_result = cdl_codec.verify_closed_world(
                res.program,
                goal=args.goal,
                behavior=args.behavior,
                bindings=binds if args.behavior else None,
                max_width=max(1, int(args.max_width)),
                max_depth=max(1, int(args.max_depth)),
            )
            payload["closed_world"] = cw_result.to_dict()
            if not cw_result.ok:
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    for fail in cw_result.failures:
                        print(f"{path}: [{fail.get('code', 'E_CLOSED_WORLD')}] {fail.get('message', '')}", file=sys.stderr)
                return 1
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            s = payload["summary"] or {}
            line = (
                f"ok  {path}  domain={s.get('domain')}  "
                f"behaviors={len(s.get('behaviors') or ())}  "
                f"controllers={len(s.get('controllers') or ())}  "
                f"features={len(s.get('features') or ())}"
            )
            if cw_result is not None:
                line += f"  closed_world=verified  steps={len(cw_result.plan)}"
            print(line)
        return 0

    if args.subcommand == "import":
        path = args.file
        if not path.is_file():
            err_msg = f"file not found: {path}"
            if args.json:
                print(json.dumps({"ok": False, "error": err_msg}, ensure_ascii=False, indent=2))
            else:
                print(f"{prog}: {err_msg}", file=sys.stderr)
            return 1
        try:
            target_id = None
            if not args.dry_run and args.output_dir is None:
                target_id = open_identity(args.identity)
            res = cdl_codec.import_cdl(
                path,
                identity=target_id,
                output_dir=args.output_dir,
                dry_run=bool(args.dry_run),
                generate_programs=not bool(args.no_programs),
                mount_bt=not bool(args.no_bt),
                parent=str(args.parent),
                domain=args.domain,
            )
        except (IdentityError, ValueError, RuntimeError) as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"{prog}: {exc}", file=sys.stderr)
            return 1
        if not res.get("ok"):
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                for err_d in res.get("errors") or ():
                    print(f"{path}:{err_d['line']}:{err_d['column']} [{err_d['code']}] {err_d['message']}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            mode_tag = "dry-run" if res.get("dry_run") else "imported"
            skills_list = res.get("skills") or []
            holes = res.get("unbound_achieve_holes") or []
            bt_cnt = len(res.get("bt_ops") or []) if res.get("dry_run") or res.get("output_dir") else int(res.get("bt_node_count") or 0)
            print(
                f"{mode_tag}  domain={res.get('domain')}  "
                f"skills={len(skills_list)}  bt_nodes={bt_cnt}  achieve_holes={len(holes)}"
            )
        return 0

    if args.subcommand == "export":
        try:
            target_id = None
            if args.source_dir is None:
                target_id = open_identity(args.identity)
            cdl_text = cdl_codec.export_cdl(
                identity=target_id,
                source_dir=args.source_dir,
                domain=args.domain,
                include_bt=not bool(args.no_bt),
            )
            val = cdl_codec.validate_cdl(cdl_text)
        except (IdentityError, ValueError, OSError) as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"{prog}: {exc}", file=sys.stderr)
            return 1
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(cdl_text, encoding="utf-8")
            if args.json:
                print(json.dumps({"ok": val.ok, "output": str(args.output), "summary": val.to_dict()["summary"]}, ensure_ascii=False, indent=2))
            else:
                s = val.to_dict()["summary"] or {}
                print(f"exported  {args.output}  domain={s.get('domain')}  behaviors={len(s.get('behaviors') or ())}")
        else:
            if args.json:
                print(json.dumps({"ok": val.ok, "cdl": cdl_text, "summary": val.to_dict()["summary"]}, ensure_ascii=False, indent=2))
            else:
                sys.stdout.write(cdl_text)
        return 0 if val.ok else 1

    return 2
