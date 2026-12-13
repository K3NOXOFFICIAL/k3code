"""/schedule add "<cron | natural language>" <prompt> [--cwd DIR] [--model KEY] [--name NAME] [--yolo] [--fresh]"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from k3code.automation.cronexpr import ScheduleError, parse_schedule
from k3code.automation.nlcron import nl_to_schedule
from k3code.automation.unattended_perms import YOLO_WARNING, mode_badge
from k3code.commands import CommandDef
from k3code.commands._util import pop_flag, pop_option, reply, split_args
from k3code.reliability import sandbox

USAGE = (
    "/schedule add \"<cron expr or text like 'every weekday at 9'>\" <prompt> [--cwd DIR] [--model KEY] [--name NAME]\n"
    "              [--yolo] [--fresh]   --yolo: no permission prompts; --fresh: a new session every run (default:\n"
    "              every run continues the session of the first one)\n"
    "/schedule list | rm <id> | pause <id> | resume <id> | run <id>"
)


class ScheduleCommand(CommandDef):
    def __init__(self) -> None:
        super().__init__(name="schedule", help=USAGE, aliases=["cron"])

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        from k3code.automation.scheduler import format_jobs

        eng = await ctx.ensure_automation()
        args = split_args(arg)
        sub = args[0] if args else "list"
        if sub == "list":
            return reply(format_jobs(eng.db, eng.clock.now()))
        if sub in ("rm", "pause", "resume", "run") and len(args) == 2:
            fn = {"rm": eng.jobs.remove, "pause": eng.jobs.pause, "resume": eng.jobs.resume, "run": eng.jobs.run_now}[
                sub
            ]
            ok = fn(args[1])
            done = {"rm": "Removed", "pause": "Paused", "resume": "Resumed", "run": "Running now:"}[sub]
            return reply(f"{done} {args[1]}." if ok else f"No such job: {args[1]}")
        if sub != "add":
            return reply(f"Usage: {USAGE}")
        args = args[1:]
        cwd = pop_option(args, "--cwd")
        model = pop_option(args, "--model") or ""
        name = pop_option(args, "--name") or ""
        yolo = pop_flag(args, "--yolo")
        fresh = pop_flag(args, "--fresh")
        if len(args) < 2:
            return reply(f"Usage: {USAGE}")
        when, prompt = args[0], " ".join(args[1:]).strip()
        live = ctx.sessions.get(session_id) if session_id else None
        workdir = str(Path(cwd).expanduser().resolve()) if cwd else (live.stored.cwd if live else str(Path.cwd()))
        if not cwd and not live and sandbox.exposes_home(workdir):
            return reply(f"/schedule: the daemon runs in {workdir}; pass --cwd <project dir> for this job.")
        try:
            sched = parse_schedule(when)
        except ScheduleError:
            try:
                sched = await nl_to_schedule(eng.runner.judge, when)
            except Exception as e:  # noqa: BLE001
                return reply(f"/schedule: {e}")
            answer = await ctx.clarify(f"“{when}” → `{sched.describe()}`. Create this job?", ["Yes", "No"], session_id)
            if str(answer.get("answer", "")).strip().lower() not in ("yes", "y"):
                return reply("Cancelled.")
        job = eng.jobs.add(
            prompt=prompt,
            schedule=sched,
            name=name,
            cwd=workdir,
            model=model,
            permission_mode="yolo" if yolo else "auto",
            yolo_ok=yolo,
            fresh=fresh,
        )
        return reply(schedule_added(job, sched.describe(), workdir), job=job["id"])


def schedule_added(job: dict[str, Any], when: str, workdir: str) -> str:
    """The reply to ``/schedule add`` and ``k3code schedule add``."""
    session = "a new session every run" if job["fresh"] else "every run continues one session"
    lines = [
        f"Scheduled {job['id']} “{job['name']}” ({when}), runs in the background in {workdir}: "
        f"permissions {mode_badge(job['mode'])}, {session}."
    ]
    if job["mode"] == "yolo":
        lines.append(YOLO_WARNING)
    return "\n".join(lines)
