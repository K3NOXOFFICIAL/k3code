"""Test Item with all fields empty combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_empty():
    item = Item(id="", kind="", path=Path(""), text="", line="")
    assert item.id == ""
    assert item.kind == ""
    assert item.path == Path("")
    assert item.text == ""
    assert item.line == ""


def test_item_all_fields_empty_with_default_meta():
    item = Item(id="", kind="", path=Path(""), text="", line="")
    assert item.meta == ""


def test_item_all_fields_empty_in_row():
    item = Item(id="", kind="", path=Path(""), text="", line="", meta="")
    row = item.row()
    assert row is not None
