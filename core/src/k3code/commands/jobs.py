"""/jobs: named background agent jobs that keep running in the daemon (continuous or on an interval)."""

from __future__ import annotations

import contextlib
import os
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from k3code.automation.cronexpr import ScheduleError
from k3code.automation.job_limits import limit_lines
from k3code.automation.jobs import (
    BUDGET_PERIODS,
    DEFAULT_TICK_LIST,
    GUARD_TICKS,
    MAX_ERROR_STREAK,
    guards_refusal,
    is_until_done,
)
from k3code.automation.jobs_import import guard_lines
from k3code.automation.unattended_perms import YOLO_WARNING, mode_badge
from k3code.commands import CommandDef
from k3code.commands._util import reply, split_args
from k3code.commands.jobs_menu import MENU

USAGE = (
    "/jobs [list] | create|add|new [flags] <prompt> | status|stop|pause|resume|rm|logs <job> | bg | attach <job>\n"
    "/jobs create [--name N] [--interval 5m|cron] [--forever] [--max-turns N] [--budget-usd X] [--max-tokens N]\n"
    "             [--budget-per job|day] [--cwd P] [--model M] [--mode auto|accept-edits|yolo] [--yolo-ok] [--yolo]\n"
    "             [--allow RULE]... [--deny RULE]... [--request-key K] [--plan] <prompt>\n"
    "             flags come before the prompt (-- ends them: what follows is prompt text)\n"
    "             --yolo: no permission prompts at all (same as --mode yolo --yolo-ok)\n"
    "             --request-key K: safe to repeat (same key + same flags = the same job; other flags = an error)\n"
    "             --plan: show what would be created and change nothing\n"
    "/jobs bg [create flags] [<job>]: move this session to the daemon as a job (keeps running after k3code exits);\n"
    "             with a <job> (paused/stopped) it starts that job again in the daemon\n"
    "/jobs attach <job>: open the job's session (k3code attach <session id>); detaching leaves the job running\n"
    "/jobs stop|pause|resume|rm <job> | logs [-n N] <job> | ticks [-n N] <job> (recorded ticks, read-only)\n"
    "/jobs resume looks at the job first (last tick, held, KILL file) and says what it found.\n"
    "no --interval: the next request goes out as soon as the previous one finishes. <job>: id, name or unique prefix."
)

MODES = ("auto", "accept-edits", "yolo")
DEFAULT_MODE = "auto"
DEFAULT_LOG_LINES = 20
ADOPT_PROMPT = "Continue the task you were working on."
_VALUE_FLAGS = (
    "--name",
    "--interval",
    "--max-turns",
    "--budget-usd",
    "--max-tokens",
    "--budget-per",
    "--cwd",
    "--model",
    "--mode",
    "--allow",
    "--deny",
    "--request-key",
)
_BOOL_FLAGS = ("--forever", "--yolo", "--yolo-ok", "--plan")
_CREATE_ALIASES = ("add", "new")


class JobsUsageError(ValueError):
    """The command line is wrong; the message is shown to the user as it is."""


@dataclass
class CreateSpec:
    prompt: str
    name: str = ""
    interval: str | None = None
    forever: bool = False
    max_turns: int | None = None
    budget_usd: float | None = None
    max_tokens: int | None = None
    budget_per: str = "job"
    cwd: str = ""
    model: str = ""
    mode: str = DEFAULT_MODE
    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    yolo_ok: bool = False
    request_key: str = ""
    plan: bool = False


def _number(flag: str, raw: str, kind: type) -> Any:
    try:
        return kind(raw)
    except ValueError:
        want = "a whole number" if kind is int else "a number"
        raise JobsUsageError(f"{flag} needs {want}, not {raw!r}") from None


def _scan_flags(
    tokens: list[str],
    *,
    prompt_follows: bool = False,
    value_flags: tuple[str, ...] = _VALUE_FLAGS,
    bool_flags: tuple[str, ...] = _BOOL_FLAGS,
) -> tuple[dict[str, list[str]], set[str], list[str]]:
    """Split ``tokens`` into flag values, bool flags and the prompt words (everything after the flags).

    ``prompt_follows``: the words are a prompt, so a job flag among them (``do it --yolo``) is refused rather than
    silently sent to the model as text; after ``--`` every word is prompt text."""
    values: dict[str, list[str]] = {}
    switches: set[str] = set()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if not tok.startswith("--"):
            if prompt_follows:
                late = next((w for w in tokens[i:] if w.partition("=")[0] in value_flags + bool_flags), None)
                if late is not None:
                    raise JobsUsageError(
                        f"flags must come before the prompt: found {late.partition('=')[0]!r} after it "
                        "(put -- before the prompt to keep it as text)"
                    )
            break
        flag, eq, inline = tok.partition("=")
        if flag in bool_flags and not eq:
            switches.add(flag)
            i += 1
        elif flag in value_flags:
            if eq:
                value = inline
                i += 1
            elif i + 1 < len(tokens):
                value = tokens[i + 1]
                i += 2
            else:
                raise JobsUsageError(f"{flag} needs a value")
            values.setdefault(flag, []).append(value)
        else:
            raise JobsUsageError(f"unknown flag {flag!r}")
    return values, switches, tokens[i:]


def parse_create(tokens: list[str]) -> CreateSpec:
    """The words after ``/jobs create``: flags first, then the prompt. Raises JobsUsageError."""
    values, switches, words = _scan_flags(tokens, prompt_follows=True)
    prompt = " ".join(words).strip()
    if not prompt:
        raise JobsUsageError("a job needs a prompt: /jobs create [flags] <prompt>")
    return _spec(values, switches, prompt)


def parse_bg(tokens: list[str]) -> tuple[CreateSpec, str]:
    """The words after ``/jobs bg``: the create flags (same rules) and at most one job ref. The spec carries the
    default prompt; ``ref`` is empty when the current session is adopted. Raises JobsUsageError."""
    values, switches, words = _scan_flags(tokens)
    if len(words) > 1:
        raise JobsUsageError("/jobs bg takes one job (id, name or unique prefix) or none")
    ref = words[0] if words else ""
    for only_create in ("--plan", "--request-key"):
        if only_create in switches or only_create in values:
            raise JobsUsageError(f"{only_create} belongs to /jobs create, not /jobs bg")
    if ref and (values or switches):
        raise JobsUsageError("flags only apply when /jobs bg moves this session: drop them to resume a job")
    return _spec(values, switches, ADOPT_PROMPT), ref


def _spec(values: dict[str, list[str]], switches: set[str], prompt: str) -> CreateSpec:
    def last(flag: str) -> str | None:
        return values[flag][-1] if flag in values else None

    mode = last("--mode") or DEFAULT_MODE
    if mode not in MODES:
        raise JobsUsageError(f"--mode must be one of {', '.join(MODES)}, not {mode!r}")
    yolo = "--yolo" in switches  # --mode yolo and the acknowledgement in one flag
    if yolo and "--mode" in values and mode != "yolo":
        raise JobsUsageError(f"--yolo and --mode {mode} exclude each other")
    if yolo:
        mode = "yolo"
    elif mode == "yolo" and "--yolo-ok" not in switches:
        raise JobsUsageError("--mode yolo runs without any approval: add --yolo-ok to confirm it, or use --yolo")
    allow, deny = values.get("--allow", []), values.get("--deny", [])
    if allow and mode == "auto":
        raise JobsUsageError("--allow only works with --mode accept-edits or yolo")
    if deny and mode != "auto":
        raise JobsUsageError("--deny only works with --mode auto")
    budget_per = last("--budget-per") or "job"
    if budget_per not in BUDGET_PERIODS:
        raise JobsUsageError(f"--budget-per must be one of {', '.join(BUDGET_PERIODS)}, not {budget_per!r}")
    max_turns = last("--max-turns")
    budget_usd = last("--budget-usd")
    max_tokens = last("--max-tokens")
    if "--forever" in switches and max_turns is not None:
        raise JobsUsageError("--forever and --max-turns exclude each other")
    return CreateSpec(
        prompt=prompt,
        name=last("--name") or "",
        interval=last("--interval"),
        forever="--forever" in switches,
        max_turns=_number("--max-turns", max_turns, int) if max_turns is not None else None,
        budget_usd=_number("--budget-usd", budget_usd, float) if budget_usd is not None else None,
        max_tokens=_number("--max-tokens", max_tokens, int) if max_tokens is not None else None,
        budget_per=budget_per,
        cwd=last("--cwd") or "",
        model=last("--model") or "",
        mode=mode,
        allow=allow,
        deny=deny,
        yolo_ok=yolo or "--yolo-ok" in switches,
        request_key=last("--request-key") or "",
        plan="--plan" in switches,
    )


# ── rendering ────────────────────────────────────────────────────────


def _age(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 90:
        return f"{s}s"
    if s < 5400:
        return f"{round(s / 60)}m"
    if s < 172800:
        return f"{round(s / 3600)}h"
    return f"{round(s / 86400)}d"


def _spent(row: dict[str, Any]) -> str:
    spent = row.get("spent") or {}
    usd, tokens = float(spent.get("usd", 0.0)), int(spent.get("tokens", 0))
    return f"${usd:.2f} / {tokens} tok"


def _kind(row: dict[str, Any]) -> str:
    if row["mode"] == "interval":
        return f"every {row['interval']}"
    return "once" if row["task"] and not row["forever"] else "continuous"  # task --once


def _table(rows: list[dict[str, Any]], now: float) -> str:
    header = ("name", "state", "mode", "perms", "ticks", "last tick", "spent")
    body = [
        (
            r["name"],
            r["state"],
            _kind(r),
            mode_badge(r["permission_mode"]),
            str(r["ticks"]),
            f"{_age(now - r['last_tick_at'])} ago" if r["last_tick_at"] else "-",
            _spent(r),
        )
        for r in rows
    ]
    widths = [max(len(line[i]) for line in [header, *body]) for i in range(len(header))]
    return "\n".join(
        "  ".join(c.ljust(w) for c, w in zip(line, widths, strict=True)).rstrip() for line in [header, *body]
    )


def _detail(row: dict[str, Any], now: float, log: str) -> str:
    caps, budget = row["caps"], row["budget"]
    limits = "no tick/turn cap (--forever)" if row["forever"] else f"max {caps.get('max_turns', '?')} turns"
    if is_until_done(row):
        limits = "until done"
    if budget:
        parts = [f"${budget['usd']:g}" for _ in [0] if "usd" in budget] + (
            [f"{budget['tokens']} tokens"] if "tokens" in budget else []
        )
        limits += f"; budget {' / '.join(parts)} per {budget.get('per', 'job')}"
    last = f"{_age(now - row['last_tick_at'])} ago" if row["last_tick_at"] else "never"
    lines = [
        f"{row['name']} ({row['id']}): {row['state']}, {_kind(row)}",
        f"  session {row['session_id']}  cwd {row['cwd'] or '-'}  model {row['model'] or '-'}",
        f"  permissions {mode_badge(row['permission_mode'])}  yolo_ok {'yes' if row['yolo_ok'] else 'no'}"
        + (f"  allow {row['allow']}" if row["allow"] else "")
        + (f"  deny {row['deny']}" if row["deny"] else ""),
        f"  {limits}",
        f"  ticks {row['ticks']}  last tick {last}  spent {_spent(row)}  error streak {row['error_streak']}",
        f"  prompt: {' '.join(row['prompt'].split())[:200]}",
    ]
    if row.get("description"):
        lines.insert(1, f"  {row['description']}")
    lines += limit_lines(row["guards"]) if guards_refusal(row) is None else guard_lines(row)
    if row["stop_reason"]:
        lines.append(f"  reason: {row['stop_reason']}")
    if row["last_result"]:
        lines.append(f"  last result: {row['last_result']}")
    lines.append(f"  log: {log}")
    return "\n".join(lines)


def _take_count(rest: list[str], default: int) -> tuple[int, list[str], str]:
    """``-n N`` / ``-n=N`` out of ``rest``: the count, the other words and an error message ("" when fine)."""
    args = list(rest)
    for i, a in enumerate(args):
        if a == "-n" and i + 1 < len(args):
            raw = args[i + 1]
            del args[i : i + 2]
        elif a.startswith("-n="):
            raw = a[3:]
            del args[i]
        else:
            continue
        if not raw.isdigit() or int(raw) < 1:
            return default, args, f"-n needs a positive whole number, not {raw!r}"
        return int(raw), args, ""
    return default, args, ""


def _tail_lines(path: Path, count: int) -> list[str]:
    """The last ``count`` lines of ``path`` without reading the whole file: read chunks from the end until ``count``
    newlines are held. A job's log grows without bound, so a full read of a long-lived job's log is wasteful."""
    with path.open("rb") as f:
        f.seek(0, 2)  # end
        size = f.tell()
        chunk = 8192
        held = b""
        while size > 0 and held.count(b"\n") < count + 1:
            step = min(chunk, size)
            size -= step
            f.seek(size)
            held = f.read(step) + held
        lines = held.decode("utf-8", "replace").splitlines()
        # the first line may be a partial line cut by the chunk boundary: drop it unless the whole file is held
        if size > 0 and len(lines) > 1:
            lines = lines[1:]
        return [line.rstrip("\n") for line in lines[-count:]]


def _task_session(ctx: Any, row: dict[str, Any]) -> Any:
    """The live session of a `k3code task` job, loaded when needed; None for any other job or a deleted session."""
    if ctx is None or not row["task"] or not row["session_id"]:
        return None
    live = ctx.live.get(row["session_id"])
    if live is None and (stored := ctx.store.get(row["session_id"])) is not None:
        live = ctx.live_for(stored)
    return live


def _found_lines(found: dict[str, Any], now: float) -> list[str]:
    """What ``JobManager.inspect`` saw, for ``/jobs resume``."""
    last = found["last_run"]
    lines = [
        f"  was {found['state']}"
        + (f" ({found['stop_reason']})" if found["stop_reason"] else "")
        + f"; {found['ticks']} tick(s) done, error streak {found['error_streak']}"
    ]
    if last:
        when = f"{_age(now - last['finished_at'])} ago" if last["finished_at"] else "still running or cut short"
        lines.append(
            f"  last tick: {last['status']}, {when}" + (f", error: {last['error'][:120]}" if last["error"] else "")
        )
    else:
        lines.append("  last tick: none recorded")
    if found["held"]:
        lines.append("  the last tick was held (daemon halted or in safe mode): it is retried by itself")
    if found["kill_pending"]:
        lines.append("  a KILL file is waiting")
    return lines


def _ticks_table(recorded: list[dict[str, Any]]) -> str:
    stamp = "%Y-%m-%d %H:%M:%S"
    out = []
    for r in recorded:
        at = time.strftime(stamp, time.localtime(r["started_at"]))
        tail = r["error"] or r["summary"]
        out.append(f"{at}  {r['status']:<11} calls={r['api_calls']}  {' '.join(tail.split())[:100]}".rstrip())
    return "\n".join(out)


def _guards(spec: CreateSpec) -> str:
    budget = []
    if spec.budget_usd is not None:
        budget.append(f"${spec.budget_usd:g}")
    if spec.max_tokens is not None:
        budget.append(f"{spec.max_tokens} tokens")
    guards = [
        f"loop guard (pauses after {GUARD_TICKS} identical ticks)",
        f"error backoff (fails after {MAX_ERROR_STREAK} failed ticks in a row)",
        f"budget cap ({' / '.join(budget)} per {spec.budget_per})" if budget else "no budget cap",
    ]
    return "--forever: no tick or turn cap. Guards in force: " + "; ".join(guards) + "."


def _prereq_warnings() -> list[str]:
    """Doctor lines for what keeps a job alive after logout (linger). Absent in a build without them."""
    try:
        from k3code.service import jobs_prereq_warnings
    except ImportError:
        return []
    with contextlib.suppress(Exception):  # a failing doctor check must not block the command
        found = jobs_prereq_warnings()
        return [found] if isinstance(found, str) else [str(w) for w in found or []]
    return []


# ── the command ──────────────────────────────────────────────────────


class JobsCommand(CommandDef):
    menu = MENU

    def __init__(self) -> None:
        super().__init__(name="jobs", help=USAGE)

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        args = split_args(arg)
        sub = args[0] if args else "list"
        rest = args[1:]
        if sub == "bg":
            return await self._bg(ctx, session_id, rest)
        if sub == "adopt":  # internal: the TUI's process hands a released session to the daemon
            return await self._adopt(ctx, rest)
        if sub in _CREATE_ALIASES:
            sub = "create"
        if sub not in ("list", "status", "create", "stop", "pause", "resume", "rm", "logs", "ticks", "attach"):
            return reply(f"Unknown /jobs subcommand {sub!r}.\n{USAGE}")
        if sub == "create":
            try:
                spec = parse_create(rest)  # a bad command line never needs the daemon to be told so
            except JobsUsageError as e:
                return reply(f"/jobs create: {e}\n{USAGE}")
            return await self._create(ctx, session_id, spec, rest)
        eng = await ctx.ensure_automation()
        jobs = eng.agent_jobs
        if sub == "list" or (sub == "status" and not rest):
            rows = jobs.list()
            return reply(_table(rows, jobs.clock.now()) if rows else "No jobs.")
        if sub == "logs":
            return self._logs(jobs, rest)
        if sub == "ticks":
            return self._ticks(jobs, rest)
        if not rest:
            return reply(f"/jobs {sub} needs a job: id, name or unique prefix.")
        try:
            row = jobs.get(rest[0])
        except KeyError:
            return reply(f"No job matches {rest[0]!r}. List them with /jobs.")
        except ValueError as e:
            return reply(str(e))
        if sub == "resume" and (why := guards_refusal(row)) is not None:  # before a session is made for it
            return reply(why, job=row["id"], state=row["state"])
        if sub == "resume" and row["state"] == "paused" and not row["session_id"]:  # an imported job
            origin = ctx.sessions.get(session_id) if session_id else None
            if origin is None:
                return reply("No active session.")
            live = ctx.create_job_session(origin, prompt=row["prompt"], cwd=row["cwd"], model=row["model"])
            jobs.db.update_agent_job(
                row["id"], session_id=live.session_id, cwd=live.stored.cwd or row["cwd"], model=live.stored.model
            )
            row = jobs.get(row["id"])
        return await self._act(jobs, sub, row, ctx)

    async def _act(self, jobs: Any, sub: str, row: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
        job_id, name = row["id"], row["name"]
        if sub == "attach":
            return self._attach(ctx, row)
        if sub == "status":
            return reply(_detail(row, jobs.clock.now(), str(jobs.log_path(job_id))), job=job_id)
        if sub == "rm":
            live = _task_session(ctx, row) if row["state"] != "done" else None
            jobs.remove(job_id)
            if live is not None:
                ctx.task_removed(live)
            return reply(f"Removed job {name} ({job_id}). Its log stays at {jobs.log_path(job_id)}.", job=job_id)
        if sub == "resume":
            return self._resume(jobs, job_id, ctx)
        if sub == "pause" and row["state"] == "active" and (live := _task_session(ctx, row)) is not None:
            ctx.pause_task(live)  # the job and its session: the step in progress ends first
            done = jobs.get(job_id)
        elif sub == "stop" and row["state"] in ("active", "paused") and (live := _task_session(ctx, row)) is not None:
            # A task job's session is the task itself: stopping the job must end its running turn now, as the agent
            # view's stop does. jobs.stop alone cancels the tick but leaves the turn running.
            await ctx.hold_session(live)
            done = jobs.get(job_id)
        else:
            done = {"stop": jobs.stop, "pause": jobs.pause}[sub](job_id)
        return reply(f"Job {name} ({job_id}) is now {done['state']}.", job=job_id, state=done["state"])

    def _resume(self, jobs: Any, job_id: str, ctx: Any = None) -> dict[str, Any]:
        """Look at the job (last tick, held, KILL file), retry it only when that allows it, and say what was found."""
        found = jobs.inspect(job_id)
        waiting = found["state"] == "paused" and not found["kill_pending"]
        stopped = found["state"] == "stopped" and not found["kill_pending"]
        row = jobs.get(job_id)
        live = _task_session(ctx, row) if (waiting or stopped) else None
        try:
            if live is not None and waiting:
                ctx.unpause_task(live)
                done = jobs.get(job_id)
            elif live is not None and stopped:
                # A stopped task job must be started again, as the agent view's restart does: jobs.resume only
                # restarts a paused job and leaves a stopped one stopped.
                done = jobs.start(job_id)
                ctx.release_task(live)
            else:
                done = jobs.resume(job_id)
        except ValueError as e:
            return reply(str(e), job=job_id)
        name = done["name"]
        head = f"Job {name} ({job_id}) is now {done['state']}."
        # only a task job is started again from stopped, so only there does removing the file help
        resumable = found["state"] == "paused" or (found["state"] == "stopped" and row["task"])
        if resumable and done["state"] == found["state"] and found["kill_pending"]:
            head = (
                f"Job {name} ({job_id}) stays {done['state']}: its KILL file is still there ({jobs.kill_path(job_id)}) "
                "and would stop it again on the first tick. Remove the file, then /jobs resume."
            )
        return reply("\n".join([head, *_found_lines(found, jobs.clock.now())]), job=job_id, state=done["state"])

    def _ticks(self, jobs: Any, rest: list[str]) -> dict[str, Any]:
        count, args, error = _take_count(rest, DEFAULT_TICK_LIST)
        if error:
            return reply(f"/jobs ticks: {error}")
        if not args:
            return reply("/jobs ticks [-n N] <job>")
        try:
            row = jobs.get(args[0])
            recorded = jobs.ticks(row["id"], count)
        except KeyError:
            return reply(f"No job matches {args[0]!r}. List them with /jobs.")
        except ValueError as e:
            return reply(str(e))
        if not recorded:
            return reply(f"Job {row['name']} has no recorded ticks.", job=row["id"])
        return reply(
            f"{row['name']} ({row['state']}), last {len(recorded)} tick(s):\n" + _ticks_table(recorded), job=row["id"]
        )

    def _logs(self, jobs: Any, rest: list[str]) -> dict[str, Any]:
        count, args, error = _take_count(rest, DEFAULT_LOG_LINES)
        if error:
            return reply(f"/jobs logs: {error}")
        if not args:
            return reply("/jobs logs [-n N] <job>")
        try:
            row = jobs.get(args[0])
        except KeyError:
            return reply(f"No job matches {args[0]!r}. List them with /jobs.")
        except ValueError as e:
            return reply(str(e))
        path = jobs.log_path(row["id"])
        try:
            tail = _tail_lines(path, count)
        except OSError:
            return reply(f"Job {row['name']} has no log yet ({path}).")
        return reply("\n".join(tail) if tail else f"The log of {row['name']} is empty.", job=row["id"])

    # ── bg / attach ──────────────────────────────────────────────────

    async def _bg(self, ctx: Any, session_id: str | None, tokens: list[str]) -> dict[str, Any]:
        try:
            spec, ref = parse_bg(tokens)
        except JobsUsageError as e:
            return reply(f"/jobs bg: {e}\n{USAGE}")
        in_daemon = getattr(ctx, "socket_path", None) is not None
        origin = ctx.sessions.get(session_id) if session_id else None
        if origin is None and not ref:
            return reply("No active session.")
        if not in_daemon:  # the daemon owns the ticking: without one a job would die with this process
            if not _daemon_up():
                return reply(_no_daemon("bg"))
            if ref:
                return reply(await _forward(f"jobs bg {shlex.quote(ref)}", origin))
        if ref:
            return self._resume_in_daemon(await ctx.ensure_automation(), ref, ctx)
        from k3code.gateway.server import _ctx_client, _InvalidParams

        client = _ctx_client.get()
        if in_daemon:  # this session already lives in the daemon: it becomes the job, the client gets a fresh one
            line = await self._adopt_session(ctx, origin.session_id, spec)
            if not line.startswith("Job "):
                return reply(line)
            fresh = ctx.fresh_for_client(origin, client)
            return reply(
                f"{line}\nYou are now in a fresh session ({fresh.session_id[:8]}).", new_session_id=fresh.session_id
            )
        try:
            fresh = await ctx.release_for_handoff(origin, client)  # released here BEFORE the daemon may tick it
        except _InvalidParams as e:
            return reply(f"/jobs bg: {e}")
        command = f"jobs adopt {origin.session_id} {shlex.join(tokens)}"
        out = await _forward(command, origin)
        if not out.startswith("Job "):  # the daemon did not take it: give the session back
            ctx.reclaim_after_handoff(origin.session_id, client)
            return reply(f"/jobs bg: the daemon did not take the session, it stays here. {out}")
        return reply(
            f"{out}\nYou are now in a fresh session ({fresh.session_id[:8]}).", new_session_id=fresh.session_id
        )

    async def _adopt(self, ctx: Any, rest: list[str]) -> dict[str, Any]:
        """``/jobs adopt <session_id> [flags]``: the daemon loads a stored session and ticks it as a job."""
        if getattr(ctx, "socket_path", None) is None:
            return reply("error: /jobs adopt runs in the daemon only")
        if not rest:
            return reply("error: /jobs adopt needs a session id")
        try:
            spec, _ = parse_bg(rest[1:])
        except JobsUsageError as e:
            return reply(f"error: {e}")
        return reply(await self._adopt_session(ctx, rest[0], spec))

    async def _adopt_session(self, ctx: Any, session_id: str, spec: CreateSpec) -> str:
        stored = ctx.store.get(session_id)
        if stored is None:
            return f"error: unknown session {session_id}"
        live = ctx.live_for(stored)  # the machinery the daemon uses to continue goals and loops
        if live.turn_in_flight:
            return "error: a turn is running in that session; wait for it or /stop it"
        eng = await ctx.ensure_automation()
        stored.meta["origin"] = "job"
        stored.title = stored.title or " ".join(spec.prompt.split())[:60]
        ctx.store.save(stored)
        try:
            row = _new_job(eng, session_id, spec, spec.cwd or stored.cwd or "", spec.model or stored.model or "")
        except (ValueError, ScheduleError) as e:
            stored.meta.pop("origin", None)
            ctx.store.save(stored)
            return f"error: {e}"
        lines = [
            f"Job {row['name']} ({row['id']}) runs in the daemon: {_kind(row)}, permissions {mode_badge(spec.mode)}, "
            f"session {session_id[:8]}.",
            f"It keeps going after k3code exits. Come back with /jobs attach {row['name']}; stop it with /jobs stop.",
        ]
        if spec.forever:
            lines.append(_guards(spec))
        if spec.mode == "yolo":
            lines.append(YOLO_WARNING)
        return "\n".join(lines + _prereq_warnings())

    def _resume_in_daemon(self, eng: Any, ref: str, ctx: Any) -> dict[str, Any]:
        try:
            row = eng.agent_jobs.get(ref)
            if (live := _task_session(ctx, row)) is not None and row["state"] == "paused":
                ctx.unpause_task(live)
                row = eng.agent_jobs.get(row["id"])
            else:
                row = eng.agent_jobs.start(row["id"])
                if live is not None:
                    ctx.release_task(live)
        except KeyError:
            return reply(f"No job matches {ref!r}. List them with /jobs.")
        except ValueError as e:
            return reply(str(e))
        return reply(f"Job {row['name']} ({row['id']}) is {row['state']} in the daemon.", job=row["id"])

    def _attach(self, ctx: Any, row: dict[str, Any]) -> dict[str, Any]:
        sid, name = row["session_id"], row["name"]
        text = (
            f"Job {name} ({row['state']}) runs in session {sid}.\n"
            f"Attach: k3code attach {sid}  (detaching leaves it running)"
        )
        if (
            getattr(ctx, "socket_path", None) is None
        ):  # this process is not the daemon: opening it here would be a 2nd writer
            return reply(text, job=row["id"], session_id=sid)
        return reply(text, job=row["id"], session_id=sid, attach_session_id=sid)

    # ── create ───────────────────────────────────────────────────────

    async def _plan(self, ctx: Any, spec: CreateSpec, cwd: str, model: str) -> dict[str, Any]:
        """``/jobs create --plan``: validate exactly like create and describe the job. Nothing is stored or started."""
        eng = await ctx.ensure_automation()
        try:
            plan = eng.agent_jobs.plan(request_key=spec.request_key, **_job_kwargs(spec, cwd, model))
        except (ValueError, ScheduleError) as e:
            return reply(f"/jobs create: {e}")
        return reply(_plan_text(plan, spec), plan=True)

    async def _create(self, ctx: Any, session_id: str | None, spec: CreateSpec, tokens: list[str]) -> dict[str, Any]:
        origin = ctx.sessions.get(session_id) if session_id else None
        if origin is None:
            return reply("No active session.")
        # One spelling per directory (what the job session stores), so a repeat of a keyed create compares equal.
        cwd = os.path.realpath(spec.cwd or origin.stored.cwd or ".")
        model = spec.model or origin.stored.model or ""
        if spec.plan:
            return await self._plan(ctx, spec, cwd, model)
        if getattr(ctx, "socket_path", None) is None:  # not the daemon: the daemon owns the ticking
            forwarded = await _via_daemon(tokens, cwd, model)
            if forwarded is not None:
                return reply(forwarded)
            warnings = [
                "Warning: no k3code daemon is running, so this job runs inside this process and stops when it exits. "
                "Start the daemon (`k3code service install`, or `k3code daemon`) and create the job again to keep it."
            ]
        else:
            warnings = []
        eng = await ctx.ensure_automation()
        if spec.request_key:  # a repeat is answered before it builds a session for a job that already exists
            try:
                known = eng.agent_jobs.find_request(spec.request_key, **_job_kwargs(spec, cwd, model))
            except (ValueError, ScheduleError) as e:  # RequestKeyConflict is a ValueError
                return reply(f"/jobs create: {e}")
            if known is not None:
                return reply(
                    f"Job {known['name']} ({known['id']}) already exists for request key {spec.request_key!r} "
                    f"({known['state']}); nothing new was created.",
                    job=known["id"],
                    session_id=known["session_id"],
                )
        live = ctx.create_job_session(origin, prompt=spec.prompt, cwd=cwd, model=model)
        try:
            row = _new_job(eng, live.session_id, spec, live.stored.cwd or cwd, live.stored.model or model)
        except (ValueError, ScheduleError) as e:  # a rejected job leaves no session behind
            ctx.store.delete(live.session_id)
            ctx.live.pop(live.session_id, None)
            return reply(f"/jobs create: {e}")
        lines = [
            f"Job {row['name']} ({row['id']}) started: {_kind(row)}, permissions {mode_badge(spec.mode)}, "
            f"session {live.session_id[:8]}.",
            f"Stop it with /jobs stop {row['name']}; follow it with /jobs logs {row['name']}.",
        ]
        if spec.forever:
            lines.append(_guards(spec))
        if spec.mode == "yolo":
            lines.append(YOLO_WARNING)
        lines += warnings + _prereq_warnings()
        return reply("\n".join(lines), job=row["id"], session_id=live.session_id)


def _job_kwargs(spec: CreateSpec, cwd: str, model: str) -> dict[str, Any]:
    """The job parameters of ``spec`` as ``JobManager.create`` / ``plan`` / ``find_request`` take them."""
    return {
        "prompt": spec.prompt,
        "name": spec.name,
        "interval": spec.interval,
        "forever": spec.forever,
        "max_turns": spec.max_turns,
        "budget_usd": spec.budget_usd,
        "max_tokens": spec.max_tokens,
        "budget_per": spec.budget_per,
        "cwd": cwd,
        "model": model,
        "permission_mode": spec.mode,
        "allow": spec.allow,
        "deny": spec.deny,
        "yolo_ok": spec.yolo_ok,
    }


def _plan_text(plan: dict[str, Any], spec: CreateSpec) -> str:
    limits = "no tick/turn cap (--forever)" if plan["forever"] else f"max {plan['max_turns']} turns"
    budget = plan["budget"]
    if budget:
        parts = ([f"${budget['usd']:g}"] if "usd" in budget else []) + (
            [f"{budget['tokens']} tokens"] if "tokens" in budget else []
        )
        limits += f"; budget {' / '.join(parts)} per {budget['per']}"
    lines = [
        f"Plan for {plan['name']}: {'every ' + plan['interval'] if plan['interval'] else 'continuous'}, "
        f"permissions {mode_badge(plan['permission_mode'])}",
        f"  {limits}",
        f"  cwd {plan['cwd'] or '-'}  model {plan['model'] or '-'}",
        f"  prompt: {' '.join(plan['prompt'].split())[:200]}",
    ]
    if plan["request"] == "exists":
        lines.append(
            f"  request key {spec.request_key!r}: job {plan['job']} exists with these flags, create would return it"
        )
    elif plan["request"] == "new":
        lines.append(f"  request key {spec.request_key!r}: unused, create would make a new job")
    if spec.forever:
        lines.append("  " + _guards(spec))
    if spec.mode == "yolo":
        lines.append("  " + YOLO_WARNING)
    lines.append("Dry run: nothing was created.")
    return "\n".join(lines)


def _new_job(eng: Any, session_id: str, spec: CreateSpec, cwd: str, model: str) -> dict[str, Any]:
    return eng.agent_jobs.create(session_id=session_id, request_key=spec.request_key, **_job_kwargs(spec, cwd, model))


def _daemon_up() -> bool:
    try:
        from k3code.service import daemon_reachable
    except ImportError:
        return False
    return daemon_reachable()


def _no_daemon(sub: str) -> str:
    lines = [
        f"/jobs {sub}: no k3code daemon is running, so a job would stop when this process exits. "
        "Nothing was changed; start the daemon and run it again."
    ]
    return "\n".join(lines + _prereq_warnings())


async def _forward(command: str, origin: Any) -> str:
    from k3code.daemon import slash_via_daemon

    try:
        return await slash_via_daemon(command, cwd=(origin.stored.cwd if origin else "") or ".")
    except Exception as e:  # noqa: BLE001 - socket gone, auth failed ...
        return f"error: {e}"


async def _via_daemon(tokens: list[str], cwd: str, model: str) -> str | None:
    """Run ``/jobs create`` in the daemon, with this session's cwd and model unless the flags say otherwise.
    ``None``: no daemon answered (the caller then runs it here, with a warning)."""
    from k3code.daemon import slash_via_daemon

    pinned = [x for flag, val in (("--cwd", cwd), ("--model", model)) if val for x in (flag, val)]
    command = "jobs create " + shlex.join([*pinned, *tokens])  # the user's own flags come later and win
    try:
        return await slash_via_daemon(command, cwd=cwd or ".")
    except (TimeoutError, OSError, ConnectionError):
        return None
    except Exception as e:  # noqa: BLE001 - AuthFailed and friends: the daemon is there but did not take it
        return f"error: the daemon refused the job: {e}"
