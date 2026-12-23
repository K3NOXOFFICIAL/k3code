"""Test Item with different text and line combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_text_short_line():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="a", line="b")
    assert item.text == "a"
    assert item.line == "b"


def test_item_long_text_long_line():
    long_text = "a" * 50
    long_line = "b" * 50
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text=long_text, line=long_line)
    assert item.text == long_text
    assert item.line == long_line


def test_item_json_text_json_line():
    json_text = '{"key": "value"}'
    json_line = '{"line": "data"}'
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text=json_text, line=json_line)
    assert item.text == json_text
    assert item.line == json_line


def test_item_unicode_text_unicode_line():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/test.json"), text="テキスト", line="ライン")
    assert item.text == "テキスト"
    assert item.line == "ライン"
