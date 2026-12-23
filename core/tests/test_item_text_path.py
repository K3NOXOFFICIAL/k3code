"""Test Item with long text and path combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_text_and_path():
    long_text = "a" * 50
    long_path = Path("/b/" * 25 + "c")
    item = Item(id="abc", kind="prefs", path=long_path, text=long_text, line=long_text)
    assert item.text == long_text
    assert item.path == long_path


def test_item_with_long_text_and_path_in_row():
    long_text = "d" * 40
    long_path = Path("/e/" * 20 + "f")
    item = Item(id="abc", kind="prefs", path=long_path, text=long_text, line=long_text, meta="")
    row = item.row()
    assert long_text in row
    assert str(long_path) in row


def test_item_with_very_long_text_and_path():
    long_text = "g" * 100
    long_path = Path("/h/" * 40 + "i")
    item = Item(id="abc", kind="prefs", path=long_path, text=long_text, line=long_text)
    assert item.text == long_text
    assert item.path == long_path
