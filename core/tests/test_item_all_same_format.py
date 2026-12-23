"""Test Item with all fields same format combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_json_format():
    item = Item(
        id="abc",
        kind="prefs",
        path=Path("/tmp/prefs.json"),
        text='{"key": "value"}',
        line='{"key": "value"}',
        meta='{"key": "value"}',
    )
    assert item.id == "abc"
    assert item.text == '{"key": "value"}'
    assert item.line == '{"key": "value"}'
    assert item.meta == '{"key": "value"}'


def test_item_all_fields_unicode_format():
    item = Item(
        id="テスト",
        kind="設定",
        path=Path("/tmp/テスト/設定.json"),
        text="テキスト",
        line="テキスト",
        meta="テキスト",
    )
    assert item.id == "テスト"
    assert item.kind == "設定"
    assert item.text == "テキスト"
    assert item.line == "テキスト"
    assert item.meta == "テキスト"


def test_item_all_fields_special_chars_format():
    item = Item(
        id="🎯",
        kind="🎉",
        path=Path("/🎯/🎉/📝.json"),
        text="🎨",
        line="🎨",
        meta="🎨",
    )
    assert item.id == "🎯"
    assert item.kind == "🎉"
    assert item.text == "🎨"
    assert item.line == "🎨"
    assert item.meta == "🎨"
