"""Test Item with different meta and line combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_meta_short_line():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta="a")
    assert item.meta == "a"


def test_item_long_meta_long_line():
    long_meta = "a" * 50
    long_line = "b" * 50
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line=long_line, meta=long_meta)
    assert item.meta == long_meta
    assert item.line == long_line


def test_item_json_meta_json_line():
    json_meta = '{"key": "value"}'
    json_line = '{"line": "data"}'
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line=json_line, meta=json_meta)
    assert item.meta == json_meta
    assert item.line == json_line


def test_item_unicode_meta_unicode_line():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/test.json"), text="hello", line="ライン", meta="メタデータ")
    assert item.meta == "メタデータ"
    assert item.line == "ライン"
