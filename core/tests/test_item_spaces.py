"""Test Item with spaces."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_leading_spaces():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="   leading", line="   leading")
    assert item.text == "   leading"
    assert item.line == "   leading"


def test_item_with_trailing_spaces():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="trailing   ", line="trailing   ")
    assert item.text == "trailing   "
    assert item.line == "trailing   "


def test_item_with_multiple_spaces():
    item = Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text="a    b    c", line="a    b    c")
    assert item.text.count(" ") == 8
