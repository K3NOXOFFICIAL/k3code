"""The systemd user units: the repo copies are the rendered templates, the daemon runs with the user's umask, the
recovery unit is hardened like the daemon, and ``service uninstall`` removes both units."""

from __future__ import annotations

import subprocess
from pathlib import Path

from k3code import service

REPO = Path(__file__).resolve().parents[2]
HARDENING = ("NoNewPrivileges=yes", "RestrictSUIDSGID=yes", "LockPersonality=yes", "RestrictRealtime=yes")


def directives(text: str) -> dict[str, str]:
    return dict(ln.split("=", 1) for ln in text.splitlines() if "=" in ln and not ln.startswith("#"))


def test_repo_units_are_the_rendered_templates() -> None:
    main_repo = (REPO / "install" / "systemd" / "k3code.service").read_text()
    recover_repo = (REPO / "install" / "systemd" / "k3code-recover.service").read_text()
    assert main_repo == service.render_unit(service.DEFAULT_EXEC_START)
    assert recover_repo == service.render_recover_unit()


def test_the_daemon_writes_with_the_users_umask() -> None:
    # UMask=0077 made every project file a tool wrote 0600 and every new directory 0700
    assert directives(service.render_unit("/usr/bin/k3code daemon"))["UMask"] == "0022"


def test_the_recovery_unit_is_hardened_like_the_daemon() -> None:
    main = service.render_unit("/usr/bin/k3code daemon")
    recover = service.render_recover_unit()
    for line in HARDENING:
        assert line in main.splitlines() and line in recover.splitlines(), line
    d = directives(recover)
    assert d["UMask"] == "0022"
    assert "MemoryMax" in d and "TasksMax" in d


def test_uninstall_stops_and_removes_the_recovery_unit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    calls: list[tuple[str, ...]] = []

    def fake(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(service, "_systemctl", fake)
    service.install()
    calls.clear()
    out = service.uninstall()
    assert not service.unit_path().exists() and not service.recover_unit_path().exists()
    # a sleeping recovery unit would start the daemon again after the uninstall: it is stopped first
    stop = calls.index(("stop", service.RECOVER_UNIT_NAME))
    assert stop < calls.index(("disable", "--now", service.UNIT_NAME))
    assert calls[-1] == ("daemon-reload",)
    assert f"removed {service.unit_path()}" in out and f"removed {service.recover_unit_path()}" in out
    assert any(service.RECOVER_UNIT_NAME in step for step in service.uninstall(dry_run=True))


def test_uninstall_tolerates_a_unit_file_gone_between_check_and_unlink(tmp_path: Path, monkeypatch) -> None:
    """A unit file removed between the exists() check and the unlink (another process, or a partial uninstall)
    must not abort the uninstall: the FileNotFoundError is suppressed and the uninstall goes on. The
    file is removed while the stop/disable runs, and Path.exists is made to still report it (the race window),
    so the old exists()+unlink() would unlink a file that is already gone."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    calls: list[tuple[str, ...]] = []
    gone = set()

    def fake(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        # the unit files vanish while the stop/disable runs (the race the old exists()+unlink() hit)
        service.unit_path().unlink(missing_ok=True)
        service.recover_unit_path().unlink(missing_ok=True)
        gone.add(str(service.unit_path()))
        gone.add(str(service.recover_unit_path()))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(service, "_systemctl", fake)
    service.install()
    # report the unit files as present even though they are gone (the exists()->unlink() race window)
    real_exists = Path.exists

    def lying_exists(self: Path) -> bool:
        return True if str(self) in gone else real_exists(self)

    monkeypatch.setattr(Path, "exists", lying_exists)
    service.uninstall()  # must not raise; the daemon-reload still runs
    assert ("daemon-reload",) in calls


def test_install_dry_run_prints_every_unit_it_would_write(tmp_path: Path, monkeypatch) -> None:
    from click.testing import CliRunner

    from k3code.cli import cli

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    r = CliRunner().invoke(cli, ["service", "install", "--dry-run"])
    assert r.exit_code == 0, r.output
    # both unit texts, not only their names in the step list
    assert service.render_unit() in r.output
    assert service.render_recover_unit() in r.output
    assert f"unit file {service.recover_unit_path()}:" in r.output
    assert not service.unit_path().exists() and not service.recover_unit_path().exists()


def test_the_second_daemon_hint_names_commands_that_exist(monkeypatch) -> None:
    # #106: the hint sent users to `k3code service restart`, which did not exist ("No such command", rc 2)
    import logging
    import re

    from click.testing import CliRunner

    from k3code import daemon
    from k3code.cli import cli

    async def taken() -> None:
        raise daemon.DaemonAlreadyRunning("another k3code daemon is already running (/run/gateway.sock)")

    monkeypatch.setattr(daemon, "run_daemon", taken)
    monkeypatch.setattr(logging, "basicConfig", lambda **_: None)  # keep the test's log handlers
    r = CliRunner().invoke(cli, ["daemon"])
    assert r.exit_code == 75, r.output
    named = re.findall(r"`k3code ([^`]+)`", r.stderr)
    assert "service restart" in named, r.stderr
    for command in named:
        h = CliRunner().invoke(cli, [*command.split(), "--help"])
        assert h.exit_code == 0, f"`k3code {command}`: {h.output}"


def test_service_restart_resets_the_start_limit_and_reports_failure(monkeypatch) -> None:
    from click.testing import CliRunner

    from k3code.cli import cli

    calls: list[tuple[str, ...]] = []
    rc = {"restart": 0}

    def fake(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, rc.get(args[0], 0), "", "start-limit-hit")

    monkeypatch.setattr(service, "_systemctl", fake)
    r = CliRunner().invoke(cli, ["service", "restart"])
    assert r.exit_code == 0, r.output
    assert calls == [("reset-failed", service.UNIT_NAME), ("restart", service.UNIT_NAME)]
    rc["restart"] = 1
    r = CliRunner().invoke(cli, ["service", "restart"])
    assert r.exit_code == 1 and "start-limit-hit" in r.output, r.output


def environment_file(unit: str) -> str:
    (line,) = (ln for ln in unit.splitlines() if ln.startswith("EnvironmentFile="))
    return line.removeprefix("EnvironmentFile=-")


def test_the_unit_reads_the_env_file_the_wizard_writes_when_xdg_config_home_is_set(tmp_path: Path, monkeypatch) -> None:
    from k3code.setup.state import set_env_var

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    written = set_env_var("OMNIROUTE_API_KEY", "fake-" + "key")
    # the unit used to hard-code %h/.config/k3code/env, so the daemon never saw a key stored under $XDG_CONFIG_HOME
    assert written == tmp_path / "xdg" / "k3code" / "env"
    assert environment_file(service.render_unit()) == str(written)


def test_the_unit_keeps_the_portable_env_file_path_when_it_is_the_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert environment_file(service.render_unit()) == "%h/.config/k3code/env"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home" / ".config"))  # set, but the same place
    assert environment_file(service.render_unit()) == "%h/.config/k3code/env"


def test_the_env_file_path_in_the_unit_is_absolute_unquoted_and_escapes_percent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # systemd rejects a quoted EnvironmentFile= path as "not absolute"; a space needs no quoting, a % is a specifier
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "my 100% cfg"))
    assert environment_file(service.render_unit()) == f"{tmp_path}/my 100%% cfg/k3code/env"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative-cfg")
    assert environment_file(service.render_unit()) == f"{tmp_path}/relative-cfg/k3code/env"


def test_an_explicit_exec_start_keeps_the_default_env_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert environment_file(service.render_unit("/usr/bin/k3code daemon")) == "%h/.config/k3code/env"


def test_the_unit_start_limit_matches_the_daemon_restart_storm_guard() -> None:
    from k3code import daemon

    text = service.render_unit(service.DEFAULT_EXEC_START)
    d = directives(text)
    assert d["Restart"] == "always"
    assert d["StartLimitIntervalSec"] == str(int(daemon.RESTART_WINDOW_S)) == "600"
    # systemd gives up one start after the guard turned safe mode on (the guard fires above RESTART_LIMIT)
    assert d["StartLimitBurst"] == str(daemon.RESTART_LIMIT + 1) == "6"
    assert "restart-storm guard" in text  # the numbers are explained in the unit itself
