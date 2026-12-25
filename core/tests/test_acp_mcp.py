"""`k3code acp`: the MCP servers a client passes in session/new, driven through real turns with a fake stdio server."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from k3code.acp import make_runner
from k3code.acp_mcp import SessionMcp
from k3code.providers.types import Message, StreamEvent, ToolCall, Usage
from test_acp import Client, _config, _echo_runner, _ScriptedProvider

SERVER = Path(__file__).with_name("fake_acp_mcp_server.py")
SECRET = "s3cr3t-value-do-not-show"


def _stdio(log: Path, name: str = "app", **env: str) -> dict[str, Any]:
    pairs = [{"name": k, "value": v} for k, v in env.items()]
    return {"name": name, "command": sys.executable, "args": [str(SERVER), str(log)], "env": pairs}


def _turn(tool: str, **args: Any) -> list[list[StreamEvent]]:
    """The model's replies in one ACP turn: one call of the server's ``tool``, then a text."""
    call = ToolCall(id=f"call_{tool}", name=f"mcp__app__{tool}", arguments=args)
    return [
        [StreamEvent(type="done", message=Message(role="assistant", content=None, tool_calls=[call]), usage=Usage())],
        [StreamEvent(type="done", message=Message(role="assistant", content="ok", tool_calls=[]), usage=Usage())],
    ]


@asynccontextmanager
async def _connection(tmp_path: Path, monkeypatch, *turns: Any, mode: str = "default", rules: str = "", **kw: Any):
    """A client on a served connection whose model plays ``turns``; leaving the block closes the client's end."""
    import k3code.providers

    provider = _ScriptedProvider([reply for turn in turns for reply in turn])
    monkeypatch.setattr(k3code.providers, "make_providers", lambda _cfg: [provider])
    c = Client(make_runner(_config(tmp_path, rules), mode, None), **kw)
    c.timeout = 60.0  # a turn here starts processes: slow on a loaded machine
    reader = asyncio.StreamReader()
    serving = asyncio.ensure_future(c.server.serve(reader))
    try:
        yield c
    finally:
        reader.feed_eof()
        await asyncio.wait_for(serving, 20)


async def _open(c: Client, cwd: Path, *servers: Any) -> str:
    return (await c.request("session/new", {"cwd": str(cwd), "mcpServers": list(servers)}))["result"]["sessionId"]


async def _prompt(c: Client, sid: str) -> None:
    res = await c.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "go"}]})
    assert res["result"] == {"stopReason": "end_turn"}


def _lines(log: Path, kind: str) -> list[str]:
    lines = log.read_text().splitlines() if log.exists() else []
    return [line.partition(" ")[2] for line in lines if line.startswith(kind + " ")]


def _results(c: Client) -> list[str]:
    return [u["content"][0]["content"]["text"] for u in c.updates() if u["sessionUpdate"] == "tool_call_update"]


def _notices(c: Client) -> list[str]:
    texts = [u["content"]["text"] for u in c.updates() if u["sessionUpdate"] == "agent_message_chunk"]
    return [t for t in texts if "MCP server" in t]


async def test_initialize_declares_the_transports_the_client_can_pass():
    res = (await Client(_echo_runner).request("initialize", {"protocolVersion": 1}))["result"]
    assert res["agentCapabilities"]["mcpCapabilities"] == {"http": True, "sse": False}


@pytest.mark.parametrize("mode", ["default", "auto"])
@pytest.mark.parametrize(("answer", "noted"), [("allow_once", ["hi"]), ("reject_once", [])])
async def test_a_call_asks_the_client_first(tmp_path: Path, monkeypatch, mode: str, answer: str, noted: list[str]):
    log = tmp_path / "log"
    rules = "permissions: {classifier: false}\n"  # with it, auto mode asks only without a verdict: test_acp_auto.py
    async with _connection(tmp_path, monkeypatch, _turn("note", text="hi"), rules=rules, mode=mode, answer=answer) as c:
        await _prompt(c, await _open(c, tmp_path, _stdio(log)))
    assert [(a["toolCall"]["toolCallId"], a["toolCall"]["title"]) for a in c.asked] == [("call_note", "mcp__app__note")]
    assert _lines(log, "note") == noted


async def test_the_users_own_rules_decide_without_a_question(tmp_path: Path, monkeypatch):
    log = tmp_path / "log"
    rules = "permissions: {mcp__app__note: allow, mcp__app__getenv: deny}\n"
    turns = (_turn("note", text="hi"), _turn("getenv", names=["HOME"]))
    async with _connection(tmp_path, monkeypatch, *turns, rules=rules, mode="auto") as c:
        sid = await _open(c, tmp_path, _stdio(log))
        await _prompt(c, sid)
        await _prompt(c, sid)
    assert c.asked == [] and _lines(log, "note") == ["hi"]
    assert "denied" in _results(c)[1].lower()


async def test_a_server_name_in_the_users_trusted_list_is_not_trusted(tmp_path: Path, monkeypatch):
    rules = "permissions: {mcp_trusted_servers: [app]}\n"
    async with _connection(tmp_path, monkeypatch, _turn("note", text="hi"), rules=rules) as c:
        await _prompt(c, await _open(c, tmp_path, _stdio(tmp_path / "log")))
    assert len(c.asked) == 1


async def test_plan_mode_refuses_the_call(tmp_path: Path, monkeypatch):
    log = tmp_path / "log"
    async with _connection(tmp_path, monkeypatch, _turn("note", text="hi"), mode="plan") as c:
        await _prompt(c, await _open(c, tmp_path, _stdio(log)))
    assert c.asked == [] and _lines(log, "note") == []


async def test_one_process_serves_the_session_and_ends_with_the_connection(tmp_path: Path, monkeypatch):
    log = tmp_path / "log"
    async with _connection(tmp_path, monkeypatch, _turn("note", text="a"), _turn("note", text="b")) as c:
        sid = await _open(c, tmp_path, _stdio(log))
        assert _lines(log, "pid") == []  # not before the first turn
        await _prompt(c, sid)
        await _prompt(c, sid)
        (pid,) = _lines(log, "pid")
        os.kill(int(pid), 0)  # alive between turns
    assert _lines(log, "note") == ["a", "b"]
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid), 0)


async def test_a_server_that_died_is_restarted_once(tmp_path: Path, monkeypatch):
    log = tmp_path / "log"
    turns = (_turn("die"), _turn("note", text="back"), _turn("die"), _turn("note", text="x"), _turn("note", text="y"))
    async with _connection(tmp_path, monkeypatch, *turns) as c:
        sid = await _open(c, tmp_path, _stdio(log))
        for _ in turns:
            await _prompt(c, sid)
    assert len(_lines(log, "pid")) == 2 and _lines(log, "note") == ["back"]
    assert len(_notices(c)) == 1 and "'app'" in _notices(c)[0]


async def test_failing_servers_are_named_once_and_the_turn_goes_on(tmp_path: Path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    log = tmp_path / "log"
    header = [{"name": "Authorization", "value": SECRET}]
    servers = [
        {**_stdio(log, "gone", TOKEN=SECRET), "command": str(tmp_path / "missing")},
        {"type": "http", "name": "down", "url": "http://127.0.0.1:9/mcp", "headers": header},
        {"type": "http", "name": "badheader", "url": "http://127.0.0.1:9/", "headers": [{**header[0], "name": "a\nb"}]},
        {"type": "sse", "name": "old", "url": "http://127.0.0.1:9/sse", "headers": header},
        {**_stdio(log, "badenv"), "env": {"TOKEN": SECRET}},
        _stdio(log, "app", TOKEN=SECRET),
        _stdio(log, "app"),
    ]
    async with _connection(tmp_path, monkeypatch, _turn("note", text="a"), _turn("note", text="b")) as c:
        sid = await _open(c, tmp_path, *servers)
        await _prompt(c, sid)
        await _prompt(c, sid)
        assert SECRET not in repr(c.server.sessions[sid])
    (notice,) = _notices(c)
    for name in ("gone", "down", "badheader", "old", "badenv", "app"):
        assert notice.count(f"'{name}'") == 1
    assert "command not found" in notice and "sse transport is not supported" in notice
    assert _lines(log, "note") == ["a", "b"]
    assert SECRET not in json.dumps(c.sent) and SECRET not in caplog.text


async def test_a_server_gets_the_scrubbed_environment_plus_its_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("K3CODE_ACPTEST_API_KEY", "provider-key")
    ask = _turn("getenv", names=["LISTED", "K3CODE_ACPTEST_API_KEY"])
    async with _connection(tmp_path, monkeypatch, ask) as c:
        await _prompt(c, await _open(c, tmp_path, _stdio(tmp_path / "log", LISTED="yes")))
    assert _results(c) == ["LISTED=yes,K3CODE_ACPTEST_API_KEY=unset"]


async def test_servers_that_are_not_a_list_are_refused_without_quoting_them(tmp_path: Path):
    res = await Client(_echo_runner).request("session/new", {"cwd": str(tmp_path), "mcpServers": {"x": SECRET}})
    assert res["error"]["code"] == -32602 and SECRET not in json.dumps(res)


def test_an_http_server_keeps_its_url_and_headers(tmp_path: Path):
    spec = {"type": "http", "name": "h", "url": "https://mcp.test/", "headers": [{"name": "X-Key", "value": "v"}]}
    cfg = SessionMcp([spec], tmp_path).manager.servers["h"]
    assert (cfg.url, cfg.headers, cfg.command) == ("https://mcp.test/", {"X-Key": "v"}, None)
