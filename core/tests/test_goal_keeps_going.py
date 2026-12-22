"""A /goal keeps working: an unanswered request is a refusal the goal goes on after, and a wandering stop starts a
turn that must change approach. Neither may run the gated tool, and neither may repeat for ever."""

from __future__ import annotations

import asyncio

import pytest

from k3code.autonomy.plan_first import GateResult
from k3code.gateway.server import MAX_UNANSWERED, MAX_WANDER_STOPS, ApprovalTimeout
from k3code.providers.types import Message, StreamEvent, ToolCall, Usage
from k3code.router import Router, build_chain
from m1cmd_helpers import make_server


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

    server, live, provider, _ = _setup(tmp_path, monkeypatch, [[_call(1, "exit_plan", plan="do it")]])
    live.set_mode(PermissionMode.PLAN)
    await server._run_turn(live, "go")
    assert live.perms.mode is PermissionMode.PLAN  # still no edits
    told = _tool_results(provider)
    assert "NOT approved" in told and "call exit_plan again" not in told
    await server.close()


# ── wandering ──

LIMITS = {"loop_limits": {"wander_note": 0, "wander_stop": 4}}


async def test_a_wandering_stop_keeps_the_goal_and_the_next_turn_is_told_to_change(tmp_path, monkeypatch):
    steps = [_search] * 4 + [[_call(90, "glob", pattern="*.last")], "here is the result"]
    server, live, provider, statuses = _setup(tmp_path, monkeypatch, steps, reliability=LIMITS)
    status, _ = await server._run_turn(live, "go")
    assert status == "done" and provider.n == 6 and statuses == ["active"]
    prompt = [m.content for m in provider.seen[4] if m.role == "user"][-1]
    assert prompt.startswith("[loop guard] Your last turn was stopped") and "ship it" in prompt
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

    guard = LoopGuard(wander_stop=1, deny_stop=1)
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
    assert state.status == "paused" and state.paused_reason == "approval timeout" and state.regate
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
