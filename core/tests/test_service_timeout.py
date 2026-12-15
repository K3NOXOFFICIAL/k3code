"""Every ``systemctl --user`` call is bounded: a user manager that hangs is "unreachable", never a stuck command."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from k3code import service
from k3code.cli import cli


def _ok(args, **kwargs):
    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


def _hang(args, **kwargs):
    raise subprocess.TimeoutExpired(args, kwargs.get("timeout", 0))


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("show-environment",), service.SYSTEMCTL_TIMEOUT_S),
        (("is-active", "k3code.service"), service.SYSTEMCTL_TIMEOUT_S),
        (("daemon-reload",), service.SYSTEMCTL_TIMEOUT_S),
        (("reset-failed", "k3code.service"), service.SYSTEMCTL_TIMEOUT_S),
        (("restart", "k3code.service"), service.SYSTEMCTL_JOB_TIMEOUT_S),
        (("enable", "--now", "k3code.service"), service.SYSTEMCTL_JOB_TIMEOUT_S),
        (("disable", "--now", "k3code.service"), service.SYSTEMCTL_JOB_TIMEOUT_S),
        (("stop", "k3code-recover.service"), service.SYSTEMCTL_JOB_TIMEOUT_S),
    ],
)
def test_systemctl_passes_a_timeout(monkeypatch, args, expected) -> None:
    seen: dict = {}

    def run(a, **kwargs):
        seen.update(kwargs)
        return _ok(a)

    monkeypatch.setattr(service.subprocess, "run", run)
    service._systemctl(*args)
    assert seen["timeout"] == expected


def test_timeout_raises_service_error_naming_verb_and_seconds(monkeypatch) -> None:
    monkeypatch.setattr(service.subprocess, "run", _hang)
    with pytest.raises(service.ServiceError, match=r"did not answer within 15 s.*show-environment"):
        service._systemctl("show-environment")


def test_manager_reachable_false_on_timeout(monkeypatch) -> None:
    monkeypatch.setattr(service.subprocess, "run", _hang)
    assert service.manager_reachable() is False


def test_active_state_unreachable_on_timeout(monkeypatch) -> None:
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(service.subprocess, "run", _hang)
    assert service.active_state() == "unreachable"


def test_install_with_hung_manager_writes_nothing(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(service.subprocess, "run", _hang)
    with pytest.raises(service.ServiceError, match="not reachable"):
        service.install()
    assert not service.unit_path().exists()


def test_install_stops_after_a_hung_daemon_reload(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl")
    verbs: list[str] = []

    def run(args, **kwargs):
        if args[:1] == ["systemctl"]:
            verbs.append(args[2])
            if args[2] == "daemon-reload":
                raise subprocess.TimeoutExpired(args, 15)
        return _ok(args)

    monkeypatch.setattr(service.subprocess, "run", run)
    out = service.install()
    assert any("daemon-reload: failed:" in line for line in out)
    assert "enable" not in verbs


def test_uninstall_with_hung_manager_still_removes_units(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    service.unit_dir().mkdir(parents=True)
    service.unit_path().write_text("x")
    service.recover_unit_path().write_text("y")
    monkeypatch.setattr(service.subprocess, "run", _hang)
    out = service.uninstall()
    assert not service.unit_path().exists()
    assert not service.recover_unit_path().exists()
    assert sum("failed:" in line for line in out) == 3


def test_restart_raises_and_cli_has_no_traceback(monkeypatch) -> None:
    monkeypatch.setattr(service.subprocess, "run", _hang)
    with pytest.raises(service.ServiceError):
        service.restart()
    r = CliRunner().invoke(cli, ["service", "restart"])
    assert r.exit_code != 0
    assert "did not answer" in r.output
    assert r.exception is None or isinstance(r.exception, SystemExit)


def test_service_status_reports_unreachable(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    service.unit_dir().mkdir(parents=True)
    service.unit_path().write_text("x")
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(service.subprocess, "run", _hang)
    r = CliRunner().invoke(cli, ["service", "status"])
    assert r.exit_code == 0
    assert "state: unreachable" in r.output
