"""Test Item with different text and kind combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_text_prefs_kind():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="a", line="a")
    assert item.text == "a"
    assert item.kind == "prefs"


def test_item_long_text_learned_kind():
    long_text = "a" * 100
    item = Item(id="abc", kind="learned", path=Path("/tmp/learned.md"), text=long_text, line=long_text)
    assert item.text == long_text
    assert item.kind == "learned"


def test_item_json_text_custom_kind():
    json_text = '{"key": "value"}'
    item = Item(id="abc", kind="custom", path=Path("/tmp/custom.txt"), text=json_text, line=json_text)
    assert item.text == json_text
    assert item.kind == "custom"


def test_item_unicode_text_unicode_kind():
    item = Item(id="abc", kind="テスト", path=Path("/tmp/test.json"), text="設定", line="設定")
    assert item.text == "設定"
    assert item.kind == "テスト"
