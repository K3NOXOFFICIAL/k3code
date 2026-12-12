"""/refine: the optional external `gear` CLI, run on a dedicated branch. Every test uses a FAKE gear script that comes
first on PATH inside tmp_path; the real gear is never installed, downloaded or run, and nothing touches the network."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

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
    monkeypatch.setenv("PATH", str(env.tmp / "bin"))  # only the fake npm: gear is truly missing


# ── registration + /refine status ──


def test_refine_is_registered():
    assert isinstance(build_registry().get("refine"), RefineCommand)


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
