"""Test Item with very long kind."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_kind():
    long_kind = "a" * 50
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.kind == long_kind
    assert len(item.kind) == 50


def test_item_with_long_kind_in_row():
    long_kind = "b" * 30
    item = Item(id="abc", kind=long_kind, path=Path("/tmp/prefs.json"), text="hello", line="hello", meta="")
    row = item.row()
    assert long_kind in row


def test_item_with_very_long_kind():
    very_long_kind = "c" * 100
    item = Item(id="abc", kind=very_long_kind, path=Path("/tmp/test.md"), text="hello", line="hello")
    assert item.kind == very_long_kind
    assert len(item.kind) == 100
