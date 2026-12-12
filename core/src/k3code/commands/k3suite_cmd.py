"""/hist [query] and /clip [query]: recent shell commands and clipboard entries from k3suite, masked."""

from __future__ import annotations

import asyncio
import os
import shutil
from typing import Any

from k3code.commands import CommandDef
from k3code.commands._util import reply
from k3code.redact import scrub_text
from k3code.reliability.sandbox import child_env

TIMEOUT_SECONDS = 10
#: k3suite's own locations; child_env() drops everything outside its allowlist, so these are passed on by name
PASS_THROUGH = ("K3SUITE_DATA", "K3SUITE_CONFIG")


def format_lines(kind: str, raw: str) -> list[str]:
    """k3suite output, one masked entry per non-blank line. A clip entry is pasted text, so any bare token-like run
    is hidden too (``opaque``); a history line keeps git SHAs, which that would hide."""
    return [scrub_text(line, opaque=kind == "clip") for line in raw.splitlines() if line.strip()]


async def _k3suite_list(binary: str, kind: str, limit: int, query: str) -> tuple[int, str, str]:
    """Run ``k3suite list <kind>`` only: no other subcommand (the vault) is reachable from here."""
    argv = [binary, "list", kind, "-n", str(limit)] + (["--", query] if query else [])
    extra = {name: os.environ[name] for name in PASS_THROUGH if name in os.environ}
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env(extra),  # no provider keys, no daemon socket
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT_SECONDS)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "", f"timed out after {TIMEOUT_SECONDS}s"
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace").strip()


class _K3suiteListCommand(CommandDef):
    headless = True
    needs_server = False
    kind = ""
    limit = 0
    what = ""

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        binary = shutil.which("k3suite")
        if binary is None:
            return reply(f"/{self.name} needs k3suite, and it is not on PATH.")
        query = arg.strip()
        rc, out, err = await _k3suite_list(binary, self.kind, self.limit, query)
        if rc != 0:
            detail = "\n".join(format_lines(self.kind, err)) or f"exit {rc}"
            return reply(f"k3suite list {self.kind} failed: {detail}")
        lines = format_lines(self.kind, out)
        if not lines:
            return reply(f"No {self.what} found" + (f" for {scrub_text(query)!r}." if query else "."))
        return reply("\n".join(lines), entries=lines)


class HistCommand(_K3suiteListCommand):
    kind = "cmd"
    limit = 20
    what = "shell history"

    def __init__(self) -> None:
        super().__init__(name="hist", help="Recent shell commands from k3suite (masked): /hist [query]")


class ClipCommand(_K3suiteListCommand):
    kind = "clip"
    limit = 10
    what = "clipboard entries"

    def __init__(self) -> None:
        super().__init__(name="clip", help="Recent clipboard entries from k3suite (masked): /clip [query]")
