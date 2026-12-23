"""Test Item with different kind values."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_prefs_kind():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.kind == "prefs"


def test_item_with_learned_kind():
    item = Item(id="abc", kind="learned", path=Path("/tmp/learned.md"), text="hello", line="hello")
    assert item.kind == "learned"


def test_item_with_custom_kind():
    item = Item(id="abc", kind="custom", path=Path("/tmp/custom.txt"), text="hello", line="hello")
    assert item.kind == "custom"


def test_item_with_unicode_kind():
    item = Item(id="abc", kind="テスト", path=Path("/tmp/test.json"), text="hello", line="hello")
    assert item.kind == "テスト"
