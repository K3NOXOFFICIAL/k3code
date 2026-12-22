"""An Agent Client Protocol (ACP) client: k3code drives another ACP agent over its stdin/stdout.

:class:`AcpClient` starts the agent, opens one session and runs turns in it:

    initialize                  client to agent: protocol version and client capabilities (no fs, no terminal)
    session/new                 client to agent: one session in an absolute ``cwd``, no MCP servers
    session/prompt              client to agent: one turn; collected into a :class:`TurnResult`
    session/cancel              client to agent, notification: stops the running turn
    session/update              agent to client, notification: message chunks and tool calls are collected
    session/request_permission  agent to client, request: answered through the ``permission`` callback

Any other request from the agent (``fs/*``, ``terminal/*``) is -32601: the client offers neither. ``authenticate`` is
never sent. A turn that outlives ``turn_timeout`` is cancelled; an agent that does not stop is killed with its process
group. An agent that exits ends the open turn with what it said so far; later calls raise :class:`AgentExited`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from k3code.acp import PROTOCOL_VERSION, JsonRpcPeer
from k3code.redact import drop_values, scrub_text

logger = logging.getLogger(__name__)

#: ACP StopReason values; a turn ended by the client itself is "timeout" or "agent exited"
STOP_REASONS = ("end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled")
#: bytes of the agent's stderr kept for error messages
STDERR_TAIL = 4000
#: bytes of agent text and tool titles one turn collects; the rest is dropped and the result marked truncated
TURN_BUDGET = 1 << 20
CLIENT_CAPABILITIES = {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}

#: the option kinds a permission verdict may pick, in order of preference; "allow_always" is never picked
_KINDS = {"allow": ("allow_once",), "reject": ("reject_once", "reject_always")}
_CANCELLED = {"outcome": {"outcome": "cancelled"}}

Permission = Callable[[dict[str, Any]], Awaitable[str]]


class AcpError(Exception):
    """The agent could not be started or spoke a protocol version the client does not."""


class AgentExited(AcpError):
    """The agent process is gone (or the client was closed): no call can be answered any more."""


class TurnResult(NamedTuple):
    text: str
    #: titles of the tool calls the agent reported, in order
    tools: list[str]
    #: an ACP StopReason, or "timeout" / "agent exited"
    stop_reason: str
    #: the turn's text and tool titles passed the client's ``turn_budget``: what came after was dropped
    truncated: bool = False


class AcpClient(JsonRpcPeer):
    """One ACP agent. ``write`` sends one encoded line (default: the agent's stdin, once :meth:`start` ran);
    ``permission`` answers the agent's permission requests with "allow" or "reject" (default: reject all)."""

    def __init__(
        self,
        *,
        write: Callable[[bytes], None] | None = None,
        permission: Permission | None = None,
        turn_timeout: float = 1800,
        init_timeout: float = 30,
        cancel_grace: float = 10,
        kill_grace: float = 5,
        line_limit: int = 1 << 24,
        turn_budget: int = TURN_BUDGET,
        secrets: Sequence[str] = (),
    ) -> None:
        super().__init__(write if write is not None else self._to_child)
        self._permission = permission
        self.turn_timeout = turn_timeout
        self.init_timeout = init_timeout
        self.cancel_grace = cancel_grace
        self.kill_grace = kill_grace
        self.line_limit = line_limit
        self.turn_budget = turn_budget
        #: exact values (the agent's resolved secrets) removed from its stderr tail before it reaches an error
        self._secrets = [s for s in secrets if s]
        self._left = turn_budget
        self._truncated = False
        self.proc: asyncio.subprocess.Process | None = None
        self.session_id: str | None = None
        self.agent_info: dict[str, Any] = {}
        self._readers: list[asyncio.Task[Any]] = []
        self._stderr = bytearray()
        self._exited: str | None = None
        self._cancelled = False
        self._text: list[str] = []
        self._tools: list[str] = []

    # -- lifecycle --------------------------------------------------------------------------------------------------

    async def start(
        self,
        command: str,
        args: Sequence[str] = (),
        *,
        env: dict[str, str] | None = None,
        cwd: str | Path | None = None,
    ) -> dict[str, Any]:
        """Spawn the agent in its own process group and initialize it; on failure the agent is reaped."""
        self.proc = await asyncio.create_subprocess_exec(
            command,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=cwd,
            start_new_session=True,
            limit=self.line_limit,
        )
        self._readers = [
            asyncio.ensure_future(self._read_stdout(self.proc.stdout)),  # type: ignore[arg-type]
            asyncio.ensure_future(self._read_stderr(self.proc.stderr)),  # type: ignore[arg-type]
        ]
        try:
            return await self.initialize()
        except BaseException:
            await self.close()
            raise

    async def initialize(self) -> dict[str, Any]:
        """The ACP handshake; :meth:`start` runs it, a caller with its own ``write`` runs it directly."""
        try:
            result = await asyncio.wait_for(
                self.call(
                    "initialize", {"protocolVersion": PROTOCOL_VERSION, "clientCapabilities": CLIENT_CAPABILITIES}
                ),
                self.init_timeout,
            )
        except TimeoutError:
            await self.close()
            raise AcpError(f"agent did not answer initialize within {self.init_timeout:g}s{self._tail()}") from None
        except AgentExited:
            await self.close()
            raise AgentExited(f"agent exited during initialize{self._tail()}") from None
        result = result if isinstance(result, dict) else {}
        version = result.get("protocolVersion")
        if version != PROTOCOL_VERSION:
            await self.close()
            raise AcpError(f"agent speaks ACP protocol version {version!r}, this client speaks {PROTOCOL_VERSION}")
        self.agent_info = result
        return result

    async def new_session(self, cwd: str | Path) -> str:
        try:
            result = await asyncio.wait_for(
                self.call("session/new", {"cwd": str(Path(cwd).resolve()), "mcpServers": []}), self.init_timeout
            )
        except TimeoutError:
            raise AcpError(f"agent did not answer session/new within {self.init_timeout:g}s{self._tail()}") from None
        self.session_id = str((result or {}).get("sessionId", ""))
        return self.session_id

    async def prompt(self, text: str) -> TurnResult:
        """One turn in the session; the agent's chunks and tool titles are collected until it answers."""
        if self._exited is not None:
            raise AgentExited(self._exited)
        if self.session_id is None:
            raise AcpError("no session: call new_session first")
        self._text, self._tools, self._cancelled = [], [], False
        self._left, self._truncated = self.turn_budget, False
        req = asyncio.ensure_future(
            self.call("session/prompt", {"sessionId": self.session_id, "prompt": [{"type": "text", "text": text}]})
        )
        try:
            done, _ = await asyncio.wait({req}, timeout=self.turn_timeout)
            if not done:
                await self._abort_turn(req)
                return self._result("timeout")
            try:
                answer = req.result()
            except AgentExited:
                return self._result("agent exited")
            return self._result(str((answer or {}).get("stopReason", "end_turn")))
        finally:
            if not req.done():
                req.cancel()
            await asyncio.gather(req, return_exceptions=True)

    def cancel(self) -> None:
        """Stop the running turn; permission requests from now on are answered "cancelled"."""
        self._cancelled = True
        if self.session_id is not None and self._exited is None:
            self.notify("session/cancel", {"sessionId": self.session_id})

    async def close(self) -> None:
        """End the agent: close its stdin, then SIGTERM and SIGKILL its process group if it lingers. Idempotent."""
        self._cancelled = True
        proc = self.proc
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), self.kill_grace)
            except TimeoutError:
                await self._terminate()
        if self._readers:
            _, pending = await asyncio.wait(self._readers, timeout=self.kill_grace)
            for task in pending:  # a grandchild may still hold the pipes open
                task.cancel()
            await asyncio.gather(*self._readers, return_exceptions=True)
        self._gone("client closed")
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    @property
    def stderr_tail(self) -> str:
        return scrub_text(drop_values(self._stderr.decode(errors="replace"), self._secrets))

    # -- JSON-RPC ---------------------------------------------------------------------------------------------------

    async def call(self, method: str, params: dict[str, Any]) -> Any:
        if self._exited is not None:
            raise AgentExited(self._exited)
        return await super().call(method, params)

    def bad_message(self, code: int, message: str) -> None:
        logger.warning("ACP agent sent a line that is not JSON-RPC (%s); skipped", message)

    async def on_session_update(self, params: dict[str, Any]) -> None:
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            if content.get("type") == "text":
                self._collect(self._text, str(content.get("text", "")))
        elif kind == "tool_call":
            self._collect(self._tools, str(update.get("title") or update.get("toolCallId") or "tool"))

    async def on_session_request_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._cancelled:
            return _CANCELLED
        verdict = "reject"
        if self._permission is not None:
            try:
                verdict = await self._permission(params)
            except Exception:  # noqa: BLE001 - a failing callback is a reject, never an allow
                logger.exception("ACP permission callback failed; rejecting")
                verdict = "reject"
        if self._cancelled:
            return _CANCELLED
        options = [o for o in params.get("options") or [] if isinstance(o, dict) and o.get("optionId") is not None]
        for kind in _KINDS["allow" if verdict == "allow" else "reject"]:
            for option in options:
                if option.get("kind") == kind:
                    return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
        return _CANCELLED

    # -- internals --------------------------------------------------------------------------------------------------

    def _to_child(self, data: bytes) -> None:
        stdin = self.proc.stdin if self.proc is not None else None
        if stdin is not None and not stdin.is_closing():
            stdin.write(data)

    async def _read_stdout(self, reader: asyncio.StreamReader) -> None:
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:
                    logger.warning("ACP agent sent a line over %d bytes; skipped", self.line_limit)
                    continue
                if not line:
                    break
                self.handle_line(line)
        finally:
            self._gone("agent exited")

    async def _read_stderr(self, reader: asyncio.StreamReader) -> None:
        while chunk := await reader.read(4096):
            self._stderr += chunk
            del self._stderr[:-STDERR_TAIL]

    def _gone(self, reason: str) -> None:
        """The agent can answer nothing more: every open call fails, later ones raise at once."""
        if self._exited is None:
            self._exited = reason
        for fut in list(self._calls.values()):
            if not fut.done():
                fut.set_exception(AgentExited(self._exited))

    async def _abort_turn(self, req: asyncio.Future[Any]) -> None:
        """A turn past its timeout: ask the agent to cancel it, and end the agent if it does not answer in time."""
        self.cancel()
        done, _ = await asyncio.wait({req}, timeout=self.cancel_grace)
        if not done:
            await self._terminate()

    async def _terminate(self) -> None:
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return
        _killpg(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), self.kill_grace)
        except TimeoutError:
            _killpg(proc.pid, signal.SIGKILL)
            await proc.wait()

    def _collect(self, into: list[str], text: str) -> None:
        """Keep ``text`` within the turn's byte budget; what does not fit is dropped and the turn marked truncated."""
        data = text.encode()
        if len(data) > self._left:
            self._truncated = True
            data = data[: self._left]
            text = data.decode(errors="ignore")
            if not text:
                return
        self._left -= len(data)
        into.append(text)

    def _result(self, stop_reason: str) -> TurnResult:
        text = "".join(self._text)
        if self._truncated:
            text += f"\n[truncated: the agent's output passed {self.turn_budget} bytes]"
        return TurnResult(text, list(self._tools), stop_reason, self._truncated)

    def _tail(self) -> str:
        tail = self.stderr_tail.strip()
        return f"; agent stderr:\n{tail}" if tail else ""


def _killpg(pgid: int, sig: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)
