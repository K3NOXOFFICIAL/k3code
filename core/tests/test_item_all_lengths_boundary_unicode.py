"""Test Item with all fields mixed lengths and all boundary variants and unicode combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_boundary_unicode():
    empty_id = ""
    single_char_kind = "あ"
    root_path = Path("/")
    unicode_text = "テキスト"
    unicode_meta = "メタ"
    item = Item(
        id=empty_id,
        kind=single_char_kind,
        path=root_path,
        text=unicode_text,
        line=unicode_text,
        meta=unicode_meta,
    )
    assert item.id == empty_id
    assert item.kind == single_char_kind
    assert item.path == root_path
    assert item.text == unicode_text
    assert item.meta == unicode_meta


def test_item_all_lengths_boundary_unicode_in_row():
    very_long_id = "い" * 30
    single_char_kind = "う"
    short_path = Path("/え")
    unicode_text = "オ"
    unicode_meta = "カ"
    item = Item(
        id=very_long_id,
        kind=single_char_kind,
        path=short_path,
        text=unicode_text,
        line=unicode_text,
        meta=unicode_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_boundary_unicode():
    empty_id = ""
    two_char_kind = "キク"
    root_path = Path("/")
    unicode_text = "ケコ"
    unicode_meta = "サシ"
    item = Item(
        id=empty_id,
        kind=two_char_kind,
        path=root_path,
        text=unicode_text,
        line=unicode_text,
        meta=unicode_meta,
    )
    assert item.id == empty_id
    assert item.kind == two_char_kind
    assert item.path == root_path
    assert item.text == unicode_text
    assert item.meta == unicode_meta
