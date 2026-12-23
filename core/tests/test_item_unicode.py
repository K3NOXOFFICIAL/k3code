"""Test Item with unicode characters."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_unicode_text():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="日本語テスト", line="日本語テスト")
    assert item.text == "日本語テスト"
    assert item.line == "日本語テスト"


def test_item_unicode_in_row():
    item = Item(
        id="abc",
        kind="preference",
        path=Path("/tmp/prefs.json"),
        text="日本語テスト",
        line="日本語テスト",
        meta="",
    )
    row = item.row()
    assert "日本語テスト" in row


def test_item_emoji():
    item = Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text="🎉 🎊 🎈", line="🎉 🎊 🎈")
    assert item.text == "🎉 🎊 🎈"
    row = item.row()
    assert "🎉" in row


def test_item_mixed_unicode():
    item = Item(
        id="abc",
        kind="preference",
        path=Path("/tmp/prefs.json"),
        text="test 测试 テスト",
        line="test 测试 テスト",
    )
    assert "test" in item.text
    assert "测试" in item.text
    assert "テスト" in item.text
