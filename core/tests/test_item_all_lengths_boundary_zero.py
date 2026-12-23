"""Test Item with all fields mixed lengths and boundary and zero combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_boundary_zero():
    empty_id = ""
    single_char_kind = "a"
    root_path = Path("/")
    single_char_text = "b"
    empty_meta = ""
    item = Item(
        id=empty_id,
        kind=single_char_kind,
        path=root_path,
        text=single_char_text,
        line=single_char_text,
        meta=empty_meta,
    )
    assert item.id == empty_id
    assert item.kind == single_char_kind
    assert item.path == root_path
    assert item.text == single_char_text
    assert item.meta == empty_meta


def test_item_all_lengths_boundary_zero_in_row():
    empty_id = ""
    single_char_kind = "c"
    root_path = Path("/")
    single_char_text = "d"
    empty_meta = ""
    item = Item(
        id=empty_id,
        kind=single_char_kind,
        path=root_path,
        text=single_char_text,
        line=single_char_text,
        meta=empty_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_boundary_zero():
    very_long_id = "e" * 30
    single_char_kind = "f"
    short_path = Path("/g")
    two_char_text = "hi"
    two_char_meta = "jk"
    item = Item(
        id=very_long_id,
        kind=single_char_kind,
        path=short_path,
        text=two_char_text,
        line=two_char_text,
        meta=two_char_meta,
    )
    assert item.id == very_long_id
    assert item.kind == single_char_kind
    assert item.path == short_path
    assert item.text == two_char_text
    assert item.meta == two_char_meta
