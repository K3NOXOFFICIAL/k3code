"""Per-job permissions for unattended runs: a mode (auto / accept-edits / yolo) plus session-scope allow/deny rules.

Hardline regexes and path rules are enforced by the engine ahead of every mode and rule, so neither a broad allow rule
nor yolo reaches past them. An unattended ask (nobody to answer it) is a deny; the allowlist is what turns an ask into
an allow in accept-edits. Auto and yolo already convert every ask to an allow, so ``allow_rules`` are accepted there
but are no-ops: in auto only ``deny_rules`` restrict (``--mode auto --deny RULE``). Deny rules are valid in every mode
and win over an allow rule for the same command.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from k3code.permissions.containment import JobContainment
from k3code.permissions.engine import PermissionMode
from k3code.permissions.rules import Rule, expand

#: Modes an unattended job may ask for; yolo additionally needs ``yolo_ok``.
UNATTENDED_MODES = (PermissionMode.AUTO, PermissionMode.ACCEPT_EDITS, PermissionMode.YOLO)
#: Modes a guarded job (one with a containment policy) may run in: never yolo.
GUARDED_MODES = (PermissionMode.AUTO, PermissionMode.ACCEPT_EDITS)

#: Printed when a yolo job or schedule is created.
YOLO_WARNING = (
    "YOLO: this job runs without permission prompts; hardline rules, secret and protected-path guards and the "
    "background sandbox still apply"
)

_PAREN_RULE = re.compile(r"^(?P<tool>[A-Za-z_][\w.-]*)\((?P<pattern>.*)\)$", re.DOTALL)


@dataclass(frozen=True)
class AskRecord:
    """One permission ask of an unattended run and how it was answered."""

    tool: str
    pattern: str
    denied: bool


def parse_rule(text: str, action: Literal["allow", "deny"]) -> Rule:
    """``Bash(git status *)`` or ``bash git status *`` (the ``/permissions allow|deny <tool> <pattern>`` grammar)."""
    raw = text.strip()
    if m := _PAREN_RULE.match(raw):
        tool, pattern = m["tool"], m["pattern"].strip()
    else:
        tool, _, pattern = raw.partition(" ")
        pattern = pattern.strip()
    if not tool or not pattern:
        raise ValueError(f"invalid {action} rule {text!r}: expected Tool(pattern) or '<tool> <pattern>'")
    return Rule(tool=tool.lower(), pattern=expand(pattern), action=action)


def parse_allow_rule(text: str) -> Rule:
    return parse_rule(text, "allow")


def resolve_unattended(
    permission_mode: str | PermissionMode | None,
    allow_rules: Sequence[str] | None,
    yolo_ok: bool,
    deny_rules: Sequence[str] | None = None,
    *,
    containment: JobContainment | None = None,
) -> tuple[PermissionMode | None, list[Rule]]:
    """Validate a job's permission request before anything is created or changed; ValueError names what is wrong.

    Returns the mode (None: leave the session's mode alone) and the rules to add (deny rules first).

    ``containment``: the job is a guarded one (permissions.containment). It runs in auto unless it asks for
    accept-edits, never in yolo, whatever ``yolo_ok`` says; apply the policy with :func:`apply_containment`.
    """
    denies = [parse_rule(r, "deny") for r in deny_rules or ()]
    allows = [parse_rule(r, "allow") for r in allow_rules or ()]
    if containment is not None:
        try:
            mode = PermissionMode(permission_mode or PermissionMode.AUTO)
        except ValueError:
            raise ValueError(f"unknown permission mode {permission_mode!r}") from None
        if mode not in GUARDED_MODES:
            raise ValueError(f"a guarded job runs in auto or accept-edits, not {mode.value!r}")
        return mode, denies + allows
    if permission_mode is None:
        if allows:
            raise ValueError("allow_rules need a permission_mode (auto, accept-edits or yolo)")
        return None, denies
    try:
        mode = PermissionMode(permission_mode)
    except ValueError:
        raise ValueError(f"unknown permission mode {permission_mode!r}") from None
    if mode not in UNATTENDED_MODES:
        raise ValueError(f"permission mode {mode.value!r} is not allowed unattended (auto, accept-edits, yolo)")
    if mode == PermissionMode.YOLO and not yolo_ok:
        raise ValueError("permission mode yolo needs an explicit yolo_ok=True")
    return mode, denies + allows


def mode_badge(mode: str | None) -> str:
    """A permission mode as lists show it: yolo as a YOLO badge nobody can miss, nothing as auto."""
    return "[YOLO]" if mode == "yolo" else mode or "auto"


def apply_unattended(live: Any, mode: PermissionMode | None, rules: Sequence[Rule]) -> None:
    """Set the session's mode and add the rules at session scope (this session only; nothing is persisted)."""
    if mode is not None and live.perms.mode != mode:
        live.set_mode(mode)
    have = {(r.tool, r.pattern, r.action) for r in live.perms.session_rules}
    live.perms.session_rules.extend(r for r in rules if (r.tool, r.pattern, r.action) not in have)


def apply_containment(live: Any, containment: JobContainment) -> None:
    """Hold the session to a guarded job's containment from now on and store it with the session, so a restart or a
    resume rebuilds it (gateway LiveSession). A session keeps the first policy it got: ValueError for another one."""
    current = live.perms.containment
    if current is not None and current != containment:
        raise ValueError("this session already has another job containment")
    if live.perms.mode == PermissionMode.YOLO:
        raise ValueError("a guarded job never runs in yolo")
    live.perms.containment = containment
    live.perms.reload()  # the overlay joins hardline_extra now, not at the next turn
    live.stored.meta["containment"] = containment.to_dict()
    live.server.store.save(live.stored)


def denial_streak(asks: Sequence[AskRecord]) -> int:
    """How many of the most recent asks in a row were denied (0 when the latest was answered or none was recorded).

    Takes the ask records directly: this base has no ``LiveSession.asks`` ring yet.
    """
    streak = 0
    for ask in reversed(asks):
        if not ask.denied:
            break
        streak += 1
    return streak
