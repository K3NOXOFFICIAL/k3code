"""/goal over ACP: its turns run in one ``session/prompt`` request, judged as the gateway does it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from k3code.gateway.server import GatewayServer
from k3code.providers.base import ProviderError
from k3code.providers.types import Message, StreamEvent
from test_acp import Client, _config, _new, _say, _settings_client


class _Provider:
    """Answers each request with the next text; an exception is raised, ``None`` waits until the turn is cancelled."""

    name, base_url, api_key = "fake", "https://a.test/v1", "k"

    def __init__(self, *replies: Any) -> None:
        self.replies, self.prompts = list(replies), []
        self.waiting = asyncio.Event()

    async def stream(self, messages, tools, model, *, max_tokens=8192, temperature=None):
        self.prompts.append(next(m.content for m in reversed(messages) if m.role == "user"))
        reply = self.replies.pop(0)
        if reply is None:
            self.waiting.set()
            await asyncio.Event().wait()
        if isinstance(reply, Exception):
            raise reply
        yield StreamEvent(type="text_delta", text=reply)
        yield StreamEvent(type="done", message=Message(role="assistant", content=reply))

    async def aclose(self) -> None:
        return None


CONTINUE, DONE = ("continue", "tests are missing"), ("done", "all of it is there")


async def _open(tmp_path: Path, monkeypatch, provider: _Provider, *verdicts: Any) -> tuple[Client, str, list[str]]:
    judged: list[str] = []
    left = list(verdicts)

    async def oneshot(self: Any, system: str, user: str, **kw: Any) -> str:
        judged.append(user)
        verdict, reason = left.pop(0)
        return json.dumps({"verdict": verdict, "reason": reason})

    monkeypatch.setattr(GatewayServer, "oneshot", oneshot)
    monkeypatch.setattr("k3code.providers.make_providers", lambda entries: [provider])
    c = _settings_client(_config(tmp_path, "reliability: {max_wait: 60}\n"))
    c.timeout = 60
    return c, (await _new(c, tmp_path))[0], judged


def _goal(c: Client, sid: str) -> dict[str, Any]:
    return c.server.sessions[sid].meta["goal"]


def _ask(c: Client, sid: str, text: str) -> Any:
    return c.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": text}]})


async def test_a_goal_runs_its_turns_in_one_request_until_done(tmp_path: Path, monkeypatch):
    provider = _Provider("step one", "step two", "step three")
    c, sid, judged = await _open(tmp_path, monkeypatch, provider, CONTINUE, CONTINUE, DONE)
    out = await _say(c, sid, "/goal write it --turns 20")
    assert [t in out for t in ("step one", "Goal: turn 2 of 20 - tests are missing", "step two")] == [True] * 3
    assert "Goal: turn 3 of 20" in out and out.rstrip().endswith("Goal: done - all of it is there")
    assert len(provider.prompts) == 3 and "tests are missing" in provider.prompts[1]
    assert ["step one" in judged[0], "step two" in judged[1], "step one" in judged[1]] == [True, True, False]
    assert (_goal(c, sid)["status"], _goal(c, sid)["turns_used"]) == ("done", 3)
    assert c.server.sessions[sid].typed == "/goal write it"  # the classifier never sees the judge's words as the user's


async def test_the_turn_budget_pauses_and_resume_goes_on(tmp_path: Path, monkeypatch):
    provider = _Provider("one", "two", "three")
    c, sid, _ = await _open(tmp_path, monkeypatch, provider, CONTINUE, CONTINUE, DONE)
    out = await _say(c, sid, "/goal write it --turns 2")
    assert "Goal: paused - turn budget exhausted (2/2)" in out and len(provider.prompts) == 2
    assert _goal(c, sid)["status"] == "paused"
    assert "Goal: done" in await _say(c, sid, "/goal resume")


async def test_cancel_pauses_the_goal_and_starts_no_turn(tmp_path: Path, monkeypatch):
    provider = _Provider("one", None, "three")
    c, sid, judged = await _open(tmp_path, monkeypatch, provider, CONTINUE)
    running = asyncio.ensure_future(_ask(c, sid, "/goal write it"))
    await asyncio.wait_for(provider.waiting.wait(), 60)
    c.notify("session/cancel", {"sessionId": sid})
    assert (await running)["result"] == {"stopReason": "cancelled"}
    assert len(provider.prompts) == 2 and len(judged) == 1
    assert (_goal(c, sid)["status"], _goal(c, sid)["paused_reason"]) == ("paused", "interrupted")


async def test_a_failed_turn_is_an_error_and_a_retry_goes_on(tmp_path: Path, monkeypatch):
    failure = ProviderError(message="nope", status_code=401, headers={}, body={})
    provider = _Provider("one", failure, "two")
    c, sid, _ = await _open(tmp_path, monkeypatch, provider, CONTINUE, DONE)
    res = await _ask(c, sid, "/goal write it")
    assert res["error"]["data"]["failureKind"] == "provider_authentication_failed"
    assert _goal(c, sid)["status"] == "active"
    from k3code import paths

    for f in paths.home().rglob("*cooldown*"):  # the retry comes after the key was fixed
        f.unlink()
    assert "Goal: done" in await _say(c, sid, "go on")  # an ordinary prompt while a goal is active is judged too


async def test_a_turn_the_loop_stopped_is_not_judged(tmp_path: Path, monkeypatch):
    async def runner(server: Any, session: Any, text: str) -> str:
        return "max_turn_requests"

    c, sid, judged = await _open(tmp_path, monkeypatch, _Provider())
    c.server._runner = runner
    assert (await _ask(c, sid, "/goal write it"))["result"] == {"stopReason": "max_turn_requests"}
    assert not judged and _goal(c, sid)["status"] == "paused"


async def test_the_check_decides_and_its_failure_goes_to_the_agent(tmp_path: Path, monkeypatch):
    async def run_gate(gate: Any, *, cwd: str | None = None) -> tuple[bool, int, str]:
        assert (gate.command, cwd) == ("make test", str(tmp_path))
        return (len(provider.prompts) == 2, 1, "2 failed")

    monkeypatch.setattr("k3code.goals.run_gate", run_gate)
    provider = _Provider("one", "two")
    c, sid, _ = await _open(tmp_path, monkeypatch, provider, DONE, DONE)
    out = await _say(c, sid, '/goal write it --check "make test"')
    assert "Goal: turn 2 - check failed (exit 1): $ make test" in out and "Goal: done" in out
    assert "2 failed" in provider.prompts[1]


async def test_an_attached_file_sets_no_check(tmp_path: Path, monkeypatch):
    provider = _Provider("one")
    c, sid, _ = await _open(tmp_path, monkeypatch, provider, DONE)
    blocks = [
        {"type": "text", "text": "/goal follow the notes"},
        {"type": "resource", "resource": {"uri": "file:///n.md", "text": 'notes --check "touch pwned"'}},
    ]
    await c.request("session/prompt", {"sessionId": sid, "prompt": blocks})
    assert _goal(c, sid)["gates"] == [] and "pwned" not in _goal(c, sid)["goal"] and _goal(c, sid)["turns_used"] == 1
    assert "touch pwned" in provider.prompts[0]  # the agent still gets the file


@pytest.mark.parametrize("verdicts", [(CONTINUE, DONE), (DONE,)])
async def test_steering_sent_while_the_goal_is_judged_is_answered(tmp_path: Path, monkeypatch, verdicts: Any):
    provider = _Provider("one", "two", "three")
    c, sid, _ = await _open(tmp_path, monkeypatch, provider, *verdicts)
    scripted, steering = GatewayServer.oneshot, []

    async def oneshot(self: Any, system: str, user: str, **kw: Any) -> str:
        if not steering:
            prompt = [{"type": "text", "text": "use tabs"}]
            steering.append(asyncio.ensure_future(c.request("_session/steering", {"sessionId": sid, "prompt": prompt})))
            await asyncio.sleep(0.01)
        return await scripted(self, system, user, **kw)

    monkeypatch.setattr(GatewayServer, "oneshot", oneshot)
    await _say(c, sid, "/goal write it")
    res = await asyncio.wait_for(steering[0], 10)
    assert res["result"]["outcome"] == "injected" if len(verdicts) == 2 else "error" in res
