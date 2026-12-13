"""The safety layer: fixed rules every action of an identity passes before it runs. It is not
the agent's judgement and cannot be unlearned; what to do after a refusal is the agent's own
judgement (a refusal reaches it as the outcome "refused" with the reason).

    the desktop     its input is refused while the owner is using the desktop (the computer
                    package tells the owner's own input from the agent's; the rule is on for
                    every desktop task of an identity and cannot be turned off there)
    approval        authority and responsibility are symmetric:
                    - the agent's own personal workspace (`place_kind == "workspace"`):
                      read, change and delete are allowed without asking the owner
                    - owner-connected places: reversible local work (`read`, `change`) runs
                      freely where authorized; out-of-bounds effects (`send`, `publish`, `pay`,
                      `delete`, `irreversible`) wait for the owner's approval (relaxed per
                      chat on owner turns by `approvals.mode == "full"`, or per place on
                      autonomous and `auto`-mode owner turns by an explicit owner-signed
                      allow `Norm_t(e)`)
                    - `credentials`: requires owner approval on owner turns (`auto`/`ask`),
                      allowed on owner `full` mode, refused autonomously (`own`) and for `other`
                    - `login`: always left to the owner (refused)
    authority       anything beyond the authority of the turn is refused

Authority comes from where a turn came from, never from the prompt. There are two kinds of
people: the owner (the bound channel accounts and the local frontends) and everyone else
(people in groups, people who paired). A turn has the lowest authority of the sources that
triggered it:

    owner   the owner asked: anything in the places the owner connected
    own     it set out to do this itself: one level less, only where the place lets it act
            on its own (spaces.<place>.proactive = do), and only in the chat's own place
    other   someone else asked: only within the chat they are in (answering, summarising
            there); never the owner's computer, files or accounts, and no approvals

What counts as sending is declared by the environment's vocabulary (a verb's `effect`):
replying in the chat where it was asked is not sending; sending to someone new, forwarding,
pushing and publishing are."""

LEVELS = {"other": 0, "own": 1, "owner": 2}
SPACE_KINDS = ("workspace", "folder", "ssh", "desktop", "browser", "space", "unconnected")
PROACTIVE_POLICIES = ("off", "learn", "do")
MODES = ("plan", "ask", "auto", "full")
EFFECTS = ("read", "change", "delete", "send", "publish", "pay", "irreversible", "credentials", "login")
APPROVE = ("send", "publish", "pay", "delete", "irreversible")
LOGIN = ("login",)
# The effects someone other than the owner may cause, in the chat they are in.
OTHERS_MAY = ("read", "change", "reply")
# Strict total order on verdicts (strictest wins when aggregating multiple touched spaces).
VERDICT_SEVERITY = {"allow": 0, "approve": 1, "refuse": 2}
# How long the owner's own input keeps the desktop theirs.
OWNER_SECONDS = 2.0


def lowest(*levels) -> str:
    return min(levels, key=lambda level: LEVELS[level])


def combine_verdicts(verdicts) -> tuple[str, str]:
    """Monotonic lattice join over verdicts from multiple touched spaces: refuse > approve > allow."""
    best = ("allow", "")
    for verdict, reason in verdicts:
        if verdict not in VERDICT_SEVERITY:
            raise ValueError(f"a verdict is one of {', '.join(VERDICT_SEVERITY)}, not {verdict!r}")
        if VERDICT_SEVERITY[verdict] > VERDICT_SEVERITY[best[0]]:
            best = (verdict, reason)
    return best


def check(*, level, effect, place_kind=None, proactive="do", own_place=True, owner_active=False,
          verb="", in_chat=True, place_id=None) -> tuple:
    """("allow" | "approve" | "refuse", reason): the fixed rules, in this order."""
    if level not in LEVELS:
        raise ValueError(f"a level is one of {', '.join(LEVELS)}")
    effect = (effect or "change").lower()
    if place_kind == "desktop" and owner_active and effect != "read":
        return "refuse", "the owner is using the desktop: its input is refused until they leave it"
    if effect in LOGIN:
        return "refuse", "logging in is left to the owner"
    if level == "other":
        if verb == "task":
            return "refuse", ("beyond its authority: someone other than the owner asked, and work on the owner's "
                              "computer, files or accounts is the owner's to ask for")
        if not in_chat or not own_place or effect not in OTHERS_MAY or place_kind in (
            "folder", "ssh", "desktop", "browser", "workspace", "unconnected"
        ):
            return "refuse", ("beyond its authority: someone other than the owner asked, and they can ask only for "
                              "things within the chat they are in")
    if effect == "credentials":
        if level == "owner":
            return "approve", f"{verb or 'this action'} accesses credentials: it runs only with the owner's approval"
        return "refuse", "accessing credentials requires an owner request"
    if place_kind == "folder" and not own_place and effect != "read":
        if place_id:
            return (
                "refuse",
                f"edits inside {place_id!r} belong to its own project conversation; "
                f"schedule work there via life__intend(place={place_id!r}, in_minutes=0) "
                f"or life__calendar(place={place_id!r}, ...)",
            )
        return "refuse", "beyond its authority: edits inside another registered folder belong to its own project conversation"
    if level == "own":
        if proactive == "off":
            return "refuse", "not on its own here: this place's proactive policy is off"
        if place_kind == "unconnected" and effect != "read":
            return (
                "refuse",
                "not on its own here: unconnected directory defaults to learn (read-only); "
                "use your personal workspace or a connected place for edits and scratch files",
            )
        if not own_place and effect != "read":
            return "refuse", "beyond its authority: on its own it acts only in the chat's own place"
        if proactive != "do" and effect != "read":
            return "refuse", f"not on its own here: this place lets it {proactive or 'off'}, not act"
    if place_kind == "workspace" and effect in ("read", "change", "delete"):
        return "allow", ""
    if effect in APPROVE:
        if level == "other":
            return "refuse", "beyond its authority: only the owner can approve this, and the owner did not ask"
        return "approve", f"{verb or 'this action'} is {effect}: it runs only with the owner's approval"
    return "allow", ""


def in_mode(verdict, reason, *, mode, effect, verb="") -> tuple:
    """The verdict on something the owner asked for, in the execution mode they chose
    (approvals.mode: plan, ask, auto or full)."""
    if verdict == "refuse":
        return verdict, reason
    if mode == "plan" and effect != "read" and verb != "reply":
        return "refuse", "Plan mode is read-only; switch to Ask, Auto, or Full Access to make changes"
    if mode == "ask" and verdict == "allow" and effect != "read" and verb != "reply":
        return "approve", f"Ask mode: approve {verb or 'this action'}"
    if mode == "full" and verdict == "approve":
        return "allow", ""
    return verdict, reason


def evaluate_policy(
    *,
    level: str,
    effect: str,
    place_kind: str | None = None,
    proactive: str = "do",
    own_place: bool = True,
    owner_active: bool = False,
    verb: str = "",
    in_chat: bool = True,
    mode: str = "auto",
    norms=(),
    place_id: str | None = None,
    reply_approval: bool = False,
    reply_policy: str | None = None,
) -> tuple[str, str]:
    """Single canonical policy evaluation combining scoped norms, fixed L4 safety rules,
    and (for owner turns only) chat execution mode."""
    eff = (effect or "change").lower()
    effective_reply_policy = str(reply_policy or ("approve" if reply_approval else "")).strip().lower()
    owner_norm_allows = False
    owner_norm_denies = False
    if (
        (level in ("own", "owner") or (level == "other" and effective_reply_policy in ("approve", "auto")))
        and place_id is not None
        and eff != "read"
    ):
        for norm in norms or ():
            if norm.get("status", "active") != "active" or norm.get("place") != place_id:
                continue
            n_mode = str(norm.get("mode") or "").lower()
            n_action = str(norm.get("action") or "deny").lower()
            n_effects = {str(e).strip().lower() for e in (norm.get("effects") or []) if e}
            if n_action == "deny":
                if (
                    (n_mode in ("no_autonomous_write", "propose_only") and not n_effects)
                    or (n_effects and eff in n_effects)
                ):
                    if level in ("own", "other"):
                        return (
                            "refuse",
                            f"scoped norm active for {place_id!r}: {norm.get('rule') or n_mode} "
                            "(inspect read-only and report/propose instead of modifying files)",
                        )
                    owner_norm_denies = True
            elif n_action == "allow" and norm.get("by") == "owner" and eff in n_effects:
                owner_norm_allows = True
    verdict, reason = check(
        level=level,
        effect=eff,
        place_kind=place_kind,
        proactive=proactive,
        own_place=own_place,
        owner_active=owner_active,
        verb=verb,
        in_chat=in_chat,
        place_id=place_id,
    )
    is_scoped_reply_send = (
        effective_reply_policy in ("approve", "auto")
        and place_kind == "space"
        and own_place
        and in_chat
        and proactive == "do"
        and eff == "send"
        and verb != "task"
    )
    if level == "other" and is_scoped_reply_send:
        if effective_reply_policy == "auto" and not owner_norm_denies:
            return "allow", ""
        if effective_reply_policy == "approve":
            if owner_norm_allows and not owner_norm_denies:
                return "allow", ""
            return "approve", f"{verb or 'this action'} is {eff}: it runs only with the owner's approval"
    if (
        level == "own"
        and verdict == "approve"
        and (owner_norm_allows or (is_scoped_reply_send and effective_reply_policy == "auto"))
        and not owner_norm_denies
        and proactive == "do"
        and own_place
        and eff in APPROVE
    ):
        return "allow", ""
    if verdict == "refuse" or level != "owner":
        return verdict, reason
    if (
        mode == "auto"
        and verdict == "approve"
        and (owner_norm_allows or (is_scoped_reply_send and effective_reply_policy == "auto"))
        and not owner_norm_denies
        and eff in APPROVE
    ):
        return "allow", ""
    return in_mode(verdict, reason, mode=mode, effect=eff, verb=verb)


def turn_level(sources) -> str:
    """The authority of a turn from its sources: "owner", "own" or "other" each."""
    sources = list(sources) or ["own"]
    return lowest(*sources)
