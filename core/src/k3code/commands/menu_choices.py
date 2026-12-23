"""Choices the command menus share: models, permission modes, schedules and lists of jobs."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from k3code.commands.menu import Choice, MenuState, NothingToChoose, Step
from k3code.commands.tune import _model_rows, _provider_rows, active_provider

#: A choices function; ``Step.choices`` takes one.
Pick = Callable[[MenuState], Awaitable[Sequence[Choice]]]

DEFAULT_CHOICE = "default"  # sends no flag, so the daemon's default applies

MODE = Step(
    "Mode",
    "Which permissions?",
    (
        Choice("auto", ("--mode=auto",), "a safety check decides on each action"),
        Choice("accept-edits", ("--mode=accept-edits",), "file edits are allowed, the rest is asked"),
    ),
)
_INTERVALS = (
    ("every 5 minutes", "5m"),
    ("every 30 minutes", "30m"),
    ("every hour", "1h"),
    ("every day at 09:00", "daily 09:00"),
)


def providers(config: Any) -> list[str]:
    return [r["name"] for r in _provider_rows(config, active_provider(config, "")) if r["authenticated"]]


def models(config: Any, provider: str) -> list[str]:
    """The model keys ``provider`` defines (all of them without one), except the one named like the default choice."""
    rows = _model_rows(config, config.default_model, provider)
    return [r["key"] for r in rows if (not provider or provider in r["defined_by"]) and r["key"] != DEFAULT_CHOICE]


def flag_choices(flag: str, values: list[str]) -> list[Choice]:
    return [Choice(DEFAULT_CHOICE, help="as configured"), *(Choice(v, (f"{flag}={v}",)) for v in values)]


async def model_choices(state: MenuState) -> list[Choice]:
    provider = next((a.partition("=")[2] for a in state.args if a.startswith("--provider=")), "")
    return flag_choices("--model", models(state.ctx.config, provider))


def interval_choices(words: Callable[[str], tuple[str, ...]]) -> tuple[Choice, ...]:
    """Common schedules; ``words`` puts the interval on the command line."""
    return tuple(Choice(label, words(value)) for label, value in _INTERVALS)


def job_label(row: dict[str, Any]) -> str:
    """The id keeps two jobs with one name apart."""
    return f"{row['name']} ({row['id']})"


def job_choices(rows: Sequence[dict[str, Any]], states: Sequence[str] = ()) -> list[Choice]:
    """The jobs in one of ``states`` (all without one)."""
    found = [r for r in rows if not states or r["state"] in states]
    if not found:
        raise NothingToChoose(f"No job is {' or '.join(states)}." if states else "No jobs.")

    def help(row: dict[str, Any]) -> str:
        return f"{row['state']}: {' '.join((row.get('task') or row['prompt']).split())[:100]}"

    return [Choice(job_label(r), (r["id"],), help(r)) for r in found]
