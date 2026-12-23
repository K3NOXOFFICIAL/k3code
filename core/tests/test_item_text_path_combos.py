"""Test Item with different text and path combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_text_json_path():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="a", line="a")
    assert item.text == "a"
    assert item.path.suffix == ".json"


def test_item_long_text_md_path():
    long_text = "a" * 100
    item = Item(id="abc", kind="learned", path=Path("/tmp/learned.md"), text=long_text, line=long_text)
    assert item.text == long_text
    assert item.path.suffix == ".md"


def test_item_json_text_txt_path():
    json_text = '{"key": "value"}'
    item = Item(id="abc", kind="notes", path=Path("/tmp/notes.txt"), text=json_text, line=json_text)
    assert item.text == json_text
    assert item.path.suffix == ".txt"


def test_item_unicode_text_unicode_path():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/設定.json"), text="テスト", line="テスト")
    assert item.text == "テスト"
    assert "設定" in str(item.path)
