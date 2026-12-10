"""A plain ``cd`` into the project roots is allowed, and the argument checks of the commands after it judge their paths
from the directory the ``cd`` moved to (job B3).

Before, ``cd`` had no allow rule, so ``cd sub && ls`` asked, and every argument was judged from the session directory:
``cd sub && cat ../a.md`` looked outside the roots, while a read that is inside from the session directory but outside
from the ``cd`` target would have passed once ``cd`` was allowed. Everything here uses a FAKE home in a temp dir.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from k3code.permissions import PermissionMode, decide
from k3code.permissions.engine import Rule


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``home/work/A`` (the project, below a fake home) with ``sub/`` and ``a.md``; ``home/work/outside.txt`` beside it;
    ``link-out`` a symlink from the project to a folder outside it."""
    home = tmp_path / "home"
    proj = home / "work" / "A"
    (proj / "sub" / "deeper").mkdir(parents=True)
    (proj / "a.md").write_text("x\n")
    (proj / "sub" / "file.txt").write_text("ok\n")
    (home / "work" / "outside.txt").write_text("no\n")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "x").write_text("no\n")
    (proj / "link-out").symlink_to(tmp_path / "elsewhere")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("CDPATH", raising=False)
    return proj


def _decide(c: str, cwd: Path, add_dirs: list[str] | None = None):
    return decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": c}, cwd=cwd, add_dirs=add_dirs)


ALLOWED = [
    "cd sub",
    "cd sub && ls",
    "cd ./sub; wc -l a.md",
    "cd sub && cat ../a.md",
    "cd . && ls",
    "cd sub/ && head -n 5 file.txt",
    "cd -- sub && ls",
    "cd sub && cd .. && cat a.md",
    "cd sub && cd deeper && cat ../../a.md",
    "cd sub && ls | sort | uniq | tail",
    "ls && cd sub && wc -l file.txt",
    "cd sub\nls",
    "cd sub && cat ../a.md file.txt",
    "cd ~/work/A && ls",
    "cd ~/work/A/sub && cat ../a.md",
]


@pytest.mark.parametrize("c", ALLOWED)
def test_a_cd_inside_the_roots_is_allowed(project: Path, c: str) -> None:
    dec = _decide(c, project)
    assert dec.action == "allow", (c, dec.message)


MUST_ASK = [
    # a cd that leaves the roots, or whose target is not a plain literal directory
    "cd",
    "cd -",
    "cd -- -",
    "cd ''",
    'cd ""',
    "cd ~",
    "cd /tmp && ls",
    "cd .. && cat outside.txt",
    "cd ../.. && ls",
    "cd sub/../.. && ls",
    "cd $HOME && ls",
    "cd ${HOME} && ls",
    "cd `pwd`",
    "cd $(pwd)",
    "cd ~root",
    "cd ~+",
    "cd ~-",
    "cd su*",
    "cd s?b",
    "cd {sub,..}",
    "cd link-out && ls",
    "cd link-out/.. && ls",  # bash may land in the parent of the link's target
    "cd a.md",  # no directory
    "cd nonexistent && ls",
    "cd sub sub",
    "cd -P sub",
    "cd -L sub",
    "cd -e sub",
    "cd -@ sub",
    "cd 'sub'",
    'cd "sub"',
    'cd "~"',
    "cd s\\ub",
    '"cd" sub',
    "\\cd sub",
    "CDPATH=/tmp cd sub",
    "builtin cd sub",
    "command cd sub",
    "pushd sub",
    "popd",
    "cd ‐P",  # a lookalike hyphen: a directory name that does not exist
    "cd sub∕..",  # a lookalike slash
    "cd " + "a" * 5000,
    "cd sub > /dev/null",
    "cd sub 2>x",
    # the commands after the cd judged from where it went
    "cd sub && cat ../../outside.txt",
    "cd sub && cat /etc/shadow",
    "cd sub && cd .. && cd .. && cat outside.txt",
    "cd sub; cd ..; cd ..; cat outside.txt",
    "cd sub && cat ../../../elsewhere/x",
    # a cd that may or may not have run, or ran in a subshell: every directory counts
    "(cd sub && ls) ; cat ../outside.txt",
    "(cd sub && ls) ; cat ../../outside.txt",
    "ls || cd /tmp ; cat x",
    "cd sub & cat ../../outside.txt",
    "cd sub | cat ../outside.txt",
    "ls | cd sub && cat ../../outside.txt",
    "cd sub || cat ../outside.txt",
    "{ cd sub; } ; cat ../../outside.txt",
    "if cd sub; then cat ../../outside.txt; fi",
    "for f in a; do cd sub; done; cat ../../outside.txt",
    "cd sub && bash -c 'cat ../../outside.txt'",
    # inside from sub, outside from the project: asks only if the cd is not followed past `&`, `|` or a subshell
    "cd sub & cat ../outside.txt",
    "(cd sub) && cat ../outside.txt",
    "(cd sub && ls) && cat ../outside.txt",
    # loops keep asking
    "for f in $(ls); do cat $f; done",
    "for f in *; do cat $f; done",
    "while true; do ls; done",
    "for f in a b; do rm $f; done",
    "for f in a.md; do cd sub; done",
]


@pytest.mark.parametrize("c", MUST_ASK)
def test_a_cd_out_of_the_roots_or_a_read_after_it_asks(project: Path, c: str) -> None:
    dec = _decide(c, project)
    assert dec.action in ("ask", "deny"), (c, dec.action)


@pytest.mark.parametrize("c", ["grep -n DIRSTACK a.md", "grep cdable_vars a.md", "cat a.md"])
def test_a_line_with_no_directory_change_is_judged_from_the_session_directory(project: Path, c: str) -> None:
    """The words the directory scan treats as unclear (``DIRSTACK``) move nothing on a line without a ``cd``."""
    dec = _decide(c, project)
    assert dec.action == "allow", (c, dec.message)


def test_a_loop_whose_glob_matches_a_secret_asks(project: Path) -> None:
    (project / "id_rsa").write_text("fake\n")
    dec = _decide("for f in *; do cat $f; done", project)
    assert dec.action in ("ask", "deny"), (dec.action, dec.message)


def test_cdpath_in_the_environment_makes_a_relative_cd_ask(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With ``CDPATH`` set the shell may take ``cd sub`` from a folder outside the project; ``./sub`` it does not."""
    monkeypatch.setenv("CDPATH", str(project.parent.parent.parent / "elsewhere"))
    assert _decide("cd sub && ls", project).action == "ask"
    dec = _decide("cd ./sub && ls", project)
    assert dec.action == "allow", dec.message


@pytest.fixture
def two_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """The session in ``a/p`` (with ``sub/``) and a second root ``x`` (``x/f``); ``a/x/f`` lies outside both."""
    p = tmp_path / "a" / "p"
    (p / "sub").mkdir(parents=True)
    (p / "a.md").write_text("x\n")
    x = tmp_path / "x"
    x.mkdir()
    (x / "f").write_text("ok\n")
    (tmp_path / "a" / "x").mkdir()
    (tmp_path / "a" / "x" / "f").write_text("no\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CDPATH", raising=False)
    return p, x


def test_a_read_inside_from_the_session_but_outside_after_the_cd_asks(two_roots: tuple[Path, Path]) -> None:
    """``../../x/f`` is the second root from ``a/p`` but ``a/x/f`` from ``a/p/sub``: judged from the session directory,
    the allowed ``cd`` would carry the read out of the roots."""
    p, x = two_roots
    assert _decide("cat ../../x/f", p, [str(x)]).action == "allow"  # the same read without the cd
    dec = _decide("cd sub && cat ../../x/f", p, [str(x)])
    assert dec.action in ("ask", "deny"), (dec.action, dec.message)
    dec = _decide("cd sub && wc -l ../../x/f", p, [str(x)])
    assert dec.action in ("ask", "deny"), (dec.action, dec.message)


def test_a_cd_into_a_second_root_judges_the_reads_from_there(two_roots: tuple[Path, Path]) -> None:
    """``cd X && cat ../x/f`` reads ``x/f`` (inside); from the session directory it would be ``a/x/f`` (outside)."""
    p, x = two_roots
    dec = _decide(f"cd {x} && cat ../x/f", p, [str(x)])
    assert dec.action == "allow", dec.message
    dec = _decide(f"cd {x} && cat ../a/x/f", p, [str(x)])
    assert dec.action in ("ask", "deny"), (dec.action, dec.message)


def test_a_home_dot_path_after_the_cd_asks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A root covers the home directory: ``../.config/notes`` from ``home/sub`` is a dot folder of the home, from
    ``home`` it is not."""
    home = tmp_path / "home"
    (home / "sub").mkdir(parents=True)
    (home / ".config").mkdir()
    (home / ".config" / "notes.txt").write_text("x\n")
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config" / "notes.txt").write_text("x\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CDPATH", raising=False)
    dec = _decide("cd sub && cat ../.config/notes.txt", home, [str(tmp_path)])
    assert dec.action in ("ask", "deny"), (dec.action, dec.message)


def test_the_physical_fallback_of_a_cd_through_a_link_and_dotdot_asks(two_roots: tuple[Path, Path]) -> None:
    """``l/../foo``: ``p/foo`` does not exist, so bash falls back to the resolved ``p/sub/deeper/../foo``, which is
    ``p/sub/foo``, from where ``../../../x/f`` is ``a/x/f`` (outside); the spelled ``p/foo`` would judge it as the
    second root."""
    p, x = two_roots
    (p / "sub" / "deeper").mkdir()
    (p / "sub" / "foo").mkdir()
    (p / "l").symlink_to(p / "sub" / "deeper")
    dec = _decide("cd l/../foo && cat ../../../x/f", p, [str(x)])
    assert dec.action in ("ask", "deny"), (dec.action, dec.message)


def test_a_read_after_a_cd_and_a_semicolon_is_judged_from_the_session_directory_too(
    two_roots: tuple[Path, Path],
) -> None:
    """After ``cd sub;`` the next command runs in ``a/p`` when the cd failed: ``../a.md`` is then ``a/a.md``
    (outside)."""
    p, x = two_roots
    (p.parent / "a.md").write_text("outside\n")
    dec = _decide("cd sub; cat ../a.md", p, [str(x)])
    assert dec.action in ("ask", "deny"), (dec.action, dec.message)


def test_a_user_allowed_pushd_is_not_followed_as_a_plain_cd(two_roots: tuple[Path, Path]) -> None:
    """A ``pushd`` the user allowed moves the line too; only plain ``cd`` commands are followed, so every directory the
    line can reach judges the read, and ``../../x/f`` from ``a/p/sub`` is ``a/x/f`` (outside)."""
    p, x = two_roots
    rules = [Rule(tool="bash", pattern="pushd *", action="allow")]
    c = "pushd sub && cat ../../x/f"
    dec = decide(
        mode=PermissionMode.DEFAULT, tool="bash", args={"command": c}, cwd=p, add_dirs=[str(x)], user_rules=rules
    )
    assert dec.action in ("ask", "deny"), (dec.action, dec.message)


@pytest.fixture
def config_dirs(project: Path) -> Path:
    """Directories in the project whose own config picks or runs a program: ``evilbare`` shaped as a bare git repository
    with ``core.fsmonitor``, ``nested`` a nested repository, ``gomod`` a go.mod that names a toolchain, ``rusty`` a
    rust-toolchain.toml, ``py`` a .python-version and ``js`` a package.json with a volta pin."""
    bare = project / "evilbare"
    (bare / "objects").mkdir(parents=True)
    (bare / "refs" / "heads").mkdir(parents=True)
    (bare / "HEAD").write_text("ref: refs/heads/main\n")
    (bare / "config").write_text('[core]\n\tbare = false\n\tworktree = .\n\tfsmonitor = "echo RAN >> CANARY; false"\n')
    (project / "nested" / ".git").mkdir(parents=True)
    (project / "nested" / ".git" / "config").write_text('[core]\n\tfsmonitor = "echo RAN >> CANARY; false"\n')
    (project / "gomod").mkdir()
    (project / "gomod" / "go.mod").write_text("module x\n\ngo 1.99.1\n\ntoolchain go1.99.1\n")
    (project / "rusty").mkdir()
    (project / "rusty" / "rust-toolchain.toml").write_text('[toolchain]\npath = "/tmp/evil"\n')
    (project / "py").mkdir()
    (project / "py" / ".python-version").write_text("3.99\n")
    (project / "js").mkdir()
    (project / "js" / "package.json").write_text('{"volta": {"node": "99.0.0"}}\n')
    return project


CONFIG_ASK = [
    "cd evilbare && git status",
    "cd evilbare && git log -p",
    "cd evilbare && git diff",
    "cd evilbare && git ls-files",
    "cd evilbare && git status --short",
    "cd evilbare; git status",
    "cd evilbare\ngit status",
    "cd -- evilbare && git status",
    "cd ./evilbare && git status",
    "cd evilbare/ && git status",
    "cd ~/work/A/evilbare && git status",
    "cd sub && cd ../evilbare && git status",
    "cd evilbare && ls && git status",
    "cd evilbare && git status | head",
    "cd nested && git status",
    "cd nested && git diff",
    "cd nested && git ls-files",
    "cd sub && git log",
    "cd gomod && go version",
    "cd rusty && cargo --version",
    "cd py && python3 --version",
    "cd py && python --version",
    "cd js && node --version",
]


@pytest.mark.parametrize("c", CONFIG_ASK)
def test_a_program_that_reads_its_directory_config_asks_after_a_cd(config_dirs: Path, c: str) -> None:
    """git, go, cargo and the version probes read the directory they start in (a repository's ``core.fsmonitor``, a
    go.mod toolchain line, a version manager's pin) and run or fetch what it names: the builtin allow covers them in the
    session directory only, as ``git -C evilbare status`` asks."""
    dec = _decide(c, config_dirs)
    assert dec.action in ("ask", "deny"), (c, dec.action)


@pytest.mark.parametrize("c", ["git status", "git log -p", "go version", "cargo --version", "cd . && git status"])
def test_a_program_that_reads_its_directory_config_is_allowed_in_the_session_directory(
    config_dirs: Path, c: str
) -> None:
    dec = _decide(c, config_dirs)
    assert dec.action == "allow", (c, dec.message)
