"""Test Item with very long text."""
from pathlib import Path

from k3code.commands.learned_cmd import TEXT_MAX, Item


def test_item_long_text_truncation():
    long_text = "a" * (TEXT_MAX + 20)
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text=long_text, line=long_text)
    row = item.row()
    assert "…" in row
    assert len(item.text) == TEXT_MAX + 20


def test_item_exact_text_max():
    exact_text = "a" * TEXT_MAX
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text=exact_text, line=exact_text)
    row = item.row()
    assert exact_text in row
    assert "…" not in row


def test_item_very_long_text():
    very_long = "a" * 1000
    item = Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text=very_long, line=very_long)
    row = item.row()
    assert "…" in row
    assert len(item.text) == 1000
