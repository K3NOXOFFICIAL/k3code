"""Test Item with all fields different formats combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_different_formats():
    item = Item(
        id="550e8400-e29b-41d4-a716-446655440000",
        kind="prefs",
        path=Path("/tmp/prefs.json"),
        text="hello",
        line="hello",
        meta='{"key": "value"}',
    )
    assert item.id == "550e8400-e29b-41d4-a716-446655440000"
    assert item.kind == "prefs"
    assert item.path.suffix == ".json"
    assert item.meta == '{"key": "value"}'


def test_item_all_fields_different_formats_in_row():
    item = Item(
        id="550e8400-e29b-41d4-a716-446655440000",
        kind="learned",
        path=Path("/tmp/learned.md"),
        text="hello",
        line="hello",
        meta='{"key": "value"}',
    )
    row = item.row()
    assert item.id in row
    assert item.kind in row


def test_item_all_fields_unicode_formats():
    item = Item(
        id="テスト",
        kind="設定",
        path=Path("/tmp/テスト/設定.json"),
        text="テキスト",
        line="ライン",
        meta="メタデータ",
    )
    assert item.id == "テスト"
    assert item.kind == "設定"
    assert item.text == "テキスト"
    assert item.line == "ライン"
    assert item.meta == "メタデータ"
