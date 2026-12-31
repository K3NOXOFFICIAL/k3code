"""``k3code acp``: k3code as an Agent Client Protocol (ACP) agent on stdio.

An ACP client (an editor, an app such as Omnibot, the panes ACP client) starts ``k3code acp`` and speaks
newline-delimited JSON-RPC 2.0 on its stdin/stdout:

    initialize                  client to agent: protocol version and capabilities
    session/new                 client to agent: opens a conversation in ``cwd``; answers with a sessionId
    session/load, session/resume  client to agent: opens a conversation of an earlier process again (k3code.acp_store);
                                load also replays it as session/update notifications
    session/set_config_option   client to agent: changes one setting of the session; a running turn uses a new model or
                                reasoning effort from its next model request (the rule: k3code.acp_settings)
    session/prompt              client to agent: one turn; answers with a stopReason once the turn ends; an active /goal
                                runs its next turns in the same request (k3code.acp_goal)
    session/cancel              client to agent, notification: stops the running turn ("cancelled")
    _session/steering           client to agent, extension: adds a message to the running turn; answered once the turn
                                has taken it, or with an error when it never did
    session/update              agent to client, notification: message chunks, tool calls and their results, and the
                                slash commands of a new session (see k3code.acp_commands)
    session/request_permission  agent to client, request: a tool call the permission engine says to ask about
    elicitation/create          agent to client, request: the model's questions as a form (see k3code.acp_ask), only to
                                a client that declared ``clientCapabilities.elicitation.form``
    $/cancel_request            agent to client, notification: a form nobody has to answer any more

stdout carries the protocol only: anything else the process prints goes to stderr. A call the engine would ask about
is put to the client; nothing is approved without its answer, and a turn that is cancelled denies what it was asking.
In auto mode the permission classifier (k3code.permissions.classifier) decides on the calls only that mode allows, MCP
calls too; the client is asked about each one the classifier gives no verdict on, and about all when it is off.

A client that declares the formats it renders gets them named in the system prompt (see k3code.acp_render).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from k3code.acp_mcp import SessionMcp
    from k3code.acp_settings import RunningTurn, SessionSettings
    from k3code.acp_store import AcpStore

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
#: tool result text sent to the client in a tool_call_update (the transcript keeps all of it)
RESULT_CHARS = 4000
#: how long the model's questions wait for an answer; the gateway's APPROVAL_TIMEOUT_S
ANSWER_TIMEOUT_S = 1800.0

#: ACP ToolKind of k3code's tools; anything else is "other"
_KINDS = {
    "read": "read",
    "write": "edit",
    "edit": "edit",
    "multi_edit": "edit",
    "bash": "execute",
    "grep": "search",
    "glob": "search",
    "ls": "search",
    "web_fetch": "fetch",
    "web_search": "fetch",
    "task": "think",
}

#: permission options offered to the client, and the k3code approval choice each one stands for
PERMISSION_OPTIONS = [
    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
    {"optionId": "allow_session", "name": "Allow for this session", "kind": "allow_always"},
    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
]
_CHOICE = {"allow_once": "once", "allow_session": "session", "reject_once": "deny"}


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


#: ChainExhausted.last_reason -> ``data.failureKind`` of the error answer to a prompt
_FAILURE_KINDS = {
    "auth": "provider_authentication_failed",
    "quota": "provider_quota_exceeded",
    "rate_limit": "provider_rate_limited",
    "bad_request": "provider_request_rejected",
    "ssl_cert": "provider_tls_certificate_failure",
    "timeout": "provider_request_timeout",
    "network": "provider_service_unavailable",
    "server": "provider_service_unavailable",
}


def turn_failure(exc: Exception) -> RpcError:
    """The error answer of a turn that failed. As a reply with "end_turn" the client would take it for finished work
    and could neither continue the task nor use another provider."""
    from k3code.errors import AllProvidersUnreachable, ChainExhausted

    reason = "network" if isinstance(exc, AllProvidersUnreachable) else None
    if isinstance(exc, ChainExhausted):
        reason = exc.last_reason
    kind = _FAILURE_KINDS.get(reason or "")
    data: dict[str, Any] | None = {"failureKind": kind, "reason": reason} if kind else None
    if data and (retry_after := getattr(exc, "retry_after", None)):
        data["retryAfter"] = round(retry_after)
    return RpcError(-32603, f"k3code: {type(exc).__name__}: {exc}", data)


def tool_kind(name: str) -> str:
    return _KINDS.get(name, "other")


def tool_title(name: str, args: dict[str, Any]) -> str:
    """A short line for the client's tool card: the command, path or pattern when the call has one."""
    for key in ("command", "file_path", "path", "pattern", "url", "query", "description"):
        value = args.get(key)
        if isinstance(value, str) and value:
            return f"{name}: {value.splitlines()[0][:120]}"
    return name


def prompt_text(blocks: list[dict[str, Any]]) -> str:
    """The user's turn as text: text blocks as they are, resources and links as references k3code's tools can open."""
    parts: list[str] = []
    for block in blocks or []:
        kind = block.get("type")
        if kind == "text":
            parts.append(str(block.get("text", "")))
        elif kind == "resource_link":
            parts.append(f"[file: {block.get('uri', '')}]")
        elif kind == "resource":
            res = block.get("resource") or {}
            if "text" in res:
                parts.append(f'<file uri="{res.get("uri", "")}">\n{res["text"]}\n</file>')
            else:
                parts.append(f"[file: {res.get('uri', '')}]")
    return "\n\n".join(p for p in parts if p)


#: What the permission classifier sees of an attachment: neither its content nor its name, both are someone else's text
ATTACHMENT_MARK = "[attached file]"
#: ``_meta`` key of a text block. False: the client wrote the block, not the user (a summary, its own instructions)
TYPED_META = "k3code/typed"
#: ``_meta`` key of a prompt. True: the client wrote it to go on with the work; none of it is the user's words
CONTINUES_META = "k3code/continues"


def typed_prompt(blocks: list[dict[str, Any]]) -> str:
    """:func:`prompt_text` for the permission classifier: the text blocks, and a mark where something was attached.

    A text block the client marks with TYPED_META false is left out. One it does not mark cannot be told apart from the
    user typing it, also when it holds a file's text: it counts as the user's words."""
    parts: list[str] = []
    for block in blocks or []:
        kind = block.get("type")
        if kind == "text":
            meta = block.get("_meta")
            if not isinstance(meta, dict) or meta.get(TYPED_META) is not False:
                parts.append(str(block.get("text", "")))
        elif kind in ("resource", "resource_link"):
            parts.append(ATTACHMENT_MARK)
    return "\n\n".join(p for p in parts if p)


def steering_text(blocks: Any) -> str:
    """The text of a ``_session/steering`` prompt; anything but text blocks is refused (it belongs in a prompt)."""
    if not isinstance(blocks, list) or not blocks:
        raise RpcError(-32602, "steering needs a prompt: a list of text blocks")
    texts = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "text":
            raise RpcError(-32602, "steering takes text blocks only; send anything else with session/prompt")
        text = block.get("text")
        if not isinstance(text, str) or not text.strip():
            raise RpcError(-32602, "empty steering text")
        texts.append(text)
    return "\n".join(texts)


@dataclass
class Steer:
    """One ``_session/steering`` message. ``settled``: None once a turn took it, else why it was discarded."""

    request_id: str
    text: str
    turn_id: str | None  # the client's name for the turn it joined
    settled: asyncio.Future[str | None]


@dataclass
class Session:
    id: str
    cwd: Path
    history: list[Any] = field(default_factory=list)
    #: /rename
    title: str = ""
    #: what the slash commands keep for the session, as a stored session's meta: output style, added folders, goal
    meta: dict[str, Any] = field(default_factory=dict, repr=False)
    task: asyncio.Task[Any] | None = None
    #: permission requests this session is waiting on (cancelled with the turn)
    pending: set[asyncio.Future[Any]] = field(default_factory=set)
    #: set by session/cancel: the running turn ends with stopReason "cancelled", however its runner returns
    cancelled: bool = False
    #: what the client can change with session/set_config_option; None: the server was given no settings
    settings: SessionSettings | None = None
    #: the running turn's model and effort, which session/set_config_option can change; None: no turn of the model runs
    running: RunningTurn | None = None
    #: the formats the client renders (k3code.acp_render), fixed for the session: they are part of its system prompt
    formats: tuple[str, ...] = ()
    #: auto mode's classifier verdicts (k3code.permissions.classifier); each turn builds its own permission state
    classifier_cache: dict[Any, tuple[str, str]] = field(default_factory=dict, repr=False)
    #: the MCP servers the client passed (k3code.acp_mcp); not in the repr, their env and headers are secrets
    mcp: SessionMcp | None = field(default=None, repr=False)
    #: the client's name for the latest turn (``_meta.hostTurnId`` of its prompt), when it gave one
    turn_id: str | None = None
    #: what the user typed of the current prompt (typed_prompt); the turn's text can hold more: files, a skill's prompt
    typed: str = ""
    #: the current prompt is the client's own (CONTINUES_META)
    continues: bool = False
    #: how an implicit goal ended in the current prompt (k3code.acp_goal), whose state is gone by then
    goal_end: dict[str, Any] | None = None
    #: why the loop ended the latest turn before its work was done (``AgentLoop.escalation_reason``); "": it did not
    stopped: str = ""
    #: steering messages the running turn has not taken yet
    steer_queue: list[Steer] = field(default_factory=list)
    #: every steering message that waits or was taken, by request id: a repeated request adds nothing
    steered: dict[str, Steer] = field(default_factory=dict)


class JsonRpcPeer:
    """One end of a newline-delimited JSON-RPC 2.0 connection, used by both the ACP server and the ACP client.

    ``write`` sends one encoded line; :meth:`handle_line` takes one received line. A request or notification
    ``foo/bar`` from the other end runs the subclass's ``on_foo_bar`` coroutine; a method without one is -32601.
    """

    def __init__(self, write: Callable[[bytes], None]) -> None:
        self._write = write
        self._next_id = 0
        self._calls: dict[int, asyncio.Future[Any]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    def send(self, msg: dict[str, Any]) -> None:
        self._write((json.dumps({"jsonrpc": "2.0", **msg}, ensure_ascii=False, default=str) + "\n").encode())

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self.send({"method": method, "params": params})

    async def call(self, method: str, params: dict[str, Any], *, withdraw: bool = False) -> Any:
        """A request to the other end; the answer arrives through :meth:`handle_line`. ``withdraw``: when the caller
        stops waiting (cancelled, timed out), tell the other end with ``$/cancel_request``."""
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._calls[rid] = fut
        try:
            self.send({"id": rid, "method": method, "params": params})
            return await fut
        except asyncio.CancelledError:
            if withdraw:
                self.notify("$/cancel_request", {"requestId": rid})
            raise
        finally:
            self._calls.pop(rid, None)

    def bad_message(self, code: int, message: str) -> None:
        """A received line that is not a JSON-RPC message: answered with an error that has no id."""
        self.send({"id": None, "error": {"code": code, "message": message}})

    def handle_line(self, line: bytes) -> None:
        text = line.strip()
        if not text:
            return
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            self.bad_message(-32700, "parse error")
            return
        if not isinstance(msg, dict):
            self.bad_message(-32600, "invalid request")
            return
        if "method" not in msg:  # an answer to one of our calls
            fut = self._calls.get(msg.get("id"))  # type: ignore[arg-type]
            if fut is not None and not fut.done():
                if (error := msg.get("error")) is not None:  # some peers send "error": null with a result
                    fut.set_exception(RpcError(error.get("code", -32000), error.get("message", "")))
                else:
                    fut.set_result(msg.get("result"))
            return
        task = asyncio.ensure_future(self._dispatch(msg))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _dispatch(self, msg: dict[str, Any]) -> None:
        method, params, rid = msg["method"], msg.get("params") or {}, msg.get("id")
        handler = getattr(self, "on_" + method.replace("/", "_"), None)
        try:
            if handler is None:
                raise RpcError(-32601, f"method not found: {method}")
            result = await handler(params)
            if rid is not None:
                self.send({"id": rid, "result": result if result is not None else {}})
        except RpcError as e:
            if rid is not None:
                data = {"data": e.data} if e.data else {}
                self.send({"id": rid, "error": {"code": e.code, "message": e.message, **data}})
        except Exception as e:  # noqa: BLE001 - one bad request must not end the connection
            logger.exception("ACP %s failed", method)
            if rid is not None:
                self.send({"id": rid, "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}})


class AcpServer(JsonRpcPeer):
    """One ACP connection. ``write`` sends one encoded line; ``runner`` runs one turn (see :func:`run_turn`).

    ``settings`` makes the settings of a new session; without it a session offers no config options."""

    def __init__(
        self,
        write: Callable[[bytes], None],
        runner: Callable[..., Any],
        settings: Callable[[], SessionSettings] | None = None,
        store: AcpStore | None = None,
    ) -> None:
        super().__init__(write)
        #: keeps the sessions on disk; None: they end with this process
        self.store = store
        self._runner = runner
        self._settings = settings
        self.sessions: dict[str, Session] = {}
        #: ids whose load or resume still runs: no turn and no second load may start in between
        self._reopening: set[str] = set()
        #: the client can show a form (``clientCapabilities.elicitation.form``)
        self.form_elicitation = False
        #: the formats the client renders, for new sessions (k3code.acp_render)
        self.formats: tuple[str, ...] = ()
        self.answer_timeout_s = ANSWER_TIMEOUT_S

    def update(self, session_id: str, update: dict[str, Any]) -> None:
        self.notify("session/update", {"sessionId": session_id, "update": update})

    async def serve(self, reader: asyncio.StreamReader) -> None:
        try:
            while line := await reader.readline():
                self.handle_line(line)
        finally:
            for task in list(self._tasks):
                task.cancel()
            with contextlib.suppress(Exception):
                await asyncio.gather(*self._tasks, return_exceptions=True)
            await asyncio.gather(*(s.mcp.close() for s in self.sessions.values() if s.mcp), return_exceptions=True)
            if self.store:
                await asyncio.to_thread(self.store.close)

    # -- methods ----------------------------------------------------------------------------------------------------

    async def on_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        from k3code._version import __version__
        from k3code.acp_goal import GOAL_META
        from k3code.acp_mcp import CAPABILITIES
        from k3code.acp_render import client_formats

        elicitation = (params.get("clientCapabilities") or {}).get("elicitation")
        # {} declares the form mode, null or absent does not
        self.form_elicitation = isinstance(elicitation, dict) and isinstance(elicitation.get("form"), dict)
        self.formats = client_formats(params.get("clientCapabilities"))
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "agentInfo": {"name": "k3code", "title": "k3code", "version": __version__},
            "agentCapabilities": {
                "loadSession": self.store is not None,
                **({"sessionCapabilities": {"resume": {}}} if self.store else {}),
                "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
                "mcpCapabilities": CAPABILITIES,
            },
            "authMethods": [],
            # autoClassifier: mode "auto" asks a classifier or the client, never neither, and TYPED_META is understood
            "_meta": {
                "steering": {"supported": True},
                "k3code/autoClassifier": True,
                "k3code/addProviders": True,
                GOAL_META: True,  # a prompt's answer carries the goal's state, and CONTINUES_META is understood
            },
        }

    async def on_authenticate(self, params: dict[str, Any]) -> dict[str, Any]:
        return {}  # keys come from the environment (K3CODE_<NAME>_API_KEY) or with on__k3code_providers_add

    async def on__k3code_providers_add(self, params: dict[str, Any]) -> dict[str, Any]:
        """Provider blocks that the client got after the launch, so a session can use one while others are running."""
        from k3code.acp_settings import add_providers

        if self._settings is None:
            raise RpcError(-32602, "this connection has no provider config")
        chosen = [s.settings for s in self.sessions.values() if s.settings]
        in_use = {m for settings in chosen for m in (settings.model, *settings.model_ids())}
        try:
            return {"added": add_providers(self._settings().config, params, in_use)}
        except ValueError as e:
            raise RpcError(-32602, str(e)) from None

    async def on_session_new(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._open_session(f"acp-{uuid.uuid4().hex[:12]}", params)
        return {"sessionId": session.id, **self._opened(session)}

    async def on_session_load(self, params: dict[str, Any]) -> dict[str, Any]:
        session = await self._reopen(params)
        for update in replay(session.history):
            self.update(session.id, update)
        return self._opened(session)

    async def on_session_resume(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._opened(await self._reopen(params))

    async def _reopen(self, params: dict[str, Any]) -> Session:
        sid = str(params.get("sessionId", ""))
        self._refuse_reopening(sid)
        open_now = self.sessions.get(sid)
        if open_now is not None and open_now.task is not None and not open_now.task.done():
            raise RpcError(-32000, "a turn is already running in this session")
        self._reopening.add(sid)
        try:
            return await self._replace(sid, open_now, params)
        finally:
            self._reopening.discard(sid)

    def _refuse_reopening(self, sid: str) -> None:
        if sid in self._reopening:
            raise RpcError(-32000, "this session is being opened")

    async def _replace(self, sid: str, open_now: Session | None, params: dict[str, Any]) -> Session:
        from k3code.acp_store import restore

        row = await self.store.load(sid) if self.store else None
        if row is None:
            raise RpcError(-32002, f"unknown session: {sid}")
        session = self._open_session(sid, {**params, "cwd": params.get("cwd") or row.cwd})
        restore(session, row)
        if open_now is not None:  # an option can have changed since the row was read
            session.settings = open_now.settings
        if open_now is not None and open_now.mcp is not None:
            await open_now.mcp.close()
        self.save(session)  # used now: the 30 days start again
        return session

    def save(self, session: Session, messages: list[Any] | None = None) -> None:
        """Queue the session for the disk; never waits, never fails."""
        if self.store:
            self.store.save(session, messages)

    def _open_session(self, sid: str, params: dict[str, Any]) -> Session:
        from k3code.acp_mcp import SessionMcp

        cwd = Path(params.get("cwd") or Path.cwd()).expanduser()
        if not cwd.is_dir():
            raise RpcError(-32602, f"cwd is not a directory: {cwd}")
        try:
            mcp = SessionMcp(params.get("mcpServers"), cwd.resolve())
        except ValueError as e:
            raise RpcError(-32602, str(e)) from None
        settings = self._settings() if self._settings else None
        session = Session(id=sid, cwd=cwd.resolve(), settings=settings, mcp=mcp, formats=self.formats)
        self.sessions[sid] = session
        return session

    def _opened(self, session: Session) -> dict[str, Any]:
        if session.settings is None:
            return {}
        # runs once this handler's answer is sent: a client knows the session only from then on
        asyncio.get_running_loop().call_soon(self._advertise_commands, session.id)
        return {"configOptions": session.settings.options()}

    def _advertise_commands(self, session_id: str) -> None:
        from k3code.acp_commands import available_commands

        self.update(
            session_id, {"sessionUpdate": "available_commands_update", "availableCommands": available_commands()}
        )

    async def on_session_set_config_option(self, params: dict[str, Any]) -> dict[str, Any]:
        """Change one setting of one session; the answer says when it applies (the rule: k3code.acp_settings)."""
        session = self._session(params)
        if session.settings is None:
            raise RpcError(-32602, "this session has no config options")
        config_id = str(params.get("configId", ""))
        try:
            session.settings.set(config_id, params.get("value"))
        except ValueError as e:
            raise RpcError(-32602, str(e)) from None
        idle = session.task is None or session.task.done()
        live = session.running is not None and session.running.take(config_id, session.settings)
        answer = {
            "configOptions": session.settings.options(),
            "_meta": {"k3code/appliesFrom": "next_step" if live else "next_turn"},
        }
        if self.store and self.store.has(session):  # a kill after the answer must not bring the old value back
            await self.store.saved(session, settings_only=not idle)
        return answer

    def _session(self, params: dict[str, Any]) -> Session:
        session = self.sessions.get(str(params.get("sessionId", "")))
        if session is None:
            raise RpcError(-32602, f"unknown session: {params.get('sessionId')}")
        return session

    async def on_session_prompt(self, params: dict[str, Any]) -> dict[str, Any]:
        self._refuse_reopening(str(params.get("sessionId", "")))
        session = self._session(params)
        if session.task is not None and not session.task.done():
            raise RpcError(-32000, "a turn is already running in this session")
        blocks = params.get("prompt") or []
        text = prompt_text(blocks)
        if not text.strip():
            raise RpcError(-32602, "empty prompt")
        from k3code.acp_goal import GOAL_META, goal_info, goal_manager, pause_goal

        session.cancelled = False
        meta = params.get("_meta") or {}
        session.continues = meta.get(CONTINUES_META) is True
        session.typed = "" if session.continues else typed_prompt(blocks)
        session.goal_end, before = None, goal_manager(session).state
        session.turn_id = meta.get("hostTurnId")
        session.task = asyncio.ensure_future(self._turn(session, text))
        try:
            stop = await session.task
        except asyncio.CancelledError:
            if asyncio.current_task() is not None and asyncio.current_task().cancelling():  # type: ignore[union-attr]
                raise  # the connection is closing, not the turn
            stop = "cancelled"
        except RpcError as e:
            if not session.cancelled:
                if goal := goal_info(session, before):
                    e.data = {**(e.data or {}), "goal": goal}
                raise
            stop = "cancelled"
        finally:
            if session.cancelled:
                pause_goal(self, session, "interrupted")
            self.save(session)
        if session.cancelled:
            stop = "cancelled"
        if self.store:
            await self.store.saved(session)
        goal = goal_info(session, before, refused=stop == "refusal")
        return {"stopReason": stop, **({"_meta": {GOAL_META: goal}} if goal else {})}

    async def _turn(self, session: Session, text: str) -> str:
        """A slash command is answered here (k3code.acp_commands); any other prompt is a turn of the runner,
        and while a /goal is active its next turns follow in the same request (k3code.acp_goal)."""
        from k3code.acp_goal import clear_stale_goal, goal_manager, next_goal_turn, start_implicit_goal

        clear_stale_goal(session, text)
        try:
            if session.settings is not None:
                from k3code.acp_commands import run_command

                prompt = await run_command(self, session, text)
                if prompt is None:
                    return "end_turn"
                if session.continues:
                    goal = goal_manager(session)
                    session.typed = goal.state.goal if goal.state and goal.is_active() else ""
                elif prompt == text:
                    start_implicit_goal(session, text)
                text = prompt
            while True:
                session.stopped = ""
                if self.store:
                    await self.store.saved(session)
                stop = await self._runner(self, session, text)
                if (prompt := await next_goal_turn(self, session, text, stop)) is None:
                    return stop
                text = prompt
        finally:
            session.running = None
            self._discard_steer(session, "the turn ended before it took this message; the message was discarded")

    async def on_session_cancel(self, params: dict[str, Any]) -> None:
        session = self.sessions.get(str(params.get("sessionId", "")))
        if session is None:
            return
        session.cancelled = True
        self._discard_steer(session, "the turn was cancelled before it took this message; the message was discarded")
        for fut in list(session.pending):
            if not fut.done():
                fut.cancel()
        if session.task is not None and not session.task.done():
            session.task.cancel()

    # -- steering ---------------------------------------------------------------------------------------------------

    async def on__session_steering(self, params: dict[str, Any]) -> dict[str, Any]:
        """Add a message to the running turn; never starts one. The answer waits until the turn has taken the message,
        so "injected" is only said of text the model gets."""
        session = self._session(params)
        meta = params.get("_meta") or {}
        if (meta.get("steering") or {}).get("idleBehavior") not in (None, "promptRequired"):
            raise RpcError(-32602, "unsupported steering idleBehavior")
        text = steering_text(params.get("prompt"))
        request_id = str(meta.get("requestId") or uuid.uuid4())
        steer = session.steered.get(request_id)
        if steer is not None and steer.text != text:
            raise RpcError(-32602, "this steering requestId was already used for another message")
        if steer is None:
            idle = session.task is None or session.task.done() or session.cancelled
            other_turn = session.turn_id is not None and meta.get("expectedTurnId") not in (None, session.turn_id)
            if idle or other_turn:  # text meant for an earlier turn must not join this one
                return {
                    "outcome": "promptRequired",
                    "reason": "noRunningTurn",
                    "sessionId": session.id,
                    "requestId": request_id,
                }
            steer = Steer(request_id, text, session.turn_id, asyncio.get_running_loop().create_future())
            session.steered[request_id] = steer
            session.steer_queue.append(steer)
        discarded = await asyncio.shield(steer.settled)  # a repeated request waits for the same one
        if discarded is not None:
            raise RpcError(-32000, discarded)
        turn = {"turnId": steer.turn_id} if steer.turn_id is not None else {}
        return {"outcome": "injected", "sessionId": session.id, **turn, "requestId": request_id}

    def take_steer(self, session: Session) -> list[str]:
        """``AgentLoop.take_steer``: the waiting messages, each shown to the client where it joins the conversation."""
        taken, session.steer_queue = session.steer_queue, []
        for steer in taken:
            self.update(
                session.id,
                {
                    "sessionUpdate": "user_message_chunk",
                    "messageId": f"{steer.request_id}-user",
                    "content": {"type": "text", "text": steer.text},
                    "_meta": {"steering": True, "requestId": steer.request_id},
                },
            )
            steer.settled.set_result(None)
        return [steer.text for steer in taken]

    def _discard_steer(self, session: Session, why: str) -> None:
        """Answer the messages no turn took with an error; their request ids may be used again."""
        dropped, session.steer_queue = session.steer_queue, []
        for steer in dropped:
            del session.steered[steer.request_id]
            steer.settled.set_result(why)

    # -- permission -------------------------------------------------------------------------------------------------

    async def ask_permission(self, session: Session, call_id: str, tool: str, args: dict[str, Any]) -> str:
        """Put a tool call to the client; returns k3code's approval choice (once | session | deny)."""
        req = asyncio.ensure_future(
            self.call(
                "session/request_permission",
                {
                    "sessionId": session.id,
                    "toolCall": {
                        "toolCallId": call_id,
                        "title": tool_title(tool, args),
                        "kind": tool_kind(tool),
                        "status": "pending",
                        "rawInput": args,
                    },
                    "options": PERMISSION_OPTIONS,
                },
            )
        )
        session.pending.add(req)
        try:
            answer = await req
        except (asyncio.CancelledError, RpcError):
            return "deny"
        finally:
            session.pending.discard(req)
        outcome = (answer or {}).get("outcome") or {}
        if outcome.get("outcome") != "selected":
            return "deny"
        return _CHOICE.get(str(outcome.get("optionId")), "deny")

    async def elicit(self, params: dict[str, Any]) -> Any:
        """Put a form to the client; its response, or RpcError (the client refused) or TimeoutError. The wait belongs
        to the turn: session/cancel ends both, and the request is withdrawn."""
        async with asyncio.timeout(self.answer_timeout_s):
            return await self.call("elicitation/create", params, withdraw=True)


# -- the k3code turn --------------------------------------------------------------------------------------------------


def make_runner(config: Any, permission_mode: Any, model: str | None) -> Callable[..., Any]:
    """The runner that drives k3code's AgentLoop for one ACP turn and streams it as session/update notifications."""

    async def run_turn(server: AcpServer, session: Session, text: str) -> str:
        from k3code import acp_ask, userhooks
        from k3code.acp_mcp import SessionMcp
        from k3code.acp_render import prompt_section
        from k3code.acp_settings import RunningTurn, SessionSettings
        from k3code.agent.loop import AgentLoop, ApprovalResult
        from k3code.cli import (
            _build_reliability,
            _close_providers,
            _cooldown_path,
            _reap_jobs,
            _resolve_model_specs,
            _use_model_key,
        )
        from k3code.config import load_user_section
        from k3code.context_budget import router_window, tool_output_chars
        from k3code.extratools import register_mcp_tools, register_skill_tool
        from k3code.permissions import PermissionMode
        from k3code.permissions.classifier import call_judge, classifier_settings, no_judge
        from k3code.permissions.state import PermissionState
        from k3code.prompting import base_prompt, build_system_prompt, prompt_profile
        from k3code.providers import make_providers
        from k3code.providers.effort import REASONING_EFFORT
        from k3code.providers.types import TYPED_KEY, normalize_tool_pairs
        from k3code.router import CooldownStore, Router, build_chain
        from k3code.routing.caller import ModelCaller
        from k3code.routing.tiers import TierRouters, router_options

        sid = session.id
        if model and (err := _use_model_key(config, model)):
            server.update(sid, _chunk(f"k3code: {err}"))
            return "refusal"
        settings = session.settings or SessionSettings.launch(config, permission_mode, model)
        cfg = settings.turn_config()
        running = session.running = RunningTurn(cfg, cfg.default_model, settings.effort)
        mcp = session.mcp or SessionMcp([], session.cwd)
        if notice := await mcp.connect():
            server.update(sid, _chunk(f"{notice}\n\n"))
        cooldowns = CooldownStore(path=_cooldown_path())
        made: dict[tuple[str, ...], list[Any]] = {}  # by block names: a model of another block needs its provider

        def providers_of(cfg: Any) -> list[Any]:
            names = tuple(p.name for p in cfg.providers)
            if names not in made:
                made[names] = make_providers(cfg.providers)
            return made[names]

        def make_router(cfg: Any) -> Router:
            chain = build_chain(providers_of(cfg), _resolve_model_specs(cfg))
            return Router(chain, cooldowns=cooldowns, **router_options(cfg))

        router = make_router(cfg)
        reliability = _build_reliability(cfg, session=sid)
        reliability.register_providers(router.chain)
        sent: set[str] = set()
        by_args: dict[str, str] = {}  # json of (tool, args) -> the call id the client knows it by

        def announce(call: Any) -> None:
            if call.id in sent:
                return
            sent.add(call.id)
            by_args[json.dumps([call.name, call.arguments], sort_keys=True, default=str)] = call.id
            server.update(sid, _tool_call(call))

        async def approve(tool: str, args: dict[str, Any], decision: Any) -> ApprovalResult:
            call_id = (
                by_args.get(json.dumps([tool, args], sort_keys=True, default=str)) or f"perm-{uuid.uuid4().hex[:8]}"
            )
            choice = await server.ask_permission(session, call_id, tool, args)
            return ApprovalResult(choice, "" if choice != "deny" else "rejected in the ACP client")

        loop = AgentLoop(
            router,
            system_prompt=build_system_prompt(
                base_prompt(prompt_profile(cfg)),
                cwd=session.cwd,
                config=cfg,
                session_meta=session.meta,
                session_id=sid,
                mcp=mcp.manager,
            )
            + prompt_section(session.formats),
            max_turns=cfg.max_turns,
            nudge_stalled=cfg.nudge_stalled_turns,
            permissions=PermissionState(
                mode=settings.mode,
                cwd=session.cwd,
                project_dir=session.cwd,
                add_dirs=list(session.meta.get("add_dirs") or []),
            ),
            headless=False,  # a person answers in the client: "ask" goes to approval_callback, not to a refusal
            approval_callback=approve,
            cwd=session.cwd,
            reliability=reliability,
            session=sid,
            tool_output_chars=tool_output_chars(cfg),
            context_window=router_window(cfg, router, cfg.default_model),
        )
        # auto mode's classifier: settings from the user's own config only (a project must not turn the check off)
        try:
            user_permissions = load_user_section("permissions") or {}
        except Exception:  # noqa: BLE001 - a config.yaml broken since the start keeps the default, as in the gateway
            user_permissions = {}
        classifier = classifier_settings(cfg, user_permissions)
        tiers = TierRouters(providers_of(cfg), cfg, cooldowns=cooldowns)
        loop.classify_call = (
            call_judge(
                ModelCaller(lambda _sid: tiers, cfg, None),
                classifier,
                session_id=sid,
                cache=session.classifier_cache,
                still_auto=lambda: loop.permission_mode is PermissionMode.AUTO,
            )
            if classifier.enabled
            else no_judge  # never None: the loop would run what only auto mode allowed without any check
        )
        register_skill_tool(loop.tools, session.cwd, list(cfg.skills.roots))
        loop.tools.keep_activated_in(mcp.activated)
        register_mcp_tools(loop.tools, mcp.manager)
        acp_ask.register(loop.tools, server, session)  # always: whether the client can show a form is decided per call
        loop.hooks = userhooks.load(session.cwd, sid)

        async def on_text(delta: str) -> None:
            server.update(sid, _chunk(delta))

        loop.on_text_delta = on_text
        loop.take_steer = lambda: server.take_steer(session)

        def follow_settings() -> None:
            nonlocal tiers
            server.save(session, loop.turn_messages)  # every step before this request is complete
            REASONING_EFFORT.set(running.effort)  # this turn's task only; read by the providers
            if running.follow(settings):
                switched = make_router(running.config)
                tiers = TierRouters(providers_of(running.config), running.config, cooldowns=cooldowns)
                reliability.register_providers(switched.chain)
                loop.use_router(switched, router_window(running.config, switched, running.model))

        loop.before_request = follow_settings
        running.fits = loop.fits_window

        def set_mode(mode: Any) -> None:
            loop.permission_mode = mode  # read for every call: the next one is decided in the new mode

        running.set_mode = set_mode
        try:
            await reliability.start()
            async for event in loop.run(
                text,
                model=None,
                max_tokens=cfg.max_tokens,
                temperature=cfg.temperature,
                history=session.history or None,
                prompt_meta={TYPED_KEY: session.typed} if session.typed != text else None,
            ):
                if event.type == "tool_call" and event.tool_call:
                    announce(event.tool_call)
                elif event.type == "done" and event.message is not None:
                    msg = event.message
                    if msg.role == "assistant":
                        for call in msg.tool_calls:
                            announce(call)
                        if event.usage and event.usage.prompt_tokens > 0:  # what the next request starts with
                            used = event.usage.prompt_tokens + event.usage.completion_tokens
                            server.update(
                                sid, {"sessionUpdate": "usage_update", "used": used, "size": settings.window()}
                            )
                    elif msg.role == "tool" and msg.tool_call_id:
                        server.update(sid, _tool_result(msg))
            session.stopped = loop.escalation_reason or ""
            return "max_turn_requests" if loop.escalation_reason == "max_turns" else "end_turn"
        except Exception as e:  # noqa: BLE001 - a provider failure ends the turn with an error, not a dead agent
            logger.exception("ACP turn failed")
            raise turn_failure(e) from e
        finally:
            kept = [m for m in (getattr(loop, "turn_messages", None) or []) if m.role != "system"]
            if kept:
                session.history = normalize_tool_pairs(kept)
            await _reap_jobs(sid)
            await reliability.stop()
            await _close_providers([p for providers in made.values() for p in providers])

    return run_turn


def _chunk(text: str) -> dict[str, Any]:
    return {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}


def _tool_call(call: Any) -> dict[str, Any]:
    return {
        "sessionUpdate": "tool_call",
        "toolCallId": call.id,
        "title": tool_title(call.name, call.arguments or {}),
        "kind": tool_kind(call.name),
        "status": "pending",
        "rawInput": call.arguments,
    }


def _tool_result(msg: Any) -> dict[str, Any]:
    body = msg.content if isinstance(msg.content, str) else json.dumps(msg.content, default=str)
    failed = body.lstrip().startswith(("Error: ", "{'error'", '{"error"'))
    return {
        "sessionUpdate": "tool_call_update",
        "toolCallId": msg.tool_call_id,
        "status": "failed" if failed else "completed",
        "content": [{"type": "content", "content": {"type": "text", "text": body[:RESULT_CHARS]}}],
    }


def replay(history: list[Any]) -> list[dict[str, Any]]:
    """A conversation as the updates a client got, or sent, while it ran."""
    out: list[dict[str, Any]] = []
    for msg in history:
        if msg.role == "tool":
            out.append(_tool_result(msg))
            continue
        text = msg.content if isinstance(msg.content, str) else json.dumps(msg.content, default=str)
        if text:
            out.append({**_chunk(text), **({"sessionUpdate": "user_message_chunk"} if msg.role == "user" else {})})
        out.extend(_tool_call(call) for call in msg.tool_calls)
    return out


async def _amain(runner: Callable[..., Any], settings: Callable[[], SessionSettings]) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=1 << 24)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    out = sys.__stdout__.buffer  # type: ignore[union-attr]

    def write(data: bytes) -> None:
        out.write(data)
        out.flush()

    from k3code.acp_store import AcpStore

    await AcpServer(write, runner, settings, AcpStore()).serve(reader)


def run_stdio(config: Any, permission_mode: Any, model: str | None) -> None:
    """Serve ACP on stdin/stdout until the client closes stdin."""
    from k3code.acp_settings import SessionSettings

    sys.stdout = sys.stderr  # stray prints must not corrupt the protocol stream
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    with contextlib.suppress(KeyboardInterrupt):
        runner = make_runner(config, permission_mode, model)
        asyncio.run(_amain(runner, lambda: SessionSettings.launch(config, permission_mode, model)))
