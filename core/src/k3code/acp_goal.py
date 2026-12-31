"""``/goal`` in an ACP session: after each finished turn the goal is judged as the gateway does it
(``GatewayServer._run_turn_locked``), and its next turn runs inside the same ``session/prompt`` request."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from k3code.goals import Decision, GoalManager, GoalState, make_judge, turn_evidence

if TYPE_CHECKING:
    from k3code.acp import AcpServer, Session

logger = logging.getLogger(__name__)

_REASON_CHARS = 300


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
    if mgr.is_active():
        mgr.pause(reason)
        _say(server, session, f"paused - {reason}. /goal resume goes on, /goal clear ends it.")


async def next_goal_turn(server: AcpServer, session: Session, prompt: str, stop: str) -> str | None:
    """The prompt of the goal's next turn after the turn of ``prompt`` ended with ``stop``; None: no turn follows."""
    mgr = goal_manager(session)
    if not mgr.is_active() or session.cancelled:
        return None
    if session.stopped or stop == "max_turn_requests":  # half-done work is not judged, as in the gateway
        pause_goal(server, session, f"the turn stopped early ({session.stopped or 'max_turns'}) and needs your input")
        return None
    if stop != "end_turn":
        return None
    try:
        decision = await _judge(session, mgr, prompt)
    except Exception as e:  # noqa: BLE001 - e.g. a locked home database: the turn itself was fine
        logger.exception("ACP goal evaluation failed")
        pause_goal(server, session, f"the turn could not be judged ({type(e).__name__})")
        return None
    state = mgr.state
    reason = " ".join(decision.reason.split())[:_REASON_CHARS]
    if state is None or session.cancelled:
        return None
    if decision.should_continue and decision.prompt:
        _say(server, session, f"{_next_turn(state)} - {reason}")
        #: the classifier's view of a turn nobody typed: the objective, never the judge's words
        session.typed = f"/goal {state.goal}"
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
            reviewer=gateway._goal_reviewer(live),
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
