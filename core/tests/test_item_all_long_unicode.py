"""Test Item with all fields long and unicode combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_long_fields_unicode():
    long_id = "あ" * 30
    long_kind = "い" * 25
    long_path = Path("/う/" * 20 + "え")
    long_text = "お" * 50
    long_meta = "か" * 50
    item = Item(
        id=long_id,
        kind=long_kind,
        path=long_path,
        text=long_text,
        line=long_text,
        meta=long_meta,
    )
    assert item.id == long_id
    assert item.kind == long_kind
    assert item.path == long_path
    assert item.text == long_text
    assert item.meta == long_meta


def test_item_all_long_fields_unicode_in_row():
    long_id = "き" * 25
    long_kind = "く" * 20
    long_path = Path("/け/" * 15 + "こ")
    long_text = "さ" * 40
    long_meta = "た" * 40
    item = Item(
        id=long_id,
        kind=long_kind,
        path=long_path,
        text=long_text,
        line=long_text,
        meta=long_meta,
    )
    row = item.row()
    assert long_id in row
    assert long_kind in row
    assert long_text in row


def test_item_all_fields_very_long_unicode():
    long_id = "な" * 40
    long_kind = "は" * 35
    long_path = Path("/ま/" * 30 + "や")
    long_text = "れ" * 100
    long_meta = "を" * 100
    item = Item(
        id=long_id,
        kind=long_kind,
        path=long_path,
        text=long_text,
        line=long_text,
        meta=long_meta,
    )
    assert item.id == long_id
    assert item.kind == long_kind
    assert item.path == long_path
    assert item.text == long_text
    assert item.meta == long_meta
