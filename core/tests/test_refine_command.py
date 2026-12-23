"""/refine: the optional external `gear` CLI, run on a dedicated branch. Every test uses a FAKE gear script that comes
first on PATH inside tmp_path; the real gear is never installed, downloaded or run, and nothing touches the network."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from k3code.commands import refine
from k3code.commands.builtin import build_registry
from k3code.commands.refine import RefineCommand

FAKE_GEAR = """#!/bin/sh
if [ "$1" = "--version" ]; then echo "gear 0.2.1"; exit 0; fi
if [ "$2" = "hang" ]; then sleep 300 & echo $! > "$3"; wait; fi
echo "cwd=$(pwd -P)"
echo "args=$*"
echo "FAKE_SECRET=${FAKE_SECRET-<unset>}"
echo "OTHER_VAR=${OTHER_VAR-<unset>}"
echo "more" >> README.md
echo "new" > refined.txt
"""
CANARY = "ghp_" + "a1B2c3D4e5" * 3 + "xYz123"  # a credential shape redact.scrub_text masks


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A tmp repo, a K3CODE_HOME, the fake gear first on PATH, and a ctx whose session sits in the repo."""
    for name in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(name)
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    repo.mkdir()
    assert repo.resolve().is_relative_to(tmp_path.resolve())
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("hello\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    gear = _script(tmp_path / "bin" / "gear", FAKE_GEAR)
    marker = tmp_path / "npm-ran"
    _script(tmp_path / "bin" / "npm", f"#!/bin/sh\ntouch {marker}\n")
    monkeypatch.setenv("K3CODE_HOME", str(home))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SECRET", CANARY)
    monkeypatch.setenv("OTHER_VAR", "other-value")
    ctx = SimpleNamespace(sessions={"s1": SimpleNamespace(stored=SimpleNamespace(cwd=str(repo)))})
    return SimpleNamespace(
        tmp=tmp_path, home=home, repo=repo, gear=gear, npm_marker=marker, ctx=ctx, run=lambda arg: _call(ctx, arg)
    )


async def _call(ctx, arg: str) -> str:
    out = await RefineCommand().handle(ctx, "s1", arg)
    return out["message"]


def _without_gear(env, monkeypatch) -> None:
    env.gear.unlink()
    gitbin = env.tmp / "gitbin"
    gitbin.mkdir()
    (gitbin / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", f"{env.tmp / 'bin'}{os.pathsep}{gitbin}")  # the fake npm and git: gear is truly missing


# ── registration + /refine status ──


def test_refine_is_registered():
    assert isinstance(build_registry().get("refine"), RefineCommand)


def test_the_refine_git_helper_keeps_stderr_out_of_a_zero_exit_answer(tmp_path, monkeypatch) -> None:
    """The helper must not merge stderr into stdout: a warning git prints on stderr would land after a value the
    command parses (a repository root, a commit SHA) and corrupt it. On a zero exit the answer is stdout alone; on a
    non-zero exit it is stderr, so an error message keeps its detail."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_git = bindir / "git"
    fake_git.write_text("#!/bin/sh\nprintf 'OUT'\nprintf 'ERR' >&2\nexit 0\n")  # stdout OUT, stderr ERR, exit 0
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    rc, out = refine._git(tmp_path, "rev-parse", "--show-toplevel")
    assert rc == 0 and out == "OUT"  # stdout alone, no ERR mixed in
    fake_git.write_text("#!/bin/sh\nprintf 'OUT'\nprintf 'ERR' >&2\nexit 1\n")
    rc2, out2 = refine._git(tmp_path, "rev-parse", "--show-toplevel")
    assert rc2 == 1 and "ERR" in out2  # the non-zero exit keeps the stderr text


@pytest.mark.parametrize("arg", ["", "status"])
async def test_status_reports_the_path_and_version_of_gear(env, arg):
    text = await env.run(arg)
    assert str(env.gear) in text and "gear 0.2.1" in text
    assert "npm install" not in text


@pytest.mark.parametrize("arg", ["", "status"])
async def test_status_without_gear_prints_install_text_and_runs_nothing(env, monkeypatch, arg):
    _without_gear(env, monkeypatch)
    text = await env.run(arg)
    assert "not found on PATH" in text
    assert "npm install -g rsi-gear" in text
    assert "https://github.com/rsi-gear/gear" in text and "review" in text.lower()
    assert "22.19" in text
    assert not env.npm_marker.exists()  # the instructions are text only


async def test_status_never_raises_when_gear_cannot_run(env):
    env.gear.write_text("#!/nonexistent/interpreter\n")
    text = await env.run("status")
    assert "gear" in text and "version" in text.lower()


async def test_status_times_out_a_hanging_version_call(env):
    from k3code.commands import refine

    _script(env.gear, "#!/bin/sh\nsleep 30\n")
    cmd = RefineCommand(version_timeout=0.5)
    out = await cmd.handle(env.ctx, "s1", "status")
    assert "timed out" in out["message"]
    assert refine.VERSION_TIMEOUT == 10


async def test_unknown_subcommand_shows_usage(env):
    assert "/refine run" in await env.run("frobnicate")


# ── /refine run ──


def _branches(repo: Path) -> list[str]:
    return _git(repo, "branch", "--format=%(refname:short)").split()


def _wt_listing(repo: Path) -> str:
    return _git(repo, "worktree", "list", "--porcelain")


@pytest.mark.parametrize("name", ["main", "master", "Main", "MASTER"])
async def test_run_refuses_protected_branch_names(env, name):
    text = await env.run(f"run --yes --branch {name} -- go")
    assert "refus" in text.lower() and name in text
    assert not (env.home / "refine").exists()
    assert _branches(env.repo) == ["main"]


async def test_run_refuses_an_existing_branch(env):
    _git(env.repo, "branch", "feature-x")
    text = await env.run("run --yes --branch feature-x -- go")
    assert "already exists" in text
    assert "feature-x" in _branches(env.repo) and not (env.home / "refine").exists()


async def test_run_refuses_an_invalid_branch_name(env):
    assert "not a valid branch name" in await env.run("run --yes --branch '-x..y' -- go")


async def test_run_without_yes_only_asks(env):
    text = await env.run("run --branch gear/try --env FAKE_SECRET --timeout 60 -- --iterations 3")
    assert "gear refine --iterations 3" in text
    assert "gear/try" in text and str(env.home / "refine" / "worktrees" / "gear-try") in text
    assert "FAKE_SECRET" in text and CANARY not in text  # names only, never values
    assert "PATH" in text and "HOME" in text
    assert "/refine run --branch gear/try --timeout 60 --env FAKE_SECRET --yes -- --iterations 3" in text
    assert _branches(env.repo) == ["main"] and not (env.home / "refine").exists()


async def test_default_branch_is_gear_utc_timestamp(env):
    text = await env.run("run --dry-run -- go")
    assert "branch:   gear/" in text
    stamp = text.split("branch:   gear/")[1].split()[0]
    assert len(stamp) == 16 and stamp.endswith("Z") and stamp[8] == "T"


async def test_dry_run_runs_nothing_even_with_yes(env):
    text = await env.run("run --dry-run --yes --branch gear/d -- go")
    assert "--dry-run: nothing was created or run" in text
    assert _branches(env.repo) == ["main"] and not (env.home / "refine").exists()
    assert (env.repo / "README.md").read_text() == "hello\n"


async def test_yes_creates_a_worktree_branch_and_runs_gear_there(env):
    base = _git(env.repo, "rev-parse", "HEAD").strip()
    text = await env.run("run --yes --branch gear/one -- --iterations 3")
    wt = env.home / "refine" / "worktrees" / "gear-one"
    log = env.home / "refine" / "gear-one.log"
    assert "gear/one" in _branches(env.repo) and wt.is_dir()
    assert str(wt) in text and str(log) in text
    assert "README.md | 1 +" in text and "untracked: refined.txt" in text  # the diff stat vs the base
    body = log.read_text()
    assert f"cwd={wt.resolve()}" in body and "args=refine --iterations 3" in body
    assert _git(env.repo, "rev-parse", "main").strip() == base  # main is untouched
    assert (env.repo / "README.md").read_text() == "hello\n"  # the session checkout is untouched
    assert "more" in (wt / "README.md").read_text()
    assert "nothing was merged, applied or pushed" in text.lower()


async def test_canary_env_is_not_passed_unless_named(env):
    await env.run("run --yes --branch gear/e1 -- go")
    body = (env.home / "refine" / "gear-e1.log").read_text()
    assert "FAKE_SECRET=<unset>" in body and "OTHER_VAR=<unset>" in body

    await env.run("run --yes --branch gear/e2 --env OTHER_VAR -- go")
    body = (env.home / "refine" / "gear-e2.log").read_text()
    assert "OTHER_VAR=other-value" in body and "FAKE_SECRET=<unset>" in body


async def test_log_is_private_and_scrubbed(env):
    await env.run("run --yes --branch gear/s --env FAKE_SECRET -- go")
    log = env.home / "refine" / "gear-s.log"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert stat.S_IMODE((env.home / "refine").stat().st_mode) == 0o700
    body = log.read_text()
    assert "FAKE_SECRET=" in body and CANARY not in body and "a1B2c3D4e5" not in body


async def test_gateway_env_names_are_refused(env):
    assert "never passed" in await env.run("run --yes --env K3CODE_GATEWAY_SOCKET -- go")
    assert "not a valid" in await env.run("run --yes --env 'A=b' -- go")


async def test_missing_gear_refuses_a_confirmed_run_with_install_text(env, monkeypatch):
    _without_gear(env, monkeypatch)
    text = await env.run("run --yes --branch gear/m -- go")
    assert "npm install -g rsi-gear" in text and not env.npm_marker.exists()
    assert _branches(env.repo) == ["main"]


async def test_timeout_kills_only_the_child_it_started(env):
    sibling = subprocess.Popen(["sleep", "300"])
    pidfile = env.tmp / "grandchild.pid"
    try:
        text = await env.run(f"run --yes --branch gear/t --timeout 1 -- hang {pidfile}")
        assert "timed out" in text
        body = (env.home / "refine" / "gear-t.log").read_text()
        assert "timed out" in body
        grandchild = int(pidfile.read_text())
        for _ in range(50):  # the group is SIGKILLed; give the kernel a moment to reap
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.1)
        else:
            pytest.fail("the child's own process group survived the timeout")
        assert sibling.poll() is None  # an unrelated process is not touched
    finally:
        sibling.kill()
        sibling.wait()


# ── /refine report ──


async def test_report_shows_the_log_tail_and_diff_stat(env):
    await env.run("run --yes --branch gear/r -- go")
    text = await env.run("report gear/r")
    assert "gear/r" in text and "args=refine go" in text and "exit code 0" in text
    assert "README.md | 1 +" in text and "untracked: refined.txt" in text


async def test_report_without_a_branch_uses_the_latest_run(env):
    await env.run("run --yes --branch gear/first -- go")
    await env.run("run --yes --branch gear/second -- go")
    assert "gear/second" in await env.run("report")


async def test_report_tails_the_last_40_lines(env):
    await env.run("run --yes --branch gear/long -- go")
    log = env.home / "refine" / "gear-long.log"
    log.write_text("".join(f"line {n}\n" for n in range(100)))
    text = await env.run("report gear/long")
    assert "line 99" in text and "line 60" in text and "line 59" not in text


async def test_report_after_the_branch_has_commits_still_diffs_against_the_base(env):
    await env.run("run --yes --branch gear/c -- go")
    wt = env.home / "refine" / "worktrees" / "gear-c"
    _git(wt, "add", "-A")
    _git(wt, "commit", "-m", "gear change")
    text = await env.run("report gear/c")
    assert "2 files changed" in text and "README.md" in text and "refined.txt" in text


async def test_report_for_an_unknown_branch_or_before_any_run(env):
    assert "no refine run" in (await env.run("report")).lower()
    assert "no refine run" in (await env.run("report gear/nope")).lower()
    assert "no refine run" in (await env.run("report ../../etc/passwd")).lower()


def test_git_calls_run_without_hooks_and_without_secrets(monkeypatch) -> None:
    """A repo's own hooks/fsmonitor must not run with the daemon's environment (provider keys)."""
    seen: dict[str, object] = {}

    def fake_run(argv, **kw):  # noqa: ANN001
        seen["argv"], seen["env"] = argv, kw["env"]
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setenv("K3CODE_API_KEY", "canary-key")
    monkeypatch.setattr(refine.subprocess, "run", fake_run)
    refine._git(".", "status")
    assert "core.hooksPath=/dev/null" in " ".join(seen["argv"]) or "hooksPath" in " ".join(seen["argv"])
    assert "K3CODE_API_KEY" not in seen["env"]
