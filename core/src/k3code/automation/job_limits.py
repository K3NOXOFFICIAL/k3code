"""The guards of a job row that the job loop enforces: the daily cycle cap, the idle backoff, the cycle
timeout and the precheck.

Any other guard key (gate, workdir, ...) is stored but not enforced, so ``jobs.guards_refusal`` keeps a row
that carries one from running. A new limit is added to :data:`ENFORCED` in the change that enforces it, never before.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from typing import Any

from k3code.permissions.containment import READ_TOOLS

ENFORCED = frozenset({"max_cycles_per_day", "idle_backoff", "cycle_timeout_s", "precheck", "host_exec"})
CYCLE_TIMEOUT_RANGE_S = (30, 86400)
IDLE_DEFAULTS = {"max_factor": 8, "dwell": 2}
_IDLE_RANGES = {"max_factor": (2, 64), "dwell": (1, 20)}
NOOP = "noop"  # job_runs.note of a completed tick that did no work
MAX_IDLE_ROWS = 121  # no valid setting needs a longer streak: dwell 20, six doublings to factor 64, one more


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def refused_guards(guards: dict[str, Any]) -> list[str]:
    """The guards a job may not run with: every key not in :data:`ENFORCED`, whatever its value, an invalid cap, idle
    backoff, cycle timeout or precheck, and host execution."""
    refused = sorted(set(guards) - ENFORCED)
    cap = guards.get("max_cycles_per_day")
    if cap is not None and (not _is_int(cap) or cap < 1):
        refused.append("max_cycles_per_day (not a positive whole number)")
    if why := idle_backoff(guards)[1]:
        refused.append(f"idle_backoff ({why})")
    timeout, (low, high) = guards.get("cycle_timeout_s"), CYCLE_TIMEOUT_RANGE_S
    if timeout is not None and (not _is_int(timeout) or not low <= timeout <= high):
        refused.append(f"cycle_timeout_s (not a whole number of seconds from {low} to {high})")
    check = guards.get("precheck")
    if check is not None and (not isinstance(check, str) or not check.strip()):
        refused.append("precheck (not a shell command)")
    if guards.get("host_exec") not in (None, False):
        refused.append("host_exec (a job's commands run only in its sandbox, never on the host)")
    return refused


def idle_backoff(guards: dict[str, Any]) -> tuple[dict[str, int] | None, str]:
    """The idle backoff in force (None: off) and why an invalid setting refuses the job ("" when it is valid)."""
    raw = guards.get("idle_backoff")
    if raw is None or raw is False:
        return None, ""
    if raw is True:
        return dict(IDLE_DEFAULTS), ""
    if not isinstance(raw, dict):
        return None, "not true, false or a mapping"
    if unknown := sorted(str(k) for k in raw if k not in _IDLE_RANGES):
        return None, f"unknown key(s): {', '.join(unknown)}"
    for key, value in raw.items():
        low, high = _IDLE_RANGES[key]
        if not _is_int(value) or not low <= value <= high:
            return None, f"{key} must be a whole number from {low} to {high}"
    return {**IDLE_DEFAULTS, **raw}, ""


def is_noop(status: str, extra: dict[str, Any]) -> bool:
    """A completed tick whose only tool calls, if any, read files. Unknown tool calls count as work."""
    calls = extra.get("tool_calls")
    return status == "completed" and calls is not None and set(calls) <= READ_TOOLS


def idle_factor(idle: dict[str, int], completed: Iterable[dict[str, Any]]) -> int:
    """How many intervals to wait, from the job's completed runs, newest first (1: no backoff)."""
    streak = 0
    for run in completed:
        if run["note"] != NOOP:
            break
        streak += 1
    return int(min(idle["max_factor"], 2 ** (streak // idle["dwell"])))


def day_bounds(now: float) -> tuple[float, float]:
    """The local day of ``now``: its midnight and the next one (a day with a clock change is 23 or 25 hours)."""
    t = time.localtime(now)
    start, end = (time.mktime((t.tm_year, t.tm_mon, t.tm_mday + d, 0, 0, 0, 0, 0, -1)) for d in (0, 1))
    return start, end


def limit_lines(guards: dict[str, Any]) -> list[str]:
    """The limits in force, for ``/jobs status``."""
    if not guards:
        return []
    cap = guards.get("max_cycles_per_day")
    idle, _ = idle_backoff(guards)
    text = f"up to {idle['max_factor']}x after {idle['dwell']} idle cycles" if idle else "off"
    timeout = f"cycle timeout {t} s; " if (t := guards.get("cycle_timeout_s")) else ""
    line = f"  limits: max {cap or 'any number of'} cycles/day; {timeout}idle backoff {text}"
    check = [f"  precheck: {' '.join(c.split())}"] if (c := guards.get("precheck")) else []
    return [line, *check]
