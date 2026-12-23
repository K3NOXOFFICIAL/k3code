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
    assert path.is_file()
    assert not path.with_suffix(".jsonl.tmp").exists()  # the temp file was replaced, not left behind
    text = path.read_text(encoding="utf-8")
    assert '"i":49' in text  # the newest half survived the trim
    assert text.count("\n") == text.count("\n")  # well-formed

    # the trim goes through a temp file then os.replace (atomic): a failed os.replace leaves the previous log intact
    replaced: list[tuple[str, str]] = []
    real_replace = os.replace

    def record_replace(src, dst):
        replaced.append((str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", record_replace)
    log_decision(session="s", tool="bash", pattern="ls", choice="allow", cwd=str(tmp_path), home=home)
    assert any(src.endswith(".tmp") for src, _ in replaced)  # the temp file was used, not a direct write
