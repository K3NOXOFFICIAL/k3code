"""``autonomy.advisor_max_calls`` caps the advisor tool per turn: past the cap the tool answers with a result (not an
error, which would count towards tool_errors), 0 means no cap, and the count starts over each turn."""

from __future__ import annotations

from test_autonomy_gateway import call, make, run_turn, start

ADVICE = {"type": "text", "model": "m-strong", "match": "advisor of a coding agent", "text": "Plan: do X."}


def asks(n: int) -> list[dict]:
    """The main model asks the advisor ``n`` times in one step, then finishes after the tool results."""
    step = {"type": "tool_call", "model": "m-main", "when": "turn_first", "name": "advisor", "arguments": {}}
    calls = [{**step, "id": f"a{i}"} for i in range(n)]
    return [*calls, {"type": "text", "model": "m-main", "when": "turn_after_tool", "text": "done"}]


def advisor_results(server) -> list[str]:
    return [str(m.get("content")) for m in server.session.stored.messages if m.get("role") == "tool"]


def strong_calls(server) -> int:
    return sum(1 for p in server.providers for c in p.log if c["model"] == "m-strong")


async def test_advisor_tool_returns_limit_result_past_the_cap_and_resets_next_turn(tmp_path, monkeypatch):
    server = make(tmp_path, monkeypatch, [ADVICE, *asks(3)], mode="default", autonomy={"advisor_max_calls": 2})
    await start(server, tmp_path)
    await call(server, "command.dispatch", {"name": "advisor", "arg": "strong --session"})
    await run_turn(server, "first turn")
    results = advisor_results(server)
    assert len(results) == 3 and strong_calls(server) == 2
    assert sum("Plan: do X." in r for r in results) == 2
    limited = [r for r in results if "limit reached" in r]
    assert len(limited) == 1 and "error" not in limited[0].lower()  # a result, not an error
    await run_turn(server, "second turn")  # the per-turn count starts over
    assert strong_calls(server) == 4
    assert sum("limit reached" in r for r in advisor_results(server)) == 2


async def test_advisor_max_calls_zero_means_no_cap(tmp_path, monkeypatch):
    server = make(tmp_path, monkeypatch, [ADVICE, *asks(4)], mode="default", autonomy={"advisor_max_calls": 0})
    await start(server, tmp_path)
    await call(server, "command.dispatch", {"name": "advisor", "arg": "strong --session"})
    await run_turn(server, "ask a lot")
    results = advisor_results(server)
    assert len(results) == 4 and strong_calls(server) == 4
    assert not any("limit reached" in r for r in results)
