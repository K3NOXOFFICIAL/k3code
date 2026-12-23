"""Test Item with relative paths."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_relative_path():
    rel_path = Path("relative/path/file.json")
    item = Item(id="abc", kind="prefs", path=rel_path, text="hello", line="hello")
    assert item.path == rel_path


def test_item_with_relative_path_in_row():
    rel_path = Path("relative/path/file.json")
    item = Item(id="abc", kind="prefs", path=rel_path, text="hello", line="hello", meta="")
    row = item.row()
    assert str(rel_path) in row


def test_item_with_dotdot_path():
    dotdot_path = Path("../parent/file.json")
    item = Item(id="abc", kind="prefs", path=dotdot_path, text="hello", line="hello")
    assert item.path == dotdot_path
