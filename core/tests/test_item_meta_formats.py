"""Test Item with different meta formats."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_short_meta():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta="a")
    assert item.meta == "a"


def test_item_with_long_meta():
    long_meta = "a" * 100
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=long_meta)
    assert item.meta == long_meta


def test_item_with_json_meta():
    json_meta = '{"key": "value"}'
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=json_meta)
    assert item.meta == json_meta


def test_item_with_unicode_meta():
    unicode_meta = "テスト🎯"
    item = Item(id="abc", kind="prefs", path=Path("/tmp/test.json"), text="hello", line="hello", meta=unicode_meta)
    assert item.meta == unicode_meta
