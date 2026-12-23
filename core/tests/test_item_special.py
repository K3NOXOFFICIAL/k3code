"""Test Item with special characters."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_backslash():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="path\\to\\file", line="path\\to\\file")
    assert "\\" in item.text
    assert "\\" in item.line


def test_item_with_special_chars():
    special = "!@#$%^&*()_+-=[]{}|;:,.<>?"
    item = Item(
        id="abc",
        kind="gotcha",
        path=Path("/tmp/test.md"),
        text=special,
        line=special,
    )
    assert "!@#$" in item.text
    assert "%^&*" in item.text


def test_item_with_null_byte():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="null\x00byte", line="null\x00byte")
    assert "\x00" in item.text
    assert "\x00" in item.line
