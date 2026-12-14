"""Tests for wildcard matching (ported opencode semantics)."""

from __future__ import annotations

import pytest

from k3code.permissions import wildcard


def test_exact() -> None:
    assert wildcard.match("foo", "foo")
    assert not wildcard.match("foobar", "foo")


def test_star_spans_anything() -> None:
    assert wildcard.match("foo", "*")
    assert wildcard.match("foo/bar/baz", "foo*")
    assert wildcard.match("foo", "foo*")
    assert wildcard.match("foo/", "foo*")


def test_question_mark() -> None:
    assert wildcard.match("foo", "fo?")
    assert not wildcard.match("foobar", "fo?")
    assert wildcard.match("a.c", "a?c")


@pytest.mark.parametrize(
    ("value", "pattern", "expected"),
    [
        ("ls", "ls *", True),
        ("ls -la", "ls *", True),
        ("lstmeval", "ls *", False),
        ("git commit -m 'x'", "git commit *", True),
        ("git commit", "git commit *", True),
        ("git commitx", "git commit *", False),
    ],
)
def test_trailing_space_star_is_optional(value: str, pattern: str, expected: bool) -> None:
    assert wildcard.match(value, pattern) is expected


def test_backslash_normalizes_to_slash() -> None:
    assert wildcard.match("foo\\bar", "foo/bar")
    assert wildcard.match("foo/bar", "foo\\bar")


def test_special_chars_escaped() -> None:
    assert wildcard.match("a.c", "a.c")
    assert not wildcard.match("abc", "a.c")
    assert wildcard.match("a+b", "a+b")


def test_all_most_specific_wins() -> None:
    rules = {"*": "ask", "git status*": "allow", "git*": "ask"}
    assert wildcard.all_matches("git status -s", rules) == "allow"
    assert wildcard.all_matches("git push", rules) == "ask"
    assert wildcard.all_matches("ls -la", rules) == "ask"


def test_all_no_match_returns_none() -> None:
    assert wildcard.all_matches("python x.py", {"git*": "allow"}) is None


def test_all_length_then_key_order() -> None:
    rules = {"*": "a", "ab*": "b", "abc*": "c"}
    assert wildcard.all_matches("abcd", rules) == "c"
    assert wildcard.all_matches("abx", rules) == "b"


def test_all_structured_head_tail() -> None:
    rules = {
        "git commit *": "allow",
        "git *": "ask",
        "find *": "allow",
        "find * -delete*": "ask",
        "sort*": "allow",
        "sort -o *": "ask",
    }
    assert wildcard.all_structured(("git", ["commit", "-m", "x"]), rules) == "allow"
    assert wildcard.all_structured(("git", ["push"]), rules) == "ask"
    assert wildcard.all_structured(("find", ["src", "-delete"]), rules) == "ask"
    assert wildcard.all_structured(("find", ["src", "-print"]), rules) == "allow"
    assert wildcard.all_structured(("sort", ["-o", "out.txt"]), rules) == "ask"
    assert wildcard.all_structured(("sort", ["--reverse"]), rules) == "allow"
    assert wildcard.all_structured(("python", ["x.py"]), rules) is None


def test_all_structured_star_skips() -> None:
    rules = {"git commit --amend *": "ask"}
    assert wildcard.all_structured(("git", ["commit", "--amend"]), rules) == "ask"
    assert wildcard.all_structured(("git", ["commit", "--amend", "--no-edit"]), rules) == "ask"
    assert wildcard.all_structured(("git", ["commit"]), rules) is None


def _reference_match(value: str, pattern: str) -> bool:
    """wildcard.match as it was before the literal-head fast reject: the regex alone decides."""
    import re

    escaped = re.sub(r"[.+^${}()|\[\]\\]", r"\\\g<0>", pattern.replace("\\", "/"))
    escaped = escaped.replace("*", ".*").replace("?", ".")
    if escaped.endswith(" .*"):
        escaped = escaped[:-3] + "( .*)?"
    return re.search("^" + escaped + "$", value.replace("\\", "/"), re.DOTALL) is not None


def test_literal_head_reject_matches_the_regex_alone() -> None:
    """The fast reject on a pattern's literal head never changes an answer: random patterns and values over an alphabet
    of the characters the translation treats specially (``*``, ``?``, space, backslash, newline, regex metachars), and
    every builtin bash rule against values built from every builtin rule."""
    import random

    from k3code.permissions.engine import builtin_defaults

    rng = random.Random(20261214)
    alphabet = ["a", "b", " ", "*", "?", "\\", "/", "\n", ".", "$", "(", "[", "ls", "git "]
    for _ in range(20_000):
        pattern = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 6)))
        value = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 6)))
        assert wildcard.match(value, pattern) == _reference_match(value, pattern), (value, pattern)
    patterns = sorted({r.pattern for r in builtin_defaults("auto")})
    values = {p.replace("*", fill) for p in patterns for fill in ("", "x", " -la", "\n")}
    values |= {p[: len(p) // 2] for p in patterns} | {p + "\n" for p in patterns} | {"ls", "ls\n", "git"}
    for pattern in patterns:
        for value in values:
            assert wildcard.match(value, pattern) == _reference_match(value, pattern), (value, pattern)


def test_literal_head_reject_skips_the_regex() -> None:
    """A value that does not start with the pattern's literal head is rejected before the regex runs."""
    head, _ = wildcard._compiled("git status*")
    assert head == "git status"
    assert wildcard._compiled("ls *")[0] == "ls"  # the optional " *" keeps a bare `ls` matching
    assert wildcard._compiled("a\\b?c")[0] == "a/b"


def test_a_pattern_matches_its_own_text() -> None:
    """rules.evaluate skips the regex when a rule names the tool exactly: that is sound only if every pattern matches
    its own text (``*`` matches a ``*``, ``?`` a ``?``, an optional trailing ``" *"`` the text ``" *"``)."""
    import random

    rng = random.Random(1214)
    alphabet = ["a", " ", "*", "?", "\\", "/", "\n", ".", "$", "(", "[", "]", "{", "|", "+", "^", "mcp__x__y"]
    for _ in range(20_000):
        pattern = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 7)))
        assert wildcard.match(pattern, pattern), pattern
