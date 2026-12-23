"""Test Item with mixed empty and long fields."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_mixed_empty_long_id():
    item = Item(id="", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.id == ""
    assert item.kind == "prefs"


def test_item_mixed_empty_long_kind():
    item = Item(id="abc", kind="", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.id == "abc"
    assert item.kind == ""


def test_item_mixed_empty_long_text():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="", line="")
    assert item.id == "abc"
    assert item.text == ""


def test_item_mixed_empty_long_meta():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta="")
    assert item.id == "abc"
    assert item.meta == ""
