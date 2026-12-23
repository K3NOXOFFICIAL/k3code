"""A /goal keeps working: an unanswered request is a refusal the goal goes on after, and a wandering stop starts a
turn that must change approach. Neither may run the gated tool, and neither may repeat for ever."""

from __future__ import annotations

import asyncio

import pytest

from k3code.automation.server_runner import ServerRunner
from k3code.autonomy.plan_first import GateResult
from k3code.gateway.server import MAX_UNANSWERED, MAX_WANDER_STOPS, TASK_RESUME_PROMPT, ApprovalTimeout, TypedPrompt
from k3code.providers.types import Message, StreamEvent, ToolCall, Usage
from k3code.router import Router, build_chain
from m1cmd_helpers import cmd, make_server, rpc
from test_agent_view_stop import KEEP_GOING


class _Scripted:
    """One reply per model call: a list of tool calls, or a final text; ``rest`` once the script is used up."""

    name = "fake"
    base_url = "https://fake.test"

    def __init__(self, steps, rest="done") -> None:
        self.steps, self.rest, self.n = steps, rest, 0
        self.seen: list[list[Message]] = []

    async def stream(self, messages, tools, model, *, max_tokens=8192, temperature=None):
        if not tools:  # a side call (scope check, title): not part of the script
            yield StreamEvent(type="done", message=Message(role="assistant", content="{}"), usage=Usage())
            return
        self.seen.append(list(messages))
        step = self.steps[self.n] if self.n < len(self.steps) else self.rest
        self.n += 1
        if callable(step):
            step = step(self.n)
        calls, text = (step, None) if isinstance(step, list) else ([], step)
        yield StreamEvent(type="done", message=Message(role="assistant", content=text, tool_calls=calls), usage=Usage())

    async def aclose(self) -> None:
        pass


def _call(i: int, name: str, **args) -> ToolCall:
    return ToolCall(id=f"c{i}", name=name, arguments=args)


def _search(n: int) -> list[ToolCall]:
    return [_call(n, "glob", pattern=f"*.x{n}")]


def _setup(tmp_path, monkeypatch, steps, rest="done", *, goal="ship it", **settings):
    server, _ = make_server(tmp_path, monkeypatch, **settings)
    provider = _Scripted(steps, rest)
    server.providers = [provider]
    server.router = Router(build_chain([provider], [["m"]]), max_retries=0)
    live = server.live_for(server.store.create(cwd=str(tmp_path)))
    if goal:
        server.goal_manager(live).set(goal)
    statuses: list[str] = []

    async def judge(goal, last, evidence):
        statuses.append(server.goal_manager(live).state.status)
        return "done", "ok", False, False

    server.goal_judge = judge
    server.approval_timeout_s = 0.05
    return server, live, provider, statuses


def _tool_results(provider) -> str:
    return "\n".join(str(m.content) for m in provider.seen[-1] if m.role == "tool")


# ── unanswered requests ──


async def test_an_unanswered_approval_is_denied_and_the_goal_goes_on(tmp_path, monkeypatch):
    steps = [[_call(1, "bash", command="touch gated.txt")]]
    server, live, provider, statuses = _setup(tmp_path, monkeypatch, steps)
    status, _ = await server._run_turn(live, "go")
    assert status == "done" and provider.n == 2  # the same turn went on after the refusal
    assert statuses == ["active"]  # the goal was still active when the turn was judged
    told = _tool_results(provider)
    assert "NOT approved" in told and "do not work around it" in told and "Continue with other work" in told
    assert any(b["kind"] == "approval" and "No answer" in b["text"] for b in server.blockers.pending())
    await server.close()


@pytest.mark.parametrize("mode", ["default", "auto"])
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("bash", {"command": "touch gated.txt"}),
        ("write", {"path": "gated.txt", "content": "x"}),
        ("sudo_run", {"command": "touch gated.txt", "reason": "r"}),
    ],
)
async def test_a_timeout_never_runs_the_gated_tool(tmp_path, monkeypatch, tool, args, mode):
    """Not on the timeout, not on an "always" that arrives after it, and no rule is left that would allow it later."""
    from k3code import sudo_run
    from k3code.permissions.engine import PermissionMode

    ran: list[str] = []

    async def as_root(command, *a, **k):
        ran.append(command)
        return {"stdout": ""}

    monkeypatch.setattr(sudo_run, "run_as_root", as_root)
    server, live, provider, _ = _setup(tmp_path, monkeypatch, [[_call(1, tool, **args)]])
    live.set_mode(PermissionMode(mode))
    asked: list[str] = []
    late: list[str] = []
    ask = server._ask_client
    wait_for = asyncio.wait_for

    async def note_ids(fut, timeout):
        late.extend(server._server_request_futures)
        return await wait_for(fut, timeout)

    monkeypatch.setattr("k3code.gateway.server.asyncio.wait_for", note_ids)

    async def spy(method, params, session_id, **kw):
        before = set(server._open_requests)
        try:
            return await ask(method, params, session_id, **kw)
        except ApprovalTimeout:
            asked.append(method)
            assert set(server._open_requests) == before and not server._server_request_futures
            raise

    monkeypatch.setattr(server, "_ask_client", spy)
    if mode == "auto":  # auto mode decides by itself: force the prompt, the path under test
        decide = live.perms.decide

        def ask_first(*a, **k):
            decision = decide(*a, **k)
            decision.action = "ask"
            return decision

        monkeypatch.setattr(type(live.perms), "decide", lambda self, *a, **k: ask_first(*a, **k))
    await server._run_turn(live, "go")
    assert asked and late  # the prompt was shown and timed out
    for req_id in late:
        server._resolve_server_request(req_id, {"result": {"choice": "always", "value": "pw"}})
    assert not (tmp_path / "gated.txt").exists() and ran == []
    assert live.perms.session_rules == []
    assert "NOT approved" in _tool_results(provider)
    await server.close()


async def test_unanswered_requests_without_progress_pause_the_goal_at_the_limit(tmp_path, monkeypatch):
    server, live, _, _ = _setup(tmp_path, monkeypatch, [])
    mgr = server.goal_manager(live)

    async def unanswered():
        with pytest.raises(ApprovalTimeout):
            await server._ask_client("approval", {"command": "x"}, live.session_id)

    for _ in range(MAX_UNANSWERED - 1):
        await unanswered()
    assert mgr.state.status == "active"
    server.approval_timeout_s = 5
    monkeypatch.setattr(  # an answer in between: somebody is there, so the count starts again
        server, "active_list_changed", lambda: [f.set_result({}) for f in server._server_request_futures.values()]
    )
    await server._ask_client("approval", {"command": "x"}, live.session_id)
    monkeypatch.undo()
    server.approval_timeout_s = 0.01
    for _ in range(MAX_UNANSWERED - 1):
        await unanswered()
    assert mgr.state.status == "active"
    await unanswered()
    assert mgr.state.status == "paused" and mgr.state.paused_reason == "approval timeout"
    await server.close()


async def test_an_unanswered_high_risk_plan_still_pauses_the_goal(tmp_path, monkeypatch):
    """The next goal turn is not gated again: going on would run the plan nobody approved."""
    server, live, _, _ = _setup(tmp_path, monkeypatch, [])
    assert await server._confirm_plan(live, "drop the database", "high") is False
    assert server.goal_manager(live).state.status == "paused"
    await server.close()


async def test_an_unanswered_exit_plan_is_not_a_rejection_to_revise(tmp_path, monkeypatch):
    from k3code.permissions.engine import PermissionMode

    server, live, provider, statuses = _setup(tmp_path, monkeypatch, [[_call(1, "exit_plan", plan="do it")]])
    live.set_mode(PermissionMode.PLAN)
    await server._run_turn(live, "go")
    assert live.perms.mode is PermissionMode.PLAN  # still no edits
    told = _tool_results(provider)
    assert "NOT approved" in told and "call exit_plan again" not in told
    mgr = server.goal_manager(live)
    assert mgr.state.status == "paused" and mgr.state.paused_reason == "plan not approved"
    assert provider.n == 2 and statuses == []  # no judge, no continuation
    assert mgr.resume().regate  # /goal resume asks for the plan again
    await server.close()


async def test_an_unanswered_exit_plan_without_a_goal_changes_nothing_else(tmp_path, monkeypatch):
    from k3code.permissions.engine import PermissionMode

    server, live, provider, _ = _setup(tmp_path, monkeypatch, [[_call(1, "exit_plan", plan="do it")]], goal="")
    live.set_mode(PermissionMode.PLAN)
    status, _ = await server._run_turn(live, "go")
    assert status == "done" and provider.n == 2 and server.goal_manager(live).state is None
    await server.close()


# ── wandering ──

#: no checkpoint: these tests are about the stops that come after it
LIMITS = {"loop_limits": {"wander_note": 0, "wander_stop": 4, "wander_recoveries": 0}}


async def test_a_wandering_stop_keeps_the_goal_and_the_next_turn_is_told_to_change(tmp_path, monkeypatch):
    steps = [_search] * 4 + [[_call(90, "glob", pattern="*.last")], "here is the result"]
    server, live, provider, statuses = _setup(tmp_path, monkeypatch, steps, reliability=LIMITS)
    status, _ = await server._run_turn(live, "go")
    assert status == "done" and provider.n == 6 and statuses == ["active"]
    prompt = [m.content for m in provider.seen[4] if m.role == "user"][-1]
    assert prompt.startswith("<system-reminder>\n[loop guard] Your last turn was stopped") and "ship it" in prompt
    assert server.goal_manager(live).state.turns_used == 2  # the stopped turn spends the turn budget too
    await server.close()


async def test_the_third_wandering_stop_in_a_row_pauses_the_goal(tmp_path, monkeypatch):
    server, live, provider, statuses = _setup(tmp_path, monkeypatch, [], _search, reliability=LIMITS)
    status, _ = await server._run_turn(live, "go")
    state = server.goal_manager(live).state
    assert status == "needs_input" and statuses == []
    assert state.status == "paused" and state.paused_reason == "needs_input"
    assert provider.n == 4 * MAX_WANDER_STOPS == 12
    await server.close()


async def test_a_changed_file_starts_the_wandering_stops_again(tmp_path, monkeypatch):
    from k3code.permissions.engine import PermissionMode

    write = [_call(50, "write", path="a.txt", content="x")]
    steps = [_search] * 8 + [write]
    server, live, provider, _ = _setup(tmp_path, monkeypatch, steps, _search, reliability=LIMITS)
    live.set_mode(PermissionMode.YOLO)
    await server._run_turn(live, "go")
    assert (tmp_path / "a.txt").exists() and provider.n == 8 + 1 + 4 * MAX_WANDER_STOPS
    await server.close()


async def test_wandering_without_a_goal_still_waits_for_the_user(tmp_path, monkeypatch):
    server, live, provider, _ = _setup(tmp_path, monkeypatch, [], _search, goal="", reliability=LIMITS)
    status, _ = await server._run_turn(live, "go")
    assert status == "needs_input" and provider.n == 4
    await server.close()


async def test_a_refusal_stop_in_the_same_step_as_a_wandering_one_still_pauses_the_goal(tmp_path, monkeypatch):
    from k3code.reliability.loopguard import LoopGuard

    guard = LoopGuard(wander_stop=1, wander_recoveries=0, deny_stop=1)
    guard.observe_tool_result("glob", {}, None)
    assert guard.stop_kind == "wander"
    guard.observe_denial("deny rule")
    assert guard.stop_kind == "deny"
    guard.observe_tool_result("glob", {}, None)
    assert guard.stop_kind == "deny"
    server, live, _, _ = _setup(tmp_path, monkeypatch, [])
    server._ensure_router()
    live.reliability = type("R", (), {"loop_guard": guard})()
    assert server._goal_after_wander(live) is None
    live.reliability = None
    await server.close()


async def test_the_checkpoint_comes_before_the_stops_and_goal_resume_renews_both(tmp_path, monkeypatch):
    limits = {"loop_limits": {"wander_note": 0, "wander_stop": 4}}  # wander_recoveries: the default
    server, live, provider, _ = _setup(tmp_path, monkeypatch, [], _search, reliability=limits)

    def checkpoints() -> int:
        return sum("Checkpoint: answer this message" in str(seen[-1].content) for seen in provider.seen)

    await server._run_turn(live, "go")
    state = server.goal_manager(live).state
    one_run = 4 + 1 + 4 * MAX_WANDER_STOPS  # the calls before the checkpoint, its answer, then the stops
    assert provider.n == one_run and checkpoints() == 1  # going on by itself did not renew it
    assert state.status == "paused" and state.paused_reason == "needs_input"
    server.session = live
    resumed = await cmd(server, "/goal resume", live.session_id)
    submitted = await rpc(server, "prompt.submit", {"session_id": live.session_id, "text": resumed["message"]})
    assert "error" not in submitted
    await asyncio.wait_for(live.turn_task, 20)
    assert provider.n == 2 * one_run and checkpoints() == 2
    assert server.goal_manager(live).state.status == "paused"
    await server.close()


# ── a k3task ──


def _k3task(server, live) -> None:
    live.background = True
    live.stored.meta |= {"no_subagents": True, "background": True}
    server.store.save(live.stored)


def _prompts(live) -> list[str]:
    return [str(m["content"]) for m in live.stored.messages if m["role"] == "user"]


@pytest.mark.parametrize("during", [True, False])
async def test_a_wandering_stop_does_not_drive_a_paused_k3task_on(tmp_path, monkeypatch, during):
    def pause_and_search(n):  # the user pauses during the step that ends in the stop
        if during:
            server.pause_task(live)
        return _search(n)

    server, live, provider, statuses = _setup(
        tmp_path, monkeypatch, [_search] * 3 + [pause_and_search], reliability=LIMITS
    )
    _k3task(server, live)
    if not during:  # paused before: only what the user types runs
        server.pause_task(live)
    status, _ = await server._run_turn(live, TypedPrompt("go"))
    assert status == "paused" and provider.n == 4 and statuses == [] and _prompts(live) == ["go"]
    assert live.task_paused and server.goal_manager(live).state.status == "active"
    server.unpause_task(live)
    await asyncio.wait_for(live.turn_task, 20)
    assert provider.n == 5 and statuses == ["active"] and _prompts(live)[-1] == TASK_RESUME_PROMPT
    await server.close()


async def test_an_unpause_during_a_wandering_turn_does_not_run_the_goal_twice(tmp_path, monkeypatch):
    def unpause_and_search(n):
        server.unpause_task(live)
        assert TASK_RESUME_PROMPT in live.pending_prompts
        return _search(n)

    server, live, provider, _ = _setup(
        tmp_path, monkeypatch, [_search, unpause_and_search], _search, reliability=LIMITS
    )
    _k3task(server, live)
    server.pause_task(live)
    await server._run_turn(live, TypedPrompt("how far are you?"))
    assert provider.n == 4 * MAX_WANDER_STOPS and server.goal_manager(live).state.status == "paused"
    assert TASK_RESUME_PROMPT not in _prompts(live) and live.pending_prompts == []
    await server.close()


async def test_a_refused_plan_of_a_paused_k3task_is_asked_again_for_the_goal(tmp_path, monkeypatch):
    server, live, _, _ = _setup(tmp_path, monkeypatch, [])
    _k3task(server, live)
    mgr = server.goal_manager(live)
    mgr.set_regate(True)  # the plan was refused while the k3task was pausing
    server.pause_task(live)
    gated: list[tuple[str, bool]] = []

    async def passing(session, text):
        gated.append((text, session.regate))
        return GateResult(prompt=text)

    monkeypatch.setattr(server.autonomy, "prepare", passing)
    expected = mgr.continuation_prompt()
    server.unpause_task(live)
    await asyncio.wait_for(live.turn_task, 20)
    assert "ship it" in expected and gated == [(expected, True)] and not mgr.state.regate
    await server.close()


@pytest.mark.parametrize("goal_cmd", ["", "resume, then pause"])
@pytest.mark.parametrize("answer", ["deny", None])
async def test_an_unpaused_k3task_asks_again_for_the_plan_that_was_refused(tmp_path, monkeypatch, answer, goal_cmd):
    """Paused after the refusal: the goal is paused too, and the unpause prompt must not run its task ungated."""
    plan = "## Goal\nwrite a.txt"
    write = [_call(9, "write", path="a.txt", content="x")]
    gate = {"gate_unattended": True}  # else a background session is never gated in the first place
    server, live, provider, _ = _setup(tmp_path, monkeypatch, [plan, plan, plan, write], autonomy=gate)
    _k3task(server, live)
    asked: list[str] = []

    async def client(method, params, session_id, *, pause_goal=False):
        asked.append(params["command"])
        if answer is None:
            server._block_on_timeout(session_id, method, pause_goal=pause_goal)
            raise ApprovalTimeout("nobody")
        return {"choice": answer}

    monkeypatch.setattr(server, "_ask_client", client)
    _gated(live)
    mgr = server.goal_manager(live)
    await server._run_turn(live, mgr.kick_prompt())
    assert mgr.state.status == "paused" and mgr.state.paused_reason == "plan not approved" and mgr.state.regate
    if goal_cmd:
        mgr.resume()
        mgr.pause()

    server.pause_task(live)
    server.unpause_task(live)
    await asyncio.wait_for(live.turn_task, 20)
    assert len(asked) == 2 and provider.n == 2  # planned and asked again; refused again, so nothing ran
    assert mgr.state.status == "paused" and mgr.state.regate and not (tmp_path / "a.txt").exists()

    answer = "session"
    server.pause_task(live)
    server.unpause_task(live)
    await asyncio.wait_for(live.turn_task, 20)
    assert len(asked) == 3 and (tmp_path / "a.txt").exists() and not mgr.state.regate
    await server.close()


async def _refused_k3task(tmp_path, monkeypatch, *, while_asked=None):
    """A k3task whose goal's plan the user just denied. ``while_asked`` runs once, while the plan is shown."""
    hooks = [while_asked] if while_asked else []
    write = [_call(9, "write", path="a.txt", content="x")]
    gate = {"gate_unattended": True}  # else a background session is never gated in the first place
    server, live, provider, _ = _setup(tmp_path, monkeypatch, ["## Goal\nwrite a.txt", write], autonomy=gate)
    _k3task(server, live)
    server.session = live

    async def deny(*a, **k):
        while hooks:
            await hooks.pop()(server, live)
        return {"choice": "deny"}

    monkeypatch.setattr(server, "_ask_client", deny)
    _gated(live)
    live.turn_task = asyncio.create_task(server._run_turn(live, server.goal_manager(live).kick_prompt()))
    await asyncio.wait_for(live.turn_task, 20)
    assert server.goal_manager(live).plan_refused
    return server, live, provider


async def test_a_keeper_does_not_run_a_goal_whose_plan_was_refused(tmp_path, monkeypatch):
    server, live, provider = await _refused_k3task(tmp_path, monkeypatch)
    before = _prompts(live)
    sent = await rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": live.session_id})
    await asyncio.wait_for(live.turn_task, 20)
    assert provider.n == 1 and _prompts(live) == before  # the planner's call only
    assert "plan was not approved" in sent["error"]["message"]
    assert "the user stopped this session" not in sent["error"]["message"]  # the keeper would exit on that

    assert "error" not in await rpc(server, "prompt.submit", {"session_id": live.session_id, "text": "what happened?"})
    await asyncio.wait_for(live.turn_task, 20)
    assert provider.n > 1 and "what happened?" in _prompts(live)  # the user's own prompt runs as before

    server.goal_manager(live).clear()  # the refused task is gone: the keeper goes on
    assert "error" not in await rpc(server, "prompt.submit", {**KEEP_GOING, "session_id": live.session_id})
    await asyncio.wait_for(live.turn_task, 20)
    await server.close()


async def test_a_job_tick_is_held_while_its_sessions_goal_plan_is_refused(tmp_path, monkeypatch):
    server, live, provider = await _refused_k3task(tmp_path, monkeypatch)
    before = _prompts(live)
    result = await ServerRunner(server).run_prompt("tick", session_id=live.session_id)
    assert provider.n == 1 and _prompts(live) == before
    assert result.extra.get("held")  # a job looks again later, and counts no failure
    other = await ServerRunner(server).run_prompt("tick", cwd=str(tmp_path))  # a job with its own session
    assert not other.extra.get("held") and provider.n > 1
    await server.close()


async def test_prompts_queued_behind_a_refused_plan_wait_unless_the_user_sent_them(tmp_path, monkeypatch):
    async def queue(server, live):
        live.resume_prompt = "the prompt of an earlier /goal resume"
        for params in (KEEP_GOING, {"text": live.resume_prompt}, {"text": "SKILL BODY", "automated": True}):
            sent = await rpc(server, "prompt.submit", {**params, "session_id": live.session_id})
            assert sent["result"]["status"] == "queued"

    server, live, _ = await _refused_k3task(tmp_path, monkeypatch, while_asked=queue)
    assert _prompts(live)[-1] == "SKILL BODY"  # a command the user typed: the TUI sends its expansion as automated
    assert KEEP_GOING["text"] not in _prompts(live) and live.resume_prompt not in _prompts(live)
    assert live.pending_prompts == [KEEP_GOING["text"], live.resume_prompt]
    await server.close()


# ── a plan nobody approved ──


def _gated(live) -> None:
    live.scope_override = "large"  # the scope gate runs a planning turn, and asks for the plan's approval


async def test_a_plain_text_plan_nobody_approves_never_runs(tmp_path, monkeypatch):
    write = [_call(2, "write", path="a.txt", content="x")]
    server, live, provider, _ = _setup(tmp_path, monkeypatch, ["## Goal\nwrite a.txt", write], goal="")
    _gated(live)
    status, text = await server._run_turn(live, "write a.txt")
    assert status == "done" and "Plan not approved" in text
    assert provider.n == 1 and live.turn_gate.refused  # the planner's call only
    await server.close()


async def test_an_error_after_an_unanswered_plan_never_runs_the_task(tmp_path, monkeypatch):
    """The planner's next model call fails: an error of the gate runs the task directly, but not past a refusal."""

    def fail(n):
        raise ValueError("planner broke")

    steps = [[_call(1, "exit_plan", plan="write a.txt")], fail]
    server, live, provider, _ = _setup(tmp_path, monkeypatch, steps, goal="")
    _gated(live)
    _, text = await server._run_turn(live, "write a.txt")
    assert provider.n == 2 and "Plan not approved" in text
    await server.close()


async def test_a_gate_that_raises_the_timeout_fails_closed(tmp_path, monkeypatch):
    server, live, provider, _ = _setup(tmp_path, monkeypatch, [], goal="")

    async def prepare(session, text):
        raise ApprovalTimeout("nobody")

    monkeypatch.setattr(server.autonomy, "prepare", prepare)
    _, text = await server._run_turn(live, "write a.txt")
    assert provider.n == 0 and "Plan not approved" in text and live.turn_gate.refused
    await server.close()


async def test_an_unanswered_plan_of_the_scope_gate_pauses_the_goal(tmp_path, monkeypatch):
    server, live, provider, statuses = _setup(tmp_path, monkeypatch, [[_call(1, "exit_plan", plan="do it")], "ok"])
    _gated(live)
    await server._run_turn(live, server.goal_manager(live).kick_prompt())
    state = server.goal_manager(live).state
    assert state.status == "paused" and state.paused_reason == "plan not approved" and state.regate
    assert provider.n == 2 and statuses == []  # the planner's two calls: no judge, no continuation
    await server.close()


async def test_a_denied_plan_pauses_the_goal(tmp_path, monkeypatch):
    server, live, provider, statuses = _setup(tmp_path, monkeypatch, ["## Goal\ndo it"])

    async def deny(*a, **k):
        return {"choice": "deny"}

    monkeypatch.setattr(server, "_ask_client", deny)
    _gated(live)
    await server._run_turn(live, "go")
    state = server.goal_manager(live).state
    assert state.status == "paused" and state.paused_reason == "plan not approved"
    assert provider.n == 1 and statuses == []
    await server.close()


async def test_a_resumed_goal_with_a_refused_plan_is_gated_again(tmp_path, monkeypatch):
    write = [_call(9, "write", path="a.txt", content="x")]
    server, live, provider, _ = _setup(
        tmp_path, monkeypatch, ["## Goal\ndo it", "## Goal\ndo it", "## Goal\ndo it", write]
    )
    choice = "deny"

    async def answer(*a, **k):
        return {"choice": choice}

    monkeypatch.setattr(server, "_ask_client", answer)
    _gated(live)
    await server._run_turn(live, "go")
    mgr = server.goal_manager(live)
    mgr.resume()
    await server.close()

    # a daemon restart between /goal resume and the turn
    server, _ = make_server(tmp_path, monkeypatch)
    server.providers = [provider]
    server.router = Router(build_chain([provider], [["m"]]), max_retries=0)
    monkeypatch.setattr(server, "_ask_client", answer)
    live = server.live_for(server.store.get(live.session_id))
    mgr = server.goal_manager(live)

    async def judge(goal, last, evidence):
        return "done", "ok", False, False

    server.goal_judge = judge
    await server._run_turn(live, mgr.continuation_prompt())
    assert mgr.state.status == "paused" and mgr.state.paused_reason == "plan not approved"
    assert provider.n == 2 and not (tmp_path / "a.txt").exists()

    choice = "once"
    mgr.resume()
    await server._run_turn(live, mgr.continuation_prompt())
    assert provider.n > 3 and not mgr.state.regate
    await server.close()


@pytest.mark.parametrize("preapproved", [False, True])
async def test_an_unrelated_prompt_does_not_clear_a_refused_goal_plan(tmp_path, monkeypatch, preapproved):
    server, live, _, _ = _setup(tmp_path, monkeypatch, [])
    mgr = server.goal_manager(live)
    mgr.set_regate(True)
    mgr.pause("plan not approved")
    mgr.resume()
    prepare = server.autonomy.prepare
    gated: list[tuple[str, bool]] = []

    async def passing(session, text):
        gated.append((text, session.regate))
        return GateResult(prompt=text)

    monkeypatch.setattr(server.autonomy, "prepare", passing)
    await server._run_one_turn(live, "what time is it")
    assert mgr.state.regate

    if preapproved:  # a plan approved for another task must not stand in for the goal's own

        async def refuse(*a, **k):
            return {"choice": "deny"}

        monkeypatch.setattr(server, "_ask_client", refuse)
        monkeypatch.setattr(server.autonomy, "prepare", prepare)
        live.preapproved_plan = {"plan": "another task"}
        await server._run_one_turn(live, mgr.continuation_prompt())
        assert live.turn_gate.refused and mgr.state.regate
    else:
        goal_prompt = mgr.continuation_prompt()
        await server._run_one_turn(live, goal_prompt)
        assert gated[-1] == (goal_prompt, True) and not mgr.state.regate
    await server.close()


async def test_resume_marks_a_goal_paused_for_its_plan_before_the_field_existed(tmp_path, monkeypatch):
    server, live, _, _ = _setup(tmp_path, monkeypatch, [])
    mgr = server.goal_manager(live)
    mgr.pause("plan not approved")
    assert not mgr.state.regate
    assert mgr.resume().regate
    await server.close()


async def test_a_wandering_planner_does_not_send_the_goal_on_without_a_plan(tmp_path, monkeypatch):
    server, live, provider, _ = _setup(tmp_path, monkeypatch, [], _search, reliability=LIMITS)
    _gated(live)
    status, _ = await server._run_turn(live, "go")
    state = server.goal_manager(live).state
    assert status == "needs_input" and provider.n == 4  # the planning turn only
    assert state.status == "paused" and state.paused_reason == "needs_input"
    await server.close()


async def test_a_wandering_stop_the_goal_goes_on_after_asks_the_user_nothing(tmp_path, monkeypatch):
    server, live, _, _ = _setup(tmp_path, monkeypatch, [_search] * 4, reliability=LIMITS)
    sent: list[tuple[str, dict]] = []
    states: list[str] = []
    emit = live.emit
    monkeypatch.setattr(live, "emit", lambda t, p=None, **k: (sent.append((t, p or {})), emit(t, p, **k)))
    monkeypatch.setattr(server, "active_list_changed", lambda: states.append(live.state))
    status, _ = await server._run_turn(live, "go")
    assert status == "done" and any("goes on after a wandering stop" in str(p.get("text")) for _, p in sent)
    assert not [p for t, p in sent if t == "error"]
    assert "needs_input" not in states and "needs_input" not in [p.get("state") for _, p in sent]
    await server.close()
