"""Test Item with all fields mixed one and multi-char combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_mixed_one_multi():
    item = Item(id="a", kind="bcd", path=Path("efg"), text="hijk", line="lmnop")
    assert item.id == "a"
    assert item.kind == "bcd"
    assert item.path == Path("efg")
    assert item.text == "hijk"
    assert item.line == "lmnop"


def test_item_all_fields_mixed_one_multi_with_meta():
    item = Item(id="a", kind="bcd", path=Path("efg"), text="hijk", line="lmnop", meta="qrstu")
    assert item.id == "a"
    assert item.kind == "bcd"
    assert item.path == Path("efg")
    assert item.text == "hijk"
    assert item.line == "lmnop"
    assert item.meta == "qrstu"


def test_item_all_fields_mixed_one_multi_in_row():
    item = Item(id="a", kind="bcd", path=Path("efg"), text="hijk", line="lmnop", meta="qrstu")
    row = item.row()
    assert row is not None
