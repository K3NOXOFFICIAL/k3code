"""Test Item with all fields empty and very long combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_empty_long():
    long_path = Path("/" + "a" * 200)
    item = Item(id="", kind="", path=long_path, text="", line="")
    assert item.id == ""
    assert item.kind == ""
    assert item.path == long_path
    assert item.text == ""


def test_item_all_fields_empty_long_in_row():
    long_path = Path("/" + "b" * 150)
    item = Item(id="", kind="", path=long_path, text="", line="", meta="")
    row = item.row()
    assert str(long_path) in row


def test_item_all_fields_empty_extremely_long():
    extremely_long_path = Path("/" + "c" * 300)
    item = Item(id="", kind="", path=extremely_long_path, text="", line="")
    assert item.id == ""
    assert item.kind == ""
    assert item.path == extremely_long_path
    assert item.text == ""
