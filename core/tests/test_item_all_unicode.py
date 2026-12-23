"""Test Item with all fields unicode combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_unicode():
    item = Item(
        id="テスト",
        kind="設定",
        path=Path("/tmp/テスト/設定.json"),
        text="テキスト",
        line="テキスト",
        meta="メタデータ",
    )
    assert item.id == "テスト"
    assert item.kind == "設定"
    assert item.path == Path("/tmp/テスト/設定.json")
    assert item.text == "テキスト"
    assert item.line == "テキスト"
    assert item.meta == "メタデータ"


def test_item_all_fields_unicode_in_row():
    item = Item(
        id="テスト",
        kind="設定",
        path=Path("/tmp/テスト/設定.json"),
        text="テキスト",
        line="テキスト",
        meta="メタデータ",
    )
    row = item.row()
    assert "テスト" in row
    assert "設定" in row
    assert "テキスト" in row


def test_item_all_fields_emoji():
    item = Item(
        id="🎯",
        kind="🎉",
        path=Path("/🎯/🎉/📝.json"),
        text="🎨",
        line="🎨",
        meta="🎬",
    )
    assert item.id == "🎯"
    assert item.kind == "🎉"
    assert item.path == Path("/🎯/🎉/📝.json")
    assert item.text == "🎨"
    assert item.line == "🎨"
    assert item.meta == "🎬"
