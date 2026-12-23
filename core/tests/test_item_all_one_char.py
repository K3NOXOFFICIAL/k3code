"""Test Item with all fields one-char combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_one_char():
    item = Item(id="a", kind="b", path=Path("c"), text="d", line="e")
    assert item.id == "a"
    assert item.kind == "b"
    assert item.path == Path("c")
    assert item.text == "d"
    assert item.line == "e"


def test_item_all_fields_one_char_with_meta():
    item = Item(id="a", kind="b", path=Path("c"), text="d", line="e", meta="f")
    assert item.id == "a"
    assert item.kind == "b"
    assert item.path == Path("c")
    assert item.text == "d"
    assert item.line == "e"
    assert item.meta == "f"


def test_item_all_fields_one_char_in_row():
    item = Item(id="a", kind="b", path=Path("c"), text="d", line="e", meta="f")
    row = item.row()
    assert row is not None
