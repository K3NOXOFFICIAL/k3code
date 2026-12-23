"""Test Item with all fields mixed lengths and unicode combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_unicode():
    short_id = "あ"
    long_kind = "い" * 20
    medium_path = Path("/" + "う" * 10)
    long_text = "え" * 50
    short_meta = "お"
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


def test_item_all_lengths_unicode_in_row():
    short_id = "か"
    long_kind = "き" * 15
    medium_path = Path("/" + "く" * 8)
    long_text = "け" * 40
    short_meta = "こ"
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


def test_item_all_lengths_mixed_unicode():
    very_long_id = "さ" * 30
    short_kind = "た"
    long_path = Path("/" + "ち" * 25)
    medium_text = "は" * 20
    very_long_meta = "ね" * 60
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
