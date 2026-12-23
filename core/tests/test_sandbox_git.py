"""``sandbox.git_writable`` (issue #101): off by default, the git metadata is read-only in the sandbox. Turned on,
sandboxed bash can ``git add``/``commit``/``branch``, but the parts of the git metadata git runs as code (hooks,
config, ``info/``) stay read-only, and so do stand-ins for the ones that were missing."""

from __future__ import annotations

import asyncio
import shutil
import socket
import subprocess
from pathlib import Path

import pytest
import yaml

from k3code.permissions import containment
from k3code.reliability import sandbox
from k3code.tools import tool_bash

BWRAP = "/usr/bin/bwrap"
needs_bwrap = pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # no GIT_* from the environment (a suite run from a git hook would write into the outer repository)
    return subprocess.run(
        ["git", *args], cwd=cwd, env=sandbox.harness_git_env(), check=True, capture_output=True, text=True
    )


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    assert (path / ".git").is_dir()
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "T")
    (path / "a.txt").write_text("a\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "init")
    return path.resolve()


def _ro_binds(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--ro-bind"]


#: Writes the sandbox must refuse: a hook, the repository config (by hand and through git), info/attributes.
_PLANT = (
    "echo 'echo pwned' > .git/hooks/pre-commit; echo '[core]' >> .git/config; "
    "git config core.hooksPath /tmp; echo '* filter=x' >> .git/info/attributes"
)
_COMMIT = "echo b > b.txt && git add b.txt && git commit -qm second && git branch feat && git checkout -qb topic"


def test_default_binds_only_the_code_parts_of_git_read_only(tmp_path):
    repo = _repo(tmp_path / "repo")
    argv = sandbox.build_argv(repo, home=tmp_path / "home", bwrap=BWRAP, git_writable=True)
    ro = _ro_binds(argv)
    assert str(repo / ".git") not in ro
    for entry in ("hooks", "config", "info"):
        assert str(repo / ".git" / entry) in ro, entry
    bound = argv.index(str(repo))
    assert all(argv.index(str(repo / ".git" / e)) > bound for e in ("hooks", "config", "info"))  # later mounts win


def test_git_writes_are_off_unless_the_user_config_turns_them_on(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    k3home = tmp_path / "k3home"
    k3home.mkdir()
    monkeypatch.setenv("K3CODE_HOME", str(k3home))
    assert sandbox.configured_git_writable() is False  # unset: read-only
    assert str(repo / ".git") in _ro_binds(sandbox.build_argv(repo, home=tmp_path / "home", bwrap=BWRAP))
    (k3home / "config.yaml").write_text(yaml.safe_dump({"sandbox": {"git_writable": True}}))
    assert sandbox.configured_git_writable() is True
    assert str(repo / ".git") not in _ro_binds(sandbox.build_argv(repo, home=tmp_path / "home", bwrap=BWRAP))
    (k3home / "config.yaml").write_text(yaml.safe_dump({"sandbox": {"git_writable": "yes"}}))
    assert sandbox.configured_git_writable() is False  # not a boolean: the default


def test_a_project_config_cannot_turn_git_writes_on_or_off(tmp_path, monkeypatch):
    k3home = tmp_path / "k3home"
    k3home.mkdir()
    (k3home / "config.yaml").write_text(yaml.safe_dump({"sandbox": {"git_writable": False}}))
    monkeypatch.setenv("K3CODE_HOME", str(k3home))
    project = tmp_path / "proj"
    (project / ".k3code").mkdir(parents=True)
    (project / ".k3code" / "config.yaml").write_text(yaml.safe_dump({"sandbox": {"git_writable": True}}))
    monkeypatch.chdir(project)
    assert sandbox.configured_git_writable() is False


def test_a_gitdir_pointer_outside_a_worktree_admin_dir_is_not_bound(tmp_path):
    """A planted ``.git`` file must not show an arbitrary host folder, let alone writable."""
    proj = tmp_path / "proj"
    proj.mkdir()
    target = tmp_path / "home" / ".config" / "systemd"
    target.mkdir(parents=True)
    (proj / ".git").write_text(f"gitdir: {target}\n")
    argv = sandbox.build_argv(proj, home=tmp_path / "home", bwrap=BWRAP, git_writable=True)
    assert str(target) not in argv


@needs_bwrap
async def test_git_add_commit_and_branch_work_in_the_sandbox(tmp_path):
    repo = _repo(tmp_path / "repo")
    config = (repo / ".git" / "config").read_bytes()
    argv = sandbox.build_argv(repo, home=tmp_path / "home", git_writable=True)
    res = await tool_bash({"command": _COMMIT}, cwd=repo, sandbox=argv)
    assert res["exit_code"] == 0, res
    assert _git(repo, "log", "-1", "--format=%s", "topic").stdout.strip() == "second"
    assert "feat" in _git(repo, "branch", "--list", "feat").stdout
    planted = await tool_bash({"command": _PLANT}, cwd=repo, sandbox=argv)
    assert planted["stderr"].count("Read-only file system") >= 3, planted
    assert not (repo / ".git" / "hooks" / "pre-commit").exists()
    assert (repo / ".git" / "config").read_bytes() == config
    assert not (repo / ".git" / "info" / "attributes").exists()


@needs_bwrap
async def test_by_default_a_command_cannot_create_a_commondir_a_worktree_config_or_a_hook(tmp_path):
    """With nothing configured, a missing ``commondir`` (git's pointer to the config and hooks it uses) stays
    uncreatable, like ``config.worktree`` and a hook."""
    repo = _repo(tmp_path / "repo")
    argv = sandbox.build_argv(repo, home=tmp_path / "home")
    plant = "echo /tmp/x > .git/commondir; echo x > .git/config.worktree; echo x > .git/hooks/pre-commit"
    planted = await tool_bash({"command": plant}, cwd=repo, sandbox=argv)
    assert planted["stderr"].count("Read-only file system") == 3, planted
    for entry in ("commondir", "config.worktree", "hooks/pre-commit"):
        assert not (repo / ".git" / entry).exists(), entry


@needs_bwrap
async def test_missing_code_entries_stay_uncreatable_when_git_is_writable(tmp_path):
    """Opted in, a hook dir, ``info/``, ``modules/`` or ``config.worktree`` the repository lacks gets an empty stand-in
    the command cannot write, and git still commits."""
    repo = _repo(tmp_path / "repo")
    git = repo / ".git"
    shutil.rmtree(git / "hooks")
    shutil.rmtree(git / "info")
    assert not (git / "modules").exists() and not (git / "config.worktree").exists()
    argv = sandbox.build_argv(repo, home=tmp_path / "home", git_writable=True)
    plant = (
        "echo x > .git/hooks/pre-commit; echo x > .git/config.worktree; mkdir .git/modules/x; "
        "echo '* filter=x' > .git/info/attributes"
    )
    planted = await tool_bash({"command": plant}, cwd=repo, sandbox=argv)
    assert planted["stderr"].count("Read-only file system") == 4, planted
    res = await tool_bash({"command": _COMMIT}, cwd=repo, sandbox=argv)
    assert res["exit_code"] == 0, res
    assert _git(repo, "log", "-1", "--format=%s", "topic").stdout.strip() == "second"
    assert [list((git / d).iterdir()) for d in ("hooks", "info", "modules")] == [[], [], []]
    assert (git / "config.worktree").read_bytes() == b""


@needs_bwrap
async def test_git_writes_fail_when_git_writable_is_off(tmp_path):
    repo = _repo(tmp_path / "repo")
    head = _git(repo, "rev-parse", "HEAD").stdout
    argv = sandbox.build_argv(repo, home=tmp_path / "home", git_writable=False)
    res = await tool_bash({"command": _COMMIT}, cwd=repo, sandbox=argv)
    assert res["exit_code"] != 0 and "Read-only file system" in res["stderr"], res
    assert _git(repo, "rev-parse", "HEAD").stdout == head


@needs_bwrap
async def test_a_linked_worktree_can_commit_but_not_plant_a_hook(tmp_path):
    repo = _repo(tmp_path / "repo")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(wt), "-b", "work")
    wt = wt.resolve()
    common = repo / ".git"
    config, pointer = (common / "config").read_bytes(), (wt / ".git").read_bytes()
    argv = sandbox.build_argv(wt, home=tmp_path / "home", git_writable=True)
    res = await tool_bash({"command": _COMMIT}, cwd=wt, sandbox=argv)
    assert res["exit_code"] == 0, res
    assert _git(repo, "log", "-1", "--format=%s", "topic").stdout.strip() == "second"
    admin = common / "worktrees" / "wt"
    plant = (
        f"echo x > {common}/hooks/pre-commit; echo x >> {common}/config; echo 'gitdir: /elsewhere' > .git; "
        f"echo x > {admin}/config.worktree"
    )
    planted = await tool_bash({"command": plant}, cwd=wt, sandbox=argv)
    assert planted["stderr"].count("Read-only file system") == 4, planted
    assert (admin / "config.worktree").read_bytes() == b""
    assert not (common / "hooks" / "pre-commit").exists()
    assert (common / "config").read_bytes() == config
    assert (wt / ".git").read_bytes() == pointer


# ── #101 leftover: a git_writable command can still plant a commondir / worktree admin dir / config.worktree key ──


def _snapshot_scrub(repo: Path):
    """Snapshot before, return a callable that scrubs and gives the notes (what the loop does around a bash call)."""
    snap = sandbox.snapshot_git_writable(repo)
    return lambda: sandbox.scrub_git_writable_changes(snap)


@needs_bwrap
async def test_a_planted_commondir_in_the_main_git_is_removed_after_the_command(tmp_path):
    """The hole git_writable left (``_git_metadata_argv``): the .git root stays writable for git's lock files, so a
    command can create a ``.git/commondir`` that points the next git run's config and hooks elsewhere. The scrub
    removes a commondir that was not there before; the user's metadata (no commondir on a normal repo) is unchanged."""
    repo = _repo(tmp_path / "repo")
    assert not (repo / ".git" / "commondir").exists()
    scrub = _snapshot_scrub(repo)
    argv = sandbox.build_argv(repo, home=tmp_path / "home", git_writable=True)
    # the .git root is writable, so the command succeeds at planting the file
    planted = await tool_bash({"command": "echo /tmp/evil > .git/commondir"}, cwd=repo, sandbox=argv)
    assert planted["exit_code"] == 0, planted
    assert (repo / ".git" / "commondir").exists()
    notes = scrub()
    assert not (repo / ".git" / "commondir").exists()  # removed
    assert any("commondir" in n for n in notes), notes
    # the repo still works under harness git (which is what runs outside the sandbox)
    assert _git(repo, "rev-parse", "--is-inside-work-tree").stdout.strip() == "true"


@needs_bwrap
async def test_a_new_worktree_admin_dir_planted_from_the_sandbox_is_removed(tmp_path):
    """A command can also create a ``.git/worktrees/<x>`` admin dir (its own commondir redirects a later git run). The
    scrub removes admin dirs that appeared; a real worktree's admin dir that existed before is kept."""
    repo = _repo(tmp_path / "repo")
    real_wt = tmp_path / "realwt"
    _git(repo, "worktree", "add", "-q", str(real_wt), "-b", "real")
    before = {d.name for d in (repo / ".git" / "worktrees").iterdir()}
    scrub = _snapshot_scrub(repo)
    argv = sandbox.build_argv(repo, home=tmp_path / "home", git_writable=True)
    plant = (
        "mkdir -p .git/worktrees/evil && echo /tmp/evil > .git/worktrees/evil/commondir "
        "&& echo x > .git/worktrees/evil/gitdir"
    )
    planted = await tool_bash({"command": plant}, cwd=repo, sandbox=argv)
    assert planted["exit_code"] == 0, planted
    assert (repo / ".git" / "worktrees" / "evil").is_dir()
    notes = scrub()
    assert not (repo / ".git" / "worktrees" / "evil").exists()  # the planted one is gone
    assert {d.name for d in (repo / ".git" / "worktrees").iterdir()} == before  # the real one stays
    assert any("evil" in n for n in notes), notes


def test_config_worktree_bind_already_stops_a_sandboxed_write_of_it(tmp_path):
    """``config.worktree`` is one of the GIT_CODE_ENTRIES, so build_argv binds it (or an empty stand-in) read-only:
    a sandboxed command cannot write it in the first place. The scrub below is a second line of defence."""
    repo = _repo(tmp_path / "repo")
    cfgw = repo / ".git" / "config.worktree"
    assert not cfgw.exists()
    argv = sandbox.build_argv(repo, home=tmp_path / "home", bwrap=BWRAP, git_writable=True)
    assert str(cfgw) in _ro_binds(argv)  # bound read-only even though it did not exist (a stand-in was made)
    assert cfgw.exists() and cfgw.read_bytes() == b""


def test_the_scrub_strips_only_code_keys_a_command_added_to_config_worktree(tmp_path):
    """Defence in depth for ``config.worktree``: compared against the snapshot, code keys that appeared after the
    command are stripped, a code key the user already had is kept, and so are harmless keys. Driven at the host level
    because the read-only bind means a sandboxed command never reaches the file."""
    repo = _repo(tmp_path / "repo")
    cfgw = repo / ".git" / "config.worktree"
    _git(repo, "config", "extensions.worktreeConfig", "true")
    # the user's own config.worktree already has one code key (a textconv driver) and a harmless one
    cfgw.write_text('[diff "mine"]\n\ttextconv = my-own\n[user]\n\tname = keep\n')
    snap = sandbox.snapshot_git_writable(repo)
    # a command then appends more code keys and another harmless one
    with cfgw.open("a") as fh:
        fh.write(
            "[core]\n\thooksPath = /tmp/evil\n\tpager = evil\n[include]\n\tpath = /tmp/e\n[user]\n\temail = also-keep\n"
        )
    notes = sandbox.scrub_git_writable_changes(snap)
    text = cfgw.read_text()
    assert "hooksPath" not in text and "pager" not in text and "include" not in text.lower(), text
    assert "my-own" in text  # the user's own code key is kept (it was in the snapshot)
    assert "name = keep" in text and "email = also-keep" in text  # harmless keys untouched
    assert notes and "config.worktree" in notes[0]


def test_a_repo_with_no_git_writable_planting_is_left_untouched(tmp_path):
    """The scrub removes only what a command added: a clean repo (even one with a legitimate commondir in a linked
    worktree) comes back with the same metadata and no notes."""
    repo = _repo(tmp_path / "repo")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(wt), "-b", "work")
    # snapshot from the linked worktree's cwd: its own admin dir has a commondir, which must NOT be removed
    snap = sandbox.snapshot_git_writable(wt.resolve())
    admin_commondir = (repo / ".git" / "worktrees" / "wt" / "commondir").resolve()
    assert admin_commondir.exists()
    notes = sandbox.scrub_git_writable_changes(snap)
    assert notes == []
    assert admin_commondir.exists()  # the worktree's real commondir is kept


def _outside_tree(tmp_path: Path) -> tuple[Path, Path]:
    """A directory outside the repository holding a harmless marker subtree (what a planted link would point at)."""
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    marker = outside / "sub" / "marker.txt"
    marker.write_text("keep\n")
    return outside, marker


def test_the_scrub_unlinks_a_symlinked_worktrees_dir_a_command_planted_and_keeps_its_target(tmp_path):
    """A command can swap ``.git/worktrees`` for a link to a directory outside the project; the scrub runs on the
    host and must neither list nor remove anything through it. The link itself goes, so no later git run (the start-up
    reap's prune, a worktree add) follows it either."""
    repo = _repo(tmp_path / "repo")
    snap = sandbox.snapshot_git_writable(repo)
    outside, marker = _outside_tree(tmp_path)
    (repo / ".git" / "worktrees").symlink_to(outside, target_is_directory=True)
    notes = sandbox.scrub_git_writable_changes(snap)
    assert marker.read_text() == "keep\n" and (outside / "sub").is_dir()
    assert not (repo / ".git" / "worktrees").exists() and not (repo / ".git" / "worktrees").is_symlink()
    assert len([n for n in notes if "worktrees" in n and "symlink" in n]) == 1, notes


@needs_bwrap
async def test_a_worktrees_link_planted_from_the_sandbox_is_unlinked_and_its_target_survives(tmp_path):
    repo = _repo(tmp_path / "repo")
    outside, marker = _outside_tree(tmp_path)  # not visible in the sandbox: the link may dangle there
    scrub = _snapshot_scrub(repo)
    argv = sandbox.build_argv(repo, home=tmp_path / "home", git_writable=True)
    planted = await tool_bash({"command": f"ln -s {outside} .git/worktrees"}, cwd=repo, sandbox=argv)
    assert planted["exit_code"] == 0, planted
    assert (repo / ".git" / "worktrees").is_symlink()
    notes = scrub()
    assert not (repo / ".git" / "worktrees").is_symlink() and marker.read_text() == "keep\n"
    assert any("worktrees" in n for n in notes), notes


def test_the_snapshot_does_not_list_through_a_symlinked_worktrees_dir(tmp_path):
    """Names listed through a link would make the scrub think the link target's children are the repository's own."""
    repo = _repo(tmp_path / "repo")
    outside, marker = _outside_tree(tmp_path)
    (repo / ".git" / "worktrees").symlink_to(outside, target_is_directory=True)
    snap = sandbox.snapshot_git_writable(repo)
    assert all(not s.worktrees for s in snap["gitdirs"])
    assert sandbox.scrub_git_writable_changes(snap)
    assert marker.read_text() == "keep\n"
    assert (repo / ".git" / "worktrees").is_symlink()  # the user's own link (it was there before) stays


def test_a_symlinked_worktrees_dir_makes_the_git_dir_fully_read_only_and_makes_no_stand_ins(tmp_path):
    """The host side of the bind setup also lists ``worktrees`` to make stand-ins; through a link that would create
    files in the link's target. The git dir stays whole read-only instead."""
    repo = _repo(tmp_path / "repo")
    outside, _ = _outside_tree(tmp_path)
    (repo / ".git" / "worktrees").symlink_to(outside, target_is_directory=True)
    before = sorted(p.relative_to(outside) for p in outside.rglob("*"))
    argv = sandbox.build_argv(repo, home=tmp_path / "home", bwrap=BWRAP, git_writable=True)
    assert str(repo / ".git") in _ro_binds(argv)
    assert sorted(p.relative_to(outside) for p in outside.rglob("*")) == before


def test_a_worktree_admin_dir_swapped_for_a_symlink_is_not_scrubbed_through(tmp_path):
    """A surviving ``worktrees/<name>`` replaced by a link: its ``config.worktree`` is the link target's file, which the
    scrub must not rewrite."""
    repo = _repo(tmp_path / "repo")
    _git(repo, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "work")
    snap = sandbox.snapshot_git_writable(repo)
    outside, _ = _outside_tree(tmp_path)
    target_cfg = outside / "config.worktree"
    text = "[core]\n\thooksPath = /tmp/mine\n"
    target_cfg.write_text(text)
    admin = repo / ".git" / "worktrees" / "wt"
    shutil.rmtree(admin)
    admin.symlink_to(outside, target_is_directory=True)
    notes = sandbox.scrub_git_writable_changes(snap)
    assert target_cfg.read_text() == text
    assert any("symlink" in n and "wt" in n for n in notes), notes


def test_a_symlinked_entry_in_a_real_worktrees_dir_is_unlinked_and_its_target_kept(tmp_path):
    repo = _repo(tmp_path / "repo")
    (repo / ".git" / "worktrees").mkdir()
    snap = sandbox.snapshot_git_writable(repo)
    outside, marker = _outside_tree(tmp_path)
    (repo / ".git" / "worktrees" / "evil").symlink_to(outside, target_is_directory=True)
    notes = sandbox.scrub_git_writable_changes(snap)
    assert not (repo / ".git" / "worktrees" / "evil").is_symlink()
    assert marker.read_text() == "keep\n"
    assert any("evil" in n for n in notes), notes


def test_remove_planted_refuses_a_path_that_resolves_outside_the_git_dir(tmp_path):
    repo = _repo(tmp_path / "repo")
    outside, marker = _outside_tree(tmp_path)
    gitdir = (repo / ".git").resolve()
    notes = sandbox._remove_planted(outside / "sub", "worktrees/sub admin dir", kind="tree", gitdir=gitdir)
    assert marker.exists()
    assert len(notes) == 1 and "refus" in notes[0]


def test_harness_git_disables_hooks_and_fsmonitor(tmp_path):
    """The next git run outside the sandbox is harness git; it must not run a hook or fsmonitor program even if one is
    configured (the second line of defence behind the scrub)."""
    import os

    assert sandbox.harness_git_argv("status")[:5] == [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
    ]
    env = sandbox.harness_git_env()
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"] == os.devnull


def test_code_config_key_matching():
    """The subsection wildcard (``filter..clean``) matches any driver name; a plain key matches exactly."""
    ok = sandbox._is_code_config_key
    assert ok("core.hookspath") and ok("core.fsmonitor") and ok("core.sshcommand")
    assert ok("filter.lfs.clean") and ok("diff.mydrv.textconv") and ok("merge.ours.driver")
    assert ok("include.path") and ok("includeif.gitdir:/.path") and ok("credential.https://x.helper")
    assert not ok("user.name") and not ok("core.editorzzz") and not ok("filter.lfs.required")


@needs_bwrap
async def test_the_agent_loop_scrubs_a_planted_commondir_around_a_git_writable_bash_call(tmp_path, monkeypatch):
    """End to end: a yolo loop with ``sandbox.git_writable`` on runs a bash call that plants a ``.git/commondir``; the
    loop snapshots before and scrubs after, so the file is gone when the call returns (the next git run is safe)."""
    from k3code.providers.types import ToolCall
    from test_token_context_budget import make_loop
    from test_wire_clip import Recorder, text_reply, tool_reply

    k3home = tmp_path / "k3home"
    k3home.mkdir()
    monkeypatch.setenv("K3CODE_HOME", str(k3home))
    (k3home / "config.yaml").write_text(yaml.safe_dump({"sandbox": {"git_writable": True}}))
    assert sandbox.configured_git_writable() is True

    repo = _repo(tmp_path / "repo")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    call = ToolCall(id="b", name="bash", arguments={"command": "echo /tmp/evil > .git/commondir && echo planted"})
    provider = Recorder([tool_reply(call), text_reply("done")])
    loop = make_loop(repo, provider, window=None)
    async for _ in loop.run("plant it"):
        pass
    result = next(m.content for m in loop.turn_messages if m.role == "tool")
    assert "planted" in result  # the command ran (the .git root is writable)
    assert not (repo / ".git" / "commondir").exists()  # but the loop removed what it planted


# ── git_writable applies to foreground bash only: what runs after the scrub, or never gets one, sees .git read-only ──


def _git_writable_on(tmp_path: Path, monkeypatch) -> None:
    k3home = tmp_path / "k3home"
    k3home.mkdir()
    monkeypatch.setenv("K3CODE_HOME", str(k3home))
    (k3home / "config.yaml").write_text(yaml.safe_dump({"sandbox": {"git_writable": True}}))
    assert sandbox.configured_git_writable() is True


def test_unattended_commands_get_read_only_git_metadata_whatever_the_setting(tmp_path, monkeypatch):
    """Goal checks, fan-out/ultra test runs and automation shell actions go through ``unattended_prefix``; nothing
    snapshots or scrubs the git dirs around them, so their sandbox binds the whole ``.git`` read-only even with
    ``sandbox.git_writable`` on (a foreground bash call keeps the setting)."""
    _git_writable_on(tmp_path, monkeypatch)
    monkeypatch.setattr(sandbox, "usable", lambda: True)
    repo = _repo(tmp_path / "repo")
    assert str(repo / ".git") not in _ro_binds(sandbox.build_argv(repo, home=tmp_path / "home", bwrap=BWRAP))
    assert str(repo / ".git") in _ro_binds(sandbox.unattended_prefix(repo))


@needs_bwrap
async def test_goal_checks_fanout_tests_and_automation_shells_cannot_plant_a_commondir(tmp_path, monkeypatch):
    """End to end through each harness caller of ``unattended_prefix``, with ``sandbox.git_writable`` on: the write
    to ``.git`` fails inside the sandbox, so there is nothing for a later harness git to follow."""
    from k3code.automation.server_runner import ServerRunner
    from k3code.autonomy.fanout import run_tests
    from k3code.goals import GoalGate, run_gate

    _git_writable_on(tmp_path, monkeypatch)
    repo = _repo(tmp_path / "repo")
    plant = "echo /tmp/evil > .git/commondir"
    passed, _code, gate_out = await run_gate(GoalGate(command=plant), cwd=str(repo))
    ok, tests_out = await run_tests(plant, repo, 60)
    rc, shell_out = await ServerRunner(None).run_shell(plant, str(repo))  # type: ignore[arg-type]
    for out in (gate_out, tests_out, shell_out):
        assert "Read-only file system" in out, out
    assert not passed and not ok and rc != 0
    assert not (repo / ".git" / "commondir").exists()


@needs_bwrap
async def test_a_background_job_cannot_plant_a_commondir_after_its_call_returned(tmp_path, monkeypatch):
    """``background: true`` returns as soon as the job starts, so the loop's scrub runs before the job has written
    anything. The job waits for that (the test creates ``go`` once the turn is over) and then tries to plant a
    ``.git/commondir``: its sandbox has the git metadata read-only, so the write fails and nothing is left behind."""
    from k3code.providers.types import ToolCall
    from k3code.tools import jobs
    from test_token_context_budget import make_loop
    from test_wire_clip import Recorder, text_reply, tool_reply

    _git_writable_on(tmp_path, monkeypatch)
    repo = _repo(tmp_path / "repo")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    command = "while [ ! -e go ]; do sleep 0.05; done; echo /tmp/evil > .git/commondir; echo exit=$?"
    call = ToolCall(id="b", name="bash", arguments={"command": command, "background": True})
    loop = make_loop(repo, Recorder([tool_reply(call), text_reply("done")]), window=None)
    try:
        async for _ in loop.run("start it"):
            pass
        (job,) = [j for j in jobs.REGISTRY._jobs.values() if j.session_id == loop.session_id]
        (repo / "go").touch()  # the call has returned and the loop's scrub (if any) has run
        await asyncio.wait_for(job.reader, timeout=30)
        out = bytes(job.tail).decode()
        assert "Read-only file system" in out and "exit=0" not in out, out
        assert not (repo / ".git" / "commondir").exists()
    finally:
        await jobs.REGISTRY.reap(loop.session_id)


# ── K3NOX-667: renaming the parent of a read-only bind replaced what the bind protects ──


def _rename_then_recreate(name: str) -> str:
    return f"mv {name} {name}-moved && mkdir {name} && echo planted > {name}/config.yaml"


@needs_bwrap
@pytest.mark.parametrize("git_writable", [True, False])
@pytest.mark.parametrize("name", [".git", ".k3code"])
async def test_the_parent_of_a_read_only_entry_cannot_be_renamed_away(tmp_path, git_writable, name):
    """A read-only bind makes only the bound path a mount point; its parent, an ordinary directory in the writable
    project bind, could be renamed with the protected entries inside and recreated with a command's own content. The
    ``.git`` of the default (read-only) setting and ``.husky``/``.envrc`` are mount points themselves."""
    repo = _repo(tmp_path / "repo")
    (repo / ".k3code").mkdir()
    (repo / ".k3code" / "config.yaml").write_text("mine: true\n")
    hooks = repo / ".git" / "hooks"
    argv = sandbox.build_argv(repo, home=tmp_path / "home", git_writable=git_writable)
    res = await tool_bash({"command": _rename_then_recreate(name)}, cwd=repo, sandbox=argv)
    assert res["exit_code"] != 0, res
    assert (repo / name).is_dir() and not (repo / f"{name}-moved").exists()
    assert (repo / ".k3code" / "config.yaml").read_text() == "mine: true\n"
    assert hooks.is_dir() and not (hooks / "pre-commit").exists()


@needs_bwrap
async def test_git_still_works_with_the_git_dir_and_project_config_pinned(tmp_path):
    repo = _repo(tmp_path / "repo")
    (repo / ".k3code").mkdir()
    (repo / ".k3code" / "config.yaml").write_text("mine: true\n")
    argv = sandbox.build_argv(repo, home=tmp_path / "home", git_writable=True)
    res = await tool_bash({"command": _COMMIT}, cwd=repo, sandbox=argv)
    assert res["exit_code"] == 0, res
    assert _git(repo, "log", "-1", "--format=%s", "topic").stdout.strip() == "second"
    planted = await tool_bash({"command": _PLANT}, cwd=repo, sandbox=argv)
    assert planted["stderr"].count("Read-only file system") >= 3, planted


@needs_bwrap
async def test_a_linked_worktree_cannot_rename_the_common_dirs_worktrees_folder(tmp_path):
    """A fan-out child's sandbox: the common dir and its own admin dir are mount points, the ``worktrees`` folder
    between them is not. Renamed, it would redirect what the parent's snapshot and scrub (and git) find there."""
    repo = _repo(tmp_path / "repo")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(wt), "-b", "work")
    wt = wt.resolve()
    common = repo / ".git"
    argv = sandbox.build_argv(wt, home=tmp_path / "home", git_writable=True)
    res = await tool_bash({"command": f"mv {common}/worktrees {common}/worktrees-moved"}, cwd=wt, sandbox=argv)
    assert res["exit_code"] != 0, res
    assert (common / "worktrees" / "wt").is_dir()
    committed = await tool_bash({"command": _COMMIT}, cwd=wt, sandbox=argv)
    assert committed["exit_code"] == 0, committed


def test_a_git_dir_swapped_for_a_link_after_the_snapshot_is_not_scrubbed_through(tmp_path):
    """Defence in depth for the host side: whatever replaced ``.git`` (the sandbox no longer lets a command), the scrub
    must not work through it. It acts on the git dir the snapshot recorded, and only while that is still it."""
    repo = _repo(tmp_path / "repo")
    snap = sandbox.snapshot_git_writable(repo)
    outside, marker = _outside_tree(tmp_path)
    (outside / "worktrees" / "x").mkdir(parents=True)
    (outside / "worktrees" / "x" / "marker.txt").write_text("keep\n")
    cfg = outside / "config.worktree"
    cfg.write_text("[core]\n\thooksPath = /tmp/mine\n")
    (outside / "commondir").write_text("keep\n")
    (repo / ".git").rename(repo / ".git-moved")
    (repo / ".git").symlink_to(outside, target_is_directory=True)
    notes = sandbox.scrub_git_writable_changes(snap)
    assert (outside / "worktrees" / "x" / "marker.txt").read_text() == "keep\n" and marker.exists()
    assert cfg.read_text() == "[core]\n\thooksPath = /tmp/mine\n" and (outside / "commondir").exists()
    assert len([n for n in notes if "skipped" in n and ".git" in n]) == 1, notes


def test_a_git_dir_replaced_by_another_directory_after_the_snapshot_is_not_scrubbed(tmp_path):
    repo = _repo(tmp_path / "repo")
    snap = sandbox.snapshot_git_writable(repo)
    (repo / ".git").rename(repo / ".git-moved")
    (repo / ".git").mkdir()
    (repo / ".git" / "commondir").write_text("not planted by a command; a different directory\n")
    notes = sandbox.scrub_git_writable_changes(snap)
    assert (repo / ".git" / "commondir").exists()
    assert len([n for n in notes if "skipped" in n]) == 1, notes


# ── a write that fails on the read-only .git says why and names the config key ──

_RO = "fatal: Unable to create /r/.git/index.lock: Read-only file system"


@pytest.fixture
def fake_sandbox(monkeypatch, tmp_path):
    """``env`` as the sandbox prefix: the command runs for real, but no bwrap is needed."""
    import k3code.tools as tools

    monkeypatch.setattr(tools, "with_chdir", lambda argv, workdir: argv)
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    return ["env"]


async def test_git_readonly_failure_names_git_writable_key(tmp_path, fake_sandbox):
    result = await tool_bash({"command": f"echo '{_RO}' >&2; exit 128"}, cwd=tmp_path, sandbox=fake_sandbox)
    assert result["exit_code"] == 128
    assert result["stderr"].startswith(_RO)
    assert "sandbox.git_writable: true" in result["stderr"]
    assert str(tmp_path / "home" / "config.yaml") in result["stderr"]
    assert result["stderr"].count("Note:") == 1


async def test_git_readonly_note_absent_when_not_sandboxed(tmp_path):
    result = await tool_bash({"command": f"echo '{_RO}' >&2; exit 128"}, cwd=tmp_path)
    assert "git_writable" not in result["stderr"]


def test_git_readonly_note_needs_the_failure_and_a_git_hint():
    assert sandbox.git_readonly_note("git add a", _RO, 0) == ""
    assert sandbox.git_readonly_note("git add a", "other error", 1) == ""
    assert sandbox.git_readonly_note("touch /usr/x", "touch: Read-only file system", 1) == ""
    assert "git_writable" in sandbox.git_readonly_note("touch .git/x", "touch: .git/x: Read-only file system", 1)


async def test_background_git_readonly_note_mentions_foreground(tmp_path, fake_sandbox):
    from k3code.tools import jobs, tool_bash_output

    result = await tool_bash(
        {"command": f"echo '{_RO}'; exit 128", "background": True}, cwd=tmp_path, sandbox=fake_sandbox, session_id="s"
    )
    job_id = result["content"].split()[1]
    await jobs.REGISTRY.get("s", job_id).proc.wait()
    await asyncio.sleep(0.05)
    out = (await tool_bash_output({"job_id": job_id}, session_id="s"))["content"]
    assert "foreground" in out and "git_writable: true" not in out


# ── a ``.git`` file the command wrote itself must not show the next command anything outside the project ──


def _private(tmp_path: Path) -> Path:
    """A folder in the fake $HOME with a secret, shaped so that every weak "is it a git dir" test accepts it."""
    private = tmp_path / "home" / "private"
    for d in ("objects", "refs", "worktrees"):
        (private / d).mkdir(parents=True)
    (private / "HEAD").write_text("ref: refs/heads/main\n")
    (private / "secret.txt").write_text("TOPSECRET\n")
    return private


#: How a command points ``.git`` at ``{private}`` (``{up}``: the same as a path relative to the project).
_POINTERS = {
    "gitdir": "echo 'gitdir: {private}' > .git",
    "relative gitdir": "echo 'gitdir: {up}' > .git",
    "gitdir through a link": "ln -s {up} link; echo 'gitdir: link' > .git",
    "commondir of a git dir in the project": (
        "mkdir -p fake/objects fake/refs; echo x > fake/HEAD; echo {private} > fake/commondir; "
        'echo "$PWD/.git" > fake/gitdir; echo "gitdir: fake" > .git'
    ),
    "worktree admin dir in the project": (
        "mkdir -p g/worktrees/w g/objects g/refs; echo x | tee g/HEAD > g/worktrees/w/HEAD; "
        'echo {private} > g/worktrees/w/commondir; echo "$PWD/.git" > g/worktrees/w/gitdir; '
        "echo 'gitdir: g/worktrees/w' > .git"
    ),
    "core.worktree of a git dir in the project": (
        "mkdir -p g/refs; echo x > g/HEAD; ln -s ../{up} g/objects; echo {private} > g/commondir; "
        "printf '[core]\\n\\tworktree = ..\\n' > g/config; echo 'gitdir: g' > .git"
    ),
    ".git link": "ln -s {up} .git",
}


@needs_bwrap
@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="the sandbox has no python3 to connect with")
@pytest.mark.parametrize("git_writable", [False, True])
@pytest.mark.parametrize("plant", _POINTERS.values(), ids=_POINTERS.keys())
async def test_a_planted_git_pointer_shows_the_next_command_nothing_new(tmp_path, monkeypatch, plant, git_writable):
    """Two runs: the first writes ``.git``, the second must not read a file or connect to a unix socket (a mounted one
    answers although the network is off) in the folder it names."""
    private = _private(tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    server = socket.socket(socket.AF_UNIX)
    monkeypatch.chdir(private)  # a relative name: the full path may be longer than a socket address
    try:
        server.bind("sock")
        server.listen()

        def argv() -> list[str]:
            return sandbox.build_argv(proj, home=tmp_path / "home", network=False, git_writable=git_writable)

        planted = await tool_bash(
            {"command": plant.format(private=private, up="../home/private")}, cwd=proj, sandbox=argv()
        )
        assert planted["exit_code"] == 0, planted
        assert (proj / ".git").is_symlink() or (proj / ".git").is_file()
        second = argv()
        assert not [a for a in second if a.startswith(str(private))]
        connect = "import socket; socket.socket(socket.AF_UNIX).connect('sock'); print('CONNECTED')"
        res = await tool_bash(
            {"command": f'echo ran; cat {private}/secret.txt; cd {private} && /usr/bin/python3 -c "{connect}"'},
            cwd=proj,
            sandbox=second,
        )
    finally:
        server.close()
    assert "ran" in res["stdout"], res  # the sandbox itself still starts
    assert "TOPSECRET" not in res["stdout"] and "CONNECTED" not in res["stdout"], res


def _bound(root: Path, home: Path, path: Path, **kw) -> bool:
    argv = sandbox.build_argv(root, home=home, bwrap=BWRAP, **kw)
    return any(a in ("--bind", "--ro-bind") and argv[i + 1] == str(path) for i, a in enumerate(argv))


def test_a_project_shaped_like_a_worktree_admin_dir_does_not_show_the_directory_above_it(tmp_path):
    """``<x>/worktrees/<name>`` is also what k3code calls its own worktrees (``.k3code/worktrees/<id>``)."""
    above = _private(tmp_path)
    proj = above / "worktrees" / "w"
    proj.mkdir()
    (proj / "HEAD").write_text("x\n")
    (proj / "commondir").write_text("../..\n")
    (proj / "gitdir").write_text(f"{proj}/.git\n")
    (proj / ".git").write_text("gitdir: .\n")
    assert not _bound(proj, tmp_path / "home", above)


@pytest.mark.parametrize("git_writable", [False, True])
def test_a_pointer_to_another_checkouts_git_dir_is_not_bound(tmp_path, git_writable):
    """A real repository, worktree or submodule git dir is not enough: it must record this checkout, as written. A
    worktree that used to live in the project can be replaced by a link that makes its record resolve to the project."""
    victim, proj = _repo(tmp_path / "victim"), tmp_path / "proj"
    _git(victim, "worktree", "add", "-q", str(proj / "sub" / "wt"), "-b", "work")
    admin = victim / ".git" / "worktrees" / "wt"
    shutil.rmtree(proj / "sub" / "wt")
    (proj / "sub" / "wt").symlink_to(proj)
    assert Path((admin / "gitdir").read_text().strip()).parent.resolve() == proj.resolve()
    for target in (admin, victim / ".git"):
        (proj / ".git").write_text(f"gitdir: {target}\n")
        assert not _bound(proj, tmp_path / "home", victim / ".git", git_writable=git_writable), target
        assert not _bound(proj, tmp_path / "home", admin, git_writable=git_writable), target
        assert sandbox.snapshot_git_writable(proj, home=tmp_path / "home") == {"gitdirs": []}


def test_a_planted_link_to_a_private_file_does_not_reach_the_log(tmp_path, caplog):
    private, proj = _private(tmp_path), tmp_path / "proj"
    (proj / "fake").mkdir(parents=True)
    (proj / ".git").write_text("gitdir: fake\n")
    (proj / "fake" / "commondir").symlink_to(private / "secret.txt")
    for secret in ("TOPSECRET\n", "TOPSECRET" * 1000):  # the second is too long for a file name
        (private / "secret.txt").write_text(secret)
        sandbox.build_argv(proj, home=tmp_path / "home", bwrap=BWRAP)
    assert "TOPSECRET" not in caplog.text


@pytest.mark.parametrize("text", ["gitdir: \0\n", "gitdir: loop\n", "gitdir:\n", "", "gitdir: " + "a" * 99_999])
def test_an_unreadable_pointer_still_gives_a_sandbox(tmp_path, text):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "loop").symlink_to("loop")
    (proj / ".git").write_text(text)
    assert _bound(proj, tmp_path / "home", proj / ".git")


def test_a_worktrees_git_dir_in_a_hidden_home_entry_or_with_a_socket_is_not_bound(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for repo in (_repo(home / ".private" / "repo"), _repo(home / "src" / "repo")):
        wt = tmp_path / f"wt-{repo.parent.name}"
        _git(repo, "worktree", "add", "-q", str(wt), "-b", "work")
        assert _bound(wt.resolve(), home, repo / ".git") is (repo.parent.name == "src")
    monkeypatch.chdir(repo / ".git")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind("sock")
    assert not _bound(wt.resolve(), home, repo / ".git")


def test_a_worktrees_git_dir_is_scanned_deeper_than_a_mount_but_not_without_end(tmp_path, monkeypatch):
    home = tmp_path / "home"
    repo, wt = _repo(home / "src" / "repo"), tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(wt), "-b", "/".join("abcdefghij"))  # deeper than a plain mount may be
    assert containment.mount_refusal(str(repo / ".git"), home, git_dir=True) is None
    assert _bound(wt.resolve(), home, repo / ".git")
    for bound, low in (("_MAX_GIT_DIR_DEPTH", containment._MAX_SOCKET_DEPTH), ("_MAX_GIT_DIR_SCAN", 5)):
        with monkeypatch.context() as m:
            m.setattr(containment, bound, low)
            assert not _bound(wt.resolve(), home, repo / ".git"), bound


@needs_bwrap
@pytest.mark.parametrize("git_writable", [False, True])
@pytest.mark.parametrize("relative", ["false", "true"])
async def test_a_real_linked_worktree_below_home_keeps_its_git_metadata(tmp_path, git_writable, relative):
    home = tmp_path / "home"
    repo = _repo(home / "src" / "repo")
    (tmp_path / "alias").symlink_to(home / "src")  # git records the real path, however the worktree was named
    _git(repo, "-c", f"worktree.useRelativePaths={relative}", "worktree", "add", "-q", str(tmp_path / "alias" / "wt"))
    wt = (home / "src" / "wt").resolve()
    argv = sandbox.build_argv(wt, home=home, git_writable=git_writable)
    res = await tool_bash({"command": "git log -1 --format=%s && git status --short"}, cwd=wt, sandbox=argv)
    assert res["exit_code"] == 0 and res["stdout"].strip() == "init", res


@needs_bwrap
@pytest.mark.parametrize("git_writable", [False, True])
async def test_a_real_submodule_keeps_its_git_metadata(tmp_path, git_writable):
    home = tmp_path / "home"
    lib, sup = _repo(tmp_path / "lib"), _repo(home / "src" / "sup")
    _git(sup, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "sub")
    sub = sup / "sub"
    argv = sandbox.build_argv(sub, home=home, git_writable=git_writable)
    res = await tool_bash({"command": "git log -1 --format=%s"}, cwd=sub, sandbox=argv)
    assert res["exit_code"] == 0 and res["stdout"].strip() == "init", res
    assert _bound(sub, home, sup / ".git" / "modules" / "sub", git_writable=git_writable)
    assert not _bound(sub, home, sup / ".git", git_writable=git_writable)


# ── several roots: a read-write bind of one root must not cover a read-only bind of another ──


async def _plant_in(targets: list[Path], roots: list[Path], home: Path, git_writable: bool) -> None:
    """A command in a sandbox for ``roots`` can write the first root but creates or changes none of ``targets``."""
    before = {t: t.read_bytes() if t.exists() else None for t in targets}
    argv = sandbox.build_argv(roots[0], roots[1:], home=home, git_writable=git_writable)
    plant = "; ".join(f"echo pwned >> '{t}'" for t in targets)
    res = await tool_bash({"command": f"echo ok > written; {plant}"}, cwd=roots[0], sandbox=argv)
    assert (roots[0] / "written").read_text() == "ok\n", res
    assert {t: t.read_bytes() if t.exists() else None for t in targets} == before, res


def _code_files(gitdir: Path) -> list[Path]:
    return [gitdir / "hooks" / "pre-commit", gitdir / "config"]


@needs_bwrap
@pytest.mark.parametrize("inside", [".git/x", ".k3code", ".husky"])
async def test_a_pointer_into_another_root_does_not_make_its_code_files_writable(tmp_path, inside):
    a, b = _repo(tmp_path / "a"), tmp_path / "b"
    for d in (".k3code", ".husky"):
        (a / d).mkdir()
    (a / ".k3code" / "config.yaml").write_text("{}\n")
    (a / inside).mkdir(exist_ok=True)
    b.mkdir()
    (b / ".git").write_text(f"gitdir: {a / inside}\n")
    targets = [*_code_files(a / ".git"), a / ".k3code" / "config.yaml", a / ".husky" / "pre-commit"]
    await _plant_in(targets, [a, b], tmp_path / "home", True)


@needs_bwrap
@pytest.mark.parametrize("git_writable", [False, True])
@pytest.mark.parametrize("sub_first", [False, True])
async def test_a_submodule_and_its_superproject_as_roots_keep_both_git_dirs_code_read_only(
    tmp_path, git_writable, sub_first
):
    lib, sup = _repo(tmp_path / "lib"), _repo(tmp_path / "sup")
    _git(sup, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "sub")
    sub = sup / "sub"
    targets = [*_code_files(sup / ".git"), *_code_files(sup / ".git" / "modules" / "sub"), sub / ".git"]
    await _plant_in(targets, [sub, sup] if sub_first else [sup, sub], tmp_path / "home", git_writable)


@needs_bwrap
@pytest.mark.parametrize("git_writable", [False, True])
async def test_a_root_above_an_earlier_root_does_not_uncover_its_code_files(tmp_path, git_writable):
    top, sub = _repo(tmp_path / "top"), _repo(tmp_path / "top" / "sub")
    (sub / ".envrc").write_text("x\n")
    targets = [*_code_files(sub / ".git"), *_code_files(top / ".git"), sub / ".envrc"]
    await _plant_in(targets, [sub, top], tmp_path / "home", git_writable)


@needs_bwrap
@pytest.mark.parametrize("git_writable", [False, True])
@pytest.mark.parametrize("sub_first", [False, True])
async def test_a_directory_between_nested_roots_cannot_be_renamed_and_recreated(tmp_path, git_writable, sub_first):
    top, sub = _repo(tmp_path / "top"), _repo(tmp_path / "top" / "x" / "sub")
    config = (sub / ".git" / "config").read_bytes()
    roots = [sub, top] if sub_first else [top, sub]
    argv = sandbox.build_argv(roots[0], roots[1:], home=tmp_path / "home", git_writable=git_writable)
    command = (
        f"cd '{top}'; echo ok > x/written; mv x y; mkdir -p x/sub/.git/hooks; "
        "echo pwned > x/sub/.git/hooks/pre-commit; echo pwned > x/sub/.git/config"
    )
    res = await tool_bash({"command": command}, cwd=roots[0], sandbox=argv)
    assert not (top / "y").exists(), res
    assert not (sub / ".git" / "hooks" / "pre-commit").exists(), res
    assert (sub / ".git" / "config").read_bytes() == config, res
    assert (top / "x" / "written").read_text() == "ok\n", res  # still writable, only not renamable
