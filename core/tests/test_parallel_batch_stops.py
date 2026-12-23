"""A batch that may write never runs past max_tool_errors, and its results are saved before any is shown."""

from __future__ import annotations

from pathlib import Path

from k3code.agent.loop import AgentLoop
from k3code.providers.types import Message, StreamEvent, ToolCall, ToolSpec, Usage
from k3code.reliability import Reliability, ReliabilitySettings
from k3code.router import Router, build_chain


class _OneReply:
    """Asks for ``calls`` in its first reply, then says "done"."""

    name = "fake"
    base_url = "https://fake.test"

    def __init__(self, calls: list[ToolCall]) -> None:
        self.calls = calls

    async def stream(self, messages, tools, model, *, max_tokens=8192, temperature=None):
        calls, self.calls = self.calls, []
        msg = Message(role="assistant", content=None if calls else "done", tool_calls=calls)
        yield StreamEvent(type="done", message=msg, usage=Usage())

    async def aclose(self) -> None:
        pass


def _task_loop(tmp: Path, n: int, result: dict, *, max_tool_errors: int = 0) -> tuple[AgentLoop, list[int]]:
    """A loop whose model starts ``n`` sub-agents at once; each returns ``result``. Also: which of them ran."""
    settings = ReliabilitySettings()
    settings.flags.netwatch = settings.flags.persistent_retry = settings.flags.journal = False
    calls = [ToolCall(id=f"c{i}", name="task", arguments={"n": i}) for i in range(n)]
    loop = AgentLoop(
        Router(build_chain([_OneReply(calls)], [["m"]]), max_retries=0),
        system_prompt="t",
        permission_mode="yolo",
        cwd=tmp,
        max_tool_errors=max_tool_errors,
        reliability=Reliability.from_settings(settings),
    )
    ran: list[int] = []

    async def task(arguments, *, cwd=None):
        ran.append(arguments["n"])
        return dict(result)

    parameters = {"type": "object", "properties": {"n": {"type": "integer"}}}
    loop.tools.register(ToolSpec(name="task", description="", parameters=parameters, side_effect=True), task)
    return loop, ran


async def test_sub_agents_started_together_never_run_past_the_failed_call_limit(tmp_path):
    loop, ran = _task_loop(tmp_path, 6, {"error": "boom"}, max_tool_errors=2)
    async for _ in loop.run("go"):
        pass
    assert loop.escalation_reason == "tool_errors"
    assert ran == [0, 1]


async def test_a_batch_is_saved_before_its_first_result_is_shown(tmp_path):
    loop, ran = _task_loop(tmp_path, 3, {"content": "written"})
    saved: list[list[str | None]] = []
    loop.reliability.save_transcript = lambda messages: saved.append(
        [m.tool_call_id for m in messages if m.role == "tool"]
    )
    events = loop.run("go")
    async for event in events:
        if event.message is not None and event.message.role == "tool":
            break  # the process dies here: what a resume finds is the last save
    await events.aclose()
    assert ran == [0, 1, 2]
    assert saved[-1] == ["c0", "c1", "c2"]
