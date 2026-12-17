"""A deny or ask rule that spells an MCP server as it is configured stops its tools. mcpclient.qualified_name turns
every character but letters, digits, ``_`` and ``-`` into ``_`` (server ``git.hub``: ``mcp__git_hub__x``), and a rule
``mcp__git.hub__x``, ``mcp__git.hub``, ``mcp__git.hub__*`` or ``{"mcp__git.hub__x": "deny"}`` never matched that
name: the tool ran without a prompt (trusted) or went to the classifier (auto) although the user denied it. An allow
rule is not widened: it still names only what it spells."""

from __future__ import annotations

import pytest

from k3code.mcpclient import McpToolInfo
from k3code.permissions import Rule, decide, from_config
from k3code.permissions.engine import _unmatched_stop_rule

CWD = "/proj"
MODES = ("default", "accept-edits", "auto")
LAYERS = ("user_rules", "project_rules", "session_rules")

#: server and tool names that qualified_name changes
NAMES = [
    ("git.hub", "x"),  # the reported reproducer
    ("git hub", "x"),
    ("gït", "x"),
    ("ünï", "search"),
    ("git.hub.v2", "x"),
    ("my@srv", "x"),
    ("a/b", "x"),
    ("x:y", "x"),
    ("git+hub", "x"),
    ("dot.", "x"),
    ("docs", "search.code"),  # the tool name is sanitised too
    ("git.hub", "read file"),
]


def _r(tool: str, pattern: str, action: str) -> Rule:
    return Rule(tool=tool, pattern=pattern, action=action)  # type: ignore[arg-type]


def _info(server: str, name: str) -> McpToolInfo:
    info = McpToolInfo(server, name, "", {})
    info.annotations = {"readOnlyHint": True, "destructiveHint": None, "idempotentHint": None, "openWorldHint": False}
    return info


def _forms(server: str, name: str, action: str) -> list[list[Rule]]:
    """Every way a rule can name the tool or its server by the configured name."""
    tool, whole = f"mcp__{server}__{name}", f"mcp__{server}"
    problems: list[str] = []
    return [
        [_r(tool, "*", action)],  # built without config (`/permissions deny ... --session`)
        [_r(whole + "__*", "*", action)],
        [_r(whole, "*", action)],
        [_r(tool, "secret*", action)],
        from_config({action: [tool]}, problems),
        from_config({action: [whole]}, problems),
        from_config({action: [whole + "__*"]}, problems),
        from_config({tool: action}, problems),
        from_config({whole: action}, problems),
        from_config({whole + "__*": action}, problems),
        from_config({tool: {"*": action}}, problems),
        from_config({tool: {"secret*": action}}, problems),
    ]


def _decide(mode: str, info: McpToolInfo, trusted: bool, **rules):
    return decide(
        mode=mode,
        tool=info.qualified,
        args={"q": "x"},
        cwd=CWD,
        mcp_trusted_servers=frozenset({info.server}) if trusted else frozenset(),
        mcp_lookup=lambda q: info if q == info.qualified else None,
        **rules,
    )


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize(("server", "name"), NAMES)
def test_a_deny_rule_with_the_configured_name_denies(server: str, name: str, layer: str) -> None:
    info = _info(server, name)
    for k, rules in enumerate(_forms(server, name, "deny")):
        for mode in MODES:
            for trusted in (True, False):
                dec = _decide(mode, info, trusted, **{layer: rules})
                assert dec.action == "deny", (k, mode, trusted, rules, dec)


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize(("server", "name"), NAMES)
def test_an_ask_rule_with_the_configured_name_asks(server: str, name: str, layer: str) -> None:
    """An ask rule asks a person in default and accept-edits mode (a list entry that cannot be read is a deny); in auto
    mode it is no plain allow: the classifier judges it, as any ask rule's call."""
    info = _info(server, name)
    for k, rules in enumerate(_forms(server, name, "ask")):
        for mode in MODES:
            for trusted in (True, False):
                dec = _decide(mode, info, trusted, **{layer: rules})
                if mode == "auto":
                    ok = dec.action == "deny" or (dec.action == "allow" and dec.auto_allowed)
                else:
                    ok = dec.action in ("ask", "deny")
                assert ok, (k, mode, trusted, rules, dec)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("server", "name"), NAMES)
def test_an_allow_rule_is_not_widened(server: str, name: str, mode: str) -> None:
    """An allow spelled with the configured name matched nothing and still does: sanitised it would also name a
    different server that reads the same (``git.hub`` and ``git_hub``)."""
    info = _info(server, name)
    for rules in ([_r(f"mcp__{server}__{name}", "*", "allow")], from_config({f"mcp__{server}__{name}": "allow"})):
        dec = _decide(mode, info, False, user_rules=rules)
        assert dec.action == "ask" or (mode == "auto" and dec.action == "allow" and dec.auto_allowed), (rules, dec)


@pytest.mark.parametrize("mode", MODES)
def test_a_deny_for_one_server_leaves_other_tools_alone(mode: str) -> None:
    other = McpToolInfo("docs", "search", "", {})
    other.annotations = {"readOnlyHint": True, "openWorldHint": False}
    dec = decide(
        mode=mode,
        tool=other.qualified,
        args={},
        cwd=CWD,
        user_rules=[_r("mcp__git.hub__x", "*", "deny"), _r("mcp__git.hub", "*", "deny")],
        mcp_trusted_servers=frozenset({"docs"}),
        mcp_lookup=lambda q: other if q == other.qualified else None,
    )
    assert dec.action == "allow" and not dec.auto_allowed, dec


@pytest.mark.parametrize("action", ["deny", "ask"])
@pytest.mark.parametrize(("server", "name"), NAMES)
def test_the_trusted_default_sees_a_rule_with_the_configured_name(server: str, name: str, action: str) -> None:
    """The trust does not even become the default while such a rule may mean the tool (fails closed)."""
    tool = _info(server, name).qualified
    for rule in (_r(f"mcp__{server}__{name}", "secret*", action), _r(f"mcp__{server}", "*", action)):
        assert _unmatched_stop_rule(tool, [Rule(rule.tool, rule.pattern, rule.action, layer=3)]), rule


# An unmatched deny rule (an argument specifier no MCP call can match) keeps the ask, and the ask is human-only.
UNMATCHED_DENY = [_r("*", "x*", "deny")]


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize("trusted", [True, False])
def test_an_unmatched_deny_rule_is_not_answered_by_auto_mode(layer: str, trusted: bool) -> None:
    info = _info("fs", "read_file")
    dec = _decide("auto", info, trusted, **{layer: UNMATCHED_DENY})
    assert dec.action == "ask" and dec.needs_human and not dec.auto_allowed, dec
    dec = _decide("auto", info, trusted, headless=True, **{layer: UNMATCHED_DENY})
    assert dec.action == "deny", dec
    for mode in ("default", "accept-edits"):
        assert _decide(mode, info, trusted, **{layer: UNMATCHED_DENY}).action == "ask"
    plan = _decide("plan", info, trusted, **{layer: UNMATCHED_DENY})
    assert plan.action == "deny"


def test_an_unmatched_deny_rule_for_another_tool_does_not_block() -> None:
    info = _info("fs", "read_file")
    dec = _decide("auto", info, True, session_rules=[_r("mcp__other__t", "x*", "deny")])
    assert dec.action == "allow" and not dec.needs_human


def test_an_unmatched_ask_rule_still_goes_to_the_classifier() -> None:
    dec = _decide("auto", _info("fs", "read_file"), True, session_rules=[_r("*", "x*", "ask")])
    assert dec.action == "allow" and dec.auto_allowed


def test_an_unmatched_deny_rule_holds_schedule_next_and_not_pure_tools() -> None:
    kw = {"cwd": CWD, "session_rules": UNMATCHED_DENY}
    dec = decide(mode="auto", tool="schedule_next", args={"seconds": 60}, **kw)
    assert dec.action == "ask" and dec.needs_human
    assert decide(mode="auto", tool="todo_write", args={}, **kw).action in ("allow", "ask")
