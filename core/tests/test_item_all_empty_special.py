"""Test Item with all fields empty and special chars combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_empty_special():
    special_path = Path("/🎯/🎉/📝.json")
    item = Item(id="", kind="", path=special_path, text="", line="")
    assert item.id == ""
    assert item.kind == ""
    assert item.path == special_path
    assert item.text == ""


def test_item_all_fields_empty_special_in_row():
    special_path = Path("/🚀/💡/🎨.md")
    item = Item(id="", kind="", path=special_path, text="", line="", meta="")
    row = item.row()
    assert str(special_path) in row


def test_item_all_fields_empty_special_emoji():
    emoji_path = Path("/🎪/🎭/🎵.txt")
    item = Item(id="", kind="", path=emoji_path, text="", line="")
    assert item.id == ""
    assert item.kind == ""
    assert item.path == emoji_path
    assert item.text == ""
