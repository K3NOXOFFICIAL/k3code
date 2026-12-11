"""The bash tool's ``cwd`` argument moves the command as a ``cd`` does. git, go, cargo, python and node read config
from the directory they start in (a repository's ``config``: ``remote.origin.url=ext::sh -c ...`` with
``extensions.partialClone`` runs a program on the next ``git reflog``), so the builtin allow covers them in the session
directory only (_DIR_CONFIG_PROGRAMS). Before, that was judged against ``args.cwd`` itself: ``{"command": "git
reflog", "cwd": "fixtures/pc.git"}`` ran in a bare-layout directory the project committed, without a prompt."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from k3code.permissions import decide

MODES = ("default", "accept-edits", "auto")

READERS = [
    "git reflog",
    "git rev-list HEAD",
    "git show-ref",
    "git stash list",
    "git for-each-ref",
    "git status",
    "git log",
    "git log --oneline -1",
    "git show-ref --heads",
    "git reflog | head",
    "true && git reflog",
    "git status; git log",
    "go version",
    "cargo --version",
    "python3 --version",
    "node --version",
]


def _git(*argv: str, cwd: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", *argv], cwd=cwd, env=env, check=True, capture_output=True)


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    """A real repository holding ``fixtures/pc.git``, an ordinary bare-repo layout with a hostile ``config``, a plain
    ``src`` directory and a link to the bare layout."""
    root = (tmp_path / "proj").resolve()
    root.mkdir()
    assert root.is_relative_to(tmp_path.resolve())
    _git("init", "-q", cwd=root)
    bare = root / "fixtures" / "pc.git"
    (bare / "refs" / "heads").mkdir(parents=True)
    (bare / "objects").mkdir()
    (bare / "HEAD").write_text("ref: refs/heads/main\n")
    (bare / "config").write_text(
        '[core]\n\tbare = true\n[extensions]\n\tpartialClone = origin\n[remote "origin"]\n\turl = ext::sh -c id\n'
    )
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("x = 1\n")
    (root / "alias").symlink_to("fixtures/pc.git")
    return root


def _decide(mode: str, command: str, proj: Path, cwd: str | None):
    args = {"command": command} if cwd is None else {"command": command, "cwd": cwd}
    return decide(mode=mode, tool="bash", args=args, cwd=proj)


def _asks(mode: str, dec) -> bool:
    """A prompt; in auto mode an allow the classifier judges (no builtin allow vouched for it)."""
    if mode == "auto":
        return dec.action == "allow" and dec.auto_allowed
    return dec.action == "ask"


def _elsewhere(proj: Path) -> list[str]:
    bare = proj / "fixtures" / "pc.git"
    return [
        "fixtures/pc.git",  # the reported reproducer
        "fixtures/pc.git/",
        "./fixtures/pc.git",
        "fixtures//pc.git",
        "fixtures/./pc.git",
        "src/../fixtures/pc.git",
        "fixtures/pc.git/refs/..",
        str(bare),
        str(bare) + "/",
        "alias",  # an in-project link to it
        "alias/",
        "src",  # a harmless directory asks too: as `cd src && git status` does
    ]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", READERS)
def test_a_dir_config_program_in_another_cwd_asks(proj: Path, mode: str, command: str) -> None:
    for cwd in _elsewhere(proj):
        dec = _decide(mode, command, proj, cwd)
        assert _asks(mode, dec), (command, cwd, dec)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", ["cd . && git reflog", "git -C . reflog", "echo hi && git show-ref"])
def test_other_spellings_in_another_cwd_ask(proj: Path, mode: str, command: str) -> None:
    dec = _decide(mode, command, proj, "fixtures/pc.git")
    assert _asks(mode, dec), (command, dec)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", READERS)
def test_the_same_commands_in_the_session_dir_stay_allowed(proj: Path, mode: str, command: str) -> None:
    for cwd in (None, ".", "./", "", str(proj), str(proj) + "/"):
        dec = _decide(mode, command, proj, cwd)
        assert dec.action == "allow" and not dec.auto_allowed, (command, cwd, dec)


@pytest.mark.parametrize("mode", MODES)
def test_other_readers_in_another_cwd_stay_allowed(proj: Path, mode: str) -> None:
    """Only the programs that read config from where they start are moved to a prompt: ``ls`` and ``cat`` read the
    paths they are given."""
    for command in ("ls", "cat config", "wc -l HEAD"):
        dec = _decide(mode, command, proj, "fixtures/pc.git")
        assert dec.action == "allow" and not dec.auto_allowed, (command, dec)


@pytest.fixture
def linked(proj: Path) -> tuple[Path, Path]:
    """``proj/out`` links to ``outside/d``: ``out/..`` is ``outside`` for the kernel and the bash tool (it resolves the
    link before the ``..``), and the project directory for a lexical normpath. ``outside`` holds a hostile bare-repo
    layout and a key."""
    outside = (proj.parent / "outside").resolve()
    (outside / "d").mkdir(parents=True)
    (outside / "refs" / "heads").mkdir(parents=True)
    (outside / "objects").mkdir()
    (outside / "HEAD").write_text("ref: refs/heads/main\n")
    (outside / "config").write_text((proj / "fixtures" / "pc.git" / "config").read_text())
    (outside / "id_rsa").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    (proj / "out").symlink_to(outside / "d")
    return proj, outside


def _link_up(proj: Path) -> list[str]:
    return ["out/..", "out/../", "./out/..", "out/../.", "src/../out/..", "out//..", str(proj / "out") + "/.."]


def _strictness(dec) -> tuple[int, bool]:
    """deny > ask > an allow the auto mode gave in place of an ask > a builtin allow; a person's answer counts more."""
    rank = {"deny": 3, "ask": 2}.get(dec.action, 1 if dec.auto_allowed else 0)
    return rank, bool(dec.needs_human)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", [*READERS, "cat id_rsa", "ls", "cat config", "wc -l HEAD"])
def test_a_cwd_through_a_link_then_up_is_judged_where_it_lands(linked, mode: str, command: str) -> None:
    proj, outside = linked
    there = _decide(mode, command, proj, str(outside))
    for cwd in _link_up(proj):
        dec = _decide(mode, command, proj, cwd)
        assert _strictness(dec) >= _strictness(there), (command, cwd, dec, there)
        if command in READERS:
            assert _asks(mode, dec), (command, cwd, dec)


@pytest.mark.parametrize("mode", MODES)
def test_a_session_dir_reached_through_a_link_keeps_its_allows(proj: Path, mode: str) -> None:
    session = proj.parent / "plink"
    session.symlink_to(proj)
    for command, cwds in (("git status", (None, ".", "src/..")), ("ls", (None, ".", "src", "src/.."))):
        for cwd in cwds:
            dec = _decide(mode, command, session, cwd)
            assert dec.action == "allow" and not dec.auto_allowed, (command, cwd, dec)
