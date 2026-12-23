"""Test Item with tabs."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_tab_in_text():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="col1\tcol2", line="col1\tcol2")
    assert "\t" in item.text
    assert "\t" in item.line


def test_item_with_tab_in_row():
    item = Item(
        id="abc",
        kind="preference",
        path=Path("/tmp/prefs.json"),
        text="col1\tcol2",
        line="col1\tcol2",
        meta="",
    )
    row = item.row()
    assert "col1" in row
    assert "col2" in row


def test_item_with_multiple_tabs():
    item = Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text="a\tb\tc\td", line="a\tb\tc\td")
    assert item.text.count("\t") == 3
