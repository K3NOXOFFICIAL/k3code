"""/artifacts: files that sessions produced. ``open <id>`` prints the path; ``publish <id> [--force]`` copies the file
into the published folder (``artifacts.publish_dir``, default ``<k3code home>/published``) and prints a file:// link,
plus the public link when ``artifacts.publish_url`` is a template such as ``https://example.com/{name}``.

Nothing is uploaded: the copy stays on this machine, and the public link is only printed for the user to host it."""

from __future__ import annotations

import os
import time
from collections.abc import Awaitable, Callable, Sequence
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.parse import quote

from k3code.artifacts import AlreadyPublished, Artifact, publish_file
from k3code.commands import CommandDef
from k3code.commands._util import pop_flag, reply, split_args
from k3code.commands.menu import NO_UI_FLAG, Action, Choice, Menu, MenuState, NothingToChoose, Step
from k3code.paths import home

PUBLISH_USAGE = "Usage: /artifacts publish <id> [--force]"
PICK_MAX = 50  # the newest files a menu page offers


def _label(art: Artifact) -> str:
    return f"{art.title[:60] or Path(art.path).name} ({art.id})"


async def _kinds(state: MenuState) -> Sequence[Choice]:
    if not (kinds := state.ctx.artifacts.kinds()):
        raise NothingToChoose("No artifacts yet.")
    return [Choice(kind, (kind,)) for kind in kinds]


async def _to_open(state: MenuState) -> Sequence[Choice]:
    if not (rows := state.ctx.artifacts.list(limit=PICK_MAX)):
        raise NothingToChoose("No artifacts yet.")
    return [Choice(_label(a), (a.id,), f"{a.kind}: {a.path}{'' if a.exists else ' (file missing)'}") for a in rows]


async def _to_publish(state: MenuState) -> Sequence[Choice]:
    """The newest files that still exist; ``--force`` goes only with one whose target is there already."""
    there = (a for a in state.ctx.artifacts.list(limit=-1) if Path(a.path).is_file())  # -1: no limit in SQLite
    if not (rows := list(islice(there, PICK_MAX))):
        raise NothingToChoose("No artifact to publish: none has a file that still exists.")
    folder = _publish_dir(_cfg(state.ctx))
    return [
        Choice(
            _label(a), (a.id, "--force") if (folder / Path(a.path).name).exists() else (a.id,), f"{a.kind}: {a.path}"
        )
        for a in rows
    ]


async def _confirm_publish(state: MenuState) -> str:
    art = state.ctx.artifacts.get(state.args[1])
    if art is None:
        raise NothingToChoose(f"No artifact {state.args[1]}. See /artifacts.")
    cfg = _cfg(state.ctx)
    dest = _publish_dir(cfg) / Path(art.path).name
    lines = ["Copy this file to the published folder? Nothing is uploaded.", f"from: {art.path}", f"to: {dest}"]
    if "--force" in state.args:
        lines.append("The target exists already: this replaces that file.")
    public, problem = _public_link(cfg, dest.name, art.id)
    if public or problem:
        lines.append(problem or f"public link: {public}")
    return "\n".join(lines)


def _pick(question: str, choices: Callable[[MenuState], Awaitable[Sequence[Choice]]]) -> tuple[tuple[Step, ...], ...]:
    return ((Step("File", question, choices),),)


MENU = Menu(
    "What do you want to do with the files that sessions produced?",
    (
        Action("List", (NO_UI_FLAG,), "the newest files of every kind"),
        Action("By kind", (), "only plans, only reviews, ...", ((Step("Kind", "Which kind?", _kinds),),)),
        Action("Open", ("open",), "print the path of a file; no editor starts", _pick("Print which path?", _to_open)),
        Action(
            "Publish",
            ("publish",),
            "copy a file to the published folder on this machine",
            _pick("Publish which file?", _to_publish),
            confirm=_confirm_publish,
        ),
    ),
)


class ArtifactsCommand(CommandDef):
    menu = MENU

    def __init__(self) -> None:
        super().__init__(
            name="artifacts",
            help="List produced files: /artifacts [kind] | open <id> | publish <id> [--force]",
        )

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        store = ctx.artifacts
        parts = split_args(arg)
        if parts[:1] == ["open"]:
            art = store.get(parts[1]) if len(parts) > 1 else None
            if art is None:
                return reply("Usage: /artifacts open <id> (see /artifacts)")
            editor = os.environ.get("EDITOR", "")
            note = f" (open with: {editor} {art.path})" if editor else ""
            return reply(f"{art.path}{note}", path=art.path, editor=editor, id=art.id)
        if parts[:1] == ["publish"]:
            return _publish(ctx, store, parts[1:])
        kind = parts[0] if parts else None
        rows = store.list(kind=kind)
        if not rows:
            return reply("No artifacts yet." if not kind else f"No '{kind}' artifacts.")
        lines = ["id        when        kind      title"]
        for a in rows:
            when = time.strftime("%m-%d %H:%M", time.localtime(a.ts))
            lines.append(f"{a.id}  {when}  {a.kind:<9} {a.title[:60]}{'' if a.exists else '  (file missing)'}")
            lines.append(f"          {a.path}")
        return reply("\n".join(lines), artifacts=[a.__dict__ for a in rows])


def _cfg(ctx: Any) -> dict[str, Any]:
    return getattr(getattr(ctx, "config", None), "artifacts", None) or {}


def _public_link(cfg: dict[str, Any], name: str, ident: str) -> tuple[str, str]:
    """The link ``artifacts.publish_url`` gives a published file ("" when unset), or why it gives none."""
    template = str(cfg.get("publish_url") or "").strip()
    try:
        return template.format(name=quote(name), id=quote(ident)), ""
    except (KeyError, IndexError, ValueError) as e:
        return "", f"public link skipped: artifacts.publish_url does not format ({e})"


def _publish_dir(cfg: dict[str, Any]) -> Path:
    """``artifacts.publish_dir`` (``~`` expanded; a relative path goes under the k3code home), else ``published``."""
    raw = str(cfg.get("publish_dir") or "").strip()
    if not raw:
        return home() / "published"
    path = Path(raw).expanduser()
    return path if path.is_absolute() else home() / path


def _publish(ctx: Any, store: Any, args: list[str]) -> dict[str, Any]:
    force = pop_flag(args, "--force")
    art = store.get(args[0]) if len(args) == 1 else None
    if art is None:
        return reply(PUBLISH_USAGE)
    if not art.exists:
        return reply(f"Cannot publish {art.id}: the file is gone ({art.path}).")
    if (real := Path(art.path).resolve()) != Path(art.path):  # a link put there since: copy2 would follow it
        return reply(f"Cannot publish {art.id}: {art.path} now points to {real}.")
    cfg = _cfg(ctx)
    try:
        dest = publish_file(Path(art.path), _publish_dir(cfg), force=force)
    except AlreadyPublished as e:
        return reply(f"Not published: {e} already exists. Run /artifacts publish {art.id} --force to replace it.")
    except OSError as e:
        return reply(f"Publish failed: {e}")
    file_url = dest.resolve().as_uri()
    lines = [f"Published {art.id} to {dest}", f"file: {file_url}"]
    public, problem = _public_link(cfg, dest.name, art.id)
    if public or problem:
        lines.append(problem or f"public: {public}")
    return reply("\n".join(lines), path=str(dest), url=file_url, public_url=public, id=art.id)
