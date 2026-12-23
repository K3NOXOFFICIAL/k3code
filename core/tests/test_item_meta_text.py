"""Test Item with long meta and text combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_meta_and_text():
    long_meta = "a" * 50
    long_text = "b" * 50
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text=long_text, line=long_text, meta=long_meta)
    assert item.meta == long_meta
    assert item.text == long_text


def test_item_with_long_meta_and_text_in_row():
    long_meta = "c" * 40
    long_text = "d" * 40
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text=long_text, line=long_text, meta=long_meta)
    row = item.row()
    assert long_meta in row
    assert long_text in row


def test_item_with_very_long_meta_and_text():
    long_meta = "e" * 100
    long_text = "f" * 100
    item = Item(id="abc", kind="prefs", path=Path("/tmp/test.md"), text=long_text, line=long_text, meta=long_meta)
    assert item.meta == long_meta
    assert item.text == long_text
