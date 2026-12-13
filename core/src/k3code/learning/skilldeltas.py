"""Skill delta edits: change one entry of a user or project skill by its stable ID, never rewrite the whole SKILL.md.

A skill body is ``## Section`` headings with one-line entries ``- [#<8 hex>] text``. A :class:`Delta` adds, replaces
or removes one entry. It lands only after the injected :class:`~k3code.learning.critic.Gate` (schema, lint, critic,
replay) has passed on the resulting skill, and every applied delta is appended to ``<root>/.deltas.jsonl`` with the
text before and after, so :func:`revert` can undo it by its delta ID. A skill bundled with k3code is never edited.
Entries are one line each; ``## `` lines inside a code fence are not told apart from headings.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import itertools
import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from k3code import skills
from k3code.learning.critic import Candidate, Gate
from k3code.learning.curator import skill_body
from k3code.paths import private_file

OPS = ("add", "replace", "remove")
LOG_NAME = ".deltas.jsonl"
ENTRY = re.compile(r"^- \[#([0-9a-f]{8})\] (.*)$")
HEADING = re.compile(r"^## +(.+?)\s*$")


@dataclasses.dataclass(frozen=True)
class Delta:
    """One edit: ``add`` needs ``section`` and ``text``; ``replace`` needs ``entry_id`` and ``text``; ``remove`` needs
    ``entry_id``."""

    op: str
    section: str = ""
    entry_id: str = ""
    text: str = ""


@dataclasses.dataclass(frozen=True)
class Entry:
    entry_id: str
    text: str
    section: str
    line: int


@dataclasses.dataclass(frozen=True)
class Outcome:
    applied: bool
    #: ``accepted`` / ``reverted``, or where it stopped: target, delta, schema, lint, critic, replay, gate, conflict,
    #: unknown, reverted
    stage: str
    reason: str = ""
    delta_id: str = ""
    entry_id: str = ""


def parse_entries(text: str) -> list[Entry]:
    out, section = [], ""
    for i, line in enumerate(text.split("\n")):
        if m := HEADING.match(line):
            section = m.group(1)
        elif m := ENTRY.match(line):
            out.append(Entry(m.group(1), m.group(2), section, i))
    return out


def _fresh_id(seed: str, used: set[str]) -> str:
    for n in itertools.count():
        h = hashlib.sha1(f"{seed}\0{n}".encode()).hexdigest()[:8]
        if h not in used:
            return h
    raise AssertionError  # unreachable: count() never ends


def assign_ids(text: str, skill: str) -> str:
    """``text`` with an ID on every plain ``- `` bullet under a ``## `` heading; entries that have one are kept."""
    used = {e.entry_id for e in parse_entries(text)}
    out, section = [], ""
    for line in text.split("\n"):
        if m := HEADING.match(line):
            section = m.group(1)
        elif section and line.startswith("- ") and not ENTRY.match(line):
            eid = _fresh_id(f"{skill}\0{section}\0{line}", used)
            used.add(eid)
            line = f"- [#{eid}] {line[2:].strip()}"
        out.append(line)
    return "\n".join(out)


def parse_deltas(reply: str) -> list[Delta]:
    """The deltas in a model reply (``{"deltas": [{"op", "section", "id", "text"}]}``); malformed items are dropped."""
    m = re.search(r"\{.*\}", reply or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except ValueError:
        return []
    items = data.get("deltas") if isinstance(data, dict) else None
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or it.get("op") not in OPS:
            continue
        fields = {k: it.get(k, "") for k in ("section", "id", "text")}
        if all(isinstance(v, str) for v in fields.values()):
            out.append(Delta(it["op"], fields["section"].strip(), fields["id"].strip(), fields["text"].strip()))
    return out


# ---- the log -------------------------------------------------------------------------------------------------------


def history(root: Path) -> list[dict[str, Any]]:
    try:
        lines = (root / LOG_NAME).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        with contextlib.suppress(ValueError):
            rec = json.loads(ln)
            if isinstance(rec, dict):
                out.append(rec)
    return out


def _log(root: Path, rec: dict[str, Any]) -> None:
    with private_file(root / LOG_NAME).open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


# ---- editing the text ----------------------------------------------------------------------------------------------


def _target(root: Path, skill: str) -> Path | None:
    """``root/<skill>/SKILL.md`` when it is an editable skill: directly in ``root``, a real directory, and not under
    the skills bundled with k3code."""
    if not skill or skill.startswith((".", "_")) or "/" in skill or "\\" in skill:
        return None
    base, bundled = root.resolve(), skills.BUNDLED_SKILLS.resolve()
    if base == bundled or bundled in base.parents:
        return None
    d = root / skill
    md = d / "SKILL.md"
    if d.is_symlink() or md.is_symlink() or not md.is_file() or d.resolve().parent != base:
        return None
    return md


def _section_span(lines: list[str], section: str) -> tuple[int, int] | None:
    """(heading index, end index) of ``## section``; the end is the next heading or the end of the file."""
    start = next((i for i, ln in enumerate(lines) if (m := HEADING.match(ln)) and m.group(1) == section), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if HEADING.match(lines[i])), len(lines))
    return start, end


def _insert(lines: list[str], section: str, line: str, after_id: str = "") -> list[str]:
    """``lines`` with ``line`` in ``section`` after entry ``after_id``, else at the section's end (a missing section
    is created at the end of the file)."""
    span = _section_span(lines, section)
    if span is None:
        body = list(lines)
        while body and not body[-1].strip():
            body.pop()
        return [*body, "", f"## {section}", line, ""]
    start, end = span
    at = start + 1
    for i in range(start + 1, end):
        if after_id and (m := ENTRY.match(lines[i])) and m.group(1) == after_id:
            at = i + 1
            break
        if not after_id and lines[i].strip():
            at = i + 1
    return [*lines[:at], line, *lines[at:]]


def _previous_id(entries: list[Entry], target: Entry) -> str:
    same = [e for e in entries if e.section == target.section and e.line < target.line]
    return same[-1].entry_id if same else ""


def _check(delta: Delta, entries: list[Entry]) -> str:
    if delta.op not in OPS:
        return f"unknown op {delta.op!r}"
    found = next((e for e in entries if e.entry_id == delta.entry_id), None)
    if delta.op == "add":
        if not delta.section.strip() or "\n" in delta.section:
            return "an add needs a one-line section"
    elif found is None:
        return f"no entry with id {delta.entry_id!r}"
    if delta.op != "remove" and (not delta.text.strip() or "\n" in delta.text):
        return "the entry text must be one non-empty line"
    if delta.op == "replace" and found is not None and found.text == delta.text.strip():
        return "the replacement is the same as the entry"
    return ""


def _edit(text: str, delta: Delta, new_id: str) -> tuple[str, dict[str, Any]]:
    """The text after ``delta`` (already checked) and what the log needs to undo it."""
    lines, entries = text.split("\n"), parse_entries(text)
    body = delta.text.strip()
    if delta.op == "add":
        created = _section_span(lines, delta.section) is None
        new = _insert(lines, delta.section, f"- [#{new_id}] {body}")
        info = {"entry": new_id, "section": delta.section, "before": None, "after": body, "created_section": created}
        return "\n".join(new), info
    e = next(x for x in entries if x.entry_id == delta.entry_id)
    info = {
        "entry": e.entry_id,
        "section": e.section,
        "before": e.text,
        "after": None,
        "after_id": _previous_id(entries, e),
    }
    if delta.op == "replace":
        info["after"] = body
        return "\n".join([*lines[: e.line], f"- [#{e.entry_id}] {body}", *lines[e.line + 1 :]]), info
    return "\n".join([*lines[: e.line], *lines[e.line + 1 :]]), info


def _undo(text: str, rec: dict[str, Any]) -> tuple[str, str]:
    """(restored text, "") or ("", why not): the entry must still be as the delta left it."""
    lines, entries = text.split("\n"), parse_entries(text)
    cur = next((e for e in entries if e.entry_id == rec["entry"]), None)
    if rec["op"] == "remove":
        if cur is not None:
            return "", f"entry {rec['entry']} is back already"
        line = f"- [#{rec['entry']}] {rec['before']}"
        after_id = rec.get("after_id", "")
        new = _insert(lines, rec["section"], line, after_id) if after_id else _insert_first(lines, rec["section"], line)
        return "\n".join(new), ""
    if cur is None or cur.text != rec["after"]:
        return "", f"entry {rec['entry']} changed since the delta"
    if rec["op"] == "replace":
        return "\n".join([*lines[: cur.line], f"- [#{cur.entry_id}] {rec['before']}", *lines[cur.line + 1 :]]), ""
    lines = [*lines[: cur.line], *lines[cur.line + 1 :]]
    span = _section_span(lines, rec["section"]) if rec.get("created_section") else None
    if span and all(not ln.strip() for ln in lines[span[0] + 1 :]):
        lines = lines[: span[0]]
        if lines and not lines[-1].strip() and len(lines) > 1:
            lines.pop()  # the blank line that separated the section
        lines.append("")
    return "\n".join(lines), ""


def _insert_first(lines: list[str], section: str, line: str) -> list[str]:
    span = _section_span(lines, section)
    if span is None:
        return _insert(lines, section, line)
    return [*lines[: span[0] + 1], line, *lines[span[0] + 1 :]]


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)  # a crash mid-write must not leave a truncated SKILL.md


def _describe(delta: Delta, section: str, before: str | None) -> str:
    where = (
        f"entry {delta.entry_id} in section '{section}'" if delta.op != "add" else f"a new entry in section '{section}'"
    )
    old = f" (was: {before})" if before else ""
    return f"{delta.op} {where}: {delta.text.strip()}{old}"


# ---- apply / revert ------------------------------------------------------------------------------------------------


async def apply_delta(
    root: Path, skill: str, delta: Delta, gate: Gate, *, clock: Callable[[], float] = time.time
) -> Outcome:
    """Run ``delta`` through ``gate`` on the resulting skill and, only if it passes, write it and log it."""
    path = _target(root, skill)
    if path is None:
        return Outcome(False, "target", f"{skill!r} is not an editable skill in {root}")
    text = path.read_text(encoding="utf-8")
    if why := _check(delta, parse_entries(text)):
        return Outcome(False, "delta", why)
    past = history(root)
    used = {e.entry_id for e in parse_entries(text)} | {r["entry"] for r in past if r.get("type") == "apply"}
    now = clock()
    new_id = _fresh_id(f"{skill}\0{delta.section}\0{delta.text}", used)
    new_text, info = _edit(text, delta, new_id)
    cand = Candidate("skill", skill, _describe(delta, info["section"], info["before"]), skill_body(new_text))
    try:
        verdict = await gate.check(cand)
    except Exception as e:  # noqa: BLE001 - a replay that blows up is a no, never an edit
        return Outcome(False, "gate", f"the gate failed: {e}")
    if not verdict.accepted:
        return Outcome(False, verdict.stage, verdict.reason)
    if path.read_text(encoding="utf-8") != text:  # the gate takes a while; someone else edited the skill meanwhile
        return Outcome(False, "conflict", "the skill changed while the delta was being checked")
    delta_id = "d-" + _fresh_id(
        f"{skill}\0{now}\0{delta.op}\0{info['entry']}", {r["delta"][2:] for r in past if "delta" in r}
    )
    _write(path, new_text)
    _log(root, {"type": "apply", "delta": delta_id, "at": now, "skill": skill, "op": delta.op, **info})
    return Outcome(True, "accepted", verdict.reason, delta_id, info["entry"])


async def apply_deltas(
    root: Path, skill: str, deltas: list[Delta], gate: Gate, *, clock: Callable[[], float] = time.time
) -> list[Outcome]:
    """Each delta on its own through the gate, in order; a rejected one does not stop the rest."""
    return [await apply_delta(root, skill, d, gate, clock=clock) for d in deltas]


def revert(root: Path, delta_id: str, *, clock: Callable[[], float] = time.time) -> Outcome:
    """Undo an applied delta by its ID. It is refused when the entry was changed since, or was reverted already."""
    past = history(root)
    rec = next((r for r in past if r.get("type") == "apply" and r.get("delta") == delta_id), None)
    if rec is None:
        return Outcome(False, "unknown", f"no applied delta {delta_id!r}")
    if any(r.get("type") == "revert" and r.get("delta") == delta_id for r in past):
        return Outcome(False, "reverted", f"{delta_id} was reverted already")
    path = _target(root, rec["skill"])
    if path is None:
        return Outcome(False, "target", f"{rec['skill']!r} is not an editable skill in {root}")
    restored, why = _undo(path.read_text(encoding="utf-8"), rec)
    if why:
        return Outcome(False, "conflict", why)
    _write(path, restored)
    _log(root, {"type": "revert", "delta": delta_id, "at": clock(), "skill": rec["skill"]})
    return Outcome(True, "reverted", "", delta_id, rec["entry"])
