"""Test Item with all fields boundary lengths combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_empty_strings():
    item = Item(id="", kind="", path=Path(""), text="", line="", meta="")
    assert item.id == ""
    assert item.kind == ""
    assert item.path == Path("")
    assert item.text == ""
    assert item.line == ""
    assert item.meta == ""


def test_item_all_fields_single_chars():
    item = Item(id="a", kind="b", path=Path("c"), text="d", line="e", meta="f")
    assert item.id == "a"
    assert item.kind == "b"
    assert item.path == Path("c")
    assert item.text == "d"
    assert item.line == "e"
    assert item.meta == "f"


def test_item_all_fields_two_chars():
    item = Item(id="ab", kind="cd", path=Path("ef"), text="gh", line="ij", meta="kl")
    assert item.id == "ab"
    assert item.kind == "cd"
    assert item.path == Path("ef")
    assert item.text == "gh"
    assert item.line == "ij"
    assert item.meta == "kl"
