"""Consecutive read-only tool calls of one model reply run concurrently; everything else is a barrier."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

from k3code.agent.loop import AgentLoop, ApprovalResult
from k3code.config import McpServerConfig
from k3code.confio import ConfigError, validate
from k3code.extratools import register_mcp_tools
from k3code.mcpclient import McpManager, McpToolInfo
from k3code.permissions import Decision
from k3code.permissions.state import mcp_parallel_servers
from k3code.providers.types import Message, StreamEvent, ToolCall, ToolSpec, Usage
from k3code.router import Router, build_chain
from k3code.userhooks import Hook, HookRunner

FAKE_SERVER = Path(__file__).parent / "fake_mcp_server.py"
PARAMS = {"type": "object", "properties": {}}


class ScriptedProvider:
    def __init__(self, replies: list[Message]):
        self._replies = replies
        self._n = 0
        self.name = "fake"
        self.base_url = "https://fake.test"

    async def stream(self, messages, tools, model, *, max_tokens=8192, temperature=None):
        msg = self._replies[self._n] if self._n < len(self._replies) else Message(role="assistant", content="done")
        self._n += 1
        yield StreamEvent(type="done", message=msg, usage=Usage())

    async def aclose(self):
        pass


def make_loop(tmp: Path, replies: list[list[ToolCall]], **kw) -> AgentLoop:
    provider = ScriptedProvider([Message(role="assistant", content=None, tool_calls=c) for c in replies])
    router = Router(build_chain([provider], [["fake-model"]]), max_retries=0)
    kw.setdefault("permission_mode", "yolo")
    return AgentLoop(router, system_prompt="t", max_turns=5, cwd=tmp, **kw)


def register(loop: AgentLoop, name: str, log: list[str], *, side_effect: bool, delay: float = 0.0) -> None:
    async def handler(args, cwd=None):
        log.append(f"start {name}")
        await asyncio.sleep(delay)
        log.append(f"end {name}")
        return {"content": f"{name} ok"}

    loop.tools.register(ToolSpec(name=name, description=name, parameters=PARAMS, side_effect=side_effect), handler)


async def run(loop: AgentLoop) -> list[Message]:
    out = []
    async for event in loop.run("go"):
        if event.type == "done" and event.message and event.message.role == "tool":
            out.append(event.message)
    return out


def calls_for(*names: str) -> list[ToolCall]:
    return [ToolCall(id=f"c{i}", name=n, arguments={}) for i, n in enumerate(names)]


@pytest.mark.serial  # wall-clock limit; load-sensitive under the 8-worker run, passes alone
@pytest.mark.asyncio
async def test_independent_reads_run_concurrently_and_report_in_call_order(tmp_path):
    log: list[str] = []
    loop = make_loop(tmp_path, [calls_for("slow_a", "slow_b", "slow_c")])
    for n in ("slow_a", "slow_b", "slow_c"):
        register(loop, n, log, side_effect=False, delay=0.3)
    began = time.monotonic()
    results = await run(loop)
    elapsed = time.monotonic() - began
    assert elapsed < 0.7, elapsed  # sequential would take 0.9 s
    assert [m.tool_call_id for m in results] == ["c0", "c1", "c2"]
    assert log[:3] == ["start slow_a", "start slow_b", "start slow_c"]


@pytest.mark.asyncio
async def test_a_write_between_reads_is_a_barrier(tmp_path):
    log: list[str] = []
    loop = make_loop(tmp_path, [calls_for("r1", "r2", "w", "r3", "r4")])
    for n in ("r1", "r2", "r3", "r4"):
        register(loop, n, log, side_effect=False, delay=0.05)
    register(loop, "w", log, side_effect=True, delay=0.05)
    results = await run(loop)
    assert [m.tool_call_id for m in results] == ["c0", "c1", "c2", "c3", "c4"]
    assert log.index("start w") > log.index("end r1") and log.index("start w") > log.index("end r2")
    assert log.index("start r3") > log.index("end w") and log.index("start r4") > log.index("end w")
    assert log.index("start r2") < log.index("end r1")  # the two reads before the write did overlap


@pytest.mark.asyncio
async def test_a_call_that_would_ask_keeps_its_batch_sequential(tmp_path):
    log: list[str] = []
    asked: list[str] = []
    loop = make_loop(tmp_path, [calls_for("r1", "r2", "r3")], permission_mode="ask")
    for n in ("r1", "r2", "r3"):
        register(loop, n, log, side_effect=False, delay=0.05)

    def decide(tool, args, *, headless=False):
        return Decision(action="ask") if tool == "r2" else Decision(action="allow")

    loop.permissions.decide = decide  # type: ignore[method-assign]

    async def approve(tool, args, decision):
        asked.append(tool)
        assert log[-1].startswith("end")  # nothing else is running while the prompt is up
        return ApprovalResult(choice="once")

    loop.approval_callback = approve
    results = await run(loop)
    assert asked == ["r2"]
    assert log == ["start r1", "end r1", "start r2", "end r2", "start r3", "end r3"]
    assert [m.tool_call_id for m in results] == ["c0", "c1", "c2"]


@pytest.mark.asyncio
async def test_unchanged_read_pointer_names_the_step_of_the_original_read(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("hello\n")
    g = tmp_path / "b.txt"
    g.write_text("world\n")

    def read(call_id: str, path: Path) -> ToolCall:
        return ToolCall(id=call_id, name="read", arguments={"path": str(path)})

    loop = make_loop(tmp_path, [[read("a", f), read("b", g)], [read("a2", f), read("b2", g)]])
    results = {m.tool_call_id: m.content for m in await run(loop)}
    assert results["a2"].startswith("[unchanged since the read at step 1 (call a)")
    assert results["b2"].startswith("[unchanged since the read at step 2 (call b)")


@pytest.mark.asyncio
async def test_transcript_is_saved_once_per_tool_batch_not_per_result(tmp_path):
    log: list[str] = []
    loop = make_loop(tmp_path, [calls_for("a", "b", "c")])
    for n in ("a", "b", "c"):
        register(loop, n, log, side_effect=False)
    saves: list[int] = []
    real = loop.reliability.save_transcript
    loop.reliability.save_transcript = lambda msgs: (saves.append(len(msgs)), real(msgs))[1]
    await run(loop)
    # system + user + assistant = 3 messages before the batch; the 3 results land together in ONE save (6),
    # never as the intermediate 4 and 5 that one-save-per-result produced
    assert 6 in saves and 4 not in saves and 5 not in saves, saves


def register_task(loop: AgentLoop, log: list[str], delay: float = 0.05) -> None:
    """A stand-in for the sub-agent ``task`` tool (side_effect=True, as the real one)."""

    async def handler(args, cwd=None):
        log.append(f"start task{args['n']}")
        await asyncio.sleep(delay)
        log.append(f"end task{args['n']}")
        return {"content": f"task{args['n']} ok"}

    params = {"type": "object", "properties": {"n": {"type": "integer"}}}
    loop.tools.register(ToolSpec(name="task", description="task", parameters=params, side_effect=True), handler)


def task_calls(*items: str) -> list[ToolCall]:
    """``"t"`` is a task call, any other name a call of that tool; ids are c0, c1, ..."""
    return [
        ToolCall(id=f"c{i}", name="task", arguments={"n": i})
        if n == "t"
        else ToolCall(id=f"c{i}", name=n, arguments={})
        for i, n in enumerate(items)
    ]


@pytest.mark.asyncio
async def test_task_calls_of_one_reply_run_together_but_never_with_reads_or_other_side_effects(tmp_path):
    """Starting sub-agents is the one side-effect call that batches: only with other task calls (a child may change
    what a read of the same batch would see); every other side-effect tool stays a barrier."""
    log: list[str] = []
    loop = make_loop(tmp_path, [task_calls("t", "t", "r", "t", "t", "w", "w2")])
    register_task(loop, log)
    register(loop, "r", log, side_effect=False, delay=0.05)
    register(loop, "w", log, side_effect=True, delay=0.05)
    register(loop, "w2", log, side_effect=True, delay=0.05)
    results = await run(loop)
    assert [m.tool_call_id for m in results] == [f"c{i}" for i in range(7)]
    assert log.index("start task1") < log.index("end task0")  # the first two overlap
    assert log.index("start r") > max(log.index("end task0"), log.index("end task1"))
    assert log.index("start task3") > log.index("end r")
    assert log.index("start task4") < log.index("end task3")  # the second pair overlaps too
    assert log[-4:] == ["start w", "end w", "start w2", "end w2"]


@pytest.mark.asyncio
async def test_task_calls_that_would_ask_run_one_after_the_other(tmp_path):
    log: list[str] = []
    loop = make_loop(tmp_path, [task_calls("t", "t")], permission_mode="ask")
    register_task(loop, log)
    loop.permissions.decide = lambda tool, args, *, headless=False: Decision(action="ask")  # type: ignore[method-assign]

    async def approve(tool, args, decision):
        return ApprovalResult(choice="once")

    loop.approval_callback = approve
    await run(loop)
    assert log == ["start task0", "end task0", "start task1", "end task1"]


READ_ONLY = {"readOnlyHint": True}


def mcp_loop(tmp: Path, log: list[str], names: list[str], *, hints=None, trusted=(), parallel=(), **kw) -> AgentLoop:
    """A loop whose reply calls the ``docs`` server's tools ``names``, wired as the gateway wires a session."""
    loop = make_loop(tmp, [calls_for(*(f"mcp__docs__{n}" for n in names))], **kw)
    infos = {}
    for n in names:
        info = McpToolInfo("docs", n, n, PARAMS, dict(READ_ONLY if hints is None else hints.get(n, READ_ONLY)))
        infos[info.qualified] = info
        register(loop, info.qualified, log, side_effect=True, delay=0.05)  # as extratools registers every MCP tool
    loop.permissions.mcp_lookup = infos.get
    loop.permissions.mcp_trusted_servers = frozenset(trusted)
    loop.permissions.mcp_parallel_servers = frozenset(parallel)
    return loop


def most_at_once(log: list[str]) -> int:
    running = most = 0
    for line in log:
        running += 1 if line.startswith("start") else -1
        most = max(most, running)
    return most


@pytest.mark.asyncio
async def test_read_only_calls_of_a_trusted_mcp_server_overlap_and_report_in_call_order(tmp_path):
    log: list[str] = []
    loop = mcp_loop(tmp_path, log, ["a", "b"], trusted=["docs"], permission_mode="ask")
    results = await run(loop)
    assert log[:2] == ["start mcp__docs__a", "start mcp__docs__b"]
    assert [m.tool_call_id for m in results] == ["c0", "c1"]


@pytest.mark.asyncio
async def test_results_keep_the_models_order_when_a_later_mcp_call_finishes_first(tmp_path):
    log: list[str] = []
    loop = mcp_loop(tmp_path, log, ["slow", "fast"], trusted=["docs"])
    register(loop, "mcp__docs__slow", log, side_effect=True, delay=0.2)
    results = await run(loop)
    assert log[-2:] == ["end mcp__docs__fast", "end mcp__docs__slow"]
    assert [(m.tool_call_id, m.content) for m in results] == [
        ("c0", "mcp__docs__slow ok"),
        ("c1", "mcp__docs__fast ok"),
    ]


@pytest.mark.asyncio
async def test_mcp_parallel_servers_opts_in_every_tool_of_a_server(tmp_path):
    log: list[str] = []
    loop = mcp_loop(tmp_path, log, ["a", "b"], hints={"a": {}, "b": {}}, parallel=["docs"])
    await run(loop)
    assert most_at_once(log) == 2


@pytest.mark.parametrize(
    ("hints", "trusted", "parallel"),
    [
        ({"b": {"readOnlyHint": False}}, ["docs"], []),  # a write
        ({"b": {}}, ["docs"], []),  # no hint
        ({"b": {"readOnlyHint": True, "destructiveHint": True}}, ["docs"], []),
        ({}, [], []),  # read-only by its own word, but nobody trusts the server
        ({}, ["other"], ["other"]),
    ],
)
@pytest.mark.asyncio
async def test_mcp_calls_nobody_vouches_for_run_alone(tmp_path, hints, trusted, parallel):
    log: list[str] = []
    loop = mcp_loop(tmp_path, log, ["a", "b", "c"], hints=hints, trusted=trusted, parallel=parallel)
    results = await run(loop)
    assert most_at_once(log) == 1
    assert [m.tool_call_id for m in results] == ["c0", "c1", "c2"]


@pytest.mark.asyncio
async def test_parallel_mcp_calls_that_need_approval_still_ask_one_at_a_time(tmp_path):
    log: list[str] = []
    asked: list[str] = []
    loop = mcp_loop(
        tmp_path, log, ["a", "b"], hints={"a": {}, "b": {}}, parallel=["docs"], permission_mode="ask", headless=False
    )

    async def approve(tool, args, decision):
        asked.append(tool)
        return ApprovalResult(choice="once")

    loop.approval_callback = approve
    await run(loop)
    assert asked == ["mcp__docs__a", "mcp__docs__b"]  # mcp.parallel_servers grants nothing
    assert most_at_once(log) == 1


@pytest.mark.asyncio
async def test_mcp_calls_a_pre_tool_use_hook_sees_run_alone(tmp_path):
    log: list[str] = []
    loop = mcp_loop(tmp_path, log, ["a", "b"], trusted=["docs"])
    loop.hooks = HookRunner([Hook(event="PreToolUse", matcher="mcp__docs__b", command="true")])
    await run(loop)
    assert most_at_once(log) == 1


@pytest.mark.asyncio
async def test_a_parallel_batch_holds_at_most_eight_calls(tmp_path):
    log: list[str] = []
    names = [f"t{i}" for i in range(10)]
    loop = mcp_loop(tmp_path, log, names, trusted=["docs"])
    results = await run(loop)
    assert most_at_once(log) == 8
    assert log.index("start mcp__docs__t8") > max(log.index(f"end mcp__docs__t{i}") for i in range(8))
    assert [m.tool_call_id for m in results] == [f"c{i}" for i in range(10)]


@pytest.mark.asyncio
async def test_mcp_calls_and_sub_agents_never_share_a_batch(tmp_path):
    log: list[str] = []
    loop = mcp_loop(tmp_path, log, ["a", "b"], trusted=["docs"])
    a, b = calls_for("mcp__docs__a", "mcp__docs__b")
    task = ToolCall(id="c2", name="task", arguments={"n": 2})
    register_task(loop, log)
    assert list(loop._batches([a, b, task])) == [[a, b], [task]]
    assert list(loop._batches([task, a, b])) == [[task], [a, b]]


def register_failing(loop: AgentLoop, name: str, log: list[str]) -> None:
    async def handler(args, cwd=None):
        log.append(f"start {name}")
        await asyncio.sleep(0.02)
        log.append(f"end {name}")
        return {"error": f"{name} failed"}

    loop.tools.register(ToolSpec(name=name, description=name, parameters=PARAMS, side_effect=True), handler)


def recorded(loop: AgentLoop) -> dict[str, str]:
    """The tool results in the turn's history, by call id."""
    return {m.tool_call_id: m.content for m in loop.turn_messages if m.role == "tool"}


@pytest.mark.asyncio
async def test_calls_that_may_write_never_run_past_the_failed_call_limit(tmp_path):
    log: list[str] = []
    names = [f"t{i}" for i in range(6)]
    loop = mcp_loop(tmp_path, log, names, hints=dict.fromkeys(names, {}), parallel=["docs"], max_tool_errors=2)
    for n in names:
        register_failing(loop, f"mcp__docs__{n}", log)
    await run(loop)
    assert most_at_once(log) == 2
    assert [line for line in log if line.startswith("start")] == ["start mcp__docs__t0", "start mcp__docs__t1"]
    assert list(recorded(loop)) == ["c0", "c1"]
    assert loop.escalation_reason == "tool_errors"


@pytest.mark.asyncio
async def test_a_batch_that_may_write_counts_the_failures_of_the_calls_before_it(tmp_path):
    log: list[str] = []
    names = [f"t{i}" for i in range(5)]
    loop = make_loop(tmp_path, [calls_for("w", *(f"mcp__docs__{n}" for n in names))], max_tool_errors=3)
    infos = {i.qualified: i for i in (McpToolInfo("docs", n, n, PARAMS, {}) for n in names)}
    loop.permissions.mcp_lookup = infos.get
    loop.permissions.mcp_parallel_servers = frozenset({"docs"})
    for n in ("w", *infos):
        register_failing(loop, n, log)
    await run(loop)
    assert list(recorded(loop)) == ["c0", "c1", "c2"]  # one failed alone, so two more may


@pytest.mark.asyncio
async def test_every_read_of_a_batch_that_trips_the_failed_call_limit_is_recorded(tmp_path):
    log: list[str] = []
    names = [f"t{i}" for i in range(6)]
    loop = mcp_loop(tmp_path, log, names, trusted=["docs"], max_tool_errors=2)
    for n in names:
        register_failing(loop, f"mcp__docs__{n}", log)
    results = await run(loop)
    assert most_at_once(log) == 6
    assert [m.tool_call_id for m in results] == list(recorded(loop)) == [f"c{i}" for i in range(6)]
    assert loop.escalation_reason == "tool_errors"


@pytest.mark.asyncio
async def test_a_cancelled_batch_keeps_the_finished_result_and_marks_the_cut_one(tmp_path):
    log: list[str] = []
    loop = mcp_loop(tmp_path, log, ["fast", "slow"], trusted=["docs"])
    register(loop, "mcp__docs__slow", log, side_effect=True, delay=30)
    turn = asyncio.create_task(run(loop))
    async with asyncio.timeout(10):
        while "end mcp__docs__fast" not in log:
            await asyncio.sleep(0.01)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    got = recorded(loop)
    assert list(got) == ["c0", "c1"]
    assert got["c0"] == "mcp__docs__fast ok"
    assert "interrupted" in got["c1"].lower()
    assert "end mcp__docs__slow" not in log


@pytest.mark.asyncio
async def test_a_read_after_an_mcp_call_that_may_write_sees_what_it_wrote(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("old\n")
    read = ToolCall(id="c1", name="read", arguments={"path": str(f)})
    loop = make_loop(tmp_path, [[*calls_for("mcp__docs__w"), read]])
    loop.permissions.mcp_lookup = {"mcp__docs__w": McpToolInfo("docs", "w", "w", PARAMS, {})}.get
    loop.permissions.mcp_parallel_servers = frozenset({"docs"})

    async def handler(args, cwd=None):
        await asyncio.sleep(0.1)
        f.write_text("new\n")
        return {"content": "written"}

    loop.tools.register(ToolSpec(name="mcp__docs__w", description="w", parameters=PARAMS, side_effect=True), handler)
    await run(loop)
    assert "new" in recorded(loop)["c1"] and "old" not in recorded(loop)["c1"]


@pytest.mark.asyncio
async def test_a_call_that_raises_lets_its_siblings_finish_and_both_are_recorded(tmp_path):
    log: list[str] = []
    loop = mcp_loop(tmp_path, log, ["a", "b"], trusted=["docs"])
    real = loop.reliability.journal_intent

    def journal_intent(call, *, side_effect):
        if call.id == "c0":
            raise OSError("disk full")
        real(call, side_effect=side_effect)

    loop.reliability.journal_intent = journal_intent  # type: ignore[method-assign]
    with pytest.raises(OSError, match="disk full"):
        await run(loop)
    assert log == ["start mcp__docs__b", "end mcp__docs__b"]
    got = recorded(loop)
    assert "disk full" in got["c0"] and got["c1"] == "mcp__docs__b ok"


@pytest.mark.asyncio
async def test_calls_to_a_real_mcp_server_overlap(tmp_path):
    """Through McpManager and extratools' registration: both calls are at the server before either answers."""
    log: list[str] = []
    mgr = McpManager({"fake": McpServerConfig(command=sys.executable, args=[str(FAKE_SERVER)])})
    try:
        await mgr.ensure_started()
        real = mgr._send

        async def send(runner, tool, args):
            log.append(f"start {args['seconds']}")
            res = await real(runner, tool, args)
            log.append(f"end {args['seconds']}")
            return res

        mgr._send = send  # type: ignore[method-assign]
        calls = [
            ToolCall(id=f"c{i}", name="mcp__fake__sleep", arguments={"seconds": s}) for i, s in enumerate((0.6, 0.1))
        ]
        loop = make_loop(tmp_path, [calls])
        register_mcp_tools(loop.tools, mgr)
        loop.permissions.mcp_lookup = mgr.find
        loop.permissions.mcp_parallel_servers = frozenset({"fake"})
        results = await run(loop)
    finally:
        await mgr.close()
    assert log == ["start 0.6", "start 0.1", "end 0.1", "end 0.6"]
    assert [(m.tool_call_id, m.content) for m in results] == [("c0", "slept"), ("c1", "slept")]


def test_parallel_servers_is_a_list_of_server_names():
    validate({"mcp": {"parallel_servers": ["docs", "github"]}})
    assert mcp_parallel_servers({"parallel_servers": ["docs"]}) == {"docs"}
    assert mcp_parallel_servers({}) == mcp_parallel_servers(None) == frozenset()
    for bad in ("docs", [5], [""], [" "], {"docs": True}):
        with pytest.raises(ConfigError, match="mcp.parallel_servers"):
            validate({"mcp": {"parallel_servers": bad}})
        assert mcp_parallel_servers({"parallel_servers": bad}) == frozenset()
