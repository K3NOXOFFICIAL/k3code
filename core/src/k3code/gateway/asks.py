"""Bounded per-session ring of permission asks: what was asked, how it was answered.

Arguments are stored redacted (``k3code.redact``) and size-capped, so the ring is safe to send to the TUI.
"""

from __future__ import annotations

import itertools
import json
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal

from k3code.redact import redact

#: Longest kept string inside the arguments; the rest is replaced by a marker.
ARG_STR_CAP = 2000
#: Longest kept arguments as JSON; larger arguments are stored as a truncated JSON preview.
ARGS_JSON_CAP = 8000

AskStatus = Literal["pending", "allowed", "denied"]
AskChoice = Literal["ask", "deny", "once", "session", "always", "auto", "hook"]


@dataclass(frozen=True)
class AskRecord:
    rid: str
    tool: str
    arguments: Any
    command: str | None
    pattern: str
    rules: dict[str, Any]
    decision_message: str
    status: AskStatus
    choice: AskChoice
    reason: str | None
    ts: float


def _cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}… [{len(text) - limit} more chars]"


def _cap_strings(obj: Any) -> Any:
    if isinstance(obj, str):
        return _cap(obj, ARG_STR_CAP)
    if isinstance(obj, dict):
        return {k: _cap_strings(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_cap_strings(v) for v in obj]
    return obj


def safe_arguments(arguments: Any) -> Any:
    """Redacted, per-string capped copy of ``arguments``; over ``ARGS_JSON_CAP`` as JSON it becomes a preview."""
    capped = _cap_strings(redact(arguments))
    text = json.dumps(capped, ensure_ascii=False, default=str)
    if len(text) <= ARGS_JSON_CAP:
        return capped
    return {"truncated": True, "preview": _cap(text, ARGS_JSON_CAP)}


class AskRing:
    """The last ``maxlen`` asks of one session; the oldest is dropped when full."""

    def __init__(self, maxlen: int = 50, clock: Callable[[], float] = time.time) -> None:
        self._maxlen = maxlen
        self._clock = clock
        self._ids = itertools.count(1)
        self._records: OrderedDict[str, AskRecord] = OrderedDict()

    def add(
        self,
        tool: str,
        arguments: Any,
        *,
        command: str | None = None,
        pattern: str = "",
        rules: dict[str, Any] | None = None,
        decision_message: str = "",
        choice: AskChoice = "ask",
    ) -> AskRecord:
        rec = AskRecord(
            rid=f"ask-{next(self._ids)}",  # never reused, so a late resolve cannot hit a newer ask
            tool=tool,
            arguments=safe_arguments(arguments),
            command=command,
            pattern=pattern,
            rules=dict(rules or {}),
            decision_message=decision_message,
            status="pending",
            choice=choice,
            reason=None,
            ts=self._clock(),
        )
        self._records[rec.rid] = rec
        while len(self._records) > self._maxlen:
            self._records.popitem(last=False)
        return rec

    def resolve(self, rid: str, *, status: AskStatus, choice: AskChoice, reason: str | None = None) -> AskRecord:
        """Record the answer to ask ``rid``; ``KeyError`` when it is unknown or already dropped."""
        rec = replace(self._records[rid], status=status, choice=choice, reason=reason)
        self._records[rid] = rec
        return rec

    def get(self, rid: str) -> AskRecord | None:
        return self._records.get(rid)

    def recent(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Newest first, as JSON-ready dicts with the ``AskRecord`` field names."""
        newest = list(reversed(self._records.values()))
        return [asdict(r) for r in (newest if limit is None else newest[:limit])]

    def clear(self) -> None:
        self._records.clear()
