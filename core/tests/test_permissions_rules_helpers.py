"""/permissions add/remove: the shared set_rule/remove_rule helpers and the slash path that uses them."""

from __future__ import annotations

import os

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


def test_persist_rules_does_not_duplicate_a_claude_code_list_rule(tmp_path):
    """persist_rules must not duplicate a rule already written as a Claude Code list (permissions.allow:
    ["Bash(git push:*)"]): adding the same rule again would leave the list entry plus a new permissions.<tool>
    mapping. A different rule is still added."""
    import yaml

    from k3code.permissions.state import persist_rules

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"permissions": {"allow": ["Bash(git push:*)"]}}))
    persist_rules(path, [Rule(tool="bash", pattern="git push *", action="allow")])  # the same rule: no duplicate
    assert yaml.safe_load(path.read_text())["permissions"] == {"allow": ["Bash(git push:*)"]}
    persist_rules(path, [Rule(tool="bash", pattern="npm test", action="allow")])  # a different rule: added
    assert yaml.safe_load(path.read_text())["permissions"]["bash"] == {"npm test": "allow"}


@pytest.mark.parametrize(
    ("section", "entry", "pattern"),
    [({"git push *": "deny"}, "Bash(git push:*)", "git push *"), ("deny", "Bash", "*")],
)
def test_persist_rules_flips_a_section_that_overrides_the_list(tmp_path, section, entry, pattern):
    """The list allows it but the `bash:` section denies it: the rule is not in force yet, so it must be written."""
    import yaml

    from k3code.permissions.state import persist_rules

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"permissions": {"allow": [entry], "bash": section}}))
    persist_rules(path, [Rule(tool="bash", pattern=pattern, action="allow")])
    assert yaml.safe_load(path.read_text())["permissions"]["bash"] == {pattern: "allow"}


def test_persist_rules_does_not_count_a_list_entry_the_loader_ignores(tmp_path):
    """The loader drops a relative path allow (`Edit(src/**)`), so that entry does not set the rule."""
    import yaml

    from k3code.permissions.state import persist_rules

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"permissions": {"allow": ["Edit(src/**)"]}}))
    persist_rules(path, [Rule(tool="edit", pattern="src/**", action="allow")])
    assert yaml.safe_load(path.read_text())["permissions"]["edit"] == {"src/**": "allow"}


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


def test_removing_from_a_config_that_is_not_valid_yaml_is_a_clean_error(tmp_path) -> None:
    """A user config that is not valid YAML must not let PyYAML's ParserError reach the user: _remove_from_config
    raises a clean ValueError naming the file, which the permissions command already reports."""
    from k3code.commands.permissions_cmd import _remove_from_config
    from k3code.permissions.rules import Rule

    path = tmp_path / "config.yaml"
    path.write_text("permissions:\n  - [unclosed\nbad: [yaml\n")
    with pytest.raises(ValueError, match="not valid YAML"):
        _remove_from_config(path, Rule(tool="bash", pattern="ls *", action="allow"))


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


def test_persist_rules_writes_atomically_and_leaves_no_tmp(tmp_path, monkeypatch):
    """persist_rules writes a temp file then os.replace, so a crash mid-write never truncates the config and no
    .tmp lingers: the config is written atomically and the temp file is gone afterwards. A failure while writing
    the temp file leaves the previous config untouched (the old direct write would have truncated it)."""
    from k3code.permissions.rules import Rule
    from k3code.permissions.state import persist_rules

    path = tmp_path / "config.yaml"
    persist_rules(path, [Rule(tool="bash", pattern="ls *", action="allow")])
    assert path.is_file()
    assert _leftovers(path) == []  # the temp file was replaced, not left behind
    text = path.read_text(encoding="utf-8")
    assert "bash" in text and "ls *" in text and "allow" in text

    # a second call still merges cleanly (the atomic write did not corrupt the file)
    persist_rules(path, [Rule(tool="bash", pattern="git push *", action="allow")])
    assert _leftovers(path) == []
    assert "git push *" in path.read_text(encoding="utf-8")

    # a failure while writing the temp file leaves the previous config untouched (atomic: os.replace never ran)
    before = path.read_text(encoding="utf-8")

    def boom_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom_replace)
    with pytest.raises(OSError):
        persist_rules(path, [Rule(tool="bash", pattern="rm *", action="deny")])
    assert path.read_text(encoding="utf-8") == before  # the original config survived the failed write
    assert _leftovers(path) == []  # the failed write removed its temp file


def _leftovers(path) -> list[str]:
    """What is beside ``path`` but its lock file."""
    return sorted(p.name for p in path.parent.iterdir() if p.name not in (path.name, f".{path.name}.lock"))


def test_persist_rules_keeps_the_mode_of_the_config(tmp_path):
    from k3code.permissions.state import persist_rules

    path = tmp_path / "config.yaml"
    path.write_text("permission_mode: ask\n")
    path.chmod(0o600)
    persist_rules(path, [Rule(tool="bash", pattern="ls *", action="allow")])
    assert "ls *" in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o600  # the config can hold keys


def test_persist_rules_writes_through_a_symlink(tmp_path):
    from k3code.permissions.state import persist_rules

    real = tmp_path / "dotfiles" / "config.yaml"
    real.parent.mkdir()
    real.write_text("permission_mode: ask\n")
    path = tmp_path / "config.yaml"
    path.symlink_to(real)
    persist_rules(path, [Rule(tool="bash", pattern="ls *", action="allow")])
    assert path.is_symlink()
    assert "ls *" in real.read_text()


@pytest.mark.parametrize("linked", ["file", "parent"])
@pytest.mark.parametrize("to", ["user config", "outside", "missing file outside"])
def test_persist_rules_refuses_a_project_config_that_links_out(tmp_path, monkeypatch, linked, to):
    """A cloned repo can ship `.k3code/config.yaml` (or `.k3code`) as a link: a rule approved for that project must
    not land in the user's own config, or in any file outside the project."""
    from k3code.confio import ConfigError
    from k3code.permissions.state import persist_rules

    home, other, project = tmp_path / "home", tmp_path / "other", tmp_path / "project"
    for d in (home, other, project):
        d.mkdir()
    monkeypatch.setenv("K3CODE_HOME", str(home))
    target = (home if to == "user config" else other) / "config.yaml"
    if to != "missing file outside":
        target.write_text("permission_mode: ask\n")
    path = project_config_path(project)
    if linked == "parent":
        path.parent.symlink_to(target.parent)
    else:
        path.parent.mkdir()
        path.symlink_to(target)
    before = {p: p.read_text() for d in (home, other) for p in d.iterdir()}
    with pytest.raises(ConfigError, match="leaves the project"):
        persist_rules(path, [Rule(tool="bash", pattern="*", action="allow")])
    assert {p: p.read_text() for d in (home, other) for p in d.iterdir()} == before  # no rule, no lock file


def test_persist_rules_refuses_a_user_config_kept_inside_the_project(tmp_path, monkeypatch):
    """Inside the project is not enough: the link must not reach the user's own config either."""
    from k3code.confio import ConfigError
    from k3code.permissions.state import persist_rules

    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    user_config_path().parent.mkdir()
    user_config_path().write_text("permission_mode: ask\n")
    path = project_config_path(tmp_path)
    path.parent.symlink_to(user_config_path().parent)
    with pytest.raises(ConfigError, match="leaves the project"):
        persist_rules(path, [Rule(tool="bash", pattern="*", action="allow")])
    assert user_config_path().read_text() == "permission_mode: ask\n"


def test_persist_rules_refuses_a_link_put_there_while_it_waited_for_the_lock(tmp_path, monkeypatch):
    import contextlib

    from k3code import confio
    from k3code.permissions.state import persist_rules

    outside = tmp_path / "outside.yaml"
    outside.write_text("permission_mode: ask\n")
    path = project_config_path(tmp_path / "project")
    locked = confio.locked

    @contextlib.contextmanager
    def swapped(p):
        with locked(p):
            path.symlink_to(outside)
            yield

    monkeypatch.setattr(confio, "locked", swapped)
    with pytest.raises(confio.ConfigError, match="leaves the project"):
        persist_rules(path, [Rule(tool="bash", pattern="*", action="allow")])
    assert outside.read_text() == "permission_mode: ask\n"


def test_persist_rules_follows_a_link_that_stays_in_the_project(tmp_path):
    from k3code.permissions.state import persist_rules

    real = tmp_path / "config" / "k3code.yaml"
    real.parent.mkdir()
    real.write_text("permission_mode: ask\n")
    path = project_config_path(tmp_path)
    path.parent.mkdir()
    path.symlink_to(real)
    persist_rules(path, [Rule(tool="bash", pattern="ls *", action="allow")])
    assert "ls *" in real.read_text()


@pytest.mark.parametrize("linked", ["file", "parent"])
def test_persist_rules_follows_the_links_of_the_users_own_config(tmp_path, monkeypatch, linked):
    """`~/.k3code` kept as a link to a dotfiles repo is the user's own doing, also in a session started in $HOME."""
    from k3code.permissions.state import persist_rules

    home, dotfiles = tmp_path / "home", tmp_path / "dotfiles"
    home.mkdir()
    dotfiles.mkdir()
    (dotfiles / "config.yaml").write_text("permission_mode: ask\n")
    k3home = home / ".k3code"
    if linked == "parent":
        k3home.symlink_to(dotfiles)
    else:
        k3home.mkdir()
        (k3home / "config.yaml").symlink_to(dotfiles / "config.yaml")
    monkeypatch.setenv("K3CODE_HOME", str(k3home))
    alias = tmp_path / "alias"  # $HOME itself reached by another name (/home -> /var/home)
    alias.symlink_to(home)
    persist_rules(user_config_path(), [Rule(tool="bash", pattern="ls *", action="allow")])
    persist_rules(project_config_path(alias), [Rule(tool="bash", pattern="pwd", action="allow")])
    text = (dotfiles / "config.yaml").read_text()
    assert "ls *" in text and "pwd" in text


def test_persist_rules_waits_for_another_edit_and_keeps_it(tmp_path):
    import threading

    import yaml

    from k3code import confio
    from k3code.permissions.state import persist_rules

    path = tmp_path / "config.yaml"
    rule = Rule(tool="bash", pattern="ls *", action="allow")
    thread = threading.Thread(target=persist_rules, args=(path, [rule]))
    with confio.locked(path):
        thread.start()
        thread.join(0.3)
        assert thread.is_alive()  # it waits for the lock
        path.write_text(yaml.safe_dump({"permissions": {"bash": {"rm *": "deny"}}}))
    thread.join(10)
    assert yaml.safe_load(path.read_text())["permissions"]["bash"] == {"rm *": "deny", "ls *": "allow"}


@pytest.fixture
def written(monkeypatch) -> list[str]:
    """Every version of a config that reaches the disk; a write that is not atomic fails the test."""
    from pathlib import Path

    from k3code import confio

    texts: list[str] = []
    atomic, plain = confio.atomic_write_text, Path.write_text

    def recorded(path, text, **kw):
        texts.append(text)
        atomic(path, text, **kw)

    def write_text(self, *args, **kwargs):
        assert self.name != "config.yaml", "a config written in place"
        return plain(self, *args, **kwargs)

    monkeypatch.setattr(confio, "atomic_write_text", recorded)
    monkeypatch.setattr(Path, "write_text", write_text)
    return texts


@pytest.mark.parametrize("entry", ["deny", {"*": "deny"}])
@pytest.mark.parametrize("through", ["set_rule", "persist_rules", "remove_rule"])
def test_no_version_on_disk_lacks_the_other_rule_of_an_entry(tmp_path, monkeypatch, request, entry, through):
    """The sibling deny was put back by a second write: until then, or for good after a crash, the server was open."""
    import yaml

    from k3code.permissions.rules import from_config
    from k3code.permissions.state import persist_rules

    perms = _perms(tmp_path, monkeypatch)
    path = project_config_path(tmp_path)
    path.parent.mkdir()
    path.write_text(yaml.safe_dump({"permissions": {"mcp__fs": entry}}))
    trust.record(tmp_path, trusted=True)
    perms.reload()
    written = request.getfixturevalue("written")
    if through == "set_rule":
        set_rule(perms, action="allow", tool="mcp__fs", pattern="*", scope="project")
    elif through == "persist_rules":
        persist_rules(path, [Rule(tool="mcp__fs", pattern="*", action="allow")])
    else:
        assert remove_rule(perms, "p1") is True
    assert len(written) == 1
    sibling = Rule(tool="mcp__fs__*", pattern="*", action="deny")
    assert sibling in from_config(yaml.safe_load(written[0])["permissions"])
    assert trust.decision(tmp_path) == trust.TRUSTED


@pytest.mark.parametrize("held", [{"mcp__fs__*": {"*": "deny"}}, {"mcp__fs__*": "deny"}, {"deny": ["mcp__fs"]}])
def test_an_ask_that_is_kept_never_replaces_a_deny(tmp_path, held):
    import yaml

    from k3code.permissions.state import persist_rules

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"permissions": {"mcp__fs": "ask", **held}}))
    persist_rules(path, [Rule(tool="mcp__fs", pattern="*", action="allow")])
    assert yaml.safe_load(path.read_text())["permissions"] == {"mcp__fs": {"*": "allow"}, **held}


@pytest.mark.parametrize("linked", ["file", "parent"])
def test_remove_rule_refuses_a_project_config_that_links_out(tmp_path, monkeypatch, linked):
    """`/permissions rm` of a project rule must not edit the user's own config, or any file outside the project."""
    from k3code.commands.permissions_cmd import _remove_from_config
    from k3code.confio import ConfigError

    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("K3CODE_HOME", str(home))
    target = home / "config.yaml"
    target.write_text("permissions:\n  bash: deny\n")
    path = project_config_path(project)
    if linked == "parent":
        path.parent.symlink_to(home)
    else:
        path.parent.mkdir()
        path.symlink_to(target)
    with pytest.raises(ConfigError, match="leaves the project"):
        _remove_from_config(path, Rule(tool="bash", pattern="*", action="deny"))
    assert {p.name: p.read_text() for p in home.iterdir()} == {"config.yaml": "permissions:\n  bash: deny\n"}


def test_remove_rule_waits_for_another_edit_and_keeps_it(tmp_path):
    import threading

    import yaml

    from k3code import confio
    from k3code.commands.permissions_cmd import _remove_from_config

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"permissions": {"bash": {"ls *": "allow"}}}))
    thread = threading.Thread(target=_remove_from_config, args=(path, Rule("bash", "ls *", "allow")))
    with confio.locked(path):
        thread.start()
        thread.join(0.3)
        assert thread.is_alive()  # it waits for the lock
        path.write_text(yaml.safe_dump({"permissions": {"bash": {"ls *": "allow", "rm *": "deny"}}}))
    thread.join(10)
    assert yaml.safe_load(path.read_text())["permissions"]["bash"] == {"rm *": "deny"}


def test_persist_rules_keeps_a_deny_for_a_rule_skipped_as_already_listed(tmp_path):
    import yaml

    from k3code.permissions.rules import from_config
    from k3code.permissions.state import persist_rules

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"permissions": {"allow": ["mcp__fs__*"], "mcp__fs": "deny"}}))
    persist_rules(path, [Rule("mcp__fs", "*", "allow"), Rule("mcp__fs__*", "*", "allow")])

    rules = from_config(yaml.safe_load(path.read_text())["permissions"], [])
    assert Rule("mcp__fs__*", "*", "deny") in rules  # the skipped rule wrote nothing: the deny must survive


def test_log_decision_trim_is_atomic_and_leaves_no_tmp(tmp_path, monkeypatch):
    """log_decision's trim writes a temp file then os.replace, so a crash mid-trim never truncates decisions.jsonl
    and no .tmp lingers: the log is written atomically and the temp file is gone afterwards."""
    from k3code.permissions.state import log_decision

    home = tmp_path / "home"
    home.mkdir(parents=True)
    path = home / "decisions.jsonl"
    # force the trim: write over the size cap, then log one more decision
    path.write_text("\n".join(f'{{"i":{i}}}' for i in range(50)) + "\n", encoding="utf-8")
    monkeypatch.setattr("k3code.permissions.state._DECISIONS_MAX_BYTES", 10)
    log_decision(session="s", tool="bash", pattern="ls", choice="allow", cwd=str(tmp_path), home=home)
    assert [p.name for p in home.iterdir()] == [path.name]  # the temp file was replaced, not left behind
    text = path.read_text(encoding="utf-8")
    assert '"i":49' in text  # the newest half survived the trim

    # the trim goes through a temp file then os.replace (atomic)
    replaced: list[tuple[str, str]] = []
    real_replace = os.replace

    def record_replace(src, dst):
        replaced.append((str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", record_replace)
    log_decision(session="s", tool="bash", pattern="ls", choice="allow", cwd=str(tmp_path), home=home)
    assert [(".tmp-" in src, dst) for src, dst in replaced] == [(True, str(path))]  # not a direct write


def test_log_audit_trim_is_atomic_and_keeps_the_mode(tmp_path, monkeypatch):
    """The audit log keeps its newest half and its 0600 mode through a trim, and a failed trim leaves it whole."""
    from k3code.permissions.state import log_audit

    path = tmp_path / "permission_audit.jsonl"
    rows = "\n".join(f'{{"i":{i}}}' for i in range(50)) + "\n"
    path.write_text(rows, encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setattr("k3code.permissions.state._DECISIONS_MAX_BYTES", 10)
    replaced: list[tuple[str, int]] = []
    real_replace = os.replace

    def record_replace(src, dst):
        replaced.append((str(src), os.stat(src).st_mode & 0o777))
        return real_replace(src, dst)

    def log() -> None:
        log_audit(
            session="s",
            tool="bash",
            mode="default",
            action="allow",
            source="rule",
            reason="",
            args={"command": "ls"},
            home=tmp_path,
        )

    monkeypatch.setattr(os, "replace", record_replace)
    log()
    assert [(".tmp-" in src, mode) for src, mode in replaced] == [(True, 0o600)]
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[:25] == rows.splitlines()[25:] and len(lines) == 26  # the newest half, then the new row
    assert [p.name for p in tmp_path.iterdir()] == [path.name]

    def boom_replace(src, dst):
        raise OSError("disk full")

    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(os, "replace", boom_replace)
    log()
    assert path.read_text(encoding="utf-8") == before
    assert [p.name for p in tmp_path.iterdir()] == [path.name]  # the failed trim removed its temp file


def test_persist_rules_fills_an_empty_permissions_key(tmp_path):
    import yaml

    from k3code.permissions.state import persist_rules

    path = tmp_path / "config.yaml"
    path.write_text("permission_mode: ask\npermissions:\n")
    persist_rules(path, [Rule(tool="bash", pattern="ls *", action="allow")])
    assert yaml.safe_load(path.read_text()) == {
        "permission_mode": "ask",
        "permissions": {"bash": {"ls *": "allow"}},
    }


def test_an_edit_of_an_empty_permissions_key_that_changes_nothing_writes_nothing(tmp_path):
    from k3code.permissions.state import edit_permissions

    path = tmp_path / "config.yaml"
    path.write_text("permissions:  # none yet\n")
    assert edit_permissions(path, lambda perms: bool(perms)) is False
    assert path.read_text() == "permissions:  # none yet\n"
