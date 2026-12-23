"""Goal lifecycle across the daemon: boot resume (P1-1), graceful stop, kicks and the halt interplay."""

from __future__ import annotations

import asyncio

from k3code.agent.loop import AgentLoop
from k3code.automation.server_runner import ServerRunner
from k3code.errors import AllProvidersUnreachable, ChainExhausted
from k3code.gateway.sessions import SessionStore
from k3code.goals import GoalManager, GoalState, make_judge
from k3code.reliability import BudgetExceeded
from k3code.reliability.persistent_retry import TurnCancelled
from m1cmd_helpers import git_repo, make_server, new_session

NO_ADVISOR = {"advisor_on_goal": False}


async def test_run_gate_kills_the_whole_group_on_a_timeout(monkeypatch) -> None:
    """A timed-out gate must kill the whole process group, not just the sandbox shell: the check it runs is a
    separate process, and a survivor holds the pipes open so wait() blocks past the timeout. The shell runs in its
    own session (start_new_session), so killpg reaches only the gate's command."""
    from k3code import goals
    from k3code.reliability import sandbox

    class _HangingProc:
        pid = 4242

        async def communicate(self):
            await asyncio.sleep(60)
            return b"", b""

        def kill(self):  # the old code kills only the shell; this test asserts the group is killed instead
            pass

        async def wait(self):
            return -1

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(goals.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    async def fake_spawn(*_a, **_kw):
        return _HangingProc()

    monkeypatch.setattr(sandbox, "spawn_unattended_shell", fake_spawn)
    gate = goals.GoalGate(command="sleep 60", timeout_seconds=1)
    passed, code, tail = await goals.run_gate(gate, cwd=".")
    assert passed is False and code == -1 and "timed out" in tail
    assert killed == [(4242, goals.signal.SIGKILL)]  # the group of the shell's pid, SIGKILL


def scripted_judge(verdicts):
    calls: list[tuple[str, str]] = []

    async def judge(goal: str, response: str, evidence: str = ""):
        calls.append((goal, response))
        v = verdicts[min(len(calls) - 1, len(verdicts) - 1)]
        return v, f"verdict {v}", False, False

    judge.calls = calls  # type: ignore[attr-defined]
    return judge


def _goal(server, sid) -> GoalManager:
    return server.goal_manager(server.live_for(server.store.get(sid)))


def _persisted_goal(tmp_path, sid) -> GoalState | None:
    """The goal as the next boot would read it (a fresh handle: the server that wrote it is closed)."""
    stored = SessionStore(tmp_path / "sessions.db").get(sid)
    return GoalState.from_dict(stored.meta["goal"]) if stored and stored.meta.get("goal") else None


async def test_boot_resumes_an_active_goal_with_exactly_one_judged_turn(tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    first, _ = make_server(tmp_path, monkeypatch, replies=["working"], autonomy=NO_ADVISOR)
    sid = await new_session(first, repo)
    _goal(first, sid).set("ship the feature")
    await first.close()  # the daemon goes away with the goal still active

    second, provider = make_server(tmp_path, monkeypatch, replies=["the feature is shipped"], autonomy=NO_ADVISOR)
    judge = scripted_judge(["done"])
    second.goal_judge = judge
    assert await second.resume_goals() == 1
    await asyncio.wait_for(second.live[sid].turn_task, 20)
    assert len(judge.calls) == 1 and provider.n == 1
    assert _goal(second, sid).state.status == "done"
    await second.close()


async def test_graceful_stop_pauses_with_daemon_restart_and_next_boot_resumes(tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    first, _ = make_server(tmp_path, monkeypatch, replies=["x"], autonomy=NO_ADVISOR)
    sid = await new_session(first, repo)
    _goal(first, sid).set("long task")
    live = first.live_for(first.store.get(sid))

    async def hang(session, text):  # a turn that is still running when the daemon stops
        await asyncio.Event().wait()
        return "done", ""

    first._run_one_turn = hang  # type: ignore[method-assign]
    live.turn_task = asyncio.get_running_loop().create_task(first._run_turn(live, "go"))
    await asyncio.sleep(0.05)
    await first.close()
    state = _persisted_goal(tmp_path, sid)
    assert state.status == "paused" and state.paused_reason == "daemon restart"

    second, _ = make_server(tmp_path, monkeypatch, replies=["x"], autonomy=NO_ADVISOR)
    second.goal_judge = scripted_judge(["continue"])
    assert await second.resume_goals() == 1  # the paused-by-restart goal comes back
    assert _goal(second, sid).state.status == "active"
    second.live[sid].turn_task.cancel()
    await asyncio.gather(second.live[sid].turn_task, return_exceptions=True)
    await second.close()


async def test_boot_with_halt_set_runs_zero_turns(tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    first, _ = make_server(tmp_path, monkeypatch, replies=["x"], autonomy=NO_ADVISOR)
    sid = await new_session(first, repo)
    _goal(first, sid).set("held task")
    await first.halt_daemon("maintenance")
    await first.close()

    second, provider = make_server(tmp_path, monkeypatch, replies=["x"], autonomy=NO_ADVISOR)
    assert await second.resume_goals() == 0
    assert provider.n == 0
    await second.close()


def _notices(server, key_prefix: str) -> list[dict]:
    shown = [e["payload"] for e in server.event_log if e["type"] == "notification.show"]
    return [p for p in shown if str(p.get("key", "")).startswith(key_prefix)]


async def test_budget_exceeded_pauses_goal_as_needs_input_and_the_run_is_blocked(tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    server, _ = make_server(tmp_path, monkeypatch, replies=["x"], autonomy=NO_ADVISOR)
    sid = await new_session(server, repo)
    _goal(server, sid).set("spend the budget")

    async def over_budget(self, *args, **kwargs):
        raise BudgetExceeded("session token budget exceeded")
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(AgentLoop, "run", over_budget)
    result = await ServerRunner(server).run_prompt("go", session_id=sid)
    assert result.status == "blocked"  # not "completed", not a silent stop
    state = _goal(server, sid).state
    assert state.status == "paused" and state.paused_reason == "needs_input"
    assert len(_notices(server, "k3.goal.blocked")) == 1
    await server.close()


async def test_interrupted_turn_pauses_goal_with_a_reason_and_notifies(tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    server, _ = make_server(tmp_path, monkeypatch, replies=["x"], autonomy=NO_ADVISOR)
    sid = await new_session(server, repo)
    _goal(server, sid).set("get interrupted")

    async def cancelled(self, *args, **kwargs):
        raise TurnCancelled("cancelled while parked")
        yield  # pragma: no cover

    monkeypatch.setattr(AgentLoop, "run", cancelled)
    live = server.live_for(server.store.get(sid))
    status, _ = await server._run_turn(live, "go")
    assert status == "interrupted"
    state = _goal(server, sid).state
    assert state.status == "paused" and state.paused_reason == "interrupted"
    assert len(_notices(server, "k3.goal.blocked")) == 1
    await server.close()


async def test_exhausted_providers_pause_the_goal_with_a_reason_and_one_notification(tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    server, _ = make_server(tmp_path, monkeypatch, replies=["x"], autonomy=NO_ADVISOR)
    sid = await new_session(server, repo)
    _goal(server, sid).set("needs a provider")

    async def down(self, *args, **kwargs):
        raise ChainExhausted("all provider entries failed (last reason: server)", last_reason="server")
        yield  # pragma: no cover

    monkeypatch.setattr(AgentLoop, "run", down)
    result = await ServerRunner(server).run_prompt("go", session_id=sid)
    assert result.status == "failed"  # the run failed only after the retries the reliability layer allowed
    state = _goal(server, sid).state
    assert state.status == "paused" and state.paused_reason == "provider unavailable"
    assert len(_notices(server, "k3.goal.blocked")) == 1
    await server.close()


def _mem_manager(**kw) -> GoalManager:
    box: dict[str, dict | None] = {"goal": None}
    return GoalManager(lambda: box["goal"], lambda s: box.__setitem__("goal", s), **kw)


async def test_goal_without_turn_budget_never_pauses_and_reads_without_a_limit():
    mgr = _mem_manager()  # the default: no turn budget (it was 300)
    st = mgr.set("keep going")
    assert st.max_turns == 0 and mgr.snapshot()["max_turns"] == 0
    judge = scripted_judge(["continue"])
    for _ in range(400):
        decision = await mgr.evaluate_after_turn("still working", judge)
        assert decision.should_continue and decision.prompt
    assert mgr.state.status == "active" and mgr.state.turns_used == 400
    assert decision.message == "↻ Continuing toward goal (turn 400): verdict continue"
    assert mgr.status_line().startswith("Goal (active, 400 turns): keep going")


async def test_a_finite_turn_budget_still_pauses_and_an_explicit_zero_overrides_a_configured_one():
    mgr = _mem_manager(default_max_turns=2)
    mgr.set("bounded")
    judge = scripted_judge(["continue"])
    first = await mgr.evaluate_after_turn("x", judge)
    assert first.message == "↻ Continuing toward goal (1/2): verdict continue"
    second = await mgr.evaluate_after_turn("x", judge)
    assert not second.should_continue and mgr.state.paused_reason == "turn budget exhausted (2/2)"
    assert mgr.set("unbounded", max_turns=0).max_turns == 0  # /goal --turns 0: no limit despite the config


async def test_failing_check_pauses_after_20_retries_by_default_and_0_means_no_limit(monkeypatch):
    # issue #49: unlimited gate retries let a check that can never pass burn tokens until someone looked
    import k3code.goals as goals

    async def failing_gate(gate, *, cwd=None):
        return False, 1, "nope"

    monkeypatch.setattr(goals, "run_gate", failing_gate)
    judge = scripted_judge(["done"])
    mgr = _mem_manager()
    assert mgr.set("ship", check="exit 1").gates[0].max_retries == goals.DEFAULT_GATE_MAX_RETRIES == 20
    for n in range(1, 21):
        decision = await mgr.evaluate_after_turn("done!", judge)
        assert decision.should_continue and decision.verdict == "gate_failed"
        assert f"(attempt {n}/20):" in decision.prompt
    paused = await mgr.evaluate_after_turn("done!", judge)
    assert not paused.should_continue and mgr.state.status == "paused"
    assert mgr.state.paused_reason == "check exhausted 20 retries: $ exit 1"
    mgr.resume()  # /goal resume starts the count again
    assert mgr.state.gates[0].attempts == 0
    assert (await mgr.evaluate_after_turn("done!", judge)).should_continue

    unlimited = _mem_manager(default_gate_max_retries=0)  # goal.gate_max_retries: 0
    unlimited.set("ship", check="exit 1")
    for n in range(1, 31):
        decision = await unlimited.evaluate_after_turn("done!", judge)
        assert decision.should_continue and f"(attempt {n}):" in decision.prompt
    assert decision.message == "✗ Check failed (30 turns, attempt 30): $ exit 1"

    capped = _mem_manager(default_gate_max_retries=2)
    capped.set("ship", check="exit 1")
    assert (await capped.evaluate_after_turn("done!", judge)).message.endswith("attempt 1/2): $ exit 1")
    await capped.evaluate_after_turn("done!", judge)
    paused = await capped.evaluate_after_turn("done!", judge)
    assert not paused.should_continue and capped.state.paused_reason == "check exhausted 2 retries: $ exit 1"


async def test_the_judge_receives_the_turns_evidence_digest(tmp_path, monkeypatch):
    """Roadmap #172 §2: the judge sees what the turn's tools did, not only the agent's claim."""
    from k3code.providers.types import ToolCall
    from test_permissions_gateway import call, run_turn
    from test_permissions_gateway import make_server as scripted_server

    write = ToolCall(id="w1", name="write", arguments={"path": "fix.py", "content": "x = 1\n"})
    server, _ = scripted_server(
        tmp_path, [write, "all done, tests pass"], monkeypatch, mode="yolo", autonomy=NO_ADVISOR
    )
    await call(server, "session.create", {"cwd": str(tmp_path)})
    got: list[tuple[str, str, str]] = []

    async def judge(goal: str, response: str, evidence):
        got.append((goal, response, evidence.render()))
        return "continue", "no test ran", False, False

    server.goal_judge = judge
    server.goal_manager(server.session).set("fix the bug", max_turns=1)
    await run_turn(server, "fix the bug", [])
    assert len(got) == 1 and got[0][1] == "all done, tests pass"
    evidence = got[0][2]
    assert "No test/check command ran this turn." in evidence
    assert "Files written/edited: 1: fix.py" in evidence
    await server.close()


async def test_an_unparseable_judge_reply_ends_an_implicit_goal_at_once_but_a_goal_fails_open_20_times():
    """Auto-continue failed open on a reply that was not a verdict and ran more unattended turns; a /goal keeps
    that behaviour (the user set it), an implicit goal now ends on the first one, with a notice."""
    from k3code.goals import MAX_CONSECUTIVE_PARSE_FAILURES

    async def garbled(goal, response, evidence=None):
        return "continue", "judge reply was not JSON: 'sure!'", True, False

    implicit = _mem_manager()
    implicit.set("fix the parser", implicit=True, max_turns=8)
    decision = await implicit.evaluate_after_turn("I changed parse()", garbled)
    assert not decision.should_continue and decision.prompt is None
    assert implicit.state is None and decision.status == "cleared"
    assert decision.message.startswith("↻ Auto-continue stopped: the completion judge's reply was not a verdict")

    assert MAX_CONSECUTIVE_PARSE_FAILURES == 20  # it was 3: a judge that cannot answer says nothing about the work
    explicit = _mem_manager()
    explicit.set("fix the parser")
    for _ in range(MAX_CONSECUTIVE_PARSE_FAILURES - 1):
        decision = await explicit.evaluate_after_turn("working", garbled)
        assert decision.should_continue and explicit.state.status == "active"
    decision = await explicit.evaluate_after_turn("working", garbled)
    assert not decision.should_continue and explicit.state.status == "paused"
    assert (
        explicit.state.paused_reason
        == f"judge returned unparseable output {MAX_CONSECUTIVE_PARSE_FAILURES} turns in a row"
    )


def _replying_judge(reply: str):
    """The real judge over a model that always gives ``reply``: the verdict goes through the parser."""

    async def complete(system: str, user: str) -> str:
        return reply

    return make_judge(complete)


async def test_a_goal_judged_unachievable_goes_on_with_a_prompt_to_try_another_way():
    judge = _replying_judge('{"verdict": "unachievable", "reason": "the API has no such endpoint"}')
    mgr = _mem_manager()
    mgr.set("export the data")
    for _ in range(1, 31):  # not terminal, however often it is judged so
        decision = await mgr.evaluate_after_turn("this cannot be done", judge)
        assert decision.should_continue and decision.verdict == "unachievable" and mgr.state.status == "active"
    assert decision.message == (
        "↻ Goal judged out of reach, trying another way (turn 30): the API has no such endpoint"
    )
    assert "\n```text\nexport the data\n```" in decision.prompt and "the API has no such endpoint" in decision.prompt
    for told in ("different approach", "smaller sub-problems", "other tools", "Record briefly what you tried"):
        assert told in decision.prompt
    assert "do not bypass permissions, safety refusals or denied tool calls" in decision.prompt
    assert "destructive action" in decision.prompt


async def test_an_unachievable_verdict_still_spends_the_turn_budget_and_ends_an_implicit_goal():
    judge = scripted_judge(["unachievable"])
    mgr = _mem_manager()
    mgr.set("bounded", max_turns=2)
    assert (await mgr.evaluate_after_turn("no way", judge)).should_continue
    assert not (await mgr.evaluate_after_turn("no way", judge)).should_continue
    assert mgr.state.paused_reason == "turn budget exhausted (2/2)"

    implicit = _mem_manager()  # an ordinary prompt: the reply that it cannot be done is its answer
    implicit.set("is it possible?", implicit=True, max_turns=8)
    decision = await implicit.evaluate_after_turn("no", judge)
    assert not decision.should_continue and decision.message == "" and implicit.state is None


async def test_a_goal_that_needs_the_user_pauses_and_says_what_for():
    mgr = _mem_manager()
    mgr.set("deploy it")
    judge = _replying_judge('{"verdict": "blocked", "reason": "the deploy needs your approval"}')
    decision = await mgr.evaluate_after_turn("may I deploy?", judge)
    assert not decision.should_continue and decision.prompt is None and mgr.state.status == "paused"
    assert mgr.state.paused_reason == "needs your input: the deploy needs your approval"
    assert "unachievable" not in decision.message


async def test_a_failed_check_does_not_tell_the_agent_to_give_up_or_to_weaken_it(monkeypatch):
    import k3code.goals as goals

    async def failing_gate(gate, *, cwd=None):
        return False, 1, "nope"

    monkeypatch.setattr(goals, "run_gate", failing_gate)
    mgr = _mem_manager()
    mgr.set("ship", check="exit 1")
    prompt = (await mgr.evaluate_after_turn("done!", scripted_judge(["done"]))).prompt
    assert "and stop" not in prompt and "try another way" in prompt
    assert "never weaken, skip or edit the check" in prompt


FOREVER = {"retry_forever": True}


def _transport_failing_judge(fails: int):
    """A judge whose model call fails transport-style ``fails`` times, then verdicts done."""
    calls: list[tuple[str, str]] = []

    async def judge(goal: str, response: str, evidence: str = ""):
        calls.append((goal, response))
        if len(calls) <= fails:
            return "continue", "judge error: Timeout", False, True
        return "done", "the work is complete", False, False

    judge.calls = calls  # type: ignore[attr-defined]
    return judge


async def test_retry_forever_parks_on_transient_error_then_resumes_and_completes(tmp_path, monkeypatch):
    """Mid-goal transient error parks (stays active, never failed) and the next turn completes on judge agree."""
    repo = git_repo(tmp_path / "repo")
    server, _ = make_server(
        tmp_path, monkeypatch, replies=["the feature is shipped"], autonomy=NO_ADVISOR, reliability=FOREVER
    )
    sid = await new_session(server, repo)
    _goal(server, sid).set("ship the feature")
    assert server._retry_forever_on()  # the flag reads without a schema change

    calls = {"n": 0}
    real_run = AgentLoop.run

    async def flaky(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ChainExhausted("all provider entries failed (last reason: server)", last_reason="server")
        async for ev in real_run(self, *args, **kwargs):
            yield ev

    monkeypatch.setattr(AgentLoop, "run", flaky)
    server.goal_judge = scripted_judge(["done"])
    result = await ServerRunner(server).run_prompt("go", session_id=sid)

    # The transient turn failed at the provider layer, but the goal parked: still active, never done, never failed.
    assert result.status == "failed"
    parked = _goal(server, sid).state
    assert parked.status == "active" and parked.waiting_on_providers
    assert _persisted_goal(tmp_path, sid).status == "active"  # the park survives a daemon restart

    # Recovery: the next turn runs, the judge agrees, and only then the goal completes.
    result = await ServerRunner(server).run_prompt("go", session_id=sid)
    assert result.status == "completed"
    done = _goal(server, sid).state
    assert done.status == "done" and not done.waiting_on_providers
    await server.close()


async def test_retry_forever_never_completes_on_an_error_path(tmp_path, monkeypatch):
    """Provider errors and judge transport failures never write status done, with or without retry_forever."""
    from k3code import goals as goals_mod

    repo = git_repo(tmp_path / "repo")
    server, _ = make_server(tmp_path, monkeypatch, replies=["x"], autonomy=NO_ADVISOR, reliability=FOREVER)
    sid = await new_session(server, repo)
    mgr = _goal(server, sid)
    mgr.set("never auto-complete me")

    # Judge transport failures fail open forever instead of pausing after 5.
    transport = _transport_failing_judge(fails=goals_mod.MAX_CONSECUTIVE_TRANSPORT_FAILURES + 2)
    for _ in range(goals_mod.MAX_CONSECUTIVE_TRANSPORT_FAILURES + 2):
        decision = await mgr.evaluate_after_turn("partial work", transport, retry_forever=True)
        assert decision.status != "done" and decision.verdict == "continue"
    assert mgr.state.status == "active"  # still running, not paused and certainly not done

    # A provider outage mid-run parks the goal; done is unreachable from any error path.
    async def down(self, *args, **kwargs):
        raise AllProvidersUnreachable("down", attempts=3)
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(AgentLoop, "run", down)
    result = await ServerRunner(server).run_prompt("go", session_id=sid)
    assert result.status == "failed"
    state = _goal(server, sid).state
    assert state.status == "active" and state.waiting_on_providers
    assert state.status != "done"
    await server.close()


async def test_retry_forever_waiting_goal_resumes_after_restart_without_spending_kick_budget(tmp_path, monkeypatch):
    """A goal parked on a transient error is active on disk: the next boot re-kicks it, free of kick budget."""
    repo = git_repo(tmp_path / "repo")
    first, _ = make_server(tmp_path, monkeypatch, replies=["x"], autonomy=NO_ADVISOR, reliability=FOREVER)
    sid = await new_session(first, repo)
    mgr = _goal(first, sid)
    mgr.set("survive the restart")
    mgr.note_wait("all provider entries failed (last reason: server)")
    await first.close()  # the daemon dies mid-park: the wait must persist as active
    assert _persisted_goal(tmp_path, sid).status == "active"

    second, provider = make_server(
        tmp_path, monkeypatch, replies=["the feature is shipped"], autonomy=NO_ADVISOR, reliability=FOREVER
    )
    second.goal_judge = scripted_judge(["done"])
    assert await second.resume_goals() == 1  # restart-storm safe mode stays intact: halted/storm boots kick 0
    await asyncio.wait_for(second.live[sid].turn_task, 20)
    assert _goal(second, sid).state.status == "done"
    # The recovery re-kick consumed no kick budget: a parked goal can outwait any outage.
    assert _goal(second, sid).recent_kicks(__import__("time").time()) == []
    await second.close()
