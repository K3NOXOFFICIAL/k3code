"""Test Item with long kind and meta combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_kind_and_meta():
    long_kind = "a" * 25
    long_meta = "b" * 50
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=long_meta)
    assert item.kind == long_kind
    assert item.meta == long_meta


def test_item_with_long_kind_and_meta_in_row():
    long_kind = "c" * 20
    long_meta = "d" * 40
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=long_meta)
    row = item.row()
    assert long_kind in row
    assert long_meta in row


def test_item_with_very_long_kind_and_meta():
    long_kind = "e" * 40
    long_meta = "f" * 100
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/test.md"), text="hello", line="hello", meta=long_meta)
    assert item.kind == long_kind
    assert item.meta == long_meta
