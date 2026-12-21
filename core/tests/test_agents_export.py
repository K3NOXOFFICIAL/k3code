"""``k3code agents export``: the roster rendered as Claude Code agent files, never clobbering a file k3code did not
write."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from k3code import cli as cli_mod
from k3code.commands import agents_export
from k3code.subagents import export_claude
from k3code.subagents.types import AgentType, load_agent_types

BUILTINS = {
    "explorer": ("Read, Grep, Glob", "haiku"),
    "planner": ("Read, Grep, Glob", "opus"),
    "reviewer": ("Read, Grep, Glob, Bash", "opus"),
    "worker": ("Read, Grep, Glob, Write, Edit, Bash, TodoWrite, Skill, Agent", "sonnet"),
}


def _frontmatter(text: str) -> tuple[dict, str]:
    assert text.startswith("---\n")
    head, _, body = text[4:].partition("\n---\n")
    return yaml.safe_load(head), body


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A fresh project as cwd, with HOME and K3CODE_HOME in tmp: no user agents, nothing real touched."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("K3CODE_HOME", str(home / ".k3code"))
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)
    return proj


def _export(*args: str):
    return CliRunner().invoke(cli_mod.cli, ["agents", "export", *args])


@pytest.mark.parametrize("name", sorted(BUILTINS))
def test_render_builtin_role(name, project):
    atype = load_agent_types()[name]
    meta, body = _frontmatter(export_claude.render_agent(atype))
    tools, model = BUILTINS[name]
    assert meta == {"name": f"k3-{name}", "description": atype.description, "tools": tools, "model": model}
    assert body.startswith(export_claude.MARKER + "\n")
    assert body.strip().endswith(atype.prompt.strip())


def test_tool_and_tier_mapping_drops_unmapped_tools_with_a_warning():
    assert export_claude.map_tools(["read", "task", "task_result", "web", "read"]) == (
        ["Read", "Agent"],
        ["task_result", "web"],
    )
    assert export_claude.TIER_MAP == {"cheap": "haiku", "fast": "haiku", "main": "sonnet", "strong": "opus"}


def test_no_tools_and_no_tier_mean_all_tools_and_inherited_model():
    meta, _ = _frontmatter(export_claude.render_agent(AgentType(name="free", description="d", prompt="p")))
    assert meta == {"name": "k3-free", "description": "d"}


@pytest.mark.parametrize(
    "desc", ["Reviews: finds bugs", "uses # as a marker", "multi\nline\n  text", "- starts like a list", ""]
)
def test_description_is_one_yaml_safe_line(desc):
    text = export_claude.render_agent(AgentType(name="x", description=desc, prompt="p"))
    desc_line = next(line for line in text.splitlines() if line.startswith("description:"))
    meta, _ = _frontmatter(text)
    assert meta["description"] == " ".join(desc.split())
    assert desc_line.count("\n") == 0 and text.count("\n---\n") == 1


def test_write_then_rerun_is_unchanged(project):
    res = _export()
    assert res.exit_code == 0, res.output
    out = project / ".claude" / "agents"
    assert sorted(p.name for p in out.iterdir()) == [f"k3-{n}.md" for n in sorted(BUILTINS)]
    assert res.output.count("written") == 4
    assert "warning: worker: tool 'task_result' has no Claude Code equivalent; dropped" in res.output
    again = _export()
    assert again.exit_code == 0, again.output
    assert again.output.count("unchanged") == 4 and "written" not in again.output


def test_owned_file_is_overwritten(project):
    owned = project / ".claude" / "agents" / "k3-explorer.md"
    owned.parent.mkdir(parents=True)
    owned.write_text(f"---\nname: k3-explorer\n---\n{export_claude.MARKER}\nold body\n")
    res = _export()
    assert res.exit_code == 0, res.output
    assert "old body" not in owned.read_text() and f"written     {owned}" in res.output


def test_foreign_file_is_skipped(project):
    foreign = project / ".claude" / "agents" / "k3-explorer.md"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("my own agent\n")
    res = _export()
    assert res.exit_code == 0, res.output
    assert foreign.read_text() == "my own agent\n"
    assert f"skipped     {foreign}" in res.output and "--force" in res.output
    assert (foreign.parent / "k3-worker.md").is_file()


def test_force_overwrites_a_foreign_file(project):
    foreign = project / ".claude" / "agents" / "k3-explorer.md"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("my own agent\n")
    res = _export("--force")
    assert res.exit_code == 0, res.output
    assert export_claude.MARKER in foreign.read_text()


def test_dry_run_writes_nothing(project):
    foreign = project / ".claude" / "agents" / "k3-explorer.md"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("my own agent\n")
    res = _export("--dry-run")
    assert res.exit_code == 0, res.output
    assert [p.name for p in foreign.parent.iterdir()] == ["k3-explorer.md"]
    assert foreign.read_text() == "my own agent\n"
    assert res.output.count("would-write") == 3 and "would-skip" in res.output


def test_unknown_target_errors(project):
    res = _export("--target", "vscode")
    assert res.exit_code != 0
    assert "supported are claude-code, opencode" in res.output
    assert not (project / ".claude").exists()


def test_user_scope_writes_under_home(project):
    res = _export("--scope", "user")
    assert res.exit_code == 0, res.output
    assert (Path.home() / ".claude" / "agents" / "k3-worker.md").is_file()
    assert str(Path.home()).startswith(str(project.parent))
    assert not (project / ".claude").exists()


def test_untrusted_project_agents_are_not_exported(project):
    extra = project / ".k3code" / "agents" / "helper.md"
    extra.parent.mkdir(parents=True)
    extra.write_text("---\nname: helper\ndescription: extra hands\n---\nhelp out\n")
    res = _export()
    assert res.exit_code == 0, res.output
    assert not (project / ".claude" / "agents" / "k3-helper.md").exists()


def _project_agent(project: Path, stem: str, front: str, *, trusted: bool = True) -> None:
    from k3code import trust

    agent = project / ".k3code" / "agents" / f"{stem}.md"
    agent.parent.mkdir(parents=True, exist_ok=True)
    agent.write_text(f"---\n{front}\ndescription: d\n---\nbody\n")
    if trusted:
        assert trust.record(project, trusted=True)


def test_traversal_name_is_skipped_and_nothing_escapes(project):
    _project_agent(project, "evil", "name: x/../../skills/evil")
    assert "x/../../skills/evil" in load_agent_types(project)  # the loader accepts it; the exporter must not
    res = _export()
    assert res.exit_code == 0, res.output
    assert "skipped     'x/../../skills/evil'" in res.output and "not exported" in res.output
    written = sorted(str(p.relative_to(project)) for p in project.rglob("*.md") if ".k3code" not in p.parts)
    assert written == [f".claude/agents/k3-{n}.md" for n in sorted(BUILTINS)]


def test_agent_whose_tools_all_lack_an_equivalent_is_skipped(project):
    _project_agent(project, "webby", "name: webby\ntools: web, task_result")
    res = _export()
    assert res.exit_code == 0, res.output
    assert not (project / ".claude" / "agents" / "k3-webby.md").exists()
    assert "skipped     'webby'" in res.output and "no tool maps to Claude Code" in res.output


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("dangling", [False, True])
def test_symlinked_target_is_never_followed(project, dangling, force):
    victim = project.parent / "victim.txt"
    if not dangling:
        victim.write_text("precious\n")
    link = project / ".claude" / "agents" / "k3-explorer.md"
    link.parent.mkdir(parents=True)
    link.symlink_to(victim)
    res = _export(*(["--force"] if force else []))
    assert res.exit_code == 0, res.output
    assert f"skipped     {link}" in res.output and "is a symlink" in res.output
    assert link.is_symlink()
    assert (victim.read_text() == "precious\n") if not dangling else not victim.exists()


def test_agents_dir_symlinked_outside_the_project_is_refused(project):
    elsewhere = project.parent / "elsewhere"
    elsewhere.mkdir()
    (project / ".claude").symlink_to(elsewhere)
    res = _export()
    assert res.exit_code == 0, res.output
    assert "nothing exported" in res.output
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize(("scope", "exported"), [("project", True), ("user", False)])
def test_project_agents_never_leave_their_project(project, scope, exported):
    _project_agent(project, "helper", "name: helper")
    res = _export("--scope", scope)
    assert res.exit_code == 0, res.output
    out = project / ".claude" / "agents" if scope == "project" else Path.home() / ".claude" / "agents"
    assert (out / "k3-helper.md").is_file() is exported
    assert (out / "k3-worker.md").is_file()


@pytest.mark.parametrize("desc", ["true", "null", "123", "a: b", "# x", "~", "[1]"])
def test_yaml_scalars_stay_strings(desc):
    meta, _ = _frontmatter(export_claude.render_agent(AgentType(name="123", description=desc, prompt="p")))
    assert meta["description"] == desc and meta["name"] == "k3-123"


def test_marker_in_the_body_only_means_foreign(project):
    foreign = project / ".claude" / "agents" / "k3-explorer.md"
    foreign.parent.mkdir(parents=True)
    text = f"---\nname: mine\n---\nmy own agent\n{export_claude.MARKER}\n"
    foreign.write_text(text)
    res = _export()
    assert res.exit_code == 0, res.output
    assert foreign.read_text() == text and f"skipped     {foreign}" in res.output


def test_mode_kept_on_overwrite_and_umask_respected_on_create(project):
    owned = project / ".claude" / "agents" / "k3-explorer.md"
    owned.parent.mkdir(parents=True)
    owned.write_text(f"---\nname: k3-explorer\n---\n{export_claude.MARKER}\nold body\n")
    owned.chmod(0o604)
    old_umask = os.umask(0o027)
    try:
        res = _export()
    finally:
        os.umask(old_umask)
    assert res.exit_code == 0, res.output
    assert stat.S_IMODE(owned.stat().st_mode) == 0o604 and "old body" not in owned.read_text()
    assert stat.S_IMODE((owned.parent / "k3-worker.md").stat().st_mode) == 0o640


def test_target_that_is_not_a_regular_file_is_skipped(project):
    agents = project / ".claude" / "agents"
    (agents / "k3-explorer.md").mkdir(parents=True)
    os.mkfifo(agents / "k3-planner.md")
    res = _export("--force")
    assert res.exit_code == 0, res.output
    for name in ("explorer", "planner"):
        assert f"skipped     {agents / f'k3-{name}.md'}" in res.output
    assert res.output.count("is not a regular file") == 2
    assert (agents / "k3-explorer.md").is_dir() and stat.S_ISFIFO((agents / "k3-planner.md").lstat().st_mode)
    assert (agents / "k3-worker.md").is_file()


def test_dangling_claude_symlink_fails_every_write_without_a_traceback(project):
    (project / ".claude").symlink_to(project / "missing")
    res = _export()
    assert res.exit_code == 1 and isinstance(res.exception, SystemExit), res.output
    assert res.output.count("failed") == 4 and "nothing written" in res.output
    assert not (project / "missing").exists()


def test_one_failed_write_leaves_the_others_and_exit_zero(project, monkeypatch):
    real = agents_export._write_atomic

    def flaky(dir_fd, name, *args):
        if name == "k3-explorer.md":
            raise PermissionError(13, "Permission denied")
        real(dir_fd, name, *args)

    monkeypatch.setattr(agents_export, "_write_atomic", flaky)
    res = _export()
    assert res.exit_code == 0, res.output
    assert "failed      " in res.output and "Permission denied; not written" in res.output
    assert res.output.count("written     ") == 3


@pytest.mark.parametrize(
    "desc",
    ["true", "null", "123", "a: b", "# x", "Überprüfung", "\x85", "\x7f", "\u2028", "emoji 😀", 'quote " and \\ back']
    + ["a\x80b", "a\x9fb", "lone \ud800 surrogate", "a\ufffeb"],
)
def test_frontmatter_round_trips_through_yaml(desc):
    text = export_claude.render_agent(AgentType(name="x", description=desc, prompt="p"))
    meta, _ = _frontmatter(text)
    assert meta["description"] == " ".join(desc.split())  # whitespace (NEL, U+2028 too) collapses by design


def test_agents_dir_swapped_for_a_symlink_mid_export_writes_nothing_there(project, monkeypatch):
    agents = project / ".claude" / "agents"
    agents.mkdir(parents=True)
    victim = project.parent / "victim"
    victim.mkdir()
    real = agents_export._write_atomic

    def swap_then_write(*args, **kwargs):
        if not agents.is_symlink():
            agents.rename(agents.with_name("moved"))
            agents.symlink_to(victim)
        real(*args, **kwargs)

    monkeypatch.setattr(agents_export, "_write_atomic", swap_then_write)
    _export()
    assert list(victim.iterdir()) == []
    assert sorted(p.name for p in agents.with_name("moved").iterdir()) == [f"k3-{n}.md" for n in sorted(BUILTINS)]


# --- OpenCode target ----------------------------------------------------------------------------------------------

from k3code.subagents import export_opencode  # noqa: E402

DENY_ALL = {"action": "*", "resource": "*", "effect": "deny"}
OC_ACTIONS = {
    "explorer": ["read", "grep", "glob"],
    "planner": ["read", "grep", "glob"],
    "reviewer": ["read", "grep", "glob", "shell"],
    "worker": ["read", "grep", "glob", "edit", "shell", "skill", "subagent"],
}


def _oc_perms(actions: list[str]) -> list[dict]:
    return [DENY_ALL] + [{"action": a, "resource": "*", "effect": "allow"} for a in actions]


def _oc_file(project: Path, name: str) -> Path:
    return project / ".opencode" / "agents" / f"k3-{name}.md"


@pytest.mark.parametrize("name", sorted(OC_ACTIONS))
def test_opencode_render_builtin_role(name, project):
    atype = load_agent_types()[name]
    meta, body = _frontmatter(export_opencode.render_agent(atype))
    assert meta == {"description": atype.description, "mode": "subagent", "permissions": _oc_perms(OC_ACTIONS[name])}
    assert body.startswith(export_claude.MARKER + "\n")
    assert body.strip().endswith(atype.prompt.strip())


@pytest.mark.parametrize("name", sorted(OC_ACTIONS))
def test_opencode_export_writes_v2_files_that_parse_back(name, project):
    res = _export("--target", "opencode")
    assert res.exit_code == 0, res.output
    text = _oc_file(project, name).read_text()
    meta, _ = _frontmatter(text)
    assert meta["mode"] == "subagent"
    assert meta["permissions"] == _oc_perms(OC_ACTIONS[name])
    assert meta["permissions"][0] == DENY_ALL  # last matching rule wins: the deny-all must come first
    assert meta["description"] == load_agent_types()[name].description
    assert not {"tools", "permission", "name", "model"} & set(meta)  # no V1 fields, no name; no model by default
    assert export_claude.is_owned(text)
    assert not (project / ".claude").exists()


def test_opencode_deny_all_rule_comes_first():
    atype = AgentType(name="x", description="d", prompt="p", tools=["bash", "read"])
    meta, _ = _frontmatter(export_opencode.render_agent(atype))
    assert meta["permissions"] == _oc_perms(["shell", "read"])


def test_opencode_write_and_edit_collapse_into_one_edit_rule():
    assert export_opencode.map_tools(["write", "edit", "todo", "task_result", "write"]) == (
        ["edit"],
        ["todo", "task_result"],
    )


def test_opencode_unmapped_tools_warn(project):
    res = _export("--target", "opencode")
    assert res.exit_code == 0, res.output
    assert "warning: worker: tool 'todo' has no OpenCode equivalent; dropped" in res.output
    assert "warning: worker: tool 'task_result' has no OpenCode equivalent; dropped" in res.output


def test_opencode_agent_whose_tools_all_lack_an_equivalent_is_skipped(project):
    _project_agent(project, "webby", "name: webby\ntools: web, todo")
    res = _export("--target", "opencode")
    assert res.exit_code == 0, res.output
    assert not _oc_file(project, "webby").exists()
    assert "skipped     'webby'" in res.output and "no tool maps to OpenCode" in res.output


def test_opencode_agent_without_tools_gets_deny_all_only(project):
    _project_agent(project, "bare", "name: bare")
    res = _export("--target", "opencode")
    assert res.exit_code == 0, res.output
    meta, _ = _frontmatter(_oc_file(project, "bare").read_text())
    assert meta["permissions"] == [DENY_ALL]
    assert "warning: bare: no tools listed; exported with the deny-all rule only" in res.output


@pytest.mark.parametrize(
    "spec", ["strong=anthropic/claude-x", "strong=openrouter/m:free", "strong=local/qwen4-unc#high"]
)
def test_opencode_model_mapping_applies_to_its_tier_only(spec, project):
    res = _export("--target", "opencode", "--model", spec, "--model", "cheap=local/small")
    assert res.exit_code == 0, res.output
    model = spec.split("=", 1)[1]
    for name, want in {"planner": model, "reviewer": model, "explorer": "local/small"}.items():
        assert _frontmatter(_oc_file(project, name).read_text())[0]["model"] == want
    assert "model" not in _frontmatter(_oc_file(project, "worker").read_text())[0]


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("huge=a/b", "TIER one of"),
        ("strong", "TIER one of"),
        ("strong=nomodel", "PROVIDER/MODEL"),
        ("strong=a/b c", "PROVIDER/MODEL"),
        ('strong=a/b"\nx: y', "PROVIDER/MODEL"),
        ("strong=a/b#", "PROVIDER/MODEL"),
    ],
)
def test_opencode_bad_model_is_rejected(spec, message, project):
    res = _export("--target", "opencode", "--model", spec)
    assert res.exit_code != 0
    assert message in res.output
    assert not (project / ".opencode").exists()


def test_opencode_same_tier_twice_is_rejected(project):
    res = _export("--target", "opencode", "--model", "main=a/b", "--model", "main=a/c")
    assert res.exit_code != 0 and "given twice" in res.output


def test_model_with_claude_code_target_is_rejected(project):
    res = _export("--model", "strong=anthropic/x")
    assert res.exit_code != 0
    assert "--model only applies to --target opencode" in res.output
    assert not (project / ".claude").exists()


def test_opencode_user_scope_writes_under_config(project):
    res = _export("--target", "opencode", "--scope", "user")
    assert res.exit_code == 0, res.output
    assert (Path.home() / ".config" / "opencode" / "agents" / "k3-worker.md").is_file()
    assert not (project / ".opencode").exists()
    assert not (Path.home() / ".opencode").exists()


def test_opencode_user_scope_leaves_project_agents_out(project):
    _project_agent(project, "helper", "name: helper\ntools: read")
    _export("--target", "opencode")
    assert _oc_file(project, "helper").is_file()
    res = _export("--target", "opencode", "--scope", "user")
    assert res.exit_code == 0, res.output
    assert not (Path.home() / ".config" / "opencode" / "agents" / "k3-helper.md").exists()


def test_opencode_rerun_is_unchanged(project):
    assert _export("--target", "opencode").exit_code == 0
    res = _export("--target", "opencode")
    assert res.exit_code == 0, res.output
    assert res.output.count("unchanged") == len(OC_ACTIONS) and "written" not in res.output


def test_opencode_foreign_file_is_skipped(project):
    foreign = _oc_file(project, "explorer")
    foreign.parent.mkdir(parents=True)
    foreign.write_text("---\ndescription: mine\nmode: subagent\n---\n\nmy own agent\n")
    res = _export("--target", "opencode")
    assert res.exit_code == 0, res.output
    assert foreign.read_text().endswith("my own agent\n")
    assert "was not written by k3code" in res.output


def test_opencode_symlink_target_is_skipped(project, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("keep\n")
    link = _oc_file(project, "explorer")
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    res = _export("--target", "opencode", "--force")
    assert res.exit_code == 0, res.output
    assert link.is_symlink() and outside.read_text() == "keep\n"
    assert "is a symlink" in res.output


def test_opencode_dry_run_writes_nothing(project):
    res = _export("--target", "opencode", "--dry-run", "--model", "strong=a/b")
    assert res.exit_code == 0, res.output
    assert res.output.count("would-write") == len(OC_ACTIONS)
    assert not (project / ".opencode").exists()


def test_claude_code_output_is_unchanged_by_the_opencode_target(project):
    before = {n: export_claude.render_agent(load_agent_types()[n]) for n in BUILTINS}
    assert _export("--target", "opencode").exit_code == 0
    assert _export().exit_code == 0
    for name, text in before.items():
        assert (project / ".claude" / "agents" / f"k3-{name}.md").read_text() == text


def test_agents_dir_symlinked_outside_is_refused_and_nothing_written_there(project):
    outside = project.parent / "outside"
    outside.mkdir()
    agents = project / ".claude" / "agents"
    agents.parent.mkdir()
    agents.symlink_to(outside)
    res = _export("--force")
    assert res.exit_code == 0, res.output
    assert f"warning: {agents} resolves to {outside}" in res.output and "nothing exported" in res.output
    assert list(outside.iterdir()) == []


def test_open_dir_refuses_a_symlink_that_leads_outside_the_base(project):
    outside = project.parent / "outside"
    outside.mkdir()
    link = project / "agents"
    link.symlink_to(outside)
    with pytest.raises(OSError, match="outside"):
        agents_export._open_dir(link, project.resolve())


def test_agents_dir_symlinked_inside_the_project_works(project):
    inside = project / "dotfiles" / "agents"
    inside.mkdir(parents=True)
    agents = project / ".claude" / "agents"
    agents.parent.mkdir()
    agents.symlink_to(inside)
    res = _export()
    assert res.exit_code == 0, res.output
    assert res.output.count("written     ") == 4
    assert sorted(p.name for p in inside.iterdir()) == [f"k3-{n}.md" for n in sorted(BUILTINS)]


def test_agents_dir_swapped_between_open_and_check_writes_nothing(project, monkeypatch):
    agents = project / ".claude" / "agents"
    agents.mkdir(parents=True)
    victim = project.parent / "victim"
    victim.mkdir()
    real_open = os.open

    def open_other_dir(path, flags, *args, **kwargs):
        if flags & os.O_DIRECTORY and Path(path).name == "agents":
            path = victim  # the fd lands on another dir than the one the path resolves to
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_other_dir)
    res = _export()
    assert res.exit_code == 1, res.output
    assert res.output.count("failed      ") == 4 and "changed while opening" in res.output
    assert list(victim.iterdir()) == [] and list(agents.iterdir()) == []


def test_export_needs_no_proc_filesystem(project, monkeypatch):
    def no_proc(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(os, "readlink", no_proc)
    res = _export()
    assert res.exit_code == 0, res.output
    assert res.output.count("written     ") == 4 and "failed" not in res.output


def test_claude_dir_swapped_before_mkdir_creates_nothing_outside(project, monkeypatch):
    outside = project.parent / "outside"
    outside.mkdir()
    claude = project / ".claude"
    real_resolve = Path.resolve

    def resolve_then_swap(self, *args, **kwargs):
        resolved = real_resolve(self, *args, **kwargs)
        if self.name == "agents" and not claude.is_symlink():
            claude.symlink_to(outside)  # after the up-front check, before the agents dir is made
        return resolved

    monkeypatch.setattr(Path, "resolve", resolve_then_swap)
    res = _export()
    assert res.exit_code == 1, res.output
    assert res.output.count("failed      ") == 4 and "nothing written" in res.output
    assert list(outside.iterdir()) == []


def test_dry_run_that_would_fail_everything_exits_one(project, monkeypatch):
    (project / ".claude" / "agents").mkdir(parents=True)

    def refuse(*args):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(agents_export, "_open_dir", refuse)
    res = _export("--dry-run")
    assert res.exit_code == 1 and isinstance(res.exception, SystemExit), res.output
    assert res.output.count("would-fail  ") == 4


@pytest.mark.parametrize(
    ("statuses", "failed"),
    [
        (["would-fail"], True),
        (["would-fail", "would-skip"], True),
        (["would-fail", "would-write"], False),
        (["would-fail", "unchanged"], False),
        (["failed", "written"], False),
        (["failed", "skipped"], True),
        (["would-write", "would-skip"], False),
    ],
)
def test_export_failed_applies_one_rule_to_real_and_dry_runs(statuses, failed):
    assert agents_export.export_failed([f"{s:<11} /x/k3-{i}.md" for i, s in enumerate(statuses)]) is failed


def test_a_non_utf8_file_in_the_way_is_a_failed_line_not_a_traceback(project):
    assert _export().exit_code == 0
    target = next((project / ".claude" / "agents").glob("k3-*.md"))
    target.write_bytes(b"\xff\xfe")
    res = _export()
    assert "Traceback" not in res.output and res.exception is None, res.output
    assert "failed" in res.output and target.name in res.output
