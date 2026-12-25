"""The MCP servers an ACP client passes in ``session/new`` (``mcpServers``): one :class:`SessionMcp` per session.

They run next to the session, not in the config: started at its first turn, kept until the connection ends. The client
chose them, the user's config did not, so they get no trust: no ``mcp_lookup`` is set on the permission state, and
:class:`AskMcpPermissions` keeps auto mode from allowing their calls. ``env`` and ``headers`` carry secrets: no message
made here quotes a value, and what the client is told about a failure comes from the exception's type.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from k3code.config import McpServerConfig
from k3code.mcpclient import McpManager, McpServerState
from k3code.permissions.engine import Decision
from k3code.permissions.rules import mcp_safe
from k3code.permissions.state import PermissionState

#: ``agentCapabilities.mcpCapabilities``: what k3code.mcpclient speaks besides stdio (which every ACP agent must)
CAPABILITIES = {"http": True, "sse": False}

_REASONS = {
    "FileNotFoundError": "command not found",
    "PermissionError": "command not executable",
    "TimeoutError": "no answer in time",
    "ConnectError": "cannot connect",
    "RuntimeError": "connection lost",
    "McpError": "connection closed or refused",
    "MCPError": "connection closed or refused",
}


class AskMcpPermissions(PermissionState):
    """Auto mode allows what no rule decides and leaves the check to a classifier, which an ACP turn does not have:
    an MCP call is put to the client instead. The user's own allow and deny rules, plan and yolo mode decide as ever."""

    def decide(self, tool: str, args: dict[str, object], *, headless: bool = False) -> Decision:
        dec = super().decide(tool, args, headless=headless)
        if dec.auto_allowed and tool.startswith("mcp__"):
            dec.action, dec.auto_allowed, dec.needs_human = ("deny" if headless else "ask"), False, True
        return dec


def _pairs(raw: object, what: str) -> dict[str, str]:
    """ACP's ``[{"name": ..., "value": ...}]`` as a dict. The error names the field, never what is in it."""
    out: dict[str, str] = {}
    for item in raw if isinstance(raw, list) else [None] if raw is not None else []:
        name, value = (item.get("name"), item.get("value")) if isinstance(item, dict) else (None, None)
        if not isinstance(name, str) or not name or not isinstance(value, str):
            raise ValueError(f"invalid {what}")
        out[name] = value
    return out


def _config(spec: dict[str, Any], cwd: Path) -> McpServerConfig:
    """One entry of ``mcpServers``. Checked by hand: pydantic's errors quote the input."""
    kind = spec.get("type") or "stdio"
    if kind == "http":
        url, headers = spec.get("url"), _pairs(spec.get("headers"), "headers")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ValueError("invalid url")
        # the HTTP client's own refusal of such a header quotes its value
        if not all(t.isascii() and t.isprintable() and t == t.strip() for kv in headers.items() for t in kv):
            raise ValueError("invalid headers")
        return McpServerConfig(url=url, headers=headers)
    if kind != "stdio":
        raise ValueError("sse transport is not supported" if kind == "sse" else "unknown transport type")
    command, args = spec.get("command"), spec.get("args") or []
    if not isinstance(command, str) or not command:
        raise ValueError("invalid command")
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError("invalid args")
    return McpServerConfig(command=command, args=args, env=_pairs(spec.get("env"), "env"), cwd=str(cwd))


def _notice(name: str, reason: str) -> str:
    return f"k3code: MCP server {name[:80]!r} is not available: {reason}."


class SessionMcp:
    """One session's client-supplied servers. ``manager`` holds them; an entry it cannot run is only reported."""

    def __init__(self, raw: object, cwd: Path) -> None:
        if raw is not None and not isinstance(raw, list):
            raise ValueError("mcpServers must be a list")
        servers: dict[str, McpServerConfig] = {}
        self._notices: list[str] = []  # not told to the client yet
        for i, spec in enumerate(raw or [], 1):
            name = spec.get("name") if isinstance(spec, dict) else None
            if not isinstance(name, str) or not name.strip():
                self._notices.append(_notice(f"#{i}", "it has no name"))
                continue
            try:
                if mcp_safe(name) in map(mcp_safe, servers):  # their tools would get the same names
                    raise ValueError("another server has this name")
                servers[name] = _config(spec, cwd)
            except ValueError as e:
                self._notices.append(_notice(name, str(e)))
        self.manager = McpManager(servers)
        #: the MCP tools mcp_tool_search loaded: still callable in the session's next turn (ToolRegistry)
        self.activated: dict[str, Any] = {}
        self._started = False
        self._connected: set[str] = set()  # connected at some time: a failure since then is a server that died
        self._restarted: set[str] = set()  # had its one restart
        self._told: set[str] = set()

    async def connect(self) -> str:
        """Before each turn: start the servers (the first time, waiting until each one is ready or failed), restart
        one that died, once per session. Returns what to tell the user, "" when there is nothing new."""
        if self._started:
            died = [s.name for s in self._failed() if s.name in self._connected - self._restarted]
            await asyncio.gather(*(self.manager.restart(name) for name in died))
            self._restarted.update(died)
        else:
            await self.manager.ensure_started()
            self._started = True
        self._connected.update(s.name for s in self.manager.states() if s.status == "connected")
        for s in self._failed():
            if s.name not in self._told:
                self._told.add(s.name)
                kind = s.error.partition(":")[0]  # the exception's type: its text can quote the URL
                self._notices.append(_notice(s.name, _REASONS.get(kind, kind)))
        text, self._notices = "\n".join(self._notices), []
        return text

    def _failed(self) -> list[McpServerState]:
        return [s for s in self.manager.states() if s.status == "failed"]

    async def close(self) -> None:
        await self.manager.close()
