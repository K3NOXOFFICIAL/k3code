"""The sandbox off switch: ``K3CODE_SANDBOX`` / ``--no-sandbox`` / the user's ``sandbox.enabled``. Off, k3code works
without bubblewrap: nothing is refused or forced to ask for want of it, and everything runs on the host."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from k3code.agent.loop import UNATTENDED_BWRAP_REFUSAL
from k3code.permissions import PermissionMode
from k3code.providers.types import Message, ToolCall
from k3code.reliability import sandbox


@pytest.fixture
def k3home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "k3home"
    home.mkdir()
    monkeypatch.setenv("K3CODE_HOME", str(home))
    monkeypatch.delenv("K3CODE_SANDBOX", raising=False)
    return home


def _user_config(k3home: Path, enabled: object) -> None:
    (k3home / "config.yaml").write_text(yaml.safe_dump({"sandbox": {"enabled": enabled}}))


# ── resolution and precedence ──


def test_the_sandbox_is_on_by_default(k3home):
    assert sandbox.disabled() is False
    assert sandbox.should_sandbox(PermissionMode.AUTO, background=False) is True


@pytest.mark.parametrize("enabled", [False, "off", "Off", "false", "no", "0"])
def test_the_user_config_switches_it_off(k3home, enabled):
    _user_config(k3home, enabled)
    assert sandbox.disabled() is True


def test_unquoted_yaml_off_is_false(k3home):
    (k3home / "config.yaml").write_text("sandbox:\n  enabled: off\n")
    assert sandbox.disabled() is True


@pytest.mark.parametrize("enabled", [True, "on", "maybe", 0])
def test_anything_else_keeps_it_on(k3home, enabled):
    _user_config(k3home, enabled)
    assert sandbox.disabled() is False


def test_the_environment_wins_over_the_config(k3home, monkeypatch):
    _user_config(k3home, True)
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    assert sandbox.disabled() is True
    _user_config(k3home, False)
    monkeypatch.setenv("K3CODE_SANDBOX", "on")
    assert sandbox.disabled() is False


def test_a_project_config_cannot_switch_it_off(k3home, tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / ".k3code").mkdir(parents=True)
    (project / ".k3code" / "config.yaml").write_text(yaml.safe_dump({"sandbox": {"enabled": False}}))
    (project / "k3code.yaml").write_text(yaml.safe_dump({"sandbox": {"enabled": False}}))
    monkeypatch.chdir(project)
    assert sandbox.disabled() is False


def test_no_sandbox_flag_sets_the_environment_without_overriding_it(k3home, monkeypatch):
    from k3code.cli import _no_sandbox

    _no_sandbox(False)
    assert sandbox.disabled() is False
    monkeypatch.setenv("K3CODE_SANDBOX", "on")
    _no_sandbox(True)
    assert sandbox.disabled() is False  # the environment wins over the flag
    monkeypatch.delenv("K3CODE_SANDBOX")
    _no_sandbox(True)
    assert sandbox.disabled() is True


# ── off: the host, never a refusal ──


@pytest.fixture
def off_without_bwrap(k3home, monkeypatch):
    """The sandbox switched off on a host where bwrap is unusable."""
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    monkeypatch.setattr(sandbox, "usable", lambda: False)


@pytest.mark.parametrize("mode", [PermissionMode.AUTO, PermissionMode.YOLO])
def test_off_nothing_is_sandboxed(off_without_bwrap, mode):
    assert sandbox.should_sandbox(mode, background=False) is False
    assert sandbox.should_sandbox(mode, background=True) is False
    assert sandbox.should_sandbox(mode, background=False, unattended=True) is False


async def test_off_unattended_commands_run_on_the_host(off_without_bwrap, tmp_path):
    assert sandbox.unattended_prefix(tmp_path) == []
    proc = await sandbox.spawn_unattended_shell("echo on-the-host", cwd=tmp_path)
    out, _ = await proc.communicate()
    assert proc.returncode == 0 and out.decode().strip() == "on-the-host"


def test_on_without_bwrap_the_refusal_names_the_off_switch(k3home, monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "usable", lambda: False)
    with pytest.raises(sandbox.SandboxUnavailable, match="--no-sandbox"):
        sandbox.unattended_prefix(tmp_path)
    assert "K3CODE_SANDBOX=off" in UNATTENDED_BWRAP_REFUSAL


async def test_off_fanout_preflight_does_not_need_bwrap(off_without_bwrap, tmp_path):
    from k3code.autonomy.fanout import preflight

    assert await preflight(tmp_path, "", detected=False) == ""


def test_doctor_reports_the_sandbox_off(off_without_bwrap):
    from k3code import doctor

    chk = doctor.check_sandbox()
    assert "off by your choice" in chk.detail


# ── the agent loop ──


class _Router:
    chain: list = []


class _No:
    allowed, reason, choice = False, "", "deny"


def _loop(tmp_path: Path, monkeypatch, mode: str, *, usable: bool, background: bool = False):
    """A loop in a project (not $HOME); bash never runs, approvals are recorded and denied."""
    from k3code.agent.loop import AgentLoop

    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sandbox, "usable", lambda: usable)
    monkeypatch.setattr(sandbox, "build_argv", lambda cwd, *a, **k: ["/usr/bin/env"])
    loop = AgentLoop(_Router(), system_prompt="x", cwd=project, permission_mode=mode, session="s1")  # type: ignore[arg-type]
    loop.background = background
    asked: list[Any] = []
    ran: list[dict] = []
    told: list[bool] = []

    async def approve(name, args, decision):
        asked.append(decision)
        return _No()

    async def run(args, **kw):
        ran.append({**args, "sandbox": kw.get("sandbox")})
        return {"ok": True}

    loop.approval_callback = approve
    loop.on_unsandboxed = lambda: told.append(True)
    spec, _ = loop.tools.get("bash")
    loop.tools._tools["bash"] = (spec, run)
    loop.turn_messages = [Message(role="user", content="run it")]
    return loop, asked, ran, told


def _bash(command: str, id: str = "c1") -> ToolCall:
    return ToolCall(id=id, name="bash", arguments={"command": command})


async def test_off_auto_mode_asks_a_person_for_what_only_auto_mode_allows(k3home, tmp_path, monkeypatch):
    """Auto mode allows what the sandbox would contain. Off, the command would run on the host, so a human
    approves it (as for an unusable bwrap); the session is told once."""
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    loop, asked, ran, told = _loop(tmp_path, monkeypatch, "auto", usable=False)
    out = await loop._execute_tool(_bash("python3 x.py"))
    await loop._execute_tool(_bash("python3 y.py", id="c2"))
    assert "error" in out and not ran and len(asked) == 2 and told == [True]
    assert asked[0].needs_human and "sandbox is off" in asked[0].message
    assert loop._sandbox_argv() is None


async def test_off_yolo_runs_on_the_host_without_an_ask_and_says_so_once(k3home, tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    loop, asked, ran, told = _loop(tmp_path, monkeypatch, "yolo", usable=False)
    assert await loop._execute_tool(_bash("echo one")) == {"ok": True}
    assert await loop._execute_tool(_bash("echo two", id="c2")) == {"ok": True}
    assert not asked and len(ran) == 2 and told == [True]
    assert loop._sandbox_argv() is None


async def test_off_an_unattended_session_is_not_refused(k3home, tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    loop, _, _, _ = _loop(tmp_path, monkeypatch, "auto", usable=False, background=True)
    assert loop._unattended_refusal() is None
    assert loop._sandbox_argv() is None


async def test_off_a_sandbox_only_allow_becomes_an_ask(k3home, tmp_path, monkeypatch):
    """`pytest` is allowed in accept-edits only inside the sandbox. bwrap works here, but the user switched the
    sandbox off: it is not contained, so a person approves it."""
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    loop, asked, ran, _ = _loop(tmp_path, monkeypatch, "accept-edits", usable=True)
    assert loop._can_contain() is False
    out = await loop._execute_tool(_bash("pytest -q"))
    assert not ran and len(asked) == 1 and "sandbox is off" in asked[0].message
    assert "error" in out


async def test_on_a_sandbox_only_allow_runs_contained(k3home, tmp_path, monkeypatch):
    loop, asked, ran, _ = _loop(tmp_path, monkeypatch, "accept-edits", usable=True)
    assert await loop._execute_tool(_bash("pytest -q")) == {"ok": True}
    assert not asked and ran and ran[0]["sandbox"]


async def test_off_an_unattended_sandbox_only_allow_is_refused_not_asked(k3home, tmp_path, monkeypatch):
    """Nobody can approve it: refuse, never wait on a callback and never let a hook's approve run it on the host."""
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    loop, asked, ran, _ = _loop(tmp_path, monkeypatch, "accept-edits", usable=True, background=True)
    out = await loop._execute_tool(_bash("pytest -q"))
    assert "nobody can approve" in out["error"] and not asked and not ran


async def test_off_an_unattended_auto_only_allow_is_refused_not_asked(k3home, tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    loop, asked, ran, _ = _loop(tmp_path, monkeypatch, "auto", usable=False, background=True)
    out = await loop._execute_tool(_bash("python3 x.py"))
    assert "nobody can approve" in out["error"] and not asked and not ran


async def test_off_a_sandbox_only_ask_needs_a_human_so_a_hook_cannot_approve_it(k3home, tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    loop, asked, _, _ = _loop(tmp_path, monkeypatch, "accept-edits", usable=True)
    await loop._execute_tool(_bash("pytest -q"))
    assert asked and asked[0].needs_human
