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
