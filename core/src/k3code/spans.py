"""Opt-in span tracing for the harness's own latency work (``K3CODE_SPAN_LOG=<path>``).

Off by default, and when off a call site costs one boolean check: the trace
exists to attribute a turn's milliseconds (Enter -> request -> first byte ->
first token -> tools -> next request), not to run in production. When the
variable names a file, every span is one JSON line with a wall-clock ``ts``, a
``mono`` timestamp (deltas are exact across the process) and the span's own
fields. A write that fails switches tracing off instead of breaking the turn.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

SPAN_ENV = "K3CODE_SPAN_LOG"

_lock = threading.Lock()
_path: str | None = None
_resolved = False
_broken = False


def _target() -> str | None:
    global _path, _resolved
    if not _resolved:
        _path = os.environ.get(SPAN_ENV, "").strip() or None
        _resolved = True
    return _path


def enabled() -> bool:
    """Whether spans are being written (the variable is set and the file is writable so far)."""
    return not _broken and _target() is not None


def configure(path: str | None) -> None:
    """Point tracing at ``path`` (None: off), whatever the environment says.

    Setup and tests only: it is not synchronised with a running :func:`mark`."""
    global _path, _resolved, _broken
    _path, _resolved, _broken = path, True, False


def reset() -> None:
    """Forget the configured path and the disabled flag: the next call reads the environment again.

    Setup and tests only: it is not synchronised with a running :func:`mark`."""
    global _path, _resolved, _broken
    _path, _resolved, _broken = None, False, False


def mark(span: str, **fields: Any) -> None:
    """Append one span line. A cheap no-op when off; never raises."""
    global _broken
    if _broken:
        return
    path = _target()
    if path is None:
        return
    record = {"ts": round(time.time(), 6), "mono": round(time.monotonic(), 6), "span": span, **fields}
    try:
        line = (json.dumps(record, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        with _lock:
            # O_NOFOLLOW: a path reused from a shell redirect must not send the log elsewhere through a link;
            # fchmod: the mode argument applies only when the file is created, not to one that already exists.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
                view = memoryview(line)
                while view:  # os.write may write less than asked
                    view = view[os.write(fd, view) :]
            finally:
                os.close(fd)
    except Exception:  # noqa: BLE001 - tracing must never break a turn
        _broken = True
