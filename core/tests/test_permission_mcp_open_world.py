"""In auto mode a read-only tool of a trusted MCP server still goes to the classifier unless it declares
``openWorldHint: false``: a search or fetch tool can carry what its arguments hold out of the machine, and the
classifier's exfiltration check only sees a call the mode allowed (``auto_allowed``). Before, the trust made it a plain
allow and the classifier never saw it. In default and accept-edits mode the trust stays a plain allow, and a tool that
declares ``openWorldHint: false`` is a plain allow in every mode."""

from __future__ import annotations

import pytest

from k3code.mcpclient import McpToolInfo
from k3code.permissions import Rule, decide

CWD = "/proj"
TOOL = "mcp__docs__search"
TRUSTED = frozenset({"docs"})

ABSENT = object()
#: openWorldHint values that are not exactly False: absent, unknown, True, and what only looks like False
OPEN = [ABSENT, None, True, "false", "False", 0, 0.0, "", [], {}, 1]


def _lookup(open_world: object):
    info = McpToolInfo("docs", "search", "", {})
    hints: dict[str, object] = {"readOnlyHint": True, "destructiveHint": None, "idempotentHint": None}
    if open_world is not ABSENT:
        hints["openWorldHint"] = open_world
    info.annotations = hints  # type: ignore[assignment]
    return lambda qualified: info if qualified == info.qualified else None


def _decide(mode: str, open_world: object, **kw):
    return decide(mode=mode, tool=TOOL, args={"q": "secret"}, cwd=CWD, mcp_trusted_servers=TRUSTED,
                  mcp_lookup=_lookup(open_world), **kw)  # fmt: skip


@pytest.mark.parametrize("open_world", OPEN)
def test_auto_sends_an_open_world_tool_to_the_classifier(open_world: object) -> None:
    d = _decide("auto", open_world)
    assert d.action == "allow" and d.auto_allowed, (open_world, d)
    d = _decide("auto", open_world, headless=True)  # as any call auto allowed: the classifier decides unattended
    assert d.action == "allow" and d.auto_allowed, (open_world, d)


@pytest.mark.parametrize("mode", ["default", "accept-edits"])
@pytest.mark.parametrize("open_world", [*OPEN, False])
def test_default_and_accept_edits_keep_the_plain_allow(mode: str, open_world: object) -> None:
    d = _decide(mode, open_world)
    assert d.action == "allow" and not d.auto_allowed, (open_world, d)
    assert _decide(mode, open_world, headless=True).action == "allow"


@pytest.mark.parametrize("mode", ["default", "accept-edits", "auto"])
def test_a_closed_world_tool_is_a_plain_allow_in_every_mode(mode: str) -> None:
    d = _decide(mode, False)
    assert d.action == "allow" and not d.auto_allowed, d
    assert _decide(mode, False, headless=True).action == "allow"


@pytest.mark.parametrize("open_world", [ABSENT, True])
def test_rules_still_decide_in_auto(open_world: object) -> None:
    """The user's own allow is a plain allow; a deny is a deny; plan mode refuses the call."""
    allow = [Rule(tool=TOOL, pattern="*", action="allow")]
    d = _decide("auto", open_world, user_rules=allow)
    assert d.action == "allow" and not d.auto_allowed, d
    for layer in ("user_rules", "project_rules", "session_rules"):
        assert _decide("auto", open_world, **{layer: [Rule(tool=TOOL, pattern="*", action="deny")]}).action == "deny"
    assert _decide("plan", open_world, plan_for="auto").action == "deny"


@pytest.mark.parametrize("open_world", [ABSENT, True, False])
def test_an_untrusted_server_is_unchanged(open_world: object) -> None:
    d = decide(mode="auto", tool=TOOL, args={}, cwd=CWD, mcp_lookup=_lookup(open_world))
    assert d.action == "allow" and d.auto_allowed, d
    assert decide(mode="default", tool=TOOL, args={}, cwd=CWD, mcp_lookup=_lookup(open_world)).action == "ask"
