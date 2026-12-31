"""The slash commands of an ACP session (:mod:`k3code.acp`): what the client is told about, and how one runs.

A prompt that starts with one of them is answered here; no model sees it. Any other text, an unknown ``/x`` included,
goes to the model. The registry's commands work on a copy of the ACP session's conversation, in its directory; which
of them run, and what answers the others, is in :mod:`k3code.acp_session_commands`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from k3code.acp_session_commands import (
    OFFERS,
    REFUSED,
    SOLO,
    ImportCommand,
    McpCommand,
    OfferedCommand,
    PermissionsCommand,
    RefusedCommand,
    RenameCommand,
    SoloCommand,
)
from k3code.commands import CommandDef, CommandRegistry
from k3code.providers.types import Message, ToolCall

if TYPE_CHECKING:
    from k3code.acp import AcpServer, Session

#: The registry's commands offered over ACP as they are, with the hint for their argument. A list of its own, not "every
#: headless command": /k3jobs, /pause and /unpause act on background jobs, which a client must not do by accident.
REGISTRY_COMMANDS = {
    "clip": "[query]",
    "export": "[path.md|folder] [--file] [--force]",
    "help": "",
    "hist": "[query]",
    "project": "[rescan]",
    "skills": "[show <name> | run <name> [-- <task>]]",
    "stats": "[session|day|turn] [days]",
    "vibe": "[on|off|level X|stats|achievements|focus]",
}


class _SettingCommand(CommandDef):
    """Shows or changes one config option of the session (:meth:`SessionSettings.set`)."""

    needs_server = False

    def __init__(self, name: str, config_id: str, help: str) -> None:
        super().__init__(name=name, help=help)
        self.config_id = config_id

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        settings = ctx.acp.settings
        if arg:
            try:
                settings.set(self.config_id, arg)
            except ValueError as e:
                return {"type": "message", "message": str(e)}
        option = next(o for o in settings.options() if o["id"] == self.config_id)
        text = f"{option['name']}: {option['currentValue']}"
        if arg:
            return {"type": "message", "message": f"{text} (this session, from the next turn on)"}
        values = ", ".join(o["value"] for o in option["options"])
        return {"type": "message", "message": f"{text}\nAvailable: {values}"}


class _ClearCommand(CommandDef):
    needs_server = False

    def __init__(self) -> None:
        super().__init__(name="clear", help="Forget this conversation and start a new one")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        ctx.acp.history = []
        return {"type": "message", "message": "Session cleared."}


class _CompactCommand(CommandDef):
    def __init__(self) -> None:
        super().__init__(name="compact", help="Summarize the older conversation to free context")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        from k3code import compaction
        from k3code.session_ai import compact_messages

        session = ctx.acp
        before = [_stored(m) for m in session.history]
        live = SimpleNamespace(session_id=session.id, perms=SimpleNamespace(cwd=session.cwd))
        await ctx.fire_hook(live, "PreCompact", {"trigger": "manual", "custom_instructions": arg})
        try:
            messages, folded = await compact_messages(
                ctx.model_caller,
                before,
                session_id=session.id,
                archive_dir=compaction.archive_dir(session.id),
                focus=arg,
            )
        except Exception as e:  # noqa: BLE001 - e.g. every provider rate-limited; the conversation stays as it was
            return {"type": "message", "message": f"Compact failed: {e}"}
        if not folded:
            return {"type": "message", "message": f"Nothing to compact ({len(before)} messages)."}
        session.history = [_message(m) for m in messages]
        note = f"Compacted {folded} messages into a summary ({len(before)} → {len(messages)})."
        return {"type": "message", "message": note}


_HINTS = {
    **REGISTRY_COMMANDS,
    "model": "[key]",
    "effort": "[low|medium|high|xhigh|max|default]",
    "mode": "[default|accept-edits|plan|auto|yolo]",
    "compact": "[what to keep in detail]",
    "import": "<path>",
    "permissions": "[mode <default|accept-edits|plan|auto|yolo>]",
    "rename": "<title>",
    **{name: offer.hint for name, offer in OFFERS.items()},
    **{name: hint for name, (_, hint) in SOLO.items()},
}


class _Store:
    """The session store of the temporary server: the ACP session is in memory only, everything else is the real one."""

    def __init__(self, store: Any, own: Any) -> None:
        self._store, self._own = store, own

    def get(self, session_id: str) -> Any:
        return self._own if session_id == self._own.session_id else self._store.get(session_id)

    def save(self, stored: Any, *args: Any, **kwargs: Any) -> Any:
        return None if stored is self._own else self._store.save(stored, *args, **kwargs)

    def save_meta(self, session_id: str, meta: dict[str, Any]) -> Any:
        return None if session_id == self._own.session_id else self._store.save_meta(session_id, meta)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__dict__["_store"], name)


class _Context:
    """What a command sees: the ACP session as the one live session, all else from ``server`` (when it needs one)."""

    #: a GatewayServer's learning hub reports to gateway clients, of which there are none
    learning = None

    def __init__(
        self,
        session: Session,
        config: Any,
        commands: CommandRegistry,
        server: Any = None,
        notify: Callable[[dict[str, Any]], None] = lambda update: None,
    ) -> None:
        from k3code.gateway.sessions import StoredSession

        self.acp = session
        self.notify = notify
        self.config = config
        self.commands = commands
        self.stored = StoredSession(
            session_id=session.id, cwd=str(session.cwd), messages=[_stored(m) for m in session.history]
        )
        self.stored.title = session.title or self.stored.title
        self.stored.meta = session.meta  # shared: what a command sets here, the session's next turns run with
        live: Any = SimpleNamespace(session_id=session.id, stored=self.stored)
        if server is not None and session.settings is not None:
            self.stored.model = session.settings.model
            server.store = _Store(server.store, self.stored)
            live = server.live_for(self.stored)
            live.reasoning_effort = session.settings.effort
            live.perms.mode = session.settings.mode
        self.sessions = {session.id: live}
        self.server = self._server = server

    async def ensure_automation(self) -> Any:
        """The engine to read jobs from, never started: a started one would run the user's jobs in this process."""
        from k3code.automation.engine import AutomationEngine

        return AutomationEngine(self._server)

    def load_history(self, messages: list[dict[str, Any]]) -> None:
        self.acp.history = [_message(m) for m in messages if m.get("role") != "system"]

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__dict__["_server"], name)


def _stored(m: Message) -> dict[str, Any]:
    """A message as the session store keeps it."""
    entry = {"role": m.role, "content": m.content, "tool_call_id": m.tool_call_id, "name": m.name, "meta": m.meta}
    entry["tool_calls"] = [asdict(c) for c in m.tool_calls]
    return {k: v for k, v in entry.items() if v or k in ("role", "content")}


def _message(entry: dict[str, Any]) -> Message:
    return Message(**{**entry, "tool_calls": [ToolCall(**c) for c in entry.get("tool_calls") or []]})


def build_commands() -> CommandRegistry:
    """The commands an ACP session answers; ``/help`` lists the offered ones."""
    from k3code.commands.builtin import build_registry

    known, reg = build_registry(), CommandRegistry()
    mode = _SettingCommand("mode", "mode", "Show or set the permission mode of this session")
    own: list[CommandDef] = [
        _SettingCommand("model", "model", "Show or switch the model of this session"),
        _SettingCommand("effort", "reasoning_effort", "Show or set the reasoning effort of this session"),
        mode,
        _ClearCommand(),
        _CompactCommand(),
        RenameCommand(),
        McpCommand(),
        PermissionsCommand(_known(known, "permissions"), mode),
        ImportCommand(_known(known, "import")),
    ]
    for cmd in own:
        if (registered := known.get(cmd.name)) is not None:
            cmd.aliases = list(registered.aliases)
        reg.register(cmd)
    for name in REGISTRY_COMMANDS:
        reg.register(_known(known, name))
    for name, offer in OFFERS.items():
        reg.register(OfferedCommand(_known(known, name), offer))
    for name in SOLO:
        reg.register(SoloCommand(_known(known, name)))
    for name in REFUSED:
        reg.register(RefusedCommand(_known(known, name)))
    return reg


def _known(registry: CommandRegistry, name: str) -> CommandDef:
    cmd = registry.get(name)
    assert cmd is not None, name
    return cmd


def offered(commands: CommandRegistry) -> CommandRegistry:
    """The commands the client is told about: without those that only say why they do not run here."""
    out = CommandRegistry()
    for name in commands.names():
        if name not in REFUSED:
            out.register(_known(commands, name))
    return out


def available_commands() -> list[dict[str, Any]]:
    """ACP's ``availableCommands``."""
    reg, out = offered(build_commands()), []
    for name in reg.names():
        cmd, hint = reg.get(name), _HINTS.get(name)
        assert cmd is not None
        entry = {"name": name, "description": cmd.help.splitlines()[0]}
        out.append({**entry, **({"input": {"hint": hint}} if hint else {})})
    return out


async def run_command(server: AcpServer, session: Session, text: str) -> str | None:
    """Run ``text`` when it is a command and send its output. Returns the text the model gets; None: it was answered."""
    from k3code.acp import _chunk
    from k3code.bundle import session_redactor

    first, *rest = text.split(None, 1)
    arg = rest[0] if rest else ""
    commands = build_commands()
    cmd = commands.get(first[1:].lower()) if first.startswith("/") and not first.startswith("//") else None
    if cmd is None or session.settings is None:
        return text
    if cmd.name == "goal":  # an attached file's text must not become the objective, or a --check that runs in a shell
        typed = session.typed.split(None, 1)
        arg = typed[1] if len(typed) == 2 and typed[0] == first else ""
        if session.continues:  # the app's own prompt may resume the user's goal, never set or change one
            arg = "resume" if text.split() == [first, "resume"] else ""
    before = session.settings.options()
    config = session.settings.turn_config()
    gateway: Any = None
    stored: list[Any] = []
    try:
        if cmd.needs_server:
            from k3code.gateway.server import GatewayServer

            gateway = GatewayServer(config=config)
        ctx = _Context(session, config, offered(commands), gateway, lambda update: server.update(session.id, update))
        stored = [ctx.stored]
        result = await commands.dispatch(ctx, cmd.name, arg, session.id)
    except Exception as e:  # noqa: BLE001 - e.g. a locked home database: an answer, not a failed turn
        result = {"type": "message", "message": f"/{cmd.name} failed: {e}"}
    finally:
        if gateway is not None:
            await gateway.close(reap_jobs=False)
    if result.get("type") == "send":  # /skills run, /goal: a prompt for the agent
        if cmd.name == "goal":
            server.update(session.id, _chunk(f"{result['notice']}\n\n"))
            if session.typed != text and not session.continues:  # the files go to the agent with the first turn
                return f"{result['message']}\n\nThe user's message:\n{text}"
        return str(result["message"])
    if (after := session.settings.options()) != before:
        server.update(session.id, {"sessionUpdate": "config_option_update", "configOptions": after})
    redact = await asyncio.to_thread(session_redactor, config, session.cwd, stored)
    server.update(session.id, _chunk(redact(str(result.get("output") or result.get("message") or ""))))
    return None
