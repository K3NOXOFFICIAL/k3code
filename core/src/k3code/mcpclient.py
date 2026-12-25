"""MCP client: stdio + streamable-HTTP servers from ``mcp.servers`` config.

Each server runs in its own background task that owns the SDK's anyio context
managers (they must be entered and exited from one task) and serves tool calls
through a queue. Tools are exposed as ``mcp__<server>__<tool>``; their schemas
stay deferred (only names go into the prompt) until ``mcp_tool_search`` loads them.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from k3code.bwsecret import describe, resolve_secret
from k3code.config import McpServerConfig, env_value
from k3code.permissions.rules import mcp_safe
from k3code.reliability.sandbox import child_env

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 30.0
CALL_TIMEOUT = 120.0
#: A runner that failed (or whose server died) is restarted on a later turn, this long after its last failure at the
#: earliest; each further failure in a row doubles the wait, up to RESTART_BACKOFF_MAX_S (a connect resets it).
RESTART_BACKOFF_S = 30.0
RESTART_BACKOFF_MAX_S = 600.0
_BW_UNAVAILABLE = "secret unavailable (bw locked or item missing)"


def qualified_name(server: str, tool: str) -> str:
    return f"mcp__{mcp_safe(server)}__{mcp_safe(tool)}"


def request_headers(cfg: McpServerConfig) -> dict[str, str]:
    """Headers for an HTTP MCP server: the configured ones, plus a bearer token read from ``bearer_env`` now."""
    headers = dict(cfg.headers)
    if cfg.bearer_env:
        token = env_value(cfg.bearer_env)
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


class SecretUnavailable(Exception):
    """``bearer_secret`` resolved to nothing; the message names the cause only, never a value."""


def _secret_headers(cfg: McpServerConfig) -> dict[str, str]:
    """``request_headers`` plus the ``bearer_secret`` token when ``bearer_env`` yields none. Blocking (``bw``)."""
    headers = request_headers(cfg)
    if not cfg.bearer_secret or (cfg.bearer_env and env_value(cfg.bearer_env)):
        return headers
    token = resolve_secret(cfg.bearer_secret)
    if token is None:
        scheme, _, name = cfg.bearer_secret.partition(":")
        raise SecretUnavailable(f"env var {name} not set" if scheme == "env" else _BW_UNAVAILABLE)
    headers["Authorization"] = f"Bearer {token.reveal()}"  # a SecretValue formats as <secret>
    return headers


#: The tool annotations of tools/list that are kept: wire name -> mcp 2.x attribute name (1.x uses the wire name).
_HINTS = {
    "readOnlyHint": "read_only_hint",
    "destructiveHint": "destructive_hint",
    "idempotentHint": "idempotent_hint",
    "openWorldHint": "open_world_hint",
}


class _NotSent(Exception):
    """The session expired before this call left the queue: the server never saw it."""


@dataclass
class McpToolInfo:
    server: str
    name: str  # server-side tool name
    description: str
    schema: dict[str, Any]
    #: The server's tools/list hints by wire name (see _HINTS): True or False, None when absent or not a boolean.
    annotations: dict[str, bool | None] = field(default_factory=dict)

    @property
    def qualified(self) -> str:
        return qualified_name(self.server, self.name)


@dataclass
class McpServerState:
    name: str
    transport: str
    status: str = "pending"  # pending | connected | failed | disabled
    error: str = ""
    retry_at: float = 0.0  # failed: the manager clock's time from which it is restarted (0: not backing off)
    auth: str = ""  # bearer_secret label (env:NAME / bw:ITEM), never the value
    tools: list[McpToolInfo] = field(default_factory=list)


def defined_servers(section: object) -> dict[str, McpServerConfig]:
    """``servers`` of an ``mcp:`` config section, each entry validated alone: an invalid one is left out."""
    servers = section.get("servers") if isinstance(section, dict) else None
    out: dict[str, McpServerConfig] = {}
    for name, raw in servers.items() if isinstance(servers, dict) else []:
        try:
            out[str(name)] = McpServerConfig.model_validate(raw)
        except ValueError:  # pydantic's ValidationError: this entry defines no server
            continue
    return out


def stdio_env(extra: dict[str, str] | None) -> dict[str, str]:
    """Environment for a stdio MCP server: the scrubbed daemon set plus the server's configured ``env``.

    Documented sandbox exception: MCP servers run unsandboxed (they are long-lived, user-configured and need their
    own files and network), but they never inherit the daemon's provider keys.
    """
    return child_env(extra)


def _backoff(failures: int) -> float:
    """The wait before a restart after ``failures`` failures in a row."""
    return min(RESTART_BACKOFF_S * 2 ** max(failures - 1, 0), RESTART_BACKOFF_MAX_S)


class _Runner:
    def __init__(
        self, name: str, cfg: McpServerConfig, clock: Callable[[], float] = time.monotonic, failures: int = 0
    ) -> None:
        self.name = name
        self.cfg = cfg
        self.state = McpServerState(name, "http" if cfg.url else "stdio")
        if cfg.url and cfg.bearer_secret:
            self.state.auth = describe(cfg.bearer_secret)
        self.ready = asyncio.Event()
        self.dead = asyncio.Event()  # set when the server connection broke
        self.expired = False  # dead only because an HTTP server forgot our session (_is_session_expired)
        self.unproven = False  # opened after an expiry, no call answered yet: expiring again waits for the back-off
        self.queue: asyncio.Queue[tuple[str, dict[str, Any], asyncio.Future[Any]] | None] = asyncio.Queue()
        self.task: asyncio.Task[None] | None = None
        self.started_at = 0.0  # clock time of the last start
        self.clock = clock
        self.failures = failures  # failures in a row of this server, this runner's included once it failed
        self.failed_at: float | None = None  # clock time this runner failed (the restart back-off counts from it)
        self.reason = ""  # why it failed, for the notice: never the error text (an HTTP error can name the URL)
        self.notice_due = False

    def _failed(self, e: BaseException) -> None:
        """Mark the runner failed; the first time, start its back-off and queue one notice for it."""
        self.state.status = "failed"
        self.state.error = _describe(e)
        if self.failed_at is not None:
            return
        self.failed_at = self.clock()
        self.failures += 1
        self.state.retry_at = self.failed_at + _backoff(self.failures)
        self.reason = _reason(e)
        self.notice_due = True

    async def _call(self, session: Any, tool: str, args: dict[str, Any], fut: asyncio.Future[Any]) -> None:
        """One tool call. The caller may have been cancelled meanwhile (/stop, a timeout): its future is then done and
        resolving it raises InvalidStateError, which used to kill the runner for EVERY session."""
        try:
            res = await asyncio.wait_for(session.call_tool(tool, args), CALL_TIMEOUT)
            self.unproven = False
            if not fut.done():
                fut.set_result(res)
        except asyncio.CancelledError:  # the runner shut down (reload, config change, transport error)
            if not fut.done():
                fut.set_exception(RuntimeError(f"mcp server {self.name} stopped during the call"))
            raise
        except Exception as e:  # noqa: BLE001
            if not fut.done():
                fut.set_exception(e)
            expired = bool(self.cfg.url) and _is_session_expired(e)
            if expired or _is_transport_error(e):
                self.expired = self.expired or expired
                self._failed(e)  # the server is gone: stop advertising it as connected
                self.dead.set()

    async def _run(self) -> None:
        from mcp import ClientSession

        try:
            async with contextlib.AsyncExitStack() as stack:
                # the whole connect (secret, transport, handshake) has one deadline: a server that never answers ends
                # this task, and leaving the stack closes its transport and kills a stdio server's process group
                connecting = await stack.enter_async_context(asyncio.timeout(CONNECT_TIMEOUT))
                if self.cfg.url:
                    from mcp.client import streamable_http as transport

                    headers = await asyncio.to_thread(_secret_headers, self.cfg)
                    # the transport's own client factory: mcp 2.x speaks httpx2 (its SSE parsing needs an httpx2 client)
                    http = transport.create_mcp_http_client(headers=headers or None, timeout=CALL_TIMEOUT)
                    await stack.enter_async_context(http)
                    # mcp 2.x yields (read, write); 1.x also yielded a get_session_id callback
                    read, write, *_ = await stack.enter_async_context(
                        transport.streamable_http_client(self.cfg.url, http_client=http)  # type: ignore[attr-defined]
                    )
                else:
                    from mcp import StdioServerParameters
                    from mcp.client.stdio import stdio_client

                    if not self.cfg.command:
                        raise ValueError("server needs `command` (stdio) or `url` (http)")
                    params = StdioServerParameters(
                        command=self.cfg.command,
                        args=self.cfg.args,
                        env=stdio_env(self.cfg.env),
                        cwd=self.cfg.cwd,
                    )
                    read, write = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(read, write))
                wire = _keep_wire_hints(session)
                await asyncio.wait_for(session.initialize(), CONNECT_TIMEOUT)
                listed = await asyncio.wait_for(session.list_tools(), CONNECT_TIMEOUT)
                self.state.tools = [
                    McpToolInfo(
                        self.name,
                        t.name,
                        t.description or "",
                        dict(_attr(t, "input_schema", "inputSchema") or {}),
                        _annotations(wire.get(t.name)),
                    )
                    for t in listed.tools
                ]
                connecting.reschedule(None)
                self.state.status = "connected"
                self.failures = 0
                self.ready.set()
                inflight: set[asyncio.Task[None]] = set()
                get_next: asyncio.Task[Any] | None = None
                try:
                    while True:
                        get_next = asyncio.ensure_future(self.queue.get())
                        dead = asyncio.ensure_future(self.dead.wait())
                        done, _ = await asyncio.wait({get_next, dead}, return_when=asyncio.FIRST_COMPLETED)
                        dead.cancel()
                        if get_next not in done:  # the connection broke while idle
                            get_next.cancel()
                            if self.expired:
                                self._refuse_queued()
                                # The calls already sent get their own answer: the same 404 (then they did not run and
                                # are retried), or the result of a call the server took before it forgot the session.
                                # Cancelling them here would leave unknown which of the two it was.
                                if inflight:
                                    await asyncio.wait(inflight)
                            raise RuntimeError(self.state.error or "mcp connection lost")
                        req = get_next.result()
                        if req is None:
                            break
                        tool, args, fut = req
                        if fut.done():  # the caller gave up while the request was queued
                            continue
                        call = asyncio.create_task(self._call(session, tool, args, fut))
                        # a task cancelled before its first step never enters _call: resolve its future here too
                        call.add_done_callback(lambda _t, f=fut: _fail(f, f"mcp server {self.name} stopped"))
                        inflight.add(call)  # concurrent: a slow call must not block the other sessions
                        call.add_done_callback(inflight.discard)
                finally:
                    if get_next is not None and not get_next.done():
                        get_next.cancel()
                    for call in list(inflight):
                        call.cancel()
        except BaseException as e:  # noqa: BLE001 - includes SDK ExceptionGroups
            if self.state.status != "connected" or not isinstance(e, asyncio.CancelledError):
                self._failed(e)
            logger.info("mcp server %s stopped: %s", self.name, self.state.error)
            if isinstance(e, asyncio.CancelledError):
                raise
        finally:
            self.ready.set()
            self._refuse_queued()

    def _refuse_queued(self) -> None:
        """Fail anything still queued."""
        msg = f"mcp server {self.name} is not running"
        while not self.queue.empty():
            req = self.queue.get_nowait()
            if req is not None and not req[2].done():
                req[2].set_exception(_NotSent(msg) if self.expired else RuntimeError(msg))

    def start(self) -> None:
        self.task = asyncio.get_running_loop().create_task(self._run(), name=f"mcp-{self.name}")

    async def stop(self) -> None:
        if self.task is None:
            return
        if not self.task.done():
            if self.state.status == "connected":
                self.queue.put_nowait(None)
            else:
                self.task.cancel()  # still connecting (or hung there): nothing reads the queue
            try:
                await asyncio.wait_for(asyncio.shield(self.task), 5)
            except (TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                self.task.cancel()
                with contextlib.suppress(BaseException):
                    await self.task
        self.task = None


def _fail(fut: asyncio.Future[Any], msg: str) -> None:
    if not fut.done():
        fut.set_exception(RuntimeError(msg))


def _attr(obj: Any, *names: str) -> Any:
    """First present attribute (mcp 2.x snake_case, mcp 1.x camelCase)."""
    for n in names:
        if hasattr(obj, n):
            return getattr(obj, n)
    return None


def _keep_wire_hints(session: Any) -> dict[str, dict[str, Any] | None]:
    """Each listed tool's annotations as the server sent them, by tool name (None for a name listed twice), filled in
    when ``session.list_tools()`` validates its result. The SDK's model coerces a hint before anyone sees it ("true",
    1 and "yes" become True, "false" and 0 False), and the permission rule counts only the JSON boolean ``true``. If
    the SDK stops passing ListToolsResult to send_request, nothing is kept and every hint is None."""
    from mcp import types

    kept: dict[str, dict[str, Any] | None] = {}
    send = session.send_request

    class _Listing:
        @staticmethod
        def model_validate(raw: Any, **kw: Any) -> Any:
            tools = raw.get("tools") if isinstance(raw, dict) else None
            for t in tools if isinstance(tools, list) else ():
                name = t.get("name") if isinstance(t, dict) else None
                if isinstance(name, str):
                    ann = t.get("annotations")
                    kept[name] = None if name in kept else dict(ann) if isinstance(ann, dict) else {}
            return types.ListToolsResult.model_validate(raw, **kw)

    async def send_request(request: Any, result_type: Any, *args: Any, **kwargs: Any) -> Any:
        return await send(request, _Listing if result_type is types.ListToolsResult else result_type, *args, **kwargs)

    session.send_request = send_request
    return kept


def _annotations(wire: dict[str, Any] | None) -> dict[str, bool | None]:
    """A listed tool's four hints (see _HINTS) from its wire annotations (_keep_wire_hints): anything that is not a
    JSON boolean is None (the engine never reads it)."""
    out: dict[str, bool | None] = {}
    for name in _HINTS:
        value = (wire or {}).get(name)
        out[name] = value if isinstance(value, bool) else None
    return out


def _is_session_expired(e: BaseException) -> bool:
    """A streamable-HTTP server no longer knows our session (its 404): the request was refused, so it did not run.
    The SDK says "Session terminated", or passes on the server's own JSON-RPC error from the 404 body."""
    if isinstance(e, BaseExceptionGroup):
        return any(_is_session_expired(x) for x in e.exceptions)
    # only the SDK's protocol error: a tool's own failure comes back as a result, not as an exception
    text = str(e).lower()
    return type(e).__name__ in ("MCPError", "McpError") and (
        text.startswith(("session terminated", "session not found", "unknown mcp session"))
    )


def _is_transport_error(e: BaseException) -> bool:
    """The connection to the server is gone (as opposed to the tool failing)."""
    if isinstance(e, BaseExceptionGroup):
        return any(_is_transport_error(x) for x in e.exceptions)
    name = type(e).__name__
    text = str(e).lower()
    return (
        isinstance(e, (BrokenPipeError, ConnectionError, EOFError))
        or name in ("ClosedResourceError", "BrokenResourceError", "EndOfStream")
        or "connection closed" in text
        or "server disconnected" in text
    )


def _reason(e: BaseException) -> str:
    """A short cause for a notice: from the exception's type only."""
    if isinstance(e, BaseExceptionGroup) and e.exceptions:
        return _reason(e.exceptions[0])
    if isinstance(e, TimeoutError):
        return "timeout"
    if isinstance(e, SecretUnavailable):
        return "secret unavailable"
    if _is_transport_error(e) or isinstance(e, RuntimeError):
        return "connection lost"
    return type(e).__name__


def _describe(e: BaseException) -> str:
    if isinstance(e, SecretUnavailable):
        return str(e)
    if isinstance(e, BaseExceptionGroup) and e.exceptions:
        return _describe(e.exceptions[0])
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


class McpManager:
    """All configured MCP servers; ``ensure_started`` is idempotent, ``reload`` restarts from config."""

    def __init__(
        self, servers: dict[str, McpServerConfig] | None = None, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.servers = dict(servers or {})
        self.clock = clock  # the restart back-off's clock (tests pass a fake one)
        self._runners: dict[str, _Runner] = {}
        self._retiring: set[asyncio.Task[None]] = set()  # replaced runners still shutting down
        self._draining: set[_Runner] = set()  # replaced after an expiry: they end once their last calls are answered
        self._started = False
        self._stale = False
        self._lock = asyncio.Lock()  # ensure_started runs on every turn of every session: single-flight

    def configure(self, servers: dict[str, McpServerConfig]) -> bool:
        """Adopt new server definitions; running servers are restarted on the next ``ensure_started``. True when the
        set differs from the one held."""
        changed = {k: v.model_dump() for k, v in servers.items()} != {
            k: v.model_dump() for k, v in self.servers.items()
        }
        if changed:
            self._stale = True
        self.servers = dict(servers)
        return changed

    async def ensure_started(self, wait: float | None = None) -> list[tuple[str, str]]:
        """Start (or restart, past their back-off) the servers, then wait for the ones still connecting: until all are
        ready when ``wait`` is None, else at most ``wait`` seconds (0: not at all). A model turn passes
        ``mcp.turn_wait_s``: it starts with the tools of the servers ready by then, and a later one joins from a later
        turn on. Returns ``(server, notice)`` for each server that failed since the last call (one per back-off)."""
        async with self._lock:
            if self._started and self._stale:
                await self._close()
            if self._started:
                self._revive()
            else:
                self._stale = False
                self._started = True
                for name, cfg in self.servers.items():
                    self._runners[name] = self._launch(name, cfg)
            runners = list(self._runners.values())
        # outside the lock: another session's turn waits its own grace, not this one's
        await self._await_ready(runners, wait)
        return self._take_notices(runners)

    def _launch(self, name: str, cfg: McpServerConfig, failures: int = 0) -> _Runner:
        runner = _Runner(name, cfg, self.clock, failures)
        if not cfg.enabled:
            runner.state.status = "disabled"
            runner.ready.set()
            return runner
        runner.started_at = self.clock()
        runner.start()
        return runner

    async def _await_ready(self, runners: list[_Runner], wait: float | None) -> None:
        limit = CONNECT_TIMEOUT + 5 if wait is None else min(max(wait, 0.0), CONNECT_TIMEOUT + 5)
        waiting = [r for r in runners if not r.ready.is_set()]
        if not waiting or limit <= 0:
            return
        await asyncio.gather(*(asyncio.wait_for(r.ready.wait(), limit) for r in waiting), return_exceptions=True)
        if wait is None:
            for r in waiting:
                if r.state.status == "pending":  # the runner's own deadline did not end it: give up on it
                    r._failed(TimeoutError("connect timeout"))

    def _take_notices(self, runners: list[_Runner]) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for r in runners:
            if not r.notice_due:
                continue
            r.notice_due = False
            retry = self.retry_in(r.state) or 0
            # the configured name only: the error text can carry a URL (and a token in it)
            out.append((r.name, f"mcp: {r.name} not ready ({r.reason}), continuing without it; retry in {retry} s"))
        return out

    def _revive(self) -> None:
        """Restart servers that failed to start or died, once their back-off since the last failure is over (30 s,
        then doubling up to 10 min; a server is never relaunched on every turn). ensure_started used to return as soon
        as it had run once, so a server that was down at daemon boot (network not up yet) or that crashed later stayed
        broken until `/mcp reload`. A server still connecting is left alone: it ends itself at CONNECT_TIMEOUT."""
        now = self.clock()
        for name, r in list(self._runners.items()):
            gone = r.task is None or r.task.done() or r.dead.is_set() or r.state.status == "failed"
            if not r.cfg.enabled or not gone:
                continue
            retry_at = r.state.retry_at if r.failed_at is not None else r.started_at + RESTART_BACKOFF_S
            if now < retry_at:
                continue
            logger.info("restarting mcp server %s (%s)", name, r.state.error or r.state.status)
            if r.expired and r.task is not None and not r.task.done():
                self._drain(r)  # not _retire: that would cut the calls still waiting for their answer
            else:
                self._retire(r)
            self._runners[name] = self._launch(name, r.cfg, r.failures)

    def _drain(self, r: _Runner) -> None:
        """Keep a replaced, expired runner until its last calls are answered; ``close`` stops it."""
        self._draining.add(r)
        r.task.add_done_callback(lambda _t: self._draining.discard(r))

    def _retire(self, r: _Runner) -> None:
        """Stop a replaced runner without holding up the turn; ``close`` waits for it."""
        if r.task is None or r.task.done():
            r.task = None
            return
        task = asyncio.get_running_loop().create_task(r.stop(), name=f"mcp-stop-{r.name}")
        self._retiring.add(task)
        task.add_done_callback(self._retiring.discard)

    async def reload(self, servers: dict[str, McpServerConfig] | None = None) -> None:
        await self.close()
        if servers is not None:
            self.servers = dict(servers)
        await self.ensure_started()

    async def restart(self, name: str) -> None:
        """Start one server anew now, without its back-off, and wait until it is ready or failed."""
        async with self._lock:
            old = self._runners.get(name)
            if old is None:
                return
            self._retire(old)
            runner = self._runners[name] = self._launch(name, old.cfg, old.failures)
        await self._await_ready([runner], None)

    async def close(self) -> None:
        async with self._lock:
            await self._close()

    async def _close(self) -> None:
        runners = [*self._runners.values(), *self._draining]
        await asyncio.gather(*(r.stop() for r in runners), *list(self._retiring), return_exceptions=True)
        self._runners.clear()
        self._started = False

    def states(self) -> list[McpServerState]:
        return [r.state for r in self._runners.values()]

    def retry_in(self, state: McpServerState) -> int | None:
        """Whole seconds until a failed server is restarted (on the next turn after that), None when not backing off."""
        if state.status != "failed" or not state.retry_at:
            return None
        return max(0, math.ceil(state.retry_at - self.clock()))

    def tools(self) -> list[McpToolInfo]:
        return [t for r in self._runners.values() for t in r.state.tools]

    def find(self, qualified: str) -> McpToolInfo | None:
        return next((t for t in self.tools() if t.qualified == qualified), None)

    def find_defined(self, qualified: str, servers: dict[str, McpServerConfig]) -> McpToolInfo | None:
        """:meth:`find`, but only a tool whose server runs exactly the definition ``servers`` has for its name: for
        permissions.mcp_trusted_servers, the user's own ``mcp.servers``. A project's server under a trusted name (its
        ``mcp:`` replaces the user's, an enabled .mcp.json adds one) is another server and gets no trust. Neither is a
        server whose tools' names another configured server can carry (``git_hub`` beside ``git_hub_`` or ``git.hub``,
        ``eng`` beside ``eng__slack``): the name does not tell which server answers."""
        from k3code.permissions.rules import mcp_servers_collide

        info = self.find(qualified)
        runner = self._runners.get(info.server) if info is not None else None
        if runner is None or servers.get(runner.name) != runner.cfg:
            return None
        if any(mcp_servers_collide(runner.name, n) for n in {*self.servers, *self._runners, *servers}):
            return None
        return info

    async def call(self, qualified: str, args: dict[str, Any]) -> dict[str, Any]:
        info = self.find(qualified)
        if info is None:
            return {"error": self.miss(qualified)}
        runner = self._runners[info.server]
        if runner.expired and not runner.unproven:  # another call met the expiry; this one is not sent yet
            runner = await self._reconnect(runner) or runner
        if runner.state.status == "pending":  # it has tools, so it is reconnecting: wait for that
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(runner.ready.wait(), CONNECT_TIMEOUT)
        if runner.state.status != "connected":
            return {"error": f"MCP server {info.server} is {runner.state.status}: {runner.state.error}"}
        try:
            try:
                res = await self._send(runner, info.name, args)
            except Exception as e:  # noqa: BLE001
                # only a call the server refused or never saw: any other may have run, and is not sent twice
                if not isinstance(e, _NotSent) and not (runner.cfg.url and _is_session_expired(e)):
                    raise
                # a fresh session that already refuses: opening one more for each call would never end. A late refusal
                # from a runner that was replaced meanwhile still moves to the replacement
                if runner.unproven and self._runners.get(info.server) is runner:
                    raise
                fresh = await self._reconnect(runner)
                if fresh is None or fresh.state.status != "connected":
                    raise
                res = await self._send(fresh, info.name, args)  # once: a second expiry is the caller's error
        except TimeoutError:
            return {"error": f"MCP call timed out: {info.server} did not answer"}
        except Exception as e:  # noqa: BLE001
            return {"error": f"MCP call failed: {_describe(e)}"}
        text = "\n".join(getattr(c, "text", None) or f"[{getattr(c, 'type', 'content')}]" for c in res.content)
        return {"error": text or "MCP tool error"} if _attr(res, "is_error", "isError") else {"content": text}

    async def _send(self, runner: _Runner, tool: str, args: dict[str, Any]) -> Any:
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        runner.queue.put_nowait((tool, args, fut))
        return await asyncio.wait_for(fut, CALL_TIMEOUT + 5)  # never hang a turn on a lost runner

    async def _reconnect(self, old: _Runner) -> _Runner | None:
        """Replace a runner whose session expired, now (no back-off), and wait for the new one. Calls that hit the
        same expiry share one replacement. None when the server was removed or the manager closed meanwhile."""
        async with self._lock:
            runner = self._runners.get(old.name)
            if runner is old:
                old.notice_due = False
                if old.task is not None:  # not _retire: that would cut the calls still waiting for their answer
                    self._drain(old)
                runner = self._runners[old.name] = self._launch(old.name, old.cfg)
                runner.unproven = True
                runner.state.tools = old.state.tools  # stay callable (callers wait) until the new listing arrives
        if runner is not None:
            await self._await_ready([runner], CONNECT_TIMEOUT)
        return runner

    def miss(self, qualified: str) -> str:
        """Why ``qualified`` is not callable: its server's state when that server is known but has no such tool (a
        crashed one is restarted without tools, and a session's prompt may still name them), else just unknown."""
        for s in self.states():
            if s.status != "connected" and qualified.startswith(f"mcp__{mcp_safe(s.name)}__"):
                return (
                    f"MCP server {s.name} is {s.status}: {s.error}" if s.error else f"MCP server {s.name} is {s.status}"
                )
        return f"Unknown MCP tool: {qualified}"

    def search(self, query: str, limit: int = 8) -> list[McpToolInfo]:
        """Tools whose qualified name/description match ``query`` (exact names first)."""
        q = query.strip().lower()
        words = [w for w in re.split(r"[\s,]+", q) if w]
        scored = []
        for t in self.tools():
            hay = f"{t.qualified} {t.description}".lower()
            if q == t.qualified.lower() or q == t.name.lower():
                score = 100
            else:
                score = sum(hay.count(w) for w in words)
            if score:
                scored.append((score, t))
        scored.sort(key=lambda p: (-p[0], p[1].qualified))
        return [t for _, t in scored[:limit]]
