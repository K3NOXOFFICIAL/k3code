"""``x`` in the agent view (``session.interrupt`` with ``hold``) ends a session that something else keeps going.

That is a keeper outside the daemon that sends the next prompt whenever the session is idle (``k3task``), or the
job that owns it.
"""

from __future__ import annotations

import asyncio

import pytest

import m1cmd_helpers as m1
from k3code.gateway.server import LiveSession
from k3code.tools import jobs as tool_jobs
from test_autonomy_gateway import call
from test_cmd_jobs import gateway, jobs

KEEP_GOING = {"text": "Continue.", "automated": True, "background": True}  # what `k3task keep` sends


async def row_of(server, sid: str) -> dict:
    rows = (await m1.rpc(server, "session.active_list", {}))["result"]["sessions"]
    return next(r for r in rows if r["id"] == sid)


async def running(server, params: dict):
    """Submit ``params`` as a turn that hangs until it is cancelled; returns its task."""
    started = asyncio.Event()

    async def hang(session, text):
        started.set()
        await asyncio.Event().wait()

    server.autonomy.prepare = hang
    assert "result" in await m1.rpc(server, "prompt.submit", params)
    await asyncio.wait_for(started.wait(), 10)
    return server.session.turn_task


async def test_a_stopped_session_refuses_its_keeper_and_takes_the_users_prompt(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    sid = await m1.new_session(server, tmp_path)
    live = server.live[sid]
    prepare = server.autonomy.prepare
    task = await running(server, {**KEEP_GOING, "session_id": sid})
    assert (await row_of(server, sid))["stopped"] is False

    reply = await m1.rpc(server, "session.interrupt", {"session_id": sid, "hold": True})
    assert reply["result"]["interrupted"] is True
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)

    refused = await m1.rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": sid})
    assert "the user stopped this session" in refused["error"]["message"]
    assert not live.turn_in_flight and live.pending_prompts == []
    row = await row_of(server, sid)
    assert row["stopped"] is True and row["state"] == "completed"

    # nothing is deleted, and the hold is stored: a daemon that loads the session again refuses the keeper too
    stored = server.store.get(sid)
    assert stored is not None and stored.meta["held"] is True
    assert LiveSession(sid, stored, server).user_stopped is True

    server.autonomy.prepare = prepare
    await m1.submit_and_wait(server, "what did you get done?")  # typed: runs
    assert (await row_of(server, sid))["stopped"] is False
    assert "error" in await m1.rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": sid})


async def test_a_stop_between_two_turns_drops_what_was_queued(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    sid = await m1.new_session(server, tmp_path)
    live = server.live[sid]
    live.pending_prompts.append("Continue.")
    live.steer_queue.append("and push it")
    await m1.rpc(server, "session.interrupt", {"session_id": sid, "hold": True})
    assert not live.pending_prompts and not live.steer_queue


async def test_a_stop_between_two_turns_holds_as_well(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    sid = await m1.new_session(server, tmp_path)
    reply = await m1.rpc(server, "session.interrupt", {"session_id": sid, "hold": True})
    assert reply["result"]["interrupted"] is False
    assert (await row_of(server, sid))["stopped"] is True
    assert "error" in await m1.rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": sid})


async def test_a_plain_interrupt_holds_nothing(tmp_path, monkeypatch):
    """Esc and /stop end one turn, as before."""
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    sid = await m1.new_session(server, tmp_path)
    task = await running(server, {**KEEP_GOING, "session_id": sid})
    await m1.rpc(server, "session.interrupt", {"session_id": sid})
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    again = await running(server, {**KEEP_GOING, "session_id": sid})
    await m1.rpc(server, "session.interrupt", {"session_id": sid})
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(again, 10)


async def test_the_background_commands_of_a_stopped_session_end(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["done"])
    sid = await m1.new_session(server, tmp_path)
    reaped: list[str] = []

    async def reap(session_id: str) -> int:
        reaped.append(session_id)
        return 0

    monkeypatch.setattr(tool_jobs, "reap", reap)
    await m1.rpc(server, "session.interrupt", {"session_id": sid})
    assert reaped == []
    await m1.rpc(server, "session.interrupt", {"session_id": sid, "hold": True})
    assert reaped == [sid]


async def test_stopping_a_jobs_session_stops_the_job(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    await jobs(server, "create --name nightly --interval 5m keep it tidy")
    sid = m.get("nightly")["session_id"]
    await call(server, "session.interrupt", {"session_id": sid, "hold": True})
    assert m.get("nightly")["state"] == "stopped"  # not active: no next tick
    assert server.store.get(sid) is not None
    await m.close()


async def test_a_stopped_task_that_is_started_again_can_be_paused(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    await call(server, "slash.exec", {"command": "task create keep it tidy"})
    job = m.list()[0]
    live = server.live[job["session_id"]]
    await call(server, "slash.exec", {"session_id": live.session_id, "command": "stop"})
    assert m.get(job["id"])["state"] == "stopped" and live.stored.meta["held"] is True
    with pytest.raises(ValueError, match="this task is stopped"):
        server.pause_task(live)

    assert "active" in await jobs(server, f"bg {job['id']}")
    assert "held" not in server.store.get(live.session_id).meta
    assert (await row_of(server, live.session_id))["stopped"] is False
    server.pause_task(live)
    assert m.get(job["id"])["state"] == "paused"
    await m.close()
