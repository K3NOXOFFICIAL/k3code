"""``cycle_timeout_s`` ends the running turn of a job tick; unlike a user's /stop it stops neither session nor goal."""

from __future__ import annotations

import asyncio

import pytest

from k3code.automation.jobs import BACKOFF_S, MAX_ERROR_STREAK
from test_auto_continue import scripted_judge
from test_k3task_pause import UNTIL_DONE, at_first_step, job_server, new_task, runs, slash, until, until_ended

TIMEOUT_S = 30


async def timed_task(server, m, tmp_path, monkeypatch, *, hang, flags=UNTIL_DONE, seconds=0.2):
    """A task with a cycle timeout whose first ``hang`` turns never end. The timeout runs in ``seconds``."""
    run_prompt, run_turn, turns = m.runner.run_prompt, server._run_one_turn, []

    async def timed(prompt, **kw):
        assert kw["cycle_timeout_s"] == TIMEOUT_S
        return await run_prompt(prompt, **{**kw, "cycle_timeout_s": seconds})

    async def turn(session, prompt, **kw):
        turns.append(prompt)
        if len(turns) <= hang:
            await asyncio.sleep(60)
        return await run_turn(session, prompt, **kw)

    monkeypatch.setattr(m.runner, "run_prompt", timed)
    monkeypatch.setattr(server, "_run_one_turn", turn)
    live, job = await new_task(server, m, tmp_path, flags)
    m.db.update_agent_job(job, guards={"cycle_timeout_s": TIMEOUT_S})
    return live, job, turns


async def test_a_timed_out_cycle_fails_and_leaves_session_goal_and_job_going(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    live, job, _ = await timed_task(server, m, tmp_path, monkeypatch, hang=1)
    await until(lambda: runs(m, job) == ["failed"] and m.get(job)["error_streak"] == 1)
    row, run = m.get(job), m.ticks(job)[0]
    assert run["error"] == "cycle timed out after 0.2 s"
    assert row["state"] == "active" and row["next_run_at"] - m.clock.now() == BACKOFF_S[0]
    assert "error: cycle timed out after 0.2 s" in m.log_path(job).read_text()
    assert live.state == "failed" and not live.user_stopped and not live.stored.meta.get("held")
    assert server.goal_manager(live).state.status == "active"
    await until_ended(m, job)  # the next cycle goes on with the goal
    assert (m.get(job)["state"], m.get(job)["stop_reason"]) == ("done", "the goal is done")
    await m.close()


async def test_a_job_that_only_times_out_fails_after_the_error_streak(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    _, job, _ = await timed_task(server, m, tmp_path, monkeypatch, hang=99, flags="--once", seconds=0.02)
    await until_ended(m, job)
    assert m.get(job)["state"] == "failed" and "cycle timed out" in m.get(job)["stop_reason"]
    assert runs(m, job) == ["failed"] * MAX_ERROR_STREAK
    await m.close()


@pytest.mark.parametrize("timed_out_first", [False, True])
async def test_a_user_stop_during_a_timed_cycle_is_still_a_stop(tmp_path, monkeypatch, timed_out_first):
    server, m = job_server(tmp_path, monkeypatch)
    live, job, turns = await timed_task(server, m, tmp_path, monkeypatch, hang=1, seconds=20)
    await until(lambda: turns)
    if timed_out_first:
        server.time_out_turn(live)
    assert await server.interrupt_turn(live.session_id)
    server.time_out_turn(live)  # the timer fires while the stopped turn still ends: too late
    await until(lambda: runs(m, job) == ["interrupted"])
    goal = server.goal_manager(live).state
    assert (goal.status, goal.paused_reason) == ("paused", "interrupted")
    assert live.user_stopped and m.get(job)["error_streak"] == 0
    await m.close()


async def test_x_during_a_timed_cycle_stops_session_and_job(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    live, job, turns = await timed_task(server, m, tmp_path, monkeypatch, hang=1, seconds=20)
    await until(lambda: turns)
    server.time_out_turn(live)
    await server.hold_session(live)
    await until(lambda: not live.turn_in_flight)
    assert live.stored.meta["held"] and m.get(job)["state"] == "stopped"
    assert server.goal_manager(live).state.status == "paused"
    await m.close()


async def test_a_timeout_ends_a_real_step_and_keeps_what_the_user_queued(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["continue"])

    def act(live):
        live.pending_prompts.append("and then this")
        server.time_out_turn(live)

    at_first_step(server, monkeypatch, act)
    live, job, turns = await timed_task(server, m, tmp_path, monkeypatch, hang=0, seconds=20)
    await until(lambda: runs(m, job)[-1:] == ["failed"] and "and then this" in turns)
    assert server.goal_manager(live).state.status == "active"
    await m.close()


async def test_a_cycle_that_ends_in_time_has_no_timeout_left_behind(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    live, job, _ = await timed_task(server, m, tmp_path, monkeypatch, hang=0, seconds=3)
    fired = []
    monkeypatch.setattr(server, "time_out_turn", fired.append)
    await until_ended(m, job)
    assert m.get(job)["state"] == "done" and runs(m, job) == ["completed"]
    await asyncio.sleep(3.1)
    assert fired == []
    assert "cycle timeout 30 s" in await slash(server, live, f"jobs status {job}")
    await m.close()
