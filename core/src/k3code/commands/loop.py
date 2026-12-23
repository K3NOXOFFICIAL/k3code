"""/loop [interval] [--times N] [--until "<cond>"] [--max-ticks N] [--] <prompt> | status | stop [id] | list"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from k3code.automation.cronexpr import ScheduleError, parse_schedule
from k3code.automation.loops import DEFAULT_MAX_TICKS
from k3code.commands import CommandDef
from k3code.commands._util import pop_option, reply, split_args
from k3code.commands.menu import Action, Choice, Menu, MenuState, NothingToChoose, Step
from k3code.commands.menu_choices import interval_choices

USAGE = (
    '/loop [interval] <prompt> [--times N] [--until "<condition>"] [--max-ticks N]\n'
    "/loop status | stop [id] | list\n"
    "-- before the prompt ends the interval and the flags: what follows is prompt text\n"
    "interval: 5m, 1h, daily 09:00 — omit it for a self-paced loop (the model picks the next delay)."
)


def split_interval(args: list[str]) -> tuple[str | None, list[str]]:
    """Peel a leading interval (``5m`` / ``daily 09:00`` / ``every 2h``) off the arguments."""
    if len(args) >= 2 and args[0].lower() in ("daily", "every"):
        try:
            parse_schedule(" ".join(args[:2]))
            return " ".join(args[:2]), args[2:]
        except ScheduleError:
            pass
    if args:
        try:
            parse_schedule(args[0])
            return args[0], args[1:]
        except ScheduleError:
            pass
    return None, args


async def _active(state: MenuState) -> Sequence[Choice]:
    loops = (await state.ctx.ensure_automation()).loops
    rows = loops.list(active_only=True)
    if not rows:
        raise NothingToChoose("No loop is active.")
    own = any(r["session_id"] == state.session_id for r in rows)
    everything = [Choice("All loops of this session")] if own else []
    return [*everything, *(Choice(r["id"], (r["id"],), loops.describe(r)) for r in rows)]


def _check_interval(typed: str) -> None:
    """A typed interval that is none would become a flag or a part of the prompt."""
    try:
        parse_schedule(typed)
    except ScheduleError:
        raise NothingToChoose(f"Not an interval: {typed}. Use 5m, 1h, daily 09:00 or a cron expression.") from None


_NEW = (
    (
        Step(
            "Ticks",
            "Stop after how many ticks at the latest?",
            (
                Choice(str(DEFAULT_MAX_TICKS), help="the default"),
                *(Choice(n, (f"--max-ticks={n}",)) for n in ("10", "200")),
            ),
            text=("--max-ticks=",),
        ),
    ),
    (
        Step(
            "Interval",
            "How often? (or type 10m, daily 18:30 or a cron expression)",
            (Choice("self-paced", help="the model picks the next delay"), *interval_choices(lambda v: (v,))),
            text=(),
            check=_check_interval,
        ),
        Step(
            "Times",
            "End after a number of ticks?",
            (Choice("no", help="it ends when the work is done"), *(Choice(n, (f"--times={n}",)) for n in ("3", "10"))),
            text=("--times=",),
        ),
        Step(
            "Until",
            "End when a condition is met? (type it)",
            (Choice("no condition", help="it ends when the work is done"),),
            text=("--until=",),
        ),
    ),
    # after the -- nothing typed counts as a flag, an interval or a subcommand (the prompt "stop")
    (Step("Prompt", "What should it do on every tick?", text=("--",)),),
)

MENU = Menu(
    "What do you want to do with loops?",
    (
        Action("New", (), "repeat a prompt in this session", _NEW),
        Action("Status", ("status",), "show the active loops of this session"),
        Action("List", ("list",), "show all loops, also the ended ones"),
        Action("Stop", ("stop",), "end a loop", ((Step("Loop", "Stop which loop?", _active, text=()),),)),
    ),
)


class LoopCommand(CommandDef):
    menu = MENU

    def __init__(self) -> None:
        super().__init__(name="loop", help=USAGE)

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        eng = await ctx.ensure_automation()
        args = split_args(arg)
        sub = args[0] if args else "status"
        if sub in ("status", "list") and len(args) <= 1:
            rows = (
                eng.loops.list(active_only=(sub == "status"))
                if sub == "list"
                else ([r for r in eng.loops.list(active_only=True) if not session_id or r["session_id"] == session_id])
            )
            if not rows:
                return reply("No loops." if sub == "list" else "No active loops in this session.")
            return reply("\n".join(eng.loops.describe(r) for r in rows), loops=[r["id"] for r in rows])
        if sub == "stop":
            ref = args[1] if len(args) > 1 else None
            stopped = eng.loops.stop(ref, session_id=session_id)
            return reply(f"Stopped loop(s): {', '.join(stopped)}" if stopped else "No matching active loop.")
        if session_id is None or ctx.sessions.get(session_id) is None:
            return reply("No active session.")
        cut = args.index("--") if "--" in args else len(args)
        args, after = args[:cut], args[cut:]  # ``after`` starts with the --
        times = pop_option(args, "--times")
        until = pop_option(args, "--until")
        max_ticks = pop_option(args, "--max-ticks")
        try:
            n_times = int(times) if times else None
            n_max = int(max_ticks) if max_ticks else DEFAULT_MAX_TICKS
        except ValueError:
            return reply("--times and --max-ticks need whole numbers.")
        interval, rest = split_interval(args)
        # a -- behind prompt words is itself a part of the prompt: /loop run pytest -- -x
        prompt = " ".join([*rest, *after] if rest else after[1:]).strip()
        if not prompt:
            return reply(f"Usage: {USAGE}")
        live = ctx.sessions.get(session_id)
        row = eng.loops.create(
            session_id=session_id,
            prompt=prompt,
            interval=interval,
            times=n_times,
            until=until,
            max_ticks=n_max,
            cwd=live.stored.cwd or "",
        )
        mode = f"every {interval}" if interval else "self-paced"
        return reply(
            f"⟳ Loop {row['id']} started ({mode}, max {n_max} ticks). Stop it with /loop stop {row['id']}.",
            loop=row["id"],
        )
