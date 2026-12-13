"""nudge_stalled_turns: a turn that ends empty, as a tool call written as text, or announcing an action
("Let me check ...") is not a finished answer. With the option on, the loop asks the model to go on (at most N times
per run); off by default. Found by the real-task pilot of 2026-12-03: a local model (Maya) stopped 7 of 8 real
backlog tasks this way."""

import pytest

from k3code.agent.loop import STALLED_CONTINUE, AgentLoop, looks_stalled
from k3code.providers.types import Message, StreamEvent, Usage
from k3code.router import Router, build_chain


class Scripted:
    """Fake provider: one list of events per call; records the messages of every call."""

    def __init__(self, turns):
        self.turns, self.calls = turns, []
        self.name, self.base_url = "fake", "https://fake.test"

    async def stream(self, messages, tools, model, *, max_tokens=8192, temperature=None):
        self.calls.append(list(messages))
        for event in self.turns[len(self.calls) - 1] if len(self.calls) <= len(self.turns) else []:
            yield event

    async def aclose(self):
        pass


def _loop(provider, cwd, nudge) -> AgentLoop:
    router = Router(build_chain([provider], [["m"]]), max_retries=0)
    return AgentLoop(router, system_prompt="t", max_turns=10, nudge_stalled=nudge, permission_mode="yolo", cwd=cwd)


def _reply(text) -> list[StreamEvent]:
    return [StreamEvent(type="done", message=Message(role="assistant", content=text), usage=Usage())]


def _nudges(call) -> int:
    return sum(1 for m in call if m.role == "user" and m.content == STALLED_CONTINUE)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n",
        None,
        "Let me examine the current state of the codebase by running the actual test.",
        "I found the file.\nNow let me fix it.",
        "The relevant code is:",
        '{"name":"bash","args":{"command":"ls"}}',
    ],
)
def test_stalled_replies(text):
    assert looks_stalled(text)


@pytest.mark.parametrize(
    "text",
    [
        "Done. The bug is fixed and the tests pass.",
        "I changed core/src/x.py to cap the scan.\nThe regression test fails without it.",
        "ALREADY FIXED: asyncio.to_thread is already used at server.py:5130.",
    ],
)
def test_finished_replies(text):
    assert not looks_stalled(text)


@pytest.mark.parametrize("stalled", ["", "Let me check the file.", '{"name":"read","args":{"path":"a"}}'])
async def test_stalled_turn_is_continued_once_answered(tmp_path, stalled):
    p = Scripted([_reply(stalled), _reply("Done. Nothing else to change.")])
    [e async for e in _loop(p, tmp_path, 3).run("go")]
    assert len(p.calls) == 2, "a stalled turn must not end the run"
    assert _nudges(p.calls[1]) == 1
    assistant = [m for m in p.calls[1] if m.role == "assistant"]
    assert assistant and all(m.content for m in assistant), "the empty message must not be sent back empty"


async def test_finished_answer_is_not_nudged(tmp_path):
    p = Scripted([_reply("Done. Nothing else to change.")])
    [e async for e in _loop(p, tmp_path, 3).run("go")]
    assert len(p.calls) == 1


async def test_nudges_are_capped_per_run(tmp_path):
    p = Scripted([_reply(f"Let me check file {i}.") for i in range(10)])  # distinct: the repeat guard stays out
    [e async for e in _loop(p, tmp_path, 2).run("go")]
    assert len(p.calls) == 3  # the stalled reply plus at most 2 nudges


async def test_off_by_default(tmp_path):
    p = Scripted([_reply(""), _reply("never reached")])
    [e async for e in _loop(p, tmp_path, 0).run("go")]
    assert len(p.calls) == 1 and _nudges(p.calls[0]) == 0
