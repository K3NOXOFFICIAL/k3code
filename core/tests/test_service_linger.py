"""Lingering (``loginctl``) helpers in ``k3code.service``: the user runs ``loginctl enable-linger`` themselves, k3code
only reads the state and prints the command."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from k3code import service


def _runner(stdout: str = "", returncode: int = 0, seen: list | None = None):
    def run(args, **kwargs):
        if seen is not None:
            seen.append((list(args), kwargs))
        return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr="")

    return run


def test_linger_command_is_the_exact_one_liner() -> None:
    assert service.linger_command("keno") == "loginctl enable-linger keno"


def test_linger_enabled_reads_the_property_with_an_argument_list() -> None:
    seen: list = []
    assert service.linger_enabled("keno", runner=_runner("Linger=yes\n", seen=seen)) is True
    assert seen[0][0] == ["loginctl", "show-user", "keno", "--property=Linger"]
    assert seen[0][1].get("shell") is not True
    assert service.linger_enabled("keno", runner=_runner("Linger=no\n")) is False


def test_linger_enabled_is_none_when_it_cannot_tell() -> None:
    def missing(args, **kwargs):
        raise FileNotFoundError("loginctl")

    def hung(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 5)

    assert service.linger_enabled("keno", runner=missing) is None
    assert service.linger_enabled("keno", runner=hung) is None
    assert service.linger_enabled("keno", runner=_runner("", returncode=1)) is None
    assert service.linger_enabled("keno", runner=_runner("garbage\n")) is None


def test_status_warns_with_the_command_when_lingering_is_off(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    service.unit_path().parent.mkdir(parents=True)
    service.unit_path().write_text("[Service]\n")
    monkeypatch.setattr(service, "active_state", lambda: "active")
    monkeypatch.setattr(service.getpass, "getuser", lambda: "keno")
    monkeypatch.setattr(service, "linger_enabled", lambda user, runner=None: False)
    out = "\n".join(service.status())
    assert "warning" in out.lower() and "loginctl enable-linger keno" in out
    monkeypatch.setattr(service, "linger_enabled", lambda user, runner=None: True)
    assert "enable-linger" not in "\n".join(service.status())


def test_install_warns_with_the_command_when_lingering_is_off(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(service, "systemd_available", lambda: True)
    monkeypatch.setattr(service, "manager_reachable", lambda: True)
    monkeypatch.setattr(service, "_systemctl", lambda *a: subprocess.CompletedProcess(a, 0, stdout="", stderr=""))
    monkeypatch.setattr(service.getpass, "getuser", lambda: "keno")
    monkeypatch.setattr(service, "linger_enabled", lambda user, runner=None: False)
    out = "\n".join(service.install())
    assert "warning" in out.lower() and "loginctl enable-linger keno" in out
    monkeypatch.setattr(service, "linger_enabled", lambda user, runner=None: True)
    assert "enable-linger" not in "\n".join(service.install())


def test_daemon_reachable_is_false_without_a_socket_and_true_with_a_listener(tmp_path: Path) -> None:
    import socket

    sock = tmp_path / "g.sock"
    assert service.daemon_reachable(sock) is False
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(sock))
    server.listen(1)
    try:
        assert service.daemon_reachable(sock) is True
    finally:
        server.close()


def _prereq(monkeypatch, tmp_path: Path, *, reachable: bool, installed: bool, linger: bool | None) -> list[str]:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(service, "daemon_reachable", lambda sock=None: reachable)
    monkeypatch.setattr(service, "is_installed", lambda: installed)
    monkeypatch.setattr(service.getpass, "getuser", lambda: "keno")
    monkeypatch.setattr(service, "linger_enabled", lambda user, runner=None: linger)
    return service.jobs_prereq_warnings()


def test_jobs_prereq_warnings_is_empty_when_the_daemon_runs_and_lingering_is_on(monkeypatch, tmp_path) -> None:
    assert _prereq(monkeypatch, tmp_path, reachable=True, installed=True, linger=True) == []
    assert _prereq(monkeypatch, tmp_path, reachable=True, installed=True, linger=None) == []  # cannot tell: silent


def test_jobs_prereq_warnings_names_the_daemon_fix_by_install_state(monkeypatch, tmp_path) -> None:
    not_installed = _prereq(monkeypatch, tmp_path, reachable=False, installed=False, linger=True)
    assert len(not_installed) == 1 and "k3code service install" in not_installed[0]
    installed = _prereq(monkeypatch, tmp_path, reachable=False, installed=True, linger=True)
    assert len(installed) == 1 and "systemctl --user start k3code" in installed[0]


def test_jobs_prereq_warnings_adds_the_linger_command(monkeypatch, tmp_path) -> None:
    warnings = _prereq(monkeypatch, tmp_path, reachable=False, installed=False, linger=False)
    assert len(warnings) == 2
    assert "loginctl enable-linger keno" in warnings[1]


def test_jobs_prereq_warnings_without_the_probe_trusts_the_installed_unit(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(service, "daemon_reachable", lambda sock=None: pytest.fail("the socket must not be tried"))
    monkeypatch.setattr(service, "linger_enabled", lambda user, runner=None: True)
    monkeypatch.setattr(service, "is_installed", lambda: True)
    assert service.jobs_prereq_warnings("keno", probe_daemon=False) == []
    monkeypatch.setattr(service, "is_installed", lambda: False)
    assert "k3code service install" in service.jobs_prereq_warnings("keno", probe_daemon=False)[0]
