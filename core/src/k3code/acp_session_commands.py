"""The registry's commands in an ACP session (:mod:`k3code.acp_commands`): which forms run, and what answers the rest.

Every command of the registry is in one of the tables here or has its own version in ``acp_commands``; a test holds them
to it. A client has no menu, no second window and no daemon, and it may rewrite the user's config at every start.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from k3code.commands import CommandDef
from k3code.commands._util import reply, split_args


@dataclass(frozen=True)
class Offer:
    """A registry command offered over ACP."""

    help: str
    hint: str = ""
    #: the argument a bare command runs with: its text form, where the TUI opens a menu
    bare: str = ""
    #: the first words that run; None: every form
    only: tuple[str, ...] | None = None
    #: words that are refused anywhere in the argument
    refuse: tuple[str, ...] = ()
    #: the answer to a form that does not run here
    why: str = ""


_IN_TUI = "Use the k3code terminal app for that."
_CONFIG = f"It would change the user config, which the client app may rewrite. {_IN_TUI}"
_JOBS = f"Background jobs are changed only where they run. {_IN_TUI}"

OFFERS = {
    "add-dir": Offer("Show or add a folder this session may read and write", "[path]"),
    "advisor": Offer("Ask the advisor model about this conversation", "ask [question]", only=("ask",), why=_CONFIG),
    "artifacts": Offer("List, show or publish produced files", "[kind | open <id> | publish <id> [--force]]"),
    "automations": Offer("List the automations", "[list]", "list", ("list",), why=_JOBS),
    "branch": Offer(
        "Create a git branch and copy the session onto it", "[name] [--worktree]", refuse=("--activate",), why=_IN_TUI
    ),
    "config": Offer("Show the settings (keys hidden)", "[get [key] | path]", "get", ("get", "path"), why=_CONFIG),
    "context": Offer("Show what fills the context window"),
    "debug": Offer("Write a redacted debug bundle", "dump [N]", "dump", ("dump",), why=_IN_TUI),
    "doctor": Offer("Health checks with fix hints", "[--json]"),
    "fork": Offer(
        "Save a copy of this session for the terminal app", "[title]", refuse=("--activate", "--pane"), why=_IN_TUI
    ),
    "goal": Offer(
        "Work on an objective; /goal resume starts its next turn",
        "<objective> | status | pause | resume | clear",
        "status",
        refuse=("--check", "--turns"),
        why="A goal gets one turn at a time in an ACP session, so nothing would run the check or count the turns.",
    ),
    "jobs": Offer(
        "Show the background jobs", "[list | status <job> | logs <job>]", "list", ("list", "status", "logs"), why=_JOBS
    ),
    "learn": Offer("Show the learned preferences", "[prefs]", "prefs", ("prefs",), why=_IN_TUI),
    "learned": Offer("List, edit or forget what k3code learned", "[list | forget <id> | edit <id> -- <text>]", "list"),
    "loop": Offer("Show the loops", "[status | list]", "list", ("status", "list"), why=_JOBS),
    "memory": Offer("List the memory files or add a line", "[add [--user] -- <text> | mem0 -- <query>]"),
    "optimizer": Offer("Show the optimizer's experiments", "[status]", "status", ("status",), why=_CONFIG),
    "output-style": Offer(
        "Show or set the output style of this session", "[style]", refuse=("--default",), why=_CONFIG
    ),
    "preview": Offer("Fast sketch of a task's result, no changes", "<task>"),
    "proposals": Offer("List k3code's proposals", "[all | show <id>]", only=("all", "show"), why=_CONFIG),
    "provider": Offer(
        "List the providers", only=(), why="Switch with /model: a model of another provider brings its provider."
    ),
    "refine": Offer("Is the optional gear CLI installed?", "[status]", "status", ("status",), why=_IN_TUI),
    "review": Offer("Review changes with the main model", "[all|staged|unstaged|<base>..HEAD|<path>]", "all"),
    "schedule": Offer("List the scheduled prompts", "[list]", "list", ("list",), why=_JOBS),
    "self-improve": Offer("Draft an issue about improving k3code", "<title>"),
    "session-export": Offer(
        "Export settings (keys hidden) and this session as a .k3bundle",
        "[path] [--all|--session ID] [--settings-only|--session-only]",
    ),
    "settings": Offer("Show model chain, permissions, providers and paths"),
    "task": Offer("List the tasks", "[list]", "list", ("list",), why=_JOBS),
    "update": Offer(
        "Check for a new version",
        only=(),
        why="k3code cannot replace itself while this session runs in it; update from the client app or a terminal.",
    ),
}

#: Known commands that cannot run over ACP, with the answer. Not advertised.
REFUSED = {
    "autocompact": "An ACP session has no compaction setting; use /compact to fold the conversation now.",
    "bg": f"An ACP session cannot continue in the background; keep it open in the client. {_IN_TUI}",
    "daemon": f"The daemon is not controlled from a client. {_IN_TUI}",
    "exit": "The client closes the session; use /clear to start a new conversation here.",
    "focus": "Focus mode changes the terminal app's display; the client decides what it shows.",
    "go": "An ACP session has no previewed task to start; send the task as a message.",
    "k3jobs": f"The 24/7 jobs are not controlled from a client. {_IN_TUI}",
    "maxagents": "An ACP session starts no sub-agents, so there is no limit to set.",
    "pause": f"Jobs are not paused from a client. {_IN_TUI} Use the client's stop button for the running turn.",
    "resume": f"A stored session cannot be opened over ACP. {_IN_TUI} /import brings an exported one here.",
    "scope": "An ACP session has no scope gate; say in the message how large the task is.",
    "stop": "Use the client's stop button to interrupt the running turn.",
    "tune": "Use /model and /effort: they set this session's model and reasoning effort.",
    "ultracode": f"An ACP session starts no sub-agents, which /ultracode needs. {_IN_TUI}",
    "ultraplan": f"An ACP session starts no sub-agents, which /ultraplan needs. Try /mode plan. {_IN_TUI}",
    "ultraresearch": f"An ACP session starts no sub-agents, which /ultraresearch needs. {_IN_TUI}",
    "unpause": f"Jobs are not resumed from a client. {_IN_TUI}",
    "update-config": _CONFIG,
}


class OfferedCommand(CommandDef):
    """A registry command, limited to the forms its :class:`Offer` names."""

    def __init__(self, cmd: CommandDef, offer: Offer) -> None:
        super().__init__(name=cmd.name, help=offer.help, aliases=list(cmd.aliases))
        self.cmd, self.offer = cmd, offer

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        offer, words = self.offer, split_args(arg)
        barred = [w for w in words if w.split("=", 1)[0] in offer.refuse]
        if offer.only is not None and words and words[0] not in offer.only:
            barred = words
        if barred:
            return reply(f"/{self.name} {barred[0]} is not available here. {offer.why}")
        if self.name in ("learn", "optimizer"):
            ctx.learning = ctx.server.learning
        prepare = getattr(self.cmd, "prepare", None)
        if prepare is None:
            return await self.cmd.handle(ctx, session_id, arg or offer.bare)
        # the registry runs these as a job of the gateway, which reports to its clients: here the answer is awaited
        spec = await prepare(ctx, ctx.sessions[session_id], arg or offer.bare)
        return spec if isinstance(spec, dict) else reply(await spec.factory())


class RefusedCommand(CommandDef):
    needs_server = False

    def __init__(self, cmd: CommandDef) -> None:
        super().__init__(name=cmd.name, help=REFUSED[cmd.name], aliases=list(cmd.aliases))

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        return reply(f"/{self.name} is not available here. {self.help}")


class RenameCommand(CommandDef):
    needs_server = False

    def __init__(self) -> None:
        super().__init__(name="rename", help="Rename the session")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        if not arg:
            return reply("Usage: /rename <title>")
        ctx.acp.title = " ".join(arg.split())
        ctx.notify({"sessionUpdate": "session_info_update", "title": ctx.acp.title})
        return reply(f"Renamed to: {ctx.acp.title}")


class McpCommand(CommandDef):
    needs_server = False

    def __init__(self) -> None:
        super().__init__(name="mcp", help="List the MCP servers of this session with status and tool counts")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        if arg:
            return reply("The client chooses the MCP servers of a session; change them there and open a new session.")
        mcp = ctx.acp.mcp
        states = mcp.manager.states() if mcp is not None else []
        lines = [
            f"{s.name} ({s.transport}): {s.status}, {len(s.tools)} tool(s)" + (f"  [{s.error}]" if s.error else "")
            for s in states
        ]
        return reply("\n".join(lines) or "The client gave this session no MCP servers.")


class PermissionsCommand(CommandDef):
    """The registry's listing; the mode is the session's option, as /mode sets it."""

    def __init__(self, cmd: CommandDef, mode: CommandDef) -> None:
        super().__init__(name="permissions", help="Show the permission rules; show or set the mode")
        self.cmd, self.mode = cmd, mode

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        sub, _, rest = arg.partition(" ")
        if sub == "mode":
            return await self.mode.handle(ctx, session_id, rest.strip())
        if sub not in ("", "list"):
            return reply(f"Permission rules are not changed from a client. {_IN_TUI}")
        return await self.cmd.handle(ctx, session_id, "list")


class ImportCommand(CommandDef):
    """Sessions only: a bundle's settings would replace the user config."""

    def __init__(self, cmd: CommandDef) -> None:
        super().__init__(name="import", help="Import the sessions of a .k3bundle (made by /session-export)")
        self.cmd = cmd

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        words = split_args(arg)
        if any(w in ("--settings-only", "--trust-bundle") for w in words):
            return reply(f"Only the sessions of a bundle are imported here. {_CONFIG}")
        if not words:
            return reply("Usage: /import <path>")
        result = await self.cmd.handle(ctx, session_id, f"--yes --session-only {arg}")
        ids = list(((result.get("report") or {}).get("sessions") or {}).values())  # by the id in the bundle
        if len(ids) != 1 or ctx.acp.history:
            return result
        if (stored := ctx.server.store.get(ids[0])) is None:
            return result
        ctx.load_history(stored.messages)
        return reply(f"{result['message']}\nIts conversation continues here ({len(stored.messages)} messages).")
