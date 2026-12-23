"""/skills [show <name> | run <name> [-- <task>]]."""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Sequence
from typing import Any

from k3code import skills as skills_mod
from k3code import trust
from k3code.commands import CommandDef
from k3code.commands._util import reply, session_cwd, split_args
from k3code.commands.menu import NO_UI_FLAG, Action, Choice, Menu, MenuState, NothingToChoose, Step

RUN_USAGE = "Usage: /skills run <name> [-- <task>]"


def _skill(question: str) -> tuple[Step, ...]:
    async def choices(state: MenuState) -> Sequence[Choice]:
        found = skills_mod.discover(session_cwd(state.ctx, state.session_id), list(state.ctx.config.skills.roots))
        if not found:
            raise NothingToChoose("No skills found.")
        return [Choice(s.name, (s.name,), s.description[:100]) for s in found]

    return (Step("Skill", question, choices),)


MENU = Menu(
    "What do you want to do with skills?",
    (
        Action("List", (NO_UI_FLAG,), "every skill this session can use"),
        Action("Show", ("show",), "print one skill in full", (_skill("Show which skill?"),)),
        Action(
            "Run",
            ("run",),
            "have the agent follow a skill now",
            (
                _skill("Run which skill?"),
                (Step("Task", "What is it for?", (Choice("no task", help="only the skill"),), text=("--",)),),
            ),
        ),
    ),
)


class SkillsCommand(CommandDef):
    headless = True
    needs_server = False
    menu = MENU

    def __init__(self) -> None:
        super().__init__(
            name="skills",
            help="List skills; /skills show <name> prints one in full, /skills run <name> [-- <task>] has the agent "
            "follow it",
        )

    def _run(self, ctx: Any, session_id: str | None, args: list[str], task: str) -> dict[str, Any]:
        """Prompt the agent, in the user's name, to load the skill with its ``skill`` tool. ``args``: before ``--``."""
        if len(args) != 1:
            return reply(RUN_USAGE)
        if session_id is None:
            return reply("/skills run needs a session.", error="interactive_only")
        skill = skills_mod.find_skill(args[0], session_cwd(ctx, session_id), list(ctx.config.skills.roots))
        if skill is None:
            return reply(f"Unknown skill: {args[0]}")
        message = f"Load the skill {json.dumps(skill.name, ensure_ascii=False)} with the skill tool and follow it."
        if task:
            message += f"\n\n{task}"
        return {"type": "send", "message": message, "text": message, "notice": f"Running the skill {skill.name}."}

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        head, *rest = re.split(r"(?<!\S)--(?!\S)", arg, maxsplit=1)  # the task stays as typed
        args = split_args(head)
        cwd = session_cwd(ctx, session_id)
        roots = list(ctx.config.skills.roots)
        if args and args[0] == "run":
            task = rest[0].strip() if rest else ""
            try:  # the menu's form: the task is one shell word
                words = shlex.split(task)
            except ValueError:
                words = []
            return self._run(ctx, session_id, args[1:], words[0] if len(words) == 1 else task)
        if args and args[0] == "show":
            if len(args) < 2:
                return reply("Usage: /skills show <name>")
            skill = skills_mod.find_skill(args[1], cwd, roots)
            if skill is None:
                return reply(f"Unknown skill: {args[1]}")
            return reply(skill.text(), name=skill.name, path=str(skill.path))
        found = skills_mod.discover(cwd, roots)
        hint = trust.untrusted_hint(cwd)
        tail = f"\n{hint}" if hint else ""
        if not found:
            return reply("No skills found (looked in $K3CODE_HOME/skills, .k3code/skills and skills.roots)." + tail)
        lines = [f"{s.name} — {s.description[:100]}" for s in found]
        return reply(f"{len(found)} skill(s):\n" + "\n".join(lines) + tail, skills=[s.name for s in found])
