"""Test Item with mixed empty and unicode fields."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_mixed_empty_unicode_id():
    item = Item(id="", kind="テスト", path=Path("/tmp/設定.json"), text="hello", line="hello")
    assert item.id == ""
    assert item.kind == "テスト"


def test_item_mixed_empty_unicode_kind():
    item = Item(id="abc", kind="", path=Path("/tmp/設定.json"), text="hello", line="hello")
    assert item.id == "abc"
    assert item.kind == ""


def test_item_mixed_empty_unicode_text():
    item = Item(id="abc", kind="テスト", path=Path("/tmp/設定.json"), text="", line="")
    assert item.id == "abc"
    assert item.text == ""


def test_item_mixed_empty_unicode_meta():
    item = Item(id="abc", kind="テスト", path=Path("/tmp/設定.json"), text="hello", line="hello", meta="")
    assert item.id == "abc"
    assert item.meta == ""
