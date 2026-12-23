"""/hist [query] and /clip [query]: recent shell commands and clipboard entries from k3suite, masked."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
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


#: ``k3suite list`` kinds k3code may read; the vault is not one of them
LIST_KINDS = ("cmd", "clip", "pin")


def _allowed(args: list[str]) -> bool:
    """The only k3suite argv shapes k3code runs: ``list cmd|clip|pin -n N [-- query]`` and
    ``suggest --limit N --json [--cwd /abs/dir]``. Everything else (the vault above all) is refused before a child
    exists."""
    match args:
        case ["list", kind, "-n", n, *rest] if kind in LIST_KINDS and n.isdigit():
            return rest == [] or (len(rest) == 2 and rest[0] == "--")
        case ["suggest", "--limit", n, "--json", *rest] if n.isdigit():
            return rest == [] or (len(rest) == 2 and rest[0] == "--cwd" and rest[1].startswith("/"))
    return False


async def _k3suite_run(binary: str, args: list[str]) -> tuple[int, str, str]:
    """Run ``k3suite <args>`` if ``_allowed`` lets it; a refused argv is an error result, never a child."""
    if not _allowed(args):
        return -1, "", f"k3suite {' '.join(args[:2])} is not allowed"
    extra = {name: os.environ[name] for name in PASS_THROUGH if name in os.environ}
    proc = await asyncio.create_subprocess_exec(
        binary,
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env(extra),  # no provider keys, no daemon socket
        start_new_session=True,  # own process group, so a timeout can kill k3suite's children too
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT_SECONDS)
    except TimeoutError:
        # kill the whole group: a surviving child keeps the pipes open and wait() would block past TIMEOUT_SECONDS
        with contextlib.suppress(ProcessLookupError):  # it may have exited while a child held the pipes open
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return -1, "", f"timed out after {TIMEOUT_SECONDS}s"
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace").strip()


async def _k3suite_list(binary: str, kind: str, limit: int, query: str) -> tuple[int, str, str]:
    """Run ``k3suite list <kind>`` only."""
    return await _k3suite_run(binary, ["list", kind, "-n", str(limit)] + (["--", query] if query else []))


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


#: ``complete.suggest`` limit when the client sends none, and the most it may ask for
SUGGEST_DEFAULT = 8
SUGGEST_MAX = 20
#: a pin line starts with k3suite's local time, like ``list cmd|clip``
_PIN_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?\s+")


def clamp_limit(value: Any) -> int:
    """The client's ``limit``: an int clamped to 1..SUGGEST_MAX, else SUGGEST_DEFAULT."""
    if isinstance(value, bool) or not isinstance(value, int):
        return SUGGEST_DEFAULT
    return max(1, min(SUGGEST_MAX, value))


def parse_suggest(raw: str) -> list[tuple[str, str]]:
    """``(text, why)`` from ``k3suite suggest --json``, an array of ``{cmd, why, score}`` in k3suite's rank order.
    Output that is not such an array is no items; an entry without a ``cmd`` string is skipped."""
    try:
        rows = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(rows, list):
        return []
    items: list[tuple[str, str]] = []
    for row in rows:
        text = row.get("cmd") if isinstance(row, dict) else None
        if isinstance(text, str) and text.strip():
            why = row.get("why")
            items.append((text.strip(), why.strip() if isinstance(why, str) else ""))
    return items


def parse_pins(raw: str) -> list[str]:
    """Pin texts from ``k3suite list pin`` lines ``<local time> <text>``; a line without the time is all text."""
    return [_PIN_TIME.sub("", line.strip(), count=1) for line in raw.splitlines() if line.strip()]


def _clean(text: str) -> bool:
    """Shown only if scrubbing changes nothing: a suggestion is inserted as typed, so a masked one is useless."""
    return scrub_text(text) == text


def _matches(text: str, query: str) -> bool:
    return not query or query.lower() in text.lower()


async def suggest_items(cwd: str, limit: int, query: str) -> list[dict[str, str]]:
    """``complete.suggest`` items: pins, then ``k3suite suggest`` rows; with a query, prefix matches come first.
    Any failure (no k3suite, an old one, a timeout) leaves that source empty."""
    binary = shutil.which("k3suite")
    if binary is None:
        return []
    fetch = SUGGEST_MAX if query else limit
    pin_args = ["list", "pin", "-n", str(fetch)] + (["--", query] if query else [])
    suggest_args = ["suggest", "--limit", str(fetch), "--json", "--cwd", os.path.abspath(cwd)]
    (pin_rc, pin_out, _), (sug_rc, sug_out, _) = await asyncio.gather(
        _k3suite_run(binary, pin_args), _k3suite_run(binary, suggest_args)
    )
    rows = [(text, "pinned", "pin") for text in (parse_pins(pin_out) if pin_rc == 0 else [])]
    rows += [(text, why, "suggest") for text, why in (parse_suggest(sug_out) if sug_rc == 0 else [])]
    seen: set[str] = set()
    items: list[dict[str, str]] = []
    for text, why, kind in rows:
        if text in seen or not _clean(text) or not _matches(text, query):
            continue
        seen.add(text)
        items.append({"text": text, "why": scrub_text(why), "kind": kind})
    if query:
        items.sort(key=lambda item: not item["text"].lower().startswith(query.lower()))
    return items[:limit]
