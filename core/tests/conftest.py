"""Pytest configuration and fixtures."""

from __future__ import annotations

import contextlib
import os
import sys
import types
from pathlib import Path

import httpx
import pytest
import respx

# Captured at import, before any fixture patches HOME: this is the real home a test must never write to.
_REAL_HOME = Path(os.path.expanduser("~")).resolve()
_CHECKOUT = Path(__file__).resolve().parents[2]  # the repo / worktree root: pycache and .venv live there, so it is fine
_XDG_VARS = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")
# uv keeps its download cache under the real home; tests that run uv need it (an empty cache breaks `uv lock --offline`)
_REAL_UV_CACHE = os.environ.get("UV_CACHE_DIR") or str(
    Path(os.environ.get("XDG_CACHE_HOME") or _REAL_HOME / ".cache") / "uv"
)
_REAL_ROOTS = tuple(
    sorted(
        {
            str(_REAL_HOME),
            *(
                os.path.abspath(os.environ[v])
                for v in ("K3CODE_HOME", "K3CODE_DATA", *_XDG_VARS)
                if os.path.isabs(os.environ.get(v, ""))
            ),
        }
    )
)
_ALLOWED_ROOTS: list[str] = [str(_CHECKOUT)]  # the session fixture adds pytest's basetemp (it may sit under HOME)
_HOME_WRITES: list[str] = []  # writes that reached the real home; counted and reported, never printed

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_PATH_WRITE_EVENTS = frozenset(
    {
        "os.mkdir",
        "os.rename",
        "os.replace",
        "os.remove",
        "os.unlink",
        "os.rmdir",
        "os.symlink",
        "os.link",
        "os.chmod",
        "os.chown",
        "os.truncate",
        "os.utime",
        "shutil.rmtree",
        "sqlite3.connect",
    }
)


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _audit(event: str, args: tuple) -> None:
    """Record (never block) any write under the real home that is outside tmp_path and the checkout.

    Reads the audit event only: it opens nothing under the real home, so it cannot disturb the user's files.
    """
    if event == "open":  # io.open passes (path, mode, flags); os.open passes (path, None, flags)
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else None
        writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            isinstance(flags, int) and bool(flags & _WRITE_FLAGS)
        )
        candidates = args[:1] if writes else ()
    elif event in ("os.symlink", "os.link"):  # (src, dst, ...): only the new link is written, the source is read
        candidates = args[1:2]
    elif event in _PATH_WRITE_EVENTS:
        candidates = args[:2]
    else:
        return
    for raw in candidates:
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        elif isinstance(raw, os.PathLike):
            raw = os.fspath(raw)
        if not isinstance(raw, str) or not raw or raw == ":memory:":
            continue
        path = os.path.abspath(raw)
        if any(_under(path, ok) for ok in _ALLOWED_ROOTS):
            continue
        if any(_under(path, root) for root in _REAL_ROOTS):
            _HOME_WRITES.append(path)
            return


sys.addaudithook(_audit)


def _sandbox_usable() -> bool:
    """The product's own probe: is bubblewrap installed and does the sandbox work on this host?"""
    import shutil

    from k3code.reliability import sandbox

    return bool(shutil.which("bwrap") and sandbox.usable())


def pytest_collection_modifyitems(items):
    """A test on the host's real systemd programs runs in the serial lane (``-m serial``), not next to the others.

    A ``needs_sandbox`` test is skipped, with the reason, on a host without a usable bubblewrap
    (``K3CODE_REQUIRE_SANDBOX=1``, set by ``scripts/ci/check.sh``, runs it anyway).
    """
    sandbox_ok = None
    for item in items:
        if item.get_closest_marker("real_systemd") is not None:
            item.add_marker(pytest.mark.serial)
        if item.get_closest_marker("needs_sandbox") is None or os.environ.get("K3CODE_REQUIRE_SANDBOX") == "1":
            continue
        if sandbox_ok is None:
            sandbox_ok = _sandbox_usable()
        if not sandbox_ok:
            item.add_marker(pytest.mark.skip(reason="bubblewrap is not usable on this host"))


def pytest_configure(config):
    """#472: the sandbox probe runs once per session; a host without bubblewrap skips the marked tests with the
    reason instead of 33 red ones (the probe itself writes under the real home — see test_zz_home_hygiene)."""
    from k3code.reliability import sandbox

    ok = sandbox.usable()
    config._k3_sandbox_ok = ok  # type: ignore[attr-defined]
    if ok:
        return

    def _skip(items, plugin_config):
        for item in items:
            if item.get_closest_marker("needs_sandbox") is not None:
                item.add_marker(pytest.mark.skip(reason="bubblewrap is not usable on this host"))

    config.pluginmanager.register(
        type("_K3SandboxSkip", (), {"pytest_collection_modifyitems": staticmethod(_skip)})(),
        "k3-sandbox-skip",
    )


@pytest.fixture(scope="session", autouse=True)
def home_sentinel(tmp_path_factory):
    """Suite-level sentinel: every test's writes are checked against the real home (see ``_audit``)."""
    _ALLOWED_ROOTS.append(str(tmp_path_factory.getbasetemp()))
    yield types.SimpleNamespace(real_home=_REAL_HOME, writes=_HOME_WRITES)


def pytest_sessionfinish(session, exitstatus):
    if _HOME_WRITES:
        session.exitstatus = 1
        sys.stderr.write(
            f"\nHOME SENTINEL: {len(_HOME_WRITES)} write(s) reached the real home outside tmp_path "
            "(paths withheld; see tests/conftest.py)\n"
        )


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """HOME and the XDG base dirs get a per-test temp dir of their own, so a write to ``~`` never reaches the real home.

    The dir sits beside ``tmp_path``, not inside it: the bash sandbox refuses a project dir that contains $HOME
    (the same reason ``k3home()`` in the tests sits beside the project dir).
    """
    base = tmp_path.parent / f"{tmp_path.name}-home"
    monkeypatch.setenv("HOME", str(base))
    for var in _XDG_VARS:
        monkeypatch.setenv(var, str(base / "xdg" / var.lower()))
    monkeypatch.setenv("UV_CACHE_DIR", _REAL_UV_CACHE)


#: Programs that reach the real systemd user manager (or the login manager): no test may run the real ones.
SYSTEMD_TOOLS = ("systemctl", "loginctl", "journalctl")
_SYSTEMD_STUB = """#!/bin/sh
# Test stub: the real {name} would act on the developer's systemd user manager (the 72 h soak daemon included).
printf '%s\\n' "{name} $*" >>"{log}"
case "{name} $*" in systemctl*is-active*) echo inactive; exit 3 ;; esac
exit 0
"""


@pytest.fixture(scope="session")
def systemd_stub_dir(tmp_path_factory) -> Path:
    """A directory of logging ``systemctl``/``loginctl``/``journalctl`` stubs; every call lands in ``calls.log``."""
    d = tmp_path_factory.mktemp("systemd-stubs")
    for name in SYSTEMD_TOOLS:
        p = d / name
        p.write_text(_SYSTEMD_STUB.format(name=name, log=d / "calls.log"))
        p.chmod(0o755)
    return d


@pytest.fixture(autouse=True)
def _no_real_systemd(request, monkeypatch, systemd_stub_dir):
    """The stubs come first on PATH for every test (and every script it runs), so nothing reaches the real systemd
    user manager. A test that really needs the host's programs opts out with ``@pytest.mark.real_systemd``."""
    if request.node.get_closest_marker("real_systemd") is None:
        monkeypatch.setenv("PATH", f"{systemd_stub_dir}{os.pathsep}{os.environ.get('PATH', '')}")


@pytest.fixture
def mock_transport():
    """Provides a respx router for mocking HTTP calls."""
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
def httpx_mock():
    """Alternative: httpx.MockTransport for lower-level control."""
    return httpx.MockTransport


@pytest.fixture(autouse=True)
def _no_host_cargo(monkeypatch):
    """The host's cargo (on PATH in CI's Rust job) is never seen: with it a git install without bin/k3d runs its
    installer again (`update.k3d_retry_due`). A test about cargo sets ``update.has_cargo`` itself."""
    from k3code import update

    monkeypatch.setattr(update, "has_cargo", lambda: False)


@pytest.fixture(autouse=True)
def _isolated_k3code_home(tmp_path_factory, monkeypatch):
    """Never let tests write decisions/sessions into the real ~/.k3code."""
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path_factory.mktemp("k3home")))


@pytest.fixture(autouse=True)
def _close_sqlite_connections(monkeypatch):
    """Close every SQLite connection a test left open (K3NOX-563).

    The gateway tests build a ``GatewayServer`` and never close it, so each one kept the sessions, blockers, usage,
    artifacts and decisions databases open: about 17 descriptors per test (a database, its ``-wal`` and ``-shm``).
    Over a full run that pushes later tests' descriptors past 1023, where ``select()`` cannot poll them.
    """
    import sqlite3

    real_connect = sqlite3.connect
    opened: list[sqlite3.Connection] = []

    def connect(*args, **kwargs):
        db = real_connect(*args, **kwargs)
        opened.append(db)
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    yield
    for db in opened:
        with contextlib.suppress(sqlite3.Error):
            db.close()


@pytest.fixture(autouse=True)
def _no_real_dns(monkeypatch):
    """The SSRF guard resolves hostnames: tests never touch DNS. Names resolve to a public address; IP literals
    (decimal, octal and hex forms included) still go through the real, offline parser."""
    import socket

    from k3code import net_guard

    def resolve(host: str) -> list[str]:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
        except (socket.gaierror, UnicodeError):
            return ["93.184.215.14"]
        return [str(i[4][0]) for i in infos]

    monkeypatch.setattr(net_guard, "_resolve", resolve)


@pytest.fixture(autouse=True)
def _no_host_secrets(monkeypatch):
    """No test sees the host's secret-named variables (``*_TOKEN``, ``*_KEY``, ...): ``secret_values()`` reads them,
    and a failing assertion on its result would print them to the terminal and the CI log (K3NOX-496). A test that
    needs one sets a fake value of its own."""
    from k3code.debugdump import _SECRET_NAME

    for name in [n for n in os.environ if _SECRET_NAME.search(n)]:
        monkeypatch.delenv(name)
    # git's environment config is one set: GIT_CONFIG_COUNT=N and GIT_CONFIG_KEY_i/VALUE_i for i < N. The loop above
    # drops the KEY_i variables (they match *_KEY*) and left COUNT, so every `git` a test ran failed with "missing
    # config key GIT_CONFIG_KEY_0" on a host that sets them (a proxied cloud workspace does). Tests get none of it.
    for name in [n for n in os.environ if n.startswith("GIT_CONFIG_") or n == "GIT_CONFIG_PARAMETERS"]:
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _no_real_tuios(monkeypatch):
    """Tests run inside k3 panes must not report to the real tuios daemon."""
    for var in ("TUIOS_SOCKET", "TUIOS_PANE_ID", "TUIOS_PANE_TOKEN", "TUIOS_SESSION"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _no_real_nmcli(monkeypatch):
    """Netwatch must not spawn nmcli from tests (a cancel mid-spawn wedges loop teardown)."""
    from k3code.reliability import netwatch

    async def _none(timeout: float = 2.0) -> str | None:
        return None

    monkeypatch.setattr(netwatch, "nmcli_state", _none)


def _descendants(root: int) -> list[int]:
    """Live descendant pids of ``root`` (from /proc; Linux only, empty elsewhere)."""
    import os

    children: dict[int, list[int]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return []
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(name))
    out: list[int] = []
    stack = [root]
    while stack:
        for pid in children.get(stack.pop(), []):
            out.append(pid)
            stack.append(pid)
    return out


@pytest.fixture(autouse=True)
def _no_real_claude_login(monkeypatch):
    """Setup and doctor must not run the developer's own `claude auth status` from tests: the login is unknown.

    Returns the real probe, for the tests that run it against the `fake_claude` shim."""
    from k3code.providers import claude_cli

    real = claude_cli.login_status
    monkeypatch.setattr(claude_cli, "login_status", lambda *args, **kwargs: None)
    return real


@pytest.fixture
def fake_claude(tmp_path, monkeypatch, _no_real_claude_login):
    """A `claude` on PATH that answers `auth status` like Claude Code 2.1 does; ``fake_claude(state)`` picks the answer.

    ``in`` / ``out``: the JSON with loggedIn true / false. ``old``: a Claude Code without `auth` (error, no JSON).
    ``garbage``: output that is not JSON. ``hang``: never answers. Also restores the real login probe."""
    import stat
    import sys

    from k3code.providers import claude_cli

    shim = tmp_path / "fakebin" / "claude"
    shim.parent.mkdir()
    shim.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "if sys.argv[1:3] != ['auth', 'status']:\n"
        "    sys.exit(2)\n"
        "mode = os.environ.get('FAKE_CLAUDE_AUTH', 'in')\n"
        "if mode == 'hang':\n"
        "    time.sleep(60)\n"
        "if mode == 'old':\n"
        "    sys.stderr.write(\"error: unknown command 'auth'\\n\")\n"
        "    sys.exit(1)\n"
        "if mode == 'garbage':\n"
        "    print('please run /login')\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'loggedIn': mode == 'in', 'authMethod': 'claude.ai' if mode == 'in' else 'none'}))\n"
        "sys.exit(0 if mode == 'in' else 1)\n"
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(claude_cli, "login_status", _no_real_claude_login)

    def choose(state: str = "in") -> None:
        monkeypatch.setenv("FAKE_CLAUDE_AUTH", state)

    choose("in")
    return choose


@pytest.fixture(autouse=True, scope="session")
def _reap_child_processes():
    """Kill every process the suite spawned (MCP stdio servers, daemons, shells) at session end.

    A leaked child keeps pytest's stdout pipe open, so ``pytest | tail`` would never return.
    """
    yield
    import os
    import signal

    for pid in reversed(_descendants(os.getpid())):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
