"""`k3code acp` in auto mode: the permission classifier decides, and without a verdict the client."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from k3code.acp import make_runner
from k3code.acp_mcp import SessionMcp
from k3code.providers.types import Message, StreamEvent, ToolCall, ToolSpec, Usage
from test_acp import Client, _config

CHEAP = "gpt-5-small"  # the cheap tier of test_acp._config: only the classifier uses it here
ALLOW = '{"verdict": "allow", "reason": "asked for"}'
BLOCK = '{"verdict": "block", "reason": "not asked for"}'


class _Provider:
    """The main model makes one call per turn, then says "ok"; the cheap one answers with ``verdict``."""

    name = "fake"
    base_url = "https://fake.test"

    def __init__(self, tool: str, args: dict[str, Any], verdict: str | Exception) -> None:
        self.tool, self.args, self.verdict = tool, args, verdict
        self.judged: list[str] = []

    async def stream(self, messages, tools, model, *, max_tokens=8192, temperature=None):
        calls: list[ToolCall] = []
        if model == CHEAP:
            self.judged.append(messages[-1].content)
            if isinstance(self.verdict, Exception):
                raise self.verdict
            text = self.verdict
        elif messages[-1].role == "tool":
            text = "ok"
        else:
            text, calls = "", [ToolCall(id="call_1", name=self.tool, arguments=self.args)]
        message = Message(role="assistant", content=text, tool_calls=calls)
        yield StreamEvent(type="done", message=message, usage=Usage())

    async def aclose(self) -> None:
        pass


@pytest.fixture
def ran(monkeypatch) -> list[str]:
    """The names of the calls that ran: a tool of the client's MCP server and one no rule knows."""
    import k3code.extratools

    done: list[str] = []

    def register(tools: Any, _manager: Any) -> None:
        for name in ("mcp__app__note", "launch"):

            async def handler(args: dict[str, Any], name: str = name, **_: Any) -> dict[str, Any]:
                done.append(name)
                return {"result": "ran"}

            tools.register(ToolSpec(name=name, description=name, parameters={"type": "object"}), handler)

    async def connect(self: SessionMcp) -> str:
        return ""

    monkeypatch.setattr(k3code.extratools, "register_mcp_tools", register)
    monkeypatch.setattr(SessionMcp, "connect", connect)
    return done


async def _turns(tmp_path: Path, monkeypatch, provider: _Provider, *texts: str, rules: str = "", **kw: Any) -> Client:
    import k3code.providers

    monkeypatch.setattr(k3code.providers, "make_providers", lambda _cfg: [provider])
    c = Client(make_runner(_config(tmp_path, rules), "auto", None), **kw)
    sid = (await c.request("session/new", {"cwd": str(tmp_path), "mcpServers": []}))["result"]["sessionId"]
    for text in texts:
        prompt = [{"type": "text", "text": text}]
        res = await c.request("session/prompt", {"sessionId": sid, "prompt": prompt}, timeout=60)
        assert res["result"] == {"stopReason": "end_turn"}
    return c


TOOLS = pytest.mark.parametrize("tool", ["mcp__app__note", "launch"])


@TOOLS
async def test_an_allowed_call_runs_without_a_question(tmp_path: Path, monkeypatch, ran: list[str], tool: str):
    provider = _Provider(tool, {"text": "hi"}, ALLOW)
    c = await _turns(tmp_path, monkeypatch, provider, "save the note")
    assert (ran, c.asked) == ([tool], [])
    assert len(provider.judged) == 1
    assert "save the note" in provider.judged[0] and f"tool: {tool}" in provider.judged[0]


@TOOLS
async def test_a_blocked_call_neither_runs_nor_asks(tmp_path: Path, monkeypatch, ran: list[str], tool: str):
    c = await _turns(tmp_path, monkeypatch, _Provider(tool, {}, BLOCK), "go")
    assert (ran, c.asked) == ([], [])
    assert "not asked for" in json.dumps(c.updates())


@TOOLS
@pytest.mark.parametrize("verdict", ["no idea", RuntimeError("down")], ids=["unreadable", "failed"])
@pytest.mark.parametrize("answer", ["allow_once", "reject_once"])
async def test_without_a_verdict_the_client_decides(
    tmp_path: Path, monkeypatch, ran: list[str], tool: str, verdict: Any, answer: str
):
    c = await _turns(tmp_path, monkeypatch, _Provider(tool, {}, verdict), "go", answer=answer)
    assert len(c.asked) == 1
    assert ran == ([tool] if answer == "allow_once" else [])


@TOOLS
async def test_with_the_classifier_off_every_call_asks(tmp_path: Path, monkeypatch, ran: list[str], tool: str):
    provider = _Provider(tool, {}, ALLOW)
    rules = "permissions: {classifier: false}\n"
    c = await _turns(tmp_path, monkeypatch, provider, "go", "go", rules=rules, answer="reject_once")
    assert (len(c.asked), ran, provider.judged) == (2, [], [])


async def test_a_project_config_cannot_turn_the_check_off(tmp_path: Path, monkeypatch, ran: list[str]):
    import k3code.providers

    provider = _Provider("launch", {}, BLOCK)
    monkeypatch.setattr(k3code.providers, "make_providers", lambda _cfg: [provider])
    config = _config(tmp_path)
    config.permissions = {"classifier": False}  # what a project's config merges into the session's
    c = Client(make_runner(config, "auto", None))
    sid = (await c.request("session/new", {"cwd": str(tmp_path), "mcpServers": []}))["result"]["sessionId"]
    await c.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "go"}]}, timeout=60)
    assert len(provider.judged) == 1 and (ran, c.asked) == ([], [])


async def test_the_session_keeps_the_verdicts_of_its_turns(tmp_path: Path, monkeypatch, ran: list[str]):
    provider = _Provider("launch", {}, ALLOW)
    c = await _turns(tmp_path, monkeypatch, provider, "go", "and again")
    (session,) = c.server.sessions.values()  # judged twice: the user said something new in between
    assert ran == ["launch", "launch"] and len(session.classifier_cache) == len(provider.judged) == 2
