"""Test Item with long id and kind combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_id_and_kind():
    long_id = "a" * 25
    long_kind = "b" * 20
    item = Item(id=long_id, kind=long_kind, path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.id == long_id
    assert item.kind == long_kind


def test_item_with_long_id_and_kind_in_row():
    long_id = "c" * 20
    long_kind = "d" * 15
    item = Item(id=long_id, kind=long_kind, path=Path("/tmp/prefs.json"), text="hello", line="hello", meta="")
    row = item.row()
    assert long_id in row
    assert long_kind in row


def test_item_with_very_long_id_and_kind():
    long_id = "e" * 35
    long_kind = "f" * 30
    item = Item(id=long_id, kind=long_kind, path=Path("/tmp/test.md"), text="hello", line="hello")
    assert item.id == long_id
    assert item.kind == long_kind
