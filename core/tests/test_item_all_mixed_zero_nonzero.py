"""Test Item with all fields mixed zero and non-zero combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_mixed_zero_nonzero():
    item = Item(id="", kind="a", path=Path("b"), text="c", line="d")
    assert item.id == ""
    assert item.kind == "a"
    assert item.path == Path("b")
    assert item.text == "c"
    assert item.line == "d"


def test_item_all_fields_mixed_zero_nonzero_with_meta():
    item = Item(id="", kind="a", path=Path("b"), text="c", line="d", meta="e")
    assert item.id == ""
    assert item.kind == "a"
    assert item.path == Path("b")
    assert item.text == "c"
    assert item.line == "d"
    assert item.meta == "e"


def test_item_all_fields_mixed_zero_nonzero_in_row():
    item = Item(id="", kind="a", path=Path("b"), text="c", line="d", meta="e")
    row = item.row()
    assert row is not None
