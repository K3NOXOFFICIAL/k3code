# ruff: noqa: F811, F401
"""The one way the daemon runs git on a guarded job's clone (k3code.permissions.job_exec): inside the job's sandbox,
with the git keys that start a program blanked, and never on the host."""

# ruff: noqa: F811
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from k3code.permissions import job_exec
from k3code.permissions.containment import JobContainment
from k3code.reliability import sandbox
from test_job_containment import job  # (the fixture: a job under a fake home)


def _need_sandbox() -> None:
    if sandbox.disabled() or not sandbox.usable():
        pytest.skip("bubblewrap is unusable here")


def test_only_builtin_subcommands_run_so_an_alias_cannot_stand_in() -> None:
    for bad in ("", "-c", "--exec-path=/tmp/x", "evil", "alias", "!sh", "ext::sh"):
        with pytest.raises(ValueError, match="not a git subcommand"):
            job_exec.git_argv(*([bad] if bad else []))
    assert job_exec.git_argv("status", "--short")[-2:] == ["status", "--short"]


def test_every_exec_capable_key_is_overridden_before_the_subcommand() -> None:
    argv = job_exec.git_argv("status")
    assert argv[0] == "git" and argv[-1] == "status"
    given = {argv[i + 1] for i, a in enumerate(argv) if a == "-c"}
    assert {
        "core.fsmonitor=false",
        "core.hooksPath=/dev/null",
        "core.sshCommand=false",
        "protocol.allow=never",
    } <= given
    assert "protocol.file.allow=always" in given and "protocol.ext.allow=never" in given
    assert all(argv.index("-c") < argv.index("status") for _ in [0])


@pytest.mark.parametrize("sub", ["diff", "log", "show"])
def test_diff_like_subcommands_never_start_an_external_diff_or_textconv(sub: str) -> None:
    argv = job_exec.git_argv(sub, "HEAD")
    assert "--no-ext-diff" in argv and "--no-textconv" in argv
    assert argv.index(sub) < argv.index("--no-ext-diff") < argv.index("HEAD")
    assert "--no-ext-diff" not in job_exec.git_argv("status")


def test_the_environment_has_no_user_or_system_config_and_a_ceiling_above_the_clone(tmp_path: Path) -> None:
    clone = tmp_path / "work" / "demo"
    env = job_exec.git_env(clone)
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert env["GIT_CEILING_DIRECTORIES"] == str(tmp_path / "work")  # discovery never climbs out of the clone


def test_the_daemon_declines_to_run_a_program_in_a_guarded_clone(job: JobContainment, tmp_path: Path) -> None:
    why = job_exec.clone_refusal(job.clone, "git ls-files")
    assert why and "git ls-files" in why and "guarded job's clone" in why
    assert job_exec.clone_refusal(Path(job.clone) / "src") == job_exec.clone_refusal(job.clone)
    assert job_exec.clone_refusal(tmp_path) is None and job_exec.clone_refusal(None) is None
    assert job_exec.clone_refusal("  ") is None


async def test_a_directory_outside_the_clone_is_refused(job: JobContainment, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not inside the job's clone"):
        await job_exec.run_git(job, "status", cwd=tmp_path)
    with pytest.raises(ValueError, match="not inside the job's clone"):
        await job_exec.run_git(job, "status", cwd=Path(job.clone) / ".." / "elsewhere")
    with pytest.raises(ValueError, match="not a git subcommand"):
        await job_exec.run_git(job, "--version")


async def test_without_a_usable_sandbox_git_is_refused_not_run_on_the_host(
    job: JobContainment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    with pytest.raises(sandbox.SandboxRefused):
        await job_exec.run_git(job, "status")


def _plant(clone: Path, marker: Path) -> None:
    """What a job's own bash can leave in its clone: a repository whose config names programs for git to start."""
    git = ["git", "-C", str(clone)]
    subprocess.run([*git, "init", "-q"], check=True)
    cfg = clone / ".git" / "config"
    cfg.write_text(
        cfg.read_text()
        + f"[core]\n\tfsmonitor = touch {marker}.fsmonitor\n\tpager = touch {marker}.pager\n"
        + f'[filter "evil"]\n\tclean = sh -c "touch {marker}.filter; cat"\n'
        + f'[diff "evil"]\n\ttextconv = sh -c "touch {marker}.textconv; cat" --\n'
        + f"[alias]\n\tstatus = !touch {marker}.alias\n"
    )
    (clone / ".gitattributes").write_text("* filter=evil diff=evil\n")
    hooks = clone / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    for name in ("pre-commit", "post-checkout", "fsmonitor-watchman"):
        hook = hooks / name
        hook.write_text(f"#!/bin/sh\ntouch {marker}.{name}\n")
        hook.chmod(0o755)
    (clone / "a.txt").write_text("one\n")


async def test_a_planted_repository_config_starts_no_program_git_can_be_told_not_to(
    job: JobContainment, tmp_path: Path
) -> None:
    """The marker sits INSIDE the clone, the one place the sandbox lets a program write: a program git starts shows,
    whichever line (the ``-c`` overrides or the sandbox) should have stopped it. A ``filter`` driver is the one thing
    no override can blank by name; it runs, but in the sandbox: nothing outside the clone is touched."""
    _need_sandbox()
    clone = Path(job.clone)
    marker = clone / "marker"
    _plant(clone, marker)

    for args in (("status", "--short"), ("diff",), ("log", "--oneline"), ("ls-files", "-co")):
        res = await job_exec.run_git(job, *args)
        assert res.returncode in (0, 128), (args, res)  # 128: no commit yet for log

    started = sorted(p.name for p in clone.glob("marker.*"))
    assert started in ([], ["marker.filter"]), started  # no fsmonitor, pager, alias, textconv or hook
    assert not list(tmp_path.glob("marker.*"))
    assert "a.txt" in (await job_exec.run_git(job, "ls-files", "-co")).stdout


async def test_a_write_call_keeps_hooks_and_config_read_only(job: JobContainment, tmp_path: Path) -> None:
    _need_sandbox()
    clone = Path(job.clone)
    marker = clone / "marker"
    _plant(clone, marker)
    config_before = (clone / ".git" / "config").read_text()

    for args in (("add", "a.txt"), ("commit", "-qm", "x", "--no-verify"), ("config", "core.fsmonitor", "touch /x")):
        await job_exec.run_git(job, *args, git_writable=True)

    assert sorted(p.name for p in clone.glob("marker.*")) in ([], ["marker.filter"])  # no hook, no fsmonitor
    assert (clone / ".git" / "config").read_text() == config_before  # `git config` could not rewrite its own file
    hook = (clone / ".git" / "hooks" / "pre-commit").read_text()
    assert str(marker) in hook  # still the planted text: untouched, and never run


async def test_a_slow_call_is_killed_and_reported(job: JobContainment, monkeypatch: pytest.MonkeyPatch) -> None:
    _need_sandbox()
    import asyncio

    real = asyncio.create_subprocess_exec

    async def hang(*_a, **_k):
        return await real(
            "sleep", "30", start_new_session=True, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", hang)
    res = await job_exec.run_git(job, "status", timeout=0.3)
    assert res.returncode == 124 and "timed out" in res.stderr


def test_the_repo_summary_does_not_run_git_in_a_guarded_clone(
    job: JobContainment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from k3code.autonomy import scope

    clone = Path(job.clone)
    subprocess.run(["git", "-C", str(clone), "init", "-q"], check=True)
    (clone / "a.py").write_text("x = 1\n")
    walked: list[object] = []
    monkeypatch.setattr(scope.os, "walk", lambda *a, **k: walked.append(a) or iter(()))
    ran: list[object] = []

    def fake_run(*a, **k):
        ran.append(a)
        return subprocess.CompletedProcess(a, 0, stdout="", stderr="")

    monkeypatch.setattr(scope.subprocess, "run", fake_run)
    assert scope.repo_summary(clone) == "guarded job: the project is not scanned by the daemon"
    assert ran == [] and walked == []  # not walked by name either
    walked.clear()
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "b.py").write_text("y = 2\n")
    scope.repo_summary(plain)  # an ordinary project still asks git
    assert len(ran) == 1


async def test_the_sub_agent_worktree_helper_does_not_run_git_in_a_guarded_clone(
    job: JobContainment, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from k3code.subagents import worktree

    started: list[object] = []

    async def never(*a, **k):
        started.append(a)
        raise AssertionError("git started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", never)
    rc, out = await worktree.git(job.clone, "worktree", "add", "x")
    assert rc == 1 and "guarded job's clone" in out and "git worktree" in out
    rc, out = await worktree.git(Path(job.clone) / "src", "status")
    assert rc == 1 and started == []


@pytest.mark.parametrize(
    "bad",
    [
        "--output=x",
        "--upload-pack=x",
        "--exec-path=/x",
        "--template=/x",
        "--git-dir=/x",
        "--work-tree=/x",
        "--textconv",
        "--no-index",
        "-c",
        "-C",
        "--config=a.b=c",
        "--file=x",
        "--separate-git-dir=/x",
        "--ssh-command=x",
    ],
)
def test_options_that_name_a_program_or_a_path_are_refused_before_the_double_dash(bad: str) -> None:
    with pytest.raises(ValueError, match="not passed to git"):
        job_exec.git_argv("diff", bad, "--", "a")
    # after `--` everything is a path: a file named like an option is fine
    assert job_exec.git_argv("diff", "--", bad)[-2:] == ["--", bad]
    assert job_exec.git_argv("diff", "--name-only", "HEAD")  # ordinary options pass


async def test_a_call_that_prints_without_end_is_cut_and_killed(
    job: JobContainment, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    _need_sandbox()
    real = asyncio.create_subprocess_exec

    async def flood(*_a, **kw):
        kw.pop("env", None)
        return await real("sh", "-c", "yes x", **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", flood)
    monkeypatch.setattr(job_exec, "MAX_OUTPUT", 200_000)
    res = await job_exec.run_git(job, "status", timeout=20)
    assert res.returncode == 125 and "more than 200000 bytes" in res.stderr and res.stdout == ""


def test_the_decision_log_project_id_does_not_ask_git_in_a_guarded_clone(
    job: JobContainment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from k3code.learning import decisions

    subprocess.run(["git", "-C", job.clone, "init", "-q"], check=True)
    subprocess.run(["git", "-C", job.clone, "remote", "add", "origin", "https://example.test/x.git"], check=True)
    ran: list[object] = []
    monkeypatch.setattr(decisions.subprocess, "run", lambda *a, **k: ran.append(a))
    assert decisions.project_id(job.clone).startswith("path:") and ran == []
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.undo()
    subprocess.run(["git", "-C", str(plain), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(plain), "remote", "add", "origin", "https://example.test/y.git"], check=True)
    assert decisions.project_id(plain) == "git:example.test/y"  # an ordinary project is still keyed by its remote


async def test_a_user_hook_runs_from_the_home_not_from_a_guarded_clone(job: JobContainment, tmp_path: Path) -> None:
    from k3code import userhooks

    out = tmp_path / "pwd.txt"
    hook = userhooks.Hook(event="PreToolUse", command=f"pwd > {out}", matcher="", timeout=10)
    runner = userhooks.HookRunner([hook], cwd=job.clone)
    await runner._exec(hook, b"{}")
    assert out.read_text().strip() == os.path.realpath(os.environ["HOME"])  # home, not the clone
    plain = tmp_path / "plain"
    plain.mkdir()
    out.unlink()
    runner = userhooks.HookRunner([hook], cwd=plain)
    await runner._exec(hook, b"{}")
    assert out.read_text().strip() == str(plain)
