"""The slash commands of an ACP session (:mod:`k3code.acp`): what the client is told about, and how one runs.

A prompt that starts with one of them is answered here; no model sees it. Any other text, an unknown ``/x`` included,
goes to the model. The registry's commands work on a copy of the ACP session's conversation, in its directory.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from k3code.commands import CommandDef, CommandRegistry
from k3code.providers.types import Message, ToolCall

if TYPE_CHECKING:
    from k3code.acp import AcpServer, Session

#: The registry's commands offered over ACP, with the hint for their argument. A list of its own, not "every headless
#: command": /k3jobs, /pause and /unpause act on background jobs, which a client must not do by accident.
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
}


class _Context:
    """What a command sees: the ACP session as the one live session, all else from ``server`` (when it needs one)."""

    #: a GatewayServer's learning hub reports to gateway clients, of which there are none
    learning = None

    def __init__(self, session: Session, config: Any, commands: CommandRegistry, server: Any = None) -> None:
        from k3code.gateway.sessions import StoredSession

        self.acp = session
        self.config = config
        self.commands = commands
        self.stored = StoredSession(
            session_id=session.id, cwd=str(session.cwd), messages=[_stored(m) for m in session.history]
        )
        self.sessions = {session.id: SimpleNamespace(session_id=session.id, stored=self.stored)}
        self._server = server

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
    """The commands of an ACP session; ``/help`` lists these and no others."""
    from k3code.commands.builtin import build_registry

    known, reg = build_registry(), CommandRegistry()
    commands = [known.get(name) for name in REGISTRY_COMMANDS]
    for cmd in (
        *(c for c in commands if c is not None),
        _SettingCommand("model", "model", "Show or switch the model of this session"),
        _SettingCommand("effort", "reasoning_effort", "Show or set the reasoning effort of this session"),
        _SettingCommand("mode", "mode", "Show or set the permission mode of this session"),
        _ClearCommand(),
        _CompactCommand(),
    ):
        reg.register(cmd)
    return reg


def available_commands() -> list[dict[str, Any]]:
    """ACP's ``availableCommands``."""
    reg, out = build_commands(), []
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
    cmd = commands.get(first[1:]) if first.startswith("/") and not first.startswith("//") else None
    if cmd is None or session.settings is None:
        return text
    before = session.settings.options()
    config = session.settings.turn_config()
    gateway = None
    if cmd.needs_server:
        from k3code.gateway.server import GatewayServer

        gateway = GatewayServer(config=config)
    ctx = _Context(session, config, commands, gateway)
    try:
        result = await commands.dispatch(ctx, cmd.name, arg, session.id)
    finally:
        if gateway is not None:
            await gateway.close()
    if result.get("type") == "send":  # /skills run: a prompt for the agent
        return str(result["message"])
    if (after := session.settings.options()) != before:
        server.update(session.id, {"sessionUpdate": "config_option_update", "configOptions": after})
    redact = await asyncio.to_thread(session_redactor, config, session.cwd, [ctx.stored])
    server.update(session.id, _chunk(redact(str(result.get("output") or result.get("message") or ""))))
    return None
