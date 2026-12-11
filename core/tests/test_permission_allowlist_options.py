"""The builtin read-only allowlist runs a command unasked only when every option is one the engine lists as safe
(``_READONLY_OPTS``), spelled exactly. Findings K3NOX-658/659/660: list-file options, 3-letter abbreviations, values
glued to a short option and options missing from the old risky list."""

from __future__ import annotations

import pytest

from k3code.permissions import PermissionMode, decide

MODES = [PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS]

#: The option takes a list file or a path, so it reads or writes names the engine never checks (K3NOX-658).
LIST_FILE_OPTIONS = [
    "sort --files0-from=MARK",
    "sort --files0=MARK",
    "sort --files0-from MARK",
    "sort --files0-from=-",
    "find . -files0-from MARK",
    "file -f MARK",
    "file --files-from MARK",
    "file --files MARK",
    "wc --files0-from=MARK",
    "wc --files0=MARK",
    "du --files0-from=MARK",
    "du --files0=MARK",
    "sha256sum -c MARK",
    "sha256sum --check MARK",
    "sha256sum --chec MARK",
    "sha1sum -c MARK",
    "sha512sum -c MARK",
    "md5sum -c MARK",
]

#: A 3-letter long-option abbreviation or a value glued to a short option (K3NOX-659).
ABBREVIATED_OR_GLUED = [
    "sort --o=MARK names.txt",
    "sort --o MARK names.txt",
    "sort --out=MARK names.txt",
    "tail --f MARK",
    "tail --fol MARK",
    "date --s=10:00",
    "date --se=10:00",
    "date -f/MARK",
    "date -f/etc/hostname",
    "file -m/MARK x",
    "sort -T/MARK",
    "git show -O/MARK",
    "git diff -O/MARK",
    "git ls-files -X/MARK",
    "git grep -Oless foo",
    "git grep --open-files foo",
    "git stash show --out=MARK",
    "pip list --out",
]

#: Options that write a file or run a program, missing from the old risky list (K3NOX-660), and the low ones.
WRITE_OR_RUN_OPTIONS = [
    "jq --run-tests MARK",
    "jq modulemeta",
    "yq -f MARK",
    "yq -f MARK config.yaml",
    "tree -R",
    "tree -R -H .",
    "file -z MARK",
    "file -Z MARK",
    "diff -l MARK MARK",
    "diff --paginate MARK MARK",
    "git describe --dirty",
    "git describe --broken",
    "git grep --open-files-in-pager=sh foo",
    "git cat-file --filters HEAD:MARK",
    "pip show --python=./MARK pip",
]

#: The plain forms keep running without a prompt.
PLAIN = [
    "ls -la",
    "ls --color=auto -1",
    "cat -n MARK",
    "head -n 5 MARK",
    "head -5 MARK",
    "tail -n20 MARK",
    "wc -l MARK",
    "wc -lwc MARK",
    "grep -rn foo .",
    "grep -A3 -e foo MARK",
    "grep --include=*.py -r foo .",
    "rg -n -g *.py foo",
    "find . -name x -type f -maxdepth 2",
    "find . -mtime -3 -size +1k -print",
    "tree -L 2 -a -d",
    "file -b MARK",
    "file --mime-type MARK",
    "stat -c %s MARK",
    "du -sh .",
    "du -h -d 1 .",
    "date +%s",
    "date -Iseconds",
    "date -u",
    "sort -r -n -u -k 2 MARK",
    "sort -t: -k2,2 MARK",
    "uniq -c MARK",
    "cut -d: -f1 MARK",
    "tr -d x",
    "jq -r .name MARK",
    "jq -rc .a MARK",
    "yq -r .a MARK",
    "diff -u MARK MARK",
    "cmp -s MARK MARK",
    "sha256sum MARK",
    "sha256sum -b MARK",
    "realpath -s MARK",
    "readlink -f MARK",
    "git status -sb",
    "git diff --stat --cached",
    "git diff -U5 -- MARK",
    "git log --oneline -5 --author=bob",
    "git log -n 3 --format=%h",
    "git show --stat HEAD",
    "git blame -L1,5 MARK",
    "git ls-files -o --exclude-standard",
    "git describe --tags --abbrev=7",
    "git rev-parse --abbrev-ref HEAD",
    "git remote -v",
    "git stash list",
    "git ls-tree --name-only HEAD",
    "docker ps -a",
]


@pytest.fixture
def project(tmp_path):
    (tmp_path / "MARK").write_text("x\n")
    return tmp_path


def _action(command: str, mode: PermissionMode, cwd) -> str:
    return decide(mode=mode, tool="bash", args={"command": command}, cwd=cwd).action


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", [*LIST_FILE_OPTIONS, *ABBREVIATED_OR_GLUED, *WRITE_OR_RUN_OPTIONS])
def test_unlisted_option_asks(command: str, mode: PermissionMode, project) -> None:
    assert _action(command, mode, project) in ("ask", "deny"), command


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", PLAIN)
def test_plain_form_still_allows(command: str, mode: PermissionMode, project) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=project)
    assert dec.action == "allow", (command, dec.message)


#: Spellings whose parse differs from the program's: git's ``-U`` takes its value only glued (``-U5``), so ``-U -O/F``
#: is ``-U`` and then ``-O/F``; find's ``--`` ends only the leading options (``-H``, ``-L`` ...), and the expression
#: after it runs its primaries (``find -- -files0-from F`` reads the starting points from F).
PARSE_MISMATCH = [
    "git show -U -O/MARK",
    "git diff -U -O/MARK",
    "git log -U -O/MARK",
    "git status -u -X/MARK",
    "find -- -files0-from MARK",
    "find -- . -files0-from MARK",
    "find -- . -L",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", PARSE_MISMATCH)
def test_option_parsed_as_the_program_parses_it(command: str, mode: PermissionMode, project) -> None:
    assert _action(command, mode, project) in ("ask", "deny"), command


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "command", ["git diff -U5 --stat", "git log -U3 -p -1", "git status -uno", "find -- . -name x"]
)
def test_glued_optional_value_and_find_dashdash_still_allow(command: str, mode: PermissionMode, project) -> None:
    assert _action(command, mode, project) == "allow", command


# ── sed and awk (job B2): only a script read in full, with nothing that writes, runs or reads a file ──

#: sed and awk filters that run without a prompt: every option is listed, and the script parses in full.
SED_AWK_PLAIN = [
    "sed -n '1,5p' a.md",
    "sed -n '$p' a.md",
    "sed -n '/foo/p' a.md",
    "sed -n '/| 13[0-4]-GATE/p' a.md",
    "sed 's/a/b/g' a.md",
    "sed -n '2,4{p;q}' a.md",
    "sed -e 's/a/b/' -e 's/c/d/' a.md",
    "sed 's|/usr|/opt|g' a.md",
    "sed -n -e '/x/,/y/p' a.md",
    "grep -n x a.md | sed 's/:.*//' | sort | uniq | tail -5",
    "sed '/^#/d' a.md",
    "sed -E 's/(a|b)+/x/g' a.md",
    "sed 's/a/b/2' a.md",
    "sed 's/a/b/gI' a.md",
    "sed 'y/abc/xyz/' a.md",
    "sed -n '/a/,+2p' a.md",
    "sed -n '0~3p' a.md",
    "sed -n '\\,x,p' a.md",
    "sed '$!d' a.md",
    "sed -n '/x/Ip' a.md",
    "sed -n '/x/!p' a.md",
    "sed 's/[a-z]*/X/' a.md",
    "sed 's/a\\/b/c/' a.md",
    "sed -s -n '$p' a.md a.md",
    "sed -z 's/a/b/' a.md",
    "sed -ne p a.md",
    "sed -nep a.md",
    "sed --quiet -e p a.md",
    "sed --expression=p -n a.md",
    "sed --expression p -n a.md",
    "sed -n p a.md --posix",
    "sed q5 a.md",
    "sed -n '=' a.md",
    "sed '' a.md",
    "sed -n -- p a.md",
    "sed --sandbox -n p a.md",
    "awk '{print $1}' a.md",
    "awk -F'|' '{print $2}' a.md",
    "awk -F '|' '{print $2}' a.md",
    "awk -F, '{s+=$2} END{print s}' a.md",
    "awk 'NR==1' a.md",
    "awk '/foo/ {n++} END {print n}' a.md",
    "awk -v x=1 '{print $1, x}' a.md",
    "awk -vx=1 '{print $1, x}' a.md",
    "awk --assign=x=1 '{print x}' a.md",
    "awk --field-separator=: '{print $1}' a.md",
    "awk -- '{print}' a.md",
    "awk --sandbox '{print}' a.md",
    "gawk '{print NF}' a.md",
    "mawk 'END{print NR}' a.md",
    "awk '{print $1 \"/\" $2}' a.md",
]

#: sed spellings that edit in place, write, run, read a script or another file, or that do not parse in full.
SED_ASK = [
    "sed -i 's/a/b/' a.md",
    "sed -i.bak 's/a/b/' a.md",
    "sed -ni 's/a/b/p' a.md",
    "sed -n -i p a.md",
    "sed -in p a.md",
    "sed -Ei s/a/b/ a.md",
    "sed --in-place s/a/b/ a.md",
    "sed --in-place=.b s/a/b/ a.md",
    "sed --in s/a/b/ a.md",
    "sed --i s/a/b/ a.md",
    "sed --in-pl s/a/b/ a.md",
    "sed p a.md -i",
    "sed 's/a/b/' a.md --in-place",
    "sed -e p a.md -i.bak",
    "sed -- -i a.md",
    "sed -s -n 'w out.txt' a.md",
    "sed 's/a/b/w out.txt' a.md",
    "sed 's/a/b/gw out.txt' a.md",
    "sed 's|a|b|w out.txt' a.md",
    "sed 's/a\\/b/c/w out.txt' a.md",
    "sed 's/[/]/x/w out' a.md",
    "sed 's/[/]/x/' a.md",
    "sed 's/a/b/e' a.md",
    "sed 's/a/b/ge' a.md",
    "sed '1e id' a.md",
    "sed e a.md",
    "sed 'r /etc/passwd' a.md",
    "sed 'R /etc/passwd' a.md",
    "sed 'W x' a.md",
    "sed -f s.sed a.md",
    "sed -nf s.sed a.md",
    "sed --file=s.sed a.md",
    "sed --fi=s.sed a.md",
    "sed -e p -e 'w x' a.md",
    "sed --expression 'w x' a.md",
    "sed 'a foo' a.md",
    "sed 'i foo' a.md",
    "sed 'c foo' a.md",
    "sed F a.md",
    "sed z a.md",
    "sed v a.md",
    "sed --debug p a.md",
    "sed -l 5 p a.md",
    "sed --line-length=5 p a.md",
    "sed -n p ~/.ssh/id_rsa",
    "sed p /etc/shadow",
    "sed -e p /etc/shadow",
    "sed /etc/p /etc/shadow",
    "sed -n p $(cat x)",
    'sed -n "$X" a.md',
    "sed -n 'p;w x' a.md",
    "sed -n '{p' a.md",
    "sed -n 'p}' a.md",
    "sed 'y/abc/xy/' a.md",
    "sed 's/a/b/ｗ x' a.md",
    "sed 's/a/b' a.md",
    "sed -n 'p # w x' a.md",
    "sed 'p\nw x' a.md",
    "sed 's/a/b/\\\nw x' a.md",
    "sed $'p\\nw x' a.md",
    "sed -e '' -i a.md",
    "sed '' -i a.md",
    "sed -e",
    "sed 's/" + "a" * 5000 + "/b/w x' a.md",
]

#: awk spellings that write, run, read the environment or a file, load code, or that are not one literal program.
AWK_ASK = [
    "awk 'BEGIN{system(\"id\")}'",
    "awk '{ system (\"id\") }'",
    "awk '{print > \"x\"}' a.md",
    "awk '{print>\"x\"}' a.md",
    "awk '{print >> \"x\"}' a.md",
    'awk \'{printf "%s", $0 > "x"}\' a.md',
    "awk '{print | \"sh\"}' a.md",
    "awk '{print |& \"sh\"}' a.md",
    "awk '{\"id\" | getline x; print x}'",
    "awk 'BEGIN{while((\"ls\" | getline l)>0) print l}'",
    "awk 'BEGIN { getline l < \"/etc/shadow\"; print l }'",
    "awk 'BEGIN{print ENVIRON[\"HOME\"]}'",
    "awk 'BEGIN{print PROCINFO[\"pid\"]}'",
    "awk 'BEGIN{ARGV[1]=\"/etc/shadow\"; ARGC=2} {print}'",
    "awk 'BEGIN{print SYMTAB[\"x\"]}'",
    "awk 'BEGIN{close(\"x\")}'",
    "awk 'BEGIN{fflush()}'",
    "awk '@load \"x\"'",
    "awk '@include \"x\"'",
    "awk 'BEGIN{@f()}'",
    'awk \'/"/ {print > "x"}\' a.md',
    'awk \'/x/ {n++} # "\n{print > "y"}\' a.md',
    "awk 'BEGIN{ѕystem(\"id\")}'",
    "awk -f p.awk a.md",
    "awk --file=p.awk a.md",
    "awk -v x=1 -f p.awk a.md",
    "awk -F, -f p.awk a.md",
    "gawk -i inplace '{print}' a.md",
    "gawk --include=inplace '{print}' a.md",
    "awk -e '{print}' a.md",
    "awk --source '{print}' a.md",
    "awk -l ordchr '{print}'",
    "awk --load=ordchr '{print}'",
    "awk -E p.awk a.md",
    "awk -o '{print}' a.md",
    "awk -p '{print}' a.md",
    "awk -d '{print}' a.md",
    "awk -D '{print}' a.md",
    "awk -M '{print}' a.md",
    "awk -N '{print}' a.md",
    "awk -n '{print}' a.md",
    "awk -P '{print}' a.md",
    "awk -s '{print}' a.md",
    "awk -t '{print}' a.md",
    "awk -V",
    "awk --version",
    "awk --field=: '{print}' a.md",
    "mawk -W exec p.awk a.md",
    "awk -W interactive '{print}' a.md",
    "awk '{print}' -f p.awk",
    "awk '{print}' a.md -v",
    "awk -- -f p.awk",
    "awk '{print $1}' ~/.ssh/id_rsa",
    "awk '{print}' /etc/shadow",
    "awk /etc/shadow /etc/shadow",
    'awk "{print $1}"',
    "awk '{print $1}' $(cat x)",
    "awk -v 'x=1' \"$P\" a.md",
    "awk",
    "awk -F",
    "awk '{print' a.md",
    "awk '{print \"a\\",
]


@pytest.fixture
def notes(tmp_path):
    (tmp_path / "a.md").write_text("x\n")
    return tmp_path


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", SED_AWK_PLAIN)
def test_sed_awk_filter_allows(command: str, mode: PermissionMode, notes) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=notes)
    assert dec.action == "allow", (command, dec.message)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", [*SED_ASK, *AWK_ASK])
def test_sed_awk_write_run_or_unparsed_asks(command: str, mode: PermissionMode, notes) -> None:
    assert _action(command, mode, notes) in ("ask", "deny"), command


def test_sed_awk_script_is_no_path(notes) -> None:
    """A sed script or awk program that names no file (``/| 13[0-4]-GATE/p``, ``/usr``) is no path to check; a real
    file operand still is, even spelled as the script is (``awk /etc/shadow /etc/shadow``)."""
    for command in ("sed -n '/| 13[0-4]-GATE/p' a.md", "awk -F'|' '{print $2}' a.md", "sed -n '/etc/p' a.md"):
        dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=notes)
        assert dec.action == "allow" and not dec.needs_human, (command, dec.message)
    for command in ("awk /etc/shadow /etc/shadow", "sed /etc/p /etc/shadow", "sed -e /x/p ~/.ssh/id_rsa"):
        dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=notes)
        assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize(
    "argv",
    [
        ["awk", 'BEGIN{print "a>b|c;d"}'],
        ["awk", '{print "system getline ENVIRON @x"}'],
        ["sed", "-n", "s/a/w/p"],  # w is the replacement here, not a flag
        ["sed", "s/w/e/g"],
        ["sed", "-e", "1{", "-e", "p}"],  # -e fragments are joined with newlines, as sed joins them
    ],
)
def test_sed_awk_literal_text_is_not_code(argv: list[str]) -> None:
    from k3code.permissions.engine import _readonly_argv_ok

    assert _readonly_argv_ok(argv), argv


#: The shell turns an unquoted glob into file names after the script was read here, and sed and awk read a name that
#: starts with ``-`` as an option (GNU sed takes options after operands) and awk's first word as its program: a file
#: named ``-i``, ``--expression=1e id`` or ``BEGIN{system("id")}`` would edit, run a command or run code. A
#: ``$'...'``/``$"..."`` word is decoded by the shell after the script was read (``\x2f`` is a ``/``).
SED_AWK_SHELL_REWRITES = [
    "sed 's/a/b/' *",
    "sed -n 1p *.md",
    "sed -n p ?.md",
    "sed -n p [a-z].md",
    "sed -n p a.[m]d",
    "sed -n p a*",
    "sed -n p a.md *",
    "sed -n p '' *",
    "sed -n p 'a'*",
    'sed -n p "a"*.md',
    "sed -- p *",
    "sed -n -- p *.md",
    "sed -e p -- *.md",
    "sed *",
    "sed -n p\t*",
    "sed -n p a.md\n*",
    "sed -n p a.md \\\n *",
    "awk *",
    "awk -F: * a.md",
    "awk 'FNR==1' *.md",
    "awk '{print}' ?.md",
    'awk "{print}" *',
    "awk -- '{print}' *",
    "gawk 'NR==1' [a]*",
    "mawk 'NR==1' *",
    "sed $'s/a/\\x2f;w CANARY\\n#/' a.md",
    "sed $'p' a.md",
    "sed -n$'p' a.md",
    "sed -e $'p\\x3bw x' a.md",
    'sed $"p" a.md',
    "sed -n p $'a.md'",
    "awk $'{print}' a.md",
    "awk $'BEGIN{\\x73ystem(\"id\")}'",
    'awk $"{print}" a.md',
]

#: sed and awk scripts that may never end: a backward branch, ``D`` (it restarts the cycle without reading a line, so
#: ``G;D`` spins), and awk loops and functions (recursion).
SED_AWK_ENDLESS = [
    "sed ':a;N;$!ba;s/x/ /g' a.md",
    "sed ':a;ba' a.md",
    "sed -n ':a;p;ba' a.md",
    "sed ':a;s/x/x/;ta' a.md",
    "sed ':a;s/x/x/;Ta' a.md",
    "sed ':a\nb a' a.md",
    "sed -e :a -e 'b a' a.md",
    "sed -e :a -e 'p;b  a' a.md",
    "sed '/x/{:a;ba}' a.md",
    "sed 'G;D' a.md",
    "sed '$!N;P;D' a.md",
    "sed -n 'D' a.md",
    "sed ':b;bb' a.md",
    "awk 'BEGIN{while(1);}'",
    "awk 'BEGIN { while (1) {} }'",
    "awk 'BEGIN{for(;;);}'",
    "awk '{for(i=1;i<=NF;i++) s+=$i} END{print s}' a.md",
    "awk 'BEGIN{do x++; while(1)}'",
    "awk 'function f(){f()} BEGIN{f()}'",
    "awk 'func f(){f()} BEGIN{f()}'",
    "gawk 'BEGIN{while(1);}'",
    "mawk 'BEGIN{for(;;);}'",
]

#: Still allowed: globs, ``$'`` and loop words inside quotes are text, and a forward branch only skips commands.
SED_AWK_QUOTED_OR_FORWARD = [
    "sed -n '/[0-9]*/p' a.md",
    'sed -n "/a?b*/p" a.md',
    "sed -n 's/x$//p' a.md",
    "awk '/^[a-z]+$/' a.md",
    "awk '{print \"for while do *\"}' a.md",
    "awk '{print $1 \"*\"}' a.md",
    "sed '/x/b end;s/a/b/;:end' a.md",
    "sed 's/a/b/;t;s/c/d/' a.md",
    "sed -n '/x/b;p' a.md",
    "sed -e 's/a/b/;t done' -e 's/c/d/' -e ':done' a.md",
    "awk '{n++} END{print n}' a.md",
    "awk '{ford++} END{print ford}' a.md",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", [*SED_AWK_SHELL_REWRITES, *SED_AWK_ENDLESS])
def test_sed_awk_glob_decoded_or_endless_asks(command: str, mode: PermissionMode, notes) -> None:
    assert _action(command, mode, notes) in ("ask", "deny"), command


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", SED_AWK_QUOTED_OR_FORWARD)
def test_sed_awk_quoted_text_and_forward_branch_allow(command: str, mode: PermissionMode, notes) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=notes)
    assert dec.action == "allow", (command, dec.message)


@pytest.mark.parametrize(
    ("names", "command"),
    [
        (["--expression=1e echo PWNED", "-i"], "sed 's/a/b/' *"),
        (["--expression=1e id"], "sed -n 1p *.md"),
        (['BEGIN{system("id")}'], "awk *"),
        (['BEGIN{system("id")}'], "awk -F: * a.md"),
    ],
)
def test_sed_awk_glob_over_planted_file_names_asks(names: list[str], command: str, notes) -> None:
    """A cloned project can name its files so that the shell's glob gives sed an option or awk its program."""
    for name in names:
        (notes / name).write_text("x\n")
    for mode in MODES:
        dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=notes)
        assert dec.action in ("ask", "deny"), (command, mode, dec.action)


@pytest.mark.parametrize(
    "command",
    [
        "awk /etc/sha* a.md",
        "gawk /root/* a.md",
        "awk /etc/[s]hadow a.md",
        "mawk /etc/shado? a.md",
        "sed /etc/sha* a.md",
    ],
)
def test_sed_awk_glob_in_the_script_slot_is_still_a_path(command: str, notes) -> None:
    """The shell expands a glob where the script goes into file names before awk sees it, so the word is checked as
    a path: a person answers it, in auto mode too."""
    dec = decide(mode=PermissionMode.AUTO, tool="bash", args={"command": command}, cwd=notes)
    assert dec.action == "deny" or (dec.action == "ask" and dec.needs_human), (command, dec.action, dec.needs_human)


#: The shell rewrites an unquoted word that starts with ``~`` (and a ``~`` after the ``=`` or a ``:`` of a word that
#: looks like an assignment) to a path after the script was read here: ``awk ~+`` runs the program the current
#: directory's path spells, ``~root`` another user's home.
SED_AWK_TILDE = [
    "awk ~+",
    "awk ~-",
    "awk ~root",
    "cd sub && awk ~+",
    "gawk ~+ a.md",
    "mawk ~-/x a.md",
    "awk -F, ~+ a.md",
    "awk -- ~+",
    "awk x=~",
    "awk x=a:~ a.md",
    "awk '{print}' a.md; awk ~",
    "sed ~+ a.md",
    "sed -e ~- a.md",
    "sed -n ~root a.md",
    "sed x=~/p a.md",
    "sed -n -- ~+ a.md",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", SED_AWK_TILDE)
def test_sed_awk_script_word_the_shell_rewrites_to_a_path_asks(command: str, mode: PermissionMode, notes) -> None:
    (notes / "sub").mkdir(exist_ok=True)
    assert _action(command, mode, notes) in ("ask", "deny"), command


@pytest.mark.parametrize("command", ["awk '~x' a.md", "sed -n '/~/p' a.md", "awk '$1 ~ /x/' a.md", "sed s/a/~/ a.md"])
def test_sed_awk_quoted_or_inner_tilde_still_allows(command: str, notes) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=notes)
    assert dec.action == "allow", (command, dec.message)


#: sed scripts that grow the pattern or hold space without bound: each ``&`` or ``\N`` copies the match, a ``g``
#: replacement goes in at every match, and the hold space carries over to the next line, so ``G;H`` doubles it on
#: every line (2**lines). Each asks.
SED_GROWTH = [
    "sed '" + "s/.*/&&&&&&&&&&/;" * 10 + "' a.md",
    "sed '" + "x;G;h;" * 30 + "' a.md",
    "sed '" + "H;g;" * 30 + "' a.md",
    "sed 'G;H' a.md",
    "sed 'g;G;h' a.md",
    "sed 'G;G;h' a.md",
    "sed 'H;g;H' a.md",
    "sed 'x;s/.*/&&/;x' a.md",
    "sed '/x/{G;H}' a.md",
    "sed -n 'h;G;G;G;x;p' a.md",
    "sed 's/.*/&&&&&/;s/.*/&&&&&/' a.md",
    "sed -e 's/.*/&&&&/' -e 's/.*/&&&&/' -e 's/.*/&&/' a.md",
    "sed 's/\\(.*\\)/\\1\\1\\1\\1\\1/;s/.*/&&&&/' a.md",
    "sed 's/x*/aaaaaaaaaaaaaaaa/g' a.md",
    "sed 's/./aaaaa/g;s/./aaaaa/g' a.md",
    "sed 's/a\\?/aaaaaaaaaaaaaaaaa/g' a.md",
    "sed '$!N;$!N;s/.*/&&&&&&/' a.md",
    "sed '1!G;h;s/.*/&&/;h' a.md",
]

#: Bounded growth still allows: a line copied a few times, ``g`` replacements of a non-empty match by short text,
#: lines joined with ``N``, and the hold space used once per line (``1!G;h;$!d`` prints the lines in reverse).
SED_GROWTH_BOUNDED = [
    "sed 's/\\(x\\)/[\\1]/' a.md",
    "sed '$!N' a.md",
    "sed 'N;N;s/\\n/ /g' a.md",
    "sed G a.md",
    "sed '1!G;h;$!d' a.md",
    "sed -n 'H;${x;s/\\n/,/g;p}' a.md",
    "sed -n 'h;n;G;p' a.md",
    "sed x a.md",
    "sed 's/.*/&&&&&&&&&&/' a.md",
    "sed 's/.*/&&/;s/x/yy/g' a.md",
    "sed -e 's/a/b/g' -e 's/c/d/g' -e 's/e/f/g' -e 's/g/h/g' -e 's/i/j/g' -e 's/k/l/g' a.md",
    "sed 's/\\t/    /g' a.md",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", SED_GROWTH)
def test_sed_script_that_grows_without_bound_asks(command: str, mode: PermissionMode, notes) -> None:
    assert _action(command, mode, notes) in ("ask", "deny"), command


@pytest.mark.parametrize("command", SED_GROWTH_BOUNDED)
def test_sed_script_with_bounded_growth_still_allows(command: str, notes) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=notes)
    assert dec.action == "allow", (command, dec.message)


#: awk programs that pad, add fields or format without bound: a printf width or precision of more than 3 digits or a
#: ``*`` (``%2000000000d``), a format that is no plain string literal (built at runtime, from input or ``-v``, or with
#: an octal or hex escape awk decodes to ``%``), ``OFMT``/``CONVFMT`` (the format of every printed number), and an
#: assignment to ``NF`` or to a field whose index is no literal of at most 3 digits (``$1000000000 = 1`` makes a
#: billion fields). Each asks.
AWK_UNBOUNDED = [
    "awk 'BEGIN{printf \"%2000000000d\", 1}'",
    "awk 'BEGIN{ NF=2000000000; print }'",
    "awk '{ $1000000000 = 1; print }' a.md",
    'awk \'BEGIN{ x = sprintf("%*s", 2000000000, "") }\'',
    "awk 'BEGIN{printf \"%.2000000000f\", 1}'",
    "awk 'BEGIN{printf(\"%0100000d\", 1)}'",
    "awk 'BEGIN{printf \"%+*d\", 2000000000, 1}'",
    "awk 'BEGIN{printf \"%1$*2$d\", 1, 2000000000}'",
    "awk 'BEGIN{printf \"%5d %9999d\", 1, 2}'",
    'awk \'BEGIN{printf "%" "2000000000d", 1}\'',
    'awk \'BEGIN{printf "%" 2000000000 "d", 1}\'',
    "awk -v f=%2000000000d 'BEGIN{printf f, 1}'",
    "awk '{printf $0}' a.md",
    "awk 'BEGIN{printf \"\\0452000000000d\", 1}'",
    "awk 'BEGIN{printf \"\\x252000000000d\", 1}'",
    "awk 'BEGIN{OFMT=\"%.999999999f\"; print 1.5}'",
    'awk \'BEGIN{CONVFMT="%.999999999f"; x = 1.5 ""}\'',
    "awk -v OFMT=%.99999999f 'BEGIN{print 1.5}'",
    "awk -v NF=2000000000 'BEGIN{print}'",
    "awk --assign=NF=2000000000 'BEGIN{print}'",
    "awk '{print}' NF=2000000000 a.md",
    "awk '{print}' OFMT=%.99999999f a.md",
    "awk 'BEGIN{NF+=2000000000; print}'",
    "awk '{NF++; print}' a.md",
    "awk '{++NF; print}' a.md",
    "awk '{NF = $1; print}' a.md",
    "awk '{ $1e9 = 1; print }' a.md",
    "awk '{ $ 1000000000 = 1; print }' a.md",
    "awk '{ $(1e9) = 1; print }' a.md",
    "awk '{ $0x3B9ACA00 = 1; print }' a.md",
    "awk '{ $(NF+1000000000) = 1; print }' a.md",
    "awk '{ $i = 1; print }' a.md",
    "awk '{ $NF++; print }' a.md",
    "awk '{ ++$(1e9); print }' a.md",
    "awk '{ $(1e9) += 1; print }' a.md",
    "awk '{ $a[1] = 1 }' a.md",
    "awk '{ x = $1000000000 }' a.md",
    'awk \'{ sub("a", "b", $(1e9)) }\' a.md',
    'awk \'{ gsub("a", "b", NF) }\' a.md',
    "awk '{ $( /\\)/ * 1e9 + /\\(/ ) = 1 }' a.md",
    "gawk 'BEGIN{printf \"%2000000000d\", 1}'",
    "awk '{ $.1e10 = 1 }' a.md",
    "awk '{ $\"1000000000\" = 1 }' a.md",
    "awk '{ $ \"1e9\" = 1 }' a.md",
    "awk '{ $($1) = 1 }' a.md",
    "awk '{ $-1 = 1 }' a.md",
    "mawk '{ $1000000000 = 1 }' a.md",
]

#: Ordinary programs still allow: small fields and widths, reading ``$NF`` or ``NF``, a sum over a field.
AWK_BOUNDED = [
    "awk '{$2=\"\"; print}' a.md",
    "awk '{printf \"%-20s %5d\\n\", $1, $2}' a.md",
    "awk '{print $NF}' a.md",
    "awk '{print $NF, NF}' a.md",
    "awk 'NF==1' a.md",
    "awk 'NF' a.md",
    "awk '{s += $NF} END{print s}' a.md",
    "awk '{printf(\"%d\\n\", NF)}' a.md",
    "awk '{x = sprintf(\"%05.2f\", $1); print x}' a.md",
    "awk '{$3 = $1 + $2; print}' a.md",
    'awk \'{ sub("a", "b"); print }\' a.md',
    "awk '{printf \"%s\\n\", $0}' a.md",
    "awk 'BEGIN{printf \"%%1000\\n\"}'",
    "awk '{ $999 = 1; print }' a.md",
    "awk '/x$/' a.md",
    "awk '$1 ~ /a$/ {n++} END{print n}' a.md",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", AWK_UNBOUNDED)
def test_awk_program_that_pads_or_adds_fields_without_bound_asks(command: str, mode: PermissionMode, notes) -> None:
    assert _action(command, mode, notes) in ("ask", "deny"), command


@pytest.mark.parametrize("command", AWK_BOUNDED)
def test_awk_program_with_bounded_fields_and_widths_still_allows(command: str, notes) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=notes)
    assert dec.action == "allow", (command, dec.message)


#: A printf format literal followed by more than ``,`` or its ``)``: awk joins what follows to the format, so it may
#: grow a directive (``printf ("%5d") "%2000000000d"`` prints with ``%5d%2000000000d``), from the input too (``$1``).
AWK_FORMAT_TAIL = [
    'awk \'{printf ("%5d") "%2000000000d"}\' a.md',
    'awk \'{printf("%5d") ("%2000000000d")}\' a.md',
    'awk \'{printf ("%5d")("%2000000000d")}\' a.md',
    'awk \'{printf ("%5d") x "%2000000000d"}\' a.md',
    'awk \'{printf ("%5d", 1) "%2000000000d"}\' a.md',
    "awk '{printf (\"%5d\") $1}' a.md",
    'awk \'{printf("%") "2000000000d", 1}\' a.md',
    'awk \'{printf ("%") 2000000000 "d", 1}\' a.md',
    'awk \'BEGIN{printf ( "%" ) "2000000000d", 1}\'',
    'awk \'{printf("%5d") ("%2000000000d"); print}\' a.md',
    "awk '{printf (\"%5d\") substr($0, 1)}' a.md",
    "awk '{printf (\"%\") $1, 2}' a.md",
    'awk \'{printf "%5d" "%2000000000d"}\' a.md',
    'gawk \'{printf("%") "2000000000d", 1}\' a.md',
]

#: A field index after blanks is still the field's (``$int (1e9)`` calls int, ``$a [1]`` reads ``a[1]``).
AWK_SPACED_FIELD = [
    "awk '{ $int (1e9) = 1 }' a.md",
    "awk '{ $int (1e9)++ }' a.md",
    "awk '{ $int  (2000000000) += 1 }' a.md",
    "awk '{ $int\t(1e9) = 1 }' a.md",
    "awk '{ $sqrt (1e18) = 1 }' a.md",
    "awk '{ $int (NR * 1e9) = 1 }' a.md",
    "awk '{ $int (1e9) -= 1 }' a.md",
    "awk '{ $int (1e9) ^= 1 }' a.md",
    "awk '{ $toupper (x) = 1 }' a.md",
    "awk '{ $log (x) = 1 }' a.md",
    "awk '{ $int (x) --; print }' a.md",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", [*AWK_FORMAT_TAIL, *AWK_SPACED_FIELD])
def test_awk_format_tail_or_spaced_field_index_asks(command: str, mode: PermissionMode, notes) -> None:
    assert _action(command, mode, notes) in ("ask", "deny"), command


@pytest.mark.parametrize(
    "program",
    [
        "/x/ {NF \\\n= 2000000000}",
        "/x/ {NF\\\n++}",
        "/x/ {NF \\\n+= 1e9}",
        "/x/ {$1\\\n000000000 = 1}",
        "/x/ {$i\\\n++}",
        "/x/ {i = 1e9; $i \\\n= 1}",
        "/x/ {+\\\n+NF}",
        "/x/ {-\\\n-NF}",
        "{n = 4/2} {NF \\\n= 2000000000}",
        "/x/ {$(1e9)\\\n= 1}",
        "/x/ {NF \\\r\n= 5}",
        "/x/ {$1\\\n0000 = 1}",
        "{ $a [1] = 2000000000 }",
        "{ $a\t[1]++ }",
        "{ $a [i] [j] = 1 }",
    ],
)
def test_awk_line_continuation_or_spaced_subscript_is_refused(program: str) -> None:
    """A backslash before a line break, after a ``/`` too, continues the line and hides an ``=`` or ``++`` from the
    checks; a blank before a subscript keeps it the field's. The shell layer asks on a line break today, and a decoy
    check on ``$a [1]``, so this checks the awk program itself."""
    from k3code.permissions.engine import _readonly_argv_ok

    assert not _readonly_argv_ok(["awk", program, "a.md"]), program


#: Ordinary printf, sprintf and field reads still allow: an argument string is no format, and the text that follows
#: ``sprintf(...)`` joins its result.
AWK_FORMAT_PLAIN = [
    "awk '{printf(\"%d\\n\", $1)}' a.md",
    "awk '{printf (\"%s %s\\n\", $1, $2); print}' a.md",
    'awk \'{printf "%d", "%2000000000d"}\' a.md',
    'awk \'{x = sprintf("%5d", $1) " items"; print x}\' a.md',
    "awk 'NR==1 {printf(\"%s\\n\", $0)}' a.md",
    "awk '{if ($1) printf(\"%s\\n\", $1); else print}' a.md",
    "awk '{print $NF-1}' a.md",
    "awk '{print $a [1]}' a.md",
    "awk '/a\\.b/ {print $1}' a.md",
]


@pytest.mark.parametrize("command", AWK_FORMAT_PLAIN)
def test_awk_plain_printf_and_field_reads_still_allow(command: str, notes) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=notes)
    assert dec.action == "allow", (command, dec.message)


#: A sed script with a non-ASCII character asks: in a GBK-like locale (zh_CN.gbk, gb18030) GNU sed reads a byte pair
#: that ends in 0x5C (a backslash) as one character, so the ``s`` command ends elsewhere than read here and its flags
#: become ``e`` (run the pattern space as a command).
SED_NON_ASCII = [
    "echo '井\\' | sed 's/井\\/echo PWNED-$(whoami)/e;s|x|/;\\|x|p'",
    "sed 's/井\\/echo PWNED/e;s|x|/;\\|x|p' a.md",
    "sed 's/ü/u/g' a.md",
    "sed -n '/é/p' a.md",
    "sed -e 's/a/b/' -e 's/€/E/' a.md",
    "sed --expression='y/ä/a/' a.md",
    "sed 's/a/b/;s/ / /' a.md",
    "sed -n '1p;/日本/p' a.md",
    "sed 'y/abc/xÿz/' a.md",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", SED_NON_ASCII)
def test_sed_script_with_a_non_ascii_character_asks(command: str, mode: PermissionMode, notes) -> None:
    assert _action(command, mode, notes) in ("ask", "deny"), command


@pytest.mark.parametrize("command", ["sed 's/a/b/g' a.md", "sed -n '/x/p' a.md", "sed 's/\\\\/x/' a.md"])
def test_sed_ascii_script_still_allows(command: str, notes) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=notes)
    assert dec.action == "allow", (command, dec.message)


#: An unquoted brace word the shell expands (a ``,`` or ``..`` in it) makes other words after the script was read
#: here: ``{~+,x}`` becomes ``~+`` (a path) and ``x``, ``{a,b}.md`` two operands. A sed or awk call with one asks.
SED_AWK_BRACE_WORDS = [
    "awk {~+,x} a.md",
    "sed p {~,x}",
    "awk '{print}' {a,b}.md",
    "gawk {~-,1} a.md",
    "sed {x,~+} a.md",
    "sed -n p {a..c}.md",
    "awk 1 {'a',b}.md",
    "sed -n p a{.md,~}",
    "awk {print\\$1,\\$2} a.md",
    "mawk 'NR==1' {a,b}",
]


@pytest.mark.parametrize("command", SED_AWK_BRACE_WORDS)
def test_sed_awk_brace_word_the_shell_expands_asks(command: str, notes) -> None:
    """Checked on the argv check itself: decide() asks for these today only because the expanded word is no path it
    can place, which an auto-mode session allows."""
    from k3code.permissions import hardline
    from k3code.permissions.engine import _readonly_argv_ok

    assert not _readonly_argv_ok(hardline.tokens(command), command), command
    for mode in MODES:
        assert _action(command, mode, notes) in ("ask", "deny"), (command, mode)


@pytest.mark.parametrize(
    "command",
    ["awk '{print}' a.md", "awk {print} a.md", "sed -n '/{a,b}/p' a.md", "awk '{print $1 \",\" $2}' a.md"]
    + ['sed -n "s/{x,y}/z/p" a.md', "sed -n 1,3p a.md", "awk -F, '{print $2}' a.md"],
)
def test_sed_awk_quoted_or_plain_brace_still_allows(command: str, notes) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=notes)
    assert dec.action == "allow", (command, dec.message)
