"""Test Item with very long id."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_id():
    long_id = "a" * 100
    item = Item(id=long_id, kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.id == long_id
    assert len(item.id) == 100


def test_item_with_long_id_in_row():
    long_id = "a" * 50
    item = Item(id=long_id, kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta="")
    row = item.row()
    assert long_id in row


def test_item_with_very_long_id():
    very_long_id = "x" * 200
    item = Item(id=very_long_id, kind="gotcha", path=Path("/tmp/test.md"), text="hello", line="hello")
    assert item.id == very_long_id
    assert len(item.id) == 200
