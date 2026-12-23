"""Test Item with long path and meta combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_path_and_meta():
    long_path = Path("/a/" * 25 + "b")
    long_meta = "c" * 50
    item = Item(id="abc", kind="prefs", path=long_path, text="hello", line="hello", meta=long_meta)
    assert item.path == long_path
    assert item.meta == long_meta


def test_item_with_long_path_and_meta_in_row():
    long_path = Path("/d/" * 20 + "e")
    long_meta = "f" * 40
    item = Item(id="abc", kind="prefs", path=long_path, text="hello", line="hello", meta=long_meta)
    row = item.row()
    assert str(long_path) in row
    assert long_meta in row


def test_item_with_very_long_path_and_meta():
    long_path = Path("/g/" * 40 + "h")
    long_meta = "i" * 100
    item = Item(id="abc", kind="prefs", path=long_path, text="hello", line="hello", meta=long_meta)
    assert item.path == long_path
    assert item.meta == long_meta
