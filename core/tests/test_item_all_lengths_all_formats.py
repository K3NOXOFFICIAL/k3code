"""Test Item with all fields mixed lengths and all formats combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_all_formats():
    short_id = "🎯"
    long_kind_json = '{"kind": "テスト"}'
    medium_path = Path("/" + "設定" * 5)
    long_text_special = "🎉" * 10
    short_meta_unicode = "メタ"
    item = Item(
        id=short_id,
        kind=long_kind_json,
        path=medium_path,
        text=long_text_special,
        line=long_text_special,
        meta=short_meta_unicode,
    )
    assert item.id == short_id
    assert item.kind == long_kind_json
    assert item.path == medium_path
    assert item.text == long_text_special
    assert item.meta == short_meta_unicode


def test_item_all_lengths_all_formats_in_row():
    short_id = "🚀"
    long_kind_plain = "テス" * 4
    medium_path = Path("/" + "設" * 4)
    long_text_json = '{"text": "long"}'
    short_meta_special = "💡"
    item = Item(
        id=short_id,
        kind=long_kind_plain,
        path=medium_path,
        text=long_text_json,
        line=long_text_json,
        meta=short_meta_special,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_all_formats():
    very_long_id = "🎪" * 30
    short_kind_unicode = "テ"
    long_path_json = '{"path": "long"}'
    medium_text_special = "🎬" * 20
    very_long_meta_plain = "ト" * 60
    item = Item(
        id=very_long_id,
        kind=short_kind_unicode,
        path=Path(long_path_json),
        text=medium_text_special,
        line=medium_text_special,
        meta=very_long_meta_plain,
    )
    assert item.id == very_long_id
    assert item.kind == short_kind_unicode
    assert item.path == Path(long_path_json)
    assert item.text == medium_text_special
    assert item.meta == very_long_meta_plain
