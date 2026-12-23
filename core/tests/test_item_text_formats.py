"""Test Item with different text formats."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_short_text():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="a", line="a")
    assert item.text == "a"


def test_item_with_long_text():
    long_text = "a" * 100
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text=long_text, line=long_text)
    assert item.text == long_text


def test_item_with_json_text():
    json_text = '{"key": "value"}'
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text=json_text, line=json_text)
    assert item.text == json_text


def test_item_with_unicode_text():
    unicode_text = "テスト🎯"
    item = Item(id="abc", kind="prefs", path=Path("/tmp/test.json"), text=unicode_text, line=unicode_text)
    assert item.text == unicode_text
