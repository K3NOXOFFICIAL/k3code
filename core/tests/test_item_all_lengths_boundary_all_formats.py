"""Test Item with all fields mixed lengths and all boundary variants and all formats combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_boundary_all_formats():
    empty_id = ""
    single_char_kind = "a"
    root_path = Path("/")
    json_text = '{"text": "bc"}'
    unicode_meta = "メタ"
    item = Item(
        id=empty_id,
        kind=single_char_kind,
        path=root_path,
        text=json_text,
        line=json_text,
        meta=unicode_meta,
    )
    assert item.id == empty_id
    assert item.kind == single_char_kind
    assert item.path == root_path
    assert item.text == json_text
    assert item.meta == unicode_meta


def test_item_all_lengths_boundary_all_formats_in_row():
    very_long_id = "f" * 30
    single_char_kind = "g"
    short_path = Path("/h")
    special_text = "🎯"
    two_char_meta = "ij"
    item = Item(
        id=very_long_id,
        kind=single_char_kind,
        path=short_path,
        text=special_text,
        line=special_text,
        meta=two_char_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_boundary_all_formats():
    empty_id = ""
    two_char_kind = "mn"
    root_path = Path("/")
    unicode_text = "テキスト"
    single_char_meta = "o"
    item = Item(
        id=empty_id,
        kind=two_char_kind,
        path=root_path,
        text=unicode_text,
        line=unicode_text,
        meta=single_char_meta,
    )
    assert item.id == empty_id
    assert item.kind == two_char_kind
    assert item.path == root_path
    assert item.text == unicode_text
    assert item.meta == single_char_meta
