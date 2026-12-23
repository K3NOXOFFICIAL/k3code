from __future__ import annotations

import gzip
import io
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
INSTALL = REPO / "install" / "install.sh"
UNINSTALL = REPO / "install" / "uninstall.sh"

pytestmark = pytest.mark.skipif(shutil.which("uv") is None, reason="installer needs uv present")
# bubblewrap is the Linux sandbox: the installer checks for it only on Linux
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="bubblewrap check runs on Linux only")


def run(
    home: Path,
    script: Path,
    *args: str,
    env_extra: dict[str, str] | None = None,
    drop: tuple[str, ...] = (),
    path_front: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),  # never read a real ~/.config/k3code/env
        "K3_STUB_VENV": "1",  # fake core venv: no pip / network
        "K3_SKIP_TUI": "1",
        "K3_SKIP_GO": "1",
        "K3_SKIP_K3D": "1",
        "K3_NO_DOWNLOAD": "1",
        "K3_NO_GH": "1",
    }
    for k in drop:
        env.pop(k, None)
    env.update(env_extra or {})
    if path_front is not None:
        env["PATH"] = f"{path_front}{os.pathsep}{env['PATH']}"
    # A new session has no controlling terminal, so the installer cannot open /dev/tty and prompt.
    return subprocess.run(
        ["sh", str(script), *args], env=env, capture_output=True, text=True, check=False, start_new_session=True
    )


def stub_bin(root: Path, name: str, body: str) -> Path:
    """A directory holding one executable stub (a shell script) named ``name``; put it first on PATH."""
    d = root / "stubbin"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(0o755)
    return d


def snapshot(home: Path) -> dict[str, tuple[float, str]]:
    out = {}
    for p in sorted(home.rglob("*")):
        if ".k3code" in p.parts or p.name == "install.log":
            continue  # doctor may touch its own home dir; the install log grows on every run by design
        # every run takes and drops its lock directory in the install root, which touches that directory's mtime
        lock_parent = p.name == "k3code" and p.parent.name == "share"
        out[str(p.relative_to(home))] = (
            0 if lock_parent else p.lstat().st_mtime_ns,
            os.readlink(p) if p.is_symlink() else "",
        )
    return out


def test_install_layout_and_idempotent(tmp_path: Path) -> None:
    r = run(tmp_path, INSTALL, "--from-source", "--yes", "--no-setup")
    assert r.returncode == 0, r.stderr
    data = tmp_path / ".local" / "share" / "k3code"
    (ver,) = [p.name for p in (data / "versions").iterdir()]
    assert ver.startswith((REPO / "VERSION").read_text().strip())
    assert (data / "current").is_symlink() and (data / "current").resolve().name == ver
    assert (tmp_path / ".local" / "bin" / "k3code").is_symlink()
    assert (data / "versions" / ver / ".complete").is_file()
    assert (data / "source_path").read_text().strip() == str(REPO)
    before = snapshot(tmp_path)
    r2 = run(tmp_path, INSTALL, "--from-source", "--yes", "--no-setup")
    assert r2.returncode == 0, r2.stderr
    assert "already installed" in r2.stderr
    assert snapshot(tmp_path) == before  # second run changes nothing


def test_from_git_fetch_failure_leaves_no_install(tmp_path: Path) -> None:
    missing = tmp_path / "no-such-repo.git"  # a local path that is not a repository: fetch fails offline
    r = run(tmp_path, INSTALL, "--yes", "--from-git", f"file://{missing}", "--ref", "Main")
    assert r.returncode != 0
    assert "could not fetch 'Main'" in r.stderr
    assert not (tmp_path / ".local" / "share" / "k3code" / "versions").exists()
    assert not (tmp_path / ".local" / "bin" / "k3code").exists()


def test_unknown_option_is_rejected(tmp_path: Path) -> None:
    r = run(tmp_path, INSTALL, "--bogus")
    assert r.returncode != 0 and "unknown option" in r.stderr


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_installed_requirements_are_the_locked_runtime_set() -> None:
    # install_core_copy installs `uv export --locked --no-dev` with --require-hashes; the stubbed installer tests
    # never run that path.
    src = INSTALL.read_text()
    assert "--no-hashes" not in src and '--require-hashes -r "$REQS"' in src
    uv = shutil.which("uv") or "uv"
    core = str(REPO / "core")
    lock = subprocess.run([uv, "lock", "--check", "--offline", "--project", core], capture_output=True)
    assert lock.returncode == 0, lock.stderr
    export = subprocess.run(
        [uv, "export", "--project", core, "--locked", "--no-dev", "--no-emit-project"],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [ln for ln in export.stdout.splitlines() if "==" in ln and not ln.startswith(" ")]
    names = {ln.split("==")[0].strip().lower() for ln in lines}
    assert {"mcp", "pydantic", "click", "pyyaml", "prompt-toolkit"} <= names
    assert not names & {"pytest", "pytest-asyncio", "ruff", "respx", "pexpect"}
    assert export.stdout.count("--hash=sha256:") >= len(lines)  # every pinned package carries its hash


def test_uninstall_keeps_user_data_unless_purge(tmp_path: Path) -> None:
    assert run(tmp_path, INSTALL, "--from-source", "--yes", "--no-setup").returncode == 0
    (tmp_path / ".k3code").mkdir(exist_ok=True)
    (tmp_path / ".k3code" / "config.yaml").write_text("x: 1\n")
    r = run(tmp_path, UNINSTALL)
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / ".local" / "share" / "k3code").exists()
    assert not (tmp_path / ".local" / "bin" / "k3code").exists()
    assert (tmp_path / ".k3code" / "config.yaml").is_file()
    assert run(tmp_path, UNINSTALL, "--purge", "--yes").returncode == 0
    assert not (tmp_path / ".k3code").exists()


def test_purge_also_removes_the_k3_pane_config(tmp_path: Path) -> None:
    # the k3 binary writes its default config to ~/.config/tuios/config.toml on its first start
    assert run(tmp_path, INSTALL, "--from-source", "--yes", "--no-setup").returncode == 0
    pane_config = tmp_path / ".config" / "tuios"
    pane_config.mkdir(parents=True)
    (pane_config / "config.toml").write_text("[appearance]\n")
    r = run(tmp_path, UNINSTALL)
    assert r.returncode == 0, r.stderr
    assert (pane_config / "config.toml").is_file()  # a plain uninstall keeps it, like the rest of your settings
    assert str(pane_config) in r.stdout
    r = run(tmp_path, UNINSTALL, "--purge", "--yes")
    assert r.returncode == 0, r.stderr
    assert not pane_config.exists()


def test_uninstall_names_the_shared_caches_it_leaves(tmp_path: Path) -> None:
    # uv and npm fill these while installing; other projects use them too, so they stay, and the output says where
    assert run(tmp_path, INSTALL, "--from-source", "--yes", "--no-setup").returncode == 0
    r = run(tmp_path, UNINSTALL)
    assert r.returncode == 0, r.stderr
    assert "uv cache" not in r.stdout and "npm cache" not in r.stdout  # nothing there, nothing to name
    assert run(tmp_path, INSTALL, "--from-source", "--yes", "--no-setup").returncode == 0
    (tmp_path / ".cache" / "uv").mkdir(parents=True)
    (tmp_path / ".npm" / "_cacache").mkdir(parents=True)
    r = run(tmp_path, UNINSTALL, "--purge", "--yes")
    assert r.returncode == 0, r.stderr
    assert f"{tmp_path / '.cache' / 'uv'} (uv cache clean)" in r.stdout
    assert f"{tmp_path / '.npm'} (npm cache clean --force)" in r.stdout
    assert (tmp_path / ".cache" / "uv").is_dir() and (tmp_path / ".npm" / "_cacache").is_dir()


def test_windows_shell_points_to_install_ps1(tmp_path: Path) -> None:
    # Git Bash / MSYS / Cygwin: install.sh cannot install there and says to use install.ps1 (WSL) instead.
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "uname").write_text('#!/bin/sh\n[ "$1" = -s ] && echo MINGW64_NT-10.0-19045 || echo x86_64\n')
    (fake / "uname").chmod(0o755)
    env = {"PATH": f"{fake}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    r = subprocess.run(["sh", str(INSTALL), "--check"], env=env, capture_output=True, text=True, check=False)
    assert r.returncode != 0
    assert "install.ps1" in r.stderr


FAKE_WSL = """#!/bin/sh
# wsl.exe stand-in for Windows 10's inbox WSL: Ubuntu is the one to use (FAKE_WSL_DOCKER=1: Docker Desktop's distro is
# the default), there is no --cd option, and --exec runs commands here (wslpath -a returns the path: it is a Linux
# one here already)
if [ "$1" = --list ]; then
  printf '  NAME              STATE           VERSION\\n'
  if [ "${FAKE_WSL_DOCKER:-0}" = 1 ]; then
    printf '* docker-desktop    Running         2\\n  Ubuntu            Stopped         2\\n'
  else printf '* Ubuntu            Running         2\\n'; fi
  exit 0
fi
while [ $# -gt 0 ]; do
  case "$1" in
    -d) [ "$2" = Ubuntu ] || { echo "not the distro to install into: $2" >&2; exit 8; }; shift ;;
    --cd) echo "Invalid command line option: --cd" >&2; exit 1 ;;
    --exec) shift; if [ "$1" = wslpath ]; then printf '%s\\n' "$3"; exit 0; fi; exec "$@" ;;
  esac
  shift
done
"""


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="needs PowerShell (pwsh)")
@pytest.mark.parametrize(("redirect", "passed"), [(True, True), (False, False)], ids=["redirected", "console"])
def test_install_ps1_passes_yes_when_its_output_is_redirected(tmp_path: Path, redirect: bool, passed: bool) -> None:
    # wsl.exe hands install.sh a terminal even then, and install.sh would ask about sudo where nobody can answer
    seen = tmp_path / "wsl-args"
    wsl = tmp_path / "wsl"
    wsl.write_text(FAKE_WSL.replace("while [ $# -gt 0 ]", f'printf "%s\\n" "$*" >>"{seen}"\nwhile [ $# -gt 0 ]', 1))
    wsl.chmod(0o755)
    script = REPO / "install" / "install.ps1"
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "K3_WSL": str(wsl)}
    cmd = ["pwsh", "-NoProfile", "-Command", f"& '{script}' --check; exit $LASTEXITCODE"]
    if redirect:
        subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    else:
        # a pty on input and output is a console as far as .NET can tell
        master, slave = os.openpty()
        try:
            subprocess.run(cmd, env=env, stdin=slave, stdout=slave, stderr=slave, check=False, start_new_session=True)
        finally:
            os.close(master)
            os.close(slave)
    assert ("--yes" in seen.read_text()) is passed


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="needs PowerShell (pwsh)")
@pytest.mark.parametrize("docker_default", [False, True], ids=["ubuntu-default", "docker-desktop-default"])
# Legacy is how Windows PowerShell 5.1 (the `powershell` every Windows has) passes arguments: embedded double quotes
# unescaped, so the `cd "$(wslpath -a "$1")"` command reached sh cut apart and the install died with a syntax error.
@pytest.mark.parametrize("arg_passing", ["Standard", "Legacy"])
def test_install_ps1_runs_install_sh_in_wsl_and_writes_shims(
    tmp_path: Path, docker_default: bool, arg_passing: str
) -> None:
    wsl = tmp_path / "wsl"
    wsl.write_text(FAKE_WSL)
    wsl.chmod(0o755)
    wslpath = stub_bin(tmp_path, "wslpath", 'printf "%s\\n" "$2"\n')  # inside "WSL" (here) paths are Linux already
    appdata = tmp_path / "appdata"
    env = {
        "PATH": f"{wslpath}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "LOCALAPPDATA": str(appdata),
        "K3_WSL": str(wsl),
        "FAKE_WSL_DOCKER": "1" if docker_default else "0",
        "K3_STUB_VENV": "1",
        "K3_SKIP_TUI": "1",
        "K3_SKIP_GO": "1",
        "K3_SKIP_K3D": "1",
        "K3_NO_DOWNLOAD": "1",
    }

    def ps(script: str, *args: str) -> subprocess.CompletedProcess[str]:
        quoted = " ".join("'" + a.replace("'", "''") + "'" for a in (str(REPO / "install" / script), *args))
        command = f"$PSNativeCommandArgumentPassing = '{arg_passing}'; & {quoted}; exit $LASTEXITCODE"
        cmd = ["pwsh", "-NoProfile", "-Command", command]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)

    r = ps("install.ps1", "-NoModifyPath", "--from-source", "--yes")
    assert r.returncode == 0, r.stderr
    assert "WSL distribution: Ubuntu" in r.stderr
    assert (tmp_path / ".local" / "share" / "k3code" / "current").is_symlink()
    shim = (appdata / "k3code" / "bin" / "k3code.cmd").read_text()
    assert f'wsl.exe -d Ubuntu --exec sh -lc "exec {tmp_path}/.local/bin/k3code \\"$@\\"" k3code %*' in shim
    assert "--cd" not in shim  # wsl.exe starts in the current directory by itself; Windows 10's WSL has no --cd
    # #142/#112: without a compiler the installer writes a .ps1 launcher (exact args, UNC-safe) next to the .cmd
    ps_shim = (appdata / "k3code" / "bin" / "k3code.ps1").read_text()
    assert "wsl.exe" in ps_shim and "@args" in ps_shim
    assert not (appdata / "k3code" / "bin" / "k3.cmd").exists()  # no k3 binary was built
    assert not (appdata / "k3code" / "bin" / "k3.ps1").exists()

    r = ps("uninstall.ps1")
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / ".local" / "share" / "k3code").exists()
    assert not (appdata / "k3code").exists()


SHIM_DIR = "C:\\Users\\k\\AppData\\Local\\k3code\\bin"
LOCAL_APPDATA = "C:\\Users\\k\\AppData\\Local"


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="needs PowerShell (pwsh)")
@pytest.mark.parametrize(
    ("user_path", "expected"),
    [
        (f"C:\\Windows;{SHIM_DIR}", True),
        (f"C:\\Windows;{SHIM_DIR}\\", True),  # the finding: a trailing backslash was added a second time
        (f"C:\\Windows;{SHIM_DIR}\\\\", True),
        ("C:\\Windows;c:\\users\\K\\APPDATA\\local\\K3CODE\\Bin", True),
        ("C:\\Windows;%LOCALAPPDATA%\\k3code\\bin", True),  # the registry value keeps %VARIABLES% unexpanded
        ("%LOCALAPPDATA%\\K3CODE\\BIN\\;C:\\Windows", True),
        (f"C:\\Windows;;{SHIM_DIR};", True),
        ("C:\\Windows;C:\\Users\\k\\AppData\\Local\\k3code\\bin2", False),
        ("C:\\Windows;C:\\Users\\k\\AppData\\Local\\k3code", False),
        (f"C:\\Windows;{SHIM_DIR}\\sub", False),
        ("C:\\Windows;%LOCALAPPDATA%\\k3code", False),
        ("C:\\Windows;;", False),
        ("", False),
    ],
)
def test_install_ps1_path_check_ignores_how_the_entry_is_spelled(user_path: str, expected: bool) -> None:
    # The user PATH is read unexpanded from the registry. An entry that differs from the shim directory only by a
    # trailing backslash, case or %VARIABLE% spelling is the same directory and must not be appended again. The check
    # is one function: only that function is loaded from the script (the script itself needs Windows and WSL to run).
    script = REPO / "install" / "install.ps1"
    command = (
        f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{script}', [ref]$null, [ref]$null); "
        "$fn = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] "
        "-and $n.Name -eq 'Test-OnPath' }, $true); "
        "if (-not $fn) { [Console]::Error.WriteLine('no function Test-OnPath in install.ps1'); exit 2 }; "
        "Invoke-Expression $fn.Extent.Text; "
        f"[Console]::Out.Write((Test-OnPath '{user_path}' '{SHIM_DIR}'))"
    )
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), "LOCALAPPDATA": LOCAL_APPDATA}
    cmd = ["pwsh", "-NoProfile", "-Command", command]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    assert r.stdout == ("True" if expected else "False"), user_path


def test_relative_prefix_gives_absolute_links(tmp_path: Path) -> None:
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "K3_STUB_VENV": "1", "K3_SKIP_TUI": "1"}
    env |= {"K3_SKIP_GO": "1", "K3_SKIP_K3D": "1", "K3_NO_DOWNLOAD": "1"}
    cmd = ["sh", str(INSTALL), "--from-source", "--prefix", "rel"]
    r = subprocess.run(cmd, env=env, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    link = tmp_path / "rel" / "bin" / "k3code"
    assert os.readlink(link).startswith(str(tmp_path / "rel")), os.readlink(link)
    assert link.resolve().is_file()


def mini_checkout(tmp_path: Path) -> tuple[Path, list[str]]:
    """A committed checkout holding just what install.sh --from-source needs; and the git command for it."""
    src = tmp_path / "src"
    (src / "core").mkdir(parents=True)
    (src / "install").mkdir()
    (src / "core" / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    (src / "VERSION").write_text("9.9.9\n")
    shutil.copy(INSTALL, src / "install" / "install.sh")
    git = ["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    return src, git


def test_a_checkout_owned_by_someone_else_still_names_its_commit(tmp_path: Path) -> None:
    # A Windows clone seen from WSL, or a shared checkout, can belong to another user: git calls it "dubious" and
    # refuses every command. The version was then X.Y.Z-src for every commit, so `k3code update --from-source`
    # reported an update and kept running the first build. GIT_TEST_ASSUME_DIFFERENT_OWNER makes git see that.
    src, git = mini_checkout(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    foreign = {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
    assert subprocess.run(["git", "-C", str(src), "status"], env={**os.environ, **foreign}, check=False).returncode

    def version() -> str:
        r = run(home, src / "install" / "install.sh", "--from-source", "--print-version", env_extra=foreign)
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    first = version()
    head = subprocess.run([*git, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True)
    assert first == f"9.9.9-src.{head.stdout.strip()}"
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "next"], check=True)
    assert version() != first


def test_a_checkout_git_cannot_read_is_refused_not_misnamed(tmp_path: Path) -> None:
    # a .git that git cannot read (here: no commit yet) would name the build X.Y.Z-src, the same for every state
    src, _ = mini_checkout(tmp_path)
    shutil.rmtree(src / ".git")
    subprocess.run(["git", "-C", str(src), "init", "-q"], check=True)
    r = run(tmp_path / "home", src / "install" / "install.sh", "--from-source", "--print-version")
    assert r.returncode != 0 and "git cannot read the checkout" in r.stderr
    assert not r.stdout.strip()


def test_from_source_uncommitted_edits_get_their_own_version(tmp_path: Path) -> None:
    src, _ = mini_checkout(tmp_path)
    home = tmp_path / "home"
    home.mkdir()

    def version() -> str:
        r = run(home, src / "install" / "install.sh", "--from-source", "--print-version")
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    clean = version()
    assert ".dirty" not in clean
    (src / "core" / "pyproject.toml").write_text("[project]\nname = 'y'\n")
    dirty = version()
    assert dirty.startswith(clean + ".dirty")
    (src / "core" / "new.py").write_text("x = 1\n")  # an untracked file changes it again
    assert version() not in (clean, dirty)


def test_untracked_files_the_install_does_not_read_keep_a_clean_version(tmp_path: Path) -> None:
    # An agent's .claude directory holding git worktrees named every build of a clean HEAD .dirty4294967295 (the
    # checksum of nothing: ls-files lists a nested repository as a directory), so each `k3code update` rebuilt it.
    src, _ = mini_checkout(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    clean = run(home, src / "install" / "install.sh", "--from-source", "--print-version").stdout.strip()
    nested = src / ".claude" / "worktrees" / "w"
    nested.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "-C", str(nested), "init", "-q"], check=True, env=env)
    (src / "notes.txt").write_text("scratch\n")
    r = run(home, src / "install" / "install.sh", "--from-source", "--print-version")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == clean


def test_without_git_each_checkout_gets_its_own_version_from_its_files(tmp_path: Path) -> None:
    # Without git every --from-source build was named X.Y.Z-src, so a second checkout counted as installed already.
    # The macOS /usr/bin/git stub: present on PATH, but fails without the developer tools.
    nogit = stub_bin(tmp_path, "git", 'echo "xcode-select: note: no developer tools were found" >&2\nexit 1\n')
    home = tmp_path / "home"
    home.mkdir()

    def checkout(name: str, extra: str) -> Path:
        src = tmp_path / name
        (src / "core").mkdir(parents=True)
        (src / "install").mkdir()
        (src / "core" / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        (src / "core" / "extra.py").write_text(extra)
        (src / "VERSION").write_text("9.9.9\n")
        shutil.copy(INSTALL, src / "install" / "install.sh")
        return src

    def install(src: Path) -> subprocess.CompletedProcess[str]:
        r = run(home, src / "install" / "install.sh", "--from-source", "--minimal", "--print-version", path_front=nogit)
        assert r.returncode == 0, r.stderr
        return r

    a, b = checkout("a", "x = 1\n"), checkout("b", "x = 2\n")
    first = install(a)
    ver_a = first.stdout.strip()
    assert re.fullmatch(r"9\.9\.9-src\.tree[0-9a-f]{12}", ver_a), ver_a
    ver_b = install(b).stdout.strip()
    assert ver_b != ver_a  # another checkout is another version, built next to the first
    assert {p.name for p in (home / DATA_REL / "versions").iterdir()} == {ver_a, ver_b}

    # the same tree keeps its name: file times, caches and build output do not count
    for p in a.rglob("*"):
        os.utime(p, (1_000_000, 1_000_000))
    (a / "core" / "__pycache__").mkdir()
    (a / "core" / "__pycache__" / "extra.cpython-312.pyc").write_bytes(b"\0")
    (a / "tui" / "node_modules").mkdir(parents=True)
    (a / "tui" / "node_modules" / "dep.js").write_text("1\n")
    # files the install never reads (Finder, editors, agents) do not count either
    (a / ".DS_Store").write_bytes(b"\0")
    (a / "core" / ".DS_Store").write_bytes(b"\0")
    (a / ".idea").mkdir()
    (a / ".idea" / "workspace.xml").write_text("<x/>\n")
    again = install(a)
    assert again.stdout.strip() == ver_a
    assert "already installed" in again.stderr


def test_uninstall_removes_the_unit_under_xdg_config_home(tmp_path: Path) -> None:
    xdg = tmp_path / "xdg"
    unit = xdg / "systemd" / "user" / "k3code.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\n")
    # the uninstaller's fallback calls systemctl --user: a stub, never the real user manager
    calls = tmp_path / "systemctl.log"
    stubs = stub_bin(tmp_path, "systemctl", f'echo "systemctl $*" >>"{calls}"\nexit 0\n')
    env = {"PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(xdg)}
    r = subprocess.run(["sh", str(UNINSTALL)], env=env, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    assert not unit.exists()  # removed even though no k3code is installed to do it
    assert "systemctl --user disable --now k3code.service" in calls.read_text()


def test_presetup_is_the_default_and_minimal_skips_it(tmp_path: Path) -> None:
    log = tmp_path / "curl.log"
    curl = stub_bin(tmp_path, "curl", f'echo "curl $*" >>"{log}"\nexit 1\n')
    default_home = tmp_path / "default"
    default_home.mkdir()
    r = run(default_home, INSTALL, "--from-source", "--yes", path_front=curl)
    assert r.returncode == 0, r.stderr
    assert "presetup (optional" in r.stderr
    assert not log.exists()  # under stubs presetup makes no network call

    minimal_home = tmp_path / "minimal"
    minimal_home.mkdir()
    m = run(minimal_home, INSTALL, "--from-source", "--yes", "--minimal", path_front=curl)
    assert m.returncode == 0, m.stderr
    assert "presetup (optional" not in m.stderr
    assert not log.exists()
    assert "Installed k3code" in m.stderr


def test_unreachable_private_repo_falls_back_to_this_checkout(tmp_path: Path) -> None:
    # A Windows clone made with Windows git, installed through install.ps1: the WSL side has no GitHub credentials, so
    # finding the latest version fails. With nothing installed yet, the installer builds the checkout it runs from.
    real_git = shutil.which("git")
    stubs = stub_bin(
        tmp_path,
        "git",
        'if [ "$1" = ls-remote ]; then\n'
        "  echo \"fatal: could not read Username for 'https://github.com'\" >&2; exit 128\n"
        "fi\n"
        f'exec "{real_git}" "$@"\n',
    )
    r = run(tmp_path, INSTALL, "--yes", "--minimal", path_front=stubs)
    assert r.returncode == 0, r.stderr
    assert "installing this checkout instead (--from-source)" in r.stderr
    assert "Installed k3code" in r.stderr


def test_update_flags_print_only_the_version(tmp_path: Path) -> None:
    # k3code update runs the installer with these flags and reads the version from stdout: nothing else may land there.
    r = run(tmp_path, INSTALL, "--from-source", "--yes", "--no-setup", "--no-activate", "--print-version")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    assert len(lines) == 1 and lines[0].startswith((REPO / "VERSION").read_text().strip())
    assert "presetup" not in r.stderr  # presetup runs only after activation


def test_presetup_second_run_changes_nothing(tmp_path: Path) -> None:
    assert run(tmp_path, INSTALL, "--from-source", "--yes").returncode == 0
    before = snapshot(tmp_path)
    again = run(tmp_path, INSTALL, "--from-source", "--yes")
    assert again.returncode == 0, again.stderr
    assert "presetup (optional" in again.stderr  # the phase still runs and reports
    assert snapshot(tmp_path) == before


@linux_only
def test_bwrap_missing_prints_the_command_and_exits_zero(tmp_path: Path) -> None:
    sudo_log = tmp_path / "sudo.log"
    sudo = stub_bin(tmp_path, "sudo", f'echo "sudo $*" >>"{sudo_log}"\nexit 1\n')
    r = run(tmp_path, INSTALL, "--from-source", "--yes", env_extra={"K3_BWRAP": "/nonexistent/bwrap"}, path_front=sudo)
    assert r.returncode == 0, r.stderr
    assert "bubblewrap is not installed" in r.stderr
    assert "install it:" in r.stderr
    assert not sudo_log.exists()  # never sudo unattended, not even when the command is known


@linux_only
def test_bwrap_installed_but_unusable_is_a_warning(tmp_path: Path) -> None:
    bwrap = stub_bin(tmp_path, "bwrap", "exit 1\n")
    r = run(tmp_path, INSTALL, "--from-source", "--yes", env_extra={"K3_BWRAP": str(bwrap / "bwrap")})
    assert r.returncode == 0, r.stderr
    assert "installed but cannot create a sandbox" in r.stderr


APPARMOR_TEXT = "Ubuntu restricts user namespaces with AppArmor"


@linux_only
@pytest.mark.parametrize(("value", "named"), [("1", True), ("0", False)])
def test_bwrap_unusable_names_the_apparmor_restriction(tmp_path: Path, value: str, named: bool) -> None:
    # Ubuntu 24.04 sets kernel.apparmor_restrict_unprivileged_userns=1; the text is the one `k3code doctor` prints
    bwrap = stub_bin(tmp_path, "bwrap", "exit 1\n")
    sysctl = tmp_path / "apparmor_restrict_unprivileged_userns"
    sysctl.write_text(value + "\n")
    r = run(
        tmp_path,
        INSTALL,
        "--from-source",
        "--yes",
        env_extra={"K3_BWRAP": str(bwrap / "bwrap"), "K3_APPARMOR_USERNS": str(sysctl)},
    )
    assert r.returncode == 0, r.stderr
    assert "installed but cannot create a sandbox" in r.stderr
    assert (APPARMOR_TEXT in r.stderr) is named
    if named:
        assert f"profile bwrap {bwrap / 'bwrap'} flags=(unconfined) {{ userns, }}" in r.stderr
        assert "sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0" in r.stderr


@linux_only
def test_bwrap_usable_is_reported_ok(tmp_path: Path) -> None:
    bwrap = stub_bin(tmp_path, "bwrap", "exit 0\n")
    r = run(tmp_path, INSTALL, "--from-source", "--yes", env_extra={"K3_BWRAP": str(bwrap / "bwrap")})
    assert r.returncode == 0, r.stderr
    assert "sandbox ok" in r.stderr


def _source_repo(root: Path) -> Path:
    """A minimal k3code-shaped git repository (VERSION, core/pyproject.toml) with a tag v0.0.1 and branch main."""
    src = root / "srcrepo"
    (src / "core").mkdir(parents=True)
    (src / "VERSION").write_text("0.0.1\n")
    (src / "core" / "pyproject.toml").write_text("[project]\nname = 'k3code'\nversion = '0.0.1'\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(src)]
    subprocess.run(["git", "-c", "init.defaultBranch=main", "init", "-q", str(src)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    subprocess.run([*git, "tag", "v0.0.1"], check=True)
    return src


def test_from_git_tag_reruns_without_network(tmp_path: Path) -> None:
    src = _source_repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    first = run(home, INSTALL, "--yes", "--from-git", f"file://{src}", "--ref", "v0.0.1")
    assert first.returncode == 0, first.stderr
    # the remote is gone now: a complete tag install must not touch it
    gone = f"file://{tmp_path / 'gone.git'}"
    again = run(home, INSTALL, "--yes", "--from-git", gone, "--ref", "v0.0.1")
    assert again.returncode == 0, again.stderr
    assert "already installed" in again.stderr
    assert "fetching" not in again.stderr


def test_from_git_branch_falls_back_to_the_installed_build_when_offline(tmp_path: Path) -> None:
    src = _source_repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    assert run(home, INSTALL, "--yes", "--from-git", f"file://{src}", "--ref", "main").returncode == 0
    gone = f"file://{tmp_path / 'gone.git'}"
    again = run(home, INSTALL, "--yes", "--from-git", gone, "--ref", "main")
    assert again.returncode == 0, again.stderr
    assert "could not fetch 'main'" in again.stderr
    assert "Using the installed version" in again.stderr
    assert (home / ".local" / "bin" / "k3code").is_symlink()


def test_from_source_on_a_commit_installed_from_git_becomes_a_source_install(tmp_path: Path) -> None:
    # A git build and a source build of one commit share the version name `X.Y.Z-src.<sha>`, so the second run found
    # the version complete and returned early: `k3code update` still took the install for a git install (.ref kept,
    # no source_path) and followed the remote branch instead of the checkout.
    src, git = mini_checkout(tmp_path)
    branch = subprocess.run([*git, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, check=True)
    home = tmp_path / "home"
    home.mkdir()
    data = home / DATA_REL
    first = run(home, INSTALL, "--yes", "--no-setup", "--from-git", f"file://{src}", "--ref", branch.stdout.strip())
    assert first.returncode == 0, first.stderr
    (ver,) = [p.name for p in (data / "versions").iterdir()]
    assert (data / "versions" / ver / ".ref").is_file() and not (data / "source_path").exists()

    again = run(home, src / "install" / "install.sh", "--from-source", "--yes", "--no-setup")
    assert again.returncode == 0, again.stderr
    assert f"version {ver} already installed" in again.stderr  # the early return is the path under test
    assert (data / "source_path").read_text().strip() == str(src)
    assert not (data / "versions" / ver / ".ref").exists()
    assert not (data / "versions" / ver / ".url").exists()  # the remote goes with the ref
    assert (data / "current").resolve().name == ver


def test_from_git_on_a_commit_installed_from_source_becomes_a_git_install(tmp_path: Path) -> None:
    # the other direction of the same early return: the source build has no .ref, and the git run removes source_path
    src, git = mini_checkout(tmp_path)
    branch = subprocess.run([*git, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, check=True)
    home = tmp_path / "home"
    home.mkdir()
    data = home / DATA_REL
    first = run(home, src / "install" / "install.sh", "--from-source", "--yes", "--no-setup")
    assert first.returncode == 0, first.stderr
    (ver,) = [p.name for p in (data / "versions").iterdir()]
    assert (data / "source_path").is_file() and not (data / "versions" / ver / ".ref").exists()

    again = run(home, INSTALL, "--yes", "--no-setup", "--from-git", f"file://{src}", "--ref", branch.stdout.strip())
    assert again.returncode == 0, again.stderr
    assert f"version {ver} already installed" in again.stderr
    assert (data / "versions" / ver / ".ref").read_text().strip() == branch.stdout.strip()
    assert (data / "versions" / ver / ".url").read_text().strip() == f"file://{src}"  # update follows this remote
    assert not (data / "source_path").exists()


def test_the_source_fetch_starts_no_auto_maintenance(tmp_path: Path) -> None:
    """Its worktree prune deletes files through a linked ``.git/worktrees``."""
    argv = tmp_path / "fetch-argv"
    body = f'case "$*" in *" fetch "*) echo "$*" >"{argv}"; exit 128 ;; esac\nexec {shutil.which("git")} "$@"\n'
    home = tmp_path / "home"
    home.mkdir()
    url = "https://example.invalid/x.git"
    stubs = stub_bin(tmp_path, "git", body)
    run(home, INSTALL, "--yes", "--from-git", url, "--ref", "main", path_front=stubs)
    assert argv.read_text().startswith("-c maintenance.auto=false -c gc.auto=0 ")


def test_fetch_errors_separate_no_network_from_private_repo(tmp_path: Path) -> None:
    real_git = shutil.which("git")
    assert real_git is not None
    offline = "fatal: unable to access 'https://example.invalid/x.git/': Could not resolve host: example.invalid"
    private = "fatal: could not read Username for 'https://github.com': terminal prompts disabled"
    cases = {offline: "no network", private: "private or needs credentials"}
    for i, (text, phrase) in enumerate(cases.items()):
        # the subcommand only: the checkout now sits under HOME, whose path (this test's name) holds "fetch" too
        body = f'case "$*" in *" fetch "*) echo "{text}" >&2; exit 128 ;; esac\nexec {real_git} "$@"\n'
        stubs = stub_bin(tmp_path / f"case{i}", "git", body)
        home = tmp_path / f"home{i}"
        home.mkdir()
        r = run(
            home, INSTALL, "--yes", "--from-git", "https://example.invalid/x.git", "--ref", "main", path_front=stubs
        )
        assert r.returncode != 0
        assert "could not fetch 'main'" in r.stderr
        assert phrase in r.stderr, r.stderr


def test_uv_temp_file_is_removed_when_the_uv_download_fails(tmp_path: Path) -> None:
    # uv is only found in ~/.local/bin here: drop that PATH entry so the installer tries to fetch uv itself
    path = os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep) if not (Path(d) / "uv").exists())
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    curl = stub_bin(tmp_path, "curl", "exit 22\n")
    home = tmp_path / "home"
    home.mkdir()
    r = run(
        home,
        INSTALL,
        "--from-source",
        "--yes",
        env_extra={"PATH": path, "TMPDIR": str(tmpdir)},
        drop=("K3_NO_DOWNLOAD",),  # that flag means --no-install-deps, which never downloads uv
        path_front=curl,
    )
    assert r.returncode != 0
    assert "could not download uv" in r.stderr
    assert list(tmpdir.glob("k3code-uv.*")) == []


def _go_wanted() -> str:
    """The Go release panes/go.mod asks for, named as install.sh's go_wanted names it."""
    m = re.search(r"^go (\d+\.\d+(?:\.\d+)?)$", (REPO / "panes" / "go.mod").read_text(), re.MULTILINE)
    assert m is not None
    v = m.group(1)
    return v if v.count(".") == 2 else f"{v}.0"


@linux_only
@pytest.mark.parametrize("runs", [True, False], ids=["go-runs", "go-does-not-run"])
def test_a_fetched_go_is_staged_in_the_install_root_and_checked_by_running_it(tmp_path: Path, runs: bool) -> None:
    # Issue #116: on a noexec TMPDIR, `[ -x go ]` said no for a good download, and the warning blamed the checksum.
    # Go is now unpacked under DATA/tmp and accepted only when `go version` runs.
    gv = _go_wanted()
    home = tmp_path / "home"
    home.mkdir()
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    ran = tmp_path / "go-ran.log"
    pkg = tmp_path / "pkg"
    (pkg / "go" / "bin").mkdir(parents=True)
    fake_go = pkg / "go" / "bin" / "go"
    version = f'echo "go version go{gv} linux/amd64"' if runs else "exit 1"
    fake_go.write_text(
        f'#!/bin/sh\necho "$0" >>"{ran}"\n'
        f'if [ "$1" = version ]; then {version}; exit 0; fi\n'
        'while [ $# -gt 0 ]; do if [ "$1" = -o ]; then : >"$2"; chmod 755 "$2"; fi; shift; done\n'
    )
    fake_go.chmod(0o755)
    tarballs = {}
    for arch in ("amd64", "arm64"):
        name = f"go{gv}.linux-{arch}.tar.gz"
        subprocess.run(["tar", "-czf", str(tmp_path / name), "-C", str(pkg), "go"], check=True)
        tarballs[name] = subprocess.run(
            ["sha256sum", str(tmp_path / name)], capture_output=True, text=True, check=True
        ).stdout.split()[0]
    releases = tmp_path / "releases.json"
    releases.write_text(
        "".join(f'{{\n"filename": "{n}",\n"sha256": "{s}"\n}}\n' for n, s in tarballs.items()),
    )
    curl = stub_bin(
        tmp_path,
        "curl",
        'out=""; url=""\n'
        'while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift ;; https://*) url=$1 ;; esac; shift; done\n'
        'case "$url" in\n'
        f'  *mode=json*) cp "{releases}" "$out" ;;\n'
        f'  https://go.dev/dl/go*) cp "{tmp_path}/${{url##*/}}" "$out" ;;\n'
        "  *) exit 22 ;;\n"
        "esac\n",
    )
    r = run(
        home,
        INSTALL,
        "--from-source",
        "--minimal",
        env_extra={"PATH": _path_without(tmp_path, "go"), "TMPDIR": str(tmpdir)},
        drop=("K3_SKIP_GO", "K3_NO_DOWNLOAD"),
        path_front=curl,
    )
    assert r.returncode == 0, r.stderr
    data = home / DATA_REL
    probes = ran.read_text().splitlines() if ran.exists() else []
    assert probes and probes[0].startswith(f"{data}/tmp/k3code-go."), probes  # run where it was unpacked
    assert list(tmpdir.iterdir()) == []
    assert not (data / "tmp").exists()  # the stage dir goes with the run
    if runs:
        assert (data / "go" / f"go{gv}" / "bin" / "go").is_file()
        assert "WARNING" not in r.stderr.split("fetching Go", 1)[1].split("\n", 2)[1]
    else:
        assert not (data / "go" / f"go{gv}").exists()
        assert "the downloaded Go does not run here" in r.stderr
        assert "did not match the sha256" not in r.stderr


def _tar_extract_fn(script: Path = INSTALL) -> str:
    """The tar_extract function as the script defines it, so a test runs the very code the installer runs."""
    m = re.search(r"^tar_extract\(\) \{.*?^\}", script.read_text(), re.DOTALL | re.MULTILINE)
    assert m is not None
    return m.group(0)


def _tar_that_cannot_extract(root: Path) -> Path:
    """A tar whose whole-extract fails (as openat2 ENOSYS does) but lists and prints members: forces the fallback."""
    real = shutil.which("tar")
    assert real is not None
    d = root / "fakebin"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "tar"
    p.write_text(
        "#!/bin/sh\n"
        f"real={real}\n"
        'for a in "$@"; do\n'
        '  case "$a" in -xf | -xzf | -x) exit 2 ;; esac\n'
        "done\n"
        'exec "$real" "$@"\n'
    )
    p.chmod(0o755)
    return d


@pytest.mark.parametrize("gz", [True, False], ids=["gz", "plain"])
def test_tar_extract_unpacks_with_modes_and_optional_strip(tmp_path: Path, gz: bool) -> None:
    # tar's own mkdir can fail (openat2 ENOSYS) on some kernels and sandboxes; tar_extract then copies member by
    # member. The fake tar forces that path everywhere: directories, file contents, the executable bit, a symlink,
    # a unicode name, and STRIP.
    pkg = tmp_path / "pkg"
    (pkg / "top" / "sub").mkdir(parents=True)
    (pkg / "top" / "sub" / "exe.sh").write_text("#!/bin/sh\n")
    (pkg / "top" / "sub" / "exe.sh").chmod(0o755)
    (pkg / "top" / "sub" / "note.txt").write_text("note")
    (pkg / "top" / "sub" / "note.txt").chmod(0o644)
    (pkg / "top" / "sub" / "link").symlink_to("note.txt")  # a symlink the fallback must recreate, not copy
    (pkg / "top" / "sub" / "ünïcode.txt").write_text("u")  # a non-ASCII name tar lists escaped as octal
    arc = tmp_path / ("a.tar.gz" if gz else "a.tar")
    cmd = ["tar", "-czf" if gz else "-cf", str(arc), "-C", str(pkg), "top"]
    subprocess.run(cmd, check=True)
    out = tmp_path / "out"
    out.mkdir()
    fake = _tar_that_cannot_extract(tmp_path)
    r = subprocess.run(
        ["sh", "-c", _tar_extract_fn() + '\ntar_extract "$1" "$2" "${3:-0}"', "x", str(arc), str(out), "0"],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": f"{fake}:{os.environ['PATH']}"},
    )
    assert r.returncode == 0, r.stderr
    exe = out / "top" / "sub" / "exe.sh"
    note = out / "top" / "sub" / "note.txt"
    link = out / "top" / "sub" / "link"
    uni = out / "top" / "sub" / "ünïcode.txt"
    assert exe.is_file() and note.is_file()
    assert exe.read_text() == "#!/bin/sh\n" and note.read_text() == "note"
    assert exe.stat().st_mode & 0o777 == 0o755  # the executable bit survives the member-wise copy
    assert note.stat().st_mode & 0o777 == 0o644
    assert link.is_symlink() and os.readlink(link) == "note.txt"  # the symlink stays a symlink
    assert uni.is_file() and uni.read_text() == "u"  # the name is unescaped, not the octal tar listed


def test_tar_extract_strip_drops_the_leading_components(tmp_path: Path) -> None:
    # A GitHub source archive names every member under one top directory; --strip-components=1 drops it. The
    # member-wise fallback must drop it too, or the tree lands one level too deep. The fake tar forces the fallback.
    pkg = tmp_path / "pkg"
    (pkg / "repo-1" / "src").mkdir(parents=True)
    (pkg / "repo-1" / "src" / "main.py").write_text("x")
    (pkg / "repo-1" / "src" / "main.py").chmod(0o644)
    arc = tmp_path / "a.tar.gz"
    subprocess.run(["tar", "-czf", str(arc), "-C", str(pkg), "repo-1"], check=True)
    out = tmp_path / "out"
    out.mkdir()
    fake = _tar_that_cannot_extract(tmp_path)
    r = subprocess.run(
        ["sh", "-c", _tar_extract_fn() + '\ntar_extract "$1" "$2" "${3:-0}"', "x", str(arc), str(out), "1"],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": f"{fake}:{os.environ['PATH']}"},
    )
    assert r.returncode == 0, r.stderr
    assert (out / "src" / "main.py").is_file()  # repo-1/ dropped, src/ kept
    assert not (out / "repo-1").exists()


def test_tar_extract_falls_back_to_tmp_when_tmpdir_does_not_exist(tmp_path: Path) -> None:
    # The fallback stages its member list in TMPDIR; a TMPDIR that does not exist would fail mktemp and lose the whole
    # extraction. It falls back to /tmp, so the archive still unpacks.
    pkg = tmp_path / "pkg"
    (pkg / "t").mkdir(parents=True)
    (pkg / "t" / "f.txt").write_text("x")
    arc = tmp_path / "a.tar.gz"
    subprocess.run(["tar", "-czf", str(arc), "-C", str(pkg), "t"], check=True)
    out = tmp_path / "out"
    out.mkdir()
    fake = _tar_that_cannot_extract(tmp_path)
    r = subprocess.run(
        ["sh", "-c", _tar_extract_fn() + '\ntar_extract "$1" "$2" "${3:-0}"', "x", str(arc), str(out), "0"],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": f"{fake}:{os.environ['PATH']}", "TMPDIR": str(tmp_path / "does-not-exist")},
    )
    assert r.returncode == 0, r.stderr
    assert (out / "t" / "f.txt").is_file()


def _run_tar_extract(
    tmp_path: Path, arc: Path, *, fake: bool, strip: int = 0
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run tar_extract into a new directory, with the real tar or with the one whose whole-extract fails."""
    out = tmp_path / "out"
    out.mkdir()
    path = f"{_tar_that_cannot_extract(tmp_path)}:{os.environ['PATH']}" if fake else os.environ["PATH"]
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    r = subprocess.run(
        ["sh", "-c", _tar_extract_fn() + '\ntar_extract "$1" "$2" "$3"', "x", str(arc), str(out), str(strip)],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": path, "TMPDIR": str(scratch)},
    )
    assert not list(scratch.iterdir())  # the member list is removed on every way out
    return r, out


def _tar_of(arc: Path, *members: tuple[str, str | bytes]) -> Path:
    """An archive with these members in this order: bytes are a file's content, a str is a symlink's target."""
    with tarfile.open(arc, "w") as tf:
        for name, what in members:
            info = tarfile.TarInfo(name)
            if isinstance(what, str):
                info.type, info.linkname = tarfile.SYMTYPE, what
                tf.addfile(info)
            else:
                info.size = len(what)
                tf.addfile(info, io.BytesIO(what))
    return arc


def test_the_release_script_holds_the_same_tar_extract() -> None:
    assert _tar_extract_fn(REPO / "scripts" / "release" / "build_release.sh") == _tar_extract_fn()


@pytest.mark.parametrize("fake", [False, True], ids=["real-tar", "fake-tar"])
@pytest.mark.parametrize("kind", ["garbage", "truncated", "truncated-early", "zero-bytes"])
def test_tar_extract_fails_on_a_damaged_archive(tmp_path: Path, kind: str, fake: bool) -> None:
    # the member list came through a pipe, which hid tar's exit status: a damaged download passed as unpacked
    arc = tmp_path / "a.tar.gz"
    if kind == "garbage":
        arc.write_bytes(b"this is not an archive\n" * 100)
    elif kind == "zero-bytes":
        arc.write_bytes(b"")
    else:
        whole = _tar_of(tmp_path / "a.tar", ("one", os.urandom(20_000)), ("two", os.urandom(20_000))).read_bytes()
        packed = gzip.compress(whole)
        arc.write_bytes(packed[: len(packed) // 2 if kind == "truncated" else 100])  # 100: before the first member ends
    r, _ = _run_tar_extract(tmp_path, arc, fake=fake)
    assert r.returncode != 0


def test_tar_extract_fallback_fails_on_an_archive_without_members(tmp_path: Path) -> None:
    r, _ = _run_tar_extract(tmp_path, _tar_of(tmp_path / "a.tar"), fake=True)
    assert r.returncode != 0


@pytest.mark.parametrize("fake", [False, True], ids=["real-tar", "fake-tar"])
@pytest.mark.parametrize(("name", "strip"), [("../evil", 0), ("top/../../evil", 0), ("../evil", 1)])
def test_tar_extract_refuses_a_member_that_leaves_the_directory(
    tmp_path: Path, name: str, strip: int, fake: bool
) -> None:
    r, out = _run_tar_extract(tmp_path, _tar_of(tmp_path / "a.tar", (name, b"x")), fake=fake, strip=strip)
    assert r.returncode != 0
    assert not (tmp_path / "evil").exists() and not (out / "evil").exists()


@pytest.mark.parametrize("fake", [False, True], ids=["real-tar", "fake-tar"])
def test_tar_extract_never_writes_through_a_link_from_the_archive(tmp_path: Path, fake: bool) -> None:
    # a link to a directory outside, then a file below it. The real tar refuses the file but still leaves the link, so
    # the member-wise copy starts with that link in place.
    victim = tmp_path / "victim"
    victim.mkdir()
    arc = _tar_of(tmp_path / "a.tar", ("link", str(victim)), ("link/evil", b"x"))
    r, _ = _run_tar_extract(tmp_path, arc, fake=fake)
    assert r.returncode != 0  # two members want the same path
    assert not list(victim.iterdir())


@pytest.mark.parametrize("fake", [False, True], ids=["real-tar", "fake-tar"])
def test_tar_extract_does_not_follow_a_link_with_the_name_of_a_later_file(tmp_path: Path, fake: bool) -> None:
    victim = tmp_path / "victim"
    victim.write_text("mine")
    arc = _tar_of(tmp_path / "a.tar", ("f", str(victim)), ("f", b"x"), ("../bad", b"x"))
    r, _ = _run_tar_extract(tmp_path, arc, fake=fake)  # ../bad makes the real tar fail too
    assert r.returncode != 0
    assert victim.read_text() == "mine"


def test_tar_extract_fallback_replaces_a_link_the_failed_tar_left(tmp_path: Path) -> None:
    # tar can put a link in place and then fail: the file of that name must replace it, not go through it
    victim = tmp_path / "victim"
    victim.write_text("mine")
    fake = _tar_that_cannot_extract(tmp_path) / "tar"
    fake.write_text(fake.read_text().replace("exit 2", f"ln -s '{victim}' '{tmp_path}/out/f'; exit 2"))
    arc = _tar_of(tmp_path / "a.tar", ("f", b"x"))
    out = tmp_path / "out"
    out.mkdir()
    r = subprocess.run(
        ["sh", "-c", _tar_extract_fn() + '\ntar_extract "$1" "$2"', "x", str(arc), str(out)],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": f"{fake.parent}:{os.environ['PATH']}"},
    )
    assert r.returncode == 0, r.stderr
    assert victim.read_text() == "mine"
    assert not (out / "f").is_symlink() and (out / "f").read_text() == "x"


def test_tar_extract_fallback_makes_the_parent_of_a_link(tmp_path: Path) -> None:
    # the archive lists the link before anything else in its directory, and has no entry for the directory itself
    r, out = _run_tar_extract(tmp_path, _tar_of(tmp_path / "a.tar", ("bin/npm", "../lib/npm.js")), fake=True)
    assert r.returncode == 0, r.stderr
    assert os.readlink(out / "bin" / "npm") == "../lib/npm.js"


def test_tar_extract_fallback_keeps_an_owner_only_program_executable(tmp_path: Path) -> None:
    exe = tmp_path / "pkg" / "exe"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o700)  # listed as -rwx------: no "-x" in it
    arc = tmp_path / "a.tar"
    subprocess.run(["tar", "-cf", str(arc), "-C", str(exe.parent), "exe"], check=True)
    r, out = _run_tar_extract(tmp_path, arc, fake=True)
    assert r.returncode == 0, r.stderr
    assert (out / "exe").stat().st_mode & 0o100


def test_a_stale_lock_takes_the_stage_dir_the_killed_install_left(tmp_path: Path) -> None:
    # SIGKILL skips the trap: a from-git checkout or a Go unpacked in DATA/tmp stays until the next run takes the lock
    lock = _stale_lock(tmp_path)
    left = tmp_path / DATA_REL / "tmp" / "k3code-go.Ab12Cd" / "go"
    left.mkdir(parents=True)
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", env_extra={"TMPDIR": str(tmp_path / "tmp")})
    assert r.returncode == 0, r.stderr
    assert "taking over the install lock" in r.stderr and "the build scratch an interrupted install left" in r.stderr
    assert not (tmp_path / DATA_REL / "tmp").exists()
    assert not lock.exists()


def test_check_reports_the_node_floor_of_20(tmp_path: Path) -> None:
    r = run(tmp_path, INSTALL, "--check")
    assert r.returncode == 0, r.stderr
    assert "node 20+ with npm" in r.stderr
    assert "node 18" not in r.stderr


def _check_without_node(tmp_path: Path, ldd_says: str, loader_file_exists: bool) -> str:
    """--check on a Linux host with no node, a network tool, an `ldd` that prints LDD_SAYS and, when
    LOADER_FILE_EXISTS, a /lib/ld-musl-* file (what Debian/Ubuntu's musl package puts on a glibc system)."""
    real_ls = shutil.which("ls")
    stub_bin(tmp_path, "ldd", f"cat <<'EOF'\n{ldd_says}\nEOF\nexit 1\n")
    stub_bin(
        tmp_path,
        "ls",
        f'case "$*" in */ld-musl-*) exit {0 if loader_file_exists else 2} ;; esac\nexec {real_ls} "$@"\n',
    )
    r = run(
        tmp_path,
        INSTALL,
        "--check",
        env_extra={"PATH": _path_without(tmp_path, "node")},
        drop=("K3_NO_DOWNLOAD",),
        path_front=tmp_path / "stubbin",
    )
    assert r.returncode == 0, r.stderr
    (line,) = [ln for ln in r.stderr.splitlines() if "node 20+ with npm" in ln]
    return line


@linux_only
def test_a_glibc_host_with_the_musl_package_still_gets_a_private_node(tmp_path: Path) -> None:
    line = _check_without_node(tmp_path, "ldd (Debian GLIBC 2.36-9+deb12u10) 2.36", loader_file_exists=True)
    assert "a private Node 22 is fetched" in line


@linux_only
def test_a_musl_host_gets_no_private_node(tmp_path: Path) -> None:
    line = _check_without_node(
        tmp_path, "musl libc (x86_64)\nVersion 1.2.5\nDynamic Program Loader", loader_file_exists=False
    )
    assert "optional: builds the TUI" in line


def test_uninstall_removes_presetup_leftovers_and_keeps_user_data(tmp_path: Path) -> None:
    assert run(tmp_path, INSTALL, "--from-source", "--yes").returncode == 0
    data = tmp_path / ".local" / "share" / "k3code"
    (data / "presetup").mkdir(exist_ok=True)
    (data / "presetup" / "chromium-marker").write_text("ok\n")
    (data / "browsers" / "chromium-1").mkdir(parents=True, exist_ok=True)
    (data / "browsers" / "chromium-1" / "chrome").write_text("binary\n")
    (tmp_path / ".k3code").mkdir(exist_ok=True)
    (tmp_path / ".k3code" / "config.yaml").write_text("x: 1\n")
    (tmp_path / ".config" / "k3code").mkdir(parents=True)
    (tmp_path / ".config" / "k3code" / "env").write_text("EXAMPLE_NAME=placeholder\n")

    r = run(tmp_path, UNINSTALL)
    assert r.returncode == 0, r.stderr
    assert not data.exists()  # presetup markers and the browser location go with the install
    assert (tmp_path / ".k3code" / "config.yaml").is_file()
    assert (tmp_path / ".config" / "k3code" / "env").is_file()
    assert run(tmp_path, UNINSTALL, "--purge", "--yes").returncode == 0
    assert not (tmp_path / ".k3code").exists()
    assert not (tmp_path / ".config" / "k3code").exists()


def test_presetup_shows_the_doctor_subset_and_ignores_its_status(tmp_path: Path) -> None:
    r = run(tmp_path, INSTALL, "--from-source", "--yes")
    assert r.returncode == 0, r.stderr  # the stub doctor exits 1; the install still succeeds
    assert "health subset" in r.stderr
    assert "browser: stub" in r.stderr


def test_with_tools_runs_the_tools_step_when_a_config_exists(tmp_path: Path) -> None:
    (tmp_path / ".k3code").mkdir()
    (tmp_path / ".k3code" / "config.yaml").write_text("{}\n")
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", "--with-tools")
    assert r.returncode == 0, r.stderr
    call = re.search(r"stub-setup: (.*)", r.stderr)
    assert call is not None, r.stderr
    args = call.group(1).split()
    assert args[:4] == ["setup", "--step", "tools", "--non-interactive"]
    assert args[4] == "--answers"
    assert args[6:] == ["--no-probe"]
    assert not Path(args[5]).exists()  # the answers file goes with the install's cleanup


def test_with_tools_leaves_a_first_install_to_onboarding(tmp_path: Path) -> None:
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", "--with-tools")
    assert r.returncode == 0, r.stderr
    assert "stub-setup:" not in r.stderr
    assert "first run's onboarding" in r.stderr
    assert not (tmp_path / ".k3code" / "config.yaml").exists()


CHROMIUM_MARKER = Path("presetup") / "chromium-1.63.0"


def test_chromium_is_on_by_default_at_a_version_independent_location(tmp_path: Path) -> None:
    r = run(tmp_path, INSTALL, "--from-source", "--yes")
    assert r.returncode == 0, r.stderr
    data = tmp_path / ".local" / "share" / "k3code"
    assert (data / CHROMIUM_MARKER).is_file()
    assert "Chromium stub" in r.stderr
    # outside versions/: an update prunes old versions but keeps the browser
    assert not any(p.name == "chromium-1.63.0" for p in (data / "versions").rglob("*"))


def test_chromium_opt_outs_write_no_marker(tmp_path: Path) -> None:
    skipped = tmp_path / "skip"
    skipped.mkdir()
    r = run(skipped, INSTALL, "--from-source", "--yes", env_extra={"K3CODE_SKIP_CHROMIUM": "1"})
    assert r.returncode == 0, r.stderr
    assert "Chromium skipped" in r.stderr
    assert not (skipped / ".local" / "share" / "k3code" / CHROMIUM_MARKER).exists()

    minimal = tmp_path / "minimal"
    minimal.mkdir()
    m = run(minimal, INSTALL, "--from-source", "--yes", "--minimal")
    assert m.returncode == 0, m.stderr
    assert not (minimal / ".local" / "share" / "k3code" / CHROMIUM_MARKER).exists()


def _seed_chromium(home: Path, body: str) -> None:
    """An earlier run's Chromium (its marker and a headless shell that runs ``body``) so presetup only probes it."""
    data = home / ".local" / "share" / "k3code"
    (data / CHROMIUM_MARKER).parent.mkdir(parents=True)
    (data / CHROMIUM_MARKER).write_text("1.63.0\n")
    shell = data / "browsers" / "chromium_headless_shell-1" / "chrome-headless-shell-linux64" / "chrome-headless-shell"
    shell.parent.mkdir(parents=True)
    shell.write_text("#!/bin/sh\n" + body)
    shell.chmod(0o755)


@linux_only
def test_chromium_that_cannot_start_is_a_warning_that_names_the_libraries(tmp_path: Path) -> None:
    """#113: the download works but the loader lacks libnspr4 and friends; the install said "Chromium installed" and
    stayed silent. Now it starts the shell once, names what ldd finds missing, and still exits 0."""
    _seed_chromium(tmp_path, "echo 'error while loading shared libraries: libnspr4.so' >&2\nexit 127\n")
    ldd = stub_bin(
        tmp_path,
        "ldd",
        "echo '\tlibc.so.6 => /lib/libc.so.6 (0x1)'\n"
        "echo '\tlibnspr4.so => not found'\n"
        "echo '\tlibasound.so.2 => not found'\n",
    )
    r = run(tmp_path, INSTALL, "--from-source", "--yes", path_front=ldd)
    assert r.returncode == 0, r.stderr
    assert "Chromium is downloaded but cannot start" in r.stderr
    assert "libnspr4.so libasound.so.2" in r.stderr and "libc.so.6" not in r.stderr.split("cannot start")[1]
    assert "Chromium already installed" not in r.stderr  # no success line for a browser that cannot run


@linux_only
def test_chromium_that_fails_for_another_reason_is_still_a_warning(tmp_path: Path) -> None:
    _seed_chromium(tmp_path, "echo 'Illegal instruction' >&2\nexit 132\n")
    ldd = stub_bin(tmp_path, "ldd", "echo '\tlibc.so.6 => /lib/libc.so.6 (0x1)'\n")
    r = run(tmp_path, INSTALL, "--from-source", "--yes", path_front=ldd)
    assert r.returncode == 0, r.stderr
    assert "Chromium is downloaded but failed to run" in r.stderr and "Illegal instruction" in r.stderr


@linux_only
def test_chromium_that_starts_is_reported_as_installed(tmp_path: Path) -> None:
    _seed_chromium(tmp_path, "echo 'Google Chrome for Testing 1'\n")
    r = run(tmp_path, INSTALL, "--from-source", "--yes")
    assert r.returncode == 0, r.stderr
    assert "Chromium already installed" in r.stderr
    assert "cannot start" not in r.stderr and "failed to run" not in r.stderr


def test_uninstall_removes_the_chromium_location(tmp_path: Path) -> None:
    assert run(tmp_path, INSTALL, "--from-source", "--yes").returncode == 0
    data = tmp_path / ".local" / "share" / "k3code"
    assert (data / CHROMIUM_MARKER).is_file()
    assert run(tmp_path, UNINSTALL).returncode == 0
    assert not data.exists()


def test_presetup_doctor_sees_a_custom_prefix_data_dir(tmp_path: Path) -> None:
    # with --prefix the browser location is under that prefix, so the doctor must be told the data dir explicitly
    prefix = tmp_path / "custom"
    r = run(tmp_path, INSTALL, "--from-source", "--yes", "--prefix", str(prefix))
    assert r.returncode == 0, r.stderr
    assert f"data={prefix / 'share' / 'k3code'}" in r.stderr


def test_unit_files_share_one_restart_budget_and_a_recovery_unit(tmp_path, monkeypatch):
    """P1-2: the repo copies, the rendered unit and the recovery unit agree; systemd gives up one start after the
    daemon's own storm guard (safe mode), and the recovery unit starts the daemon again after a cooldown."""
    from k3code import daemon, service

    main_repo = (REPO / "install" / "systemd" / "k3code.service").read_text()
    recover_repo = (REPO / "install" / "systemd" / "k3code-recover.service").read_text()
    policy = ("StartLimitIntervalSec=", "StartLimitBurst=", "Restart=", "RestartSec=", "OnFailure=")

    def lines(text: str) -> list[str]:
        return [ln for ln in text.splitlines() if ln.startswith(policy)]

    assert lines(main_repo) == lines(service.render_unit("/usr/bin/k3code daemon"))
    assert service.START_LIMIT_BURST == daemon.RESTART_LIMIT + 1
    assert service.START_LIMIT_INTERVAL_S == int(daemon.RESTART_WINDOW_S)  # noqa: SIM300
    assert "OnFailure=k3code-recover.service" in main_repo
    assert recover_repo == service.render_recover_unit()
    assert "reset-failed k3code.service" in recover_repo and "systemctl --user start k3code.service" in recover_repo

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(service, "_systemctl", lambda *a: subprocess.CompletedProcess(a, 0, "", ""))  # no real manager
    service.install()
    recover = tmp_path / "cfg" / "systemd" / "user" / "k3code-recover.service"
    assert recover.read_text() == service.render_recover_unit()
    service.uninstall()
    assert not recover.exists()


def test_passwordless_sudo_is_never_used_for_bubblewrap(tmp_path: Path) -> None:
    # a passwordless sudo is not consent: no sudo call at all without a person saying yes at a terminal
    sudo_log = tmp_path / "sudo.log"
    sudo = stub_bin(tmp_path, "sudo", f'echo "sudo $*" >>"{sudo_log}"\nexit 0\n')
    r = run(tmp_path, INSTALL, "--from-source", "--yes", env_extra={"K3_BWRAP": "/nonexistent/bwrap"}, path_front=sudo)
    assert r.returncode == 0, r.stderr
    assert not sudo_log.exists()


DATA_REL = Path(".local") / "share" / "k3code"


def test_root_is_refused_unless_allow_root(tmp_path: Path) -> None:
    ids = stub_bin(tmp_path, "id", 'case "$1" in -u) echo 0 ;; -un) echo root ;; *) echo "uid=0(root)" ;; esac\n')
    home = tmp_path / "home"
    home.mkdir()
    r = run(home, INSTALL, "--from-source", "--minimal", path_front=ids)
    assert r.returncode != 0
    assert "refusing to run as root" in r.stderr
    assert not (home / ".local").exists()  # refused before anything was written
    ok = run(home, INSTALL, "--from-source", "--minimal", "--allow-root", path_front=ids)
    assert ok.returncode == 0, ok.stderr
    assert (home / DATA_REL / "current").is_symlink()


def test_sudo_with_someone_elses_home_is_refused(tmp_path: Path) -> None:
    # `sudo -u bob` keeping alice's HOME: the install would land in a home that does not belong to the running user
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", env_extra={"SUDO_USER": "alice"})
    assert r.returncode != 0
    assert "through sudo" in r.stderr
    assert not (tmp_path / DATA_REL).exists()


def test_a_held_install_lock_stops_a_second_install(tmp_path: Path) -> None:
    lock = tmp_path / DATA_REL / ".install.lock"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(f"{os.getpid()}\n")  # a live process holds it
    r = run(tmp_path, INSTALL, "--from-source", "--minimal")
    assert r.returncode != 0
    assert "another install" in r.stderr and str(os.getpid()) in r.stderr
    assert not (tmp_path / DATA_REL / "versions").exists()
    assert lock.is_dir()  # someone else's lock is never removed


def test_a_lock_left_by_a_killed_install_is_taken_over(tmp_path: Path) -> None:
    # SIGKILL mid-install leaves the lock (with its pid) and a version without .complete: the next run goes on
    data = tmp_path / DATA_REL
    lock = data / ".install.lock"
    lock.mkdir(parents=True)
    dead = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True).stdout.strip()
    (lock / "pid").write_text(f"{dead}\n")
    half = data / "versions" / "0.0.0-half"
    (half / "venv").mkdir(parents=True)
    done = data / "versions" / "0.0.0-done"
    done.mkdir()
    (done / ".complete").write_text("0.0.0-done\n")
    (data / "current").symlink_to(done)
    r = run(tmp_path, INSTALL, "--from-source", "--minimal")
    assert r.returncode == 0, r.stderr
    assert "taking over the install lock" in r.stderr and f"pid {dead}" in r.stderr
    assert not half.exists() and "unfinished version 0.0.0-half" in r.stderr
    assert (done / ".complete").is_file()  # the previous version stays (rollback)
    assert os.readlink(data / "current") != str(done)
    assert (data / "current").is_symlink() and not lock.exists()


def test_a_lock_without_a_pid_is_taken_over_only_when_old(tmp_path: Path) -> None:
    lock = tmp_path / DATA_REL / ".install.lock"
    lock.mkdir(parents=True)  # an install killed between mkdir and writing its pid
    young = run(tmp_path, INSTALL, "--from-source", "--minimal")
    assert young.returncode != 0
    assert "without a pid" in young.stderr and "rm -r" in young.stderr
    old = time.time() - 7 * 3600
    os.utime(lock, (old, old))
    r = run(tmp_path, INSTALL, "--from-source", "--minimal")
    assert r.returncode == 0, r.stderr
    assert "taking over the install lock" in r.stderr and "older than 6 hours" in r.stderr


def _lock_of(tmp_path: Path, pid: int, start: str, tui_tmp: str) -> Path:
    """The lock a killed install left: pid, start time, the TUI build dir it recorded (made under tmp_path/tmp)."""
    lock = tmp_path / DATA_REL / ".install.lock"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(f"{pid}\n")
    (lock / "start").write_text(f"{start}\n")
    (tmp_path / tui_tmp).mkdir(parents=True)
    (lock / "tui_tmp").write_text(f"{tmp_path / tui_tmp}\n")
    return lock


def test_a_lock_whose_pid_now_names_another_process_is_taken_over(tmp_path: Path) -> None:
    # the killed install's pid went to an unrelated live process (here pytest): its start time is not the lock's
    lock = _lock_of(tmp_path, os.getpid(), "0", "tmp/k3code-tui.Ab12Cd")
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", env_extra={"TMPDIR": str(tmp_path / "tmp")})
    assert r.returncode == 0, r.stderr
    assert "taking over the install lock" in r.stderr and f"pid {os.getpid()} now belongs to another" in r.stderr
    assert not (tmp_path / "tmp" / "k3code-tui.Ab12Cd").exists() and "removed the TUI build directory" in r.stderr
    assert not lock.exists()


@pytest.mark.parametrize(
    ("recorded", "removed"),
    [
        ("tmp/k3code-tui.Ab12Cd", True),  # the control: a k3code-tui.* directly in TMPDIR goes
        ("tmp/not-k3code", False),
        ("tmp/sub/k3code-tui.Zz99", False),
        ("elsewhere/k3code-tui.Zz99", False),
    ],
)
def test_only_a_tui_build_dir_directly_in_tmpdir_is_removed_with_a_stale_lock(
    tmp_path: Path, recorded: str, removed: bool
) -> None:
    dead = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True).stdout.strip()
    _lock_of(tmp_path, int(dead), "", recorded)
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", env_extra={"TMPDIR": str(tmp_path / "tmp")})
    assert r.returncode == 0, r.stderr
    assert "taking over the install lock" in r.stderr
    assert ("removed the TUI build directory" in r.stderr) is removed
    assert (tmp_path / recorded).exists() is not removed


def test_a_tui_build_dir_is_removed_when_tmpdir_ends_in_a_slash(tmp_path: Path) -> None:
    # macOS TMPDIR ends in "/", so mktemp recorded "<tmp>//k3code-tui.X" and the strict prefix check refused it
    dead = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True).stdout.strip()
    lock = _lock_of(tmp_path, int(dead), "", "tmp/k3code-tui.Ab12Cd")
    (lock / "tui_tmp").write_text(f"{tmp_path / 'tmp'}//k3code-tui.Ab12Cd\n")
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", env_extra={"TMPDIR": f"{tmp_path / 'tmp'}/"})
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / "tmp" / "k3code-tui.Ab12Cd").exists() and "removed the TUI build directory" in r.stderr


# What install.sh records in its lock (<kind>_tmp) for each scratch path it makes in TMPDIR as k3code-<kind>.XXXXXX.
SCRATCH_FILES = ("giterr", "reqs")
SCRATCH_KINDS = ("tui", "src", "giterr", "uv", "node", "go", "reqs")


def _stale_lock(tmp_path: Path) -> Path:
    lock = tmp_path / DATA_REL / ".install.lock"
    lock.mkdir(parents=True)
    dead = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True).stdout.strip()
    (lock / "pid").write_text(f"{dead}\n")
    return lock


@pytest.mark.parametrize("kind", SCRATCH_KINDS)
def test_a_stale_lock_takes_every_scratch_path_the_killed_install_recorded(tmp_path: Path, kind: str) -> None:
    # SIGKILL skips the trap: the checkout fetched into TMPDIR (236 MB with node_modules), its git error file and the
    # uv, Node and Go downloads stayed there for good, because only the TUI build dir was recorded
    lock = _stale_lock(tmp_path)
    path = tmp_path / "tmp" / f"k3code-{kind}.Ab12Cd"
    path.parent.mkdir()
    refs = path.with_name(path.name + ".refs")  # without git, the HTTPS ref list lives next to the git error file
    if kind in SCRATCH_FILES:
        path.write_text("x\n")
    else:
        (path / "sub").mkdir(parents=True)
    if kind == "giterr":
        refs.write_text("x\n")
    (lock / f"{kind}_tmp").write_text(f"{path}\n")
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", env_extra={"TMPDIR": str(tmp_path / "tmp")})
    assert r.returncode == 0, r.stderr
    assert "taking over the install lock" in r.stderr and re.search(f"removed .*{re.escape(str(path))}", r.stderr)
    assert not path.exists() and not refs.exists()
    assert not lock.exists()


@pytest.mark.parametrize(
    ("recorded", "removed"),
    [
        ("tmp/k3code-src.Ab12Cd", True),  # the control: a k3code-src.* directly in TMPDIR goes
        ("tmp/k3code-tui.Ab12Cd", False),  # another kind's name under this kind's record
        ("tmp/not-k3code", False),
        ("tmp/sub/k3code-src.Zz99", False),
        ("elsewhere/k3code-src.Zz99", False),
    ],
)
def test_only_a_scratch_path_of_the_recorded_kind_directly_in_tmpdir_is_removed(
    tmp_path: Path, recorded: str, removed: bool
) -> None:
    lock = _stale_lock(tmp_path)
    (tmp_path / recorded).mkdir(parents=True)
    (lock / "src_tmp").write_text(f"{tmp_path / recorded}\n")
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", env_extra={"TMPDIR": str(tmp_path / "tmp")})
    assert r.returncode == 0, r.stderr
    assert "taking over the install lock" in r.stderr
    assert (tmp_path / recorded).exists() is not removed


@pytest.mark.parametrize("slash", ["", "/"])  # macOS TMPDIR ends in "/"
def test_a_sigkilled_from_git_install_leaves_nothing_in_tmpdir_once_the_next_run_took_over(
    tmp_path: Path, slash: str
) -> None:
    src = _source_repo(tmp_path)
    url = f"file://{src}"
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    env = {"TMPDIR": f"{tmp}{slash}"}
    # the fetch is where the checkout and the git error file exist and the build has not started: kill the whole
    # process group there (the stub is in it), so install.sh cannot run its exit trap
    real = shutil.which("git")
    killer = stub_bin(tmp_path, "git", f'case "$*" in *" fetch "*) kill -9 0 ;; esac\nexec "{real}" "$@"\n')
    killed = run(tmp_path, INSTALL, "--from-git", url, "--ref", "main", "--minimal", env_extra=env, path_front=killer)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    left = sorted(p.name.rpartition(".")[0] for p in tmp.iterdir())
    assert left == ["k3code-giterr"], left  # the run really was killed with its scratch in place
    # the checkout, where the TUI and k3 build, is staged in DATA/tmp (a noexec TMPDIR cannot run them, issue #116)
    stage = tmp_path / DATA_REL / "tmp"
    assert sorted(p.name.rpartition(".")[0] for p in stage.iterdir()) == ["k3code-src"]
    assert (tmp_path / DATA_REL / ".install.lock").is_dir()
    again = run(tmp_path, INSTALL, "--from-git", url, "--ref", "main", "--minimal", env_extra=env)
    assert again.returncode == 0, again.stderr
    assert "taking over the install lock" in again.stderr
    assert list(tmp.iterdir()) == []
    assert not stage.exists()
    assert not (tmp_path / DATA_REL / ".install.lock").exists()


def test_a_lock_k3code_update_holds_stops_the_installer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # one lock format for both: install.sh reads the pid and start time update.py wrote, and still refuses
    from k3code import update as upd

    monkeypatch.setenv("K3CODE_DATA", str(tmp_path / DATA_REL))
    with upd.install_lock():
        # the start time install.sh compares with its own reading of the pid: without it the pid alone would hold
        assert (tmp_path / DATA_REL / ".install.lock" / "start").read_text().strip() == upd._process_start(os.getpid())
        (tmp_path / "tmp" / "k3code-tui.Ab12Cd").mkdir(parents=True)
        (tmp_path / DATA_REL / ".install.lock" / "tui_tmp").write_text(f"{tmp_path / 'tmp' / 'k3code-tui.Ab12Cd'}\n")
        r = run(tmp_path, INSTALL, "--from-source", "--minimal", env_extra={"TMPDIR": str(tmp_path / "tmp")})
        assert (tmp_path / DATA_REL / ".install.lock" / "pid").is_file()
    assert r.returncode != 0
    assert "another install" in r.stderr and str(os.getpid()) in r.stderr
    assert (tmp_path / "tmp" / "k3code-tui.Ab12Cd").is_dir()


@linux_only
def test_a_command_name_with_spaces_and_parentheses_keeps_its_lock(tmp_path: Path) -> None:
    # /proc/<pid>/stat field 2 is the command name: install.sh must count the fields from its last ")"
    from k3code import update as upd

    # The name is set with prctl(PR_SET_NAME), not by running a renamed copy of `sleep`: where sleep is BusyBox, a copy
    # does not know which applet it is.
    code = (
        "import ctypes, time; ctypes.CDLL(None).prctl(15, b'a) (b c', 0, 0, 0)\n"
        "print('ready', flush=True); time.sleep(30)"
    )
    holder = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
        assert Path(f"/proc/{holder.pid}/stat").read_text().startswith(f"{holder.pid} (a) (b c) ")
        lock = _lock_of(tmp_path, holder.pid, upd._process_start(holder.pid), "tmp/k3code-tui.Ab12Cd")
        r = run(tmp_path, INSTALL, "--from-source", "--minimal", env_extra={"TMPDIR": str(tmp_path / "tmp")})
    finally:
        holder.kill()
        holder.wait()
    assert r.returncode != 0
    assert f"is running (pid {holder.pid})" in r.stderr
    assert lock.is_dir() and (tmp_path / "tmp" / "k3code-tui.Ab12Cd").is_dir()


def test_the_install_lock_is_released_after_a_run(tmp_path: Path) -> None:
    assert run(tmp_path, INSTALL, "--from-source", "--minimal").returncode == 0
    assert not (tmp_path / DATA_REL / ".install.lock").exists()
    assert run(tmp_path, INSTALL, "--from-source", "--minimal").returncode == 0  # the next run gets it


def test_a_foreign_k3code_in_bin_is_kept_unless_force(tmp_path: Path) -> None:
    mine = tmp_path / ".local" / "bin" / "k3code"
    mine.parent.mkdir(parents=True)
    mine.write_text("#!/bin/sh\necho someone else's k3code\n")
    r = run(tmp_path, INSTALL, "--from-source", "--minimal")
    assert r.returncode == 0, r.stderr
    assert "not a link into" in r.stderr
    assert not mine.is_symlink() and "someone else" in mine.read_text()
    forced = run(tmp_path, INSTALL, "--from-source", "--minimal", "--force")
    assert forced.returncode == 0, forced.stderr
    assert mine.is_symlink() and os.readlink(mine).startswith(str(tmp_path / DATA_REL))


def _mini_checkout(root: Path) -> Path:
    """A committed k3code-shaped checkout carrying this installer; edits to it give new (dirty) versions."""
    src = root / "src"
    (src / "core").mkdir(parents=True)
    (src / "install").mkdir()
    (src / "core" / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    (src / "VERSION").write_text("9.9.9\n")
    shutil.copy(INSTALL, src / "install" / "install.sh")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git = ["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True, env=env)
    subprocess.run([*git, "add", "-A"], check=True, env=env)
    subprocess.run([*git, "commit", "-qm", "init"], check=True, env=env)
    return src


def _fake_systemd(root: Path, home: Path) -> tuple[Path, Path, Path]:
    """A k3code.service unit file plus a systemctl stub: active, MainPID read from a file, every call logged."""
    unit = home / ".config" / "systemd" / "user" / "k3code.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\nExecStart=/bin/true\n")
    calls, pidfile = root / "systemctl.log", root / "mainpid"
    pidfile.write_text("0\n")
    body = f'echo "systemctl $*" >>"{calls}"\ncase "$*" in *show*MainPID*) cat "' + str(pidfile) + '" ;; esac\nexit 0\n'
    return stub_bin(root, "systemctl", body), calls, pidfile


@linux_only
def test_activation_restarts_a_running_daemon_and_keeps_its_version(tmp_path: Path) -> None:
    src = _mini_checkout(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    stubs, calls, pidfile = _fake_systemd(tmp_path, home)
    versions = home / DATA_REL / "versions"

    def install() -> subprocess.CompletedProcess[str]:
        r = run(home, src / "install" / "install.sh", "--from-source", "--minimal", path_front=stubs)
        assert r.returncode == 0, r.stderr
        return r

    install()
    v1 = (home / DATA_REL / "current").resolve().name
    (src / "VERSION").write_text("9.9.9\n\n")  # uncommitted edit: a second version
    install()
    log = calls.read_text()
    assert "systemctl --user reset-failed k3code.service" in log
    assert "systemctl --user restart k3code.service" in log

    daemon = subprocess.Popen(["sleep", "60"], cwd=versions / v1)  # the "daemon" still runs from the first version
    try:
        pidfile.write_text(f"{daemon.pid}\n")
        (src / "VERSION").write_text("9.9.9\n\n\n")  # a third version: v1 is neither current nor previous
        r = install()
        assert (versions / v1).is_dir(), r.stderr
        assert "still executes from it" in r.stderr
    finally:
        daemon.kill()
        daemon.wait()
    restarts = calls.read_text().count("restart k3code.service")
    install()  # the same version again: nothing switched, so no restart
    assert calls.read_text().count("restart k3code.service") == restarts


# mv stand-ins: GNU mv (-T), BSD/macOS mv (no -T; -h does the same), and an mv with neither (the ln -sfn fallback).
# Each logs where DATA/current points at the moment it is asked to replace it, then does the move with the real mv.
MV_FLAVOURS = {
    "gnu": "",
    "bsd": '  -T) echo "mv: illegal option -- T" >&2; exit 64 ;;\n  -h) shift; exec "$REAL_MV" -T "$@" ;;\n',
    "none": '  -T | -h) echo "mv: illegal option" >&2; exit 64 ;;\n',
}


@pytest.mark.parametrize("flavour", sorted(MV_FLAVOURS))
def test_switching_versions_replaces_current_in_one_rename(tmp_path: Path, flavour: str) -> None:
    real_mv = shutil.which("mv")
    assert real_mv
    seen = tmp_path / "mv.log"
    body = (
        f'REAL_MV="{real_mv}"\nfor a; do last=$a; done\n'
        f'case "$last" in */current) printf "%s %s\\n" "$1" "$(readlink "$last")" >>"{seen}" ;; esac\n'
        f'case "$1" in\n{MV_FLAVOURS[flavour]}esac\nexec "$REAL_MV" "$@"\n'
    )
    stubs = stub_bin(tmp_path, "mv", body)
    src = _mini_checkout(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    current = home / DATA_REL / "current"
    assert run(home, src / "install" / "install.sh", "--from-source", "--minimal", path_front=stubs).returncode == 0
    v1 = os.readlink(current)
    (src / "VERSION").write_text("9.9.9\n\n")  # uncommitted edit: a second version
    r = run(home, src / "install" / "install.sh", "--from-source", "--minimal", path_front=stubs)
    assert r.returncode == 0, r.stderr
    v2 = os.readlink(current)
    assert v2 != v1 and Path(v2).name in r.stderr and (Path(v2) / ".complete").is_file()
    assert not [p.name for p in (home / DATA_REL).iterdir() if p.name.startswith(".current.")]  # no temp link left
    if flavour != "none":
        # the rename over the old link is what switches versions: until that instant readers still see v1
        assert f"{'-T' if flavour == 'gnu' else '-h'} {v1}" in seen.read_text().splitlines()


def _path_without(root: Path, name: str) -> str:
    """This PATH with NAME hidden: each directory holding NAME is replaced by a link farm of everything else."""
    dirs = []
    for i, d in enumerate(os.environ["PATH"].split(os.pathsep)):
        if d and (Path(d) / name).exists():
            farm = root / f"path-without-{name}-{i}"
            farm.mkdir()
            for entry in Path(d).iterdir():
                if entry.name != name:
                    (farm / entry.name).symlink_to(entry)
            d = str(farm)
        dirs.append(d)
    return os.pathsep.join(dirs)


@linux_only
@pytest.mark.serial  # a pty as the controlling terminal
@pytest.mark.skipif(shutil.which("setsid") is None, reason="needs util-linux setsid")
@pytest.mark.parametrize("answer", ["y", "n"])
def test_bwrap_install_is_asked_on_the_terminal_though_stdin_is_not_one(tmp_path: Path, answer: str) -> None:
    # install.sh runs main with stdin from /dev/null (curl | sh has the script there): the question about sudo goes
    # to the controlling terminal, /dev/tty, and only a yes typed there runs sudo
    sudo_log = tmp_path / "sudo.log"
    stubs = stub_bin(tmp_path, "sudo", f'echo "sudo $*" >>"{sudo_log}"\nexit 0\n')
    stub_bin(tmp_path, "dnf", "exit 0\n")  # a package manager to name; the sudo stub never runs it
    env = {
        "PATH": f"{stubs}{os.pathsep}{_path_without(tmp_path, 'bwrap')}",
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / ".config"),
        "K3_STUB_VENV": "1",
        "K3_SKIP_TUI": "1",
        "K3_SKIP_GO": "1",
        "K3_SKIP_K3D": "1",
        "K3_NO_GH": "1",
    }  # no K3_NO_DOWNLOAD: that means --no-install-deps, which never offers bubblewrap
    master, slave = os.openpty()
    try:
        # setsid --ctty: a new session whose controlling terminal is the pty, so the installer can open /dev/tty
        proc = subprocess.Popen(
            ["setsid", "--ctty", "sh", str(INSTALL), "--from-source", "--minimal"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
        )
        os.close(slave)
        slave = -1
        out, answered = b"", False
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 1)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError:  # EIO: every writer to the terminal is gone
                    break
                if not chunk:
                    break
                out += chunk
                if not answered and b"[y/N]" in out:
                    os.write(master, answer.encode() + b"\n")
                    answered = True
            elif proc.poll() is not None:
                break
        if proc.poll() is None:
            proc.kill()
        rc = proc.wait()
    finally:
        os.close(master)
        if slave >= 0:
            os.close(slave)
    text = out.decode(errors="replace")
    assert rc == 0, text
    assert "Install bubblewrap now with sudo" in text
    if answer == "y":
        assert "sudo dnf install -y bubblewrap" in sudo_log.read_text()
    else:
        assert not sudo_log.exists()
        assert "needs root to install" in text


@linux_only
@pytest.mark.serial  # a pty as the controlling terminal
@pytest.mark.skipif(shutil.which("setsid") is None, reason="needs util-linux setsid")
def test_bwrap_install_is_not_asked_when_stdout_and_stderr_are_redirected(tmp_path: Path) -> None:
    # wsl.exe gives the Linux side a terminal even for a redirected install.ps1: nobody sees the question, so none is
    # asked (it used to wait forever)
    sudo_log = tmp_path / "sudo.log"
    stubs = stub_bin(tmp_path, "sudo", f'echo "sudo $*" >>"{sudo_log}"\nexit 0\n')
    stub_bin(tmp_path, "dnf", "exit 0\n")
    env = {
        "PATH": f"{stubs}{os.pathsep}{_path_without(tmp_path, 'bwrap')}",
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / ".config"),
        "K3_STUB_VENV": "1",
        "K3_SKIP_TUI": "1",
        "K3_SKIP_GO": "1",
        "K3_SKIP_K3D": "1",
        "K3_NO_GH": "1",
    }
    master, slave = os.openpty()
    log = tmp_path / "install.log"
    try:
        with log.open("wb") as out:
            proc = subprocess.Popen(
                ["setsid", "--ctty", "sh", str(INSTALL), "--from-source", "--minimal"],
                stdin=slave,  # the controlling terminal is there and /dev/tty opens; only the output is redirected
                stdout=out,
                stderr=out,
                env=env,
            )
            try:
                rc = proc.wait(timeout=90)
            except subprocess.TimeoutExpired:
                proc.kill()
                rc = proc.wait()
                pytest.fail(f"the installer waited for an answer nobody could see:\n{log.read_text(errors='replace')}")
    finally:
        os.close(master)
        os.close(slave)
    text = log.read_text(errors="replace")
    assert rc == 0, text
    assert "Install bubblewrap now with sudo" not in text
    assert not sudo_log.exists()
    assert "needs root to install" in text


def test_no_systemctl_call_without_a_k3code_unit(tmp_path: Path) -> None:
    calls = tmp_path / "systemctl.log"
    stubs = stub_bin(tmp_path, "systemctl", f'echo "systemctl $*" >>"{calls}"\nexit 0\n')
    assert run(tmp_path, INSTALL, "--from-source", "--minimal", path_front=stubs).returncode == 0
    assert not calls.exists()


def test_purge_without_yes_and_without_a_terminal_is_refused(tmp_path: Path) -> None:
    assert run(tmp_path, INSTALL, "--from-source", "--minimal").returncode == 0
    (tmp_path / ".k3code").mkdir(exist_ok=True)
    (tmp_path / ".k3code" / "config.yaml").write_text("x: 1\n")
    r = run(tmp_path, UNINSTALL, "--purge")  # a new session: no terminal to confirm on
    assert r.returncode != 0
    assert "--yes" in r.stderr
    assert (tmp_path / ".k3code" / "config.yaml").is_file()
    assert (tmp_path / DATA_REL / "current").is_symlink()  # refused before anything was removed


def test_uninstall_fallback_removes_both_units(tmp_path: Path) -> None:
    # no k3code to run `k3code service uninstall`: the script disables and removes the daemon and its recovery unit
    units = tmp_path / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    for name in ("k3code.service", "k3code-recover.service"):
        (units / name).write_text("[Unit]\n")
    calls = tmp_path / "systemctl.log"
    stubs = stub_bin(tmp_path, "systemctl", f'echo "systemctl $*" >>"{calls}"\nexit 0\n')
    r = run(tmp_path, UNINSTALL, path_front=stubs)
    assert r.returncode == 0, r.stderr
    assert not (units / "k3code.service").exists()
    assert not (units / "k3code-recover.service").exists()
    log = calls.read_text()
    assert "disable --now k3code.service k3code-recover.service" in log
    assert "daemon-reload" in log


def test_uninstall_with_a_broken_k3code_prints_one_line_not_a_traceback(tmp_path: Path) -> None:
    units = tmp_path / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    for name in ("k3code.service", "k3code-recover.service"):
        (units / name).write_text("[Unit]\n")
    broken = tmp_path / ".local" / "bin" / "k3code"
    broken.parent.mkdir(parents=True)
    broken.write_text(
        "#!/bin/sh\necho 'Traceback (most recent call last):' >&2\necho 'ModuleNotFoundError: k3code' >&2\nexit 1\n"
    )
    broken.chmod(0o755)
    calls = tmp_path / "systemctl.log"
    stubs = stub_bin(tmp_path, "systemctl", f'echo "systemctl $*" >>"{calls}"\nexit 0\n')
    r = run(tmp_path, UNINSTALL, path_front=stubs)
    assert r.returncode == 0, r.stderr
    assert "Traceback" not in r.stderr and "ModuleNotFoundError" not in r.stderr
    assert r.stderr.count("k3code is not runnable; removing units directly") == 1
    assert not (units / "k3code.service").exists() and not (units / "k3code-recover.service").exists()
    assert "disable --now k3code.service k3code-recover.service" in calls.read_text()


def fake_install_root(tmp_path: Path) -> Path:
    """An install root as uninstall.sh recognises one (versions/ and a current link) with no real install in it."""
    data = tmp_path / DATA_REL
    (data / "versions" / "v1" / "bin").mkdir(parents=True)
    (data / "current").symlink_to(data / "versions" / "v1")
    return data


def start_k3code_process(program: Path, *, ignore_term: bool = False) -> subprocess.Popen[bytes]:
    """A long-running `sh <program>`, so the install's script path is argv[1] like a venv's `python .../bin/k3code`."""
    trap = "trap '' TERM" if ignore_term else "trap 'kill $!; exit 0' TERM"
    program.write_text(f"#!/bin/sh\n{trap}\nsleep 60 &\nwait $!\n")
    proc = subprocess.Popen(
        ["sh", str(program)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
    )
    deadline = time.monotonic() + 5
    while str(program).encode() not in Path(f"/proc/{proc.pid}/cmdline").read_bytes():  # fork has not exec'd yet
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return proc


@linux_only
def test_uninstall_refuses_to_delete_the_tree_under_a_running_k3code(tmp_path: Path) -> None:
    # A daemon or TUI started by hand is not a systemd unit; deleting its install root left it running on a deleted tree
    # (and with --purge it recreated ~/.k3code). Without --yes and a terminal to ask on, uninstall lists it and stops.
    data = fake_install_root(tmp_path)
    proc = start_k3code_process(data / "versions" / "v1" / "bin" / "k3code")
    try:
        r = run(tmp_path, UNINSTALL)
        assert r.returncode != 0
        assert str(proc.pid) in r.stderr and "versions/v1/bin/k3code" in r.stderr
        assert "--yes" in r.stderr
        assert (data / "current").is_symlink()  # nothing was removed
        assert proc.poll() is None  # and nothing was killed
    finally:
        proc.kill()
        proc.wait()


@linux_only
def test_uninstall_yes_stops_the_processes_running_from_the_install(tmp_path: Path) -> None:
    data = fake_install_root(tmp_path)
    proc = start_k3code_process(data / "versions" / "v1" / "bin" / "k3code")
    try:
        r = run(tmp_path, UNINSTALL, "--yes")
        assert r.returncode == 0, r.stderr
        assert str(proc.pid) in r.stderr
        assert proc.wait(timeout=5) is not None  # stopped before the tree went
        assert not data.exists()
    finally:
        proc.kill()
        proc.wait()


@linux_only
def test_uninstall_yes_kills_a_process_that_ignores_term(tmp_path: Path) -> None:
    data = fake_install_root(tmp_path)
    proc = start_k3code_process(data / "versions" / "v1" / "bin" / "k3code", ignore_term=True)
    try:
        r = run(tmp_path, UNINSTALL, "--yes", env_extra={"K3_UNINSTALL_STOP_WAIT": "1"})
        assert r.returncode == 0, r.stderr
        assert proc.wait(timeout=5) == -9
        assert not data.exists()
    finally:
        proc.kill()
        proc.wait()


@linux_only
@pytest.mark.serial  # a pty as the controlling terminal
@pytest.mark.skipif(shutil.which("setsid") is None, reason="needs util-linux setsid")
@pytest.mark.parametrize("answer", ["yes", "no"])
def test_uninstall_asks_on_the_terminal_before_stopping_a_running_k3code(tmp_path: Path, answer: str) -> None:
    data = fake_install_root(tmp_path)
    proc = start_k3code_process(data / "versions" / "v1" / "bin" / "k3code")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / ".config")}
    master, slave = os.openpty()
    try:
        # setsid --ctty: a new session whose controlling terminal is the pty, so uninstall.sh can open /dev/tty
        uninstall = subprocess.Popen(
            ["setsid", "--ctty", "sh", str(UNINSTALL)], stdin=slave, stdout=slave, stderr=slave, env=env
        )
        os.close(slave)
        slave = -1
        out, answered = b"", False
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 1)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError:  # EIO: every writer to the terminal is gone
                    break
                if not chunk:
                    break
                out += chunk
                if not answered and b"Type yes" in out:
                    os.write(master, answer.encode() + b"\n")
                    answered = True
            elif uninstall.poll() is not None:
                break
        if uninstall.poll() is None:
            uninstall.kill()
        rc = uninstall.wait()
        text = out.decode(errors="replace")
        assert str(proc.pid) in text
        if answer == "yes":
            assert rc == 0, text
            assert proc.wait(timeout=5) is not None
            assert not data.exists()
        else:
            assert rc != 0, text
            assert proc.poll() is None  # declined: still running, and the install is still there
            assert (data / "current").is_symlink()
    finally:
        os.close(master)
        if slave >= 0:
            os.close(slave)
        proc.kill()
        proc.wait()


@linux_only
def test_uninstall_leaves_alone_a_process_that_is_not_from_the_install(tmp_path: Path) -> None:
    data = fake_install_root(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    proc = start_k3code_process(tmp_path / "elsewhere" / "k3code")
    try:
        r = run(tmp_path, UNINSTALL)
        assert r.returncode == 0, r.stderr
        assert not data.exists()
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize("linger", ["yes", "no"])
def test_uninstall_says_to_undo_linger_only_when_it_is_on(tmp_path: Path, linger: str) -> None:
    # `k3code service install` advises `loginctl enable-linger`; uninstalling the unit leaves that setting behind
    units = tmp_path / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    (units / "k3code.service").write_text("[Unit]\n")
    stubs = stub_bin(tmp_path, "systemctl", "exit 0\n")
    stub_bin(tmp_path, "loginctl", f'echo "Linger={linger}"\n')
    r = run(tmp_path, UNINSTALL, path_front=stubs)
    assert r.returncode == 0, r.stderr
    assert ("loginctl disable-linger" in r.stderr) == (linger == "yes")


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="needs PowerShell (pwsh)")
def test_uninstall_ps1_names_windowsonly_when_the_distro_is_gone(tmp_path: Path) -> None:
    # The WSL distribution was unregistered: uninstall.sh cannot run, and the failure had to say how to still clean up
    wsl = tmp_path / "wsl"
    wsl.write_text("#!/bin/sh\necho 'There is no distribution with the supplied name.' >&2\nexit 1\n")
    wsl.chmod(0o755)
    appdata = tmp_path / "appdata"
    (appdata / "k3code").mkdir(parents=True)
    (appdata / "k3code" / "wsl.json").write_text(f'{{"distro": "Gone", "prefix": "{tmp_path}/.local"}}')
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "LOCALAPPDATA": str(appdata), "K3_WSL": str(wsl)}
    cmd = ["pwsh", "-NoProfile", "-Command", f"& '{REPO / 'install' / 'uninstall.ps1'}'; exit $LASTEXITCODE"]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert r.returncode != 0
    assert "-WindowsOnly" in r.stderr
    assert (appdata / "k3code" / "wsl.json").is_file()  # nothing on the Windows side was touched


def _git(src: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(src), *args]
    return subprocess.run(cmd, check=True, env=env, capture_output=True, text=True).stdout.strip()


def test_stable_channel_skips_pre_release_tags(tmp_path: Path) -> None:
    src = _source_repo(tmp_path)
    (src / "VERSION").write_text("0.0.2\n")
    _git(src, "commit", "-qam", "rc")
    _git(src, "tag", "v0.0.2-rc1")  # sorts above v0.0.1, but is a pre-release
    home = tmp_path / "home"
    home.mkdir()
    r = run(home, INSTALL, "--from-git", f"file://{src}", "--minimal")
    assert r.returncode == 0, r.stderr
    assert (home / DATA_REL / "current" / ".ref").read_text().strip() == "v0.0.1"


def test_a_git_install_records_the_remote_it_was_made_from(tmp_path: Path) -> None:
    src = _source_repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    r = run(home, INSTALL, "--from-git", f"file://{src}", "--ref", "main", "--minimal")
    assert r.returncode == 0, r.stderr
    assert (home / DATA_REL / "current" / ".url").read_text().strip() == f"file://{src}"


def test_the_recorded_remote_keeps_no_credentials(tmp_path: Path) -> None:
    src = _source_repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    fake = "fake-" + "token-" + str(os.getpid())  # built at run time: not a real credential
    url = f"https://builder:{fake}@mirror.invalid/k3code.git"
    (home / ".gitconfig").write_text(f'[url "file://{src}"]\n\tinsteadOf = {url}\n')
    r = run(home, INSTALL, "--from-git", url, "--ref", "main", "--minimal")
    assert r.returncode == 0, r.stderr
    assert (home / DATA_REL / "current" / ".url").read_text().strip() == "https://mirror.invalid/k3code.git"
    assert fake not in "".join(p.read_text() for p in (home / DATA_REL).rglob(".url"))


OLDER_NOTICE = "this is older than the installed version"


def _commit_at(src: Path, when: str, message: str, version: str | None = None) -> str:
    """Commit in ``src`` with the committer date ``when`` (ISO 8601), optionally after setting VERSION; its SHA."""
    if version is not None:
        (src / "VERSION").write_text(f"{version}\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {"GIT_COMMITTER_DATE": when}
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(src)]
    subprocess.run([*cmd, "commit", "-q", "-a", "--allow-empty", "-m", message, "--date", when], check=True, env=env)
    return _git(src, "rev-parse", "HEAD")


def test_activating_an_older_commit_says_so_and_still_does_it(tmp_path: Path) -> None:
    # install.sh --ref <older> over a newer install of the same X.Y.Z switched `current` with only the generic
    # "current -> ..." line: nothing said it was a downgrade
    src = _source_repo(tmp_path)
    first = _git(src, "rev-parse", "HEAD")
    _commit_at(src, "2031-01-01T00:00:00Z", "later")
    tip = _git(src, "rev-parse", "HEAD")
    home = tmp_path / "home"
    home.mkdir()
    data = home / DATA_REL

    def install(ref: str) -> str:
        r = run(home, INSTALL, "--yes", "--from-git", f"file://{src}", "--ref", ref, "--minimal")
        assert r.returncode == 0, r.stderr
        return r.stderr

    assert OLDER_NOTICE not in install(tip)  # the first install has nothing to be older than
    newer = (data / "current").resolve().name
    err = install(first)
    assert OLDER_NOTICE in err and newer in err
    assert (data / "current").resolve().name != newer  # still allowed: the older commit is now current
    assert (data / "previous").read_text().strip() == newer  # and the newer one is what a rollback returns to
    assert OLDER_NOTICE not in install(tip)  # going forward again is not a downgrade
    assert OLDER_NOTICE not in install(tip)  # nor is re-running the current version


def test_activating_a_lower_version_says_so_without_commit_times(tmp_path: Path) -> None:
    # the lower X.Y.Z is older whatever the commit dates say, and an install made before commit times were
    # recorded (no .committed file) can still be compared by its version
    src = _source_repo(tmp_path)
    old_tag = _git(src, "rev-parse", "HEAD")
    _commit_at(src, "2000-01-01T00:00:00Z", "newer version, older timestamp", version="0.0.2")
    tip = _git(src, "rev-parse", "HEAD")
    home = tmp_path / "home"
    home.mkdir()
    data = home / DATA_REL
    r = run(home, INSTALL, "--yes", "--from-git", f"file://{src}", "--ref", tip, "--minimal")
    assert r.returncode == 0, r.stderr
    (data / "current" / ".committed").unlink(missing_ok=True)
    r = run(home, INSTALL, "--yes", "--from-git", f"file://{src}", "--ref", old_tag, "--minimal")
    assert r.returncode == 0, r.stderr
    assert OLDER_NOTICE in r.stderr
    assert (data / "current").resolve().name.startswith("0.0.1-src.")


def test_a_newer_checkout_over_an_older_install_gets_no_downgrade_notice(tmp_path: Path) -> None:
    src, git = mini_checkout(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    r = run(home, src / "install" / "install.sh", "--from-source", "--minimal")
    assert r.returncode == 0, r.stderr
    assert OLDER_NOTICE not in r.stderr
    _commit_at(src, "2031-01-01T00:00:00Z", "later")
    r = run(home, src / "install" / "install.sh", "--from-source", "--minimal")
    assert r.returncode == 0, r.stderr
    assert "previous:" in r.stderr and OLDER_NOTICE not in r.stderr
    subprocess.run([*git, "checkout", "-q", "HEAD~1"], check=True)  # a checkout of the older commit
    r = run(home, src / "install" / "install.sh", "--from-source", "--minimal")
    assert r.returncode == 0, r.stderr
    assert OLDER_NOTICE in r.stderr


def test_a_short_sha_is_resolved_or_refused_clearly(tmp_path: Path) -> None:
    src = _source_repo(tmp_path)  # its first commit is the tag v0.0.1
    (src / "VERSION").write_text("0.0.2\n")
    _git(src, "commit", "-qam", "second")
    middle = _git(src, "rev-parse", "HEAD")  # no branch or tag points here
    (src / "VERSION").write_text("0.0.3\n")
    _git(src, "commit", "-qam", "third")
    tip = _git(src, "rev-parse", "HEAD")
    home = tmp_path / "home"
    home.mkdir()
    r = run(home, INSTALL, "--from-git", f"file://{src}", "--ref", tip[:9], "--minimal")
    assert r.returncode == 0, r.stderr
    assert (home / DATA_REL / "current" / ".ref").read_text().strip() == tip
    old = run(home, INSTALL, "--from-git", f"file://{src}", "--ref", middle[:9], "--minimal")
    assert old.returncode != 0
    assert "full 40-character SHA" in old.stderr


def test_reinstalling_a_built_commit_rewrites_its_ref(tmp_path: Path) -> None:
    src = _source_repo(tmp_path)
    sha = _git(src, "rev-parse", "HEAD")
    home = tmp_path / "home"
    home.mkdir()
    ref_file = home / DATA_REL / "current" / ".ref"

    def install(ref: str) -> subprocess.CompletedProcess[str]:
        r = run(home, INSTALL, "--from-git", f"file://{src}", "--ref", ref, "--minimal")
        assert r.returncode == 0, r.stderr
        return r

    install(sha)
    assert ref_file.read_text().strip() == sha  # an install of a full SHA is pinned

    # main is the same commit: the build is reused, but the install now follows the branch (update --check stops
    # saying "pinned")
    again = install("main")
    assert "already installed" in again.stderr
    assert ref_file.read_text().strip() == "main"

    # and the other way round: asking for a commit pins an install that followed a branch
    pinned = install(sha)
    assert "already installed" in pinned.stderr
    assert ref_file.read_text().strip() == sha
    assert not list(ref_file.parent.glob(".ref.*"))  # no temp file left behind


def _download_stub(root: Path, files: dict[str, bytes]) -> tuple[Path, Path]:
    """A curl stand-in that serves ``files`` by the last path segment of the URL (go.dev's release list as
    ``releases.json``), refuses anything else, and logs every URL."""
    served = root / "served"
    served.mkdir(parents=True)
    for name, data in files.items():
        (served / name).write_bytes(data)
    log = root / "curl.log"
    body = (
        'out=""; url=""\n'
        'while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift ;; https://*) url=$1 ;; esac; shift; done\n'
        f'echo "$url" >>"{log}"\n'
        'case "$url" in *mode=json*) f=releases.json ;; *) f=${url##*/} ;; esac\n'
        f'[ -f "{served}/$f" ] || exit 22\n'
        f'cp "{served}/$f" "$out"\n'
    )
    return stub_bin(root, "curl", body), log


def _tar_gz(entries: dict[str, str]) -> bytes:
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in entries.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _no_uv_path() -> str:
    return os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep) if not (Path(d) / "uv").exists())


@pytest.mark.skipif(sys.platform != "linux" or os.uname().machine != "x86_64", reason="fixture names the linux x64 uv")
@pytest.mark.parametrize("published", ["match", "mismatch"])
def test_a_uv_archive_off_the_pinned_hash_is_refused(tmp_path: Path, published: str) -> None:
    import hashlib

    archive = _tar_gz({"uv-x86_64-unknown-linux-gnu/uv": "#!/bin/sh\necho planted\n"})
    digest = hashlib.sha256(archive).hexdigest() if published == "match" else "0" * 64
    name = "uv-x86_64-unknown-linux-gnu.tar.gz"
    curl, log = _download_stub(tmp_path, {name: archive, name + ".sha256": f"{digest}  {name}\n".encode()})
    home = tmp_path / "home"
    home.mkdir()
    r = run(
        home,
        INSTALL,
        "--from-source",
        "--minimal",
        env_extra={"PATH": _no_uv_path()},
        drop=("K3_NO_DOWNLOAD",),
        path_front=curl,
    )
    assert r.returncode != 0
    assert "does not match its checksum" in r.stderr
    assert not (home / ".local" / "bin" / "uv").exists()
    assert "https://github.com/astral-sh/uv/releases/download/" in log.read_text()
    assert "astral.sh/uv/install.sh" not in log.read_text()


GO_OS = {"linux": "linux", "darwin": "darwin"}.get(sys.platform, "")
GO_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(os.uname().machine, "")


@pytest.mark.skipif(not GO_OS or not GO_ARCH, reason="needs a platform go.dev builds for")
@pytest.mark.parametrize("listed", ["right", "wrong"])
def test_an_old_go_gets_a_checked_private_go(tmp_path: Path, listed: str) -> None:
    import hashlib
    import json

    want = next(ln.split()[1] for ln in (REPO / "panes" / "go.mod").read_text().splitlines() if ln.startswith("go "))
    fake_go = (
        "#!/bin/sh\n"
        f'case "$1" in version) echo "go version go{want} {GO_OS}/{GO_ARCH}" ;;\n'
        'build) while [ $# -gt 0 ]; do [ "$1" = -o ] && touch "$2"; shift; done ;; esac\n'
    )
    archive = _tar_gz({"go/bin/go": fake_go})
    name = f"go{want}.{GO_OS}-{GO_ARCH}.tar.gz"
    digest = hashlib.sha256(archive).hexdigest() if listed == "right" else "1" * 64
    releases = [{"version": f"go{want}", "files": [{"filename": name, "os": GO_OS, "arch": GO_ARCH, "sha256": digest}]}]
    curl, log = _download_stub(tmp_path, {name: archive, "releases.json": json.dumps(releases, indent=1).encode()})
    # the go on PATH is too old for panes/go.mod
    old = stub_bin(tmp_path, "go", 'case "$1" in version) echo "go version go1.20.1 x/y" ;; *) exit 1 ;; esac\n')
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", drop=("K3_NO_DOWNLOAD", "K3_SKIP_GO"), path_front=old)
    assert r.returncode == 0, r.stderr
    private = tmp_path / DATA_REL / "go" / f"go{want}" / "bin" / "go"
    assert f"https://go.dev/dl/{name}" in log.read_text() or listed == "wrong"
    assert "proxy.golang.org" not in log.read_text()
    if listed == "right":
        assert private.is_file()
        assert (tmp_path / DATA_REL / "current" / "bin" / "k3").is_file()  # built with the private go
    else:
        assert not private.exists()
        assert "did not match the sha256 go.dev lists" in r.stderr


@pytest.mark.skipif(not GO_OS or not GO_ARCH, reason="needs a platform go.dev builds for")
def test_the_private_go_keeps_its_caches_and_telemetry_in_the_data_dir(tmp_path: Path) -> None:
    import hashlib
    import json

    want = next(ln.split()[1] for ln in (REPO / "panes" / "go.mod").read_text().splitlines() if ln.startswith("go "))
    seen = tmp_path / "go-calls.log"
    fake_go = (
        "#!/bin/sh\n"
        f'echo "$1 cache=$GOCACHE config=$XDG_CONFIG_HOME path=$GOPATH" >>"{seen}"\n'
        f'case "$1" in version) echo "go version go{want} {GO_OS}/{GO_ARCH}" ;;\n'
        'build) while [ $# -gt 0 ]; do [ "$1" = -o ] && touch "$2"; shift; done ;; esac\n'
    )
    archive = _tar_gz({"go/bin/go": fake_go})
    name = f"go{want}.{GO_OS}-{GO_ARCH}.tar.gz"
    releases = [
        {
            "version": f"go{want}",
            "files": [
                {"filename": name, "os": GO_OS, "arch": GO_ARCH, "sha256": hashlib.sha256(archive).hexdigest()},
            ],
        }
    ]
    curl, _ = _download_stub(tmp_path, {name: archive, "releases.json": json.dumps(releases).encode()})
    # the go on PATH is too old for panes/go.mod (same stub dir as curl), so the installer fetches the private one;
    # without it a host that has a current go would build with that and never reach the fake
    stub_bin(tmp_path, "go", 'case "$1" in version) echo "go version go1.20.1 x/y" ;; *) exit 1 ;; esac\n')
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", drop=("K3_NO_DOWNLOAD", "K3_SKIP_GO"), path_front=curl)
    assert r.returncode == 0, r.stderr
    data = tmp_path / DATA_REL
    calls = seen.read_text().splitlines()
    assert any(c.startswith("build ") for c in calls) and any(c.startswith("version ") for c in calls)
    for c in calls:  # `go version` writes telemetry counters as `go build` does: both stay inside the data dir
        assert f"cache={data}/go/cache config={data}/go/config path={data}/go/path" in c
    assert not (tmp_path / ".cache").exists() and not (tmp_path / ".config" / "go").exists()


def test_credentials_in_urls_never_reach_the_log(tmp_path: Path) -> None:
    real_git = shutil.which("git")
    url = "https://alice:s3cr3t-token@example.invalid/x.git"
    body = (
        f'case "$*" in *fetch*) echo "fatal: unable to access \'{url}/\': Could not resolve host" >&2\n'
        "  exit 128 ;; esac\n"
        f'exec "{real_git}" "$@"\n'
    )
    stubs = stub_bin(tmp_path, "git", body)
    r = run(tmp_path, INSTALL, "--from-git", url, "--ref", "main", path_front=stubs)
    assert r.returncode != 0
    log = tmp_path / DATA_REL / "install.log"
    text = log.read_text()
    assert "https://***@example.invalid/x.git" in text  # the args line and the fetch error, redacted
    assert "s3cr3t" not in text and "s3cr3t" not in r.stderr
    assert log.stat().st_mode & 0o777 == 0o600


def test_downloads_are_https_only(tmp_path: Path) -> None:
    calls = tmp_path / "curl.log"
    curl = stub_bin(tmp_path, "curl", f'echo "curl $*" >>"{calls}"\nexit 22\n')
    r = run(
        tmp_path,
        INSTALL,
        "--from-source",
        "--minimal",
        env_extra={"PATH": _no_uv_path()},
        drop=("K3_NO_DOWNLOAD",),
        path_front=curl,
    )
    assert r.returncode != 0  # no uv, and its download "failed"
    assert "--proto =https --tlsv1.2" in calls.read_text()


def test_from_source_builds_the_tui_outside_the_checkout(tmp_path: Path) -> None:
    src = _mini_checkout(tmp_path)
    (src / "tui").mkdir()
    (src / "tui" / "package.json").write_text("{}\n")
    tools = stub_bin(tmp_path, "node", 'echo "v22.0.0"\n')
    stub_bin(
        tmp_path,
        "npm",
        'case "$*" in ci*) mkdir -p node_modules ;; "run build") mkdir -p dist && echo built >dist/entry.js ;; esac\n',
    )
    r = run(
        tmp_path, src / "install" / "install.sh", "--from-source", "--minimal", drop=("K3_SKIP_TUI",), path_front=tools
    )
    assert r.returncode == 0, r.stderr
    assert (tmp_path / DATA_REL / "current" / "tui" / "dist" / "entry.js").read_text() == "built\n"
    assert not (src / "tui" / "node_modules").exists()
    assert not (src / "tui" / "dist").exists()


def _checkout_with_a_failing_tui(tmp_path: Path) -> tuple[Path, Path]:
    """A checkout whose TUI cannot build (npm cannot reach the registry), and the PATH dir with the node/npm stubs."""
    src = _mini_checkout(tmp_path)
    (src / "tui").mkdir()
    (src / "tui" / "package.json").write_text("{}\n")
    tools = stub_bin(tmp_path, "node", 'echo "v22.0.0"\n')
    stub_bin(tmp_path, "npm", 'echo "npm ERR! network request to https://registry.npmjs.org/ failed" >&2\nexit 1\n')
    return src, tools


def test_a_failed_tui_build_is_a_warning_for_an_install(tmp_path: Path) -> None:
    """A fresh install without a working npm still gets k3code, on the line REPL."""
    src, tools = _checkout_with_a_failing_tui(tmp_path)
    r = run(
        tmp_path, src / "install" / "install.sh", "--from-source", "--minimal", drop=("K3_SKIP_TUI",), path_front=tools
    )
    assert r.returncode == 0, r.stderr
    assert "WARNING: the TUI did not build" in r.stderr
    current = tmp_path / DATA_REL / "current"
    assert (current / ".complete").is_file() and not (current / "tui" / "dist").exists()


def test_k3_require_tui_fails_the_build_when_the_tui_does_not_build(tmp_path: Path) -> None:
    """`k3code update` sets K3_REQUIRE_TUI: its build is staged with --no-activate, and a version without the TUI used
    to be staged, switched to and reported as updated (exit 0) when the npm registry was unreachable."""
    src, tools = _checkout_with_a_failing_tui(tmp_path)
    args = ("--from-source", "--yes", "--minimal", "--no-activate", "--print-version")
    r = run(
        tmp_path,
        src / "install" / "install.sh",
        *args,
        env_extra={"K3_REQUIRE_TUI": "1"},
        drop=("K3_SKIP_TUI",),
        path_front=tools,
    )
    assert r.returncode != 0
    assert "npm ERR! network request" in r.stderr and "ERROR: the TUI did not build" in r.stderr
    assert "line REPL" not in r.stderr  # the fallback is not taken, so it is not announced (and the tail is short)
    assert not r.stdout.strip()  # no version name: nothing to activate
    versions = tmp_path / DATA_REL / "versions"
    assert not versions.exists() or list(versions.iterdir()) == []  # the half-built version is gone, no .complete


def test_k3_require_tui_does_not_fail_a_build_that_skips_the_tui(tmp_path: Path) -> None:
    """No node (or K3_SKIP_TUI) is a skip, not a failed build: a machine without node keeps updating."""
    src, _tools = _checkout_with_a_failing_tui(tmp_path)
    r = run(
        tmp_path,
        src / "install" / "install.sh",
        "--from-source",
        "--yes",
        "--minimal",
        "--no-activate",
        "--print-version",
        env_extra={"K3_REQUIRE_TUI": "1"},  # K3_SKIP_TUI=1 is the run() default
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().startswith("9.9.9-src")


@pytest.mark.parametrize("builds", [True, False])
def test_a_failed_k3_build_is_recorded_for_the_updater(tmp_path: Path, builds: bool) -> None:
    src = _mini_checkout(tmp_path)
    (src / "panes").mkdir()
    build = 'build) while [ $# -gt 0 ]; do [ "$1" = -o ] && touch "$2"; shift; done ;; esac\n'
    fail = 'build) echo "go: module lookup disabled by GOPROXY=off" >&2; exit 1 ;; esac\n'
    go = stub_bin(tmp_path, "go", 'case "$1" in ' + (build if builds else fail))
    r = run(tmp_path, src / "install" / "install.sh", "--from-source", "--minimal", drop=("K3_SKIP_GO",), path_front=go)
    assert r.returncode == 0, r.stderr  # k3 is optional: the install goes on
    current = (tmp_path / DATA_REL / "current").resolve()
    assert (current / ".complete").is_file()
    if builds:
        assert (current / "bin" / "k3").is_file() and not (current / ".degraded").exists()
    else:
        assert "WARNING: the k3 pane binary did not build" in r.stderr
        assert not (current / "bin" / "k3").exists()
        assert (current / ".degraded").read_text().startswith("k3:")


def test_a_failed_k3_build_is_retried_when_the_same_version_is_installed_again(tmp_path: Path) -> None:
    """#95: the version was complete, so every later run for the same commit said "already installed" and the k3
    binary never came back."""
    src = _mini_checkout(tmp_path)
    (src / "panes").mkdir()
    args = ("--from-source", "--minimal")
    fail = stub_bin(tmp_path / "fail", "go", 'case "$1" in build) echo "go: GOPROXY=off" >&2; exit 1 ;; esac\n')
    r = run(tmp_path, src / "install" / "install.sh", *args, drop=("K3_SKIP_GO",), path_front=fail)
    assert r.returncode == 0, r.stderr
    current = (tmp_path / DATA_REL / "current").resolve()
    assert (current / ".degraded").is_file() and not (current / "bin" / "k3").exists()
    # no go now: a skip keeps the record of the failure
    r = run(tmp_path, src / "install" / "install.sh", *args)
    assert r.returncode == 0, r.stderr
    assert (current / ".degraded").is_file()
    build = 'case "$1" in build) while [ $# -gt 0 ]; do [ "$1" = -o ] && touch "$2"; shift; done ;; esac\n'
    good = stub_bin(tmp_path / "good", "go", build)
    r = run(tmp_path, src / "install" / "install.sh", *args, drop=("K3_SKIP_GO",), path_front=good)
    assert r.returncode == 0, r.stderr
    assert "already installed" in r.stderr
    assert (current / "bin" / "k3").is_file() and not (current / ".degraded").exists()


def _k3d_checkout(root: Path) -> Path:
    """_mini_checkout with a rust/crates/k3d for the installer to build (uncommitted: an edit gives a new version)."""
    src = _mini_checkout(root)
    (src / "rust" / "crates" / "k3d").mkdir(parents=True)
    (src / "rust" / "crates" / "k3d" / "Cargo.toml").write_text("[package]\nname = 'k3d'\n")
    return src


def _k3d_usage(tag: str) -> str:
    """The body of a k3d stand-in that answers like k3d: an unknown flag prints the usage (TAG tells builds apart)."""
    return f'echo "usage: k3d [--socket PATH] {tag}" >&2; exit 2'


def _cargo(root: Path, k3d: str | None) -> Path:
    """A stub cargo whose build writes a k3d running K3D into the target dir; None: the build fails."""
    if k3d is None:
        return stub_bin(root, "cargo", 'echo "error: could not compile `k3d`" >&2; exit 101\n')
    body = (
        't=${CARGO_TARGET_DIR:-target}/release; mkdir -p "$t"\n'
        f"cat >\"$t/k3d\" <<'K3D'\n#!/bin/sh\n{k3d}\nK3D\n"
        'chmod +x "$t/k3d"\n'
    )
    return stub_bin(root, "cargo", body)


def test_k3d_is_built_into_the_version_outside_the_checkout(tmp_path: Path) -> None:
    src = _k3d_checkout(tmp_path)
    cargo = _cargo(tmp_path / "good", _k3d_usage("new"))
    r = run(
        tmp_path, src / "install" / "install.sh", "--from-source", "--minimal", drop=("K3_SKIP_K3D",), path_front=cargo
    )
    assert r.returncode == 0, r.stderr
    k3d = (tmp_path / DATA_REL / "current").resolve() / "bin" / "k3d"
    assert "new" in k3d.read_text() and os.access(k3d, os.X_OK)
    assert not (src / "rust" / "target").exists()  # the target dir was a stage dir in the install root
    assert not (tmp_path / DATA_REL / "tmp").exists()  # and it is gone


def test_without_cargo_the_install_skips_k3d_and_succeeds(tmp_path: Path) -> None:
    """k3server, the laptop and the Pi have no cargo: no k3d, and the gateway answers k3d.* with k3d_unavailable."""
    src = _k3d_checkout(tmp_path)
    env = {"PATH": _path_without(tmp_path, "cargo")}
    r = run(
        tmp_path, src / "install" / "install.sh", "--from-source", "--minimal", env_extra=env, drop=("K3_SKIP_K3D",)
    )
    assert r.returncode == 0, r.stderr
    assert "k3d sidecar skipped: cargo not found" in r.stderr
    current = (tmp_path / DATA_REL / "current").resolve()
    assert (current / ".complete").is_file() and not (current / "bin" / "k3d").exists()


def test_without_cargo_k3code_update_still_stages_a_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from k3code import update as upd

    src = _k3d_checkout(tmp_path)
    for k in [k for k in os.environ if k.startswith("GIT_") or k.startswith("K3_")]:
        monkeypatch.delenv(k)
    monkeypatch.delenv("K3CODE_DATA", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # no ~/.cargo/bin/cargo either
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("PATH", _path_without(tmp_path, "cargo"))
    for k in ("K3_STUB_VENV", "K3_SKIP_TUI", "K3_SKIP_GO", "K3_NO_DOWNLOAD", "K3_NO_GH"):
        monkeypatch.setenv(k, "1")
    lines: list[str] = []
    ver = upd.update_from_source(src, pull=False, progress=lines.append)
    assert ver.startswith("9.9.9-src")
    assert any("k3d sidecar skipped: cargo not found" in line for line in lines)
    vdir = tmp_path / DATA_REL / "versions" / ver
    assert (vdir / ".complete").is_file() and not (vdir / "bin" / "k3d").exists()


@pytest.mark.parametrize("new", ["fails to build", "does not start"])
def test_a_k3d_that_fails_to_build_or_start_keeps_the_active_versions_k3d(tmp_path: Path, new: str) -> None:
    """Only the current and the previous version are kept: without the copy, two bad k3d builds lose k3d for good."""
    src = _k3d_checkout(tmp_path)
    install = src / "install" / "install.sh"
    args = ("--from-source", "--minimal")
    current = tmp_path / DATA_REL / "current"
    # the first build fails and there is no k3d to keep: a warning, the install goes on
    r = run(tmp_path, install, *args, drop=("K3_SKIP_K3D",), path_front=_cargo(tmp_path / "fail", None))
    assert r.returncode == 0, r.stderr
    assert "the k3d sidecar did not build" in r.stderr and "there is no k3d sidecar" in r.stderr
    assert not (current / "bin" / "k3d").exists()
    # an edit under rust/ is a new version, and this one builds
    manifest = src / "rust" / "crates" / "k3d" / "Cargo.toml"
    manifest.write_text(manifest.read_text() + "# v1\n")
    r = run(tmp_path, install, *args, drop=("K3_SKIP_K3D",), path_front=_cargo(tmp_path / "good", _k3d_usage("v1")))
    assert r.returncode == 0, r.stderr
    v1 = current.resolve()
    assert "v1" in (v1 / "bin" / "k3d").read_text()
    manifest.write_text(manifest.read_text() + "# v2\n")
    bad = _cargo(tmp_path / "bad", None if new == "fails to build" else "exit 0")  # a k3d that prints no usage
    r = run(tmp_path, install, *args, drop=("K3_SKIP_K3D",), path_front=bad)
    assert r.returncode == 0, r.stderr
    v2 = current.resolve()
    assert v2 != v1
    assert f"keeping the k3d sidecar of {v1.name}" in r.stderr
    assert "v1" in (v2 / "bin" / "k3d").read_text() and os.access(v2 / "bin" / "k3d", os.X_OK)


@pytest.mark.parametrize("first", ["no cargo", "fails to build", "an older installer"])
def test_a_missing_k3d_is_built_when_the_same_version_is_installed_again(tmp_path: Path, first: str) -> None:
    """The version was complete, so every later run for the same commit reused it as it was and k3d never came,
    although doctor says `k3code update` builds it once cargo is there."""
    src = _k3d_checkout(tmp_path)
    install = src / "install" / "install.sh"
    args = ("--from-source", "--minimal")
    if first == "no cargo":
        env = {"PATH": _path_without(tmp_path, "cargo")}
        r = run(tmp_path, install, *args, env_extra=env, drop=("K3_SKIP_K3D",))
    elif first == "fails to build":
        r = run(tmp_path, install, *args, drop=("K3_SKIP_K3D",), path_front=_cargo(tmp_path / "fail", None))
    else:  # K3_SKIP_K3D stands in for an installer from before k3d: no k3d and no marker
        r = run(tmp_path, install, *args)
    assert r.returncode == 0, r.stderr
    current = (tmp_path / DATA_REL / "current").resolve()
    assert (current / ".complete").is_file() and not (current / "bin" / "k3d").exists()
    r = run(
        tmp_path, install, *args, drop=("K3_SKIP_K3D",), path_front=_cargo(tmp_path / "good", _k3d_usage("retried"))
    )
    assert r.returncode == 0, r.stderr
    assert "already installed" in r.stderr and (tmp_path / DATA_REL / "current").resolve() == current
    assert "retried" in (current / "bin" / "k3d").read_text() and os.access(current / "bin" / "k3d", os.X_OK)
    assert not (current / ".k3d-pending").exists()


def test_a_k3d_that_hangs_when_probed_is_not_installed_and_does_not_hang_the_install(tmp_path: Path) -> None:
    src = _k3d_checkout(tmp_path)
    hangs = _cargo(tmp_path / "hang", "exec sleep 60")
    started = time.monotonic()
    r = run(
        tmp_path, src / "install" / "install.sh", "--from-source", "--minimal", drop=("K3_SKIP_K3D",), path_front=hangs
    )
    assert time.monotonic() - started < 30, "the k3d probe was not bounded"
    assert r.returncode == 0, r.stderr
    assert "the new k3d sidecar does not start" in r.stderr
    current = (tmp_path / DATA_REL / "current").resolve()
    assert not (current / "bin" / "k3d").exists() and (current / ".k3d-pending").is_file()


def _k3d_starts_without_timeout(root: Path, k3d_body: str) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run install.sh's k3d_starts alone on a PATH without `timeout` (stock macOS); its result and how long it took."""
    k3d = stub_bin(root / "k3d", "k3d", k3d_body) / "k3d"
    tools = root / "tools"
    tools.mkdir(parents=True)
    for tool in ("cat", "chmod", "mkdir", "mktemp", "rm", "sleep"):
        (tools / tool).symlink_to(shutil.which(tool) or f"/bin/{tool}")
    text = INSTALL.read_text().splitlines()
    body = [ln for name in ("have", "stage_dir", "k3d_starts") for ln in _shell_function(text, name)]
    script = root / "probe.sh"
    script.write_text("\n".join(["set -eu", f'DATA="{root / "data"}"', *body, 'k3d_starts "$1"', ""]))
    started = time.monotonic()
    r = subprocess.run(["/bin/sh", str(script), str(k3d)], env={"PATH": str(tools)}, capture_output=True, text=True)
    return r, time.monotonic() - started


def test_without_timeout_a_hanging_k3d_probe_is_killed_after_5_seconds(tmp_path: Path) -> None:
    r, took = _k3d_starts_without_timeout(tmp_path / "hang", "exec sleep 60\n")
    assert r.returncode == 1 and 4 <= took < 15, (r.returncode, took, r.stderr)
    assert not any((tmp_path / "hang" / "data" / "tmp").iterdir())  # the probe's output file is removed
    r, took = _k3d_starts_without_timeout(tmp_path / "ok", _k3d_usage("probe") + "\n")
    assert r.returncode == 0 and took < 4, (r.returncode, took, r.stderr)


def test_no_install_deps_still_runs_npm_ci(tmp_path: Path) -> None:
    # the flag skips toolchain downloads only: the TUI's npm packages still come from the registry, so the docs
    # (next test) must not promise an offline install
    src = _mini_checkout(tmp_path)
    (src / "tui").mkdir()
    (src / "tui" / "package.json").write_text("{}\n")
    calls = tmp_path / "npm.log"
    tools = stub_bin(tmp_path, "node", 'echo "v22.0.0"\n')
    stub_bin(
        tmp_path,
        "npm",
        f'echo "npm $*" >>"{calls}"\ncase "$*" in "run build") mkdir -p dist ;; esac\n',
    )
    r = run(
        tmp_path,
        src / "install" / "install.sh",
        "--from-source",
        "--minimal",
        "--no-install-deps",
        drop=("K3_SKIP_TUI", "K3_NO_DOWNLOAD"),
        path_front=tools,
    )
    assert r.returncode == 0, r.stderr
    assert "npm ci" in calls.read_text()


def test_no_install_deps_docs_say_toolchains_only(tmp_path: Path) -> None:
    # `uv pip install` (PyPI), `npm ci` and `go build` (module downloads) still fetch with --no-install-deps; the
    # help text and the README must say the flag skips the toolchains only, not that it "fetches nothing"
    help_out = run(tmp_path, INSTALL, "--help")
    assert help_out.returncode == 0, help_out.stderr
    (line,) = re.findall(r"^ +--no-install-deps .*(?:\n {10,}\S.*)*", help_out.stdout, re.M)  # with its wrapped lines
    # each mention in the README runs up to the next inline-code span
    mentions = re.findall(r"`--no-install-deps`[^`]*", (REPO / "README.md").read_text())
    assert len(mentions) == 2, mentions  # the Requirements bullet and the flag list
    header = re.sub(r"\n# ?", " ", INSTALL.read_text().split("set -eu")[0])
    (comment,) = re.findall(r"--no-install-deps fetches[^.]*\.", header)
    for text in (line, *mentions, comment):
        assert "toolchain" in text, text
        assert all(name in text for name in ("PyPI", "npm")), text
        assert not re.search(r"fetch(es)? nothing|install nothing|all fetching", text, re.I), text


def test_the_tui_builds_in_the_stage_dir_not_in_tmpdir(tmp_path: Path) -> None:
    # npm ci runs the postinstall binaries it unpacks, which a noexec TMPDIR refuses (issue #116): the build dir is a
    # k3code-tui.X in DATA/tmp, recorded in the lock, and a TMPDIR ending in "/" plays no part
    src = _mini_checkout(tmp_path)
    (src / "tui").mkdir()
    (src / "tui" / "package.json").write_text("{}\n")
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    seen = tmp_path / "seen"
    seen.mkdir()
    lock = tmp_path / DATA_REL / ".install.lock"
    tools = stub_bin(tmp_path, "node", 'echo "v22.0.0"\n')
    stub_bin(
        tmp_path,
        "npm",
        f'case "$*" in ci*) cp "{lock}/tui_tmp" "{seen}/tui_tmp"; pwd >"{seen}/cwd"; mkdir -p node_modules ;;'
        ' "run build") mkdir -p dist ;; esac\n',
    )
    r = run(
        tmp_path,
        src / "install" / "install.sh",
        "--from-source",
        "--minimal",
        env_extra={"TMPDIR": f"{tmp}/"},
        drop=("K3_SKIP_TUI",),
        path_front=tools,
    )
    assert r.returncode == 0, r.stderr
    recorded = (seen / "tui_tmp").read_text().strip()
    stage = tmp_path / DATA_REL / "tmp"
    assert re.fullmatch(re.escape(f"{stage}/") + r"k3code-tui\.[A-Za-z0-9]+", recorded), recorded
    assert (seen / "cwd").read_text().strip().startswith(recorded + "/")
    assert list(tmp.iterdir()) == []


@linux_only
def test_the_installer_writes_its_start_time_before_its_pid(tmp_path: Path) -> None:
    # a kill between the two writes must not leave a pid without a start time (a recycled pid would keep the lock)
    lock = tmp_path / DATA_REL / ".install.lock"
    mark = tmp_path / "mark"
    # proc_start reads /proc/PID/stat through cat: note whether the pid file exists at that moment
    tools = stub_bin(
        tmp_path,
        "cat",
        f'case "$1" in /proc/*/stat) if [ -e "{lock}/pid" ]; then echo pid-first; else echo start-first; fi'
        f' >"{mark}" ;; esac\nexec "$(PATH=/usr/bin:/bin command -v cat)" "$@"\n',
    )
    r = run(tmp_path, INSTALL, "--from-source", "--minimal", path_front=tools)
    assert r.returncode == 0, r.stderr
    assert mark.read_text().strip() == "start-first"


def _link_farm(farm: Path, dirs: list[str], skip: tuple[str, ...]) -> Path:
    """FARM: a directory linking every entry of DIRS (first one wins) except the SKIP names."""
    farm.mkdir()
    for d in dirs:
        if d and Path(d).is_dir():
            for entry in Path(d).iterdir():
                # lexists: a dangling link in a directory listed twice is already there, however exists() sees it
                if entry.name not in skip and not os.path.lexists(farm / entry.name):
                    (farm / entry.name).symlink_to(entry)
    return farm


def test_link_farm_takes_a_dangling_link_in_a_directory_listed_twice_once(tmp_path: Path) -> None:
    d = tmp_path / "bin"
    d.mkdir()
    (d / "tool").write_text("")
    (d / "gone").symlink_to(tmp_path / "missing")  # dangling, like /usr/local/bin/orca on kokadock
    farm = _link_farm(tmp_path / "farm", [str(d), str(d)], skip=("tool",))
    assert [p.name for p in farm.iterdir()] == ["gone"]
    assert os.readlink(farm / "gone") == str(d / "gone")


def test_without_a_checksum_tool_a_no_git_checkout_is_refused(tmp_path: Path) -> None:
    # an empty checksum would name every checkout X.Y.Z-src.tree and a second one would look installed already
    nogit = stub_bin(tmp_path, "git", 'echo "xcode-select: note: no developer tools were found" >&2\nexit 1\n')
    src = tmp_path / "src"
    (src / "core").mkdir(parents=True)
    (src / "install").mkdir()
    (src / "core" / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    (src / "VERSION").write_text("9.9.9\n")
    shutil.copy(INSTALL, src / "install" / "install.sh")
    farm = _link_farm(tmp_path / "farm", os.environ["PATH"].split(os.pathsep), skip=("sha256sum", "shasum", "git"))
    home = tmp_path / "home"
    home.mkdir()
    r = run(home, src / "install" / "install.sh", "--from-source", "--minimal", env_extra={"PATH": f"{nogit}:{farm}"})
    assert r.returncode != 0
    assert "neither sha256sum nor shasum is available" in r.stderr
    assert not (home / DATA_REL / "current").exists()


def test_without_git_a_github_tag_installs_from_its_archive(tmp_path: Path) -> None:
    sha_rel, sha_rc = "a" * 40, "b" * 40
    advert = (
        "001e# service=git-upload-pack\n0000"
        f"0099{sha_rc} HEAD\0multi_ack symref=HEAD:refs/heads/main\n"
        f"003f{sha_rc} refs/heads/main\n"
        f"0041{sha_rel} refs/tags/v0.0.1\n"
        f"0044{sha_rc} refs/tags/v0.0.2-rc1\n"
        "0000"
    )
    archive = _tar_gz(
        {"k3fake-0.0.1/VERSION": "0.0.1\n", "k3fake-0.0.1/core/pyproject.toml": "[project]\nname = 'x'\n"}
    )
    curl, log = _download_stub(tmp_path, {"refs?service=git-upload-pack": advert.encode(), "v0.0.1": archive})
    # the macOS /usr/bin/git stub: present on PATH, but fails without the developer tools
    stub_bin(tmp_path, "git", 'echo "xcode-select: note: no developer tools were found" >&2\nexit 1\n')
    r = run(tmp_path, INSTALL, "--from-git", "https://github.com/alice/k3fake", "--minimal", path_front=curl)
    assert r.returncode == 0, r.stderr
    current = tmp_path / DATA_REL / "current"
    assert (current / ".ref").read_text().strip() == "v0.0.1"  # the newest tag that is not a pre-release
    assert current.resolve().name == "0.0.1-src.aaaaaaa"
    assert "https://codeload.github.com/alice/k3fake/tar.gz/refs/tags/v0.0.1" in log.read_text()

    other = run(tmp_path, INSTALL, "--from-git", "https://example.invalid/x.git", "--minimal", path_front=curl)
    assert other.returncode != 0
    assert "git is needed" in other.stderr


def test_k3_allow_root_lets_a_root_run_install_like_the_flag(tmp_path: Path) -> None:
    # `k3code update` re-runs install.sh as root for a root install and cannot pass a flag an older ref would reject
    ids = stub_bin(tmp_path, "id", 'case "$1" in -u) echo 0 ;; -un) echo root ;; *) echo "uid=0(root)" ;; esac\n')
    home = tmp_path / "home"
    home.mkdir()
    ok = run(home, INSTALL, "--from-source", "--minimal", env_extra={"K3_ALLOW_ROOT": "1"}, path_front=ids)
    assert ok.returncode == 0, ok.stderr
    assert (home / DATA_REL / "current").is_symlink()


def _shell_function(lines: list[str], name: str) -> list[str]:
    """The definition of ``name`` in install.sh: one line for ``name() { ...; }``, else up to the closing ``}``."""
    start = next(i for i, ln in enumerate(lines) if ln.startswith(f"{name}() {{"))
    return lines[start : start + 1] if lines[start].endswith("}") else lines[start : lines.index("}", start) + 1]


def _fetch_only(
    root: Path,
    url: str,
    tool_body: str,
    tool: str,
    env_extra: dict[str, str] | None = None,
    runner: tuple[str, ...] = ("/bin/sh",),
) -> subprocess.CompletedProcess[str]:
    """Run install.sh's fetch() alone, with ``tool`` the only downloader on a PATH that holds nothing else but sleep."""
    root.mkdir(parents=True, exist_ok=True)
    text = INSTALL.read_text().splitlines()
    names = ("have", "redact", "say", "log", "fetch_still_trying", "fetch")
    body = [ln for name in names for ln in _shell_function(text, name)]
    script = root / "fetch.sh"
    script.write_text("\n".join(["set -eu", 'INSTALL_LOG=""', *body, f'fetch "$1" "{root}/out"', ""]))
    bin_dir = stub_bin(root, tool, tool_body)
    (bin_dir / "sleep").symlink_to(shutil.which("sleep") or "/bin/sleep")  # the "still trying" watcher sleeps
    return subprocess.run(
        [*runner, str(script), url],
        env={"PATH": str(bin_dir), **(env_extra or {})},
        capture_output=True,
        text=True,
        check=False,
    )


# BusyBox wget (the only downloader on a stock Alpine) rejects --https-only: it must not be passed
BUSYBOX_WGET = (
    'for a in "$@"; do case "$a" in --https-only) echo "wget: unrecognized option" >&2; exit 1 ;; esac; done\n'
)


def test_fetch_works_with_a_busybox_wget_and_refuses_plain_http(tmp_path: Path) -> None:
    good = _fetch_only(tmp_path / "g", "https://example.invalid/x", BUSYBOX_WGET, "wget")
    assert good.returncode == 0, good.stderr
    plain = _fetch_only(tmp_path / "p", "http://example.invalid/x", 'touch "$0.called"\n', "wget")
    assert plain.returncode != 0
    assert not (tmp_path / "p" / "stubbin" / "wget.called").exists()  # refused before any downloader ran


def test_a_bad_signature_on_the_node_checksum_list_skips_the_tui(tmp_path: Path) -> None:
    served = tmp_path / "served"
    served.mkdir()
    (served / "SHASUMS256.txt").write_text(f"{'0' * 64}  node-v22.1.0-linux-x64.tar.gz\n")
    (served / "SHASUMS256.txt.asc").write_text("signature\n")
    log = tmp_path / "curl.log"
    curl_body = (
        'out=""; url=""\n'
        'while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift ;; https://*) url=$1 ;; esac; shift; done\n'
        f'echo "$url" >>"{log}"\n'
        f'[ -f "{served}/${{url##*/}}" ] || exit 22\n'
        f'cp "{served}/${{url##*/}}" "$out"\n'
    )
    stubs = stub_bin(tmp_path, "curl", curl_body)
    stub_bin(tmp_path, "node", "exit 1\n")  # no usable node on this machine
    stub_bin(tmp_path, "gpg", 'echo "[GNUPG:] BADSIG 0123 Node Release"\nexit 1\n')
    home = tmp_path / "home"
    home.mkdir()
    r = run(
        home,
        INSTALL,
        "--from-source",
        "--minimal",
        env_extra={"K3_SKIP_TUI": "0", "K3_NO_DOWNLOAD": "0"},
        path_front=stubs,
    )
    assert "signature on nodejs.org's SHASUMS256.txt is bad" in r.stderr, r.stderr
    assert "SHASUMS256.txt.asc" in log.read_text()
    assert not (home / DATA_REL / "node").exists()


def _args_stub(calls: Path) -> str:
    return f'echo "$*" >"{calls}"\n'


@pytest.mark.parametrize(("tool", "flag"), [("curl", "--connect-timeout 15"), ("wget", "-T 15")], ids=["curl", "wget"])
def test_a_download_gives_up_on_a_connection_after_15_seconds(tmp_path: Path, tool: str, flag: str) -> None:
    calls = tmp_path / "calls"
    r = _fetch_only(tmp_path, "https://example.invalid/x", _args_stub(calls), tool)
    assert r.returncode == 0, r.stderr
    assert f" {flag} " in f" {calls.read_text()} "


@pytest.mark.parametrize(("given", "used"), [("7", "7"), ("", "15"), ("0", "15"), ("soon", "15"), ("-3", "15")])
def test_the_connect_timeout_can_be_changed_and_junk_is_ignored(tmp_path: Path, given: str, used: str) -> None:
    calls = tmp_path / "calls"
    r = _fetch_only(
        tmp_path, "https://example.invalid/x", _args_stub(calls), "curl", env_extra={"K3_CONNECT_TIMEOUT": given}
    )
    assert r.returncode == 0, r.stderr
    assert f"--connect-timeout {used} " in f"{calls.read_text()} "


def test_a_download_that_cannot_connect_says_it_is_still_trying(tmp_path: Path) -> None:
    # the 75 s of silence behind a proxy that swallows connections: curl -s says nothing while it waits and retries
    curl = "sleep 3\nexit 28\n"
    t0 = time.monotonic()
    r = _fetch_only(
        tmp_path, "https://alice:s3cr3t-token@example.invalid/x", curl, "curl", env_extra={"K3_CONNECT_TIMEOUT": "1"}
    )
    assert r.returncode == 28
    assert time.monotonic() - t0 < 10
    lines = [ln for ln in r.stderr.splitlines() if "still trying" in ln]
    assert lines, r.stderr
    assert "example.invalid (1s)" in lines[0] and "gives up after 1s" in lines[0]
    assert "s3cr3t" not in r.stderr and "alice" not in r.stderr  # the credentials of a URL never reach the terminal
    assert len(lines) >= 2 and "(2s)" in lines[1]  # and it keeps saying so while the wait goes on


def test_a_download_that_answers_is_quiet_and_leaves_no_watcher_behind(tmp_path: Path) -> None:
    t0 = time.monotonic()
    r = _fetch_only(tmp_path, "https://example.invalid/x", "exit 0\n", "curl", env_extra={"K3_CONNECT_TIMEOUT": "30"})
    assert r.returncode == 0
    assert r.stderr == ""
    assert time.monotonic() - t0 < 10  # a watcher still holding stderr open would keep subprocess.run waiting 30 s


def test_the_still_trying_watcher_ends_with_the_installer(tmp_path: Path) -> None:
    # a killed installer cannot clean up: the watcher notices that its parent is gone and stays silent. The outer
    # shell reaps the killed one (a zombie still answers kill -0) and exits while the watcher holds the pipe open.
    curl = 'kill -9 "$PPID"\nexit 0\n'
    t0 = time.monotonic()
    r = _fetch_only(
        tmp_path,
        "https://example.invalid/x",
        curl,
        "curl",
        env_extra={"K3_CONNECT_TIMEOUT": "1"},
        runner=("/bin/sh", "-c", 'sh "$0" "$@"; exit 0'),
    )
    assert time.monotonic() - t0 < 10
    assert "still trying" not in r.stderr
