"""Lingering (``loginctl``) helpers in ``k3code.service``: the user runs ``loginctl enable-linger`` themselves, k3code
only reads the state and prints the command."""

from __future__ import annotations

import subprocess
from pathlib import Path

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
