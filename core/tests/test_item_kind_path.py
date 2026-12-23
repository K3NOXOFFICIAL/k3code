"""Test Item with long kind and path combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_kind_and_path():
    long_kind = "a" * 25
    long_path = Path("/b/" * 25 + "c")
    item = Item(id="abc", kind=long_kind, path=long_path, text="hello", line="hello")
    assert item.kind == long_kind
    assert item.path == long_path


def test_item_with_long_kind_and_path_in_row():
    long_kind = "d" * 20
    long_path = Path("/e/" * 20 + "f")
    item = Item(id="abc", kind=long_kind, path=long_path, text="hello", line="hello", meta="")
    row = item.row()
    assert long_kind in row
    assert str(long_path) in row


def test_item_with_very_long_kind_and_path():
    long_kind = "g" * 40
    long_path = Path("/h/" * 40 + "i")
    item = Item(id="abc", kind=long_kind, path=long_path, text="hello", line="hello")
    assert item.kind == long_kind
    assert item.path == long_path
