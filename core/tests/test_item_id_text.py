"""Test Item with long id and text combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_id_and_text():
    long_id = "a" * 25
    long_text = "b" * 50
    item = Item(id=long_id, kind="prefs", path=Path("/tmp/prefs.json"), text=long_text, line=long_text)
    assert item.id == long_id
    assert item.text == long_text


def test_item_with_long_id_and_text_in_row():
    long_id = "c" * 20
    long_text = "d" * 40
    item = Item(id=long_id, kind="prefs", path=Path("/tmp/prefs.json"), text=long_text, line=long_text, meta="")
    row = item.row()
    assert long_id in row
    assert long_text in row


def test_item_with_very_long_id_and_text():
    long_id = "e" * 35
    long_text = "f" * 100
    item = Item(id=long_id, kind="prefs", path=Path("/tmp/test.md"), text=long_text, line=long_text)
    assert item.id == long_id
    assert item.text == long_text
