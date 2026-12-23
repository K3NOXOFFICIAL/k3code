"""Test Item with different line and path combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_line_json_path():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="a")
    assert item.line == "a"
    assert item.path.suffix == ".json"


def test_item_long_line_md_path():
    long_line = "a" * 100
    item = Item(id="abc", kind="learned", path=Path("/tmp/learned.md"), text="hello", line=long_line)
    assert item.line == long_line
    assert item.path.suffix == ".md"


def test_item_json_line_txt_path():
    json_line = '{"key": "value"}'
    item = Item(id="abc", kind="notes", path=Path("/tmp/notes.txt"), text="hello", line=json_line)
    assert item.line == json_line
    assert item.path.suffix == ".txt"


def test_item_unicode_line_unicode_path():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/設定.json"), text="hello", line="テスト")
    assert item.line == "テスト"
    assert "設定" in str(item.path)
