"""Command menus: what a bare command (``/task``, ``k3code task``) opens instead of running at once.

A menu only BUILDS a command line; the TUI then runs that line like a typed one, so the text handler stays the only
code path. A command gets a menu by setting ``CommandDef.menu``::

    menu = Menu("What should /task do?", (Action("List", ("list",)), Action("Stop", ("stop",), pages=((WHICH,),))))

A client opts in per call (``slash.exec {menu: true}``, sent by the TUI for a command typed without an argument). Every
other caller (``k3code slash``, prompts, jobs, keepers) never sends it and gets the text form.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from k3code.reliability.sandbox import NO_UI_ENV

if TYPE_CHECKING:
    from k3code.commands import CommandDef

NO_UI_FLAG = "--no-ui"
#: Shell commands whose bare form opens the menu of the slash command of the same name (cli.py: ``_bare_menu``).
SHELL_MENUS = frozenset({"jobs", "schedule", "task"})
RUN, CANCEL = "Run", "Cancel"


class NothingToChoose(Exception):
    """Raised by a choices, check or confirm function: the menu cannot go on; the text is shown and the menu ends."""


@dataclass(frozen=True)
class Choice:
    """One option. ``args`` are the words it adds to the command line; none only for a step's default (the first)."""

    label: str
    args: tuple[str, ...] = ()
    help: str = ""


@dataclass(frozen=True)
class MenuState:
    """What a choices function may look at: the server, the session and the words chosen so far."""

    ctx: Any
    session_id: str
    args: tuple[str, ...]


Choices = Sequence[Choice] | Callable[[MenuState], Awaitable[Sequence[Choice]]]


@dataclass(frozen=True)
class Step:
    """One question. ``text``: a typed answer is allowed too and goes after these words, e.g. ``("--name",)``; a last
    word that ends in ``=`` takes the answer into itself (``--times=3``). ``check`` sees a typed answer first and
    refuses it with NothingToChoose."""

    header: str
    question: str
    choices: Choices = ()
    text: tuple[str, ...] | None = None
    check: Callable[[str], None] | None = None


@dataclass(frozen=True)
class Action:
    """One entry of the menu. The steps of a page are asked together; a later page sees the answers of the earlier ones.

    ``command`` names another slash command when that is the one which does the work. ``confirm`` is for what cannot be
    undone: the last question asks this instead, with Cancel as its first choice; a function can name what is meant."""

    label: str
    args: tuple[str, ...] = ()
    help: str = ""
    pages: tuple[tuple[Step, ...], ...] = ()
    command: str = ""
    confirm: str | Callable[[MenuState], Awaitable[str]] = ""


@dataclass(frozen=True)
class Menu:
    question: str
    actions: tuple[Action, ...]


#: Asks the questions of one page; the answers by qid (none when all were left open), or None when the user cancelled.
Ask = Callable[[list[dict[str, Any]]], Awaitable[Mapping[str, str] | None]]


def _question(
    qid: str, header: str, text: str, choices: Sequence[Choice], *, free_text: bool = False
) -> dict[str, Any]:
    return {
        "qid": qid,
        "question": text,
        "header": header,
        "choices": [c.label for c in choices],
        "descriptions": [c.help for c in choices],
        "multi_select": False,
        "menu": True,  # the picker leaves out "Chat about this", and "Type something" without free_text
        "free_text": free_text,
    }


async def _pick(ask: Ask, header: str, text: str, choices: Sequence[Choice]) -> str:
    answers = await ask([_question("q1", header, text, choices)])
    return (answers or {}).get("q1", "")


async def _page(steps: Sequence[Step], ask: Ask, state: MenuState) -> tuple[str, ...] | None:
    """The words the answers of one page add, or None when the user cancelled."""
    offered = [await s.choices(state) if callable(s.choices) else s.choices for s in steps]
    answers = await ask(
        [
            _question(f"q{n}", s.header, s.question, choices, free_text=s.text is not None)
            for n, (s, choices) in enumerate(zip(steps, offered, strict=True), 1)
        ]
    )
    if answers is None:
        return None
    words: list[str] = []
    for n, (step, choices) in enumerate(zip(steps, offered, strict=True), 1):
        answer = answers.get(f"q{n}", "").strip()
        picked = next((c for c in choices if c.label == answer), None)
        if picked is None and answer and step.text is not None:
            if step.check is not None:
                step.check(answer)
            joined = bool(step.text) and step.text[-1].endswith("=")
            words += [*step.text[:-1], step.text[-1] + answer] if joined else [*step.text, answer]
        elif picked is not None:
            words += picked.args
        elif answer or not choices or (len(steps) == 1 and choices[0].args):
            # no option, a text that was left empty, or a lone question without a default (which job?) left open
            return None
        # else: left open, so the default (the first choice, no words) applies
    return tuple(words)


async def build(menu: Menu, name: str, ctx: Any, session_id: str, ask: Ask) -> str | None:
    """Ask until the command line is complete and the user agreed to run it; None when the user cancelled."""
    picked = await _pick(ask, "Action", menu.question, [Choice(a.label, a.args, a.help) for a in menu.actions])
    action = next((a for a in menu.actions if a.label == picked), None)
    if action is None:
        return None
    words = action.args
    for steps in action.pages:
        more = await _page(steps, ask, MenuState(ctx, session_id, words))
        if more is None:
            return None
        words += more
    line = f"/{shlex.join([action.command or name, *words])}"
    confirm = await action.confirm(MenuState(ctx, session_id, words)) if callable(action.confirm) else action.confirm
    options = (Choice(CANCEL), Choice(RUN)) if confirm else (Choice(RUN), Choice(CANCEL))
    agreed = await _pick(ask, "Run", f"{confirm or 'Run this command?'}\n{line}", options)
    return line if agreed == RUN else None


# ── the gateway side ─────────────────────────────────────────────────


def _attached(server: Any, client: Any, session_id: str | None) -> bool:
    return bool(session_id) and client.session_id == session_id and client in server.clients


def opens(server: Any, cmd: CommandDef | None, arg: str, session_id: str | None, client: Any) -> bool:
    """Whether a call that asked for a menu gets one: a bare command with a menu, from a client in the session."""
    return cmd is not None and cmd.menu is not None and not arg.strip() and _attached(server, client, session_id)


def start(server: Any, cmd: CommandDef, session_id: str, client: Any) -> dict[str, Any]:
    """Run the menu in the background and return at once: a TUI request times out long before a user has chosen."""
    if (running := server.menu_tasks.get(session_id)) is not None:
        running.cancel()
    task = asyncio.get_running_loop().create_task(_run(server, cmd, session_id, client))
    server.menu_tasks[session_id] = task

    def finished(done: asyncio.Task[None]) -> None:
        if server.menu_tasks.get(session_id) is done:
            del server.menu_tasks[session_id]

    task.add_done_callback(finished)
    return {"type": "menu", "output": ""}


async def _run(server: Any, cmd: CommandDef, session_id: str, client: Any) -> None:
    """Ask ``client``, the one that opened the menu, and hand the finished line to it alone: every TUI that gets a
    ``command.run`` runs it."""
    from k3code.gateway.protocol import encode_server_request  # the gateway imports this module
    from k3code.gateway.server import ApprovalTimeout

    async def ask(questions: list[dict[str, Any]]) -> Mapping[str, str] | None:
        params = {"question": questions[0]["question"], "questions": questions}
        result = await server._ask_client("clarify", params, session_id, only=client)
        answers = result.get("answers") if isinstance(result, dict) and result.get("chat") is not True else None
        return answers if isinstance(answers, dict) else None  # {} is a page submitted with nothing answered

    line, notice = None, ""
    try:
        assert cmd.menu is not None
        line = await build(cmd.menu, cmd.name, server, session_id, ask)
    except NothingToChoose as e:
        notice = str(e)
    except ApprovalTimeout:
        notice = f"/{cmd.name}: the menu closed, nothing was chosen."
    except Exception as e:  # noqa: BLE001 - a background task: without this the user would see nothing at all
        notice = f"/{cmd.name}: the menu failed: {e}"
    if not _attached(server, client, session_id):
        return  # whoever opened the menu is gone: nobody else gets the command
    # the TUI runs the line like a typed one; an empty line says the menu ended without a command
    params = {"session_id": session_id, "command": line or "", "notice": notice}
    server._send(client, encode_server_request("command.run", params))


# ── the shell side ───────────────────────────────────────────────────


def shell_args(args: Sequence[str]) -> tuple[list[str], bool]:
    """The arguments of a shell command without a leading ``--no-ui``, and whether its bare form may open a UI."""
    refused = list(args[:1]) == [NO_UI_FLAG]
    terminal = sys.stdin.isatty() and sys.stdout.isatty()
    return list(args[1:] if refused else args), terminal and not refused and not no_ui_env()


def no_ui_env() -> bool:
    return os.environ.get(NO_UI_ENV, "").strip().lower() not in ("", "0", "false", "no")
