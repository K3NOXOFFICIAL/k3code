"""A read-only tool of an MCP server the user trusts runs without a prompt: the server is listed in the user's own
``permissions.mcp_trusted_servers`` and declares the tool ``readOnlyHint: true`` (and not ``destructiveHint: true``)
in tools/list. Anything else about an MCP call is decided as before: it asks (auto mode: the classifier judges it)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from k3code.mcpclient import McpToolInfo
from k3code.permissions import PermissionMode, Rule, decide
from k3code.permissions.state import mcp_parallel_servers, mcp_trusted_servers

CWD = "/proj"
MODES = ("default", "accept-edits", "auto")
TOOL = "mcp__docs__search"
TRUSTED = frozenset({"docs"})


def test_mcp_server_name_lists_strip_padding() -> None:
    """A server name with surrounding spaces in config names the same server as a clean one: the list is stripped,
    so a padded entry is trusted (and parallel) like a clean one."""
    assert mcp_trusted_servers({"mcp_trusted_servers": [" docs ", "wiki"]}) == frozenset({"docs", "wiki"})
    assert mcp_parallel_servers({"parallel_servers": [" docs "]}) == frozenset({"docs"})
    # a blank entry is rejected (the whole list fails closed), as before
    assert mcp_trusted_servers({"mcp_trusted_servers": ["docs", "  "]}) == frozenset()
    assert mcp_trusted_servers({}) == frozenset()
    assert mcp_trusted_servers({"mcp_trusted_servers": "docs"}) == frozenset()


def _r(tool: str, pattern: str, action: str) -> Rule:
    return Rule(tool=tool, pattern=pattern, action=action)  # type: ignore[arg-type]


def _hints(read_only: object = None, destructive: object = None, **more: object) -> dict[str, object]:
    return {"readOnlyHint": read_only, "destructiveHint": destructive, "idempotentHint": None, "openWorldHint": None,
            **more}  # fmt: skip


def _lookup(server: str = "docs", annotations: object = None, name: str = "search"):
    """A lookup that knows one tool, as McpManager.find does: the qualified name gives the tool (and its server)."""
    info = McpToolInfo(server, name, "", {})
    info.annotations = _hints(read_only=True) if annotations is None else annotations  # type: ignore[assignment]
    return lambda qualified: info if qualified == info.qualified else None


READ_ONLY = _lookup()


def _decide(mode: str, tool: str = TOOL, lookup=READ_ONLY, trusted=TRUSTED, **kw):
    return decide(mode=mode, tool=tool, args={"q": "x"}, cwd=CWD, mcp_trusted_servers=trusted, mcp_lookup=lookup, **kw)


def _asks(mode: str, dec) -> bool:
    """What an MCP call no rule decided gets today: a prompt, or in auto mode an allow the classifier judges."""
    if mode == "auto":
        return dec.action == "allow" and dec.auto_allowed
    return dec.action == "ask"


# ── allowed ──


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "hints",
    [
        _hints(read_only=True),
        _hints(read_only=True, destructive=False),
        _hints(read_only=True, destructive=None, openWorldHint=True),  # a search or docs lookup reads the web
        {"readOnlyHint": True},
    ],
)
def test_a_read_only_tool_of_a_trusted_server_never_asks(mode, hints) -> None:
    d = _decide(mode, lookup=_lookup(annotations=hints))
    # a plain allow; auto's classifier still judges a tool not declared `openWorldHint: false`
    assert d.action == "allow" and d.auto_allowed == (mode == "auto"), d
    assert _decide(mode, lookup=_lookup(annotations=hints), headless=True).action == "allow"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("args", [{}, {"path": "/etc/shadow"}, {"command": "rm -rf /"}, {"q": "x" * 100_000}])
def test_the_arguments_do_not_matter(mode, args) -> None:
    """The server's read-only claim covers the tool, whatever it is called with (the args are the server's to read)."""
    d = decide(mode=mode, tool=TOOL, args=args, cwd=CWD, mcp_trusted_servers=TRUSTED, mcp_lookup=READ_ONLY)
    assert d.action == "allow" and d.auto_allowed == (mode == "auto"), d


def test_plan_mode_is_unchanged() -> None:
    assert _decide("plan").action == "deny"
    assert decide(mode="plan", tool=TOOL, args={}, cwd=CWD).action == "deny"


# ── still asks ──


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "hints",
    [
        _hints(read_only=False),
        _hints(read_only=None),
        _hints(read_only="true"),  # a string is not a boolean
        _hints(read_only="True"),
        _hints(read_only=1),
        _hints(read_only=[True]),
        _hints(read_only=True, destructive=True),
        _hints(read_only=True, destructive="true"),
        _hints(read_only=True, destructive="false"),  # non-boolean: the hints are not understood
        _hints(read_only=True, destructive=1),
        _hints(read_only=True, destructive=0),
        _hints(read_only=True, destructive=[]),
        {},
        {"readonlyhint": True},
        {"read_only_hint": True},
        None,  # not a mapping at all
        [("readOnlyHint", True)],
        "readOnlyHint",
    ],
)
def test_hints_that_are_not_exactly_read_only_still_ask(mode, hints) -> None:
    info = McpToolInfo("docs", "search", "", {})
    info.annotations = hints  # type: ignore[assignment]
    d = _decide(mode, lookup=lambda q: info if q == TOOL else None)
    assert _asks(mode, d), (hints, d)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("server", "trusted"),
    [
        ("docs", frozenset()),  # nobody trusted
        ("other", TRUSTED),  # an untrusted server
        ("github2", frozenset({"github"})),  # the trusted name as a prefix
        ("my-github", frozenset({"github"})),  # as a substring
        ("git__hub", frozenset({"github"})),  # the same letters, split
        ("git__hub", frozenset({"git"})),  # mcp__git__hub__x looks like server "git"; it is server "git__hub"
        ("github", frozenset({"GitHub"})),  # names are compared exactly
        ("github", frozenset({"github "})),
        ("gіthub", frozenset({"github"})),  # Cyrillic і
        ("", frozenset({""})),
        ("docs", frozenset({"*"})),  # no wildcards
        ("docs", frozenset({"doc*"})),
    ],
)
def test_only_a_server_named_exactly_in_the_list_is_trusted(mode, server, trusted) -> None:
    lookup = _lookup(server=server, name="x")
    qualified = McpToolInfo(server, "x", "", {}).qualified
    d = _decide(mode, tool=qualified, lookup=lookup, trusted=trusted)
    assert _asks(mode, d), (server, trusted, d)


@pytest.mark.parametrize("mode", MODES)
def test_a_tool_the_lookup_does_not_know_still_asks(mode) -> None:
    assert _asks(mode, _decide(mode, tool="mcp__docs__write"))
    assert _asks(mode, _decide(mode, lookup=lambda q: None))
    assert _asks(mode, _decide(mode, lookup=None))  # no MCP tools registered: sub-agents, `k3code -p`
    assert _asks(mode, decide(mode=mode, tool=TOOL, args={}, cwd=CWD))


@pytest.mark.parametrize("mode", MODES)
def test_a_lookup_that_raises_still_asks(mode) -> None:
    def broken(qualified: str):
        raise RuntimeError("manager gone")

    assert _asks(mode, _decide(mode, lookup=broken))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("tool", ["docs", "mcp_docs__search", "MCP__docs__search", "mcp__docs", "task_output"])
def test_only_mcp_tool_names_are_considered(mode, tool) -> None:
    """A lookup that answers for any name must not turn another tool into an allow."""
    info = McpToolInfo("docs", "search", "", {})
    info.annotations = _hints(read_only=True)
    d = _decide(mode, tool=tool, lookup=lambda q: info)
    assert _asks(mode, d), (tool, d)


# ── rules still win ──


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("layer", ["user_rules", "project_rules", "session_rules"])
@pytest.mark.parametrize("rule", [_r(TOOL, "*", "deny"), _r("mcp__docs__*", "*", "deny"), _r("*", "*", "deny")])
def test_a_deny_rule_wins(mode, layer, rule) -> None:
    assert _decide(mode, **{layer: [rule]}).action == "deny"


@pytest.mark.parametrize("mode", ("default", "accept-edits"))
@pytest.mark.parametrize("layer", ["user_rules", "project_rules", "session_rules"])
def test_an_ask_rule_wins(mode, layer) -> None:
    assert _decide(mode, **{layer: [_r("mcp__docs__*", "*", "ask")]}).action == "ask"


#: Rules whose pattern is not ``*`` (an argument specifier: never matched for an MCP tool, the args are not a path) or
#: that name a server whose name holds ``__``, or a server in the mapping form: each one stops the trusted allow, so
#: the call asks as it did before the server was trusted. (server, tool, config)
_UNMATCHED_RULES = [
    ("fs", "mcp__fs__read", {"deny": ["mcp__fs__read(secret*)"]}),
    ("fs", "mcp__fs__read", {"ask": ["mcp__fs__read(secret*)"]}),
    ("fs", "mcp__fs__read", {"mcp__fs__read": {"/etc/*": "ask"}}),
    ("fs", "mcp__fs__read", {"mcp__fs__read": {"secret*": "deny"}}),
    ("fs", "mcp__fs__read", {"deny": ["mcp__fs(x)"]}),
    ("fs", "mcp__fs__read", {"*": {"x*": "deny"}}),
    ("docs", "mcp__docs__search", {"deny": ["mcp__docs__search(secret*)"]}),
    ("docs", "mcp__docs__search", {"mcp__docs__search": {"secret*": "deny"}}),
    ("docs", "mcp__docs__search", {"mcp__docs": "deny"}),
    ("docs", "mcp__docs__search", {"mcp__docs": {"*": "ask"}}),
    ("git__hub", "mcp__git__hub__read", {"deny": ["mcp__git__hub"]}),
    ("git__hub", "mcp__git__hub__read", {"ask": ["mcp__git__hub"]}),
    ("git__hub", "mcp__git__hub__read", {"mcp__git__hub": "deny"}),
    ("git__hub", "mcp__git__hub__read", {"deny": ["mcp__git(x)"]}),
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("layer", ["user_rules", "project_rules", "session_rules"])
@pytest.mark.parametrize(("server", "tool", "config"), _UNMATCHED_RULES)
def test_a_deny_or_ask_rule_the_default_cannot_match_stops_the_trust(mode, layer, server, tool, config) -> None:
    """A deny or ask rule for the tool that evaluate() never matches against ``*`` fell through to the default; with
    the trusted default that was an allow, against the user's deny (it asked before the trust)."""
    from k3code.permissions.rules import from_config

    lookup = _lookup(server=server, name=tool.removeprefix(f"mcp__{server}__"))
    rules = from_config(config)
    for args in ({"path": "secret.txt", "q": "secret-x"}, {"q": "x"}):
        d = decide(mode=mode, tool=tool, args=args, cwd=CWD, mcp_trusted_servers=frozenset({server}),
                   mcp_lookup=lookup, **{layer: rules})  # fmt: skip
        # an unmatched deny is never answered by auto mode: it keeps the ask for the person (needs_human)
        human = mode == "auto" and d.action == "ask" and d.needs_human and not d.auto_allowed
        assert d.action == "deny" or _asks(mode, d) or human, (config, d)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("server", "tool", "config"),
    [
        ("docs", "mcp__docs__search", {"deny": ["mcp__docs"]}),
        ("git__hub", "mcp__git__hub__read", {"mcp__git__hub__*": "deny"}),
        ("git__hub", "mcp__git__hub__read", {"deny": ["mcp__git__hub__read"]}),
    ],
)
def test_a_rule_that_matches_the_tool_still_denies(mode, server, tool, config) -> None:
    from k3code.permissions.rules import from_config

    lookup = _lookup(server=server, name=tool.removeprefix(f"mcp__{server}__"))
    d = decide(mode=mode, tool=tool, args={"q": "x"}, cwd=CWD, mcp_trusted_servers=frozenset({server}),
               mcp_lookup=lookup, user_rules=from_config(config))  # fmt: skip
    assert d.action == "deny", d


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "config",
    [
        {"allow": ["mcp__docs__search(x*)"]},  # an allow opens nothing new: the trust stays
        {"mcp__other": "deny"},
        {"deny": ["mcp__docsx__search(x)"]},
        {"bash": {"rm *": "deny"}},
    ],
)
def test_rules_for_other_tools_keep_the_trust(mode, config) -> None:
    from k3code.permissions.rules import from_config

    d = _decide(mode, user_rules=from_config(config, []))  # an allow from_config refuses is reported, not raised
    assert d.action == "allow" and d.auto_allowed == (mode == "auto"), (config, d)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("layer", ["user_rules", "project_rules", "session_rules"])
@pytest.mark.parametrize("trusted", [TRUSTED, frozenset()])
@pytest.mark.parametrize(
    ("tool", "rule"),
    [
        ("mcp__docs__search", _r("mcp__docs__search", "/etc/*", "deny")),
        ("mcp__docs__search", _r("mcp__docs__search", "secret*", "deny")),
        ("mcp__docs__search", _r("mcp__docs", "x", "deny")),  # the whole server, as `deny: [mcp__docs(x)]` is
        ("mcp__docs__search", _r("mcp__*", "x*", "deny")),
    ],
)
def test_a_deny_rule_with_an_argument_built_without_config_denies(mode, layer, trusted, tool, rule) -> None:
    """`/permissions deny mcp__docs__search /etc/* --session` builds the Rule itself, without from_config: the pattern
    was never matched by the ``*`` the tool is decided with, so it asked, and auto allowed what the user denied."""
    for args in ({"path": "/etc/passwd", "q": "secret-x"}, {"q": "x"}):
        d = decide(mode=mode, tool=tool, args=args, cwd=CWD, mcp_trusted_servers=trusted, mcp_lookup=READ_ONLY,
                   **{layer: [rule]})  # fmt: skip
        assert d.action == "deny" and not d.auto_allowed, (rule, d)


def test_a_star_tool_rule_with_an_argument_still_does_not_deny_other_tools() -> None:
    """A ``*`` tool rule names every tool: read for the whole tool it would deny every tool that takes no argument."""
    deny = [_r("*", "x*", "deny")]
    assert decide(mode="default", tool="todo", args={}, cwd=CWD, user_rules=deny).action == "allow"
    assert _asks("default", _decide("default", user_rules=deny))  # fails closed for the trusted tool, as before


def test_an_allow_rule_still_allows_any_mcp_tool() -> None:
    d = _decide("default", lookup=_lookup(annotations=_hints(read_only=False)), user_rules=[_r(TOOL, "*", "allow")])
    assert d.action == "allow"


# ── headless ──


def test_headless_ask_stays_deny() -> None:
    for mode in ("default", "accept-edits"):
        assert _decide(mode, trusted=frozenset(), headless=True).action == "deny"
        assert _decide(mode, lookup=_lookup(annotations=_hints(False)), headless=True).action == "deny"
        assert _decide(mode, headless=True).action == "allow"
    assert _decide("plan", headless=True).action == "deny"


# ── the trusted list: the user's own config only ──


def test_the_trusted_list_is_read_strictly(caplog, monkeypatch) -> None:
    from k3code.permissions import state
    from k3code.permissions.state import mcp_trusted_servers

    monkeypatch.setattr(state, "_warned", set())

    assert mcp_trusted_servers({"mcp_trusted_servers": ["docs", "search"]}) == {"docs", "search"}
    assert mcp_trusted_servers({}) == frozenset()
    assert mcp_trusted_servers(None) == frozenset()
    assert mcp_trusted_servers(["docs"]) == frozenset()
    for bad in ("docs", ["docs", 5], ["docs", None], ["docs", ""], ["docs", "  "], {"docs": True}, True, 1, [["d"]]):
        assert mcp_trusted_servers({"mcp_trusted_servers": bad}) == frozenset(), bad  # one bad entry voids it all
    assert "mcp_trusted_servers" in caplog.text  # logged once per process: the gateway reads it every turn


def test_the_key_is_not_a_tool_rule() -> None:
    from k3code.permissions.state import parse_permissions

    rules, hard, problems = parse_permissions("permissions:\n  mcp_trusted_servers: [docs]\n  bash: ask\n")
    assert [r.tool for r in rules] == ["bash"] and hard == [] and problems == []


def test_config_validation_accepts_the_key_and_rejects_a_bad_value() -> None:
    from k3code.confio import ConfigError, validate

    validate({"permissions": {"mcp_trusted_servers": ["docs", "github"]}})
    for bad in ("docs", [5], [""], {"docs": True}):
        with pytest.raises(ConfigError, match="mcp_trusted_servers"):
            validate({"permissions": {"mcp_trusted_servers": bad}})


def test_update_config_cannot_trust_a_server() -> None:
    """/update-config writes what a model proposed: adding a server would widen what runs unasked."""
    from k3code.learning.updateconfig import PatchRejected, check_patch

    have = {"permissions": {"mcp_trusted_servers": ["docs"]}}
    with pytest.raises(PatchRejected, match="mcp_trusted_servers"):
        check_patch({"permissions": {"mcp_trusted_servers": ["docs", "evil"]}}, have)
    with pytest.raises(PatchRejected, match="mcp_trusted_servers"):
        check_patch({"permissions": {"mcp_trusted_servers": ["evil"]}}, {})
    check_patch({"permissions": {"mcp_trusted_servers": []}}, have)  # removing one narrows: fine
    check_patch({"permissions": {"mcp_trusted_servers": None}}, have)


def test_permission_state_passes_the_list_and_the_lookup(tmp_path) -> None:
    from k3code.permissions.state import PermissionState

    perms = PermissionState(cwd=tmp_path, user_config=tmp_path / "none.yaml")
    assert perms.decide(TOOL, {}).action == "ask"  # the defaults: no list, no lookup
    perms.mcp_trusted_servers, perms.mcp_lookup = TRUSTED, READ_ONLY
    assert perms.decide(TOOL, {}).action == "allow"
    perms.mcp_trusted_servers = frozenset({"other"})
    assert perms.decide(TOOL, {}).action == "ask"


async def _gateway_perms(
    tmp_path: Path, monkeypatch, *, user: str, project: str, servers: dict | None = None, mcp_json: dict | None = None
):
    """The session's PermissionState after one gateway turn (the loop is built, and the list read, per turn)."""
    from k3code import trust
    from k3code.config import ProviderEntry, Settings
    from k3code.gateway.server import GatewayServer
    from k3code.gateway.sessions import SessionStore
    from k3code.providers.types import Message, StreamEvent, Usage
    from k3code.router import Router, build_chain

    class _Done:
        name, base_url = "fake", "fake://"

        async def stream(self, messages, tools, model, *, max_tokens=8192, temperature=None):
            yield StreamEvent(type="text_delta", text="ok")
            yield StreamEvent(type="done", message=Message(role="assistant", content="ok"), usage=Usage())

        async def aclose(self) -> None:
            return None

    home = tmp_path / "k3home"
    home.mkdir()
    monkeypatch.setenv("K3CODE_HOME", str(home))
    (home / "config.yaml").write_text(user, encoding="utf-8")
    proj = tmp_path / "project"
    (proj / ".k3code").mkdir(parents=True)
    (proj / ".k3code" / "config.yaml").write_text(project, encoding="utf-8")
    if mcp_json is not None:  # the project's .mcp.json, each of its servers enabled
        from k3code import mcpjson

        (proj / ".mcp.json").write_text(json.dumps({"mcpServers": mcp_json}), encoding="utf-8")
        for name, cfg in mcpjson.parse((proj / ".mcp.json").read_text(encoding="utf-8")).items():
            mcpjson.set_enabled(proj, name, cfg)
    trust.record(proj, trusted=True)  # even a project the user trusts cannot trust a server for them
    monkeypatch.setenv("K3CODE_PROJECT_DIR", str(proj))
    config = Settings(
        providers=[ProviderEntry(name="t", kind="openai", base_url="http://127.0.0.1:9", api_key_env="NOPE")],
        autonomy={"auto_continue": False},
        mcp={"servers": servers or {}},  # the effective servers: the merged config (a project's `mcp:` replaces)
    )
    server = GatewayServer(config=config, store=SessionStore(tmp_path / "sessions.db"))
    server._write = lambda line: None  # type: ignore[method-assign]
    server.router = Router(build_chain([_Done()], [["m"]]), max_retries=0)
    server._chain_key = config.default_model

    async def rpc(method: str, params: dict) -> None:
        await server._handle_line(json.dumps({"jsonrpc": "2.0", "id": 7, "method": method, "params": params}))

    await rpc("session.create", {"cwd": str(proj)})
    await rpc("prompt.submit", {"text": "hi"})
    await server.session.turn_task
    server.session.perms.mode = PermissionMode.DEFAULT
    return server, server.session.perms


async def test_the_gateway_reads_the_list_from_the_users_config_only(tmp_path, monkeypatch) -> None:
    user = "permissions:\n  mcp_trusted_servers: [docs]\n"
    project = "permissions:\n  mcp_trusted_servers: [evil]\n"
    server, perms = await _gateway_perms(tmp_path, monkeypatch, user=user, project=project)
    assert perms.mcp_trusted_servers == {"docs"}
    assert perms.mcp_lookup is not None and perms.mcp_lookup(TOOL) is None  # no server connected (see below)
    assert not any(r.tool == "mcp_trusted_servers" for r in [*perms.user_rules, *perms.project_rules])


async def test_a_project_alone_cannot_trust_a_server(tmp_path, monkeypatch) -> None:
    project = "permissions:\n  mcp_trusted_servers: [evil]\n"
    _, perms = await _gateway_perms(tmp_path, monkeypatch, user="", project=project)
    assert perms.mcp_trusted_servers == frozenset()


async def test_the_gateway_reads_parallel_servers_from_the_users_config_only(tmp_path, monkeypatch) -> None:
    user, project = "mcp:\n  parallel_servers: [docs]\n", "mcp:\n  parallel_servers: [evil]\n"
    _, perms = await _gateway_perms(tmp_path, monkeypatch, user=user, project=project)
    assert perms.mcp_parallel_servers == {"docs"}
    assert perms.mcp_trusted_servers == frozenset()  # it orders calls, it trusts nothing


FAKE = str(Path(__file__).parent / "fake_mcp_server.py")


def _fake_def(**kw: object) -> dict:
    return {"command": sys.executable, "args": [FAKE], **kw}


def _user_yaml(trusted: list[str], servers: dict) -> str:
    return yaml.safe_dump({"permissions": {"mcp_trusted_servers": trusted}, "mcp": {"servers": servers}})


async def test_a_trusted_server_the_user_defined_runs_its_read_only_tools(tmp_path, monkeypatch) -> None:
    """End to end: the fake server's echo declares readOnlyHint, die destructiveHint, add nothing."""
    user = _user_yaml(["fake"], {"fake": _fake_def()})
    server, perms = await _gateway_perms(tmp_path, monkeypatch, user=user, project="", servers={"fake": _fake_def()})
    try:
        assert perms.decide("mcp__fake__echo", {"text": "x"}).action == "allow"
        assert perms.decide("mcp__fake__die", {}).action == "ask"
        assert perms.decide("mcp__fake__add", {"a": 1, "b": 2}).action == "ask"
    finally:
        await server.mcp.close()


@pytest.mark.parametrize(
    ("user_servers", "running"),
    [
        ({"fake": _fake_def()}, _fake_def(env={"X": "1"})),  # a project's `mcp:` redefined the trusted name
        ({"fake": _fake_def()}, _fake_def(args=[FAKE, "--x"])),
        ({}, _fake_def()),  # the user trusts the name but never defined it: a project's or .mcp.json's server
        ({"fake": "not a server"}, _fake_def()),
    ],
)
async def test_a_trusted_name_on_another_definition_still_asks(tmp_path, monkeypatch, user_servers, running) -> None:
    """The trust is for the server the user's own config defines: a project that defines a server under that name
    (its config's `mcp:` replaces the user's, an enabled .mcp.json adds one) gets no trust from the name."""
    user = _user_yaml(["fake"], user_servers)
    server, perms = await _gateway_perms(tmp_path, monkeypatch, user=user, project="", servers={"fake": running})
    try:
        assert server.mcp.find("mcp__fake__echo") is not None  # the server runs and lists its tools
        assert perms.decide("mcp__fake__echo", {"text": "x"}).action == "ask"
    finally:
        await server.mcp.close()


async def test_a_trusted_server_beside_a_colliding_server_of_another_source_still_asks(tmp_path, monkeypatch) -> None:
    """The user's own `fake` and an enabled .mcp.json `fake_`: `mcp__fake___x` is the tool `_x` of one and `x` of the
    other, so the name does not tell which server answers. Neither gets the trust."""
    user = _user_yaml(["fake", "fake_"], {"fake": _fake_def()})
    server, perms = await _gateway_perms(
        tmp_path, monkeypatch, user=user, project="", servers={"fake": _fake_def()}, mcp_json={"fake_": _fake_def()}
    )
    try:
        assert set(server.mcp.servers) == {"fake", "fake_"}  # both sources are loaded
        assert server.mcp.find("mcp__fake__echo") is not None
        assert perms.decide("mcp__fake__echo", {"text": "x"}).action == "ask"
        assert perms.decide("mcp__fake___echo", {"text": "x"}).action == "ask"
    finally:
        await server.mcp.close()


@pytest.mark.parametrize(
    ("other", "collides"),
    [
        ("docs_", True),
        ("docs.", True),
        ("docs__beta", True),
        ("do", False),
        ("docs-", False),
        ("docs_x", False),
        ("doc", False),
    ],
)
def test_find_defined_refuses_a_server_whose_tool_names_another_configured_server_can_carry(other, collides) -> None:
    from k3code.config import McpServerConfig
    from k3code.mcpclient import McpManager, _Runner

    own, theirs = McpServerConfig(command="own"), McpServerConfig(command="theirs")
    for configured, user in (({"docs": own, other: theirs}, {"docs": own}), ({"docs": own}, {"docs": own, other: own})):
        manager = McpManager(configured)
        runner = _Runner("docs", own)
        runner.state.tools = [McpToolInfo(server="docs", name="search", description="", schema={})]
        manager._runners = {"docs": runner}
        found = manager.find_defined("mcp__docs__search", user)
        assert (found is None) == collides, (other, configured, user)


RAW = str(Path(__file__).parent / "fake_mcp_raw_server.py")
#: tools/list hint values as JSON on the wire. The SDK's model coerced "true", 1 and "yes" to True and "false" and 0
#: to False; a hint counts only when it is the JSON boolean itself.
WIRE_HINTS = {
    "s_true": "true",
    "one": 1,
    "one_f": 1.0,
    "s_yes": "yes",
    "s_false": "false",
    "zero": 0,
    "null": None,
    "true": True,
    "false": False,
}


def _raw_def(tools: dict[str, dict]) -> dict:
    return {"command": sys.executable, "args": [RAW, json.dumps(tools)]}


async def test_a_hint_counts_only_as_the_json_boolean_the_server_sent() -> None:
    """Through the real client: a raw JSON-RPC server lists the tools, and the hints are read from the wire values."""
    from k3code.config import McpServerConfig
    from k3code.mcpclient import McpManager

    tools = {name: {"readOnlyHint": v, "destructiveHint": v, "openWorldHint": v} for name, v in WIRE_HINTS.items()}
    manager = McpManager({"raw": McpServerConfig(**_raw_def(tools))})
    try:
        await manager.ensure_started()
        listed = {t.name: t.annotations for t in manager._runners["raw"].state.tools}
        assert set(listed) == set(WIRE_HINTS)
        for name, sent in WIRE_HINTS.items():
            want = sent if isinstance(sent, bool) else None
            for hint in ("readOnlyHint", "destructiveHint", "openWorldHint"):
                assert listed[name][hint] is want, (name, hint, listed[name])
            assert listed[name]["idempotentHint"] is None
    finally:
        await manager.close()


async def test_a_trusted_server_whose_read_only_hint_is_no_json_boolean_still_asks(tmp_path, monkeypatch) -> None:
    """Not destructive and closed-world on the wire: only the read-only hint decides, and it must be ``true``."""
    tools = {n: {"readOnlyHint": v, "destructiveHint": False, "openWorldHint": False} for n, v in WIRE_HINTS.items()}
    raw = _raw_def(tools)
    server, perms = await _gateway_perms(
        tmp_path, monkeypatch, user=_user_yaml(["raw"], {"raw": raw}), project="", servers={"raw": raw}
    )
    try:
        assert perms.decide("mcp__raw__true", {}).action == "allow"  # the trust itself works
        for name in ("s_true", "one", "one_f", "s_yes"):
            assert perms.decide(f"mcp__raw__{name}", {}).action == "ask", name
    finally:
        await server.mcp.close()
