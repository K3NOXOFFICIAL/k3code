"""Test Item with different path types."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_absolute_path():
    abs_path = Path("/absolute/path/file.json")
    item = Item(id="abc", kind="prefs", path=abs_path, text="hello", line="hello")
    assert item.path == abs_path
    assert item.path.is_absolute()


def test_item_with_relative_path():
    rel_path = Path("relative/path/file.json")
    item = Item(id="abc", kind="prefs", path=rel_path, text="hello", line="hello")
    assert item.path == rel_path
    assert not item.path.is_absolute()


def test_item_with_unicode_path():
    unicode_path = Path("/テスト/設定.json")
    item = Item(id="abc", kind="prefs", path=unicode_path, text="hello", line="hello")
    assert item.path == unicode_path


def test_item_with_special_chars_path():
    special_path = Path("/🎯/🎉/📝.json")
    item = Item(id="abc", kind="prefs", path=special_path, text="hello", line="hello")
    assert item.path == special_path
