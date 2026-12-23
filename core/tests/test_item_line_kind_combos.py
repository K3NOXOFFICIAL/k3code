"""Test Item with different line and kind combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_line_prefs_kind():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="a")
    assert item.line == "a"
    assert item.kind == "prefs"


def test_item_long_line_learned_kind():
    long_line = "a" * 100
    item = Item(id="abc", kind="learned", path=Path("/tmp/learned.md"), text="hello", line=long_line)
    assert item.line == long_line
    assert item.kind == "learned"


def test_item_json_line_custom_kind():
    json_line = '{"key": "value"}'
    item = Item(id="abc", kind="custom", path=Path("/tmp/custom.txt"), text="hello", line=json_line)
    assert item.line == json_line
    assert item.kind == "custom"


def test_item_unicode_line_unicode_kind():
    item = Item(id="abc", kind="テスト", path=Path("/tmp/test.json"), text="hello", line="設定")
    assert item.line == "設定"
    assert item.kind == "テスト"
