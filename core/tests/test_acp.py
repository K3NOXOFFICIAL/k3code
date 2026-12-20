"""`k3code acp`: the ACP server's wire protocol, and one real agent turn driven through it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from k3code.acp import AcpServer, Session, make_runner, prompt_text, tool_kind, tool_title
from k3code.providers.types import Message, StreamEvent, ToolCall, Usage


class Client:
    """The client end: feeds lines to the server, collects what it sends, answers permission requests."""

    def __init__(self, runner: Any, answer: str | None = "allow_once") -> None:
        self.sent: list[dict[str, Any]] = []
        self.answer = answer  # optionId to select; None = leave the request unanswered
        self.asked: list[dict[str, Any]] = []
        self.server = AcpServer(self._recv, runner)
        self._next = 0
        self._waiting: dict[int, asyncio.Future[Any]] = {}

    def _recv(self, data: bytes) -> None:
        msg = json.loads(data)
        self.sent.append(msg)
        if msg.get("method") == "session/request_permission":
            self.asked.append(msg["params"])
            if self.answer is not None:
                outcome = {"outcome": "selected", "optionId": self.answer}
                line = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"outcome": outcome}})
                asyncio.get_running_loop().call_soon(self.server.handle_line, line.encode())
        elif "id" in msg and msg["id"] in self._waiting and "method" not in msg:
            self._waiting.pop(msg["id"]).set_result(msg)

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next += 1
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._waiting[self._next] = fut
        self.server.handle_line(
            json.dumps({"jsonrpc": "2.0", "id": self._next, "method": method, "params": params}).encode()
        )
        return await asyncio.wait_for(fut, 10)

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self.server.handle_line(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}).encode())

    def updates(self) -> list[dict[str, Any]]:
        return [m["params"]["update"] for m in self.sent if m.get("method") == "session/update"]


async def _echo_runner(server: AcpServer, session: Session, text: str) -> str:
    server.update(session.id, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})
    return "end_turn"


async def test_initialize_answers_protocol_version_and_info():
    c = Client(_echo_runner)
    res = (await c.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}}))["result"]
    assert res["protocolVersion"] == 1
    assert res["agentInfo"]["name"] == "k3code"
    assert res["authMethods"] == []


async def test_prompt_streams_chunks_and_ends_turn(tmp_path: Path):
    c = Client(_echo_runner)
    sid = (await c.request("session/new", {"cwd": str(tmp_path), "mcpServers": []}))["result"]["sessionId"]
    res = await c.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]})
    assert res["result"] == {"stopReason": "end_turn"}
    assert c.updates() == [{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hi"}}]


async def test_unknown_method_and_unknown_session_are_errors(tmp_path: Path):
    c = Client(_echo_runner)
    assert (await c.request("nope/nope", {}))["error"]["code"] == -32601
    res = await c.request("session/prompt", {"sessionId": "x", "prompt": [{"type": "text", "text": "hi"}]})
    assert res["error"]["code"] == -32602
    assert (await c.request("session/new", {"cwd": str(tmp_path / "missing")}))["error"]["code"] == -32602


async def test_parse_error_does_not_end_the_connection():
    c = Client(_echo_runner)
    c.server.handle_line(b"{not json\n")
    assert c.sent[-1]["error"]["code"] == -32700
    assert "result" in await c.request("initialize", {})


async def test_cancel_stops_a_running_turn(tmp_path: Path):
    started = asyncio.Event()

    async def slow(server: AcpServer, session: Session, text: str) -> str:
        started.set()
        await asyncio.sleep(30)
        return "end_turn"

    c = Client(slow)
    sid = (await c.request("session/new", {"cwd": str(tmp_path)}))["result"]["sessionId"]
    turn = asyncio.ensure_future(
        c.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "go"}]})
    )
    await started.wait()
    c.notify("session/cancel", {"sessionId": sid})
    assert (await turn)["result"] == {"stopReason": "cancelled"}


async def test_permission_unanswered_then_cancelled_is_a_deny(tmp_path: Path):
    got: list[str] = []

    async def asking(server: AcpServer, session: Session, text: str) -> str:
        got.append(await server.ask_permission(session, "c1", "bash", {"command": "rm -rf x"}))
        return "end_turn"

    c = Client(asking, answer=None)
    sid = (await c.request("session/new", {"cwd": str(tmp_path)}))["result"]["sessionId"]
    turn = asyncio.ensure_future(
        c.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "go"}]})
    )
    while not c.asked:
        await asyncio.sleep(0.01)
    assert c.asked[0]["toolCall"]["kind"] == "execute"
    assert {o["kind"] for o in c.asked[0]["options"]} == {"allow_once", "allow_always", "reject_once"}
    c.notify("session/cancel", {"sessionId": sid})
    assert (await turn)["result"] == {"stopReason": "cancelled"}
    assert got in ([], ["deny"])  # never an allow


def test_helpers():
    assert tool_kind("edit") == "edit" and tool_kind("whatever") == "other"
    assert tool_title("bash", {"command": "ls -la\nmore"}) == "bash: ls -la"
    text = prompt_text(
        [
            {"type": "text", "text": "fix it"},
            {"type": "resource", "resource": {"uri": "file:///a.py", "text": "x = 1"}},
            {"type": "resource_link", "uri": "file:///b.py", "name": "b.py"},
        ]
    )
    assert "fix it" in text and "x = 1" in text and "file:///b.py" in text


# -- one real turn: the agent loop, the permission engine and a scripted provider ------------------------------------


class _ScriptedProvider:
    def __init__(self, turns: list[list[StreamEvent]]) -> None:
        self.turns = turns
        self.calls = 0
        self.name = "fake"
        self.base_url = "https://fake.test"

    async def stream(self, messages, tools, model, *, max_tokens=8192, temperature=None):
        events = self.turns[self.calls] if self.calls < len(self.turns) else []
        self.calls += 1
        for e in events:
            yield e

    async def aclose(self) -> None:
        pass


def _write_turns(path: Path) -> list[list[StreamEvent]]:
    call = ToolCall(id="call_w", name="write", arguments={"path": str(path), "content": "hello\n"})
    return [
        [
            StreamEvent(type="tool_call", tool_call=call),
            StreamEvent(type="done", message=Message(role="assistant", content=None, tool_calls=[call]), usage=Usage()),
        ],
        [
            StreamEvent(type="text_delta", text="done"),
            StreamEvent(type="done", message=Message(role="assistant", content="done", tool_calls=[]), usage=Usage()),
        ],
    ]


@pytest.mark.parametrize(("answer", "written"), [("allow_once", True), ("reject_once", False)])
async def test_real_turn_asks_the_client_before_a_write(tmp_path: Path, monkeypatch, answer: str, written: bool):
    import k3code.cli
    import k3code.providers
    from k3code.config import load_config
    from k3code.permissions import PermissionMode

    target = tmp_path / "out.txt"
    provider = _ScriptedProvider(_write_turns(target))
    monkeypatch.setattr(k3code.providers, "make_providers", lambda _cfg: [provider])
    monkeypatch.setattr(k3code.cli, "_resolve_model_specs", lambda _cfg: [["fake-model"]])
    config = load_config(project_dir=tmp_path)

    c = Client(make_runner(config, PermissionMode("default"), None), answer=answer)
    sid = (await c.request("session/new", {"cwd": str(tmp_path)}))["result"]["sessionId"]
    res = await c.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "write it"}]})

    assert res["result"] == {"stopReason": "end_turn"}
    assert len(c.asked) == 1 and c.asked[0]["toolCall"]["toolCallId"] == "call_w"
    assert target.exists() is written
    ups = c.updates()
    assert any(u["sessionUpdate"] == "tool_call" and u["toolCallId"] == "call_w" and u["kind"] == "edit" for u in ups)
    final = [u for u in ups if u["sessionUpdate"] == "tool_call_update"]
    assert final and final[-1]["status"] == ("completed" if written else "failed")
    assert any(u["sessionUpdate"] == "agent_message_chunk" and u["content"]["text"] == "done" for u in ups)
    assert c.server.sessions[sid].history  # the next prompt continues this conversation
