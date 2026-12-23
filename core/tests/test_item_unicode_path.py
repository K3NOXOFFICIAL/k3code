"""Test Item with unicode paths."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_unicode_path():
    unicode_path = Path("/tmp/テスト/設定.json")
    item = Item(id="abc", kind="prefs", path=unicode_path, text="hello", line="hello")
    assert item.path == unicode_path


def test_item_with_unicode_path_in_row():
    unicode_path = Path("/tmp/テスト/設定.json")
    item = Item(id="abc", kind="prefs", path=unicode_path, text="hello", line="hello", meta="")
    row = item.row()
    assert str(unicode_path) in row


def test_item_with_emoji_path():
    emoji_path = Path("/tmp/🎯/🎉/📝.json")
    item = Item(id="abc", kind="prefs", path=emoji_path, text="hello", line="hello")
    assert item.path == emoji_path
