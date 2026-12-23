"""Test Item with all fields mixed empty, unicode, and special chars."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_mixed_all_fields():
    item = Item(
        id="",
        kind="テスト",
        path=Path("/tmp/🎯/設定.json"),
        text="",
        line="",
        meta="🎉",
    )
    assert item.id == ""
    assert item.kind == "テスト"
    assert item.text == ""
    assert item.meta == "🎉"


def test_item_mixed_all_fields_in_row():
    item = Item(
        id="",
        kind="🚀",
        path=Path("/tmp/💡/テスト.md"),
        text="",
        line="",
        meta="🎨",
    )
    row = item.row()
    assert str(item.path) in row


def test_item_mixed_all_fields_empty_and_special():
    item = Item(
        id="",
        kind="",
        path=Path("/🎪/🎭/🎵.txt"),
        text="",
        line="",
        meta="",
    )
    assert item.id == ""
    assert item.kind == ""
    assert item.text == ""
    assert item.meta == ""
