"""/maxagents: how many sub-agents one /ultracode run may start, and how many run at once.

The setting is saved in your config.yaml unless ``--session`` is given: raising the number of agents raises what a
run can spend, and a session's own setting is kept in the session's metadata.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from k3code import confio
from k3code.autonomy.agents import (
    AUTO,
    HARD_MAX_PARALLEL,
    MAX_AGENTS_CAP,
    AgentLimits,
    agent_limits,
    clean_override,
    max_agents_value,
    session_limits,
    whole_number,
)
from k3code.commands import CommandDef
from k3code.commands._util import pop_flag, reply, split_args
from k3code.commands.menu import Action, Choice, Menu, NothingToChoose, Step
from k3code.paths import user_config_path

USAGE = (
    "Usage: /maxagents [status | <1-64> | auto | parallel <1-8> | reset] [--session]\n"
    "  <N>, auto        most sub-agents one /ultracode run may start (auto: it sizes itself, up to 24)\n"
    f"  parallel <N>     most sub-agents of this session running at the same time (1-{HARD_MAX_PARALLEL})\n"
    "  reset            drop the saved setting (with --session: this session's own)\n"
    "  --session        keep it for this session only; without it the setting is saved in config.yaml"
)


class MaxAgentsError(ValueError):
    """The argument is no setting /maxagents knows; the message says what is wrong."""


def parse(args: list[str]) -> dict[str, Any] | None:
    """The settings ``args`` change (``max_agents`` / ``max_parallel``); None for ``reset``, {} for ``status``.
    Raises :class:`MaxAgentsError` on anything else."""
    if not args or args[0].lower() == "status":
        return {}
    word = args[0].lower()
    if word == "reset":
        return None
    if word == "parallel":
        n = whole_number(_int(args[1]), lo=1, hi=HARD_MAX_PARALLEL) if len(args) == 2 else None
        if n is None:
            raise MaxAgentsError(f"parallel: a whole number from 1 to {HARD_MAX_PARALLEL}")
        return {"max_parallel": n}
    if len(args) == 1:
        value = max_agents_value(word if word == AUTO else _int(word))
        if value is None:
            raise MaxAgentsError(f"{args[0]}: a whole number from 1 to {MAX_AGENTS_CAP}, or {AUTO}")
        return {"max_agents": value}
    raise MaxAgentsError(f"Unknown setting: {' '.join(args)}")


def _int(text: str) -> Any:
    try:
        return int(text)
    except ValueError:
        return None


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    """``data[name]`` as a mutable dict, stored back when it gets a key."""
    section = data.get(name)
    section = dict(section) if isinstance(section, dict) else {}
    data[name] = section
    return section


def write_user_config(changes: dict[str, Any]) -> tuple[Any, Any]:
    """Save ``changes`` into the user's config.yaml (validated first, the old file kept as a backup)."""
    path = user_config_path()
    with confio.locked(path):  # one read-modify-write: a second edit does not drop this one's change
        data = confio.read_yaml(path)
        for key, value in changes.items():
            if key == "max_agents":
                section = _section(data, "ultracode")
            else:
                section = _section(_section(data, "autonomy"), "agents")
            if value is None:
                section.pop(key, None)
            else:
                section[key] = value
        _drop_empty(data, "ultracode")
        if isinstance(data.get("autonomy"), dict):
            _drop_empty(data["autonomy"], "agents")
        _drop_empty(data, "autonomy")
        confio.validate(data)
        return path, confio.write_yaml(path, data)


def _drop_empty(data: dict[str, Any], name: str) -> None:
    if isinstance(data.get(name), dict) and not data[name]:
        data.pop(name)


def describe(limits: AgentLimits) -> str:
    """One status paragraph: the limits in force and where each came from."""
    where = {"session": "this session", "config": "config", "default": "default"}
    agents = f"{limits.describe_max_agents()} ({where[limits.sources['max_agents']]})"
    parallel = f"{limits.max_parallel} ({where[limits.sources['max_parallel']]})"
    text = (
        f"Sub-agents: up to {agents} per /ultracode run, {parallel} running at once in this session.\n"
        f"A fan-out runs at most {limits.fanout_width} wide (autonomy.fanout.max_parallel bounds it)."
    )
    if limits.auto:
        text += f"\nmax_agents is auto: the run sizes itself from the plan, up to {limits.budget_agents}."
    return text


def _number(*before: str) -> Callable[[str], None]:
    """Refuses a typed answer that sets no number after the words ``before`` (``reset``, ``status``, 99)."""

    def check(text: str) -> None:
        try:
            changes = parse([*before, text])
        except MaxAgentsError as e:
            raise NothingToChoose(str(e)) from e
        if not changes:
            raise NothingToChoose(f"{text}: type a whole number.")

    return check


def _numbers(*values: str) -> tuple[Choice, ...]:
    return tuple(Choice(v, (v,)) for v in values)


_TOTAL = ((Step("Agents", "At most how many sub-agents?", _numbers(AUTO, "4", "8", "16"), text=(), check=_number()),),)
_PARALLEL = (
    (Step("Parallel", "At most how many?", _numbers("1", "2", "4", "8"), text=(), check=_number("parallel")),),
)

MENU = Menu(
    "Which limit of sub-agents should be set?",
    (
        Action("Per run", (), "how many one /ultracode run may start; saved in your config", _TOTAL),
        Action("Per run, this session", ("--session",), "not saved", _TOTAL),
        Action("At once", ("parallel",), "how many run at the same time; saved in your config", _PARALLEL),
        Action("At once, this session", ("--session", "parallel"), "not saved", _PARALLEL),
        Action("Reset this session", ("reset", "--session"), "back to the config's limits"),
        Action("Status", ("status",), "the limits in force"),
    ),
)


class MaxAgentsCommand(CommandDef):
    menu = MENU

    def __init__(self) -> None:
        super().__init__(
            name="maxagents",
            help="Show or set how many sub-agents a run may start and run at once: /maxagents [<N>|auto|parallel <N>]",
            aliases=["max-agents"],
        )

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        args = split_args(arg)
        session_only = pop_flag(args, "--session")
        if any(a.startswith("--") for a in args):
            return reply(USAGE)
        live = ctx.sessions.get(session_id) if session_id else None
        if session_only and live is None:
            return reply("No active session: --session needs one.")
        if not args:
            return reply(self._status(ctx, live), agent_limits=self._payload(ctx, live))
        try:
            changes = parse(args)
        except MaxAgentsError as e:
            return reply(f"{e}\n{USAGE}")
        if session_only:
            override = clean_override((live.stored.meta or {}).get("agent_limits"))
            if changes is None:
                live.stored.meta.pop("agent_limits", None)
                lead = "This session is back to the config's limits."
            else:
                override.update(changes)
                live.stored.meta["agent_limits"] = clean_override(override)
                lead = "For this session only:"
            ctx.store.save(live.stored)
        else:
            if changes is None:
                return reply("reset only applies to a session's own setting: /maxagents reset --session")
            try:
                path, backup = write_user_config(changes)
            except (confio.ConfigError, OSError) as e:
                return reply(f"Cannot save: {e}")
            ctx.apply_file_config(live.perms.cwd if live is not None else None)
            lead = f"Saved in {path}" + (f" (backup: {backup.name})." if backup else ".")
            if live is not None and (live.stored.meta or {}).get("agent_limits"):
                lead += (
                    " This session keeps its own setting (shown below); the saved one applies to your other sessions."
                )
        return reply(f"{lead}\n{self._status(ctx, live)}", agent_limits=self._payload(ctx, live))

    def _limits(self, ctx: Any, live: Any) -> AgentLimits:
        return session_limits(ctx.config, live) if live is not None else agent_limits(ctx.config)

    def _status(self, ctx: Any, live: Any) -> str:
        return describe(self._limits(ctx, live))

    def _payload(self, ctx: Any, live: Any) -> dict[str, Any]:
        limits = self._limits(ctx, live)
        return {
            "max_agents": limits.max_agents,
            "auto": limits.auto,
            "max_parallel": limits.max_parallel,
            "fanout_width": limits.fanout_width,
            "sources": dict(limits.sources),
        }
