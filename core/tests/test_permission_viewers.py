"""The builtin text and binary viewers (xxd, od, hexdump, strings, nl, tac, rev, column, paste, comm, join, fold, fmt,
expand, unexpand, base64, seq, nproc, getconf, arch): they print to stdout, so their listed options run unasked. Every
spelling that writes a file, reads an options file, reads outside the project or loops for long still asks."""

from __future__ import annotations

from pathlib import Path

import pytest

from k3code.permissions import PermissionMode, decide

ALLOW = [
    "xxd a.md",
    "xxd -l 16 a.md",
    "xxd -l16 a.md",
    "xxd -p a.md",
    "xxd -ps a.md",
    "xxd -c 8 -g 1 a.md",
    "xxd -s -16 a.md",
    "xxd -u -C -d a.md",
    "xxd -i a.md",
    "xxd -- a.md",
    "xxd - ",
    "od -c a.md",
    "od -An -tx1 a.md",
    "od -A x -t x1z -v a.md",
    "od -N 16 -j 4 a.md",
    "od -w8 a.md",
    "od --format=x1 --read-bytes=16 a.md",
    "hexdump -C a.md",
    "hexdump -n 16 -s 4 -C a.md",
    "hexdump --canonical --length=16 a.md",
    "strings a.md",
    "strings -n 8 a.md",
    "strings -a -t x a.md",
    "strings -8 a.md",
    "nl a.md",
    "nl -ba -w3 a.md",
    "nl --body-numbering=a a.md",
    "tac a.md",
    "tac -s , a.md",
    "rev a.md",
    "column -t a.md",
    "column -t -s , a.md",
    "column -t -o ' | ' a.md",
    "column --table --separator=, a.md",
    "paste a.md a.md",
    "paste -d , -s a.md",
    "comm a.md a.md",
    "comm -12 a.md a.md",
    "join a.md a.md",
    "join -t , -1 1 -2 1 a.md a.md",
    "fold -w 20 a.md",
    "fold -s -w20 a.md",
    "fmt a.md",
    "fmt -w 60 a.md",
    "expand a.md",
    "expand -t 4 a.md",
    "unexpand -a a.md",
    "base64 a.md",
    "base64 -d a.md",
    "base64 -w0 a.md",
    "base64 --decode --ignore-garbage a.md",
    "seq 1 3",
    "seq 5",
    "seq 0 2 10",
    "seq -w 1 10",
    "seq -s , 1 3",
    "seq 0 0.5 2",
    "seq 1 100000",
    "nproc",
    "nproc --all",
    "nproc --ignore=1",
    "getconf PAGESIZE",
    "getconf _NPROCESSORS_ONLN",
    "getconf LONG_BIT",
    "getconf -a",
    "arch",
    "tail -c 200 a.md | xxd | tail -3",
    "cat a.md | xxd -p | head -n 2",
    "cat a.md | od -c",
    "sort a.md | uniq | rev | tac",
    "cut -d, -f1 a.md | paste -sd, -",
    "nl --number-width=6 a.md",
    "nl -w 99 a.md",
    "expand -t 4,8 a.md",
    "expand --tabs=2 a.md",
    "unexpand -t 8 a.md",
    "seq -f %g 1 3",
    "seq -f %.2f 0 0.5 2",
    "seq -f n%03g 1 3",
    "seq --format=%e 1 3",
    "seq -s , -w 1 0.5 100",
    "cat -- a.md",
    "od -c -- a.md",
]


@pytest.mark.parametrize("command", ALLOW)
def test_viewer_allows(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("a|b\nc|d\n")
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action == "allow", (command, dec.message)


ASK = [
    # xxd: -r reverts (writes binary), a second operand is the file xxd writes, and xxd reads no option after its
    # first operand (`xxd a.md -p` writes `-p`)
    "xxd -r a.md out",
    "xxd -r a.md",
    "xxd -r -p a.md",
    "xxd -rp a.md",
    "xxd -pr a.md",
    "xxd -revert a.md",
    "xxd --r a.md",
    "xxd --rev a.md",
    "xxd '-r' a.md",
    'xxd "-r" a.md',
    "xxd a.md out",
    "xxd -ps a.md out",
    "xxd -l 16 a.md out",
    "xxd a.md -p",
    "xxd a.md -r",
    "xxd a.md -",
    "xxd -- a.md out",
    "xxd -l 5 -- a.md out",
    "xxd -- -r out",
    "xxd a.md ''",
    "xxd '' a.md",
    "xxd -cols 8 a.md out",
    "xxd a.md \\\nout",
    "xxd a.md ‐p",
    "xxd ‐r a.md out",
    "xxd *",
    "xxd a.m?",
    "xxd {a,b}.md",
    "xxd -R always a.md out",
    "xxd a.md " + "o" * 50000,
    # an option nobody listed: a file the option reads, an abbreviation, a width
    "hexdump -f fmt a.md",
    "hexdump --format-file=fmt a.md",
    "hexdump --format-f=fmt a.md",
    "od --form=x1 a.md",
    "base64 --dec a.md",
    "base64 -o f a.md",
    "nproc --ign=1",
    "column -c",
    "column -c 80 a.md",
    "column --output-width=80 a.md",
    "fold -20 a.md",
    # strings reads more options and file names from @FILE (binutils); a glob may become one
    "strings @a.md",
    "strings -a @a.md",
    "strings -- @a.md",
    "strings *",
    "strings -T elf64-x86-64 a.md",
    # seq: numbers only, at most 100000 lines (`inf`, hex and a zero or tiny step print without end)
    "seq 1 99999999999",
    "seq 1 100001",
    "seq 0 0.000001 1",
    "seq inf",
    "seq 1 inf",
    "seq 0x10",
    "seq 1 0 5",
    "seq nan",
    "seq ''",
    "seq a.md",
    "seq *",
    "seq 1 2 3 4",
    "seq",
    "seq 1 " + "9" * 5000,
    # getconf: one variable name, or -a alone: no path, no `=`, no -v (it runs another getconf)
    "getconf PATH_MAX /etc",
    "getconf -a /",
    "getconf -v POSIX_V7_LP64_OFF64 LONG_BIT",
    "getconf A=B",
    "getconf ''",
    "getconf",
    "getconf PAGESIZE LONG_BIT",
    "getconf ../x",
    # nproc and arch take no operand
    "nproc a.md",
    "nproc -- a.md",
    "arch a.md",
    "arch -x",
    # secrets and paths outside the project
    "od ~/.ssh/id_rsa",
    "strings /etc/shadow",
    "xxd ~/.aws/credentials",
    "hexdump -C /etc/shadow",
    "paste a.md /etc/shadow",
    "comm a.md ~/.netrc",
    "join a.md /etc/gshadow",
    "nl ~/.ssh/id_rsa",
    "tac ~/.aws/credentials",
    "rev ~/.ssh/id_ed25519",
    "column -t ~/.aws/credentials",
    "fold /etc/shadow",
    "fmt ~/.netrc",
    "expand ~/.ssh/id_rsa",
    "unexpand ~/.ssh/id_rsa",
    "base64 ~/.ssh/id_rsa",
    "xxd $HOME/.ssh/id_rsa",
    "od .env",
    # redirects, substitutions, expansions
    "base64 -d a.md > f",
    "nl a.md > f",
    "xxd a.md >out",
    "strings a.md>f",
    "od -c a.md >> f",
    "xxd $(id)",
    "xxd `id`",
    "nl $(id) a.md",
    "seq 1 $(id)",
    "getconf `id`",
    "paste a.md <(id)",
    "column -t a.md | tee out",
    # hexdump: a glob may become -f FILE (with a file `-f.env`, `hexdump *` prints .env in its format error)
    "hexdump *",
    "hexdump -C *",
    "hexdump -C a.m?",
    "hexdump -C [a]*",
    # seq: the line count is exact (a float takes 1e30 and 1e30+7e13 for one number); at most 20 digits per number
    f"seq {10**40} {10**40 + 10**20}",
    f"seq {10**40} 1 {10**40 + 10**20}",
    "seq 1000000000000000000000000000000 1000000000000000070000000000000",
    "seq 100000000000000000 0.0000000001 100000000000000007",
    "seq 100000000000000000 0.00001 100000000000000007",
    "seq 100000000000000000 1 100000000000000000000",
    "seq 1 " + "1" * 21,
    # seq adds a step below the precision of a large number in floating point: it prints that number again and again
    "seq 100000000000000000 0.0000000001 100000000000000000.000001",
    "seq 99999999999999999990 99999999999999999999",
    # seq -s: a long separator between 100000 numbers floods like a long format
    "seq -s " + "x" * 5000 + " 1 100000",
    "seq --separator=" + "x" * 17 + " 1 3",
    # seq -f: a wide or precise format prints gigabytes for one number
    "seq -f %.999999999f 1",
    "seq -f %999999999g 1 3",
    "seq -f %9999999f 1 1000",
    "seq -f %.100f 1",
    "seq -f%999g 1",
    "seq --format=%.999f 1",
    "seq --format %999g 1",
    "seq -w -f %999g 1",
    "seq -f " + "x" * 5000 + "%g 1 100000",
    "seq -f %g%g 1",
    "seq -f %s 1",
    "seq -f '' 1",
    "seq -f",
    # nl -w and expand/unexpand -t: a huge width turns a two-line file into gigabytes; a glob may become one
    "nl -w 2147483647 a.md",
    "nl -w2147483647 a.md",
    "nl -ba -w999 a.md",
    "nl --number-width=2147483647 a.md",
    "nl --number-width 999 a.md",
    "nl -w '' a.md",
    "nl -w -5 a.md",
    "nl a.md -w",
    "nl *",
    "nl -w 2 a.m?",
    "expand -t 2147483647 a.md",
    "expand -t99999999 a.md",
    "expand -t 4,99999999 a.md",
    "expand --tabs=2147483647 a.md",
    "expand --tabs 999 a.md",
    "expand -t '4 8' a.md",
    "expand -2147483647 a.md",
    "expand -t 4 *",
    "unexpand -t 2147483647 a.md",
    "unexpand --tabs=999 a.md",
]


@pytest.mark.parametrize(
    "command",
    [
        "nl -i 99999999 a.md",
        "nl -i99999999 a.md",
        "nl -i 999 a.md",
        "nl -pi99999999 a.md",
        "nl -ba -i 2147483647 a.md",
        "nl --line-increment=99999999 a.md",
        "nl --line-increment 99999999 a.md",
        "nl -w 2 --line-increment=1000 a.md",
        "nl -i '' a.md",
        "nl -i -5 a.md",
    ],
)
def test_nl_line_increment_that_is_no_short_number_asks(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("a|b\nc|d\n")
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize("command", ["nl -i 5 a.md", "nl -i5 a.md", "nl --line-increment=10 a.md", "nl -w 3 -i 2 a.md"])
def test_nl_short_line_increment_still_allows(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("a|b\nc|d\n")
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action == "allow", (command, dec.action)


@pytest.mark.parametrize("command", ASK)
def test_viewer_spelling_that_writes_or_reaches_further_asks(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("a|b\nc|d\n")
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize(
    "command",
    [
        # brace expansion splits the separator value: `seq -s x -f%.9999999f 1 100000` prints a terabyte
        "seq -s {x,-f%.9999999f} 1 100000",
        "seq --separator={x,-f%.999999f} 1 3",
        "seq -s{x,-f%.99999f} 1 3",
        "seq -w -s {,-f%.999999f} 1 3",
        "seq 1 3 -s {x,-f%.99999f}",
        # a glob may become a file named `-f%.999999999f`
        "seq -s * 1 3",
        "seq -s ? 1 3",
        "seq -s [ab] 1 3",
        "seq -s, -w 1 3 *",
        "seq -f %g* 1 3",
        "seq -f %g{,x} 1 3",
        "seq -f %g? 1 3",
    ],
)
def test_seq_word_the_shell_expands_asks(command: str, tmp_path) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action in ("ask", "deny"), (command, dec.action)


DASHED_OPERAND = [
    "od -c -- {up}out/note.txt",
    "base64 -- {up}out/note.txt",
    "xxd -- {up}out/note.txt",
    "nl -- {up}out/note.txt",
    "cat -- {up}out/note.txt",
    "head -- {up}out/note.txt",
    "cat a.md -- {up}out/note.txt",
    "od -c -- {root}dev/zero",
    "strings -- {root}dev/zero",
    "cat -- {root}home",
    "cat -- {root}{home}/.gitconfig",
    "od -c -- {root}{home}/.config/x",
]


@pytest.mark.parametrize("template", DASHED_OPERAND)
def test_operand_after_dashdash_that_starts_with_a_dash_is_a_path(template: str, tmp_path) -> None:
    """After ``--`` a word that starts with ``-`` is an operand, so it passes the outside-the-roots checks: with a
    folder ``-x`` in the project, ``-x/../../out/note.txt`` is a file outside it."""
    proj = tmp_path / "proj"
    (proj / "-x").mkdir(parents=True)
    (proj / "a.md").write_text("a\n")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "note.txt").write_text("OUTSIDE\n")
    up, home = "-x/../../", str(Path.home()).strip("/")
    command = template.format(up=up, root="-x/" + "../" * (len(proj.parts) + 1), home=home)
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=proj)
    assert dec.action in ("ask", "deny"), (command, dec.action)


def test_dashed_operand_inside_the_project_still_allows(tmp_path) -> None:
    (tmp_path / "-x").mkdir()
    (tmp_path / "a.md").write_text("a\n")
    for command in ("od -c -- -x/../a.md", "cat -- -x/../a.md"):
        dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
        assert dec.action == "allow", (command, dec.message)


#: A word the shell expands may become an option of a viewer: a planted file ``--width=2000000000`` makes ``od *``
#: ask for 2 GB, ``-s`` makes ``tac`` read a separator. So no viewer allows such a word.
VIEWER_GLOBS = [
    "od [-]*",
    "od a*",
    "od -c *",
    "tac [-]* a.md",
    "tac ?",
    "rev *",
    "column [-]* a.md",
    "paste * a.md",
    "comm a.md *",
    "join * a.md",
    "fold *",
    "fmt a.m?",
    "base64 *",
    "nproc *",
    "arch *",
    "getconf *",
    "od {-w2000000000,a.md}",
    "tac a.md [-]*",
]


@pytest.mark.parametrize("command", VIEWER_GLOBS)
def test_viewer_word_the_shell_expands_asks(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("a\n")
    (tmp_path / "--width=2000000000").write_text("a\n")
    for mode in (PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS):
        dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=tmp_path)
        assert dec.action in ("ask", "deny"), (command, mode, dec.action)


#: od and strings size a buffer by their line width and shortest string (``od -w2000000000`` exhausts memory, and so
#: do ``od -S`` and ``strings -n``); od reads ``-S 2G`` and ``0x...`` too.
VIEWER_BUFFERS = [
    "od -w2000000000 a.md",
    "od -cw2000000000 a.md",
    "od --width=2000000000 a.md",
    "od -w9999 a.md",
    "od -S 2000000000 a.md",
    "od -S2000000000 a.md",
    "od -S 2G a.md",
    "od -S 0x7fffffff a.md",
    "od --strings=2000000000 a.md",
    "od -c -S 99999 a.md",
    "strings -n 2000000000 a.md",
    "strings -n2000000000 a.md",
    "strings --bytes=2000000000 a.md",
    "strings -2000000000 a.md",
    "strings -a2000000000 a.md",
    "strings -n 0x7fffffff a.md",
    "strings -12 -34 a.md",
]


@pytest.mark.parametrize("command", VIEWER_BUFFERS)
def test_viewer_buffer_size_that_is_no_short_number_asks(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("a\n")
    for mode in (PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS):
        dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=tmp_path)
        assert dec.action in ("ask", "deny"), (command, mode, dec.action)


@pytest.mark.parametrize(
    "command",
    ["od -w8 a.md", "od -w a.md", "od --width=16 a.md", "od -S 4 a.md", "od -S4 a.md", "strings -n 8 a.md"]
    + ["strings -8 a.md", "strings --bytes=10 a.md", "od -An -tx1 -w16 a.md"],
)
def test_viewer_short_buffer_size_still_allows(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("a\n")
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action == "allow", (command, dec.message)


#: strings' ``--bytes`` takes the next word as its value when it has no ``=``, and strings reads the digits of a cluster
#: and of several ``-NUM`` words as one number: each asks unless it is one short number (``-5n3``, ``-a5``, ``-5 -6``).
STRINGS_SIZES = [
    "strings --bytes 1000000000 a.md",
    "strings --bytes 2000000000 a.md",
    "strings --bytes 0x7fffffff a.md",
    "strings --bytes 9999 a.md",
    "strings -a --bytes 2000000000 a.md",
    "strings --bytes 2G a.md",
    "strings --bytes 1e9 a.md",
    "strings -f --bytes 99999 a.md",
    "strings --bytes",
    "strings --bytes 2000000000 --bytes=4 a.md",
    "strings -5n3 a.md",
    "strings -5a3 a.md",
    "strings -a5 a.md",
    "strings -5 -6 a.md",
    "strings -1 -2 -3 a.md",
    "strings -9a99 a.md",
    "strings -12a a.md",
    "strings -f1 a.md",
    "strings -1f2 a.md",
    "strings -d9 a.md",
    "strings -8 -n 4 -9 a.md",
    "strings -w1o2 a.md",
]


@pytest.mark.parametrize("command", STRINGS_SIZES)
def test_strings_size_that_is_no_single_short_number_asks(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("a\n")
    for mode in (PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS):
        dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=tmp_path)
        assert dec.action in ("ask", "deny"), (command, mode, dec.action)


@pytest.mark.parametrize(
    "command",
    ["strings -n 8 a.md", "strings --bytes=8 a.md", "strings -8 a.md", "strings a.md", "strings -n8 a.md"]
    + ["strings --bytes 8 a.md", "strings -a -8 a.md", "strings -8 -n 4 a.md", "strings -tx -8 a.md"]
    + ["strings -123 a.md"],
)
def test_strings_single_short_size_still_allows(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("a\n")
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action == "allow", (command, dec.message)


#: column's -S/--use-spaces pads with that many spaces (``column -S 2000000000 a.md`` prints gigabytes): it asks, as
#: -c/--output-width does.
COLUMN_PADDING = [
    "column -S 2000000000 a.md",
    "column -S2000000000 a.md",
    "column --use-spaces 2000000000 a.md",
    "column --use-spaces=2000000000 a.md",
    "column -t -S 2000000000 a.md",
    "column -tS 2000000000 a.md",
    "column -x -S 99999 a.md",
    "column -S 4 a.md",
    "column -t -s , -S 2000000000 a.md",
]


@pytest.mark.parametrize("command", COLUMN_PADDING)
def test_column_padding_width_asks(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("a\n")
    for mode in (PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS):
        dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=tmp_path)
        assert dec.action in ("ask", "deny"), (command, mode, dec.action)
