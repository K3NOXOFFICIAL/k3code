"""Test Item with very long meta."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_meta():
    long_meta = "a" * 200
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=long_meta)
    assert item.meta == long_meta


def test_item_with_long_meta_in_row():
    long_meta = "b" * 100
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=long_meta)
    row = item.row()
    assert long_meta in row


def test_item_with_very_long_meta():
    very_long_meta = "c" * 500
    item = Item(id="abc", kind="prefs", path=Path("/tmp/test.md"), text="hello", line="hello", meta=very_long_meta)
    assert item.meta == very_long_meta
