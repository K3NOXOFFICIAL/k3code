"""Test Item.row: formats the item for display."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_row_basic():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta="")
    row = item.row()
    assert "abc" in row
    assert "preference" in row
    assert "hello" in row
    assert "/tmp/prefs.json" in row


def test_item_row_with_meta():
    item = Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text="hello", line="hello", meta="confidence=0.8")
    row = item.row()
    assert "confidence=0.8" in row


def test_item_row_long_text():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="a" * 105, line="a" * 105, meta="")
    row = item.row()
    assert "…" in row
