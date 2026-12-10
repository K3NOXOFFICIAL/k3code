"""A builtin read-only walker that follows the symlinks it meets below its directory (``grep -R``, ``ls -RL``, ``du
-L``, ``diff -r``) asks: an in-project link (``docs -> ../../.ssh``, which a git clone can ship) takes the walk outside
the roots, where no argument check looks. Before, ``grep -R SSH .`` printed ``~/.ssh/id_rsa`` with no prompt while
``cat docs/id_rsa`` was refused. The walkers that do not follow such a link (``grep -r``, ``ls -R``, ``du``, ``diff -r
--no-dereference``) stay allowed."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from k3code.permissions import PermissionMode, decide


@pytest.fixture
def proj(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project at ``$HOME/src/proj`` with ``docs -> ../../.ssh`` (a fake $HOME holding a key) and a directory b."""
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("SECRET_SSH_MARKER\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    proj = home / "src" / "proj"
    (proj / "b").mkdir(parents=True)
    (proj / "notes.txt").write_text("x\n")
    (proj / "b" / "notes.txt").write_text("y\n")
    (proj / "docs").symlink_to("../../.ssh")
    return proj


def _decide(command: str, cwd: Path, mode: PermissionMode = PermissionMode.DEFAULT):
    return decide(mode=mode, tool="bash", args={"command": command}, cwd=str(cwd))


@pytest.mark.parametrize(
    "command",
    [
        "grep -r SSH .",
        "grep -rn SSH .",
        "grep --recursive SSH .",
        "ls -R",
        "ls -lR .",
        "ls -L",
        "ls -lL",
        "du -sh .",
        "du -H .",
        "diff -r --no-dereference . b",
        "diff --recursive --no-dereference . b",
        "diff -rq --no-dereference b b",
        "diff notes.txt b/notes.txt",
        "grep -n x notes.txt",
        "grep -e R notes.txt",
    ],
)
def test_walkers_that_do_not_follow_links_stay_allowed(proj: Path, command: str) -> None:
    for mode in (PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS):
        dec = _decide(command, proj, mode)
        assert dec.action == "allow", (command, mode, dec.message)


@pytest.mark.parametrize(
    "command",
    [
        # grep -R follows every link it meets
        "grep -R SSH .",
        "grep -rR SSH .",
        "grep -Rr SSH .",
        "grep -nR SSH .",
        "grep -Rn SSH .",
        "grep -iRn SSH .",
        "grep SSH . -R",
        "grep SSH . -nR",
        "grep -n SSH -R .",
        "grep 'SSH' . '-R'",
        'grep "-R" SSH .',
        "grep -R SSH -- .",
        "grep -R '' .",
        "grep -R SSH",
        "grep -R " + "x" * 5000 + " .",
        "grep -\\\nR SSH .",
        "grep -R \\\nSSH .",
        "grep -R SSH .\n",
        "grep --dereference-recursive SSH .",
        "grep --dereference-recursive=x SSH .",
        "grep SSH . --dereference-recursive",
        "grep --dereference-r SSH .",
        "grep --deref SSH .",
        "grep -Ｒ SSH .",  # a fullwidth R: no option grep knows
        "egrep -R SSH .",
        "fgrep -R SSH .",
        "grep -R SSH . | head -5",
        "ls; grep -R SSH .",
        # ls -L with a recursion lists the tree behind the link
        "ls -RL",
        "ls -LR",
        "ls -lRL .",
        "ls -R -L",
        "ls -L -R .",
        "ls . -RL",
        "ls --recursive -L",
        "ls -R --dereference",
        "ls --recursive --dereference .",
        "ls -R --deref",
        # du -L walks into the link
        "du -L .",
        "du -sL .",
        "du -Ls .",
        "du -sLh .",
        "du . -L",
        "du --dereference .",
        "du -s --dereference .",
        "du --deref .",
        # diff follows links unless told not to
        "diff -r . b",
        "diff -rq . b",
        "diff -rN . b",
        "diff -Nr . b",
        "diff . b -r",
        "diff --recursive . b",
        "diff -r . b --no-deref",
        "diff -r . b -- --no-dereference",
        "diff -ru . b",
    ],
)
def test_walkers_that_follow_links_ask(proj: Path, command: str) -> None:
    for mode in (PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS):
        dec = _decide(command, proj, mode)
        assert dec.action in ("ask", "deny"), (command, mode, dec.action)
    dec = _decide(command, proj, PermissionMode.AUTO)
    assert dec.action == "deny" or dec.auto_allowed, (command, dec)  # auto mode: the classifier judges it


def test_the_reported_reproducer_asks(proj: Path) -> None:
    """``grep -R SSH .`` printed SECRET_SSH_MARKER from the fake $HOME's ``.ssh/id_rsa`` through ``docs``."""
    assert _decide("grep -R SSH .", proj).action == "ask"
    assert _decide("grep -R . .", proj).action == "ask"
    assert _decide("cat docs/id_rsa", proj).action == "deny"  # the direct read was already refused
