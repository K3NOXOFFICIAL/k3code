"""Test Item with different meta and path combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_meta_json_path():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta="a")
    assert item.meta == "a"
    assert item.path.suffix == ".json"


def test_item_long_meta_md_path():
    long_meta = "a" * 100
    item = Item(id="abc", kind="learned", path=Path("/tmp/learned.md"), text="hello", line="hello", meta=long_meta)
    assert item.meta == long_meta
    assert item.path.suffix == ".md"


def test_item_json_meta_txt_path():
    json_meta = '{"key": "value"}'
    item = Item(id="abc", kind="notes", path=Path("/tmp/notes.txt"), text="hello", line="hello", meta=json_meta)
    assert item.meta == json_meta
    assert item.path.suffix == ".txt"


def test_item_unicode_meta_unicode_path():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/設定.json"), text="hello", line="hello", meta="テスト")
    assert item.meta == "テスト"
    assert "設定" in str(item.path)
