"""AcpClient against a scripted ACP agent (tests/fixtures/fake_acp_agent.py) and against k3code's own AcpServer."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from k3code.acp import PERMISSION_OPTIONS, AcpServer, Session, _chunk
from k3code.acp_client import AcpClient, AcpError, AgentExited, TurnResult

FAKE = Path(__file__).parent / "fixtures" / "fake_acp_agent.py"


async def _client(script: str, tmp_path: Path, extra_env: dict[str, str] | None = None, **kw: Any) -> AcpClient:
    client = AcpClient(**{"cancel_grace": 0.1, "kill_grace": 0.2, **kw})
    env = {**os.environ, "FAKE_ACP_SCRIPT": script, **(extra_env or {})}
    await client.start(sys.executable, [str(FAKE)], env=env, cwd=tmp_path)
    await client.new_session(tmp_path)
    return client


async def test_handshake_sends_no_fs_no_terminal_and_never_authenticates(tmp_path: Path):
    client = await _client("probe", tmp_path)
    try:
        assert client.agent_info["protocolVersion"] == 1
        assert client.session_id == "fake-1"
        report = json.loads((await client.prompt("go")).text)
        assert report["caps"] == {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
        assert report["authenticated"] is False
        assert report["error"] == -32601  # fs/read_text_file is not offered
    finally:
        await client.close()


async def test_prompt_collects_text_and_tool_titles(tmp_path: Path):
    client = await _client("echo", tmp_path)
    try:
        assert await client.prompt("hello") == TurnResult("echo: hello", ["read: README.md"], "end_turn")
    finally:
        await client.close()


async def test_start_passes_env_and_cwd(tmp_path: Path):
    client = await _client("env", tmp_path, {"FAKE_ACP_VALUE": "v42"})
    try:
        assert json.loads((await client.prompt("x")).text) == {"value": "v42", "cwd": str(tmp_path.resolve())}
    finally:
        await client.close()


async def _permission_outcome(tmp_path: Path, permission: Any, options: str | None = None) -> dict[str, Any]:
    extra = {"FAKE_ACP_OPTIONS": options} if options else {}
    client = await _client("ask-permission", tmp_path, extra, permission=permission)
    try:
        return json.loads((await client.prompt("go")).text)["outcome"]
    finally:
        await client.close()


async def _allow(params: dict[str, Any]) -> str:
    return "allow"


async def _yes(params: dict[str, Any]) -> str:
    return "yes"


async def _boom(params: dict[str, Any]) -> str:
    raise RuntimeError("callback failed")


@pytest.mark.parametrize("permission", [None, _yes, _boom], ids=["default", "other-value", "exception"])
async def test_permission_rejects_unless_allowed(tmp_path: Path, permission: Any):
    outcome = await _permission_outcome(tmp_path, permission)
    assert outcome == {"outcome": "selected", "optionId": "opt-reject_once"}


async def test_permission_reject_falls_back_to_reject_always(tmp_path: Path):
    outcome = await _permission_outcome(tmp_path, None, "allow_once,reject_always")
    assert outcome == {"outcome": "selected", "optionId": "opt-reject_always"}


async def test_permission_allow_picks_allow_once(tmp_path: Path):
    outcome = await _permission_outcome(tmp_path, _allow)
    assert outcome == {"outcome": "selected", "optionId": "opt-allow_once"}


async def test_permission_allow_never_picks_allow_always(tmp_path: Path):
    outcome = await _permission_outcome(tmp_path, _allow, "allow_always,reject_once")
    assert outcome == {"outcome": "cancelled"}


async def test_permission_after_cancel_is_cancelled():
    sent: list[bytes] = []
    client = AcpClient(write=sent.append, permission=_allow)
    client.session_id = "s1"
    client.cancel()
    assert json.loads(sent[0]) == {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "s1"}}
    params = {"options": [{"optionId": "a", "kind": "allow_once"}]}
    assert await client.on_session_request_permission(params) == {"outcome": {"outcome": "cancelled"}}


async def test_initialize_timeout_reports_scrubbed_stderr_and_reaps(tmp_path: Path):
    client = AcpClient(init_timeout=0.5, kill_grace=0.2)
    with pytest.raises(AcpError, match="did not answer initialize") as err:
        await client.start(sys.executable, [str(FAKE)], env={**os.environ, "FAKE_ACP_SCRIPT": "mute"})
    assert "agent starting" in str(err.value)
    assert "hunter2hunter2" not in str(err.value)
    assert client.proc is not None and client.proc.returncode is not None


async def test_protocol_version_mismatch_is_an_error_and_closes(tmp_path: Path):
    client = AcpClient(kill_grace=0.2)
    with pytest.raises(AcpError, match="protocol version 99"):
        await client.start(sys.executable, [str(FAKE)], env={**os.environ, "FAKE_ACP_SCRIPT": "version"})
    assert client.proc is not None and client.proc.returncode is not None


async def test_turn_timeout_cancels_then_kills_the_process_group(tmp_path: Path):
    client = await _client("hang", tmp_path, turn_timeout=0.5)
    pid = client.proc.pid  # type: ignore[union-attr]
    result = await client.prompt("go")
    await client.close()
    assert result == TurnResult("thinking", [], "timeout")
    with pytest.raises(ProcessLookupError):  # SIGTERM was ignored: SIGKILL ended it, and it was reaped
        os.kill(pid, 0)


async def test_crash_mid_turn_keeps_partial_text_and_later_calls_raise(tmp_path: Path):
    client = await _client("crash", tmp_path)
    try:
        assert await client.prompt("go") == TurnResult("partial", [], "agent exited")
        with pytest.raises(AgentExited):
            await client.new_session(tmp_path)
        with pytest.raises(AgentExited):
            await client.prompt("again")
    finally:
        await client.close()


async def test_garbage_and_overlong_lines_are_skipped(tmp_path: Path):
    client = await _client("garbage", tmp_path, line_limit=8192)
    try:
        assert await client.prompt("go") == TurnResult("fine", [], "end_turn")
    finally:
        await client.close()


async def test_bad_message_is_not_answered():
    sent: list[bytes] = []
    client = AcpClient(write=sent.append)
    client.handle_line(b"this is not json\n")
    client.handle_line(b"[1, 2]\n")
    assert sent == []


async def test_other_agent_requests_are_method_not_found():
    sent: list[bytes] = []
    client = AcpClient(write=sent.append)
    client.handle_line(b'{"jsonrpc":"2.0","id":7,"method":"terminal/create","params":{}}\n')
    for task in list(client._tasks):
        await task
    assert json.loads(sent[0])["error"]["code"] == -32601


async def test_loopback_drives_the_in_process_acp_server(tmp_path: Path):
    async def runner(server: AcpServer, session: Session, text: str) -> str:
        server.update(session.id, {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "bash: ls"})
        server.update(session.id, _chunk(f"hi {text}"))
        choice = await server.ask_permission(session, "c1", "bash", {"command": "ls"})
        server.update(session.id, _chunk(f" [{choice}]"))
        return "end_turn"

    server: AcpServer
    client = AcpClient(write=lambda line: server.handle_line(line), permission=_allow)
    server = AcpServer(client.handle_line, runner)
    assert (await client.initialize())["agentInfo"]["name"] == "k3code"
    await client.new_session(tmp_path)
    assert {o["kind"] for o in PERMISSION_OPTIONS} >= {"allow_once", "allow_always"}
    assert await client.prompt("there") == TurnResult("hi there [once]", ["bash: ls"], "end_turn")
    await client.close()


async def test_session_new_is_bounded_by_init_timeout(tmp_path: Path):
    client = AcpClient(init_timeout=0.5, kill_grace=0.2)
    await client.start(sys.executable, [str(FAKE)], env={**os.environ, "FAKE_ACP_SCRIPT": "nosession"}, cwd=tmp_path)
    try:
        with pytest.raises(AcpError, match="did not answer session/new"):
            await client.new_session(tmp_path)
    finally:
        await client.close()


async def test_turn_output_is_cut_at_the_byte_budget(tmp_path: Path):
    client = await _client("flood", tmp_path, {"FAKE_ACP_FLOOD": "50"}, turn_budget=10_000)
    try:
        result = await client.prompt("go")
    finally:
        await client.close()
    assert result.truncated is True
    assert len(result.text.encode()) + sum(len(t.encode()) for t in result.tools) < 10_200
    assert result.text.endswith("[truncated: the agent's output passed 10000 bytes]")


async def test_stderr_tail_drops_the_exact_secret_values(tmp_path: Path):
    client = AcpClient(init_timeout=0.5, kill_grace=0.2, secrets=["plainvalue-7q"])
    env = {**os.environ, "FAKE_ACP_SCRIPT": "mute", "FAKE_ACP_VALUE": "plainvalue-7q"}
    with pytest.raises(AcpError, match="did not answer initialize") as err:
        await client.start(sys.executable, [str(FAKE)], env=env)
    assert "agent starting" in str(err.value)
    assert "plainvalue-7q" not in str(err.value)
