"""Test Item with long kind and text combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_kind_and_text():
    long_kind = "a" * 25
    long_text = "b" * 50
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/prefs.json"), text=long_text, line=long_text)
    assert item.kind == long_kind
    assert item.text == long_text


def test_item_with_long_kind_and_text_in_row():
    long_kind = "c" * 20
    long_text = "d" * 40
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/prefs.json"), text=long_text, line=long_text, meta="")
    row = item.row()
    assert long_kind in row
    assert long_text in row


def test_item_with_very_long_kind_and_text():
    long_kind = "e" * 40
    long_text = "f" * 100
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/test.md"), text=long_text, line=long_text)
    assert item.kind == long_kind
    assert item.text == long_text
