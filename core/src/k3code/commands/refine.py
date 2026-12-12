"""/refine: drive the optional external ``gear`` CLI (rsi-gear, github.com/rsi-gear/gear) on a dedicated branch.

gear is untrusted third-party code and is NOT bundled: k3code only looks for it on PATH, never installs it and never
follows install instructions it prints. The install steps below are shown as text for the user to review and run."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

from k3code import redact
from k3code.commands import CommandDef
from k3code.commands._util import reply, split_args

USAGE = (
    "/refine [status]: is the optional `gear` CLI (rsi-gear) installed, and which version\n"
    "/refine run [--branch NAME] [--dry-run] [--yes] [--timeout S] [--env NAME]... -- <gear refine args...>\n"
    "/refine report [branch]: the log tail and diff stat of a finished run\n"
    "gear is optional and not bundled. A run only ever works on a new branch in its own worktree."
)

VERSION_TIMEOUT = 10
GEAR = "gear"
INSTALL_TEXT = (
    "gear (rsi-gear) is not installed. It is optional and k3code never installs it. To install it yourself:\n"
    "  npm install -g rsi-gear\n"
    "Review it first: https://github.com/rsi-gear/gear (third-party code; it needs Node >=22.19).\n"
    "Then /refine status shows it."
)
VERSION_LINE_MAX = 200


def gear_version(path: str, timeout: float) -> str:
    """``gear --version`` as one line: an arg list, no shell, never raises."""
    try:
        done = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"version check timed out after {timeout:g} s"
    except Exception as e:  # noqa: BLE001 - a broken gear must not break the command
        return f"version check failed: {type(e).__name__}"
    lines = (done.stdout or done.stderr or "").strip().splitlines()
    line = redact.scrub_text(lines[0])[:VERSION_LINE_MAX] if lines else ""
    return line or f"version check printed nothing (exit {done.returncode})"


class RefineCommand(CommandDef):
    def __init__(
        self,
        *,
        which: Callable[[str], str | None] = shutil.which,
        version_timeout: float = VERSION_TIMEOUT,
    ) -> None:
        super().__init__(name="refine", help=USAGE)
        self._which = which
        self._version_timeout = version_timeout

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._handle, ctx, session_id, split_args(arg))

    def _handle(self, ctx: Any, session_id: str | None, args: list[str]) -> dict[str, Any]:
        sub = args[0] if args else "status"
        if sub == "status":
            return reply(self._status())
        return reply(f"Unknown /refine subcommand {sub!r}.\n{USAGE}")

    def _status(self) -> str:
        path = self._which(GEAR)
        if not path:
            return "gear: not found on PATH.\n" + INSTALL_TEXT
        return f"gear: {path}\nversion: {gear_version(path, self._version_timeout)}"
