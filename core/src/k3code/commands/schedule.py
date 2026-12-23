"""/schedule add [--yolo] [--fresh] "<cron | natural language>" <prompt> [--cwd DIR] [--model KEY] [--name NAME]"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from k3code.automation.cronexpr import ScheduleError, parse_schedule
from k3code.automation.nlcron import nl_to_schedule
from k3code.automation.unattended_perms import YOLO_WARNING, mode_badge
from k3code.commands import CommandDef
from k3code.commands._util import reply, split_args
from k3code.commands.menu import Action, Choice, Menu, MenuState, NothingToChoose, Step
from k3code.commands.menu_choices import Pick, interval_choices, job_choices, job_label, model_choices
from k3code.reliability import sandbox

USAGE = (
    "/schedule add [--yolo] [--fresh] \"<cron expr or text like 'every weekday at 9'>\" <prompt>\n"
    "              [--cwd DIR] [--model KEY] [--name NAME]   --yolo: no permission prompts; --fresh: a new session\n"
    "              every run (default: every run continues the session of the first one). --yolo and --fresh come\n"
    "              before the prompt (-- ends the flags: what follows is prompt text)\n"
    "/schedule list | rm <id> | pause <id> | resume <id> | run <id>"
)
_SWITCHES = ("--yolo", "--fresh")
_OPTIONS = ("--cwd", "--model", "--name")


def _jobs(*states: str) -> Pick:
    async def choices(state: MenuState) -> Sequence[Choice]:
        return job_choices((await state.ctx.ensure_automation()).db.rows("jobs"), states)

    return choices


def _job(question: str, *states: str) -> tuple[tuple[Step, ...], ...]:
    return ((Step("Job", question, _jobs(*states), text=()),),)


async def _confirm_remove(state: MenuState) -> str:
    ref = state.args[-1]
    row = (await state.ctx.ensure_automation()).jobs.find(ref)
    if row is None:
        raise NothingToChoose(f"No such job: {ref}")
    return f"Remove the job {job_label(row)} for good?"


_ADD = (
    (
        Step("Model", "Which model?", model_choices),
        Step(
            "Session",
            "Which session does a run use?",
            (
                Choice("one for all runs", help="every run continues it"),
                Choice("a new one", ("--fresh",), "every run starts from nothing"),
            ),
        ),
        Step("Name", "What is it called?", (Choice("like the prompt", help="its first words"),), text=("--name",)),
    ),
    (
        Step(
            "Schedule",
            "When does it run? (or type a cron expression or a text like every weekday at 9)",
            interval_choices(lambda v: ("--", v)),  # after the -- nothing typed counts as a flag
            text=("--",),
        ),
    ),
    (Step("Prompt", "What should it do?", text=()),),
)

MENU = Menu(
    "What do you want to do with scheduled jobs?",
    (
        Action("Add", ("add",), "run a prompt on a schedule", _ADD),
        Action("List", ("list",), "show the jobs and their last runs"),
        Action("Run", ("run",), "run a job now", _job("Run which job?", "active")),
        Action("Pause", ("pause",), "hold a job", _job("Pause which job?", "active")),
        Action("Resume", ("resume",), "continue a paused job", _job("Resume which job?", "paused")),
        Action("Remove", ("rm",), "delete a job", _job("Remove which job?"), confirm=_confirm_remove),
    ),
)


class ScheduleCommand(CommandDef):
    menu = MENU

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
        try:
            options, switches, args = parse_add(args[1:])
        except ValueError as e:
            return reply(f"/schedule add: {e}")
        cwd = options.get("--cwd")
        model = options.get("--model") or ""
        name = options.get("--name") or ""
        yolo, fresh = "--yolo" in switches, "--fresh" in switches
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


def parse_add(tokens: list[str]) -> tuple[dict[str, str], set[str], list[str]]:
    """The words after ``/schedule add``: options, switches and the words left (the schedule, then the prompt).

    ``--yolo`` and ``--fresh`` count only before the prompt (before or right after the schedule), so prompt text such as
    ``fix the --yolo docs`` never switches yolo on: one found later is refused (ValueError). ``--`` ends the flags.
    ``--cwd``, ``--model`` and ``--name`` are also taken after the prompt, as before."""
    options: dict[str, str] = {}
    switches: set[str] = set()
    words: list[str] = []
    rest = list(tokens)
    while rest:
        tok = rest.pop(0)
        if tok == "--":
            return options, switches, words + rest
        flag, eq, inline = tok.partition("=")
        if tok in _SWITCHES:
            if len(words) > 1:
                raise ValueError(
                    f"{tok} must come before the prompt: found it after it "
                    "(put -- before the prompt to keep it as text)"
                )
            switches.add(tok)
        elif flag in _OPTIONS and (eq or rest):
            options[flag] = inline if eq else rest.pop(0)
        else:
            words.append(tok)
    return options, switches, words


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
