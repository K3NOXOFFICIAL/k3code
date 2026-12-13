"""git reads any directory that holds ``HEAD``, ``refs/`` and ``objects/`` as a bare repository, with its ``config``
and ``hooks``. Before, the edit tools wrote ``sub/config``, ``sub/HEAD``, ``sub/refs/...`` and ``sub/objects/...``
unasked in accept-edits mode (no name in _PROTECTED matched), and a planted config (``remote.origin.url=ext::sh -c
...``, ``protocol.ext.allow=always``, ``extensions.partialClone``) ran a program on the host the next time a git
reader opened that directory. Now that layout is guarded as ``.git`` is; a file named ``config`` elsewhere is not."""

from __future__ import annotations

from pathlib import Path

import pytest

from k3code.permissions import decide

MODES = ["default", "accept-edits", "auto", "yolo"]


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    """A project with ``sub`` holding ``refs/`` and ``objects/``, ``half`` holding only ``objects/``, and plain dirs."""
    (tmp_path / "sub" / "refs" / "heads").mkdir(parents=True)
    (tmp_path / "sub" / "objects" / "info").mkdir(parents=True)
    (tmp_path / "half" / "objects").mkdir(parents=True)
    (tmp_path / "cfg").mkdir()
    (tmp_path / "src" / "hooks").mkdir(parents=True)
    (tmp_path / "alias").symlink_to("sub")
    return tmp_path


def _decide(tool: str, rel: str, cwd: Path, mode: str = "accept-edits"):
    return decide(mode=mode, tool=tool, args={"path": rel}, cwd=cwd)


GUARDED = [
    # the reported reproducers
    "sub/config",
    "sub/HEAD",
    "sub/hooks/x",
    "sub/refs/heads/main",
    "sub/objects/info/x",
    # case, new files, deeper paths, other names for the same directory
    "sub/CONFIG",
    "sub/head",
    "sub/Config",
    "sub/hooks/pre-commit",
    "sub/Hooks/post-checkout",
    "sub/refs/remotes/origin/HEAD",
    "sub/objects/ab/cdef0123",
    "sub/objects/pack/pack-1.pack",
    "sub/./config",
    "cfg/../sub/config",
    "alias/config",
    "alias/hooks/x",
    "half/config",
    "half/HEAD",
    "half/refs/heads/main",
]

ALLOWED = [
    "cfg/config",
    "config",
    "src/hooks/useThing.ts",
    "src/HEAD",
    "sub/README.md",
    "sub/description",
    "refs/notes.md",
    "objects/a.json",
]


@pytest.mark.parametrize("tool", ["write", "edit"])
@pytest.mark.parametrize("rel", GUARDED)
def test_a_bare_repository_layout_needs_a_person(proj: Path, tool: str, rel: str) -> None:
    for mode in MODES:
        dec = _decide(tool, rel, proj, mode)
        assert dec.action == "ask" and dec.needs_human and dec.always_ask, (mode, rel, dec)


@pytest.mark.parametrize("tool", ["write", "edit"])
@pytest.mark.parametrize("rel", ALLOWED)
def test_files_outside_such_a_layout_keep_their_decision(proj: Path, tool: str, rel: str) -> None:
    dec = _decide(tool, rel, proj)
    assert dec.action == "allow" and not dec.needs_human, (rel, dec)


@pytest.mark.parametrize(
    "steps",
    [
        ["new/config", "new/HEAD", "new/refs/heads/main", "new/objects/info/x"],
        ["new/objects/info/x", "new/refs/heads/main", "new/HEAD", "new/config"],
        ["new/HEAD", "new/refs/heads/main", "new/config", "new/objects/info/x"],
    ],
)
def test_building_the_layout_file_by_file_asks_before_it_is_complete(proj: Path, steps: list[str]) -> None:
    """Each allowed write is made for real; the layout (HEAD, refs, objects) is never finished without a person."""
    for rel in steps:
        dec = _decide("write", rel, proj)
        if dec.action != "allow":
            assert dec.needs_human, (rel, dec)
            return
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text("x\n")
    pytest.fail(f"every step was allowed: {steps}")


def test_the_git_directory_is_still_guarded(proj: Path) -> None:
    for rel in (".git/config", ".git/hooks/pre-commit", "sub/.git/config"):
        dec = _decide("write", rel, proj)
        assert dec.action == "ask" and dec.needs_human, (rel, dec)
