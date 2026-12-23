"""Test Item with long meta and path combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_meta_and_path():
    long_meta = "a" * 50
    long_path = Path("/b/" * 25 + "c")
    item = Item(id="abc", kind="prefs", path=long_path, text="hello", line="hello", meta=long_meta)
    assert item.meta == long_meta
    assert item.path == long_path


def test_item_with_long_meta_and_path_in_row():
    long_meta = "d" * 40
    long_path = Path("/e/" * 20 + "f")
    item = Item(id="abc", kind="prefs", path=long_path, text="hello", line="hello", meta=long_meta)
    row = item.row()
    assert long_meta in row
    assert str(long_path) in row


def test_item_with_very_long_meta_and_path():
    long_meta = "g" * 100
    long_path = Path("/h/" * 40 + "i")
    item = Item(id="abc", kind="prefs", path=long_path, text="hello", line="hello", meta=long_meta)
    assert item.meta == long_meta
    assert item.path == long_path
