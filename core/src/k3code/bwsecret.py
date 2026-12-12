"""Runtime secret refs: an MCP server names ``env:NAME`` or ``bw:ITEM`` instead of holding a token.

``resolve_secret`` reads ``env:NAME`` from the environment and ``bw:ITEM`` from the Bitwarden CLI
(``bw get password ITEM --nointeraction``, argument list, no shell; ``BW_SESSION`` reaches ``bw`` through the child's
environment, never argv). It returns None and never raises when ``bw`` is missing, locked, the item is missing or the
call times out. Values come back as :class:`SecretValue`, whose ``str``/``repr``/format show ``<secret>``; nothing
here logs, stores or puts a value or ``bw`` output into an exception. Bitwarden hits are cached in this process only.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Mapping
from typing import Any

BW_TIMEOUT_S = 10.0
_MASK = "<secret>"
_REF_RE = re.compile(r"(env|bw):([A-Za-z0-9_.\- ]{1,128})")
_cache: dict[str, SecretValue] = {}


class SecretValue(str):
    """A secret string that prints as ``<secret>``; ``reveal()`` (or ``==``, env use) gives the real value."""

    __slots__ = ()

    def __repr__(self) -> str:
        return _MASK

    def __str__(self) -> str:
        return _MASK

    def __format__(self, spec: str) -> str:
        return _MASK

    def reveal(self) -> str:
        return self[:]


def _parse(ref: str) -> tuple[str, str]:
    m = _REF_RE.fullmatch(ref) if isinstance(ref, str) else None
    # an ITEM starting with "-" would reach bw's argv as an option (e.g. bw:--session)
    if m is None or m.group(2).startswith("-"):
        raise ValueError("invalid secret ref; expected env:NAME or bw:ITEM") from None
    return m.group(1), m.group(2)


def describe(ref: str) -> str:
    """A safe label for logs and UI: the ref itself (``env:NAME`` / ``bw:ITEM``), never its value."""
    scheme, name = _parse(ref)
    return f"{scheme}:{name}"


def clear_cache() -> None:
    _cache.clear()


def cached_values() -> list[str]:
    """The Bitwarden values resolved so far in this process, revealed: for redaction (k3code.debugdump) only."""
    return [v.reveal() for v in _cache.values()]


def _run(argv: list[str], *, env: dict[str, str], timeout: float) -> Any:
    return subprocess.run(
        argv, env=env, capture_output=True, text=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL
    )


def resolve_secret(
    ref: str, *, environ: Mapping[str, str] | None = None, runner: Callable[..., Any] | None = None
) -> SecretValue | None:
    """The value ``ref`` names, or None when it cannot be had. Raises ValueError only for a malformed ref."""
    scheme, name = _parse(ref)
    env = dict(os.environ if environ is None else environ)
    if scheme == "env":
        value = env.get(name)
        return SecretValue(value) if value else None
    if ref in _cache:
        return _cache[ref]
    argv = ["bw", "get", "password", name, "--nointeraction"]
    try:
        proc = (runner or _run)(argv, env=env, timeout=BW_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None  # bw missing, timed out or undecodable output: the exception may carry the output, so drop it
    out = proc.stdout if proc.returncode == 0 else None
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    value = out.rstrip("\r\n") if out else ""
    if not value:
        return None  # locked, item missing or no password
    _cache[ref] = SecretValue(value)
    return _cache[ref]
