"""Test the _cut helper: it truncates text to a limit and adds an ellipsis."""
from k3code.commands import learned_cmd


def test_cut_short():
    assert learned_cmd._cut("hello", 10) == "hello"


def test_cut_exact():
    assert learned_cmd._cut("hello", 5) == "hello"


def test_cut_long():
    assert learned_cmd._cut("hello world", 5) == "hell…"


def test_cut_empty():
    assert learned_cmd._cut("", 5) == ""


def test_cut_one_char():
    assert learned_cmd._cut("a", 1) == "a"


def test_cut_two_chars_limit_one():
    assert learned_cmd._cut("ab", 1) == "…"


def test_cut_text_max():
    text = "x" * 100
    assert learned_cmd._cut(text, learned_cmd.TEXT_MAX) == text


def test_cut_confirm_max():
    text = "x" * 360
    assert learned_cmd._cut(text, learned_cmd.CONFIRM_MAX) == text


def test_cut_edit_max():
    text = "x" * 300
    assert learned_cmd._cut(text, learned_cmd.EDIT_MAX) == text
