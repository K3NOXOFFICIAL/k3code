"""/permissions add/remove: the shared set_rule/remove_rule helpers and the slash path that uses them."""

from __future__ import annotations

import pytest

from k3code import trust
from k3code.commands.permissions_cmd import remove_rule, set_rule
from k3code.paths import project_config_path, user_config_path
from k3code.permissions.rules import Rule
from k3code.permissions.state import PermissionState
from m1cmd_helpers import cmd, make_server, new_session


async def test_slash_rm_keeps_a_trusted_project_trusted(tmp_path, monkeypatch):
    server, _ = make_server(tmp_path, monkeypatch)
    sid = await new_session(server, tmp_path)
    await cmd(server, "/permissions allow bash ls * --project", sid)
    await cmd(server, "/permissions allow bash pwd --project", sid)
    assert trust.decision(tmp_path) == trust.TRUSTED  # k3code created the file: trusted at once

    res = await cmd(server, "/permissions rm p1", sid)
    assert res["output"].startswith("Removed p1 from ")
    assert trust.decision(tmp_path) == trust.TRUSTED  # k3code's own edit must not drop the trust
    await server.close()


def _perms(tmp_path, monkeypatch) -> PermissionState:
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path.parent / f"{tmp_path.name}-k3home"))
    perms = PermissionState(cwd=tmp_path)
    perms.reload()
    return perms


def test_set_rule_session_scope_stays_in_memory(tmp_path, monkeypatch):
    perms = _perms(tmp_path, monkeypatch)
    out = set_rule(perms, action="deny", tool="bash", pattern="rm *", scope="session")
    assert out == {"action": "deny", "tool": "bash", "pattern": "rm *", "scope": "session", "path": None}
    assert perms.session_rules == [Rule(tool="bash", pattern="rm *", action="deny")]
    assert not project_config_path(tmp_path).exists()


def test_set_rule_project_and_user_scopes_persist(tmp_path, monkeypatch):
    perms = _perms(tmp_path, monkeypatch)
    proj = set_rule(perms, action="allow", tool="bash", pattern="ls *", scope="project")
    user = set_rule(perms, action="ask", tool="bash", pattern="git push *", scope="user")
    assert proj["path"] == str(project_config_path(tmp_path)) and user["path"] == str(user_config_path())
    assert Rule(tool="bash", pattern="ls *", action="allow") in perms.project_rules
    assert Rule(tool="bash", pattern="git push *", action="ask") in perms.user_rules


def test_set_rule_replace_id_swaps_the_rule(tmp_path, monkeypatch):
    perms = _perms(tmp_path, monkeypatch)
    set_rule(perms, action="allow", tool="bash", pattern="ls *", scope="project")
    set_rule(perms, action="deny", tool="bash", pattern="ls *", scope="project", replace_id="p1")
    assert perms.project_rules == [Rule(tool="bash", pattern="ls *", action="deny")]
    with pytest.raises(ValueError, match="No rule p9"):
        set_rule(perms, action="allow", tool="bash", pattern="x", scope="session", replace_id="p9")
    assert perms.session_rules == []


def test_set_rule_rejects_unknown_scope_and_action(tmp_path, monkeypatch):
    perms = _perms(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="scope"):
        set_rule(perms, action="allow", tool="bash", pattern="ls", scope="global")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="action"):
        set_rule(perms, action="maybe", tool="bash", pattern="ls", scope="session")


def test_remove_rule(tmp_path, monkeypatch):
    perms = _perms(tmp_path, monkeypatch)
    set_rule(perms, action="allow", tool="bash", pattern="ls *", scope="session")
    set_rule(perms, action="allow", tool="bash", pattern="pwd", scope="project")
    assert remove_rule(perms, "s1") is True and perms.session_rules == []
    assert remove_rule(perms, "p1") is True and perms.project_rules == []
    assert remove_rule(perms, "p1") is False  # gone: unknown id
    with pytest.raises(ValueError, match="Built-in rules cannot be removed"):
        remove_rule(perms, "b1")


def test_remove_rule_from_a_claude_code_list(tmp_path):
    """/permissions rm must drop a rule stored as a Claude Code list (permissions.allow: ["Bash(git push:*)"]):
    the old code looked for permissions.<tool> and never found it, so the rule stayed."""
    import yaml

    from k3code.commands.permissions_cmd import _remove_from_config

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"permissions": {"allow": ["Bash(git push:*)", "Bash(npm test)"]}}))
    rule = Rule(tool="bash", pattern="git push *", action="allow")
    assert _remove_from_config(path, rule) is True
    assert yaml.safe_load(path.read_text())["permissions"]["allow"] == ["Bash(npm test)"]
    # a specifier that does not match is left alone
    assert _remove_from_config(path, Rule(tool="bash", pattern="nope", action="allow")) is False
    # emptying the list drops the section
    path2 = tmp_path / "c2.yaml"
    path2.write_text(yaml.safe_dump({"permissions": {"allow": ["Bash(git push:*)"]}}))
    assert _remove_from_config(path2, Rule(tool="bash", pattern="git push *", action="allow")) is True
    assert "allow" not in yaml.safe_load(path2.read_text())["permissions"]


def test_remove_rule_from_a_list_beside_a_section_of_the_same_tool(tmp_path, monkeypatch):
    """A `bash:` section without the rule must not end the search: the rule is in the `allow` list."""
    import yaml

    perms = _perms(tmp_path, monkeypatch)
    path = project_config_path(tmp_path)
    path.parent.mkdir()
    path.write_text(yaml.safe_dump({"permissions": {"allow": ["Bash(git push:*)"], "bash": {"ls *": "allow"}}}))
    trust.record(tmp_path, trusted=True)
    perms.reload()
    assert perms.project_rules[0] == Rule(tool="bash", pattern="git push *", action="allow")
    assert remove_rule(perms, "p1") is True
    assert yaml.safe_load(path.read_text())["permissions"] == {"bash": {"ls *": "allow"}}

    path.write_text(yaml.safe_dump({"permissions": {"allow": ["Bash(git push:*)"], "bash": "ask"}}))
    trust.record(tmp_path, trusted=True)
    perms.reload()
    assert remove_rule(perms, "p1") is True
    assert yaml.safe_load(path.read_text())["permissions"] == {"bash": "ask"}


def test_remove_a_path_rule_from_a_list(tmp_path):
    """The loader reads a relative path deny as `*/src/**`, so the entry is found by what the loader makes of it."""
    import yaml

    from k3code.commands.permissions_cmd import _remove_from_config
    from k3code.permissions.rules import from_config

    path = tmp_path / "config.yaml"
    entries = ["Read(src/**)", "Read(secrets)", "Read(secrets/*)"]
    path.write_text(yaml.safe_dump({"permissions": {"deny": entries}}))
    [rule] = from_config({"deny": ["Read(src/**)"]})
    assert rule.pattern == "*/src/**"
    assert _remove_from_config(path, rule) is True
    assert yaml.safe_load(path.read_text())["permissions"]["deny"] == entries[1:]
    # `Read(secrets)` reads as this rule too, but dropping it would also open `secrets` itself
    assert _remove_from_config(path, Rule(tool="read", pattern="*/secrets/*", action="deny")) is True
    assert yaml.safe_load(path.read_text())["permissions"]["deny"] == ["Read(secrets)"]


@pytest.mark.parametrize(
    ("section", "removed", "kept"),
    [
        # `Read(secrets)` is the name and what is inside it
        ({"deny": ["Read(secrets)"]}, ("read", "*/secrets/*"), {("read", "*/secrets", "deny")}),
        ({"deny": ["Read(secrets)"]}, ("read", "*/secrets"), {("read", "*/secrets/*", "deny")}),
        # a section of the same tool keeps its rules, and the sibling deny beats an allow of the same pattern
        (
            {"deny": ["Read(secrets)"], "read": "allow"},
            ("read", "*/secrets/*"),
            {("read", "*", "allow"), ("read", "*/secrets", "deny")},
        ),
        (
            {"deny": ["Read(secrets)"], "read": {"*/secrets": "allow"}},
            ("read", "*/secrets/*"),
            {("read", "*/secrets", "deny")},
        ),
        # an ask sibling must not replace a deny that is already there
        (
            {"ask": ["Read(secrets)"], "read": {"*/secrets": "deny"}},
            ("read", "*/secrets/*"),
            {("read", "*/secrets", "deny")},
        ),
        # `mcp__a__b` is that tool and the whole server `a__b`, in a list and as a key
        ({"deny": ["mcp__a__b"]}, ("mcp__a__b", "*"), {("mcp__a__b__*", "*", "deny")}),
        ({"mcp__fs": "deny"}, ("mcp__fs", "*"), {("mcp__fs__*", "*", "deny")}),
        ({"mcp__fs": {"*": "deny"}}, ("mcp__fs", "*"), {("mcp__fs__*", "*", "deny")}),
    ],
)
def test_remove_rule_keeps_the_other_rules_of_its_entry(tmp_path, section, removed, kept):
    """One entry can stand for several rules: removing one must not silently drop the others (a deny above all)."""
    import yaml

    from k3code.commands.permissions_cmd import _remove_from_config
    from k3code.permissions.state import load_permissions_config

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"permissions": section}))
    action = "ask" if "ask" in section else "deny"
    assert _remove_from_config(path, Rule(tool=removed[0], pattern=removed[1], action=action)) is True
    rules, _hard = load_permissions_config(path)
    assert {(r.tool, r.pattern, r.action) for r in rules} == kept


@pytest.mark.parametrize("entry", ["deny", {"*": "deny"}, "ask"])
@pytest.mark.parametrize("replace", [True, False])
def test_set_rule_over_an_entry_keeps_its_other_rules(tmp_path, monkeypatch, entry, replace):
    """`mcp__fs: deny` is the whole server `mcp__fs__*` too: an allow written over it must not open the server."""
    import yaml

    perms = _perms(tmp_path, monkeypatch)
    path = project_config_path(tmp_path)
    path.parent.mkdir()
    path.write_text(yaml.safe_dump({"permissions": {"mcp__fs": entry}}))
    trust.record(tmp_path, trusted=True)
    perms.reload()
    old = perms.project_rules[1]
    assert (old.tool, old.pattern) == ("mcp__fs__*", "*")
    replace_id = "p1" if replace else None
    set_rule(perms, action="allow", tool="mcp__fs", pattern="*", scope="project", replace_id=replace_id)
    assert set(perms.project_rules) == {Rule(tool="mcp__fs", pattern="*", action="allow"), old}
    assert trust.decision(tmp_path) == trust.TRUSTED


def test_set_rule_over_an_entry_adds_nothing_the_new_rule_covers(tmp_path, monkeypatch):
    import yaml

    perms = _perms(tmp_path, monkeypatch)
    set_rule(perms, action="ask", tool="mcp__fs", pattern="*", scope="project")
    set_rule(perms, action="deny", tool="mcp__fs", pattern="*", scope="project", replace_id="p1")
    config = yaml.safe_load(project_config_path(tmp_path).read_text())
    assert config["permissions"] == {"mcp__fs": {"*": "deny"}}


def test_remove_rule_refuses_when_the_rest_of_its_entry_cannot_be_kept(tmp_path):
    """`mcp__a__b: deny` always reads as `mcp__a__b__*` too, so the server's deny cannot go and the tool's stay."""
    import yaml

    from k3code.commands.permissions_cmd import _remove_from_config

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"permissions": {"deny": ["mcp__a__b"]}}))
    before = path.read_text()
    with pytest.raises(ValueError, match=r"deny mcp__a__b \*, deny mcp__a__b__\* \*"):
        _remove_from_config(path, Rule(tool="mcp__a__b__*", pattern="*", action="deny"))
    assert path.read_text() == before


def test_set_rule_replace_keeps_the_old_rule_when_the_add_fails(tmp_path, monkeypatch):
    perms = _perms(tmp_path, monkeypatch)
    set_rule(perms, action="allow", tool="bash", pattern="ls *", scope="project")

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr("k3code.commands.permissions_cmd.persist_rules", broken)
    with pytest.raises(OSError, match="disk full"):
        set_rule(perms, action="allow", tool="bash", pattern="ls -la *", scope="project", replace_id="p1")
    perms.reload()
    assert perms.project_rules == [Rule(tool="bash", pattern="ls *", action="allow")]


def test_set_rule_replace_edits_a_pattern_in_place(tmp_path, monkeypatch):
    perms = _perms(tmp_path, monkeypatch)
    set_rule(perms, action="allow", tool="bash", pattern="ls *", scope="project")
    set_rule(perms, action="allow", tool="bash", pattern="ls -la *", scope="project", replace_id="p1")
    assert perms.project_rules == [Rule(tool="bash", pattern="ls -la *", action="allow")]
    set_rule(perms, action="allow", tool="bash", pattern="ls -la *", scope="project", replace_id="p1")  # no change
    assert perms.project_rules == [Rule(tool="bash", pattern="ls -la *", action="allow")]


def test_set_rule_replace_in_the_session_and_across_scopes(tmp_path, monkeypatch):
    perms = _perms(tmp_path, monkeypatch)
    set_rule(perms, action="allow", tool="bash", pattern="ls *", scope="session")
    set_rule(perms, action="deny", tool="bash", pattern="ls *", scope="session", replace_id="s1")
    assert perms.session_rules == [Rule(tool="bash", pattern="ls *", action="deny")]
    set_rule(perms, action="deny", tool="bash", pattern="ls *", scope="user", replace_id="s1")
    assert perms.session_rules == [] and perms.user_rules == [Rule(tool="bash", pattern="ls *", action="deny")]


def test_set_rule_replace_of_a_builtin_writes_nothing(tmp_path, monkeypatch):
    perms = _perms(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Built-in rules cannot be removed"):
        set_rule(perms, action="allow", tool="bash", pattern="ls *", scope="project", replace_id="b1")
    assert not project_config_path(tmp_path).exists()
