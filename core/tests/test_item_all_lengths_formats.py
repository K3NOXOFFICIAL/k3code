"""Test Item with all fields mixed lengths and mixed formats combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_formats():
    short_id = "a"
    long_kind_json = '{"kind": "long"}'
    medium_path = Path("/tmp/" + "b" * 10)
    long_text_json = '{"text": "long"}'
    short_meta_json = '{"m": "short"}'
    item = Item(
        id=short_id,
        kind=long_kind_json,
        path=medium_path,
        text=long_text_json,
        line=long_text_json,
        meta=short_meta_json,
    )
    assert item.id == short_id
    assert item.kind == long_kind_json
    assert item.path == medium_path
    assert item.text == long_text_json
    assert item.meta == short_meta_json


def test_item_all_lengths_formats_in_row():
    short_id = "c"
    long_kind_unicode = "テ" * 15
    medium_path = Path("/" + "ト" * 8)
    long_text_unicode = "ス" * 40
    short_meta_unicode = "ト"
    item = Item(
        id=short_id,
        kind=long_kind_unicode,
        path=medium_path,
        text=long_text_unicode,
        line=long_text_unicode,
        meta=short_meta_unicode,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_formats():
    very_long_id_special = "🎯" * 30
    short_kind_plain = "d"
    long_path = Path("/" + "e" * 20)
    medium_text_special = "🎉" * 20
    very_long_meta_plain = "f" * 60
    item = Item(
        id=very_long_id_special,
        kind=short_kind_plain,
        path=long_path,
        text=medium_text_special,
        line=medium_text_special,
        meta=very_long_meta_plain,
    )
    assert item.id == very_long_id_special
    assert item.kind == short_kind_plain
    assert item.path == long_path
    assert item.text == medium_text_special
    assert item.meta == very_long_meta_plain
