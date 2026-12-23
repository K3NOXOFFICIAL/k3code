"""Test Item with empty fields."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_empty_id():
    item = Item(id="", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.id == ""


def test_item_empty_kind():
    item = Item(id="abc", kind="", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.kind == ""


def test_item_empty_text():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="", line="")
    assert item.text == ""
    assert item.line == ""


def test_item_all_empty():
    item = Item(id="", kind="", path=Path("/tmp/test.md"), text="", line="")
    assert item.id == ""
    assert item.kind == ""
    assert item.text == ""
    assert item.line == ""
    assert item.meta == ""
