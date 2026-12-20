"""What the agent package gives the session host and the core's frontends (the core calls
these by name, harness/extensions.py, and imports nothing of this package):

    api        /api/agent/dialogue, /api/agent/memory, /api/agent/identities,
               /api/agent/identity (new, use, rename, delete); the life of each identity:
               /api/agent/life (status), /api/agent/chats (the list; rename, pin, archive,
               delete), /api/agent/chat (its record after a number, and the reply being
               written), /api/agent/say (into the one queue), /api/agent/queue (what waits
               in a chat: edit, remove, clear, send_now, resume), /api/agent/stop (the turn
               in progress), /api/agent/opened, /api/agent/new_chat, /api/agent/pause,
               /api/agent/resume, /api/agent/places (connect, disconnect)
    background the resident life of every identity (life.Service): keeps the host up
    identity   the identity a terminal chat runs as (harness --identity)
    Ghost / Agent  harness.sdk.Ghost (alias harness.sdk.Agent)"""
import time

from harness.sdk import Host, Problem
from harness_agent.memory import state
from harness_agent.cli import model
from harness_agent.sdk import Agent, Ghost  # noqa: F401  (harness.sdk.Ghost / harness.sdk.Agent)
from harness_agent.memory.state import Identity
from harness_agent.places.chats import INTERNAL_CHATS, MAIN, compact_commons_reactions, commons_reaction_segment
from harness_agent.runtime.session import Session

# Transparent HTTP/SSE API prefix alias: /api/ghost/* routes to the exact same handlers as /api/agent/*.
api_aliases = ("ghost",)


def _identity(body, *, allow_retired: bool = False):
    # Nobody to ask over HTTP: with several identities a frontend names one.
    name = body.get("identity")
    return Identity(
        state.resolve(name[0] if isinstance(name, list) else name, allow_retired=allow_retired),
        create=False,
    )


def elsewhere() -> list:
    """The agents of other products on this computer that can be brought over (take.py)."""
    from harness_agent.identity.take import found_elsewhere

    return found_elsewhere()


def bring_over(kind: str) -> dict:
    """A new identity from one of them: persona, memory and skills, never its tokens or keys."""
    from harness_agent.identity.take import import_from

    return import_from(str(kind))


def background(server):
    from harness_agent.runtime.life import Service

    return Service(server)


def _life(server, body):
    service = (getattr(server, "background", None) or {}).get("agent")
    if service is None:
        problems = server.problems() if hasattr(server, "problems") else {}
        reason = problems.get("agent") if isinstance(problems, dict) else None
        what = (f"the agent's life does not run in this session host ({reason})"
                if reason else "the agent's life does not run in this session host")
        raise Problem(what, "the-harness host restart starts it; "
                      "the-harness doctor says what is missing", code="no_life")
    return service.life(_identity(body).id)


def recover(server, body):
    """POST {identity?, diagnose?}: deterministically self-heal corrupt runtime state and
    restart the agent background service in-process; when `diagnose` is true and the
    service is still down, run a bounded Life-free agent diagnosis/repair turn."""
    from harness_agent.runtime.recover import recover_host

    ident = body.get("identity")
    if isinstance(ident, list):
        ident = ident[0] if ident else None
    return recover_host(server, identity=ident, diagnose=bool(body.get("diagnose")))


def dialogue(server, body):
    """One turn in a chat of the identity (the main conversation by default): through its life
    when the host runs it, so every frontend shares one queue."""
    if (getattr(server, "background", None) or {}).get("agent") is not None:
        life = _life(server, body)
        chat = body.get("session") or body.get("chat") or "main"
        result = life.say(chat, body["text"], wait=True, timeout=float(body.get("timeout") or 900)) or {}
        if result.get("error") or result.get("asleep"):
            raise ValueError(result.get("error") or result.get("asleep"))
        return {"identity": life.identity.id, "session": chat, "answer": result.get("answer"),
                **({"interrupted": result["interrupted"]} if result.get("interrupted") else {}),
                **({"removed": True} if result.get("removed") else {})}
    identity = _identity(body)
    identity.live()
    session = Session(identity, model(body.get("model")), session=body.get("session"))
    try:
        return {"identity": identity.id, "session": session.id, "answer": session.turn(body["text"])}
    finally:
        session.close()


def memory(server, body):
    return _identity(body).memory()


def identities(server, body):
    state.first()
    return Agent.list()


def _close_life(server, ident_id: str) -> None:
    service = (getattr(server, "background", None) or {}).get("agent")
    if service is None:
        return
    if hasattr(service, "close_life"):
        service.close_life(ident_id)
        return
    live = service.lives.pop(ident_id, None)
    if live is not None and live.alive:
        live.close()


def _detach_commons(server, ident_id: str) -> None:
    service = (getattr(server, "background", None) or {}).get("agent")
    if service is None:
        return
    space = getattr(service, "_commons", None)
    if space is None:
        return
    if hasattr(space, "unregister_feed_listener"):
        space.unregister_feed_listener(ident_id)
    if hasattr(space, "unregister_member"):
        space.unregister_member(ident_id)


def _is_untouched_default(ident_id: str) -> bool:
    from harness_agent.places.chats import Chats

    if ident_id != "default":
        return False
    folder = state.agents_root() / "default"
    if not folder.is_dir():
        return False
    places_file = folder / "places.json"
    if places_file.is_file():
        places = state.read(places_file, [])
        if places:
            return False
    mem_dir = folder / "memory"
    if mem_dir.is_dir() and any(mem_dir.glob("*.md")):
        return False
    sessions_dir = folder / "sessions"
    if sessions_dir.is_dir():
        try:
            chats = Chats(Identity("default", create=False))
            try:
                if chats.has_any_activity():
                    return False
            finally:
                chats.close()
        except Exception:
            pass
    return True


def _decode_avatar_png(raw_b64) -> bytes | None:
    import base64

    if not raw_b64:
        return None
    text = str(raw_b64).strip()
    if "," in text and text.lower().startswith("data:"):
        text = text.split(",", 1)[1]
    try:
        blob = base64.b64decode(text, validate=True)
    except Exception:
        raise Problem("invalid avatar image encoding", "upload a PNG, JPEG or WebP image", code="invalid_avatar") from None
    if len(blob) > 2 * 1024 * 1024 or not blob.startswith(b"\x89PNG\r\n\x1a\n"):
        raise Problem("avatar must be a PNG image under 2 MB", "choose a smaller image", code="invalid_avatar")
    return blob


def avatar(server, body):
    """GET {identity}: serve `agents/<id>/avatar.png` as image/png (404 when none).
    POST {identity, avatar_preset?, avatar_png_b64?, clear?}: update preset ghost or uploaded PNG."""
    from http import HTTPStatus
    import json as _json

    is_write = any(k in body for k in ("avatar_preset", "avatar_png_b64", "clear"))
    target = _identity(body, allow_retired=not is_write)
    if is_write:
        if body.get("clear"):
            target.clear_avatar()
        if body.get("avatar_preset"):
            target.set_avatar_preset(
                str(body["avatar_preset"]),
                clear_custom=not bool(body.get("avatar_png_b64")),
            )
        if body.get("avatar_png_b64"):
            blob = _decode_avatar_png(body.get("avatar_png_b64"))
            if blob is not None:
                target.save_avatar_png(blob)
        return {"identity": target.id, **target.avatar_info()}

    avatar_path = target.directory / "avatar.png"
    if not avatar_path.is_file() or avatar_path.is_symlink():
        payload = _json.dumps({"error": "avatar not found"}).encode("utf-8")

        def _missing(handler):
            handler._send(HTTPStatus.NOT_FOUND, payload, "application/json; charset=utf-8",
                          [("X-Content-Type-Options", "nosniff")])

        return _missing
    data = avatar_path.read_bytes()
    headers = [
        ("X-Content-Type-Options", "nosniff"),
        ("Cache-Control", "private, max-age=3600"),
    ]

    def _serve(handler):
        handler._send(HTTPStatus.OK, data, "image/png", headers)

    return _serve


def presets(server, body):
    """GET: SSOT presets catalog (8 cute ghost avatars, proactivity modes, base styles,
    3-way characteristics, trait tags, defaults, global owner_name).
    POST actions:
    - `synthesize`: synthesize a SOUL.md draft from `{spec, name?, lang?, custom_text?, custom_lines?}`.
    - `inspect`: detect whether an identity's (or raw text's) SOUL.md uses standard generated lines.
    - `apply`: update an existing identity's SOUL.md and `agent.proactive` (enforcing explicit
      `confirm_overwrite=True` whenever custom lines would be replaced)."""
    from harness_agent.identity import presets as presets_mod

    action = _one(body.get("action"))
    if action == "synthesize":
        spec = body.get("spec") if isinstance(body.get("spec"), dict) else {}
        extra_text = str(body.get("custom_text") or "")
        extra_lines = body.get("custom_lines") if isinstance(body.get("custom_lines"), list) else None
        return {
            "soul": presets_mod.synthesize_soul(
                spec,
                name=str(body.get("name") or ""),
                lang=str(body.get("lang") or "zh"),
                extra_text=extra_text,
                extra_lines=extra_lines,
            )
        }
    if action == "inspect":
        lang = str(_one(body.get("lang")) or "zh")
        if body.get("text") is not None and not _one(body.get("identity")):
            raw_text = str(body.get("text") or "")
            proactive = str(_one(body.get("proactive")) or "").strip() or None
            parsed = presets_mod.parse_soul(raw_text, current_proactive=proactive, lang=lang)
            return {**parsed, "raw_text": raw_text, "proactive": proactive or "on"}
        target = _identity(body, allow_retired=True)
        soul_path = target.directory / "SOUL.md"
        raw_text = soul_path.read_text(encoding="utf-8") if soul_path.is_file() else ""
        current_proactive = str(target.settings().get("proactive") or "on")
        parsed = presets_mod.parse_soul(raw_text, current_proactive=current_proactive, lang=lang)
        return {
            **parsed,
            "identity": target.id,
            "name": target.name,
            "raw_text": raw_text,
            "proactive": current_proactive,
        }
    if action == "apply":
        from harness.sdk import atomic_write

        target = _identity(body, allow_retired=True)
        req_lang = _one(body.get("lang"))
        soul_path = target.directory / "SOUL.md"
        raw_before = soul_path.read_text(encoding="utf-8") if soul_path.is_file() else ""
        current_proactive = str(target.settings().get("proactive") or "on")
        before = presets_mod.parse_soul(
            raw_before,
            current_proactive=current_proactive,
            lang=str(req_lang or "zh"),
        )
        normalize = bool(body.get("normalize"))
        keep_custom = bool(body.get("keep_custom", not normalize))
        confirm_overwrite = bool(body.get("confirm_overwrite"))
        if before["status"] == "custom" and not confirm_overwrite:
            raise Problem(
                "Custom SOUL.md requires confirmation before normalizing",
                "Review the replacement and confirm before saving.",
                code="confirm_required",
            )
        if before["status"] == "mixed" and not keep_custom and not confirm_overwrite:
            raise Problem(
                "Replacing custom lines in SOUL.md requires confirmation",
                "Keep custom lines or confirm normalization before saving.",
                code="confirm_required",
            )

        spec = body.get("spec") if isinstance(body.get("spec"), dict) else None
        effective_lang = str(
            req_lang if req_lang else (before["lang"] if before["status"] in ("standard", "mixed") else "zh")
        )
        soul_override = body.get("soul")
        if isinstance(soul_override, str):
            final_soul = soul_override
        else:
            if body.get("name") is not None:
                name_val = str(body.get("name") or "")
            elif before["status"] in ("standard", "mixed"):
                name_val = before["detected_name"]
            else:
                name_val = "" if (target.name == "default" and target.id == "default") else target.name
            extra_text = before["custom_text"] if (keep_custom and before["has_custom_lines"]) else ""
            final_soul = presets_mod.synthesize_soul(
                spec or before["spec"],
                name=name_val,
                lang=effective_lang,
                extra_text=extra_text,
            )

        if final_soul.strip():
            state.write_persona_md(target.directory, "SOUL.md", final_soul)
        else:
            atomic_write(soul_path, state.TEMPLATES["SOUL.md"])

        proactive_mode = (spec or {}).get("proactive_mode") or _one(body.get("proactive_mode"))
        if proactive_mode:
            target.set_setting("proactive", presets_mod.proactive_setting_for(str(proactive_mode)), "agent")
        elif _one(body.get("proactive")) in ("on", "learn_only", "off"):
            target.set_setting("proactive", str(_one(body.get("proactive"))), "agent")

        written = soul_path.read_text(encoding="utf-8") if soul_path.is_file() else ""
        updated_proactive = str(target.settings().get("proactive") or "on")
        return {
            "ok": True,
            "identity": target.id,
            "name": target.name,
            "proactive": updated_proactive,
            "soul": written,
            "parsed": presets_mod.parse_soul(written, current_proactive=updated_proactive, lang=effective_lang),
        }
    return presets_mod.catalog_payload()


def _extract_init_settings(body: dict) -> dict:
    init_settings = dict(body.get("settings") or {}) if isinstance(body.get("settings"), dict) else {}
    for short, full in (("model", "agent.model"),
                        ("reasoning_effort", "agent.reasoning_effort"),
                        ("model_options", "agent.model_options"),
                        ("daily_budget", "agent.daily_budget"),
                        ("daily_calls", "agent.daily_calls"), ("reserve", "agent.reserve"),
                        ("proactive", "agent.proactive"), ("learning_mode", "learning.mode"),
                        ("workspace_path", "agent.workspace_path"),
                        ("workspace_quota_mb", "agent.workspace_quota_mb"),
                        ("improvement_program", "agent.improvement_program")):
        if body.get(short) not in (None, "", {}):
            init_settings[full] = body[short]
    return init_settings


def _apply_identity_settings(target: Identity, init_settings: dict) -> None:
    from harness.sdk import check_setting, settings_schema

    for full_key, raw_value in init_settings.items():
        if raw_value is None or raw_value == "":
            continue
        section_name, dot, key = str(full_key).partition(".")
        if not dot:
            section_name, key = "agent", section_name
        spec = (settings_schema.get(section_name) or {}).get(key)
        if spec is None or spec.scope != "identity":
            continue
        checked = check_setting(section_name, key, raw_value)
        target.set_setting(key, checked, section_name=section_name)


def _orient_after_setup(server, target_id: str, *, proactive: str | None) -> None:
    service = (getattr(server, "background", None) or {}).get("agent")
    if service is None:
        return
    try:
        live = service.life(target_id)
    except Exception:
        return
    # Clear any pre-onboarding cached main session so fresh SOUL.md/USER.md/proactive take effect.
    old_sess = live.sessions.pop("main", None)
    if old_sess is not None:
        try:
            old_sess.close()
        except Exception:
            pass
    if proactive == "on" or live.identity.settings().get("proactive") == "on":
        try:
            live.trigger_initial_orientation()
        except Exception:
            pass


def identity_change(server, body):
    """POST {action: new | use | rename | delete | setup, id, name?, from?, new_id?,
    soul?, user?, owner_name?, avatar_preset?, avatar_png_b64?, ...}:
    what harness agent new, use, rename, delete and first-run setup do; returns the identities after it."""
    import time as _time
    from harness_agent.identity import presets as presets_mod

    action, name = body.get("action"), body.get("id")
    owner_name = str(body.get("owner_name") or "").strip()
    user_body = str(body.get("user") or "").strip()
    lang = str(body.get("lang") or "zh")
    if owner_name:
        presets_mod.save_owner_profile(owner_name)
    combined_user = (
        user_body if (user_body and (not owner_name or owner_name in user_body))
        else presets_mod.format_user_md(owner_name, user_body, lang=lang)
    )
    avatar_preset = str(body.get("avatar_preset") or "").strip() or None
    avatar_bytes = _decode_avatar_png(body.get("avatar_png_b64"))

    if action == "new":
        init_settings = _extract_init_settings(body)
        created = state.create(
            name,
            display=body.get("name"),
            source=body.get("from") or None,
            clone=body.get("clone") if isinstance(body.get("clone"), dict) else None,
            settings=init_settings or None,
            soul=body.get("soul"),
            user=combined_user or None,
            avatar_preset=avatar_preset,
            avatar_bytes=avatar_bytes,
            access_mode=body.get("access_mode"),
        )
        if body.get("name") or body.get("soul") or combined_user:
            state.save(created.directory / "named.json", {"at": _time.time(), "source": "new"})
        _orient_after_setup(server, created.id, proactive=str(init_settings.get("agent.proactive") or ""))
    elif action == "use":
        state.use(name)
    elif action == "rename":
        target = Identity(name, create=False)
        target.rename(body.get("name"))
        state.save(target.directory / "named.json", {"at": _time.time(), "source": "rename"})
    elif action == "delete":
        _close_life(server, name)
        state.delete(name)
        _detach_commons(server, name)
    elif action == "setup":
        cur_id = str(name or state.resolve()).strip()
        display = str(body.get("name") or "").strip()
        new_id = str(body.get("new_id") or "").strip()
        soul = str(body.get("soul") or "").strip()
        init_settings = _extract_init_settings(body)
        if new_id and new_id != cur_id:
            state.identifier(new_id)
            target = state.create(
                new_id,
                display=display or new_id,
                source=body.get("from") or None,
                clone=body.get("clone") if isinstance(body.get("clone"), dict) else None,
                settings=init_settings or None,
                soul=soul or None,
                user=combined_user or None,
                avatar_preset=avatar_preset,
                avatar_bytes=avatar_bytes,
            )
            state.use(new_id)
            if _is_untouched_default(cur_id):
                _close_life(server, cur_id)
                state.delete(cur_id)
                _detach_commons(server, cur_id)
        else:
            target = Identity(cur_id, create=False)
            if display:
                target.rename(display)
            if soul:
                state.write_persona_md(target.directory, "SOUL.md", soul)
            if combined_user:
                state.write_persona_md(target.directory, "USER.md", combined_user)
            if avatar_preset:
                target.set_avatar_preset(avatar_preset, clear_custom=avatar_bytes is None and bool(body.get("clear_avatar")))
            if avatar_bytes is not None:
                target.save_avatar_png(avatar_bytes)
            if init_settings:
                _apply_identity_settings(target, init_settings)
        if display or new_id or soul or combined_user or avatar_preset or avatar_bytes is not None:
            state.save(target.directory / "named.json", {"at": _time.time(), "source": "onboarding"})
        if "autostart" in body and body.get("autostart") is not None:
            app_obj = getattr(server, "app", None)
            if app_obj is not None and hasattr(app_obj, "settings"):
                try:
                    app_obj.settings.update({"agent": {"autostart": bool(body.get("autostart"))}})
                except Exception:
                    pass
        _orient_after_setup(server, target.id, proactive=str(init_settings.get("agent.proactive") or ""))
    else:
        raise Problem(f"no action {action!r} for identities",
                      "the actions are new, use, rename, delete and setup", code="no_action")
    return Agent.list()


def usage(server, body):
    """GET {range: today | week | month} (or {from, to}: days YYYY-MM-DD): what an identity
    spent over that stretch (spending.Account.span), split by conversation (`by_chat`) and by
    what else it was for (`by_task`: tasks, learning), with `today`: today's budget and what
    is left of it. POST {raise_today: dollars} raises today's limit only."""
    from harness_agent.places.chats import Chats

    identity = _identity(body)
    account = identity.account()
    budget_ok = identity.budget_available()
    if body.get("raise_today") is not None and not isinstance(body.get("raise_today"), list):
        if not budget_ok:
            raise Problem(
                "daily dollar budget is unavailable for ACP agents",
                "switch this identity to an API model to configure a daily dollar limit",
                code="budget_unavailable",
            )
        try:
            account.raise_today(float(body["raise_today"]))
        except (ValueError, TypeError) as error:
            limit = account.limits()["daily_budget"]
            fix = (f"give an amount above ${limit:.2f}; the limit of every day is the setting agent.daily_budget"
                   if limit > 0 else "no daily limit is set; set agent.daily_budget to add one")
            raise Problem(str(error) if isinstance(error, ValueError) and "budget" in str(error)
                          else "today's limit is a number of dollars",
                          fix, code="budget_not_raised") from None
    start, end = _one(body.get("from")), _one(body.get("to"))
    span = account.span(_one(body.get("range")) or "today", start=start, end=end)
    with Chats(identity) as chats:
        known = set(chats.ids())
        by_chat, by_task = [], []
        for source in span.pop("by_source"):
            if source["kind"] == "chat":
                by_chat.append({"chat": source["id"], "there": source["id"] in known,
                                "title": chats.meta(source["id"]).get("title") if source["id"] in known else source["id"],
                                **{key: source[key] for key in ("cost_usd", "plan_usd", "calls", "seconds", "last")}})
            else:
                if not source.get("title") and source["id"] in known:
                    source["title"] = chats.meta(source["id"]).get("title")  # learning from that chat
                by_task.append({key: source[key] for key in ("kind", "id", "title", "whose", "cost_usd", "plan_usd", "calls",
                                                             "seconds", "last")})
    today = {**account.day(), "budget_available": budget_ok}
    return {"identity": identity.id, "budget_available": budget_ok, **span, "by_chat": by_chat, "by_task": by_task,
            "today": today, **({"week": account.week()} if _one(body.get("week")) else {})}


def life(server, body):
    """The identity's life: alive, paused, busy chats, places."""
    return _life(server, body).status()


def agent_state(server, body):
    """GET /api/agent/state: SSOT live resident Life snapshot (including unified `world`)."""
    found = _life(server, body)
    chat_id = str(_one(body.get("chat")) or MAIN).strip() or MAIN
    return found.state_snapshot(chat=chat_id)


def world(server, body):
    """GET /api/agent/world: SSOT read-only unified WorldEngine snapshot."""
    found = _life(server, body)
    return found.world.snapshot(agent_id=found.identity.id)


def _flag(value) -> bool:
    return str(_one(value) or "").strip().lower() in ("1", "true", "yes", "on")


def chats(server, body):
    """GET {archived: 0 | 1, q}: the list (the main conversation, the pinned, then the newest
    first; `archived` 1: the archived ones instead; `q`: those whose title or words hold that
    text). POST {action: rename | pin | unpin | archive | unarchive | delete | model | place,
    chat, title, model, place, isolation}: the list after it (model: the chat uses that entry
    of the model list from its next turn on; null: the identity's again. place: a chat the
    owner started works in that connected place, `isolation` "worktree" in an isolated copy
    of the project; null: nowhere in particular)."""
    found = _life(server, body)
    action = _one(body.get("action"))
    rewound = None
    if action:
        rewound = found.chat_change(_one(body.get("chat")), action, title=body.get("title"), model=body.get("model"),
                                    effort=body.get("effort"), model_options=body.get("model_options"),
                                    place=body.get("place"), isolation=body.get("isolation"),
                                    base_branch=body.get("base_branch"), worktree_path=body.get("worktree_path"),
                                    mode=body.get("mode"), seq=body.get("seq"),
                                    restore_files=bool(body.get("restore_files")))
    archived = body.get("archived")
    return {"identity": found.identity.id,
            "chats": found.chats.listing(busy=found.busy, pending_approvals=found.approvals.pending(),
                                         archived=archived is True or _flag(archived),
                                         q=_one(body.get("q"))),
            **({"rewound": rewound} if rewound is not None else {})}


def _live_copy(raw):
    if not isinstance(raw, dict):
        return None
    out = dict(raw)
    if isinstance(out.get("step"), dict):
        out["step"] = dict(out["step"])
    return out


def _step_sig(step):
    if step is None:
        return None
    if isinstance(step, dict):
        return (step.get("skill"), step.get("label"), step.get("since"), step.get("span_id"))
    return str(step)


def _merge_commons_room_history(found, name: str, records: list[dict], *, limit: int | None = None) -> list[dict]:
    """Merge missing historical Commons room messages from the shared CommonsSpace SSOT
    into a Commons room chat's initial record list (read-only, without mutating events.jsonl)."""
    space = getattr(found, "commons_space", None)
    room_of = getattr(found, "_commons_room_of", None)
    if space is None or not callable(room_of):
        return records
    room = room_of(name)
    if not room:
        return records
    try:
        room_data = space.read_room(room, limit=0)
    except Exception:
        return records
    messages = room_data.get("messages") or []
    if not messages:
        return records
    seen_ids: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        cid = rec.get("commons_id")
        if cid:
            seen_ids.add(str(cid))
        data = rec.get("data")
        if isinstance(data, dict) and data.get("id"):
            seen_ids.add(str(data["id"]))
    # If `records` was tail-truncated by `limit`, avoid resurrecting Commons messages
    # older than the earliest returned record.
    min_time: float | None = None
    if limit is not None and records and int(records[0].get("seq") or 0) > 1:
        min_time = float(records[0].get("time") or 0.0)
    missing_msgs = []
    for msg in messages:
        mid = str(msg.get("id") or "")
        if not mid or mid in seen_ids:
            continue
        msg_time = float(msg.get("time") or 0.0)
        if min_time is not None and msg_time < min_time:
            continue
        missing_msgs.append(msg)
    if not missing_msgs:
        return records
    room_info = room_data.get("room") or {}
    room_title = str(room_info.get("title") or room)
    identity_id = str(getattr(getattr(found, "identity", None), "id", "") or "")
    total_missing = len(missing_msgs)
    synthetic: list[dict] = []
    for offset, msg in enumerate(missing_msgs):
        mid = str(msg.get("id") or "")
        sender_id = str(msg.get("sender") or "")
        sender_name = str(msg.get("name") or sender_id)
        is_own = bool(identity_id and sender_id == identity_id)
        synthetic.append({
            "seq": -(total_missing - offset),
            "event": "event",
            "time": float(msg.get("time") or 0.0),
            "kind": "commons.message",
            "place": "commons",
            "data": {
                "chat": f"room:{room}",
                "group_name": f"#{room_title}",
                "room": room,
                "id": mid,
                "seq": msg.get("seq"),
                "from": sender_id,
                "sender": sender_id,
                "name": sender_name,
                "owner": bool(msg.get("from_owner")),
                "others": True,
                "text": str(msg.get("text") or ""),
                "time": msg.get("time"),
            },
            "commons_history": True,
            **({"own": True} if is_own else {}),
        })
    # Stable two-pointer chronological merge preserving exact order within `records`.
    merged: list[dict] = []
    i = j = 0
    while i < len(synthetic) and j < len(records):
        if float(synthetic[i].get("time") or 0.0) <= float(records[j].get("time") or 0.0):
            merged.append(synthetic[i])
            i += 1
        else:
            merged.append(records[j])
            j += 1
    if i < len(synthetic):
        merged.extend(synthetic[i:])
    if j < len(records):
        merged.extend(records[j:])
    if limit is not None and len(merged) > limit:
        # Synthetic history must not evict a real message whose cursor was already consumed.
        merged = compact_commons_reactions(merged)
        excess = len(merged) - limit
        if excess > 0:
            # Discard reaction extras, then the oldest synthetic rows. Real cursor rows stay put.
            extras = [i for i, row in enumerate(merged) if commons_reaction_segment(row) is not None]
            extras.extend(i for i, row in enumerate(merged) if row.get("commons_history"))
            victims = set(extras[:excess])
            merged = [row for i, row in enumerate(merged) if i not in victims]
    return merged


def chat(server, body):
    """GET {chat, after?, before?, all?, limit?, slim?}: cursor-paginated chat transcript and
    live reply state.
    - `before=<seq>`: fetch up to `limit` records strictly older than `before` (scroll-up history).
    - `after=<seq>`: fetch records strictly newer than `after`. Bounded Commons reads with
      background included take the first page after the cursor. Other reads keep the tail.
    - `all=1` (or `limit=0`): unbounded read (e.g. full export).
    Returns `has_more` and `oldest_seq` for standard cursor pagination; `complete` is true when
    no older records remain."""
    found = _life(server, body)
    name = _one(body.get("chat")) or "main"
    after = int(_one(body.get("after")) or 0)
    raw_before = _one(body.get("before"))
    before = int(raw_before) if (raw_before is not None and str(raw_before).strip() != "") else None
    full = body.get("all") is True or _flag(body.get("all"))
    slim = body.get("slim") is True or _flag(body.get("slim"))
    raw_bg = _one(body.get("background"))
    include_background = True if raw_bg is None or str(raw_bg).strip() == "" else _flag(raw_bg)
    raw_limit = _one(body.get("limit"))
    if full:
        limit = None
    elif raw_limit is not None and str(raw_limit).strip() != "":
        limit = int(raw_limit)
        if limit < 0:
            raise ValueError("limit must be non-negative")
        if limit == 0:
            limit = None
    else:
        limit = 500
    room_of = getattr(found, "_commons_room_of", None)
    room_page = limit is not None and callable(room_of) and bool(room_of(name))
    options = dict(after=after, before=before, limit=limit, slim=slim, include_background=include_background)
    if room_page:
        # Capture the live reply with the SQLite snapshot, not after a long room scan.
        page = found.chats.read_page(
            name, **options, commons_timeline=True, capture_live=lambda: _live_copy(found.live.get(name)),
        )
        live = page["live"]
    else:
        with found.chats.together():
            page = found.chats.read_page(name, **options)
            live = _live_copy(found.live.get(name))
    records = page["records"]
    if room_page:
        records = compact_commons_reactions(records)
    has_more = bool(page["has_more"])
    oldest_seq = page["oldest_seq"]
    newest_seq = page["newest_seq"]
    if after <= 0 and before is None:
        records = _merge_commons_room_history(found, name, records, limit=limit)
    complete = after <= 0 and before is None and not has_more
    resp = {
        "chat": name,
        "meta": found.chats.meta(name),
        "records": records,
        "live": live,
        "busy": name in (getattr(found, "busy", None) or ()),
        "stopping": bool(found.stopping(name)) if callable(getattr(found, "stopping", None)) else False,
        "has_more": has_more,
        **({"oldest_seq": oldest_seq} if oldest_seq is not None else {}),
        **({"newest_seq": newest_seq} if newest_seq is not None else {}),
        **({"complete": True} if complete else {}),
    }
    if before is None:
        resp["context"] = found.context(name)
    return resp


STREAM_LIVE_COALESCE_SEC = 0.05


def stream(server, body):
    """GET {identity, chat, after, slim?}: event-driven Server-Sent Events stream pushing chat
    records and live reply chunks. Idle timeouts emit keepalive comments without reading disk
    or acquiring Chats._lock. High-frequency pure-live text/reasoning deltas are coalesced at
    STREAM_LIVE_COALESCE_SEC while records and phase/status transitions flush immediately."""
    import json
    import time

    found = _life(server, body)
    name = _one(body.get("chat")) or "main"
    cursor = int(_one(body.get("after")) or 0)
    slim = body.get("slim") is True or _flag(body.get("slim"))

    def _serve(handler):
        nonlocal cursor
        handler.answered = True
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "keep-alive")
        handler.end_headers()
        last_live = None
        last_meta = None
        last_queue = None
        last_ctx = None
        last_bg = None
        last_ctx_payload = None
        last_ping = time.monotonic()
        last_live_emit = 0.0
        pending_live_deadline = None
        first = True
        seen_ver = found.chats.chat_version(name)
        try:
            while found.alive:
                if not first:
                    wait_timeout = (
                        max(0.0, pending_live_deadline - time.monotonic())
                        if pending_live_deadline is not None
                        else 15.0
                    )
                    changed, seen_ver = found.chats.wait_chat_change(name, seen_ver, timeout=wait_timeout)
                    if not found.alive:
                        break
                    if not changed:
                        if pending_live_deadline is None:
                            handler.wfile.write(b": keepalive\n\n")
                            handler.wfile.flush()
                            last_ping = time.monotonic()
                            continue
                        pending_live_deadline = None
                with found.chats.together():
                    if cursor <= 0 or found.chats.last_seq(name) > cursor:
                        records = found.chats.read(name, after=cursor, limit=0 if cursor > 0 else 500, slim=slim)
                    else:
                        records = []
                    live = _live_copy(found.live.get(name))
                    meta = found.chats.meta(name)
                q = found.queue(name)
                is_busy = name in found.busy
                is_stopping = bool(found.stopping(name))
                bg = found._background_status() if hasattr(found, "_background_status") else None
                bg_sig = (
                    bool(bg.get("busy")),
                    bool(bg.get("stopping")),
                    tuple((t.get("id"), t.get("kind"), t.get("target_chat")) for t in (bg.get("tasks") or ())),
                ) if isinstance(bg, dict) else None
                ctx_sum = found.context_summary(name)
                live_sig = (live.get("text"), live.get("reasoning"), live.get("job"), _step_sig(live.get("step"))) if live else None
                meta_sig = (meta.get("title"), meta.get("title_source"), meta.get("mode"), meta.get("model"))
                queue_sig = (is_busy, is_stopping, (q.get("running") or {}).get("id"), len(q.get("queued") or ()), bool(q.get("held")))
                ctx_sig = (ctx_sum.get("context_tokens"), ctx_sum.get("window"))
                urgent_changed = (
                    first
                    or bool(records)
                    or meta_sig != last_meta
                    or queue_sig != last_queue
                    or ctx_sig != last_ctx
                    or bg_sig != last_bg
                )
                live_changed = live_sig != last_live
                live_phase_changed = (
                    live_changed
                    and (
                        (live_sig is None) != (last_live is None)
                        or (live_sig is not None and last_live is not None and (
                            live_sig[2] != last_live[2]
                            or live_sig[3] != last_live[3]
                            or bool(live_sig[0]) != bool(last_live[0])
                        ))
                    )
                )
                if urgent_changed or live_phase_changed or live_changed:
                    now_m = time.monotonic()
                    coalesce_s = max(0.0, float(STREAM_LIVE_COALESCE_SEC))
                    if (
                        not urgent_changed
                        and not live_phase_changed
                        and coalesce_s > 0.0
                        and (now_m - last_live_emit) < coalesce_s
                    ):
                        pending_live_deadline = last_live_emit + coalesce_s
                        continue
                    pending_live_deadline = None
                    if records:
                        cursor = records[-1]["seq"]
                    need_full_ctx = first or bool(records) or ctx_sig != last_ctx or last_ctx_payload is None
                    if need_full_ctx:
                        last_ctx_payload = found.context(name)
                    last_live = live_sig
                    last_meta = meta_sig
                    last_queue = queue_sig
                    last_ctx = ctx_sig
                    last_bg = bg_sig
                    first = False
                    payload = {"chat": name, "meta": meta, "records": records, "busy": is_busy,
                               "stopping": is_stopping, "live": live, "context": last_ctx_payload, "queue": q,
                               **({"background": bg} if isinstance(bg, dict) else {})}
                    handler.wfile.write(f"event: chat\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8"))
                    handler.wfile.flush()
                    last_ping = now_m
                    last_live_emit = now_m
                elif time.monotonic() - last_ping >= 15.0:
                    pending_live_deadline = None
                    handler.wfile.write(b": keepalive\n\n")
                    handler.wfile.flush()
                    last_ping = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    return _serve


def compact(server, body):
    """POST {chat, instructions, wait}: compact the chat's context now (the summary follows
    `instructions`): {compacted, messages, summary, chat}; `wait` false: {queued, chat}."""
    found = _life(server, body)
    return found.compact(_one(body.get("chat")) or "main", str(body.get("instructions") or ""),
                         wait=body.get("wait", True) is not False)


def queue(server, body):
    """GET {chat}: the owner's messages that wait in the chat, what runs there and whether the
    queue is held; POST {chat, action: edit | remove | clear | send_now | resume, id, text}:
    the queue after it."""
    found = _life(server, body)
    name = _one(body.get("chat")) or "main"
    action = _one(body.get("action"))
    if action:
        return found.queue_change(name, action, id=body.get("id"), text=body.get("text"))
    return found.queue(name)


def stop(server, body):
    """POST {chat, hold, force}: stop the turn in progress there ({stopped, stopping, forced,
    queued, held}); with `hold` the messages that wait stay until the queue is resumed; with
    `force` escalates to force-stopping a wedged kernel or ACP session."""
    found = _life(server, body)
    return found.stop(
        _one(body.get("chat")) or "main",
        hold=body.get("hold") is True or _flag(body.get("hold")),
        force=body.get("force") is True or _flag(body.get("force")),
    )


def background_stop(server, body):
    """POST {identity, force?}: stop active/queued background maintenance tasks (quiet review /
    dreaming consolidation) across both ACP maintenance lane and HTTP learning threads."""
    found = _life(server, body)
    return found.stop_background(
        force=body.get("force") is True or _flag(body.get("force")),
    )


def say(server, body):
    """POST {chat, text, files}: the owner's words join the identity's one queue; answered in
    the record. `files`: ids of attachments of that chat (attach), given to the model with
    the message."""
    found = _life(server, body)
    text = body["text"]
    if body.get("place"):
        # The composer's choice of where the work is done (the main conversation's picker).
        text = f"{text}\n\n(Work in the place {body['place']}.)"
    return found.say(body.get("chat") or "main", text, wait=bool(body.get("wait")), files=body.get("files") or (), client_id=body.get("client_id"))


def steer(server, body):
    """POST {chat, text, files}: deliver a live mid-turn message directly into the running
    chat brain without killing active programs; falls back to queuing if idle."""
    found = _life(server, body)
    return found.steer(body.get("chat") or "main", body["text"], files=body.get("files") or (), client_id=body.get("client_id"))


def attach(server, body):
    """POST {chat, name, type, data}: keep a file (`data`: its content in base64) for a message
    of the chat: {id, name, size, type}. say's `files` names it."""
    import base64
    import binascii

    found = _life(server, body)
    try:
        content = base64.b64decode(str(body.get("data") or ""), validate=True)
    except (binascii.Error, ValueError):
        raise Problem("the file did not arrive whole", "attach it again", code="attachment_data") from None
    row = found.chats.attach(body.get("chat") or "main", body.get("name"), content, body.get("type"))
    return {key: row[key] for key in ("id", "name", "mime", "type", "size", "url")}


# Bytes a request to a route of this package may send (the default is 1 MB): a file in base64.
api_limits = {"attach": 28 * 1024 * 1024, "take": 64 * 1024 * 1024}


def opened(server, body):
    _life(server, body).chats.opened(body.get("chat") or "main", body.get("through"))
    return {"ok": True}


def new_chat(server, body):
    """POST {title, place, isolation, mode, model, effort, model_options, parent_chat, fork, fork_from_seq, prompt}:
    a new chat (or nested sub-window when `parent_chat` is set); with `place` it works there from
    the start (Life.work_in: a connected folder, browser or desktop; `isolation` "worktree": in an
    isolated copy of the project); `mode` is auto, plan, ask or full."""
    found = _life(server, body)
    parent_chat = str(body.get("parent_chat") or "").strip() or None
    if parent_chat:
        if parent_chat not in found.chats.ids():
            raise Problem(f"no parent chat {parent_chat!r}", "choose an existing conversation", code="no_chat")
        if found.scope(parent_chat).domain != "private":
            raise Problem("cannot nest a private sub-window under an external chat",
                          "start a standalone conversation instead", code="invalid_parent")
    fork = bool(body.get("fork") or body.get("spawn_mode") == "fork" or body.get("fork_from_seq") is not None)
    fork_source = str(body.get("fork_from_chat") or parent_chat or "").strip() or None
    fork_seq = body.get("fork_from_seq")
    if fork and not fork_source:
        raise Problem("fork requires parent_chat or fork_from_chat", "choose a conversation to fork from", code="no_chat")
    if fork_source and fork_source not in found.chats.ids():
        raise Problem(f"no chat {fork_source!r}", "choose an existing conversation", code="no_chat")
    target_place = body.get("place")
    if not target_place and parent_chat:
        target_place = found.chats.meta(parent_chat).get("place")
    chat = found.chats.new(
        body.get("title") or "New chat",
        title_source=body.get("title_source"),
        parent_chat=parent_chat,
        created_by="owner",
        spawn_mode="fork" if fork else None,
        forked_from_seq=fork_seq,
    )
    try:
        if body.get("mode") in ("plan", "ask", "auto", "full"):
            found.chats.update(chat, mode=body["mode"])
        if body.get("model") or body.get("effort") or body.get("model_options"):
            found.chat_change(chat, "model", model=body.get("model"),
                              effort=body.get("effort"), model_options=body.get("model_options"),
                              emit_event=False)
        if target_place:
            found.work_in(chat, target_place, body.get("isolation"),
                          base_branch=body.get("base_branch"), worktree_path=body.get("worktree_path"))
        if fork and fork_source:
            found.chats.seed_fork_context(fork_source, chat, through_seq=int(fork_seq) if fork_seq is not None else None)
            found.chats.update(chat, workspace_locked=True)
        prompt = str(body.get("prompt") or "").strip()
        if prompt:
            found.say(chat, prompt, wait=False)
    except Problem:
        found.chats.delete(chat)
        raise
    found.chats.notify()
    return {"chat": chat, **({"parent_chat": parent_chat} if parent_chat else {})}


def pause(server, body):
    found = _life(server, body)
    found.pause()
    return found.status()


def resume(server, body):
    found = _life(server, body)
    found.resume()
    return found.status()


def places(server, body):
    """POST {action: connect, kind, ...}, {action: disconnect, place} or {action: project,
    folder} (the place of that project folder, connected now when it was not: `place` is its
    id); else the places."""
    found = _life(server, body)
    if body.get("action") == "project":
        row = found.project(body.get("folder"))
        return {"places": [place.describe() for place in found.places.values()], "place": row["id"]}
    if body.get("action") == "ssh":
        row = found.ssh_project(body.get("host"), body.get("folder") or body.get("path") or "~",
                                user=body.get("user"), port=body.get("port"), title=body.get("title"))
        return {"places": [place.describe() for place in found.places.values()], "place": row["id"]}
    if body.get("action") == "connect":
        fields = {key: value for key, value in body.items() if key not in ("action", "identity", "kind")}
        found.connect(body["kind"], **fields)
    elif body.get("action") == "disconnect":
        found.disconnect(body["place"])
    elif body.get("action") == "reorder":
        found.reorder_places(body.get("order"))
    return {"places": [place.describe() for place in found.places.values()]}


def _one(value):
    return value[0] if isinstance(value, list) else value


def _simulate_tree(found, body):
    event = body.get("event")
    action_desc = body.get("action_desc", body.get("probe_action"))
    facts = body.get("facts")
    for field, value in (("event", event), ("action_desc", action_desc), ("facts", facts)):
        if value is not None and not isinstance(value, dict):
            raise Problem(f"{field} must be an object", "send a JSON object or omit the field", code="bad_request")
    chat = body.get("chat")
    if chat is None:
        chat = MAIN
    if not isinstance(chat, str) or chat not in INTERNAL_CHATS:
        chat = state.identifier(chat)
    view = found._view(event, chat=chat, action=action_desc, read_only=True)
    if facts is not None:
        view["facts"] = {**view["facts"], **facts}

    tree = found.tree

    def _sim_node(match):
        node = tree.node(match["node"])
        return {"name": node["name"], "about": node.get("about") or "", "kind": node.get("kind") or "leaf",
                "do": node.get("do"), "path": tree.path_of(node["name"])}

    t0 = time.perf_counter()
    with tree._lock:
        tick = tree.judge_tick if event else tree.tick
        tick_res = tick(view, record_use=False)
        ctx_res = tree.tick(view, accept=lambda node: isinstance(node.get("do"), dict) and "inject" in node["do"],
                            record_use=False)
        taken = [_sim_node(match) for match in tick_res.taken]
        contexts = [_sim_node(match) for match in ctx_res.contexts]
    wakes_llm = any("wake" in node["do"] for node in taken)
    lit_paths = dict.fromkeys(tuple(path) for path in tick_res.lit_paths + ctx_res.lit_paths)
    return {
        "status": tick_res.status,
        "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
        "zero_llm": not wakes_llm,
        "wakes_llm": wakes_llm,
        "primary": taken[0] if taken else None,
        "taken": taken,
        "contexts": contexts,
        "lit_paths": [list(path) for path in lit_paths],
        "halted": tick_res.halted,
        "next_cooldown_at": tick_res.next_cooldown_at,
    }


def tree(server, body):
    """GET {path: "a/b"}: one level of the tree of reactions, like a folder; POST {action: add
    | move | enable | disable | remove, name, when, do, under, before}: the level `path`
    after it. The node an action is for is `name`; or, as a page that browses the tree has
    it, the `path` to the node itself (its last part is the node, and the level answered is
    the one it is in). POST {action: simulate, event, action_desc, chat, facts}: a dry-run tick."""
    found = _life(server, body)
    action = _one(body.get("action"))
    name = _one(body.get("name"))
    if action and action not in ("add", "simulate") and not name and _one(body.get("path")):
        # The node by its path: the level shown afterwards is its parent's.
        parts = [part for part in str(_one(body.get("path"))).split("/") if part]
        name, body = parts[-1], {**body, "path": "/".join(parts[:-1])}
    if action == "add":
        found.tree.add(
            name, body.get("when"), body.get("do"),
            parent=body.get("parent"), under=body.get("under"),
            before=body.get("before"), after=body.get("after"), order=body.get("order"),
            about=body.get("about") or "", kind=body.get("kind"), policy=body.get("policy"),
            decorator=body.get("decorator"), authority="owner",
        )
    elif action == "edit":
        found.tree.edit(
            name, about=body.get("about"), when=body.get("when"), do=body.get("do"),
            kind=body.get("kind"), policy=body.get("policy"), decorator=body.get("decorator"),
            authority="owner",
        )
    elif action == "move":
        found.tree.move(
            name, parent=body.get("parent"), under=body.get("under"),
            before=body.get("before"), after=body.get("after"), order=body.get("order"),
            authority="owner",
        )
    elif action == "wrap":
        found.tree.wrap(
            str(body.get("target") or ""), name,
            kind=body.get("kind") or "selector", when=body.get("when"), policy=body.get("policy"),
            about=body.get("about") or "", authority="owner",
        )
    elif action in ("enable", "disable"):
        found.tree.enable(name, action == "enable", authority="owner")
    elif action == "remove":
        found.tree.remove(name, authority="owner")
    elif action == "simulate":
        return _simulate_tree(found, body)
    elif action == "git_log":
        raw_limit = body.get("limit", 30)
        try:
            limit = max(1, min(100, int(raw_limit)))
        except (TypeError, ValueError) as exc:
            raise Problem("limit must be an integer", "send a positive integer up to 100", code="bad_request") from exc
        raw_offset = body.get("offset", 0)
        if (isinstance(raw_offset, bool) or not isinstance(raw_offset, int)
                or not 0 <= raw_offset <= 2_147_483_647):
            raise Problem("offset must be a non-negative integer", code="bad_request")
        return found.tree.git_history_page(limit=limit, offset=raw_offset)
    elif action == "git_diff":
        ref = _one(body.get("ref"))
        ref_a = _one(body.get("ref_a"))
        ref_b = _one(body.get("ref_b"))
        try:
            if ref:
                diff_text = found.tree.git_commit_diff(str(ref))
            else:
                diff_text = found.tree.git_diff(
                    str(ref_a) if ref_a else None,
                    str(ref_b) if ref_b else None,
                )
        except ValueError as exc:
            raise Problem(str(exc), "pass a valid Git commit SHA or ref", code="bad_request") from exc
        return {"ref": str(ref or ref_a or ""), "diff": diff_text}
    elif action == "git_checkout":
        found.tree.git_checkout(
            str(body.get("ref") or name or ""),
            create=bool(body.get("create")),
            start_point=body.get("start_point"),
        )
    elif action == "git_branch":
        found.tree.git_branch(
            str(name or body.get("ref") or ""),
            start_point=body.get("start_point"),
            delete=bool(body.get("delete")),
        )
    elif action == "git_merge":
        merged = found.tree.git_merge(str(body.get("ref") or name or ""), strategy_option=body.get("strategy_option"))
        if not merged.get("ok"):
            return {**found.tree.full(), "merge": merged}
    elif action == "git_rebase":
        rebased = found.tree.git_rebase(str(body.get("ref") or name or ""))
        if not rebased.get("ok"):
            return {**found.tree.full(), "rebase": rebased}
    elif action == "git_revert":
        found.tree.git_revert(str(body.get("ref") or name or ""))
    elif action == "git_cherry_pick":
        found.tree.git_cherry_pick(str(body.get("ref") or name or ""))
    elif action in ("export_bundle", "share_gist", "merge_preview", "merge_apply"):
        from harness_agent.tree import share as tree_share

        if action == "export_bundle":
            root_node = body.get("root_node") or None
            include_skills = body.get("include_skills", True) is not False
            try:
                return tree_share.export_subtree(
                    found.identity,
                    tree=found.tree,
                    root_node=str(root_node) if root_node else None,
                    include_skills=include_skills,
                )
            except ValueError as exc:
                raise Problem(
                    str(exc),
                    "check the subtree name or remove credentials before exporting",
                    code="bad_request",
                ) from exc
        if action == "share_gist":
            root_node = body.get("root_node") or None
            include_skills = body.get("include_skills", True) is not False
            confirmed = bool(body.get("confirm"))
            try:
                return tree_share.share_gist(
                    found.identity,
                    tree=found.tree,
                    root_node=str(root_node) if root_node else None,
                    include_skills=include_skills,
                    public=bool(body.get("public")),
                    confirm=(lambda _preview: True) if confirmed else None,
                )
            except (ValueError, OSError) as exc:
                raise Problem(
                    str(exc),
                    "sign in with `gh auth login`, or copy the st1: share code / export JSON",
                    code="bad_request",
                ) from exc
        for key, expected, msg, hint in (
            ("exclude_nodes", list, "exclude_nodes must be a list of node names", "pass a JSON array of strings"),
            (
                "node_strategies",
                dict,
                "node_strategies must be an object",
                "pass a JSON map of node name to strategy",
            ),
            (
                "skill_strategies",
                dict,
                "skill_strategies must be an object",
                "pass a JSON map of skill name to strategy",
            ),
            ("bundle", dict, "bundle must be a JSON object", "pass a valid .skilltree.json bundle object"),
        ):
            if body.get(key) is not None and not isinstance(body.get(key), expected):
                raise Problem(msg, hint, code="bad_request")
        src_id_raw = body.get("source_identity")
        src_life = _life(server, {"identity": str(src_id_raw)}) if src_id_raw else None
        excl_raw = body.get("exclude_nodes")
        kwargs = {
            "target_tree": found.tree,
            "source_identity": src_life.identity if src_life else None,
            "source_tree": src_life.tree if src_life else None,
            "source_url": str(body.get("source_url") or "").strip() or None,
            "bundle": body.get("bundle"),
            "source_root": str(body.get("source_root") or "").strip() or None,
            "target_parent": str(body.get("target_parent") or "").strip() or None,
            "exclude_nodes": [str(x) for x in excl_raw if isinstance(x, str)] if excl_raw is not None else None,
            "default_strategy": str(body.get("default_strategy") or "skip"),
            "node_strategies": body.get("node_strategies"),
            "skill_strategies": body.get("skill_strategies"),
            "include_skills": body.get("include_skills", True) is not False,
        }
        try:
            if action == "merge_preview":
                out = tree_share.preview_import(found.identity, **kwargs)
                out.pop("_plan", None)
                return out
            applied = tree_share.apply_import(
                found.identity,
                enable_imported=body.get("enable_imported", True) is not False,
                **kwargs,
            )
        except (ValueError, OSError) as exc:
            raise Problem(
                str(exc),
                "check the import source, bundle format, and conflict strategies",
                code="bad_request",
            ) from exc
        return {**found.tree.full(), **applied}
    elif action:
        raise Problem(
            f"no action {action!r} for the tree",
            "the actions are add, edit, move, wrap, enable, disable, remove, simulate, "
            "export_bundle, share_gist, merge_preview, merge_apply, and git_*",
            code="no_action",
        )
    if body.get("all") is True or _flag(body.get("all")):
        return found.tree.full()
    path = _one(body.get("path")) or ""
    return found.tree.level([part for part in str(path).split("/") if part])


def own(server, body):
    """POST {on: false}: pause what it does on its own (it still answers the owner and
    mentions); {on: true} resumes it."""
    found = _life(server, body)
    found.pause_own(not bool(body.get("on", True)))
    return found.status()


def approvals(server, body):
    """GET: the requests waiting for the owner; POST {id|code, accept, reason, scope}: the owner's answer
    (the first answer wins; a later one is "handled elsewhere")."""
    found = _life(server, body)
    req_key = body.get("id") if body.get("id") is not None else body.get("code")
    if req_key is not None and not isinstance(req_key, list):
        return found.approvals.answer(req_key, bool(body.get("accept")), str(body.get("reason") or ""),
                                      by="app", scope=str(body.get("scope") or "once"))
    return {"pending": found.approvals.pending()}


def notifications(server, body):
    """GET {after}: the system notifications of every identity after that id (approval, limit,
    failed, login only); a desktop shell raises them."""
    service = (getattr(server, "background", None) or {}).get("agent")
    after = int(_one(body.get("after")) or 0)
    rows = []
    lives = (service.active() if hasattr(service, "active") else list(service.lives.values())) if service else ()
    for life in lives:
        rows += [{**row, "name": life.identity.name} for row in life.approvals.notifications(after)]
    return {"notifications": sorted(rows, key=lambda row: row["time"])}


def calendar(server, body):
    """GET {from, to, q}: the planned and the done entries between two times (this week by
    default; any stretch: a day, a month, a year); `q`: only those whose title or note holds
    that text (without from and to: a year back to a year ahead). POST {action: add | update | move | remove |
    restore | pause_own | resume_own, ...}: the same stretch after it, and `result`: the
    entry it made, changed, removed or put back.

        add      {title, at, until, kind, repeat, note}
        update   {id, and any of title, at, until, kind, repeat, note}: what is given
                 changes (until: null takes the end away); dragging and resizing an entry
        move     {id, at, until}: update of its times
        remove   {id}
        restore  {id}: put back an entry that was removed (no id: the last one removed)"""
    found = _life(server, body)
    action = _one(body.get("action"))
    result = None
    if action == "add":
        result = found.calendar.add(body["title"], body["at"], until=body.get("until"), kind=body.get("kind") or "task",
                                    repeat=body.get("repeat"), by="owner", note=body.get("note") or "")
    elif action in ("update", "move"):
        result = found.calendar.update(body["id"], **{key: body[key] for key in ("title", "at", "until", "kind", "repeat",
                                                                               "note") if key in body})
    elif action == "remove":
        result = found.calendar.remove(body["id"])
    elif action == "restore":
        result = found.calendar.restore(body.get("id"))
    elif action in ("pause_own", "resume_own"):
        found.pause_own(action == "pause_own")
    elif action:
        raise Problem(f"no calendar action {action!r}", "the actions are add, update, move, remove, restore, "
                      "pause_own and resume_own", code="no_action")
    week = found.calendar.week(_one(body.get("from")), _one(body.get("to")), q=_one(body.get("q")) if not action else None)
    return {**week, **({"result": result} if result is not None else {})}


def summary(server, body):
    """The summary of the stretch since the last one: what it did, learned, spent, and what
    waits for approval."""
    return _life(server, body).calendar.summary()


def setting_name(body) -> tuple:
    """(section, key) of the setting a request names. A setting has one name everywhere,
    section.key (agent.daily_budget; spaces.<place>.proactive for a place): given whole as
    `key`, or as `section` and `key`."""
    key, section = str(_one(body.get("key")) or ""), _one(body.get("section"))
    if section:
        key = key.removeprefix(f"{section}.")   # the section given twice is the same setting
    else:
        section, _, key = key.partition(".")
    if not section or not key:
        raise Problem("name the setting as section.key", "for example ghost.daily_budget", code="no_setting")
    section_text = str(section)
    if section_text == "ghost":
        section_text = "agent"
    return section_text, key


def _active_workspace_tasks(found) -> list[str]:
    """Return every active conversation or background task on `found` that could hold
    files/handles inside its personal space folder (critical on Windows `shutil.move`)."""
    active: list[str] = []
    lock = getattr(found, "_lock", None)
    if lock is not None:
        with lock:
            active.extend(sorted(str(c) for c in getattr(found, "busy", ())))
            for chat_id, worker in list((getattr(found, "workers", None) or {}).items()):
                if worker is not None and getattr(worker, "is_alive", lambda: False)():
                    cid = str(chat_id)
                    if cid not in active:
                        active.append(cid)
    else:
        active.extend(sorted(str(c) for c in getattr(found, "busy", ())))
    if hasattr(found, "_background_status"):
        try:
            bg = found._background_status() or {}
            if bg.get("busy"):
                for task in bg.get("tasks") or ():
                    label = str(task.get("kind") or task.get("id") or "background")
                    if label not in active:
                        active.append(label)
                if not active:
                    active.append("background")
        except Exception:
            pass
    return active


def settings(server, body):
    """GET: what holds for this identity of every setting an identity may have its own value
    of. POST {key: "section.key", value}: its own value (null: the global one again);
    spaces.<place>.proactive is a place's. Both answer:

        values   {"section.key": value}: what holds for it (its own, else the global one)
        own      {"section.key": value}: the ones it has a value of its own for
        schema   {"section.key": the setting as a frontend draws it (settings.describe)}
        spaces   {place: off | learn | do}
        agent, learning   the same values by section, as before"""
    from harness.sdk import describe_setting, settings_schema
    from harness_agent.places import places as places_module

    is_write = bool(_one(body.get("key")))
    if not is_write:
        peek = _identity(body, allow_retired=True)
        if (peek.directory / state.RETIRED).exists():
            values = peek.effective()
            learning_sec = peek.settings_section("learning")
            mode = values.get("learning.mode") or learning_sec.get("mode") or "off"
            schema = {f"{section}.{key}": describe_setting(section, key, spec) for section, keys in settings_schema.items()
                      for key, spec in keys.items() if spec.scope == "identity"}
            return {"identity": peek.id, "values": values, "own": peek.own(), "schema": schema,
                    "agent": peek.settings(), "learning": {"mode": mode, **learning_sec},
                    "spaces": {row["id"]: places_module.proactive(peek, row) for row in places_module.load(peek)}}
    found = _life(server, body)
    identity = found.identity
    if is_write:
        section, key = setting_name(body)
        value = body.get("value")
        if section == "spaces":
            place = key.removesuffix(".proactive")
            known_places = {row["id"] for row in places_module.load(identity)} | set(found.places.keys())
            if place not in known_places:
                raise Problem(f"no place {place!r} is connected to {identity.id}", "its places are listed by "
                              "the-harness agent about", code="no_place")
            if value not in (None, *places_module.PROACTIVE):
                raise Problem(f"spaces.{place}.proactive is one of {', '.join(places_module.PROACTIVE)}",
                              f"not {value!r}", code="setting_value")
            if place == "commons" and hasattr(found, "sync_commons_proactive"):
                found.sync_commons_proactive(value)
            else:
                spaces = identity.settings_section("spaces")
                spaces.setdefault(place, {})
                if value is None:
                    spaces[place].pop("proactive", None)
                else:
                    spaces[place]["proactive"] = value
                identity.set_section("spaces", {name: row for name, row in spaces.items() if row})
                live_place = found.places.get(place)
                if live_place is not None and isinstance(getattr(live_place, "row", None), dict):
                    if value is None:
                        live_place.row.pop("proactive", None)
                    else:
                        live_place.row["proactive"] = value
        elif section == "access":
            from harness.sdk import access as access_mod, connectors as connectors_mod, data as harness_data

            data_dir = getattr(getattr(server, "app", None), "directory", None) or harness_data()
            with _access_policy_lock(identity):
                cur = identity.access_policy()
                try:
                    if key == "mode":
                        known_mcp = [r["name"] for r in connectors_mod.mcp_servers(data_dir) if r.get("name")]
                        app_obj = getattr(server, "app", None)
                        known_skills = [
                            r["name"]
                            for r in ((app_obj.skills().get("skills") or ()) if app_obj is not None and hasattr(app_obj, "skills") else ())
                            if r.get("name") and not r.get("locked")
                        ]
                        nxt = access_mod.set_mode(cur, str(value or "all"), known_mcp=known_mcp, known_skills=known_skills)
                    elif key.startswith("capability."):
                        cap = key.removeprefix("capability.")
                        nxt = access_mod.set_capability(cur, cap, _require_access_bool(value, "value"))
                    elif key.startswith("mcp."):
                        sname = key.removeprefix("mcp.")
                        nxt = access_mod.set_item_access(cur, "mcp", sname, _require_access_bool(value, "value"))
                    elif key.startswith("skill."):
                        sname = key.removeprefix("skill.")
                        nxt = access_mod.set_item_access(cur, "skills", sname, _require_access_bool(value, "value"))
                    else:
                        raise ValueError(f"no access setting {section}.{key}")
                except ValueError as error:
                    raise Problem(str(error), "use access.mode, access.capability.<name>, access.mcp.<name>, or access.skill.<name>",
                                  code="setting_value") from None
                identity.set_access_policy(nxt)
            if hasattr(found, "invalidate_sessions_for_access"):
                found.invalidate_sessions_for_access()
        else:
            from harness.sdk import check_setting, data as harness_data, model_list

            prev_model = identity.model_entry() if (section, key) in (
                ("agent", "model"), ("agent", "reasoning_effort"), ("agent", "model_options"),
            ) else None
            prev_effort = identity.model_effort() if (section, key) in (
                ("agent", "model"), ("agent", "reasoning_effort"), ("agent", "model_options"),
            ) else None
            prev_options = identity.model_options() if (section, key) == ("agent", "model_options") else None
            move_ws = (section, key) == ("agent", "workspace_path") and (body.get("move") is True or _flag(body.get("move")))
            try:
                if (section, key) == ("agent", "reasoning_effort") and value not in (None, "", "default"):
                    checked_eff = check_setting("agent", "reasoning_effort", value)
                    eff_entry = model_list.resolve_entry(harness_data(), prev_model)
                    if eff_entry is not None:
                        efforts = list(eff_entry.get("efforts") or ())
                        if not efforts:
                            raise ValueError(
                                f"{eff_entry.get('name') or eff_entry.get('model') or 'this model'} "
                                "does not support reasoning effort levels"
                            )
                        if checked_eff not in efforts:
                            raise ValueError(
                                f"{eff_entry.get('name') or eff_entry.get('model') or 'this model'} "
                                f"has no effort {checked_eff!r}; its efforts are {', '.join(efforts)}"
                            )
                elif (section, key) == ("agent", "model_options") and value is not None:
                    checked_opts = check_setting("agent", "model_options", value)
                    if checked_opts:
                        eff_entry = model_list.resolve_entry(harness_data(), prev_model)
                        if eff_entry is not None:
                            value = model_list.validate_model_options(eff_entry, checked_opts)
                if move_ws:
                    active_tasks = _active_workspace_tasks(found)
                    if active_tasks:
                        raise Problem(
                            f"conversations or background tasks are running ({', '.join(active_tasks)})",
                            "wait for all active turns and background tasks to finish or stop them before moving the personal space folder",
                            code="workspace_busy",
                        )
                    for chat_id in list(getattr(found, "sessions", {}).keys()):
                        old_session = found.sessions.pop(chat_id, None)
                        if old_session is not None:
                            try:
                                old_session.close()
                            except Exception:
                                pass
                    try:
                        identity.move_workspace(value, busy_chats=active_tasks)
                    except (ValueError, OSError) as error:
                        raise Problem(
                            str(error),
                            "choose an empty or unused target folder",
                            code="workspace_move_failed",
                        ) from None
                else:
                    identity.set_setting(key, value, section)
                    if (section, key) == ("agent", "workspace_path"):
                        identity.workspace_dir(create=True)
                        for chat_id in list(getattr(found, "sessions", {}).keys()):
                            if chat_id in getattr(found, "busy", ()):
                                continue
                            old_session = found.sessions.pop(chat_id, None)
                            if old_session is not None:
                                try:
                                    old_session.close()
                                except Exception:
                                    pass
                if (section, key) == ("agent", "model"):
                    new_model = identity.model_entry()
                    new_entry = model_list.resolve_entry(harness_data(), new_model)
                    if new_entry is not None:
                        own_map = identity.own()
                        if "agent.reasoning_effort" in own_map:
                            cur_eff = identity.model_effort()
                            new_efforts = list(new_entry.get("efforts") or ())
                            if cur_eff and (not new_efforts or (cur_eff != "default" and cur_eff not in new_efforts)):
                                identity.set_setting("reasoning_effort", None, "agent")
                        if "agent.model_options" in own_map:
                            cur_opts = identity.model_options()
                            pruned_opts = model_list.filter_model_options(new_entry, cur_opts)
                            if pruned_opts != cur_opts:
                                identity.set_setting("model_options", pruned_opts or None, "agent")
                    new_effort = identity.model_effort()
                    if new_model != prev_model or new_effort != prev_effort:
                        found.notify_model_changed(
                            "main",
                            old_model=prev_model,
                            new_model=new_model,
                            old_effort=prev_effort,
                            new_effort=new_effort,
                            change_scope="identity",
                        )
                elif (section, key) == ("agent", "reasoning_effort"):
                    new_effort = identity.model_effort()
                    if new_effort != prev_effort:
                        found.notify_model_changed(
                            "main",
                            old_model=prev_model,
                            new_model=prev_model,
                            old_effort=prev_effort,
                            new_effort=new_effort,
                            change_scope="identity",
                        )
                elif (section, key) == ("agent", "model_options"):
                    new_options = identity.model_options()
                    if new_options != prev_options:
                        found.notify_model_changed(
                            "main",
                            old_model=prev_model,
                            new_model=prev_model,
                            old_effort=prev_effort,
                            new_effort=prev_effort,
                            change_scope="identity",
                        )
            except ValueError as error:
                spec = (settings_schema.get(section) or {}).get(key)
                raise Problem(str(error), "" if spec is None else
                              ("it is set for the whole computer (Settings, or the-harness config set without --identity)"
                               if spec.scope != "identity" else "give a value of its kind, or null for the global one"),
                              code="no_setting" if spec is None else "global_setting" if spec.scope != "identity"
                              else "setting_value") from None
    values = identity.effective()
    values["learning.mode"] = found.learning.mode()
    schema = {f"{section}.{key}": describe_setting(section, key, spec) for section, keys in settings_schema.items()
              for key, spec in keys.items() if spec.scope == "identity"}
    spaces_map = {row["id"]: places_module.proactive(identity, row) for row in places_module.load(identity)}
    for pid, pobj in found.places.items():
        if pid not in spaces_map and isinstance(getattr(pobj, "row", None), dict):
            spaces_map[pid] = places_module.proactive(identity, pobj.row)
    return {"identity": identity.id, "values": values, "own": identity.own(), "schema": schema,
            "agent": identity.settings(), "learning": {"mode": found.learning.mode(),
                                                        **identity.settings_section("learning")},
            "spaces": spaces_map}


def optimize(server, body):
    """GET {identity?, lang?}: deterministic Ghost Bot optimization recommendations (SSOT
    shared by Desktop GUI and Terminal TUI)."""
    from harness_agent.identity import optimize as optimize_mod

    lang = _one(body.get("lang"))
    data_dir = getattr(getattr(server, "app", None), "directory", None)
    peek = _identity(body, allow_retired=True)
    if (peek.directory / state.RETIRED).exists():
        return optimize_mod.evaluate_retired(peek, lang=lang, data_dir=data_dir)
    found = _life(server, body)
    return optimize_mod.evaluate_life(found, lang=lang, data_dir=data_dir)


def learned(server, body):
    """GET: its skills (evidence, uses, where each came from), its memory and the shared
    libraries; POST {action: undo | approve | restore | install | review, name | path}."""
    found = _life(server, body)
    action = _one(body.get("action"))
    result = None
    if action == "undo":
        result = found.learning.undo(body["name"])
    elif action == "approve":
        result = found.learning.approve(body["name"])
    elif action == "restore":
        result = found.learning.restore(body["name"])
    elif action == "install":
        result = found.learning.install(body["path"])
    elif action == "diff":
        result = found.learning.diff(body["name"])
    elif action == "delete":
        result = found.learning.delete(body["name"])
    elif action == "forget":
        identity = found.identity
        identity.remember(body["name"], None, source="owner", expected=identity.memory()["revision"])
    elif action:
        raise Problem(f"no action {action!r} for what it learned", "the actions are undo, approve, restore, install, "
                      "diff, delete and forget", code="no_action")
    from harness.sdk import learning_libraries as libraries

    try:
        shared = [{"name": row.get("name"), "path": str(row.get("directory")), "read_only": True} for row in libraries()]
    except Exception:
        shared = []
    skills = found.learning.skills()
    for row in skills:
        # Where it came from: gone once that chat's record was dropped for its age (or the chat removed).
        source = row.get("source") or {}
        if source.get("chat") and source.get("time"):
            source["expired"] = found.chats.expired(source["chat"], source["time"])
    return {"skills": skills, "memory": found.identity.memory()["entries"],
            "mode": found.learning.mode(), "shared_libraries": shared, **({"result": result} if result else {})}


def take(server, body):
    """POST {action: share | card | backup | restore | adopt | retire | unretire, ...}: taking
    it along, as harness agent share / adopt / backup / restore / retire / unretire do (a
    frontend shows share's preview first: preview true). restore takes the backup's file as the
    page read it ({name, data: its content in base64, passphrase, replace}), as harness agent
    restore FILE takes the file."""
    from harness_agent.identity import take as taking

    action = _one(body.get("action"))
    if action == "adopt":
        return taking.adopt(body["source"], id=body.get("id"), log=lambda *a, **k: None)
    if action == "restore":
        return _restore(server, body, taking)
    if action == "retire":
        identity = _identity(body, allow_retired=True)
        result = taking.retire(identity, notify_host=False)
        _close_life(server, identity.id)
        _detach_commons(server, identity.id)
        return {**result, "paused_in_host": True}
    if action == "unretire":
        identity = _identity(body, allow_retired=True)
        result = taking.unretire(identity, notify_host=False)
        service = (getattr(server, "background", None) or {}).get("agent")
        resumed = False
        if service is not None:
            try:
                life_obj = service.life(identity.id)
                if getattr(life_obj, "paused", False):
                    life_obj.resume()
                resumed = True
            except Exception:
                resumed = False
        return {**result, "resumed_in_host": resumed}
    found = _life(server, body)
    identity = found.identity
    if action == "share":
        if body.get("preview"):
            return taking.preview_of(identity.id, taking.collect(identity, with_memory=bool(body.get("with_memory"))))
        return taking.share(identity, body["to"], with_memory=bool(body.get("with_memory")), confirm=lambda *_: True)
    if action == "card":
        return taking.share_card(identity, body["path"], confirm=lambda *_: True)
    if action == "backup":
        return taking.backup(identity, body["path"], body["passphrase"], with_keys=bool(body.get("with_keys")))
    raise Problem(f"no action {action!r} for taking an identity along", "the actions are share, card, backup, "
                  "restore, adopt, retire and unretire", code="no_action")


def _restore(server, body, taking):
    """The identity of a backup the page sent, restored here: {identity, name, fingerprint,
    channels: the ones to log in to again, model_keys}. Refused, with what to do, for a wrong
    passphrase, a file that is no backup, and an identity of that id here without `replace`."""
    import base64
    import binascii
    import tempfile
    from pathlib import Path

    from harness_agent.memory.state import IdentityError

    try:
        blob = base64.b64decode(str(body.get("data") or ""), validate=True)
    except (binascii.Error, ValueError):
        raise Problem("the backup did not arrive whole", "choose the file again", code="backup_data") from None
    try:
        name = state.identifier(taking.header_of(blob).get("identity") or "")
    except (ValueError, AttributeError) as error:
        raise taking.refusal(ValueError("not a backup of the-harness agent backup")) from None
    service = (getattr(server, "background", None) or {}).get("agent")
    with tempfile.TemporaryDirectory(prefix="harness-restore-") as folder:
        path = Path(folder) / (Path(str(body.get("name") or "backup")).name or "backup")
        path.write_bytes(blob)
        try:
            # Checked before anything here is touched: a wrong passphrase leaves the life it would replace.
            taking.decrypt(blob, str(body.get("passphrase") or ""))
            if body.get("replace"):
                _close_life(server, name)   # the one that lives here gives way to the one restored
            result = taking.restore(path, str(body.get("passphrase") or ""), replace=bool(body.get("replace")))
        except (IdentityError, ValueError) as error:
            raise taking.refusal(error) from None
    if service is not None:
        try:
            service.life(result["identity"])   # it lives here from now on
        except Exception:  # noqa: BLE001 - restored; why it does not start is said when it is opened
            pass
    return result


def context(server, body):
    """GET {identity, chat}: full context window usage and per-category breakdown."""
    found = _life(server, body)
    name = _one(body.get("chat")) or "main"
    return found.context(name)


def commands(server, body):
    """GET {identity, chat}: unified slash commands (workflows, actions, skills, custom, ACP)."""
    found = _life(server, body)
    name = _one(body.get("chat")) or "main"
    return found.commands(name)


def worktree(server, body):
    """GET/POST {identity, chat, action: status | list | merge | discard}: inspect or manage a chat's git worktree."""
    from harness_agent.places import places as places_module

    found = _life(server, body)
    name = _one(body.get("chat")) or "main"
    action = str(_one(body.get("action")) or "status")
    meta = found.chats.meta(name)
    if action == "status":
        return {**places_module.worktree_status(meta), "workspace_locked": found.chats.has_started(name)}
    if action == "list":
        place_id = _one(body.get("place")) or meta.get("place")
        place = found.places.get(place_id) if place_id else None
        folder = place.row.get("folder") if (place is not None and place.kind == "folder") else None
        info = places_module.git_workspace_info(folder) if folder else {"git": False, "root": "", "current_branch": "", "branches": [], "worktrees": []}
        return {**info, **places_module.worktree_status(meta), "place": place_id, "workspace_locked": found.chats.has_started(name)}
    if action == "merge":
        try:
            return places_module.merge_copy(meta)
        except ValueError as error:
            raise Problem(str(error), "resolve working tree changes and try again", code="worktree_merge") from None
    if action == "discard":
        try:
            res = places_module.discard_copy(meta)
        except ValueError as error:
            raise Problem(str(error), "only Harness-created worktrees can be discarded automatically", code="worktree_discard") from None
        found.chats.update(name, isolation=None, copy=None)
        found.sessions.pop(name, None)
        return res
    raise Problem(f"no worktree action {action!r}", "the actions are status, list, merge and discard", code="no_action")


def react(server, body):
    """POST {identity, chat, reaction, target_seq?}: attach a lightweight owner reaction onto a
    message in `chat` without triggering a full turn."""
    found = _life(server, body)
    name = _one(body.get("chat")) or "main"
    res = found.react_message(
        name,
        {"reaction": body.get("reaction"), "target_seq": body.get("target_seq"),
         "message_id": body.get("message_id"), "active": body.get("active", True),
         "expected_reaction_rev": body.get("expected_reaction_rev")},
        from_owner=True,
    )
    if res.get("error"):
        raise Problem(str(res["error"]), "provide a short reaction and valid target message", code="bad_reaction")
    return res


def _commons_space(server):
    service = (getattr(server, "background", None) or {}).get("agent")
    if service is not None and hasattr(service, "get_commons"):
        return service.get_commons()
    from harness_agent.places.commons import CommonsSpace
    return CommonsSpace(state.agents_root().parent / "commons")


def commons(server, body):
    """GET {room?, limit?, after?, identity?, path?}: list rooms, members/presence, shared files,
    active identity Commons policy, and selected room messages (or read one shared file when `path` is set).
    POST {action: send | react | create_room | rename_room | delete_room | delete_message | read_file | write_file | delete_file | set_policy, ...}:
    owner actions in the shared local multi-agent Commons."""
    space = _commons_space(server)
    action = str(_one(body.get("action")) or "").strip().lower()
    raw_room = str(_one(body.get("room")) or "").strip()
    room = raw_room or "lounge"
    life_obj = None
    try:
        life_obj = _life(server, body)
    except Exception:
        life_obj = None
    policy = life_obj.commons_policy() if life_obj is not None and hasattr(life_obj, "commons_policy") else "do"

    if not action:
        file_path = str(_one(body.get("path")) or "").strip()
        if file_path:
            try:
                return {"file": space.read_file(file_path), "files_dir": str(space.files_dir)}
            except ValueError as err:
                raise Problem(str(err), "pick an existing file in the Commons shared directory", code="no_file") from None
        rooms = space.list_rooms()
        target = room if any(r["id"] == room for r in rooms) else (rooms[0]["id"] if rooms else "lounge")
        detail = space.read_room(target, limit=int(_one(body.get("limit")) or 60), after_seq=int(_one(body.get("after")) or 0))
        return {
            "rooms": rooms,
            "room": detail["room"],
            "messages": [{"reaction_rev": 0, **msg} for msg in detail["messages"]],
            "members": detail["members"],
            "files": space.list_files(),
            "files_dir": str(space.files_dir),
            "policy": policy,
        }
    if action == "create_room":
        info = space.ensure_room(raw_room or str(body.get("title") or "room"), str(body.get("title") or ""))
        return {"ok": True, "room": info, "rooms": space.list_rooms()}
    if action == "rename_room":
        if not raw_room:
            raise Problem("room is required", "specify the room id to rename", code="bad_room")
        try:
            info = space.rename_room(raw_room, str(body.get("title") or ""))
        except ValueError as err:
            raise Problem(str(err), "provide an existing room and a non-empty title", code="bad_room") from None
        return {"ok": True, "room": info, "rooms": space.list_rooms()}
    if action == "delete_room":
        if not raw_room:
            raise Problem("room is required", "specify a non-default room id to delete", code="bad_room")
        try:
            res = space.delete_room(raw_room)
        except ValueError as err:
            raise Problem(str(err), "pick an existing non-default room to delete", code="bad_room") from None
        return {"ok": True, **res}
    if action == "delete_message":
        if not raw_room:
            raise Problem("room is required", "specify the room containing the message", code="bad_room")
        mid = str(body.get("message_id") or "").strip()
        try:
            res = space.delete_message(raw_room, mid)
        except ValueError as err:
            raise Problem(str(err), "provide an existing room and message_id to delete", code="no_message") from None
        return {"ok": True, **res}
    if action == "send":
        from harness_agent.places.commons import CommonsStaleConflict

        text = str(body.get("text") or "").strip()
        if not text:
            raise Problem("message text is required", "type a message to post in Commons", code="empty_message")
        owner_name = str(body.get("owner_name") or "Owner").strip()[:80] or "Owner"
        try:
            msg = space.post_message(
                room,
                text,
                sender_id="owner",
                sender_name=owner_name,
                from_owner=True,
                reply_to=body.get("reply_to"),
                idempotency_key=body.get("idempotency_key"),
                expected_seq=body.get("expected_seq"),
            )
        except CommonsStaleConflict as conflict:
            return conflict.to_dict()
        except ValueError as err:
            raise Problem(str(err), "pick an existing message to reply to", code="bad_reply") from None
        return {
            "ok": True,
            **({"deduplicated": True} if msg.get("deduplicated") else {}),
            "message": msg,
        }
    if action == "react":
        from harness_agent.places.commons import StaleReaction

        owner_name = str(body.get("owner_name") or "Owner").strip()[:80] or "Owner"
        try:
            rec = space.set_reaction(
                room,
                str(body.get("reaction") or ""),
                message_id=body.get("message_id"),
                target_seq=body.get("target_seq"),
                active=body.get("active", True),
                expected_reaction_rev=body.get("expected_reaction_rev"),
                sender_id="owner",
                sender_name=owner_name,
                from_owner=True,
            )
        except StaleReaction as err:
            raise Problem(str(err), "refresh the message and check your reaction", code="stale_reaction") from None
        except ValueError as err:
            raise Problem(str(err), "provide a short reaction and valid message", code="bad_reaction") from None
        return {"ok": True, "reaction": rec}
    if action == "read_file":
        try:
            return {"ok": True, "file": space.read_file(str(body.get("path") or ""))}
        except ValueError as err:
            raise Problem(str(err), "pick an existing file in Commons", code="no_file") from None
    if action == "write_file":
        from harness_agent.places.commons import CommonsFileConflict, parse_bool_flag

        owner_name = str(body.get("owner_name") or "Owner").strip()[:80] or "Owner"
        try:
            append_flag = parse_bool_flag(body.get("append"), name="append", default=False)
            row = space.write_file(
                str(body.get("path") or ""),
                str(body.get("content") if body.get("content") is not None else ""),
                sender_id="owner",
                sender_name=owner_name,
                append=append_flag,
                expected_sha=body.get("expected_sha"),
                from_owner=True,
            )
        except CommonsFileConflict as conflict:
            return conflict.to_dict()
        except ValueError as err:
            raise Problem(str(err), "provide a valid relative path and text content", code="bad_file") from None
        return {"ok": True, "file": row, "files": space.list_files()}
    if action == "delete_file":
        owner_name = str(body.get("owner_name") or "Owner").strip()[:80] or "Owner"
        try:
            res = space.delete_file(
                str(body.get("path") or ""),
                sender_id="owner",
                sender_name=owner_name,
                from_owner=True,
            )
        except ValueError as err:
            raise Problem(str(err), "pick an existing file to delete", code="no_file") from None
        return {"ok": True, **res, "files": space.list_files()}
    if action == "set_policy":
        found = _life(server, body)
        try:
            pol = found.set_commons_policy(str(body.get("policy") or ""))
        except ValueError as err:
            raise Problem(str(err), "use one of: do, ask, off", code="bad_policy") from None
        return {"ok": True, "policy": pol, "identity": found.identity.id}
    raise Problem(
        f"unknown commons action {action!r}",
        "use send, react, create_room, rename_room, delete_room, delete_message, read_file, write_file, delete_file, or set_policy",
        code="no_action",
    )


def showcase(server, body):
    """GET {identity, id?}: list passive showcase items or read one item's full content.
    POST {identity, action: publish | remove, ...}: publish or remove a showcase work."""
    found = _life(server, body)
    action = str(_one(body.get("action")) or "").strip().lower()
    item_id = _one(body.get("id"))
    if not action:
        if item_id:
            try:
                return {"item": found.showcase_store.read_item(str(item_id))}
            except ValueError as err:
                raise Problem(str(err), "pick an existing showcase item", code="no_item") from None
        return {"identity": found.identity.id, "items": found.showcase_store.list()}
    if action == "publish":
        res = found.showcase_action("main", {**body, "op": "publish"})
        if res.get("error"):
            raise Problem(str(res["error"]), "provide a title and content or workspace path", code="bad_showcase")
        return res
    if action == "remove":
        res = found.showcase_action("main", {"op": "remove", "id": item_id})
        if res.get("error"):
            raise Problem(str(res["error"]), "provide a valid showcase item id", code="no_item")
        return res
    raise Problem(f"unknown showcase action {action!r}", "use publish or remove", code="no_action")


def feeds(server, body):
    """GET {scope?, identity?, id?, limit?}: list subscribed world feeds and recent items.
    Defaults to `scope='shared'` (Commons-wide shared subscriptions; `identity` optional).
    POST {action: subscribe | unsubscribe | poll, scope?, ...}: manage feeds."""
    action = str(_one(body.get("action")) or "").strip().lower()
    scope = str(_one(body.get("scope")) or "shared").strip().lower()
    if scope not in ("shared", "personal", "all"):
        raise Problem(f"unknown feeds scope {scope!r}", "use shared, personal, or all", code="bad_scope")
    feed_id = _one(body.get("id"))
    limit = max(1, int(_one(body.get("limit")) or 30))
    space = _commons_space(server)
    raw_ident = _one(body.get("identity"))
    ident_id = str(raw_ident).strip() if raw_ident else None

    if not action:
        found = None
        if scope == "personal":
            found = _life(server, body)
        elif scope == "all" or ident_id:
            try:
                found = _life(server, body)
            except Exception:
                found = None
        shared_feeds = space.feeds.list()
        personal_feeds = found.feeds.list() if found is not None else []
        if scope == "shared":
            feeds_list = shared_feeds
            items_list = space.feeds.read_items(feed_id, limit=limit)
        elif scope == "personal":
            feeds_list = personal_feeds
            items_list = found.feeds.read_items(feed_id, limit=limit)
        else:
            feeds_list = shared_feeds + personal_feeds
            items_list = space.feeds.read_items(feed_id, limit=limit) + (
                found.feeds.read_items(feed_id, limit=limit) if found is not None else []
            )
            items_list.sort(key=lambda r: -float(r.get("seen_at") or 0.0))
            items_list = items_list[:limit]
        counts = {f["id"]: int(f.get("item_count") or 0) for f in feeds_list}
        return {
            "scope": scope,
            "identity": (found.identity.id if found is not None else ident_id),
            "feeds": feeds_list,
            "items": items_list,
            "counts": counts,
            "scope_counts": {
                "shared": len(shared_feeds),
                "personal": len(personal_feeds),
            },
        }
    if action in ("subscribe", "unsubscribe", "poll"):
        if scope == "shared":
            if action == "subscribe":
                added_by = str(body.get("added_by") or body.get("owner_name") or "Owner").strip()[:80] or "Owner"
                try:
                    res = space.feeds.subscribe(
                        str(body.get("url") or ""),
                        title=str(body.get("title") or ""),
                        interval_seconds=body.get("interval_seconds"),
                        seed_existing=bool(body.get("seed_existing", True)),
                        added_by=added_by,
                    )
                except ValueError as err:
                    raise Problem(str(err), "check the feed URL or ID", code="bad_feed") from None
                return {"ok": True, "scope": "shared", **res}
            if action == "unsubscribe":
                try:
                    res = space.feeds.unsubscribe(str(body.get("id") or body.get("url") or ""))
                except ValueError as err:
                    raise Problem(str(err), "check the feed URL or ID", code="bad_feed") from None
                return {"ok": True, "scope": "shared", **res}
            deltas = space.feeds.poll(feed_id, force=True)
            if deltas and bool(body.get("emit", True)):
                space.emit_feed_deltas(deltas)
            return {"ok": True, "scope": "shared", "new_items": deltas, "count": len(deltas)}
        found = _life(server, body)
        res = found.feeds_action("main", {**body, "op": action, "scope": scope, "emit": bool(body.get("emit", True))})
        if res.get("error"):
            raise Problem(str(res["error"]), "check the feed URL or ID", code="bad_feed")
        return {"ok": True, **res}
    raise Problem(f"unknown feeds action {action!r}", "use subscribe, unsubscribe, or poll", code="no_action")


def _all_global_skills(server, data_dir):
    from pathlib import Path

    app_obj = getattr(server, "app", None)
    if app_obj is not None and hasattr(app_obj, "skills"):
        got = app_obj.skills() or {}
        return list(got.get("skills") or ()), list(got.get("shared_libraries") or ())
    from harness.sdk import Settings, learning_libraries
    from harness_agent.memory.learning import parse_skill_md
    from harness_agent.memory.sources import global_skills_root

    off = set((Settings(Path(data_dir)).get().get("skills") or {}).get("off") or ())
    rows = []
    g_root = global_skills_root(Path(data_dir))
    if g_root.is_dir():
        for folder in sorted(g_root.iterdir(), key=lambda p: p.name.lower()):
            if not folder.is_dir() or folder.is_symlink() or folder.name.startswith(".") or not (folder / "SKILL.md").is_file():
                continue
            origin = state.read(folder / "origin.json", {}, recover=True)
            try:
                parsed = parse_skill_md((folder / "SKILL.md").read_text(encoding="utf-8", errors="replace"))
                summary = parsed.get("description") or folder.name
            except Exception:
                summary = folder.name
            rows.append({
                "name": folder.name,
                "format": "agent",
                "source": "global",
                "summary": summary,
                "code": (folder / "program.py").is_file(),
                "waiting": (folder / "program.proposed.py").is_file(),
                "path": str(folder),
                "on": folder.name not in off,
                **({"origin": origin} if isinstance(origin, dict) and origin else {}),
            })
    try:
        shared = [{"name": r.get("name"), "path": str(r.get("directory")), "read_only": True} for r in learning_libraries()]
    except Exception:
        shared = []
    return rows, shared


def _capabilities_status(server, data_dir) -> dict:
    from pathlib import Path
    from harness.sdk import Settings, access as access_mod

    values = Settings(Path(data_dir)).get()
    search_provider = str((values.get("search") or {}).get("provider") or "auto").strip().lower()
    agent_depth = int((values.get("limits") or {}).get("agent_depth") or 0)
    app_obj = getattr(server, "app", None)
    installed_pkgs = set()
    if app_obj is not None and hasattr(app_obj, "packages"):
        try:
            installed_pkgs = {row["name"] for row in app_obj.packages.installed() if row.get("enabled", True)}
        except Exception:
            installed_pkgs = set()
    has_browser = (
        bool(app_obj._has_browser_provider())
        if (app_obj is not None and hasattr(app_obj, "_has_browser_provider"))
        else ("browser" in installed_pkgs or not installed_pkgs)
    )
    has_desktop = (
        any(access_mod.is_desktop_kind(e.get("value")) for e in (app_obj.workspaces.environments() or ()))
        if (app_obj is not None and hasattr(app_obj, "workspaces"))
        else ("computer" in installed_pkgs or not installed_pkgs)
    )
    return {
        "web_search": {"global_on": search_provider != "off", "provider": search_provider},
        "browser": {"global_on": has_browser},
        "desktop": {"global_on": has_desktop},
        "subagents": {"global_on": agent_depth > 0, "depth": agent_depth},
    }


def _require_access_bool(raw, field: str = "allowed") -> bool:
    if not isinstance(raw, bool):
        raise ValueError(f"{field} must be a boolean")
    return raw


def _access_policy_lock(ident):
    return state.access_policy_lock(ident)


def _invalidate_live_access(server, identity_id: str) -> None:
    service = (getattr(server, "background", None) or {}).get("agent")
    if service is None:
        return
    try:
        live = None
        if hasattr(service, "lives") and isinstance(service.lives, dict):
            live = service.lives.get(identity_id)
        elif hasattr(service, "life"):
            live = service.life(identity_id)
        if live is not None and hasattr(live, "invalidate_sessions_for_access"):
            live.invalidate_sessions_for_access()
    except Exception:
        pass


def access(server, body):
    """GET/POST /api/agent/access: per-bot access policy, global skills catalog & promotion."""
    from pathlib import Path
    from harness.sdk import access as access_mod, connectors as connectors_mod, data as harness_data
    from harness_agent.memory import sources as sources_mod
    from harness_agent.memory.learning import Learning

    app_dir = getattr(getattr(server, "app", None), "directory", None)
    data_dir = Path(app_dir) if app_dir else Path(harness_data())
    ag_root = state.agents_root()

    action = str(_one(body.get("action")) or "").strip().lower()
    raw_id = _one(body.get("identity"))
    all_learned = str(_one(body.get("all_learned")) or "").strip().lower() in ("1", "true", "yes")

    def _load_identity(ident_id: str):
        return Identity(ident_id, root=ag_root, create=False)

    mcp_rows = connectors_mod.mcp_servers(data_dir)
    global_skills, shared_libs = _all_global_skills(server, data_dir)
    known_mcp = [r["name"] for r in mcp_rows if r.get("name")]
    known_skills = [r["name"] for r in global_skills if r.get("name") and not r.get("locked")]

    result = None
    if action:
        try:
            if action == "set_mode":
                if not raw_id:
                    raise ValueError("identity is required")
                ident = _load_identity(raw_id)
                with _access_policy_lock(ident):
                    nxt = access_mod.set_mode(
                        ident.access_policy(),
                        str(body.get("mode") or "all"),
                        known_mcp=known_mcp,
                        known_skills=known_skills,
                    )
                    ident.set_access_policy(nxt)
                _invalidate_live_access(server, ident.id)
                result = {"identity": ident.id, "access": nxt}
            elif action == "set_item":
                if not raw_id:
                    raise ValueError("identity is required")
                ident = _load_identity(raw_id)
                domain = str(body.get("domain") or "").strip().lower()
                name = str(body.get("name") or "").strip()
                allowed = _require_access_bool(body.get("allowed"), "allowed")
                with _access_policy_lock(ident):
                    nxt = access_mod.set_item_access(ident.access_policy(), domain, name, allowed)
                    ident.set_access_policy(nxt)
                _invalidate_live_access(server, ident.id)
                result = {"identity": ident.id, "access": nxt}
            elif action == "set_item_bots":
                domain = str(body.get("domain") or "").strip().lower()
                name = str(body.get("name") or "").strip()
                bots_raw = body.get("bots")
                if not isinstance(bots_raw, list):
                    raise ValueError("bots must be a list of identity ids")
                wanted = {str(b).strip() for b in bots_raw if str(b).strip()}
                updated_ids = []
                for bid in state.identities(ag_root):
                    ident = _load_identity(bid)
                    if (ident.directory / state.RETIRED).exists():
                        continue
                    with _access_policy_lock(ident):
                        nxt = access_mod.set_item_access(ident.access_policy(), domain, name, bid in wanted)
                        ident.set_access_policy(nxt)
                    _invalidate_live_access(server, bid)
                    updated_ids.append(bid)
                result = {"domain": domain, "name": name, "bots": sorted(wanted), "updated": updated_ids}
            elif action == "set_capability":
                if not raw_id:
                    raise ValueError("identity is required")
                ident = _load_identity(raw_id)
                cap = str(body.get("capability") or "").strip().lower()
                allowed = _require_access_bool(body.get("allowed"), "allowed")
                with _access_policy_lock(ident):
                    nxt = access_mod.set_capability(ident.access_policy(), cap, allowed)
                    ident.set_access_policy(nxt)
                _invalidate_live_access(server, ident.id)
                result = {"identity": ident.id, "access": nxt}
            elif action == "promote_skill":
                if not raw_id:
                    raise ValueError("identity is required")
                ident = _load_identity(raw_id)
                result = sources_mod.promote_learned_skill(ident, str(body.get("name") or ""), data_dir=data_dir)
                global_skills, shared_libs = _all_global_skills(server, data_dir)
            else:
                raise Problem(
                    f"no action {action!r} for access",
                    "the actions are set_mode, set_item, set_item_bots, set_capability and promote_skill",
                    code="no_action",
                )
        except Problem:
            raise
        except ValueError as error:
            raise Problem(str(error), "check identity, domain, item name, and mode", code="bad_access") from None

    current_id = None
    try:
        current_id = state.current(ag_root)
    except Exception:
        current_id = None
    all_ids = state.identities(ag_root)
    identities_rows = []
    target_ident = None
    all_learned_skills = []

    def _learned_for(ident_obj):
        from types import SimpleNamespace

        service = (getattr(server, "background", None) or {}).get("agent")
        live = None
        if service is not None:
            if hasattr(service, "lives") and isinstance(service.lives, dict):
                live = service.lives.get(ident_obj.id)
            elif hasattr(service, "life"):
                try:
                    live = service.life(ident_obj.id)
                except Exception:
                    live = None
        if live is not None and hasattr(live, "learning"):
            rows = live.learning.skills()
            for r in rows:
                src = r.get("source") or {}
                if src.get("chat") and src.get("time"):
                    src["expired"] = live.chats.expired(src["chat"], src["time"])
            return rows
        return Learning(SimpleNamespace(identity=ident_obj, clock=time.time)).skills()

    for bid in all_ids:
        ident = _load_identity(bid)
        is_retired = (ident.directory / state.RETIRED).exists()
        pol = ident.access_policy()
        identities_rows.append({
            "id": ident.id,
            "name": ident.name,
            "moved": is_retired,
            "current": ident.id == current_id,
            **ident.avatar_info(),
            "access": pol,
        })
        if all_learned and not is_retired:
            for srow in _learned_for(ident):
                all_learned_skills.append({
                    **srow,
                    "identity": ident.id,
                    "identity_name": ident.name,
                })
        if raw_id and ident.id == raw_id:
            target_ident = ident

    if target_ident is None and raw_id:
        raise Problem(f"no identity {raw_id!r}", "choose an existing Ghost Bot", code="no_identity")
    if target_ident is None and identities_rows:
        chosen_row = next((r for r in identities_rows if r.get("current") and not r.get("moved")), identities_rows[0])
        target_ident = _load_identity(chosen_row["id"])

    target_access = target_ident.access_policy() if target_ident is not None else access_mod.normalize_access(None)
    learned_skills = _learned_for(target_ident) if target_ident is not None else []
    caps = _capabilities_status(server, data_dir)

    return {
        "identity": target_ident.id if target_ident is not None else None,
        "access": target_access,
        "catalog": access_mod.describe_catalog(),
        "identities": identities_rows,
        "mcp_servers": mcp_rows,
        "global_skills": global_skills,
        "shared_libraries": shared_libs,
        "learned_skills": learned_skills,
        **({"all_learned_skills": all_learned_skills} if all_learned else {}),
        "capabilities": caps,
        **({"result": result} if result is not None else {}),
    }


api = {"dialogue": dialogue, "tree": tree, "own": own, "learned": learned, "access": access, "take": take, "calendar": calendar, "summary": summary,
       "settings": settings, "optimize": optimize, "approvals": approvals, "notifications": notifications, "life": life, "state": agent_state, "world": world, "chats": chats, "chat": chat, "stream": stream, "say": say, "steer": steer, "react": react, "commons": commons, "showcase": showcase, "feeds": feeds, "opened": opened,
       "queue": queue, "stop": stop, "background/stop": background_stop, "attach": attach, "compact": compact, "context": context, "commands": commands, "worktree": worktree,
       "new_chat": new_chat, "pause": pause, "resume": resume, "places": places, "memory": memory, "identities": identities, "identity": identity_change, "presets": presets, "avatar": avatar, "usage": usage,
       "recover": recover}


def identity(name=None, ask=None) -> dict:
    """The identity a terminal chat runs as: `name` (--identity), else the current or only
    one, else `ask(ids)` (None: an error). Its life is claimed for the calling process.
    {id, name, runtime, account, release}: runtime is what its conversations carry, account the
    folder of its spending account (harness.sdk.spending), release() lets go of the life when
    the chat closes."""
    chosen = Identity(state.resolve(name, ask=ask), create=False)
    claimed = chosen.live()
    runtime = {"identity": chosen.id, "account": str(chosen.account().directory)}
    return {"id": chosen.id, "name": chosen.name, "runtime": runtime, "account": runtime["account"],
            "release": (lambda: None) if claimed["attached"] else (lambda: state.release(chosen))}


# The channels (harness channels, /channels, Settings › Connectors) and harness library's
# skills, tree and memory (the core's harness library calls library_command).
from harness_agent.places.channels import channels as _channels  # noqa: E402
from harness_agent.frontends import library_main as library_command  # noqa: E402
from harness_agent.memory.sources import skill_sources as _skill_sources  # noqa: E402

api["channels"] = _channels
api["skill_sources"] = _skill_sources
