"""Plan steps -> independent units -> packed subtasks for a fan-out.

Pure functions, no I/O and no model call: the inputs are the plan text (its Steps, the optional ``(parallel)`` marks
the planners are asked for) and how many subtasks the fan-out may run. A unit is what one worker gets: steps that
must run in order, or that touch the same file and would conflict at merge time, stay together.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from k3code.autonomy.plan_first import parse_plan

_ITEM_RE = re.compile(r"^(?P<indent>[ \t]*)(?:\d+[.)]|[-*])[ \t]+(?P<text>.+?)[ \t]*$", re.M)
_PARALLEL_RE = re.compile(r"\(\s*parallel\s*\)", re.I)
_DEP_RE = re.compile(r"\b(?:after|depends?\s+on|requires?|following|once)\s+(?:the\s+)?steps?\s+(\d+)", re.I)
_PATH_RE = re.compile(
    r"(?<![\w/.-])(?:[\w.-]+/)+[\w.-]+(?![\w/-])"
    r"|\b[\w-]+\.(?:py|pyi|ts|tsx|js|jsx|mjs|go|rs|md|ya?ml|json|toml|sh|c|h|cpp|java|rb|css|html|sql)\b"
)


@dataclass(frozen=True)
class Step:
    """One top-level step of a plan."""

    title: str
    parallel: bool = False
    #: path-like tokens the step names (lower-cased)
    paths: frozenset[str] = frozenset()
    #: 1-based numbers of the steps this one says it waits for
    deps: tuple[int, ...] = ()


def top_level_steps(plan: str) -> list[Step]:
    """The plan's top-level Steps: numbered or bulleted items at the outermost indent only (a sub-bullet is detail of
    its step, not a step of its own). ``(parallel)`` is removed from the title and kept as a flag."""
    steps_text = parse_plan(plan).get("Steps", "")
    items = [(len(m.group("indent").expandtabs(4)), m.group("text")) for m in _ITEM_RE.finditer(steps_text)]
    if not items:
        return []
    top = min(indent for indent, _ in items)
    out: list[Step] = []
    for indent, text in items:
        if indent != top:
            continue
        title = " ".join(_PARALLEL_RE.sub("", text).split())
        out.append(
            Step(
                title=title,
                parallel=bool(_PARALLEL_RE.search(text)),
                paths=frozenset(p.lower().strip("./") for p in _PATH_RE.findall(text)),
                deps=tuple(int(n) for n in _DEP_RE.findall(text)),
            )
        )
    return out


def group_steps(steps: list[Step]) -> list[list[Step]]:
    """The steps as independent units, in plan order: what must run one after another stays together.

    A step that says it waits for another joins it. When the planner marked some steps ``(parallel)`` they are
    separate units and the unmarked ones form ONE sequential unit; with no marks, steps that name the same file or
    directory join (they would conflict at merge time) and the others stay separate."""
    n = len(steps)
    root = list(range(n))

    def find(i: int) -> int:
        while root[i] != i:
            root[i] = root[root[i]]
            i = root[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            root[max(ra, rb)] = min(ra, rb)

    for i, step in enumerate(steps):
        for dep in step.deps:
            if 1 <= dep <= n and dep - 1 != i:
                union(i, dep - 1)
    if any(s.parallel for s in steps):
        chain = [i for i, s in enumerate(steps) if not s.parallel]
        for a, b in zip(chain, chain[1:], strict=False):
            union(a, b)
    else:
        owner: dict[str, int] = {}
        for i, step in enumerate(steps):
            for path in step.paths:
                if path in owner:
                    union(i, owner[path])
                else:
                    owner[path] = i
    groups: dict[int, list[Step]] = {}
    for i, step in enumerate(steps):
        groups.setdefault(find(i), []).append(step)
    return list(groups.values())


def unit_text(unit: list[Step]) -> str:
    """One unit as the subtask a worker is given."""
    return unit[0].title if len(unit) == 1 else "; then ".join(s.title for s in unit) + " (in this order)"


def pack(units: list[str], n: int) -> list[str]:
    """``units`` as at most ``n`` subtasks: contiguous chunks joined in order, so no unit is dropped."""
    if n <= 0:
        return []
    if len(units) <= n:
        return list(units)
    size, extra = divmod(len(units), n)
    out: list[str] = []
    at = 0
    for i in range(n):
        take = size + (1 if i < extra else 0)
        chunk = units[at : at + take]
        at += take
        out.append(chunk[0] if len(chunk) == 1 else "; then ".join(chunk) + " (in this order)")
    return out
