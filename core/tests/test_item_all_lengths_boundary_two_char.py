"""Test Item with all fields mixed lengths and boundary and two-char combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_boundary_two_char():
    empty_id = ""
    two_char_kind = "ab"
    root_path = Path("/")
    two_char_text = "cd"
    two_char_meta = "ef"
    item = Item(
        id=empty_id,
        kind=two_char_kind,
        path=root_path,
        text=two_char_text,
        line=two_char_text,
        meta=two_char_meta,
    )
    assert item.id == empty_id
    assert item.kind == two_char_kind
    assert item.path == root_path
    assert item.text == two_char_text
    assert item.meta == two_char_meta


def test_item_all_lengths_boundary_two_char_in_row():
    empty_id = ""
    two_char_kind = "gh"
    root_path = Path("/")
    two_char_text = "ij"
    two_char_meta = "kl"
    item = Item(
        id=empty_id,
        kind=two_char_kind,
        path=root_path,
        text=two_char_text,
        line=two_char_text,
        meta=two_char_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_boundary_two_char():
    very_long_id = "mn" * 15
    two_char_kind = "op"
    short_path = Path("/qr")
    two_char_text = "st"
    two_char_meta = "uv"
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
