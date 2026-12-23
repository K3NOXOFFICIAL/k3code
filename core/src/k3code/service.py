"""``k3code service install|uninstall|status|restart``: manage the systemd *user* unit for the daemon."""

from __future__ import annotations

import contextlib
import getpass
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from k3code import daemon, paths
from k3code.setup.state import env_file_path

UNIT_NAME = "k3code.service"
RECOVER_UNIT_NAME = "k3code-recover.service"

#: systemd's start budget is aligned with the daemon's own restart-storm guard: the guard enters safe mode on the
#: start that exceeds RESTART_LIMIT within RESTART_WINDOW_S, and systemd gives up one start later, so safe mode is
#: already in place when systemd stops restarting the daemon.
START_LIMIT_INTERVAL_S = int(daemon.RESTART_WINDOW_S)
START_LIMIT_BURST = daemon.RESTART_LIMIT + 1
#: After systemd gave up (start limit hit), the recovery unit waits this long, then starts the daemon again.
RECOVER_COOLDOWN_S = 1800

#: Canonical unit text; ``install/systemd/k3code.service`` is this with the default ExecStart.
UNIT_TEMPLATE = """\
[Unit]
Description=k3code daemon (keeps coding-agent sessions running 24/7)
# No After/Wants=network-online.target: the user manager has no such target; the daemon's netwatch waits for the
# network itself.
# Start limit = the daemon's restart-storm guard (more than 5 starts in 10 minutes turn on safe mode, which pauses
# background work and jobs): systemd allows one start more (6 in 600 s) before it gives up, so safe mode is already on
# when it does. Restart=always below keeps restarting until then.
StartLimitIntervalSec={start_interval}
StartLimitBurst={start_burst}
OnFailure={recover_unit}

[Service]
Type=notify
NotifyAccess=main
ExecStart={exec_start}
Restart=always
RestartSec=5
WatchdogSec=120
Nice=5
IOSchedulingClass=idle
MemoryHigh=2G
MemoryMax=4G
TasksMax=512
LimitNOFILE=65536
# The user's usual umask: files the tools write into a project are 0644 like any other. k3code makes its own state
# (sessions, journals, the token) 0600/0700 itself and does not rely on this.
UMask=0022
NoNewPrivileges=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictRealtime=yes
# Deliberately no ProtectHome/ProtectSystem/PrivateTmp/PrivateNetwork: the daemon runs bubblewrap and the user's tools.
Environment=K3CODE_LOG_LEVEL=INFO
{extra_env}# Provider API keys (K3CODE_API_KEY=..., OMNIROUTE_API_KEY=...) go here, chmod 600:
EnvironmentFile=-{env_file}

[Install]
WantedBy=default.target
"""

#: Runs when systemd gave up on the daemon: a cooldown, then reset the failed state and start it again.
RECOVER_TEMPLATE = """\
[Unit]
Description=Recover the k3code daemon after systemd stopped restarting it (start limit hit)

[Service]
Type=oneshot
TimeoutStartSec=infinity
ExecStart=/bin/sh -c 'sleep {cooldown} && systemctl --user reset-failed {unit} && systemctl --user start {unit}'
MemoryMax=64M
TasksMax=16
UMask=0022
NoNewPrivileges=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictRealtime=yes
"""

DEFAULT_EXEC_START = "%h/.local/share/k3code/current/venv/bin/k3code daemon"
DEFAULT_ENV_FILE = "%h/.config/k3code/env"


def _unit_quote(text: str) -> str:
    """``%`` is a specifier in unit files; a path with spaces needs quotes."""
    text = text.replace("%", "%%")
    return f'"{text}"' if " " in text else text


def default_exec_start() -> str:
    """Absolute ExecStart for this install: ``<data>/current/venv/bin/k3code`` (stable across updates, which only
    repoint ``current``), else the ``k3code`` on PATH, else this interpreter (a dev checkout without an install)."""
    stable = paths.data_dir() / "current" / "venv" / "bin" / "k3code"
    if stable.exists():
        return f"{_unit_quote(str(stable))} daemon"
    exe = shutil.which("k3code")
    if exe:
        return f"{_unit_quote(exe)} daemon"
    return f"{_unit_quote(sys.executable)} -m k3code.cli daemon"


def default_extra_env() -> str:
    """``Environment=`` lines for K3CODE_DATA / K3CODE_HOME, only when they differ from the defaults (the unit would
    otherwise read a different tree than the shell that installed it)."""
    defaults = {
        "K3CODE_DATA": Path.home() / ".local" / "share" / "k3code",
        "K3CODE_HOME": Path.home() / ".k3code",
    }
    actual = {"K3CODE_DATA": paths.data_dir(), "K3CODE_HOME": paths.home()}
    return "".join(
        f'Environment="{name}={str(actual[name]).replace("%", "%%")}"\n'
        for name in defaults
        if actual[name] != defaults[name]
    )


def default_env_file() -> str:
    """The ``EnvironmentFile=`` path: where the setup wizard stores provider keys (``$XDG_CONFIG_HOME/k3code/env``),
    spelled ``%h/.config/k3code/env`` when that is the default location. The unit is a different process tree that
    never sees the shell's XDG_CONFIG_HOME, so a non-default location has to be written into it. systemd takes the
    path unquoted (a quoted one is "not absolute"), so only ``%``, which is a specifier, is escaped."""
    path = env_file_path()
    if path == Path.home() / ".config" / "k3code" / "env":
        return DEFAULT_ENV_FILE
    return str(path.absolute()).replace("%", "%%")


def render_unit(exec_start: str | None = None) -> str:
    """The unit text. An explicit ``exec_start`` is used as given, with no K3CODE_DATA / K3CODE_HOME lines and the
    default env file."""
    return UNIT_TEMPLATE.format(
        exec_start=exec_start or default_exec_start(),
        extra_env="" if exec_start else default_extra_env(),
        env_file=DEFAULT_ENV_FILE if exec_start else default_env_file(),
        start_interval=START_LIMIT_INTERVAL_S,
        start_burst=START_LIMIT_BURST,
        recover_unit=RECOVER_UNIT_NAME,
    )


def render_recover_unit() -> str:
    return RECOVER_TEMPLATE.format(cooldown=RECOVER_COOLDOWN_S, unit=UNIT_NAME)


def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def unit_path() -> Path:
    return unit_dir() / UNIT_NAME


def recover_unit_path() -> Path:
    return unit_dir() / RECOVER_UNIT_NAME


class ServiceError(RuntimeError):
    """systemd refused, is not there, or did not answer: the message says which."""


def systemd_available() -> bool:
    return shutil.which("systemctl") is not None


#: Seconds a query or quick ``systemctl --user`` call may take (``show-environment``, ``is-active``, ``reset-failed``,
#: ``daemon-reload``) before the manager counts as not answering.
SYSTEMCTL_TIMEOUT_S = 15
#: Verbs that wait for the unit's job. The unit is ``Type=notify`` with no ``TimeoutStartSec``/``TimeoutStopSec``, so
#: systemd's 90 s defaults apply to each; a healthy but slow restart must not be cut off at 15 s (the update would roll
#: back). 2 x 90 s plus margin: still bounded.
SYSTEMCTL_JOB_TIMEOUT_S = 200
_JOB_VERBS = frozenset({"restart", "enable", "disable", "stop"})


def _systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    timeout = SYSTEMCTL_JOB_TIMEOUT_S if args and args[0] in _JOB_VERBS else SYSTEMCTL_TIMEOUT_S
    try:
        return subprocess.run(
            ["systemctl", "--user", *args], capture_output=True, text=True, check=False, timeout=timeout
        )
    except FileNotFoundError:
        raise ServiceError("systemd user manager not available (no systemctl)") from None
    except subprocess.TimeoutExpired as e:
        raise ServiceError(
            f"systemd user manager did not answer within {e.timeout:g} s (systemctl --user {' '.join(args)})"
        ) from None


def linger_command(user: str) -> str:
    """The command that keeps the user's units running after logout. k3code never runs it (it needs sudo): it is
    only printed."""
    return f"loginctl enable-linger {user}"


def linger_enabled(user: str, runner: Callable[..., subprocess.CompletedProcess[str]] | None = None) -> bool | None:
    """Whether lingering is on for ``user``; ``None`` when that cannot be told (no ``loginctl``, it failed or hung, or
    it answered something else). ``runner`` replaces ``subprocess.run`` in tests."""
    run = runner or subprocess.run
    try:
        r = run(
            ["loginctl", "show-user", user, "--property=Linger"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return {"yes": True, "no": False}.get(r.stdout.strip().partition("=")[2])


def linger_warning(user: str) -> str:
    return (
        "WARNING: lingering is off, so the daemon stops at logout. "
        f"Run (needs sudo; k3code never runs it): {linger_command(user)}"
    )


def daemon_reachable(sock: Path | None = None) -> bool:
    """True when something listens on the daemon's gateway socket (the systemd unit or a hand-started daemon)."""
    import socket

    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(2)
        try:
            probe.connect(str(sock or daemon.socket_path()))
        except OSError:
            return False
    return True


def jobs_prereq_warnings(user: str | None = None, *, probe_daemon: bool = True) -> list[str]:
    """What stops background jobs from running unattended: they live in the daemon, and the daemon needs lingering to
    outlast the login. Empty when all is well or cannot be told (no ``loginctl``). Warnings only: nothing is run.
    Without ``probe_daemon`` the socket is not tried and an installed unit counts as the daemon being there."""
    user = user or getpass.getuser()
    warnings: list[str] = []
    if not (daemon_reachable() if probe_daemon else is_installed()):
        fix = "systemctl --user start k3code" if is_installed() else "k3code service install"
        warnings.append(f"the k3code daemon is not running (jobs run inside it): {fix}")
    if linger_enabled(user) is False:
        warnings.append(linger_warning(user))
    return warnings


def manager_reachable() -> bool:
    """True when the systemd user manager answers (``systemctl --user show-environment``). ``systemctl`` alone proves
    nothing: WSL without systemd, containers and ``su``/``sudo -u`` shells have it but no user bus (#115). A manager
    that does not answer in time counts as unreachable."""
    try:
        return _systemctl("show-environment").returncode == 0
    except ServiceError:
        return False


def restart(unit: str = UNIT_NAME) -> None:
    """``reset-failed`` then ``restart``: after a crash loop the start limit refuses a bare restart
    (start-limit-hit), and the daemon would stay down until the recovery unit runs."""
    _systemctl("reset-failed", unit)  # a unit with nothing to reset is not an error
    r = _systemctl("restart", unit)
    if r.returncode != 0:
        raise ServiceError(f"systemctl --user restart {unit} failed: {(r.stderr or r.stdout).strip()[:300]}")


def install(dry_run: bool = False) -> list[str]:
    """Write the unit, reload, enable --now. Returns the lines describing (or reporting) each step."""
    unit = render_unit()
    path = unit_path()
    recover = recover_unit_path()
    steps = [
        f"write {path}",
        f"write {recover}",
        "systemctl --user daemon-reload",
        f"systemctl --user enable --now {UNIT_NAME}",
    ]
    user = getpass.getuser()
    advice = (
        f"To keep it running without a login session, run (needs sudo; k3code never runs it): {linger_command(user)}"
    )
    if dry_run:  # every unit the real install writes, so the preview shows the recovery unit too
        return [
            "[dry-run] would:",
            *(f"  - {s}" for s in steps),
            f"[dry-run] unit file {path}:",
            unit,
            f"[dry-run] unit file {recover}:",
            render_recover_unit(),
            advice,
        ]
    if not systemd_available():  # checked before anything is written
        raise ServiceError("systemd user manager not available: run `k3code daemon` directly instead")
    if not manager_reachable():  # a unit it cannot load would only make every update roll back (#115)
        raise ServiceError(
            "systemd user manager not reachable (`systemctl --user show-environment` failed): "
            "run `k3code daemon` directly instead"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(unit, encoding="utf-8")
    recover.write_text(render_recover_unit(), encoding="utf-8")
    out = [f"wrote {path}", f"wrote {recover}"]
    for args in (("daemon-reload",), ("enable", "--now", UNIT_NAME)):
        try:
            r = _systemctl(*args)
        except ServiceError as e:  # a manager that hung: do not queue a second long wait behind it
            out.append(f"systemctl --user {' '.join(args)}: failed: {e}")
            break
        out.append(
            f"systemctl --user {' '.join(args)}: " + ("ok" if r.returncode == 0 else f"failed: {r.stderr.strip()}")
        )
    linger = linger_enabled(user)
    if linger is False:
        out.append(linger_warning(user))
    elif linger is None:  # cannot tell: the plain advice
        out.append(advice)
    return out


def uninstall(dry_run: bool = False) -> list[str]:
    path = unit_path()
    steps = [
        f"systemctl --user stop {RECOVER_UNIT_NAME}",
        f"systemctl --user disable --now {UNIT_NAME}",
        f"remove {path}",
        f"remove {recover_unit_path()}",
        "systemctl --user daemon-reload",
    ]
    if dry_run:
        return ["[dry-run] would:", *(f"  - {s}" for s in steps)]
    out = []

    # First: a recovery unit waiting out its cooldown would start the daemon again after the uninstall. It has no
    # [Install] section, so there is nothing to disable; a unit that is not loaded is not an error here.
    def attempt(label: str, *args: str, fail: str) -> None:
        try:
            r = _systemctl(*args)
        except ServiceError as e:  # uninstall must finish: the unit files go regardless
            out.append(f"{label}: failed: {e}")
            return
        out.append(f"{label}: " + ("ok" if r.returncode == 0 else fail.format(err=r.stderr.strip())))

    attempt(f"stop {RECOVER_UNIT_NAME}", "stop", RECOVER_UNIT_NAME, fail="not running")
    attempt("disable --now", "disable", "--now", UNIT_NAME, fail="failed: {err}")
    for unit in (path, recover_unit_path()):
        with contextlib.suppress(FileNotFoundError):  # already gone: nothing to report
            unit.unlink()
            out.append(f"removed {unit}")
    attempt("daemon-reload", "daemon-reload", fail="failed: {err}")
    return out


def is_installed() -> bool:
    return unit_path().is_file()


def active_state() -> str:
    """``active``/``inactive``/``failed``/... from systemctl, ``unavailable`` without systemd, or ``unreachable`` when
    the user manager does not answer in time."""
    if shutil.which("systemctl") is None:
        return "unavailable"
    try:
        r = _systemctl("is-active", UNIT_NAME)
    except ServiceError:
        return "unreachable"
    return r.stdout.strip() or r.stderr.strip() or "unknown"


def status() -> list[str]:
    out = [f"unit file: {unit_path()} ({'installed' if is_installed() else 'not installed'})"]
    if is_installed():
        out.append(f"state: {active_state()}")
        user = getpass.getuser()
        if linger_enabled(user) is False:
            out.append(linger_warning(user))
    return out
