"""elision_candidates must offer the decision model only results elide_old_results can actually elide."""

from __future__ import annotations

from k3code.context_budget import ELIDE_KEEP_CALLS, ELIDE_MIN_CHARS, elide_old_results, elision_candidates
from k3code.providers.types import Message


def _results(ids: list[str | None]) -> list[Message]:
    big = "x" * (ELIDE_MIN_CHARS + 1)
    return [Message(role="tool", content=big, tool_call_id=i, name="bash") for i in ids]


def test_id_less_results_are_not_decision_model_candidates():
    msgs = _results([None, "a", *[f"k{n}" for n in range(ELIDE_KEEP_CALLS)]])
    candidates = elision_candidates(msgs, elided=set())
    assert [m.tool_call_id for m in candidates] == ["a"]
    # the same set elide_old_results elides: an id-less result stays whole, so asking about it only costs tokens
    elided: set[str] = set()
    out = elide_old_results(msgs, over=True, elided=elided)
    assert out[0].content == msgs[0].content
    assert elided == {"a"}
