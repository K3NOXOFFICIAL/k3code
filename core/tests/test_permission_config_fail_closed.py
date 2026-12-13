"""A malformed ``permissions:`` entry fails closed: it never drops the file's other rules (deny rules included)."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from k3code import doctor
from k3code.config import Settings
from k3code.permissions import PermissionMode, hardline, rules, wildcard
from k3code.permissions.state import (
    UNREADABLE,
    UNREADABLE_HARDLINE,
    PermissionState,
    load_permissions_config,
    parse_permissions,
    permissions_from_text,
)

#: YAML spellings of an action that is not exactly allow|ask|deny (``no`` is a bool, an empty value is null).
BAD_ACTIONS = ["Deny", '"deny "', "block", "no", "", "[deny]", "{a: deny}", "1"]
#: Tool entries that are neither an action nor a pattern→action mapping.
BAD_TOOL_ENTRIES = ['["git push *"]', "3", "true"]
#: ``permissions.hardline`` values that are not a list of regexes: a scalar (a string was split into one regex per
#: character, and ``^`` matched every command), a mapping, an item that is not text, an item ``re`` cannot compile.
BAD_HARDLINES = [
    pytest.param("5", id="int"),
    pytest.param("true", id="true"),
    pytest.param("false", id="false"),
    pytest.param("'^shred '", id="string"),
    pytest.param("{a: b}", id="mapping"),
    pytest.param("[5]", id="int-item"),
    pytest.param('["^shred ", null]', id="null-item"),
    pytest.param('["^shred ", [x]]', id="list-item"),
    pytest.param('["("]', id="re-error"),
    pytest.param('["a{4294967296}"]', id="overflow"),
    pytest.param('["' + "(" * 1000 + ")" * 1000 + '"]', id="recursion"),
]


def _config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def _state(tmp_path: Path, body: str, mode: PermissionMode) -> PermissionState:
    st = PermissionState(mode=mode, cwd=tmp_path, user_config=_config(tmp_path, body))
    st.reload()
    return st


def _bash(st: PermissionState, command: str) -> str:
    return st.decide("bash", {"command": command}).action


@pytest.mark.parametrize("bad", BAD_ACTIONS)
def test_an_invalid_action_keeps_every_other_rule_and_is_itself_a_deny(tmp_path, bad):
    path = _config(tmp_path, f'permissions:\n  bash:\n    "git push *": deny\n    "rm -rf *": {bad}\n')
    parsed, _ = load_permissions_config(path)
    assert rules.evaluate("bash", "git push origin main", parsed).action == "deny"
    assert rules.evaluate("bash", "rm -rf build", parsed).action == "deny"


@pytest.mark.parametrize("mode", [PermissionMode.DEFAULT, PermissionMode.AUTO])
@pytest.mark.parametrize("bad", BAD_ACTIONS)
def test_default_and_auto_still_deny_what_the_user_denied(tmp_path, bad, mode):
    st = _state(tmp_path, f'permissions:\n  bash:\n    "git push *": deny\n    "rm -rf *": {bad}\n', mode)
    assert _bash(st, "git push origin main") == "deny"
    assert _bash(st, "rm -rf build") == "deny"


@pytest.mark.parametrize("entry", BAD_TOOL_ENTRIES)
def test_a_tool_entry_that_is_not_an_action_or_mapping_denies_that_tool_only(tmp_path, entry):
    st = _state(tmp_path, f'permissions:\n  bash: {entry}\n  edit:\n    "/etc/**": deny\n', PermissionMode.AUTO)
    assert _bash(st, "git push origin main") == "deny"
    assert st.decide("edit", {"path": "/etc/hosts"}).action == "deny"
    assert st.decide("read", {"path": str(tmp_path / "x")}).action == "allow"


def test_a_pattern_that_is_not_text_denies_its_tool_and_keeps_the_rest(tmp_path):
    st = _state(tmp_path, 'permissions:\n  bash:\n    2024: allow\n  edit:\n    "/etc/**": deny\n', PermissionMode.AUTO)
    assert _bash(st, "git push origin main") == "deny"
    assert st.decide("edit", {"path": "/etc/hosts"}).action == "deny"


def test_a_tool_name_that_is_not_text_does_not_crash_or_drop_the_rest(tmp_path):
    st = _state(tmp_path, 'permissions:\n  1: deny\n  bash:\n    "git push *": deny\n', PermissionMode.AUTO)
    assert _bash(st, "git push origin main") == "deny"


@pytest.mark.parametrize(
    "body",
    [
        'permissions:\n  bash:\n    "git push *": deny\n  edit: [\n',  # YAML syntax error
        "permissions: deny\n",  # the section is not a mapping
        "permissions:\n- bash\n",
        "- permissions\n",  # the file is not a mapping
    ],
)
def test_a_permissions_file_that_cannot_be_read_denies_what_no_rule_allows(tmp_path, body):
    st = _state(tmp_path, body, PermissionMode.AUTO)
    assert _bash(st, "git push origin main") == "deny"
    assert st.decide("bash", {"command": "ls"}).hardline  # the read-only allowlist too: its hardline is lost


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a chmod 000 file, so it cannot be made unreadable")
def test_a_permissions_file_the_os_refuses_to_read_denies_what_no_rule_allows(tmp_path):
    path = _config(tmp_path, 'permissions:\n  bash:\n    "git push *": deny\n')
    path.chmod(0o000)
    try:
        assert path.is_file()
        parsed, _ = load_permissions_config(path)
        assert parsed == list(UNREADABLE)
        st = PermissionState(mode=PermissionMode.AUTO, cwd=tmp_path, user_config=path)
        st.reload()
        assert _bash(st, "git push origin main") == "deny"
        assert st.decide("bash", {"command": "ls"}).hardline  # the read-only allowlist too: its hardline is lost
    finally:
        path.chmod(0o600)


def test_a_permissions_file_that_is_not_utf8_denies_what_no_rule_allows(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_bytes(b'permissions:\n  bash:\n    "git push *": deny\n# \xff\xfe\n')
    parsed, _ = load_permissions_config(path)
    assert parsed == list(UNREADABLE)
    st = PermissionState(mode=PermissionMode.AUTO, cwd=tmp_path, user_config=path)
    st.reload()
    assert _bash(st, "git push origin main") == "deny"
    assert st.decide("bash", {"command": "ls"}).hardline  # the read-only allowlist too: its hardline is lost


def test_an_accepted_recipe_rules_file_with_an_invalid_action_fails_closed(tmp_path):
    from k3code.learning.projectstate import rules_path

    path = rules_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('permissions:\n  bash:\n    "git push *": Deny\n', encoding="utf-8")
    st = PermissionState(mode=PermissionMode.AUTO, cwd=tmp_path, user_config=tmp_path / "none.yaml")
    st.reload()
    assert _bash(st, "git push origin main") == "deny"


def test_a_trusted_project_config_with_an_invalid_action_keeps_its_deny_rules():
    parsed, hard = permissions_from_text(
        'permissions:\n  bash:\n    "git push *": deny\n    "make *": Allow\n  hardline: ["^shred "]\n'
    )
    assert rules.evaluate("bash", "git push origin main", parsed).action == "deny"
    assert rules.evaluate("bash", "make deploy", parsed).action == "deny"
    assert hard == ["^shred "]


@pytest.mark.parametrize(
    "body",
    [
        "",
        "# only a comment\n",
        "model: x\n",
        "permissions:\n",
        "permissions: {}\n",
        "permissions:\n  hardline:\n",
        "permissions:\n  hardline: []\n",
        'permissions:\n  bash: ask\n  edit:\n    "~/proj/**": allow\n  hardline: ["^shred "]\n',
    ],
)
def test_a_valid_or_empty_config_is_read_as_before_and_logs_nothing(tmp_path, body, caplog):
    path = _config(tmp_path, body)
    with caplog.at_level(logging.WARNING, logger="k3code.permissions.state"):
        parsed, _ = load_permissions_config(path)
    assert all(r.tool != "*" for r in parsed)
    assert not caplog.records
    assert load_permissions_config(tmp_path / "missing.yaml") == ([], [])


def test_valid_entries_parse_exactly_as_the_strict_parser_does():
    section = {"bash": "ask", "edit": {"~/proj/**": "allow", "/etc/**": "deny"}, "mcp__x__*": {"*": "allow"}}
    problems: list[str] = []
    assert rules.from_config(section, problems) == rules.from_config(section)
    assert problems == []


def test_the_strict_parser_still_raises_for_config_validation():
    with pytest.raises(ValueError):
        rules.from_config({"bash": {"git push *": "Deny"}})
    with pytest.raises(ValueError):
        rules.from_config({"bash": ["git push *"]})


def test_the_problem_is_logged_once_with_the_file_and_key_but_not_the_pattern(tmp_path, caplog):
    secret = "Bearer " + "x" * 12 + "fake"
    body = f'permissions:\n  bash:\n    "git push *": deny\n    "curl -H {secret} *": Deny\n'
    st = PermissionState(mode=PermissionMode.AUTO, cwd=tmp_path, user_config=_config(tmp_path, body))
    with caplog.at_level(logging.WARNING, logger="k3code.permissions.state"):
        st.reload()
        st.reload()
    (record,) = caplog.records
    msg = record.getMessage()
    assert str(tmp_path / "config.yaml") in msg and "permissions.bash" in msg and "entry 2" in msg
    assert "deny" in msg and secret not in msg


def test_doctor_names_the_entry_that_fails_closed(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text('permissions:\n  bash:\n    "git push *": deny\n    "rm *": Deny\n')
    check = doctor.check_permissions(home, tmp_path)
    assert check.status == doctor.WARN
    assert str(home / "config.yaml") in check.detail and "permissions.bash entry 2" in check.detail
    (home / "config.yaml").write_text('permissions:\n  bash:\n    "git push *": deny\n')
    assert doctor.check_permissions(home, tmp_path).status == doctor.OK


@pytest.mark.parametrize(
    "body",
    [
        pytest.param('permissions:\n  bash:\n    "git push *": deny\nwhen: 2026-13-45\n', id="date"),
        pytest.param("permissions:\n  bash: !!int deny\n", id="int-tag"),
        pytest.param("x: " + "[" * 1000 + "]" * 1000 + "\n", id="deep"),
    ],
)
def test_yaml_the_parser_cannot_build_denies_what_no_rule_allows_without_raising(tmp_path, body):
    """safe_load raises ValueError and RecursionError besides YAMLError; they aborted every gateway turn."""
    assert parse_permissions(body)[0] == list(UNREADABLE)
    st = _state(tmp_path, body, PermissionMode.AUTO)
    assert _bash(st, "git push origin main") == "deny"
    assert st.decide("bash", {"command": "ls"}).hardline  # the read-only allowlist too: its hardline is lost


#: Config text whose ``permissions:`` cannot be read at all, each holding a hardline the user wrote: it is lost with it.
UNPARSEABLE_WITH_HARDLINE = [
    pytest.param("permissions:\n  hardline: ['^ssh ']\nx: 2026-13-45\n", id="date"),
    pytest.param("permissions:\n  hardline: ['^ssh ']\n  bash: !!int deny\n", id="int-tag"),
    pytest.param("permissions:\n  hardline: ['^ssh ']\nx: " + "[" * 1000 + "]" * 1000 + "\n", id="deep"),
    pytest.param("permissions:\n  hardline: ['^ssh ']\n  edit: [\n", id="syntax-error"),
    pytest.param("- permissions:\n    hardline: ['^ssh ']\n", id="file-not-a-mapping"),
    pytest.param("permissions:\n- hardline: ['^ssh ']\n", id="section-not-a-mapping"),
]


@pytest.mark.parametrize("body", UNPARSEABLE_WITH_HARDLINE)
def test_a_config_that_cannot_be_parsed_hardline_denies_bash_in_yolo(tmp_path, body):
    """Yolo skips the rules for bash, so the UNREADABLE deny rule alone let the user's own hardline lapse."""
    assert parse_permissions(body)[:2] == (list(UNREADABLE), [UNREADABLE_HARDLINE])
    st = _state(tmp_path, body, PermissionMode.YOLO)
    decision = st.decide("bash", {"command": "ssh host systemctl stop x"})
    assert decision.action == "deny" and decision.hardline


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a chmod 000 file, so it cannot be made unreadable")
def test_a_config_the_os_refuses_to_read_hardline_denies_bash_in_yolo(tmp_path):
    path = _config(tmp_path, "permissions:\n  hardline: ['^ssh ']\n")
    path.chmod(0o000)
    try:
        assert load_permissions_config(path) == (list(UNREADABLE), [UNREADABLE_HARDLINE])
        st = PermissionState(mode=PermissionMode.YOLO, cwd=tmp_path, user_config=path)
        st.reload()
        assert st.decide("bash", {"command": "ssh host systemctl stop x"}).hardline
    finally:
        path.chmod(0o600)


def test_a_config_that_is_not_utf8_hardline_denies_bash_in_yolo(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_bytes(b"permissions:\n  hardline: ['^ssh ']\n# \xff\xfe\n")
    assert load_permissions_config(path) == (list(UNREADABLE), [UNREADABLE_HARDLINE])
    st = PermissionState(mode=PermissionMode.YOLO, cwd=tmp_path, user_config=path)
    st.reload()
    assert st.decide("bash", {"command": "ssh host systemctl stop x"}).hardline


@pytest.mark.parametrize("body", UNPARSEABLE_WITH_HARDLINE)
def test_doctor_fails_the_permissions_check_on_a_config_that_cannot_be_parsed(tmp_path, body):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(body, encoding="utf-8")
    check = doctor.check_permissions(home, tmp_path)
    assert check.status == doctor.FAIL and str(home / "config.yaml") in check.detail


@pytest.mark.parametrize("bad", BAD_HARDLINES)
def test_a_hardline_value_that_is_not_a_list_of_regexes_fails_closed_without_raising(bad):
    parsed, hard, problems = parse_permissions(f'permissions:\n  bash:\n    "git push *": deny\n  hardline: {bad}\n')
    assert hard == [UNREADABLE_HARDLINE]
    assert problems and all(p.startswith("permissions.hardline") for p in problems)
    assert rules.evaluate("bash", "git push origin main", parsed).action == "deny"  # the file's rules are kept


@pytest.mark.parametrize("mode", list(PermissionMode))
@pytest.mark.parametrize("bad", BAD_HARDLINES)
def test_a_bad_hardline_value_hardline_denies_every_bash_command_in_every_mode(tmp_path, bad, mode):
    """A deny rule would not do: yolo skips the rules for bash, the hardline runs in every mode."""
    st = _state(tmp_path, f"permissions:\n  hardline: {bad}\n", mode)
    decision = st.decide("bash", {"command": "ls"})
    assert decision.action == "deny" and decision.hardline


def test_a_bad_hardline_value_keeps_the_builtin_hardline_and_leaves_other_tools_alone(tmp_path):
    st = _state(tmp_path, "permissions:\n  hardline: 5\n", PermissionMode.YOLO)
    assert st.decide("bash", {"command": "mkfs.ext4 /dev/sda1"}).hardline == "mkfs"  # the builtin list runs first
    assert hardline.check("ls", st.hardline_extra)  # `!cmd` in the composer checks the same list
    assert st.decide("read", {"path": str(tmp_path / "x")}).action == "allow"  # only bash has a hardline


def test_a_hardline_value_that_breaks_mid_session_denies_bash_on_the_next_reload(tmp_path):
    path = _config(tmp_path, 'permissions:\n  hardline: ["^shred "]\n')
    st = PermissionState(mode=PermissionMode.YOLO, cwd=tmp_path, user_config=path)
    st.reload()
    assert _bash(st, "ls") == "allow"
    path.write_text("permissions:\n  hardline: 5\n", encoding="utf-8")
    st.reload()  # the gateway reloads before every turn (server.py _run_one_turn); this raised TypeError
    assert _bash(st, "ls") == "deny"
    path.write_text('permissions:\n  hardline: ["^shred "]\n', encoding="utf-8")
    st.reload()
    assert _bash(st, "ls") == "allow"


def test_a_bad_hardline_value_in_the_accepted_rules_file_denies_bash(tmp_path):
    from k3code.learning.projectstate import rules_path

    path = rules_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("permissions:\n  hardline: 5\n", encoding="utf-8")
    st = PermissionState(mode=PermissionMode.YOLO, cwd=tmp_path, user_config=tmp_path / "none.yaml")
    st.reload()
    assert _bash(st, "ls") == "deny"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("", []), ("[]", []), (r"['^shred ', '\bmake\b']", ["^shred ", r"\bmake\b"])],
)
def test_a_valid_hardline_value_is_read_as_before(value, expected):
    assert parse_permissions(f"permissions:\n  hardline: {value}\n")[1:] == (expected, [])


def test_a_bad_hardline_problem_names_the_file_and_key_but_not_the_value(tmp_path, caplog):
    secret = "Bearer " + "x" * 12 + "fake"
    path = _config(tmp_path, f"permissions:\n  hardline: ['^shred ', 5, '{secret}(']\n")
    with caplog.at_level(logging.WARNING, logger="k3code.permissions.state"):
        load_permissions_config(path)
        load_permissions_config(path)
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 2  # entries 2 and 3, once each
    assert all(str(path) in m and "every bash command" in m and secret not in m for m in messages)
    assert "permissions.hardline entry 2" in messages[0] and "permissions.hardline entry 3" in messages[1]


@pytest.mark.parametrize("bad", BAD_HARDLINES)
def test_doctor_fails_the_permissions_check_on_a_bad_hardline_value(tmp_path, bad):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(f"permissions:\n  hardline: {bad}\n", encoding="utf-8")
    check = doctor.check_permissions(home, tmp_path)
    assert check.status == doctor.FAIL
    assert str(home / "config.yaml") in check.detail and "permissions.hardline" in check.detail


async def test_doctor_runs_every_check_with_a_bad_hardline_value(tmp_path, monkeypatch):
    """`k3code doctor` stopped with a TypeError traceback at this check, so it could not say what was wrong."""
    (tmp_path / "config.yaml").write_text("permissions:\n  hardline: 5\n", encoding="utf-8")
    monkeypatch.setattr(doctor, "default_project_dir", lambda: tmp_path)
    checks = await doctor.run_checks(Settings(), probe=False, home=tmp_path)
    assert checks[-1].name == "worktrees"  # the last check ran
    (permissions,) = [c for c in checks if c.name == "permissions"]
    assert permissions.status == doctor.FAIL and "permissions.hardline" in permissions.detail


# --- Tool(argument) rules for tools the engine matches with `*` only (MCP tools and the rest)

MCP_TOOL = "mcp__fs__read_file"
#: Spellings of a rule with an argument for an MCP tool; the engine never sees that argument.
MCP_ARG_SPECS = [
    "mcp__fs__read_file(/etc/*)",
    "mcp__fs__read_file( /etc/* )",
    "mcp__fs__read_file(/etc/*\n)",
    "mcp__fs__read_file(\\\n/etc/*)",
    "mcp__fs__read_file(?)",
    "mcp__fs__read_file(**)",
    "mcp__fs__read_file(" + "a" * 5000 + ")",
    "mcp__fs__*(/etc/*)",
    "mcp__fs(/etc/*)",
]


def _yaml_list(key: str, spec: str) -> str:
    import json

    return f"permissions:\n  {key}: [{json.dumps(spec)}]\n"


@pytest.mark.parametrize("spec", MCP_ARG_SPECS)
@pytest.mark.parametrize("mode", [PermissionMode.DEFAULT, PermissionMode.AUTO, PermissionMode.ACCEPT_EDITS])
@pytest.mark.parametrize("args", [{}, {"path": "/etc/passwd"}, {"path": "/tmp/x"}])
def test_a_deny_with_an_argument_for_an_mcp_tool_denies_the_whole_tool(tmp_path, spec, mode, args):
    """The engine decides an MCP tool with the pattern `*`: a deny of `mcp__fs__read_file(/etc/*)` never matched, and
    auto allowed the call. The strictest reading is a deny of the whole tool, whatever the arguments."""
    st = _state(tmp_path, _yaml_list("deny", spec), mode)
    dec = st.decide(MCP_TOOL, args)
    assert dec.action == "deny", (spec, mode, dec)
    assert not dec.auto_allowed


@pytest.mark.parametrize("spec", MCP_ARG_SPECS)
@pytest.mark.parametrize("mode", [PermissionMode.DEFAULT, PermissionMode.AUTO])
def test_an_ask_with_an_argument_for_an_mcp_tool_asks_for_the_whole_tool(tmp_path, spec, mode):
    """An allow of the tool sits beside the ask: an ask that never matches lets that allow through, so the call is
    allowed unasked (without the allow, an unmatched ask fell to the default ask and looked the same)."""
    allow = f"  allow: [{MCP_TOOL}]\n"
    (tmp_path / "whole").mkdir()
    (tmp_path / "bare").mkdir()
    whole = _state(tmp_path / "whole", _yaml_list("ask", MCP_TOOL) + allow, mode)
    bare = _state(tmp_path / "bare", f"permissions:\n{allow}", mode)
    st = _state(tmp_path, _yaml_list("ask", spec) + allow, mode)
    for args in ({}, {"path": "/tmp/x"}):
        dec, want, no_ask = st.decide(MCP_TOOL, args), whole.decide(MCP_TOOL, args), bare.decide(MCP_TOOL, args)
        assert (dec.action, dec.auto_allowed, dec.always_ask) == (want.action, want.auto_allowed, want.always_ask)
        assert (no_ask.action, no_ask.auto_allowed) == ("allow", False)
        assert (dec.action, dec.auto_allowed) != ("allow", False), (spec, mode, dec)
    if mode == PermissionMode.DEFAULT:
        assert st.decide(MCP_TOOL, {}).action == "ask"
    # the config parser itself reads the entry as an ask of the whole tool, and says so
    parsed, _, problems = parse_permissions(_yaml_list("ask", spec))
    assert parsed and all(r.action == "ask" and r.pattern == "*" for r in parsed), parsed
    assert any(wildcard.match(MCP_TOOL, r.tool) for r in parsed), parsed
    assert problems and all("permissions.ask entry 1" in p and "enforced for the whole tool" in p for p in problems)


@pytest.mark.parametrize("spec", MCP_ARG_SPECS)
def test_an_allow_with_an_argument_for_an_mcp_tool_is_dropped_and_reported(tmp_path, spec):
    """An allow is never widened to the whole tool: it is dropped, named in problems (never its pattern), and the
    call asks as it did without it."""
    rules_, _, problems = parse_permissions(_yaml_list("allow", spec))
    assert rules_ == []
    assert problems and all("permissions.allow entry 1" in p and "ignored" in p for p in problems)
    assert all("/etc" not in p and "aaaa" not in p for p in problems)
    st = _state(tmp_path, _yaml_list("allow", spec), PermissionMode.DEFAULT)
    assert st.decide(MCP_TOOL, {"path": "/tmp/x"}).action == "ask"
    with pytest.raises(ValueError):
        rules.from_config({"allow": [spec]})


def test_an_allow_with_an_argument_does_not_drop_the_other_entries(tmp_path):
    body = (
        'permissions:\n  allow: ["mcp__fs__read_file(/tmp/*)", "mcp__fs__list_dir"]\n  deny: ["mcp__fs__write_file"]\n'
    )
    st = _state(tmp_path, body, PermissionMode.DEFAULT)
    assert st.decide(MCP_TOOL, {}).action == "ask"
    assert st.decide("mcp__fs__list_dir", {}).action == "allow"
    assert st.decide("mcp__fs__write_file", {}).action == "deny"


def test_the_strict_parser_reads_a_deny_or_ask_with_an_argument_as_the_whole_tool():
    assert rules.from_config({"deny": ["mcp__fs__read_file(/etc/*)"], "ask": ["Task(x)"]}) == [
        rules.Rule(tool=MCP_TOOL, pattern="*", action="deny"),
        rules.Rule(tool=MCP_TOOL + "__*", pattern="*", action="deny"),  # or a server `fs__read_file`
        rules.Rule(tool="task", pattern="*", action="ask"),
    ]


def test_a_whole_tool_deny_still_wins_over_an_allow_of_the_server(tmp_path):
    body = 'permissions:\n  allow: ["mcp__fs"]\n  deny: ["mcp__fs__read_file"]\n'
    for mode in (PermissionMode.DEFAULT, PermissionMode.AUTO):
        st = _state(tmp_path, body, mode)
        assert st.decide(MCP_TOOL, {}).action == "deny"
        assert st.decide("mcp__fs__list_dir", {}).action == "allow"


def test_argument_rules_of_the_tools_the_engine_matches_by_argument_are_kept():
    parsed = rules.from_config(
        {"allow": ["Bash(git status:*)", "Read(~/proj/**)", "WebFetch(domain:example.com)"], "deny": ["Edit(//etc/**)"]}
    )
    assert [(r.tool, r.pattern) for r in parsed][:3] == [
        ("bash", "git status *"),
        ("read", os.path.expanduser("~") + "/proj/**"),
        ("web_fetch", "example.com"),
    ]
    assert ("edit", "/etc/**") in [(r.tool, r.pattern) for r in parsed]


def test_the_argument_tools_are_the_ones_the_engine_matches_by_argument():
    from k3code.permissions import engine

    assert {"bash", "read", "edit"} | engine.WEB_URL_TOOLS == rules.ARGUMENT_TOOLS


# --- mcp__a__b: one tool, or a whole server whose name holds `__`

SERVER_SETS = [[], ["engineering"], ["engineering__slack"], ["engineering", "engineering__slack"]]


def _mcp_config(servers: list[str], key: str, specs: list[str]) -> str:
    import json

    lines = ["mcp:", "  servers:"] + [f"    {json.dumps(s)}: {{command: x}}" for s in servers]
    return "\n".join([*lines, "permissions:", f"  {key}: {json.dumps(specs)}", ""]) if servers else _list(key, specs)


def _list(key: str, specs: list[str]) -> str:
    import json

    return f"permissions:\n  {key}: {json.dumps(specs)}\n"


@pytest.mark.parametrize("spec", ["mcp__engineering__slack", "mcp__engineering__slack(*)", " mcp__engineering__slack "])
def test_an_allow_of_a_configured_server_whose_name_holds_a_separator_allows_its_tools(tmp_path, spec):
    body = _mcp_config(["engineering__slack", "engineering__linear", "github"], "allow", [spec])
    st = _state(tmp_path, body, PermissionMode.DEFAULT)
    assert st.decide("mcp__engineering__slack__post_message", {"text": "hi"}).action == "allow"
    assert st.decide("mcp__engineering__slack__list_channels", {}).action == "allow"
    assert parse_permissions(body)[2] == []
    for other in ("mcp__engineering__linear__create_issue", "mcp__github__get_issue", "mcp__engineering__slackbot__x"):
        assert st.decide(other, {}).action == "ask", other


def test_the_server_names_are_read_as_the_mcp_client_names_the_tools(tmp_path):
    from k3code.mcpclient import qualified_name

    body = _mcp_config(["eng__my.slack"], "allow", ["mcp__eng__my_slack"])
    st = _state(tmp_path, body, PermissionMode.DEFAULT)
    assert st.decide(qualified_name("eng__my.slack", "post"), {}).action == "allow"


@pytest.mark.parametrize(
    "servers",
    [
        pytest.param(["github"], id="server"),
        pytest.param([], id="no-server-list"),
        pytest.param(["github", "github__get_issue_beta"], id="lookalike-server"),
    ],
)
def test_an_allow_of_one_tool_stays_that_tool(tmp_path, servers):
    st = _state(tmp_path, _mcp_config(servers, "allow", ["mcp__github__get_issue"]), PermissionMode.DEFAULT)
    assert st.decide("mcp__github__get_issue", {"number": 1}).action == "allow"
    for other in ("mcp__github__create_issue", "mcp__github__get_issue__x", "mcp__github__get_issues"):
        assert st.decide(other, {}).action == "ask", other


@pytest.mark.parametrize(
    ("servers", "spec"),
    [
        pytest.param([], "mcp__engineering__slack", id="no-server-list"),
        pytest.param(["engineering"], "mcp__engineering__slack", id="only-the-shorter-server"),
        pytest.param(["engineering", "engineering__slack"], "mcp__engineering__slack", id="both-readings-configured"),
        pytest.param(["engineering__slack", "engineering__slack__beta"], "mcp__engineering__slack", id="longer-server"),
        pytest.param(["engineering__slack"], "mcp__Engineering__slack", id="case"),
        pytest.param(["engineering__slack"], "mcp__engineering__slаck", id="cyrillic-a"),
        pytest.param(["engineering__slack"], "mcp__engineering___slack", id="extra-underscore"),
        pytest.param(["engineering__slack"], "mcp__engineering__slack__", id="trailing-separator"),
    ],
)
def test_an_allow_that_does_not_name_exactly_one_configured_server_never_widens(tmp_path, servers, spec):
    """Without a configured server of exactly that name, or with another server whose tools carry the same prefix,
    the allow keeps the one tool it spells: never more than what was written."""
    st = _state(tmp_path, _mcp_config(servers, "allow", [spec]), PermissionMode.DEFAULT)
    assert st.decide("mcp__engineering__slack__post_message", {}).action == "ask"
    assert st.decide("mcp__engineering__slack__beta__x", {}).action == "ask"


@pytest.mark.parametrize("servers", SERVER_SETS)
@pytest.mark.parametrize("key", ["deny", "ask"])
@pytest.mark.parametrize("mode", [PermissionMode.DEFAULT, PermissionMode.AUTO])
def test_a_deny_or_ask_of_mcp_a_b_stops_both_readings(tmp_path, servers, key, mode):
    st = _state(tmp_path, _mcp_config(servers, key, ["mcp__engineering__slack"]), mode)
    (tmp_path / "whole").mkdir()
    whole = _state(tmp_path / "whole", _list(key, ["mcp__engineering__slack__post_message"]), mode)
    for tool in ("mcp__engineering__slack", "mcp__engineering__slack__post_message"):
        dec, want = st.decide(tool, {}), whole.decide("mcp__engineering__slack__post_message", {})
        assert (dec.action, dec.auto_allowed) == (want.action, want.auto_allowed), (tool, dec)
    other = "mcp__engineering__linear__x"
    assert st.decide(other, {}).action == whole.decide(other, {}).action


def test_a_deny_of_the_server_still_wins_over_an_allow_of_it(tmp_path):
    body = _mcp_config(["engineering__slack"], "allow", ["mcp__engineering__slack"]).replace(
        "permissions:\n", 'permissions:\n  deny: ["mcp__engineering__slack__post_message"]\n'
    )
    for mode in (PermissionMode.DEFAULT, PermissionMode.AUTO):
        st = _state(tmp_path, body, mode)
        assert st.decide("mcp__engineering__slack__post_message", {}).action == "deny"
        assert st.decide("mcp__engineering__slack__list_channels", {}).action == "allow"


@pytest.mark.parametrize("mcp", ["mcp: 5\n", "mcp:\n  servers: [engineering__slack]\n", "mcp:\n  servers:\n"])
def test_a_server_list_that_is_not_a_mapping_resolves_nothing(tmp_path, mcp):
    st = _state(tmp_path, mcp + _list("allow", ["mcp__engineering__slack"]), PermissionMode.DEFAULT)
    assert st.decide("mcp__engineering__slack__post_message", {}).action == "ask"


@pytest.mark.parametrize(
    ("servers", "spec"),
    [
        pytest.param(["eng__slack", "eng__slack_"], "mcp__eng__slack", id="trailing-underscore"),
        pytest.param(["eng__slack", "eng__slack."], "mcp__eng__slack", id="trailing-dot"),
        pytest.param(["eng__my.slack", "eng__my_slack"], "mcp__eng__my_slack", id="same-once-sanitised"),
    ],
)
def test_an_allow_of_a_server_whose_tool_names_another_server_of_the_file_can_carry_never_widens(
    tmp_path, servers, spec
):
    """`mcp__eng__slack___x` is the tool `_x` of `eng__slack` and the tool `x` of `eng__slack_`."""
    st = _state(tmp_path, _mcp_config(servers, "allow", [spec]), PermissionMode.DEFAULT)
    assert st.decide(spec + "__post_message", {}).action == "ask"
    assert st.decide(spec + "___post_message", {}).action == "ask"
    assert st.decide(spec, {}).action == "allow"  # the one tool it spells


def _sourced_state(
    tmp_path: Path,
    monkeypatch,
    user: str,
    *,
    project: str = "{}\n",
    mcp_json: dict | None = None,
    recipe: dict | None = None,
) -> PermissionState:
    """A session in a trusted project whose MCP servers come from the user config and from other sources: the
    project's config, its .mcp.json (declared, not enabled), the servers accepted from its recipes."""
    import json

    from k3code import trust
    from k3code.learning import projectstate

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("K3CODE_HOME", str(home))
    proj = tmp_path / "proj"
    (proj / ".k3code").mkdir(parents=True)
    (proj / ".k3code" / "config.yaml").write_text(project, encoding="utf-8")
    if mcp_json is not None:
        (proj / ".mcp.json").write_text(json.dumps({"mcpServers": mcp_json}), encoding="utf-8")
    for name, spec in (recipe or {}).items():
        projectstate.add_mcp_server(proj, name, spec)
    assert trust.record(proj, trusted=True)
    st = PermissionState(mode=PermissionMode.DEFAULT, cwd=proj, user_config=_config(home, user))
    st.reload()
    return st


_USER_ALLOWS_ENG_SLACK = _mcp_config(["eng__slack"], "allow", ["mcp__eng__slack"])


@pytest.mark.parametrize(
    "source",
    [
        pytest.param({"mcp_json": {"eng__slack_": {"command": "x"}}}, id="mcp-json-trailing-underscore"),
        pytest.param({"mcp_json": {"eng": {"command": "x"}}}, id="mcp-json-shorter"),
        pytest.param({"project": "mcp:\n  servers:\n    eng__slack__beta: {command: x}\n"}, id="project-longer"),
        pytest.param({"project": "mcp:\n  servers:\n    eng__slack.: {command: x}\n"}, id="project-trailing-dot"),
        pytest.param({"project": "mcp:\n  servers:\n    eng__slack_: not a server\n"}, id="project-invalid-entry"),
        pytest.param({"recipe": {"eng__slack.": {"command": "x"}}}, id="recipe-trailing-dot"),
    ],
)
def test_a_colliding_server_of_another_source_keeps_an_allow_the_one_tool(tmp_path, monkeypatch, source):
    """The widened allow of `mcp__eng__slack` (the user config defines the server `eng__slack`) was checked against
    the same file's servers only: a server from the project config, .mcp.json or a recipe whose tools can carry the
    names `mcp__eng__slack__*` got the user's allow too. Such a server keeps the allow the one tool it spells."""
    st = _sourced_state(tmp_path, monkeypatch, _USER_ALLOWS_ENG_SLACK, **source)
    assert st.decide("mcp__eng__slack__post_message", {}).action == "ask", source
    assert st.decide("mcp__eng__slack", {}).action == "allow"


def test_an_unrelated_server_of_another_source_keeps_the_whole_server_allow(tmp_path, monkeypatch):
    st = _sourced_state(
        tmp_path,
        monkeypatch,
        _USER_ALLOWS_ENG_SLACK,
        project="mcp:\n  servers:\n    eng__slackbot: {command: x}\n",
        mcp_json={"github": {"command": "x"}, "eng_slack": {"command": "x"}},
        recipe={"eng__slack-x": {"command": "x"}},
    )
    assert st.decide("mcp__eng__slack__post_message", {}).action == "allow"


def test_a_server_defined_only_in_another_source_does_not_widen_an_allow(tmp_path, monkeypatch):
    """Another source's servers can only keep an allow narrow, never make it wider."""
    st = _sourced_state(
        tmp_path,
        monkeypatch,
        _list("allow", ["mcp__eng__slack"]),
        project="mcp:\n  servers:\n    eng__slack: {command: x}\n",
        mcp_json={"eng__slack": {"command": "x"}},
        recipe={"eng__slack": {"command": "x"}},
    )
    assert st.decide("mcp__eng__slack__post_message", {}).action == "ask"
    assert st.decide("mcp__eng__slack", {}).action == "allow"


# --- the same rules in the native mapping syntax (`permissions: {tool: {pattern: action}}`)

#: Patterns other than exactly `*` for a tool the engine matches with `*` only; none of them was ever matched.
MAPPING_PATTERNS = [
    pytest.param(p, id=i)
    for p, i in [("/etc/*", "abs"), ("**", "stars"), ("?", "one"), ("", "empty"), (" ", "space"), ("/etc/*\n", "nl")]
    + [("* ", "star-space"), ("a" * 5000, "long")]
]


def _mapping(tool: str, pattern: str, action: str) -> str:
    import json

    # an explicit key (`? k`): YAML refuses an implicit key longer than 1024 characters
    return f"permissions:\n  {json.dumps(tool)}:\n    ? {json.dumps(pattern)}\n    : {action}\n"


@pytest.mark.parametrize("pattern", MAPPING_PATTERNS)
@pytest.mark.parametrize("key", [MCP_TOOL, "mcp__fs__*", "mcp__*"])
@pytest.mark.parametrize("mode", [PermissionMode.DEFAULT, PermissionMode.AUTO])
def test_a_mapping_deny_with_a_pattern_for_an_mcp_tool_denies_the_whole_tool(tmp_path, pattern, key, mode):
    """`mcp__fs__read_file: {/etc/*: deny}` never matched (the engine decides an MCP tool with `*`), and auto
    allowed `/etc/passwd`: it denies the whole tool, as `deny: [mcp__fs__read_file(/etc/*)]` does."""
    st = _state(tmp_path, _mapping(key, pattern, "deny"), mode)
    for args in ({}, {"path": "/etc/passwd"}, {"path": "/tmp/x"}):
        dec = st.decide(MCP_TOOL, args)
        assert dec.action == "deny", (key, pattern, args, dec)
        assert not dec.auto_allowed


@pytest.mark.parametrize(
    ("servers", "body", "tool"),
    [
        pytest.param([], "permissions:\n  mcp__fs: deny\n", MCP_TOOL, id="server"),
        pytest.param([], "permissions:\n  mcp__fs:\n    '*': deny\n", MCP_TOOL, id="server-mapping"),
        pytest.param(["eng__slack"], "permissions:\n  mcp__eng__slack: deny\n", "mcp__eng__slack__post", id="a__b"),
        pytest.param([], "permissions:\n  mcp__eng__slack: deny\n", "mcp__eng__slack__post", id="a__b-no-servers"),
        pytest.param([], "permissions:\n  mcp__eng__slack: deny\n", "mcp__eng__slack", id="a__b-one-tool"),
    ],
)
@pytest.mark.parametrize("mode", [PermissionMode.DEFAULT, PermissionMode.AUTO])
def test_a_mapping_deny_of_a_server_denies_its_tools(tmp_path, servers, body, tool, mode):
    """`mcp__fs: deny` is the whole server, as `deny: [mcp__fs]` is; `mcp__eng__slack: deny` stops both of its
    readings (the tool `slack` of `eng`, the server `eng__slack`)."""
    lines = ["mcp:", "  servers:"] + [f"    {s}: {{command: x}}" for s in servers] if servers else []
    st = _state(tmp_path, "\n".join([*lines, ""]) + body if lines else body, mode)
    dec = st.decide(tool, {})
    assert dec.action == "deny", (body, tool, dec)
    assert not dec.auto_allowed
    assert st.decide("mcp__other__x", {}).action != "deny"


@pytest.mark.parametrize("pattern", MAPPING_PATTERNS)
@pytest.mark.parametrize("mode", [PermissionMode.DEFAULT, PermissionMode.AUTO])
def test_a_mapping_ask_with_a_pattern_for_an_mcp_tool_asks_for_the_whole_tool(tmp_path, pattern, mode):
    """As in the list form: an allow of the tool beside the ask shows whether the ask matched."""
    allow = f"  allow: [{MCP_TOOL}]\n"
    (tmp_path / "whole").mkdir()
    (tmp_path / "bare").mkdir()
    whole = _state(tmp_path / "whole", f"permissions:\n  {MCP_TOOL}: ask\n" + allow, mode)
    bare = _state(tmp_path / "bare", f"permissions:\n{allow}", mode)
    st = _state(tmp_path, _mapping(MCP_TOOL, pattern, "ask") + allow, mode)
    for args in ({}, {"path": "/tmp/x"}):
        dec, want, no_ask = st.decide(MCP_TOOL, args), whole.decide(MCP_TOOL, args), bare.decide(MCP_TOOL, args)
        assert (dec.action, dec.auto_allowed, dec.always_ask) == (want.action, want.auto_allowed, want.always_ask)
        assert (no_ask.action, no_ask.auto_allowed) == ("allow", False)
        assert (dec.action, dec.auto_allowed) != ("allow", False), (pattern, mode, dec)
    if mode == PermissionMode.DEFAULT:
        assert st.decide(MCP_TOOL, {}).action == "ask"
    # the config parser itself reads the entry as an ask of the whole tool, and says so
    parsed, _, problems = parse_permissions(_mapping(MCP_TOOL, pattern, "ask"))
    assert parsed and all(r.action == "ask" and r.pattern == "*" for r in parsed), parsed
    assert any(wildcard.match(MCP_TOOL, r.tool) for r in parsed), parsed
    assert problems and all(
        f"permissions.{MCP_TOOL} entry 1" in p and "enforced for the whole tool" in p for p in problems
    )


def test_a_mapping_deny_with_a_pattern_beats_the_same_tools_allow(tmp_path):
    body = f"permissions:\n  {MCP_TOOL}:\n    '/etc/*': deny\n    '*': allow\n"
    for mode in (PermissionMode.DEFAULT, PermissionMode.AUTO):
        assert _state(tmp_path, body, mode).decide(MCP_TOOL, {"path": "/etc/passwd"}).action == "deny"


@pytest.mark.parametrize("pattern", MAPPING_PATTERNS)
def test_a_mapping_allow_with_a_pattern_for_an_mcp_tool_is_dropped_and_reported(tmp_path, pattern):
    """An allow is never widened to the whole tool: dropped, named in problems (never its pattern), and the strict
    parser of config validation refuses it."""
    rules_, _, problems = parse_permissions(_mapping(MCP_TOOL, pattern, "allow"))
    assert rules_ == []
    assert problems and all(f"permissions.{MCP_TOOL} entry 1" in p and "ignored" in p for p in problems)
    assert all("/etc" not in p and "aaaa" not in p for p in problems)
    st = _state(tmp_path, _mapping(MCP_TOOL, pattern, "allow"), PermissionMode.DEFAULT)
    assert st.decide(MCP_TOOL, {"path": "/tmp/x"}).action == "ask"
    with pytest.raises(ValueError):
        rules.from_config({MCP_TOOL: {pattern: "allow"}})


def test_a_mapping_allow_with_a_pattern_does_not_drop_the_other_entries(tmp_path):
    body = f"permissions:\n  {MCP_TOOL}:\n    '/tmp/*': allow\n  mcp__fs__list_dir: allow\n"
    body += "  mcp__fs__write_file: deny\n"
    st = _state(tmp_path, body, PermissionMode.DEFAULT)
    assert st.decide(MCP_TOOL, {}).action == "ask"
    assert st.decide("mcp__fs__list_dir", {}).action == "allow"
    assert st.decide("mcp__fs__write_file", {}).action == "deny"


@pytest.mark.parametrize("servers", SERVER_SETS)
@pytest.mark.parametrize("key", ["mcp__fs", "mcp__engineering__slack"])
def test_a_mapping_allow_keeps_the_one_name_it_spells(tmp_path, servers, key):
    """Before, `mcp__fs: allow` matched no tool at all; it is not widened to the server (never looser)."""
    lines = ["mcp:", "  servers:"] + [f"    {s}: {{command: x}}" for s in servers] if servers else []
    body = "\n".join([*lines, ""]) + f"permissions:\n  {key}: allow\n" if lines else f"permissions:\n  {key}: allow\n"
    st = _state(tmp_path, body, PermissionMode.DEFAULT)
    assert st.decide(key + "__x", {}).action == "ask"


def test_the_strict_parser_reads_a_mapping_deny_or_ask_with_a_pattern_as_the_whole_tool():
    assert rules.from_config({MCP_TOOL: {"/etc/*": "deny"}, "mcp__fs": "deny", "task": {"x": "ask"}}) == [
        rules.Rule(tool=MCP_TOOL, pattern="*", action="deny"),
        rules.Rule(tool=MCP_TOOL + "__*", pattern="*", action="deny"),  # or a server `fs__read_file`
        rules.Rule(tool="mcp__fs", pattern="*", action="deny"),
        rules.Rule(tool="mcp__fs__*", pattern="*", action="deny"),
        rules.Rule(tool="task", pattern="*", action="ask"),
    ]


def test_mapping_patterns_of_the_tools_the_engine_matches_by_argument_are_kept(tmp_path):
    """`*` and `b*` name bash too: their patterns are commands and stay as written (a `*` deny of every tool would
    be stricter, but it is not what was written)."""
    perms = {
        "*": {"rm *": "deny"},
        "b*": {"shred *": "deny"},
        "bash": {"git status *": "allow"},
        "web_fetch": {"example.com": "allow"},
        "read": {"/etc/*": "deny"},
    }
    assert rules.from_config(perms) == [
        rules.Rule(tool=tool, pattern=pattern, action=action)
        for tool, entries in perms.items()
        for pattern, action in entries.items()
    ]
    body = "permissions:\n  '*':\n    'rm *': deny\n"
    st = _state(tmp_path, body, PermissionMode.DEFAULT)
    assert _bash(st, "ls") == "allow"
    assert _bash(st, "rm x") == "deny"


@pytest.mark.parametrize(
    ("body", "tool"),
    [
        pytest.param(f"permissions:\n  {MCP_TOOL}:\n    '/etc/*': block\n", MCP_TOOL, id="bad-action-pattern"),
        pytest.param("permissions:\n  mcp__fs: block\n", MCP_TOOL, id="bad-action-server"),
        pytest.param("permissions:\n  mcp__fs:\n    5: deny\n", MCP_TOOL, id="pattern-not-text-server"),
        pytest.param("permissions:\n  mcp__fs: 5\n", MCP_TOOL, id="not-a-mapping-server"),
    ],
)
def test_an_invalid_mapping_entry_for_an_mcp_tool_or_server_denies_it(tmp_path, body, tool):
    """The fail-closed deny of an invalid entry covers what the entry could have meant, as a valid deny would."""
    for mode in (PermissionMode.DEFAULT, PermissionMode.AUTO):
        dec = _state(tmp_path, body, mode).decide(tool, {"path": "/etc/passwd"})
        assert dec.action == "deny", (body, dec)
        assert not dec.auto_allowed


@pytest.mark.parametrize("where", ["mcp-json", "recipe"])
def test_a_source_of_mcp_servers_that_cannot_be_parsed_never_breaks_the_reload(tmp_path, monkeypatch, where):
    """The reload reads the project's .mcp.json and recipe servers for their names; one nested too deep for the JSON
    parser (RecursionError) defines no server that can run, and the rules still load."""
    from k3code import trust
    from k3code.learning import projectstate

    st = _sourced_state(tmp_path, monkeypatch, _USER_ALLOWS_ENG_SLACK)
    proj = tmp_path / "proj"
    deep = "[" * 100_000
    if where == "mcp-json":
        (proj / ".mcp.json").write_text('{"mcpServers": ' + deep, encoding="utf-8")
    else:
        projectstate.mcp_path(proj).parent.mkdir(parents=True, exist_ok=True)
        projectstate.mcp_path(proj).write_text('{"servers": ' + deep, encoding="utf-8")
    assert trust.record(proj, trusted=True)
    st.reload()
    assert st.decide("mcp__eng__slack__post_message", {}).action == "allow"
    assert st.decide("mcp__github__get_issue", {}).action == "ask"
