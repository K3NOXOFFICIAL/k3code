"""Test Item with all fields mixed lengths and boundary lengths combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_boundary():
    empty_id = ""
    single_char_kind = "a"
    root_path = Path("/")
    single_char_text = "b"
    single_char_meta = "c"
    item = Item(
        id=empty_id,
        kind=single_char_kind,
        path=root_path,
        text=single_char_text,
        line=single_char_text,
        meta=single_char_meta,
    )
    assert item.id == empty_id
    assert item.kind == single_char_kind
    assert item.path == root_path
    assert item.text == single_char_text
    assert item.meta == single_char_meta


def test_item_all_lengths_boundary_in_row():
    empty_id = ""
    single_char_kind = "d"
    root_path = Path("/")
    single_char_text = "e"
    single_char_meta = "f"
    item = Item(
        id=empty_id,
        kind=single_char_kind,
        path=root_path,
        text=single_char_text,
        line=single_char_text,
        meta=single_char_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_boundary():
    very_long_id = "g" * 30
    two_char_kind = "hi"
    short_path = Path("/j")
    two_char_text = "kl"
    two_char_meta = "mn"
    item = Item(
        id=very_long_id,
        kind=two_char_kind,
        path=short_path,
        text=two_char_text,
        line=two_char_text,
        meta=two_char_meta,
    )
    assert item.id == very_long_id
    assert item.kind == two_char_kind
    assert item.path == short_path
    assert item.text == two_char_text
    assert item.meta == two_char_meta
