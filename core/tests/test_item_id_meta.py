"""Test Item with long id and meta combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_id_and_meta():
    long_id = "a" * 25
    long_meta = "b" * 50
    item = Item(id=long_id, kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=long_meta)
    assert item.id == long_id
    assert item.meta == long_meta


def test_item_with_long_id_and_meta_in_row():
    long_id = "c" * 20
    long_meta = "d" * 40
    item = Item(id=long_id, kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=long_meta)
    row = item.row()
    assert long_id in row
    assert long_meta in row


def test_item_with_very_long_id_and_meta():
    long_id = "e" * 35
    long_meta = "f" * 100
    item = Item(id=long_id, kind="prefs", path=Path("/tmp/test.md"), text="hello", line="hello", meta=long_meta)
    assert item.id == long_id
    assert item.meta == long_meta
