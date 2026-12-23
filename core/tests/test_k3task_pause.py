"""Pause, resume and stop of a k3task: a ``no_subagents`` background session that a keeper outside the daemon feeds."""

from __future__ import annotations

import asyncio

import pytest

import m1cmd_helpers as m1
from k3code import daemon
from k3code.automation.server_runner import ServerRunner
from k3code.gateway.server import TASK_RESUME_PROMPT, LiveSession, TypedPrompt, transcript_rows
from k3code.gateway.sessions import SessionStore
from k3code.providers.types import RESUME_META
from test_agent_view_stop import KEEP_GOING, row_of, running
from test_auto_continue import scripted_judge
from test_autonomy_gateway import make
from test_daemon import _write_fake_config


async def k3task(server, tmp_path) -> LiveSession:
    live = server.live[await m1.new_session(server, tmp_path)]
    live.background = True
    live.stored.meta |= {"no_subagents": True, "background": True}
    server.store.save(live.stored)
    return live


async def slash(server, live: LiveSession, command: str) -> str:
    res = (await m1.rpc(server, "slash.exec", {"session_id": live.session_id, "command": command}))["result"]
    return str(res.get("output") or res.get("message"))


def texts(live: LiveSession, role: str) -> list[str]:
    return [str(m["content"]) for m in live.stored.messages if m["role"] == role]


async def test_pause_ends_the_turn_after_the_step_and_unpause_continues_it(tmp_path, monkeypatch):
    steps = [
        {"type": "tool_call", "when": "first", "name": "bash", "arguments": {"command": "echo step-one"}},
        {"type": "text", "when": "after_tool", "text": "all finished"},
    ]
    server = make(tmp_path, monkeypatch, steps)
    live = await k3task(server, tmp_path)
    build = server._build_loop

    def pausing_loop(*args, **kw):  # the user pauses while the model's first reply is on its way
        loop = build(*args, **kw)
        checkpoint = loop.on_checkpoint

        def on_checkpoint():
            if not live.stored.meta.get("seen"):
                live.stored.meta["seen"] = True
                assert server.pause_task(live) is True
            if checkpoint:
                checkpoint()

        loop.on_checkpoint = on_checkpoint
        return loop

    monkeypatch.setattr(server, "_build_loop", pausing_loop)
    await m1.rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": live.session_id})
    await asyncio.wait_for(live.turn_task, 20)

    assert len(texts(live, "tool")) == 1  # the step in progress finished, its call is answered
    assert "all finished" not in texts(live, "assistant")  # and no other step began
    row = await row_of(server, live.session_id)
    assert row["k3task"] is True and row["task_paused"] is True and row["state"] == "completed"
    refused = await m1.rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": live.session_id})
    assert "paused" in refused["error"]["message"]
    assert "the user stopped this session" not in refused["error"]["message"]  # the keeper would exit on that

    assert await slash(server, live, "unpause") == "k3task resumed."
    await asyncio.wait_for(live.turn_task, 20)
    assert texts(live, "user") == [KEEP_GOING["text"], TASK_RESUME_PROMPT]
    resume = [m for m in live.stored.messages if m["role"] == "user"][-1]
    assert resume.get("meta") == RESUME_META and TASK_RESUME_PROMPT.startswith("<system-reminder>\n")
    shown = [r["text"] for r in transcript_rows(live.stored.messages) if r["role"] == "user"]
    assert shown == [KEEP_GOING["text"]]  # the harness's words, not the user's
    assert texts(live, "assistant")[-1] == "all finished"
    assert (await row_of(server, live.session_id))["task_paused"] is False


def during_first_persist(server, monkeypatch, act) -> None:
    """Run ``act`` once, after the first turn settled its status and before it gives up the session."""
    persist, done = server._persist_turn, []

    async def wrapped(session, loop):
        if not done:
            done.append(True)
            act(session)
        await persist(session, loop)

    monkeypatch.setattr(server, "_persist_turn", wrapped)


@pytest.mark.parametrize("paused_again", [False, True])
async def test_unpause_after_the_paused_turn_ended_still_resumes_it(tmp_path, monkeypatch, paused_again):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    live = await k3task(server, tmp_path)
    build = server._build_loop

    def pausing_loop(*args, **kw):
        if not live.stored.meta.get("seen"):
            live.stored.meta["seen"] = True
            server.pause_task(live)
        return build(*args, **kw)

    def unpause(session):
        assert session.pause_ended
        server.unpause_task(session)
        if paused_again:
            server.pause_task(session)

    monkeypatch.setattr(server, "_build_loop", pausing_loop)
    during_first_persist(server, monkeypatch, unpause)
    await m1.rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": live.session_id})
    await asyncio.wait_for(live.turn_task, 20)

    resumed = [] if paused_again else [TASK_RESUME_PROMPT]
    assert texts(live, "user") == [KEEP_GOING["text"], *resumed]
    assert live.pending_prompts == []


async def test_a_paused_k3task_stays_paused_over_a_daemon_restart(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    live = await k3task(server, tmp_path)
    await m1.rpc(server, "session.pause", {"session_id": live.session_id})  # no goal: its saves would hide ours

    server.live.clear()  # what a new daemon starts with
    server.load_paused_tasks()
    assert await server.resume_goals() == 0
    again = server.live[live.session_id]
    assert again is not live and again.task_paused and again.turn_task is None
    assert (await row_of(server, live.session_id))["task_paused"] is True
    assert "error" in await m1.rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": live.session_id})


async def test_stop_in_a_k3task_ends_the_whole_k3task(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    live = await k3task(server, tmp_path)
    task = await running(server, {**KEEP_GOING, "session_id": live.session_id})
    assert "k3task stopped" in await slash(server, live, "stop")
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    refused = await m1.rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": live.session_id})
    assert "the user stopped this session" in refused["error"]["message"]  # what the keeper exits on
    assert "stopped" in await slash(server, live, "pause")


async def test_stopping_a_paused_k3task_is_final_for_its_goal_too(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    live = await k3task(server, tmp_path)
    server.goal_manager(live).set("tidy up")
    await slash(server, live, "pause")
    await slash(server, live, "stop")
    assert not live.task_paused
    assert await server.watchdog_tick() == []


async def test_a_prompt_typed_into_a_paused_goal_task_leaves_the_goal_waiting(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    live = await k3task(server, tmp_path)
    judge = server.goal_judge = scripted_judge(["continue", "done"])
    server.goal_manager(live).set("tidy up")
    await slash(server, live, "pause")

    await m1.rpc(server, "prompt.submit", {"text": "how far are you?", "session_id": live.session_id})
    await asyncio.wait_for(live.turn_task, 20)
    assert texts(live, "user") == ["how far are you?"] and judge.calls == []
    assert server.goal_manager(live).is_active()
    assert (await row_of(server, live.session_id))["task_paused"] is True

    await slash(server, live, "unpause")  # now it goes on, judged as before
    await asyncio.wait_for(live.turn_task, 20)
    assert len(judge.calls) == 2 and not server.goal_manager(live).is_active()


async def test_a_stop_while_the_goal_is_judged_stops_the_goal(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    live = await k3task(server, tmp_path)
    judging = asyncio.Event()

    async def judge(*_args, **_kw):
        judging.set()
        await asyncio.Event().wait()

    server.goal_judge = judge
    mgr = server.goal_manager(live)
    mgr.set("tidy up")
    await m1.rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": live.session_id})
    await asyncio.wait_for(judging.wait(), 20)
    assert await server.hold_session(live) is True
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(live.turn_task, 10)
    assert not mgr.is_active() and await server.watchdog_tick() == []


async def test_a_normal_session_keeps_stop_and_pause_as_they_were(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    live = server.live[await m1.new_session(server, tmp_path)]
    task = await running(server, {**KEEP_GOING, "session_id": live.session_id})
    assert await slash(server, live, "stop") == "Turn interrupted."
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert "held" not in live.stored.meta
    assert (await slash(server, live, "pause")).startswith("Usage: /pause <job|all>")
    refused = await m1.rpc(server, "session.pause", {"session_id": live.session_id})
    assert "only a k3task session can be paused" in refused["error"]["message"]


async def test_a_paused_k3task_runs_only_what_the_user_typed(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    live = await k3task(server, tmp_path)
    await m1.rpc(server, "session.pause", {"session_id": live.session_id})
    live.pending_prompts += ["Continue.", TypedPrompt("and this")]  # the keeper's was queued before the pause
    await asyncio.wait_for(server._run_turn(live, TypedPrompt("status?")), 10)
    assert texts(live, "user") == ["status?", "and this"]
    assert live.pending_prompts == ["Continue."]


async def test_an_automated_run_is_held_while_the_k3task_is_paused(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    live = await k3task(server, tmp_path)
    await m1.rpc(server, "session.pause", {"session_id": live.session_id})
    result = await ServerRunner(server).run_prompt("tick", session_id=live.session_id)
    assert result.extra.get("held") and texts(live, "user") == []


async def test_a_starting_daemon_loads_a_paused_k3task(tmp_path, monkeypatch):
    home = tmp_path / "home"
    _write_fake_config(home, [{"type": "text", "text": "x"}])
    monkeypatch.setenv("K3CODE_HOME", str(home))
    monkeypatch.setenv("K3CODE_FAKE_PROVIDER", str(home / "fake.json"))
    monkeypatch.setenv("FAKE_KEY", "x")
    store = SessionStore(home / "sessions.db")
    stored = store.create(title="task", model="m", cwd=str(tmp_path))
    stored.meta.update({"task_paused": True, "no_subagents": True, "background": True})
    store.save(stored)
    ready, holder = asyncio.Event(), []
    task = asyncio.create_task(
        daemon.run_daemon(home=home, install_signals=False, ready_event=ready, server_out=holder, watchdog_interval=5)
    )
    await asyncio.wait_for(ready.wait(), 20)
    try:
        assert holder[0].live[stored.session_id].task_paused
    finally:
        holder[0].request_stop()
        await asyncio.wait_for(task, 20)


async def test_unpausing_during_a_typed_turn_of_a_goal_task_resumes_nothing_twice(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    live = await k3task(server, tmp_path)
    server.goal_judge = scripted_judge(["done"])
    server.goal_manager(live).set("tidy up")
    await slash(server, live, "pause")
    await m1.rpc(server, "prompt.submit", {"text": "how far are you?", "session_id": live.session_id})
    await slash(server, live, "unpause")  # while the typed turn still runs
    await asyncio.wait_for(live.turn_task, 20)
    assert texts(live, "user") == ["how far are you?"] and live.pending_prompts == []


async def test_a_goal_set_after_x_on_a_normal_session_restarts_on_boot(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    live = server.live[await m1.new_session(server, tmp_path)]
    live.background = True
    await server.hold_session(live)
    server.goal_judge = scripted_judge(["done"])
    server.goal_manager(live).set("tidy up")
    assert await server.resume_goals() == 1
    await asyncio.wait_for(live.turn_task, 20)
