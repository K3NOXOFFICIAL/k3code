"""``schedule_next`` (a self-paced /loop tick's own tool, automation/server_runner.py) only sets when the loop's own
prompt runs again: called with a finite number of seconds (clamped to 60-3600 by the tool) and a free-text reason it
runs without a prompt, also in auto mode without the classifier. Anything else about the call asks as before, plan mode
refuses it, and a user, project or session rule for it still decides."""

from __future__ import annotations

import pytest

from k3code.permissions import Rule, decide

CWD = "/proj"
MODES = ("default", "accept-edits", "auto")


def _decide(mode: str, args: object, **kw):
    return decide(mode=mode, tool="schedule_next", args=args, cwd=CWD, **kw)  # type: ignore[arg-type]


def _asks(mode: str, dec) -> bool:
    if mode == "auto":
        return dec.action == "allow" and dec.auto_allowed
    return dec.action == "ask"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "args",
    [
        {"seconds": 60},
        {"seconds": 600, "reason": "waiting for CI"},
        {"seconds": 90.5, "reason": ""},
        {"seconds": 5},  # clamped to 60 by the tool
        {"seconds": 99_999, "reason": "x" * 2_000},  # clamped to 3600
        {"seconds": 0},
        {"seconds": -1},
    ],
)
def test_a_numeric_delay_never_asks(mode, args) -> None:
    d = _decide(mode, args)
    assert d.action == "allow" and not d.auto_allowed, (args, d)
    assert _decide(mode, args, headless=True).action == "allow"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "args",
    [
        {},
        {"reason": "x"},
        {"seconds": "60"},  # the tool reads it, but only a number is known to do nothing else
        {"seconds": None},
        {"seconds": True},
        {"seconds": False},
        {"seconds": float("nan")},
        {"seconds": float("inf")},
        {"seconds": float("-inf")},
        {"seconds": [60]},
        {"seconds": {"n": 60}},
        {"seconds": 60, "reason": 5},
        {"seconds": 60, "reason": None},
        {"seconds": 60, "reason": ["x"]},
        {"seconds": 60, "prompt": "rm -rf /"},  # an argument the tool does not take
        {"seconds": 60, "command": "x"},
        {"seconds": 60, "": ""},
        {"seconds": 10**400},  # an int no float holds
    ],
)
def test_anything_else_still_asks(mode, args) -> None:
    d = _decide(mode, args)
    assert d.action == "deny" or _asks(mode, d), (args, d)


def test_plan_mode_still_refuses_it() -> None:
    assert _decide("plan", {"seconds": 60}).action == "deny"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("layer", ["user_rules", "project_rules", "session_rules"])
@pytest.mark.parametrize(
    ("rule", "denies"),
    [
        (Rule(tool="schedule_next", pattern="*", action="deny"), True),
        (Rule(tool="*", pattern="*", action="deny"), True),
        (Rule(tool="schedule_next", pattern="*", action="ask"), False),
        (Rule(tool="schedule_next", pattern="6*", action="deny"), False),  # a specifier: never matched, keeps the ask
    ],
)
def test_a_rule_for_it_still_decides(mode, layer, rule, denies) -> None:
    d = _decide(mode, {"seconds": 60}, **{layer: [rule]})
    if denies:
        assert d.action == "deny", d
    else:
        assert d.action == "deny" or _asks(mode, d), d


def test_another_tool_is_not_covered() -> None:
    for tool in ("schedule", "schedule_next_x", "mcp__loop__schedule_next", "Schedule_next"):
        d = decide(mode="default", tool=tool, args={"seconds": 60}, cwd=CWD)
        assert d.action == "ask", (tool, d)
