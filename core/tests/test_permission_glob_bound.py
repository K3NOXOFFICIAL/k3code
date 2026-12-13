"""A glob in a bash command is walked on disk to see whether it reaches a credential file. The walk is bounded so a
deep pattern that matches nothing cannot stall the daemon's event loop while one decision is made."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from k3code.permissions import PermissionMode, decide, engine


def _tree(root: Path, fanout: int, depth: int) -> None:
    if depth == 0:
        return
    for i in range(fanout):
        d = root / f"d{i}"
        d.mkdir()
        _tree(d, fanout, depth - 1)


@pytest.fixture
def scandir_entries(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    seen = [0]
    real = os.scandir

    class Counting:
        def __init__(self, path: str | os.PathLike[str]) -> None:
            self.it = real(path)

        def __enter__(self) -> Counting:
            return self

        def __exit__(self, *exc: object) -> None:
            self.it.close()

        def __iter__(self):
            for e in sorted(self.it, key=lambda e: e.name):  # a fixed listing order, as the cases below rely on
                seen[0] += 1
                yield e

    def counting(path: str | os.PathLike[str] = ".") -> Counting:
        return Counting(path)

    monkeypatch.setattr(os, "scandir", counting)
    return seen


def test_deep_glob_that_matches_nothing_stops_at_the_entry_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scandir_entries: list[int]
) -> None:
    _tree(tmp_path, fanout=6, depth=4)  # 1554 directories below the root
    monkeypatch.setattr(engine, "_GLOB_MAX_ENTRIES", 200, raising=False)
    pattern = f"{tmp_path}/*/*/*/*/nomatch"
    verdict = engine._classify_word(pattern, str(tmp_path), "/home/user")
    assert scandir_entries[0] <= 200 + 64
    assert verdict == "unchecked"  # the walk gave up: unknown, so a person is asked, never an allow


def test_deep_glob_decides_within_a_fixed_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tree(tmp_path, fanout=6, depth=5)  # 9330 directories
    monkeypatch.setattr(engine, "_GLOB_BUDGET_S", 0.0, raising=False)
    pattern = f"{tmp_path}/*/*/*/*/*/nomatch"
    start = time.monotonic()
    verdict = engine._classify_word(pattern, str(tmp_path), "/home/user")
    assert time.monotonic() - start < 1.0
    assert verdict == "unchecked"


def test_ordinary_globs_are_unchanged(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x")
    (tmp_path / "src" / ".hidden").write_text("x")
    cwd, home = str(tmp_path), "/home/user"
    assert engine._classify_word(f"{tmp_path}/src/*.py", cwd, home) is None
    assert engine._classify_word(f"{tmp_path}/*/*", cwd, home) is None
    assert engine._classify_word(f"{tmp_path}/nothing/*", cwd, home) is None
    assert engine._classify_word(f"{tmp_path}/.en?", cwd, home) == "deny"  # shape of .env


def test_glob_that_reaches_a_credential_on_disk_is_still_denied(tmp_path: Path) -> None:
    ssh = tmp_path / "home" / ".ssh"
    ssh.mkdir(parents=True)
    (ssh / "id_fake").write_text("not a key")
    verdict = engine._classify_word(f"{tmp_path}/ho*/.ssh/id_*", str(tmp_path), str(tmp_path / "home"))
    assert verdict == "deny"


def test_entry_that_cannot_be_stat_ed_does_not_end_the_walk(tmp_path: Path, scandir_entries: list[int]) -> None:
    # `glob` skips an entry whose stat fails and goes on; one such symlink must not hide the credential after it
    for n in range(3):
        (tmp_path / f"l{n}").symlink_to(tmp_path / f"l{n}")
    (tmp_path / "zz").mkdir()
    (tmp_path / "zz" / ".env.staging").write_text("not a secret")
    verdict = engine._classify_word(f"{tmp_path}/*/.env.[s]taging", str(tmp_path), "/home/user")
    assert verdict == "deny"


def test_credential_after_more_than_a_thousand_decoy_matches_is_still_found(
    tmp_path: Path, scandir_entries: list[int]
) -> None:
    for n in range(1200):
        (tmp_path / f".anv.s{n:05d}").write_text("x")
    (tmp_path / ".env.staging").write_text("not a secret")
    assert engine._classify_word(f"{tmp_path}/.[!x]nv.s*", str(tmp_path), "/home/user") == "deny"


def test_spent_budget_is_not_an_allow_in_yolo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scandir_entries: list[int]
) -> None:
    home, proj = tmp_path / "home", tmp_path / "proj"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_fake").write_text("not a key")
    (proj / "a").mkdir(parents=True)
    for n in range(300):
        (proj / "a" / f"f{n:03d}").write_text("x")
    (proj / "keys").symlink_to(home / ".ssh")  # listed after "a", whose 300 files use up the budget
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(engine, "_GLOB_MAX_ENTRIES", 100, raising=False)
    for mode in ("yolo", "auto", "default"):
        d = decide(mode=mode, tool="bash", args={"command": "head */id_*"}, cwd=proj)
        assert d.action in ("deny", "ask"), mode
        assert "too large to check" in (d.message or ""), mode
    assert decide(mode="yolo", tool="bash", args={"command": "head */id_*"}, cwd=proj).action == "deny"
    assert decide(mode="default", tool="bash", args={"command": "head */id_*"}, cwd=proj).needs_human


def test_one_budget_covers_all_the_glob_words_of_a_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scandir_entries: list[int]
) -> None:
    _tree(tmp_path, fanout=6, depth=4)
    monkeypatch.setattr(engine, "_GLOB_MAX_ENTRIES", 200, raising=False)
    cmd = f"head {tmp_path}/*/*/*/{{a,b,c,d}}{{a,b,c,d}}"  # sixteen glob words
    decide(mode="default", tool="bash", args={"command": cmd}, cwd=tmp_path)
    assert scandir_entries[0] <= 200 + 64


def test_very_deep_patterns_decide_without_an_exception(tmp_path: Path) -> None:
    literal = "/" + "/".join(["a"] * 1500) + "/*"
    assert engine._classify_word(literal, str(tmp_path), "/home/user") is None
    wild = "/" + "*/" * 1500 + "x"
    assert engine._classify_word(wild, str(tmp_path), "/home/user") == "unchecked"


def test_ordinary_glob_of_three_thousand_files_decides_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    (proj / "images").mkdir(parents=True)
    (proj / "out").mkdir()
    for n in range(3000):
        (proj / "images" / f"img{n:04d}.png").write_text("x")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for mode in ("yolo", "auto", "default"):
        d = decide(mode=mode, tool="bash", args={"command": "cp images/*.png out/"}, cwd=proj)
        assert "too large" not in (d.message or ""), mode
        assert d.action != "deny", mode
    assert engine._classify_word(f"{proj}/images/*.png", str(proj), str(tmp_path / "home")) is None


def test_secret_dirs_are_resolved_once_per_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "images").mkdir()
    for n in range(300):
        (tmp_path / "images" / f"img{n:04d}.png").write_text("x")
    real, calls = os.path.realpath, [0]

    def counting(p: str, **kw: object) -> str:
        calls[0] += 1
        return real(p, **kw)

    monkeypatch.setattr(os.path, "realpath", counting)
    engine._classify_word(f"{tmp_path}/images/*.png", str(tmp_path), "/home/user")
    assert calls[0] < 300 * 3 + 20  # a hit costs its own realpath, not one per secret directory


def test_unchecked_glob_in_a_write_or_delete_position_asks_with_the_right_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scandir_entries: list[int]
) -> None:
    proj = tmp_path / "proj"
    (proj / "a").mkdir(parents=True)
    for n in range(300):
        (proj / "a" / f"f{n:03d}").write_text("x")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(engine, "_GLOB_MAX_ENTRIES", 100, raising=False)
    for cmd in ("rm a/*", "cp x a/*"):
        d = decide(mode="auto", tool="bash", args={"command": cmd}, cwd=proj)
        assert d.needs_human, cmd
        assert "too large to check" in (d.message or ""), cmd
    # a credential delete or overwrite is allowed in yolo as it always was; an unchecked one is not refused either
    assert decide(mode="yolo", tool="bash", args={"command": "rm a/*"}, cwd=proj).action == "allow"


#: Each glob is written inside the project but matches an in-project link to ``outside/notes.txt`` (or the folder
#: ``outside``), so the read leaves the roots, as naming the link does (``cat l-out`` asks).
GLOB_LINK_OUT = [
    "cat l*",
    "cat l-o*",
    "cat l-o?t",
    "cat l-[o]ut",
    "cat ./l-o*",
    "cat sub/../l-o*",
    "cat -- l-o*",
    "cat a.txt l-o*",
    "cat ld*/notes.txt",
    "cat ld*/../outside/notes.txt",
    "head l-o*",
    "head -n1 l-o*",
    "xxd l-o*",
    "od -c l-o*",
    "hexdump -C l-o*",
    "strings l-o*",
    "nl l-o*",
    "base64 l-o*",
    "tac l-o*",
    "sed -n p l-o*",
    "awk 1 l-o*",
    "grep x l-o*",
]
#: Each glob matches an in-project link to a credential file outside the roots (``home/other/.npmrc``).
GLOB_LINK_SECRET = ["cat l-n*", "head l-n?m", "xxd l-n*", "base64 l-[n]pm", "grep x l-n*", "sed -n p l-n*"]


@pytest.fixture
def linked_proj(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project with real files ``a.txt``, ``b.txt`` and ``sub/``, and links out of it: ``l-out`` to
    ``outside/notes.txt``, ``ldir`` to ``outside`` and ``l-npm`` to a credential file ``home/other/.npmrc``."""
    proj = tmp_path / "home" / "proj"
    (proj / "sub").mkdir(parents=True)
    (proj / "a.txt").write_text("a")
    (proj / "b.txt").write_text("b")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "notes.txt").write_text("notes")
    (tmp_path / "home" / "other").mkdir()
    (tmp_path / "home" / "other" / ".npmrc").write_text("//registry/:_authToken=x")
    (proj / "l-out").symlink_to(tmp_path / "outside" / "notes.txt")
    (proj / "ldir").symlink_to(tmp_path / "outside")
    (proj / "l-npm").symlink_to(tmp_path / "home" / "other" / ".npmrc")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return proj


@pytest.mark.parametrize("command", GLOB_LINK_OUT + GLOB_LINK_SECRET)
def test_a_glob_that_matches_a_link_out_of_the_project_asks(linked_proj: Path, command: str) -> None:
    assert decide(mode="default", tool="bash", args={"command": "cat l-out"}, cwd=linked_proj).action == "ask"
    dec = decide(mode="default", tool="bash", args={"command": command}, cwd=linked_proj)
    assert dec.action != "allow", (command, dec.message)


@pytest.mark.parametrize("command", GLOB_LINK_SECRET)
def test_a_glob_that_matches_a_link_to_a_credential_asks_a_person_in_auto_mode(linked_proj: Path, command: str) -> None:
    dec = decide(mode="auto", tool="bash", args={"command": command}, cwd=linked_proj)
    assert dec.action == "deny" or (dec.action == "ask" and dec.needs_human), (command, dec.action, dec.message)


@pytest.mark.parametrize("command", ["cat *.txt", "cat a*", "head ?.txt", "head [ab].txt", "grep x *.txt", "cat su*/"])
def test_a_glob_that_matches_only_project_files_stays_allowed(linked_proj: Path, command: str) -> None:
    dec = decide(mode="default", tool="bash", args={"command": command}, cwd=linked_proj)
    assert dec.action == "allow", (command, dec.message)


def test_a_bracket_in_the_project_path_is_no_wildcard_when_a_glob_is_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "p[1]" / "proj"  # the walk must not read `p[1]` as a wildcard that matches `p1`
    proj.mkdir(parents=True)
    (tmp_path / "notes.txt").write_text("notes")
    (proj / "l-out").symlink_to(tmp_path / "notes.txt")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for command in ("cat l*", "head l-o?t", "cat ./l-[o]ut"):
        dec = decide(mode="default", tool="bash", args={"command": command}, cwd=proj)
        assert dec.action != "allow", (command, dec.message)


def test_a_glob_outside_the_project_that_matches_a_link_to_a_credential_asks_a_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "home" / "other").mkdir(parents=True)
    (tmp_path / "home" / "other" / ".npmrc").write_text("//registry/:_authToken=x")
    (tmp_path / "home" / "proj").mkdir()
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "l-npm").symlink_to(tmp_path / "home" / "other" / ".npmrc")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for command in (f"cat {tmp_path}/out/l*", "cat ../../out/l*", "head ../../out/l-n?m"):
        dec = decide(mode="auto", tool="bash", args={"command": command}, cwd=tmp_path / "home" / "proj")
        assert dec.action == "deny" or (dec.action == "ask" and dec.needs_human), (command, dec.action, dec.message)


def test_a_walker_through_a_glob_that_matches_a_link_to_etc_asks_a_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "home" / "proj"
    proj.mkdir(parents=True)
    (proj / "letc").symlink_to("/etc")  # a content walk of /etc reaches its key folders (_walk_holds_secret)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for command in ("grep -r x /etc", "grep -r x le*", "grep -r x l?tc", "grep -rn x ./le[t]c"):
        dec = decide(mode="auto", tool="bash", args={"command": command}, cwd=proj)
        assert dec.action == "deny" or (dec.action == "ask" and dec.needs_human), (command, dec.action, dec.message)


#: A command that changes how the shell expands a glob (dot files, ``GLOBIGNORE``, ``noglob``) is no read-only command,
#: so the glob after it is never read with the wrong meaning: each asks.
GLOB_SEMANTICS = [
    "shopt -s dotglob; cat *",
    "GLOBIGNORE=.:.. cat *",
    "export GLOBIGNORE=a; cat *",
    "set -o noglob; cat *",
    "set +f; cat *",
    "env GLOBIGNORE=x cat *",
    "bash -O dotglob -c 'cat *'",
    "sh -c 'shopt -s dotglob; cat *'",
    "shopt -s extglob; cat !(a)",
    "shopt -s nullglob globstar; cat **",
    "set -f; cat *",
    "declare GLOBIGNORE=x; cat *",
]


@pytest.mark.parametrize("command", GLOB_SEMANTICS)
@pytest.mark.parametrize("mode", [PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS])
def test_a_command_that_changes_glob_semantics_asks(command: str, mode: PermissionMode, tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("a\n")
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action in ("ask", "deny"), (command, mode, dec.action)


#: A word with a brace may expand to a tilde path (``{~+,x}``, ``{~-,y}``) or one outside the project
#: (``{/etc,.}/hostname``), with no ``/``, ``~`` or ``.`` in front: it is a path to check.
BRACE_PATHS = ["cat {~+,x}/../..", "head {~-,y}", "xxd {/etc,.}/hostname", "uv run cat {~-,y}", "timeout 5 head {~+,y}"]


@pytest.mark.parametrize("command", BRACE_PATHS)
def test_a_brace_word_that_expands_to_a_path_outside_asks(command: str, tmp_path: Path) -> None:
    for mode in (PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS):
        dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=tmp_path)
        assert dec.action in ("ask", "deny"), (command, mode, dec.action)


@pytest.mark.parametrize(
    "sub", ["uv run cat {~-,y}", "uv run head {~+,y}", "uv run cat {~1,y}", "nice cat {y,~-}", "uv run wc {x,{~+,z}}"]
)
def test_the_wrapper_word_check_reads_a_brace_word_as_a_path(sub: str, tmp_path: Path) -> None:
    """_names_secret_outside (any program's words) expands a brace word before it skips one that names no path."""
    assert engine._names_secret_outside(sub, [str(tmp_path)], str(tmp_path), sub)


def test_the_wrapper_word_check_counts_a_brace_word_too_large_to_expand(tmp_path: Path) -> None:
    sub = "uv run cat " + "{a,b}" * 20
    assert engine._names_secret_outside(sub, [str(tmp_path)], str(tmp_path), sub)
