"""Test Item with long path and text combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_path_and_text():
    long_path = Path("/a/" * 25 + "b")
    long_text = "c" * 50
    item = Item(id="abc", kind="prefs", path=long_path, text=long_text, line=long_text)
    assert item.path == long_path
    assert item.text == long_text


def test_item_with_long_path_and_text_in_row():
    long_path = Path("/d/" * 20 + "e")
    long_text = "f" * 40
    item = Item(id="abc", kind="prefs", path=long_path, text=long_text, line=long_text, meta="")
    row = item.row()
    assert str(long_path) in row
    assert long_text in row


def test_item_with_very_long_path_and_text():
    long_path = Path("/g/" * 40 + "h")
    long_text = "i" * 100
    item = Item(id="abc", kind="prefs", path=long_path, text=long_text, line=long_text)
    assert item.path == long_path
    assert item.text == long_text
