"""``/advisor``: a stronger model the session's main model consults, kept out of the main context.

Two paths share one call: the session advisor (``/advisor <name>``: a model key, alias or model id, ``auto``,
``strong`` or ``off``) gives the main model an ``advisor`` tool for plans, reviews and when it is stuck (Claude Code's
advisor mode); ``/advisor ask`` is a one-shot critique."""

from __future__ import annotations

import json
import re
from typing import Any

from k3code.context_budget import context_window
from k3code.providers.types import Message, ToolSpec, is_late_result, late_result_tool
from k3code.routing.tiers import TaskKind, Tier, active_provider, tier_model_specs

ADVISOR_SYSTEM = (
    "You are a senior engineer reviewing a coding agent's work with the user. Be critical and concrete: "
    "judge the approach, name the risks, and give the next steps. Keep it under 250 words."
)
BRIEF_SYSTEM = ADVISOR_SYSTEM + " This is a brief critique of a freshly approved plan: at most 5 bullets."
DONE_SYSTEM = (
    "You decide whether a goal is really done. Reply with ONE JSON object: "
    '{"blocking": bool, "issues": [str]}. blocking=true only for issues that mean the goal is NOT met '
    "(failing tests, missing requirement, unverified claim)."
)
TOOL_SYSTEM = (
    "You are the advisor of a coding agent: a stronger model it consults mid-task when it needs a plan, a review, "
    "or is stuck. You see its question and the conversation so far, and you cannot run tools. Answer the question "
    "directly: give a concrete plan or diagnosis, name wrong assumptions and risks, and say what to check next. "
    "Under 400 words."
)
SUMMARY_SYSTEM = (
    "Summarize this coding conversation for the agent that continues it: the goal, decisions, files read and "
    "changed (exact paths), commands run and their results, open problems, and the next step. Max 400 words."
)


#: ``/advisor on`` without a model key: the strong tier of the configured routing.
STRONG = "strong"
#: Session meta key; present (even empty) means the session chose, absent means the config default applies.
META_KEY = "advisor"

TOOL_SPEC = ToolSpec(
    name="advisor",
    description=(
        "Consult your advisor, a stronger model. It sees the whole conversation so far, so you can call it with no "
        "arguments for a general review, or pass one precise question. Use it before committing to a large or risky "
        "plan, when you are stuck after a couple of failed attempts, to decide between approaches, and to review a "
        "risky change before you finish. Calls are slow and costly: use it sparingly."
    ),
    parameters={
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "What you need: a plan, a diagnosis, a review, a decision."},
            "context": {
                "type": "string",
                "description": "Optional facts the advisor cannot see in the conversation (file excerpts, errors).",
            },
        },
    },
    side_effect=False,
)
PROMPT_NOTE = (
    "You have an advisor: a stronger model reachable through the `advisor` tool. It sees the whole conversation, so "
    "call it with no arguments or with one precise question. Consult it before you commit to a large or risky plan "
    "(after a first look at the code, before you write), when you are stuck after a couple of failed attempts, when "
    "you must decide between approaches, and once before you declare a risky change done. Make your result durable "
    "first (write the file, commit) so a slow call cannot lose it. Give its advice serious weight; if you have "
    "primary evidence that contradicts it, say so in a second call instead of silently switching. Otherwise work on "
    "your own. It cannot run tools, so put the facts it needs into the question."
)


def strong_is_main(config: Any, provider: str = "") -> bool:
    """The strong tier resolves to the model the session runs on: ``/advisor strong`` then asks the same model, and
    ``auto`` (``/advisor on``) turns itself off. Judged on the provider block turns try first (``provider``, else
    ``default_provider``, else the first block), since other blocks only matter when that one fails."""
    name = active_provider(config, provider)
    names = [p.name for p in config.providers]
    strong = dict(zip(names, tier_model_specs(config, Tier.STRONG), strict=True))
    main = dict(zip(names, tier_model_specs(config, Tier.MAIN), strict=True))
    return bool(name) and strong.get(name) == main.get(name)


def session_advisor(meta: dict[str, Any] | None, default: str = "") -> str:
    """The session's advisor: a model key, :data:`STRONG`, or "" when off. The session's choice beats the default."""
    if meta and META_KEY in meta:
        return str(meta.get(META_KEY) or "")
    return str(default or "")


#: Config / session value for "the advisor picks itself": the strong tier, when it is not the main model.
AUTO = "auto"


def effective_advisor(config: Any, meta: dict[str, Any] | None, model_key: str, provider: str = "") -> str:
    """The advisor to use now: "" (off), :data:`STRONG` or a model key; ``auto`` becomes the advisor tier when its
    first model differs from the main model's, else "" (a model consulting itself adds nothing)."""
    from k3code.autonomy import autonomy_cfg  # local: this module is imported by the package
    from k3code.commands import tune  # local: tune imports routing, which imports this package
    from k3code.routing.tiers import tier_for

    raw = session_advisor(meta, str(autonomy_cfg(config).get("advisor", AUTO) or ""))
    if raw != AUTO:
        return raw
    tier = tier_for(TaskKind.ADVISOR, getattr(config, "task_tiers", None))
    advisor_chain = tune._chain_for(config, model_key, provider, tier)
    main_chain = tune._chain_for(config, model_key, provider)
    if advisor_chain and main_chain and advisor_chain[0][1] != main_chain[0][1]:
        return STRONG
    return ""


def _advisor_ids(config: Any, key: str, provider: str) -> list[str]:
    """The real model ids the advisor ``key`` (:data:`STRONG` or a model key) asks, in fallback order."""
    from k3code.commands import tune  # local: tune imports routing, which imports this package
    from k3code.routing.tiers import tier_for

    if key == STRONG:
        tier = tier_for(TaskKind.ADVISOR, getattr(config, "task_tiers", None))
        return [m for _, m in tune._chain_for(config, "", provider, tier)]
    return [m for _, m in tune._chain_for(config, key, provider)]


def advisor_model_id(config: Any, key: str, provider: str = "") -> str:
    """The real model id the advisor ``key`` (:data:`STRONG` or a model key) asks first; '' when none."""
    ids = _advisor_ids(config, key, provider)
    return ids[0] if ids else ""


def advisor_window(config: Any, key: str, provider: str = "") -> int:
    """The smallest context window among the models the advisor ``key`` may fall back to (as
    :func:`~k3code.context_budget.router_window` for a turn), so what it is sent fits whichever one answers."""
    return min(context_window(config, m) for m in _advisor_ids(config, key, provider) or [""])


#: The advisor tool forwards the conversation whole while it fits this share of the advisor model's context window
#: (Claude Code forwards it all); past it the oldest tool results are cut first, then the old part is summarized.
BUDGET_RATIO = 0.6
#: One tool result (or one call's arguments) the advisor tool forwards is cut to this, so one huge output cannot eat
#: the budget; the oldest results are cut to SHORT_RESULT_CHARS when the conversation does not fit.
RESULT_CAP_CHARS = 20_000
SHORT_RESULT_CHARS = 300


def _clip(text: str, limit: int | None, mark: bool) -> str:
    if limit is None or len(text) <= limit:
        return text
    return text[:limit] + (f" [... {len(text) - limit} chars cut]" if mark else "")


def _is_tool_output(m: Message | dict[str, Any]) -> bool:
    return (m.get("role") if isinstance(m, dict) else m.role) == "tool" or is_late_result(m)


def _message_lines(
    m: Message | dict[str, Any], per_message: int | None, per_arg: int | None, mark: bool = False
) -> list[str]:
    """One message as transcript lines (None: no cap); the system prompt gives none."""
    if isinstance(m, dict):
        role, content, calls = m.get("role"), m.get("content") or "", m.get("tool_calls") or []
        call_items = [(c.get("name", "?"), c.get("arguments", {})) for c in calls if isinstance(c, dict)]
        tool_name = m.get("name")
    else:
        role, content = m.role, m.content or ""
        call_items = [(c.name, c.arguments) for c in (m.tool_calls or [])]
        tool_name = getattr(m, "name", None) or ""
    if role == "system" and not call_items:
        return []
    if is_late_result(m):
        return [f"tool {late_result_tool(m)}: late result: {_clip(str(content), per_message, mark)}"]
    lines: list[str] = []
    if content:
        # A tool result is named by the tool it answers (tool_name), not by the generic "tool:" role prefix: the
        # wrap below would otherwise read "tool X: tool: …" (the inner role prefix is noise to the summarizer).
        prefix = f"tool {tool_name}" if role == "tool" and tool_name else role
        lines.append(f"{prefix}: {_clip(str(content), per_message, mark)}")
    lines += [f"assistant called: {name}({_clip(json.dumps(args), per_arg, mark)})" for name, args in call_items]
    if role == "tool" and content and call_items:
        # a tool message that also carries a call: name the tool on the call line, keep the result line as is
        lines[-1] = f"tool {tool_name}: {lines[-1]}" if tool_name else lines[-1]
    return lines


def transcript_text(
    messages: list[Message] | list[dict[str, Any]], *, per_message: int | None = 1500, per_arg: int | None = 200
) -> str:
    """Conversation as text for the compaction summarizer (#171): assistant tool calls are included, so files
    edited and commands run are not lost (before, only message text was seen). None: no cap."""
    return "\n".join(line for m in messages for line in _message_lines(m, per_message, per_arg))


def budgeted_transcript(messages: list[Message] | list[dict[str, Any]], budget_tokens: int) -> str | None:
    """The conversation for the advisor tool, as Claude Code forwards it: every message in full (the system prompt
    dropped), each tool result and call capped at :data:`RESULT_CAP_CHARS`. Past ``budget_tokens`` (estimated as
    utf-8 bytes / 4) the oldest tool results are cut to :data:`SHORT_RESULT_CHARS` first; None when it still does
    not fit (the caller then summarizes)."""

    def render(m: Message | dict[str, Any], cap: int) -> str:
        return "\n".join(_message_lines(m, cap if _is_tool_output(m) else None, RESULT_CAP_CHARS, mark=True))

    parts = [render(m, RESULT_CAP_CHARS) for m in messages]
    size = sum(len(p.encode("utf-8")) + 1 for p in parts)
    for i, m in enumerate(messages):
        if size // 4 <= budget_tokens:
            break
        if _is_tool_output(m):
            short = render(m, SHORT_RESULT_CHARS)
            size -= len(parts[i].encode("utf-8")) - len(short.encode("utf-8"))
            parts[i] = short
    if size // 4 > budget_tokens:
        return None
    return "\n".join(p for p in parts if p)


async def advisor_context(
    caller: Any, messages: list[Any], *, budget_tokens: int, threshold: int, session_id: str = ""
) -> str:
    """What the advisor tool forwards: :func:`budgeted_transcript`, else (too large even with the oldest tool results
    cut) :func:`condensed_context` past ``threshold`` chars."""
    text = budgeted_transcript(messages, budget_tokens)
    if text is not None:
        return text
    return await condensed_context(caller, messages, threshold=threshold, session_id=session_id)


async def condensed_context(caller: Any, messages: list[Any], *, threshold: int, session_id: str = "") -> str:
    """The transcript; a cheap-tier summary of the old part (plus the recent tail) when it is large."""
    text = transcript_text(messages)
    if len(text) <= threshold:
        return text
    from k3code.session_ai import COMPACT_HEAD_CHARS, head_and_tail  # local: session_ai imports this module

    tail = transcript_text(messages[-4:])
    head = head_and_tail(transcript_text(messages[:-4]), threshold * 2, min(COMPACT_HEAD_CHARS, threshold // 4))
    try:
        res = await caller.complete(
            TaskKind.COMPACTION,
            [Message(role="system", content=SUMMARY_SYSTEM), Message(role="user", content=head)],
            session_id=session_id,
            max_tokens=600,
            timeout=45,
        )
        return f"[summary of earlier conversation]\n{res.text}\n\n[recent messages]\n{tail}"
    except Exception:  # noqa: BLE001 - fall back to a hard truncation
        return text[-threshold:]


async def advise(
    caller: Any,
    context: str,
    question: str = "",
    *,
    session_id: str = "",
    brief: bool = False,
    timeout: float = 90,
    system: str = "",
    router: Any = None,
    max_tokens: int = 900,
) -> str:
    """Ask the advisor (the strong tier, or ``router``'s model); the result is returned, never added to the context
    here."""
    ask = question.strip() or "Review the approach so far: risks, blind spots, and what to do next."
    extra = {"router": router} if router is not None else {}
    res = await caller.complete(
        TaskKind.ADVISOR,
        [
            Message(role="system", content=system or (BRIEF_SYSTEM if brief else ADVISOR_SYSTEM)),
            Message(role="user", content=f"Conversation:\n{context}\n\nQuestion: {ask}"),
        ],
        session_id=session_id,
        max_tokens=max_tokens,
        timeout=timeout,
        **extra,
    )
    return res.text.strip()


async def review_done(caller: Any, goal: str, context: str, *, session_id: str = "") -> tuple[bool, list[str]]:
    """Before ``/goal`` declares done: (blocking, issues). Advisor failure never blocks."""
    try:
        res = await caller.complete(
            TaskKind.ADVISOR,
            [
                Message(role="system", content=DONE_SYSTEM),
                Message(role="user", content=f"Goal: {goal}\n\nConversation:\n{context}"),
            ],
            session_id=session_id,
            max_tokens=500,
            timeout=60,
        )
    except Exception:  # noqa: BLE001
        return False, []
    m = re.search(r"\{.*\}", res.text, re.DOTALL)
    try:
        data = json.loads(m.group(0)) if m else {}
    except ValueError:
        data = {}
    issues = [str(i) for i in (data.get("issues") or [])] if isinstance(data, dict) else []
    return bool(isinstance(data, dict) and data.get("blocking")), issues
