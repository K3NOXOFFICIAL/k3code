"""Test Item with newlines."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_newline_in_text():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="line1\nline2", line="line1\nline2")
    assert "\n" in item.text
    assert "\n" in item.line


def test_item_with_newline_in_row():
    item = Item(
        id="abc",
        kind="preference",
        path=Path("/tmp/prefs.json"),
        text="line1\nline2",
        line="line1\nline2",
        meta="",
    )
    row = item.row()
    assert "line1" in row
    assert "line2" in row


def test_item_with_multiple_newlines():
    item = Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text="a\nb\nc\nd", line="a\nb\nc\nd")
    assert item.text.count("\n") == 3
