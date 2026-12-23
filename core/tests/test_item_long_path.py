"""Test Item with very long path."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_path():
    long_path = Path("/a/" * 50 + "b")
    item = Item(id="abc", kind="prefs", path=long_path, text="hello", line="hello")
    assert item.path == long_path


def test_item_with_very_long_path_in_row():
    long_path = Path("/a/" * 30 + "b")
    item = Item(id="abc", kind="prefs", path=long_path, text="hello", line="hello", meta="")
    row = item.row()
    assert str(long_path) in row


def test_item_with_extremely_long_path():
    long_path = Path("/" + "a" * 200)
    item = Item(id="abc", kind="prefs", path=long_path, text="hello", line="hello")
    assert item.path == long_path
