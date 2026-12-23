"""Test Item with all fields empty and unicode combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_empty_unicode():
    unicode_path = Path("/空/空.json")
    item = Item(id="", kind="", path=unicode_path, text="", line="")
    assert item.id == ""
    assert item.kind == ""
    assert item.path == unicode_path
    assert item.text == ""


def test_item_all_fields_empty_unicode_in_row():
    unicode_path = Path("/空/空.json")
    item = Item(id="", kind="", path=unicode_path, text="", line="", meta="")
    row = item.row()
    assert str(unicode_path) in row


def test_item_all_fields_empty_emoji():
    emoji_path = Path("/🎯/🎉/📝.json")
    item = Item(id="", kind="", path=emoji_path, text="", line="")
    assert item.id == ""
    assert item.kind == ""
    assert item.path == emoji_path
    assert item.text == ""
