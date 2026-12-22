"""``no_subagents``: a session started with it (k3task) does all its work itself."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from k3code.autonomy.scope import ScopeVerdict
from test_autonomy_gateway import call, events, make, start
from test_bg import settle
from test_subagents import NO_GATE, final, task_call

AGENTS = {"acp": {"agents": {"other": {"command": "x"}}}}


async def flagged(server, tmp_path, text="PARENT: work"):
    """The background session k3task starts, once its first turn is over."""
    await start(server, tmp_path)
    out = await call(server, "prompt.background", {"text": text, "no_subagents": True})
    live = server.live[out["session_id"]]
    await settle(server, live)
    return out, live


def agent_tools(session) -> set[str]:
    names = {n for group in session._tools_info().values() for n in group}
    return names & {"task", "task_result", "agent_run"}


async def test_the_flag_is_echoed_saved_and_not_set_on_the_origin(tmp_path, monkeypatch):
    server = make(tmp_path, monkeypatch, [{"type": "text", "match": "PARENT", "text": "ok"}], **NO_GATE, **AGENTS)
    out, live = await flagged(server, tmp_path)
    assert out["no_subagents"] is True and live.no_subagents
    assert server.store.get(live.session_id).meta["no_subagents"] is True  # a resume keeps it
    assert agent_tools(live) == set()
    assert not server.session.no_subagents
    assert agent_tools(server.session) == {"task", "task_result", "agent_run"}
    plain = await call(server, "prompt.background", {"text": "PARENT: work"})
    assert plain["no_subagents"] is False
    await settle(server, server.live[plain["session_id"]])


async def test_a_task_call_starts_no_child(tmp_path, monkeypatch):
    server = make(tmp_path, monkeypatch, [task_call("CHILD-A find it"), final("did it myself")], **NO_GATE)
    _, live = await flagged(server, tmp_path)
    assert live.messages[-1]["content"] == "did it myself"
    assert not server.subagents.handles and not events(server, "subagent.spawn_requested")


async def test_spawn_is_refused_without_the_tool_too(tmp_path, monkeypatch):
    server = make(tmp_path, monkeypatch, [{"type": "text", "match": "PARENT", "text": "ok"}], **NO_GATE)
    _, live = await flagged(server, tmp_path)
    with pytest.raises(RuntimeError, match="may not start sub-agents"):
        server.subagents.spawn(live, description="d", prompt="p")
    assert not server.subagents.handles


async def test_no_background_session_from_a_flagged_one(tmp_path, monkeypatch):
    from k3code.gateway.server import _InvalidParams

    server = make(tmp_path, monkeypatch, [{"type": "text", "match": "PARENT", "text": "ok"}], **NO_GATE)
    _, live = await flagged(server, tmp_path)
    before = set(server.live)
    out = await call(server, "slash.exec", {"session_id": live.session_id, "command": "bg more work"})
    assert "Cannot start a background session" in out["output"]
    with pytest.raises(_InvalidParams, match="background sessions"):
        server.start_background(live, "more work")
    with pytest.raises(_InvalidParams, match="background sessions"):
        server.create_job_session(live, prompt="more work")
    assert set(server.live) == before


async def test_wake_words_and_fan_out_do_not_apply(tmp_path, monkeypatch):
    server = make(tmp_path, monkeypatch, [{"type": "text", "match": "PARENT", "text": "ok"}], **NO_GATE)
    _, live = await flagged(server, tmp_path)
    text = "ultracode build the thing"
    assert await server._plan_route(server.session, text) is not None
    assert await server._plan_route(live, text) is None

    big = ScopeVerdict(
        scope="large", parallelizable=True, fanout_candidate=True, suggested_subtasks=["the parser", "the printer"]
    )
    gate = SimpleNamespace(verdict=big, plan="the plan")
    assert server.fanout.applies(server.session, gate)
    live.background = False  # on its own a reason to skip fan-out
    assert server.fanout.applies(live, gate) == []
