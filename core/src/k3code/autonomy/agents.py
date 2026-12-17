"""How many sub-agents a run may start, and how many may run at once: one resolver every caller reads.

Two numbers stay apart. ``max_agents`` is the TOTAL a run (``/ultracode``) may start; ``max_parallel`` is how many
children of a session run AT THE SAME TIME. ``ultracode.max_agents`` and ``autonomy.agents.*`` set them; a session's
own setting (``/maxagents --session``, kept in the session's metadata) replaces them field by field. A value that is
no valid number counts as unset, so a bad hand-edit never breaks a turn (the config load reports it; see
:func:`check_settings`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

#: the largest ``ultracode.max_agents`` a config or /maxagents accepts
MAX_AGENTS_CAP = 64
#: ``max_agents: auto``: the run sizes itself from the plan, up to this many
AUTO_CEILING = 24
#: children running at once for one session: the largest ``autonomy.agents.max_parallel``
HARD_MAX_PARALLEL = 8
DEFAULT_MAX_PARALLEL = 4
#: the values of ``max_agents`` that mean "pick it from the task"
AUTO = "auto"
#: the session-override keys /maxagents sets
OVERRIDE_KEYS = frozenset({"max_agents", "max_parallel"})


@dataclass(frozen=True)
class AgentLimits:
    """The limits in force for one session, and where each came from."""

    #: total children one run may start; None with ``auto`` (the run sizes itself up to ``AUTO_CEILING``)
    max_agents: int | None
    auto: bool
    #: children of a session running at once (fan-out width, the model's task calls)
    max_parallel: int
    #: ``autonomy.fanout.max_parallel``: the fan-out's own width ceiling
    fanout_parallel: int
    #: where each value came from: ``session`` | ``config`` | ``default``
    sources: Mapping[str, str]

    @property
    def budget_agents(self) -> int:
        """The agent budget a run starts with (``auto`` starts at the ceiling and is trimmed later)."""
        return AUTO_CEILING if self.auto or self.max_agents is None else self.max_agents

    @property
    def fanout_width(self) -> int:
        """The widest a fan-out may run: its own ceiling, bounded by the session's parallel limit."""
        return max(1, min(self.fanout_parallel, self.max_parallel))

    def describe_max_agents(self) -> str:
        return AUTO if self.auto else str(self.max_agents)


def whole_number(value: Any, *, lo: int, hi: int | None = None) -> int | None:
    """``value`` as an int when it is a whole number in range (a bool, a fraction or a string is not), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not value.is_integer():
            return None
        value = int(value)
    if not isinstance(value, int) or value < lo or (hi is not None and value > hi):
        return None
    return value


def max_agents_value(value: Any) -> int | str | None:
    """``value`` as a max_agents setting: a whole number 1..MAX_AGENTS_CAP, ``"auto"``, or None when invalid."""
    if isinstance(value, str) and value.strip().lower() == AUTO:
        return AUTO
    return whole_number(value, lo=1, hi=MAX_AGENTS_CAP)


def agent_limits(config: Any, override: Mapping[str, Any] | None = None) -> AgentLimits:
    """The limits for a session: ``override`` (its own setting) beats ``config`` beats the defaults."""
    from k3code.autonomy import autonomy_cfg
    from k3code.autonomy.ultra import DEFAULT_MAX_AGENTS

    agents = autonomy_cfg(config).get("agents")
    agents = agents if isinstance(agents, Mapping) else {}  # what the user set, not the defaults
    ultra = dict(getattr(config, "ultracode", None) or {})
    over = dict(override or {})
    sources: dict[str, str] = {}

    def pick(name: str, candidates: list[tuple[str, Any]], default: Any) -> Any:
        for source, value in candidates:
            if value is not None:
                sources[name] = source
                return value
        sources[name] = "default"
        return default

    max_agents = pick(
        "max_agents",
        [("session", max_agents_value(over.get("max_agents"))), ("config", max_agents_value(ultra.get("max_agents")))],
        DEFAULT_MAX_AGENTS,
    )
    auto = max_agents == AUTO
    fanout_parallel = whole_number(autonomy_cfg(config)["fanout"].get("max_parallel"), lo=1) or 3
    return AgentLimits(
        max_agents=None if auto else int(max_agents),
        auto=auto,
        max_parallel=pick(
            "max_parallel",
            [
                ("session", whole_number(over.get("max_parallel"), lo=1, hi=HARD_MAX_PARALLEL)),
                ("config", whole_number(agents.get("max_parallel"), lo=1, hi=HARD_MAX_PARALLEL)),
            ],
            DEFAULT_MAX_PARALLEL,
        ),
        fanout_parallel=min(fanout_parallel, HARD_MAX_PARALLEL),
        sources=sources,
    )


def clean_override(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """The valid part of a stored session override (an imported or hand-edited one may carry anything)."""
    out: dict[str, Any] = {}
    for key, value in dict(raw or {}).items():
        if key == "max_agents" and max_agents_value(value) is not None:
            out[key] = max_agents_value(value)
        elif key == "max_parallel" and whole_number(value, lo=1, hi=HARD_MAX_PARALLEL) is not None:
            out[key] = int(value)
    return out


def check_settings(ultracode: Mapping[str, Any], agents: Mapping[str, Any]) -> None:
    """Raise ``ValueError`` for a ``ultracode`` / ``autonomy.agents`` value no run can use (checked when the config
    loads). Only keys that are present are checked, so a config that sets none of them loads as before."""
    if "max_agents" in ultracode and max_agents_value(ultracode["max_agents"]) is None:
        raise ValueError(
            f"ultracode.max_agents must be a whole number from 1 to {MAX_AGENTS_CAP}, or {AUTO!r} "
            f"(got {ultracode['max_agents']!r})"
        )
    if "max_parallel" in agents and whole_number(agents["max_parallel"], lo=1, hi=HARD_MAX_PARALLEL) is None:
        raise ValueError(
            f"autonomy.agents.max_parallel must be a whole number from 1 to {HARD_MAX_PARALLEL} "
            f"(got {agents['max_parallel']!r})"
        )


def session_limits(config: Any, session: Any) -> AgentLimits:
    """The agent limits of ``session``: its own /maxagents setting (in the session's metadata) over the config."""
    meta = getattr(getattr(session, "stored", None), "meta", None) or {}
    return agent_limits(config, clean_override(meta.get("agent_limits")))
