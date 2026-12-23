"""/learned [forget <id> | edit <id> [--] <text> | purge [--all] --yes]: see, drop, edit and clear what learning
stored for this project and this machine."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from k3code.commands import CommandDef
from k3code.commands._util import pop_flag, reply, session_cwd, split_args
from k3code.commands.menu import NO_UI_FLAG, Action, Choice, Menu, MenuState, NothingToChoose, Step
from k3code.learning import distiller, gotchas, optimizer
from k3code.learning.decisions import DecisionLog, project_id
from k3code.memory import learned_notes_path, user_memory_path
from k3code.paths import home

USAGE = "/learned | /learned forget <id> | /learned edit <id> [--] <new text> | /learned purge [--all] --yes"
#: Exactly what each purge removes and keeps; the help and the README say the same, the menu's question in short.
PURGE = (
    "/learned purge removes this project's auto gotchas (gotchas.auto.md), learned notes (learned.md) and decision "
    "log rows (learning/decisions.db) with the per-turn outcome rows of their sessions, and every overlay not in "
    "an active experiment"
)
PURGE_ALL = (
    "/learned purge --all also removes every project's decision log rows and per-turn outcome rows and the learned "
    "preferences "
    "(learning/preferences.json and the auto section of USER.md)"
)
PURGE_KEEPS = "Both keep what you confirmed: accepted gotchas (gotchas.md, machine gotchas) and your own USER.md lines"
TEXT_MAX = 100
# The picker keeps about 12 question lines on 80x24 and cuts the rest, so confirmations stay short.
CONFIRM_MAX = 360  # what a confirmation shows of one stored text (an overlay is a whole file)
EDIT_MAX = 300  # the same for each of the old and the new text
LIST_MAX = 2  # files and preferences a purge confirmation names before "+N more"
_LINE_KINDS = ("gotcha", "auto gotcha", "note", "machine gotcha")


@dataclass(frozen=True)
class Item:
    id: str
    kind: str
    path: Path
    text: str
    line: str  # the exact stored line (files) or the preference text
    meta: str = ""  # a preference's confidence, evidence and age

    def row(self) -> str:
        meta = f" ({self.meta})" if self.meta else ""
        return f"{self.id}  {self.kind:<14} {_cut(self.text, TEXT_MAX)}{meta}  [{self.path}]"


def _age(p: distiller.Preference, now: float) -> str:
    if distiller.is_expired(p, now):
        return "expired"
    return f"{int((now - p.updated) // 86400)}d" if p.updated > 0 else "unknown"


def _id(kind: str, path: Path, line: str) -> str:
    return hashlib.sha1(f"{kind}{path}{line}".encode()).hexdigest()[:8]


def _file_items(kind: str, path: Path) -> list[Item]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        if ln.startswith("- "):
            out.append(Item(_id(kind, path, ln), kind, path, ln[2:].strip(), ln))
    return out


def _overlay_id(path: Path) -> str:
    return path.name.split("-", 1)[0]


def collect(cwd: Path) -> list[Item]:
    h = home()
    pid = project_id(cwd)
    items = _file_items("gotcha", gotchas.gotchas_path(pid, h))
    items += _file_items("auto gotcha", gotchas.auto_gotchas_path(pid, h))
    items += _file_items("note", learned_notes_path(cwd))
    items += _file_items("machine gotcha", gotchas.user_gotchas_path(h))
    pref_path = h / "learning" / "preferences.json"
    now = time.time()
    for p in distiller.load_preferences(h, top=1_000_000, include_expired=True):
        meta = f"confidence {p.confidence:.2f}, evidence {p.evidence}, {_age(p, now)}"
        items.append(Item(_id("preference", pref_path, p.text), "preference", pref_path, p.text, p.text, meta))
    for f in sorted((h / "overlays").glob("*.md")):
        try:
            text = " ".join(f.read_text(encoding="utf-8", errors="replace").split())
        except OSError:
            continue
        items.append(Item(_id("overlay", f, f.name), "overlay", f, text or f.name, f.name))
    return items


def _experiments(ctx: Any) -> optimizer.Experiments:
    hub = getattr(ctx, "learning", None)
    return getattr(hub, "experiments", None) or optimizer.Experiments(home())


def _active_overlay_ids(exps: optimizer.Experiments) -> set[str]:
    return {x["id"] for x in exps.active()}


def _forget(item: Item, exps: optimizer.Experiments) -> str:
    if item.kind in _LINE_KINDS:
        lines = item.path.read_text(encoding="utf-8", errors="replace").splitlines()
        kept = [ln for ln in lines if ln != item.line]
        item.path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
        return f"Forgot {item.id} ({item.kind})."
    if item.kind == "preference":
        h = home()
        every = distiller.load_preferences(h, top=1_000_000, include_expired=True)
        rest = [p for p in every if p.text != item.line]
        distiller.write_preferences_json(h, rest)
        distiller.write_auto_section(user_memory_path(), rest, known=[p.text for p in every])
        return (
            f"Forgot {item.id} (preference). The next daily distill may learn it again "
            "if your decisions still show the pattern."
        )
    xid = _overlay_id(item.path)
    if xid in _active_overlay_ids(exps) and exps.rollback(xid):
        return f"Forgot {item.id} (overlay): rolled back experiment {xid}."
    item.path.unlink(missing_ok=True)
    return f"Forgot {item.id} (overlay file deleted)."


def _edit(item: Item, text: str) -> str:
    if item.kind != "preference":
        return f"Only preferences can be edited; {item.id} is a {item.kind}."
    h = home()
    every = distiller.load_preferences(h, top=1_000_000, include_expired=True)
    known = [p.text for p in every]
    changed = [replace(p, text=text, updated=time.time()) if p.text == item.line else p for p in every]
    distiller.write_preferences_json(h, changed)
    distiller.write_auto_section(user_memory_path(), changed, known=known)
    return f"Edited {item.id} (preference)."


def list_text(cwd: Path) -> str:
    """The ``/learned`` listing (also ``k3code learned list``)."""
    items = collect(cwd)
    if not items:
        return "Nothing learned yet for this project or machine."
    return "\n".join(["Learned (forget one: /learned forget <id>):", *(i.row() for i in items)])


def forget_text(cwd: Path, item_id: str, exps: optimizer.Experiments) -> str:
    """Forget one item by id (also ``k3code learned forget``)."""
    item = next((i for i in collect(cwd) if i.id == item_id), None)
    if item is None:
        return f"No learned item {item_id}. See /learned."
    return _forget(item, exps)


def _purge_decisions(ctx: Any, cwd: Path, *, everything: bool) -> int:
    """Delete this project's decision log rows (``everything``: every row); returns how many. Uses the gateway's open
    log; a context without a learning hub opens the file itself, and creates none that is missing."""
    log = getattr(getattr(ctx, "learning", None), "log", None)
    own = log is None
    if own:
        if not (home() / "learning" / "decisions.db").is_file():
            return 0
        log = DecisionLog(home())
    try:
        return log.delete_all() if everything else log.delete_project(cwd)
    finally:
        if own:
            log.close()


def _purge_files(ctx: Any, cwd: Path) -> list[Path]:
    """The files a purge deletes; the menu's confirmation names the same ones."""
    active = _active_overlay_ids(_experiments(ctx))
    h = home()
    own = [p for p in (gotchas.auto_gotchas_path(project_id(cwd), h), learned_notes_path(cwd)) if p.is_file()]
    return own + [f for f in sorted((h / "overlays").glob("*.md")) if _overlay_id(f) not in active]


def _purge(ctx: Any, cwd: Path, *, everything: bool) -> str:
    """Remove what PURGE (and with ``everything``, PURGE_ALL) names, keep what PURGE_KEEPS names; returns the report.
    The decision log goes first: should it fail (a locked database), nothing else is gone yet and a retry is whole."""
    rows = _purge_decisions(ctx, cwd, everything=everything)
    h = home()
    files = _purge_files(ctx, cwd)
    for f in files:
        f.unlink()
    done = [f"{len(files)} file(s)", f"{rows} decision log row(s)" + ("" if everything else " of this project")]
    if everything:
        prefs = [p.text for p in distiller.load_preferences(h, top=1_000_000, include_expired=True)]
        user_md = user_memory_path()
        text = user_md.read_text(encoding="utf-8") if user_md.is_file() else ""
        if any(ln.strip() == distiller.HEADING for ln in text.splitlines()):  # no block, nothing to clear or create
            # only the managed block is rewritten; ``known`` (what the distiller wrote, as in ``distill``) tells an
            # old unclosed block's lines from the user's, which stay
            distiller.write_auto_section(user_md, [], known=prefs)
        (h / "learning" / "preferences.json").unlink(missing_ok=True)
        done.append(f"{len(prefs)} learned preference(s)")
    return "Purged " + ", ".join(done) + "."


def _items(question: str, *kinds: str) -> tuple[Step, ...]:
    """The page that picks one learned item of one of ``kinds`` (any without one)."""

    async def choices(state: MenuState) -> Sequence[Choice]:
        found = {i.id: i for i in collect(session_cwd(state.ctx, state.session_id)) if not kinds or i.kind in kinds}
        if not found:
            raise NothingToChoose(f"No learned {' or '.join(kinds) or 'item'} yet.")
        return [Choice(f"{_cut(i.text, TEXT_MAX)} ({i.id})", (i.id,), i.kind) for i in found.values()]

    return (Step("Item", question, choices),)


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _chosen(state: MenuState) -> tuple[Item, int]:
    """The item whose id follows the subcommand, and how many identical lines it stands for."""
    same = [i for i in collect(session_cwd(state.ctx, state.session_id)) if i.id == state.args[1]]
    if not same:
        raise NothingToChoose(f"No learned item {state.args[1]}. See /learned.")
    return same[0], len(same)


async def _confirm_forget(state: MenuState) -> str:
    item, copies = _chosen(state)
    what = f"this {item.kind}" + (f" ({copies} identical lines)" if copies > 1 else "")
    how = ""
    if item.kind == "overlay":
        active = _overlay_id(item.path) in _active_overlay_ids(_experiments(state.ctx))
        how = " Its experiment is rolled back." if active else " The file is deleted."
    ask = f"Forget {what}? It may be learned again." if item.kind == "preference" else f"Forget {what} for good?"
    return f"{ask}{how}\n{_cut(item.text, CONFIRM_MAX)}\n[{item.path}]"


async def _confirm_edit(state: MenuState) -> str:
    item, _ = _chosen(state)
    return f"Replace this preference?\nold: {_cut(item.text, EDIT_MAX)}\nnew: {_cut(state.args[-1], EDIT_MAX)}"


def _capped(entries: Sequence[str]) -> list[str]:
    more = len(entries) - LIST_MAX
    return [f"- {e}" for e in entries[:LIST_MAX]] + ([f"+{more} more"] if more > 0 else [])


def _confirm_purge(*, everything: bool) -> Callable[[MenuState], Awaitable[str]]:
    async def text(state: MenuState) -> str:
        files = _purge_files(state.ctx, session_cwd(state.ctx, state.session_id))
        prefs = distiller.load_preferences(home(), top=1_000_000, include_expired=True) if everything else []
        counts = f"Files: {len(files)}." + (f" Learned preferences: {len(prefs)}." if everything else "")
        lines = [
            f"Purge {'everything' if everything else 'this project'}? {counts}",
            "Also every project's decision log. Preferences can be learned again."
            if everything
            else "Also this project's decision log.",
            "Kept: accepted gotchas and your own USER.md lines.",
        ]
        lines += _capped([str(f) for f in files]) if files else ["No such file exists now."]
        lines += _capped([_cut(p.text, 60) for p in prefs])
        return "\n".join(lines)

    return text


MENU = Menu(
    "What do you want to do with what k3code learned?",
    (
        Action("List", (NO_UI_FLAG,), "everything learned for this project and this machine"),
        Action("Forget", ("forget",), "delete one item", (_items("Forget which item?"),), confirm=_confirm_forget),
        Action(
            "Edit",
            ("edit",),
            "reword a learned preference",
            (_items("Edit which preference?", "preference"), (Step("Text", "What should it say?", text=("--",)),)),
            confirm=_confirm_edit,
        ),
        Action(
            "Purge this project",
            ("purge", "--yes"),
            "delete its auto gotchas, notes and decision log, and the unused overlays",
            confirm=_confirm_purge(everything=False),
        ),
        Action(
            "Purge everything",
            ("purge", "--all", "--yes"),
            "also every project's decision log and all learned preferences",
            confirm=_confirm_purge(everything=True),
        ),
    ),
)


class LearnedCommand(CommandDef):
    menu = MENU

    def __init__(self) -> None:
        super().__init__(
            name="learned",
            help=f"List, forget or purge what k3code learned: {USAGE}\n{PURGE}.\n{PURGE_ALL}.\n{PURGE_KEEPS}.",
        )

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        args = split_args(arg)
        # ``edit <id> -- <text>``, the menu's form: the text is taken as is, so "--all" in it is no flag
        literal = args[3:] if args[:1] == ["edit"] and args[2:3] == ["--"] else None
        if literal is not None:
            args = args[:2]
        yes = pop_flag(args, "--yes") or pop_flag(args, "-y")
        everything = pop_flag(args, "--all")
        cwd = session_cwd(ctx, session_id)
        sub = args[0] if args else "list"
        if everything and sub != "purge":
            return reply(f"--all goes with purge only. Usage: {USAGE}")
        if sub == "list" and len(args) <= 1:
            return reply(list_text(cwd))
        if sub == "forget" and len(args) == 2:
            return reply(forget_text(cwd, args[1], _experiments(ctx)))
        text = " ".join(args[2:] if literal is None else literal).strip()
        if sub == "edit" and len(args) >= 2 and text:
            item = next((i for i in collect(cwd) if i.id == args[1]), None)
            if item is None:
                return reply(f"No learned item {args[1]}. See /learned.")
            return reply(_edit(item, text))
        if sub == "purge" and len(args) == 1:
            if not yes:
                what = f"{PURGE}. {PURGE_ALL}." if everything else f"{PURGE}."
                again = "/learned purge --all --yes" if everything else "/learned purge --yes"
                return reply(f"{what} {PURGE_KEEPS}. Run {again} to confirm.")
            return reply(_purge(ctx, cwd, everything=everything))
        return reply(f"Usage: {USAGE}")


__all__ = ["LearnedCommand"]
