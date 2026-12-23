"""Test Item with different path extensions."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_json_extension():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.path.suffix == ".json"


def test_item_with_md_extension():
    item = Item(id="abc", kind="learned", path=Path("/tmp/learned.md"), text="hello", line="hello")
    assert item.path.suffix == ".md"


def test_item_with_txt_extension():
    item = Item(id="abc", kind="notes", path=Path("/tmp/notes.txt"), text="hello", line="hello")
    assert item.path.suffix == ".txt"


def test_item_with_no_extension():
    item = Item(id="abc", kind="data", path=Path("/tmp/data"), text="hello", line="hello")
    assert item.path.suffix == ""
