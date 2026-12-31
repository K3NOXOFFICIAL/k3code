"""``/goal`` in an ACP session: after each finished turn the goal is judged as the gateway does it
(``GatewayServer._run_turn_locked``), and its next turn runs inside the same ``session/prompt`` request."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from k3code.autonomy import auto_continue_on, auto_continue_turns, autonomy_cfg, is_plain_question
from k3code.goals import Decision, GoalManager, GoalState, make_judge, turn_evidence

if TYPE_CHECKING:
    from k3code.acp import AcpServer, Session

logger = logging.getLogger(__name__)

_REASON_CHARS = 300
#: ``_meta`` key of a prompt's answer, and of ``agentCapabilities``' sibling in the initialize answer: the goal's state
GOAL_META = "k3code/goal"
#: pauses nobody chose: the client may send ``/goal resume`` by itself. Any other reason waits for the user.
_STOPPED = "the turn stopped early"
_NOT_JUDGED = ("the turn could not be judged", "judge model unreachable", "judge returned unparseable output")
#: a turn stopped for the same reason this often in a row waits for the user too
MAX_SAME_STOPS = 3


def goal_manager(session: Session) -> GoalManager:
    """The goal in the session's meta, where the ``/goal`` command keeps it."""

    def save(state: dict[str, Any] | None) -> None:
        if state is None:
            session.meta.pop("goal", None)
        else:
            session.meta["goal"] = state

    return GoalManager(lambda: session.meta.get("goal"), save)


def _say(server: AcpServer, session: Session, text: str) -> None:
    from k3code.acp import _chunk

    server.update(session.id, _chunk(f"\n\nGoal: {text}\n\n"))


def pause_goal(server: AcpServer, session: Session, reason: str) -> None:
    """Pause an active goal and tell the client; any other goal stays as it is."""
    mgr = goal_manager(session)
    if (state := mgr.state) is not None and mgr.is_active():
        if mgr.pause(reason) is None:  # an implicit goal: it ends, and quietly
            session.goal_end = _info("cleared", state.goal, reason, False)
            return
        _say(server, session, f"paused - {reason}. /goal resume goes on, /goal clear ends it.")


def _info(status: str, objective: str, reason: str | None, resumable: bool) -> dict[str, Any]:
    text = " ".join((reason or "").split())[:_REASON_CHARS]
    return {"status": status, "objective": objective, "reason": text, "resumable": resumable}


def goal_info(session: Session, before: GoalState | None, *, refused: bool = False) -> dict[str, Any] | None:
    """What the client is told of the goal after a prompt; ``before``: the goal when the prompt came. None: no goal,
    or one that was done already. ``refused``: the turn could not start, so sending more prompts does not help."""
    state = goal_manager(session).state
    if state is None:
        return session.goal_end or (_info("cleared", before.goal, "", False) if before else None)
    if state.status == "active":
        return _info("active", state.goal, state.last_reason, not refused)
    if state.status == "paused":
        reason = state.paused_reason or ""
        same_stops = (session.meta.get("goal_stops") or {}).get("count", 0)
        on = reason.startswith(_NOT_JUDGED) or (reason.startswith(_STOPPED) and same_stops < MAX_SAME_STOPS)
        return _info("paused", state.goal, reason, on)
    if before is not None and (before.status, before.created_at) == (state.status, state.created_at):
        return None
    return _info(state.status, state.goal, state.last_reason, False)


def _count_stop(session: Session, reason: str) -> None:
    last = session.meta.get("goal_stops") or {}
    count = last.get("count", 0) + 1 if last.get("reason") == reason else 1
    session.meta["goal_stops"] = {"reason": reason, "count": count}


def clear_stale_goal(session: Session, text: str) -> None:
    """End an implicit goal that an earlier prompt left active, e.g. after a failed turn. Only the client's own prompt
    (CONTINUES_META) goes on with it, and not when that is a command other than /goal: it is work of its own."""
    first = text.split(None, 1)[0]
    if session.continues and (first == "/goal" or not first.startswith("/")):
        return
    mgr = goal_manager(session)
    if (state := mgr.state) is not None and state.implicit:
        mgr.clear()


def start_implicit_goal(session: Session, text: str) -> None:
    """``autonomy.auto_continue`` for a prompt the user typed, as ``GatewayServer._start_implicit_goal`` decides it. A
    slash command gets none, and a /goal, active or paused, is the user's own and wins."""
    assert session.settings is not None
    mgr = goal_manager(session)
    state = mgr.state
    if state is not None and state.status in ("active", "paused"):
        return
    typed, acfg = session.typed, autonomy_cfg(session.settings.config)
    command = text.lstrip().startswith("/")
    wanted = typed.strip() and not command and not is_plain_question(typed)
    if wanted and auto_continue_on(acfg, session.settings.mode):
        session.meta.pop("goal_stops", None)
        mgr.set(typed, implicit=True, max_turns=auto_continue_turns(acfg))


async def next_goal_turn(server: AcpServer, session: Session, prompt: str, stop: str) -> str | None:
    """The prompt of the goal's next turn after the turn of ``prompt`` ended with ``stop``; None: no turn follows."""
    mgr = goal_manager(session)
    if not mgr.is_active() or session.cancelled:
        return None
    if session.stopped or stop == "max_turn_requests":  # half-done work is not judged, as in the gateway
        reason = session.stopped or "max_turns"
        _count_stop(session, reason)
        pause_goal(server, session, f"{_STOPPED} ({reason}) and needs your input")
        return None
    if stop != "end_turn":
        return None
    session.meta.pop("goal_stops", None)
    was = mgr.state
    assert session.settings is not None
    if (
        was is not None
        and was.implicit
        and not auto_continue_on(autonomy_cfg(session.settings.config), session.settings.mode)
    ):
        mgr.clear()  # the user left the mode that continues by itself while the turn ran
        session.goal_end = _info("cleared", was.goal, "the mode changed", False)
        return None
    try:
        decision = await _judge(session, mgr, prompt)
    except Exception as e:  # noqa: BLE001 - e.g. a locked home database: the turn itself was fine
        logger.exception("ACP goal evaluation failed")
        pause_goal(server, session, f"the turn could not be judged ({type(e).__name__})")
        return None
    state = mgr.state
    reason = " ".join(decision.reason.split())[:_REASON_CHARS]
    if session.cancelled:
        return None
    if state is None:
        if was is not None and was.implicit:
            session.goal_end = _info("done" if decision.verdict == "done" else "cleared", was.goal, reason, False)
            if decision.message:  # the auto-continue cap, or the stop reads as the model giving up
                _say(server, session, decision.message)
        return None
    if decision.should_continue and decision.prompt:
        _say(server, session, f"{_next_turn(state)} - {reason}")
        #: the classifier's view of a turn nobody typed: the objective, never the judge's words
        session.typed = state.goal if state.implicit else f"/goal {state.goal}"
        return decision.prompt
    if decision.status == "done":
        _say(server, session, f"done - {reason}")
    elif decision.status == "paused":
        _say(server, session, f"paused - {state.paused_reason}. /goal resume goes on, /goal clear ends it.")
    return None


def _next_turn(state: GoalState) -> str:
    return f"turn {state.turns_used + 1}" + (f" of {state.max_turns}" if state.max_turns > 0 else "")


async def _judge(session: Session, mgr: GoalManager, prompt: str) -> Decision:
    from k3code.acp_commands import _Context
    from k3code.commands import CommandRegistry
    from k3code.gateway.server import GatewayServer

    assert session.settings is not None  # only the /goal command sets a goal, and it needs them
    config = session.settings.turn_config()
    implicit = (state := mgr.state) is not None and state.implicit
    gateway = GatewayServer(config=config)
    try:
        ctx = _Context(session, config, CommandRegistry(), gateway)
        live = ctx.sessions[session.id]
        turn = _turn_messages(ctx.stored.messages, prompt)
        last = next((m["content"] for m in reversed(turn) if m["role"] == "assistant"), "")
        return await mgr.evaluate_after_turn(
            last if isinstance(last, str) else "",
            make_judge(gateway._goal_completer(live)),
            cwd=str(session.cwd),
            reviewer=None if implicit else gateway._goal_reviewer(live),
            evidence=turn_evidence(turn),
            retry_forever=gateway._retry_forever_on(),
        )
    finally:
        await gateway.close(reap_jobs=False)


def _turn_messages(messages: list[dict[str, Any]], prompt: str) -> list[dict[str, Any]]:
    """The messages since ``prompt``. Found by its text: a turn may have folded the history before it."""
    for i in range(len(messages) - 1, -1, -1):
        content = messages[i]["content"]
        if messages[i]["role"] == "user" and isinstance(content, str) and content.startswith(prompt):
            return messages[i:]
    return messages
