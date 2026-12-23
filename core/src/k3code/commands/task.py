"""/task and `k3code task`: a background agent that keeps working on one task, as a job of the daemon (see /jobs)."""

from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Any

from k3code.automation.cronexpr import ScheduleError
from k3code.automation.unattended_perms import YOLO_WARNING, mode_badge
from k3code.commands import CommandDef
from k3code.commands._util import reply, split_args
from k3code.commands.jobs import (
    DEFAULT_MODE,
    JobsUsageError,
    _daemon_up,
    _forward,
    _job_kwargs,
    _prereq_warnings,
    _scan_flags,
    _spec,
    _table,
)
from k3code.commands.menu import Action, Choice, Menu, MenuState, NothingToChoose, Step
from k3code.commands.tune import (
    EFFORT_WORDS,
    TuneError,
    TuneRequest,
    _model_rows,
    _provider_rows,
    active_provider,
    apply_tune,
    normalize_effort,
)
from k3code.paths import home
from k3code.setup.prompter import InteractivePrompter, Prompter

USAGE = (
    "/task create [flags] <text> | list | stop [id]\n"
    "/task create [--once | --until-done] [--provider P] [--model M] [--effort E]\n"
    "             [--mode auto|accept-edits] [--yolo] [--name N] [--cwd P]\n"
    "             [--budget-usd X] [--max-tokens N] [--budget-per job|day]\n"
    "             [--allow RULE]... [--deny RULE]...\n"
    "             works on the task until /task stop; --once: one turn; --until-done: until a judge says it is done.\n"
    "             Flags come before the text (-- ends them).\n"
    "/task stop [id]: stop one task (id, name or unique prefix), without an id all of them"
)
PLACEHOLDER = "__TASK__"
DEFAULT_CHOICE = "default"  # guided prompt: send no flag, so the daemon's default applies
GUIDED_MODES = (DEFAULT_MODE, "accept-edits")  # yolo needs the --yolo flag
GUIDED_LENGTHS = {"yes": set[str](), "until done": {"--until-done"}, "no": {"--once"}}
_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "task.md"
_VALUE_FLAGS = (
    *("--provider", "--model", "--effort", "--mode", "--name", "--cwd"),
    *("--budget-usd", "--max-tokens", "--budget-per", "--allow", "--deny"),
)
_BOOL_FLAGS = ("--once", "--until-done", "--yolo")


class MissingText(JobsUsageError):
    """A command line without the task text."""


Flags = tuple[dict[str, list[str]], set[str], list[str]]


def task_prompt(task: str) -> str:
    """The first prompt of a task: ``task_prompt.md`` in the k3code home when it exists, else the packaged one."""
    own = home() / "task_prompt.md"
    path = own if own.exists() else _PROMPT_PATH
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise JobsUsageError(f"cannot read {path}: {e}") from e
    if PLACEHOLDER not in text:
        raise JobsUsageError(f"{path} has no {PLACEHOLDER} placeholder: add it where the task text belongs")
    return text.replace(PLACEHOLDER, task)


def _scan(tokens: list[str]) -> Flags:
    values, switches, words = _scan_flags(tokens, prompt_follows=True, value_flags=_VALUE_FLAGS, bool_flags=_BOOL_FLAGS)
    if values.get("--mode", [""])[-1] == "yolo" and "--yolo" not in switches:
        raise JobsUsageError("a task runs without any approval only with --yolo")
    if {"--once", "--until-done"} <= switches:
        raise JobsUsageError("use --once or --until-done, not both")
    return values, switches, words


# ── the shell command ────────────────────────────────────────────────


def cli_command(args: list[str], cwd: str, *, interactive: bool, prompter: Prompter | None = None) -> str:
    """The slash command `k3code task <args>` sends to the daemon. Raises JobsUsageError."""
    if args and args[0] in ("list", "stop"):
        return shlex.join(["task", *args])
    bare = not args
    if args and args[0] == "create":  # as in /task create; a text that starts with the word goes after --
        args = args[1:]
    values, switches, words = _scan(args)
    text = " ".join(words).strip()
    if not text:
        if not (bare and interactive):  # an argument or flag means: run at once, ask nothing
            given = shlex.join(["k3code", "task", *args])
            raise MissingText(f'the task text is missing: give the task as {given} "text"')
        values, switches, text = guided(prompter or InteractivePrompter(), values, switches)
    where = os.path.realpath(values["--cwd"][-1]) if "--cwd" in values else cwd  # relative to this shell
    flags = [f"{flag}={v}" for flag, given in values.items() if flag != "--cwd" for v in given]
    return shlex.join(["task", "create", f"--cwd={where}", *flags, *sorted(switches), "--", text])


def _providers(config: Any) -> list[str]:
    return [r["name"] for r in _provider_rows(config, active_provider(config, "")) if r["authenticated"]]


def _models(config: Any, provider: str) -> list[str]:
    """The model keys ``provider`` defines (all of them without one), except the one named like the default choice."""
    rows = _model_rows(config, config.default_model, provider)
    return [r["key"] for r in rows if (not provider or provider in r["defined_by"]) and r["key"] != DEFAULT_CHOICE]


def guided(
    prompter: Prompter, values: dict[str, list[str]], switches: set[str]
) -> tuple[dict[str, list[str]], set[str], str]:
    """Ask for what the flags leave open; a flag that was given is not asked again."""
    from k3code.config import load_config

    config = load_config(project_dir=Path.cwd())
    chosen, on = dict(values), set(switches)

    def ask(flag: str, message: str, choices: list[str], default: str) -> None:
        if flag in chosen:
            return
        answer = prompter.select(flag.lstrip("-"), message, choices, default)
        if answer != DEFAULT_CHOICE:
            chosen[flag] = [answer]

    ask("--provider", "Provider", [DEFAULT_CHOICE, *_providers(config)], DEFAULT_CHOICE)
    provider = chosen.get("--provider", [""])[-1]
    ask("--model", "Model", [DEFAULT_CHOICE, *_models(config, provider)], DEFAULT_CHOICE)
    ask("--effort", "Effort", [DEFAULT_CHOICE, *(e for e in EFFORT_WORDS if e != DEFAULT_CHOICE)], DEFAULT_CHOICE)
    if "--yolo" not in on:
        ask("--mode", "Mode", list(GUIDED_MODES), DEFAULT_MODE)
    if not on & {"--once", "--until-done"}:
        answer = prompter.select("continuous", "Keep going until you stop it?", list(GUIDED_LENGTHS), "yes")
        on |= GUIDED_LENGTHS[answer]
    text = prompter.text("task", "Task").strip()
    if not text:
        raise JobsUsageError("no task given: nothing was created")
    return chosen, on, text


# ── the menu ─────────────────────────────────────────────────────────


def _flag_choices(flag: str, values: list[str]) -> list[Choice]:
    return [Choice(DEFAULT_CHOICE, help="as configured"), *(Choice(v, (f"{flag}={v}",)) for v in values)]


async def _provider_choices(state: MenuState) -> list[Choice]:
    return _flag_choices("--provider", _providers(state.ctx.config))


async def _model_choices(state: MenuState) -> list[Choice]:
    provider = next((a.partition("=")[2] for a in state.args if a.startswith("--provider=")), "")
    return _flag_choices("--model", _models(state.ctx.config, provider))


async def _pickable(state: MenuState, *states: str) -> list[Choice]:
    """The tasks in one of ``states``. Outside the daemon they are not known here: then only a typed id works."""
    if getattr(state.ctx, "socket_path", None) is None:
        return []
    rows = [r for r in (await state.ctx.ensure_automation()).agent_jobs.list() if r["task"] and r["state"] in states]
    if not rows:
        raise NothingToChoose(f"No task is {' or '.join(states)}.")
    # the id keeps two tasks with one name apart
    return [Choice(f"{r['name']} ({r['id']})", (r["id"],), " ".join(r["task"].split())[:100]) for r in rows]


async def _active(state: MenuState) -> list[Choice]:
    return await _pickable(state, "active")


async def _paused(state: MenuState) -> list[Choice]:
    return await _pickable(state, "paused")


async def _stoppable(state: MenuState) -> list[Choice]:
    return [Choice("All tasks", help="active and paused"), *await _pickable(state, "active", "paused")]


_NEW = (
    (Step("Provider", "Which provider?", _provider_choices),),
    (
        Step("Model", "Which model?", _model_choices),
        Step("Effort", "How much effort?", _flag_choices("--effort", [e for e in EFFORT_WORDS if e != DEFAULT_CHOICE])),
        Step(
            "Mode",
            "Which permissions?",
            (
                Choice(DEFAULT_MODE, (f"--mode={DEFAULT_MODE}",), "a safety check decides on each action"),
                Choice("accept-edits", ("--mode=accept-edits",), "file edits are allowed, the rest is asked"),
            ),
        ),
        Step(
            "Continuous",
            "Keep going until you stop it?",
            (
                Choice("Yes", help="until /task stop"),
                Choice("Until done", ("--until-done",), "until a judge says it is done"),
                Choice("No", ("--once",), "one turn"),
            ),
        ),
    ),
    (Step("Task", "What should it work on?", text=("--",)),),
)

MENU = Menu(
    "What do you want to do with background tasks?",
    (
        Action("New", ("create",), "start an agent that works on one task", _NEW),
        Action("List", ("list",), "show the tasks"),
        Action("Stop", ("stop",), "end one task or all", ((Step("Task", "Stop which task?", _stoppable, text=()),),)),
        Action("Pause", ("pause",), "hold one task", ((Step("Task", "Pause which task?", _active, text=()),),), "jobs"),
        Action(
            "Resume",
            ("resume",),
            "continue one task",
            ((Step("Task", "Resume which task?", _paused, text=()),),),
            "jobs",
        ),
    ),
)


# ── the slash command ────────────────────────────────────────────────


class TaskCommand(CommandDef):
    menu = MENU

    def __init__(self) -> None:
        super().__init__(name="task", help=USAGE)

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        args = split_args(arg)
        sub, rest = (args[0], args[1:]) if args else ("list", [])
        if sub not in ("create", "list", "stop"):
            return reply(f"/task {sub}: unknown subcommand.\n{USAGE}")
        origin = ctx.sessions.get(session_id) if session_id else None
        parsed: Flags | None = None
        if sub == "create":
            try:
                parsed = _scan(rest)
                if not " ".join(parsed[2]).strip():
                    raise JobsUsageError("a task needs a text")
            except JobsUsageError as e:
                return reply(f"/task create: {e}\n{USAGE}")
        elif len(rest) > (1 if sub == "stop" else 0):
            return reply(f"/task {sub}: too many words.\n{USAGE}")
        if getattr(ctx, "socket_path", None) is None:  # the daemon owns the ticking: never run a task in here
            if not _daemon_up():
                return reply(f"/task {sub}: no k3code daemon is running; start it with `k3code daemon`.")
            if sub == "create" and origin is not None and origin.stored.cwd:
                rest = ["--cwd", origin.stored.cwd, *rest]  # a --cwd of your own comes later and wins
            return reply(await _forward(shlex.join(["task", sub, *rest]), origin))
        if parsed is not None:
            return await self._create(ctx, origin, parsed)
        jobs = (await ctx.ensure_automation()).agent_jobs
        if sub == "stop":
            return self._stop(jobs, rest)
        rows = [r for r in jobs.list() if r["task"]]
        if not rows:
            return reply("No tasks.")
        ids = "\n".join(f"{r['id']}  {' '.join(r['task'].split())[:100]}" for r in rows)
        return reply(f"{_table(rows, jobs.clock.now())}\n\n{ids}")

    def _stop(self, jobs: Any, rest: list[str]) -> dict[str, Any]:
        if not rest:
            running = [r for r in jobs.list() if r["task"] and r["state"] in ("active", "paused")]
            for row in running:
                jobs.stop(row["id"])
            return reply(f"Stopped {len(running)} task(s)." if running else "No task is running.")
        if not rest[0].strip():  # an unset variable in a script must not stop everything
            return reply("/task stop: the id is empty; leave it out to stop all tasks.")
        try:
            row = jobs.get(rest[0])
        except KeyError:
            return reply(f"/task stop: no task matches {rest[0]!r}. List them with /task list.")
        except ValueError as e:
            return reply(f"/task stop: {e}")
        if not row["task"]:
            return reply(f"/task stop: {row['name']} is a job, not a task: use /jobs stop {row['name']}.")
        done = jobs.stop(row["id"])
        return reply(f"Task {row['name']} ({row['id']}) is now {done['state']}.", job=row["id"], state=done["state"])

    async def _create(self, ctx: Any, origin: Any, parsed: Flags) -> dict[str, Any]:
        if origin is None:
            return reply("/task create: no active session.")
        values, switches, words = parsed
        task, once, until_done = " ".join(words).strip(), "--once" in switches, "--until-done" in switches

        def last(flag: str) -> str | None:
            return values[flag][-1] if flag in values else None

        try:
            spec = _spec({k: v for k, v in values.items() if k != "--model"}, switches, task_prompt(task))
            bounded = once or until_done
            spec.forever, spec.max_turns = not bounded, 1 if bounded else None
            effort = last("--effort")
            tune = TuneRequest(
                provider=last("--provider"),
                model=last("--model"),
                effort=normalize_effort(effort) if effort is not None else None,
            )
        except (JobsUsageError, TuneError) as e:
            return reply(f"/task create: {e}")
        jobs = (await ctx.ensure_automation()).agent_jobs
        cwd = os.path.realpath(spec.cwd or origin.stored.cwd or ".")
        live = ctx.create_job_session(origin, prompt=task, cwd=cwd, model=origin.stored.model or "", no_subagents=True)
        try:
            if not tune.empty:
                apply_tune(ctx, live, tune)
            kwargs = _job_kwargs(spec, live.stored.cwd or cwd, live.stored.model or "")
            if until_done:  # before the job: its first tick may run at once
                ctx.goal_manager(live).set(task)
            row = jobs.create(session_id=live.session_id, task=task, until_done=until_done, **kwargs)
        except (ValueError, ScheduleError) as e:  # TuneError is a ValueError; a rejected task leaves no session behind
            ctx.goal_manager(live).clear()
            ctx.store.delete(live.session_id)
            ctx.live.pop(live.session_id, None)
            return reply(f"/task create: {e}")
        if until_done:
            ctx.emit_goal(live)
        how = "one turn" if once else "until done" if until_done else "continuous"
        lines = [
            f"Task {row['name']} ({row['id']}) started: {how}, "
            f"permissions {mode_badge(spec.mode)}, session {live.session_id[:8]}.",
            f"Stop it with `k3code task stop {row['id']}`; open it with `k3code attach {live.session_id}`.",
        ]
        if spec.mode == "yolo":
            lines.append(YOLO_WARNING)
        return reply("\n".join(lines + _prereq_warnings()), job=row["id"], session_id=live.session_id)
