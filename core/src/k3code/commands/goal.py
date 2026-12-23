"""/goal <objective> [--check "<cmd>"] [--turns N] | status | pause | resume | clear."""

from __future__ import annotations

from typing import Any

from k3code.commands import CommandDef
from k3code.commands._util import pop_option, reply, split_args

USAGE = '/goal <objective> [--check "<shell cmd>"] [--turns N] | status | pause | resume | clear'


class GoalCommand(CommandDef):
    def __init__(self) -> None:
        super().__init__(name="goal", help=USAGE)

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        live = ctx.sessions.get(session_id) if session_id else None
        if live is None:
            return reply("No active session.")
        mgr = ctx.goal_manager(live)
        args = split_args(arg)
        sub = args[0] if len(args) == 1 else ""
        if not args or sub == "status":
            return reply(mgr.status_line(), goal=mgr.snapshot())
        if sub == "pause":
            mgr.pause()
            ctx.emit_goal(live)
            return reply("Goal paused." if mgr.state else "No goal to pause.")
        if sub == "clear":
            mgr.clear()
            ctx.emit_goal(live)
            return reply("Goal cleared.")
        if sub == "resume":
            if live.task_paused and mgr.snapshot() and ctx.goal_task(live) is not None:
                try:
                    ctx.unpause_task(live)  # the task's job runs the goal: resumed alone, nothing would
                except ValueError as e:
                    return reply(f"/goal resume: {e}")
                return reply("Goal resumed: its task continues.")
            job, state = ctx.goal_task(live), mgr.state
            if job is not None and job["state"] == "done" and state and state.status == "done" and state.ended_task:
                return reply(f"/goal resume: this task is done. /jobs bg {job['id']} runs it again.")
            if (resumed := mgr.resume()) is None:
                return reply("No goal to resume.")
            ctx.emit_goal(live)
            if job is not None and job["state"] == "active":
                ctx.automation.agent_jobs.tick_now(job["id"])  # a prompt would run the goal outside the job's budget
                return reply("Goal resumed: its task continues.")
            # the client sends this text back as a prompt: the server knows it again and marks it as the harness's
            live.resume_prompt = mgr.continuation_prompt() or ""
            return {
                "type": "send",
                "message": live.resume_prompt,
                "display": "/goal resume",
                "notice": "Goal resumed (turn budget reset)." if resumed.max_turns > 0 else "Goal resumed.",
                "output": "Goal resumed.",
            }
        check = pop_option(args, "--check")
        turns = pop_option(args, "--turns")
        objective = " ".join(args).strip()
        if not objective:
            return reply(f"Usage: {USAGE}")
        try:
            max_turns = int(turns) if turns else None
        except ValueError:
            return reply(f"--turns needs a number, got {turns!r}")
        if max_turns is not None and max_turns < 0:
            return reply("--turns must be 0 (no limit) or more")
        mgr.set(objective, max_turns=max_turns, check=check)
        ctx.emit_goal(live)
        state = mgr.state
        assert state is not None
        gate = f"; check: $ {check}" if check else ""
        budget = f"{state.max_turns} turn budget" if state.max_turns > 0 else "no turn limit"
        # a goal with no check and no clear end ("keep searching for ideas") ran for hours toward nothing: say how to
        # give it one
        hint = "" if check else ' No done-check: add --check "<cmd>" so the goal ends when the command passes.'
        return {
            "type": "send",
            "message": mgr.kick_prompt() or objective,
            "display": f"/goal {objective}",
            "notice": f"⊙ Goal set ({budget}{gate}). Working…{hint}",
            "output": f"Goal set: {objective}",
        }
