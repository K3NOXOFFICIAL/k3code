"""Test Item with different line formats."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_short_line():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="a")
    assert item.line == "a"


def test_item_with_long_line():
    long_line = "a" * 100
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line=long_line)
    assert item.line == long_line


def test_item_with_json_line():
    json_line = '{"key": "value"}'
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line=json_line)
    assert item.line == json_line


def test_item_with_unicode_line():
    unicode_line = "テスト🎯"
    item = Item(id="abc", kind="prefs", path=Path("/tmp/test.json"), text="hello", line=unicode_line)
    assert item.line == unicode_line
