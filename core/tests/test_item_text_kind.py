"""Test Item with long text and kind combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_text_and_kind():
    long_text = "a" * 50
    long_kind = "b" * 25
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/prefs.json"), text=long_text, line=long_text)
    assert item.text == long_text
    assert item.kind == long_kind


def test_item_with_long_text_and_kind_in_row():
    long_text = "c" * 40
    long_kind = "d" * 20
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/prefs.json"), text=long_text, line=long_text, meta="")
    row = item.row()
    assert long_text in row
    assert long_kind in row


def test_item_with_very_long_text_and_kind():
    long_text = "e" * 100
    long_kind = "f" * 40
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/test.md"), text=long_text, line=long_text)
    assert item.text == long_text
    assert item.kind == long_kind
