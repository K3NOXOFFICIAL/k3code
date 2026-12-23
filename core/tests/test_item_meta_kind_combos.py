"""Test Item with different meta and kind combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_meta_prefs_kind():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta="a")
    assert item.meta == "a"
    assert item.kind == "prefs"


def test_item_long_meta_learned_kind():
    long_meta = "a" * 100
    item = Item(id="abc", kind="learned", path=Path("/tmp/learned.md"), text="hello", line="hello", meta=long_meta)
    assert item.meta == long_meta
    assert item.kind == "learned"


def test_item_json_meta_custom_kind():
    json_meta = '{"key": "value"}'
    item = Item(id="abc", kind="custom", path=Path("/tmp/custom.txt"), text="hello", line="hello", meta=json_meta)
    assert item.meta == json_meta
    assert item.kind == "custom"


def test_item_unicode_meta_unicode_kind():
    item = Item(id="abc", kind="テスト", path=Path("/tmp/test.json"), text="hello", line="hello", meta="設定")
    assert item.meta == "設定"
    assert item.kind == "テスト"
