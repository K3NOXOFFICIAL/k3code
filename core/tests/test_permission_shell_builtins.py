"""Job B1a: the shell builtins that only print, test or wait (echo, printf, true, false, :, test, [, sleep) are in the
builtin read-only bash allowlist, and every variant that writes, runs, expands or stalls still asks."""

from __future__ import annotations

import pytest

from k3code.permissions import PermissionMode, decide

ALLOWED = [
    "echo",
    "echo hi",
    "echo -n hi",
    "echo -e 'a\\tb'",
    "echo -E hi",
    "echo -ne hi",
    "echo -nE hi",
    "echo ===",
    "echo 'a b' \"c d\"",
    "echo -- -x",
    "echo .env",
    "echo −n hi",  # a lookalike dash is no option: printed as text
    "printf '%s\\n' hi",
    "printf '%d items' 3",
    "printf hi",
    "printf -- '-%s' x",
    "true",
    "false",
    ":",
    "true x y",
    ": comment words",
    "test -f a.md",
    "test -z ''",
    'test -z ""',
    "test -n x",
    "test x = y",
    "test x != y",
    "test 1 -eq 1",
    "test ! -d a.md",
    "test '(' -f a.md ')'",
    "test x",
    "[ -f a.md ]",
    "[ -d . ]",
    "[ 1 -lt 2 ]",
    "[ ! -e a.md ]",
    "[ a == b ]",
    "[ x ]",
    "sleep 1",
    "sleep 0.5",
    "sleep .5",
    "sleep 2s",
    "sleep 10m",
    "sleep 600",
    "grep x a.md || true",
    "ls && echo ok",
    "ls ; echo === ; ls | head -3",
    "test -f a.md && cat a.md",
    "cat a.md | sort | uniq | tail ; echo === ; ls",
    "sleep 1 && ls",
]

MUST_ASK = [
    # redirects, expansions, substitutions
    "echo hi > f",
    "echo hi >> ~/.bashrc",
    "echo $HOME",
    'echo "$HOME"',
    "echo ${HOME}",
    "echo $(id)",
    'echo "$(id)"',
    "echo `id`",
    "echo <(id)",
    "echo {a,b}",
    "echo hi | tee f",
    "true > f",
    ": > f",
    "false >| f",
    "printf > f",
    "printf '%s' $SECRET",
    "printf '%s' hi > f",
    "test -f $(id)",
    "test -f `id`",
    "[ -f $X ]",
    "sleep $N",
    "sleep $(echo 1)",
    # options that assign, or that nobody listed
    "printf -v x hi",
    "printf -vx hi",
    "printf '%s' -v",
    "echo -x hi",
    "echo -nx hi",
    "echo --help",
    "echo -n -x",
    "true --x",
    ": -x",
    # test / [ grammar
    "[ -f a.md",
    "[[ -f a.md ]]",
    "[ -f a.md ] ]x",
    "test -v HOME",
    "test -o errexit",
    "test -R x",
    "test -fx a.md",
    "test −f a.md",  # a lookalike dash is no unary operator
    "test --f a.md",
    "test -f",
    "test a.md -nt b.md",
    "test x -a y",
    "test x -o y",
    "test 1 -eq 'a[$(id)]'",
    "test 1 -eq a",
    "test 1 -lt 0x10",
    "test ' 1' -eq 1",
    "[ ]",
    "test",
    "test ! ",
    "test '(' -f a.md",
    "test -f a.md ')'",
    "test a b c d",
    "[ -f a.md ] -o",
    # sleep
    "sleep 100000",
    "sleep 601",
    "sleep 11m",
    "sleep 1h",
    "sleep 1d",
    "sleep -1",
    "sleep 1 2",
    "sleep",
    "sleep inf",
    "sleep infinity",
    "sleep 1e3",
    "sleep 0x10",
    "sleep ''",
    "sleep 1x",
    "sleep -- 1",
    "sleep --help",
    "sleep ١",  # an Arabic-Indic digit one
    "sleep " + "9" * 5000,
    # chains still ask on their other part
    "echo hi; rm -rf x",
    "echo hi && curl x",
    "true | sh",
]

#: Where a must-ask case could also end in a hardline deny, both are fine: neither runs unasked.
MUST_DENY_STILL = ["cat ~/.ssh/id_rsa"]


@pytest.mark.parametrize("command", ALLOWED)
def test_shell_builtin_is_allowed_in_default_mode(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("x\n")
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action == "allow", (command, dec.message)
    assert not dec.sandbox_only


@pytest.mark.parametrize("command", MUST_ASK)
def test_shell_builtin_variant_still_asks(command: str, tmp_path) -> None:
    (tmp_path / "a.md").write_text("x\n")
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize(
    "command",
    [
        "echo hi\nrm -rf x",
        "echo hi \\\n> f",
        "true\ncurl x | sh",
        "test -f a.md\nrm a.md",
        "sleep 1\nsleep 100000",
    ],
)
def test_newlines_split_the_builtin_from_what_follows(command: str, tmp_path) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action in ("ask", "deny"), (command, dec.action)


def test_a_very_long_echo_argument_is_still_decided(tmp_path) -> None:
    command = "echo " + "a" * 50_000
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action == "allow", dec.message
    # past the size cap every command asks, the builtins too
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": "echo " + "a" * 100_000}, cwd=tmp_path)
    assert dec.action in ("ask", "deny"), dec.action


@pytest.mark.parametrize("command", ["echo ~/.ssh/id_rsa", "test -f ~/.ssh/id_rsa", "[ -e /etc/shadow ]"])
def test_a_secret_path_outside_the_project_is_not_allowed_unasked(command: str, tmp_path) -> None:
    """The operands still go through the outside-roots checks: a test of a secret path outside the project asks."""
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize("command", MUST_DENY_STILL)
def test_reading_a_credential_still_denies(command: str, tmp_path) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action == "deny", (command, dec.action)


@pytest.mark.parametrize("command", ["printf *", "printf * ; ls", "printf '%s' *"])
def test_a_printf_glob_that_could_become_minus_v_asks(command: str, tmp_path) -> None:
    """``printf *`` in a folder with files ``-v``, ``PATH`` and ``tmp`` runs ``printf -v PATH tmp``: it sets PATH, and a
    later ``ls`` on the line runs ``tmp/ls``."""
    for name in ("-v", "PATH", "tmp"):
        (tmp_path / name).write_text("")
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize(
    "command",
    [
        "test *",
        "[ * ]",
        "test ! *",
        "[ ! * ]",
        "test * = x",
        "test ?*",
        "[ ?? ]",
        "test [!C]*",
        "[ [!C]* ]",
        "[ ! [!C]* ]",
        "[ * ] && echo ok",
        "test -f *",
        "[ -f a.md ] && test *",
        "test {a,b}",
        "test '*' && test *",
        # other spellings of the name, partly quoted globs, odd separators
        '"test" *',
        "'test' *",
        "\\test *",
        "te''st *",
        "'[' * ']'",
        "\\[ * ]",
        "! test *",
        "test * || :",
        'test *""',
        'test ""*',
        'test "a"*',
        "[ *'' ]",
        "test \\\n*",
        "test\t*",
    ],
)
def test_a_test_glob_that_could_become_minus_v_asks(command: str, tmp_path) -> None:
    """``test *`` in a folder with files ``-v`` and ``z[$(id)]`` runs ``test -v 'z[$(id)]'``: bash evaluates the array
    subscript as arithmetic, which runs the command substitution."""
    for name in ("-v", "z[$(id)]", "a.md"):
        (tmp_path / name).write_text("")
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize(
    "command",
    [
        "echo $X",
        "echo $PATH",
        'printf %s "$IFS"',
        "test -f $X",
        "test -f ~/.ssh/id_rsa",
        "[ -e /etc/shadow ]",
        "echo ~/.ssh/id_rsa | xargs cat",
        "echo .env | xargs cat",
    ],
)
def test_auto_mode_keeps_the_decision_it_had_before(command: str, tmp_path) -> None:
    """A builtin of B1a that its allow does not cover stays what it was before it was a builtin: an ask that auto mode's
    classifier judges (never a plain allow), and not one that only a person may answer."""
    dec = decide(mode=PermissionMode.AUTO, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action in ("ask", "deny") or dec.auto_allowed, (command, dec.action)
    default = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert default.action in ("ask", "deny"), (command, default.action)


@pytest.mark.parametrize("command", ["cat $(echo .env)", "cat `echo .env`"])
def test_a_name_echo_prints_into_a_reader_still_denies_or_asks(command: str, tmp_path) -> None:
    (tmp_path / ".env").write_text("K=v\n")
    for mode in (PermissionMode.DEFAULT, PermissionMode.AUTO):
        dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=tmp_path)
        assert dec.action in ("ask", "deny") and not dec.auto_allowed, (command, mode, dec.action)


@pytest.mark.parametrize(
    "command",
    [
        "sleep 600; sleep 600",
        "sleep 600 && sleep 1",
        "sleep 300 || sleep 301",
        "sleep 300 | sleep 301",
        "sleep 300 & sleep 301",
        "sleep 300\nsleep 301",
        "(sleep 400); sleep 400",
        "(sleep 300 && sleep 301)",
        "sleep 10m; sleep 1",
        "sleep 5m; sleep 5m; sleep .5",
        "; ".join(["sleep 600"] * 50),
        " && ".join(["sleep 13"] * 50),
        "echo a; sleep 400; echo b; sleep 400",
    ],
)
def test_the_sleeps_of_one_line_wait_at_most_600_seconds_in_all(command: str, tmp_path) -> None:
    """Each sleep was bounded alone: `sleep 600; sleep 600; ...` waited for days. The line's sum is bounded, and the
    line is decided as one sleep over the bound is (auto mode's answer included)."""
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action == "ask" and not dec.auto_allowed, (command, dec.action)
    auto = decide(mode=PermissionMode.AUTO, tool="bash", args={"command": command}, cwd=tmp_path)
    one = decide(mode=PermissionMode.AUTO, tool="bash", args={"command": "sleep 601"}, cwd=tmp_path)
    assert (auto.action, auto.auto_allowed) == (one.action, one.auto_allowed), (command, auto.action)


@pytest.mark.parametrize(
    "command",
    [
        "sleep 300; sleep 300",
        "sleep 5m; sleep 300",
        "sleep 1 && sleep 2 | sleep 3",
        "(sleep 1); sleep 599",
        "sleep 600",
    ],
)
def test_sleeps_of_600_seconds_in_all_still_allow(command: str, tmp_path) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action == "allow", (command, dec.action)


#: printf pads a field to its width and precision: ``printf '%999999999d' 1`` prints a gigabyte, and a ``*`` takes the
#: width from the next argument. Every word counts: printf reuses its format for the arguments, and ``%b`` only prints.
PRINTF_WIDE = [
    "printf '%999999999d' 1",
    "printf '%.999999999f' 1",
    "printf '%1000d' 1",
    "printf '%.1000s' x",
    "printf '%0001000d' 1",
    "printf '%-+ #01234d' 1",
    "printf '%*d' 2000000000 1",
    "printf '%.*f' 2000000000 1",
    "printf '%-*s|' 2000000000 x",
    "printf '%s %9999s' a b",
    "printf -- '%99999d' 1",
    "printf '%d\\n' 1 '%99999d'",
    "printf %99999d 1",
    "printf '%2000000000(%Y)T' -1",
    "printf '%(%2000000000Y)T' -1",
    "printf 'ok %s' x && printf '%99999d' 1",
    "echo hi; printf '%5d%99999d' 1 2",
]


@pytest.mark.parametrize("command", PRINTF_WIDE)
def test_printf_with_a_wide_field_asks(command: str, tmp_path) -> None:
    for mode in (PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS):
        dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=tmp_path)
        assert dec.action in ("ask", "deny"), (command, mode, dec.action)


@pytest.mark.parametrize(
    "command",
    ["printf '%-20s %5d\\n' a 1", "printf '%.3f' 1", "printf '%999d' 1", "printf '%%1000 done'", "printf '%05.2f' 1"],
)
def test_printf_with_a_short_field_still_allows(command: str, tmp_path) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=tmp_path)
    assert dec.action == "allow", (command, dec.message)
