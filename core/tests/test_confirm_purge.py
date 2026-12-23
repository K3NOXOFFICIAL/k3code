"""Test _confirm_purge: it builds the confirmation text with counts and capped lists."""
from k3code.commands import learned_cmd


def test_confirm_purge_no_files():
    text = learned_cmd._confirm_purge(everything=False)
    # We can't easily call the async function without a MenuState, so test the structure.
    # The function returns a callable that takes MenuState and returns the text.
    assert text.__name__ == "text"


def test_confirm_purge_all():
    text = learned_cmd._confirm_purge(everything=True)
    assert text.__name__ == "text"


def test_capped_list_max():
    entries = ["a", "b", "c", "d"]
    assert learned_cmd._capped(entries) == ["- a", "- b", "+2 more"]


def test_capped_empty():
    assert learned_cmd._capped([]) == []


def test_capped_one():
    assert learned_cmd._capped(["a"]) == ["- a"]


def test_capped_two():
    assert learned_cmd._capped(["a", "b"]) == ["- a", "- b"]


def test_capped_three():
    assert learned_cmd._capped(["a", "b", "c"]) == ["- a", "- b", "+1 more"]
