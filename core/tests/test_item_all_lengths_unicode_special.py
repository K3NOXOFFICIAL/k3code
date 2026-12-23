"""Test Item with all fields mixed lengths and unicode and special chars combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_unicode_special():
    short_id = "🎯"
    long_kind = "テスト" * 5
    medium_path = Path("/" + "設定" * 5)
    long_text = "テキスト" * 10
    short_meta = "🎉"
    item = Item(
        id=short_id,
        kind=long_kind,
        path=medium_path,
        text=long_text,
        line=long_text,
        meta=short_meta,
    )
    assert item.id == short_id
    assert item.kind == long_kind
    assert item.path == medium_path
    assert item.text == long_text
    assert item.meta == short_meta


def test_item_all_lengths_unicode_special_in_row():
    short_id = "🚀"
    long_kind = "テス" * 4
    medium_path = Path("/" + "设" * 4)
    long_text = "テキ" * 8
    short_meta = "💡"
    item = Item(
        id=short_id,
        kind=long_kind,
        path=medium_path,
        text=long_text,
        line=long_text,
        meta=short_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_unicode_special():
    very_long_id = "🎪" * 30
    short_kind = "テ"
    long_path = Path("/" + "設" * 25)
    medium_text = "🎬" * 20
    very_long_meta = "ト" * 60
    item = Item(
        id=very_long_id,
        kind=short_kind,
        path=long_path,
        text=medium_text,
        line=medium_text,
        meta=very_long_meta,
    )
    assert item.id == very_long_id
    assert item.kind == short_kind
    assert item.path == long_path
    assert item.text == medium_text
    assert item.meta == very_long_meta
