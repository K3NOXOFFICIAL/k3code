"""Pause, resume and stop of a task: a ``no_subagents`` background session that something keeps feeding.

That is a keeper outside the daemon (k3task) or, in the second half, the job of a `k3code task`."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import m1cmd_helpers as m1
from auto_helpers import clock, make_db
from k3code import daemon
from k3code.automation.jobs import MAX_ERROR_STREAK, JobManager
from k3code.automation.server_runner import ServerRunner
from k3code.errors import AllProvidersUnreachable
from k3code.gateway.server import TASK_RESUME_PROMPT, LiveSession, TypedPrompt, UnattendedPrompt, transcript_rows
from k3code.gateway.sessions import SessionStore
from k3code.providers.types import RESUME_META
from test_agent_view_stop import KEEP_GOING, row_of, running
from test_auto_continue import scripted_judge
from test_autonomy_gateway import make
from test_cmd_jobs import NO_GATE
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

    assert await slash(server, live, "unpause") == "Task resumed."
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
    assert "Task stopped" in await slash(server, live, "stop")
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
    assert "only a task session can be paused" in refused["error"]["message"]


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


# ── a `k3code task`: its job is the keeper ──

STEPS = [
    {"type": "tool_call", "when": "first", "name": "bash", "arguments": {"command": "echo step-one"}},
    {"type": "text", "when": "after_tool", "text": "all finished"},
]


def job_server(tmp_path, monkeypatch, steps=STEPS):
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    manager = JobManager(make_db(tmp_path), ServerRunner(server), clock())
    server.automation = SimpleNamespace(agent_jobs=manager, counts=dict, session_event=lambda *_: None)
    server.socket_path = tmp_path / "gateway.sock"
    return server, manager


async def new_task(server, manager, tmp_path, flags="--once") -> tuple[LiveSession, str]:
    """``/task create``; its first tick has not begun yet."""
    origin = server.live[await m1.new_session(server, tmp_path)]
    await slash(server, origin, f"task create {flags} tidy up")
    row = next(r for r in manager.list() if r["task"])
    return server.live[row["session_id"]], row["id"]


def at_first_step(server, monkeypatch, act) -> None:
    """Run ``act(live)`` once, while the first step of a task's first turn is in progress."""
    build, done = server._build_loop, []

    def acting_loop(session, *args, **kw):
        loop = build(session, *args, **kw)
        checkpoint = loop.on_checkpoint

        def on_checkpoint():
            if not done:
                done.append(True)
                act(session)
            if checkpoint:
                checkpoint()

        loop.on_checkpoint = on_checkpoint
        return loop

    monkeypatch.setattr(server, "_build_loop", acting_loop)


async def until(condition) -> None:
    async def poll():
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 20)


def runs(manager, job_id) -> list[str]:
    return [r["status"] for r in manager.ticks(job_id)]


async def test_p_ends_a_jobs_task_after_the_step_and_the_job_continues_it(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    at_first_step(server, monkeypatch, lambda live: server.pause_task(live))
    live, job = await new_task(server, m, tmp_path)
    await until(lambda: m.get(job)["ticks"] == 1)
    assert m.get(job)["state"] == "paused" and runs(m, job) == ["interrupted"]
    assert len(texts(live, "tool")) == 1 and "all finished" not in texts(live, "assistant")
    row = await row_of(server, live.session_id)
    assert row["k3task"] is True and row["task_paused"] is True and row["job_state"] == "paused"

    assert await slash(server, live, "unpause") == "Task resumed."
    assert (await row_of(server, live.session_id))["task_paused"] is False
    await until(lambda: m.get(job)["state"] == "done")
    assert texts(live, "user")[1:] == [TASK_RESUME_PROMPT]
    assert [x["meta"] for x in live.stored.messages if x["content"] == TASK_RESUME_PROMPT] == [RESUME_META]
    assert runs(m, job) == ["interrupted", "completed"]  # the job's own tick: its budget counts it
    assert live.pending_prompts == [] and "task_resume" not in live.stored.meta
    await m.close()


async def test_an_unpause_before_the_next_step_just_goes_on(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)

    def pause_and_unpause(live):
        assert server.pause_task(live) is True
        server.unpause_task(live)

    at_first_step(server, monkeypatch, pause_and_unpause)
    live, job = await new_task(server, m, tmp_path)
    await until(lambda: m.get(job)["state"] == "done")
    assert runs(m, job) == ["completed"] and len(texts(live, "user")) == 1
    assert texts(live, "assistant")[-1] == "all finished"
    await m.close()


async def test_a_jobs_task_paused_mid_step_resumes_after_a_daemon_restart(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    at_first_step(server, monkeypatch, lambda live: server.pause_task(live))
    live, job = await new_task(server, m, tmp_path)
    await until(lambda: m.get(job)["ticks"] == 1)
    await m.close()

    def restart():
        server.live.clear()
        manager = server.automation.agent_jobs = JobManager(m.db, ServerRunner(server), clock())
        manager.resume_all()
        server.load_paused_tasks()
        return manager

    m2 = restart()
    again = server.live[live.session_id]
    assert again is not live and again.task_paused and again.turn_task is None
    server.unpause_task(again)
    await m2.close()  # down again before the resumed tick began
    m3 = restart()
    await until(lambda: m3.get(job)["state"] == "done")
    assert texts(server.live_for(server.store.get(live.session_id)), "user")[1:] == [TASK_RESUME_PROMPT]
    await m3.close()


async def test_a_task_paused_before_its_first_turn_still_gets_its_task(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch, [{"type": "text", "text": "ok"}])
    live, job = await new_task(server, m, tmp_path)
    server.pause_task(live)
    server.unpause_task(live)
    await until(lambda: m.get(job)["state"] == "done")
    assert len(texts(live, "user")) == 1 and "tidy up" in texts(live, "user")[0]
    await m.close()


async def test_a_refused_plan_holds_the_job_until_the_unpause_asks_for_it_again(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch, [{"type": "text", "text": "ok"}])
    live, job = await new_task(server, m, tmp_path, "")
    server.pause_task(live)
    live.stored.messages.append({"role": "user", "content": "tidy up"})
    server.goal_judge = scripted_judge(["done"])
    mgr = server.goal_manager(live)
    mgr.set("tidy up")
    mgr.pause("plan not approved")
    m.resume(job)  # the row alone: the refused plan still holds the tick
    await until(lambda: runs(m, job) == ["held"])
    assert texts(live, "user") == ["tidy up"]

    gated = []
    prepare = server.autonomy.prepare

    async def spy(session, task):
        gated.append((session.regate, task))
        return await prepare(session, task)

    async def approve(*_):
        return True

    server.autonomy.prepare = spy
    monkeypatch.setattr(server, "_confirm_plan", approve)  # the user accepts the plan this time
    server.pause_task(live)
    server.unpause_task(live)
    assert not mgr.plan_refused
    await until(lambda: len(texts(live, "user")) > 1)
    assert gated[0][0] is True and "tidy up" in gated[0][1]
    # the resume prompt does not name the goal, so the gate asks with the goal's own: it runs with the approved plan
    resumed = [m for m in live.stored.messages if m["role"] == "user"][1]
    assert resumed["content"] == f"{gated[0][1]}\n\nApproved plan (follow it):\nok" and resumed["meta"] == RESUME_META
    await m.close()


async def test_a_budget_pause_reads_as_paused_and_is_listed_after_a_restart(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    live, job = await new_task(server, m, tmp_path)
    m.pause(job, "budget: $1 of $1 per job spent")
    assert "task_paused" not in live.stored.meta
    assert (await row_of(server, live.session_id))["task_paused"] is True
    server.live.clear()
    server.load_paused_tasks()
    assert server.live[live.session_id].task_paused
    await m.close()


async def test_a_waiting_kill_file_keeps_the_task_paused(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    live, job = await new_task(server, m, tmp_path)
    await slash(server, live, "pause")
    m.jobs_dir().mkdir(parents=True, exist_ok=True)
    m.kill_path(job).touch()
    assert "KILL file" in await slash(server, live, "unpause")
    assert live.task_paused and m.get(job)["state"] == "paused"
    await m.close()


async def stop_task(server, m, live, job, how) -> None:
    if how == "failed":
        m.db.update_agent_job(job, state="failed")
        return
    await slash(server, live, f"{how} {job}")
    assert m.get(job)["state"] == "stopped"


@pytest.mark.parametrize("how", ["task stop", "jobs stop", "failed"])
async def test_a_stopped_tasks_session_takes_no_unattended_work_until_it_is_started_again(tmp_path, monkeypatch, how):
    server, m = job_server(tmp_path, monkeypatch, [{"type": "text", "text": "ok"}])
    live, job = await new_task(server, m, tmp_path)
    mgr = server.goal_manager(live)
    mgr.set("tidy up")
    await stop_task(server, m, live, job, how)

    server.session = live  # the keeper's client is on the task's session
    refused = await m1.rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": live.session_id})
    assert f"/jobs bg {job}" in refused["error"]["message"]
    assert await server.watchdog_tick() == [] and live.turn_task is None
    assert mgr.state.status == "paused" and mgr.state.paused_reason == "task stopped"

    live.pending_prompts += [UnattendedPrompt("Continue."), "a /skill text", TypedPrompt("and this")]
    await asyncio.wait_for(server._run_turn(live, TypedPrompt("status?")), 10)
    assert texts(live, "user") == ["status?", "a /skill text", "and this"]
    assert live.pending_prompts == ["Continue."]
    live.pending_prompts.clear()

    m.start(job)
    assert not live.task_over
    await until(lambda: m.get(job)["state"] == "done")
    assert not live.task_over  # a finished task holds nothing back
    await m.close()


@pytest.mark.parametrize("ended", ["done", "needs_input"])
async def test_a_task_stopped_during_a_turn_blocks_its_goal_after_it(tmp_path, monkeypatch, ended):
    server, m = job_server(tmp_path, monkeypatch)
    live, job = await new_task(server, m, tmp_path)
    judge = server.goal_judge = scripted_judge(["continue", "done"])
    mgr = server.goal_manager(live)
    mgr.set("tidy up")
    turns = []

    async def one_turn(_session, prompt, **_kw):
        turns.append(prompt)
        await stop_task(server, m, live, job, "task stop")
        return (ended if len(turns) == 1 else "done"), "ok"

    monkeypatch.setattr(server, "_run_one_turn", one_turn)
    monkeypatch.setattr(server, "_goal_after_wander", lambda _session: "change approach")
    await asyncio.wait_for(server._run_turn(live, TypedPrompt("status?")), 10)
    assert turns == ["status?"] and judge.calls == []
    assert mgr.state.paused_reason == "task stopped"
    await m.close()


async def test_a_task_stopped_while_its_goal_is_judged_blocks_the_goal(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch, [{"type": "text", "text": "ok"}])
    live, job = await new_task(server, m, tmp_path)
    judged = scripted_judge(["continue", "done"])

    async def judge(*args, **kw):
        await stop_task(server, m, live, job, "jobs stop")
        return await judged(*args, **kw)

    server.goal_judge = judge
    mgr = server.goal_manager(live)
    mgr.set("tidy up")
    await asyncio.wait_for(server._run_turn(live, TypedPrompt("status?")), 10)
    assert texts(live, "user") == ["status?"] and len(judged.calls) == 1
    assert mgr.state.paused_reason == "task stopped"
    await m.close()


async def test_a_once_job_closed_during_a_plan_approval_is_not_done(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)

    async def turn(session, prompt, **kw):
        await server._confirm_plan(session, "plan", "high")
        return "done", "went on"

    monkeypatch.setattr(server, "_run_turn", turn)
    live, job = await new_task(server, m, tmp_path)
    await until(lambda: server._open_requests)
    await m.close()
    assert m.get(job)["state"] != "done" and runs(m, job) == ["interrupted"]


async def test_a_turn_that_raises_reports_its_own_error_and_no_text(tmp_path, monkeypatch):
    server, _ = job_server(tmp_path, monkeypatch)
    live = await k3task(server, tmp_path)
    live.last_error = "older failure"

    async def turn(session, prompt, **kw):
        raise AllProvidersUnreachable("boom")

    monkeypatch.setattr(server, "_run_turn", turn)
    result = await ServerRunner(server).run_prompt("go", session_id=live.session_id)
    assert (result.status, result.text, result.error) == ("failed", "", "boom")
    assert result.failure_kind == "unreachable"


@pytest.mark.parametrize("state", ["stopped", "failed"])
async def test_nothing_unattended_runs_in_a_task_that_is_over(tmp_path, monkeypatch, state):
    server, m = job_server(tmp_path, monkeypatch)
    live, job = await new_task(server, m, tmp_path)
    await until(lambda: m.get(job)["state"] == "done")
    m.db.update("agent_jobs", job, state=state)
    said = len(texts(live, "user"))
    result = await ServerRunner(server).run_prompt("loop tick", session_id=live.session_id, kind="loop_tick")
    assert result.extra == {"held": True} and result.error == "this task is stopped"
    assert len(texts(live, "user")) == said
    await m.close()


async def test_nothing_unattended_runs_in_a_session_stopped_with_x_without_a_job_row(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    live = await k3task(server, tmp_path)  # an external keeper's session: no job row says stopped
    assert server.task_job(live) is None
    await server.hold_session(live)
    result = await ServerRunner(server).run_prompt("loop tick", session_id=live.session_id, kind="loop_tick")
    assert result.extra == {"held": True} and result.error == "this session is stopped"
    assert texts(live, "user") == []
    await m.close()


async def test_nothing_unattended_runs_after_x_on_a_task_whose_job_is_done(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    live, job = await new_task(server, m, tmp_path)
    await until(lambda: m.get(job)["state"] == "done")
    await server.hold_session(live)  # jobs.stop leaves a done row alone
    assert m.get(job)["state"] == "done" and live.task_over is False
    said = len(texts(live, "user"))
    result = await ServerRunner(server).run_prompt("loop tick", session_id=live.session_id, kind="loop_tick")
    assert result.extra == {"held": True} and result.error == "this session is stopped"
    assert len(texts(live, "user")) == said
    await m.close()


async def test_an_old_stopped_job_does_not_hold_the_job_that_now_owns_the_session(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    live, job = await new_task(server, m, tmp_path)
    await until(lambda: m.get(job)["state"] == "done")
    m.db.update("agent_jobs", job, state="stopped")
    old = dict(m.db.rows("agent_jobs", "id=?", (job,))[0])
    new = old | {"id": "newer", "name": "newer", "state": "active", "created_at": old["created_at"] + 1}
    m.db.insert("agent_jobs", **new)
    assert server.task_job(live)["id"] == "newer" and live.task_over is False


async def test_the_newest_of_two_ended_task_jobs_decides_the_session(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    live, job = await new_task(server, m, tmp_path)
    await until(lambda: m.get(job)["state"] == "done")
    old = dict(m.db.rows("agent_jobs", "id=?", (job,))[0])
    m.db.update("agent_jobs", job, state="stopped", created_at=old["created_at"] - 5)
    m.db.insert("agent_jobs", **(old | {"id": "newer", "name": "newer", "state": "done"}))
    assert server.task_job(live)["id"] == "newer" and live.task_over is False
    await m.close()


# ── `k3code task --until-done`: the goal of its session ends it ──

UNTIL_DONE = "--until-done"


def failing_turns(server, monkeypatch, n: int, first: int = 0) -> None:
    """``n`` turns end in an error, after ``first`` good ones."""
    run, seen = server._run_one_turn, []

    async def turn(session, prompt, **kw):
        seen.append(prompt)
        if first < len(seen) <= first + n:
            session.last_error, session.last_exc = "boom", RuntimeError("boom")
            return "error", ""
        return await run(session, prompt, **kw)

    monkeypatch.setattr(server, "_run_one_turn", turn)


async def until_ended(manager, job_id) -> None:
    """The job is over or paused; the clock runs past every backoff."""

    async def poll():
        while manager.get(job_id)["state"] == "active":
            await manager.clock.advance(3600)
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 20)


async def test_an_until_done_task_ends_when_its_goal_is_judged_done(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["continue", "continue", "done"])
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until(lambda: m.get(job)["state"] != "active")
    row = m.get(job)
    assert (row["state"], row["stop_reason"], runs(m, job)) == ("done", "the goal is done", ["completed"])
    assert [goal for goal, _ in server.goal_judge.calls] == ["tidy up"] * 3 and len(texts(live, "user")) == 3
    assert server.goal_manager(live).state.status == "done"
    await m.close()


async def test_a_budget_cap_pauses_an_until_done_task_between_two_goal_turns(tmp_path, monkeypatch):
    # the reply says LOOP_COMPLETE and the tick is the last one of a --once job: neither ends this task
    server, m = job_server(tmp_path, monkeypatch, [{"type": "text", "text": "LOOP_COMPLETE"}])
    server.goal_judge = scripted_judge(["continue", "continue", "done"])
    spent = {"session": "", "kind": "call", "tokens_in": 1, "tokens_out": 0, "cost_usd": 0.0}
    monkeypatch.setattr(server.usage, "rows", lambda **_: [spent])
    live, job = await new_task(server, m, tmp_path, f"{UNTIL_DONE} --max-tokens 1")
    spent["session"] = live.session_id
    await until(lambda: m.get(job)["state"] != "active")
    row = m.get(job)
    assert row["state"] == "paused" and row["stop_reason"].startswith("budget: ")
    assert len(server.goal_judge.calls) == 1 and server.goal_manager(live).is_active()
    await m.close()


async def test_the_watchdog_and_the_boot_start_no_turn_beside_an_until_done_task(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    assert server.goal_manager(live).is_active() and not live.turn_in_flight
    assert await server.kick_goal(live, source="watchdog") is False
    await until(lambda: m.get(job)["state"] == "done")
    assert len(texts(live, "user")) == 1
    await m.close()


async def test_failed_turns_of_an_until_done_task_are_retried_and_never_fail_it(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["continue", "done"])
    failing_turns(server, monkeypatch, MAX_ERROR_STREAK + 1, first=1)
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until_ended(m, job)
    assert m.get(job)["state"] == "done" and sorted(runs(m, job)) == ["completed", *["failed"] * (MAX_ERROR_STREAK + 1)]
    sent = texts(live, "user")
    assert len(sent) == 2 and sent[1] != sent[0]  # the goal's own prompt, not the whole task again
    assert server.goal_manager(live).state.turns_used == 2  # a retry does not reset the goal's turn budget
    await m.close()


async def test_a_failed_first_turn_sends_the_whole_task_again(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    failing_turns(server, monkeypatch, 1)
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until_ended(m, job)
    assert texts(live, "user") == [m.get(job)["prompt"]]
    await m.close()


async def test_a_failed_turn_of_a_goal_that_is_gated_again_does_not_hold_the_task(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    mgr = server.goal_manager(live)
    mgr.pause("plan not approved")
    mgr.resume()
    mgr.pause("turn failed")
    assert mgr.plan_refused
    await until(mgr.is_active)
    await until(lambda: server.has_open_request(live.session_id))  # its plan is asked for again
    assert mgr.state.regate and runs(m, job) == ["running"]
    await m.close()


async def test_the_full_task_prompt_is_the_goals_own_turn(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    mgr = server.goal_manager(live)
    assert server._own_goal(live, mgr, m.get(job)["prompt"]) is not None  # its approved plan settles the goal's gate
    assert server._own_goal(live, mgr, "something else") is None
    await m.close()


@pytest.mark.parametrize("reason", ["user-paused", "plan not approved", "task stopped", None])
async def test_a_tick_does_not_resume_a_goal_that_waits_for_the_user(tmp_path, monkeypatch, reason):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])

    def act(live):
        mgr = server.goal_manager(live)
        mgr.pause(reason) if reason else mgr.clear()

    at_first_step(server, monkeypatch, act)
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    why = f"goal paused: {reason or 'the goal was cleared'}"
    await until(lambda: m.get(job)["state"] != "active")
    assert (m.get(job)["state"], m.get(job)["stop_reason"]) == ("paused", why)
    m.start(job)
    await until(lambda: m.get(job)["state"] != "active")
    assert (m.get(job)["state"], m.get(job)["stop_reason"]) == ("paused", why)
    assert len(runs(m, job)) == 2 and len(texts(live, "user")) == 1 and server.goal_judge.calls == []
    await m.close()


async def test_until_done_names_its_mode_and_excludes_once(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    origin = server.live[await m1.new_session(server, tmp_path)]
    assert "not both" in await slash(server, origin, "task create --once --until-done tidy up")
    assert m.list() == []
    assert "started: until done, " in await slash(server, origin, "task create --until-done tidy up")
    detail = await slash(server, origin, f"jobs status {m.list()[0]['id']}")
    assert "\n  until done\n" in detail and "max 1 turns" not in detail
    await m.close()


async def ended_job(server, m, tmp_path, monkeypatch, act) -> tuple[LiveSession, str]:
    """An until-done task whose first turn is over, and its job with it, after ``act(live)`` during its first step."""
    at_first_step(server, monkeypatch, act)
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until(lambda: m.get(job)["state"] != "active" and not live.turn_in_flight)
    return live, job


@pytest.mark.parametrize("how", ["task stop", "jobs stop"])
async def test_jobs_bg_alone_continues_a_stopped_until_done_task(tmp_path, monkeypatch, how):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    told = []
    monkeypatch.setattr(server, "notify_blocker", lambda _sid, text, **_kw: told.append(text))
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await stop_task(server, m, live, job, how)
    server._block_goal_for(live, "stopped")
    assert server.goal_manager(live).state.paused_reason == "task stopped"
    assert told == [f"Goal paused: its task is stopped. /jobs bg {job} continues both."]
    await slash(server, live, f"jobs bg {job}")
    await until(lambda: m.get(job)["state"] != "active")
    assert (m.get(job)["state"], m.get(job)["stop_reason"]) == ("done", "the goal is done")
    await m.close()


async def test_jobs_bg_runs_a_done_until_done_task_again(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done", "done"])
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until(lambda: m.get(job)["state"] == "done")
    await slash(server, live, f"jobs bg {job}")
    await until(lambda: m.get(job)["state"] == "done")
    assert len(server.goal_judge.calls) == 2 and len(texts(live, "user")) == 2
    await m.close()


@pytest.mark.parametrize(
    ("reason", "command"), [("user-paused", "unpause"), (None, "unpause"), ("user-paused", "goal resume")]
)
async def test_continuing_a_paused_until_done_task_continues_its_goal(tmp_path, monkeypatch, reason, command):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])

    def act(live):
        mgr = server.goal_manager(live)
        mgr.pause(reason) if reason else mgr.clear()

    live, job = await ended_job(server, m, tmp_path, monkeypatch, act)
    assert m.get(job)["state"] == "paused"
    await slash(server, live, command)
    assert server.goal_manager(live).is_active() and m.get(job)["state"] == "active"
    await until(lambda: m.get(job)["state"] != "active")
    assert (m.get(job)["state"], server.goal_manager(live).state.goal) == ("done", "tidy up")
    assert len(texts(live, "user")) == 2
    await m.close()


async def test_an_unpause_does_not_restart_a_done_goal(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    server.pause_task(live)
    mgr = server.goal_manager(live)
    state = mgr.state
    state.status = "done"
    mgr._save(state)
    server.unpause_task(live)
    await until(lambda: m.get(job)["state"] == "done")
    assert mgr.state.status == "done" and texts(live, "user") == []
    await m.close()


async def test_jobs_bg_asks_again_for_the_refused_plan_of_an_until_done_task(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    mgr = server.goal_manager(live)
    mgr.pause("plan not approved")
    await stop_task(server, m, live, job, "task stop")
    await slash(server, live, f"jobs bg {job}")
    assert mgr.is_active() and mgr.state.regate
    await until(lambda: server.has_open_request(live.session_id))
    await m.close()


async def test_a_pause_the_next_tick_retries_does_not_notify(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    told = []
    monkeypatch.setattr(server, "notify_blocker", lambda _sid, text, **_kw: told.append(text))
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    mgr = server.goal_manager(live)
    server._block_goal_for(live, "error")
    assert mgr.state.paused_reason == "turn failed" and told == []
    mgr.resume()
    server._block_goal_for(live, "needs_input")  # this one waits for the user
    assert len(told) == 1
    mgr.resume()
    m.pause(job)
    server._block_goal_for(live, "error")  # no tick comes to retry it
    assert len(told) == 2
    await m.close()


async def test_the_boot_leaves_an_until_done_goal_to_its_job(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    mgr = server.goal_manager(live)
    mgr.pause("daemon restart")
    assert await server.resume_goals() == 0  # no turn of its own
    assert mgr.is_active() and live.turn_task is None
    await until(lambda: m.get(job)["state"] != "active")
    assert m.get(job)["state"] == "done" and len(texts(live, "user")) == 1
    await m.close()


def scripted_turns(server, monkeypatch, outcomes, then="done") -> list[str]:
    """No model: turn ``i`` ends with ``outcomes[i]`` (a status), every later one with ``then``."""
    seen: list[str] = []

    async def turn(session, prompt, **_kw):
        seen.append(prompt)
        status = outcomes[len(seen) - 1] if len(seen) <= len(outcomes) else then
        failed = status == "error"
        session.last_error, session.last_exc = ("boom", RuntimeError("boom")) if failed else ("", None)
        return status, "" if failed else "ok"

    monkeypatch.setattr(server, "_run_one_turn", turn)
    return seen


def token_use(server, monkeypatch) -> list[dict]:
    """The usage rows the budget sees; empty until the test adds one."""
    rows: list[dict] = []
    monkeypatch.setattr(server.usage, "rows", lambda **_: list(rows))
    return rows


def one_token(live) -> dict:
    return {"session": live.session_id, "kind": "call", "tokens_in": 1, "tokens_out": 0, "cost_usd": 0.0}


async def in_backoff(server, m, tmp_path, flags="") -> tuple[LiveSession, str]:
    """An until-done task whose first turn failed; its job waits for the retry."""
    live, job = await new_task(server, m, tmp_path, f"{UNTIL_DONE} {flags}".strip())
    await until(lambda: runs(m, job) == ["failed"] and m.get(job)["error_streak"] == 1)
    assert m.get(job)["state"] == "active" and server.goal_manager(live).state.paused_reason == "turn failed"
    return live, job


async def test_a_goal_resume_during_the_backoff_runs_in_a_tick_under_the_budget(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["continue", "continue", "done"])
    turns, used = scripted_turns(server, monkeypatch, ["error"]), token_use(server, monkeypatch)
    live, job = await in_backoff(server, m, tmp_path, "--max-tokens 1")
    used.append(one_token(live))
    res = await m1.rpc(server, "slash.exec", {"session_id": live.session_id, "command": "goal resume"})
    assert res["result"].get("type") != "send" and not live.resume_prompt  # the client sends no prompt of its own
    await until(lambda: m.get(job)["state"] != "active")  # at once: the clock stands still
    assert m.get(job)["stop_reason"].startswith("budget: ") and m.get(job)["spent"]["tokens"] == 1
    assert len(turns) == 2 and sorted(runs(m, job)) == ["completed", "failed"]
    await m.close()


async def test_a_prompt_typed_between_two_ticks_does_not_run_the_goal_beside_the_job(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["continue", "continue", "done"])
    turns = scripted_turns(server, monkeypatch, ["error"])
    live, job = await in_backoff(server, m, tmp_path)
    server.goal_manager(live).resume()
    await asyncio.wait_for(server._run_turn(live, TypedPrompt("status?")), 10)
    assert turns[1:] == ["status?"] and server.goal_manager(live).is_active() and m.get(job)["state"] == "active"
    await m.close()


@pytest.mark.parametrize("reason", [None, "turn failed", "daemon restart"])
async def test_removing_a_task_pauses_its_goal(tmp_path, monkeypatch, reason):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["continue"])
    turns, used = scripted_turns(server, monkeypatch, []), token_use(server, monkeypatch)
    live, job = await new_task(server, m, tmp_path, f"{UNTIL_DONE} --max-tokens 1")
    used.append(one_token(live))
    await until(lambda: m.get(job)["state"] == "paused" and not live.turn_in_flight)
    mgr = server.goal_manager(live)
    assert mgr.is_active()  # the budget paused the job, not the goal
    if reason:
        mgr.pause(reason)
    await slash(server, live, f"jobs rm {job}")
    assert m.list() == [] and mgr.state.paused_reason == "task removed"
    assert await server.resume_goals() == 0 and await server.kick_goal(live, source="watchdog") is False
    assert len(turns) == 1
    await m.close()


async def test_removing_a_done_task_leaves_the_users_own_goal_alone(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until(lambda: m.get(job)["state"] == "done")
    server.goal_manager(live).set("something of my own")
    await slash(server, live, f"jobs rm {job}")
    assert server.goal_manager(live).is_active()
    await m.close()


async def test_a_kill_file_ends_an_until_done_task_after_the_turn(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    judged = scripted_judge(["continue", "done"])
    turns = scripted_turns(server, monkeypatch, [])
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)

    async def judge(*args, **kw):
        m.kill_path(job).parent.mkdir(parents=True, exist_ok=True)
        m.kill_path(job).touch()
        return await judged(*args, **kw)

    server.goal_judge = judge
    await until(lambda: m.get(job)["state"] != "active")
    assert (m.get(job)["state"], m.get(job)["stop_reason"], len(turns)) == ("stopped", "kill", 1)
    await m.close()


async def test_a_good_turn_starts_the_backoff_ladder_again(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    ticks = MAX_ERROR_STREAK + 1
    server.goal_judge = scripted_judge([*["continue"] * ticks, "done"])
    scripted_turns(server, monkeypatch, ["done", "error"] * ticks)
    backoff, streaks = m._backoff, []

    def spy(row, *args):
        streaks.append(row["error_streak"])
        backoff(row, *args)

    monkeypatch.setattr(m, "_backoff", spy)
    _live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until_ended(m, job)
    assert m.get(job)["state"] == "done" and streaks == [1] * ticks
    await m.close()


async def test_a_goal_pause_during_the_backoff_is_the_users_and_no_tick_undoes_it(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    turns = scripted_turns(server, monkeypatch, ["error"])
    live, job = await in_backoff(server, m, tmp_path)
    await slash(server, live, "goal pause")
    assert server.goal_manager(live).state.paused_reason == "user-paused"
    await until_ended(m, job)
    assert (m.get(job)["state"], m.get(job)["stop_reason"]) == ("paused", "goal paused: user-paused")
    assert len(turns) == 1 and server.goal_manager(live).state.paused_reason == "user-paused"
    await m.close()


async def test_a_goal_pause_does_not_hide_a_refused_plan(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    live, _job = await new_task(server, m, tmp_path, UNTIL_DONE)
    mgr = server.goal_manager(live)
    mgr.pause("plan not approved")
    await slash(server, live, "goal pause")
    assert mgr.plan_refused
    mgr.resume()
    assert mgr.state.regate  # the plan is asked for again before the task runs
    await m.close()


async def test_a_budget_cap_pauses_an_until_done_task_after_a_wandering_stop(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    turns, used = scripted_turns(server, monkeypatch, ["needs_input"]), token_use(server, monkeypatch)
    monkeypatch.setattr(server, "_goal_after_wander", lambda _session: "change approach")
    live, job = await new_task(server, m, tmp_path, f"{UNTIL_DONE} --max-tokens 1")
    used.append(one_token(live))
    await until(lambda: m.get(job)["state"] != "active")
    assert m.get(job)["state"] == "paused" and m.get(job)["stop_reason"].startswith("budget: ")
    assert len(turns) == 1 and server.goal_manager(live).is_active()
    await m.close()


@pytest.mark.parametrize("reason", ["halted", "provider unavailable"])
async def test_the_next_tick_retries_a_halted_or_unreachable_goal(tmp_path, monkeypatch, reason):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    monkeypatch.setattr(server, "_retry_forever_on", lambda: False)
    reasons = []

    async def turn(session, _prompt, **_kw):
        reasons.append(None)
        if len(reasons) > 1:
            return "done", "ok"
        if reason == "halted":
            return "halted", ""
        session.last_error, session.last_exc = "no provider", AllProvidersUnreachable("no provider")
        return "error", ""

    monkeypatch.setattr(server, "_run_one_turn", turn)
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until(lambda: server.goal_manager(live).state.status == "paused")
    assert server.goal_manager(live).state.paused_reason == reason
    await until_ended(m, job)
    assert m.get(job)["state"] == "done" and len(reasons) == 2
    await m.close()


@pytest.mark.parametrize("own", ["", "something else"])  # the task as the goal, or a goal the user set meanwhile
async def test_goal_resume_after_a_done_task_points_to_jobs_bg_which_keeps_the_budget(tmp_path, monkeypatch, own):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done", "continue"])
    turns, used = scripted_turns(server, monkeypatch, []), token_use(server, monkeypatch)
    live, job = await new_task(server, m, tmp_path, f"{UNTIL_DONE} --max-tokens 1")
    if own:
        server.goal_manager(live).set(own)
    await until(lambda: m.get(job)["state"] == "done")
    res = await m1.rpc(server, "slash.exec", {"session_id": live.session_id, "command": "goal resume"})
    assert f"/jobs bg {job}" in res["result"]["output"] and res["result"].get("type") != "send"
    assert server.goal_manager(live).state.status == "done" and not live.resume_prompt
    used.append(one_token(live))
    await slash(server, live, f"jobs bg {job}")
    await until(lambda: m.get(job)["state"] != "active")
    assert m.get(job)["stop_reason"].startswith("budget: ") and len(turns) == 2
    await m.close()


async def test_a_new_goal_after_a_done_task_is_free_also_its_resume(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    scripted_turns(server, monkeypatch, [])
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until(lambda: m.get(job)["state"] == "done")
    for command in ("goal something of my own", "goal resume"):
        res = await m1.rpc(server, "slash.exec", {"session_id": live.session_id, "command": command})
        assert res["result"]["type"] == "send"
        await asyncio.wait_for(server._run_turn(live, TypedPrompt(res["result"]["message"])), 10)
        assert server.goal_manager(live).state.status == "done"
    assert m.get(job)["ticks"] == 1
    await m.close()


def waiting_turns(server, monkeypatch) -> tuple[list[str], asyncio.Event]:
    """No model: every turn waits for the event, then ends as done."""
    seen, go_on = [], asyncio.Event()

    async def turn(_session, prompt, **_kw):
        seen.append(prompt)
        await go_on.wait()
        return "done", "ok"

    monkeypatch.setattr(server, "_run_one_turn", turn)
    return seen, go_on


async def test_a_goal_resume_during_a_tick_lets_the_tick_go_on(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    server.goal_judge = scripted_judge(["done"])
    turns, go_on = waiting_turns(server, monkeypatch)
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until(lambda: turns)
    await slash(server, live, "goal resume")
    await asyncio.sleep(0.05)
    go_on.set()
    await until(lambda: m.get(job)["state"] != "active")
    assert (m.get(job)["state"], runs(m, job), len(turns)) == ("done", ["completed"], 1)
    await m.close()


async def test_removing_a_task_during_a_tick_ends_the_turn_and_pauses_its_goal(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    turns, go_on = waiting_turns(server, monkeypatch)
    live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until(lambda: turns)
    await slash(server, live, f"jobs rm {job}")
    await until(lambda: not live.turn_in_flight)
    go_on.set()
    assert m.list() == [] and server.goal_manager(live).state.paused_reason == "task removed"
    assert await server.watchdog_tick() == [] and await server.resume_goals() == 0
    assert len(turns) == 1 and not live.turn_in_flight
    await m.close()


async def test_a_stopped_tick_that_still_unwinds_does_not_hide_the_new_one(tmp_path, monkeypatch):
    server, m = job_server(tmp_path, monkeypatch)
    started, unwind = [], asyncio.Event()

    async def run_prompt(*_a, **_kw):
        started.append(True)
        try:
            await asyncio.Event().wait()
        finally:
            if len(started) == 1:
                await unwind.wait()

    monkeypatch.setattr(m.runner, "run_prompt", run_prompt)
    _live, job = await new_task(server, m, tmp_path, UNTIL_DONE)
    await until(lambda: len(started) == 1)
    m.stop(job)
    m.start(job)
    await until(lambda: len(started) == 2)
    unwind.set()
    await until(lambda: "interrupted" in runs(m, job))
    m.tick_now(job)
    await asyncio.sleep(0.05)
    assert len(started) == 2 and runs(m, job).count("interrupted") == 1  # the new tick was not cancelled
    await m.close()
