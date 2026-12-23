"""M4a commands: /scope /proposals /preview /go /advisor."""

from __future__ import annotations

import shlex
from typing import Any

from k3code.artifacts import write_artifact_file
from k3code.autonomy import advisor, autonomy_cfg
from k3code.autonomy import preview as preview_mod
from k3code.autonomy.proposals import LEARNED_KINDS, format_proposals
from k3code.autonomy.scope import SCOPES
from k3code.commands import CommandDef
from k3code.commands._util import split_args
from k3code.commands.menu import NO_UI_FLAG, Action, Choice, Menu, MenuState, NothingToChoose, Step
from k3code.commands.ultra_cmd import JobSpec, start_spec
from k3code.errors import ChainExhausted
from k3code.learning import curator


def _msg(text: str, **extra: Any) -> dict[str, Any]:
    # "output" is what the TUI's slash handler shows for results it does not parse (type "message")
    return {"type": "message", "message": text, "output": text, **extra}


def _live(ctx: Any, session_id: str | None) -> Any:
    return ctx.sessions.get(session_id) if session_id else None


class ScopeCommand(CommandDef):
    menu = Menu(
        "How big is the next task?",
        (
            *(Action(s, (s,), f"treat the next task as {s}") for s in SCOPES),
            Action("auto", ("auto",), "classify each task"),
            Action("Show", (NO_UI_FLAG,), "the scope set for the next task"),
        ),
    )

    def __init__(self) -> None:
        super().__init__(name="scope", help=f"Override the scope of the next task: /scope <{'|'.join(SCOPES)}|auto>")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        live = _live(ctx, session_id)
        if live is None:
            return _msg("No active session.")
        if not arg:
            cur = live.scope_override or "auto (classified per task)"
            return _msg(f"Scope for the next task: {cur}. Usage: /scope <{'|'.join(SCOPES)}|auto>")
        level = arg.strip().lower()
        if level == "auto":
            live.scope_override = None
            return _msg("Scope override cleared; the next task is classified.")
        if level not in SCOPES:
            return _msg(f"Unknown scope: {level} ({'|'.join(SCOPES)}|auto)")
        live.scope_override = level
        if hasattr(ctx, "learning"):
            ctx.learning.record("scope", live, subject="override", choice=level)
        return _msg(f"The next task will be treated as '{level}' (danger checks still apply).")


def _one_line(text: str, limit: int = 100) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _proposal(question: str, *, pending: bool = True) -> tuple[tuple[Step, ...], ...]:
    """The page that picks a proposal: a pending one, or any of them with the pending ones first."""

    async def choices(state: MenuState) -> list[Choice]:
        items = sorted(state.ctx.autonomy.proposals.all(), key=lambda p: p.status != "pending")
        if pending:
            items = [p for p in items if p.status == "pending"]
        if not items:
            raise NothingToChoose("No pending proposals." if pending else "No proposals.")
        return [Choice(f"{p.id} [{p.kind}]", (p.id,), f"{p.status}: {_one_line(p.text)}") for p in items]

    return ((Step("Proposal", question, choices),),)


_BODY_EXCERPT = 1500  # the accept confirmation cuts a long SKILL.md or file body here


def _clip(text: str, limit: int | None, pid: str) -> str:
    text = text.rstrip()
    if limit is None or len(text) <= limit:
        return text
    return f"{text[:limit].rstrip()}\n… see /proposals show {pid}"


def _pick(d: dict[str, Any], *keys: str) -> str:
    return ", ".join(f"{k}={d[k]}" for k in keys if d.get(k) not in (None, "", [], {}))


def _payload_lines(p: Any, limit: int | None = None) -> list[str]:
    """What accepting a learned proposal applies, for `/proposals show` (limit None) and the accept confirmation."""
    pl = p.payload
    if p.kind == "skill" and pl.get("op") == "save":
        body = curator.draft_text(pl) or pl.get("body") or "(the draft is gone)"
        return ["", "SKILL.md that accepting saves:", _clip(str(body), limit, p.id)]
    if p.kind == "permission_rule":
        if pl.get("auto_do"):
            return [
                f"Effect: auto mode approves high-risk plans without asking in {pl.get('project') or '(no project)'}"
            ]
        return [f"Rule: {_pick(pl, 'tool', 'pattern', 'action', 'scope')}"]
    kind, op = pl.get("type"), pl.get("op")
    if op == "recipe" and kind == "skill":
        return [f"Pins skills: {', '.join(str(n) for n in pl.get('skills') or [])}"]
    if op == "recipe" and kind == "commands":
        cmds = pl.get("commands") or {}
        return [f"Commands ({pl.get('stack')}@{pl.get('dir', '.')}):", *(f"  {k}: {v}" for k, v in cmds.items())]
    if kind == "rule" or op == "allow_rules":
        rules = pl.get("rules") or []
        return [
            "Rules:",
            *(f"  {_pick(r, 'tool', 'pattern', 'action')}" for r in rules),
        ]
    if op == "recipe" and kind == "mcp":
        srv = pl.get("server") or {}
        return [f"MCP server {pl.get('name')}: {_pick(srv, 'command', 'args', 'url', 'bearer_env')}"]
    if op == "recipe" and kind == "hook":
        entry = pl.get("entry") or {}
        return [f"Hook on {pl.get('event') or 'PostToolUse'}: {_pick(entry, 'command', 'matcher', 'project')}"]
    if op == "write_file":
        return [f"Writes {pl.get('path')}:", _clip(str(pl.get("content") or ""), limit, p.id)]
    if op == "draft_memory":
        return [f"Drafts and writes {pl.get('path')}"]
    if p.kind == "preference":
        return [f"Remembers: {pl.get('text')}"]
    if p.kind == "project_gotcha":
        return [f"Adds the pitfall: {pl.get('line')}"]
    if p.kind == "optimizer":
        return [f"Overlay: {pl.get('overlay') or {'task_tiers': pl.get('task_tiers')}}"]
    return []


async def _confirm_dismiss(state: MenuState) -> str:
    p = state.ctx.autonomy.proposals.get(state.args[-1])
    if p is None:
        raise NothingToChoose(f"No such proposal: {state.args[-1]}")
    return f"Dismiss the proposal “{p.text}” for good? It will not come back."


async def _confirm_accept(state: MenuState) -> str:
    p = state.ctx.autonomy.proposals.get(state.args[-1])
    if p is None:
        raise NothingToChoose(f"No such proposal: {state.args[-1]}")
    lines = [f"Accept {p.id} [{p.kind}]? It will do this:", p.text, p.action, *_payload_lines(p, _BODY_EXCERPT)]
    return "\n".join(lines)


MENU = Menu(
    "What do you want to do with proposals?",
    (
        Action("Show", ("show",), "read one in full", _proposal("Show which proposal?", pending=False)),
        Action(
            "Accept", ("accept",), "do what it suggests", _proposal("Accept which proposal?"), confirm=_confirm_accept
        ),
        Action(
            "Dismiss",
            ("dismiss",),
            "never suggest it again",
            _proposal("Dismiss which proposal?"),
            confirm=_confirm_dismiss,
        ),
        Action("All", ("all",), "list them all, answered ones too"),
    ),
)


class ProposalsCommand(CommandDef):
    menu = MENU

    def __init__(self) -> None:
        super().__init__(name="proposals", help="List proposals: /proposals [all|show <id>|accept <id>|dismiss <id>]")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        store = ctx.autonomy.proposals
        parts = arg.split()
        if parts[:1] == ["show"]:
            if len(parts) < 2:
                return _msg("Usage: /proposals show <id>")
            p = store.get(parts[1])
            if p is None:
                return _msg(f"No such proposal: {parts[1]}")
            lines = [f"{p.id} [{p.kind}] ({p.status})", p.text, f"Accepting: {p.action}"]
            lines += _payload_lines(p)
            return _msg("\n".join(lines))
        if parts[:1] in (["accept"], ["dismiss"]):
            if len(parts) < 2:
                return _msg(f"Usage: /proposals {parts[0]} <id>")
            p = store.get(parts[1])
            if p is None:
                return _msg(f"No such proposal: {parts[1]}")
            hub = getattr(ctx, "learning", None)
            live = _live(ctx, session_id)
            if parts[0] == "dismiss":
                store.set_status(p.id, "dismissed")
                curator.discard_draft(p.payload)  # a skill card's draft has no use once its card is answered
                if hub is not None:
                    hub.decide(p, "dismiss", live)
                return _msg(f"Dismissed {p.id}; it will not come back.")
            handled = hub is not None and p.kind in LEARNED_KINDS and p.payload.get("op") != "send"
            applied = await hub.apply(p, live) if handled else ""  # raises: the card stays pending, to retry
            store.set_status(p.id, "accepted")
            if hub is not None:
                hub.decide(p, "accept", live)
            if handled:
                return _msg(f"Accepted {p.id}: {applied}")
            return {"type": "send", "message": p.action, "text": p.action, "notice": f"Accepted {p.id}: {p.text}"}
        items = store.all()
        if parts[:1] != ["all"]:
            items = [p for p in items if p.status == "pending"]
        return _msg(format_proposals(items))


class PreviewCommand(CommandDef):
    def __init__(self) -> None:
        super().__init__(name="preview", help="Fast sketch of a task's result, no changes: /preview <task>")

    async def prepare(self, ctx: Any, live: Any, arg: str, *, context: str = "") -> JobSpec | dict[str, Any]:
        if not arg:
            return _msg("Usage: /preview <task>")
        task = arg.strip() or arg

        async def job() -> str:
            timeout = float(autonomy_cfg(ctx.config)["preview_timeout"])
            try:
                text = await preview_mod.preview(ctx.model_caller, task, session_id=live.session_id, timeout=timeout)
            except TimeoutError:
                return f"Preview timed out after {timeout:.0f}s; try a shorter task."
            except ChainExhausted as e:  # e.g. "all providers rate-limited until HH:MM"
                return f"Preview unavailable: {e}"
            live.stored.meta["preview_task"] = task
            write_artifact_file(
                ctx,
                "preview",
                ctx._home() / "artifacts" / "preview",
                f"preview {task}",
                text,
                session=live.session_id,
            )
            return text

        return JobSpec(
            f"/preview {task}",
            job,
            "Sketching the task's result (no changes)…",
        )

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        live = _live(ctx, session_id)
        if live is None:
            return _msg("No active session.")
        if getattr(live, "streaming", False):  # the running turn's persist would overwrite the transcript rows
            return _msg("A turn is running in this session; /preview when it ends (or /stop it).")
        return start_spec(ctx, live, await self.prepare(ctx, live, arg))


class GoCommand(CommandDef):
    def __init__(self) -> None:
        super().__init__(name="go", help="Run the last previewed task for real (scope gate applies)")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        live = _live(ctx, session_id)
        from k3code.commands.ultra_cmd import go_for_ultraplan

        if (planned := go_for_ultraplan(live)) is not None:
            ctx.store.save(live.stored)
            return planned
        task = (live.stored.meta.get("preview_task") if live else None) or ""
        if not task:
            return _msg("Nothing to run: use /preview <task> first.")
        return {"type": "send", "message": task, "text": task, "notice": f"Running for real: {task}"}


ADVISOR_USAGE = (
    "/advisor <name> sets it and keeps it for new sessions (--session: this session only); "
    "/advisor ask [question]: one-shot critique; /advisor accept: add it to the conversation"
)


SAME_MODEL_NOTE = (
    "\nNote: the strong tier is the same model as the main one, so the advisor gives no second opinion. "
    "Set a stronger model as tiers.strong (or models.strong) in your config, or pick one with /advisor <model-key>."
)


def _same_model_note(config: Any, key: str) -> str:
    return SAME_MODEL_NOTE if key in (advisor.STRONG, advisor.AUTO) and advisor.strong_is_main(config) else ""


def _advisor_label(key: str) -> str:
    return "off" if not key else "auto" if key == advisor.AUTO else "strong tier" if key == advisor.STRONG else key


def _alias_ids(config: Any) -> dict[str, set[str]]:
    """Alias -> the real model ids it names (``model_aliases`` and every provider block's ``aliases``)."""
    out: dict[str, set[str]] = {}
    blocks = [getattr(p, "aliases", None) or {} for p in config.providers]
    for names in [getattr(config, "model_aliases", None) or {}, *blocks]:
        for model_id, name in names.items():
            if name:
                out.setdefault(str(name), set()).add(model_id)
    return out


def _key_for_id(config: Any, model_id: str, provider: str) -> str:
    """The one model key whose spec names ``model_id``; ``strong`` for the advisor tier's own model; else ''."""
    from k3code.commands.tune import _spec_ids

    keys = {k for p in config.providers for k, spec in p.models.items() if model_id in _spec_ids(spec)}
    if len(keys) == 1:
        return keys.pop()
    if not keys and model_id == advisor.advisor_model_id(config, advisor.STRONG, provider):
        return advisor.STRONG
    return ""


def resolve_advisor(config: Any, name: str, provider: str = "") -> str | None:
    """What ``/advisor <name>`` stores: "" (off), ``auto``, ``strong`` or a model key; an alias or a real model id
    resolves to its model key. None: not one of the choices."""
    from k3code.commands.tune import known_model_keys

    low = name.lower()
    if low in ("off", "none"):
        return ""
    if low in ("on", advisor.AUTO):
        return advisor.AUTO
    if low == advisor.STRONG:
        return advisor.STRONG
    exact = _model_key(config, name, provider)
    if exact is not None:
        return exact
    # any case, as for the words above: a key or alias that differs only in case, when all such name one model key
    near = {n for n in (*known_model_keys(config), *_alias_ids(config)) if n.lower() == low}
    keys = {_model_key(config, n, provider) for n in near}
    return keys.pop() if len(keys) == 1 and None not in keys else None


def _model_key(config: Any, name: str, provider: str) -> str | None:
    """The model key (or ``strong``) ``name``, a model key, alias or real model id matched exactly, names; else None."""
    from k3code.commands.tune import known_model_keys

    if name in known_model_keys(config):
        return name
    keys = {_key_for_id(config, i, provider) for i in _alias_ids(config).get(name) or {name}}
    return keys.pop() if len(keys) == 1 and "" not in keys else None


def advisor_options(config: Any, provider: str = "") -> list[str]:
    """The names ``/advisor`` lists: off, auto, strong, the model keys and the aliases that resolve (model ids are
    accepted too, but not listed)."""
    from k3code.commands.tune import known_model_keys

    keys = sorted(known_model_keys(config))
    aliases = sorted(
        a for a in _alias_ids(config) if a not in keys and resolve_advisor(config, a, provider) is not None
    )
    return ["off", advisor.AUTO, advisor.STRONG, *keys, *aliases]


#: An input this long is shown cut in the refusal.
SHOWN_INPUT_CHARS = 30


def _refused(config: Any, text: str, provider: str) -> dict[str, Any]:
    shown = text if len(text) <= SHOWN_INPUT_CHARS else text[: SHOWN_INPUT_CHARS - 1] + "…"
    return _msg(f"'{shown}' can't be used as an advisor. Options: {', '.join(advisor_options(config, provider))}")


async def _advisors(state: MenuState) -> list[Choice]:
    live = _live(state.ctx, state.session_id)
    names = advisor_options(state.ctx.config, live.stored.provider if live is not None else "")
    # the handler splits at spaces and knows two words and the flags itself: such a name cannot be typed either
    return [
        Choice(n, (n,))
        for n in dict.fromkeys(names)
        if shlex.quote(n) == n and n not in ("ask", "accept") and not n.startswith("--")
    ]


_ADVISOR = ((Step("Advisor", "Which advisor may the model consult?", _advisors),),)
_QUESTION = Step("Question", "What should it look at?", (Choice("the work so far", ("--",)),), text=("--",))


class AdvisorCommand(CommandDef):
    menu = Menu(
        "What do you want to do with the advisor?",
        (
            Action("Set", (), "save it in your config, for new sessions too", _ADVISOR),
            Action("Set for this session", ("--session",), "not saved", _ADVISOR),
            Action("Ask", ("ask",), "one critique, not part of the conversation", ((_QUESTION,),)),
            Action("Accept", ("accept",), "add the last critique to the conversation"),
            Action("Show", (NO_UI_FLAG,), "the current advisor and all names"),
        ),
    )

    def __init__(self) -> None:
        super().__init__(
            name="advisor",
            help="Advisor the model can consult: /advisor [<name>|auto|strong|off] [--session] | ask [question] | "
            "accept",
        )

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        live = _live(ctx, session_id)
        words = arg.split()
        if words[:2] == ["ask", "--"]:  # the menu's form: the question is one shell word; typed text is taken as is
            rest = arg.split(None, 2)[2] if len(words) > 2 else ""
            try:
                parsed = shlex.split(rest)
            except ValueError:
                parsed = []
            return await self._ask(ctx, live, parsed[0] if len(parsed) == 1 else rest)
        session_only = "--session" in words
        words = [w for w in words if w not in ("--default", "--session")]  # --default: the old spelling, a no-op
        head = words[0] if words else ""
        if head == "accept":
            return self._accept(ctx, live)
        if head == "ask":
            return await self._ask(ctx, live, " ".join(words[1:]))
        default = str(autonomy_cfg(ctx.config).get("advisor", "") or "")
        meta = live.stored.meta if live is not None else None
        pinned = live.stored.provider if live is not None else ""
        if not head:
            cur = advisor.session_advisor(meta, default)
            line = f"Advisor: {_advisor_label(cur)}"
            if cur == advisor.AUTO:  # say what auto means for this session right now
                model = (live.stored.model if live is not None else "") or ctx.config.default_model
                now = advisor.effective_advisor(ctx.config, meta, model, pinned)
                target = advisor.advisor_model_id(ctx.config, advisor.STRONG, pinned)
                line += f" -> {target}" if now else " (no advisor tool: the strong tier is the main model)"
            elif cur:
                line += f" -> {advisor.advisor_model_id(ctx.config, cur, pinned) or '?'}"
                line += _same_model_note(ctx.config, cur)
            options = ", ".join(advisor_options(ctx.config, pinned))
            return _msg(f"{line}\nOptions: {options}. {ADVISOR_USAGE}", advisor=cur or None)
        key = resolve_advisor(ctx.config, head, pinned) if len(words) == 1 else None
        if key is None:  # never a model call: the one-shot critique is only /advisor ask
            return _refused(ctx.config, " ".join(words), pinned)
        if session_only and live is None:
            return _msg("No active session: --session needs one.")
        if live is not None:
            live.stored.meta[advisor.META_KEY] = key
            ctx.store.save(live.stored)
        if not session_only:  # kept for new sessions, as Claude Code keeps it
            from k3code import confio
            from k3code.paths import user_config_path

            confio.set_in_place(user_config_path(), "autonomy.advisor", key)  # the rest of the file stays as written
            from k3code.commands._util import session_cwd

            ctx.apply_file_config(session_cwd(ctx, session_id))
        where = (
            "this session only"
            if session_only
            else "this session and the default"
            if live is not None
            else "the default"
        )
        if not key:
            return _msg(f"Advisor off for {where}.", advisor=None)
        target = advisor.advisor_model_id(ctx.config, advisor.STRONG if key == advisor.AUTO else key, pinned)
        return _msg(
            f"Advisor set to {_advisor_label(key)} ({target}) for {where}: the model can consult it with the "
            f"`advisor` tool from the next turn.{_same_model_note(ctx.config, key)}",
            advisor=key,
        )

    @staticmethod
    def _accept(ctx: Any, live: Any) -> dict[str, Any]:
        if live is None:
            return _msg("No active session.")
        if not live.pending_advisor:
            return _msg("No advisor review waiting; run /advisor ask first.")
        if getattr(live, "streaming", False):
            # mid-turn the loop owns the transcript (its persist overwrites stored rows): steer it in instead
            live.steer_queue.append(f"Advisor review:\n{live.pending_advisor}")
            live.pending_advisor = ""
            return _msg("Advisor review added to the running turn.")
        live.messages = [*live.messages, {"role": "user", "content": f"Advisor review:\n{live.pending_advisor}"}]
        ctx.store.save(live.stored)
        return _msg("Advisor review added to the conversation.")

    @staticmethod
    async def _ask(ctx: Any, live: Any, question: str) -> dict[str, Any]:
        if live is None:
            return _msg("No active session.")
        cfg = autonomy_cfg(ctx.config)
        context = await advisor.condensed_context(
            ctx.model_caller,
            live.stored.messages,
            threshold=int(cfg["advisor_compact_chars"]),
            session_id=live.session_id,
        )
        key = advisor.effective_advisor(
            ctx.config, live.stored.meta, live.stored.model or ctx.config.default_model, live.stored.provider
        )
        router = None
        if key and key != advisor.STRONG and hasattr(ctx, "_router_for"):
            router = ctx._router_for(key)
        text = await advisor.advise(ctx.model_caller, context, question, session_id=live.session_id, router=router)
        live.pending_advisor = text
        live.emit("advisor.show", {"session_id": live.session_id, "text": text, "question": question})
        return _msg(text + "\n\n(side note: not in the conversation; /advisor accept to add it)", tag="advisor")
