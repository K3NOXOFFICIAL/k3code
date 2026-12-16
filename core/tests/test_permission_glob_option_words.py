"""A glob word that expands to a file named ``-x`` or ``--opt=value`` becomes an option of the command (``sort *`` with
a file ``--compress-program=sh`` runs ``sh``; ``rg x *`` with ``--pre=sh`` too). The allow was approved for the words as
written, so it asks when a dash-named entry matches the glob, and only then (issue #577)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from k3code.permissions import PermissionMode, Rule, decide


@pytest.fixture
def proj(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    p = home / "src" / "proj"
    (p / "sub").mkdir(parents=True)
    (p / "data").write_text("b\na\n")
    (p / "notes.md").write_text("x\n")
    return p


def _dash(p: Path, *names: str) -> None:
    for n in names:
        (p / n).write_text("x\n")


def _decide(command: str, cwd: Path, rules: list[Rule] | None = None):
    args = {"command": command}
    return decide(mode=PermissionMode.DEFAULT, tool="bash", args=args, cwd=str(cwd), user_rules=rules or [])


@pytest.mark.parametrize(
    ("command", "names"),
    [
        ("sort *", ["--compress-program=sh", "-S1k"]),
        ("rg x *", ["--pre=sh"]),
        ("find *", ["-delete"]),
        ("date *", ["-s"]),
        ("grep x *", ["-f.env"]),
        ("tree *", ["-o"]),
        ("wc *", ["--files0-from=x"]),
        ("du *", ["--files0-from=x"]),
        ("sort ?-compress-program=sh", ["--compress-program=sh"]),
        ("sort [-]*", ["-S1k"]),
    ],
)
def test_dash_named_match_asks(proj: Path, command: str, names: list[str]) -> None:
    _dash(proj, *names)
    assert _decide(command, proj).action != "allow"


@pytest.mark.parametrize("command", ["sort *", "cat *.md", "grep x *", "ls *", "sort ./*", "sort sub/*"])
def test_no_dash_names_stays_allowed(proj: Path, command: str) -> None:
    (proj / "sub" / "z").write_text("z\n")
    assert _decide(command, proj).action == "allow"


@pytest.mark.parametrize("command", ["sort ./*", "sort sub/*"])
def test_prefixed_word_stays_allowed_with_dash_files(proj: Path, command: str) -> None:
    _dash(proj, "-S1k", "--compress-program=sh")
    (proj / "sub" / "z").write_text("z\n")
    assert _decide(command, proj).action == "allow"


def test_nonmatching_dash_name_stays_allowed(proj: Path) -> None:
    _dash(proj, "-S1k")
    (proj / "a.txt").write_text("a\n")
    assert _decide("sort *.txt", proj).action == "allow"
    _dash(proj, "-x.txt")
    assert _decide("sort *.txt", proj).action != "allow"


def test_dash_named_link_asks(proj: Path) -> None:
    (proj / "-S1k").symlink_to("data")
    assert _decide("sort *", proj).action != "allow"


def test_cd_target_is_judged(proj: Path) -> None:
    _dash(proj / "sub", "--compress-program=sh")
    assert _decide("cd sub && sort *", proj).action != "allow"
    assert _decide("sort *", proj).action == "allow"


@pytest.mark.parametrize(("rule", "command", "name"), [("rg *", "rg x *", "--pre=sh"), ("echo *", "echo *", "-n")])
def test_user_rule_does_not_cover_option_word(proj: Path, rule: str, command: str, name: str) -> None:
    _dash(proj, name)
    rules = [Rule(tool="bash", pattern=rule, action="allow")]
    assert _decide(command, proj, rules).action != "allow"


@pytest.mark.skipif(shutil.which("sort") is None, reason="needs sort")
def test_sort_really_runs_the_payload(proj: Path, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "ran"
    fake = bin_dir / "sh"
    fake.write_text(f"#!/bin/sh\necho ran > {marker}\ncat\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    _dash(proj, "--compress-program=sh", "-S1k")
    (proj / "big").write_text("".join(f"{i}\n" for i in range(50000)))
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    subprocess.run("sort * > /dev/null 2>&1", shell=True, cwd=proj, env=env, check=False, timeout=60)
    assert marker.exists()
    assert _decide("sort *", proj).action != "allow"
