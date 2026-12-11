"""A ``--`` that is an option's value does not end the options a link-following walk is read from. Before, the guard
for ``grep -R``, ``ls -RL``, ``du -L`` and ``diff -r`` stopped at the first ``--``, so ``grep -e -- -R -e KEY .``
(``--`` is the pattern of ``-e``, ``-R`` is live) walked an in-project link onto ``~/.ssh`` and printed the key with no
prompt. A ``--`` that really ends the options still does: ``grep -- -R a.md`` reads a file named ``-R``."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from k3code.permissions import PermissionMode, decide

MODES = [PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS]


@pytest.fixture
def proj(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project at ``$HOME/src/P`` with ``docs -> ../../.ssh`` (a fake $HOME holding a key) and directories a and b
    whose ``l`` links point outside the project."""
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("KEY\n")
    (home / "other").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    proj = home / "src" / "P"
    (proj / "a").mkdir(parents=True)
    (proj / "b").mkdir()
    (proj / "a.md").write_text("x\n")
    (proj / "docs").symlink_to("../../.ssh")
    (proj / "a" / "l").symlink_to(home / ".ssh")
    (proj / "b" / "l").symlink_to(home / "other")
    return proj


def _action(command: str, cwd: Path, mode: PermissionMode) -> str:
    return decide(mode=mode, tool="bash", args={"command": command}, cwd=str(cwd)).action


ASKS = [
    # the reported reproducers
    "grep -e -- -R -e KEY .",
    "grep --exclude -- -R -e KEY .",
    "grep --exclude-dir -- -R -e KEY .",
    "grep --regexp -- -R -e KEY .",
    "grep -m 9 -e -- -R -e KEY .",
    "diff -x -- -r a b",
    "diff --exclude -- -r a b",
    "diff --label -- -r a b",
    "diff -I -- -r a b",
    "diff -L -- -r a b",
    "ls -I -- -RL",
    "du -d -- -L .",
    # other valued options, clusters, quotes and long walk options
    "grep -A 1 -e -- -R -e KEY .",
    "grep -ie -- -R -e KEY .",
    "grep -e '--' -R -e KEY .",
    'grep -e "--" -nR KEY .',
    "grep -e -- --dereference-recursive -e KEY .",
    "grep -B -- -R KEY .",
    "diff -qx -- -r a b",
    "diff -L -- --recursive a b",
    "diff -C -- -r a b",
    "ls -lI -- -RL .",
    "ls -I -- -R -L",
    "ls -I -- --recursive --dereference",
    "du -sd -- -L .",
    "du -B -- -L .",
    "du -t -- --dereference .",
]

ALLOWED = [
    "grep -n x a.md",
    "grep -- -R a.md",
    "grep -n -- -R a.md",
    "grep -e x -- -R a.md",
    "grep -m 9 -- -R a.md",
    "grep -e=x -- -R a.md",
    "ls -I x -- -RL",
    "du -d 1 -- -L",
]


@pytest.mark.parametrize("command", ASKS)
def test_a_walk_option_after_a_dashdash_value_asks(proj: Path, command: str) -> None:
    for mode in MODES:
        assert _action(command, proj, mode) == "ask", (command, mode)


@pytest.mark.parametrize("command", ALLOWED)
def test_a_real_end_of_options_still_ends_them(proj: Path, command: str) -> None:
    for mode in MODES:
        assert _action(command, proj, mode) == "allow", (command, mode)
