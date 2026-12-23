"""Test Item with all fields special chars combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_special_chars():
    item = Item(
        id="🎯",
        kind="🎉",
        path=Path("/🎯/🎉/📝.json"),
        text="🎨",
        line="🎨",
        meta="🎬",
    )
    assert item.id == "🎯"
    assert item.kind == "🎉"
    assert item.path == Path("/🎯/🎉/📝.json")
    assert item.text == "🎨"
    assert item.line == "🎨"
    assert item.meta == "🎬"


def test_item_all_fields_special_chars_in_row():
    item = Item(
        id="🚀",
        kind="💡",
        path=Path("/🚀/💡/🎨.md"),
        text="🔧",
        line="🔧",
        meta="🎪",
    )
    row = item.row()
    assert "🚀" in row
    assert "💡" in row
    assert "🔧" in row


def test_item_all_fields_mixed_special_chars():
    item = Item(
        id="🎭",
        kind="🎵",
        path=Path("/🎭/🎵/🎬.txt"),
        text="🎨",
        line="🎨",
        meta="🎪",
    )
    assert item.id == "🎭"
    assert item.kind == "🎵"
    assert item.path == Path("/🎭/🎵/🎬.txt")
    assert item.text == "🎨"
    assert item.line == "🎨"
    assert item.meta == "🎪"
