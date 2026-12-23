"""The menu of a bare /jobs (and `k3code jobs`)."""

from __future__ import annotations

from collections.abc import Sequence

from k3code.automation.jobs import DEFAULT_MAX_TURNS
from k3code.commands.menu import Action, Choice, Menu, MenuState, NothingToChoose, Step
from k3code.commands.menu_choices import (
    DEFAULT_CHOICE,
    MODE,
    Pick,
    interval_choices,
    job_choices,
    job_label,
    model_choices,
)


def _jobs(*states: str, session: bool = False) -> Pick:
    """The jobs in one of ``states`` (all without one); ``session``: only those that have a session to open."""

    async def choices(state: MenuState) -> Sequence[Choice]:
        rows = (await state.ctx.ensure_automation()).agent_jobs.list()
        return job_choices([r for r in rows if r["session_id"] or not session], states)

    return choices


async def _all_or_one(state: MenuState) -> Sequence[Choice]:
    return [Choice("All jobs", help="the table"), *await _jobs()(state)]


def _job(question: str, choices: Pick) -> tuple[Step, ...]:
    return (Step("Job", question, choices, text=()),)


async def _confirm_remove(state: MenuState) -> str:
    ref = state.args[-1]
    try:
        row = (await state.ctx.ensure_automation()).agent_jobs.get(ref)
    except KeyError:
        raise NothingToChoose(f"No job matches {ref!r}. List them with /jobs.") from None
    except ValueError as e:  # several match
        raise NothingToChoose(str(e)) from None
    return f"Remove the job {job_label(row)} for good? A running one is ended; its log file stays."


def _count(header: str, question: str) -> tuple[Step, ...]:
    more = (Choice(n, ("-n", n)) for n in ("100", "500"))
    return (Step(header, question, (Choice(DEFAULT_CHOICE, help="the last few"), *more), text=("-n",)),)


_NEW = (
    (
        Step("Model", "Which model?", model_choices),
        Step(
            "Schedule",
            "When does it run? (or type 10m, daily 18:30 or a cron expression)",
            (
                Choice("continuous", help="the next run starts when the last one ended"),
                *interval_choices(lambda v: (f"--interval={v}",)),
            ),
            text=("--interval",),
        ),
        MODE,
        Step(
            "Turns",
            "Stop after how many runs?",
            (
                Choice(str(DEFAULT_MAX_TURNS), help="the default"),
                Choice("10", ("--max-turns=10",)),
                Choice("no limit", ("--forever",), "the loop guard, the error backoff and a budget still apply"),
            ),
            text=("--max-turns",),
        ),
    ),
    (
        Step(
            "Budget",
            "How many US dollars may it spend?",
            (Choice("no cap"), Choice("$1", ("--budget-usd=1",)), Choice("$5", ("--budget-usd=5",))),
            text=("--budget-usd",),
        ),
        Step("Name", "What is it called?", (Choice("generated", help="a name is made up"),), text=("--name",)),
    ),
    (Step("Prompt", "What should it do?", text=("--",)),),
)

MENU = Menu(
    "What do you want to do with background jobs?",
    (
        Action("New", ("create",), "start a job", _NEW),
        Action("Status", ("status",), "show all jobs or one in detail", (_job("Show which job?", _all_or_one),)),
        Action(
            "Logs",
            ("logs",),
            "show the end of a job's log",
            (_job("Whose log?", _jobs()), _count("Lines", "How many lines?")),
        ),
        Action(
            "Ticks",
            ("ticks",),
            "show the recorded runs of a job",
            (_job("Whose runs?", _jobs()), _count("Runs", "How many runs?")),
        ),
        Action("Pause", ("pause",), "hold a job", (_job("Pause which job?", _jobs("active")),)),
        Action("Resume", ("resume",), "continue a paused job", (_job("Resume which job?", _jobs("paused")),)),
        Action("Stop", ("stop",), "end a job", (_job("Stop which job?", _jobs("active", "paused")),)),
        Action(
            "Remove",
            ("rm",),
            "delete a job",
            (_job("Remove which job?", _jobs()),),
            confirm=_confirm_remove,
        ),
        Action("Attach", ("attach",), "open a job's session", (_job("Open which job?", _jobs(session=True)),)),
    ),
)
