"""A job's ``precheck``: a shell command that decides, before a cycle's turn, whether there is anything to do.

It is text from a job spec, so it runs only as a guarded job's bash does: the hardline check with the job's overlay, the
containment's own verdict, then :func:`k3code.reliability.sandbox.contained_prefix`. Whatever cannot be contained is
refused with a reason; it never runs on the host and never asks.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from k3code.automation.runner import RunResult
from k3code.permissions import hardline
from k3code.permissions.containment import JobContainment, work_root

TIMEOUT_S = 300.0  # or the job's cycle timeout, when that is shorter
NOTHING_TO_DO = 10  # the exit status that skips the cycle
STANDBY = "standby"  # job_runs.status of a cycle the precheck skipped
OUTPUT_CHARS = 200


@dataclass(frozen=True)
class Precheck:
    command: str
    job: str  # the job's name: its directory under the work root
    killed: Callable[[], bool]  # the job's KILL file waits


def _containment(live: Any, job: str, configured_root: str) -> JobContainment:
    """The session's containment, else one from the job's name. ValueError: none is possible, it is another job's, or
    its clone is not a directory at its own place with a ``.git`` directory of its own."""
    policy = live.perms.containment or JobContainment(job=job, work_root=str(work_root(configured_root)))
    if policy.job != job:
        raise ValueError(f"the session is contained for the job {policy.job!r}, not {job!r}")
    if not os.path.isdir(policy.clone):
        raise ValueError(f"the job's clone {policy.clone} does not exist")
    if os.path.realpath(policy.clone) != os.path.join(os.path.realpath(policy.work_root), policy.job, "work"):
        raise ValueError(f"the job's clone {policy.clone} is a link to another place")
    git = os.path.join(policy.clone, ".git")
    if os.path.islink(git) or not os.path.isdir(git):  # the sandbox follows it, and a command may have written it
        raise ValueError(f"{git} is not a real directory (it is missing, a file or a link)")
    return policy


async def run(live: Any, check: Precheck, configured_root: str, cycle_timeout_s: float | None) -> RunResult | None:
    """None: there is work. Else the cycle's result: standby, or failed with what went wrong."""
    from k3code.reliability import sandbox
    from k3code.tools import tool_bash

    def failed(why: str) -> RunResult:
        return RunResult(status="failed", error=f"precheck {why}", failure_kind="other", session_id=live.session_id)

    try:
        policy = _containment(live, check.job, configured_root)
        if not live.perms.loaded:
            live.perms.reload()  # the user's own hardline entries
        extra = [*live.perms.hardline_extra, *policy.hardline_overlay()]
        if rule := hardline.check(check.command, extra, cwd=policy.clone):
            return failed(f"refused: denied by hardline rule {rule}")
        if why := policy.refusal("bash", {"command": check.command}, policy.clone):
            return failed(f"refused: {why}")
        argv = await asyncio.to_thread(sandbox.contained_prefix, policy)  # may spawn bwrap to probe it
    except (ValueError, sandbox.SandboxRefused) as e:
        return failed(f"refused: {e}")
    limit = min(TIMEOUT_S, cycle_timeout_s or TIMEOUT_S)
    call = {"command": check.command, "timeout": limit}
    res = await tool_bash(call, cwd=Path(policy.clone), sandbox=argv, session_id=live.session_id)
    code = res.get("exit_code")
    if res.get("error"):
        return failed(f"timed out after {limit:g} s" if code == -1 else f"failed: {res['error']}")
    if code == 0:
        return None
    if code == NOTHING_TO_DO:
        return RunResult(status=STANDBY, session_id=live.session_id)
    output = " ".join(f"{res.get('stdout') or ''} {res.get('stderr') or ''}".split())[-OUTPUT_CHARS:]
    return failed(f"exited with {code}" + (f": {output}" if output else ""))
