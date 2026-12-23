"""Test Item with long id and path combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_id_and_path():
    long_id = "a" * 25
    long_path = Path("/b/" * 25 + "c")
    item = Item(id=long_id, kind="prefs", path=long_path, text="hello", line="hello")
    assert item.id == long_id
    assert item.path == long_path


def test_item_with_long_id_and_path_in_row():
    long_id = "d" * 20
    long_path = Path("/e/" * 20 + "f")
    item = Item(id=long_id, kind="prefs", path=long_path, text="hello", line="hello", meta="")
    row = item.row()
    assert long_id in row
    assert str(long_path) in row


def test_item_with_very_long_id_and_path():
    long_id = "g" * 35
    long_path = Path("/h/" * 40 + "i")
    item = Item(id=long_id, kind="prefs", path=long_path, text="hello", line="hello")
    assert item.id == long_id
    assert item.path == long_path
