"""Test the _capped helper: it caps a list to LIST_MAX items and adds +N more."""
from k3code.commands import learned_cmd


def test_capped_with_no_more():
    entries = ["a", "b"]
    assert learned_cmd._capped(entries) == ["- a", "- b"]


def test_capped_with_one_more():
    entries = ["a", "b", "c"]
    assert learned_cmd._capped(entries) == ["- a", "- b", "+1 more"]


def test_capped_with_many_more():
    entries = ["a", "b", "c", "d", "e", "f"]
    assert learned_cmd._capped(entries) == ["- a", "- b", "+4 more"]


def test_capped_empty():
    assert learned_cmd._capped([]) == []


def test_capped_one():
    assert learned_cmd._capped(["a"]) == ["- a"]


def test_capped_two():
    assert learned_cmd._capped(["a", "b"]) == ["- a", "- b"]


def test_capped_three():
    assert learned_cmd._capped(["a", "b", "c"]) == ["- a", "- b", "+1 more"]
