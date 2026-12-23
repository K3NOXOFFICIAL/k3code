"""/k3jobs [list | status <job> | pause <job|all> | resume <job>], /pause <job|all> and /unpause <job|all>: control the
24/7 k3jobs engine.

(``/jobs`` is the daemon's own background jobs, ``k3code.commands.jobs``.)

k3jobs lives next to the machine that runs the jobs; every call goes through its ``--json`` CLI contract
(``k3jobs <cmd> --json``, exit 0 ok / 3 unknown job / 4 probe failed / 5 refused), locally or over ssh
(``jobs.ssh_host``). Nothing here touches the KILL switch or systemd.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import signal
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from k3code.commands import CommandDef
from k3code.commands._util import reply, split_args
from k3code.commands.jobs_menu import _job, _jobs
from k3code.commands.menu import NO_UI_FLAG, Action, Choice, Menu, MenuState, NothingToChoose, Step
from k3code.reliability.sandbox import child_env

#: k3jobs job names (``new`` enforces the same grammar); fullmatch so a trailing newline is rejected too.
NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,30}")
MAX_SHOWN = 3000  # characters of output echoed back to the chat
LOG_TAIL_LINES = 8
#: What ssh (the agent) and a local k3jobs (`systemctl --user`, its own root) need; child_env() drops the rest
PASS_THROUGH = ("SSH_AUTH_SOCK", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "K3JOBS_ROOT")

USAGE = (
    "/k3jobs [list] | /k3jobs status <job> | /k3jobs pause <job|all> | /k3jobs resume <job>\n"
    "/pause <job|all>  (same as /k3jobs pause) | /unpause <job|all>"
)


@dataclass
class Call:
    code: int  # k3jobs exit code; 124 = timed out, 127 = binary missing, 255 = ssh itself failed
    doc: dict[str, Any] | None  # the single JSON document k3jobs printed, if it parsed
    stderr: str


def valid_name(name: str) -> bool:
    return NAME_RE.fullmatch(name) is not None


def _remote_program(path: str) -> str:
    """Quote ``path`` for the remote shell but keep a leading ``~/`` expandable (quoting it would stop expansion)."""
    if path.startswith("~/"):
        return '"$HOME"/' + shlex.quote(path[2:])
    return shlex.quote(path)


def build_call(cfg: Any, args: list[str]) -> tuple[list[str], dict[str, str]]:
    """argv and env for one k3jobs invocation; argv list only, never a local shell."""
    extra = {name: os.environ[name] for name in PASS_THROUGH if name in os.environ}
    if not cfg.ssh_host:
        if cfg.root:
            extra["K3JOBS_ROOT"] = str(Path(cfg.root).expanduser())
        return [str(Path(cfg.bin).expanduser()), *args, "--json"], child_env(extra)
    if cfg.ssh_host.startswith("-"):
        raise ValueError(f"jobs.ssh_host {cfg.ssh_host!r} looks like an ssh option")
    parts = [_remote_program(cfg.bin), *(shlex.quote(a) for a in args), "--json"]
    if cfg.root:
        parts = ["env", "K3JOBS_ROOT=" + _remote_program(cfg.root), *parts]
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", cfg.ssh_host, " ".join(parts)]
    return argv, child_env(extra)


async def run_k3jobs(cfg: Any, args: list[str]) -> tuple[int, str, str]:
    """Run one k3jobs call; tests replace this function, so no test spawns a process."""
    try:
        argv, env = build_call(cfg, args)
    except ValueError as e:
        return 126, "", str(e)  # bad jobs.* config: k3jobs never ran
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,  # own process group, so a timeout can kill k3jobs' children too
        )
    except FileNotFoundError:
        return 127, "", f"not found: {argv[0]}"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=cfg.timeout_s)
    except TimeoutError:
        # kill the whole group: a surviving child keeps the pipes open and wait() would block past timeout_s
        with contextlib.suppress(ProcessLookupError):  # it may have exited while a child held the pipes open
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return 124, "", f"timed out after {cfg.timeout_s:g}s"
    code = proc.returncode if proc.returncode is not None else 1
    return code, out.decode(errors="replace"), err.decode(errors="replace")


async def call(cfg: Any, args: list[str]) -> Call:
    code, out, err = await run_k3jobs(cfg, args)
    doc: dict[str, Any] | None = None
    try:
        parsed = json.loads(out) if out.strip() else None
        doc = parsed if isinstance(parsed, dict) else None
    except ValueError:
        doc = None
    return Call(code, doc, err.strip())


def _detail(c: Call) -> str:
    msg = (c.doc or {}).get("message")
    if msg:
        return str(msg).strip()
    lines = c.stderr.splitlines()
    return lines[0].strip() if lines else ""


class Failure(str):
    """Reply text of a call that did not do what was asked; the handlers turn it into an ``error`` for ``k3code -p``."""


def explain(c: Call, cfg: Any, what: str) -> Failure:
    """One plain line for a failed call."""
    return Failure(_explain(c, cfg, what))


def _explain(c: Call, cfg: Any, what: str) -> str:
    msg = _detail(c)
    if c.code == 5:
        return f"{what}: refused by k3jobs (KILL switch or policy); nothing changed. {msg}".strip()
    if c.code == 4:
        return f"{what}: model probe failed. {msg}".strip()
    if c.code == 126:
        return f"{what}: invalid jobs config: {msg}".strip()
    if c.code == 3:
        return f"{what}: unknown job. {msg}".strip()
    if c.code == 2:
        return f"{what}: k3jobs rejected the arguments. {msg}".strip()
    if c.code == 124:
        return f"{what}: {c.stderr or 'timed out'}"
    if c.code == 127:
        return f"{what}: k3jobs not found ({cfg.bin}); set jobs.bin or jobs.ssh_host."
    if c.code == 255 and cfg.ssh_host:
        return f"{what}: could not reach {cfg.ssh_host} over ssh. {msg}".strip()
    return f"{what}: k3jobs exited {c.code}. {msg}".strip()


NOT_ACKED = "k3jobs exited 0 but did not answer with an ok JSON document (is jobs.bin the k3jobs CLI?); state unknown."


def _acked(c: Call) -> bool:
    """A state-changing call is done only when k3jobs said so: exit 0 and a JSON document that is not ok:false."""
    return c.code == 0 and c.doc is not None and c.doc.get("ok") is not False


def _jobs_of(c: Call) -> list[dict[str, Any]]:
    jobs = (c.doc or {}).get("jobs")
    return [j for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else []


BAD_LIST = "k3jobs answered, but the output is not JSON with a jobs list (is jobs.bin the k3jobs CLI?)."


def _bad_list(c: Call) -> bool:
    """A `list` that exited 0 without a usable job list must never read as 'no jobs running'."""
    jobs = (c.doc or {}).get("jobs")
    if not isinstance(jobs, list):
        return True
    # an entry we cannot read (no string name, no bool paused) would be dropped and read as "nothing running"
    return not all(
        isinstance(j, dict) and isinstance(j.get("name"), str) and isinstance(j.get("paused"), bool) for j in jobs
    )


def _rate(v: Any) -> str:
    return f"{v * 100:.0f}%" if isinstance(v, (int, float)) and not isinstance(v, bool) else "-"


def format_jobs(jobs: list[dict[str, Any]]) -> str:
    if not jobs:
        return "No jobs."
    rows = [("name", "state", "liveness", "ok 24h", "next run")]
    for j in jobs:
        state = "paused" if j.get("paused") else str(j.get("status") or "-")
        liveness, nxt = str(j.get("liveness") or "-"), str(j.get("next_run") or "-")
        rows.append((str(j.get("name", "?")), state, liveness, _rate(j.get("ok_rate_24h")), nxt))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(r)).rstrip() for r in rows)


async def do_list(cfg: Any) -> str:
    c = await call(cfg, ["list"])
    if c.code != 0:
        return explain(c, cfg, "/k3jobs")
    if _bad_list(c):
        return Failure(f"/k3jobs: {BAD_LIST}")
    return format_jobs(_jobs_of(c))


async def do_status(cfg: Any, name: str) -> str:
    if not valid_name(name):
        return Failure(f"/k3jobs status: {name!r} is not a valid job name.")
    c = await call(cfg, ["status", name])
    if c.code != 0 or c.doc is None:
        return explain(c, cfg, f"/k3jobs status {name}")
    job = c.doc.get("job") if isinstance(c.doc.get("job"), dict) else {}
    timer = c.doc.get("timer") if isinstance(c.doc.get("timer"), dict) else {}
    state = "paused" if job.get("paused") else str(job.get("status") or "-")
    lines = [
        f"{name}: {state}, liveness {job.get('liveness') or '-'}, model {job.get('model') or '-'}, "
        f"every {job.get('interval') or '-'}",
        f"ok 24h {_rate(job.get('ok_rate_24h'))} ({job.get('ok_24h', 0)}/{job.get('runs_24h', 0)}), "
        f"failures in a row {job.get('consecutive_failures', 0)}, open tasks {job.get('open_tasks', 0)}, "
        f"timer {'on' if timer.get('enabled') else 'off'}",
    ]
    runs = c.doc.get("runs")
    if isinstance(runs, list) and runs:
        lines.append("recent runs:")
        for r in [r for r in runs if isinstance(r, dict)][-5:]:
            line = f"  {r.get('ts', '?')}  {r.get('status', '?')}  {r.get('model') or '-'}  {r.get('error') or ''}"
            lines.append(line.rstrip())
    tail = str(c.doc.get("log_tail") or "").strip().splitlines()[-LOG_TAIL_LINES:]
    if tail:
        lines += ["log tail:", *(f"  {ln[:200]}" for ln in tail)]
    return "\n".join(lines)[:MAX_SHOWN]


async def do_pause(cfg: Any, name: str) -> str:
    if not valid_name(name):
        return Failure(f"/pause: {name!r} is not a valid job name.")
    c = await call(cfg, ["pause", name])
    if c.code != 0:
        return explain(c, cfg, f"/pause {name}")
    if not _acked(c):
        return Failure(f"/pause {name}: {NOT_ACKED}")
    return f"Paused {name}. /k3jobs resume {name} to start it again."


async def do_pause_all(cfg: Any) -> str:
    return await _do_all(cfg, "pause")


async def do_resume_all(cfg: Any) -> str:
    return await _do_all(cfg, "resume")


async def _do_all(cfg: Any, verb: str) -> str:
    """Pause every running job, or resume every paused one."""
    pausing = verb == "pause"
    command, done, before = ("/pause", "paused", "running") if pausing else ("/unpause", "resumed", "paused")
    c = await call(cfg, ["list"])
    if c.code != 0:
        return explain(c, cfg, f"{command} all")
    if _bad_list(c):
        return Failure(f"{command} all: {BAD_LIST} Nothing was {done}.")
    todo = [str(j["name"]) for j in _jobs_of(c) if j["paused"] is not pausing]
    if not todo:
        return f"Nothing to {verb}: " + ("every job is already paused." if pausing else "no job is paused.")
    lines: list[str] = []
    changed = 0
    for name in todo:
        if not valid_name(name):
            lines.append(f"  {name}: skipped (unexpected job name)")
            continue
        r = await call(cfg, [verb, name])
        if _acked(r):
            changed += 1
            lines.append(f"  {name}: {done}")
        elif r.code == 0:
            lines.append(f"  {name}: {NOT_ACKED}")
        else:
            lines.append("  " + explain(r, cfg, name))
    text = "\n".join([f"{done.capitalize()} {changed} of {len(todo)} {before} jobs.", *lines])[:MAX_SHOWN]
    return text if changed == len(todo) else Failure(text)  # a partial change must not exit 0 from a script


async def do_resume(cfg: Any, name: str) -> str:
    if not valid_name(name):
        return Failure(f"/k3jobs resume: {name!r} is not a valid job name.")
    c = await call(cfg, ["resume", name])
    if c.code != 0:
        return explain(c, cfg, f"/k3jobs resume {name}")
    if not _acked(c):
        return Failure(f"/k3jobs resume {name}: {NOT_ACKED}")
    extra = str((c.doc or {}).get("message") or "").strip()
    return f"Resumed {name}.{(' ' + extra) if extra else ''}"


async def running_summary(cfg: Any) -> str:
    c = await call(cfg, ["list"])
    if c.code != 0:
        return explain(c, cfg, "/pause")
    if _bad_list(c):
        return Failure(f"/pause: {BAD_LIST}")
    names = [str(j.get("name")) for j in _jobs_of(c) if not j.get("paused")]
    return "Running jobs: " + (", ".join(names) if names else "none")


def outcome(text: str) -> dict[str, Any]:
    """The reply; a failed call also carries ``error`` (chat clients ignore it, ``k3code -p`` exits non-zero on it)."""
    return reply(text, error="command_failed") if isinstance(text, Failure) else reply(text)


class K3jobsCommand(CommandDef):
    headless = True  # reads only ctx.config, so `k3code -p "/k3jobs"` works from a script or cron without a server
    needs_server = False

    def __init__(self) -> None:
        super().__init__(name="k3jobs", help=USAGE)

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        cfg = ctx.config.jobs
        args = split_args(arg)
        sub = args[0] if args else "list"
        rest = args[1:]
        if sub == "list" and not rest:
            return outcome(await do_list(cfg))
        if sub == "status" and len(rest) == 1:
            return outcome(await do_status(cfg, rest[0]))
        if sub == "pause" and len(rest) == 1:
            return outcome(await (do_pause_all(cfg) if rest[0] == "all" else do_pause(cfg, rest[0])))
        if sub == "resume" and len(rest) == 1:
            return outcome(await do_resume(cfg, rest[0]))
        return reply(f"Usage: {USAGE}")


PAUSE_HELP = (
    "/pause <job|all>: pause a 24/7 job (resume with /unpause <job>); "
    "/pause alone in a k3task session pauses the k3task (continue with /unpause)"
)

UNPAUSE_HELP = (
    "/unpause: continue the k3task paused in this session (see /pause); /unpause <job|all>: resume a paused 24/7 job"
)


def k3task_session(ctx: Any, session_id: str | None) -> Any:
    """The live k3task session the command was typed in, else None (also without a server: ``k3code -p``)."""
    sessions = getattr(ctx, "sessions", None)
    live = sessions.get(session_id) if sessions is not None and session_id else None
    return live if live is not None and live.no_subagents else None


def pause_reply(ctx: Any, live: Any) -> dict[str, Any]:
    try:
        finishing = ctx.pause_task(live)
    except ValueError as e:
        return outcome(Failure(f"/pause: {e}"))
    when = "k3task pauses after its current step." if finishing else "k3task paused."
    return reply(f"{when} /unpause continues it, /stop ends it.")


# ── the menus of /pause and /unpause ─────────────────────────────────

NAMED_MAX = 5  # jobs the question about all of them names before "+N more"


async def _engine_jobs(state: MenuState, *, paused: bool) -> list[dict[str, Any]]:
    """The 24/7 jobs that are paused, or those that are not; without one the menu ends and says why."""
    cfg = state.ctx.config.jobs
    c = await call(cfg, ["list"])
    if c.code != 0:
        raise NothingToChoose(explain(c, cfg, "24/7 jobs"))
    if _bad_list(c):
        raise NothingToChoose(f"24/7 jobs: {BAD_LIST}")
    found = [j for j in _jobs_of(c) if j["paused"] is paused and valid_name(j["name"])]
    if not found:
        raise NothingToChoose(f"No 24/7 job is {'paused' if paused else 'running'}.")
    return found


def _engine_job(question: str, *, paused: bool) -> tuple[Step, ...]:
    async def choices(state: MenuState) -> Sequence[Choice]:
        rows = [j for j in await _engine_jobs(state, paused=paused) if j["name"] != "all"]
        if not rows:  # "/pause all" means every job, without the question "All 24/7 jobs" asks
            raise NothingToChoose('The only such job is named "all"; choose "All 24/7 jobs".')
        return [
            Choice(j["name"], (j["name"],), f"{j.get('status') or '-'}, liveness {j.get('liveness') or '-'}")
            for j in rows
        ]

    return (Step("Job", question, choices),)


def _confirm_all(verb: str, *, paused: bool) -> Callable[[MenuState], Awaitable[str]]:
    async def text(state: MenuState) -> str:
        names = [j["name"] for j in await _engine_jobs(state, paused=paused)]
        more = f", +{len(names) - NAMED_MAX} more" if len(names) > NAMED_MAX else ""
        where = f" on {state.ctx.config.jobs.ssh_host}" if state.ctx.config.jobs.ssh_host else ""
        return f"{verb} all {len(names)} 24/7 jobs{where}?\n{', '.join(names[:NAMED_MAX])}{more}"

    return text


def _this_k3task(*, paused: bool) -> Callable[[MenuState], Awaitable[str]]:
    """No extra question, but the menu ends when this session is no k3task in that state."""

    async def check(state: MenuState) -> str:
        live = k3task_session(state.ctx, state.session_id)
        if live is None:
            raise NothingToChoose("This session is not a k3task.")
        if bool(live.task_paused) is not paused:
            raise NothingToChoose(f"This k3task is {'not' if paused else 'already'} paused.")
        return ""

    return check


PAUSE_MENU = Menu(
    "What do you want to pause?",
    (
        Action("This k3task", (NO_UI_FLAG,), "the k3task of this session", confirm=_this_k3task(paused=False)),
        Action(
            "Background job or task",
            ("pause",),
            "one of the daemon's running jobs and tasks",
            (_job("Pause which job or task?", _jobs("active")),),
            "jobs",
        ),
        Action("24/7 job", (), "one running k3jobs job", (_engine_job("Pause which 24/7 job?", paused=False),)),
        Action("All 24/7 jobs", ("all",), "every running k3jobs job", confirm=_confirm_all("Pause", paused=False)),
    ),
)

UNPAUSE_MENU = Menu(
    "What do you want to continue?",
    (
        Action("This k3task", (NO_UI_FLAG,), "the k3task of this session", confirm=_this_k3task(paused=True)),
        Action(
            "Background job or task",
            ("resume",),
            "one of the daemon's paused jobs and tasks",
            (_job("Continue which job or task?", _jobs("paused")),),
            "jobs",
        ),
        Action("24/7 job", (), "one paused k3jobs job", (_engine_job("Continue which 24/7 job?", paused=True),)),
        Action("All 24/7 jobs", ("all",), "every paused k3jobs job", confirm=_confirm_all("Continue", paused=True)),
    ),
)


class PauseCommand(CommandDef):
    """``/pause`` is its own command, not an alias: dispatch does not tell a handler which name was typed.

    With a job name it pauses that 24/7 job. Without one, in a k3task session, it pauses the k3task."""

    headless = True
    needs_server = False
    menu = PAUSE_MENU

    def __init__(self) -> None:
        super().__init__(name="pause", help=PAUSE_HELP)

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        cfg = ctx.config.jobs
        args = split_args(arg)
        if not args:
            if (live := k3task_session(ctx, session_id)) is not None:
                return pause_reply(ctx, live)
            return reply(f"Usage: /pause <job|all>\n{await running_summary(cfg)}")
        if len(args) != 1:
            return reply("Usage: /pause <job|all>")
        return outcome(await (do_pause_all(cfg) if args[0] == "all" else do_pause(cfg, args[0])))


class UnpauseCommand(CommandDef):
    """Not ``/resume``: that opens a stored session. With a job name it resumes that 24/7 job, like ``/pause <job>``."""

    headless = True
    needs_server = False
    menu = UNPAUSE_MENU

    def __init__(self) -> None:
        super().__init__(name="unpause", help=UNPAUSE_HELP)

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        args = split_args(arg)
        if len(args) > 1:
            return reply("Usage: /unpause [<job|all>]")
        if args:
            cfg = ctx.config.jobs
            return outcome(await (do_resume_all(cfg) if args[0] == "all" else do_resume(cfg, args[0])))
        sessions = getattr(ctx, "sessions", None)  # None under ``k3code -p``
        live = sessions.get(session_id) if sessions is not None and session_id else None
        if live is None:
            return reply("No active session.")
        try:
            ctx.unpause_task(live)
        except ValueError as e:
            return outcome(Failure(f"/unpause: {e}"))
        return reply("k3task resumed.")
