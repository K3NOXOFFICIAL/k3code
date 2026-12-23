"""Test Item with long meta and kind combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_meta_and_kind():
    long_meta = "a" * 50
    long_kind = "b" * 25
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=long_meta)
    assert item.meta == long_meta
    assert item.kind == long_kind


def test_item_with_long_meta_and_kind_in_row():
    long_meta = "c" * 40
    long_kind = "d" * 20
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=long_meta)
    row = item.row()
    assert long_meta in row
    assert long_kind in row


def test_item_with_very_long_meta_and_kind():
    long_meta = "e" * 100
    long_kind = "f" * 40
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/test.md"), text="hello", line="hello", meta=long_meta)
    assert item.meta == long_meta
    assert item.kind == long_kind
