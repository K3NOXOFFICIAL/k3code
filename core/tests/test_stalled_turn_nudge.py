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


@pytest.mark.parametrize(
    ("last_line", "stalled"),
    [
        # an offer, a remark or a wait for the user closes a finished answer
        ("Let me know if you want the other two fixed as well.", False),
        ("I need to know which database you use before I can go on.", False),
        ("I should note that the second test was already failing.", False),
        ("I should also mention that the cache is not cleared.", False),
        ("I need to point out one open risk.", False),
        ("I'll be happy to extend it.", False),
        ("I\u2019ll leave the config as it is.", False),
        ("I will stop here.", False),
        ("I'll wait for your answer.", False),
        ("I'll wait until you confirm.", False),
        ("Okay, let me know if you want more.", False),
        ("Now let me know if it works.", False),
        ("Let me know if you want that, and I'll add it.", False),
        ("I should mention that you can install it and run the tests.", False),
        ("I should add that the cache is not cleared.", False),
        ("I should clarify that the first test was already failing.", False),
        ("I'll leave the config and the parser as they are.", False),
        # an announced action does not, however close its words are
        ("Let me look at the config.", True),
        ("I need to check the schema first.", True),
        ("I should also run the tests.", True),
        ("I'll wait for the build to finish.", True),
        ("I\u2019ll run the tests now.", True),
        ("Next, I'll edit the parser.", True),
        # nor does a closing phrase with an announced action after it
        ("I need to know how the parser handles this, so let me read parser.py.", True),
        ("I'll leave the config alone and update the parser now.", True),
        ("I'll leave that for later and run the tests now.", True),
        ("I should add that import and rerun the tests.", True),
        ("I need to add that missing import now.", True),
        ("I need to clarify the schema first by reading models.py.", True),
        ("I should note that the cache is stale. I'll clear it now.", True),
    ],
)
def test_a_closing_phrase_is_no_stall_but_an_announced_action_is(last_line, stalled):
    assert looks_stalled(f"The parser is fixed.\n{last_line}") is stalled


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


async def test_an_answer_that_ends_with_an_offer_is_not_nudged(tmp_path):
    p = Scripted([_reply("Fixed, the tests pass.\nLet me know if you want more."), _reply("never reached")])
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
